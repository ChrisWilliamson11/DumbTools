# ComfyUI Deadline Plugin (Comfy2Deadline)

This folder contains the Thinkbox Deadline custom plugin used by the **Comfy2Deadline** DumbTools Blender script.

## 1. Manual Installation to Deadline Repository

1. Locate your Deadline Repository root folder (for example, `\\DeadlineRepository10`).
   *(If you're unsure of the path, open Deadline Monitor and check **Tools -> Repository Options**, or run `deadlinecommand.exe -GetRepositoryPath`.)*
2. Copy the entire `Assets\DeadlinePlugin\ComfyUI` folder into `<DeadlineRepository>\custom\plugins\ComfyUI\`.
3. Verify that the three plugin files sit directly inside that folder (do **not** nest `ComfyUI\ComfyUI\`):
   ```text
   <DeadlineRepository>\custom\plugins\ComfyUI\
   ├── ComfyUI.param
   ├── ComfyUI.py
   └── comfyui_runner.py
   ```

## 2. Configure Plugin in Deadline Monitor

1. Open **Deadline Monitor** and enable **Tools -> Super User Mode**.
2. Go to **Tools -> Configure Plugins -> ComfyUI**.
3. Set **ComfyUI Installation Paths** (`ComfyUIPath`), one path per line, in priority order (supports Windows environment variables like `%LOCALAPPDATA%` and `%USERPROFILE%`). Workers pick the first path containing `ComfyUI\main.py`, `resources\ComfyUI\main.py`, or `main.py`. For example:
   ```text
   C:\ComfyUI_windows_portable
   %LOCALAPPDATA%\Programs\ComfyUI
   \\SERVER\software\ComfyUI_windows_portable
   ```
4. **ComfyUI Desktop setup** (separate app and user data folders):
   - **ComfyUI Installation Paths**: `%LOCALAPPDATA%\Programs\ComfyUI`
   - **ComfyUI Base / User Data Directory**: your ComfyUI Desktop data folder (e.g. `I:\Comfy\ComfyFiles` or `%USERPROFILE%\Documents\ComfyUI`). Workers pass this via `--base-directory` and automatically detect `.venv\Scripts\python.exe` inside it when **ComfyUI Python Executable** is left blank.
   - **Extra Model Paths Config YAML** *(optional)*: path(s) to `extra_models_config.yaml` / `extra_model_paths.yaml` (e.g. `%APPDATA%\ComfyUI\extra_models_config.yaml`) if you store models outside the base directory.
5. Leave **ComfyUI Python Executable** empty for portable builds (`python_embeded\python.exe`) or standard `venv` / `.venv` folders inside the installation or base directory, or set an explicit path if your Python lives elsewhere.
6. Optionally set **Default Output Directory** to a shared network folder fallback and **Extra ComfyUI Arguments** (e.g. `--lowvram`) if needed.
7. If running multiple GPUs/workers on one machine, configure Deadline Worker GPU Affinity so each worker gets its own `--cuda-device` and port (`BasePort + 100 * gpu_index`).

## 3. How Comfy2Deadline Uses It

- Inside Blender, run **DumbTools -> Experimental -> Comfy2Deadline**. This opens the **Comfy2Deadline** panel immediately and also registers the docked panels in **Render Properties -> Comfy2Deadline** and **Image Editor -> Sidebar -> Comfy2Deadline** for the rest of your Blender session.
- Select a workflow preset, set the prompt, source image, optional reference images, network output folder, **Tasks**, and **Batch Size**.
- On **Submit to Deadline**, Comfy2Deadline patches the workflow into ComfyUI API format, stages the images and `workflow_api.json` as Deadline auxiliary files, and submits a job with `Frames=1-(tasks * batch_size)` and `ChunkSize=<batch_size>`.
- Each Deadline worker picks up one task chunk (`batch_size` frames), boots ComfyUI headlessly once (keeping models loaded in VRAM across the batch) pointing `--input-directory` at Deadline's job auxiliary folder and `--output-directory` at your network output folder, generates per-frame seeds and unique `filename_prefix` values, executes the workflow via ComfyUI's `/prompt` API, and verifies the saved output files on disk.
