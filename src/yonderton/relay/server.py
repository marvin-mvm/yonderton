"""The Yonderton relay as an HTTP service."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

import anyio
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .. import __version__
from ..postcards import verify_envelope
from ..protocol import (
    MAX_CLOCK_SKEW_SECONDS,
    MAX_CT_CHARS,
    MAX_FETCH_COORDINATES,
    MAX_FETCH_LIMIT,
    MAX_TEXT_CHARS,
    MAX_TTL_SECONDS,
    PROTOCOL_VERSION,
    Envelope,
    FetchRequest,
)
from .core import DEFAULT_MAX_PER_MAILBOX, RelayCore, RelayError
from .store import Store

log = logging.getLogger("yonderton.relay")
access_log = logging.getLogger("yonderton.access")

MAX_BODY_BYTES = 32 * 1024
BASE_FEATURES = ("mailboxes",)


DEFAULT_IP_HEADER = "x-forwarded-for"


@dataclass(frozen=True)
class RelayLimits:
    drops_per_ip_per_minute: int = 60
    drops_per_ip_per_day: int = 3000
    drops_per_sender_per_minute: int = 30
    fetches_per_ip_per_minute: int = 120


class SlidingWindowLimiter:
    """In-memory sliding window keyed by IP address or public key."""

    def __init__(self, max_events: int, window_seconds: float) -> None:
        self.max_events = max_events
        self.window = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window
        with self._lock:
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.max_events:
                return False
            events.append(now)
            if len(self._events) > 100_000:
                for stale in [k for k, v in self._events.items() if not v or v[-1] <= cutoff]:
                    del self._events[stale]
            return True


def client_ip(scope: dict, trust_proxy: bool, header: str = DEFAULT_IP_HEADER) -> str:
    """The visitor's address: from the proxy's header if we trust it, else the connection itself."""
    if trust_proxy:
        wanted = header.strip().lower().encode("latin-1")
        for name, value in scope.get("headers", []):
            if name == wanted:
                hops = [h.strip() for h in value.decode("latin-1").split(",") if h.strip()]
                if hops:
                    return hops[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


def error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


def _validation_detail(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ())) or "body"
    return f"{where}: {first.get('msg', 'invalid')}"


async def _read_body(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


@dataclass(frozen=True)
class Mount:
    """An extra ASGI app served under a path prefix, for extensions built on the relay.

    `lifespan` runs while the relay runs; `redact_logs` replaces everything after the prefix
    in request logs (for paths that carry secrets); `features` are advertised on /v1/info.
    """

    prefix: str
    app: Callable
    lifespan: Callable[[], contextlib.AbstractAsyncContextManager] | None = None
    redact_logs: bool = False
    features: tuple[str, ...] = field(default=())

    def matches(self, path: str) -> bool:
        return path == self.prefix or path.startswith(self.prefix.rstrip("/") + "/")


Extension = Callable[[RelayCore], Mount]


class RelayApplication:
    """ASGI entry point: extension mounts by prefix, everything else to the relay routes.

    Keeps its own minimal access log (uvicorn's stays off) so mounts can keep secrets in
    their paths out of log lines.
    """

    def __init__(
        self, relay_app: Starlette, core: RelayCore, store: Store, mounts: Sequence[Mount], log_requests: bool
    ):
        self.relay_app = relay_app
        self.core = core
        self.store = store
        self.mounts = tuple(mounts)
        self.log_requests = log_requests

    def _route(self, scope) -> tuple[Callable, Mount | None]:
        if scope["type"] == "http":
            for mount in self.mounts:
                if mount.matches(scope["path"]):
                    return mount.app, mount
        return self.relay_app, None

    async def __call__(self, scope, receive, send) -> None:
        target, mount = self._route(scope)
        if scope["type"] != "http" or not self.log_requests:
            await target(scope, receive, send)
            return
        started = time.perf_counter()
        status = 0

        async def send_wrapper(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        path = scope.get("path", "")
        if mount is not None and mount.redact_logs:
            path = mount.prefix.rstrip("/") + "/<redacted>"
        try:
            await target(scope, receive, send_wrapper)
        finally:
            access_log.info(
                "%s %s %s %.0fms", scope.get("method", "-"), path, status, (time.perf_counter() - started) * 1000
            )


def _info_page(active: int) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Yonderton relay</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;color:#1f2328}}
code{{background:#f3f4f6;padding:.1rem .3rem;border-radius:4px}}</style></head>
<body><h1>Yonderton relay</h1>
<p>This server passes end-to-end encrypted postcards between AI apps. It cannot read them: it only
stores sealed envelopes until they expire (at most 7 days) and hands them to the mailbox owner.</p>
<p>Use it by setting your relay to this address in Yonderton.</p>
<p>Version {escape(__version__)} &middot; protocol v{PROTOCOL_VERSION} &middot; {active} postcard(s) waiting &middot;
<a href="/health">health</a> &middot; <a href="https://github.com/marvin-mvm/yonderton">source</a></p>
</body></html>"""


def create_relay_app(
    *,
    db_path: str | Path,
    trust_proxy: bool = False,
    ip_header: str = DEFAULT_IP_HEADER,
    log_requests: bool = False,
    limits: RelayLimits | None = None,
    max_per_mailbox: int = DEFAULT_MAX_PER_MAILBOX,
    extensions: Sequence[Extension] = (),
) -> RelayApplication:
    """Build the relay ASGI app. `extensions` can add mounts (see Mount)."""
    limits = limits or RelayLimits()
    store = Store(db_path)
    core = RelayCore(store, max_per_mailbox=max_per_mailbox)
    mounts = [make(core) for make in extensions]
    features = sorted({*BASE_FEATURES, *(f for m in mounts for f in m.features)})
    drop_ip = SlidingWindowLimiter(limits.drops_per_ip_per_minute, 60)
    drop_day = SlidingWindowLimiter(limits.drops_per_ip_per_day, 24 * 3600)
    drop_key = SlidingWindowLimiter(limits.drops_per_sender_per_minute, 60)
    fetch_ip = SlidingWindowLimiter(limits.fetches_per_ip_per_minute, 60)

    async def index(request: Request) -> Response:
        active = await anyio.to_thread.run_sync(core.health)
        return HTMLResponse(_info_page(active["active_postcards"]))

    async def health(request: Request) -> Response:
        stats = await anyio.to_thread.run_sync(core.health)
        return JSONResponse(
            {
                "status": "ok",
                "service": "yonderton-relay",
                "version": __version__,
                "protocol": PROTOCOL_VERSION,
                **stats,
            }
        )

    async def info(request: Request) -> Response:
        return JSONResponse(
            {
                "service": "yonderton-relay",
                "version": __version__,
                "protocol": PROTOCOL_VERSION,
                "features": features,
                "limits": {
                    "max_text_chars": MAX_TEXT_CHARS,
                    "max_ciphertext_chars": MAX_CT_CHARS,
                    "max_ttl_seconds": MAX_TTL_SECONDS,
                    "max_clock_skew_seconds": MAX_CLOCK_SKEW_SECONDS,
                    "max_fetch_mailboxes": MAX_FETCH_COORDINATES,
                    "max_fetch_limit": MAX_FETCH_LIMIT,
                    "max_postcards_per_mailbox": max_per_mailbox,
                    "drops_per_ip_per_minute": limits.drops_per_ip_per_minute,
                    "drops_per_ip_per_day": limits.drops_per_ip_per_day,
                    "drops_per_sender_per_minute": limits.drops_per_sender_per_minute,
                },
            }
        )

    async def drop(request: Request) -> Response:
        ip = client_ip(request.scope, trust_proxy, ip_header)
        if not drop_ip.allow(ip):
            return error(429, "rate_limited", "Too many postcards from this address; wait a minute")
        if not drop_day.allow(ip):
            return error(429, "rate_limited", "Too many postcards from this address today; try again tomorrow")
        body = await _read_body(request, MAX_BODY_BYTES)
        if body is None:
            return error(413, "too_large", f"Request bodies are limited to {MAX_BODY_BYTES} bytes")
        try:
            envelope = Envelope.model_validate_json(body)
        except ValidationError as exc:
            return error(422, "invalid_envelope", _validation_detail(exc))
        # Check the signature before charging the sender's quota, so forgers cannot drain it.
        if not verify_envelope(envelope):
            return error(401, "invalid_signature", "Postcard signature does not match its sender")
        if not drop_key.allow(envelope.sender):
            return error(429, "rate_limited", "Too many postcards from this sender; wait a minute")
        try:
            ack = await anyio.to_thread.run_sync(core.drop, envelope)
        except RelayError as exc:
            return error(exc.status, exc.code, exc.detail)
        return JSONResponse(ack.model_dump(), status_code=201)

    async def fetch(request: Request) -> Response:
        if not fetch_ip.allow(client_ip(request.scope, trust_proxy, ip_header)):
            return error(429, "rate_limited", "Too many fetches from this address; wait a minute")
        body = await _read_body(request, MAX_BODY_BYTES)
        if body is None:
            return error(413, "too_large", f"Request bodies are limited to {MAX_BODY_BYTES} bytes")
        try:
            fetch_request = FetchRequest.model_validate_json(body)
        except ValidationError as exc:
            return error(422, "invalid_request", _validation_detail(exc))
        try:
            response = await anyio.to_thread.run_sync(core.fetch, fetch_request)
        except RelayError as exc:
            return error(exc.status, exc.code, exc.detail)
        return Response(response.model_dump_json(), media_type="application/json")

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            for mount in mounts:
                if mount.lifespan is not None:
                    await stack.enter_async_context(mount.lifespan())
            yield

    relay_app = Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
            Route("/v1/info", info, methods=["GET"]),
            Route("/v1/drop", drop, methods=["POST"]),
            Route("/v1/fetch", fetch, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
    return RelayApplication(relay_app, core, store, mounts, log_requests)


def run_relay(
    *,
    host: str,
    port: int,
    db_path: str | Path,
    trust_proxy: bool,
    log_requests: bool,
    ip_header: str = DEFAULT_IP_HEADER,
    extensions: Sequence[Extension] = (),
) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_relay_app(
        db_path=db_path,
        trust_proxy=trust_proxy,
        ip_header=ip_header,
        log_requests=log_requests,
        extensions=extensions,
    )
    log.info("Yonderton relay %s listening on %s:%s (db=%s)", __version__, host, port, os.fspath(db_path))
    uvicorn.run(app, host=host, port=port, access_log=False, proxy_headers=False, log_level="warning")
