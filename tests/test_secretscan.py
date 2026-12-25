import pytest

from yonderton.protocol import b64e
from yonderton.secretscan import find_secrets
from yonderton.service import SecretFound

A = "Ab3dEf6hIj9kLm2nOp5q"  # filler; made-up keys are put together here so no real-looking key is in the repository


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("sk-" + "ant-api03-" + A * 3, "an Anthropic API key"),
        ("use sk-" + "proj-" + A * 2 + " please", "an OpenAI API key"),
        ("sk-" + A * 2 + A[:8], "an OpenAI API key"),
        ("sk-" + "or-v1-" + A * 3, "an OpenRouter API key"),
        ("gh" + "p_" + A * 2, "a GitHub token"),
        ("github" + "_pat_" + A * 3, "a GitHub token"),
        ("glp" + "at-" + A, "a GitLab token"),
        ("AK" + "IA" + "ABCDEFGH23456789", "an AWS access key"),
        ("AI" + "za" + (A * 2)[:35], "a Google API key"),
        ("sk" + "_live_" + A, "a Stripe key"),
        ("xo" + "xb-" + "123456789012-" + A, "a Slack token"),
        ("12345678" + "9:AA" + (A * 2)[:33], "a Telegram bot token"),
        ("np" + "m_" + (A * 2)[:36], "an npm token"),
        ("h" + "f_" + A * 2, "a Hugging Face token"),
        ("ey" + "J" + A + ".ey" + "J" + A + "." + A, "a login token"),
        ("-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc", "a private key"),
        ("-----BEGIN " + "PRIVATE KEY-----", "a private key"),
        ("postgres://app:s3cret@db.example.com/prod", "a password inside a link"),
        ("the wifi password is hunter2!", "a password"),
        ("Password: hunter2", "a password"),
        ("password:\nhunter2", "a password"),
        ("DB_PASSWORD=correcthorse", "a password"),
        ('"password": "tr0ub4dor"', "a password"),
        ("**Password:** `tr0ub4dor`", "a password"),
        ("Contraseña: girasol88", "a password"),
        ("MY_API_KEY=" + A, "a secret key or token"),
        ("client secret: " + A, "a secret key or token"),
        ("https://example.com/join?access_token=" + A, "a secret key or token"),
        ("your verification code is 482 913", "a PIN or one-time code"),
        ("OTP: 482913", "a PIN or one-time code"),
        ("my card is 4111 1111 1111 1111.", "a payment card number"),
        ("5555-5555-5555-4444", "a payment card number"),
    ],
)
def test_secrets_are_noticed(text, kind):
    assert find_secrets(text) == [kind]


@pytest.mark.parametrize(
    "text",
    [
        "Dinner at 7? I found a place with 2 for 1 pizza after 8.",
        "The password is on the fridge",
        "I forgot my password, can you reset it?",
        "Password: required",
        "password: <your password>",
        "Set PASSWORD=$DB_PASSWORD in the .env file",
        "api_key = os.environ['API_KEY']",
        "The secret is patience. The key: practice.",
        "Token: 12 left in the budget",
        "The API key rotation is done, see https://example.com/runbook",
        "secret-santa list: Anna, Bob, Carla, Dmitri12345678",
        "Order 4111 1111 1111 1112 has shipped",  # fails the card checksum
        "Tracking number 00340434161094042557",
        "Call me at +49 170 1234567 or 0170 1234567",
        "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
        "id 4b0e1f4c-7e1a-4b8b-9a0e-2a6f3f1d9c11",
        "Flight UA 1234 lands at 18:45, booking code is on the ticket",
        "The door code changed, ask Bob",
        "pin the notes from today",
        "https://user@example.com/path and http://localhost:8080/a@b",
        "sk-learn and task-force are fine",
        "yonderton://Robin@relay.example.com:8443/k/" + "A" * 47,
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert find_secrets(text) == []


def test_each_kind_is_named_once_and_the_secret_never_repeated():
    key = "sk-" + "proj-" + A * 2
    text = f"API_KEY={key} and again {key}, password: hunter22"
    assert find_secrets(text) == ["an OpenAI API key", "a password"]


def test_long_text_is_quick():
    import time

    started = time.perf_counter()
    for text in ("password " * 300, "1" * 3000, "1 " * 1500, "token:" * 500, "a://" * 700, "eyJ" + "a" * 3000):
        find_secrets(text)
    assert time.perf_counter() - started < 1


def test_sending_stops_until_the_user_agrees(person):
    alice, bob = person("Alice"), person("Bob")
    alice.add_contact(bob.card())
    bob.add_contact(alice.card())
    with pytest.raises(SecretFound) as caught:
        alice.send("Bob", "the wifi password is hunter2!")
    assert caught.value.kinds == ["a password"]
    assert "Not sent" in str(caught.value) and "hunter2" not in str(caught.value)
    assert "No new postcards" in bob.briefing_text()

    with pytest.raises(SecretFound, match="a secret key or token"):
        alice.send("Bob", "Join here", link="https://example.com/join?access_token=" + A)

    alice.send("Bob", "the wifi password is hunter2!", allow_secrets=True)
    assert "the wifi password is hunter2!" in bob.briefing_text()


def test_the_own_key_is_never_sent(person):
    alice = person("Alice")
    seed = b64e(alice.identity.seed)
    for text in (f"backup {seed}", seed.replace("-", "+").replace("_", "/")):
        with pytest.raises(SecretFound, match="your own Yonderton key"):
            alice.send("self", text, allow_secrets=True)
