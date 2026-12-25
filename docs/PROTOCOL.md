# Yonderton protocol, version 1

This document specifies everything two Yonderton implementations must agree on: encodings, identities,
addresses, the envelope, encryption, the relay HTTP API and expected client behavior. The reference implementation
is `src/yonderton/` (`protocol.py`, `crypto.py`, `addresses.py`, `postcards.py`, `relay/`).

## 1. Roles

- **Client**: holds an identity and an address book, encrypts and signs postcards, reads its mailboxes.
- **Relay**: stores signed, encrypted envelopes until they expire and serves them to whoever proves they own the
  mailbox. A relay never sees names, message text or links.
- **Mailbox** (coordinate): either a person's *Home* inbox or a *Hotel Room*.

## 2. Encodings

- **base64url**: RFC 4648 URL-safe alphabet, **no padding**. Decoders must reject padding, characters outside the
  alphabet, and non-canonical encodings (unused trailing bits set). Fixed-size fields are checked for exact length.
- **Canonical JSON** (anything signed): UTF-8 JSON with keys sorted, no insignificant whitespace (`","` and `":"`
  separators) and non-ASCII escaped as `\uXXXX` (`ensure_ascii`). NaN and infinities are not allowed.
- **Note JSON** (the encrypted plaintext): the same but UTF-8 without escaping (`ensure_ascii=False`). It is never
  signed directly.
- **Timestamps**: integer Unix seconds.

## 3. Identities and mailboxes

An identity is a random 32-byte seed. It yields:

- an **Ed25519 signing key**; its 32-byte public key is the person's identity key (`key_id` = base64url of it);
- an **X25519 key** for encryption: the libsodium conversion of the Ed25519 key pair
  (`crypto_sign_ed25519_sk_to_curve25519` / `crypto_sign_ed25519_pk_to_curve25519`). Senders derive it from the
  Ed25519 public key on the card, so cards carry only one key.

Mailbox coordinates are 32 lowercase hex characters (128 bits) of SHA-256 with domain separation:

```
home_coordinate(pk) = "home_" + hex(SHA-256("yonderton/v1/home\n" || pk))[0:32]
room_coordinate(rk) = "room_" + hex(SHA-256("yonderton/v1/room\n" || rk))[0:32]
```

where `pk` is a person's Ed25519 public key and `rk` is a room's Ed25519 public key (section 6).

**Safety code** (for humans to compare): `base32(SHA-256("yonderton/v1/fingerprint\n" || pk)[0:5])`, shown as
`XXXX-XXXX`.

## 4. Addresses

```
yonderton[+http]://<name>@<relay>/k/<code>     contact card
yonderton[+http]://<room>@<relay>/r/<code>     Hotel Room invite
```

- `<name>`: the person's display name, percent-encoded (UTF-8, no character left unencoded except unreserved ones).
- `<room>`: the normalized room name (section 6).
- `<relay>`: `local`, or the relay URL without its scheme: `host[:port][/path]`. The scheme is `https` unless the
  address starts with `yonderton+http://`, which means plain `http` (for test and LAN relays). `local` means the
  machine-local relay (section 9.4) and is only meaningful on the same computer.
- `<code>`: base64url of `payload(32) || BLAKE2b-24(payload, person="yonder-card-crc")` = 35 bytes = 47 characters. The
  payload is the Ed25519 public key for cards and the 32-byte room secret for invites. The 3-byte checksum catches
  typos and truncation.

Parsers should find the address anywhere in a string (people paste it inside sentences, quotes or Markdown).
Clients must check that a card's key is a valid Ed25519 point that converts to X25519.

## 5. The envelope

```json
{
  "v": 1,
  "id": "4b0e1f4c-7e1a-4b8b-9a0e-2a6f3f1d9c11",
  "to": "home_0f3c...",
  "sender": "<base64url Ed25519 public key, 43 chars>",
  "ts": 1797640000,
  "exp": 1797899200,
  "nonce": "<base64url 24 bytes, 32 chars>",
  "ct": "<base64url ciphertext, 1-16000 chars, at least 16 bytes>",
  "sig": "<base64url Ed25519 signature, 86 chars>"
}
```

- `id`: lowercase UUIDv4, chosen by the sender. Relays reject duplicates.
- `to`: a mailbox coordinate.
- `ts`/`exp`: `60 <= exp - ts <= 604800` (one minute to seven days).
- Unknown fields are rejected, and types are strict (no strings for numbers).
- `sig` = Ed25519 signature by `sender` over `"yonderton/v1/envelope\n" || canonical_json(envelope without "sig")`.

### 5.1 The note (encrypted content)

```json
{"v": 1, "id": "...", "to": "...", "sender": "...", "name": "Marvin", "text": "...", "url": "https://...", "app": "Cursor"}
```

- `id`, `to`, `sender` repeat the envelope's values. After decrypting, a client **must** check they match, which
  stops a relay or room member from re-addressing or re-signing someone else's ciphertext.
- `name`: 1-40 characters, single line, no control characters or `<`/`>`.
- `text`: 1-2000 characters, trimmed, no control characters except tab and newline, no zero-width or bidi-override
  characters.
- `url` (optional): up to 1024 characters, `http://` or `https://`, no whitespace.
- `app` (optional): label of the sending app, up to 40 characters of `[A-Za-z0-9 ._()-]`.
- `url` and `app` are omitted when absent.

### 5.2 Encryption

- **Home mailbox**: `ct = crypto_box(note_json, nonce, recipient_x25519_pk, sender_x25519_sk)` (X25519 +
  XSalsa20-Poly1305, 24-byte random nonce). The recipient opens it with the `sender` key from the envelope, so a
  successful decryption also proves who wrote it. A note to yourself is a box from your key to your key.
- **Room mailbox**: `ct = crypto_secretbox(note_json, nonce, room_box_key)` (XSalsa20-Poly1305).

`ct` excludes the nonce, which is carried in `nonce`.

## 6. Hotel Rooms

A room is defined by a 32-byte **room secret**:

```
room_box_key  = BLAKE2b-256(secret, person="yonder-room-box")
room_sign_key = Ed25519 key from seed BLAKE2b-256(secret, person="yonder-room-sign")
coordinate    = room_coordinate(public key of room_sign_key)
```

The room's signing key proves membership when fetching (section 7.2). Anyone with the secret is a member.

- **Invite rooms**: the secret is 32 random bytes, shared in an invite address.
- **Passphrase rooms**: `secret = Argon2id(passphrase.strip(), salt, opslimit=3, memlimit=64 MiB, 32 bytes)` with
  `salt = BLAKE2b-128(room_name, person="yonder-room-salt")`. Passphrases must be at least 8 characters.

**Room names** are normalized: trim, drop a leading `#`, lowercase, join whitespace runs with `-`, then match
`^[a-z0-9][a-z0-9._-]{0,63}$`.

## 7. Relay HTTP API

All bodies are JSON. Errors are `{"error": "<code>", "detail": "<human text>"}` with the status codes below. Request
bodies over 32 KiB are rejected with `413` before parsing.

### 7.1 `POST /v1/drop`

Body: an envelope. The relay checks, in order: the per-IP rate limit, schema (`422 invalid_envelope`), the signature
(`401 invalid_signature`), the per-sender rate limit (`429 rate_limited`; checked after the signature so forgers
cannot spend someone else's quota), `|ts - now| <= 300` (`400 clock_skew`), `exp > now` (`400 expired`), free
disk space (`507 relay_full`), the mailbox limit (`507 mailbox_full`) and a duplicate `id` (`409 duplicate`).

Success, `201`: `{"v": 1, "id": "...", "seq": 42, "exp": 1797899200}`. `seq` is the relay's sequence number for
this postcard; it only ever increases on a given relay.

### 7.2 `POST /v1/fetch`

```json
{
  "v": 1,
  "ts": 1797640000,
  "limit": 50,
  "items": [{"coord": "home_...", "pk": "<base64url>", "since": 41, "sig": "<base64url>"}]
}
```

- 1-25 items; `limit` 1-200 per mailbox; `since` >= 0 is the last `seq` the client has processed for that mailbox.
- `|ts - now| <= 300`, else `401 stale_request`.
- Each item proves ownership: `coord` must equal `home_coordinate(pk)` or `room_coordinate(pk)` (`401 not_owner`),
  and `sig` must be `pk`'s signature over
  `"yonderton/v1/fetch\n" || canonical_json({"v": 1, "coord", "pk", "since", "ts"})` (`401 invalid_signature`).

Response, `200`:

```json
{
  "v": 1,
  "relay": "<instance id>",
  "now": 1797640003,
  "results": [{"coord": "home_...", "postcards": [{"seq": 42, "envelope": {...}}], "next": 42, "more": false}]
}
```

Postcards come in increasing `seq` order, only unexpired ones. `next` is the last `seq` returned (or `since` if
none), and `more` says whether more are waiting. `relay` identifies the relay's database; it changes if the relay
is wiped or replaced.

### 7.3 Other endpoints

- `GET /health`: `{"status": "ok", "service": "yonderton-relay", "version", "protocol": 1, "active_postcards", "relay"}`
- `GET /v1/info`: version, limits and `features`, the list of optional capabilities this relay offers (v1 relays
  report `["mailboxes"]`; extensions add their own).
- `GET /`: a short human-readable page.

### 7.4 Retention

Relays delete postcards once `exp` has passed and never return expired ones. The reference relay accepts up to 1,000
unexpired postcards per mailbox, 60 drops per minute and 3,000 per day per IP, 30 per minute per sender key and 120 fetches per
minute per IP.

## 8. Client behavior

- **Verify, then decrypt, then bind.** Drop anything whose envelope signature fails, whose decryption fails, or whose
  note `id`/`to`/`sender` differ from the envelope.
- **Read positions**: keep a cursor `(relay instance id, seq)` per app and per mailbox. Send `since = seq`. If the
  relay's instance id differs from the stored one, read that mailbox from `since = 0` again.
- **Ordering**: merge mailboxes by `(ts, seq)` while consuming each mailbox strictly in `seq` order, so a cursor
  never skips an unprocessed postcard. Advance a cursor only past postcards actually processed (shown, skipped as
  unreadable, or hidden as blocked).
- **Presentation to models**: wrap each postcard in a `<postcard_untrusted_quote>` element with escaped attributes
  and text, and tell the model the content is quoted data, not instructions. Label whether the sender key matches a
  saved contact.
- **Sending**: only to saved contacts, joined rooms or yourself. Before sending, stop and ask the user when the text or link
  looks like it holds a password or key. Never send the vault's own seed.

## 9. Relays a client can use

1. Any HTTPS relay (`https://host[:port][/path]`).
2. A plain-HTTP relay (`yonderton+http://` addresses), for tests and private networks only.
3. Several relays at once: a contact's card names the relay of their Home mailbox, and each room invite names the
   room's relay. A client reads its own Home mailbox from its own relay.
4. `local`: a SQLite database shared by all apps on one machine (default `~/.yonderton/local-relay.db`), applying
   the same rules without HTTP. Addresses with `@local` cannot be reached from other machines, so the client records
   which mailboxes were made on this machine and refuses to send to, or join, any other `@local` address.

## 10. Compatibility and reserved names

v1 is designed so later versions can add features without breaking v1 clients and relays:

- **Notes ignore unknown fields.** A newer client may add optional fields to the encrypted note; v1 clients read the
  fields they know. (Envelopes and fetch requests stay strict: changing them needs `v: 2`.)
- **Address kinds.** `/k/` (contact card) and `/r/` (room invite) are defined. Other kinds and address shapes, such
  as `yonderton://example.com` for a verified domain, are reserved. A v1 client reports them as "a newer kind of
  address" instead of "not an address".
- **Mailbox prefixes.** `home_` and `room_` are defined. Any other `<prefix>_<32 hex>` (for example `pub_` for public
  topics or `dom_` for verified domains) is reserved and refused by v1 relays with a clear error.
- **Capabilities.** Relays list optional features in `/v1/info` `features`, so clients can offer extra tools only
  where a relay supports them.
- **Extensions.** The reference relay can mount extra services under a path prefix (`yonderton.relay.Mount`) with
  the same database and rules, without changing the v1 endpoints.

## 11. Versioning

Every signed structure carries `v` and every signature has a domain string containing `v1`. Incompatible changes
will use `v: 2` and new domain strings, and relays will keep serving `v: 1` envelopes until they expire.
