"""How a Yonderton client talks to relays.

* HttpRelay: any relay reachable over https:// (or http:// for testing).
* LocalRelay: the zero-setup relay shared by every app on this computer. It is a SQLite
  file opened directly, so no server process has to be running.
* RelayPool: picks the right transport for each relay URL found in cards and invites.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any, Protocol

import httpx2
from pydantic import ValidationError

from . import __version__
from .addresses import LOCAL_RELAY
from .protocol import DropAck, Envelope, FetchRequest, FetchResponse
from .relay.core import RelayCore, RelayError
from .relay.store import Store


class RelayUnavailable(Exception):
    """The relay could not be reached (network down, wrong URL, server stopped)."""

    def __init__(self, relay: str, reason: str) -> None:
        super().__init__(f"Can't reach relay {relay}: {reason}")
        self.relay = relay
        self.reason = reason


class RelayRejected(Exception):
    """The relay answered but refused the request."""

    def __init__(self, relay: str, status: int, code: str, detail: str) -> None:
        super().__init__(f"Relay {relay} refused ({code}): {detail}")
        self.relay = relay
        self.status = status
        self.code = code
        self.detail = detail


class RelayTransport(Protocol):
    url: str

    def drop(self, envelope: Envelope) -> DropAck: ...

    def fetch(self, request: FetchRequest) -> FetchResponse: ...

    def health(self) -> dict: ...


class HttpRelay:
    def __init__(self, url: str, *, client: Any = None, timeout: float = 15.0) -> None:
        self.url = url
        self._owns_client = client is None
        self._client = client or httpx2.Client(
            base_url=url,
            timeout=timeout,
            follow_redirects=False,
            headers={"user-agent": f"yonderton/{__version__}"},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):  # interpreter shutdown
            self.close()

    def _request(self, method: str, path: str, body: bytes | None = None) -> Any:
        try:
            response = self._client.request(
                method,
                path,
                content=body,
                headers={"content-type": "application/json"} if body is not None else None,
            )
        except httpx2.TimeoutException as exc:
            raise RelayUnavailable(self.url, "timed out") from exc
        except httpx2.HTTPError as exc:
            raise RelayUnavailable(self.url, str(exc) or type(exc).__name__) from exc
        if response.status_code >= 400:
            code, detail = "http_error", response.text[:300]
            try:
                payload = response.json()
                code, detail = str(payload.get("error", code)), str(payload.get("detail", detail))
            except ValueError:
                pass
            raise RelayRejected(self.url, response.status_code, code, detail)
        try:
            return response.json()
        except ValueError as exc:
            raise RelayUnavailable(self.url, "answered with something that is not JSON") from exc

    def drop(self, envelope: Envelope) -> DropAck:
        data = self._request("POST", "/v1/drop", envelope.model_dump_json().encode("utf-8"))
        try:
            return DropAck.model_validate(data)
        except ValidationError as exc:
            raise RelayUnavailable(self.url, "sent an invalid reply to a drop") from exc

    def fetch(self, request: FetchRequest) -> FetchResponse:
        data = self._request("POST", "/v1/fetch", request.model_dump_json().encode("utf-8"))
        try:
            return FetchResponse.model_validate(data)
        except ValidationError as exc:
            raise RelayUnavailable(self.url, "sent an invalid reply to a fetch") from exc

    def health(self) -> dict:
        return self._request("GET", "/health")


class CoreRelay:
    """Runs the relay rules in this process (the local relay, or services built into a relay)."""

    def __init__(self, core: RelayCore, url: str) -> None:
        self.core = core
        self.url = url

    def drop(self, envelope: Envelope) -> DropAck:
        try:
            return self.core.drop(envelope)
        except RelayError as exc:
            raise RelayRejected(self.url, exc.status, exc.code, exc.detail) from exc

    def fetch(self, request: FetchRequest) -> FetchResponse:
        try:
            return self.core.fetch(request)
        except RelayError as exc:
            raise RelayRejected(self.url, exc.status, exc.code, exc.detail) from exc

    def health(self) -> dict:
        return {"status": "ok", **self.core.health()}


def default_local_relay_path() -> Path:
    """One local relay per computer, shared by every app and every vault on it."""
    override = os.environ.get("YONDERTON_LOCAL_RELAY_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".yonderton" / "local-relay.db"


class RelayPool:
    """Returns a transport for a relay URL, reusing connections."""

    def __init__(
        self,
        *,
        local_db_path: Path | None = None,
        allowed: set[str] | None = None,
        transports: dict[str, RelayTransport] | None = None,
    ) -> None:
        self._local_db_path = local_db_path
        self._allowed = allowed
        self._transports: dict[str, RelayTransport] = dict(transports or {})

    def close(self) -> None:
        for transport in self._transports.values():
            close = getattr(transport, "close", None)
            if close:
                close()

    def get(self, url: str) -> RelayTransport:
        if self._allowed is not None and url not in self._allowed:
            raise RelayRejected(url, 403, "relay_not_allowed", "This Yonderton server can only reach its own relay")
        transport = self._transports.get(url)
        if transport is None:
            if url == LOCAL_RELAY:
                path = self._local_db_path or default_local_relay_path()
                transport = CoreRelay(RelayCore(Store(path), max_per_mailbox=10_000), LOCAL_RELAY)
            else:
                transport = HttpRelay(url)
            self._transports[url] = transport
        return transport

    # The local relay is one file on one computer. Remembering whose mailboxes are on it is how we can tell
    # a neighbor on this computer from a '@local' address that was made on a different one.
    def mark_local(self, coordinate: str) -> None:
        relay = self.get(LOCAL_RELAY)
        if isinstance(relay, CoreRelay):
            relay.core.store.mark_resident(coordinate)

    def is_local(self, coordinate: str) -> bool:
        relay = self.get(LOCAL_RELAY)
        return not isinstance(relay, CoreRelay) or relay.core.store.is_resident(coordinate)
