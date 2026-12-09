# Operating the Pi

## What runs

| Unit | What it does | If it stops |
|---|---|---|
| `mnt-ssd.mount` | the Samsung T7 SSD at `/mnt/ssd` (gadget image, archive, database) | systemd stops the three services below with it |
| `blink-gadget.service` | presents `/mnt/ssd/blink/usb.img` to the Sync Module as its USB drive | the Sync Module has no drive: **clips are lost** |
| `blink-describer.service` | ingest (copies new clips to the archive) + worker (describes, decides, pushes) | clips stay on the drive, described when it restarts (if < 24 h old); no notifications meanwhile |
| `blink-web.service` | the web app on `127.0.0.1:8080` | the app shows a Cloudflare error; everything else keeps working |
| `cloudflared.service` | Cloudflare Tunnel: publishes the app at `https://blink.casabk.stream` | the app is unreachable from outside; everything else keeps working |
| `blink-watchdog.timer` | every 15 s restarts gadget, describer and web app if stopped; pushes "Sistema fermo" (with instructions) after ~30 s and "Sistema ripristinato" | no self-healing |

Presence (optional, `presence:` in `config.yaml`): a thread of `blink-describer` scans
the home Wi-Fi every minute (ARP) for the family phones. In `observe` mode it only
records; the Diagnostica tab shows who is home, the last 24 h of stays and what the
`active` mode would have saved. In `active` mode, with someone home, clips showing only
people inside stop before Hydrogen; with nobody home, people inside always notify. If
the scans stop (no data around a clip), the pipeline behaves as without presence.

On the gaming PC (optional): LM Studio server and the GPU agent. When the PC is off or
busy the chain starts from Gemini; nothing on the Pi stops.

## Check

```bash
blinkctl status
```

Every line should say `active`. Logs: `blinkctl logs` (Ctrl+C to quit), or one unit:
`journalctl -u blink-describer -n 50 --no-pager`. The web app's **Diagnostica** tab shows
the last clip received, the queue and failed jobs.

## Pause the AI descriptions

Diagnostica tab > **Analisi AI**: pause every camera or single cameras. Clips keep being
recorded and archived but are stored as "not analysed" (no cost, no notifications); a
banner on both tabs says what is paused. A clip's page has **Analizza ora** to describe
it anyway (ignores pause and throttle) and **Scarica video** to download the MP4.

## Feedback on descriptions

Each described clip has **👍 Giusta / 👎 Sbagliata**. "Sbagliata" opens a form prefilled
with what the model reported (people outside and inside, animals, vehicle, package,
suspicious behaviour) plus a free note: correct only what is wrong. Ratings are kept per
description, so a re-analysed clip can be rated again. The Diagnostica tab shows the
share of correct descriptions per model and the latest wrong ones, and
**Scarica tutte le valutazioni (CSV)** exports them in the Phase 0a labels format
(`clip` relative to the archive, plus verdict, model, model summary and note), ready
for `evaluation.load_labels` and future prompt or model comparisons.

## Stop and start

```bash
sudo blinkctl stop      # watchdog first, then web app, describer, gadget
sudo blinkctl start     # gadget (mounts the SSD), describer, web app, then watchdog
sudo blinkctl restart
```

While stopped the Sync Module has no drive, so keep it short. To change one service
only, stop the watchdog first (`sudo systemctl stop blink-watchdog.timer`) or it starts
the service again within 15 s; `sudo blinkctl start` turns it back on. `cloudflared`
is left alone by `blinkctl`: `sudo systemctl restart cloudflared` if needed.

All units are enabled and start at boot. To keep one off across reboots:
`sudo systemctl disable --now <unit>` (and `enable --now` to undo).

## Install or update

```bash
cd /opt/blink-describer && git pull && uv sync
sudo cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
sudo install -m 755 deploy/blinkctl /usr/local/bin/blinkctl
sudo systemctl daemon-reload
sudo systemctl enable blink-gadget blink-describer blink-web blink-watchdog.timer
sudo blinkctl restart
```
