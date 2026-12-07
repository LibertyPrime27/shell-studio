"""shell-designer logic (hot-reloaded). Designs are projected along a view direction onto the
shell surface. 'inlay' parts = shell ∩ prism ∩ (surface-following slab depth_mm deep); the shell
gets those regions removed, so the colors sit flush. 'raised' parts sit on top of the surface.
Export: Bambu/Orca-style 3MF so Anycubic Slicer Next opens it with filament slots assigned."""

from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
try:
    from mcp.server.fastmcp.exceptions import ToolError
except ImportError:  # standalone Shell Studio build (no MCP)
    class ToolError(Exception):
        pass

S: dict[str, Any] = {}
MAX_SLOTS = 16  # filament slots: e.g. 4 per AMS / ACE unit, up to 4 units
BED_CENTER = (210.0, 210.0)  # Kobra 3 Max: 420 x 420 mm bed
VIEWS = {  # view: (D = looking direction, U = image right, V = image up)
    "top": ((0, 0, -1), (1, 0, 0), (0, 1, 0)),
    "bottom": ((0, 0, 1), (1, 0, 0), (0, -1, 0)),
    "front": ((0, 1, 0), (1, 0, 0), (0, 0, 1)),
    "back": ((0, -1, 0), (-1, 0, 0), (0, 0, 1)),
    "left": ((1, 0, 0), (0, -1, 0), (0, 0, 1)),
    "right": ((-1, 0, 0), (0, 1, 0), (0, 0, 1)),
}
HF_RES = 0.2           # heightfield resolution (mm) for following the surface
MIN_FEATURE = 0.35     # thinner details are removed (0.4 mm nozzle can't print them)
STYLES = ("inlay", "raised", "engrave", "through")  # engrave = recess (optionally colored floor); through = full-thickness color
ENGRAVE_FLOOR = 0.6    # mm of color under an engraved recess when engrave_fill is on


CONFIG_FILE = Path(os.environ.get("SD_CONFIG_FILE") or (Path(__file__).resolve().parent / "sd_config.json"))
DEFAULT_SLOTS = [["white", "#FFFFFF"], ["yellow", "#F0D020"], ["black", "#151515"], ["blue", "#2050E0"]]


def load_slots() -> list[list[str]]:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))["slots"]
    except Exception:
        return DEFAULT_SLOTS


def _read_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_slots(slots) -> None:
    cfg = _read_config()  # keep other keys (printer type) - shared with Shell Studio
    cfg["slots"] = slots
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def load_printer() -> str:
    """Printer family the filament slots belong to: bambu (AMS), anycubic (ACE) or other."""
    return _read_config().get("printer", "anycubic")


def save_printer(printer: str) -> None:
    cfg = _read_config()
    cfg["printer"] = printer
    cfg.setdefault("slots", load_slots())
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def rgb(c: str) -> np.ndarray:
    return np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], float)


def slot_index(color: str) -> int:
    """1-based ACE slot whose loaded filament is closest to color."""
    slots = load_slots()
    d = [np.sum((rgb(hexcolor(color)) - rgb(sc)) ** 2) for _, sc in slots]
    return int(np.argmin(d)) + 1


def slot_color(i: int) -> str:
    return load_slots()[i - 1][1]


def init(state: dict[str, Any]) -> None:
    global S
    S = state
    for k, v in (("bodies", []), ("designs", []), ("base_color", "#151515"), ("next_id", 1),
                 ("model_path", None), ("views", {}), ("cache", {})):
        S.setdefault(k, v)


# ============================================================ helpers

def frame(view: str):
    if view not in VIEWS:
        raise ToolError(f"[BAD_VIEW] view must be one of {list(VIEWS)}")
    return tuple(np.array(a, float) for a in VIEWS[view])


def hexcolor(c: str) -> str:
    c = c.strip()
    named = {"black": "#000000", "white": "#FFFFFF", "red": "#E02020", "green": "#20A040", "blue": "#2050E0",
             "yellow": "#F0D020", "orange": "#F08020", "purple": "#8030C0", "pink": "#F070B0", "gray": "#808080",
             "grey": "#808080", "silver": "#C0C0C0", "gold": "#D4AF37", "cyan": "#20C0E0"}
    if c.lower() in named:
        return named[c.lower()]
    if not c.startswith("#"):
        c = "#" + c
    if len(c) != 7:
        raise ToolError(f"[BAD_COLOR] '{c}' - use #RRGGBB or a basic color name.")
    return c.upper()


def need_model():
    if not S["bodies"]:
        raise ToolError("[NO_MODEL] Call load_model first.")


def to_manifold(mesh: trimesh.Trimesh):
    import manifold3d as m3d
    m = m3d.Mesh(vert_properties=np.asarray(mesh.vertices, np.float32), tri_verts=np.asarray(mesh.faces, np.uint32))
    try:
        m.merge()
    except Exception:
        pass
    man = m3d.Manifold(m)
    st = man.status()
    if str(st).split(".")[-1] not in ("NoError", "0"):
        return None, str(st)
    return man, None


def from_manifold(man) -> trimesh.Trimesh:
    mm = man.to_mesh()
    return trimesh.Trimesh(np.asarray(mm.vert_properties)[:, :3], np.asarray(mm.tri_verts), process=False)


def is_empty(man) -> bool:
    return man.is_empty() or man.num_tri() == 0


# ============================================================ rasterizer (orthographic z-buffer)

def rasterize(verts, faces, view, u0, v1, res, nx, ny):
    """Depth (distance along the view direction, smaller = nearer) and face index per pixel.
    Pixel (i, j) center = (u0 + (i+0.5)*res, v1 - (j+0.5)*res)."""
    D, U, V = frame(view)
    pu, pv, pd = verts @ U, verts @ V, verts @ D
    X = (pu[faces] - u0) / res - 0.5
    Y = (v1 - pv[faces]) / res - 0.5
    Z = pd[faces]
    depth = np.full(nx * ny, np.inf)
    fidx = np.full(nx * ny, -1, dtype=np.int64)
    x0 = np.ceil(X.min(1)).astype(np.int64); x1 = np.floor(X.max(1)).astype(np.int64)
    y0 = np.ceil(Y.min(1)).astype(np.int64); y1 = np.floor(Y.max(1)).astype(np.int64)
    x0 = np.maximum(x0, 0); y0 = np.maximum(y0, 0); x1 = np.minimum(x1, nx - 1); y1 = np.minimum(y1, ny - 1)
    ok = (x1 >= x0) & (y1 >= y0)
    tri = np.nonzero(ok)[0]
    size = np.maximum(x1 - x0 + 1, y1 - y0 + 1)
    lo = 0
    for K in (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 4096):
        sel = tri[(size[tri] > lo) & (size[tri] <= K)]
        lo = K
        if sel.size == 0:
            continue
        oy, ox = np.mgrid[0:K, 0:K]
        ox = ox.ravel(); oy = oy.ravel()
        step = max(1, int(3e6 // (K * K)))
        for s in range(0, sel.size, step):
            t = sel[s:s + step]
            px = x0[t][:, None] + ox[None, :]
            py = y0[t][:, None] + oy[None, :]
            inb = (px <= x1[t][:, None]) & (py <= y1[t][:, None])
            ax, ay = X[t, 0][:, None], Y[t, 0][:, None]
            bx, by = X[t, 1][:, None], Y[t, 1][:, None]
            cx, cy = X[t, 2][:, None], Y[t, 2][:, None]
            den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
            den = np.where(np.abs(den) < 1e-12, np.nan, den)
            w0 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / den
            w1 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / den
            w2 = 1 - w0 - w1
            inside = inb & (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6)
            if not inside.any():
                continue
            dz = w0 * Z[t, 0][:, None] + w1 * Z[t, 1][:, None] + w2 * Z[t, 2][:, None]
            rows, cols = np.nonzero(inside)
            idx = py[rows, cols] * nx + px[rows, cols]
            dv = dz[rows, cols]
            fv = t[rows]
            better = dv < depth[idx]
            idx, dv, fv = idx[better], dv[better], fv[better]
            order = np.argsort(-dv)  # nearest written last
            depth[idx[order]] = dv[order]
            fidx[idx[order]] = fv[order]
    return depth.reshape(ny, nx), fidx.reshape(ny, nx)


def fill_small_gaps(depth: np.ndarray, iters: int = 2) -> np.ndarray:
    d = depth.copy()
    for _ in range(iters):
        bad = ~np.isfinite(d)
        if not bad.any():
            break
        pad = np.pad(d, 1, constant_values=np.inf)
        neigh = np.stack([pad[1 + dy:1 + dy + d.shape[0], 1 + dx:1 + dx + d.shape[1]]
                          for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx])
        neigh = np.where(np.isfinite(neigh), neigh, np.nan)
        cnt = np.sum(np.isfinite(neigh), axis=0)
        import warnings
        with warnings.catch_warnings(), np.errstate(all="ignore"):
            warnings.simplefilter("ignore")
            mean = np.nanmean(neigh, axis=0)
        fill = bad & (cnt >= 3)
        d[fill] = mean[fill]
    return d


# ============================================================ model + views

def load_model(path: str) -> dict[str, Any]:
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_file():
        raise ToolError(f"[FILE_NOT_FOUND] {p}")
    loaded = trimesh.load(str(p))
    untilted = False
    if isinstance(loaded, trimesh.Scene):
        # 3MF/scene files often store the part rotated for printing (e.g. tilted on the plate).
        # Undo the first instance's rotation so the model's own axes line up with the preview views;
        # relative placement between multiple parts is kept.
        R = None
        geoms = []
        for node in loaded.graph.nodes_geometry:
            T, gname = loaded.graph[node]
            T = np.asarray(T, float)
            if R is None:
                R = T[:3, :3].copy()
                untilted = not np.allclose(R, np.eye(3), atol=1e-4)
            M = np.eye(4)
            M[:3, :3] = R.T @ T[:3, :3]
            M[:3, 3] = R.T @ T[:3, 3]
            g = loaded.geometry[gname].copy()
            g.apply_transform(M)
            geoms.append(g)
        if untilted and geoms:  # recenter so coordinates stay readable (export re-centers on the bed anyway)
            allv = np.vstack([g.vertices for g in geoms])
            c = (allv.min(0) + allv.max(0)) / 2
            for g in geoms:
                g.apply_translation(-c)
    else:
        geoms = [loaded]
    bodies, info = [], []
    for g in geoms:
        if not isinstance(g, trimesh.Trimesh) or len(g.faces) == 0:
            continue
        g = g.copy()
        g.merge_vertices()
        g.remove_unreferenced_vertices()
        trimesh.repair.fix_normals(g)
        man, err = to_manifold(g)
        if man is None:
            trimesh.repair.fill_holes(g)
            man, err = to_manifold(g)
        bodies.append(g)
        info.append({"body": len(bodies) - 1, "triangles": int(len(g.faces)),
                     "size_mm": [round(float(x), 1) for x in g.extents],
                     "solid_ok": man is not None, "problem": err})
    if not bodies:
        raise ToolError("[EMPTY] No meshes found in that file.")
    S.update(bodies=bodies, designs=[], model_path=str(p), views={}, cache={}, next_id=1)
    warn = [f"body {i['body']} is not a closed solid ({i['problem']}) - designs can't be cut into it; repair it in the slicer/Blender first"
            for i in info if not i["solid_ok"]]
    ext = max(max(i["size_mm"]) for i in info)
    if ext < 10:
        warn.append("Model is tiny - it may be in meters/inches instead of mm.")
    if untilted:
        warn.append("File stored the model rotated for printing; that rotation was undone so the views line up with the model. The export lays it flat - re-tilt it in the slicer if you want the original print orientation.")
    return {"loaded": str(p), "bodies": info, "warnings": warn,
            "next": "preview(view='top') (also try front/back/left/right/bottom) to find the side to decorate"}


def all_verts():
    return np.vstack([b.vertices for b in S["bodies"]])


def view_mapping(view: str, size: int = 900) -> dict[str, Any]:
    D, U, V = frame(view)
    pts = all_verts()
    pu, pv = pts @ U, pts @ V
    w, h = pu.max() - pu.min(), pv.max() - pv.min()
    res = max(w, h) * 1.08 / size
    nx, ny = int(np.ceil(w * 1.08 / res)) + 2, int(np.ceil(h * 1.08 / res)) + 2
    u0 = (pu.min() + pu.max()) / 2 - nx * res / 2
    v1 = (pv.min() + pv.max()) / 2 + ny * res / 2
    m = {"view": view, "res": float(res), "nx": nx, "ny": ny, "u0": float(u0), "v1": float(v1), "size": size}
    S["views"][view] = m
    return m


def px_to_uv(view: str, center_px) -> tuple[float, float]:
    m = S["views"].get(view) or view_mapping(view)
    if center_px is None:
        return m["u0"] + m["nx"] * m["res"] / 2, m["v1"] - m["ny"] * m["res"] / 2
    x, y = float(center_px[0]), float(center_px[1])
    return m["u0"] + (x + 0.5) * m["res"], m["v1"] - (y + 0.5) * m["res"]


def preview(view: str = "top", size: int = 900, show_designs: bool = True) -> dict[str, Any]:
    need_model()
    from PIL import Image, ImageDraw
    size = int(max(300, min(size, 1600)))
    m = view_mapping(view, size)
    D, U, V = frame(view)
    parts = build()[0] if (show_designs and S["designs"]) else [[("base", slot_color(slot_index(S["base_color"])), b, "base")] for b in S["bodies"]]
    verts, faces, cols, offset = [], [], [], 0
    for body_parts in parts:
        for name, color, mesh, kind in body_parts:
            verts.append(mesh.vertices)
            faces.append(mesh.faces + offset)
            c = np.array([int(color[i:i + 2], 16) for i in (1, 3, 5)], float)
            cols.append(np.repeat(c[None], len(mesh.faces), 0))
            offset += len(mesh.vertices)
    V3 = np.vstack(verts); F = np.vstack(faces); C = np.vstack(cols)
    depth, fid = rasterize(V3, F, view, m["u0"], m["v1"], m["res"], m["nx"], m["ny"])
    tri = V3[F]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    shade = 0.35 + 0.65 * np.abs(n @ (-D))
    img = np.full((m["ny"], m["nx"], 3), 245.0)
    hit = fid >= 0
    base_rgb = C[fid[hit]]
    lum = base_rgb.mean(1, keepdims=True)
    lift = np.where(lum < 60, 55, 0)  # keep very dark filament visible
    img[hit] = np.clip((base_rgb + lift) * shade[fid[hit]][:, None], 0, 255)
    im = Image.fromarray(img.astype(np.uint8))
    dr = ImageDraw.Draw(im)
    bar = 10.0 / m["res"]
    dr.line([(12, m["ny"] - 14), (12 + bar, m["ny"] - 14)], fill=(220, 30, 30), width=3)
    dr.text((14, m["ny"] - 30), "10 mm", fill=(220, 30, 30))
    axn = lambda a: {(1,0,0):"+X",(-1,0,0):"-X",(0,1,0):"+Y",(0,-1,0):"-Y",(0,0,1):"+Z",(0,0,-1):"-Z"}[tuple(int(x) for x in a)]
    dr.text((10, 8), f"view: {view}   image right = {axn(U)}, up = {axn(V)}", fill=(40, 40, 40))
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return {"_png": buf.getvalue(), "view": view, "image_size": [m["nx"], m["ny"]],
            "mm_per_pixel": round(m["res"], 4),
            "how_to_place": "pass center_px=[x, y] from this image, with the same view, to add_text/add_image",
            "designs": len(S["designs"])}


# ============================================================ 2D artwork -> polygons

def mask_to_polys(mask: np.ndarray, mm_per_px: float):
    """Binary mask (rows = image y down) -> shapely geometry in mm, centered on the image, y up."""
    import cv2
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    m8 = (mask.astype(np.uint8)) * 255
    contours, hier = cv2.findContours(m8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return None
    hier = hier[0]
    h, w = mask.shape
    def conv(c):
        c = c[:, 0, :].astype(float)
        return [((x - w / 2) * mm_per_px, (h / 2 - y) * mm_per_px) for x, y in c]
    polys = []
    for i, c in enumerate(contours):
        if hier[i][3] != -1 or len(c) < 3:
            continue
        holes = []
        ch = hier[i][2]
        while ch != -1:
            if len(contours[ch]) >= 3:
                holes.append(conv(contours[ch]))
            ch = hier[ch][0]
        p = Polygon(conv(c), holes).buffer(0)
        if not p.is_empty:
            polys.append(p)
    if not polys:
        return None
    g = unary_union(polys)
    r = MIN_FEATURE / 2
    g = g.buffer(-r, join_style=2).buffer(r, join_style=2)  # drop details thinner than the nozzle
    g = g.simplify(0.03, preserve_topology=True)
    if g.is_empty:
        return None
    if g.geom_type == "MultiPolygon":
        from shapely.geometry import MultiPolygon
        g = MultiPolygon([p for p in g.geoms if p.area > 0.15])
        if g.is_empty:
            return None
    return g


def place(geom, view: str, center_px, rotation_deg: float):
    from shapely import affinity
    cu, cv = px_to_uv(view, center_px)
    g = affinity.rotate(geom, rotation_deg, origin=(0, 0))
    return affinity.translate(g, cu, cv)


def font_path(font: str) -> str | None:
    """A font file for text designs: the named file, else a bold sans-serif that ships with the system."""
    names = [font] if font.lower().endswith((".ttf", ".otf", ".ttc")) else [font, font + ".ttf"]
    dirs = ["", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
            "/System/Library/Fonts/Supplemental", "/Library/Fonts", os.path.expanduser("~/Library/Fonts"),
            "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation"]
    cand = [os.path.join(d, n) if d else n for n in names for d in dirs]
    if font.lower() in ("arialbd.ttf", "arialbd", "arial bold"):
        cand += ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf"]
    cand += ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Verdana Bold.ttf",
             "/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/SFNS.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
             os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arialbd.ttf"),
             os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeuib.ttf")]
    return next((c for c in cand if os.path.isfile(c)), None)


def text_layers(text: str, height_mm: float = 8.0, color: str = "#FFFFFF", font: str = "arialbd.ttf"):
    """Text -> [(color, geometry centered on 0,0 in mm)]."""
    from PIL import Image, ImageDraw, ImageFont
    fp = font_path(font)
    f = ImageFont.truetype(fp, 220) if fp else ImageFont.load_default(size=220)
    lines = text.split("\n")
    tmp = Image.new("L", (10, 10))
    bb = [ImageDraw.Draw(tmp).textbbox((0, 0), ln or " ", font=f) for ln in lines]
    W = max(b[2] - b[0] for b in bb) + 80
    lh = max(b[3] - b[1] for b in bb) + 40
    im = Image.new("L", (W, lh * len(lines) + 40), 0)
    d = ImageDraw.Draw(im)
    for i, ln in enumerate(lines):
        d.text((40 - bb[i][0], 20 + i * lh - bb[i][1]), ln, fill=255, font=f)
    arr = np.array(im) > 127
    ys, xs = np.nonzero(arr)
    if ys.size == 0:
        raise ToolError("[EMPTY_TEXT] Nothing to draw.")
    arr = arr[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    mmpp = height_mm / arr.shape[0] if len(lines) == 1 else height_mm * len(lines) / arr.shape[0]
    g = mask_to_polys(np.pad(arr, 4), mmpp)
    if g is None:
        raise ToolError("[TOO_SMALL] Text vanished after removing details thinner than the nozzle - make it bigger.")
    return [(hexcolor(color), g)]


def add_text(text: str, view: str = "top", center_px=None, height_mm: float = 8.0, color: str = "#FFFFFF",
             font: str = "arialbd.ttf", rotation_deg: float = 0.0, style: str = "inlay", depth_mm: float = 0.6):
    need_model()
    if style not in STYLES:
        raise ToolError("[BAD_STYLE] style must be 'inlay', 'raised' or 'engrave'.")
    layers = text_layers(text, height_mm, color, font)
    return _add_design("text", text, view, [(c, place(g, view, center_px, rotation_deg)) for c, g in layers],
                       style, depth_mm)


TRACE_MAX_SRC = 3000   # bigger images are traced at this size (long side)
TRACE_WORK = 6000      # edges are found on a grid this fine (long side) for sub-pixel accuracy


def _class_memberships(P, C):
    """P (N,3) pixels, C (n,3) class colors -> (N,n) float32 memberships summing to 1.
    A pixel belongs to its nearest class; an edge pixel that is a blend of two classes (anti-aliasing)
    is split between them by how much of each it holds - that is where the real edge runs inside it."""
    n, N = len(C), len(P)
    out = np.zeros((N, n), np.float32)
    if n == 1:
        out[:] = 1.0
        return out
    C = np.asarray(C, np.float32)
    CC = C @ C.T
    dg = np.diag(CC).copy()
    L2 = np.maximum(dg[:, None] + dg[None, :] - 2 * CC, 1.0)
    for s in range(0, N, 300000):
        p = P[s:s + 300000]
        ar = np.arange(len(p))
        G = p @ C.T
        d2 = (p * p).sum(1)[:, None] - 2 * G + dg[None]
        a = d2.argmin(1)
        La = L2[a]
        traw = (G - G[ar, a][:, None] - CC[a] + dg[a][:, None]) / La
        tc = np.clip(traw, 0.0, 1.0)
        res = d2[ar, a][:, None] - tc * La * (2 * traw - tc)   # distance left after explaining p as a blend
        res[ar, a] = np.inf
        b = res.argmin(1)
        t = tc[ar, b]
        t = np.where(res[ar, b] < 0.0625 * La[ar, b], np.minimum(t, 0.5), 0.0)  # only real blends of the two
        o = out[s:s + len(p)]
        o[ar, a] = 1.0 - t
        o[ar, b] += t
    return out


def _field_to_polys(M, scale_xy, offset_xy, min_area_px=2.0):
    """Soft field (H,W, 0..1, edge at 0.5) -> shapely geometry. The field is upsampled with linear
    interpolation before tracing, so the outline follows the image's edges to a fraction of a pixel.
    Output coords: x = X*sx + ox, y = Y*sy + oy where X,Y are source pixel coords (edge-aligned)."""
    import cv2
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    from shapely import affinity
    pad = 2
    Mp = np.pad(M, pad)
    H, W = Mp.shape
    f = float(max(1.0, min(4.0, TRACE_WORK / max(H, W))))
    Wf, Hf = max(1, round(W * f)), max(1, round(H * f))
    fx, fy = Wf / W, Hf / H
    up = cv2.resize((np.clip(Mp, 0, 1) * 255).round().astype(np.uint8), (Wf, Hf), interpolation=cv2.INTER_LINEAR)
    binm = (up >= 128).astype(np.uint8)
    del up
    contours, hier = cv2.findContours(binm, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    del binm
    if not contours:
        return None
    hier = hier[0]
    min_a = min_area_px * fx * fy
    polys = []
    for i, c in enumerate(contours):
        if hier[i][3] != -1 or len(c) < 3:
            continue
        holes = []
        ch = hier[i][2]
        while ch != -1:
            if len(contours[ch]) >= 3:
                holes.append(contours[ch][:, 0, :].astype(float))
            ch = hier[ch][0]
        pg = Polygon(c[:, 0, :].astype(float), holes)
        if not pg.is_valid:
            pg = pg.buffer(0)
        if not pg.is_empty and pg.area >= min_a:
            polys.append(pg)
    if not polys:
        return None
    g = unary_union(polys)
    # contours run through the centers of the edge cells: push out half a cell to the real edge,
    # then drop the grid's own stair-steps (well under a source pixel)
    g = g.simplify(0.45, preserve_topology=True).buffer(0.5, join_style=2, mitre_limit=2.5)
    if g.is_empty:
        return None
    # working cell center X -> source pixel edge coords: (X + 0.5) / f, minus the padding
    sx, sy = scale_xy
    ox, oy = offset_xy
    return affinity.affine_transform(g, [sx / fx, 0, 0, sy / fy,
                                         ox + sx * (0.5 / fx - pad), oy + sy * (0.5 / fy - pad)])


def _rgb_to_lab(c):
    c = np.asarray(c, np.float64) / 255.0
    c = np.where(c > 0.04045, ((c + 0.055) / 1.055) ** 2.4, c / 12.92)
    xyz = c @ np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]]).T
    xyz = xyz / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])], -1)


def image_palette(pix, flat=None, k: int | None = None, max_colors: int = 6, anchors=None):
    """The real colors of a picture's pixels (N,3) -> (palette (n,3) ints, darkest first; share of pixels per color).
    Near-identical shades count as one color, and the in-between tones of anti-aliased edges and thin lines are
    not colors of their own (a thin dark outline on yellow is yellow + dark, not four browns).
    flat: bool (N,) pixels that are not on an edge. k: wanted number of colors (None = find it).
    anchors: colors that are known but not wanted back (the removed background) - tones fading into them are blends too."""
    pix = np.asarray(pix, np.float64)
    if len(pix) == 0:
        return np.zeros((0, 3), int), np.zeros(0)
    if len(pix) > 300000:
        idx = np.random.default_rng(0).choice(len(pix), 300000, replace=False)
        pix, flat = pix[idx], (flat[idx] if flat is not None else None)
    if flat is None:
        flat = np.ones(len(pix), bool)
    q = (pix // 8).astype(np.int64)
    code = q[:, 0] * 1024 + q[:, 1] * 32 + q[:, 2]
    uniq, inv, cnt = np.unique(code, return_inverse=True, return_counts=True)
    inv = inv.ravel()
    sums = np.stack([np.bincount(inv, pix[:, i], len(uniq)) for i in range(3)], 1)
    fl = np.bincount(inv, flat.astype(float), len(uniq))
    order = np.argsort(-cnt)[:400]
    cl = []   # [sum rgb, count, flat count]
    for i in order:   # greedy: join the first cluster within a just-noticeable step, else start one
        if cnt[i] < max(3, 0.0004 * len(pix)) and cl:
            break
        c = sums[i] / cnt[i]
        lab = _rgb_to_lab(c)
        for e in cl:
            if np.linalg.norm(_rgb_to_lab(e[0] / e[1]) - lab) < 11:
                e[0] += sums[i]; e[1] += cnt[i]; e[2] += fl[i]
                break
        else:
            cl.append([sums[i].copy(), float(cnt[i]), float(fl[i])])
    cent = np.array([e[0] / e[1] for e in cl])
    w = np.array([e[1] for e in cl]) / len(pix)
    fshare = np.array([e[2] / e[1] for e in cl])
    keep = list(range(len(cent)))
    # blends: a tone lying between two other colors that has hardly any solid area of its own
    changed = True
    while changed and len(keep) > 1:
        changed = False
        for c in sorted(keep, key=lambda i: w[i]):
            if fshare[c] > 0.6 and w[c] > 0.01:
                continue
            others = [cent[i] for i in keep if i != c] + [np.asarray(a, float) for a in (anchors if anchors is not None else [])]
            hit = False
            for ai in range(len(others)):
                for bi in range(ai + 1, len(others)):
                    a, b = others[ai], others[bi]
                    ab = b - a
                    L2 = float(ab @ ab)
                    if L2 < 30 * 30:
                        continue
                    t = min(1.0, max(0.0, float((cent[c] - a) @ ab) / L2))
                    dist = float(np.linalg.norm(cent[c] - (a + t * ab)))
                    if dist < max(14.0, 0.16 * L2 ** 0.5):   # on the line between two colors (or right at one end)
                        hit = True
                        break
                if hit:
                    break
            if hit or (w[c] < 0.004 and fshare[c] < 0.5):
                keep.remove(c)
                changed = True
                break
    cent, w, fshare = cent[keep], w[keep], fshare[keep]
    # a color that only exists as thin lines never shows its true tone in the cluster mean: use its far end
    if len(cent) > 1:
        d = ((pix[:, None, :] - cent[None]) ** 2).sum(-1) if len(pix) * len(cent) < 4e6 else None
        if d is None:
            sub = pix[np.random.default_rng(1).choice(len(pix), int(4e6 // len(cent)), replace=False)]
            d = ((sub[:, None, :] - cent[None]) ** 2).sum(-1)
        else:
            sub = pix
        lab = d.argmin(1)
        w = np.bincount(lab, minlength=len(cent)) / len(sub)
        for i in range(len(cent)):
            if fshare[i] < 0.5 and (lab == i).sum() > 8:
                mine = sub[lab == i]
                other = np.delete(cent, i, 0)
                far = np.min(((mine[:, None, :] - other[None]) ** 2).sum(-1), 1)
                cent[i] = mine[far >= np.quantile(far, 0.7)].mean(0)
    n_auto = len(cent)
    want = int(k) if k else min(n_auto, max_colors)
    while len(cent) > max(1, want):   # too many: merge the two closest
        L = _rgb_to_lab(cent)
        dm = np.linalg.norm(L[:, None] - L[None], axis=-1) + np.eye(len(cent)) * 1e9
        i, j = np.unravel_index(dm.argmin(), dm.shape)
        cent[i] = (cent[i] * w[i] + cent[j] * w[j]) / max(1e-9, w[i] + w[j])
        w[i] += w[j]
        cent, w = np.delete(cent, j, 0), np.delete(w, j)
    if len(cent) < want:              # asked for more than the picture clearly has: split by k-means
        base = pix[flat] if flat.sum() > 50 else pix
        cent, labk = kmeans_colors(base, min(want, max(1, len(np.unique(base.astype(np.uint8), axis=0)))))
        w = np.bincount(labk, minlength=len(cent)) / len(base)
    o = np.argsort(np.asarray(cent, float) @ np.array([0.299, 0.587, 0.114]))
    return np.clip(np.round(np.asarray(cent, float)[o]), 0, 255).astype(int), np.asarray(w)[o]


def _despeckle(stack, min_px):
    """stack (H,W,n) memberships: specks smaller than min_px take on what surrounds them (no pinholes left behind)."""
    import cv2
    lab = stack.argmax(-1).astype(np.uint8)
    bad = np.zeros(lab.shape, bool)
    for i in range(stack.shape[-1]):
        n, cc, stats, _ = cv2.connectedComponentsWithStats((lab == i).astype(np.uint8), connectivity=4)
        small = np.nonzero(stats[:, cv2.CC_STAT_AREA] < min_px)[0]
        small = small[small != 0]
        if len(small):
            bad |= np.isin(cc, small)
    if not bad.any() or bad.all():
        return stack
    _, near = cv2.distanceTransformWithLabels(bad.astype(np.uint8), cv2.DIST_L2, 3, labelType=cv2.DIST_LABEL_PIXEL)
    ys, xs = np.nonzero(~bad)
    lut = np.zeros((near.max() + 1, 2), np.int64)
    lut[near[ys, xs]] = np.stack([ys, xs], 1)
    by, bx = np.nonzero(bad)
    src = lut[near[by, bx]]
    out = stack.copy()
    out[by, bx] = stack[src[:, 0], src[:, 1]]
    return out


def trace_bitmap(path: str, width_mm: float = 40.0, colors: int = 1, color_map=None,
                 remove_background: bool = True, threshold: int = 128, invert: bool = False,
                 snap: bool = True, smooth: float = 0.0):
    """Image file -> [(color, geometry centered on 0,0 in mm)] that follows the image's own edges
    (to a fraction of a pixel). smooth 0 = exact; 0..1 rounds off jaggies in the image itself."""
    import cv2
    from PIL import Image
    p = Path(str(path).strip().strip('"')).expanduser()
    if not p.is_file():
        raise ToolError(f"[FILE_NOT_FOUND] {p}")
    im = Image.open(p)
    im.load()
    im = im.convert("RGBA")
    if max(im.size) > TRACE_MAX_SRC:
        k = TRACE_MAX_SRC / max(im.size)
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    arr = np.asarray(im)
    H, W = arr.shape[:2]
    rgb = arr[..., :3].astype(np.float32)
    alpha = arr[..., 3].astype(np.float32) / 255.0
    has_alpha = bool((arr[..., 3] < 250).any())
    colors = int(max(1, min(colors, 8, MAX_SLOTS - 1)))
    # "pure" pixels (not on an edge) pick the palette, so edge blends don't become colors of their own
    u8 = arr[..., :3]
    k3 = np.ones((3, 3), np.uint8)
    rng_ = (cv2.dilate(u8, k3).astype(np.int16) - cv2.erode(u8, k3).astype(np.int16)).sum(-1)
    flat = rng_ < 45
    fields: list[tuple[str, np.ndarray]] = []   # (color, membership field)

    def palette(sample_mask, k, anchors=None):
        mask = sample_mask
        if int(mask.sum()) < 20:
            mask = (alpha > 0.5) if has_alpha else np.ones((H, W), bool)
        if not mask.any():
            raise ToolError("[EMPTY_IMAGE] Nothing left after removing the background.")
        pal, _ = image_palette(rgb[mask], flat[mask], k, anchors=anchors)
        return pal   # darkest first

    kc = colors if colors > 1 else None       # one color: still read the edges against every color in it
    if has_alpha:
        pal = palette(alpha > 0.98, kc)
        Mm = _class_memberships(rgb.reshape(-1, 3), pal).reshape(H, W, -1) * alpha[..., None]
        fg_fields = [Mm[..., i] for i in range(len(pal))]
        bg_field = 1.0 - alpha
    elif remove_background:
        edge = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
        bg = np.median(edge, 0)
        far = np.abs(rgb - bg).sum(-1) > 60
        pal = palette(far, kc, [bg])
        Mm = _class_memberships(rgb.reshape(-1, 3), np.vstack([bg[None], pal])).reshape(H, W, -1)
        fg_fields = [Mm[..., i + 1] for i in range(len(pal))]
        bg_field = Mm[..., 0]
    elif colors == 1:   # plain threshold on brightness (edge exactly where it crosses the threshold)
        gray = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
        fgf = 0.5 + (float(threshold) - gray) / 510.0
        pal = None
        fg_fields, bg_field = [fgf], 1.0 - fgf
    else:
        pal = palette(np.ones((H, W), bool), kc)
        Mm = _class_memberships(rgb.reshape(-1, 3), pal).reshape(H, W, -1)
        fg_fields = [Mm[..., i] for i in range(len(pal))]
        bg_field = None
    if pal is not None and len(fg_fields) + (bg_field is not None) > 1:   # dust and JPEG specks join their surroundings
        st = np.stack(([bg_field] if bg_field is not None else []) + fg_fields, -1)
        st = _despeckle(st, max(4.0, (max(W, H) / 500.0) ** 2))
        o = 1 if bg_field is not None else 0
        if o:
            bg_field = st[..., 0]
        fg_fields = [st[..., i + o] for i in range(len(fg_fields))]
    if colors == 1:
        one = bg_field if invert and bg_field is not None else np.sum(fg_fields, axis=0)
        c = hexcolor(color_map[0]) if color_map else "#FFFFFF"
        fields.append((c, one))
    else:
        merged: dict[str, np.ndarray] = {}
        for rank, fld in enumerate(fg_fields):
            if float(fld.sum()) < 20:
                continue
            c = hexcolor(color_map[rank]) if color_map and rank < len(color_map) else "#%02X%02X%02X" % tuple(pal[rank])
            if snap:
                c = slot_color(slot_index(c))  # only colors that are actually loaded
            merged[c] = (merged[c] + fld) if c in merged else fld
        fields = list(merged.items())
    if smooth and smooth > 0:   # optional: round off jaggies that are in the image itself
        sig = float(min(smooth, 1.0)) * max(2.0, max(W, H) / 300.0)
        fields = [(c, cv2.GaussianBlur(np.ascontiguousarray(f, np.float32), (0, 0), sig)) for c, f in fields]
    mmpp = width_mm / W
    out = []
    for c, fld in fields:
        g = _field_to_polys(np.asarray(fld, np.float32), (mmpp, -mmpp), (-W / 2 * mmpp, H / 2 * mmpp))
        if g is not None and not g.is_empty:
            out.append((c, g))
    if not out:
        raise ToolError("[EMPTY_IMAGE] No shapes found in the image. Try Remove background, Invert, or the threshold.")
    return out


def image_layers(path: str, width_mm: float = 40.0, colors: int = 1, color_map=None,
                 remove_background: bool = True, threshold: int = 128, invert: bool = False, snap: bool = True,
                 smooth: float = 0.0, nozzle: bool = True):
    """Image file -> [(color, geometry centered on 0,0 in mm)]. nozzle=True drops details too thin to print
    at this size (leave it off when the shapes get scaled later; they're filtered at their final size)."""
    layers = trace_bitmap(path, width_mm, colors, color_map, remove_background, threshold, invert, snap, smooth)
    if not nozzle:
        return layers
    from shapely.geometry import MultiPolygon
    out = []
    r = MIN_FEATURE / 2
    for c, g in layers:
        g = g.buffer(-r, join_style=2).buffer(r, join_style=2)
        if g.geom_type == "MultiPolygon":
            g = MultiPolygon([q for q in g.geoms if q.area > 0.15])
        if not g.is_empty:
            out.append((c, g))
    if not out:
        raise ToolError("[EMPTY_IMAGE] No printable shapes found (too small/thin?). Try a larger width_mm, colors=1, or threshold.")
    return out


def add_image(path: str, view: str = "top", center_px=None, width_mm: float = 40.0, colors: int = 1,
              color_map=None, rotation_deg: float = 0.0, style: str = "inlay", depth_mm: float = 0.6,
              remove_background: bool = True, threshold: int = 128, invert: bool = False):
    need_model()
    if style not in STYLES:
        raise ToolError("[BAD_STYLE] style must be 'inlay', 'raised' or 'engrave'.")
    layers = image_layers(path, width_mm, colors, color_map, remove_background, threshold, invert)
    name = Path(str(path).strip().strip('"')).name
    return _add_design("image", name, view, [(c, place(g, view, center_px, rotation_deg)) for c, g in layers],
                       style, depth_mm)


def kmeans_colors(pix: np.ndarray, k: int, iters: int = 25):
    """k-means on RGB pixels (k-means++ init on a sample) -> (palette (k,3) ints, labels)."""
    rng = np.random.default_rng(0)
    sample = pix[rng.choice(len(pix), min(len(pix), 40000), replace=False)]
    cent = [sample[rng.integers(len(sample))]]
    for _ in range(1, k):
        d2 = np.min(((sample[:, None, :] - np.array(cent)[None]) ** 2).sum(-1), axis=1)
        cent.append(sample[rng.choice(len(sample), p=d2 / d2.sum())] if d2.sum() > 0 else sample[0])
    cent = np.array(cent, float)
    for _ in range(iters):
        lab = np.argmin(((sample[:, None, :] - cent[None]) ** 2).sum(-1), axis=1)
        new = np.array([sample[lab == i].mean(0) if (lab == i).any() else cent[i] for i in range(k)])
        if np.allclose(new, cent, atol=0.5):
            break
        cent = new
    labels = np.argmin(((pix[:, None, :] - cent[None]) ** 2).sum(-1), axis=1)
    return np.clip(np.round(cent), 0, 255).astype(int), labels


def _add_design(kind, label, view, layers, style, depth, engrave_fill=True, floor_mm=ENGRAVE_FLOOR):
    did = S["next_id"]
    S["next_id"] += 1
    S["cache"] = {k: v for k, v in S["cache"].items() if k == "hf" or (isinstance(k, tuple) and k[0] == "sil")}
    S["designs"].append({"id": did, "kind": kind, "label": label, "view": view, "layers": layers,
                         "style": style, "depth": float(max(0.2, min(depth, 3.0))),
                         "fill": bool(engrave_fill), "floor": float(max(0.2, min(floor_mm, 2.0)))})
    plan = slot_plan()
    return {"added": did, "kind": kind, "label": label, "style": style, "colors": [c for c, _ in layers],
            "size_mm": [round(float(v), 1) for v in _union_bounds(layers)], "slot_plan": plan,
            "printed_as": [load_slots()[slot_index(c) - 1][0] for c, _ in layers],
            "next": f"preview(view='{view}') to check placement"}


def _union_bounds(layers):
    b = np.array([g.bounds for _, g in layers])
    return [b[:, 2].max() - b[:, 0].min(), b[:, 3].max() - b[:, 1].min()]


def slot_plan() -> dict[str, str]:
    slots = load_slots()
    use: dict[int, list[str]] = {slot_index(S["base_color"]): ["shell"]}
    for d in S["designs"]:
        if d["style"] == "engrave" and not d.get("fill", True):
            continue
        for c, _ in d["layers"]:
            use.setdefault(slot_index(c), []).append(f"design {d['id']} ({d['label']})")
    return {f"slot {i} ({slots[i - 1][0]})": ", ".join(dict.fromkeys(use[i])) for i in sorted(use)}


def list_designs():
    return {"model": S["model_path"], "loaded_filaments": _get_slots()["slots"], "shell_slot": slot_index(S["base_color"]),
            "designs": [{"id": d["id"], "kind": d["kind"], "label": d["label"], "view": d["view"], "style": d["style"],
                         "depth_mm": d["depth"], "colors": [c for c, _ in d["layers"]]} for d in S["designs"]],
            "slot_plan": slot_plan()}


def remove_design(design_id: int):
    before = len(S["designs"])
    S["designs"] = [d for d in S["designs"] if d["id"] != design_id]
    S["cache"] = {}
    if len(S["designs"]) == before:
        raise ToolError(f"[NOT_FOUND] No design {design_id}.")
    return list_designs()


def set_base_color(color: str):
    S["base_color"] = hexcolor(color)
    S["cache"] = {}
    k = slot_index(S["base_color"])
    return {"shell_filament": f"slot {k} ({load_slots()[k - 1][0]})", "slot_plan": slot_plan()}


# ============================================================ 3D construction

def frame_matrix(view: str, t0: float):
    D, U, V = frame(view)
    M = np.eye(4)
    M[:3, 0], M[:3, 1], M[:3, 2], M[:3, 3] = U, V, D, D * t0
    return M


def prism(geom, view: str, t0: float, t1: float) -> trimesh.Trimesh:
    polys = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    parts = [trimesh.creation.extrude_polygon(p, t1 - t0) for p in polys if p.area > 0]
    mesh = trimesh.util.concatenate(parts)
    mesh.apply_transform(frame_matrix(view, t0))
    if mesh.volume < 0:
        mesh.invert()
    return mesh


def heightfield_solid(view, u0, v1, res, top, bot) -> trimesh.Trimesh:
    """Closed solid between two surfaces given on a pixel grid (ny, nx): depth top < bot along D."""
    D, U, V = frame(view)
    ny, nx = top.shape
    ii, jj = np.meshgrid(np.arange(nx), np.arange(ny))
    uu = u0 + (ii + 0.5) * res
    vv = v1 - (jj + 0.5) * res
    def pts(t):
        return (uu[..., None] * U + vv[..., None] * V + t[..., None] * D).reshape(-1, 3)
    verts = np.vstack([pts(top), pts(bot)])
    n = nx * ny
    idx = np.arange(n).reshape(ny, nx)
    a, b, c, d = idx[:-1, :-1].ravel(), idx[:-1, 1:].ravel(), idx[1:, 1:].ravel(), idx[1:, :-1].ravel()
    grid_f = np.vstack([np.stack([a, b, c], 1), np.stack([a, c, d], 1)])
    # every view frame satisfies U x V = -D, so grid order (a,b,c) faces +D: flip it for the near (top) surface
    top_f = grid_f[:, ::-1]
    bot_f = grid_f + n
    ring = np.concatenate([idx[0, :], idx[1:, -1], idx[-1, -2::-1], idx[-2:0:-1, 0]])
    r2 = np.roll(ring, -1)
    side = np.vstack([np.stack([ring, r2, r2 + n], 1), np.stack([ring, r2 + n, ring + n], 1)])
    mesh = trimesh.Trimesh(verts, np.vstack([top_f, bot_f, side]), process=False)
    if mesh.volume < 0:
        mesh.invert()
    return mesh


def surface_depth(body_idx: int, view: str, bounds, margin: float = 1.5):
    key = (body_idx, view, tuple(np.round(bounds, 3)))
    if key in S["cache"].get("hf", {}):
        return S["cache"]["hf"][key]
    body = S["bodies"][body_idx]
    u_min, v_min, u_max, v_max = bounds
    u0, v1 = u_min - margin, v_max + margin
    res = max(HF_RES, float(np.sqrt((u_max - u_min + 2 * margin) * (v_max - v_min + 2 * margin) / 150000.0)))
    nx = int(np.ceil((u_max - u_min + 2 * margin) / res)) + 1
    ny = int(np.ceil((v_max - v_min + 2 * margin) / res)) + 1
    D, U, V = frame(view)
    pu, pv = body.vertices @ U, body.vertices @ V
    tri_u, tri_v = pu[body.faces], pv[body.faces]
    keep = (tri_u.max(1) >= u0) & (tri_u.min(1) <= u0 + nx * res) & (tri_v.max(1) >= v1 - ny * res) & (tri_v.min(1) <= v1)
    depth, _ = rasterize(body.vertices, body.faces[keep], view, u0, v1, res, nx, ny)
    depth = fill_small_gaps(depth)
    out = (u0, v1, depth, res)
    S["cache"].setdefault("hf", {})[key] = out
    return out


def relief_factor(rel: dict, u0: float, v1: float, res: float, shape) -> np.ndarray:
    """Per-pixel 0..1 height of a relief design (3D logo raised with its own shape) on a uv grid.
    rel = {"img": HxW float (row 0 = top of the design), "fw", "fh" (mm), "u", "v", "rot" (deg), "mirror"}."""
    import cv2
    ny, nx = shape
    ii, jj = np.meshgrid(np.arange(nx), np.arange(ny))
    uu = u0 + (ii + 0.5) * res - rel["u"]
    vv = v1 - (jj + 0.5) * res - rel["v"]
    a = -np.radians(rel.get("rot", 0.0))
    x = uu * np.cos(a) - vv * np.sin(a)
    y = uu * np.sin(a) + vv * np.cos(a)
    if rel.get("mirror"):
        x = -x
    img = np.asarray(rel["img"], np.float32)
    H, W = img.shape
    mx = ((x + rel["fw"] / 2) / rel["fw"] * W - 0.5).astype(np.float32)
    my = ((rel["fh"] / 2 - y) / rel["fh"] * H - 0.5).astype(np.float32)
    f = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    return np.clip(f, 0.05, 1.0)


def build():
    """Returns ([[ (name, color, mesh, kind), ...] per body], warnings)."""
    need_model()
    key = hashlib.sha1(json.dumps([[d["id"], d.get("ckey"), d["style"], d["depth"], d.get("fill", True), d.get("floor", ENGRAVE_FLOOR)]
                                   for d in S["designs"]] + [S["base_color"], load_slots()]).encode()).hexdigest()
    if S["cache"].get("build_key") == key:
        return S["cache"]["build"]
    warnings, result = [], []
    pcache = S.setdefault("pcache", {})   # per-design pieces survive edits to other designs (Shell Studio sets "ckey")
    live = set()
    for bi, body in enumerate(S["bodies"]):
        if ("base", bi) not in pcache:
            pcache[("base", bi)] = to_manifold(body)
        live.add(("base", bi))
        base, err = pcache[("base", bi)]
        if base is None:
            warnings.append(f"body {bi}: not a closed solid ({err}) - designs skipped on it")
            result.append([("shell", S["base_color"], body, "base")])
            continue
        pieces = []  # (color, manifold, style, cutter)
        recesses = []  # engraved volumes removed from the shell and from every colored piece
        tz = body.vertices
        for d in S["designs"]:
            ck = (bi, d["ckey"]) if d.get("ckey") else None
            if ck is not None:
                live.add(ck)
                if ck in pcache:
                    cp, cr, cw = pcache[ck]
                    pieces += [list(x) for x in cp]
                    recesses += cr
                    warnings += cw
                    continue
            n_p, n_r, n_w = len(pieces), len(recesses), len(warnings)
            _design_pieces(d, bi, base, tz, pieces, recesses, warnings)
            if ck is not None:
                pcache[ck] = ([tuple(x) for x in pieces[n_p:]], recesses[n_r:], warnings[n_w:])
        _finish_body(bi, base, pieces, recesses, result)
    for k in [k for k in pcache if k not in live]:
        del pcache[k]
    S["cache"].update(build_key=key, build=(result, warnings))
    return result, warnings


def _design_pieces(d, bi, base, tz, pieces, recesses, warnings):
    if True:
        if True:
            D, U, V = frame(d["view"])
            td = tz @ D
            t_lo, t_hi = td.min() - 5, td.max() + 5
            for color, geom in d["layers"]:
                u0, v1, sd, hres = surface_depth(bi, d["view"], geom.bounds)
                valid = np.isfinite(sd)
                if not valid.any():
                    continue
                outside = np.nanmin(sd[valid]) - 4
                pr, _ = to_manifold(prism(geom, d["view"], t_lo, t_hi))
                if pr is None:
                    warnings.append(f"design {d['id']}: couldn't build its shape")
                    continue
                if d["style"] == "through":  # color the full shell thickness (e.g. the inside wall of a hole)
                    piece = base ^ pr
                    if not is_empty(piece):
                        pieces.append([color, piece, "inlay", pr])
                    continue
                if d["style"] == "engrave":
                    rtop = np.where(valid, sd - 1.0, outside)
                    rbot = np.where(valid, sd + d["depth"], outside + 1)
                    rslab, _ = to_manifold(heightfield_solid(d["view"], u0, v1, hres, rtop, rbot))
                    if rslab is None:
                        warnings.append(f"design {d['id']}: couldn't build its shape")
                        continue
                    recess = pr ^ rslab
                    if is_empty(base ^ recess):
                        warnings.append(f"design {d['id']} doesn't touch body {bi} from view '{d['view']}'")
                        continue
                    recesses.append(recess)
                    if d.get("fill", True):
                        ftop = np.where(valid, sd + d["depth"], outside)
                        fbot = np.where(valid, sd + d["depth"] + d.get("floor", ENGRAVE_FLOOR), outside + 1)
                        fslab, _ = to_manifold(heightfield_solid(d["view"], u0, v1, hres, ftop, fbot))
                        if fslab is not None:
                            fcut = pr ^ fslab
                            floor = base ^ fcut
                            if not is_empty(floor):
                                pieces.append([color, floor, "engrave", fcut])
                    continue
                if d["style"] == "inlay":
                    top = np.where(valid, sd - 1.0, outside)
                    bot = np.where(valid, sd + d["depth"], outside + 1)
                else:
                    lift = d["depth"] * relief_factor(d.get("relief"), u0, v1, hres, sd.shape) if d.get("relief") else d["depth"]
                    top = np.where(valid, sd - lift, outside)
                    bot = np.where(valid, sd + 0.3, outside + 1)
                slab, _ = to_manifold(heightfield_solid(d["view"], u0, v1, hres, top, bot))
                if slab is None:
                    warnings.append(f"design {d['id']}: couldn't build its shape")
                    continue
                cutter = pr ^ slab  # reaches 1 mm outside the surface, so no faces coincide with the shell's skin
                piece = (base ^ cutter) if d["style"] == "inlay" else (cutter - base)
                if is_empty(piece):
                    warnings.append(f"design {d['id']} ({color}) doesn't touch body {bi} from view '{d['view']}'")
                    continue
                pieces.append([color, piece, d["style"], cutter])


def _finish_body(bi, base, pieces, recesses, result):
    if True:
        for i in range(len(pieces)):  # later designs cover earlier ones
            for j in range(i + 1, len(pieces)):
                if pieces[i][2] == pieces[j][2] or {pieces[i][2], pieces[j][2]} == {"inlay", "engrave"}:
                    pieces[i][1] = pieces[i][1] - pieces[j][3]
        shell = base
        for p in pieces:
            if p[2] in ("inlay", "engrave"):
                shell = shell - p[3]
        for rc in recesses:
            shell = shell - rc
            for p in pieces:
                p[1] = p[1] - rc
        base_slot = slot_index(S["base_color"])
        by_slot: dict[int, Any] = {}
        for color, man, style, _cut in pieces:
            if is_empty(man):
                continue
            k = slot_index(color)
            by_slot[k] = (by_slot[k] + man) if k in by_slot else man
        shell_mesh = shell + by_slot.pop(base_slot) if base_slot in by_slot else shell  # same filament = same part
        parts = [("shell", slot_color(base_slot), from_manifold(shell_mesh), "base")]
        for k, man in sorted(by_slot.items()):
            parts.append((f"design slot {k} {load_slots()[k - 1][0]}", slot_color(k), from_manifold(man), "design"))
        result.append(parts)


# ============================================================ 3MF export (Bambu/Orca project layout)

def _mesh_xml(mesh: trimesh.Trimesh) -> str:
    v = np.asarray(mesh.vertices)
    f = np.asarray(mesh.faces)
    vs = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in v)
    ts = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
    return f"    <mesh>\n     <vertices>\n{vs}\n     </vertices>\n     <triangles>\n{ts}\n     </triangles>\n    </mesh>\n"


def export_3mf(path: str | None = None):
    need_model()
    parts_per_body, warnings = build()
    plan = slot_plan()
    slot_of = {sc: i + 1 for i, (_, sc) in enumerate(load_slots())}
    src = Path(S["model_path"])
    out = Path(path.strip().strip('"')) if path else src.with_name(src.stem + "_designed.3mf")
    allv = np.vstack([m.vertices for parts in parts_per_body for _, _, m, _ in parts])
    lo, hi = allv.min(0), allv.max(0)
    shift = np.array([BED_CENTER[0] - (lo[0] + hi[0]) / 2, BED_CENTER[1] - (lo[1] + hi[1]) / 2, -lo[2]])
    ns = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
          'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
          'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/1.0"')
    sub_objs, main_objs, items, settings, next_id = [], [], [], [], 1
    for bi, parts in enumerate(parts_per_body):
        comp_ids = []
        for name, color, mesh, kind in parts:
            m = mesh.copy()
            m.apply_translation(shift)
            oid = next_id; next_id += 1
            sub_objs.append(f'  <object id="{oid}" p:UUID="{uuid.uuid4()}" type="model">\n{_mesh_xml(m)}  </object>\n')
            comp_ids.append((oid, name, slot_of[color]))
        aid = next_id; next_id += 1
        comps = "".join(f'    <component p:path="/3D/Objects/object_1.model" objectid="{oid}" p:UUID="{uuid.uuid4()}" '
                        f'transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n' for oid, _, _ in comp_ids)
        main_objs.append(f'  <object id="{aid}" p:UUID="{uuid.uuid4()}" type="model">\n   <components>\n{comps}   </components>\n  </object>\n')
        items.append(f'  <item objectid="{aid}" p:UUID="{uuid.uuid4()}" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/>\n')
        title = f"{src.stem}" + (f" body {bi + 1}" if len(parts_per_body) > 1 else "")
        ps = "".join(f'    <part id="{oid}" subtype="normal_part">\n     <metadata key="name" value="{nm}"/>\n'
                     f'     <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
                     f'     <metadata key="extruder" value="{slot}"/>\n    </part>\n' for oid, nm, slot in comp_ids)
        settings.append(f'  <object id="{aid}">\n   <metadata key="name" value="{title}"/>\n'
                        f'   <metadata key="extruder" value="1"/>\n{ps}  </object>\n')
    main = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" {ns} requiredextensions="p">\n'
            f' <metadata name="Application">BambuStudio-02.00.00.00</metadata>\n'
            f' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <metadata name="Title">{src.stem}</metadata>\n'
            f' <resources>\n{"".join(main_objs)} </resources>\n <build p:UUID="{uuid.uuid4()}">\n{"".join(items)} </build>\n</model>\n')
    sub = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" {ns} requiredextensions="p">\n'
           f' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n{"".join(sub_objs)} </resources>\n <build/>\n</model>\n')
    plate = ('  <plate>\n   <metadata key="plater_id" value="1"/>\n   <metadata key="plater_name" value=""/>\n'
             '   <metadata key="locked" value="false"/>\n' +
             "".join(f'   <model_instance>\n    <metadata key="object_id" value="{m.split(chr(34))[1]}"/>\n'
                     f'    <metadata key="instance_id" value="0"/>\n   </model_instance>\n' for m in main_objs) + '  </plate>\n')
    model_settings = f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n{"".join(settings)}{plate}</config>\n'
    ctypes_xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
                  ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
                  ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
                  ' <Default Extension="png" ContentType="image/png"/>\n'
                  ' <Default Extension="config" ContentType="text/xml"/>\n</Types>\n')
    rels = ('<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
    model_rels = ('<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                  ' <Relationship Target="/3D/Objects/object_1.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ctypes_xml)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", main)
        z.writestr("3D/_rels/3dmodel.model.rels", model_rels)
        z.writestr("3D/Objects/object_1.model", sub)
        z.writestr("Metadata/model_settings.config", model_settings)
    summary = [{"body": bi, "parts": [{"part": n, "color": c, "slot": slot_of[c], "triangles": int(len(m.faces))}
                                      for n, c, m, _ in parts]} for bi, parts in enumerate(parts_per_body)]
    return {"saved": str(out), "slot_plan": plan, "objects": summary, "warnings": warnings,
            "in_slicer": "Open in Anycubic Slicer Next; each part is already on the ACE slot holding its filament "
                         f"({', '.join(f'{i + 1}={n}' for i, (n, _) in enumerate(load_slots()))})."}


# ============================================================ extra helpers (added live)
def _set_slots(colors: list[str] | None = None, names: list[str] | None = None):
    """Set the filaments loaded in slots 1-16 (AMS/ACE order), e.g. colors=["white","yellow","black","blue"] or hex codes."""
    colors = colors or []
    if not 1 <= len(colors) <= MAX_SLOTS:
        raise ToolError(f"[BAD_ARGS] Give 1-{MAX_SLOTS} colors in slot order.")
    names = names or [c if not c.startswith("#") else f"slot {i + 1}" for i, c in enumerate(colors)]
    save_slots([[n, hexcolor(c)] for n, c in zip(names, colors)])
    S["cache"] = {}
    return {"slots": load_slots()}


def _get_slots():
    """Show the loaded filaments by slot (shared with the Shell Studio app)."""
    pr = load_printer()
    unit = {"bambu": "AMS", "anycubic": "ACE"}.get(pr)
    return {"printer": pr,
            "slots": {f"slot {i + 1}" + (f" ({unit} {i // 4 + 1}-{i % 4 + 1})" if unit else ""): f"{n} {c}"
                      for i, (n, c) in enumerate(load_slots())}}


EXTRA: dict[str, Any] = {"set_slots": _set_slots, "get_slots": _get_slots}


def extra(function: str = "", args_json: str = "{}"):
    if not function:
        return {k: (f.__doc__ or "").strip() for k, f in EXTRA.items()} or {"note": "no extra helpers yet"}
    if function not in EXTRA:
        raise ToolError(f"[UNKNOWN] {function}. Available: {list(EXTRA)}")
    return EXTRA[function](**json.loads(args_json or "{}"))


# ============================================================ design generators (patterns, SVG, references, variants)

def _snap(c: str) -> str:
    return slot_color(slot_index(c))


def _uv_grid_mask_to_geom(mask: np.ndarray, u0: float, v1: float, res: float):
    """Mask on a uv grid (row 0 = v1, col 0 = u0) -> shapely geometry in uv mm."""
    from shapely import affinity
    g = mask_to_polys(mask, res)
    if g is None:
        return None
    h, w = mask.shape
    return affinity.translate(g, u0 + w * res / 2, v1 - h * res / 2)


def silhouette(view: str, res: float = 0.4):
    key = ("sil", view)
    if key in S["cache"]:
        return S["cache"][key]
    D, U, V = frame(view)
    pts = all_verts()
    pu, pv = pts @ U, pts @ V
    u0, v1 = pu.min() - 1, pv.max() + 1
    nx, ny = int((pu.max() - pu.min() + 2) / res) + 1, int((pv.max() - pv.min() + 2) / res) + 1
    verts = np.vstack([b.vertices for b in S["bodies"]])
    faces, off = [], 0
    for b in S["bodies"]:
        faces.append(b.faces + off); off += len(b.vertices)
    _, fid = rasterize(verts, np.vstack(faces), view, u0, v1, res, nx, ny)
    g = _uv_grid_mask_to_geom(fid >= 0, u0, v1, res)
    S["cache"][key] = g
    return g


def region_geom(view: str, region: dict | None, margin_mm: float = 0.0):
    """region: None/{'type':'full'} = whole visible face; {'type':'rect','px':[x0,y0,x1,y1]};
    {'type':'circle','px':[cx,cy,r_px]}; {'type':'ellipse','px':[cx,cy,rx,ry]};
    {'type':'polygon','px':[[x,y],...]} - pixels of that view's preview."""
    from shapely.geometry import Point, Polygon, box
    from shapely import affinity
    m = S["views"].get(view) or view_mapping(view)
    def uv(x, y):
        return px_to_uv(view, [x, y])
    full = silhouette(view)
    r = (region or {"type": "full"})
    t = r.get("type", "full")
    if t == "full":
        g = full
    elif t == "rect":
        x0, y0, x1, y1 = r["px"]
        (a, b), (c, d) = uv(x0, y1), uv(x1, y0)
        g = box(min(a, c), min(b, d), max(a, c), max(b, d))
    elif t == "circle":
        cx, cy, rr = r["px"]
        g = Point(*uv(cx, cy)).buffer(rr * m["res"], 64)
    elif t == "ellipse":
        cx, cy, rx, ry = r["px"]
        g = affinity.scale(Point(*uv(cx, cy)).buffer(1, 64), rx * m["res"], ry * m["res"])
    elif t == "polygon":
        g = Polygon([uv(x, y) for x, y in r["px"]]).buffer(0)
    else:
        raise ToolError("[BAD_REGION] type must be full, rect, circle, ellipse or polygon.")
    if full is not None and t != "full":
        g = g.intersection(full)
    if margin_mm > 0:
        g = g.buffer(-margin_mm, join_style=2)
    if g is None or g.is_empty:
        raise ToolError("[EMPTY_REGION] The region doesn't cover the part from this view (or the margin ate it).")
    return g


def _noise(shape, scale_px: float, seed: int, octaves: int = 3) -> np.ndarray:
    from PIL import Image
    rng = np.random.default_rng(seed)
    h, w = shape
    out = np.zeros(shape)
    amp, tot = 1.0, 0.0
    for o in range(octaves):
        s = max(2.0, scale_px / (2 ** o))
        gh, gw = int(h / s) + 3, int(w / s) + 3
        g = Image.fromarray((rng.random((gh, gw)) * 255).astype(np.uint8)).resize((int(gw * s), int(gh * s)), Image.BICUBIC)
        out += amp * (np.asarray(g, float)[:h, :w] / 255.0)
        tot += amp; amp *= 0.5
    return out / tot


def _bands(bounds, width, gap, angle):
    """Parallel strips covering bounds."""
    from shapely.geometry import box
    from shapely import affinity
    minx, miny, maxx, maxy = bounds
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    L = float(np.hypot(maxx - minx, maxy - miny)) + 2 * (width + gap)
    strips, y, i = [], -L / 2, 0
    while y < L / 2:
        strips.append((i, affinity.rotate(box(cx - L / 2, cy + y, cx + L / 2, cy + y + width), angle, origin=(cx, cy))))
        y += width + gap; i += 1
    return strips


def pattern_layers(kind: str, area, colors: list[str], p: dict):
    """-> list of (color, geometry) in uv mm, clipped to area."""
    from shapely.geometry import Point, Polygon, LineString, MultiPoint, box
    from shapely.ops import unary_union
    from shapely import affinity
    import shapely
    minx, miny, maxx, maxy = area.bounds
    cols = [_snap(c) for c in colors] or [_snap("white")]
    rng = np.random.default_rng(int(p.get("seed", 1)))
    size = float(p.get("size", 6.0))
    line = max(0.6, float(p.get("line_width", 1.0)))
    angle = float(p.get("angle", 0.0))
    buckets: dict[str, list] = {c: [] for c in cols}

    def put(i, g):
        buckets[cols[i % len(cols)]].append(g)

    if kind == "stripes":
        for i, g in _bands(area.bounds, float(p.get("width", size)), float(p.get("gap", size)), angle):
            put(i, g)
    elif kind == "chevron":
        w, gap, period = float(p.get("width", size)), float(p.get("gap", size)), float(p.get("period", size * 4))
        amp = float(p.get("amplitude", period / 2))
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        L = float(np.hypot(maxx - minx, maxy - miny)) + period * 2
        xs = np.arange(-L / 2, L / 2 + period, period / 2)
        y, i = -L / 2, 0
        while y < L / 2:
            pts = [(cx + x, cy + y + (amp if k % 2 else 0)) for k, x in enumerate(xs)]
            put(i, affinity.rotate(LineString(pts).buffer(w / 2, cap_style=2, join_style=2), angle, origin=(cx, cy)))
            y += w + gap; i += 1
    elif kind == "waves":
        w, gap, period = float(p.get("width", size)), float(p.get("gap", size)), float(p.get("period", size * 4))
        amp = float(p.get("amplitude", size))
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        L = float(np.hypot(maxx - minx, maxy - miny)) + period * 2
        xs = np.linspace(-L / 2, L / 2, int(L / period * 24) + 2)
        y, i = -L / 2, 0
        while y < L / 2:
            pts = [(cx + x, cy + y + amp * np.sin(2 * np.pi * x / period)) for x in xs]
            put(i, affinity.rotate(LineString(pts).buffer(w / 2), angle, origin=(cx, cy)))
            y += w + gap; i += 1
    elif kind == "checker":
        i = 0
        for gx, x in enumerate(np.arange(minx - size, maxx + size, size)):
            for gy, y in enumerate(np.arange(miny - size, maxy + size, size)):
                if (gx + gy) % 2 == 0:
                    put((gx // 2 + gy // 2), affinity.rotate(box(x, y, x + size, y + size), angle, origin=area.centroid))
    elif kind in ("dots", "halftone"):
        sp = float(p.get("spacing", size * 1.6))
        r = float(p.get("radius", size / 2))
        i = 0
        for gy, y in enumerate(np.arange(miny - sp, maxy + sp, sp * 0.866)):
            off = sp / 2 if gy % 2 else 0
            for x in np.arange(minx - sp + off, maxx + sp, sp):
                rr = r
                if kind == "halftone":  # dots shrink along the angle direction
                    t = ((x - minx) * np.cos(np.radians(angle)) + (y - miny) * np.sin(np.radians(angle)))
                    span = (maxx - minx) * abs(np.cos(np.radians(angle))) + (maxy - miny) * abs(np.sin(np.radians(angle)))
                    rr = r * max(0.0, 1 - t / max(span, 1e-6))
                if rr >= 0.45:
                    put(i, Point(x, y).buffer(rr, 24)); i += 1 if p.get("mix_colors") else 0
    elif kind == "hex":
        R = size
        filled = bool(p.get("filled", False))
        w3 = np.sqrt(3) * R
        i = 0
        for row, y in enumerate(np.arange(miny - 2 * R, maxy + 2 * R, 1.5 * R)):
            for x in np.arange(minx - w3 + (w3 / 2 if row % 2 else 0), maxx + w3, w3):
                hexagon = Polygon([(x + R * np.cos(np.pi / 6 + k * np.pi / 3), y + R * np.sin(np.pi / 6 + k * np.pi / 3)) for k in range(6)])
                if filled:
                    put(int(rng.integers(len(cols))) if p.get("random_colors", True) else i, hexagon.buffer(-line / 2)); i += 1
                else:
                    put(0, hexagon.exterior.buffer(line / 2))
    elif kind in ("camo", "topo"):
        res = 0.3
        nx, ny = int((maxx - minx) / res) + 2, int((maxy - miny) / res) + 2
        n = _noise((ny, nx), float(p.get("scale", 18.0)) / res, int(p.get("seed", 1)))
        if kind == "camo":
            levels = np.quantile(n, np.linspace(0, 1, len(cols) + 2)[1:-1])
            idx = np.digitize(n, levels)
            for k in range(1, len(cols) + 1):  # level 0 stays shell color
                g = _uv_grid_mask_to_geom(idx == k, minx, maxy, res)
                if g is not None:  # smooth the pixel stair-steps into organic curves
                    g = g.buffer(0.7, join_style=1).buffer(-1.4, join_style=1).buffer(0.7, join_style=1).simplify(0.08)
                    if not g.is_empty:
                        buckets[cols[(k - 1) % len(cols)]].append(g)
        else:
            import cv2
            lv = int(p.get("levels", 10))
            for k, t in enumerate(np.linspace(n.min(), n.max(), lv + 2)[1:-1]):
                cs, _ = cv2.findContours(((n > t) * 255).astype(np.uint8), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
                for c in cs:
                    if len(c) > 4:
                        pts = [(minx + (x + 0.5) * res, maxy - (y + 0.5) * res) for x, y in c[:, 0, :]]
                        put(k, LineString(pts + [pts[0]]).buffer(line / 2))
    elif kind == "splatter":
        cnt = int(p.get("count", 60))
        rmin, rmax = float(p.get("min_radius", 0.8)), float(p.get("max_radius", size))
        for k in range(cnt):
            c = Point(rng.uniform(minx, maxx), rng.uniform(miny, maxy))
            r = rmin + (rmax - rmin) * rng.random() ** 2.5
            blob = c.buffer(r, 24)
            for _ in range(int(rng.integers(0, 5))):  # droplets
                a, d = rng.uniform(0, 2 * np.pi), r * rng.uniform(1.2, 2.2)
                blob = blob.union(Point(c.x + d * np.cos(a), c.y + d * np.sin(a)).buffer(max(0.5, r * rng.uniform(0.15, 0.35)), 16))
            put(int(rng.integers(len(cols))), blob)
    elif kind == "shards":
        pts = MultiPoint([(rng.uniform(minx - size, maxx + size), rng.uniform(miny - size, maxy + size))
                          for _ in range(int((maxx - minx) * (maxy - miny) / (size * size)) + 8)])
        for tri in shapely.delaunay_triangles(pts).geoms:
            if rng.random() < float(p.get("density", 0.55)):
                put(int(rng.integers(len(cols))), tri.buffer(-line / 2, join_style=2))
    elif kind == "sunburst":
        rays = int(p.get("rays", 24))
        c = area.centroid
        R = float(np.hypot(maxx - minx, maxy - miny))
        for k in range(rays):
            if k % 2 == 0:
                a0, a1 = 2 * np.pi * k / rays + np.radians(angle), 2 * np.pi * (k + 1) / rays + np.radians(angle)
                put(k // 2, Polygon([(c.x, c.y), (c.x + R * np.cos(a0), c.y + R * np.sin(a0)), (c.x + R * np.cos(a1), c.y + R * np.sin(a1))]))
    else:
        raise ToolError("[BAD_PATTERN] kind must be stripes, chevron, waves, checker, dots, halftone, hex, camo, topo, splatter, shards or sunburst.")
    out = []
    for c, geoms in buckets.items():
        if not geoms:
            continue
        g = unary_union(geoms).intersection(area)
        r = MIN_FEATURE / 2
        g = g.buffer(-r, join_style=2).buffer(r, join_style=2)
        if not g.is_empty and g.area > 0.2:
            out.append((c, g))
    return out


def add_pattern(kind: str, view: str = "top", colors=None, region=None, margin_mm: float = 2.0,
                style: str = "inlay", depth_mm: float = 0.6, params=None):
    need_model()
    if style not in STYLES:
        raise ToolError("[BAD_STYLE] style must be 'inlay', 'raised' or 'engrave'.")
    area = region_geom(view, region, margin_mm)
    layers = pattern_layers(kind, area, list(colors or ["white"]), dict(params or {}))
    if not layers:
        raise ToolError("[EMPTY_PATTERN] Pattern came out empty - make size/line_width bigger.")
    return _add_design("pattern", kind, view, layers, style, depth_mm)


def svg_layers(svg: str, width_mm: float = 40.0, snap: bool = True):
    """SVG markup or .svg path -> [(snapped color, geometry centered on 0,0 in mm)]."""
    import svgelements as se
    from shapely.geometry import Polygon, LineString
    from shapely.ops import unary_union
    from shapely import affinity
    src = svg.strip()
    data = Path(src.strip('"')).read_text(encoding="utf-8") if (len(src) < 400 and Path(src.strip('"')).is_file()) else src
    doc = se.SVG.parse(io.StringIO(data), reify=True)
    # after reify, coordinates are in the document's own units: 0..width x 0..height (viewBox already applied)
    vb = doc.viewbox
    vw = float(doc.width) if doc.width else (float(vb.width) if vb is not None and vb.width else 100.0)
    vh = float(doc.height) if doc.height else (float(vb.height) if vb is not None and vb.height else 100.0)
    vx = vy = 0.0
    k = width_mm / vw
    def tr(x, y):
        return ((x - vx - vw / 2) * k, (vh / 2 - (y - vy)) * k)
    per_color: dict[str, list] = {}
    for el in doc.elements():
        if not isinstance(el, se.Shape):
            continue
        path = se.Path(el)
        if len(path) == 0:
            continue
        fill = el.fill if el.fill is not None and el.fill.value is not None else None
        stroke = el.stroke if el.stroke is not None and el.stroke.value is not None else None
        rings = []
        for sp in path.as_subpaths():
            pts = []
            for seg in sp:   # straight segments keep their exact corners; curves are sampled finely
                if isinstance(seg, se.Move):
                    if seg.end is not None:
                        pts.append(tr(seg.end.x, seg.end.y))
                elif isinstance(seg, (se.Line, se.Close)):
                    if seg.end is not None:
                        pts.append(tr(seg.end.x, seg.end.y))
                else:
                    try:
                        ln = seg.length(error=1e-3) * k
                    except Exception:
                        ln = 0
                    n = int(min(2000, max(4, ln / 0.08)))
                    pts += [tr(q.x, q.y) for q in (seg.point(t) for t in np.linspace(0, 1, n + 1)[1:])]
            if len(pts) >= 2 and np.allclose(pts[0], pts[-1]):
                pts = pts[:-1]
            rings.append(pts)
        if fill is not None and str(fill).lower() not in ("none", "transparent"):
            polys = [Polygon(r).buffer(0) for r in rings if len(r) >= 3]
            while len(polys) > 1:  # even-odd: holes punch through (pairwise, so many rings stay fast)
                polys = [polys[i].symmetric_difference(polys[i + 1]) if i + 1 < len(polys) else polys[i]
                         for i in range(0, len(polys), 2)]
            g = polys[0] if polys else None
            if g is not None and not g.is_empty:
                c = "#%02X%02X%02X" % (fill.red, fill.green, fill.blue)
                c = _snap(c) if snap else c
                per_color.setdefault(c, []).append(g)
        if stroke is not None and str(stroke).lower() not in ("none", "transparent"):
            sw = max(MIN_FEATURE * 1.6, float(el.stroke_width or 1) * k)
            g = unary_union([LineString(r).buffer(sw / 2) for r in rings if len(r) >= 2])
            c = "#%02X%02X%02X" % (stroke.red, stroke.green, stroke.blue)
            c = _snap(c) if snap else c
            per_color.setdefault(c, []).append(g)
    if not per_color:
        raise ToolError("[EMPTY_SVG] No filled or stroked shapes found in the SVG.")
    layers = []
    order = list(per_color)
    for i, c in enumerate(order):  # later colors sit on top: cut them out of earlier ones
        g = unary_union(per_color[c])
        for later in order[i + 1:]:
            g = g.difference(unary_union(per_color[later]))
        r = MIN_FEATURE / 2
        g = g.buffer(-r, join_style=2).buffer(r, join_style=2)
        if not g.is_empty:
            layers.append((c, g))
    if not layers:
        raise ToolError("[TOO_SMALL] SVG details vanished below the nozzle size - make width_mm bigger.")
    return layers


def add_svg(svg: str, view: str = "top", center_px=None, width_mm: float = 40.0, rotation_deg: float = 0.0,
            style: str = "inlay", depth_mm: float = 0.6, default_color: str = "white"):
    """svg = SVG markup or a path to an .svg file. Fill colors snap to loaded filaments; strokes become
    lines of their stroke-width; fill='none' shapes without stroke are ignored."""
    need_model()
    if style not in STYLES:
        raise ToolError("[BAD_STYLE] style must be 'inlay', 'raised' or 'engrave'.")
    layers = svg_layers(svg, width_mm)
    return _add_design("svg", "svg", view, [(c, place(g, view, center_px, rotation_deg)) for c, g in layers],
                       style, depth_mm)


def analyze_reference(path: str, colors: int = 5) -> dict[str, Any]:
    from PIL import Image
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_file():
        raise ToolError(f"[FILE_NOT_FOUND] {p}")
    im = Image.open(p).convert("RGB")
    im.thumbnail((640, 640))
    pix = np.asarray(im).reshape(-1, 3).astype(float)
    pal, lab = kmeans_colors(pix, int(max(2, min(colors, 8))))
    share = np.bincount(lab, minlength=len(pal)) / len(lab)
    slots = load_slots()
    found = []
    for k in np.argsort(-share):
        c = "#%02X%02X%02X" % tuple(pal[k])
        found.append({"color": c, "share": round(float(share[k]), 3), "prints_as": slots[slot_index(c) - 1][0]})
    gray = np.asarray(im.convert("L"), float)
    edges = float(np.mean(np.abs(np.diff(gray, axis=1)) > 30) + np.mean(np.abs(np.diff(gray, axis=0)) > 30)) / 2
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return {"_png": buf.getvalue(), "reference": p.name, "colors": found,
            "busy_edges": round(edges, 3),
            "hint": "Describe the style (stripes? camo? geometric? splatter? motif?), then recreate it with add_pattern "
                    "(+ add_svg for custom motifs) using the filament colors above. Make 2-3 variants with save_variant."}


def clear_designs():
    S["designs"] = []
    S["cache"] = {k: v for k, v in S["cache"].items() if k in ("hf",) or (isinstance(k, tuple) and k[0] == "sil")}
    return {"cleared": True}


VARIANTS_FILE = CONFIG_FILE.with_name("variants.pkl")


def _variants() -> dict:
    """Saved variants, kept on disk (variants.pkl) so they survive Bionic/server restarts."""
    if "variants" not in S:
        S["variants"] = {}
        try:
            import pickle
            if VARIANTS_FILE.is_file():
                S["variants"] = pickle.loads(VARIANTS_FILE.read_bytes())
        except Exception:
            S["variants"] = {}
    return S["variants"]


def _save_variants_file():
    import pickle
    tmp = VARIANTS_FILE.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(S["variants"]))
    os.replace(tmp, VARIANTS_FILE)


def save_variant(name: str = "", variant: str = ""):
    import copy
    name = name or variant
    if not name:
        raise ToolError("[BAD_ARGS] give a variant name")
    _variants()[name] = {"designs": copy.deepcopy(S["designs"]), "base_color": S["base_color"],
                         "model_path": S.get("model_path")}
    _save_variants_file()
    return {"saved": name, "designs": len(S["designs"]), "variants": list(S["variants"])}


def load_variant(name: str = "", variant: str = ""):
    import copy
    name = name or variant
    v = _variants().get(name)
    if v is None:
        raise ToolError(f"[NOT_FOUND] No variant '{name}'. Saved: {list(S['variants'])}")
    if v.get("model_path") and S.get("model_path") and Path(v["model_path"]) != Path(S["model_path"]):
        raise ToolError(f"[WRONG_MODEL] Variant '{name}' was made on {v['model_path']} - load_model that file first.")
    S["designs"] = copy.deepcopy(v["designs"])
    S["base_color"] = v["base_color"]
    S["cache"] = {k: val for k, val in S["cache"].items() if k == "hf" or (isinstance(k, tuple) and k[0] == "sil")}
    return list_designs()


def list_variants():
    return {n: {"designs": len(v["designs"]), "labels": [d["label"] for d in v["designs"]], "model": v.get("model_path")}
            for n, v in _variants().items()}


# variant save/load reachable through extra() as well (works without restarting the server)
EXTRA.update({"save_variant": save_variant, "load_variant": load_variant, "list_variants": list_variants})
