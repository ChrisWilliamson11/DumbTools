# Tooltip: Edit ComfyUI workflow presets and submit parallel image outputs to Deadline
"""
Comfy2Deadline - Blender panel & workflow patcher for submitting ComfyUI jobs to Thinkbox Deadline.
"""

import copy
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import textwrap
import time

try:
    import bpy
    import bpy.utils.previews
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
    from bpy_extras.io_utils import ImportHelper
except ImportError:
    bpy = None
    persistent = None


# ---------------------------------------------------------------------------
# Pure-Python ComfyUI Workflow & Preset Engine (importable without bpy)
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
    "ComfySwitchNode": ["switch"],
}


def _wrap_widget_value(value):
    if isinstance(value, list):
        return {"__value__": value}
    return value


def convert_ui_workflow_to_api(wf_data):
    """Convert a ComfyUI UI workflow dict into ComfyUI API prompt format (or deep-copy if already API)."""
    if not isinstance(wf_data, dict):
        raise ValueError("Workflow JSON must be a dictionary.")

    if "nodes" not in wf_data:
        return copy.deepcopy(wf_data)

    nodes_list = wf_data.get("nodes", [])
    links_list = wf_data.get("links", [])

    link_map = {}
    for link in links_list:
        if isinstance(link, (list, tuple)) and len(link) >= 5:
            link_id = link[0]
            origin_id = str(link[1])
            origin_slot = int(link[2])
            link_map[link_id] = [origin_id, origin_slot]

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
                ordered_names = COMMON_WIDGET_ORDER.get(ntype)
                if ordered_names:
                    for key, val in zip(ordered_names, widgets_vals):
                        if key in NON_SERIALIZED_WIDGET_KEYS:
                            continue
                        inputs[key] = _wrap_widget_value(copy.deepcopy(val))

        for inp in node.get("inputs", []):
            inp_name = inp.get("name")
            link_id = inp.get("link")
            if inp_name and link_id is not None and link_id in link_map:
                origin_id, origin_slot = link_map[link_id]
                if origin_id not in skipped_ids:
                    inputs[inp_name] = [origin_id, origin_slot]

        entry = {
            "inputs": inputs,
            "class_type": ntype,
        }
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
            if ctype in ("PrimitiveStringMultiline", "PrimitiveString") and ("user" in title or "prompt" in title) and "system" not in title and "task" not in title:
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
        if not fname.lower().endswith(".json"):
            continue
        if fname.lower().endswith(".preset.json"):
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
                print(f"Comfy2Deadline: Failed to load preset sidecar '{sidecar_path}': {exc}")

        try:
            with open(wf_path, "r", encoding="utf-8") as f:
                wf_data = json.load(f)
            preset = auto_detect_preset(wf_data, fname)
            preset["workflow_path"] = wf_path
            preset["sidecar_path"] = None
            presets.append(preset)
        except Exception as exc:
            print(f"Comfy2Deadline: Failed to inspect workflow '{wf_path}': {exc}")

    return presets


def extract_preset_defaults(wf_data, preset):
    """Extract default prompt and extra_param values from a template workflow."""
    api = convert_ui_workflow_to_api(wf_data)
    defaults = {"prompt": "", "filename_prefix": "comfy_edit", "extra_params": {}}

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
):
    """Convert wf_data to API format and apply prompt, source, reference images, output prefix, and extra params."""
    api_prompt = convert_ui_workflow_to_api(wf_data)

    # 1. Prompt
    prompt_spec = preset.get("prompt")
    if prompt_spec and prompt_text is not None:
        nid = str(prompt_spec["node_id"])
        inp = prompt_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Prompt node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = prompt_text

    # 2. Source image (<Picture 1>)
    source_spec = preset.get("source_image")
    if source_spec and source_image_filename:
        nid = str(source_spec["node_id"])
        inp = source_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Source image node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = source_image_filename

    # 3. Optional additional reference images (<Picture 2>, <Picture 3>, ...)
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

    # 4. Extra preset parameters (e.g., megapixels, enable_pe)
    if extra_param_values:
        for param in preset.get("extra_params", []):
            key = param.get("key")
            if key not in extra_param_values:
                continue
            nid = str(param["node_id"])
            inp = param["input_name"]
            if nid in api_prompt:
                api_prompt[nid]["inputs"][inp] = extra_param_values[key]

    # 5. Output filename prefix
    out_spec = preset.get("output")
    if out_spec and filename_prefix:
        nid = str(out_spec["node_id"])
        inp = out_spec["input_name"]
        if nid not in api_prompt:
            raise ValueError(f"Output node ID '{nid}' not found in workflow.")
        api_prompt[nid]["inputs"][inp] = filename_prefix

    return api_prompt


def _set_ui_node_widget(node, input_name, value):
    """Update a UI node's widget value in both widgets_values_named and widgets_values."""
    widgets_named = node.get("widgets_values_named")
    widgets_vals = node.get("widgets_values")
    if isinstance(widgets_named, dict):
        keys = list(widgets_named.keys())
        widgets_named[input_name] = value
        if isinstance(widgets_vals, list) and input_name in keys:
            idx = keys.index(input_name)
            if 0 <= idx < len(widgets_vals):
                widgets_vals[idx] = value
        return
    if isinstance(widgets_vals, dict):
        widgets_vals[input_name] = value
        return
    if isinstance(widgets_vals, list):
        ordered = COMMON_WIDGET_ORDER.get(node.get("type", ""))
        if ordered and input_name in ordered:
            idx = ordered.index(input_name)
            if 0 <= idx < len(widgets_vals):
                widgets_vals[idx] = value


def build_patched_ui_workflow(
    wf_data,
    preset,
    prompt_text,
    source_image_filename,
    ref_image_filenames,
    filename_prefix,
    extra_param_values=None,
):
    """Patch a ComfyUI UI-format workflow (nodes/links) for opening directly in the ComfyUI GUI."""
    if not isinstance(wf_data, dict) or "nodes" not in wf_data:
        return build_patched_api_workflow(
            wf_data=wf_data,
            preset=preset,
            prompt_text=prompt_text,
            source_image_filename=source_image_filename,
            ref_image_filenames=ref_image_filenames,
            filename_prefix=filename_prefix,
            extra_param_values=extra_param_values,
        )

    ui_wf = copy.deepcopy(wf_data)
    nodes_list = ui_wf.setdefault("nodes", [])
    links_list = ui_wf.setdefault("links", [])
    nodes_by_id = {str(n.get("id")): n for n in nodes_list if isinstance(n, dict) and "id" in n}

    # 1. Prompt
    prompt_spec = preset.get("prompt")
    if prompt_spec and prompt_text is not None:
        nid = str(prompt_spec["node_id"])
        if nid not in nodes_by_id:
            raise ValueError(f"Prompt node ID '{nid}' not found in workflow.")
        _set_ui_node_widget(nodes_by_id[nid], prompt_spec["input_name"], prompt_text)

    # 2. Source image (<Picture 1>)
    source_spec = preset.get("source_image")
    if source_spec and source_image_filename:
        nid = str(source_spec["node_id"])
        if nid not in nodes_by_id:
            raise ValueError(f"Source image node ID '{nid}' not found in workflow.")
        _set_ui_node_widget(nodes_by_id[nid], source_spec["input_name"], source_image_filename)

    # 3. Optional additional reference images (<Picture 2>, <Picture 3>, ...)
    ref_cfg = preset.get("reference_images") or {}
    targets = ref_cfg.get("targets") or []
    max_count = int(ref_cfg.get("max_count", len(ref_image_filenames)))
    if ref_image_filenames:
        if not targets:
            raise ValueError("This workflow preset does not support additional reference images.")
        if len(ref_image_filenames) > max_count:
            raise ValueError(f"At most {max_count} reference images are supported by this preset.")

        max_nid = max((int(n.get("id", 0)) for n in nodes_list if isinstance(n, dict)), default=0)
        max_lid = max((int(l[0]) for l in links_list if isinstance(l, (list, tuple)) and l), default=0)
        max_order = max((int(n.get("order", 0)) for n in nodes_list if isinstance(n, dict)), default=0)

        next_nid = max(int(ui_wf.get("last_node_id", 0)), max_nid) + 1
        next_lid = max(int(ui_wf.get("last_link_id", 0)), max_lid) + 1
        next_order = max_order + 1

        src_pos = [50, 680]
        if source_spec and str(source_spec.get("node_id")) in nodes_by_id:
            raw_pos = nodes_by_id[str(source_spec["node_id"])].get("pos")
            if isinstance(raw_pos, (list, tuple)) and len(raw_pos) >= 2:
                src_pos = [raw_pos[0], raw_pos[1]]

        for idx, ref_name in enumerate(ref_image_filenames):
            new_nid = next_nid
            next_nid += 1
            order_val = next_order
            next_order += 1
            token = format_image_token(preset, idx + 2)

            new_node = {
                "id": new_nid,
                "type": "LoadImage",
                "pos": [src_pos[0], src_pos[1] + 450 * (idx + 1)],
                "size": [430, 410],
                "flags": {},
                "order": order_val,
                "mode": 0,
                "inputs": [],
                "outputs": [
                    {"name": "IMAGE", "type": "IMAGE", "links": []},
                    {"name": "MASK", "type": "MASK", "links": None},
                ],
                "title": f"Load Image ({token})",
                "properties": {"Node name for S&R": "LoadImage"},
                "widgets_values": [ref_name, "image"],
                "widgets_values_named": {"image": ref_name, "upload": "image"},
            }

            for target in targets:
                t_nid = str(target["node_id"])
                if t_nid not in nodes_by_id:
                    raise ValueError(f"Reference target node ID '{t_nid}' not found in workflow.")
                t_node = nodes_by_id[t_nid]
                t_inputs = t_node.setdefault("inputs", [])
                slot_name = f"{target['input_prefix']}{int(target.get('start_index', 2)) + idx}"

                link_id = next_lid
                next_lid += 1

                target_slot_idx = None
                for i, inp in enumerate(t_inputs):
                    if isinstance(inp, dict) and inp.get("name") == slot_name:
                        inp["link"] = link_id
                        target_slot_idx = i
                        break
                if target_slot_idx is None:
                    t_inputs.append({"name": slot_name, "shape": 7, "type": "IMAGE", "link": link_id})
                    target_slot_idx = len(t_inputs) - 1

                new_node["outputs"][0]["links"].append(link_id)
                links_list.append([link_id, new_nid, 0, int(t_node["id"]), target_slot_idx, "IMAGE"])

            nodes_list.append(new_node)
            nodes_by_id[str(new_nid)] = new_node

        ui_wf["last_node_id"] = next_nid - 1
        ui_wf["last_link_id"] = next_lid - 1

    # 4. Extra preset parameters (e.g., megapixels, enable_pe)
    if extra_param_values:
        for param in preset.get("extra_params", []):
            key = param.get("key")
            if key not in extra_param_values:
                continue
            nid = str(param["node_id"])
            if nid in nodes_by_id:
                _set_ui_node_widget(nodes_by_id[nid], param["input_name"], extra_param_values[key])

    # 5. Output filename prefix
    out_spec = preset.get("output")
    if out_spec and filename_prefix:
        nid = str(out_spec["node_id"])
        if nid not in nodes_by_id:
            raise ValueError(f"Output node ID '{nid}' not found in workflow.")
        _set_ui_node_widget(nodes_by_id[nid], out_spec["input_name"], filename_prefix)

    return ui_wf


def format_image_token(preset, index_1based):
    """Return the prompt token for the Nth image (e.g. '<Picture 1>', '<Picture 2>')."""
    ref_cfg = (preset or {}).get("reference_images") or {}
    fmt = ref_cfg.get("token_format") or "<Picture {n}>"
    try:
        return fmt.format(n=int(index_1based))
    except Exception:
        return f"<Picture {int(index_1based)}>"


def order_pools(pools):
    """Put real pools first in original order, placing 'none' last (or ['none'] if empty)."""
    cleaned = []
    seen = set()
    for p in pools or []:
        name = (p or "").strip()
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    real = [p for p in cleaned if p.lower() != "none"]
    nones = [p for p in cleaned if p.lower() == "none"]
    ordered = real + nones
    return ordered or ["none"]


def read_image_dimensions(filepath):
    """Read (width, height) from PNG/JPEG/WEBP/BMP/GIF/TIFF headers without loading pixels."""
    if not filepath or not os.path.isfile(filepath):
        return None
    try:
        with open(filepath, "rb") as f:
            head = f.read(32)
            if len(head) < 10:
                return None

            # PNG
            if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
                w, h = struct.unpack(">II", head[16:24])
                return (w, h) if w > 0 and h > 0 else None

            # GIF
            if head[:6] in (b"GIF87a", b"GIF89a"):
                w, h = struct.unpack("<HH", head[6:10])
                return (w, h) if w > 0 and h > 0 else None

            # BMP
            if head[:2] == b"BM" and len(head) >= 26:
                dib_size = struct.unpack("<I", head[14:18])[0]
                if dib_size == 12:
                    w, h = struct.unpack("<HH", head[18:22])
                else:
                    w, h = struct.unpack("<ii", head[18:26])
                    h = abs(h)
                return (w, h) if w > 0 and h > 0 else None

            # WEBP
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                chunk = head[12:16]
                if chunk == b"VP8 " and len(head) >= 30:
                    w = struct.unpack("<H", head[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", head[28:30])[0] & 0x3FFF
                    return (w, h) if w > 0 and h > 0 else None
                if chunk == b"VP8L" and len(head) >= 25:
                    b0, b1, b2, b3 = head[21:25]
                    w = 1 + (((b1 & 0x3F) << 8) | b0)
                    h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
                    return (w, h) if w > 0 and h > 0 else None
                if chunk == b"VP8X" and len(head) >= 30:
                    w = 1 + int.from_bytes(head[24:27], "little")
                    h = 1 + int.from_bytes(head[27:30], "little")
                    return (w, h) if w > 0 and h > 0 else None

            # JPEG
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                sof_markers = {
                    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
                }
                while True:
                    b = f.read(1)
                    while b == b"\xff":
                        b = f.read(1)
                    if not b:
                        break
                    marker = b[0]
                    if marker in (0xD8, 0xD9, 0x00) or (0xD0 <= marker <= 0xD7):
                        continue
                    seg_len_bytes = f.read(2)
                    if len(seg_len_bytes) < 2:
                        break
                    seg_len = struct.unpack(">H", seg_len_bytes)[0]
                    if marker in sof_markers:
                        data = f.read(5)
                        if len(data) == 5:
                            h, w = struct.unpack(">HH", data[1:5])
                            return (w, h) if w > 0 and h > 0 else None
                        break
                    if seg_len < 2:
                        break
                    f.seek(seg_len - 2, os.SEEK_CUR)

            # TIFF
            if head[:4] in (b"II*\x00", b"MM\x00*"):
                endian = "<" if head[:2] == b"II" else ">"
                ifd_offset = struct.unpack(endian + "I", head[4:8])[0]
                f.seek(ifd_offset)
                count_bytes = f.read(2)
                if len(count_bytes) == 2:
                    num_entries = struct.unpack(endian + "H", count_bytes)[0]
                    w = h = None
                    for _ in range(num_entries):
                        entry = f.read(12)
                        if len(entry) < 12:
                            break
                        tag, typ, _cnt = struct.unpack(endian + "HHI", entry[:8])
                        if tag in (256, 257):
                            val = struct.unpack(endian + ("H" if typ == 3 else "I"), entry[8:10] if typ == 3 else entry[8:12])[0]
                            if tag == 256:
                                w = val
                            else:
                                h = val
                    if w and h:
                        return (w, h)
    except Exception:
        return None
    return None


def compute_output_dimensions(src_w, src_h, megapixels, multiple=32):
    """Match ComfyUI ResizeImageMaskNode ('scale total pixels' -> 'scale to multiple')."""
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


# ---------------------------------------------------------------------------
# Blender UI, Staging & Deadline Integration
# ---------------------------------------------------------------------------

if bpy is not None:
    _ENUM_PRESETS_CACHE = [("NONE", "No Presets Found", "No workflow JSON files found in Assets/ComfyWorkflows")]
    _ENUM_POOLS_CACHE = [("none", "none", "Default pool")]
    _PRESET_OBJECTS = {}
    _CACHED_POOLS = None
    _PREVIEW_COLLECTION = None
    _MAX_PREVIEW_CACHE = 64
    _IMAGE_DIM_CACHE = {}
    _SUPPRESS_ENUM_CALLBACKS = False

    def _ensure_preview_collection():
        global _PREVIEW_COLLECTION
        if _PREVIEW_COLLECTION is None:
            _PREVIEW_COLLECTION = bpy.utils.previews.new()
        return _PREVIEW_COLLECTION

    def _clear_preview_collection():
        global _PREVIEW_COLLECTION
        if _PREVIEW_COLLECTION is not None:
            try:
                bpy.utils.previews.remove(_PREVIEW_COLLECTION)
            except Exception:
                pass
            _PREVIEW_COLLECTION = None

    def _get_file_preview_icon_id(filepath):
        if not filepath:
            return 0
        try:
            abs_path = bpy.path.abspath(filepath)
        except Exception:
            abs_path = filepath
        if not abs_path or not os.path.isfile(abs_path):
            return 0
        try:
            mtime = int(os.path.getmtime(abs_path))
        except OSError:
            mtime = 0
        pcoll = _ensure_preview_collection()
        key = f"{abs_path}|{mtime}"
        if key not in pcoll:
            if len(pcoll) >= _MAX_PREVIEW_CACHE:
                pcoll.clear()
            try:
                pcoll.load(key, abs_path, "IMAGE")
            except Exception:
                return 0
        return pcoll[key].icon_id

    def _get_image_preview_icon_id(mode, filepath, blender_image):
        if mode == "FILE":
            return _get_file_preview_icon_id(filepath)
        if mode == "BLENDER_IMAGE" and blender_image is not None:
            if blender_image.filepath and not blender_image.packed_file and not blender_image.is_dirty:
                file_icon = _get_file_preview_icon_id(blender_image.filepath)
                if file_icon:
                    return file_icon
            try:
                prev = blender_image.preview_ensure()
                return prev.icon_id if prev else 0
            except Exception:
                return 0
        if mode == "RENDER_RESULT":
            img = bpy.data.images.get("Render Result")
            if img is not None:
                try:
                    prev = img.preview_ensure()
                    return prev.icon_id if prev else 0
                except Exception:
                    return 0
        return 0

    def _draw_image_preview_and_token(container, icon_id, token, scale=5.0):
        col = container.column(align=True)
        if icon_id:
            col.template_icon(icon_value=icon_id, scale=scale)
        row = col.row()
        row.alignment = "CENTER"
        row.label(text=token)

    def _get_cached_file_dimensions(filepath):
        if not filepath:
            return None
        try:
            abs_path = bpy.path.abspath(filepath)
        except Exception:
            abs_path = filepath
        if not abs_path or not os.path.isfile(abs_path):
            return None
        try:
            mtime = int(os.path.getmtime(abs_path))
        except OSError:
            mtime = 0
        key = (abs_path, mtime)
        if key not in _IMAGE_DIM_CACHE:
            if len(_IMAGE_DIM_CACHE) >= 128:
                _IMAGE_DIM_CACHE.clear()
            _IMAGE_DIM_CACHE[key] = read_image_dimensions(abs_path)
        return _IMAGE_DIM_CACHE[key]

    def _get_source_image_dimensions(settings, scene):
        mode = settings.source_mode
        if mode == "FILE":
            return _get_cached_file_dimensions(settings.source_image_path)
        if mode == "BLENDER_IMAGE" and settings.source_blender_image is not None:
            img = settings.source_blender_image
            try:
                w, h = int(img.size[0]), int(img.size[1])
                if w > 0 and h > 0:
                    return (w, h)
            except Exception:
                pass
            if img.filepath:
                return _get_cached_file_dimensions(img.filepath)
            return None
        if mode == "RENDER_RESULT" and scene is not None:
            try:
                pct = scene.render.resolution_percentage / 100.0
                w = max(1, int(round(scene.render.resolution_x * pct)))
                h = max(1, int(round(scene.render.resolution_y * pct)))
                return (w, h)
            except Exception:
                return None
        return None

    def _draw_wrapped_text(container, text, width=48, max_lines=8):
        lines = []
        for raw_line in text.splitlines() or [""]:
            if not raw_line.strip():
                lines.append("")
                continue
            wrapped = textwrap.wrap(raw_line, width=width, break_long_words=True, break_on_hyphens=False)
            lines.extend(wrapped or [""])
        truncated = len(lines) > max_lines
        col = container.column(align=True)
        col.scale_y = 0.75
        for line in lines[:max_lines]:
            col.label(text=line if line else " ")
        if truncated:
            col.label(text=f"... ({len(lines) - max_lines} more line(s))")

    def _resolve_ext_root():
        getter = globals().get("get_ext_root")
        if callable(getter):
            return getter()
        if "__file__" in globals():
            # Scripts/Startup/Comfy2Deadline.py -> repo root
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
        candidates = [
            _get_pools_cache_path(),
            os.path.join(_get_config_dir(), "blender_deadline_pools.json"),
        ]
        for path in candidates:
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    pools = data.get("pools")
                    if isinstance(pools, list) and pools:
                        ordered = order_pools(pools)
                        if any(p.lower() != "none" for p in ordered):
                            return ordered
                except Exception:
                    pass
        return None

    def _save_pools_cache(pools):
        try:
            ordered = order_pools(pools)
            with open(_get_pools_cache_path(), "w", encoding="utf-8") as f:
                json.dump({"pools": ordered, "timestamp": time.time()}, f)
        except Exception as exc:
            print(f"Comfy2Deadline: Failed to save pools cache: {exc}")

    def _query_deadline_pools_from_server():
        deadline_cmd = _get_deadline_path()
        env = _create_clean_deadline_environment()
        try:
            res = subprocess.run(
                [deadline_cmd, "-GetPoolNames"],
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                timeout=20,
            )
            if res.returncode == 0:
                pools = [p.strip() for p in res.stdout.splitlines() if p.strip()]
                if pools:
                    return order_pools(pools)
        except Exception as exc:
            print(f"Comfy2Deadline: Failed to query Deadline pools: {exc}")
        return ["none"]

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

    def get_preset_items(self, context):
        if not _PRESET_OBJECTS:
            _refresh_preset_cache()
        return _ENUM_PRESETS_CACHE

    def get_pool_items(self, context):
        global _ENUM_POOLS_CACHE, _CACHED_POOLS
        if _CACHED_POOLS is None:
            _CACHED_POOLS = _load_pools_cache() or ["none"]
        _CACHED_POOLS = order_pools(_CACHED_POOLS)
        _ENUM_POOLS_CACHE = [(p, p, f"Submit to Deadline pool '{p}'") for p in _CACHED_POOLS]
        return _ENUM_POOLS_CACHE

    def _ensure_first_real_pool(settings):
        pools = order_pools(_CACHED_POOLS or _load_pools_cache() or ["none"])
        first_real = next((p for p in pools if p.lower() != "none"), None)
        if first_real and (not settings.deadline_pool or settings.deadline_pool.lower() == "none"):
            try:
                settings.deadline_pool = first_real
            except Exception:
                pass

    def _restore_saved_enums(settings):
        global _SUPPRESS_ENUM_CALLBACKS
        _SUPPRESS_ENUM_CALLBACKS = True
        try:
            if settings.saved_preset_id and settings.saved_preset_id in _PRESET_OBJECTS:
                try:
                    settings.preset = settings.saved_preset_id
                except Exception:
                    pass
            elif not settings.saved_preset_id and settings.preset and settings.preset != "NONE":
                settings.saved_preset_id = settings.preset

            pool_ids = {item[0] for item in get_pool_items(settings, getattr(bpy, "context", None))}
            if settings.saved_pool_name and settings.saved_pool_name in pool_ids:
                try:
                    settings.deadline_pool = settings.saved_pool_name
                except Exception:
                    pass
            else:
                _ensure_first_real_pool(settings)
                if settings.deadline_pool and settings.deadline_pool.lower() != "none":
                    settings.saved_pool_name = settings.deadline_pool
        finally:
            _SUPPRESS_ENUM_CALLBACKS = False

    def _scene_has_saved_settings(settings):
        return bool(
            settings.is_initialized
            or settings.output_dir
            or settings.source_image_path
            or settings.source_blender_image is not None
            or settings.prompt
            or len(settings.ref_images) > 0
            or settings.saved_preset_id
            or settings.saved_pool_name
            or settings.use_custom_workflow
        )

    def _save_user_prefs(settings):
        try:
            data = {
                "output_dir": settings.output_dir,
                "pool": settings.deadline_pool,
                "priority": settings.job_priority,
            }
            with open(_get_user_config_path(), "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def _load_user_prefs_into_scene(scene):
        path = _get_user_config_path()
        if not os.path.isfile(path) or not scene or not hasattr(scene, "comfy2deadline"):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            s = scene.comfy2deadline
            if not s.output_dir and data.get("output_dir"):
                s.output_dir = data["output_dir"]
            if data.get("priority"):
                s.job_priority = int(data["priority"])
            pool = data.get("pool")
            if pool and pool.lower() != "none":
                s.saved_pool_name = pool
        except Exception:
            pass

    def _restore_or_init_scene(scene):
        if not scene or not hasattr(scene, "comfy2deadline"):
            return
        s = scene.comfy2deadline
        if _scene_has_saved_settings(s):
            _restore_saved_enums(s)
            s.is_initialized = True
        else:
            _load_user_prefs_into_scene(scene)
            _apply_preset_defaults_to_settings(s)
            _restore_saved_enums(s)
            if not s.saved_preset_id and s.preset and s.preset != "NONE":
                s.saved_preset_id = s.preset
            s.is_initialized = True

    def _get_active_preset_and_workflow(settings):
        if settings.use_custom_workflow:
            wf_path = bpy.path.abspath(settings.custom_workflow_path)
            if not wf_path or not os.path.isfile(wf_path):
                raise ValueError(f"Custom workflow file not found: {wf_path}")
            with open(wf_path, "r", encoding="utf-8") as f:
                wf_data = json.load(f)
            stem = os.path.splitext(os.path.basename(wf_path))[0]
            sidecar = os.path.join(os.path.dirname(wf_path), f"{stem}.preset.json")
            if os.path.isfile(sidecar):
                with open(sidecar, "r", encoding="utf-8") as f:
                    preset = json.load(f)
                preset.setdefault("id", stem)
                preset.setdefault("name", stem)
            else:
                preset = auto_detect_preset(wf_data, wf_path)
            preset["workflow_path"] = wf_path
            return preset, wf_data

        if not _PRESET_OBJECTS:
            _refresh_preset_cache()
        preset = _PRESET_OBJECTS.get(settings.preset)
        if not preset:
            raise ValueError("No valid ComfyUI workflow preset selected.")
        wf_path = preset.get("workflow_path", "")
        if not os.path.isfile(wf_path):
            raise ValueError(f"Preset workflow file not found: {wf_path}")
        with open(wf_path, "r", encoding="utf-8") as f:
            wf_data = json.load(f)
        return preset, wf_data

    def _apply_preset_defaults_to_settings(settings):
        try:
            preset, wf_data = _get_active_preset_and_workflow(settings)
            defaults = extract_preset_defaults(wf_data, preset)
            settings.prompt = defaults["prompt"]
            if not settings.filename_prefix or settings.filename_prefix == "comfy_edit":
                settings.filename_prefix = defaults["filename_prefix"]
            ep = defaults["extra_params"]
            if "megapixels" in ep and ep["megapixels"] is not None:
                settings.megapixels = float(ep["megapixels"])
            if "enable_pe" in ep and ep["enable_pe"] is not None:
                settings.enable_pe = bool(ep["enable_pe"])
        except Exception as exc:
            print(f"Comfy2Deadline: Could not load preset defaults: {exc}")

    def on_preset_changed(self, context):
        if _SUPPRESS_ENUM_CALLBACKS:
            return
        self.saved_preset_id = self.preset
        _apply_preset_defaults_to_settings(self)

    def on_pool_changed(self, context):
        if _SUPPRESS_ENUM_CALLBACKS:
            return
        self.saved_pool_name = self.deadline_pool

    def _sanitize_filename(name):
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
        return cleaned or "image.png"

    def _stage_image(mode, filepath, blender_image, dest_prefix, temp_dir, scene):
        """Stage a source or reference image into temp_dir and return the staged file path."""
        if mode == "FILE":
            abs_path = bpy.path.abspath(filepath)
            if not abs_path or not os.path.isfile(abs_path):
                raise ValueError(f"Image file not found: {filepath or '(empty)'}")
            base = _sanitize_filename(os.path.basename(abs_path))
            dest = os.path.join(temp_dir, f"{dest_prefix}_{base}")
            shutil.copy2(abs_path, dest)
            return dest

        if mode == "RENDER_RESULT":
            img = bpy.data.images.get("Render Result")
            if img is None:
                raise ValueError("No 'Render Result' image found in Blender. Render a frame first.")
            dest = os.path.join(temp_dir, f"{dest_prefix}_render_result.png")
            img.save_render(filepath=dest, scene=scene)
            if not os.path.isfile(dest):
                raise ValueError("Failed to save 'Render Result' image (render may be empty).")
            return dest

        if mode == "BLENDER_IMAGE":
            img = blender_image
            if img is None:
                raise ValueError("No Blender image datablock selected.")
            if img.filepath and not img.packed_file and not img.is_dirty:
                abs_path = bpy.path.abspath(img.filepath)
                if os.path.isfile(abs_path):
                    base = _sanitize_filename(os.path.basename(abs_path))
                    dest = os.path.join(temp_dir, f"{dest_prefix}_{base}")
                    shutil.copy2(abs_path, dest)
                    return dest
            safe_name = _sanitize_filename(os.path.splitext(img.name)[0])
            dest = os.path.join(temp_dir, f"{dest_prefix}_{safe_name}.png")
            img.save_render(filepath=dest, scene=scene)
            if not os.path.isfile(dest):
                raise ValueError(f"Failed to export Blender image '{img.name}'.")
            return dest

        raise ValueError(f"Unknown image source mode: {mode}")

    def _get_prompt_text(settings):
        return settings.prompt

    def _resolve_export_image_name(mode, filepath, blender_image, fallback_name):
        if mode == "FILE":
            if filepath:
                abs_path = bpy.path.abspath(filepath)
                return os.path.basename(abs_path) or fallback_name
            return fallback_name
        if mode == "BLENDER_IMAGE" and blender_image is not None:
            if blender_image.filepath:
                return os.path.basename(bpy.path.abspath(blender_image.filepath)) or fallback_name
            return _sanitize_filename(os.path.splitext(blender_image.name)[0]) + ".png"
        if mode == "RENDER_RESULT":
            return "render_result.png"
        return fallback_name

    def _prepare_patched_ui_workflow(context):
        settings = context.scene.comfy2deadline
        preset, wf_data = _get_active_preset_and_workflow(settings)
        prompt_text = _get_prompt_text(settings)

        source_filename = None
        if preset.get("source_image"):
            source_filename = _resolve_export_image_name(
                settings.source_mode,
                settings.source_image_path,
                settings.source_blender_image,
                "source_image.png",
            )

        ref_filenames = [
            _resolve_export_image_name(
                ref_item.source_mode,
                ref_item.filepath,
                ref_item.blender_image,
                f"reference_{idx + 2}.png",
            )
            for idx, ref_item in enumerate(settings.ref_images)
        ]

        extra_values = {
            "megapixels": float(settings.megapixels),
            "enable_pe": bool(settings.enable_pe),
        }
        prefix = (settings.filename_prefix or "comfy_edit").strip()

        return build_patched_ui_workflow(
            wf_data=wf_data,
            preset=preset,
            prompt_text=prompt_text,
            source_image_filename=source_filename,
            ref_image_filenames=ref_filenames,
            filename_prefix=prefix,
            extra_param_values=extra_values,
        )

    def _prepare_patched_workflow_and_images(context, temp_dir):
        settings = context.scene.comfy2deadline
        preset, wf_data = _get_active_preset_and_workflow(settings)
        prompt_text = _get_prompt_text(settings)

        staged_files = []
        source_filename = None
        if preset.get("source_image"):
            src_staged = _stage_image(
                settings.source_mode,
                settings.source_image_path,
                settings.source_blender_image,
                "pic1",
                temp_dir,
                context.scene,
            )
            staged_files.append(src_staged)
            source_filename = os.path.basename(src_staged)

        ref_filenames = []
        for idx, ref_item in enumerate(settings.ref_images):
            ref_staged = _stage_image(
                ref_item.source_mode,
                ref_item.filepath,
                ref_item.blender_image,
                f"pic{idx + 2}",
                temp_dir,
                context.scene,
            )
            staged_files.append(ref_staged)
            ref_filenames.append(os.path.basename(ref_staged))

        extra_values = {
            "megapixels": float(settings.megapixels),
            "enable_pe": bool(settings.enable_pe),
        }

        prefix = (settings.filename_prefix or "comfy_edit").strip()
        api_workflow = build_patched_api_workflow(
            wf_data=wf_data,
            preset=preset,
            prompt_text=prompt_text,
            source_image_filename=source_filename,
            ref_image_filenames=ref_filenames,
            filename_prefix=prefix,
            extra_param_values=extra_values,
        )
        return preset, api_workflow, staged_files

    def _looks_like_network_path(path):
        if not path:
            return False
        norm = path.strip()
        if norm.startswith("\\\\") or norm.startswith("//"):
            return True
        # Mapped network drives on Windows are commonly above C:/D:, though not guaranteed;
        # specifically warn on C:\ or local temp/user paths.
        drive, _ = os.path.splitdrive(norm)
        if drive.upper() in ("C:", "D:"):
            return False
        return bool(drive)

    # -----------------------------------------------------------------------
    # Property Groups
    # -----------------------------------------------------------------------

    class Comfy2DeadlineRefImage(bpy.types.PropertyGroup):
        source_mode: EnumProperty(
            name="Source",
            items=[
                ("FILE", "File", "Load reference image from disk"),
                ("BLENDER_IMAGE", "Blender Image", "Use an image datablock from Blender"),
            ],
            default="FILE",
        )
        filepath: StringProperty(
            name="Reference Image",
            description="Path to reference image file",
            subtype="FILE_PATH",
            default="",
        )
        blender_image: PointerProperty(
            name="Image",
            type=bpy.types.Image,
            description="Blender image datablock to use as reference",
        )

    class Comfy2DeadlineSettings(bpy.types.PropertyGroup):
        preset: EnumProperty(
            name="Workflow Preset",
            description="ComfyUI workflow preset from Assets/ComfyWorkflows",
            items=get_preset_items,
            update=on_preset_changed,
        )
        use_custom_workflow: BoolProperty(
            name="Use Custom Workflow JSON",
            description="Load a custom ComfyUI workflow JSON file instead of a built-in preset",
            default=False,
        )
        custom_workflow_path: StringProperty(
            name="Workflow JSON",
            description="Path to custom ComfyUI workflow JSON",
            subtype="FILE_PATH",
            default="",
        )
        source_mode: EnumProperty(
            name="Source Image Mode",
            items=[
                ("FILE", "File on Disk", "Use an image file from disk (<Picture 1>)"),
                ("BLENDER_IMAGE", "Blender Image", "Use an image datablock in this .blend (<Picture 1>)"),
                ("RENDER_RESULT", "Render Result", "Use Blender's current Render Result (<Picture 1>)"),
            ],
            default="FILE",
        )
        source_image_path: StringProperty(
            name="Source Image",
            description="Primary input image (<Picture 1>)",
            subtype="FILE_PATH",
            default="",
        )
        source_blender_image: PointerProperty(
            name="Blender Image",
            type=bpy.types.Image,
            description="Blender image datablock for <Picture 1>",
        )
        ref_images: CollectionProperty(type=Comfy2DeadlineRefImage)
        prompt: StringProperty(
            name="Prompt",
            description="Prompt / edit instruction (reference images as <Picture 1>, <Picture 2>, ...)",
            default="",
        )
        megapixels: FloatProperty(
            name="Target Megapixels",
            description="Canvas megapixel target (4 MP for fast tests, 16 MP native for MiniMax H3)",
            default=16.0,
            min=1.0,
            max=24.0,
        )
        enable_pe: BoolProperty(
            name="Enable Prompt Enhancer (PE)",
            description="Use Qwen3.5 9B inside the workflow to expand your prompt",
            default=True,
        )
        output_dir: StringProperty(
            name="Output Folder",
            description="Network output directory accessible to all Deadline render nodes (e.g. \\\\server\\share\\renders)",
            subtype="DIR_PATH",
            default="",
        )
        filename_prefix: StringProperty(
            name="Filename Prefix",
            description="Base filename prefix for generated images (each output appends _0001, _0002, ...)",
            default="comfy_edit",
        )
        num_tasks: IntProperty(
            name="Tasks",
            description="Number of parallel Deadline tasks across render nodes",
            default=4,
            min=1,
            max=200,
        )
        batch_size: IntProperty(
            name="Batch Size",
            description="Outputs rendered per Deadline task (keeps ComfyUI models loaded in VRAM across the batch)",
            default=1,
            min=1,
            max=100,
        )
        seed_mode: EnumProperty(
            name="Seed Mode",
            items=[
                ("randomize", "Randomize", "Generate a random seed per output"),
                ("increment", "Increment", "Use Base Seed + (output_index - 1)"),
                ("fixed", "Fixed", "Use the exact Base Seed for all outputs"),
            ],
            default="randomize",
        )
        base_seed: IntProperty(
            name="Base Seed",
            description="Starting seed used when Seed Mode is Increment or Fixed",
            default=42,
            min=0,
            max=2147483647,
        )
        job_name: StringProperty(
            name="Job Name",
            description="Optional Deadline job name (auto-generated if empty)",
            default="",
        )
        deadline_pool: EnumProperty(
            name="Pool",
            description="Deadline pool to submit the ComfyUI job to",
            items=get_pool_items,
            default=0,
            update=on_pool_changed,
        )
        job_priority: IntProperty(
            name="Priority",
            description="Deadline job priority (1-100)",
            default=50,
            min=1,
            max=100,
        )
        submit_suspended: BoolProperty(
            name="Submit Suspended",
            description="Submit the Deadline job in Suspended state",
            default=False,
        )
        last_job_id: StringProperty(
            name="Last Job ID",
            default="",
        )
        is_initialized: BoolProperty(
            default=False,
            options={"HIDDEN"},
        )
        saved_preset_id: StringProperty(
            default="",
            options={"HIDDEN"},
        )
        saved_pool_name: StringProperty(
            default="",
            options={"HIDDEN"},
        )

    # -----------------------------------------------------------------------
    # Operators
    # -----------------------------------------------------------------------

    class COMFY2DEADLINE_OT_refresh_presets(bpy.types.Operator):
        bl_idname = "comfy2deadline.refresh_presets"
        bl_label = "Refresh Presets"
        bl_description = "Rescan Assets/ComfyWorkflows for workflow presets"

        def execute(self, context):
            _refresh_preset_cache()
            self.report({"INFO"}, f"Found {len(_PRESET_OBJECTS)} workflow preset(s).")
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_load_defaults(bpy.types.Operator):
        bl_idname = "comfy2deadline.load_preset_defaults"
        bl_label = "Load Defaults"
        bl_description = "Load default prompt and parameter values from the selected workflow preset"

        def execute(self, context):
            settings = context.scene.comfy2deadline
            _apply_preset_defaults_to_settings(settings)
            self.report({"INFO"}, "Loaded preset defaults.")
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_insert_token(bpy.types.Operator):
        bl_idname = "comfy2deadline.insert_token"
        bl_label = "Insert Image Token"
        bl_description = "Append this image reference token to the prompt"

        token: StringProperty(default="<Picture 1>")

        def execute(self, context):
            settings = context.scene.comfy2deadline
            token = self.token or "<Picture 1>"
            cur = settings.prompt or ""
            if cur and not cur[-1].isspace():
                settings.prompt = f"{cur} {token}"
            else:
                settings.prompt = f"{cur}{token}"
            self.report({"INFO"}, f"Added {token} to prompt")
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_add_ref_image(bpy.types.Operator):
        bl_idname = "comfy2deadline.add_ref_image"
        bl_label = "Add Reference Image"
        bl_description = "Add an optional reference image slot (<Picture 2>, <Picture 3>, ...)"

        def execute(self, context):
            settings = context.scene.comfy2deadline
            settings.ref_images.add()
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_browse_ref_images(bpy.types.Operator, ImportHelper):
        bl_idname = "comfy2deadline.browse_ref_images"
        bl_label = "Add Reference Images..."
        bl_description = "Browse and add one or more reference image files"

        files: CollectionProperty(name="Files", type=bpy.types.OperatorFileListElement)
        directory: StringProperty(subtype="DIR_PATH")
        filter_glob: StringProperty(
            default="*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.tif;*.tiff;*.exr",
            options={"HIDDEN"},
        )

        def execute(self, context):
            settings = context.scene.comfy2deadline
            added = 0
            for elem in self.files:
                fpath = os.path.join(self.directory, elem.name)
                if os.path.isfile(fpath):
                    item = settings.ref_images.add()
                    item.source_mode = "FILE"
                    item.filepath = fpath
                    added += 1
            if added:
                self.report({"INFO"}, f"Added {added} reference image(s).")
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_remove_ref_image(bpy.types.Operator):
        bl_idname = "comfy2deadline.remove_ref_image"
        bl_label = "Remove Reference Image"
        bl_description = "Remove this reference image slot"

        index: IntProperty()

        def execute(self, context):
            settings = context.scene.comfy2deadline
            if 0 <= self.index < len(settings.ref_images):
                settings.ref_images.remove(self.index)
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_move_ref_image(bpy.types.Operator):
        bl_idname = "comfy2deadline.move_ref_image"
        bl_label = "Reorder Reference Image"
        bl_description = "Move reference image up or down (<Picture N> order)"

        index: IntProperty()
        direction: EnumProperty(items=[("UP", "Up", ""), ("DOWN", "Down", "")])

        def execute(self, context):
            settings = context.scene.comfy2deadline
            target = self.index - 1 if self.direction == "UP" else self.index + 1
            if 0 <= self.index < len(settings.ref_images) and 0 <= target < len(settings.ref_images):
                settings.ref_images.move(self.index, target)
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_refresh_pools(bpy.types.Operator):
        bl_idname = "comfy2deadline.refresh_pools"
        bl_label = "Refresh Deadline Pools"
        bl_description = "Fetch available Deadline pools from the server"

        def execute(self, context):
            global _CACHED_POOLS
            pools = _query_deadline_pools_from_server()
            _CACHED_POOLS = pools
            _save_pools_cache(pools)
            _restore_saved_enums(context.scene.comfy2deadline)
            self.report({"INFO"}, f"Pools updated: {', '.join(pools)}")
            return {"FINISHED"}

    class COMFY2DEADLINE_OT_export_workflow(bpy.types.Operator, ImportHelper):
        bl_idname = "comfy2deadline.export_workflow"
        bl_label = "Export ComfyUI Workflow JSON"
        bl_description = "Save the edited ComfyUI UI workflow JSON to disk for opening directly in ComfyUI"

        filename_ext = ".json"
        filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

        def execute(self, context):
            try:
                ui_wf = _prepare_patched_ui_workflow(context)
                with open(self.filepath, "w", encoding="utf-8") as f:
                    json.dump(ui_wf, f, indent=2)
                self.report({"INFO"}, f"Exported ComfyUI workflow to {self.filepath}")
                return {"FINISHED"}
            except Exception as exc:
                self.report({"ERROR"}, f"Export failed: {exc}")
                return {"CANCELLED"}

    class COMFY2DEADLINE_OT_submit(bpy.types.Operator):
        bl_idname = "comfy2deadline.submit"
        bl_label = "Submit to Deadline"
        bl_description = "Patch the workflow, stage images, and submit parallel output tasks to Deadline"

        def execute(self, context):
            settings = context.scene.comfy2deadline
            raw_out_dir = (settings.output_dir or "").strip()
            if not raw_out_dir:
                self.report({"ERROR"}, "Please set an Output Folder (network path) before submitting.")
                return {"CANCELLED"}

            out_dir = os.path.normpath(bpy.path.abspath(raw_out_dir))
            try:
                os.makedirs(out_dir, exist_ok=True)
            except Exception as exc:
                self.report({"ERROR"}, f"Cannot access/create Output Folder '{out_dir}': {exc}")
                return {"CANCELLED"}

            deadline_cmd = _get_deadline_path()
            if not deadline_cmd:
                self.report({"ERROR"}, "Deadline Command Path is not configured in DumbTools Preferences.")
                return {"CANCELLED"}

            try:
                with tempfile.TemporaryDirectory(prefix="comfy2deadline_") as tmp_dir:
                    preset, api_wf, staged_images = _prepare_patched_workflow_and_images(context, tmp_dir)

                    wf_api_path = os.path.join(tmp_dir, "workflow_api.json")
                    with open(wf_api_path, "w", encoding="utf-8") as f:
                        json.dump(api_wf, f, indent=2)

                    blend_stem = (
                        os.path.splitext(os.path.basename(bpy.data.filepath))[0]
                        if bpy.data.filepath
                        else "untitled"
                    )
                    preset_label = preset.get("name", "ComfyUI")
                    job_name = settings.job_name.strip() or f"{blend_stem}_{preset_label}_{settings.filename_prefix}"
                    num_tasks = max(1, int(settings.num_tasks))
                    batch_size = max(1, int(settings.batch_size))
                    total_outputs = num_tasks * batch_size

                    job_info_path = os.path.join(tmp_dir, "job_info.job")
                    plugin_info_path = os.path.join(tmp_dir, "plugin_info.plugin")

                    with open(job_info_path, "w", encoding="utf-8") as f:
                        f.write("Plugin=ComfyUI\n")
                        f.write(f"Name={job_name}\n")
                        f.write(f"Frames=1-{total_outputs}\n")
                        f.write(f"ChunkSize={batch_size}\n")
                        f.write(f"Priority={int(settings.job_priority)}\n")
                        f.write(f"Pool={settings.deadline_pool}\n")
                        if settings.submit_suspended:
                            f.write("InitialStatus=Suspended\n")
                        f.write(f"OutputDirectory0={out_dir}\n")

                    seed_targets = [
                        [str(s["node_id"]), s["input_name"]]
                        for s in (preset.get("seeds") or [])
                        if s.get("node_id") and s.get("input_name")
                    ]
                    out_spec = preset.get("output") or {}
                    out_node_ids = str(out_spec.get("node_id", "")) if out_spec.get("node_id") else ""

                    with open(plugin_info_path, "w", encoding="utf-8") as f:
                        f.write("WorkflowFile=workflow_api.json\n")
                        f.write(f"OutputDirectory={out_dir}\n")
                        f.write(f"FilenamePrefix={settings.filename_prefix.strip() or 'comfy_edit'}\n")
                        f.write(f"SeedMode={settings.seed_mode}\n")
                        f.write(f"BaseSeed={int(settings.base_seed)}\n")
                        if seed_targets:
                            f.write(f"SeedTargetsJson={json.dumps(seed_targets)}\n")
                        if out_node_ids:
                            f.write(f"OutputNodeIds={out_node_ids}\n")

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

                    settings.last_job_id = job_id
                    _save_user_prefs(settings)
                    msg = f"Submitted ComfyUI job '{job_name}' ({total_outputs} outputs: {num_tasks} task(s) x {batch_size}/task)"
                    if job_id:
                        msg += f" - JobID: {job_id}"
                    self.report({"INFO"}, msg)
                    print(f"Comfy2Deadline: {msg}")
                    return {"FINISHED"}

            except Exception as exc:
                self.report({"ERROR"}, f"Comfy2Deadline error: {exc}")
                return {"CANCELLED"}

    # -----------------------------------------------------------------------
    # UI Drawing & Panels
    # -----------------------------------------------------------------------

    def draw_comfy2deadline_ui(layout, context):
        settings = context.scene.comfy2deadline
        active_preset = _PRESET_OBJECTS.get(settings.preset) if not settings.use_custom_workflow else None

        # 1. Preset / Workflow
        box = layout.box()
        box.label(text="Workflow Preset", icon="NODETREE")
        row = box.row(align=True)
        row.enabled = not settings.use_custom_workflow
        row.prop(settings, "preset", text="")
        row.operator("comfy2deadline.refresh_presets", text="", icon="FILE_REFRESH")
        row.operator("comfy2deadline.load_preset_defaults", text="", icon="LOOP_BACK")

        box.prop(settings, "use_custom_workflow")
        if settings.use_custom_workflow:
            box.prop(settings, "custom_workflow_path", text="JSON")

        # 2. Source Image (<Picture 1>)
        src_token = format_image_token(active_preset, 1)
        box = layout.box()
        box.label(text=f"Source Image ({src_token})", icon="IMAGE_DATA")
        box.prop(settings, "source_mode", text="Source")
        if settings.source_mode == "FILE":
            box.prop(settings, "source_image_path", text="Image")
        elif settings.source_mode == "BLENDER_IMAGE":
            box.prop(settings, "source_blender_image", text="Image")
        else:
            has_rr = bpy.data.images.get("Render Result") is not None
            box.label(
                text="Will use current Render Result" if has_rr else "No Render Result yet (render first)",
                icon="INFO" if has_rr else "ERROR",
            )
        src_icon = _get_image_preview_icon_id(settings.source_mode, settings.source_image_path, settings.source_blender_image)
        _draw_image_preview_and_token(box, src_icon, src_token, scale=5.0)

        # 3. Reference Images (<Picture 2>, <Picture 3>, ...)
        box = layout.box()
        header = box.row()
        header.label(text=f"Reference Images ({len(settings.ref_images)})", icon="RENDERLAYERS")
        header.operator("comfy2deadline.browse_ref_images", text="Browse...", icon="FILE_FOLDER")
        header.operator("comfy2deadline.add_ref_image", text="", icon="ADD")

        for idx, item in enumerate(settings.ref_images):
            ref_token = format_image_token(active_preset, idx + 2)
            sub = box.box()
            row = sub.row(align=True)
            row.label(text=ref_token)
            row.prop(item, "source_mode", text="")
            up = row.operator("comfy2deadline.move_ref_image", text="", icon="TRIA_UP")
            up.index = idx
            up.direction = "UP"
            dn = row.operator("comfy2deadline.move_ref_image", text="", icon="TRIA_DOWN")
            dn.index = idx
            dn.direction = "DOWN"
            rm = row.operator("comfy2deadline.remove_ref_image", text="", icon="X")
            rm.index = idx

            if item.source_mode == "FILE":
                sub.prop(item, "filepath", text="File")
            else:
                sub.prop(item, "blender_image", text="Image")
            ref_icon = _get_image_preview_icon_id(item.source_mode, item.filepath, item.blender_image)
            _draw_image_preview_and_token(sub, ref_icon, ref_token, scale=4.5)

        # 4. Prompt & Preset Parameters
        box = layout.box()
        box.label(text="Prompt", icon="TEXT")

        token_row = box.row(align=True)
        token_row.label(text="Tokens:")
        total_imgs = 1 + len(settings.ref_images)
        for img_idx in range(1, total_imgs + 1):
            tok = format_image_token(active_preset, img_idx)
            op = token_row.operator("comfy2deadline.insert_token", text=tok)
            op.token = tok

        box.prop(settings, "prompt", text="")
        if settings.prompt and settings.prompt.strip():
            preview_box = box.box()
            _draw_wrapped_text(preview_box, settings.prompt)

        extra_keys = {p.get("key") for p in (active_preset.get("extra_params", []) if active_preset else [])}
        if "megapixels" in extra_keys or "enable_pe" in extra_keys:
            row = box.row(align=True)
            if "megapixels" in extra_keys:
                row.prop(settings, "megapixels")
            if "enable_pe" in extra_keys:
                row.prop(settings, "enable_pe")

        if "megapixels" in extra_keys:
            src_dims = _get_source_image_dimensions(settings, context.scene)
            if src_dims:
                out_dims = compute_output_dimensions(src_dims[0], src_dims[1], settings.megapixels)
                if out_dims:
                    box.label(
                        text=f"Output: {out_dims[0]} x {out_dims[1]} px (from {src_dims[0]} x {src_dims[1]})",
                        icon="IMAGE_PLANE",
                    )
            else:
                approx_dims = compute_output_dimensions(1000, 1000, settings.megapixels)
                if approx_dims:
                    box.label(
                        text=f"Output: ~{approx_dims[0]} x {approx_dims[1]} px (at 1:1 - load {src_token} for exact size)",
                        icon="IMAGE_PLANE",
                    )

        # 5. Output & Farm Distribution
        box = layout.box()
        box.label(text="Output & Deadline Farm", icon="NETWORK_DRIVE")
        box.prop(settings, "output_dir", text="Output Folder")
        if settings.output_dir and not _looks_like_network_path(bpy.path.abspath(settings.output_dir)):
            warn = box.row()
            warn.label(text="Use a UNC network path (\\\\server\\share\\...) for farm nodes", icon="ERROR")
        box.prop(settings, "filename_prefix", text="Prefix")

        row = box.row(align=True)
        row.prop(settings, "num_tasks")
        row.prop(settings, "batch_size")
        total_outputs = settings.num_tasks * settings.batch_size
        box.label(
            text=f"Total: {total_outputs} output(s) ({settings.num_tasks} task(s) x {settings.batch_size}/task)",
            icon="INFO",
        )
        box.prop(settings, "seed_mode", text="Seed")
        if settings.seed_mode in ("increment", "fixed"):
            box.prop(settings, "base_seed")

        row = box.row(align=True)
        row.prop(settings, "deadline_pool", text="Pool")
        row.operator("comfy2deadline.refresh_pools", text="", icon="FILE_REFRESH")
        row = box.row(align=True)
        row.prop(settings, "job_priority", slider=True)
        row.prop(settings, "submit_suspended")
        box.prop(settings, "job_name", text="Job Name")

        # 6. Actions
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator("comfy2deadline.submit", icon="RENDER_STILL")
        row.operator("comfy2deadline.export_workflow", text="", icon="EXPORT")

        if settings.last_job_id:
            layout.label(text=f"Last Job ID: {settings.last_job_id}", icon="CHECKMARK")

    class RENDER_PT_comfy2deadline(bpy.types.Panel):
        bl_label = "Comfy2Deadline"
        bl_idname = "RENDER_PT_comfy2deadline"
        bl_space_type = "PROPERTIES"
        bl_region_type = "WINDOW"
        bl_context = "render"

        def draw(self, context):
            draw_comfy2deadline_ui(self.layout, context)

    class IMAGE_PT_comfy2deadline(bpy.types.Panel):
        bl_label = "Comfy2Deadline"
        bl_idname = "IMAGE_PT_comfy2deadline"
        bl_space_type = "IMAGE_EDITOR"
        bl_region_type = "UI"
        bl_category = "Comfy2Deadline"

        def draw(self, context):
            draw_comfy2deadline_ui(self.layout, context)

    _CLASSES = (
        Comfy2DeadlineRefImage,
        Comfy2DeadlineSettings,
        COMFY2DEADLINE_OT_refresh_presets,
        COMFY2DEADLINE_OT_load_defaults,
        COMFY2DEADLINE_OT_insert_token,
        COMFY2DEADLINE_OT_add_ref_image,
        COMFY2DEADLINE_OT_browse_ref_images,
        COMFY2DEADLINE_OT_remove_ref_image,
        COMFY2DEADLINE_OT_move_ref_image,
        COMFY2DEADLINE_OT_refresh_pools,
        COMFY2DEADLINE_OT_export_workflow,
        COMFY2DEADLINE_OT_submit,
        RENDER_PT_comfy2deadline,
        IMAGE_PT_comfy2deadline,
    )

    @persistent
    def _comfy2deadline_on_load_post(_dummy):
        for scene in bpy.data.scenes:
            _restore_or_init_scene(scene)

    def _deferred_init():
        global _CACHED_POOLS
        try:
            _refresh_preset_cache()
            cached = _load_pools_cache()
            if not cached or all(p.lower() == "none" for p in cached):
                fetched = _query_deadline_pools_from_server()
                if any(p.lower() != "none" for p in fetched):
                    _CACHED_POOLS = fetched
                    _save_pools_cache(fetched)
            else:
                _CACHED_POOLS = cached

            if bpy.context and bpy.context.scene and hasattr(bpy.context.scene, "comfy2deadline"):
                _restore_saved_enums(bpy.context.scene.comfy2deadline)
        except Exception:
            pass
        return None

    def _remove_existing_load_handlers():
        for h in list(bpy.app.handlers.load_post):
            if getattr(h, "__name__", "") == "_comfy2deadline_on_load_post":
                try:
                    bpy.app.handlers.load_post.remove(h)
                except Exception:
                    pass

    def register():
        global _CACHED_POOLS
        _clear_preview_collection()
        _remove_existing_load_handlers()
        for cls in reversed(_CLASSES):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass
        if hasattr(bpy.types.Scene, "comfy2deadline"):
            try:
                del bpy.types.Scene.comfy2deadline
            except Exception:
                pass

        _ensure_preview_collection()
        _refresh_preset_cache()
        cached_pools = _load_pools_cache()
        if cached_pools:
            _CACHED_POOLS = cached_pools

        for cls in _CLASSES:
            bpy.utils.register_class(cls)

        bpy.types.Scene.comfy2deadline = PointerProperty(type=Comfy2DeadlineSettings)

        if hasattr(bpy, "data") and hasattr(bpy.data, "scenes"):
            for scene in bpy.data.scenes:
                try:
                    _restore_or_init_scene(scene)
                except Exception:
                    pass

        bpy.app.handlers.load_post.append(_comfy2deadline_on_load_post)

        if not _CACHED_POOLS or all(p.lower() == "none" for p in _CACHED_POOLS):
            bpy.app.timers.register(_deferred_init, first_interval=0.1)

    def unregister():
        _clear_preview_collection()
        _remove_existing_load_handlers()
        if hasattr(bpy.types.Scene, "comfy2deadline"):
            del bpy.types.Scene.comfy2deadline
        for cls in reversed(_CLASSES):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass

    register()
    try:
        bpy.ops.wm.call_panel(name="RENDER_PT_comfy2deadline", keep_open=True)
    except Exception:
        pass
