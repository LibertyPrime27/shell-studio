"""Shell Studio extras on top of the shell-designer engine (sd_impl):
raised-rim detection around holes, image -> SVG tracing, 3D design files (STL/OBJ/3MF logos)
flattened to outlines or kept as a relief, and model orientation helpers."""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np


# ------------------------------------------------------------------ raised rims around holes

def surface_maps(m, view: str, res: float = 0.25):
    """Height (toward the viewer) of the visible surface on a uv grid, its local relief
    (height minus a 6 mm smoothed surface) and slope."""
    import cv2
    key = ("maps", view, res)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    D, U, V = m.frame(view)
    pts = m.all_verts()
    pu, pv = pts @ U, pts @ V
    u0, v1 = pu.min() - 2, pv.max() + 2
    nx = int((pu.max() - pu.min() + 4) / res) + 1
    ny = int((pv.max() - pv.min() + 4) / res) + 1
    verts = np.vstack([b.vertices for b in m.S["bodies"]])
    faces, off = [], 0
    for b in m.S["bodies"]:
        faces.append(b.faces + off)
        off += len(b.vertices)
    depth, _ = m.rasterize(verts, np.vstack(faces), view, u0, v1, res, nx, ny)
    valid = np.isfinite(depth)
    h = np.where(valid, -depth, 0.0)
    w = valid.astype(np.float64)
    sig = 6.0 / res
    base = cv2.GaussianBlur(h * w, (0, 0), sig) / np.maximum(cv2.GaussianBlur(w, (0, 0), sig), 1e-6)
    rel = np.where(valid, h - base, 0.0)
    gy, gx = np.gradient(np.where(valid, h, np.nan), res)
    slope = np.nan_to_num(np.hypot(gx, gy), nan=0.0)
    out = {"u0": u0, "v1": v1, "res": res, "valid": valid, "rel": rel, "slope": slope, "nx": nx, "ny": ny, "height": h}
    m.S["cache"][key] = out
    return out


def _poly_mask(g, shape, u0, v1, res):
    import cv2
    H, W = shape
    mask = np.zeros((H, W), np.uint8)
    gs = list(g.geoms) if hasattr(g, "geoms") else [g]
    for p in gs:
        if p.is_empty or p.geom_type != "Polygon":
            continue
        cv2.fillPoly(mask, [np.array([((x - u0) / res, (v1 - y) / res) for x, y in p.exterior.coords], np.int32)], 1)
        for r in p.interiors:
            cv2.fillPoly(mask, [np.array([((x - u0) / res, (v1 - y) / res) for x, y in r.coords], np.int32)], 0)
    return mask.astype(bool)


def smooth_geom(g, r: float = 0.3):
    """Remove pixel stair-steps from a traced outline (close small notches, open small bumps)."""
    if g is None or g.is_empty:
        return g
    g = g.buffer(r, join_style=1).buffer(-2 * r, join_style=1).buffer(r, join_style=1)
    return g.simplify(0.03)


def hole_list(m, view: str):
    """Openings in the shell seen from a view, traced on a fine grid and smoothed (no stair-steps)."""
    key = ("holes_fine", view)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    from shapely.geometry import Polygon
    mp = surface_maps(m, view)
    g = m._uv_grid_mask_to_geom(mp["valid"], mp["u0"], mp["v1"], mp["res"])
    out = []
    if g is not None:
        polys = list(g.geoms) if hasattr(g, "geoms") else [g]
        for p in polys:
            for r in p.interiors:
                h = Polygon(r)
                if h.area > 3.0:
                    h = smooth_geom(h, 0.3)
                    if h is not None and not h.is_empty:
                        out.extend(list(h.geoms) if hasattr(h, "geoms") else [h])
    m.S["cache"][key] = out
    return out


def _rim_for_hole(m, mp, hole, rise: float, reach: float, force: bool = False, max_w: float = 5.0):
    """Raised bezel around one hole, measured against the shell's own (curved) surface just outside it."""
    import cv2
    res, u0, v1 = mp["res"], mp["u0"], mp["v1"]
    shape = mp["valid"].shape
    hgt = mp["height"]
    r_eq = float(np.sqrt(hole.area / np.pi))
    out_in, out_w = reach + 1.0, max(4.0, r_eq * 0.6)
    ann = _poly_mask(hole.buffer(out_in + out_w).difference(hole.buffer(out_in)), shape, u0, v1, res) & mp["valid"]
    if ann.sum() < 30:
        return None
    jj, ii = np.nonzero(ann)
    uu, vv = u0 + (ii + 0.5) * res, v1 - (jj + 0.5) * res
    cx, cy = hole.centroid.x, hole.centroid.y
    du, dv = uu - cx, vv - cy
    A = np.stack([du * du, dv * dv, du * dv, du, dv, np.ones_like(du)], 1)   # quadratic surface just outside the rim
    z = hgt[jj, ii]
    coef, *_ = np.linalg.lstsq(A, z, rcond=None)
    keepfit = np.abs(A @ coef - z) < 3 * np.median(np.abs(A @ coef - z)) + 0.05   # one robust refit
    coef, *_ = np.linalg.lstsq(A[keepfit], z[keepfit], rcond=None)
    near = _poly_mask(hole.buffer(reach), shape, u0, v1, res) & mp["valid"]
    jn, inn = np.nonzero(near)
    du, dv = u0 + (inn + 0.5) * res - cx, v1 - (jn + 0.5) * res - cy
    rel = np.zeros(shape)
    rel[jn, inn] = hgt[jn, inn] - np.stack([du * du, dv * dv, du * dv, du, dv, np.ones_like(du)], 1) @ coef
    ring = _poly_mask(hole.buffer(2.0).difference(hole.buffer(0.25)), shape, u0, v1, res) & mp["valid"]
    if ring.sum() == 0:
        return None
    raised = near & (rel > rise)
    cover = (raised & ring).sum() / ring.sum()
    med = float(np.median(rel[ring]))
    if not force and (cover < 0.55 or med < max(0.5, 1.4 * rise)):
        return None
    n, lab = cv2.connectedComponents(raised.astype(np.uint8), connectivity=8)
    keep = np.zeros(shape, bool)
    for k in range(1, n):
        comp = lab == k
        if (comp & ring).any():
            keep |= comp
    if force and keep.sum() < ring.sum():   # forced on but nothing clearly raised: use a 2.5 mm band
        keep |= _poly_mask(hole.buffer(2.5).difference(hole), shape, u0, v1, res) & mp["valid"]
    grow = cv2.dilate(keep.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(2.5 / res) | 1,) * 2)).astype(bool)
    zone = keep | (grow & (mp["slope"] > 0.6) & near)
    g = m._uv_grid_mask_to_geom(zone, u0, v1, res)
    if g is None:
        return None
    from shapely.ops import unary_union
    g = unary_union([g, hole.buffer(1.0).difference(hole)]).buffer(0.6).buffer(-0.6)
    g = g.intersection(hole.buffer(max_w)).difference(hole)   # bezels are a few mm wide: trim bulges
    return g if not g.is_empty else None


def rim_zones(m, view: str, rise: float = 0.35, reach: float = 8.0, overrides=None):
    """Raised bezels around holes (e.g. thumbstick rings) as one shapely geometry in view uv mm, or None.
    overrides: [{"u","v","on"}] - a point inside a hole forces its rim on or off."""
    from shapely.geometry import Point
    from shapely.ops import unary_union
    ov = tuple((round(o["u"], 2), round(o["v"], 2), bool(o["on"])) for o in (overrides or []))
    key = ("rims2", view, rise, reach, ov)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    mp = surface_maps(m, view)
    out = []
    for hole in hole_list(m, view):
        force = None
        for u, v, on in ov:
            if hole.buffer(0.5).contains(Point(u, v)):
                force = on
        if force is False:
            continue
        g = _rim_for_hole(m, mp, hole, rise, reach, force=bool(force))
        if g is not None:
            out.append(g)
    res_g = unary_union(out) if out else None
    m.S["cache"][key] = res_g
    return res_g


def steep_wall_zone(m, view: str, holes_geom, reach: float = 4.0, slope: float = 1.0):
    """Sloped walls / rounded lips leading into holes (seen from the view): steep surface within `reach` mm."""
    import cv2
    mp = surface_maps(m, view)
    near = _poly_mask(holes_geom.buffer(reach), mp["valid"].shape, mp["u0"], mp["v1"], mp["res"])
    mask = near & mp["valid"] & (mp["slope"] > slope)
    mask = cv2.dilate(mask.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)   # keep thin lip strips
    return m._uv_grid_mask_to_geom(mask, mp["u0"], mp["v1"], mp["res"])


OPPOSITE = {"top": "bottom", "bottom": "top", "front": "back", "back": "front", "left": "right", "right": "left"}


def holes_through(m, view: str):
    """Each opening's narrowest and widest outline through the whole shell, in this view's uv:
    the hole seen from this side and from the opposite side (walls can be angled or undercut)."""
    key = ("holes_through", view)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    from shapely import affinity
    from shapely.ops import unary_union
    near_side = hole_list(m, view)
    far_view = OPPOSITE[view]
    D, U, V = m.frame(view)
    _, U2, V2 = m.frame(far_view)
    a, b = float(U2 @ U), float(V2 @ U)
    d, e = float(U2 @ V), float(V2 @ V)
    far_side = [affinity.affine_transform(h, [a, b, d, e, 0.0, 0.0]) for h in hole_list(m, far_view)]
    out = []
    far_u = unary_union(far_side) if far_side else None
    for h in near_side:
        f = far_u.intersection(h.buffer(3.0)) if far_u is not None else None
        if f is None or f.is_empty:
            out.append((h, h))
        else:
            out.append((h.intersection(f) if h.intersects(f) else h, h.union(f)))
    m.S["cache"][key] = out
    return out


# ------------------------------------------------------------------ image -> SVG

def geom_layers_to_svg(layers, frame_w: float, frame_h: float) -> str:
    """[(color, shapely geom in mm centered on 0,0)] -> SVG text (mm units, y down)."""
    parts = []
    for color, g in layers:
        gs = list(g.geoms) if hasattr(g, "geoms") else [g]
        d = []
        for p in gs:
            if p.geom_type != "Polygon" or p.is_empty:
                continue
            for ring in [p.exterior, *p.interiors]:
                c = np.asarray(ring.coords)
                pts = " ".join(f"{x + frame_w / 2:.3f},{frame_h / 2 - y:.3f}" for x, y in c[:-1])
                d.append(f"M{pts}Z")
        if d:
            parts.append(f'<path fill="{color}" fill-rule="evenodd" d="{" ".join(d)}"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{frame_w:.2f}mm" height="{frame_h:.2f}mm" '
            f'viewBox="0 0 {frame_w:.3f} {frame_h:.3f}">\n' + "\n".join(parts) + "\n</svg>\n")


def trace_image(m, path: str, colors: int = 1, remove_bg: bool = True, threshold: int = 128,
                invert: bool = False, smooth: float = 0.0, width_mm: float = 100.0, color: str | None = None,
                snap: bool = True):
    """Trace a bitmap into vector shapes that follow the image's own edges (smooth 0 = exact,
    up to 1 = round off jaggies). Thin-detail filtering happens later, at the design's real size.
    Returns (svg_text, layers, frame_w, frame_h)."""
    from PIL import Image
    with Image.open(path) as im:
        w, h = im.size
    layers = m.image_layers(str(path), width_mm, int(colors), None, bool(remove_bg), int(threshold), bool(invert),
                            snap, smooth=float(smooth or 0), nozzle=False)
    if int(colors) == 1:
        layers = [(m.slot_color(m.slot_index(color or "#FFFFFF")), g) for _, g in layers]
    fh = width_mm * h / w
    return geom_layers_to_svg(layers, width_mm, fh), layers, width_mm, fh


# ------------------------------------------------------------------ 3D design files (logos as STL/OBJ/3MF)

def _face_colors(g):
    """Per-face RGB colors of a mesh, or None when it has no colors."""
    try:
        vis = g.visual
        if vis is None or vis.kind is None:
            return None
        if vis.kind == "texture":
            vis = vis.to_color()
        fc = np.asarray(vis.face_colors)[:, :3]
        return fc if len(fc) == len(g.faces) else None
    except Exception:
        return None


def load_design_mesh(path: str):
    """Mesh + per-face colors (None if the file carries no colors). Multi-part files keep each part's color."""
    import trimesh
    loaded = trimesh.load(str(path))
    if isinstance(loaded, trimesh.Scene):
        parts, cols, any_col = [], [], False
        for node in loaded.graph.nodes_geometry:
            T, gname = loaded.graph[node]
            g = loaded.geometry[gname]
            if not isinstance(g, trimesh.Trimesh) or len(g.faces) == 0:
                continue
            fc = _face_colors(g)
            any_col |= fc is not None
            g2 = trimesh.Trimesh(np.asarray(g.vertices), np.asarray(g.faces), process=False)
            g2.apply_transform(T)
            parts.append(g2)
            cols.append(fc if fc is not None else np.full((len(g.faces), 3), 255, np.uint8))
        if not parts:
            raise ValueError("No mesh found in that file.")
        mesh = trimesh.util.concatenate(parts)
        return mesh, (np.vstack(cols) if any_col else None)
    if not isinstance(loaded, trimesh.Trimesh) or len(loaded.faces) == 0:
        raise ValueError("No mesh found in that file.")
    return loaded, _face_colors(loaded)


def design_from_mesh(m, path: str, width_mm: float = 100.0, res_px: int = 600):
    """A 3D design (e.g. a logo with thickness) -> its outline seen from its thinnest side, plus a
    normalized relief map (0..1) for raising it with its own shape.
    Returns dict(layers, frame_w, frame_h, thickness_mm, relief(np.ndarray HxW, row 0 = top))."""
    mesh, face_rgb = load_design_mesh(path)
    ext = mesh.extents
    axis = int(np.argmin(ext))  # look along the thinnest axis
    a, b = [i for i in range(3) if i != axis]
    pts = mesh.vertices
    lo, hi = pts.min(0), pts.max(0)
    span_a, span_b = hi[a] - lo[a], hi[b] - lo[b]
    res = max(span_a, span_b) / res_px
    nx, ny = int(span_a / res) + 3, int(span_b / res) + 3
    # top view of the design: u = axis a, v = axis b, nearest surface = largest coordinate on the thin axis
    verts2 = np.stack([pts[:, a], pts[:, b], pts[:, axis]], 1)
    depth, fidx = m.rasterize(verts2, mesh.faces, "top", lo[a] - res, hi[b] + res, res, nx, ny)
    valid = np.isfinite(depth)
    if not valid.any():
        raise ValueError("Couldn't read the design's shape.")
    top = np.where(valid, -depth, np.nan)
    floor = lo[axis]
    thick = float(np.nanmax(top) - floor)
    relief = np.where(valid, (top - floor) / max(thick, 1e-6), 0.0)  # 1 = tallest point, flat logos = 1 everywhere
    # outline: everything the design covers
    k = width_mm / span_a
    g = m.mask_to_polys(np.pad(valid, 4), res * k)
    if g is None:
        raise ValueError("The design's outline is too thin to print at this size.")
    fw, fh = nx * res * k, ny * res * k
    layers, colored = [("#FFFFFF", g)], False
    if face_rgb is not None:  # colors seen from the top of the design
        pix = np.zeros((ny, nx, 3), np.uint8)
        pix[valid] = face_rgb[fidx[valid]]
        cols = pix[valid].astype(np.int32)
        uniq, inv = np.unique(cols // 8, axis=0, return_inverse=True)
        if len(uniq) > 1:
            if len(uniq) > 8:  # too many shades: merge to 8 colors
                pal, lab = m.kmeans_colors(cols.astype(float), 8)
            else:
                pal = np.array([cols[inv.ravel() == i].mean(0) for i in range(len(uniq))]).round().astype(int)
                lab = inv.ravel()
            full = np.full(valid.shape, -1)
            full[valid] = lab
            layers = []
            for i, c in enumerate(pal):
                gi = m.mask_to_polys(np.pad(full == i, 4), res * k)
                if gi is not None:
                    layers.append(("#%02X%02X%02X" % tuple(int(x) for x in c), gi))
            colored = len(layers) > 1
            if not layers:
                layers = [("#FFFFFF", g)]
    return {"layers": layers, "frame_w": fw, "frame_h": fh, "thickness_mm": thick, "colored": colored,
            "relief": relief.astype(np.float32), "aspect": fh / fw}


# ------------------------------------------------------------------ model orientation

def rotate_model(m, axis: str, degrees: float):
    import trimesh
    ax = {"x": [1, 0, 0], "y": [0, 1, 0], "z": [0, 0, 1]}[axis]
    R = trimesh.transformations.rotation_matrix(np.radians(degrees), ax)
    allv = m.all_verts()
    c = (allv.min(0) + allv.max(0)) / 2
    T = trimesh.transformations.translation_matrix(-c)
    for b in m.S["bodies"]:
        b.apply_transform(R @ T)
    m.S["cache"] = {}
    m.S["designs"] = []


def best_face_view(m):
    """The view that sees the most surface area facing it (usually the decorated face)."""
    best, area = "top", -1.0
    for v in ("top", "bottom", "front", "back", "left", "right"):
        D, _, _ = m.frame(v)
        a = 0.0
        for b in m.S["bodies"]:
            facing = -(b.face_normals @ D)
            a += float((b.area_faces * np.clip(facing, 0, None)).sum())
        if a > area:
            best, area = v, a
    return best


def raisable_zone(m, view: str, max_slope: float = 1.0, edge: float = 0.8):
    """Where a raised design can stand: on the shell (not past its edge or over holes) and where the
    surface is not steeper than max_slope (rise/run, 1.0 = 45 deg) from this view."""
    key = ("raisable", view, max_slope, edge)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    mp = surface_maps(m, view)
    ok = mp["valid"] & (mp["slope"] <= max_slope)
    g = m._uv_grid_mask_to_geom(ok, mp["u0"], mp["v1"], mp["res"])
    if g is not None:
        g = g.buffer(-edge).buffer(edge * 0.5)
    m.S["cache"][key] = g
    return g


def detect_image_colors(m, path: str, remove_bg: bool = True, max_k: int = 6):
    """How many distinct colors a picture's design has (background ignored) and what they are.
    Flat artwork: counts the real colors (anti-aliasing ignored). Photos: picks k by the elbow of k-means.
    Returns {"count": k, "colors": ["#RRGGBB", ...] (most used first)}."""
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGBA")
        im.thumbnail((240, 240))
        arr = np.array(im)
    rgb = arr[..., :3].astype(np.int32)
    has_alpha = (arr[..., 3] < 250).any()
    fg = arr[..., 3] > 127
    if remove_bg and not has_alpha:
        corners = np.stack([rgb[0, 0], rgb[0, -1], rgb[-1, 0], rgb[-1, -1], rgb[0, rgb.shape[1] // 2], rgb[-1, rgb.shape[1] // 2]])
        fg = np.abs(rgb - np.median(corners, 0)).sum(-1) > 60
    pix = rgb[fg].astype(np.float64)
    if len(pix) < 20:
        return {"count": 1, "colors": []}
    q = (pix // 24).astype(np.int64)
    uniq, inv, counts = np.unique(q, axis=0, return_inverse=True, return_counts=True)
    inv = inv.ravel()
    big = np.nonzero(counts >= 0.02 * len(pix))[0]
    if 1 <= len(big) <= max_k and counts[big].sum() >= 0.85 * len(pix):  # flat-color art
        cols = [pix[inv == i].mean(0) for i in big[np.argsort(-counts[big])]]
        # merge near-identical shades
        out = []
        for c in cols:
            if all(np.abs(c - o).sum() > 60 for o in out):
                out.append(c)
    else:
        prev, out = None, None
        for k in range(1, max_k + 1):
            pal, lab = m.kmeans_colors(pix, k)
            err = float(((pix - pal[lab]) ** 2).sum(1).mean())
            if prev is not None and err > prev * 0.6:  # not much better than k-1: stop
                break
            prev = err
            order = np.argsort(-np.bincount(lab, minlength=k))
            out = [pal[i] for i in order]
    return {"count": len(out), "colors": ["#%02X%02X%02X" % tuple(int(round(x)) for x in c) for c in out]}


def colorable_zone(m, view: str, max_slope: float = 3.0):
    """Where projected color makes a solid printable layer: the surface faces the view at less than ~65 deg.
    Steeper walls (hole walls, the shell's sides) would only get paper-thin slivers."""
    key = ("colorable", view, max_slope)
    if key in m.S["cache"]:
        return m.S["cache"][key]
    mp = surface_maps(m, view)
    g = m._uv_grid_mask_to_geom(mp["valid"] & (mp["slope"] <= max_slope), mp["u0"], mp["v1"], mp["res"])
    if g is not None:
        g = smooth_geom(g, 0.35)
    m.S["cache"][key] = g
    return g
