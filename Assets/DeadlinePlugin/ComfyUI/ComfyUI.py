from __future__ import absolute_import

import glob
import json
import os
import shlex
import subprocess

from Deadline.Plugins import DeadlinePlugin, PluginType
from Deadline.Scripting import RepositoryUtils


def _split_extra_args(raw):
    if not raw or not raw.strip():
        return []
    tokens = shlex.split(raw, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned = []
        for tok in tokens:
            if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
                tok = tok[1:-1]
            cleaned.append(tok)
        return cleaned
    return tokens


def GetDeadlinePlugin():
    return ComfyUIDeadlinePlugin()


def CleanupDeadlinePlugin(deadlinePlugin):
    deadlinePlugin.Cleanup()


class ComfyUIDeadlinePlugin(DeadlinePlugin):
    def __init__(self):
        super().__init__()
        self.InitializeProcessCallback += self.InitializeProcess
        self.RenderExecutableCallback += self.RenderExecutable
        self.RenderArgumentCallback += self.RenderArgument
        self.PreRenderTasksCallback += self.PreRenderTasks
        self.PostRenderTasksCallback += self.PostRenderTasks

        self.python_exe = ""
        self.use_isolated_flag = False
        self.task_config_path = ""
        self.task_temp_dir = ""

    def Cleanup(self):
        for handler in self.StdoutHandlers:
            del handler.HandleCallback

        del self.InitializeProcessCallback
        del self.RenderExecutableCallback
        del self.RenderArgumentCallback
        del self.PreRenderTasksCallback
        del self.PostRenderTasksCallback

    def InitializeProcess(self):
        self.PluginType = PluginType.Simple
        self.SingleFramesOnly = False
        self.StdoutHandling = True
        self.PopupHandling = False

        self.AddStdoutHandlerCallback(
            r"COMFY2DEADLINE_PROGRESS:\s*([0-9]+(?:\.[0-9]+)?)"
        ).HandleCallback += self.HandleProgress
        self.AddStdoutHandlerCallback(
            r"COMFY2DEADLINE_STATUS:\s*(.+)"
        ).HandleCallback += self.HandleStatus
        self.AddStdoutHandlerCallback(
            r"(\d+)%\|.*\|\s*(\d+)/(\d+)"
        ).HandleCallback += self.HandleTqdmProgress

    def HandleProgress(self):
        try:
            pct = float(self.GetRegexMatch(1))
            self.SetProgress(max(0.0, min(100.0, pct)))
        except Exception:
            pass

    def HandleStatus(self):
        msg = self.GetRegexMatch(1).strip()
        if msg:
            self.SetStatusMessage(msg)

    def HandleTqdmProgress(self):
        try:
            pct = self.GetRegexMatch(1)
            step = self.GetRegexMatch(2)
            total = self.GetRegexMatch(3)
            self.SetStatusMessage(f"Sampling: {pct}% ({step}/{total})")
        except Exception:
            pass

    def _expand_and_map(self, path_str):
        expanded = os.path.expandvars((path_str or "").strip())
        return RepositoryUtils.CheckPathMapping(expanded)

    def _resolve_base_directory(self):
        raw_paths = self.GetConfigEntryWithDefault("ComfyUIBaseDirectory", "")
        candidates = [p.strip() for p in raw_paths.replace(";", "\n").splitlines() if p.strip()]
        for entry in candidates:
            mapped = self._expand_and_map(entry)
            if os.path.isdir(mapped):
                return mapped
            self.LogWarning(f"Configured ComfyUIBaseDirectory not found on worker: {mapped}")
        return ""

    def _resolve_extra_model_paths_configs(self):
        raw_paths = self.GetConfigEntryWithDefault("ExtraModelPathsConfig", "")
        candidates = [p.strip() for p in raw_paths.replace(";", "\n").splitlines() if p.strip()]
        resolved = []
        for entry in candidates:
            mapped = self._expand_and_map(entry)
            if any(ch in mapped for ch in "*?["):
                matches = [m for m in sorted(glob.glob(mapped)) if os.path.isfile(m)]
                if matches:
                    resolved.extend(matches)
                else:
                    self.LogWarning(f"ExtraModelPathsConfig pattern matched no files on worker: {mapped}")
            elif os.path.isfile(mapped):
                resolved.append(mapped)
            else:
                self.LogWarning(f"Configured ExtraModelPathsConfig not found on worker: {mapped}")
        return resolved

    def _resolve_install_and_python(self, base_dir=""):
        raw_paths = self.GetConfigEntryWithDefault("ComfyUIPath", r"C:\ComfyUI_windows_portable")
        install_candidates = [p.strip() for p in raw_paths.replace(";", "\n").splitlines() if p.strip()]
        configured_python = self.GetConfigEntryWithDefault("ComfyUIPythonExecutable", "").strip()

        checked_details = []
        for root in install_candidates:
            mapped_root = self._expand_and_map(root)
            main_py = None
            for candidate in (
                os.path.join(mapped_root, "ComfyUI", "main.py"),
                os.path.join(mapped_root, "resources", "ComfyUI", "main.py"),
                os.path.join(mapped_root, "main.py"),
            ):
                if os.path.isfile(candidate):
                    main_py = candidate
                    break

            if not main_py:
                checked_details.append(f"No main.py under {mapped_root}")
                continue

            if configured_python:
                py_candidate = self._expand_and_map(configured_python)
                if not os.path.isabs(py_candidate):
                    py_candidate = os.path.join(mapped_root, py_candidate)
                if os.path.isfile(py_candidate):
                    is_embedded = os.path.basename(os.path.dirname(py_candidate)).lower() == "python_embeded"
                    return mapped_root, main_py, py_candidate, is_embedded
                checked_details.append(f"Configured Python missing: {py_candidate}")
                continue

            auto_python_candidates = [
                (os.path.join(mapped_root, "python_embeded", "python.exe"), True),
                (os.path.join(mapped_root, "venv", "Scripts", "python.exe"), False),
                (os.path.join(mapped_root, ".venv", "Scripts", "python.exe"), False),
                (os.path.join(mapped_root, "ComfyUI", "venv", "Scripts", "python.exe"), False),
                (os.path.join(mapped_root, "ComfyUI", ".venv", "Scripts", "python.exe"), False),
                (os.path.join(mapped_root, "venv", "bin", "python"), False),
                (os.path.join(mapped_root, ".venv", "bin", "python"), False),
            ]
            if base_dir:
                auto_python_candidates.extend([
                    (os.path.join(base_dir, ".venv", "Scripts", "python.exe"), False),
                    (os.path.join(base_dir, "venv", "Scripts", "python.exe"), False),
                    (os.path.join(base_dir, ".venv", "bin", "python"), False),
                    (os.path.join(base_dir, "venv", "bin", "python"), False),
                ])

            found_py = None
            for py_path, is_emb in auto_python_candidates:
                if os.path.isfile(py_path):
                    found_py = (py_path, is_emb)
                    break

            if found_py:
                return mapped_root, main_py, found_py[0], found_py[1]
            checked_details.append(f"Found {main_py} but no Python executable in {mapped_root}" + (f" or {base_dir}" if base_dir else ""))

        detail_str = "; ".join(checked_details) if checked_details else "ComfyUIPath is empty"
        self.FailRender(f"Could not locate a valid ComfyUI installation and Python executable. Checked: {detail_str}")
        return None, None, None, False

    def _resolve_gpu_index(self):
        try:
            if self.OverrideGpuAffinity():
                gpus = self.GpuAffinity()
                if gpus:
                    return int(gpus[0])
        except Exception:
            pass
        return 0

    def _resolve_workflow_file(self):
        wf_entry = self.GetPluginInfoEntryWithDefault("WorkflowFile", "").strip()
        if not wf_entry:
            self.FailRender("WorkflowFile is not specified in plugin info.")
            return ""

        jobs_data_dir = self.GetJobsDataDirectory()
        aux_candidate = os.path.join(jobs_data_dir, os.path.basename(wf_entry))
        if os.path.isfile(aux_candidate):
            return aux_candidate

        mapped = RepositoryUtils.CheckPathMapping(wf_entry)
        if os.path.isfile(mapped):
            return mapped

        self.FailRender(f"WorkflowFile not found in jobs data ({aux_candidate}) or at path ({mapped}).")
        return ""

    def PreRenderTasks(self):
        self.LogInfo("ComfyUI plugin PreRenderTasks starting...")

        existing_url = self.GetConfigEntryWithDefault("ExistingServerUrl", "").strip()
        base_dir = self._resolve_base_directory()
        extra_model_configs = self._resolve_extra_model_paths_configs()
        install_root, main_py, python_exe, is_embedded = self._resolve_install_and_python(base_dir=base_dir)
        if not python_exe:
            return

        self.python_exe = python_exe
        self.use_isolated_flag = is_embedded
        self.LogInfo(f"Using ComfyUI install: {install_root}")
        self.LogInfo(f"Using main.py: {main_py}")
        self.LogInfo(f"Using Python executable: {self.python_exe} (isolated={self.use_isolated_flag})")
        if base_dir:
            self.LogInfo(f"Using ComfyUI base directory: {base_dir}")
        for cfg_yaml in extra_model_configs:
            self.LogInfo(f"Using extra model paths config: {cfg_yaml}")

        workflow_path = self._resolve_workflow_file()
        if not workflow_path:
            return

        jobs_data_dir = self.GetJobsDataDirectory()
        input_dir = self.GetPluginInfoEntryWithDefault("InputDirectory", "").strip()
        if input_dir:
            input_dir = RepositoryUtils.CheckPathMapping(input_dir)
        else:
            input_dir = jobs_data_dir

        output_dir = self.GetPluginInfoEntryWithDefault("OutputDirectory", "").strip()
        if not output_dir:
            output_dir = self.GetConfigEntryWithDefault("DefaultOutputDirectory", "").strip()
        if not output_dir:
            self.FailRender("No OutputDirectory specified in job plugin info or DefaultOutputDirectory in plugin config.")
            return
        output_dir = RepositoryUtils.CheckPathMapping(output_dir)
        os.makedirs(output_dir, exist_ok=True)

        self.task_temp_dir = self.CreateTempDirectory("comfyui_task")

        gpu_index = self._resolve_gpu_index()
        base_port = self.GetIntegerConfigEntryWithDefault("BasePort", 8188)
        port = base_port + (100 * gpu_index)

        extra_args_str = self.GetConfigEntryWithDefault("ExtraArgs", "").strip()
        job_extra_args = self.GetPluginInfoEntryWithDefault("ExtraArgs", "").strip()
        if job_extra_args:
            self.LogWarning(
                "Job-level ExtraArgs is disabled for security reasons and will be ignored. "
                "Configure ExtraArgs in the ComfyUI plugin configuration instead."
            )
        extra_args = _split_extra_args(extra_args_str)

        seed_targets_raw = self.GetPluginInfoEntryWithDefault("SeedTargetsJson", "").strip()
        seed_targets = None
        if seed_targets_raw:
            try:
                seed_targets = json.loads(seed_targets_raw)
            except Exception as exc:
                self.LogWarning(f"Could not parse SeedTargetsJson ({exc}); falling back to auto-detection.")

        output_node_ids_raw = self.GetPluginInfoEntryWithDefault("OutputNodeIds", "").strip()
        output_node_ids = [x.strip() for x in output_node_ids_raw.split(",") if x.strip()] if output_node_ids_raw else None

        config = {
            "main_py": main_py,
            "python_exe": self.python_exe,
            "use_isolated_flag": self.use_isolated_flag,
            "base_directory": base_dir,
            "extra_model_paths_configs": extra_model_configs,
            "port": port,
            "cuda_device": gpu_index,
            "extra_args": extra_args,
            "startup_timeout": self.GetIntegerConfigEntryWithDefault("StartupTimeout", 300),
            "request_timeout": self.GetIntegerConfigEntryWithDefault("RequestTimeout", 60),
            "existing_server_url": existing_url,
            "workflow_path": workflow_path,
            "input_dir": input_dir,
            "output_dir": output_dir,
            "temp_dir": self.task_temp_dir,
            "start_frame": self.GetStartFrame(),
            "end_frame": self.GetEndFrame(),
            "filename_prefix": self.GetPluginInfoEntryWithDefault("FilenamePrefix", "").strip() or None,
            "output_node_ids": output_node_ids,
            "seed_mode": self.GetPluginInfoEntryWithDefault("SeedMode", "randomize").strip(),
            "base_seed": self.GetIntegerPluginInfoEntryWithDefault("BaseSeed", 42),
            "seed_targets": seed_targets,
        }

        self.task_config_path = os.path.join(self.task_temp_dir, "task_config.json")
        with open(self.task_config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

        self.SetProcessEnvironmentVariable("GIT_PYTHON_REFRESH", "quiet")
        self.SetProcessEnvironmentVariable("PYTHONUNBUFFERED", "1")
        self.SetProcessEnvironmentVariable("PYTHONUTF8", "1")
        self.SetProcessEnvironmentVariable("PYTHONIOENCODING", "utf-8:replace")
        try:
            self.SetProcessEnvironmentVariable("DEADLINE_WORKER_NAME", str(self.GetSlaveName() or ""))
            job = self.GetJob()
            if job:
                self.SetProcessEnvironmentVariable("DEADLINE_JOB_ID", str(job.JobId))
            self.SetProcessEnvironmentVariable("DEADLINE_TASK_ID", str(self.GetCurrentTaskId()))
        except Exception:
            pass

        self.LogInfo(f"Output directory: {output_dir}")
        self.LogInfo(f"Input directory: {input_dir}")
        self.LogInfo(f"Frames: {config['start_frame']}-{config['end_frame']} on GPU {gpu_index} (base port {port})")

    def RenderExecutable(self):
        return self.python_exe

    def RenderArgument(self):
        runner_path = os.path.join(self.GetPluginDirectory(), "comfyui_runner.py")
        args = []
        if self.use_isolated_flag:
            args.append("-s")
        args.extend([runner_path, "--config", self.task_config_path])
        return subprocess.list2cmdline(args)

    def PostRenderTasks(self):
        self.LogInfo("ComfyUI plugin PostRenderTasks completed.")
