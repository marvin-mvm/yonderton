"""Shareable addresses: contact cards and Hotel Room invites.

    yonderton://Marvin@relay.example.com/k/<47 chars>     contact card (public key)
    yonderton://project-atlas@relay.example.com/r/<47 chars>   room invite (room secret)
    yonderton+http://...                                  same, for a plain-http relay
    yonderton://Marvin@local/k/...                         relay on this computer only

The 47-character code is base64url(32-byte key or secret + 3-byte checksum), so a
mistyped or truncated address is rejected instead of silently reaching nobody.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlparse

from .crypto import CryptoError, fingerprint, validate_public_key
from .protocol import b64d, b64e, clean_name, normalize_room_name

LOCAL_RELAY = "local"
# The free relay run by the project, chosen with `yonderton use-relay yonderton`. It is part of the cards people
# share, so never change it. Whoever controls this address receives everyone's (sealed) envelopes.
PUBLIC_RELAY = "https://relay.yonderton.com"
PUBLIC_RELAY_NAME = "yonderton"
_ADDRESS_RE = re.compile(
    r"yonderton(\+http)?://([^\s@/<>\"'`]+)@([^\s<>\"'`]+?)/([kr])/([A-Za-z0-9_-]{47})(?![A-Za-z0-9_-])"
)


# Address kinds defined by protocol v1. Other single-letter kinds are reserved for later versions.
KNOWN_KINDS = ("k", "r")
_SHAPED_RE = re.compile(r"yonderton(\+[a-z]+)?://[^\s@/<>\"'`]+@[^\s<>\"'`]+?/([a-z])/")
_ANY_RE = re.compile(r"yonderton(?:\+[a-z]+)?://\S+")


class AddressError(ValueError):
    """A card, invite or relay URL could not be understood."""


def normalize_relay_url(value: str) -> str:
    """Canonical relay URL: 'local' or scheme://host[:port][/path] without a trailing slash.

    'yonderton' is a short name for the project's public relay.
    """
    raw = (value or "").strip()
    if raw.lower() in {"local", "local:", "local://"}:
        return LOCAL_RELAY
    if raw.lower() == PUBLIC_RELAY_NAME:
        if not PUBLIC_RELAY:
            raise AddressError("The public Yonderton relay isn't open yet. Use the address of a relay you trust.")
        return PUBLIC_RELAY
    if "://" not in raw:
        raise AddressError("Relay URLs look like https://relay.example.com (or 'local' for this computer)")
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError as exc:
        raise AddressError(f"Not a valid relay URL: {raw}") from exc
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise AddressError("Relay URLs must start with https:// (or http:// for a test relay)")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise AddressError("Relay URLs must not contain credentials, ?query or #fragment")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}"


def _relay_parts(relay: str) -> tuple[str, str]:
    if relay == LOCAL_RELAY:
        return "", LOCAL_RELAY
    scheme, rest = relay.split("://", 1)
    return ("+http" if scheme == "http" else ""), rest


def _relay_from_parts(plain_http: bool, hostpath: str) -> str:
    if hostpath.lower() == LOCAL_RELAY and not plain_http:
        return LOCAL_RELAY
    return normalize_relay_url(("http://" if plain_http else "https://") + hostpath)


def _checksum(payload: bytes) -> bytes:
    return hashlib.blake2b(payload, digest_size=3, person=b"yonder-card-crc").digest()


def _encode_code(payload: bytes) -> str:
    return b64e(payload + _checksum(payload))


def _decode_code(code: str) -> bytes:
    try:
        raw = b64d(code, 35)
    except ValueError as exc:
        raise AddressError("The code at the end of the address is damaged") from exc
    payload, check = raw[:32], raw[32:]
    if _checksum(payload) != check:
        raise AddressError("The address failed its checksum: it was mistyped or cut off")
    return payload


@dataclass(frozen=True)
class ContactCard:
    name: str
    public_key: bytes
    relay: str

    def format(self) -> str:
        plus, hostpath = _relay_parts(self.relay)
        return f"yonderton{plus}://{quote(self.name, safe='')}@{hostpath}/k/{_encode_code(self.public_key)}"

    @property
    def key_id(self) -> str:
        return b64e(self.public_key)

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.public_key)


@dataclass(frozen=True)
class RoomInvite:
    name: str
    secret: bytes
    relay: str

    def format(self) -> str:
        plus, hostpath = _relay_parts(self.relay)
        return f"yonderton{plus}://{self.name}@{hostpath}/r/{_encode_code(self.secret)}"


def parse_address(text: str) -> ContactCard | RoomInvite:
    """Find and decode the first card or invite in `text` (surrounding words are ignored)."""
    match = _ADDRESS_RE.search(text or "")
    if not match:
        shaped = _SHAPED_RE.search(text or "")
        if shaped and shaped.group(1) in (None, "+http") and shaped.group(2) in KNOWN_KINDS:
            raise AddressError("That Yonderton address is damaged or cut off; copy it again in full")
        if shaped or _ANY_RE.search(text or ""):
            raise AddressError(
                "That is a newer kind of Yonderton address. Update Yonderton to use it (uv tool upgrade yonderton)."
            )
        raise AddressError(
            "No Yonderton address found. Cards look like yonderton://Name@relay/k/... "
            "and room invites like yonderton://room-name@relay/r/..."
        )
    plain_http, name_part, hostpath, kind, code = match.groups()
    relay = _relay_from_parts(bool(plain_http), hostpath)
    payload = _decode_code(code)
    name = unquote(name_part)
    if kind == "k":
        try:
            validate_public_key(payload)
        except CryptoError as exc:
            raise AddressError("This card does not contain a valid key") from exc
        return ContactCard(name=clean_name(name) or "Contact", public_key=payload, relay=relay)
    try:
        room = normalize_room_name(name)
    except ValueError as exc:
        raise AddressError(str(exc)) from exc
    return RoomInvite(name=room, secret=payload, relay=relay)


def parse_card(text: str) -> ContactCard:
    address = parse_address(text)
    if not isinstance(address, ContactCard):
        raise AddressError("That is a Hotel Room invite, not a contact card (use join_room for invites)")
    return address


def parse_invite(text: str) -> RoomInvite:
    address = parse_address(text)
    if not isinstance(address, RoomInvite):
        raise AddressError("That is a contact card, not a Hotel Room invite (use add_contact for cards)")
    return address
