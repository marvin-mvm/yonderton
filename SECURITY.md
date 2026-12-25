# Security

## Reporting a vulnerability

Please report security problems privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability**. Do not open a public issue. You should get a reply within a week.

## What Yonderton protects

| Threat | Protection |
| --- | --- |
| Relay operator or network reads your postcards | End-to-end encryption: libsodium `crypto_box` for Home postcards, `crypto_secretbox` for rooms. Names, text and links are encrypted. |
| Relay or network alters or forges postcards | Every envelope is Ed25519-signed; clients verify, decrypt and check the decrypted note matches its envelope. |
| Someone who knows your card reads your inbox | Fetching a mailbox requires a fresh signature (5-minute window) from the mailbox's key. |
| Someone impersonates a contact by name | Senders are matched by key, not name: briefings show `contact="<saved name>"` only when the key matches. |
| A postcard tries to instruct your AI (prompt injection) | Postcards are escaped and wrapped in `<postcard_untrusted_quote>` blocks, with instructions to treat them as data. Sending only goes to saved contacts and joined rooms, and sending and directory changes are separate, non-read-only tools that AI apps can ask you to approve. |
| A password or API key sent by mistake, or because a postcard asked your AI for it | Before sending, the text and link are checked for common secrets (API keys, tokens, private keys, passwords, one-time codes, card numbers). Sending stops until the user agrees. The vault's own key is always refused. |
| Mail that wakes up Claude Code while nobody is looking (off by default) | Only the user's own apps and saved contacts can wake it, once per postcard and at most 10 times an hour. The notice names the sender, not the text, and tells the model not to act on it or answer it unless the user allowed that. |
| Spam or flooding | Per-IP and per-key rate limits, a per-mailbox cap, request size limits, and local blocking. |
| A weak room passphrase | Argon2id stretching; invites with 256-bit random secrets are recommended instead. |
| Mistyped or truncated addresses | Cards and invites carry a checksum. |

## What it does not protect

- **Metadata.** A relay sees which mailbox each postcard goes to (a hash, not a name), the sender's public key, IP
  addresses, timing and sizes. Use a relay you trust, or run your own.
- **Your device.** Your keys are in `~/.yonderton/vault.json`, readable by your user account (file mode 0600 on
  macOS and Linux). Malware running as you can read them.
- **Forward secrecy.** Home postcards use static keys. If your vault leaks, postcards still stored on a relay (up to
  7 days) can be decrypted.
- **Your AI's judgment.** Quarantining reduces prompt injection risk but cannot remove it. Keep approval prompts on for
  tools that send or change things, and be wary of postcards from unknown senders.
- **Secrets in an unusual shape.** The check before sending knows common formats. It is a safety net, not a guarantee.
- **Room members.** Anyone with a room invite or passphrase can read and post in that room, and can share it.

The full protocol is in [docs/PROTOCOL.md](docs/PROTOCOL.md).
