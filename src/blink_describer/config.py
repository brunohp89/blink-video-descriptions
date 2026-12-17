"""Typed configuration loaded from ``config.yaml``.

Secrets never live in this file: describers reference environment variable names
(``api_key_env``) and the values come from ``.env`` or the process environment.
"""

from __future__ import annotations

import re
from datetime import time
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ConfigError(RuntimeError):
    """Raised when the configuration file is missing or invalid."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MediaConfig(_StrictModel):
    """How clips are turned into model input."""

    keyframes: int = Field(default=6, ge=1, le=16)
    keyframe_max_width: int = Field(default=768, ge=128, le=2048)
    # ffmpeg MJPEG quality scale: 2 (best) .. 31 (worst).
    keyframe_jpeg_quality: int = Field(default=4, ge=2, le=31)
    strip_audio: bool = True


class GpuGuardConfig(_StrictModel):
    """Ask the GPU agent on the gaming PC whether local inference is allowed right now.

    Local inference is skipped (and the cloud fallback used) while a listed game runs,
    while the GPU is busy, or when free VRAM is below the threshold.
    """

    url: str  # e.g. http://10.5.0.2:8765/status
    token_env: str | None = "GPU_AGENT_TOKEN"
    timeout_s: float = Field(default=3.0, gt=0)
    # A PC that is on answers a connection on the home network in milliseconds: an
    # offline one is given up on after this, not after timeout_s.
    connect_timeout_s: float = Field(default=1.5, gt=0)
    gpu_index: int = Field(default=0, ge=0)
    # Free VRAM needed to LOAD the model (weights + margin; Qwen3.5-9B uses ~7 GB).
    min_free_vram_mb: int = Field(default=8000, ge=0)
    # Free VRAM required when the model is already loaded (or its state is unknown).
    min_free_vram_loaded_mb: int = Field(default=1000, ge=0)
    max_gpu_util_pct: float = Field(default=30.0, ge=0, le=100)
    # What to do when the agent does not answer: "deny" protects gaming sessions.
    on_unreachable: Literal["deny", "allow"] = "deny"


class OpenAICompatibleConfig(_StrictModel):
    """LM Studio, Ollama or any server exposing the OpenAI chat completions API."""

    kind: Literal["openai_compatible"]
    base_url: str
    model: str
    api_key_env: str | None = "LMSTUDIO_API_KEY"
    timeout_s: float = Field(default=180.0, gt=0)
    health_timeout_s: float = Field(default=5.0, gt=0)
    # Connection part of the health checks (see GpuGuardConfig.connect_timeout_s).
    connect_timeout_s: float = Field(default=1.5, gt=0)
    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=1024, ge=64)
    # Send the JSON schema as ``response_format``. Disable for servers that reject it.
    structured_output: bool = True
    # Extra JSON fields merged into the request body, e.g.
    # {"chat_template_kwargs": {"enable_thinking": false}} (server support varies).
    extra_body: dict[str, Any] | None = None
    gpu_guard: GpuGuardConfig | None = None
    # Pass the top-level ``household`` pet notes to this model.
    use_household: bool = True
    # Send the ``reference_photos`` (the household's own animals) with each clip.
    use_reference_photos: bool = False


class GeminiConfig(_StrictModel):
    """Google Gemini API (AI Studio key, paid tier only)."""

    kind: Literal["gemini"]
    model: str
    input: Literal["video", "keyframes"]
    api_key_env: str = "GEMINI_API_KEY"
    timeout_s: float = Field(default=120.0, gt=0)
    # None = model default. Google recommends 1.0 for Gemini 3 models (lower values
    # may cause looping), so it is not sent unless set explicitly.
    temperature: float | None = Field(default=None, ge=0, le=2)
    # Thinking tokens count against this limit on Gemini 3.x models.
    max_output_tokens: int = Field(default=2048, ge=64)
    video_fps: float | None = Field(default=None, gt=0, le=24)
    media_resolution: Literal["low", "medium", "high"] | None = None
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    # Videos up to this size are sent inline; larger ones go through the Files API.
    inline_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    price_input_per_mtok: float = Field(ge=0)
    price_output_per_mtok: float = Field(ge=0)
    pricing_verified: bool = False
    # Pass the top-level ``household`` pet notes to this model.
    use_household: bool = True
    # Send the ``reference_photos`` (the household's own animals) with each clip.
    use_reference_photos: bool = False


class AnthropicConfig(_StrictModel):
    """Anthropic Claude API on keyframes (Claude takes images, not video). Needs an API
    key from the Claude Console (platform.claude.com), separate from a claude.ai plan."""

    kind: Literal["anthropic"]
    model: str
    api_key_env: str = "ANTHROPIC_API_KEY"
    timeout_s: float = Field(default=120.0, gt=0)
    # Thinking depth (adaptive thinking is always on in current models); thinking tokens
    # are billed as output. None = the model's default.
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = "low"
    max_tokens: int = Field(default=4096, ge=256)
    # Constrain the answer to the description JSON schema (otherwise the prompt asks for
    # JSON and the tolerant parser reads it).
    structured_output: bool = False
    # When the API answers that the prepaid credit is used up, the describer counts as
    # unavailable for this long, so the chain goes on to the next describer at once.
    pause_after_credit_error_h: float = Field(default=12.0, gt=0)
    price_input_per_mtok: float = Field(ge=0)
    price_output_per_mtok: float = Field(ge=0)
    pricing_verified: bool = False
    use_household: bool = True
    use_reference_photos: bool = False


class ReferencePhotosConfig(_StrictModel):
    """Photos of the household's own animals taken by these cameras (day and infrared
    night), sent before each clip to the describers with ``use_reference_photos: true``,
    so that they recognise them (the dachshund was often called a cat). Paths are
    relative to the folder the services run in (/opt/blink-describer)."""

    description: str = "our own dog"
    # The animal's name: when a model recognises it, the summary uses the name ("Oliver
    # attraversa il prato") and any other dog stays "un cane". The animals tag stays dog.
    name: str | None = Field(default=None, min_length=1, max_length=30)
    files: list[Path] = Field(min_length=1, max_length=6)
    max_width: int = Field(default=512, ge=128, le=1024)


DescriberConfig = Annotated[
    OpenAICompatibleConfig | GeminiConfig | AnthropicConfig, Field(discriminator="kind")
]


class CloudConfig(_StrictModel):
    # Home footage is personal data: cloud describers refuse to run until the user
    # confirms the API key belongs to a paid (billing-enabled) project.
    paid_tier_confirmed: bool = False
    # Push alert when the estimated Gemini prepay balance drops below this (USD).
    # Google offers no API to read the balance: the user enters it in the web app's
    # diagnostics tab after each top-up and the spend since then is subtracted.
    low_balance_alert_usd: float = Field(default=1.0, ge=0)


class NotificationPolicyConfig(_StrictModel):
    """When a described clip triggers a push notification."""

    on_people_outside: bool = True
    on_vehicles: bool = True
    on_package: bool = True
    on_unusual: bool = True
    on_animals: bool = True
    # People seen inside the house notify only in this local-time window (evening and
    # night). The window may wrap past midnight. Quote the values in YAML ("18:00").
    indoor_people_from: time = time(18, 0)
    indoor_people_until: time = time(6, 0)
    # Indoor people on a clip without a timestamp: notify (safe default) or skip.
    indoor_people_unknown_time: Literal["notify", "skip"] = "notify"
    # Clips of the same camera notified within this many seconds of the previous one
    # update the same phone notification ("Deck 15:12 · 3 clip"), silently unless they
    # bring a new reason (e.g. a person after an animal). 0 = one notification per clip.
    group_window_s: int = Field(default=180, ge=0)


class ThrottleLimits(_StrictModel):
    window_s: int = Field(default=600, ge=1)
    max_clips: int = Field(default=3, ge=1)


class ThrottleConfig(_StrictModel):
    """Per-camera burst limit for paid analysis (see ``rules/throttle.py``)."""

    enabled: bool = True
    window_s: int = Field(default=600, ge=1)
    max_clips: int = Field(default=3, ge=1)
    # cloud: throttled clips may still use the free local model; all: no description.
    applies_to: Literal["cloud", "all"] = "cloud"
    per_camera: dict[str, ThrottleLimits] = Field(default_factory=dict)

    def limits_for(self, camera: str) -> ThrottleLimits:
        return self.per_camera.get(camera) or ThrottleLimits(
            window_s=self.window_s, max_clips=self.max_clips
        )


class PipelineConfig(_StrictModel):
    """Describers tried in order for each clip (see ``describers/chain.py``)."""

    chain: list[str] = Field(min_length=1)
    # When a clip is passed on to the next describer:
    #   no_notify: the answer would not trigger a notification (default, safest)
    #   quiet:     the describer saw nothing at all
    #   never:     the first valid answer is final
    escalate_when: Literal["no_notify", "quiet", "never"] = "no_notify"
    # Species the cheaper describers often get wrong: when one of them reports any of
    # these, the clip goes straight to the last (strongest) describer even if it would
    # notify. Round 6: Flash-Lite called the household dachshund a cat in 10 of 19 clips,
    # Hydrogen with the reference photos got all 19 right. Empty: off.
    escalate_species: list[str] = Field(default_factory=list)

    @field_validator("escalate_species")
    @classmethod
    def _lower_species(cls, value: list[str]) -> list[str]:
        return [v.strip().lower() for v in value if v.strip()]

    @model_validator(mode="before")
    @classmethod
    def _legacy_escalate_flag(cls, data: object) -> object:
        """Accept the older ``escalate_when_quiet: true/false`` key."""
        if isinstance(data, dict) and "escalate_when_quiet" in data:
            data = dict(data)
            legacy = data.pop("escalate_when_quiet")
            data.setdefault("escalate_when", "quiet" if legacy else "never")
        return data


class PathsConfig(_StrictModel):
    """Where the pipeline keeps its files on the SSD."""

    image: Path = Path("/mnt/ssd/blink/usb.img")  # gadget backing image (SM2-owned)
    data_dir: Path = Path("/mnt/ssd/blink-describer")  # archive, database

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "clips"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db.sqlite"


class IngestConfig(_StrictModel):
    interval_s: float = Field(default=10.0, gt=0)
    # A clip is ready when size and mtime are unchanged over this many scans.
    stable_scans: int = Field(default=2, ge=2)
    # While a clip is new or still changing, the next scan comes this soon instead of
    # after interval_s (ffprobe must still read the file before it is archived).
    settle_s: float = Field(default=3.0, gt=0)
    # Older clips (e.g. already on the drive at first start) are archived, not described.
    describe_max_age_h: float = Field(default=24.0, gt=0)
    # No push notification for clips older than this (late processing, backlog).
    notify_max_age_min: float = Field(default=30.0, gt=0)


class StorageConfig(_StrictModel):
    """Weekly cleanup of the gadget image and disk space alerts.

    The cleanup (``blink-cleanup.timer``, Sunday night) deletes from the Sync Module's
    drive the clips older than ``keep_days`` that are already archived on the SSD; the
    archive itself is never touched. Push alerts when the SSD or the gadget image is
    fuller than the thresholds.
    """

    keep_days: int = Field(default=30, ge=1)
    # Wait for this long without new clips before taking the drive away from the SM2.
    quiet_min: float = Field(default=3.0, ge=0)
    max_wait_min: float = Field(default=20.0, ge=0)
    ssd_alert_percent: float = Field(default=85.0, gt=0, le=100)
    image_alert_percent: float = Field(default=90.0, gt=0, le=100)


class SearchConfig(_StrictModel):
    """Natural-language search in the web app ("Chiedi")."""

    # A Gemini describer whose model, API key and prices are reused (Flash-Lite: the
    # question alone is sent, a fraction of a cent each).
    describer: str = "gemini_flash_lite_video"
    daily_limit: int = Field(default=50, ge=0)  # AI questions per day; then keyword search
    # Also have Flash-Lite write an articulated answer from the matching descriptions
    # (text only, about $0.001 per question). The day-by-day summary is always free.
    answer: bool = True


class HealthConfig(_StrictModel):
    """Alerts for failures that would otherwise be silent, and the external heartbeat."""

    ai_failing_min: int = Field(default=30, ge=5)
    no_clips_hours: int = Field(default=24, ge=1)
    # healthchecks.io (or compatible) ping URL, from .env: the watchdog pings it every
    # 5 minutes, or its /fail address with the problems; when the pings stop (Pi off,
    # no internet) the service alerts by email/Telegram. Unset: no heartbeat.
    heartbeat_url_env: str = "HEALTHCHECK_URL"
    # The Raspberry Pi itself (pihealth.py): power, heat, memory, SD card, disk errors.
    pi_checks: bool = True
    pi_temp_c: float = Field(default=75.0, ge=50, le=90)  # for 10 min (throttles at 80-85)
    # Critical: pushed at once (the firmware starts slowing the Pi 4 down at 80 °C).
    pi_temp_critical_c: float = Field(default=80.0, ge=55, le=95)
    pi_mem_free_percent: float = Field(default=10.0, ge=1, le=50)  # for 15 min
    pi_root_percent: float = Field(default=90.0, ge=50, le=99)  # SD card usage
    pi_usb_resets_24h: int = Field(default=3, ge=1)  # SSD reconnections in 24 h
    pi_updates_max_days: int = Field(default=7, ge=2)  # automatic updates not run
    pi_reboot_pending_days: int = Field(default=3, ge=1)  # update waiting for a reboot
    # Who gets into the Pi (access.py): SSH, TeamViewer and web app logins, open ports.
    access_checks: bool = True
    ssh_fail_alert: int = Field(default=5, ge=1)  # failed SSH logins from one address, 24 h
    web_fail_alert: int = Field(default=3, ge=1)  # wrong app passwords in 24 h

    @model_validator(mode="after")
    def _critical_above_warning(self) -> Self:
        if self.pi_temp_critical_c <= self.pi_temp_c:
            raise ValueError("pi_temp_critical_c must be above pi_temp_c")
        return self


DEFAULT_BACKUP_FILES = [
    "/opt/blink-describer/config.yaml",
    "/opt/blink-describer/.env",
    "/opt/blink-describer/web.env",
    "/opt/blink-describer/reference",
    "/etc/systemd/system/cloudflared.service",
    "/etc/cloudflared",
    "/etc/systemd/system/blink-*",
    "/etc/systemd/journald.conf.d",
    "/etc/NetworkManager/system-connections",
    "/etc/fstab",
    "/etc/hostname",
    "/boot/firmware/config.txt",
    "/boot/firmware/cmdline.txt",
]


class BackupConfig(_StrictModel):
    """Daily encrypted backup to Google Drive through rclone (``blink-backup.timer``).

    Every night a snapshot (the settings and secrets in ``files``, and a consistent copy
    of the database) goes to ``<remote>snapshots/<date>/``; snapshots older than
    ``keep_days`` are removed. The clips of the last ``clip_days`` days are mirrored to
    ``<remote>clips/`` (0 = no clips); older ones are removed from Drive, never from the
    SSD. ``remote`` should be an rclone *crypt* remote: Google sees only encrypted data.
    """

    remote: str = "blinkcrypt:"
    files: list[str] = Field(default_factory=lambda: list(DEFAULT_BACKUP_FILES))
    keep_days: int = Field(default=30, ge=1)
    clip_days: int = Field(default=30, ge=0)
    # Clips are skipped (settings and database still go) when Drive has less free space.
    min_free_gb: float = Field(default=2.0, ge=0)
    alert_after_days: int = Field(default=3, ge=1)
    bwlimit: str | None = None  # rclone --bwlimit, e.g. "2M" to spare the home upload
    staging_dir: Path = Path("/mnt/ssd/blink-backup")  # root only: holds secrets briefly
    rclone: str = "rclone"

    @field_validator("remote")
    @classmethod
    def _remote(cls, value: str) -> str:
        if ":" not in value:
            raise ValueError('an rclone remote such as "blinkcrypt:"')
        return value if value.endswith((":", "/")) else value + "/"


class DigestConfig(_StrictModel):
    """Evening push with the day in numbers (no model call, free)."""

    enabled: bool = True
    at: time = time(21, 30)  # local time; quote it in YAML ("21:30")


class WorkerConfig(_StrictModel):
    poll_s: float = Field(default=2.0, gt=0)
    max_attempts: int = Field(default=8, ge=1)
    backoff_base_s: float = Field(default=30.0, gt=0)
    backoff_max_s: float = Field(default=3600.0, gt=0)
    thumbnail_width: int = Field(default=640, ge=160, le=1920)


_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


class PresenceConfig(_StrictModel):
    """Who is home, from the phones seen on the home Wi-Fi (ARP scan by the Pi).

    ``observe`` only records presence (shown in the web app's Diagnostica tab) so it
    can be checked against reality; ``active`` also uses it: with someone home, a clip
    that would not notify and shows people inside stops before the stronger (paid)
    describers, and with nobody home people inside always notify.
    """

    mode: Literal["off", "observe", "active"] = "observe"
    # Name -> MAC address on the home Wi-Fi (Android: Wi-Fi > home network > details;
    # the randomised MAC is fixed per network).
    phones: dict[str, str] = Field(min_length=1)
    interface: str | None = None  # default: the interface of the default route
    scan_interval_s: float = Field(default=60.0, ge=15)
    # A phone counts as home for this long after it was last seen (sleeping phones do
    # not always answer).
    home_grace_min: float = Field(default=20.0, gt=0)
    # Someone home: a clip with only people inside (any time) or nothing at all (outside
    # the evening/night window) stops at the first describer instead of going on.
    skip_escalation_when_home: bool = True
    notify_indoor_when_away: bool = True

    @field_validator("phones")
    @classmethod
    def _normalise_macs(cls, phones: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for name, mac in phones.items():
            norm = mac.strip().lower().replace("-", ":")
            if not _MAC.match(norm):
                raise ValueError(f"presence.phones.{name}: {mac!r} is not a MAC address")
            out[name] = norm
        return out


class WebConfig(_StrictModel):
    """The installable web app (PWA) served by the Pi behind Cloudflare Tunnel + Access."""

    # Public address (Cloudflare hostname), used in notification links.
    base_url: str = "https://blink.example.com"
    host: str = "127.0.0.1"  # only cloudflared on the Pi talks to the app
    port: int = Field(default=8080, ge=1, le=65535)
    title: str = "Blink"
    # Secrets in .env: scrypt hash of the app password, cookie signing key, VAPID key.
    password_hash_env: str = "WEB_PASSWORD_HASH"
    session_secret_env: str = "WEB_SESSION_SECRET"
    vapid_private_key_env: str = "WEB_VAPID_PRIVATE_KEY"
    vapid_subject: str = "mailto:admin@example.com"
    session_days: int = Field(default=90, ge=1, le=400)
    # Names offered by "Chi sei?" (each phone picks one, to sign its ratings). Empty:
    # the names of presence.phones.
    people: list[str] = Field(default_factory=list)
    page_size: int = Field(default=60, ge=10, le=500)


class Phase0aConfig(_StrictModel):
    backends: list[str] = Field(min_length=1)


class AppConfig(_StrictModel):
    timezone: str = "America/New_York"
    cameras: dict[str, str] = Field(default_factory=dict)
    # Free text given to the models about the household's own pets, e.g.
    # "We have a small sandy-coloured terrier that often goes on the deck and patio."
    household: str | None = None
    # Free text on how to tell apart the animal species seen around the house (looks,
    # size against objects of the scene, movement). Given to every model. Write it as an
    # identification guide, never as "these animals come here often" (that primes them).
    animal_guide: str | None = None
    reference_photos: ReferencePhotosConfig | None = None
    media: MediaConfig = Field(default_factory=MediaConfig)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    notifications: NotificationPolicyConfig = Field(default_factory=NotificationPolicyConfig)
    pipeline: PipelineConfig | None = None
    throttle: ThrottleConfig = Field(default_factory=ThrottleConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    backup: BackupConfig | None = None
    search: SearchConfig | None = None
    web: WebConfig | None = None
    presence: PresenceConfig | None = None
    describers: dict[str, DescriberConfig] = Field(min_length=1)
    phase0a: Phase0aConfig

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"unknown time zone {value!r} (or no time zone database: install tzdata)"
            ) from exc
        return value

    @model_validator(mode="after")
    def _backends_exist(self) -> Self:
        missing = [name for name in self.phase0a.backends if name not in self.describers]
        if missing:
            raise ValueError(f"phase0a.backends not defined under describers: {missing}")
        if self.pipeline is not None:
            missing = [name for name in self.pipeline.chain if name not in self.describers]
            if missing:
                raise ValueError(f"pipeline.chain not defined under describers: {missing}")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def camera_location(self, camera: str | None) -> str | None:
        if camera is None:
            return None
        return self.cameras.get(camera) or self.cameras.get(camera.lower())


def load_config(path: Path) -> AppConfig:
    """Read and validate a YAML configuration file."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}:\n{exc}") from exc
