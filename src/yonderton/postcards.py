"""Build (seal + sign) and open (verify + decrypt + bind) postcards."""

from __future__ import annotations

import uuid
from collections.abc import Callable

from pydantic import ValidationError

from .crypto import CryptoError, Identity, verify
from .protocol import (
    DOMAIN_ENVELOPE,
    MAX_CT_CHARS,
    Envelope,
    Note,
    b64d,
    b64e,
    canonical_json,
    compact_json,
)

Sealer = Callable[[bytes], tuple[bytes, bytes]]
Opener = Callable[[bytes, bytes], bytes]


class PostcardTooLarge(ValueError):
    """The encrypted postcard would exceed the relay's size limit."""


def seal_postcard(
    identity: Identity,
    *,
    to: str,
    seal: Sealer,
    name: str,
    text: str,
    url: str | None,
    app: str | None,
    ttl_seconds: int,
    now: int,
) -> tuple[Envelope, Note]:
    """Encrypt a note with `seal` and sign the envelope with `identity`."""
    note = Note(id=str(uuid.uuid4()), to=to, sender=identity.key_id, name=name, text=text, url=url, app=app)
    nonce, ciphertext = seal(compact_json(note.model_dump(exclude_none=True)))
    ct = b64e(ciphertext)
    if len(ct) > MAX_CT_CHARS:
        raise PostcardTooLarge("This postcard is too large once encrypted; shorten the message or link")
    unsigned = {
        "v": 1,
        "id": note.id,
        "to": to,
        "sender": identity.key_id,
        "ts": now,
        "exp": now + ttl_seconds,
        "nonce": b64e(nonce),
        "ct": ct,
    }
    signature = identity.sign(DOMAIN_ENVELOPE + canonical_json(unsigned))
    return Envelope(**unsigned, sig=b64e(signature)), note


def verify_envelope(envelope: Envelope) -> bool:
    return verify(b64d(envelope.sender), envelope.signing_bytes(), b64d(envelope.sig))


def open_postcard(envelope: Envelope, opener: Opener) -> Note:
    """Decrypt and check that the note inside really belongs to this envelope."""
    plaintext = opener(b64d(envelope.nonce), b64d(envelope.ct))
    try:
        note = Note.model_validate_json(plaintext)
    except ValidationError as exc:
        raise CryptoError("postcard content is malformed") from exc
    if (note.id, note.to, note.sender) != (envelope.id, envelope.to, envelope.sender):
        raise CryptoError("postcard content does not match its envelope")
    return note
