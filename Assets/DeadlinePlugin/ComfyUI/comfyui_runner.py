"""
Headless ComfyUI task runner executed by the Deadline ComfyUI plugin.

Uses Python 3 standard library only so it runs inside ComfyUI portable's
isolated python_embeded\\python.exe as well as standard venv/system Pythons.
"""

import argparse
import copy
import json
import mimetypes
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


MAX_SEED_VALUE = 2147483647
NON_EXECUTABLE_NODE_TYPES = {"MarkdownNote", "Note", "ImageCompare"}
NON_SERIALIZED_WIDGET_KEYS = {"upload", "control_after_generate"}
FILE_OUTPUT_GROUPS = ("images", "gifs", "videos", "audio")
AUTO_SEED_KEYS = ("seed", "noise_seed", "sampling_mode.seed")

# Fallback positional widget names for common ComfyUI nodes when a UI workflow
# lacks widgets_values_named and no /object_info lookup is available.
COMMON_WIDGET_ORDER = {
    "LoadImage": ["image", "upload"],
    "LoadImageMask": ["image", "channel", "upload"],
    "SaveImage": ["filename_prefix"],
    "PreviewImage": [],
    "KSampler": ["seed", "control_after_generate", "steps", "cfg", "sampler_name", "scheduler", "denoise"],
    "KSamplerAdvanced": ["add_noise", "noise_seed", "control_after_generate", "steps", "cfg", "sampler_name", "scheduler", "start_at_step", "end_at_step", "return_with_leftover_noise"],
    "CLIPTextEncode": ["text"],
    "CheckpointLoaderSimple": ["ckpt_name"],
    "UNETLoader": ["unet_name", "weight_dtype"],
    "CLIPLoader": ["clip_name", "type", "device"],
    "VAELoader": ["vae_name"],
    "EmptyLatentImage": ["width", "height", "batch_size"],
    "PrimitiveStringMultiline": ["value"],
    "PrimitiveString": ["value"],
    "PrimitiveBoolean": ["value"],
    "PrimitiveInt": ["value"],
    "PrimitiveFloat": ["value"],
    "StringReplace": ["string", "find", "replace"],
    "JsonExtractString": ["json_string", "key"],
    "ComfySwitchNode": ["switch"],
}


def find_free_port(start_port, max_attempts=50):
    """Find an available TCP port on 127.0.0.1 starting at start_port."""
    port = int(start_port)
    for offset in range(max_attempts):
        candidate = port + offset
        if candidate > 65535:
            break
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    raise RuntimeError(f"Could not find a free local port starting from {start_port}")


def cli_supports_flag(main_py, flag):
    """Check whether ComfyUI's cli_args.py mentions a CLI flag."""
    if not main_py:
        return False
    comfy_dir = os.path.dirname(os.path.abspath(main_py))
    cli_args_path = os.path.join(comfy_dir, "comfy", "cli_args.py")
    if not os.path.isfile(cli_args_path):
        return False
    try:
        with open(cli_args_path, "r", encoding="utf-8", errors="ignore") as f:
            return flag in f.read()
    except OSError:
        return False


def _wrap_widget_value(value):
    if isinstance(value, list):
        return {"__value__": value}
    return value


def _infer_widget_names_from_object_info(node_type, object_info):
    if not object_info or node_type not in object_info:
        return None
    node_info = object_info[node_type]
    input_def = node_info.get("input", {})
    names = []
    for section in ("required", "optional"):
        sec_dict = input_def.get(section, {})
        if not isinstance(sec_dict, dict):
            continue
        for key, spec in sec_dict.items():
            # Widget inputs typically have list/tuple specs with options or primitive types
            names.append(key)
    return names


def convert_ui_workflow_to_api(workflow_data, object_info_fetcher=None):
    """Convert a ComfyUI UI workflow dict (or pass through an API prompt dict) into API format."""
    if not isinstance(workflow_data, dict):
        raise ValueError("Workflow JSON must be a dictionary.")

    # Already API format if it doesn't have the UI 'nodes' list and has class_type entries
    if "nodes" not in workflow_data:
        api_copy = copy.deepcopy(workflow_data)
        removed_ids = {
            nid for nid, node in api_copy.items()
            if isinstance(node, dict) and node.get("class_type") in NON_EXECUTABLE_NODE_TYPES
        }
        for nid in removed_ids:
            api_copy.pop(nid, None)
        if removed_ids:
            for node in api_copy.values():
                if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
                    continue
                for k in list(node["inputs"].keys()):
                    val = node["inputs"][k]
                    if isinstance(val, list) and len(val) == 2 and str(val[0]) in removed_ids:
                        del node["inputs"][k]
        return api_copy

    nodes_list = workflow_data.get("nodes", [])
    links_list = workflow_data.get("links", [])

    # Map link_id -> (origin_node_id_str, origin_slot)
    link_map = {}
    for link in links_list:
        if isinstance(link, (list, tuple)) and len(link) >= 5:
            link_id = link[0]
            origin_id = str(link[1])
            origin_slot = int(link[2])
            link_map[link_id] = [origin_id, origin_slot]

    skipped_ids = set()
    for node in nodes_list:
        node_id = str(node.get("id"))
        node_type = node.get("type", "")
        mode = node.get("mode", 0)
        if node_type in NON_EXECUTABLE_NODE_TYPES or mode in (2, 4):
            skipped_ids.add(node_id)

    api_prompt = {}
    for node in nodes_list:
        node_id = str(node.get("id"))
        if node_id in skipped_ids:
            continue

        node_type = node.get("type")
        if not node_type:
            continue

        inputs = {}

        # 1. Populate widget values
        widgets_named = node.get("widgets_values_named")
        if isinstance(widgets_named, dict) and widgets_named:
            for key, val in widgets_named.items():
                if key in NON_SERIALIZED_WIDGET_KEYS:
                    continue
                inputs[key] = _wrap_widget_value(copy.deepcopy(val))
        else:
            widgets_vals = node.get("widgets_values")
            if isinstance(widgets_vals, dict):
                for key, val in widgets_vals.items():
                    if key in NON_SERIALIZED_WIDGET_KEYS:
                        continue
                    inputs[key] = _wrap_widget_value(copy.deepcopy(val))
            elif isinstance(widgets_vals, list) and widgets_vals:
                ordered_names = COMMON_WIDGET_ORDER.get(node_type)
                if ordered_names is None and object_info_fetcher is not None:
                    info = object_info_fetcher(node_type)
                    ordered_names = _infer_widget_names_from_object_info(node_type, info)
                if ordered_names:
                    for key, val in zip(ordered_names, widgets_vals):
                        if key in NON_SERIALIZED_WIDGET_KEYS:
                            continue
                        inputs[key] = _wrap_widget_value(copy.deepcopy(val))

        # 2. Populate linked inputs (connections override widget values of the same name)
        for inp in node.get("inputs", []):
            inp_name = inp.get("name")
            link_id = inp.get("link")
            if inp_name and link_id is not None and link_id in link_map:
                origin_id, origin_slot = link_map[link_id]
                if origin_id not in skipped_ids:
                    inputs[inp_name] = [origin_id, origin_slot]

        meta = {}
        title = node.get("title")
        if title:
            meta["title"] = title

        entry = {
            "inputs": inputs,
            "class_type": node_type,
        }
        if meta:
            entry["_meta"] = meta
        api_prompt[node_id] = entry

    return api_prompt


def _compute_seed(seed_mode, base_seed, frame_num):
    mode = (seed_mode or "randomize").lower()
    if mode == "fixed":
        return int(base_seed)
    if mode == "increment":
        return (int(base_seed) + (int(frame_num) - 1)) % (MAX_SEED_VALUE + 1)
    return random.randint(0, MAX_SEED_VALUE)


def apply_task_overrides(
    api_prompt,
    frame_num,
    seed_mode="randomize",
    base_seed=42,
    seed_targets=None,
    filename_prefix=None,
    output_node_ids=None,
):
    """Return a deep-copied API prompt patched with per-task seed and output filename prefix."""
    patched = copy.deepcopy(api_prompt)
    frame_suffix = f"_{int(frame_num):04d}"

    # 1. Seed overrides
    if seed_targets:
        for target in seed_targets:
            if not isinstance(target, (list, tuple)) or len(target) < 2:
                continue
            nid, key = str(target[0]), target[1]
            node = patched.get(nid)
            if node and isinstance(node.get("inputs"), dict):
                # Only overwrite literal numeric values, not linked inputs
                if not isinstance(node["inputs"].get(key), list):
                    node["inputs"][key] = _compute_seed(seed_mode, base_seed, frame_num)
    else:
        for nid, node in patched.items():
            if not isinstance(node, dict):
                continue
            inputs = node.get("inputs", {})
            if not isinstance(inputs, dict):
                continue
            for key in AUTO_SEED_KEYS:
                if key in inputs and not isinstance(inputs[key], list):
                    inputs[key] = _compute_seed(seed_mode, base_seed, frame_num)

    # 2. Output filename_prefix override so parallel render nodes never collide
    target_out_ids = set(str(x) for x in output_node_ids) if output_node_ids else None
    for nid, node in patched.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type", "")
        inputs = node.get("inputs", {})
        if not isinstance(inputs, dict):
            continue
        is_target = (
            (target_out_ids is not None and nid in target_out_ids)
            or (target_out_ids is None and class_type in ("SaveImage", "SaveVideo", "VHS_VideoCombine"))
        )
        if is_target and "filename_prefix" in inputs and not isinstance(inputs["filename_prefix"], list):
            base_prefix = filename_prefix if filename_prefix else (inputs.get("filename_prefix") or "ComfyUI")
            inputs["filename_prefix"] = f"{base_prefix}{frame_suffix}"

    return patched


def _http_json(url, method="GET", payload=None, timeout=60):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw_error": body}
        return exc.code, parsed


def _upload_image_multipart(server_url, local_path, subfolder="", timeout=60):
    boundary = f"----Comfy2Deadline{uuid.uuid4().hex}"
    filename = os.path.basename(local_path)
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    with open(local_path, "rb") as f:
        file_bytes = f.read()

    parts = []
    if subfolder:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="subfolder"\r\n\r\n'
            f"{subfolder}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'.encode("utf-8")
    )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{filename}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"{server_url.rstrip('/')}/upload/image"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_view_file(server_url, item, output_dir, timeout=60):
    params = urllib.parse.urlencode({
        "filename": item.get("filename", ""),
        "subfolder": item.get("subfolder", ""),
        "type": item.get("type", "output"),
    })
    url = f"{server_url.rstrip('/')}/view?{params}"
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    sub = item.get("subfolder", "").strip("/\\")
    target_dir = os.path.join(output_dir, sub) if sub else output_dir
    os.makedirs(target_dir, exist_ok=True)
    target_path = os.path.join(target_dir, item["filename"])
    with opener.open(req, timeout=timeout) as resp, open(target_path, "wb") as out:
        shutil.copyfileobj(resp, out)
    return target_path


def _extract_error_from_status(status):
    messages = status.get("messages", [])
    details = []
    for msg in messages:
        if isinstance(msg, (list, tuple)) and len(msg) >= 2 and msg[0] in ("execution_error", "execution_interrupted"):
            payload = msg[1] if isinstance(msg[1], dict) else {"detail": msg[1]}
            node_id = payload.get("node_id", "?")
            node_type = payload.get("node_type", "?")
            exc_msg = payload.get("exception_message", str(payload))
            tb = payload.get("traceback", [])
            tb_str = "".join(tb) if isinstance(tb, list) else str(tb)
            details.append(f"Node {node_id} ({node_type}): {exc_msg}\n{tb_str}".strip())
    if details:
        return "\n".join(details)
    if status.get("status_str") == "error":
        return json.dumps(status, indent=2)
    return None


def _collect_output_items(outputs_dict):
    items = []
    if not isinstance(outputs_dict, dict):
        return items
    for node_id, node_out in outputs_dict.items():
        if not isinstance(node_out, dict):
            continue
        for group in FILE_OUTPUT_GROUPS:
            group_items = node_out.get(group)
            if isinstance(group_items, list):
                for item in group_items:
                    if isinstance(item, dict) and item.get("filename"):
                        items.append((node_id, group, item))
    return items


def _stream_process_output(proc):
    if not proc.stdout:
        return
    try:
        for line in iter(proc.stdout.readline, ""):
            if not line:
                break
            out_line = f"[ComfyUI] {line}"
            try:
                sys.stdout.write(out_line)
            except UnicodeEncodeError:
                enc = sys.stdout.encoding or "utf-8"
                sys.stdout.write(out_line.encode(enc, errors="replace").decode(enc, errors="replace"))
            sys.stdout.flush()
    except Exception:
        pass


def _terminate_process(proc):
    if proc is None or proc.poll() is not None:
        return
    print("Shutting down spawned ComfyUI process...", flush=True)
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    except Exception:
        pass


def run_task(config):
    workflow_path = config["workflow_path"]
    output_dir = config["output_dir"]
    input_dir = config["input_dir"]
    temp_dir = config["temp_dir"]
    start_frame = int(config.get("start_frame", 1))
    end_frame = int(config.get("end_frame", start_frame))
    startup_timeout = float(config.get("startup_timeout", 300))
    request_timeout = float(config.get("request_timeout", 60))
    poll_interval = float(config.get("poll_interval", 2.0))
    existing_url = (config.get("existing_server_url") or "").strip().rstrip("/")

    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(temp_dir, exist_ok=True)

    with open(workflow_path, "r", encoding="utf-8") as f:
        raw_workflow = json.load(f)

    proc = None

    def _handle_signal(signum, _frame):
        _terminate_process(proc)
        sys.exit(1)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        if existing_url:
            server_url = existing_url
            print(f"Reusing existing ComfyUI server at {server_url}", flush=True)
            status_code, _ = _http_json(f"{server_url}/system_stats", timeout=request_timeout)
            if status_code != 200:
                raise RuntimeError(f"Configured ExistingServerUrl {server_url} returned HTTP {status_code}")
        else:
            port = find_free_port(config.get("port", 8188))
            server_url = f"http://127.0.0.1:{port}"
            main_py = config["main_py"]
            python_exe = config["python_exe"]

            cmd = [python_exe]
            if config.get("use_isolated_flag", False):
                cmd.append("-s")
            cmd.extend([
                main_py,
                "--listen", "127.0.0.1",
                "--port", str(port),
                "--disable-auto-launch",
                "--output-directory", output_dir,
                "--input-directory", input_dir,
                "--temp-directory", temp_dir,
            ])

            cuda_device = config.get("cuda_device")
            if cuda_device is not None and str(cuda_device).strip() != "":
                cmd.extend(["--cuda-device", str(int(cuda_device))])

            if os.name == "nt" and cli_supports_flag(main_py, "--windows-standalone-build"):
                cmd.append("--windows-standalone-build")

            if cli_supports_flag(main_py, "--database-url"):
                db_path = os.path.abspath(os.path.join(temp_dir, f"comfyui_{uuid.uuid4().hex}.db"))
                db_url = "sqlite:///" + db_path.replace("\\", "/")
                cmd.extend(["--database-url", db_url])

            base_dir = config.get("base_directory")
            if base_dir:
                cmd.extend(["--base-directory", base_dir])

            for cfg_yaml in config.get("extra_model_paths_configs") or []:
                if cfg_yaml:
                    cmd.extend(["--extra-model-paths-config", cfg_yaml])

            for arg in config.get("extra_args", []):
                if arg:
                    cmd.append(arg)

            print(f"Launching ComfyUI: {' '.join(cmd)}", flush=True)
            child_env = os.environ.copy()
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8:replace"
            proc = subprocess.Popen(
                cmd,
                cwd=os.path.dirname(os.path.abspath(main_py)),
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            reader = threading.Thread(target=_stream_process_output, args=(proc,), daemon=True)
            reader.start()

            deadline = time.time() + startup_timeout
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"ComfyUI exited prematurely with return code {proc.returncode}")
                try:
                    code, _ = _http_json(f"{server_url}/system_stats", timeout=5)
                    if code == 200:
                        ready = True
                        break
                except Exception:
                    pass
                time.sleep(1.0)

            if not ready:
                raise RuntimeError(f"ComfyUI server did not become ready within {startup_timeout}s")
            print(f"ComfyUI server ready at {server_url}", flush=True)

        def _fetch_object_info(node_type):
            try:
                code, data = _http_json(f"{server_url}/object_info/{urllib.parse.quote(node_type)}", timeout=request_timeout)
                if code == 200 and isinstance(data, dict):
                    return data
            except Exception:
                pass
            return None

        base_api_prompt = convert_ui_workflow_to_api(raw_workflow, object_info_fetcher=_fetch_object_info)

        # If reusing an external server, upload local/job-staged input images so ComfyUI can see them
        if existing_url and input_dir and os.path.isdir(input_dir):
            upload_sub = f"deadline_{uuid.uuid4().hex[:8]}"
            uploaded_cache = {}
            for node_id, node in base_api_prompt.items():
                if not isinstance(node, dict):
                    continue
                if node.get("class_type") in ("LoadImage", "LoadImageMask"):
                    inputs = node.get("inputs", {})
                    img_val = inputs.get("image")
                    if isinstance(img_val, str) and not isinstance(img_val, list):
                        if img_val in uploaded_cache:
                            inputs["image"] = uploaded_cache[img_val]
                        else:
                            candidate = os.path.join(input_dir, img_val)
                            if os.path.isfile(candidate):
                                res = _upload_image_multipart(server_url, candidate, subfolder=upload_sub, timeout=request_timeout)
                                sub = res.get("subfolder", "")
                                name = res.get("name", img_val)
                                new_ref = f"{sub}/{name}" if sub else name
                                uploaded_cache[img_val] = new_ref
                                inputs["image"] = new_ref

        frames = list(range(start_frame, end_frame + 1))
        total_frames = len(frames)
        client_id = uuid.uuid4().hex

        for idx, frame_num in enumerate(frames):
            pct_start = (idx / total_frames) * 100.0
            print(f"COMFY2DEADLINE_STATUS: Rendering output {idx + 1} of {total_frames} (frame {frame_num})", flush=True)
            print(f"COMFY2DEADLINE_PROGRESS: {pct_start:.1f}", flush=True)

            task_prompt = apply_task_overrides(
                base_api_prompt,
                frame_num=frame_num,
                seed_mode=config.get("seed_mode", "randomize"),
                base_seed=config.get("base_seed", 42),
                seed_targets=config.get("seed_targets"),
                filename_prefix=config.get("filename_prefix"),
                output_node_ids=config.get("output_node_ids"),
            )

            code, resp = _http_json(
                f"{server_url}/prompt",
                method="POST",
                payload={"prompt": task_prompt, "client_id": client_id},
                timeout=request_timeout,
            )
            if code != 200 or resp.get("node_errors"):
                raise RuntimeError(f"ComfyUI rejected prompt (HTTP {code}): {json.dumps(resp, indent=2)}")

            prompt_id = resp.get("prompt_id")
            if not prompt_id:
                raise RuntimeError(f"ComfyUI /prompt response missing prompt_id: {resp}")
            print(f"Queued prompt_id={prompt_id} for frame {frame_num}", flush=True)

            history_entry = None
            while True:
                if proc is not None and proc.poll() is not None:
                    raise RuntimeError(f"ComfyUI process terminated unexpectedly (code {proc.returncode}) while rendering prompt {prompt_id}")

                h_code, h_data = _http_json(f"{server_url}/history/{prompt_id}", timeout=request_timeout)
                if h_code == 200 and isinstance(h_data, dict) and prompt_id in h_data:
                    entry = h_data[prompt_id]
                    status = entry.get("status", {})
                    err = _extract_error_from_status(status)
                    if err:
                        raise RuntimeError(f"ComfyUI execution error on frame {frame_num}:\n{err}")

                    if status.get("completed") or entry.get("outputs"):
                        history_entry = entry
                        break
                time.sleep(poll_interval)

            outputs = history_entry.get("outputs", {})
            output_items = _collect_output_items(outputs)
            saved_items = [x for x in output_items if x[2].get("type", "output") == "output"]
            if not saved_items and not output_items:
                raise RuntimeError(f"ComfyUI completed prompt {prompt_id} but reported no outputs.")

            verified_paths = []
            for node_id, group, item in saved_items:
                if existing_url:
                    local_out = _download_view_file(server_url, item, output_dir, timeout=request_timeout)
                    verified_paths.append(local_out)
                else:
                    sub = item.get("subfolder", "").strip("/\\")
                    expected = os.path.join(output_dir, sub, item["filename"]) if sub else os.path.join(output_dir, item["filename"])
                    # Wait briefly for network share flush
                    for _ in range(10):
                        if os.path.isfile(expected):
                            break
                        time.sleep(0.5)
                    if not os.path.isfile(expected):
                        raise RuntimeError(f"Expected output file missing on disk (node {node_id}, {group}): {expected}")
                    verified_paths.append(expected)

            for p in verified_paths:
                print(f"Verified output: {p}", flush=True)

            pct_done = ((idx + 1) / total_frames) * 100.0
            print(f"COMFY2DEADLINE_PROGRESS: {pct_done:.1f}", flush=True)

        print("COMFY2DEADLINE_STATUS: Completed all ComfyUI outputs", flush=True)
        return 0
    finally:
        _terminate_process(proc)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Headless ComfyUI runner for Deadline")
    parser.add_argument("--config", required=True, help="Path to task_config.json")
    args = parser.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        config = json.load(f)

    try:
        exit_code = run_task(config)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
