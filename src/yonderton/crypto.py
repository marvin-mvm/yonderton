"""Keys, signatures and encryption, all built on libsodium (via PyNaCl).

* Identity: one random 32-byte seed -> Ed25519 signing key. The matching X25519 key for
  encryption is libsodium's standard Ed25519->Curve25519 conversion, so a contact card only
  needs to carry the Ed25519 public key.
* Home postcards: crypto_box (X25519 + XSalsa20-Poly1305) between sender and recipient.
  Only those two keys can open it, and it proves which of them wrote it.
* Hotel Rooms: a 32-byte room secret -> crypto_secretbox key + a room Ed25519 key that
  signs mailbox reads. Passphrase rooms stretch the passphrase with Argon2id first.
"""

from __future__ import annotations

import base64
import hashlib

import nacl.exceptions
import nacl.pwhash
import nacl.utils
from nacl.public import Box, PublicKey
from nacl.secret import SecretBox
from nacl.signing import SigningKey, VerifyKey

from .protocol import b64e, home_coordinate, room_coordinate

SEED_BYTES = 32
NONCE_BYTES = 24
ROOM_SECRET_BYTES = 32
MIN_PASSPHRASE_CHARS = 8

_NACL_ERRORS = (nacl.exceptions.CryptoError, ValueError, TypeError, RuntimeError)


class CryptoError(Exception):
    """A key was invalid or a ciphertext did not authenticate."""


def _derive(secret: bytes, person: bytes) -> bytes:
    return hashlib.blake2b(secret, digest_size=32, person=person).digest()


def _curve_public(public_key: bytes) -> PublicKey:
    try:
        return VerifyKey(public_key).to_curve25519_public_key()
    except _NACL_ERRORS as exc:
        raise CryptoError("invalid public key") from exc


def validate_public_key(public_key: bytes) -> bytes:
    """Reject anything that is not a usable Ed25519 public key."""
    if len(public_key) != 32:
        raise CryptoError("public keys are 32 bytes")
    _curve_public(public_key)
    return public_key


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    try:
        VerifyKey(public_key).verify(message, signature)
        return True
    except _NACL_ERRORS:
        return False


def fingerprint(public_key: bytes) -> str:
    """Short code people can compare out loud to confirm they saved the right key."""
    digest = hashlib.sha256(b"yonderton/v1/fingerprint\n" + public_key).digest()
    code = base64.b32encode(digest[:5]).decode("ascii")
    return f"{code[:4]}-{code[4:8]}"


class Identity:
    """A person's keys. Created once, stored as a 32-byte seed in their vault."""

    def __init__(self, seed: bytes) -> None:
        if len(seed) != SEED_BYTES:
            raise ValueError("identity seed must be 32 bytes")
        self._signing = SigningKey(seed)
        self.public_key = bytes(self._signing.verify_key)
        self.key_id = b64e(self.public_key)
        self.home_coordinate = home_coordinate(self.public_key)
        self._box_private = self._signing.to_curve25519_private_key()

    @classmethod
    def generate(cls) -> Identity:
        return cls(nacl.utils.random(SEED_BYTES))

    @property
    def seed(self) -> bytes:
        return bytes(self._signing)

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.public_key)

    def sign(self, message: bytes) -> bytes:
        return self._signing.sign(message).signature

    def seal_to(self, recipient_public_key: bytes, plaintext: bytes) -> tuple[bytes, bytes]:
        """Encrypt for one recipient. Returns (nonce, ciphertext)."""
        try:
            box = Box(self._box_private, _curve_public(recipient_public_key))
        except _NACL_ERRORS as exc:
            raise CryptoError("cannot encrypt to this key") from exc
        nonce = nacl.utils.random(NONCE_BYTES)
        return nonce, box.encrypt(plaintext, nonce).ciphertext

    def open_from(self, sender_public_key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
        try:
            return Box(self._box_private, _curve_public(sender_public_key)).decrypt(ciphertext, nonce)
        except (CryptoError, *_NACL_ERRORS) as exc:
            raise CryptoError("postcard could not be decrypted") from exc


class RoomKey:
    """Keys for one Hotel Room, all derived from the room's 32-byte secret."""

    def __init__(self, secret: bytes) -> None:
        if len(secret) != ROOM_SECRET_BYTES:
            raise ValueError("room secret must be 32 bytes")
        self.secret = secret
        self._box = SecretBox(_derive(secret, b"yonder-room-box"))
        self._signing = SigningKey(_derive(secret, b"yonder-room-sign"))
        self.public_key = bytes(self._signing.verify_key)
        self.key_id = b64e(self.public_key)
        self.coordinate = room_coordinate(self.public_key)

    def sign(self, message: bytes) -> bytes:
        return self._signing.sign(message).signature

    def seal(self, plaintext: bytes) -> tuple[bytes, bytes]:
        nonce = nacl.utils.random(NONCE_BYTES)
        return nonce, self._box.encrypt(plaintext, nonce).ciphertext

    def open(self, nonce: bytes, ciphertext: bytes) -> bytes:
        try:
            return self._box.decrypt(ciphertext, nonce)
        except _NACL_ERRORS as exc:
            raise CryptoError("room postcard could not be decrypted") from exc


def new_room_secret() -> bytes:
    return nacl.utils.random(ROOM_SECRET_BYTES)


def room_secret_from_passphrase(room_name: str, passphrase: str) -> bytes:
    """Stretch a shared passphrase with Argon2id (salted by the room name)."""
    phrase = passphrase.strip()
    if len(phrase) < MIN_PASSPHRASE_CHARS:
        raise ValueError(
            f"Room passphrases need at least {MIN_PASSPHRASE_CHARS} characters "
            "(or create the room and share its invite instead)"
        )
    salt = hashlib.blake2b(room_name.encode("utf-8"), digest_size=16, person=b"yonder-room-salt").digest()
    return nacl.pwhash.argon2id.kdf(
        ROOM_SECRET_BYTES,
        phrase.encode("utf-8"),
        salt,
        opslimit=nacl.pwhash.argon2id.OPSLIMIT_MODERATE,
        memlimit=nacl.pwhash.argon2id.MEMLIMIT_INTERACTIVE,
    )
