"""Your identity and address book.

Stored as JSON in ~/.yonderton/vault.json (or $YONDERTON_HOME). Several apps on the
same computer share one vault, so every change happens inside a locked read-modify-write
transaction and the file is replaced atomically. Other storage (for example a server that
hosts vaults for web-only AI apps) can plug in through the VaultBackend protocol.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .crypto import Identity
from .protocol import b64d, b64e, clean_name

VAULT_SCHEMA = 2


class VaultError(Exception):
    """The vault could not be read or written."""


class Contact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    key: str
    relay: str
    added: int = 0


class Room(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    secret: str
    relay: str
    joined: int = 0


class Cursor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    relay_id: str = ""
    seq: int = 0


class Blocked(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str
    label: str = ""
    at: int = 0


class Sender(BaseModel):
    """An unknown sender seen recently, remembered so they can be blocked by key prefix."""

    model_config = ConfigDict(extra="ignore")

    name: str = ""
    seen: int = 0


MAX_REMEMBERED_SENDERS = 200


class VaultState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = VAULT_SCHEMA
    seed: str
    name: str
    relay: str = "local"
    created: int = 0
    contacts: dict[str, Contact] = Field(default_factory=dict)
    rooms: dict[str, Room] = Field(default_factory=dict)
    cursors: dict[str, dict[str, Cursor]] = Field(default_factory=dict)
    blocked: dict[str, Blocked] = Field(default_factory=dict)
    senders: dict[str, Sender] = Field(default_factory=dict)

    def remember_sender(self, key: str, name: str, seen: int) -> None:
        self.senders[key] = Sender(name=name, seen=seen)
        if len(self.senders) > MAX_REMEMBERED_SENDERS:
            oldest = sorted(self.senders, key=lambda k: self.senders[k].seen)
            for stale in oldest[: len(self.senders) - MAX_REMEMBERED_SENDERS]:
                del self.senders[stale]


def new_state(name: str = "Me", relay: str = "local") -> VaultState:
    return VaultState(
        seed=b64e(Identity.generate().seed),
        name=clean_name(name) or "Me",
        relay=relay,
        created=int(time.time()),
    )


class VaultBackend(Protocol):
    location: str

    def locked(self) -> contextlib.AbstractContextManager[None]: ...

    def load(self) -> dict | None: ...

    def save(self, data: dict) -> None: ...


def default_home() -> Path:
    override = os.environ.get("YONDERTON_HOME")
    return Path(override).expanduser() if override else Path.home() / ".yonderton"


class FileBackend:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory else default_home()
        self.path = self.directory / "vault.json"
        self.location = str(self.path)
        self.directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.directory, 0o700)
        self._lock = FileLock(str(self.directory / "vault.json.lock"), timeout=20)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        try:
            with self._lock:
                yield
        except Timeout as exc:
            raise VaultError(f"Another app is holding {self.path} locked; try again") from exc

    def load(self) -> dict | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise VaultError(f"Cannot read {self.path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise VaultError(f"{self.path} is not valid JSON; restore it from a backup or move it aside") from exc
        if not isinstance(data, dict):
            raise VaultError(f"{self.path} does not contain a Yonderton vault")
        return data

    def save(self, data: dict) -> None:
        # mkstemp creates the file readable and writable only by this user.
        fd, tmp = tempfile.mkstemp(prefix=".vault-", suffix=".json", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


class Vault:
    def __init__(self, backend: VaultBackend, *, default_name: str = "Me", default_relay: str = "local") -> None:
        self.backend = backend
        self._default_name = default_name
        self._default_relay = default_relay
        with self.transaction() as state:
            seed = state.seed
        self._identity = Identity(b64d(seed, 32))

    @property
    def location(self) -> str:
        return self.backend.location

    def _parse(self, raw: dict | None) -> VaultState | None:
        if raw is None:
            return None
        try:
            state = VaultState.model_validate(raw)
            b64d(state.seed, 32)
        except (ValidationError, ValueError) as exc:
            raise VaultError(
                f"{self.location} is damaged ({exc.__class__.__name__}); move it aside to start fresh"
            ) from exc
        if state.schema_version > VAULT_SCHEMA:
            raise VaultError(f"{self.location} was written by a newer Yonderton; please upgrade")
        return state

    @contextlib.contextmanager
    def transaction(self) -> Iterator[VaultState]:
        """Locked read-modify-write. Changes made to the yielded state are saved on exit."""
        with self.backend.locked():
            state = self._parse(self.backend.load())
            created = state is None
            if state is None:
                state = new_state(self._default_name, self._default_relay)
            before = state.model_dump(mode="json")
            yield state
            after = state.model_dump(mode="json")
            if created or after != before:
                self.backend.save(after)

    def read(self) -> VaultState:
        with self.backend.locked():
            state = self._parse(self.backend.load())
        if state is None:  # pragma: no cover - created in __init__
            raise VaultError("vault disappeared")
        return state

    @property
    def identity(self) -> Identity:
        return self._identity
