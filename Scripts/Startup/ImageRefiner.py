# Tooltip: Custom Image Refiner editor with layered Blender compositor graph & ComfyUI area refinement

from collections import OrderedDict
import copy
import datetime
import json
import math
import mimetypes
import os
import queue
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import numpy as np

try:
    import blf
    import bpy
    import gpu
    from bpy.app.handlers import persistent
    from bpy.props import (
        BoolProperty,
        CollectionProperty,
        EnumProperty,
        FloatProperty,
        IntProperty,
        PointerProperty,
        StringProperty,
    )
    from bpy_extras.io_utils import ExportHelper, ImportHelper
    from gpu_extras.batch import batch_for_shader
except ImportError:
    blf = None
    bpy = None
    gpu = None
    persistent = None
    ExportHelper = object
    ImportHelper = object


# ---------------------------------------------------------------------------
# Constants & Pure-Python Helpers
# ---------------------------------------------------------------------------

def _resolve_ext_root():
    getter = globals().get("get_ext_root")
    if callable(getter):
        return getter()
    if "__file__" in globals():
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.getcwd()


_LIB_DIR = os.path.join(_resolve_ext_root(), "Scripts", "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import dumb_ui  # noqa: E402

TREE_ID = "DUMB_ImageRefinerTree"
TEMP_IMG_PREFIX = ".__ir_"
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga",
    ".tif", ".tiff", ".exr", ".hdr",
}

BLEND_MODES = (
    ("NORMAL", "Normal", "MIX"),
    ("MULTIPLY", "Multiply", "MULTIPLY"),
    ("SCREEN", "Screen", "SCREEN"),
    ("ADD", "Add", "ADD"),
    ("OVERLAY", "Overlay", "OVERLAY"),
    ("DARKEN", "Darken", "DARKEN"),
    ("LIGHTEN", "Lighten", "LIGHTEN"),
    ("SOFT_LIGHT", "Soft Light", "SOFT_LIGHT"),
    ("COLOR", "Color", "COLOR"),
)
BLEND_MODE_LABELS = {m[0]: m[1] for m in BLEND_MODES}
BLEND_MODE_COMP_OP = {m[0]: m[2] for m in BLEND_MODES}

TOOL_SELECT = "SELECT"
TOOL_REFINE_BOX = "REFINE_BOX"
TOOL_TRANSFORM = "TRANSFORM"
TOOL_MASK_PAINT = "MASK_PAINT"


def _clamp01(v):
    return max(0.0, min(1.0, float(v)))


def _natural_sort_key(text):
    return [
        int(tok) if tok.isdigit() else tok.lower()
        for tok in re.split(r"(\d+)", str(text or ""))
    ]


def uv_to_pixel_bbox(bbox_uv, width, height):
    """Convert normalized bottom-left UV [u0, v0, u1, v1] to clamped pixel bounds (px0, py0, px1, py1)."""
    w = max(1, int(width))
    h = max(1, int(height))
    u0, v0, u1, v1 = [float(x) for x in bbox_uv]
    ua, ub = min(u0, u1), max(u0, u1)
    va, vb = min(v0, v1), max(v0, v1)
    ua = _clamp01(ua)
    ub = _clamp01(ub)
    va = _clamp01(va)
    vb = _clamp01(vb)

    px0 = max(0, min(w - 1, int(round(ua * w))))
    py0 = max(0, min(h - 1, int(round(va * h))))
    px1 = max(px0 + 1, min(w, int(round(ub * w))))
    py1 = max(py0 + 1, min(h, int(round(vb * h))))
    return (px0, py0, px1, py1)


def pixel_to_uv_bbox(px_bbox, width, height):
    """Convert pixel bounds (px0, py0, px1, py1) to clamped normalized UV [u0, v0, u1, v1]."""
    w = max(1.0, float(width))
    h = max(1.0, float(height))
    px0, py0, px1, py1 = [float(x) for x in px_bbox]
    xa, xb = max(0.0, min(w, min(px0, px1))), max(0.0, min(w, max(px0, px1)))
    ya, yb = max(0.0, min(h, min(py0, py1))), max(0.0, min(h, max(py0, py1)))
    if xb - xa < 1.0:
        xb = min(w, xa + 1.0)
    if yb - ya < 1.0:
        yb = min(h, ya + 1.0)
    return [xa / w, ya / h, xb / w, yb / h]


def _resolve_ext_root():
    getter = globals().get("get_ext_root")
    if callable(getter):
        return getter()
    if "__file__" in globals():
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.getcwd()


def _get_workflows_dir():
    return os.path.join(_resolve_ext_root(), "Assets", "ComfyWorkflows")


def _get_deadline_path():
    default_path = r"\\wlgsrvrnd\DeadlineRepository10\bin\Windows\64bit\deadlinecommand.exe"
    getter = globals().get("get_dumbtools_prefs")
    if callable(getter):
        try:
            prefs = getter()
            return getattr(prefs, "deadline_path", default_path) or default_path
        except Exception:
            pass
    return default_path


# ---------------------------------------------------------------------------
# Pure-Python ComfyUI Workflow & Output Locator (Comfy2Deadline Compatible)
# ---------------------------------------------------------------------------

NON_EXECUTABLE_NODE_TYPES = {"MarkdownNote", "Note", "ImageCompare"}
NON_SERIALIZED_WIDGET_KEYS = {"upload", "control_after_generate"}

COMMON_WIDGET_ORDER = {
    "LoadImage": ["image", "upload"],
    "LoadImageMask": ["image", "channel", "upload"],
    "SaveImage": ["filename_prefix"],
    "PreviewImage": [],
    "KSampler": ["seed", "control_after_generate", "steps", "cfg", "sampler_name", "scheduler", "denoise"],
    "KSamplerAdvanced": [
        "add_noise",
        "noise_seed",
        "control_after_generate",
        "steps",
        "cfg",
        "sampler_name",
        "scheduler",
        "start_at_step",
        "end_at_step",
        "return_with_leftover_noise",
    ],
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
    "JSONOutputList": ["jsonpath", "json"],
    "ComfySwitchNode": ["switch"],
}


def _wrap_widget_value(value):
    if isinstance(value, list):
        return {"__value__": value}
    return value


def convert_ui_workflow_to_api(wf_data):
    """Convert a ComfyUI UI workflow dict into ComfyUI API prompt format."""
    if not isinstance(wf_data, dict):
        raise ValueError("Workflow JSON must be a dictionary.")

    if "nodes" not in wf_data:
        return copy.deepcopy(wf_data)

    nodes_list = wf_data.get("nodes", [])
    links_list = wf_data.get("links", [])

    link_map = {}
    for link in links_list:
        if isinstance(link, (list, tuple)) and len(link) >= 5:
            link_map[link[0]] = [str(link[1]), int(link[2])]

    skipped_ids = set()
    for node in nodes_list:
        nid = str(node.get("id"))
        ntype = node.get("type", "")
        mode = node.get("mode", 0)
        if ntype in NON_EXECUTABLE_NODE_TYPES or mode in (2, 4):
            skipped_ids.add(nid)

    api_prompt = {}
    for node in nodes_list:
        nid = str(node.get("id"))
        if nid in skipped_ids:
            continue
        ntype = node.get("type")
        if not ntype:
            continue

        inputs = {}
        widgets_named = node.get("widgets_values_named")
        if isinstance(widgets_named, dict) and widgets_named:
            for key, val in widgets_named.items():
                if key not in NON_SERIALIZED_WIDGET_KEYS:
                    inputs[key] = _wrap_widget_value(copy.deepcopy(val))
        else:
            widgets_vals = node.get("widgets_values")
            if isinstance(widgets_vals, dict):
                for key, val in widgets_vals.items():
                    if key not in NON_SERIALIZED_WIDGET_KEYS:
                        inputs[key] = _wrap_widget_value(copy.deepcopy(val))
            elif isinstance(widgets_vals, list) and widgets_vals:
                ordered_names = COMMON_WIDGET_ORDER.get(ntype)
                if ordered_names:
                    for key, val in zip(ordered_names, widgets_vals):
                        if key not in NON_SERIALIZED_WIDGET_KEYS:
                            inputs[key] = _wrap_widget_value(copy.deepcopy(val))

        for inp in node.get("inputs", []):
            inp_name = inp.get("name")
            link_id = inp.get("link")
            if inp_name and link_id is not None and link_id in link_map:
                origin_id, origin_slot = link_map[link_id]
                if origin_id not in skipped_ids:
                    inputs[inp_name] = [origin_id, origin_slot]

        entry = {"inputs": inputs, "class_type": ntype}
        title = node.get("title")
        if title:
            entry["_meta"] = {"title": title}
        api_prompt[nid] = entry

    return api_prompt


def auto_detect_preset(wf_data, filename="custom_workflow.json"):
    """Heuristically build a preset descriptor for a workflow without a .preset.json sidecar."""
    api = convert_ui_workflow_to_api(wf_data)
    stem = os.path.splitext(os.path.basename(filename))[0]

    prompt_target = None
    source_target = None
    output_target = None
    seeds = []
    ref_targets = []

    for nid, node in api.items():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type", "")
        inputs = node.get("inputs", {})
        title = node.get("_meta", {}).get("title", "").lower()

        if prompt_target is None:
            if (
                ctype in ("PrimitiveStringMultiline", "PrimitiveString")
                and ("user" in title or "prompt" in title)
                and "system" not in title
                and "task" not in title
            ):
                prompt_target = {"node_id": nid, "input_name": "value"}
            elif ctype == "CLIPTextEncode" and "negative" not in title:
                prompt_target = {"node_id": nid, "input_name": "text"}

        if source_target is None and ctype in ("LoadImage", "LoadImageMask"):
            source_target = {"node_id": nid, "input_name": "image"}

        if output_target is None and ctype in ("SaveImage", "SaveVideo", "VHS_VideoCombine") and "filename_prefix" in inputs:
            output_target = {"node_id": nid, "input_name": "filename_prefix"}

        if "seed" in inputs and not isinstance(inputs["seed"], list):
            seeds.append({"node_id": nid, "input_name": "seed"})
        elif "noise_seed" in inputs and not isinstance(inputs["noise_seed"], list):
            seeds.append({"node_id": nid, "input_name": "noise_seed"})
        elif "sampling_mode.seed" in inputs and not isinstance(inputs["sampling_mode.seed"], list):
            seeds.append({"node_id": nid, "input_name": "sampling_mode.seed"})

        if ctype == "TextGenerateV2":
            ref_targets.append({"node_id": nid, "input_prefix": "images.image", "start_index": 2})
        elif ctype in ("MiniMaxH3ImageConditioning", "PH3ImageConditioning"):
            ref_targets.append({"node_id": nid, "input_prefix": "images.image_", "start_index": 2})

    return {
        "id": stem,
        "name": stem.replace("_", " "),
        "description": f"Auto-detected preset from {os.path.basename(filename)}",
        "workflow": os.path.basename(filename),
        "prompt": prompt_target,
        "source_image": source_target,
        "reference_images": {"max_count": 4, "targets": ref_targets} if ref_targets else {"max_count": 0, "targets": []},
        "output": output_target,
        "seeds": seeds,
        "extra_params": [],
    }


def discover_presets(workflows_dir):
    """Discover workflow presets in workflows_dir (reading .preset.json sidecars when present)."""
    presets = []
    if not workflows_dir or not os.path.isdir(workflows_dir):
        return presets

    for fname in sorted(os.listdir(workflows_dir)):
        if not fname.lower().endswith(".json") or fname.lower().endswith(".preset.json"):
            continue
        wf_path = os.path.join(workflows_dir, fname)
        stem = fname[:-5]
        sidecar_path = os.path.join(workflows_dir, f"{stem}.preset.json")

        if os.path.isfile(sidecar_path):
            try:
                with open(sidecar_path, "r", encoding="utf-8") as f:
                    preset = json.load(f)
                preset.setdefault("id", stem)
                preset.setdefault("name", stem.replace("_", " "))
                preset.setdefault("workflow", fname)
                preset["workflow_path"] = os.path.join(workflows_dir, preset["workflow"])
                preset["sidecar_path"] = sidecar_path
                presets.append(preset)
                continue
            except Exception as exc:
                print(f"ImageRefiner: Failed to load preset sidecar '{sidecar_path}': {exc}")

        try:
            with open(wf_path, "r", encoding="utf-8") as f:
                wf_data = json.load(f)
            preset = auto_detect_preset(wf_data, fname)
            preset["workflow_path"] = wf_path
            preset["sidecar_path"] = None
            presets.append(preset)
        except Exception as exc:
            print(f"ImageRefiner: Failed to inspect workflow '{wf_path}': {exc}")

    return presets


def extract_preset_defaults(wf_data, preset):
    """Extract default prompt and extra_param values from a template workflow."""
    api = convert_ui_workflow_to_api(wf_data)
    defaults = {"prompt": "", "filename_prefix": "refine_edit", "extra_params": {}}

    prompt_spec = preset.get("prompt") or {}
    p_nid = str(prompt_spec.get("node_id", ""))
    p_key = prompt_spec.get("input_name", "")
    if p_nid in api and p_key:
        val = api[p_nid].get("inputs", {}).get(p_key)
        if isinstance(val, str):
            defaults["prompt"] = val

    out_spec = preset.get("output") or {}
    o_nid = str(out_spec.get("node_id", ""))
    o_key = out_spec.get("input_name", "")
    if o_nid in api and o_key:
        val = api[o_nid].get("inputs", {}).get(o_key)
        if isinstance(val, str) and val:
            defaults["filename_prefix"] = val

    for param in preset.get("extra_params", []):
        key = param.get("key")
        nid = str(param.get("node_id", ""))
        inp = param.get("input_name", "")
        val = param.get("default")
        if nid in api and inp and inp in api[nid].get("inputs", {}):
            val = api[nid]["inputs"][inp]
        if key:
            defaults["extra_params"][key] = val

    return defaults


def _next_numeric_node_id(api_prompt):
    max_id = 0
    for key in api_prompt.keys():
        try:
            max_id = max(max_id, int(key))
        except (TypeError, ValueError):
            pass
    return max_id + 1


def build_patched_api_workflow(
    wf_data,
    preset,
    prompt_text,
    source_image_filename,
    ref_image_filenames,
    filename_prefix,
    extra_param_values=None,
    batch_count=None,
):
    """Convert wf_data to API format and apply prompt, source, reference images, output prefix, and extra params."""
    api_prompt = convert_ui_workflow_to_api(wf_data)

    prompt_spec = preset.get("prompt")
    if prompt_spec and prompt_text is not None:
        nid = str(prompt_spec["node_id"])
        inp = prompt_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Prompt node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = prompt_text

    source_spec = preset.get("source_image")
    if source_spec and source_image_filename:
        nid = str(source_spec["node_id"])
        inp = source_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Source image node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = source_image_filename

    ref_cfg = preset.get("reference_images") or {}
    targets = ref_cfg.get("targets") or []
    max_count = int(ref_cfg.get("max_count", len(ref_image_filenames)))
    if ref_image_filenames:
        if not targets:
            raise ValueError("This workflow preset does not support additional reference images.")
        if len(ref_image_filenames) > max_count:
            raise ValueError(f"At most {max_count} reference images are supported by this preset.")

        next_id = _next_numeric_node_id(api_prompt)
        for idx, ref_name in enumerate(ref_image_filenames):
            new_nid = str(next_id + idx)
            pic_num = idx + 2
            api_prompt[new_nid] = {
                "inputs": {"image": ref_name},
                "class_type": "LoadImage",
                "_meta": {"title": f"Load Image (<Picture {pic_num}>)"},
            }
            for target in targets:
                t_nid = str(target["node_id"])
                if t_nid not in api_prompt:
                    raise ValueError(f"Reference target node ID '{t_nid}' not found in workflow.")
                slot_index = int(target.get("start_index", 2)) + idx
                slot_name = f"{target['input_prefix']}{slot_index}"
                api_prompt[t_nid]["inputs"][slot_name] = [new_nid, 0]

    if extra_param_values:
        for param in preset.get("extra_params", []):
            key = param.get("key")
            if key not in extra_param_values:
                continue
            nid = str(param["node_id"])
            inp = param["input_name"]
            if nid in api_prompt:
                api_prompt[nid]["inputs"][inp] = extra_param_values[key]

    out_spec = preset.get("output")
    if out_spec and filename_prefix:
        nid = str(out_spec["node_id"])
        inp = out_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Output node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = filename_prefix

    pb = preset.get("prompt_batch")
    if isinstance(pb, dict) and pb.get("mode") == "json_keys":
        count = max(1, int(batch_count if batch_count is not None else pb.get("default_count", 4)))
        kp = pb.get("key_prefix", "p")
        keys_str = ", ".join(f'"{kp}{i}"' for i in range(1, count + 1))
        last_key = f"{kp}{count}"
        for target in pb.get("targets", []):
            t_nid = str(target.get("node_id", ""))
            t_inp = target.get("input_name", "")
            if t_nid in api_prompt and t_inp in api_prompt[t_nid].get("inputs", {}):
                val = api_prompt[t_nid]["inputs"][t_inp]
                if isinstance(val, str):
                    val = (
                        val.replace("{batch_count}", str(count))
                        .replace("{batch_keys}", keys_str)
                        .replace("{batch_last_key}", last_key)
                    )
                    api_prompt[t_nid]["inputs"][t_inp] = val

    return api_prompt


def format_image_token(preset, index_1based):
    ref_cfg = (preset or {}).get("reference_images") or {}
    fmt = ref_cfg.get("token_format") or "<Picture {n}>"
    try:
        return fmt.format(n=int(index_1based))
    except Exception:
        return f"<Picture {int(index_1based)}>"


def order_pools(pools):
    cleaned = []
    seen = set()
    for p in pools or []:
        name = (p or "").strip()
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    real = [p for p in cleaned if p.lower() != "none"]
    nones = [p for p in cleaned if p.lower() == "none"]
    return (real + nones) or ["none"]


def crop_megapixels(width, height):
    """Return exact megapixels corresponding to (width x height) pixels."""
    return max(0.01, (max(1, int(width)) * max(1, int(height))) / (1024.0 * 1024.0))


def compute_output_dimensions(src_w, src_h, megapixels, multiple=32):
    if not src_w or not src_h or src_w <= 0 or src_h <= 0:
        return None
    total = int(float(megapixels) * 1024 * 1024)
    if total <= 0:
        return None
    scale_by = math.sqrt(total / (src_w * src_h))
    w = max(1, round(src_w * scale_by))
    h = max(1, round(src_h * scale_by))
    if multiple and multiple > 1:
        mw = (w // multiple) * multiple
        mh = (h // multiple) * multiple
        if mw > 0 and mh > 0:
            w, h = mw, mh
    return (w, h)


def find_matching_outputs(output_dir, filename_prefix):
    """Scan output_dir (and immediate subfolders) for ComfyUI outputs matching filename_prefix."""
    if not output_dir or not filename_prefix or not os.path.isdir(output_dir):
        return []
    prefix_l = filename_prefix.strip().lower()
    if not prefix_l:
        return []

    matches = []

    def _scan_dir(dpath):
        try:
            with os.scandir(dpath) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in IMAGE_EXTS:
                        continue
                    stem_l = os.path.splitext(entry.name)[0].lower()
                    if stem_l == prefix_l or stem_l.startswith(prefix_l + "_"):
                        matches.append(os.path.normpath(entry.path))
        except OSError:
            pass

    _scan_dir(output_dir)
    try:
        with os.scandir(output_dir) as it:
            for entry in it:
                if entry.is_dir():
                    _scan_dir(entry.path)
    except OSError:
        pass

    matches.sort(key=lambda p: _natural_sort_key(os.path.basename(p)))
    return matches


# ---------------------------------------------------------------------------
# Pure-Python Direct ComfyUI HTTP API Helpers
# ---------------------------------------------------------------------------

MAX_SEED_VALUE = 2147483647
AUTO_SEED_KEYS = ("seed", "noise_seed", "sampling_mode.seed")
FILE_OUTPUT_GROUPS = ("images", "gifs", "videos", "audio")


def comfy_http_json(url, method="GET", payload=None, timeout=60):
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


def comfy_test_connection(server_url, timeout=5):
    url = (server_url or "").strip().rstrip("/")
    if not url:
        return False, "Server URL is empty."
    try:
        code, data = comfy_http_json(f"{url}/system_stats", timeout=timeout)
        if code == 200:
            ver = (data.get("system") or {}).get("comfyui_version", "")
            return True, f"Connected ({ver})" if ver else "Connected"
        return False, f"HTTP {code}"
    except Exception as exc:
        return False, str(exc)


def comfy_upload_image(server_url, local_path, subfolder="image_refiner", timeout=60):
    boundary = f"----ImageRefiner{uuid.uuid4().hex}"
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


def comfy_download_view_file(server_url, item, output_dir, timeout=60):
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
    return os.path.normpath(target_path)


def _compute_seed(seed_mode, base_seed, frame_num):
    mode = (seed_mode or "randomize").lower()
    if mode == "fixed":
        return int(base_seed)
    if mode == "increment":
        return (int(base_seed) + (int(frame_num) - 1)) % (MAX_SEED_VALUE + 1)
    return random.randint(0, MAX_SEED_VALUE)


def comfy_apply_task_overrides(
    api_prompt,
    frame_num,
    seed_mode="randomize",
    base_seed=42,
    seed_targets=None,
    filename_prefix=None,
    output_node_ids=None,
):
    """Return a deep-copied API prompt patched with per-output seed and filename_prefix."""
    patched = copy.deepcopy(api_prompt)
    frame_suffix = f"_{int(frame_num):04d}"

    if seed_targets:
        for target in seed_targets:
            if not isinstance(target, (list, tuple)) or len(target) < 2:
                continue
            nid, key = str(target[0]), target[1]
            node = patched.get(nid)
            if node and isinstance(node.get("inputs"), dict):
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


def comfy_collect_output_items(outputs_dict):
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


def comfy_extract_error(status):
    messages = status.get("messages", [])
    details = []
    for msg in messages:
        if isinstance(msg, (list, tuple)) and len(msg) >= 2 and msg[0] in ("execution_error", "execution_interrupted"):
            payload = msg[1] if isinstance(msg[1], dict) else {"detail": msg[1]}
            node_id = payload.get("node_id", "?")
            node_type = payload.get("node_type", "?")
            exc_msg = payload.get("exception_message", str(payload))
            details.append(f"Node {node_id} ({node_type}): {exc_msg}")
    if details:
        return "\n".join(details)
    if status.get("status_str") == "error":
        return json.dumps(status, indent=2)
    return None


# ---------------------------------------------------------------------------
# Pure-Numpy Image Resizing & Feathered Compositing
# ---------------------------------------------------------------------------

def _resize_rgba_bilinear(img_rgba, target_w, target_h):
    """Resize a (H, W, 4) float32 array to (target_h, target_w, 4) using pure numpy."""
    src_h, src_w = img_rgba.shape[:2]
    tw = max(1, int(target_w))
    th = max(1, int(target_h))
    if src_w == tw and src_h == th:
        return img_rgba.astype(np.float32, copy=False)

    x_coords = np.linspace(0.0, max(0, src_w - 1), tw, dtype=np.float32)
    y_coords = np.linspace(0.0, max(0, src_h - 1), th, dtype=np.float32)
    x0 = np.floor(x_coords).astype(np.int32)
    y0 = np.floor(y_coords).astype(np.int32)
    x1 = np.minimum(x0 + 1, src_w - 1)
    y1 = np.minimum(y0 + 1, src_h - 1)

    wx = (x_coords - x0)[None, :, None]
    wy = (y_coords - y0)[:, None, None]

    tl = img_rgba[y0[:, None], x0[None, :]]
    tr = img_rgba[y0[:, None], x1[None, :]]
    bl = img_rgba[y1[:, None], x0[None, :]]
    br = img_rgba[y1[:, None], x1[None, :]]

    top = tl * (1.0 - wx) + tr * wx
    bot = bl * (1.0 - wx) + br * wx
    return (top * (1.0 - wy) + bot * wy).astype(np.float32, copy=False)


def _compute_feather_mask(patch_w, patch_h, feather_px):
    """Return a (patch_h, patch_w) float32 smoothstep feather mask in [0, 1]."""
    f = float(max(0.0, feather_px))
    if f <= 0.5:
        return np.ones((patch_h, patch_w), dtype=np.float32)
    fx = min(f, patch_w * 0.5)
    fy = min(f, patch_h * 0.5)

    xs = np.arange(patch_w, dtype=np.float32) + 0.5
    ys = np.arange(patch_h, dtype=np.float32) + 0.5
    dx = np.minimum(xs, patch_w - xs)
    dy = np.minimum(ys, patch_h - ys)

    tx = np.clip(dx / max(1e-4, fx), 0.0, 1.0)
    ty = np.clip(dy / max(1e-4, fy), 0.0, 1.0)
    sx = tx * tx * (3.0 - 2.0 * tx)
    sy = ty * ty * (3.0 - 2.0 * ty)
    return (sy[:, None] * sx[None, :]).astype(np.float32, copy=False)


def _blend_rgb(base_rgb, top_rgb, blend_mode):
    mode = str(blend_mode or "NORMAL").upper()
    if mode == "MULTIPLY":
        return base_rgb * top_rgb
    if mode == "SCREEN":
        return 1.0 - (1.0 - base_rgb) * (1.0 - top_rgb)
    if mode == "ADD":
        return np.clip(base_rgb + top_rgb, 0.0, 1.0)
    if mode == "DARKEN":
        return np.minimum(base_rgb, top_rgb)
    if mode == "LIGHTEN":
        return np.maximum(base_rgb, top_rgb)
    if mode == "OVERLAY":
        return np.where(
            base_rgb < 0.5,
            2.0 * base_rgb * top_rgb,
            1.0 - 2.0 * (1.0 - base_rgb) * (1.0 - top_rgb),
        )
    if mode == "SOFT_LIGHT":
        return (1.0 - 2.0 * top_rgb) * (base_rgb * base_rgb) + 2.0 * top_rgb * base_rgb
    if mode == "COLOR":
        lum_b = 0.2126 * base_rgb[..., 0] + 0.7152 * base_rgb[..., 1] + 0.0722 * base_rgb[..., 2]
        lum_t = 0.2126 * top_rgb[..., 0] + 0.7152 * top_rgb[..., 1] + 0.0722 * top_rgb[..., 2]
        out = top_rgb + (lum_b - lum_t)[..., None]
        return np.clip(out, 0.0, 1.0)
    return top_rgb


def stamp_mask_falloff_dab(accum_arr, cx, cy, radius_px, hardness=0.25):
    """Stamp max radial falloff [0..1] into a 2D stroke accumulator array."""
    mh, mw = accum_arr.shape[:2]
    r = max(1.0, float(radius_px))
    x0 = max(0, int(math.floor(cx - r - 1.0)))
    x1 = min(mw, int(math.ceil(cx + r + 1.0)))
    y0 = max(0, int(math.floor(cy - r - 1.0)))
    y1 = min(mh, int(math.ceil(cy + r + 1.0)))
    if x1 <= x0 or y1 <= y0:
        return accum_arr

    xs = (np.arange(x0, x1, dtype=np.float32) + 0.5 - float(cx))[None, :]
    ys = (np.arange(y0, y1, dtype=np.float32) + 0.5 - float(cy))[:, None]
    dist = np.sqrt(xs * xs + ys * ys) / r

    h = _clamp01(hardness)
    if h >= 0.999:
        falloff = (dist <= 1.0).astype(np.float32)
    else:
        t = np.clip((1.0 - dist) / max(1e-4, 1.0 - h), 0.0, 1.0)
        falloff = t * t * (3.0 - 2.0 * t)
        falloff = np.where(dist >= 1.0, 0.0, falloff).astype(np.float32)

    accum_arr[y0:y1, x0:x1] = np.maximum(accum_arr[y0:y1, x0:x1], falloff)
    return accum_arr


def stamp_mask_falloff_stroke(accum_arr, p0, p1, radius_px, hardness=0.25):
    """Interpolate max radial falloff along segment p0 -> p1 without compounding."""
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 1e-4:
        return stamp_mask_falloff_dab(accum_arr, x1, y1, radius_px, hardness=hardness)
    step = max(1.0, float(radius_px) * 0.2)
    n_steps = max(1, int(math.ceil(dist / step)))
    for i in range(1, n_steps + 1):
        t = i / n_steps
        stamp_mask_falloff_dab(
            accum_arr,
            x0 + (x1 - x0) * t,
            y0 + (y1 - y0) * t,
            radius_px,
            hardness=hardness,
        )
    return accum_arr


def apply_stroke_mask(base_mask, accum_arr, out_mask, value=0.0, strength=0.85):
    """Blend base_mask toward value using accumulated stroke falloff * strength."""
    eff = np.clip(accum_arr * _clamp01(strength), 0.0, 1.0)
    out_mask[:] = np.clip(base_mask * (1.0 - eff) + float(value) * eff, 0.0, 1.0)
    return out_mask


def paint_mask_dab(mask_arr, cx, cy, radius_px, value=0.0, hardness=0.25, strength=0.85):
    """Stamp a single soft radial brush dab onto a 2D (H, W) float32 mask array in [0, 1]."""
    accum = np.zeros_like(mask_arr)
    stamp_mask_falloff_dab(accum, cx, cy, radius_px, hardness=hardness)
    return apply_stroke_mask(mask_arr, accum, mask_arr, value=value, strength=strength)


def paint_mask_stroke(mask_arr, p0, p1, radius_px, value=0.0, hardness=0.25, strength=0.85):
    """Paint a smooth non-compounding stroke along segment p0 -> p1."""
    base = mask_arr.copy()
    accum = np.zeros_like(mask_arr)
    stamp_mask_falloff_dab(accum, p0[0], p0[1], radius_px, hardness=hardness)
    stamp_mask_falloff_stroke(accum, p0, p1, radius_px, hardness=hardness)
    return apply_stroke_mask(base, accum, mask_arr, value=value, strength=strength)


def composite_patch_rgba(
    canvas_rgba,
    patch_rgba,
    px_bbox,
    opacity=1.0,
    blend_mode="NORMAL",
    feather_px=0.0,
    mask_arr=None,
):
    """Composite patch_rgba (bottom-up HxWx4 float32) onto canvas_rgba in-place at px_bbox=(px0, py0, px1, py1)."""
    ch, cw = canvas_rgba.shape[:2]
    px0, py0, px1, py1 = [int(v) for v in px_bbox]
    px0 = max(0, min(cw - 1, px0))
    py0 = max(0, min(ch - 1, py0))
    px1 = max(px0 + 1, min(cw, px1))
    py1 = max(py0 + 1, min(ch, py1))

    pw = px1 - px0
    ph = py1 - py0
    resized = _resize_rgba_bilinear(patch_rgba, pw, ph)
    fmask = _compute_feather_mask(pw, ph, feather_px)
    if mask_arr is not None:
        m_rgba = np.repeat(mask_arr[..., None], 4, axis=2).astype(np.float32, copy=False)
        m_resized = _resize_rgba_bilinear(m_rgba, pw, ph)[..., 0]
        fmask = fmask * np.clip(m_resized, 0.0, 1.0)
    eff_alpha = np.clip(resized[..., 3] * fmask * float(opacity), 0.0, 1.0)[..., None]

    dst = canvas_rgba[py0:py1, px0:px1]
    blended_rgb = _blend_rgb(dst[..., :3], resized[..., :3], blend_mode)
    dst[..., :3] = dst[..., :3] * (1.0 - eff_alpha) + blended_rgb * eff_alpha
    dst[..., 3:4] = np.clip(dst[..., 3:4] + eff_alpha * (1.0 - dst[..., 3:4]), 0.0, 1.0)
    return canvas_rgba


# ---------------------------------------------------------------------------
# Everything below requires Blender (bpy / gpu / blf)
# ---------------------------------------------------------------------------

if bpy is not None:

    # -----------------------------------------------------------------------
    # Shared UI & Texture Helpers (via Scripts/lib/dumb_ui.py)
    # -----------------------------------------------------------------------

    THEME = dumb_ui.THEME
    UI = dumb_ui.UI
    find_hit = dumb_ui.find_hit
    TextureCache = dumb_ui.TextureCache

    def _cleanup_all_temp_images():
        dumb_ui.cleanup_temp_images(TEMP_IMG_PREFIX)

    def _load_file_rgba_numpy(filepath):
        """Load image file into (H, W, 4) float32 numpy array (bottom-up)."""
        abs_p = os.path.normpath(bpy.path.abspath(filepath))
        if not os.path.isfile(abs_p):
            raise ValueError(f"Image file not found: {filepath}")
        img = bpy.data.images.load(abs_p, check_existing=False)
        try:
            w, h = int(img.size[0]), int(img.size[1])
            if w <= 0 or h <= 0:
                raise ValueError(f"Invalid image dimensions for {filepath}")
            arr = np.empty(w * h * 4, dtype=np.float32)
            img.pixels.foreach_get(arr)
            return arr.reshape((h, w, 4))
        finally:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass

    def _load_blender_image_rgba_numpy(img_name, scene=None):
        img = bpy.data.images.get(img_name)
        if img is None:
            raise ValueError(f"Blender image '{img_name}' not found.")
        if img_name == "Render Result" or img.type == "RENDER_RESULT":
            tmp_png = os.path.join(tempfile.gettempdir(), f"ir_rr_np_{os.getpid()}.png")
            img.save_render(filepath=tmp_png, scene=scene or bpy.context.scene)
            return _load_file_rgba_numpy(tmp_png)
        w, h = int(img.size[0]), int(img.size[1])
        if w <= 0 or h <= 0:
            raise ValueError(f"Blender image '{img_name}' has no pixel data.")
        arr = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(arr)
        return arr.reshape((h, w, 4))

    def _save_numpy_rgba_to_png(arr_rgba, out_path, scene=None):
        h, w = arr_rgba.shape[:2]
        img = bpy.data.images.new(f"{TEMP_IMG_PREFIX}export", width=w, height=h, alpha=True)
        try:
            flat = np.clip(arr_rgba, 0.0, 1.0).astype(np.float32, copy=False).ravel()
            img.pixels.foreach_set(flat)
            img.filepath_raw = out_path
            img.file_format = "PNG"
            img.save()
        finally:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # Data Model & State Persistence
    # -----------------------------------------------------------------------

    def _make_layer(
        name,
        kind="IMAGE",
        source_mode="FILE",
        filepath="",
        blender_image_name="",
        bbox_uv=None,
        opacity=1.0,
        blend_mode="NORMAL",
        feather=0.0,
        job_id="",
        prompt="",
        output_dir="",
        filename_prefix="",
        variants=None,
        active_variant=0,
        pending_confirm=False,
        mask_image_name="",
    ):
        return {
            "id": uuid.uuid4().hex[:10],
            "name": str(name),
            "kind": str(kind),
            "visible": True,
            "opacity": _clamp01(opacity),
            "blend_mode": str(blend_mode or "NORMAL"),
            "feather": max(0.0, float(feather)),
            "bbox_uv": list(bbox_uv) if bbox_uv else [0.0, 0.0, 1.0, 1.0],
            "source_mode": str(source_mode or "FILE"),
            "filepath": str(filepath or ""),
            "blender_image_name": str(blender_image_name or ""),
            "job_id": str(job_id or ""),
            "prompt": str(prompt or ""),
            "output_dir": str(output_dir or ""),
            "filename_prefix": str(filename_prefix or ""),
            "variants": list(variants or []),
            "active_variant": int(active_variant or 0),
            "pending_confirm": bool(pending_confirm),
            "mask_image_name": str(mask_image_name or ""),
        }

    class RefinerState:
        def __init__(self):
            self.source_mode = "FILE"
            self.source_path = ""
            self.source_image_name = ""
            self.canvas_w = 0
            self.canvas_h = 0
            self.layers = []
            self.active_layer_idx = 0
            self.pending_jobs = []
            self.refine_box_uv = None  # [u0, v0, u1, v1] or None
            self.tool = TOOL_SELECT
            self.before_after = False
            self.auto_check_outputs = True
            self.auto_sync_comp = True
            self.brush_radius = 45.0
            self.brush_hardness = 0.25
            self.brush_strength = 0.85
            self.brush_erase = True
            self.mask_arrays = {}    # layer_id -> 2D float32 numpy array (H, W)
            self.mask_textures = {}  # layer_id -> GPUTexture
            self.pan_x = 0.0
            self.pan_y = 0.0
            self.zoom = 1.0
            self.need_fit = True
            self.hover_kind = ""
            self.hover_data = {}
            self.pressed_kind = ""
            self.cursor_canvas_px = None
            self.cursor_screen = None
            self.status_msg = ""
            self.tex_cache = TextureCache(temp_prefix=TEMP_IMG_PREFIX, max_items=48)
            self.layer_scroll = 0.0
            self.job_scroll = 0.0

        def reset_empty(self):
            self.source_mode = "FILE"
            self.source_path = ""
            self.source_image_name = ""
            self.canvas_w = 0
            self.canvas_h = 0
            self.layers = []
            self.active_layer_idx = 0
            self.pending_jobs = []
            self.refine_box_uv = None
            self.before_after = False
            self.mask_arrays.clear()
            self.mask_textures.clear()
            self.need_fit = True
            self.tex_cache.clear()

        def has_canvas(self):
            return self.canvas_w > 0 and self.canvas_h > 0 and len(self.layers) > 0

        def get_active_layer(self):
            if 0 <= self.active_layer_idx < len(self.layers):
                return self.layers[self.active_layer_idx]
            return None

        def get_layer_by_id(self, lid):
            for idx, lyr in enumerate(self.layers):
                if lyr.get("id") == lid:
                    return idx, lyr
            return -1, None

        def get_layer_source(self, lyr):
            """Return (mode, filepath, blender_image_name) resolving REFINE variant if applicable."""
            if lyr.get("kind") == "REFINE" and lyr.get("variants"):
                variants = lyr["variants"]
                vi = max(0, min(len(variants) - 1, int(lyr.get("active_variant", 0))))
                return "FILE", variants[vi], ""
            return lyr.get("source_mode", "FILE"), lyr.get("filepath", ""), lyr.get("blender_image_name", "")

        def get_layer_texture(self, lyr, scene=None, force_reload=False):
            mode, fpath, bname = self.get_layer_source(lyr)
            if mode == "FILE":
                return self.tex_cache.get_file_texture(fpath)
            if mode in ("BLENDER_IMAGE", "RENDER_RESULT"):
                target_name = "Render Result" if mode == "RENDER_RESULT" else bname
                return self.tex_cache.get_blender_image_texture(target_name, scene=scene, force_reload=force_reload)
            return None, 0, 0

        def set_base_source(self, mode, filepath="", blender_image_name="", scene=None):
            self.source_mode = mode
            self.source_path = filepath
            self.source_image_name = "Render Result" if mode == "RENDER_RESULT" else blender_image_name
            base_name = (
                "Render Result"
                if mode == "RENDER_RESULT"
                else (os.path.basename(filepath) if mode == "FILE" else blender_image_name)
            ) or "Base"

            base_lyr = _make_layer(
                name=base_name,
                kind="BASE",
                source_mode=mode,
                filepath=filepath,
                blender_image_name=self.source_image_name,
                bbox_uv=[0.0, 0.0, 1.0, 1.0],
                opacity=1.0,
                blend_mode="NORMAL",
                feather=0.0,
            )
            tex, w, h = self.get_layer_texture(base_lyr, scene=scene, force_reload=True)
            if tex is None or w <= 0 or h <= 0:
                return False
            self.canvas_w = w
            self.canvas_h = h
            if self.layers and self.layers[0].get("kind") == "BASE":
                self.layers[0] = base_lyr
            else:
                self.layers.insert(0, base_lyr)
            self.active_layer_idx = 0
            self.need_fit = True
            self.status_msg = f"Loaded {base_name} ({w}x{h})"
            return True

        def to_dict(self):
            return {
                "source_mode": self.source_mode,
                "source_path": self.source_path,
                "source_image_name": self.source_image_name,
                "canvas_w": self.canvas_w,
                "canvas_h": self.canvas_h,
                "layers": self.layers,
                "active_layer_idx": self.active_layer_idx,
                "pending_jobs": self.pending_jobs,
                "refine_box_uv": self.refine_box_uv,
                "tool": self.tool,
                "before_after": self.before_after,
                "auto_check_outputs": self.auto_check_outputs,
                "auto_sync_comp": self.auto_sync_comp,
            }

        def from_dict(self, data):
            if not isinstance(data, dict):
                return
            self.source_mode = data.get("source_mode", "FILE")
            self.source_path = data.get("source_path", "")
            self.source_image_name = data.get("source_image_name", "")
            self.canvas_w = int(data.get("canvas_w", 0))
            self.canvas_h = int(data.get("canvas_h", 0))
            self.layers = list(data.get("layers", []))
            self.active_layer_idx = int(data.get("active_layer_idx", 0))
            self.pending_jobs = list(data.get("pending_jobs", []))
            self.refine_box_uv = data.get("refine_box_uv", None)
            self.tool = data.get("tool", TOOL_SELECT)
            self.before_after = bool(data.get("before_after", False))
            self.auto_check_outputs = bool(data.get("auto_check_outputs", True))
            self.auto_sync_comp = bool(data.get("auto_sync_comp", True))
            self.need_fit = True

    STATE = RefinerState()
    _DRAW_HANDLE = None
    _AUTO_CHECK_RUNNING = False
    _KEYMAP_ITEMS = []

    def _save_state_to_scene(scene=None):
        sc = scene or getattr(bpy.context, "scene", None)
        if sc is not None and hasattr(sc, "dumb_ir_state_json"):
            try:
                sc.dumb_ir_state_json = json.dumps(STATE.to_dict())
            except Exception:
                pass
        _sync_state_to_ui_props(sc)

    def _load_state_from_scene(scene=None):
        sc = scene or getattr(bpy.context, "scene", None)
        if sc is None or not hasattr(sc, "dumb_ir_state_json"):
            return
        raw = (sc.dumb_ir_state_json or "").strip()
        if not raw:
            STATE.reset_empty()
            _sync_state_to_ui_props(sc)
            return
        try:
            STATE.from_dict(json.loads(raw))
        except Exception:
            STATE.reset_empty()
        _sync_state_to_ui_props(sc)

    def _tag_redraw_all():
        try:
            wm = bpy.context.window_manager
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type == "NODE_EDITOR" and getattr(area.spaces.active, "tree_type", "") == TREE_ID:
                        area.tag_redraw()
                        for reg in area.regions:
                            reg.tag_redraw()
        except Exception:
            pass

    def _ensure_layer_mask_array(lyr):
        """Return 2D float32 mask array (H, W) for lyr, creating/loading if needed."""
        lid = lyr.get("id", "")
        if lid in STATE.mask_arrays:
            return STATE.mask_arrays[lid]

        mname = lyr.get("mask_image_name", "")
        if mname:
            bimg = bpy.data.images.get(mname)
            if bimg is not None:
                mw, mh = int(bimg.size[0]), int(bimg.size[1])
                if mw > 0 and mh > 0:
                    arr = np.empty(mw * mh * 4, dtype=np.float32)
                    bimg.pixels.foreach_get(arr)
                    m2d = arr.reshape((mh, mw, 4))[..., 0].copy()
                    STATE.mask_arrays[lid] = m2d
                    return m2d

        px0, py0, px1, py1 = uv_to_pixel_bbox(
            lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
            max(1, STATE.canvas_w),
            max(1, STATE.canvas_h),
        )
        mw = max(16, min(1024, px1 - px0))
        mh = max(16, min(1024, py1 - py0))
        m2d = np.ones((mh, mw), dtype=np.float32)
        STATE.mask_arrays[lid] = m2d
        return m2d

    def _refresh_mask_texture(lyr):
        """Upload STATE.mask_arrays[lid] into STATE.mask_textures[lid] for live GPU preview."""
        lid = lyr.get("id", "")
        m2d = STATE.mask_arrays.get(lid)
        if m2d is None:
            return None
        rgba = np.repeat(np.clip(m2d, 0.0, 1.0)[..., None], 4, axis=2).astype(np.float32)
        rgba[..., 3] = 1.0
        tex = dumb_ui.create_rgba8_texture(rgba)
        STATE.mask_textures[lid] = tex
        return tex

    def _get_layer_mask_texture(lyr):
        lid = lyr.get("id", "")
        if lid in STATE.mask_textures:
            return STATE.mask_textures[lid]
        if lyr.get("mask_image_name") and bpy.data.images.get(lyr["mask_image_name"]) is not None:
            _ensure_layer_mask_array(lyr)
            return _refresh_mask_texture(lyr)
        return None

    def _sync_mask_to_bpy_image(lyr):
        """Persist STATE.mask_arrays[lid] to a packed bpy.data.images datablock."""
        lid = lyr.get("id", "")
        m2d = STATE.mask_arrays.get(lid)
        if m2d is None:
            return
        mh, mw = m2d.shape[:2]
        mname = lyr.get("mask_image_name") or f"IR_Mask_{lid}"
        lyr["mask_image_name"] = mname
        bimg = bpy.data.images.get(mname)
        if bimg is None or int(bimg.size[0]) != mw or int(bimg.size[1]) != mh:
            if bimg is not None:
                try:
                    bpy.data.images.remove(bimg)
                except Exception:
                    pass
            bimg = bpy.data.images.new(mname, width=mw, height=mh, alpha=False)
        rgba = np.repeat(m2d[..., None], 4, axis=2).astype(np.float32, copy=False)
        rgba[..., 3] = 1.0
        bimg.pixels.foreach_set(rgba.ravel())
        try:
            bimg.pack()
        except Exception:
            pass

    def flatten_canvas_rgba(state, scene, max_layer_index=None):
        """Flatten Base + visible layers into a (H, W, 4) float32 numpy array (bottom-up)."""
        if not state.has_canvas():
            raise ValueError("No canvas image loaded.")
        def _new_math_node(label, loc, operation="MULTIPLY"):
            try:
                n = _new_node("CompositorNodeMath", label, loc)
            except RuntimeError:
                n = _new_node("ShaderNodeMath", label, loc)
            n.operation = operation
            return n

        w, h = int(state.canvas_w), int(state.canvas_h)
        canvas = np.zeros((h, w, 4), dtype=np.float32)

        limit = len(state.layers) if max_layer_index is None else min(len(state.layers), int(max_layer_index) + 1)
        for idx in range(limit):
            lyr = state.layers[idx]
            if not lyr.get("visible", True):
                continue
            mode, fpath, bname = state.get_layer_source(lyr)
            try:
                if mode == "FILE":
                    patch = _load_file_rgba_numpy(fpath)
                elif mode in ("BLENDER_IMAGE", "RENDER_RESULT"):
                    target_name = "Render Result" if mode == "RENDER_RESULT" else bname
                    patch = _load_blender_image_rgba_numpy(target_name, scene=scene)
                else:
                    continue
            except Exception as exc:
                print(f"ImageRefiner: Skipping layer '{lyr.get('name')}' during flatten: {exc}")
                continue

            lid = lyr.get("id", "")
            mask_arr = state.mask_arrays.get(lid)
            if mask_arr is None and lyr.get("mask_image_name"):
                mask_arr = _ensure_layer_mask_array(lyr)

            px_bbox = uv_to_pixel_bbox(lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]), w, h)
            composite_patch_rgba(
                canvas,
                patch,
                px_bbox,
                opacity=lyr.get("opacity", 1.0),
                blend_mode=lyr.get("blend_mode", "NORMAL"),
                feather_px=lyr.get("feather", 0.0),
                mask_arr=mask_arr,
            )
        return canvas

    # -----------------------------------------------------------------------
    # Underlying Blender Compositor Node Graph Sync (4.2+ & 5.0+)
    # -----------------------------------------------------------------------

    def _get_or_create_compositor_tree(scene):
        """Return (tree, is_blender_5_group) creating the scene compositor tree if needed."""
        if hasattr(scene, "compositing_node_group"):
            tree = scene.compositing_node_group
            if tree is None:
                tree = bpy.data.node_groups.new("ImageRefinerComp", "CompositorNodeTree")
                scene.compositing_node_group = tree
            return tree, True

        scene.use_nodes = True
        return scene.node_tree, False

    def _set_node_param(node, attr_name, socket_names, value):
        if hasattr(node, attr_name):
            try:
                setattr(node, attr_name, value)
                return
            except Exception:
                pass
        for sname in socket_names:
            sock = node.inputs.get(sname)
            if sock is not None:
                try:
                    sock.default_value = value
                    return
                except Exception:
                    pass

    def _get_layer_bpy_image(lyr, scene):
        mode, fpath, bname = STATE.get_layer_source(lyr)
        if mode == "FILE":
            abs_p = os.path.normpath(bpy.path.abspath(fpath))
            if not os.path.isfile(abs_p):
                return None
            for img in bpy.data.images:
                if not img.name.startswith(TEMP_IMG_PREFIX) and img.filepath:
                    try:
                        if os.path.normpath(bpy.path.abspath(img.filepath)) == abs_p:
                            return img
                    except Exception:
                        pass
            try:
                return bpy.data.images.load(abs_p, check_existing=True)
            except Exception:
                return None
        if mode == "BLENDER_IMAGE":
            return bpy.data.images.get(bname)
        if mode == "RENDER_RESULT":
            return bpy.data.images.get("Render Result")
        return None

    def sync_compositor_graph(scene, state):
        """Build/update the Blender Compositor node tree to match state.layers."""
        if scene is None or not state.has_canvas():
            return False

        tree, is_b5 = _get_or_create_compositor_tree(scene)
        if tree is None:
            return False

        for node in list(tree.nodes):
            if node.get("ir_managed"):
                tree.nodes.remove(node)

        def _new_node(bl_idname, label, loc):
            n = tree.nodes.new(type=bl_idname)
            n["ir_managed"] = True
            n.label = label
            n.location = loc
            return n

        def _new_math_node(label, loc, operation="MULTIPLY"):
            try:
                n = _new_node("CompositorNodeMath", label, loc)
            except RuntimeError:
                n = _new_node("ShaderNodeMath", label, loc)
            n.operation = operation
            return n

        w, h = int(state.canvas_w), int(state.canvas_h)
        base_lyr = state.layers[0]
        base_mode, _, _ = state.get_layer_source(base_lyr)

        if base_mode == "RENDER_RESULT":
            base_node = _new_node("CompositorNodeRLayers", "Base: Render Result", (-600, 200))
        else:
            base_node = _new_node("CompositorNodeImage", f"Base: {base_lyr.get('name', 'Base')}", (-600, 200))
            base_node.image = _get_layer_bpy_image(base_lyr, scene)

        current_socket = base_node.outputs.get("Image") or base_node.outputs[0]
        x_cursor = -150

        for idx in range(1, len(state.layers)):
            lyr = state.layers[idx]
            if not lyr.get("visible", True):
                continue
            img = _get_layer_bpy_image(lyr, scene)
            if img is None:
                continue

            y_row = -idx * 320
            img_node = _new_node("CompositorNodeImage", lyr.get("name", f"Layer {idx}"), (x_cursor - 520, y_row))
            img_node.image = img

            u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
            ua, ub = min(u0, u1), max(u0, u1)
            va, vb = min(v0, v1), max(v0, v1)
            bw = max(1e-4, ub - ua)
            bh = max(1e-4, vb - va)
            target_w = max(1.0, bw * w)
            target_h = max(1.0, bh * h)

            scale_node = _new_node("CompositorNodeScale", "Scale Patch", (x_cursor - 320, y_row))
            _set_node_param(scale_node, "space", ("Space", "Type"), "ABSOLUTE")
            _set_node_param(scale_node, "x", ("X",), target_w)
            _set_node_param(scale_node, "y", ("Y",), target_h)
            tree.links.new(img_node.outputs[0], scale_node.inputs[0])

            # Translate relative to canvas center
            cx_px = (ua + ub) * 0.5 * w - w * 0.5
            cy_px = (va + vb) * 0.5 * h - h * 0.5
            trans_node = _new_node("CompositorNodeTranslate", "Position Patch", (x_cursor - 140, y_row))
            _set_node_param(trans_node, "use_relative", ("Relative",), False)
            _set_node_param(trans_node, "x", ("X",), cx_px)
            _set_node_param(trans_node, "y", ("Y",), cy_px)
            tree.links.new(scale_node.outputs[0], trans_node.inputs[0])

            # Feathered box mask
            mask_node = _new_node("CompositorNodeBoxMask", "Area Mask", (x_cursor - 520, y_row - 170))
            _set_node_param(mask_node, "x", ("X",), (ua + ub) * 0.5)
            _set_node_param(mask_node, "y", ("Y",), (va + vb) * 0.5)
            _set_node_param(mask_node, "width", ("Width",), bw)
            _set_node_param(mask_node, "height", ("Height",), bh)

            mask_out = mask_node.outputs[0]
            feather_px = float(lyr.get("feather", 0.0))
            if feather_px > 0.5:
                blur_node = _new_node("CompositorNodeBlur", "Feather Blur", (x_cursor - 320, y_row - 170))
                _set_node_param(blur_node, "size_x", ("Size X", "Size"), feather_px)
                _set_node_param(blur_node, "size_y", ("Size Y",), feather_px)
                tree.links.new(mask_out, blur_node.inputs[0])
                mask_out = blur_node.outputs[0]

            opacity = _clamp01(lyr.get("opacity", 1.0))
            if opacity < 0.999:
                math_node = _new_math_node("Opacity", (x_cursor - 140, y_row - 170), "MULTIPLY")
                tree.links.new(mask_out, math_node.inputs[0])
                math_node.inputs[1].default_value = opacity
                mask_out = math_node.outputs[0]

            # Painted layer mask image (if present)
            mname = lyr.get("mask_image_name", "")
            mask_bimg = bpy.data.images.get(mname) if mname else None
            if mask_bimg is not None:
                m_img_node = _new_node("CompositorNodeImage", "Painted Mask", (x_cursor - 520, y_row - 310))
                m_img_node.image = mask_bimg

                m_scale_node = _new_node("CompositorNodeScale", "Scale Mask", (x_cursor - 320, y_row - 310))
                _set_node_param(m_scale_node, "space", ("Space", "Type"), "ABSOLUTE")
                _set_node_param(m_scale_node, "x", ("X",), target_w)
                _set_node_param(m_scale_node, "y", ("Y",), target_h)
                tree.links.new(m_img_node.outputs[0], m_scale_node.inputs[0])

                m_trans_node = _new_node("CompositorNodeTranslate", "Position Mask", (x_cursor - 140, y_row - 310))
                _set_node_param(m_trans_node, "use_relative", ("Relative",), False)
                _set_node_param(m_trans_node, "x", ("X",), cx_px)
                _set_node_param(m_trans_node, "y", ("Y",), cy_px)
                tree.links.new(m_scale_node.outputs[0], m_trans_node.inputs[0])

                m_mul_node = _new_math_node("Combine Mask", (x_cursor + 10, y_row - 240), "MULTIPLY")
                tree.links.new(mask_out, m_mul_node.inputs[0])
                tree.links.new(m_trans_node.outputs[0], m_mul_node.inputs[1])
                mask_out = m_mul_node.outputs[0]

            bmode = str(lyr.get("blend_mode", "NORMAL")).upper()
            if bmode == "NORMAL":
                mix_node = _new_node("CompositorNodeAlphaOver", f"Over: {lyr.get('name', '')}", (x_cursor + 80, 100))
                _set_node_param(mix_node, "premul", ("Premul",), 0.0)
                fac_sock = mix_node.inputs.get("Fac") or mix_node.inputs[0]
                bg_sock = mix_node.inputs[1]
                fg_sock = mix_node.inputs[2]
                tree.links.new(mask_out, fac_sock)
                tree.links.new(current_socket, bg_sock)
                tree.links.new(trans_node.outputs[0], fg_sock)
                current_socket = mix_node.outputs[0]
            else:
                comp_op = BLEND_MODE_COMP_OP.get(bmode, "MIX")
                try:
                    mix_node = _new_node("CompositorNodeMixRGB", f"{bmode}: {lyr.get('name', '')}", (x_cursor + 80, 100))
                    mix_node.blend_type = comp_op
                    fac_sock = mix_node.inputs[0]
                    bg_sock = mix_node.inputs[1]
                    fg_sock = mix_node.inputs[2]
                    tree.links.new(mask_out, fac_sock)
                    tree.links.new(current_socket, bg_sock)
                    tree.links.new(trans_node.outputs[0], fg_sock)
                    current_socket = mix_node.outputs[0]
                except Exception:
                    mix_node = _new_node("ShaderNodeMix", f"{bmode}: {lyr.get('name', '')}", (x_cursor + 80, 100))
                    mix_node.data_type = "RGBA"
                    mix_node.blend_type = comp_op
                    tree.links.new(mask_out, mix_node.inputs["Factor"])
                    tree.links.new(current_socket, mix_node.inputs[6])
                    tree.links.new(trans_node.outputs[0], mix_node.inputs[7])
                    current_socket = mix_node.outputs[2]

            x_cursor += 360

        # Output nodes
        if is_b5:
            out_node = None
            for n in tree.nodes:
                if n.bl_idname == "NodeGroupOutput":
                    out_node = n
                    break
            if out_node is None:
                out_node = _new_node("NodeGroupOutput", "Group Output", (x_cursor + 120, 100))
            if not out_node.inputs:
                try:
                    tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
                except Exception:
                    pass
            if out_node.inputs:
                tree.links.new(current_socket, out_node.inputs[0])
        else:
            comp_node = None
            for n in tree.nodes:
                if n.bl_idname == "CompositorNodeComposite":
                    comp_node = n
                    break
            if comp_node is None:
                comp_node = _new_node("CompositorNodeComposite", "Composite", (x_cursor + 120, 160))
            tree.links.new(current_socket, comp_node.inputs[0])

        viewer_node = None
        for n in tree.nodes:
            if n.bl_idname == "CompositorNodeViewer":
                viewer_node = n
                break
        if viewer_node is None:
            viewer_node = _new_node("CompositorNodeViewer", "Viewer", (x_cursor + 120, -40))
        tree.links.new(current_socket, viewer_node.inputs[0])

        return True

    # -----------------------------------------------------------------------
    # ComfyUI & Deadline Integration Helpers
    # -----------------------------------------------------------------------

    _ENUM_PRESETS_CACHE = [("NONE", "No Presets Found", "No workflow JSON files found in Assets/ComfyWorkflows")]
    _ENUM_POOLS_CACHE = [("none", "none", "Default pool")]
    _PRESET_OBJECTS = {}
    _CACHED_POOLS = None

    def _create_clean_deadline_environment():
        env = os.environ.copy()
        for var in (
            "PYTHONPATH", "PYTHONHOME", "PYTHON", "PYTHONSTARTUP", "PYTHONIOENCODING",
            "PYTHONEXECUTABLE", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED",
            "PYTHONOPTIMIZE", "PYTHONDEBUG", "PYTHONVERBOSE", "PYTHONCASEOK",
            "PYTHONUSERBASE", "PYTHONUSERSITE", "PYTHONHASHSEED", "PYTHONMALLOCSTATS",
            "PYTHONASYNCIODEBUG", "PYTHONTRACEMALLOC", "PYTHONFAULTHANDLER",
            "PYTHONLEGACYWINDOWSFSENCODING", "PYTHONLEGACYWINDOWSSTDIO",
            "PYTHONCOERCECLOCALE", "PYTHONDEVMODE", "PYTHONWARNINGS",
            "BLENDER_SYSTEM_PYTHON", "BLENDER_USER_SCRIPTS", "BLENDER_SYSTEM_SCRIPTS",
        ):
            env.pop(var, None)
        return env

    def _get_config_dir():
        cfg = bpy.utils.user_resource("CONFIG")
        os.makedirs(cfg, exist_ok=True)
        return cfg

    def _get_pools_cache_path():
        return os.path.join(_get_config_dir(), "comfy2deadline_pools_cache.json")

    def _get_user_config_path():
        return os.path.join(_get_config_dir(), "comfy2deadline_config.json")

    def _load_pools_cache():
        for path in (_get_pools_cache_path(), os.path.join(_get_config_dir(), "blender_deadline_pools.json")):
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        pools = json.load(f).get("pools")
                    if isinstance(pools, list) and pools:
                        ordered = order_pools(pools)
                        if any(p.lower() != "none" for p in ordered):
                            return ordered
                except Exception:
                    pass
        return None

    def _save_pools_cache(pools):
        try:
            with open(_get_pools_cache_path(), "w", encoding="utf-8") as f:
                json.dump({"pools": order_pools(pools), "timestamp": time.time()}, f)
        except Exception:
            pass

    def _query_deadline_pools():
        deadline_cmd = _get_deadline_path()
        try:
            res = subprocess.run(
                [deadline_cmd, "-GetPoolNames"],
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_create_clean_deadline_environment(),
                timeout=20,
            )
            if res.returncode == 0:
                pools = [p.strip() for p in res.stdout.splitlines() if p.strip()]
                if pools:
                    return order_pools(pools)
        except Exception:
            pass
        return ["none"]

    def _load_comfy_user_prefs():
        path = _get_user_config_path()
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_comfy_user_prefs(
        output_dir,
        pool,
        priority,
        backend=None,
        comfy_url=None,
        direct_outputs=None,
        match_crop_size=None,
    ):
        try:
            existing = _load_comfy_user_prefs()
            existing["output_dir"] = output_dir
            existing["pool"] = pool
            existing["priority"] = int(priority)
            if backend is not None:
                existing["backend"] = backend
            if comfy_url is not None:
                existing["comfy_url"] = comfy_url
            if direct_outputs is not None:
                existing["direct_outputs"] = int(direct_outputs)
            if match_crop_size is not None:
                existing["match_crop_size"] = bool(match_crop_size)
            with open(_get_user_config_path(), "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2)
        except Exception:
            pass

    def _refresh_preset_cache():
        global _ENUM_PRESETS_CACHE, _PRESET_OBJECTS
        presets = discover_presets(_get_workflows_dir())
        _PRESET_OBJECTS = {p["id"]: p for p in presets}
        if presets:
            _ENUM_PRESETS_CACHE = [
                (p["id"], p.get("name", p["id"]), p.get("description", ""))
                for p in presets
            ]
        else:
            _ENUM_PRESETS_CACHE = [
                ("NONE", "No Presets Found", "Place workflow JSON files in Assets/ComfyWorkflows")
            ]

    def _get_preset_items(self, context):
        if not _PRESET_OBJECTS:
            _refresh_preset_cache()
        return _ENUM_PRESETS_CACHE

    def _get_pool_items(self, context):
        global _CACHED_POOLS, _ENUM_POOLS_CACHE
        if _CACHED_POOLS is None:
            _CACHED_POOLS = _load_pools_cache() or ["none"]
        _CACHED_POOLS = order_pools(_CACHED_POOLS)
        _ENUM_POOLS_CACHE = [(p, p, f"Deadline pool '{p}'") for p in _CACHED_POOLS]
        return _ENUM_POOLS_CACHE

    # -----------------------------------------------------------------------
    # Output Locator & Auto-Check Timer
    # -----------------------------------------------------------------------

    def locate_outputs_for_jobs(scene, target_job_id=None):
        """Scan pending jobs' output directories and create/update REFINE layers. Returns count of newly found files."""
        new_files_total = 0
        changed = False
        for job in STATE.pending_jobs:
            if target_job_id and job.get("id") != target_job_id:
                continue
            out_dir = job.get("output_dir", "")
            prefix = job.get("filename_prefix", "")
            found = find_matching_outputs(out_dir, prefix)
            if not found:
                continue
            prev_found = set(job.get("found_files", []))
            newly = [p for p in found if p not in prev_found]
            if newly or len(found) != len(prev_found):
                new_files_total += len(newly)
                job["found_files"] = found
                changed = True

            lid = job.get("layer_id", "")
            idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
            if lyr is None:
                short_p = (job.get("prompt", "") or "Refine").strip()
                if len(short_p) > 22:
                    short_p = short_p[:19] + "..."
                lyr = _make_layer(
                    name=f"Refine: {short_p}",
                    kind="REFINE",
                    source_mode="FILE",
                    filepath=found[0],
                    bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                    opacity=1.0,
                    blend_mode="NORMAL",
                    feather=float(job.get("feather", 24.0)),
                    job_id=job.get("job_id", ""),
                    prompt=job.get("prompt", ""),
                    output_dir=out_dir,
                    filename_prefix=prefix,
                    variants=found,
                    active_variant=0,
                    pending_confirm=True,
                )
                STATE.layers.append(lyr)
                STATE.active_layer_idx = len(STATE.layers) - 1
                job["layer_id"] = lyr["id"]
                changed = True
            else:
                if lyr.get("variants") != found:
                    lyr["variants"] = found
                    lyr["filepath"] = found[max(0, min(len(found) - 1, int(lyr.get("active_variant", 0))))]
                    changed = True

        if changed:
            _save_state_to_scene(scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(scene, STATE)
            _tag_redraw_all()
        return new_files_total

    _DIRECT_EVENTS = queue.Queue()
    _DIRECT_WORKER_RUNNING = False

    def _run_direct_comfy_worker(job_spec):
        """Background thread: upload images, queue N outputs on ComfyUI server, download results."""
        jid = job_spec["id"]
        server_url = job_spec["server_url"].rstrip("/")
        api_prompt = copy.deepcopy(job_spec["api_prompt"])
        output_dir = job_spec["output_dir"]
        num_outputs = max(1, int(job_spec["num_outputs"]))
        seed_mode = job_spec.get("seed_mode", "randomize")
        base_seed = int(job_spec.get("base_seed", 42))
        seed_targets = job_spec.get("seed_targets")
        prefix = job_spec.get("filename_prefix", "refine")
        out_node_ids = job_spec.get("output_node_ids")
        staged_files = job_spec.get("staged_files", [])
        temp_dir = job_spec.get("temp_dir", "")

        try:
            _DIRECT_EVENTS.put({"type": "status", "job_id": jid, "status": "Uploading..."})
            upload_sub = f"ir_{uuid.uuid4().hex[:8]}"
            uploaded_map = {}
            for local_p in staged_files:
                if os.path.isfile(local_p):
                    res = comfy_upload_image(server_url, local_p, subfolder=upload_sub, timeout=60)
                    sub = res.get("subfolder", "")
                    name = res.get("name", os.path.basename(local_p))
                    uploaded_map[os.path.basename(local_p)] = f"{sub}/{name}" if sub else name

            for _nid, node in api_prompt.items():
                if not isinstance(node, dict):
                    continue
                if node.get("class_type") in ("LoadImage", "LoadImageMask"):
                    inputs = node.get("inputs", {})
                    val = inputs.get("image")
                    if isinstance(val, str) and val in uploaded_map:
                        inputs["image"] = uploaded_map[val]

            client_id = uuid.uuid4().hex
            for idx in range(1, num_outputs + 1):
                _DIRECT_EVENTS.put({"type": "status", "job_id": jid, "status": f"Running {idx}/{num_outputs}..."})
                task_prompt = comfy_apply_task_overrides(
                    api_prompt,
                    frame_num=idx,
                    seed_mode=seed_mode,
                    base_seed=base_seed,
                    seed_targets=seed_targets,
                    filename_prefix=prefix,
                    output_node_ids=out_node_ids,
                )
                code, resp = comfy_http_json(
                    f"{server_url}/prompt",
                    method="POST",
                    payload={"prompt": task_prompt, "client_id": client_id},
                    timeout=60,
                )
                if code != 200 or resp.get("node_errors"):
                    raise RuntimeError(f"ComfyUI rejected prompt (HTTP {code}): {resp}")
                prompt_id = resp.get("prompt_id")
                if not prompt_id:
                    raise RuntimeError(f"Missing prompt_id: {resp}")

                history_entry = None
                while True:
                    h_code, h_data = comfy_http_json(f"{server_url}/history/{prompt_id}", timeout=30)
                    if h_code == 200 and isinstance(h_data, dict) and prompt_id in h_data:
                        entry = h_data[prompt_id]
                        status = entry.get("status", {})
                        err = comfy_extract_error(status)
                        if err:
                            raise RuntimeError(err)
                        if status.get("completed") or entry.get("outputs"):
                            history_entry = entry
                            break
                    time.sleep(0.75)

                items = comfy_collect_output_items(history_entry.get("outputs", {}))
                saved = [x for x in items if x[2].get("type", "output") == "output"] or items
                for _nid, _grp, item in saved:
                    local_out = comfy_download_view_file(server_url, item, output_dir, timeout=60)
                    _DIRECT_EVENTS.put({"type": "output", "job_id": jid, "filepath": local_out})

            _DIRECT_EVENTS.put({"type": "done", "job_id": jid})
        except Exception as exc:
            _DIRECT_EVENTS.put({"type": "error", "job_id": jid, "error": str(exc)})
        finally:
            if temp_dir and os.path.isdir(temp_dir):
                try:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception:
                    pass

    def _direct_worker_tick():
        global _DIRECT_WORKER_RUNNING
        changed = False
        active_direct = False
        scene = getattr(bpy.context, "scene", None)

        while True:
            try:
                ev = _DIRECT_EVENTS.get_nowait()
            except queue.Empty:
                break

            jid = ev.get("job_id")
            job = next((j for j in STATE.pending_jobs if j.get("id") == jid), None)
            if job is None:
                continue

            etype = ev.get("type")
            if etype == "status":
                job["status_text"] = ev.get("status", "Running...")
                STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: {job['status_text']}"
                changed = True
            elif etype == "output":
                fpath = ev.get("filepath", "")
                if fpath:
                    found = list(job.get("found_files", []))
                    if fpath not in found:
                        found.append(fpath)
                        job["found_files"] = found
                    lid = job.get("layer_id", "")
                    _idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    if lyr is None:
                        short_p = (job.get("prompt", "") or "Refine").strip()
                        if len(short_p) > 22:
                            short_p = short_p[:19] + "..."
                        lyr = _make_layer(
                            name=f"Refine: {short_p}",
                            kind="REFINE",
                            source_mode="FILE",
                            filepath=fpath,
                            bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                            opacity=1.0,
                            blend_mode="NORMAL",
                            feather=float(job.get("feather", 24.0)),
                            job_id=job.get("job_id", ""),
                            prompt=job.get("prompt", ""),
                            output_dir=job.get("output_dir", ""),
                            filename_prefix=job.get("filename_prefix", ""),
                            variants=found,
                            active_variant=0,
                            pending_confirm=True,
                        )
                        STATE.layers.append(lyr)
                        STATE.active_layer_idx = len(STATE.layers) - 1
                        job["layer_id"] = lyr["id"]
                    else:
                        lyr["variants"] = found
                    changed = True
            elif etype == "done":
                job["status_text"] = "Done"
                job["is_active_direct"] = False
                STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: Done ({len(job.get('found_files', []))} output(s))"
                changed = True
            elif etype == "error":
                job["status_text"] = "Error"
                job["is_active_direct"] = False
                STATE.status_msg = f"ComfyUI Error: {ev.get('error', '')[:80]}"
                print(f"ImageRefiner Direct ComfyUI error: {ev.get('error')}")
                changed = True

        if changed:
            sc = scene or (bpy.data.scenes[0] if bpy.data.scenes else None)
            if sc is not None:
                _save_state_to_scene(sc)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(sc, STATE)
            _tag_redraw_all()

        for j in STATE.pending_jobs:
            if j.get("is_active_direct"):
                active_direct = True
                break

        if not active_direct and _DIRECT_EVENTS.empty():
            _DIRECT_WORKER_RUNNING = False
            return None
        return 0.35

    def _ensure_direct_worker_timer():
        global _DIRECT_WORKER_RUNNING
        if not _DIRECT_WORKER_RUNNING:
            _DIRECT_WORKER_RUNNING = True
            bpy.app.timers.register(_direct_worker_tick, first_interval=0.25)

    def _auto_check_tick():
        global _AUTO_CHECK_RUNNING
        if not STATE.auto_check_outputs or not STATE.pending_jobs:
            _AUTO_CHECK_RUNNING = False
            return None
        try:
            sc = getattr(bpy.context, "scene", None)
            if sc is not None:
                locate_outputs_for_jobs(sc)
        except Exception:
            pass
        if not STATE.pending_jobs:
            _AUTO_CHECK_RUNNING = False
            return None
        return 5.0

    def _ensure_auto_check_timer():
        global _AUTO_CHECK_RUNNING
        if STATE.auto_check_outputs and STATE.pending_jobs and not _AUTO_CHECK_RUNNING:
            _AUTO_CHECK_RUNNING = True
            bpy.app.timers.register(_auto_check_tick, first_interval=5.0)

    # -----------------------------------------------------------------------
    # Viewport & Geometry Mapping
    # -----------------------------------------------------------------------

    def _compute_layout(ui):
        u = ui.u
        tool_w = round(108.0 * u)
        status_h = round(24.0 * u)
        cx0 = tool_w
        cy0 = status_h
        cx1 = max(cx0 + 40.0, ui.w)
        cy1 = ui.h
        return {
            "tool": (0.0, 0.0, tool_w, ui.h),
            "canvas": (cx0, cy0, cx1, cy1),
            "status": (0.0, 0.0, cx1, status_h),
        }

    def _fit_view(canvas_rect):
        if not STATE.has_canvas():
            return
        cx0, cy0, cx1, cy1 = canvas_rect
        vw = max(20.0, cx1 - cx0 - 36.0)
        vh = max(20.0, cy1 - cy0 - 36.0)
        STATE.zoom = max(0.05, min(16.0, min(vw / STATE.canvas_w, vh / STATE.canvas_h)))
        STATE.pan_x = (cx0 + cx1) * 0.5
        STATE.pan_y = (cy0 + cy1) * 0.5
        STATE.need_fit = False

    def _canvas_screen_rect():
        dw = STATE.canvas_w * STATE.zoom
        dh = STATE.canvas_h * STATE.zoom
        x0 = STATE.pan_x - dw * 0.5
        y0 = STATE.pan_y - dh * 0.5
        return x0, y0, x0 + dw, y0 + dh

    def _uv_to_screen(u_val, v_val, crect):
        x0, y0, x1, y1 = crect
        return x0 + u_val * (x1 - x0), y0 + v_val * (y1 - y0)

    def _screen_to_uv(sx, sy, crect):
        x0, y0, x1, y1 = crect
        dw = max(1.0, x1 - x0)
        dh = max(1.0, y1 - y0)
        return (sx - x0) / dw, (sy - y0) / dh

    # -----------------------------------------------------------------------
    # Drawing
    # -----------------------------------------------------------------------

    def is_ours(context):
        sp = getattr(context, "space_data", None)
        return sp is not None and sp.type == "NODE_EDITOR" and getattr(sp, "tree_type", "") == TREE_ID

    _ORIG_NODE_HT_DRAW = None

    def _draw_ir_header(self, context):
        layout = self.layout
        layout.template_header()

        row = layout.row(align=True)
        row.menu("DUMB_IR_MT_menu_image", text="Image")
        row.menu("DUMB_IR_MT_menu_layer", text="Layer")
        row.menu("DUMB_IR_MT_menu_refine", text="Refine")
        row.menu("DUMB_IR_MT_menu_view", text="View")

        layout.separator_spacer()

        row = layout.row(align=True)
        for tid, label, icon in (
            (TOOL_SELECT, "Select", "RESTRICT_SELECT_OFF"),
            (TOOL_REFINE_BOX, "Refine Box", "SELECT_SET"),
            (TOOL_TRANSFORM, "Transform", "OBJECT_ORIGIN"),
            (TOOL_MASK_PAINT, "Mask", "BRUSH_DATA"),
        ):
            op = row.operator("dumb_ir.set_tool", text=label, icon=icon, depress=(STATE.tool == tid))
            op.tool = tid

        layout.separator()
        pending_n = len(STATE.pending_jobs)
        loc_txt = f"Locate ({pending_n})" if pending_n > 0 else "Locate"
        layout.operator("dumb_ir.locate_outputs", text=loc_txt, icon="VIEWZOOM")
        layout.operator("dumb_ir.toggle_before_after", text="Before/After", icon="IMAGE_ALPHA", depress=STATE.before_after)
        layout.operator("dumb_ir.sync_comp", text="Sync Comp", icon="NODETREE")
        layout.operator("dumb_ir.save_composite", text="Save...", icon="EXPORT")

    def _wrapped_node_header_draw(self, context):
        if is_ours(context):
            _draw_ir_header(self, context)
            return
        if _ORIG_NODE_HT_DRAW is not None:
            _ORIG_NODE_HT_DRAW(self, context)

    def _draw_checkerboard(ui, x0, y0, x1, y1):
        ui.rect(x0, y0, x1, y1, (0.14, 0.14, 0.14, 1.0))
        step = max(12.0, 18.0 * ui.u)
        c_alt = (0.19, 0.19, 0.19, 1.0)
        ny = int(math.ceil((y1 - y0) / step))
        nx = int(math.ceil((x1 - x0) / step))
        if nx * ny > 2500:
            return
        for iy in range(ny):
            py0 = y0 + iy * step
            py1 = min(y1, py0 + step)
            for ix in range(nx):
                if (ix + iy) & 1:
                    px0 = x0 + ix * step
                    px1 = min(x1, px0 + step)
                    ui.rect(px0, py0, px1, py1, c_alt)

    def _draw_box_handles(ui, bx0, by0, bx1, by1, color, kind_prefix):
        u = ui.u
        hs = 5.0 * u
        handles = (
            ("TL", bx0, by1), ("TR", bx1, by1), ("BL", bx0, by0), ("BR", bx1, by0),
            ("T", (bx0 + bx1) * 0.5, by1), ("B", (bx0 + bx1) * 0.5, by0),
            ("L", bx0, (by0 + by1) * 0.5), ("R", bx1, (by0 + by1) * 0.5),
        )
        for hname, hx, hy in handles:
            ui.rect(hx - hs, hy - hs, hx + hs, hy + hs, THEME["BG_DARK"])
            ui.box(hx - hs, hy - hs, hx + hs, hy + hs, color, width=1.4)
            ui.hit(hx - hs - 3, hy - hs - 3, hx + hs + 3, hy + hs + 3, f"{kind_prefix}_handle", handle=hname)

    def _draw_tool_button(ui, x0, y0, x1, y1, icon_id, label, shortcut, kind, active=False, hover=False):
        u = ui.u
        bg = THEME["BTN_SEL"] if active else (THEME["HOVER"] if hover else THEME["BTN"])
        out = THEME["TEXT_HI"] if (active or hover) else THEME["BTN_OUT"]
        ui.shaded_rrect(x0, y0, x1, y1, bg, outline=out)
        ui.hit(x0, y0, x1, y1, kind)

        tc = THEME["TEXT_HI"] if (active or hover) else THEME["TEXT"]
        icx = x0 + 13.0 * u
        icy = (y0 + y1) * 0.5
        s = 5.5 * u

        if icon_id == "SELECT":
            ui.poly(
                ((icx - s * 0.45, icy + s * 0.85),
                 (icx - s * 0.45, icy - s * 0.75),
                 (icx + s * 0.1, icy - s * 0.2),
                 (icx + s * 0.65, icy - s * 0.2)),
                tc,
            )
        elif icon_id == "REFINE":
            ui.dashed_box(icx - s, icy - s * 0.8, icx + s, icy + s * 0.8, tc, dash=3.0 * u, gap=2.0 * u, width=1.2)
        elif icon_id == "TRANSFORM":
            ui.line(((icx - s, icy), (icx + s, icy)), tc, width=1.3)
            ui.line(((icx, icy - s), (icx, icy + s)), tc, width=1.3)
            ui.box(icx - s * 0.45, icy - s * 0.45, icx + s * 0.45, icy + s * 0.45, tc, width=1.1)
        elif icon_id == "MASK":
            ui.circle_outline(icx - s * 0.15, icy - s * 0.15, s * 0.65, tc, segs=20, width=1.3)
            ui.line(((icx + s * 0.25, icy + s * 0.25), (icx + s * 0.9, icy + s * 0.9)), tc, width=1.8)
        elif icon_id == "FIT":
            b = s * 0.45
            ui.line(((icx - s, icy + s - b), (icx - s, icy + s), (icx - s + b, icy + s)), tc, width=1.2)
            ui.line(((icx + s - b, icy + s), (icx + s, icy + s), (icx + s, icy + s - b)), tc, width=1.2)
            ui.line(((icx - s, icy - s + b), (icx - s, icy - s), (icx - s + b, icy - s)), tc, width=1.2)
            ui.line(((icx + s - b, icy - s), (icx + s, icy - s), (icx + s, icy - s + b)), tc, width=1.2)
        elif icon_id == "BEFORE_AFTER":
            ui.rect(icx - s, icy - s * 0.8, icx, icy + s * 0.8, tc)
            ui.box(icx - s, icy - s * 0.8, icx + s, icy + s * 0.8, tc, width=1.1)

        ui.text(x0 + 24.0 * u, y0, y1, label, tc, size=10.5 * u, x1=x1 - 18.0 * u)
        ui.text(x1 - 5.0 * u, y0, y1, shortcut, THEME["TEXT_HI"] if active else THEME["TEXT_DIM"],
                size=9.5 * u, align="RIGHT")

    def _draw_callback():
        ctx = bpy.context
        if ctx.region is None or ctx.region.type != "WINDOW" or not is_ours(ctx):
            return

        sp = getattr(ctx, "space_data", None)
        if sp is not None and getattr(sp, "show_region_toolbar", False):
            dumb_ui.schedule_hide_regions(TREE_ID, hide_ui=False, hide_toolbar=True, hide_header=False)

        ui = UI(ctx.region)
        u = ui.u
        ui.rect(0, 0, ui.w, ui.h, THEME["BG_DARK"])

        layout_rects = _compute_layout(ui)
        cx0, cy0, cx1, cy1 = layout_rects["canvas"]
        ui.rect(cx0, cy0, cx1, cy1, THEME["BG_DARK"])
        ui.hit(cx0, cy0, cx1, cy1, "canvas_bg")

        if STATE.has_canvas():
            if STATE.need_fit:
                _fit_view(layout_rects["canvas"])
            crect = _canvas_screen_rect()
            _draw_checkerboard(ui, *crect)

            max_idx = 0 if STATE.before_after else len(STATE.layers) - 1
            for idx in range(max_idx + 1):
                lyr = STATE.layers[idx]
                if not lyr.get("visible", True):
                    continue
                tex, lw, lh = STATE.get_layer_texture(lyr, scene=ctx.scene)
                if tex is None:
                    continue
                u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                lx0, ly0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                lx1, ly1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                feather_px = float(lyr.get("feather", 0.0))
                f_uv_x = feather_px / max(1.0, abs(u1 - u0) * STATE.canvas_w)
                f_uv_y = feather_px / max(1.0, abs(v1 - v0) * STATE.canvas_h)
                ui.image(
                    tex, lx0, ly0, lx1, ly1,
                    alpha=lyr.get("opacity", 1.0),
                    blend=lyr.get("blend_mode", "NORMAL"),
                    feather_uv=(f_uv_x, f_uv_y),
                    mask_tex=_get_layer_mask_texture(lyr),
                )

            ui.box(*crect, THEME["LINE"], width=1.2)

            # Pending job dashed overlays
            for job in STATE.pending_jobs:
                if job.get("found_files"):
                    continue
                ju0, jv0, ju1, jv1 = job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                jx0, jy0 = _uv_to_screen(ju0, jv0, crect)
                jx1, jy1 = _uv_to_screen(ju1, jv1, crect)
                ui.dashed_box(jx0, jy0, jx1, jy1, THEME["PENDING"], width=1.4)
                st_lbl = job.get("status_text") or "Pending"
                ui.text(jx0 + 4 * u, jy1 + 2 * u, jy1 + 16 * u, f"{st_lbl}: {job.get('filename_prefix', '')}",
                        THEME["PENDING"], size=10 * u, shadow=True)

            # Transform handles on active non-base layer
            act = STATE.get_active_layer()
            if STATE.tool == TOOL_TRANSFORM and act is not None and act.get("kind") != "BASE":
                u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                tx0, ty0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                tx1, ty1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                ui.box(tx0, ty0, tx1, ty1, THEME["ACCENT"], width=1.8)
                ui.hit(tx0, ty0, tx1, ty1, "xform_move")
                _draw_box_handles(ui, tx0, ty0, tx1, ty1, THEME["ACCENT"], "xform")

            # Floating Variant Review & Confirm bar below active unconfirmed REFINE layer
            if act is not None and act.get("kind") == "REFINE" and act.get("pending_confirm", False) and act.get("variants"):
                u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                vx0, vy0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                vx1, vy1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                ui.box(vx0, vy0, vx1, vy1, THEME["REFINE"], width=1.5)
                variants = act["variants"]
                vi = max(0, min(len(variants) - 1, int(act.get("active_variant", 0))))
                bar_y1 = vy0 - 6 * u
                bar_y0 = bar_y1 - 24 * u
                bx = vx0
                if len(variants) > 1:
                    hov_prev = (STATE.hover_kind == "layer_var" and STATE.hover_data.get("delta") == -1)
                    hov_next = (STATE.hover_kind == "layer_var" and STATE.hover_data.get("delta") == 1)
                    bg_dark = THEME["BG_DARK"]
                    ui.button(bx, bar_y0, bx + 22 * u, bar_y1, "<", kind="layer_var",
                              hover=hov_prev,
                              color=(bg_dark[0], bg_dark[1], bg_dark[2], 0.94 if hov_prev else 0.68),
                              idx=STATE.active_layer_idx, delta=-1, size=10)
                    bx += 24 * u
                    ui.rrect(bx, bar_y0, bx + 42 * u, bar_y1, (0.08, 0.08, 0.08, 0.72), r=3 * u)
                    ui.text(bx + 21 * u, bar_y0, bar_y1, f"{vi + 1}/{len(variants)}", THEME["TEXT_HI"], size=10 * u, align="CENTER")
                    bx += 44 * u
                    ui.button(bx, bar_y0, bx + 22 * u, bar_y1, ">", kind="layer_var",
                              hover=hov_next,
                              color=(bg_dark[0], bg_dark[1], bg_dark[2], 0.94 if hov_next else 0.68),
                              idx=STATE.active_layer_idx, delta=1, size=10)
                    bx += 26 * u
                hov_conf = (STATE.hover_kind == "layer_confirm")
                c_ref = THEME["REFINE"]
                ui.button(bx, bar_y0, bx + 68 * u, bar_y1, "Confirm", kind="layer_confirm",
                          hover=hov_conf,
                          pressed=(STATE.pressed_kind == "layer_confirm" and hov_conf),
                          color=(c_ref[0], c_ref[1], c_ref[2], 0.94 if hov_conf else 0.72),
                          text_color=(0.08, 0.08, 0.08, 1.0), size=10)
                bx += 72 * u
                hov_disc = (STATE.hover_kind == "layer_discard")
                c_dng = THEME["DANGER"]
                ui.button(bx, bar_y0, bx + 60 * u, bar_y1, "Discard", kind="layer_discard",
                          hover=hov_disc,
                          pressed=(STATE.pressed_kind == "layer_discard" and hov_disc),
                          color=(c_dng[0], c_dng[1], c_dng[2], 0.94 if hov_disc else 0.72),
                          text_color=THEME["TEXT_HI"], size=10)

            # Mask Paint brush cursor
            if STATE.tool == TOOL_MASK_PAINT and STATE.cursor_screen is not None:
                csx, csy = STATE.cursor_screen
                if cx0 <= csx <= cx1 and cy0 <= csy <= cy1:
                    r_scr = max(3.0, STATE.brush_radius * STATE.zoom)
                    bcol = THEME["DANGER"] if STATE.brush_erase else THEME["REFINE"]
                    ui.circle_outline(csx, csy, r_scr, bcol, segs=36, width=1.6)
                    inner_r = max(1.0, r_scr * _clamp01(STATE.brush_hardness))
                    if inner_r > 2.0 and STATE.brush_hardness < 0.98:
                        ui.circle_outline(csx, csy, inner_r, (bcol[0], bcol[1], bcol[2], 0.45), segs=24, width=1.0)

            # Active Refine Area Box
            if STATE.refine_box_uv is not None:
                ru0, rv0, ru1, rv1 = STATE.refine_box_uv
                rx0, ry0 = _uv_to_screen(min(ru0, ru1), min(rv0, rv1), crect)
                rx1, ry1 = _uv_to_screen(max(ru0, ru1), max(rv0, rv1), crect)
                ui.rect(rx0, ry0, rx1, ry1, (0.22, 0.78, 0.62, 0.08))
                ui.box(rx0, ry0, rx1, ry1, THEME["REFINE"], width=2.0)
                ui.hit(rx0, ry0, rx1, ry1, "refine_move")
                _draw_box_handles(ui, rx0, ry0, rx1, ry1, THEME["REFINE"], "refine")

                px0, py0, px1, py1 = uv_to_pixel_bbox(STATE.refine_box_uv, STATE.canvas_w, STATE.canvas_h)
                badge_txt = f"{px1 - px0} x {py1 - py0} px"
                ui.rrect(rx0, ry1 + 4 * u, rx0 + 96 * u, ry1 + 22 * u, (0.08, 0.08, 0.08, 0.85), r=3 * u)
                ui.text(rx0 + 48 * u, ry1 + 4 * u, ry1 + 22 * u, badge_txt, THEME["REFINE"], size=10 * u, align="CENTER")

                # Floating action bar below refine box
                fb_y1 = ry0 - 6 * u
                fb_y0 = fb_y1 - 24 * u
                hov_ref = (STATE.hover_kind == "open_refine_dialog")
                c_ref = THEME["REFINE"]
                ui.button(rx0, fb_y0, rx0 + 148 * u, fb_y1, "Refine with ComfyUI...",
                          kind="open_refine_dialog",
                          hover=hov_ref,
                          pressed=(STATE.pressed_kind == "open_refine_dialog" and hov_ref),
                          color=(c_ref[0], c_ref[1], c_ref[2], 0.94 if hov_ref else 0.72),
                          text_color=(0.08, 0.08, 0.08, 1.0), size=10)
                hov_clr = (STATE.hover_kind == "clear_refine_box")
                c_bg = THEME["BG_DARK"]
                ui.button(rx0 + 152 * u, fb_y0, rx0 + 200 * u, fb_y1, "Clear",
                          kind="clear_refine_box",
                          hover=hov_clr,
                          pressed=(STATE.pressed_kind == "clear_refine_box" and hov_clr),
                          color=(c_bg[0], c_bg[1], c_bg[2], 0.94 if hov_clr else 0.68),
                          size=10)

            if STATE.before_after:
                ui.rrect(cx0 + 12 * u, cy1 - 32 * u, cx0 + 140 * u, cy1 - 10 * u, THEME["PENDING"], r=4 * u)
                ui.text(cx0 + 76 * u, cy1 - 32 * u, cy1 - 10 * u, "BEFORE (BASE ONLY)",
                        (0.08, 0.08, 0.08, 1.0), size=10 * u, align="CENTER")
        else:
            mcx = (cx0 + cx1) * 0.5
            mcy = (cy0 + cy1) * 0.5
            ui.text(mcx, mcy + 14 * u, mcy + 36 * u, "Image Refiner", THEME["TEXT_HI"], size=16 * u, align="CENTER")
            ui.text(mcx, mcy - 10 * u, mcy + 10 * u,
                    "Open an image, pick a Blender Image, or load Render Result from the header.",
                    THEME["TEXT_DIM"], size=11 * u, align="CENTER")
            ui.button(mcx - 70 * u, mcy - 44 * u, mcx + 70 * u, mcy - 18 * u, "Open Image...",
                      kind="open_base_btn", active=True,
                      hover=(STATE.hover_kind == "open_base_btn"),
                      pressed=(STATE.pressed_kind == "open_base_btn" and STATE.hover_kind == "open_base_btn"),
                      size=11)

        ui.flush()

        # Left Tool Strip (painted after canvas flush so canvas never bleeds over)
        tx0, ty0, tx1, ty1 = layout_rects["tool"]
        ui.rect(tx0, ty0, tx1, ty1, THEME["BG_DARK"])
        ui.line(((tx1, ty0), (tx1, ty1)), THEME["LINE"], width=1.2)
        ui.hit(tx0, ty0, tx1, ty1, "block")

        ty = ty1 - 8 * u
        tbtn = 26 * u
        for tid, icon_id, lbl, sc_txt, hit_k in (
            (TOOL_SELECT, "SELECT", "Select", "V", "tool_select"),
            (TOOL_REFINE_BOX, "REFINE", "Refine Box", "B", "tool_refine"),
            (TOOL_TRANSFORM, "TRANSFORM", "Transform", "G", "tool_xform"),
            (TOOL_MASK_PAINT, "MASK", "Mask Paint", "M", "tool_mask"),
        ):
            _draw_tool_button(
                ui, tx0 + 6 * u, ty - tbtn, tx1 - 6 * u, ty,
                icon_id, lbl, sc_txt, hit_k,
                active=(STATE.tool == tid), hover=(STATE.hover_kind == hit_k),
            )
            ty -= tbtn + 5 * u
        _draw_tool_button(
            ui, tx0 + 6 * u, ty - tbtn, tx1 - 6 * u, ty,
            "FIT", "Fit View", "F", "tool_fit",
            hover=(STATE.hover_kind == "tool_fit"),
        )
        ty -= tbtn + 5 * u
        _draw_tool_button(
            ui, tx0 + 6 * u, ty - tbtn, tx1 - 6 * u, ty,
            "BEFORE_AFTER", "Before/After", "\\", "tool_before_after",
            active=STATE.before_after, hover=(STATE.hover_kind == "tool_before_after"),
        )

        # Bottom Status Bar
        stx0, sty0, stx1, sty1 = layout_rects["status"]
        ui.rect(stx0, sty0, stx1, sty1, THEME["BG_DARK"])
        ui.line(((stx0, sty1), (stx1, sty1)), THEME["LINE"], width=1.0)
        ui.hit(stx0, sty0, stx1, sty1, "block")

        res_str = f"{STATE.canvas_w}x{STATE.canvas_h}" if STATE.has_canvas() else "No Image"
        zoom_str = f"{int(round(STATE.zoom * 100))}%"
        cur_str = ""
        if STATE.cursor_canvas_px is not None:
            cur_str = f"  |  XY: {STATE.cursor_canvas_px[0]}, {STATE.cursor_canvas_px[1]}"
        msg_str = f"  |  {STATE.status_msg}" if STATE.status_msg else ""
        ui.text(stx0 + 8 * u, sty0, sty1, f"{res_str}  |  Zoom: {zoom_str}  |  Tool: {STATE.tool}{cur_str}{msg_str}",
                THEME["TEXT_DIM"], size=10 * u, x1=stx1 - 8 * u)

        ui.flush()

    # -----------------------------------------------------------------------
    # Interaction Operators (Mouse, Wheel, Keys)
    # -----------------------------------------------------------------------

    class DUMB_IR_OT_hover(bpy.types.Operator):
        bl_idname = "dumb_ir.hover"
        bl_label = "Image Refiner Hover"
        bl_options = {"INTERNAL"}

        def invoke(self, context, event):
            if not is_ours(context):
                return {"PASS_THROUGH"}
            region = context.region
            mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
            STATE.cursor_screen = (mx, my)
            hit = find_hit(region, mx, my)
            if hit:
                STATE.hover_kind, STATE.hover_data, _ = hit
            else:
                STATE.hover_kind, STATE.hover_data = "", {}

            if STATE.has_canvas():
                crect = _canvas_screen_rect()
                u_val, v_val = _screen_to_uv(mx, my, crect)
                if 0.0 <= u_val <= 1.0 and 0.0 <= v_val <= 1.0:
                    STATE.cursor_canvas_px = (
                        int(u_val * STATE.canvas_w),
                        int(v_val * STATE.canvas_h),
                    )
                else:
                    STATE.cursor_canvas_px = None
            else:
                STATE.cursor_canvas_px = None
            region.tag_redraw()
            return {"PASS_THROUGH"}

    class DUMB_IR_OT_wheel(bpy.types.Operator):
        bl_idname = "dumb_ir.wheel"
        bl_label = "Image Refiner Wheel"
        bl_options = {"INTERNAL"}

        direction: IntProperty(default=1)

        def invoke(self, context, event):
            if not is_ours(context):
                return {"PASS_THROUGH"}
            region = context.region
            mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
            STATE.cursor_screen = (mx, my)
            hit = find_hit(region, mx, my)
            kind = hit[0] if hit else ""

            if kind == "layer_list_scroll":
                STATE.layer_scroll -= self.direction * 22.0
                region.tag_redraw()
                return {"RUNNING_MODAL"}
            if kind == "job_list_scroll":
                STATE.job_scroll -= self.direction * 28.0
                region.tag_redraw()
                return {"RUNNING_MODAL"}

            if STATE.has_canvas():
                factor = 1.15 if self.direction > 0 else (1.0 / 1.15)
                old_z = STATE.zoom
                new_z = max(0.05, min(16.0, old_z * factor))
                STATE.pan_x = mx - (mx - STATE.pan_x) * (new_z / old_z)
                STATE.pan_y = my - (my - STATE.pan_y) * (new_z / old_z)
                STATE.zoom = new_z
                region.tag_redraw()
            return {"RUNNING_MODAL"}

    class DUMB_IR_OT_click(bpy.types.Operator):
        bl_idname = "dumb_ir.click"
        bl_label = "Image Refiner Click"
        bl_options = {"INTERNAL"}

        _drag_mode = ""
        _start_mx = 0.0
        _start_my = 0.0
        _start_pan = (0.0, 0.0)
        _start_uv = [0.0, 0.0, 1.0, 1.0]
        _handle = ""
        _slider_rect = (0.0, 0.0, 1.0, 1.0)
        _pending_kind = ""
        _pending_data = {}

        def _wait_release(self, context, kind, data):
            self._drag_mode = "WAIT_RELEASE"
            self._pending_kind = kind
            self._pending_data = dict(data or {})
            STATE.pressed_kind = kind
            context.region.tag_redraw()
            context.window_manager.modal_handler_add(self)
            return {"RUNNING_MODAL"}

        def invoke(self, context, event):
            if not is_ours(context):
                return {"PASS_THROUGH"}

            region = context.region
            mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
            self._start_mx = mx
            self._start_my = my

            if event.type == "MIDDLEMOUSE":
                self._drag_mode = "PAN"
                self._start_pan = (STATE.pan_x, STATE.pan_y)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            hit = find_hit(region, mx, my)
            kind, data, hrect = hit if hit else ("", {}, (0, 0, 0, 0))

            # Tool / Action buttons
            if kind in ("open_base_btn", "open_refine_dialog", "job_pick_file", "layer_add", "layer_blend"):
                return self._wait_release(context, kind, data)
            if kind == "tool_select":
                STATE.tool = TOOL_SELECT
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "tool_refine":
                STATE.tool = TOOL_REFINE_BOX
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "tool_xform":
                STATE.tool = TOOL_TRANSFORM
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "tool_mask":
                STATE.tool = TOOL_MASK_PAINT
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "tool_fit":
                STATE.need_fit = True
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "tool_before_after":
                STATE.before_after = not STATE.before_after
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "clear_refine_box":
                STATE.refine_box_uv = None
                _save_state_to_scene(context.scene)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "locate_all":
                bpy.ops.dumb_ir.locate_outputs("INVOKE_DEFAULT")
                return {"FINISHED"}
            if kind == "toggle_autocheck":
                STATE.auto_check_outputs = not STATE.auto_check_outputs
                if STATE.auto_check_outputs:
                    _ensure_auto_check_timer()
                _save_state_to_scene(context.scene)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "job_locate":
                op = bpy.ops.dumb_ir.locate_outputs("INVOKE_DEFAULT")
                return {"FINISHED"}
            if kind == "job_remove":
                idx = int(data.get("idx", -1))
                if 0 <= idx < len(STATE.pending_jobs):
                    STATE.pending_jobs.pop(idx)
                    _save_state_to_scene(context.scene)
                region.tag_redraw()
                return {"FINISHED"}

            # Layer list actions
            if kind == "layer_select":
                STATE.active_layer_idx = int(data.get("idx", 0))
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "layer_vis":
                idx = int(data.get("idx", -1))
                if 0 <= idx < len(STATE.layers):
                    STATE.layers[idx]["visible"] = not STATE.layers[idx].get("visible", True)
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "layer_var":
                idx = int(data.get("idx", -1))
                delta = int(data.get("delta", 1))
                if 0 <= idx < len(STATE.layers):
                    lyr = STATE.layers[idx]
                    variants = lyr.get("variants", [])
                    if variants:
                        vi = (int(lyr.get("active_variant", 0)) + delta) % len(variants)
                        lyr["active_variant"] = vi
                        lyr["filepath"] = variants[vi]
                        _save_state_to_scene(context.scene)
                        if STATE.auto_sync_comp:
                            sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "layer_confirm":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") == "REFINE":
                    variants = act.get("variants", [])
                    if variants:
                        vi = max(0, min(len(variants) - 1, int(act.get("active_variant", 0))))
                        best_path = variants[vi]
                        act["filepath"] = best_path
                        act["variants"] = [best_path]
                        act["active_variant"] = 0
                    act["pending_confirm"] = False
                    for job in STATE.pending_jobs:
                        if job.get("layer_id") == act.get("id"):
                            job["status_text"] = "Confirmed"
                    STATE.status_msg = f"Confirmed {act.get('name', 'Refine')}"
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "layer_discard":
                idx = STATE.active_layer_idx
                if 1 <= idx < len(STATE.layers):
                    act = STATE.layers[idx]
                    lid = act.get("id", "")
                    STATE.mask_arrays.pop(lid, None)
                    STATE.mask_textures.pop(lid, None)
                    for job in STATE.pending_jobs:
                        if job.get("layer_id") == lid:
                            job["layer_id"] = ""
                    STATE.layers.pop(idx)
                    STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
                    STATE.status_msg = "Discarded refine layer"
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "mask_toggle_mode":
                if STATE.tool != TOOL_MASK_PAINT:
                    STATE.tool = TOOL_MASK_PAINT
                else:
                    STATE.brush_erase = not STATE.brush_erase
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "mask_invert":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") != "BASE":
                    m2d = _ensure_layer_mask_array(act)
                    STATE.mask_arrays[act["id"]] = 1.0 - m2d
                    _refresh_mask_texture(act)
                    _sync_mask_to_bpy_image(act)
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "mask_reset":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") != "BASE":
                    lid = act.get("id", "")
                    STATE.mask_arrays.pop(lid, None)
                    STATE.mask_textures.pop(lid, None)
                    mname = act.get("mask_image_name", "")
                    if mname and mname in bpy.data.images:
                        try:
                            bpy.data.images.remove(bpy.data.images[mname])
                        except Exception:
                            pass
                    act["mask_image_name"] = ""
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind in ("layer_up", "layer_down", "layer_dup", "layer_del"):
                idx = STATE.active_layer_idx
                if 1 <= idx < len(STATE.layers):
                    if kind == "layer_up" and idx < len(STATE.layers) - 1:
                        STATE.layers[idx], STATE.layers[idx + 1] = STATE.layers[idx + 1], STATE.layers[idx]
                        STATE.active_layer_idx = idx + 1
                    elif kind == "layer_down" and idx > 1:
                        STATE.layers[idx], STATE.layers[idx - 1] = STATE.layers[idx - 1], STATE.layers[idx]
                        STATE.active_layer_idx = idx - 1
                    elif kind == "layer_dup":
                        dup = copy.deepcopy(STATE.layers[idx])
                        dup["id"] = uuid.uuid4().hex[:10]
                        dup["name"] = dup.get("name", "Layer") + " Copy"
                        STATE.layers.insert(idx + 1, dup)
                        STATE.active_layer_idx = idx + 1
                    elif kind == "layer_del":
                        STATE.layers.pop(idx)
                        STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}
            if kind == "layer_reset_bounds":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") != "BASE":
                    act["bbox_uv"] = [0.0, 0.0, 1.0, 1.0]
                    _save_state_to_scene(context.scene)
                    if STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}

            # Sliders
            if kind in ("slider_opacity", "slider_feather", "slider_brush_size", "slider_brush_hardness"):
                self._drag_mode = kind
                self._slider_rect = hrect
                self._apply_slider(mx)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            # Refine Box / Transform handles
            if kind == "refine_handle" and STATE.refine_box_uv is not None:
                self._drag_mode = "REFINE_RESIZE"
                self._handle = data.get("handle", "BR")
                self._start_uv = list(STATE.refine_box_uv)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            if kind == "refine_move" and STATE.refine_box_uv is not None:
                self._drag_mode = "REFINE_MOVE"
                self._start_uv = list(STATE.refine_box_uv)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            if kind == "xform_handle":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") != "BASE":
                    self._drag_mode = "XFORM_RESIZE"
                    self._handle = data.get("handle", "BR")
                    self._start_uv = list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
            if kind == "xform_move":
                act = STATE.get_active_layer()
                if act is not None and act.get("kind") != "BASE":
                    self._drag_mode = "XFORM_MOVE"
                    self._start_uv = list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}

            # Canvas background
            if kind == "canvas_bg" and STATE.has_canvas():
                if STATE.tool == TOOL_MASK_PAINT:
                    act = STATE.get_active_layer()
                    if act is not None and act.get("kind") != "BASE":
                        self._drag_mode = "MASK_PAINT"
                        self._last_mask_pt = self._screen_to_mask_px(mx, my, act)
                        self._paint_at(mx, my, act, is_start=True)
                        context.window_manager.modal_handler_add(self)
                        return {"RUNNING_MODAL"}
                if STATE.tool == TOOL_REFINE_BOX:
                    crect = _canvas_screen_rect()
                    u0, v0 = _screen_to_uv(mx, my, crect)
                    u0, v0 = _clamp01(u0), _clamp01(v0)
                    STATE.refine_box_uv = [u0, v0, u0, v0]
                    self._drag_mode = "REFINE_DRAW"
                    self._start_uv = [u0, v0, u0, v0]
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
                self._drag_mode = "PAN"
                self._start_pan = (STATE.pan_x, STATE.pan_y)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            return {"FINISHED"}

        def _screen_to_mask_px(self, mx, my, lyr):
            crect = _canvas_screen_rect()
            u_c, v_c = _screen_to_uv(mx, my, crect)
            u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
            ua, ub = min(u0, u1), max(u0, u1)
            va, vb = min(v0, v1), max(v0, v1)
            lu = (u_c - ua) / max(1e-5, ub - ua)
            lv = (v_c - va) / max(1e-5, vb - va)
            m2d = _ensure_layer_mask_array(lyr)
            mh, mw = m2d.shape[:2]
            return (lu * mw, lv * mh)

        def _paint_at(self, mx, my, lyr, is_start=False):
            m2d = _ensure_layer_mask_array(lyr)
            mh, mw = m2d.shape[:2]
            u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
            layer_w_canvas_px = max(1.0, abs(u1 - u0) * STATE.canvas_w)
            rad_mask_px = max(1.0, STATE.brush_radius * (mw / layer_w_canvas_px))
            cur_pt = self._screen_to_mask_px(mx, my, lyr)
            val = 0.0 if STATE.brush_erase else 1.0
            if is_start or getattr(self, "_stroke_base_mask", None) is None or getattr(self, "_stroke_accum", None) is None:
                self._stroke_base_mask = m2d.copy()
                self._stroke_accum = np.zeros_like(m2d)
                stamp_mask_falloff_dab(self._stroke_accum, cur_pt[0], cur_pt[1], rad_mask_px,
                                       hardness=STATE.brush_hardness)
            else:
                stamp_mask_falloff_stroke(self._stroke_accum, self._last_mask_pt, cur_pt, rad_mask_px,
                                          hardness=STATE.brush_hardness)
            apply_stroke_mask(self._stroke_base_mask, self._stroke_accum, m2d,
                              value=val, strength=STATE.brush_strength)
            self._last_mask_pt = cur_pt
            _refresh_mask_texture(lyr)

        def _apply_slider(self, mx):
            x0, _y0, x1, _y1 = self._slider_rect
            t = _clamp01((mx - x0) / max(1.0, x1 - x0))
            if self._drag_mode == "slider_brush_size":
                STATE.brush_radius = round(5.0 + t * 245.0, 1)
                return
            if self._drag_mode == "slider_brush_hardness":
                STATE.brush_hardness = round(t, 2)
                return
            act = STATE.get_active_layer()
            if act is None:
                return
            if self._drag_mode == "slider_opacity":
                act["opacity"] = t
            elif self._drag_mode == "slider_feather":
                act["feather"] = round(t * 200.0, 1)

        def _apply_box_resize(self, base_uv, du, dv, clamp_01=True):
            u0, v0, u1, v1 = base_uv
            h = self._handle
            if "L" in h:
                u0 += du
            if "R" in h:
                u1 += du
            if "B" in h:
                v0 += dv
            if "T" in h:
                v1 += dv
            ua, ub = min(u0, u1), max(u0, u1)
            va, vb = min(v0, v1), max(v0, v1)
            if clamp_01:
                ua, ub = _clamp01(ua), _clamp01(ub)
                va, vb = _clamp01(va), _clamp01(vb)
            return [ua, va, ub, vb]

        def modal(self, context, event):
            region = context.region
            mx, my = float(event.mouse_region_x), float(event.mouse_region_y)

            if self._drag_mode == "WAIT_RELEASE":
                if event.type in ("RIGHTMOUSE", "ESC"):
                    STATE.pressed_kind = ""
                    region.tag_redraw()
                    return {"CANCELLED"}
                if event.type == "MOUSEMOVE":
                    hit = find_hit(region, mx, my)
                    STATE.hover_kind = hit[0] if hit else ""
                    region.tag_redraw()
                    return {"RUNNING_MODAL"}
                if event.type == "LEFTMOUSE" and event.value == "RELEASE":
                    pk = self._pending_kind
                    pd = self._pending_data
                    hit = find_hit(region, mx, my)
                    over = (hit is not None and hit[0] == pk)
                    STATE.pressed_kind = ""
                    region.tag_redraw()
                    if not over:
                        return {"CANCELLED"}
                    if pk == "open_base_btn":
                        bpy.ops.dumb_ir.open_base_image("INVOKE_DEFAULT")
                    elif pk == "open_refine_dialog":
                        bpy.ops.dumb_ir.submit_refine("INVOKE_DEFAULT")
                    elif pk == "job_pick_file":
                        bpy.ops.dumb_ir.pick_job_output("INVOKE_DEFAULT", job_id=pd.get("job_id", ""))
                    elif pk == "layer_add":
                        bpy.ops.dumb_ir.add_image_layer("INVOKE_DEFAULT")
                    elif pk == "layer_blend":
                        bpy.ops.wm.call_menu(name="DUMB_IR_MT_blend_modes")
                    return {"FINISHED"}
                return {"RUNNING_MODAL"}

            if event.type in ("LEFTMOUSE", "MIDDLEMOUSE") and event.value == "RELEASE":
                if self._drag_mode == "MASK_PAINT":
                    self._stroke_base_mask = None
                    self._stroke_accum = None
                    act = STATE.get_active_layer()
                    if act is not None and act.get("kind") != "BASE":
                        _sync_mask_to_bpy_image(act)
                        _save_state_to_scene(context.scene)
                        if STATE.auto_sync_comp:
                            sync_compositor_graph(context.scene, STATE)
                if self._drag_mode == "REFINE_DRAW" and STATE.refine_box_uv is not None:
                    ru0, rv0, ru1, rv1 = STATE.refine_box_uv
                    if abs(ru1 - ru0) * STATE.canvas_w < 8 or abs(rv1 - rv0) * STATE.canvas_h < 8:
                        STATE.refine_box_uv = None
                if self._drag_mode in (
                    "slider_opacity", "slider_feather",
                    "REFINE_DRAW", "REFINE_MOVE", "REFINE_RESIZE",
                    "XFORM_MOVE", "XFORM_RESIZE",
                ):
                    _save_state_to_scene(context.scene)
                    if self._drag_mode != "REFINE_DRAW" and STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}

            if event.type == "MOUSEMOVE":
                STATE.cursor_screen = (mx, my)
                if self._drag_mode == "PAN":
                    STATE.pan_x = self._start_pan[0] + (mx - self._start_mx)
                    STATE.pan_y = self._start_pan[1] + (my - self._start_my)
                elif self._drag_mode == "MASK_PAINT":
                    act = STATE.get_active_layer()
                    if act is not None and act.get("kind") != "BASE":
                        self._paint_at(mx, my, act, is_start=False)
                elif self._drag_mode in ("slider_opacity", "slider_feather", "slider_brush_size", "slider_brush_hardness"):
                    self._apply_slider(mx)
                elif STATE.has_canvas():
                    crect = _canvas_screen_rect()
                    su0, sv0 = _screen_to_uv(self._start_mx, self._start_my, crect)
                    cu, cv = _screen_to_uv(mx, my, crect)
                    du, dv = cu - su0, cv - sv0

                    if self._drag_mode == "REFINE_DRAW":
                        u0, v0 = self._start_uv[0], self._start_uv[1]
                        cu, cv = _clamp01(cu), _clamp01(cv)
                        STATE.refine_box_uv = [min(u0, cu), min(v0, cv), max(u0, cu), max(v0, cv)]
                    elif self._drag_mode == "REFINE_MOVE":
                        u0, v0, u1, v1 = self._start_uv
                        bw, bh = u1 - u0, v1 - v0
                        nu0 = max(0.0, min(1.0 - bw, u0 + du))
                        nv0 = max(0.0, min(1.0 - bh, v0 + dv))
                        STATE.refine_box_uv = [nu0, nv0, nu0 + bw, nv0 + bh]
                    elif self._drag_mode == "REFINE_RESIZE":
                        STATE.refine_box_uv = self._apply_box_resize(self._start_uv, du, dv, clamp_01=True)
                    elif self._drag_mode == "XFORM_MOVE":
                        act = STATE.get_active_layer()
                        if act is not None:
                            u0, v0, u1, v1 = self._start_uv
                            act["bbox_uv"] = [u0 + du, v0 + dv, u1 + du, v1 + dv]
                    elif self._drag_mode == "XFORM_RESIZE":
                        act = STATE.get_active_layer()
                        if act is not None:
                            act["bbox_uv"] = self._apply_box_resize(self._start_uv, du, dv, clamp_01=False)
                region.tag_redraw()
            return {"RUNNING_MODAL"}

    class DUMB_IR_OT_key(bpy.types.Operator):
        bl_idname = "dumb_ir.key"
        bl_label = "Image Refiner Key"
        bl_options = {"INTERNAL"}

        action: StringProperty(default="")

        def invoke(self, context, event):
            if not is_ours(context):
                return {"PASS_THROUGH"}
            act = self.action
            if act == "NOOP":
                return {"FINISHED"}
            if act == "TOOL_SELECT":
                STATE.tool = TOOL_SELECT
            elif act == "TOOL_REFINE_BOX":
                STATE.tool = TOOL_REFINE_BOX
            elif act == "TOOL_TRANSFORM":
                STATE.tool = TOOL_TRANSFORM
            elif act == "TOOL_MASK_PAINT":
                STATE.tool = TOOL_MASK_PAINT
            elif act == "FLIP_BRUSH":
                STATE.brush_erase = not STATE.brush_erase
            elif act in ("BRACKET_LEFT", "BRACKET_RIGHT"):
                delta = -1 if act == "BRACKET_LEFT" else 1
                if STATE.tool == TOOL_MASK_PAINT:
                    STATE.brush_radius = max(5.0, min(250.0, STATE.brush_radius + delta * 8.0))
                else:
                    lyr = STATE.get_active_layer()
                    if lyr is not None and lyr.get("kind") == "REFINE" and lyr.get("variants"):
                        vs = lyr["variants"]
                        vi = (int(lyr.get("active_variant", 0)) + delta) % len(vs)
                        lyr["active_variant"] = vi
                        lyr["filepath"] = vs[vi]
                        _save_state_to_scene(context.scene)
                        if STATE.auto_sync_comp:
                            sync_compositor_graph(context.scene, STATE)
            elif act == "FIT":
                STATE.need_fit = True
            elif act == "BEFORE_AFTER":
                STATE.before_after = not STATE.before_after
            elif act == "CLEAR_BOX":
                STATE.refine_box_uv = None
                _save_state_to_scene(context.scene)
            context.region.tag_redraw()
            return {"FINISHED"}

    # -----------------------------------------------------------------------
    # User Operators & Dialogs
    # -----------------------------------------------------------------------

    class DUMB_IR_OT_set_tool(bpy.types.Operator):
        bl_idname = "dumb_ir.set_tool"
        bl_label = "Set Refiner Tool"

        tool: StringProperty(default=TOOL_SELECT)

        def execute(self, context):
            STATE.tool = self.tool
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_open_base_image(bpy.types.Operator, ImportHelper):
        bl_idname = "dumb_ir.open_base_image"
        bl_label = "Open Base Image"
        bl_description = "Load an image file from disk as the Image Refiner base canvas"

        filter_glob: StringProperty(
            default="*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.tga;*.tif;*.tiff;*.exr;*.hdr",
            options={"HIDDEN"},
        )

        def execute(self, context):
            if STATE.set_base_source("FILE", filepath=self.filepath, scene=context.scene):
                _save_state_to_scene(context.scene)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(context.scene, STATE)
                _tag_redraw_all()
                return {"FINISHED"}
            self.report({"ERROR"}, f"Failed to load image: {self.filepath}")
            return {"CANCELLED"}

    def _blender_image_enum_items(self, context):
        items = []
        for img in bpy.data.images:
            if img.name.startswith(TEMP_IMG_PREFIX):
                continue
            items.append((img.name, img.name, ""))
        return items or [("NONE", "No Images", "")]

    class DUMB_IR_OT_pick_blender_image(bpy.types.Operator):
        bl_idname = "dumb_ir.pick_blender_image"
        bl_label = "Pick Blender Image"
        bl_description = "Use an existing Blender Image datablock as the base canvas"

        image_name: EnumProperty(name="Image", items=_blender_image_enum_items)

        def execute(self, context):
            if self.image_name == "NONE":
                return {"CANCELLED"}
            if STATE.set_base_source("BLENDER_IMAGE", blender_image_name=self.image_name, scene=context.scene):
                _save_state_to_scene(context.scene)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(context.scene, STATE)
                _tag_redraw_all()
                return {"FINISHED"}
            self.report({"ERROR"}, f"Image '{self.image_name}' has no pixel data.")
            return {"CANCELLED"}

    class DUMB_IR_OT_use_render_result(bpy.types.Operator):
        bl_idname = "dumb_ir.use_render_result"
        bl_label = "Use Render Result"
        bl_description = "Use Blender's current Render Result as the base canvas"

        def execute(self, context):
            if bpy.data.images.get("Render Result") is None:
                self.report({"ERROR"}, "No 'Render Result' image found. Render a frame first.")
                return {"CANCELLED"}
            if STATE.set_base_source("RENDER_RESULT", scene=context.scene):
                _save_state_to_scene(context.scene)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(context.scene, STATE)
                _tag_redraw_all()
                return {"FINISHED"}
            self.report({"ERROR"}, "Render Result is empty. Render a frame first.")
            return {"CANCELLED"}

    class DUMB_IR_OT_reload_source(bpy.types.Operator):
        bl_idname = "dumb_ir.reload_source"
        bl_label = "Reload Base Image"
        bl_description = "Reload the base image (or refresh Render Result)"

        def execute(self, context):
            if not STATE.has_canvas():
                return {"CANCELLED"}
            STATE.tex_cache.clear()
            base = STATE.layers[0]
            tex, w, h = STATE.get_layer_texture(base, scene=context.scene, force_reload=True)
            if tex is not None and w > 0 and h > 0:
                STATE.canvas_w = w
                STATE.canvas_h = h
                STATE.status_msg = f"Reloaded ({w}x{h})"
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_add_image_layer(bpy.types.Operator, ImportHelper):
        bl_idname = "dumb_ir.add_image_layer"
        bl_label = "Add Image Layer"
        bl_description = "Add an image file from disk as a new compositing layer"

        filter_glob: StringProperty(
            default="*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.tga;*.tif;*.tiff;*.exr",
            options={"HIDDEN"},
        )

        def execute(self, context):
            if not STATE.has_canvas():
                self.report({"ERROR"}, "Load a base image first.")
                return {"CANCELLED"}
            lyr = _make_layer(
                name=os.path.basename(self.filepath),
                kind="IMAGE",
                source_mode="FILE",
                filepath=self.filepath,
                bbox_uv=[0.0, 0.0, 1.0, 1.0],
                opacity=1.0,
                blend_mode="NORMAL",
                feather=0.0,
            )
            STATE.layers.append(lyr)
            STATE.active_layer_idx = len(STATE.layers) - 1
            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_set_blend_mode(bpy.types.Operator):
        bl_idname = "dumb_ir.set_blend_mode"
        bl_label = "Set Layer Blend Mode"

        mode: StringProperty(default="NORMAL")

        def execute(self, context):
            act = STATE.get_active_layer()
            if act is not None:
                act["blend_mode"] = self.mode
                _save_state_to_scene(context.scene)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(context.scene, STATE)
                _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_MT_blend_modes(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_blend_modes"
        bl_label = "Blend Mode"

        def draw(self, context):
            layout = self.layout
            for mid, label, _comp in BLEND_MODES:
                op = layout.operator("dumb_ir.set_blend_mode", text=label)
                op.mode = mid

    class DUMB_IR_OT_sync_comp(bpy.types.Operator):
        bl_idname = "dumb_ir.sync_comp"
        bl_label = "Sync Compositor"
        bl_description = "Rebuild the underlying Blender Compositor node graph from the current layers"

        def execute(self, context):
            if not STATE.has_canvas():
                self.report({"WARNING"}, "No base image loaded.")
                return {"CANCELLED"}
            if sync_compositor_graph(context.scene, STATE):
                STATE.status_msg = "Compositor synced"
                self.report({"INFO"}, "Synced layers to Blender Compositor node graph.")
                _tag_redraw_all()
                return {"FINISHED"}
            self.report({"ERROR"}, "Failed to sync Compositor node graph.")
            return {"CANCELLED"}

    class DUMB_IR_OT_save_composite(bpy.types.Operator, ExportHelper):
        bl_idname = "dumb_ir.save_composite"
        bl_label = "Save Composite"
        bl_description = "Flatten all visible layers and save the composite image to disk"

        filename_ext = ".png"
        filter_glob: StringProperty(default="*.png", options={"HIDDEN"})

        def execute(self, context):
            if not STATE.has_canvas():
                self.report({"ERROR"}, "No base image loaded.")
                return {"CANCELLED"}
            try:
                arr = flatten_canvas_rgba(STATE, context.scene)
                _save_numpy_rgba_to_png(arr, self.filepath, scene=context.scene)
                self.report({"INFO"}, f"Saved composite to {self.filepath}")
                return {"FINISHED"}
            except Exception as exc:
                self.report({"ERROR"}, f"Save failed: {exc}")
                return {"CANCELLED"}

    class DUMB_IR_OT_locate_outputs(bpy.types.Operator):
        bl_idname = "dumb_ir.locate_outputs"
        bl_label = "Locate ComfyUI Outputs"
        bl_description = "Scan pending jobs' output folders and composite finished results into their exact boxes"

        def execute(self, context):
            if not STATE.pending_jobs:
                self.report({"INFO"}, "No pending ComfyUI refine jobs.")
                return {"FINISHED"}
            found_new = locate_outputs_for_jobs(context.scene)
            if found_new > 0:
                self.report({"INFO"}, f"Located {found_new} new ComfyUI output(s) and composited into canvas.")
            else:
                self.report({"INFO"}, "No new outputs found yet.")
            return {"FINISHED"}

    class DUMB_IR_OT_pick_job_output(bpy.types.Operator, ImportHelper):
        bl_idname = "dumb_ir.pick_job_output"
        bl_label = "Pick Output Image"
        bl_description = "Manually pick a rendered image file and composite it into this job's exact box"

        job_id: StringProperty(default="", options={"HIDDEN"})
        filter_glob: StringProperty(
            default="*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.tga;*.tif;*.tiff;*.exr",
            options={"HIDDEN"},
        )

        def execute(self, context):
            job = next((j for j in STATE.pending_jobs if j.get("id") == self.job_id), None)
            if job is None:
                self.report({"ERROR"}, "Job not found.")
                return {"CANCELLED"}
            abs_p = os.path.normpath(bpy.path.abspath(self.filepath))
            if not os.path.isfile(abs_p):
                self.report({"ERROR"}, "Selected file does not exist.")
                return {"CANCELLED"}

            found = list(job.get("found_files", []))
            if abs_p not in found:
                found.append(abs_p)
                job["found_files"] = found

            lid = job.get("layer_id", "")
            _idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
            if lyr is None:
                lyr = _make_layer(
                    name=f"Refine: {job.get('filename_prefix', 'edit')}",
                    kind="REFINE",
                    source_mode="FILE",
                    filepath=abs_p,
                    bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                    opacity=1.0,
                    blend_mode="NORMAL",
                    feather=float(job.get("feather", 24.0)),
                    job_id=job.get("job_id", ""),
                    prompt=job.get("prompt", ""),
                    output_dir=job.get("output_dir", ""),
                    filename_prefix=job.get("filename_prefix", ""),
                    variants=found,
                    active_variant=len(found) - 1,
                )
                STATE.layers.append(lyr)
                STATE.active_layer_idx = len(STATE.layers) - 1
                job["layer_id"] = lyr["id"]
            else:
                lyr["variants"] = found
                lyr["active_variant"] = len(found) - 1
                lyr["filepath"] = abs_p

            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_refresh_pools(bpy.types.Operator):
        bl_idname = "dumb_ir.refresh_pools"
        bl_label = "Refresh Pools"

        def execute(self, context):
            global _CACHED_POOLS
            pools = _query_deadline_pools()
            _CACHED_POOLS = pools
            _save_pools_cache(pools)
            self.report({"INFO"}, f"Pools updated: {', '.join(pools)}")
            return {"FINISHED"}

    class DUMB_IR_OT_test_comfy_server(bpy.types.Operator):
        bl_idname = "dumb_ir.test_comfy_server"
        bl_label = "Test ComfyUI Server"
        bl_description = "Test connection to the configured ComfyUI server URL"

        server_url: StringProperty(default="http://127.0.0.1:8188")

        def execute(self, context):
            ok, msg = comfy_test_connection(self.server_url)
            self.report({"INFO"} if ok else {"ERROR"}, f"ComfyUI ({self.server_url}): {msg}")
            return {"FINISHED"}

    class DUMB_IR_OT_submit_refine(bpy.types.Operator):
        bl_idname = "dumb_ir.submit_refine"
        bl_label = "Refine Area with ComfyUI"
        bl_description = "Crop the selected area and send to ComfyUI (Direct Server or Deadline Farm)"

        backend: EnumProperty(
            name="Backend",
            items=[
                ("COMFY_DIRECT", "ComfyUI Server (Direct)", "Send directly to a running ComfyUI HTTP server and auto-load results"),
                ("DEADLINE", "Deadline Farm", "Submit parallel tasks to Thinkbox Deadline"),
            ],
            default="COMFY_DIRECT",
        )
        comfy_url: StringProperty(name="ComfyUI URL", default="http://127.0.0.1:8188")
        direct_outputs: IntProperty(name="Outputs (Batch)", default=2, min=1, max=20)
        preset: EnumProperty(name="Preset", items=_get_preset_items)
        prompt: StringProperty(name="Edit Instruction", default="")
        ref_image_path: StringProperty(name="Reference Image (<Picture 2>)", subtype="FILE_PATH", default="")
        match_crop_size: BoolProperty(
            name="Match Crop Pixel Size",
            description="Generate at the crop's native pixel size (nearest valid model multiple) instead of Target Megapixels",
            default=False,
        )
        megapixels: FloatProperty(name="Target Megapixels", default=4.0, min=0.05, max=24.0)
        steps: IntProperty(name="Steps", default=4, min=1, max=50)
        cfg: FloatProperty(name="CFG", default=1.0, min=0.5, max=15.0)
        enable_pe: BoolProperty(name="Enable Prompt Enhancer", default=True)
        feather: FloatProperty(name="Edge Feather (px)", default=24.0, min=0.0, max=200.0)
        output_dir: StringProperty(name="Output Folder", subtype="DIR_PATH", default="")
        filename_prefix: StringProperty(name="Filename Prefix", default="")
        num_tasks: IntProperty(name="Tasks", default=1, min=1, max=50)
        batch_size: IntProperty(name="Batch Size", default=1, min=1, max=20)
        seed_mode: EnumProperty(
            name="Seed Mode",
            items=[
                ("randomize", "Randomize", ""),
                ("increment", "Increment", ""),
                ("fixed", "Fixed", ""),
            ],
            default="randomize",
        )
        base_seed: IntProperty(name="Base Seed", default=42, min=0, max=2147483647)
        deadline_pool: EnumProperty(name="Pool", items=_get_pool_items)
        job_priority: IntProperty(name="Priority", default=50, min=1, max=100)

        def invoke(self, context, event):
            if not STATE.has_canvas() or STATE.refine_box_uv is None:
                self.report({"ERROR"}, "Draw a Refine Box on the canvas first.")
                return {"CANCELLED"}

            _refresh_preset_cache()
            prefs = _load_comfy_user_prefs()
            if prefs.get("backend") in ("COMFY_DIRECT", "DEADLINE"):
                self.backend = prefs["backend"]
            if prefs.get("comfy_url"):
                self.comfy_url = prefs["comfy_url"]
            if prefs.get("direct_outputs"):
                self.direct_outputs = int(prefs["direct_outputs"])
            if "match_crop_size" in prefs:
                self.match_crop_size = bool(prefs["match_crop_size"])
            if not self.output_dir and prefs.get("output_dir"):
                self.output_dir = prefs["output_dir"]
            if prefs.get("priority"):
                self.job_priority = int(prefs["priority"])
            pool = prefs.get("pool")
            if pool and pool in {x[0] for x in _get_pool_items(self, context)}:
                self.deadline_pool = pool

            stamp = datetime.datetime.now().strftime("%H%M%S")
            self.filename_prefix = f"refine_{stamp}"

            preset_obj = _PRESET_OBJECTS.get(self.preset)
            if preset_obj and os.path.isfile(preset_obj.get("workflow_path", "")) and not self.prompt:
                try:
                    with open(preset_obj["workflow_path"], "r", encoding="utf-8") as f:
                        wf_data = json.load(f)
                    defs = extract_preset_defaults(wf_data, preset_obj)
                    self.prompt = defs.get("prompt", "")
                except Exception:
                    pass

            try:
                return context.window_manager.invoke_props_dialog(self, width=480, confirm_text="Submit")
            except TypeError:
                return context.window_manager.invoke_props_dialog(self, width=480)

        def draw(self, context):
            layout = self.layout
            px0, py0, px1, py1 = uv_to_pixel_bbox(STATE.refine_box_uv, STATE.canvas_w, STATE.canvas_h)
            cw, ch = px1 - px0, py1 - py0
            eff_mp = crop_megapixels(cw, ch) if self.match_crop_size else self.megapixels
            out_dims = compute_output_dimensions(cw, ch, eff_mp)

            box = layout.box()
            info = f"Crop Region: {cw} x {ch} px  (at {px0},{py0})"
            if out_dims:
                info += f"  ->  ComfyUI: {out_dims[0]} x {out_dims[1]} px"
            box.label(text=info, icon="IMAGE_PLANE")

            layout.prop(self, "backend", expand=True)
            layout.prop(self, "preset")
            layout.prop(self, "prompt")
            layout.prop(self, "ref_image_path")

            layout.prop(self, "match_crop_size")
            row = layout.row(align=True)
            sub_mp = row.row(align=True)
            sub_mp.enabled = not self.match_crop_size
            sub_mp.prop(self, "megapixels")
            preset_obj = _PRESET_OBJECTS.get(self.preset)
            extra_keys = {p.get("key") for p in (preset_obj.get("extra_params", []) if preset_obj else [])}
            if "enable_pe" in extra_keys:
                row.prop(self, "enable_pe")
            if "steps" in extra_keys or "cfg" in extra_keys:
                row2 = layout.row(align=True)
                if "steps" in extra_keys:
                    row2.prop(self, "steps")
                if "cfg" in extra_keys:
                    row2.prop(self, "cfg")
            layout.prop(self, "feather")

            box = layout.box()
            is_in_wf_batch = bool(preset_obj and preset_obj.get("prompt_batch"))
            if is_in_wf_batch:
                box.label(
                    text="In-Workflow JSON Batch: generates all variations in 1 pass (no model reload)",
                    icon="INFO",
                )
            if self.backend == "COMFY_DIRECT":
                row = box.row(align=True)
                row.prop(self, "comfy_url")
                op = row.operator("dumb_ir.test_comfy_server", text="Test", icon="LINKED")
                op.server_url = self.comfy_url
                box.prop(self, "output_dir", text="Local Output (Optional)")
                box.prop(self, "filename_prefix")
                row = box.row(align=True)
                row.prop(self, "direct_outputs")
                row.prop(self, "seed_mode")
                if self.seed_mode in ("increment", "fixed"):
                    box.prop(self, "base_seed")
            else:
                box.prop(self, "output_dir")
                box.prop(self, "filename_prefix")
                row = box.row(align=True)
                row.prop(self, "num_tasks")
                row.prop(self, "batch_size")
                row = box.row(align=True)
                row.prop(self, "seed_mode")
                if self.seed_mode in ("increment", "fixed"):
                    row.prop(self, "base_seed")
                row = box.row(align=True)
                row.prop(self, "deadline_pool")
                row.operator("dumb_ir.refresh_pools", text="", icon="FILE_REFRESH")
                box.prop(self, "job_priority", slider=True)

        def execute(self, context):
            preset = _PRESET_OBJECTS.get(self.preset)
            if not preset:
                self.report({"ERROR"}, "No valid ComfyUI preset selected.")
                return {"CANCELLED"}

            raw_out_dir = (self.output_dir or "").strip()
            if self.backend == "COMFY_DIRECT":
                if raw_out_dir:
                    out_dir = os.path.normpath(bpy.path.abspath(raw_out_dir))
                elif bpy.data.filepath:
                    out_dir = os.path.join(os.path.dirname(bpy.data.filepath), "ImageRefiner_Outputs")
                else:
                    out_dir = os.path.join(tempfile.gettempdir(), "ImageRefiner_Outputs")
            else:
                if not raw_out_dir:
                    self.report({"ERROR"}, "Please set an Output Folder before submitting.")
                    return {"CANCELLED"}
                out_dir = os.path.normpath(bpy.path.abspath(raw_out_dir))

            try:
                os.makedirs(out_dir, exist_ok=True)
            except Exception as exc:
                self.report({"ERROR"}, f"Cannot access Output Folder '{out_dir}': {exc}")
                return {"CANCELLED"}

            bbox_uv = list(STATE.refine_box_uv)
            px0, py0, px1, py1 = uv_to_pixel_bbox(bbox_uv, STATE.canvas_w, STATE.canvas_h)
            prefix = (self.filename_prefix or f"refine_{int(time.time())}").strip()

            try:
                with open(preset["workflow_path"], "r", encoding="utf-8") as f:
                    wf_data = json.load(f)

                seed_targets = [
                    [str(s["node_id"]), s["input_name"]]
                    for s in (preset.get("seeds") or [])
                    if s.get("node_id") and s.get("input_name")
                ]
                out_spec = preset.get("output") or {}
                out_node_ids = [str(out_spec["node_id"])] if out_spec.get("node_id") else None

                if self.backend == "COMFY_DIRECT":
                    ok, msg = comfy_test_connection(self.comfy_url, timeout=4)
                    if not ok:
                        self.report({"ERROR"}, f"Cannot reach ComfyUI at {self.comfy_url}: {msg}")
                        return {"CANCELLED"}

                    tmp_dir = tempfile.mkdtemp(prefix="ir_direct_")
                    canvas_arr = flatten_canvas_rgba(STATE, context.scene)
                    crop_arr = canvas_arr[py0:py1, px0:px1, :]
                    crop_png = os.path.join(tmp_dir, f"pic1_{prefix}.png")
                    _save_numpy_rgba_to_png(crop_arr, crop_png, scene=context.scene)

                    staged_images = [crop_png]
                    ref_filenames = []
                    if self.ref_image_path and self.ref_image_path.strip():
                        abs_ref = os.path.normpath(bpy.path.abspath(self.ref_image_path))
                        if not os.path.isfile(abs_ref):
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            raise ValueError(f"Reference image not found: {self.ref_image_path}")
                        ref_dest = os.path.join(tmp_dir, f"pic2_{os.path.basename(abs_ref)}")
                        shutil.copy2(abs_ref, ref_dest)
                        staged_images.append(ref_dest)
                        ref_filenames.append(os.path.basename(ref_dest))

                    is_in_wf_batch = bool(preset.get("prompt_batch"))
                    total_outputs = max(1, int(self.direct_outputs))
                    eff_mp = crop_megapixels(px1 - px0, py1 - py0) if self.match_crop_size else float(self.megapixels)
                    api_wf = build_patched_api_workflow(
                        wf_data=wf_data,
                        preset=preset,
                        prompt_text=self.prompt,
                        source_image_filename=os.path.basename(crop_png),
                        ref_image_filenames=ref_filenames,
                        filename_prefix=prefix,
                        extra_param_values={
                            "megapixels": eff_mp,
                            "enable_pe": bool(self.enable_pe),
                            "steps": int(self.steps),
                            "cfg": float(self.cfg),
                        },
                        batch_count=total_outputs if is_in_wf_batch else None,
                    )

                    jid = uuid.uuid4().hex[:10]
                    job_rec = {
                        "id": jid,
                        "job_id": f"direct_{jid}",
                        "output_dir": out_dir,
                        "filename_prefix": prefix,
                        "bbox_uv": bbox_uv,
                        "bbox_px": [px0, py0, px1, py1],
                        "canvas_size": [STATE.canvas_w, STATE.canvas_h],
                        "feather": float(self.feather),
                        "prompt": self.prompt,
                        "expected_count": total_outputs,
                        "submitted_at": time.time(),
                        "layer_id": "",
                        "found_files": [],
                        "is_active_direct": True,
                        "status_text": "Queued...",
                    }
                    STATE.pending_jobs.append(job_rec)
                    STATE.refine_box_uv = None
                    STATE.status_msg = f"Direct ComfyUI: {prefix} ({total_outputs} output(s))"
                    _save_comfy_user_prefs(
                        raw_out_dir, self.deadline_pool, self.job_priority,
                        backend=self.backend, comfy_url=self.comfy_url,
                        direct_outputs=total_outputs, match_crop_size=self.match_crop_size,
                    )
                    _save_state_to_scene(context.scene)

                    worker_spec = {
                        "id": jid,
                        "server_url": self.comfy_url,
                        "api_prompt": api_wf,
                        "output_dir": out_dir,
                        "num_outputs": 1 if is_in_wf_batch else total_outputs,
                        "seed_mode": self.seed_mode,
                        "base_seed": int(self.base_seed),
                        "seed_targets": seed_targets,
                        "filename_prefix": prefix,
                        "output_node_ids": out_node_ids,
                        "staged_files": staged_images,
                        "temp_dir": tmp_dir,
                    }
                    threading.Thread(target=_run_direct_comfy_worker, args=(worker_spec,), daemon=True).start()
                    _ensure_direct_worker_timer()
                    _tag_redraw_all()
                    self.report({"INFO"}, f"Sent '{prefix}' ({total_outputs} output(s)) to ComfyUI at {self.comfy_url}")
                    return {"FINISHED"}

                # --- Deadline Farm Backend ---
                deadline_cmd = _get_deadline_path()
                if not deadline_cmd:
                    self.report({"ERROR"}, "Deadline Command Path not configured in DumbTools Preferences.")
                    return {"CANCELLED"}

                with tempfile.TemporaryDirectory(prefix="ir_comfy_") as tmp_dir:
                    canvas_arr = flatten_canvas_rgba(STATE, context.scene)
                    crop_arr = canvas_arr[py0:py1, px0:px1, :]
                    crop_png = os.path.join(tmp_dir, f"pic1_{prefix}.png")
                    _save_numpy_rgba_to_png(crop_arr, crop_png, scene=context.scene)

                    staged_images = [crop_png]
                    ref_filenames = []
                    if self.ref_image_path and self.ref_image_path.strip():
                        abs_ref = os.path.normpath(bpy.path.abspath(self.ref_image_path))
                        if not os.path.isfile(abs_ref):
                            raise ValueError(f"Reference image not found: {self.ref_image_path}")
                        ref_dest = os.path.join(tmp_dir, f"pic2_{os.path.basename(abs_ref)}")
                        shutil.copy2(abs_ref, ref_dest)
                        staged_images.append(ref_dest)
                        ref_filenames.append(os.path.basename(ref_dest))

                    is_in_wf_batch = bool(preset.get("prompt_batch"))
                    num_tasks = max(1, int(self.num_tasks))
                    batch_size = max(1, int(self.batch_size))
                    total_outputs = num_tasks * batch_size
                    eff_mp = crop_megapixels(px1 - px0, py1 - py0) if self.match_crop_size else float(self.megapixels)

                    api_wf = build_patched_api_workflow(
                        wf_data=wf_data,
                        preset=preset,
                        prompt_text=self.prompt,
                        source_image_filename=os.path.basename(crop_png),
                        ref_image_filenames=ref_filenames,
                        filename_prefix=prefix,
                        extra_param_values={
                            "megapixels": eff_mp,
                            "enable_pe": bool(self.enable_pe),
                            "steps": int(self.steps),
                            "cfg": float(self.cfg),
                        },
                        batch_count=batch_size if is_in_wf_batch else None,
                    )

                    wf_api_path = os.path.join(tmp_dir, "workflow_api.json")
                    with open(wf_api_path, "w", encoding="utf-8") as f:
                        json.dump(api_wf, f, indent=2)

                    job_name = f"ImageRefiner_{prefix}"

                    job_info_path = os.path.join(tmp_dir, "job_info.job")
                    plugin_info_path = os.path.join(tmp_dir, "plugin_info.plugin")
                    with open(job_info_path, "w", encoding="utf-8") as f:
                        f.write("Plugin=ComfyUI\n")
                        f.write(f"Name={job_name}\n")
                        if is_in_wf_batch:
                            f.write(f"Frames=1-{num_tasks}\n")
                            f.write("ChunkSize=1\n")
                        else:
                            f.write(f"Frames=1-{total_outputs}\n")
                            f.write(f"ChunkSize={batch_size}\n")
                        f.write(f"Priority={int(self.job_priority)}\n")
                        f.write(f"Pool={self.deadline_pool}\n")
                        f.write(f"OutputDirectory0={out_dir}\n")

                    out_node_ids_str = str(out_spec.get("node_id", "")) if out_spec.get("node_id") else ""
                    with open(plugin_info_path, "w", encoding="utf-8") as f:
                        f.write("WorkflowFile=workflow_api.json\n")
                        f.write(f"OutputDirectory={out_dir}\n")
                        f.write(f"FilenamePrefix={prefix}\n")
                        f.write(f"SeedMode={self.seed_mode}\n")
                        f.write(f"BaseSeed={int(self.base_seed)}\n")
                        if seed_targets:
                            f.write(f"SeedTargetsJson={json.dumps(seed_targets)}\n")
                        if out_node_ids_str:
                            f.write(f"OutputNodeIds={out_node_ids_str}\n")

                    cmd = [deadline_cmd, "-SubmitJob", job_info_path, plugin_info_path, wf_api_path]
                    cmd.extend(staged_images)
                    res = subprocess.run(
                        cmd,
                        shell=False,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        env=_create_clean_deadline_environment(),
                        timeout=60,
                    )
                    if res.returncode != 0:
                        err = (res.stderr or res.stdout or "Unknown Deadline error").strip()
                        self.report({"ERROR"}, f"Deadline submission failed: {err}")
                        return {"CANCELLED"}

                    job_id = ""
                    for line in res.stdout.splitlines():
                        if "JobID=" in line:
                            job_id = line.split("JobID=", 1)[1].strip()
                            break

                # Save self-describing sidecar metadata next to outputs
                meta_path = os.path.join(out_dir, f"{prefix}.refine_meta.json")
                try:
                    with open(meta_path, "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "job_id": job_id,
                                "bbox_uv": bbox_uv,
                                "bbox_px": [px0, py0, px1, py1],
                                "canvas_size": [STATE.canvas_w, STATE.canvas_h],
                                "feather": float(self.feather),
                                "prompt": self.prompt,
                                "filename_prefix": prefix,
                            },
                            f,
                            indent=2,
                        )
                except Exception:
                    pass

                STATE.pending_jobs.append({
                    "id": uuid.uuid4().hex[:10],
                    "job_id": job_id,
                    "output_dir": out_dir,
                    "filename_prefix": prefix,
                    "bbox_uv": bbox_uv,
                    "bbox_px": [px0, py0, px1, py1],
                    "canvas_size": [STATE.canvas_w, STATE.canvas_h],
                    "feather": float(self.feather),
                    "prompt": self.prompt,
                    "expected_count": total_outputs,
                    "submitted_at": time.time(),
                    "layer_id": "",
                    "found_files": [],
                })
                STATE.refine_box_uv = None
                STATE.status_msg = f"Submitted {prefix} ({total_outputs} outputs)"
                _save_comfy_user_prefs(
                    out_dir, self.deadline_pool, self.job_priority,
                    backend=self.backend, comfy_url=self.comfy_url, match_crop_size=self.match_crop_size,
                )
                _save_state_to_scene(context.scene)
                _ensure_auto_check_timer()
                _tag_redraw_all()
                self.report({"INFO"}, f"Submitted ComfyUI refine job '{prefix}' (JobID: {job_id or 'unknown'})")
                return {"FINISHED"}

            except Exception as exc:
                self.report({"ERROR"}, f"Refine submission failed: {exc}")
                return {"CANCELLED"}

    # -----------------------------------------------------------------------
    # Native Blender N-Panel (UI Region) Properties, Lists & Panels
    # -----------------------------------------------------------------------

    _SYNCING_UI_PROPS = False

    def _sync_state_to_ui_props(scene=None):
        global _SYNCING_UI_PROPS
        sc = scene or getattr(bpy.context, "scene", None)
        if sc is None or not hasattr(sc, "dumb_ir"):
            return
        ir_p = sc.dumb_ir
        _SYNCING_UI_PROPS = True
        try:
            ir_p.layers.clear()
            for lyr in STATE.layers:
                item = ir_p.layers.add()
                item.layer_id = lyr.get("id", "")
                item.name = lyr.get("name", "Layer")
                item.kind = lyr.get("kind", "IMAGE")
                item.visible = bool(lyr.get("visible", True))
                item.pending_confirm = bool(lyr.get("pending_confirm", False))
                vs = lyr.get("variants", [])
                if item.kind == "REFINE" and len(vs) > 1:
                    vi = max(0, min(len(vs) - 1, int(lyr.get("active_variant", 0))))
                    item.variant_info = f"{vi + 1}/{len(vs)}"
                else:
                    item.variant_info = ""

            if STATE.layers:
                ir_p.active_layer_index = max(0, min(len(STATE.layers) - 1, int(STATE.active_layer_idx)))
                act = STATE.get_active_layer()
                if act is not None:
                    ir_p.active_blend_mode = act.get("blend_mode", "NORMAL")
                    ir_p.active_opacity = float(act.get("opacity", 1.0))
                    ir_p.active_feather = float(act.get("feather", 0.0))
            else:
                ir_p.active_layer_index = 0

            ir_p.brush_mode = "ERASE" if STATE.brush_erase else "REVEAL"
            ir_p.brush_radius = float(STATE.brush_radius)
            ir_p.brush_hardness = float(STATE.brush_hardness)
            ir_p.brush_strength = float(STATE.brush_strength)
            ir_p.before_after = bool(STATE.before_after)
            ir_p.auto_check_outputs = bool(STATE.auto_check_outputs)
            ir_p.auto_sync_comp = bool(STATE.auto_sync_comp)
        except Exception:
            pass
        finally:
            _SYNCING_UI_PROPS = False

    def _on_ui_item_name_update(self, context):
        if _SYNCING_UI_PROPS:
            return
        _idx, lyr = STATE.get_layer_by_id(self.layer_id)
        if lyr is not None:
            lyr["name"] = self.name
            _save_state_to_scene(context.scene)

    def _on_ui_item_visible_update(self, context):
        if _SYNCING_UI_PROPS:
            return
        _idx, lyr = STATE.get_layer_by_id(self.layer_id)
        if lyr is not None:
            lyr["visible"] = bool(self.visible)
            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()

    def _on_ui_active_layer_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        if 0 <= self.active_layer_index < len(STATE.layers):
            STATE.active_layer_idx = int(self.active_layer_index)
            _sync_state_to_ui_props(context.scene)
            _tag_redraw_all()

    def _on_ui_layer_prop_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        act = STATE.get_active_layer()
        if act is not None:
            act["blend_mode"] = self.active_blend_mode
            act["opacity"] = _clamp01(self.active_opacity)
            act["feather"] = max(0.0, float(self.active_feather))
            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()

    def _on_ui_brush_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        STATE.brush_erase = (self.brush_mode == "ERASE")
        STATE.brush_radius = float(self.brush_radius)
        STATE.brush_hardness = float(self.brush_hardness)
        STATE.brush_strength = float(self.brush_strength)
        _tag_redraw_all()

    def _on_ui_option_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        STATE.before_after = bool(self.before_after)
        STATE.auto_check_outputs = bool(self.auto_check_outputs)
        STATE.auto_sync_comp = bool(self.auto_sync_comp)
        if STATE.auto_check_outputs:
            _ensure_auto_check_timer()
        _save_state_to_scene(context.scene)
        _tag_redraw_all()

    class DUMB_IR_LayerUIItem(bpy.types.PropertyGroup):
        layer_id: StringProperty(default="")
        name: StringProperty(name="Name", default="Layer", update=_on_ui_item_name_update)
        kind: StringProperty(default="IMAGE")
        visible: BoolProperty(name="Visible", default=True, update=_on_ui_item_visible_update)
        variant_info: StringProperty(default="")
        pending_confirm: BoolProperty(default=False)

    class DUMB_IR_SceneProps(bpy.types.PropertyGroup):
        layers: CollectionProperty(type=DUMB_IR_LayerUIItem)
        active_layer_index: IntProperty(name="Active Layer", default=0, update=_on_ui_active_layer_changed)
        active_blend_mode: EnumProperty(
            name="Blend",
            items=[(m[0], m[1], "") for m in BLEND_MODES],
            default="NORMAL",
            update=_on_ui_layer_prop_changed,
        )
        active_opacity: FloatProperty(
            name="Opacity", default=1.0, min=0.0, max=1.0, subtype="FACTOR", update=_on_ui_layer_prop_changed
        )
        active_feather: FloatProperty(
            name="Feather", default=0.0, min=0.0, max=200.0, subtype="PIXEL", update=_on_ui_layer_prop_changed
        )
        brush_mode: EnumProperty(
            name="Mask Brush",
            items=[("ERASE", "Erase", "Paint black to hide/blend"), ("REVEAL", "Reveal", "Paint white to restore")],
            default="ERASE",
            update=_on_ui_brush_changed,
        )
        brush_radius: FloatProperty(
            name="Brush Size", default=45.0, min=5.0, max=250.0, subtype="PIXEL", update=_on_ui_brush_changed
        )
        brush_hardness: FloatProperty(
            name="Hardness", default=0.25, min=0.0, max=1.0, subtype="FACTOR", update=_on_ui_brush_changed
        )
        brush_strength: FloatProperty(
            name="Strength", default=0.85, min=0.05, max=1.0, subtype="FACTOR", update=_on_ui_brush_changed
        )
        before_after: BoolProperty(name="Before / After", default=False, update=_on_ui_option_changed)
        auto_check_outputs: BoolProperty(name="Auto-Check Outputs", default=True, update=_on_ui_option_changed)
        auto_sync_comp: BoolProperty(name="Auto-Sync Compositor", default=True, update=_on_ui_option_changed)

    class DUMB_IR_UL_layers(bpy.types.UIList):
        def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
            if self.layout_type in {"DEFAULT", "COMPACT"}:
                row = layout.row(align=True)
                kind_icon = "RENDERLAYERS" if item.kind == "BASE" else ("SHADERFX" if item.kind == "REFINE" else "IMAGE_DATA")
                row.prop(item, "name", text="", emboss=False, icon=kind_icon)
                if item.variant_info:
                    row.label(text=item.variant_info)
                vis_icon = "HIDE_OFF" if item.visible else "HIDE_ON"
                row.prop(item, "visible", text="", emboss=False, icon=vis_icon)
            elif self.layout_type == "GRID":
                layout.alignment = "CENTER"
                layout.label(text=item.name)

    class DUMB_IR_OT_toggle_before_after(bpy.types.Operator):
        bl_idname = "dumb_ir.toggle_before_after"
        bl_label = "Toggle Before / After"

        def execute(self, context):
            STATE.before_after = not STATE.before_after
            _sync_state_to_ui_props(context.scene)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_layer_action(bpy.types.Operator):
        bl_idname = "dumb_ir.layer_action"
        bl_label = "Layer Action"

        action: StringProperty(default="")

        def execute(self, context):
            act_name = self.action
            idx = STATE.active_layer_idx
            act = STATE.get_active_layer()

            if act_name == "UP" and 1 <= idx < len(STATE.layers) - 1:
                STATE.layers[idx], STATE.layers[idx + 1] = STATE.layers[idx + 1], STATE.layers[idx]
                STATE.active_layer_idx = idx + 1
            elif act_name == "DOWN" and idx > 1:
                STATE.layers[idx], STATE.layers[idx - 1] = STATE.layers[idx - 1], STATE.layers[idx]
                STATE.active_layer_idx = idx - 1
            elif act_name == "DUP" and 1 <= idx < len(STATE.layers):
                dup = copy.deepcopy(STATE.layers[idx])
                dup["id"] = uuid.uuid4().hex[:10]
                dup["name"] = dup.get("name", "Layer") + " Copy"
                STATE.layers.insert(idx + 1, dup)
                STATE.active_layer_idx = idx + 1
            elif act_name == "DEL" and 1 <= idx < len(STATE.layers):
                lid = act.get("id", "") if act else ""
                STATE.mask_arrays.pop(lid, None)
                STATE.mask_textures.pop(lid, None)
                for job in STATE.pending_jobs:
                    if job.get("layer_id") == lid:
                        job["layer_id"] = ""
                STATE.layers.pop(idx)
                STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
            elif act_name == "RESET_BOUNDS" and act is not None and act.get("kind") != "BASE":
                act["bbox_uv"] = [0.0, 0.0, 1.0, 1.0]
            elif act_name == "CONFIRM" and act is not None and act.get("kind") == "REFINE":
                variants = act.get("variants", [])
                if variants:
                    vi = max(0, min(len(variants) - 1, int(act.get("active_variant", 0))))
                    best = variants[vi]
                    act["filepath"] = best
                    act["variants"] = [best]
                    act["active_variant"] = 0
                act["pending_confirm"] = False
                for job in STATE.pending_jobs:
                    if job.get("layer_id") == act.get("id"):
                        job["status_text"] = "Confirmed"
            elif act_name == "DISCARD" and 1 <= idx < len(STATE.layers):
                lid = act.get("id", "") if act else ""
                STATE.mask_arrays.pop(lid, None)
                STATE.mask_textures.pop(lid, None)
                for job in STATE.pending_jobs:
                    if job.get("layer_id") == lid:
                        job["layer_id"] = ""
                STATE.layers.pop(idx)
                STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
            elif act_name in ("VAR_PREV", "VAR_NEXT") and act is not None and act.get("kind") == "REFINE":
                vs = act.get("variants", [])
                if vs:
                    delta = -1 if act_name == "VAR_PREV" else 1
                    vi = (int(act.get("active_variant", 0)) + delta) % len(vs)
                    act["active_variant"] = vi
                    act["filepath"] = vs[vi]
            else:
                return {"CANCELLED"}

            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_mask_action(bpy.types.Operator):
        bl_idname = "dumb_ir.mask_action"
        bl_label = "Layer Mask Action"

        action: StringProperty(default="PAINT")

        def execute(self, context):
            act = STATE.get_active_layer()
            if self.action == "PAINT":
                STATE.tool = TOOL_MASK_PAINT
                _tag_redraw_all()
                return {"FINISHED"}
            if act is None or act.get("kind") == "BASE":
                return {"CANCELLED"}
            if self.action == "INVERT":
                m2d = _ensure_layer_mask_array(act)
                STATE.mask_arrays[act["id"]] = 1.0 - m2d
                _refresh_mask_texture(act)
                _sync_mask_to_bpy_image(act)
            elif self.action == "RESET":
                lid = act.get("id", "")
                STATE.mask_arrays.pop(lid, None)
                STATE.mask_textures.pop(lid, None)
                mname = act.get("mask_image_name", "")
                if mname and mname in bpy.data.images:
                    try:
                        bpy.data.images.remove(bpy.data.images[mname])
                    except Exception:
                        pass
                act["mask_image_name"] = ""
            _save_state_to_scene(context.scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(context.scene, STATE)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_job_action(bpy.types.Operator):
        bl_idname = "dumb_ir.job_action"
        bl_label = "Refine Job Action"

        action: StringProperty(default="REMOVE")
        index: IntProperty(default=-1)

        def execute(self, context):
            if self.action == "REMOVE" and 0 <= self.index < len(STATE.pending_jobs):
                STATE.pending_jobs.pop(self.index)
                _save_state_to_scene(context.scene)
                _tag_redraw_all()
                return {"FINISHED"}
            return {"CANCELLED"}

    class DUMB_IR_PT_layers(bpy.types.Panel):
        bl_label = "Layers"
        bl_idname = "DUMB_IR_PT_layers"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            row = layout.row()
            row.template_list("DUMB_IR_UL_layers", "", ir_p, "layers", ir_p, "active_layer_index", rows=5)
            col = row.column(align=True)
            col.operator("dumb_ir.add_image_layer", text="", icon="ADD")
            col.operator("dumb_ir.layer_action", text="", icon="REMOVE").action = "DEL"
            col.separator()
            col.operator("dumb_ir.layer_action", text="", icon="TRIA_UP").action = "UP"
            col.operator("dumb_ir.layer_action", text="", icon="TRIA_DOWN").action = "DOWN"
            col.separator()
            col.operator("dumb_ir.layer_action", text="", icon="DUPLICATE").action = "DUP"

            act = STATE.get_active_layer()
            if act is None:
                return

            if act.get("kind") == "REFINE" and act.get("pending_confirm", False):
                box = layout.box()
                vs = act.get("variants", [])
                if len(vs) > 1:
                    vrow = box.row(align=True)
                    vrow.operator("dumb_ir.layer_action", text="", icon="TRIA_LEFT").action = "VAR_PREV"
                    vi = max(0, min(len(vs) - 1, int(act.get("active_variant", 0))))
                    vrow.label(text=f"Variant {vi + 1} / {len(vs)}")
                    vrow.operator("dumb_ir.layer_action", text="", icon="TRIA_RIGHT").action = "VAR_NEXT"
                crow = box.row(align=True)
                crow.operator("dumb_ir.layer_action", text="Confirm Best", icon="CHECKMARK").action = "CONFIRM"
                crow.operator("dumb_ir.layer_action", text="Discard", icon="X").action = "DISCARD"

            box = layout.box()
            if act.get("kind") != "BASE":
                row = box.row(align=True)
                row.prop(ir_p, "active_blend_mode", text="")
                row.operator("dumb_ir.layer_action", text="Reset", icon="LOOP_BACK").action = "RESET_BOUNDS"
            box.prop(ir_p, "active_opacity", slider=True)
            if act.get("kind") != "BASE":
                box.prop(ir_p, "active_feather", slider=True)

    class DUMB_IR_PT_mask(bpy.types.Panel):
        bl_label = "Layer Mask"
        bl_idname = "DUMB_IR_PT_mask"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return
            act = STATE.get_active_layer()
            if act is None or act.get("kind") == "BASE":
                layout.label(text="Select a non-base layer to paint mask", icon="INFO")
                return

            layout.operator("dumb_ir.mask_action", text="Paint Mask (M)", icon="BRUSH_DATA",
                            depress=(STATE.tool == TOOL_MASK_PAINT)).action = "PAINT"
            layout.prop(ir_p, "brush_mode", expand=True)
            layout.prop(ir_p, "brush_radius", slider=True)
            layout.prop(ir_p, "brush_hardness", slider=True)
            layout.prop(ir_p, "brush_strength", slider=True)
            row = layout.row(align=True)
            row.operator("dumb_ir.mask_action", text="Invert", icon="IMAGE_ALPHA").action = "INVERT"
            row.operator("dumb_ir.mask_action", text="Reset Mask", icon="X").action = "RESET"

    class DUMB_IR_PT_comfy(bpy.types.Panel):
        bl_label = "ComfyUI Refine"
        bl_idname = "DUMB_IR_PT_comfy"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            has_box = STATE.has_canvas() and STATE.refine_box_uv is not None

            col = layout.column(align=True)
            col.enabled = has_box
            col.operator("dumb_ir.submit_refine", text="Refine Selected Area...", icon="SHADERFX")
            if not has_box:
                layout.label(text="Draw a Refine Box first (B)", icon="SELECT_SET")

            row = layout.row(align=True)
            row.operator("dumb_ir.locate_outputs", text="Locate Outputs", icon="VIEWZOOM")
            if ir_p is not None:
                row.prop(ir_p, "auto_check_outputs", text="Auto", toggle=True)
                layout.prop(ir_p, "auto_sync_comp")

            if STATE.pending_jobs:
                layout.separator()
                for idx in range(len(STATE.pending_jobs) - 1, -1, -1):
                    job = STATE.pending_jobs[idx]
                    box = layout.box()
                    found_n = len(job.get("found_files", []))
                    st = job.get("status_text") or (f"{found_n} found" if found_n > 0 else "Pending")
                    row = box.row(align=True)
                    row.label(text=job.get("filename_prefix", "refine"))
                    row.label(text=st)
                    row = box.row(align=True)
                    row.operator("dumb_ir.locate_outputs", text="Locate", icon="VIEWZOOM")
                    op = row.operator("dumb_ir.pick_job_output", text="Pick File...", icon="FILE_FOLDER")
                    op.job_id = job.get("id", "")
                    rm = row.operator("dumb_ir.job_action", text="", icon="X")
                    rm.action = "REMOVE"
                    rm.index = idx

    class DUMB_IR_OT_fit_view(bpy.types.Operator):
        bl_idname = "dumb_ir.fit_view"
        bl_label = "Fit Canvas to View"

        def execute(self, context):
            STATE.need_fit = True
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_MT_menu_image(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_image"
        bl_label = "Image"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.open_base_image", text="Open Image...", icon="FILE_FOLDER")
            layout.operator_menu_enum("dumb_ir.pick_blender_image", "image_name", text="Blender Image", icon="IMAGE_DATA")
            layout.operator("dumb_ir.use_render_result", text="Use Render Result", icon="RENDER_RESULT")
            layout.operator("dumb_ir.reload_source", text="Reload Base Image", icon="FILE_REFRESH")
            layout.separator()
            layout.operator("dumb_ir.save_composite", text="Save Composite...", icon="EXPORT")

    class DUMB_IR_MT_menu_layer(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_layer"
        bl_label = "Layer"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.add_image_layer", text="Add Image Layer...", icon="ADD")
            layout.operator("dumb_ir.layer_action", text="Duplicate Layer", icon="DUPLICATE").action = "DUP"
            layout.operator("dumb_ir.layer_action", text="Delete Layer", icon="REMOVE").action = "DEL"
            layout.separator()
            layout.operator("dumb_ir.layer_action", text="Move Up", icon="TRIA_UP").action = "UP"
            layout.operator("dumb_ir.layer_action", text="Move Down", icon="TRIA_DOWN").action = "DOWN"
            layout.operator("dumb_ir.layer_action", text="Reset Bounds", icon="LOOP_BACK").action = "RESET_BOUNDS"
            layout.separator()
            layout.operator("dumb_ir.mask_action", text="Invert Mask", icon="IMAGE_ALPHA").action = "INVERT"
            layout.operator("dumb_ir.mask_action", text="Reset Mask", icon="X").action = "RESET"

    class DUMB_IR_MT_menu_refine(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_refine"
        bl_label = "Refine"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.submit_refine", text="Refine Selected Area...", icon="SHADERFX")
            layout.operator("dumb_ir.locate_outputs", text="Locate Outputs", icon="VIEWZOOM")
            layout.separator()
            layout.operator("dumb_ir.sync_comp", text="Sync Compositor Graph", icon="NODETREE")

    class DUMB_IR_MT_menu_view(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_view"
        bl_label = "View"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.fit_view", text="Fit View (F)", icon="ZOOM_ALL")
            layout.operator("dumb_ir.toggle_before_after", text="Before / After (\\)", icon="IMAGE_ALPHA")

    # -----------------------------------------------------------------------
    # Tree, Handlers, Keymaps & Registration
    # -----------------------------------------------------------------------

    class DUMB_ImageRefinerTree(bpy.types.NodeTree):
        bl_idname = TREE_ID
        bl_label = "Image Refiner"
        bl_icon = "IMAGE_RGB_ALPHA"

    _CLASSES = (
        DUMB_ImageRefinerTree,
        DUMB_IR_LayerUIItem,
        DUMB_IR_SceneProps,
        DUMB_IR_UL_layers,
        DUMB_IR_OT_hover,
        DUMB_IR_OT_wheel,
        DUMB_IR_OT_click,
        DUMB_IR_OT_key,
        DUMB_IR_OT_set_tool,
        DUMB_IR_OT_fit_view,
        DUMB_IR_OT_toggle_before_after,
        DUMB_IR_OT_layer_action,
        DUMB_IR_OT_mask_action,
        DUMB_IR_OT_job_action,
        DUMB_IR_OT_open_base_image,
        DUMB_IR_OT_pick_blender_image,
        DUMB_IR_OT_use_render_result,
        DUMB_IR_OT_reload_source,
        DUMB_IR_OT_add_image_layer,
        DUMB_IR_OT_set_blend_mode,
        DUMB_IR_MT_blend_modes,
        DUMB_IR_OT_sync_comp,
        DUMB_IR_OT_save_composite,
        DUMB_IR_OT_locate_outputs,
        DUMB_IR_OT_pick_job_output,
        DUMB_IR_OT_refresh_pools,
        DUMB_IR_OT_test_comfy_server,
        DUMB_IR_OT_submit_refine,
        DUMB_IR_PT_layers,
        DUMB_IR_PT_mask,
        DUMB_IR_PT_comfy,
        DUMB_IR_MT_menu_image,
        DUMB_IR_MT_menu_layer,
        DUMB_IR_MT_menu_refine,
        DUMB_IR_MT_menu_view,
    )

    @persistent
    def _on_load_pre(_dummy):
        STATE.reset_empty()
        _cleanup_all_temp_images()

    @persistent
    def _on_load_post(_dummy):
        _load_state_from_scene(getattr(bpy.context, "scene", None))
        _ensure_auto_check_timer()
        _tag_redraw_all()

    def _register_keymaps():
        wm = bpy.context.window_manager
        kc = wm.keyconfigs.addon
        if not kc:
            return
        km = kc.keymaps.new(name="Node Editor", space_type="NODE_EDITOR")
        km_view2d = kc.keymaps.new(name="View2D", space_type="EMPTY")

        def _add(idname, key, value, ctrl=False, shift=False, head=False, keymap=None, **props):
            target_km = keymap or km
            kmi = target_km.keymap_items.new(idname, key, value, ctrl=ctrl, shift=shift, head=head)
            for k, v in props.items():
                setattr(kmi.properties, k, v)
            _KEYMAP_ITEMS.append((target_km, kmi))

        _add("dumb_ir.hover", "MOUSEMOVE", "ANY")
        _add("dumb_ir.click", "LEFTMOUSE", "PRESS")
        _add("dumb_ir.click", "MIDDLEMOUSE", "PRESS", head=True)
        _add("dumb_ir.click", "MIDDLEMOUSE", "PRESS", head=True, keymap=km_view2d)
        _add("dumb_ir.wheel", "WHEELUPMOUSE", "PRESS", head=True, direction=1)
        _add("dumb_ir.wheel", "WHEELDOWNMOUSE", "PRESS", head=True, direction=-1)
        _add("dumb_ir.wheel", "WHEELUPMOUSE", "PRESS", head=True, keymap=km_view2d, direction=1)
        _add("dumb_ir.wheel", "WHEELDOWNMOUSE", "PRESS", head=True, keymap=km_view2d, direction=-1)

        _add("dumb_ir.key", "V", "PRESS", head=True, action="TOOL_SELECT")
        _add("dumb_ir.key", "B", "PRESS", head=True, action="TOOL_REFINE_BOX")
        _add("dumb_ir.key", "G", "PRESS", head=True, action="TOOL_TRANSFORM")
        _add("dumb_ir.key", "M", "PRESS", head=True, action="TOOL_MASK_PAINT")
        _add("dumb_ir.key", "X", "PRESS", head=True, action="FLIP_BRUSH")
        _add("dumb_ir.key", "LEFT_BRACKET", "PRESS", head=True, action="BRACKET_LEFT")
        _add("dumb_ir.key", "RIGHT_BRACKET", "PRESS", head=True, action="BRACKET_RIGHT")
        _add("dumb_ir.key", "F", "PRESS", head=True, action="FIT")
        _add("dumb_ir.key", "HOME", "PRESS", head=True, action="FIT")
        _add("dumb_ir.key", "BACK_SLASH", "PRESS", head=True, action="BEFORE_AFTER")
        _add("dumb_ir.key", "ESC", "PRESS", head=True, action="CLEAR_BOX")
        _add("dumb_ir.key", "T", "PRESS", head=True, action="NOOP")

    def register():
        global _DRAW_HANDLE
        prev_unreg = bpy.app.driver_namespace.get("_dumb_ir_unregister")
        if callable(prev_unreg):
            try:
                prev_unreg()
            except Exception:
                pass

        for cls in _CLASSES:
            bpy.utils.register_class(cls)

        if hasattr(bpy.types, "Scene"):
            bpy.types.Scene.dumb_ir_state_json = StringProperty(
                name="Image Refiner State",
                default="",
                options={"HIDDEN"},
            )
            bpy.types.Scene.dumb_ir = PointerProperty(type=DUMB_IR_SceneProps)

        global _ORIG_NODE_HT_DRAW
        if hasattr(bpy.types, "NODE_HT_header"):
            cur_draw = getattr(bpy.types.NODE_HT_header, "draw", None)
            if cur_draw is not None and cur_draw is not _wrapped_node_header_draw:
                _ORIG_NODE_HT_DRAW = cur_draw
                bpy.types.NODE_HT_header.draw = _wrapped_node_header_draw
        _DRAW_HANDLE = bpy.types.SpaceNodeEditor.draw_handler_add(
            _draw_callback, (), "WINDOW", "POST_PIXEL"
        )
        _register_keymaps()

        if hasattr(bpy.app.handlers, "load_pre") and _on_load_pre not in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.append(_on_load_pre)
        if hasattr(bpy.app.handlers, "load_post") and _on_load_post not in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.append(_on_load_post)

        _load_state_from_scene(getattr(bpy.context, "scene", None))
        _ensure_auto_check_timer()
        bpy.app.driver_namespace["_dumb_ir_unregister"] = unregister

    def unregister():
        global _DRAW_HANDLE, _AUTO_CHECK_RUNNING, _DIRECT_WORKER_RUNNING
        _AUTO_CHECK_RUNNING = False
        _DIRECT_WORKER_RUNNING = False
        STATE.tex_cache.clear()
        STATE.mask_arrays.clear()
        STATE.mask_textures.clear()
        _cleanup_all_temp_images()

        dumb_ui.unregister_hide_regions(TREE_ID)

        for t_fn in (_auto_check_tick, _direct_worker_tick):
            try:
                if bpy.app.timers.is_registered(t_fn):
                    bpy.app.timers.unregister(t_fn)
            except Exception:
                pass

        for km, kmi in _KEYMAP_ITEMS:
            try:
                km.keymap_items.remove(kmi)
            except Exception:
                pass
        _KEYMAP_ITEMS.clear()

        if _DRAW_HANDLE is not None:
            try:
                bpy.types.SpaceNodeEditor.draw_handler_remove(_DRAW_HANDLE, "WINDOW")
            except Exception:
                pass
            _DRAW_HANDLE = None

        global _ORIG_NODE_HT_DRAW
        if hasattr(bpy.types, "NODE_HT_header") and _ORIG_NODE_HT_DRAW is not None:
            try:
                if bpy.types.NODE_HT_header.draw is _wrapped_node_header_draw:
                    bpy.types.NODE_HT_header.draw = _ORIG_NODE_HT_DRAW
            except Exception:
                pass
            _ORIG_NODE_HT_DRAW = None

        if hasattr(bpy.app.handlers, "load_pre") and _on_load_pre in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.remove(_on_load_pre)
        if hasattr(bpy.app.handlers, "load_post") and _on_load_post in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.remove(_on_load_post)

        if hasattr(bpy.types, "Scene"):
            for prop_name in ("dumb_ir_state_json", "dumb_ir"):
                if hasattr(bpy.types.Scene, prop_name):
                    try:
                        delattr(bpy.types.Scene, prop_name)
                    except Exception:
                        pass

        for cls in reversed(_CLASSES):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass

        bpy.app.driver_namespace.pop("_dumb_ir_unregister", None)

    register()
