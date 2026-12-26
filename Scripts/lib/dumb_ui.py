"""
dumb_ui - Shared Blender-theme-accurate immediate-mode GPU/BLF UI & canvas toolkit
for custom NodeTree-hosted Blender editors.

Safe to import without `bpy` (pure-Python math/viewport helpers remain available).
"""

from collections import OrderedDict
import math
import os
import tempfile
import uuid

import numpy as np

try:
    import blf
    import bpy
    import gpu
    from gpu_extras.batch import batch_for_shader
except ImportError:
    blf = None
    bpy = None
    gpu = None
    batch_for_shader = None


def clamp01(v):
    return max(0.0, min(1.0, float(v)))


class CanvasView:
    """2D pan/zoom/fit viewport state and UV <-> screen coordinate mapper."""

    def __init__(self, min_zoom=0.05, max_zoom=16.0):
        self.pan_x = 0.0
        self.pan_y = 0.0
        self.zoom = 1.0
        self.min_zoom = float(min_zoom)
        self.max_zoom = float(max_zoom)
        self.need_fit = True

    def fit(self, canvas_rect, content_w, content_h, padding=36.0):
        if content_w <= 0 or content_h <= 0:
            return
        cx0, cy0, cx1, cy1 = canvas_rect
        vw = max(20.0, (cx1 - cx0) - padding)
        vh = max(20.0, (cy1 - cy0) - padding)
        self.zoom = max(self.min_zoom, min(self.max_zoom, min(vw / content_w, vh / content_h)))
        self.pan_x = (cx0 + cx1) * 0.5
        self.pan_y = (cy0 + cy1) * 0.5
        self.need_fit = False

    def zoom_at(self, mx, my, factor):
        old_z = self.zoom
        new_z = max(self.min_zoom, min(self.max_zoom, old_z * float(factor)))
        self.pan_x = mx - (mx - self.pan_x) * (new_z / old_z)
        self.pan_y = my - (my - self.pan_y) * (new_z / old_z)
        self.zoom = new_z

    def screen_rect(self, content_w, content_h):
        dw = content_w * self.zoom
        dh = content_h * self.zoom
        x0 = self.pan_x - dw * 0.5
        y0 = self.pan_y - dh * 0.5
        return (x0, y0, x0 + dw, y0 + dh)

    @staticmethod
    def uv_to_screen(u_val, v_val, crect):
        x0, y0, x1, y1 = crect
        return (x0 + u_val * (x1 - x0), y0 + v_val * (y1 - y0))

    @staticmethod
    def screen_to_uv(sx, sy, crect):
        x0, y0, x1, y1 = crect
        dw = max(1.0, x1 - x0)
        dh = max(1.0, y1 - y0)
        return ((sx - x0) / dw, (sy - y0) / dh)


# ---------------------------------------------------------------------------
# Blender GPU / Theme / Immediate-Mode UI (requires bpy)
# ---------------------------------------------------------------------------

if bpy is not None:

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
        "ACCENT": [0.28, 0.52, 0.84, 1.0],
        "REFINE": [0.22, 0.78, 0.62, 1.0],
        "PENDING": [0.96, 0.68, 0.22, 1.0],
        "DANGER": [0.74, 0.26, 0.26, 1.0],
        "BTN": [0.24, 0.24, 0.26, 1.0],
        "BTN_SEL": [0.28, 0.52, 0.84, 1.0],
        "BTN_OUT": [0.34, 0.34, 0.36, 1.0],
        "BTN_ROUNDNESS": 0.4,
        "BTN_SHADED": True,
        "BTN_SHADE_TOP": 0,
        "BTN_SHADE_DOWN": 0,
    }

    def _to_rgba(col, alpha=1.0):
        try:
            r, g, b = float(col[0]), float(col[1]), float(col[2])
            a = float(col[3]) if len(col) > 3 else alpha
            return [r, g, b, a]
        except Exception:
            return [0.2, 0.2, 0.2, alpha]

    def _shift_col(col, delta):
        return [
            clamp01(col[0] + delta),
            clamp01(col[1] + delta),
            clamp01(col[2] + delta),
            col[3],
        ]

    def sync_theme():
        """Sync THEME dictionary from Blender's active user interface & node editor theme."""
        try:
            theme = bpy.context.preferences.themes[0]
            ui_t = theme.user_interface
            ne_t = theme.node_editor

            bg = _to_rgba(ne_t.space.back, 1.0)
            text = _to_rgba(ne_t.space.text, 1.0)
            text_hi = _to_rgba(ne_t.space.text_hi, 1.0)
            w_reg = ui_t.wcol_regular
            w_tool = ui_t.wcol_tool
            w_text = ui_t.wcol_text

            accent = _to_rgba(w_reg.item, 1.0)
            btn = _to_rgba(w_tool.inner, 1.0)
            btn_sel = _to_rgba(w_tool.inner_sel, 1.0)
            btn_out = _to_rgba(w_tool.outline, 1.0)
            field = _to_rgba(w_text.inner, 1.0)

            THEME["BG"][:] = bg
            THEME["BG_DARK"][:] = _shift_col(bg, -0.05)
            THEME["BG_ROW"][:] = _shift_col(bg, 0.04)
            THEME["FIELD"][:] = field
            THEME["LINE"][:] = _shift_col(bg, 0.12)
            THEME["HOVER"][:] = _shift_col(btn, 0.07)
            THEME["TEXT"][:] = text
            THEME["TEXT_HI"][:] = text_hi
            THEME["TEXT_DIM"][:] = [
                text[0] * 0.65 + bg[0] * 0.35,
                text[1] * 0.65 + bg[1] * 0.35,
                text[2] * 0.65 + bg[2] * 0.35,
                1.0,
            ]
            THEME["ACCENT"][:] = accent
            THEME["SEL"][:] = [accent[0], accent[1], accent[2], 0.34]
            THEME["BTN"][:] = btn
            THEME["BTN_SEL"][:] = btn_sel
            THEME["BTN_OUT"][:] = btn_out
            THEME["BTN_ROUNDNESS"] = float(getattr(w_tool, "roundness", 0.4))
            THEME["BTN_SHADED"] = bool(getattr(w_tool, "show_shaded", True))
            THEME["BTN_SHADE_TOP"] = int(getattr(w_tool, "shadetop", 0))
            THEME["BTN_SHADE_DOWN"] = int(getattr(w_tool, "shadedown", 0))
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

    def ellipsize(font_id, txt, max_w):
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

    _FEATHER_SHADER = None
    _FEATHER_SHADER_FAILED = False
    _WHITE_1X1_TEX = None

    def get_white_1x1_texture():
        global _WHITE_1X1_TEX
        if _WHITE_1X1_TEX is None:
            buf = gpu.types.Buffer("FLOAT", 4, [1.0, 1.0, 1.0, 1.0])
            _WHITE_1X1_TEX = gpu.types.GPUTexture((1, 1), format="RGBA8", data=buf)
        return _WHITE_1X1_TEX

    def create_rgba8_texture(arr_rgba_f32):
        """Upload a (H, W, 4) float32 numpy array into a Blender RGBA8 GPUTexture."""
        h, w = arr_rgba_f32.shape[:2]
        buf = gpu.types.Buffer("FLOAT", w * h * 4, np.ascontiguousarray(arr_rgba_f32.astype(np.float32, copy=False).ravel()))
        return gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)

    def get_feather_shader():
        global _FEATHER_SHADER, _FEATHER_SHADER_FAILED
        if _FEATHER_SHADER is not None:
            return _FEATHER_SHADER
        if _FEATHER_SHADER_FAILED:
            return None
        try:
            shader_info = gpu.types.GPUShaderCreateInfo()
            shader_info.vertex_in(0, "VEC2", "pos")
            shader_info.vertex_in(1, "VEC2", "texCoord")
            shader_info.push_constant("MAT4", "ModelViewProjectionMatrix")
            shader_info.push_constant("VEC2", "uFeatherUV")
            shader_info.push_constant("FLOAT", "uOpacity")
            shader_info.sampler(0, "FLOAT_2D", "image")
            shader_info.sampler(1, "FLOAT_2D", "maskTex")
            iface = gpu.types.GPUStageInterfaceInfo("dumb_ui_feather_iface")
            iface.smooth("VEC2", "vTexCoord")
            shader_info.vertex_out(iface)
            shader_info.fragment_out(0, "VEC4", "fragColor")
            shader_info.vertex_source(
                "void main() {\n"
                "  vTexCoord = texCoord;\n"
                "  gl_Position = ModelViewProjectionMatrix * vec4(pos, 0.0, 1.0);\n"
                "}\n"
            )
            shader_info.fragment_source(
                "void main() {\n"
                "  vec4 col = texture(image, vTexCoord);\n"
                "  float m = texture(maskTex, vTexCoord).r;\n"
                "  float fx = max(uFeatherUV.x, 0.0001);\n"
                "  float fy = max(uFeatherUV.y, 0.0001);\n"
                "  float dx = min(vTexCoord.x, 1.0 - vTexCoord.x);\n"
                "  float dy = min(vTexCoord.y, 1.0 - vTexCoord.y);\n"
                "  float mx = (uFeatherUV.x > 0.0002) ? smoothstep(0.0, fx, dx) : 1.0;\n"
                "  float my = (uFeatherUV.y > 0.0002) ? smoothstep(0.0, fy, dy) : 1.0;\n"
                "  col.a *= mx * my * m * uOpacity;\n"
                "  fragColor = col;\n"
                "}\n"
            )
            _FEATHER_SHADER = gpu.shader.create_from_info(shader_info)
            return _FEATHER_SHADER
        except Exception as exc:
            print(f"dumb_ui: Feather shader unavailable ({exc}), falling back to IMAGE.")
            _FEATHER_SHADER_FAILED = True
            return None

    class UI:
        """Blender-theme-synced immediate-mode GPU + BLF renderer."""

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

        def poly(self, pts, color):
            if len(pts) < 3:
                return
            c = tuple(color)
            p0 = pts[0]
            for i in range(1, len(pts) - 1):
                self._tri_pos.extend((p0, pts[i], pts[i + 1]))
                self._tri_col.extend((c, c, c))

        def _rounded_pts(self, x0, y0, x1, y1, r, top_only=False):
            r = min(r, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
            pts = []
            segs = 6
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
            for i in range(segs + 1):
                ang = (math.pi * 0.5) * (i / segs)
                pts.append((x1 - r + math.cos(ang) * r, y1 - r + math.sin(ang) * r))
            for i in range(segs + 1):
                ang = math.pi * 0.5 + (math.pi * 0.5) * (i / segs)
                pts.append((x0 + r + math.cos(ang) * r, y1 - r + math.sin(ang) * r))
            return pts

        def rrect(self, x0, y0, x1, y1, color, r=4.0, outline=None, top_only=False):
            if x1 <= x0 or y1 <= y0:
                return
            r = min(r, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
            if r <= 0.5:
                self.rect(x0, y0, x1, y1, color)
                if outline:
                    self.box(x0, y0, x1, y1, outline)
                return
            pts = self._rounded_pts(x0, y0, x1, y1, r, top_only=top_only)
            self.poly(pts, color)
            if outline:
                self.line(pts, outline, closed=True)

        def tri(self, a, b, c_pt, color):
            c = tuple(color)
            self._tri_pos.extend((a, b, c_pt))
            self._tri_col.extend((c, c, c))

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
            c = tuple(color)
            center = (cx, cy)
            for i in range(10):
                self._tri_pos.extend((center, pts[i], pts[(i + 1) % 10]))
                self._tri_col.extend((c, c, c))
            if outline:
                self.line(pts, outline, closed=True)

        def shaded_rrect(self, x0, y0, x1, y1, color, r=None, outline=None):
            """Draw a rounded rect with Blender-style vertical shadetop/shadedown gradient."""
            if x1 <= x0 or y1 <= y0:
                return
            if r is None:
                r = THEME["BTN_ROUNDNESS"] * 0.5 * (y1 - y0)
            r = min(r, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
            if not THEME["BTN_SHADED"] or (THEME["BTN_SHADE_TOP"] == 0 and THEME["BTN_SHADE_DOWN"] == 0):
                self.rrect(x0, y0, x1, y1, color, r=r, outline=outline)
                return

            top_d = THEME["BTN_SHADE_TOP"] / 255.0
            bot_d = THEME["BTN_SHADE_DOWN"] / 255.0
            pts = self._rounded_pts(x0, y0, x1, y1, r) if r > 0.5 else [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            h = max(1e-4, y1 - y0)
            cx = (x0 + x1) * 0.5
            cy = (y0 + y1) * 0.5
            mid_d = (top_d + bot_d) * 0.5
            c_center = tuple(_shift_col(color, mid_d))

            def _vcol(py):
                t = clamp01((py - y0) / h)
                return tuple(_shift_col(color, bot_d * (1.0 - t) + top_d * t))

            n = len(pts)
            for i in range(n):
                p0 = pts[i]
                p1 = pts[(i + 1) % n]
                self._tri_pos.extend(((cx, cy), p0, p1))
                self._tri_col.extend((c_center, _vcol(p0[1]), _vcol(p1[1])))
            if outline:
                self.line(pts, outline, closed=True)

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

        def dashed_box(self, x0, y0, x1, y1, color, dash=8.0, gap=5.0, width=1.4):
            for (ax, ay), (bx, by) in (
                ((x0, y0), (x1, y0)),
                ((x1, y0), (x1, y1)),
                ((x1, y1), (x0, y1)),
                ((x0, y1), (x0, y0)),
            ):
                ln = math.hypot(bx - ax, by - ay)
                if ln < 1.0:
                    continue
                ux, uy = (bx - ax) / ln, (by - ay) / ln
                t = 0.0
                while t < ln:
                    t1 = min(ln, t + dash)
                    self.line(((ax + ux * t, ay + uy * t), (ax + ux * t1, ay + uy * t1)), color, width=width)
                    t += dash + gap

        def box(self, x0, y0, x1, y1, color, width=1.1):
            self.line(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), color, closed=True, width=width)

        def circle_outline(self, cx, cy, r, color, segs=36, width=1.4):
            pts = []
            for i in range(segs):
                ang = (2.0 * math.pi * i) / segs
                pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
            self.line(pts, color, closed=True, width=width)

        def image(self, tex, x0, y0, x1, y1, alpha=1.0, blend="NORMAL", feather_uv=(0.0, 0.0), mask_tex=None, uv=(0.0, 0.0, 1.0, 1.0)):
            if tex is not None and x1 > x0 and y1 > y0:
                self._images.append((
                    tex,
                    ((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
                    float(alpha),
                    str(blend or "NORMAL"),
                    (float(feather_uv[0]), float(feather_uv[1])),
                    mask_tex,
                    tuple(uv),
                ))

        def image_quad(self, tex, p0, p1, p2, p3, uv=(0.0, 0.0, 1.0, 1.0), alpha=1.0, blend="NORMAL", feather_uv=(0.0, 0.0), mask_tex=None):
            if tex is not None:
                self._images.append((
                    tex,
                    (p0, p1, p2, p3),
                    float(alpha),
                    str(blend or "NORMAL"),
                    (float(feather_uv[0]), float(feather_uv[1])),
                    mask_tex,
                    tuple(uv),
                ))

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
                   hover=False, pressed=False, color=None, text_color=None, size=11, **hit_data):
            bg = color
            if bg is None:
                if active:
                    bg = THEME["BTN_SEL"]
                elif hover:
                    bg = THEME["HOVER"]
                else:
                    bg = THEME["BTN"]
            if pressed:
                bg = _shift_col(bg, -0.09)
            elif hover and (color is not None or active):
                bg = _shift_col(bg, 0.08)

            out = THEME["TEXT_HI"] if (active or pressed or hover) else THEME["BTN_OUT"]
            self.shaded_rrect(x0, y0, x1, y1, bg, outline=out)
            tc = text_color or (THEME["TEXT_HI"] if (active or hover or pressed) else THEME["TEXT"])
            y_off = -1.0 * self.u if pressed else 0.0
            self.text((x0 + x1) * 0.5, y0 + y_off, y1 + y_off, label, tc, size=size * self.u,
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
                global _FEATHER_SHADER_FAILED
                feather_sh = get_feather_shader()
                white_tex = get_white_1x1_texture() if feather_sh is not None else None
                img_sh = gpu.shader.from_builtin("IMAGE")
                col_sh = None
                for tex, quad_pts, alpha, blend, fuv, mtex, uv in self._images:
                    u0, v0, u1, v1 = uv
                    try:
                        bmode = blend.upper()
                        if bmode == "MULTIPLY":
                            gpu.state.blend_set("MULTIPLY")
                        elif bmode in ("ADD", "SCREEN"):
                            gpu.state.blend_set("ADDITIVE")
                        else:
                            gpu.state.blend_set("ALPHA")

                        use_feather = (feather_sh is not None)
                        drew = False
                        if use_feather:
                            try:
                                batch = batch_for_shader(
                                    feather_sh,
                                    "TRI_FAN",
                                    {
                                        "pos": quad_pts,
                                        "texCoord": ((u0, v0), (u1, v0), (u1, v1), (u0, v1)),
                                    },
                                )
                                feather_sh.bind()
                                mvp = gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix()
                                feather_sh.uniform_float("ModelViewProjectionMatrix", mvp)
                                feather_sh.uniform_sampler("image", tex)
                                feather_sh.uniform_sampler("maskTex", mtex if mtex is not None else white_tex)
                                feather_sh.uniform_float("uFeatherUV", (float(fuv[0]), float(fuv[1])))
                                feather_sh.uniform_float("uOpacity", max(0.0, min(1.0, float(alpha))))
                                batch.draw(feather_sh)
                                drew = True
                            except Exception as exc:
                                print(f"dumb_ui: Feather shader draw failed ({exc}), falling back to IMAGE.")
                                _FEATHER_SHADER_FAILED = True
                                feather_sh = None

                        if not drew:
                            use_col = alpha < 0.999
                            if use_col:
                                if col_sh is None:
                                    col_sh = gpu.shader.from_builtin("IMAGE_COLOR")
                                sh = col_sh
                            else:
                                sh = img_sh
                            batch = batch_for_shader(
                                sh,
                                "TRI_FAN",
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
                    if align == "CENTER":
                        avail = max(8.0, (x1 - x) * 2.0)
                    draw_txt = ellipsize(fid, txt, avail)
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

    # -----------------------------------------------------------------------
    # Editor Host & Texture Cache Utilities
    # -----------------------------------------------------------------------

    def is_editor_tree(context, tree_id):
        sp = getattr(context, "space_data", None)
        return sp is not None and sp.type == "NODE_EDITOR" and getattr(sp, "tree_type", "") == tree_id

    def tag_redraw_tree(tree_id):
        try:
            wm = bpy.context.window_manager
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type == "NODE_EDITOR" and getattr(area.spaces.active, "tree_type", "") == tree_id:
                        area.tag_redraw()
        except Exception:
            pass

    _HIDE_TARGETS = {}  # tree_id -> (hide_ui, hide_toolbar, hide_header)
    _HIDE_PENDING = False

    def _hide_regions_tick():
        global _HIDE_PENDING
        _HIDE_PENDING = False
        try:
            wm = bpy.context.window_manager
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type != "NODE_EDITOR":
                        continue
                    sp = area.spaces.active
                    tid = getattr(sp, "tree_type", None)
                    if tid not in _HIDE_TARGETS:
                        continue
                    hide_ui, hide_toolbar, hide_header = _HIDE_TARGETS[tid]
                    changed = False
                    if hide_ui and getattr(sp, "show_region_ui", False):
                        sp.show_region_ui = False
                        changed = True
                    if hide_toolbar and getattr(sp, "show_region_toolbar", False):
                        sp.show_region_toolbar = False
                        changed = True
                    if hide_header and getattr(sp, "show_region_header", False):
                        sp.show_region_header = False
                        changed = True
                    if changed:
                        area.tag_redraw()
        except Exception:
            pass
        return None

    def schedule_hide_regions(tree_id, hide_ui=False, hide_toolbar=True, hide_header=False):
        global _HIDE_PENDING
        _HIDE_TARGETS[tree_id] = (bool(hide_ui), bool(hide_toolbar), bool(hide_header))
        if _HIDE_PENDING:
            return
        _HIDE_PENDING = True
        try:
            bpy.app.timers.register(_hide_regions_tick, first_interval=0.0)
        except Exception:
            _HIDE_PENDING = False

    def unregister_hide_regions(tree_id):
        _HIDE_TARGETS.pop(tree_id, None)
        if not _HIDE_TARGETS:
            try:
                if bpy.app.timers.is_registered(_hide_regions_tick):
                    bpy.app.timers.unregister(_hide_regions_tick)
            except Exception:
                pass

    def cleanup_temp_images(prefix):
        for img in list(bpy.data.images):
            if img.name.startswith(prefix):
                try:
                    bpy.data.images.remove(img)
                except Exception:
                    pass

    class TextureCache:
        """Bounded LRU cache of (GPUTexture, w, h) backed by temporary bpy.data.images."""

        def __init__(self, temp_prefix=".__dumb_ui_", max_items=48):
            self.temp_prefix = str(temp_prefix)
            self.max_items = max_items
            self._entries = OrderedDict()

        def _free_entry(self, img_name):
            img = bpy.data.images.get(img_name)
            if img is not None:
                try:
                    img.gl_free()
                except Exception:
                    pass
                if img.name.startswith(self.temp_prefix):
                    try:
                        bpy.data.images.remove(img)
                    except Exception:
                        pass

        def clear(self):
            for _k, (_tex, _w, _h, img_name) in self._entries.items():
                self._free_entry(img_name)
            self._entries.clear()

        def invalidate_prefix(self, prefix):
            for k in list(self._entries.keys()):
                if str(k).startswith(prefix):
                    _tex, _w, _h, img_name = self._entries.pop(k)
                    self._free_entry(img_name)

        def prune_unused(self, keep_filepaths):
            """Free cached FILE textures not referenced in keep_filepaths."""
            keep_set = set()
            for p in keep_filepaths or ():
                if not p:
                    continue
                try:
                    abs_p = os.path.normpath(bpy.path.abspath(p))
                except Exception:
                    abs_p = str(p)
                keep_set.add(os.path.normcase(abs_p))

            for k in list(self._entries.keys()):
                if not isinstance(k, str) or not k.startswith("FILE|"):
                    continue
                parts = k.split("|", 2)
                if len(parts) >= 2 and os.path.normcase(parts[1]) not in keep_set:
                    _tex, _w, _h, img_name = self._entries.pop(k)
                    self._free_entry(img_name)

        def _put(self, key, tex, w, h, img_name):
            while len(self._entries) >= self.max_items:
                _old_k, (_ot, _ow, _oh, old_name) = self._entries.popitem(last=False)
                self._free_entry(old_name)
            self._entries[key] = (tex, w, h, img_name)

        def get_file_texture(self, filepath):
            if not filepath:
                return None, 0, 0
            try:
                abs_p = os.path.normpath(bpy.path.abspath(filepath))
            except Exception:
                abs_p = filepath
            if not os.path.isfile(abs_p):
                return None, 0, 0
            try:
                mtime = os.path.getmtime(abs_p)
            except OSError:
                mtime = 0
            key = f"FILE|{abs_p}|{mtime}"
            if key in self._entries:
                self._entries.move_to_end(key)
                tex, w, h, _ = self._entries[key]
                return tex, w, h
            try:
                img = bpy.data.images.load(abs_p, check_existing=False)
                img.name = f"{self.temp_prefix}{uuid.uuid4().hex[:8]}"
                w, h = int(img.size[0]), int(img.size[1])
                if w <= 0 or h <= 0:
                    bpy.data.images.remove(img)
                    return None, 0, 0
                tex = gpu.texture.from_image(img)
                self._put(key, tex, w, h, img.name)
                return tex, w, h
            except Exception:
                return None, 0, 0

        def get_blender_image_texture(self, img_name, scene=None, force_reload=False):
            if not img_name:
                return None, 0, 0
            img = bpy.data.images.get(img_name)
            if img is None:
                return None, 0, 0

            if img_name == "Render Result" or img.type == "RENDER_RESULT":
                key = f"RR|{img_name}"
                if not force_reload and key in self._entries:
                    self._entries.move_to_end(key)
                    tex, w, h, _ = self._entries[key]
                    return tex, w, h
                self.invalidate_prefix(key)
                tmp_png = os.path.join(tempfile.gettempdir(), f"dumb_ui_rr_{os.getpid()}.png")
                try:
                    img.save_render(filepath=tmp_png, scene=scene or bpy.context.scene)
                except Exception:
                    return None, 0, 0
                if not os.path.isfile(tmp_png):
                    return None, 0, 0
                try:
                    tmp_img = bpy.data.images.load(tmp_png, check_existing=False)
                    tmp_img.name = f"{self.temp_prefix}{uuid.uuid4().hex[:8]}"
                    w, h = int(tmp_img.size[0]), int(tmp_img.size[1])
                    if w <= 0 or h <= 0:
                        bpy.data.images.remove(tmp_img)
                        return None, 0, 0
                    tex = gpu.texture.from_image(tmp_img)
                    self._put(key, tex, w, h, tmp_img.name)
                    return tex, w, h
                except Exception:
                    return None, 0, 0

            try:
                w, h = int(img.size[0]), int(img.size[1])
                if w <= 0 or h <= 0:
                    return None, 0, 0
                tex = gpu.texture.from_image(img)
                return tex, w, h
            except Exception:
                return None, 0, 0
