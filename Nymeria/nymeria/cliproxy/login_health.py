"""CLIProxy login health: classify each subscription login, warn admins.

A CLIProxy subscription login dies silently. The proxy keeps "retrying" an
expired refresh token forever, every request on the login fails locally as
503 ``auth_unavailable``, and nothing tells the operator (2026-10-19: every
Claude-backed instance was down ~37 h before a user mentioned it). This
module is the before-the-fact half: a pure classifier over the proxy's
auth-file listing (also behind the ``/provider cliproxy`` badges), plus a
periodic watch in the API process that notifies enabled human admins when a
login starts failing its token refresh or has lapsed, and again when it
recovers.

What the listing can and cannot say (pinned proxy source, v8.0.29,
``conductor_refresh.go`` and the management ``auth_files.go``):

- While the access token is still valid, a FAILED refresh leaves the entry's
  ``status`` and ``status_message`` untouched. The only visible sign is
  ``last_refresh`` (stamped on success only) going stale.
- Once the token is dead the listing reports ``status: error`` with an
  auth-family ``status_message`` ("invalid grant (retrying)",
  "unauthorized (refresh token invalid)", "token expired", "unauthorized",
  "invalid_grant"). Per-request cooldowns ("transient upstream error",
  "quota exhausted", "not_found", "request failed", "cloudflare challenge",
  "payment_required") are not login problems and never alert.

So the early warning is Claude-only: its cadence is known (see the
constants), other providers' is not, and they get the lapse alert alone.

One blind spot, also from the source: the listing's ``last_refresh`` is the
proxy's IN-MEMORY last success, zeroed when it loads auth files at boot
(``sdk/auth/filestore.go``) and on a fresh login, and set again only by the
next successful refresh (up to 4 h later). A Claude entry without it is "no
evidence": it never raises an alert, and it never clears one it cannot
disprove (``LoginHealth.cannot_clear``), so a proxy restart mid-warning
cannot produce a false "healthy again".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .catalog import CLIProxyProviderSpec, list_cliproxy_providers
from .management_client import (
    CLIProxyAuthError,
    CLIProxyManagementError,
    auth_entry_matches_spec,
    login_account_label,
)

logger = logging.getLogger(__name__)

HEALTHY = 0
REFRESH_FAILING = 1
LAPSED = 2

LOGIN_HEALTH_STATE_FILENAME = "cliproxy_login_health.json"

# Claude's refresh cadence, the basis of the early warning. The proxy
# refreshes a Claude login when its access token has CLAUDE_REFRESH_LEAD
# left (`ClaudeAuthenticator.RefreshLead`, 4 h from the first vendored proxy
# through v8.0.29), and Anthropic's OAuth access token lives 8 h (every
# Claude auth file since April 2026: `expired` - `last_refresh` = 8 h). A
# healthy login therefore refreshes every 4 h, and `last_refresh` older than
# lead + grace means the scheduled refresh failed, with the remaining
# lifetime left before requests fail. If either number drifts (a proxy
# upgrade or an Anthropic change), the symptom is a refresh-failing warning
# followed by a "healthy again" note every cycle: re-measure and update both.
CLAUDE_REFRESH_LEAD = timedelta(hours=4)
CLAUDE_ACCESS_TOKEN_LIFETIME = timedelta(hours=8)
REFRESH_STALE_GRACE = timedelta(minutes=30)

# Substrings of an auth-family `status_message` (casefolded). "refresh
# token" also covers "unauthorized (refresh token invalid)".
_LAPSE_MARKERS = (
    "invalid grant",
    "invalid_grant",
    "refresh token",
    "token expired",
    "unauthorized",
)

_FRACTION = re.compile(r"(\.\d{6})\d+")


@dataclass(frozen=True)
class LoginHealth:
    """One login's health: ``phase`` plus what the copy needs to say."""

    phase: int
    # The proxy's own status_message when LAPSED ("" when it gave none).
    detail: str = ""
    # REFRESH_FAILING only: estimated hours until requests start failing.
    hours_left: Optional[float] = None
    # A HEALTHY reading that lacks the evidence to clear an earlier alert of
    # these phases (see the module docstring's blind spot): the watch keeps
    # such an alert standing instead of announcing a recovery it cannot see.
    cannot_clear: frozenset[int] = frozenset()


def parse_proxy_timestamp(value: Any) -> Optional[datetime]:
    """An aware UTC datetime from the listing's RFC 3339 stamps, or None.

    The proxy writes nanosecond fractions with a +08:00 offset
    ("2026-10-19T06:50:45.918943581+08:00"); trimmed to microseconds so
    every supported Python parses it. A naive stamp is read as UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = _FRACTION.sub(r"\1", value.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def spec_for_entry(entry: Mapping[str, Any]) -> Optional[CLIProxyProviderSpec]:
    """The catalog target a listed auth-file entry belongs to, or None."""
    for spec in list_cliproxy_providers():
        if auth_entry_matches_spec(dict(entry), spec):
            return spec
    return None


def classify_login_health(
    entry: Mapping[str, Any], *, now: Optional[datetime] = None
) -> LoginHealth:
    """Classify one ENABLED auth-file entry (callers skip disabled ones).

    LAPSED: the proxy reports an auth-family error, or a Claude login is
    past its estimated access-token expiry with no successful refresh.
    REFRESH_FAILING: a Claude login missed its scheduled refresh but its
    access token still has life left. Everything else is HEALTHY,
    including per-request cooldowns, which clear on their own; a HEALTHY
    reading without evidence carries ``cannot_clear``.
    """
    current = now or datetime.now(timezone.utc)
    status = str(entry.get("status") or "").strip().casefold()
    message = str(entry.get("status_message") or "").strip()
    if status == "error" and any(
        marker in message.casefold() for marker in _LAPSE_MARKERS
    ):
        return LoginHealth(LAPSED, detail=message)
    # An error the proxy did not explain (it reconciles an expired token to
    # `error` before the boot-time refresh writes a reason) proves nothing.
    unexplained_error = status == "error" and not message
    spec = spec_for_entry(entry)
    if spec is not None and spec.id == "claude":
        last = parse_proxy_timestamp(entry.get("last_refresh"))
        if last is None:
            return LoginHealth(
                HEALTHY,
                cannot_clear=frozenset(
                    {REFRESH_FAILING, LAPSED} if unexplained_error else {REFRESH_FAILING}
                ),
            )
        if current - last > CLAUDE_REFRESH_LEAD + REFRESH_STALE_GRACE:
            remaining = last + CLAUDE_ACCESS_TOKEN_LIFETIME - current
            if remaining <= timedelta(0):
                # Timing evidence, not the proxy's words: a cooldown message
                # sitting in status_message says nothing about the lapse.
                return LoginHealth(LAPSED, detail="access token expired")
            return LoginHealth(
                REFRESH_FAILING, hours_left=remaining.total_seconds() / 3600.0
            )
    if unexplained_error:
        return LoginHealth(HEALTHY, cannot_clear=frozenset({REFRESH_FAILING, LAPSED}))
    return LoginHealth(HEALTHY)


def hours_left_text(hours_left: Optional[float]) -> str:
    """Phrase for the time left ("in about N hours", "within the hour").

    Floors, never ceils: understating the time left is the safe direction.
    """
    if hours_left is None or hours_left < 1:
        return "within the hour"
    hours = math.floor(hours_left)
    return f"in about {hours} hour{'s' if hours != 1 else ''}"


def _target_name(entry: Mapping[str, Any], spec: Optional[CLIProxyProviderSpec]) -> str:
    if spec is not None:
        return spec.id
    return str(entry.get("provider") or entry.get("type") or "unknown").strip().lower()


def _summary(phase: int, health: LoginHealth, target: str, account: str) -> str:
    """Owner-alert copy (#406): the notification centre keeps 200 characters
    and an email's subject is derived from the opening, so the ``[TAG]``,
    the state and the command come first and the proxy's words last."""
    who = f"CLIProxy {target} login" + (f" ({account})" if account else "")
    command = f"/provider cliproxy {target}"
    if phase == LAPSED:
        text = (
            f"[LOGIN LAPSED] {who} has lapsed: requests on it fail until you"
            f" re-login with {command}."
        )
        if health.detail:
            text += f" Proxy status: {health.detail}."
        return text
    if phase == REFRESH_FAILING:
        return (
            f"[LOGIN FAILING] {who} is failing its token refresh: requests on"
            f" it stop {hours_left_text(health.hours_left)} unless you"
            f" re-login with {command}."
        )
    return f"[LOGIN RECOVERED] {who} is healthy again; no action needed."


@dataclass(frozen=True)
class _Group:
    health: LoginHealth
    target: str
    account: str


def _group_entries(
    entries: Sequence[Any], now: datetime
) -> dict[str, _Group]:
    """Healthiest enabled entry per (target, account).

    A v8 re-login writes a new file beside the legacy one and merges them
    only after the first request, so for a while a dead legacy entry and a
    fresh healthy one describe the SAME login; the proxy serves from the
    healthy one, so the healthy one speaks for the account. Between two
    HEALTHY readings the one with evidence wins.
    """
    groups: dict[str, _Group] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "").strip().casefold()
        if entry.get("disabled") or status == "disabled":
            continue
        spec = spec_for_entry(entry)
        target = _target_name(entry, spec)
        account = login_account_label(dict(entry))
        key = f"{target}:{account or entry.get('name') or entry.get('id') or ''}"
        health = classify_login_health(entry, now=now)
        prior = groups.get(key)
        if prior is None or _rank(health) < _rank(prior.health):
            groups[key] = _Group(health=health, target=target, account=account)
    return groups


def _rank(health: LoginHealth) -> tuple[int, int]:
    return (health.phase, len(health.cannot_clear))


def _load_state(path: Path) -> dict[str, int]:
    """Dedupe state; anything unreadable or malformed reads as empty (a pure
    cache: the worst case is one repeated notification)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in raw.items()
        if isinstance(value, int) and not isinstance(value, bool)
    }


def sweep_login_health(
    entries: Sequence[Any],
    data_dir: Path,
    *,
    admin_ids: Sequence[str],
    now: Optional[datetime] = None,
) -> int:
    """One pass over a fetched listing: notify on change, persist dedupe.

    A login notifies when its phase RISES above the last one notified
    (healthy -> refresh failing -> lapsed), and once more ("healthy again")
    when it returns to healthy after any notification, which also re-arms
    it; a healthy reading that cannot clear the standing alert holds it
    instead. With no admin to tell nothing is marked notified, so an admin
    enabled mid-outage still hears. Every unhealthy login is logged at
    WARNING on every pass (the log survives a broken notification store).
    Logins that vanish from the listing, or are disabled, drop out of the
    state silently. Returns the number of logins a notification went out for.

    Each note is an owner alert per admin (#514):
    ``notification_dispatch.send_owner_alert_with_push`` writes the in-app
    row, fans out to that admin's resolved notification profile (email
    needs no model, so it works while the login is dead) and keeps the
    device push this watch always sent.
    """
    from ..core.notification_dispatch import send_owner_alert_with_push
    from ..core.storage_paths import write_text_atomic

    current = now or datetime.now(timezone.utc)
    groups = _group_entries(entries, current)
    state_path = Path(data_dir) / LOGIN_HEALTH_STATE_FILENAME
    state = _load_state(state_path)
    new_state: dict[str, int] = {}
    notified = 0

    unhealthy = any(group.health.phase > HEALTHY for group in groups.values())
    if unhealthy and not admin_ids:
        logger.warning("CLIProxy login watch has no enabled human admin to notify")

    for key, group in groups.items():
        health = group.health
        phase = health.phase
        prior = state.get(key)
        summary = _summary(phase, health, group.target, group.account)
        if phase > HEALTHY:
            logger.warning("%s", summary)
            news = prior is None or phase > prior
        elif prior and prior in health.cannot_clear:
            news = False
        else:
            news = bool(prior)
        if news and admin_ids:
            for admin_id in admin_ids:
                send_owner_alert_with_push(summary, user_id=admin_id)
            notified += 1
            following = phase if phase > HEALTHY else None
        else:
            following = prior
        if following is not None:
            new_state[key] = following

    if new_state != state:
        try:
            write_text_atomic(state_path, json.dumps(new_state, indent=2))
        except OSError as exc:
            logger.warning("Could not persist CLIProxy login watch state: %s", exc)
    return notified


class CLIProxyLoginWatch:
    """The periodic pass, with its management-key latch (one per process).

    The proxy bans an IP for ~30 minutes after 5 consecutive bad management
    keys, and that ban would also break the admin's own login flows from
    this process. So the FIRST auth failure suspends the watch until the
    configured key changes. An unreachable proxy is logged once per streak
    and retried next pass: it neither notifies nor latches.
    """

    def __init__(self) -> None:
        self._suspended_for: Optional[str] = None
        self._unreachable = False

    async def run_pass(
        self,
        settings: Any,
        *,
        client_factory: Callable[[Any], Any],
        admin_ids_getter: Callable[[], Sequence[str]],
        now: Optional[datetime] = None,
    ) -> int:
        minutes = int(getattr(settings, "cliproxy_login_check_minutes", 0) or 0)
        if minutes <= 0:
            return 0
        key = (getattr(settings, "cliproxy_management_key", None) or "").strip()
        fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
        if self._suspended_for is not None:
            if fingerprint == self._suspended_for:
                return 0
            self._suspended_for = None
        client = client_factory(settings)
        if client is None:
            return 0
        try:
            entries = await client.list_auth_files()
        except CLIProxyAuthError as exc:
            self._suspended_for = fingerprint
            logger.warning(
                "CLIProxy login watch paused until CLIPROXY_MANAGEMENT_KEY"
                " changes: %s",
                exc,
            )
            return 0
        except CLIProxyManagementError as exc:
            if not self._unreachable:
                logger.warning(
                    "CLIProxy login watch could not read the auth-file list"
                    " (retrying each pass): %s",
                    exc,
                )
                self._unreachable = True
            return 0
        if self._unreachable:
            logger.info("CLIProxy login watch reached the proxy again")
            self._unreachable = False
        data_dir = Path(settings.data_dir)

        def _sweep() -> int:
            # The admin enumeration is a sync accounts-repo read, so it runs
            # in the worker thread with the sweep, off the event loop.
            return sweep_login_health(
                entries, data_dir, admin_ids=list(admin_ids_getter()), now=now
            )

        return await asyncio.to_thread(_sweep)
