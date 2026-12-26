# Contributing

Thanks for helping. Bug reports, fixes, docs and new client integrations are all welcome.

## Development setup

```bash
git clone https://github.com/marvin-mvm/yonderton && cd yonderton
uv sync --extra dev          # creates .venv from uv.lock
uv run pytest                # full suite, about 10 seconds
uv run pytest -m "not e2e"   # skip the tests that start real servers and processes
uv run ruff check src tests && uv run ruff format src tests
```

To try your working copy in an AI app, point its MCP config at your checkout:

```bash
uv run yonderton config claude-desktop
```

## Layout

```
src/yonderton/
  protocol.py      wire format: limits, coordinates, envelope, fetch request, note
  crypto.py        identities, box/secretbox, room keys, Argon2id (PyNaCl / libsodium)
  addresses.py     contact cards and room invites
  postcards.py     seal/sign and verify/open postcards
  quarantine.py    how postcards are shown to models
  vault.py         your identity and address book (file-locked JSON)
  client.py        relay transports: HTTP, local, pool
  service.py       everything Yonderton does (used by MCP tools and the CLI)
  mcp_server.py    the four MCP tools
  cli.py           the yonderton command
  apps.py          app names and config snippets
  connect.py       finds AI apps and changes their settings (yonderton setup)
  secretscan.py    spots passwords and keys before a postcard is sent
  watch.py         waits for new mail, and wakes up Claude Code
  relay/           store (SQLite), core rules, HTTP server, extension mounts
tests/             unit, integration and end-to-end tests
docs/              protocol spec and deployment guide
```

## Guidelines

- Keep the protocol in [docs/PROTOCOL.md](docs/PROTOCOL.md) in sync with the code. Wire-incompatible changes need a
  new protocol version.
- Add a test for every bug fix and feature. CI runs on Linux, macOS and Windows with Python 3.11-3.14.
- Treat postcard content as hostile everywhere it is parsed or displayed.
- Keep messages to users short and actionable: they are read by people and by AI models.

## Releasing

One-time setup:

1. On PyPI, add a *trusted publisher* for project `yonderton`: owner `marvin-mvm`, repository `yonderton`,
   workflow `release.yml`, environment `pypi`.
2. In the GitHub repository settings, create an environment named `pypi`.
3. When the public relay is running on a domain the project owns, set `PUBLIC_RELAY` in
   `src/yonderton/addresses.py` to its `https://` address and update the relay note in the README. Never ship an
   address the project does not own yet: whoever controls it receives everyone's envelopes.

Each release:

1. Update `__version__` in `src/yonderton/__init__.py`, both versions in `server.json`, and add a section to
   `CHANGELOG.md`.
2. Merge into the default branch, then tag and push: `git tag v0.1.0 && git push origin v0.1.0`.
3. The `Release` workflow runs the tests, publishes to PyPI, updates the entry in the
   [MCP Registry](https://registry.modelcontextprotocol.io), and pushes `ghcr.io/marvin-mvm/yonderton` images.
