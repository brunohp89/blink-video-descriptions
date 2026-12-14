"""Worker: describes archived clips and sends notifications, one queued job at a time.

``describe`` job: thumbnail, throttle decision, describer chain (local model when the
gaming PC is free, then the cloud models), description stored, notification decision.
If the clip should notify, a separate ``notify`` job is queued, so a failed push is
retried without paying for the description again.

Failures are retried with exponential backoff; after ``max_attempts`` the job is
marked dead and logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from blink_describer.access import AccessMonitor, SystemReader
from blink_describer.billing import BalanceMonitor
from blink_describer.config import AppConfig
from blink_describer.describers.base import DescribeRequest
from blink_describer.describers.chain import DescriberChain
from blink_describer.describers.prompt import ClipContext, reference_photos_for
from blink_describer.digest import DigestSender
from blink_describer.disk import DiskMonitor
from blink_describer.health import HealthMonitor
from blink_describer.media import Keyframe, MediaError, extract_keyframes, make_thumbnail
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.pihealth import StatusReader
from blink_describer.presence import presence_at
from blink_describer.rules.policy import decide_for_description
from blink_describer.rules.throttle import ClipThrottle, ThrottleDecision
from blink_describer.storage import ClipRecord, Database, Job, utc_now

logger = logging.getLogger(__name__)


class RetryableError(RuntimeError):
    """The job could not complete now and should be retried later."""


class Worker:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        chain: DescriberChain,
        notifiers: Sequence[Notifier] = (),
        throttle: ClipThrottle | None = None,
        now: Callable[[], datetime] = utc_now,
        pi_status: StatusReader | None = None,
        access_reader: SystemReader | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._chain = chain
        self._notifiers = list(notifiers)
        self._throttle = throttle or ClipThrottle(config.throttle)
        self._now = now
        self._balance = BalanceMonitor(config, db, self._notifiers)
        self._disk = DiskMonitor(config, db, self._notifiers)
        self._digest = DigestSender(config, db, self._notifiers, now)
        self._health = HealthMonitor(config, db, self._notifiers, now, pi_status=pi_status)
        self._access = AccessMonitor(config, db, self._notifiers, now, reader=access_reader)
        # Throttle decisions per clip, so a retried job does not count twice.
        self._decisions: dict[int, ThrottleDecision] = {}
        # Photos of the household's animals, read once (sent only to describers with
        # use_reference_photos).
        self._references = reference_photos_for(config)

    # --- loop --------------------------------------------------------------------

    def run_once(self) -> bool:
        """Process one due job. Returns False when the queue had nothing due."""
        try:
            self._disk.check(self._now())  # every 10 minutes at most
            self._digest.check()  # once a day, in the evening
            self._health.check()  # every 5 minutes: silent failures
        except Exception:
            logger.exception("disk or digest check failed")
        try:
            self._access.check()  # every 5 minutes: who got into the Pi
        except Exception:
            logger.exception("access check failed")
        job = self._db.claim_job(self._now())
        if job is None:
            return False
        try:
            if job.kind == "describe":
                self._describe(job)
            elif job.kind == "describe_now":  # asked from the app: ignores pause and throttle
                self._describe(job, forced=True)
            elif job.kind == "notify":
                self._notify(job)
            else:
                raise RetryableError(f"unknown job kind {job.kind!r}")
        except (RetryableError, MediaError, NotifyError, OSError) as exc:
            self._reschedule(job, str(exc))
        else:
            self._db.complete_job(job.id, self._now())
        return True

    def run(self, stop: Callable[[], bool]) -> None:
        requeued = self._db.requeue_running(self._now())
        if requeued:
            logger.info("requeued %d jobs left running by a previous stop", requeued)
        logger.info("worker started")
        while not stop():
            if not self.run_once():
                _sleep_until(stop, self._config.worker.poll_s)

    def _reschedule(self, job: Job, error: str) -> None:
        cfg = self._config.worker
        now = self._now()
        if job.attempts >= cfg.max_attempts:
            logger.error(
                "job %d (%s) dead after %d attempts: %s", job.id, job.kind, job.attempts, error
            )
            self._db.fail_job(job.id, error, None, now)
            return
        delay = min(cfg.backoff_base_s * 2 ** (job.attempts - 1), cfg.backoff_max_s)
        logger.warning(
            "job %d (%s) attempt %d failed, retry in %.0f s: %s",
            job.id,
            job.kind,
            job.attempts,
            delay,
            error,
        )
        self._db.fail_job(job.id, error, now + timedelta(seconds=delay), now)

    # --- describe ----------------------------------------------------------------

    def _context(self, clip: ClipRecord) -> ClipContext:
        return ClipContext(
            camera=clip.camera,
            location=self._config.camera_location(clip.camera),
            recorded_at_local=clip.recorded_at_utc.astimezone(self._config.tz),
            duration_s=clip.duration_s,
            household=self._config.household,
            animal_guide=self._config.animal_guide,
            reference_photos=self._references.photos,
            reference_description=self._references.description,
            reference_name=self._references.name,
        )

    def _keyframes(self, clip: ClipRecord, allow_cloud: bool) -> list[Keyframe]:
        if not self._chain.needs_keyframes(allow_cloud):
            return []
        media = self._config.media
        return extract_keyframes(
            clip.archive_path,
            clip.duration_s,
            media.keyframes,
            media.keyframe_max_width,
            media.keyframe_jpeg_quality,
        )

    def _checked(self, clip: ClipRecord) -> ClipRecord:
        """The database is shared with the web app: never use a path outside the archive."""
        archive = self._config.paths.archive_dir.resolve()
        for path in (clip.archive_path, clip.thumb_path):
            if path is not None and not path.resolve().is_relative_to(archive):
                raise RetryableError(f"clip {clip.id}: path outside the archive refused: {path}")
        return clip

    def _describe(self, job: Job, forced: bool = False) -> None:
        clip = self._checked(self._db.get_clip(job.clip_id))
        if clip.thumb_path is None:
            thumb = make_thumbnail(
                clip.archive_path,
                clip.archive_path.with_suffix(".jpg"),
                clip.duration_s * 0.4,
                self._config.worker.thumbnail_width,
            )
            self._db.set_thumb(clip.id, thumb)

        now = self._now()
        if not forced and self._db.is_paused(clip.camera):
            logger.info("clip %d not described: AI paused for %s", clip.id, clip.camera or "all")
            self._store_without_description(clip.id, "paused", now, throttled=False)
            return

        throttled = False
        if not forced:  # a clip asked for from the app does not count towards the throttle
            decision = self._decisions.get(clip.id)
            if decision is None:
                decision = self._throttle.check(clip.camera, clip.recorded_at_utc)
                self._decisions[clip.id] = decision
            throttled = not decision.analyze
            if throttled:
                logger.info("clip %d %s", clip.id, decision.reason)

        if throttled and self._config.throttle.applies_to == "all":
            self._store_without_description(clip.id, "throttled", now)
            return

        context = self._context(clip)
        request = DescribeRequest(
            clip_path=clip.archive_path,
            context=context,
            keyframes=self._keyframes(clip, allow_cloud=not throttled),
        )
        someone_home = self._someone_home(clip)
        result = self._chain.describe(request, allow_cloud=not throttled, someone_home=someone_home)
        self._check_balance(result.errors)
        final = result.final
        if final is None or final.description is None:
            if throttled:
                self._store_without_description(clip.id, result.path or "throttled", now)
                return
            raise RetryableError(f"no describer produced a description ({result.path})")

        desc = final.description
        policy = decide_for_description(
            self._config.notifications,
            desc,
            context.recorded_at_local,
            nobody_home=self._chain.nobody_home(someone_home),
        )
        reasons = policy.reasons
        notify = policy.notify
        age = now - clip.recorded_at_utc
        if notify and age > timedelta(minutes=self._config.ingest.notify_max_age_min):
            logger.info(
                "clip %d would notify but is %.0f min old: skipped",
                clip.id,
                age.total_seconds() / 60,
            )
            notify = False
        if notify and forced and self._db.was_notified(clip.id):
            logger.info("clip %d re-analysed: already notified, not again", clip.id)
            notify = False
        self._db.add_description(
            clip_id=clip.id,
            backend=final.backend,
            provider=final.provider,
            model=final.model,
            summary=desc.summary,
            description=desc.model_dump(),
            raw_text=final.raw_text,
            chain_path=result.path,
            chain_steps=result.step_records(),
            throttled=throttled,
            latency_ms=final.latency_ms,
            cost_usd=result.cost_usd,
            notify=notify,
            notify_reasons=reasons,
            now=now,
        )
        self._decisions.pop(clip.id, None)
        logger.info(
            "clip %d described by %s ($%.5f, %s): %s",
            clip.id,
            final.backend,
            result.cost_usd,
            "notify " + ",".join(reasons) if notify else "no notification",
            desc.summary,
        )
        if notify and self._notifiers:
            self._db.enqueue(clip.id, "notify", now)

    def _someone_home(self, clip: ClipRecord) -> bool | None:
        """Presence at recording time when it is in use ('active'), else None."""
        presence = self._config.presence
        if presence is None or presence.mode != "active":
            return None
        home = presence_at(self._db, presence, clip.recorded_at_utc)
        logger.info(
            "clip %d presence: %s",
            clip.id,
            {True: "someone home", False: "nobody home", None: "unknown"}[home],
        )
        return home

    def _check_balance(self, errors: Sequence[str]) -> None:
        # Alerts must never fail or retry the clip's job.
        try:
            self._balance.check(errors, self._now())
        except Exception:
            logger.exception("balance check failed")

    def _store_without_description(
        self, clip_id: int, path: str, now: datetime, throttled: bool = True
    ) -> None:
        self._db.add_description(
            clip_id=clip_id,
            backend=None,
            provider=None,
            model=None,
            summary=None,
            description=None,
            raw_text=None,
            chain_path=path,
            throttled=throttled,
            latency_ms=None,
            cost_usd=0.0,
            notify=False,
            notify_reasons=(),
            now=now,
        )
        self._decisions.pop(clip_id, None)

    # --- notify ------------------------------------------------------------------

    def build_notification(self, clip: ClipRecord) -> Notification | None:
        record = self._db.latest_description(clip.id)
        if record is None or not record.notify or record.summary is None:
            return None
        local = clip.recorded_at_utc.astimezone(self._config.tz)
        priority = 5 if "unusual" in record.notify_reasons else 3
        web = self._config.web
        base = web.base_url.rstrip("/") if web is not None else None
        return Notification(
            title=f"{clip.camera or 'Camera'} {local:%H:%M}",
            message=record.summary,
            attachment=clip.thumb_path,
            priority=priority,
            click_url=f"{base}/clip/{clip.id}" if base else None,
            image_url=f"{base}/media/thumb/{clip.id}" if base and clip.thumb_path else None,
        )

    def _group(self, clip: ClipRecord, reasons: Sequence[str]) -> tuple[str, int, bool]:
        """(event tag, clips in the event including this one, replace silently).

        A clip of a camera notified within ``group_window_s`` of the previous one joins
        its event: the phone notification is replaced instead of a new one popping up,
        and it only rings again when the clip brings a reason the event did not have.
        """
        window = self._config.notifications.group_window_s
        tag = f"clip-{clip.id}"
        if window <= 0:
            return tag, 1, False
        previous = self._db.recent_event(clip.camera, self._now() - timedelta(seconds=window))
        if previous is None:
            return tag, 1, False
        count, seen = self._db.event_clips(previous)
        return previous, count + 1, set(reasons) <= seen

    def _notify(self, job: Job) -> None:
        clip = self._checked(self._db.get_clip(job.clip_id))
        notification = self.build_notification(clip)
        record = self._db.latest_description(clip.id)
        if notification is None or record is None:
            return
        tag, count, silent = self._group(clip, record.notify_reasons)
        if count > 1:
            notification = replace(notification, title=f"{notification.title} · {count} clip")
        notification = replace(notification, tag=tag, silent=silent)
        for notifier in self._notifiers:
            if silent and notifier.channel != "webpush":
                continue  # channels that cannot replace a notification stay quiet
            notifier.send(notification)
            self._db.add_notification(
                clip.id,
                notifier.channel,
                notification.title,
                notification.message,
                self._now(),
                event_tag=tag,
            )
        logger.info(
            "clip %d notified%s: %s",
            clip.id,
            f" (event of {count} clips{', silent' if silent else ''})" if count > 1 else "",
            notification.message,
        )


def _sleep_until(stop: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not stop() and time.monotonic() < deadline:
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
