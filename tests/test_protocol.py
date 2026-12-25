import time
import uuid

import pytest
from pydantic import ValidationError

from yonderton.crypto import Identity
from yonderton.postcards import seal_postcard, verify_envelope
from yonderton.protocol import (
    MAX_TEXT_CHARS,
    Envelope,
    FetchRequest,
    Note,
    b64d,
    b64e,
    canonical_json,
    clean_name,
    clean_text,
    coordinate_matches,
    home_coordinate,
    normalize_room_name,
    room_coordinate,
    validate_url,
)


def _envelope(**overrides):
    a = Identity.generate()
    now = int(time.time())
    env, _ = seal_postcard(
        a,
        to=a.home_coordinate,
        seal=lambda p: a.seal_to(a.public_key, p),
        name="A",
        text="hi",
        url=None,
        app=None,
        ttl_seconds=3600,
        now=now,
    )
    data = env.model_dump() | overrides
    return env, data


def test_b64_is_strict_and_canonical():
    data = bytes(range(32))
    text = b64e(data)
    assert "=" not in text and b64d(text, 32) == data
    for bad in ("not base64!", text + "=", text[:-1] + "!", "A"):
        with pytest.raises(ValueError):
            b64d(bad)
    with pytest.raises(ValueError):
        b64d(text, 31)
    # Setting the unused padding bits of the last character decodes to the same bytes in
    # Python's base64, so it must be rejected as non-canonical (no malleable encodings).
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    alt = text[:-1] + alphabet[alphabet.index(text[-1]) | 1]
    assert alt != text
    with pytest.raises(ValueError):
        b64d(alt)


def test_canonical_json_is_deterministic():
    assert canonical_json({"b": 1, "a": "é"}) == b'{"a":"\\u00e9","b":1}'


def test_coordinates_are_bound_to_their_kind():
    key = Identity.generate().public_key
    home, room = home_coordinate(key), room_coordinate(key)
    assert home.startswith("home_") and room.startswith("room_") and len(home) == 37
    assert coordinate_matches(home, key) and coordinate_matches(room, key)
    assert not coordinate_matches("home_" + room[5:], key)
    assert not coordinate_matches(home, Identity.generate().public_key)


def test_envelope_roundtrip_and_signature():
    env, data = _envelope()
    again = Envelope.model_validate_json(env.model_dump_json())
    assert again == env and verify_envelope(again)
    tampered = Envelope(**(data | {"ts": data["ts"] + 1, "exp": data["exp"] + 1}))
    assert not verify_envelope(tampered)


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", str(uuid.uuid1())),
        ("id", "C9BF9E57-1685-4C89-BAFB-FF5AF830BE8A"),
        ("to", "home_" + "0" * 31),
        ("to", "elsewhere"),
        ("sender", "short"),
        ("nonce", b64e(b"x" * 23)),
        ("ct", ""),
        ("ct", "A" * 16_004),
        ("sig", b64e(b"x" * 63)),
        ("ts", "123"),
        ("v", 2),
    ],
)
def test_envelope_rejects_malformed_fields(field, value):
    _, data = _envelope()
    with pytest.raises(ValidationError):
        Envelope(**(data | {field: value}))


def test_envelope_rejects_unknown_fields_and_bad_ttl():
    _, data = _envelope()
    with pytest.raises(ValidationError):
        Envelope(**(data | {"extra": 1}))
    with pytest.raises(ValidationError):
        Envelope(**(data | {"exp": data["ts"] + 59}))
    with pytest.raises(ValidationError):
        Envelope(**(data | {"exp": data["ts"] + 7 * 24 * 3600 + 1}))


def test_note_validation():
    base = {"id": str(uuid.uuid4()), "to": "home_" + "0" * 32, "sender": b64e(bytes(32)), "name": "Ana"}
    Note(**base, text="x" * MAX_TEXT_CHARS, url="https://example.com/a?b=1", app="Cursor")
    for bad in (
        {"text": "x" * (MAX_TEXT_CHARS + 1)},
        {"text": ""},
        {"text": "bell\x07"},
        {"text": " padded "},
        {"text": "ok", "url": "javascript:alert(1)"},
        {"text": "ok", "url": "https://exa mple.com"},
        {"text": "ok", "name": "line\nbreak"},
        {"text": "ok", "app": "<script>"},
    ):
        with pytest.raises(ValidationError):
            Note(**(base | bad))


def test_text_cleaning():
    assert clean_text("  a\r\nb\rc\u202e\u200b\x00 ") == "a\nb\nc"
    assert clean_text("tab\tand\nnewline") == "tab\tand\nnewline"
    assert clean_name(" <Ana>\n María\u202e ") == "Ana María"
    assert len(clean_name("x" * 100)) == 40


def test_urls_and_room_names():
    assert validate_url("http://localhost:8080/x") == "http://localhost:8080/x"
    for bad in ("ftp://x", "https://", "https://a b", "data:text/html,1", "https://x/" + "a" * 1100):
        with pytest.raises(ValueError):
            validate_url(bad)
    assert normalize_room_name(" #Project Atlas ") == "project-atlas"
    for bad in ("", "-x", "a" * 65, "émoji", "a/b"):
        with pytest.raises(ValueError):
            normalize_room_name(bad)


def test_fetch_request_limits():
    item = {"coord": "home_" + "0" * 32, "pk": b64e(bytes(32)), "since": 0, "sig": b64e(bytes(64))}
    FetchRequest(ts=1, items=[item] * 25)
    with pytest.raises(ValidationError):
        FetchRequest(ts=1, items=[item] * 26)
    with pytest.raises(ValidationError):
        FetchRequest(ts=1, items=[])
    with pytest.raises(ValidationError):
        FetchRequest(ts=1, items=[item | {"since": -1}])
    with pytest.raises(ValidationError):
        FetchRequest(ts=1, items=[item], limit=201)


def test_notes_ignore_fields_from_newer_versions():
    import json

    base = {"id": str(uuid.uuid4()), "to": "home_" + "0" * 32, "sender": b64e(bytes(32)), "name": "Ana", "text": "hi"}
    note = Note.model_validate_json(json.dumps(base | {"reply_to": "x", "kind": "reaction"}))
    assert note.text == "hi" and not hasattr(note, "reply_to")


def test_reserved_mailbox_types_get_a_clear_error():
    _, data = _envelope()
    with pytest.raises(ValidationError, match="mailbox type 'pub_' is not supported"):
        Envelope(**(data | {"to": "pub_" + "0" * 32}))
    item = {"coord": "dom_" + "0" * 32, "pk": b64e(bytes(32)), "since": 0, "sig": b64e(bytes(64))}
    with pytest.raises(ValidationError, match="mailbox type 'dom_'"):
        FetchRequest(ts=1, items=[item])
