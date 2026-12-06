# /// script
# requires-python = ">=3.11,<3.13"
# dependencies = ["mcp>=1.30,<2", "numpy", "trimesh>=4.4", "manifold3d>=3.0", "shapely>=2.0",
#                 "pillow>=10", "opencv-python-headless>=4.8", "networkx", "lxml", "svgelements>=1.9"]
# ///
"""shell-designer MCP shell. Logic lives in sd_impl.py (hot-reloaded when it changes, so fixes
apply without restarting the MCP server or starting a new chat)."""

from __future__ import annotations

import importlib.util
import json
import sys
import traceback
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError

HERE = Path(__file__).resolve().parent
IMPL = HERE / "sd_impl.py"
STATE: dict[str, Any] = {}
_mod = None
_mtime = None


def impl():
    global _mod, _mtime
    if getattr(sys, "frozen", False):  # inside the Shell Studio exe: engine is bundled
        if _mod is None:
            import sd_impl as mod
            mod.init(STATE)
            _mod = mod
        return _mod
    m = IMPL.stat().st_mtime
    if _mod is None or m != _mtime:
        spec = importlib.util.spec_from_file_location("sd_impl", IMPL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.init(STATE)
        _mod, _mtime = mod, m
    return _mod


def call(_fn: str, /, **kw: Any) -> Any:
    try:
        res = getattr(impl(), _fn)(**kw)
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"[{type(e).__name__}] {e} | {traceback.format_exc(limit=2)[-600:]}") from e
    if isinstance(res, dict) and "_png" in res:
        png = res.pop("_png")
        return [Image(data=png, format="png"), json.dumps(res, indent=1)]
    return res


mcp = FastMCP("shell-designer", instructions=(
    "Add text and image designs to a 3D-printable shell (e.g. an Xbox controller shell) and export a "
    "multi-color 3MF for Anycubic Slicer Next with filament slots pre-assigned (ACE 2 Pro, 4 slots). "
    "Colors snap to the filaments actually loaded (get_filaments / set_filaments when the user swaps spools). "
    "Main use: the user gives inspiration images -> analyze_reference each -> design 2-3 variants with "
    "add_pattern (+ add_svg motifs, add_text) in the loaded filament colors -> preview -> save_variant -> "
    "show the user -> export_3mf the chosen one. Place things with pixel coords from preview(view). "
    "Default style 'inlay' = flush color inlay (best for curved shells); 'raised' = embossed."))


@mcp.tool()
def load_model(path: str) -> Any:
    """Load the shell model (STL, 3MF or OBJ, in mm). Clears previous designs."""
    return call("load_model", path=path)


@mcp.tool()
def preview(view: str = "top", size: int = 900, show_designs: bool = True) -> Any:
    """Render the model from a side: top, bottom, front, back, left, right. Returns an image plus
    the pixel->mm mapping; use pixel coordinates from this image as center_px when placing designs
    with the same view. Designs show in their filament colors."""
    return call("preview", view=view, size=size, show_designs=show_designs)


@mcp.tool()
def add_text(text: str, view: str = "top", center_px: list[float] | None = None, height_mm: float = 8.0,
             color: str = "#FFFFFF", font: str = "arialbd.ttf", rotation_deg: float = 0.0,
             style: str = "inlay", depth_mm: float = 0.6) -> Any:
    """Add text projected onto the surface seen from view. center_px = [x, y] in that view's last
    preview (default: middle). height_mm = cap height. style 'engrave' (recess cut depth_mm into the shell, floor colored) or 'inlay' (flush, depth_mm deep) or
    'raised' (depth_mm tall). font = a Windows font file name or path."""
    return call("add_text", text=text, view=view, center_px=center_px, height_mm=height_mm, color=color,
                font=font, rotation_deg=rotation_deg, style=style, depth_mm=depth_mm)


@mcp.tool()
def add_image(path: str, view: str = "top", center_px: list[float] | None = None, width_mm: float = 40.0,
              colors: int = 1, color_map: list[str] | None = None, rotation_deg: float = 0.0,
              style: str = "inlay", depth_mm: float = 0.6, remove_background: bool = True,
              threshold: int = 128, invert: bool = False) -> Any:
    """Add a PNG/JPG projected onto the surface. colors = how many filament colors to split the image
    into (1 = silhouette using threshold; 2-3 = color-quantized, each color its own part).
    color_map optionally forces the filament color for each image color (darkest first).
    Background (transparent or the corner color) is removed by default."""
    return call("add_image", path=path, view=view, center_px=center_px, width_mm=width_mm, colors=colors,
                color_map=color_map, rotation_deg=rotation_deg, style=style, depth_mm=depth_mm,
                remove_background=remove_background, threshold=threshold, invert=invert)


@mcp.tool()
def analyze_reference(path: str, colors: int = 5) -> Any:
    """Look at an inspiration image: returns it (so you can see the style) plus its main colors and which
    loaded filament each would print as. Then recreate the look with add_pattern / add_svg."""
    return call("analyze_reference", path=path, colors=colors)


@mcp.tool()
def add_pattern(kind: str, view: str = "top", colors: list[str] | None = None, region: dict | None = None,
                margin_mm: float = 2.0, style: str = "inlay", depth_mm: float = 0.6, params: dict | None = None) -> Any:
    """Fill an area with a generated design. kind: stripes, chevron, waves, checker, dots, halftone, hex, camo,
    topo, splatter, shards (low-poly), sunburst. colors: filament names (shell color shows between).
    region (pixels of that view's preview): omit = whole visible face; {"type":"rect","px":[x0,y0,x1,y1]},
    {"type":"circle","px":[cx,cy,r]}, {"type":"ellipse","px":[cx,cy,rx,ry]}, {"type":"polygon","px":[[x,y],...]}.
    margin_mm keeps it away from edges. params (mm unless noted): size, width, gap, angle (deg),
    line_width, period, amplitude, spacing, radius, filled (hex), scale (camo/topo blob size), levels (topo),
    count/min_radius/max_radius (splatter), density (shards), rays (sunburst), seed (new random layout)."""
    return call("add_pattern", kind=kind, view=view, colors=colors, region=region, margin_mm=margin_mm,
                style=style, depth_mm=depth_mm, params=params)


@mcp.tool()
def add_svg(svg: str, view: str = "top", center_px: list[float] | None = None, width_mm: float = 40.0,
            rotation_deg: float = 0.0, style: str = "inlay", depth_mm: float = 0.6) -> Any:
    """Add a custom vector motif: write SVG markup (or give an .svg path) - e.g. lightning bolts, flames,
    accent lines, simple logos. Use fill colors (names/hex, snapped to loaded filaments) and/or strokes
    (stroke-width becomes line width; keep lines >= 0.6 mm after scaling). width_mm = SVG viewBox width."""
    return call("add_svg", svg=svg, view=view, center_px=center_px, width_mm=width_mm, rotation_deg=rotation_deg,
                style=style, depth_mm=depth_mm)


@mcp.tool()
def clear_designs() -> Any:
    """Remove all designs (keeps the model, filaments and saved variants)."""
    return call("clear_designs")


@mcp.tool()
def save_variant(name: str) -> Any:
    """Save the current set of designs as a named variant (e.g. 'camo-v1') so you can try others."""
    return call("save_variant", name=name)


@mcp.tool()
def load_variant(name: str) -> Any:
    """Bring back a saved variant (then preview or export_3mf it)."""
    return call("load_variant", name=name)


@mcp.tool()
def list_variants() -> Any:
    """List saved design variants."""
    return call("list_variants")


@mcp.tool()
def list_designs() -> Any:
    """List placed designs with their ids, colors and styles, plus the filament slot plan."""
    return call("list_designs")


@mcp.tool()
def remove_design(design_id: int) -> Any:
    """Remove one design by id (see list_designs)."""
    return call("remove_design", design_id=design_id)


@mcp.tool()
def set_base_color(color: str) -> Any:
    """Color of the shell itself (snaps to the closest loaded filament; default black)."""
    return call("set_base_color", color=color)


@mcp.tool()
def set_filaments(colors: list[str], names: list[str] | None = None) -> Any:
    """Tell the tool which filament is loaded in each ACE slot, in slot order 1-4 - e.g.
    colors=["white","yellow","black","blue"] (names or #RRGGBB). Saved for future sessions. Every
    design/shell color is printed with the closest loaded filament on that slot."""
    return call("extra", function="set_slots", args_json=json.dumps({"colors": colors, "names": names}))


@mcp.tool()
def get_filaments() -> Any:
    """Show which filament is in each ACE slot (used for previews and slot assignment)."""
    return call("extra", function="get_slots")


@mcp.tool()
def export_3mf(path: str | None = None) -> Any:
    """Build all designs into the shell and write a multi-color 3MF (default: next to the model as
    <name>_designed.3mf). Each part is assigned to the ACE slot holding its filament."""
    return call("export_3mf", path=path)


@mcp.tool()
def extra(function: str = "", args_json: str = "{}") -> Any:
    """Newer helpers added without restarting: no function = list them."""
    return call("extra", function=function, args_json=args_json)


if __name__ == "__main__":
    mcp.run(transport="stdio")
