# GPU-accelerated natural media painting & watercolor simulation engine
# Uses Blender's built-in `gpu` module (Blender 4.2+ / 5.0+ Vulkan & OpenGL compatible)
# Safe to import outside Blender; callers can check `is_gpu_available()` and fall back to CPU `dumb_paint`.

import math
import numpy as np

import dumb_paint

try:
    import gpu
    from gpu_extras.batch import batch_for_shader
except ImportError:
    gpu = None
    batch_for_shader = None

_GPU_FAILED = False
_PAPER_TEX_CACHE = {}
_UNIT_QUAD_BATCH = {}

_SHADERS = {
    "dab": None,
    "blit": None,
    "wet_deposit": None,
    "wet_lift": None,
    "wet_step_dry": None,
    "wet_step_pigment": None,
    "wet_step_water": None,
    "wet_dry_all": None,
    "wet_preview": None,
}

BRUSH_ID_MAP = {
    "WATERCOLOR": 0,
    "OIL": 1,
    "PENCIL": 2,
    "CHARCOAL": 3,
    "MARKER": 4,
    "SMUDGE": 5,
    "ERASER": 6,
}


def is_gpu_available() -> bool:
    """Return True if Blender's gpu module is present and no fatal GPU/shader error occurred."""
    if gpu is None or batch_for_shader is None or _GPU_FAILED:
        return False
    if not hasattr(gpu, "types") or not hasattr(gpu, "shader"):
        return False
    if not hasattr(gpu.types, "GPUOffScreen") or not hasattr(gpu.types, "GPUShaderCreateInfo"):
        return False
    return True


def _mark_gpu_failed(context, exc):
    """Log shader/offscreen error and disable GPU path so callers fall back to CPU."""
    global _GPU_FAILED
    _GPU_FAILED = True
    print(f"dumb_paint_gpu: {context} failed ({exc}); falling back to CPU dumb_paint.")


def _get_unit_quad_batch(shader):
    """Return a cached TRIS unit quad batch ((0,0)..(1,1)) for the given shader."""
    key = id(shader)
    batch = _UNIT_QUAD_BATCH.get(key)
    if batch is None:
        batch = batch_for_shader(
            shader,
            "TRIS",
            {"pos": ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))},
            indices=((0, 1, 2), (0, 2, 3)),
        )
        _UNIT_QUAD_BATCH[key] = batch
    return batch


def _create_texture_from_f32(arr_rgba_f32, prefer_float=True):
    """Upload a (H, W, 4) float32 array to a GPUTexture, using RGBA16F with RGBA8 fallback."""
    h, w = arr_rgba_f32.shape[:2]
    flat = np.ascontiguousarray(arr_rgba_f32.astype(np.float32, copy=False)).ravel()
    buf = gpu.types.Buffer("FLOAT", w * h * 4, flat)
    fmt = "RGBA16F" if prefer_float else "RGBA8"
    try:
        return gpu.types.GPUTexture((w, h), format=fmt, data=buf)
    except Exception:
        if fmt != "RGBA8":
            return gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)
        raise


def get_paper_gpu_texture(paper_type="COLD_PRESS", size=256):
    """Upload cached (size, size) paper heightmap + (gx, gy) gradients into a GPUTexture.

    Channels: R = height [0, 1], G = grad_x, B = grad_y, A = 1.0.
    Returns None if GPU is unavailable or texture creation fails.
    """
    if not is_gpu_available():
        return None
    ptype = str(paper_type or "COLD_PRESS").upper()
    if ptype not in dumb_paint.PAPER_TYPES:
        ptype = "COLD_PRESS"
    key = (ptype, int(size))
    if key in _PAPER_TEX_CACHE:
        return _PAPER_TEX_CACHE[key]

    try:
        h, gx, gy = dumb_paint.get_paper_grain(ptype, size=int(size))
        s = h.shape[0]
        rgba = np.empty((s, s, 4), dtype=np.float32)
        rgba[..., 0] = h
        rgba[..., 1] = gx
        rgba[..., 2] = gy
        rgba[..., 3] = 1.0
        tex = _create_texture_from_f32(rgba, prefer_float=True)
        if hasattr(tex, "extend_mode"):
            try:
                tex.extend_mode = "REPEAT"
            except Exception:
                pass
        _PAPER_TEX_CACHE[key] = tex
        return tex
    except Exception as exc:
        _mark_gpu_failed("get_paper_gpu_texture", exc)
        return None


# ---------------------------------------------------------------------------
# Shared GLSL snippets (Blender 4.2+ / 5.0+ Vulkan & OpenGL compatible)
# ---------------------------------------------------------------------------

_GLSL_VERT_QUAD = """
void main() {
    vec2 uv = mix(uRectUV.xy, uRectUV.zw, pos);
    vUV = uv;
    vPixelPos = uv * uCanvasSize.xy;
    gl_Position = vec4(uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_GLSL_KM_HELPERS = """
vec3 srgb_to_linear_safe(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    vec3 lo = c / 12.92;
    vec3 hi = pow((c + 0.055) / 1.055, vec3(2.4));
    return mix(hi, lo, lessThanEqual(c, vec3(0.04045)));
}

vec3 linear_to_srgb_safe(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    vec3 lo = c * 12.92;
    vec3 hi = 1.055 * pow(max(c, vec3(1e-7)), vec3(1.0 / 2.4)) - 0.055;
    return mix(hi, lo, lessThanEqual(c, vec3(0.0031308)));
}

vec3 mix_pigment_rgb(vec3 rgb_a, vec3 rgb_b, float t) {
    float tc = clamp(t, 0.0, 1.0);
    vec3 ra = clamp(srgb_to_linear_safe(rgb_a), 0.004, 0.996);
    vec3 rb = clamp(srgb_to_linear_safe(rgb_b), 0.004, 0.996);
    vec3 ksa = ((1.0 - ra) * (1.0 - ra)) / (2.0 * ra);
    vec3 ksb = ((1.0 - rb) * (1.0 - rb)) / (2.0 * rb);
    vec3 ks = mix(ksa, ksb, tc);
    vec3 r_mix = 1.0 + ks - sqrt(max(vec3(0.0), ks * ks + 2.0 * ks));
    return linear_to_srgb_safe(r_mix);
}

vec4 composite_glaze(vec4 dst_rgba, vec3 src_rgb, float src_alpha) {
    float sa = clamp(src_alpha, 0.0, 1.0);
    float da = dst_rgba.a;
    float out_a = sa + da * (1.0 - sa);
    float safe_a = max(out_a, 1e-5);
    float blend_t = sa / max(sa + da * 0.65, 1e-5);
    vec3 km_rgb = mix_pigment_rgb(dst_rgba.rgb, src_rgb, blend_t);
    float has_dst = clamp(da * 4.0, 0.0, 1.0);
    vec3 mixed_rgb = mix(src_rgb, km_rgb, has_dst);
    vec3 out_rgb = (mixed_rgb * out_a) / safe_a;
    vec3 final_rgb = (out_a > 1e-5) ? out_rgb : dst_rgba.rgb;
    return vec4(final_rgb, out_a);
}

float hash12(vec2 p, float seed) {
    vec3 p3 = fract(vec3(p.xyx + seed * 17.31) * 0.1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return fract((p3.x + p3.y) * p3.z);
}
"""


def _compile_quad_shader(name, push_constants, samplers, frag_source):
    """Compile a GPUShaderCreateInfo quad shader with standard uRectUV + uCanvasSize."""
    info = gpu.types.GPUShaderCreateInfo()
    info.vertex_in(0, "VEC2", "pos")
    info.push_constant("VEC4", "uRectUV")
    info.push_constant("VEC4", "uCanvasSize")
    for ptype, pname in push_constants:
        info.push_constant(ptype, pname)
    for idx, stype, sname in samplers:
        info.sampler(idx, stype, sname)

    iface = gpu.types.GPUStageInterfaceInfo(f"dumb_paint_{name}_iface")
    iface.smooth("VEC2", "vUV")
    iface.smooth("VEC2", "vPixelPos")
    info.vertex_out(iface)
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source(_GLSL_VERT_QUAD)
    info.fragment_source(frag_source)
    return gpu.shader.create_from_info(info)


def _get_cached_shader(key, builder):
    """Return a cached shader or compile it safely, disabling GPU on failure."""
    if not is_gpu_available():
        return None
    if _SHADERS[key] is not None:
        return _SHADERS[key]
    try:
        sh = builder()
        _SHADERS[key] = sh
        return sh
    except Exception as exc:
        _mark_gpu_failed(f"shader '{key}'", exc)
        return None


def _get_blit_shader():
    def _build():
        return _compile_quad_shader(
            "blit",
            [],
            [(0, "FLOAT_2D", "uSrcTex")],
            """
            void main() {
                fragColor = texture(uSrcTex, vUV);
            }
            """,
        )

    return _get_cached_shader("blit", _build)


def _get_dab_shader():
    """Brush dab shader supporting Kubelka-Munk mixing and all 7 brush types."""
    def _build():
        # Push constants: uRectUV(16) + uCanvasSize(16) + 5*VEC4(80) = 112 bytes (< 128B Vulkan limit)
        push = [
            ("VEC4", "uBrushGeom"),    # (cx, cy, rad, pressure)
            ("VEC4", "uBrushTangent"), # (tx, ty, tilt_mag, seed)
            ("VEC4", "uBrushParams"),  # (hardness, strength, grain_str, wetness)
            ("VEC4", "uBrushColor"),   # (r, g, b, pickup_alpha)
            ("VEC4", "uBrushMode"),    # (brush_id, paper_size, 0, 0)
        ]
        samplers = [
            (0, "FLOAT_2D", "uCanvasTex"),
            (1, "FLOAT_2D", "uPaperTex"),
        ]
        frag = _GLSL_KM_HELPERS + """
        void main() {
            vec4 dst = texture(uCanvasTex, vUV);
            vec2 dxy = vPixelPos - uBrushGeom.xy;
            float rad = max(1.0, uBrushGeom.z);
            float p = clamp(uBrushGeom.w, 0.05, 1.0);
            vec2 tan_v = uBrushTangent.xy;
            float tilt_mag = clamp(uBrushTangent.z, 0.0, 1.0);
            float seed = uBrushTangent.w;

            float hardness = clamp(uBrushParams.x, 0.0, 1.0);
            float strength = clamp(uBrushParams.y, 0.02, 1.0);
            float grain_str = clamp(uBrushParams.z, 0.0, 1.0);
            float wetness = clamp(uBrushParams.w, 0.0, 1.0);

            vec3 col = uBrushColor.rgb;
            float pickup_a = clamp(uBrushColor.a, 0.0, 1.0);
            int btype = int(uBrushMode.x + 0.5);
            float paper_sz = max(16.0, uBrushMode.y);

            float u = dxy.x * tan_v.x + dxy.y * tan_v.y;
            float v = -dxy.x * tan_v.y + dxy.y * tan_v.x;
            float ph = texture(uPaperTex, fract(vPixelPos / paper_sz)).r;

            if (btype == 2) {
                // PENCIL
                float stretch = 1.0 + 1.15 * tilt_mag;
                float dist = sqrt((u / rad) * (u / rad) + (v / (rad * stretch)) * (v / (rad * stretch)));
                float falloff = clamp(1.0 - dist, 0.0, 1.0);
                if (hardness > 0.02) {
                    falloff = clamp(falloff / max(0.05, 1.0 - hardness * 0.75), 0.0, 1.0);
                }
                float tooth_thresh = (1.0 - p * 0.72) * (0.45 * grain_str);
                float tooth = clamp((ph - tooth_thresh) / max(0.15, 1.0 - tooth_thresh), 0.0, 1.0);
                tooth = (1.0 - grain_str * 0.85) + grain_str * 0.85 * tooth;
                float jitter = 0.88 + 0.12 * hash12(vPixelPos, seed);
                float alpha = clamp(falloff * tooth * jitter * strength * (0.35 + 0.65 * p), 0.0, 1.0);
                fragColor = composite_glaze(dst, col, alpha);
                return;
            }

            if (btype == 3) {
                // CHARCOAL
                float stretch = 1.0 + 0.75 * tilt_mag;
                float dist = sqrt((u / (rad * 1.15)) * (u / (rad * 1.15)) + (v / (rad * stretch)) * (v / (rad * stretch)));
                float falloff = pow(clamp(1.0 - dist, 0.0, 1.0), 1.3 - 0.6 * hardness);
                float speckle = hash12(vPixelPos, seed);
                float grain_mask = clamp((ph * 0.8 + speckle * 0.25) - (1.0 - p) * 0.35 * grain_str, 0.0, 1.0);
                float tooth = (1.0 - grain_str * 0.90) + grain_str * 0.90 * grain_mask;
                float alpha = clamp(falloff * tooth * strength * (0.45 + 0.55 * p), 0.0, 1.0);
                fragColor = composite_glaze(dst, col, alpha);
                return;
            }

            if (btype == 4) {
                // MARKER (chisel tip)
                float half_len = rad * 0.85;
                float half_wid = rad * 0.38;
                float cu = max(abs(u) - half_len * 0.35, 0.0);
                float cv = max(abs(v) - half_wid * 0.35, 0.0);
                float dist = sqrt((cu / max(1.0, half_len * 0.65)) * (cu / max(1.0, half_len * 0.65)) +
                                  (cv / max(1.0, half_wid * 0.65)) * (cv / max(1.0, half_wid * 0.65)));
                float mask = clamp((1.0 - dist) / max(0.05, 1.0 - hardness * 0.85), 0.0, 1.0);
                float alpha = clamp(mask * strength * (0.55 + 0.45 * p), 0.0, 1.0);
                fragColor = composite_glaze(dst, col, alpha);
                return;
            }

            if (btype == 0) {
                // WATERCOLOR (dry fallback / direct glaze)
                float dist = length(vec2(u, v)) / rad;
                float soft_edge = clamp(1.0 - dist, 0.0, 1.0);
                if (hardness > 0.02) {
                    soft_edge = clamp(soft_edge / max(0.05, 1.0 - hardness * 0.65), 0.0, 1.0);
                }
                float valley = 1.0 - ph;
                float gran = (1.0 - 0.45 * grain_str) + (0.60 * grain_str) * valley;
                float rim = exp(-((dist - 0.82) * (dist - 0.82)) / 0.025) * 0.25;
                float pig_a = clamp((soft_edge + rim * soft_edge) * gran * strength * (0.28 + 0.55 * p), 0.0, 0.95);
                fragColor = composite_glaze(dst, col, pig_a);
                return;
            }

            if (btype == 1) {
                // OIL (procedural bristle streaks + optical mixing)
                float dist = length(vec2(u, v)) / rad;
                float falloff = clamp((1.0 - dist) / max(0.05, 1.0 - hardness * 0.70), 0.0, 1.0);
                float bristles = 0.62 + 0.38 * sin(v * (6.0 / max(2.0, rad * 0.22)) + sin(u * 0.15) * 1.4);
                float mask = clamp(falloff * bristles * strength * (0.40 + 0.60 * p), 0.0, 1.0);
                fragColor = composite_glaze(dst, col, mask);
                return;
            }

            if (btype == 5) {
                // SMUDGE
                float dist = length(vec2(u, v)) / rad;
                float falloff = clamp((1.0 - dist) / max(0.05, 1.0 - hardness * 0.75), 0.0, 1.0);
                float blend_a = clamp(falloff * strength * (0.45 + 0.45 * p), 0.0, 0.92);
                fragColor = (pickup_a > 1e-4) ? composite_glaze(dst, col, blend_a * pickup_a) : dst;
                return;
            }

            // ERASER (btype == 6)
            float dist = length(vec2(u, v)) / rad;
            float falloff = clamp((1.0 - dist) / max(0.05, 1.0 - hardness * 0.80), 0.0, 1.0);
            float erase_a = clamp(falloff * strength * (0.40 + 0.60 * p), 0.0, 1.0);
            fragColor = vec4(dst.rgb, dst.a * (1.0 - erase_a));
        }
        """
        return _compile_quad_shader("dab", push, samplers, frag)

    return _get_cached_shader("dab", _build)


def _get_wet_deposit_shader():
    def _build():
        push = [
            ("VEC4", "uDepositColor"),  # (r, g, b, scalar_pig_a)
            ("VEC4", "uDepositFlags"),  # (scalar_water_a, use_mask_tex, is_water_pass, 0)
        ]
        samplers = [
            (0, "FLOAT_2D", "uSrcTex"),
            (1, "FLOAT_2D", "uMaskTex"),
        ]
        frag = _GLSL_KM_HELPERS + """
        void main() {
            vec4 cur = texture(uSrcTex, vUV);
            float pa = uDepositColor.a;
            float wa = uDepositFlags.x;
            if (uDepositFlags.y > 0.5) {
                vec2 m = texture(uMaskTex, vUV).rg;
                pa = m.r;
                wa = m.g;
            }
            pa = clamp(pa, 0.0, 1.0);
            wa = clamp(wa, 0.0, 1.0);
            if (uDepositFlags.z > 0.5) {
                float w_new = clamp(cur.r + wa * (1.0 - cur.r * 0.35), 0.0, 1.5);
                fragColor = vec4(w_new, 0.0, 0.0, 1.0);
                return;
            }
            float cur_a = cur.a;
            float new_a = clamp(cur_a + pa * (1.0 - cur_a * 0.65), 0.0, 1.0);
            float has_cur = clamp(cur_a * 5.0, 0.0, 1.0);
            float t = pa / max(pa + cur_a, 1e-5);
            vec3 km = mix_pigment_rgb(cur.rgb, uDepositColor.rgb, t);
            vec3 out_rgb = mix(uDepositColor.rgb, km, has_cur);
            fragColor = vec4(out_rgb, new_a);
        }
        """
        return _compile_quad_shader("wet_deposit", push, samplers, frag)

    return _get_cached_shader("wet_deposit", _build)


def _get_wet_lift_shader():
    def _build():
        push = [("VEC4", "uLiftParams")]  # (scalar_erase, use_mask_tex, is_water_pass, 0)
        samplers = [
            (0, "FLOAT_2D", "uSrcTex"),
            (1, "FLOAT_2D", "uMaskTex"),
        ]
        frag = """
        void main() {
            vec4 cur = texture(uSrcTex, vUV);
            float erase_a = (uLiftParams.y > 0.5) ? texture(uMaskTex, vUV).r : uLiftParams.x;
            float keep = 1.0 - clamp(erase_a, 0.0, 1.0);
            if (uLiftParams.z > 0.5) {
                fragColor = vec4(cur.r * keep, 0.0, 0.0, 1.0);
            } else {
                fragColor = vec4(cur.rgb, cur.a * keep);
            }
        }
        """
        return _compile_quad_shader("wet_lift", push, samplers, frag)

    return _get_cached_shader("wet_lift", _build)


_GLSL_WET_STEP_COMMON = """
void compute_wet_step(
    vec2 uv, vec2 px, vec2 inv_sz, float dt, float gs, float paper_sz,
    out float w_next, out float evap, out vec4 p_next, out float dep_a
) {
    vec2 duv_x = vec2(inv_sz.x, 0.0);
    vec2 duv_y = vec2(0.0, inv_sz.y);

    float wc = texture(uWaterTex, uv).r;
    float w_l = texture(uWaterTex, uv - duv_x).r;
    float w_r = texture(uWaterTex, uv + duv_x).r;
    float w_u = texture(uWaterTex, uv - duv_y).r;
    float w_d = texture(uWaterTex, uv + duv_y).r;
    float w_avg = 0.25 * (w_l + w_r + w_u + w_d);

    vec3 paper = texture(uPaperTex, fract(px / paper_sz)).rgb;
    float ph = paper.r;
    float pgx = paper.g;
    float pgy = paper.b;

    float flow = clamp(0.18 * dt * max(wc, w_avg), 0.0, 0.35);
    float slope_x = -pgx * 0.25;
    float slope_y = -pgy * 0.25;
    w_next = wc + flow * (w_avg - wc) + 0.06 * dt * (
        slope_x * (w_r - w_l) + slope_y * (w_d - w_u)
    );

    vec4 pc = texture(uPigmentTex, uv);
    vec4 p_avg = 0.25 * (
        texture(uPigmentTex, uv - duv_x) +
        texture(uPigmentTex, uv + duv_x) +
        texture(uPigmentTex, uv - duv_y) +
        texture(uPigmentTex, uv + duv_y)
    );
    float p_flow = clamp(0.16 * dt * max(wc, w_avg), 0.0, 0.32);
    p_next = pc + p_flow * (p_avg - pc);

    float edge = clamp(wc * (1.0 - w_avg * 0.85), 0.0, 1.0);
    float edge_boost = 1.0 + 0.35 * edge;
    float evap_rate = 0.045 * dt;
    evap = min(w_next, evap_rate + 0.03 * dt * (1.0 - wc * 0.5));
    float dry_frac = (w_next > 1e-4) ? clamp(evap / max(w_next, 1e-4), 0.0, 1.0) : 1.0;

    float valley = 1.0 - ph;
    float gran = (1.0 - 0.55 * gs) + (0.85 * gs) * valley;
    dep_a = clamp(p_next.a * dry_frac * edge_boost * gran, 0.0, 1.0);
}
"""


def _get_wet_step_dry_shader():
    def _build():
        push = [("VEC4", "uStepParams")]  # (dt, grain_strength, paper_size, 0)
        samplers = [
            (0, "FLOAT_2D", "uDryTex"),
            (1, "FLOAT_2D", "uWaterTex"),
            (2, "FLOAT_2D", "uPigmentTex"),
            (3, "FLOAT_2D", "uPaperTex"),
        ]
        frag = _GLSL_KM_HELPERS + _GLSL_WET_STEP_COMMON + """
        void main() {
            vec4 dry_c = texture(uDryTex, vUV);
            float w_next, evap, dep_a;
            vec4 p_next;
            compute_wet_step(
                vUV, vPixelPos, uCanvasSize.zw,
                uStepParams.x, clamp(uStepParams.y, 0.0, 1.0), max(16.0, uStepParams.z),
                w_next, evap, p_next, dep_a
            );
            fragColor = (dep_a > 1e-4) ? composite_glaze(dry_c, p_next.rgb, dep_a) : dry_c;
        }
        """
        return _compile_quad_shader("wet_step_dry", push, samplers, frag)

    return _get_cached_shader("wet_step_dry", _build)


def _get_wet_step_pigment_shader():
    def _build():
        push = [("VEC4", "uStepParams")]
        samplers = [
            (0, "FLOAT_2D", "uWaterTex"),
            (1, "FLOAT_2D", "uPigmentTex"),
            (2, "FLOAT_2D", "uPaperTex"),
        ]
        frag = _GLSL_WET_STEP_COMMON + """
        void main() {
            float w_next, evap, dep_a;
            vec4 p_next;
            compute_wet_step(
                vUV, vPixelPos, uCanvasSize.zw,
                uStepParams.x, clamp(uStepParams.y, 0.0, 1.0), max(16.0, uStepParams.z),
                w_next, evap, p_next, dep_a
            );
            float dry_frac = (w_next > 1e-4) ? clamp(evap / max(w_next, 1e-4), 0.0, 1.0) : 1.0;
            if (dep_a > 1e-4) {
                p_next.a = clamp(p_next.a * (1.0 - dry_frac * 0.92), 0.0, 1.0);
            }
            fragColor = p_next;
        }
        """
        return _compile_quad_shader("wet_step_pigment", push, samplers, frag)

    return _get_cached_shader("wet_step_pigment", _build)


def _get_wet_step_water_shader():
    def _build():
        push = [("VEC4", "uStepParams")]
        samplers = [
            (0, "FLOAT_2D", "uWaterTex"),
            (1, "FLOAT_2D", "uPigmentTex"),
            (2, "FLOAT_2D", "uPaperTex"),
        ]
        frag = _GLSL_WET_STEP_COMMON + """
        void main() {
            float w_next, evap, dep_a;
            vec4 p_next;
            compute_wet_step(
                vUV, vPixelPos, uCanvasSize.zw,
                uStepParams.x, clamp(uStepParams.y, 0.0, 1.0), max(16.0, uStepParams.z),
                w_next, evap, p_next, dep_a
            );
            fragColor = vec4(clamp(w_next - evap, 0.0, 1.5), 0.0, 0.0, 1.0);
        }
        """
        return _compile_quad_shader("wet_step_water", push, samplers, frag)

    return _get_cached_shader("wet_step_water", _build)


def _get_wet_dry_all_shader():
    def _build():
        push = [("VEC4", "uDryParams")]  # (grain_strength, paper_size, preview_scale, 0)
        samplers = [
            (0, "FLOAT_2D", "uDryTex"),
            (1, "FLOAT_2D", "uPigmentTex"),
            (2, "FLOAT_2D", "uPaperTex"),
        ]
        frag = _GLSL_KM_HELPERS + """
        void main() {
            vec4 dry_c = texture(uDryTex, vUV);
            vec4 pig = texture(uPigmentTex, vUV);
            if (pig.a <= 1e-4) {
                fragColor = dry_c;
                return;
            }
            float gs = clamp(uDryParams.x, 0.0, 1.0);
            float ph = texture(uPaperTex, fract(vPixelPos / max(16.0, uDryParams.y))).r;
            float gran = (1.0 - 0.50 * gs) + (0.75 * gs) * (1.0 - ph);
            float dep_a = clamp(pig.a * gran * uDryParams.z, 0.0, 1.0);
            fragColor = composite_glaze(dry_c, pig.rgb, dep_a);
        }
        """
        return _compile_quad_shader("wet_dry_all", push, samplers, frag)

    return _get_cached_shader("wet_dry_all", _build)


def _get_wet_preview_shader():
    def _build():
        samplers = [
            (0, "FLOAT_2D", "uDryTex"),
            (1, "FLOAT_2D", "uPigmentTex"),
        ]
        frag = _GLSL_KM_HELPERS + """
        void main() {
            vec4 dry_c = texture(uDryTex, vUV);
            vec4 pig = texture(uPigmentTex, vUV);
            if (pig.a <= 1e-4) {
                fragColor = dry_c;
                return;
            }
            fragColor = composite_glaze(dry_c, pig.rgb, pig.a * 0.92);
        }
        """
        return _compile_quad_shader("wet_preview", [], samplers, frag)

    return _get_cached_shader("wet_preview", _build)


class WetCanvasGPU:
    """GPU-resident ping-pong watercolor fluid, pigment, and dry-canvas simulation."""

    def __init__(self, width, height):
        self.w = max(1, int(width))
        self.h = max(1, int(height))
        self.active_bbox = None
        self._max_water_est = 0.0
        self._is_float_fmt = True

        self._dry_pair = [None, None]
        self._wet_pair = [None, None]
        self._water_pair = [None, None]
        self._preview_offscreen = None
        self._dry_idx = 0
        self._wet_idx = 0
        self._water_idx = 0

        if not is_gpu_available():
            raise RuntimeError("GPU module is not available.")

        try:
            for i in range(2):
                self._dry_pair[i], is_f = self._alloc_offscreen()
                self._wet_pair[i], _ = self._alloc_offscreen()
                self._water_pair[i], _ = self._alloc_offscreen()
                self._is_float_fmt = self._is_float_fmt and is_f
            self._preview_offscreen, _ = self._alloc_offscreen()
            self.clear()
        except Exception as exc:
            self.free()
            _mark_gpu_failed("WetCanvasGPU.__init__", exc)
            raise

    def _alloc_offscreen(self):
        try:
            return gpu.types.GPUOffScreen(self.w, self.h, format="RGBA16F"), True
        except Exception:
            return gpu.types.GPUOffScreen(self.w, self.h, format="RGBA8"), False

    def _clear_offscreen(self, offscreen):
        with offscreen.bind():
            gpu.state.blend_set("NONE")
            fb = gpu.state.active_framebuffer_get()
            fb.clear(color=(0.0, 0.0, 0.0, 0.0))

    def clear(self):
        """Clear wet water and pigment buffers (preserves dry canvas)."""
        for off in self._wet_pair:
            if off is not None:
                self._clear_offscreen(off)
        for off in self._water_pair:
            if off is not None:
                self._clear_offscreen(off)
        self.active_bbox = None
        self._max_water_est = 0.0

    def clear_all(self):
        """Clear both dry canvas and wet buffers."""
        for off in self._dry_pair:
            if off is not None:
                self._clear_offscreen(off)
        self.clear()

    def is_wet(self):
        return self.active_bbox is not None

    def _expand_bbox(self, x0, y0, x1, y1):
        cx0 = max(0, int(x0))
        cy0 = max(0, int(y0))
        cx1 = min(self.w, int(x1))
        cy1 = min(self.h, int(y1))
        if cx1 <= cx0 or cy1 <= cy0:
            return
        if self.active_bbox is None:
            self.active_bbox = [cx0, cy0, cx1, cy1]
        else:
            bx0, by0, bx1, by1 = self.active_bbox
            self.active_bbox = [min(bx0, cx0), min(by0, cy0), max(bx1, cx1), max(by1, cy1)]

    def _roi_uv(self, x0, y0, x1, y1):
        return (
            float(x0) / float(self.w),
            float(y0) / float(self.h),
            float(x1) / float(self.w),
            float(y1) / float(self.h),
        )

    def _canvas_size_vec(self):
        return (float(self.w), float(self.h), 1.0 / float(self.w), 1.0 / float(self.h))

    def _draw_quad(self, shader, target_offscreen, rect_uv=(0.0, 0.0, 1.0, 1.0), uniforms=None, textures=None):
        with target_offscreen.bind():
            gpu.state.blend_set("NONE")
            shader.bind()
            shader.uniform_float("uRectUV", rect_uv)
            shader.uniform_float("uCanvasSize", self._canvas_size_vec())
            if uniforms:
                for uname, uval in uniforms.items():
                    shader.uniform_float(uname, uval)
            if textures:
                for tname, tex in textures.items():
                    shader.uniform_sampler(tname, tex)
            _get_unit_quad_batch(shader).draw(shader)

    def _blit(self, src_tex, dst_offscreen, rect_uv=(0.0, 0.0, 1.0, 1.0)):
        sh = _get_blit_shader()
        if sh is None:
            return False
        self._draw_quad(sh, dst_offscreen, rect_uv=rect_uv, textures={"uSrcTex": src_tex})
        return True

    def deposit(self, x0, y0, x1, y1, rgb, pig_alpha, water_amt):
        """Deposit wet pigment and water into the wet ping-pong buffers over ROI [y0:y1, x0:x1]."""
        if x1 <= x0 or y1 <= y0 or not is_gpu_available():
            return
        sh = _get_wet_deposit_shader()
        if sh is None:
            return

        rw, rh = int(x1 - x0), int(y1 - y0)
        is_arr = isinstance(pig_alpha, np.ndarray) or isinstance(water_amt, np.ndarray)
        mask_tex = None
        if is_arr:
            pa_arr = np.broadcast_to(np.asarray(pig_alpha, dtype=np.float32), (rh, rw))
            wa_arr = np.broadcast_to(np.asarray(water_amt, dtype=np.float32), (rh, rw))
            rgba = np.zeros((rh, rw, 4), dtype=np.float32)
            rgba[..., 0] = pa_arr
            rgba[..., 1] = wa_arr
            rgba[..., 3] = 1.0
            mask_tex = _create_texture_from_f32(rgba, prefer_float=True)
            scalar_pa, scalar_wa = 0.0, float(np.max(wa_arr))
        else:
            scalar_pa = float(pig_alpha)
            scalar_wa = float(water_amt)
            mask_tex = get_paper_gpu_texture("COLD_PRESS")

        rect_uv = self._roi_uv(x0, y0, x1, y1)
        col = tuple(float(c) for c in rgb[:3])

        # Sync ping-pong targets before partial ROI draw
        src_wet = self._wet_pair[self._wet_idx]
        dst_wet = self._wet_pair[1 - self._wet_idx]
        self._blit(src_wet.texture_color, dst_wet)
        self._draw_quad(
            sh,
            dst_wet,
            rect_uv=rect_uv,
            uniforms={
                "uDepositColor": (col[0], col[1], col[2], scalar_pa),
                "uDepositFlags": (scalar_wa, 1.0 if is_arr else 0.0, 0.0, 0.0),
            },
            textures={"uSrcTex": src_wet.texture_color, "uMaskTex": mask_tex},
        )
        self._wet_idx = 1 - self._wet_idx

        src_wat = self._water_pair[self._water_idx]
        dst_wat = self._water_pair[1 - self._water_idx]
        self._blit(src_wat.texture_color, dst_wat)
        self._draw_quad(
            sh,
            dst_wat,
            rect_uv=rect_uv,
            uniforms={
                "uDepositColor": (col[0], col[1], col[2], scalar_pa),
                "uDepositFlags": (scalar_wa, 1.0 if is_arr else 0.0, 1.0, 0.0),
            },
            textures={"uSrcTex": src_wat.texture_color, "uMaskTex": mask_tex},
        )
        self._water_idx = 1 - self._water_idx

        if is_arr and mask_tex is not None:
            del mask_tex

        self._max_water_est = min(1.5, self._max_water_est + scalar_wa)
        self._expand_bbox(x0 - 2, y0 - 2, x1 + 2, y1 + 2)

    def lift(self, x0, y0, x1, y1, erase_mask):
        """Lift wet water and pigment over ROI [y0:y1, x0:x1] (used by Eraser)."""
        if x1 <= x0 or y1 <= y0 or self.active_bbox is None or not is_gpu_available():
            return
        sh = _get_wet_lift_shader()
        if sh is None:
            return

        rw, rh = int(x1 - x0), int(y1 - y0)
        is_arr = isinstance(erase_mask, np.ndarray)
        if is_arr:
            m_arr = np.broadcast_to(np.asarray(erase_mask, dtype=np.float32), (rh, rw))
            rgba = np.zeros((rh, rw, 4), dtype=np.float32)
            rgba[..., 0] = m_arr
            rgba[..., 3] = 1.0
            mask_tex = _create_texture_from_f32(rgba, prefer_float=True)
            scalar_e = 0.0
        else:
            scalar_e = float(erase_mask)
            mask_tex = get_paper_gpu_texture("COLD_PRESS")

        rect_uv = self._roi_uv(x0, y0, x1, y1)
        src_wet = self._wet_pair[self._wet_idx]
        dst_wet = self._wet_pair[1 - self._wet_idx]
        self._blit(src_wet.texture_color, dst_wet)
        self._draw_quad(
            sh,
            dst_wet,
            rect_uv=rect_uv,
            uniforms={"uLiftParams": (scalar_e, 1.0 if is_arr else 0.0, 0.0, 0.0)},
            textures={"uSrcTex": src_wet.texture_color, "uMaskTex": mask_tex},
        )
        self._wet_idx = 1 - self._wet_idx

        src_wat = self._water_pair[self._water_idx]
        dst_wat = self._water_pair[1 - self._water_idx]
        self._blit(src_wat.texture_color, dst_wat)
        self._draw_quad(
            sh,
            dst_wat,
            rect_uv=rect_uv,
            uniforms={"uLiftParams": (scalar_e, 1.0 if is_arr else 0.0, 1.0, 0.0)},
            textures={"uSrcTex": src_wat.texture_color, "uMaskTex": mask_tex},
        )
        self._water_idx = 1 - self._water_idx

        if is_arr and mask_tex is not None:
            del mask_tex

    def stamp_dab(
        self,
        brush_type,
        cx,
        cy,
        radius,
        pressure=1.0,
        tilt_xy=(0.0, 0.0),
        tx=1.0,
        ty=0.0,
        hardness=0.35,
        strength=0.75,
        wetness=0.70,
        grain=0.65,
        color=(0.1, 0.1, 0.1),
        pickup_alpha=0.0,
        paper_type="COLD_PRESS",
        seed=0.0,
    ):
        """Render a brush dab over its tight pixel ROI into the dry_canvas ping-pong target."""
        if not is_gpu_available():
            return False, None
        sh = _get_dab_shader()
        paper_tex = get_paper_gpu_texture(paper_type)
        if sh is None or paper_tex is None:
            return False, None

        btype = str(brush_type or "WATERCOLOR").upper()
        bid = BRUSH_ID_MAP.get(btype, 0)
        rad = max(1.5, float(radius))
        tilt_mag = min(1.0, math.hypot(float(tilt_xy[0]), float(tilt_xy[1])))
        pad = int(math.ceil(rad * (1.0 + 0.9 * tilt_mag if btype in ("PENCIL", "CHARCOAL") else 1.0))) + 2
        x0 = max(0, int(math.floor(cx - pad)))
        x1 = min(self.w, int(math.ceil(cx + pad)) + 1)
        y0 = max(0, int(math.floor(cy - pad)))
        y1 = min(self.h, int(math.ceil(cy + pad)) + 1)
        if x1 <= x0 or y1 <= y0:
            return False, None

        rect_uv = self._roi_uv(x0, y0, x1, y1)
        src_dry = self._dry_pair[self._dry_idx]
        dst_dry = self._dry_pair[1 - self._dry_idx]
        self._blit(src_dry.texture_color, dst_dry)
        self._draw_quad(
            sh,
            dst_dry,
            rect_uv=rect_uv,
            uniforms={
                "uBrushGeom": (float(cx), float(cy), rad, float(pressure)),
                "uBrushTangent": (float(tx), float(ty), tilt_mag, float(seed)),
                "uBrushParams": (float(hardness), float(strength), float(grain), float(wetness)),
                "uBrushColor": (float(color[0]), float(color[1]), float(color[2]), float(pickup_alpha)),
                "uBrushMode": (float(bid), 256.0, 0.0, 0.0),
            },
            textures={
                "uCanvasTex": src_dry.texture_color,
                "uPaperTex": paper_tex,
            },
        )
        self._dry_idx = 1 - self._dry_idx
        return True, (x0, y0, x1, y1)

    def step(self, paper_type="COLD_PRESS", grain_strength=0.65, dt=1.0):
        """Advance wet capillary diffusion, backrun edge darkening, and evaporation on GPU."""
        if self.active_bbox is None or not is_gpu_available():
            return False, False, None

        if self._max_water_est < 0.008:
            bx0, by0, bx1, by1 = self.active_bbox
            self.dry_all(paper_type=paper_type, grain_strength=grain_strength)
            return True, False, (bx0, by0, bx1, by1)

        sh_dry = _get_wet_step_dry_shader()
        sh_pig = _get_wet_step_pigment_shader()
        sh_wat = _get_wet_step_water_shader()
        paper_tex = get_paper_gpu_texture(paper_type)
        if sh_dry is None or sh_pig is None or sh_wat is None or paper_tex is None:
            return False, False, None

        bx0, by0, bx1, by1 = self.active_bbox
        x0 = max(0, bx0 - 2)
        y0 = max(0, by0 - 2)
        x1 = min(self.w, bx1 + 2)
        y1 = min(self.h, by1 + 2)
        rect_uv = self._roi_uv(x0, y0, x1, y1)
        step_params = (float(dt), float(grain_strength), 256.0, 0.0)

        src_dry = self._dry_pair[self._dry_idx]
        dst_dry = self._dry_pair[1 - self._dry_idx]
        src_wet = self._wet_pair[self._wet_idx]
        dst_wet = self._wet_pair[1 - self._wet_idx]
        src_wat = self._water_pair[self._water_idx]
        dst_wat = self._water_pair[1 - self._water_idx]

        # 1. Update dry canvas with evaporating pigment
        self._blit(src_dry.texture_color, dst_dry)
        self._draw_quad(
            sh_dry,
            dst_dry,
            rect_uv=rect_uv,
            uniforms={"uStepParams": step_params},
            textures={
                "uDryTex": src_dry.texture_color,
                "uWaterTex": src_wat.texture_color,
                "uPigmentTex": src_wet.texture_color,
                "uPaperTex": paper_tex,
            },
        )

        # 2. Update pigment advection & remaining alpha
        self._blit(src_wet.texture_color, dst_wet)
        self._draw_quad(
            sh_pig,
            dst_wet,
            rect_uv=rect_uv,
            uniforms={"uStepParams": step_params},
            textures={
                "uWaterTex": src_wat.texture_color,
                "uPigmentTex": src_wet.texture_color,
                "uPaperTex": paper_tex,
            },
        )

        # 3. Update water diffusion & evaporation
        self._blit(src_wat.texture_color, dst_wat)
        self._draw_quad(
            sh_wat,
            dst_wat,
            rect_uv=rect_uv,
            uniforms={"uStepParams": step_params},
            textures={
                "uWaterTex": src_wat.texture_color,
                "uPigmentTex": src_wet.texture_color,
                "uPaperTex": paper_tex,
            },
        )

        self._dry_idx = 1 - self._dry_idx
        self._wet_idx = 1 - self._wet_idx
        self._water_idx = 1 - self._water_idx

        self._max_water_est = max(0.0, self._max_water_est - 0.045 * float(dt))
        self.active_bbox = [x0, y0, x1, y1]
        if self._max_water_est < 0.008:
            self.dry_all(paper_type=paper_type, grain_strength=grain_strength)
            return True, False, (x0, y0, x1, y1)
        return True, True, (x0, y0, x1, y1)

    def dry_all(self, paper_type="COLD_PRESS", grain_strength=0.65):
        """Immediately settle all remaining wet pigment into dry_canvas and clear wet buffers."""
        if self.active_bbox is None or not is_gpu_available():
            return False
        sh = _get_wet_dry_all_shader()
        paper_tex = get_paper_gpu_texture(paper_type)
        if sh is None or paper_tex is None:
            self.clear()
            return False

        src_dry = self._dry_pair[self._dry_idx]
        dst_dry = self._dry_pair[1 - self._dry_idx]
        src_wet = self._wet_pair[self._wet_idx]
        self._draw_quad(
            sh,
            dst_dry,
            rect_uv=(0.0, 0.0, 1.0, 1.0),
            uniforms={"uDryParams": (float(grain_strength), 256.0, 1.0, 0.0)},
            textures={
                "uDryTex": src_dry.texture_color,
                "uPigmentTex": src_wet.texture_color,
                "uPaperTex": paper_tex,
            },
        )
        self._dry_idx = 1 - self._dry_idx
        self.clear()
        return True

    def get_preview_texture(self):
        """Return a GPUTexture with wet pigment composited over dry_canvas."""
        if not is_gpu_available():
            return None
        dry_tex = self._dry_pair[self._dry_idx].texture_color
        if self.active_bbox is None:
            return dry_tex
        sh = _get_wet_preview_shader()
        if sh is None or self._preview_offscreen is None:
            return dry_tex
        self._draw_quad(
            sh,
            self._preview_offscreen,
            rect_uv=(0.0, 0.0, 1.0, 1.0),
            textures={
                "uDryTex": dry_tex,
                "uPigmentTex": self._wet_pair[self._wet_idx].texture_color,
            },
        )
        return self._preview_offscreen.texture_color

    def readback_rgba(self) -> np.ndarray:
        """Read back the current dry_canvas as a (H, W, 4) float32 numpy array."""
        if not is_gpu_available() or self._dry_pair[self._dry_idx] is None:
            return np.zeros((self.h, self.w, 4), dtype=np.float32)
        tex = self._dry_pair[self._dry_idx].texture_color
        buf = tex.read()
        arr = np.asarray(buf, dtype=np.float32).reshape((self.h, self.w, 4))
        if not self._is_float_fmt:
            arr = arr / 255.0
        return np.ascontiguousarray(arr)

    def upload_rgba(self, arr):
        """Upload a (H, W, 4) float32 numpy array into the dry_canvas ping-pong target."""
        if not is_gpu_available() or self._dry_pair[self._dry_idx] is None:
            return
        arr_f32 = np.ascontiguousarray(np.asarray(arr, dtype=np.float32))
        if arr_f32.shape[:2] != (self.h, self.w):
            raise ValueError(f"Expected shape ({self.h}, {self.w}, 4), got {arr_f32.shape}")
        tex = _create_texture_from_f32(arr_f32, prefer_float=self._is_float_fmt)
        self._blit(tex, self._dry_pair[self._dry_idx])
        del tex

    def free(self):
        """Release all GPUOffScreen buffers so VRAM is cleanly freed."""
        for pair in (self._dry_pair, self._wet_pair, self._water_pair):
            for i in range(len(pair)):
                if pair[i] is not None:
                    try:
                        pair[i].free()
                    except Exception:
                        pass
                    pair[i] = None
        if self._preview_offscreen is not None:
            try:
                self._preview_offscreen.free()
            except Exception:
                pass
            self._preview_offscreen = None
