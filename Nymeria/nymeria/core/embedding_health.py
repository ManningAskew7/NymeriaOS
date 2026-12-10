"""Tell the operator when the embedding provider stays down (backlog #668).

Every semantic surface (memory and RAG search, tool search, skill search)
falls back to keyword matching when an embedding call fails, and says so only
in its own result. That is the right degradation and a silent outage: on
2026-10-16 a prepaid balance ran out and two instances
ran keyword-only for 55 days before anyone read a log.

``EmbeddingClient.embed_batch`` reports each remote call's outcome here. When
a provider has failed every call for ``ALERT_AFTER_SECONDS`` (and at least
``ALERT_MIN_FAILURES`` calls), every enabled human admin gets ONE owner alert
for the outage, with a reminder each ``REMIND_AFTER`` while it lasts. Within
a process the dedupe is in memory; a small file in the data dir carries it
across a restart mid-outage (deploy-sync restarts on every push). The first
success ends the outage and clears both, so the next one alerts.

Contract, shared with the client it serves: nothing here raises, and nothing
here blocks an embedding call. The alert itself runs on a daemon thread.

Not tracked: local embedders, and a remote provider with no usable key
(``EmbeddingClient`` skips the report). Both are an install or config state
the caller's own warning already names, not a vendor outage, and neither
ever succeeds to end one.

One embedding provider and model per process is assumed (one
``EMBEDDING_*`` config): any tracked success ends the outage.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# A blip, a rate-limit burst or a provider restart clears well inside this.
ALERT_AFTER_SECONDS = 15 * 60
ALERT_MIN_FAILURES = 3
REMIND_AFTER = timedelta(days=7)
# How often a standing outage is looked at again: the log line, the weekly
# reminder check, and a retry when no admin could be found. Never on every
# failed call.
RETRY_DISPATCH_SECONDS = 60 * 60
STATE_FILENAME = "embedding_health.json"
# The alert's in-app row keeps 200 characters, so the provider's own words go
# last and are bounded.
_ERROR_DETAIL_CHARS = 300


@dataclass
class _Streak:
    provider: str
    model: str
    started_mono: float
    started_at: datetime
    failures: int = 0
    last_error: str = ""
    dispatch_tried_mono: Optional[float] = None


_lock = threading.Lock()
_streak: Optional[_Streak] = None
# When THIS process last sent the alert for the current streak. The record on
# disk is for the next process; this one must not depend on that write having
# worked, or a read-only data dir turns one alert into one an hour.
_announced_at: Optional[datetime] = None
# Whether this process has looked for a leftover outage record on a success
# (an outage that began before a restart and ended after it).
_cleared_leftover = False


def _monotonic() -> float:
    return time.monotonic()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _spawn(work: Callable[[], None]) -> None:
    """Run ``work`` off the caller's thread. A seam: tests run it inline."""
    threading.Thread(target=work, name="embedding-health-alert", daemon=True).start()


def reset_for_tests() -> None:
    """Forget the current streak (the suite's per-test pin calls this)."""
    global _streak, _announced_at, _cleared_leftover
    with _lock:
        _streak = None
        _announced_at = None
        _cleared_leftover = False


def note_failure(provider: str, model: str, error: Optional[str]) -> None:
    """A remote embedding call failed outright. Never raises."""
    global _streak, _announced_at
    try:
        now = _monotonic()
        with _lock:
            if _streak is None or _streak.provider != provider or _streak.model != model:
                # A different provider or model is a different outage.
                _streak = _Streak(provider, model, now, _utcnow())
                _announced_at = None
            streak = _streak
            streak.failures += 1
            streak.last_error = error or streak.last_error
            if streak.failures < ALERT_MIN_FAILURES:
                return
            if now - streak.started_mono < ALERT_AFTER_SECONDS:
                return
            tried = streak.dispatch_tried_mono
            if tried is not None and now - tried < RETRY_DISPATCH_SECONDS:
                return
            streak.dispatch_tried_mono = now
            snapshot = _Streak(
                streak.provider,
                streak.model,
                streak.started_mono,
                streak.started_at,
                streak.failures,
                streak.last_error,
            )
        _spawn(lambda: _alert_if_due(snapshot))
    except Exception:  # noqa: BLE001 - must never cost an embedding call
        logger.debug("embedding health: failure note failed", exc_info=True)


def note_success() -> None:
    """A remote embedding call returned vectors: any outage is over."""
    global _streak, _announced_at, _cleared_leftover
    try:
        with _lock:
            had_streak = _streak is not None
            _streak = None
            _announced_at = None
            check_file = had_streak or not _cleared_leftover
            _cleared_leftover = True
        if check_file:
            _clear_outage_record()
    except Exception:  # noqa: BLE001 - must never cost an embedding call
        logger.debug("embedding health: success note failed", exc_info=True)


def _is_same_streak(snapshot: _Streak) -> bool:
    """Whether the live streak is the one ``snapshot`` was taken from. Call
    with ``_lock`` held. A streak's start time is its identity: a success
    ends it, and the next failure opens another with a new start."""
    return (
        _streak is not None
        and _streak.started_mono == snapshot.started_mono
        and (_streak.provider, _streak.model) == (snapshot.provider, snapshot.model)
    )


def _state_path() -> Path:
    from ..config import get_settings

    return Path(get_settings().data_dir) / STATE_FILENAME


def _aware_past(value: object, now: datetime) -> Optional[datetime]:
    """``value`` as a timezone-aware moment not after ``now``, else None."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None or moment > now:
        return None
    return moment


def _load_record(path: Path, streak: _Streak, now: datetime) -> dict:
    """The saved record of THIS outage: ``alerted_at`` (and ``started_at``
    when usable) as datetimes, or ``{}``.

    Anything else reads as no record, because alerting again is the safe
    failure: an unreadable file, a record of another provider or model (the
    operator switched embedder mid-outage, and the old one never succeeded to
    clear it), a timestamp with no timezone, or one in the future (a planted
    or clock-skewed record would otherwise mute the alert until a success).
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if raw.get("provider") != streak.provider or raw.get("model") != streak.model:
        return {}
    alerted_at = _aware_past(raw.get("alerted_at"), now)
    if alerted_at is None:
        return {}
    record = {"alerted_at": alerted_at}
    started_at = _aware_past(raw.get("started_at"), now)
    if started_at is not None:
        record["started_at"] = started_at
    return record


def _admin_ids() -> list[str]:
    """Enabled human admins, read from the accounts store itself.

    Not through the in-process agent: the Docker worker embeds too (it
    indexes each completed TODO) and builds no agent, so the agent-based
    lookup found nobody there and would load the agent module to do it.
    """
    from ..config import get_settings
    from .accounts import AccountsRepo
    from .service_bootstrap import active_human_admin_ids

    settings = get_settings()
    db_path = Path(settings.data_dir) / "accounts.db"
    if not db_path.exists():
        # Opening the repo would create an empty store in a data dir that
        # has none.
        return []
    return active_human_admin_ids(AccountsRepo.from_settings(settings, db_path))


def _clear_outage_record() -> None:
    path = _state_path()
    if not path.exists():
        return
    try:
        path.unlink(missing_ok=True)
        logger.info("Embedding provider is answering again; outage record cleared")
    except OSError as exc:
        logger.warning("Could not clear the embedding outage record: %s", exc)


def _remedy(error: str) -> str:
    lowered = error.lower()
    if any(mark in lowered for mark in ("quota", "credit", "billing", "balance")):
        return (
            "The account is out of credit or over quota: top it up, or "
            "switch EMBEDDING_PROVIDER (Settings > RAG)."
        )
    if any(
        mark in lowered
        for mark in (
            "401", "403", "api key", "api_key", "unauthorized", "authentication", "permission",
        )
    ):
        return (
            "The provider rejected the key: set a working EMBEDDING_API_KEY "
            "(Settings > RAG)."
        )
    return "Check the provider's status and the EMBEDDING_* settings (Settings > RAG)."


def _count(number: int, unit: str) -> str:
    return f"{number} {unit}" if number == 1 else f"{number} {unit}s"


def outage_message(streak: _Streak, *, reminder: bool, now: datetime) -> str:
    """The alert text. Tag, verdict and remedy fit the in-app row's 200
    characters (the owner-alert convention, #406); the detail and the
    provider's own words follow for the channels that carry them."""
    down_for = now - streak.started_at
    hours = down_for.total_seconds() / 3600
    if hours >= 48:
        duration = _count(int(hours // 24), "day")
    elif hours >= 1:
        duration = _count(int(hours), "hour")
    else:
        duration = _count(max(int(down_for.total_seconds() // 60), 1), "minute")
    verdict = "still down" if reminder else "down"
    detail = " ".join((streak.last_error or "no error text").split())
    if len(detail) > _ERROR_DETAIL_CHARS:
        detail = detail[: _ERROR_DETAIL_CHARS - 3].rstrip() + "..."
    return (
        f"[EMBEDDINGS DOWN] The embedding provider is {verdict} ({duration}). "
        f"{_remedy(streak.last_error)} "
        f"Until it answers, memory, tool and skill search are on keyword "
        f"matching only. "
        f"Provider: {streak.provider}, model: {streak.model or 'default'}. "
        f"Last error: {detail}"
    )


def _alert_if_due(streak: _Streak) -> None:
    """Send the outage alert unless this outage was already announced."""
    global _announced_at
    try:
        from .notification_dispatch import send_owner_alert_with_push
        from .storage_paths import write_text_atomic

        now = _utcnow()
        path = _state_path()
        record = _load_record(path, streak, now)
        with _lock:
            sent_here = _announced_at
        last_alert = max(
            (t for t in (record.get("alerted_at"), sent_here) if t is not None),
            default=None,
        )
        # The outage began when it was first announced, not when this
        # process (restarted since) first saw it fail.
        if "started_at" in record:
            streak.started_at = min(streak.started_at, record["started_at"])
        announced = last_alert is not None and now - last_alert < REMIND_AFTER

        # Logged on every pass (about hourly while the outage lasts), before
        # the dedupe: the log is the channel that survives a broken or
        # tampered notification record.
        message = outage_message(streak, reminder=last_alert is not None, now=now)
        logger.warning("%s", message)
        if announced:
            return

        admin_ids = _admin_ids()
        if not admin_ids:
            logger.warning(
                "Embedding provider %s is down and there is no enabled human "
                "admin to notify",
                streak.provider,
            )
            return
        for admin_id in admin_ids:
            send_owner_alert_with_push(message, user_id=admin_id)
        # The sends can take seconds, and the provider may have answered
        # meanwhile. A record written for an outage that is already over
        # would outlive it and mute the next one for a week, so the outage
        # is marked announced only while it is still the SAME streak (a new
        # one that began during the send is a different outage).
        with _lock:
            still_down = _is_same_streak(streak)
            if still_down:
                _announced_at = now
        if not still_down:
            logger.info(
                "Embedding provider %s answered while its outage alert was "
                "being sent; no outage record kept",
                streak.provider,
            )
            return
        try:
            write_text_atomic(
                path,
                json.dumps(
                    {
                        "alerted_at": now.isoformat(),
                        "started_at": streak.started_at.isoformat(),
                        "provider": streak.provider,
                        "model": streak.model,
                    },
                    indent=2,
                ),
            )
        except OSError as exc:
            logger.warning(
                "Could not save the embedding outage record (%s): a restart "
                "during this outage will alert again",
                exc,
            )
        # A success that landed during the write found no file to clear.
        with _lock:
            ended_meanwhile = not _is_same_streak(streak)
        if ended_meanwhile:
            _clear_outage_record()
    except Exception:  # noqa: BLE001 - an alert fault must stay an alert fault
        logger.warning("Embedding outage alert failed", exc_info=True)
