"""Find AI apps on this PC that speak MCP (Claude Desktop, Claude Code, LM Studio / Bionic, Cursor,
VS Code, Windsurf) and add or remove the Shell Studio tools in their config files."""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path

NAME = "shell-studio"
ALIASES = ("shell-studio", "shell-designer")  # an existing shell-designer entry counts as connected
DESCRIPTION = ("Shell Studio: put designs on 3D-printable shells (controller shells and other parts) and export a "
               "multi-color 3MF with filament slots assigned. Uses the same filament slots as the Shell Studio app.")
HOME = Path.home()
APPDATA = Path(os.environ.get("APPDATA", HOME / "AppData" / "Roaming"))
MAC = sys.platform == "darwin"


def _apps():
    sup = HOME / "Library" / "Application Support"
    return [
        {"id": "claude_desktop", "name": "Claude Desktop", "fmt": "mcpServers",
         "dir": (sup / "Claude") if MAC else APPDATA / "Claude", "file": "claude_desktop_config.json",
         "note": "Quit and reopen Claude Desktop to load the tools."},
        {"id": "claude_code", "name": "Claude Code", "fmt": "claude_code", "dir": HOME, "file": ".claude.json",
         "detect": [HOME / ".claude.json", HOME / ".claude"], "note": "Start a new Claude Code session to use the tools."},
        {"id": "bionic", "name": "LM Studio Bionic", "fmt": "bionic",
         "dir": HOME / ".lmstudio" / "apps" / "bionic" / ".internal", "file": "ng-mcp.json",
         "note": "Quit Bionic before installing (it saves its settings when it closes), then reopen it."},
        {"id": "lmstudio", "name": "LM Studio", "fmt": "mcpServers", "dir": HOME / ".lmstudio", "file": "mcp.json",
         "note": "Reload MCP servers in LM Studio (or restart it)."},
        {"id": "cursor", "name": "Cursor", "fmt": "mcpServers", "dir": HOME / ".cursor", "file": "mcp.json",
         "note": "Cursor picks it up under Settings > MCP."},
        {"id": "vscode", "name": "VS Code", "fmt": "vscode",
         "dir": (sup / "Code" / "User") if MAC else APPDATA / "Code" / "User", "file": "mcp.json",
         "note": "Start the server from the MCP view in VS Code (Copilot agent mode)."},
        {"id": "windsurf", "name": "Windsurf", "fmt": "mcpServers", "dir": HOME / ".codeium" / "windsurf",
         "file": "mcp_config.json", "note": "Refresh MCP servers in Windsurf."},
    ]


def server_command(frozen: bool, code_dir: Path):
    """How an AI app should start the Shell Studio MCP server."""
    if frozen:
        return sys.executable, ["--mcp"]
    uv = shutil.which("uv") or next((str(p) for p in [HOME / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")]
                                     if p.is_file()), None)
    if uv and (code_dir / "shell_designer.py").is_file():
        return uv, ["run", "--script", str(code_dir / "shell_designer.py")]
    return sys.executable, [str(code_dir / "shell_studio.py"), "--mcp"]


def _read(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() and p.stat().st_size else {}
    except Exception as e:
        raise ValueError(f"Couldn't read {p} ({e}) - fix or delete that file first.")


def _write(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_file():
        bak = p.with_name(p.name + ".bak-shellstudio")
        if not bak.exists():
            shutil.copy2(p, bak)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _found(app) -> bool:
    return any(Path(x).exists() for x in app.get("detect", [app["dir"]]))


def _entries(app, data):
    """Names of our entries already in the config."""
    if app["fmt"] == "bionic":
        return [s.get("name") for s in data.get("servers", []) if s.get("name") in ALIASES]
    key = "servers" if app["fmt"] == "vscode" else "mcpServers"
    return [k for k in (data.get(key) or {}) if k in ALIASES]


def detect():
    out = []
    for app in _apps():
        found = _found(app)
        path = Path(app["dir"]) / app["file"]
        entry, err = [], None
        if found:
            try:
                entry = _entries(app, _read(path))
            except ValueError as e:
                err = str(e)
        out.append({"id": app["id"], "name": app["name"], "found": found, "installed": bool(entry),
                    "entry": entry[0] if entry else None, "config": str(path), "note": app["note"], "error": err})
    return out


def install(app_id: str, frozen: bool, code_dir: Path):
    app = next(a for a in _apps() if a["id"] == app_id)
    if not _found(app):
        raise ValueError(f"{app['name']} doesn't seem to be installed on this PC.")
    path = Path(app["dir"]) / app["file"]
    data = _read(path)
    cmd, args = server_command(frozen, code_dir)
    if app["fmt"] == "bionic":
        servers = [s for s in data.get("servers", []) if s.get("name") not in ALIASES]
        servers.append({"name": NAME, "description": DESCRIPTION, "enabled": True, "hideFromAgentUnlessMentioned": True,
                        "connection": {"type": "stdio", "command": cmd, "args": args, "env": {}}, "id": str(uuid.uuid4())})
        data["servers"] = servers
    elif app["fmt"] == "vscode":
        srv = {k: v for k, v in (data.get("servers") or {}).items() if k not in ALIASES}
        srv[NAME] = {"type": "stdio", "command": cmd, "args": args}
        data["servers"] = srv
    else:
        srv = {k: v for k, v in (data.get("mcpServers") or {}).items() if k not in ALIASES}
        srv[NAME] = {"command": cmd, "args": args} if app["fmt"] == "mcpServers" else {"type": "stdio", "command": cmd, "args": args, "env": {}}
        data["mcpServers"] = srv
    _write(path, data)
    return {"installed": app["name"], "config": str(path), "command": [cmd, *args], "note": app["note"]}


def remove(app_id: str):
    app = next(a for a in _apps() if a["id"] == app_id)
    path = Path(app["dir"]) / app["file"]
    data = _read(path)
    if app["fmt"] == "bionic":
        data["servers"] = [s for s in data.get("servers", []) if s.get("name") not in ALIASES]
    else:
        key = "servers" if app["fmt"] == "vscode" else "mcpServers"
        data[key] = {k: v for k, v in (data.get(key) or {}).items() if k not in ALIASES}
    _write(path, data)
    return {"removed": app["name"], "note": app["note"]}


def manual_config(frozen: bool, code_dir: Path) -> str:
    cmd, args = server_command(frozen, code_dir)
    return json.dumps({"mcpServers": {NAME: {"command": cmd, "args": args}}}, indent=2)
