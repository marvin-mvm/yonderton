"""Find the AI apps on this computer and add Yonderton to their MCP settings.

The settings files belong to other apps, so every change is careful: only our own entry is
touched, the new file is checked to say the same as before about everything else, a copy of
the old file is kept next to it, and the file is replaced in one step. When a file cannot be
changed safely (comments, mistakes, an unusual layout), it is left alone and the user gets
the text to add by hand.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

NAME = "yonderton"


@dataclass(frozen=True)
class App:
    key: str
    label: str
    servers_key: str = "mcpServers"
    toml: bool = False
    typed: bool = False  # the entry says "type": "stdio"
    restart: str = "Quit it fully and open it again."
    covers: str = ""  # said in lists, because people mix these up


APPS: dict[str, App] = {
    app.key: app
    for app in (
        App("claude-desktop", "Claude Desktop", covers="the regular chat in the Claude app"),
        App(
            "claude-code",
            "Claude Code",
            typed=True,
            restart="Start a new session.",
            covers="the terminal, the Code tab in the Claude app and the VS Code extension",
        ),
        App("cursor", "Cursor"),
        App(
            "vscode",
            "VS Code",
            servers_key="servers",
            typed=True,
            restart="Reload the window, then use Agent mode.",
            covers="GitHub Copilot in Agent mode",
        ),
        App("gemini-cli", "Gemini CLI", restart="Start it again."),
        App(
            "codex",
            "ChatGPT desktop and Codex",
            servers_key="mcp_servers",
            toml=True,
            restart="Quit and open it again. If ChatGPT doesn't see Yonderton, choose Work or Codex mode.",
        ),
        App("windsurf", "Windsurf (Devin Desktop)"),
    )
}
ALIASES = {
    "chatgpt": "codex",
    "chatgpt-desktop": "codex",
    "codex-cli": "codex",
    "vs-code": "vscode",
    "code": "vscode",
    "gemini": "gemini-cli",
    "devin": "windsurf",
    "devin-desktop": "windsurf",
}


class CannotEdit(Exception):
    """The settings file was left alone; the text says why."""


# Where the settings live ----------------------------------------------------------------
def _env_dir(name: str, *fallback: str) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else Path.home().joinpath(*fallback)


def _app_support() -> Path:
    """The folder where desktop apps keep their settings on this system."""
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support"
    if system == "Windows":
        return _env_dir("APPDATA", "AppData", "Roaming")
    return _env_dir("XDG_CONFIG_HOME", ".config")


def _windows_packages(pattern: str) -> list[Path]:
    if platform.system() != "Windows":
        return []
    with contextlib.suppress(OSError):
        return sorted(_env_dir("LOCALAPPDATA", "AppData", "Local").joinpath("Packages").glob(pattern))
    return []


def is_hidden_install(prefix: str | None = None) -> bool:
    """True when this Yonderton was installed from inside the Windows Store build of Claude.

    Windows keeps what that app and its Code tab write to AppData in a private folder. uv puts tools in AppData,
    so the program looks normal from there, but no other app can start it.
    """
    home = Path(prefix or sys.prefix)
    for name, fallback, private in (("APPDATA", "Roaming", "Roaming"), ("LOCALAPPDATA", "Local", "Local")):
        appdata = _env_dir(name, "AppData", fallback)
        if home.is_relative_to(appdata):
            inside = home.relative_to(appdata)
            return any((p / "LocalCache" / private / inside).exists() for p in _windows_packages("Claude_*"))
    return False


def _claude_code_file() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(override) if override else Path.home()) / ".claude.json"


def settings_files(key: str) -> list[Path]:
    """The settings files of one app. The first is the usual place; more follow when this computer uses them too."""
    home = Path.home()
    if key == "claude-desktop":
        usual = _app_support() / "Claude" / "claude_desktop_config.json"
        # The Windows Store build of Claude reads a private copy of AppData, not the usual folder.
        store = [
            package / "LocalCache" / "Roaming" / "Claude" / usual.name for package in _windows_packages("Claude_*")
        ]
        return ([usual] if usual.parent.is_dir() or not store else []) + store
    if key == "claude-code":
        return [_claude_code_file()]
    if key == "cursor":
        return [home / ".cursor" / "mcp.json"]
    if key == "vscode":
        folders = [_app_support() / name / "User" for name in ("Code", "Code - Insiders")]
        return [folder / "mcp.json" for folder in folders if folder.is_dir()] or [folders[0] / "mcp.json"]
    if key == "gemini-cli":
        return [home / ".gemini" / "settings.json"]
    if key == "codex":
        return [_env_dir("CODEX_HOME", ".codex") / "config.toml"]
    if key == "windsurf":
        # Windsurf became Devin Desktop in June 2026 and got a new settings folder.
        renamed = _app_support() if platform.system() == "Windows" else _env_dir("XDG_CONFIG_HOME", ".config")
        folders = [renamed / "devin", home / ".codeium" / "windsurf"]
        return [folder / "mcp_config.json" for folder in folders if folder.is_dir()] or [folders[1] / "mcp_config.json"]
    raise ValueError(f"Unknown app {key!r}")


def is_installed(key: str) -> bool:
    if any(path.exists() for path in settings_files(key)):
        return True
    home = Path.home()
    mac = {"claude-desktop": "Claude", "cursor": "Cursor", "vscode": "Visual Studio Code", "codex": "ChatGPT"}
    if (
        platform.system() == "Darwin"
        and key in mac
        and any((folder / f"{mac[key]}.app").exists() for folder in (Path("/Applications"), home / "Applications"))
    ):
        return True
    if key == "claude-code":
        return shutil.which("claude") is not None
    if key == "gemini-cli":
        return shutil.which("gemini") is not None  # other Google tools also use ~/.gemini
    if key == "codex" and (shutil.which("codex") or _windows_packages("OpenAI.ChatGPT-Desktop_*")):
        return True
    return any(path.parent.is_dir() for path in settings_files(key))


def find_apps() -> list[App]:
    return [app for app in APPS.values() if is_installed(app.key)]


def resolve_app(name: str) -> App | None:
    key = name.strip().lower().replace("_", "-").replace(" ", "-")
    return APPS.get(ALIASES.get(key, key))


# Changing one entry in a settings file --------------------------------------------------
def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise CannotEdit("the same setting is in the file twice")
    return data


def _load_json(text: str) -> dict:
    if not text.strip():
        return {}
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as exc:
        raise CannotEdit("the file has comments or a mistake in it") from exc
    if not isinstance(data, dict):
        raise CannotEdit("the file does not look like a settings file")
    return data


def _load_toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CannotEdit("the file has a mistake in it") from exc


def _servers(app: App, data: dict) -> dict:
    servers = data.get(app.servers_key, {})
    if not isinstance(servers, dict):
        raise CannotEdit(f'"{app.servers_key}" in the file has an unusual form')
    return servers


def _merged(app: App, old: object, server: dict) -> dict:
    """Our entry. What the user added to an existing one (approvals, extra variables) stays."""
    entry = dict(old) if isinstance(old, dict) else {}
    if app.typed:
        entry = {"type": "stdio", **{k: v for k, v in entry.items() if k != "type"}}
    old_env = entry.get("env")
    env = {**(old_env if isinstance(old_env, dict) else {}), **server.get("env", {})}
    entry |= {"command": server["command"], "args": server["args"]}
    if env:
        entry["env"] = env
    return entry


def _with_entry(app: App, data: dict, entry: dict | None) -> dict:
    servers = dict(_servers(app, data))
    if entry is None:
        servers.pop(NAME, None)
    else:
        servers[NAME] = entry
    return {**data, app.servers_key: servers}


def _edit_json(app: App, text: str, entry: dict | None) -> str:
    return _dump_json(text, _with_entry(app, _load_json(text), entry))


def _dump_json(text: str, wanted: dict) -> str:
    """`wanted` in the layout that the file had."""
    indent = re.search(r"^\s*\{\s*?\n([ \t]+)\S", text)
    style = indent.group(1) if indent else 2
    new = json.dumps(wanted, indent=style, ensure_ascii=False)
    with contextlib.suppress(UnicodeEncodeError):
        new.encode("utf-8")
        return new + "\n"
    return json.dumps(wanted, indent=style) + "\n"  # broken emoji halves can only be written escaped


_TOML_HEADER = re.compile(r"^\s*\[")
_OUR_TABLE = re.compile(
    rf"""^\s*\[\s*(?:mcp_servers|"mcp_servers")\s*\.\s*(?:{NAME}|"{NAME}"|'{NAME}')\s*(?P<sub>\.[^\]]+)?\]\s*(?:\#.*)?$"""
)


def _toml_value(value: object) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml_value(v)}" for k, v in value.items()) + " }"
    return json.dumps(value)


def _is_complete(lines: list[str]) -> bool:
    try:
        tomllib.loads("\n".join(lines))
    except tomllib.TOMLDecodeError:
        return False
    return True


def _our_tables(lines: list[str]) -> list[tuple[int, int, str]]:
    """(first line, line after the last, name below ours) of each table of Yonderton in the file."""
    heads: list[int] = []
    for i, line in enumerate(lines):
        # "[" at the start of a line can also be the middle of a long list or text. Then the table is not complete yet.
        if _TOML_HEADER.match(line) and _is_complete(lines[heads[-1] if heads else 0 : i]):
            heads.append(i)
    tables = []
    for start, end in itertools.pairwise([*heads, len(lines)]):
        match = _OUR_TABLE.match(lines[start])
        if not match:
            continue
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            if not _is_complete(lines[start : end - 1]):
                break  # not a note, but the last line of a longer text
            end -= 1  # notes above the next table belong to that table
        tables.append((start, end, (match["sub"] or "").strip(". \"'")))
    return tables


def _without_keys(body: list[str], keys: set[str]) -> list[str]:
    """Drop `key = value` from the lines of a table, also when the value takes several lines."""
    kept: list[str] = []
    i = 0
    while i < len(body):
        match = re.match(r"""^\s*["']?([\w-]+)["']?\s*=""", body[i])
        if not match or match.group(1) not in keys:
            kept.append(body[i])
            i += 1
            continue
        for end in range(i + 1, len(body) + 1):
            if _is_complete(body[i:end]):
                i = end
                break
        else:
            raise CannotEdit("our part of the file has an unusual form")
    return kept


def _edit_toml(app: App, text: str, entry: dict | None) -> str:
    lines = text.split("\n")
    tables = _our_tables(lines)
    if entry is None:
        for start, end, _ in reversed(tables):
            del lines[start:end]
    else:
        keys = ["command", "args"]
        if entry.get("env") and not any(name == "env" for _, _, name in tables):
            keys.append("env")
        fresh = [f"{key} = {_toml_value(entry[key])}" for key in keys]
        main = next(((start, end) for start, end, name in tables if not name), None)
        if main:
            start, end = main
            lines[start + 1 : end] = fresh + _without_keys(lines[start + 1 : end], set(keys))
        else:
            while lines and not lines[-1].strip():
                lines.pop()
            lines += [*([""] if lines else []), f"[{app.servers_key}.{NAME}]", *fresh]
    return "\n".join(lines).strip("\n") + "\n" if any(line.strip() for line in lines) else ""


def _edited(app: App, text: str, entry: dict | None) -> str:
    """The new file, checked: our entry as wanted, everything else as it was."""
    load, edit = (_load_toml, _edit_toml) if app.toml else (_load_json, _edit_json)
    before = load(text)
    new = edit(app, text, entry)

    def rest(data: dict) -> dict:
        servers = {k: v for k, v in _servers(app, data).items() if k != NAME}
        return {**{k: v for k, v in data.items() if k != app.servers_key}, app.servers_key: servers}

    try:
        after = load(new)
    except CannotEdit as exc:
        raise CannotEdit("the file has an unusual form") from exc
    if rest(after) != rest(before) or _servers(app, after).get(NAME) != entry:
        raise CannotEdit("the file has an unusual form")
    return new


@dataclass
class Change:
    """What happened to one settings file. `backup` is the copy of the old file, if there was one."""

    path: Path
    done: str  # "added", "updated", "same", "removed", "absent" or "manual"
    backup: Path | None = None
    reason: str = ""


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    copy = path.with_name(f"{path.name}.before-{NAME}-{stamp}")
    number = 1
    while copy.exists():
        number += 1
        copy = path.with_name(f"{path.name}.before-{NAME}-{stamp}-{number}")
    shutil.copy2(path, copy)
    return copy


def _replace(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{NAME}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


Plan = Callable[[str], tuple[str, str | None]]  # text of the file -> what happens, new text


def _change_file(path: Path, plan: Plan, *, dry_run: bool) -> Change:
    try:
        path = path.resolve()  # a linked settings file stays a link
        for _ in range(3):
            raw = path.read_bytes() if path.exists() else b""
            done, new = plan(raw.decode("utf-8-sig").replace("\r\n", "\n"))
            if new is None or dry_run:
                return Change(path, done)
            data = new.replace("\n", "\r\n" if b"\r\n" in raw else "\n").encode("utf-8")
            path.parent.mkdir(parents=True, exist_ok=True)
            if (path.read_bytes() if path.exists() else b"") != raw:
                continue  # the app just saved its settings; read them again
            backup = _backup(path) if raw else None
            _replace(path, data)
            return Change(path, done, backup)
        raise CannotEdit("the app keeps changing the file; quit the app and try again")
    except CannotEdit as exc:
        return Change(path, "manual", reason=str(exc))
    except UnicodeDecodeError:
        return Change(path, "manual", reason="the file is not plain text")
    except OSError as exc:
        return Change(path, "manual", reason=f"the file could not be changed ({exc.strerror or exc})")


def _entry_plan(app: App, make: Callable[[object], dict | None]) -> Plan:
    """Set our entry among the MCP servers to make(old entry); None removes it."""

    def plan(text: str) -> tuple[str, str | None]:
        old = _servers(app, (_load_toml if app.toml else _load_json)(text)).get(NAME)
        entry = make(old)
        if entry == old:
            return "same" if entry else "absent", None
        return "removed" if entry is None else "updated" if old else "added", _edited(app, text, entry)

    return plan


# Claude Code changes its settings file all the time, also while it runs this command for the
# user. Its own `claude mcp` command knows how to do that safely, so we use it when it is there.
def _claude_mcp(claude: str, *args: str) -> None:
    try:
        result = subprocess.run(
            [claude, "mcp", *args], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotEdit("the claude command did not answer") from exc
    if result.returncode:
        raise CannotEdit(f"the claude command said: {(result.stderr or result.stdout).strip()[:200]}")


def _change_claude_code(app: App, make: Callable[[object], dict | None], *, dry_run: bool) -> Change:
    path = settings_files(app.key)[0]
    plan = _change_file(path, _entry_plan(app, make), dry_run=True)
    claude = shutil.which("claude")
    if dry_run or plan.done not in {"added", "updated", "removed"}:
        return plan
    if not claude:
        return _change_file(path, _entry_plan(app, make), dry_run=False)
    try:
        old = _servers(app, _load_json(path.read_text("utf-8-sig") if path.exists() else "")).get(NAME)
        entry = make(old)
        backup = _backup(path) if path.exists() else None
        if old:
            _claude_mcp(claude, "remove", "--scope", "user", NAME)
        if entry:
            # -e takes every word after it, so another option has to come before the name
            env = [part for k, v in (entry.get("env") or {}).items() for part in ("-e", f"{k}={v}")]
            _claude_mcp(claude, "add", *env, "--scope", "user", NAME, "--", entry["command"], *entry["args"])
    except CannotEdit as exc:
        return Change(path, "manual", reason=str(exc))
    except OSError as exc:
        return Change(path, "manual", reason=f"the file could not be copied ({exc.strerror or exc})")
    return Change(path, plan.done, backup)


@dataclass
class Result:
    app: App
    changes: list[Change] = field(default_factory=list)

    @property
    def manual(self) -> list[Change]:
        return [change for change in self.changes if change.done == "manual"]

    @property
    def changed(self) -> bool:
        return any(change.done in {"added", "updated", "removed"} for change in self.changes)


def _change(app: App, make: Callable[[object], dict | None], *, dry_run: bool) -> Result:
    if app.key == "claude-code":
        return Result(app, [_change_claude_code(app, make, dry_run=dry_run)])
    plan = _entry_plan(app, make)
    return Result(app, [_change_file(path, plan, dry_run=dry_run) for path in settings_files(app.key)])


def connect(app: App, server: dict, *, dry_run: bool = False) -> Result:
    """Add Yonderton to one app. `server` holds command, args and optionally env."""
    return _change(app, lambda old: _merged(app, old, server), dry_run=dry_run)


def disconnect(app: App, *, dry_run: bool = False) -> Result:
    return _change(app, lambda old: None, dry_run=dry_run)


# Waking up Claude Code ------------------------------------------------------------------
WAKE_EVENTS = ("SessionStart", "Stop")  # when a session opens, and each time Claude has finished


def hooks_file() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(override) if override else Path.home() / ".claude") / "settings.json"


def _is_our_hook(hook: object) -> bool:
    args = hook.get("args") if isinstance(hook, dict) else None
    return isinstance(args, list) and args[-2:] == ["watch", "--hook"]


def _hook_groups(data: dict) -> dict[str, list]:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or not all(isinstance(groups, list) for groups in hooks.values()):
        raise CannotEdit('"hooks" in the file has an unusual form')
    return hooks


def _hooks_in(group: object) -> list:
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return hooks if isinstance(hooks, list) else []


def _our_hooks(data: dict) -> dict[str, list]:
    found = {
        event: [hook for group in groups for hook in _hooks_in(group) if _is_our_hook(hook)]
        for event, groups in _hook_groups(data).items()
    }
    return {event: hooks for event, hooks in found.items() if hooks}


def _wake_plan(hook: dict | None) -> Plan:
    def plan(text: str) -> tuple[str, str | None]:
        data = _load_json(text)
        old = _our_hooks(data)
        if old == ({event: [hook] for event in WAKE_EVENTS} if hook else {}):
            return "same" if hook else "absent", None
        events: dict[str, list] = {}
        for event, groups in _hook_groups(data).items():
            kept = []
            for group in groups:
                if any(_is_our_hook(hook) for hook in _hooks_in(group)):
                    group = {**group, "hooks": [hook for hook in _hooks_in(group) if not _is_our_hook(hook)]}
                    if not group["hooks"]:
                        continue
                kept.append(group)
            if kept or event not in old:
                events[event] = kept
        for event in WAKE_EVENTS if hook else ():
            events[event] = [*events.get(event, []), {"hooks": [hook]}]
        wanted = {**data, "hooks": events}
        if not events:
            del wanted["hooks"]
        return "removed" if hook is None else "updated" if old else "added", _dump_json(text, wanted)

    return plan


def set_wake(server: dict | None, *, dry_run: bool = False) -> Change:
    """Let Claude Code start `yonderton watch` in the background and be woken up by it. None turns it off."""
    hook = None
    if server:
        relay = server.get("env", {}).get("YONDERTON_RELAY")
        options = [*(["--relay", relay] if relay else []), "--app", "Claude Code", "watch", "--hook"]
        hook = {
            "type": "command",
            "command": server["command"],
            "args": [*server["args"][:-1], *options],
            "asyncRewake": True,
            "timeout": 12 * 3600 + 60,
        }
    return _change_file(hooks_file(), _wake_plan(hook), dry_run=dry_run)


def wakes() -> bool:
    try:
        path = hooks_file()
        return bool(_our_hooks(_load_json(path.read_text("utf-8-sig") if path.exists() else "")))
    except (CannotEdit, OSError, UnicodeDecodeError):
        return False


def connection(app: App) -> str:
    """ "yes", "no", "broken" (it starts a program that is gone) or "unknown" (we can't read the settings)."""
    entries = []
    for path in settings_files(app.key):
        try:
            text = path.read_text("utf-8-sig") if path.exists() else ""
            entries.append(_servers(app, (_load_toml if app.toml else _load_json)(text)).get(NAME))
        except (CannotEdit, OSError, UnicodeDecodeError):
            return "unknown"
    if not all(isinstance(entry, dict) for entry in entries):
        return "no"
    commands = [str(entry.get("command", "")) for entry in entries]
    return "yes" if all(shutil.which(command) for command in commands) else "broken"
