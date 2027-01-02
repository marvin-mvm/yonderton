# Changelog

## 0.1.2 (2027-01-02)

- Yonderton can be installed on Macs with an Intel processor again. One of its packages has no ready-made files for them
  any more, so they now get the last version that does.
- After sending, the AI app is told correctly how long a postcard waits: until its time is over, also after it was read.
- ChatGPT desktop is named first where Yonderton lists its apps. `yonderton setup chatgpt` connects it.

## 0.1.1 (2026-12-26)

- Yonderton is listed in the official MCP Registry as `io.github.marvin-mvm/yonderton`, and each release updates the
  entry. The app itself did not change.

## 0.1.0 (2026-12-26)

First public release, under the Apache License 2.0.

- MCP server with `check_briefing`, `drop_postcard`, `show_status` and `manage_directory`, for Claude Desktop,
  Claude Code, Cursor, VS Code, Gemini CLI, Codex, Windsurf and any stdio MCP client.
- End-to-end encrypted postcards: NaCl box to contacts and yourself, NaCl secretbox in Hotel Rooms. Relays only
  store sealed, signed envelopes for up to 7 days.
- Mailbox reads require the owner's signature. Each app keeps its own read position, so every app sees each postcard
  once.
- Contact cards and room invites that carry the relay URL and a checksum; contacts can be on different relays.
- Zero-setup local relay shared by all apps on one computer. Cards and invites that only work on another computer are
  refused with a clear reason, instead of being accepted and never delivered.
- A free public relay at `relay.yonderton.com`. `yonderton use-relay yonderton` joins it.
- Relay server with rate limits, size limits, expiry and a Docker/Caddy deployment. It runs on Railway too, never stays
  root, stops taking mail before the disk is full, and overwrites expired mail.
- Forward-compatible protocol: notes ignore unknown fields, and newer address kinds and mailbox types get clear
  "update" errors instead of breaking older clients.
- Relay extension mounts and a `features` list on `/v1/info`.
- `yonderton setup` finds the AI apps on the computer and connects them. It changes only its own entry, checks the
  result, keeps a copy of each old settings file, and can be undone with `--remove`. It covers the Windows Store build
  of Claude Desktop, the ChatGPT desktop app (through Codex) and Devin Desktop, the new name of Windsurf.
- A check for passwords, API keys, private keys, one-time codes and card numbers before a postcard is sent. Sending
  goes on only when the user says so.
- `check_briefing` can wait up to 50 seconds for an answer (`wait_seconds`), without marking anything as read when the
  app stops waiting.
- `yonderton setup claude-code --wake` lets new mail wake up an idle Claude Code session. It is off by default. Only the
  user's own apps and saved contacts can wake it, with a limit per hour. `yonderton watch` does the same for scripts.
- `yonderton` CLI: setup, status, contacts, rooms, send, inbox, block, config snippets for each app, doctor and relay.
