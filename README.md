<p align="center"><img src="studio/icon.png" alt="Shell Studio logo" width="120"></p>

<h1 align="center">Shell Studio</h1>

**Put custom designs on 3D-printed controller shells — and any other part — then export a multi-color 3MF with every filament slot already assigned.**

Drag SVGs, pictures or 3D logos onto a shell, watch them wrap onto the curved surface, pick a finish (flat color, engraved, engraved + colored, or raised) and export. Open the 3MF in Bambu Studio, OrcaSlicer or Anycubic Slicer Next and every part is already on its AMS / ACE slot.

![Shell Studio editor](docs/img/editor.jpg)

## Download

Grab **ShellStudio-Setup.exe** from [Releases](../../releases/latest) (or the zip / single-file portable exe). Windows 10/11, no admin needed, runs fully offline.

## Features

- **Any shell or part** — import STL, OBJ or 3MF. A shell library remembers your parts, each with its own designs. *Auto face-up* and 90° rotate buttons fix models saved in odd orientations (including 3MFs tilted for printing).
- **Projects** — *Save* keeps the shell, every design (with its images) and your settings in one `.shellproj` file. Reopen it from *Recent projects*, *Open…* or by double-clicking it, on this PC or another one. Ctrl+S / Ctrl+O.
- **Drag & drop designs** — SVG, PNG / JPG / WEBP (traced to vector following the picture's own edges, with optional *Smooth edges* and a live preview; save the SVG), text, and 3D logos (STL / OBJ / 3MF).
- **Finishes per design**
  - **Flat** — flush color inlay that looks printed on.
  - **Engrave** — cut into the shell, plain or with a colored floor.
  - **Raise** — stands out from the surface; 3D logos can keep their own relief.
- **Holes handled for you** — designs can run across the whole shell and leave button / stick holes blank (with an adjustable gap), or just warn you. Raised rims around holes (like thumbstick rings) are detected: go around them or color them too.
- **Color depth in layers** — set how deep color goes and see how many printed layers that makes at your layer height.
- **X-ray** — see the real printed parts inside a see-through shell before slicing.
- **Up to 16 filaments** — one or several AMS / ACE units; slots are labeled the way your printer names them.
- **Colors on import** — colored SVGs, pictures (colors auto-detected) and colored 3D logos come in as one color, matched to your filaments, or with their own colors to repaint.
- **Paint tools** — pencil, brush, bucket, eraser and color picker on the model; split a design into parts and edit each alone; multi-select; undo/redo.
- **AI apps (MCP)** — one click adds the Shell Studio tools to Claude Desktop, Claude Code, LM Studio / Bionic, Cursor, VS Code or Windsurf. The exe doubles as the MCP server (`ShellStudio.exe --mcp`) and shares your filament slots.

![Real 3D view](docs/img/real3d.jpg)

![Import with color matching](docs/img/import.jpg)

## Run from source

Python 3.11 or 3.12:

```bash
pip install -r requirements.txt
python shell_studio.py            # app window (Windows) or browser
python shell_studio.py --browser  # force the web browser
```

or with [uv](https://docs.astral.sh/uv/): `uv run --script shell_studio.py` (dependencies are declared inline).

## Build the exe

GitHub Actions builds it on every push (`.github/workflows/build.yml`); pushing a tag like `v1.0.0` publishes a release. Locally on Windows:

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --windowed --name ShellStudio --icon studio/icon.ico --add-data "studio;studio" `
  --collect-all manifold3d --collect-data trimesh --collect-all webview `
  --hidden-import sd_impl --hidden-import studio_engine shell_studio.py
```

## How it works

- `sd_impl.py` — geometry engine: projects 2D shapes onto the surface along a view direction, builds the inlay / engrave / raised solids with [manifold3d](https://github.com/elalish/manifold) booleans, and writes the Bambu/Orca-style 3MF (`Metadata/model_settings.config` holds each part's filament).
- `studio_engine.py` — rim detection around holes, image → SVG tracing, 3D-logo flattening/relief, orientation.
- `shell_studio.py` — local web server + native window (pywebview); `studio/` is the UI (three.js).

User data (projects, imported files, slot colors) lives in `%LOCALAPPDATA%\ShellStudio` for the exe, or `studio_data/` next to the script.

## Printing tips

- 0.12–0.2 mm layers with 0.6–1.0 mm color depth gives 3–8 solid color layers.
- Controller shells are often only ~2.5 mm thick: keep engrave depth + color layer under ~1.8 mm (the app warns you), and check in X-ray.
- The export lays the part flat; rotate it in the slicer if you prefer another print orientation — slot assignments stay.

## License

MIT — see [LICENSE](LICENSE). three.js is MIT licensed (`studio/vendor/LICENSE-three.js.txt`). Shell Studio is an independent project and isn't affiliated with any controller or printer maker.
