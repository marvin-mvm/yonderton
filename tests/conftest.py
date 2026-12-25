from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

from yonderton.client import RelayPool
from yonderton.relay.server import create_relay_app
from yonderton.service import Yonderton
from yonderton.vault import FileBackend, Vault


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real ~/.yonderton; give every test its own local relay."""
    monkeypatch.setenv("YONDERTON_HOME", str(tmp_path / "default-home"))
    monkeypatch.setenv("YONDERTON_LOCAL_RELAY_DB", str(tmp_path / "local-relay.db"))
    # Nor the settings of real AI apps.
    computer = tmp_path / "computer"
    computer.mkdir()
    monkeypatch.setenv("HOME", str(computer))
    monkeypatch.setenv("USERPROFILE", str(computer))
    monkeypatch.setenv("APPDATA", str(computer / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(computer / "AppData" / "Local"))
    for name in ("XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    for name in (
        "YONDERTON_RELAY",
        "YONDERTON_APP",
        "YONDERTON_NAME",
        "YONDERTON_DB",
        "YONDERTON_PUBLIC_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def make_person(base: Path, name: str, app: str = "Test", relays: RelayPool | None = None, **kwargs) -> Yonderton:
    vault = Vault(FileBackend(base / name), default_name=name)
    return Yonderton(vault, relays or RelayPool(), app=app, **kwargs)


@pytest.fixture
def person(tmp_path: Path):
    def factory(name: str, app: str = "Test", relays: RelayPool | None = None, **kwargs) -> Yonderton:
        return make_person(tmp_path / "people", name, app, relays, **kwargs)

    return factory


def free_port() -> int:
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def running_relay(db_path: Path, **kwargs) -> Iterator[tuple[str, object]]:
    """A real relay over real HTTP on a free port, in a background thread."""
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    app = create_relay_app(db_path=db_path, **kwargs)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False, lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("relay did not start")
        time.sleep(0.02)
    try:
        yield url, app
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def relay_server(tmp_path: Path):
    def start(**kwargs):
        return running_relay(tmp_path / f"relay-{free_port()}.db", **kwargs)

    return start
