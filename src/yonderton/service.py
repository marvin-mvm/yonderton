"""Everything Yonderton does, independent of how it is called (MCP tools or the CLI)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from . import addresses
from .addresses import (
    LOCAL_RELAY,
    PUBLIC_RELAY_NAME,
    AddressError,
    ContactCard,
    RoomInvite,
    normalize_relay_url,
    parse_address,
    parse_card,
)
from .client import RelayPool, RelayRejected, RelayTransport, RelayUnavailable
from .crypto import CryptoError, Identity, RoomKey, fingerprint, new_room_secret, room_secret_from_passphrase
from .postcards import PostcardTooLarge, Sealer, open_postcard, seal_postcard, verify_envelope
from .protocol import (
    MAX_FETCH_COORDINATES,
    MAX_TEXT_CHARS,
    Envelope,
    FetchItem,
    FetchRequest,
    FetchResponse,
    Note,
    StoredPostcard,
    b64d,
    b64e,
    clean_app,
    clean_name,
    clean_text,
    fetch_signing_bytes,
    home_coordinate,
    normalize_room_name,
    validate_url,
)
from .quarantine import QuotedPostcard, build_briefing
from .secretscan import find_secrets, join_words
from .vault import Blocked, Contact, Cursor, Room, Vault, VaultState

SELF_TARGETS = {"self", "me", "myself", "my inbox", "my home", "note to self", "home", "you"}
MAX_BRIEFING_POSTCARDS = 50
_URLSAFE = str.maketrans("+/", "-_")


class YondertonError(Exception):
    """A problem worth showing to the user as-is."""


class SecretFound(YondertonError):
    """The text looks like it holds a password or key. `ours` means it is this vault's own key."""

    def __init__(self, kinds: list[str], *, ours: bool = False) -> None:
        self.kinds = kinds
        self.ours = ours
        if ours:
            text = (
                "Not sent. It contains your own Yonderton key. Anyone who has it can read your mail and write as you."
            )
        else:
            text = (
                f"Not sent. It looks like it contains {join_words(kinds)}. A postcard is sealed on its way, but the "
                "person who gets it, and the AI apps on both sides, can read the text."
            )
        super().__init__(text)


@dataclass(frozen=True)
class SentPostcard:
    id: str
    label: str
    relay: str
    expires_at: int
    kind: str


@dataclass(frozen=True)
class Delivered:
    note: Note
    envelope: Envelope
    space: str
    contact: str | None
    relay: str


@dataclass
class Briefing:
    items: list[Delivered] = field(default_factory=list)
    more_waiting: bool = False
    hidden_blocked: int = 0
    unreadable: int = 0
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Target:
    kind: str
    label: str
    coordinate: str
    relay: str
    seal: Sealer


@dataclass(frozen=True)
class _Mailbox:
    kind: str  # "home" or "room"
    relay: str
    coordinate: str
    signer: Identity | RoomKey
    room: Room | None = None

    @property
    def cursor_key(self) -> str:
        return f"{self.relay}|{self.coordinate}"


def _relay_problem(exc: Exception) -> str:
    if isinstance(exc, RelayUnavailable):
        return f"Couldn't reach relay {exc.relay} ({exc.reason}). Postcards waiting there will show up next time."
    if isinstance(exc, RelayRejected):
        return f"Relay {exc.relay} refused the request: {exc.detail}"
    return f"Relay problem: {exc}"


def _shared_relay_hint() -> str:
    """How to become reachable from other computers, phrased to follow "to fix that," or "ask Bob to"."""
    if addresses.PUBLIC_RELAY:
        return f'say "join the Yonderton post office" (or run: yonderton use-relay {PUBLIC_RELAY_NAME})'
    return "choose a shared relay (yonderton use-relay https://...)"


class Yonderton:
    def __init__(
        self,
        vault: Vault,
        relays: RelayPool,
        *,
        app: str = "cli",
        home_relay: str | None = None,
        fixed_relay: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.vault = vault
        self.relays = relays
        self.app = clean_app(app) or "app"
        self._home_relay_override = home_relay
        self.fixed_relay = fixed_relay
        self._clock = clock

    # -- basics -------------------------------------------------------------------------
    @property
    def identity(self) -> Identity:
        return self.vault.identity

    def now(self) -> int:
        return int(self._clock())

    def home_relay(self, state: VaultState | None = None) -> str:
        if self._home_relay_override:
            return self._home_relay_override
        return (state or self.vault.read()).relay

    def card(self, state: VaultState | None = None) -> str:
        state = state or self.vault.read()
        relay = self.home_relay(state)
        self._mark_if_local(relay, self.identity.home_coordinate)
        return ContactCard(state.name, self.identity.public_key, relay).format()

    def _mark_if_local(self, relay: str, coordinate: str) -> None:
        """Every '@local' card and invite is made here, so other people on this computer can be recognized."""
        if relay == LOCAL_RELAY:
            self.relays.mark_local(coordinate)

    def status(self) -> dict:
        state = self.vault.read()
        return {
            "name": state.name,
            "card": self.card(state),
            "fingerprint": self.identity.fingerprint,
            "relay": self.home_relay(state),
            "app": self.app,
            "contacts": [
                {"name": c.name, "fingerprint": fingerprint(b64d(c.key)), "relay": c.relay}
                for c in sorted(state.contacts.values(), key=lambda c: c.name.lower())
            ],
            "rooms": [{"name": r.name, "relay": r.relay} for r in sorted(state.rooms.values(), key=lambda r: r.name)],
            "blocked": [{"key": b.key[:8], "label": b.label} for b in state.blocked.values()],
            "vault": self.vault.location,
        }

    def status_text(self) -> str:
        s = self.status()
        lines = [
            f"Name: {s['name']}",
            f"Your card (share it so people can send you postcards):\n{s['card']}",
            f"Safety code: {s['fingerprint']}",
            f"Relay: {s['relay']}",
            f"This app: {s['app']}",
        ]
        if s["relay"] == LOCAL_RELAY:
            lines.append(
                "Note: your relay is 'local', so only apps on this computer can reach you. To talk to people "
                f"on other computers, {_shared_relay_hint()}, then share your new card."
            )
        contacts = ", ".join(f"{c['name']} ({c['fingerprint']})" for c in s["contacts"]) or "none yet"
        rooms = ", ".join(f"#{r['name']}" for r in s["rooms"]) or "none yet"
        lines += [f"Contacts: {contacts}", f"Hotel Rooms: {rooms}"]
        if s["blocked"]:
            lines.append("Blocked: " + ", ".join(b["label"] or b["key"] for b in s["blocked"]))
        return "\n".join(lines)

    def set_name(self, name: str) -> str:
        cleaned = clean_name(name or "")
        if not cleaned:
            raise YondertonError("Names need at least one visible character (up to 40)")
        with self.vault.transaction() as state:
            state.name = cleaned
        return cleaned

    def use_relay(self, url: str) -> str:
        if self.fixed_relay:
            raise YondertonError("This Yonderton account always uses the relay that hosts it")
        try:
            relay = normalize_relay_url(url)
        except AddressError as exc:
            raise YondertonError(str(exc)) from exc
        with self.vault.transaction() as state:
            state.relay = relay
        return relay

    # -- contacts -------------------------------------------------------------------------
    def add_contact(self, card_text: str, name: str | None = None) -> tuple[Contact, list[str]]:
        try:
            card = parse_card(card_text or "")
        except AddressError as exc:
            raise YondertonError(str(exc)) from exc
        if card.public_key == self.identity.public_key:
            raise YondertonError("That is your own card. Share it with others so they can add you.")
        nickname = clean_name(name or card.name)
        if not nickname:
            raise YondertonError("Give the contact a name")
        notes: list[str] = []
        with self.vault.transaction() as state:
            for key, existing in list(state.contacts.items()):
                if existing.key == card.key_id and key != nickname.lower():
                    notes.append(f"Renamed contact {existing.name} to {nickname}.")
                    del state.contacts[key]
            previous = state.contacts.get(nickname.lower())
            if previous and previous.key != card.key_id:
                notes.append(f"Replaced the previous {previous.name}, who had a different key.")
            contact = Contact(name=nickname, key=card.key_id, relay=card.relay, added=self.now())
            state.contacts[nickname.lower()] = contact
            home = self.home_relay(state)
        if card.relay == LOCAL_RELAY:
            if not self.relays.is_local(home_coordinate(card.public_key)):
                notes.append(f"You can't send to {nickname} yet. {self._elsewhere(nickname)}")
        elif home == LOCAL_RELAY:
            notes.append(
                f"You can send to {nickname} now, but your relay is 'local', so {nickname} can't send postcards "
                f'back to you yet. To fix that, use the same relay: say "set my Yonderton relay to '
                f'{card.relay}" (or run: yonderton use-relay {card.relay}), then share your new card.'
            )
        elif card.relay != home:
            notes.append(f"{nickname}'s inbox is on relay {card.relay}.")
        return contact, notes

    @staticmethod
    def _elsewhere(name: str) -> str:
        return (
            f"{name}'s card only works on the computer it was made on, and that isn't this one. "
            f"Ask {name} to {_shared_relay_hint()} and send you the new card."
        )

    def remove_contact(self, name: str) -> bool:
        with self.vault.transaction() as state:
            return state.contacts.pop(clean_name(name or "").lower(), None) is not None

    # -- rooms ------------------------------------------------------------------------------
    def _room_name(self, name: str) -> str:
        try:
            return normalize_room_name(name or "")
        except ValueError as exc:
            raise YondertonError(str(exc)) from exc

    def create_room(self, name: str) -> str:
        room_name = self._room_name(name)
        with self.vault.transaction() as state:
            if room_name in state.rooms:
                raise YondertonError(f"You already have a room called #{room_name}; use room_invite to share it")
            room = Room(
                name=room_name,
                secret=b64e(new_room_secret()),
                relay=self.home_relay(state),
                joined=self.now(),
            )
            state.rooms[room_name] = room
        return self._invite(room)

    def _invite(self, room: Room) -> str:
        secret = b64d(room.secret, 32)
        self._mark_if_local(room.relay, RoomKey(secret).coordinate)
        return RoomInvite(room.name, secret, room.relay).format()

    def join_room(self, invite_or_name: str, passphrase: str | None = None) -> tuple[Room, str]:
        text = (invite_or_name or "").strip()
        invite: RoomInvite | None = None
        if "yonderton" in text.lower() and "://" in text:
            try:
                address = parse_address(text)
            except AddressError as exc:
                raise YondertonError(str(exc)) from exc
            if isinstance(address, ContactCard):
                raise YondertonError("That is a contact card; use add_contact for cards and join_room for invites")
            invite = address
            if invite.relay == LOCAL_RELAY and not self.relays.is_local(RoomKey(invite.secret).coordinate):
                raise YondertonError(
                    f"Not joined. The invite to #{invite.name} only works on the computer it was made on, and that "
                    f"isn't this one. Ask whoever made the room to {_shared_relay_hint()}, create the room again "
                    "and send you the new invite."
                )
        with self.vault.transaction() as state:
            if invite is None:
                if not passphrase:
                    raise YondertonError(
                        "Join with an invite (yonderton://room@relay/r/...) or with a room name plus its passphrase"
                    )
                room_name = self._room_name(text)
                try:
                    secret = room_secret_from_passphrase(room_name, passphrase)
                except ValueError as exc:
                    raise YondertonError(str(exc)) from exc
                invite = RoomInvite(room_name, secret, self.home_relay(state))
            existing = state.rooms.get(invite.name)
            if existing and (b64d(existing.secret, 32) != invite.secret or existing.relay != invite.relay):
                raise YondertonError(f"You are already in a different room called #{invite.name}; leave it first")
            room = existing or Room(name=invite.name, secret=b64e(invite.secret), relay=invite.relay, joined=self.now())
            state.rooms[invite.name] = room
        return room, invite.format()

    def leave_room(self, name: str) -> bool:
        room_name = self._room_name(name)
        with self.vault.transaction() as state:
            room = state.rooms.pop(room_name, None)
            if room is None:
                return False
            coord = RoomKey(b64d(room.secret, 32)).coordinate
            for cursors in state.cursors.values():
                cursors.pop(f"{room.relay}|{coord}", None)
        return True

    def room_invite(self, name: str) -> str:
        room_name = self._room_name(name)
        room = self.vault.read().rooms.get(room_name)
        if room is None:
            raise YondertonError(f"You are not in a room called #{room_name}")
        return self._invite(room)

    # -- blocking -------------------------------------------------------------------------
    def _find_key(self, state: VaultState, who: str) -> tuple[str, str]:
        query = (who or "").strip()
        contact = state.contacts.get(clean_name(query).lower())
        if contact:
            return contact.key, contact.name
        if len(query) < 6:
            raise YondertonError("Name a saved contact, or give at least 6 characters of the sender's key")
        matches = {k: v.name for k, v in state.senders.items() if k.startswith(query)}
        matches.update({c.key: c.name for c in state.contacts.values() if c.key.startswith(query)})
        matches.update({b.key: b.label for b in state.blocked.values() if b.key.startswith(query)})
        if not matches:
            raise YondertonError(f"No recent sender or contact has a key starting with {query}")
        if len(matches) > 1:
            raise YondertonError("That key prefix matches several senders; use more characters")
        return next(iter(matches.items()))

    def block(self, who: str) -> str:
        with self.vault.transaction() as state:
            key, label = self._find_key(state, who)
            if key == self.identity.key_id:
                raise YondertonError("You cannot block yourself")
            state.blocked[key] = Blocked(key=key, label=label or key[:8], at=self.now())
            return label or key[:8]

    def unblock(self, who: str) -> str:
        with self.vault.transaction() as state:
            query = (who or "").strip()
            for key, entry in list(state.blocked.items()):
                if entry.label.lower() == query.lower() or (len(query) >= 6 and key.startswith(query)):
                    del state.blocked[key]
                    return entry.label or key[:8]
        raise YondertonError(f"Nobody called {who} is blocked")

    # -- sending ----------------------------------------------------------------------------
    def _resolve_target(self, to: str, state: VaultState) -> _Target:
        raw = (to or "").strip()
        if not raw:
            raise YondertonError("Say who the postcard is for: a contact, a room, or 'self'")
        lowered = raw.lower()
        kind: str | None = None
        for prefix, prefix_kind in (
            ("contact:", "contact"),
            ("room:", "room"),
            ("#", "room"),
            ("@", "contact"),
        ):
            if lowered.startswith(prefix):
                kind, raw = prefix_kind, raw[len(prefix) :].strip()
                lowered = raw.lower()
                break
        identity = self.identity
        if kind is None and lowered in SELF_TARGETS:
            return _Target(
                "self",
                "your own Home inbox",
                identity.home_coordinate,
                self.home_relay(state),
                lambda plaintext: identity.seal_to(identity.public_key, plaintext),
            )
        if "yonderton" in lowered and "://" in lowered:
            raise YondertonError(
                "Postcards only go to saved contacts and joined rooms. Save this card with add_contact first."
            )
        contact = state.contacts.get(clean_name(raw).lower()) if kind in (None, "contact") else None
        room = None
        if kind in (None, "room"):
            try:
                room = state.rooms.get(normalize_room_name(raw))
            except ValueError:
                room = None
        if contact and room:
            raise YondertonError(f"'{raw}' is both a contact and a room; say 'contact:{raw}' or 'room:{raw}'")
        if contact:
            key = b64d(contact.key, 32)
            coordinate = home_coordinate(key)
            if contact.relay == LOCAL_RELAY and not self.relays.is_local(coordinate):
                raise YondertonError(f"Not sent. {self._elsewhere(contact.name)}")
            return _Target(
                "contact",
                f"{contact.name}'s Home inbox",
                coordinate,
                contact.relay,
                lambda plaintext: identity.seal_to(key, plaintext),
            )
        if room:
            room_key = RoomKey(b64d(room.secret, 32))
            return _Target("room", f"Hotel Room #{room.name}", room_key.coordinate, room.relay, room_key.seal)
        contacts = ", ".join(c.name for c in state.contacts.values()) or "none"
        rooms = ", ".join(f"#{r}" for r in state.rooms) or "none"
        raise YondertonError(
            f"No contact or room called '{raw}'. Contacts: {contacts}. Rooms: {rooms}. "
            "Use 'self' for a note to your own inbox."
        )

    def _check_for_secrets(self, text: str, *, allowed: bool) -> None:
        if b64e(self.identity.seed) in text.translate(_URLSAFE):
            raise SecretFound(["your own Yonderton key"], ours=True)
        kinds = [] if allowed else find_secrets(text)
        if kinds:
            raise SecretFound(kinds)

    def send(
        self,
        to: str,
        message: str,
        link: str | None = None,
        ttl_hours: int = 72,
        *,
        allow_secrets: bool = False,
    ) -> SentPostcard:
        text = clean_text(message or "")
        if not text:
            raise YondertonError("The message is empty")
        if len(text) > MAX_TEXT_CHARS:
            raise YondertonError(
                f"The message is {len(text)} characters; postcards hold up to {MAX_TEXT_CHARS}. "
                "Shorten it or put the details behind a link."
            )
        url = None
        if link and link.strip():
            try:
                url = validate_url(link.strip())
            except ValueError as exc:
                raise YondertonError(f"Link not accepted: {exc}") from exc
        if not 1 <= int(ttl_hours) <= 168:
            raise YondertonError("Postcards can live between 1 and 168 hours (7 days)")
        self._check_for_secrets(f"{text}\n{url or ''}", allowed=allow_secrets)
        state = self.vault.read()
        target = self._resolve_target(to, state)
        try:
            envelope, _ = seal_postcard(
                self.identity,
                to=target.coordinate,
                seal=target.seal,
                name=state.name,
                text=text,
                url=url,
                app=self.app,
                ttl_seconds=int(ttl_hours) * 3600,
                now=self.now(),
            )
        except (PostcardTooLarge, CryptoError) as exc:
            raise YondertonError(str(exc)) from exc
        try:
            ack = self.relays.get(target.relay).drop(envelope)
        except (RelayUnavailable, RelayRejected) as exc:
            raise YondertonError(f"Not sent. {_relay_problem(exc)}") from exc
        return SentPostcard(id=ack.id, label=target.label, relay=target.relay, expires_at=ack.exp, kind=target.kind)

    # -- receiving --------------------------------------------------------------------------
    def _mailboxes(self, state: VaultState) -> list[_Mailbox]:
        identity = self.identity
        boxes = [_Mailbox("home", self.home_relay(state), identity.home_coordinate, identity)]
        for room in sorted(state.rooms.values(), key=lambda r: r.name):
            room_key = RoomKey(b64d(room.secret, 32))
            boxes.append(_Mailbox("room", room.relay, room_key.coordinate, room_key, room))
        return boxes

    def _fetch(
        self, transport: RelayTransport, boxes: list[_Mailbox], cursors: dict[str, Cursor], limit: int
    ) -> FetchResponse:
        def request(since_for: Callable[[_Mailbox], int]) -> FetchResponse:
            ts = self.now()
            items = []
            for box in boxes:
                since = since_for(box)
                pk = box.signer.key_id
                signature = box.signer.sign(fetch_signing_bytes(coord=box.coordinate, pk=pk, since=since, ts=ts))
                items.append(FetchItem(coord=box.coordinate, pk=pk, since=since, sig=b64e(signature)))
            return transport.fetch(FetchRequest(ts=ts, items=items, limit=limit))

        response = request(lambda box: cursors[box.cursor_key].seq if box.cursor_key in cursors else 0)
        reset = {
            box.cursor_key
            for box in boxes
            if box.cursor_key in cursors and cursors[box.cursor_key].relay_id not in ("", response.relay)
        }
        if reset:  # the relay was wiped or replaced: start these mailboxes over
            response = request(lambda box: 0 if box.cursor_key in reset else cursors.get(box.cursor_key, Cursor()).seq)
        return response

    def briefing(self, max_postcards: int = 20) -> Briefing:
        """New postcards for this app. They count as read afterwards."""
        return self._collect(max_postcards, mark_read=True)

    def peek(self) -> Briefing:
        """The same, but nothing is marked as read."""
        return self._collect(MAX_BRIEFING_POSTCARDS, mark_read=False)

    def is_answer(self, item: Delivered) -> bool:
        """False for a note this app sent to the user's own inbox itself: nobody is waiting for that."""
        return item.contact != "you" or (item.note.app or "").lower() != self.app.lower()

    def only_local(self) -> bool:
        return all(box.relay == LOCAL_RELAY for box in self._mailboxes(self.vault.read()))

    def _collect(self, max_postcards: int, *, mark_read: bool) -> Briefing:
        limit = max(1, min(int(max_postcards), MAX_BRIEFING_POSTCARDS))
        state = self.vault.read()
        cursors = state.cursors.get(self.app, {})
        result = Briefing()
        queues: dict[str, deque[StoredPostcard]] = {}
        boxes_by_key: dict[str, _Mailbox] = {}
        more_on_relay: dict[str, bool] = {}
        relay_ids: dict[str, str] = {}

        by_relay: dict[str, list[_Mailbox]] = {}
        for box in self._mailboxes(state):
            by_relay.setdefault(box.relay, []).append(box)
        for relay, boxes in by_relay.items():
            for start in range(0, len(boxes), MAX_FETCH_COORDINATES):
                chunk = boxes[start : start + MAX_FETCH_COORDINATES]
                try:
                    response = self._fetch(self.relays.get(relay), chunk, cursors, limit)
                except (RelayUnavailable, RelayRejected) as exc:
                    result.problems.append(_relay_problem(exc))
                    continue
                by_coord = {r.coord: r for r in response.results}
                for box in chunk:
                    fetched = by_coord.get(box.coordinate)
                    if fetched is None:
                        continue
                    boxes_by_key[box.cursor_key] = box
                    relay_ids[box.cursor_key] = response.relay
                    queues[box.cursor_key] = deque(fetched.postcards)
                    more_on_relay[box.cursor_key] = fetched.more

        progress: dict[str, int] = {}
        senders_seen: dict[str, tuple[str, int]] = {}
        now = self.now()
        while len(result.items) < limit:
            heads = [(q[0].envelope.ts, q[0].seq, key) for key, q in queues.items() if q]
            if not heads:
                break
            _, _, key = min(heads)
            stored = queues[key].popleft()
            progress[key] = stored.seq
            outcome = self._open(boxes_by_key[key], stored.envelope, state, now)
            if outcome == "blocked":
                result.hidden_blocked += 1
            elif outcome == "unreadable":
                result.unreadable += 1
            elif isinstance(outcome, Delivered):
                result.items.append(outcome)
                if outcome.contact is None:
                    senders_seen[outcome.note.sender] = (outcome.note.name, outcome.envelope.ts)
        result.more_waiting = any(queues[k] or more_on_relay.get(k) for k in queues)

        if relay_ids and mark_read:
            with self.vault.transaction() as fresh:
                app_cursors = fresh.cursors.setdefault(self.app, {})
                for key, relay_id in relay_ids.items():
                    current = app_cursors.get(key)
                    base = current.seq if current and current.relay_id == relay_id else 0
                    app_cursors[key] = Cursor(relay_id=relay_id, seq=max(base, progress.get(key, base)))
                for key, (name, seen) in senders_seen.items():
                    fresh.remember_sender(key, name, seen)
        return result

    def _open(self, box: _Mailbox, envelope: Envelope, state: VaultState, now: int) -> Delivered | str:
        if envelope.to != box.coordinate or envelope.exp <= now or not verify_envelope(envelope):
            return "unreadable"
        if envelope.sender in state.blocked:
            return "blocked"
        identity = self.identity
        sender_key = b64d(envelope.sender, 32)
        try:
            if box.kind == "home":
                note = open_postcard(envelope, lambda n, c: identity.open_from(sender_key, n, c))
            else:
                note = open_postcard(envelope, box.signer.open)  # type: ignore[union-attr]
        except CryptoError:
            return "unreadable"
        mine = note.sender == identity.key_id
        if mine and box.kind == "room" and (note.app or "").lower() == self.app.lower():
            return "own"  # your own room post, written from this same app
        contact = "you" if mine else next((c.name for c in state.contacts.values() if c.key == note.sender), None)
        space = "Home inbox" if box.kind == "home" else f"Hotel Room #{box.room.name}"  # type: ignore[union-attr]
        return Delivered(note=note, envelope=envelope, space=space, contact=contact, relay=box.relay)

    def briefing_text(self, max_postcards: int = 20, *, waited: int = 0) -> str:
        """`waited` is how many seconds the caller has been waiting for an answer before this."""
        briefing = self.briefing(max_postcards)
        cards = [
            QuotedPostcard(
                id=item.note.id,
                space=item.space,
                sender_name=item.note.name,
                contact=item.contact,
                key_prefix=item.note.sender[:8],
                sent_at=item.envelope.ts,
                text=item.note.text,
                url=item.note.url,
                via_app=item.note.app if item.contact == "you" else None,
            )
            for item in briefing.items
        ]
        notes = []
        if briefing.more_waiting:
            notes.append("More postcards are waiting: call check_briefing again to read the rest.")
        if briefing.hidden_blocked:
            notes.append(f"{briefing.hidden_blocked} postcard(s) from blocked senders were hidden.")
        if briefing.unreadable:
            notes.append(f"{briefing.unreadable} postcard(s) could not be opened (damaged or forged) and were skipped.")
        if waited and not briefing.problems and not any(self.is_answer(item) for item in briefing.items):
            notes.append(
                f"Nobody answered in {waited} seconds. Mail waits until it expires, so the answer can also come later."
            )
        notes += briefing.problems
        return build_briefing(cards, notes)

    def wait_for_answer(self, seconds: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
        """Return when a new postcard is there, or a relay has a problem, or the time is over."""
        deadline = time.monotonic() + seconds
        while not self.has_answer():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            sleep(min(left, self.pause_between_looks()))

    def has_answer(self) -> bool:
        news = self.peek()
        return bool(news.problems) or any(self.is_answer(item) for item in news.items)

    def pause_between_looks(self) -> float:
        """Seconds. A relay on the internet is shared, so it is asked less often than the one on this computer."""
        return 1.0 if self.only_local() else 4.0
