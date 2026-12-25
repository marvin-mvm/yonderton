"""Spot passwords, API keys and similar secrets before a postcard is sent.

Encryption protects a postcard on its way. It does not protect a secret from the person who
receives it, or from the AI apps that read the text on both sides. So sending stops when the
text looks like it holds one, and goes on only if the user says so. This is a safety net for
common mistakes, not a guarantee: a secret in an unusual shape is not recognized.
"""

from __future__ import annotations

import re

# Kinds of secrets with a shape of their own. The label completes "It looks like it contains ...".
_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern))
    for label, pattern in (
        ("a private key", r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----"),
        ("an Anthropic API key", r"\bsk-ant-[\w-]{20,}"),
        ("an OpenAI API key", r"\bsk-(?:proj|svcacct|admin)-[\w-]{20,}|\bsk-[A-Za-z0-9]{32,}"),
        ("an OpenRouter API key", r"\bsk-or-[\w-]{20,}"),
        ("a GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_\w{30,}"),
        ("a GitLab token", r"\bglpat-[\w-]{20,}"),
        ("an AWS access key", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
        ("a Google API key", r"\bAIza[\w-]{35}"),
        ("a Google client secret", r"\bGOCSPX-[\w-]{20,}"),
        ("a Stripe key", r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|\bwhsec_[A-Za-z0-9+/]{24,}"),
        ("a Slack token", r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}|\bhooks\.slack\.com/services/T\w+/B\w+/\w+"),
        ("a Discord webhook", r"\bdiscord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}"),
        ("a Telegram bot token", r"\b\d{8,10}:AA[\w-]{33}(?![\w-])"),
        ("an npm token", r"\bnpm_[A-Za-z0-9]{36}\b"),
        ("a PyPI token", r"\bpypi-AgE[\w-]{40,}"),
        ("a Hugging Face token", r"\bhf_[A-Za-z0-9]{30,}"),
        ("a SendGrid API key", r"\bSG\.[\w-]{16,}\.[\w-]{16,}"),
        ("a login token", r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"),
        ("a password inside a link", r"\b[a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^\s:/@]{0,100}:[^\s/@]{3,200}@"),
    )
)

# "password: hunter2", "DB_PASSWORD=hunter2", "the password is hunter2"
_LABELED = re.compile(
    r"(?<![A-Za-z])(?P<word>"
    r"pass(?:word|wd|phrase|code)s?|pwd|contraseña|passwort|senha|mot de passe|"
    r"(?:client|app|webhook|shared)[ _-]?secret|secret(?:[ _-]?(?:access)?[ _-]?key)?|"
    r"(?:api|access|private|encryption)[ _-]?key|(?:access|auth|api|bearer|refresh)[ _-]?token|token)"
    r"[\"'`*]{0,3}[ \t]{0,3}(?P<sep>is now|is|was|=>|->|:=|=|:)[ \t\"'`*]{0,6}\n?[ \t\"'`*]{0,6}"
    r"(?P<value>[^\s\"'`,;]{4,300})",
    re.IGNORECASE,
)
_PASSWORD_WORDS = ("pass", "pwd", "contraseña", "senha", "mot de passe")
_NOT_A_VALUE = re.compile(
    r"^(?:[$<{\[%(]|\*{3}|x{3}|\.{3}|https?://|your[-_]|my[-_]|process\.env|os\.environ)"
    r"|example|placeholder|redacted|changeme|undefined",
    re.IGNORECASE,
)
_ORDINARY_WORDS = re.compile(
    r"^(?:required|optional|chang(?:ed|ing)|reset(?:ting)?|expir(?:ed|ing)|missing|needed|hidden|protected|updated|"
    r"unchanged|(?:in)?correct|invalid|different|unknown|secure|encrypted|disabled|enabled|attached|separate(?:ly)?|"
    r"tomorrow|tonight|somewhere|nothing|something|everything|working|available|included|necessary)$",
    re.IGNORECASE,
)

# One-time codes are what scammers ask people to pass on.
_ONE_TIME_CODE = re.compile(
    r"\b(?:(?:verification|security|one[- ]?time|login|sign[- ]?in|authenticat(?:ion|or)|2fa|mfa|sms)"
    r"[ -]?(?:pass)?codes?"
    r"|otp(?: code)?|pin(?: code| number)?)\b[ \t]{0,3}(?:is|was|:|=)[ \t]{0,3}\d(?:[ -]?\d){3,7}(?![\w-])",
    re.IGNORECASE,
)

_CARD_NUMBER = re.compile(r"(?<![\w.-])\d(?:[ -]?\d){12,18}(?![\w-]|\.\d)")
_CARD_ISSUER = re.compile(
    r"^(?:4\d{12}(?:\d{3}){0,2}|5[1-5]\d{14}|2[2-7]\d{14}|3[47]\d{13}|6(?:011|5\d\d)\d{12}|35\d{14})$"
)


def _is_card_number(text: str) -> bool:
    digits = [int(ch) for ch in text if ch.isdigit()]
    if len(set(digits)) == 1 or not _CARD_ISSUER.match("".join(map(str, digits))):
        return False
    doubled = [d * 2 - 9 if d > 4 else d * 2 for d in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


def _is_labeled_secret(word: str, sep: str, value: str) -> bool:
    value = value.strip().rstrip(".!?)]}>*")
    if _NOT_A_VALUE.search(value) or _ORDINARY_WORDS.match(value):
        return False
    digit = any(ch.isdigit() for ch in value)
    letter = any(ch.isalpha() for ch in value)
    if not word.lower().startswith(_PASSWORD_WORDS):
        # Keys and tokens are long and mixed. "Token: 12 left" and "the secret is patience" are neither.
        return len(value) >= 12 and digit and letter
    if len(value) >= 6 and digit:
        return True
    symbol = any(not ch.isalnum() and ch not in "-_./'’" for ch in value)
    if len(value) >= 6 and symbol and letter:
        return True
    # A plain word counts only after ":" or "=", because "the password is somewhere" is just a sentence.
    return sep in {":", "=", ":=", "=>", "->"} and len(value) >= 8


def find_secrets(text: str) -> list[str]:
    """Describe what in `text` looks like a secret, for example ["an OpenAI API key"]. Never returns the secret."""
    found: list[str] = []
    spans: list[tuple[int, int]] = []

    def add(label: str, span: tuple[int, int]) -> None:
        spans.append(span)
        if label not in found:
            found.append(label)

    for label, pattern in _SHAPES:
        for match in pattern.finditer(text):
            add(label, match.span())
    for match in _LABELED.finditer(text):
        start, end = match.span("value")
        if any(start < b and a < end for a, b in spans):
            continue  # already described by its own shape
        word = match["word"]
        if _is_labeled_secret(word, match["sep"].lower(), match["value"]):
            password = word.lower().startswith(_PASSWORD_WORDS)
            add("a password" if password else "a secret key or token", (start, end))
    for match in _ONE_TIME_CODE.finditer(text):
        add("a PIN or one-time code", match.span())
    for match in _CARD_NUMBER.finditer(text):
        if _is_card_number(match.group()):
            add("a payment card number", match.span())
    return found


def join_words(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"
