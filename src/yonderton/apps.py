"""Names of AI apps, and ready-to-paste MCP configuration for each of them."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from .connect import APPS, settings_files
from .protocol import clean_app

# clientInfo.name values sent by MCP clients -> friendly label used in briefings.
KNOWN_CLIENTS = {
    "claude-ai": "Claude Desktop",
    "claude-desktop": "Claude Desktop",
    "claude-code": "Claude Code",
    "cursor-vscode": "Cursor",
    "cursor": "Cursor",
    "visual studio code": "VS Code",
    "visual-studio-code": "VS Code",
    "vscode": "VS Code",
    "gemini-cli-mcp-client": "Gemini CLI",
    "gemini-cli": "Gemini CLI",
    "codex-mcp-client": "Codex",
    "codex": "Codex",
    "windsurf-client": "Windsurf",
    "windsurf": "Windsurf",
    "zed": "Zed",
    "goose": "Goose",
    "openai-mcp": "ChatGPT",
    "chatgpt": "ChatGPT",
}


def friendly_app_name(raw: str | None) -> str | None:
    if not raw:
        return None
    key = raw.strip().lower()
    return KNOWN_CLIENTS.get(key) or clean_app(raw)


def _is_temporary(program: Path) -> bool:
    """True inside the cache that `uvx yonderton` runs from. It can be emptied at any time."""
    return any(part.startswith(("archive-v", "environments-v")) for part in program.parts)


def _server_command(use_uvx: bool) -> tuple[str, list[str]]:
    """Command that starts the stdio MCP server, as absolute as we can make it.

    Desktop apps do not inherit the shell PATH, so an absolute path is the reliable choice.
    """
    exe = shutil.which("yonderton")
    path = Path(exe).resolve() if exe else None
    if use_uvx or _is_temporary(path or Path(sys.executable)):
        uvx = shutil.which("uvx") or "uvx"
        return uvx, ["yonderton", "mcp"]
    if path:
        return str(path), ["mcp"]
    return sys.executable, ["-m", "yonderton", "mcp"]


CLIENTS = tuple(APPS)


def server_entry(*, use_uvx: bool = False, relay: str | None = None) -> dict:
    """What an AI app needs to know to start Yonderton."""
    command, args = _server_command(use_uvx)
    entry: dict = {"command": command, "args": args}
    if relay:
        entry["env"] = {"YONDERTON_RELAY": relay}
    return entry


def config_snippet(client: str, *, use_uvx: bool = False, relay: str | None = None) -> tuple[str, str]:
    """Return (where it goes, what to paste) for one AI app."""
    app = APPS.get(client)
    if app is None:
        raise ValueError(f"Unknown app {client!r}; choose one of: {', '.join(CLIENTS)}")
    entry = server_entry(use_uvx=use_uvx, relay=relay)
    env = entry.get("env", {})
    where = " and to ".join(str(path) for path in settings_files(client))

    if client == "claude-code":
        # -e takes every word after it, so another option has to come before the name
        env_flags = "".join(f" -e {k}={v}" for k, v in env.items())
        quoted = " ".join(_shell_quote(a) for a in [entry["command"], *entry["args"]])
        return "Run this once in a terminal", f"claude mcp add{env_flags} --scope user yonderton -- {quoted}"
    if app.toml:
        lines = [f"[{app.servers_key}.yonderton]", *(f"{k} = {json.dumps(entry[k])}" for k in ("command", "args"))]
        if env:
            lines.append("env = { " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in env.items()) + " }")
        return f"Add to {where}", "\n".join(lines)
    if app.typed:
        entry = {"type": "stdio", **entry}
    return (
        f"Add to {where} (merge into {app.servers_key}), then restart {app.label}",
        json.dumps({app.servers_key: {"yonderton": entry}}, indent=2),
    )


def _shell_quote(value: str) -> str:
    if value and all(ch.isalnum() or ch in "/._-:\\" for ch in value):
        return value
    return '"' + value.replace('"', '\\"') + '"'
