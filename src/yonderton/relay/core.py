"""Relay rules, shared by the HTTP relay server and the zero-setup local relay.

A relay stores signed, encrypted envelopes until they expire and hands them only to the
owner of the mailbox (proved by a fresh signature). It never sees names, text or links.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from ..crypto import verify
from ..postcards import verify_envelope
from ..protocol import (
    MAX_CLOCK_SKEW_SECONDS,
    DropAck,
    Envelope,
    FetchRequest,
    FetchResponse,
    FetchResult,
    StoredPostcard,
    b64d,
    coordinate_matches,
    fetch_signing_bytes,
)
from .store import DuplicatePostcard, MailboxFull, Store

DEFAULT_MAX_PER_MAILBOX = 1000
PURGE_INTERVAL_SECONDS = 60


class RelayError(Exception):
    """A request the relay refuses, with an HTTP status and a stable error code."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class RelayCore:
    def __init__(
        self,
        store: Store,
        *,
        max_per_mailbox: int = DEFAULT_MAX_PER_MAILBOX,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.max_per_mailbox = max_per_mailbox
        self._clock = clock
        self._last_purge = 0.0
        self._purge_lock = threading.Lock()

    @property
    def instance_id(self) -> str:
        return self.store.instance_id

    def now(self) -> int:
        return int(self._clock())

    def _maybe_purge(self, now: int) -> None:
        with self._purge_lock:
            if now - self._last_purge < PURGE_INTERVAL_SECONDS:
                return
            self._last_purge = now
        self.store.purge_expired(now)

    def drop(self, envelope: Envelope) -> DropAck:
        now = self.now()
        if abs(envelope.ts - now) > MAX_CLOCK_SKEW_SECONDS:
            raise RelayError(
                400,
                "clock_skew",
                f"Postcard timestamp is more than {MAX_CLOCK_SKEW_SECONDS}s away from relay time {now}; "
                "check this computer's clock",
            )
        if envelope.exp <= now:
            raise RelayError(400, "expired", "Postcard already expired")
        if not verify_envelope(envelope):
            raise RelayError(401, "invalid_signature", "Postcard signature does not match its sender")
        self._maybe_purge(now)
        if not self.store.has_room():
            raise RelayError(507, "relay_full", "This relay has no space left for new postcards; try again later")
        try:
            seq = self.store.insert_postcard(
                id=envelope.id,
                coord=envelope.to,
                sender=envelope.sender,
                ts=envelope.ts,
                exp=envelope.exp,
                envelope_json=envelope.model_dump_json(),
                now=now,
                max_per_mailbox=self.max_per_mailbox,
            )
        except DuplicatePostcard:
            raise RelayError(409, "duplicate", "A postcard with this id was already delivered") from None
        except MailboxFull:
            raise RelayError(
                507, "mailbox_full", "That mailbox is full; postcards there must expire before more fit"
            ) from None
        return DropAck(id=envelope.id, seq=seq, exp=envelope.exp)

    def fetch(self, request: FetchRequest) -> FetchResponse:
        now = self.now()
        if abs(request.ts - now) > MAX_CLOCK_SKEW_SECONDS:
            raise RelayError(
                401,
                "stale_request",
                f"Fetch timestamp is more than {MAX_CLOCK_SKEW_SECONDS}s away from relay time {now}; "
                "check this computer's clock",
            )
        for item in request.items:
            public_key = b64d(item.pk)
            if not coordinate_matches(item.coord, public_key):
                raise RelayError(401, "not_owner", f"Key does not own mailbox {item.coord}")
            message = fetch_signing_bytes(coord=item.coord, pk=item.pk, since=item.since, ts=request.ts)
            if not verify(public_key, message, b64d(item.sig)):
                raise RelayError(401, "invalid_signature", f"Bad fetch signature for {item.coord}")

        self._maybe_purge(now)  # so expired mail also goes away while nobody writes
        results = []
        for item in request.items:
            rows, more = self.store.fetch_postcards(item.coord, item.since, request.limit, now)
            postcards = [StoredPostcard(seq=seq, envelope=Envelope.model_validate_json(raw)) for seq, raw in rows]
            results.append(
                FetchResult(
                    coord=item.coord,
                    postcards=postcards,
                    next=postcards[-1].seq if postcards else item.since,
                    more=more,
                )
            )
        return FetchResponse(relay=self.instance_id, now=now, results=results)

    def health(self) -> dict:
        now = self.now()
        return {"active_postcards": self.store.count_active(now), "relay": self.instance_id}
