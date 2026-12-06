# /// script
# requires-python = ">=3.11,<3.13"
# dependencies = ["numpy", "trimesh>=4.4", "manifold3d>=3.0", "shapely>=2.0", "pillow>=10",
#                 "opencv-python-headless>=4.8", "networkx", "lxml", "svgelements>=1.9",
#                 "pywebview>=5; sys_platform == 'win32'"]
# ///
"""Shell Studio - put designs on 3D-printable shells (made for game-controller shells, works on any
part). Drag SVG / PNG / JPG / 3D logos onto the model, preview them projected on the surface, pick
flat color, engraved, engraved+colored or raised, and export a multi-color 3MF with filament slots
(Anycubic ACE / Bambu AMS style) already assigned.

Run from source:  uv run --script shell_studio.py   [--browser]  [--no-window]
"""

from __future__ import annotations

import hashlib
import importlib.util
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
VERSION = "1.0.0"
FROZEN = getattr(sys, "frozen", False)
CODE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB = CODE / "studio"
if FROZEN:  # installed app: keep user data in %LOCALAPPDATA%\ShellStudio
    DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShellStudio"
    os.environ.setdefault("SD_CONFIG_FILE", str(DATA / "sd_config.json"))
else:       # running from source next to sd_impl.py (shares filament slots with the shell-designer MCP)
    DATA = CODE / "studio_data"
ASSETS, MODELS, PROJECTS = DATA / "assets", DATA / "models", DATA / "projects"
for _d in (DATA, ASSETS, MODELS, PROJECTS):
    _d.mkdir(parents=True, exist_ok=True)
SETTINGS = DATA / "settings.json"
LIBRARY = DATA / "library.json"

logging.basicConfig(filename=str(DATA / "launch.log"), level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("studio")
sys.excepthook = lambda t, v, tb: log.error("CRASH:\n" + "".join(traceback.format_exception(t, v, tb)))

LOCK = threading.RLock()
STATE: dict = {}
_mod = None
_mtime = None
sys.path.insert(0, str(CODE))
import studio_engine as se  # noqa: E402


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
DEFAULT_SETTINGS = {"hole_mode": "cut", "clearance": 1.0, "rim_mode": "around", "layer_height": 0.2,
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


def source_layers(dec: dict, width_mm: float):
    """Layers for a decal at a frame width, centered on 0,0 -> (layers, frame_w, frame_h)."""
    from shapely import affinity
    m = eng()
    kind, prm = dec["kind"], dec.get("params", {})
    if kind == "svg":
        svg = asset_path(dec["asset"]).read_text(encoding="utf-8", errors="replace")
        vw, vh = svg_frame(svg)
        return m.svg_layers(svg, width_mm), width_mm, width_mm * vh / vw
    if kind == "image":  # legacy: traced on the fly
        from PIL import Image
        p = asset_path(dec["asset"])
        with Image.open(p) as im:
            w, h = im.size
        _, layers, fw, fh = se.trace_image(m, str(p), prm.get("colors", 1), prm.get("remove_bg", True),
                                           prm.get("threshold", 128), prm.get("invert", False),
                                           prm.get("smooth", 0.3), width_mm, prm.get("color"))
        return layers, fw, fh
    if kind == "text":
        base = m.text_layers(prm.get("text", "TEXT") or "TEXT", 10.0, prm.get("color", "#FFFFFF"),
                             prm.get("font", "arialbd.ttf"))
        b = np.array([g.bounds for _, g in base])
        bw, bh = b[:, 2].max() - b[:, 0].min(), b[:, 3].max() - b[:, 1].min()
        s = width_mm / bw
        return [(m.slot_color(m.slot_index(c)), affinity.scale(g, s, s, origin=(0, 0))) for c, g in base], width_mm, bh * s
    if kind == "mesh":
        md = mesh_design(dec["asset"])
        s = width_mm / md["frame_w"]
        col = m.slot_color(m.slot_index(prm.get("color", "#FFFFFF")))
        return [(col, affinity.scale(g, s, s, origin=(0, 0))) for _, g in md["layers"]], width_mm, md["frame_h"] * s
    raise ValueError(f"unknown design kind {kind}")


def recolor(layers, dec):
    """Apply the decal's color overrides {original color: slot color} and merge equal colors."""
    from shapely.ops import unary_union
    m = eng()
    cmap = {k.upper(): v for k, v in (dec.get("colors") or {}).items()}
    merged: dict[str, list] = {}
    order: list[str] = []
    for c, g in layers:
        c2 = m.slot_color(m.slot_index(cmap.get(c.upper(), c)))
        if c2 not in merged:
            merged[c2] = []
            order.append(c2)
        merged[c2].append(g)
    return [(c, unary_union(merged[c])) for c in order]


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
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    sil = eng().silhouette(view)
    if sil is None or sil.is_empty:
        return None
    polys = list(sil.geoms) if hasattr(sil, "geoms") else [sil]
    hs = [Polygon(r) for p in polys for r in p.interiors]
    return unary_union(hs) if hs else None


def rims(view: str):
    try:
        return se.rim_zones(eng(), view)
    except Exception as e:
        log.warning("rim detection failed: %s", e)
        return None


def rim_holes(view: str):
    """The holes that have a raised rim around them."""
    from shapely.ops import unary_union
    h, r = holes_raw(view), rims(view)
    if h is None or r is None:
        return None
    hs = [p for p in (h.geoms if hasattr(h, "geoms") else [h]) if p.buffer(1.5).intersects(r)]
    return unary_union(hs) if hs else None


WALL_MM = 0.8  # thickness of the colored sleeve inside a rim's hole (2 perimeters with a 0.4 mm nozzle)


def exclusion(view: str, st: dict):
    """Area a design must stay out of: holes (+ their raised rims when going around them) + gap.
    'inside' mode: rim holes get no gap, so the color meets the colored inside wall."""
    from shapely.ops import unary_union
    key = (view, float(st["clearance"]), st["rim_mode"])
    if key not in EXCL_CACHE:
        h = holes_raw(view)
        gap = max(0.0, float(st["clearance"]))
        if st["rim_mode"] == "around":
            parts = [g for g in [h, rims(view)] if g is not None]
            EXCL_CACHE[key] = unary_union(parts).buffer(gap, join_style=1) if parts else None
        elif st["rim_mode"] == "inside" and h is not None:
            rh = rim_holes(view)
            other = h.difference(rh.buffer(0.01)) if rh is not None else h
            parts = [g for g in [other.buffer(gap, join_style=1) if not other.is_empty else None, rh] if g is not None]
            EXCL_CACHE[key] = unary_union(parts) if parts else None
        else:
            EXCL_CACHE[key] = h.buffer(gap, join_style=1) if h is not None else None
    return EXCL_CACHE[key]


def wall_layers(layers, view: str, st: dict):
    """'inside' rim mode: where a design reaches a rimmed hole, color a sleeve down the hole's inside wall."""
    if st["hole_mode"] != "cut" or st["rim_mode"] != "inside":
        return []
    rh = rim_holes(view)
    if rh is None:
        return []
    ring = rh.buffer(WALL_MM, join_style=1).difference(rh)
    out = []
    for c, g in layers:
        w = g.buffer(0.05).intersection(ring)
        if not w.is_empty and w.area > 0.3:
            out.append((c, w))
    return out


def clean(g):
    from shapely.ops import unary_union
    r = eng().MIN_FEATURE / 2
    g = g.buffer(-r, join_style=2).buffer(r, join_style=2)
    if g.is_empty:
        return g
    polys = list(g.geoms) if hasattr(g, "geoms") else [g]
    return unary_union([p for p in polys if p.area > 0.4])


def decal_geometry(dec, st):
    """Final placed layers with hole handling applied -> (layers, overlap_mm2)."""
    layers, _, _ = source_layers(dec, float(dec["width"]))
    layers = place_layers(recolor(layers, dec), dec)
    ex = exclusion(dec["view"], st)
    overlap = 0.0
    if ex is not None:
        overlap = sum(g.intersection(ex).area for _, g in layers)
        if st["hole_mode"] == "cut":
            layers = [(c, clean(g.difference(ex))) for c, g in layers]
            layers = [(c, g) for c, g in layers if not g.is_empty]
    if dec.get("style") == "raised":  # raised plastic only where the surface can carry it
        zone = se.raisable_zone(eng(), dec["view"])
        if zone is not None:
            layers = [(c, clean(g.intersection(zone))) for c, g in layers]
            layers = [(c, g) for c, g in layers if not g.is_empty]
    return layers, overlap


def prepare_designs(proj: dict, st: dict) -> list[str]:
    """Load the project's designs into the engine. Returns notes for the user."""
    m = eng()
    m.need_model()
    m.clear_designs()
    m.set_base_color(proj.get("base_color") or m.load_slots()[-1][1])
    notes = []
    for dec in proj.get("decals", []):
        if dec.get("hidden"):
            continue
        layers, ov = decal_geometry(dec, st)
        label = dec.get("name") or dec["kind"]
        colored = dec.get("style", "inlay") == "inlay" or (dec.get("style") == "engrave" and dec.get("fill", True))
        walls = wall_layers(layers, dec["view"], st) if colored else []
        if ov > 0.05:
            notes.append(f"{label}: {ov:.1f} mm² over holes" + (" was left blank" if st["hole_mode"] == "cut" else " (warn mode - kept)"))
        if not layers:
            notes.append(f"{label}: nothing left to print (all over holes or too thin) - skipped")
            continue
        style = dec.get("style", "inlay")
        depth = float(dec.get("depth", st["default_depth"]))
        m._add_design(dec["kind"], label, dec["view"], layers, style, depth,
                      bool(dec.get("fill", True)), float(dec.get("floor", 0.6)))
        if walls:
            m._add_design(dec["kind"], label + " (hole walls)", dec["view"], walls, "through", 1.0)
        if dec["kind"] == "mesh" and style == "raised" and dec.get("relief", True):
            md = mesh_design(dec["asset"])
            s = float(dec["width"]) / md["frame_w"]
            m.S["designs"][-1]["relief"] = {"img": md["relief"], "fw": md["frame_w"] * s, "fh": md["frame_h"] * s,
                                            "u": float(dec["u"]), "v": float(dec["v"]),
                                            "rot": float(dec.get("rot", 0)), "mirror": bool(dec.get("mirror"))}
    return notes


def reset_caches():
    EXCL_CACHE.clear()


# ------------------------------------------------------------------ API

def api_state(_q, _b):
    m = eng()
    mp = STATE.get("model_path")
    return {"version": VERSION, "slots": m.load_slots(), "model": mp, "project": load_project(mp),
            "settings": settings(), "library": library(), "downloads": str(Path.home() / "Downloads")}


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
        for k in ("clearance", "rim_mode"):
            if k in q:
                st[k] = float(q[k][0]) if k == "clearance" else q[k][0]
        D, U, V = m.frame(view)
        pts = m.all_verts()
        pu, pv = pts @ U, pts @ V
        return {"view": view, "D": D.tolist(), "U": U.tolist(), "V": V.tolist(),
                "bounds": [float(pu.min()) - 3, float(pv.min()) - 3, float(pu.max()) + 3, float(pv.max()) + 3],
                "holes": geom_to_json(holes_raw(view), 0.1), "rims": geom_to_json(rims(view), 0.1),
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
                        preview=se.geom_layers_to_svg([("#DDDDDD", g) for _, g in md["layers"]], md["frame_w"], md["frame_h"]))
        elif kind == "image":
            from PIL import Image
            with Image.open(p) as im:
                info["size"] = im.size
    return info


def api_trace(_q, b):
    """Image -> SVG preview with the given tracing settings (and optionally save it as a design file)."""
    prm = b.get("params", {})
    with LOCK:
        m = eng()
        svg, layers, fw, fh = se.trace_image(m, str(asset_path(b["asset"])), int(prm.get("colors", 1)),
                                             bool(prm.get("remove_bg", True)), int(prm.get("threshold", 128)),
                                             bool(prm.get("invert", False)), float(prm.get("smooth", 0.3)),
                                             REF_W, prm.get("color"))
    out = {"svg": svg, "colors": [c for c, _ in layers], "frame": [fw, fh]}
    if b.get("save"):
        raw = svg.encode()
        aid = hashlib.sha1(raw).hexdigest()[:16]
        (ASSETS / f"{aid}.svg").write_bytes(raw)
        out["asset"] = aid
    return out


def api_save_svg(_q, b):
    """Write a design's SVG to the Downloads folder."""
    src = asset_path(b["asset"])
    name = "".join(ch for ch in (b.get("name") or "design") if ch.isalnum() or ch in " ._-").strip() or "design"
    name = Path(name).stem + ".svg"
    dst = Path.home() / "Downloads" / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    return {"saved": str(dst)}


def api_shapes(_q, b):
    """Shapes of a decal at the reference width, for the browser preview."""
    dec = b["decal"]
    key = json.dumps([dec["kind"], dec.get("asset"), dec.get("params", {}), eng().load_slots()], sort_keys=True)
    with LOCK:
        if key not in SHAPE_CACHE:
            layers, fw, fh = source_layers(dec, REF_W)
            SHAPE_CACHE[key] = {"frame": [fw, fh],
                                "layers": [{"color": c, "polys": geom_to_json(g, 0.06)} for c, g in layers]}
        return SHAPE_CACHE[key]


def api_check(_q, b):
    proj, st = b["project"], {**settings(), **b.get("settings", {})}
    out = {}
    with LOCK:
        eng().need_model()
        for dec in proj.get("decals", []):
            try:
                layers, _, _ = source_layers(dec, float(dec["width"]))
                layers = place_layers(layers, dec)
                ex = exclusion(dec["view"], st)
                out[dec["id"]] = {"overlap_mm2": round(sum(g.intersection(ex).area for _, g in layers), 2) if ex is not None else 0.0}
            except Exception as e:
                out[dec["id"]] = {"error": str(e)}
    return out


def api_save(_q, b):
    if b.get("project"):
        save_project(b["project"])
    if b.get("settings"):
        write_json(SETTINGS, {**settings(), **b["settings"]})
    return {"ok": True}


def api_slots(_q, b):
    with LOCK:
        m = eng()
        r = m._set_slots(b["colors"], b.get("names"))
        SHAPE_CACHE.clear()
        return {"slots": m.load_slots(), "result": r}


def api_export(_q, b):
    proj, st = b["project"], {**settings(), **b.get("settings", {})}
    save_project(proj)
    with LOCK:
        m = eng()
        notes = prepare_designs(proj, st)
        path = (proj.get("export_path") or "").strip() or None
        r = m.export_3mf(path)
        r["notes"] = notes
        return r


def api_xray(_q, b):
    """Build the real printed parts and send them as meshes (shell + each color) for the X-ray view."""
    proj, st = b["project"], {**settings(), **b.get("settings", {})}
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


def api_open_folder(_q, b):
    p = Path(b["path"])
    if os.name == "nt":
        import subprocess
        if p.is_file():
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            os.startfile(str(p if p.is_dir() else p.parent))  # type: ignore[attr-defined]
    return {"ok": True}


ROUTES_GET = {"/api/state": api_state, "/api/mesh": api_mesh, "/api/view_info": api_view_info}
ROUTES_JSON = {"/api/load_model": api_load_model, "/api/shapes": api_shapes, "/api/check": api_check,
               "/api/save": api_save, "/api/slots": api_slots, "/api/export": api_export,
               "/api/open_folder": api_open_folder, "/api/xray": api_xray, "/api/trace": api_trace,
               "/api/save_svg": api_save_svg, "/api/rotate": api_rotate, "/api/library_remove": api_library_remove}
ROUTES_RAW = {"/api/asset": api_asset, "/api/upload_model": api_upload_model}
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


def free_port(pref=8765):
    for port in [pref] + list(range(pref + 1, pref + 30)):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def main():
    log.info("starting %s %s (frozen=%s) data=%s", APP, VERSION, FROZEN, DATA)
    st = settings()
    if st.get("last_model") and Path(st["last_model"]).is_file():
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
            import webview  # native window (Edge WebView2 on Windows)
        except Exception as e:
            log.info("no native window (%s) - using the browser", e)
            use_window = False
    if use_window:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            webview.create_window(APP, url, width=1520, height=960, min_size=(1100, 700))
            webview.start()
            return
        except Exception as e:
            log.warning("native window failed (%s) - using the browser", e)
    if "--no-window" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    print("Close this window to quit.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.error("CRASH:\n%s", traceback.format_exc())
        raise
