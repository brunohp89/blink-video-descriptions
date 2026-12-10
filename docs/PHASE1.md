# Phase 1: pipeline and web app on the Pi

What runs where:

| Service | User | Does |
|---|---|---|
| `blink-gadget` | root | presents `usb.img` to the Sync Module (Phase 0b) |
| `blink-describer` | root, group `blink` | ingest (archive new clips) + worker (describe, decide, push) |
| `blink-web` | `blinkweb`, group `blink` | web app on `127.0.0.1:8080` |
| `cloudflared` | its own | Cloudflare Tunnel: publishes the web app, no open router port |

`blink-describer` needs root only to mount the image read-only. The web app, the only
part reachable from outside, runs unprivileged and can only write the data folder.

All commands run on the Pi from `/opt/blink-describer` unless stated otherwise.

## 1. Update the code

```bash
cd /opt/blink-describer && git pull && uv sync
```

## 2. Shared group and web user

```bash
sudo groupadd --system blink
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --gid blink blinkweb
sudo mkdir -p /mnt/ssd/blink-describer
sudo chgrp -R blink /mnt/ssd/blink-describer
sudo chmod -R g+rwX /mnt/ssd/blink-describer
sudo find /mnt/ssd/blink-describer -type d -exec chmod g+s {} +
```

The setgid bit keeps new files in the `blink` group; both services use `UMask=0002`, so
the SQLite database and its `-wal`/`-shm` files stay writable by both.

## 3. Configuration

Copy the PC's `config.yaml` (it has the tuned describers, cameras, household note and
`paid_tier_confirmed: true`), then check against `config.example.yaml`:

- `describers.lmstudio_pc.base_url` and `gpu_guard.url`: the gaming PC's LAN IP;
- `paths`: defaults (`/mnt/ssd/blink/usb.img`, `/mnt/ssd/blink-describer`) are right;
- `web.base_url`: `https://<your hostname>` once the domain exists; `web.vapid_subject`:
  `mailto:` one of your addresses.

`.env` on the Pi (root-readable only):

```bash
sudo .venv/bin/python -m blink_describer.web new-secrets     # prints two lines
sudo .venv/bin/python -m blink_describer.web hash-password   # asks the app password
```

Put those three `WEB_*` lines plus `GEMINI_API_KEY`, `LMSTUDIO_API_KEY` and
`GPU_AGENT_TOKEN` (same values as on the PC) in `/opt/blink-describer/.env`, then:

```bash
sudo chown root:root /opt/blink-describer/.env && sudo chmod 600 /opt/blink-describer/.env
```

The web app reads its own `web.env` with only the `WEB_*` lines and `GEMINI_API_KEY`
(for the natural-language search), and the clip archive must not be writable by it:
`sudo bash deploy/harden.sh` (with the services stopped) creates `web.env` and sets
the permissions.

Use a long random app password (a password manager can generate one): it is the
second lock after Cloudflare Access.

## 4. Gaming PC firewall

The Pi must reach LM Studio (port 1234) and the GPU agent (port 8765). In Windows
Defender Firewall add inbound rules for TCP 1234 and 8765 allowing only the Pi's IP
(give the Pi a DHCP reservation on the router so the IP never changes). Test from the Pi:

```bash
curl -s -H "Authorization: Bearer $LMSTUDIO_API_KEY" http://<pc-ip>:1234/v1/models | head -c 300
curl -s -H "Authorization: Bearer $GPU_AGENT_TOKEN" http://<pc-ip>:8765/status
```

Use the PC's **LAN** address (`ipconfig`: Ethernet or Wi-Fi adapter, e.g. `192.168.0.x`),
not the VPN adapter's: with NordVPN on the PC, `ipconfig` also lists NordLynx with an
address like `10.5.0.2`, which the Pi cannot reach (symptom: `GPU agent unavailable
(ConnectTimeout)` in the log, `curl` exit code 28). Verified on 2026-12-09: with the LAN
address, the agent and LM Studio answer the Pi, also with NordVPN connected on the PC.

When the PC is off, the chain starts from Gemini Flash-Lite automatically.

## 5. Services

```bash
sudo cp deploy/systemd/blink-describer.service deploy/systemd/blink-web.service \
  deploy/systemd/blink-watchdog.service deploy/systemd/blink-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now blink-describer blink-web blink-watchdog.timer
```

Both services restart after any exit. They also depend on the SSD mount, so systemd
stops them (and the gadget) if the disk drops out; `blink-watchdog.timer` starts the
gadget, the pipeline and the web app again within 15 seconds if any is stopped, which also
remounts the SSD once it is back. If they are not back about 30 s after the stop it pushes
"Sistema fermo: serve un intervento" with what to do (reconnect the SSD, power-cycle
the Pi); once all runs again it pushes "Sistema ripristinato" (since when, for how long,
whether the SSD had dropped out; clips recorded meanwhile are lost). It keeps a copy of the push
subscriptions in `/var/lib/blink-watchdog` to warn while the database is unreachable. The gaming PC being off or unreachable never stops
anything: the chain just starts from Gemini.

Day-to-day operation (status, stop, start, logs) is in `docs/OPERATIONS.md`. For
maintenance, stop the timer first or it undoes your stop within 15 seconds:

```bash
sudo systemctl stop blink-watchdog.timer
```

Stop the Phase 0b monitor first if it is still running (`sudo pkill -f blink_describer.ingest.watch`).

Logs:

```bash
journalctl -u blink-describer -f
journalctl -u blink-web -f
```

Check the app locally before publishing it: `curl -s http://127.0.0.1:8080/healthz`.
At first start, clips already on the drive older than 24 h are archived but not
described (no cost, no notifications).

## 6. Cloudflare Tunnel + Access

Done once the domain is on Cloudflare; detailed steps to follow. Outline:

1. Zero Trust dashboard, Networks > Tunnels: create a tunnel, install `cloudflared` on the
   Pi with the command it shows, add a public hostname (e.g. `blink.<domain>`) pointing
   to `http://127.0.0.1:8080`.
2. Zero Trust > Access > Applications: self-hosted application for that hostname, policy
   "Allow" for your two email addresses, login method one-time PIN, session ~1 month.
3. Set `web.base_url` to `https://blink.<domain>` and restart both services.

## 7. Phones

Open `https://blink.<domain>` in Chrome, log in to Cloudflare (email code) and to the
app (password), then Chrome menu > **Add to home screen** (or "Install app"). Open the
app from the new icon and tap the bell to enable notifications; "Invia notifica di
prova" at the bottom checks delivery.

Verified on 2026-12-09: push notifications arrive on both phones with the clip image,
also through Cloudflare Access.

## 8. Diagnostics tab and Gemini credit

The app's **Diagnostica** tab shows clips per model (today, 7 days, this month, all
time) with their cost, the queue (pending, failed jobs, last error), the last clip
received, notifications sent and how many phones have push enabled.

Google exposes the Gemini API prepay balance only in AI Studio > Billing, with no API
to read it. After each top-up, type the balance shown there into the tab: the app
subtracts the estimated spend since then. A push alert goes out once when the estimate
drops below `cloud.low_balance_alert_usd` (default $1; a new entry re-arms it), and at
most once a day when Gemini refuses requests for exhausted credit (HTTP 402). The spend
is estimated from token counts, so re-enter the real balance now and then.
