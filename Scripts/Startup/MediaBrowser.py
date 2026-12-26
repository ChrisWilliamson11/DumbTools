# Tooltip: Custom Media Browser editor for reviewing, scrubbing, annotating, and star-rating images and videos

from collections import OrderedDict
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import site
import struct
import subprocess
import sys
import tempfile
import time

import blf
import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader


# ---------------------------------------------------------------------------
# Constants & Extensions
# ---------------------------------------------------------------------------

TREE_ID = "DUMB_MediaBrowserTree"
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga",
    ".tif", ".tiff", ".exr", ".hdr", ".psd", ".jp2", ".cin", ".dpx",
}
HDR_EXTS = {".exr", ".hdr"}
VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
    ".mpg", ".mpeg", ".wmv", ".flv", ".gif",
}
SIDECAR_NAME = ".media_ratings.json"
ANNOT_SIDECAR = ".media_annotations.json.gz"
THUMB_CACHE_DIR = ".media_thumbs"
TEMP_IMG_PREFIX = ".__mb_"
_SEQ_RE = re.compile(r"^(.*?)([._-]?)(\d+)\.(\w+)$")

ANNOT_COLORS = [
    ("Red", [0.96, 0.24, 0.24, 0.95]),
    ("Yellow", [0.98, 0.82, 0.18, 0.95]),
    ("Green", [0.24, 0.86, 0.38, 0.95]),
    ("Cyan", [0.20, 0.80, 0.98, 0.95]),
    ("White", [0.98, 0.98, 0.98, 0.95]),
]
ANNOT_BRUSH_SIZES = (
    (1.5, 11.0, 2.0),   # (stroke_width, text_size, dot_radius_u)
    (3.0, 14.0, 3.2),
    (5.5, 20.0, 4.6),
    (9.0, 28.0, 6.0),
)
STAMP_BLEND_MODES = (
    ("NORMAL", "Normal"),
    ("MULTIPLY", "Multiply"),
    ("SCREEN", "Screen"),
    ("ADD", "Add"),
    ("OVERLAY", "Overlay"),
)
_STAMP_BLEND_LABEL = dict(STAMP_BLEND_MODES)


def _smooth_polyline(pts):
    """1-pass Chaikin corner-cutting for smooth freehand pen curves (preserves endpoints)."""
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(len(pts) - 1):
        p0 = pts[i]
        p1 = pts[i + 1]
        if i > 0:
            out.append((0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]))
        if i < len(pts) - 2:
            out.append((0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]))
    out.append(pts[-1])
    return out


def _frame_to_timecode(frame_idx, fps=24.0):
    fps_i = max(1, int(round(fps or 24.0)))
    f = max(0, int(frame_idx))
    ff = f % fps_i
    total_sec = f // fps_i
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _dist_point_to_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _text_pixel_rect(tobj, dx0, dy0, dw, dh, u_scale, editing_id="", edit_cursor=0):
    tid = tobj.get("id", "")
    tx_px = dx0 + float(tobj.get("u", 0.5)) * dw
    ty_px = dy0 + float(tobj.get("v", 0.5)) * dh
    tstr = tobj.get("text", "")
    if tid and tid == editing_id:
        cur_i = max(0, min(len(tstr), edit_cursor))
        disp_str = tstr[:cur_i] + "|" + tstr[cur_i:]
    else:
        disp_str = tstr if tstr else "Type..."
    tsize = max(8, int(round(float(tobj.get("size", 14)) * u_scale)))
    blf.size(0, tsize)
    tw_px, th_px = blf.dimensions(0, disp_str)
    tw_px = max(tw_px, 28.0 * u_scale)
    th_px = max(th_px, 14.0 * u_scale)
    bx0 = tx_px - 6.0 * u_scale
    by0 = ty_px - th_px * 0.5 - 4.0 * u_scale
    bx1 = tx_px + tw_px + 6.0 * u_scale
    by1 = ty_px + th_px * 0.5 + 4.0 * u_scale
    return bx0, by0, bx1, by1, disp_str, tsize, tx_px


def _stroke_pixel_rect(st, dx0, dy0, dw, dh, pad_px=4.0):
    pts = st.get("pts", ())
    if not pts:
        return None
    xs = [dx0 + p[0] * dw for p in pts]
    ys = [dy0 + p[1] * dh for p in pts]
    return min(xs) - pad_px, min(ys) - pad_px, max(xs) + pad_px, max(ys) + pad_px


def _hit_test_stroke(st, mx, my, dx0, dy0, dw, dh, u_scale):
    pts = st.get("pts", ())
    if not pts:
        return False
    tol = max(8.0 * u_scale, float(st.get("width", 3.0)) * u_scale * 0.5 + 5.0 * u_scale)
    spts = [(dx0 + p[0] * dw, dy0 + p[1] * dh) for p in pts]
    stype = st.get("type", "PEN")
    if stype == "RECT" and len(spts) >= 2:
        rx0 = min(spts[0][0], spts[-1][0]) - tol
        rx1 = max(spts[0][0], spts[-1][0]) + tol
        ry0 = min(spts[0][1], spts[-1][1]) - tol
        ry1 = max(spts[0][1], spts[-1][1]) + tol
        return rx0 <= mx <= rx1 and ry0 <= my <= ry1
    if len(spts) == 1:
        return math.hypot(mx - spts[0][0], my - spts[0][1]) <= tol
    if stype == "ARROW":
        return _dist_point_to_seg(mx, my, spts[0][0], spts[0][1], spts[-1][0], spts[-1][1]) <= tol
    for i in range(len(spts) - 1):
        if _dist_point_to_seg(mx, my, spts[i][0], spts[i][1], spts[i + 1][0], spts[i + 1][1]) <= tol:
            return True
    return False


def _pick_annot_at(fdata, mx, my, dx0, dy0, dw, dh, u_scale):
    if not fdata:
        return None
    for tobj in reversed(fdata.get("texts", ())):
        bx0, by0, bx1, by1, *_ = _text_pixel_rect(tobj, dx0, dy0, dw, dh, u_scale)
        if bx0 <= mx <= bx1 and by0 <= my <= by1:
            return ("text", tobj.get("id", ""))
    for stamp in reversed(fdata.get("stamps", ())):
        r = _stamp_pixel_rect(stamp, dx0, dy0, dw, dh)
        if r is not None and r[0] <= mx <= r[2] and r[1] <= my <= r[3]:
            return ("stamp", stamp.get("id", ""))
    for st in reversed(fdata.get("strokes", ())):
        if _hit_test_stroke(st, mx, my, dx0, dy0, dw, dh, u_scale):
            return ("stroke", st.get("id", ""))
    return None


def _rects_intersect(ax0, ay0, ax1, ay1, bx0, by0, bx1, by1):
    return not (ax1 < bx0 or ax0 > bx1 or ay1 < by0 or ay0 > by1)


def _annots_in_rect(fdata, rx0, ry0, rx1, ry1, dx0, dy0, dw, dh, u_scale):
    if not fdata:
        return set()
    xa, xb = min(rx0, rx1), max(rx0, rx1)
    ya, yb = min(ry0, ry1), max(ry0, ry1)
    res = set()
    for tobj in fdata.get("texts", ()):
        bx0, by0, bx1, by1, *_ = _text_pixel_rect(tobj, dx0, dy0, dw, dh, u_scale)
        if _rects_intersect(xa, ya, xb, yb, bx0, by0, bx1, by1):
            res.add(("text", tobj.get("id", "")))
    for stamp in fdata.get("stamps", ()):
        r = _stamp_pixel_rect(stamp, dx0, dy0, dw, dh)
        if r is not None and _rects_intersect(xa, ya, xb, yb, r[0], r[1], r[2], r[3]):
            res.add(("stamp", stamp.get("id", "")))
    for st in fdata.get("strokes", ()):
        pad = max(4.0 * u_scale, float(st.get("width", 3.0)) * u_scale * 0.5)
        r = _stroke_pixel_rect(st, dx0, dy0, dw, dh, pad_px=pad)
        if r is not None and _rects_intersect(xa, ya, xb, yb, r[0], r[1], r[2], r[3]):
            res.add(("stroke", st.get("id", "")))
    return res


def _compute_selection_bounds_px(fdata, sel_ids, dx0, dy0, dw, dh, u_scale):
    if not fdata or not sel_ids:
        return None
    rects = []
    for st in fdata.get("strokes", ()):
        if ("stroke", st.get("id", "")) in sel_ids:
            pad = max(4.0 * u_scale, float(st.get("width", 3.0)) * u_scale * 0.5)
            r = _stroke_pixel_rect(st, dx0, dy0, dw, dh, pad_px=pad)
            if r is not None:
                rects.append(r)
    for tobj in fdata.get("texts", ()):
        if ("text", tobj.get("id", "")) in sel_ids:
            bx0, by0, bx1, by1, *_ = _text_pixel_rect(tobj, dx0, dy0, dw, dh, u_scale)
            rects.append((bx0, by0, bx1, by1))
    for stamp in fdata.get("stamps", ()):
        if ("stamp", stamp.get("id", "")) in sel_ids:
            r = _stamp_pixel_rect(stamp, dx0, dy0, dw, dh)
            if r is not None:
                rects.append(r)
    if not rects:
        return None
    sx0 = min(r[0] for r in rects)
    sy0 = min(r[1] for r in rects)
    sx1 = max(r[2] for r in rects)
    sy1 = max(r[3] for r in rects)
    min_dim = 12.0 * u_scale
    if sx1 - sx0 < min_dim:
        cx = (sx0 + sx1) * 0.5
        sx0, sx1 = cx - min_dim * 0.5, cx + min_dim * 0.5
    if sy1 - sy0 < min_dim:
        cy = (sy0 + sy1) * 0.5
        sy0, sy1 = cy - min_dim * 0.5, cy + min_dim * 0.5
    return sx0, sy0, sx1, sy1


def _snapshot_selected_annots(fdata, sel_ids):
    snap = {"strokes": {}, "texts": {}, "stamps": {}}
    if not fdata or not sel_ids:
        return snap
    for st in fdata.get("strokes", ()):
        sid = st.get("id", "")
        if ("stroke", sid) in sel_ids:
            snap["strokes"][sid] = {
                "type": st.get("type", "PEN"),
                "pts": [list(p) for p in st.get("pts", ())],
            }
    for tobj in fdata.get("texts", ()):
        tid = tobj.get("id", "")
        if ("text", tid) in sel_ids:
            snap["texts"][tid] = (float(tobj.get("u", 0.5)), float(tobj.get("v", 0.5)), float(tobj.get("size", 14.0)))
    for stamp in fdata.get("stamps", ()):
        stid = stamp.get("id", "")
        if ("stamp", stid) in sel_ids:
            snap["stamps"][stid] = (
                float(stamp.get("u", 0.5)),
                float(stamp.get("v", 0.5)),
                float(stamp.get("scale", 0.14)),
                float(stamp.get("rot", 0.0)),
            )
    return snap


def _restore_selected_annots(fdata, snap):
    if not fdata or not snap:
        return
    s_map = snap.get("strokes", {})
    for st in fdata.get("strokes", ()):
        sid = st.get("id", "")
        if sid in s_map:
            st["type"] = s_map[sid]["type"]
            st["pts"] = [list(p) for p in s_map[sid]["pts"]]
    t_map = snap.get("texts", {})
    for tobj in fdata.get("texts", ()):
        tid = tobj.get("id", "")
        if tid in t_map:
            u0, v0, sz0 = t_map[tid]
            tobj["u"], tobj["v"], tobj["size"] = u0, v0, sz0
    st_map = snap.get("stamps", {})
    for stamp in fdata.get("stamps", ()):
        stid = stamp.get("id", "")
        if stid in st_map:
            u0, v0, sc0, rot0 = st_map[stid]
            stamp["u"], stamp["v"], stamp["scale"], stamp["rot"] = u0, v0, sc0, rot0


def _apply_rotate_snapshot(fdata, snap, cx, cy, dx0, dy0, dw, dh, angle_rad):
    if not fdata or not snap:
        return
    cos_a = math.cos(angle_rad)
    sin_a = math.sin(angle_rad)
    inv_w = 1.0 / max(1.0, dw)
    inv_h = 1.0 / max(1.0, dh)

    def _rot_uv(u_val, v_val):
        px = dx0 + float(u_val) * dw - cx
        py = dy0 + float(v_val) * dh - cy
        rx = cx + px * cos_a - py * sin_a
        ry = cy + px * sin_a + py * cos_a
        return (rx - dx0) * inv_w, (ry - dy0) * inv_h

    s_map = snap.get("strokes", {})
    for st in fdata.get("strokes", ()):
        sid = st.get("id", "")
        if sid not in s_map:
            continue
        s_info = s_map[sid]
        pts = s_info["pts"]
        if s_info["type"] == "RECT" and len(pts) >= 2:
            u0, v0 = pts[0]
            u1, v1 = pts[-1]
            pts = [[u0, v0], [u1, v0], [u1, v1], [u0, v1], [u0, v0]]
            st["type"] = "POLY"
        else:
            st["type"] = s_info["type"]
        st["pts"] = [list(_rot_uv(p[0], p[1])) for p in pts]

    t_map = snap.get("texts", {})
    for tobj in fdata.get("texts", ()):
        tid = tobj.get("id", "")
        if tid in t_map:
            u0, v0, _sz0 = t_map[tid]
            nu, nv = _rot_uv(u0, v0)
            tobj["u"] = max(0.01, min(0.99, nu))
            tobj["v"] = max(0.01, min(0.99, nv))

    st_map = snap.get("stamps", {})
    for stamp in fdata.get("stamps", ()):
        stid = stamp.get("id", "")
        if stid in st_map:
            u0, v0, _sc0, rot0 = st_map[stid]
            nu, nv = _rot_uv(u0, v0)
            stamp["u"] = max(0.01, min(0.99, nu))
            stamp["v"] = max(0.01, min(0.99, nv))
            stamp["rot"] = rot0 + angle_rad


STAMP_SIZE_PRESETS = (
    ("SMALL", "Small", 0.14),
    ("MEDIUM", "Medium", 0.24),
    ("LARGE", "Large", 0.38),
)
STAMP_POS_PRESETS = (
    ("TL", "Top Left"),
    ("TC", "Top Center"),
    ("TR", "Top Right"),
    ("C", "Center"),
    ("BL", "Bottom Left"),
    ("BC", "Bottom Center"),
    ("BR", "Bottom Right"),
)


def _stamp_preset_uv(pos_id, scale, aspect, img_aspect=1.0, pad=0.04):
    half_u = max(0.02, float(scale) * 0.5)
    half_v = max(0.02, float(scale) * float(aspect) * float(img_aspect) * 0.5)
    if "L" in pos_id:
        u = min(0.5, pad + half_u)
    elif "R" in pos_id:
        u = max(0.5, 1.0 - pad - half_u)
    else:
        u = 0.5
    if "T" in pos_id:
        v = max(0.5, 1.0 - pad - half_v)
    elif "B" in pos_id:
        v = min(0.5, pad + half_v)
    else:
        v = 0.5
    return max(0.02, min(0.98, u)), max(0.02, min(0.98, v))


def _stamp_corners_px(stamp, dx0, dy0, dw, dh):
    cx = dx0 + float(stamp.get("u", 0.5)) * dw
    cy = dy0 + float(stamp.get("v", 0.5)) * dh
    sw = max(8.0, float(stamp.get("scale", 0.14)) * dw)
    sh = max(8.0, sw * float(stamp.get("aspect", 1.0)))
    hw, hh = sw * 0.5, sh * 0.5
    rot = float(stamp.get("rot", 0.0))
    cos_a, sin_a = math.cos(rot), math.sin(rot)
    corners = []
    for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
        corners.append((cx + lx * cos_a - ly * sin_a, cy + lx * sin_a + ly * cos_a))
    return corners, cx, cy, sw, sh, cos_a, sin_a


def _stamp_pixel_rect(stamp, dx0, dy0, dw, dh):
    corners, *_ = _stamp_corners_px(stamp, dx0, dy0, dw, dh)
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    return min(xs), min(ys), max(xs), max(ys)


def _decode_packbits(data, expected_len):
    out = bytearray()
    i = 0
    n = len(data)
    while i < n and len(out) < expected_len:
        b = data[i]
        i += 1
        if b < 128:
            cnt = min(b + 1, n - i, expected_len - len(out))
            out.extend(data[i:i + cnt])
            i += b + 1
        elif b > 128:
            cnt = min(257 - b, expected_len - len(out))
            if i < n:
                out.extend(bytes((data[i],)) * cnt)
            i += 1
    if len(out) < expected_len:
        out.extend(b"\x00" * (expected_len - len(out)))
    return bytes(out[:expected_len])


_FONT_INDEX = None
_BLF_FONT_CACHE = {}


def _norm_font_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _read_ttf_names(font_path):
    """Extract PostScript (6), Full (4), Family (1), Subfamily (2) names from TTF/OTF."""
    out = {}
    try:
        with open(font_path, "rb") as f:
            hdr = f.read(12)
            if len(hdr) < 12:
                return out
            num_tables = struct.unpack_from(">H", hdr, 4)[0]
            tbl_dir = f.read(num_tables * 16)
            name_off, name_len = 0, 0
            for i in range(num_tables):
                rec_off = i * 16
                if rec_off + 16 > len(tbl_dir):
                    break
                if tbl_dir[rec_off:rec_off + 4] == b"name":
                    name_off, name_len = struct.unpack_from(">II", tbl_dir, rec_off + 8)
                    break
            if not name_off or name_len < 6:
                return out
            f.seek(name_off)
            nbuf = f.read(min(name_len, 65536))
        if len(nbuf) < 6:
            return out
        count, str_off = struct.unpack_from(">HH", nbuf, 2)
        for i in range(count):
            rec_p = 6 + i * 12
            if rec_p + 12 > len(nbuf):
                break
            plat_id, _enc_id, _lang_id, name_id, slen, soff = struct.unpack_from(">HHHHHH", nbuf, rec_p)
            if name_id not in (1, 2, 4, 6):
                continue
            s0 = str_off + soff
            s1 = s0 + slen
            if s1 > len(nbuf):
                continue
            raw_s = nbuf[s0:s1]
            try:
                if plat_id in (0, 3):
                    val = raw_s.decode("utf-16-be", errors="ignore").strip("\x00").strip()
                else:
                    val = raw_s.decode("latin-1", errors="ignore").strip("\x00").strip()
            except Exception:
                continue
            if val and (name_id not in out or plat_id == 3):
                out[name_id] = val
    except Exception:
        pass
    return out


def _build_font_index():
    global _FONT_INDEX
    if _FONT_INDEX is not None:
        return _FONT_INDEX
    idx = {}
    font_dirs = []
    if sys.platform == "win32":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        font_dirs.append(os.path.join(windir, "Fonts"))
        lad = os.environ.get("LOCALAPPDATA", "")
        if lad:
            font_dirs.append(os.path.join(lad, "Microsoft", "Windows", "Fonts"))
    elif sys.platform == "darwin":
        font_dirs.extend([
            "/System/Library/Fonts",
            "/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"),
        ])
    else:
        font_dirs.extend([
            "/usr/share/fonts",
            "/usr/local/share/fonts",
            os.path.expanduser("~/.local/share/fonts"),
        ])
    for d in font_dirs:
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in (".ttf", ".otf"):
                    continue
                fp = os.path.join(root, fn)
                stem_k = _norm_font_key(os.path.splitext(fn)[0])
                if stem_k and stem_k not in idx:
                    idx[stem_k] = fp
                names = _read_ttf_names(fp)
                for nid in (6, 4):
                    nk = _norm_font_key(names.get(nid, ""))
                    if nk and nk not in idx:
                        idx[nk] = fp
                fam = _norm_font_key(names.get(1, ""))
                sub = _norm_font_key(names.get(2, ""))
                if fam:
                    if sub and sub not in ("regular", "normal"):
                        idx.setdefault(fam + sub, fp)
                    else:
                        idx.setdefault(fam, fp)
    _FONT_INDEX = idx
    return _FONT_INDEX


_FONT_ALIASES = {
    "helvetica": "arial",
    "helveticabold": "arialboldmt",
    "helveticaoblique": "arialitalicmt",
    "helveticaneue": "arial",
    "timesroman": "timesnewromanpsmt",
    "timesnewroman": "timesnewromanpsmt",
    "courier": "couriernewpsmt",
    "myriadpro": "segoeui",
}


def _resolve_system_font(font_name):
    if not font_name:
        return ""
    idx = _build_font_index()
    if not idx:
        return ""
    nk = _norm_font_key(font_name)
    if nk in idx:
        return idx[nk]
    # Strip common PostScript suffixes like PS / MT / Std / Pro
    for suf in ("psmt", "mt", "std", "pro"):
        if nk.endswith(suf) and nk[:-len(suf)] in idx:
            return idx[nk[:-len(suf)]]
    if nk in _FONT_ALIASES and _FONT_ALIASES[nk] in idx:
        return idx[_FONT_ALIASES[nk]]
    # Substring fallback matching family + style tokens
    for alias_k, alias_v in _FONT_ALIASES.items():
        if nk.startswith(alias_k) and alias_v in idx:
            return idx[alias_v]
    best_fp = ""
    best_score = 0
    for k, fp in idx.items():
        if nk in k or k in nk:
            sc = min(len(k), len(nk))
            if sc > best_score:
                best_score = sc
                best_fp = fp
    return best_fp


def _get_blf_font_id(font_path):
    if not font_path:
        return 0
    norm_p = os.path.normpath(font_path)
    if norm_p in _BLF_FONT_CACHE:
        return _BLF_FONT_CACHE[norm_p]
    fid = 0
    if os.path.isfile(norm_p) and hasattr(blf, "load"):
        try:
            loaded = int(blf.load(norm_p))
            if loaded >= 0:
                fid = loaded
        except Exception:
            fid = 0
    _BLF_FONT_CACHE[norm_p] = fid
    return fid


def _decode_ps_paren_str(raw_bytes):
    raw = raw_bytes.replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\").replace(b"\\r", b"\n")
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace").replace("\r", " ").strip()
    return raw.decode("latin-1", errors="replace").strip()


def _extract_tysh_info(extra_bytes, ps_ep=">"):
    idx = extra_bytes.find(b"TySh")
    if idx < 0:
        return None
    blob = extra_bytes[idx:]
    scale_y = 1.0
    base_rot = 0.0
    # TySh layout: 'TySh'(4) + version(2) + transform(6*8 doubles)
    if len(blob) >= 54:
        try:
            xx, xy, yx, yy, _tx, _ty = struct.unpack_from(ps_ep + "6d", blob, 6)
            sy = math.hypot(yx, yy)
            if 0.01 <= sy <= 1000.0:
                scale_y = sy
            if math.hypot(xx, xy) > 1e-6:
                ang = math.atan2(-xy, xx)
                if abs(ang) > 1e-3:
                    base_rot = ang
        except Exception:
            pass

    txt = ""
    m = re.search(rb"/Text\s*\(\xfe\xff(.*?)\)", blob, re.DOTALL)
    if m:
        try:
            txt = m.group(1).replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\").replace(b"\\r", b"\n").decode("utf-16-be", errors="replace").replace("\r", " ").strip()
        except Exception:
            pass
    if not txt:
        m2 = re.search(rb"\xfe\xff([^\x00]{2,}|(?:.|\n){2,120}?)\x00\x00", blob)
        if m2:
            try:
                txt = m2.group(1).decode("utf-16-be", errors="ignore").strip()
            except Exception:
                pass

    font_name = ""
    m_fs = re.search(rb"/FontSet\s*\[.*?/Name\s*\((.*?)\)", blob, re.DOTALL)
    if m_fs:
        try:
            font_name = _decode_ps_paren_str(m_fs.group(1))
        except Exception:
            pass

    font_px = 0.0
    m_sz = re.search(rb"/FontSize\s+([0-9.+-]+)", blob)
    if m_sz:
        try:
            font_px = max(1.0, float(m_sz.group(1)) * scale_y)
        except Exception:
            pass

    color = [1.0, 1.0, 1.0, 1.0]
    m_col = re.search(
        rb"/FillColor\s*<<.*?/Values\s*\[\s*([0-9.+-]+)\s+([0-9.+-]+)\s+([0-9.+-]+)\s+([0-9.+-]+)\s*\]",
        blob, re.DOTALL,
    )
    if m_col:
        try:
            a_c, r_c, g_c, b_c = (float(m_col.group(i)) for i in range(1, 5))
            color = [_clamp01(r_c), _clamp01(g_c), _clamp01(b_c), _clamp01(a_c)]
        except Exception:
            pass

    align = "CENTER"
    m_al = re.search(rb"/Justification\s+(\d+)", blob)
    if m_al:
        j = int(m_al.group(1))
        if j == 0:
            align = "LEFT"
        elif j == 1:
            align = "RIGHT"
        else:
            align = "CENTER"

    return {
        "text": txt,
        "font_name": font_name,
        "font_px": font_px,
        "color": color,
        "align": align,
        "base_rot": base_rot,
    }


def _parse_layered_tiff(path):
    """Parse Photoshop ImageSourceData (Tag 37724) from a layered TIFF into (rgba_f32, w, h, fields)."""
    try:
        with open(path, "rb") as f:
            buf = f.read()
    except Exception:
        return None, 0, 0, []
    if len(buf) < 8:
        return None, 0, 0, []
    endian_tag = buf[:2]
    if endian_tag == b"II":
        ep = "<"
    elif endian_tag == b"MM":
        ep = ">"
    else:
        return None, 0, 0, []
    magic = struct.unpack_from(ep + "H", buf, 2)[0]
    doc_w, doc_h = 0, 0
    psd_blob = None
    if magic == 42:
        ifd_off = struct.unpack_from(ep + "I", buf, 4)[0]
        if ifd_off + 2 <= len(buf):
            cnt = struct.unpack_from(ep + "H", buf, ifd_off)[0]
            pos = ifd_off + 2
            for _ in range(cnt):
                if pos + 12 > len(buf):
                    break
                tag, ftype, fcount, val_off = struct.unpack_from(ep + "HHII", buf, pos)
                pos += 12
                if tag == 256:
                    doc_w = val_off if ftype == 4 else (struct.unpack_from(ep + "H", buf, pos - 4)[0])
                elif tag == 257:
                    doc_h = val_off if ftype == 4 else (struct.unpack_from(ep + "H", buf, pos - 4)[0])
                elif tag == 37724 and fcount > 4 and val_off + fcount <= len(buf):
                    psd_blob = buf[val_off:val_off + fcount]
    elif magic == 43 and len(buf) >= 16:
        ifd_off = struct.unpack_from(ep + "Q", buf, 8)[0]
        if ifd_off + 8 <= len(buf):
            cnt = struct.unpack_from(ep + "Q", buf, ifd_off)[0]
            pos = ifd_off + 8
            for _ in range(cnt):
                if pos + 20 > len(buf):
                    break
                tag, ftype, fcount, val_off = struct.unpack_from(ep + "HHQQ", buf, pos)
                pos += 20
                if tag == 256:
                    doc_w = int(val_off)
                elif tag == 257:
                    doc_h = int(val_off)
                elif tag == 37724 and fcount > 8 and val_off + fcount <= len(buf):
                    psd_blob = buf[val_off:val_off + fcount]

    if not psd_blob or not psd_blob.startswith(b"Adobe Photoshop Document Data Block\x00"):
        return None, doc_w, doc_h, []

    doc_w = max(1, int(doc_w or 512))
    doc_h = max(1, int(doc_h or 512))
    # Detect 8BIM endianness (usually big-endian '8BIM', little-endian 'MIB8' on some Windows exports)
    p = len(b"Adobe Photoshop Document Data Block\x00")
    ps_ep = ">"
    if b"MIB8" in psd_blob[p:p + 64] and b"8BIM" not in psd_blob[p:p + 64]:
        ps_ep = "<"
    sig = b"8BIM" if ps_ep == ">" else b"MIB8"

    layr_data = None
    while p + 12 <= len(psd_blob):
        if psd_blob[p:p + 4] != sig:
            p += 1
            continue
        key = psd_blob[p + 4:p + 8]
        blk_len = struct.unpack_from(ps_ep + "I", psd_blob, p + 8)[0]
        blk_start = p + 12
        blk_end = min(len(psd_blob), blk_start + blk_len)
        if key in (b"Layr", b"Lr16", b"Lr32"):
            layr_data = psd_blob[blk_start:blk_end]
            break
        p = blk_end + (blk_len & 1)

    if not layr_data or len(layr_data) < 2:
        return None, doc_w, doc_h, []

    lp = 0
    layer_count = struct.unpack_from(ps_ep + "h", layr_data, lp)[0]
    lp += 2
    n_layers = abs(layer_count)
    records = []
    for _ in range(n_layers):
        if lp + 18 > len(layr_data):
            break
        top, left, bottom, right, n_ch = struct.unpack_from(ps_ep + "iiiiH", layr_data, lp)
        lp += 18
        ch_info = []
        for _c in range(n_ch):
            if lp + 6 > len(layr_data):
                break
            cid, clen = struct.unpack_from(ps_ep + "hI", layr_data, lp)
            lp += 6
            ch_info.append((cid, clen))
        if lp + 16 > len(layr_data):
            break
        _bm_sig = layr_data[lp:lp + 4]
        _bm = layr_data[lp + 4:lp + 8]
        opacity, _clip, flags, _filler = struct.unpack_from("BBBB", layr_data, lp + 8)
        extra_len = struct.unpack_from(ps_ep + "I", layr_data, lp + 12)[0]
        lp += 16
        extra_end = min(len(layr_data), lp + extra_len)
        extra = layr_data[lp:extra_end]
        lp = extra_end

        # Parse mask + blending ranges + Pascal name + additional layer info
        ep_pos = 0
        if ep_pos + 4 <= len(extra):
            mask_len = struct.unpack_from(ps_ep + "I", extra, ep_pos)[0]
            ep_pos += 4 + mask_len
        if ep_pos + 4 <= len(extra):
            rng_len = struct.unpack_from(ps_ep + "I", extra, ep_pos)[0]
            ep_pos += 4 + rng_len
        lname = f"Layer {len(records) + 1}"
        if ep_pos < len(extra):
            plen = extra[ep_pos]
            raw_name = extra[ep_pos + 1:ep_pos + 1 + plen]
            try:
                dec = raw_name.decode("latin-1", errors="replace").strip()
                if dec:
                    lname = dec
            except Exception:
                pass
            ep_pos += ((plen + 4) // 4) * 4

        # Check Unicode layer name ('luni') & TySh text layer
        luni_idx = extra.find(b"luni", ep_pos)
        if luni_idx >= 0 and luni_idx + 12 <= len(extra):
            ulen = struct.unpack_from(ps_ep + "I", extra, luni_idx + 8)[0]
            ubytes = extra[luni_idx + 12:luni_idx + 12 + ulen * 2]
            try:
                uname = ubytes.decode("utf-16-be" if ps_ep == ">" else "utf-16-le", errors="ignore").rstrip("\x00").strip()
                if uname:
                    lname = uname
            except Exception:
                pass

        tysh_info = _extract_tysh_info(extra, ps_ep=ps_ep)
        is_text = (tysh_info is not None)
        hidden = bool(flags & 0x02)
        records.append({
            "name": lname,
            "top": top, "left": left, "bottom": bottom, "right": right,
            "ch_info": ch_info, "opacity": opacity / 255.0, "hidden": hidden,
            "is_text": is_text, "tysh": tysh_info,
        })

    # Extract channel pixel data for each layer record in order
    fields = []
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    canvas = _np.zeros((doc_h, doc_w, 4), dtype=_np.float32) if _np is not None else None
    has_raster = False

    for rec in records:
        lw = max(0, rec["right"] - rec["left"])
        lh = max(0, rec["bottom"] - rec["top"])
        ch_planes = {}
        for cid, clen in rec["ch_info"]:
            cdata = layr_data[lp:lp + clen]
            lp += clen
            if rec["hidden"] or rec["is_text"] or canvas is None or lw <= 0 or lh <= 0 or len(cdata) < 2:
                continue
            comp = struct.unpack_from(ps_ep + "H", cdata, 0)[0]
            raw_px = None
            if comp == 0:
                raw_px = cdata[2:2 + lw * lh]
            elif comp == 1 and len(cdata) >= 2 + lh * 2:
                row_lens = struct.unpack_from(ps_ep + f"{lh}H", cdata, 2)
                rpos = 2 + lh * 2
                rows_out = bytearray()
                for rl in row_lens:
                    rows_out.extend(_decode_packbits(cdata[rpos:rpos + rl], lw))
                    rpos += rl
                raw_px = bytes(rows_out)
            if raw_px is not None and len(raw_px) == lw * lh:
                ch_planes[cid] = _np.frombuffer(raw_px, dtype=_np.uint8).reshape((lh, lw)).astype(_np.float32) / 255.0

        if rec["hidden"]:
            continue

        if rec["is_text"]:
            tinfo = rec.get("tysh") or {}
            align = tinfo.get("align", "CENTER")
            if align == "LEFT":
                ax_x = rec["left"]
            elif align == "RIGHT":
                ax_x = rec["right"]
            else:
                ax_x = (rec["left"] + rec["right"]) * 0.5
            cy = (rec["top"] + rec["bottom"]) * 0.5
            t_txt = tinfo.get("text", "")
            default_txt = today_str if "date" in rec["name"].lower() else (t_txt or rec["name"])
            f_px = float(tinfo.get("font_px", 0.0))
            h_frac = (f_px / doc_h) if f_px > 0.0 else (max(0.06, min(0.45, lh / doc_h)) if lh > 0 else 0.16)
            fname = tinfo.get("font_name", "")
            fields.append({
                "name": rec["name"],
                "text": default_txt,
                "u": _clamp01(ax_x / doc_w) if lw > 0 else 0.5,
                "v": _clamp01(1.0 - cy / doc_h) if lh > 0 else 0.2,
                "h_frac": max(0.02, min(0.85, h_frac)),
                "color": list(tinfo.get("color") or (1.0, 1.0, 1.0, 1.0)),
                "align": align,
                "font_name": fname,
                "font_path": _resolve_system_font(fname),
                "base_rot": float(tinfo.get("base_rot", 0.0)),
            })
            continue

        if canvas is not None and lw > 0 and lh > 0 and (0 in ch_planes or 1 in ch_planes or 2 in ch_planes):
            r_p = ch_planes.get(0, _np.zeros((lh, lw), dtype=_np.float32))
            g_p = ch_planes.get(1, r_p)
            b_p = ch_planes.get(2, r_p)
            a_p = ch_planes.get(-1, _np.ones((lh, lw), dtype=_np.float32)) * rec["opacity"]
            x0, y0 = max(0, rec["left"]), max(0, rec["top"])
            x1, y1 = min(doc_w, rec["right"]), min(doc_h, rec["bottom"])
            if x1 > x0 and y1 > y0:
                sx0, sy0 = x0 - rec["left"], y0 - rec["top"]
                sx1, sy1 = sx0 + (x1 - x0), sy0 + (y1 - y0)
                src_rgba = _np.stack(
                    [r_p[sy0:sy1, sx0:sx1], g_p[sy0:sy1, sx0:sx1], b_p[sy0:sy1, sx0:sx1], a_p[sy0:sy1, sx0:sx1]],
                    axis=-1,
                )
                dst = canvas[y0:y1, x0:x1]
                sa = src_rgba[:, :, 3:4]
                da = dst[:, :, 3:4]
                out_a = sa + da * (1.0 - sa)
                safe_a = _np.maximum(out_a, 1e-6)
                out_rgb = (src_rgba[:, :, :3] * sa + dst[:, :, :3] * da * (1.0 - sa)) / safe_a
                canvas[y0:y1, x0:x1, :3] = _np.where(out_a > 1e-6, out_rgb, 0.0)
                canvas[y0:y1, x0:x1, 3:4] = out_a
                has_raster = True

    if canvas is not None and has_raster:
        # Flip vertically for OpenGL bottom-up UV coordinates
        return _np.ascontiguousarray(canvas[::-1, :, :]), doc_w, doc_h, fields
    return None, doc_w, doc_h, fields


def _get_stamp_multiply_tex(asset, opacity=1.0):
    """Return a white-matted GPUTexture for accurate GPU MULTIPLY blending at any opacity."""
    if not asset or asset.get("rgba") is None or _np is None:
        return asset.get("tex") if asset else None
    op_q = round(max(0.0, min(1.0, float(opacity))), 2)
    cache = asset.setdefault("mul_tex_cache", {})
    if op_q in cache:
        return cache[op_q]
    rgba = asset["rgba"]
    h, w = rgba.shape[:2]
    a_eff = rgba[:, :, 3:4] * op_q
    rgb_m = 1.0 - a_eff * (1.0 - rgba[:, :, :3])
    ones = _np.ones((h, w, 1), dtype=_np.float32)
    out = _np.ascontiguousarray(_np.concatenate((rgb_m, ones), axis=2), dtype=_np.float32)
    try:
        tex = _make_gpu_texture_from_rgba(out, w, h)
    except Exception:
        tex = asset.get("tex")
    cache[op_q] = tex
    return tex


def _load_stamp_asset(path):
    norm_p = os.path.normpath(path)
    cached = STATE.stamp_asset_cache.get(norm_p)
    if cached is not None:
        return cached
    rgba_f32 = None
    w, h = 0, 0
    fields = []
    ext = os.path.splitext(norm_p)[1].lower()
    if ext in (".tif", ".tiff"):
        rgba_f32, w, h, fields = _parse_layered_tiff(norm_p)
    tex = None
    if rgba_f32 is not None and w > 0 and h > 0:
        tex = _make_gpu_texture_from_rgba(rgba_f32, w, h)
    else:
        # Load flat image with alpha (PNG/TIFF) via cv2 if available, else _load_image_tex
        if _cv2 is not None and _np is not None and os.path.isfile(norm_p):
            try:
                data = _np.fromfile(norm_p, dtype=_np.uint8)
                frm = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
                if frm is not None:
                    h, w = frm.shape[:2]
                    if max(w, h) > 1024:
                        sc = 1024.0 / float(max(w, h))
                        frm = _cv2.resize(frm, (max(1, int(w * sc)), max(1, int(h * sc))), interpolation=_cv2.INTER_AREA)
                        h, w = frm.shape[:2]
                    if frm.ndim == 2:
                        rgba = _cv2.cvtColor(frm, _cv2.COLOR_GRAY2RGBA)
                    elif frm.shape[2] == 3:
                        rgba = _cv2.cvtColor(frm, _cv2.COLOR_BGR2RGBA)
                    else:
                        rgba = _cv2.cvtColor(frm, _cv2.COLOR_BGRA2RGBA)
                    rgba_f32 = _np.ascontiguousarray(rgba[::-1, :, :].astype(_np.float32) / 255.0)
                    tex = _make_gpu_texture_from_rgba(rgba_f32, w, h)
            except Exception:
                pass
        if tex is None:
            entry = _load_image_tex(norm_p, max_dim=1024)
            if entry is not None:
                tex, w, h, _ = entry
    if w <= 0 or h <= 0:
        w, h = 512, 256
    if not fields:
        fields = [{
            "name": "Date",
            "text": datetime.date.today().strftime("%Y-%m-%d"),
            "u": 0.5,
            "v": 0.18,
            "h_frac": 0.18,
            "color": [1.0, 1.0, 1.0, 1.0],
        }]
    asset = {
        "tex": tex,
        "w": int(w),
        "h": int(h),
        "aspect": float(h) / max(1.0, float(w)),
        "fields": fields,
        "rgba": rgba_f32,
    }
    STATE.stamp_asset_cache[norm_p] = asset
    return asset

MAX_THUMB_TEX = 150
MAX_SCRUB_TEX = 120
MAX_PREVIEW_TEX = 64
MAX_RECENT_FOLDERS = 15
MAX_RAM_CACHE_BYTES = 128 * 1024 * 1024
MAX_CAP_HANDLES = 4
SCRUB_SLOTS = 20
THUMB_DECODE_DIM = 360
COMPARE_PREVIEW_DIM = 960
PREVIEW_MAX_DIM = 1440
PREFETCH_RADIUS = 120
PREFETCH_CHUNK = 4
PLAY_CACHE_JPEG_QUALITY = 82
LOCAL_PLAY_CACHE_DIR = os.path.join(tempfile.gettempdir(), "dumb_mb_play_cache")
PROGRESSIVE_BATCH = 5
SCRUB_THROTTLE_SEC = 0.03
PREVIEW_SCALES = (
    (0.0, "Fit to Window"),
    (0.25, "25%"),
    (0.5, "50%"),
    (1.0, "100%"),
    (2.0, "200%"),
    (4.0, "400%"),
)


# ---------------------------------------------------------------------------
# Optional Video Backends (cv2 / ffmpeg)
# ---------------------------------------------------------------------------

def _ensure_user_site():
    try:
        user_site = site.getusersitepackages()
        if user_site and user_site not in sys.path:
            sys.path.insert(0, user_site)
    except Exception:
        pass


def _try_import_cv2():
    _ensure_user_site()
    try:
        import cv2  # noqa: F401
        import numpy as np  # noqa: F401
        return cv2, np
    except Exception:
        return None, None


_cv2, _np = _try_import_cv2()
_FFMPEG_BIN = shutil.which("ffmpeg")
_FFPROBE_BIN = shutil.which("ffprobe")


# ---------------------------------------------------------------------------
# Theme & Immediate-Mode UI Engine
# ---------------------------------------------------------------------------

THEME = {
    "BG": [0.16, 0.16, 0.16, 1.0],
    "BG_DARK": [0.11, 0.11, 0.11, 1.0],
    "BG_ROW": [0.20, 0.20, 0.20, 1.0],
    "FIELD": [0.13, 0.13, 0.13, 1.0],
    "LINE": [0.28, 0.28, 0.28, 1.0],
    "SEL": [0.22, 0.36, 0.56, 1.0],
    "HOVER": [0.26, 0.26, 0.28, 1.0],
    "TEXT": [0.85, 0.85, 0.85, 1.0],
    "TEXT_HI": [1.0, 1.0, 1.0, 1.0],
    "TEXT_DIM": [0.55, 0.55, 0.55, 1.0],
    "ACCENT": [0.28, 0.48, 0.78, 1.0],
    "STAR_ON": [0.98, 0.76, 0.18, 1.0],
    "STAR_OFF": [0.36, 0.36, 0.38, 0.85],
    "SEL_YELLOW": [1.0, 0.84, 0.20, 1.0],
    "SEL_YELLOW_HI": [1.0, 0.93, 0.52, 1.0],
    "DANGER": [0.72, 0.24, 0.24, 1.0],
    "VIDEO_BADGE": [0.16, 0.45, 0.72, 0.92],
    "SEQ_BADGE": [0.46, 0.28, 0.72, 0.92],
    "BTN": [0.25, 0.25, 0.26, 1.0],
    "BTN_OUT": [0.34, 0.34, 0.36, 1.0],
}


def _to_rgba(col, alpha=1.0):
    try:
        r, g, b = float(col[0]), float(col[1]), float(col[2])
        a = float(col[3]) if len(col) > 3 else alpha
        return [r, g, b, a]
    except Exception:
        return [0.2, 0.2, 0.2, alpha]


def _clamp01(v):
    return max(0.0, min(1.0, v))


def _shift_col(col, delta):
    return [
        _clamp01(col[0] + delta),
        _clamp01(col[1] + delta),
        _clamp01(col[2] + delta),
        col[3],
    ]


def sync_theme():
    try:
        theme = bpy.context.preferences.themes[0]
        ui_t = theme.user_interface
        ne_t = theme.node_editor

        bg = _to_rgba(ne_t.space.back, 1.0)
        text = _to_rgba(ne_t.space.text, 1.0)
        text_hi = _to_rgba(ne_t.space.text_hi, 1.0)
        accent = _to_rgba(ui_t.wcol_regular.item, 1.0)
        btn = _to_rgba(ui_t.wcol_regular.inner, 1.0)
        btn_out = _to_rgba(ui_t.wcol_regular.outline, 1.0)
        field = _to_rgba(ui_t.wcol_text.inner, 1.0)

        THEME["BG"][:] = bg
        THEME["BG_DARK"][:] = _shift_col(bg, -0.05)
        THEME["BG_ROW"][:] = _shift_col(bg, 0.04)
        THEME["FIELD"][:] = field
        THEME["LINE"][:] = _shift_col(bg, 0.12)
        THEME["HOVER"][:] = _shift_col(bg, 0.09)
        THEME["TEXT"][:] = text
        THEME["TEXT_HI"][:] = text_hi
        THEME["TEXT_DIM"][:] = [
            text[0] * 0.65 + bg[0] * 0.35,
            text[1] * 0.65 + bg[1] * 0.35,
            text[2] * 0.65 + bg[2] * 0.35,
            1.0,
        ]
        THEME["ACCENT"][:] = accent
        THEME["SEL"][:] = [accent[0], accent[1], accent[2], 0.32]
        THEME["BTN"][:] = btn
        THEME["BTN_OUT"][:] = btn_out
    except Exception:
        pass


HITS = {}  # region_ptr -> list of (x0, y0, x1, y1, kind, data)


def find_hit(region, x, y):
    if region is None:
        return None
    pts = HITS.get(region.as_pointer(), ())
    for x0, y0, x1, y1, kind, data in reversed(pts):
        if x0 <= x <= x1 and y0 <= y <= y1:
            return kind, data, (x0, y0, x1, y1)
    return None


def _ellipsize(font_id, txt, max_w):
    if max_w <= 6:
        return ""
    w, _ = blf.dimensions(font_id, txt)
    if w <= max_w:
        return txt
    ell = "..."
    ew, _ = blf.dimensions(font_id, ell)
    if ew >= max_w:
        return ""
    lo, hi = 0, len(txt)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        tw, _ = blf.dimensions(font_id, txt[:mid] + ell)
        if tw <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return txt[:lo] + ell


class UI:
    """Lightweight immediate-mode GPU + BLF renderer."""

    def __init__(self, region):
        sync_theme()
        self.region = region
        self.w = float(region.width)
        self.h = float(region.height)
        try:
            self.u = float(bpy.context.preferences.system.ui_scale)
        except Exception:
            self.u = 1.0
        self._tri_pos = []
        self._tri_col = []
        self._aa_line_pos = []
        self._aa_line_col = []
        self._texts = []
        self._images = []
        HITS[region.as_pointer()] = []

    def hit(self, x0, y0, x1, y1, kind, /, **data):
        HITS[self.region.as_pointer()].append((x0, y0, x1, y1, kind, data))

    def rect(self, x0, y0, x1, y1, color):
        if x1 <= x0 or y1 <= y0:
            return
        c = tuple(color)
        self._tri_pos.extend((
            (x0, y0), (x1, y0), (x1, y1),
            (x0, y0), (x1, y1), (x0, y1),
        ))
        self._tri_col.extend((c, c, c, c, c, c))

    def tri(self, a, b, c_pt, color):
        c = tuple(color)
        self._tri_pos.extend((a, b, c_pt))
        self._tri_col.extend((c, c, c))

    def poly(self, pts, color):
        if len(pts) < 3:
            return
        c = tuple(color)
        p0 = pts[0]
        for i in range(1, len(pts) - 1):
            self._tri_pos.extend((p0, pts[i], pts[i + 1]))
            self._tri_col.extend((c, c, c))

    def line(self, pts, color, closed=False, width=1.1):
        if len(pts) < 2:
            return
        c = tuple(color)
        c_zero = (c[0], c[1], c[2], 0.0)
        hw = max(0.42, float(width) * 0.5)
        aa = 0.85
        segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
        if closed:
            segs.append((pts[-1], pts[0]))
        for (x0, y0), (x1, y1) in segs:
            dx, dy = x1 - x0, y1 - y0
            ln = math.hypot(dx, dy)
            if ln < 1e-4:
                continue
            ux, uy = -dy / ln, dx / ln
            nx, ny = ux * hw, uy * hw
            fx, fy = ux * (hw + aa), uy * (hw + aa)
            a = (x0 + nx, y0 + ny)
            b = (x0 - nx, y0 - ny)
            d = (x1 - nx, y1 - ny)
            e = (x1 + nx, y1 + ny)
            af = (x0 + fx, y0 + fy)
            bf = (x0 - fx, y0 - fy)
            df = (x1 - fx, y1 - fy)
            ef = (x1 + fx, y1 + fy)
            self._aa_line_pos.extend((
                a, b, d, a, d, e,
                af, a, e, af, e, ef,
                b, bf, df, b, df, d,
            ))
            self._aa_line_col.extend((
                c, c, c, c, c, c,
                c_zero, c, c, c_zero, c, c_zero,
                c, c_zero, c_zero, c, c_zero, c,
            ))

    def box(self, x0, y0, x1, y1, color):
        self.line(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), color, closed=True)

    def rrect(self, x0, y0, x1, y1, color, r=4.0, outline=None, top_only=False):
        if x1 <= x0 or y1 <= y0:
            return
        r = min(r, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
        if r <= 0.5:
            self.rect(x0, y0, x1, y1, color)
            if outline:
                self.box(x0, y0, x1, y1, outline)
            return
        pts = []
        segs = 7
        # bottom-left
        if top_only:
            pts.append((x0, y0))
            pts.append((x1, y0))
        else:
            for i in range(segs + 1):
                ang = math.pi + (math.pi * 0.5) * (i / segs)
                pts.append((x0 + r + math.cos(ang) * r, y0 + r + math.sin(ang) * r))
            for i in range(segs + 1):
                ang = 1.5 * math.pi + (math.pi * 0.5) * (i / segs)
                pts.append((x1 - r + math.cos(ang) * r, y0 + r + math.sin(ang) * r))
        # top-right
        for i in range(segs + 1):
            ang = (math.pi * 0.5) * (i / segs)
            pts.append((x1 - r + math.cos(ang) * r, y1 - r + math.sin(ang) * r))
        # top-left
        for i in range(segs + 1):
            ang = math.pi * 0.5 + (math.pi * 0.5) * (i / segs)
            pts.append((x0 + r + math.cos(ang) * r, y1 - r + math.sin(ang) * r))

        self.poly(pts, color)
        if outline:
            self.line(pts, outline, closed=True)

    def circle(self, cx, cy, r, color, segs=16):
        pts = []
        for i in range(segs):
            ang = (2.0 * math.pi * i) / segs
            pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
        self.poly(pts, color)

    def circle_aa(self, cx, cy, r, color, segs=16, aa=1.15):
        """Draw a filled circle with a soft anti-aliased outer edge."""
        r_in = max(0.5, r)
        r_out = r_in + max(0.5, aa)
        c = tuple(color)
        c_zero = (c[0], c[1], c[2], 0.0)
        center = (cx, cy)
        in_pts = []
        out_pts = []
        for i in range(segs):
            ang = (2.0 * math.pi * i) / segs
            ca, sa = math.cos(ang), math.sin(ang)
            in_pts.append((cx + ca * r_in, cy + sa * r_in))
            out_pts.append((cx + ca * r_out, cy + sa * r_out))
        for i in range(segs):
            j = (i + 1) % segs
            p0, p1 = in_pts[i], in_pts[j]
            q0, q1 = out_pts[i], out_pts[j]
            self._tri_pos.extend((center, p0, p1, p0, q0, q1, p0, q1, p1))
            self._tri_col.extend((c, c, c, c, c_zero, c_zero, c, c_zero, c))

    def ribbon(self, pts, width, color):
        """Draw an anti-aliased thick polyline using triangle quads + round joints."""
        if not pts:
            return
        hw = max(0.65, width * 0.5)
        if len(pts) == 1:
            self.circle_aa(pts[0][0], pts[0][1], hw, color, segs=14)
            return
        c = tuple(color)
        c_zero = (c[0], c[1], c[2], 0.0)
        aa = 1.15
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            dx, dy = x1 - x0, y1 - y0
            ln = math.hypot(dx, dy)
            if ln < 1e-4:
                continue
            ux, uy = -dy / ln, dx / ln
            nx, ny = ux * hw, uy * hw
            fx, fy = ux * (hw + aa), uy * (hw + aa)
            a = (x0 + nx, y0 + ny)
            b = (x0 - nx, y0 - ny)
            d = (x1 - nx, y1 - ny)
            e = (x1 + nx, y1 + ny)
            af = (x0 + fx, y0 + fy)
            bf = (x0 - fx, y0 - fy)
            df = (x1 - fx, y1 - fy)
            ef = (x1 + fx, y1 + fy)
            self._tri_pos.extend((
                a, b, d, a, d, e,
                af, a, e, af, e, ef,
                b, bf, df, b, df, d,
            ))
            self._tri_col.extend((
                c, c, c, c, c, c,
                c_zero, c, c, c_zero, c, c_zero,
                c, c_zero, c_zero, c, c_zero, c,
            ))
        for p in pts:
            self.circle_aa(p[0], p[1], hw, color, segs=12)

    def arrow(self, p0, p1, width, color):
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        ln = math.hypot(dx, dy)
        if ln < 1e-4:
            self.circle_aa(p0[0], p0[1], max(0.65, width * 0.5), color, segs=12)
            return
        ux, uy = dx / ln, dy / ln
        px, py = -uy, ux
        head_len = max(10.0, width * 3.8)
        head_w = max(5.5, width * 2.1)
        shaft_len = max(0.0, ln - head_len * 0.85)
        if shaft_len > 0.5:
            shaft_end = (p0[0] + ux * shaft_len, p0[1] + uy * shaft_len)
            self.ribbon((p0, shaft_end), width, color)
        tip = p1
        base_x, base_y = p1[0] - ux * head_len, p1[1] - uy * head_len
        left = (base_x + px * head_w, base_y + py * head_w)
        right = (base_x - px * head_w, base_y - py * head_w)
        self.tri(tip, left, right, color)
        # Anti-aliased outer edge fringe along arrowhead edges
        c = tuple(color)
        c_zero = (c[0], c[1], c[2], 0.0)
        aa = 1.05
        cx_h = (tip[0] + left[0] + right[0]) / 3.0
        cy_h = (tip[1] + left[1] + right[1]) / 3.0
        for e0, e1 in ((tip, left), (left, right), (right, tip)):
            ex, ey = e1[0] - e0[0], e1[1] - e0[1]
            eln = math.hypot(ex, ey)
            if eln < 1e-4:
                continue
            ox, oy = -ey / eln, ex / eln
            if ox * (cx_h - e0[0]) + oy * (cy_h - e0[1]) > 0.0:
                ox, oy = -ox, -oy
            f0 = (e0[0] + ox * aa, e0[1] + oy * aa)
            f1 = (e1[0] + ox * aa, e1[1] + oy * aa)
            self._tri_pos.extend((e0, f0, f1, e0, f1, e1))
            self._tri_col.extend((c, c_zero, c_zero, c, c_zero, c))

    def thick_box(self, x0, y0, x1, y1, width, color):
        xa, xb = min(x0, x1), max(x0, x1)
        ya, yb = min(y0, y1), max(y0, y1)
        t = max(1.0, width)
        self.ribbon(((xa, ya), (xb, ya), (xb, yb), (xa, yb), (xa, ya)), t, color)

    def star(self, cx, cy, r_outer, color, outline=None):
        """Draw a 5-point star centered at (cx, cy)."""
        r_inner = r_outer * 0.42
        pts = []
        for i in range(10):
            ang = math.pi * 0.5 + i * (math.pi / 5.0)
            r = r_outer if i % 2 == 0 else r_inner
            pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
        # Fan from center so concave star fills cleanly
        c = tuple(color)
        center = (cx, cy)
        for i in range(10):
            self._tri_pos.extend((center, pts[i], pts[(i + 1) % 10]))
            self._tri_col.extend((c, c, c))
        if outline:
            self.line(pts, outline, closed=True)

    def image(self, tex, x0, y0, x1, y1, uv=(0.0, 0.0, 1.0, 1.0), alpha=1.0, blend="NORMAL"):
        if tex is not None and x1 > x0 and y1 > y0:
            self._images.append((tex, ((x0, y0), (x1, y0), (x1, y1), (x0, y1)), uv, float(alpha), str(blend)))

    def image_quad(self, tex, p0, p1, p2, p3, uv=(0.0, 0.0, 1.0, 1.0), alpha=1.0, blend="NORMAL"):
        if tex is not None:
            self._images.append((tex, (p0, p1, p2, p3), uv, float(alpha), str(blend)))

    def text(self, x, y0, y1, txt, color=None, size=12, x1=None, align="LEFT", shadow=False, rot=0.0, font_id=0):
        if not txt:
            return
        self._texts.append((
            x, y0, y1, str(txt),
            tuple(color or THEME["TEXT"]),
            max(8, int(round(size))),
            x1, align, bool(shadow), float(rot), int(font_id),
        ))

    def button(self, x0, y0, x1, y1, label, kind=None, active=False,
               hover=False, color=None, text_color=None, size=11, **hit_data):
        bg = color
        if bg is None:
            if active:
                bg = THEME["ACCENT"]
            elif hover:
                bg = THEME["HOVER"]
            else:
                bg = THEME["BTN"]
        out = THEME["TEXT_HI"] if active else (THEME["ACCENT"] if hover else THEME["BTN_OUT"])
        self.rrect(x0, y0, x1, y1, bg, r=4.0 * self.u, outline=out)
        tc = text_color or (THEME["TEXT_HI"] if (active or hover) else THEME["TEXT"])
        self.text((x0 + x1) * 0.5, y0, y1, label, tc, size=size * self.u,
                  x1=x1 - 4 * self.u, align="CENTER")
        if kind:
            self.hit(x0, y0, x1, y1, kind, **hit_data)

    def flush(self):
        gpu.state.blend_set("ALPHA")

        if self._tri_pos:
            shader = gpu.shader.from_builtin("SMOOTH_COLOR")
            batch = batch_for_shader(
                shader, "TRIS", {"pos": self._tri_pos, "color": self._tri_col}
            )
            shader.bind()
            batch.draw(shader)
            self._tri_pos.clear()
            self._tri_col.clear()

        if self._images:
            img_shader = gpu.shader.from_builtin("IMAGE")
            col_shader = None
            for img_rec in self._images:
                if len(img_rec) >= 5:
                    tex, quad_pts, uv, alpha, blend = img_rec
                elif len(img_rec) >= 4:
                    tex, quad_pts, uv, alpha = img_rec
                    blend = "NORMAL"
                else:
                    tex, quad_pts, uv = img_rec
                    alpha, blend = 1.0, "NORMAL"
                u0, v0, u1, v1 = uv
                try:
                    bmode = str(blend or "NORMAL").upper()
                    if bmode == "MULTIPLY":
                        gpu.state.blend_set("MULTIPLY")
                    elif bmode in ("ADD", "SCREEN"):
                        gpu.state.blend_set("ADDITIVE")
                    else:
                        gpu.state.blend_set("ALPHA")
                    use_col = (alpha < 0.999)
                    if use_col:
                        if col_shader is None:
                            col_shader = gpu.shader.from_builtin("IMAGE_COLOR")
                        sh = col_shader
                    else:
                        sh = img_shader
                    batch = batch_for_shader(
                        sh, "TRI_FAN",
                        {
                            "pos": quad_pts,
                            "texCoord": ((u0, v0), (u1, v0), (u1, v1), (u0, v1)),
                        },
                    )
                    sh.bind()
                    sh.uniform_sampler("image", tex)
                    if use_col:
                        sh.uniform_float("color", (1.0, 1.0, 1.0, max(0.0, min(1.0, float(alpha)))))
                    batch.draw(sh)
                except Exception:
                    pass
            gpu.state.blend_set("ALPHA")
            self._images.clear()

        if self._aa_line_pos:
            shader = gpu.shader.from_builtin("SMOOTH_COLOR")
            batch = batch_for_shader(
                shader, "TRIS", {"pos": self._aa_line_pos, "color": self._aa_line_col}
            )
            shader.bind()
            batch.draw(shader)
            self._aa_line_pos.clear()
            self._aa_line_col.clear()

        gpu.state.blend_set("ALPHA")
        for t_rec in self._texts:
            if len(t_rec) >= 11:
                x, y0, y1, txt, col, size, x1, align, shadow, rot, font_id = t_rec
            else:
                x, y0, y1, txt, col, size, x1, align, shadow = t_rec
                rot, font_id = 0.0, 0
            fid = int(font_id) if font_id else 0
            blf.size(fid, size)
            draw_txt = txt
            if x1 is not None:
                avail = (x1 - x) if align == "LEFT" else ((x1 - x) * 2.0 if align == "CENTER" else (x - x1))
                if align == "CENTER" and x1 is not None:
                    avail = max(8.0, (x1 - x) * 2.0)
                draw_txt = _ellipsize(fid, txt, avail)
            if not draw_txt:
                continue
            tw, th = blf.dimensions(fid, draw_txt)
            if abs(rot) > 1e-4:
                mid_y = (y0 + y1) * 0.5
                if align == "CENTER":
                    ox = -tw * 0.5
                elif align == "RIGHT":
                    ox = -tw
                else:
                    ox = 0.0
                oy = -th * 0.42
                ca, sa = math.cos(rot), math.sin(rot)
                px = x + ox * ca - oy * sa
                py = mid_y + ox * sa + oy * ca
                blf.position(fid, px, py, 0)
                try:
                    blf.enable(fid, blf.ROTATION)
                    blf.rotation(fid, rot)
                except Exception:
                    pass
            else:
                if align == "CENTER":
                    tx = x - tw * 0.5
                elif align == "RIGHT":
                    tx = x - tw
                else:
                    tx = x
                ty = y0 + (y1 - y0 - th) * 0.5 + 1.0
                blf.position(fid, round(tx), round(ty), 0)
            blf.color(fid, *col)
            if shadow:
                try:
                    blf.enable(fid, blf.SHADOW)
                    blf.shadow(fid, 3, 0.0, 0.0, 0.0, 0.65)
                    blf.shadow_offset(fid, 1, -1)
                except Exception:
                    pass
            blf.draw(fid, draw_txt)
            if abs(rot) > 1e-4:
                try:
                    blf.rotation(fid, 0.0)
                    blf.disable(fid, blf.ROTATION)
                except Exception:
                    pass
            if shadow:
                try:
                    blf.disable(fid, blf.SHADOW)
                except Exception:
                    pass
        self._texts.clear()

        gpu.state.blend_set("NONE")


# ---------------------------------------------------------------------------
# Texture & Video Decoding Pipeline (Bounded LRU)
# ---------------------------------------------------------------------------

def _make_gpu_texture_from_rgba(rgba_data, w, h):
    if _np is not None:
        if isinstance(rgba_data, _np.ndarray) and _np.issubdtype(rgba_data.dtype, _np.floating):
            arr = _np.ascontiguousarray(rgba_data.ravel(), dtype=_np.float32)
        elif isinstance(rgba_data, (bytes, bytearray, memoryview)):
            arr = _np.frombuffer(rgba_data, dtype=_np.uint8).astype(_np.float32) * (1.0 / 255.0)
        else:
            arr = rgba_data.astype(_np.float32).ravel() * (1.0 / 255.0)
        arr = _np.ascontiguousarray(arr, dtype=_np.float32)
    else:
        arr = [b * (1.0 / 255.0) for b in rgba_data]
    buf = gpu.types.Buffer("FLOAT", w * h * 4, arr)
    return gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)


def _fit_dims(src_w, src_h, max_dim):
    if src_w <= 0 or src_h <= 0:
        return 1, 1
    if max(src_w, src_h) <= max_dim:
        return src_w, src_h
    scale = max_dim / float(max(src_w, src_h))
    return max(1, int(round(src_w * scale))), max(1, int(round(src_h * scale)))


class VideoDecoder:
    """Multi-backend video frame extractor (OpenCV -> FFmpeg -> Blender)."""

    def __init__(self):
        self._caps = OrderedDict()   # path -> (cap, frame_count, fps, w, h)
        self._cap_pos = {}           # path -> next expected frame index
        self._meta = OrderedDict()   # path -> (frame_count, fps, w, h)

    @property
    def backend_name(self):
        if _cv2 is not None:
            return "OpenCV"
        if _FFMPEG_BIN is not None:
            return "FFmpeg"
        return "Blender"

    def close_all(self):
        for cap, *_ in self._caps.values():
            try:
                cap.release()
            except Exception:
                pass
        self._caps.clear()
        self._cap_pos.clear()
        self._meta.clear()

    def _get_cv2_cap(self, path):
        if path in self._caps:
            self._caps.move_to_end(path)
            return self._caps[path]
        cap = _cv2.VideoCapture(path)
        if not cap or not cap.isOpened():
            if cap:
                cap.release()
            return None
        fc = int(cap.get(_cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(cap.get(_cv2.CAP_PROP_FPS) or 24.0)
        if fps <= 0.0:
            fps = 24.0
        w = int(cap.get(_cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(_cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        entry = (cap, max(1, fc), fps, w, h)
        self._caps[path] = entry
        while len(self._caps) > MAX_CAP_HANDLES:
            old_path, old = self._caps.popitem(last=False)
            self._cap_pos.pop(old_path, None)
            try:
                old[0].release()
            except Exception:
                pass
        return entry

    def get_meta(self, path):
        """Return (frame_count, fps, width, height)."""
        if path in self._meta:
            return self._meta[path]
        if _cv2 is not None:
            entry = self._get_cv2_cap(path)
            if entry:
                _, fc, fps, w, h = entry
                self._meta[path] = (fc, fps, w, h)
                return self._meta[path]
        if _FFPROBE_BIN is not None:
            try:
                out = subprocess.check_output(
                    [
                        _FFPROBE_BIN, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,r_frame_rate,nb_frames,duration",
                        "-of", "json", path,
                    ],
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                info = json.loads(out.decode("utf-8", "ignore"))
                streams = info.get("streams") or []
                if streams:
                    st = streams[0]
                    w = int(st.get("width") or 0)
                    h = int(st.get("height") or 0)
                    rfr = st.get("r_frame_rate", "24/1")
                    num, den = (rfr.split("/") + ["1"])[:2]
                    fps = float(num) / max(1.0, float(den))
                    nb = st.get("nb_frames")
                    if nb and str(nb).isdigit():
                        fc = int(nb)
                    else:
                        dur = float(st.get("duration") or 1.0)
                        fc = max(1, int(round(dur * fps)))
                    self._meta[path] = (max(1, fc), fps, w, h)
                    return self._meta[path]
            except Exception:
                pass
        return (1, 24.0, 0, 0)

    def decode_frame_bgr(self, path, norm_pos=0.1, max_dim=THUMB_DECODE_DIM, frame_idx=None):
        """Decode video frame via OpenCV into a resized BGR numpy array: (bgr, src_w, src_h) or None."""
        if _cv2 is None or _np is None:
            return None
        norm_pos = _clamp01(norm_pos)
        entry = self._get_cv2_cap(path)
        if not entry:
            return None
        cap, fc, _fps, src_w, src_h = entry
        if frame_idx is not None:
            target_idx = min(max(0, int(frame_idx)), max(0, fc - 1))
        else:
            target_idx = min(max(0, int(round(norm_pos * max(0, fc - 1)))), max(0, fc - 1))
        if self._cap_pos.get(path) != target_idx:
            cap.set(_cv2.CAP_PROP_POS_FRAMES, target_idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            self._cap_pos.pop(path, None)
            return None
        self._cap_pos[path] = target_idx + 1
        fh, fw = frame.shape[:2]
        src_w = src_w or fw
        src_h = src_h or fh
        tw, th = _fit_dims(fw, fh, max_dim)
        if (tw, th) != (fw, fh):
            frame = _cv2.resize(frame, (tw, th), interpolation=_cv2.INTER_AREA)
        return (frame, src_w, src_h)

    def decode_frame(self, path, norm_pos=0.1, max_dim=THUMB_DECODE_DIM, save_cache_path=None, frame_idx=None):
        """Decode frame at normalized [0..1] position (or exact frame_idx). Returns (tex, src_w, src_h, img_db_or_None)."""
        norm_pos = _clamp01(norm_pos)

        # 1. OpenCV
        res = self.decode_frame_bgr(path, norm_pos, max_dim=max_dim, frame_idx=frame_idx)
        if res is not None:
            frame, src_w, src_h = res
            fh, fw = frame.shape[:2]
            if save_cache_path:
                _save_bgr_to_disk_cache(frame, save_cache_path)
            rgba = _cv2.cvtColor(frame, _cv2.COLOR_BGR2RGBA)
            rgba = _np.ascontiguousarray(rgba[::-1])
            tex = _make_gpu_texture_from_rgba(rgba, fw, fh)
            return (tex, src_w, src_h, None)

        # 2. FFmpeg pipe
        if _FFMPEG_BIN is not None:
            fc, fps, src_w, src_h = self.get_meta(path)
            if src_w > 0 and src_h > 0:
                dur = max(0.0, (fc - 1) / max(1.0, fps))
                ts = norm_pos * dur
                tw, th = _fit_dims(src_w, src_h, max_dim)
                try:
                    raw = subprocess.check_output(
                        [
                            _FFMPEG_BIN, "-ss", f"{ts:.3f}", "-i", path,
                            "-frames:v", "1", "-vf", f"scale={tw}:{th},vflip",
                            "-f", "rawvideo", "-pix_fmt", "rgba", "-",
                        ],
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                    )
                    if len(raw) == tw * th * 4:
                        if save_cache_path and _cv2 is not None and _np is not None:
                            arr = _np.frombuffer(raw, dtype=_np.uint8).reshape((th, tw, 4))
                            bgr = _cv2.cvtColor(arr[::-1], _cv2.COLOR_RGBA2BGR)
                            _save_bgr_to_disk_cache(bgr, save_cache_path)
                        tex = _make_gpu_texture_from_rgba(raw, tw, th)
                        return (tex, src_w, src_h, None)
                except Exception:
                    pass

        # 3. Native Blender fallback (poster frame)
        return _load_blender_image_tex(path)


def _thumb_cache_key(item):
    ext = os.path.splitext(item["name"])[1].lower()
    tm_tag = "|tm1" if ext in HDR_EXTS else ""
    raw = f"{item['name']}|{item['size']}|{int(item['mtime'])}{tm_tag}".encode("utf-8")
    return hashlib.md5(raw).hexdigest()[:12]


def _thumb_cache_path(folder, item, suffix="poster", ext=".jpg"):
    return os.path.join(folder, THUMB_CACHE_DIR, f"{_thumb_cache_key(item)}_{suffix}{ext}")


def _find_disk_cache(folder, item, suffix="poster"):
    for ext in (".jpg", ".png"):
        p = _thumb_cache_path(folder, item, suffix=suffix, ext=ext)
        if os.path.isfile(p):
            return p
    return None


def _play_disk_cache_path(item, frame_idx, max_dim, ext=".jpg"):
    key = _thumb_cache_key(item)
    return os.path.join(LOCAL_PLAY_CACHE_DIR, f"{key}_{int(max_dim)}", f"f{int(frame_idx):05d}{ext}")


def _find_play_disk_cache(item, frame_idx, max_dim):
    for ext in (".jpg", ".png"):
        p = _play_disk_cache_path(item, frame_idx, max_dim, ext=ext)
        if os.path.isfile(p):
            return p
    return None


def _atomic_write_bytes(dest_path, data):
    parent = os.path.dirname(dest_path)
    tmp_path = f"{dest_path}.{os.getpid()}.tmp"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _save_bgr_to_disk_cache(frame, cache_path):
    if _cv2 is None or not cache_path:
        return
    try:
        if frame.ndim == 2:
            bgr = _cv2.cvtColor(frame, _cv2.COLOR_GRAY2BGR)
        elif frame.shape[2] == 4:
            bgr = _cv2.cvtColor(frame, _cv2.COLOR_BGRA2BGR)
        else:
            bgr = frame
        ok, buf = _cv2.imencode(".jpg", bgr, [_cv2.IMWRITE_JPEG_QUALITY, 85])
        if ok:
            _atomic_write_bytes(cache_path, buf.tobytes())
    except Exception:
        pass


def _save_image_via_imbuf(src_path, max_dim, cache_path):
    if not cache_path:
        return
    png_dest = os.path.splitext(cache_path)[0] + ".png"
    tmp_png = f"{png_dest}.{os.getpid()}.tmp.png"
    try:
        import imbuf
        ibuf = imbuf.load(src_path)
        if ibuf is None:
            return
        w, h = int(ibuf.size[0]), int(ibuf.size[1])
        tw, th = _fit_dims(w, h, max_dim)
        if (tw, th) != (w, h):
            ibuf.resize((tw, th))
        os.makedirs(os.path.dirname(png_dest), exist_ok=True)
        imbuf.write(ibuf, filepath=tmp_png)
        if os.path.isfile(tmp_png):
            os.replace(tmp_png, png_dest)
    except Exception:
        try:
            if os.path.exists(tmp_png):
                os.remove(tmp_png)
        except Exception:
            pass


def _load_blender_image_tex(path):
    """Load an image or movie poster via bpy.data.images and keep datablock alive with tex."""
    try:
        img = bpy.data.images.load(path, check_existing=False)
        img.name = f"{TEMP_IMG_PREFIX}{os.path.basename(path)}"
        w, h = int(img.size[0]), int(img.size[1])
        tex = gpu.texture.from_image(img)
        return (tex, w, h, img)
    except Exception:
        return None


def _tonemap_linear_rgba(rgba_f32):
    """Fast ACES filmic tonemap + sRGB OETF on a (H, W, 4) float32 linear RGBA array."""
    out = rgba_f32.copy()
    rgb = _np.maximum(out[..., :3], 0.0)
    mapped = (rgb * (2.51 * rgb + 0.03)) / (rgb * (2.43 * rgb + 0.59) + 0.14)
    mapped = _np.clip(mapped, 0.0, 1.0)
    srgb = _np.where(
        mapped <= 0.0031308,
        mapped * 12.92,
        1.055 * _np.power(_np.maximum(mapped, 0.0), 1.0 / 2.4) - 0.055,
    )
    out[..., :3] = _np.clip(srgb, 0.0, 1.0)
    out[..., 3] = _np.clip(out[..., 3], 0.0, 1.0)
    return _np.ascontiguousarray(out, dtype=_np.float32)


def _read_hdr_tonemapped_rgba(path, max_dim=THUMB_DECODE_DIM):
    """Load an EXR/HDR via Blender, downscale, and tonemap to (mapped_rgba_f32, src_w, src_h) or None."""
    if _np is None:
        return None
    img = None
    try:
        img = bpy.data.images.load(path, check_existing=False)
        img.name = f"{TEMP_IMG_PREFIX}{os.path.basename(path)}"
        src_w, src_h = int(img.size[0]), int(img.size[1])
        if src_w <= 0 or src_h <= 0:
            return None
        tw, th = _fit_dims(src_w, src_h, max_dim)
        if (tw, th) != (src_w, src_h):
            img.scale(tw, th)
        arr = _np.empty(tw * th * 4, dtype=_np.float32)
        img.pixels.foreach_get(arr)
        mapped = _tonemap_linear_rgba(arr.reshape((th, tw, 4)))
        return mapped, src_w, src_h
    except Exception:
        return None
    finally:
        if img is not None:
            _safe_remove_image(img)


def _load_hdr_tonemapped(path, max_dim=THUMB_DECODE_DIM, save_cache_path=None):
    res = _read_hdr_tonemapped_rgba(path, max_dim=max_dim)
    if res is None:
        return _load_blender_image_tex(path)
    mapped, src_w, src_h = res
    th, tw = mapped.shape[:2]
    if save_cache_path and _cv2 is not None:
        bgr_u8 = (_np.clip(mapped[::-1, :, 2::-1], 0.0, 1.0) * 255.0).astype(_np.uint8)
        _save_bgr_to_disk_cache(bgr_u8, save_cache_path)
    buf = gpu.types.Buffer("FLOAT", tw * th * 4, _np.ascontiguousarray(mapped.ravel()))
    tex = gpu.types.GPUTexture((tw, th), format="RGBA8", data=buf)
    return (tex, src_w, src_h, None)


def _load_image_tex(path, max_dim=THUMB_DECODE_DIM, save_cache_path=None):
    """Fast image decode (cv2 resize if available, HDR tonemap for EXR/HDR, else native Blender)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in HDR_EXTS and _np is not None:
        return _load_hdr_tonemapped(path, max_dim=max_dim, save_cache_path=save_cache_path)
    if _cv2 is not None and _np is not None:
        if ext not in {".exr", ".hdr", ".cin", ".dpx"}:
            try:
                data = _np.fromfile(path, dtype=_np.uint8)
                frame = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
                if frame is not None:
                    fh, fw = frame.shape[:2]
                    tw, th = _fit_dims(fw, fh, max_dim)
                    if (tw, th) != (fw, fh):
                        frame = _cv2.resize(frame, (tw, th), interpolation=_cv2.INTER_AREA)
                    if save_cache_path:
                        _save_bgr_to_disk_cache(frame, save_cache_path)
                    if frame.ndim == 2:
                        rgba = _cv2.cvtColor(frame, _cv2.COLOR_GRAY2RGBA)
                    elif frame.shape[2] == 4:
                        rgba = _cv2.cvtColor(frame, _cv2.COLOR_BGRA2RGBA)
                    else:
                        rgba = _cv2.cvtColor(frame, _cv2.COLOR_BGR2RGBA)
                    rgba = _np.ascontiguousarray(rgba[::-1])
                    tex = _make_gpu_texture_from_rgba(rgba, tw, th)
                    return (tex, fw, fh, None)
            except Exception:
                pass
    if save_cache_path:
        _save_image_via_imbuf(path, max_dim, save_cache_path)
    return _load_blender_image_tex(path)


def _encode_bgr_jpeg(frame, quality=PLAY_CACHE_JPEG_QUALITY):
    if _cv2 is None or frame is None:
        return None
    try:
        if frame.ndim == 2:
            bgr = _cv2.cvtColor(frame, _cv2.COLOR_GRAY2BGR)
        elif frame.shape[2] == 4:
            bgr = _cv2.cvtColor(frame, _cv2.COLOR_BGRA2BGR)
        else:
            bgr = frame
        ok, buf = _cv2.imencode(".jpg", bgr, [_cv2.IMWRITE_JPEG_QUALITY, int(quality)])
        return buf.tobytes() if ok else None
    except Exception:
        return None


def _decode_jpeg_bytes_to_tex(jpeg_bytes, src_w=0, src_h=0):
    if _cv2 is None or _np is None or not jpeg_bytes:
        return None
    try:
        arr = _np.frombuffer(jpeg_bytes, dtype=_np.uint8)
        frame = _cv2.imdecode(arr, _cv2.IMREAD_COLOR)
        if frame is None:
            return None
        fh, fw = frame.shape[:2]
        rgba = _cv2.cvtColor(frame, _cv2.COLOR_BGR2RGBA)
        rgba = _np.ascontiguousarray(rgba[::-1])
        tex = _make_gpu_texture_from_rgba(rgba, fw, fh)
        return (tex, src_w or fw, src_h or fh, None)
    except Exception:
        return None


class ByteBudgetLRUCache:
    """Bounded byte-budget LRU cache for compressed JPEG frame bytes in RAM."""

    def __init__(self, max_bytes):
        self.max_bytes = max(1, int(max_bytes))
        self.total_bytes = 0
        self._items = OrderedDict()  # key -> (jpeg_bytes, src_w, src_h)

    def __contains__(self, key):
        return key in self._items

    def get(self, key):
        val = self._items.get(key)
        if val is not None:
            self._items.move_to_end(key)
        return val

    def put(self, key, jpeg_bytes, src_w=0, src_h=0):
        if not jpeg_bytes:
            return
        if key in self._items:
            old = self._items.pop(key)
            self.total_bytes -= len(old[0])
        self._items[key] = (jpeg_bytes, int(src_w), int(src_h))
        self.total_bytes += len(jpeg_bytes)
        while self.total_bytes > self.max_bytes and self._items:
            _, evicted = self._items.popitem(last=False)
            self.total_bytes -= len(evicted[0])

    def clear(self):
        self._items.clear()
        self.total_bytes = 0


class TextureLRUCache:
    """Bounded OrderedDict LRU cache managing GPUTexture + temporary bpy.data.images lifetime."""

    def __init__(self, max_items):
        self.max_items = max_items
        self._items = OrderedDict()  # key -> (tex, w, h, img_db_or_None)

    def get(self, key):
        val = self._items.get(key)
        if val is not None:
            self._items.move_to_end(key)
        return val

    def put(self, key, val):
        if key in self._items:
            old = self._items.pop(key)
            if old and old[3] is not None and old[3] is not val[3]:
                _safe_remove_image(old[3])
        self._items[key] = val
        while len(self._items) > self.max_items:
            _, evicted = self._items.popitem(last=False)
            if evicted and evicted[3] is not None:
                _safe_remove_image(evicted[3])

    def clear(self):
        for val in self._items.values():
            if val and val[3] is not None:
                _safe_remove_image(val[3])
        self._items.clear()


def _safe_remove_image(img):
    try:
        if img is not None and img.name in bpy.data.images:
            bpy.data.images.remove(img)
    except Exception:
        pass


def _cleanup_all_temp_images():
    try:
        for img in list(bpy.data.images):
            if img.name.startswith(TEMP_IMG_PREFIX):
                bpy.data.images.remove(img)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Browser State & Sidecar Persistence
# ---------------------------------------------------------------------------

class BrowserState:
    def __init__(self):
        self.folder = ""
        self.all_items = []       # list of dicts: name, path, is_video, size, mtime
        self.item_by_path = {}    # path -> item dict
        self.filtered_items = []  # filtered & sorted subset of all_items
        self.ratings = {}         # filename -> int (0..5)
        self.undo_stack = []      # list of (filename, old_rating, new_rating)
        self.sort_mode = "NAME"   # NAME, DATE, RATING
        self.scroll_y = 0.0
        self.max_scroll = 0.0
        self.selected_path = ""
        self.selected_paths = set()
        self.selection_order = []
        self._renumbered_field_indices = set()
        self.anchor_path = ""
        self.show_preview = True
        self.area_panes = {}      # area_ptr -> [show_grid, show_preview]
        self.splitter_ratio = 0.62
        self.dragging_splitter = False
        self.grid_view_rects = {}  # region_ptr -> (gx0, gy0, gx1, gy1)
        self.dragging_scrollbar = False
        self.export_progress = None  # {"label": str, "current": int, "total": int, "detail": str}

        # Hover & interaction
        self.mouse_x = -1.0
        self.mouse_y = -1.0
        self.hover_path = ""
        self.hover_star = 0       # 1..5 when hovering a star on a card
        self.hover_star_path = ""
        self.hover_scrub_t = 0.1
        self.hover_scrub_slot = -1
        self.hover_kind = ""
        self.last_scrub_decode_t = 0.0

        # Preview state
        self.preview_key = None
        self.preview_entry = None  # (tex, w, h, img)
        self.preview_norm_t = 0.1
        self.preview_playing = False
        self.preview_last_tick = 0.0
        self.preview_frame = 0
        self.preview_total_frames = 1
        self.preview_fps = 24.0
        self.view_zoom = 0.0        # 0.0 = Fit to Window; > 0.0 = explicit scale factor
        self.view_pan_x = 0.0
        self.view_pan_y = 0.0
        self.last_fit_scale = 1.0
        self.dragging_pan = False
        self.preview_view_rects = {}  # region_ptr -> (px0, py0, px1, py1)
        self.preview_img_rects = {}   # region_ptr -> (dx0, dy0, dw, dh)

        # Compare mode state
        self.compare_mode = False
        self.compare_split = 0.5
        self.compare_entry = None
        self.compare_key = None
        self.dragging_compare = False

        # Sequence mode state
        self.sequence_mode = False
        self.sequence_segments = []

        # Caches & progressive loading
        self.decoder = VideoDecoder()
        self.thumb_cache = TextureLRUCache(MAX_THUMB_TEX)
        self.scrub_cache = TextureLRUCache(MAX_SCRUB_TEX)
        self.preview_cache = TextureLRUCache(MAX_PREVIEW_TEX)
        self.ram_jpeg_cache = ByteBudgetLRUCache(MAX_RAM_CACHE_BYTES)
        self.pending_thumbs = OrderedDict()  # path -> is_video
        self.failed_paths = set()
        self._loader_timer_active = False
        self._play_timer_active = False
        self._prefetch_timer_active = False

        # Vector & text annotations
        self.annotations = {}
        self.annot_tool = "SCRUB"  # SCRUB, SELECT, PEN, ARROW, RECT, TEXT
        self.annot_color_idx = 0
        self.annot_color = list(ANNOT_COLORS[0][1])
        self.annot_width = 3.0
        self.annot_text_size = 14.0
        self.f_sizing_active = False
        self.f_sizing_center = (0.0, 0.0)
        self.active_stroke = None
        self.selected_annot_ids = set()  # {("stroke", id), ("text", id)}
        self.annot_marquee = None        # (x0, y0, x1, y1) in region px
        self.selected_text_id = ""
        self.editing_text_id = ""
        self.edit_cursor = 0
        self._last_text_click = (0.0, "")
        self._text_seq = 0
        self._stroke_seq = 0
        self._stamp_seq = 0
        self.stamp_asset_cache = {}

        # Recent & Starred folders / stamps
        self.recent_folders = []
        self.starred_folders = []
        self.recent_stamps = []
        self.load_folder_prefs()

    def get_rating(self, filename):
        return int(self.ratings.get(filename, 1))

    def set_view_zoom(self, zoom):
        z = float(zoom)
        if z <= 0.0:
            self.view_zoom = 0.0
            self.view_pan_x = 0.0
            self.view_pan_y = 0.0
        else:
            self.view_zoom = max(0.1, min(8.0, z))

    def reset_view(self):
        self.set_view_zoom(0.0)

    def is_in_preview(self, region, mx, my):
        if region is None:
            return False
        rect = self.preview_view_rects.get(region.as_pointer())
        if rect is not None:
            rx0, ry0, rx1, ry1 = rect
            return rx0 <= mx <= rx1 and ry0 <= my <= ry1
        return False

    def is_in_grid(self, region, mx, my):
        if region is None:
            return False
        rect = self.grid_view_rects.get(region.as_pointer())
        if rect is not None:
            rx0, ry0, rx1, ry1 = rect
            return rx0 <= mx <= rx1 and ry0 <= my <= ry1
        return False

    def load_sidecar(self, folder):
        self.ratings = {}
        sidecar_path = os.path.join(folder, SIDECAR_NAME)
        if os.path.isfile(sidecar_path):
            try:
                with open(sidecar_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                raw = data.get("ratings", {}) if isinstance(data, dict) else {}
                for k, v in raw.items():
                    if isinstance(v, int):
                        self.ratings[k] = max(0, min(5, v))
            except Exception as e:
                print(f"[MediaBrowser] Failed to read sidecar: {e}")

    def save_sidecar(self):
        if not self.folder or not os.path.isdir(self.folder):
            return
        sidecar_path = os.path.join(self.folder, SIDECAR_NAME)
        payload = {"version": 1, "ratings": self.ratings}
        try:
            with open(sidecar_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
        except Exception as e:
            print(f"[MediaBrowser] Failed to save sidecar: {e}")

    def _folder_prefs_path(self):
        try:
            cfg = bpy.utils.user_resource("CONFIG")
            if cfg:
                return os.path.join(cfg, "dumb_media_browser_folders.json")
        except Exception:
            pass
        return os.path.join(os.path.expanduser("~"), ".dumb_media_browser_folders.json")

    def _norm_folder_key(self, folder):
        return os.path.normcase(os.path.normpath(folder or ""))

    def load_folder_prefs(self):
        self.recent_folders = []
        self.starred_folders = []
        self.recent_stamps = []
        p = self._folder_prefs_path()
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.recent_folders = [str(x) for x in data.get("recent", []) if x][:MAX_RECENT_FOLDERS]
                    self.starred_folders = [str(x) for x in data.get("starred", []) if x]
                    self.recent_stamps = [str(x) for x in data.get("recent_stamps", []) if x][:12]
            except Exception as e:
                print(f"[MediaBrowser] Failed to read folder prefs: {e}")

    def save_folder_prefs(self):
        p = self._folder_prefs_path()
        payload = {
            "version": 1,
            "recent": self.recent_folders,
            "starred": self.starred_folders,
            "recent_stamps": self.recent_stamps,
        }
        try:
            raw = json.dumps(payload, indent=2).encode("utf-8")
            _atomic_write_bytes(p, raw)
        except Exception as e:
            print(f"[MediaBrowser] Failed to save folder prefs: {e}")

    def add_recent_stamp(self, stamp_path):
        if not stamp_path:
            return
        norm = os.path.normpath(stamp_path)
        key = self._norm_folder_key(norm)
        self.recent_stamps = [p for p in self.recent_stamps if self._norm_folder_key(p) != key]
        self.recent_stamps.insert(0, norm)
        self.recent_stamps = self.recent_stamps[:12]
        self.save_folder_prefs()

    def add_recent_folder(self, folder):
        if not folder or not os.path.isdir(folder):
            return
        norm = os.path.normpath(folder)
        key = self._norm_folder_key(norm)
        self.recent_folders = [p for p in self.recent_folders if self._norm_folder_key(p) != key]
        self.recent_folders.insert(0, norm)
        self.recent_folders = self.recent_folders[:MAX_RECENT_FOLDERS]
        self.save_folder_prefs()

    def is_folder_starred(self, folder):
        if not folder:
            return False
        key = self._norm_folder_key(folder)
        return any(self._norm_folder_key(p) == key for p in self.starred_folders)

    def toggle_star_folder(self, folder):
        if not folder:
            return False
        norm = os.path.normpath(folder)
        key = self._norm_folder_key(norm)
        if self.is_folder_starred(norm):
            self.starred_folders = [p for p in self.starred_folders if self._norm_folder_key(p) != key]
            self.save_folder_prefs()
            return False
        self.starred_folders.append(norm)
        self.save_folder_prefs()
        return True

    def unstar_folder(self, folder):
        if not folder:
            return
        key = self._norm_folder_key(folder)
        self.starred_folders = [p for p in self.starred_folders if self._norm_folder_key(p) != key]
        self.save_folder_prefs()

    def clear_recent_folders(self):
        self.recent_folders = []
        self.save_folder_prefs()

    def load_annotations(self, folder):
        self.annotations = {}
        annot_path = os.path.join(folder, ANNOT_SIDECAR)
        if os.path.isfile(annot_path):
            try:
                with gzip.open(annot_path, "rb") as f:
                    data = json.loads(f.read().decode("utf-8"))
                media = data.get("media", {}) if isinstance(data, dict) else {}
                if isinstance(media, dict):
                    self.annotations = media
            except Exception as e:
                print(f"[MediaBrowser] Failed to read annotations: {e}")

    def save_annotations(self):
        if not self.folder or not os.path.isdir(self.folder):
            return
        # Prune empty frame entries and empty media entries
        for mkey in list(self.annotations.keys()):
            mdata = self.annotations[mkey]
            frames = mdata.get("frames", {}) if isinstance(mdata, dict) else {}
            for fkey in list(frames.keys()):
                fdata = frames[fkey]
                if not fdata.get("strokes") and not fdata.get("texts") and not fdata.get("stamps"):
                    frames.pop(fkey, None)
            if not frames:
                self.annotations.pop(mkey, None)

        annot_path = os.path.join(self.folder, ANNOT_SIDECAR)
        if not self.annotations:
            try:
                if os.path.isfile(annot_path):
                    os.remove(annot_path)
            except Exception:
                pass
            return
        payload = {"version": 1, "media": self.annotations}
        try:
            raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            _atomic_write_bytes(annot_path, gzip.compress(raw))
        except Exception as e:
            print(f"[MediaBrowser] Failed to save annotations: {e}")

    def get_annot_ranges(self, filename):
        mdata = self.annotations.get(filename)
        if not mdata:
            return []
        res = []
        for fkey, fdata in mdata.get("frames", {}).items():
            if fdata.get("strokes") or fdata.get("texts") or fdata.get("stamps"):
                try:
                    sf = int(fkey)
                    ef = max(sf, int(fdata.get("end_frame", sf)))
                    res.append((sf, ef, fdata))
                except Exception:
                    pass
        res.sort(key=lambda x: (x[0], x[1]))
        return res

    def get_active_annots(self, filename, frame_idx):
        fi = int(frame_idx)
        return [(sf, ef, fd) for sf, ef, fd in self.get_annot_ranges(filename) if sf <= fi <= ef]

    def get_merged_active_annot(self, filename, frame_idx):
        active = self.get_active_annots(filename, frame_idx)
        if not active:
            return None
        if len(active) == 1:
            self.ensure_annot_ids(active[0][2])
            return active[0][2]
        strokes = []
        texts = []
        stamps = []
        for _sf, _ef, fd in active:
            self.ensure_annot_ids(fd)
            strokes.extend(fd.get("strokes", ()))
            texts.extend(fd.get("texts", ()))
            stamps.extend(fd.get("stamps", ()))
        return {
            "frame": int(frame_idx),
            "strokes": strokes,
            "texts": texts,
            "stamps": stamps,
        }

    def set_annot_range(self, filename, old_start, new_start, new_end, save=True):
        mdata = self.annotations.get(filename)
        if not mdata:
            return False
        frames = mdata.get("frames", {})
        old_key = str(int(old_start))
        fdata = frames.get(old_key)
        if fdata is None:
            return False
        ns = max(0, int(new_start))
        ne = max(ns, int(new_end))
        use_fps = float(mdata.get("fps") or 24.0)
        fdata["frame"] = ns
        fdata["end_frame"] = ne
        fdata["timecode"] = _frame_to_timecode(ns, use_fps)
        if ns != int(old_start):
            frames.pop(old_key, None)
            new_key = str(ns)
            existing = frames.get(new_key)
            if existing is not None and existing is not fdata:
                existing.setdefault("strokes", []).extend(fdata.get("strokes", ()))
                existing.setdefault("texts", []).extend(fdata.get("texts", ()))
                existing.setdefault("stamps", []).extend(fdata.get("stamps", ()))
                existing["frame"] = ns
                existing["end_frame"] = max(int(existing.get("end_frame", ns)), ne)
                existing["timecode"] = _frame_to_timecode(ns, use_fps)
            else:
                frames[new_key] = fdata
        if save:
            self.save_annotations()
        return True

    def get_frame_annot(self, filename, frame_idx, create=False, fps=24.0):
        if not create:
            return self.get_merged_active_annot(filename, frame_idx)
        fkey = str(int(frame_idx))
        mdata = self.annotations.get(filename)
        if mdata is None:
            mdata = {"fps": float(fps or 24.0), "frames": {}}
            self.annotations[filename] = mdata
        frames = mdata.setdefault("frames", {})
        fdata = frames.get(fkey)
        if fdata is None:
            use_fps = float(fps or mdata.get("fps") or 24.0)
            fdata = {
                "frame": int(frame_idx),
                "timecode": _frame_to_timecode(frame_idx, use_fps),
                "strokes": [],
                "texts": [],
                "stamps": [],
            }
            frames[fkey] = fdata
        self.ensure_annot_ids(fdata)
        return fdata

    def ensure_annot_ids(self, fdata):
        if not fdata:
            return
        for st in fdata.get("strokes", ()):
            if not st.get("id"):
                self._stroke_seq += 1
                st["id"] = f"s_{int(time.time() * 1000)}_{self._stroke_seq}"
        for tobj in fdata.get("texts", ()):
            if not tobj.get("id"):
                self._text_seq += 1
                tobj["id"] = f"t_{int(time.time() * 1000)}_{self._text_seq}"
        for stmp in fdata.get("stamps", ()):
            if not stmp.get("id"):
                self._stamp_seq += 1
                stmp["id"] = f"st_{int(time.time() * 1000)}_{self._stamp_seq}"

    def get_annotated_frames(self, filename):
        mdata = self.annotations.get(filename)
        if not mdata:
            return []
        res = []
        for fkey, fdata in mdata.get("frames", {}).items():
            if fdata.get("strokes") or fdata.get("texts") or fdata.get("stamps"):
                try:
                    res.append(int(fkey))
                except Exception:
                    pass
        res.sort()
        return res

    def add_stroke(self, filename, frame_idx, fps, stroke_dict):
        fdata = self.get_frame_annot(filename, frame_idx, create=True, fps=fps)
        if not stroke_dict.get("id"):
            self._stroke_seq += 1
            stroke_dict["id"] = f"s_{int(time.time() * 1000)}_{self._stroke_seq}"
        fdata["strokes"].append(stroke_dict)
        self.save_annotations()

    def add_text(self, filename, frame_idx, fps, u, v, text=""):
        self._text_seq += 1
        tid = f"t_{int(time.time() * 1000)}_{self._text_seq}"
        col = list(self.annot_color)
        obj = {"id": tid, "u": _clamp01(u), "v": _clamp01(v), "text": text, "color": col, "size": float(self.annot_text_size)}
        fdata = self.get_frame_annot(filename, frame_idx, create=True, fps=fps)
        fdata["texts"].append(obj)
        return obj

    def delete_text(self, filename, frame_idx, tid):
        active = self.get_active_annots(filename, frame_idx)
        if not active:
            return False
        changed = False
        for _sf, _ef, fdata in active:
            before = len(fdata.get("texts", []))
            fdata["texts"] = [t for t in fdata.get("texts", []) if t.get("id") != tid]
            if len(fdata["texts"]) != before:
                changed = True
        if changed:
            self.selected_annot_ids.discard(("text", tid))
            if self.selected_text_id == tid:
                self.selected_text_id = ""
            if self.editing_text_id == tid:
                self.editing_text_id = ""
            self.save_annotations()
            return True
        return False

    def delete_selected_annots(self, filename, frame_idx):
        if not self.selected_annot_ids:
            return False
        active = self.get_active_annots(filename, frame_idx)
        if not active:
            self.selected_annot_ids.clear()
            return False
        changed = False
        del_groups = set()
        for _sf, _ef, fdata in active:
            before_s = len(fdata.get("strokes", []))
            before_t = len(fdata.get("texts", []))
            before_st = len(fdata.get("stamps", []))
            for stmp in fdata.get("stamps", ()):
                if ("stamp", stmp.get("id", "")) in self.selected_annot_ids and stmp.get("group_id"):
                    del_groups.add(stmp.get("group_id"))
            fdata["strokes"] = [
                st for st in fdata.get("strokes", [])
                if ("stroke", st.get("id", "")) not in self.selected_annot_ids
            ]
            fdata["texts"] = [
                t for t in fdata.get("texts", [])
                if ("text", t.get("id", "")) not in self.selected_annot_ids
            ]
            fdata["stamps"] = [
                stmp for stmp in fdata.get("stamps", [])
                if ("stamp", stmp.get("id", "")) not in self.selected_annot_ids
            ]
            if (
                len(fdata["strokes"]) != before_s
                or len(fdata["texts"]) != before_t
                or len(fdata.get("stamps", [])) != before_st
            ):
                changed = True
        if del_groups:
            sel_items = self.get_selected_items()
            for it in sel_items:
                if it["name"] == filename:
                    continue
                for fkey, ofd in (self.annotations.get(it["name"], {}).get("frames", {}) or {}).items():
                    ost = ofd.get("stamps", [])
                    if ost:
                        nb = len(ost)
                        ofd["stamps"] = [s for s in ost if s.get("group_id") not in del_groups]
                        if len(ofd["stamps"]) != nb:
                            changed = True
        self.selected_annot_ids.clear()
        self.selected_text_id = ""
        self.editing_text_id = ""
        if changed:
            self.save_annotations()
        return changed

    def add_stamp_to_selected(self, stamp_path, fields=None, pos_id="TL", scale=0.14):
        norm_p = os.path.normpath(stamp_path)
        asset = _load_stamp_asset(norm_p)
        aspect = asset["aspect"]
        base_fields = fields if fields is not None else asset["fields"]
        self._stamp_seq += 1
        group_id = f"sg_{int(time.time() * 1000)}_{self._stamp_seq}"
        targets = self.get_selected_items_in_order()
        if not targets:
            cur = next((it for it in self.filtered_items if it["path"] == self.selected_path), None)
            if cur:
                targets = [cur]
        if not targets:
            return None, ""
        u, v = _stamp_preset_uv(pos_id, scale, aspect)
        active_id = None
        for it in targets:
            is_play = _item_is_playable(it)
            if is_play:
                f_idx = 0
                if it.get("is_sequence"):
                    tot_f = max(1, len(it.get("frames", ())))
                elif it["path"] == self.selected_path:
                    tot_f = max(1, self.preview_total_frames)
                else:
                    tot_f = max(1, int(self.decoder.get_meta(it["path"])[0] or 1))
            else:
                f_idx = 0
                tot_f = 1
            fps = self.preview_fps if it["path"] == self.selected_path else 24.0
            self._stamp_seq += 1
            st_id = f"st_{int(time.time() * 1000)}_{self._stamp_seq}"
            st_dict = {
                "id": st_id,
                "group_id": group_id,
                "path": norm_p,
                "u": u,
                "v": v,
                "scale": float(scale),
                "rot": 0.0,
                "opacity": 1.0,
                "blend": "NORMAL",
                "aspect": aspect,
                "fields": [dict(f) for f in base_fields],
            }
            fdata = self.get_frame_annot(it["name"], f_idx, create=True, fps=fps)
            if is_play and tot_f > 1:
                fdata["end_frame"] = max(int(fdata.get("end_frame", f_idx)), tot_f - 1)
            fdata.setdefault("stamps", []).append(st_dict)
            if it["path"] == self.selected_path or active_id is None:
                active_id = st_id
        self.add_recent_stamp(norm_p)
        self.save_annotations()
        return active_id, group_id

    def sync_stamp_to_selected(self, src_stamp, sync_fields=True, skip_field_indices=None):
        if not src_stamp:
            return
        gid = src_stamp.get("group_id", "")
        spath = src_stamp.get("path", "")
        sid = src_stamp.get("id", "")
        skip_set = set(skip_field_indices or ())
        src_fields = src_stamp.get("fields", ())
        sel_items = self.get_selected_items()
        if len(sel_items) <= 1:
            self.save_annotations()
            return
        for it in sel_items:
            mdata = self.annotations.get(it["name"])
            if not mdata:
                continue
            for fdata in mdata.get("frames", {}).values():
                for stmp in fdata.get("stamps", ()):
                    if stmp.get("id") == sid:
                        continue
                    match = (gid and stmp.get("group_id") == gid) or (not gid and stmp.get("path") == spath)
                    if match:
                        stmp["u"] = float(src_stamp.get("u", 0.5))
                        stmp["v"] = float(src_stamp.get("v", 0.5))
                        stmp["scale"] = float(src_stamp.get("scale", 0.14))
                        stmp["rot"] = float(src_stamp.get("rot", 0.0))
                        stmp["opacity"] = float(src_stamp.get("opacity", 1.0))
                        stmp["blend"] = str(src_stamp.get("blend", "NORMAL"))
                        if sync_fields:
                            if skip_set:
                                dst_fields = stmp.get("fields", [])
                                merged_f = []
                                for fi, sf in enumerate(src_fields):
                                    if fi in skip_set and fi < len(dst_fields):
                                        merged_f.append(dict(dst_fields[fi]))
                                    else:
                                        merged_f.append(dict(sf))
                                stmp["fields"] = merged_f
                            else:
                                stmp["fields"] = [dict(f) for f in src_fields]
        self.save_annotations()

    def copy_annots_to_selected(self):
        item, f_idx, _fps = self.get_active_preview_target()
        if not item:
            return 0
        src_fdata = self.get_frame_annot(item["name"], f_idx, create=False)
        if not src_fdata:
            return 0
        target_ids = set(self.selected_annot_ids)
        if not target_ids and self.selected_text_id:
            target_ids.add(("text", self.selected_text_id))
        if target_ids:
            src_strokes = [st for st in src_fdata.get("strokes", ()) if ("stroke", st.get("id", "")) in target_ids]
            src_texts = [tb for tb in src_fdata.get("texts", ()) if ("text", tb.get("id", "")) in target_ids]
            src_stamps = [sm for sm in src_fdata.get("stamps", ()) if ("stamp", sm.get("id", "")) in target_ids]
        else:
            src_strokes = list(src_fdata.get("strokes", ()))
            src_texts = list(src_fdata.get("texts", ()))
            src_stamps = list(src_fdata.get("stamps", ()))
        if not (src_strokes or src_texts or src_stamps):
            return 0
        dst_items = [it for it in self.get_selected_items_in_order() if it["path"] != item["path"]]
        if not dst_items:
            return 0
        for it in dst_items:
            tot_f, dst_fps = self._item_timeline_meta(it)
            dst_f = max(0, min(tot_f - 1, f_idx)) if tot_f > 1 else 0
            df = self.get_frame_annot(it["name"], dst_f, create=True, fps=dst_fps)
            for st in src_strokes:
                self._stroke_seq += 1
                nst = dict(st)
                nst["id"] = f"s_{self._stroke_seq}"
                nst["pts"] = [list(p) for p in st.get("pts", ())]
                if "color" in nst:
                    nst["color"] = list(nst["color"])
                df.setdefault("strokes", []).append(nst)
            for tb in src_texts:
                self._text_seq += 1
                ntb = dict(tb)
                ntb["id"] = f"t_{self._text_seq}"
                if "color" in ntb:
                    ntb["color"] = list(ntb["color"])
                df.setdefault("texts", []).append(ntb)
            for sm in src_stamps:
                self._stamp_seq += 1
                nsm = dict(sm)
                nsm["id"] = f"st_{self._stamp_seq}"
                nsm["fields"] = [dict(f) for f in sm.get("fields", ())]
                df.setdefault("stamps", []).append(nsm)
            if src_stamps and _item_is_playable(it) and tot_f > 1 and dst_f == 0 and "end_frame" not in df:
                df["end_frame"] = tot_f - 1
        self.save_annotations()
        return len(dst_items)

    def recolor_selected_annots(self, filename, frame_idx, rgba):
        target_ids = set(self.selected_annot_ids)
        if not target_ids and self.selected_text_id:
            target_ids.add(("text", self.selected_text_id))
        if not target_ids:
            return False
        fdata = self.get_frame_annot(filename, frame_idx, create=False)
        if not fdata:
            return False
        col = list(rgba)
        changed = False
        for st in fdata.get("strokes", ()):
            if ("stroke", st.get("id", "")) in target_ids:
                st["color"] = col
                changed = True
        for tobj in fdata.get("texts", ()):
            if ("text", tobj.get("id", "")) in target_ids:
                tobj["color"] = col
                changed = True
        if changed:
            self.save_annotations()
        return changed

    def resize_selected_annots(self, filename, frame_idx, width, text_size=None):
        target_ids = set(self.selected_annot_ids)
        if not target_ids and self.selected_text_id:
            target_ids.add(("text", self.selected_text_id))
        if not target_ids:
            return False
        fdata = self.get_frame_annot(filename, frame_idx, create=False)
        if not fdata:
            return False
        w_val = float(width)
        t_val = float(text_size) if text_size is not None else None
        changed = False
        for st in fdata.get("strokes", ()):
            if ("stroke", st.get("id", "")) in target_ids:
                st["width"] = w_val
                changed = True
        if t_val is not None:
            for tobj in fdata.get("texts", ()):
                if ("text", tobj.get("id", "")) in target_ids:
                    tobj["size"] = t_val
                    changed = True
        if changed:
            self.save_annotations()
        return changed

    def clear_frame_annot(self, filename, frame_idx):
        mdata = self.annotations.get(filename)
        if not mdata:
            return False
        frames = mdata.get("frames", {})
        popped = frames.pop(str(int(frame_idx)), None)
        if popped is None:
            active = self.get_active_annots(filename, frame_idx)
            if active:
                popped = frames.pop(str(active[-1][0]), None)
        if popped is not None:
            self.selected_annot_ids.clear()
            self.annot_marquee = None
            self.selected_text_id = ""
            self.editing_text_id = ""
            self.save_annotations()
            return True
        return False

    def clear_media_annots(self, filename):
        if self.annotations.pop(filename, None) is not None:
            self.selected_annot_ids.clear()
            self.annot_marquee = None
            self.selected_text_id = ""
            self.editing_text_id = ""
            self.save_annotations()
            return True
        return False

    def undo_frame_annot(self, filename, frame_idx):
        mdata = self.annotations.get(filename)
        if not mdata:
            return False
        fdata = mdata.get("frames", {}).get(str(int(frame_idx)))
        if not fdata:
            active = self.get_active_annots(filename, frame_idx)
            if active:
                fdata = active[-1][2]
        if not fdata:
            return False
        if fdata.get("texts"):
            removed = fdata["texts"].pop()
            if self.selected_text_id == removed.get("id"):
                self.selected_text_id = ""
            self.save_annotations()
            return True
        if fdata.get("strokes"):
            fdata["strokes"].pop()
            self.save_annotations()
            return True
        return False

    def scan_folder(self, folder):
        folder = bpy.path.abspath(folder or "").strip()
        if folder:
            folder = os.path.normpath(folder)
        self.folder = folder
        self.all_items.clear()
        self.item_by_path.clear()
        self.filtered_items.clear()
        self.pending_thumbs.clear()
        self.failed_paths.clear()
        self.undo_stack.clear()
        self.scroll_y = 0.0
        self.thumb_cache.clear()
        self.scrub_cache.clear()
        self.preview_cache.clear()
        self.ram_jpeg_cache.clear()
        self.decoder.close_all()
        self.clear_preview()

        if not folder or not os.path.isdir(folder):
            return

        self.add_recent_folder(folder)
        self.load_sidecar(folder)
        self.load_annotations(folder)
        raw_images = []
        raw_videos = []
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if name.startswith("."):
                        continue
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
                        continue
                    try:
                        st = entry.stat()
                        size = st.st_size
                        mtime = st.st_mtime
                    except Exception:
                        size, mtime = 0, 0.0
                    rec = {"name": name, "path": entry.path, "size": size, "mtime": mtime}
                    if ext in VIDEO_EXTS:
                        raw_videos.append(rec)
                    else:
                        raw_images.append(rec)
        except Exception as e:
            print(f"[MediaBrowser] Scan error: {e}")

        for rec in raw_videos:
            item_dict = {
                "name": rec["name"],
                "display_name": rec["name"],
                "path": rec["path"],
                "is_video": True,
                "is_sequence": False,
                "frames": [rec["path"]],
                "size": rec["size"],
                "mtime": rec["mtime"],
            }
            self.all_items.append(item_dict)
            self.item_by_path[item_dict["path"]] = item_dict

        try:
            collapse = getattr(bpy.context.window_manager, "dumb_mb_collapse_seq", True)
        except Exception:
            collapse = True

        seq_groups = {}
        standalone_images = []
        if collapse:
            for rec in raw_images:
                m = _SEQ_RE.match(rec["name"])
                if m:
                    base, sep, frame_str, ext = m.groups()
                    key = (base, sep, ext.lower())
                    seq_groups.setdefault(key, []).append((int(frame_str), frame_str, ext, rec))
                else:
                    standalone_images.append(rec)
        else:
            standalone_images = raw_images

        for (base, sep, _ext_l), group in seq_groups.items():
            group.sort(key=lambda x: (x[0], x[3]["name"]))
            is_padded = any(len(g[1]) >= 2 and g[1].startswith("0") for g in group) or any(len(g[1]) >= 3 for g in group)
            if (len(group) >= 3 and (sep != "" or is_padded)) or (len(group) == 2 and is_padded):
                pad = len(group[0][1])
                ext_orig = group[0][2]
                first_f = group[0][1]
                last_f = group[-1][1]
                rating_key = f"{base}{sep}{'#' * max(1, pad)}.{ext_orig}"
                display_name = f"{rating_key} [{first_f}-{last_f}]"
                frames = [g[3]["path"] for g in group]
                item_dict = {
                    "name": rating_key,
                    "display_name": display_name,
                    "path": frames[0],
                    "is_video": False,
                    "is_sequence": True,
                    "frames": frames,
                    "size": sum(g[3]["size"] for g in group),
                    "mtime": max(g[3]["mtime"] for g in group),
                }
                self.all_items.append(item_dict)
                self.item_by_path[item_dict["path"]] = item_dict
            else:
                for g in group:
                    standalone_images.append(g[3])

        for rec in standalone_images:
            item_dict = {
                "name": rec["name"],
                "display_name": rec["name"],
                "path": rec["path"],
                "is_video": False,
                "is_sequence": False,
                "frames": [rec["path"]],
                "size": rec["size"],
                "mtime": rec["mtime"],
            }
            self.all_items.append(item_dict)
            self.item_by_path[item_dict["path"]] = item_dict

        self.rebuild_filtered()
        if self.filtered_items and not self.selected_path:
            self.select_item(self.filtered_items[0])

    def rebuild_filtered(self, wm=None):
        if wm is None:
            try:
                wm = bpy.context.window_manager
            except Exception:
                wm = None
        min_r = getattr(wm, "dumb_mb_min_rating", 1) if wm else 1
        media_f = getattr(wm, "dumb_mb_media_type", "ALL") if wm else "ALL"
        search = (getattr(wm, "dumb_mb_search", "") if wm else "").strip().lower()

        res = []
        for item in self.all_items:
            is_seq = item.get("is_sequence", False)
            if media_f == "IMAGE" and item["is_video"]:
                continue
            if media_f == "VIDEO" and not item["is_video"] and not is_seq:
                continue
            if search and search not in item.get("display_name", item["name"]).lower():
                continue
            if self.get_rating(item["name"]) < min_r:
                continue
            res.append(item)

        if self.sort_mode == "DATE":
            res.sort(key=lambda x: (-x["mtime"], x["name"].lower()))
        elif self.sort_mode == "RATING":
            res.sort(key=lambda x: (-self.get_rating(x["name"]), x["name"].lower()))
        else:
            res.sort(key=lambda x: x["name"].lower())

        self.filtered_items = res
        vis_paths = {it["path"] for it in res}
        self.selected_paths.intersection_update(vis_paths)
        self.selection_order = [p for p in self.selection_order if p in self.selected_paths]
        if self.anchor_path and self.anchor_path not in vis_paths:
            self.anchor_path = ""

    def set_rating(self, filename, new_rating, record_undo=True, wm=None):
        new_rating = max(0, min(5, int(new_rating)))
        old_rating = self.get_rating(filename)
        if old_rating == new_rating and filename in self.ratings:
            return

        # Track index before filtering in case item disappears
        old_idx = next(
            (i for i, it in enumerate(self.filtered_items) if it["name"] == filename),
            -1,
        )
        was_selected = any(
            it["name"] == filename and it["path"] == self.selected_path
            for it in self.filtered_items
        )

        self.ratings[filename] = new_rating
        self.save_sidecar()
        if record_undo:
            self.undo_stack.append((filename, old_rating, new_rating))
            if len(self.undo_stack) > 50:
                self.undo_stack.pop(0)

        self.rebuild_filtered(wm=wm)

        if was_selected:
            still_here = any(it["path"] == self.selected_path for it in self.filtered_items)
            if not still_here:
                if self.filtered_items:
                    next_idx = min(max(0, old_idx), len(self.filtered_items) - 1)
                    self.select_item(self.filtered_items[next_idx])
                else:
                    self.clear_preview()

    def undo_rating(self, wm=None):
        if not self.undo_stack:
            return False
        filename, old_rating, _ = self.undo_stack.pop()
        self.set_rating(filename, old_rating, record_undo=False, wm=wm)
        return True

    def clear_preview(self):
        self.preview_playing = False
        self.compare_mode = False
        self.sequence_mode = False
        self.sequence_segments = []
        self.selected_path = ""
        self.selected_paths.clear()
        self.selection_order.clear()
        self.anchor_path = ""
        self.preview_entry = None
        self.preview_key = None
        self.compare_entry = None
        self.compare_key = None
        self.selected_annot_ids.clear()
        self.annot_marquee = None

    def get_compare_pair(self):
        if not self.compare_mode:
            return None
        sel = self.get_selected_items()
        if len(sel) == 2:
            return (sel[0], sel[1])
        return None

    def _item_timeline_meta(self, item):
        if item["is_video"]:
            fc, fps, _, _ = self.decoder.get_meta(item["path"])
            return max(1, fc), max(1.0, fps)
        if item.get("is_sequence"):
            return max(1, len(item.get("frames", ()))), 24.0
        return 1, 24.0

    def toggle_compare(self):
        if self.compare_mode:
            self.compare_mode = False
            self.compare_entry = None
            self.compare_key = None
            item = next((it for it in self.filtered_items if it["path"] == self.selected_path), None)
            if item:
                fc, fps = self._item_timeline_meta(item)
                self.preview_total_frames = fc
                self.preview_fps = fps
                self.preview_frame = min(self.preview_frame, max(0, fc - 1))
                self.preview_norm_t = (self.preview_frame / (fc - 1)) if fc > 1 else 0.0
                self.load_preview_texture(item)
                if _item_is_playable(item):
                    _ensure_prefetch_timer()
            return True

        sel = self.get_selected_items()
        if len(sel) != 2:
            return False
        self.sequence_mode = False
        self.sequence_segments = []
        self.compare_mode = True
        self.compare_split = 0.5
        self.preview_playing = False
        self.preview_frame = 0
        self.preview_norm_t = 0.0
        fc_a, fps_a = self._item_timeline_meta(sel[0])
        fc_b, fps_b = self._item_timeline_meta(sel[1])
        self.preview_total_frames = max(fc_a, fc_b)
        self.preview_fps = fps_a if fc_a >= fc_b else fps_b
        self.load_preview_texture(sel[0])
        _ensure_prefetch_timer()
        return True

    def _rebuild_sequence_segments(self):
        sel = self.get_selected_items_in_order()
        playable_sel = [it for it in sel if _item_is_playable(it)]
        if len(playable_sel) < 2:
            self.sequence_mode = False
            self.sequence_segments = []
            return False
        segs = []
        cursor = 0
        for it in sel:
            if _item_is_playable(it):
                fc, fps = self._item_timeline_meta(it)
            else:
                fc, fps = 72, 24.0
            segs.append({
                "item": it,
                "start": cursor,
                "end": cursor + fc - 1,
                "frames": fc,
                "fps": fps,
            })
            cursor += fc
        self.sequence_segments = segs
        self.preview_total_frames = max(1, cursor)
        self.preview_fps = segs[0]["fps"]
        self.preview_frame = max(0, min(self.preview_total_frames - 1, self.preview_frame))
        self.preview_norm_t = (
            (self.preview_frame / (self.preview_total_frames - 1))
            if self.preview_total_frames > 1 else 0.0
        )
        return True

    def get_sequence_segments(self):
        if not self.sequence_mode or len(self.sequence_segments) < 2:
            return None
        return self.sequence_segments

    def resolve_sequence_frame(self, global_frame):
        segs = self.get_sequence_segments()
        if not segs:
            return 0, None, int(global_frame)
        gf = max(0, min(self.preview_total_frames - 1, int(global_frame)))
        for idx, seg in enumerate(segs):
            if seg["start"] <= gf <= seg["end"]:
                return idx, seg, gf - seg["start"]
        last = segs[-1]
        return len(segs) - 1, last, max(0, last["frames"] - 1)

    def get_active_preview_target(self):
        segs = self.get_sequence_segments()
        if segs is not None:
            _idx, seg, local_f = self.resolve_sequence_frame(self.preview_frame)
            if seg is not None:
                return seg["item"], local_f, seg["fps"]
        item = next((it for it in self.filtered_items if it["path"] == self.selected_path), None)
        return item, self.preview_frame, self.preview_fps

    def toggle_sequence(self):
        if self.sequence_mode:
            self.sequence_mode = False
            self.sequence_segments = []
            item = next((it for it in self.filtered_items if it["path"] == self.selected_path), None)
            if item:
                fc, fps = self._item_timeline_meta(item)
                self.preview_total_frames = fc
                self.preview_fps = fps
                self.preview_frame = min(self.preview_frame, max(0, fc - 1))
                self.preview_norm_t = (self.preview_frame / (fc - 1)) if fc > 1 else 0.0
                self.load_preview_texture(item)
                if _item_is_playable(item):
                    _ensure_prefetch_timer()
            return True

        self.compare_mode = False
        self.compare_entry = None
        self.compare_key = None
        self.sequence_mode = True
        self.preview_playing = False
        self.preview_frame = 0
        self.preview_norm_t = 0.0
        if not self._rebuild_sequence_segments():
            return False
        self.load_preview_texture(self.sequence_segments[0]["item"])
        _ensure_prefetch_timer()
        return True

    def get_selected_items(self):
        if self.selected_paths:
            return [it for it in self.filtered_items if it["path"] in self.selected_paths]
        if self.selected_path:
            return [it for it in self.filtered_items if it["path"] == self.selected_path]
        return []

    def get_selected_items_in_order(self):
        if self.selected_paths:
            by_path = {it["path"]: it for it in self.filtered_items}
            ordered = []
            seen = set()
            for p in self.selection_order:
                if p in self.selected_paths and p in by_path and p not in seen:
                    ordered.append(by_path[p])
                    seen.add(p)
            for it in self.filtered_items:
                p = it["path"]
                if p in self.selected_paths and p not in seen:
                    ordered.append(it)
                    seen.add(p)
            return ordered
        if self.selected_path:
            return [it for it in self.filtered_items if it["path"] == self.selected_path]
        return []

    def select_item(self, item, extend_range=False, toggle=False):
        if not item:
            self.clear_preview()
            return
        path = item["path"]

        if extend_range:
            anchor = self.anchor_path or self.selected_path
            idx_a = next((i for i, it in enumerate(self.filtered_items) if it["path"] == anchor), -1)
            idx_b = next((i for i, it in enumerate(self.filtered_items) if it["path"] == path), -1)
            if idx_a >= 0 and idx_b >= 0:
                if idx_a <= idx_b:
                    range_list = self.filtered_items[idx_a:idx_b + 1]
                else:
                    range_list = list(reversed(self.filtered_items[idx_b:idx_a + 1]))
                range_paths = {it["path"] for it in range_list}
                if toggle:
                    self.selected_paths |= range_paths
                    for it in range_list:
                        if it["path"] not in self.selection_order:
                            self.selection_order.append(it["path"])
                else:
                    self.selected_paths = range_paths
                    self.selection_order = [it["path"] for it in range_list]
            else:
                self.selected_paths = {path}
                self.selection_order = [path]
                self.anchor_path = path
        elif toggle:
            if path in self.selected_paths:
                self.selected_paths.discard(path)
                self.selection_order = [p for p in self.selection_order if p != path]
                if self.selected_path == path:
                    nxt = None
                    for p in reversed(self.selection_order):
                        nxt = next((it for it in self.filtered_items if it["path"] == p and it["path"] in self.selected_paths), None)
                        if nxt:
                            break
                    if nxt is None:
                        nxt = next((it for it in self.filtered_items if it["path"] in self.selected_paths), None)
                    if nxt:
                        item = nxt
                        path = nxt["path"]
                    else:
                        self.clear_preview()
                        return
                else:
                    return
            else:
                self.selected_paths.add(path)
                if path not in self.selection_order:
                    self.selection_order.append(path)
                self.anchor_path = path
        else:
            self.selected_paths = {path}
            self.selection_order = [path]
            self.anchor_path = path

        if len(self.selected_paths) != 2 and self.compare_mode:
            self.compare_mode = False
            self.compare_entry = None
            self.compare_key = None

        if self.sequence_mode:
            if not self._rebuild_sequence_segments():
                self.sequence_mode = False
                self.sequence_segments = []
            else:
                self.load_preview_texture(self.sequence_segments[0]["item"])
                _ensure_prefetch_timer()
                return

        if path != self.selected_path:
            self.preview_playing = False
            self.selected_path = path
            self.preview_norm_t = 0.1
            self.preview_frame = 0
            if item["is_video"]:
                fc, fps, _, _ = self.decoder.get_meta(path)
                self.preview_total_frames = max(1, fc)
                self.preview_fps = fps
                self.preview_frame = int(round(self.preview_norm_t * max(0, fc - 1)))
            elif item.get("is_sequence"):
                fc = max(1, len(item.get("frames", ())))
                self.preview_total_frames = fc
                self.preview_fps = 24.0
                self.preview_frame = int(round(self.preview_norm_t * max(0, fc - 1)))
            else:
                self.preview_total_frames = 1
                self.preview_fps = 24.0
        self.load_preview_texture(item)
        if _item_is_playable(item):
            _ensure_prefetch_timer()

    def step_preview_frames(self, delta_frames):
        pair = self.get_compare_pair()
        item = next((it for it in self.filtered_items if it["path"] == self.selected_path), None)
        playable = any(_item_is_playable(it) for it in pair) if pair else _item_is_playable(item)
        if not playable:
            return False
        self.preview_playing = False
        self.selected_annot_ids.clear()
        self.annot_marquee = None
        fc = max(1, self.preview_total_frames)
        new_frame = max(0, min(fc - 1, self.preview_frame + int(delta_frames)))
        self.preview_frame = new_frame
        self.preview_norm_t = (new_frame / (fc - 1)) if fc > 1 else 0.0
        self.load_preview_texture(item or (pair[0] if pair else None))
        _ensure_prefetch_timer()
        return True

    def get_area_panes(self, area):
        if area is None:
            return True, self.show_preview
        ptr = area.as_pointer()
        st = self.area_panes.get(ptr)
        if st is None:
            return True, self.show_preview
        return bool(st[0]), bool(st[1])

    def toggle_area_pane(self, area, pane):
        if area is None:
            if pane == "PREVIEW":
                self.show_preview = not self.show_preview
            return
        ptr = area.as_pointer()
        cur = self.area_panes.get(ptr)
        sg, sp = (bool(cur[0]), bool(cur[1])) if cur is not None else (True, self.show_preview)
        if pane == "GRID":
            sg = not sg
            if not sg and not sp:
                sp = True
        elif pane == "PREVIEW":
            sp = not sp
            if not sp and not sg:
                sg = True
        self.area_panes[ptr] = [sg, sp]

    def _item_clamped_frame(self, item, frame_idx):
        if item["is_video"]:
            fc, _, _, _ = self.decoder.get_meta(item["path"])
            return min(max(0, int(frame_idx)), max(0, fc - 1))
        if item.get("is_sequence"):
            frames = item.get("frames") or (item["path"],)
            return min(max(0, int(frame_idx)), max(0, len(frames) - 1))
        return 0

    def _cache_frame_compressed(self, item, frame_idx, max_dim=PREVIEW_MAX_DIM):
        """Cache a playable frame as compressed JPEG in RAM + local SSD without touching VRAM."""
        if not _item_is_playable(item):
            return False
        path = item["path"]
        f = self._item_clamped_frame(item, frame_idx)
        key = (path, f, max_dim)
        if key in self.ram_jpeg_cache or key in self.preview_cache._items:
            return True

        # Tier 2: Local SSD disk cache -> read raw JPEG bytes directly into RAM
        disk_hit = _find_play_disk_cache(item, f, max_dim)
        if disk_hit is not None and disk_hit.lower().endswith(".jpg") and _cv2 is not None:
            try:
                with open(disk_hit, "rb") as fp:
                    self.ram_jpeg_cache.put(key, fp.read(), 0, 0)
                return True
            except Exception:
                pass

        # Tier 3: Decode from source -> compress to JPEG in RAM + save to local SSD
        save_p = _play_disk_cache_path(item, f, max_dim, ".jpg")
        if _cv2 is not None and _np is not None:
            bgr = None
            src_w, src_h = 0, 0
            if item["is_video"]:
                fc, _, _, _ = self.decoder.get_meta(path)
                t = (f / (fc - 1)) if fc > 1 else 0.0
                res = self.decoder.decode_frame_bgr(path, t, max_dim=max_dim, frame_idx=f)
                if res is not None:
                    bgr, src_w, src_h = res
            else:
                frames = item.get("frames") or (path,)
                f_path = frames[f]
                f_ext = os.path.splitext(f_path)[1].lower()
                if f_ext in HDR_EXTS:
                    res = _read_hdr_tonemapped_rgba(f_path, max_dim=max_dim)
                    if res is not None:
                        mapped, src_w, src_h = res
                        bgr = (_np.clip(mapped[::-1, :, 2::-1], 0.0, 1.0) * 255.0).astype(_np.uint8)
                else:
                    try:
                        data = _np.fromfile(f_path, dtype=_np.uint8)
                        frm = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
                        if frm is not None:
                            src_h, src_w = frm.shape[:2]
                            tw, th = _fit_dims(src_w, src_h, max_dim)
                            if (tw, th) != (src_w, src_h):
                                frm = _cv2.resize(frm, (tw, th), interpolation=_cv2.INTER_AREA)
                            bgr = frm
                    except Exception:
                        pass
            if bgr is not None:
                jpg = _encode_bgr_jpeg(bgr)
                if jpg is not None:
                    self.ram_jpeg_cache.put(key, jpg, src_w, src_h)
                    _atomic_write_bytes(save_p, jpg)
                    return True

        return False

    def _resolve_entry_at_frame(self, item, frame_idx, cur_key, cur_entry, max_dim=PREVIEW_MAX_DIM):
        path = item["path"]
        f = self._item_clamped_frame(item, frame_idx)
        key = (path, f, max_dim)
        if cur_key == key and cur_entry is not None:
            return cur_key, cur_entry

        # Tier 0: Hot GPU/VRAM LRU
        hit = self.preview_cache.get(key)
        if hit is not None:
            return key, hit

        # Tier 1: Compressed JPEG RAM LRU -> fast decode to GPU texture
        ram_hit = self.ram_jpeg_cache.get(key)
        if ram_hit is not None:
            entry = _decode_jpeg_bytes_to_tex(ram_hit[0], ram_hit[1], ram_hit[2])
            if entry is not None:
                self.preview_cache.put(key, entry)
                return key, entry

        # Tier 2: Local SSD disk cache (for playable video/sequence frames)
        is_play = _item_is_playable(item)
        if is_play:
            disk_hit = _find_play_disk_cache(item, f, max_dim)
            if disk_hit is not None:
                if disk_hit.lower().endswith(".jpg") and _cv2 is not None:
                    try:
                        with open(disk_hit, "rb") as fp:
                            jpg = fp.read()
                        self.ram_jpeg_cache.put(key, jpg, 0, 0)
                        entry = _decode_jpeg_bytes_to_tex(jpg)
                        if entry is not None:
                            self.preview_cache.put(key, entry)
                            return key, entry
                    except Exception:
                        pass
                entry = _load_image_tex(disk_hit, max_dim=max_dim)
                if entry is not None:
                    self.preview_cache.put(key, entry)
                    return key, entry

        # Tier 3: Decode from source (store compressed JPEG in RAM + local SSD for playable items)
        save_p = _play_disk_cache_path(item, f, max_dim, ".jpg") if is_play else None
        if is_play and _cv2 is not None and _np is not None:
            if self._cache_frame_compressed(item, f, max_dim=max_dim):
                ram_hit = self.ram_jpeg_cache.get(key)
                if ram_hit is not None:
                    entry = _decode_jpeg_bytes_to_tex(ram_hit[0], ram_hit[1], ram_hit[2])
                    if entry is not None:
                        self.preview_cache.put(key, entry)
                        return key, entry

        if item["is_video"]:
            fc, _, _, _ = self.decoder.get_meta(path)
            t = (f / (fc - 1)) if fc > 1 else 0.0
            entry = self.decoder.decode_frame(
                path, t, max_dim=max_dim, save_cache_path=save_p, frame_idx=f
            )
        elif item.get("is_sequence"):
            frames = item.get("frames") or (path,)
            entry = _load_image_tex(frames[f], max_dim=max_dim, save_cache_path=save_p)
        else:
            entry = _load_image_tex(path, max_dim=max_dim)

        if entry is not None:
            self.preview_cache.put(key, entry)
        return key, entry

    def load_preview_texture(self, item):
        pair = self.get_compare_pair()
        if pair is not None:
            self.preview_key, self.preview_entry = self._resolve_entry_at_frame(
                pair[0], self.preview_frame, self.preview_key, self.preview_entry,
                max_dim=COMPARE_PREVIEW_DIM,
            )
            self.compare_key, self.compare_entry = self._resolve_entry_at_frame(
                pair[1], self.preview_frame, self.compare_key, self.compare_entry,
                max_dim=COMPARE_PREVIEW_DIM,
            )
            return

        segs = self.get_sequence_segments()
        if segs is not None:
            _idx, seg, local_f = self.resolve_sequence_frame(self.preview_frame)
            if seg is not None:
                self.preview_key, self.preview_entry = self._resolve_entry_at_frame(
                    seg["item"], local_f, self.preview_key, self.preview_entry,
                    max_dim=PREVIEW_MAX_DIM,
                )
                return

        if not item:
            return
        self.preview_key, self.preview_entry = self._resolve_entry_at_frame(
            item, self.preview_frame, self.preview_key, self.preview_entry,
            max_dim=PREVIEW_MAX_DIM,
        )


STATE = BrowserState()


# ---------------------------------------------------------------------------
# Helpers & Progressive / Playback Timers
# ---------------------------------------------------------------------------

def _item_is_playable(item):
    return bool(item and (item.get("is_video") or item.get("is_sequence")))


def _sequence_frame_path(item, norm_t):
    frames = item.get("frames") or (item["path"],)
    idx = min(len(frames) - 1, max(0, int(round(_clamp01(norm_t) * max(0, len(frames) - 1)))))
    return frames[idx]


def is_ours(ctx):
    if ctx is None:
        return False
    sp = getattr(ctx, "space_data", None)
    return sp is not None and sp.type == "NODE_EDITOR" and getattr(sp, "tree_type", "") == TREE_ID


def _tag_redraw_all():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == "NODE_EDITOR":
                    for sp in area.spaces:
                        if sp.type == "NODE_EDITOR" and sp.tree_type == TREE_ID:
                            area.tag_redraw()
                            break
    except Exception:
        pass


_HIDE_REGIONS_PENDING = False


def _hide_regions_tick():
    global _HIDE_REGIONS_PENDING
    _HIDE_REGIONS_PENDING = False
    try:
        wm = bpy.context.window_manager
        for win in wm.windows:
            for area in win.screen.areas:
                if area.type == "NODE_EDITOR":
                    sp = area.spaces.active
                    if getattr(sp, "tree_type", None) == TREE_ID:
                        changed = False
                        if getattr(sp, "show_region_ui", False):
                            sp.show_region_ui = False
                            changed = True
                        if getattr(sp, "show_region_toolbar", False):
                            sp.show_region_toolbar = False
                            changed = True
                        if getattr(sp, "show_region_header", False):
                            sp.show_region_header = False
                            changed = True
                        if changed:
                            area.tag_redraw()
    except Exception:
        pass
    return None


def _schedule_hide_regions():
    global _HIDE_REGIONS_PENDING
    if _HIDE_REGIONS_PENDING:
        return
    _HIDE_REGIONS_PENDING = True
    try:
        bpy.app.timers.register(_hide_regions_tick, first_interval=0.0)
    except Exception:
        _HIDE_REGIONS_PENDING = False


def _ensure_loader_timer():
    if STATE._loader_timer_active:
        return
    STATE._loader_timer_active = True
    bpy.app.timers.register(_loader_tick, first_interval=0.02)


def _loader_tick():
    if not STATE.pending_thumbs:
        STATE._loader_timer_active = False
        return None
    count = 0
    while STATE.pending_thumbs and count < PROGRESSIVE_BATCH:
        path, is_vid = STATE.pending_thumbs.popitem(last=False)
        if STATE.thumb_cache.get(path) is not None or path in STATE.failed_paths:
            continue
        item = STATE.item_by_path.get(path)
        cached = _find_disk_cache(STATE.folder, item, "poster") if (item and STATE.folder) else None
        if cached:
            entry = _load_image_tex(cached, max_dim=THUMB_DECODE_DIM)
        else:
            save_path = _thumb_cache_path(STATE.folder, item, "poster", ".jpg") if (item and STATE.folder) else None
            if is_vid:
                entry = STATE.decoder.decode_frame(path, 0.1, max_dim=THUMB_DECODE_DIM, save_cache_path=save_path)
            elif item and item.get("is_sequence"):
                entry = _load_image_tex(_sequence_frame_path(item, 0.1), max_dim=THUMB_DECODE_DIM, save_cache_path=save_path)
            else:
                entry = _load_image_tex(path, max_dim=THUMB_DECODE_DIM, save_cache_path=save_path)
        if entry is not None:
            STATE.thumb_cache.put(path, entry)
        else:
            STATE.failed_paths.add(path)
        count += 1
    _tag_redraw_all()
    if STATE.pending_thumbs:
        return 0.02
    STATE._loader_timer_active = False
    return None


def _ensure_playback_timer():
    if STATE._play_timer_active:
        return
    STATE._play_timer_active = True
    STATE.preview_last_tick = time.monotonic()
    bpy.app.timers.register(_playback_tick, first_interval=0.033)


def _playback_tick():
    if not STATE.preview_playing or not STATE.selected_path:
        STATE._play_timer_active = False
        return None
    pair = STATE.get_compare_pair()
    segs = STATE.get_sequence_segments()
    item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
    if segs is not None:
        playable = True
    elif pair is not None:
        playable = any(_item_is_playable(it) for it in pair)
    else:
        playable = _item_is_playable(item)
    if not playable:
        STATE.preview_playing = False
        STATE._play_timer_active = False
        return None

    now = time.monotonic()
    dt = max(0.0, min(0.2, now - STATE.preview_last_tick))
    STATE.preview_last_tick = now

    fc = max(1, STATE.preview_total_frames)
    fps = max(1.0, STATE.preview_fps)
    dur = max(0.1, fc / fps)
    STATE.preview_norm_t = (STATE.preview_norm_t + dt / dur) % 1.0
    STATE.preview_frame = int(round(STATE.preview_norm_t * max(0, fc - 1)))
    STATE.load_preview_texture(item)
    _tag_redraw_all()
    return 1.0 / min(30.0, fps)


def _iter_prefetch_frames(center, total_frames, radius=PREFETCH_RADIUS, chunk=PREFETCH_CHUNK):
    """Yield frame indices radiating outward in both directions in ascending sequential chunks."""
    if total_frames <= 1:
        return
    center = max(0, min(total_frames - 1, int(center)))
    for start in range(1, radius + 1, chunk):
        # Forward chunk
        f0 = center + start
        if f0 < total_frames:
            f1 = min(total_frames - 1, f0 + chunk - 1)
            for f in range(f0, f1 + 1):
                yield f
        # Backward chunk (ascending order so OpenCV reads sequentially)
        b1 = center - start
        if b1 >= 0:
            b0 = max(0, b1 - chunk + 1)
            for f in range(b0, b1 + 1):
                yield f


def _ensure_prefetch_timer():
    if STATE._prefetch_timer_active:
        return
    STATE._prefetch_timer_active = True
    bpy.app.timers.register(_prefetch_tick, first_interval=0.08)


def _prefetch_tick():
    if (
        STATE.preview_playing
        or STATE.pending_thumbs
        or STATE.dragging_splitter
        or STATE.dragging_compare
    ):
        return 0.15

    segs = STATE.get_sequence_segments()
    if segs is not None:
        if STATE.preview_total_frames <= 1:
            STATE._prefetch_timer_active = False
            return None
        for f_idx in _iter_prefetch_frames(STATE.preview_frame, STATE.preview_total_frames):
            _si, seg, local_f = STATE.resolve_sequence_frame(f_idx)
            tgt = seg["item"] if seg is not None else None
            if tgt and _item_is_playable(tgt):
                key = (tgt["path"], local_f, PREVIEW_MAX_DIM)
                if key not in STATE.ram_jpeg_cache and key not in STATE.preview_cache._items:
                    STATE._cache_frame_compressed(tgt, local_f, max_dim=PREVIEW_MAX_DIM)
                    _tag_redraw_all()
                    return 0.03
        STATE._prefetch_timer_active = False
        return None

    pair = STATE.get_compare_pair()
    if pair is not None:
        targets = [it for it in pair if _item_is_playable(it)]
        max_dim = COMPARE_PREVIEW_DIM
    else:
        item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
        targets = [item] if (item and _item_is_playable(item)) else []
        max_dim = PREVIEW_MAX_DIM

    if not targets or STATE.preview_total_frames <= 1:
        STATE._prefetch_timer_active = False
        return None

    for f_idx in _iter_prefetch_frames(STATE.preview_frame, STATE.preview_total_frames):
        for tgt in targets:
            f_clamped = STATE._item_clamped_frame(tgt, f_idx)
            key = (tgt["path"], f_clamped, max_dim)
            if key not in STATE.ram_jpeg_cache and key not in STATE.preview_cache._items:
                STATE._cache_frame_compressed(tgt, f_clamped, max_dim=max_dim)
                _tag_redraw_all()
                return 0.03

    STATE._prefetch_timer_active = False
    return None


def _format_bytes(num):
    if num < 1024:
        return f"{num} B"
    for unit in ("KB", "MB", "GB"):
        num /= 1024.0
        if num < 1024.0:
            return f"{num:.1f} {unit}"
    return f"{num:.1f} TB"


# ---------------------------------------------------------------------------
# Property Callbacks & Header
# ---------------------------------------------------------------------------

def _on_folder_change(self, context):
    STATE.scan_folder(self.dumb_mb_folder)
    try:
        sc = getattr(context, "scene", None) or getattr(bpy.context, "scene", None)
        if sc is not None and getattr(sc, "dumb_mb_folder", None) != self.dumb_mb_folder:
            sc.dumb_mb_folder = self.dumb_mb_folder
    except Exception:
        pass
    _tag_redraw_all()


def _on_filter_change(self, context):
    STATE.rebuild_filtered(wm=self)
    STATE.scroll_y = 0.0
    _tag_redraw_all()


def _on_redraw(self, context):
    _tag_redraw_all()


def _draw_header(self, context):
    if not is_ours(context):
        return
    wm = context.window_manager
    layout = self.layout
    layout.separator_spacer()

    row = layout.row(align=True)
    row.prop(wm, "dumb_mb_folder", text="")
    cur_dir = STATE.folder or bpy.path.abspath(wm.dumb_mb_folder or "").strip()
    is_st = STATE.is_folder_starred(cur_dir)
    row.operator("dumb_mb.toggle_star_folder", text="", icon="SOLO_ON" if is_st else "SOLO_OFF")
    row.operator("dumb_mb.refresh", text="", icon="FILE_REFRESH")

    layout.separator(factor=0.4)
    row = layout.row(align=True)
    row.menu("DUMB_MB_MT_starred_folders", text="Starred", icon="SOLO_ON")
    row.menu("DUMB_MB_MT_recent_folders", text="Recent", icon="RECOVER_LAST")

    layout.separator(factor=0.6)
    row = layout.row(align=True)
    row.prop(wm, "dumb_mb_media_type", expand=True)

    layout.separator(factor=0.6)
    row = layout.row(align=True)
    row.prop(wm, "dumb_mb_collapse_seq", text="Seq", toggle=True)

    layout.separator(factor=0.6)
    row = layout.row(align=True)
    row.ui_units_x = 9.0
    row.prop(wm, "dumb_mb_search", text="", icon="VIEWZOOM")

    layout.separator(factor=0.6)
    row = layout.row(align=True)
    row.ui_units_x = 6.0
    row.prop(wm, "dumb_mb_thumb_size", text="Size", slider=True)


# ---------------------------------------------------------------------------
# Main Draw Callback
# ---------------------------------------------------------------------------

_DRAW_HANDLE = None


def _draw_stars(ui, cx_start, cy, star_r, step, rating, hover_star, path):
    for s in range(1, 6):
        sx = cx_start + (s - 1) * step
        if hover_star > 0:
            filled = s <= hover_star
            col = (1.0, 0.88, 0.35, 1.0) if filled else THEME["STAR_OFF"]
        else:
            filled = s <= rating
            col = THEME["STAR_ON"] if filled else THEME["STAR_OFF"]
        ui.star(sx, cy, star_r, col)
        half = step * 0.5
        ui.hit(sx - half, cy - star_r * 1.4, sx + half, cy + star_r * 1.4,
               "mb_star", path=path, stars=s)


def _draw_grid(ui, wm, gx0, gy0, gx1, gy1):
    u = ui.u
    STATE.grid_view_rects[ui.region.as_pointer()] = (gx0, gy0, gx1, gy1)

    # Explorer Header Bar (Star filter group, Media type group, Sort, Seq, Thumb Size)
    eh_h = 28.0 * u
    eh_y1 = gy1
    eh_y0 = max(gy0 + 1.0, eh_y1 - eh_h)
    ui.rect(gx0, eh_y0, gx1, eh_y1, THEME["BG_DARK"])
    ui.line(((gx0, eh_y0), (gx1, eh_y0)), THEME["LINE"])
    ui.hit(gx0, eh_y0, gx1, eh_y1, "block")

    ex = gx0 + 6.0 * u
    erx = gx1 - 6.0 * u
    bh_e = 18.0 * u
    by0_e = eh_y0 + (eh_h - bh_e) * 0.5
    by1_e = by0_e + bh_e

    # Right-aligned Thumbnail Size slider
    if erx - ex > 420.0 * u:
        sl_w = 64.0 * u
        lbl_sz_w = 26.0 * u
        sl_x1 = erx - 2.0 * u
        sl_x0 = sl_x1 - sl_w
        ui.text(sl_x0 - lbl_sz_w - 2.0 * u, by0_e, by1_e, "Size", THEME["TEXT_DIM"], size=9 * u, x1=sl_x0 - 2.0 * u, align="RIGHT")
        cur_sz = float(getattr(wm, "dumb_mb_thumb_size", 190))
        sz_t = _clamp01((cur_sz - 70.0) / 310.0)
        ui.rrect(sl_x0, by0_e + 5.0 * u, sl_x1, by1_e - 5.0 * u, THEME["FIELD"], r=3.0 * u, outline=THEME["LINE"])
        fill_sx = sl_x0 + sz_t * sl_w
        ui.rrect(sl_x0, by0_e + 5.0 * u, fill_sx, by1_e - 5.0 * u, THEME["ACCENT"], r=3.0 * u)
        ui.rrect(fill_sx - 3.0 * u, by0_e + 2.0 * u, fill_sx + 3.0 * u, by1_e - 2.0 * u, THEME["TEXT_HI"], r=2.0 * u)
        ui.hit(sl_x0 - 2.0 * u, by0_e, sl_x1 + 2.0 * u, by1_e, "mb_thumb_size_slider", bar_x0=sl_x0, bar_x1=sl_x1)
        erx = sl_x0 - lbl_sz_w - 8.0 * u

    # Star filter group panel
    min_r = getattr(wm, "dumb_mb_min_rating", 1)
    star_pills = [(0, "All", 24.0 * u), (1, "1★+", 30.0 * u), (2, "2★+", 30.0 * u), (3, "3★+", 30.0 * u), (4, "4★+", 30.0 * u), (5, "5★", 26.0 * u)]
    sg_w = sum(p[2] for p in star_pills) + 2.0 * u * (len(star_pills) - 1) + 6.0 * u
    if ex + sg_w <= erx:
        ui.rrect(ex, by0_e - 1.5 * u, ex + sg_w, by1_e + 1.5 * u, THEME["BG"], r=4.0 * u, outline=THEME["LINE"])
        sx = ex + 3.0 * u
        for val, lbl, pw in star_pills:
            ui.button(
                sx, by0_e, sx + pw, by1_e,
                lbl, kind="mb_filter_star",
                active=(min_r == val),
                hover=(STATE.hover_kind == f"mb_filter_star:{val}"),
                stars=val, size=9,
            )
            sx += pw + 2.0 * u
        ex += sg_w + 8.0 * u

    # Media type group panel (All | Images | Videos)
    cur_mtype = getattr(wm, "dumb_mb_media_type", "ALL")
    type_pills = [("ALL", "All", 24.0 * u), ("IMAGE", "Images", 42.0 * u), ("VIDEO", "Videos", 42.0 * u)]
    tg_w = sum(p[2] for p in type_pills) + 2.0 * u * (len(type_pills) - 1) + 6.0 * u
    if ex + tg_w <= erx:
        ui.rrect(ex, by0_e - 1.5 * u, ex + tg_w, by1_e + 1.5 * u, THEME["BG"], r=4.0 * u, outline=THEME["LINE"])
        tx_e = ex + 3.0 * u
        for mval, mlbl, mpw in type_pills:
            ui.button(
                tx_e, by0_e, tx_e + mpw, by1_e,
                mlbl, kind="mb_media_type",
                active=(cur_mtype == mval),
                hover=(STATE.hover_kind == f"mb_media_type:{mval}"),
                media_type=mval, size=9,
            )
            tx_e += mpw + 2.0 * u
        ex += tg_w + 8.0 * u

    # Sort & Seq
    sort_w = 70.0 * u
    if ex + sort_w <= erx:
        ui.button(
            ex, by0_e, ex + sort_w, by1_e,
            f"Sort: {STATE.sort_mode.title()}", kind="mb_sort_cycle",
            hover=(STATE.hover_kind == "mb_sort_cycle"), size=9,
        )
        ex += sort_w + 5.0 * u

    seq_w = 32.0 * u
    if ex + seq_w <= erx:
        seq_on = bool(getattr(wm, "dumb_mb_collapse_seq", True))
        ui.button(
            ex, by0_e, ex + seq_w, by1_e,
            "Seq", kind="mb_toggle_seq",
            active=seq_on,
            hover=(STATE.hover_kind == "mb_toggle_seq"), size=9,
        )
        ex += seq_w + 4.0 * u

    gy1 = eh_y0 - 2.0 * u
    items = STATE.filtered_items
    if not items:
        msg = "Select a folder in the header to browse images and videos"
        if STATE.folder and os.path.isdir(STATE.folder):
            msg = "No media matches the current filter"
        elif STATE.folder:
            msg = f"Folder not found: {STATE.folder}"
        ui.text((gx0 + gx1) * 0.5, gy0, gy1, msg, THEME["TEXT_DIM"], size=13 * u, align="CENTER")
        STATE.max_scroll = 0.0
        return

    pad = 10.0 * u
    gap = 10.0 * u
    sb_margin = 12.0 * u
    avail_w = max(80.0, gx1 - gx0 - pad * 2.0 - sb_margin)
    target_w = float(getattr(wm, "dumb_mb_thumb_size", 190)) * u
    cols = max(1, int((avail_w + gap) // (target_w + gap)))
    card_w = (avail_w - gap * (cols - 1)) / cols
    thumb_h = card_w * 0.68
    footer_h = 44.0 * u
    card_h = thumb_h + footer_h

    rows = (len(items) + cols - 1) // cols
    total_h = pad * 2.0 + rows * card_h + max(0, rows - 1) * gap
    vis_h = max(1.0, gy1 - gy0)
    STATE.max_scroll = max(0.0, total_h - vis_h)
    STATE.scroll_y = max(0.0, min(STATE.scroll_y, STATE.max_scroll))

    need_queue = False
    for idx, item in enumerate(items):
        r = idx // cols
        c = idx % cols
        cx0 = gx0 + pad + c * (card_w + gap)
        cx1 = cx0 + card_w
        cy1 = gy1 - pad + STATE.scroll_y - r * (card_h + gap)
        cy0 = cy1 - card_h

        if cy1 < gy0 or cy0 > gy1:
            continue

        path = item["path"]
        name = item["name"]
        is_sel = path in STATE.selected_paths or path == STATE.selected_path
        is_active = path == STATE.selected_path
        is_hov = path == STATE.hover_path
        rating = STATE.get_rating(name)

        if is_sel and is_hov:
            card_bg = _shift_col(THEME["SEL"], 0.05)
        elif is_sel:
            card_bg = THEME["SEL"]
        elif is_hov:
            card_bg = THEME["HOVER"]
        else:
            card_bg = THEME["BG_ROW"]

        if is_sel:
            card_out = THEME["SEL_YELLOW_HI"] if is_hov else THEME["SEL_YELLOW"]
        elif is_hov:
            card_out = [0.85, 0.85, 0.90, 0.90]
        else:
            card_out = THEME["LINE"]

        ui.rrect(cx0, cy0, cx1, cy1, card_bg, r=5.0 * u, outline=card_out)
        if is_sel or is_hov:
            inner_out = (
                [1.0, 0.96, 0.70, 0.95] if (is_sel and is_hov)
                else (THEME["SEL_YELLOW"] if is_sel else [0.85, 0.85, 0.90, 0.65])
            )
            ui.box(cx0 + 1.0, cy0 + 1.0, cx1 - 1.0, cy1 - 1.0, inner_out)

        # Register card hit first; stars will register on top
        ui.hit(cx0, cy0, cx1, cy1, "mb_card", path=path, idx=idx)

        # Thumbnail box
        tx0 = cx0 + 4.0 * u
        tx1 = cx1 - 4.0 * u
        ty1 = cy1 - 4.0 * u
        ty0 = cy1 - 4.0 * u - thumb_h
        ui.rrect(tx0, ty0, tx1, ty1, THEME["BG_DARK"], r=3.0 * u)

        tex_entry = None
        playable = _item_is_playable(item)
        if playable and is_hov and STATE.hover_scrub_slot >= 0:
            tex_entry = STATE.scrub_cache.get((path, STATE.hover_scrub_slot))
        if tex_entry is None:
            tex_entry = STATE.thumb_cache.get(path)
            if tex_entry is None and path not in STATE.failed_paths:
                STATE.pending_thumbs[path] = item["is_video"]
                need_queue = True

        if tex_entry is not None:
            tex, tw, th, _ = tex_entry
            bw = tx1 - tx0
            bh = ty1 - ty0
            if tw > 0 and th > 0:
                scale = min(bw / tw, bh / th)
                dw, dh = tw * scale, th * scale
            else:
                dw, dh = bw, bh
            ix0 = tx0 + (bw - dw) * 0.5
            iy0 = ty0 + (bh - dh) * 0.5
            ui.image(tex, ix0, iy0, ix0 + dw, iy0 + dh)
        else:
            lbl = "Loading..." if path not in STATE.failed_paths else "No Preview"
            ui.text((tx0 + tx1) * 0.5, ty0, ty1, lbl, THEME["TEXT_DIM"], size=10 * u, align="CENTER")

        # Video / Sequence badge & hover scrub bar
        if playable:
            bx1 = tx1 - 4.0 * u
            bx0 = bx1 - 28.0 * u
            by1 = ty1 - 4.0 * u
            by0 = by1 - 15.0 * u
            badge_col = THEME["VIDEO_BADGE"] if item["is_video"] else THEME["SEQ_BADGE"]
            badge_txt = "VID" if item["is_video"] else "SEQ"
            ui.rrect(bx0, by0, bx1, by1, badge_col, r=3.0 * u)
            ui.text((bx0 + bx1) * 0.5, by0, by1, badge_txt, THEME["TEXT_HI"], size=9 * u, align="CENTER")

            if is_hov:
                bar_y0 = ty0 + 2.0 * u
                bar_y1 = bar_y0 + 4.0 * u
                ui.rect(tx0 + 2.0 * u, bar_y0, tx1 - 2.0 * u, bar_y1, (0.0, 0.0, 0.0, 0.65))
                px = tx0 + 2.0 * u + STATE.hover_scrub_t * max(1.0, (tx1 - tx0 - 4.0 * u))
                ui.rect(tx0 + 2.0 * u, bar_y0, px, bar_y1, THEME["ACCENT"])
                ui.rect(px - 1.5 * u, bar_y0 - 2.0 * u, px + 1.5 * u, bar_y1 + 2.0 * u, THEME["TEXT_HI"])

        # Filename
        disp_name = item.get("display_name", name)
        if is_sel:
            title_col = THEME["SEL_YELLOW_HI"] if is_hov else THEME["SEL_YELLOW"]
        elif is_hov:
            title_col = THEME["TEXT_HI"]
        else:
            title_col = THEME["TEXT"]
        ui.text(cx0 + 6.0 * u, cy0 + 22.0 * u, cy0 + 39.0 * u, disp_name,
                title_col, size=11 * u, x1=cx1 - 6.0 * u, align="LEFT")

        # 5-star row
        star_r = 5.5 * u
        step = 15.0 * u
        hov_s = STATE.hover_star if STATE.hover_star_path == path else 0
        _draw_stars(ui, cx0 + 13.0 * u, cy0 + 12.0 * u, star_r, step, rating, hov_s, path)

        # Right-side rating badge (+ annotation dot if any)
        r_txt = f"{rating}★" if rating > 0 else "0★"
        r_col = THEME["STAR_ON"] if rating > 0 else THEME["DANGER"]
        if STATE.get_annotated_frames(name):
            ui.circle(cx1 - 27.0 * u, cy0 + 12.0 * u, 3.0 * u, THEME["SEL_YELLOW"], segs=8)
        ui.text(cx1 - 6.0 * u, cy0 + 4.0 * u, cy0 + 20.0 * u, r_txt, r_col, size=10 * u, align="RIGHT")

    if need_queue:
        _ensure_loader_timer()

    if STATE.max_scroll > 0.5:
        sb_x0 = gx1 - 10.0 * u
        sb_x1 = gx1 - 2.0 * u
        sb_y0 = gy0 + 4.0 * u
        sb_y1 = gy1 - 4.0 * u
        track_h = max(1.0, sb_y1 - sb_y0)
        thumb_h = min(track_h, max(24.0 * u, track_h * (vis_h / max(1.0, total_h))))
        travel = max(1.0, track_h - thumb_h)
        frac = _clamp01(STATE.scroll_y / max(1.0, STATE.max_scroll))
        th_y1 = sb_y1 - frac * travel
        th_y0 = th_y1 - thumb_h
        ui.rrect(sb_x0, sb_y0, sb_x1, sb_y1, (0.0, 0.0, 0.0, 0.25), r=4.0 * u)
        if STATE.dragging_scrollbar:
            th_col = THEME["SEL_YELLOW"]
        elif STATE.hover_kind == "mb_grid_scrollbar":
            th_col = (0.58, 0.58, 0.62, 0.92)
        else:
            th_col = (0.40, 0.40, 0.44, 0.80)
        ui.rrect(sb_x0, th_y0, sb_x1, th_y1, th_col, r=4.0 * u)
        ui.hit(
            sb_x0 - 3.0 * u, sb_y0, sb_x1 + 3.0 * u, sb_y1,
            "mb_grid_scrollbar",
            track_y0=sb_y0, track_y1=sb_y1, thumb_h=thumb_h,
            th_y0=th_y0, th_y1=th_y1,
        )


def _draw_preview_pane(ui, px0, py0, px1, py1):
    u = ui.u
    ui.rect(px0, py0, px1, py1, THEME["BG_DARK"])
    ui.hit(px0, py0, px1, py1, "mb_preview_bg")
    STATE.preview_view_rects[ui.region.as_pointer()] = (px0, py0, px1, py1)

    item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
    if not item:
        ui.text((px0 + px1) * 0.5, py0, py1,
                "Left-click a thumbnail to preview\nRight-click to No-Star (hide)",
                THEME["TEXT_DIM"], size=12 * u, align="CENTER")
        return

    pad = 12.0 * u
    ix0 = px0 + pad
    ix1 = px1 - pad
    pair = STATE.get_compare_pair()
    segs = STATE.get_sequence_segments()
    active_item, active_frame, _active_fps = STATE.get_active_preview_target()
    if active_item is None:
        active_item = item
    sel_items = STATE.get_selected_items_in_order()
    annot_enabled = (pair is None)
    if segs is not None:
        playable = True
    elif pair is not None:
        playable = any(_item_is_playable(it) for it in pair)
    else:
        playable = _item_is_playable(item)
    meta_h = 112.0 * u if playable else 82.0 * u
    sel_stamp_obj = None
    if annot_enabled and STATE.selected_annot_ids:
        _fdata_hdr = STATE.get_frame_annot(active_item["name"], active_frame, create=False)
        if _fdata_hdr:
            for _stmp_h in _fdata_hdr.get("stamps", ()):
                if ("stamp", _stmp_h.get("id", "")) in STATE.selected_annot_ids:
                    sel_stamp_obj = _stmp_h
                    break
    top_bar_h = (24.0 + 4.0 + (26.0 if sel_stamp_obj is not None else 0.0)) * u
    iy0 = py0 + pad + meta_h
    iy1 = py1 - pad - top_bar_h

    ay1 = py1 - pad
    ay0 = ay1 - 24.0 * u
    arx = ix1
    sc_lbl = "Fit ▾" if STATE.view_zoom <= 0.0 else f"{int(round(STATE.view_zoom * 100))}% ▾"
    sc_w = 46.0 * u
    if arx - sc_w > ix0:
        ui.button(
            arx - sc_w, ay0, arx, ay1,
            sc_lbl, kind="mb_pick_scale",
            active=(STATE.view_zoom > 0.0),
            hover=(STATE.hover_kind == "mb_pick_scale"), size=9,
        )
        arx -= sc_w + 2.0 * u

    if annot_enabled:
        ax = ix0
        for tool_id, tool_lbl, tw in (
            ("SCRUB", "Scrub", 34.0 * u),
            ("SELECT", "Select", 36.0 * u),
            ("PEN", "Pen", 26.0 * u),
            ("ARROW", "Arrow", 34.0 * u),
            ("RECT", "Box", 26.0 * u),
            ("TEXT", "Text", 28.0 * u),
        ):
            if ax + tw > arx - 4.0 * u:
                break
            ui.button(
                ax, ay0, ax + tw, ay1,
                tool_lbl, kind="mb_annot_tool",
                active=(STATE.annot_tool == tool_id),
                hover=(STATE.hover_kind == f"mb_annot_tool:{tool_id}"),
                tool=tool_id, size=9,
            )
            ax += tw + 2.0 * u

        st_btn_w = 38.0 * u
        if ax + st_btn_w <= arx - 4.0 * u:
            ui.button(
                ax, ay0, ax + st_btn_w, ay1,
                "Stamp", kind="mb_annot_stamp_add",
                hover=(STATE.hover_kind == "mb_annot_stamp_add"),
                size=9,
            )
            ax += st_btn_w + 1.0 * u
        rec_st_w = 16.0 * u
        if ax + rec_st_w <= arx - 4.0 * u:
            ui.button(
                ax, ay0, ax + rec_st_w, ay1,
                "▾", kind="mb_annot_recent_stamps",
                hover=(STATE.hover_kind == "mb_annot_recent_stamps"),
                size=9,
            )
            ax += rec_st_w + 3.0 * u

        sw_sz = 11.0 * u
        for c_idx, (_cname, c_rgba) in enumerate(ANNOT_COLORS):
            if ax + sw_sz > arx - 196.0 * u:
                break
            sy0 = ay0 + 6.5 * u
            sy1 = sy0 + sw_sz
            sw_out = THEME["SEL_YELLOW"] if STATE.annot_color_idx == c_idx else THEME["LINE"]
            ui.rrect(ax, sy0, ax + sw_sz, sy1, c_rgba, r=3.0 * u, outline=sw_out)
            ui.hit(ax, sy0, ax + sw_sz, sy1, "mb_annot_color", idx=c_idx)
            ax += sw_sz + 2.0 * u

        ax += 2.0 * u
        bw_dot = 13.0 * u
        for b_idx, (w_val, t_val, dot_r) in enumerate(ANNOT_BRUSH_SIZES):
            if ax + bw_dot > arx - 146.0 * u:
                break
            is_act_w = abs(STATE.annot_width - w_val) < 0.25
            is_hov_w = (STATE.hover_kind == f"mb_annot_width:{b_idx}")
            b_bg = THEME["HOVER"] if is_hov_w else THEME["BTN"]
            b_out = THEME["SEL_YELLOW"] if is_act_w else (THEME["ACCENT"] if is_hov_w else THEME["BTN_OUT"])
            ui.rrect(ax, ay0 + 2.0 * u, ax + bw_dot, ay1 - 2.0 * u, b_bg, r=3.0 * u, outline=b_out)
            dot_col = THEME["SEL_YELLOW"] if is_act_w else THEME["TEXT_HI"]
            ui.circle_aa(ax + bw_dot * 0.5, (ay0 + ay1) * 0.5, dot_r * u, dot_col, segs=14)
            ui.hit(ax, ay0 + 2.0 * u, ax + bw_dot, ay1 - 2.0 * u, "mb_annot_width", idx=b_idx, width=w_val, text_size=t_val)
            ax += bw_dot + 2.0 * u

        pen_w = 17.0 * u
        if ax + pen_w <= arx - 128.0 * u:
            is_hov_p = (STATE.hover_kind == "mb_annot_pen_settings")
            is_cust_p = (STATE.annot_color_idx < 0)
            p_bg = THEME["HOVER"] if is_hov_p else THEME["BTN"]
            p_out = THEME["SEL_YELLOW"] if is_cust_p else (THEME["ACCENT"] if is_hov_p else THEME["BTN_OUT"])
            ui.rrect(ax, ay0 + 2.0 * u, ax + pen_w, ay1 - 2.0 * u, p_bg, r=3.0 * u, outline=p_out)
            pcx = ax + pen_w * 0.5
            pcy = (ay0 + ay1) * 0.5
            ui.ribbon(((pcx - 3.5 * u, pcy - 3.5 * u), (pcx + 3.5 * u, pcy + 3.5 * u)), 2.5 * u, STATE.annot_color)
            ui.circle_aa(pcx - 4.0 * u, pcy - 4.0 * u, 1.2 * u, THEME["TEXT_HI"], segs=8)
            ui.hit(ax, ay0 + 2.0 * u, ax + pen_w, ay1 - 2.0 * u, "mb_annot_pen_settings")
            ax += pen_w + 2.0 * u

        # Right-aligned Del All / Clear / Del / Undo on annotation bar (left of Scale dropdown)
        da_w = 40.0 * u
        if arx - da_w > ax:
            ui.button(
                arx - da_w, ay0, arx, ay1,
                "Del All", kind="mb_annot_clear_all",
                color=THEME["DANGER"] if STATE.hover_kind == "mb_annot_clear_all" else THEME["BTN"],
                hover=(STATE.hover_kind == "mb_annot_clear_all"), size=9,
            )
            arx -= da_w + 2.0 * u
        clr_w = 32.0 * u
        if arx - clr_w > ax:
            ui.button(
                arx - clr_w, ay0, arx, ay1,
                "Clear", kind="mb_annot_clear",
                hover=(STATE.hover_kind == "mb_annot_clear"), size=9,
            )
            arx -= clr_w + 2.0 * u
        has_sel_ann = bool(STATE.selected_annot_ids or STATE.selected_text_id)
        del_w = 24.0 * u
        if arx - del_w > ax:
            ui.button(
                arx - del_w, ay0, arx, ay1,
                "Del", kind="mb_annot_del",
                color=THEME["DANGER"] if (has_sel_ann and STATE.hover_kind == "mb_annot_del") else THEME["BTN"],
                hover=(STATE.hover_kind == "mb_annot_del"), size=9,
            )
            arx -= del_w + 2.0 * u
        und_w = 32.0 * u
        if arx - und_w > ax:
            ui.button(
                arx - und_w, ay0, arx, ay1,
                "Undo", kind="mb_annot_undo",
                hover=(STATE.hover_kind == "mb_annot_undo"), size=9,
            )
    else:
        if arx - 8.0 * u > ix0:
            ui.text(ix0, ay0, ay1, "Compare (A | B)", THEME["TEXT_DIM"], size=10 * u, x1=arx - 6.0 * u, align="LEFT")

    if sel_stamp_obj is not None:
        sy1 = ay0 - 3.0 * u
        sy0 = sy1 - 22.0 * u
        ui.rrect(ix0, sy0, ix1, sy1, THEME["BG_DARK"], r=3.0 * u, outline=THEME["SEL_YELLOW"])
        sbx = ix0 + 6.0 * u
        s_lbl = f"Stamp: {os.path.basename(sel_stamp_obj.get('path', ''))}"
        lbl_w = min(110.0 * u, max(54.0 * u, len(s_lbl) * 5.2 * u))
        ui.text(sbx, sy0, sy1, s_lbl, THEME["SEL_YELLOW"], size=9 * u, x1=sbx + lbl_w, align="LEFT")
        sbx += lbl_w + 6.0 * u

        s_del_w = 46.0 * u
        srx = ix1 - 4.0 * u
        if srx - s_del_w > sbx:
            ui.button(
                srx - s_del_w, sy0 + 2.0 * u, srx, sy1 - 2.0 * u,
                "Delete", kind="mb_annot_del",
                color=THEME["DANGER"] if STATE.hover_kind == "mb_annot_del" else THEME["BTN"],
                hover=(STATE.hover_kind == "mb_annot_del"), size=9,
            )
            srx -= s_del_w + 4.0 * u

        ed_w = 108.0 * u
        if sbx + ed_w <= srx:
            ui.button(
                sbx, sy0 + 2.0 * u, sbx + ed_w, sy1 - 2.0 * u,
                "Edit Fields / Opacity", kind="mb_annot_edit_stamp",
                hover=(STATE.hover_kind == "mb_annot_edit_stamp"), size=9,
            )
            sbx += ed_w + 4.0 * u

        cur_b = str(sel_stamp_obj.get("blend", "NORMAL")).upper()
        b_lbl = f"Blend: {_STAMP_BLEND_LABEL.get(cur_b, cur_b.title())}"
        b_w = 78.0 * u
        if sbx + b_w <= srx:
            ui.button(
                sbx, sy0 + 2.0 * u, sbx + b_w, sy1 - 2.0 * u,
                b_lbl, kind="mb_annot_stamp_blend",
                hover=(STATE.hover_kind == "mb_annot_stamp_blend"), size=9,
            )
            sbx += b_w + 4.0 * u

        for p_id, p_sc, p_lbl, p_w in (
            ("TL", 0.14, "Small TL", 54.0 * u),
            ("TR", 0.14, "Small TR", 54.0 * u),
            ("BL", 0.14, "Small BL", 54.0 * u),
            ("BR", 0.14, "Small BR", 54.0 * u),
            ("C", 0.24, "Med C", 46.0 * u),
        ):
            if sbx + p_w > srx:
                break
            ui.button(
                sbx, sy0 + 2.0 * u, sbx + p_w, sy1 - 2.0 * u,
                p_lbl, kind="mb_annot_stamp_preset",
                hover=(STATE.hover_kind == "mb_annot_stamp_preset"),
                pos_id=p_id, scale=p_sc, size=9,
            )
            sbx += p_w + 2.0 * u

    active_col = list(STATE.annot_color)
    box_outline = active_col if (annot_enabled and STATE.annot_tool != "SCRUB") else THEME["LINE"]
    ui.rrect(ix0, iy0, ix1, iy1, (0.07, 0.07, 0.07, 1.0), r=4.0 * u, outline=box_outline)

    def _fit_box(sw, sh):
        bw = max(1.0, ix1 - ix0 - 8.0 * u)
        bh = max(1.0, iy1 - iy0 - 8.0 * u)
        if sw > 0 and sh > 0:
            fit_scale = min(bw / sw, bh / sh)
            STATE.last_fit_scale = fit_scale
            scale = fit_scale if STATE.view_zoom <= 0.0 else STATE.view_zoom
            dw, dh = sw * scale, sh * scale
        else:
            dw, dh = bw, bh
        dx0 = ix0 + 4.0 * u + (bw - dw) * 0.5 + STATE.view_pan_x
        dy0 = iy0 + 4.0 * u + (bh - dh) * 0.5 + STATE.view_pan_y
        return dx0, dy0, dx0 + dw, dy0 + dh, dw

    def _draw_clipped_image(tex, dx0, dy0, dx1, dy1, cx0, cy0, cx1, cy1):
        rx0 = max(dx0, cx0)
        ry0 = max(dy0, cy0)
        rx1 = min(dx1, cx1)
        ry1 = min(dy1, cy1)
        if rx1 <= rx0 or ry1 <= ry0:
            return
        dw = max(1e-6, dx1 - dx0)
        dh = max(1e-6, dy1 - dy0)
        u0 = _clamp01((rx0 - dx0) / dw)
        u1 = _clamp01((rx1 - dx0) / dw)
        v0 = _clamp01((ry0 - dy0) / dh)
        v1 = _clamp01((ry1 - dy0) / dh)
        ui.image(tex, rx0, ry0, rx1, ry1, uv=(u0, v0, u1, v1))

    vx0, vy0 = ix0 + 2.0 * u, iy0 + 2.0 * u
    vx1, vy1 = max(vx0 + 1.0, ix1 - 2.0 * u), max(vy0 + 1.0, iy1 - 2.0 * u)

    entry = STATE.preview_entry
    src_w, src_h = 0, 0
    if pair is not None:
        wipe_x = ix0 + STATE.compare_split * (ix1 - ix0)
        cmp_x0, cmp_x1 = vx1, vx0
        if entry is not None:
            tex_a, src_w, src_h, _ = entry
            ax0, ay0, ax1, ay1, _aw = _fit_box(src_w, src_h)
            _draw_clipped_image(tex_a, ax0, ay0, ax1, ay1, vx0, vy0, min(vx1, wipe_x), vy1)
            cmp_x0 = min(cmp_x0, max(vx0, ax0))
            cmp_x1 = max(cmp_x1, min(vx1, ax1))

        entry_b = STATE.compare_entry
        if entry_b is not None:
            tex_b, bw_s, bh_s, _ = entry_b
            bx0, by0, bx1, by1, _bw_d = _fit_box(bw_s, bh_s)
            _draw_clipped_image(tex_b, bx0, by0, bx1, by1, max(vx0, wipe_x), vy0, vx1, vy1)
            cmp_x0 = min(cmp_x0, max(vx0, bx0))
            cmp_x1 = max(cmp_x1, min(vx1, bx1))

        if playable and cmp_x1 > cmp_x0:
            ui.hit(cmp_x0, vy0, cmp_x1, vy1, "mb_preview_image", bar_x0=cmp_x0, bar_x1=cmp_x1)

        ui.flush()

        # A / B labels
        lbl_a = f"A: {pair[0].get('display_name', pair[0]['name'])}"
        lbl_b = f"B: {pair[1].get('display_name', pair[1]['name'])}"
        ui.rrect(ix0 + 6.0 * u, iy1 - 24.0 * u, min(wipe_x - 4.0 * u, ix0 + 180.0 * u), iy1 - 6.0 * u, (0.0, 0.0, 0.0, 0.65), r=3.0 * u)
        if wipe_x - ix0 > 32.0 * u:
            ui.text(ix0 + 10.0 * u, iy1 - 24.0 * u, iy1 - 6.0 * u, lbl_a, THEME["TEXT_HI"], size=10 * u, x1=min(wipe_x - 8.0 * u, ix0 + 176.0 * u))
        ui.rrect(max(wipe_x + 4.0 * u, ix1 - 180.0 * u), iy1 - 24.0 * u, ix1 - 6.0 * u, iy1 - 6.0 * u, (0.0, 0.0, 0.0, 0.65), r=3.0 * u)
        if ix1 - wipe_x > 32.0 * u:
            ui.text(ix1 - 10.0 * u, iy1 - 24.0 * u, iy1 - 6.0 * u, lbl_b, THEME["TEXT_HI"], size=10 * u, x1=max(wipe_x + 8.0 * u, ix1 - 176.0 * u), align="RIGHT")

        # Wipe divider & handle (registered after mb_preview_image so it wins hits)
        wipe_active = STATE.dragging_compare or (STATE.hover_kind == "mb_compare_wipe")
        w_col = THEME["SEL_YELLOW"] if wipe_active else THEME["TEXT_HI"]
        ui.rect(wipe_x - 1.0 * u, iy0, wipe_x + 1.0 * u, iy1, w_col)
        mid_y = (iy0 + iy1) * 0.5
        ui.rrect(wipe_x - 4.0 * u, mid_y - 16.0 * u, wipe_x + 4.0 * u, mid_y + 16.0 * u, w_col, r=3.0 * u)
        ui.hit(wipe_x - 8.0 * u, iy0, wipe_x + 8.0 * u, iy1, "mb_compare_wipe", bar_x0=ix0, bar_x1=ix1)
    elif entry is not None:
        tex, src_w, src_h, _ = entry
        dx0, dy0, dx1, dy1, _ = _fit_box(src_w, src_h)
        STATE.preview_img_rects[ui.region.as_pointer()] = (dx0, dy0, max(1.0, dx1 - dx0), max(1.0, dy1 - dy0))
        _draw_clipped_image(tex, dx0, dy0, dx1, dy1, vx0, vy0, vx1, vy1)
        hx0, hy0 = max(vx0, dx0), max(vy0, dy0)
        hx1, hy1 = min(vx1, dx1), min(vy1, dy1)
        if playable and (not annot_enabled or STATE.annot_tool == "SCRUB") and hx1 > hx0 and hy1 > hy0:
            ui.hit(hx0, hy0, hx1, hy1, "mb_preview_image", bar_x0=hx0, bar_x1=hx1)
        ui.flush()

        if annot_enabled:
            dw = max(1.0, dx1 - dx0)
            dh = max(1.0, dy1 - dy0)
            if STATE.annot_tool != "SCRUB":
                hx0, hy0 = max(vx0, dx0), max(vy0, dy0)
                hx1, hy1 = min(vx1, dx1), min(vy1, dy1)
                if hx1 > hx0 and hy1 > hy0:
                    ui.hit(hx0, hy0, hx1, hy1, "mb_annot_canvas", img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh)

            fdata = STATE.get_frame_annot(active_item["name"], active_frame, create=False)
            strokes = list(fdata.get("strokes", [])) if fdata else []
            if STATE.active_stroke is not None:
                strokes.append(STATE.active_stroke)

            sel_y = THEME["SEL_YELLOW"]
            for st in strokes:
                stype = st.get("type", "PEN")
                scol = st.get("color", active_col)
                sw = float(st.get("width", 3.0)) * u
                spts = [(dx0 + p[0] * dw, dy0 + p[1] * dh) for p in st.get("pts", ())]
                draw_pts = _smooth_polyline(spts) if stype == "PEN" else spts
                is_st_sel = (STATE.annot_tool == "SELECT") and (("stroke", st.get("id", "")) in STATE.selected_annot_ids)
                if is_st_sel and draw_pts:
                    halo_col = (sel_y[0], sel_y[1], sel_y[2], 0.30)
                    halo_w = sw + 4.5 * u
                    if stype in ("PEN", "POLY"):
                        ui.ribbon(draw_pts, halo_w, halo_col)
                    elif stype == "ARROW" and len(draw_pts) >= 2:
                        ui.arrow(draw_pts[0], draw_pts[-1], halo_w, halo_col)
                    elif stype == "RECT" and len(draw_pts) >= 2:
                        ui.thick_box(draw_pts[0][0], draw_pts[0][1], draw_pts[-1][0], draw_pts[-1][1], halo_w, halo_col)
                if stype in ("PEN", "POLY") and draw_pts:
                    ui.ribbon(draw_pts, sw, scol)
                elif stype == "ARROW" and len(draw_pts) >= 2:
                    ui.arrow(draw_pts[0], draw_pts[-1], sw, scol)
                elif stype == "RECT" and len(draw_pts) >= 2:
                    ui.thick_box(draw_pts[0][0], draw_pts[0][1], draw_pts[-1][0], draw_pts[-1][1], sw, scol)

            texts = fdata.get("texts", []) if fdata else []
            for tobj in texts:
                tid = tobj.get("id", "")
                bx0, by0, bx1, by1, disp_str, tsize, tx_px = _text_pixel_rect(
                    tobj, dx0, dy0, dw, dh, u,
                    editing_id=STATE.editing_text_id,
                    edit_cursor=STATE.edit_cursor,
                )
                is_edit = (tid == STATE.editing_text_id)
                is_tsel = (tid == STATE.selected_text_id) or is_edit or (("text", tid) in STATE.selected_annot_ids)
                if bx1 < vx0 or bx0 > vx1 or by1 < vy0 or by0 > vy1:
                    continue
                tcol = tobj.get("color", active_col)
                t_alpha = max(0.0, min(1.0, float(tcol[3]) if len(tcol) >= 4 else 1.0))
                tout = THEME["SEL_YELLOW"] if is_tsel else tcol
                ui.rrect(bx0, by0, bx1, by1, (0.04, 0.04, 0.05, 0.78 * t_alpha), r=4.0 * u, outline=tout)
                ui.text(tx_px, by0, by1, disp_str, tcol, size=tsize, align="LEFT", shadow=True)
                ui.hit(bx0, by0, bx1, by1, "mb_annot_text", tid=tid, img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh)

            stamps = fdata.get("stamps", []) if fdata else []
            for stmp in stamps:
                stid = stmp.get("id", "")
                st_op = max(0.0, min(1.0, float(stmp.get("opacity", 1.0))))
                corners, scx, scy, s_w, s_h, cos_a, sin_a = _stamp_corners_px(stmp, dx0, dy0, dw, dh)
                xs = [c[0] for c in corners]
                ys = [c[1] for c in corners]
                if max(xs) < vx0 or min(xs) > vx1 or max(ys) < vy0 or min(ys) > vy1:
                    continue
                asset = _load_stamp_asset(stmp.get("path", ""))
                st_blend = str(stmp.get("blend", "NORMAL")).upper()
                if asset.get("tex") is not None:
                    if st_blend == "MULTIPLY" and asset.get("rgba") is not None:
                        mul_tex = _get_stamp_multiply_tex(asset, st_op)
                        ui.image_quad(mul_tex, corners[0], corners[1], corners[2], corners[3], alpha=1.0, blend="MULTIPLY")
                    else:
                        ui.image_quad(asset["tex"], corners[0], corners[1], corners[2], corners[3], alpha=st_op, blend=st_blend)
                else:
                    ui.poly(corners, (0.12, 0.14, 0.18, 0.78 * st_op))
                    lcol = THEME["LINE"]
                    ui.line(corners, (lcol[0], lcol[1], lcol[2], lcol[3] * st_op), closed=True, width=1.4 * u)
                is_st_sel = ("stamp", stid) in STATE.selected_annot_ids
                if is_st_sel:
                    ui.line(corners, sel_y, closed=True, width=1.6 * u)
                for fld in stmp.get("fields", ()):
                    ftxt = str(fld.get("text", "")).strip()
                    if not ftxt:
                        continue
                    lu = (float(fld.get("u", 0.5)) - 0.5) * s_w
                    lv = (float(fld.get("v", 0.5)) - 0.5) * s_h
                    fx = scx + lu * cos_a - lv * sin_a
                    fy = scy + lu * sin_a + lv * cos_a
                    fsize = max(8, int(round(float(fld.get("h_frac", 0.16)) * s_h)))
                    fcol = fld.get("color", (1.0, 1.0, 1.0, 1.0))
                    fcol_op = (
                        float(fcol[0]), float(fcol[1]), float(fcol[2]),
                        (float(fcol[3]) if len(fcol) >= 4 else 1.0) * st_op,
                    )
                    fpath = fld.get("font_path") or _resolve_system_font(fld.get("font_name", ""))
                    fid = _get_blf_font_id(fpath)
                    f_rot = float(stmp.get("rot", 0.0)) + float(fld.get("base_rot", 0.0))
                    ui.text(
                        fx, fy - fsize * 0.6, fy + fsize * 0.6, ftxt, fcol_op,
                        size=fsize, align=fld.get("align", "CENTER"),
                        shadow=False, rot=f_rot, font_id=fid,
                    )
                ui.hit(
                    min(xs), min(ys), max(xs), max(ys),
                    "mb_annot_stamp", stid=stid,
                    img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh,
                )

            if STATE.annot_tool == "SELECT" and fdata and STATE.selected_annot_ids:
                bounds = _compute_selection_bounds_px(fdata, STATE.selected_annot_ids, dx0, dy0, dw, dh, u)
                if bounds is not None:
                    sx0, sy0, sx1, sy1 = bounds
                    sel_y = THEME["SEL_YELLOW"]
                    ui.thick_box(sx0, sy0, sx1, sy1, 2.6 * u, (0.0, 0.0, 0.0, 0.55))
                    ui.thick_box(sx0, sy0, sx1, sy1, 1.4 * u, sel_y)
                    ui.hit(
                        sx0, sy0, sx1, sy1, "mb_annot_xform_move",
                        img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh,
                        bx0=sx0, by0=sy0, bx1=sx1, by1=sy1,
                    )
                    smx, smy = (sx0 + sx1) * 0.5, (sy0 + sy1) * 0.5
                    hr_c = 4.5 * u
                    h_pad = 6.5 * u
                    handles = (
                        ("TL", sx0, sy1), ("T", smx, sy1), ("TR", sx1, sy1), ("R", sx1, smy),
                        ("BR", sx1, sy0), ("B", smx, sy0), ("BL", sx0, sy0), ("L", sx0, smy),
                    )
                    for h_id, hx, hy in handles:
                        is_hhov = (STATE.hover_kind == f"mb_annot_xform_handle:{h_id}")
                        hfill = sel_y if is_hhov else (0.98, 0.98, 0.99, 0.96)
                        if h_id in ("T", "B"):
                            hw_x, hw_y = 5.5 * u, 2.8 * u
                        elif h_id in ("L", "R"):
                            hw_x, hw_y = 2.8 * u, 5.5 * u
                        else:
                            hw_x, hw_y = hr_c, hr_c
                        ui.rrect(
                            hx - hw_x - 1.0 * u, hy - hw_y - 1.0 * u,
                            hx + hw_x + 1.0 * u, hy + hw_y + 1.0 * u,
                            (0.0, 0.0, 0.0, 0.65), r=2.0 * u,
                        )
                        ui.rrect(
                            hx - hw_x, hy - hw_y, hx + hw_x, hy + hw_y,
                            hfill, r=1.5 * u, outline=sel_y,
                        )
                        ui.hit(
                            hx - h_pad, hy - h_pad, hx + h_pad, hy + h_pad,
                            "mb_annot_xform_handle", handle=h_id,
                            img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh,
                            bx0=sx0, by0=sy0, bx1=sx1, by1=sy1,
                        )
                    rot_y = sy1 + 18.0 * u
                    ui.ribbon(((smx, sy1), (smx, rot_y)), 2.6 * u, (0.0, 0.0, 0.0, 0.55))
                    ui.ribbon(((smx, sy1), (smx, rot_y)), 1.4 * u, sel_y)
                    is_rhov = (STATE.hover_kind == "mb_annot_xform_rotate")
                    rfill = sel_y if is_rhov else (0.98, 0.98, 0.99, 0.96)
                    ui.circle_aa(smx, rot_y, 6.0 * u, (0.0, 0.0, 0.0, 0.65), segs=14)
                    ui.circle_aa(smx, rot_y, 5.0 * u, sel_y, segs=14)
                    ui.circle_aa(smx, rot_y, 3.6 * u, rfill, segs=14)
                    ui.hit(
                        smx - 8.0 * u, rot_y - 8.0 * u, smx + 8.0 * u, rot_y + 8.0 * u,
                        "mb_annot_xform_rotate",
                        img_x0=dx0, img_y0=dy0, img_w=dw, img_h=dh,
                        bx0=sx0, by0=sy0, bx1=sx1, by1=sy1,
                    )

            if STATE.annot_marquee is not None:
                mx0, my0, mx1, my1 = STATE.annot_marquee
                rx0, rx1 = min(mx0, mx1), max(mx0, mx1)
                ry0, ry1 = min(my0, my1), max(my0, my1)
                sel_y = THEME["SEL_YELLOW"]
                ui.rect(rx0, ry0, rx1, ry1, (sel_y[0], sel_y[1], sel_y[2], 0.14))
                ui.thick_box(rx0, ry0, rx1, ry1, 1.3 * u, sel_y)

            if STATE.f_sizing_active:
                fcx, fcy = STATE.f_sizing_center
                fr = max(2.0 * u, STATE.annot_width * 0.5 * u)
                fc = STATE.annot_color
                ui.circle_aa(fcx, fcy, fr, (fc[0], fc[1], fc[2], 0.22), segs=24)
                ring_pts = [
                    (fcx + math.cos((2.0 * math.pi * i) / 28) * fr, fcy + math.sin((2.0 * math.pi * i) / 28) * fr)
                    for i in range(28)
                ]
                ui.line(ring_pts, (0.0, 0.0, 0.0, 0.65), closed=True, width=2.4 * u)
                ui.line(ring_pts, THEME["SEL_YELLOW"], closed=True, width=1.4 * u)
                ui.text(fcx, fcy + fr + 4.0 * u, fcy + fr + 20.0 * u, f"{STATE.annot_width:.1f} px", THEME["SEL_YELLOW"], size=11 * u, align="CENTER", shadow=True)
            elif STATE.annot_tool == "PEN" and vx0 <= STATE.mouse_x <= vx1 and vy0 <= STATE.mouse_y <= vy1:
                pcx, pcy = STATE.mouse_x, STATE.mouse_y
                pr = max(2.0 * u, STATE.annot_width * 0.5 * u)
                ring_pts = [
                    (pcx + math.cos((2.0 * math.pi * i) / 24) * pr, pcy + math.sin((2.0 * math.pi * i) / 24) * pr)
                    for i in range(24)
                ]
                ui.line(ring_pts, (0.0, 0.0, 0.0, 0.55), closed=True, width=2.0 * u)
                ui.line(ring_pts, active_col, closed=True, width=1.1 * u)
                ui.circle_aa(pcx, pcy, 1.0 * u, active_col, segs=8)

            try:
                gpu.state.scissor_test_set(True)
                gpu.state.scissor_set(int(vx0), int(vy0), max(1, int(vx1 - vx0)), max(1, int(vy1 - vy0)))
            except Exception:
                pass
            ui.flush()
            try:
                gpu.state.scissor_test_set(False)
            except Exception:
                pass

        if segs is not None:
            seg_idx, cur_seg, local_f = STATE.resolve_sequence_frame(STATE.preview_frame)
            seq_lbl = f"SEQ {seg_idx + 1}/{len(segs)}: {active_item.get('display_name', active_item['name'])} (f{local_f + 1}/{cur_seg['frames']})"
            pill_w = min(ix1 - ix0 - 12.0 * u, max(160.0 * u, len(seq_lbl) * 6.5 * u + 16.0 * u))
            ui.rrect(ix0 + 6.0 * u, iy1 - 24.0 * u, ix0 + 6.0 * u + pill_w, iy1 - 6.0 * u, (0.0, 0.0, 0.0, 0.72), r=3.0 * u)
            ui.text(ix0 + 12.0 * u, iy1 - 24.0 * u, iy1 - 6.0 * u, seq_lbl, THEME["SEL_YELLOW"], size=10 * u, x1=ix0 + pill_w, align="LEFT")

    # Video / Sequence scrub bar + Play/Pause
    cur_y = iy0 - 8.0 * u
    if playable:
        bar_h = 22.0 * u
        by1 = cur_y
        by0 = by1 - bar_h
        play_w = 52.0 * u
        ui.button(
            ix0, by0, ix0 + play_w, by1,
            "Pause" if STATE.preview_playing else "Play",
            kind="mb_play_toggle",
            active=STATE.preview_playing,
            hover=STATE.hover_kind == "mb_play_toggle",
            size=10,
        )

        sx0 = ix0 + play_w + 8.0 * u
        sx1 = ix1 - 76.0 * u
        if sx1 > sx0 + 20.0 * u:
            ui.rrect(sx0, by0 + 5.0 * u, sx1, by1 - 5.0 * u, THEME["FIELD"], r=3.0 * u, outline=THEME["LINE"])
            # Live cache bar along bottom of scrub track (RAM JPEG or GPU cache)
            fc_tot = max(1, STATE.preview_total_frames)
            cache_dim = COMPARE_PREVIEW_DIM if pair is not None else PREVIEW_MAX_DIM
            step_f = max(1, fc_tot // 96)
            bar_w = sx1 - sx0
            if segs is not None:
                for f_i in range(0, fc_tot, step_f):
                    _si, seg_i, loc_i = STATE.resolve_sequence_frame(f_i)
                    tgt = seg_i["item"] if seg_i is not None else None
                    if tgt and _item_is_playable(tgt):
                        k_t = (tgt["path"], loc_i, cache_dim)
                        if k_t in STATE.ram_jpeg_cache or k_t in STATE.preview_cache._items:
                            cx_a = sx0 + (f_i / max(1, fc_tot)) * bar_w
                            cx_b = min(sx1, sx0 + (min(fc_tot, f_i + step_f) / max(1, fc_tot)) * bar_w + 1.0)
                            ui.rect(cx_a, by0 + 5.0 * u, cx_b, by0 + 8.0 * u, (0.28, 0.80, 0.40, 0.90))
            else:
                play_targets = (
                    [it for it in pair if _item_is_playable(it)] if pair is not None else [item]
                )
                for f_i in range(0, fc_tot, step_f):
                    cached_cnt = 0
                    for tgt in play_targets:
                        fc_t = STATE._item_clamped_frame(tgt, f_i)
                        k_t = (tgt["path"], fc_t, cache_dim)
                        if k_t in STATE.ram_jpeg_cache or k_t in STATE.preview_cache._items:
                            cached_cnt += 1
                    if cached_cnt > 0:
                        cx_a = sx0 + (f_i / max(1, fc_tot)) * bar_w
                        cx_b = min(sx1, sx0 + (min(fc_tot, f_i + step_f) / max(1, fc_tot)) * bar_w + 1.0)
                        c_col = (
                            (0.28, 0.80, 0.40, 0.90) if cached_cnt == len(play_targets)
                            else (0.24, 0.55, 0.65, 0.70)
                        )
                        ui.rect(cx_a, by0 + 5.0 * u, cx_b, by0 + 8.0 * u, c_col)
            fill_x = sx0 + STATE.preview_norm_t * (sx1 - sx0)
            ui.rrect(sx0, by0 + 5.0 * u, fill_x, by1 - 5.0 * u, THEME["ACCENT"], r=3.0 * u)
            if segs is not None and fc_tot > 1:
                for seg_idx, seg in enumerate(segs):
                    if seg_idx > 0:
                        cut_x = sx0 + (seg["start"] / max(1, fc_tot - 1)) * bar_w
                        ui.rect(cut_x - 0.8 * u, by0 + 4.0 * u, cut_x + 0.8 * u, by1 - 4.0 * u, THEME["TEXT_DIM"])
            ui.rect(fill_x - 2.0 * u, by0 + 2.0 * u, fill_x + 2.0 * u, by1 - 2.0 * u, THEME["TEXT_HI"])
            ui.hit(sx0, by0, sx1, by1, "mb_preview_scrub", bar_x0=sx0, bar_x1=sx1)

            # Annotation timeline markers & ranges (drawn & hit-tested on top of scrub bar)
            if annot_enabled:
                sel_y = THEME["SEL_YELLOW"]
                marker_sources = (
                    [(seg["item"]["name"], seg["start"], seg["frames"]) for seg in segs]
                    if segs is not None
                    else [(item["name"], 0, fc_tot)]
                )
                for m_name, seg_start, seg_frames in marker_sources:
                    for sf, ef, _fd in STATE.get_annot_ranges(m_name):
                        g_sf = seg_start + max(0, min(seg_frames - 1, sf))
                        g_ef = seg_start + max(0, min(seg_frames - 1, ef))
                        mx_s = sx0 + (g_sf / max(1, fc_tot - 1)) * bar_w if fc_tot > 1 else (sx0 + sx1) * 0.5
                        mx_e = sx0 + (g_ef / max(1, fc_tot - 1)) * bar_w if fc_tot > 1 else mx_s
                        cy_m = by1 + 2.0 * u
                        r_m = 4.5 * u
                        if ef > sf:
                            ui.rrect(
                                mx_s, cy_m - 2.2 * u, mx_e, cy_m + 2.2 * u,
                                (sel_y[0], sel_y[1], sel_y[2], 0.55), r=2.0 * u, outline=sel_y,
                            )
                            ui.hit(
                                mx_s, by0, mx_e, cy_m + r_m + 2.0 * u, "mb_annot_marker",
                                frame=g_sf, start_frame=sf, end_frame=ef, bar_x0=sx0, bar_x1=sx1,
                                item_name=m_name, seg_start=seg_start, seg_frames=seg_frames,
                            )
                            pts_s = ((mx_s, cy_m + r_m), (mx_s + r_m, cy_m), (mx_s, cy_m - r_m), (mx_s - r_m, cy_m))
                            pts_e = ((mx_e, cy_m + r_m), (mx_e + r_m, cy_m), (mx_e, cy_m - r_m), (mx_e - r_m, cy_m))
                            ui.poly(pts_s, sel_y)
                            ui.poly(pts_e, sel_y)
                            ui.hit(
                                mx_s - 6.0 * u, by0, mx_s + 6.0 * u, cy_m + r_m + 2.0 * u, "mb_annot_marker_start",
                                frame=g_sf, start_frame=sf, end_frame=ef, bar_x0=sx0, bar_x1=sx1,
                                item_name=m_name, seg_start=seg_start, seg_frames=seg_frames,
                            )
                            ui.hit(
                                mx_e - 6.0 * u, by0, mx_e + 6.0 * u, cy_m + r_m + 2.0 * u, "mb_annot_marker_end",
                                frame=g_ef, start_frame=sf, end_frame=ef, bar_x0=sx0, bar_x1=sx1,
                                item_name=m_name, seg_start=seg_start, seg_frames=seg_frames,
                            )
                        else:
                            pts_m = ((mx_s, cy_m + r_m), (mx_s + r_m, cy_m), (mx_s, cy_m - r_m), (mx_s - r_m, cy_m))
                            ui.poly(pts_m, sel_y)
                            ui.hit(
                                mx_s - 6.0 * u, by0, mx_s + 6.0 * u, cy_m + r_m + 2.0 * u, "mb_annot_marker",
                                frame=g_sf, start_frame=sf, end_frame=ef, bar_x0=sx0, bar_x1=sx1,
                                item_name=m_name, seg_start=seg_start, seg_frames=seg_frames,
                            )

        fr_txt = f"{STATE.preview_frame + 1}/{STATE.preview_total_frames}"
        ui.text(ix1, by0, by1, fr_txt, THEME["TEXT_DIM"], size=10 * u, align="RIGHT")
        cur_y = by0 - 8.0 * u

    # Metadata line
    dims = f"{src_w}x{src_h}" if src_w > 0 else "Unknown"
    disp_name = active_item.get("display_name", active_item["name"])
    info_txt = f"{disp_name}   |   {dims}   |   {_format_bytes(active_item['size'])}"
    ui.text(ix0, cur_y - 18.0 * u, cur_y, info_txt, THEME["TEXT_HI"], size=12 * u, x1=ix1, align="LEFT")
    cur_y -= 24.0 * u

    # Rating row
    rating = STATE.get_rating(active_item["name"])
    hov_s = STATE.hover_star if STATE.hover_star_path == active_item["path"] else 0
    _draw_stars(ui, ix0 + 10.0 * u, cur_y - 11.0 * u, 8.0 * u, 22.0 * u, rating, hov_s, active_item["path"])

    # Action buttons
    bx = ix0 + 114.0 * u
    bw_no = 64.0 * u
    ui.button(
        bx, cur_y - 22.0 * u, bx + bw_no, cur_y,
        "No Star (0)", kind="mb_nostar",
        color=THEME["DANGER"] if STATE.hover_kind == "mb_nostar" else THEME["BTN"],
        hover=STATE.hover_kind == "mb_nostar",
        path=active_item["path"], size=10,
    )
    bx += bw_no + 4.0 * u

    bw_open = 44.0 * u
    if bx + bw_open < ix1:
        ui.button(
            bx, cur_y - 22.0 * u, bx + bw_open, cur_y,
            "Open", kind="mb_open_default",
            hover=STATE.hover_kind == "mb_open_default",
            path=active_item["path"], size=10,
        )
        bx += bw_open + 4.0 * u

    bw_rev = 58.0 * u
    if bx + bw_rev < ix1:
        ui.button(
            bx, cur_y - 22.0 * u, bx + bw_rev, cur_y,
            "Explorer", kind="mb_reveal",
            hover=STATE.hover_kind == "mb_reveal",
            path=active_item["path"], size=10,
        )
        bx += bw_rev + 4.0 * u

    if len(sel_items) > 1 and annot_enabled:
        bw_cp = 66.0 * u
        if bx + bw_cp <= ix1:
            ui.button(
                bx, cur_y - 22.0 * u, bx + bw_cp, cur_y,
                "Copy to Sel", kind="mb_annot_copy_to_sel",
                hover=STATE.hover_kind == "mb_annot_copy_to_sel",
                size=10,
            )
            bx += bw_cp + 4.0 * u

    if len(sel_items) == 2 or STATE.compare_mode:
        bw_cmp = 58.0 * u
        if bx + bw_cmp <= ix1:
            ui.button(
                bx, cur_y - 22.0 * u, bx + bw_cmp, cur_y,
                "Compare", kind="mb_toggle_compare",
                active=STATE.compare_mode,
                hover=STATE.hover_kind == "mb_toggle_compare",
                size=10,
            )
            bx += bw_cmp + 4.0 * u

    playable_sel_cnt = sum(1 for it in sel_items if _item_is_playable(it))
    if playable_sel_cnt >= 2 or STATE.sequence_mode:
        bw_seq = 62.0 * u
        if bx + bw_seq <= ix1:
            ui.button(
                bx, cur_y - 22.0 * u, bx + bw_seq, cur_y,
                "Sequence", kind="mb_toggle_sequence",
                active=STATE.sequence_mode,
                hover=STATE.hover_kind == "mb_toggle_sequence",
                size=10,
            )
            bx += bw_seq + 4.0 * u

    if STATE.sequence_mode:
        bw_exp = 70.0 * u
        if bx + bw_exp <= ix1:
            ui.button(
                bx, cur_y - 22.0 * u, bx + bw_exp, cur_y,
                "Export MP4", kind="mb_save_mp4",
                hover=STATE.hover_kind == "mb_save_mp4",
                size=10,
            )


def _draw_callback():
    ctx = bpy.context
    if ctx.region is None or ctx.region.type != "WINDOW" or not is_ours(ctx):
        return

    sp = getattr(ctx, "space_data", None)
    if (
        getattr(sp, "show_region_ui", False)
        or getattr(sp, "show_region_toolbar", False)
        or getattr(sp, "show_region_header", False)
    ):
        _schedule_hide_regions()

    wm = ctx.window_manager
    if not getattr(wm, "dumb_mb_folder", "") and not STATE.folder:
        sc_folder = (getattr(getattr(ctx, "scene", None), "dumb_mb_folder", "") or "").strip()
        if sc_folder and not _RESTORE_FOLDER_PENDING:
            _schedule_restore_folder()
    ui = UI(ctx.region)
    u = ui.u
    W, H = ui.w, ui.h

    top_h = 34.0 * u
    foot_h = 22.0 * u
    body_y0 = foot_h
    body_y1 = max(body_y0 + 1.0, H - top_h)

    ui.rect(0, 0, W, H, THEME["BG"])
    STATE.preview_view_rects.pop(ctx.region.as_pointer(), None)
    STATE.preview_img_rects.pop(ctx.region.as_pointer(), None)
    STATE.grid_view_rects.pop(ctx.region.as_pointer(), None)

    # Compute pane layout for this area
    show_grid, show_preview = STATE.get_area_panes(getattr(ctx, "area", None))
    if show_grid and show_preview and W > 380.0 * u:
        split_x = max(180.0 * u, min(W - 180.0 * u, W * STATE.splitter_ratio))
        _draw_grid(ui, wm, 0.0, body_y0, split_x - 3.0 * u, body_y1)
        _draw_preview_pane(ui, split_x + 3.0 * u, body_y0, W, body_y1)
        split_active = STATE.dragging_splitter or (STATE.hover_kind == "mb_splitter")
        div_col = THEME["ACCENT"] if split_active else THEME["LINE"]
        ui.rect(split_x - 2.5 * u, body_y0, split_x + 2.5 * u, body_y1, div_col)
        mid_y = (body_y0 + body_y1) * 0.5
        grip_col = THEME["TEXT_HI"] if split_active else THEME["TEXT_DIM"]
        ui.rrect(split_x - 2.0 * u, mid_y - 18.0 * u, split_x + 2.0 * u, mid_y + 18.0 * u, grip_col, r=2.0 * u)
        ui.hit(split_x - 7.0 * u, body_y0, split_x + 7.0 * u, body_y1, "mb_splitter")
    elif show_preview and not show_grid:
        _draw_preview_pane(ui, 0.0, body_y0, W, body_y1)
    else:
        _draw_grid(ui, wm, 0.0, body_y0, W, body_y1)

    # Z-order flush before painting pinned top toolbar & bottom footer
    ui.flush()

    # Top Toolbar
    ty0, ty1 = H - top_h, H
    ui.rect(0, ty0, W, ty1, THEME["BG_DARK"])
    ui.line(((0, ty0), (W, ty0)), THEME["LINE"])
    ui.hit(0, ty0, W, ty1, "block")

    tx = 8.0 * u
    ed_w = 34.0 * u
    ed_y0, ed_y1 = ty0 + 5.0 * u, ty1 - 5.0 * u
    ui.button(
        tx, ed_y0, tx + ed_w, ed_y1,
        "", kind="mb_editor_type",
        hover=(STATE.hover_kind == "mb_editor_type"), size=10,
    )
    # Draw crisp 2x2 grid icon + dropdown caret matching Blender's editor switcher
    gx0 = tx + 6.0 * u
    gcy = (ed_y0 + ed_y1) * 0.5
    sq = 4.2 * u
    gap = 1.8 * u
    ic_col = THEME["TEXT_HI"] if STATE.hover_kind == "mb_editor_type" else THEME["TEXT"]
    ui.rect(gx0, gcy + gap * 0.5, gx0 + sq, gcy + gap * 0.5 + sq, ic_col)
    ui.rect(gx0 + sq + gap, gcy + gap * 0.5, gx0 + sq * 2.0 + gap, gcy + gap * 0.5 + sq, ic_col)
    ui.rect(gx0, gcy - gap * 0.5 - sq, gx0 + sq, gcy - gap * 0.5, ic_col)
    ui.rect(gx0 + sq + gap, gcy - gap * 0.5 - sq, gx0 + sq * 2.0 + gap, gcy - gap * 0.5, ic_col)
    ui.text(tx + ed_w - 5.0 * u, ed_y0, ed_y1, "▾", THEME["TEXT_DIM"], size=10 * u, align="RIGHT")
    tx += ed_w + 6.0 * u

    st_menu_w = 64.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + st_menu_w, ty1 - 5.0 * u,
        "Starred ▾", kind="mb_starred_folders",
        hover=(STATE.hover_kind == "mb_starred_folders"), size=10,
    )
    tx += st_menu_w + 4.0 * u

    rec_menu_w = 60.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + rec_menu_w, ty1 - 5.0 * u,
        "Recent ▾", kind="mb_recent_folders",
        hover=(STATE.hover_kind == "mb_recent_folders"), size=10,
    )
    tx += rec_menu_w + 4.0 * u

    choose_w = 94.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + choose_w, ty1 - 5.0 * u,
        "Browse Folder", kind="mb_choose_folder",
        hover=(STATE.hover_kind == "mb_choose_folder"), size=10,
    )
    tx += choose_w + 4.0 * u

    star_f_w = 26.0 * u
    is_f_st = STATE.is_folder_starred(STATE.folder)
    ui.button(
        tx, ty0 + 5.0 * u, tx + star_f_w, ty1 - 5.0 * u,
        "★" if is_f_st else "☆", kind="mb_star_folder",
        active=is_f_st,
        hover=(STATE.hover_kind == "mb_star_folder"),
        text_color=THEME["SEL_YELLOW"] if is_f_st else THEME["TEXT_DIM"],
        size=12,
    )
    tx += star_f_w + 4.0 * u

    ref_w = 24.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + ref_w, ty1 - 5.0 * u,
        "↻", kind="mb_refresh",
        hover=(STATE.hover_kind == "mb_refresh"), size=11,
    )
    tx += ref_w + 14.0 * u
    del_w = 52.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + del_w, ty1 - 5.0 * u,
        "Delete", kind="mb_delete_selected",
        color=THEME["DANGER"] if STATE.hover_kind == "mb_delete_selected" else THEME["BTN"],
        hover=(STATE.hover_kind == "mb_delete_selected"), size=10,
    )
    tx += del_w + 4.0 * u

    open_w = 46.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + open_w, ty1 - 5.0 * u,
        "Open", kind="mb_open_selected",
        hover=(STATE.hover_kind == "mb_open_selected"), size=10,
    )
    tx += open_w + 14.0 * u

    copy_w = 96.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + copy_w, ty1 - 5.0 * u,
        "Copy to Selects", kind="mb_copy_selects",
        hover=(STATE.hover_kind == "mb_copy_selects"), size=10,
    )
    tx += copy_w + 4.0 * u

    vse_w = 98.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + vse_w, ty1 - 5.0 * u,
        "Add to Sequencer", kind="mb_add_vse",
        hover=(STATE.hover_kind == "mb_add_vse"), size=10,
    )
    tx += vse_w + 3.0 * u

    vse_scene_val = getattr(wm, "dumb_mb_vse_scene", "__ACTIVE__")
    if vse_scene_val == "__ACTIVE__":
        try:
            sc_lbl = f"{bpy.context.scene.name} (Act) ▾"
        except Exception:
            sc_lbl = "Active Scene ▾"
    else:
        sc_lbl = f"{vse_scene_val} ▾"
    sc_w = 86.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + sc_w, ty1 - 5.0 * u,
        sc_lbl, kind="mb_pick_vse_scene",
        hover=(STATE.hover_kind == "mb_pick_vse_scene"), size=10,
    )
    tx += sc_w + 4.0 * u

    mp4_w = 64.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + mp4_w, ty1 - 5.0 * u,
        "Save MP4", kind="mb_save_mp4",
        hover=(STATE.hover_kind == "mb_save_mp4"), size=10,
    )
    tx += mp4_w + 4.0 * u

    pdf_w = 64.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + pdf_w, ty1 - 5.0 * u,
        "Save PDF", kind="mb_export_pdf",
        hover=(STATE.hover_kind == "mb_export_pdf"), size=10,
    )
    tx += pdf_w + 4.0 * u

    stmp_out_w = 82.0 * u
    ui.button(
        tx, ty0 + 5.0 * u, tx + stmp_out_w, ty1 - 5.0 * u,
        "Save Stamped", kind="mb_save_stamped",
        hover=(STATE.hover_kind == "mb_save_stamped"), size=10,
    )
    tx += stmp_out_w + 8.0 * u

    if STATE.undo_stack:
        uw = 58.0 * u
        ui.button(
            tx, ty0 + 5.0 * u, tx + uw, ty1 - 5.0 * u,
            "Undo", kind="mb_undo",
            hover=(STATE.hover_kind == "mb_undo"), size=10,
        )
        tx += uw + 6.0 * u

    # Right-side toolbar controls
    rx = W - 10.0 * u
    prev_w = 64.0 * u
    ui.button(
        rx - prev_w, ty0 + 5.0 * u, rx, ty1 - 5.0 * u,
        "Preview", kind="mb_toggle_preview",
        active=show_preview,
        hover=(STATE.hover_kind == "mb_toggle_preview"), size=10,
    )
    rx -= prev_w + 4.0 * u

    grid_w = 64.0 * u
    ui.button(
        rx - grid_w, ty0 + 5.0 * u, rx, ty1 - 5.0 * u,
        "Explorer", kind="mb_toggle_grid",
        active=show_grid,
        hover=(STATE.hover_kind == "mb_toggle_grid"), size=10,
    )
    rx -= grid_w + 10.0 * u

    sel_cnt = len(STATE.selected_paths)
    if sel_cnt > 1:
        cnt_txt = f"{sel_cnt} sel  |  {len(STATE.filtered_items)} / {len(STATE.all_items)}"
    else:
        cnt_txt = f"{len(STATE.filtered_items)} / {len(STATE.all_items)} items"
    ui.text(rx, ty0, ty1, cnt_txt, THEME["TEXT_DIM"], size=11 * u, align="RIGHT")

    # Bottom Footer
    ui.rect(0, 0, W, foot_h, THEME["BG_DARK"])
    ui.line(((0, foot_h), (W, foot_h)), THEME["LINE"])
    ui.hit(0, 0, W, foot_h, "block")

    tips = "LMB: Preview / Rate   |   RMB: No-Star (Hide)   |   0-5: Rate   |   Space: Play/Pause   |   Ctrl+Z: Undo"
    ui.text(10.0 * u, 0, foot_h, tips, THEME["TEXT_DIM"], size=10 * u, x1=W - 180.0 * u)

    backend = STATE.decoder.backend_name
    if backend == "Blender":
        bw = 104.0 * u
        ui.button(
            W - bw - 8.0 * u, 2.0 * u, W - 8.0 * u, foot_h - 2.0 * u,
            "Install OpenCV", kind="mb_install_cv2",
            hover=(STATE.hover_kind == "mb_install_cv2"), size=9,
        )
        ui.text(W - bw - 16.0 * u, 0, foot_h, f"Video: {backend}", THEME["TEXT_DIM"], size=10 * u, align="RIGHT")
    else:
        ui.text(W - 10.0 * u, 0, foot_h, f"Video: {backend}", THEME["TEXT_DIM"], size=10 * u, align="RIGHT")

    if STATE.export_progress is not None:
        prog = STATE.export_progress
        p_tot = max(1, int(prog.get("total", 1)))
        p_cur = max(0, min(p_tot, int(prog.get("current", 0))))
        p_frac = p_cur / p_tot
        p_pct = int(round(p_frac * 100.0))
        pw = min(max(180.0 * u, W - 40.0 * u), 420.0 * u)
        px0 = (W - pw) * 0.5
        px1 = px0 + pw
        py0 = foot_h + 8.0 * u
        py1 = py0 + 36.0 * u
        ui.rrect(px0, py0, px1, py1, THEME["BG_DARK"], r=6.0 * u, outline=THEME["ACCENT"])
        lbl = str(prog.get("label") or "Exporting")
        det = str(prog.get("detail") or f"{p_cur} / {p_tot}")
        ui.text(px0 + 10.0 * u, py1 - 18.0 * u, py1 - 2.0 * u, f"{lbl}: {det} ({p_pct}%)", THEME["TEXT_HI"], size=10 * u, x1=px1 - 10.0 * u)
        tx0, ty0, tx1, ty1 = px0 + 10.0 * u, py0 + 6.0 * u, px1 - 10.0 * u, py0 + 13.0 * u
        ui.rrect(tx0, ty0, tx1, ty1, THEME["BG"], r=3.0 * u)
        if p_frac > 0.0:
            fw = max(6.0 * u, (tx1 - tx0) * p_frac)
            ui.rrect(tx0, ty0, min(tx1, tx0 + fw), ty1, THEME["ACCENT"], r=3.0 * u)

    ui.flush()


# ---------------------------------------------------------------------------
# Operators (Mouse, Wheel, Keyboard, Actions)
# ---------------------------------------------------------------------------

class DUMB_MB_OT_hover(bpy.types.Operator):
    bl_idname = "dumb_mb.hover"
    bl_label = "Media Browser Hover"
    bl_options = {"INTERNAL"}

    def invoke(self, context, event):
        if not is_ours(context) or not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}
        mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
        if mx < 0 or my < 0 or mx > context.region.width or my > context.region.height:
            return {"PASS_THROUGH"}

        STATE.mouse_x = mx
        STATE.mouse_y = my
        hit = find_hit(context.region, mx, my)

        old_hov_path = STATE.hover_path
        old_star = STATE.hover_star
        old_star_path = STATE.hover_star_path
        old_slot = STATE.hover_scrub_slot
        old_kind = STATE.hover_kind

        STATE.hover_path = ""
        STATE.hover_star = 0
        STATE.hover_star_path = ""
        STATE.hover_kind = ""

        if hit:
            kind, data, rect = hit
            if kind == "mb_filter_star":
                STATE.hover_kind = f"mb_filter_star:{data['stars']}"
            elif kind == "mb_annot_tool":
                STATE.hover_kind = f"mb_annot_tool:{data['tool']}"
            elif kind == "mb_annot_width":
                STATE.hover_kind = f"mb_annot_width:{data['idx']}"
            elif kind == "mb_annot_xform_handle":
                STATE.hover_kind = f"mb_annot_xform_handle:{data['handle']}"
            else:
                STATE.hover_kind = kind

            if kind == "mb_star":
                STATE.hover_path = data["path"]
                STATE.hover_star = data["stars"]
                STATE.hover_star_path = data["path"]
            elif kind == "mb_card":
                path = data["path"]
                STATE.hover_path = path
                item = next((it for it in STATE.filtered_items if it["path"] == path), None)
                if item and _item_is_playable(item):
                    x0, _, x1, _ = rect
                    t = _clamp01((mx - x0) / max(1.0, x1 - x0))
                    slot = min(SCRUB_SLOTS - 1, int(t * SCRUB_SLOTS))
                    STATE.hover_scrub_t = t
                    STATE.hover_scrub_slot = slot
                    if STATE.scrub_cache.get((path, slot)) is None:
                        cached = _find_disk_cache(STATE.folder, item, f"s{slot:02d}") if STATE.folder else None
                        if cached:
                            entry = _load_image_tex(cached, max_dim=THUMB_DECODE_DIM)
                            if entry is not None:
                                STATE.scrub_cache.put((path, slot), entry)
                        else:
                            now = time.monotonic()
                            if now - STATE.last_scrub_decode_t >= SCRUB_THROTTLE_SEC:
                                STATE.last_scrub_decode_t = now
                                save_path = _thumb_cache_path(STATE.folder, item, f"s{slot:02d}", ".jpg") if STATE.folder else None
                                if item["is_video"]:
                                    entry = STATE.decoder.decode_frame(path, t, max_dim=THUMB_DECODE_DIM, save_cache_path=save_path)
                                else:
                                    entry = _load_image_tex(_sequence_frame_path(item, t), max_dim=THUMB_DECODE_DIM, save_cache_path=save_path)
                                if entry is not None:
                                    STATE.scrub_cache.put((path, slot), entry)
                else:
                    STATE.hover_scrub_slot = -1
        else:
            STATE.hover_scrub_slot = -1

        def _cursor_for_hover(hk):
            if hk in ("mb_splitter", "mb_compare_wipe"):
                return "MOVE_X"
            if hk.startswith("mb_annot_xform_handle:"):
                hid = hk.split(":", 1)[1]
                if hid in ("L", "R"):
                    return "MOVE_X"
                if hid in ("T", "B"):
                    return "MOVE_Y"
                return "SCROLL_XY"
            if hk in ("mb_annot_xform_move", "mb_annot_xform_rotate"):
                return "SCROLL_XY"
            return "DEFAULT"

        new_cur = _cursor_for_hover(STATE.hover_kind)
        old_cur = _cursor_for_hover(old_kind)
        if new_cur != old_cur and not STATE.dragging_splitter and not STATE.dragging_compare:
            try:
                context.window.cursor_set(new_cur)
            except Exception:
                pass

        if (
            STATE.hover_path != old_hov_path
            or STATE.hover_star != old_star
            or STATE.hover_star_path != old_star_path
            or STATE.hover_scrub_slot != old_slot
            or STATE.hover_kind != old_kind
            or (STATE.annot_tool == "PEN" and STATE.is_in_preview(context.region, mx, my))
        ):
            context.region.tag_redraw()

        return {"PASS_THROUGH"}


_PREVIEW_HIT_KINDS = (
    "mb_preview_bg", "mb_preview_image", "mb_annot_canvas",
    "mb_annot_text", "mb_annot_stamp", "mb_annot_xform_move", "mb_annot_xform_handle",
    "mb_annot_xform_rotate", "mb_compare_wipe",
)


class DUMB_MB_OT_click(bpy.types.Operator):
    bl_idname = "dumb_mb.click"
    bl_label = "Media Browser Click"
    bl_options = {"INTERNAL"}

    _mode = ""
    _scrub_x0 = 0.0
    _scrub_x1 = 1.0

    @classmethod
    def poll(cls, context):
        return is_ours(context)

    def invoke(self, context, event):
        if not is_ours(context) or not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}
        mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
        if mx < 0 or my < 0 or mx > context.region.width or my > context.region.height:
            return {"PASS_THROUGH"}

        hit = find_hit(context.region, mx, my)

        # Middle-mouse drag -> Pan preview viewport OR scroll Explorer grid
        if event.type == "MIDDLEMOUSE":
            if STATE.is_in_preview(context.region, mx, my) or (hit and hit[0] in _PREVIEW_HIT_KINDS):
                self._mode = "PAN_VIEW"
                self._pan_start_x = mx
                self._pan_start_y = my
                self._pan_orig_x = STATE.view_pan_x
                self._pan_orig_y = STATE.view_pan_y
                self._pan_orig_zoom = STATE.view_zoom
                if STATE.view_zoom <= 0.0:
                    STATE.view_zoom = max(0.1, min(8.0, STATE.last_fit_scale))
                STATE.dragging_pan = True
                try:
                    context.window.cursor_modal_set("HAND")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            if STATE.is_in_grid(context.region, mx, my):
                self._mode = "SCROLL_GRID"
                self._pan_start_y = my
                self._sb_orig_scroll = STATE.scroll_y
                try:
                    context.window.cursor_modal_set("HAND")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            return {"PASS_THROUGH"}

        if not hit:
            return {"PASS_THROUGH"}

        kind, data, _ = hit
        if kind == "block":
            return {"RUNNING_MODAL"} if False else {"FINISHED"}

        wm = context.window_manager

        # Right-click on card or star -> No Star (0), immediately disappears;
        # Right-click on annotation timeline marker/handle -> drag annotation range
        if event.type == "RIGHTMOUSE":
            if kind in ("mb_annot_marker", "mb_annot_marker_start", "mb_annot_marker_end"):
                item, _af, _afps = STATE.get_active_preview_target()
                if not item and not data.get("item_name"):
                    return {"FINISHED"}
                STATE.preview_playing = False
                self._mode = "DRAG_ANNOT_RANGE"
                self._range_item_name = data.get("item_name") or item["name"]
                self._range_seg_start = int(data.get("seg_start", 0))
                self._range_seg_frames = max(1, int(data.get("seg_frames", STATE.preview_total_frames)))
                self._range_orig_start = int(data["start_frame"])
                self._range_orig_end = int(data["end_frame"])
                self._range_cur_start = self._range_orig_start
                self._range_cur_end = self._range_orig_end
                self._scrub_x0 = float(data["bar_x0"])
                self._scrub_x1 = float(data["bar_x1"])
                if kind == "mb_annot_marker_start":
                    self._range_edge = "START"
                elif kind == "mb_annot_marker_end":
                    self._range_edge = "END"
                else:
                    self._range_edge = "AUTO"
                try:
                    context.window.cursor_modal_set("MOVE_X")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            if kind in ("mb_card", "mb_star"):
                path = data["path"]
                item = next((it for it in STATE.filtered_items if it["path"] == path), None)
                if item:
                    STATE.set_rating(item["name"], 0, wm=wm)
                    _tag_redraw_all()
                    return {"FINISHED"}
            return {"PASS_THROUGH"}

        # Left-click actions
        if event.type == "LEFTMOUSE":
            if kind == "mb_card":
                item = next((it for it in STATE.filtered_items if it["path"] == data["path"]), None)
                if item:
                    STATE.select_item(item, extend_range=event.shift, toggle=event.ctrl)
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_star":
                item = next((it for it in STATE.filtered_items if it["path"] == data["path"]), None)
                if item:
                    STATE.set_rating(item["name"], data["stars"], wm=wm)
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_nostar":
                item = next((it for it in STATE.filtered_items if it["path"] == data["path"]), None)
                if item:
                    STATE.set_rating(item["name"], 0, wm=wm)
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_filter_star":
                wm.dumb_mb_min_rating = int(data["stars"])
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_media_type":
                wm.dumb_mb_media_type = data["media_type"]
                STATE.rebuild_filtered(wm=wm)
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_toggle_seq":
                wm.dumb_mb_collapse_seq = not bool(getattr(wm, "dumb_mb_collapse_seq", True))
                if STATE.folder:
                    STATE.scan_folder(STATE.folder)
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_thumb_size_slider":
                self._mode = "THUMB_SIZE"
                self._scrub_x0 = float(data["bar_x0"])
                self._scrub_x1 = float(data["bar_x1"])
                self._orig_thumb_size = int(getattr(wm, "dumb_mb_thumb_size", 190))
                t = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
                wm.dumb_mb_thumb_size = int(round(70 + t * 310))
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_starred_folders":
                try:
                    bpy.ops.wm.call_menu(name="DUMB_MB_MT_starred_folders")
                except Exception:
                    pass
                return {"FINISHED"}

            if kind == "mb_recent_folders":
                try:
                    bpy.ops.wm.call_menu(name="DUMB_MB_MT_recent_folders")
                except Exception:
                    pass
                return {"FINISHED"}

            if kind == "mb_refresh":
                bpy.ops.dumb_mb.refresh("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_sort_cycle":
                order = ["NAME", "DATE", "RATING"]
                nxt = order[(order.index(STATE.sort_mode) + 1) % len(order)]
                STATE.sort_mode = nxt
                STATE.rebuild_filtered(wm=wm)
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_copy_selects":
                bpy.ops.dumb_mb.copy_selects("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_delete_selected":
                bpy.ops.dumb_mb.delete_selected("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_open_selected":
                bpy.ops.dumb_mb.open_selected("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_add_vse":
                bpy.ops.dumb_mb.add_to_sequencer("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_pick_vse_scene":
                context.window_manager.popup_menu(_draw_vse_scene_menu, title="Target VSE Scene")
                return {"FINISHED"}

            if kind == "mb_pick_scale":
                context.window_manager.popup_menu(_draw_scale_menu, title="Preview Scale")
                return {"FINISHED"}

            if kind == "mb_save_mp4":
                bpy.ops.dumb_mb.save_as_mp4("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_export_pdf":
                bpy.ops.dumb_mb.export_pdf("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_save_stamped":
                bpy.ops.dumb_mb.save_stamped("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_undo":
                STATE.undo_rating(wm=wm)
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_toggle_preview":
                STATE.toggle_area_pane(getattr(context, "area", None), "PREVIEW")
                context.region.tag_redraw()
                return {"FINISHED"}

            if kind == "mb_toggle_grid":
                STATE.toggle_area_pane(getattr(context, "area", None), "GRID")
                context.region.tag_redraw()
                return {"FINISHED"}

            if kind == "mb_play_toggle":
                STATE.preview_playing = not STATE.preview_playing
                if STATE.preview_playing:
                    _ensure_playback_timer()
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_open_default":
                try:
                    p = os.path.normpath(data["path"])
                    if sys.platform == "win32":
                        os.startfile(p)
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", p])
                    else:
                        subprocess.Popen(["xdg-open", p])
                except Exception as e:
                    self.report({"WARNING"}, f"Could not open file: {e}")
                return {"FINISHED"}

            if kind == "mb_reveal":
                try:
                    if sys.platform == "win32":
                        subprocess.Popen(["explorer", "/select,", os.path.normpath(data["path"])])
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", "-R", data["path"]])
                    else:
                        subprocess.Popen(["xdg-open", os.path.dirname(data["path"])])
                except Exception:
                    pass
                return {"FINISHED"}

            if kind == "mb_editor_type":
                context.window_manager.popup_menu(_draw_editor_type_menu, title="Editor Type")
                return {"FINISHED"}

            if kind == "mb_choose_folder":
                bpy.ops.dumb_mb.choose_folder("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_star_folder":
                bpy.ops.dumb_mb.toggle_star_folder("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_install_cv2":
                bpy.ops.dumb_mb.install_opencv("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_splitter":
                self._mode = "SPLITTER"
                STATE.dragging_splitter = True
                try:
                    context.window.cursor_modal_set("MOVE_X")
                except Exception:
                    pass
                context.region.tag_redraw()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_grid_scrollbar":
                ty0_sb = float(data["track_y0"])
                ty1_sb = float(data["track_y1"])
                th_h = float(data["thumb_h"])
                th_y0 = float(data["th_y0"])
                th_y1 = float(data["th_y1"])
                travel = max(1.0, (ty1_sb - ty0_sb) - th_h)
                if my < th_y0 or my > th_y1:
                    STATE.scroll_y = _clamp01((ty1_sb - my - th_h * 0.5) / travel) * STATE.max_scroll
                self._mode = "SCROLLBAR"
                self._sb_grab_y = my
                self._sb_orig_scroll = STATE.scroll_y
                self._sb_travel = travel
                STATE.dragging_scrollbar = True
                try:
                    context.window.cursor_modal_set("MOVE_Y")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_preview_scrub":
                self._mode = "SCRUB"
                self._scrub_x0 = float(data["bar_x0"])
                self._scrub_x1 = float(data["bar_x1"])
                STATE.preview_playing = False
                self._update_scrub(mx)
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_toggle_compare":
                STATE.toggle_compare()
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_toggle_sequence":
                STATE.toggle_sequence()
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_compare_wipe":
                self._mode = "COMPARE_WIPE"
                self._scrub_x0 = float(data["bar_x0"])
                self._scrub_x1 = float(data["bar_x1"])
                STATE.dragging_compare = True
                STATE.compare_split = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
                try:
                    context.window.cursor_modal_set("MOVE_X")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_preview_image":
                self._mode = "IMG_SCRUB"
                self._scrub_x0 = float(data["bar_x0"])
                self._scrub_x1 = float(data["bar_x1"])
                STATE.preview_playing = False
                self._update_scrub(mx)
                try:
                    context.window.cursor_modal_set("MOVE_X")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_tool":
                STATE.annot_tool = data["tool"]
                STATE.editing_text_id = ""
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_color":
                idx = int(data["idx"])
                STATE.annot_color_idx = idx
                STATE.annot_color = list(ANNOT_COLORS[idx % len(ANNOT_COLORS)][1])
                if STATE.selected_annot_ids or STATE.selected_text_id:
                    item, f_idx, _ = STATE.get_active_preview_target()
                    if item:
                        STATE.recolor_selected_annots(item["name"], f_idx, STATE.annot_color)
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_pen_settings":
                bpy.ops.dumb_mb.pen_settings("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_annot_width":
                STATE.annot_width = float(data["width"])
                STATE.annot_text_size = float(data["text_size"])
                if STATE.selected_annot_ids or STATE.selected_text_id:
                    item, f_idx, _ = STATE.get_active_preview_target()
                    if item:
                        STATE.resize_selected_annots(
                            item["name"], f_idx,
                            STATE.annot_width, STATE.annot_text_size,
                        )
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_undo":
                item, f_idx, _ = STATE.get_active_preview_target()
                if item and STATE.undo_frame_annot(item["name"], f_idx):
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_clear":
                item, f_idx, _ = STATE.get_active_preview_target()
                if item and STATE.clear_frame_annot(item["name"], f_idx):
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_del":
                item, f_idx, _ = STATE.get_active_preview_target()
                if item:
                    changed = False
                    if STATE.selected_annot_ids:
                        changed = STATE.delete_selected_annots(item["name"], f_idx)
                    elif STATE.selected_text_id:
                        changed = STATE.delete_text(item["name"], f_idx, STATE.selected_text_id)
                    if changed:
                        _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_clear_all":
                bpy.ops.dumb_mb.clear_media_annots("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_annot_copy_to_sel":
                bpy.ops.dumb_mb.copy_annots_to_selected("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind in ("mb_annot_marker", "mb_annot_marker_start", "mb_annot_marker_end"):
                STATE.preview_playing = False
                fc = max(1, STATE.preview_total_frames)
                mf = max(0, min(fc - 1, int(data["frame"])))
                STATE.preview_frame = mf
                STATE.preview_norm_t = (mf / (fc - 1)) if fc > 1 else 0.0
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                if item:
                    STATE.load_preview_texture(item)
                _ensure_prefetch_timer()
                _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_xform_rotate":
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if not item or not fdata or not STATE.selected_annot_ids:
                    return {"FINISHED"}
                STATE.preview_playing = False
                bx0, by0, bx1, by1 = float(data["bx0"]), float(data["by0"]), float(data["bx1"]), float(data["by1"])
                cx, cy = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5
                self._mode = "XFORM_ROTATE"
                self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                self._img_x0 = float(data["img_x0"])
                self._img_y0 = float(data["img_y0"])
                self._img_w = max(1.0, float(data["img_w"]))
                self._img_h = max(1.0, float(data["img_h"]))
                self._xform_cx, self._xform_cy = cx, cy
                self._xform_start_ang = math.atan2(my - cy, mx - cx)
                try:
                    context.window.cursor_modal_set("SCROLL_XY")
                except Exception:
                    pass
                context.region.tag_redraw()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_xform_handle":
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if not item or not fdata or not STATE.selected_annot_ids:
                    return {"FINISHED"}
                STATE.preview_playing = False
                h_id = data["handle"]
                bx0, by0, bx1, by1 = float(data["bx0"]), float(data["by0"]), float(data["bx1"]), float(data["by1"])
                ix0_c, iy0_c = float(data["img_x0"]), float(data["img_y0"])
                iw_c, ih_c = max(1.0, float(data["img_w"])), max(1.0, float(data["img_h"]))
                ax = bx1 if "L" in h_id else (bx0 if "R" in h_id else (bx0 + bx1) * 0.5)
                ay = by0 if "T" in h_id else (by1 if "B" in h_id else (by0 + by1) * 0.5)
                self._mode = "XFORM_SCALE"
                self._xform_handle = h_id
                self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                self._img_x0, self._img_y0 = ix0_c, iy0_c
                self._img_w, self._img_h = iw_c, ih_c
                self._xform_ax, self._xform_ay = ax, ay
                self._xform_au = (ax - ix0_c) / iw_c
                self._xform_av = (ay - iy0_c) / ih_c
                self._xform_orig_w = max(1.0, bx1 - bx0)
                self._xform_orig_h = max(1.0, by1 - by0)
                self._xform_bx0, self._xform_by0 = bx0, by0
                self._xform_bx1, self._xform_by1 = bx1, by1
                context.region.tag_redraw()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_xform_move":
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if not item or not fdata:
                    return {"FINISHED"}
                ix0_c, iy0_c = float(data["img_x0"]), float(data["img_y0"])
                iw_c, ih_c = max(1.0, float(data["img_w"])), max(1.0, float(data["img_h"]))
                u_scale = float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
                if event.ctrl or event.shift:
                    obj_key = _pick_annot_at(fdata, mx, my, ix0_c, iy0_c, iw_c, ih_c, u_scale)
                    if obj_key is not None:
                        if event.ctrl:
                            if obj_key in STATE.selected_annot_ids:
                                STATE.selected_annot_ids.discard(obj_key)
                            else:
                                STATE.selected_annot_ids.add(obj_key)
                        else:
                            STATE.selected_annot_ids.add(obj_key)
                        _tag_redraw_all()
                    return {"FINISHED"}
                if not STATE.selected_annot_ids:
                    return {"FINISHED"}
                if len(STATE.selected_annot_ids) == 1:
                    only_k = next(iter(STATE.selected_annot_ids))
                    if only_k[0] == "stamp":
                        now = time.monotonic()
                        is_dbl = (STATE._last_text_click[1] == only_k[1]) and (now - STATE._last_text_click[0] < 0.35)
                        STATE._last_text_click = (now, only_k[1])
                        if is_dbl:
                            self._mode = "OPEN_EDIT_STAMP"
                            context.window_manager.modal_handler_add(self)
                            return {"RUNNING_MODAL"}
                STATE.preview_playing = False
                self._mode = "XFORM_MOVE"
                self._drag_start_x = mx
                self._drag_start_y = my
                self._img_w, self._img_h = iw_c, ih_c
                self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                try:
                    context.window.cursor_modal_set("SCROLL_XY")
                except Exception:
                    pass
                context.region.tag_redraw()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_stamp_add":
                bpy.ops.dumb_mb.add_stamp("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_annot_edit_stamp":
                bpy.ops.dumb_mb.edit_stamp("INVOKE_DEFAULT")
                return {"FINISHED"}

            if kind == "mb_annot_stamp_blend":
                _it, _fd, stmp = _get_active_stamp_ref()
                if stmp is not None:
                    order = [m[0] for m in STAMP_BLEND_MODES]
                    cur_b = str(stmp.get("blend", "NORMAL")).upper()
                    nxt_b = order[(order.index(cur_b) + 1) % len(order)] if cur_b in order else "NORMAL"
                    stmp["blend"] = nxt_b
                    STATE.sync_stamp_to_selected(stmp, sync_fields=False)
                    _tag_redraw_all()
                return {"FINISHED"}

            if kind == "mb_annot_stamp_preset":
                bpy.ops.dumb_mb.stamp_preset_pos(
                    "EXEC_DEFAULT",
                    pos_id=data["pos_id"],
                    scale=float(data["scale"]),
                )
                return {"FINISHED"}

            if kind == "mb_annot_recent_stamps":
                context.window_manager.popup_menu(_draw_recent_stamps_menu, title="Recent Stamps")
                return {"FINISHED"}

            if kind == "mb_annot_stamp_menu":
                context.window_manager.popup_menu(_draw_stamp_menu, title="Stamps")
                return {"FINISHED"}

            if kind == "mb_annot_stamp":
                stid = data["stid"]
                obj_key = ("stamp", stid)
                now = time.monotonic()
                is_dbl = (STATE._last_text_click[1] == stid) and (now - STATE._last_text_click[0] < 0.35)
                STATE._last_text_click = (now, stid)
                if is_dbl:
                    STATE.annot_tool = "SELECT"
                    STATE.selected_annot_ids = {obj_key}
                    self._mode = "OPEN_EDIT_STAMP"
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
                if event.ctrl:
                    if obj_key in STATE.selected_annot_ids:
                        STATE.selected_annot_ids.discard(obj_key)
                    else:
                        STATE.selected_annot_ids.add(obj_key)
                    _tag_redraw_all()
                    return {"FINISHED"}
                if event.shift:
                    STATE.selected_annot_ids.add(obj_key)
                    _tag_redraw_all()
                    return {"FINISHED"}
                STATE.annot_tool = "SELECT"
                if obj_key not in STATE.selected_annot_ids:
                    STATE.selected_annot_ids = {obj_key}
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if not fdata:
                    return {"FINISHED"}
                STATE.preview_playing = False
                self._mode = "XFORM_MOVE"
                self._drag_start_x = mx
                self._drag_start_y = my
                self._img_w = max(1.0, float(data["img_w"]))
                self._img_h = max(1.0, float(data["img_h"]))
                self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                try:
                    context.window.cursor_modal_set("SCROLL_XY")
                except Exception:
                    pass
                _tag_redraw_all()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_text":
                tid = data["tid"]
                STATE.selected_text_id = tid
                now = time.monotonic()
                is_dbl = (STATE._last_text_click[1] == tid) and (now - STATE._last_text_click[0] < 0.35)
                STATE._last_text_click = (now, tid)
                if is_dbl or STATE.annot_tool == "TEXT":
                    item, f_idx, _ = STATE.get_active_preview_target()
                    fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                    tobj = next((t for t in (fdata.get("texts", []) if fdata else []) if t.get("id") == tid), None)
                    if tobj is not None:
                        STATE.editing_text_id = tid
                        STATE.edit_cursor = len(tobj.get("text", ""))
                        context.region.tag_redraw()
                        bpy.ops.dumb_mb.type_text("INVOKE_DEFAULT")
                    return {"FINISHED"}
                if STATE.annot_tool == "SELECT":
                    obj_key = ("text", tid)
                    if event.ctrl:
                        if obj_key in STATE.selected_annot_ids:
                            STATE.selected_annot_ids.discard(obj_key)
                        else:
                            STATE.selected_annot_ids.add(obj_key)
                        _tag_redraw_all()
                        return {"FINISHED"}
                    if event.shift:
                        STATE.selected_annot_ids.add(obj_key)
                        _tag_redraw_all()
                        return {"FINISHED"}
                    if obj_key not in STATE.selected_annot_ids:
                        STATE.selected_annot_ids = {obj_key}
                    item, f_idx, _ = STATE.get_active_preview_target()
                    fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                    if not fdata:
                        return {"FINISHED"}
                    STATE.preview_playing = False
                    self._mode = "XFORM_MOVE"
                    self._drag_start_x = mx
                    self._drag_start_y = my
                    self._img_w = max(1.0, float(data["img_w"]))
                    self._img_h = max(1.0, float(data["img_h"]))
                    self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                    try:
                        context.window.cursor_modal_set("SCROLL_XY")
                    except Exception:
                        pass
                    _tag_redraw_all()
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
                self._mode = "DRAG_TEXT"
                self._drag_tid = tid
                self._img_x0 = float(data["img_x0"])
                self._img_y0 = float(data["img_y0"])
                self._img_w = max(1.0, float(data["img_w"]))
                self._img_h = max(1.0, float(data["img_h"]))
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                tobj = next((t for t in (fdata.get("texts", []) if fdata else []) if t.get("id") == tid), None)
                self._text_off_u = float(tobj["u"]) - (mx - self._img_x0) / self._img_w if tobj else 0.0
                self._text_off_v = float(tobj["v"]) - (my - self._img_y0) / self._img_h if tobj else 0.0
                context.region.tag_redraw()
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}

            if kind == "mb_annot_canvas":
                item, f_idx, f_fps = STATE.get_active_preview_target()
                if not item:
                    return {"FINISHED"}
                STATE.preview_playing = False
                ix0_c = float(data["img_x0"])
                iy0_c = float(data["img_y0"])
                iw_c = max(1.0, float(data["img_w"]))
                ih_c = max(1.0, float(data["img_h"]))
                u_pt = _clamp01((mx - ix0_c) / iw_c)
                v_pt = _clamp01((my - iy0_c) / ih_c)
                if STATE.annot_tool == "SELECT":
                    fdata = STATE.get_frame_annot(item["name"], f_idx, create=False)
                    u_scale = float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
                    obj_key = _pick_annot_at(fdata, mx, my, ix0_c, iy0_c, iw_c, ih_c, u_scale)
                    if obj_key is not None:
                        if event.ctrl:
                            if obj_key in STATE.selected_annot_ids:
                                STATE.selected_annot_ids.discard(obj_key)
                            else:
                                STATE.selected_annot_ids.add(obj_key)
                            _tag_redraw_all()
                            return {"FINISHED"}
                        if event.shift:
                            STATE.selected_annot_ids.add(obj_key)
                            _tag_redraw_all()
                            return {"FINISHED"}
                        if obj_key not in STATE.selected_annot_ids:
                            STATE.selected_annot_ids = {obj_key}
                        self._mode = "XFORM_MOVE"
                        self._drag_start_x = mx
                        self._drag_start_y = my
                        self._img_w = iw_c
                        self._img_h = ih_c
                        self._xform_snap = _snapshot_selected_annots(fdata, STATE.selected_annot_ids)
                        try:
                            context.window.cursor_modal_set("SCROLL_XY")
                        except Exception:
                            pass
                        _tag_redraw_all()
                        context.window_manager.modal_handler_add(self)
                        return {"RUNNING_MODAL"}
                    self._mode = "MARQUEE_SELECT"
                    self._marquee_orig_sel = set(STATE.selected_annot_ids)
                    self._marquee_mode = "TOGGLE" if event.ctrl else ("ADD" if event.shift else "REPLACE")
                    if self._marquee_mode == "REPLACE":
                        STATE.selected_annot_ids.clear()
                    self._drag_start_x = mx
                    self._drag_start_y = my
                    self._img_x0, self._img_y0 = ix0_c, iy0_c
                    self._img_w, self._img_h = iw_c, ih_c
                    STATE.annot_marquee = (mx, my, mx, my)
                    _tag_redraw_all()
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}
                if STATE.annot_tool == "TEXT":
                    tobj = STATE.add_text(item["name"], f_idx, f_fps, u_pt, v_pt, text="")
                    STATE.selected_text_id = tobj["id"]
                    STATE.editing_text_id = tobj["id"]
                    STATE.edit_cursor = 0
                    context.region.tag_redraw()
                    bpy.ops.dumb_mb.type_text("INVOKE_DEFAULT")
                    return {"FINISHED"}
                if STATE.annot_tool in ("PEN", "ARROW", "RECT"):
                    col = list(STATE.annot_color)
                    STATE.active_stroke = {
                        "type": STATE.annot_tool,
                        "color": col,
                        "width": STATE.annot_width,
                        "pts": [[u_pt, v_pt]],
                    }
                    self._mode = "DRAW_STROKE"
                    self._img_x0 = ix0_c
                    self._img_y0 = iy0_c
                    self._img_w = iw_c
                    self._img_h = ih_c
                    context.region.tag_redraw()
                    context.window_manager.modal_handler_add(self)
                    return {"RUNNING_MODAL"}

        return {"PASS_THROUGH"}

    def _update_scrub(self, mx):
        t = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
        STATE.preview_norm_t = t
        STATE.preview_frame = int(round(t * max(0, STATE.preview_total_frames - 1)))
        item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
        if item:
            STATE.load_preview_texture(item)

    def modal(self, context, event):
        if event.type == "MOUSEMOVE":
            mx = float(event.mouse_region_x)
            if self._mode == "SPLITTER" and context.region:
                STATE.splitter_ratio = max(0.15, min(0.88, mx / max(1.0, context.region.width)))
                context.region.tag_redraw()
            elif self._mode == "SCRUB":
                self._update_scrub(mx)
                _tag_redraw_all()
            elif self._mode == "COMPARE_WIPE":
                STATE.compare_split = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
                _tag_redraw_all()
            elif self._mode == "IMG_SCRUB":
                self._update_scrub(mx)
                _tag_redraw_all()
            elif self._mode == "THUMB_SIZE":
                t = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
                context.window_manager.dumb_mb_thumb_size = int(round(70 + t * 310))
                _tag_redraw_all()
            elif self._mode == "DRAG_ANNOT_RANGE":
                t = _clamp01((mx - self._scrub_x0) / max(1.0, self._scrub_x1 - self._scrub_x0))
                fc = max(1, STATE.preview_total_frames)
                global_f = max(0, min(fc - 1, int(round(t * (fc - 1)))))
                seg_start = getattr(self, "_range_seg_start", 0)
                seg_frames = max(1, getattr(self, "_range_seg_frames", fc))
                target_f = max(0, min(seg_frames - 1, global_f - seg_start))
                if self._range_edge == "START":
                    new_s = min(target_f, self._range_orig_end)
                    new_e = self._range_orig_end
                elif self._range_edge == "END":
                    new_s = self._range_orig_start
                    new_e = max(target_f, self._range_orig_start)
                else:
                    if target_f >= self._range_orig_start:
                        new_s, new_e = self._range_orig_start, target_f
                    else:
                        new_s, new_e = target_f, self._range_orig_start
                if (new_s, new_e) != (self._range_cur_start, self._range_cur_end):
                    STATE.set_annot_range(
                        self._range_item_name, self._range_cur_start, new_s, new_e, save=False,
                    )
                    self._range_cur_start, self._range_cur_end = new_s, new_e
                    _tag_redraw_all()
            elif self._mode == "DRAW_STROKE" and STATE.active_stroke is not None:
                my = float(event.mouse_region_y)
                u_pt = _clamp01((mx - self._img_x0) / self._img_w)
                v_pt = _clamp01((my - self._img_y0) / self._img_h)
                pts = STATE.active_stroke["pts"]
                if STATE.annot_tool == "PEN":
                    if not pts or math.hypot(u_pt - pts[-1][0], v_pt - pts[-1][1]) > 0.003:
                        pts.append([u_pt, v_pt])
                else:
                    if len(pts) < 2:
                        pts.append([u_pt, v_pt])
                    else:
                        pts[1] = [u_pt, v_pt]
                _tag_redraw_all()
            elif self._mode == "PAN_VIEW":
                my = float(event.mouse_region_y)
                STATE.view_pan_x = self._pan_orig_x + (mx - self._pan_start_x)
                STATE.view_pan_y = self._pan_orig_y + (my - self._pan_start_y)
                _tag_redraw_all()
            elif self._mode == "SCROLL_GRID":
                my = float(event.mouse_region_y)
                STATE.scroll_y = max(0.0, min(STATE.max_scroll, self._sb_orig_scroll + (my - self._pan_start_y)))
                _tag_redraw_all()
            elif self._mode == "SCROLLBAR":
                my = float(event.mouse_region_y)
                delta_y = my - self._sb_grab_y
                STATE.scroll_y = max(0.0, min(STATE.max_scroll, self._sb_orig_scroll - delta_y * (STATE.max_scroll / max(1.0, self._sb_travel))))
                _tag_redraw_all()
            elif self._mode == "XFORM_MOVE":
                my = float(event.mouse_region_y)
                du = (mx - self._drag_start_x) / self._img_w
                dv = (my - self._drag_start_y) / self._img_h
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if fdata:
                    s_map = self._xform_snap.get("strokes", {})
                    for st in fdata.get("strokes", ()):
                        sid = st.get("id", "")
                        if sid in s_map:
                            st["pts"] = [[p[0] + du, p[1] + dv] for p in s_map[sid]["pts"]]
                    t_map = self._xform_snap.get("texts", {})
                    for tobj in fdata.get("texts", ()):
                        tid = tobj.get("id", "")
                        if tid in t_map:
                            u0, v0, _sz0 = t_map[tid]
                            tobj["u"] = max(0.01, min(0.99, u0 + du))
                            tobj["v"] = max(0.01, min(0.99, v0 + dv))
                    st_map = self._xform_snap.get("stamps", {})
                    for stmp in fdata.get("stamps", ()):
                        stid = stmp.get("id", "")
                        if stid in st_map:
                            u0, v0, _sc0, _rot0 = st_map[stid]
                            stmp["u"] = max(0.01, min(0.99, u0 + du))
                            stmp["v"] = max(0.01, min(0.99, v0 + dv))
                _tag_redraw_all()
            elif self._mode == "XFORM_SCALE":
                my = float(event.mouse_region_y)
                h_id = self._xform_handle
                sx = 1.0
                sy = 1.0
                if "L" in h_id:
                    sx = (self._xform_ax - mx) / self._xform_orig_w
                elif "R" in h_id:
                    sx = (mx - self._xform_ax) / self._xform_orig_w
                if "T" in h_id:
                    sy = (my - self._xform_ay) / self._xform_orig_h
                elif "B" in h_id:
                    sy = (self._xform_ay - my) / self._xform_orig_h
                if event.shift and (("L" in h_id or "R" in h_id) and ("T" in h_id or "B" in h_id)):
                    uni = sx if abs(sx - 1.0) >= abs(sy - 1.0) else sy
                    sx = math.copysign(max(0.05, abs(uni)), sx if sx != 0.0 else 1.0)
                    sy = math.copysign(max(0.05, abs(uni)), sy if sy != 0.0 else 1.0)
                else:
                    if "L" in h_id or "R" in h_id:
                        sx = math.copysign(max(0.05, abs(sx)), sx if sx != 0.0 else 1.0)
                    if "T" in h_id or "B" in h_id:
                        sy = math.copysign(max(0.05, abs(sy)), sy if sy != 0.0 else 1.0)
                au, av = self._xform_au, self._xform_av
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if fdata:
                    s_map = self._xform_snap.get("strokes", {})
                    for st in fdata.get("strokes", ()):
                        sid = st.get("id", "")
                        if sid in s_map:
                            st["pts"] = [[au + (p[0] - au) * sx, av + (p[1] - av) * sy] for p in s_map[sid]["pts"]]
                    t_map = self._xform_snap.get("texts", {})
                    t_scale = (abs(sx) + abs(sy)) * 0.5
                    for tobj in fdata.get("texts", ()):
                        tid = tobj.get("id", "")
                        if tid in t_map:
                            u0, v0, sz0 = t_map[tid]
                            tobj["u"] = max(0.01, min(0.99, au + (u0 - au) * sx))
                            tobj["v"] = max(0.01, min(0.99, av + (v0 - av) * sy))
                            tobj["size"] = max(8.0, min(96.0, sz0 * t_scale))
                    st_map = self._xform_snap.get("stamps", {})
                    for stmp in fdata.get("stamps", ()):
                        stid = stmp.get("id", "")
                        if stid in st_map:
                            u0, v0, sc0, _rot0 = st_map[stid]
                            stmp["u"] = max(0.01, min(0.99, au + (u0 - au) * sx))
                            stmp["v"] = max(0.01, min(0.99, av + (v0 - av) * sy))
                            stmp["scale"] = max(0.03, min(1.5, sc0 * t_scale))
                _tag_redraw_all()
            elif self._mode == "XFORM_ROTATE":
                my = float(event.mouse_region_y)
                ang = math.atan2(my - self._xform_cy, mx - self._xform_cx) - self._xform_start_ang
                if event.ctrl:
                    step = math.radians(15.0)
                    ang = round(ang / step) * step
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                _apply_rotate_snapshot(
                    fdata, self._xform_snap,
                    self._xform_cx, self._xform_cy,
                    self._img_x0, self._img_y0, self._img_w, self._img_h, ang,
                )
                _tag_redraw_all()
            elif self._mode == "MARQUEE_SELECT":
                my = float(event.mouse_region_y)
                STATE.annot_marquee = (self._drag_start_x, self._drag_start_y, mx, my)
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                u_scale = float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
                hits = _annots_in_rect(
                    fdata, self._drag_start_x, self._drag_start_y, mx, my,
                    self._img_x0, self._img_y0, self._img_w, self._img_h, u_scale,
                )
                if self._marquee_mode == "ADD":
                    STATE.selected_annot_ids = set(self._marquee_orig_sel) | hits
                elif self._marquee_mode == "TOGGLE":
                    STATE.selected_annot_ids = set(self._marquee_orig_sel) ^ hits
                else:
                    STATE.selected_annot_ids = hits
                _tag_redraw_all()
            elif self._mode == "DRAG_TEXT":
                my = float(event.mouse_region_y)
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                tobj = next((t for t in (fdata.get("texts", []) if fdata else []) if t.get("id") == self._drag_tid), None)
                if tobj is not None:
                    tobj["u"] = max(0.02, min(0.98, (mx - self._img_x0) / self._img_w + self._text_off_u))
                    tobj["v"] = max(0.02, min(0.98, (my - self._img_y0) / self._img_h + self._text_off_v))
                _tag_redraw_all()
            return {"RUNNING_MODAL"}
        if event.type == "MIDDLEMOUSE" and event.value == "RELEASE" and self._mode in ("PAN_VIEW", "SCROLL_GRID"):
            STATE.dragging_pan = False
            try:
                context.window.cursor_modal_restore()
            except Exception:
                pass
            _tag_redraw_all()
            return {"FINISHED"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            if self._mode == "SCROLLBAR":
                STATE.dragging_scrollbar = False
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            elif self._mode == "DRAW_STROKE":
                st = STATE.active_stroke
                STATE.active_stroke = None
                item, f_idx, f_fps = STATE.get_active_preview_target()
                if st is not None and item is not None:
                    if st["type"] == "PEN" or len(st["pts"]) >= 2:
                        STATE.add_stroke(item["name"], f_idx, f_fps, st)
                _tag_redraw_all()
            elif self._mode in ("XFORM_MOVE", "XFORM_SCALE", "XFORM_ROTATE"):
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                if fdata:
                    for stmp in fdata.get("stamps", ()):
                        if ("stamp", stmp.get("id", "")) in STATE.selected_annot_ids:
                            STATE.sync_stamp_to_selected(stmp, sync_fields=False)
                STATE.save_annotations()
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            elif self._mode == "XFORM_ROTATE":
                my = float(event.mouse_region_y)
                ang = math.atan2(my - self._xform_cy, mx - self._xform_cx) - self._xform_start_ang
                if event.ctrl:
                    step = math.radians(15.0)
                    ang = round(ang / step) * step
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                fdata = STATE.get_frame_annot(item["name"], STATE.preview_frame, create=False) if item else None
                _apply_rotate_snapshot(
                    fdata, self._xform_snap,
                    self._xform_cx, self._xform_cy,
                    self._img_x0, self._img_y0, self._img_w, self._img_h, ang,
                )
                _tag_redraw_all()
            elif self._mode == "MARQUEE_SELECT":
                STATE.annot_marquee = None
                _tag_redraw_all()
            elif self._mode == "DRAG_TEXT":
                STATE.save_annotations()
                _tag_redraw_all()
            elif self._mode == "OPEN_EDIT_STAMP":
                bpy.ops.dumb_mb.edit_stamp("INVOKE_DEFAULT")
                return {"FINISHED"}
            elif self._mode in ("SPLITTER", "IMG_SCRUB", "COMPARE_WIPE"):
                if self._mode == "SPLITTER":
                    STATE.dragging_splitter = False
                elif self._mode == "COMPARE_WIPE":
                    STATE.dragging_compare = False
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            if self._mode in ("SCRUB", "IMG_SCRUB"):
                _ensure_prefetch_timer()
            return {"FINISHED"}
        if self._mode == "DRAG_ANNOT_RANGE" and event.type == "RIGHTMOUSE" and event.value == "RELEASE":
            STATE.save_annotations()
            try:
                context.window.cursor_modal_restore()
            except Exception:
                pass
            _tag_redraw_all()
            return {"FINISHED"}
        if event.type in {"RIGHTMOUSE", "ESC"}:
            if self._mode == "DRAG_ANNOT_RANGE":
                STATE.set_annot_range(
                    self._range_item_name, self._range_cur_start,
                    self._range_orig_start, self._range_orig_end, save=False,
                )
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
                return {"CANCELLED"}
            if self._mode == "DRAW_STROKE":
                STATE.active_stroke = None
                if context.region:
                    context.region.tag_redraw()
            elif self._mode in ("XFORM_MOVE", "XFORM_SCALE", "XFORM_ROTATE"):
                item, f_idx, _ = STATE.get_active_preview_target()
                fdata = STATE.get_frame_annot(item["name"], f_idx, create=False) if item else None
                _restore_selected_annots(fdata, getattr(self, "_xform_snap", None))
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            elif self._mode == "XFORM_ROTATE":
                my = float(event.mouse_region_y)
                ang = math.atan2(my - self._xform_cy, mx - self._xform_cx) - self._xform_start_ang
                if event.ctrl:
                    step = math.radians(15.0)
                    ang = round(ang / step) * step
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                fdata = STATE.get_frame_annot(item["name"], STATE.preview_frame, create=False) if item else None
                _apply_rotate_snapshot(
                    fdata, self._xform_snap,
                    self._xform_cx, self._xform_cy,
                    self._img_x0, self._img_y0, self._img_w, self._img_h, ang,
                )
                _tag_redraw_all()
            elif self._mode == "MARQUEE_SELECT":
                STATE.selected_annot_ids = set(getattr(self, "_marquee_orig_sel", set()))
                STATE.annot_marquee = None
                _tag_redraw_all()
            elif self._mode in ("SCROLL_GRID", "SCROLLBAR"):
                STATE.scroll_y = self._sb_orig_scroll
                STATE.dragging_scrollbar = False
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            elif self._mode == "THUMB_SIZE":
                if hasattr(self, "_orig_thumb_size"):
                    context.window_manager.dumb_mb_thumb_size = self._orig_thumb_size
                _tag_redraw_all()
            elif self._mode == "PAN_VIEW":
                STATE.view_pan_x = self._pan_orig_x
                STATE.view_pan_y = self._pan_orig_y
                STATE.view_zoom = getattr(self, "_pan_orig_zoom", STATE.view_zoom)
                STATE.dragging_pan = False
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                _tag_redraw_all()
            elif self._mode in ("SPLITTER", "IMG_SCRUB", "COMPARE_WIPE"):
                if self._mode == "SPLITTER":
                    STATE.dragging_splitter = False
                elif self._mode == "COMPARE_WIPE":
                    STATE.dragging_compare = False
                try:
                    context.window.cursor_modal_restore()
                except Exception:
                    pass
                if context.region:
                    context.region.tag_redraw()
            return {"CANCELLED"}
        return {"RUNNING_MODAL"}


class DUMB_MB_OT_wheel(bpy.types.Operator):
    bl_idname = "dumb_mb.wheel"
    bl_label = "Media Browser Wheel"
    bl_options = {"INTERNAL"}

    direction: bpy.props.IntProperty(default=1)

    @classmethod
    def poll(cls, context):
        return is_ours(context)

    def invoke(self, context, event):
        if not is_ours(context) or not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}
        mx, my = float(event.mouse_region_x), float(event.mouse_region_y)
        if mx < 0 or my < 0 or mx > context.region.width or my > context.region.height:
            return {"PASS_THROUGH"}

        hit = find_hit(context.region, mx, my)
        if STATE.is_in_preview(context.region, mx, my) or (hit and hit[0] in _PREVIEW_HIT_KINDS):
            cur_scale = STATE.last_fit_scale if STATE.view_zoom <= 0.0 else STATE.view_zoom
            factor = 1.25 if self.direction > 0 else (1.0 / 1.25)
            new_scale = max(0.1, min(8.0, cur_scale * factor))
            ratio = new_scale / max(1e-6, cur_scale)
            STATE.view_pan_x *= ratio
            STATE.view_pan_y *= ratio
            STATE.view_zoom = new_scale
            _tag_redraw_all()
            return {"FINISHED"}

        wm = context.window_manager
        if event.ctrl:
            step = 15 if self.direction > 0 else -15
            wm.dumb_mb_thumb_size = max(110, min(360, wm.dumb_mb_thumb_size + step))
            _tag_redraw_all()
            return {"FINISHED"}

        show_grid, _ = STATE.get_area_panes(getattr(context, "area", None))
        if not show_grid:
            return {"PASS_THROUGH"}

        scroll_step = 48.0 * float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
        delta = -scroll_step if self.direction > 0 else scroll_step
        STATE.scroll_y = max(0.0, min(STATE.max_scroll, STATE.scroll_y + delta))
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_key(bpy.types.Operator):
    bl_idname = "dumb_mb.key"
    bl_label = "Media Browser Shortcut"
    bl_options = {"INTERNAL"}

    action: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return is_ours(context)

    def invoke(self, context, event):
        if not is_ours(context):
            return {"PASS_THROUGH"}

        wm = context.window_manager
        act = self.action

        if act == "NOOP":
            return {"FINISHED"}

        if act in {"PREV_MARKER", "NEXT_MARKER"}:
            if STATE.get_compare_pair() is not None:
                return {"FINISHED"}
            segs = STATE.get_sequence_segments()
            if segs is not None:
                markers = sorted({
                    seg["start"] + mf
                    for seg in segs
                    for mf in STATE.get_annotated_frames(seg["item"]["name"])
                })
                item = segs[0]["item"]
            else:
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                if not item:
                    return {"FINISHED"}
                markers = STATE.get_annotated_frames(item["name"])
            if not markers:
                return {"FINISHED"}
            cur = STATE.preview_frame
            if act == "NEXT_MARKER":
                nxt = next((m for m in markers if m > cur), markers[0])
            else:
                nxt = next((m for m in reversed(markers) if m < cur), markers[-1])
            STATE.preview_playing = False
            fc = max(1, STATE.preview_total_frames)
            nxt = max(0, min(fc - 1, nxt))
            STATE.preview_frame = nxt
            STATE.preview_norm_t = (nxt / (fc - 1)) if fc > 1 else 0.0
            STATE.load_preview_texture(item)
            _ensure_prefetch_timer()
            _tag_redraw_all()
            return {"FINISHED"}

        if act == "RESET_VIEW":
            STATE.reset_view()
            _tag_redraw_all()
            return {"FINISHED"}

        if act == "DEL_TEXT":
            if STATE.selected_annot_ids and not STATE.editing_text_id:
                item, f_idx, _ = STATE.get_active_preview_target()
                if item and STATE.delete_selected_annots(item["name"], f_idx):
                    _tag_redraw_all()
                    return {"FINISHED"}
            if STATE.selected_text_id and not STATE.editing_text_id:
                item, f_idx, _ = STATE.get_active_preview_target()
                if item and STATE.delete_text(item["name"], f_idx, STATE.selected_text_id):
                    _tag_redraw_all()
                    return {"FINISHED"}
            return {"PASS_THROUGH"}

        if act == "PLAY":
            pair = STATE.get_compare_pair()
            item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
            playable = any(_item_is_playable(it) for it in pair) if pair else _item_is_playable(item)
            if playable:
                STATE.preview_playing = not STATE.preview_playing
                if STATE.preview_playing:
                    _ensure_playback_timer()
                else:
                    _ensure_prefetch_timer()
                _tag_redraw_all()
            return {"FINISHED"}

        if act in {"LEFT", "RIGHT", "UP", "DOWN"}:
            pair = STATE.get_compare_pair()
            item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
            playable = any(_item_is_playable(it) for it in pair) if pair else _item_is_playable(item)
            if playable:
                fps = max(1.0, STATE.preview_fps)
                jump_10s = max(1, int(round(fps * 10.0)))
                delta = {"LEFT": -1, "RIGHT": 1, "UP": jump_10s, "DOWN": -jump_10s}[act]
                STATE.step_preview_frames(delta)
                _tag_redraw_all()
                return {"FINISHED"}

        if not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}

        if act == "UNDO":
            if STATE.undo_rating(wm=wm):
                _tag_redraw_all()
            return {"FINISHED"}

        if act.startswith("RATE_"):
            stars = int(act.split("_")[1])
            target_path = ""
            hit = find_hit(
                context.region,
                float(getattr(event, "mouse_region_x", -1)),
                float(getattr(event, "mouse_region_y", -1)),
            )
            if hit and hit[0] in ("mb_card", "mb_star"):
                target_path = hit[1]["path"]
            elif STATE.hover_path:
                target_path = STATE.hover_path
            else:
                target_path = STATE.selected_path

            item = STATE.item_by_path.get(target_path) or next(
                (it for it in STATE.filtered_items if it["path"] == target_path), None
            )
            if item:
                STATE.set_rating(item["name"], stars, wm=wm)
                _tag_redraw_all()
            return {"FINISHED"}

        if act in {"LEFT", "RIGHT", "UP", "DOWN"}:
            items = STATE.filtered_items
            if not items:
                return {"FINISHED"}
            idx = next((i for i, it in enumerate(items) if it["path"] == STATE.selected_path), 0)
            if act == "LEFT":
                idx = max(0, idx - 1)
            elif act == "RIGHT":
                idx = min(len(items) - 1, idx + 1)
            else:
                u = float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
                sg, sp = STATE.get_area_panes(getattr(context, "area", None))
                grid_w = context.region.width * (STATE.splitter_ratio if (sg and sp) else 1.0)
                avail_w = max(80.0, grid_w - 20.0 * u)
                cols = max(1, int((avail_w + 10.0 * u) // (wm.dumb_mb_thumb_size * u + 10.0 * u)))
                idx = max(0, min(len(items) - 1, idx + (-cols if act == "UP" else cols)))
            STATE.select_item(items[idx])
            _tag_redraw_all()
            return {"FINISHED"}

        return {"PASS_THROUGH"}


_PEN_SETTINGS_SYNCING = False


def _on_pen_opacity_update(self, context):
    global _PEN_SETTINGS_SYNCING
    if _PEN_SETTINGS_SYNCING:
        return
    _PEN_SETTINGS_SYNCING = True
    try:
        c = list(self.color)
        while len(c) < 4:
            c.append(1.0)
        self.color = (float(c[0]), float(c[1]), float(c[2]), max(0.05, min(1.0, float(self.opacity))))
    finally:
        _PEN_SETTINGS_SYNCING = False
    _on_pen_settings_update(self, context)


def _on_pen_settings_update(self, context):
    global _PEN_SETTINGS_SYNCING
    if not _PEN_SETTINGS_SYNCING:
        _PEN_SETTINGS_SYNCING = True
        try:
            if hasattr(self, "opacity"):
                self.opacity = max(0.05, min(1.0, float(self.color[3])))
        finally:
            _PEN_SETTINGS_SYNCING = False
    STATE.annot_color = [float(c) for c in self.color]
    STATE.annot_color_idx = -1
    STATE.annot_width = float(self.width)
    STATE.annot_text_size = float(self.text_size)
    if STATE.selected_annot_ids or STATE.selected_text_id:
        item, f_idx, _ = STATE.get_active_preview_target()
        if item:
            STATE.recolor_selected_annots(item["name"], f_idx, STATE.annot_color)
            STATE.resize_selected_annots(
                item["name"], f_idx,
                STATE.annot_width, STATE.annot_text_size,
            )
    _tag_redraw_all()


class DUMB_MB_OT_pen_settings(bpy.types.Operator):
    bl_idname = "dumb_mb.pen_settings"
    bl_label = "Pen Color & Size"
    bl_description = "Pick a custom annotation color and pen/text size"

    color: bpy.props.FloatVectorProperty(
        name="Color", subtype="COLOR", size=4, min=0.0, max=1.0,
        default=(0.96, 0.24, 0.24, 0.95), update=_on_pen_settings_update,
    )
    opacity: bpy.props.FloatProperty(
        name="Opacity", min=0.05, max=1.0, default=0.95,
        subtype="FACTOR", update=_on_pen_opacity_update,
    )
    width: bpy.props.FloatProperty(
        name="Pen Size", min=0.5, max=40.0, default=3.0,
        subtype="PIXEL", update=_on_pen_settings_update,
    )
    text_size: bpy.props.FloatProperty(
        name="Text Size", min=8.0, max=72.0, default=14.0,
        subtype="PIXEL", update=_on_pen_settings_update,
    )

    def invoke(self, context, event):
        global _PEN_SETTINGS_SYNCING
        c = list(STATE.annot_color)
        while len(c) < 4:
            c.append(1.0)
        _PEN_SETTINGS_SYNCING = True
        try:
            self.color = tuple(c[:4])
            self.opacity = max(0.05, min(1.0, float(c[3])))
            self.width = float(STATE.annot_width)
            self.text_size = float(STATE.annot_text_size)
        finally:
            _PEN_SETTINGS_SYNCING = False
        return context.window_manager.invoke_props_dialog(self, width=250)

    def draw(self, context):
        layout = self.layout
        layout.template_color_picker(self, "color", value_slider=True)
        layout.prop(self, "color", text="")
        layout.prop(self, "opacity", slider=True)
        layout.separator()
        layout.prop(self, "width", slider=True)
        layout.prop(self, "text_size", slider=True)

    def execute(self, context):
        _on_pen_settings_update(self, context)
        return {"FINISHED"}


class DUMB_MB_OT_brush_size_modal(bpy.types.Operator):
    bl_idname = "dumb_mb.brush_size"
    bl_label = "Interactive Brush Size"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return is_ours(context) and not STATE.editing_text_id and STATE.get_compare_pair() is None

    def invoke(self, context, event):
        if not self.poll(context) or not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}
        mx = float(getattr(event, "mouse_region_x", context.region.width * 0.5))
        my = float(getattr(event, "mouse_region_y", context.region.height * 0.5))
        self._orig_width = float(STATE.annot_width)
        self._orig_text_size = float(STATE.annot_text_size)
        self._start_x = mx
        self._start_y = my
        self._has_dragged = False
        STATE.f_sizing_active = True
        STATE.f_sizing_center = (mx, my)
        _tag_redraw_all()
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "MOUSEMOVE":
            mx = float(event.mouse_region_x)
            my = float(event.mouse_region_y)
            dx = mx - self._start_x
            if math.hypot(dx, my - self._start_y) > 4.0:
                self._has_dragged = True
            new_w = max(0.5, min(40.0, self._orig_width + dx * 0.15))
            STATE.annot_width = round(new_w, 2)
            if STATE.selected_annot_ids or STATE.selected_text_id:
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                if item:
                    STATE.resize_selected_annots(item["name"], STATE.preview_frame, STATE.annot_width, None)
            _tag_redraw_all()
            return {"RUNNING_MODAL"}

        if event.type == "F" and event.value == "RELEASE":
            if self._has_dragged:
                STATE.f_sizing_active = False
                _tag_redraw_all()
                return {"FINISHED"}
            return {"RUNNING_MODAL"}

        if event.type in {"LEFTMOUSE", "RET", "NUMPAD_ENTER"} and event.value == "PRESS":
            STATE.f_sizing_active = False
            _tag_redraw_all()
            return {"FINISHED"}

        if event.type in {"RIGHTMOUSE", "ESC"} and event.value == "PRESS":
            STATE.annot_width = self._orig_width
            STATE.annot_text_size = self._orig_text_size
            if STATE.selected_annot_ids or STATE.selected_text_id:
                item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
                if item:
                    STATE.resize_selected_annots(item["name"], STATE.preview_frame, self._orig_width, self._orig_text_size)
            STATE.f_sizing_active = False
            _tag_redraw_all()
            return {"CANCELLED"}

        return {"RUNNING_MODAL"}


class DUMB_MB_OT_annot_xform(bpy.types.Operator):
    bl_idname = "dumb_mb.annot_xform"
    bl_label = "Transform Annotation"
    bl_options = {"INTERNAL"}

    mode: bpy.props.EnumProperty(
        items=[("MOVE", "Move", ""), ("ROTATE", "Rotate", ""), ("SCALE", "Scale", "")],
        default="MOVE",
    )

    @classmethod
    def poll(cls, context):
        return (
            is_ours(context)
            and bool(STATE.selected_annot_ids or STATE.selected_text_id)
            and not STATE.editing_text_id
        )

    def _get_target_fdata(self):
        item, f_idx, _ = STATE.get_active_preview_target()
        if not item:
            return None, None
        fdata = STATE.get_frame_annot(item["name"], f_idx, create=False)
        return item, fdata

    def invoke(self, context, event):
        if not self.poll(context) or not context.region or context.region.type != "WINDOW":
            return {"PASS_THROUGH"}
        item, fdata = self._get_target_fdata()
        if not item or not fdata:
            return {"PASS_THROUGH"}
        sel_ids = set(STATE.selected_annot_ids)
        if not sel_ids and STATE.selected_text_id:
            sel_ids.add(("text", STATE.selected_text_id))
            STATE.selected_annot_ids = set(sel_ids)
        img_rect = STATE.preview_img_rects.get(context.region.as_pointer())
        if img_rect is None:
            return {"PASS_THROUGH"}
        dx0, dy0, dw, dh = img_rect
        u_scale = float(getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0))
        bounds = _compute_selection_bounds_px(fdata, sel_ids, dx0, dy0, dw, dh, u_scale)
        if bounds is None:
            return {"PASS_THROUGH"}

        STATE.preview_playing = False
        sx0, sy0, sx1, sy1 = bounds
        cx, cy = (sx0 + sx1) * 0.5, (sy0 + sy1) * 0.5
        mx = float(getattr(event, "mouse_region_x", cx))
        my = float(getattr(event, "mouse_region_y", cy))

        self._snap = _snapshot_selected_annots(fdata, sel_ids)
        self._dx0, self._dy0, self._dw, self._dh = dx0, dy0, dw, dh
        self._cx, self._cy = cx, cy
        self._au = (cx - dx0) / max(1.0, dw)
        self._av = (cy - dy0) / max(1.0, dh)
        self._start_x, self._start_y = mx, my
        self._start_ang = math.atan2(my - cy, mx - cx)
        self._start_dist = max(8.0, math.hypot(mx - cx, my - cy))
        self._axis_lock = ""
        try:
            context.window.cursor_modal_set("SCROLL_XY")
        except Exception:
            pass
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type in {"X", "Y"} and event.value == "PRESS":
            axis = event.type
            self._axis_lock = "" if self._axis_lock == axis else axis
            return {"RUNNING_MODAL"}

        if event.type == "MOUSEMOVE":
            mx = float(event.mouse_region_x)
            my = float(event.mouse_region_y)
            _item, fdata = self._get_target_fdata()
            if not fdata:
                return {"CANCELLED"}
            if self.mode == "MOVE":
                du = (mx - self._start_x) / max(1.0, self._dw)
                dv = (my - self._start_y) / max(1.0, self._dh)
                if self._axis_lock == "X":
                    dv = 0.0
                elif self._axis_lock == "Y":
                    du = 0.0
                s_map = self._snap.get("strokes", {})
                for st in fdata.get("strokes", ()):
                    sid = st.get("id", "")
                    if sid in s_map:
                        st["pts"] = [[p[0] + du, p[1] + dv] for p in s_map[sid]["pts"]]
                t_map = self._snap.get("texts", {})
                for tobj in fdata.get("texts", ()):
                    tid = tobj.get("id", "")
                    if tid in t_map:
                        u0, v0, _sz0 = t_map[tid]
                        tobj["u"] = max(0.01, min(0.99, u0 + du))
                        tobj["v"] = max(0.01, min(0.99, v0 + dv))
                st_map = self._snap.get("stamps", {})
                for stmp in fdata.get("stamps", ()):
                    stid = stmp.get("id", "")
                    if stid in st_map:
                        u0, v0, _sc0, _rot0 = st_map[stid]
                        stmp["u"] = max(0.01, min(0.99, u0 + du))
                        stmp["v"] = max(0.01, min(0.99, v0 + dv))
            elif self.mode == "ROTATE":
                ang = math.atan2(my - self._cy, mx - self._cx) - self._start_ang
                if getattr(event, "ctrl", False):
                    step = math.radians(15.0)
                    ang = round(ang / step) * step
                _apply_rotate_snapshot(
                    fdata, self._snap, self._cx, self._cy,
                    self._dx0, self._dy0, self._dw, self._dh, ang,
                )
            elif self.mode == "SCALE":
                dist = math.hypot(mx - self._cx, my - self._cy)
                fac = max(0.05, dist / self._start_dist)
                sx = 1.0 if self._axis_lock == "Y" else fac
                sy = 1.0 if self._axis_lock == "X" else fac
                au, av = self._au, self._av
                s_map = self._snap.get("strokes", {})
                for st in fdata.get("strokes", ()):
                    sid = st.get("id", "")
                    if sid in s_map:
                        st["pts"] = [[au + (p[0] - au) * sx, av + (p[1] - av) * sy] for p in s_map[sid]["pts"]]
                t_map = self._snap.get("texts", {})
                t_scale = (sx + sy) * 0.5
                for tobj in fdata.get("texts", ()):
                    tid = tobj.get("id", "")
                    if tid in t_map:
                        u0, v0, sz0 = t_map[tid]
                        tobj["u"] = max(0.01, min(0.99, au + (u0 - au) * sx))
                        tobj["v"] = max(0.01, min(0.99, av + (v0 - av) * sy))
                        tobj["size"] = max(8.0, min(96.0, sz0 * t_scale))
                st_map = self._snap.get("stamps", {})
                for stmp in fdata.get("stamps", ()):
                    stid = stmp.get("id", "")
                    if stid in st_map:
                        u0, v0, sc0, _rot0 = st_map[stid]
                        stmp["u"] = max(0.01, min(0.99, au + (u0 - au) * sx))
                        stmp["v"] = max(0.01, min(0.99, av + (v0 - av) * sy))
                        stmp["scale"] = max(0.03, min(1.5, sc0 * t_scale))
            _tag_redraw_all()
            return {"RUNNING_MODAL"}

        if event.type in {"LEFTMOUSE", "RET", "NUMPAD_ENTER"} and event.value == "PRESS":
            _item, fdata = self._get_target_fdata()
            if fdata:
                for stmp in fdata.get("stamps", ()):
                    if ("stamp", stmp.get("id", "")) in STATE.selected_annot_ids:
                        STATE.sync_stamp_to_selected(stmp, sync_fields=False)
            STATE.save_annotations()
            try:
                context.window.cursor_modal_restore()
            except Exception:
                pass
            _tag_redraw_all()
            return {"FINISHED"}

        if event.type in {"RIGHTMOUSE", "ESC"} and event.value == "PRESS":
            _item, fdata = self._get_target_fdata()
            _restore_selected_annots(fdata, self._snap)
            try:
                context.window.cursor_modal_restore()
            except Exception:
                pass
            _tag_redraw_all()
            return {"CANCELLED"}

        return {"RUNNING_MODAL"}


class DUMB_MB_OT_type_text(bpy.types.Operator):
    bl_idname = "dumb_mb.type_text"
    bl_label = "Edit Annotation Text"
    bl_options = {"INTERNAL"}

    _orig_text = ""

    def _get_target(self):
        item, f_idx, _ = STATE.get_active_preview_target()
        if not item or not STATE.editing_text_id:
            return None, None
        fdata = STATE.get_frame_annot(item["name"], f_idx, create=False)
        if not fdata:
            return item, None
        tobj = next((t for t in fdata.get("texts", []) if t.get("id") == STATE.editing_text_id), None)
        return item, tobj

    def invoke(self, context, event):
        _item, tobj = self._get_target()
        if tobj is None:
            STATE.editing_text_id = ""
            return {"CANCELLED"}
        self._orig_text = tobj.get("text", "")
        STATE.edit_cursor = len(self._orig_text)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        item, tobj = self._get_target()
        if tobj is None:
            STATE.editing_text_id = ""
            return {"CANCELLED"}

        if event.type in {"LEFTMOUSE", "RIGHTMOUSE"} and event.value == "PRESS":
            if not tobj["text"].strip():
                STATE.delete_text(item["name"], STATE.preview_frame, tobj["id"])
            else:
                STATE.save_annotations()
            STATE.editing_text_id = ""
            _tag_redraw_all()
            return {"PASS_THROUGH"}

        if event.value != "PRESS":
            return {"RUNNING_MODAL"}

        txt = tobj.get("text", "")
        cur = max(0, min(len(txt), STATE.edit_cursor))

        if event.type in {"RET", "NUMPAD_ENTER"}:
            if not txt.strip():
                STATE.delete_text(item["name"], STATE.preview_frame, tobj["id"])
            else:
                STATE.save_annotations()
            STATE.editing_text_id = ""
            _tag_redraw_all()
            return {"FINISHED"}

        if event.type == "ESC":
            if not self._orig_text.strip():
                STATE.delete_text(item["name"], STATE.preview_frame, tobj["id"])
            else:
                tobj["text"] = self._orig_text
                STATE.save_annotations()
            STATE.editing_text_id = ""
            _tag_redraw_all()
            return {"CANCELLED"}

        if event.type == "BACK_SPACE":
            if cur > 0:
                tobj["text"] = txt[:cur - 1] + txt[cur:]
                STATE.edit_cursor = cur - 1
        elif event.type == "DEL":
            if cur < len(txt):
                tobj["text"] = txt[:cur] + txt[cur + 1:]
        elif event.type == "LEFT_ARROW":
            STATE.edit_cursor = max(0, cur - 1)
        elif event.type == "RIGHT_ARROW":
            STATE.edit_cursor = min(len(txt), cur + 1)
        elif event.type == "HOME":
            STATE.edit_cursor = 0
        elif event.type == "END":
            STATE.edit_cursor = len(txt)
        elif event.unicode and not event.ctrl and not event.alt and ord(event.unicode) >= 32:
            tobj["text"] = txt[:cur] + event.unicode + txt[cur:]
            STATE.edit_cursor = cur + len(event.unicode)

        _tag_redraw_all()
        return {"RUNNING_MODAL"}


class DUMB_MB_OT_choose_folder(bpy.types.Operator):
    bl_idname = "dumb_mb.choose_folder"
    bl_label = "Choose Folder"
    bl_description = "Select a folder of images and videos to review"

    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        self.directory = context.window_manager.dumb_mb_folder
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if self.directory:
            context.window_manager.dumb_mb_folder = self.directory
        return {"FINISHED"}


class DUMB_MB_OT_copy_selects(bpy.types.Operator):
    bl_idname = "dumb_mb.copy_selects"
    bl_label = "Copy to Selects"
    bl_description = "Copy selected file(s) into a 'selects' subfolder"

    def execute(self, context):
        items = STATE.get_selected_items()
        if not items or not STATE.folder:
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}
        dest_dir = os.path.join(STATE.folder, "selects")
        os.makedirs(dest_dir, exist_ok=True)
        copied = 0
        for item in items:
            for fp in item.get("frames", (item["path"],)):
                try:
                    shutil.copy2(fp, os.path.join(dest_dir, os.path.basename(fp)))
                    copied += 1
                except Exception as e:
                    self.report({"WARNING"}, f"Failed copying {os.path.basename(fp)}: {e}")
        self.report({"INFO"}, f"Copied {copied} file(s) to selects/")
        return {"FINISHED"}


class DUMB_MB_OT_copy_annots_to_selected(bpy.types.Operator):
    bl_idname = "dumb_mb.copy_annots_to_selected"
    bl_label = "Copy Annotations to Selected"
    bl_description = "Copy selected (or all) annotations, text, and stamps from the active item to all other selected files"

    def execute(self, context):
        if len(STATE.get_selected_items_in_order()) < 2:
            self.report({"WARNING"}, "Select at least 2 files to copy annotations to")
            return {"CANCELLED"}
        cnt = STATE.copy_annots_to_selected()
        if cnt <= 0:
            self.report({"WARNING"}, "Nothing to copy on the active frame")
            return {"CANCELLED"}
        _tag_redraw_all()
        self.report({"INFO"}, f"Copied annotations/stamps to {cnt} selected file(s)")
        return {"FINISHED"}


class DUMB_MB_OT_delete_selected(bpy.types.Operator):
    bl_idname = "dumb_mb.delete_selected"
    bl_label = "Delete Selected Files"
    bl_description = "Permanently delete selected file(s) from disk"

    def invoke(self, context, event):
        if not STATE.get_selected_items():
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        items = STATE.get_selected_items()
        total_files = sum(len(it.get("frames", (it["path"],))) for it in items)
        layout = self.layout
        layout.label(text=f"Permanently delete {total_files} file(s) from disk?", icon="ERROR")
        box = layout.box()
        for it in items[:6]:
            if it.get("is_sequence"):
                box.label(text=f"{it.get('display_name', it['name'])} ({len(it['frames'])} files)")
            else:
                box.label(text=it["name"])
        if len(items) > 6:
            box.label(text=f"... and {len(items) - 6} more")

    def execute(self, context):
        items = STATE.get_selected_items()
        if not items:
            return {"CANCELLED"}

        # Release open video/image handles before deleting on Windows
        STATE.decoder.close_all()
        STATE.clear_preview()

        deleted_item_paths = set()
        deleted_files = 0
        failed = 0
        for item in items:
            item_ok = True
            for fp in item.get("frames", (item["path"],)):
                try:
                    os.remove(fp)
                    deleted_files += 1
                except Exception as e:
                    item_ok = False
                    failed += 1
                    self.report({"WARNING"}, f"Failed deleting {os.path.basename(fp)}: {e}")
            if item_ok:
                deleted_item_paths.add(item["path"])
                STATE.ratings.pop(item["name"], None)
                STATE.item_by_path.pop(item["path"], None)

        if deleted_item_paths:
            STATE.all_items = [it for it in STATE.all_items if it["path"] not in deleted_item_paths]
            STATE.selected_paths.difference_update(deleted_item_paths)
            STATE.selection_order = [p for p in STATE.selection_order if p not in deleted_item_paths]
            STATE.save_sidecar()
            STATE.rebuild_filtered(wm=context.window_manager)
            if STATE.filtered_items:
                STATE.select_item(STATE.filtered_items[0])
            _tag_redraw_all()

        msg = f"Deleted {deleted_files} file(s)"
        if failed:
            msg += f" ({failed} failed)"
        self.report({"INFO"} if not failed else {"WARNING"}, msg)
        return {"FINISHED"}


class DUMB_MB_OT_open_selected(bpy.types.Operator):
    bl_idname = "dumb_mb.open_selected"
    bl_label = "Open Selected Files"
    bl_description = "Open selected file(s) in the system default application"

    def execute(self, context):
        items = STATE.get_selected_items()
        if not items:
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}
        opened = 0
        for item in items:
            p = item["path"]
            try:
                if sys.platform == "win32":
                    os.startfile(os.path.normpath(p))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", p])
                else:
                    subprocess.Popen(["xdg-open", p])
                opened += 1
            except Exception as e:
                self.report({"WARNING"}, f"Could not open {item['name']}: {e}")
        self.report({"INFO"}, f"Opened {opened} file(s)")
        return {"FINISHED"}


_SCENE_ENUM_CACHE = []


def _vse_scene_items(self, context):
    global _SCENE_ENUM_CACHE
    items = [("__ACTIVE__", "Active Scene", "Add to the currently active scene")]
    try:
        for sc in bpy.data.scenes:
            items.append((sc.name, sc.name, f"Add strips to scene '{sc.name}'"))
    except Exception:
        pass
    _SCENE_ENUM_CACHE = items
    return _SCENE_ENUM_CACHE


def _draw_vse_scene_menu(self, context):
    layout = self.layout
    op = layout.operator("dumb_mb.pick_vse_scene", text="Active Scene")
    op.scene_name = "__ACTIVE__"
    layout.separator()
    for sc in bpy.data.scenes:
        op = layout.operator("dumb_mb.pick_vse_scene", text=sc.name)
        op.scene_name = sc.name


def _find_free_vse_channel(strips, frame_start):
    ch = 1
    while True:
        busy = False
        for s in strips:
            if getattr(s, "channel", 0) == ch and getattr(s, "frame_final_end", 0) > frame_start:
                busy = True
                break
        if not busy:
            return ch
        ch += 1


def _draw_scale_menu(self, context):
    layout = self.layout
    for val, lbl in PREVIEW_SCALES:
        is_cur = (
            (val == 0.0 and STATE.view_zoom <= 0.0)
            or (val > 0.0 and abs(STATE.view_zoom - val) < 0.01)
        )
        op = layout.operator(
            "dumb_mb.set_scale",
            text=lbl,
            icon="RADIOBUT_ON" if is_cur else "RADIOBUT_OFF",
        )
        op.scale = val
        op.reset_pan = False
        if val == 0.0:
            layout.separator()
    layout.separator()
    op = layout.operator("dumb_mb.set_scale", text="Reset Pan", icon="VIEW_PAN")
    op.scale = STATE.view_zoom
    op.reset_pan = True


class DUMB_MB_OT_set_scale(bpy.types.Operator):
    bl_idname = "dumb_mb.set_scale"
    bl_label = "Set Preview Scale"
    bl_options = {"INTERNAL"}

    scale: bpy.props.FloatProperty(default=0.0)
    reset_pan: bpy.props.BoolProperty(default=False)

    def execute(self, context):
        if self.reset_pan:
            STATE.view_pan_x = 0.0
            STATE.view_pan_y = 0.0
        else:
            STATE.set_view_zoom(self.scale)
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_pick_vse_scene(bpy.types.Operator):
    bl_idname = "dumb_mb.pick_vse_scene"
    bl_label = "Select Target VSE Scene"
    bl_options = {"INTERNAL"}

    scene_name: bpy.props.StringProperty()

    def execute(self, context):
        context.window_manager.dumb_mb_vse_scene = self.scene_name
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_add_to_sequencer(bpy.types.Operator):
    bl_idname = "dumb_mb.add_to_sequencer"
    bl_label = "Add to Sequencer"
    bl_description = "Add selected media item(s) to the target scene's Video Sequencer"

    def execute(self, context):
        items = STATE.get_selected_items()
        if not items:
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}

        wm = context.window_manager
        target_name = getattr(wm, "dumb_mb_vse_scene", "__ACTIVE__")
        if target_name != "__ACTIVE__" and target_name in bpy.data.scenes:
            target_scene = bpy.data.scenes[target_name]
        else:
            target_scene = context.scene

        if target_scene is None:
            self.report({"ERROR"}, "No target scene found")
            return {"CANCELLED"}

        se = target_scene.sequence_editor
        if se is None:
            se = target_scene.sequence_editor_create()
        strips = getattr(se, "strips", None)
        if strips is None:
            strips = se.sequences

        cursor = int(getattr(target_scene, "frame_current", 1))
        ch = _find_free_vse_channel(strips, cursor)
        fps = float(getattr(target_scene.render, "fps", 24) or 24)

        added = 0
        for item in items:
            try:
                if item["is_video"]:
                    strip = strips.new_movie(
                        name=item["name"],
                        filepath=item["path"],
                        channel=ch,
                        frame_start=cursor,
                    )
                elif item.get("is_sequence"):
                    frames = item.get("frames", (item["path"],))
                    strip = strips.new_image(
                        name=item["name"],
                        filepath=frames[0],
                        channel=ch,
                        frame_start=cursor,
                    )
                    for fp in frames[1:]:
                        strip.elements.append(os.path.basename(fp))
                else:
                    strip = strips.new_image(
                        name=item["name"],
                        filepath=item["path"],
                        channel=ch,
                        frame_start=cursor,
                    )
                    strip.frame_final_duration = max(1, int(round(fps * 3.0)))

                cursor = int(getattr(strip, "frame_final_end", cursor + 50))
                added += 1
            except Exception as e:
                self.report({"WARNING"}, f"Failed adding {item['name']}: {e}")

        self.report({"INFO"}, f"Added {added} strip(s) to '{target_scene.name}' Sequencer")
        return {"FINISHED"}


def _probe_item_resolution(item):
    """Return even (width, height) for a media item, falling back to (1920, 1080)."""
    w, h = 0, 0
    if item["is_video"]:
        _, _, w, h = STATE.decoder.get_meta(item["path"])
    else:
        probe_path = (item.get("frames") or (item["path"],))[0]
        try:
            import imbuf
            ib = imbuf.load(probe_path)
            if ib is not None:
                w, h = int(ib.size[0]), int(ib.size[1])
        except Exception:
            pass
        if (w <= 0 or h <= 0) and _cv2 is not None and _np is not None:
            try:
                data = _np.fromfile(probe_path, dtype=_np.uint8)
                frm = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
                if frm is not None:
                    h, w = frm.shape[:2]
            except Exception:
                pass
    if w <= 0 or h <= 0:
        return 1920, 1080
    return max(2, w + (w % 2)), max(2, h + (h % 2))


def _pdf_escape(text):
    raw = str(text or "").encode("latin-1", errors="replace").decode("latin-1")
    return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _jpeg_dimensions(jpeg_bytes):
    if not jpeg_bytes or len(jpeg_bytes) < 4 or jpeg_bytes[:2] != b"\xff\xd8":
        return 1920, 1080
    i = 2
    n = len(jpeg_bytes)
    while i + 4 < n:
        if jpeg_bytes[i] != 0xFF:
            i += 1
            continue
        while i < n and jpeg_bytes[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = jpeg_bytes[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(jpeg_bytes[i:i + 2], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3) and i + 7 <= n:
            h = int.from_bytes(jpeg_bytes[i + 3:i + 5], "big")
            w = int.from_bytes(jpeg_bytes[i + 5:i + 7], "big")
            if w > 0 and h > 0:
                return w, h
        i += max(2, seg_len)
    return 1920, 1080


def _extract_frame_jpeg(item, frame_idx, max_dim=1920, quality=88):
    path = item["path"]
    if _cv2 is not None and _np is not None:
        bgr = None
        if item.get("is_video"):
            fc, _, _, _ = STATE.decoder.get_meta(path)
            f_clamped = max(0, min(max(0, fc - 1), int(frame_idx)))
            t = (f_clamped / (fc - 1)) if fc > 1 else 0.0
            res = STATE.decoder.decode_frame_bgr(path, t, max_dim=max_dim, frame_idx=f_clamped)
            if res is not None:
                bgr = res[0]
        else:
            frames = item.get("frames") or (path,)
            f_clamped = max(0, min(len(frames) - 1, int(frame_idx)))
            f_path = frames[f_clamped]
            f_ext = os.path.splitext(f_path)[1].lower()
            if f_ext in HDR_EXTS:
                res = _read_hdr_tonemapped_rgba(f_path, max_dim=max_dim)
                if res is not None:
                    mapped, _, _ = res
                    bgr = (_np.clip(mapped[::-1, :, 2::-1], 0.0, 1.0) * 255.0).astype(_np.uint8)
            else:
                try:
                    data = _np.fromfile(f_path, dtype=_np.uint8)
                    frm = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
                    if frm is not None:
                        sh, sw = frm.shape[:2]
                        if max(sw, sh) > max_dim:
                            sc = max_dim / float(max(sw, sh))
                            frm = _cv2.resize(frm, (max(1, int(sw * sc)), max(1, int(sh * sc))), interpolation=_cv2.INTER_AREA)
                        if frm.ndim == 2:
                            bgr = _cv2.cvtColor(frm, _cv2.COLOR_GRAY2BGR)
                        elif frm.shape[2] == 4:
                            bgr = _cv2.cvtColor(frm, _cv2.COLOR_BGRA2BGR)
                        else:
                            bgr = frm
                except Exception:
                    pass
        if bgr is not None:
            jbytes = _encode_bgr_jpeg(bgr, quality=quality)
            if jbytes is not None:
                h, w = bgr.shape[:2]
                return jbytes, w, h

    if not item.get("is_video"):
        frames = item.get("frames") or (path,)
        f_clamped = max(0, min(len(frames) - 1, int(frame_idx)))
        f_path = frames[f_clamped]
        if os.path.splitext(f_path)[1].lower() in (".jpg", ".jpeg") and os.path.isfile(f_path):
            try:
                with open(f_path, "rb") as f:
                    jbytes = f.read()
                w, h = _jpeg_dimensions(jbytes)
                return jbytes, w, h
            except Exception:
                pass
    return None, 1920, 1080


def _write_annotated_pdf(out_path, pages, include_notes=True):
    page_w, page_h = 842.0, 595.0  # Landscape A4 in points
    hdr_h = 37.0
    foot_h = 44.0 if include_notes else 16.0
    margin = 20.0
    body_x0 = margin
    body_x1 = page_w - margin
    body_y0 = foot_h + 8.0
    body_y1 = page_h - hdr_h - 10.0
    bw = max(1.0, body_x1 - body_x0)
    bh = max(1.0, body_y1 - body_y0)

    objs = {}
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objs[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"
    next_id = 5
    page_ids = []
    total_pages = max(1, len(pages))
    gs_cache = {}

    def _get_gs_name(alpha_val, page_gs_dict):
        aq = round(max(0.0, min(1.0, float(alpha_val))), 2)
        if aq >= 0.995:
            return None
        if aq not in gs_cache:
            gs_id = len(gs_cache)
            gs_obj_id = next_id
            gs_cache[aq] = (f"GS{gs_id}", gs_obj_id)
            objs[gs_obj_id] = f"<< /Type /ExtGState /CA {aq:.2f} /ca {aq:.2f} >>".encode("ascii")
            return gs_cache[aq][0], gs_obj_id, True
        gname, goid = gs_cache[aq]
        page_gs_dict[gname] = goid
        return gname, goid, False

    for p_idx, pg in enumerate(pages, start=1):
        jbytes = pg.get("jpeg")
        iw = max(1, int(pg.get("w", 1920)))
        ih = max(1, int(pg.get("h", 1080)))
        scale = min(bw / iw, bh / ih)
        dw = iw * scale
        dh = ih * scale
        dx0 = body_x0 + (bw - dw) * 0.5
        dy0 = body_y0 + (bh - dh) * 0.5

        im_id = None
        if jbytes:
            im_id = next_id
            next_id += 1
            im_hdr = (
                f"<< /Type /XObject /Subtype /Image /Width {iw} /Height {ih} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jbytes)} >>\nstream\n"
            ).encode("ascii")
            objs[im_id] = im_hdr + jbytes + b"\nendstream"

        cmds = []
        # Page background & dark header bar
        cmds.append("0.08 0.08 0.09 rg")
        cmds.append(f"0 0 {page_w:.2f} {page_h:.2f} re f")
        cmds.append("0.12 0.12 0.14 rg")
        cmds.append(f"0 {page_h - hdr_h:.2f} {page_w:.2f} {hdr_h:.2f} re f")
        cmds.append("0.28 0.28 0.32 RG 0.75 w")
        cmds.append(f"0 {page_h - hdr_h:.2f} m {page_w:.2f} {page_h - hdr_h:.2f} l S")

        title_s = _pdf_escape(pg.get("title", ""))
        meta_s = _pdf_escape(
            f"Frame {int(pg.get('frame', 0)) + 1}  |  {pg.get('timecode', '00:00:00:00')}  |  "
            f"Rating: {int(pg.get('rating', 0))}/5  |  Page {p_idx}/{total_pages}"
        )
        cmds.append("0.94 0.94 0.96 rg")
        cmds.append(f"BT /F2 12 Tf {margin:.2f} {page_h - 23.0:.2f} Td ({title_s}) Tj ET")
        cmds.append("0.72 0.74 0.78 rg")
        cmds.append(f"BT /F1 10 Tf {page_w - margin - 270.0:.2f} {page_h - 22.0:.2f} Td ({meta_s}) Tj ET")

        # Frame image (or placeholder)
        if im_id is not None:
            cmds.append(f"q {dw:.2f} 0 0 {dh:.2f} {dx0:.2f} {dy0:.2f} cm /Im0 Do Q")
        else:
            cmds.append("0.16 0.16 0.18 rg")
            cmds.append(f"{dx0:.2f} {dy0:.2f} {dw:.2f} {dh:.2f} re f")

        # Clipped vector annotations in Y-up PDF space
        page_gs = {}

        def _push_alpha(a_val):
            nonlocal next_id
            res = _get_gs_name(a_val, page_gs)
            if res is None:
                return False
            gname, goid, is_new = res
            if is_new:
                next_id += 1
            page_gs[gname] = goid
            cmds.append(f"q /{gname} gs")
            return True

        cmds.append(f"q {dx0:.2f} {dy0:.2f} {dw:.2f} {dh:.2f} re W n")
        pt_scale = dw / 900.0
        for st in pg.get("strokes", ()):
            pts = st.get("pts", ())
            if not pts:
                continue
            col = st.get("color", (0.96, 0.24, 0.24, 1.0))
            r, g, b = float(col[0]), float(col[1]), float(col[2])
            st_a = float(col[3]) if len(col) >= 4 else 1.0
            has_gs = _push_alpha(st_a)
            lw = max(0.8, float(st.get("width", 3.0)) * pt_scale)
            stype = st.get("type", "PEN")
            spts = [(dx0 + float(p[0]) * dw, dy0 + float(p[1]) * dh) for p in pts]
            cmds.append(f"{r:.3f} {g:.3f} {b:.3f} RG {r:.3f} {g:.3f} {b:.3f} rg {lw:.2f} w 1 J 1 j")
            if stype == "RECT" and len(spts) >= 2:
                xa, xb = min(spts[0][0], spts[-1][0]), max(spts[0][0], spts[-1][0])
                ya, yb = min(spts[0][1], spts[-1][1]), max(spts[0][1], spts[-1][1])
                cmds.append(f"{xa:.2f} {ya:.2f} {xb - xa:.2f} {yb - ya:.2f} re S")
            elif stype == "ARROW" and len(spts) >= 2:
                p0, p1 = spts[0], spts[-1]
                cmds.append(f"{p0[0]:.2f} {p0[1]:.2f} m {p1[0]:.2f} {p1[1]:.2f} l S")
                adx, ady = p1[0] - p0[0], p1[1] - p0[1]
                aln = math.hypot(adx, ady)
                if aln > 1e-3:
                    ux, uy = adx / aln, ady / aln
                    px, py = -uy, ux
                    hlen = max(6.0, lw * 3.8)
                    hw = max(3.2, lw * 2.1)
                    bx, by = p1[0] - ux * hlen, p1[1] - uy * hlen
                    cmds.append(
                        f"{p1[0]:.2f} {p1[1]:.2f} m "
                        f"{bx + px * hw:.2f} {by + py * hw:.2f} l "
                        f"{bx - px * hw:.2f} {by - py * hw:.2f} l h f"
                    )
            else:
                if len(spts) == 1:
                    cmds.append(f"{spts[0][0]:.2f} {spts[0][1]:.2f} m {spts[0][0] + 0.1:.2f} {spts[0][1]:.2f} l S")
                else:
                    cmds.append(f"{spts[0][0]:.2f} {spts[0][1]:.2f} m")
                    for px, py in spts[1:]:
                        cmds.append(f"{px:.2f} {py:.2f} l")
                    cmds.append("S")
            if has_gs:
                cmds.append("Q")

        notes_list = []
        for tobj in pg.get("texts", ()):
            tstr = str(tobj.get("text", "")).strip()
            if not tstr:
                continue
            notes_list.append(tstr)
            col = tobj.get("color", (0.98, 0.82, 0.18, 1.0))
            r, g, b = float(col[0]), float(col[1]), float(col[2])
            t_a = float(col[3]) if len(col) >= 4 else 1.0
            has_gs = _push_alpha(t_a)
            fsize = max(7.0, float(tobj.get("size", 14.0)) * pt_scale * 0.95)
            tx = dx0 + float(tobj.get("u", 0.5)) * dw
            ty = dy0 + float(tobj.get("v", 0.5)) * dh
            est_w = max(24.0, len(tstr) * fsize * 0.56)
            pad_x, pad_y = 4.0, 3.0
            cmds.append("0.04 0.04 0.05 rg")
            cmds.append(f"{r:.3f} {g:.3f} {b:.3f} RG 0.8 w")
            cmds.append(f"{tx - pad_x:.2f} {ty - fsize * 0.4 - pad_y:.2f} {est_w + pad_x * 2:.2f} {fsize + pad_y * 2:.2f} re B")
            cmds.append(f"{r:.3f} {g:.3f} {b:.3f} rg")
            cmds.append(f"BT /F1 {fsize:.2f} Tf {tx:.2f} {ty - fsize * 0.3:.2f} Td ({_pdf_escape(tstr)}) Tj ET")
            if has_gs:
                cmds.append("Q")

        for stmp in pg.get("stamps", ()):
            st_op = max(0.0, min(1.0, float(stmp.get("opacity", 1.0))))
            has_gs = _push_alpha(st_op)
            corners, scx, scy, s_w, s_h, cos_a, sin_a = _stamp_corners_px(stmp, dx0, dy0, dw, dh)
            cmds.append("0.10 0.12 0.16 rg 0.65 0.68 0.74 RG 0.9 w")
            cmds.append(
                f"{corners[0][0]:.2f} {corners[0][1]:.2f} m "
                f"{corners[1][0]:.2f} {corners[1][1]:.2f} l "
                f"{corners[2][0]:.2f} {corners[2][1]:.2f} l "
                f"{corners[3][0]:.2f} {corners[3][1]:.2f} l h B"
            )
            for fld in stmp.get("fields", ()):
                ftxt = str(fld.get("text", "")).strip()
                if not ftxt:
                    continue
                notes_list.append(f"{fld.get('name', 'Field')}: {ftxt}")
                lu = (float(fld.get("u", 0.5)) - 0.5) * s_w
                lv = (float(fld.get("v", 0.5)) - 0.5) * s_h
                fx = scx + lu * cos_a - lv * sin_a
                fy = scy + lu * sin_a + lv * cos_a
                fsize = max(6.5, float(fld.get("h_frac", 0.16)) * s_h * 0.72)
                fcol = fld.get("color", (1.0, 1.0, 1.0, 1.0))
                cmds.append(f"{float(fcol[0]):.3f} {float(fcol[1]):.3f} {float(fcol[2]):.3f} rg")
                cmds.append(f"BT /F2 {fsize:.2f} Tf {fx - len(ftxt) * fsize * 0.28:.2f} {fy - fsize * 0.3:.2f} Td ({_pdf_escape(ftxt)}) Tj ET")
            if has_gs:
                cmds.append("Q")

        cmds.append("Q")

        if include_notes and notes_list:
            joined = _pdf_escape("Notes: " + "  |  ".join(notes_list))
            if len(joined) > 130:
                joined = joined[:127] + "..."
            cmds.append("0.82 0.84 0.88 rg")
            cmds.append(f"BT /F1 9 Tf {margin:.2f} 18.00 Td ({joined}) Tj ET")

        stream_bytes = "\n".join(cmds).encode("latin-1", errors="replace")
        cnt_id = next_id
        next_id += 1
        objs[cnt_id] = f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"\nendstream"

        pg_id = next_id
        next_id += 1
        xobj_part = f" /XObject << /Im0 {im_id} 0 R >>" if im_id is not None else ""
        gs_part = (
            " /ExtGState << " + " ".join(f"/{gn} {goid} 0 R" for gn, goid in page_gs.items()) + " >>"
            if page_gs else ""
        )
        objs[pg_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w:.0f} {page_h:.0f}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >>{xobj_part}{gs_part} >> /Contents {cnt_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(pg_id)

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[2] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for oid in range(1, next_id):
        offsets[oid] = len(buf)
        buf.extend(f"{oid} 0 obj\n".encode("ascii"))
        buf.extend(objs[oid])
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {next_id}\n0000000000 65535 f \n".encode("ascii"))
    for oid in range(1, next_id):
        buf.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {next_id} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    _atomic_write_bytes(out_path, bytes(buf))


class DUMB_MB_OT_clear_media_annots(bpy.types.Operator):
    bl_idname = "dumb_mb.clear_media_annots"
    bl_label = "Delete All Annotations"
    bl_description = "Delete all annotations across all frames for the current media item"

    def invoke(self, context, event):
        item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
        if not item or not STATE.get_annotated_frames(item["name"]):
            self.report({"INFO"}, "No annotations on this media item")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=340)

    def draw(self, context):
        item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
        layout = self.layout
        if item:
            cnt = len(STATE.get_annotated_frames(item["name"]))
            disp = item.get("display_name", item["name"])
            layout.label(text=f"Delete all annotations on '{disp}' ({cnt} annotated frame(s))?", icon="ERROR")

    def execute(self, context):
        item = next((it for it in STATE.filtered_items if it["path"] == STATE.selected_path), None)
        if not item:
            return {"CANCELLED"}
        if STATE.clear_media_annots(item["name"]):
            _tag_redraw_all()
            self.report({"INFO"}, f"Deleted all annotations on {item.get('display_name', item['name'])}")
        return {"FINISHED"}


class DUMB_MB_StampFieldItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name="Field")
    value: bpy.props.StringProperty(name="Value")


def _get_active_stamp_ref():
    item, f_idx, _ = STATE.get_active_preview_target()
    if not item:
        return None, None, None
    fdata = STATE.get_frame_annot(item["name"], f_idx, create=False)
    if not fdata:
        return item, fdata, None
    stamps = fdata.get("stamps", ())
    for stmp in stamps:
        if ("stamp", stmp.get("id", "")) in STATE.selected_annot_ids:
            return item, fdata, stmp
    if stamps:
        return item, fdata, stamps[-1]
    return item, fdata, None


def _draw_recent_stamps_menu(self, context):
    layout = self.layout
    if STATE.recent_stamps:
        for sp in STATE.recent_stamps:
            op = layout.operator("dumb_mb.add_recent_stamp", text=os.path.basename(sp), icon="IMAGE_DATA")
            op.filepath = sp
    else:
        row = layout.row()
        row.enabled = False
        row.label(text="No recent stamps")


class DUMB_MB_OT_add_recent_stamp(bpy.types.Operator):
    bl_idname = "dumb_mb.add_recent_stamp"
    bl_label = "Add Recent Stamp"
    bl_description = "Apply a recently used stamp file to the selected item(s)"

    filepath: bpy.props.StringProperty()

    def execute(self, context):
        p = bpy.path.abspath(self.filepath or "").strip()
        if not p or not os.path.isfile(p):
            self.report({"WARNING"}, "Stamp file not found")
            return {"CANCELLED"}
        st_id, _gid = STATE.add_stamp_to_selected(p, pos_id="TL", scale=0.14)
        if st_id:
            STATE.annot_tool = "SELECT"
            STATE.selected_annot_ids = {("stamp", st_id)}
            _tag_redraw_all()
        return {"FINISHED"}


def _draw_stamp_menu(self, context):
    layout = self.layout
    layout.operator("dumb_mb.add_stamp", text="Add Stamp from File...", icon="IMAGE_DATA")
    _item, _fdata, stmp = _get_active_stamp_ref()
    if stmp is not None:
        layout.operator("dumb_mb.edit_stamp", text="Edit Selected Stamp...", icon="GREASEPENCIL")
        layout.separator()
        for pos_id, pos_lbl, sz_val, lbl in (
            ("TL", "Top Left", 0.14, "Small Top Left"),
            ("TR", "Top Right", 0.14, "Small Top Right"),
            ("BL", "Bottom Left", 0.14, "Small Bottom Left"),
            ("BR", "Bottom Right", 0.14, "Small Bottom Right"),
            ("C", "Center", 0.24, "Medium Center"),
        ):
            op = layout.operator("dumb_mb.stamp_preset_pos", text=lbl)
            op.pos_id = pos_id
            op.scale = sz_val
    layout.separator()
    layout.operator("dumb_mb.save_stamped", text="Save Stamped to 'stamped/'", icon="EXPORT")


class DUMB_MB_OT_add_stamp(bpy.types.Operator):
    bl_idname = "dumb_mb.add_stamp"
    bl_label = "Add Stamp"
    bl_description = "Load a layered TIFF or PNG stamp onto selected item(s)"

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.tif;*.tiff;*.png", options={"HIDDEN"})
    size_preset: bpy.props.EnumProperty(
        name="Size",
        items=[("0.14", "Small", ""), ("0.24", "Medium", ""), ("0.38", "Large", "")],
        default="0.14",
    )
    pos_preset: bpy.props.EnumProperty(
        name="Position",
        items=[
            ("TL", "Top Left", ""), ("TC", "Top Center", ""), ("TR", "Top Right", ""),
            ("C", "Center", ""),
            ("BL", "Bottom Left", ""), ("BC", "Bottom Center", ""), ("BR", "Bottom Right", ""),
        ],
        default="TL",
    )

    def invoke(self, context, event):
        if not STATE.get_selected_items() and not STATE.selected_path:
            self.report({"WARNING"}, "Select at least one image first")
            return {"CANCELLED"}
        self.filepath = STATE.folder or os.path.expanduser("~")
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "size_preset")
        layout.prop(self, "pos_preset")

    def execute(self, context):
        spath = bpy.path.abspath(self.filepath or "").strip()
        if not spath or not os.path.isfile(spath):
            self.report({"WARNING"}, "No stamp file selected")
            return {"CANCELLED"}
        st_id, _gid = STATE.add_stamp_to_selected(
            spath, pos_id=self.pos_preset, scale=float(self.size_preset)
        )
        if st_id:
            STATE.annot_tool = "SELECT"
            STATE.selected_annot_ids = {("stamp", st_id)}
            _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_stamp_field_preset(bpy.types.Operator):
    bl_idname = "dumb_mb.stamp_field_preset"
    bl_label = "Fill Stamp Field Preset"
    bl_options = {"INTERNAL"}

    field_idx: bpy.props.IntProperty()
    preset: bpy.props.StringProperty()

    def execute(self, context):
        wm = context.window_manager
        fields = getattr(wm, "dumb_mb_stamp_fields", None)
        if fields is None or self.field_idx < 0 or self.field_idx >= len(fields):
            return {"CANCELLED"}
        item, f_idx, _ = STATE.get_active_preview_target()
        if self.preset == "DATE":
            val = datetime.date.today().strftime("%Y-%m-%d")
        elif self.preset == "FILE":
            val = item.get("display_name", item["name"]) if item else ""
        elif self.preset == "FRAME":
            val = str(f_idx + 1)
        elif self.preset == "RATING":
            val = f"{STATE.get_rating(item['name'])}/5" if item else ""
        else:
            val = ""
        fields[self.field_idx].value = val
        return {"FINISHED"}


class DUMB_MB_OT_stamp_field_renumber(bpy.types.Operator):
    bl_idname = "dumb_mb.stamp_field_renumber"
    bl_label = "Renumber Stamp Field"
    bl_description = "Fill this stamp text field with sequential numbers across all selected items in selection order"
    bl_options = {"INTERNAL"}

    field_idx: bpy.props.IntProperty(default=0, options={"HIDDEN"})
    start_number: bpy.props.IntProperty(name="Start Frame / Number", default=1)
    step: bpy.props.IntProperty(name="Step", default=1, min=1)
    padding: bpy.props.IntProperty(
        name="Zero Padding",
        default=0,
        min=0,
        max=8,
        description="0 = no leading zeros (1, 2, 3); 4 = 0001, 0002, 0003",
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        layout = self.layout
        items = STATE.get_selected_items_in_order()
        layout.label(text=f"Renumber across {len(items)} selected item(s)", icon="LINENUMBERS_ON")
        layout.prop(self, "start_number")
        layout.prop(self, "step")
        layout.prop(self, "padding")

    def execute(self, context):
        _active_item, _fdata, active_stmp = _get_active_stamp_ref()
        if active_stmp is None:
            self.report({"WARNING"}, "No stamp selected")
            return {"CANCELLED"}
        gid = active_stmp.get("group_id", "")
        spath = active_stmp.get("path", "")
        items = STATE.get_selected_items_in_order()
        wm = context.window_manager
        wm_fields = getattr(wm, "dumb_mb_stamp_fields", None)
        for seq_i, it in enumerate(items):
            num = int(self.start_number) + seq_i * int(self.step)
            val = f"{num:0{int(self.padding)}d}" if int(self.padding) > 0 else str(num)
            mdata = STATE.annotations.get(it["name"])
            if mdata:
                for fd in mdata.get("frames", {}).values():
                    for stmp in fd.get("stamps", ()):
                        match = (
                            (stmp is active_stmp)
                            or (gid and stmp.get("group_id") == gid)
                            or (not gid and stmp.get("path") == spath)
                        )
                        if match:
                            flds = stmp.get("fields", [])
                            if 0 <= self.field_idx < len(flds):
                                flds[self.field_idx]["text"] = val
            if it["path"] == STATE.selected_path and wm_fields is not None:
                if 0 <= self.field_idx < len(wm_fields):
                    wm_fields[self.field_idx].value = val
        STATE._renumbered_field_indices.add(int(self.field_idx))
        STATE.save_annotations()
        _tag_redraw_all()
        self.report({"INFO"}, f"Renumbered {len(items)} item(s) starting at {self.start_number}")
        return {"FINISHED"}


class DUMB_MB_OT_stamp_preset_pos(bpy.types.Operator):
    bl_idname = "dumb_mb.stamp_preset_pos"
    bl_label = "Apply Stamp Position & Size Preset"
    bl_options = {"INTERNAL"}

    pos_id: bpy.props.StringProperty(default="TL")
    scale: bpy.props.FloatProperty(default=0.14)

    def execute(self, context):
        item, _fdata, stmp = _get_active_stamp_ref()
        if not item or stmp is None:
            return {"CANCELLED"}
        img_aspect = 1.0
        if STATE.preview_entry is not None:
            _t, sw, sh, _i = STATE.preview_entry
            if sw > 0 and sh > 0:
                img_aspect = float(sw) / float(sh)
        u_p, v_p = _stamp_preset_uv(self.pos_id, self.scale, stmp.get("aspect", 1.0), img_aspect=img_aspect)
        stmp["u"] = u_p
        stmp["v"] = v_p
        stmp["scale"] = float(self.scale)
        stmp["rot"] = 0.0
        STATE.sync_stamp_to_selected(stmp, sync_fields=False)
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_edit_stamp(bpy.types.Operator):
    bl_idname = "dumb_mb.edit_stamp"
    bl_label = "Edit Stamp Fields & Placement"

    opacity: bpy.props.FloatProperty(
        name="Opacity", min=0.05, max=1.0, default=1.0, subtype="FACTOR",
    )
    blend_mode: bpy.props.EnumProperty(
        name="Blend Mode",
        items=[(k, lbl, "") for k, lbl in STAMP_BLEND_MODES],
        default="NORMAL",
    )

    def invoke(self, context, event):
        _item, _fdata, stmp = _get_active_stamp_ref()
        if stmp is None:
            self.report({"WARNING"}, "No stamp selected")
            return {"CANCELLED"}
        STATE._renumbered_field_indices.clear()
        self.opacity = max(0.05, min(1.0, float(stmp.get("opacity", 1.0))))
        cur_b = str(stmp.get("blend", "NORMAL")).upper()
        if cur_b in _STAMP_BLEND_LABEL:
            self.blend_mode = cur_b
        wm = context.window_manager
        col = getattr(wm, "dumb_mb_stamp_fields", None)
        if col is not None:
            col.clear()
            for fld in stmp.get("fields", ()):
                entry = col.add()
                entry.name = str(fld.get("name", "Field"))
                entry.value = str(fld.get("text", ""))
        return wm.invoke_props_dialog(self, width=540)

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        col = getattr(wm, "dumb_mb_stamp_fields", None)
        if col is not None and len(col) > 0:
            layout.label(text="Stamp Text Fields:", icon="FONT_DATA")
            for idx, entry in enumerate(col):
                box = layout.box()
                r_inp = box.row()
                r_inp.scale_y = 1.2
                r_inp.prop(entry, "value", text=entry.name)
                r_pre = box.row(align=True)
                for p_id, p_lbl in (("DATE", "Date"), ("FILE", "File"), ("FRAME", "Fr"), ("RATING", "★")):
                    op = r_pre.operator("dumb_mb.stamp_field_preset", text=p_lbl)
                    op.field_idx = idx
                    op.preset = p_id
                op_rn = r_pre.operator("dumb_mb.stamp_field_renumber", text="Renumber")
                op_rn.field_idx = idx
        else:
            layout.label(text="No text fields in this stamp")
        layout.separator()
        layout.prop(self, "opacity", slider=True)
        layout.prop(self, "blend_mode")
        layout.separator()
        layout.label(text="Position & Size Presets:", icon="CON_LOCLIKE")
        r1 = layout.row(align=True)
        for pos_id, sz_val, lbl in (
            ("TL", 0.14, "Small TL"), ("TR", 0.14, "Small TR"),
            ("BL", 0.14, "Small BL"), ("BR", 0.14, "Small BR"),
        ):
            op = r1.operator("dumb_mb.stamp_preset_pos", text=lbl)
            op.pos_id = pos_id
            op.scale = sz_val
        r2 = layout.row(align=True)
        for pos_id, sz_val, lbl in (
            ("TL", 0.24, "Med TL"), ("C", 0.24, "Med Center"), ("BR", 0.24, "Med BR"), ("BL", 0.38, "Large BL"),
        ):
            op = r2.operator("dumb_mb.stamp_preset_pos", text=lbl)
            op.pos_id = pos_id
            op.scale = sz_val

    def execute(self, context):
        _item, _fdata, stmp = _get_active_stamp_ref()
        if stmp is None:
            return {"CANCELLED"}
        stmp["opacity"] = max(0.05, min(1.0, float(getattr(self, "opacity", stmp.get("opacity", 1.0)))))
        stmp["blend"] = str(getattr(self, "blend_mode", stmp.get("blend", "NORMAL"))).upper()
        wm = context.window_manager
        col = getattr(wm, "dumb_mb_stamp_fields", None)
        if col is not None:
            fields = stmp.get("fields", [])
            for idx, entry in enumerate(col):
                if idx < len(fields):
                    fields[idx]["text"] = entry.value
        STATE.sync_stamp_to_selected(
            stmp,
            sync_fields=True,
            skip_field_indices=STATE._renumbered_field_indices,
        )
        _tag_redraw_all()
        return {"FINISHED"}


def _porter_duff_over_bgra(dst, src, opacity=1.0):
    """Composite a BGRA uint8 scratch layer onto a BGR or BGRA uint8 canvas with opacity."""
    op = max(0.0, min(1.0, float(opacity)))
    if op <= 0.0:
        return dst
    mask = src[:, :, 3] > 0
    if not _np.any(mask):
        return dst
    ys, xs = _np.where(mask)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    s_patch = src[y0:y1, x0:x1]
    sa = (s_patch[:, :, 3:4].astype(_np.float32) / 255.0) * op
    if dst.ndim == 3 and dst.shape[2] == 4:
        da = dst[y0:y1, x0:x1, 3:4].astype(_np.float32) / 255.0
        oa = sa + da * (1.0 - sa)
        safe_a = _np.maximum(oa, 1e-5)
        drgb = dst[y0:y1, x0:x1, :3].astype(_np.float32)
        srgb = s_patch[:, :, :3].astype(_np.float32)
        orgb = (srgb * sa + drgb * da * (1.0 - sa)) / safe_a
        dst[y0:y1, x0:x1, :3] = _np.clip(orgb, 0.0, 255.0).astype(_np.uint8)
        dst[y0:y1, x0:x1, 3:4] = _np.clip(oa * 255.0, 0.0, 255.0).astype(_np.uint8)
    else:
        drgb = dst[y0:y1, x0:x1].astype(_np.float32)
        dst[y0:y1, x0:x1] = _np.clip(
            s_patch[:, :, :3].astype(_np.float32) * sa + drgb * (1.0 - sa), 0.0, 255.0,
        ).astype(_np.uint8)
    return dst


def _blend_rgb_f32(dst_01, src_01, mode):
    """Apply Photoshop-style transfer mode on [0..1] float32 RGB/BGR arrays."""
    m = str(mode or "NORMAL").upper()
    if m == "MULTIPLY":
        return dst_01 * src_01
    if m == "SCREEN":
        return 1.0 - (1.0 - dst_01) * (1.0 - src_01)
    if m == "ADD":
        return _np.clip(dst_01 + src_01, 0.0, 1.0)
    if m == "OVERLAY":
        return _np.where(
            dst_01 < 0.5,
            2.0 * dst_01 * src_01,
            1.0 - 2.0 * (1.0 - dst_01) * (1.0 - src_01),
        )
    return src_01


def _draw_stamp_fields_on_bgra(st_buf, fields, sw, sh):
    """Render stamp text fields onto unrotated BGRA uint8 buffer using TIFF font/color/size."""
    if not fields:
        return st_buf
    try:
        from PIL import Image, ImageDraw, ImageFont
        pil_rgba = Image.fromarray(st_buf[:, :, [2, 1, 0, 3]], mode="RGBA")
        draw = ImageDraw.Draw(pil_rgba)
        for fld in fields:
            ftxt = str(fld.get("text", "")).strip()
            if not ftxt:
                continue
            fx = float(fld.get("u", 0.5)) * sw
            fy = (1.0 - float(fld.get("v", 0.5))) * sh
            f_px = max(8, int(round(float(fld.get("h_frac", 0.16)) * sh)))
            fpath = fld.get("font_path") or _resolve_system_font(fld.get("font_name", ""))
            font = None
            if fpath and os.path.isfile(fpath):
                try:
                    font = ImageFont.truetype(fpath, f_px)
                except Exception:
                    font = None
            if font is None:
                fallback_fp = _resolve_system_font("Arial")
                if fallback_fp and os.path.isfile(fallback_fp):
                    try:
                        font = ImageFont.truetype(fallback_fp, f_px)
                    except Exception:
                        font = None
            if font is None:
                font = ImageFont.load_default()
            fcol = fld.get("color", (1.0, 1.0, 1.0, 1.0))
            rgba_c = (
                int(max(0, min(255, float(fcol[0]) * 255))),
                int(max(0, min(255, float(fcol[1]) * 255))),
                int(max(0, min(255, float(fcol[2]) * 255))),
                int(max(0, min(255, (float(fcol[3]) if len(fcol) >= 4 else 1.0) * 255))),
            )
            al = str(fld.get("align", "CENTER")).upper()
            anc = "lm" if al == "LEFT" else ("rm" if al == "RIGHT" else "mm")
            draw.text((fx, fy), ftxt, font=font, fill=rgba_c, anchor=anc)
        out_rgba = _np.array(pil_rgba, dtype=_np.uint8)
        return _np.ascontiguousarray(out_rgba[:, :, [2, 1, 0, 3]])
    except Exception:
        for fld in fields:
            ftxt = str(fld.get("text", "")).strip()
            if not ftxt:
                continue
            fx = float(fld.get("u", 0.5)) * sw
            fy = (1.0 - float(fld.get("v", 0.5))) * sh
            f_px = max(10.0, float(fld.get("h_frac", 0.16)) * sh)
            font_scale = max(0.35, f_px / 24.0)
            thick = max(1, int(round(font_scale * 1.8)))
            (tw_p, th_p), _ = _cv2.getTextSize(ftxt, _cv2.FONT_HERSHEY_SIMPLEX, font_scale, thick)
            al = str(fld.get("align", "CENTER")).upper()
            tx = int(round(fx if al == "LEFT" else (fx - tw_p if al == "RIGHT" else fx - tw_p * 0.5)))
            ty = int(round(fy + th_p * 0.45))
            fcol = fld.get("color", (1.0, 1.0, 1.0, 1.0))
            bgra_c = (
                int(max(0, min(255, float(fcol[2]) * 255))),
                int(max(0, min(255, float(fcol[1]) * 255))),
                int(max(0, min(255, float(fcol[0]) * 255))),
                int(max(0, min(255, (float(fcol[3]) if len(fcol) >= 4 else 1.0) * 255))),
            )
            _cv2.putText(st_buf, ftxt, (tx, ty), _cv2.FONT_HERSHEY_SIMPLEX, font_scale, bgra_c, thick, _cv2.LINE_AA)
        return st_buf


def _composite_stamps_on_bgra(canvas, stamps, is_transparent_overlay=False):
    """Composite stamp images & text fields onto a uint8 BGR or BGRA canvas."""
    if not stamps:
        return canvas
    H, W = canvas.shape[:2]
    has_alpha = (canvas.ndim == 3 and canvas.shape[2] == 4)
    for stmp in stamps:
        asset = _load_stamp_asset(stmp.get("path", ""))
        rgba_f32 = asset.get("rgba")
        st_op = max(0.0, min(1.0, float(stmp.get("opacity", 1.0))))
        st_blend = str(stmp.get("blend", "NORMAL")).upper()
        if st_op <= 0.0:
            continue
        sw = max(8, int(round(float(stmp.get("scale", 0.14)) * W)))
        sh = max(8, int(round(sw * float(stmp.get("aspect", 1.0)))))
        cx = float(stmp.get("u", 0.5)) * W
        cy = (1.0 - float(stmp.get("v", 0.5))) * H
        rot = float(stmp.get("rot", 0.0))

        fields = [f for f in stmp.get("fields", ()) if str(f.get("text", "")).strip()]
        if rgba_f32 is not None:
            st_bgra = _np.ascontiguousarray(
                _np.clip(rgba_f32[::-1, :, [2, 1, 0, 3]] * 255.0, 0.0, 255.0).astype(_np.uint8)
            )
            st_buf = _cv2.resize(st_bgra, (sw, sh), interpolation=_cv2.INTER_AREA)
        elif fields:
            st_buf = _np.zeros((sh, sw, 4), dtype=_np.uint8)
        else:
            st_buf = None

        if st_buf is not None:
            if fields:
                st_buf = _draw_stamp_fields_on_bgra(st_buf, fields, sw, sh)
            if abs(rot) > 1e-4:
                M = _cv2.getRotationMatrix2D((sw * 0.5, sh * 0.5), math.degrees(rot), 1.0)
                cos_r, sin_r = abs(M[0, 0]), abs(M[0, 1])
                nw = max(1, int(sh * sin_r + sw * cos_r))
                nh = max(1, int(sh * cos_r + sw * sin_r))
                M[0, 2] += (nw * 0.5) - sw * 0.5
                M[1, 2] += (nh * 0.5) - sh * 0.5
                st_buf = _cv2.warpAffine(st_buf, M, (nw, nh), flags=_cv2.INTER_LINEAR, borderValue=(0, 0, 0, 0))
            rh, rw = st_buf.shape[:2]
            x0 = int(round(cx - rw * 0.5))
            y0 = int(round(cy - rh * 0.5))
            x1, y1 = min(W, x0 + rw), min(H, y0 + rh)
            ix0, iy0 = max(0, x0), max(0, y0)
            if x1 > ix0 and y1 > iy0:
                sx0, sy0 = ix0 - x0, iy0 - y0
                sx1, sy1 = sx0 + (x1 - ix0), sy0 + (y1 - iy0)
                patch = st_buf[sy0:sy1, sx0:sx1]
                alpha = (patch[:, :, 3:4].astype(_np.float32) / 255.0) * st_op
                if has_alpha:
                    dst_a = canvas[iy0:y1, ix0:x1, 3:4].astype(_np.float32) / 255.0
                    out_a = alpha + dst_a * (1.0 - alpha)
                    safe_a = _np.maximum(out_a, 1e-5)
                    dst_rgb = canvas[iy0:y1, ix0:x1, :3].astype(_np.float32)
                    src_rgb = patch[:, :, :3].astype(_np.float32)
                    out_rgb = (src_rgb * alpha + dst_rgb * dst_a * (1.0 - alpha)) / safe_a
                    canvas[iy0:y1, ix0:x1, :3] = _np.clip(out_rgb, 0.0, 255.0).astype(_np.uint8)
                    canvas[iy0:y1, ix0:x1, 3:4] = _np.clip(out_a * 255.0, 0.0, 255.0).astype(_np.uint8)
                else:
                    dst = canvas[iy0:y1, ix0:x1].astype(_np.float32)
                    src_f = patch[:, :, :3].astype(_np.float32)
                    if st_blend != "NORMAL":
                        src_f = _blend_rgb_f32(dst / 255.0, src_f / 255.0, st_blend) * 255.0
                    canvas[iy0:y1, ix0:x1] = _np.clip(
                        src_f * alpha + dst * (1.0 - alpha), 0.0, 255.0,
                    ).astype(_np.uint8)
    return canvas


def _composite_stamps_on_bgr(bgr, stamps):
    out_img = bgr.copy()
    return _composite_stamps_on_bgra(out_img, stamps)


def _render_stamps_overlay_png(stamps, width, height, dest_png_path):
    if _cv2 is None or _np is None or not stamps:
        return False
    w = max(16, int(width))
    h = max(16, int(height))
    canvas = _np.zeros((h, w, 4), dtype=_np.uint8)
    _composite_stamps_on_bgra(canvas, stamps, is_transparent_overlay=True)
    ok, enc = _cv2.imencode(".png", canvas)
    if not ok:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dest_png_path)), exist_ok=True)
    _atomic_write_bytes(dest_png_path, enc.tobytes())
    return True


def _render_burnin_filename_png(label, width, height, pos_id, dest_png_path):
    """Render a corner filename pill onto a transparent BGRA PNG for VSE burn-in."""
    if _cv2 is None or _np is None or not label:
        return False
    w = max(16, int(width))
    h = max(16, int(height))
    canvas = _np.zeros((h, w, 4), dtype=_np.uint8)
    font = _cv2.FONT_HERSHEY_DUPLEX
    f_scale = max(0.45, (h / 1080.0) * 0.85)
    thick = max(1, int(round(h / 720.0)))
    txt = str(label)
    (tw, th), baseline = _cv2.getTextSize(txt, font, f_scale, thick)
    pad_x = max(8, int(round(w * 0.015)))
    pad_y = max(6, int(round(h * 0.015)))
    mx = max(8, int(round(h * 0.012)))
    my = max(5, int(round(h * 0.008)))
    box_w = tw + mx * 2
    box_h = th + baseline + my * 2
    pid = str(pos_id or "BL").upper()
    if pid in ("BR", "TR"):
        bx1 = max(box_w, w - pad_x)
        bx0 = max(0, bx1 - box_w)
    else:
        bx0 = min(pad_x, max(0, w - box_w))
        bx1 = min(w, bx0 + box_w)
    if pid in ("TL", "TR"):
        by0 = min(pad_y, max(0, h - box_h))
        by1 = min(h, by0 + box_h)
    else:
        by1 = max(box_h, h - pad_y)
        by0 = max(0, by1 - box_h)
    _cv2.rectangle(canvas, (bx0, by0), (bx1, by1), (0, 0, 0, 175), -1)
    tx = bx0 + mx
    ty = by0 + my + th
    _cv2.putText(canvas, txt, (tx, ty), font, f_scale, (255, 255, 255, 255), thick, _cv2.LINE_AA)
    ok, enc = _cv2.imencode(".png", canvas)
    if not ok:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dest_png_path)), exist_ok=True)
    _atomic_write_bytes(dest_png_path, enc.tobytes())
    return True


def _composite_annots_on_bgra(canvas, strokes, texts):
    """Draw vector strokes and text annotations onto a uint8 BGRA canvas with opacity."""
    if _cv2 is None or _np is None:
        return canvas
    H, W = canvas.shape[:2]
    scale_u = max(1.0, min(W, H) / 720.0)
    for st in strokes or ():
        stype = st.get("type", "PEN")
        col = st.get("color", (1.0, 0.2, 0.2, 1.0))
        st_op = max(0.0, min(1.0, float(col[3]) if len(col) >= 4 else 1.0))
        if st_op <= 0.0:
            continue
        bgra = (
            int(max(0, min(255, col[2] * 255))),
            int(max(0, min(255, col[1] * 255))),
            int(max(0, min(255, col[0] * 255))),
            255,
        )
        thick = max(1, int(round(float(st.get("width", 3.0)) * scale_u)))
        pts_px = [
            (int(round(p[0] * W)), int(round((1.0 - p[1]) * H)))
            for p in st.get("pts", ())
        ]
        if not pts_px:
            continue
        target = _np.zeros((H, W, 4), dtype=_np.uint8) if st_op < 0.999 else canvas
        if stype in ("PEN", "POLY"):
            if len(pts_px) == 1:
                _cv2.circle(target, pts_px[0], max(1, thick // 2), bgra, -1, _cv2.LINE_AA)
            else:
                arr = _np.array(pts_px, dtype=_np.int32).reshape((-1, 1, 2))
                _cv2.polylines(target, [arr], False, bgra, thick, _cv2.LINE_AA)
        elif stype == "ARROW" and len(pts_px) >= 2:
            _cv2.arrowedLine(target, pts_px[0], pts_px[-1], bgra, thick, _cv2.LINE_AA, tipLength=0.12)
        elif stype == "RECT" and len(pts_px) >= 2:
            x0, y0 = pts_px[0]
            x1, y1 = pts_px[-1]
            _cv2.rectangle(target, (min(x0, x1), min(y0, y1)), (max(x0, x1), max(y0, y1)), bgra, thick, _cv2.LINE_AA)
        if st_op < 0.999:
            _porter_duff_over_bgra(canvas, target, st_op)

    for tobj in texts or ():
        txt = str(tobj.get("text", "")).strip()
        if not txt:
            continue
        col = tobj.get("color", (1.0, 0.2, 0.2, 1.0))
        t_op = max(0.0, min(1.0, float(col[3]) if len(col) >= 4 else 1.0))
        if t_op <= 0.0:
            continue
        bgra = (
            int(max(0, min(255, col[2] * 255))),
            int(max(0, min(255, col[1] * 255))),
            int(max(0, min(255, col[0] * 255))),
            255,
        )
        tsize = float(tobj.get("size", 16.0)) * scale_u
        font_scale = max(0.4, tsize / 26.0)
        t_thick = max(1, int(round(font_scale * 1.8)))
        (tw, th), _ = _cv2.getTextSize(txt, _cv2.FONT_HERSHEY_SIMPLEX, font_scale, t_thick)
        tx = int(round(float(tobj.get("u", 0.5)) * W))
        ty = int(round((1.0 - float(tobj.get("v", 0.5))) * H))
        pad = max(4, int(round(6 * scale_u)))
        target = _np.zeros((H, W, 4), dtype=_np.uint8) if t_op < 0.999 else canvas
        _cv2.rectangle(target, (tx - pad, ty - th - pad), (tx + tw + pad, ty + pad), (12, 12, 16, 200), -1)
        _cv2.rectangle(target, (tx - pad, ty - th - pad), (tx + tw + pad, ty + pad), bgra, max(1, int(round(scale_u))), _cv2.LINE_AA)
        _cv2.putText(target, txt, (tx, ty), _cv2.FONT_HERSHEY_SIMPLEX, font_scale, bgra, t_thick, _cv2.LINE_AA)
        if t_op < 0.999:
            _porter_duff_over_bgra(canvas, target, t_op)
    return canvas


def _render_annot_overlay_png(fdata, width, height, dest_png_path):
    if _cv2 is None or _np is None or not fdata:
        return False
    strokes = fdata.get("strokes", ())
    texts = fdata.get("texts", ())
    stamps = fdata.get("stamps", ())
    if not strokes and not texts and not stamps:
        return False
    w = max(16, int(width))
    h = max(16, int(height))
    canvas = _np.zeros((h, w, 4), dtype=_np.uint8)
    _composite_annots_on_bgra(canvas, strokes, texts)
    _composite_stamps_on_bgra(canvas, stamps, is_transparent_overlay=True)
    ok, enc = _cv2.imencode(".png", canvas)
    if not ok:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dest_png_path)), exist_ok=True)
    _atomic_write_bytes(dest_png_path, enc.tobytes())
    return True


def _render_burnin_filename_png(label, width, height, pos_id, dest_png_path):
    """Render a corner filename pill onto a transparent BGRA PNG for VSE burn-in."""
    if _cv2 is None or _np is None or not label:
        return False
    w = max(16, int(width))
    h = max(16, int(height))
    canvas = _np.zeros((h, w, 4), dtype=_np.uint8)
    font = _cv2.FONT_HERSHEY_DUPLEX
    f_scale = max(0.45, (h / 1080.0) * 0.85)
    thick = max(1, int(round(h / 720.0)))
    txt = str(label)
    (tw, th), baseline = _cv2.getTextSize(txt, font, f_scale, thick)
    pad_x = max(8, int(round(w * 0.015)))
    pad_y = max(6, int(round(h * 0.015)))
    mx = max(8, int(round(h * 0.012)))
    my = max(5, int(round(h * 0.008)))
    box_w = tw + mx * 2
    box_h = th + baseline + my * 2
    pid = str(pos_id or "BL").upper()
    if pid in ("BR", "TR"):
        bx1 = max(box_w, w - pad_x)
        bx0 = max(0, bx1 - box_w)
    else:
        bx0 = min(pad_x, max(0, w - box_w))
        bx1 = min(w, bx0 + box_w)
    if pid in ("TL", "TR"):
        by0 = min(pad_y, max(0, h - box_h))
        by1 = min(h, by0 + box_h)
    else:
        by1 = max(box_h, h - pad_y)
        by0 = max(0, by1 - box_h)
    _cv2.rectangle(canvas, (bx0, by0), (bx1, by1), (0, 0, 0, 175), -1)
    tx = bx0 + mx
    ty = by0 + my + th
    _cv2.putText(canvas, txt, (tx, ty), font, f_scale, (255, 255, 255, 255), thick, _cv2.LINE_AA)
    ok, enc = _cv2.imencode(".png", canvas)
    if not ok:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dest_png_path)), exist_ok=True)
    _atomic_write_bytes(dest_png_path, enc.tobytes())
    return True


def _read_sequence_frame_bgr(f_path):
    if _cv2 is None or _np is None:
        return None
    f_ext = os.path.splitext(f_path)[1].lower()
    if f_ext in HDR_EXTS:
        res = _read_hdr_tonemapped_rgba(f_path, max_dim=4096)
        if res is not None:
            mapped, _, _ = res
            return (_np.clip(mapped[::-1, :, 2::-1], 0.0, 1.0) * 255.0).astype(_np.uint8)
        return None
    try:
        data = _np.fromfile(f_path, dtype=_np.uint8)
        frm = _cv2.imdecode(data, _cv2.IMREAD_UNCHANGED)
        if frm is not None:
            if frm.ndim == 2:
                return _cv2.cvtColor(frm, _cv2.COLOR_GRAY2BGR)
            if frm.shape[2] == 4:
                return _cv2.cvtColor(frm, _cv2.COLOR_BGRA2BGR)
            return frm
    except Exception:
        pass
    return None


def _render_stamped_video_to_disk(item, dest_path):
    if _cv2 is None or _np is None:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    mname = item["name"]
    written = 0
    writer = None
    cap = None
    try:
        if item.get("is_video"):
            cap = _cv2.VideoCapture(item["path"])
            if not cap or not cap.isOpened():
                return False
            fps = float(cap.get(_cv2.CAP_PROP_FPS) or 24.0)
            if fps <= 0.0:
                fps = 24.0
            w = int(cap.get(_cv2.CAP_PROP_FRAME_WIDTH) or 0)
            h = int(cap.get(_cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            fourcc = _cv2.VideoWriter_fourcc(*"mp4v")
            f_idx = 0
            while True:
                ok, frm = cap.read()
                if not ok or frm is None:
                    break
                if frm.ndim == 2:
                    frm = _cv2.cvtColor(frm, _cv2.COLOR_GRAY2BGR)
                elif frm.shape[2] == 4:
                    frm = _cv2.cvtColor(frm, _cv2.COLOR_BGRA2BGR)
                if writer is None:
                    if w <= 0 or h <= 0:
                        h, w = frm.shape[:2]
                    writer = _cv2.VideoWriter(dest_path, fourcc, fps, (w, h))
                    if not writer.isOpened():
                        return False
                stamps = [
                    s for _sf, _ef, fd in STATE.get_active_annots(mname, f_idx)
                    for s in fd.get("stamps", ())
                ]
                out_frm = _composite_stamps_on_bgr(frm, stamps) if stamps else frm
                if out_frm.shape[1] != w or out_frm.shape[0] != h:
                    out_frm = _cv2.resize(out_frm, (w, h), interpolation=_cv2.INTER_AREA)
                writer.write(out_frm)
                written += 1
                f_idx += 1
        elif item.get("is_sequence"):
            frames = item.get("frames") or ()
            if not frames:
                return False
            fps = float((STATE.annotations.get(mname) or {}).get("fps") or 24.0)
            if fps <= 0.0:
                fps = 24.0
            fourcc = _cv2.VideoWriter_fourcc(*"mp4v")
            w, h = 0, 0
            for f_idx, f_path in enumerate(frames):
                frm = _read_sequence_frame_bgr(f_path)
                if frm is None:
                    continue
                if writer is None:
                    h, w = frm.shape[:2]
                    writer = _cv2.VideoWriter(dest_path, fourcc, fps, (w, h))
                    if not writer.isOpened():
                        return False
                stamps = [
                    s for _sf, _ef, fd in STATE.get_active_annots(mname, f_idx)
                    for s in fd.get("stamps", ())
                ]
                out_frm = _composite_stamps_on_bgr(frm, stamps) if stamps else frm
                if out_frm.shape[1] != w or out_frm.shape[0] != h:
                    out_frm = _cv2.resize(out_frm, (w, h), interpolation=_cv2.INTER_AREA)
                writer.write(out_frm)
                written += 1
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        if writer is not None:
            try:
                writer.release()
            except Exception:
                pass
    return written > 0 and os.path.isfile(dest_path)


def _render_stamped_image_to_disk(item, frame_idx, stamps, dest_path):
    if _cv2 is None or _np is None:
        return False
    bgr = None
    path = item["path"]
    if item.get("is_video"):
        fc, _, _, _ = STATE.decoder.get_meta(path)
        f_clamped = max(0, min(max(0, fc - 1), int(frame_idx)))
        t = (f_clamped / (fc - 1)) if fc > 1 else 0.0
        res = STATE.decoder.decode_frame_bgr(path, t, max_dim=4096, frame_idx=f_clamped)
        if res is not None:
            bgr = res[0]
    else:
        frames = item.get("frames") or (path,)
        f_clamped = max(0, min(len(frames) - 1, int(frame_idx)))
        bgr = _read_sequence_frame_bgr(frames[f_clamped])
    if bgr is None:
        return False

    out_img = _composite_stamps_on_bgr(bgr, stamps)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    ext = os.path.splitext(dest_path)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"):
        ext = ".png"
        dest_path = os.path.splitext(dest_path)[0] + ".png"
    ok, enc = _cv2.imencode(ext, out_img)
    if not ok:
        return False
    _atomic_write_bytes(dest_path, enc.tobytes())
    return True


class DUMB_MB_OT_save_stamped(bpy.types.Operator):
    bl_idname = "dumb_mb.save_stamped"
    bl_label = "Save Stamped Media"
    bl_description = "Save stamped copies of selected (or all stamped) images and videos into a 'stamped' subfolder"

    def execute(self, context):
        if not STATE.folder:
            self.report({"WARNING"}, "No folder loaded")
            return {"CANCELLED"}
        targets = STATE.get_selected_items_in_order()
        if not targets:
            targets = list(STATE.filtered_items)
        out_dir = os.path.join(STATE.folder, "stamped")
        saved = 0
        for it in targets:
            mname = it["name"]
            ranges = STATE.get_annot_ranges(mname)
            has_stamps = any(fd.get("stamps") for _sf, _ef, fd in ranges)
            if not has_stamps:
                continue
            if it.get("is_video") or it.get("is_sequence"):
                stem = os.path.splitext(mname)[0].rstrip("#._-") or "video"
                out_path = os.path.join(out_dir, f"{stem}_stamped.mp4")
                if _render_stamped_video_to_disk(it, out_path):
                    saved += 1
            else:
                stamps = []
                for _sf, _ef, fd in ranges:
                    stamps.extend(fd.get("stamps", ()))
                if not stamps:
                    continue
                base, ext = os.path.splitext(mname)
                out_ext = ext if ext.lower() in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp") else ".png"
                out_name = f"{base}_stamped{out_ext}"
                if _render_stamped_image_to_disk(it, 0, stamps, os.path.join(out_dir, out_name)):
                    saved += 1
        if saved == 0:
            self.report({"WARNING"}, "No stamped items found to save (or OpenCV unavailable)")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Saved {saved} stamped item(s) to stamped/")
        return {"FINISHED"}


class DUMB_MB_OT_export_pdf(bpy.types.Operator):
    bl_idname = "dumb_mb.export_pdf"
    bl_label = "Export PDF"
    bl_description = "Export annotated frames with vector drawings and notes to a PDF"

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.pdf", options={"HIDDEN"})
    scope: bpy.props.EnumProperty(
        name="Scope",
        items=[
            ("SELECTED", "Selected Item(s)", "Export annotated frames from selected item(s)"),
            ("FOLDER", "Entire Folder", "Export all annotated frames in the current folder"),
        ],
        default="SELECTED",
    )
    max_dim: bpy.props.EnumProperty(
        name="Image Resolution",
        items=[
            ("1280", "1280 px", "Compact file size"),
            ("1920", "1920 px", "Full HD (recommended)"),
            ("2560", "2560 px", "High resolution"),
        ],
        default="1920",
    )
    jpeg_quality: bpy.props.IntProperty(name="JPEG Quality", min=50, max=98, default=88)
    include_notes: bpy.props.BoolProperty(name="Include Notes Footer", default=True)

    def invoke(self, context, event):
        if not STATE.annotations:
            self.report({"WARNING"}, "No annotations found in this folder")
            return {"CANCELLED"}
        base_dir = STATE.folder or os.path.expanduser("~")
        sel = STATE.get_selected_items()
        if len(sel) == 1:
            stem = os.path.splitext(sel[0]["name"])[0].rstrip("#._-") or "review"
            fname = f"{stem}_notes.pdf"
        else:
            fname = "review_notes.pdf"
        self.filepath = os.path.join(base_dir, fname)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "scope")
        layout.prop(self, "max_dim")
        layout.prop(self, "jpeg_quality")
        layout.prop(self, "include_notes")

    def _finish_pdf_export(self, context, out_path, pages):
        wm = getattr(context, "window_manager", None)
        if getattr(self, "_pdf_timer", None) is not None and wm is not None and hasattr(wm, "event_timer_remove"):
            try:
                wm.event_timer_remove(self._pdf_timer)
            except Exception:
                pass
            self._pdf_timer = None
        try:
            if wm is not None and hasattr(wm, "progress_end"):
                wm.progress_end()
        except Exception:
            pass
        STATE.export_progress = None
        _tag_redraw_all()
        if pages is None:
            return {"CANCELLED"}
        try:
            _write_annotated_pdf(out_path, pages, include_notes=self.include_notes)
        except Exception as e:
            self.report({"ERROR"}, f"PDF export failed: {e}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Exported {len(pages)} annotated frame(s) to {os.path.basename(out_path)}")
        return {"FINISHED"}

    def modal(self, context, event):
        wm = getattr(context, "window_manager", None)
        if event.type == "ESC":
            self._finish_pdf_export(context, self._pdf_out_path, None)
            self.report({"WARNING"}, "PDF export cancelled")
            return {"CANCELLED"}
        if event.type == "TIMER":
            if self._pdf_idx < len(self._pdf_tasks):
                item, mname, fps, rating, title, f_idx, fdata = self._pdf_tasks[self._pdf_idx]
                jbytes, iw, ih = _extract_frame_jpeg(item, f_idx, max_dim=self._pdf_max_dim, quality=self.jpeg_quality)
                self._pdf_pages.append({
                    "title": title,
                    "frame": f_idx,
                    "timecode": fdata.get("timecode") or _frame_to_timecode(f_idx, fps),
                    "rating": rating,
                    "jpeg": jbytes,
                    "w": iw,
                    "h": ih,
                    "strokes": list(fdata.get("strokes", ())),
                    "texts": list(fdata.get("texts", ())),
                    "stamps": list(fdata.get("stamps", ())),
                })
                self._pdf_idx += 1
                tot = len(self._pdf_tasks) + 1
                STATE.export_progress = {
                    "label": "Exporting PDF",
                    "current": self._pdf_idx,
                    "total": tot,
                    "detail": f"Frame {self._pdf_idx} / {len(self._pdf_tasks)}",
                }
                if wm is not None and hasattr(wm, "progress_update"):
                    try:
                        wm.progress_update(self._pdf_idx)
                    except Exception:
                        pass
                _tag_redraw_all()
                return {"RUNNING_MODAL"}
            STATE.export_progress = {
                "label": "Exporting PDF",
                "current": len(self._pdf_tasks),
                "total": len(self._pdf_tasks) + 1,
                "detail": "Writing PDF...",
            }
            _tag_redraw_all()
            return self._finish_pdf_export(context, self._pdf_out_path, self._pdf_pages)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        out_path = bpy.path.abspath(self.filepath or "").strip()
        if not out_path:
            self.report({"WARNING"}, "No output PDF path specified")
            return {"CANCELLED"}
        if not out_path.lower().endswith(".pdf"):
            out_path += ".pdf"

        if self.scope == "SELECTED":
            targets = STATE.get_selected_items()
            if not targets:
                targets = list(STATE.filtered_items)
        else:
            targets = list(STATE.all_items)

        tasks = []
        max_dim = int(self.max_dim)
        for item in targets:
            mname = item["name"]
            frames = STATE.get_annotated_frames(mname)
            if not frames:
                continue
            fps = float((STATE.annotations.get(mname) or {}).get("fps") or 24.0)
            rating = STATE.get_rating(mname)
            title = item.get("display_name", mname)
            for f_idx in frames:
                fdata = STATE.get_frame_annot(mname, f_idx, create=False)
                if not fdata:
                    continue
                tasks.append((item, mname, fps, rating, title, f_idx, fdata))

        if not tasks:
            self.report({"WARNING"}, "No annotated frames found to export")
            return {"CANCELLED"}

        wm = getattr(context, "window_manager", None)
        tot = len(tasks) + 1
        STATE.export_progress = {
            "label": "Exporting PDF",
            "current": 0,
            "total": tot,
            "detail": f"0 / {len(tasks)}",
        }
        if wm is not None and hasattr(wm, "progress_begin"):
            try:
                wm.progress_begin(0, tot)
            except Exception:
                pass

        if (
            getattr(context, "window", None) is not None
            and wm is not None
            and hasattr(wm, "event_timer_add")
            and hasattr(wm, "modal_handler_add")
        ):
            self._pdf_tasks = tasks
            self._pdf_pages = []
            self._pdf_idx = 0
            self._pdf_out_path = out_path
            self._pdf_max_dim = max_dim
            self._pdf_timer = wm.event_timer_add(0.005, window=context.window)
            wm.modal_handler_add(self)
            _tag_redraw_all()
            return {"RUNNING_MODAL"}

        pages = []
        try:
            for idx, (item, mname, fps, rating, title, f_idx, fdata) in enumerate(tasks, start=1):
                jbytes, iw, ih = _extract_frame_jpeg(item, f_idx, max_dim=max_dim, quality=self.jpeg_quality)
                pages.append({
                    "title": title,
                    "frame": f_idx,
                    "timecode": fdata.get("timecode") or _frame_to_timecode(f_idx, fps),
                    "rating": rating,
                    "jpeg": jbytes,
                    "w": iw,
                    "h": ih,
                    "strokes": list(fdata.get("strokes", ())),
                    "texts": list(fdata.get("texts", ())),
                    "stamps": list(fdata.get("stamps", ())),
                })
                STATE.export_progress = {
                    "label": "Exporting PDF",
                    "current": idx,
                    "total": tot,
                    "detail": f"Frame {idx} / {len(tasks)}",
                }
                if wm is not None and hasattr(wm, "progress_update"):
                    try:
                        wm.progress_update(idx)
                    except Exception:
                        pass
            _write_annotated_pdf(out_path, pages, include_notes=self.include_notes)
        except Exception as e:
            self.report({"ERROR"}, f"PDF export failed: {e}")
            return {"CANCELLED"}
        finally:
            try:
                if wm is not None and hasattr(wm, "progress_end"):
                    wm.progress_end()
            except Exception:
                pass
            STATE.export_progress = None
            _tag_redraw_all()

        self.report({"INFO"}, f"Exported {len(pages)} annotated frame(s) to {os.path.basename(out_path)}")
        return {"FINISHED"}


_MP4_EXPORT_JOB = None


def _vse_new_movie(strips, name, filepath, channel, frame_start):
    try:
        return strips.new_movie(name=name, filepath=filepath, channel=channel, frame_start=frame_start, fit_method="FIT")
    except TypeError:
        return strips.new_movie(name=name, filepath=filepath, channel=channel, frame_start=frame_start)


def _vse_new_image(strips, name, filepath, channel, frame_start):
    try:
        return strips.new_image(name=name, filepath=filepath, channel=channel, frame_start=frame_start, fit_method="FIT")
    except TypeError:
        return strips.new_image(name=name, filepath=filepath, channel=channel, frame_start=frame_start)


def _mp4_on_render_write(scene, depsgraph=None):
    job = _MP4_EXPORT_JOB
    if not job or scene != job.get("scene"):
        return
    start_f = int(job["start_frame"])
    tot = max(1, int(job["total_frames"]))
    cur = max(1, min(tot, int(getattr(scene, "frame_current", start_f)) - start_f + 1))
    STATE.export_progress = {
        "label": "Exporting MP4",
        "current": cur,
        "total": tot,
        "detail": f"Frame {cur} / {tot}",
    }
    wm = job.get("wm")
    if wm is not None and hasattr(wm, "progress_update"):
        try:
            wm.progress_update(cur)
        except Exception:
            pass
    _tag_redraw_all()


def _cleanup_mp4_export_job():
    global _MP4_EXPORT_JOB
    job = _MP4_EXPORT_JOB
    _MP4_EXPORT_JOB = None
    if not job:
        return
    handlers = getattr(getattr(bpy, "app", None), "handlers", None)
    if handlers is not None:
        for hname, fn in (
            ("render_write", _mp4_on_render_write),
            ("render_complete", _mp4_on_render_done),
            ("render_cancel", _mp4_on_render_done),
        ):
            hlist = getattr(handlers, hname, None)
            if hlist is not None:
                while fn in hlist:
                    hlist.remove(fn)
    wm = job.get("wm")
    if wm is not None and hasattr(wm, "progress_end"):
        try:
            wm.progress_end()
        except Exception:
            pass
    STATE.export_progress = None
    tmp_scene = job.get("scene")
    if tmp_scene is not None:
        try:
            bpy.data.scenes.remove(tmp_scene)
        except Exception:
            pass
    for tf in job.get("temp_files", ()):
        try:
            if os.path.isfile(tf):
                os.remove(tf)
        except Exception:
            pass
    _tag_redraw_all()


def _mp4_on_render_done(scene, depsgraph=None):
    job = _MP4_EXPORT_JOB
    if not job or scene != job.get("scene"):
        return
    _cleanup_mp4_export_job()


class DUMB_MB_OT_save_as_mp4(bpy.types.Operator):
    bl_idname = "dumb_mb.save_as_mp4"
    bl_label = "Save as MP4"
    bl_description = "Export selected media item(s) sequentially as a single MP4 video"

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mp4", options={"HIDDEN"})
    quality: bpy.props.EnumProperty(
        name="Quality",
        items=[
            ("PERC_LOSSLESS", "Perceptually Lossless", "Highest quality (largest file)"),
            ("HIGH", "High", "High quality H.264"),
            ("MEDIUM", "Medium", "Balanced quality and file size"),
            ("LOW", "Low", "Smaller file size"),
            ("LOWEST", "Lowest", "Smallest file size"),
        ],
        default="HIGH",
    )
    fps: bpy.props.IntProperty(name="FPS", min=1, max=120, default=24)
    image_hold_sec: bpy.props.FloatProperty(name="Still Duration (s)", min=0.1, max=60.0, default=3.0)
    include_audio: bpy.props.BoolProperty(name="Include Audio", default=True)
    include_stamps: bpy.props.BoolProperty(
        name="Burn-In Stamps & Annotations",
        default=True,
        description="Composite any stamps and annotations onto exported video/image strips",
    )
    burn_timecode: bpy.props.BoolProperty(
        name="Burn-In Timecode & Frame",
        default=False,
        description="Burn sequence timecode and frame number into the exported MP4",
    )
    burn_filename: bpy.props.BoolProperty(
        name="Burn-In Filename",
        default=False,
        description="Burn each clip's filename onto its frames in the exported MP4",
    )
    burn_filename_pos: bpy.props.EnumProperty(
        name="Filename Position",
        items=[
            ("BL", "Bottom Left", "Bottom-left corner"),
            ("BR", "Bottom Right", "Bottom-right corner"),
            ("TL", "Top Left", "Top-left corner"),
            ("TR", "Top Right", "Top-right corner"),
        ],
        default="BL",
    )

    def _export_items(self):
        if STATE.sequence_mode and STATE.sequence_segments:
            return [seg["item"] for seg in STATE.sequence_segments]
        return STATE.get_selected_items_in_order()

    def invoke(self, context, event):
        items = self._export_items()
        if not items:
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}
        base_dir = STATE.folder or os.path.dirname(items[0]["path"])
        if len(items) == 1:
            stem = os.path.splitext(items[0]["name"])[0].rstrip("#._-") or "export"
            fname = f"{stem}.mp4"
        else:
            fname = "selects_export.mp4"
        self.filepath = os.path.join(base_dir, fname)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        layout = self.layout
        items = self._export_items()
        layout.label(text=f"Export {len(items)} item(s) to MP4", icon="RENDER_ANIMATION")
        layout.prop(self, "quality")
        layout.prop(self, "fps")
        layout.prop(self, "image_hold_sec")
        layout.prop(self, "include_audio")
        layout.prop(self, "include_stamps")
        layout.separator()
        layout.prop(self, "burn_timecode")
        layout.prop(self, "burn_filename")
        if self.burn_filename:
            layout.prop(self, "burn_filename_pos")

    def execute(self, context):
        global _MP4_EXPORT_JOB
        items = self._export_items()
        if not items:
            self.report({"WARNING"}, "No files selected")
            return {"CANCELLED"}

        out_path = bpy.path.abspath(self.filepath).strip()
        if not out_path:
            self.report({"ERROR"}, "No output file path specified")
            return {"CANCELLED"}
        if not out_path.lower().endswith(".mp4"):
            out_path += ".mp4"
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

        w, h = _probe_item_resolution(items[0])
        tmp_scene = bpy.data.scenes.new("__mb_mp4_export__")
        temp_files = []
        wm = getattr(context, "window_manager", None)
        async_started = False
        try:
            r = tmp_scene.render
            r.resolution_x = w
            r.resolution_y = h
            r.resolution_percentage = 100
            r.fps = int(self.fps)
            r.fps_base = 1.0
            r.use_sequencer = True
            r.use_compositing = False
            r.use_file_extension = False
            r.filepath = out_path

            if hasattr(r.image_settings, "media_type"):
                r.image_settings.media_type = "VIDEO"
            r.image_settings.file_format = "FFMPEG"
            r.ffmpeg.format = "MPEG4"
            r.ffmpeg.codec = "H264"
            r.ffmpeg.constant_rate_factor = self.quality
            r.ffmpeg.ffmpeg_preset = "GOOD"
            has_video_audio = self.include_audio and any(it.get("is_video") for it in items)
            r.ffmpeg.audio_codec = "AAC" if has_video_audio else "NONE"

            try:
                tmp_scene.view_settings.view_transform = "Standard"
            except Exception:
                pass

            if getattr(self, "burn_timecode", False):
                r.use_stamp = True
                r.use_stamp_time = True
                r.use_stamp_frame = True
                for attr in (
                    "use_stamp_date", "use_stamp_render_time", "use_stamp_camera",
                    "use_stamp_lens", "use_stamp_scene", "use_stamp_marker",
                    "use_stamp_filename", "use_stamp_memory", "use_stamp_hostname",
                    "use_stamp_sequencer_strip", "use_stamp_note",
                    "use_stamp_frame_range", "use_stamp_labels",
                ):
                    if hasattr(r, attr):
                        setattr(r, attr, False)
                r.stamp_font_size = max(12, int(round(h * 0.026)))
                r.stamp_foreground = (1.0, 1.0, 1.0, 0.95)
                r.stamp_background = (0.0, 0.0, 0.0, 0.65)
            else:
                r.use_stamp = False

            se = tmp_scene.sequence_editor or tmp_scene.sequence_editor_create()
            strips = getattr(se, "strips", None)
            if strips is None:
                strips = se.sequences

            cursor = 1
            for item in items:
                if item["is_video"]:
                    strip = _vse_new_movie(
                        strips,
                        name=item["name"],
                        filepath=item["path"],
                        channel=1,
                        frame_start=cursor,
                    )
                    if self.include_audio:
                        try:
                            strips.new_sound(
                                name=f"{item['name']}_audio",
                                filepath=item["path"],
                                channel=2,
                                frame_start=cursor,
                            )
                        except Exception:
                            pass
                    strip_start = cursor
                    strip_end = int(getattr(strip, "frame_final_end", 0) or 0)
                    if strip_end <= strip_start:
                        fc, _ = STATE._item_timeline_meta(item)
                        strip_end = strip_start + max(1, fc)
                    strip_dur = max(1, strip_end - strip_start)
                elif item.get("is_sequence"):
                    frames = item.get("frames", (item["path"],))
                    strip = _vse_new_image(
                        strips,
                        name=item["name"],
                        filepath=frames[0],
                        channel=1,
                        frame_start=cursor,
                    )
                    for fp in frames[1:]:
                        strip.elements.append(os.path.basename(fp))
                    strip_dur = max(1, len(frames))
                    strip.frame_final_duration = strip_dur
                    strip_start = cursor
                    strip_end = strip_start + strip_dur
                else:
                    strip = _vse_new_image(
                        strips,
                        name=item["name"],
                        filepath=item["path"],
                        channel=1,
                        frame_start=cursor,
                    )
                    strip_dur = max(1, int(round(self.fps * self.image_hold_sec)))
                    strip.frame_final_duration = strip_dur
                    strip_start = cursor
                    strip_end = strip_start + strip_dur

                if getattr(self, "include_stamps", True):
                    an_ranges = [
                        (sf, ef, fd)
                        for sf, ef, fd in STATE.get_annot_ranges(item["name"])
                        if fd.get("stamps") or fd.get("strokes") or fd.get("texts")
                    ]
                    for idx, (sf, ef, fd_ov) in enumerate(an_ranges):
                        fd_tmp, tmp_png = tempfile.mkstemp(prefix="mb_stamp_", suffix=".png")
                        os.close(fd_tmp)
                        temp_files.append(tmp_png)
                        if _render_annot_overlay_png(fd_ov, w, h, tmp_png):
                            if not item.get("is_video") and not item.get("is_sequence"):
                                ov_start = strip_start
                                ov_dur = strip_dur
                            else:
                                s_clamp = max(0, min(strip_dur - 1, sf))
                                e_clamp = max(s_clamp, min(strip_dur - 1, ef))
                                ov_start = strip_start + s_clamp
                                ov_dur = max(1, (e_clamp - s_clamp) + 1)
                            ov = _vse_new_image(
                                strips,
                                name=f"{item['name']}_stamp_{idx}",
                                filepath=tmp_png,
                                channel=3 + idx,
                                frame_start=ov_start,
                            )
                            ov.frame_final_duration = ov_dur
                            if hasattr(ov, "blend_type"):
                                st_list_ov = fd_ov.get("stamps", ())
                                ov_b = "ALPHA_OVER"
                                if st_list_ov and not fd_ov.get("strokes") and not fd_ov.get("texts"):
                                    sb = str(st_list_ov[0].get("blend", "NORMAL")).upper()
                                    ov_b = {
                                        "NORMAL": "ALPHA_OVER",
                                        "MULTIPLY": "MULTIPLY",
                                        "SCREEN": "SCREEN",
                                        "ADD": "ADD",
                                        "OVERLAY": "OVERLAY",
                                    }.get(sb, "ALPHA_OVER")
                                ov.blend_type = ov_b

                if getattr(self, "burn_filename", False):
                    fd_fn, tmp_fn_png = tempfile.mkstemp(prefix="mb_burnin_", suffix=".png")
                    os.close(fd_fn)
                    temp_files.append(tmp_fn_png)
                    fn_label = item.get("display_name", item["name"])
                    if _render_burnin_filename_png(
                        fn_label, w, h, getattr(self, "burn_filename_pos", "BL"), tmp_fn_png
                    ):
                        fn_ov = _vse_new_image(
                            strips,
                            name=f"{item['name']}_burnin",
                            filepath=tmp_fn_png,
                            channel=16,
                            frame_start=strip_start,
                        )
                        fn_ov.frame_final_duration = strip_dur
                        if hasattr(fn_ov, "blend_type"):
                            fn_ov.blend_type = "ALPHA_OVER"

                cursor = strip_end

            tmp_scene.frame_start = 1
            tmp_scene.frame_end = max(1, cursor - 1)
            total_frames = max(1, tmp_scene.frame_end - tmp_scene.frame_start + 1)

            STATE.export_progress = {
                "label": "Exporting MP4",
                "current": 0,
                "total": total_frames,
                "detail": f"0 / {total_frames}",
            }
            if wm is not None and hasattr(wm, "progress_begin"):
                try:
                    wm.progress_begin(0, total_frames)
                except Exception:
                    pass
            _tag_redraw_all()

            handlers = getattr(getattr(bpy, "app", None), "handlers", None)
            can_async = (
                getattr(context, "window", None) is not None
                and handlers is not None
                and hasattr(handlers, "render_write")
                and hasattr(handlers, "render_complete")
                and hasattr(handlers, "render_cancel")
            )
            if can_async:
                _cleanup_mp4_export_job()
                _MP4_EXPORT_JOB = {
                    "scene": tmp_scene,
                    "temp_files": temp_files,
                    "wm": wm,
                    "start_frame": tmp_scene.frame_start,
                    "total_frames": total_frames,
                    "out_path": out_path,
                }
                handlers.render_write.append(_mp4_on_render_write)
                handlers.render_complete.append(_mp4_on_render_done)
                handlers.render_cancel.append(_mp4_on_render_done)
                try:
                    res = bpy.ops.render.render("INVOKE_DEFAULT", animation=True, scene=tmp_scene.name)
                except TypeError:
                    res = bpy.ops.render.render(animation=True, scene=tmp_scene.name)
                if res == {"RUNNING_MODAL"}:
                    async_started = True
                    self.report({"INFO"}, f"Exporting MP4: {os.path.basename(out_path)}")
                    return {"FINISHED"}
                _cleanup_mp4_export_job()
                self.report({"INFO"}, f"Saved MP4: {out_path}")
                return {"FINISHED"}

            bpy.ops.render.render(animation=True, scene=tmp_scene.name)
        finally:
            if not async_started:
                try:
                    if wm is not None and hasattr(wm, "progress_end"):
                        wm.progress_end()
                except Exception:
                    pass
                STATE.export_progress = None
                try:
                    bpy.data.scenes.remove(tmp_scene)
                except Exception:
                    pass
                for tf in temp_files:
                    try:
                        if os.path.isfile(tf):
                            os.remove(tf)
                    except Exception:
                        pass
                _tag_redraw_all()

        self.report({"INFO"}, f"Saved MP4: {out_path}")
        return {"FINISHED"}


class DUMB_MB_OT_refresh(bpy.types.Operator):
    bl_idname = "dumb_mb.refresh"
    bl_label = "Refresh Media Folder"

    def execute(self, context):
        STATE.scan_folder(context.window_manager.dumb_mb_folder)
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_install_opencv(bpy.types.Operator):
    bl_idname = "dumb_mb.install_opencv"
    bl_label = "Install OpenCV for Video Scrubbing"
    bl_description = "Install opencv-python into Blender's user site-packages for fast video scrubbing"

    def execute(self, context):
        global _cv2, _np
        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "--user", "opencv-python"]
            )
            _cv2, _np = _try_import_cv2()
            if _cv2 is not None:
                STATE.thumb_cache.clear()
                STATE.scrub_cache.clear()
                _tag_redraw_all()
                self.report({"INFO"}, "OpenCV installed! Video scrubbing enabled.")
                return {"FINISHED"}
            self.report({"WARNING"}, "Installed OpenCV, please restart Blender.")
            return {"FINISHED"}
        except Exception as e:
            self.report({"ERROR"}, f"Failed to install OpenCV: {e}")
            return {"CANCELLED"}


def _short_folder_label(path):
    norm = os.path.normpath(path)
    parent = os.path.basename(os.path.dirname(norm))
    name = os.path.basename(norm) or norm
    return f"{parent}/{name}" if parent else name


class DUMB_MB_OT_open_folder(bpy.types.Operator):
    bl_idname = "dumb_mb.open_folder"
    bl_label = "Open Folder"
    bl_description = "Browse this folder in the Media Rating Browser"

    folder: bpy.props.StringProperty(subtype="DIR_PATH")

    def execute(self, context):
        if self.folder:
            context.window_manager.dumb_mb_folder = self.folder
        return {"FINISHED"}


class DUMB_MB_OT_toggle_star_folder(bpy.types.Operator):
    bl_idname = "dumb_mb.toggle_star_folder"
    bl_label = "Star / Unstar Folder"
    bl_description = "Bookmark or remove a folder from Starred Folders"

    folder: bpy.props.StringProperty(default="")
    unstar_only: bpy.props.BoolProperty(default=False)

    def execute(self, context):
        target = self.folder or STATE.folder or bpy.path.abspath(context.window_manager.dumb_mb_folder or "").strip()
        if not target:
            self.report({"WARNING"}, "No folder selected")
            return {"CANCELLED"}
        if self.unstar_only:
            STATE.unstar_folder(target)
            self.report({"INFO"}, f"Unstarred: {os.path.basename(os.path.normpath(target))}")
        else:
            starred = STATE.toggle_star_folder(target)
            msg = "Starred" if starred else "Unstarred"
            self.report({"INFO"}, f"{msg}: {os.path.basename(os.path.normpath(target))}")
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_OT_clear_recent(bpy.types.Operator):
    bl_idname = "dumb_mb.clear_recent"
    bl_label = "Clear Recent Folders"
    bl_description = "Clear the recent folders list"

    def execute(self, context):
        STATE.clear_recent_folders()
        _tag_redraw_all()
        return {"FINISHED"}


class DUMB_MB_MT_recent_folders(bpy.types.Menu):
    bl_idname = "DUMB_MB_MT_recent_folders"
    bl_label = "Recent Folders"

    def draw(self, context):
        layout = self.layout
        if not STATE.recent_folders:
            layout.label(text="No recent folders", icon="INFO")
            return
        for p in STATE.recent_folders:
            op = layout.operator("dumb_mb.open_folder", text=_short_folder_label(p), icon="FILE_FOLDER")
            op.folder = p
        layout.separator()
        layout.operator("dumb_mb.clear_recent", text="Clear Recent", icon="TRASH")


class DUMB_MB_MT_unstar_folders(bpy.types.Menu):
    bl_idname = "DUMB_MB_MT_unstar_folders"
    bl_label = "Unstar Folder"

    def draw(self, context):
        layout = self.layout
        for p in STATE.starred_folders:
            op = layout.operator("dumb_mb.toggle_star_folder", text=_short_folder_label(p), icon="X")
            op.folder = p
            op.unstar_only = True


class DUMB_MB_MT_starred_folders(bpy.types.Menu):
    bl_idname = "DUMB_MB_MT_starred_folders"
    bl_label = "Starred Folders"

    def draw(self, context):
        layout = self.layout
        cur = STATE.folder or bpy.path.abspath(context.window_manager.dumb_mb_folder or "").strip()
        if cur:
            is_st = STATE.is_folder_starred(cur)
            lbl = "Unstar Current Folder" if is_st else "Star Current Folder"
            op = layout.operator("dumb_mb.toggle_star_folder", text=lbl, icon="SOLO_ON" if not is_st else "X")
            op.folder = cur
            op.unstar_only = False
            layout.separator()
        if not STATE.starred_folders:
            layout.label(text="No starred folders", icon="INFO")
            return
        for p in STATE.starred_folders:
            op = layout.operator("dumb_mb.open_folder", text=_short_folder_label(p), icon="SOLO_ON")
            op.folder = p
        layout.separator()
        layout.menu("DUMB_MB_MT_unstar_folders", text="Unstar Folder...", icon="X")


_EDITOR_TYPE_GROUPS = (
    (
        "General",
        (
            ("VIEW_3D", "3D Viewport", "VIEW3D"),
            ("IMAGE_EDITOR", "Image Editor", "IMAGE"),
            ("UV", "UV Editor", "UV"),
            ("CompositorNodeTree", "Compositor", "NODE_COMPOSITING"),
            ("ShaderNodeTree", "Shader Editor", "NODE_MATERIAL"),
            ("GeometryNodeTree", "Geometry Node Editor", "GEOMETRY_NODES"),
            ("SEQUENCE_EDITOR", "Video Sequencer", "SEQUENCE"),
            ("CLIP_EDITOR", "Movie Clip Editor", "TRACKER"),
        ),
    ),
    (
        "Animation",
        (
            ("DOPESHEET", "Dope Sheet", "ACTION"),
            ("TIMELINE", "Timeline", "TIME"),
            ("FCURVES", "Graph Editor", "GRAPH"),
            ("NLA_EDITOR", "Nonlinear Animation", "NLA"),
        ),
    ),
    (
        "Scripting & Data",
        (
            ("TEXT_EDITOR", "Text Editor", "TEXT"),
            ("CONSOLE", "Python Console", "CONSOLE"),
            ("INFO", "Info", "INFO"),
            ("OUTLINER", "Outliner", "OUTLINER"),
            ("PROPERTIES", "Properties", "PROPERTIES"),
            ("FILES", "File Browser", "FILEBROWSER"),
            ("ASSETS", "Asset Browser", "ASSET_MANAGER"),
            ("SPREADSHEET", "Spreadsheet", "SPREADSHEET"),
            ("PREFERENCES", "Preferences", "PREFERENCES"),
        ),
    ),
)


class DUMB_MB_OT_switch_editor(bpy.types.Operator):
    bl_idname = "dumb_mb.switch_editor"
    bl_label = "Switch Editor Type"
    bl_description = "Switch this area to another Blender editor"

    ui_type: bpy.props.StringProperty()

    def execute(self, context):
        area = getattr(context, "area", None)
        if not area or not self.ui_type:
            return {"CANCELLED"}
        if self.ui_type != TREE_ID:
            spaces = getattr(area, "spaces", None)
            sp = getattr(spaces, "active", None) if spaces else None
            if sp is not None and hasattr(sp, "show_region_header"):
                try:
                    sp.show_region_header = True
                except Exception:
                    pass
        try:
            area.ui_type = self.ui_type
        except Exception as e:
            self.report({"WARNING"}, f"Could not switch editor: {e}")
            return {"CANCELLED"}
        return {"FINISHED"}


def _draw_editor_type_menu(self, context):
    layout = self.layout
    area = getattr(context, "area", None)
    valid_ids = None
    extra_items = []
    known_ids = {uid for _g, items in _EDITOR_TYPE_GROUPS for uid, _lbl, _ic in items}
    try:
        enum_items = area.bl_rna.properties["ui_type"].enum_items
        valid_ids = {it.identifier for it in enum_items}
        for it in enum_items:
            if it.identifier not in known_ids and it.identifier != TREE_ID:
                extra_items.append((it.identifier, it.name, getattr(it, "icon", "NONE")))
    except Exception:
        valid_ids = None

    row = layout.row()
    for grp_title, items in _EDITOR_TYPE_GROUPS:
        col = row.column()
        col.label(text=grp_title)
        col.separator()
        for uid, label, icon in items:
            if valid_ids is not None and uid not in valid_ids:
                continue
            try:
                op = col.operator("dumb_mb.switch_editor", text=label, icon=icon)
            except TypeError:
                op = col.operator("dumb_mb.switch_editor", text=label)
            op.ui_type = uid

    if extra_items:
        col = row.column()
        col.label(text="Other")
        col.separator()
        for uid, label, icon in extra_items:
            try:
                op = col.operator("dumb_mb.switch_editor", text=label, icon=icon or "NONE")
            except TypeError:
                op = col.operator("dumb_mb.switch_editor", text=label)
            op.ui_type = uid


class DUMB_MediaBrowserTree(bpy.types.NodeTree):
    bl_idname = TREE_ID
    bl_label = "Media Browser"
    bl_icon = "IMAGE_DATA"


# ---------------------------------------------------------------------------
# Registration & Cleanup
# ---------------------------------------------------------------------------

_CLASSES = (
    DUMB_MediaBrowserTree,
    DUMB_MB_OT_hover,
    DUMB_MB_OT_click,
    DUMB_MB_OT_wheel,
    DUMB_MB_OT_key,
    DUMB_MB_OT_pen_settings,
    DUMB_MB_OT_brush_size_modal,
    DUMB_MB_OT_annot_xform,
    DUMB_MB_OT_type_text,
    DUMB_MB_OT_choose_folder,
    DUMB_MB_OT_switch_editor,
    DUMB_MB_OT_open_folder,
    DUMB_MB_OT_toggle_star_folder,
    DUMB_MB_OT_clear_recent,
    DUMB_MB_MT_recent_folders,
    DUMB_MB_MT_unstar_folders,
    DUMB_MB_MT_starred_folders,
    DUMB_MB_OT_copy_selects,
    DUMB_MB_OT_copy_annots_to_selected,
    DUMB_MB_OT_delete_selected,
    DUMB_MB_OT_open_selected,
    DUMB_MB_OT_set_scale,
    DUMB_MB_OT_pick_vse_scene,
    DUMB_MB_OT_add_to_sequencer,
    DUMB_MB_OT_save_as_mp4,
    DUMB_MB_OT_clear_media_annots,
    DUMB_MB_StampFieldItem,
    DUMB_MB_OT_add_stamp,
    DUMB_MB_OT_add_recent_stamp,
    DUMB_MB_OT_stamp_field_preset,
    DUMB_MB_OT_stamp_field_renumber,
    DUMB_MB_OT_stamp_preset_pos,
    DUMB_MB_OT_edit_stamp,
    DUMB_MB_OT_save_stamped,
    DUMB_MB_OT_export_pdf,
    DUMB_MB_OT_refresh,
    DUMB_MB_OT_install_opencv,
)

_KEYMAP_ITEMS = []


_RESTORE_FOLDER_PENDING = False


def _restore_folder_from_scene():
    global _RESTORE_FOLDER_PENDING
    _RESTORE_FOLDER_PENDING = False
    try:
        ctx = bpy.context
        sc = getattr(ctx, "scene", None)
        wm = getattr(ctx, "window_manager", None)
        if sc is None or wm is None:
            return None
        sc_folder = (getattr(sc, "dumb_mb_folder", "") or "").strip()
        if sc_folder:
            if getattr(wm, "dumb_mb_folder", "") != sc_folder:
                wm.dumb_mb_folder = sc_folder
            elif STATE.folder != os.path.normpath(bpy.path.abspath(sc_folder)):
                STATE.scan_folder(sc_folder)
                _tag_redraw_all()
    except Exception:
        pass
    return None


def _schedule_restore_folder():
    global _RESTORE_FOLDER_PENDING
    if _RESTORE_FOLDER_PENDING:
        return
    _RESTORE_FOLDER_PENDING = True
    try:
        bpy.app.timers.register(_restore_folder_from_scene, first_interval=0.0)
    except Exception:
        _RESTORE_FOLDER_PENDING = False


@persistent
def _on_load_pre(_dummy):
    STATE.folder = ""
    STATE.all_items.clear()
    STATE.filtered_items.clear()
    STATE.item_by_path.clear()
    STATE.thumb_cache.clear()
    STATE.scrub_cache.clear()
    STATE.preview_cache.clear()
    STATE.ram_jpeg_cache.clear()
    STATE.clear_preview()
    _cleanup_all_temp_images()


@persistent
def _on_load_post(_dummy):
    _restore_folder_from_scene()


def _register_keymaps():
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if not kc:
        return
    km = kc.keymaps.new(name="Node Editor", space_type="NODE_EDITOR")
    km_frames = kc.keymaps.new(name="Frames", space_type="EMPTY")
    km_view2d = kc.keymaps.new(name="View2D", space_type="EMPTY")

    def _add(idname, key, value, ctrl=False, shift=False, head=False, keymap=None, **props):
        target_km = keymap or km
        kmi = target_km.keymap_items.new(idname, key, value, ctrl=ctrl, shift=shift, head=head)
        for k, v in props.items():
            setattr(kmi.properties, k, v)
        _KEYMAP_ITEMS.append((target_km, kmi))

    _add("dumb_mb.hover", "MOUSEMOVE", "ANY")
    _add("dumb_mb.click", "LEFTMOUSE", "PRESS")
    _add("dumb_mb.click", "LEFTMOUSE", "PRESS", shift=True)
    _add("dumb_mb.click", "LEFTMOUSE", "PRESS", ctrl=True)
    _add("dumb_mb.click", "LEFTMOUSE", "PRESS", ctrl=True, shift=True)
    _add("dumb_mb.click", "MIDDLEMOUSE", "PRESS", head=True)
    _add("dumb_mb.click", "MIDDLEMOUSE", "PRESS", head=True, keymap=km_view2d)
    _add("dumb_mb.click", "RIGHTMOUSE", "PRESS", head=True)
    _add("dumb_mb.wheel", "WHEELUPMOUSE", "PRESS", head=True, direction=1)
    _add("dumb_mb.wheel", "WHEELDOWNMOUSE", "PRESS", head=True, direction=-1)
    _add("dumb_mb.wheel", "WHEELUPMOUSE", "PRESS", ctrl=True, head=True, direction=1)
    _add("dumb_mb.wheel", "WHEELDOWNMOUSE", "PRESS", ctrl=True, head=True, direction=-1)
    _add("dumb_mb.wheel", "WHEELUPMOUSE", "PRESS", head=True, keymap=km_view2d, direction=1)
    _add("dumb_mb.wheel", "WHEELDOWNMOUSE", "PRESS", head=True, keymap=km_view2d, direction=-1)
    _add("dumb_mb.wheel", "WHEELUPMOUSE", "PRESS", ctrl=True, head=True, keymap=km_view2d, direction=1)
    _add("dumb_mb.wheel", "WHEELDOWNMOUSE", "PRESS", ctrl=True, head=True, keymap=km_view2d, direction=-1)

    num_keys = ("ZERO", "ONE", "TWO", "THREE", "FOUR", "FIVE")
    for digit, key_name in enumerate(num_keys):
        _add("dumb_mb.key", key_name, "PRESS", action=f"RATE_{digit}")
        _add("dumb_mb.key", f"NUMPAD_{digit}", "PRESS", action=f"RATE_{digit}")

    for arrow, act_name in (
        ("LEFT_ARROW", "LEFT"),
        ("RIGHT_ARROW", "RIGHT"),
        ("UP_ARROW", "UP"),
        ("DOWN_ARROW", "DOWN"),
    ):
        _add("dumb_mb.key", arrow, "PRESS", head=True, action=act_name)
        _add("dumb_mb.key", arrow, "PRESS", head=True, keymap=km_frames, action=act_name)
    _add("dumb_mb.key", "SPACE", "PRESS", head=True, action="PLAY")
    _add("dumb_mb.key", "SPACE", "PRESS", head=True, keymap=km_frames, action="PLAY")
    _add("dumb_mb.key", "COMMA", "PRESS", head=True, action="PREV_MARKER")
    _add("dumb_mb.key", "COMMA", "PRESS", head=True, keymap=km_frames, action="PREV_MARKER")
    _add("dumb_mb.key", "PERIOD", "PRESS", head=True, action="NEXT_MARKER")
    _add("dumb_mb.key", "PERIOD", "PRESS", head=True, keymap=km_frames, action="NEXT_MARKER")
    _add("dumb_mb.key", "DEL", "PRESS", head=True, action="DEL_TEXT")
    _add("dumb_mb.key", "BACK_SPACE", "PRESS", head=True, action="DEL_TEXT")
    _add("dumb_mb.key", "Z", "PRESS", ctrl=True, action="UNDO")
    _add("dumb_mb.key", "HOME", "PRESS", head=True, action="RESET_VIEW")
    _add("dumb_mb.key", "N", "PRESS", head=True, action="NOOP")
    _add("dumb_mb.key", "T", "PRESS", head=True, action="NOOP")
    _add("dumb_mb.annot_xform", "G", "PRESS", head=True, mode="MOVE")
    _add("dumb_mb.annot_xform", "R", "PRESS", head=True, mode="ROTATE")
    _add("dumb_mb.annot_xform", "S", "PRESS", head=True, mode="SCALE")
    _add("dumb_mb.brush_size", "F", "PRESS", head=True)


def register():
    global _DRAW_HANDLE

    prev_unreg = bpy.app.driver_namespace.get("_dumb_mb_unregister")
    if callable(prev_unreg):
        try:
            prev_unreg()
        except Exception:
            pass

    for cls in _CLASSES:
        bpy.utils.register_class(cls)

    wm_t = bpy.types.WindowManager
    wm_t.dumb_mb_folder = bpy.props.StringProperty(
        name="Folder", subtype="DIR_PATH", default="", update=_on_folder_change
    )
    wm_t.dumb_mb_min_rating = bpy.props.IntProperty(
        name="Min Stars", min=0, max=5, default=1, update=_on_filter_change
    )
    wm_t.dumb_mb_media_type = bpy.props.EnumProperty(
        name="Type",
        items=[("ALL", "All", ""), ("IMAGE", "Images", ""), ("VIDEO", "Videos", "")],
        default="ALL",
        update=_on_filter_change,
    )
    wm_t.dumb_mb_thumb_size = bpy.props.IntProperty(
        name="Size", min=110, max=360, default=190, subtype="PIXEL", update=_on_redraw
    )
    wm_t.dumb_mb_search = bpy.props.StringProperty(
        name="Search", default="", update=_on_filter_change
    )
    wm_t.dumb_mb_collapse_seq = bpy.props.BoolProperty(
        name="Sequences",
        description="Collapse numbered image sequences into single scrubbable entries",
        default=True,
        update=_on_folder_change,
    )
    wm_t.dumb_mb_vse_scene = bpy.props.EnumProperty(
        name="VSE Scene",
        description="Target scene for Add to Sequencer",
        items=_vse_scene_items,
    )
    if hasattr(bpy.props, "CollectionProperty"):
        wm_t.dumb_mb_stamp_fields = bpy.props.CollectionProperty(type=DUMB_MB_StampFieldItem)

    if hasattr(bpy.types, "Scene"):
        bpy.types.Scene.dumb_mb_folder = bpy.props.StringProperty(
            name="Media Browser Folder", subtype="DIR_PATH", default=""
        )

    bpy.types.NODE_HT_header.append(_draw_header)
    _DRAW_HANDLE = bpy.types.SpaceNodeEditor.draw_handler_add(
        _draw_callback, (), "WINDOW", "POST_PIXEL"
    )
    _register_keymaps()
    if hasattr(bpy.app.handlers, "load_pre") and _on_load_pre not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_on_load_pre)
    if hasattr(bpy.app.handlers, "load_post") and _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)

    bpy.app.driver_namespace["_dumb_mb_unregister"] = unregister
    _restore_folder_from_scene()


def unregister():
    global _DRAW_HANDLE

    STATE.preview_playing = False
    STATE.pending_thumbs.clear()
    STATE.thumb_cache.clear()
    STATE.scrub_cache.clear()
    STATE.preview_cache.clear()
    STATE.ram_jpeg_cache.clear()
    STATE.clear_preview()
    STATE.decoder.close_all()
    _cleanup_all_temp_images()

    for timer_fn in (_loader_tick, _playback_tick, _prefetch_tick, _hide_regions_tick, _restore_folder_from_scene):
        try:
            if bpy.app.timers.is_registered(timer_fn):
                bpy.app.timers.unregister(timer_fn)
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

    try:
        bpy.types.NODE_HT_header.remove(_draw_header)
    except Exception:
        pass

    if hasattr(bpy.app.handlers, "load_pre") and _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
    if hasattr(bpy.app.handlers, "load_post") and _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)

    if hasattr(bpy.types, "Scene") and hasattr(bpy.types.Scene, "dumb_mb_folder"):
        try:
            delattr(bpy.types.Scene, "dumb_mb_folder")
        except Exception:
            pass

    wm_t = bpy.types.WindowManager
    for prop in (
        "dumb_mb_folder", "dumb_mb_min_rating", "dumb_mb_media_type",
        "dumb_mb_thumb_size", "dumb_mb_search",
        "dumb_mb_collapse_seq", "dumb_mb_vse_scene", "dumb_mb_stamp_fields",
    ):
        if hasattr(wm_t, prop):
            try:
                delattr(wm_t, prop)
            except Exception:
                pass

    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass

    bpy.app.driver_namespace.pop("_dumb_mb_unregister", None)


register()
