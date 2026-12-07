# /// script
# requires-python = ">=3.11,<3.13"
# dependencies = ["mcp>=1.30,<2", "numpy", "trimesh>=4.4", "manifold3d>=3.0", "shapely>=2.0", "pillow>=10",
#                 "opencv-python-headless>=4.8", "networkx", "lxml", "svgelements>=1.9",
#                 "pywebview>=5; sys_platform == 'win32' or sys_platform == 'darwin'"]
# ///
"""Shell Studio - put designs on 3D-printable shells (made for game-controller shells, works on any
part). Drag SVG / PNG / JPG / 3D logos onto the model, preview them projected on the surface, pick
flat color, engraved, engraved+colored or raised, and export a multi-color 3MF with filament slots
(Anycubic ACE / Bambu AMS style) already assigned.

Run from source:  uv run --script shell_studio.py   [--browser]  [--no-window]  [--mcp]
--mcp runs the Shell Studio tools as an MCP server (stdio) for AI apps (Claude, LM Studio, Cursor, ...).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

APP = "Shell Studio"
VERSION = "1.1.0"
FROZEN = getattr(sys, "frozen", False)
CODE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB = CODE / "studio"
AGENT_DIR = Path.home() / ".local" / "share" / "shell-designer"  # the shell-designer MCP agent, if installed
if FROZEN:  # installed app: user data in %LOCALAPPDATA%\ShellStudio (Windows) / ~/Library/Application Support (Mac)
    if sys.platform == "darwin":
        DATA = Path.home() / "Library" / "Application Support" / "ShellStudio"
    elif os.name == "nt":
        DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShellStudio"
    else:
        DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "ShellStudio"
    # filament slots + printer live in one file shared with the local shell-designer agent when it exists
    os.environ.setdefault("SD_CONFIG_FILE", str((AGENT_DIR if AGENT_DIR.is_dir() else DATA) / "sd_config.json"))
else:       # running from source next to sd_impl.py (shares filament slots with the shell-designer MCP)
    DATA = CODE / "studio_data"
if "--selftest" in sys.argv:   # never touch the user's own projects and settings
    import tempfile
    DATA = Path(tempfile.mkdtemp(prefix="shellstudio-selftest-"))
    os.environ["SD_CONFIG_FILE"] = str(DATA / "sd_config.json")
ASSETS, MODELS, PROJECTS = DATA / "assets", DATA / "models", DATA / "projects"
for _d in (DATA, ASSETS, MODELS, PROJECTS):
    _d.mkdir(parents=True, exist_ok=True)
SETTINGS = DATA / "settings.json"
LIBRARY = DATA / "library.json"
RECENT = DATA / "recent_projects.json"
PROJ_EXT = "shellproj"          # Shell Studio project file: a zip with the shell, designs and settings
PROJECT_SETTINGS = ("hole_mode", "clearance", "rim_mode", "hole_walls", "layer_height", "default_depth")

logging.basicConfig(filename=str(DATA / "launch.log"), level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("studio")
sys.excepthook = lambda t, v, tb: log.error("CRASH:\n" + "".join(traceback.format_exception(t, v, tb)))



def _load_cv2_directly():
    """Mac app bundles: OpenCV's loader looks for its binary in Contents/Resources/cv2 while the app keeps it in
    Contents/Frameworks/cv2, and fails with 'recursion is detected'. Load the binary module ourselves instead."""
    if not (FROZEN and sys.platform == "darwin") or "cv2" in sys.modules:
        return
    import importlib.util
    base = Path(getattr(sys, "_MEIPASS", "."))
    for root in (base, base.parent / "Frameworks", base.parent / "Resources"):
        for so in sorted((root / "cv2").glob("cv2*.so")):
            try:
                spec = importlib.util.spec_from_file_location("cv2", str(so.resolve()))
                mod = importlib.util.module_from_spec(spec)
                sys.modules["cv2"] = mod
                spec.loader.exec_module(mod)
                log.info("cv2 loaded from %s", so)
                return
            except Exception as e:
                sys.modules.pop("cv2", None)
                log.warning("cv2 direct load failed (%s): %s", so, e)


_load_cv2_directly()
LOCK = threading.RLock()
STATE: dict = {}
_mod = None
_mtime = None
sys.path.insert(0, str(CODE))
import studio_engine as se  # noqa: E402
import ai_apps  # noqa: E402


def eng():
    """The shell-designer engine (sd_impl). From source it is reloaded when sd_impl.py changes."""
    global _mod, _mtime
    if FROZEN:
        if _mod is None:
            import sd_impl as mod
            mod.init(STATE)
            _mod = mod
        return _mod
    p = CODE / "sd_impl.py"
    m = p.stat().st_mtime
    if _mod is None or m != _mtime:
        spec = importlib.util.spec_from_file_location("sd_impl_studio", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.init(STATE)
        _mod, _mtime = mod, m
    return _mod


REF_W = 100.0  # shapes are sent to the browser at this frame width (mm); the browser scales them
SHAPE_CACHE: dict = {}
MESH_CACHE: dict = {}
EXCL_CACHE: dict = {}
SRC_CACHE: dict = {}     # design file -> layers at a width (parsing big SVGs is slow)
GEOM_CACHE: dict = {}    # placed design with hole handling -> (layers, overlap)
WALL_CACHE: dict = {}


def _memo(cache: dict, key, fn, limit=160):
    if key in cache:
        cache[key] = cache.pop(key)      # keep recently used entries
        return cache[key]
    v = fn()
    cache[key] = v
    while len(cache) > limit:
        cache.pop(next(iter(cache)))
    return v
DEFAULT_SETTINGS = {"hole_mode": "cut", "clearance": 1.0, "rim_mode": "around", "hole_walls": False, "layer_height": 0.2,
                    "default_depth": 0.6, "ask_finish": True, "default_finish": "inlay", "printer": "bambu"}


# ------------------------------------------------------------------ persistence

def read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(p: Path, obj):
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def settings() -> dict:
    return {**DEFAULT_SETTINGS, **read_json(SETTINGS, {})}


def project_file(model_path: str) -> Path:
    return PROJECTS / (hashlib.sha1(str(Path(model_path)).lower().encode()).hexdigest()[:16] + ".json")


def load_project(model_path: str | None) -> dict:
    base = {"decals": [], "base_color": None, "export_path": "", "orient": []}
    if not model_path:
        return base
    return {**base, **read_json(project_file(model_path), {}), "model_path": model_path}


def save_project(p: dict):
    if p.get("model_path"):
        write_json(project_file(p["model_path"]), p)


def library() -> list:
    lib = [e for e in read_json(LIBRARY, []) if Path(e["path"]).is_file()]
    return sorted(lib, key=lambda e: -e.get("used", 0))


def touch_library(path: str, info: dict):
    lib = [e for e in read_json(LIBRARY, []) if e["path"].lower() != path.lower()]
    size = info.get("bodies", [{}])[0].get("size_mm") if info.get("bodies") else None
    lib.append({"path": path, "name": Path(path).stem, "used": time.time(), "size_mm": size})
    write_json(LIBRARY, lib[-40:])


# ------------------------------------------------------------------ geometry helpers

def geom_to_json(g, tol=0.05):
    """shapely (Multi)Polygon -> [{"o": [[x,y],...], "h": [[[x,y],...], ...]}, ...]"""
    if g is None or g.is_empty:
        return []
    g = g.simplify(tol, preserve_topology=True)
    polys = list(g.geoms) if hasattr(g, "geoms") else [g]
    out = []
    for p in polys:
        if p.geom_type != "Polygon" or p.area <= 0:
            continue
        out.append({"o": np.round(np.asarray(p.exterior.coords), 3).tolist(),
                    "h": [np.round(np.asarray(r.coords), 3).tolist() for r in p.interiors]})
    return out


def asset_path(asset_id: str) -> Path:
    hits = [p for p in ASSETS.glob(asset_id + ".*") if not p.name.endswith(".tmp")]
    if not hits:
        raise ValueError(f"design file {asset_id} is missing - add it again")
    return hits[0]


def mesh_design(asset_id: str) -> dict:
    if asset_id not in MESH_CACHE:
        MESH_CACHE[asset_id] = se.design_from_mesh(eng(), str(asset_path(asset_id)), REF_W)
    return MESH_CACHE[asset_id]


def svg_frame(svg: str):
    import io
    import svgelements as sve
    doc = sve.SVG.parse(io.StringIO(svg), reify=True)
    vb = doc.viewbox
    vw = float(doc.width) if doc.width else (float(vb.width) if vb is not None and vb.width else 100.0)
    vh = float(doc.height) if doc.height else (float(vb.height) if vb is not None and vb.height else 100.0)
    return vw, vh


def paint_geometry(dec: dict):
    """Paint strokes (pencil / brush / eraser) -> [(color, geometry)] in the decal's own units (scale 1)."""
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union
    per: dict[str, object] = {}
    order: list[str] = []
    for st in dec.get("strokes", []):
        pts = [tuple(p) for p in st.get("pts", [])]
        if not pts:
            continue
        w = max(0.2, float(st.get("w", 1.0)))
        g = (Point(pts[0]) if len(pts) == 1 else LineString(pts)).buffer(w / 2, resolution=12)
        if st.get("erase"):
            for c in order:
                per[c] = per[c].difference(g)
            continue
        c = st.get("c", "#FFFFFF").upper()
        for c2 in order:  # newer paint covers older paint
            if c2 != c:
                per[c2] = per[c2].difference(g)
        per[c] = unary_union([per[c], g]) if c in per else g
        if c not in order:
            order.append(c)
    return [(c, per[c]) for c in order if not per[c].is_empty]


def source_layers(dec: dict, width_mm: float):
    key = json.dumps([dec["kind"], dec.get("asset"), dec.get("params", {}), dec.get("color_mode", "match"),
                      dec.get("strokes"), dec.get("base_w"), dec.get("base_h"), round(float(width_mm), 3),
                      eng().load_slots()], sort_keys=True)
    return _memo(SRC_CACHE, key, lambda: _source_layers(dec, width_mm))


def _source_layers(dec: dict, width_mm: float):
    """Layers for a decal at a frame width, centered on 0,0 -> (layers, frame_w, frame_h).
    color_mode: 'match' = snap file colors to the loaded filaments, 'keep' = keep the file's colors
    (must be repainted before export), 'one' = everything in params.color."""
    from shapely import affinity
    m = eng()
    kind, prm = dec["kind"], dec.get("params", {})
    mode = dec.get("color_mode", "match")
    snap = mode != "keep"
    if kind == "svg":
        svg = asset_path(dec["asset"]).read_text(encoding="utf-8", errors="replace")
        vw, vh = svg_frame(svg)
        layers, fw, fh = m.svg_layers(svg, width_mm, snap=snap), width_mm, width_mm * vh / vw
    elif kind == "image":  # legacy: traced on the fly
        p = asset_path(dec["asset"])
        _, layers, fw, fh = se.trace_image(m, str(p), prm.get("colors", 1), prm.get("remove_bg", True),
                                           prm.get("threshold", 128), prm.get("invert", False),
                                           prm.get("smooth", 0) or 0, width_mm, prm.get("color"), snap)
    elif kind == "text":
        base = m.text_layers(prm.get("text", "TEXT") or "TEXT", 10.0, prm.get("color", "#FFFFFF"),
                             prm.get("font", "arialbd.ttf"))
        b = np.array([g.bounds for _, g in base])
        bw, bh = b[:, 2].max() - b[:, 0].min(), b[:, 3].max() - b[:, 1].min()
        sc = width_mm / bw
        layers, fw, fh = [(m.slot_color(m.slot_index(c)), affinity.scale(g, sc, sc, origin=(0, 0))) for c, g in base], width_mm, bh * sc
    elif kind == "mesh":
        md = mesh_design(dec["asset"])
        sc = width_mm / md["frame_w"]
        if md.get("colored") and mode != "one":
            layers = [((m.slot_color(m.slot_index(c)) if snap else c), affinity.scale(g, sc, sc, origin=(0, 0)))
                      for c, g in md["layers"]]
        else:
            col = m.slot_color(m.slot_index(prm.get("color", "#FFFFFF")))
            layers = [(col, affinity.scale(g, sc, sc, origin=(0, 0))) for _, g in md["layers"]]
        fw, fh = width_mm, md["frame_h"] * sc
    elif kind == "paint":
        base = paint_geometry(dec)
        bw = max(1e-3, float(dec.get("base_w") or 1.0))
        sc = width_mm / bw
        layers = [(c, affinity.scale(g, sc, sc, origin=(0, 0))) for c, g in base]
        bh = float(dec.get("base_h") or bw)
        fw, fh = width_mm, bh * sc
    else:
        raise ValueError(f"unknown design kind {kind}")
    if mode == "one" and kind in ("svg", "image", "mesh") and layers:
        from shapely.ops import unary_union
        layers = [(m.slot_color(m.slot_index(prm.get("color", "#FFFFFF"))), unary_union([g for _, g in layers]))]
    return layers, fw, fh


def recolor(layers, dec):
    """Apply the decal's color overrides {original color: slot color} and merge equal colors."""
    from shapely.ops import unary_union
    m = eng()
    cmap = {k.upper(): v for k, v in (dec.get("colors") or {}).items()}
    merged: dict[str, list] = {}
    order: list[str] = []
    keep = dec.get("color_mode") == "keep"
    for c, g in layers:
        o = cmap.get(c.upper())
        c2 = m.slot_color(m.slot_index(o)) if o else (c.upper() if keep else m.slot_color(m.slot_index(c)))
        if c2 not in merged:
            merged[c2] = []
            order.append(c2)
        merged[c2].append(g)
    return [(c, unary_union(merged[c])) for c in order]


def apply_fills(layers, dec, width_mm: float):
    """Bucket fills: each {x, y, c} (decal-local point / width) recolors the separate shape under it."""
    fills = dec.get("fills") or []
    if not fills:
        return layers
    from shapely.geometry import Point
    from shapely.ops import unary_union
    m = eng()
    polys = []
    for c, g in layers:
        for p in (g.geoms if hasattr(g, "geoms") else [g]):
            if p.geom_type == "Polygon" and not p.is_empty:
                polys.append([c, p])
    for f in fills:
        pt = Point(float(f["x"]) * width_mm, float(f["y"]) * width_mm)
        for item in reversed(polys):
            if item[1].contains(pt):
                item[0] = m.slot_color(m.slot_index(f["c"]))
                break
    merged: dict[str, list] = {}
    for c, p in polys:
        merged.setdefault(c, []).append(p)
    return [(c, unary_union(ps)) for c, ps in merged.items()]


def unassigned_colors(layers) -> list[str]:
    slots = {c.upper() for _, c in eng().load_slots()}
    return sorted({c.upper() for c, _ in layers if c.upper() not in slots})


def place_layers(layers, dec):
    from shapely import affinity
    out = []
    for c, g in layers:
        if dec.get("mirror"):
            g = affinity.scale(g, -1, 1, origin=(0, 0))
        g = affinity.rotate(g, float(dec.get("rot", 0)), origin=(0, 0))
        out.append((c, affinity.translate(g, float(dec["u"]), float(dec["v"]))))
    return out


def holes_raw(view: str):
    from shapely.ops import unary_union
    hs = se.hole_list(eng(), view)   # fine grid + smoothed outlines
    return unary_union(hs) if hs else None


def rims(view: str, st: dict | None = None):
    try:
        ov = [o for o in ((st or {}).get("rim_overrides") or []) if o.get("view", "top") == view]
        return se.rim_zones(eng(), view, overrides=ov)
    except Exception as e:
        log.warning("rim detection failed: %s", e)
        return None


def rim_holes(view: str, st: dict | None = None):
    """The holes that have a raised rim around them."""
    from shapely.ops import unary_union
    h, r = holes_raw(view), rims(view, st)
    if h is None or r is None:
        return None
    hs = [p for p in (h.geoms if hasattr(h, "geoms") else [h]) if p.buffer(1.5).intersects(r)]
    return unary_union(hs) if hs else None


def hole_rim_flags(view: str, st: dict):
    """[{"o": outline, "rim": bool}] per hole - which holes currently have a rim."""
    r = rims(view, st)
    return [{"o": np.round(np.asarray(h.exterior.coords), 2).tolist(), "rim": bool(r is not None and h.buffer(1.5).intersects(r))}
            for h in se.hole_list(eng(), view)]


WALL_MM = 0.8  # thickness of the colored sleeve inside a rim's hole (2 perimeters with a 0.4 mm nozzle)


def walls_on(st: dict) -> bool:
    return bool(st.get("hole_walls")) or st.get("rim_mode") == "inside"


def rims_outlined(st: dict) -> bool:
    return st.get("rim_mode", "around") == "around"


def exclusion(view: str, st: dict):
    """Area a design must stay out of: holes (+ their raised rims when going around them) + gap.
    'inside' mode: rim holes get no gap, so the color meets the colored inside wall."""
    from shapely.ops import unary_union
    ovkey = json.dumps(st.get("rim_overrides") or [], sort_keys=True)
    key = (view, float(st["clearance"]), rims_outlined(st), walls_on(st), ovkey)
    if key not in EXCL_CACHE:
        h = holes_raw(view)
        gap = max(0.0, float(st["clearance"]))
        r = rims(view, st) if rims_outlined(st) else None
        parts = []
        if walls_on(st):
            if h is not None:
                parts.append(h)   # clean stop right at the hole edge: the color continues down the wall
            if r is not None:
                parts.append(unary_union([r, rim_holes(view, st)]).buffer(gap, join_style=1))
        else:
            parts = [g.buffer(gap, join_style=1) for g in [h, r] if g is not None]
        EXCL_CACHE[key] = unary_union(parts) if parts else None
    return EXCL_CACHE[key]


def wall_layers(layers, view: str, st: dict):
    from shapely.ops import unary_union
    """'Color on and in holes': where a design reaches a hole, a solid band of its color runs straight down the
    hole's wall (WALL_MM thick, full shell thickness) - clean vertical color instead of jagged projected color."""
    if not walls_on(st):
        return []
    rh = holes_raw(view)
    if rh is None:
        return []
    if rims_outlined(st):   # holes whose rims are left as a blank outline don't get colored walls
        rimmed = rim_holes(view, st)
        if rimmed is not None:
            rh = rh.difference(rimmed.buffer(0.05))
            if rh.is_empty:
                return []
    key = ("wallring", view, rh.wkb_hex[:64], round(rh.area, 2))
    ring = EXCL_CACHE.get(key)
    if ring is None:
        from shapely.ops import unary_union
        bands = []
        # The wall runs between these two outlines. Traced outlines come out ~0.1-0.3 mm too big (edge pixels),
        # so the band also reaches 0.45 mm inside them - it only keeps real shell material, so nothing is added
        # inside the hole, but the actual wall surface is always covered.
        for narrow, wide in se.holes_through(eng(), view):
            if not narrow.buffer(0.05).intersects(rh):
                continue
            bands.append(wide.buffer(WALL_MM, join_style=1).difference(narrow.buffer(-0.45, join_style=1)))
        ring = unary_union(bands) if bands else rh.buffer(WALL_MM, join_style=1).difference(rh.buffer(-0.45, join_style=1))
        steep = se.steep_wall_zone(eng(), view, rh)   # rounded lips / sloped walls into the hole
        if steep is not None:
            ring = unary_union([ring, steep.intersection(rh.buffer(4.0))])
        ring = ring.buffer(0.15, join_style=1).buffer(-0.15, join_style=1)
        EXCL_CACHE[key] = ring
    out = []
    inside = rh.buffer(0.01)
    for c, g in layers:
        # the design stops at the traced outline: let it reach the inner part of the band (inside the outline) too
        reach = unary_union([g.buffer(0.05), g.buffer(0.6, join_style=1).intersection(inside)])
        w = reach.intersection(ring)
        if not w.is_empty and w.area > 0.3:
            out.append((c, w))
    return out


def colored_style(dec) -> bool:
    return dec.get("style", "inlay") == "inlay" or (dec.get("style") == "engrave" and dec.get("fill", True))


def clean(g):
    from shapely.ops import unary_union
    r = eng().MIN_FEATURE / 2
    g = g.buffer(-r, join_style=2).buffer(r, join_style=2)
    if g.is_empty:
        return g
    polys = list(g.geoms) if hasattr(g, "geoms") else [g]
    return unary_union([p for p in polys if p.area > 0.4])


def _geom_key(dec, st):
    return json.dumps([{k: v for k, v in dec.items() if k not in ("id", "name", "hidden", "depth", "floor", "relief", "width0", "locked")},
                       st.get("hole_mode"), st.get("clearance"), st.get("rim_mode"), st.get("hole_walls"),
                       st.get("rim_overrides"), eng().load_slots()], sort_keys=True, default=str)


def decal_geometry(dec, st):
    return _memo(GEOM_CACHE, _geom_key(dec, st), lambda: _decal_geometry(dec, st))


def decal_walls(dec, st, layers):
    return _memo(WALL_CACHE, _geom_key(dec, st), lambda: wall_layers(layers, dec["view"], st))


def _decal_geometry(dec, st):
    """Final placed layers with hole handling applied -> (layers, overlap_mm2)."""
    layers, _, _ = source_layers(dec, float(dec["width"]))
    layers = place_layers(apply_fills(recolor(layers, dec), dec, float(dec["width"])), dec)
    ex = exclusion(dec["view"], st)
    overlap = 0.0
    if ex is not None:
        overlap = sum(g.intersection(ex).area for _, g in layers)
        if st["hole_mode"] == "cut":
            layers = [(c, clean(g.difference(ex))) for c, g in layers]
            layers = [(c, g) for c, g in layers if not g.is_empty]
    if dec.get("style", "inlay") in ("inlay", "engrave"):  # no color slivers on steep walls
        zone = se.colorable_zone(eng(), dec["view"])
        if zone is not None:
            layers = [(c, clean(g.intersection(zone))) for c, g in layers]
            layers = [(c, g) for c, g in layers if not g.is_empty]
    if dec.get("style") == "raised":  # raised plastic only where the surface can carry it
        zone = se.raisable_zone(eng(), dec["view"])
        if zone is not None:
            layers = [(c, clean(g.intersection(zone))) for c, g in layers]
            layers = [(c, g) for c, g in layers if not g.is_empty]
    return layers, overlap


def prepare_designs(proj: dict, st: dict, strict: bool = False) -> list[str]:
    """Load the project's designs into the engine. Returns notes for the user.
    When nothing changed since the last call, the engine keeps its built parts (Real 3D -> Export is instant)."""
    m = eng()
    m.need_model()
    base_color = proj.get("base_color") or m.load_slots()[-1][1]
    notes, adds, sig = [], [], hashlib.sha1()
    sig.update(json.dumps([STATE.get("model_path"), proj.get("orient"), base_color, m.load_slots()], default=str).encode())
    for dec in proj.get("decals", []):
        if dec.get("hidden"):
            continue
        layers, ov = decal_geometry(dec, st)
        label = dec.get("name") or dec["kind"]
        bad = unassigned_colors(layers)
        if bad:
            if strict:
                raise ValueError(f'"{label}" still has colors that aren\'t loaded filaments ({", ".join(bad)}). '
                                 "Repaint them with the bucket, pick a slot under Colors, or switch it to 'Match my filaments'.")
            layers = [(m.slot_color(m.slot_index(c)), g) for c, g in layers]
            notes.append(f"{label}: colors {', '.join(bad)} need repainting (shown as nearest filament)")
        walls = decal_walls(dec, st, layers) if colored_style(dec) else []
        if ov > 0.05:
            notes.append(f"{label}: {ov:.1f} mm² over holes" + (" was left blank" if st["hole_mode"] == "cut" else " (warn mode - kept)"))
        if not layers:
            notes.append(f"{label}: nothing left to print (all over holes or too thin) - skipped")
            continue
        style = dec.get("style", "inlay")
        depth = float(dec.get("depth", st["default_depth"]))
        relief = None
        if dec["kind"] == "mesh" and style == "raised" and dec.get("relief", True):
            md = mesh_design(dec["asset"])
            k = float(dec["width"]) / md["frame_w"]
            relief = {"img": md["relief"], "fw": md["frame_w"] * k, "fh": md["frame_h"] * k,
                      "u": float(dec["u"]), "v": float(dec["v"]),
                      "rot": float(dec.get("rot", 0)), "mirror": bool(dec.get("mirror"))}
        ck = hashlib.sha1(json.dumps([dec["kind"], dec["view"], style, depth, bool(dec.get("fill", True)), float(dec.get("floor", 0.6)),
                                      _geom_key(dec, st), bool(relief), bad]).encode()).hexdigest()
        adds.append((dec["kind"], label, dec["view"], layers, style, depth, bool(dec.get("fill", True)),
                     float(dec.get("floor", 0.6)), walls, relief, ck))
        sig.update(ck.encode())
    key = sig.hexdigest()
    if STATE.get("prep_key") == key and m.S.get("studio_key") == key:
        return notes
    m.clear_designs()
    m.set_base_color(base_color)
    for kind, label, view, layers, style, depth, fill, floor, walls, relief, ck in adds:
        m._add_design(kind, label, view, layers, style, depth, fill, floor)
        m.S["designs"][-1]["ckey"] = ck
        if relief:
            m.S["designs"][-1]["relief"] = relief
        if walls:
            m._add_design(kind, label + " (hole walls)", view, walls, "through", 1.0)
            m.S["designs"][-1]["ckey"] = ck + "w"
    STATE["prep_key"] = key
    m.S["studio_key"] = key
    return notes


def reset_caches():
    EXCL_CACHE.clear()
    GEOM_CACHE.clear()
    WALL_CACHE.clear()
    STATE.pop("prep_key", None)
    try:
        eng().S.pop("pcache", None)
    except Exception:
        pass


# ------------------------------------------------------------------ API

def api_state(_q, _b):
    m = eng()
    mp = STATE.get("model_path")
    return {"version": VERSION, "slots": m.load_slots(), "model": mp, "project": load_project(mp),
            "settings": {**settings(), "printer": m.load_printer()}, "library": library(), "recent": recent_projects(),
            "downloads": str(Path.home() / "Downloads"), "slot_file": str(m.CONFIG_FILE)}


def _open_model(path: str):
    m = eng()
    r = m.load_model(path)
    reset_caches()
    proj = load_project(r["loaded"])
    for axis, deg in proj.get("orient", []):
        se.rotate_model(m, axis, deg)
    touch_library(r["loaded"], r)
    st = settings()
    st["last_model"] = r["loaded"]
    write_json(SETTINGS, st)
    r["project"] = proj
    r["face_view"] = se.best_face_view(m)
    r["bodies"] = [{**b, "size_mm": [round(float(x), 1) for x in eng().S["bodies"][i].extents]} for i, b in enumerate(r["bodies"])]
    return r


def api_load_model(_q, b):
    with LOCK:
        return _open_model(b["path"])


def api_upload_model(q, raw):
    name = Path(q.get("name", ["model.3mf"])[0]).name
    p = MODELS / name
    if p.exists() and p.read_bytes() != raw:
        p = MODELS / f"{p.stem}_{hashlib.sha1(raw).hexdigest()[:6]}{p.suffix}"
    p.write_bytes(raw)
    return api_load_model({}, {"path": str(p)})


def api_library_remove(_q, b):
    lib = [e for e in read_json(LIBRARY, []) if e["path"].lower() != b["path"].lower()]
    write_json(LIBRARY, lib)
    return {"library": library()}


def api_rotate(_q, b):
    with LOCK:
        m = eng()
        m.need_model()
        proj = load_project(STATE.get("model_path"))
        if b.get("reset"):
            r = m.load_model(STATE["model_path"])
            proj["orient"] = []
        elif b.get("auto"):
            face = se.best_face_view(m)
            ops = {"top": [], "bottom": [["x", 180]], "front": [["x", -90]], "back": [["x", 90]],
                   "left": [["y", 90]], "right": [["y", -90]]}[face]
            for axis, deg in ops:
                se.rotate_model(m, axis, deg)
            proj["orient"] = proj.get("orient", []) + ops
        else:
            se.rotate_model(m, b["axis"], float(b["deg"]))
            proj["orient"] = proj.get("orient", []) + [[b["axis"], float(b["deg"])]]
        reset_caches()
        save_project(proj)
        return {"orient": proj["orient"], "face_view": se.best_face_view(m),
                "size_mm": [round(float(x), 1) for x in m.S["bodies"][0].extents]}


def api_mesh(_q, _b):
    with LOCK:
        m = eng()
        m.need_model()
        v = np.vstack([np.asarray(bd.vertices, np.float32) for bd in STATE["bodies"]])
        fs, off = [], 0
        for bd in STATE["bodies"]:
            fs.append(np.asarray(bd.faces, np.uint32) + off)
            off += len(bd.vertices)
        f = np.vstack(fs)
        return ("bin", struct.pack("<II", len(v), len(f)) + v.tobytes() + f.tobytes())


def api_view_info(q, _b):
    with LOCK:
        m = eng()
        m.need_model()
        view = q.get("view", ["top"])[0]
        st = settings()
        for k in ("clearance", "rim_mode", "hole_walls", "hole_mode"):
            if k in q:
                st[k] = float(q[k][0]) if k == "clearance" else (q[k][0] == "1" if k == "hole_walls" else q[k][0])
        if "ov" in q:
            try:
                st["rim_overrides"] = json.loads(q["ov"][0])
            except Exception:
                pass
        D, U, V = m.frame(view)
        pts = m.all_verts()
        pu, pv = pts @ U, pts @ V
        return {"view": view, "D": D.tolist(), "U": U.tolist(), "V": V.tolist(),
                "bounds": [float(pu.min()) - 3, float(pv.min()) - 3, float(pu.max()) + 3, float(pv.max()) + 3],
                "holes": geom_to_json(holes_raw(view), 0.1), "rims": geom_to_json(rims(view, st), 0.1),
                "hole_rims": hole_rim_flags(view, st),
                "exclusion": geom_to_json(exclusion(view, st), 0.1)}


IMG_EXT = ("png", "jpg", "jpeg", "webp", "bmp", "gif")
MESH_EXT = ("stl", "obj", "3mf", "ply", "glb", "gltf")


def api_asset(q, raw):
    name = Path(q.get("name", ["file"])[0]).name
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ("svg",) + IMG_EXT + MESH_EXT:
        raise ValueError("Use an SVG, PNG, JPG, WEBP, BMP, GIF, STL, OBJ or 3MF file.")
    aid = hashlib.sha1(raw).hexdigest()[:16]
    p = ASSETS / f"{aid}.{ext}"
    if not p.exists():
        p.write_bytes(raw)
    kind = "svg" if ext == "svg" else ("image" if ext in IMG_EXT else "mesh")
    info = {"asset": aid, "name": name, "kind": kind, "url": f"/assets/{aid}"}
    with LOCK:
        if kind == "mesh":
            md = mesh_design(aid)
            info.update(thickness_mm=round(md["thickness_mm"], 2), aspect=md["aspect"],
                        file_colors=[c for c, _ in md["layers"]] if md.get("colored") else [],
                        preview=se.geom_layers_to_svg(md["layers"] if md.get("colored") else [("#DDDDDD", g) for _, g in md["layers"]],
                                                      md["frame_w"], md["frame_h"]))
        elif kind == "svg":
            try:
                info["file_colors"] = [c for c, _ in eng().svg_layers(p.read_text(encoding="utf-8", errors="replace"), REF_W, snap=False)]
            except Exception as e:
                raise ValueError(f"Couldn't read that SVG: {e}")
        elif kind == "image":
            from PIL import Image
            with Image.open(p) as im:
                info["size"] = im.size
            try:
                info["detected"] = se.detect_image_colors(eng(), str(p))
            except Exception as e:
                log.warning("color detection failed: %s", e)
                info["detected"] = {"count": 1, "colors": []}
    return info


def api_trace(_q, b):
    """Image -> SVG preview with the given tracing settings (and optionally save it as a design file)."""
    prm = b.get("params", {})
    with LOCK:
        m = eng()
        svg, layers, fw, fh = se.trace_image(m, str(asset_path(b["asset"])), int(prm.get("colors", 1)),
                                             bool(prm.get("remove_bg", True)), int(prm.get("threshold", 128)),
                                             bool(prm.get("invert", False)), float(prm.get("smooth", 0) or 0),
                                             REF_W, prm.get("color"), prm.get("mode", "match") != "keep")
    out = {"svg": svg, "colors": [c for c, _ in layers], "frame": [fw, fh]}
    if b.get("save"):
        raw = svg.encode()
        aid = hashlib.sha1(raw).hexdigest()[:16]
        (ASSETS / f"{aid}.svg").write_bytes(raw)
        out["asset"] = aid
    return out


def api_save_svg(_q, b):
    """Write a design's SVG to the chosen path (or Downloads)."""
    src = asset_path(b["asset"])
    if b.get("path"):
        dst = Path(b["path"])
    else:
        name = "".join(ch for ch in (b.get("name") or "design") if ch.isalnum() or ch in " ._-").strip() or "design"
        dst = Path.home() / "Downloads" / (Path(name).stem + ".svg")
    if dst.suffix.lower() != ".svg":
        dst = dst.with_suffix(".svg")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    return {"saved": str(dst)}


WINDOW = None  # the native app window (pywebview), when running as an app


def _win_file_dialog(title: str, default: Path, ext: str, desc: str, save: bool = True):
    """Classic Windows 'Save As' / 'Open' dialog via comdlg32 (no extra packages)."""
    import ctypes
    from ctypes import wintypes

    class OFN(ctypes.Structure):
        _fields_ = [("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND), ("hInstance", wintypes.HINSTANCE),
                    ("lpstrFilter", wintypes.LPCWSTR), ("lpstrCustomFilter", wintypes.LPWSTR), ("nMaxCustFilter", wintypes.DWORD),
                    ("nFilterIndex", wintypes.DWORD), ("lpstrFile", wintypes.LPWSTR), ("nMaxFile", wintypes.DWORD),
                    ("lpstrFileTitle", wintypes.LPWSTR), ("nMaxFileTitle", wintypes.DWORD), ("lpstrInitialDir", wintypes.LPCWSTR),
                    ("lpstrTitle", wintypes.LPCWSTR), ("Flags", wintypes.DWORD), ("nFileOffset", wintypes.WORD),
                    ("nFileExtension", wintypes.WORD), ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM),
                    ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", wintypes.LPCWSTR), ("pvReserved", ctypes.c_void_p),
                    ("dwReserved", wintypes.DWORD), ("FlagsEx", wintypes.DWORD)]
    ctypes.windll.ole32.CoInitializeEx(None, 2)
    buf = ctypes.create_unicode_buffer(default.name if save else "", 1024)
    flt = ctypes.create_unicode_buffer(f"{desc} (*.{ext})\0*.{ext}\0All files (*.*)\0*.*\0\0")
    ofn = OFN()
    ofn.lStructSize = ctypes.sizeof(OFN)
    ofn.hwndOwner = ctypes.windll.user32.GetForegroundWindow()
    ofn.lpstrFilter = ctypes.cast(flt, wintypes.LPCWSTR)
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = 1024
    ofn.lpstrInitialDir = str(default.parent if save else default)
    ofn.lpstrTitle = title
    ofn.lpstrDefExt = ext
    if save:
        ofn.Flags = 0x2 | 0x800 | 0x80000 | 0x8  # OVERWRITEPROMPT | PATHMUSTEXIST | EXPLORER | NOCHANGEDIR
        ok = ctypes.windll.comdlg32.GetSaveFileNameW(ctypes.byref(ofn))
    else:
        ofn.Flags = 0x1000 | 0x800 | 0x80000 | 0x8  # FILEMUSTEXIST | PATHMUSTEXIST | EXPLORER | NOCHANGEDIR
        ok = ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn))
    return buf.value if ok else None


def projects_dir() -> Path:
    """Default folder for project files: Documents\\Shell Studio."""
    docs = Path.home() / "Documents"
    return (docs if docs.is_dir() else Path.home()) / "Shell Studio"


def api_save_dialog(_q, b):
    """Ask where to save (native File Explorer 'Save As'). -> {path} | {cancelled} | {unsupported, suggest}"""
    kind = b.get("kind", "3mf")
    ext, desc, title = {"3mf": ("3mf", "3MF project", "Export 3MF"), "svg": ("svg", "SVG image", "Save SVG"),
                        PROJ_EXT: (PROJ_EXT, "Shell Studio project", "Save project")}[kind]
    name = Path(b.get("name") or f"design.{ext}").name
    last = Path(b["last"]) if b.get("last") else None
    folder = last.parent if last and last.parent.is_dir() else None
    if folder is None and STATE.get("model_path") and kind == "3mf":
        folder = Path(STATE["model_path"]).parent
        if MODELS in folder.parents or folder == MODELS:  # imported copies live in app data: default to Downloads
            folder = None
    if folder is None and kind == PROJ_EXT:
        folder = projects_dir()
        folder.mkdir(parents=True, exist_ok=True)
    folder = folder or (Path.home() / "Downloads")
    default = folder / name
    try:
        if WINDOW is not None:
            import webview
            mode = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG
            r = WINDOW.create_file_dialog(mode, directory=str(folder), save_filename=name,
                                          file_types=(f"{desc} (*.{ext})", "All files (*.*)"))
            if not r:
                return {"cancelled": True}
            p = r if isinstance(r, str) else r[0]
        elif os.name == "nt":
            p = _win_file_dialog(title, default, ext, desc, save=True)
            if not p:
                return {"cancelled": True}
        else:
            return {"unsupported": True, "suggest": str(default)}
    except Exception as e:
        log.warning("save dialog failed: %s", e)
        return {"unsupported": True, "suggest": str(default)}
    p = Path(p)
    if p.suffix.lower() != "." + ext:
        p = p.with_suffix("." + ext)
    return {"path": str(p)}


# ------------------------------------------------------------------ project files (.shellproj)

def recent_projects() -> list:
    return [e for e in read_json(RECENT, []) if Path(e.get("path", "")).is_file()]


def touch_recent(path: str, name: str, thumb: str | None = None):
    lst = read_json(RECENT, [])
    old = next((e for e in lst if e.get("path", "").lower() == path.lower()), {})
    lst = [e for e in lst if e.get("path", "").lower() != path.lower()]
    lst.insert(0, {"path": path, "name": name, "when": time.time(), "thumb": thumb or old.get("thumb")})
    write_json(RECENT, lst[:12])


def _set_title(name: str | None):
    if WINDOW is not None:
        try:
            WINDOW.set_title(f"{name} - {APP}" if name else APP)
        except Exception:
            pass


def _data_url_bytes(u: str | None) -> bytes | None:
    import base64
    if not u or "," not in u:
        return None
    try:
        return base64.b64decode(u.split(",", 1)[1])
    except Exception:
        return None


def api_project_save(_q, b):
    """Write everything needed to resume into one .shellproj file: the shell model, every design file,
    the designs and their colors, hole/print settings and the filament slots."""
    import zipfile
    proj, path = dict(b["project"]), Path(b["path"])
    mp = STATE.get("model_path") or proj.get("model_path")
    if not mp or not Path(mp).is_file():
        raise ValueError("Import a shell first - a project needs a shell to decorate.")
    if path.suffix.lower() != "." + PROJ_EXT:
        path = path.with_suffix("." + PROJ_EXT)
    path.parent.mkdir(parents=True, exist_ok=True)
    m = eng()
    st = {**settings(), **(b.get("settings") or {})}
    model = Path(mp)
    body = {k: v for k, v in proj.items() if k not in ("model_path", "project_file", "dirty")}
    manifest = {"format": "shell-studio-project", "format_version": 1, "app_version": VERSION,
                "saved": time.strftime("%Y-%m-%d %H:%M:%S"), "name": path.stem,
                "model": {"file": "model/" + model.name, "original_path": str(model)},
                "project": body, "settings": {k: st[k] for k in PROJECT_SETTINGS if k in st},
                "slots": m.load_slots(), "printer": m.load_printer(), "assets": []}
    missing = []
    tmp = path.with_name(path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(model, "model/" + model.name)
        for aid in sorted({d["asset"] for d in body.get("decals", []) if d.get("asset")}):
            try:
                ap = asset_path(aid)
            except ValueError:
                missing.append(aid)
                continue
            z.write(ap, "assets/" + ap.name)
            manifest["assets"].append(ap.name)
        prev = _data_url_bytes(b.get("thumb"))
        if prev:
            z.writestr("preview.jpg", prev)
        z.writestr("project.json", json.dumps(manifest, indent=1))
    os.replace(tmp, path)
    touch_recent(str(path), path.stem, b.get("thumb_small"))
    _set_title(path.stem)
    log.info("saved project %s (%d designs)", path, len(body.get("decals", [])))
    return {"path": str(path), "name": path.stem, "recent": recent_projects(),
            "warnings": [f"{len(missing)} design file(s) were missing and couldn't be included."] if missing else []}


def _open_project_file(path: Path) -> dict:
    """Unpack a .shellproj into the app's data folder and load it."""
    import zipfile
    if not path.is_file():
        raise ValueError(f"Project not found: {path}")
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError(f"{path.name} isn't a Shell Studio project file.")
    with z:
        try:
            man = json.loads(z.read("project.json"))
        except KeyError:
            raise ValueError(f"{path.name} isn't a Shell Studio project file.")
        if man.get("format") != "shell-studio-project":
            raise ValueError(f"{path.name} isn't a Shell Studio project file.")
        names = set(z.namelist())
        mfile = man["model"]["file"]
        if mfile not in names:
            raise ValueError("The project file is damaged: its shell model is missing.")
        raw = z.read(mfile)
        mdir = MODELS / "projects" / hashlib.sha1(raw).hexdigest()[:12]
        mdir.mkdir(parents=True, exist_ok=True)
        model = mdir / Path(mfile).name
        if not model.is_file() or model.stat().st_size != len(raw):
            model.write_bytes(raw)
        for n in names:
            if n.startswith("assets/") and not n.endswith("/"):
                dst = ASSETS / Path(n).name
                if not dst.is_file():
                    dst.write_bytes(z.read(n))
        thumb = None
        if "preview.jpg" in names:   # small picture for the recent-projects list
            try:
                import base64
                from PIL import Image
                im = Image.open(io.BytesIO(z.read("preview.jpg"))).convert("RGB")
                im.thumbnail((160, 160))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=75)
                thumb = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
            except Exception:
                pass
    proj = {**man.get("project", {}), "model_path": str(model), "project_file": str(path), "dirty": False}
    save_project(proj)                        # first, so the saved orientation is applied when the shell loads
    if man.get("settings"):
        write_json(SETTINGS, {**settings(), **{k: v for k, v in man["settings"].items() if k in PROJECT_SETTINGS}})
    SHAPE_CACHE.clear()
    MESH_CACHE.clear()
    r = _open_model(str(model))
    r.update({"project_file": str(path), "name": path.stem, "project_slots": man.get("slots"),
              "project_printer": man.get("printer"), "settings": {**settings(), "printer": eng().load_printer()},
              "saved": man.get("saved"), "app_version": man.get("app_version")})
    touch_recent(str(path), path.stem, thumb)
    _set_title(path.stem)
    log.info("opened project %s", path)
    return r


def api_project_open(_q, b):
    with LOCK:
        r = _open_project_file(Path(b["path"]))
    r["recent"] = recent_projects()
    return r


def api_project_upload(q, raw):
    """Open a project picked in the browser (no native dialog): keep a copy, but don't save over it."""
    name = Path(q.get("name", ["project." + PROJ_EXT])[0]).name
    d = DATA / "opened_projects"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(raw)
    r = api_project_open({}, {"path": str(p)})
    r["project_file"] = None            # Save asks where to put it
    return r


def api_project_dialog(_q, b):
    """Native 'Open project' dialog. -> {path} | {cancelled} | {unsupported}"""
    folder = projects_dir()
    last = Path(b["last"]) if b.get("last") else None
    if last and last.parent.is_dir():
        folder = last.parent
    try:
        if WINDOW is not None:
            import webview
            mode = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or webview.OPEN_DIALOG
            r = WINDOW.create_file_dialog(mode, directory=str(folder if folder.is_dir() else Path.home()),
                                          file_types=(f"Shell Studio project (*.{PROJ_EXT})", "All files (*.*)"))
            if not r:
                return {"cancelled": True}
            return {"path": r if isinstance(r, str) else r[0]}
        if os.name == "nt":
            p = _win_file_dialog("Open project", folder if folder.is_dir() else Path.home(), PROJ_EXT,
                                 "Shell Studio project", save=False)
            return {"path": p} if p else {"cancelled": True}
    except Exception as e:
        log.warning("open dialog failed: %s", e)
    return {"unsupported": True}


def api_recent_remove(_q, b):
    write_json(RECENT, [e for e in read_json(RECENT, []) if e.get("path", "").lower() != b["path"].lower()])
    return {"recent": recent_projects()}


INBOX: list = []   # projects another launch asked this window to open (double-clicked .shellproj files)


def api_inbox(_q, b):
    if b is not None and b.get("open"):        # POST from a second launch
        INBOX.append(b["open"])
        if WINDOW is not None:
            try:
                WINDOW.restore()
                WINDOW.on_top = True
                WINDOW.on_top = False
            except Exception:
                pass
        return {"ok": True}
    return {"open": INBOX.pop(0) if INBOX else None}


def api_shapes(_q, b):
    """Shapes of a decal at the reference width, for the browser preview."""
    dec = b["decal"]
    key = json.dumps([dec["kind"], dec.get("asset"), dec.get("params", {}), dec.get("color_mode", "match"),
                      dec.get("strokes"), dec.get("base_w"), dec.get("base_h"), eng().load_slots()], sort_keys=True)
    with LOCK:
        if key not in SHAPE_CACHE:
            layers, fw, fh = source_layers(dec, REF_W)
            SHAPE_CACHE[key] = {"frame": [fw, fh],
                                "layers": [{"color": c, "polys": geom_to_json(g, 0.06)} for c, g in layers]}
        return SHAPE_CACHE[key]


def api_preview_svg(_q, b):
    """SVG preview of a design file with a color mode (for the import dialog)."""
    dec = {"kind": b["kind"], "asset": b["asset"], "params": b.get("params", {}), "color_mode": b.get("mode", "match")}
    with LOCK:
        layers, fw, fh = source_layers(dec, REF_W)
    return {"svg": se.geom_layers_to_svg(layers, fw, fh), "colors": [c for c, _ in layers],
            "unassigned": unassigned_colors(layers)}


def api_split(_q, b):
    """Break a design into its separate shapes, each a design of its own (move / resize / paint alone)."""
    import uuid
    from shapely import affinity
    dec = b["decal"]
    W = float(dec["width"])
    with LOCK:
        layers, _, _ = source_layers(dec, W)
        layers = apply_fills(recolor(layers, dec), dec, W)
    parts = []
    for c, g in layers:
        for p in (g.geoms if hasattr(g, "geoms") else [g]):
            if p.geom_type == "Polygon" and p.area > 0.5:
                parts.append((c, p))
    if len(parts) < 2:
        raise ValueError("This design is already a single shape.")
    if len(parts) > 80:
        raise ValueError(f"That would make {len(parts)} pieces - too many. Split works up to 80.")
    parts.sort(key=lambda cp: (-cp[1].bounds[3], cp[1].bounds[0]))
    out = []
    a = np.radians(float(dec.get("rot", 0)))
    for i, (c, p) in enumerate(parts):
        x0, y0, x1, y1 = p.bounds
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        local = affinity.translate(p, -cx, -cy)
        pw, ph = max(x1 - x0, 0.5), max(y1 - y0, 0.5)
        svg = se.geom_layers_to_svg([(c, local)], pw, ph).encode()
        aid = hashlib.sha1(svg).hexdigest()[:16]
        (ASSETS / f"{aid}.svg").write_bytes(svg)
        mx = -cx if dec.get("mirror") else cx
        u = float(dec["u"]) + mx * np.cos(a) - cy * np.sin(a)
        v = float(dec["v"]) + mx * np.sin(a) + cy * np.cos(a)
        nd = {k: dec[k] for k in ("view", "rot", "mirror", "style", "depth", "fill", "floor") if k in dec}
        nd.update(id="d" + uuid.uuid4().hex[:7], kind="svg", asset=aid, name=f'{dec.get("name", "part")} · {i + 1}',
                  u=u, v=v, width=pw, colors={}, params={}, color_mode="keep", fills=[])
        out.append(nd)
    return {"decals": out}


def run_settings(b) -> dict:
    """App settings + this shell's rim overrides."""
    return {**settings(), **b.get("settings", {}), "rim_overrides": (b.get("project") or {}).get("rim_overrides", [])}


def api_check(_q, b):
    proj, st = b["project"], run_settings(b)
    out = {}
    with LOCK:
        eng().need_model()
        for dec in proj.get("decals", []):
            try:
                fl, ov = decal_geometry(dec, st)
                out[dec["id"]] = {"overlap_mm2": round(ov, 2)}
                if walls_on(st) and colored_style(dec) and not dec.get("hidden"):
                    out[dec["id"]]["walls"] = [{"color": c, "polys": geom_to_json(w, 0.05)} for c, w in decal_walls(dec, st, fl)]
            except Exception as e:
                out[dec["id"]] = {"error": str(e)}
    return out


def api_save(_q, b):
    if b.get("project"):
        save_project(b["project"])
    if "title" in b:
        _set_title(b["title"])
    if b.get("settings"):
        write_json(SETTINGS, {**settings(), **b["settings"]})
        if b["settings"].get("printer"):  # shared with the local agent
            eng().save_printer(b["settings"]["printer"])
    return {"ok": True}


def api_slots(_q, b):
    with LOCK:
        m = eng()
        r = m._set_slots(b["colors"], b.get("names"))
        SHAPE_CACHE.clear()
        SRC_CACHE.clear()
        reset_caches()
        return {"slots": m.load_slots(), "result": r}


def api_export(_q, b):
    proj, st = b["project"], run_settings(b)
    save_project(proj)
    with LOCK:
        m = eng()
        notes = prepare_designs(proj, st, strict=True)
        path = (proj.get("export_path") or "").strip() or None
        r = m.export_3mf(path)
        r["notes"] = notes
        return r


def api_xray(_q, b):
    """Build the real printed parts and send them as meshes (shell + each color) for the X-ray view."""
    proj, st = b["project"], run_settings(b)
    with LOCK:
        m = eng()
        notes = prepare_designs(proj, st)
        parts_per_body, warnings = m.build()
        meta, blobs = [], []
        for parts in parts_per_body:
            for name, color, mesh, kind in parts:
                v = np.asarray(mesh.vertices, np.float32)
                f = np.asarray(mesh.faces, np.uint32)
                meta.append({"name": name, "color": color, "kind": kind, "nv": len(v), "nf": len(f)})
                blobs += [v.tobytes(), f.tobytes()]
        head = json.dumps({"parts": meta, "notes": notes + list(warnings)}).encode()
        head += b" " * ((4 - len(head) % 4) % 4)
        return ("bin", struct.pack("<I", len(head)) + head + b"".join(blobs))


def api_ai_apps(_q, _b):
    return {"apps": ai_apps.detect(), "manual": ai_apps.manual_config(FROZEN, CODE)}


def api_ai_install(_q, b):
    r = ai_apps.remove(b["id"]) if b.get("remove") else ai_apps.install(b["id"], FROZEN, CODE)
    return {**r, "apps": ai_apps.detect()}


REPO_URL = "https://github.com/LibertyPrime27/shell-studio"


def api_open_url(_q, b):
    import webbrowser
    webbrowser.open({"repo": REPO_URL, "issues": REPO_URL + "/issues", "releases": REPO_URL + "/releases"}[b.get("which", "repo")])
    return {"ok": True}


def api_open_folder(_q, b):
    import subprocess
    p = Path(b["path"])
    if os.name == "nt":
        if p.is_file():
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            os.startfile(str(p if p.is_dir() else p.parent))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)] if p.exists() else ["open", str(p.parent)])
    else:
        subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])
    return {"ok": True}


ROUTES_GET = {"/api/state": api_state, "/api/mesh": api_mesh, "/api/view_info": api_view_info, "/api/ai_apps": api_ai_apps,
              "/api/inbox": api_inbox}
ROUTES_JSON = {"/api/load_model": api_load_model, "/api/shapes": api_shapes, "/api/check": api_check,
               "/api/save": api_save, "/api/slots": api_slots, "/api/export": api_export,
               "/api/open_folder": api_open_folder, "/api/xray": api_xray, "/api/trace": api_trace,
               "/api/save_svg": api_save_svg, "/api/rotate": api_rotate, "/api/library_remove": api_library_remove,
               "/api/save_dialog": api_save_dialog, "/api/preview_svg": api_preview_svg, "/api/split": api_split,
               "/api/ai_install": api_ai_install, "/api/project_save": api_project_save,
               "/api/project_open": api_project_open, "/api/project_dialog": api_project_dialog,
               "/api/recent_remove": api_recent_remove, "/api/inbox": api_inbox,
               "/api/open_url": api_open_url}
ROUTES_RAW = {"/api/asset": api_asset, "/api/upload_model": api_upload_model, "/api/project_upload": api_project_upload}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css",
        ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp", ".json": "application/json",
        ".ico": "image/x-icon"}


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _result(self, fn, q, b):
        try:
            r = fn(q, b)
            if isinstance(r, tuple) and r[0] == "bin":
                return self._send(200, r[1], "application/octet-stream")
            self._send(200, json.dumps(r, default=str).encode())
        except Exception as e:
            msg = str(e) or type(e).__name__
            log.error("API %s failed: %s\n%s", fn.__name__, msg, traceback.format_exc(limit=4))
            self._send(400, json.dumps({"error": msg}).encode())

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ROUTES_GET:
            return self._result(ROUTES_GET[u.path], q, None)
        if u.path.startswith("/assets/"):
            try:
                p = asset_path(Path(u.path).stem)
                return self._send(200, p.read_bytes(), MIME.get(p.suffix, "application/octet-stream"))
            except Exception:
                return self._send(404, b"{}")
        rel = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        p = (WEB / rel).resolve()
        if WEB.resolve() in p.parents and p.is_file():
            return self._send(200, p.read_bytes(), MIME.get(p.suffix, "application/octet-stream"))
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        if u.path in ROUTES_RAW:
            return self._result(ROUTES_RAW[u.path], q, raw)
        if u.path in ROUTES_JSON:
            try:
                b = json.loads(raw or b"{}")
            except Exception:
                return self._send(400, b'{"error":"bad json"}')
            return self._result(ROUTES_JSON[u.path], q, b)
        self._send(404, b'{"error":"no such endpoint"}')


def hand_to_running(path: str) -> bool:
    """If Shell Studio is already open, ask that window to open the project instead of starting a second copy."""
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=2) as r:
            if "slots" not in json.loads(r.read()):
                return False
        req = urllib.request.Request("http://127.0.0.1:8765/api/inbox", json.dumps({"open": str(Path(path).resolve())}).encode(),
                                     {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
        log.info("handed %s to the running window", path)
        return True
    except Exception:
        return False


def free_port(pref=8765):
    for port in [pref] + list(range(pref + 1, pref + 30)):
        with socket.socket() as s:
            if os.name != "nt":  # ignore sockets lingering in TIME_WAIT (on Windows this flag would steal busy ports)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def _ensure_stdio():
    """A windowed exe started by an AI app gets pipes but Python may not have attached them: attach them."""
    import io
    if os.name == "nt" and (sys.stdin is None or sys.stdout is None):
        import ctypes
        import msvcrt
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        for name, std, flags, mode in (("stdin", -10, os.O_RDONLY, "rb"), ("stdout", -11, os.O_WRONLY, "wb")):
            if getattr(sys, name) is None:
                h = k.GetStdHandle(std)
                if h and h != ctypes.c_void_p(-1).value:
                    fd = msvcrt.open_osfhandle(h, flags | os.O_BINARY)
                    setattr(sys, name, io.TextIOWrapper(io.open(fd, mode), encoding="utf-8", newline="\n",
                                                        line_buffering=(name == "stdout")))
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")


def run_mcp():
    _ensure_stdio()
    log.info("MCP server mode (stdio), slots file: %s", os.environ.get("SD_CONFIG_FILE", "(next to sd_impl)"))
    import shell_designer
    shell_designer.mcp.run(transport="stdio")


def selftest(out: str | None) -> int:
    """Used by the release build: checks that the packaged app can load a shell, trace a picture, build and export."""
    import tempfile
    lines, ok = [], True
    try:
        samples = next((d for d in [CODE / "samples", Path.cwd() / "samples", Path(sys.executable).parent / "samples"] if d.is_dir()), None)
        if samples is None:
            raise RuntimeError("samples folder not found")
        tmp = Path(tempfile.mkdtemp())
        with LOCK:
            r = _open_model(str(samples / "demo_shell.stl"))
        lines.append(f"model: {r['loaded']}")
        m = eng()
        det = se.detect_image_colors(m, str(samples / "three_color.png"))
        svg, layers, fw, fh = se.trace_image(m, str(samples / "three_color.png"), det["count"], True, 128, False, 0, 100.0, None, False)
        lines.append(f"trace: {det['count']} colors, {len(svg)} bytes")
        assert det["count"] == 3, det
        aid = "selftest"
        (ASSETS / (aid + ".svg")).write_text(svg, encoding="utf-8")
        info = api_view_info({"view": ["top"]}, None)
        cu, cv = (info["bounds"][0] + info["bounds"][2]) / 2, (info["bounds"][1] + info["bounds"][3]) / 2
        proj = {"model_path": STATE["model_path"], "base_color": m.load_slots()[-1][1], "export_path": str(tmp / "selftest.3mf"),
                "decals": [{"id": "a", "kind": "svg", "asset": aid, "name": "logo", "view": "top", "u": cu, "v": cv, "width": 30.0,
                            "rot": 0, "style": "inlay", "depth": 0.6, "fill": True, "floor": 0.6, "color_mode": "match", "colors": {}, "fills": []},
                           {"id": "b", "kind": "text", "name": "T", "params": {"text": "OK", "color": m.load_slots()[0][1]}, "view": "top",
                            "u": cu, "v": cv - 22, "width": 20.0, "rot": 0, "style": "engrave", "depth": 0.8, "fill": True, "floor": 0.6,
                            "color_mode": "match", "colors": {}, "fills": []}]}
        e = api_export({}, {"project": proj, "settings": {}})
        parts = [p["part"] for o in e["objects"] for p in o["parts"]]
        lines.append(f"export: {e['saved']} parts={parts}")
        assert len(parts) >= 2 and Path(e["saved"]).stat().st_size > 1000
        pf = api_project_save({}, {"project": proj, "path": str(tmp / "selftest.shellproj")})
        back = _open_project_file(Path(pf["path"]))
        assert len(back["project"]["decals"]) == 2
        lines.append("project save/open: ok")
        import shell_designer  # noqa: F401  (the MCP tools)
        lines.append("mcp module: ok")
        try:
            import webview  # noqa: F401
            lines.append("native window module: ok")
        except Exception as ex:
            lines.append(f"native window module missing ({ex}) - the app would open in the browser")
            ok = ok and sys.platform not in ("win32", "darwin")
        lines.append(f"ai apps found: {[a['name'] for a in ai_apps.detect() if a['found']]}")
    except Exception:
        ok = False
        lines.append("FAILED:\n" + traceback.format_exc())
    lines.append("SELFTEST " + ("PASSED" if ok else "FAILED"))
    text = "\n".join(lines)
    if out:
        Path(out).write_text(text, encoding="utf-8")
    try:
        print(text)
    except Exception:
        pass
    return 0 if ok else 1


def main():
    if "--mcp" in sys.argv:
        return run_mcp()
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        sys.exit(selftest(sys.argv[i + 1] if len(sys.argv) > i + 1 else None))
    log.info("starting %s %s (frozen=%s) data=%s", APP, VERSION, FROZEN, DATA)
    proj_arg = next((a for a in sys.argv[1:] if a.lower().endswith("." + PROJ_EXT) and Path(a).is_file()), None)
    if proj_arg and hand_to_running(proj_arg):
        return
    st = settings()
    if proj_arg:
        try:
            with LOCK:
                _open_project_file(Path(proj_arg).resolve())
        except Exception as e:
            log.warning("couldn't open project %s: %s", proj_arg, e)
            proj_arg = None
    if not proj_arg and st.get("last_model") and Path(st["last_model"]).is_file():
        try:
            with LOCK:
                _open_model(st["last_model"])
        except Exception as e:
            log.warning("couldn't reopen last model: %s", e)
    srv = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"{APP} running at {url}")
    log.info("serving %s", url)
    use_window = "--browser" not in sys.argv and "--no-window" not in sys.argv
    if use_window:
        try:
            import webview  # native window (Edge WebView2 on Windows, WebKit on Mac)
        except Exception as e:
            log.info("no native window (%s) - using the browser", e)
            use_window = False
    if use_window:
        global WINDOW
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            pf = load_project(STATE.get("model_path")).get("project_file")
            title = f"{Path(pf).stem} - {APP}" if pf else APP
            WINDOW = webview.create_window(title, url, width=1520, height=960, min_size=(1100, 700))
            webview.start()
            return
        except Exception as e:
            WINDOW = None
            log.warning("native window failed (%s) - trying an Edge app window", e)
            if open_edge_app(url, srv):
                return
    elif "--browser" not in sys.argv and "--no-window" not in sys.argv and open_edge_app(url, srv, background=True):
        pass
    elif "--no-window" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    print("Close this window to quit.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def open_edge_app(url: str, srv, background: bool = False) -> bool:
    """Open the UI as a standalone Edge app window (no tabs / address bar); quit when it closes."""
    if os.name != "nt":
        return False
    import shutil
    import subprocess
    cands = [shutil.which("msedge"),
             os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
             os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")]
    edge = next((c for c in cands if c and Path(c).is_file()), None)
    if not edge:
        return False
    proc = subprocess.Popen([edge, f"--app={url}", "--window-size=1520,960", "--no-first-run",
                             f"--user-data-dir={DATA / 'edge-profile'}"])
    log.info("opened Edge app window")

    def wait_and_quit():
        proc.wait()
        srv.shutdown()
    if background:
        threading.Thread(target=wait_and_quit, daemon=True).start()
        return True
    wait_and_quit()
    return True


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.error("CRASH:\n%s", traceback.format_exc())
        raise
