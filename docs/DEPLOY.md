# Running a Yonderton relay

A relay is what lets people on different computers exchange postcards. It stores encrypted envelopes until they expire (at most 7 days) and cannot read them. One small relay
comfortably serves a family, a team or a community.

You do **not** need a relay to connect apps on a single computer: they share the built-in `local` relay.

- [Option A: Docker with automatic HTTPS (recommended)](#option-a-docker-with-automatic-https)
- [Option B: Python behind your own reverse proxy](#option-b-python-behind-your-own-reverse-proxy)
- [Option C: Railway](#option-c-railway)
- [Operating the relay](#operating-the-relay)
- [Settings reference](#settings-reference)

## Option A: Docker with automatic HTTPS

You need a server with Docker (any small VPS works), ports 80 and 443 open, and a domain name.

1. Point a DNS record (for example `relay.example.com`) at the server's IP address.
2. On the server:

   ```bash
   git clone https://github.com/marvin-mvm/yonderton && cd yonderton
   cp .env.example .env
   ```

   Edit `.env`: set `YONDERTON_DOMAIN=relay.example.com`.
   Keep `YONDERTON_TRUST_PROXY=1`.

3. Start it:

   ```bash
   docker compose --profile https up -d --build
   ```

   Caddy obtains a Let's Encrypt certificate on the first request. Check `https://relay.example.com/health`.

4. Tell everyone to run `yonderton use-relay https://relay.example.com` (or add
   `"env": {"YONDERTON_RELAY": "https://relay.example.com"}` to their MCP config) and to share their new card.

Without the `https` profile, `docker compose up -d` starts only the relay on `127.0.0.1:8787`, which is useful
for testing or when another proxy terminates TLS.

## Option B: Python behind your own reverse proxy

```bash
uv tool install yonderton
yonderton relay --host 127.0.0.1 --port 8787 --db /var/lib/yonderton/relay.db --trust-proxy
```

Put any HTTPS reverse proxy in front of `127.0.0.1:8787`. Pass `--trust-proxy` only when a proxy you control sets
`X-Forwarded-For`, so per-IP rate limits see real client addresses.

Example nginx server block:

```nginx
server {
    listen 443 ssl;
    server_name relay.example.com;
    # ssl_certificate ... / ssl_certificate_key ...
    client_max_body_size 64k;
    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Example systemd unit (`/etc/systemd/system/yonderton.service`):

```ini
[Unit]
Description=Yonderton relay
After=network-online.target

[Service]
User=yonderton
ExecStart=/usr/local/bin/yonderton relay --host 127.0.0.1 --port 8787 --db /var/lib/yonderton/relay.db --trust-proxy
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/yonderton

[Install]
WantedBy=multi-user.target
```

## Option C: Railway

[Railway](https://railway.com) builds and runs the Dockerfile for you, with HTTPS.

1. Create a service from this repository (or your fork).
2. Add a volume to the service with the mount path `/data`.
3. Set these variables:

   ```
   RAILWAY_RUN_UID=0
   YONDERTON_TRUST_PROXY=1
   YONDERTON_IP_HEADER=X-Real-IP
   ```

   Railway mounts volumes as root. The relay starts as root, takes over `/data` and then continues as an ordinary user.
   Railway gives the visitor's address in `X-Real-IP`; without that setting all visitors could share one rate limit.
4. In the settings, set the health check path to `/health` and keep one replica.
5. Generate a domain, or add your own. If your DNS is at Cloudflare, set the record to "DNS only", so that the relay
   sees the addresses of visitors and not those of Cloudflare.

## Operating the relay

- **Data**: one SQLite file (`/data/relay.db` in Docker, in the `relay-data` volume) holding encrypted envelopes,
  deleted once they expire. Losing it only costs people their unread postcards.
- **Upgrades**: `git pull && docker compose --profile https up -d --build`. Clients notice a wiped or replaced
  database (its instance id changes) and start reading from the beginning again.
- **Logs**: the relay logs startup and errors only. `--log-requests` adds one line per request.
- **Limits** (per relay process): 60 postcards per minute and 3,000 per day per IP, 30 per minute per sender key, 120 fetches per
  minute per IP, 1,000 waiting postcards per mailbox, 32 KiB per request. Run one relay process per database.
- **Full disk**: new postcards are refused (`507 relay_full`) while less than 32 MB is free. Reading keeps working.
- **Clock**: keep the server's time synced (NTP); postcards more than 5 minutes off the relay's clock are refused.

## Settings reference

| Setting | Flag | Default | Meaning |
| --- | --- | --- | --- |
| `YONDERTON_HOST` | `--host` | `127.0.0.1` (`0.0.0.0` in Docker) | Address to listen on |
| `YONDERTON_PORT` | `--port` | `$PORT`, else `8787` | Port to listen on |
| `YONDERTON_DB` | `--db` | `~/.yonderton/relay.db` (`/data/relay.db` in Docker) | SQLite database |
| `YONDERTON_TRUST_PROXY` | `--trust-proxy` | off | Use the visitor address from your proxy for rate limits |
| `YONDERTON_IP_HEADER` | | `X-Forwarded-For` | The header with that address. The last address in it counts |
| `YONDERTON_RUN_AS` | | off (`10001` in Docker) | Started as root, the relay continues as this user id |
| | `--log-requests` | off | One redacted log line per request |
