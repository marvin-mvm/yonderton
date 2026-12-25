import json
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
