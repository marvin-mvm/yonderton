"""Yonderton wire protocol, version 1.

Everything a relay and a client must agree on lives here: size limits, mailbox
coordinates, the signed envelope, signed fetch requests and the decrypted note.
The byte-level specification is in docs/PROTOCOL.md.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROTOCOL_VERSION = 1

# Limits -------------------------------------------------------------------------------
MAX_TEXT_CHARS = 2000  # characters of message text in one postcard
MAX_NAME_CHARS = 40  # display name of the sender
MAX_URL_CHARS = 1024  # one optional link
MAX_APP_CHARS = 40  # label of the app that sent it ("Cursor", "Claude Desktop", ...)
MAX_CT_CHARS = 16_000  # base64url ciphertext; fits MAX_TEXT_CHARS of 4-byte characters plus link
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_TTL_SECONDS = 72 * 3600
MAX_CLOCK_SKEW_SECONDS = 300
MAX_FETCH_COORDINATES = 25
MAX_FETCH_LIMIT = 200
DEFAULT_FETCH_LIMIT = 50

# Domain separation for every signature and hash ---------------------------------------
DOMAIN_ENVELOPE = b"yonderton/v1/envelope\n"
DOMAIN_FETCH = b"yonderton/v1/fetch\n"
_DOMAIN_HOME = b"yonderton/v1/home\n"
_DOMAIN_ROOM = b"yonderton/v1/room\n"

COORDINATE_RE = re.compile(r"^(home|room)_[0-9a-f]{32}$")
# Any mailbox-shaped string. Prefixes other than home_/room_ are reserved for later protocol
# versions (for example public topics or verified domains) and are refused with a clear error.
_ANY_COORDINATE_RE = re.compile(r"^([a-z]{2,12})_[0-9a-f]{32}$")
UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
ROOM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_B64_RE = re.compile(r"^[A-Za-z0-9_-]*$")
_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()-]*$")
# Control characters (except tab and newline), zero-width and bidi-override characters.
_INVISIBLE_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")


# Encoding helpers ----------------------------------------------------------------------
def b64e(data: bytes) -> str:
    """Unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64d(text: str, length: int | None = None) -> bytes:
    """Strict unpadded base64url decode; rejects non-canonical encodings."""
    if not isinstance(text, str) or not _B64_RE.match(text):
        raise ValueError("not base64url")
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not base64url") from exc
    if b64e(data) != text:
        raise ValueError("non-canonical base64url")
    if length is not None and len(data) != length:
        raise ValueError(f"expected {length} bytes")
    return data


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON used for everything that gets signed."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def compact_json(obj: Any) -> bytes:
    """UTF-8 JSON used for encrypted note bodies (non-ASCII text stays one char = up to 4 bytes)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# Mailbox coordinates ---------------------------------------------------------------------
def home_coordinate(public_key: bytes) -> str:
    """Mailbox of an identity, derived from its Ed25519 public key."""
    return "home_" + hashlib.sha256(_DOMAIN_HOME + public_key).hexdigest()[:32]


def room_coordinate(room_public_key: bytes) -> str:
    """Mailbox of a Hotel Room, derived from the room's own Ed25519 public key."""
    return "room_" + hashlib.sha256(_DOMAIN_ROOM + room_public_key).hexdigest()[:32]


def coordinate_matches(coordinate: str, public_key: bytes) -> bool:
    """True if `public_key` owns `coordinate` (used to authorize fetches)."""
    if coordinate.startswith("home_"):
        return coordinate == home_coordinate(public_key)
    if coordinate.startswith("room_"):
        return coordinate == room_coordinate(public_key)
    return False


# Text hygiene ------------------------------------------------------------------------------
def clean_text(text: str) -> str:
    """Normalize message text: unify newlines, drop control/invisible characters, trim."""
    return _INVISIBLE_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def clean_name(name: str) -> str:
    """Single-line display name without control characters or angle brackets."""
    flat = _INVISIBLE_RE.sub("", name.replace("\n", " ").replace("\t", " "))
    flat = flat.replace("<", "").replace(">", "")
    return " ".join(flat.split())[:MAX_NAME_CHARS].strip()


def clean_app(app: str | None) -> str | None:
    if not app:
        return None
    flat = re.sub(r"[^A-Za-z0-9 ._()-]", "", " ".join(str(app).split()))[:MAX_APP_CHARS].strip()
    return flat if flat and _APP_RE.match(flat) else None


def validate_url(url: str) -> str:
    if len(url) > MAX_URL_CHARS:
        raise ValueError(f"link is longer than {MAX_URL_CHARS} characters")
    if any(ch.isspace() for ch in url) or _INVISIBLE_RE.search(url):
        raise ValueError("link must not contain spaces or control characters")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError("link must start with https:// or http://")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ValueError("link is not a valid URL") from exc
    if not parsed.netloc:
        raise ValueError("link must include a host name")
    return url


def normalize_room_name(name: str) -> str:
    cleaned = "-".join(str(name).strip().lstrip("#").strip().lower().split())
    if not ROOM_NAME_RE.match(cleaned):
        raise ValueError("Room names are 1-64 lowercase letters, digits, '.', '_' or '-' (for example: project-atlas)")
    return cleaned


# Wire models -----------------------------------------------------------------------------
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _check_coordinate(value: str, what: str) -> str:
    if COORDINATE_RE.match(value):
        return value
    other = _ANY_COORDINATE_RE.match(value)
    if other:
        raise ValueError(
            f"{what}: mailbox type '{other.group(1)}_' is not supported by protocol v1 "
            "(the sender may be newer than this relay)"
        )
    raise ValueError(f"{what} must be a home_ or room_ coordinate")


def _check_b64(value: str, length: int | None, what: str) -> str:
    try:
        b64d(value, length)
    except ValueError as exc:
        raise ValueError(f"{what} must be base64url" + (f" of {length} bytes" if length else "")) from exc
    return value


class Envelope(_Strict):
    """A signed, encrypted postcard as stored and served by a relay."""

    v: Literal[1] = 1
    id: str
    to: str
    sender: str
    ts: int
    exp: int
    nonce: str
    ct: str
    sig: str

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not UUID4_RE.match(v):
            raise ValueError("id must be a lowercase UUIDv4")
        return v

    @field_validator("to")
    @classmethod
    def _to(cls, v: str) -> str:
        return _check_coordinate(v, "to")

    @field_validator("sender")
    @classmethod
    def _sender(cls, v: str) -> str:
        return _check_b64(v, 32, "sender")

    @field_validator("nonce")
    @classmethod
    def _nonce(cls, v: str) -> str:
        return _check_b64(v, 24, "nonce")

    @field_validator("ct")
    @classmethod
    def _ct(cls, v: str) -> str:
        if not v or len(v) > MAX_CT_CHARS:
            raise ValueError(f"ct must be 1-{MAX_CT_CHARS} characters")
        _check_b64(v, None, "ct")
        if len(b64d(v)) < 16:
            raise ValueError("ct is too short to be authenticated ciphertext")
        return v

    @field_validator("sig")
    @classmethod
    def _sig(cls, v: str) -> str:
        return _check_b64(v, 64, "sig")

    @model_validator(mode="after")
    def _times(self) -> Envelope:
        if self.ts <= 0:
            raise ValueError("ts must be a positive unix timestamp")
        ttl = self.exp - self.ts
        if ttl < MIN_TTL_SECONDS or ttl > MAX_TTL_SECONDS:
            raise ValueError(f"exp - ts must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS} seconds")
        return self

    def signing_bytes(self) -> bytes:
        return DOMAIN_ENVELOPE + canonical_json(self.model_dump(exclude={"sig"}))


class FetchItem(_Strict):
    """Proof that the requester owns one mailbox, plus where to resume reading it."""

    coord: str
    pk: str
    since: int = Field(ge=0)
    sig: str

    @field_validator("coord")
    @classmethod
    def _coord(cls, v: str) -> str:
        return _check_coordinate(v, "coord")

    @field_validator("pk")
    @classmethod
    def _pk(cls, v: str) -> str:
        return _check_b64(v, 32, "pk")

    @field_validator("sig")
    @classmethod
    def _sig(cls, v: str) -> str:
        return _check_b64(v, 64, "sig")


class FetchRequest(_Strict):
    v: Literal[1] = 1
    ts: int
    items: list[FetchItem] = Field(min_length=1, max_length=MAX_FETCH_COORDINATES)
    limit: int = Field(default=DEFAULT_FETCH_LIMIT, ge=1, le=MAX_FETCH_LIMIT)


def fetch_signing_bytes(*, coord: str, pk: str, since: int, ts: int) -> bytes:
    return DOMAIN_FETCH + canonical_json({"v": 1, "coord": coord, "pk": pk, "since": since, "ts": ts})


class DropAck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    v: int = 1
    id: str
    seq: int
    exp: int


class StoredPostcard(BaseModel):
    model_config = ConfigDict(extra="ignore")

    seq: int
    envelope: Envelope


class FetchResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    coord: str
    postcards: list[StoredPostcard] = Field(default_factory=list)
    next: int
    more: bool = False


class FetchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    v: int = 1
    relay: str
    now: int
    results: list[FetchResult] = Field(default_factory=list)


class Note(_Strict):
    """The decrypted content of a postcard. id/to/sender repeat the envelope's to bind them.

    Unknown fields are ignored so later versions can add optional fields (replies, kinds,
    attachments) without older clients rejecting their postcards. That is safe here because
    the note is authenticated by its encryption and bound to its envelope.
    """

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    v: Literal[1] = 1
    id: str
    to: str
    sender: str
    name: str
    text: str
    url: str | None = None
    app: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not v or v != clean_name(v):
            raise ValueError(f"name must be 1-{MAX_NAME_CHARS} printable characters on one line")
        return v

    @field_validator("text")
    @classmethod
    def _text(cls, v: str) -> str:
        if not v or v != clean_text(v):
            raise ValueError("text must be non-empty and free of control characters")
        if len(v) > MAX_TEXT_CHARS:
            raise ValueError(f"text is longer than {MAX_TEXT_CHARS} characters")
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        return None if v is None else validate_url(v)

    @field_validator("app")
    @classmethod
    def _app(cls, v: str | None) -> str | None:
        if v is not None and v != clean_app(v):
            raise ValueError("app must be a short plain label")
        return v
