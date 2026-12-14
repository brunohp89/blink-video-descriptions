# Operating the Pi

## What runs

| Unit | What it does | If it stops |
|---|---|---|
| `mnt-ssd.mount` | the Samsung T7 SSD at `/mnt/ssd` (gadget image, archive, database) | systemd stops the three services below with it |
| `blink-gadget.service` | presents `/mnt/ssd/blink/usb.img` to the Sync Module as its USB drive | the Sync Module has no drive: **clips are lost** |
| `blink-describer.service` | ingest (copies new clips to the archive) + worker (describes, decides, pushes) | clips stay on the drive, described when it restarts (if < 24 h old); no notifications meanwhile |
| `blink-web.service` | the web app on `127.0.0.1:8080` | the app shows a Cloudflare error; everything else keeps working |
| `cloudflared.service` | Cloudflare Tunnel: publishes the app at `https://blink.casabk.stream` | the app is unreachable from outside; everything else keeps working |
| `blink-cleanup.timer` | Sunday 03:30: deletes from the Sync Module's drive the clips older than `storage.keep_days` (30) that are already in the SSD archive; the gadget is unbound for a few seconds; push only on failure | the drive fills up (alert at 90%) and then the SM2 stops saving clips |
| `blink-watchdog.timer` | every 15 s restarts gadget, describer and web app if stopped; pushes "Sistema fermo" (with instructions) after ~30 s and "Sistema ripristinato" | no self-healing |

Presence (optional, `presence:` in `config.yaml`): a thread of `blink-describer` scans
the home Wi-Fi every minute (ARP) for the family phones. In `observe` mode it only
records; the Diagnostica tab shows who is home, the last 24 h of stays and what the
`active` mode would have saved. In `active` mode, with someone home, clips showing only
people inside (any time) or nothing at all (outside 21:00-07:00) stop before Hydrogen; with nobody home, people inside always notify. If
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

## Space and cleanup

The Diagnostica tab (**Spazio**) shows how full the SSD and the Sync Module's drive are
and the outcome of the last cleanup. Push alerts at `storage.ssd_alert_percent` (85%)
and `storage.image_alert_percent` (90%), once per crossing. The SSD archive is never
deleted automatically. To see what the next cleanup would delete, without touching
anything:

```bash
sudo /opt/blink-describer/.venv/bin/python -m blink_describer.cleanup --dry-run --config /opt/blink-describer/config.yaml
```

Run it now for real with `sudo systemctl start blink-cleanup.service` and check
`journalctl -u blink-cleanup -n 30`.

## Backup

Every night at 04:15 an encrypted backup goes to Google Drive: settings and secrets,
the database, the clips of the last 30 days (`docs/BACKUP.md`: setup, check, restore).
Diagnostica shows the last run; `sudo blinkctl backup` runs one now and shows the log.

## Search

The **Cerca** tab searches the descriptions of every clip (all words must match; case
and accents are ignored), optionally for one camera, newest first (100 at most).

## Notifications per event and daily digest

Clips of the same camera notified within `notifications.group_window_s` (180 s) of the
previous one update the same phone notification ("Deck 15:12 · 3 clip", latest
description, tap opens the latest clip), silently unless a clip brings a reason the
event did not have yet (e.g. a person after an animal). At `digest.at` (21:30) a push
sums up the day: clips, notifications, people outside, packages, vehicles, suspicious
behaviour, animals by species, not analysed clips and AI spend. No model is called.
Each phone chooses in Diagnostica > **Notifiche su questo telefono** (shown only on a
phone with notifications on):

- **Riepilogo serale** (on by default);
- **Avvisi di sistema** (off by default, also on the phones registered before
  2026-12-11): health problems and their "Risolto", access alerts, reboots, cleanup,
  disk space, Gemini credit and the watchdog's "Sistema fermo". A phone without them
  gets clip notifications only, and the digest without its last line (system status
  and Pi temperature).

Clip notifications always go to every phone. Categories: `health`, `security` and
`system` are system alerts (`storage.SYSTEM_CATEGORIES`); the watchdog reads only
the phones with system alerts on.

## Search and questions

The **Cerca** tab has two buttons:

- **🔍** searches the words in the descriptions (case and accents ignored, common
  Italian words dropped). Free, on the Pi.
- **✨ Chiedi** (needs a `search:` section in `config.yaml`) understands a question
  ("quando c'era un bambino?", "volpi di notte la settimana scorsa"):
  1. Flash-Lite turns the question alone into filters (dates, hours, cameras,
     animals, people, package, vehicles, suspicious, notified, words);
  2. the Pi finds the matching clips in its database;
  3. a free summary groups them by day, inside or outside the house
     ("Dentro casa: 5 dicembre (2 clip). Fuori: 7 dicembre");
  4. with `search.answer: true`, Flash-Lite writes a short answer in Italian reading
     only those descriptions (text, at most 80 clips), shown above the list with a
     reminder to check the clips.

  When nothing matches (either button), the page explains it for free instead of a
  bare "no clips": what was looked for and where, how many clips were checked over
  which days, and for animals which species were seen instead. Italian animal names
  ("puzzola", "volpi") always search the animal, and the question picks cameras only
  when it names one.

  A question that is not about the clips ("come si cucina il ragù?") or that sets no
  filter at all gets a short message instead: no clip list and no second call, so it
  costs only the first one (it still counts in the daily limit).

  A question costs about $0.001 (both calls); at most `search.daily_limit` (50) a day,
  then keyword search. The Diagnostica cost table shows the questions and their cost
  for the period ("✨ Ricerche Chiedi"), and they count in the month's spend and the
  credit estimate. If Gemini is unreachable the page falls back to keyword search.
  The gaming PC is not used for this: the web app does not hold its keys.

## Pause the AI descriptions

Diagnostica tab > **Analisi AI**: pause every camera or single cameras. Clips keep being
recorded and archived but are stored as "not analysed" (no cost, no notifications); a
banner on both tabs says what is paused. A clip's page has **Analizza ora** to describe
it anyway (ignores pause and throttle) and **Scarica video** to download the MP4.

## Feedback on descriptions

Each phone picks once who uses it (**Chi sei?**, names from `web.people` or
`presence.phones`); ratings are signed and both phones see each other's, with **Sono
d'accordo con …** to copy the other's verdict and note, or their own different one.
Each described clip has **👍 Giusta / 👎 Sbagliata**. "Sbagliata" opens a form prefilled
with what the model reported (people outside and inside, animals, vehicle, package,
suspicious behaviour) plus a free note: correct only what is wrong. Ratings are kept per
description, so a re-analysed clip can be rated again. The Diagnostica tab shows the
share of correct descriptions per model and the latest wrong ones, and
**Scarica tutte le valutazioni (CSV)** exports them in the Phase 0a labels format
(`clip` relative to the archive, plus verdict, model, model summary and note), ready
for `evaluation.load_labels` and future prompt or model comparisons.

## Compare models on the rated clips

Every 👍/👎 stores what is really in the clip, so the rated clips are a labelled test
set. `experiments/compare_models.py` reads them from the database (real camera and
time), runs the chosen describers on each and scores them like Phase 0a: precision and
recall per check (people outside/inside, animal, vehicle, package, notify), species
accuracy, cost per clip and a monthly projection. Candidates are in
`config.example.yaml` under "Candidates for the model comparison": Gemini 4 Neon and
Carbon on video, Claude Haiku 5.5 and Sonnet 5.5 on keyframes (`kind: anthropic`, key
`ANTHROPIC_API_KEY` in `.env`, from platform.claude.com).

```bash
cd /opt/blink-describer
sudo .venv/bin/python -m experiments.compare_models --list --backends gemini_hydrogen_video,gemini_neon_video
sudo .venv/bin/python -m experiments.compare_models --backends gemini_flash_lite_video,gemini_hydrogen_video,gemini_neon_video,gemini_carbon_video,claude_haiku_frames,claude_sonnet_frames --out results/round6
```

Before anything else it checks the comments against the rated fields ("era una volpe"
with no animal ticked, "c'era il postino" with nobody outside, a negation such as "non
un gatto" excepted) and lists the clips to fix in the app, with their link: a wrong
label would penalise every model. `--check-notes` shows only that list.
Reference photos of the dog: put 2-4 tight crops of it, taken by these cameras (by day,
in infrared at night, one side view), in `/opt/blink-describer/reference/` and list them
under `reference_photos:` in `config.yaml`. They are sent before the clip only to the
describers with `use_reference_photos: true`: the `_ref` candidates
(`gemini_flash_lite_video_ref`, `gemini_hydrogen_video_ref`, `claude_haiku_frames_ref`)
run next to the plain ones in the same comparison, to see whether the dachshund stops
being a cat and whether it starts appearing on empty clips (round 6, 2026-12-14: yes on
Hydrogen, 19/19 and named; no on Flash-Lite, which then saw him on 8 clips without him,
so the photos go to Hydrogen only, with `pipeline.escalate_species`). With `name: Oliver` a model
that recognises the dog writes "Oliver attraversa il prato" (the animals tag stays
`dog`), so "un cane" means another dog; the comparison counts the summaries naming him
on clips with a dog and on clips without one. Only if both look right,
set `use_reference_photos: true` on the production describers.

`--list` shows the clips, the backends and an estimated cost and spends nothing; the
real run asks before spending (`--yes` skips the question). `--only wrong` uses only
the 👎 clips, `--limit 10` a first small batch. Results: `results/round6.csv` (one row
per clip and model), `round6_labels.csv` (the labels from the ratings) and
`round6_metrics.csv`. Running again with the same `--out` resumes and skips what is
done. To simulate chains on the same rows without calling any model:
`.venv/bin/python experiments/rescore.py --results results/round6.csv --labels results/round6_labels.csv --chain lmstudio_pc,gemini_flash_lite_video,gemini_neon_video`.

## Using up a prepaid Anthropic credit

Put `claude_sonnet_frames` in `pipeline.chain` before `gemini_flash_lite_video`. It
describes on keyframes, better than Flash-Lite in round 6 (car direction, no phantom
animals), at about 1 cent per clip; dogs, cats and unknown animals still go on to
Hydrogen with the photos. When Anthropic answers that the credit is used up, the
describer is skipped for `pause_after_credit_error_h` (12 h) and the chain goes on with
Flash-Lite as before; the log says so (`journalctl -u blink-describer | grep credit`).
Take it out of the chain when you no longer want it.

## What alerts you

| Problem | Alert |
|---|---|
| gadget, pipeline or web app stopped (also SSD dropout) | "Sistema fermo" after ~30 s, then "Sistema ripristinato" (watchdog) |
| AI descriptions failing for 30 min (key revoked, model retired, quota) | "Problema: analisi AI ferma", then "Risolto" |
| drive not read for 10 min | "Problema: chiavetta non letta" |
| no new clip for 24 h (Sync Module, camera batteries) | "Problema: nessuna clip nuova" |
| watchdog timer off for 1 h | "Problema: watchdog fermo" |
| under-voltage now or in the last 24 h (kernel log) | "Problema: alimentazione del Pi" |
| Pi at 75 °C or throttled for 10 min | "Problema: Pi troppo caldo" |
| Pi at 80 °C or more | "Problema: temperatura critica del Pi", at once |
| less than 10% memory free for 15 min | "Problema: memoria del Pi" |
| `/` or the SSD remounted read-only | "Problema: disco in sola lettura" |
| disk I/O errors (SD or SSD) in 24 h, or the SSD reconnected 3+ times | "Problema: errori del disco" |
| SD card 90% full | "Problema: scheda SD piena" |
| no Google Drive backup for 3 days (token expired, Drive full, no internet) | "Problema: backup fermo" |
| Gemini credit low or exhausted, SSD/drive almost full, cleanup failed | dedicated pushes |
| `config.yaml` broken (services cannot start) | healthchecks.io failure "config.yaml non valido" with the error, within 5 min |
| **Pi off, frozen or without internet** | healthchecks.io (email/Telegram): the watchdog pings it every 5 min, or its `/fail` address with the problems above; no ping within the grace time = alert |

The evening digest ends with "✅ Sistema OK" or the list of what needs a look,
including the outages of the day. Diagnostica > **Raspberry Pi** shows the last
reading (every 5 minutes): temperature with its 24 h range, power flags, memory, load, uptime, SD card
space, the SSD's USB speed (480M = USB 2, 5000M = USB 3) and the disk errors of the
day. Thresholds in `health:` (`pi_*`); `pi_checks: false` turns them off.

Every healthchecks.io ping carries the Pi's temperature, power flags and free memory
("OK · Pi 54 °C · alimentazione ok · memoria libera 71%"): its event log is a
5-minute history you can read from anywhere. The digest ends with the day's range
("Raspberry Pi 48-63 °C").

healthchecks.io setup: create a check with period 5 minutes and grace 10 minutes, add
an email or Telegram integration, then put its ping URL in `/opt/blink-describer/.env`
as `HEALTHCHECK_URL=https://hc-ping.com/...` (no restart needed: the watchdog reads it
at every run).

## Security hardening (2026-12-10)

From a white-box review (no high-risk finding): the web app may write only the
database, not the clip archive; root never follows a planted symlink, re-checks every
path read from the shared database and, before the cleanup deletes a clip from the
drive, checks that its archive copy really exists; the root services are sandboxed
(write access only to /mnt/ssd); the web app gets `web.env` with only its own secrets;
push subscriptions must point to a real push service (at most 10 phones); the AI
search cannot be triggered from another site and has a daily limit
(`search.daily_limit`, 50); failed logins are also limited globally; the feedback CSV
neutralises spreadsheet formulas. Apply on an existing install:

```bash
cd /opt/blink-describer && git pull
sudo blinkctl stop
sudo bash deploy/harden.sh
sudo cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo blinkctl start
```

## Ports and SSH (2026-12-11)

`rpcbind` (port 111, only needed for NFS, which is not used here) is off and masked:
`sudo systemctl disable --now rpcbind.socket rpcbind.service && sudo systemctl mask
rpcbind.socket rpcbind.service`. NordVPN Meshnet does not use it.

### SSH with keys

Passwords make SSH guessable from wherever port 22 is reachable. Switch to a key,
once per device you log in from:

1. On the device (Windows PowerShell, macOS or Linux terminal):
   `ssh-keygen -t ed25519 -C "<device name>"`, Enter for the default file, then a
   passphrase (protects the key if the device is stolen).
2. Copy the public half to the Pi, with the password one last time. Windows:
   `type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh <user>@<pi> "cat >> ~/.ssh/authorized_keys"`;
   macOS/Linux: `ssh-copy-id <user>@<pi>`.
3. `ssh <user>@<pi>` again: it asks for the key's passphrase, not the account
   password.
4. On the Pi: `sudo bash /opt/blink-describer/deploy/ssh-keys-only.sh <user>`. It
   refuses until the user has a key and has logged in with one in the last 7 days,
   then turns off passwords and root login (`/etc/ssh/sshd_config.d/00-keys-only.conf`,
   which wins over `50-cloud-init.conf`). Keep the session open and try a new login.

Another device later: add its `.pub` line to `~/.ssh/authorized_keys` from a device
that already has access. Undo: `sudo rm /etc/ssh/sshd_config.d/00-keys-only.conf &&
sudo systemctl reload ssh`. If locked out, TeamViewer still gets in.

## Who gets in (Diagnostica > Accessi)

Every 5 minutes the pipeline (`access.py`, as root) reads who logged into the Pi in
the last 7 days: SSH from the journal (`journalctl -u ssh`), TeamViewer from
`/var/log/teamviewer*/Connections_incoming.txt`, the web app from its own
`web_logins` table (address, country and Cloudflare Access account from Cloudflare's
headers, trusted only from cloudflared on this Pi). The panel also lists the TCP ports
open to the network and who is connected to them right now.

Pushes (title "Nuovo accesso …" or "Tentativi …"), once per event:

- a login from an SSH address, TeamViewer ID, country or Cloudflare account never seen
  before (the panel marks it "nuovo" for 7 days);
- `health.ssh_fail_alert` (5) failed SSH logins from one address in 24 hours;
- `health.web_fail_alert` (3) wrong app passwords in 24 hours: whoever typed them got
  past Cloudflare Access.

On the first run whatever is already in the logs counts as known, without a push: check
that list once by eye. `health.access_checks: false` turns all of it off.

## Updates and reboots

The Pi is never rebooted on a schedule: every reboot takes the drive away from the Sync
Module for 1-2 minutes (those clips are lost), and the watchdog already restarts
stuck services. Two automatic reboots exist, both only when needed:

- **frozen Pi**: the hardware watchdog (systemd `RuntimeWatchdogSec=1min`, on by
  default in Raspberry Pi OS) reboots it if the kernel stops responding. Check:
  `systemctl show -p RuntimeWatchdogUSec`;
- **updates**: `blink-reboot.timer` checks every night at 05:10 (after backup and
  cleanup) whether `/run/reboot-required` exists. Most nights it does nothing; when an
  update needs a reboot it waits for a quiet moment, pushes "Riavvio del Raspberry Pi"
  with the packages, and reboots. `sudo /opt/blink-describer/.venv/bin/python -m
  blink_describer.reboot --dry-run` tells whether it would.

Security updates install themselves with `unattended-upgrades` (Debian security
repository, every morning around 06:00-07:00; it never reboots by itself, the timer
above does it the next night). Turn it on once:

```bash
sudo bash /opt/blink-describer/deploy/auto-updates.sh
```

Diagnostica > Raspberry Pi shows when the updates last ran and whether a reboot is
waiting. Alerts: "aggiornamenti fermi" when they have not run for
`health.pi_updates_max_days` (7), "riavvio in attesa" when the nightly reboot kept
being put off for `health.pi_reboot_pending_days` (3).

Everything else (kernel and firmware from the Raspberry Pi repository, cloudflared,
NordVPN, TeamViewer) comes from `blink-full-upgrade.timer`: the first Sunday of the
month at 04:30 it does the equivalent of `sudo apt update && sudo apt full-upgrade`,
without questions (changed configuration files keep the local version), pushes
"Aggiornamento mensile" with the packages (system alert) or what failed, and records
it in Diagnostica > Raspberry Pi. When the kernel or firmware changed,
`blink-reboot.timer` reboots at 05:10 the same night. The reboot never starts while
this or the daily `unattended-upgrades` is running. See what it would do:
`sudo /opt/blink-describer/.venv/bin/python -m blink_describer.fullupgrade --dry-run`.
Turn it on once:

```bash
sudo cp /opt/blink-describer/deploy/systemd/blink-full-upgrade.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now blink-full-upgrade.timer
```

## Stop and start

```bash
sudo blinkctl stop      # watchdog first, then web app, describer, gadget
sudo blinkctl start     # gadget (mounts the SSD), describer, web app, then watchdog
sudo blinkctl restart   # checks config.yaml first: a broken file stops nothing
sudo blinkctl check     # validate config.yaml after every edit
```

`config.yaml` is read by every service and by the watchdog: with a broken file
(e.g. a command pasted into it by mistake) nothing can start. `blinkctl check` says
which line is wrong; `blinkctl restart` refuses to stop anything until it is fixed;
`blinkctl start` always turns the watchdog back on. If the file breaks anyway, the
watchdog sends healthchecks.io a "config.yaml non valido" failure with the error
within 5 minutes.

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
sudo systemctl enable blink-gadget blink-describer blink-web blink-watchdog.timer blink-cleanup.timer
sudo blinkctl restart
```

`blink-backup.timer` is enabled only after the rclone setup in `docs/BACKUP.md`;
`blink-reboot.timer` and `blink-full-upgrade.timer` with
`sudo systemctl enable --now <timer>`.
