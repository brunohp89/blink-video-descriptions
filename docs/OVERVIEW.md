# How the system works: a plain-language guide

This page explains, without assuming technical knowledge, what the pieces of the
system are, how they talk to each other and what to do when something looks wrong.
The technical details live in [PHASE1.md](PHASE1.md) (installation),
[OPERATIONS.md](OPERATIONS.md) (day-to-day commands) and
[PROJECT_BRIEF.md](PROJECT_BRIEF.md) (design decisions).

## In one sentence

The Blink cameras record short clips when they see motion; a small computer at home
(a Raspberry Pi) collects them, asks an artificial-intelligence model to describe each
one in Italian, keeps everything on a disk, and sends a notification to our phones
only when something worth a look happens: people outside, a parcel, a vehicle, an
animal, an intruder.

## The picture

```mermaid
flowchart LR
    subgraph HOME["Home network"]
        CAM["Blink cameras<br/>(record on motion)"]
        SM2["Blink Sync Module 2<br/>(saves clips on a USB drive)"]
        subgraph PI["Raspberry Pi 4"]
            DRIVE["Pretend USB drive<br/>(a file on the SSD)"]
            PIPE["Describer<br/>(collects, analyses, decides)"]
            WEB["Web app<br/>(what the phones open)"]
            DOG["Watchdog<br/>(restarts things, raises alarms)"]
        end
        SSD["Samsung SSD<br/>(archive of all clips + database)"]
        PC["Gaming PC<br/>(free local AI when not gaming)"]
        ROUTER["Wi-Fi router"]
    end

    subgraph CLOUD["Internet services"]
        GEM["Google Gemini<br/>(AI that describes clips)"]
        CF["Cloudflare<br/>(safe door from outside)"]
        PUSH["Google push service<br/>(delivers notifications)"]
        HC["healthchecks.io<br/>(notices if the Pi goes silent)"]
    end

    PHONES["Our phones<br/>(Blink app installed from the browser)"]

    CAM -- "Wi-Fi" --> SM2
    SM2 -- "USB cable" --> DRIVE
    DRIVE --> PIPE
    PIPE -- "copies every clip" --> SSD
    PIPE -- "frames of the clip" --> PC
    PIPE -- "clip, if needed" --> GEM
    PIPE -- "notification" --> PUSH --> PHONES
    WEB -- "reads" --> SSD
    PHONES -- "open the app" --> CF -- "secure tunnel" --> WEB
    DOG -- "I am alive (every 5 min)" --> HC
    HC -. "email if the Pi is silent" .-> PHONES
    PIPE -. "is anyone home? (phones on Wi-Fi)" .-> ROUTER
```

## The pieces, one by one

### At home

| Piece | What it is | What it does for us |
|---|---|---|
| **Blink cameras** | battery cameras around the house | record a short clip when they see motion |
| **Sync Module 2** | the small Blink box plugged into the wall | receives the clips from the cameras and saves them on a USB drive ("Local Storage", no Blink subscription) |
| **USB splitter and cables** | a small adapter | connects the Sync Module to the Raspberry Pi and powers the Pi |
| **Raspberry Pi 4** | a credit-card-sized computer | the brain of the system: everything below runs on it |
| **Samsung SSD (1 TB)** | an external disk plugged into the Pi | keeps every clip forever, plus the database with descriptions, ratings and settings |
| **Gaming PC** | the desktop computer | when it is on and nobody is gaming, it describes clips for free with a local AI model (Qwen) |
| **Router / Wi-Fi** | the home internet box | the Pi uses it to reach the internet and to see which phones are home |

### On the Raspberry Pi (the "services")

| Service | In plain words |
|---|---|
| **Pretend USB drive** (`blink-gadget`) | the Pi tells the Sync Module "I am a USB stick"; behind the scenes the "stick" is a 16 GB file on the SSD |
| **Describer** (`blink-describer`) | every 10 seconds looks for new clips (every 3 while one is still arriving), copies them to the archive, gets them described, decides whether to notify, and sends the notifications; it also checks who is home, the disk space and the Gemini credit |
| **Web app** (`blink-web`) | the pages the phones show: video list, clip page, search, Diagnostica |
| **Cloudflare connector** (`cloudflared`) | keeps a secure tunnel open to Cloudflare, so the app can be opened from anywhere without opening the router |
| **Watchdog** (`blink-watchdog`) | every 15 seconds checks that the services run; restarts them if not, and tells us; every 5 minutes says "I am alive" to healthchecks.io |
| **Weekly cleanup** (`blink-cleanup`) | Sunday at 03:30 removes from the pretend USB drive the clips older than 30 days, only if they are safely in the archive (the archive is never deleted) |
| **Reboot when needed** (`blink-reboot`) | at 05:10 reboots the Pi only if an installed update requires it, at a quiet moment, with a notification; most nights it does nothing |
| **Nightly backup** (`blink-backup`) | at 04:15 sends an encrypted copy of settings, secrets, database and the last 30 days of clips to Google Drive, so a dead SD card or SSD can be rebuilt |

### On the internet

| Service | Why we use it | What it sees |
|---|---|---|
| **Google Gemini** | describes clips when the gaming PC is not available, and double-checks unclear ones | the clip (video without audio) or a few frames; nothing else. Paid per use, prepaid credit |
| **Cloudflare (Tunnel + Access)** | the safe door to open the app from outside the house: first an email code, then the app password | the traffic of the app pages (encrypted between phone and Cloudflare) |
| **Google push service** | delivers the notifications to Android phones | an encrypted message it cannot read |
| **Google Drive** | keeps the nightly backup | only encrypted files with encrypted names; rclone may see only the files it created |
| **healthchecks.io** | sends an email if the Pi stops saying "I am alive" (power cut, crash, no internet) | only the time of each "I am alive" and, when there is a problem, a one-line reason |

### On the phones

The app is a web page installed on the home screen from Chrome (a "PWA"): it looks
and behaves like an app. It shows the clips by day with their descriptions, plays and
downloads videos, searches ("🔍" by words, "✨ Chiedi" with a question: it answers
in a few sentences and groups the matching clips by day, inside or outside the house),
lets each person rate descriptions (👍/👎), and receives the notifications.

## What happens when a camera sees something

```mermaid
sequenceDiagram
    participant C as Camera
    participant S as Sync Module
    participant P as Raspberry Pi
    participant A as AI (PC or Gemini)
    participant T as Phones
    C->>S: records a clip (a few seconds)
    S->>P: saves it on the pretend USB drive
    P->>P: within ~30 s: notices it, copies it to the archive
    P->>A: "describe this clip"
    A-->>P: description in Italian + what is in it
    P->>P: decides: notify or not? (rules below)
    P->>T: notification with picture (only if worth it)
    T->>P: tap: the app opens the clip
```

### Which AI describes the clip

The Pi tries the cheapest option first and asks a stronger one only when needed:

1. **Gaming PC (free)**, if it is on and nobody is gaming;
2. **Gemini Flash-Lite** (about $0.0005 per clip);
3. **Gemini Hydrogen** (about $0.0075 per clip), only when the previous answer would
   not send a notification: it double-checks quiet-looking clips, where a cheaper
   model may have missed something.

When someone is home during the day, clips that show nothing or only us inside the
house stop at Flash-Lite, to save money.

### When a notification is sent

| What is in the clip | Notification |
|---|---|
| people outside, a parcel, a moving vehicle, an animal, suspicious behaviour | always |
| people only inside the house, someone home, 07:00-21:00 | no |
| people only inside the house, someone home, 21:00-07:00 | yes |
| people inside the house and **nobody home** | always (possible intruder) |
| nothing relevant | no |

Several clips of the same camera within 3 minutes update the same notification
instead of sending new ones. At 21:30 a summary of the day arrives (each phone can
turn it off in Diagnostica).

"Someone home" means: one of our phones is connected to the home Wi-Fi.

## What leaves the house

- Clips (video only, no audio) go to Google Gemini when the gaming PC cannot describe
  them; with "✨ Chiedi" the question and then the text of the matching descriptions
  (never videos) go to Gemini to write the answer.
- Notifications go through Google's push service, encrypted.
- The app pages go through Cloudflare when opened from outside.
- A heartbeat goes to healthchecks.io every 5 minutes.
- The nightly backup goes to Google Drive, encrypted on the Pi before it leaves.
- Everything else (the full archive of videos, descriptions, ratings) stays on the SSD
  at home.

## Costs

- Gemini: a few dollars a month at most, prepaid; the app shows the remaining credit
  and warns below $1. Diagnostica shows the spend per model and of the "✨ Chiedi"
  questions (about $0.001 each, at most 50 a day).
- Domain (casabk.stream): about $11 a year. Cloudflare, push notifications and
  healthchecks.io: free plans.
- Electricity of the Pi: a few watts.

## If something looks wrong

| You notice | Probably | What to do |
|---|---|---|
| "Sistema fermo" notification | the SSD disconnected or a service stopped and did not restart | follow the instructions in the notification (reconnect the SSD, unplug and replug the Pi's power) |
| email from healthchecks.io | the Pi is off, frozen or without internet | check power and Wi-Fi; unplug and replug the Pi |
| "Problema: analisi AI ferma" | Gemini key, credit or model problem | look at Diagnostica; top up the credit if needed |
| "Problema: nessuna clip nuova" | Sync Module offline or camera batteries flat | check the Blink app |
| no notifications at all | notifications turned off on the phone | open the app, tap the bell, try "Invia notifica di prova" |
| the app does not open from outside | Cloudflare or the Pi's connection | try at home on Wi-Fi; check `blinkctl status` on the Pi |
| a description is wrong | AI mistake | rate it 👎 with a note: it helps improve the system |

The evening summary ends with "✅ Sistema OK" when everything worked during the day.

## Where things are in the repository

The code lives in `src/blink_describer/`; everything else supports it. In the tables,
"runs in" says which program on the Pi (or the PC) uses that file.

```
blink-video-descriptions/
├── src/blink_describer/   the program (Python)
├── tests/                 automatic checks of the program (pytest)
├── deploy/                files to install on the Pi and the PC (services, scripts)
├── docs/                  this guide, installation, operations, design decisions
├── experiments/           Phase 0a tools to compare AI models on labelled clips
├── config.example.yaml    template of config.yaml (the real one stays on the Pi)
├── .env.example           template of .env (the secrets; the real one stays on the Pi)
├── pyproject.toml, uv.lock  Python dependencies (installed with `uv sync`)
└── README.md              status and technical summary
```

### The main programs (entry points)

| Command | Runs in | What it is |
|---|---|---|
| `python -m blink_describer` | `blink-describer` service (Pi, root) | the pipeline: `service.py` starts the ingest, worker and presence threads |
| `python -m blink_describer.web serve` | `blink-web` service (Pi) | the web app; `web/__main__.py` also creates secrets and the password hash |
| `python -m blink_describer.gadget up/down` | `blink-gadget` service (Pi, root) | the pretend USB drive |
| `python -m blink_describer.watchdog` | `blink-watchdog` timer, every 15 s (Pi, root) | restarts stopped services, outage alerts, heartbeat |
| `python -m blink_describer.cleanup` | `blink-cleanup` timer, Sunday 03:30 (Pi, root) | weekly cleanup of the pretend USB drive |
| `python -m blink_describer.reboot` | `blink-reboot` timer, every night 05:10 (Pi, root) | reboot only when an update requires it |
| `python -m blink_describer.backup` | `blink-backup` timer, every night 04:15 (Pi, root) | encrypted backup to Google Drive (rclone) |
| `python -m blink_describer.report` | by hand (Pi) | one-page health report |
| `python -m blink_describer.gpu_agent` | Task Scheduler (gaming PC) | tells the Pi whether the GPU is free |

### Inside `src/blink_describer/`

| File or folder | What it does |
|---|---|
| `config.py` | reads `config.yaml` and checks every setting (with defaults) |
| `storage.py` | the database (SQLite on the SSD): clips, jobs, descriptions, notifications, ratings, settings |
| `clips.py` | understands Blink file names (camera, date and time) |
| `media.py` | video tools (ffmpeg): duration, frames, thumbnails, audio removal |
| `gadget/` | the pretend USB drive (Linux "configfs") and its command line |
| `ingest/image.py` | opens the drive image safely (read-only, or read-write only for the cleanup) |
| `ingest/service.py` | finds new clips, copies them to the archive, queues them for description |
| `processor/worker.py` | for each clip: thumbnail, which AI, description, notify or not, grouping per event |
| `describers/` | the AI side: `prompt.py` (instructions to the models), `schema.py` (the answer format, Italian check), `chain.py` (PC, then Flash-Lite, then Hydrogen), `local_vision.py` (gaming PC), `gemini.py` (Google), `factory.py` (builds them from the config) |
| `gpu_guard.py`, `lmstudio.py` | ask the gaming PC whether the GPU is free and the model loaded |
| `gpu_agent.py` | the small program on the gaming PC |
| `rules/policy.py` | the notification rules (people outside, inside, time of day, nobody home) |
| `rules/throttle.py` | limits paid analyses when a camera records many clips in a row |
| `presence.py` | who is home: looks for the family phones on the Wi-Fi |
| `notifiers/` | how notifications leave: `base.py` (common format), `webpush.py` (to the phones) |
| `billing.py` | estimated Gemini credit and its alerts |
| `disk.py` | SSD and drive space, with alerts |
| `health.py` | alerts for silent failures (AI failing, drive not read, no clips, watchdog off, backup stopped, Pi problems) |
| `pihealth.py` | the Raspberry Pi itself: power, temperature, memory, SD card, disk errors in the kernel log |
| `access.py` | who gets in: SSH, TeamViewer and web app logins, open ports, alerts for new origins and repeated failures |
| `digest.py` | the 21:30 summary |
| `nlsearch.py` | "✨ Chiedi": question to filters, free day-by-day summary, written answer (Flash-Lite) |
| `evaluation.py` | scores models against labels (Phase 0a; also reads the ratings CSV) |
| `cleanup.py`, `backup.py`, `reboot.py`, `fullupgrade.py`, `watchdog.py`, `report.py`, `service.py` | the programs listed above |
| `web/app.py` | every page and API of the app (timeline, clip, search, Diagnostica, login) |
| `web/auth.py` | password check and login blocking |
| `web/templates/` | the HTML of the pages (Jinja) |
| `web/static/` | style (`app.css`), phone-side code (`app.js`), notifications (`sw.js`), icons |

### Other folders

| Folder | Contents |
|---|---|
| `deploy/systemd/` | the service and timer files copied to `/etc/systemd/system/` on the Pi |
| `deploy/blinkctl` | the `blinkctl` command (status, stop, start, logs) |
| `deploy/harden.sh` | one-off security setup (web.env, permissions) |
| `deploy/boot/` | the line to add to the Pi's boot configuration for the USB gadget |
| `deploy/pc_agent/` | how the GPU agent starts on the gaming PC |
| `experiments/` | `phase0a_describe.py` (runs several models on labelled clips, e.g. the ratings CSV), `rescore.py` (recomputes scores and simulates the chain) |
| `tests/` | one test file per module (`test_web.py` for the app, `test_worker.py` for the worker, ...); `uv run pytest` runs them all |
| `docs/` | `OVERVIEW.md` (this page), `PHASE1.md` (installation), `OPERATIONS.md` (daily use), `PHASE0B.md` (USB tests, historical), `PROJECT_BRIEF.md` (design and decisions) |

## Words used in this project

| Word | Meaning |
|---|---|
| **Clip** | a short video recorded by a camera |
| **Sync Module** | the Blink box that collects clips from the cameras |
| **Gadget / pretend USB drive** | the Pi acting as a USB stick for the Sync Module |
| **Archive** | the folder on the SSD where every clip is kept |
| **Describer / model / AI** | the program that watches a clip and writes what happens |
| **Chain** | the order in which the AI models are tried (PC, Flash-Lite, Hydrogen) |
| **Presence** | knowing who is home from the phones connected to the Wi-Fi |
| **Push notification** | the message that pops up on the phone |
| **PWA** | a web page installed like an app |
| **Watchdog** | the guard that restarts stopped services |
| **Heartbeat** | the "I am alive" signal sent every 5 minutes |
| **Diagnostica** | the app tab with costs, space, presence, pause and ratings |
