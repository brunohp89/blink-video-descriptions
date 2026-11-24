# blink-describer

Self-hosted pipeline for Blink cameras without a subscription. A Raspberry Pi 4 acts as the USB drive of the Sync Module 2 (Local Storage mode), picks up new motion clips, asks a multimodal LLM for a short Italian description plus structured tags, and pushes a notification with a thumbnail to the phone. Clips and descriptions are archived and searchable from a PWA over Tailscale.

The full design, constraints and milestones are in [docs/PROJECT_BRIEF.md](docs/PROJECT_BRIEF.md).

## Status

| Phase | Scope | State |
|---|---|---|
| 0a | AI spike: compare local Gemma 4 (LM Studio) vs Gemini on real clips | **Script ready** |
| 0b | USB gadget spike: Pi 4 + splitter + SM2 | Waiting for hardware |
| 1 | MVP pipeline: gadget, ingest, processor, describer chain, ntfy | Not started |
| 2 | Viewer PWA, retention | Not started |
| 3 | `/hint` from notif-control, rules, digest, NL search | Not started |

## Layout

```
src/blink_describer/
  config.py          # typed config.yaml loader
  clips.py           # SM2 clip path parsing (camera, UTC timestamp)
  media.py           # ffprobe, keyframe extraction, audio stripping
  describers/        # Describer protocol, prompt, schema, LM Studio and Gemini backends
  gadget/ ingest/ sources/ processor/ prefilter/ notifiers/ rules/ ui/   # Phase 1+
experiments/
  phase0a_describe.py
deploy/              # boot snippets, systemd units, scripts (Phase 0b/1)
tests/
docs/PROJECT_BRIEF.md
```

## Setup

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), `ffmpeg` and `ffprobe` on `PATH`.

```bash
uv sync
cp config.example.yaml config.yaml
cp .env.example .env
```

Fill `.env` with `LMSTUDIO_API_KEY` and `GEMINI_API_KEY`, then edit `config.yaml`: LM Studio `base_url` and exact model ID, camera names and locations. `config.yaml` and `.env` are git-ignored.

Cloud describers refuse to run until `cloud.paid_tier_confirmed: true`: set it only after checking that the Gemini API key belongs to a billing-enabled project. Free-tier inputs may be used by Google to improve its products, and home footage is personal data.

## Phase 0a

1. Copy ~20 real clips from the SM2 USB stick into a folder. Keep the `blink/YY-MM/YY-MM-DD/` structure if possible: the date comes from the folder name, the time and camera from the file name. Include some false positives (wind, light, shadows).
2. Check that every backend is reachable and every model ID exists. This validates the LM Studio token, that Gemma is listed, and the `gemini-4-hydrogen` model ID:

   ```bash
   uv run python experiments/phase0a_describe.py --check
   ```

   LM Studio vision support is not covered by `--check`: run one clip with `--backends lmstudio_pc --limit 1` first. If it fails on images, load the model's `mmproj` (vision projector) file in LM Studio.
3. Run the comparison:

   ```bash
   uv run python experiments/phase0a_describe.py --clips ~/blink-sample --save-keyframes
   ```

   Output: `results/phase0a_<timestamp>.csv` (one row per clip x backend: summary, tags, status, attempts, latency, input/output/thinking tokens, cost) and a per-backend summary table with p50/p90 latency, cost per clip and a monthly projection at 50 clips/day. `--save-keyframes` stores the frames sent to keyframe backends, to judge descriptions by eye.

Backends defined in `config.example.yaml`:

| Backend | Model | Input |
|---|---|---|
| `lmstudio_pc` | Gemma 4 26B-A4B on LM Studio | keyframes |
| `gemini_flash_lite_video` | `gemini-3.1-flash-lite` | native video, audio stripped |
| `gemini_flash_lite_frames` | `gemini-3.1-flash-lite` | same keyframes as Gemma |
| `gemini_hydrogen_video` | `gemini-4-hydrogen` | native video, audio stripped |
| `gemini_hydrogen_frames` | `gemini-4-hydrogen` | same keyframes as Gemma |

The keyframe variants isolate the model effect from the input-format effect. Run a subset with `--backends lmstudio_pc,gemini_flash_lite_frames`.

Every describer uses the same prompt and JSON schema. Invalid output is retried once. Tags (`vehicles`, `animals`) are English lowercase nouns for consistent filtering. The summary is in Italian.

## Development

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use synthetic clips generated with ffmpeg and mocked APIs: no real footage and no network calls.
