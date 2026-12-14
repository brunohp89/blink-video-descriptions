from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from blink_describer.config import AppConfig, WebConfig, load_config
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.notifiers.webpush import WebPushNotifier, generate_vapid_keys
from blink_describer.storage import Database, PushSubscription
from blink_describer.web.app import create_app, safe_next
from blink_describer.web.auth import LoginLimiter, hash_password, verify_password

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)  # 21:00 local on Dec 7
PASSWORD = "correct horse battery staple"
PRIVATE, PUBLIC = generate_vapid_keys()
_HASH = hash_password(PASSWORD)


def _config(tmp_path: Path) -> AppConfig:
    config = load_config(ROOT / "config.example.yaml")
    return config.model_copy(
        update={
            "paths": config.paths.model_copy(update={"data_dir": tmp_path / "data"}),
            "web": WebConfig(base_url="https://blink.test"),
        }
    )


def _add(
    db: Database,
    config: AppConfig,
    clip: Path,
    recorded: datetime,
    desc: dict[str, Any] | None,
    n: int,
) -> int:
    folder = config.paths.archive_dir / "2026" / "12" / "07"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"clip{n}.mp4"
    shutil.copy2(clip, target)
    thumb = target.with_suffix(".jpg")
    thumb.write_bytes(b"\xff\xd8thumb")
    rel = f"blink/{n}.mp4"
    db.ledger_observe(rel, 1, 1.0, recorded)
    clip_id = db.add_clip(
        camera="Deck",
        recorded_at_utc=recorded,
        duration_s=4.0,
        rel_path=rel,
        archive_path=target,
        size_bytes=target.stat().st_size,
        sha256="x",
        source="t",
        now=recorded,
    )
    db.set_thumb(clip_id, thumb)
    if desc is not None:
        db.add_description(
            clip_id=clip_id,
            backend="lite",
            provider="gemini",
            model="m",
            summary=desc["summary"],
            description=desc,
            raw_text=None,
            chain_path="lite:found",
            throttled=False,
            latency_ms=1,
            cost_usd=0.0004,
            notify=True,
            notify_reasons=("animals",),
            now=recorded,
        )
    return clip_id


@pytest.fixture
def client(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    dog = {
        "summary": "Un cane attraversa la terrazza.",
        "people_count": 0,
        "people_indoor_visible": 0,
        "animals": ["dog"],
        "vehicles": [],
        "package": False,
        "unusual": False,
    }
    person = {
        "summary": "Una persona entra nel garage.",
        "people_count": 1,
        "people_indoor_visible": 0,
        "animals": [],
        "vehicles": [],
        "package": False,
        "unusual": False,
    }
    _add(db, config, synthetic_clip, NOW - timedelta(minutes=30), dog, 1)
    _add(db, config, synthetic_clip, NOW - timedelta(minutes=20), person, 2)
    _add(db, config, synthetic_clip, NOW - timedelta(minutes=10), None, 3)
    db.close()
    app = create_app(config, now=lambda: NOW)
    with TestClient(app, base_url="https://blink.test") as test_client:
        yield test_client


def _login(client: TestClient) -> None:
    response = client.post(
        "/login", data={"password": PASSWORD, "next": "/"}, follow_redirects=False
    )
    assert response.status_code == 303


def test_password_hashing() -> None:
    assert verify_password(PASSWORD, _HASH)
    assert not verify_password("wrong", _HASH)
    assert not verify_password(PASSWORD, "garbage")


def test_safe_next() -> None:
    assert safe_next("/clip/1") == "/clip/1"
    assert safe_next("//evil.com") == "/"
    assert safe_next("/\\evil.com") == "/"
    assert safe_next("https://evil.com") == "/"


def test_pages_need_login(client: TestClient) -> None:
    response = client.get("/clip/1", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login?next=/clip/1"
    assert client.get("/media/clip/1").status_code == 401
    assert client.get("/media/thumb/1").status_code == 401
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/sw.js").headers["Service-Worker-Allowed"] == "/"
    assert "frame-ancestors 'none'" in client.get("/login").headers["Content-Security-Policy"]


def test_login_and_timeline(client: TestClient) -> None:
    assert client.post("/login", data={"password": "nope"}).status_code == 401
    _login(client)
    page = client.get("/").text
    assert "Un cane attraversa la terrazza." in page
    assert "Una persona entra nel garage." in page
    assert "In elaborazione" in page  # clip 3 has no description yet
    assert "🐾 cane" in page and "Oggi" in page
    animals = client.get("/?kind=animali").text
    assert "Un cane attraversa" in animals and "Una persona entra" not in animals
    yesterday = client.get("/?day=2026-12-06").text
    assert "Nessun video" in yesterday


def test_clip_page_shows_the_chain(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    # Older analysis: only the compact path was kept.
    page = client.get("/clip/1").text
    assert "Catena di analisi" in page and "descrizione usata" in page
    # "lite" is not in the configuration: named from the model kept with the description.
    assert "<strong>Gemini M</strong>" in page
    db = Database(_config(tmp_path).paths.db_path)
    dog = {"summary": "Oliver esce sulla terrazza.", "animals": ["dog"]}
    db.add_description(
        clip_id=1,
        backend="strong",
        provider="gemini",
        model="gemini-4-hydrogen",
        summary=dog["summary"],
        description=None,
        raw_text=None,
        chain_path="pc:species > lite:skipped > strong:found",
        chain_steps=[
            {
                "backend": "pc",
                "note": "species",
                "provider": "openai_compatible",
                "model": "qwen",
                "summary": "Un gatto sulla terrazza.",
                "animals": ["cat"],
                "cost_usd": 0.0,
                "latency_ms": 4200,
                "error": None,
                "final": False,
            },
            {"backend": "lite", "note": "skipped"},
            {
                "backend": "strong",
                "note": "found",
                "provider": "gemini",
                "model": "gemini-4-hydrogen",
                "summary": dog["summary"],
                "animals": ["dog"],
                "cost_usd": 0.014,
                "latency_ms": 9000,
                "error": None,
                "final": True,
            },
        ],
        throttled=False,
        latency_ms=9000,
        cost_usd=0.014,
        notify=True,
        notify_reasons=("animals",),
        now=NOW,
    )
    db.close()
    page = client.get("/clip/1").text
    assert "Computer di casa" in page and "vede gatto: va direttamente all" in page
    assert "«Un gatto sulla terrazza.»" in page and "4.2 s" in page
    assert "lite" in page and "saltato" in page
    assert "Gemini Hydrogen" in page and "$0.0140" in page
    assert "<dd>Gemini Hydrogen</dd>" in page  # "Descritto da"


def test_describer_names() -> None:
    from blink_describer.web.app import describer_name, parse_chain_path

    assert describer_name("gemini", "gemini-3.1-flash-lite", "x") == "Gemini Flash-Lite"
    assert describer_name("gemini", "gemini-4-hydrogen", "x") == "Gemini Hydrogen"
    assert describer_name("anthropic", "claude-sonnet-5-5", "x") == "Claude Sonnet"
    assert describer_name("openai_compatible", "qwen/qwen3.5-9b", "x") == "Computer di casa"
    assert describer_name(None, None, "old_one") == "old_one"
    assert parse_chain_path("a:quiet > b:found") == [
        {"backend": "a", "note": "quiet"},
        {"backend": "b", "note": "found"},
    ]
    assert parse_chain_path("paused") == []


def test_clip_page_and_media(client: TestClient) -> None:
    _login(client)
    page = client.get("/clip/1").text
    assert 'src="/media/clip/1"' in page and "Un cane attraversa la terrazza." in page
    assert "<dt>Descritto da</dt><dd>Gemini M</dd>" in page  # model "m" of the test clip
    assert 'data-back-clip="1"' in page  # app.js sends it back to the list it came from
    video = client.get("/media/clip/1", headers={"Range": "bytes=0-99"})
    assert video.status_code == 206 and len(video.content) == 100
    assert client.get("/media/thumb/1").content == b"\xff\xd8thumb"
    assert client.get("/clip/999").status_code == 404


def test_media_outside_archive_is_refused(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    db = Database(tmp_path / "data" / "db.sqlite")
    db._conn.execute("UPDATE clips SET archive_path = '/etc/hostname' WHERE id = 1")
    db.close()
    assert client.get("/media/clip/1").status_code == 404


def test_logins_are_recorded(client: TestClient, tmp_path: Path) -> None:
    spoofed = {"CF-IPCountry": "IT", "Cf-Access-Authenticated-User-Email": "x@example.com"}
    client.post("/login", data={"password": "nope"}, headers=spoofed)
    _login(client)
    db = Database(_config(tmp_path).paths.db_path)
    logins = db.web_logins(NOW - timedelta(days=1))
    db.close()
    # Not from cloudflared on this Pi: Cloudflare's headers are not trusted.
    assert [(w.ok, w.ip, w.country, w.email) for w in logins] == [
        (False, "testclient", None, None),
        (True, "testclient", None, None),
    ]
    _login(client)
    page = client.get("/diagnostica").text
    assert 'id="accessi"' in page and "Dati non ancora disponibili" in page


def test_login_rate_limit(client: TestClient) -> None:
    for _ in range(5):
        client.post("/login", data={"password": "nope"})
    assert client.post("/login", data={"password": PASSWORD}).status_code == 429


def test_push_api(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    assert client.get("/api/push/key").status_code == 403  # missing CSRF header
    headers = {"X-Requested-With": "fetch"}
    assert client.get("/api/push/key", headers=headers).json() == {"publicKey": PUBLIC}
    sub = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/abc",
        "keys": {"p256dh": "k", "auth": "a"},
    }
    assert client.post("/api/push/subscription", json=sub, headers=headers).status_code == 200
    db = Database(tmp_path / "data" / "db.sqlite")
    assert [s.endpoint for s in db.push_subscriptions()] == [
        "https://fcm.googleapis.com/fcm/send/abc"
    ]
    bad = {"endpoint": "http://insecure", "keys": {"p256dh": "k", "auth": "a"}}
    assert client.post("/api/push/subscription", json=bad, headers=headers).status_code == 422
    assert (
        client.request("DELETE", "/api/push/subscription", json=sub, headers=headers).status_code
        == 200
    )
    assert db.push_subscriptions() == []


def test_limiter_backoff() -> None:
    limiter = LoginLimiter(max_failures=2, base_block_s=10)
    limiter.failure("ip", now=0)
    assert limiter.retry_after("ip", now=0) == 0
    limiter.failure("ip", now=0)
    assert limiter.retry_after("ip", now=0) == 10
    limiter.failure("ip", now=0)
    assert limiter.retry_after("ip", now=0) == 20
    limiter.success("ip")
    assert limiter.retry_after("ip", now=0) == 0


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def test_webpush_notifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pywebpush import WebPushException

    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    db_path = tmp_path / "db.sqlite"
    db = Database(db_path)
    for endpoint in ("https://push/ok", "https://push/gone"):
        db.add_push_subscription(PushSubscription(endpoint, "k", "a"), None, NOW)
    sent: list[dict[str, Any]] = []

    def sender(**kwargs: Any) -> None:
        if kwargs["subscription_info"]["endpoint"].endswith("gone"):
            raise WebPushException("gone", response=_Response(410))
        sent.append(kwargs)

    notifier = WebPushNotifier(WebConfig(), db_path, sender=sender)
    notifier.send(
        Notification("Deck 21:00", "Un cervo è in giardino.", click_url="https://b/clip/1")
    )
    assert len(sent) == 1 and '"Un cervo è in giardino."' in sent[0]["data"]
    assert [s.endpoint for s in db.push_subscriptions()] == ["https://push/ok"]

    def failing(**kwargs: Any) -> None:
        raise WebPushException("boom", response=_Response(500))

    with pytest.raises(NotifyError):
        WebPushNotifier(WebConfig(), db_path, sender=failing).send(Notification("t", "m"))


def test_diagnostics_tab_and_balance(client: TestClient, tmp_path: Path) -> None:
    assert client.get("/diagnostica", follow_redirects=False).status_code == 303
    _login(client)
    page = client.get("/diagnostica?periodo=tutto").text
    assert "Nessun saldo inserito" in page
    assert "Google Gemini" in page and "Non analizzate" not in page
    assert ">2<" in page  # two described clips
    assert 'class="tab active" href="/diagnostica"' in page

    headers = {"X-Requested-With": "fetch"}
    assert client.post("/api/balance", json={"amount_usd": 5}).status_code == 403
    assert client.post("/api/balance", json={"amount_usd": -1}, headers=headers).status_code == 422
    assert client.post("/api/balance", json={"amount_usd": 0.9}, headers=headers).status_code == 200
    page = client.get("/diagnostica").text
    assert "$0.90" in page and "Sotto la soglia" in page
    assert "Nessuna clip analizzata" not in client.get("/diagnostica?periodo=oggi").text
    assert client.get("/diagnostica?periodo=boh").status_code == 200  # falls back to month


def test_diagnostics_count_clips_by_recording_day(
    client: TestClient, tmp_path: Path, synthetic_clip: Path
) -> None:
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    old = _add(db, config, synthetic_clip, NOW - timedelta(days=3), None, 9)
    db.add_description(  # a backlog clip described today counts on its recording day
        clip_id=old,
        backend="h",
        provider="gemini",
        model="gemini-4-hydrogen",
        summary="s",
        description=None,
        raw_text=None,
        chain_path="lmstudio_pc:unavailable > h:found",
        throttled=False,
        latency_ms=1,
        cost_usd=0.007,
        notify=False,
        notify_reasons=(),
        now=NOW,
    )
    db.close()
    _login(client)
    today = client.get("/diagnostica?periodo=oggi").text
    assert '<th class="num">2 clip</th>' in today and "gemini-4-hydrogen" not in today
    always = client.get("/diagnostica?periodo=tutto").text
    assert '<th class="num">3 clip</th>' in always and "gemini-4-hydrogen" in always
    assert "spento o occupato): 1" in always
    assert "/static/app.css?v=" in always


def test_diagnostics_presence_section(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blink_describer.config import PresenceConfig

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path).model_copy(
        update={
            "presence": PresenceConfig.model_validate(
                {"phones": {"Bruno": "aa:bb:cc:dd:ee:01", "Moglie": "aa:bb:cc:dd:ee:02"}}
            )
        }
    )
    db = Database(config.paths.db_path)
    inside = {
        "summary": "Una persona in casa vicino alla porta.",
        "people_count": 0,
        "people_indoor_visible": 1,
        "animals": [],
        "vehicles": [],
        "package": False,
        "unusual": False,
    }
    clip_id = _add(db, config, synthetic_clip, NOW - timedelta(minutes=30), None, 1)
    db.add_description(
        clip_id=clip_id,
        backend="h",
        provider="gemini",
        model="gemini-4-hydrogen",
        summary=inside["summary"],
        description=inside,
        raw_text=None,
        chain_path="lite:no-notify > h:found",
        throttled=False,
        latency_ms=1,
        cost_usd=0.0075,
        notify=False,
        notify_reasons=(),
        now=NOW,
    )
    for minutes in (40, 30, 20, 10, 0):
        db.add_presence_scan(NOW - timedelta(minutes=minutes), ["Bruno"])
    db.close()
    with TestClient(create_app(config, now=lambda: NOW), base_url="https://blink.test") as c:
        _login(c)
        page = c.get("/diagnostica").text
    assert "Presenza in casa" in page and "In prova" in page
    assert "Bruno" in page and "a casa" in page and "20:20–ora" in page
    assert "Moglie" in page and "mai visto" in page
    assert "con la presenza attiva 1 clip" in page and "$0.007" in page


@pytest.mark.parametrize(
    ("mode", "home", "hour", "notify", "hydrogen", "why"),
    [
        ("observe", True, 12, False, True, "in prova"),
        ("active", True, 12, False, False, "siete a casa"),
        ("active", False, 12, True, False, "nessuno a casa"),
        ("active", True, 21, True, False, "fascia serale"),
        ("active", None, 12, False, True, "sconosciuta"),
    ],
)
def test_indoor_now_rules(
    mode: str, home: bool | None, hour: int, notify: bool, hydrogen: bool, why: str
) -> None:
    from blink_describer.config import PresenceConfig
    from blink_describer.web.app import indoor_now

    config = load_config(ROOT / "config.example.yaml").model_copy(
        update={
            "presence": PresenceConfig.model_validate(
                {"mode": mode, "phones": {"Bruno": "aa:bb:cc:dd:ee:01"}}
            )
        }
    )
    state = indoor_now(config, home, ["Bruno"], datetime(2026, 12, 9, hour, 0))
    assert (state.notify, state.hydrogen) == (notify, hydrogen)
    assert why in state.why
    # Empty clips stop only by day with someone home (active presence).
    assert state.empty_hydrogen == (not (mode == "active" and home is True and hour == 12))


def test_indoor_card_on_both_tabs(client: TestClient) -> None:
    _login(client)
    for path in ("/", "/diagnostica"):
        page = client.get(path).text
        assert "Persona in casa adesso" in page


def test_download_pause_and_describe_now(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    download = client.get("/media/clip/1?download=1")
    assert download.status_code == 200
    assert 'filename="Deck_2026-12-07_20-30-00.mp4"' in download.headers["content-disposition"]
    assert "content-disposition" not in client.get("/media/clip/1").headers  # inline playback

    headers = {"X-Requested-With": "fetch"}
    assert client.post("/api/pause", json={"camera": "Deck", "paused": True}).status_code == 403
    assert (
        client.post(
            "/api/pause", json={"camera": "Nope", "paused": True}, headers=headers
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/pause", json={"camera": "Deck", "paused": True}, headers=headers
        ).status_code
        == 200
    )
    page = client.get("/").text
    assert "Analisi AI in pausa: Deck" in page
    diag = client.get("/diagnostica").text
    assert 'data-pause-camera="Deck" data-paused="true"' in diag
    client.post("/api/pause", json={"camera": None, "paused": True}, headers=headers)
    assert "Analisi AI in pausa: tutte le camere" in client.get("/").text

    db = Database(tmp_path / "data" / "db.sqlite")
    db.add_description(  # clip 3: stored while paused
        clip_id=3,
        backend=None,
        provider=None,
        model=None,
        summary=None,
        description=None,
        raw_text=None,
        chain_path="paused",
        throttled=False,
        latency_ms=None,
        cost_usd=0.0,
        notify=False,
        notify_reasons=(),
        now=NOW,
    )
    clip = client.get("/clip/3").text
    assert "l'analisi AI era in pausa" in clip and "Analizza ora" in clip
    assert "Scarica video" in clip
    assert client.post("/api/clip/3/describe", headers=headers).status_code == 200
    assert db.job_status(3, "describe_now") == "pending"
    assert "Analisi richiesta" in client.get("/clip/3").text
    assert client.post("/api/clip/999/describe", headers=headers).status_code == 404
    described = client.get("/clip/1").text  # already described: re-analyse
    assert "Rianalizza" in described and 'data-reanalyse="true"' in described


def test_feedback_flow_and_export(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    headers = {"X-Requested-With": "fetch"}
    url = "/api/clip/1/feedback"
    page = client.get("/clip/1").text  # the dog clip, described by Gemini
    assert "Chi sei?" in page and 'data-who="Bruno"' in page  # names from presence
    assert client.post(url, json={"correct": True}, headers=headers).status_code == 409
    assert client.post("/api/me", json={"name": "Nobody"}, headers=headers).status_code == 422
    assert client.post("/api/me", json={"name": "Bruno"}, headers=headers).json() == {
        "who": "Bruno"
    }
    page = client.get("/clip/1").text
    assert "La descrizione è giusta?" in page and "(Bruno" in page
    assert 'value="dog" checked' in page  # form prefilled with what the model saw
    assert "La descrizione è giusta?" not in client.get("/clip/3").text  # no description

    assert client.post(url, json={"correct": True}).status_code == 403
    assert client.post(url, json={"correct": True}, headers=headers).status_code == 200
    assert "<strong>Bruno</strong>: ✅ giusta" in client.get("/clip/1").text

    wrong = {
        "correct": False,
        "animals": ["squirrel"],
        "note": "era uno scoiattolo, non un cane",
    }
    assert client.post(url, json=wrong, headers=headers).status_code == 200
    page = client.get("/clip/1").text
    assert "<strong>Bruno</strong>: ❌ sbagliata" in page and "era uno scoiattolo" in page
    assert 'value="squirrel" checked' in page and 'value="dog" checked' not in page
    assert "Sono d'accordo con" not in page  # nothing to copy from oneself
    bad = {"correct": False, "animals": ["dragon"]}
    assert client.post(url, json=bad, headers=headers).status_code == 422
    assert client.post("/api/clip/3/feedback", json=wrong, headers=headers).status_code == 404

    diag = client.get("/diagnostica?periodo=tutto").text
    assert "0 giuste su 1 valutate (0%)" in diag and "era uno scoiattolo" in diag

    csv_text = client.get("/feedback.csv").text
    header, row = csv_text.strip().splitlines()
    assert header.startswith("clip,people_outside,people_inside,animals")
    assert row.startswith("2026/12/07/clip1.mp4,0,0,squirrel,")
    assert ",wrong,Deck," in row and "Un cane attraversa la terrazza." in row
    assert row.endswith(",Bruno")

    from blink_describer.evaluation import load_labels  # usable as Phase 0a labels

    labels_path = tmp_path / "feedback.csv"
    labels_path.write_text(csv_text)
    label = load_labels(labels_path)["2026/12/07/clip1.mp4"]
    assert label.animals == frozenset({"squirrel"}) and label.people_outside == 0


def test_search(client: TestClient, tmp_path: Path) -> None:
    assert client.get("/cerca?q=cane", follow_redirects=False).status_code == 303
    _login(client)
    empty = client.get("/cerca").text
    assert 'class="tab active" href="/cerca"' in empty and "accenti non contano" in empty
    assert "Chiedi" not in empty  # no paid-tier Gemini in the example config

    page = client.get("/cerca?q=CANE").text  # case-insensitive
    assert "Un cane attraversa la terrazza." in page and "Una persona entra" not in page
    assert "1 clip con" in page and "07/12 20:30" in page  # results show the date

    both = client.get("/cerca?q=persona+garage").text  # every term must match
    assert "Una persona entra nel garage." in both and "Un cane" not in both
    none = client.get("/cerca?q=persona+cane").text  # explained, not just "nessuna"
    assert "Non ho trovato nessuna clip con «persona» «cane»." in none
    assert "Ho controllato 3 clip (2 descritte), il 7 dicembre." in none
    assert "Un cane" not in client.get("/cerca?q=%25%25").text  # punctuation is not a term
    assert "Un cane" in client.get("/cerca?q=terrazza&camera=Deck").text
    garage = client.get("/cerca?q=terrazza&camera=Garage").text
    assert (
        "nessuna clip con «terrazza» su Garage. "
        "Nell&#39;archivio non c&#39;è nessuna clip di quella camera." in garage
    )


def test_search_folds_accents(tmp_path: Path) -> None:
    from blink_describer.storage import fold

    assert fold("Perché c'È") == "perche c'e"
    db = Database(tmp_path / "db.sqlite")
    rel = "blink/a.mp4"
    db.ledger_observe(rel, 1, 1.0, NOW)
    clip_id = db.add_clip(
        camera="Deck",
        recorded_at_utc=NOW,
        duration_s=4,
        rel_path=rel,
        archive_path=tmp_path / "a.mp4",
        size_bytes=1,
        sha256="x",
        source="t",
        now=NOW,
    )
    db.add_description(
        clip_id=clip_id,
        backend="b",
        provider="gemini",
        model="m",
        summary="Un uomo è sulla terrazza: 100% visibile.",
        description={},
        raw_text=None,
        chain_path="b:found",
        throttled=False,
        latency_ms=1,
        cost_usd=0,
        notify=False,
        notify_reasons=(),
        now=NOW,
    )
    assert [v.id for v in db.search_clips(["UOMO", "e"])] == [clip_id]
    assert [v.id for v in db.search_clips(["100%"])] == [clip_id]
    assert db.search_clips(["10_%"]) == []


def test_natural_language_search(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from blink_describer.nlsearch import Interpretation, InterpretError, SearchFilters

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    base = {"people_indoor_visible": 0, "vehicles": [], "package": False, "unusual": False}
    _add(db, config, synthetic_clip, NOW - timedelta(days=2, hours=1),
         {**base, "summary": "Una volpe attraversa il prato.", "people_count": 0,
          "animals": ["fox"]}, 1)  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(hours=10),
         {**base, "summary": "Una volpe vicino alla scala.", "people_count": 0,
          "animals": ["fox"]}, 2)  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(hours=1),
         {**base, "summary": "Un corriere lascia un pacco.", "people_count": 1,
          "animals": [], "package": True}, 3)  # fmt: skip
    db.close()

    asked: list[tuple[str, date]] = []
    broken = [False]

    def fake(question: str, today: date, cameras: object) -> Interpretation:
        asked.append((question, today))
        if broken[0]:
            raise InterpretError("503: overloaded")
        return Interpretation(
            SearchFilters(animals=["fox"], date_from=date(2026, 12, 7), date_to=today), 0.0001
        )

    app = create_app(config, now=lambda: NOW, interpreter=fake)
    with TestClient(app, base_url="https://blink.test") as c:
        _login(c)
        assert "✨ Chiedi" in c.get("/cerca").text
        page = c.get("/cerca?q=volpi+da+ieri&ai=1").text
        assert asked == [("volpi da ieri", date(2026, 12, 7))]
        assert "Ho cercato: <strong>07/12 · volpe</strong>" in page
        assert "Una volpe vicino alla scala." in page
        assert "attraversa il prato" not in page and "Un corriere lascia" not in page
        broken[0] = True
        fallback = c.get("/cerca?q=corriere&ai=1").text  # model down: keyword search
        assert "non è disponibile" in fallback and "Un corriere lascia un pacco." in fallback

    db = Database(config.paths.db_path)
    assert db.monthly_cost(NOW) == pytest.approx(3 * 0.0004 + 0.0001)  # descriptions + search


def test_apply_filters_hours_flags_and_words(tmp_path: Path, synthetic_clip: Path) -> None:
    from blink_describer.nlsearch import SearchFilters, apply_filters, describe_filters

    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    base = {"people_indoor_visible": 0, "vehicles": [], "package": False, "unusual": False}
    _add(db, config, synthetic_clip, datetime(2026, 12, 7, 4, 0, tzinfo=UTC),  # 23:00 local
         {**base, "summary": "Un procione sulla scala.", "people_count": 0,
          "animals": ["raccoon"]}, 1)  # fmt: skip
    _add(db, config, synthetic_clip, datetime(2026, 12, 7, 17, 0, tzinfo=UTC),  # 12:00 local
         {**base, "summary": "Una persona con una bicicletta rossa.", "people_count": 1,
          "animals": []}, 2)  # fmt: skip
    tz, cams = config.tz, ["Deck"]

    def summaries(**kw: object) -> list[str | None]:
        return [v.summary for v in apply_filters(db, SearchFilters.model_validate(kw), tz, cams)]

    assert summaries(hour_from=22, hour_to=6) == ["Un procione sulla scala."]
    assert summaries(people_outside=True) == ["Una persona con una bicicletta rossa."]
    assert summaries(words=["bicicl", "ROSSA"]) == ["Una persona con una bicicletta rossa."]
    assert summaries(cameras=["deck"], animals=["raccoon"]) == ["Un procione sulla scala."]
    assert summaries(cameras=["Garage"]) == [
        "Una persona con una bicicletta rossa.",
        "Un procione sulla scala.",
    ]  # unknown camera names are ignored
    label = describe_filters(SearchFilters(hour_from=22, hour_to=6, people_outside=False))
    assert label == "ore 22-06 · senza persone fuori"


def test_digest_preference_per_phone(client: TestClient, tmp_path: Path) -> None:
    _login(client)
    headers = {"X-Requested-With": "fetch"}
    for endpoint in (
        "https://fcm.googleapis.com/fcm/send/bruno",
        "https://fcm.googleapis.com/fcm/send/moglie",
    ):
        sub = {"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}}
        assert client.post("/api/push/subscription", json=sub, headers=headers).status_code == 200
    prefs = client.post(
        "/api/push/prefs",
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/moglie"},
        headers=headers,
    )
    assert prefs.json() == {"digest": True, "system": False}  # digest on, system alerts off
    off = {"endpoint": "https://fcm.googleapis.com/fcm/send/moglie", "digest": False}
    assert client.post("/api/push/prefs", json=off, headers=headers).json() == {
        "digest": False,
        "system": False,
    }
    on = {"endpoint": "https://fcm.googleapis.com/fcm/send/bruno", "system": True}
    assert client.post("/api/push/prefs", json=on, headers=headers).json() == {
        "digest": True,
        "system": True,
    }
    unknown = {"endpoint": "https://fcm.googleapis.com/fcm/send/nobody"}
    assert client.post("/api/push/prefs", json=unknown, headers=headers).status_code == 404
    assert client.post("/api/push/prefs", json=unknown).status_code == 403  # CSRF header
    assert 'id="phone-prefs" hidden' in client.get("/diagnostica").text

    db = Database(tmp_path / "data" / "db.sqlite")
    everyone = {s.endpoint for s in db.push_subscriptions()}
    digest = {s.endpoint for s in db.push_subscriptions("digest")}
    assert everyone == {
        "https://fcm.googleapis.com/fcm/send/bruno",
        "https://fcm.googleapis.com/fcm/send/moglie",
    }
    assert digest == {"https://fcm.googleapis.com/fcm/send/bruno"}
    for category in ("health", "security", "system"):
        system = {s.endpoint for s in db.push_subscriptions(category)}
        assert system == {"https://fcm.googleapis.com/fcm/send/bruno"}
    sub = PushSubscription(
        "https://fcm.googleapis.com/fcm/send/moglie", "k2", "a2"
    )  # phone re-subscribes
    db.add_push_subscription(sub, None, NOW)
    assert db.push_prefs("https://fcm.googleapis.com/fcm/send/moglie") == {
        "digest": False,
        "system": False,
    }  # choice kept


def test_webpush_skips_phones_without_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    db_path = tmp_path / "db.sqlite"
    db = Database(db_path)
    for endpoint in ("https://push/a", "https://push/b"):
        db.add_push_subscription(PushSubscription(endpoint, "k", "a"), None, NOW)
    db.add_push_subscription(PushSubscription("https://push/c", "k", "a"), None, NOW)
    db.set_push_digest("https://push/b", False)
    db.set_push_system("https://push/a", True)  # c: clips only
    sent: list[str] = []

    def sender(**kwargs: Any) -> None:
        sent.append(kwargs["subscription_info"]["endpoint"])

    notifier = WebPushNotifier(WebConfig(), db_path, sender=sender)
    notifier.send(Notification("Riepilogo", "...", category="digest"))
    assert sent == ["https://push/a"]
    notifier.send(Notification("Riepilogo", "...", category="digest-clips"))
    assert sent[1:] == ["https://push/c"]  # b turned the digest off
    notifier.send(Notification("Deck 21:00", "Una volpe."))
    assert sent[2:] == ["https://push/a", "https://push/b", "https://push/c"]
    notifier.send(Notification("Problema: SSD", "...", category="health"))
    assert sent[5:] == ["https://push/a"]


def test_migration_adds_new_columns(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE push_subscriptions (endpoint TEXT PRIMARY KEY, p256dh TEXT NOT NULL,"
        " auth TEXT NOT NULL, user_agent TEXT, created_at TEXT NOT NULL);"
        "INSERT INTO push_subscriptions VALUES ('https://push/x', 'k', 'a', NULL, 'now');"
        "CREATE TABLE notifications (id INTEGER PRIMARY KEY, clip_id INTEGER NOT NULL,"
        " channel TEXT NOT NULL, sent_at TEXT NOT NULL, title TEXT NOT NULL,"
        " message TEXT NOT NULL);"
    )
    old.commit()
    old.close()
    db = Database(path)
    assert db.push_prefs("https://push/x") == {"digest": True, "system": False}
    # Two threads migrating at once: this one checked before the other added the
    # column, so its ALTER finds it already there. That must not stop the service.
    real = db._conn

    class Stale:
        def execute(self, sql: str, *args: Any) -> Any:
            return [] if sql.startswith("PRAGMA") else real.execute(sql, *args)

    db._conn = Stale()  # type: ignore[assignment]
    db._add_column("push_subscriptions", "system", "INTEGER NOT NULL DEFAULT 0")
    db._conn = real
    assert db.recent_event("Deck", NOW) is None


def test_model_answers_with_nulls_and_fences_are_accepted() -> None:
    from blink_describer.nlsearch import keywords, parse_answer

    answer = (
        '```json\n{"date_from": null, "date_to": "", "hour_from": null, "hour_to": null,'
        ' "cameras": null, "animals": null, "people_outside": true, "words": "bambin"}\n```'
    )
    filters = parse_answer(answer)
    assert filters.cameras == [] and filters.animals == [] and filters.words == ["bambin"]
    assert filters.people_outside is True and filters.date_to is None
    assert keywords("Quando c'era un bambino?") == ["bambino"]
    assert keywords("persona garage") == ["persona", "garage"]


def test_ai_failure_falls_back_to_meaningful_keywords(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from blink_describer.nlsearch import Interpretation, InterpretError

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    child = {
        "summary": "Un bambino gioca sulla terrazza.", "people_count": 1,
        "people_indoor_visible": 0, "animals": [], "vehicles": [], "package": False,
        "unusual": False,
    }  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(hours=1), child, 1)
    db.close()

    def broken(question: str, today: date, cameras: object) -> Interpretation:
        raise InterpretError("unexpected answer")

    with TestClient(create_app(config, now=lambda: NOW, interpreter=broken),
                    base_url="https://blink.test") as c:  # fmt: skip
        _login(c)
        page = c.get("/cerca?q=Quando+c%27era+un+bambino%3F&ai=1").text
    assert "non è disponibile" in page and "Un bambino gioca sulla terrazza." in page


def test_hardening_push_hosts_ai_origin_csv_and_global_login_limit(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from blink_describer.config import SearchConfig
    from blink_describer.nlsearch import Interpretation, SearchFilters
    from blink_describer.web.app import push_service_url

    assert push_service_url("https://fcm.googleapis.com/fcm/send/x")
    assert push_service_url("https://updates.push.services.mozilla.com/wpush/v2/x")
    assert not push_service_url("https://192.168.0.1/x")
    assert not push_service_url("https://fcm.googleapis.com.evil.test/x")
    assert not push_service_url("http://fcm.googleapis.com/x")

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path).model_copy(update={"search": SearchConfig(daily_limit=1)})
    db = Database(config.paths.db_path)
    dog = {"summary": "=HYPERLINK(\"http://x\")", "people_count": 0, "people_indoor_visible": 0,
           "animals": ["dog"], "vehicles": [], "package": False, "unusual": False}  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(minutes=30), dog, 1)
    db.close()
    calls: list[str] = []

    def fake(question: str, today: date, cameras: object) -> Interpretation:
        calls.append(question)
        return Interpretation(SearchFilters(animals=["dog"]), 0.0001)

    with TestClient(create_app(config, now=lambda: NOW, interpreter=fake),
                    base_url="https://blink.test") as c:  # fmt: skip
        for _ in range(21):  # wrong passwords from many "addresses"
            c.post("/login", data={"password": "nope"},
                   headers={"CF-Connecting-IP": f"10.0.0.{_}"})  # fmt: skip
        assert c.post("/login", data={"password": PASSWORD}).status_code == 429
    with TestClient(create_app(config, now=lambda: NOW, interpreter=fake),
                    base_url="https://blink.test") as c:  # fmt: skip
        _login(c)
        cross = c.get("/cerca?q=cane&ai=1", headers={"Sec-Fetch-Site": "cross-site"})
        assert calls == [] and "Ho cercato" not in cross.text  # no paid call from other sites
        c.get("/cerca?q=cane&ai=1", headers={"Sec-Fetch-Site": "same-origin"})
        limited = c.get("/cerca?q=cane&ai=1").text
        assert calls == ["cane"] and "Limite giornaliero" in limited
        fetch = {"X-Requested-With": "fetch"}
        c.post("/api/me", json={"name": "Bruno"}, headers=fetch)
        c.post("/api/clip/1/feedback", json={"correct": True}, headers=fetch)
        row = c.get("/feedback.csv").text.splitlines()[1]
        assert "'=HYPERLINK" in row


def test_two_people_rate_and_copy(client: TestClient, tmp_path: Path) -> None:
    headers = {"X-Requested-With": "fetch"}
    url = "/api/clip/1/feedback"
    _login(client)
    client.post("/api/me", json={"name": "Bruno"}, headers=headers)
    wrong = {"correct": False, "animals": ["squirrel"], "note": "era uno scoiattolo"}
    assert client.post(url, json=wrong, headers=headers).status_code == 200

    with TestClient(client.app, base_url="https://blink.test") as other:  # the other phone
        _login(other)
        other.post("/api/me", json={"name": "Moglie"}, headers=headers)
        page = other.get("/clip/1").text
        assert "<strong>Bruno</strong>: ❌ sbagliata" in page and "era uno scoiattolo" in page
        assert 'data-copy-from="Bruno"' in page
        copy = {"correct": True, "copy_from": "Bruno"}
        assert other.post(url, json=copy, headers=headers).status_code == 200
        page = other.get("/clip/1").text
        assert "<strong>Moglie</strong>: ❌ sbagliata" in page  # same verdict and note
        assert page.count("era uno scoiattolo") >= 2
        assert other.post(url, json={"correct": True}, headers=headers).status_code == 200
        assert "<strong>Moglie</strong>: ✅ giusta" in other.get("/clip/1").text
        missing = {"correct": True, "copy_from": "Nessuno"}
        assert other.post(url, json=missing, headers=headers).status_code == 404

    page = client.get("/clip/1").text  # Bruno sees both opinions
    assert "<strong>Bruno</strong>: ❌ sbagliata" in page
    assert "<strong>Moglie</strong>: ✅ giusta" in page and 'data-copy-from="Moglie"' in page
    diag = client.get("/diagnostica?periodo=tutto").text
    assert "1 giuste su 2 valutate (50%)" in diag


def test_ask_answer_summary_and_search_costs(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Sequence
    from datetime import date

    from blink_describer.nlsearch import Answer, Interpretation, SearchFilters

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    base = {"animals": [], "vehicles": [], "package": False, "unusual": False}
    inside = {**base, "summary": "Un bambino gioca in salotto.", "people_count": 0,
              "people_indoor_visible": 1}  # fmt: skip
    outside = {**base, "summary": "Un bambino corre in giardino.", "people_count": 1,
               "people_indoor_visible": 0}  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(days=2), inside, 1)
    _add(db, config, synthetic_clip, NOW - timedelta(days=2, minutes=5), inside, 2)
    _add(db, config, synthetic_clip, NOW - timedelta(hours=1), outside, 3)
    db.close()
    seen: list[Sequence[str]] = []

    def interpret(question: str, today: date, cameras: object) -> Interpretation:
        return Interpretation(SearchFilters(words=["bambin"]), 0.0002)

    def write(question: str, lines: Sequence[str]) -> Answer:
        seen.append(lines)
        return Answer("Il 5 dicembre un bambino era in salotto; il 7 in giardino.", 0.0008)

    app = create_app(config, now=lambda: NOW, interpreter=interpret, answerer=write)
    with TestClient(app, base_url="https://blink.test") as c:
        _login(c)
        page = c.get("/cerca?q=quando+c%27era+un+bambino&ai=1").text
        assert "Il 5 dicembre un bambino era in salotto" in page  # the written answer
        assert "<strong>Dentro casa:</strong> 5 dicembre (2 clip)" in page  # free summary
        assert "<strong>Fuori:</strong> 7 dicembre" in page
        assert len(seen) == 1 and len(seen[0]) == 3
        assert seen[0][0].startswith("- 2026-12-05") and "[dentro casa]" in seen[0][0]
        keyword = c.get("/cerca?q=bambino").text  # keyword search: summary, no paid answer
        assert "Dentro casa:" in keyword and len(seen) == 1
        diag = c.get("/diagnostica?periodo=tutto").text
        assert "Ricerche" in diag and "1 dom." in diag and "$0.001" in diag


def test_off_topic_and_empty_questions_cost_one_call(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Sequence
    from datetime import date

    from blink_describer.nlsearch import Answer, Interpretation, SearchFilters, parse_answer

    assert parse_answer('{"off_topic": true, "words": null}').off_topic
    assert not parse_answer('{"off_topic": null}').off_topic
    assert parse_answer('{"off_topic": false}').is_empty()
    assert not SearchFilters(words=["ragu"]).is_empty()

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    desc = {"animals": [], "vehicles": [], "package": False, "unusual": False,
            "summary": "Una persona cucina il ragù in cucina.", "people_count": 0,
            "people_indoor_visible": 1}  # fmt: skip
    _add(db, config, synthetic_clip, NOW - timedelta(hours=1), desc, 1)
    db.close()
    filters = {"off": SearchFilters(off_topic=True), "empty": SearchFilters()}
    written: list[Sequence[str]] = []

    def interpret(question: str, today: date, cameras: object) -> Interpretation:
        return Interpretation(filters[question.split()[0]], 0.0002)

    def write(question: str, lines: Sequence[str]) -> Answer:
        written.append(lines)
        return Answer("non usata", 0.0008)

    app = create_app(config, now=lambda: NOW, interpreter=interpret, answerer=write)
    with TestClient(app, base_url="https://blink.test") as c:
        _login(c)
        # Off topic: no clip list (not even the keyword fallback on "ragù") and no answer.
        page = c.get("/cerca?q=off+come+cucinare+il+ragù&ai=1").text
        assert "Rispondo solo a domande sulle clip" in page
        assert "Una persona cucina" not in page and "Ho cercato" not in page
        # No filter at all: ask to rephrase instead of listing every clip.
        page = c.get("/cerca?q=empty+dimmi+qualcosa&ai=1").text
        assert "Non ho capito cosa cercare" in page and "Una persona cucina" not in page
        assert written == []
        diag = c.get("/diagnostica?periodo=tutto").text
        assert "2 dom." in diag  # both questions still count (one cheap call each)


def test_no_results_explained_and_italian_species(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from blink_describer.nlsearch import Interpretation, SearchFilters, species_for

    assert species_for("puzzola") == "skunk" and species_for("Volpi") == "fox"
    assert species_for("puzzol") == "skunk" and species_for("rossa") is None
    moved = SearchFilters(words=["puzzola", "rossa"]).with_species_from_words()
    assert moved.animals == ["skunk"] and moved.words == ["rossa"]

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    base = {"vehicles": [], "package": False, "unusual": False, "people_count": 0,
            "people_indoor_visible": 0}  # fmt: skip
    fox = {**base, "animals": ["fox"], "summary": "Una volpe attraversa il prato."}
    cat = {**base, "animals": ["cat"], "summary": "Un gatto sul muretto."}
    _add(db, config, synthetic_clip, NOW - timedelta(days=1), fox, 1)
    _add(db, config, synthetic_clip, NOW - timedelta(hours=2), fox, 2)
    _add(db, config, synthetic_clip, NOW - timedelta(hours=1), cat, 3)
    db.close()

    def interpret(question: str, today: date, cameras: object) -> Interpretation:
        return Interpretation(SearchFilters(words=["puzzola"]), 0.0002)

    app = create_app(config, now=lambda: NOW, interpreter=interpret)
    with TestClient(app, base_url="https://blink.test") as c:
        _login(c)
        page = c.get("/cerca?q=quando+c%27era+una+puzzola&ai=1").text
        assert "Non ho trovato nessuna clip con puzzola." in page
        assert "Ho controllato 3 clip (3 descritte), dal 6 dicembre al 7 dicembre." in page
        assert "Animali visti in quelle clip: volpi (2) e gatto (1)." in page
        keyword = c.get("/cerca?q=giraffa").text  # keyword search explains too
        assert "Non ho trovato nessuna clip con «giraffa»." in keyword
        assert "Ho controllato 3 clip" in keyword


def test_diagnostics_shows_last_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    db.set_setting(
        "backup_last",
        json.dumps({"at": NOW.isoformat(), "status": "done", "message": "", "files": 14,
                    "db_mb": 3.2, "duration_s": 42.0, "missing": ["/etc/cloudflared"]}),
    )  # fmt: skip
    db.close()
    with TestClient(create_app(config, now=lambda: NOW), base_url="https://blink.test") as c:
        _login(c)
        page = c.get("/diagnostica").text
    assert "Backup cifrato su Google Drive" in page and "clip degli ultimi 30 giorni" in page
    assert "riuscito (14 file, database 3.2 MB, 42 s)" in page
    assert "non trovati: /etc/cloudflared" in page


def test_diagnostics_shows_raspberry_pi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setenv("WEB_PASSWORD_HASH", _HASH)
    monkeypatch.setenv("WEB_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("WEB_VAPID_PRIVATE_KEY", PRIVATE)
    config = _config(tmp_path)
    db = Database(config.paths.db_path)
    db.set_setting(
        "pi_status",
        json.dumps({"at": NOW.isoformat(), "temp_c": 54.2, "throttled": 0x50000,
                    "mem_available_percent": 71.0, "swap_used_mb": 0, "load_15m": 0.42,
                    "cpus": 4, "uptime_days": 1.5, "root_used_percent": 31.0,
                    "root_free_gb": 19.6, "read_only": [], "under_voltage_24h": 0,
                    "usb_storage": ["Portable SSD T7: 480M"], "storage_errors_24h": 0,
                    "usb_resets_24h": 1, "last_storage_error": "",
                    "auto_updates": True, "updates_age_days": 0.4,
                    "reboot_pending_days": 0.2}),
    )  # fmt: skip
    db.close()
    with TestClient(create_app(config, now=lambda: NOW), base_url="https://blink.test") as c:
        _login(c)
        page = c.get("/diagnostica").text
    assert "<h2>Raspberry Pi</h2>" in page and "54 °C" in page
    assert "°C · 24 h:" not in page  # older snapshot without the range
    assert "automatici · ultimo oggi · riavvio in attesa (stanotte alle 05:10)" in page
    assert "⚠️ sottotensione dal riavvio, rallentato dal riavvio" in page
    assert "Portable SSD T7: 480M (USB 2)" in page and "ricollegato 1 volta" in page
    assert "0.42 su 4 core" in page and "19.6 GB liberi" in page
