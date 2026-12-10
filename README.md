# blink-describer

Self-hosted pipeline for Blink cameras without a subscription. A Raspberry Pi 4 acts as the USB drive of the Sync Module 2 (Local Storage mode), picks up new motion clips, asks a multimodal LLM for a short Italian description plus structured tags, and pushes a notification with a thumbnail to the phone. Clips and descriptions are archived and searchable from an installable web app (PWA) published through Cloudflare Tunnel + Access.

**New here?** Start from [docs/OVERVIEW.md](docs/OVERVIEW.md): a diagram and a plain-language guide to every piece. The full design, constraints and milestones are in [docs/PROJECT_BRIEF.md](docs/PROJECT_BRIEF.md); daily operation in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Status

| Phase | Scope | State |
|---|---|---|
| 0a | AI spike: local model (LM Studio) vs Gemini on real clips | **Done** (2026-12-07): chain Qwen3.5-9B > Flash-Lite > Hydrogen |
| 0b | USB gadget spike: Pi 4 + splitter + SM2 | **Done** (2026-12-10): all robustness tests passed; one SSD dropout on 12-08 (USB 2 cable, mitigated by the watchdog), then a clean 23 h run ([docs/PHASE0B.md](docs/PHASE0B.md)) |
| 1 | MVP pipeline + web app with push | **Done**, in production since 2026-12-09 ([docs/PHASE1.md](docs/PHASE1.md), operations in [docs/OPERATIONS.md](docs/OPERATIONS.md)) |
| 2 | Viewer PWA, retention | **Done**: timeline, filters, player, download, keyword search, feedback; drive cleanup weekly, archive kept (Google Drive backup: optional, not started) |
| 3 | Rules, digest, NL search | **Done**: presence (phones on Wi-Fi), notifications grouped per event, evening digest, natural-language search (Flash-Lite), health alerts + healthchecks.io heartbeat. `/hint` from notif-control: dropped (2026-12-09) |

## Layout

```
src/blink_describer/
  config.py          # typed config.yaml loader
  clips.py           # SM2 clip path parsing (camera, UTC timestamp)
  media.py           # ffprobe, keyframe extraction, audio stripping
  describers/        # Describer protocol, prompt, schema, LM Studio and Gemini backends
  rules/policy.py    # notification policy (who/what/when triggers a push)
  gadget/            # USB mass-storage gadget (configfs): create-image, up, down, status
  ingest/            # read-only image access; watch.py = Phase 0b clip monitor
  rules/throttle.py  # per-camera burst limit for paid analysis
  storage.py         # SQLite: clips, ingest ledger, job queue, descriptions, notifications
  processor/worker.py  # describe + notify jobs (thumbnail, throttle, chain, policy, event grouping)
  service.py         # python -m blink_describer: ingest + worker (+ presence) threads
  web/               # FastAPI PWA: timeline, clip page, search, Diagnostica, Web Push
  presence.py        # who is home: ARP scan for the family phones
  billing.py         # Gemini prepay balance estimate and alerts
  disk.py, health.py # space alerts; silent-failure alerts (AI, drive, clips, watchdog)
  digest.py          # evening summary push
  nlsearch.py        # natural-language search: question -> filters (Flash-Lite)
  cleanup.py         # weekly cleanup of the Sync Module's drive (root, gadget unbound)
  watchdog.py        # restarts stopped services, pushes outages, healthchecks.io heartbeat
  report.py          # one-command health report of the Pi
  gpu_agent.py       # on the gaming PC: GPU load and games running (Task Scheduler)
  service.py         # python -m blink_describer: ingest + worker threads (systemd unit in deploy/)
  notifiers/         # Notifier protocol: Web Push (default), ntfy
  web/               # installable web app: clip list, player, descriptions, push
  gpu_agent.py       # runs on the gaming PC: reports GPU load and running games
  gpu_guard.py       # asks the agent before every local LLM call
  evaluation.py      # Phase 0a labels and precision/recall
  sources/ prefilter/ ui/   # later
experiments/
  phase0a_describe.py
deploy/
  pc_agent/start_gpu_agent.cmd   # starts the GPU agent on Windows
tests/
docs/PROJECT_BRIEF.md
```

## Setup

Requirements: Python 3.12+ (uv installs it if missing), [uv](https://docs.astral.sh/uv/), `ffmpeg` and `ffprobe` on `PATH`.

```bash
uv sync
cp config.example.yaml config.yaml
cp .env.example .env
```

Fill `.env` (`LMSTUDIO_API_KEY`, `GEMINI_API_KEY`, `GPU_AGENT_TOKEN`) and edit `config.yaml`: LM Studio `base_url` and model ID, camera names and their views. `config.yaml`, `.env`, `gpu_agent_busy.txt` and `labels*.csv` are git-ignored.

Write camera views in Italian (`cameras:` in the config): the model reuses those words, while an English "deck" came back translated as "ponte".

Cloud describers refuse to run until `cloud.paid_tier_confirmed: true`: set it only after checking that the Gemini API key belongs to a billing-enabled project. Free-tier inputs may be used by Google to improve its products, and home footage is personal data.

## Schema and notification policy

Every describer returns the same JSON. People are split in two fields:

- `people_count`: people in the **area the camera watches**: yard, deck, driveway, street, and the garage interior for the garage camera, including people inside a vehicle there. These always notify;
- `people_indoor_visible`: people seen **only inside the living space** of the house, through windows or glass doors, or standing in a doorway without stepping out. These notify only in the evening/night window.

`activity` cannot be `none` when people, vehicles, animals or a package are present outside: such output is rejected and retried once.

`notifications:` in the config decides when a clip triggers a push. Defaults: people outside, vehicles, packages, unusual behaviour and animals (wildlife around the house) notify; people inside notify only between `indoor_people_from` and `indoor_people_until` (18:00 to 06:00 local time). Phase 0a writes the decision in the `notify` and `notify_reasons` columns.

## Describer chain

`pipeline.chain` lists the describers tried for each clip, in order. A describer that is unavailable (gaming PC off or busy) is skipped, a failed answer moves on to the next one, and with `escalate_when: no_notify` (default) a clip whose answer would not trigger a notification is passed on to the next, stronger one (`quiet` escalates only clips where nothing at all was seen, `never` stops at the first valid answer). The default chain is the local model, then Gemini Flash-Lite, then Gemini Hydrogen: with the PC off it starts from Flash-Lite.

In Phase 0a (70 labelled clips, two rounds) this caught 98-100% of the clips that should notify with the PC on (about $3.2-3.5 a month, 28-35 of 70 clips sent to the cloud) and 96-98% with the PC off ($4.2-4.3 a month). `quiet` was cheaper but missed both tampering clips: the cheaper model reported "a person inside", which is not quiet, so Hydrogen was never asked.

`household:` in the config describes the family's own pets to the models; without it Hydrogen called a small terrier "cat" and "coyote".

## Throttle: bursts of clips

`throttle:` limits paid analysis when a camera fires many times in a row (someone working outside). Per camera, a window opens at the first clip and lasts `window_s` seconds: the first `max_clips` clips are analysed, the following ones are throttled; the next clip after the window opens a new one. Throttled clips are never dropped (they are archived), and with `applies_to: cloud` they can still be described by the free local model when the gaming PC is available. Defaults: 10 minutes and 3 clips, 2 for the Deck. On the 70 Phase 0a clips this skipped 9 clips, none with people outside, tampering or wildlife.

## GPU guard: no local inference while gaming

Before every call to LM Studio the describer asks a small agent running on the gaming PC. Local inference is skipped (the next describer in the chain, e.g. Gemini, is used instead) when:

- a program listed in `gpu_agent_busy.txt` is running (your games);
- GPU utilisation is above `max_gpu_util_pct` (default 30%);
- free VRAM is too low: `min_free_vram_mb` (default 8000 MB) when the model still has to be loaded, `min_free_vram_loaded_mb` (default 1000 MB) when LM Studio already has it in memory. The describer asks LM Studio's native API (`/api/v0/models`, then `/api/v1/models`) whether the model is loaded; if neither answers, the smaller threshold applies and GPU utilisation stays the main signal;
- the agent does not answer (`on_unreachable: deny`).

The agent samples `nvidia-smi` three times and keeps the worst values. It reports only the names of busy-listed programs that are running, never the full process list.

Set it up on the gaming PC, in the repository folder:

1. Put a long random `GPU_AGENT_TOKEN` in `.env` (same value on the Pi later):

   ```bash
   uv run python -c "import secrets; print(secrets.token_urlsafe(24))"
   ```

2. Copy `gpu_agent_busy.example.txt` to `gpu_agent_busy.txt` and list your games' executable names (Task Manager > Details). The file is re-read on every request.
3. Check what the agent sees, idle and while gaming, to calibrate the thresholds:

   ```bash
   uv run python -m blink_describer.gpu_agent --print
   ```

4. Start it at every logon, hidden (Task Scheduler, restarts by itself, log in `gpu_agent.log`): in PowerShell, from the repository folder, `powershell -ExecutionPolicy Bypass -File deploy\pc_agent\install_autostart.ps1` (`-Remove` to undo). For a one-off run in a console window: double-click `deploy\pc_agent\start_gpu_agent.cmd`.
5. Allow inbound TCP 8765 in Windows Firewall only from the Pi's IP (same rule as LM Studio's port 1234). When running Phase 0a on the PC itself no firewall rule is needed.

LM Studio keeps a model in VRAM until its idle TTL expires, even while you game. A shorter TTL (e.g. 10 minutes) frees VRAM sooner.

## Phase 0a

### Sample clips: folder structure

Copy the clips **with their folders**: the date comes from the folder name, time (UTC) and camera from the file name. Without the folders the run has no timestamps and the evening/night rules cannot be applied.

The simplest way is to copy the whole `blink` folder from the SM2 USB stick into a sample folder:

```
C:\Users\<you>\blink-sample\
  blink\
    26-12\                          YY-MM
      26-12-04\                     YY-MM-DD
        00-06-04_Deck_015.mp4       HH-MM-SS_<camera>_<seq>.mp4, time in UTC
        16-32-51_Deck_034.mp4
      26-12-05\
        13-37-33_Garage_028.mp4
```

Pass the parent folder with `--clips C:\Users\<you>\blink-sample`.

Clips saved from the Blink app (named like `Deck_2026-11-15T16_01_51.mp4`) can be added to the same tree. The script copies them, never moves them, converting the local time in the name to UTC; a dry run shows the plan first:

```bash
uv run python experiments/import_app_clips.py --src "G:\Il mio Drive\Blink" --dest C:\Users\<you>\blink-sample --dry-run
uv run python experiments/import_app_clips.py --src "G:\Il mio Drive\Blink" --dest C:\Users\<you>\blink-sample
```

Check one clip first: if a clip named 09:57 shows daylight, the app names are in local time (default); if it is dark, add `--names-are-utc`. Aim for 30 to 50 clips that include real events outside (a person in the yard, a delivery, someone at night), clips with people only inside, and false positives (wind, lights, shadows).

### Labels

Write down what really happens in each clip, once, so every run is scored automatically:

```bash
uv run python experiments/phase0a_describe.py --clips C:\Users\<you>\blink-sample --init-labels labels.csv
```

Open `labels.csv` (Excel works) and fill one row per clip. Empty cells mean 0 or no.

| Column | Meaning | Example |
|---|---|---|
| `people_outside` | people in the area the camera watches (garage camera: people in the garage or in a car there) | `1` |
| `people_inside` | people seen only inside the living space, through glass or in a doorway | `1` |
| `animals` | tags separated by `;`, empty or `0` if none | `dog` |
| `vehicles` | moving vehicles, separated by `;` | `car` |
| `package` | parcel delivered or picked up | `yes` |
| `unusual` | behaviour you would want to check | `no` |
| `notes` | free text, ignored | `owner lets the dog out` |

### Run

```bash
uv run python experiments/phase0a_describe.py --check
uv run python experiments/phase0a_describe.py --clips C:\Users\<you>\blink-sample --labels labels.csv --save-keyframes
```

Output in `results/`:

- `phase0a_<ts>.csv`: one row per clip x backend with summary, tags, `notify`, latency, tokens, cost;
- `phase0a_<ts>_metrics.csv`: precision and recall per backend for person outside, person inside, animal, vehicle, package and notify;
- `phase0a_<ts>_keyframes/`: frames sent to keyframe backends.

To score an existing results CSV again (after fixing labels or changing `notifications:`), without calling any model:

```bash
uv run python experiments/rescore.py --results results/phase0a_<ts>.csv --labels labels.csv
```

It also reports how often the animal species match the labels, and simulates the describer chain in `pipeline.chain` (and the same chain with the gaming PC off) from the rows already in the CSV, with projected monthly cost and the share of clips sent to the cloud.

Precision: of the clips a model flagged, the share that were right (low = false alarms). Recall: of the real cases, the share it caught (low = missed events). For notifications recall matters most.

With 16 GB of VRAM LM Studio holds one large model at a time: compare local models in separate runs (`--backends lmstudio_pc`), otherwise each clip reloads the models and latencies are meaningless.

Backends in `config.example.yaml`:

| Backend | Model | Input |
|---|---|---|
| `lmstudio_pc` | Qwen3.5-9B on LM Studio | 6 keyframes at 768 px |
| `gemini_flash_lite_video` | `gemini-3.1-flash-lite` | native video, audio stripped |
| `gemini_flash_lite_video_hires` | same, `media_resolution: high` | native video |
| `gemini_flash_lite_frames` | `gemini-3.1-flash-lite` | same keyframes as the local model |
| `gemini_hydrogen_video` | `gemini-4-hydrogen`, `thinking_level: low` | native video |
| `gemini_hydrogen_frames` | `gemini-4-hydrogen`, `thinking_level: low` | same keyframes |

Gemini temperature is not sent (Google recommends the default 1.0 for Gemini 3 models). The local model runs at temperature 0 for repeatable comparisons.

## Development

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use synthetic clips generated with ffmpeg, mocked APIs and a local GPU agent: no real footage and no network calls.
