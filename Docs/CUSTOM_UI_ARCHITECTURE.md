# Custom Immediate-Mode UI Architecture in Blender (`Layer Compositor`)

This guide explains how the **Layer Project Bin** (`panels.py`), **Layer Timeline** (`timeline.py`), and **Immediate-Mode UI** (`gui.py`) work in this extension, and how to reuse the same pattern to build a custom Blender editor for browsing, viewing, rating, and filtering images and videos in a folder.

---

## 1. Hosting Custom Editors via `bpy.types.NodeTree`

Blender doesn't let Python add brand-new top-level `Space` types, **but it does let you register custom `bpy.types.NodeTree` subclasses**:

- `BAE_LeftTree` (`bl_label = "Layer Project Bin"`) in `panels.py`
- `BAE_RightTree` (`bl_label = "Layer Inspector"`) in `panels.py`
- `BAE_TimelineTree` (`bl_label = "Layer Timeline"`) in `timeline.py`

### Why `NodeTree` works so well as a host
1. **Native Editor Type Menu**: Any registered `NodeTree` automatically appears in Blender's Editor Type switcher in any workspace.
2. **Clean `WINDOW` Region**: When you hide the node editor's sidebar/toolbar (`show_region_ui`, `show_region_toolbar`), the `WINDOW` region is a blank canvas you can paint over completely.
3. **Non-Invasive Header Controls**: You can append standard Blender UI controls (menus, folder path, search, toggles) to `bpy.types.NODE_HT_header`, gated on `context.space_data.tree_type == "YOUR_TreeType"` (see `_timeline_header` in `shell.py`).
4. **Draw Hook**: Attach a `POST_PIXEL` draw handler to `SpaceNodeEditor`:
   ```python
   _handle = bpy.types.SpaceNodeEditor.draw_handler_add(_draw, (), "WINDOW", "POST_PIXEL")
   ```
   Inside `_draw()`, gate on `ctx.region.type == "WINDOW"` and `is_ours(ctx)` (`sp.type == "NODE_EDITOR" and sp.tree_type == "YOUR_TreeType"`).

---

## 2. The Immediate-Mode UI Framework (`gui.py`)

Instead of retaining widget objects, the UI is redrawn from scratch every frame using a lightweight `UI(region)` helper:

### A. Dynamic Blender Theme Sync (`sync_theme`)
`UI.__init__()` calls `sync_theme()`, which reads `bpy.context.preferences.themes[0]` (`user_interface` and `properties.space`) and updates mutable RGBA lists (`BG`, `BG_DARK`, `BG_ROW`, `FIELD`, `LINE`, `SEL`, `TEXT`, `TEXT_HI`, `TEXT_DIM`, `BLUE`, `BTN`, `BTN_OUT`, `TAB`, `TAB_SEL`, `PANEL_HDR`). This keeps custom-drawn editors visually consistent with any Blender theme (dark or light).

### B. Batched Geometry & Text (`UI`)
Every widget emits primitives into Python lists, then `ui.flush()` draws them in two GPU batches + `blf` text passes:
- `ui.rect(x0, y0, x1, y1, color)` / `ui.rrect(x0, y0, x1, y1, color, r=4.0, outline=..., top_only=False)` (rounded Blender-style boxes)
- `ui.poly(pts, color)`, `ui.tri(a, b, c, color)`, `ui.line(pts, color, closed=False)`, `ui.box(...)`, `ui.circle(...)`
- `ui.text(x, y0, y1, txt, color, size, x1=clip_x, align="LEFT"|"CENTER"|"RIGHT")`
- Built-in widgets: `ui.tab(...)`, `ui.button(...)`, `ui.dropdown(...)`, `ui.search(...)`, `ui.edit_text(...)`
- **GPU Image Thumbnails**: `gui.image(tex, x0, y0, x1, y1)` draws a `GPUTexture` using `gpu.shader.from_builtin("IMAGE")` with `ALPHA` blending.

### C. Hit-Testing & Event Dispatch
1. **Registering Hit Boxes**: During drawing, call `ui.hit(x0, y0, x1, y1, "kind", **data)`. This appends `(x0, y0, x1, y1, kind, data)` to `gui.HITS[region.as_pointer()]`.
2. **Lookup Order**: `gui.find(region, x, y)` iterates `reversed(HITS[...])`, so **later-drawn (topmost) hit boxes win**.
3. **Handlers (`@on`)**: Decorate functions with `@on("kind")` (or `@on("kind", "DOUBLE")`, `@on("kind", "RIGHT")`, `@on("kind", "MIDDLE")`).
4. **Ownership (`gui.OWNED` & `gui.WHEEL`)**:
   - `gui.OWNED["NODE_EDITOR"] = lambda ctx: ...` tells `BAE_OT_mouse` / `BAE_OT_wheel` / `BAE_OT_shortcut` when to intercept mouse/wheel/key events vs. returning `{"PASS_THROUGH"}` to Blender.
   - A handler can return `"PASS"` to let Blender handle a specific click (e.g., middle-mouse pan), or return a `Drag` subclass instance to capture modal mouse motion (`move()`, `end()`, `cancel()`).
5. **Inline Text Editing & Popups**:
   - `gui.begin_edit(key, initial, on_live, on_done, multiline=False)` starts modal typing via `BAE_OT_type`, rendered by `ui.edit_text(...)` (used by `ui.search(...)` and layer renaming).
   - `gui.popup(draw_fn, title=...)` opens a standard Blender popup menu on mouse release.

---

## 3. How the Project Bin Works (`panels.py`)

`draw_left(ctx, ui)` in `panels.py` implements a scrollable list with a pinned preview header and pinned footer:

1. **Top Tab Bar**: `ui.tab(...)` switches `c.left_tab` between `"PROJECT"` and `"FX"`.
2. **Scrollable List with Vertical Culling**:
   - Computes `scroll` clamped to `[0, max(0, len(items) * ROW * u - vis)]`.
   - Loops through `items`, skipping anything outside the visible band (`if y1 <= foot or y0 >= y_list: continue`).
   - Draws row highlight (`SEL` if selected), icon, name, type label, and registers `ui.hit(0, y0, W, y1, "pn_item", key=key)`.
3. **Z-Order Clipping Trick**:
   - Calls `ui.flush()` right after drawing the list rows.
   - Then paints the opaque **header** (`y_list .. top`) and **footer** (`0 .. foot`) **on top**, each with a `"block"` hit rect (`ui.hit(..., "block")`) so list rows scrolling behind the header/footer are visually clipped and cannot be clicked through them.
4. **Pinned Preview Header**:
   - Shows a framed thumbnail (`FIELD` box) + metadata lines for the selected item (`c.project_item`).
   - Loads `tex = gpu.texture.from_image(img)` and draws it aspect-fitted via `gui.image(tex, x0, y1 - h, x0 + w, y1)`.
5. **Mouse-Wheel & Drag-and-Drop**:
   - `panels.wheel(...)` calls `gui.wheel_scroll(...)` to update `left_scroll`.
   - Clicking an item returns `ItemDrag(key)` (with `threshold = 6`), which on `end()` checks `area_at(context, event.mouse_x, event.mouse_y)` to drop footage into the Timeline, Image Editor, or Video Sequencer (`ops.add_to_vse`).

---

## 4. How the Layer Timeline Works (`timeline.py`)

`timeline.py` uses the exact same `UI` + `HITS` loop, adding a 2D coordinate mapper and multi-zone hit targets:

1. **Coordinate Mapper (`Geo`)**:
   - Maps between frame numbers and X pixels: `g.x(f) = x0 + (f - t0) * ppf` and `g.f(x)`.
   - Stores a draggable vertical splitter (`tl_left`) separating the left layer table from the right track area.
2. **Virtualized Flat Row List (`rows()`)**:
   - Flattens expanded layers, property groups, and individual properties into a single list `[("LAYER"|"GROUP"|"PROP", layer_idx, data)]`, filtered live by `c.tl_search`.
   - Only rows inside `[g.bot, g.top]` are drawn.
3. **Multi-Zone Hit Rects**:
   - A single layer row registers separate hit regions for its bar (`MOVE`, `IN`, `OUT` zones), visibility/solo/lock switches, label color, dropdowns (`Mode`, `Track Matte`, `Parent`), and keyframes.
   - Empty background registers `"tl_empty"` (starts box selection `BoxDrag`) and `"tl_scrub"` in the ruler (scrubs `scene.frame_set`).

---

## 5. Blueprint: Folder Image/Video Browser with Rating & Filtering

You can build a fast, native-feeling media browser in a single standalone add-on/script using the exact same pattern:

### Recommended Structure
1. **Host Editor**: Register `class MEDIA_BrowserTree(bpy.types.NodeTree)` (`bl_label = "Media Browser"`, `bl_icon = "IMAGE_DATA"`) + `SpaceNodeEditor.draw_handler_add(..., "WINDOW", "POST_PIXEL")`.
2. **Header (`NODE_HT_header.append`)**:
   - Draw native Blender props when `sp.tree_type == "MEDIA_BrowserTree"`: Folder path (`DIR_PATH`), Media filter (`All` / `Images` / `Videos`), Min Rating filter (`0`–`5` stars), Search box, and `Grid` / `List` mode toggle.
3. **Folder Scanning & Sidecar Ratings**:
   - Scan the selected folder (`os.scandir`) for image/video extensions (`.png`, `.jpg`, `.exr`, `.mp4`, `.mov`, etc.) and cache the file list until the folder or a "Refresh" button is clicked.
   - Store ratings/tags in a lightweight JSON sidecar inside the folder (e.g. `.media_ratings.json` mapping `filename -> {"rating": 0..5, "tags": [...]}`). Filter the cached list in memory by search text, type, and `rating >= min_rating`.
4. **Thumbnail Grid + Bounded LRU `GPUTexture` Cache (Important for Large Folders)**:
   - Compute grid columns from `region.width`, cull tiles outside `[foot, top]`, and draw each visible tile's background, thumbnail (`gui.image`), filename, and 5 clickable star hit boxes (`ui.hit(..., "mb_rate", path=..., stars=k)`).
   - **Never load every image in a 500-file folder into VRAM at once**: keep an `OrderedDict` LRU cache (e.g. `MAX_THUMBS = 120`) of `(path -> GPUTexture)`. For images, load via `bpy.data.images.load(path, check_existing=True)` (or downscale/preview), convert with `gpu.texture.from_image(img)`, and remove temporary `bpy.data.images` datablocks if you don't want to bloat the `.blend` file. For videos, you can grab a poster frame via Blender's `bpy.data.movieclips.load` or a small offscreen/VSE extract, or show a video badge + preview on selection.
5. **Quick Viewing & Keyboard Rating**:
   - Clicking a tile selects it and shows a larger preview pane (either pinned at the top/side like `panels.py`, or toggled full-area with `Space`).
   - Bind `0`–`5` keys (gated on `gui.owned(ctx)`) to rate the selected item and advance to the next item, `Left`/`Right`/`Up`/`Down` to navigate, and `F` / `1`–`5` shortcuts to filter.

### Minimal Skeleton (~60 Lines)

```python
from collections import OrderedDict
import bpy, gpu
from . import gui  # or copy UI, sync_theme, image, on, BAE_OT_mouse, BAE_OT_wheel

class MEDIA_BrowserTree(bpy.types.NodeTree):
    bl_idname = "MEDIA_BrowserTree"
    bl_label = "Media Browser"
    bl_icon = "IMAGE_DATA"

def is_ours(ctx):
    sp = ctx.space_data
    return sp is not None and sp.type == "NODE_EDITOR" and sp.tree_type == "MEDIA_BrowserTree"

def _draw():
    ctx = bpy.context
    if ctx.region.type != "WINDOW" or not is_ours(ctx):
        return
    ui = gui.UI(ctx.region)
    ui.rect(0, 0, ui.w, ui.h, gui.BG)
    # 1. Draw culled grid/list tiles + star hit rects:
    #    ui.hit(x0, y0, x1, y1, "mb_select", idx=i)
    #    ui.hit(sx0, sy0, sx1, sy1, "mb_rate", idx=i, stars=s)
    # 2. ui.flush()
    # 3. Draw opaque pinned header/footer + ui.hit(..., "block") on top
    ui.flush()

@gui.on("mb_rate")
def _rate(ctx, event, d):
    # update sidecar dict for item d["idx"] to d["stars"] and tag_redraw()
    pass

def register():
    bpy.utils.register_class(MEDIA_BrowserTree)
    gui.OWNED["NODE_EDITOR"] = is_ours
    # gui.WHEEL["NODE_EDITOR"] = wheel_handler
    # _handle = bpy.types.SpaceNodeEditor.draw_handler_add(_draw, (), "WINDOW", "POST_PIXEL")
```
