import time

import pytest

from yonderton.crypto import (
    CryptoError,
    Identity,
    RoomKey,
    fingerprint,
    new_room_secret,
    room_secret_from_passphrase,
    validate_public_key,
    verify,
)
from yonderton.postcards import PostcardTooLarge, open_postcard, seal_postcard
from yonderton.protocol import DOMAIN_ENVELOPE, Envelope, b64e, canonical_json


def test_identity_is_deterministic_from_seed():
    a = Identity.generate()
    b = Identity(a.seed)
    assert (a.public_key, a.key_id, a.home_coordinate, a.fingerprint) == (
        b.public_key,
        b.key_id,
        b.home_coordinate,
        b.fingerprint,
    )
    with pytest.raises(ValueError):
        Identity(b"short")


def test_signatures():
    a = Identity.generate()
    sig = a.sign(b"hello")
    assert verify(a.public_key, b"hello", sig)
    assert not verify(a.public_key, b"hellO", sig)
    assert not verify(Identity.generate().public_key, b"hello", sig)
    assert not verify(b"bad", b"hello", sig)


def test_box_only_opens_for_the_two_parties():
    a, b, c = Identity.generate(), Identity.generate(), Identity.generate()
    nonce, ct = a.seal_to(b.public_key, b"secret")
    assert b.open_from(a.public_key, nonce, ct) == b"secret"
    assert a.open_from(b.public_key, nonce, ct) == b"secret"  # sender can re-read its own box
    with pytest.raises(CryptoError):
        c.open_from(a.public_key, nonce, ct)
    with pytest.raises(CryptoError):
        b.open_from(c.public_key, nonce, ct)  # wrong claimed sender
    with pytest.raises(CryptoError):
        b.open_from(a.public_key, nonce, ct[:-1] + bytes([ct[-1] ^ 1]))


def test_invalid_public_keys_are_rejected():
    for bad in (bytes(32), b"\x01" + bytes(31), bytes(31)):
        with pytest.raises(CryptoError):
            validate_public_key(bad)
    with pytest.raises(CryptoError):
        Identity.generate().seal_to(bytes(32), b"x")


def test_room_keys():
    secret = new_room_secret()
    r1, r2 = RoomKey(secret), RoomKey(secret)
    assert r1.coordinate == r2.coordinate and r1.coordinate.startswith("room_")
    nonce, ct = r1.seal(b"room note")
    assert r2.open(nonce, ct) == b"room note"
    with pytest.raises(CryptoError):
        RoomKey(new_room_secret()).open(nonce, ct)
    assert verify(r1.public_key, b"m", r2.sign(b"m"))


def test_passphrase_rooms_are_salted_by_name_and_need_length():
    s1 = room_secret_from_passphrase("atlas", "orchid-key-77")
    assert s1 == room_secret_from_passphrase("atlas", "  orchid-key-77 ")
    assert s1 != room_secret_from_passphrase("atlas-2", "orchid-key-77")
    assert len(s1) == 32
    with pytest.raises(ValueError):
        room_secret_from_passphrase("atlas", "short")


def test_fingerprint_format():
    code = fingerprint(Identity.generate().public_key)
    assert len(code) == 9 and code[4] == "-"


def _seal(sender, recipient, text="hello", **kw):
    return seal_postcard(
        sender,
        to=recipient.home_coordinate,
        seal=lambda p: sender.seal_to(recipient.public_key, p),
        name="Sender",
        text=text,
        url=kw.get("url"),
        app=kw.get("app"),
        ttl_seconds=3600,
        now=int(time.time()),
    )


def test_postcards_bind_envelope_to_content():
    a, b, eve = Identity.generate(), Identity.generate(), Identity.generate()
    env, note = _seal(a, b, url="https://x.example", app="Cursor")
    assert open_postcard(env, lambda n, c: b.open_from(a.public_key, n, c)) == note

    # Eve re-signs Alice's ciphertext as her own: decryption with Eve as sender fails.
    body = env.model_dump(exclude={"sig"}) | {"sender": eve.key_id}
    forged = Envelope(**body, sig=b64e(eve.sign(DOMAIN_ENVELOPE + canonical_json(body))))
    with pytest.raises(CryptoError):
        open_postcard(forged, lambda n, c: b.open_from(eve.public_key, n, c))

    # A relay moving Alice's postcard to another mailbox is detected after decryption.
    room = RoomKey(new_room_secret())
    env2, _ = seal_postcard(
        a,
        to=room.coordinate,
        seal=room.seal,
        name="A",
        text="x",
        url=None,
        app=None,
        ttl_seconds=60,
        now=int(time.time()),
    )
    body2 = env2.model_dump(exclude={"sig"}) | {"to": "room_" + "0" * 32}
    moved = Envelope(**body2, sig=b64e(a.sign(DOMAIN_ENVELOPE + canonical_json(body2))))
    with pytest.raises(CryptoError):
        open_postcard(moved, room.open)


def test_max_size_postcard_fits_and_oversize_is_refused():
    a, b = Identity.generate(), Identity.generate()
    env, _ = _seal(a, b, text="😀" * 2000, url="https://example.com/" + "a" * 1000)
    assert len(env.ct) <= 16_000

    def huge_seal(plaintext):
        return a.seal_to(b.public_key, plaintext * 20)

    with pytest.raises(PostcardTooLarge):
        seal_postcard(
            a,
            to=b.home_coordinate,
            seal=huge_seal,
            name="A",
            text="x" * 2000,
            url=None,
            app=None,
            ttl_seconds=60,
            now=1,
        )
