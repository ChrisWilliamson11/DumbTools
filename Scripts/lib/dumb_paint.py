# Shared zero-dependency natural media painting & watercolor simulation engine
# Pure Python + NumPy (no external DLLs or third-party packages required)

import math
import numpy as np

TILE_SIZE = 128

PAPER_TYPES = ("COLD_PRESS", "HOT_PRESS", "ROUGH", "CANVAS")

BRUSH_TYPES = (
    ("WATERCOLOR", "Watercolor", "Wet-on-wet pigment diffusion, granulation & backrun edges"),
    ("OIL", "Oil", "Bristle streaks with wet Kubelka-Munk pigment pickup"),
    ("PENCIL", "Pencil", "Tilt-sensitive graphite that catches paper tooth peaks"),
    ("CHARCOAL", "Charcoal", "Broad dry-media tooth breakup with velvety darks"),
    ("MARKER", "Marker", "Chisel tip with uniform wash & multiplicative buildup"),
    ("SMUDGE", "Smudge", "Drag and blend existing paint with pigment mixing"),
    ("ERASER", "Eraser", "Softly erase paint and lift wet pigment"),
)

ARTIST_SWATCHES = (
    ("Ivory Black", (0.04, 0.04, 0.05)),
    ("Titanium White", (0.96, 0.95, 0.92)),
    ("Burnt Umber", (0.28, 0.14, 0.08)),
    ("Ultramarine", (0.10, 0.20, 0.65)),
    ("Cadmium Yellow", (0.94, 0.78, 0.08)),
    ("Alizarin Crimson", (0.68, 0.08, 0.16)),
    ("Viridian", (0.08, 0.44, 0.34)),
    ("Yellow Ochre", (0.78, 0.56, 0.18)),
)

_PAPER_CACHE = {}


def _tileable_value_noise(size, grid_res, seed):
    """Generate a seamless tileable [0, 1] 2D value noise array of shape (size, size)."""
    rng = np.random.default_rng(seed)
    grid = rng.random((grid_res, grid_res), dtype=np.float32)

    coords = np.linspace(0.0, float(grid_res), size, endpoint=False, dtype=np.float32)
    i0 = np.floor(coords).astype(np.int32) % grid_res
    i1 = (i0 + 1) % grid_res
    f = coords - np.floor(coords)
    # Smoothstep interpolation
    u = f * f * (3.0 - 2.0 * f)

    y0 = i0[:, None]
    y1 = i1[:, None]
    x0 = i0[None, :]
    x1 = i1[None, :]
    uy = u[:, None]
    ux = u[None, :]

    v00 = grid[y0, x0]
    v10 = grid[y0, x1]
    v01 = grid[y1, x0]
    v11 = grid[y1, x1]

    top = v00 + (v10 - v00) * ux
    bot = v01 + (v11 - v01) * ux
    return (top + (bot - top) * uy).astype(np.float32, copy=False)


def get_paper_grain(paper_type="COLD_PRESS", size=256):
    """Return cached (heightmap, grad_x, grad_y) for the given paper type."""
    ptype = str(paper_type or "COLD_PRESS").upper()
    if ptype not in PAPER_TYPES:
        ptype = "COLD_PRESS"
    key = (ptype, int(size))
    if key in _PAPER_CACHE:
        return _PAPER_CACHE[key]

    s = int(size)
    if ptype == "HOT_PRESS":
        n1 = _tileable_value_noise(s, 16, 101)
        n2 = _tileable_value_noise(s, 48, 102)
        n3 = _tileable_value_noise(s, 96, 103)
        h = 0.25 * n1 + 0.35 * n2 + 0.40 * n3
        h = 0.35 + 0.65 * h
    elif ptype == "ROUGH":
        n1 = _tileable_value_noise(s, 12, 201)
        n2 = _tileable_value_noise(s, 28, 202)
        n3 = _tileable_value_noise(s, 64, 203)
        h = 0.45 * n1 + 0.35 * n2 + 0.20 * n3
        h = np.clip((h - 0.15) / 0.70, 0.0, 1.0)
    elif ptype == "CANVAS":
        idx = np.arange(s, dtype=np.float32)
        freq = (2.0 * math.pi * 32.0) / float(s)
        warp = 0.5 + 0.5 * np.sin(idx[None, :] * freq)
        weft = 0.5 + 0.5 * np.sin(idx[:, None] * freq)
        weave = 0.55 * np.maximum(warp, weft) + 0.45 * (warp * weft)
        fine = _tileable_value_noise(s, 48, 301)
        h = 0.72 * weave + 0.28 * fine
    else:  # COLD_PRESS
        n1 = _tileable_value_noise(s, 16, 401)
        n2 = _tileable_value_noise(s, 36, 402)
        n3 = _tileable_value_noise(s, 80, 403)
        h = 0.40 * n1 + 0.38 * n2 + 0.22 * n3

    h_min = float(np.min(h))
    h_max = float(np.max(h))
    if h_max - h_min > 1e-5:
        h = (h - h_min) / (h_max - h_min)
    h = np.ascontiguousarray(h.astype(np.float32))

    # Cyclic central differences for seamless paper slope
    gx = 0.5 * (np.roll(h, -1, axis=1) - np.roll(h, 1, axis=1))
    gy = 0.5 * (np.roll(h, -1, axis=0) - np.roll(h, 1, axis=0))
    res = (h, np.ascontiguousarray(gx), np.ascontiguousarray(gy))
    _PAPER_CACHE[key] = res
    return res


def _sample_tiled(arr2d, y0, y1, x0, x1):
    """Sample a tileable 2D array over canvas ROI [y0:y1, x0:x1] without full-canvas tiling."""
    ts = arr2d.shape[0]
    ys = np.arange(y0, y1, dtype=np.int32) % ts
    xs = np.arange(x0, x1, dtype=np.int32) % ts
    return arr2d[ys[:, None], xs[None, :]]


def mix_pigment_rgb(rgb_a, rgb_b, t):
    """Fast Kubelka-Munk optical pigment mixing of sRGB arrays/tuples rgb_a -> rgb_b by t in [0, 1]."""
    a = np.clip(np.asarray(rgb_a, dtype=np.float32), 0.0, 1.0)
    b = np.clip(np.asarray(rgb_b, dtype=np.float32), 0.0, 1.0)
    t_arr = np.clip(np.asarray(t, dtype=np.float32), 0.0, 1.0)

    # Fast gamma ~2.0 sRGB <-> linear approximation (avoids expensive pow(..., 2.4))
    ra = np.clip(a * a, 0.004, 0.996)
    rb = np.clip(b * b, 0.004, 0.996)

    one_m_a = 1.0 - ra
    one_m_b = 1.0 - rb
    ksa = (one_m_a * one_m_a) / (2.0 * ra)
    ksb = (one_m_b * one_m_b) / (2.0 * rb)
    ks = ksa * (1.0 - t_arr) + ksb * t_arr

    r_mix = 1.0 + ks - np.sqrt(np.maximum(0.0, ks * ks + 2.0 * ks))
    return np.sqrt(np.clip(r_mix, 0.0, 1.0)).astype(np.float32, copy=False)


def _composite_glaze(dst_rgba, src_rgb, src_alpha):
    """Alpha-composite src_rgb/src_alpha over dst_rgba using Kubelka-Munk mixing where dst has paint."""
    sa = np.clip(src_alpha, 0.0, 1.0).astype(np.float32, copy=False)
    sa3 = sa[..., None] if sa.ndim == 2 else sa
    da = dst_rgba[..., 3:4]
    out_a = sa3 + da * (1.0 - sa3)
    safe_a = np.maximum(out_a, 1e-5)

    # Where dst already has pigment, mix optically; over transparent areas use src_rgb directly
    src_b = np.broadcast_to(np.asarray(src_rgb, dtype=np.float32), dst_rgba[..., :3].shape)
    blend_t = sa3 / np.maximum(sa3 + da * 0.65, 1e-5)
    km_rgb = mix_pigment_rgb(dst_rgba[..., :3], src_b, blend_t)
    has_dst = np.clip(da * 4.0, 0.0, 1.0)
    mixed_rgb = src_b * (1.0 - has_dst) + km_rgb * has_dst
    out_rgb = (mixed_rgb * out_a) / safe_a
    dst_rgba[..., :3] = np.where(out_a > 1e-5, out_rgb, dst_rgba[..., :3])
    dst_rgba[..., 3:4] = out_a


def _iter_tile_spans(x0, y0, x1, y1, tile_size=TILE_SIZE):
    """Yield (tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1) for tiles overlapping [x0:x1, y0:y1]."""
    tx0 = x0 // tile_size
    tx1 = (x1 - 1) // tile_size
    ty0 = y0 // tile_size
    ty1 = (y1 - 1) // tile_size
    for ty in range(ty0, ty1 + 1):
        tile_y = ty * tile_size
        gy0 = max(y0, tile_y)
        gy1 = min(y1, tile_y + tile_size)
        ly0 = gy0 - tile_y
        ly1 = gy1 - tile_y
        for tx in range(tx0, tx1 + 1):
            tile_x = tx * tile_size
            gx0 = max(x0, tile_x)
            gx1 = min(x1, tile_x + tile_size)
            yield tx, ty, gx0, gy0, gx1, gy1, gx0 - tile_x, ly0, gx1 - tile_x, ly1


def _read_tile_region(tiles, x0, y0, x1, y1, channels=4, tile_size=TILE_SIZE):
    """Read a contiguous (y1-y0, x1-x0[, channels]) float32 array from a sparse tile dict."""
    h = max(0, y1 - y0)
    w = max(0, x1 - x0)
    shape = (h, w, channels) if channels is not None else (h, w)
    out = np.zeros(shape, dtype=np.float32)
    if h == 0 or w == 0:
        return out
    for tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1 in _iter_tile_spans(x0, y0, x1, y1, tile_size):
        tile = tiles.get((tx, ty))
        if tile is not None:
            out[gy0 - y0:gy1 - y0, gx0 - x0:gx1 - x0] = tile[ly0:ly1, lx0:lx1]
    return out


def _write_tile_region(tiles, x0, y0, x1, y1, arr, channels=4, tile_size=TILE_SIZE,
                       dirty_set=None, prune_zero=False):
    """Write a contiguous array into a sparse tile dict over [x0:x1, y0:y1]."""
    if x1 <= x0 or y1 <= y0:
        return
    tile_shape = (tile_size, tile_size, channels) if channels is not None else (tile_size, tile_size)
    for tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1 in _iter_tile_spans(x0, y0, x1, y1, tile_size):
        sub = arr[gy0 - y0:gy1 - y0, gx0 - x0:gx1 - x0]
        key = (tx, ty)
        tile = tiles.get(key)
        if tile is None:
            if not np.any(sub):
                continue
            tile = np.zeros(tile_shape, dtype=np.float32)
            tiles[key] = tile
        tile[ly0:ly1, lx0:lx1] = sub
        if prune_zero and not np.any(tile):
            del tiles[key]
        if dirty_set is not None:
            dirty_set.add(key)


class _ClassOrInstanceMethod:
    """Descriptor allowing a method to work both on a class (creating new) and on an instance (mutating)."""

    def __init__(self, cls_fn, inst_fn):
        self.cls_fn = cls_fn
        self.inst_fn = inst_fn

    def __get__(self, obj, objtype=None):
        if obj is None:
            return lambda arr: self.cls_fn(objtype, arr)
        return lambda arr: self.inst_fn(obj, arr)


class SparseTileBuffer:
    """Sparse 128x128 float32 RGBA tile buffer. Unpainted tiles allocate 0 bytes."""

    def __init__(self, width, height):
        self.w = max(1, int(width))
        self.h = max(1, int(height))
        self.shape = (self.h, self.w, 4)
        self.dtype = np.float32
        self.tile_size = TILE_SIZE
        self.tiles = {}
        self.dirty_tiles = set()

    def get_tile(self, tx, ty, create=False):
        """Return (TILE_SIZE, TILE_SIZE, 4) float32 tile or None if unallocated and create=False."""
        key = (int(tx), int(ty))
        tile = self.tiles.get(key)
        if tile is None and create:
            tile = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.float32)
            self.tiles[key] = tile
        return tile

    def mark_dirty(self, tx, ty):
        self.dirty_tiles.add((int(tx), int(ty)))

    def mark_region_dirty(self, x0, y0, x1, y1):
        cx0 = max(0, int(x0))
        cy0 = max(0, int(y0))
        cx1 = min(self.w, int(x1))
        cy1 = min(self.h, int(y1))
        if cx1 <= cx0 or cy1 <= cy0:
            return
        for tx, ty, *_ in _iter_tile_spans(cx0, cy0, cx1, cy1, TILE_SIZE):
            self.dirty_tiles.add((tx, ty))

    def iter_dirty_tiles(self):
        """Yield (tx, ty, tile_or_none) for each dirty tile."""
        for tx, ty in sorted(self.dirty_tiles):
            yield tx, ty, self.tiles.get((tx, ty))

    def clear_dirty(self):
        self.dirty_tiles.clear()

    def get_region(self, x0, y0, x1, y1):
        """Return a contiguous (y1-y0, x1-x0, 4) float32 array for [y0:y1, x0:x1]."""
        rx0 = int(x0)
        ry0 = int(y0)
        rx1 = int(x1)
        ry1 = int(y1)
        if rx1 <= rx0 or ry1 <= ry0:
            return np.zeros((0, 0, 4), dtype=np.float32)
        cx0 = max(0, rx0)
        cy0 = max(0, ry0)
        cx1 = min(self.w, rx1)
        cy1 = min(self.h, ry1)
        if cx0 == rx0 and cy0 == ry0 and cx1 == rx1 and cy1 == ry1:
            return _read_tile_region(self.tiles, rx0, ry0, rx1, ry1, channels=4, tile_size=TILE_SIZE)
        out = np.zeros((ry1 - ry0, rx1 - rx0, 4), dtype=np.float32)
        if cx1 > cx0 and cy1 > cy0:
            out[cy0 - ry0:cy1 - ry0, cx0 - rx0:cx1 - rx0] = _read_tile_region(
                self.tiles, cx0, cy0, cx1, cy1, channels=4, tile_size=TILE_SIZE
            )
        return out

    def set_region(self, x0, y0, x1, y1, arr):
        """Write a (y1-y0, x1-x0, 4) array into overlapping tiles and mark them dirty."""
        rx0 = int(x0)
        ry0 = int(y0)
        rx1 = int(x1)
        ry1 = int(y1)
        cx0 = max(0, rx0)
        cy0 = max(0, ry0)
        cx1 = min(self.w, rx1)
        cy1 = min(self.h, ry1)
        if cx1 <= cx0 or cy1 <= cy0:
            return
        src = np.asarray(arr, dtype=np.float32)
        sub = src[cy0 - ry0:cy1 - ry0, cx0 - rx0:cx1 - rx0]
        _write_tile_region(
            self.tiles, cx0, cy0, cx1, cy1, sub, channels=4, tile_size=TILE_SIZE, dirty_set=self.dirty_tiles
        )

    def to_full_rgba(self):
        """Materialize the entire sparse buffer into a contiguous (H, W, 4) float32 array."""
        return _read_tile_region(self.tiles, 0, 0, self.w, self.h, channels=4, tile_size=TILE_SIZE)

    def _populate_from_full_rgba(self, arr):
        src = np.asarray(arr, dtype=np.float32)
        h, w = src.shape[:2]
        self.w = max(1, int(w))
        self.h = max(1, int(h))
        self.shape = (self.h, self.w, 4)
        self.tiles.clear()
        self.dirty_tiles.clear()
        _write_tile_region(
            self.tiles, 0, 0, self.w, self.h, src, channels=4, tile_size=TILE_SIZE, dirty_set=self.dirty_tiles
        )
        return self

    @staticmethod
    def _create_from_full_rgba(cls, arr):
        src = np.asarray(arr, dtype=np.float32)
        h, w = src.shape[:2]
        return cls(w, h)._populate_from_full_rgba(src)

    from_full_rgba = _ClassOrInstanceMethod(_create_from_full_rgba, _populate_from_full_rgba)

    def shallow_clone(self):
        """Return a new SparseTileBuffer sharing tile arrays (copy-on-write via set_region/composite)."""
        clone = SparseTileBuffer(self.w, self.h)
        clone.tiles = dict(self.tiles)
        return clone


SparseCanvas = SparseTileBuffer


def _read_canvas_roi(canvas_rgba, x0, y0, x1, y1):
    if isinstance(canvas_rgba, SparseTileBuffer):
        return canvas_rgba.get_region(x0, y0, x1, y1)
    return canvas_rgba[y0:y1, x0:x1]


def _write_canvas_roi(canvas_rgba, x0, y0, x1, y1, roi):
    if isinstance(canvas_rgba, SparseTileBuffer):
        canvas_rgba.set_region(x0, y0, x1, y1, roi)


class WetCanvas:
    """Sparse 128x128 tile wet watercolor fluid & pigment simulation buffer."""

    def __init__(self, width, height):
        self.w = max(1, int(width))
        self.h = max(1, int(height))
        self.water_tiles = {}    # (tx, ty) -> (TILE_SIZE, TILE_SIZE) float32
        self.pigment_tiles = {}  # (tx, ty) -> (TILE_SIZE, TILE_SIZE, 4) float32
        self.active_bbox = None  # [x0, y0, x1, y1] or None

    def clear(self):
        self.water_tiles.clear()
        self.pigment_tiles.clear()
        self.active_bbox = None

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

    def deposit(self, x0, y0, x1, y1, rgb, pig_alpha, water_amt):
        """Deposit wet pigment and water into sparse wet tiles over ROI [y0:y1, x0:x1]."""
        cx0 = max(0, int(x0))
        cy0 = max(0, int(y0))
        cx1 = min(self.w, int(x1))
        cy1 = min(self.h, int(y1))
        if cx1 <= cx0 or cy1 <= cy0:
            return

        pa = np.clip(pig_alpha, 0.0, 1.0).astype(np.float32)
        wa = np.clip(water_amt, 0.0, 1.0).astype(np.float32)
        rgb_vec = np.asarray(rgb, dtype=np.float32)[:3]

        for tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1 in _iter_tile_spans(cx0, cy0, cx1, cy1, TILE_SIZE):
            key = (tx, ty)
            w_tile = self.water_tiles.get(key)
            if w_tile is None:
                w_tile = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
                self.water_tiles[key] = w_tile
            p_tile = self.pigment_tiles.get(key)
            if p_tile is None:
                p_tile = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.float32)
                self.pigment_tiles[key] = p_tile

            sy0, sy1 = gy0 - y0, gy1 - y0
            sx0, sx1 = gx0 - x0, gx1 - x0
            w_roi = w_tile[ly0:ly1, lx0:lx1]
            p_roi = p_tile[ly0:ly1, lx0:lx1]

            pa_sub = pa[sy0:sy1, sx0:sx1] if pa.ndim >= 2 else pa
            wa_sub = wa[sy0:sy1, sx0:sx1] if wa.ndim >= 2 else wa

            w_roi[:] = np.clip(w_roi + wa_sub * (1.0 - w_roi * 0.35), 0.0, 1.5)

            cur_a = p_roi[..., 3]
            new_a = np.clip(cur_a + pa_sub * (1.0 - cur_a * 0.65), 0.0, 1.0)
            rgb_arr = np.broadcast_to(rgb_vec, p_roi[..., :3].shape)
            has_cur = np.clip(cur_a * 5.0, 0.0, 1.0)[..., None]
            t = (pa_sub / np.maximum(pa_sub + cur_a, 1e-5))[..., None]
            km = mix_pigment_rgb(p_roi[..., :3], rgb_arr, t)
            p_roi[..., :3] = rgb_arr * (1.0 - has_cur) + km * has_cur
            p_roi[..., 3] = new_a

        self._expand_bbox(cx0 - 2, cy0 - 2, cx1 + 2, cy1 + 2)

    def lift(self, x0, y0, x1, y1, erase_mask):
        """Lift wet water and pigment (used by Eraser)."""
        if self.active_bbox is None:
            return
        cx0 = max(0, int(x0))
        cy0 = max(0, int(y0))
        cx1 = min(self.w, int(x1))
        cy1 = min(self.h, int(y1))
        if cx1 <= cx0 or cy1 <= cy0:
            return
        keep = 1.0 - np.clip(erase_mask, 0.0, 1.0).astype(np.float32)
        for tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1 in _iter_tile_spans(cx0, cy0, cx1, cy1, TILE_SIZE):
            key = (tx, ty)
            k_sub = keep[gy0 - y0:gy1 - y0, gx0 - x0:gx1 - x0] if keep.ndim >= 2 else keep
            w_tile = self.water_tiles.get(key)
            if w_tile is not None:
                w_tile[ly0:ly1, lx0:lx1] *= k_sub
            p_tile = self.pigment_tiles.get(key)
            if p_tile is not None:
                p_tile[ly0:ly1, lx0:lx1, 3] *= k_sub

    def step(self, canvas_rgba, paper_h, paper_gx, paper_gy, grain_strength=0.65, dt=1.0):
        """Advance wet capillary diffusion, backrun edge darkening, and evaporation.

        Supports both full (H, W, 4) arrays and SparseTileBuffer for canvas_rgba.
        Returns (changed_bool, still_wet_bool, dirty_bbox_or_none).
        """
        if self.active_bbox is None:
            return False, False, None

        bx0, by0, bx1, by1 = self.active_bbox
        x0 = max(0, bx0 - 2)
        y0 = max(0, by0 - 2)
        x1 = min(self.w, bx1 + 2)
        y1 = min(self.h, by1 + 2)
        if x1 - x0 < 3 or y1 - y0 < 3:
            self.clear()
            return False, False, None

        w = _read_tile_region(self.water_tiles, x0, y0, x1, y1, channels=None, tile_size=TILE_SIZE)
        p = _read_tile_region(self.pigment_tiles, x0, y0, x1, y1, channels=4, tile_size=TILE_SIZE)

        max_w = float(np.max(w))
        if max_w < 0.008:
            self.dry_all(canvas_rgba, paper_h, grain_strength)
            return True, False, (x0, y0, x1, y1)

        ph = _sample_tiled(paper_h, y0, y1, x0, x1)
        pgx = _sample_tiled(paper_gx, y0, y1, x0, x1)
        pgy = _sample_tiled(paper_gy, y0, y1, x0, x1)

        # Pad interior by 1px for fast 4-neighbor capillary diffusion
        wc = w[1:-1, 1:-1]
        w_l = w[1:-1, :-2]
        w_r = w[1:-1, 2:]
        w_u = w[:-2, 1:-1]
        w_d = w[2:, 1:-1]
        w_avg = 0.25 * (w_l + w_r + w_u + w_d)

        # Capillary flow rate driven by water wetness + slight downhill paper slope
        flow = np.clip(0.18 * dt * np.maximum(wc, w_avg), 0.0, 0.35)
        slope_x = -pgx[1:-1, 1:-1] * 0.25
        slope_y = -pgy[1:-1, 1:-1] * 0.25
        w_next = wc + flow * (w_avg - wc) + 0.06 * dt * (
            slope_x * (w_r - w_l) + slope_y * (w_d - w_u)
        )

        # Pigment advection/diffusion weighted by neighbor water
        pc = p[1:-1, 1:-1]
        p_avg = 0.25 * (p[1:-1, :-2] + p[1:-1, 2:] + p[:-2, 1:-1] + p[2:, 1:-1])
        p_flow = np.clip(0.16 * dt * np.maximum(wc, w_avg), 0.0, 0.32)[..., None]
        p_next = pc + p_flow * (p_avg - pc)

        # Backrun / wet-edge darkening where water borders dry paper
        edge = np.clip(wc * (1.0 - w_avg * 0.85), 0.0, 1.0)
        edge_boost = 1.0 + 0.35 * edge

        # Evaporation + paper-valley granulation deposition into dry canvas_rgba
        evap_rate = 0.045 * dt
        evap = np.minimum(w_next, evap_rate + 0.03 * dt * (1.0 - wc * 0.5))
        dry_frac = np.where(w_next > 1e-4, np.clip(evap / np.maximum(w_next, 1e-4), 0.0, 1.0), 1.0)

        gs = float(np.clip(grain_strength, 0.0, 1.0))
        valley = 1.0 - ph[1:-1, 1:-1]
        gran = (1.0 - 0.55 * gs) + (0.85 * gs) * valley

        dep_a = np.clip(p_next[..., 3] * dry_frac * edge_boost * gran, 0.0, 1.0)
        if float(np.max(dep_a)) > 1e-4:
            dst_roi = _read_canvas_roi(canvas_rgba, x0 + 1, y0 + 1, x1 - 1, y1 - 1)
            _composite_glaze(dst_roi, p_next[..., :3], dep_a)
            _write_canvas_roi(canvas_rgba, x0 + 1, y0 + 1, x1 - 1, y1 - 1, dst_roi)
            p_next[..., 3] = np.clip(p_next[..., 3] * (1.0 - dry_frac * 0.92), 0.0, 1.0)

        w[1:-1, 1:-1] = np.clip(w_next - evap, 0.0, 1.5)
        p[1:-1, 1:-1] = p_next

        _write_tile_region(self.water_tiles, x0, y0, x1, y1, w, channels=None, tile_size=TILE_SIZE, prune_zero=True)
        _write_tile_region(self.pigment_tiles, x0, y0, x1, y1, p, channels=4, tile_size=TILE_SIZE, prune_zero=True)

        # Recompute tight active bbox
        nz = np.argwhere(w > 0.008)
        if nz.size == 0:
            self.dry_all(canvas_rgba, paper_h, grain_strength)
            return True, False, (x0, y0, x1, y1)

        ny0, nx0 = nz.min(axis=0)
        ny1, nx1 = nz.max(axis=0)
        self.active_bbox = [x0 + int(nx0), y0 + int(ny0), x0 + int(nx1) + 1, y0 + int(ny1) + 1]
        return True, True, (x0, y0, x1, y1)

    def dry_all(self, canvas_rgba, paper_h, grain_strength=0.65):
        """Immediately settle all remaining wet pigment into canvas_rgba and clear wet buffer."""
        if self.active_bbox is None:
            return False
        bx0, by0, bx1, by1 = self.active_bbox
        x0 = max(0, bx0)
        y0 = max(0, by0)
        x1 = min(self.w, bx1)
        y1 = min(self.h, by1)
        if x1 > x0 and y1 > y0:
            p = _read_tile_region(self.pigment_tiles, x0, y0, x1, y1, channels=4, tile_size=TILE_SIZE)
            if float(np.max(p[..., 3])) > 1e-4:
                ph = _sample_tiled(paper_h, y0, y1, x0, x1)
                gs = float(np.clip(grain_strength, 0.0, 1.0))
                gran = (1.0 - 0.50 * gs) + (0.75 * gs) * (1.0 - ph)
                dep_a = np.clip(p[..., 3] * gran, 0.0, 1.0)
                dst_roi = _read_canvas_roi(canvas_rgba, x0, y0, x1, y1)
                _composite_glaze(dst_roi, p[..., :3], dep_a)
                _write_canvas_roi(canvas_rgba, x0, y0, x1, y1, dst_roi)
        self.clear()
        return True

    def composite_tile(self, tx, ty, dry_tile):
        """Composite wet pigment for tile (tx, ty) over dry_tile without copying the canvas."""
        p_tile = self.pigment_tiles.get((int(tx), int(ty)))
        if p_tile is None:
            return dry_tile
        out = dry_tile.copy() if dry_tile is not None else np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.float32)
        _composite_glaze(out, p_tile[..., :3], p_tile[..., 3] * 0.92)
        return out

    def composite_preview(self, canvas_rgba):
        """Return a display preview with wet pigment composited over canvas_rgba.

        Avoids copying if not wet; for SparseTileBuffer only clones wet tiles.
        """
        if self.active_bbox is None:
            return canvas_rgba
        if isinstance(canvas_rgba, SparseTileBuffer):
            out = canvas_rgba.shallow_clone()
            for (tx, ty), p_tile in self.pigment_tiles.items():
                out.tiles[(tx, ty)] = self.composite_tile(tx, ty, out.tiles.get((tx, ty)))
            return out

        bx0, by0, bx1, by1 = self.active_bbox
        x0, y0 = max(0, bx0), max(0, by0)
        x1, y1 = min(self.w, bx1), min(self.h, by1)
        out = canvas_rgba.copy()
        if x1 > x0 and y1 > y0:
            p = _read_tile_region(self.pigment_tiles, x0, y0, x1, y1, channels=4, tile_size=TILE_SIZE)
            _composite_glaze(out[y0:y1, x0:x1], p[..., :3], p[..., 3] * 0.92)
        return out


class PaintStroke:
    """Natural media stroke rasterizer supporting both (H, W, 4) arrays and SparseTileBuffer."""

    def __init__(self):
        self.active = False
        self.cfg = {}
        self.canvas = None
        self._is_sparse = False
        self.wet_canvas = None
        self.sx = 0.0
        self.sy = 0.0
        self.last_dab_x = 0.0
        self.last_dab_y = 0.0
        self.tx = 1.0
        self.ty = 0.0
        self.pickup_rgb = None
        self.pickup_rgba = None
        self.marker_accum_tiles = None
        self.marker_base_tiles = None
        self.dirty_bbox = None
        self.dirty_tiles = set()
        self.rng = np.random.default_rng()

    def _expand_dirty(self, x0, y0, x1, y1):
        if self.dirty_bbox is None:
            self.dirty_bbox = [x0, y0, x1, y1]
        else:
            dx0, dy0, dx1, dy1 = self.dirty_bbox
            self.dirty_bbox = [min(dx0, x0), min(dy0, y0), max(dx1, x1), max(dy1, y1)]
        for tx, ty, *_ in _iter_tile_spans(x0, y0, x1, y1, TILE_SIZE):
            self.dirty_tiles.add((tx, ty))
            if self._is_sparse:
                self.canvas.dirty_tiles.add((tx, ty))

    def get_dirty_tiles(self):
        """Return set of (tx, ty) tiles touched since last clear_dirty_tiles()."""
        return set(self.dirty_tiles)

    def clear_dirty_tiles(self):
        """Clear accumulated dirty tile coordinates."""
        self.dirty_tiles.clear()

    def _ensure_marker_tile(self, tx, ty):
        """Lazily allocate per-tile marker accumulator and base snapshot for (tx, ty)."""
        key = (tx, ty)
        acc = self.marker_accum_tiles.get(key)
        base = self.marker_base_tiles.get(key)
        if acc is None:
            acc = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
            self.marker_accum_tiles[key] = acc
        if base is None:
            if self._is_sparse:
                src_tile = self.canvas.get_tile(tx, ty, create=False)
                base = src_tile.copy() if src_tile is not None else np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.float32)
            else:
                h, w = self.canvas.shape[:2]
                x0 = tx * TILE_SIZE
                y0 = ty * TILE_SIZE
                x1 = min(w, x0 + TILE_SIZE)
                y1 = min(h, y0 + TILE_SIZE)
                base = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.float32)
                if x1 > x0 and y1 > y0:
                    base[:y1 - y0, :x1 - x0] = self.canvas[y0:y1, x0:x1]
            self.marker_base_tiles[key] = base
        return acc, base

    def begin(self, canvas_rgba, x, y, pressure=1.0, tilt_xy=(0.0, 0.0), cfg=None, wet_canvas=None):
        self.active = True
        self.canvas = canvas_rgba
        self._is_sparse = isinstance(canvas_rgba, SparseTileBuffer)
        self.wet_canvas = wet_canvas
        self.cfg = dict(cfg or {})
        self.sx = float(x)
        self.sy = float(y)
        self.last_dab_x = self.sx
        self.last_dab_y = self.sy
        self.tx = 1.0
        self.ty = 0.0
        self.dirty_bbox = None
        self.dirty_tiles.clear()

        col = np.asarray(self.cfg.get("color", (0.1, 0.1, 0.1)), dtype=np.float32)[:3]
        self.pickup_rgb = col.copy()
        self.pickup_rgba = None
        btype = str(self.cfg.get("brush", "WATERCOLOR")).upper()
        if btype == "MARKER":
            self.marker_accum_tiles = {}
            self.marker_base_tiles = {}
        else:
            self.marker_accum_tiles = None
            self.marker_base_tiles = None

        return self._stamp_dab(self.sx, self.sy, pressure, tilt_xy)

    def move(self, x, y, pressure=1.0, tilt_xy=(0.0, 0.0)):
        if not self.active or self.canvas is None:
            return False, None
        smooth = float(np.clip(self.cfg.get("smoothing", 0.35), 0.0, 0.85))
        alpha_s = 1.0 - smooth * 0.82
        nx = self.sx + (float(x) - self.sx) * alpha_s
        ny = self.sy + (float(y) - self.sy) * alpha_s
        self.sx, self.sy = nx, ny

        dx = nx - self.last_dab_x
        dy = ny - self.last_dab_y
        dist = math.hypot(dx, dy)
        rad = max(1.5, float(self.cfg.get("radius", 24.0)))
        btype = str(self.cfg.get("brush", "WATERCOLOR")).upper()
        step_frac = 0.22 if btype in ("MARKER", "OIL", "SMUDGE") else 0.28
        step = max(1.2, rad * step_frac)
        if dist < step * 0.5:
            return False, None

        self.tx = dx / max(1e-5, dist)
        self.ty = dy / max(1e-5, dist)

        n_steps = max(1, int(dist / step))
        any_dirty = False
        roi_acc = None
        for i in range(1, n_steps + 1):
            t = i / float(n_steps)
            px = self.last_dab_x + dx * t
            py = self.last_dab_y + dy * t
            d_ok, roi = self._stamp_dab(px, py, pressure, tilt_xy)
            if d_ok and roi is not None:
                any_dirty = True
                if roi_acc is None:
                    roi_acc = list(roi)
                else:
                    roi_acc = [
                        min(roi_acc[0], roi[0]),
                        min(roi_acc[1], roi[1]),
                        max(roi_acc[2], roi[2]),
                        max(roi_acc[3], roi[3]),
                    ]
        self.last_dab_x = nx
        self.last_dab_y = ny
        return any_dirty, tuple(roi_acc) if roi_acc else None

    def end(self):
        self.active = False
        self.marker_accum_tiles = None
        self.marker_base_tiles = None
        return self.dirty_bbox

    def _stamp_dab(self, cx, cy, pressure, tilt_xy):
        h, w = self.canvas.shape[:2]
        p = float(np.clip(pressure if pressure > 0.0 else 1.0, 0.05, 1.0))
        btype = str(self.cfg.get("brush", "WATERCOLOR")).upper()
        base_rad = max(1.5, float(self.cfg.get("radius", 24.0)))
        hardness = float(np.clip(self.cfg.get("hardness", 0.35), 0.0, 1.0))
        strength = float(np.clip(self.cfg.get("strength", 0.75), 0.02, 1.0))
        wetness = float(np.clip(self.cfg.get("wetness", 0.70), 0.0, 1.0))
        grain_str = float(np.clip(self.cfg.get("grain", 0.65), 0.0, 1.0))
        paper_type = self.cfg.get("paper_type", "COLD_PRESS")
        col = np.asarray(self.cfg.get("color", (0.1, 0.1, 0.1)), dtype=np.float32)[:3]

        # Pressure modulates radius & flow per medium
        if btype in ("PENCIL", "CHARCOAL"):
            rad = max(1.2, base_rad * (0.45 + 0.55 * p))
        elif btype == "WATERCOLOR":
            rad = max(2.0, base_rad * (0.60 + 0.45 * p))
        else:
            rad = max(1.5, base_rad * (0.70 + 0.30 * p))

        tilt_x, tilt_y = float(tilt_xy[0]), float(tilt_xy[1])
        tilt_mag = min(1.0, math.hypot(tilt_x, tilt_y))

        pad = int(math.ceil(rad * (1.0 + 0.9 * tilt_mag if btype in ("PENCIL", "CHARCOAL") else 1.0))) + 2
        x0 = max(0, int(math.floor(cx - pad)))
        x1 = min(w, int(math.ceil(cx + pad)) + 1)
        y0 = max(0, int(math.floor(cy - pad)))
        y1 = min(h, int(math.ceil(cy + pad)) + 1)
        if x1 <= x0 or y1 <= y0:
            return False, None

        self._expand_dirty(x0, y0, x1, y1)
        yy, xx = np.mgrid[y0:y1, x0:x1]
        dx = xx.astype(np.float32) - np.float32(cx)
        dy = yy.astype(np.float32) - np.float32(cy)

        # Rotate into stroke tangent frame (u along stroke, v perpendicular)
        u = dx * self.tx + dy * self.ty
        v = -dx * self.ty + dy * self.tx

        paper_h, _gx, _gy = get_paper_grain(paper_type)
        ph = _sample_tiled(paper_h, y0, y1, x0, x1)

        if btype == "PENCIL":
            stretch = 1.0 + 1.15 * tilt_mag
            dist = np.sqrt((u / rad) ** 2 + (v / (rad * stretch)) ** 2)
            falloff = np.clip(1.0 - dist, 0.0, 1.0)
            if hardness > 0.02:
                falloff = np.clip(falloff / max(0.05, 1.0 - hardness * 0.75), 0.0, 1.0)
            tooth_thresh = (1.0 - p * 0.72) * (0.45 * grain_str)
            tooth = np.clip((ph - tooth_thresh) / max(0.15, 1.0 - tooth_thresh), 0.0, 1.0)
            tooth = (1.0 - grain_str * 0.85) + grain_str * 0.85 * tooth
            jitter = 0.88 + 0.12 * self.rng.random(falloff.shape, dtype=np.float32)
            alpha = np.clip(falloff * tooth * jitter * strength * (0.35 + 0.65 * p), 0.0, 1.0)
            roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
            _composite_glaze(roi, col, alpha)
            _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
            return True, (x0, y0, x1, y1)

        if btype == "CHARCOAL":
            stretch = 1.0 + 0.75 * tilt_mag
            dist = np.sqrt((u / (rad * 1.15)) ** 2 + (v / (rad * stretch)) ** 2)
            falloff = np.clip(1.0 - dist, 0.0, 1.0) ** (1.3 - 0.6 * hardness)
            speckle = self.rng.random(falloff.shape, dtype=np.float32)
            grain_mask = np.clip((ph * 0.8 + speckle * 0.25) - (1.0 - p) * 0.35 * grain_str, 0.0, 1.0)
            tooth = (1.0 - grain_str * 0.90) + grain_str * 0.90 * grain_mask
            alpha = np.clip(falloff * tooth * strength * (0.45 + 0.55 * p), 0.0, 1.0)
            roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
            _composite_glaze(roi, col, alpha)
            _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
            return True, (x0, y0, x1, y1)

        if btype == "MARKER":
            half_len = rad * 0.85
            half_wid = rad * 0.38
            cu = np.clip(np.abs(u) - half_len * 0.35, 0.0, None)
            cv = np.clip(np.abs(v) - half_wid * 0.35, 0.0, None)
            dist = np.sqrt((cu / max(1.0, half_len * 0.65)) ** 2 + (cv / max(1.0, half_wid * 0.65)) ** 2)
            mask = np.clip((1.0 - dist) / max(0.05, 1.0 - hardness * 0.85), 0.0, 1.0)
            dab_a = mask * strength * (0.55 + 0.45 * p)

            # Lazy per-tile marker accumulator & base snapshot (no full-canvas copy)
            for tx, ty, gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1 in _iter_tile_spans(x0, y0, x1, y1, TILE_SIZE):
                acc_tile, base_tile = self._ensure_marker_tile(tx, ty)
                acc_sub = acc_tile[ly0:ly1, lx0:lx1]
                acc_sub[:] = np.maximum(acc_sub, dab_a[gy0 - y0:gy1 - y0, gx0 - x0:gx1 - x0])
                if self._is_sparse:
                    dst_tile = self.canvas.get_tile(tx, ty, create=True)
                    dst_sub = dst_tile[ly0:ly1, lx0:lx1]
                else:
                    dst_sub = self.canvas[gy0:gy1, gx0:gx1]
                dst_sub[:] = base_tile[ly0:ly1, lx0:lx1]
                _composite_glaze(dst_sub, col, acc_sub)
            return True, (x0, y0, x1, y1)

        if btype == "WATERCOLOR":
            dist = np.sqrt(u * u + v * v) / rad
            soft_edge = np.clip(1.0 - dist, 0.0, 1.0)
            if hardness > 0.02:
                soft_edge = np.clip(soft_edge / max(0.05, 1.0 - hardness * 0.65), 0.0, 1.0)
            valley = 1.0 - ph
            gran = (1.0 - 0.45 * grain_str) + (0.60 * grain_str) * valley
            rim = np.exp(-((dist - 0.82) ** 2) / 0.025) * 0.25
            pig_a = np.clip((soft_edge + rim * soft_edge) * gran * strength * (0.28 + 0.55 * p), 0.0, 0.95)
            if self.wet_canvas is not None and wetness > 0.08:
                water_a = soft_edge * wetness * (0.45 + 0.55 * p)
                self.wet_canvas.deposit(x0, y0, x1, y1, col, pig_a * 0.72, water_a)
            else:
                roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
                _composite_glaze(roi, col, pig_a)
                _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
            return True, (x0, y0, x1, y1)

        if btype == "OIL":
            dist = np.sqrt(u * u + v * v) / rad
            falloff = np.clip((1.0 - dist) / max(0.05, 1.0 - hardness * 0.70), 0.0, 1.0)
            bristles = 0.62 + 0.38 * np.sin(v * (6.0 / max(2.0, rad * 0.22)) + np.sin(u * 0.15) * 1.4)
            mask = np.clip(falloff * bristles * strength * (0.40 + 0.60 * p), 0.0, 1.0)

            roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
            center_mask = dist < 0.55
            if np.any(center_mask):
                under_a = roi[..., 3][center_mask]
                w_sum = float(np.sum(under_a))
                if w_sum > 0.25:
                    avg_rgb = np.sum(roi[..., :3][center_mask] * under_a[..., None], axis=0) / w_sum
                    pickup_rate = 0.18 * wetness
                    self.pickup_rgb = mix_pigment_rgb(self.pickup_rgb, avg_rgb, pickup_rate)
            self.pickup_rgb = mix_pigment_rgb(self.pickup_rgb, col, 0.08 * (1.0 - wetness * 0.5))
            _composite_glaze(roi, self.pickup_rgb, mask)
            _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
            return True, (x0, y0, x1, y1)

        if btype == "SMUDGE":
            dist = np.sqrt(u * u + v * v) / rad
            falloff = np.clip((1.0 - dist) / max(0.05, 1.0 - hardness * 0.75), 0.0, 1.0)
            roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
            if self.pickup_rgba is None:
                c_mask = dist < 0.65
                if np.any(c_mask):
                    self.pickup_rgba = np.mean(roi[c_mask], axis=0).astype(np.float32)
                else:
                    self.pickup_rgba = np.array([col[0], col[1], col[2], 0.0], dtype=np.float32)
                return False, None
            blend_a = np.clip(falloff * strength * (0.45 + 0.45 * p), 0.0, 0.92)
            if self.pickup_rgba[3] > 1e-4:
                _composite_glaze(roi, self.pickup_rgba[:3], blend_a * self.pickup_rgba[3])
                _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
            c_mask = dist < 0.55
            if np.any(c_mask):
                sample = np.mean(roi[c_mask], axis=0)
                keep_p = 0.55
                self.pickup_rgba[:3] = mix_pigment_rgb(sample[:3], self.pickup_rgba[:3], keep_p)
                self.pickup_rgba[3] = sample[3] * (1.0 - keep_p) + self.pickup_rgba[3] * keep_p
            return True, (x0, y0, x1, y1)

        # ERASER
        dist = np.sqrt(u * u + v * v) / rad
        falloff = np.clip((1.0 - dist) / max(0.05, 1.0 - hardness * 0.80), 0.0, 1.0)
        erase_a = np.clip(falloff * strength * (0.40 + 0.60 * p), 0.0, 1.0)
        roi = _read_canvas_roi(self.canvas, x0, y0, x1, y1)
        roi[..., 3] *= (1.0 - erase_a)
        _write_canvas_roi(self.canvas, x0, y0, x1, y1, roi)
        if self.wet_canvas is not None:
            self.wet_canvas.lift(x0, y0, x1, y1, erase_a)
        return True, (x0, y0, x1, y1)
