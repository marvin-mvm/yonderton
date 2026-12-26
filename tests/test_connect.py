"""`yonderton setup` changes files that belong to other apps, so most tests here are about what must not change."""

import json
import os
import shutil
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from yonderton import connect as c
from yonderton.apps import CLIENTS, _is_temporary, config_snippet, server_entry
from yonderton.cli import main

SERVER = {"command": sys.executable, "args": ["-m", "yonderton", "mcp"]}
LINUX_ONLY = pytest.mark.skipif(os.name == "nt", reason="needs POSIX files")


@pytest.fixture
def computer(monkeypatch):
    """An empty computer: a home folder without apps, and no app commands on PATH."""
    real_which = shutil.which
    monkeypatch.setattr(c.shutil, "which", lambda cmd, *a, **k: real_which(cmd) if os.path.isabs(cmd) else None)

    def become(system):
        monkeypatch.setattr(c.platform, "system", lambda: system)
        return Path.home()

    become("Linux")
    return become


def run(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.before-yonderton-*"))


# Finding apps ---------------------------------------------------------------------------
def test_an_empty_computer_has_no_apps(computer, monkeypatch):
    for system in ("Linux", "Windows"):
        computer(system)
        assert c.find_apps() == []


@pytest.mark.parametrize(
    ("system", "files"),
    [
        (
            "Darwin",
            {
                "claude-desktop": "Library/Application Support/Claude/claude_desktop_config.json",
                "vscode": "Library/Application Support/Code/User/mcp.json",
                "windsurf": ".config/devin/mcp_config.json",
            },
        ),
        (
            "Windows",
            {
                "claude-desktop": "AppData/Roaming/Claude/claude_desktop_config.json",
                "vscode": "AppData/Roaming/Code/User/mcp.json",
                "windsurf": "AppData/Roaming/devin/mcp_config.json",
            },
        ),
        (
            "Linux",
            {
                "claude-desktop": ".config/Claude/claude_desktop_config.json",
                "claude-code": ".claude.json",
                "cursor": ".cursor/mcp.json",
                "vscode": ".config/Code/User/mcp.json",
                "gemini-cli": ".gemini/settings.json",
                "codex": ".codex/config.toml",
                "windsurf": ".codeium/windsurf/mcp_config.json",
            },
        ),
    ],
)
def test_apps_are_found_where_they_keep_their_settings(computer, system, files):
    home = computer(system)
    for key, file in files.items():
        write(home / file, "")
        assert c.settings_files(key) == [home / file]
        assert c.is_installed(key)


def test_store_build_of_claude_on_windows_gets_its_own_file(computer):
    """That build reads a private copy of AppData. Writing only the usual file would look fine and do nothing."""
    home = computer("Windows")
    package = home / "AppData/Local/Packages/Claude_pzs8sxrjxfjjc"
    package.mkdir(parents=True)
    private = package / "LocalCache/Roaming/Claude/claude_desktop_config.json"
    assert c.settings_files("claude-desktop") == [private]
    usual = write(home / "AppData/Roaming/Claude/claude_desktop_config.json", "{}")
    result = c.connect(c.APPS["claude-desktop"], SERVER)
    assert [change.done for change in result.changes] == ["added", "added"]
    for path in (usual, private):
        assert json.loads(path.read_text())["mcpServers"]["yonderton"] == SERVER


def test_install_from_inside_the_store_build_of_claude_is_noticed(computer, capsys, monkeypatch):
    """Found by the first real Windows user: only Claude itself could start that Yonderton."""
    home = computer("Windows")
    tools = Path("uv/tools/yonderton")
    normal = home / "AppData/Roaming" / tools
    assert not c.is_hidden_install(str(normal))
    (home / "AppData/Local/Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming" / tools).mkdir(parents=True)
    assert c.is_hidden_install(str(normal))
    assert not c.is_hidden_install(str(home / ".local/share/uv/tools/yonderton"))
    assert "Windows hides it" not in run(capsys, "doctor")[1]
    monkeypatch.setattr("yonderton.cli.is_hidden_install", lambda: True)
    code, out, _ = run(capsys, "doctor")
    assert code == 1 and "Windows hides it" in out and "UV_TOOL_DIR" in out
    assert "Windows hides it" in run(capsys, "setup", "cursor")[1]


@pytest.mark.parametrize(("system", "words"), [("Windows", "next to the clock"), ("Darwin", "Command+Q")])
def test_setup_says_how_to_quit_fully(computer, capsys, system, words):
    computer(system)
    out = run(capsys, "setup", "claude-desktop")[1]
    assert "Closing the window is not enough" in out and words in out
    assert "the regular chat in the Claude app" in run(capsys, "setup")[1]


def test_moved_settings_folders_are_respected(computer, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
    assert c.settings_files("claude-code") == [tmp_path / "cc" / ".claude.json"]
    assert c.settings_files("codex") == [tmp_path / "cx" / "config.toml"]


def test_names_people_use():
    assert c.resolve_app("ChatGPT Desktop").key == "codex"
    assert c.resolve_app("VS Code").key == "vscode"
    assert c.resolve_app("devin").key == "windsurf"
    assert c.resolve_app("netscape") is None


# Changing settings ----------------------------------------------------------------------
@pytest.mark.parametrize("key", [k for k in CLIENTS if k != "codex"])
def test_json_apps_connect_and_disconnect(computer, key):
    app = c.APPS[key]
    before = {"theme": "dark", app.servers_key: {"files": {"command": "npx", "args": ["é", "🙂"]}}, "last": [1, 2.5]}
    path = write(c.settings_files(key)[0], json.dumps(before, indent=4, ensure_ascii=False))
    old_text = path.read_bytes()

    result = c.connect(app, SERVER)
    assert [change.done for change in result.changes] == ["added"]
    after = json.loads(path.read_text("utf-8"))
    entry = after[app.servers_key].pop("yonderton")
    assert entry == ({"type": "stdio", **SERVER} if app.typed else SERVER)
    assert after == before and list(after) == list(before)
    assert '\n    "theme"' in path.read_text("utf-8") and "🙂" in path.read_text("utf-8")
    assert [b.read_bytes() for b in backups(path)] == [old_text]
    assert c.connection(app) == "yes"

    assert [change.done for change in c.connect(app, SERVER).changes] == ["same"]
    assert len(backups(path)) == 1

    assert [change.done for change in c.disconnect(app).changes] == ["removed"]
    assert json.loads(path.read_text("utf-8")) == before
    assert [change.done for change in c.disconnect(app).changes] == ["absent"]
    assert c.connection(app) == "no"


def test_missing_and_empty_files_are_created(computer):
    for text in (None, "", "  \n"):
        path = c.settings_files("cursor")[0]
        shutil.rmtree(path.parent, ignore_errors=True)
        if text is not None:
            write(path, text)
        assert c.connect(c.APPS["cursor"], SERVER).changed
        assert json.loads(path.read_text()) == {"mcpServers": {"yonderton": SERVER}}


def test_what_the_user_added_to_our_entry_stays(computer):
    entry = {"command": "/old/yonderton", "args": ["mcp"], "env": {"YONDERTON_APP": "Mine"}, "autoApprove": ["x"]}
    path = write(c.settings_files("cursor")[0], json.dumps({"mcpServers": {"yonderton": entry}}))
    result = c.connect(c.APPS["cursor"], {**SERVER, "env": {"YONDERTON_RELAY": "https://r.example"}})
    assert result.changes[0].done == "updated"
    assert json.loads(path.read_text())["mcpServers"]["yonderton"] == {
        **SERVER,
        "env": {"YONDERTON_APP": "Mine", "YONDERTON_RELAY": "https://r.example"},
        "autoApprove": ["x"],
    }


@pytest.mark.parametrize(
    "text",
    [
        '{\n  // my servers\n  "mcpServers": {}\n}',
        '{"mcpServers": {},}',
        '{"mcpServers": {"a": 1}, "mcpServers": {"b": 2}}',
        '{"mcpServers": []}',
        "[1, 2]",
        "not json",
    ],
)
def test_files_we_do_not_understand_are_left_alone(computer, text):
    path = write(c.settings_files("cursor")[0], text)
    result = c.connect(c.APPS["cursor"], SERVER)
    assert result.manual and result.manual[0].reason
    assert path.read_text() == text and backups(path) == []


def test_windows_line_endings_and_bom(computer):
    path = write(c.settings_files("cursor")[0], '\ufeff{\r\n\t"a": 1\r\n}\r\n')
    assert c.connect(c.APPS["cursor"], SERVER).changed
    raw = path.read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n") and b'\r\n\t"a": 1' in raw
    assert json.loads(raw)["mcpServers"]["yonderton"] == SERVER


@LINUX_ONLY
def test_links_and_permissions_stay(computer, tmp_path):
    real = write(tmp_path / "dotfiles" / "mcp.json", "{}")
    real.chmod(0o600)
    path = c.settings_files("cursor")[0]
    path.parent.mkdir(parents=True)
    path.symlink_to(real)
    assert c.connect(c.APPS["cursor"], SERVER).changed
    assert path.is_symlink() and "yonderton" in real.read_text()
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
    assert stat.S_IMODE(backups(real)[0].stat().st_mode) == 0o600


def test_a_change_by_the_app_in_between_is_not_lost(computer, monkeypatch):
    path = write(c.settings_files("cursor")[0], '{"n": 1}')
    real, calls = c._edited, []

    def slow(app, text, entry):
        calls.append(1)
        if len(calls) == 1:
            path.write_text('{"n": 2}')  # the app saves while we are working
        return real(app, text, entry)

    monkeypatch.setattr(c, "_edited", slow)
    assert c.connect(c.APPS["cursor"], SERVER).changed
    assert json.loads(path.read_text())["n"] == 2 and len(calls) == 2


def test_a_file_that_cannot_be_written_is_reported(computer, monkeypatch):
    path = write(c.settings_files("cursor")[0], "{}")

    def refuse(*args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(c.os, "replace", refuse)
    result = c.connect(c.APPS["cursor"], SERVER)
    assert "Permission denied" in result.manual[0].reason
    assert path.read_text() == "{}" and not list(path.parent.glob(".yonderton-*"))


CODEX = """# my settings
model = "o9"   # the good one

[mcp_servers.files]
command = "npx"
args = [
  "-y",
  "files",
]

# about history
[history]
persistence = "none"
"""


def test_codex_settings_keep_comments_and_order(computer):
    app, path = c.APPS["codex"], write(c.settings_files("codex")[0], CODEX)
    assert c.connect(app, {**SERVER, "env": {"YONDERTON_RELAY": "https://r.example"}}).changed
    text = path.read_text()
    assert text.startswith(CODEX.rstrip("\n"))
    entry = tomllib.loads(text)["mcp_servers"]["yonderton"]
    assert entry == {**SERVER, "env": {"YONDERTON_RELAY": "https://r.example"}}
    assert c.connection(app) == "yes" and c.connect(app, SERVER).changes[0].done == "same"
    assert c.disconnect(app).changed
    assert path.read_text() == CODEX


def test_codex_entry_in_the_middle_is_updated_in_place(computer):
    ours = """[mcp_servers.yonderton]
enabled = true
command = "/old/yonderton"  # old
args = [
  "mcp", # start
]
startup_timeout_sec = 20

[mcp_servers.yonderton.tools.check_briefing]
approval_mode = "approve"

"""
    head, tail = CODEX.split("# about history")
    app, path = c.APPS["codex"], write(c.settings_files("codex")[0], head + ours + "# about history" + tail)
    assert c.connect(app, SERVER).changes[0].done == "updated"
    text = path.read_text()
    assert tomllib.loads(text)["mcp_servers"]["yonderton"] == {
        "enabled": True,
        **SERVER,
        "startup_timeout_sec": 20,
        "tools": {"check_briefing": {"approval_mode": "approve"}},
    }
    assert text.startswith(head) and text.endswith("# about history" + tail)
    assert c.disconnect(app).changed
    assert tomllib.loads(path.read_text()) == tomllib.loads(CODEX)
    assert "# about history" in path.read_text()


def test_codex_lists_and_text_over_several_lines(computer):
    """Lines that look like the start of a section, but are the middle of a list or a text."""
    ours = """[mcp_servers.yonderton]
matrix = [
  [1, 2],
  [3],
]
note = '''
[mcp_servers.yonderton]
# not a comment'''
command = "x"

"""
    head, tail = CODEX.split("# about history")
    app, path = c.APPS["codex"], write(c.settings_files("codex")[0], head + ours + "# about history" + tail)
    assert c.connect(app, SERVER).changes[0].done == "updated"
    entry = tomllib.loads(path.read_text())["mcp_servers"]["yonderton"]
    assert entry == {"matrix": [[1, 2], [3]], "note": "[mcp_servers.yonderton]\n# not a comment", **SERVER}
    assert c.disconnect(app).changed
    assert tomllib.loads(path.read_text()) == tomllib.loads(CODEX)
    assert path.read_text().startswith(head) and "# about history" in path.read_text()


@pytest.mark.parametrize(
    "text",
    [
        'mcp_servers = { files = { command = "npx" } }\n',
        'mcp_servers.yonderton = { command = "x" }\n',
        'note = """\n[mcp_servers.yonderton]\n"""\n',
        "this is = = not toml",
    ],
)
def test_unusual_codex_files_are_left_alone_or_right(computer, text):
    path = write(c.settings_files("codex")[0], text)
    result = c.connect(c.APPS["codex"], SERVER)
    if result.manual:
        assert path.read_text() == text
    else:
        assert tomllib.loads(path.read_text())["mcp_servers"]["yonderton"] == SERVER


def test_first_codex_settings(computer):
    path = c.settings_files("codex")[0]
    assert c.connect(c.APPS["codex"], SERVER).changed
    assert tomllib.loads(path.read_text()) == {"mcp_servers": {"yonderton": SERVER}}


@LINUX_ONLY
def test_claude_code_is_changed_through_its_own_command(computer, monkeypatch, tmp_path):
    """Claude Code saves its settings while it runs, so its own command does the writing."""
    log = tmp_path / "log"
    settings = write(c.settings_files("claude-code")[0], '{"numStartups": 3}')
    fake = write(
        tmp_path / "bin" / "claude",
        f"""#!{sys.executable}
import json, sys
open({str(log)!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
path = {str(settings)!r}
data = json.load(open(path))
servers = data.setdefault("mcpServers", {{}})
if sys.argv[2] == "remove":
    del servers["yonderton"]
else:
    at = sys.argv.index("--")
    env = dict(sys.argv[i + 1].split("=", 1) for i in range(at) if sys.argv[i] == "-e")
    servers["yonderton"] = {{"type": "stdio", "command": sys.argv[at + 1], "args": sys.argv[at + 2:], "env": env}}
json.dump(data, open(path, "w"))
""",
    )
    fake.chmod(0o755)
    real = c.shutil.which
    monkeypatch.setattr(c.shutil, "which", lambda cmd, *a, **k: str(fake) if cmd == "claude" else real(cmd))
    app = c.APPS["claude-code"]
    server = {**SERVER, "env": {"YONDERTON_RELAY": "https://r.example"}}
    assert c.connect(app, server).changes[0].done == "added"
    assert c.connect(app, server).changes[0].done == "same"
    assert json.loads(settings.read_text())["numStartups"] == 3
    assert len(backups(settings)) == 1
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    # -e takes every word after it, so the name must not come next
    assert calls == [
        [
            *["mcp", "add", "-e", "YONDERTON_RELAY=https://r.example", "--scope", "user", "yonderton", "--"],
            *[SERVER["command"], *SERVER["args"]],
        ]
    ]
    assert c.disconnect(app).changes[0].done == "removed"

    write(fake, f"#!{sys.executable}\nimport sys\nsys.exit('blocked by your organization')\n")
    assert "blocked by your organization" in c.connect(app, server).manual[0].reason


# The command ----------------------------------------------------------------------------
def test_setup_only_looks_until_someone_chooses(computer, capsys):
    path = write(Path.home() / ".cursor" / "mcp.json", "{}")
    write(Path.home() / ".codex" / "config.toml", "")
    code, out, _ = run(capsys, "setup")
    assert code == 0 and "Cursor (not connected)" in out and "Nothing was changed yet" in out
    assert "yonderton setup cursor codex" in out and "yonderton.com/#terms" in out
    assert "Gemini" not in out
    code, out, _ = run(capsys, "setup", "--all", "--dry-run", "--name", "Robin")
    assert code == 0 and "would be connected" in out and "Nothing was changed" in out
    assert path.read_text() == "{}"
    assert "Name: Robin" not in run(capsys, "status")[1]


def test_setup_connects_the_chosen_apps(computer, capsys):
    cursor = write(Path.home() / ".cursor" / "mcp.json", "{}")
    codex = write(Path.home() / ".codex" / "config.toml", "")
    gemini = write(Path.home() / ".gemini" / "settings.json", '{"theme": "x"}')
    code, out, err = run(capsys, "setup", "cursor", "chatgpt", "--name", "Robin")
    assert code == 0 and err == ""
    assert "[  ok] Cursor: connected" in out and "ChatGPT desktop and Codex: connected" in out
    assert "under the name Robin" in out and "Work or Codex mode" in out
    assert "yonderton" in cursor.read_text() and "yonderton" in codex.read_text()
    assert gemini.read_text() == '{"theme": "x"}'

    code, out, _ = run(capsys, "doctor")
    assert code == 0 and "Cursor is connected" in out and "yonderton setup gemini-cli" in out
    assert "already connected" in run(capsys, "setup", "--all")[1]

    code, out, _ = run(capsys, "setup", "--all", "--remove")
    assert code == 0 and out.count("disconnected") == 3
    assert "yonderton" not in cursor.read_text() + codex.read_text() + gemini.read_text()


def test_setup_gives_the_text_to_add_by_hand_when_it_must(computer, capsys):
    path = write(Path.home() / ".cursor" / "mcp.json", "{ // mine\n}")
    code, out, _ = run(capsys, "setup", "cursor")
    assert code == 1 and "not changed, because the file has comments" in out and "can't read its settings" in out
    assert '"mcpServers"' in out and str(path) in out and "Try it" not in out
    code, out, _ = run(capsys, "setup", "cursor", "--remove")
    assert code == 1 and "delete the part" in out


def test_setup_asks_in_a_terminal(computer, capsys, monkeypatch):
    write(Path.home() / ".cursor" / "mcp.json", "{}")
    gemini = write(Path.home() / ".gemini" / "settings.json", "{}")
    answers = iter(["", "n", "Robin"])
    monkeypatch.setattr("builtins.input", lambda question: next(answers))
    monkeypatch.setattr(sys, "stdin", type("Terminal", (), {"isatty": lambda self: True})())
    code, out, _ = run(capsys, "setup")
    assert code == 0 and "[  ok] Cursor: connected" in out and "under the name Robin" in out
    assert gemini.read_text() == "{}"


def test_setup_for_an_app_that_was_not_found(computer, capsys):
    code, out, _ = run(capsys, "setup", "cursor")
    assert code == 0 and "I did not find Cursor" in out and (Path.home() / ".cursor" / "mcp.json").exists()


def test_setup_with_an_unknown_app(computer, capsys):
    code, _, err = run(capsys, "setup", "netscape")
    assert code == 1 and "netscape" in err and "claude-desktop" in err


def test_doctor_notices_a_yonderton_that_is_gone(computer, capsys):
    entry = {"command": str(Path.home() / "gone" / "yonderton"), "args": ["mcp"]}
    write(Path.home() / ".cursor" / "mcp.json", json.dumps({"mcpServers": {"yonderton": entry}}))
    code, out, _ = run(capsys, "doctor")
    assert code == 1 and "yonderton setup cursor" in out
    run(capsys, "setup", "cursor")
    assert run(capsys, "doctor")[0] == 0


def test_config_and_setup_agree(computer):
    for key in CLIENTS:
        _, text = config_snippet(key, relay="https://r.example")
        entry = server_entry(relay="https://r.example")
        if key == "claude-code":
            assert "-e YONDERTON_RELAY=https://r.example --scope user yonderton -- " in text
            continue
        app = c.APPS[key]
        shown = (tomllib.loads if app.toml else json.loads)(text)[app.servers_key]["yonderton"]
        assert shown == c._merged(app, None, entry)


def test_the_uvx_cache_is_never_used_as_the_program():
    assert _is_temporary(Path("/home/a/.cache/uv/archive-v0/x9/bin/yonderton"))
    assert not _is_temporary(Path("/home/a/.local/share/uv/tools/yonderton/bin/yonderton"))
