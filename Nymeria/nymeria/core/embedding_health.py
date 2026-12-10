"""Tell the operator when the embedding provider stays down (backlog #668).

Every semantic surface (memory and RAG search, tool search, skill search)
falls back to keyword matching when an embedding call fails, and says so only
in its own result. That is the right degradation and a silent outage: on
2026-10-16 a prepaid balance ran out and two instances
ran keyword-only for 55 days before anyone read a log.

``EmbeddingClient.embed_batch`` reports each remote call's outcome here. When
a provider has failed every call for ``ALERT_AFTER_SECONDS`` (and at least
``ALERT_MIN_FAILURES`` calls), every enabled human admin gets ONE owner alert
for the outage, with a reminder each ``REMIND_AFTER`` while it lasts. The
dedupe is a small file in the data dir, so a restart mid-outage (deploy-sync
restarts on every push) does not alert again. The first success ends the
outage and clears the file, so the next one alerts.

Contract, shared with the client it serves: nothing here raises, and nothing
here blocks an embedding call. The alert itself runs on a daemon thread.

Local embedders are not tracked: their failures are an install problem the
caller's own warning already names, not a vendor outage.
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
# A dispatch that could not complete (no admin yet, the store unreadable) is
# retried, but not on every failed call.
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
    global _streak, _cleared_leftover
    with _lock:
        _streak = None
        _cleared_leftover = False


def note_failure(provider: str, model: str, error: Optional[str]) -> None:
    """A remote embedding call failed outright. Never raises."""
    global _streak
    try:
        now = _monotonic()
        with _lock:
            if _streak is None or _streak.provider != provider or _streak.model != model:
                _streak = _Streak(provider, model, now, _utcnow())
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
    global _streak, _cleared_leftover
    try:
        with _lock:
            had_streak = _streak is not None
            _streak = None
            check_file = had_streak or not _cleared_leftover
            _cleared_leftover = True
        if check_file:
            _clear_outage_record()
    except Exception:  # noqa: BLE001 - must never cost an embedding call
        logger.debug("embedding health: success note failed", exc_info=True)


def _state_path() -> Path:
    from ..config import get_settings

    return Path(get_settings().data_dir) / STATE_FILENAME


def _load_state(path: Path) -> dict:
    """The outage record; anything unreadable reads as none (alerting again
    is the safe failure)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _clear_outage_record() -> None:
    path = _state_path()
    if not path.exists():
        return
    try:
        path.unlink()
        logger.info("Embedding provider is answering again; outage record cleared")
    except OSError as exc:
        logger.warning("Could not clear the embedding outage record: %s", exc)


def _remedy(error: str) -> str:
    lowered = error.lower()
    if any(mark in lowered for mark in ("quota", "credit", "billing", "balance")):
        return (
            "The provider says the account is out of credit or over quota: "
            "top it up, or switch EMBEDDING_PROVIDER (Settings > RAG)."
        )
    if any(
        mark in lowered
        for mark in ("401", "403", "api key", "unauthorized", "authentication", "permission")
    ):
        return (
            "The provider rejected the key: set a working EMBEDDING_API_KEY "
            "(Settings > RAG)."
        )
    return "Check the provider's status and the EMBEDDING_* settings (Settings > RAG)."


def outage_message(streak: _Streak, *, reminder: bool, now: datetime) -> str:
    """The alert text: tag, verdict and remedy first, the provider's words last."""
    down_for = now - streak.started_at
    hours = down_for.total_seconds() / 3600
    if hours >= 48:
        duration = f"{int(hours // 24)} days"
    elif hours >= 1:
        duration = f"{int(hours)} hours"
    else:
        duration = f"{max(int(down_for.total_seconds() // 60), 1)} minutes"
    still = "still failing" if reminder else "failing"
    detail = " ".join((streak.last_error or "no error text").split())
    if len(detail) > _ERROR_DETAIL_CHARS:
        detail = detail[: _ERROR_DETAIL_CHARS - 3].rstrip() + "..."
    return (
        f"[EMBEDDINGS DOWN] Embedding calls are {still} ({duration}): memory, "
        f"tool and skill search are on keyword matching only. "
        f"{_remedy(streak.last_error)} "
        f"Provider: {streak.provider}, model: {streak.model or 'default'}. "
        f"Last error: {detail}"
    )


def _alert_if_due(streak: _Streak) -> None:
    """Send the outage alert unless this outage was already announced."""
    try:
        from .notification_dispatch import send_owner_alert_with_push
        from .service_bootstrap import active_human_admin_ids
        from .storage_paths import write_text_atomic

        now = _utcnow()
        path = _state_path()
        state = _load_state(path)
        announced = False
        reminder = False
        alerted_at = state.get("alerted_at")
        if isinstance(alerted_at, str):
            try:
                last = datetime.fromisoformat(alerted_at)
            except ValueError:
                last = None
            if last is not None:
                announced = now - last < REMIND_AFTER
                reminder = not announced
                # The outage began when it was first announced, not when this
                # process (restarted since) first saw it fail.
                began = state.get("started_at")
                if isinstance(began, str):
                    try:
                        streak.started_at = datetime.fromisoformat(began)
                    except ValueError:
                        pass

        # Logged on every pass (about hourly while the outage lasts), before
        # the dedupe: the log is the channel that survives a broken or
        # tampered notification record.
        message = outage_message(streak, reminder=reminder or announced, now=now)
        logger.warning("%s", message)
        if announced:
            return

        admin_ids = active_human_admin_ids()
        if not admin_ids:
            logger.warning(
                "Embedding provider %s is down and there is no enabled human "
                "admin to notify",
                streak.provider,
            )
            return
        for admin_id in admin_ids:
            send_owner_alert_with_push(message, user_id=admin_id)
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
    except Exception:  # noqa: BLE001 - an alert fault must stay an alert fault
        logger.warning("Embedding outage alert failed", exc_info=True)
