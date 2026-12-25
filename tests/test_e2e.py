"""End-to-end: real `yonderton mcp` stdio servers (as AI apps launch them) and a real relay process."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.types import Implementation

from tests.conftest import free_port

pytestmark = pytest.mark.e2e


def text_of(result) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def server_params(home: Path, local_db: Path, relay: str | None = None, name: str = "Me") -> StdioServerParameters:
    env = dict(os.environ, YONDERTON_HOME=str(home), YONDERTON_LOCAL_RELAY_DB=str(local_db), YONDERTON_NAME=name)
    if relay:
        env["YONDERTON_RELAY"] = relay
    else:
        env.pop("YONDERTON_RELAY", None)
    return StdioServerParameters(command=sys.executable, args=["-m", "yonderton", "mcp"], env=env)


async def session_calls(params: StdioServerParameters, app: str, calls: list[tuple[str, dict]]) -> list:
    async with Client(params, client_info=Implementation(name=app, version="1.0")) as client:
        return [await client.call_tool(tool, args) for tool, args in calls]


def calls(params, app, *steps):
    return asyncio.run(session_calls(params, app, list(steps)))


def test_same_computer_handoff_between_two_apps(tmp_path):
    """Cursor and Claude Desktop on one machine, zero setup (local relay)."""
    params = server_params(tmp_path / "home", tmp_path / "local.db", name="Marvin")
    [sent] = calls(params, "cursor-vscode", ("drop_postcard", {"to": "self", "message": "Handoff: finish the auth PR"}))
    assert not sent.is_error, text_of(sent)
    [brief, again] = calls(params, "claude-ai", ("check_briefing", {}), ("check_briefing", {}))
    assert "Handoff: finish the auth PR" in text_of(brief) and 'via_app="Cursor"' in text_of(brief)
    assert "No new postcards" in text_of(again)


def test_two_people_on_a_real_relay_process(tmp_path):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    relay = subprocess.Popen(
        [sys.executable, "-m", "yonderton", "relay", "--port", str(port), "--db", str(tmp_path / "relay.db")],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                if httpx2.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx2.HTTPError:
                pass
            if time.monotonic() > deadline or relay.poll() is not None:
                raise RuntimeError(
                    "relay did not start: " + (relay.stdout.read().decode() if relay.poll() is not None else "")
                )
            time.sleep(0.1)

        marvin = server_params(tmp_path / "marvin", tmp_path / "unused.db", relay=url, name="Marvin")
        sarah = server_params(tmp_path / "sarah", tmp_path / "unused.db", relay=url, name="Sarah")
        [m_status] = calls(marvin, "claude-ai", ("show_status", {}))
        [s_status] = calls(sarah, "cursor-vscode", ("show_status", {}))
        m_card = next(line for line in text_of(m_status).splitlines() if line.startswith("yonderton"))
        s_card = next(line for line in text_of(s_status).splitlines() if line.startswith("yonderton"))
        assert f"@127.0.0.1:{port}/k/" in m_card

        steps = calls(
            marvin,
            "claude-ai",
            ("manage_directory", {"action": "add_contact", "value": s_card}),
            ("manage_directory", {"action": "create_room", "name": "launch"}),
            (
                "drop_postcard",
                {"to": "Sarah", "message": "Launch checklist is ready", "link": "https://example.com/list"},
            ),
        )
        assert not any(s.is_error for s in steps), [text_of(s) for s in steps]
        invite = text_of(steps[1]).splitlines()[-1]

        result = calls(
            sarah,
            "cursor-vscode",
            ("manage_directory", {"action": "add_contact", "value": m_card}),
            ("manage_directory", {"action": "join_room", "value": invite}),
            ("check_briefing", {}),
            ("drop_postcard", {"to": "launch", "message": "Room: shipping at 5pm"}),
        )
        briefing = text_of(result[2])
        assert "Launch checklist is ready" in briefing and 'contact="Marvin"' in briefing
        assert "https://example.com/list" in briefing

        [m_brief] = calls(marvin, "claude-ai", ("check_briefing", {}))
        assert "Room: shipping at 5pm" in text_of(m_brief) and "Hotel Room #launch" in text_of(m_brief)
    finally:
        relay.terminate()
        try:
            relay.wait(10)
        except subprocess.TimeoutExpired:
            relay.kill()
        if relay.stdout:
            relay.stdout.close()
