# Tooltip: Convert selected 3D mesh(es) into native Blender 5.3 3D Gaussian Splats with full degree-3 Spherical Harmonics (no rendering)

import math
import time
import bpy
import numpy as np
from mathutils import Vector


class _ProgressReporter:
    """Native Blender progress cursor + status-bar + console reporter with sub-range support."""

    def __init__(self, context=None, min_pct: float = 0.0, max_pct: float = 100.0,
                 prefix: str = "", _root=None):
        self._root = _root if _root is not None else self
        self._min = min_pct
        self._max = max_pct
        self._prefix = prefix
        if _root is None:
            self._wm = getattr(context, 'window_manager', None) if context else None
            self._ws = getattr(context, 'workspace', None) if context else None
            self._active = False
            self._last_stage = None

    def begin(self, label: str = "Converting to Gaussian Splat..."):
        root = self._root
        if not root._active:
            root._active = True
            if root._wm is not None and not bpy.app.background:
                try:
                    root._wm.progress_begin(0, 100)
                except Exception:
                    pass
        self.update(0.0, label)

    def sub(self, start_frac: float, end_frac: float, prefix: str = "") -> "_ProgressReporter":
        span = self._max - self._min
        s_pct = self._min + span * max(0.0, min(1.0, start_frac))
        e_pct = self._min + span * max(0.0, min(1.0, end_frac))
        joined = f"{self._prefix} | {prefix}" if (self._prefix and prefix) else (prefix or self._prefix)
        return _ProgressReporter(min_pct=s_pct, max_pct=e_pct, prefix=joined, _root=self._root)

    def update(self, frac: float, label: str | None = None):
        root = self._root
        clamped = max(0.0, min(1.0, float(frac)))
        pct = self._min + (self._max - self._min) * clamped
        full_label = f"{self._prefix}: {label}" if (self._prefix and label) else (label or self._prefix)
        if root._wm is not None and not bpy.app.background:
            try:
                root._wm.progress_update(int(round(pct)))
            except Exception:
                pass
        if root._ws is not None and not bpy.app.background and full_label:
            try:
                root._ws.status_text_set(f"[{int(round(pct)):3d}%] {full_label}")
            except Exception:
                pass
        if full_label and full_label != root._last_stage:
            root._last_stage = full_label
            print(f"[MeshToGaussianSplat] [{int(round(pct)):3d}%] {full_label}")

    def end(self):
        root = self._root
        if root._active:
            root._active = False
            if root._wm is not None and not bpy.app.background:
                try:
                    root._wm.progress_end()
                except Exception:
                    pass
            if root._ws is not None and not bpy.app.background:
                try:
                    root._ws.status_text_set(None)
                except Exception:
                    pass

# ---------------------------------------------------------------------------
# Spherical Harmonics (Kerbl et al. 2023 / Blender 5.3 native convention)
# ---------------------------------------------------------------------------

C0 = 0.28209479177387814
C1 = 0.4886025119029199
C2 = (
    1.0925484305920792,
    -1.0925484305920792,
    0.31539156525252005,
    -1.0925484305920792,
    0.5462742152960396,
)
C3 = (
    -0.5900435899266435,
    2.890611442640554,
    -0.4570457994644658,
    0.3731763325901154,
    -0.4570457994644658,
    1.445305721320277,
    -0.5900435899266435,
)


def fibonacci_sphere(n: int) -> np.ndarray:
    """Return (n, 3) unit direction vectors distributed on the unit sphere."""
    idx = np.arange(n, dtype=np.float64) + 0.5
    phi = math.pi * (1.0 + math.sqrt(5.0))
    z = 1.0 - 2.0 * idx / float(n)
    r = np.sqrt(np.maximum(0.0, 1.0 - z * z))
    theta = phi * idx
    x = r * np.cos(theta)
    y = r * np.sin(theta)
    dirs = np.stack((x, y, z), axis=-1)
    norms = np.linalg.norm(dirs, axis=-1, keepdims=True)
    return (dirs / np.maximum(norms, 1e-12)).astype(np.float32)


def eval_sh_basis(dirs: np.ndarray, degree: int) -> np.ndarray:
    """Evaluate real SH basis up to `degree` (0..3) at unit directions `dirs` (K, 3).

    Returns array of shape (K, (degree + 1) ** 2).
    """
    k = dirs.shape[0]
    n_basis = (degree + 1) ** 2
    y_mat = np.empty((k, n_basis), dtype=np.float64)
    d = dirs.astype(np.float64)
    x, y, z = d[:, 0], d[:, 1], d[:, 2]

    y_mat[:, 0] = C0
    if degree >= 1:
        y_mat[:, 1] = -C1 * y
        y_mat[:, 2] = C1 * z
        y_mat[:, 3] = -C1 * x
    if degree >= 2:
        xx, yy, zz = x * x, y * y, z * z
        xy, yz, xz = x * y, y * z, x * z
        y_mat[:, 4] = C2[0] * xy
        y_mat[:, 5] = C2[1] * yz
        y_mat[:, 6] = C2[2] * (2.0 * zz - xx - yy)
        y_mat[:, 7] = C2[3] * xz
        y_mat[:, 8] = C2[4] * (xx - yy)
    if degree >= 3:
        xx, yy, zz = x * x, y * y, z * z
        y_mat[:, 9] = C3[0] * y * (3.0 * xx - yy)
        y_mat[:, 10] = C3[1] * x * y * z
        y_mat[:, 11] = C3[2] * y * (4.0 * zz - xx - yy)
        y_mat[:, 12] = C3[3] * z * (2.0 * zz - 3.0 * xx - 3.0 * yy)
        y_mat[:, 13] = C3[4] * x * (4.0 * zz - xx - yy)
        y_mat[:, 14] = C3[5] * z * (xx - yy)
        y_mat[:, 15] = C3[6] * x * (xx - 3.0 * yy)
    return y_mat


def sh_projection_matrix(dirs: np.ndarray, degree: int) -> np.ndarray:
    """Compute regularized least-squares projection matrix P of shape (B, K)."""
    y_mat = eval_sh_basis(dirs, degree)
    b = y_mat.shape[1]
    reg = 1e-6 * np.eye(b, dtype=np.float64)
    p_mat = np.linalg.solve(y_mat.T @ y_mat + reg, y_mat.T)
    return p_mat.astype(np.float32)


# ---------------------------------------------------------------------------
# Color & Tonemapping
# ---------------------------------------------------------------------------

def srgb_to_linear(x: np.ndarray) -> np.ndarray:
    """IEC 61966-2-1 sRGB -> linear conversion."""
    x = np.maximum(x, 0.0)
    return np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4))


def linear_to_srgb(x: np.ndarray) -> np.ndarray:
    """IEC 61966-2-1 linear -> sRGB conversion."""
    x = np.maximum(x, 0.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1.0 / 2.4) - 0.055)


def tonemap_linear(x: np.ndarray, mode: str) -> np.ndarray:
    """Tonemap linear HDR radiance into [0, 1]."""
    x = np.maximum(x, 0.0)
    if mode == 'ACES':
        num = x * (2.51 * x + 0.03)
        den = x * (2.43 * x + 0.59) + 0.14
        return np.clip(num / np.maximum(den, 1e-6), 0.0, 1.0)
    if mode == 'REINHARD':
        return np.clip(x / (1.0 + x), 0.0, 1.0)
    return np.clip(x, 0.0, 1.0)


# ---------------------------------------------------------------------------
# Rotation / Tangent Frame Math
# ---------------------------------------------------------------------------

def duff_tangent_frames(normals: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Build orthonormal (T, B) tangent frames from unit normals (N, 3) via Duff et al."""
    nx, ny, nz = normals[:, 0], normals[:, 1], normals[:, 2]
    sign = np.where(nz >= 0.0, 1.0, -1.0)
    a = -1.0 / (sign + nz)
    b = nx * ny * a
    tangent = np.stack((1.0 + sign * nx * nx * a, sign * b, -sign * nx), axis=-1)
    bitangent = np.stack((b, sign + ny * ny * a, -ny), axis=-1)
    tangent /= np.maximum(np.linalg.norm(tangent, axis=-1, keepdims=True), 1e-8)
    bitangent /= np.maximum(np.linalg.norm(bitangent, axis=-1, keepdims=True), 1e-8)
    return tangent.astype(np.float32), bitangent.astype(np.float32)


def mat3_to_quat_wxyz(t: np.ndarray, b: np.ndarray, n: np.ndarray) -> np.ndarray:
    """Convert orthonormal basis columns [T, B, N] (M, 3) to unit quaternions (M, 4) in (W, X, Y, Z)."""
    m00, m10, m20 = t[:, 0], t[:, 1], t[:, 2]
    m01, m11, m21 = b[:, 0], b[:, 1], b[:, 2]
    m02, m12, m22 = n[:, 0], n[:, 1], n[:, 2]

    trace = m00 + m11 + m22
    m_count = t.shape[0]
    quat = np.empty((m_count, 4), dtype=np.float32)

    c0 = trace > 0.0
    c1 = (~c0) & (m00 > m11) & (m00 > m22)
    c2 = (~c0) & (~c1) & (m11 > m22)
    c3 = (~c0) & (~c1) & (~c2)

    if np.any(c0):
        s = np.sqrt(np.maximum(1.0 + trace[c0], 1e-12)) * 2.0
        quat[c0, 0] = 0.25 * s
        quat[c0, 1] = (m21[c0] - m12[c0]) / s
        quat[c0, 2] = (m02[c0] - m20[c0]) / s
        quat[c0, 3] = (m10[c0] - m01[c0]) / s

    if np.any(c1):
        s = np.sqrt(np.maximum(1.0 + m00[c1] - m11[c1] - m22[c1], 1e-12)) * 2.0
        quat[c1, 0] = (m21[c1] - m12[c1]) / s
        quat[c1, 1] = 0.25 * s
        quat[c1, 2] = (m01[c1] + m10[c1]) / s
        quat[c1, 3] = (m02[c1] + m20[c1]) / s

    if np.any(c2):
        s = np.sqrt(np.maximum(1.0 + m11[c2] - m00[c2] - m22[c2], 1e-12)) * 2.0
        quat[c2, 0] = (m02[c2] - m20[c2]) / s
        quat[c2, 1] = (m01[c2] + m10[c2]) / s
        quat[c2, 2] = 0.25 * s
        quat[c2, 3] = (m12[c2] + m21[c2]) / s

    if np.any(c3):
        s = np.sqrt(np.maximum(1.0 + m22[c3] - m00[c3] - m11[c3], 1e-12)) * 2.0
        quat[c3, 0] = (m10[c3] - m01[c3]) / s
        quat[c3, 1] = (m02[c3] + m20[c3]) / s
        quat[c3, 2] = (m12[c3] + m21[c3]) / s
        quat[c3, 3] = 0.25 * s

    norms = np.linalg.norm(quat, axis=-1, keepdims=True)
    return (quat / np.maximum(norms, 1e-8)).astype(np.float32)


# ---------------------------------------------------------------------------
# Mesh Geometry & Surface Sampling
# ---------------------------------------------------------------------------

def _extract_mesh_samples(
    obj: bpy.types.Object,
    depsgraph: bpy.types.Depsgraph,
    sampling_mode: str,
    splat_count: int,
    splat_scale: float,
    flatness: float,
    seed: int = 42,
    uv_layer_name: str | None = None,
) -> dict:
    """Evaluate mesh and sample world-space positions, normals, scales, rotations, UVs, vcols, and mat_idx."""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    try:
        mesh.calc_loop_triangles()
        n_verts = len(mesh.vertices)
        n_tris = len(mesh.loop_triangles)
        if n_verts == 0 or n_tris == 0:
            raise ValueError(f"Mesh '{obj.name}' has no triangles.")

        verts = np.empty(n_verts * 3, dtype=np.float32)
        mesh.vertices.foreach_get('co', verts)
        verts = verts.reshape(n_verts, 3)

        tri_verts = np.empty(n_tris * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get('vertices', tri_verts)
        tri_verts = tri_verts.reshape(n_tris, 3)

        tri_loops = np.empty(n_tris * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get('loops', tri_loops)
        tri_loops = tri_loops.reshape(n_tris, 3)

        tri_mat_idx = np.empty(n_tris, dtype=np.int32)
        mesh.loop_triangles.foreach_get('material_index', tri_mat_idx)

        # Transform vertices to world space
        mat_world = np.array(obj.matrix_world, dtype=np.float32)
        verts_w = verts @ mat_world[:3, :3].T + mat_world[:3, 3]

        # Corner normals (smooth / sharp split normals) with face normal fallback
        n_loops = len(mesh.loops)
        loop_normals = None
        if hasattr(mesh, 'corner_normals') and len(mesh.corner_normals) == n_loops:
            cn = np.empty(n_loops * 3, dtype=np.float32)
            mesh.corner_normals.foreach_get('vector', cn)
            loop_normals = cn.reshape(n_loops, 3)

        norm_mat = np.array(obj.matrix_world.to_3x3().inverted_safe().transposed(), dtype=np.float32)

        # Active (or named) UV layer
        uv_layer = mesh.uv_layers.get(uv_layer_name) if uv_layer_name else mesh.uv_layers.active
        loop_uvs = None
        if uv_layer is not None and len(uv_layer.data) == n_loops:
            uvs = np.empty(n_loops * 2, dtype=np.float32)
            uv_layer.data.foreach_get('uv', uvs)
            loop_uvs = uvs.reshape(n_loops, 2)

        # Active color attribute (CORNER or POINT)
        color_attr = mesh.color_attributes.active_color
        color_data = None
        color_domain = None
        if color_attr is not None:
            if color_attr.domain == 'CORNER' and len(color_attr.data) == n_loops:
                cd = np.empty(n_loops * 4, dtype=np.float32)
                color_attr.data.foreach_get('color', cd)
                color_data = cd.reshape(n_loops, 4)
                color_domain = 'CORNER'
            elif color_attr.domain == 'POINT' and len(color_attr.data) == n_verts:
                cd = np.empty(n_verts * 4, dtype=np.float32)
                color_attr.data.foreach_get('color', cd)
                color_data = cd.reshape(n_verts, 4)
                color_domain = 'POINT'

        # Triangle corners in world space
        v0 = verts_w[tri_verts[:, 0]]
        v1 = verts_w[tri_verts[:, 1]]
        v2 = verts_w[tri_verts[:, 2]]
        e1 = v1 - v0
        e2 = v2 - v0
        cross = np.cross(e1, e2)
        twice_area = np.linalg.norm(cross, axis=-1)
        valid_mask = twice_area > 1e-12
        if not np.any(valid_mask):
            raise ValueError(f"Mesh '{obj.name}' has only degenerate triangles.")

        areas = 0.5 * twice_area
        face_normals = cross / np.maximum(twice_area[:, None], 1e-12)

        if sampling_mode == 'TRIANGLES':
            idx = np.nonzero(valid_mask)[0]
            m = idx.shape[0]
            v0_v, v1_v, v2_v = v0[idx], v1[idx], v2[idx]
            pos_w = (v0_v + v1_v + v2_v) / 3.0

            if loop_normals is not None:
                l_idx = tri_loops[idx]
                n_local = loop_normals[l_idx[:, 0]] + loop_normals[l_idx[:, 1]] + loop_normals[l_idx[:, 2]]
                n_w = n_local @ norm_mat.T
                n_len = np.linalg.norm(n_w, axis=-1, keepdims=True)
                n_w = np.where(n_len > 1e-8, n_w / np.maximum(n_len, 1e-8), face_normals[idx])
            else:
                n_w = face_normals[idx]

            # Longest edge as tangent T
            ed0 = v1_v - v0_v
            ed1 = v2_v - v1_v
            ed2 = v0_v - v2_v
            l0 = np.sum(ed0 * ed0, axis=-1)
            l1 = np.sum(ed1 * ed1, axis=-1)
            l2 = np.sum(ed2 * ed2, axis=-1)
            longest = np.where(
                (l0 >= l1)[:, None] & (l0 >= l2)[:, None],
                ed0,
                np.where((l1 >= l2)[:, None], ed1, ed2),
            )
            # Project longest edge onto plane orthogonal to n_w
            longest = longest - np.sum(longest * n_w, axis=-1, keepdims=True) * n_w
            t_len = np.linalg.norm(longest, axis=-1, keepdims=True)
            t_fallback, _ = duff_tangent_frames(n_w)
            t_w = np.where(t_len > 1e-8, longest / np.maximum(t_len, 1e-8), t_fallback)
            b_w = np.cross(n_w, t_w)
            b_w /= np.maximum(np.linalg.norm(b_w, axis=-1, keepdims=True), 1e-8)

            # Projected half-extents along T and B
            dv0 = v0_v - pos_w
            dv1 = v1_v - pos_w
            dv2 = v2_v - pos_w
            pt = np.stack((np.sum(dv0 * t_w, -1), np.sum(dv1 * t_w, -1), np.sum(dv2 * t_w, -1)), axis=-1)
            pb = np.stack((np.sum(dv0 * b_w, -1), np.sum(dv1 * b_w, -1), np.sum(dv2 * b_w, -1)), axis=-1)
            sx = np.maximum(0.5 * (pt.max(axis=-1) - pt.min(axis=-1)) * splat_scale, 1e-5)
            sy = np.maximum(0.5 * (pb.max(axis=-1) - pb.min(axis=-1)) * splat_scale, 1e-5)
            sz = np.maximum(0.5 * (sx + sy) * flatness, 1e-6)
            scales = np.stack((sx, sy, sz), axis=-1).astype(np.float32)
            rots = mat3_to_quat_wxyz(t_w, b_w, n_w)

            mat_idx = tri_mat_idx[idx]
            sampled_uvs = None
            if loop_uvs is not None:
                l_idx = tri_loops[idx]
                sampled_uvs = (loop_uvs[l_idx[:, 0]] + loop_uvs[l_idx[:, 1]] + loop_uvs[l_idx[:, 2]]) / 3.0

            sampled_vcol = None
            if color_data is not None:
                if color_domain == 'CORNER':
                    l_idx = tri_loops[idx]
                    sampled_vcol = (color_data[l_idx[:, 0]] + color_data[l_idx[:, 1]] + color_data[l_idx[:, 2]]) / 3.0
                else:
                    v_idx = tri_verts[idx]
                    sampled_vcol = (color_data[v_idx[:, 0]] + color_data[v_idx[:, 1]] + color_data[v_idx[:, 2]]) / 3.0

        else:  # 'SURFACE'
            rng = np.random.default_rng(seed)
            valid_areas = np.where(valid_mask, areas, 0.0)
            total_area = float(np.sum(valid_areas))
            probs = valid_areas / total_area
            cdf = np.cumsum(probs)
            cdf[-1] = 1.0

            m = max(1, int(splat_count))
            u_tri = rng.random(m)
            idx = np.searchsorted(cdf, u_tri, side='right')
            idx = np.minimum(idx, n_tris - 1)

            r1 = np.sqrt(rng.random(m)).astype(np.float32)
            r2 = rng.random(m).astype(np.float32)
            w0 = 1.0 - r1
            w1 = r1 * (1.0 - r2)
            w2 = r1 * r2

            pos_w = w0[:, None] * v0[idx] + w1[:, None] * v1[idx] + w2[:, None] * v2[idx]

            if loop_normals is not None:
                l_idx = tri_loops[idx]
                n_local = (
                    w0[:, None] * loop_normals[l_idx[:, 0]]
                    + w1[:, None] * loop_normals[l_idx[:, 1]]
                    + w2[:, None] * loop_normals[l_idx[:, 2]]
                )
                n_w = n_local @ norm_mat.T
                n_len = np.linalg.norm(n_w, axis=-1, keepdims=True)
                n_w = np.where(n_len > 1e-8, n_w / np.maximum(n_len, 1e-8), face_normals[idx])
            else:
                n_w = face_normals[idx]

            t_w, b_w = duff_tangent_frames(n_w)
            rots = mat3_to_quat_wxyz(t_w, b_w, n_w)

            radius = splat_scale * math.sqrt(total_area / (math.pi * float(m)))
            sx = max(radius, 1e-5)
            sz = max(radius * flatness, 1e-6)
            scales = np.empty((m, 3), dtype=np.float32)
            scales[:, 0] = sx
            scales[:, 1] = sx
            scales[:, 2] = sz

            mat_idx = tri_mat_idx[idx]
            sampled_uvs = None
            if loop_uvs is not None:
                l_idx = tri_loops[idx]
                sampled_uvs = (
                    w0[:, None] * loop_uvs[l_idx[:, 0]]
                    + w1[:, None] * loop_uvs[l_idx[:, 1]]
                    + w2[:, None] * loop_uvs[l_idx[:, 2]]
                )

            sampled_vcol = None
            if color_data is not None:
                if color_domain == 'CORNER':
                    l_idx = tri_loops[idx]
                    sampled_vcol = (
                        w0[:, None] * color_data[l_idx[:, 0]]
                        + w1[:, None] * color_data[l_idx[:, 1]]
                        + w2[:, None] * color_data[l_idx[:, 2]]
                    )
                else:
                    v_idx = tri_verts[idx]
                    sampled_vcol = (
                        w0[:, None] * color_data[v_idx[:, 0]]
                        + w1[:, None] * color_data[v_idx[:, 1]]
                        + w2[:, None] * color_data[v_idx[:, 2]]
                    )

        return {
            'pos_w': pos_w.astype(np.float32),
            'normals_w': n_w.astype(np.float32),
            'tangents_w': t_w.astype(np.float32) if sampling_mode == 'TRIANGLES' else None,
            'scales': scales.astype(np.float32),
            'rots': rots.astype(np.float32),
            'uvs': None if sampled_uvs is None else sampled_uvs.astype(np.float32),
            'vcol': None if sampled_vcol is None else sampled_vcol.astype(np.float32),
            'mat_idx': mat_idx.astype(np.int32),
        }
    finally:
        eval_obj.to_mesh_clear()


# ---------------------------------------------------------------------------
# Material & Texture Sampling
# ---------------------------------------------------------------------------

def _extract_curves_samples(
    obj: bpy.types.Object,
    depsgraph: bpy.types.Depsgraph,
    splat_scale: float,
    curve_radius_scale: float = 1.0,
    default_curve_radius: float = 0.005,
) -> dict:
    """Evaluate a Blender CURVES object (hair) into anisotropic segment splats."""
    eval_obj = obj.evaluated_get(depsgraph)
    cd = eval_obj.data
    n_pts = len(cd.position_data)
    n_curves = len(cd.curve_offset_data) - 1
    if n_pts < 2 or n_curves < 1:
        raise ValueError(f"Curves object '{obj.name}' has no segments.")

    pos = np.empty(n_pts * 3, dtype=np.float32)
    cd.position_data.foreach_get('vector', pos)
    pos = pos.reshape(n_pts, 3)

    mat_world = np.array(obj.matrix_world, dtype=np.float32)
    pos_w_pts = pos @ mat_world[:3, :3].T + mat_world[:3, 3]
    avg_ws = float(np.cbrt(max(abs(np.linalg.det(mat_world[:3, :3])), 1e-12)))

    offsets = np.empty(n_curves + 1, dtype=np.int32)
    cd.curve_offset_data.foreach_get('value', offsets)

    # Point -> curve index lookup
    curve_pts = np.empty(n_pts, dtype=np.int32)
    for c_i in range(n_curves):
        curve_pts[offsets[c_i]:offsets[c_i + 1]] = c_i

    # Vectorized segment indices (i0, i1) excluding curve end points
    is_end = np.zeros(n_pts, dtype=bool)
    is_end[offsets[1:] - 1] = True
    seg_i0 = np.nonzero(~is_end)[0]
    seg_i1 = seg_i0 + 1

    p0 = pos_w_pts[seg_i0]
    p1 = pos_w_pts[seg_i1]
    delta = p1 - p0
    seg_len = np.linalg.norm(delta, axis=-1)
    valid = seg_len > 1e-7
    if not np.any(valid):
        raise ValueError(f"Curves object '{obj.name}' has only zero-length segments.")

    seg_i0 = seg_i0[valid]
    seg_i1 = seg_i1[valid]
    p0 = p0[valid]
    p1 = p1[valid]
    delta = delta[valid]
    seg_len = seg_len[valid]

    pos_w = 0.5 * (p0 + p1)
    t_w = (delta / seg_len[:, None]).astype(np.float32)
    seg_curve = curve_pts[seg_i0]

    # Point radii
    rad_attr = cd.attributes.get('radius')
    if rad_attr is not None and rad_attr.domain == 'POINT' and len(rad_attr.data) == n_pts:
        radii_pts = np.empty(n_pts, dtype=np.float32)
        rad_attr.data.foreach_get('value', radii_pts)
        r_seg = 0.5 * (radii_pts[seg_i0] + radii_pts[seg_i1]) * avg_ws * curve_radius_scale
    else:
        r_seg = np.full(pos_w.shape[0], default_curve_radius * avg_ws * curve_radius_scale, dtype=np.float32)
    r_seg = np.maximum(r_seg, 1e-5).astype(np.float32)

    sx = np.maximum(0.5 * seg_len * splat_scale, 1e-5).astype(np.float32)
    scales = np.stack((sx, r_seg, r_seg), axis=-1).astype(np.float32)

    # Orient local X axis along strand tangent T
    n_frame, b_frame = duff_tangent_frames(t_w)
    rots = mat3_to_quat_wxyz(t_w, n_frame, b_frame)

    # Smooth outward radial normal orthogonalized against T (for PBR relighting)
    center = 0.5 * (pos_w.min(axis=0) + pos_w.max(axis=0))
    radial = pos_w - center[None, :]
    radial -= np.sum(radial * t_w, axis=-1, keepdims=True) * t_w
    rad_len = np.linalg.norm(radial, axis=-1, keepdims=True)
    normals_w = np.where(rad_len > 1e-6, radial / np.maximum(rad_len, 1e-8), n_frame).astype(np.float32)

    # Optional surface_uv_coordinate (CURVE domain)
    sampled_uvs = None
    uv_attr = cd.attributes.get('surface_uv_coordinate')
    if uv_attr is not None and uv_attr.domain == 'CURVE' and len(uv_attr.data) == n_curves:
        if uv_attr.data_type == 'FLOAT2':
            uv_c = np.empty(n_curves * 2, dtype=np.float32)
            uv_attr.data.foreach_get('vector', uv_c)
            sampled_uvs = uv_c.reshape(n_curves, 2)[seg_curve]
        elif uv_attr.data_type == 'FLOAT_VECTOR':
            uv_c = np.empty(n_curves * 3, dtype=np.float32)
            uv_attr.data.foreach_get('vector', uv_c)
            sampled_uvs = uv_c.reshape(n_curves, 3)[seg_curve, :2]

    # Optional color attribute (POINT or CURVE)
    sampled_vcol = None
    col_attr = getattr(cd.color_attributes, 'active_color', None) if hasattr(cd, 'color_attributes') else None
    if col_attr is None and hasattr(cd, 'color_attributes') and len(cd.color_attributes) > 0:
        col_attr = cd.color_attributes[0]
    if col_attr is not None:
        if col_attr.domain == 'POINT' and len(col_attr.data) == n_pts:
            vc = np.empty(n_pts * 4, dtype=np.float32)
            col_attr.data.foreach_get('color', vc)
            vc = vc.reshape(n_pts, 4)
            sampled_vcol = 0.5 * (vc[seg_i0] + vc[seg_i1])
        elif col_attr.domain == 'CURVE' and len(col_attr.data) == n_curves:
            vc = np.empty(n_curves * 4, dtype=np.float32)
            col_attr.data.foreach_get('color', vc)
            sampled_vcol = vc.reshape(n_curves, 4)[seg_curve]

    return {
        'pos_w': pos_w.astype(np.float32),
        'normals_w': normals_w,
        'tangents_w': t_w,
        'scales': scales,
        'rots': rots,
        'uvs': None if sampled_uvs is None else sampled_uvs.astype(np.float32),
        'vcol': None if sampled_vcol is None else sampled_vcol.astype(np.float32),
        'mat_idx': np.zeros(pos_w.shape[0], dtype=np.int32),
        'is_hair': True,
    }


def _extract_curves_materials(obj: bpy.types.Object, samples: dict) -> dict:
    """Extract PBR/Hair material channels for a CURVES object (Principled Hair BSDF or fallback)."""
    m = samples['pos_w'].shape[0]
    slots = obj.material_slots
    mat = slots[0].material if (len(slots) > 0 and slots[0].material is not None) else None
    hair_node = None
    if mat is not None and mat.node_tree is not None:
        for n in mat.node_tree.nodes:
            if n.type == 'OUTPUT_MATERIAL' and n.is_active_output:
                surf = n.inputs.get('Surface')
                if surf and surf.is_linked and surf.links[0].from_node.type == 'BSDF_HAIR_PRINCIPLED':
                    hair_node = surf.links[0].from_node
                    break
        if hair_node is None:
            for n in mat.node_tree.nodes:
                if n.type == 'BSDF_HAIR_PRINCIPLED':
                    hair_node = n
                    break

    if hair_node is None:
        return _extract_materials(obj, samples)

    img_cache = {}
    uvs = samples['uvs']
    vcol = samples['vcol']
    param = getattr(hair_node, 'parametrization', 'COLOR')

    if param == 'MELANIN':
        mel = _eval_socket(hair_node.inputs.get('Melanin'), uvs, vcol, m, img_cache, False, 0.8)
        red = _eval_socket(hair_node.inputs.get('Melanin Redness'), uvs, vcol, m, img_cache, False, 1.0)
        tint = _eval_socket(hair_node.inputs.get('Tint'), uvs, vcol, m, img_cache, True)[:, :3]
        mel_eff = -np.log(np.maximum(1.0 - np.clip(mel, 0.0, 0.9999), 1e-4))
        eu = mel_eff * (1.0 - np.clip(red, 0.0, 1.0))
        ph = mel_eff * np.clip(red, 0.0, 1.0)
        sigma = (
            eu[:, None] * np.array([0.506, 0.841, 1.653], dtype=np.float32)
            + ph[:, None] * np.array([0.343, 0.733, 1.924], dtype=np.float32)
        )
        base_color = np.clip(np.exp(-sigma * 2.0) * np.maximum(tint, 0.0), 0.0, 1.0).astype(np.float32)
    elif param == 'ABSORPTION':
        abs_c = _eval_socket(hair_node.inputs.get('Absorption Coefficient'), uvs, vcol, m, img_cache, True)[:, :3]
        base_color = np.clip(np.exp(-np.maximum(abs_c, 0.0) * 2.0), 0.0, 1.0).astype(np.float32)
    else:
        base_color = np.clip(
            _eval_socket(hair_node.inputs.get('Color'), uvs, vcol, m, img_cache, True)[:, :3], 0.0, 1.0
        ).astype(np.float32)

    rough = np.clip(_eval_socket(hair_node.inputs.get('Roughness'), uvs, vcol, m, img_cache, False, 0.3), 0.04, 1.0)
    coat = np.clip(_eval_socket(hair_node.inputs.get('Coat'), uvs, vcol, m, img_cache, False, 0.0), 0.0, 1.0)
    ior = _eval_socket(hair_node.inputs.get('IOR'), uvs, vcol, m, img_cache, False, 1.55)
    f0_scalar = np.clip(((ior - 1.0) / np.maximum(ior + 1.0, 1e-4)) ** 2, 0.0, 0.25)

    return {
        'base_color': base_color,
        'metallic': np.zeros(m, dtype=np.float32),
        'roughness': rough.astype(np.float32),
        'f0': np.broadcast_to(f0_scalar[:, None], (m, 3)).copy().astype(np.float32),
        'coat_weight': coat.astype(np.float32),
        'coat_roughness': np.full(m, 0.05, dtype=np.float32),
        'emission': np.zeros((m, 3), dtype=np.float32),
        'alpha': np.ones(m, dtype=np.float32),
    }


def _blackbody_rgb(temp_k: np.ndarray) -> np.ndarray:
    """Convert temperature in Kelvin (1000..12000) to approximate linear RGB."""
    t = np.clip(temp_k, 1000.0, 40000.0) / 100.0
    r = np.where(t <= 66.0, 255.0, 329.698727446 * np.power(np.maximum(t - 60.0, 1e-3), -0.1332047592))
    g = np.where(
        t <= 66.0,
        99.4708025861 * np.log(np.maximum(t, 1e-3)) - 161.1195681661,
        288.1221695283 * np.power(np.maximum(t - 60.0, 1e-3), -0.0755148492),
    )
    b = np.where(
        t >= 66.0,
        255.0,
        np.where(t <= 19.0, 0.0, 138.5177312231 * np.log(np.maximum(t - 10.0, 1e-3)) - 305.0447927307),
    )
    srgb = np.clip(np.stack((r, g, b), axis=-1) / 255.0, 0.0, 1.0)
    return srgb_to_linear(srgb).astype(np.float32)


def _find_volume_shader(mat: bpy.types.Material):
    """Find Principled Volume node connected to Material Output Volume socket."""
    if mat is None or mat.node_tree is None:
        return None
    for n in mat.node_tree.nodes:
        if n.type == 'OUTPUT_MATERIAL' and n.is_active_output:
            vol = n.inputs.get('Volume')
            if vol and vol.is_linked and vol.links[0].from_node.type == 'VOLUME_PRINCIPLED':
                return vol.links[0].from_node
    for n in mat.node_tree.nodes:
        if n.type == 'VOLUME_PRINCIPLED':
            return n
    return None


def _extract_volume_samples(
    obj: bpy.types.Object,
    context: bpy.types.Context,
    splat_count: int,
    splat_scale: float,
    volume_density_threshold: float = 0.01,
) -> dict:
    """Sample a Blender VOLUME object using Geometry Nodes DistributePointsInVolume + SampleGrid."""
    # World-space bounding box volume
    mw = np.array(obj.matrix_world, dtype=np.float32)
    bb_local = np.array([list(c) for c in obj.bound_box], dtype=np.float32)
    bb_world = bb_local @ mw[:3, :3].T + mw[:3, 3]
    extents = np.maximum(bb_world.max(axis=0) - bb_world.min(axis=0), 1e-4)
    bbox_vol = float(extents[0] * extents[1] * extents[2])

    # Read grid names from Principled Volume if present
    dens_grid_name = 'density'
    temp_grid_name = 'temperature'
    if len(obj.material_slots) > 0 and obj.material_slots[0].material is not None:
        pv = _find_volume_shader(obj.material_slots[0].material)
        if pv is not None:
            da = pv.inputs.get('Density Attribute')
            ta = pv.inputs.get('Temperature Attribute')
            if da and getattr(da, 'default_value', ''):
                dens_grid_name = da.default_value
            if ta and getattr(ta, 'default_value', ''):
                temp_grid_name = ta.default_value

    target_n = max(1, int(splat_count))
    # Oversample slightly so sparse volumes still yield enough points, then cap to target_n
    gn_density = min(max((target_n * 2.0) / max(bbox_vol, 1e-4), 1.0), 500000.0)

    pc_data = None
    pc_obj = None
    ng = None
    try:
        pc_data = bpy.data.pointclouds.new("__MGS_VolProbe__")
        pc_obj = bpy.data.objects.new("__MGS_VolProbe__", pc_data)
        context.scene.collection.objects.link(pc_obj)

        mod = pc_obj.modifiers.new("__MGS_VolProbeMod__", 'NODES')
        ng = bpy.data.node_groups.new("__MGS_VolProbeGN__", 'GeometryNodeTree')
        mod.node_group = ng
        ng.interface.new_socket('Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')

        gout = ng.nodes.new('NodeGroupOutput')
        oinfo = ng.nodes.new('GeometryNodeObjectInfo')
        oinfo.inputs['Object'].default_value = obj
        oinfo.transform_space = 'RELATIVE'  # pc_obj is at world origin -> world-space coords

        dpv = ng.nodes.new('GeometryNodeDistributePointsInVolume')
        dpv.inputs['Mode'].default_value = 'Random'
        dpv.inputs['Density'].default_value = gn_density
        dpv.inputs['Threshold'].default_value = float(volume_density_threshold)
        dpv.inputs['Seed'].default_value = 42

        get_d = ng.nodes.new('GeometryNodeGetNamedGrid')
        get_d.inputs['Name'].default_value = dens_grid_name
        samp_d = ng.nodes.new('GeometryNodeSampleGrid')
        store_d = ng.nodes.new('GeometryNodeStoreNamedAttribute')
        store_d.data_type = 'FLOAT'
        store_d.domain = 'POINT'
        store_d.inputs['Name'].default_value = '__mgs_dens'

        get_t = ng.nodes.new('GeometryNodeGetNamedGrid')
        get_t.inputs['Name'].default_value = temp_grid_name
        samp_t = ng.nodes.new('GeometryNodeSampleGrid')
        store_t = ng.nodes.new('GeometryNodeStoreNamedAttribute')
        store_t.data_type = 'FLOAT'
        store_t.domain = 'POINT'
        store_t.inputs['Name'].default_value = '__mgs_temp'

        ng.links.new(oinfo.outputs['Geometry'], dpv.inputs['Volume'])
        ng.links.new(oinfo.outputs['Geometry'], get_d.inputs['Volume'])
        ng.links.new(get_d.outputs['Grid'], samp_d.inputs['Grid'])
        ng.links.new(dpv.outputs['Points'], store_d.inputs['Geometry'])
        ng.links.new(samp_d.outputs['Value'], store_d.inputs['Value'])

        ng.links.new(oinfo.outputs['Geometry'], get_t.inputs['Volume'])
        ng.links.new(get_t.outputs['Grid'], samp_t.inputs['Grid'])
        ng.links.new(store_d.outputs['Geometry'], store_t.inputs['Geometry'])
        ng.links.new(samp_t.outputs['Value'], store_t.inputs['Value'])
        ng.links.new(store_t.outputs['Geometry'], gout.inputs['Geometry'])

        deps = context.evaluated_depsgraph_get()
        ev = pc_obj.evaluated_get(deps)
        if not hasattr(ev.data, 'points') or len(ev.data.points) == 0:
            raise ValueError(f"Volume '{obj.name}' produced 0 sample points (check density threshold or grid).")

        n_raw = len(ev.data.points)
        pos_w = np.empty(n_raw * 3, dtype=np.float32)
        ev.data.points.foreach_get('co', pos_w)
        pos_w = pos_w.reshape(n_raw, 3)

        d_attr = ev.data.attributes.get('__mgs_dens')
        if d_attr is not None and len(d_attr.data) == n_raw:
            dens = np.empty(n_raw, dtype=np.float32)
            d_attr.data.foreach_get('value', dens)
        else:
            dens = np.ones(n_raw, dtype=np.float32)

        t_attr = ev.data.attributes.get('__mgs_temp')
        if t_attr is not None and len(t_attr.data) == n_raw:
            temp = np.empty(n_raw, dtype=np.float32)
            t_attr.data.foreach_get('value', temp)
        else:
            temp = np.zeros(n_raw, dtype=np.float32)

        if n_raw > target_n:
            rng = np.random.default_rng(42)
            sel = rng.choice(n_raw, size=target_n, replace=False)
            pos_w = pos_w[sel]
            dens = dens[sel]
            temp = temp[sel]

        m = pos_w.shape[0]
        r = max(splat_scale * ((bbox_vol / max(float(m), 1.0)) ** (1.0 / 3.0)) * 0.75, 1e-4)
        scales = np.full((m, 3), r, dtype=np.float32)
        rots = np.zeros((m, 4), dtype=np.float32)
        rots[:, 0] = 1.0

        center = 0.5 * (pos_w.min(axis=0) + pos_w.max(axis=0))
        radial = pos_w - center[None, :]
        rlen = np.linalg.norm(radial, axis=-1, keepdims=True)
        normals_w = np.where(rlen > 1e-6, radial / np.maximum(rlen, 1e-8), np.array([0.0, 0.0, 1.0], dtype=np.float32))

        return {
            'pos_w': pos_w.astype(np.float32),
            'normals_w': normals_w.astype(np.float32),
            'scales': scales,
            'rots': rots,
            'uvs': None,
            'vcol': None,
            'mat_idx': np.zeros(m, dtype=np.int32),
            'vol_density': np.maximum(dens, 0.0).astype(np.float32),
            'vol_temp': np.maximum(temp, 0.0).astype(np.float32),
            'is_volume': True,
        }
    finally:
        if pc_obj is not None:
            bpy.data.objects.remove(pc_obj, do_unlink=True)
        if pc_data is not None:
            bpy.data.pointclouds.remove(pc_data)
        if ng is not None:
            bpy.data.node_groups.remove(ng)


def _extract_volume_materials(obj: bpy.types.Object, samples: dict) -> dict:
    """Extract Principled Volume scattering, emission, blackbody, and density-based alpha."""
    m = samples['pos_w'].shape[0]
    dens = samples['vol_density']
    temp = samples['vol_temp']

    base_color = np.full((m, 3), 0.75, dtype=np.float32)
    dens_mult = 1.0
    anisotropy = 0.0
    emission = np.zeros((m, 3), dtype=np.float32)

    mat = obj.material_slots[0].material if (len(obj.material_slots) > 0 and obj.material_slots[0].material is not None) else None
    pv = _find_volume_shader(mat)
    if pv is not None:
        c_in = pv.inputs.get('Color')
        if c_in is not None:
            c = c_in.default_value
            base_color[:] = np.array([c[0], c[1], c[2]], dtype=np.float32)
        d_in = pv.inputs.get('Density')
        if d_in is not None:
            dens_mult = max(float(d_in.default_value), 0.0)
        a_in = pv.inputs.get('Anisotropy')
        if a_in is not None:
            anisotropy = float(np.clip(a_in.default_value, -0.95, 0.95))
        e_str = float(pv.inputs['Emission Strength'].default_value) if 'Emission Strength' in pv.inputs else 0.0
        if e_str > 0.0 and 'Emission Color' in pv.inputs:
            ec = pv.inputs['Emission Color'].default_value
            emission += np.array([ec[0], ec[1], ec[2]], dtype=np.float32)[None, :] * e_str
        bb_int = float(pv.inputs['Blackbody Intensity'].default_value) if 'Blackbody Intensity' in pv.inputs else 0.0
        if bb_int > 0.0:
            base_t = float(pv.inputs['Temperature'].default_value) if 'Temperature' in pv.inputs else 1000.0
            bb_t = pv.inputs['Blackbody Tint'].default_value if 'Blackbody Tint' in pv.inputs else (1.0, 1.0, 1.0, 1.0)
            tint = np.array([bb_t[0], bb_t[1], bb_t[2]], dtype=np.float32)
            t_eff = np.where(temp > 1.0, temp * (base_t / 1000.0), base_t)
            active_bb = (temp > 1.0) if np.any(temp > 1.0) else np.ones(m, dtype=bool)
            bb_rgb = _blackbody_rgb(t_eff) * tint[None, :] * bb_int
            emission += np.where(active_bb[:, None], bb_rgb, 0.0)

    alpha = np.clip(1.0 - np.exp(-dens * dens_mult * 0.35), 0.02, 1.0).astype(np.float32)
    return {
        'base_color': np.maximum(base_color, 0.0).astype(np.float32),
        'metallic': np.zeros(m, dtype=np.float32),
        'roughness': np.full(m, 0.85, dtype=np.float32),
        'f0': np.zeros((m, 3), dtype=np.float32),
        'coat_weight': np.zeros(m, dtype=np.float32),
        'coat_roughness': np.full(m, 0.5, dtype=np.float32),
        'emission': np.maximum(emission, 0.0).astype(np.float32),
        'alpha': alpha,
        'anisotropy': anisotropy,
    }


def _get_image_array(img: bpy.types.Image, cache: dict) -> np.ndarray | None:
    """Return cached (H, W, 4) float32 image pixel array."""
    if img is None:
        return None
    key = img.as_pointer()
    if key in cache:
        return cache[key]
    w, h = img.size[0], img.size[1]
    if w <= 0 or h <= 0 or len(img.pixels) == 0:
        cache[key] = None
        return None
    arr = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(arr)
    arr = arr.reshape(h, w, 4)
    cache[key] = arr
    return arr


def _sample_image_uv(arr: np.ndarray, uvs: np.ndarray, extension: str = 'REPEAT') -> np.ndarray:
    """Bilinearly sample (H, W, 4) image at (M, 2) UVs."""
    h, w, _ = arr.shape
    u = uvs[:, 0]
    v = uvs[:, 1]
    if extension == 'REPEAT':
        u = np.mod(u, 1.0)
        v = np.mod(v, 1.0)
    else:
        u = np.clip(u, 0.0, 1.0)
        v = np.clip(v, 0.0, 1.0)

    fx = u * (w - 1) if extension != 'REPEAT' else u * w - 0.5
    fy = v * (h - 1) if extension != 'REPEAT' else v * h - 0.5

    x0 = np.floor(fx).astype(np.int32)
    y0 = np.floor(fy).astype(np.int32)
    wx = (fx - x0)[:, None]
    wy = (fy - y0)[:, None]

    if extension == 'REPEAT':
        x0 = np.mod(x0, w)
        y0 = np.mod(y0, h)
        x1 = np.mod(x0 + 1, w)
        y1 = np.mod(y0 + 1, h)
    else:
        x0 = np.clip(x0, 0, w - 1)
        y0 = np.clip(y0, 0, h - 1)
        x1 = np.clip(x0 + 1, 0, w - 1)
        y1 = np.clip(y0 + 1, 0, h - 1)

    c00 = arr[y0, x0]
    c10 = arr[y0, x1]
    c01 = arr[y1, x0]
    c11 = arr[y1, x1]
    return (
        c00 * (1.0 - wx) * (1.0 - wy)
        + c10 * wx * (1.0 - wy)
        + c01 * (1.0 - wx) * wy
        + c11 * wx * wy
    )


def _trace_uv_mapping(tex_node) -> tuple[np.ndarray, np.ndarray]:
    """Check if a TEX_IMAGE Vector input comes from a MAPPING node; return (scale_xy, loc_xy)."""
    scale = np.array([1.0, 1.0], dtype=np.float32)
    loc = np.array([0.0, 0.0], dtype=np.float32)
    vec_sock = tex_node.inputs.get('Vector')
    if vec_sock and vec_sock.is_linked:
        src = vec_sock.links[0].from_node
        if src.type == 'MAPPING':
            s = src.inputs.get('Scale')
            l = src.inputs.get('Location')
            if s is not None:
                scale = np.array([s.default_value[0], s.default_value[1]], dtype=np.float32)
            if l is not None:
                loc = np.array([l.default_value[0], l.default_value[1]], dtype=np.float32)
    return scale, loc


def _eval_socket(
    socket,
    uvs: np.ndarray | None,
    vcol: np.ndarray | None,
    n_pts: int,
    img_cache: dict,
    is_color: bool,
    default_scalar: float = 0.0,
) -> np.ndarray:
    """Evaluate a Blender shader input socket for `n_pts` samples.

    Returns (n_pts, 4) if `is_color` else (n_pts,) float32.
    """
    if socket is None:
        if is_color:
            out = np.zeros((n_pts, 4), dtype=np.float32)
            out[:, 3] = 1.0
            return out
        return np.full(n_pts, default_scalar, dtype=np.float32)

    if socket.is_linked:
        link = socket.links[0]
        node = link.from_node
        from_sock = link.from_socket

        if node.type == 'TEX_IMAGE' and node.image is not None and uvs is not None:
            arr = _get_image_array(node.image, img_cache)
            if arr is not None:
                sc, lc = _trace_uv_mapping(node)
                mapped_uv = uvs * sc[None, :] + lc[None, :]
                ext = getattr(node, 'extension', 'REPEAT')
                sampled = _sample_image_uv(arr, mapped_uv, ext)
                if is_color:
                    if from_sock.name == 'Alpha':
                        a = sampled[:, 3:4]
                        return np.concatenate((a, a, a, np.ones_like(a)), axis=-1)
                    if node.image.colorspace_settings.name == 'sRGB':
                        sampled[:, :3] = srgb_to_linear(sampled[:, :3])
                    return sampled
                if from_sock.name == 'Alpha':
                    return sampled[:, 3]
                return 0.2126 * sampled[:, 0] + 0.7152 * sampled[:, 1] + 0.0722 * sampled[:, 2]

        if node.type in ('VERTEX_COLOR', 'ATTRIBUTE') and vcol is not None:
            if is_color:
                return vcol.copy()
            return 0.2126 * vcol[:, 0] + 0.7152 * vcol[:, 1] + 0.0722 * vcol[:, 2]

        if node.type == 'RGB':
            c = np.array(node.outputs[0].default_value, dtype=np.float32)
            if is_color:
                return np.broadcast_to(c, (n_pts, 4)).copy()
            return np.full(n_pts, float(0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]), dtype=np.float32)

        if node.type == 'VALUE':
            val = float(node.outputs[0].default_value)
            if is_color:
                return np.full((n_pts, 4), [val, val, val, 1.0], dtype=np.float32)
            return np.full(n_pts, val, dtype=np.float32)

    # Fallback to socket default_value
    dv = socket.default_value
    if is_color:
        if hasattr(dv, '__len__'):
            c = np.array([dv[0], dv[1], dv[2], dv[3] if len(dv) > 3 else 1.0], dtype=np.float32)
        else:
            c = np.array([float(dv), float(dv), float(dv), 1.0], dtype=np.float32)
        return np.broadcast_to(c, (n_pts, 4)).copy()
    if hasattr(dv, '__len__'):
        return np.full(n_pts, float(0.2126 * dv[0] + 0.7152 * dv[1] + 0.0722 * dv[2]), dtype=np.float32)
    return np.full(n_pts, float(dv), dtype=np.float32)


def _find_surface_shader(mat: bpy.types.Material):
    """Find Principled BSDF (or Emission / Diffuse BSDF) connected to Material Output."""
    if mat is None or mat.node_tree is None:
        return None
    nodes = mat.node_tree.nodes
    for n in nodes:
        if n.type == 'OUTPUT_MATERIAL' and n.is_active_output:
            surf = n.inputs.get('Surface')
            if surf and surf.is_linked:
                src = surf.links[0].from_node
                if src.type in ('BSDF_PRINCIPLED', 'EMISSION', 'BSDF_DIFFUSE'):
                    return src
    for n in nodes:
        if n.type == 'BSDF_PRINCIPLED':
            return n
    for n in nodes:
        if n.type in ('EMISSION', 'BSDF_DIFFUSE'):
            return n
    return None


def _extract_materials(obj: bpy.types.Object, samples: dict) -> dict:
    """Extract per-splat PBR material channels."""
    m = samples['pos_w'].shape[0]
    base_color = np.full((m, 3), 0.8, dtype=np.float32)
    metallic = np.zeros(m, dtype=np.float32)
    roughness = np.full(m, 0.5, dtype=np.float32)
    f0 = np.full((m, 3), 0.04, dtype=np.float32)
    coat_weight = np.zeros(m, dtype=np.float32)
    coat_roughness = np.full(m, 0.03, dtype=np.float32)
    emission = np.zeros((m, 3), dtype=np.float32)
    alpha = np.ones(m, dtype=np.float32)

    slots = obj.material_slots
    if len(slots) == 0:
        if samples['vcol'] is not None:
            base_color = samples['vcol'][:, :3].copy()
        return {
            'base_color': base_color,
            'metallic': metallic,
            'roughness': roughness,
            'f0': f0,
            'coat_weight': coat_weight,
            'coat_roughness': coat_roughness,
            'emission': emission,
            'alpha': alpha,
        }

    img_cache = {}
    mat_idx = samples['mat_idx']
    uvs = samples['uvs']
    vcol = samples['vcol']

    for slot_i in np.unique(mat_idx):
        mask = mat_idx == slot_i
        cnt = int(np.sum(mask))
        if cnt == 0:
            continue
        mat = slots[slot_i].material if 0 <= slot_i < len(slots) else None
        if mat is None:
            continue

        m_uvs = None if uvs is None else uvs[mask]
        m_vcol = None if vcol is None else vcol[mask]
        shader = _find_surface_shader(mat)

        if shader is None:
            dc = mat.diffuse_color
            base_color[mask] = np.array([dc[0], dc[1], dc[2]], dtype=np.float32)
            metallic[mask] = float(getattr(mat, 'metallic', 0.0))
            roughness[mask] = float(getattr(mat, 'roughness', 0.5))
            continue

        if shader.type == 'EMISSION':
            col = _eval_socket(shader.inputs.get('Color'), m_uvs, m_vcol, cnt, img_cache, True)[:, :3]
            strength = _eval_socket(shader.inputs.get('Strength'), m_uvs, m_vcol, cnt, img_cache, False, 1.0)
            base_color[mask] = 0.0
            emission[mask] = col * strength[:, None]
            continue

        if shader.type == 'BSDF_DIFFUSE':
            col = _eval_socket(shader.inputs.get('Color'), m_uvs, m_vcol, cnt, img_cache, True)[:, :3]
            rough = _eval_socket(shader.inputs.get('Roughness'), m_uvs, m_vcol, cnt, img_cache, False, 0.5)
            base_color[mask] = col
            roughness[mask] = np.clip(rough, 0.0, 1.0)
            f0[mask] = 0.0
            continue

        # Principled BSDF
        bc = _eval_socket(shader.inputs.get('Base Color'), m_uvs, m_vcol, cnt, img_cache, True)[:, :3]
        met = _eval_socket(shader.inputs.get('Metallic'), m_uvs, m_vcol, cnt, img_cache, False, 0.0)
        rough = _eval_socket(shader.inputs.get('Roughness'), m_uvs, m_vcol, cnt, img_cache, False, 0.5)
        ior = _eval_socket(shader.inputs.get('IOR'), m_uvs, m_vcol, cnt, img_cache, False, 1.5)
        spec_lvl = _eval_socket(shader.inputs.get('Specular IOR Level'), m_uvs, m_vcol, cnt, img_cache, False, 0.5)
        cw = _eval_socket(shader.inputs.get('Coat Weight'), m_uvs, m_vcol, cnt, img_cache, False, 0.0)
        cr = _eval_socket(shader.inputs.get('Coat Roughness'), m_uvs, m_vcol, cnt, img_cache, False, 0.03)
        em_col = _eval_socket(shader.inputs.get('Emission Color'), m_uvs, m_vcol, cnt, img_cache, True)[:, :3]
        em_str = _eval_socket(shader.inputs.get('Emission Strength'), m_uvs, m_vcol, cnt, img_cache, False, 0.0)
        alp = _eval_socket(shader.inputs.get('Alpha'), m_uvs, m_vcol, cnt, img_cache, False, 1.0)

        met = np.clip(met, 0.0, 1.0)
        base_color[mask] = np.maximum(bc, 0.0)
        metallic[mask] = met
        roughness[mask] = np.clip(rough, 0.0, 1.0)

        # Dielectric F0 from IOR and Specular IOR Level
        dielectric_f0 = ((ior - 1.0) / np.maximum(ior + 1.0, 1e-4)) ** 2 * (spec_lvl * 2.0)
        dielectric_f0 = np.clip(dielectric_f0, 0.0, 0.25)[:, None]
        f0[mask] = dielectric_f0 * (1.0 - met[:, None]) + base_color[mask] * met[:, None]

        coat_weight[mask] = np.clip(cw, 0.0, 1.0)
        coat_roughness[mask] = np.clip(cr, 0.0, 1.0)
        emission[mask] = np.maximum(em_col, 0.0) * np.maximum(em_str, 0.0)[:, None]
        alpha[mask] = np.clip(alp, 0.0, 1.0)

    return {
        'base_color': base_color,
        'metallic': metallic,
        'roughness': roughness,
        'f0': f0,
        'coat_weight': coat_weight,
        'coat_roughness': coat_roughness,
        'emission': emission,
        'alpha': alpha,
    }


def _reroute_mac_pass(mat: bpy.types.Material) -> bool:
    """Temporarily wire Metallic (R), Alpha (G), Coat Weight (B) into Emission -> Material Output.

    Returns True if a known shader node was wired, False if a generic Mix/unknown shader was found.
    """
    nt = mat.node_tree
    if nt is None:
        return False
    out_node = None
    for n in nt.nodes:
        if n.type == 'OUTPUT_MATERIAL' and n.is_active_output:
            out_node = n
            break
    if out_node is None:
        for n in nt.nodes:
            if n.type == 'OUTPUT_MATERIAL':
                out_node = n
                break
    if out_node is None:
        return False

    surf_in = out_node.inputs.get('Surface')
    src_node = surf_in.links[0].from_node if (surf_in and surf_in.is_linked) else None

    comb = nt.nodes.new('ShaderNodeCombineColor')
    comb.mode = 'RGB'
    emit = nt.nodes.new('ShaderNodeEmission')
    emit.inputs['Strength'].default_value = 1.0
    nt.links.new(comb.outputs['Color'], emit.inputs['Color'])
    for lk in list(surf_in.links):
        nt.links.remove(lk)
    nt.links.new(emit.outputs['Emission'], surf_in)

    if src_node is not None and src_node.type == 'BSDF_PRINCIPLED':
        pairs = [
            ('Metallic', 'Red', 0.0),
            ('Alpha', 'Green', 1.0),
            ('Coat Weight', 'Blue', 0.0),
        ]
        for bsdf_name, comb_name, fallback in pairs:
            bsdf_sock = src_node.inputs.get(bsdf_name)
            comb_sock = comb.inputs[comb_name]
            if bsdf_sock is not None:
                if bsdf_sock.is_linked:
                    lk = bsdf_sock.links[0]
                    nt.links.new(lk.from_socket, comb_sock)
                else:
                    comb_sock.default_value = float(bsdf_sock.default_value)
            else:
                comb_sock.default_value = fallback
        return True

    if src_node is not None and src_node.type == 'BSDF_GLOSSY':
        comb.inputs['Red'].default_value = 1.0
        comb.inputs['Green'].default_value = 1.0
        comb.inputs['Blue'].default_value = 0.0
        return True

    if src_node is not None and src_node.type in ('BSDF_DIFFUSE', 'EMISSION'):
        comb.inputs['Red'].default_value = 0.0
        comb.inputs['Green'].default_value = 1.0
        comb.inputs['Blue'].default_value = 0.0
        return True

    # Complex / Mix Shader: signal fallback (-1.0) in Red so metallic can be inferred
    comb.inputs['Red'].default_value = -1.0
    comb.inputs['Green'].default_value = 1.0
    comb.inputs['Blue'].default_value = 0.0
    return False


def _bake_full_materials(
    obj: bpy.types.Object,
    context: bpy.types.Context,
    depsgraph: bpy.types.Depsgraph,
    sampling_mode: str,
    splat_count: int,
    splat_scale: float,
    flatness: float,
    bake_resolution: int,
    auto_uv_unwrap: bool,
    use_baked_normals: bool,
    bake_gi: bool,
    bake_gi_samples: int,
    progress: _ProgressReporter | None = None,
) -> tuple[dict, dict]:
    """Non-destructively bake full Blender shader node graphs into an atlas and sample splats."""
    scene = context.scene
    render = scene.render
    bake_settings = render.bake
    cycles_settings = scene.cycles

    orig_hide_render = obj.hide_render
    orig_active = context.view_layer.objects.active
    orig_selected = list(context.selected_objects)
    orig_mode = orig_active.mode if orig_active else 'OBJECT'
    orig_engine = render.engine
    orig_samples = cycles_settings.samples
    orig_denoise = cycles_settings.use_denoising
    orig_bake_target = bake_settings.target
    orig_bake_clear = bake_settings.use_clear
    orig_bake_margin = bake_settings.margin
    orig_bake_margin_type = bake_settings.margin_type
    orig_bake_norm_space = bake_settings.normal_space
    orig_pass_direct = bake_settings.use_pass_direct
    orig_pass_indirect = bake_settings.use_pass_indirect
    orig_pass_color = bake_settings.use_pass_color

    temp_mesh = None
    temp_obj = None
    temp_mats = []
    bake_img = None

    try:
        if progress:
            progress.update(0.02, "Preparing bake mesh & UV atlas...")
        if orig_active and orig_mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        eval_obj = obj.evaluated_get(depsgraph)
        temp_mesh = bpy.data.meshes.new_from_object(
            eval_obj, preserve_all_data_layers=True, depsgraph=depsgraph
        )
        temp_obj = bpy.data.objects.new("__MGS_TempBake__", temp_mesh)
        temp_obj.matrix_world = obj.matrix_world.copy()
        scene.collection.objects.link(temp_obj)

        obj.hide_render = True

        # Build non-overlapping bake UV atlas on temp_obj without touching original UVs
        if auto_uv_unwrap or len(temp_mesh.uv_layers) == 0:
            had_uv = len(temp_mesh.uv_layers) > 0
            bake_uv = temp_mesh.uv_layers.new(name="__MGS_BakeUV__")
            bake_uv_name = bake_uv.name
            temp_mesh.uv_layers.active = bake_uv
            if had_uv:
                bake_uv.active_render = False
            bpy.ops.object.select_all(action='DESELECT')
            temp_obj.select_set(True)
            context.view_layer.objects.active = temp_obj
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.uv.smart_project(angle_limit=math.radians(66.0), island_margin=0.005)
            bpy.ops.object.mode_set(mode='OBJECT')
        else:
            bake_uv = temp_mesh.uv_layers.active
            bake_uv_name = bake_uv.name
            bpy.ops.object.select_all(action='DESELECT')
            temp_obj.select_set(True)
            context.view_layer.objects.active = temp_obj

        bake_img = bpy.data.images.new(
            "__MGS_BakeAtlas__",
            width=bake_resolution,
            height=bake_resolution,
            alpha=True,
            float_buffer=True,
        )
        bake_img.colorspace_settings.name = 'Non-Color'

        # Duplicate material slots so original materials are never modified
        if len(temp_obj.material_slots) == 0:
            dmat = bpy.data.materials.new("__MGS_DefaultMat__")
            if dmat.node_tree is None:
                dmat.use_nodes = True
            temp_obj.data.materials.append(dmat)
            temp_mats.append(dmat)
        else:
            for slot in temp_obj.material_slots:
                if slot.material is not None:
                    m_copy = slot.material.copy()
                else:
                    m_copy = bpy.data.materials.new("__MGS_DefaultMat__")
                if m_copy.node_tree is None:
                    m_copy.use_nodes = True
                slot.material = m_copy
                temp_mats.append(m_copy)

        # Add unlinked active Image Texture target node to every temp material
        for m in temp_mats:
            nt = m.node_tree
            for n in nt.nodes:
                n.select = False
            tex_n = nt.nodes.new('ShaderNodeTexImage')
            tex_n.name = "__MGS_BakeTarget__"
            tex_n.image = bake_img
            tex_n.select = True
            nt.nodes.active = tex_n

        render.engine = 'CYCLES'
        cycles_settings.use_denoising = False
        bake_settings.target = 'IMAGE_TEXTURES'
        bake_settings.use_clear = True
        bake_settings.margin = max(4, bake_resolution // 128)
        bake_settings.margin_type = 'EXTEND'

        def _read_atlas() -> np.ndarray:
            arr = np.empty(bake_resolution * bake_resolution * 4, dtype=np.float32)
            bake_img.pixels.foreach_get(arr)
            return arr.reshape(bake_resolution, bake_resolution, 4)

        # Build list of bake passes for even progress reporting
        n_passes = 5 + (1 if use_baked_normals else 0) + (1 if bake_gi else 0)
        pass_idx = 0

        def _pass_prog(label: str):
            nonlocal pass_idx
            if progress:
                progress.update(0.10 + 0.78 * (pass_idx / float(n_passes)), label)
            pass_idx += 1

        # 1. Diffuse Color (1 sample)
        _pass_prog("Baking Diffuse Color...")
        cycles_settings.samples = 1
        bake_settings.use_pass_color = True
        bake_settings.use_pass_direct = False
        bake_settings.use_pass_indirect = False
        bpy.ops.object.bake(type='DIFFUSE')
        diff_col_atlas = _read_atlas()

        # 2. Glossy Color (1 sample)
        _pass_prog("Baking Glossy Color...")
        bpy.ops.object.bake(type='GLOSSY')
        glossy_col_atlas = _read_atlas()

        # 3. Roughness (1 sample)
        _pass_prog("Baking Roughness...")
        bpy.ops.object.bake(type='ROUGHNESS')
        rough_atlas = _read_atlas()

        # 4. Emission (1 sample)
        _pass_prog("Baking Emission...")
        bpy.ops.object.bake(type='EMIT')
        emit_atlas = _read_atlas()

        # 5. Object-space Normals (1 sample)
        norm_atlas = None
        if use_baked_normals:
            _pass_prog("Baking Normals / Bump...")
            bake_settings.normal_space = 'OBJECT'
            bpy.ops.object.bake(type='NORMAL')
            norm_atlas = _read_atlas()

        # 6. Optional Baked Cycles GI (Direct + Indirect Diffuse)
        diff_lit_atlas = None
        if bake_gi:
            _pass_prog(f"Baking Cycles GI ({bake_gi_samples} samples)...")
            cycles_settings.samples = bake_gi_samples
            cycles_settings.use_denoising = True
            bake_settings.use_pass_color = True
            bake_settings.use_pass_direct = True
            bake_settings.use_pass_indirect = True
            bpy.ops.object.bake(type='DIFFUSE')
            diff_lit_atlas = _read_atlas()
            cycles_settings.use_denoising = False

        # 7. Metallic / Alpha / Coat pass (1-sample EMIT reroute)
        _pass_prog("Baking Metallic / Alpha / Coat...")
        cycles_settings.samples = 1
        for m in temp_mats:
            _reroute_mac_pass(m)
        bpy.ops.object.bake(type='EMIT')
        mac_atlas = _read_atlas()

        if progress:
            progress.update(0.88, "Sampling splats from baked atlas...")

        # Sample splats from temp_obj using bake_uv
        fresh_deps = context.evaluated_depsgraph_get()
        samples = _extract_mesh_samples(
            obj=temp_obj,
            depsgraph=fresh_deps,
            sampling_mode=sampling_mode,
            splat_count=splat_count,
            splat_scale=splat_scale,
            flatness=flatness,
            uv_layer_name=bake_uv_name,
        )

        uvs = samples['uvs']
        m_pts = samples['pos_w'].shape[0]
        diff_col = _sample_image_uv(diff_col_atlas, uvs, 'CLIP')[:, :3]
        glossy_col = _sample_image_uv(glossy_col_atlas, uvs, 'CLIP')[:, :3]
        rough_val = _sample_image_uv(rough_atlas, uvs, 'CLIP')[:, 0]
        emit_col = _sample_image_uv(emit_atlas, uvs, 'CLIP')[:, :3]
        mac_val = _sample_image_uv(mac_atlas, uvs, 'CLIP')[:, :3]

        # Infer metallic for complex Mix/unknown shaders where mac_val[:, 0] < 0
        raw_met = mac_val[:, 0]
        diff_lum = 0.2126 * diff_col[:, 0] + 0.7152 * diff_col[:, 1] + 0.0722 * diff_col[:, 2]
        gloss_lum = 0.2126 * glossy_col[:, 0] + 0.7152 * glossy_col[:, 1] + 0.0722 * glossy_col[:, 2]
        inferred_met = np.clip(gloss_lum / np.maximum(diff_lum + gloss_lum, 1e-4), 0.0, 1.0)
        metallic = np.where(raw_met < -0.5, inferred_met, np.clip(raw_met, 0.0, 1.0)).astype(np.float32)

        roughness = np.clip(rough_val, 0.04, 1.0).astype(np.float32)
        f0 = (0.04 * (1.0 - metallic)[:, None] + np.maximum(glossy_col, 0.0) * metallic[:, None]).astype(np.float32)
        coat_weight = np.clip(mac_val[:, 2], 0.0, 1.0).astype(np.float32)
        coat_roughness = np.full(m_pts, 0.05, dtype=np.float32)
        emission = np.maximum(emit_col, 0.0).astype(np.float32)
        alpha = np.clip(mac_val[:, 1], 0.0, 1.0).astype(np.float32)

        if use_baked_normals and norm_atlas is not None:
            n_enc = _sample_image_uv(norm_atlas, uvs, 'CLIP')[:, :3]
            n_obj = 2.0 * n_enc - 1.0
            n_obj_len = np.linalg.norm(n_obj, axis=-1, keepdims=True)
            norm_mat = np.array(obj.matrix_world.to_3x3().inverted_safe().transposed(), dtype=np.float32)
            n_world = n_obj @ norm_mat.T
            n_w_len = np.linalg.norm(n_world, axis=-1, keepdims=True)
            valid_n = (n_obj_len[:, 0] > 0.1) & (n_w_len[:, 0] > 1e-6)
            n_world = np.where(valid_n[:, None], n_world / np.maximum(n_w_len, 1e-8), samples['normals_w'])
            samples['normals_w'] = n_world.astype(np.float32)
            if sampling_mode == 'TRIANGLES' and samples['tangents_w'] is not None:
                t_w = samples['tangents_w']
                t_w = t_w - np.sum(t_w * n_world, axis=-1, keepdims=True) * n_world
                t_len = np.linalg.norm(t_w, axis=-1, keepdims=True)
                t_fb, _ = duff_tangent_frames(n_world)
                t_w = np.where(t_len > 1e-6, t_w / np.maximum(t_len, 1e-8), t_fb)
                b_w = np.cross(n_world, t_w)
                b_w /= np.maximum(np.linalg.norm(b_w, axis=-1, keepdims=True), 1e-8)
                samples['rots'] = mat3_to_quat_wxyz(t_w, b_w, n_world)
            else:
                t_w, b_w = duff_tangent_frames(n_world)
                samples['rots'] = mat3_to_quat_wxyz(t_w, b_w, n_world)

        pbr_base_color = np.clip(
            diff_col + np.maximum(glossy_col - (1.0 - metallic)[:, None], 0.0),
            0.0,
            1.0,
        ).astype(np.float32)

        mats = {
            'base_color': pbr_base_color,
            'kd_override': np.maximum(diff_col, 0.0).astype(np.float32),
            'metallic': metallic,
            'roughness': roughness,
            'f0': f0,
            'coat_weight': coat_weight,
            'coat_roughness': coat_roughness,
            'emission': emission,
            'alpha': alpha,
        }
        if bake_gi and diff_lit_atlas is not None:
            diff_lit = _sample_image_uv(diff_lit_atlas, uvs, 'CLIP')[:, :3]
            mats['baked_diffuse_lit'] = np.maximum(diff_lit, 0.0).astype(np.float32)

        return samples, mats
    finally:
        obj.hide_render = orig_hide_render
        render.engine = orig_engine
        cycles_settings.samples = orig_samples
        cycles_settings.use_denoising = orig_denoise
        bake_settings.target = orig_bake_target
        bake_settings.use_clear = orig_bake_clear
        bake_settings.margin = orig_bake_margin
        bake_settings.margin_type = orig_bake_margin_type
        bake_settings.normal_space = orig_bake_norm_space
        bake_settings.use_pass_direct = orig_pass_direct
        bake_settings.use_pass_indirect = orig_pass_indirect
        bake_settings.use_pass_color = orig_pass_color

        if temp_obj is not None:
            bpy.data.objects.remove(temp_obj, do_unlink=True)
        if temp_mesh is not None:
            bpy.data.meshes.remove(temp_mesh)
        for m in temp_mats:
            if m is not None and m.users == 0:
                bpy.data.materials.remove(m)
        if bake_img is not None:
            bpy.data.images.remove(bake_img)

        bpy.ops.object.select_all(action='DESELECT')
        for o in orig_selected:
            if o and o.name in bpy.data.objects:
                o.select_set(True)
        if orig_active and orig_active.name in bpy.data.objects:
            context.view_layer.objects.active = orig_active
            if orig_mode != 'OBJECT':
                try:
                    bpy.ops.object.mode_set(mode=orig_mode)
                except RuntimeError:
                    pass


# ---------------------------------------------------------------------------
# Scene Lights & World Environment
# ---------------------------------------------------------------------------

def _collect_scene_lights(scene: bpy.types.Scene) -> list[dict]:
    """Collect visible scene lights in world space."""
    lights = []
    for obj in scene.objects:
        if obj.type != 'LIGHT' or obj.hide_render:
            continue
        ld = obj.data
        if ld.energy <= 0.0:
            continue
        mw = obj.matrix_world
        pos = np.array(mw.translation, dtype=np.float32)
        # Blender lights point along local -Z
        fwd = np.array((mw.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized(), dtype=np.float32)
        col = np.array(ld.color, dtype=np.float32)
        entry = {
            'type': ld.type,
            'pos': pos,
            'dir': fwd,
            'color': col,
            'energy': float(ld.energy),
            'spot_size': float(getattr(ld, 'spot_size', math.pi / 4.0)),
            'spot_blend': float(getattr(ld, 'spot_blend', 0.15)),
        }
        lights.append(entry)
    return lights


def _downsample_equirect(arr: np.ndarray, target_w: int = 128, target_h: int = 64) -> np.ndarray:
    """Downsample (H, W, 4) image to (target_h, target_w, 3) linear RGB."""
    h, w, _ = arr.shape
    ys = np.linspace(0, h - 1, target_h, dtype=np.int32)
    xs = np.linspace(0, w - 1, target_w, dtype=np.int32)
    return arr[ys[:, None], xs[None, :], :3].astype(np.float32)


def _blur_equirect(img: np.ndarray, radius_x: int, radius_y: int) -> np.ndarray:
    """Separable box blur on equirectangular (H, W, 3) wrapping horizontally."""
    out = img.copy()
    if radius_x > 0:
        acc = np.zeros_like(out)
        for dx in range(-radius_x, radius_x + 1):
            acc += np.roll(out, dx, axis=1)
        out = acc / float(2 * radius_x + 1)
    if radius_y > 0:
        h = out.shape[0]
        acc = np.zeros_like(out)
        for dy in range(-radius_y, radius_y + 1):
            yi = np.clip(np.arange(h) + dy, 0, h - 1)
            acc += out[yi]
        out = acc / float(2 * radius_y + 1)
    return out


class WorldEnvironment:
    """Fast analytical/equirectangular environment lookup."""

    def __init__(self, scene: bpy.types.Scene):
        self.solid_color = np.zeros(3, dtype=np.float32)
        self.mip_levels: list[np.ndarray] = []
        self.diffuse_irradiance = np.zeros(3, dtype=np.float32)
        self.is_hdri = False

        world = scene.world
        if world is None:
            return

        if world.node_tree is None:
            self.solid_color = np.array(world.color, dtype=np.float32)
            self.diffuse_irradiance = self.solid_color.copy()
            return

        bg_node = None
        for n in world.node_tree.nodes:
            if n.type == 'OUTPUT_WORLD' and n.is_active_output:
                surf = n.inputs.get('Surface')
                if surf and surf.is_linked and surf.links[0].from_node.type == 'BACKGROUND':
                    bg_node = surf.links[0].from_node
                    break
        if bg_node is None:
            for n in world.node_tree.nodes:
                if n.type == 'BACKGROUND':
                    bg_node = n
                    break

        if bg_node is None:
            self.solid_color = np.array(world.color, dtype=np.float32)
            self.diffuse_irradiance = self.solid_color.copy()
            return

        strength = float(bg_node.inputs['Strength'].default_value) if 'Strength' in bg_node.inputs else 1.0
        col_sock = bg_node.inputs.get('Color')
        if col_sock and col_sock.is_linked and col_sock.links[0].from_node.type == 'TEX_ENVIRONMENT':
            tex = col_sock.links[0].from_node
            if tex.image is not None and len(tex.image.pixels) > 0:
                w, h = tex.image.size[0], tex.image.size[1]
                raw = np.empty(w * h * 4, dtype=np.float32)
                tex.image.pixels.foreach_get(raw)
                raw = raw.reshape(h, w, 4)
                base = _downsample_equirect(raw, 128, 64)
                if tex.image.colorspace_settings.name == 'sRGB':
                    base = srgb_to_linear(base)
                base = np.maximum(base, 0.0) * strength

                self.is_hdri = True
                # Build 4 roughness mip levels: sharp, medium, soft, diffuse-like
                self.mip_levels = [
                    base,
                    _blur_equirect(base, 4, 2),
                    _blur_equirect(base, 12, 6),
                    _blur_equirect(base, 28, 14),
                ]
                # Solid-angle weighted average for diffuse ambient
                theta = np.linspace(0.5 * math.pi / 64, math.pi - 0.5 * math.pi / 64, 64, dtype=np.float32)
                weights = np.sin(theta)[:, None, None]
                self.diffuse_irradiance = np.sum(base * weights, axis=(0, 1)) / np.sum(weights * 128.0)
                return

        if col_sock is not None:
            c = col_sock.default_value
            self.solid_color = np.array([c[0], c[1], c[2]], dtype=np.float32) * strength
            self.diffuse_irradiance = self.solid_color.copy()

    def sample(self, dirs: np.ndarray, roughness: np.ndarray) -> np.ndarray:
        """Sample environment radiance at directions `dirs` (..., 3) with per-splat `roughness`."""
        if not self.is_hdri:
            return np.broadcast_to(self.solid_color, dirs.shape).copy()

        # Equirectangular mapping matching Blender World coordinates: u in [0,1], v=0 at -Z, v=1 at +Z
        x = dirs[..., 0]
        y = dirs[..., 1]
        z = np.clip(dirs[..., 2], -1.0, 1.0)
        u = np.mod((np.arctan2(y, x) / (2.0 * math.pi)) + 0.5, 1.0)
        v = np.arccos(-z) / math.pi

        h, w, _ = self.mip_levels[0].shape
        fx = u * w - 0.5
        fy = np.clip(v * (h - 1), 0.0, h - 1.0)
        x0 = np.mod(np.floor(fx).astype(np.int32), w)
        x1 = np.mod(x0 + 1, w)
        y0 = np.clip(np.floor(fy).astype(np.int32), 0, h - 1)
        y1 = np.clip(y0 + 1, 0, h - 1)
        wx = (fx - np.floor(fx))[..., None]
        wy = (fy - y0)[..., None]

        # Interpolate between two closest mip levels based on roughness
        mip_f = np.clip(roughness * 3.0, 0.0, 3.0)
        m0 = np.floor(mip_f).astype(np.int32)
        m1 = np.minimum(m0 + 1, 3)
        wm = (mip_f - m0)[..., None]

        out = np.empty(dirs.shape, dtype=np.float32)
        for lvl in range(4):
            mask0 = m0 == lvl
            mask1 = m1 == lvl
            if not (np.any(mask0) or np.any(mask1)):
                continue
            tex = self.mip_levels[lvl]
            c00 = tex[y0, x0]
            c10 = tex[y0, x1]
            c01 = tex[y1, x0]
            c11 = tex[y1, x1]
            val = (
                c00 * (1.0 - wx) * (1.0 - wy)
                + c10 * wx * (1.0 - wy)
                + c01 * (1.0 - wx) * wy
                + c11 * wx * wy
            )
            if np.any(mask0):
                out[mask0] = val[mask0] * (1.0 - wm[mask0])
            if np.any(mask1):
                if np.any(mask0 & mask1):
                    out[mask0 & mask1] += val[mask0 & mask1] * wm[mask0 & mask1]
                else:
                    only1 = mask1 & (~mask0)
                    out[only1] = val[only1] * wm[only1]
        return out


# ---------------------------------------------------------------------------
# Analytical PBR BRDF + Shadow Raycasts -> Degree-3 SH Projection
# ---------------------------------------------------------------------------

def _ggx_ndf(n_dot_h: np.ndarray, alpha2: np.ndarray) -> np.ndarray:
    denom = n_dot_h * n_dot_h * (alpha2 - 1.0) + 1.0
    return alpha2 / (math.pi * np.maximum(denom * denom, 1e-7))


def _smith_g_schlick(n_dot_x: np.ndarray, k: np.ndarray) -> np.ndarray:
    return n_dot_x / np.maximum(n_dot_x * (1.0 - k) + k, 1e-6)


def _compute_sh_coefficients(
    scene: bpy.types.Scene,
    depsgraph: bpy.types.Depsgraph,
    samples: dict,
    mats: dict,
    lights: list[dict],
    env: WorldEnvironment,
    sh_degree: int,
    sh_samples: int,
    cast_shadows: bool,
    exposure: float,
    tonemap_mode: str,
    progress: _ProgressReporter | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute f_dc (M, 3) and sh_rest (M, (D+1)^2 - 1, 3) in chunks."""
    pos_w = samples['pos_w']
    normals_w = samples['normals_w']
    m_total = pos_w.shape[0]

    n_basis = (sh_degree + 1) ** 2
    f_dc = np.empty((m_total, 3), dtype=np.float32)
    sh_rest = np.empty((m_total, max(0, n_basis - 1), 3), dtype=np.float32)

    if sh_degree > 0:
        dirs = fibonacci_sphere(sh_samples)  # d = normalize(splat_pos - cam_pos)
        v_dirs = -dirs                       # view_dir = -d (splat -> cam)
        proj = sh_projection_matrix(dirs, sh_degree)  # (B, K)
    else:
        dirs = None
        v_dirs = None
        proj = None

    # Fallback gentle ambient if scene is completely unlit
    fallback_ambient = 0.0
    if len(lights) == 0 and float(np.max(env.diffuse_irradiance)) < 1e-5 and not env.is_hdri:
        fallback_ambient = 0.15
        print("[MeshToGaussianSplat] No active lights or world radiance found; using subtle 0.15 fallback ambient.")

    base_color = mats['base_color']
    metallic = mats['metallic']
    roughness = mats['roughness']
    f0 = mats['f0']
    coat_w = mats['coat_weight']
    coat_r = mats['coat_roughness']
    emission = mats['emission']

    # Effective roughness floor for degree-3 SH so highlights stay smooth and alias-free
    eff_rough = np.maximum(roughness, 0.20)
    eff_coat_r = np.maximum(coat_r, 0.20)

    kd_override = mats.get('kd_override')
    baked_diffuse_lit = mats.get('baked_diffuse_lit')
    is_hair = bool(samples.get('is_hair', False))
    is_volume = bool(samples.get('is_volume', False))
    tangents_w = samples.get('tangents_w') if is_hair else None
    vol_g = float(mats.get('anisotropy', 0.0)) if is_volume else 0.0

    # Pre-evaluate diffuse irradiance at each splat normal
    if baked_diffuse_lit is None:
        if env.is_hdri:
            env_diff = env.sample(normals_w, np.ones(m_total, dtype=np.float32))
        else:
            env_diff = np.broadcast_to(env.diffuse_irradiance, (m_total, 3)).copy()

        if fallback_ambient > 0.0:
            env_diff = env_diff + fallback_ambient
    else:
        env_diff = None

    chunk_size = 4096
    ray_cast = scene.ray_cast

    for start in range(0, m_total, chunk_size):
        end = min(start + chunk_size, m_total)
        if progress:
            progress.update(start / float(m_total), f"Projecting SH ({end}/{m_total} splats)...")
        c = end - start

        p_c = pos_w[start:end]
        n_c = normals_w[start:end]
        t_c = tangents_w[start:end] if is_hair else None
        bc_c = base_color[start:end]
        met_c = metallic[start:end]
        r_c = eff_rough[start:end]
        f0_c = f0[start:end]
        cw_c = coat_w[start:end]
        cr_c = eff_coat_r[start:end]
        em_c = emission[start:end]

        kd = kd_override[start:end] if kd_override is not None else (1.0 - met_c)[:, None] * bc_c
        if baked_diffuse_lit is not None:
            diffuse_total = baked_diffuse_lit[start:end] + em_c
        else:
            diffuse_total = kd * env_diff[start:end] + em_c

        # Per-light direct data for this chunk
        light_evals = []
        for lt in lights:
            if lt['type'] == 'SUN':
                l_dir = np.broadcast_to(-lt['dir'], (c, 3)).copy()
                l_dist = np.full(c, 1000.0, dtype=np.float32)
                # Blender Sun energy is irradiance (W/m^2)
                rad = lt['color'] * (lt['energy'] / math.pi)
                atten = np.ones(c, dtype=np.float32)
            else:
                delta = lt['pos'][None, :] - p_c
                dist2 = np.sum(delta * delta, axis=-1)
                l_dist = np.sqrt(np.maximum(dist2, 1e-8))
                l_dir = delta / l_dist[:, None]
                # Blender point/spot/area wattage -> irradiance scale
                inv_d2 = 1.0 / np.maximum(dist2, 0.01)
                atten = inv_d2 * (lt['energy'] / (4.0 * math.pi))
                if lt['type'] == 'SPOT':
                    cos_ang = np.sum((-l_dir) * lt['dir'][None, :], axis=-1)
                    cos_outer = math.cos(lt['spot_size'] * 0.5)
                    cos_inner = math.cos(lt['spot_size'] * 0.5 * (1.0 - lt['spot_blend']))
                    spot_f = np.clip((cos_ang - cos_outer) / max(cos_inner - cos_outer, 1e-4), 0.0, 1.0)
                    atten *= spot_f * spot_f * (3.0 - 2.0 * spot_f)
                elif lt['type'] == 'AREA':
                    cos_area = np.maximum(np.sum((-l_dir) * lt['dir'][None, :], axis=-1), 0.0)
                    atten *= cos_area
                rad = lt['color']

            if is_volume:
                n_dot_l = np.ones(c, dtype=np.float32)
            elif is_hair:
                t_dot_l = np.sum(t_c * l_dir, axis=-1)
                n_dot_l = np.sqrt(np.maximum(1.0 - t_dot_l * t_dot_l, 0.0))
            else:
                n_dot_l = np.maximum(np.sum(n_c * l_dir, axis=-1), 0.0)
            vis = np.ones(c, dtype=np.float32)
            if cast_shadows:
                active_idx = np.nonzero((n_dot_l > 1e-4) & (atten > 1e-5))[0]
                for i_pt in active_idx:
                    off_dir = l_dir[i_pt] if (is_hair or is_volume) else n_c[i_pt]
                    orig = Vector(p_c[i_pt] + off_dir * 1e-3)
                    ldir_v = Vector(l_dir[i_pt])
                    max_d = float(l_dist[i_pt]) - 2e-3
                    if max_d > 1e-4:
                        hit, _, _, _, _, _ = ray_cast(depsgraph, orig, ldir_v, distance=max_d)
                        if hit:
                            vis[i_pt] = 0.0

            l_radiance = rad[None, :] * (atten * n_dot_l * vis)[:, None]
            if baked_diffuse_lit is None and not is_volume:
                diffuse_total += (kd / math.pi) * l_radiance * math.pi
            light_evals.append((l_dir, l_radiance, n_dot_l))

        if sh_degree == 0:
            if is_volume:
                for _, l_radiance, _ in light_evals:
                    diffuse_total += kd * l_radiance
            lin = diffuse_total * exposure
            srgb = linear_to_srgb(tonemap_linear(lin, tonemap_mode))
            f_dc[start:end] = (srgb - 0.5) / C0
            continue

        k_cnt = v_dirs.shape[0]
        if is_volume:
            # Henyey-Greenstein volume phase scattering over view directions
            spec_total = np.zeros((c, k_cnt, 3), dtype=np.float32)
            g2 = vol_g * vol_g
            for l_dir, l_radiance, _ in light_evals:
                if abs(vol_g) < 1e-4:
                    phase_4pi = np.ones((c, k_cnt), dtype=np.float32)
                else:
                    cos_th = np.einsum('kc,mc->mk', dirs, l_dir)
                    denom_hg = np.maximum(1.0 + g2 - 2.0 * vol_g * cos_th, 1e-4)
                    phase_4pi = (1.0 - g2) / np.power(denom_hg, 1.5)
                spec_total += (kd[:, None, :] * l_radiance[:, None, :]) * phase_4pi[:, :, None]
        elif is_hair:
            # Kajiya-Kay cylindrical hair shading
            v_dot_t = np.einsum('mc,kc->mk', t_c, v_dirs)
            n_cyl = v_dirs[None, :, :] - v_dot_t[:, :, None] * t_c[:, None, :]
            n_cyl_len = np.linalg.norm(n_cyl, axis=-1, keepdims=True)
            n_cyl = np.where(n_cyl_len > 1e-6, n_cyl / np.maximum(n_cyl_len, 1e-8), n_c[:, None, :])
            n_dot_v_cyl = np.maximum(np.sum(n_cyl * v_dirs[None, :, :], axis=-1), 1e-4)
            r_vec = 2.0 * n_dot_v_cyl[:, :, None] * n_cyl - v_dirs[None, :, :]
            if env.is_hdri:
                r_broad = np.broadcast_to(r_c[:, None], (c, k_cnt))
                env_spec = env.sample(r_vec, r_broad)
            else:
                env_spec = np.broadcast_to(env.solid_color, (c, k_cnt, 3)).copy()
            fresnel_v = f0_c[:, None, :] + (1.0 - f0_c[:, None, :]) * np.power(1.0 - n_dot_v_cyl, 5.0)[:, :, None]
            spec_total = env_spec * fresnel_v * (1.0 - 0.5 * r_c)[:, None, None]

            spec_exp = np.clip(2.0 / np.maximum(r_c * r_c, 1e-4) - 2.0, 4.0, 64.0)[:, None]
            norm_kk = (spec_exp + 2.0) / (2.0 * math.pi)
            for l_dir, l_radiance, n_dot_l in light_evals:
                if not np.any(n_dot_l > 1e-4):
                    continue
                h_vec = v_dirs[None, :, :] + l_dir[:, None, :]
                h_vec /= np.maximum(np.linalg.norm(h_vec, axis=-1, keepdims=True), 1e-8)
                t_dot_h = np.einsum('mc,mkc->mk', t_c, h_vec)
                sin_th = np.sqrt(np.maximum(1.0 - t_dot_h * t_dot_h, 0.0))
                kk_lobe = (norm_kk * np.power(sin_th, spec_exp))[:, :, None] * f0_c[:, None, :]
                spec_total += kk_lobe * l_radiance[:, None, :]
        else:
            # Evaluate view-dependent radiance over K Fibonacci directions: (c, K, 3)
            # Mirror back-facing view directions across the tangent plane to avoid Gibbs ringing
            n_dot_v_raw = np.einsum('mc,kc->mk', n_c, v_dirs)  # (c, K)
            v_eff = v_dirs[None, :, :] - 2.0 * np.minimum(0.0, n_dot_v_raw)[:, :, None] * n_c[:, None, :]
            v_eff /= np.maximum(np.linalg.norm(v_eff, axis=-1, keepdims=True), 1e-8)
            n_dot_v = np.maximum(np.abs(n_dot_v_raw), 1e-4)  # (c, K)

            # Specular environment reflection
            r_vec = 2.0 * n_dot_v[:, :, None] * n_c[:, None, :] - v_eff  # (c, K, 3)
            if env.is_hdri:
                r_broad = np.broadcast_to(r_c[:, None], (c, k_cnt))
                env_spec = env.sample(r_vec, r_broad)
            else:
                env_spec = np.broadcast_to(env.solid_color, (c, k_cnt, 3)).copy()

            # Fresnel Schlick at viewing angle for IBL approximation
            fresnel_v = f0_c[:, None, :] + (1.0 - f0_c[:, None, :]) * np.power(1.0 - n_dot_v, 5.0)[:, :, None]
            spec_total = env_spec * fresnel_v * (1.0 - 0.5 * r_c)[:, None, None]

            # Direct specular GGX + optional Clearcoat
            alpha_ggx = (r_c * r_c)[:, None]
            alpha2 = alpha_ggx * alpha_ggx
            k_smith = ((r_c + 1.0) ** 2 / 8.0)[:, None]
            g_v = _smith_g_schlick(n_dot_v, k_smith)

            has_coat = np.any(cw_c > 1e-4)
            if has_coat:
                alpha_coat = (cr_c * cr_c)[:, None]
                alpha2_coat = alpha_coat * alpha_coat
                k_coat = ((cr_c + 1.0) ** 2 / 8.0)[:, None]
                g_v_coat = _smith_g_schlick(n_dot_v, k_coat)
                f0_coat = 0.04
                f_coat_v = f0_coat + (1.0 - f0_coat) * np.power(1.0 - n_dot_v, 5.0)
                spec_total += env_spec * (cw_c[:, None] * f_coat_v)[:, :, None] * (1.0 - 0.5 * cr_c)[:, None, None]

            for l_dir, l_radiance, n_dot_l in light_evals:
                if not np.any(n_dot_l > 1e-4):
                    continue
                h_vec = v_eff + l_dir[:, None, :]
                h_vec /= np.maximum(np.linalg.norm(h_vec, axis=-1, keepdims=True), 1e-8)
                n_dot_h = np.maximum(np.einsum('mc,mkc->mk', n_c, h_vec), 0.0)
                v_dot_h = np.maximum(np.sum(v_eff * h_vec, axis=-1), 0.0)

                ndf = _ggx_ndf(n_dot_h, alpha2)
                g_l = _smith_g_schlick(np.maximum(n_dot_l[:, None], 1e-4), k_smith)
                f_l = f0_c[:, None, :] + (1.0 - f0_c[:, None, :]) * np.power(1.0 - v_dot_h, 5.0)[:, :, None]
                denom = np.maximum(4.0 * n_dot_v * np.maximum(n_dot_l[:, None], 1e-4), 1e-4)
                spec_brdf = (ndf * g_l * g_v)[:, :, None] * f_l / denom[:, :, None]
                spec_total += spec_brdf * l_radiance[:, None, :]

                if has_coat:
                    ndf_c = _ggx_ndf(n_dot_h, alpha2_coat)
                    g_l_c = _smith_g_schlick(np.maximum(n_dot_l[:, None], 1e-4), k_coat)
                    f_l_c = f0_coat + (1.0 - f0_coat) * np.power(1.0 - v_dot_h, 5.0)
                    coat_brdf = cw_c[:, None] * (ndf_c * g_l_c * g_v_coat * f_l_c) / denom
                    spec_total += coat_brdf[:, :, None] * l_radiance[:, None, :]

        total_lin = (diffuse_total[:, None, :] + spec_total) * exposure
        total_srgb = linear_to_srgb(tonemap_linear(total_lin, tonemap_mode))

        # Project (c, K, 3) onto SH basis -> (c, B, 3)
        sh_coeffs = np.einsum('bk,mkc->mbc', proj, total_srgb)
        f_dc[start:end] = sh_coeffs[:, 0, :] - (0.5 / C0)
        sh_rest[start:end] = sh_coeffs[:, 1:, :]

    if progress:
        progress.update(1.0, f"Projected SH ({m_total}/{m_total} splats)")
    return f_dc, sh_rest


# ---------------------------------------------------------------------------
# Native Blender 5.3 PointCloud Writer & Public API
# ---------------------------------------------------------------------------

def _compute_mesh_world_area(obj: bpy.types.Object, depsgraph: bpy.types.Depsgraph) -> float:
    """Return total world-space triangulated surface area of a MESH object."""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    try:
        mesh.calc_loop_triangles()
        n_verts = len(mesh.vertices)
        n_tris = len(mesh.loop_triangles)
        if n_verts == 0 or n_tris == 0:
            return 0.0
        verts = np.empty(n_verts * 3, dtype=np.float32)
        mesh.vertices.foreach_get('co', verts)
        verts = verts.reshape(n_verts, 3)
        tri_verts = np.empty(n_tris * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get('vertices', tri_verts)
        tri_verts = tri_verts.reshape(n_tris, 3)
        mat_world = np.array(obj.matrix_world, dtype=np.float32)
        verts_w = verts @ mat_world[:3, :3].T + mat_world[:3, 3]
        v0 = verts_w[tri_verts[:, 0]]
        v1 = verts_w[tri_verts[:, 1]]
        v2 = verts_w[tri_verts[:, 2]]
        return float(0.5 * np.sum(np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=-1)))
    finally:
        eval_obj.to_mesh_clear()


def _evaluate_single_mesh_splat_data(
    obj: bpy.types.Object,
    context: bpy.types.Context,
    sampling_mode: str = 'SURFACE',
    splat_count: int = 25000,
    splat_scale: float = 1.25,
    flatness: float = 0.08,
    opacity: float = 0.95,
    sh_degree: int = 3,
    sh_samples: int = 48,
    use_scene_lights: bool = True,
    use_world_env: bool = True,
    cast_shadows: bool = True,
    exposure: float = 1.0,
    tonemap: str = 'ACES',
    material_mode: str = 'FAST',
    bake_resolution: int = 1024,
    auto_uv_unwrap: bool = True,
    use_baked_normals: bool = True,
    bake_gi: bool = False,
    bake_gi_samples: int = 8,
    curve_radius_scale: float = 1.0,
    default_curve_radius: float = 0.005,
    volume_density_threshold: float = 0.01,
    progress: _ProgressReporter | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict]:
    """Evaluate one MESH, CURVES, or VOLUME object and return splat arrays and PBR data."""
    if obj is None or obj.type not in ('MESH', 'CURVES', 'VOLUME'):
        raise ValueError("Source object must be a MESH, CURVES, or VOLUME.")

    scene = context.scene
    depsgraph = context.evaluated_depsgraph_get()

    if obj.type == 'VOLUME':
        if progress:
            progress.update(0.02, "Sampling volume grid & reading Principled Volume...")
        samples = _extract_volume_samples(
            obj=obj,
            context=context,
            splat_count=splat_count,
            splat_scale=splat_scale,
            volume_density_threshold=volume_density_threshold,
        )
        mats = _extract_volume_materials(obj, samples)
        sh_prog = progress.sub(0.15, 1.0) if progress else None
    elif obj.type == 'CURVES':
        if progress:
            progress.update(0.02, "Sampling hair curves & reading materials...")
        samples = _extract_curves_samples(
            obj=obj,
            depsgraph=depsgraph,
            splat_scale=splat_scale,
            curve_radius_scale=curve_radius_scale,
            default_curve_radius=default_curve_radius,
        )
        mats = _extract_curves_materials(obj, samples)
        sh_prog = progress.sub(0.12, 1.0) if progress else None
    elif material_mode == 'FULL_BAKE':
        bake_prog = progress.sub(0.0, 0.65) if progress else None
        samples, mats = _bake_full_materials(
            obj=obj,
            context=context,
            depsgraph=depsgraph,
            sampling_mode=sampling_mode,
            splat_count=splat_count,
            splat_scale=splat_scale,
            flatness=flatness,
            bake_resolution=bake_resolution,
            auto_uv_unwrap=auto_uv_unwrap,
            use_baked_normals=use_baked_normals,
            bake_gi=bake_gi,
            bake_gi_samples=bake_gi_samples,
            progress=bake_prog,
        )
        depsgraph = context.evaluated_depsgraph_get()
        sh_prog = progress.sub(0.65, 1.0) if progress else None
    else:
        if progress:
            progress.update(0.02, "Sampling mesh & reading materials...")
        samples = _extract_mesh_samples(
            obj=obj,
            depsgraph=depsgraph,
            sampling_mode=sampling_mode,
            splat_count=splat_count,
            splat_scale=splat_scale,
            flatness=flatness,
        )
        mats = _extract_materials(obj, samples)
        sh_prog = progress.sub(0.12, 1.0) if progress else None

    lights = _collect_scene_lights(scene) if use_scene_lights else []
    env = WorldEnvironment(scene) if use_world_env else WorldEnvironment.__new__(WorldEnvironment)
    if not use_world_env:
        env.solid_color = np.zeros(3, dtype=np.float32)
        env.mip_levels = []
        env.diffuse_irradiance = np.zeros(3, dtype=np.float32)
        env.is_hdri = False

    f_dc, sh_rest = _compute_sh_coefficients(
        scene=scene,
        depsgraph=depsgraph,
        samples=samples,
        mats=mats,
        lights=lights,
        env=env,
        sh_degree=sh_degree,
        sh_samples=sh_samples,
        cast_shadows=cast_shadows,
        exposure=exposure,
        tonemap_mode=tonemap,
        progress=sh_prog,
    )
    alpha_pts = np.clip(mats['alpha'] * opacity, 0.0, 1.0).astype(np.float32)
    pbr_data = {
        'base_color': np.maximum(mats['base_color'], 0.0).astype(np.float32),
        'normal': samples['normals_w'].astype(np.float32),
        'metallic': np.clip(mats['metallic'], 0.0, 1.0).astype(np.float32),
        'roughness': np.clip(mats['roughness'], 0.0, 1.0).astype(np.float32),
        'coat_weight': np.clip(mats['coat_weight'], 0.0, 1.0).astype(np.float32),
        'emission': np.maximum(mats['emission'], 0.0).astype(np.float32),
        'alpha': alpha_pts,
    }
    return (
        samples['pos_w'],
        samples['scales'],
        samples['rots'],
        f_dc,
        sh_rest,
        alpha_pts,
        pbr_data,
    )


def _create_relightable_pbr_material(name: str) -> bpy.types.Material:
    """Create a Principled BSDF material driven by per-splat pbr:* PointCloud attributes."""
    mat = bpy.data.materials.new(name)
    if mat.node_tree is None:
        mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()

    out_node = nt.nodes.new('ShaderNodeOutputMaterial')
    out_node.location = (400, 0)
    bsdf = nt.nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.location = (100, 0)
    bsdf.inputs['Emission Strength'].default_value = 1.0
    nt.links.new(bsdf.outputs['BSDF'], out_node.inputs['Surface'])

    def _add_attr(attr_name: str, out_sock: str, in_sock: str, y: int):
        node = nt.nodes.new('ShaderNodeAttribute')
        node.attribute_name = attr_name
        node.location = (-350, y)
        nt.links.new(node.outputs[out_sock], bsdf.inputs[in_sock])
        return node

    _add_attr('pbr:base_color', 'Color', 'Base Color', 300)
    _add_attr('pbr:metallic', 'Fac', 'Metallic', 180)
    _add_attr('pbr:roughness', 'Fac', 'Roughness', 60)
    _add_attr('pbr:coat_weight', 'Fac', 'Coat Weight', -60)
    _add_attr('pbr:emission', 'Color', 'Emission Color', -180)
    _add_attr('pbr:alpha', 'Fac', 'Alpha', -300)

    attr_n = nt.nodes.new('ShaderNodeAttribute')
    attr_n.attribute_name = 'pbr:normal'
    attr_n.location = (-350, -440)
    vtrans = nt.nodes.new('ShaderNodeVectorTransform')
    vtrans.vector_type = 'NORMAL'
    vtrans.convert_from = 'OBJECT'
    vtrans.convert_to = 'WORLD'
    vtrans.location = (-130, -440)
    nt.links.new(attr_n.outputs['Vector'], vtrans.inputs['Vector'])
    nt.links.new(vtrans.outputs['Vector'], bsdf.inputs['Normal'])
    return mat


def _create_splat_pointcloud_object(
    name: str,
    pos_w: np.ndarray,
    scales: np.ndarray,
    rots: np.ndarray,
    f_dc: np.ndarray,
    sh_rest: np.ndarray,
    alpha: np.ndarray,
    origin: np.ndarray,
    collections,
    scene: bpy.types.Scene,
    pbr_data: dict | None = None,
    store_pbr_attributes: bool = False,
    create_pbr_material: bool = False,
) -> bpy.types.Object:
    """Create a native Blender 5.3 GAUSSIAN_SPLAT PointCloud object from arrays."""
    m_pts = pos_w.shape[0]
    pos_local = np.ascontiguousarray(pos_w - origin[None, :], dtype=np.float32)

    pc = bpy.data.pointclouds.new(name)
    pc.type = 'GAUSSIAN_SPLAT'
    pc.resize(m_pts)

    pc.points.foreach_set('co', pos_local.ravel())

    radiance_base = np.ascontiguousarray(np.column_stack((f_dc, alpha)), dtype=np.float32)
    a_base = pc.attributes.new('radiance:base', 'FLOAT4', 'POINT')
    a_base.data.foreach_set('vector', radiance_base.ravel())

    a_scale = pc.attributes.new('scale', 'FLOAT_VECTOR', 'POINT')
    a_scale.data.foreach_set('vector', np.ascontiguousarray(scales).ravel())

    a_rot = pc.attributes.new('rotation', 'QUATERNION', 'POINT')
    a_rot.data.foreach_set('value', np.ascontiguousarray(rots).ravel())

    for k in range(sh_rest.shape[1]):
        a_sh = pc.attributes.new(f'radiance:sh_{k}', 'FLOAT_VECTOR', 'POINT')
        a_sh.data.foreach_set('vector', np.ascontiguousarray(sh_rest[:, k, :]).ravel())

    if (store_pbr_attributes or create_pbr_material) and pbr_data is not None:
        ones_a = np.ones((m_pts, 1), dtype=np.float32)
        bc_rgba = np.ascontiguousarray(np.hstack((pbr_data['base_color'], ones_a)), dtype=np.float32)
        pc.attributes.new('pbr:base_color', 'FLOAT_COLOR', 'POINT').data.foreach_set('color', bc_rgba.ravel())

        em_rgba = np.ascontiguousarray(np.hstack((pbr_data['emission'], ones_a)), dtype=np.float32)
        pc.attributes.new('pbr:emission', 'FLOAT_COLOR', 'POINT').data.foreach_set('color', em_rgba.ravel())

        pc.attributes.new('pbr:normal', 'FLOAT_VECTOR', 'POINT').data.foreach_set(
            'vector', np.ascontiguousarray(pbr_data['normal'], dtype=np.float32).ravel()
        )
        for attr_name, key in (
            ('pbr:metallic', 'metallic'),
            ('pbr:roughness', 'roughness'),
            ('pbr:coat_weight', 'coat_weight'),
            ('pbr:alpha', 'alpha'),
        ):
            pc.attributes.new(attr_name, 'FLOAT', 'POINT').data.foreach_set(
                'value', np.ascontiguousarray(pbr_data[key], dtype=np.float32).ravel()
            )

    if create_pbr_material:
        pc.materials.append(_create_relightable_pbr_material(f"{name}_PBR_Mat"))

    splat_obj = bpy.data.objects.new(name, pc)
    splat_obj.location = Vector(origin)
    splat_obj.rotation_euler = (0.0, 0.0, 0.0)
    splat_obj.scale = (1.0, 1.0, 1.0)

    if collections:
        for col in collections:
            col.objects.link(splat_obj)
    else:
        scene.collection.objects.link(splat_obj)
    return splat_obj


def convert_mesh_to_splat(
    obj: bpy.types.Object,
    context: bpy.types.Context,
    sampling_mode: str = 'SURFACE',
    splat_count: int = 25000,
    splat_scale: float = 1.25,
    flatness: float = 0.08,
    opacity: float = 0.95,
    sh_degree: int = 3,
    sh_samples: int = 48,
    use_scene_lights: bool = True,
    use_world_env: bool = True,
    cast_shadows: bool = True,
    exposure: float = 1.0,
    tonemap: str = 'ACES',
    hide_source: bool = False,
    material_mode: str = 'FAST',
    bake_resolution: int = 1024,
    auto_uv_unwrap: bool = True,
    use_baked_normals: bool = True,
    bake_gi: bool = False,
    bake_gi_samples: int = 8,
    store_pbr_attributes: bool = False,
    create_pbr_material: bool = False,
    curve_radius_scale: float = 1.0,
    default_curve_radius: float = 0.005,
    volume_density_threshold: float = 0.01,
    progress: _ProgressReporter | None = None,
) -> bpy.types.Object:
    """Convert a Blender MESH, CURVES, or VOLUME object into a native 5.3 GAUSSIAN_SPLAT PointCloud."""
    t0 = time.perf_counter()
    owns_progress = progress is None
    if owns_progress:
        progress = _ProgressReporter(context, prefix=obj.name if obj else "")
        progress.begin("Starting conversion...")
    try:
        pos_w, scales, rots, f_dc, sh_rest, alpha_pts, pbr_data = _evaluate_single_mesh_splat_data(
            obj=obj,
            context=context,
            sampling_mode=sampling_mode,
            splat_count=splat_count,
            splat_scale=splat_scale,
            flatness=flatness,
            opacity=opacity,
            sh_degree=sh_degree,
            sh_samples=sh_samples,
            use_scene_lights=use_scene_lights,
            use_world_env=use_world_env,
            cast_shadows=cast_shadows,
            exposure=exposure,
            tonemap=tonemap,
            material_mode=material_mode,
            bake_resolution=bake_resolution,
            auto_uv_unwrap=auto_uv_unwrap,
            use_baked_normals=use_baked_normals,
            bake_gi=bake_gi,
            bake_gi_samples=bake_gi_samples,
            curve_radius_scale=curve_radius_scale,
            default_curve_radius=default_curve_radius,
            volume_density_threshold=volume_density_threshold,
            progress=progress.sub(0.0, 0.94),
        )
        progress.update(0.95, "Building PointCloud data-block...")
        origin = np.array(obj.matrix_world.translation, dtype=np.float32)
        splat_obj = _create_splat_pointcloud_object(
            name=f"{obj.name}_Splat",
            pos_w=pos_w,
            scales=scales,
            rots=rots,
            f_dc=f_dc,
            sh_rest=sh_rest,
            alpha=alpha_pts,
            origin=origin,
            collections=obj.users_collection,
            scene=context.scene,
            pbr_data=pbr_data,
            store_pbr_attributes=store_pbr_attributes,
            create_pbr_material=create_pbr_material,
        )

        if hide_source:
            obj.hide_set(True)
            obj.hide_render = True

        progress.update(1.0, "Done!")
        dt = time.perf_counter() - t0
        print(f"[MeshToGaussianSplat] Converted '{obj.name}' -> '{splat_obj.name}' ({pos_w.shape[0]} splats, SH degree {sh_degree}) in {dt:.3f}s")
        return splat_obj
    finally:
        if owns_progress:
            progress.end()


def convert_meshes_to_merged_splat(
    objs: list[bpy.types.Object],
    context: bpy.types.Context,
    sampling_mode: str = 'SURFACE',
    splat_count: int = 25000,
    splat_scale: float = 1.25,
    flatness: float = 0.08,
    opacity: float = 0.95,
    sh_degree: int = 3,
    sh_samples: int = 48,
    use_scene_lights: bool = True,
    use_world_env: bool = True,
    cast_shadows: bool = True,
    exposure: float = 1.0,
    tonemap: str = 'ACES',
    hide_source: bool = False,
    material_mode: str = 'FAST',
    bake_resolution: int = 1024,
    auto_uv_unwrap: bool = True,
    use_baked_normals: bool = True,
    bake_gi: bool = False,
    bake_gi_samples: int = 8,
    store_pbr_attributes: bool = False,
    create_pbr_material: bool = False,
    curve_radius_scale: float = 1.0,
    default_curve_radius: float = 0.005,
    volume_density_threshold: float = 0.01,
    progress: _ProgressReporter | None = None,
) -> bpy.types.Object:
    """Convert multiple MESH / CURVES / VOLUME objects into one merged native 5.3 GAUSSIAN_SPLAT PointCloud."""
    t0 = time.perf_counter()
    owns_progress = progress is None
    if owns_progress:
        progress = _ProgressReporter(context)
        progress.begin("Computing surface areas...")
    try:
        depsgraph = context.evaluated_depsgraph_get()
        mesh_objs = []
        mesh_areas = []
        curve_objs = []
        volume_objs = []
        for o in objs:
            if o is None:
                continue
            if o.type == 'MESH':
                area = _compute_mesh_world_area(o, depsgraph)
                if area > 1e-12:
                    mesh_objs.append(o)
                    mesh_areas.append(area)
            elif o.type == 'CURVES':
                curve_objs.append(o)
            elif o.type == 'VOLUME':
                volume_objs.append(o)

        valid_objs = mesh_objs + curve_objs + volume_objs
        if not valid_objs:
            raise ValueError("No non-empty MESH, CURVES, or VOLUME objects to convert.")

        if sampling_mode == 'SURFACE' and mesh_objs:
            total_area = sum(mesh_areas)
            raw_counts = [splat_count * (a / total_area) for a in mesh_areas]
            mesh_counts = [int(math.floor(c)) for c in raw_counts]
            if splat_count >= len(mesh_objs):
                for i in range(len(mesh_counts)):
                    if mesh_counts[i] == 0:
                        mesh_counts[i] = 1
            diff = splat_count - sum(mesh_counts)
            order = sorted(range(len(mesh_objs)), key=lambda i: mesh_areas[i], reverse=True)
            idx_r = 0
            while diff > 0:
                mesh_counts[order[idx_r % len(order)]] += 1
                diff -= 1
                idx_r += 1
            while diff < 0:
                for i in reversed(order):
                    if mesh_counts[i] > 1:
                        mesh_counts[i] -= 1
                        diff += 1
                        if diff == 0:
                            break
                else:
                    break
        else:
            mesh_counts = [splat_count] * len(mesh_objs)

        vol_count_each = max(1, splat_count // max(1, len(volume_objs))) if volume_objs else 0
        counts = mesh_counts + [0] * len(curve_objs) + [vol_count_each] * len(volume_objs)

        n_objs = len(valid_objs)
        pos_list, scale_list, rot_list, dc_list, sh_list, alpha_list, pbr_list = [], [], [], [], [], [], []
        for i_obj, (o, cnt) in enumerate(zip(valid_objs, counts)):
            s_frac = 0.05 + 0.89 * (i_obj / float(n_objs))
            e_frac = 0.05 + 0.89 * ((i_obj + 1) / float(n_objs))
            obj_prog = progress.sub(s_frac, e_frac, prefix=f"[{i_obj + 1}/{n_objs}] {o.name}")
            p, sc, r, dc, sh, al, pbr_d = _evaluate_single_mesh_splat_data(
                obj=o,
                context=context,
                sampling_mode=sampling_mode,
                splat_count=cnt,
                splat_scale=splat_scale,
                flatness=flatness,
                opacity=opacity,
                sh_degree=sh_degree,
                sh_samples=sh_samples,
                use_scene_lights=use_scene_lights,
                use_world_env=use_world_env,
                cast_shadows=cast_shadows,
                exposure=exposure,
                tonemap=tonemap,
                material_mode=material_mode,
                bake_resolution=bake_resolution,
                auto_uv_unwrap=auto_uv_unwrap,
                use_baked_normals=use_baked_normals,
                bake_gi=bake_gi,
                bake_gi_samples=bake_gi_samples,
                curve_radius_scale=curve_radius_scale,
                default_curve_radius=default_curve_radius,
                volume_density_threshold=volume_density_threshold,
                progress=obj_prog,
            )
            pos_list.append(p)
            scale_list.append(sc)
            rot_list.append(r)
            dc_list.append(dc)
            sh_list.append(sh)
            alpha_list.append(al)
            pbr_list.append(pbr_d)

        progress.update(0.95, "Merging & building PointCloud data-block...")
        pos_w = np.concatenate(pos_list, axis=0)
        scales = np.concatenate(scale_list, axis=0)
        rots = np.concatenate(rot_list, axis=0)
        f_dc = np.concatenate(dc_list, axis=0)
        sh_rest = np.concatenate(sh_list, axis=0)
        alpha_pts = np.concatenate(alpha_list, axis=0)
        merged_pbr = {k: np.concatenate([d[k] for d in pbr_list], axis=0) for k in pbr_list[0]}

        origin = (0.5 * (pos_w.min(axis=0) + pos_w.max(axis=0))).astype(np.float32)
        active = context.view_layer.objects.active
        base_obj = active if (active in valid_objs) else valid_objs[0]

        splat_obj = _create_splat_pointcloud_object(
            name=f"{base_obj.name}_Merged_Splat",
            pos_w=pos_w,
            scales=scales,
            rots=rots,
            f_dc=f_dc,
            sh_rest=sh_rest,
            alpha=alpha_pts,
            origin=origin,
            collections=base_obj.users_collection,
            scene=context.scene,
            pbr_data=merged_pbr,
            store_pbr_attributes=store_pbr_attributes,
            create_pbr_material=create_pbr_material,
        )

        if hide_source:
            for o in valid_objs:
                o.hide_set(True)
                o.hide_render = True

        progress.update(1.0, "Done!")
        dt = time.perf_counter() - t0
        print(f"[MeshToGaussianSplat] Merged {len(valid_objs)} meshes -> '{splat_obj.name}' ({pos_w.shape[0]} splats, SH degree {sh_degree}) in {dt:.3f}s")
        return splat_obj
    finally:
        if owns_progress:
            progress.end()


# ---------------------------------------------------------------------------
# Blender Operator
# ---------------------------------------------------------------------------

class OBJECT_OT_mesh_to_gaussian_splat(bpy.types.Operator):
    """Convert selected mesh(es) into native Blender 5.3 Gaussian Splats with degree-3 SH"""
    bl_idname = "dumbtools.mesh_to_gaussian_splat"
    bl_label = "Mesh to Gaussian Splat (SH)"
    bl_options = {'REGISTER', 'UNDO'}

    sampling_mode: bpy.props.EnumProperty(
        name="Sampling Mode",
        items=[
            ('SURFACE', "Surface Points", "Area-weighted uniform surface sampling"),
            ('TRIANGLES', "Per Triangle", "One anisotropic surfel per triangle"),
        ],
        default='SURFACE',
    )
    splat_count: bpy.props.IntProperty(
        name="Splat Count",
        description="Number of splats generated in Surface Points mode",
        default=25000,
        min=100,
        max=2000000,
    )
    splat_scale: bpy.props.FloatProperty(
        name="Splat Scale",
        description="Multiplier on tangent radii",
        default=1.25,
        min=0.1,
        max=10.0,
    )
    flatness: bpy.props.FloatProperty(
        name="Flatness",
        description="Normal-axis thickness ratio",
        default=0.08,
        min=0.005,
        max=1.0,
    )
    opacity: bpy.props.FloatProperty(
        name="Opacity",
        default=0.95,
        min=0.01,
        max=1.0,
    )
    sh_degree: bpy.props.IntProperty(
        name="SH Degree",
        description="Spherical Harmonics degree (0=diffuse, 3=full view-dependent)",
        default=3,
        min=0,
        max=3,
    )
    sh_samples: bpy.props.IntProperty(
        name="SH Samples",
        description="Fibonacci sphere directions used to project SH coefficients",
        default=48,
        min=16,
        max=128,
    )
    use_scene_lights: bpy.props.BoolProperty(name="Use Scene Lights", default=True)
    use_world_env: bpy.props.BoolProperty(name="Use World Environment", default=True)
    cast_shadows: bpy.props.BoolProperty(name="Cast Direct Shadows (BVH)", default=True)
    exposure: bpy.props.FloatProperty(name="Exposure", default=1.0, min=0.05, max=20.0)
    tonemap: bpy.props.EnumProperty(
        name="Tonemap",
        items=[
            ('ACES', "ACES", "Narkowicz ACES Filmic"),
            ('REINHARD', "Reinhard", "Simple Reinhard"),
            ('CLAMP', "Clamp", "Linear clamp [0, 1]"),
        ],
        default='ACES',
    )
    material_mode: bpy.props.EnumProperty(
        name="Material Mode",
        items=[
            ('FULL_BAKE', "Full Material Bake (Cycles)", "1-sample Cycles bake of full shader node graphs, multi-materials, and bump/normal maps"),
            ('FAST', "Fast Direct (No Bake)", "Instant Principled BSDF & image texture lookup without baking"),
        ],
        default='FULL_BAKE',
    )
    bake_resolution: bpy.props.IntProperty(
        name="Bake Resolution",
        description="Resolution of temporary Cycles material atlas",
        default=1024,
        min=128,
        max=4096,
    )
    auto_uv_unwrap: bpy.props.BoolProperty(
        name="Auto UV Atlas (Non-Destructive)",
        description="Create a temporary Smart UV Project atlas so multi-materials and missing/overlapping UVs bake cleanly",
        default=True,
    )
    use_baked_normals: bpy.props.BoolProperty(
        name="Use Baked Normals / Bump",
        description="Apply baked Normal/Bump/Bevel maps to splat orientations and SH highlights",
        default=True,
    )
    bake_gi: bpy.props.BoolProperty(
        name="Bake Cycles GI & Soft Shadows",
        description="Bake Cycles direct+indirect diffuse lighting into the diffuse radiance term",
        default=False,
    )
    bake_gi_samples: bpy.props.IntProperty(
        name="GI Bake Samples",
        default=8,
        min=1,
        max=128,
    )
    merge_selected: bpy.props.BoolProperty(
        name="Merge Selected into Single Splat",
        description="Combine all selected meshes into one Gaussian Splat object (distributing splat count by surface area)",
        default=False,
    )
    store_pbr_attributes: bpy.props.BoolProperty(
        name="Store PBR Attributes (pbr:*)",
        description="Save base_color, metallic, roughness, normal, coat, emission, and alpha as PointCloud attributes",
        default=True,
    )
    create_pbr_material: bpy.props.BoolProperty(
        name="Create Relightable PBR Material",
        description="Assign a Principled BSDF material driven by pbr:* attributes for live Cycles relighting",
        default=True,
    )
    curve_radius_scale: bpy.props.FloatProperty(
        name="Hair Radius Scale",
        description="Multiplier for CURVES strand radius",
        default=1.0,
        min=0.05,
        max=10.0,
    )
    default_curve_radius: bpy.props.FloatProperty(
        name="Default Hair Radius",
        description="Fallback radius when CURVES object has no radius attribute",
        default=0.005,
        min=0.0001,
        max=1.0,
    )
    volume_density_threshold: bpy.props.FloatProperty(
        name="Volume Density Threshold",
        description="Minimum voxel density to sample in VOLUME objects",
        default=0.01,
        min=0.0001,
        max=1.0,
    )
    hide_source: bpy.props.BoolProperty(name="Hide Source Mesh", default=False)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "sampling_mode")
        layout.prop(self, "merge_selected")
        if self.sampling_mode == 'SURFACE':
            layout.prop(self, "splat_count")
        layout.prop(self, "splat_scale")
        layout.prop(self, "flatness")
        layout.prop(self, "opacity")
        has_curves = any(o.type == 'CURVES' for o in context.selected_objects) or (
            context.active_object is not None and context.active_object.type == 'CURVES'
        )
        if has_curves:
            cbox = layout.box()
            cbox.prop(self, "curve_radius_scale")
            cbox.prop(self, "default_curve_radius")
        has_vol = any(o.type == 'VOLUME' for o in context.selected_objects) or (
            context.active_object is not None and context.active_object.type == 'VOLUME'
        )
        if has_vol:
            vbox = layout.box()
            vbox.prop(self, "volume_density_threshold")
        layout.separator()
        layout.prop(self, "material_mode")
        if self.material_mode == 'FULL_BAKE':
            box = layout.box()
            box.prop(self, "bake_resolution")
            box.prop(self, "auto_uv_unwrap")
            box.prop(self, "use_baked_normals")
            box.prop(self, "bake_gi")
            if self.bake_gi:
                box.prop(self, "bake_gi_samples")
        layout.prop(self, "store_pbr_attributes")
        layout.prop(self, "create_pbr_material")
        layout.separator()
        layout.prop(self, "sh_degree")
        if self.sh_degree > 0:
            layout.prop(self, "sh_samples")
        layout.prop(self, "use_scene_lights")
        layout.prop(self, "use_world_env")
        layout.prop(self, "cast_shadows")
        layout.prop(self, "exposure")
        layout.prop(self, "tonemap")
        layout.prop(self, "hide_source")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        targets = [o for o in context.selected_objects if o.type in ('MESH', 'CURVES', 'VOLUME')]
        if not targets and context.active_object and context.active_object.type in ('MESH', 'CURVES', 'VOLUME'):
            targets = [context.active_object]
        if not targets:
            self.report({'ERROR'}, "Select at least one MESH, CURVES, or VOLUME object.")
            return {'CANCELLED'}

        prog = _ProgressReporter(context)
        prog.begin("Converting objects to Gaussian Splats...")
        try:
            if self.merge_selected and len(targets) > 1:
                created = [
                    convert_meshes_to_merged_splat(
                        objs=targets,
                        context=context,
                        sampling_mode=self.sampling_mode,
                        splat_count=self.splat_count,
                        splat_scale=self.splat_scale,
                        flatness=self.flatness,
                        opacity=self.opacity,
                        sh_degree=self.sh_degree,
                        sh_samples=self.sh_samples,
                        use_scene_lights=self.use_scene_lights,
                        use_world_env=self.use_world_env,
                        cast_shadows=self.cast_shadows,
                        exposure=self.exposure,
                        tonemap=self.tonemap,
                        hide_source=self.hide_source,
                        material_mode=self.material_mode,
                        bake_resolution=self.bake_resolution,
                        auto_uv_unwrap=self.auto_uv_unwrap,
                        use_baked_normals=self.use_baked_normals,
                        bake_gi=self.bake_gi,
                        bake_gi_samples=self.bake_gi_samples,
                        store_pbr_attributes=self.store_pbr_attributes,
                        create_pbr_material=self.create_pbr_material,
                        curve_radius_scale=self.curve_radius_scale,
                        default_curve_radius=self.default_curve_radius,
                        volume_density_threshold=self.volume_density_threshold,
                        progress=prog,
                    )
                ]
            else:
                created = []
                n_m = len(targets)
                for i_m, obj in enumerate(targets):
                    obj_prog = prog.sub(i_m / float(n_m), (i_m + 1) / float(n_m), prefix=f"[{i_m + 1}/{n_m}] {obj.name}")
                    sp = convert_mesh_to_splat(
                        obj=obj,
                        context=context,
                        sampling_mode=self.sampling_mode,
                        splat_count=self.splat_count,
                        splat_scale=self.splat_scale,
                        flatness=self.flatness,
                        opacity=self.opacity,
                        sh_degree=self.sh_degree,
                        sh_samples=self.sh_samples,
                        use_scene_lights=self.use_scene_lights,
                        use_world_env=self.use_world_env,
                        cast_shadows=self.cast_shadows,
                        exposure=self.exposure,
                        tonemap=self.tonemap,
                        hide_source=self.hide_source,
                        material_mode=self.material_mode,
                        bake_resolution=self.bake_resolution,
                        auto_uv_unwrap=self.auto_uv_unwrap,
                        use_baked_normals=self.use_baked_normals,
                        bake_gi=self.bake_gi,
                        bake_gi_samples=self.bake_gi_samples,
                        store_pbr_attributes=self.store_pbr_attributes,
                        create_pbr_material=self.create_pbr_material,
                        curve_radius_scale=self.curve_radius_scale,
                        default_curve_radius=self.default_curve_radius,
                        volume_density_threshold=self.volume_density_threshold,
                        progress=obj_prog,
                    )
                    created.append(sp)
        finally:
            prog.end()

        bpy.ops.object.select_all(action='DESELECT')
        for sp in created:
            sp.select_set(True)
        context.view_layer.objects.active = created[-1]
        self.report({'INFO'}, f"Created {len(created)} Gaussian Splat object(s).")
        return {'FINISHED'}


def register():
    if not hasattr(bpy.types, "OBJECT_OT_mesh_to_gaussian_splat"):
        try:
            bpy.utils.register_class(OBJECT_OT_mesh_to_gaussian_splat)
        except ValueError:
            pass


def unregister():
    try:
        bpy.utils.unregister_class(OBJECT_OT_mesh_to_gaussian_splat)
    except RuntimeError:
        pass


register()


if not bpy.app.background:
    bpy.ops.dumbtools.mesh_to_gaussian_splat('INVOKE_DEFAULT')
