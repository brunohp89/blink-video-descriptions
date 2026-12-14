# Blink AI Describer: Project Brief

Working name: `blink-describer`. Personal, self-hosted project. Single user (Bruno), single household. Last updated: 2026-12-05.

## 1. Goal

When a Blink camera records a motion clip, automatically:

1. get the clip file locally, without the Blink cloud API and without a Blink subscription,
2. send it to a multimodal LLM that returns a short natural-language description (in Italian) plus structured tags,
3. push a notification to my Android phone (Galaxy S26 Ultra) with the description and a thumbnail,
4. keep an archive of clips + descriptions that I can browse, filter and search from my phone.

Non-goals (for now): live view, arming/disarming cameras, controlling Blink settings, multi-user support, public internet exposure.

## 2. Hardware and environment

| Item | Details |
|---|---|
| Cameras | 3 Blink cameras (models to be confirmed, must be Local Storage eligible) |
| Hub | Blink **Sync Module 2 (SM2)**, USB 2.0 Type-A port, currently in Local Storage mode with a USB stick |
| Subscription | **None, and none planned.** Avoiding the subscription is the whole point of the project |
| Host | **Raspberry Pi 4** (single host for everything: USB gadget + processing + API + UI + notifications) |
| Storage | **Samsung 1 TB USB SSD** on a Pi 4 USB 3 (blue) port. Holds the gadget backing image, clip archive, SQLite DB |
| Splitter | **GODIYMODULES Type-C Power and Data Splitter** (3x USB-C: power in, power+data to device, data-only to host) |
| PSU | Raspberry Pi official 5V/3A USB-C PSU (or equivalent), needed because the SSD adds load |
| AI (local) | Gaming PC on the LAN (RTX 5080, 16 GB VRAM) running **LM Studio** with **Gemma 4 26B-A4B**, server exposed on the local network (port 1234). Not always on |
| AI (cloud) | Google Gemini API (AI Studio key, paid tier), fallback only. The consumer Gemini subscription does not cover API calls |
| Network | Home Wi-Fi/LAN; remote access only via **Tailscale** |
| Phone | Galaxy S26 Ultra; Android app `notif-control` (repo `brunohp89/notif-control`) already has a `NotificationListenerService` with notification access |
| Constraints | Rented home: plug-in hardware only, no wiring. The Pi 4 must sit physically next to the SM2 |

## 3. Key facts and constraints (researched Nov 2026)

- **No official Blink API.** The only programmatic access is the reverse-engineered `blinkpy` library. Blink moved to OAuth v2 + 2FA and the login broke repeatedly between late 2025 and July 2026. We do not depend on it for the main path.
- **USB gadget approach:** a Linux board in USB device mode presents a backing image file to the SM2 as a USB flash drive. The SM2 formats it as exFAT and writes clips into it. Documented and working with Pi Zero W / Zero 2 W by several projects (`OVR92/BlinkPi`, `renanfernandes/watchman`, `dwilliams6683/blinkpibridge`). Use them as references, not as dependencies.
- **Pi 4 gadget mode:** only on the USB-C power port; requires `dtoverlay=dwc2,dr_mode=peripheral` in `/boot/firmware/config.txt` (Pi 4 has no OTG_ID line). Pi 4 mass-storage gadget is proven against embedded hosts (TeslaUSB, PiKVM). Raspberry Pi's OTG white paper warns that not every host handles Pi 4 OTG reliably, and **no public report of Pi 4 + SM2 was found**: Phase 0b must validate it.
- **Splitter role:** the Pi 4 is powered by its own PSU through the splitter; only data lines (plus ground) go to the SM2. No power is drawn from, or back-fed into, the SM2 port.
- **Observed SM2 path format:** `blink/YY-MM/YY-MM-DD/HH-MM-SS_<camera>_<seq>.mp4`, timestamps in UTC. Verify on real hardware.
- **Local Storage clips stay until deleted.** Below ~375 MB free the SM2 stops saving. Cleanup is our responsibility. Removing the folder skeleton makes the SM2 ask for a reformat (known BlinkPi failure mode).
- **Subscription interaction:** with an active subscription the SM2 only does a once-daily "Clip Backup". Not relevant as long as there is no subscription.
- **Pi Zero 2 W:** out of stock at authorized US resellers (substrate shortage, Nov 2026). Possible future upgrade: move the gadget role to a Zero 2 W bought at list price (see 4.4).

## 4. Architecture

### 4.1 Overview (single host: Pi 4)

```
[Blink cams] --wifi--> [SM2] --USB data only--> [Splitter] <--5V PSU
                                                    |
                                          power + data (USB-C)
                                                    v
                    +------------------ Raspberry Pi 4 ------------------+
                    | kernel USB gadget (configfs) <- usb.img on SSD      |
                    |        |                                            |
                    |  ingest (scan image read-only, detect new clips)    |
                    |        v                                            |
                    |  processor (FastAPI + worker + SQLite on SSD)       |
                    |     |-> prefilter (optional, CPU detector)          |
                    |     |-> describer chain --------------------------+--> [Gaming PC: LM Studio, Gemma 4 26B-A4B] (primary)
                    |     |                   \-------------------------+--> [Gemini API Flash-Lite] (fallback)
                    |     |-> notifier (ntfy / Pushover)                  |
                    |     |-> ui (PWA)                                    |
                    +-----------------------------------------------------+
                                     ^                 |
                    POST /hint       |                 | push + PWA over Tailscale
                                     |                 v
                         [Phone: notif-control]   [Phone: ntfy app + browser]
```

The phone notification is an optional low-latency **hint** that triggers fast polling, never the source of truth.

### 4.2 Physical wiring

- Splitter `POWER` port <- Pi 4 5V/3A USB-C PSU.
- Splitter `DEVICE` (power + data out) port -> Pi 4 USB-C port, short USB-C to USB-C cable rated for 3 A.
- Splitter `HOST/PC` (data only) port -> SM2 USB-A port, USB-C to USB-A cable that carries data (not charge-only).
- Samsung SSD -> Pi 4 USB 3 port. If `dmesg` shows UAS errors with this SSD, add the `usb-storage.quirks=<VID>:<PID>:u` kernel parameter.
- Port names differ per splitter brand: follow the labels on the board.

### 4.3 Components

1. **gadget** (systemd oneshot, root)
   - Ensures SSD is mounted (systemd `RequiresMountsFor=`), creates the backing image if missing (`/mnt/ssd/blink/usb.img`, 16 GB, sparse), configures the mass-storage gadget via configfs/libcomposite (`removable=1`, `stall=0`), binds it to the UDC.
   - Commands: `up`, `down`, `status`. Idempotent. Never formats the image itself: the SM2 does that from the Blink app.
   - The gadget lives in the kernel, so crashes or restarts of the Python services do not drop the "USB drive". Only an OS reboot or `gadget down` does.

2. **ingest** (systemd service)
   - Loop: `echo 3 > /proc/sys/vm/drop_caches` (or targeted equivalent), attach the image read-only with partition scan (`losetup --read-only --partscan --find --show usb.img`), mount the **partition** (e.g. `/dev/loopNp1`, not the whole image: the SM2 most likely writes a partition table, verify in Phase 0b) with `-o ro`, scan for new `.mp4`, unmount, detach the loop device. exFAT has no journal, so `noload` (an ext3/ext4 option) does not apply: plain `ro` is enough. Interval 15 s by default; "fast mode" 3 s for 120 s after a hint.
   - Ready check: size stable across two scans + `ffprobe` parses the file.
   - Copies ready clips into the archive (`/mnt/ssd/blink-describer/clips/YYYY/MM/DD/`) and enqueues a processing job. Ledger in SQLite keyed by relative path + size + mtime.
   - Must never write to the image while the gadget is bound (two filesystem drivers on the same exFAT = corruption).
   - Nightly cleanup (default 04:00 local): `gadget down` -> mount read-write -> delete clips already archived and older than N days (default 3), keeping the `blink/` folder skeleton -> `fsck.exfat` -> unmount -> `gadget up`. The SM2 sees a short "drive removed" window; clips in that window may be lost, hence the night slot. Abort and alert if anything fails.

3. **processor** (FastAPI + worker, same host)
   - Extracts metadata (camera from filename, UTC timestamp -> local time zone from `config.yaml`, default `America/New_York`, duration), creates a thumbnail (ffmpeg, frame at ~40% of duration).
   - Worker: calls the describer, stores the result, evaluates rules, triggers the notifier.
   - `POST /hint` (from notif-control): switches ingest to fast mode. Auth with a shared token, Tailscale only.
   - Read API for the UI: list/filter/search clips, stream video, thumbnails.
   - Job queue: SQLite-backed table (no Redis). Idempotent jobs, exponential backoff, dead-letter state.

4. **notifier** (module, `Notifier` protocol)
   - Default: **ntfy** self-hosted on the Pi 4, reachable via Tailscale. Title = camera + local time, body = description, attachment = thumbnail, click URL = clip page in the UI.
   - Alternative: Pushover.
   - Rules (YAML, `notifications:` in config, implemented in `rules/policy.py`): notify on people outside, vehicles, packages, unusual behaviour or animals (Bruno wants to know which wildlife is around; own pets trigger too); people seen only inside the house notify only in the evening/night window (default 18:00-06:00 local). Still to do: quiet hours per camera; merge events from the same camera within 60 s into one notification.

5. **ui** (PWA served by processor)
   - Timeline by day, filter by camera/tag, video player, description, full-text search (SQLite FTS5). Tailscale only.

6. **notif-control integration** (Android, Kotlin, separate repo)
   - On a notification from the Blink app package: `POST /hint` with camera name (best-effort parse) and timestamp. Fire-and-forget, short timeout.

### 4.4 Future topology (optional)

When a Pi Zero 2 W is available at list price, move `gadget` + `ingest` to it (powered from the SM2 USB port), and have ingest upload clips to the Pi 4 over HTTP. Benefit: Pi 4 reboots no longer drop the USB drive, and the Pi 4 no longer needs to sit next to the SM2. Design for this now: ingest hands clips to the processor through a `ClipSink` interface with two implementations, `LocalSink` (same host, default) and `HttpSink` (remote, with local outbox and retry).

### 4.5 Fallback: API-based ingestion (blinkpy)

Only if Pi 4 gadget mode does not work with the SM2. `blinkpy` on the Pi 4 with persisted auth (2FA once), triggered by `/hint`, background poll no faster than every 60 s, Local Storage flow (manifest -> request upload -> download). Behind a `ClipSource` protocol so the rest of the pipeline is unchanged. Pin the version and alert on auth failures.

## 5. AI description

**Strategy: local first, cloud as fallback.** Primary describer is the local Gemma 4 on the gaming PC (free, private). The Gemini API is used only when the PC is unreachable, or as an optional escalation.

- Cloud provider: **Google Gemini API**, native video input. Model configurable. Phase 0a compares on the same clips:
  - `gemini-3.1-flash-lite` (cheapest, default cloud fallback). Verified 2026-11-24 in Google docs: stable model ID, accepts video input, $0.25 / $1.50 per 1M input/output tokens (launch post and Vertex pricing; the AI Studio pricing page row was not confirmed).
  - `gemini-4-hydrogen` (Gemini 4 family, released 2026-11-12, $1.50 / $7.50 per 1M input/output tokens, roughly 6x Flash-Lite on input). As of 2026-11-24 model ID and pricing are confirmed only by third-party sources (one outlier lists $1.875 / $9.375): confirm model ID, pricing and video input support on Google's official pricing and models pages before Phase 0a. Some sources report a free tier for this model: irrelevant, the free tier is excluded (see below).
  - Optional design: Flash-Lite for every clip, escalate to Hydrogen only when confidence is low or `unusual` is true.
- Bruno's consumer Gemini subscription (Gemini app) does **not** cover API calls: the pipeline needs an AI Studio API key with its own billing.
- **Paid API tier** for any cloud call in production (see data-use note below). Re-check Google's terms before going live.
- **Local, free option: `LocalVisionDescriber`** using the **OpenAI-compatible API of LM Studio**, already installed on Bruno's gaming PC (RTX 5080, 16 GB VRAM) with **Gemma 4 26B-A4B** (confirmed). The model itself is multimodal (text + image input, ~550M-parameter vision encoder) and LM Studio lists Gemma 4 with vision support, but some GGUF builds ship the vision projector (`mmproj`) as a separate file: check the vision badge in LM Studio and run a single-image smoke test before anything else. The LM Studio server runs as a headless "Local LLM Service" on port 1234 with "allow network connections" on, "Require Authentication" on (API token stored in `.env` as `LMSTUDIO_API_KEY`, sent as `Authorization: Bearer`), JIT model loading with 60 min idle TTL (first call after idle pays a model-load delay), and a Windows Firewall inbound rule that allows TCP 1234 only from the Pi 4 IP (requires a DHCP reservation for the Pi 4 on the router, otherwise the rule breaks when the lease changes). Verify from the Pi 4 with `curl -H "Authorization: Bearer $LMSTUDIO_API_KEY" http://<pc>:1234/v1/models`; the Pi 4 calls `POST http://<pc>:1234/v1/chat/completions` with 4-8 keyframes as base64 `image_url` parts (extracted by ffmpeg). Keep base URL and model name in config, so the same describer also works with Ollama or any OpenAI-compatible server. Qwen3-VL 8B is an alternative model to test. Zero cost, footage never leaves the house. Limitation: the PC must be on; when it is not reachable, the job either waits in the queue (configurable max delay) or falls back to the cloud describer.
- **GPU guard (decided 2026-12-05):** the gaming PC must not lag because of the describer. A small agent on the PC (`blink_describer.gpu_agent`, stdlib HTTP, bearer token, firewall restricted to the Pi) reports `nvidia-smi` utilisation and free VRAM (worst of 3 samples) and whether any program from a user-maintained busy list (games) is running. `LocalVisionDescriber.is_available()` asks it before every call and refuses local inference when a listed program runs, utilisation > 30%, free VRAM below 8000 MB when the model must be loaded (1000 MB when LM Studio reports it already loaded, via `/api/v0|v1/models`), or the agent is unreachable; the chain then falls back to the cloud. Thresholds in config. Measured on the RTX 5080: idle 11.8 GB free, Qwen3.5-9B loaded and idle 4.8 GB free at 1% util, The Witcher 3 5.7 GB free at 87% util: free VRAM alone cannot tell a loaded model from a game, utilisation and load state can. LM Studio's idle TTL should be short (about 10 min) so a loaded model does not hold VRAM while gaming.
- **Describer chain** (config): e.g. `[lmstudio_pc, gemini_flash_lite]`, first available wins (health check on `GET /v1/models` with the bearer token and a short timeout; with JIT loading this endpoint lists downloaded models, so a passing health check does not mean the model is already loaded). Phase 0a compares the local Gemma vs Flash-Lite vs Hydrogen on the same clips.
- **Optional pre-filter on the Pi 4:** a lightweight object detector (e.g. YOLO nano class, CPU) on a few frames per clip. Clips with no person/vehicle/animal get a template description ("no relevant activity") and no LLM call and no notification. Cuts LLM calls and false-positive notifications.
- Optional cloud provider behind the same `Describer` protocol: Anthropic Claude with keyframes, for comparison.
- Do **not** use the Gemini API free tier in production: under unpaid services Google may use inputs to improve its products and human reviewers may read them, and Google advises against sending personal information. Home footage is personal information.
- Strict JSON output, validated with Pydantic, one retry on invalid output:

```json
{
  "summary": "One sentence, max 20 words, in Italian.",
  "people_count": 0,
  "people_indoor_visible": 0,
  "vehicles": [],
  "animals": [],
  "package": false,
  "activity": "arriving|leaving|passing|loitering|delivery|other|none",
  "unusual": false,
  "confidence": 0.0
}
```

- `people_count` counts people in the **area the camera watches** (yard, deck, driveway, and the garage interior for the garage camera, including people in a vehicle there): they always notify. `people_indoor_visible` counts people seen only inside the living space (through glass or standing in a doorway). Phase 0a showed that most extra "detections" of the stronger models were household members inside letting the dog out, which must not notify during the day. `activity` may not be `none` when people, vehicles, animals or a package are outside (validated, retried once).
- Prompt context: camera name and an Italian description of its view (English "deck" was translated as "ponte"), local time. Describe only what is visible, never identify people, return "no relevant activity" for false positives (wind, light, shadows).
- Cost, measured in Phase 0a round 1 (2026-12-04/05, 10-13 clips of 5-10 s, audio stripped, default media resolution): video input is ~66 tokens/s plus ~450 tokens of prompt (the original 300 tokens/s assumption was 4-5x too high).
  - Flash-Lite 3.1 video: ~1,050 input + ~56 output tokens = ~$0.00034 per clip, ~$0.5/month at 50 clips/day.
  - Flash-Lite 3.1 with 6 keyframes: ~7,150 input tokens (~1,100 per image whatever the width) = ~$0.0019 per clip: on Gemini, keyframes cost more than video.
  - Hydrogen video: ~1,570 input + ~700 output (mostly thinking) = ~$0.007 per clip, ~$10.5/month; with 6 keyframes ~$0.016 per clip, ~$24/month.
  - Local Qwen3.5-9B (thinking off, 6 keyframes at 768 px): ~2,600 input tokens, ~1.4 s per clip on the RTX 5080, free.
  - Cost levers: strip the audio track with ffmpeg before upload (Blink clips carry audio, which Gemini bills as input tokens), lower video sampling fps / media resolution in the request, send keyframes instead of video if Phase 0a shows equal quality, trim clips to the first N seconds, skip clips shorter than a threshold, escalation design above. Log real token usage per clip from the API response and expose monthly cost in the UI.

## 6. Data and storage

SSD layout:

```
/mnt/ssd/blink/usb.img                 # gadget backing image (SM2-owned exFAT)
/mnt/ssd/blink-describer/clips/...     # archived clips + thumbnails
/mnt/ssd/blink-describer/db.sqlite     # WAL mode
/mnt/ssd/blink-describer/logs/
```

Tables:

- `clips(id, camera, recorded_at_utc, recorded_at_local, duration_s, path, thumb_path, size_bytes, source, sha256, created_at)`
- `ingest_ledger(rel_path, size_bytes, mtime, clip_id, first_seen_at, archived_at)`
- `descriptions(clip_id, provider, model, summary, tags_json, raw_json, latency_ms, cost_usd_est, created_at)`
- `jobs(id, clip_id, kind, status, attempts, next_run_at, last_error)`
- `notifications(id, clip_id, channel, sent_at, status)`
- `descriptions_fts` (FTS5 over summary + tags)

Archive retention configurable (default 90 days, 1 TB is plenty). Optional `rclone` sync to a Google Drive folder.

## 7. Tech stack

- Raspberry Pi OS Lite 64-bit (current release), Python 3.12, `uv`, FastAPI + Uvicorn, Pydantic v2, SQLite (WAL), `httpx`, `ffmpeg`/`ffprobe`, `exfatprogs`, `google-genai` SDK, `openai` SDK (pointed at LM Studio's OpenAI-compatible endpoint). Pre-filter (optional): a small ONNX/TFLite object detector on CPU, picked in Phase 1.
- Type hints everywhere, `ruff` + `mypy --strict` on `src/`, `pytest`.
- systemd units per component; config via `.env` + `config.yaml` (cameras, rules, retention, intervals). Secrets never committed.
- PWA: plain HTML + htmx (or a tiny JS layer), no heavy build chain.

## 8. Repo layout

```
blink-describer/
  README.md
  pyproject.toml
  config.example.yaml
  .env.example
  src/blink_describer/
    gadget/        # configfs setup/teardown, image creation
    ingest/        # scanner, ledger, cleanup, ClipSink (local/http)
    sources/       # ClipSource protocol: gadget, blinkpy (fallback)
    processor/     # FastAPI app, worker, storage, thumbnails
    describers/    # Describer protocol: local_vision (LM Studio/OpenAI-compatible), gemini, claude_frames; chain with fallback
    prefilter/     # optional CPU object detector on the Pi 4
    notifiers/     # Notifier protocol: ntfy, pushover
    rules/
    ui/            # PWA static files + templates
  deploy/
    boot/          # config.txt / cmdline.txt snippets
    systemd/
    scripts/       # install, health check
  experiments/
    phase0a_describe.py   # standalone comparison on a folder of clips: LM Studio Gemma vs Gemini models
  tests/
    fixtures/      # tiny synthetic clips only; real clips stay out of git
```

## 9. Milestones

**Phase 0a: AI spike (no new hardware needed)**

Round 1 results (2026-12-04/05, 10-13 clips, no labels, no timestamps because clips were copied without folders):
- Gemma 4 26B-A4B: 2 of 13 outputs invalid (reasoning emitted as text despite `json_schema`, truncated), ~20 s per clip. Dropped.
- Qwen3.5-9B with thinking disabled in the LM Studio chat template: 100% valid JSON, ~1-1.5 s per clip, catches the main events (dog, car entering the garage), misses people behind glass. Chosen as local primary.
- Gemini Flash-Lite video: same detections as Qwen, ~2-3 s, ~$0.00034 per clip. Chosen as cloud fallback.
- Gemini Hydrogen: the only model that sees people behind the glass doors, but those are household members inside; it also called a dog a cat twice. Not worth 20-50x the cost for now.
- Differences between 4/6 keyframes and 768/1280 px were within run-to-run noise on 10 clips: a labelled set is needed.

Round 2 (next): 30-50 clips copied with their `blink/YY-MM/YY-MM-DD/` folders, hand labels (`--init-labels`, `--labels`), precision/recall per backend including the notify decision; test Flash-Lite at `media_resolution: high` and Hydrogen at `thinking_level: low`.

Round 2 results (2026-12-06, 70 labelled clips, 4 cameras; notify P/R = precision/recall of the notification decision):
- Qwen3.5-9B local: notify 0.97/0.71, animals recall 0.62 (misses small and distant animals), 4 answers rejected (activity "none" with a dog present).
- Flash-Lite video: notify 1.00/0.83, $0.66/month. Flash-Lite high resolution: 0.96/0.92, $1.39/month. Hydrogen (thinking low): 1.00/0.98, animals recall 1.00, $9/month, but calls the household dog a cat in several clips.
- People outside: all models 9/10; the miss was a person unplugging a light from the doorway (rule changed: touching things outside counts as outside, and tampering is unusual).
- Decision: chain local > Flash-Lite > Hydrogen with escalation on quiet clips (local skipped when the PC is off or gaming). Simulated: 0.98/0.96 notify, $2.10/month, 27/70 clips to the cloud; PC off 1.00/0.98, $2.60/month.
- Other changes: activity "none" with subjects is corrected to "other" instead of rejected; wider wildlife list (skunk, raccoon, opossum, fox, rabbit, groundhog, chipmunk, coyote); Italian tags mapped to English.

Round 3 (2026-12-06, same 70 clips, new prompt rules, vehicles relabelled):
- Prompt changes worked: Qwen 0 invalid answers (was 4), notify recall 0.71 -> 0.79, animals 0.62 -> 0.73; Hydrogen 10/10 people outside (doorway tampering now counted) and flagged the unplugging as unusual.
- Chain with escalation only on quiet clips missed both tampering clips with the PC off (Flash-Lite said "person inside", not quiet). Switched to escalating every answer that would not notify: PC on 0.94/0.98 notify, $3.15/month, 28/70 to the cloud; PC off 0.96/0.96, $4.32/month.
- **Prompt change (decided 2026-12-09):** in production the prompt's explicit mention of outdoor plugs primed the models: a Deck clip with a plug permanently in the outlet next to the glass door was described as "a person leans out to plug in". Tampering with plugs and lights is not a concern (the deck outlet only feeds lights); intruders are. The doorway rule no longer names plugs, fixed scene items (outlets with a plug in, cables, lamps) are not events unless a hand is clearly on them, and "unusual" now means intruder-like behaviour (trying doors or windows, looking in, lingering at night, climbing, taking items, covering or moving the camera). Not re-evaluated on the Phase 0a set, by choice.
- **Empty clips and presence (decided 2026-12-09):** with someone home and outside the evening/night window, an empty clip stops at Flash-Lite instead of going on to Hydrogen (same logic as people seen only inside). The free local model always hands these clips on to Flash-Lite: the costly step to save is Flash-Lite to Hydrogen. At night or with nobody home empty clips still escalate. The feedback ratings will show whether Hydrogen was finding things on those clips.
- **Questions answered in natural language (decided 2026-12-10):** a tiny model on the Pi 4 was ruled out (published figures: about 3-5 tokens/s for 0.6-1B models, weak Italian, CPU contention with the ingest). "✨ Chiedi" instead turns the question into filters (Flash-Lite), selects the clips locally, shows a free day-by-day summary (inside/outside) and has Flash-Lite write a short answer from the matching descriptions only (text, max 80). The gaming PC is not used because the web app no longer holds its keys. About $0.001 per question, tracked in Diagnostica.
- Species still unreliable: the household terrier was called cat and coyote by Hydrogen and cat by Flash-Lite. Added `household:` pet description to the prompt; species labels needed to measure it.
- Gemini runs at temperature 1.0: differences of 1-3 clips between rounds are within run-to-run noise.

Round 4 (2026-12-07, same clips and species labels, `household` pet description added):
- Species accuracy up: Hydrogen 69% -> 93%, Qwen 70% -> 82%, Flash-Lite 74% -> 79%; chain notify recall 1.00 with the PC on and off.
- Precision down (chain notify 0.94 -> 0.85): on 9 Deck clips without animals the models reported the dog, partly the dog seen inside behind the glass (not counted in the labels) and partly priming from the note ("the dog often goes on the deck"). Prompt fixed: pets seen only inside are not listed, and the household note may only name an animal actually seen.
- Skunks at night remain unrecognised (0/3 for all models).

Round 5 (2026-12-07, anti-priming prompt, pet note describing looks only):
- Hydrogen best so far: notify 1.00/0.98, animals 1.00/0.98, species 90% (first skunk recognised), people outside 10/10.
- Flash-Lite with the pet note still reported the dog on 7 empty Deck clips and called skunks and squirrels "dog": as the chain's middle step its false dogs stop the chain (chain notify precision 0.88).
- Simulated (Flash-Lite from round 3 without the note): local > Flash-Lite > Hydrogen 0.98/1.00 at ~$3.2/month; PC off 1.00/0.98 at ~$4.4. Decision: `use_household: false` for Flash-Lite, to be confirmed by a new run.

Round 6 (2026-12-07, Flash-Lite without the pet note), final:
- Chain local > Flash-Lite > Hydrogen: notify precision/recall 0.98/0.98, species 82%, ~$3.2/month, 29/70 clips sent to the cloud.
- PC off (Flash-Lite > Hydrogen): 1.00/0.96, species 74%, ~$4.4/month.
- Remaining errors: the dog's head out of the door (Qwen, unwanted notification), two animals no model saw in any round (17-06-52 dog, 15-46-48 squirrel), skunks at night still mostly misnamed.

**Phase 0a closed (2026-12-07).** Decisions:
- Local primary Qwen3.5-9B in LM Studio (thinking disabled in the chat template, 6 keyframes at 768 px), skipped when the gaming PC is off or busy (GPU agent).
- Cloud: Gemini 3.1 Flash-Lite with native video (no pet note), escalating to Gemini 4 Hydrogen (thinking low, with pet note) whenever the answer would not notify.
- Known limits accepted: 70 clips from one week, mostly one camera and one dog; Gemini runs at temperature 1.0 so results vary by 1-3 clips between runs; species ~75-85%.
- Still to verify before production: Hydrogen model ID and pricing on Google's official pages (only third-party sources so far).

Original plan:
1. Safely eject the current USB stick from the Blink app, copy ~20 real clips to a PC, reinsert.
2. Verify LM Studio is reachable on the LAN (`curl -H "Authorization: Bearer $LMSTUDIO_API_KEY" http://<pc>:1234/v1/models`) and that Gemma 4 26B-A4B accepts images (single-image smoke test, check `mmproj` if it fails).
3. Confirm `gemini-4-hydrogen` model ID, pricing and video support on Google's official pages.
4. `experiments/phase0a_describe.py`: run the same clips through (a) local Gemma 4 via LM Studio with keyframes, (b) `gemini-3.1-flash-lite` with native video, (c) `gemini-4-hydrogen` with native video, (d) both Gemini models with the **same keyframes** given to Gemma, with the prompt above. Variant (d) separates the model effect from the input-format effect (video vs keyframes) and tells whether keyframes are good enough for the cheaper cloud path. Audio stripped before upload. Output a CSV with summary, tags, latency, token usage (from the API response), cost per backend. Paid API key (a few cents for 20 clips).
5. Judge Italian quality, false-positive handling, latency. Confirm local as primary and pick the cloud fallback model and input format.

**Phase 0b: Gadget spike (2026-12-07 to 2026-12-10, closed: go)**

Step-by-step procedure, safety checks and go/no-go criteria: `docs/PHASE0B.md`. Tools: `python -m blink_describer.gadget` (create-image/up/down/status), `python -m blink_describer.ingest.watch` (read-only monitor: clip appearance, stability, delays, CSV; removed after the phase), `deploy/systemd/blink-gadget.service`.

Throttle (decided 2026-12-07): per camera, a window opens at the first clip and lasts `window_s` (default 600 s); only the first `max_clips` (default 3, Deck 2) are sent to paid describers, the rest are archived and can still use the free local model. Implemented in `rules/throttle.py`, enforced by `DescriberChain.describe(allow_cloud=False)`; wiring into the processor is Phase 1.

2026-12-07: the SM2 accepts the Pi 4 gadget and formatted the backing image from the Blink app (4 cameras on Local Storage). Needed a data-capable cable and the UAS quirk for the Samsung T7 SSD, which went offline under write load. Clip path format and UTC times confirmed; clips readable on the Pi 18-21 s after recording start. Robustness so far: Pi reboot, gadget down/up, SM2 power cycle and cleanup cycle passed. Clips recorded while the gadget is down are lost (the SM2 does not buffer them).

Cleanup policy (revised 2026-12-08, consequence of the above): clips are small (0.1-1.2 MB each in Phase 0a), so at ~50 clips/day a 16 GB image lasts months. Cleanup runs only when the image is above a usage threshold (e.g. 70%), at night (04:00), and is postponed if any camera recorded in the last few minutes; the gadget-down window covers only the deletes and the `fsck.exfat -n` check (seconds), and an alert is sent if it lasts longer than a minute. Remaining 0b test: 24 h soak. Details in `docs/PHASE0B.md`.

Original 0b plan:
1. Prepare the Pi 4: OS update, SSD mounted, `dwc2` overlay, gadget script.
2. Wire splitter, connect to SM2. Check: SM2 enumerates the drive, Blink app offers to format it, clips appear in the image, Blink app can still play local clips.
3. Measure latency: motion -> Blink phone notification -> clip stable in the image.
4. Robustness: SM2 power cycle, Pi 4 reboot, `gadget down/up`, cleanup cycle without reformat prompt.
5. Go/no-go. If no-go: fallback 4.5, or wait for a Pi Zero 2 W.

**Status (2026-12-10).** Phases 0a, 0b and 1 are done; the system runs in production
on the Pi since 2026-12-09. Phase 2 and 3 features shipped: PWA with timeline,
filters, download, keyword search and natural-language questions answered in
Italian with a day-by-day summary (Flash-Lite, costs tracked), feedback per person;
presence from the phones on the Wi-Fi; notifications grouped per event; evening
digest; weekly drive cleanup and space alerts; watchdog, health alerts and an
external healthchecks.io heartbeat; security hardening after a white-box review;
nightly encrypted Google Drive backup (rclone crypt, `drive.file` scope, own client ID
because rclone's shared one is retired in 2026; settings, secrets, database, last 30
days of clips; `docs/BACKUP.md`).
Ready (2026-12-14, `experiments/compare_models.py`, run on the Pi once about 100 clips are rated; see OPERATIONS.md): one comparison round
on the labelled Phase 0a clips plus the badly described ones, same metrics (notify
recall, species, cost per clip). Candidates and official prices on 2026-12-11:
Gemini 4 Hydrogen ($1.50/$7.50, current), Neon ($3/$15), Carbon ($4/$20), all with
native video; Claude Haiku 5.5 ($0.10/$0.50) and Sonnet 5.5 ($2/$10) on keyframes
(images only, about 780 tokens per 1024x576 frame; needs a Console API key, separate
from a claude.ai subscription); optionally an OpenAI model once its image support is
confirmed (gpt-6-luna $0.10/$0.50, gpt-6.1-terra $1/$5). Frames miss events between
them, video does not: weigh that in the result.
**Round 6 (2026-12-14, 80 clips rated in the app, `compare_models.py`).** Notify was
already fine (chain Flash-Lite > Hydrogen: recall 1.00, precision 0.94); the complaints
were description quality, mostly Flash-Lite's: it called the household dachshund
(Oliver) a cat in 10 of 19 clips, got the car direction wrong on both such clips and
saw animals on empty ones. Because an animal notifies, the chain stopped there and
Hydrogen never saw those clips (chain species accuracy 50%). Hydrogen with 4 reference
photos of the dog: 19/19 and named; Flash-Lite with the same photos: 19/19 but "Oliver"
on 8 clips without him. Carbon 19/19 without photos but 6 false people inside; Neon no
gain; Claude Haiku/Sonnet on keyframes weaker (species 0.63-0.83). **Decided:**
`escalate_species: [cat, dog, other]` sends such clips straight to Hydrogen with the
reference photos (~1.4 cents each; simulated 19/19, no false Oliver, notify unchanged);
replacing Flash-Lite with Hydrogen for every clip was rejected (5-7x the cost).
Dropped: `/hint` from notif-control. Done 2026-12-12: the T7 runs at 5000M on a USB 3 cable (one
blue port of the Pi does not work at USB 3). Open: using the collected feedback to tune prompts and the chain.
Day-to-day operation: `docs/OPERATIONS.md`.

**Phase 1: MVP pipeline (started 2026-12-08, done)**

Done: SQLite storage (`storage.py`), ingest service (`ingest/service.py`: read-only scans, stability check, archive copy with SHA-256, describe jobs), worker (`processor/worker.py`: thumbnail, throttle, describer chain, notification policy, separate notify job, backoff and dead jobs), service entry point (`python -m blink_describer`, `deploy/systemd/blink-describer.service`).

Decision (2026-12-08): the user-facing side is an installable web app (PWA) for Bruno and his wife (both Android): clip list by day with thumbnails and descriptions, filters, video playback, Web Push for clips that should notify (replacing the ntfy app). Remote access through Cloudflare Tunnel + Cloudflare Access (email one-time code, free up to 50 users, domain ~$11/year): no open router port, works with NordVPN on the phones; the app keeps its own login as a second layer. Trade-off accepted: Cloudflare terminates TLS. A second VPN (Tailscale) conflicted with NordVPN.

Web app (2026-12-08): `blink_describer.web` (FastAPI, server-rendered Jinja2, small vanilla JS, no build step). Timeline by day with thumbnails, descriptions and badges, filters (people, animals, vehicles, notified) and per camera, clip page with video player (HTTP range), Italian UI, light/dark theme, installable (manifest, service worker), Web Push with VAPID (`notifiers/webpush.py`, subscriptions in SQLite, expired ones pruned). Second lock: scrypt password with login rate limiting, signed session cookie (90 days), CSP and anti-CSRF header. Runs as unprivileged `blinkweb` (group `blink`) behind Cloudflare Tunnel; install steps in `docs/PHASE1.md`.

Original Phase 1 plan:
gadget + ingest + processor + describer chain (LM Studio primary, Gemini Flash-Lite fallback) + ntfy push with thumbnail. Idempotency, retries, structured logging, systemd, health check endpoint.

**Phase 2: Viewer**
PWA: timeline, filters, player, FTS search. Retention, optional Drive sync.

**Phase 3: Smart layer**
notif-control `/hint`, rules engine and de-duplication, daily digest notification, natural-language search over descriptions.

## 10. Risks

| Risk | Mitigation |
|---|---|
| SM2 does not work reliably with Pi 4 OTG | Phase 0b first; fallback to blinkpy or a Pi Zero 2 W later |
| Pi 4 reboot drops the USB drive, clips lost | No unattended reboots or auto-updates; manual maintenance windows; future Zero 2 W topology |
| exFAT read while SM2 writes, partial/corrupt reads | Read-only mount per scan, cache drop, size-stability + ffprobe check, never write while gadget is bound |
| SM2 asks to reformat after cleanup | Keep folder skeleton, `gadget down` during deletes, fsck before re-binding |
| Samsung SSD UAS issues on Pi 4 | Check `dmesg`, apply usb-storage quirk if needed |
| Under-voltage (Pi 4 + SSD) | Official 5V/3A PSU, short 3 A rated cable to the splitter, monitor `vcgencmd get_throttled` in the health check |
| Generic splitter quality | Verify no 5V on the data port with a multimeter or USB meter before connecting the SM2 |
| LLM hallucinations | Strict schema, "only what is visible", confidence field, always link to the clip |
| Gaming PC off or busy (gaming), local model unavailable | Health check before each job, queue with max delay, then Gemini fallback; LM Studio JIT model loading may add latency on first call |
| Privacy of home footage | Local model first, paid API tier for fallback (never free tier), Tailscale only, retention limits |

## 11. Open questions

1. Exact Blink camera models.
2. Pi 4 RAM size and which other services already run on it.
3. Network for the Pi 4 at the SM2 location: Ethernet available or Wi-Fi only?
4. ntfy vs Pushover.
5. Is the gaming PC usually on? Decides whether the local describer is primary or occasional.
6. Does LM Studio honour `chat_template_kwargs.enable_thinking=false` sent in the request (`extra_body`)? If yes, the hand-edited chat template can be reverted.

## 12. Working conventions for this repo

- Code, comments, docstrings, commit messages, branch names and docs in English.
- No AI tool listed as author or co-author anywhere (no `Co-Authored-By` trailers, no "Generated with" lines, no session links, no mentions in files).
- Git: work and push directly on `main` (no feature branches). Commit author and committer: `Bruno Pinto <55148471+brunohp89@users.noreply.github.com>` (GitHub noreply address, never a personal email).
- Ask before committing or pushing; ask before any destructive action (deleting clips, wiping or reformatting the backing image, force-push, changing boot config).
- Production-quality code: clear naming, type hints, error handling at I/O boundaries.
