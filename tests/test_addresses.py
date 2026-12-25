import pytest

from yonderton.addresses import (
    LOCAL_RELAY,
    AddressError,
    ContactCard,
    RoomInvite,
    normalize_relay_url,
    parse_address,
    parse_card,
    parse_invite,
)
from yonderton.crypto import Identity, new_room_secret


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("local", LOCAL_RELAY),
        (" LOCAL ", LOCAL_RELAY),
        ("https://Relay.Example.com/", "https://relay.example.com"),
        ("https://relay.example.com:8443/ts/", "https://relay.example.com:8443/ts"),
        ("http://127.0.0.1:8787", "http://127.0.0.1:8787"),
        ("http://[::1]:8787", "http://[::1]:8787"),
    ],
)
def test_normalize_relay_url(raw, expected):
    assert normalize_relay_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "relay.example.com", "ftp://x", "https://", "https://u:p@x.com", "https://x.com/?a=1", "https://x.com:99999"],
)
def test_normalize_relay_url_rejects(raw):
    with pytest.raises(AddressError):
        normalize_relay_url(raw)


@pytest.mark.parametrize(
    "relay",
    [
        LOCAL_RELAY,
        "https://relay.example.com",
        "https://relay.example.com/sub/path",
        "http://192.168.1.5:8787",
        "http://[::1]:8787",
    ],
)
def test_card_roundtrip(relay):
    who = Identity.generate()
    card = ContactCard("Ana María O'Neil", who.public_key, relay)
    text = card.format()
    assert text.startswith("yonderton+http://" if relay.startswith("http://") else "yonderton://")
    parsed = parse_card(text)
    assert parsed == card and parsed.fingerprint == who.fingerprint


def test_card_found_inside_chat_text():
    card = ContactCard("Sarah", Identity.generate().public_key, "https://relay.example.com")
    for wrapper in ("Here's my card: {}. Thanks!", "`{}`", "<{}>", "\n\n{}\n", '"{}"', "**{}**"):
        assert parse_card(wrapper.format(card.format())) == card


def test_invite_roundtrip_and_kind_checks():
    invite = RoomInvite("project-atlas", new_room_secret(), "https://relay.example.com")
    text = invite.format()
    assert "/r/" in text
    assert parse_invite(text) == invite
    with pytest.raises(AddressError):
        parse_card(text)
    card = ContactCard("Bob", Identity.generate().public_key, LOCAL_RELAY).format()
    with pytest.raises(AddressError):
        parse_invite(card)


def test_damaged_addresses_are_rejected():
    card = ContactCard("Bob", Identity.generate().public_key, "https://relay.example.com").format()
    code = card[-47:]
    flipped = card[:-47] + code[:10] + ("A" if code[10] != "A" else "B") + code[11:]
    for bad in (flipped, card[:-1], card + "x", card.replace("/k/", "/x/"), "no address here"):
        with pytest.raises(AddressError):
            parse_address(bad)
    zero_key = ContactCard("Zero", bytes(32), "local").format()
    with pytest.raises(AddressError):
        parse_card(zero_key)


def test_newer_or_damaged_addresses_get_helpful_errors():
    card = ContactCard("Bob", Identity.generate().public_key, "https://relay.example.com").format()
    with pytest.raises(AddressError, match="damaged or cut off"):
        parse_address(card[:-5])
    for newer in (
        "yonderton://onyexpoxy.com",
        "yonderton://Shop@relay.example.com/d/abc",
        "yonderton+tor://x@y/k/z",
    ):
        with pytest.raises(AddressError, match="newer kind"):
            parse_address(newer)
    with pytest.raises(AddressError, match="No Yonderton address"):
        parse_address("hello there")
