"""FastAPI web app served on the Pi (127.0.0.1) and published through Cloudflare Tunnel.

Pages are rendered on the server (Jinja2) with a little JavaScript for the service
worker and push subscription, so the app stays light on old phones and needs no build
step. Every page, clip and image requires the app login; only the login page, the
manifest, the service worker, static assets and the health check are public (they
contain nothing private and sit behind Cloudflare Access anyway).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from blink_describer.billing import estimate_balance
from blink_describer.config import AppConfig, ConfigError, GeminiConfig
from blink_describer.disk import Usage, image_usage, ssd_usage
from blink_describer.nlsearch import (
    Answer,
    GeminiInterpreter,
    Interpretation,
    InterpretError,
    SearchFilters,
    answer_lines,
    apply_filters,
    describe_filters,
    explain_no_results,
    keywords,
    summary_by_day,
)
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.notifiers.webpush import WebPushNotifier, public_key_from_private
from blink_describer.pihealth import throttled_labels
from blink_describer.presence import PresenceIndex, presence_at, stays
from blink_describer.rules.policy import decide, in_time_window
from blink_describer.storage import (
    ClipView,
    Database,
    FeedbackFacts,
    FeedbackRecord,
    PushSubscription,
    utc_now,
)
from blink_describer.web.auth import LoginLimiter, verify_password

OFF_TOPIC = (
    "Rispondo solo a domande sulle clip delle telecamere, "
    'es. "chi è passato in giardino ieri sera?".'
)
NOT_UNDERSTOOD = (
    "Non ho capito cosa cercare nelle clip: aggiungi quando, dove o cosa, "
    'es. "persone sul vialetto stamattina".'
)

logger = logging.getLogger(__name__)

HERE = Path(__file__).parent
KINDS = {
    "persone": "Persone",
    "animali": "Animali",
    "veicoli": "Veicoli",
    "notificati": "Notificati",
}
_WEEKDAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
_MONTHS = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
]  # fmt: skip
_ANIMALS_IT = {
    "dog": "cane", "cat": "gatto", "deer": "cervo", "squirrel": "scoiattolo",
    "chipmunk": "tamia", "rabbit": "coniglio", "raccoon": "procione", "opossum": "opossum",
    "skunk": "puzzola", "fox": "volpe", "coyote": "coyote", "groundhog": "marmotta",
    "bird": "uccello", "other": "animale",
}  # fmt: skip
_CSP = (
    "default-src 'self'; img-src 'self' data:; media-src 'self'; script-src 'self'; "
    "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
    "form-action 'self'"
)


PERIODS = {
    "oggi": "Oggi",
    "7giorni": "7 giorni",
    "mese": "Questo mese",
    "tutto": "Sempre",
}


class SubscriptionIn(BaseModel):
    endpoint: str
    keys: dict[str, str]


class PushPrefsIn(BaseModel):
    endpoint: str = Field(max_length=2000)
    digest: bool | None = None  # None: only read the current preferences
    system: bool | None = None


class WhoIn(BaseModel):
    name: str = Field(max_length=40)  # "" forgets the choice


class FeedbackIn(BaseModel):
    correct: bool
    copy_from: str | None = Field(default=None, max_length=40)  # agree with this person
    people_outside: int = Field(default=0, ge=0, le=50)
    people_inside: int = Field(default=0, ge=0, le=50)
    animals: list[str] = Field(default_factory=list, max_length=20)
    vehicles: bool = False
    package: bool = False
    unusual: bool = False
    note: str | None = Field(default=None, max_length=1000)


class PauseIn(BaseModel):
    camera: str | None = None  # None: every camera
    paused: bool


class BalanceIn(BaseModel):
    amount_usd: float = Field(ge=0, le=100_000)


@dataclass(frozen=True)
class PhonePresence:
    name: str
    home: bool
    last_seen: datetime | None  # local time
    stays: list[tuple[datetime, datetime | None]]  # local times, last 24 h


@dataclass(frozen=True)
class PresenceSummary:
    mode: str
    phones: list[PhonePresence]
    scans_24h: int
    # Clips of the period: people only inside, someone home, escalated past the first
    # describer that saw them (observe mode: what 'active' would have stopped).
    would_stop: int
    would_stop_cost: float
    stopped: int  # active mode: clips the chain stopped because someone was home
    nobody_home_indoor: int  # people inside while nobody was home


def facts_of(description: dict[str, object] | None) -> FeedbackFacts:
    """The facts a model reported, in the feedback's terms."""
    desc = description or {}

    def number(key: str) -> int:
        value = desc.get(key)
        return value if isinstance(value, int) else 0

    animals = desc.get("animals")
    return FeedbackFacts(
        people_outside=number("people_count"),
        people_inside=number("people_indoor_visible"),
        animals=tuple(str(a) for a in animals) if isinstance(animals, list) else (),
        vehicles=bool(desc.get("vehicles")),
        package=bool(desc.get("package")),
        unusual=bool(desc.get("unusual")),
    )


@dataclass(frozen=True)
class FeedbackSummary:
    rated: int
    correct: int
    by_model: list[tuple[str, int, int]]  # label, rated, correct
    recent_wrong: list[tuple[FeedbackRecord, datetime, str]]  # record, local time, model


FEEDBACK_CSV_FIELDS = [
    "clip", "people_outside", "people_inside", "animals", "vehicles", "package", "unusual",
    "notes", "verdict", "camera", "recorded_at_local", "provider", "model", "model_summary",
    "chain_path", "feedback_at", "author",
]  # fmt: skip


MAX_PHONES = 10
# Web Push services of Chrome/Android, Firefox, Safari and Edge: subscriptions pointing
# anywhere else are refused (the Pi would otherwise POST to any https URL).
PUSH_HOSTS = (
    "fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com",
    "notify.windows.com",
)  # fmt: skip


def push_service_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


@dataclass(frozen=True)
class PauseState:
    everything: bool
    cameras: list[tuple[str, bool]]  # every known camera and whether it is paused

    @property
    def paused_names(self) -> list[str]:
        return [name for name, paused in self.cameras if paused]

    @property
    def any(self) -> bool:
        return self.everything or bool(self.paused_names)


def download_name(camera: str | None, local: datetime) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", camera or "camera").strip("-") or "camera"
    return f"{safe}_{local:%Y-%m-%d_%H-%M-%S}.mp4"


@dataclass(frozen=True)
class IndoorNow:
    """What happens right now to a clip that shows only people inside the house."""

    presence: str  # "home", "away", "unknown" or "off"
    home_names: list[str]
    mode: str  # presence mode, "off" when not configured
    notify: bool
    hydrogen: bool  # goes on to the stronger (paid) model
    why: str
    empty_hydrogen: bool = True  # an empty clip goes on to the stronger model


def indoor_now(
    config: AppConfig, someone_home: bool | None, home_names: list[str], local: datetime
) -> IndoorNow:
    """Apply the same rules as the chain and the worker to a 'people inside only' clip."""
    presence = config.presence
    mode = presence.mode if presence is not None else "off"
    active = presence is not None and mode == "active"
    nobody_home = active and presence is not None and presence.notify_indoor_when_away
    nobody_home = nobody_home and someone_home is False
    notify = decide(
        config.notifications,
        people_outside=0,
        people_inside=1,
        has_vehicles=False,
        has_animals=False,
        package=False,
        unusual=False,
        recorded_at_local=local,
        nobody_home=nobody_home,
    ).notify
    pipeline = config.pipeline
    escalates = pipeline is not None and pipeline.escalate_when == "no_notify"
    escalates = escalates and pipeline is not None and len(pipeline.chain) > 1
    home_stop = (
        active and presence is not None and presence.skip_escalation_when_home and someone_home
    )
    hydrogen = bool(escalates and not notify and not home_stop)
    n = config.notifications
    night = in_time_window(local.time(), n.indoor_people_from, n.indoor_people_until)
    empty_hydrogen = bool(escalates and not (home_stop and not night))
    window = f"{n.indoor_people_from:%H:%M}-{n.indoor_people_until:%H:%M}"
    if nobody_home:
        why = "una persona dentro senza nessuno a casa è sospetta"
    elif notify:
        why = f"fascia serale/notturna ({window})"
    elif home_stop:
        why = f"siete a casa e siamo fuori dalla fascia {window}"
    else:
        why = f"fuori dalla fascia {window}"
        if mode == "observe":
            why += "; la presenza è in prova e non cambia ancora le decisioni"
        elif active and someone_home is None:
            why += "; presenza sconosciuta (nessuna scansione recente)"
    state = {True: "home", False: "away", None: "unknown"}[someone_home] if presence else "off"
    return IndoorNow(state, home_names, mode, notify, hydrogen, why, empty_hydrogen)


@dataclass(frozen=True)
class Badge:
    icon: str
    label: str


def _asset_version() -> str:
    """Content hash of the CSS and JS, appended to their URLs so that phones fetch the
    new files after an update instead of reusing a cached copy."""
    digest = hashlib.sha256()
    for name in ("app.css", "app.js", "nav.js"):
        digest.update((HERE / "static" / name).read_bytes())
    return digest.hexdigest()[:10]


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"{name} is not set (see README, web app setup)")
    return value


def model_label(provider: str | None, model: str | None) -> str | None:
    """Plain-language name of a describer model."""
    if provider is None:
        return None
    if provider == "gemini":
        return "Google Gemini (avanzato)" if "hydrogen" in (model or "") else "Google Gemini"
    if provider == "openai_compatible":
        return "Computer di casa"
    if provider == "anthropic":
        return "Claude"
    return provider


def describer_name(kind: str | None, model: str | None, backend: str) -> str:
    """Name of one describer of the chain: "Computer di casa", "Claude Sonnet",
    "Gemini Flash-Lite", "Gemini Hydrogen"; the config name when unknown."""
    if kind == "openai_compatible":
        return "Computer di casa"
    if kind in ("anthropic", "gemini") and model:
        prefix = "claude-" if kind == "anthropic" else "gemini-"
        words = [w for w in model.removeprefix(prefix).split("-") if not w[:1].isdigit()]
        family = "-".join(w.capitalize() for w in words)
        return f"{'Claude' if kind == 'anthropic' else 'Gemini'} {family}".strip()
    return backend


# What each describer of the chain decided (ChainStep.note), in words.
_STEP_OUTCOMES = {
    "found": "risultato finale",
    "no-notify": "niente da notificare, passa al successivo",
    "quiet": "niente di rilevante, passa al successivo",
    "home": "qualcuno a casa e niente da notificare: si ferma qui",
    "species": "va direttamente all'ultimo modello",
    "skipped": "saltato",
    "unavailable": "non disponibile",
    "throttled": "saltato: tante clip ravvicinate",
    "failed": "errore",
    "no keyframes": "nessun fotogramma",
}


def parse_chain_path(path: str | None) -> list[dict[str, Any]]:
    """``a:found > b:skipped`` -> steps, for clips analysed before chain_steps existed."""
    steps: list[dict[str, Any]] = []
    for part in (path or "").split(" > "):
        backend, sep, note = part.strip().partition(":")
        if sep and backend:
            steps.append({"backend": backend, "note": note})
    return steps


def analysed_by(view: ClipView) -> str | None:
    """Plain-language name of the model that wrote the description."""
    return model_label(view.provider, view.model)


def period_start(period: str, today: date, tz: tzinfo) -> datetime | None:
    """Start (local midnight) of a diagnostics period; None means all time."""
    if period == "oggi":
        first = today
    elif period == "7giorni":
        first = today - timedelta(days=6)
    elif period == "mese":
        first = today.replace(day=1)
    else:
        return None
    return datetime.combine(first, time.min, tz)


def badges(view: ClipView) -> list[Badge]:
    desc = view.description or {}
    out: list[Badge] = []
    if desc.get("people_count"):
        out.append(Badge("👤", f"{desc['people_count']} fuori"))
    if desc.get("people_indoor_visible"):
        out.append(Badge("🏠", f"{desc['people_indoor_visible']} in casa"))
    for animal in desc.get("animals") or []:
        out.append(Badge("🐾", _ANIMALS_IT.get(str(animal), str(animal))))
    if desc.get("vehicles"):
        out.append(Badge("🚗", "veicolo"))
    if desc.get("package"):
        out.append(Badge("📦", "pacco"))
    if desc.get("unusual"):
        out.append(Badge("⚠️", "insolito"))
    return out


def matches_kind(view: ClipView, kind: str | None) -> bool:
    desc = view.description or {}
    if kind == "persone":
        return bool(desc.get("people_count") or desc.get("people_indoor_visible"))
    if kind == "animali":
        return bool(desc.get("animals"))
    if kind == "veicoli":
        return bool(desc.get("vehicles"))
    if kind == "notificati":
        return view.notified
    return True


def day_label(day: date, today: date) -> str:
    if day == today:
        return "Oggi"
    if day == today - timedelta(days=1):
        return "Ieri"
    return f"{_WEEKDAYS[day.weekday()].capitalize()} {day.day} {_MONTHS[day.month - 1]}"


def safe_next(target: str) -> str:
    """Only same-site relative paths (no open redirect through //host or /\\host)."""
    if target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return "/"


Interpreter = Callable[[str, date, Sequence[str]], Interpretation]
Answerer = Callable[[str, Sequence[str]], Answer]


def build_interpreter(config: AppConfig) -> Interpreter | None:
    """The natural-language search model, or None when not configured or not usable."""
    search = config.search
    if search is None:
        return None
    describer = config.describers.get(search.describer)
    if not isinstance(describer, GeminiConfig) or not config.cloud.paid_tier_confirmed:
        logger.warning("natural-language search disabled: needs a paid-tier Gemini describer")
        return None
    try:
        return GeminiInterpreter(describer)
    except InterpretError as exc:
        logger.warning("natural-language search disabled: %s", exc)
        return None


def create_app(
    config: AppConfig,
    now: Callable[[], datetime] = utc_now,
    interpreter: Interpreter | None = None,
    answerer: Answerer | None = None,
) -> FastAPI:
    web = config.web
    if web is None:
        raise ConfigError("the config has no 'web' section")
    password_hash = _require_env(web.password_hash_env)
    session_secret = _require_env(web.session_secret_env)
    vapid_private = os.environ.get(web.vapid_private_key_env)
    vapid_public = public_key_from_private(vapid_private) if vapid_private else None
    tz = config.tz
    db_path = config.paths.db_path
    archive_dir = config.paths.archive_dir.resolve()
    limiter = LoginLimiter()
    people = list(web.people) or (list(config.presence.phones) if config.presence else [])
    all_logins = LoginLimiter(max_failures=20, base_block_s=300.0)
    ask = interpreter if interpreter is not None else build_interpreter(config)
    write: Answerer | None = answerer
    if write is None and isinstance(ask, GeminiInterpreter):
        write = ask.answer
    if config.search is None or not config.search.answer:
        write = None
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(title=web.title, kinds=KINDS, asset_v=_asset_version())

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="blink_session",
        max_age=web.session_days * 24 * 3600,
        same_site="lax",
        https_only=True,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @contextmanager
    def database() -> Iterator[Database]:
        db = Database(db_path)
        try:
            yield db
        finally:
            db.close()

    def logged_in(request: Request) -> bool:
        return request.session.get("auth") == "ok"

    def require_login(request: Request) -> None:
        if not logged_in(request):
            raise HTTPException(status_code=401)

    def require_api(request: Request) -> None:
        require_login(request)
        # A custom header cannot be sent cross-site without a CORS preflight (CSRF guard).
        if request.headers.get("X-Requested-With") != "fetch":
            raise HTTPException(status_code=403)

    def login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", status_code=303)

    def client_key(request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        # Only cloudflared (on this Pi) may tell us the real client address.
        if peer in ("127.0.0.1", "::1"):
            return request.headers.get("CF-Connecting-IP") or peer
        return peer

    def record_login(request: Request, ok: bool) -> None:
        """Keep the attempt for Diagnostica > Accessi (access.py reads them)."""
        peer = request.client.host if request.client else ""
        trusted = peer in ("127.0.0.1", "::1")  # headers only from cloudflared
        headers = request.headers
        country = (headers.get("CF-IPCountry") or "")[:8] if trusted else ""
        email = (headers.get("Cf-Access-Authenticated-User-Email") or "")[:200] if trusted else ""
        try:
            with database() as db:
                db.add_web_login(
                    now(),
                    ok,
                    client_key(request),
                    country=country or None,
                    email=email or None,
                    agent=headers.get("User-Agent"),
                )
        except Exception:  # never block a login because the log could not be written
            logger.exception("recording the login failed")

    def local_today() -> date:
        return now().astimezone(tz).date()

    # --- public ------------------------------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/manifest.webmanifest")
    def manifest() -> JSONResponse:
        return JSONResponse(
            {
                "name": web.title,
                "short_name": web.title,
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#11151b",
                "theme_color": "#11151b",
                "icons": [
                    {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                    {
                        "src": "/static/icon-maskable-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "maskable",
                    },
                ],
            },
            media_type="application/manifest+json",
        )

    @app.get("/sw.js")
    def service_worker() -> FileResponse:
        return FileResponse(
            HERE / "static" / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/login", response_model=None)
    def login_page(request: Request, next: str = "/") -> Response:
        if logged_in(request):
            return RedirectResponse(safe_next(next), status_code=303)
        return templates.TemplateResponse(
            request, "login.html", {"next": next, "error": None, "wait": 0}
        )

    @app.post("/login", response_model=None)
    def login(request: Request, password: str = Form(...), next: str = Form("/")) -> Response:
        key = client_key(request)
        wait = max(limiter.retry_after(key), all_logins.retry_after("*"))
        if wait > 0:
            return templates.TemplateResponse(
                request,
                "login.html",
                {"next": next, "error": "Troppi tentativi.", "wait": int(wait) + 1},
                status_code=429,
            )
        if not verify_password(password, password_hash):
            limiter.failure(key)
            all_logins.failure("*")  # also slows down guesses spread over many addresses
            logger.warning("failed login from %s", key)
            record_login(request, ok=False)
            return templates.TemplateResponse(
                request,
                "login.html",
                {"next": next, "error": "Password errata.", "wait": 0},
                status_code=401,
            )
        limiter.success(key)
        record_login(request, ok=True)
        request.session["auth"] = "ok"
        return RedirectResponse(safe_next(next), status_code=303)

    @app.post("/logout")
    def logout(request: Request) -> RedirectResponse:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # --- pages -------------------------------------------------------------------

    @app.get("/", response_model=None)
    def timeline(
        request: Request,
        day: str | None = None,
        camera: str | None = None,
        kind: str | None = None,
    ) -> Response:
        if not logged_in(request):
            return login_redirect(request)
        today = local_today()
        try:
            selected = date.fromisoformat(day) if day else today
        except ValueError:
            selected = today
        start = datetime.combine(selected, time.min, tz)
        end = start + timedelta(days=1)
        kind = kind if kind in KINDS else None
        with database() as db:
            views = db.clip_views(start, end, camera or None, limit=web.page_size * 10)
            cameras = db.cameras()
            indoor = current_indoor(db)
            pause = pause_state(db)
        views = [v for v in views if matches_kind(v, kind)]

        def link(**changes: str | None) -> str:
            params = {"day": selected.isoformat(), "camera": camera, "kind": kind}
            params.update(changes)
            query = urlencode({k: v for k, v in params.items() if v})
            return f"/?{query}" if query else "/"

        return templates.TemplateResponse(
            request,
            "timeline.html",
            {
                "clips": [(v, v.recorded_at_utc.astimezone(tz), badges(v)) for v in views],
                "day_label": day_label(selected, today),
                "prev_link": link(day=(selected - timedelta(days=1)).isoformat()),
                "next_link": link(day=(selected + timedelta(days=1)).isoformat())
                if selected < today
                else None,
                "today_link": link(day=None) if selected != today else None,
                "cameras": cameras,
                "camera": camera,
                "kind": kind,
                "link": link,
                "push_ready": vapid_public is not None,
                "tab": "video",
                "indoor": indoor,
                "pause": pause,
            },
        )

    @app.get("/cerca", response_model=None)
    def search(request: Request, q: str = "", camera: str | None = None, ai: int = 0) -> Response:
        if not logged_in(request):
            return login_redirect(request)
        # A paid call: never because another site linked here (browsers say where a
        # navigation comes from; "none" is a typed URL or a bookmark).
        if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            ai = 0
        query = " ".join(q.split())[:200]
        terms = keywords(query)
        limit = 100
        understood: str | None = None
        ai_error: str | None = None
        reply: str | None = None
        notice: str | None = None  # the question was not searched: say why
        no_results: str | None = None  # nothing matched: say what was checked (free)
        with database() as db:
            cameras = db.cameras()
            views: list[ClipView] = []
            if ai and ask is not None and query and not ai_quota_left(db):
                ai_error = "Limite giornaliero di ricerche AI raggiunto: risultati per parole."
            elif ai and ask is not None and query:
                try:
                    answer = ask(query, local_today(), known_cameras(db))
                    db.add_extra_cost("search", answer.cost_usd, now())
                    filters = answer.filters.with_species_from_words()
                    if camera:
                        filters = filters.model_copy(update={"cameras": [camera]})
                    # No list of every clip and no paid answer for a question that is
                    # off topic or that sets no filter.
                    if filters.off_topic:
                        notice = OFF_TOPIC
                    elif filters.is_empty():
                        notice = NOT_UNDERSTOOD
                    else:
                        views = apply_filters(db, filters, tz, known_cameras(db), limit=limit)
                        understood = describe_filters(filters)
                        if not views:
                            no_results = explain_no_results(db, filters, tz, known_cameras(db))
                except InterpretError as exc:
                    logger.warning("natural-language search failed: %s", exc)
                    ai_error = "La ricerca AI non è disponibile ora: risultati per parole chiave."
                if understood is not None and views and write is not None:
                    try:
                        written = write(query, answer_lines(views, tz))
                        db.add_extra_cost("answer", written.cost_usd, now())
                        reply = written.text
                    except InterpretError as exc:
                        logger.warning("search answer failed: %s", exc)
            if understood is None and notice is None and terms:
                views = db.search_clips(terms, camera or None, limit=limit)
                if not views:
                    plain = SearchFilters(words=terms, cameras=[camera] if camera else [])
                    no_results = explain_no_results(db, plain, tz, known_cameras(db))

        def link(cam: str | None) -> str:
            params = {"q": query, "camera": cam, "ai": "1" if understood else None}
            return "/cerca?" + urlencode({k: v for k, v in params.items() if v})

        return templates.TemplateResponse(
            request,
            "search.html",
            {
                "tab": "cerca",
                "q": query if terms else "",
                "camera": camera,
                "cameras": cameras,
                "link": link,
                "limit": limit,
                "clips": [(v, v.recorded_at_utc.astimezone(tz), badges(v)) for v in views],
                "ai_ready": ask is not None,
                "understood": understood,
                "ai_error": ai_error,
                "reply": reply,
                "notice": notice,
                "no_results": no_results,
                "summary": summary_by_day(views, tz) if views else [],
            },
        )

    @app.get("/clip/{clip_id}", response_model=None)
    def clip_page(request: Request, clip_id: int) -> Response:
        if not logged_in(request):
            return login_redirect(request)
        with database() as db:
            view = db.clip_view(clip_id)
            chain_steps = db.latest_chain_steps(clip_id)
            pending = db.job_status(clip_id, "describe_now") in ("pending", "running")
            current_id = db.latest_description_id(clip_id)
            ratings = db.feedback_by_author(clip_id, current_id)
            previous = db.latest_feedback(clip_id) if not ratings else None
        if view is None:
            raise HTTPException(status_code=404)
        local = view.recorded_at_utc.astimezone(tz)
        who = me(request)
        mine = next((r for r in ratings if r.author == who), None)
        if previous is not None and previous.description_id == current_id:
            previous = None
        prefill = (
            mine.facts if mine is not None and not mine.correct else facts_of(view.description)
        )
        return templates.TemplateResponse(
            request,
            "clip.html",
            {
                "clip": view,
                "describe_pending": pending,
                "ratings": [(r, r.created_at.astimezone(tz)) for r in ratings],
                "mine": mine,
                "previous": previous,
                "who": who,
                "people": people,
                "prefill": prefill,
                "animal_options": [
                    (key, label, key in prefill.animals) for key, label in _ANIMALS_IT.items()
                ],
                # Any clip already processed once (described or not) can be (re)analysed.
                "can_describe": view.chain_path is not None,
                "local": local,
                "day_label": day_label(local.date(), local_today()),
                "badges": badges(view),
                "analysed_by": analysed_by(view),
                "chain": chain_view(view, chain_steps),
                "back": f"/?day={local.date().isoformat()}",
            },
        )

    @app.get("/diagnostica", response_model=None)
    def diagnostics(request: Request, periodo: str = "mese") -> Response:
        if not logged_in(request):
            return login_redirect(request)
        period = periodo if periodo in PERIODS else "mese"
        today = local_today()
        start = period_start(period, today, tz)
        with database() as db:
            usage = db.usage_by_model(start)
            extras = db.extra_costs_summary(start)
            local_skipped = db.count_chain_note("unavailable", start)
            notified = db.notification_count(start)
            queue = db.queue_stats()
            last_clip = db.last_clip_at()
            phones = db.push_subscription_count()
            estimate = estimate_balance(db)
            month_cost = db.monthly_cost(now())
            presence = presence_summary(db, start)
            indoor = current_indoor(db)
            pause = pause_state(db)
            feedback = feedback_summary(db, start)
            image = image_usage(db)
            cleanup_raw = db.get_setting("cleanup_last")
            backup_raw = db.get_setting("backup_last")
            pi_raw = db.get_setting("pi_status")
            access_raw = db.get_setting("access_status")
            reboot_raw = db.get_setting("reboot_last")
            upgrade_raw = db.get_setting("full_upgrade_last")
        rows = [
            (model_label(u.provider, u.model) or "Non analizzate (pausa o clip ravvicinate)", u)
            for u in usage
        ]
        return templates.TemplateResponse(
            request,
            "diagnostics.html",
            {
                "tab": "diagnostica",
                "periods": PERIODS,
                "period": period,
                "rows": rows,
                "total_clips": sum(u.clips for u in usage),
                "total_cost": sum(u.cost_usd for u in usage) + sum(c for _, c in extras.values()),
                "searches": extras.get("search", (0, 0.0))[0],
                "search_cost": sum(c for _, c in extras.values()),
                "local_skipped": local_skipped,
                "notified": notified,
                "queue": queue,
                "last_clip": last_clip.astimezone(tz) if last_clip else None,
                "phones": phones,
                "estimate": estimate,
                "entered_local": estimate.entered_at.astimezone(tz) if estimate else None,
                "threshold": config.cloud.low_balance_alert_usd,
                "month_cost": month_cost,
                "presence": presence,
                "indoor": indoor,
                "pause": pause,
                "feedback": feedback,
                "space": space_rows(ssd_usage(config.paths.data_dir), image),
                "cleanup": cleanup_view(cleanup_raw),
                "backup": cleanup_view(backup_raw) if config.backup else None,
                "backup_on": config.backup is not None,
                "pi": pi_view(pi_raw),
                "access": access_view(access_raw),
                "pi_temp_warn": config.health.pi_temp_c,
                "reboot": cleanup_view(reboot_raw),
                "upgrade": cleanup_view(upgrade_raw),
                "backup_cfg_clip_days": config.backup.clip_days if config.backup else 0,
                "keep_days": config.storage.keep_days,
                "digest_at": config.digest.at.strftime("%H:%M")
                if config.digest.enabled
                else "disattivato",
            },
        )

    def feedback_summary(db: Database, start: datetime | None) -> FeedbackSummary:
        records = db.feedback_list(start)
        by_model: dict[str, list[int]] = {}
        for r in records:
            label = model_label(r.provider, r.model) or "?"
            counts = by_model.setdefault(label, [0, 0])
            counts[0] += 1
            counts[1] += int(r.correct)
        wrong = [
            (
                r,
                (r.recorded_at_utc or r.created_at).astimezone(tz),
                model_label(r.provider, r.model) or "?",
            )
            for r in records
            if not r.correct
        ]
        return FeedbackSummary(
            rated=len(records),
            correct=sum(r.correct for r in records),
            by_model=[(label, n, ok) for label, (n, ok) in sorted(by_model.items())],
            recent_wrong=wrong[:10],
        )

    def space_rows(ssd: Usage | None, image: Usage | None) -> list[tuple[str, Usage, str, bool]]:
        storage = config.storage
        rows = []
        if ssd is not None:
            rows.append(("Disco SSD (archivio)", ssd, "", ssd.percent >= storage.ssd_alert_percent))
        if image is not None:
            when = f"letto alle {image.at.astimezone(tz):%H:%M}" if image.at else ""
            alert = image.percent >= storage.image_alert_percent
            rows.append(("Chiavetta del Sync Module", image, when, alert))
        return rows

    def cleanup_view(raw: str | None) -> dict[str, object] | None:
        if not raw:
            return None
        try:
            data: dict[str, object] = json.loads(raw)
            data["local"] = datetime.fromisoformat(str(data["at"])).astimezone(tz)
        except (ValueError, KeyError):
            return None
        return data

    def pi_view(raw: str | None) -> dict[str, object] | None:
        """The last Raspberry Pi snapshot (written by the health monitor every 5 min)."""
        data = cleanup_view(raw)
        if data is None:
            return None
        flags = data.get("throttled")
        data["flags"] = throttled_labels(flags if isinstance(flags, int) else None)
        for key in ("temp_min_24h", "temp_max_24h"):  # older snapshots lack them
            data.setdefault(key, None)
        return data

    def access_view(raw: str | None) -> dict[str, object] | None:
        """The last access snapshot (access.py, every 5 min), times in local time."""
        data = cleanup_view(raw)
        if data is None:
            return None
        logins = data.get("logins")
        for login in logins if isinstance(logins, list) else []:
            try:
                login["local"] = datetime.fromisoformat(str(login["at"])).astimezone(tz)
            except (ValueError, KeyError, TypeError):
                login["local"] = None
        return data

    def chain_view(
        view: ClipView, recorded: list[dict[str, Any]] | None
    ) -> list[dict[str, object]]:
        """Every describer the clip went through, in order, for the clip page."""
        steps = recorded if recorded is not None else parse_chain_path(view.chain_path)
        if recorded is None and steps and view.backend:
            # Older analyses: only the path was kept; the final one is the describer
            # that wrote the description.
            for step in reversed(steps):
                if step["backend"] == view.backend:
                    # Its model was kept with the description, even if it has left
                    # the configuration since.
                    step.update(final=True, provider=view.provider, model=view.model)
                    break
        out: list[dict[str, object]] = []
        for step in steps:
            backend = str(step.get("backend", ""))
            cfg = config.describers.get(backend)
            kind = str(step.get("provider") or (cfg.kind if cfg is not None else "")) or None
            model = str(step.get("model") or (cfg.model if cfg is not None else "")) or None
            note = str(step.get("note", ""))
            outcome = _STEP_OUTCOMES.get(note, note)
            animals = [str(a) for a in step.get("animals") or []]
            if note == "species" and animals:
                names = ", ".join(_ANIMALS_IT.get(a, a) for a in animals)
                outcome = f"vede {names}: {outcome}"
            if note == "failed" and step.get("error"):
                outcome = f"errore: {str(step['error'])[:160]}"
            cost = step.get("cost_usd")
            latency = step.get("latency_ms")
            out.append(
                {
                    "name": describer_name(kind, model, backend),
                    "outcome": outcome,
                    "ran": note not in ("skipped", "unavailable", "throttled", "no keyframes"),
                    "final": bool(step.get("final")),
                    "summary": step.get("summary"),
                    "cost": float(cost) if isinstance(cost, int | float) and cost else None,
                    "seconds": latency / 1000 if isinstance(latency, int | float) else None,
                }
            )
        return out

    def ai_quota_left(db: Database) -> bool:
        """Count today's AI searches; False once the daily limit is reached."""
        limit = config.search.daily_limit if config.search else 0
        key = f"ai_searches:{local_today().isoformat()}"
        used = int(db.get_setting(key) or 0)
        if used >= limit:
            return False
        db.set_setting(key, str(used + 1))
        return True

    def me(request: Request) -> str | None:
        """Who uses this phone (chosen once, kept in the session cookie)."""
        who = request.session.get("who")
        return who if isinstance(who, str) and who in people else None

    def known_cameras(db: Database) -> list[str]:
        return sorted(set(config.cameras) | set(db.cameras()))

    def pause_state(db: Database) -> PauseState:
        everything, paused = db.pause_state()
        return PauseState(everything, [(c, c in paused) for c in known_cameras(db)])

    def current_indoor(db: Database) -> IndoorNow:
        current = now()
        cfg = config.presence
        home: bool | None = None
        names: list[str] = []
        if cfg is not None and cfg.mode != "off":
            home = presence_at(db, cfg, current)
            grace = timedelta(minutes=cfg.home_grace_min)
            recent = db.presence_scans(current - grace, current)
            names = sorted({n for _when, seen in recent for n in seen})
        return indoor_now(config, home, names, current.astimezone(tz))

    def presence_summary(db: Database, start: datetime | None) -> PresenceSummary | None:
        cfg = config.presence
        if cfg is None or cfg.mode == "off":
            return None
        current = now()
        grace = timedelta(minutes=cfg.home_grace_min)
        recent = db.presence_scans(current - timedelta(hours=24), current)
        phones = []
        for name in cfg.phones:
            seen = [when for when, names in recent if name in names]
            last = seen[-1] if seen else None
            phones.append(
                PhonePresence(
                    name=name,
                    home=last is not None and current - last <= grace,
                    last_seen=last.astimezone(tz) if last else None,
                    stays=[
                        (s.start.astimezone(tz), s.end.astimezone(tz) if s.end else None)
                        for s in stays(recent, name, grace, current)
                    ],
                )
            )
        begin = start or datetime(2000, 1, 1, tzinfo=tz)
        index = PresenceIndex(db.presence_scans(begin - grace, current), cfg)
        would_stop, cost, stopped, away = 0, 0.0, 0, 0
        for view in db.clip_views(begin, current, limit=100_000):
            desc = view.description or {}
            path = view.chain_path or ""
            if ":home" in path:
                stopped += 1
            if not desc.get("people_indoor_visible"):
                continue
            home = index.at(view.recorded_at_utc)
            if home is False:
                away += 1
            elif home is True and not view.notified and ":no-notify" in path:
                would_stop += 1
                cost += view.cost_usd
        return PresenceSummary(cfg.mode, phones, len(recent), would_stop, cost, stopped, away)

    # --- media ---------------------------------------------------------------------

    def safe_path(path: Path | None) -> Path:
        if path is None:
            raise HTTPException(status_code=404)
        resolved = path.resolve()
        if not resolved.is_relative_to(archive_dir) or not resolved.is_file():
            raise HTTPException(status_code=404)
        return resolved

    @app.get("/media/clip/{clip_id}")
    def media_clip(request: Request, clip_id: int, download: bool = False) -> FileResponse:
        require_login(request)
        with database() as db:
            paths = db.media_paths(clip_id)
            view = db.clip_view(clip_id) if download else None
        if paths is None:
            raise HTTPException(status_code=404)
        name = None
        if view is not None:  # ?download=1: saved as e.g. Deck_2026-12-08_15-12-42.mp4
            name = download_name(view.camera, view.recorded_at_utc.astimezone(tz))
        return FileResponse(
            safe_path(paths[0]),
            media_type="video/mp4",
            filename=name,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.get("/media/thumb/{clip_id}")
    def media_thumb(request: Request, clip_id: int) -> FileResponse:
        require_login(request)
        with database() as db:
            paths = db.media_paths(clip_id)
        if paths is None:
            raise HTTPException(status_code=404)
        return FileResponse(
            safe_path(paths[1]),
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    # --- push --------------------------------------------------------------------

    @app.get("/api/push/key")
    def push_key(request: Request) -> dict[str, str | None]:
        require_api(request)
        return {"publicKey": vapid_public}

    @app.post("/api/push/subscription")
    def push_subscribe(request: Request, body: SubscriptionIn) -> dict[str, bool]:
        require_api(request)
        p256dh, auth = body.keys.get("p256dh"), body.keys.get("auth")
        if not push_service_url(body.endpoint) or not p256dh or not auth:
            raise HTTPException(status_code=422, detail="invalid subscription")
        with database() as db:
            known = db.push_prefs(body.endpoint) is not None
            if not known and db.push_subscription_count() >= MAX_PHONES:
                raise HTTPException(status_code=409, detail="too many subscribed phones")
            db.add_push_subscription(
                PushSubscription(body.endpoint, p256dh, auth),
                request.headers.get("User-Agent"),
                now(),
            )
        return {"ok": True}

    @app.delete("/api/push/subscription")
    def push_unsubscribe(request: Request, body: SubscriptionIn) -> dict[str, bool]:
        require_api(request)
        with database() as db:
            db.remove_push_subscription(body.endpoint)
        return {"ok": True}

    @app.post("/api/me")
    def set_me(request: Request, body: WhoIn) -> dict[str, str | None]:
        require_api(request)
        if body.name and body.name not in people:
            raise HTTPException(status_code=422, detail="unknown name")
        if body.name:
            request.session["who"] = body.name
        else:
            request.session.pop("who", None)
        return {"who": me(request)}

    @app.post("/api/clip/{clip_id}/feedback")
    def clip_feedback(request: Request, clip_id: int, body: FeedbackIn) -> dict[str, bool]:
        require_api(request)
        who = me(request)
        if people and who is None:
            raise HTTPException(status_code=409, detail="choose who you are first")
        unknown = [a for a in body.animals if a not in _ANIMALS_IT]
        if unknown:
            raise HTTPException(status_code=422, detail=f"unknown animals: {unknown}")
        with database() as db:
            view = db.clip_view(clip_id)
            if view is None or view.description is None:
                raise HTTPException(status_code=404)
            current_id = db.latest_description_id(clip_id)
            if body.copy_from is not None:  # "I agree with ...": same verdict, facts, note
                source = next(
                    (
                        r
                        for r in db.feedback_by_author(clip_id, current_id)
                        if r.author == body.copy_from
                    ),
                    None,
                )
                if source is None:
                    raise HTTPException(status_code=404, detail="nothing to copy")
                db.add_feedback(
                    clip_id, current_id, source.correct, source.facts, source.note, now(), who
                )
                return {"ok": True}
            facts = (
                facts_of(view.description)
                if body.correct
                else FeedbackFacts(
                    people_outside=body.people_outside,
                    people_inside=body.people_inside,
                    animals=tuple(dict.fromkeys(body.animals)),
                    vehicles=body.vehicles,
                    package=body.package,
                    unusual=body.unusual,
                )
            )
            note = (body.note or "").strip() or None
            db.add_feedback(clip_id, current_id, body.correct, facts, note, now(), who)
        return {"ok": True}

    @app.get("/feedback.csv", response_model=None)
    def feedback_csv(request: Request) -> Response:
        if not logged_in(request):
            return login_redirect(request)
        with database() as db:
            records = db.feedback_list()
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=FEEDBACK_CSV_FIELDS)
        formula = ("=", "+", "-", "@", "\t", "\r")

        def cell(value: str) -> str:  # opened in a spreadsheet: never run as a formula
            return "'" + value if value.startswith(formula) else value

        writer.writeheader()
        for r in records:
            clip = r.archive_path
            if clip is not None and clip.resolve().is_relative_to(archive_dir):
                clip = clip.resolve().relative_to(archive_dir)
            writer.writerow(
                {
                    "clip": clip.as_posix() if clip is not None else "",
                    "people_outside": r.facts.people_outside,
                    "people_inside": r.facts.people_inside,
                    "animals": ";".join(r.facts.animals),
                    "vehicles": "yes" if r.facts.vehicles else "",
                    "package": "yes" if r.facts.package else "",
                    "unusual": "yes" if r.facts.unusual else "",
                    "notes": cell(r.note or ""),
                    "verdict": "correct" if r.correct else "wrong",
                    "camera": r.camera or "",
                    "recorded_at_local": r.recorded_at_utc.astimezone(tz).isoformat()
                    if r.recorded_at_utc
                    else "",
                    "provider": r.provider or "",
                    "model": cell(r.model or ""),
                    "model_summary": cell(r.summary or ""),
                    "chain_path": r.chain_path or "",
                    "feedback_at": r.created_at.astimezone(tz).isoformat(),
                    "author": cell(r.author or ""),
                }
            )
        stamp = local_today().isoformat()
        return Response(
            out.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="feedback_{stamp}.csv"'},
        )

    @app.post("/api/pause")
    def set_pause(request: Request, body: PauseIn) -> dict[str, bool]:
        require_api(request)
        with database() as db:
            if body.camera is not None and body.camera not in known_cameras(db):
                raise HTTPException(status_code=404, detail="unknown camera")
            db.set_paused(body.camera, body.paused)
        logger.info(
            "AI %s for %s", "paused" if body.paused else "resumed", body.camera or "all cameras"
        )
        return {"ok": True}

    @app.post("/api/clip/{clip_id}/describe")
    def describe_now(request: Request, clip_id: int) -> dict[str, bool]:
        require_api(request)
        with database() as db:
            if db.clip_view(clip_id) is None:
                raise HTTPException(status_code=404)
            db.requeue(clip_id, "describe_now", now())
        return {"ok": True}

    @app.post("/api/balance")
    def set_balance(request: Request, body: BalanceIn) -> dict[str, bool]:
        require_api(request)
        with database() as db:
            db.add_balance(round(body.amount_usd, 2), now())
        return {"ok": True}

    @app.post("/api/push/prefs")
    def push_prefs(request: Request, body: PushPrefsIn) -> dict[str, bool]:
        """Read or change the preferences of the phone calling (by its push endpoint)."""
        require_api(request)
        with database() as db:
            if body.digest is not None:
                db.set_push_digest(body.endpoint, body.digest)
            if body.system is not None:
                db.set_push_system(body.endpoint, body.system)
            prefs = db.push_prefs(body.endpoint)
        if prefs is None:
            raise HTTPException(status_code=404, detail="this phone has no notifications")
        return prefs

    @app.post("/api/push/test")
    def push_test(request: Request) -> dict[str, bool]:
        require_api(request)
        try:
            WebPushNotifier(web, db_path).send(
                Notification(
                    title=web.title,
                    message="Le notifiche funzionano.",
                    click_url=f"{web.base_url.rstrip('/')}/",
                )
            )
        except NotifyError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"ok": True}

    return app
