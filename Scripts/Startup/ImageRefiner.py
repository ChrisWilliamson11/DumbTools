# Tooltip: Custom Image Refiner editor with layered Blender compositor graph & ComfyUI area refinement

from collections import OrderedDict
import base64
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
import socket
import ssl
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
import webbrowser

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
        FloatVectorProperty,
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
import dumb_paint  # noqa: E402
import dumb_paint_gpu  # noqa: E402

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
TOOL_PAINT = "PAINT"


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

    node_by_id = {str(node.get("id")): node for node in nodes_list}
    skipped_ids = set()
    bypassed_ids = set()
    for node in nodes_list:
        nid = str(node.get("id"))
        ntype = node.get("type", "")
        mode = node.get("mode", 0)
        if ntype in NON_EXECUTABLE_NODE_TYPES or mode == 2:
            skipped_ids.add(nid)
        elif mode == 4:
            bypassed_ids.add(nid)

    def _resolve_link(origin_id, origin_slot, depth=0):
        if depth > 64 or origin_id in skipped_ids:
            return None
        if origin_id not in bypassed_ids:
            return [origin_id, origin_slot]
        bnode = node_by_id.get(origin_id)
        if not bnode:
            return None
        outs = bnode.get("outputs") or []
        out_type = outs[origin_slot].get("type") if 0 <= origin_slot < len(outs) else None
        inps = bnode.get("inputs") or []
        cand_link = None
        for inp in inps:
            lid = inp.get("link")
            if lid is None or lid not in link_map:
                continue
            if cand_link is None:
                cand_link = lid
            if out_type is None or inp.get("type") in (out_type, "*"):
                cand_link = lid
                break
        if cand_link is None:
            return None
        next_id, next_slot = link_map[cand_link]
        return _resolve_link(next_id, next_slot, depth + 1)

    api_prompt = {}
    for node in nodes_list:
        nid = str(node.get("id"))
        if nid in skipped_ids or nid in bypassed_ids:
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
                resolved = _resolve_link(origin_id, origin_slot)
                if resolved is not None:
                    inputs[inp_name] = resolved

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

    outputs_map = preset.get("outputs_map")
    if isinstance(outputs_map, dict) and outputs_map and filename_prefix:
        for role, spec in outputs_map.items():
            if not isinstance(spec, dict):
                continue
            nid = str(spec.get("node_id", ""))
            inp = spec.get("input_name", "filename_prefix")
            if nid not in api_prompt:
                raise ValueError(f"Output node ID '{nid}' ({role}) not found in workflow.")
            api_prompt[nid]["inputs"][inp] = f"{filename_prefix}_{role}"
    else:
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
        code, data = comfy_http_json(f"{url}/api/system_stats", timeout=timeout)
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

    url = f"{server_url.rstrip('/')}/api/upload/image"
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
    url = f"{server_url.rstrip('/')}/api/view?{params}"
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
    preserve_per_node = bool(target_out_ids and len(target_out_ids) > 1)
    for nid, node in patched.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type", "")
        inputs = node.get("inputs", {})
        if not isinstance(inputs, dict):
            continue
        is_target = (
            (target_out_ids is not None and nid in target_out_ids)
            or (target_out_ids is None and class_type in ("SaveImage", "SaveImageAdvanced", "SaveVideo", "VHS_VideoCombine"))
        )
        if is_target and "filename_prefix" in inputs and not isinstance(inputs["filename_prefix"], list):
            if preserve_per_node and inputs.get("filename_prefix"):
                base_prefix = str(inputs["filename_prefix"])
            else:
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


def comfy_get_system_stats(server_url, timeout=5):
    """Query ComfyUI GET /system_stats and return (ok, info_dict_or_error)."""
    url = (server_url or "").strip().rstrip("/")
    if not url:
        return False, {"error": "Server URL is empty."}
    try:
        code, data = comfy_http_json(f"{url}/api/system_stats", timeout=timeout)
        if code != 200 or not isinstance(data, dict):
            return False, {"error": f"HTTP {code}"}
        sys_info = data.get("system") or {}
        devs = data.get("devices") or []
        gpu_info = devs[0] if devs else {}
        v_free = float(gpu_info.get("vram_free", 0)) / (1024.0 ** 3)
        v_tot = float(gpu_info.get("vram_total", 0)) / (1024.0 ** 3)
        return True, {
            "version": sys_info.get("comfyui_version", ""),
            "gpu_name": gpu_info.get("name", ""),
            "vram_free_gb": v_free,
            "vram_total_gb": v_tot,
        }
    except Exception as exc:
        return False, {"error": str(exc)}


def comfy_interrupt(server_url, timeout=10):
    """Interrupt the currently running ComfyUI generation."""
    url = (server_url or "").strip().rstrip("/")
    try:
        code, _ = comfy_http_json(f"{url}/api/interrupt", method="POST", payload={}, timeout=timeout)
        return (code == 200), (f"Interrupt sent" if code == 200 else f"HTTP {code}")
    except Exception as exc:
        return False, str(exc)


def _summarize_comfy_queue_item(entry):
    """Extract (number, prompt_id, label) from a ComfyUI /queue entry."""
    if not isinstance(entry, (list, tuple)) or len(entry) < 3:
        return None
    num = entry[0]
    pid = str(entry[1] or "")
    prompt_dict = entry[2] if isinstance(entry[2], dict) else {}
    label = ""
    for node in prompt_dict.values():
        if not isinstance(node, dict):
            continue
        if node.get("class_type") == "SaveImage":
            fp = (node.get("inputs") or {}).get("filename_prefix")
            if isinstance(fp, str) and fp.strip():
                label = fp.strip()
                break
    if not label:
        label = f"{len(prompt_dict)} nodes ({pid[:6]})"
    return {"number": num, "prompt_id": pid, "label": label}


def comfy_get_queue(server_url, timeout=4):
    """Query GET /queue on ComfyUI -> (ok, running_list, pending_list, err_msg)."""
    url = (server_url or "").strip().rstrip("/")
    try:
        code, data = comfy_http_json(f"{url}/api/queue", timeout=timeout)
        if code != 200 or not isinstance(data, dict):
            return False, [], [], f"HTTP {code}"
        running = [x for x in (_summarize_comfy_queue_item(e) for e in data.get("queue_running", [])) if x]
        pending = [x for x in (_summarize_comfy_queue_item(e) for e in data.get("queue_pending", [])) if x]
        return True, running, pending, ""
    except Exception as exc:
        return False, [], [], str(exc)


def comfy_delete_queue_items(server_url, prompt_ids, timeout=5):
    """Delete specific pending prompt IDs from the ComfyUI server queue."""
    url = (server_url or "").strip().rstrip("/")
    ids = [str(pid) for pid in (prompt_ids or ()) if pid]
    if not ids:
        return False, "No prompt IDs"
    try:
        code, _ = comfy_http_json(f"{url}/api/queue", method="POST", payload={"delete": ids}, timeout=timeout)
        return (code == 200), ("Deleted from server queue" if code == 200 else f"HTTP {code}")
    except Exception as exc:
        return False, str(exc)


def comfy_clear_queue(server_url, timeout=5):
    """Clear all pending items from the ComfyUI server queue."""
    url = (server_url or "").strip().rstrip("/")
    try:
        code, _ = comfy_http_json(f"{url}/api/queue", method="POST", payload={"clear": True}, timeout=timeout)
        return (code == 200), ("Cleared server queue" if code == 200 else f"HTTP {code}")
    except Exception as exc:
        return False, str(exc)


def comfy_free_vram(server_url, timeout=15):
    """Ask ComfyUI to unload models and free GPU VRAM."""
    url = (server_url or "").strip().rstrip("/")
    try:
        code, _ = comfy_http_json(
            f"{url}/api/free",
            method="POST",
            payload={"unload_models": True, "free_memory": True},
            timeout=timeout,
        )
        return (code == 200), ("VRAM freed" if code == 200 else f"HTTP {code}")
    except Exception as exc:
        return False, str(exc)


def comfy_push_workflow(server_url, wf_data, workflow_filename, timeout=15):
    """Push a workflow JSON into ComfyUI's userdata/workflows/ sidebar."""
    url = (server_url or "").strip().rstrip("/")
    fname = os.path.basename(workflow_filename or "image_refiner_workflow.json")
    if not fname.lower().endswith(".json"):
        fname += ".json"
    encoded_path = urllib.parse.quote(f"workflows/{fname}", safe="")
    target_url = f"{url}/api/userdata/{encoded_path}?overwrite=true"
    data = json.dumps(wf_data, indent=2).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return (200 <= resp.status < 300), f"Pushed '{fname}' to ComfyUI Workflows"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:120]}"
    except Exception as exc:
        return False, str(exc)


def comfy_extract_workflow_models(wf_data):
    """Extract unique {name, url, directory} model specs from UI workflow nodes[*].properties.models."""
    models = []
    seen = set()
    if not isinstance(wf_data, dict):
        return models
    for node in wf_data.get("nodes", []):
        if not isinstance(node, dict):
            continue
        for m in (node.get("properties") or {}).get("models") or []:
            if not isinstance(m, dict):
                continue
            name = (m.get("name") or "").strip()
            url = (m.get("url") or "").strip()
            directory = (m.get("directory") or "").strip()
            if not name:
                continue
            key = (directory, name)
            if key in seen:
                continue
            seen.add(key)
            models.append({"name": name, "url": url, "directory": directory})
    return models


def _normalize_model_names(names_list):
    out = set()
    for n in names_list or []:
        if isinstance(n, str) and n.strip():
            norm = n.replace("\\", "/").strip().lower()
            out.add(norm)
            out.add(os.path.basename(norm))
    return out


def comfy_check_workflow(server_url, wf_data, timeout=20, http_fn=None):
    """Check a workflow against ComfyUI /object_info and /models/<dir> for missing nodes & models."""
    fetcher = http_fn or comfy_http_json
    url = (server_url or "").strip().rstrip("/")
    if not url:
        return {"ok": False, "error": "Server URL is empty.", "missing_nodes": [], "missing_models": []}

    code, obj_info = fetcher(f"{url}/api/object_info", timeout=timeout)
    if code != 200 or not isinstance(obj_info, dict):
        return {"ok": False, "error": f"/api/object_info returned HTTP {code}", "missing_nodes": [], "missing_models": []}

    api_prompt = convert_ui_workflow_to_api(wf_data)
    missing_nodes = []
    seen_nodes = set()
    for _nid, node in api_prompt.items():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type", "")
        if ctype and ctype not in obj_info and ctype not in seen_nodes:
            seen_nodes.add(ctype)
            missing_nodes.append(ctype)

    # Gather available models from /models/<dir> and loader dropdowns in /object_info
    dir_cache = {}
    loader_choices = set()
    for loader_type, field_name in (
        ("UNETLoader", "unet_name"),
        ("CheckpointLoaderSimple", "ckpt_name"),
        ("CLIPLoader", "clip_name"),
        ("VAELoader", "vae_name"),
        ("LoraLoader", "lora_name"),
        ("LoraLoaderModelOnly", "lora_name"),
    ):
        spec = ((obj_info.get(loader_type) or {}).get("input") or {}).get("required") or {}
        choices = spec.get(field_name)
        if isinstance(choices, list) and choices and isinstance(choices[0], list):
            loader_choices.update(_normalize_model_names(choices[0]))

    missing_models = []
    for m in comfy_extract_workflow_models(wf_data):
        m_dir = m["directory"]
        m_name = m["name"]
        m_norm = os.path.basename(m_name.replace("\\", "/").lower())
        if m_dir and m_dir not in dir_cache:
            m_code, m_list = fetcher(f"{url}/api/models/{urllib.parse.quote(m_dir)}", timeout=timeout)
            dir_cache[m_dir] = _normalize_model_names(m_list) if m_code == 200 and isinstance(m_list, list) else set()
        avail = dir_cache.get(m_dir, set()) | loader_choices
        if m_norm not in avail:
            missing_models.append(m)

    return {
        "ok": True,
        "missing_nodes": sorted(missing_nodes),
        "missing_models": missing_models,
    }


def comfy_install_nodes_via_manager(server_url, missing_node_types, timeout=30):
    """Attempt to install missing custom node packs via ComfyUI-Manager HTTP endpoints."""
    url = (server_url or "").strip().rstrip("/")
    if not missing_node_types:
        return 0, [], "No missing nodes."

    mappings = None
    for mode in ("local", "cache"):
        code, data = comfy_http_json(f"{url}/customnode/getmappings?mode={mode}", timeout=timeout)
        if code == 200 and isinstance(data, dict):
            mappings = data
            break
    if mappings is None:
        return 0, list(missing_node_types), "ComfyUI-Manager endpoints not available on this server."

    # mappings: {repo_url: [[node_names...], metadata]}
    node_to_repo = {}
    for repo_url, info in mappings.items():
        if isinstance(info, list) and info and isinstance(info[0], list):
            for ntype in info[0]:
                node_to_repo[str(ntype)] = repo_url

    repos_to_install = {}
    unresolved = []
    for ntype in missing_node_types:
        repo = node_to_repo.get(ntype)
        if repo:
            repos_to_install.setdefault(repo, []).append(ntype)
        else:
            unresolved.append(ntype)

    installed = 0
    for repo_url in repos_to_install:
        code, _ = comfy_http_json(
            f"{url}/customnode/install",
            method="POST",
            payload={"id": repo_url, "reference": repo_url, "mode": "remote"},
            timeout=120,
        )
        if code == 200:
            installed += 1
        else:
            unresolved.extend(repos_to_install[repo_url])

    msg = f"Installed {installed} pack(s) via ComfyUI-Manager."
    if installed > 0:
        msg += " Restart ComfyUI to load new nodes."
    return installed, unresolved, msg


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
        refine_stage="",
        home_bbox_uv=None,
        is_pbr_material=False,
        pbr_maps=None,
        pbr_material_name="",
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
            "refine_stage": str(refine_stage or ""),
            "home_bbox_uv": list(home_bbox_uv) if home_bbox_uv else None,
            "is_pbr_material": bool(is_pbr_material),
            "pbr_maps": dict(pbr_maps) if pbr_maps else {},
            "pbr_material_name": str(pbr_material_name or ""),
        }

    def _is_refine_frame(lyr):
        return lyr is not None and lyr.get("kind") == "REFINE" and lyr.get("refine_stage") == "FRAME"

    def _is_layer_transform_locked(lyr):
        if lyr is None or lyr.get("kind") == "BASE":
            return True
        if lyr.get("refine_stage") in ("GENERATING", "REVIEW"):
            return True
        if bool(lyr.get("pending_confirm", False)):
            return True
        return False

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
            self.show_overlays = True
            self.show_masks = False
            self.queue_paused = False
            self.auto_check_outputs = True
            self.auto_sync_comp = True
            self.brush_radius = 45.0
            self.brush_hardness = 0.25
            self.brush_strength = 0.85
            self.brush_erase = True
            self.paint_brush = "WATERCOLOR"
            self.paint_color = (0.12, 0.28, 0.62)
            self.paint_radius = 28.0
            self.paint_hardness = 0.35
            self.paint_strength = 0.75
            self.paint_wetness = 0.70
            self.paint_grain = 0.65
            self.paint_smoothing = 0.35
            self.paper_type = "COLD_PRESS"
            self.use_gpu_paint = True
            self.radial_brush = None
            self.mask_arrays = {}    # layer_id -> 2D float32 numpy array (H, W)
            self.mask_textures = {}  # layer_id -> GPUTexture
            self.mask_overlay_textures = {}  # layer_id -> GPUTexture (rubylith)
            self.paint_arrays = {}   # layer_id -> dumb_paint.SparseTileBuffer
            self.paint_textures = {} # layer_id -> dict[(tx, ty), (GPUTexture, x0, y0, x1, y1)]
            self.wet_canvases = {}   # layer_id -> dumb_paint.WetCanvas
            self.wet_gpu_canvases = {}  # layer_id -> dumb_paint_gpu.WetCanvasGPU
            self.paint_undo = []
            self.paint_redo = []
            self.pan_x = 0.0
            self.pan_y = 0.0
            self.zoom = 1.0
            self.need_fit = True
            self.hover_kind = ""
            self.hover_data = {}
            self.pressed_kind = ""
            self.server_status_text = ""
            self.server_gpu_text = ""
            self.server_queue_running = []
            self.server_queue_pending = []
            self.server_queue_error = ""
            self.checked_preset_id = ""
            self.missing_nodes = []
            self.missing_models = []
            self.cursor_canvas_px = None
            self.cursor_screen = None
            self.status_msg = ""
            self.tex_cache = TextureCache(temp_prefix=TEMP_IMG_PREFIX, max_items=16)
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
            self.mask_overlay_textures.clear()
            self.paint_arrays.clear()
            self.paint_textures.clear()
            self.wet_canvases.clear()
            for wc_gpu in self.wet_gpu_canvases.values():
                try:
                    wc_gpu.free()
                except Exception:
                    pass
            self.wet_gpu_canvases.clear()
            self.paint_undo.clear()
            self.paint_redo.clear()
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
            if lyr.get("kind") == "PAINT":
                lid = lyr.get("id", "")
                if self.use_gpu_paint and dumb_paint_gpu.is_gpu_available():
                    wc_gpu = self.wet_gpu_canvases.get(lid)
                    if wc_gpu is not None and not force_reload:
                        tex = wc_gpu.get_preview_texture()
                        if tex is not None:
                            return tex, wc_gpu.w, wc_gpu.h
                if lid in self.paint_textures and not force_reload:
                    sbuf = self.paint_arrays.get(lid)
                    if sbuf is not None:
                        return self.paint_textures[lid], int(sbuf.w), int(sbuf.h)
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

    def _prune_unused_textures():
        keep = []
        for lyr in STATE.layers:
            if lyr.get("filepath"):
                keep.append(lyr["filepath"])
            for vp in lyr.get("variants", ()):
                if vp:
                    keep.append(vp)
        STATE.tex_cache.prune_unused(keep)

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
        STATE.mask_overlay_textures.pop(lid, None)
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

    def _get_layer_mask_overlay_texture(lyr):
        lid = lyr.get("id", "")
        if lid in STATE.mask_overlay_textures:
            return STATE.mask_overlay_textures[lid]
        has_mask = (lid in STATE.mask_arrays) or (
            bool(lyr.get("mask_image_name")) and bpy.data.images.get(lyr["mask_image_name"]) is not None
        )
        if not has_mask:
            return None
        m2d = _ensure_layer_mask_array(lyr)
        mh, mw = m2d.shape[:2]
        rgba = np.empty((mh, mw, 4), dtype=np.float32)
        rgba[..., 0] = 1.0
        rgba[..., 1] = 0.14
        rgba[..., 2] = 0.14
        rgba[..., 3] = (1.0 - np.clip(m2d, 0.0, 1.0)) * 0.55
        tex = dumb_ui.create_rgba8_texture(rgba)
        STATE.mask_overlay_textures[lid] = tex
        return tex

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

    def _ensure_layer_paint_array(lyr):
        """Return SparseTileBuffer for a PAINT layer, loading or allocating if needed."""
        lid = lyr.get("id", "")
        if lid in STATE.paint_arrays:
            return STATE.paint_arrays[lid]
        bname = lyr.get("blender_image_name", "")
        if bname and bname in bpy.data.images:
            try:
                arr = _load_blender_image_rgba_numpy(bname)
                sbuf = dumb_paint.SparseTileBuffer.from_full_rgba(arr.astype(np.float32, copy=False))
                STATE.paint_arrays[lid] = sbuf
                return sbuf
            except Exception:
                pass
        u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
        pw = max(64, int(round(abs(u1 - u0) * max(1, STATE.canvas_w))))
        ph = max(64, int(round(abs(v1 - v0) * max(1, STATE.canvas_h))))
        sbuf = dumb_paint.SparseTileBuffer(pw, ph)
        STATE.paint_arrays[lid] = sbuf
        return sbuf

    def _ensure_wet_canvas(lyr):
        lid = lyr.get("id", "")
        sbuf = _ensure_layer_paint_array(lyr)
        wc = STATE.wet_canvases.get(lid)
        if wc is None or wc.w != sbuf.w or wc.h != sbuf.h:
            wc = dumb_paint.WetCanvas(sbuf.w, sbuf.h)
            STATE.wet_canvases[lid] = wc
        return wc

    def _ensure_wet_gpu_canvas(lyr):
        if not (STATE.use_gpu_paint and dumb_paint_gpu.is_gpu_available()):
            return None
        lid = lyr.get("id", "")
        sbuf = _ensure_layer_paint_array(lyr)
        wc_gpu = STATE.wet_gpu_canvases.get(lid)
        if wc_gpu is None or wc_gpu.w != sbuf.w or wc_gpu.h != sbuf.h:
            if wc_gpu is not None:
                try:
                    wc_gpu.free()
                except Exception:
                    pass
            wc_gpu = dumb_paint_gpu.WetCanvasGPU(sbuf.w, sbuf.h)
            if not dumb_paint_gpu.is_gpu_available():
                return None
            if sbuf.tiles:
                wc_gpu.upload_rgba(sbuf.to_full_rgba())
            STATE.wet_gpu_canvases[lid] = wc_gpu
        return wc_gpu

    def _refresh_paint_texture(lyr, dirty_tiles=None):
        """Upload only touched 128x128 sparse tiles (no-op when GPU offscreen is active)."""
        lid = lyr.get("id", "")
        if STATE.use_gpu_paint and dumb_paint_gpu.is_gpu_available() and lid in STATE.wet_gpu_canvases:
            return STATE.wet_gpu_canvases[lid].get_preview_texture()
        sbuf = STATE.paint_arrays.get(lid)
        if sbuf is None:
            return None
        wc = STATE.wet_canvases.get(lid)
        tex_map = STATE.paint_textures.get(lid)
        if not isinstance(tex_map, dict):
            tex_map = {}
            STATE.paint_textures[lid] = tex_map

        if dirty_tiles is None:
            tiles_to_up = set(sbuf.tiles.keys())
            if wc is not None and wc.is_wet():
                tiles_to_up |= set(wc.water_tiles.keys()) | set(wc.pigment_tiles.keys())
        else:
            tiles_to_up = set(dirty_tiles)

        ts = dumb_paint.TILE_SIZE
        for tx, ty in tiles_to_up:
            x0 = tx * ts
            y0 = ty * ts
            x1 = min(sbuf.w, x0 + ts)
            y1 = min(sbuf.h, y0 + ts)
            if x1 <= x0 or y1 <= y0:
                continue
            dry_tile = sbuf.get_tile(tx, ty, create=False)
            if wc is not None and wc.is_wet():
                tile_arr = wc.composite_tile(tx, ty, dry_tile)
            elif dry_tile is not None:
                tile_arr = dry_tile[:y1 - y0, :x1 - x0]
            else:
                tex_map.pop((tx, ty), None)
                continue
            if tile_arr is None or float(np.max(tile_arr[..., 3])) <= 1e-4:
                tex_map.pop((tx, ty), None)
                continue
            tex = dumb_ui.create_rgba8_texture(tile_arr[:y1 - y0, :x1 - x0])
            tex_map[(tx, ty)] = (tex, x0, y0, x1, y1)
        return tex_map

    def _sync_paint_to_bpy_image(lyr):
        """Persist paint layer (from GPU offscreen or SparseTileBuffer) to a packed bpy.data.images datablock."""
        lid = lyr.get("id", "")
        wc_gpu = STATE.wet_gpu_canvases.get(lid)
        if STATE.use_gpu_paint and dumb_paint_gpu.is_gpu_available() and wc_gpu is not None:
            full_arr = wc_gpu.readback_rgba()
            if full_arr is not None:
                STATE.paint_arrays[lid] = dumb_paint.SparseTileBuffer.from_full_rgba(full_arr)
        sbuf = STATE.paint_arrays.get(lid)
        if sbuf is None:
            return
        pw, ph = int(sbuf.w), int(sbuf.h)
        full_arr = sbuf.to_full_rgba()
        bname = lyr.get("blender_image_name") or f"IR_Paint_{lid}"
        lyr["source_mode"] = "BLENDER_IMAGE"
        lyr["blender_image_name"] = bname
        bimg = bpy.data.images.get(bname)
        if bimg is None or int(bimg.size[0]) != pw or int(bimg.size[1]) != ph:
            if bimg is not None:
                try:
                    bpy.data.images.remove(bimg)
                except Exception:
                    pass
            bimg = bpy.data.images.new(bname, width=pw, height=ph, alpha=True)
        bimg.pixels.foreach_set(np.clip(full_arr, 0.0, 1.0).astype(np.float32, copy=False).ravel())
        try:
            bimg.pack()
        except Exception:
            pass
        STATE.tex_cache.invalidate_prefix(f"BIMG|{bname}")

    def _create_solid_layer(color_rgb=None, name=None):
        if not STATE.has_canvas():
            return None
        col = tuple(float(c) for c in (color_rgb or STATE.paint_color))[:3]
        w, h = int(STATE.canvas_w), int(STATE.canvas_h)
        lid = uuid.uuid4().hex[:10]
        bname = f"IR_Solid_{lid}"
        bimg = bpy.data.images.new(bname, width=w, height=h, alpha=True)
        arr = np.empty((h, w, 4), dtype=np.float32)
        arr[..., 0] = col[0]
        arr[..., 1] = col[1]
        arr[..., 2] = col[2]
        arr[..., 3] = 1.0
        bimg.pixels.foreach_set(arr.ravel())
        try:
            bimg.pack()
        except Exception:
            pass
        solid_n = sum(1 for l in STATE.layers if l.get("kind") == "SOLID") + 1
        lyr = _make_layer(
            name=name or f"Solid Fill {solid_n}",
            kind="SOLID",
            source_mode="BLENDER_IMAGE",
            blender_image_name=bname,
            bbox_uv=[0.0, 0.0, 1.0, 1.0],
        )
        lyr["id"] = lid
        STATE.layers.append(lyr)
        STATE.active_layer_idx = len(STATE.layers) - 1
        return lyr

    def _create_paint_layer(name=None):
        if not STATE.has_canvas():
            return None
        paint_n = sum(1 for l in STATE.layers if l.get("kind") == "PAINT") + 1
        lyr = _make_layer(
            name=name or f"Sketch {paint_n}",
            kind="PAINT",
            source_mode="BLENDER_IMAGE",
            blender_image_name="",
            bbox_uv=[0.0, 0.0, 1.0, 1.0],
        )
        STATE.layers.append(lyr)
        STATE.active_layer_idx = len(STATE.layers) - 1
        _ensure_layer_paint_array(lyr)
        _refresh_paint_texture(lyr)
        _sync_paint_to_bpy_image(lyr)
        return lyr

    _WET_SIM_RUNNING = False

    def _wet_sim_tick():
        global _WET_SIM_RUNNING
        any_wet = False
        any_changed = False
        finished_layers = []
        paper_h, paper_gx, paper_gy = dumb_paint.get_paper_grain(STATE.paper_type)

        for lyr in STATE.layers:
            if lyr.get("kind") != "PAINT":
                continue
            lid = lyr.get("id", "")
            wc_gpu = STATE.wet_gpu_canvases.get(lid)
            if STATE.use_gpu_paint and dumb_paint_gpu.is_gpu_available() and wc_gpu is not None and wc_gpu.is_wet():
                changed, still_wet, _dirty = wc_gpu.step(
                    STATE.paper_type, grain_strength=STATE.paint_grain, dt=1.0
                )
                if changed:
                    any_changed = True
                if still_wet:
                    any_wet = True
                else:
                    finished_layers.append(lyr)
                continue

            wc = STATE.wet_canvases.get(lid)
            if wc is None or not wc.is_wet():
                continue
            sbuf = STATE.paint_arrays.get(lid)
            if sbuf is None:
                wc.clear()
                continue
            changed, still_wet, dirty = wc.step(
                sbuf, paper_h, paper_gx, paper_gy, grain_strength=STATE.paint_grain, dt=1.0
            )
            if changed:
                any_changed = True
                dtiles = None
                if dirty is not None:
                    ts = dumb_paint.TILE_SIZE
                    dtiles = {
                        (tx, ty)
                        for ty in range(dirty[1] // ts, (dirty[3] - 1) // ts + 1)
                        for tx in range(dirty[0] // ts, (dirty[2] - 1) // ts + 1)
                    }
                _refresh_paint_texture(lyr, dirty_tiles=dtiles)
            if still_wet:
                any_wet = True
            else:
                finished_layers.append(lyr)

        if finished_layers:
            sc = getattr(bpy.context, "scene", None) or (bpy.data.scenes[0] if bpy.data.scenes else None)
            for lyr in finished_layers:
                _sync_paint_to_bpy_image(lyr)
            if sc is not None:
                _save_state_to_scene(sc)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(sc, STATE)

        if any_changed:
            _tag_redraw_all()

        if not any_wet:
            _WET_SIM_RUNNING = False
            return None
        return 0.06

    def _ensure_wet_sim_timer():
        global _WET_SIM_RUNNING
        has_cpu_wet = any(wc.is_wet() for wc in STATE.wet_canvases.values())
        has_gpu_wet = any(wc.is_wet() for wc in STATE.wet_gpu_canvases.values())
        if not _WET_SIM_RUNNING and (has_cpu_wet or has_gpu_wet):
            _WET_SIM_RUNNING = True
            bpy.app.timers.register(_wet_sim_tick, first_interval=0.06)

    _PSD_BLEND_KEYS = {
        "NORMAL": b"norm",
        "MULTIPLY": b"mul ",
        "SCREEN": b"scrn",
        "ADD": b"lddg",
        "OVERLAY": b"over",
        "DARKEN": b"dark",
        "LIGHTEN": b"lite",
        "SOFT_LIGHT": b"sLit",
        "COLOR": b"colr",
    }

    def _linear_to_srgb_u8(arr_rgb):
        a = np.clip(arr_rgb, 0.0, 1.0)
        srgb = np.where(a <= 0.0031308, a * 12.92, 1.055 * np.power(np.maximum(a, 0.0031308), 1.0 / 2.4) - 0.055)
        return np.clip(np.rint(srgb * 255.0), 0, 255).astype(np.uint8)

    def _get_layer_rgba_patch(state, scene, lyr):
        """Return (H_src, W_src, 4) float32 bottom-up RGBA array for a layer, or None."""
        if lyr.get("refine_stage") in ("FRAME", "GENERATING"):
            return None
        mode, fpath, bname = state.get_layer_source(lyr)
        if mode == "FILE" and not fpath:
            return None
        lid = lyr.get("id", "")
        if lyr.get("kind") == "PAINT" and (lid in state.paint_arrays or lid in state.wet_gpu_canvases):
            wc_gpu = state.wet_gpu_canvases.get(lid)
            if state.use_gpu_paint and dumb_paint_gpu.is_gpu_available() and wc_gpu is not None:
                return wc_gpu.readback_rgba()
            wc = state.wet_canvases.get(lid)
            sbuf = state.paint_arrays[lid]
            full_arr = sbuf.to_full_rgba()
            return wc.composite_preview(full_arr) if (wc is not None and wc.is_wet()) else full_arr
        if mode == "FILE":
            return _load_file_rgba_numpy(fpath)
        if mode in ("BLENDER_IMAGE", "RENDER_RESULT"):
            target_name = "Render Result" if mode == "RENDER_RESULT" else bname
            return _load_blender_image_rgba_numpy(target_name, scene=scene)
        return None

    def save_layered_psd(state, scene, out_path):
        """Write an 8-bit RGBA layered Adobe Photoshop (.psd) file with blend modes, opacity, visibility, and masks."""
        import struct
        if not state.has_canvas():
            raise ValueError("No base image loaded.")
        w, h = int(state.canvas_w), int(state.canvas_h)

        layer_entries = []
        for lyr in state.layers:
            try:
                patch = _get_layer_rgba_patch(state, scene, lyr)
            except Exception as exc:
                print(f"ImageRefiner: Skipping layer '{lyr.get('name')}' during PSD export: {exc}")
                continue
            if patch is None:
                continue

            px0, py0, px1, py1 = uv_to_pixel_bbox(lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]), w, h)
            pw, ph = max(1, px1 - px0), max(1, py1 - py0)
            if patch.shape[1] != pw or patch.shape[0] != ph:
                patch = _resize_rgba_bilinear(patch, pw, ph)

            feather_px = float(lyr.get("feather", 0.0))
            if feather_px > 0.5 and lyr.get("kind") != "BASE":
                yy = np.minimum(np.arange(ph, dtype=np.float32) + 0.5, ph - 0.5 - np.arange(ph, dtype=np.float32))
                xx = np.minimum(np.arange(pw, dtype=np.float32) + 0.5, pw - 0.5 - np.arange(pw, dtype=np.float32))
                fmask = np.clip(np.minimum(yy[:, None], xx[None, :]) / feather_px, 0.0, 1.0)
                patch = patch.copy()
                patch[:, :, 3] *= fmask

            # Convert bottom-up linear float32 to top-down 8-bit sRGB + linear Alpha
            rgb_u8 = _linear_to_srgb_u8(patch[::-1, :, :3])
            a_u8 = np.clip(np.rint(patch[::-1, :, 3] * 255.0), 0, 255).astype(np.uint8)

            lid = lyr.get("id", "")
            mask_arr = state.mask_arrays.get(lid)
            if mask_arr is None and lyr.get("mask_image_name"):
                mask_arr = _ensure_layer_mask_array(lyr)
            mask_u8 = None
            if mask_arr is not None and mask_arr.shape[:2] == (h, w):
                mask_u8 = np.clip(np.rint(mask_arr[::-1, :] * 255.0), 0, 255).astype(np.uint8)

            layer_entries.append({
                "name": str(lyr.get("name") or "Layer"),
                "top": h - py1,
                "left": px0,
                "bottom": h - py0,
                "right": px1,
                "rgb": rgb_u8,
                "alpha": a_u8,
                "mask": mask_u8,
                "opacity": int(round(max(0.0, min(1.0, float(lyr.get("opacity", 1.0)))) * 255)),
                "visible": bool(lyr.get("visible", True)),
                "blend_key": _PSD_BLEND_KEYS.get(lyr.get("blend_mode", "NORMAL"), b"norm"),
            })

        # Build Layer Records + Channel Data
        records_buf = bytearray()
        channels_buf = bytearray()
        for ent in layer_entries:
            lh = ent["bottom"] - ent["top"]
            lw = ent["right"] - ent["left"]
            plane_len = 2 + (lw * lh)  # 2-byte compression=0 (raw) + raw bytes

            ch_infos = [
                (0, plane_len),
                (1, plane_len),
                (2, plane_len),
                (-1, plane_len),
            ]
            if ent["mask"] is not None:
                ch_infos.append((-2, 2 + (w * h)))

            records_buf.extend(struct.pack(">4i", ent["top"], ent["left"], ent["bottom"], ent["right"]))
            records_buf.extend(struct.pack(">H", len(ch_infos)))
            for cid, clen in ch_infos:
                records_buf.extend(struct.pack(">hI", cid, clen))

            flags = 0x00 if ent["visible"] else 0x02
            records_buf.extend(b"8BIM")
            records_buf.extend(ent["blend_key"])
            records_buf.extend(struct.pack(">4B", ent["opacity"], 0, flags, 0))

            extra = bytearray()
            if ent["mask"] is not None:
                extra.extend(struct.pack(">I", 20))
                extra.extend(struct.pack(">4i2B2B", 0, 0, h, w, 255, 0, 0, 0))
            else:
                extra.extend(struct.pack(">I", 0))
            extra.extend(struct.pack(">I", 0))  # blending ranges

            name_bytes = ent["name"].encode("latin1", errors="replace")[:255]
            pascal_len = 1 + len(name_bytes)
            pad_len = (4 - (pascal_len % 4)) % 4
            extra.append(len(name_bytes))
            extra.extend(name_bytes)
            extra.extend(b"\x00" * pad_len)

            # Unicode layer name ('luni') tagged block so non-ASCII names survive
            u16 = ent["name"].encode("utf-16-be")
            luni_payload = struct.pack(">I", len(ent["name"])) + u16
            if len(luni_payload) % 2:
                luni_payload += b"\x00"
            extra.extend(b"8BIMluni")
            extra.extend(struct.pack(">I", len(luni_payload)))
            extra.extend(luni_payload)

            records_buf.extend(struct.pack(">I", len(extra)))
            records_buf.extend(extra)

            # Channel data (compression = 0 raw)
            for c_idx in range(3):
                channels_buf.extend(struct.pack(">H", 0))
                channels_buf.extend(np.ascontiguousarray(ent["rgb"][:, :, c_idx]).tobytes())
            channels_buf.extend(struct.pack(">H", 0))
            channels_buf.extend(np.ascontiguousarray(ent["alpha"]).tobytes())
            if ent["mask"] is not None:
                channels_buf.extend(struct.pack(">H", 0))
                channels_buf.extend(np.ascontiguousarray(ent["mask"]).tobytes())

        layer_info = bytearray()
        layer_info.extend(struct.pack(">h", len(layer_entries)))
        layer_info.extend(records_buf)
        layer_info.extend(channels_buf)
        if len(layer_info) % 2:
            layer_info.append(0)

        layer_and_mask = bytearray()
        layer_and_mask.extend(struct.pack(">I", len(layer_info)))
        layer_and_mask.extend(layer_info)
        layer_and_mask.extend(struct.pack(">I", 0))  # global layer mask info
        if len(layer_and_mask) % 2:
            layer_and_mask.append(0)

        # Flattened composite preview (required at end of PSD)
        comp = flatten_canvas_rgba(state, scene)
        comp_rgb = _linear_to_srgb_u8(comp[::-1, :, :3])
        comp_a = np.clip(np.rint(comp[::-1, :, 3] * 255.0), 0, 255).astype(np.uint8)

        with open(out_path, "wb") as f:
            # Header: 8BPS, version 1, 6 reserved bytes, 4 channels, H, W, 8-bit, RGB(3)
            f.write(struct.pack(">4sH6sHIIHH", b"8BPS", 1, b"\x00" * 6, 4, h, w, 8, 3))
            f.write(struct.pack(">I", 0))  # Color Mode Data
            f.write(struct.pack(">I", 0))  # Image Resources
            f.write(struct.pack(">I", len(layer_and_mask)))
            f.write(layer_and_mask)
            f.write(struct.pack(">H", 0))  # Composite compression = 0 (raw)
            for c_idx in range(3):
                f.write(np.ascontiguousarray(comp_rgb[:, :, c_idx]).tobytes())
            f.write(np.ascontiguousarray(comp_a).tobytes())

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
            if lyr.get("refine_stage") in ("FRAME", "GENERATING"):
                continue
            mode, fpath, bname = state.get_layer_source(lyr)
            if mode == "FILE" and not fpath:
                continue
            try:
                lid = lyr.get("id", "")
                if lyr.get("kind") == "PAINT" and (lid in state.paint_arrays or lid in state.wet_gpu_canvases):
                    wc_gpu = state.wet_gpu_canvases.get(lid)
                    if state.use_gpu_paint and dumb_paint_gpu.is_gpu_available() and wc_gpu is not None:
                        patch = wc_gpu.readback_rgba()
                    else:
                        wc = state.wet_canvases.get(lid)
                        sbuf = state.paint_arrays[lid]
                        full_arr = sbuf.to_full_rgba()
                        patch = wc.composite_preview(full_arr) if (wc is not None and wc.is_wet()) else full_arr
                elif mode == "FILE":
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

    _SYNCING_PROMPT_TEMPLATES = False

    def _get_user_config_path():
        return os.path.join(_get_config_dir(), "comfy2deadline_config.json")

    def _get_prompt_templates_path():
        return os.path.join(_get_config_dir(), "image_refiner_prompt_templates.json")

    def _load_prompt_templates():
        path = _get_prompt_templates_path()
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                raw = data.get("templates", []) if isinstance(data, dict) else []
                if isinstance(raw, list):
                    return [t.strip() for t in raw if isinstance(t, str) and t.strip()]
            except Exception:
                pass
        return []

    def _save_prompt_templates(templates):
        try:
            cleaned = [t.strip() for t in templates if isinstance(t, str) and t.strip()]
            with open(_get_prompt_templates_path(), "w", encoding="utf-8") as f:
                json.dump({"templates": cleaned}, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def _sync_prompt_templates_to_scene(scene):
        global _SYNCING_PROMPT_TEMPLATES
        if scene is None or not hasattr(scene, "dumb_ir"):
            return
        _SYNCING_PROMPT_TEMPLATES = True
        try:
            props = scene.dumb_ir
            props.prompt_templates.clear()
            for txt in _load_prompt_templates():
                item = props.prompt_templates.add()
                item.text = txt
            if len(props.prompt_templates) == 0:
                props.active_prompt_template_index = 0
            elif props.active_prompt_template_index >= len(props.prompt_templates):
                props.active_prompt_template_index = len(props.prompt_templates) - 1
            elif props.active_prompt_template_index < 0:
                props.active_prompt_template_index = 0
        finally:
            _SYNCING_PROMPT_TEMPLATES = False

    def _on_ui_prompt_template_text_update(self, context):
        if _SYNCING_PROMPT_TEMPLATES:
            return
        scene = getattr(context, "scene", None)
        if scene is None or not hasattr(scene, "dumb_ir"):
            return
        templates = [it.text for it in scene.dumb_ir.prompt_templates if it.text.strip()]
        _save_prompt_templates(templates)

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
        preset=None,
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
            if preset is not None:
                existing["preset"] = str(preset)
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

    PBR_MAP_ROLES = ("basecolor", "roughness", "ao", "height", "normal")

    def _extract_pbr_map_sets(filepaths):
        """Group downloaded PBR output filepaths into per-variation {role: filepath} dicts."""
        grouped = {}
        role_counts = {}
        for fp in filepaths or []:
            if not fp:
                continue
            bn = os.path.basename(fp).lower()
            matched_role = None
            for role in PBR_MAP_ROLES:
                if f"_{role}_" in bn or f"_{role}." in bn or bn.startswith(f"{role}_"):
                    matched_role = role
                    break
            if not matched_role:
                continue
            m = re.search(rf"(?:^|_){re.escape(matched_role)}_(\d{{4}})(?:_|\.|$)", bn)
            if m:
                set_key = (0, int(m.group(1)))
            else:
                idx = role_counts.get(matched_role, 0)
                role_counts[matched_role] = idx + 1
                set_key = (1, idx)
            bucket = grouped.setdefault(set_key, {})
            if matched_role not in bucket:
                bucket[matched_role] = fp
        return [grouped[k] for k in sorted(grouped.keys())]

    def _extract_pbr_maps(filepaths):
        """Return the first PBR map set dict from filepaths."""
        sets = _extract_pbr_map_sets(filepaths)
        return sets[0] if sets else {}

    def _load_pbr_image(filepath, colorspace="Non-Color"):
        """Load an image into bpy.data.images and apply the requested colorspace safely."""
        if not filepath or not os.path.isfile(filepath):
            return None
        img = bpy.data.images.load(filepath, check_existing=True)
        try:
            img.colorspace_settings.name = colorspace
        except Exception:
            if colorspace != "sRGB":
                try:
                    img.colorspace_settings.name = "Raw"
                except Exception:
                    pass
        return img

    def create_or_update_pbr_material(mat_name, pbr_files):
        """Build or update a Blender Principled BSDF material from a dict of PBR map filepaths."""
        if not pbr_files:
            return None
        clean_name = (mat_name or "Tatami_PBR").strip() or "Tatami_PBR"
        mat = bpy.data.materials.get(clean_name) or bpy.data.materials.new(name=clean_name)
        mat.use_fake_user = True
        mat.use_nodes = True
        nt = mat.node_tree
        nodes = nt.nodes
        links = nt.links
        nodes.clear()

        out_node = nodes.new("ShaderNodeOutputMaterial")
        out_node.location = (600, 0)
        bsdf = nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (260, 0)
        links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

        tex_coord = nodes.new("ShaderNodeTexCoord")
        tex_coord.location = (-820, 0)
        mapping = nodes.new("ShaderNodeMapping")
        mapping.location = (-620, 0)
        links.new(tex_coord.outputs["UV"], mapping.inputs["Vector"])

        def _add_tex(role, label, colorspace, y_pos):
            fp = pbr_files.get(role)
            img = _load_pbr_image(fp, colorspace=colorspace)
            if img is None:
                return None
            tex = nodes.new("ShaderNodeTexImage")
            tex.label = label
            tex.name = f"PBR_{role}"
            tex.image = img
            tex.location = (-360, y_pos)
            links.new(mapping.outputs["Vector"], tex.inputs["Vector"])
            return tex

        tex_base = _add_tex("basecolor", "Base Color", "sRGB", 360)
        tex_ao = _add_tex("ao", "Ambient Occlusion", "Non-Color", 120)
        tex_rough = _add_tex("roughness", "Roughness", "Non-Color", -140)
        tex_normal = _add_tex("normal", "Normal", "Non-Color", -400)
        tex_height = _add_tex("height", "Height", "Non-Color", -660)

        if tex_base and tex_ao:
            try:
                mix_ao = nodes.new("ShaderNodeMix")
                mix_ao.data_type = "RGBA"
                mix_ao.blend_type = "MULTIPLY"
                mix_ao.inputs["Factor"].default_value = 1.0
                mix_ao.location = (-20, 260)
                links.new(tex_base.outputs["Color"], mix_ao.inputs[6])
                links.new(tex_ao.outputs["Color"], mix_ao.inputs[7])
                links.new(mix_ao.outputs[2], bsdf.inputs["Base Color"])
            except Exception:
                links.new(tex_base.outputs["Color"], bsdf.inputs["Base Color"])
        elif tex_base:
            links.new(tex_base.outputs["Color"], bsdf.inputs["Base Color"])

        if tex_rough:
            links.new(tex_rough.outputs["Color"], bsdf.inputs["Roughness"])

        if tex_normal:
            nmap = nodes.new("ShaderNodeNormalMap")
            nmap.location = (-20, -400)
            links.new(tex_normal.outputs["Color"], nmap.inputs["Color"])
            links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])

        if tex_height:
            disp = nodes.new("ShaderNodeDisplacement")
            disp.location = (260, -420)
            disp.inputs["Midlevel"].default_value = 0.5
            disp.inputs["Scale"].default_value = 0.05
            links.new(tex_height.outputs["Color"], disp.inputs["Height"])
            links.new(disp.outputs["Displacement"], out_node.inputs["Displacement"])

        return mat

    def _apply_pbr_outputs_to_layer(lyr, found_files, build_material=False):
        """Update a PBR layer's variation sets, preview basecolor, and optionally build all PBR materials."""
        pbr_sets = _extract_pbr_map_sets(found_files)
        if not pbr_sets:
            return None
        lyr["pbr_sets"] = pbr_sets
        preview_variants = [
            s.get("basecolor") or next((s[r] for r in PBR_MAP_ROLES if r in s), "")
            for s in pbr_sets
        ]
        preview_variants = [p for p in preview_variants if p]
        vi = 0
        if preview_variants:
            lyr["variants"] = preview_variants
            vi = max(0, min(len(preview_variants) - 1, int(lyr.get("active_variant", 0))))
            lyr["active_variant"] = vi
            lyr["filepath"] = preview_variants[vi]
            lyr["pbr_maps"] = pbr_sets[vi]

        if build_material:
            base_name = (lyr.get("filename_prefix") or lyr.get("name") or "Tatami").strip()
            if base_name.lower().endswith("_pbr"):
                base_name = base_name[:-4]
            mats = []
            for idx, mset in enumerate(pbr_sets, 1):
                mat_name = f"{base_name}_PBR" if len(pbr_sets) == 1 else f"{base_name}_PBR_{idx:02d}"
                mat = create_or_update_pbr_material(mat_name, mset)
                if mat is not None:
                    mats.append(mat)
            if mats:
                lyr["pbr_material_names"] = [m.name for m in mats]
                active_mat = mats[min(vi, len(mats) - 1)]
                lyr["pbr_material_name"] = active_mat.name
                return active_mat
        return None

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
                    refine_stage="REVIEW",
                    home_bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                )
                STATE.layers.append(lyr)
                STATE.active_layer_idx = len(STATE.layers) - 1
                job["layer_id"] = lyr["id"]
                changed = True
            else:
                if lyr.get("variants") != found or lyr.get("refine_stage") == "GENERATING":
                    lyr["variants"] = found
                    lyr["filepath"] = found[max(0, min(len(found) - 1, int(lyr.get("active_variant", 0))))]
                    if lyr.get("refine_stage") == "GENERATING":
                        lyr["refine_stage"] = "REVIEW"
                        lyr["pending_confirm"] = True
                        if not lyr.get("home_bbox_uv"):
                            lyr["home_bbox_uv"] = list(lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                    changed = True
            if lyr is not None and (job.get("is_pbr_material") or lyr.get("is_pbr_material")):
                lyr["is_pbr_material"] = True
                _apply_pbr_outputs_to_layer(lyr, found, build_material=len(found) >= 2)

        if changed:
            _save_state_to_scene(scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(scene, STATE)
            _tag_redraw_all()
        return new_files_total

    _DIRECT_EVENTS = queue.Queue()
    _DIRECT_WORKER_RUNNING = False
    _DIRECT_QUEUE_LOCK = threading.Lock()
    _DIRECT_QUEUE = []
    _DIRECT_DISPATCHER_ALIVE = False
    _DIRECT_ACTIVE_JOB_ID = ""
    _DIRECT_CANCEL_IDS = set()

    def _run_direct_queue_dispatcher():
        global _DIRECT_DISPATCHER_ALIVE, _DIRECT_ACTIVE_JOB_ID
        try:
            while True:
                spec = None
                with _DIRECT_QUEUE_LOCK:
                    while _DIRECT_QUEUE:
                        cand = _DIRECT_QUEUE[0]
                        if cand.get("id") in _DIRECT_CANCEL_IDS:
                            _DIRECT_QUEUE.pop(0)
                            _DIRECT_CANCEL_IDS.discard(cand.get("id"))
                            tdir = cand.get("temp_dir", "")
                            if tdir and os.path.isdir(tdir):
                                shutil.rmtree(tdir, ignore_errors=True)
                            _DIRECT_EVENTS.put({"type": "cancelled", "job_id": cand.get("id")})
                            continue
                        if STATE.queue_paused:
                            break
                        spec = _DIRECT_QUEUE.pop(0)
                        _DIRECT_ACTIVE_JOB_ID = spec.get("id", "")
                        break
                    if spec is None and not _DIRECT_QUEUE:
                        _DIRECT_ACTIVE_JOB_ID = ""
                        _DIRECT_DISPATCHER_ALIVE = False
                        return
                if spec is None:
                    time.sleep(0.3)
                    continue
                try:
                    _run_direct_comfy_worker(spec)
                finally:
                    with _DIRECT_QUEUE_LOCK:
                        _DIRECT_ACTIVE_JOB_ID = ""
                        _DIRECT_CANCEL_IDS.discard(spec.get("id"))
        finally:
            with _DIRECT_QUEUE_LOCK:
                _DIRECT_ACTIVE_JOB_ID = ""
                _DIRECT_DISPATCHER_ALIVE = False

    def _enqueue_direct_job(worker_spec):
        global _DIRECT_DISPATCHER_ALIVE
        with _DIRECT_QUEUE_LOCK:
            _DIRECT_QUEUE.append(worker_spec)
            if not _DIRECT_DISPATCHER_ALIVE:
                _DIRECT_DISPATCHER_ALIVE = True
                threading.Thread(target=_run_direct_queue_dispatcher, daemon=True).start()

    def _cancel_jobs_for_layer(layer_id, scene=None, final_status="Confirmed"):
        if not layer_id:
            return
        should_interrupt = False
        for job in STATE.pending_jobs:
            if job.get("layer_id") != layer_id:
                continue
            jid = job.get("id", "")
            if job.get("is_active_direct") and jid:
                with _DIRECT_QUEUE_LOCK:
                    q_idx = next((i for i, s in enumerate(_DIRECT_QUEUE) if s.get("id") == jid), -1)
                    if q_idx >= 0:
                        removed = _DIRECT_QUEUE.pop(q_idx)
                        tdir = removed.get("temp_dir", "")
                        if tdir and os.path.isdir(tdir):
                            shutil.rmtree(tdir, ignore_errors=True)
                    _DIRECT_CANCEL_IDS.add(jid)
                    if _DIRECT_ACTIVE_JOB_ID == jid:
                        should_interrupt = True
                job["is_active_direct"] = False
            job["status_text"] = final_status
        if should_interrupt:
            ir_p = getattr(scene, "dumb_ir", None) if scene is not None else None
            comfy_url = ir_p.comfy_url if ir_p is not None else "http://127.0.0.1:8188"
            threading.Thread(target=comfy_interrupt, args=(comfy_url,), daemon=True).start()

    class _SimpleComfyWS:
        """Minimal pure-Python RFC 6455 WebSocket client for ComfyUI /ws progress events."""

        def __init__(self):
            self.sock = None
            self._buf = b""

        def connect(self, server_url, client_id, timeout=5.0):
            try:
                parsed = urllib.parse.urlparse(server_url)
                use_ssl = parsed.scheme.lower() == "https"
                host = parsed.hostname or "127.0.0.1"
                port = parsed.port or (443 if use_ssl else 80)
                base_path = parsed.path.rstrip("/")
                qs = urllib.parse.urlencode({"clientId": client_id})
                path = f"{base_path}/ws?{qs}"

                raw = socket.create_connection((host, port), timeout=timeout)
                if use_ssl:
                    ctx = ssl.create_default_context()
                    raw = ctx.wrap_socket(raw, server_hostname=host)
                raw.settimeout(timeout)

                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                host_hdr = f"{host}:{port}" if parsed.port else host
                req = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {host_hdr}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                raw.sendall(req)

                hdr_buf = b""
                while b"\r\n\r\n" not in hdr_buf:
                    chunk = raw.recv(4096)
                    if not chunk:
                        raw.close()
                        return False
                    hdr_buf += chunk
                    if len(hdr_buf) > 32768:
                        raw.close()
                        return False

                head, rest = hdr_buf.split(b"\r\n\r\n", 1)
                status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
                if "101" not in status_line:
                    raw.close()
                    return False

                self.sock = raw
                self._buf = rest
                return True
            except Exception:
                self.close()
                return False

        def close(self):
            if self.sock is not None:
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
            self._buf = b""

        def _recv_exact(self, n):
            while len(self._buf) < n:
                chunk = self.sock.recv(max(4096, n - len(self._buf)))
                if not chunk:
                    raise EOFError("WebSocket closed")
                self._buf += chunk
            out = self._buf[:n]
            self._buf = self._buf[n:]
            return out

        def _send_pong(self, payload):
            mask_key = os.urandom(4)
            plen = len(payload)
            if plen < 126:
                hdr = bytes([0x8A, 0x80 | plen])
            elif plen < 65536:
                hdr = bytes([0x8A, 0x80 | 126]) + struct.pack("!H", plen)
            else:
                hdr = bytes([0x8A, 0x80 | 127]) + struct.pack("!Q", plen)
            masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            self.sock.sendall(hdr + mask_key + masked)

        def recv_json(self, timeout=0.4):
            if self.sock is None:
                return None
            self.sock.settimeout(timeout)
            msg_buf = bytearray()
            msg_opcode = None
            while True:
                try:
                    b0, b1 = self._recv_exact(2)
                except (socket.timeout, TimeoutError):
                    return {"_timeout": True}
                except Exception:
                    self.close()
                    return None

                fin = (b0 & 0x80) != 0
                opcode = b0 & 0x0F
                masked = (b1 & 0x80) != 0
                plen = b1 & 0x7F
                try:
                    if plen == 126:
                        plen = struct.unpack("!H", self._recv_exact(2))[0]
                    elif plen == 127:
                        plen = struct.unpack("!Q", self._recv_exact(8))[0]
                    mask_key = self._recv_exact(4) if masked else b""
                    payload = self._recv_exact(plen) if plen > 0 else b""
                except (socket.timeout, TimeoutError):
                    # Mid-frame timeout desyncs stream state; close WS and fall back to HTTP history polling.
                    self.close()
                    return None
                except Exception:
                    self.close()
                    return None

                if masked and plen > 0:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8:  # Close
                    self.close()
                    return None
                if opcode == 0x9:  # Ping
                    try:
                        self._send_pong(payload)
                    except Exception:
                        self.close()
                        return None
                    continue
                if opcode == 0xA:  # Pong
                    continue

                if opcode != 0x0:
                    msg_opcode = opcode
                    msg_buf = bytearray(payload)
                else:
                    msg_buf.extend(payload)

                if fin:
                    if msg_opcode == 0x1:
                        try:
                            return json.loads(msg_buf.decode("utf-8"))
                        except Exception:
                            msg_buf.clear()
                            msg_opcode = None
                            continue
                    # Binary preview frame (0x2) or other: skip and read next frame
                    msg_buf.clear()
                    msg_opcode = None

    def _run_direct_comfy_worker(job_spec):
        """Background thread: upload images, queue N outputs on ComfyUI server, stream progress, download results."""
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

        node_labels = {
            str(nid): (
                (node.get("_meta") or {}).get("title")
                or node.get("class_type")
                or f"Node {nid}"
            )
            for nid, node in api_prompt.items()
            if isinstance(node, dict)
        }

        ws = _SimpleComfyWS()
        try:
            _DIRECT_EVENTS.put({"type": "progress", "job_id": jid, "progress": 0.0, "status": "Uploading..."})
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
            ws_ok = ws.connect(server_url, client_id, timeout=5.0)

            for idx in range(1, num_outputs + 1):
                paused_notified = False
                while STATE.queue_paused and jid not in _DIRECT_CANCEL_IDS:
                    if not paused_notified:
                        _DIRECT_EVENTS.put({
                            "type": "status",
                            "job_id": jid,
                            "status": f"Paused ({idx}/{num_outputs})",
                        })
                        paused_notified = True
                    time.sleep(0.3)
                if jid in _DIRECT_CANCEL_IDS:
                    _DIRECT_EVENTS.put({"type": "cancelled", "job_id": jid})
                    return

                _DIRECT_EVENTS.put({
                    "type": "progress",
                    "job_id": jid,
                    "progress": (idx - 1) / num_outputs,
                    "status": f"Queued {idx}/{num_outputs}...",
                })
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
                    f"{server_url}/api/prompt",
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
                last_hist_poll = 0.0
                while True:
                    if jid in _DIRECT_CANCEL_IDS:
                        _DIRECT_EVENTS.put({"type": "cancelled", "job_id": jid})
                        return
                    force_hist = False
                    if ws_ok:
                        msg = ws.recv_json(timeout=0.4)
                        if msg is None:
                            ws_ok = False
                        elif not msg.get("_timeout"):
                            mtype = msg.get("type")
                            mdata = msg.get("data") or {}
                            msg_pid = mdata.get("prompt_id")
                            if not msg_pid or msg_pid == prompt_id:
                                if mtype == "execution_start":
                                    _DIRECT_EVENTS.put({
                                        "type": "status",
                                        "job_id": jid,
                                        "status": f"Starting {idx}/{num_outputs}...",
                                    })
                                elif mtype == "executing":
                                    nid = mdata.get("node")
                                    if nid is None and msg_pid == prompt_id:
                                        force_hist = True
                                    elif nid is not None:
                                        nlabel = node_labels.get(str(nid), f"Node {nid}")
                                        _DIRECT_EVENTS.put({
                                            "type": "status",
                                            "job_id": jid,
                                            "status": f"{idx}/{num_outputs}: {nlabel}",
                                        })
                                elif mtype == "progress":
                                    val = float(mdata.get("value", 0))
                                    mx = max(1.0, float(mdata.get("max", 1)))
                                    step_frac = max(0.0, min(1.0, val / mx))
                                    overall = ((idx - 1) + step_frac) / num_outputs
                                    nid = str(mdata.get("node") or "")
                                    nlabel = node_labels.get(nid, "Sampling")
                                    _DIRECT_EVENTS.put({
                                        "type": "progress",
                                        "job_id": jid,
                                        "progress": overall,
                                        "status": f"{idx}/{num_outputs}: {nlabel} ({int(val)}/{int(mx)})",
                                    })
                                elif mtype == "progress_state":
                                    nodes_map = mdata.get("nodes") or {}
                                    for nid, ninfo in nodes_map.items():
                                        if not isinstance(ninfo, dict):
                                            continue
                                        if ninfo.get("state") == "running" and float(ninfo.get("max", 0)) > 0:
                                            val = float(ninfo.get("value", 0))
                                            mx = max(1.0, float(ninfo.get("max", 1)))
                                            step_frac = max(0.0, min(1.0, val / mx))
                                            overall = ((idx - 1) + step_frac) / num_outputs
                                            nlabel = node_labels.get(str(nid), "Sampling")
                                            _DIRECT_EVENTS.put({
                                                "type": "progress",
                                                "job_id": jid,
                                                "progress": overall,
                                                "status": f"{idx}/{num_outputs}: {nlabel} ({int(val)}/{int(mx)})",
                                            })
                                            break
                                elif mtype == "execution_success":
                                    force_hist = True
                                elif mtype == "execution_error":
                                    err_msg = mdata.get("exception_message") or "ComfyUI execution error"
                                    raise RuntimeError(err_msg)
                    else:
                        time.sleep(0.5)

                    now = time.time()
                    if force_hist or (now - last_hist_poll >= 1.2):
                        last_hist_poll = now
                        h_code, h_data = comfy_http_json(f"{server_url}/api/history/{prompt_id}", timeout=30)
                        if h_code != 200:
                            h_code, h_data = comfy_http_json(f"{server_url}/api/history?max_items=10", timeout=30)
                        if h_code == 200 and isinstance(h_data, dict) and prompt_id in h_data:
                            entry = h_data[prompt_id]
                            status = entry.get("status", {})
                            err = comfy_extract_error(status)
                            if err:
                                raise RuntimeError(err)
                            if status.get("completed") or entry.get("outputs"):
                                history_entry = entry
                                break

                items = comfy_collect_output_items(history_entry.get("outputs", {}))
                saved = [x for x in items if x[2].get("type", "output") == "output"] or items
                if saved:
                    _DIRECT_EVENTS.put({
                        "type": "status",
                        "job_id": jid,
                        "status": f"Downloading {len(saved)} output(s)...",
                    })
                for _nid, _grp, item in saved:
                    local_out = comfy_download_view_file(server_url, item, output_dir, timeout=60)
                    _DIRECT_EVENTS.put({"type": "output", "job_id": jid, "filepath": local_out})
                _DIRECT_EVENTS.put({
                    "type": "progress",
                    "job_id": jid,
                    "progress": idx / num_outputs,
                    "status": f"Loaded {idx}/{num_outputs}",
                })

            _DIRECT_EVENTS.put({"type": "done", "job_id": jid})
        except Exception as exc:
            _DIRECT_EVENTS.put({"type": "error", "job_id": jid, "error": str(exc)})
        finally:
            ws.close()
            if temp_dir and os.path.isdir(temp_dir):
                try:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception:
                    pass

    def _direct_worker_tick():
        global _DIRECT_WORKER_RUNNING
        ui_changed = False
        graph_changed = False
        active_direct = False
        scene = getattr(bpy.context, "scene", None)

        while True:
            try:
                ev = _DIRECT_EVENTS.get_nowait()
            except queue.Empty:
                break

            try:
                jid = ev.get("job_id")
                job = next((j for j in STATE.pending_jobs if j.get("id") == jid), None)
                if job is None:
                    continue
                if job.get("status_text") in ("Confirmed", "Discarded"):
                    continue

                etype = ev.get("type")
                if etype == "status":
                    new_st = ev.get("status", "Running...")
                    if job.get("status_text") != new_st:
                        job["status_text"] = new_st
                        STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: {new_st}"
                        ui_changed = True
                elif etype == "progress":
                    old_pct = int(_clamp01(job.get("progress", 0.0)) * 100)
                    new_prog = _clamp01(ev.get("progress", 0.0))
                    new_pct = int(new_prog * 100)
                    old_st = job.get("status_text", "")
                    new_st = ev.get("status") or old_st
                    job["progress"] = new_prog
                    if ev.get("status"):
                        job["status_text"] = ev["status"]
                    if new_pct != old_pct or new_st != old_st:
                        STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: {job.get('status_text', '')}"
                        ui_changed = True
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
                                refine_stage="REVIEW",
                                home_bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                                is_pbr_material=bool(job.get("is_pbr_material", False)),
                            )
                            STATE.layers.append(lyr)
                            STATE.active_layer_idx = len(STATE.layers) - 1
                            job["layer_id"] = lyr["id"]
                        else:
                            lyr["variants"] = found
                            if lyr.get("refine_stage") == "GENERATING" or not lyr.get("filepath"):
                                lyr["filepath"] = found[0]
                                lyr["active_variant"] = 0
                                lyr["pending_confirm"] = True
                                lyr["refine_stage"] = "REVIEW"
                                if not lyr.get("home_bbox_uv"):
                                    lyr["home_bbox_uv"] = list(lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                        if job.get("is_pbr_material") or lyr.get("is_pbr_material"):
                            lyr["is_pbr_material"] = True
                            _apply_pbr_outputs_to_layer(lyr, found, build_material=False)
                        graph_changed = True
                elif etype == "done":
                    job["progress"] = 1.0
                    job["status_text"] = "Done"
                    job["is_active_direct"] = False
                    lid = job.get("layer_id", "")
                    _idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    if lyr is not None and (job.get("is_pbr_material") or lyr.get("is_pbr_material")):
                        try:
                            mat = _apply_pbr_outputs_to_layer(lyr, job.get("found_files", []), build_material=True)
                        except Exception as exc:
                            mat = None
                            print(f"ImageRefiner: Failed to build PBR material: {exc}")
                            STATE.status_msg = f"PBR Material error: {str(exc)[:80]}"
                        if mat is not None:
                            STATE.status_msg = f"PBR Material '{mat.name}' created ({len(lyr.get('pbr_maps', {}))} maps)"
                        elif not STATE.status_msg.startswith("PBR Material error:"):
                            STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: Done ({len(job.get('found_files', []))} output(s))"
                    else:
                        STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: Done ({len(job.get('found_files', []))} output(s))"
                    graph_changed = True
                elif etype == "cancelled":
                    job["status_text"] = "Cancelled"
                    job["is_active_direct"] = False
                    lid = job.get("layer_id", "")
                    _idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    if lyr is not None and lyr.get("refine_stage") == "GENERATING" and not lyr.get("variants"):
                        lyr["refine_stage"] = "FRAME"
                    STATE.status_msg = f"{job.get('filename_prefix', 'Comfy')}: Cancelled"
                    graph_changed = True
                elif etype == "error":
                    err_txt = str(ev.get("error", "") or "Unknown ComfyUI error")
                    job["status_text"] = "Error"
                    job["is_active_direct"] = False
                    lid = job.get("layer_id", "")
                    _idx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    if lyr is not None and lyr.get("refine_stage") == "GENERATING" and not lyr.get("variants"):
                        lyr["refine_stage"] = "FRAME"
                    STATE.status_msg = f"ComfyUI Error: {err_txt[:80]}"
                    print(f"ImageRefiner Direct ComfyUI error: {err_txt}")
                    try:
                        wm = bpy.context.window_manager
                        def _draw_err_popup(self_menu, _ctx):
                            for line in textwrap.wrap(err_txt, width=72)[:8]:
                                self_menu.layout.label(text=line)
                        wm.popup_menu(_draw_err_popup, title="ComfyUI Refine Error", icon="ERROR")
                    except Exception:
                        pass
                    graph_changed = True
            except Exception as exc:
                print(f"ImageRefiner: Direct worker tick error: {exc}")
                ui_changed = True

        sc = scene or (bpy.data.scenes[0] if bpy.data.scenes else None)
        if graph_changed:
            if sc is not None:
                _save_state_to_scene(sc)
                _sync_state_to_ui_props(sc)
                if STATE.auto_sync_comp:
                    sync_compositor_graph(sc, STATE)
            _tag_redraw_all()
        elif ui_changed:
            if sc is not None:
                _sync_state_to_ui_props(sc)
            _tag_redraw_all()

        for j in STATE.pending_jobs:
            if j.get("is_active_direct"):
                active_direct = True
                break

        if not active_direct and _DIRECT_EVENTS.empty():
            _DIRECT_WORKER_RUNNING = False
            return None
        return 0.5 if active_direct else 0.35

    def _ensure_direct_worker_timer():
        global _DIRECT_WORKER_RUNNING
        if not _DIRECT_WORKER_RUNNING:
            _DIRECT_WORKER_RUNNING = True
            bpy.app.timers.register(_direct_worker_tick, first_interval=0.25)

    def _has_polling_deadline_jobs():
        for j in STATE.pending_jobs:
            if j.get("is_active_direct"):
                continue
            if str(j.get("job_id", "")).startswith("direct_"):
                continue
            if j.get("status_text") in ("Confirmed", "Done", "Error"):
                continue
            return True
        return False

    def _auto_check_tick():
        global _AUTO_CHECK_RUNNING
        if not STATE.auto_check_outputs or not _has_polling_deadline_jobs():
            _AUTO_CHECK_RUNNING = False
            return None
        try:
            sc = getattr(bpy.context, "scene", None)
            if sc is not None:
                locate_outputs_for_jobs(sc)
        except Exception:
            pass
        if not _has_polling_deadline_jobs():
            _AUTO_CHECK_RUNNING = False
            return None
        return 5.0

    def _ensure_auto_check_timer():
        global _AUTO_CHECK_RUNNING
        if STATE.auto_check_outputs and _has_polling_deadline_jobs() and not _AUTO_CHECK_RUNNING:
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
    _ACTIVATED_UI_AREAS = set()
    _PENDING_ACTIVATE_SIDEBAR = False

    def _activate_refiner_sidebar_tick():
        global _PENDING_ACTIVATE_SIDEBAR
        _PENDING_ACTIVATE_SIDEBAR = False
        try:
            wm = bpy.context.window_manager
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type == "NODE_EDITOR" and getattr(area.spaces.active, "tree_type", "") == TREE_ID:
                        sp = area.spaces.active
                        if not getattr(sp, "show_region_ui", True):
                            sp.show_region_ui = True
                        for reg in area.regions:
                            if reg.type == "UI":
                                try:
                                    reg.active_panel_category = "Refiner"
                                except Exception:
                                    pass
                                reg.tag_redraw()
        except Exception:
            pass
        return None

    def _schedule_activate_refiner_sidebar():
        global _PENDING_ACTIVATE_SIDEBAR
        if not _PENDING_ACTIVATE_SIDEBAR:
            _PENDING_ACTIVATE_SIDEBAR = True
            bpy.app.timers.register(_activate_refiner_sidebar_tick, first_interval=0.0)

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
            (TOOL_PAINT, "Paint", "GREASEPENCIL"),
            (TOOL_MASK_PAINT, "Mask", "BRUSH_DATA"),
        ):
            op = row.operator("dumb_ir.set_tool", text=label, icon=icon, depress=(STATE.tool == tid))
            op.tool = tid

        layout.separator()
        pending_n = len(STATE.pending_jobs)
        loc_txt = f"Scan & Load ({pending_n})" if pending_n > 0 else "Scan & Load"
        layout.operator("dumb_ir.locate_outputs", text=loc_txt, icon="VIEWZOOM")
        layout.operator("dumb_ir.toggle_before_after", text="Before/After", icon="IMAGE_ALPHA", depress=STATE.before_after)
        layout.operator("dumb_ir.toggle_overlays", text="", icon="OVERLAY", depress=STATE.show_overlays)
        layout.operator("dumb_ir.toggle_masks", text="", icon="MOD_MASK", depress=STATE.show_masks)
        row_u = layout.row(align=True)
        op_un = row_u.operator("dumb_ir.undo_redo", text="", icon="LOOP_BACK")
        op_un.redo = False
        op_re = row_u.operator("dumb_ir.undo_redo", text="", icon="RECOVER_LAST")
        op_re.redo = True
        layout.operator("dumb_ir.sync_comp", text="Update Comp", icon="NODETREE")
        layout.operator("dumb_ir.save_composite", text="Save...", icon="EXPORT")

    def _wrapped_node_header_draw(self, context):
        if is_ours(context):
            _draw_ir_header(self, context)
            return
        area = getattr(context, "area", None)
        if area is not None:
            _ACTIVATED_UI_AREAS.discard(area.as_pointer())
        if _ORIG_NODE_HT_DRAW is not None:
            _ORIG_NODE_HT_DRAW(self, context)

    def _draw_checkerboard(ui, x0, y0, x1, y1):
        ui.rect(x0, y0, x1, y1, (0.14, 0.14, 0.14, 1.0))
        step = max(24.0, 32.0 * ui.u)
        c_alt = (0.19, 0.19, 0.19, 1.0)
        ny = int(math.ceil((y1 - y0) / step))
        nx = int(math.ceil((x1 - x0) / step))
        if nx * ny > 400:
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
        cx = (bx0 + bx1) * 0.5
        cy = (by0 + by1) * 0.5
        arm = 5.0 * u
        ui.line(((cx - arm, cy), (cx + arm, cy)), color, width=1.2)
        ui.line(((cx, cy - arm), (cx, cy + arm)), color, width=1.2)
        handles = (
            ("TL", bx0, by1), ("TR", bx1, by1), ("BL", bx0, by0), ("BR", bx1, by0),
            ("T", cx, by1), ("B", cx, by0),
            ("L", bx0, cy), ("R", bx1, cy),
        )
        for hname, hx, hy in handles:
            is_hov = (
                STATE.hover_kind == f"{kind_prefix}_handle"
                and STATE.hover_data.get("handle") == hname
            )
            fill_col = color if is_hov else (0.92, 0.92, 0.92, 1.0)
            ui.rect(hx - hs, hy - hs, hx + hs, hy + hs, fill_col)
            ui.box(hx - hs, hy - hs, hx + hs, hy + hs, color, width=1.4)
            ui.hit(hx - hs - 3, hy - hs - 3, hx + hs + 3, hy + hs + 3, f"{kind_prefix}_handle", handle=hname)

    def _draw_corner_marks(ui, x0, y0, x1, y1, color, arm=12.0, width=2.0):
        arm = max(4.0, min(arm, (x1 - x0) * 0.25, (y1 - y0) * 0.25))
        ui.line(((x0, y0 + arm), (x0, y0), (x0 + arm, y0)), color, width=width)
        ui.line(((x1 - arm, y0), (x1, y0), (x1, y0 + arm)), color, width=width)
        ui.line(((x0, y1 - arm), (x0, y1), (x0 + arm, y1)), color, width=width)
        ui.line(((x1 - arm, y1), (x1, y1), (x1, y1 - arm)), color, width=width)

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
        elif icon_id == "PAINT":
            ui.line(((icx - s * 0.7, icy - s * 0.7), (icx + s * 0.65, icy + s * 0.65)), tc, width=2.0)
            ui.circle(icx - s * 0.7, icy - s * 0.7, s * 0.28, tc, segs=12)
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
        area = getattr(ctx, "area", None)
        if area is not None and area.as_pointer() not in _ACTIVATED_UI_AREAS:
            _ACTIVATED_UI_AREAS.add(area.as_pointer())
            _schedule_activate_refiner_sidebar()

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
                if lyr.get("refine_stage") in ("FRAME", "GENERATING"):
                    if STATE.show_overlays and _is_refine_frame(lyr) and idx != STATE.active_layer_idx:
                        fu0, fv0, fu1, fv1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                        fx0, fy0 = _uv_to_screen(min(fu0, fu1), min(fv0, fv1), crect)
                        fx1, fy1 = _uv_to_screen(max(fu0, fu1), max(fv0, fv1), crect)
                        ui.dashed_box(fx0, fy0, fx1, fy1, (0.22, 0.78, 0.62, 0.45), width=1.2)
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
                if isinstance(tex, dict):
                    sw = max(1.0, float(lw))
                    sh = max(1.0, float(lh))
                    for (_tx, _ty), (t_tex, x0, y0, x1, y1) in tex.items():
                        sx0 = lx0 + (x0 / sw) * (lx1 - lx0)
                        sy0 = ly0 + (y0 / sh) * (ly1 - ly0)
                        sx1 = lx0 + (x1 / sw) * (lx1 - lx0)
                        sy1 = ly0 + (y1 / sh) * (ly1 - ly0)
                        ui.image(
                            t_tex, sx0, sy0, sx1, sy1,
                            alpha=lyr.get("opacity", 1.0),
                            blend=lyr.get("blend_mode", "NORMAL"),
                            feather_uv=(0.0, 0.0),
                            mask_tex=None,
                        )
                else:
                    ui.image(
                        tex, lx0, ly0, lx1, ly1,
                        alpha=lyr.get("opacity", 1.0),
                        blend=lyr.get("blend_mode", "NORMAL"),
                        feather_uv=(f_uv_x, f_uv_y),
                        mask_tex=_get_layer_mask_texture(lyr),
                    )

            if STATE.show_masks and not STATE.before_after:
                for idx in range(1, len(STATE.layers)):
                    lyr = STATE.layers[idx]
                    if not lyr.get("visible", True):
                        continue
                    if lyr.get("refine_stage") in ("FRAME", "GENERATING"):
                        continue
                    ov_tex = _get_layer_mask_overlay_texture(lyr)
                    if ov_tex is None:
                        continue
                    u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                    lx0, ly0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                    lx1, ly1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                    ui.image(ov_tex, lx0, ly0, lx1, ly1, alpha=1.0, blend="NORMAL")

            ui.flush()
            if STATE.show_overlays:
                ui.box(*crect, THEME["LINE"], width=1.2)

                # Pending job dashed overlays & live progress bar
                for job in STATE.pending_jobs:
                    is_direct = bool(job.get("is_active_direct"))
                    st_lbl = job.get("status_text") or "Pending"
                    if st_lbl in ("Error", "Cancelled", "Done", "Confirmed", "Discarded"):
                        continue
                    if not is_direct and job.get("found_files"):
                        continue
                    ju0, jv0, ju1, jv1 = job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                    jx0, jy0 = _uv_to_screen(ju0, jv0, crect)
                    jx1, jy1 = _uv_to_screen(ju1, jv1, crect)
                    ui.dashed_box(jx0, jy0, jx1, jy1, THEME["PENDING"], width=1.4)
                    st_lbl = job.get("status_text") or "Pending"
                    prog = _clamp01(job.get("progress", 0.0))
                    if is_direct:
                        pill_txt = f"{st_lbl}  {int(prog * 100)}%"
                        pw = max(140 * u, min(320 * u, (len(pill_txt) * 6.5 + 16) * u))
                        ui.rrect(jx0, jy1 + 4 * u, jx0 + pw, jy1 + 22 * u, (0.08, 0.08, 0.08, 0.88), r=3 * u)
                        ui.text(jx0 + 8 * u, jy1 + 4 * u, jy1 + 22 * u, pill_txt, THEME["PENDING"], size=10 * u)
                        bar_w = max(24 * u, jx1 - jx0 - 12 * u)
                        bar_x0 = jx0 + 6 * u
                        bar_y0 = jy0 + 6 * u
                        bar_y1 = bar_y0 + 7 * u
                        ui.rrect(bar_x0, bar_y0, bar_x0 + bar_w, bar_y1, (0.08, 0.08, 0.08, 0.88), r=3 * u)
                        if prog > 0.0:
                            ui.rrect(bar_x0, bar_y0, bar_x0 + max(6 * u, bar_w * prog), bar_y1, THEME["REFINE"], r=3 * u)
                    else:
                        ui.text(jx0 + 4 * u, jy1 + 2 * u, jy1 + 16 * u, f"{st_lbl}: {job.get('filename_prefix', '')}",
                                THEME["PENDING"], size=10 * u, shadow=True)

                # Active Refine Frame OR Transform handles on active unlocked non-base layer
                act = STATE.get_active_layer()
                if _is_refine_frame(act):
                    ru0, rv0, ru1, rv1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                    rx0, ry0 = _uv_to_screen(min(ru0, ru1), min(rv0, rv1), crect)
                    rx1, ry1 = _uv_to_screen(max(ru0, ru1), max(rv0, rv1), crect)
                    ui.rect(rx0, ry0, rx1, ry1, (0.22, 0.78, 0.62, 0.08))
                    ui.box(rx0, ry0, rx1, ry1, THEME["REFINE"], width=2.0)
                    ui.hit(rx0, ry0, rx1, ry1, "xform_move")
                    _draw_box_handles(ui, rx0, ry0, rx1, ry1, THEME["REFINE"], "xform")

                    px0, py0, px1, py1 = uv_to_pixel_bbox(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]), STATE.canvas_w, STATE.canvas_h)
                    badge_txt = f"{px1 - px0} x {py1 - py0} px"
                    ui.rrect(rx0, ry1 + 4 * u, rx0 + 96 * u, ry1 + 22 * u, (0.08, 0.08, 0.08, 0.85), r=3 * u)
                    ui.text(rx0 + 48 * u, ry1 + 4 * u, ry1 + 22 * u, badge_txt, THEME["REFINE"], size=10 * u, align="CENTER")

                    fb_y1 = ry0 - 6 * u
                    fb_y0 = fb_y1 - 24 * u
                    hov_ref = (STATE.hover_kind == "submit_active_frame")
                    ui.button(rx0, fb_y0, rx0 + 90 * u, fb_y1, "Refine",
                              kind="submit_active_frame",
                              active=True,
                              hover=hov_ref,
                              pressed=(STATE.pressed_kind == "submit_active_frame" and hov_ref),
                              size=10)
                    hov_clr = (STATE.hover_kind == "delete_active_frame")
                    ui.button(rx0 + 94 * u, fb_y0, rx0 + 148 * u, fb_y1, "Delete",
                              kind="delete_active_frame",
                              hover=hov_clr,
                              pressed=(STATE.pressed_kind == "delete_active_frame" and hov_clr),
                              size=10)
                elif (
                    act is not None
                    and not _is_layer_transform_locked(act)
                    and (
                        STATE.tool == TOOL_TRANSFORM
                        or (STATE.tool == TOOL_SELECT and getattr(getattr(ctx.scene, "dumb_ir", None), "show_transform_controls", True))
                    )
                ):
                    u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                    tx0, ty0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                    tx1, ty1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                    ui.box(tx0, ty0, tx1, ty1, THEME["ACCENT"], width=1.8)
                    ui.hit(tx0, ty0, tx1, ty1, "xform_move")
                    _draw_box_handles(ui, tx0, ty0, tx1, ty1, THEME["ACCENT"], "xform")
                    w_px = max(1, int(round(abs(u1 - u0) * STATE.canvas_w)))
                    h_px = max(1, int(round(abs(v1 - v0) * STATE.canvas_h)))
                    ref_w, _ref_h = _get_layer_ref_size_px(act, ctx.scene)
                    sx_pct = (w_px / max(1.0, ref_w)) * 100.0
                    badge_txt = f"{w_px} x {h_px} px  ({sx_pct:.0f}%)"
                    ui.rrect(tx0, ty1 + 4 * u, tx0 + 132 * u, ty1 + 22 * u, (0.08, 0.08, 0.08, 0.85), r=3 * u)
                    ui.text(tx0 + 66 * u, ty1 + 4 * u, ty1 + 22 * u, badge_txt, THEME["ACCENT"], size=10 * u, align="CENTER")
                elif act is not None and act.get("kind") != "BASE":
                    u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                    sx0, sy0 = _uv_to_screen(min(u0, u1), min(v0, v1), crect)
                    sx1, sy1 = _uv_to_screen(max(u0, u1), max(v0, v1), crect)
                    _draw_corner_marks(ui, sx0, sy0, sx1, sy1, THEME["ACCENT"], arm=14.0 * u, width=2.0)
                    if not act.get("pending_confirm", False) and act.get("refine_stage") != "GENERATING":
                        lbl = act.get("name", "Layer")
                        pw = max(60 * u, min(220 * u, (len(lbl) * 6.5 + 14) * u))
                        ui.rrect(sx0, sy1 + 4 * u, sx0 + pw, sy1 + 20 * u, (0.08, 0.08, 0.08, 0.82), r=3 * u)
                        ui.text(sx0 + 7 * u, sy1 + 4 * u, sy1 + 20 * u, lbl, THEME["TEXT_HI"], size=10 * u, x1=sx0 + pw - 6 * u)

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
                        ui.button(bx, bar_y0, bx + 22 * u, bar_y1, "<", kind="layer_var",
                                  hover=hov_prev,
                                  pressed=(STATE.pressed_kind == "layer_var" and hov_prev),
                                  idx=STATE.active_layer_idx, delta=-1, size=10)
                        bx += 24 * u
                        ui.rrect(bx, bar_y0, bx + 42 * u, bar_y1, THEME["BG_DARK"], r=3 * u)
                        ui.text(bx + 21 * u, bar_y0, bar_y1, f"{vi + 1}/{len(variants)}", THEME["TEXT_HI"], size=10 * u, align="CENTER")
                        bx += 44 * u
                        ui.button(bx, bar_y0, bx + 22 * u, bar_y1, ">", kind="layer_var",
                                  hover=hov_next,
                                  pressed=(STATE.pressed_kind == "layer_var" and hov_next),
                                  idx=STATE.active_layer_idx, delta=1, size=10)
                        bx += 26 * u
                    hov_conf = (STATE.hover_kind == "layer_confirm")
                    ui.button(bx, bar_y0, bx + 68 * u, bar_y1, "Confirm", kind="layer_confirm",
                              active=True,
                              hover=hov_conf,
                              pressed=(STATE.pressed_kind == "layer_confirm" and hov_conf),
                              size=10)
                    bx += 72 * u
                    hov_disc = (STATE.hover_kind == "layer_discard")
                    ui.button(bx, bar_y0, bx + 60 * u, bar_y1, "Discard", kind="layer_discard",
                              hover=hov_disc,
                              pressed=(STATE.pressed_kind == "layer_discard" and hov_disc),
                              color=THEME["DANGER"],
                              text_color=THEME["TEXT_HI"], size=10)

                # Mask / Paint brush cursor
                if STATE.tool in (TOOL_MASK_PAINT, TOOL_PAINT) and STATE.radial_brush is None and STATE.cursor_screen is not None:
                    csx, csy = STATE.cursor_screen
                    if cx0 <= csx <= cx1 and cy0 <= csy <= cy1:
                        if STATE.tool == TOOL_PAINT:
                            r_scr = max(3.0, STATE.paint_radius * STATE.zoom)
                            pc = STATE.paint_color
                            bcol = (pc[0], pc[1], pc[2], 0.95) if STATE.paint_brush != "ERASER" else THEME["DANGER"]
                            hard = STATE.paint_hardness
                        else:
                            r_scr = max(3.0, STATE.brush_radius * STATE.zoom)
                            bcol = THEME["DANGER"] if STATE.brush_erase else THEME["REFINE"]
                            hard = STATE.brush_hardness
                        ui.circle_outline(csx, csy, r_scr, bcol, segs=36, width=1.6)
                        inner_r = max(1.0, r_scr * _clamp01(hard))
                        if inner_r > 2.0 and hard < 0.98:
                            ui.circle_outline(csx, csy, inner_r, (bcol[0], bcol[1], bcol[2], 0.45), segs=24, width=1.0)

                # Blender-style Radial Brush Control widget (F / Shift+F / Ctrl+F)
                if STATE.radial_brush is not None:
                    rb = STATE.radial_brush
                    rmode = rb.get("mode", "RADIUS")
                    rcx, rcy = rb.get("center", (0.0, 0.0))
                    is_p = (STATE.tool == TOOL_PAINT)
                    if is_p:
                        pc = STATE.paint_color
                        bcol = (pc[0], pc[1], pc[2], 0.95) if STATE.paint_brush != "ERASER" else THEME["DANGER"]
                        cur_rad = STATE.paint_radius
                        cur_str = STATE.paint_strength
                        cur_hard = STATE.paint_hardness
                    else:
                        bcol = THEME["DANGER"] if STATE.brush_erase else THEME["REFINE"]
                        cur_rad = STATE.brush_radius
                        cur_str = STATE.brush_strength
                        cur_hard = STATE.brush_hardness
                    if rmode == "RADIUS":
                        r_scr = max(4.0, cur_rad * STATE.zoom)
                        ui.circle(rcx, rcy, r_scr, (bcol[0], bcol[1], bcol[2], 0.08 + 0.16 * cur_str), segs=40)
                        ui.circle_outline(rcx, rcy, r_scr, bcol, segs=48, width=2.0)
                        inner_r = r_scr * _clamp01(cur_hard)
                        if inner_r > 2.0 and cur_hard < 0.98:
                            ui.circle_outline(rcx, rcy, inner_r, (bcol[0], bcol[1], bcol[2], 0.55), segs=36, width=1.2)
                        pill_txt = f"Radius: {cur_rad:.0f} px"
                        pill_y0 = rcy + r_scr + 8 * u
                    elif rmode == "STRENGTH":
                        vis_r = max(20.0, float(rb.get("vis_radius", 70.0)))
                        sr = max(2.0, vis_r * _clamp01(cur_str))
                        ui.circle_outline(rcx, rcy, vis_r, (bcol[0], bcol[1], bcol[2], 0.45), segs=48, width=1.4)
                        ui.circle(rcx, rcy, sr, (bcol[0], bcol[1], bcol[2], 0.12 + 0.35 * cur_str), segs=40)
                        ui.circle_outline(rcx, rcy, sr, bcol, segs=48, width=2.0)
                        pill_txt = f"Strength: {int(round(cur_str * 100))}%"
                        pill_y0 = rcy + vis_r + 8 * u
                    else:
                        vis_r = max(20.0, float(rb.get("vis_radius", 70.0)))
                        inner_r = vis_r * _clamp01(cur_hard)
                        ui.circle_outline(rcx, rcy, vis_r, (bcol[0], bcol[1], bcol[2], 0.55), segs=48, width=1.5)
                        for frac in (0.33, 0.66):
                            fr = inner_r + (vis_r - inner_r) * frac
                            if vis_r - inner_r > 4.0:
                                ui.circle_outline(rcx, rcy, fr, (bcol[0], bcol[1], bcol[2], 0.25 * (1.0 - frac)), segs=36, width=1.0)
                        ui.circle(rcx, rcy, max(2.0, inner_r), (bcol[0], bcol[1], bcol[2], 0.22), segs=40)
                        ui.circle_outline(rcx, rcy, max(2.0, inner_r), bcol, segs=48, width=2.0)
                        pill_txt = f"Hardness: {int(round(cur_hard * 100))}%"
                        pill_y0 = rcy + vis_r + 8 * u
                    pw = max(110 * u, (len(pill_txt) * 7.0 + 18) * u)
                    ui.rrect(rcx - pw * 0.5, pill_y0, rcx + pw * 0.5, pill_y0 + 20 * u, (0.08, 0.08, 0.08, 0.90), r=4 * u)
                    ui.text(rcx, pill_y0, pill_y0 + 20 * u, pill_txt, THEME["TEXT_HI"], size=10.5 * u, align="CENTER")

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
            (TOOL_PAINT, "PAINT", "Paint / Sketch", "P", "tool_paint"),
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
            prev_kind = STATE.hover_kind
            prev_data = STATE.hover_data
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
            if STATE.hover_kind != prev_kind or STATE.hover_data != prev_data or STATE.tool in (TOOL_MASK_PAINT, TOOL_PAINT):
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
            if kind in ("open_base_btn", "submit_active_frame", "delete_active_frame", "job_pick_file", "layer_add", "layer_blend"):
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
            if kind == "tool_paint":
                STATE.tool = TOOL_PAINT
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
                    act["refine_stage"] = ""
                    _cancel_jobs_for_layer(act.get("id", ""), scene=context.scene, final_status="Confirmed")
                    STATE.status_msg = f"Confirmed {act.get('name', 'Refine')}"
                    _prune_unused_textures()
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)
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
                    STATE.mask_overlay_textures.pop(lid, None)
                    STATE.paint_arrays.pop(lid, None)
                    STATE.paint_textures.pop(lid, None)
                    STATE.wet_canvases.pop(lid, None)
                    wc_gpu = STATE.wet_gpu_canvases.pop(lid, None)
                    if wc_gpu is not None:
                        try:
                            wc_gpu.free()
                        except Exception:
                            pass
                    _cancel_jobs_for_layer(lid, scene=context.scene, final_status="Discarded")
                    for job in STATE.pending_jobs:
                        if job.get("layer_id") == lid:
                            job["layer_id"] = ""
                    STATE.layers.pop(idx)
                    STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
                    STATE.status_msg = "Discarded refine layer"
                    _prune_unused_textures()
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
                    STATE.mask_overlay_textures.pop(lid, None)
                    STATE.paint_arrays.pop(lid, None)
                    STATE.paint_textures.pop(lid, None)
                    STATE.wet_canvases.pop(lid, None)
                    wc_gpu = STATE.wet_gpu_canvases.pop(lid, None)
                    if wc_gpu is not None:
                        try:
                            wc_gpu.free()
                        except Exception:
                            pass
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

            # Transform / Refine Frame handles
            if kind == "xform_handle":
                act = STATE.get_active_layer()
                if act is not None and not _is_layer_transform_locked(act):
                    self._drag_mode = "XFORM_RESIZE"
                    self._handle = data.get("handle", "BR")
                    self._start_uv = list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
            if kind == "xform_move":
                act = STATE.get_active_layer()
                if act is not None and not _is_layer_transform_locked(act):
                    self._drag_mode = "XFORM_MOVE"
                    self._start_uv = list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}

            # Canvas background
            if kind == "canvas_bg" and STATE.has_canvas():
                if STATE.tool == TOOL_PAINT:
                    crect = _canvas_screen_rect()
                    if event.alt:
                        # Eyedropper: sample flattened canvas RGB
                        u_c, v_c = _screen_to_uv(mx, my, crect)
                        if 0.0 <= u_c <= 1.0 and 0.0 <= v_c <= 1.0:
                            flat = flatten_canvas_rgba(STATE, context.scene)
                            px = max(0, min(STATE.canvas_w - 1, int(u_c * STATE.canvas_w)))
                            py = max(0, min(STATE.canvas_h - 1, int(v_c * STATE.canvas_h)))
                            c_rgb = flat[py, px, :3]
                            STATE.paint_color = (float(c_rgb[0]), float(c_rgb[1]), float(c_rgb[2]))
                            _sync_state_to_ui_props(context.scene)
                            STATE.status_msg = f"Picked color ({c_rgb[0]:.2f}, {c_rgb[1]:.2f}, {c_rgb[2]:.2f})"
                            region.tag_redraw()
                        return {"FINISHED"}

                    act = STATE.get_active_layer()
                    if act is None or act.get("kind") != "PAINT":
                        act = _create_paint_layer()
                        _save_state_to_scene(context.scene)
                        _sync_state_to_ui_props(context.scene)
                    if act is not None:
                        sbuf = _ensure_layer_paint_array(act)
                        wc_gpu = _ensure_wet_gpu_canvas(act)
                        wc = None if wc_gpu is not None else (_ensure_wet_canvas(act) if STATE.paint_brush in ("WATERCOLOR", "ERASER") else None)
                        px, py = self._screen_to_layer_px(mx, my, act, sbuf.w, sbuf.h)
                        self._paint_layer_id = act["id"]
                        self._paint_gpu = wc_gpu
                        self._paint_before_tiles = {k: v.copy() for k, v in sbuf.tiles.items()}
                        u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                        lw_px = max(1.0, abs(u1 - u0) * STATE.canvas_w)
                        rad_buf = max(1.2, STATE.paint_radius * (sbuf.w / lw_px))
                        self._paint_stroke = dumb_paint.PaintStroke()
                        pres = getattr(event, "pressure", 1.0)
                        if pres <= 0.0:
                            pres = 1.0
                        tilt = getattr(event, "tilt", (0.0, 0.0))
                        cfg = {
                            "brush": STATE.paint_brush,
                            "color": STATE.paint_color,
                            "radius": rad_buf,
                            "hardness": STATE.paint_hardness,
                            "strength": STATE.paint_strength,
                            "wetness": STATE.paint_wetness,
                            "grain": STATE.paint_grain,
                            "smoothing": STATE.paint_smoothing,
                            "paper_type": STATE.paper_type,
                        }
                        if wc_gpu is not None:
                            self._gpu_last = (px, py)
                            self._gpu_cfg = cfg
                            self._gpu_dirty_bbox = None
                            self._gpu_stamp_or_deposit(wc_gpu, px, py, pres, (tilt[0], tilt[1]), (1.0, 0.0), cfg)
                        else:
                            self._paint_stroke.begin(sbuf, px, py, pressure=pres, tilt_xy=(tilt[0], tilt[1]), cfg=cfg, wet_canvas=wc)
                            _refresh_paint_texture(act, dirty_tiles=self._paint_stroke.get_dirty_tiles())
                            self._paint_stroke.clear_dirty_tiles()
                        self._drag_mode = "PAINT_STROKE"
                        context.window_manager.modal_handler_add(self)
                        region.tag_redraw()
                        return {"RUNNING_MODAL"}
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
                    self._prev_active_idx = STATE.active_layer_idx
                    frame_num = sum(1 for l in STATE.layers if l.get("kind") == "REFINE") + 1
                    lyr = _make_layer(
                        name=f"Refine Frame {frame_num}",
                        kind="REFINE",
                        source_mode="FILE",
                        filepath="",
                        bbox_uv=[u0, v0, u0, v0],
                        opacity=1.0,
                        blend_mode="NORMAL",
                        feather=24.0,
                        refine_stage="FRAME",
                    )
                    STATE.layers.append(lyr)
                    STATE.active_layer_idx = len(STATE.layers) - 1
                    self._drawing_layer_id = lyr["id"]
                    self._drag_mode = "REFINE_DRAW"
                    self._start_uv = [u0, v0, u0, v0]
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
                self._drag_mode = "PAN"
                self._start_pan = (STATE.pan_x, STATE.pan_y)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            return {"FINISHED"}

        def _expand_gpu_dirty(self, x0, y0, x1, y1):
            db = getattr(self, "_gpu_dirty_bbox", None)
            if db is None:
                self._gpu_dirty_bbox = [x0, y0, x1, y1]
            else:
                self._gpu_dirty_bbox = [min(db[0], x0), min(db[1], y0), max(db[2], x1), max(db[3], y1)]

        def _gpu_stamp_or_deposit(self, wc_gpu, px, py, pres, tilt_xy, tang_xy, cfg):
            btype = cfg["brush"]
            rad = cfg["radius"]
            if btype == "WATERCOLOR" and cfg["wetness"] > 0.08:
                pad = int(math.ceil(rad)) + 2
                x0 = max(0, int(math.floor(px - pad)))
                x1 = min(wc_gpu.w, int(math.ceil(px + pad)) + 1)
                y0 = max(0, int(math.floor(py - pad)))
                y1 = min(wc_gpu.h, int(math.ceil(py + pad)) + 1)
                if x1 > x0 and y1 > y0:
                    self._expand_gpu_dirty(x0, y0, x1, y1)
                    yy, xx = np.mgrid[y0:y1, x0:x1]
                    dist = np.sqrt((xx - px) ** 2 + (yy - py) ** 2) / max(1.0, rad)
                    soft = np.clip(1.0 - dist, 0.0, 1.0).astype(np.float32)
                    pig_a = soft * cfg["strength"] * (0.28 + 0.55 * pres) * 0.72
                    wat_a = soft * cfg["wetness"] * (0.45 + 0.55 * pres)
                    wc_gpu.deposit(x0, y0, x1, y1, cfg["color"], pig_a, wat_a)
            else:
                ok, roi = wc_gpu.stamp_dab(
                    btype, px, py, rad,
                    pressure=pres, tilt_xy=tilt_xy, tx=tang_xy[0], ty=tang_xy[1],
                    hardness=cfg["hardness"], strength=cfg["strength"],
                    wetness=cfg["wetness"], grain=cfg["grain"],
                    color=cfg["color"], paper_type=cfg["paper_type"],
                )
                if ok and roi is not None:
                    self._expand_gpu_dirty(*roi)
                if btype == "ERASER" and wc_gpu.is_wet():
                    pad = int(math.ceil(rad)) + 2
                    x0 = max(0, int(math.floor(px - pad)))
                    x1 = min(wc_gpu.w, int(math.ceil(px + pad)) + 1)
                    y0 = max(0, int(math.floor(py - pad)))
                    y1 = min(wc_gpu.h, int(math.ceil(py + pad)) + 1)
                    if x1 > x0 and y1 > y0:
                        self._expand_gpu_dirty(x0, y0, x1, y1)
                        yy, xx = np.mgrid[y0:y1, x0:x1]
                        dist = np.sqrt((xx - px) ** 2 + (yy - py) ** 2) / max(1.0, rad)
                        er = np.clip(1.0 - dist, 0.0, 1.0).astype(np.float32) * cfg["strength"]
                        wc_gpu.lift(x0, y0, x1, y1, er)

        def _screen_to_layer_px(self, mx, my, lyr, buf_w, buf_h):
            crect = _canvas_screen_rect()
            u_c, v_c = _screen_to_uv(mx, my, crect)
            u0, v0, u1, v1 = lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
            ua, ub = min(u0, u1), max(u0, u1)
            va, vb = min(v0, v1), max(v0, v1)
            lu = (u_c - ua) / max(1e-5, ub - ua)
            lv = (v_c - va) / max(1e-5, vb - va)
            return (lu * buf_w, lv * buf_h)

        def _screen_to_mask_px(self, mx, my, lyr):
            m2d = _ensure_layer_mask_array(lyr)
            mh, mw = m2d.shape[:2]
            return self._screen_to_layer_px(mx, my, lyr, mw, mh)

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

        def _apply_box_resize(self, base_uv, du, dv, clamp_01=True, keep_aspect=False, from_center=False):
            u0, v0, u1, v1 = base_uv
            ua, ub = min(u0, u1), max(u0, u1)
            va, vb = min(v0, v1), max(v0, v1)
            bw = max(1e-4, ub - ua)
            bh = max(1e-4, vb - va)
            h = self._handle
            is_corner = h in ("TL", "TR", "BL", "BR")

            if keep_aspect and is_corner:
                sx_dir = -1.0 if "L" in h else 1.0
                sy_dir = -1.0 if "B" in h else 1.0
                mult = 2.0 if from_center else 1.0
                fx = (bw + sx_dir * du * mult) / bw
                fy = (bh + sy_dir * dv * mult) / bh
                scale = fx if abs(fx - 1.0) >= abs(fy - 1.0) else fy
                min_s = max(4.0 / max(1.0, STATE.canvas_w * bw), 4.0 / max(1.0, STATE.canvas_h * bh))
                scale = max(min_s, scale)
                nw = bw * scale
                nh = bh * scale
                if from_center:
                    cx, cy = (ua + ub) * 0.5, (va + vb) * 0.5
                    nu0, nu1 = cx - nw * 0.5, cx + nw * 0.5
                    nv0, nv1 = cy - nh * 0.5, cy + nh * 0.5
                else:
                    nu0, nu1 = (ub - nw, ub) if "L" in h else (ua, ua + nw)
                    nv0, nv1 = (vb - nh, vb) if "B" in h else (va, va + nh)
            else:
                nu0, nu1, nv0, nv1 = ua, ub, va, vb
                if from_center:
                    if "L" in h:
                        nu0 += du
                        nu1 -= du
                    if "R" in h:
                        nu1 += du
                        nu0 -= du
                    if "B" in h:
                        nv0 += dv
                        nv1 -= dv
                    if "T" in h:
                        nv1 += dv
                        nv0 -= dv
                else:
                    if "L" in h:
                        nu0 += du
                    if "R" in h:
                        nu1 += du
                    if "B" in h:
                        nv0 += dv
                    if "T" in h:
                        nv1 += dv

            ra, rb = min(nu0, nu1), max(nu0, nu1)
            va_out, vb_out = min(nv0, nv1), max(nv0, nv1)
            if clamp_01:
                ra, rb = _clamp01(ra), _clamp01(rb)
                va_out, vb_out = _clamp01(va_out), _clamp01(vb_out)
            return [ra, va_out, rb, vb_out]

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
                    elif pk == "submit_active_frame":
                        bpy.ops.dumb_ir.submit_refine("EXEC_DEFAULT")
                    elif pk == "delete_active_frame":
                        bpy.ops.dumb_ir.layer_action("EXEC_DEFAULT", action="DEL")
                    elif pk == "job_pick_file":
                        bpy.ops.dumb_ir.pick_job_output("INVOKE_DEFAULT", job_id=pd.get("job_id", ""))
                    elif pk == "layer_add":
                        bpy.ops.dumb_ir.add_image_layer("INVOKE_DEFAULT")
                    elif pk == "layer_blend":
                        bpy.ops.wm.call_menu(name="DUMB_IR_MT_blend_modes")
                    return {"FINISHED"}
                return {"RUNNING_MODAL"}

            if event.type in ("LEFTMOUSE", "MIDDLEMOUSE") and event.value == "RELEASE":
                if self._drag_mode == "PAINT_STROKE":
                    stroke = getattr(self, "_paint_stroke", None)
                    dirty = stroke.end() if stroke is not None else None
                    self._paint_stroke = None
                    lid = getattr(self, "_paint_layer_id", "")
                    _idx, act = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    before_tiles = getattr(self, "_paint_before_tiles", None)
                    self._paint_before_tiles = None
                    wc_gpu = getattr(self, "_paint_gpu", None)
                    self._paint_gpu = None
                    if act is not None and wc_gpu is not None:
                        gpu_dirty = getattr(self, "_gpu_dirty_bbox", None)
                        self._gpu_dirty_bbox = None
                        full_arr = wc_gpu.readback_rgba()
                        sbuf = _ensure_layer_paint_array(act)
                        if full_arr is not None and not wc_gpu.is_wet():
                            sbuf.from_full_rgba(full_arr)
                        if gpu_dirty is not None and before_tiles is not None:
                            dx0 = max(0, int(gpu_dirty[0]))
                            dy0 = max(0, int(gpu_dirty[1]))
                            dx1 = min(sbuf.w, int(gpu_dirty[2]))
                            dy1 = min(sbuf.h, int(gpu_dirty[3]))
                            if dx1 > dx0 and dy1 > dy0:
                                tmp_before = dumb_paint.SparseTileBuffer(sbuf.w, sbuf.h)
                                tmp_before.tiles = before_tiles
                                after_roi = (
                                    full_arr[dy0:dy1, dx0:dx1].copy()
                                    if full_arr is not None
                                    else sbuf.get_region(dx0, dy0, dx1, dy1)
                                )
                                STATE.paint_undo.append({
                                    "type": "PAINT",
                                    "layer_id": lid,
                                    "bbox": (dx0, dy0, dx1, dy1),
                                    "before": tmp_before.get_region(dx0, dy0, dx1, dy1),
                                    "after": after_roi,
                                })
                                if len(STATE.paint_undo) > 30:
                                    STATE.paint_undo.pop(0)
                                STATE.paint_redo.clear()
                        if wc_gpu.is_wet():
                            _ensure_wet_sim_timer()
                        else:
                            _sync_paint_to_bpy_image(act)
                            _save_state_to_scene(context.scene)
                            if STATE.auto_sync_comp:
                                sync_compositor_graph(context.scene, STATE)
                    elif act is not None:
                        sbuf = _ensure_layer_paint_array(act)
                        if dirty is not None and before_tiles is not None:
                            dx0, dy0, dx1, dy1 = dirty
                            dx0 = max(0, dx0); dy0 = max(0, dy0)
                            dx1 = min(sbuf.w, dx1); dy1 = min(sbuf.h, dy1)
                            if dx1 > dx0 and dy1 > dy0:
                                tmp_before = dumb_paint.SparseTileBuffer(sbuf.w, sbuf.h)
                                tmp_before.tiles = before_tiles
                                STATE.paint_undo.append({
                                    "type": "PAINT",
                                    "layer_id": lid,
                                    "bbox": (dx0, dy0, dx1, dy1),
                                    "before": tmp_before.get_region(dx0, dy0, dx1, dy1),
                                    "after": sbuf.get_region(dx0, dy0, dx1, dy1),
                                })
                                if len(STATE.paint_undo) > 30:
                                    STATE.paint_undo.pop(0)
                                STATE.paint_redo.clear()
                        wc = STATE.wet_canvases.get(lid)
                        if wc is not None and wc.is_wet():
                            _ensure_wet_sim_timer()
                        else:
                            _sync_paint_to_bpy_image(act)
                            _save_state_to_scene(context.scene)
                            if STATE.auto_sync_comp:
                                sync_compositor_graph(context.scene, STATE)
                    region.tag_redraw()
                    return {"FINISHED"}
                if self._drag_mode == "MASK_PAINT":
                    base_m = getattr(self, "_stroke_base_mask", None)
                    self._stroke_base_mask = None
                    self._stroke_accum = None
                    act = STATE.get_active_layer()
                    if act is not None and act.get("kind") != "BASE":
                        if base_m is not None and act.get("id") in STATE.mask_arrays:
                            STATE.paint_undo.append({
                                "type": "MASK",
                                "layer_id": act["id"],
                                "before": base_m.copy(),
                                "after": STATE.mask_arrays[act["id"]].copy(),
                            })
                            if len(STATE.paint_undo) > 30:
                                STATE.paint_undo.pop(0)
                            STATE.paint_redo.clear()
                        _sync_mask_to_bpy_image(act)
                        _save_state_to_scene(context.scene)
                        if STATE.auto_sync_comp:
                            sync_compositor_graph(context.scene, STATE)
                if self._drag_mode == "REFINE_DRAW":
                    dlid = getattr(self, "_drawing_layer_id", "")
                    d_idx, d_lyr = STATE.get_layer_by_id(dlid) if dlid else (-1, None)
                    if d_lyr is not None:
                        ru0, rv0, ru1, rv1 = d_lyr.get("bbox_uv", [0.0, 0.0, 0.0, 0.0])
                        if abs(ru1 - ru0) * STATE.canvas_w < 8 or abs(rv1 - rv0) * STATE.canvas_h < 8:
                            STATE.layers.pop(d_idx)
                            prev_idx = getattr(self, "_prev_active_idx", 0)
                            STATE.active_layer_idx = max(0, min(prev_idx, len(STATE.layers) - 1))
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)
                if self._drag_mode in ("slider_opacity", "slider_feather", "XFORM_MOVE", "XFORM_RESIZE"):
                    act = STATE.get_active_layer()
                    if act is not None and self._drag_mode in ("XFORM_MOVE", "XFORM_RESIZE") and hasattr(self, "_start_uv"):
                        STATE.paint_undo.append({
                            "type": "BBOX",
                            "layer_id": act.get("id", ""),
                            "before": list(self._start_uv),
                            "after": list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])),
                        })
                        if len(STATE.paint_undo) > 30:
                            STATE.paint_undo.pop(0)
                        STATE.paint_redo.clear()
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)
                    if self._drag_mode in ("XFORM_MOVE", "XFORM_RESIZE") and _is_refine_frame(act):
                        pass
                    elif STATE.auto_sync_comp:
                        sync_compositor_graph(context.scene, STATE)
                region.tag_redraw()
                return {"FINISHED"}

            if event.type == "MOUSEMOVE":
                STATE.cursor_screen = (mx, my)
                if self._drag_mode == "PAN":
                    STATE.pan_x = self._start_pan[0] + (mx - self._start_mx)
                    STATE.pan_y = self._start_pan[1] + (my - self._start_my)
                elif self._drag_mode == "PAINT_STROKE":
                    lid = getattr(self, "_paint_layer_id", "")
                    _idx, act = STATE.get_layer_by_id(lid) if lid else (-1, None)
                    wc_gpu = getattr(self, "_paint_gpu", None)
                    stroke = getattr(self, "_paint_stroke", None)
                    if act is not None and wc_gpu is not None:
                        px, py = self._screen_to_layer_px(mx, my, act, wc_gpu.w, wc_gpu.h)
                        cfg = self._gpu_cfg
                        lx, ly = self._gpu_last
                        dx, dy = px - lx, py - ly
                        dist = math.hypot(dx, dy)
                        step = max(1.2, cfg["radius"] * 0.25)
                        if dist >= step * 0.5:
                            pres = getattr(event, "pressure", 1.0)
                            if pres <= 0.0:
                                pres = 1.0
                            tilt = getattr(event, "tilt", (0.0, 0.0))
                            tang = (dx / max(1e-5, dist), dy / max(1e-5, dist))
                            n_steps = max(1, int(dist / step))
                            for i in range(1, n_steps + 1):
                                t = i / float(n_steps)
                                self._gpu_stamp_or_deposit(
                                    wc_gpu, lx + dx * t, ly + dy * t, pres, (tilt[0], tilt[1]), tang, cfg
                                )
                            self._gpu_last = (px, py)
                    elif act is not None and stroke is not None:
                        sbuf = _ensure_layer_paint_array(act)
                        px, py = self._screen_to_layer_px(mx, my, act, sbuf.w, sbuf.h)
                        pres = getattr(event, "pressure", 1.0)
                        if pres <= 0.0:
                            pres = 1.0
                        tilt = getattr(event, "tilt", (0.0, 0.0))
                        dirty, _roi = stroke.move(px, py, pressure=pres, tilt_xy=(tilt[0], tilt[1]))
                        if dirty:
                            _refresh_paint_texture(act, dirty_tiles=stroke.get_dirty_tiles())
                            stroke.clear_dirty_tiles()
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
                        dlid = getattr(self, "_drawing_layer_id", "")
                        _d_idx, d_lyr = STATE.get_layer_by_id(dlid) if dlid else (-1, None)
                        if d_lyr is not None:
                            u0, v0 = self._start_uv[0], self._start_uv[1]
                            cu, cv = _clamp01(cu), _clamp01(cv)
                            d_lyr["bbox_uv"] = [min(u0, cu), min(v0, cv), max(u0, cu), max(v0, cv)]
                    elif self._drag_mode == "XFORM_MOVE":
                        act = STATE.get_active_layer()
                        if act is not None:
                            u0, v0, u1, v1 = self._start_uv
                            if event.shift:
                                if abs(du) >= abs(dv):
                                    dv = 0.0
                                else:
                                    du = 0.0
                            if _is_refine_frame(act):
                                bw, bh = u1 - u0, v1 - v0
                                nu0 = max(0.0, min(1.0 - bw, u0 + du))
                                nv0 = max(0.0, min(1.0 - bh, v0 + dv))
                                act["bbox_uv"] = [nu0, nv0, nu0 + bw, nv0 + bh]
                            else:
                                act["bbox_uv"] = [u0 + du, v0 + dv, u1 + du, v1 + dv]
                    elif self._drag_mode == "XFORM_RESIZE":
                        act = STATE.get_active_layer()
                        if act is not None:
                            is_frame = _is_refine_frame(act)
                            lock_aspect = getattr(getattr(context.scene, "dumb_ir", None), "transform_lock_aspect", True)
                            keep_aspect = bool(event.shift) if is_frame else (bool(lock_aspect) != bool(event.shift))
                            act["bbox_uv"] = self._apply_box_resize(
                                self._start_uv,
                                du,
                                dv,
                                clamp_01=is_frame,
                                keep_aspect=keep_aspect,
                                from_center=bool(event.alt),
                            )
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
            elif act == "TOOL_PAINT":
                STATE.tool = TOOL_PAINT
            elif act == "TOOL_MASK_PAINT":
                STATE.tool = TOOL_MASK_PAINT
            elif act == "FLIP_BRUSH":
                STATE.brush_erase = not STATE.brush_erase
            elif act in ("BRACKET_LEFT", "BRACKET_RIGHT"):
                delta = -1 if act == "BRACKET_LEFT" else 1
                if STATE.tool == TOOL_MASK_PAINT:
                    STATE.brush_radius = max(5.0, min(250.0, STATE.brush_radius + delta * 8.0))
                elif STATE.tool == TOOL_PAINT:
                    STATE.paint_radius = max(2.0, min(250.0, STATE.paint_radius + delta * 6.0))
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
            elif act == "PAINT_UNDO":
                if not _perform_undo_redo(context.scene, redo=False):
                    return {"PASS_THROUGH"}
            elif act == "PAINT_REDO":
                if not _perform_undo_redo(context.scene, redo=True):
                    return {"PASS_THROUGH"}
            elif act == "FIT":
                STATE.need_fit = True
            elif act == "BEFORE_AFTER":
                STATE.before_after = not STATE.before_after
            elif act == "TOGGLE_OVERLAYS":
                STATE.show_overlays = not STATE.show_overlays
            elif act == "TOGGLE_MASKS":
                STATE.show_masks = not STATE.show_masks
                if not STATE.show_masks:
                    STATE.mask_overlay_textures.clear()
            elif act == "CLEAR_BOX":
                cur = STATE.get_active_layer()
                if _is_refine_frame(cur) and 1 <= STATE.active_layer_idx < len(STATE.layers):
                    STATE.layers.pop(STATE.active_layer_idx)
                    STATE.active_layer_idx = min(STATE.active_layer_idx, len(STATE.layers) - 1)
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)
            context.region.tag_redraw()
            return {"FINISHED"}

    class DUMB_IR_OT_brush_radial(bpy.types.Operator):
        bl_idname = "dumb_ir.brush_radial"
        bl_label = "Radial Brush Control"
        bl_options = {"INTERNAL"}

        mode: StringProperty(default="RADIUS")

        def invoke(self, context, event):
            if not is_ours(context):
                return {"PASS_THROUGH"}
            if STATE.tool not in (TOOL_MASK_PAINT, TOOL_PAINT):
                if self.mode == "RADIUS":
                    STATE.need_fit = True
                    context.region.tag_redraw()
                    return {"FINISHED"}
                return {"PASS_THROUGH"}

            mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
            self._key_type = event.type
            self._moved = False
            self._start_mx = mx
            self._start_my = my
            is_p = (STATE.tool == TOOL_PAINT)
            cur_rad = STATE.paint_radius if is_p else STATE.brush_radius
            cur_str = STATE.paint_strength if is_p else STATE.brush_strength
            cur_hard = STATE.paint_hardness if is_p else STATE.brush_hardness

            if self.mode == "RADIUS":
                self._start_val = cur_rad
                r_scr = max(5.0, cur_rad * STATE.zoom)
                self._vis_r = 0.0
                self._center = (mx - r_scr, my)
            elif self.mode == "STRENGTH":
                self._start_val = cur_str
                vis_r = max(56.0, min(140.0, cur_rad * STATE.zoom))
                self._vis_r = vis_r
                self._center = (mx - vis_r * cur_str, my)
            else:
                self._start_val = cur_hard
                vis_r = max(56.0, min(140.0, cur_rad * STATE.zoom))
                self._vis_r = vis_r
                self._center = (mx - vis_r * cur_hard, my)

            STATE.radial_brush = {
                "mode": self.mode,
                "center": self._center,
                "vis_radius": self._vis_r,
            }
            context.window_manager.modal_handler_add(self)
            context.region.tag_redraw()
            return {"RUNNING_MODAL"}

        def modal(self, context, event):
            is_p = (STATE.tool == TOOL_PAINT)
            if event.type == "MOUSEMOVE":
                mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
                if math.hypot(mx - self._start_mx, my - self._start_my) > 3.0:
                    self._moved = True
                dist = math.hypot(mx - self._center[0], my - self._center[1])
                if self.mode == "RADIUS":
                    val = round(max(2.0 if is_p else 5.0, min(250.0, dist / max(0.05, STATE.zoom))), 1)
                    if is_p:
                        STATE.paint_radius = val
                    else:
                        STATE.brush_radius = val
                elif self.mode == "STRENGTH":
                    val = round(max(0.05, min(1.0, dist / max(1.0, self._vis_r))), 2)
                    if is_p:
                        STATE.paint_strength = val
                    else:
                        STATE.brush_strength = val
                else:
                    val = round(max(0.0, min(1.0, dist / max(1.0, self._vis_r))), 2)
                    if is_p:
                        STATE.paint_hardness = val
                    else:
                        STATE.brush_hardness = val
                context.region.tag_redraw()
                return {"RUNNING_MODAL"}

            if (event.type == "LEFTMOUSE" and event.value == "PRESS") or (
                event.type == self._key_type and event.value == "RELEASE" and self._moved
            ):
                STATE.radial_brush = None
                _sync_state_to_ui_props(context.scene)
                _tag_redraw_all()
                return {"FINISHED"}

            if event.type in ("RIGHTMOUSE", "ESC") and event.value == "PRESS":
                if self.mode == "RADIUS":
                    if is_p:
                        STATE.paint_radius = self._start_val
                    else:
                        STATE.brush_radius = self._start_val
                elif self.mode == "STRENGTH":
                    if is_p:
                        STATE.paint_strength = self._start_val
                    else:
                        STATE.brush_strength = self._start_val
                else:
                    if is_p:
                        STATE.paint_hardness = self._start_val
                    else:
                        STATE.brush_hardness = self._start_val
                STATE.radial_brush = None
                _sync_state_to_ui_props(context.scene)
                _tag_redraw_all()
                return {"CANCELLED"}

            return {"RUNNING_MODAL"}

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
            _sync_state_to_ui_props(context.scene)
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

    class DUMB_IR_OT_save_psd(bpy.types.Operator, ExportHelper):
        bl_idname = "dumb_ir.save_psd"
        bl_label = "Save Layered PSD"
        bl_description = "Save all layers, blend modes, opacity, visibility, and masks as a layered .psd file"

        filename_ext = ".psd"
        filter_glob: StringProperty(default="*.psd", options={"HIDDEN"})

        def execute(self, context):
            if not STATE.has_canvas():
                self.report({"ERROR"}, "No base image loaded.")
                return {"CANCELLED"}
            try:
                save_layered_psd(STATE, context.scene, self.filepath)
                self.report({"INFO"}, f"Saved layered PSD to {self.filepath}")
                return {"FINISHED"}
            except Exception as exc:
                self.report({"ERROR"}, f"PSD save failed: {exc}")
                return {"CANCELLED"}

    class DUMB_IR_OT_locate_outputs(bpy.types.Operator):
        bl_idname = "dumb_ir.locate_outputs"
        bl_label = "Scan Output Folder & Load Files"
        bl_description = "Scan pending jobs' output folders and load finished results into their layers"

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
                    pending_confirm=True,
                    refine_stage="REVIEW",
                    home_bbox_uv=job.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]),
                )
                STATE.layers.append(lyr)
                STATE.active_layer_idx = len(STATE.layers) - 1
                job["layer_id"] = lyr["id"]
            else:
                lyr["variants"] = found
                lyr["active_variant"] = len(found) - 1
                lyr["filepath"] = abs_p
                if lyr.get("refine_stage") == "GENERATING":
                    lyr["refine_stage"] = "REVIEW"
                    lyr["pending_confirm"] = True
                if not lyr.get("home_bbox_uv"):
                    lyr["home_bbox_uv"] = list(lyr.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))

            _save_state_to_scene(context.scene)
            _sync_state_to_ui_props(context.scene)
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

    class DUMB_IR_OT_create_pbr_material(bpy.types.Operator):
        bl_idname = "dumb_ir.create_pbr_material"
        bl_label = "Build / Assign PBR Material"
        bl_description = "Build a Blender Principled BSDF material from the layer's PBR maps and optionally assign it to the active object"

        assign_to_active: bpy.props.BoolProperty(default=False)

        def execute(self, context):
            act = STATE.get_active_layer()
            if act is None:
                self.report({"ERROR"}, "No active layer.")
                return {"CANCELLED"}
            pbr_sets = act.get("pbr_sets") or []
            vi = max(0, int(act.get("active_variant", 0)))
            if pbr_sets and vi < len(pbr_sets):
                pbr_maps = pbr_sets[vi]
            else:
                pbr_maps = act.get("pbr_maps") or _extract_pbr_maps(act.get("variants") or [])
            if not pbr_maps:
                self.report({"ERROR"}, "No PBR maps found on the active layer.")
                return {"CANCELLED"}
            mat_names = act.get("pbr_material_names") or []
            if mat_names and vi < len(mat_names):
                mat_name = mat_names[vi]
            else:
                mat_name = act.get("pbr_material_name") or act.get("filename_prefix") or act.get("name") or "Tatami_PBR"
            mat = create_or_update_pbr_material(mat_name, pbr_maps)
            if mat is None:
                self.report({"ERROR"}, "Failed to create PBR material.")
                return {"CANCELLED"}
            act["pbr_material_name"] = mat.name
            act["pbr_maps"] = pbr_maps
            if self.assign_to_active:
                obj = getattr(context, "active_object", None)
                if obj is not None and hasattr(obj, "data") and hasattr(obj.data, "materials"):
                    if len(obj.data.materials) == 0:
                        obj.data.materials.append(mat)
                    else:
                        obj.active_material = mat
                    self.report({"INFO"}, f"Assigned '{mat.name}' to '{obj.name}' ({len(pbr_maps)} maps)")
                else:
                    self.report({"INFO"}, f"Built material '{mat.name}' (select a mesh object to assign)")
            else:
                self.report({"INFO"}, f"Built material '{mat.name}' ({len(pbr_maps)} maps)")
            _save_state_to_scene(context.scene)
            return {"FINISHED"}

    class DUMB_IR_OT_submit_refine(bpy.types.Operator):
        bl_idname = "dumb_ir.submit_refine"
        bl_label = "Refine Active Frame"
        bl_description = "Crop the active Refine Frame and send to ComfyUI (Direct Server or Deadline Farm)"

        def execute(self, context):
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return {"CANCELLED"}

            _refresh_preset_cache()
            _prune_unused_textures()
            preset_id = ir_p.submit_preset
            preset = _PRESET_OBJECTS.get(preset_id)
            if not preset:
                self.report({"ERROR"}, "No valid ComfyUI preset selected.")
                return {"CANCELLED"}

            needs_source_image = bool(preset.get("source_image"))
            act = STATE.get_active_layer()
            has_frame = _is_refine_frame(act)
            is_base_selected = bool(act is not None and act.get("kind") == "BASE")
            if needs_source_image:
                if not STATE.has_canvas():
                    self.report({"ERROR"}, "Open a base image first.")
                    return {"CANCELLED"}
                if not has_frame and not is_base_selected:
                    self.report({"ERROR"}, "Select the Background layer or an empty Refine Frame layer first.")
                    return {"CANCELLED"}

            backend = ir_p.submit_backend
            comfy_url = ir_p.comfy_url
            prompt_text = ir_p.submit_prompt
            ref_image_path = ir_p.submit_ref_image_path
            match_crop_size = bool(ir_p.submit_match_crop_size)
            megapixels = float(ir_p.submit_megapixels)
            steps = int(ir_p.submit_steps)
            cfg = float(ir_p.submit_cfg)
            enable_pe = bool(ir_p.submit_enable_pe)
            feather = float(ir_p.submit_feather)
            raw_out_dir = (ir_p.submit_output_dir or "").strip()
            direct_outputs = max(1, int(ir_p.submit_direct_outputs))
            num_tasks = max(1, int(ir_p.submit_num_tasks))
            batch_size = max(1, int(ir_p.submit_batch_size))
            seed_mode = ir_p.submit_seed_mode
            base_seed = int(ir_p.submit_base_seed)
            deadline_pool = ir_p.submit_deadline_pool
            job_priority = int(ir_p.submit_job_priority)

            if backend == "COMFY_DIRECT":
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

            if has_frame and STATE.has_canvas():
                bbox_uv = list(act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]))
                px0, py0, px1, py1 = uv_to_pixel_bbox(bbox_uv, STATE.canvas_w, STATE.canvas_h)
            else:
                bbox_uv = [0.0, 0.0, 1.0, 1.0]
                px0, py0, px1, py1 = 0, 0, max(1, STATE.canvas_w or 1024), max(1, STATE.canvas_h or 1024)
            stamp = datetime.datetime.now().strftime("%H%M%S")
            prefix = (ir_p.submit_filename_prefix or f"refine_{stamp}").strip()
            is_pbr = bool(preset.get("is_pbr_material"))

            try:
                with open(preset["workflow_path"], "r", encoding="utf-8") as f:
                    wf_data = json.load(f)

                seed_targets = [
                    [str(s["node_id"]), s["input_name"]]
                    for s in (preset.get("seeds") or [])
                    if s.get("node_id") and s.get("input_name")
                ]
                outputs_map = preset.get("outputs_map") or {}
                out_spec = preset.get("output") or {}
                enabled_pbr_roles = None
                if isinstance(outputs_map, dict) and outputs_map:
                    enabled_pbr_roles = {
                        role for role in outputs_map
                        if bool(getattr(ir_p, f"pbr_map_{role}", True))
                    }
                    if not enabled_pbr_roles:
                        self.report({"ERROR"}, "Enable at least one PBR map (Color, Rough, AO, Height, or Normal).")
                        return {"CANCELLED"}
                    out_node_ids = [
                        str(v["node_id"])
                        for role, v in outputs_map.items()
                        if role in enabled_pbr_roles and isinstance(v, dict) and v.get("node_id")
                    ] or None
                else:
                    out_node_ids = [str(out_spec["node_id"])] if out_spec.get("node_id") else None
                res_px = int(getattr(ir_p, "submit_resolution", "1024") or 1024)

                crop_arr = None
                if needs_source_image:
                    max_flat_idx = STATE.active_layer_idx if is_base_selected else max(0, STATE.active_layer_idx - 1)
                    canvas_arr = flatten_canvas_rgba(STATE, context.scene, max_layer_index=max_flat_idx)
                    crop_arr = canvas_arr[py0:py1, px0:px1, :]

                def _lock_active_frame():
                    if not has_frame or act is None:
                        return
                    act["home_bbox_uv"] = list(bbox_uv)
                    act["refine_stage"] = "GENERATING"
                    act["feather"] = feather
                    act["prompt"] = prompt_text
                    act["filename_prefix"] = prefix
                    act["output_dir"] = out_dir
                    act["is_pbr_material"] = is_pbr
                    if act.get("name", "").startswith("Refine Frame"):
                        short_p = (prompt_text or ("PBR Material" if is_pbr else "Refine")).strip()
                        if len(short_p) > 22:
                            short_p = short_p[:19] + "..."
                        act["name"] = f"Refine: {short_p}"

                if backend == "COMFY_DIRECT":
                    ok, msg = comfy_test_connection(comfy_url, timeout=4)
                    if not ok:
                        self.report({"ERROR"}, f"Cannot reach ComfyUI at {comfy_url}: {msg}")
                        return {"CANCELLED"}

                    tmp_dir = tempfile.mkdtemp(prefix="ir_direct_")
                    staged_images = []
                    crop_name = ""
                    if crop_arr is not None:
                        crop_png = os.path.join(tmp_dir, f"pic1_{prefix}.png")
                        _save_numpy_rgba_to_png(crop_arr, crop_png, scene=context.scene)
                        staged_images.append(crop_png)
                        crop_name = os.path.basename(crop_png)
                    ref_filenames = []
                    if ref_image_path and ref_image_path.strip():
                        abs_ref = os.path.normpath(bpy.path.abspath(ref_image_path))
                        if not os.path.isfile(abs_ref):
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            raise ValueError(f"Reference image not found: {ref_image_path}")
                        ref_dest = os.path.join(tmp_dir, f"pic2_{os.path.basename(abs_ref)}")
                        shutil.copy2(abs_ref, ref_dest)
                        staged_images.append(ref_dest)
                        ref_filenames.append(os.path.basename(ref_dest))

                    is_in_wf_batch = bool(preset.get("prompt_batch"))
                    eff_mp = crop_megapixels(px1 - px0, py1 - py0) if match_crop_size else megapixels
                    api_wf = build_patched_api_workflow(
                        wf_data=wf_data,
                        preset=preset,
                        prompt_text=prompt_text,
                        source_image_filename=crop_name,
                        ref_image_filenames=ref_filenames,
                        filename_prefix=prefix,
                        extra_param_values={
                            "megapixels": eff_mp,
                            "enable_pe": enable_pe,
                            "steps": steps,
                            "cfg": cfg,
                            "width": res_px,
                            "height": res_px,
                        },
                        batch_count=direct_outputs if is_in_wf_batch else None,
                    )
                    if enabled_pbr_roles is not None and isinstance(outputs_map, dict):
                        for role, spec in outputs_map.items():
                            if role not in enabled_pbr_roles and isinstance(spec, dict) and spec.get("node_id"):
                                api_wf.pop(str(spec["node_id"]), None)

                    _lock_active_frame()
                    jid = uuid.uuid4().hex[:10]
                    job_rec = {
                        "id": jid,
                        "job_id": f"direct_{jid}",
                        "output_dir": out_dir,
                        "filename_prefix": prefix,
                        "bbox_uv": bbox_uv,
                        "bbox_px": [px0, py0, px1, py1],
                        "canvas_size": [STATE.canvas_w, STATE.canvas_h],
                        "feather": feather,
                        "prompt": prompt_text,
                        "expected_count": direct_outputs,
                        "submitted_at": time.time(),
                        "layer_id": act["id"] if (has_frame and act is not None) else "",
                        "found_files": [],
                        "is_active_direct": True,
                        "is_pbr_material": is_pbr,
                        "status_text": "Queued...",
                        "progress": 0.0,
                    }
                    STATE.pending_jobs.append(job_rec)
                    STATE.status_msg = f"Direct ComfyUI: {prefix} ({direct_outputs} output(s))"
                    _save_comfy_user_prefs(
                        raw_out_dir, deadline_pool, job_priority,
                        backend=backend, comfy_url=comfy_url,
                        direct_outputs=direct_outputs, match_crop_size=match_crop_size,
                    )
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)

                    worker_spec = {
                        "id": jid,
                        "server_url": comfy_url,
                        "api_prompt": api_wf,
                        "output_dir": out_dir,
                        "num_outputs": 1 if is_in_wf_batch else direct_outputs,
                        "seed_mode": seed_mode,
                        "base_seed": base_seed,
                        "seed_targets": seed_targets,
                        "filename_prefix": prefix,
                        "output_node_ids": out_node_ids,
                        "staged_files": staged_images,
                        "temp_dir": tmp_dir,
                    }
                    _enqueue_direct_job(worker_spec)
                    _ensure_direct_worker_timer()
                    _tag_redraw_all()
                    self.report({"INFO"}, f"Sent '{prefix}' ({direct_outputs} output(s)) to ComfyUI at {comfy_url}")
                    return {"FINISHED"}

                # --- Deadline Farm Backend ---
                deadline_cmd = _get_deadline_path()
                if not deadline_cmd:
                    self.report({"ERROR"}, "Deadline Command Path not configured in DumbTools Preferences.")
                    return {"CANCELLED"}

                with tempfile.TemporaryDirectory(prefix="ir_comfy_") as tmp_dir:
                    staged_images = []
                    crop_name = ""
                    if crop_arr is not None:
                        crop_png = os.path.join(tmp_dir, f"pic1_{prefix}.png")
                        _save_numpy_rgba_to_png(crop_arr, crop_png, scene=context.scene)
                        staged_images.append(crop_png)
                        crop_name = os.path.basename(crop_png)
                    ref_filenames = []
                    if ref_image_path and ref_image_path.strip():
                        abs_ref = os.path.normpath(bpy.path.abspath(ref_image_path))
                        if not os.path.isfile(abs_ref):
                            raise ValueError(f"Reference image not found: {ref_image_path}")
                        ref_dest = os.path.join(tmp_dir, f"pic2_{os.path.basename(abs_ref)}")
                        shutil.copy2(abs_ref, ref_dest)
                        staged_images.append(ref_dest)
                        ref_filenames.append(os.path.basename(ref_dest))

                    is_in_wf_batch = bool(preset.get("prompt_batch"))
                    total_outputs = num_tasks * batch_size
                    eff_mp = crop_megapixels(px1 - px0, py1 - py0) if match_crop_size else megapixels

                    api_wf = build_patched_api_workflow(
                        wf_data=wf_data,
                        preset=preset,
                        prompt_text=prompt_text,
                        source_image_filename=crop_name,
                        ref_image_filenames=ref_filenames,
                        filename_prefix=prefix,
                        extra_param_values={
                            "megapixels": eff_mp,
                            "enable_pe": enable_pe,
                            "steps": steps,
                            "cfg": cfg,
                            "width": res_px,
                            "height": res_px,
                        },
                        batch_count=batch_size if is_in_wf_batch else None,
                    )
                    if enabled_pbr_roles is not None and isinstance(outputs_map, dict):
                        for role, spec in outputs_map.items():
                            if role not in enabled_pbr_roles and isinstance(spec, dict) and spec.get("node_id"):
                                api_wf.pop(str(spec["node_id"]), None)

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
                        f.write(f"Priority={job_priority}\n")
                        f.write(f"Pool={deadline_pool}\n")
                        f.write(f"OutputDirectory0={out_dir}\n")

                    out_node_ids_str = ",".join(out_node_ids) if out_node_ids else (str(out_spec.get("node_id", "")) if out_spec.get("node_id") else "")
                    with open(plugin_info_path, "w", encoding="utf-8") as f:
                        f.write("WorkflowFile=workflow_api.json\n")
                        f.write(f"OutputDirectory={out_dir}\n")
                        f.write(f"FilenamePrefix={prefix}\n")
                        f.write(f"SeedMode={seed_mode}\n")
                        f.write(f"BaseSeed={base_seed}\n")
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
                                "feather": feather,
                                "prompt": prompt_text,
                                "filename_prefix": prefix,
                            },
                            f,
                            indent=2,
                        )
                except Exception:
                    pass

                _lock_active_frame()
                STATE.pending_jobs.append({
                    "id": uuid.uuid4().hex[:10],
                    "job_id": job_id,
                    "output_dir": out_dir,
                    "filename_prefix": prefix,
                    "bbox_uv": bbox_uv,
                    "bbox_px": [px0, py0, px1, py1],
                    "canvas_size": [STATE.canvas_w, STATE.canvas_h],
                    "feather": feather,
                    "prompt": prompt_text,
                    "expected_count": total_outputs,
                    "submitted_at": time.time(),
                    "layer_id": act["id"],
                    "found_files": [],
                })
                STATE.status_msg = f"Submitted {prefix} ({total_outputs} outputs)"
                _save_comfy_user_prefs(
                    out_dir, deadline_pool, job_priority,
                    backend=backend, comfy_url=comfy_url, match_crop_size=match_crop_size,
                )
                _save_state_to_scene(context.scene)
                _sync_state_to_ui_props(context.scene)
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
    _SUBMIT_PREFS_LOADED = False

    def _sync_state_to_ui_props(scene=None):
        global _SYNCING_UI_PROPS, _SUBMIT_PREFS_LOADED
        sc = scene or getattr(bpy.context, "scene", None)
        if sc is None or not hasattr(sc, "dumb_ir"):
            return
        ir_p = sc.dumb_ir
        _SYNCING_UI_PROPS = True
        try:
            ir_p.layers.clear()
            for lyr in reversed(STATE.layers):
                item = ir_p.layers.add()
                item.layer_id = lyr.get("id", "")
                item.name = lyr.get("name", "Layer")
                item.kind = lyr.get("kind", "IMAGE")
                item.visible = bool(lyr.get("visible", True))
                item.pending_confirm = bool(lyr.get("pending_confirm", False))
                item.refine_stage = lyr.get("refine_stage", "")
                item.locked = _is_layer_transform_locked(lyr)
                vs = lyr.get("variants", [])
                if item.refine_stage == "FRAME":
                    item.variant_info = "Frame"
                elif item.refine_stage == "GENERATING":
                    lid = lyr.get("id", "")
                    job = next((j for j in STATE.pending_jobs if j.get("layer_id") == lid), None)
                    prog = float(job.get("progress", 0.0)) if job else 0.0
                    item.variant_info = f"{int(prog * 100)}%" if prog > 0.0 else "Generating..."
                elif item.kind == "REFINE" and len(vs) > 1:
                    vi = max(0, min(len(vs) - 1, int(lyr.get("active_variant", 0))))
                    item.variant_info = f"{vi + 1}/{len(vs)}"
                else:
                    item.variant_info = ""

            if STATE.layers:
                clamped_idx = max(0, min(len(STATE.layers) - 1, int(STATE.active_layer_idx)))
                ir_p.active_layer_index = (len(STATE.layers) - 1) - clamped_idx
                act = STATE.get_active_layer()
                if act is not None:
                    ir_p.active_blend_mode = act.get("blend_mode", "NORMAL")
                    ir_p.active_opacity = float(act.get("opacity", 1.0))
                    ir_p.active_feather = float(act.get("feather", 0.0))
                    if STATE.has_canvas():
                        u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                        ua, ub = min(u0, u1), max(u0, u1)
                        va, vb = min(v0, v1), max(v0, v1)
                        w_px = max(1.0, (ub - ua) * STATE.canvas_w)
                        h_px = max(1.0, (vb - va) * STATE.canvas_h)
                        ref_w, ref_h = _get_layer_ref_size_px(act, sc)
                        ir_p.transform_x = ua * STATE.canvas_w
                        ir_p.transform_y = va * STATE.canvas_h
                        ir_p.transform_w = w_px
                        ir_p.transform_h = h_px
                        ir_p.transform_scale_x = (w_px / max(1.0, ref_w)) * 100.0
                        ir_p.transform_scale_y = (h_px / max(1.0, ref_h)) * 100.0
            else:
                ir_p.active_layer_index = 0

            ir_p.brush_mode = "ERASE" if STATE.brush_erase else "REVEAL"
            ir_p.brush_radius = float(STATE.brush_radius)
            ir_p.brush_hardness = float(STATE.brush_hardness)
            ir_p.brush_strength = float(STATE.brush_strength)
            ir_p.paint_brush = STATE.paint_brush
            ir_p.paint_color = tuple(STATE.paint_color[:3])
            ir_p.paint_radius = float(STATE.paint_radius)
            ir_p.paint_hardness = float(STATE.paint_hardness)
            ir_p.paint_strength = float(STATE.paint_strength)
            ir_p.paint_wetness = float(STATE.paint_wetness)
            ir_p.paint_grain = float(STATE.paint_grain)
            ir_p.paint_smoothing = float(STATE.paint_smoothing)
            ir_p.paper_type = STATE.paper_type
            ir_p.use_gpu_paint = bool(STATE.use_gpu_paint)
            ir_p.before_after = bool(STATE.before_after)
            ir_p.auto_check_outputs = bool(STATE.auto_check_outputs)
            ir_p.auto_sync_comp = bool(STATE.auto_sync_comp)
            prefs = _load_comfy_user_prefs()
            if not _SUBMIT_PREFS_LOADED:
                if prefs.get("comfy_url"):
                    ir_p.comfy_url = prefs["comfy_url"]
                if prefs.get("backend") in ("COMFY_DIRECT", "DEADLINE"):
                    ir_p.submit_backend = prefs["backend"]
                if prefs.get("direct_outputs"):
                    ir_p.submit_direct_outputs = int(prefs["direct_outputs"])
                if "match_crop_size" in prefs:
                    ir_p.submit_match_crop_size = bool(prefs["match_crop_size"])
                if not ir_p.submit_output_dir and prefs.get("output_dir"):
                    ir_p.submit_output_dir = prefs["output_dir"]
                if prefs.get("priority"):
                    ir_p.submit_job_priority = int(prefs["priority"])
                pool = prefs.get("pool")
                if pool and pool in {x[0] for x in _get_pool_items(ir_p, bpy.context)}:
                    ir_p.submit_deadline_pool = pool
                _refresh_preset_cache()
                saved_preset = prefs.get("preset")
                if saved_preset and saved_preset in _PRESET_OBJECTS:
                    ir_p.submit_preset = saved_preset
                _sync_prompt_templates_to_scene(sc)
                _SUBMIT_PREFS_LOADED = True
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
        n = len(STATE.layers)
        if 0 <= self.active_layer_index < n:
            STATE.active_layer_idx = (n - 1) - int(self.active_layer_index)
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

    def _on_ui_paint_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        STATE.paint_brush = str(self.paint_brush)
        STATE.paint_color = (float(self.paint_color[0]), float(self.paint_color[1]), float(self.paint_color[2]))
        STATE.paint_radius = float(self.paint_radius)
        STATE.paint_hardness = float(self.paint_hardness)
        STATE.paint_strength = float(self.paint_strength)
        STATE.paint_wetness = float(self.paint_wetness)
        STATE.paint_grain = float(self.paint_grain)
        STATE.paint_smoothing = float(self.paint_smoothing)
        STATE.paper_type = str(self.paper_type)
        STATE.use_gpu_paint = bool(self.use_gpu_paint)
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

    def _get_layer_ref_size_px(lyr, scene=None):
        if lyr is None or not STATE.has_canvas():
            return (1.0, 1.0)
        home = lyr.get("home_bbox_uv")
        if home and len(home) == 4:
            return (
                max(1.0, abs(home[2] - home[0]) * STATE.canvas_w),
                max(1.0, abs(home[3] - home[1]) * STATE.canvas_h),
            )
        _tex, lw, lh = STATE.get_layer_texture(lyr, scene=scene)
        if lw > 0 and lh > 0:
            return (float(lw), float(lh))
        return (max(1.0, float(STATE.canvas_w)), max(1.0, float(STATE.canvas_h)))

    def _apply_transform_bbox(context, lyr, new_bbox_uv):
        ua, ub = min(new_bbox_uv[0], new_bbox_uv[2]), max(new_bbox_uv[0], new_bbox_uv[2])
        va, vb = min(new_bbox_uv[1], new_bbox_uv[3]), max(new_bbox_uv[1], new_bbox_uv[3])
        if _is_refine_frame(lyr):
            bw = min(1.0, max(1e-4, ub - ua))
            bh = min(1.0, max(1e-4, vb - va))
            ua = max(0.0, min(1.0 - bw, ua))
            va = max(0.0, min(1.0 - bh, va))
            ub, vb = ua + bw, va + bh
        lyr["bbox_uv"] = [ua, va, ub, vb]
        _save_state_to_scene(context.scene)
        _sync_state_to_ui_props(context.scene)
        if STATE.auto_sync_comp and not _is_refine_frame(lyr):
            sync_compositor_graph(context.scene, STATE)
        _tag_redraw_all()

    def _on_ui_transform_pos_changed(self, context):
        if _SYNCING_UI_PROPS or not STATE.has_canvas():
            return
        act = STATE.get_active_layer()
        if act is None or _is_layer_transform_locked(act):
            return
        u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
        bw = abs(u1 - u0)
        bh = abs(v1 - v0)
        nu0 = float(self.transform_x) / max(1.0, float(STATE.canvas_w))
        nv0 = float(self.transform_y) / max(1.0, float(STATE.canvas_h))
        _apply_transform_bbox(context, act, [nu0, nv0, nu0 + bw, nv0 + bh])

    def _on_ui_transform_size_changed(self, context, axis):
        if _SYNCING_UI_PROPS or not STATE.has_canvas():
            return
        act = STATE.get_active_layer()
        if act is None or _is_layer_transform_locked(act):
            return
        u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
        cur_w = max(1.0, abs(u1 - u0) * STATE.canvas_w)
        cur_h = max(1.0, abs(v1 - v0) * STATE.canvas_h)
        nw_px = max(1.0, float(self.transform_w))
        nh_px = max(1.0, float(self.transform_h))
        if self.transform_lock_aspect:
            if axis == "W":
                nh_px = max(1.0, nw_px * (cur_h / cur_w))
            else:
                nw_px = max(1.0, nh_px * (cur_w / cur_h))
        cx = (u0 + u1) * 0.5
        cy = (v0 + v1) * 0.5
        bw = nw_px / max(1.0, float(STATE.canvas_w))
        bh = nh_px / max(1.0, float(STATE.canvas_h))
        _apply_transform_bbox(context, act, [cx - bw * 0.5, cy - bh * 0.5, cx + bw * 0.5, cy + bh * 0.5])

    def _on_ui_transform_scale_changed(self, context, axis):
        if _SYNCING_UI_PROPS or not STATE.has_canvas():
            return
        act = STATE.get_active_layer()
        if act is None or _is_layer_transform_locked(act):
            return
        ref_w, ref_h = _get_layer_ref_size_px(act, context.scene)
        sx = max(0.01, float(self.transform_scale_x) / 100.0)
        sy = max(0.01, float(self.transform_scale_y) / 100.0)
        if self.transform_lock_aspect:
            if axis == "X":
                sy = sx
            else:
                sx = sy
        u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
        cx = (u0 + u1) * 0.5
        cy = (v0 + v1) * 0.5
        bw = max(1.0, ref_w * sx) / max(1.0, float(STATE.canvas_w))
        bh = max(1.0, ref_h * sy) / max(1.0, float(STATE.canvas_h))
        _apply_transform_bbox(context, act, [cx - bw * 0.5, cy - bh * 0.5, cx + bw * 0.5, cy + bh * 0.5])

    def _on_ui_transform_toggle_changed(self, context):
        _tag_redraw_all()

    def _on_ui_server_changed(self, context):
        if _SYNCING_UI_PROPS:
            return
        prefs = _load_comfy_user_prefs()
        _save_comfy_user_prefs(
            self.submit_output_dir,
            prefs.get("pool", "none"),
            prefs.get("priority", 50),
            backend=self.submit_backend,
            comfy_url=self.comfy_url,
            preset=self.submit_preset,
        )

    class DUMB_IR_PromptTemplateItem(bpy.types.PropertyGroup):
        text: StringProperty(name="Prompt", default="", update=_on_ui_prompt_template_text_update)

    class DUMB_IR_LayerUIItem(bpy.types.PropertyGroup):
        layer_id: StringProperty(default="")
        name: StringProperty(name="Name", default="Layer", update=_on_ui_item_name_update)
        kind: StringProperty(default="IMAGE")
        visible: BoolProperty(name="Visible", default=True, update=_on_ui_item_visible_update)
        variant_info: StringProperty(default="")
        pending_confirm: BoolProperty(default=False)
        refine_stage: StringProperty(default="")
        locked: BoolProperty(default=False)

    class DUMB_IR_SceneProps(bpy.types.PropertyGroup):
        layers: CollectionProperty(type=DUMB_IR_LayerUIItem)
        active_layer_index: IntProperty(name="Active Layer", default=0, update=_on_ui_active_layer_changed)
        submit_backend: EnumProperty(
            name="Backend",
            items=[
                ("COMFY_DIRECT", "Direct Server", "Send directly to a running ComfyUI server and auto-load results"),
                ("DEADLINE", "Deadline Farm", "Submit parallel tasks to Thinkbox Deadline"),
            ],
            default="COMFY_DIRECT",
            update=_on_ui_server_changed,
        )
        submit_preset: EnumProperty(name="Preset", items=_get_preset_items, update=_on_ui_server_changed)
        submit_prompt: StringProperty(name="Edit Instruction", default="")
        submit_ref_image_path: StringProperty(name="Reference Image (<Picture 2>)", subtype="FILE_PATH", default="")
        submit_match_crop_size: BoolProperty(
            name="Match Crop Pixel Size",
            description="Generate at the crop's native pixel size (nearest valid model multiple) instead of Target Megapixels",
            default=False,
        )
        submit_megapixels: FloatProperty(name="Target Megapixels", default=4.0, min=0.05, max=24.0)
        submit_resolution: EnumProperty(
            name="Resolution",
            description="Output texture resolution for material generation",
            items=[
                ("512", "512 x 512", "Fast preview resolution"),
                ("1024", "1024 x 1024", "Balanced resolution"),
                ("1536", "1536 x 1536", "High detail resolution"),
                ("2048", "2048 x 2048", "Maximum detail resolution"),
            ],
            default="1024",
        )
        pbr_map_basecolor: BoolProperty(name="Color", default=True)
        pbr_map_roughness: BoolProperty(name="Rough", default=True)
        pbr_map_ao: BoolProperty(name="AO", default=True)
        pbr_map_height: BoolProperty(name="Height", default=True)
        pbr_map_normal: BoolProperty(name="Normal", default=True)
        submit_steps: IntProperty(name="Steps", default=4, min=1, max=50)
        submit_cfg: FloatProperty(name="CFG", default=1.0, min=0.5, max=15.0)
        submit_enable_pe: BoolProperty(name="Enable Prompt Enhancer", default=True)
        submit_feather: FloatProperty(name="Edge Feather (px)", default=24.0, min=0.0, max=200.0)
        submit_output_dir: StringProperty(name="Output Folder", subtype="DIR_PATH", default="", update=_on_ui_server_changed)
        submit_filename_prefix: StringProperty(name="Filename Prefix", default="")
        submit_direct_outputs: IntProperty(name="Number of Images", default=2, min=1, max=20)
        submit_num_tasks: IntProperty(name="Tasks", default=1, min=1, max=50)
        submit_batch_size: IntProperty(name="Batch Size", default=1, min=1, max=20)
        submit_seed_mode: EnumProperty(
            name="Seed Mode",
            items=[
                ("randomize", "Randomize", ""),
                ("increment", "Increment", ""),
                ("fixed", "Fixed", ""),
            ],
            default="randomize",
        )
        submit_base_seed: IntProperty(name="Base Seed", default=42, min=0, max=2147483647)
        submit_deadline_pool: EnumProperty(name="Pool", items=_get_pool_items)
        submit_job_priority: IntProperty(name="Priority", default=50, min=1, max=100)
        prompt_templates: CollectionProperty(type=DUMB_IR_PromptTemplateItem)
        active_prompt_template_index: IntProperty(name="Active Prompt Template", default=0)
        show_prompt_templates: BoolProperty(name="Prompt Templates", default=True)
        show_transform_controls: BoolProperty(
            name="Show Transform Controls",
            description="Show bounding box transform handles on the active layer in Select mode",
            default=True,
            update=_on_ui_transform_toggle_changed,
        )
        transform_lock_aspect: BoolProperty(
            name="Lock Aspect Ratio",
            description="Maintain proportions when scaling (hold Shift in viewport to temporarily toggle)",
            default=True,
        )
        transform_x: FloatProperty(
            name="X",
            description="Layer left position in canvas pixels",
            default=0.0,
            step=100,
            precision=1,
            subtype="PIXEL",
            update=_on_ui_transform_pos_changed,
        )
        transform_y: FloatProperty(
            name="Y",
            description="Layer bottom position in canvas pixels",
            default=0.0,
            step=100,
            precision=1,
            subtype="PIXEL",
            update=_on_ui_transform_pos_changed,
        )
        transform_w: FloatProperty(
            name="W",
            description="Layer width in canvas pixels",
            default=100.0,
            min=1.0,
            step=100,
            precision=1,
            subtype="PIXEL",
            update=lambda s, c: _on_ui_transform_size_changed(s, c, "W"),
        )
        transform_h: FloatProperty(
            name="H",
            description="Layer height in canvas pixels",
            default=100.0,
            min=1.0,
            step=100,
            precision=1,
            subtype="PIXEL",
            update=lambda s, c: _on_ui_transform_size_changed(s, c, "H"),
        )
        transform_scale_x: FloatProperty(
            name="Scale X",
            description="Horizontal scale (%) relative to home or native image size",
            default=100.0,
            min=1.0,
            max=2000.0,
            step=100,
            precision=1,
            subtype="PERCENTAGE",
            update=lambda s, c: _on_ui_transform_scale_changed(s, c, "X"),
        )
        transform_scale_y: FloatProperty(
            name="Scale Y",
            description="Vertical scale (%) relative to home or native image size",
            default=100.0,
            min=1.0,
            max=2000.0,
            step=100,
            precision=1,
            subtype="PERCENTAGE",
            update=lambda s, c: _on_ui_transform_scale_changed(s, c, "Y"),
        )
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
        paint_brush: EnumProperty(
            name="Medium",
            items=[(b[0], b[1], b[2]) for b in dumb_paint.BRUSH_TYPES],
            default="WATERCOLOR",
            update=_on_ui_paint_changed,
        )
        paint_color: FloatVectorProperty(
            name="Color",
            subtype="COLOR",
            size=3,
            min=0.0,
            max=1.0,
            default=(0.12, 0.28, 0.62),
            update=_on_ui_paint_changed,
        )
        paint_radius: FloatProperty(
            name="Size", default=28.0, min=2.0, max=250.0, subtype="PIXEL", update=_on_ui_paint_changed
        )
        paint_hardness: FloatProperty(
            name="Hardness", default=0.35, min=0.0, max=1.0, subtype="FACTOR", update=_on_ui_paint_changed
        )
        paint_strength: FloatProperty(
            name="Strength", default=0.75, min=0.05, max=1.0, subtype="FACTOR", update=_on_ui_paint_changed
        )
        paint_wetness: FloatProperty(
            name="Wetness", default=0.70, min=0.0, max=1.0, subtype="FACTOR", update=_on_ui_paint_changed
        )
        paint_grain: FloatProperty(
            name="Paper Grain", default=0.65, min=0.0, max=1.0, subtype="FACTOR", update=_on_ui_paint_changed
        )
        paint_smoothing: FloatProperty(
            name="Smoothing", default=0.35, min=0.0, max=0.85, subtype="FACTOR", update=_on_ui_paint_changed
        )
        paper_type: EnumProperty(
            name="Paper",
            items=[
                ("COLD_PRESS", "Cold Press", "Balanced watercolor tooth and valleys"),
                ("HOT_PRESS", "Hot Press", "Smooth fine-grain paper"),
                ("ROUGH", "Rough", "Deep tooth for heavy granulation & charcoal"),
                ("CANVAS", "Canvas", "Woven linen texture for oil"),
            ],
            default="COLD_PRESS",
            update=_on_ui_paint_changed,
        )
        use_gpu_paint: BoolProperty(
            name="GPU Paint Acceleration",
            description="Use GPU ping-pong shaders for 60 FPS brush strokes & watercolor sim (disable if sharing local GPU with ComfyUI)",
            default=True,
            update=_on_ui_paint_changed,
        )
        before_after: BoolProperty(name="Before / After", default=False, update=_on_ui_option_changed)
        auto_check_outputs: BoolProperty(name="Auto-Check Outputs", default=True, update=_on_ui_option_changed)
        auto_sync_comp: BoolProperty(name="Auto-Sync Compositor", default=True, update=_on_ui_option_changed)
        comfy_url: StringProperty(name="Server URL", default="http://127.0.0.1:8188", update=_on_ui_server_changed)
        check_preset: EnumProperty(name="Workflow", items=_get_preset_items)

    class DUMB_IR_UL_layers(bpy.types.UIList):
        def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
            if self.layout_type in {"DEFAULT", "COMPACT"}:
                row = layout.row(align=True)
                if item.kind == "BASE":
                    kind_icon = "RENDERLAYERS"
                elif item.refine_stage == "FRAME":
                    kind_icon = "SELECT_SET"
                elif item.kind == "REFINE":
                    kind_icon = "SHADERFX"
                elif item.kind == "PAINT":
                    kind_icon = "GREASEPENCIL"
                elif item.kind == "SOLID":
                    kind_icon = "COLOR"
                else:
                    kind_icon = "IMAGE_DATA"
                row.prop(item, "name", text="", emboss=False, icon=kind_icon)
                if item.variant_info:
                    row.label(text=item.variant_info)
                if item.locked and item.kind == "REFINE":
                    row.label(text="", icon="LOCKED")
                vis_icon = "HIDE_OFF" if item.visible else "HIDE_ON"
                row.prop(item, "visible", text="", emboss=False, icon=vis_icon)
            elif self.layout_type == "GRID":
                layout.alignment = "CENTER"
                layout.label(text=item.name)

    _LAST_PT_CLICK = (-1, 0.0)

    class DUMB_IR_UL_prompt_templates(bpy.types.UIList):
        def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
            if self.layout_type in {"DEFAULT", "COMPACT"}:
                split = layout.split(factor=0.86, align=True)
                left = split.row(align=True)
                left.alignment = "LEFT"
                op_row = left.operator("dumb_ir.prompt_template_action", text=item.text, emboss=False)
                op_row.action = "CLICK"
                op_row.index = index
                right = split.row(align=True)
                right.alignment = "RIGHT"
                op_use = right.operator("dumb_ir.prompt_template_action", text="", icon="PASTEDOWN", emboss=False)
                op_use.action = "USE"
                op_use.index = index
                op_del = right.operator("dumb_ir.prompt_template_action", text="", icon="X", emboss=False)
                op_del.action = "REMOVE"
                op_del.index = index
            elif self.layout_type == "GRID":
                layout.alignment = "CENTER"
                layout.label(text=item.text)

    class DUMB_IR_OT_prompt_template_action(bpy.types.Operator):
        bl_idname = "dumb_ir.prompt_template_action"
        bl_label = "Prompt Template"
        bl_options = {"INTERNAL"}

        action: EnumProperty(
            items=[
                ("CLICK", "Select / Load", ""),
                ("SAVE", "Save", ""),
                ("USE", "Use", ""),
                ("USE_ACTIVE", "Use Active", ""),
                ("REMOVE", "Remove", ""),
                ("REMOVE_ACTIVE", "Remove Active", ""),
                ("MOVE_UP", "Move Up", ""),
                ("MOVE_DOWN", "Move Down", ""),
            ]
        )
        index: IntProperty(default=-1)

        @classmethod
        def description(cls, context, properties):
            act = getattr(properties, "action", "")
            return {
                "CLICK": "Click to select, double-click to load prompt",
                "SAVE": "Save current prompt to templates",
                "USE": "Use this prompt template",
                "USE_ACTIVE": "Use selected prompt template",
                "REMOVE": "Remove prompt template",
                "REMOVE_ACTIVE": "Remove selected prompt template",
                "MOVE_UP": "Move template up",
                "MOVE_DOWN": "Move template down",
            }.get(act, "Manage prompt templates")

        def execute(self, context):
            global _LAST_PT_CLICK
            scene = getattr(context, "scene", None)
            if scene is None or not hasattr(scene, "dumb_ir"):
                return {"CANCELLED"}
            props = scene.dumb_ir
            items = [it.text.strip() for it in props.prompt_templates if it.text.strip()]

            if self.action == "CLICK":
                if 0 <= self.index < len(props.prompt_templates):
                    now = time.monotonic()
                    if self.index == _LAST_PT_CLICK[0] and (now - _LAST_PT_CLICK[1]) <= 0.45:
                        props.submit_prompt = props.prompt_templates[self.index].text
                        props.active_prompt_template_index = self.index
                        _LAST_PT_CLICK = (-1, 0.0)
                    else:
                        props.active_prompt_template_index = self.index
                        _LAST_PT_CLICK = (self.index, now)
            elif self.action == "SAVE":
                txt = (props.submit_prompt or "").strip()
                if not txt:
                    self.report({"WARNING"}, "Enter an edit instruction first.")
                    return {"CANCELLED"}
                if txt in items:
                    props.active_prompt_template_index = items.index(txt)
                    self.report({"INFO"}, "Prompt is already saved in templates.")
                else:
                    items.append(txt)
                    _save_prompt_templates(items)
                    _sync_prompt_templates_to_scene(scene)
                    props.active_prompt_template_index = max(0, len(props.prompt_templates) - 1)
                    props.show_prompt_templates = True
            elif self.action in ("USE", "USE_ACTIVE"):
                idx = self.index if (self.action == "USE" and self.index >= 0) else props.active_prompt_template_index
                if 0 <= idx < len(props.prompt_templates):
                    props.submit_prompt = props.prompt_templates[idx].text
                    props.active_prompt_template_index = idx
            elif self.action in ("REMOVE", "REMOVE_ACTIVE"):
                idx = self.index if (self.action == "REMOVE" and self.index >= 0) else props.active_prompt_template_index
                if 0 <= idx < len(items):
                    items.pop(idx)
                    _save_prompt_templates(items)
                    _sync_prompt_templates_to_scene(scene)
                    if props.active_prompt_template_index >= len(props.prompt_templates):
                        props.active_prompt_template_index = max(0, len(props.prompt_templates) - 1)
            elif self.action == "MOVE_UP":
                idx = props.active_prompt_template_index
                if 0 < idx < len(items):
                    items[idx - 1], items[idx] = items[idx], items[idx - 1]
                    _save_prompt_templates(items)
                    _sync_prompt_templates_to_scene(scene)
                    props.active_prompt_template_index = idx - 1
            elif self.action == "MOVE_DOWN":
                idx = props.active_prompt_template_index
                if 0 <= idx < len(items) - 1:
                    items[idx + 1], items[idx] = items[idx], items[idx + 1]
                    _save_prompt_templates(items)
                    _sync_prompt_templates_to_scene(scene)
                    props.active_prompt_template_index = idx + 1

            _tag_redraw_all()
            return {"FINISHED"}

    def _perform_undo_redo(scene, redo=False):
        src = STATE.paint_redo if redo else STATE.paint_undo
        dst = STATE.paint_undo if redo else STATE.paint_redo
        if not src:
            return False
        rec = src.pop()
        rtype = rec.get("type", "PAINT")
        _idx, lyr = STATE.get_layer_by_id(rec.get("layer_id", ""))
        if lyr is None:
            dst.append(rec)
            return True
        val = rec["after"] if redo else rec["before"]
        if rtype == "MASK":
            STATE.mask_arrays[lyr["id"]] = val.copy()
            _refresh_mask_texture(lyr)
            _sync_mask_to_bpy_image(lyr)
        elif rtype == "BBOX":
            lyr["bbox_uv"] = list(val)
            _sync_state_to_ui_props(scene)
        else:
            sbuf = _ensure_layer_paint_array(lyr)
            x0, y0, x1, y1 = rec["bbox"]
            sbuf.set_region(x0, y0, x1, y1, val)
            lid = lyr.get("id", "")
            wc = STATE.wet_canvases.get(lid)
            if wc is not None:
                wc.clear()
            wc_gpu = STATE.wet_gpu_canvases.get(lid)
            if wc_gpu is not None:
                wc_gpu.clear_wet()
                wc_gpu.upload_rgba(sbuf.to_full_rgba())
            else:
                _refresh_paint_texture(lyr)
            _sync_paint_to_bpy_image(lyr)
        dst.append(rec)
        if scene is not None:
            _save_state_to_scene(scene)
            if STATE.auto_sync_comp:
                sync_compositor_graph(scene, STATE)
        _tag_redraw_all()
        return True

    class DUMB_IR_OT_undo_redo(bpy.types.Operator):
        bl_idname = "dumb_ir.undo_redo"
        bl_label = "Undo / Redo"
        bl_description = "Undo or redo the last Image Refiner paint, mask, or transform step"

        redo: BoolProperty(default=False)

        def execute(self, context):
            if _perform_undo_redo(context.scene, redo=self.redo):
                return {"FINISHED"}
            self.report({"INFO"}, "Nothing to redo" if self.redo else "Nothing to undo")
            return {"CANCELLED"}

    class DUMB_IR_OT_toggle_before_after(bpy.types.Operator):
        bl_idname = "dumb_ir.toggle_before_after"
        bl_label = "Toggle Before / After"

        def execute(self, context):
            STATE.before_after = not STATE.before_after
            _sync_state_to_ui_props(context.scene)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_toggle_overlays(bpy.types.Operator):
        bl_idname = "dumb_ir.toggle_overlays"
        bl_label = "Toggle Overlays"
        bl_description = "Show or hide on-screen boxes, transform handles, progress bars, and review controls"

        def execute(self, context):
            STATE.show_overlays = not STATE.show_overlays
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_toggle_masks(bpy.types.Operator):
        bl_idname = "dumb_ir.toggle_masks"
        bl_label = "Toggle Mask Overlay"
        bl_description = "Show or hide a red rubylith overlay of all painted layer masks"

        def execute(self, context):
            STATE.show_masks = not STATE.show_masks
            if not STATE.show_masks:
                STATE.mask_overlay_textures.clear()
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
                STATE.mask_overlay_textures.pop(lid, None)
                STATE.paint_arrays.pop(lid, None)
                STATE.paint_textures.pop(lid, None)
                STATE.wet_canvases.pop(lid, None)
                wc_gpu = STATE.wet_gpu_canvases.pop(lid, None)
                if wc_gpu is not None:
                    try:
                        wc_gpu.free()
                    except Exception:
                        pass
                _cancel_jobs_for_layer(lid, scene=context.scene, final_status="Discarded")
                for job in STATE.pending_jobs:
                    if job.get("layer_id") == lid:
                        job["layer_id"] = ""
                STATE.layers.pop(idx)
                STATE.active_layer_idx = min(idx, len(STATE.layers) - 1)
            elif act_name == "ADD_PAINT":
                if not STATE.has_canvas():
                    return {"CANCELLED"}
                _create_paint_layer()
                STATE.tool = TOOL_PAINT
            elif act_name == "ADD_SOLID":
                if not STATE.has_canvas():
                    return {"CANCELLED"}
                _create_solid_layer()
            elif act_name == "FILL_SOLID" and act is not None:
                col = STATE.paint_color
                if act.get("kind") == "PAINT":
                    sbuf = _ensure_layer_paint_array(act)
                    fill_arr = np.empty((sbuf.h, sbuf.w, 4), dtype=np.float32)
                    fill_arr[..., 0] = col[0]
                    fill_arr[..., 1] = col[1]
                    fill_arr[..., 2] = col[2]
                    fill_arr[..., 3] = 1.0
                    sbuf.from_full_rgba(fill_arr)
                    lid = act.get("id", "")
                    wc = STATE.wet_canvases.get(lid)
                    if wc is not None:
                        wc.clear()
                    wc_gpu = STATE.wet_gpu_canvases.get(lid)
                    if wc_gpu is not None:
                        wc_gpu.clear_wet()
                        wc_gpu.upload_rgba(fill_arr)
                    _refresh_paint_texture(act)
                    _sync_paint_to_bpy_image(act)
                elif act.get("kind") == "SOLID":
                    bname = act.get("blender_image_name", "")
                    bimg = bpy.data.images.get(bname) if bname else None
                    if bimg is not None:
                        pw, ph = int(bimg.size[0]), int(bimg.size[1])
                        arr = np.empty((ph, pw, 4), dtype=np.float32)
                        arr[..., 0] = col[0]
                        arr[..., 1] = col[1]
                        arr[..., 2] = col[2]
                        arr[..., 3] = 1.0
                        bimg.pixels.foreach_set(arr.ravel())
                        try:
                            bimg.pack()
                        except Exception:
                            pass
                        STATE.tex_cache.invalidate_prefix(f"BIMG|{bname}")
            elif act_name == "CLEAR_PAINT" and act is not None and act.get("kind") == "PAINT":
                sbuf = _ensure_layer_paint_array(act)
                sbuf.tiles.clear()
                lid = act.get("id", "")
                wc = STATE.wet_canvases.get(lid)
                if wc is not None:
                    wc.clear()
                wc_gpu = STATE.wet_gpu_canvases.get(lid)
                if wc_gpu is not None:
                    wc_gpu.upload_rgba(np.zeros((wc_gpu.h, wc_gpu.w, 4), dtype=np.float32))
                STATE.paint_textures.pop(lid, None)
                _refresh_paint_texture(act)
                _sync_paint_to_bpy_image(act)
            elif act_name == "DRY_PAINT" and act is not None and act.get("kind") == "PAINT":
                lid = act.get("id", "")
                wc_gpu = STATE.wet_gpu_canvases.get(lid)
                if wc_gpu is not None and wc_gpu.is_wet():
                    wc_gpu.dry_all(STATE.paper_type, STATE.paint_grain)
                    _sync_paint_to_bpy_image(act)
                else:
                    wc = STATE.wet_canvases.get(lid)
                    if wc is not None and wc.is_wet():
                        sbuf = _ensure_layer_paint_array(act)
                        paper_h, _gx, _gy = dumb_paint.get_paper_grain(STATE.paper_type)
                        wc.dry_all(sbuf, paper_h, STATE.paint_grain)
                        _refresh_paint_texture(act)
                        _sync_paint_to_bpy_image(act)
            elif act_name == "ADD_FRAME":
                if not STATE.has_canvas():
                    return {"CANCELLED"}
                frame_num = sum(1 for l in STATE.layers if l.get("kind") == "REFINE") + 1
                lyr = _make_layer(
                    name=f"Refine Frame {frame_num}",
                    kind="REFINE",
                    source_mode="FILE",
                    filepath="",
                    bbox_uv=[0.25, 0.25, 0.75, 0.75],
                    opacity=1.0,
                    blend_mode="NORMAL",
                    feather=24.0,
                    refine_stage="FRAME",
                )
                STATE.layers.append(lyr)
                STATE.active_layer_idx = len(STATE.layers) - 1
            elif act_name == "SNAP_HOME" and act is not None and act.get("home_bbox_uv") and not _is_layer_transform_locked(act):
                act["bbox_uv"] = list(act["home_bbox_uv"])
            elif act_name == "NATIVE_SIZE" and act is not None and not _is_layer_transform_locked(act) and STATE.has_canvas():
                lw, lh = _get_layer_ref_size_px(act, context.scene)
                u0, v0, u1, v1 = act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0])
                cx, cy = (u0 + u1) * 0.5, (v0 + v1) * 0.5
                bw = lw / max(1.0, float(STATE.canvas_w))
                bh = lh / max(1.0, float(STATE.canvas_h))
                act["bbox_uv"] = [cx - bw * 0.5, cy - bh * 0.5, cx + bw * 0.5, cy + bh * 0.5]
            elif act_name == "FIT_CANVAS" and act is not None and not _is_layer_transform_locked(act) and STATE.has_canvas():
                lw, lh = _get_layer_ref_size_px(act, context.scene)
                scale = min(STATE.canvas_w / max(1.0, lw), STATE.canvas_h / max(1.0, lh))
                bw = (lw * scale) / max(1.0, float(STATE.canvas_w))
                bh = (lh * scale) / max(1.0, float(STATE.canvas_h))
                act["bbox_uv"] = [0.5 - bw * 0.5, 0.5 - bh * 0.5, 0.5 + bw * 0.5, 0.5 + bh * 0.5]
            elif act_name == "RESET_BOUNDS" and act is not None and not _is_layer_transform_locked(act):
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
                act["refine_stage"] = ""
                _cancel_jobs_for_layer(act.get("id", ""), scene=context.scene, final_status="Confirmed")
            elif act_name == "DISCARD" and 1 <= idx < len(STATE.layers):
                lid = act.get("id", "") if act else ""
                STATE.mask_arrays.pop(lid, None)
                STATE.mask_textures.pop(lid, None)
                STATE.mask_overlay_textures.pop(lid, None)
                STATE.paint_arrays.pop(lid, None)
                STATE.paint_textures.pop(lid, None)
                STATE.wet_canvases.pop(lid, None)
                _cancel_jobs_for_layer(lid, scene=context.scene, final_status="Discarded")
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
                    pbr_sets = act.get("pbr_sets") or []
                    if pbr_sets and vi < len(pbr_sets):
                        act["pbr_maps"] = pbr_sets[vi]
                    mat_names = act.get("pbr_material_names") or []
                    if mat_names and vi < len(mat_names):
                        act["pbr_material_name"] = mat_names[vi]
            else:
                return {"CANCELLED"}

            _prune_unused_textures()
            _save_state_to_scene(context.scene)
            _sync_state_to_ui_props(context.scene)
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
                STATE.mask_overlay_textures.pop(lid, None)
                mname = act.get("mask_image_name", "")
                if mname and mname in bpy.data.images:
                    try:
                        bpy.data.images.remove(bpy.data.images[mname])
                    except Exception:
                        pass
                act["mask_image_name"] = ""
            _save_state_to_scene(context.scene)
            _sync_state_to_ui_props(context.scene)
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
        bl_label = "Image Refiner"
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
            col.operator("dumb_ir.layer_action", text="", icon="GREASEPENCIL").action = "ADD_PAINT"
            col.operator("dumb_ir.layer_action", text="", icon="COLOR").action = "ADD_SOLID"
            col.operator("dumb_ir.layer_action", text="", icon="SELECT_SET").action = "ADD_FRAME"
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

            pbr_maps = act.get("pbr_maps") or _extract_pbr_maps(act.get("variants") or [])
            if pbr_maps or act.get("is_pbr_material"):
                mbox = layout.box()
                mname = act.get("pbr_material_name") or ""
                if mname and mname in bpy.data.materials:
                    mbox.label(text=f"PBR Material: {mname} ({len(pbr_maps)} maps)", icon="MATERIAL")
                elif pbr_maps:
                    mbox.label(text=f"PBR Maps Ready ({len(pbr_maps)})", icon="MATERIAL")
                else:
                    mbox.label(text="PBR Material (waiting for maps...)", icon="MATERIAL")
                if pbr_maps:
                    mrow = mbox.row(align=True)
                    op_b = mrow.operator("dumb_ir.create_pbr_material", text="Build Material", icon="NODE_MATERIAL")
                    op_b.assign_to_active = False
                    op_a = mrow.operator("dumb_ir.create_pbr_material", text="Assign Active", icon="MATERIAL_DATA")
                    op_a.assign_to_active = True

            box = layout.box()
            if act.get("kind") != "BASE":
                if _is_layer_transform_locked(act) and act.get("kind") == "REFINE":
                    box.label(text="Transform locked until confirmed", icon="LOCKED")
                row = box.row(align=True)
                row.prop(ir_p, "active_blend_mode", text="")
                if act.get("home_bbox_uv"):
                    snap_sub = row.row(align=True)
                    snap_sub.enabled = not _is_layer_transform_locked(act)
                    snap_sub.operator("dumb_ir.layer_action", text="Snap to Home", icon="HOME").action = "SNAP_HOME"
                else:
                    row.operator("dumb_ir.layer_action", text="Reset", icon="LOOP_BACK").action = "RESET_BOUNDS"
            box.prop(ir_p, "active_opacity", slider=True)
            if act.get("kind") != "BASE":
                box.prop(ir_p, "active_feather", slider=True)

    class DUMB_IR_PT_transform(bpy.types.Panel):
        bl_label = "Layer Transform"
        bl_idname = "DUMB_IR_PT_transform"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_layers"
        bl_options = {"DEFAULT_CLOSED"}

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            layout.prop(ir_p, "show_transform_controls")
            act = STATE.get_active_layer()
            if act is None or not STATE.has_canvas():
                layout.label(text="No active layer", icon="INFO")
                return
            if act.get("kind") == "BASE":
                layout.label(text="Base layer is fixed to canvas", icon="LOCKED")
                return
            if _is_layer_transform_locked(act):
                layout.label(text="Transform locked until confirmed", icon="LOCKED")
                return

            col = layout.column(align=True)
            row = col.row(align=True)
            row.prop(ir_p, "transform_x")
            row.prop(ir_p, "transform_y")

            row = col.row(align=True)
            row.prop(ir_p, "transform_w")
            row.prop(ir_p, "transform_h")
            row.prop(
                ir_p,
                "transform_lock_aspect",
                text="",
                icon="LOCKED" if ir_p.transform_lock_aspect else "UNLOCKED",
                toggle=True,
            )

            row = col.row(align=True)
            row.prop(ir_p, "transform_scale_x")
            row.prop(ir_p, "transform_scale_y")

            qrow = layout.row(align=True)
            qrow.operator("dumb_ir.layer_action", text="1:1 Native").action = "NATIVE_SIZE"
            qrow.operator("dumb_ir.layer_action", text="Fit").action = "FIT_CANVAS"
            if act.get("home_bbox_uv"):
                qrow.operator("dumb_ir.layer_action", text="Home", icon="HOME").action = "SNAP_HOME"
            else:
                qrow.operator("dumb_ir.layer_action", text="Fill", icon="LOOP_BACK").action = "RESET_BOUNDS"

            layout.label(text="Drag handles | Shift: Aspect/Axis | Alt: Center", icon="INFO")

    class DUMB_IR_PT_mask(bpy.types.Panel):
        bl_label = "Layer Mask"
        bl_idname = "DUMB_IR_PT_mask"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_layers"
        bl_options = {"DEFAULT_CLOSED"}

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
            layout.label(text="Hold/Tap F: Size | Shift+F: Str | Ctrl+F: Hard", icon="INFO")

    class DUMB_IR_OT_pick_swatch(bpy.types.Operator):
        bl_idname = "dumb_ir.pick_swatch"
        bl_label = "Pick Pigment Swatch"
        bl_options = {"INTERNAL"}

        color: FloatVectorProperty(size=3, default=(0.1, 0.2, 0.6))

        def execute(self, context):
            STATE.paint_color = (float(self.color[0]), float(self.color[1]), float(self.color[2]))
            _sync_state_to_ui_props(context.scene)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_PT_paint(bpy.types.Panel):
        bl_label = "Paint & Sketch"
        bl_idname = "DUMB_IR_PT_paint"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_layers"
        bl_options = {"DEFAULT_CLOSED"}

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            row = layout.row(align=True)
            row.operator(
                "dumb_ir.set_tool",
                text="Paint / Sketch (P)",
                icon="GREASEPENCIL",
                depress=(STATE.tool == TOOL_PAINT),
            ).tool = TOOL_PAINT
            row.operator("dumb_ir.layer_action", text="+ Sketch", icon="ADD").action = "ADD_PAINT"

            layout.prop(ir_p, "paint_brush", text="Medium")
            layout.prop(ir_p, "paint_color", text="")

            # Artist pigment swatches
            srow = layout.row(align=True)
            for sname, srgb in dumb_paint.ARTIST_SWATCHES:
                op = srow.operator("dumb_ir.pick_swatch", text="", icon="COLOR")
                op.color = srgb

            col = layout.column(align=True)
            col.prop(ir_p, "paint_radius", slider=True)
            col.prop(ir_p, "paint_strength", slider=True)
            col.prop(ir_p, "paint_hardness", slider=True)
            if ir_p.paint_brush in ("WATERCOLOR", "OIL"):
                col.prop(ir_p, "paint_wetness", slider=True)
            if ir_p.paint_brush in ("WATERCOLOR", "PENCIL", "CHARCOAL"):
                col.prop(ir_p, "paint_grain", slider=True)
                layout.prop(ir_p, "paper_type", text="Paper")
            col.prop(ir_p, "paint_smoothing", slider=True)

            act = STATE.get_active_layer()
            if act is not None and act.get("kind") in ("PAINT", "SOLID"):
                arow = layout.row(align=True)
                if act.get("kind") == "PAINT":
                    lid = act.get("id", "")
                    wc = STATE.wet_canvases.get(lid)
                    wc_gpu = STATE.wet_gpu_canvases.get(lid)
                    if (wc is not None and wc.is_wet()) or (wc_gpu is not None and wc_gpu.is_wet()):
                        arow.operator("dumb_ir.layer_action", text="Dry Now", icon="MOD_FLUIDSIM").action = "DRY_PAINT"
                    arow.operator("dumb_ir.layer_action", text="Clear", icon="X").action = "CLEAR_PAINT"
                arow.operator("dumb_ir.layer_action", text="Fill Color", icon="COLOR").action = "FILL_SOLID"

            layout.prop(ir_p, "use_gpu_paint")
            layout.label(text="Alt+Click: Eyedropper | Ctrl+Z: Undo | F: Size", icon="INFO")

    class DUMB_IR_PT_comfy(bpy.types.Panel):
        bl_label = "Refine"
        bl_idname = "DUMB_IR_PT_comfy"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_layers"

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            _refresh_preset_cache()
            preset_obj = _PRESET_OBJECTS.get(ir_p.submit_preset)
            needs_source = bool(preset_obj.get("source_image")) if preset_obj else True
            is_pbr_preset = bool(preset_obj and preset_obj.get("is_pbr_material"))
            has_prompt = bool(preset_obj.get("prompt")) if preset_obj else True
            extra_keys = {p.get("key") for p in (preset_obj.get("extra_params") or [])} if preset_obj else set()
            has_megapixels = "megapixels" in extra_keys
            has_resolution = ("width" in extra_keys) or ("height" in extra_keys)
            has_outputs_map = bool(is_pbr_preset and preset_obj and preset_obj.get("outputs_map"))
            act = STATE.get_active_layer()
            is_frame = _is_refine_frame(act)
            is_base = bool(act is not None and act.get("kind") == "BASE")

            fbox = layout.box()
            if not needs_source:
                fbox.label(text="Text-to-Material: no Refine Frame required", icon="MATERIAL")
            elif (is_frame or is_base) and STATE.has_canvas():
                if is_frame:
                    px0, py0, px1, py1 = uv_to_pixel_bbox(
                        act.get("bbox_uv", [0.0, 0.0, 1.0, 1.0]), STATE.canvas_w, STATE.canvas_h
                    )
                    cw, ch = px1 - px0, py1 - py0
                    lbl_prefix = act.get("name", "Frame")
                else:
                    cw, ch = STATE.canvas_w, STATE.canvas_h
                    lbl_prefix = "Full Image"
                info = f"{lbl_prefix}: {cw}x{ch} px"
                if has_megapixels:
                    eff_mp = crop_megapixels(cw, ch) if ir_p.submit_match_crop_size else ir_p.submit_megapixels
                    out_dims = compute_output_dimensions(cw, ch, eff_mp)
                    if out_dims:
                        info += f" -> {out_dims[0]}x{out_dims[1]}"
                fbox.label(text=info, icon="IMAGE_PLANE")
            elif act is not None and act.get("refine_stage") in ("GENERATING", "REVIEW"):
                fbox.label(text=f"{act.get('name', 'Refine')}: Locked ({act.get('refine_stage').title()})", icon="LOCKED")
            else:
                fbox.label(text="Draw a Refine Frame (B) or select Background", icon="SELECT_SET")

            col = layout.column(align=True)
            col.scale_y = 1.35
            col.enabled = bool((STATE.has_canvas() and (is_frame or is_base)) or (preset_obj and not needs_source))
            if is_pbr_preset and (not needs_source or (is_base and not is_frame)):
                btn_text = "Generate Material"
            elif is_base and not is_frame:
                btn_text = "Refine Image"
            else:
                btn_text = "Refine Active Frame"
            col.operator(
                "dumb_ir.submit_refine",
                text=btn_text,
                icon="MATERIAL" if is_pbr_preset else "SHADERFX",
            )

            layout.prop(ir_p, "submit_preset", text="Workflow")

            if has_megapixels:
                layout.prop(ir_p, "submit_match_crop_size")
                sub_mp = layout.row(align=True)
                sub_mp.enabled = not ir_p.submit_match_crop_size
                sub_mp.prop(ir_p, "submit_megapixels")

            if has_resolution:
                layout.prop(ir_p, "submit_resolution")

            if has_outputs_map:
                mrow = layout.row(align=True)
                mrow.label(text="Maps:")
                for role in ("basecolor", "roughness", "ao", "height", "normal"):
                    if role in (preset_obj.get("outputs_map") or {}):
                        mrow.prop(ir_p, f"pbr_map_{role}", toggle=True)

            if has_prompt:
                prow = layout.row(align=True)
                prow.prop(ir_p, "submit_prompt", text="")
                cur_txt = (ir_p.submit_prompt or "").strip()
                is_saved = bool(cur_txt) and any(it.text.strip() == cur_txt for it in ir_p.prompt_templates)
                op_star = prow.operator(
                    "dumb_ir.prompt_template_action",
                    text="",
                    icon="SOLO_ON" if is_saved else "SOLO_OFF",
                )
                op_star.action = "SAVE"

                tbox = layout.box()
                hdr = tbox.row(align=True)
                hdr.prop(
                    ir_p,
                    "show_prompt_templates",
                    text=f"Prompt Templates ({len(ir_p.prompt_templates)})",
                    icon="TRIA_DOWN" if ir_p.show_prompt_templates else "TRIA_RIGHT",
                    emboss=False,
                )
                if ir_p.show_prompt_templates:
                    lrow = tbox.row()
                    lrow.template_list(
                        "DUMB_IR_UL_prompt_templates",
                        "",
                        ir_p,
                        "prompt_templates",
                        ir_p,
                        "active_prompt_template_index",
                        rows=3,
                        maxrows=8,
                    )
                    scol = lrow.column(align=True)
                    op_use = scol.operator("dumb_ir.prompt_template_action", text="", icon="PASTEDOWN")
                    op_use.action = "USE_ACTIVE"
                    op_rem = scol.operator("dumb_ir.prompt_template_action", text="", icon="REMOVE")
                    op_rem.action = "REMOVE_ACTIVE"
                    scol.separator()
                    op_up = scol.operator("dumb_ir.prompt_template_action", text="", icon="TRIA_UP")
                    op_up.action = "MOVE_UP"
                    op_dn = scol.operator("dumb_ir.prompt_template_action", text="", icon="TRIA_DOWN")
                    op_dn.action = "MOVE_DOWN"

            preset_obj = _PRESET_OBJECTS.get(ir_p.submit_preset)
            is_in_wf_batch = bool(preset_obj and preset_obj.get("prompt_batch"))
            if is_in_wf_batch:
                layout.label(
                    text="Fast Batch: generates all variations in 1 pass",
                    icon="INFO",
                )
            if ir_p.submit_backend == "COMFY_DIRECT":
                layout.prop(ir_p, "submit_direct_outputs")
            else:
                row = layout.row(align=True)
                row.prop(ir_p, "submit_num_tasks")
                row.prop(ir_p, "submit_batch_size")

            if STATE.pending_jobs or ir_p.submit_backend == "DEADLINE":
                layout.separator()
                if ir_p.submit_backend == "DEADLINE":
                    layout.operator("dumb_ir.locate_outputs", text="Scan Output Folder & Load", icon="VIEWZOOM")
                for idx in range(len(STATE.pending_jobs) - 1, -1, -1):
                    job = STATE.pending_jobs[idx]
                    box = layout.box()
                    found_n = len(job.get("found_files", []))
                    st = job.get("status_text") or (f"{found_n} found" if found_n > 0 else "Pending")
                    is_direct = bool(job.get("is_active_direct"))
                    row = box.row(align=True)
                    row.label(text=job.get("filename_prefix", "refine"))
                    row.label(text=st)
                    if is_direct:
                        prog = _clamp01(job.get("progress", 0.0))
                        try:
                            box.progress(factor=prog, type="BAR", text=f"{st} ({int(prog * 100)}%)")
                        except AttributeError:
                            box.label(text=f"Progress: {int(prog * 100)}%")
                    row = box.row(align=True)
                    row.operator("dumb_ir.locate_outputs", text="Load Outputs", icon="VIEWZOOM")
                    op = row.operator("dumb_ir.pick_job_output", text="Pick File...", icon="FILE_FOLDER")
                    op.job_id = job.get("id", "")
                    if is_direct:
                        row.operator("dumb_ir.comfy_interrupt", text="", icon="CANCEL")
                    rm = row.operator("dumb_ir.job_action", text="", icon="X")
                    rm.action = "REMOVE"
                    rm.index = idx

    class DUMB_IR_PT_refine_settings(bpy.types.Panel):
        bl_label = "Settings"
        bl_idname = "DUMB_IR_PT_refine_settings"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_comfy"
        bl_options = {"DEFAULT_CLOSED"}

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            _refresh_preset_cache()
            preset_obj = _PRESET_OBJECTS.get(ir_p.submit_preset)
            extra_keys = {p.get("key") for p in (preset_obj.get("extra_params", []) if preset_obj else [])}

            if preset_obj and preset_obj.get("reference_images"):
                layout.prop(ir_p, "submit_ref_image_path")
            if "enable_pe" in extra_keys:
                layout.prop(ir_p, "submit_enable_pe")
            if "steps" in extra_keys or "cfg" in extra_keys:
                row2 = layout.row(align=True)
                if "steps" in extra_keys:
                    row2.prop(ir_p, "submit_steps")
                if "cfg" in extra_keys:
                    row2.prop(ir_p, "submit_cfg")
            layout.prop(ir_p, "submit_feather")

            row = layout.row(align=True)
            row.prop(ir_p, "submit_seed_mode")
            if ir_p.submit_seed_mode in ("increment", "fixed"):
                layout.prop(ir_p, "submit_base_seed")

            row = layout.row(align=True)
            row.prop(ir_p, "auto_check_outputs", text="Auto Check")
            row.prop(ir_p, "auto_sync_comp", text="Sync Comp")

    def _get_panel_preset_wf(context):
        ir_p = getattr(context.scene, "dumb_ir", None)
        _refresh_preset_cache()
        pid = ir_p.check_preset if ir_p is not None else ""
        preset = _PRESET_OBJECTS.get(pid) or (next(iter(_PRESET_OBJECTS.values()), None))
        if not preset or not os.path.isfile(preset.get("workflow_path", "")):
            return None, None
        with open(preset["workflow_path"], "r", encoding="utf-8") as f:
            return preset, json.load(f)

    class DUMB_IR_OT_comfy_refresh_stats(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_refresh_stats"
        bl_label = "Refresh ComfyUI Stats"
        bl_description = "Check ComfyUI server status and GPU VRAM usage"

        def execute(self, context):
            ir_p = context.scene.dumb_ir
            ok, info = comfy_get_system_stats(ir_p.comfy_url)
            if ok:
                ver = info.get("version") or "OK"
                STATE.server_status_text = f"Connected (v{ver})"
                gpu_n = info.get("gpu_name", "GPU")
                vf, vt = info.get("vram_free_gb", 0.0), info.get("vram_total_gb", 0.0)
                STATE.server_gpu_text = f"{gpu_n[:26]}: {vf:.1f}/{vt:.1f} GB free" if vt > 0 else gpu_n
            else:
                STATE.server_status_text = f"Offline: {info.get('error', '')}"
                STATE.server_gpu_text = ""
            q_ok, q_run, q_pend, q_err = comfy_get_queue(ir_p.comfy_url)
            if q_ok:
                STATE.server_queue_running = q_run
                STATE.server_queue_pending = q_pend
                STATE.server_queue_error = ""
            else:
                STATE.server_queue_error = q_err
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_OT_comfy_interrupt(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_interrupt"
        bl_label = "Interrupt ComfyUI"
        bl_description = "Stop the currently running generation on ComfyUI"

        def execute(self, context):
            ok, msg = comfy_interrupt(context.scene.dumb_ir.comfy_url)
            self.report({"INFO"} if ok else {"ERROR"}, msg)
            return {"FINISHED"}

    class DUMB_IR_OT_comfy_free_vram(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_free_vram"
        bl_label = "Free ComfyUI VRAM"
        bl_description = "Unload ComfyUI models from GPU VRAM (useful before Cycles rendering)"

        def execute(self, context):
            ir_p = context.scene.dumb_ir
            ok, msg = comfy_free_vram(ir_p.comfy_url)
            if ok:
                bpy.ops.dumb_ir.comfy_refresh_stats()
            self.report({"INFO"} if ok else {"ERROR"}, msg)
            return {"FINISHED"}

    class DUMB_IR_OT_comfy_open_in_browser(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_open_in_browser"
        bl_label = "Open in ComfyUI"
        bl_description = "Push the selected workflow into ComfyUI's Workflows sidebar and open in browser"

        def execute(self, context):
            ir_p = context.scene.dumb_ir
            try:
                preset, wf_data = _get_panel_preset_wf(context)
                if preset is None:
                    self.report({"ERROR"}, "No workflow preset found.")
                    return {"CANCELLED"}
                ok, msg = comfy_push_workflow(ir_p.comfy_url, wf_data, os.path.basename(preset["workflow_path"]))
                if not ok:
                    self.report({"WARNING"}, f"Could not push workflow ({msg}); opening ComfyUI anyway.")
                else:
                    self.report({"INFO"}, msg)
                webbrowser.open(ir_p.comfy_url.strip())
                return {"FINISHED"}
            except Exception as exc:
                self.report({"ERROR"}, str(exc))
                return {"CANCELLED"}

    class DUMB_IR_OT_comfy_check_workflow(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_check_workflow"
        bl_label = "Check Workflow"
        bl_description = "Inspect the ComfyUI server for missing custom nodes and missing models"

        def execute(self, context):
            ir_p = context.scene.dumb_ir
            try:
                preset, wf_data = _get_panel_preset_wf(context)
                if preset is None:
                    self.report({"ERROR"}, "No workflow preset found.")
                    return {"CANCELLED"}
                res = comfy_check_workflow(ir_p.comfy_url, wf_data)
                if not res.get("ok"):
                    STATE.server_status_text = f"Check failed: {res.get('error', '')}"
                    self.report({"ERROR"}, STATE.server_status_text)
                    return {"CANCELLED"}
                STATE.checked_preset_id = preset["id"]
                STATE.missing_nodes = res.get("missing_nodes", [])
                STATE.missing_models = res.get("missing_models", [])
                STATE.server_status_text = (
                    "Ready (all nodes & models found)"
                    if not STATE.missing_nodes and not STATE.missing_models
                    else f"{len(STATE.missing_nodes)} missing node(s), {len(STATE.missing_models)} missing model(s)"
                )
                _tag_redraw_all()
                return {"FINISHED"}
            except Exception as exc:
                self.report({"ERROR"}, str(exc))
                return {"CANCELLED"}

    class DUMB_IR_OT_comfy_install_nodes(bpy.types.Operator):
        bl_idname = "dumb_ir.comfy_install_nodes"
        bl_label = "Install Missing Nodes"
        bl_description = "Install missing custom nodes via ComfyUI-Manager (if installed on the server)"

        def execute(self, context):
            ir_p = context.scene.dumb_ir
            installed, unresolved, msg = comfy_install_nodes_via_manager(ir_p.comfy_url, STATE.missing_nodes)
            STATE.missing_nodes = unresolved
            STATE.server_status_text = msg
            self.report({"INFO"} if installed > 0 else {"WARNING"}, msg)
            _tag_redraw_all()
            return {"FINISHED"}

    class DUMB_IR_PT_comfy_server(bpy.types.Panel):
        bl_label = "Server Settings"
        bl_idname = "DUMB_IR_PT_comfy_server"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_options = {"DEFAULT_CLOSED"}

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            ir_p = getattr(context.scene, "dumb_ir", None)
            if ir_p is None:
                return

            layout.prop(ir_p, "submit_backend", expand=True)

            if ir_p.submit_backend == "COMFY_DIRECT":
                row = layout.row(align=True)
                row.prop(ir_p, "comfy_url", text="")
                op = row.operator("dumb_ir.test_comfy_server", text="Test", icon="LINKED")
                op.server_url = ir_p.comfy_url
                row.operator("dumb_ir.comfy_refresh_stats", text="", icon="FILE_REFRESH")
                layout.prop(ir_p, "submit_output_dir", text="Local Output (Optional)")
                layout.prop(ir_p, "submit_filename_prefix")
            else:
                layout.prop(ir_p, "submit_output_dir")
                layout.prop(ir_p, "submit_filename_prefix")
                row = layout.row(align=True)
                row.prop(ir_p, "submit_deadline_pool")
                row.operator("dumb_ir.refresh_pools", text="", icon="FILE_REFRESH")
                layout.prop(ir_p, "submit_job_priority", slider=True)

            layout.separator()

            if STATE.server_status_text:
                layout.label(text=STATE.server_status_text, icon="INFO")
            if STATE.server_gpu_text:
                layout.label(text=STATE.server_gpu_text, icon="MEMORY")
            if STATE.server_queue_running or STATE.server_queue_pending or STATE.server_status_text.startswith("Connected"):
                r_cnt = len(STATE.server_queue_running)
                p_cnt = len(STATE.server_queue_pending)
                layout.label(text=f"Server Queue: {r_cnt} running, {p_cnt} pending", icon="TIME")

            row = layout.row(align=True)
            row.operator("dumb_ir.comfy_interrupt", text="Stop Current", icon="CANCEL")
            row.operator("dumb_ir.comfy_free_vram", text="Clear Memory", icon="TRASH")
            row.operator("dumb_ir.comfy_open_in_browser", text="Open in Browser", icon="URL")

            layout.separator()
            layout.prop(ir_p, "check_preset", text="")
            layout.operator("dumb_ir.comfy_check_workflow", text="Check Missing Nodes & Models", icon="VIEWZOOM")

            if STATE.missing_nodes:
                box = layout.box()
                box.label(text=f"Missing Nodes ({len(STATE.missing_nodes)}):", icon="ERROR")
                for ntype in STATE.missing_nodes[:6]:
                    box.label(text=f"  • {ntype}")
                if len(STATE.missing_nodes) > 6:
                    box.label(text=f"  ... +{len(STATE.missing_nodes) - 6} more")
                box.operator("dumb_ir.comfy_install_nodes", text="Install via ComfyUI-Manager", icon="IMPORT")

            if STATE.missing_models:
                box = layout.box()
                box.label(text=f"Missing Models on Server ({len(STATE.missing_models)}):", icon="ERROR")
                for m in STATE.missing_models:
                    box.label(text=f"  • {m['directory']}/{m['name']}")

    class DUMB_IR_OT_queue_action(bpy.types.Operator):
        bl_idname = "dumb_ir.queue_action"
        bl_label = "Queue Action"
        bl_options = {"INTERNAL"}

        action: StringProperty(default="")
        job_id: StringProperty(default="")

        def execute(self, context):
            act_name = self.action
            jid = self.job_id

            if act_name == "TOGGLE_PAUSE":
                STATE.queue_paused = not STATE.queue_paused
                STATE.status_msg = "ComfyUI queue paused" if STATE.queue_paused else "ComfyUI queue resumed"
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name in ("MOVE_UP", "MOVE_DOWN") and jid:
                with _DIRECT_QUEUE_LOCK:
                    idx = next((i for i, s in enumerate(_DIRECT_QUEUE) if s.get("id") == jid), -1)
                    if act_name == "MOVE_UP" and idx > 0:
                        _DIRECT_QUEUE[idx - 1], _DIRECT_QUEUE[idx] = _DIRECT_QUEUE[idx], _DIRECT_QUEUE[idx - 1]
                    elif act_name == "MOVE_DOWN" and 0 <= idx < len(_DIRECT_QUEUE) - 1:
                        _DIRECT_QUEUE[idx + 1], _DIRECT_QUEUE[idx] = _DIRECT_QUEUE[idx], _DIRECT_QUEUE[idx + 1]
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name == "CANCEL" and jid:
                removed_queued = None
                interrupt_url = ""
                with _DIRECT_QUEUE_LOCK:
                    idx = next((i for i, s in enumerate(_DIRECT_QUEUE) if s.get("id") == jid), -1)
                    if idx >= 0:
                        removed_queued = _DIRECT_QUEUE.pop(idx)
                    elif _DIRECT_ACTIVE_JOB_ID == jid:
                        _DIRECT_CANCEL_IDS.add(jid)
                        ir_p = getattr(context.scene, "dumb_ir", None)
                        interrupt_url = ir_p.comfy_url if ir_p is not None else "http://127.0.0.1:8188"

                if removed_queued is not None:
                    tdir = removed_queued.get("temp_dir", "")
                    if tdir and os.path.isdir(tdir):
                        shutil.rmtree(tdir, ignore_errors=True)
                    job = next((j for j in STATE.pending_jobs if j.get("id") == jid), None)
                    if job is not None:
                        job["status_text"] = "Cancelled"
                        job["is_active_direct"] = False
                        lid = job.get("layer_id", "")
                        _lidx, lyr = STATE.get_layer_by_id(lid) if lid else (-1, None)
                        if lyr is not None and lyr.get("refine_stage") == "GENERATING" and not lyr.get("variants"):
                            lyr["refine_stage"] = "FRAME"
                    _save_state_to_scene(context.scene)
                    _sync_state_to_ui_props(context.scene)
                elif interrupt_url:
                    job = next((j for j in STATE.pending_jobs if j.get("id") == jid), None)
                    if job is not None:
                        job["status_text"] = "Cancelling..."
                    threading.Thread(target=comfy_interrupt, args=(interrupt_url,), daemon=True).start()
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name == "CLEAR_DONE":
                STATE.pending_jobs = [
                    j for j in STATE.pending_jobs
                    if j.get("is_active_direct")
                    or (j.get("status_text") not in ("Done", "Confirmed", "Cancelled", "Error"))
                ]
                _save_state_to_scene(context.scene)
                _tag_redraw_all()
                return {"FINISHED"}

            ir_p = getattr(context.scene, "dumb_ir", None)
            server_url = ir_p.comfy_url if ir_p is not None else "http://127.0.0.1:8188"

            if act_name == "SERVER_REFRESH":
                q_ok, q_run, q_pend, q_err = comfy_get_queue(server_url)
                if q_ok:
                    STATE.server_queue_running = q_run
                    STATE.server_queue_pending = q_pend
                    STATE.server_queue_error = ""
                else:
                    STATE.server_queue_error = q_err
                    self.report({"ERROR"}, f"Failed to query server queue: {q_err}")
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name == "SERVER_DELETE" and jid:
                ok, msg = comfy_delete_queue_items(server_url, [jid])
                if not ok:
                    self.report({"ERROR"}, msg)
                q_ok, q_run, q_pend, q_err = comfy_get_queue(server_url)
                if q_ok:
                    STATE.server_queue_running = q_run
                    STATE.server_queue_pending = q_pend
                    STATE.server_queue_error = ""
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name == "SERVER_CLEAR":
                ok, msg = comfy_clear_queue(server_url)
                self.report({"INFO"} if ok else {"ERROR"}, msg)
                q_ok, q_run, q_pend, q_err = comfy_get_queue(server_url)
                if q_ok:
                    STATE.server_queue_running = q_run
                    STATE.server_queue_pending = q_pend
                    STATE.server_queue_error = ""
                _tag_redraw_all()
                return {"FINISHED"}

            if act_name == "SERVER_INTERRUPT":
                ok, msg = comfy_interrupt(server_url)
                self.report({"INFO"} if ok else {"ERROR"}, msg)
                q_ok, q_run, q_pend, q_err = comfy_get_queue(server_url)
                if q_ok:
                    STATE.server_queue_running = q_run
                    STATE.server_queue_pending = q_pend
                _tag_redraw_all()
                return {"FINISHED"}

            return {"CANCELLED"}

    class DUMB_IR_PT_comfy_queue(bpy.types.Panel):
        bl_label = "Job Queue"
        bl_idname = "DUMB_IR_PT_comfy_queue"
        bl_space_type = "NODE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Refiner"
        bl_parent_id = "DUMB_IR_PT_comfy_server"

        @classmethod
        def poll(cls, context):
            return is_ours(context)

        def draw(self, context):
            layout = self.layout
            with _DIRECT_QUEUE_LOCK:
                active_id = _DIRECT_ACTIVE_JOB_ID
                queued_specs = list(_DIRECT_QUEUE)

            row = layout.row(align=True)
            row.operator(
                "dumb_ir.queue_action",
                text="Resume" if STATE.queue_paused else "Pause",
                icon="PLAY" if STATE.queue_paused else "PAUSE",
                depress=STATE.queue_paused,
            ).action = "TOGGLE_PAUSE"
            row.operator("dumb_ir.queue_action", text="Clear Done", icon="TRASH").action = "CLEAR_DONE"

            if not active_id and not queued_specs:
                layout.label(text="Local queue is empty", icon="INFO")
            else:
                if active_id:
                    job = next((j for j in STATE.pending_jobs if j.get("id") == active_id), None)
                    box = layout.box()
                    prefix = job.get("filename_prefix", active_id) if job else active_id
                    st = job.get("status_text", "Running...") if job else "Running..."
                    prog = _clamp01(job.get("progress", 0.0)) if job else 0.0
                    r = box.row(align=True)
                    r.label(text=f"Running: {prefix}", icon="TIME")
                    op_c = r.operator("dumb_ir.queue_action", text="", icon="CANCEL")
                    op_c.action = "CANCEL"
                    op_c.job_id = active_id
                    try:
                        box.progress(factor=prog, type="BAR", text=f"{st} ({int(prog * 100)}%)")
                    except AttributeError:
                        box.label(text=f"{st} ({int(prog * 100)}%)")

                for qi, spec in enumerate(queued_specs):
                    qid = spec.get("id", "")
                    box = layout.box()
                    r = box.row(align=True)
                    r.label(text=f"#{qi + 1}  {spec.get('filename_prefix', qid)}")
                    sub_up = r.row(align=True)
                    sub_up.enabled = (qi > 0)
                    op_u = sub_up.operator("dumb_ir.queue_action", text="", icon="TRIA_UP")
                    op_u.action = "MOVE_UP"
                    op_u.job_id = qid
                    sub_dn = r.row(align=True)
                    sub_dn.enabled = (qi < len(queued_specs) - 1)
                    op_d = sub_dn.operator("dumb_ir.queue_action", text="", icon="TRIA_DOWN")
                    op_d.action = "MOVE_DOWN"
                    op_d.job_id = qid
                    op_x = r.operator("dumb_ir.queue_action", text="", icon="X")
                    op_x.action = "CANCEL"
                    op_x.job_id = qid

            layout.separator()
            srow = layout.row(align=True)
            srow.label(
                text=f"Server Queue ({len(STATE.server_queue_running)} run / {len(STATE.server_queue_pending)} pend)",
                icon="WORLD",
            )
            srow.operator("dumb_ir.queue_action", text="", icon="FILE_REFRESH").action = "SERVER_REFRESH"
            srow.operator("dumb_ir.queue_action", text="", icon="TRASH").action = "SERVER_CLEAR"

            if STATE.server_queue_error:
                layout.label(text=f"Queue err: {STATE.server_queue_error[:40]}", icon="ERROR")
            elif not STATE.server_queue_running and not STATE.server_queue_pending:
                layout.label(text="Server queue is empty", icon="INFO")
            else:
                for item in STATE.server_queue_running:
                    box = layout.box()
                    r = box.row(align=True)
                    r.label(text=f"Running #{item['number']}: {item['label']}", icon="PLAY")
                    r.operator("dumb_ir.queue_action", text="", icon="CANCEL").action = "SERVER_INTERRUPT"
                for item in STATE.server_queue_pending:
                    box = layout.box()
                    r = box.row(align=True)
                    r.label(text=f"#{item['number']}  {item['label']}")
                    op_del = r.operator("dumb_ir.queue_action", text="", icon="X")
                    op_del.action = "SERVER_DELETE"
                    op_del.job_id = item["prompt_id"]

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
            layout.operator("dumb_ir.save_psd", text="Save Layered PSD...", icon="IMAGE_DATA")

    class DUMB_IR_MT_menu_layer(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_layer"
        bl_label = "Layer"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.add_image_layer", text="Add Image Layer...", icon="ADD")
            layout.operator("dumb_ir.layer_action", text="New Sketch Layer", icon="GREASEPENCIL").action = "ADD_PAINT"
            layout.operator("dumb_ir.layer_action", text="New Solid Fill Layer", icon="COLOR").action = "ADD_SOLID"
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
            layout.operator("dumb_ir.submit_refine", text="Refine Active Frame", icon="SHADERFX")
            layout.operator("dumb_ir.locate_outputs", text="Scan Output Folder & Load", icon="VIEWZOOM")
            layout.separator()
            layout.operator("dumb_ir.sync_comp", text="Sync Compositor Graph", icon="NODETREE")

    class DUMB_IR_MT_menu_view(bpy.types.Menu):
        bl_idname = "DUMB_IR_MT_menu_view"
        bl_label = "View"

        def draw(self, context):
            layout = self.layout
            layout.operator("dumb_ir.fit_view", text="Fit View (F)", icon="ZOOM_ALL")
            layout.operator("dumb_ir.toggle_before_after", text="Before / After (\\)", icon="IMAGE_ALPHA")
            layout.operator("dumb_ir.toggle_overlays", text="Show Overlays (O)", icon="OVERLAY", depress=STATE.show_overlays)
            layout.operator("dumb_ir.toggle_masks", text="Show Masks (Shift+M)", icon="MOD_MASK", depress=STATE.show_masks)

    # -----------------------------------------------------------------------
    # Tree, Handlers, Keymaps & Registration
    # -----------------------------------------------------------------------

    class DUMB_ImageRefinerTree(bpy.types.NodeTree):
        bl_idname = TREE_ID
        bl_label = "Image Refiner"
        bl_icon = "IMAGE_RGB_ALPHA"

    _CLASSES = (
        DUMB_ImageRefinerTree,
        DUMB_IR_PromptTemplateItem,
        DUMB_IR_LayerUIItem,
        DUMB_IR_SceneProps,
        DUMB_IR_UL_layers,
        DUMB_IR_UL_prompt_templates,
        DUMB_IR_OT_prompt_template_action,
        DUMB_IR_OT_hover,
        DUMB_IR_OT_wheel,
        DUMB_IR_OT_click,
        DUMB_IR_OT_key,
        DUMB_IR_OT_brush_radial,
        DUMB_IR_OT_set_tool,
        DUMB_IR_OT_fit_view,
        DUMB_IR_OT_undo_redo,
        DUMB_IR_OT_toggle_before_after,
        DUMB_IR_OT_toggle_overlays,
        DUMB_IR_OT_toggle_masks,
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
        DUMB_IR_OT_save_psd,
        DUMB_IR_OT_locate_outputs,
        DUMB_IR_OT_pick_job_output,
        DUMB_IR_OT_refresh_pools,
        DUMB_IR_OT_test_comfy_server,
        DUMB_IR_OT_create_pbr_material,
        DUMB_IR_OT_submit_refine,
        DUMB_IR_PT_layers,
        DUMB_IR_PT_transform,
        DUMB_IR_PT_mask,
        DUMB_IR_OT_pick_swatch,
        DUMB_IR_PT_paint,
        DUMB_IR_PT_comfy,
        DUMB_IR_PT_refine_settings,
        DUMB_IR_OT_comfy_refresh_stats,
        DUMB_IR_OT_comfy_interrupt,
        DUMB_IR_OT_comfy_free_vram,
        DUMB_IR_OT_comfy_open_in_browser,
        DUMB_IR_OT_comfy_check_workflow,
        DUMB_IR_OT_comfy_install_nodes,
        DUMB_IR_PT_comfy_server,
        DUMB_IR_OT_queue_action,
        DUMB_IR_PT_comfy_queue,
        DUMB_IR_MT_menu_image,
        DUMB_IR_MT_menu_layer,
        DUMB_IR_MT_menu_refine,
        DUMB_IR_MT_menu_view,
    )

    @persistent
    def _on_load_pre(_dummy):
        global _SUBMIT_PREFS_LOADED
        _SUBMIT_PREFS_LOADED = False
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
        _add("dumb_ir.key", "P", "PRESS", head=True, action="TOOL_PAINT")
        _add("dumb_ir.key", "M", "PRESS", head=True, action="TOOL_MASK_PAINT")
        _add("dumb_ir.key", "Z", "PRESS", ctrl=True, head=True, action="PAINT_UNDO")
        _add("dumb_ir.key", "Z", "PRESS", ctrl=True, shift=True, head=True, action="PAINT_REDO")
        _add("dumb_ir.key", "X", "PRESS", head=True, action="FLIP_BRUSH")
        _add("dumb_ir.key", "LEFT_BRACKET", "PRESS", head=True, action="BRACKET_LEFT")
        _add("dumb_ir.key", "RIGHT_BRACKET", "PRESS", head=True, action="BRACKET_RIGHT")
        _add("dumb_ir.brush_radial", "F", "PRESS", head=True, mode="RADIUS")
        _add("dumb_ir.brush_radial", "F", "PRESS", shift=True, head=True, mode="STRENGTH")
        _add("dumb_ir.brush_radial", "F", "PRESS", ctrl=True, head=True, mode="HARDNESS")
        _add("dumb_ir.key", "HOME", "PRESS", head=True, action="FIT")
        _add("dumb_ir.key", "BACK_SLASH", "PRESS", head=True, action="BEFORE_AFTER")
        _add("dumb_ir.key", "O", "PRESS", head=True, action="TOGGLE_OVERLAYS")
        _add("dumb_ir.key", "M", "PRESS", shift=True, head=True, action="TOGGLE_MASKS")
        _add("dumb_ir.key", "ESC", "PRESS", head=True, action="CLEAR_BOX")
        _add("dumb_ir.key", "T", "PRESS", head=True, action="NOOP")

    def register():
        global _DRAW_HANDLE
        rebind_spaces = []
        try:
            wm = getattr(bpy.context, "window_manager", None)
            if wm is not None:
                for win in wm.windows:
                    for area in win.screen.areas:
                        if area.type == "NODE_EDITOR":
                            sp = area.spaces.active
                            if sp is not None and getattr(sp, "tree_type", "") == TREE_ID:
                                rebind_spaces.append(sp)
        except Exception:
            pass

        prev_unreg = bpy.app.driver_namespace.get("_dumb_ir_unregister")
        if callable(prev_unreg):
            try:
                prev_unreg()
            except Exception:
                pass

        for cls in _CLASSES:
            bpy.utils.register_class(cls)

        for sp in rebind_spaces:
            try:
                sp.tree_type = TREE_ID
            except Exception:
                pass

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
        global _WET_SIM_RUNNING
        _WET_SIM_RUNNING = False
        STATE.tex_cache.clear()
        STATE.mask_arrays.clear()
        STATE.mask_textures.clear()
        STATE.mask_overlay_textures.clear()
        STATE.paint_arrays.clear()
        STATE.paint_textures.clear()
        STATE.wet_canvases.clear()
        for wc_gpu in STATE.wet_gpu_canvases.values():
            try:
                wc_gpu.free()
            except Exception:
                pass
        STATE.wet_gpu_canvases.clear()
        STATE.paint_undo.clear()
        STATE.paint_redo.clear()
        _cleanup_all_temp_images()

        _ACTIVATED_UI_AREAS.clear()
        dumb_ui.unregister_hide_regions(TREE_ID)

        for t_fn in (_auto_check_tick, _direct_worker_tick, _wet_sim_tick):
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
