import json
import os
import subprocess
import sys

import pytest

from yonderton import __version__
from yonderton.apps import CLIENTS
from yonderton.cli import main


def run(capsys, *argv, home=None):
    args = (["--home", str(home)] if home else []) + list(argv)
    code = main(args)
    out, err = capsys.readouterr()
    return code, out, err


def test_version_via_module():
    result = subprocess.run(
        [sys.executable, "-m", "yonderton", "--version"], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == f"yonderton {__version__}"


def test_full_cli_flow(tmp_path, capsys):
    alice, bob = tmp_path / "alice", tmp_path / "bob"
    assert run(capsys, "name", "Alice", "Smith", home=alice)[0] == 0
    _, alice_card, _ = run(capsys, "card", home=alice)
    _, bob_card, _ = run(capsys, "card", home=bob)
    assert alice_card.startswith("yonderton://Alice%20Smith@local/k/")

    code, out, _ = run(capsys, "contact", "add", bob_card.strip(), "--name", "Bob", home=alice)
    assert code == 0 and "Saved Bob" in out
    run(capsys, "contact", "add", alice_card.strip(), home=bob)
    assert "Bob\t" in run(capsys, "contact", "list", home=alice)[1]

    code, out, _ = run(
        capsys, "send", "Bob", "hello", "from", "the", "CLI", "--link", "https://example.com", home=alice
    )
    assert code == 0 and "Sent to Bob's Home inbox" in out
    code, out, _ = run(capsys, "inbox", home=bob)
    assert "hello from the CLI" in out and 'contact="Alice Smith"' in out
    assert "No new postcards" in run(capsys, "inbox", home=bob)[1]

    _, out, _ = run(capsys, "room", "create", "atlas", home=alice)
    invite = out.strip().splitlines()[-1]
    assert run(capsys, "room", "join", invite, home=bob)[0] == 0
    assert "#atlas" in run(capsys, "room", "list", home=bob)[1]
    assert run(capsys, "room", "invite", "atlas", home=bob)[1].strip() == invite
    run(capsys, "send", "atlas", "room hello", home=bob)
    assert "room hello" in run(capsys, "inbox", home=alice)[1]
    assert run(capsys, "room", "leave", "atlas", home=bob)[1].startswith("Left")

    status = run(capsys, "status", home=alice)[1]
    assert "Name: Alice Smith" in status and "Contacts: Bob" in status
    assert run(capsys, "block", "Bob", home=alice)[0] == 0
    assert run(capsys, "unblock", "Bob", home=alice)[0] == 0
    assert run(capsys, "contact", "remove", "Bob", home=alice)[1].startswith("Removed")


def test_errors_exit_nonzero_with_a_message(tmp_path, capsys):
    code, _, err = run(capsys, "send", "nobody", "hi", home=tmp_path / "a")
    assert code == 1 and "No contact or room called 'nobody'" in err
    code, _, err = run(capsys, "contact", "add", "garbage", home=tmp_path / "a")
    assert code == 1 and "No Yonderton address" in err
    code, _, err = run(capsys, "--relay", "nope", "status", home=tmp_path / "a")
    assert code == 1 and "Relay URLs" in err


def test_use_relay_warns_when_unreachable(tmp_path, capsys):
    code, out, err = run(capsys, "use-relay", "http://127.0.0.1:9", home=tmp_path / "a")
    assert code == 0 and "Relay set to http://127.0.0.1:9" in out and "Can't reach relay" in err
    assert "yonderton+http://" in out


@pytest.mark.parametrize("client", CLIENTS)
def test_config_snippets(capsys, client):
    code, out, _ = run(capsys, "config", client)
    assert code == 0
    body = out.split(":\n\n", 1)[1]
    if client in {"claude-desktop", "cursor", "windsurf", "gemini-cli"}:
        server = json.loads(body)["mcpServers"]["yonderton"]
        assert server["args"][-1] == "mcp"
    elif client == "vscode":
        assert json.loads(body)["servers"]["yonderton"]["type"] == "stdio"
    elif client == "claude-code":
        assert body.startswith("claude mcp add --scope user yonderton -- ")
    else:
        assert body.startswith("[mcp_servers.yonderton]")


def test_config_with_uvx_and_relay(capsys):
    _, out, _ = run(capsys, "--relay", "https://relay.example.com", "config", "cursor", "--uvx")
    server = json.loads(out.split(":\n\n", 1)[1])["mcpServers"]["yonderton"]
    assert server["args"] == ["yonderton", "mcp"]
    assert server["env"] == {"YONDERTON_RELAY": "https://relay.example.com"}


def test_doctor(tmp_path, capsys):
    code, out, _ = run(capsys, "doctor", home=tmp_path / "a")
    assert code == 0 and "yonderton" in out and "local relay" in out
    run(capsys, "use-relay", "http://127.0.0.1:9", home=tmp_path / "a")
    code, out, _ = run(capsys, "doctor", home=tmp_path / "a")
    assert code == 1 and "[fail]" in out


def test_no_command_in_a_terminal_prints_help(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    code, out, _ = run(capsys)
    assert code == 0 and "usage: yonderton" in out


def relay_settings(monkeypatch, *argv):
    seen = {}
    monkeypatch.setattr("yonderton.relay.server.run_relay", lambda **settings: seen.update(settings))
    assert main(["relay", *argv]) == 0
    return seen


def test_relay_settings_from_the_host(monkeypatch, tmp_path):
    for name in ("PORT", "YONDERTON_PORT", "YONDERTON_IP_HEADER", "YONDERTON_TRUST_PROXY", "YONDERTON_RUN_AS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("YONDERTON_DB", str(tmp_path / "relay.db"))
    plain = relay_settings(monkeypatch)
    assert plain["port"] == 8787 and not plain["trust_proxy"] and plain["ip_header"] == "x-forwarded-for"
    monkeypatch.setenv("PORT", "5000")
    monkeypatch.setenv("YONDERTON_TRUST_PROXY", "1")
    monkeypatch.setenv("YONDERTON_IP_HEADER", "X-Real-IP")
    railway = relay_settings(monkeypatch)
    assert railway["port"] == 5000 and railway["trust_proxy"] and railway["ip_header"] == "X-Real-IP"
    monkeypatch.setenv("YONDERTON_PORT", "6000")
    assert relay_settings(monkeypatch)["port"] == 6000
    assert relay_settings(monkeypatch, "--port", "7000")["port"] == 7000


@pytest.mark.skipif(not hasattr(os, "setuid"), reason="needs POSIX users")
def test_relay_does_not_stay_root(monkeypatch, tmp_path):
    db = tmp_path / "data" / "relay.db"
    calls = []
    for name in ("chown", "setgroups", "setgid", "setuid"):
        monkeypatch.setattr(os, name, lambda *args, name=name: calls.append((name, *args)))
    monkeypatch.setenv("YONDERTON_DB", str(db))
    monkeypatch.setenv("YONDERTON_RUN_AS", "10001")
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    relay_settings(monkeypatch)
    assert calls == []  # an ordinary user already
    monkeypatch.setattr(os, "getuid", lambda: 0)
    relay_settings(monkeypatch)
    assert calls == [("chown", db.parent, 10001, 10001), ("setgroups", []), ("setgid", 10001), ("setuid", 10001)]
    calls.clear()
    monkeypatch.delenv("YONDERTON_RUN_AS")
    relay_settings(monkeypatch)
    assert calls == []
