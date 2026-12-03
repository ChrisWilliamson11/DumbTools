# ComfyUI Deadline Plugin (Comfy2Deadline)

This folder contains the Thinkbox Deadline custom plugin used by the **Comfy2Deadline** DumbTools Blender script.

## 1. Manual Installation to Deadline Repository

1. Locate your Deadline Repository root folder (for example, `\\wlgsrvrnd\DeadlineRepository10`).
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
3. Set **ComfyUI Installation Paths** (`ComfyUIPath`), one path per line, in priority order. For example:
   ```text
   C:\ComfyUI_windows_portable
   D:\AI\ComfyUI
   \\SERVER\software\ComfyUI_windows_portable
   ```
   Workers pick the first path containing `ComfyUI\main.py` (or `main.py`).
4. Leave **ComfyUI Python Executable** empty for portable builds (`python_embeded\python.exe`) or standard `venv` / `.venv` folders inside the install directory, or set an explicit path if your Python lives elsewhere.
5. Optionally set **Default Output Directory** to a shared network folder fallback and **Extra ComfyUI Arguments** (e.g. `--lowvram`) if needed.
6. If running multiple GPUs/workers on one machine, configure Deadline Worker GPU Affinity so each worker gets its own `--cuda-device` and port (`BasePort + 100 * gpu_index`).

## 3. How Comfy2Deadline Uses It

- Inside Blender, run **DumbTools -> Experimental -> Comfy2Deadline**. This opens the **Comfy2Deadline** panel immediately and also registers the docked panels in **Render Properties -> Comfy2Deadline** and **Image Editor -> Sidebar -> Comfy2Deadline** for the rest of your Blender session.
- Select a workflow preset, set the prompt, source image, optional reference images, network output folder, and number of outputs.
- On **Submit to Deadline**, Comfy2Deadline patches the workflow into ComfyUI API format, stages the images and `workflow_api.json` as Deadline auxiliary files, and submits a job with `Frames=1-<num_outputs>` and `ChunkSize=1`.
- Each Deadline worker picks up an individual output frame, boots ComfyUI headlessly pointing `--input-directory` at Deadline's job auxiliary folder and `--output-directory` at your network output folder, generates a per-frame seed and unique `filename_prefix`, executes the workflow via ComfyUI's `/prompt` API, and verifies the saved output file on disk.
