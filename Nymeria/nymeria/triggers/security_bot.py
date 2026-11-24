"""Security log bot: collects security events and pulses them to a triage thread.

A thin client in the Twitch bot's mould (``triggers/twitch_bot.py``): events
are buffered, then delivered as one fenced batch per pulse over ``POST /chat``
to a triage thread, which escalates to a callable analyst thread and alerts
the owner. The bot itself runs no agent and holds no vendor credentials.

Inputs:
- Syslog pushed by the NAS (or any device) to :class:`SyslogReceiver`.
- Microsoft Graph sign-ins, directory audits and Defender alerts, polled
  through the API (``POST /security/collect``), which holds the app-only
  credential; the Intune inventory (``GET /security/devices``) feeds enrichment.

What differs from the Twitch bot, on purpose:
- At-least-once delivery. Events land in a durable spool
  (``core/security_events.SecuritySpool``) before they can be pulsed, and the
  committed cursor advances only when a relay definitely landed; a batch sent
  again says so. A dropped batch is the worse failure here.
- Enrichment in code. Each event is tagged ``{managed}``/``{unmanaged-device}``
  from the Intune inventory, ``{first-seen-*}`` from a learned per-account
  baseline, ``{off-hours}`` and ``{allowlisted}``; destructive file bursts and
  failed-login bursts synthesize a high-priority event.
- A fast path: a high-priority event triggers an immediate turn (with a
  cooldown) instead of waiting for the pulse.
- A dead-man's switch that needs no model: a silent source, a failing Graph
  credential or a relay that keeps failing alerts the owner through
  ``POST /notifications/external``.

The bot never writes thread config: the triage and analyst threads are set
up by the operator (``docs/chat-apps/security-bot.md``).
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import ipaddress
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from ..core.security_events import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    SecurityEvent,
    SecuritySpool,
    batch_id,
    compose_prompt,
    is_noise,
    parse_time,
    select_batch,
    spool_root,
    utcnow,
)
from ..core.storage_paths import write_text_atomic
from .security_syslog import (
    DESTRUCTIVE_FILE_KINDS,
    SyslogReceiver,
    parse_networks,
    parse_syslog,
    to_event,
)

logger = logging.getLogger(__name__)

SERVICE_NAME = "security-bot"
PLATFORM = "securitylog"

#: Relay outcomes from ``consume_chat_stream_with_recovery`` that mean the
#: server accepted the turn. ``lost`` is deliberately absent: the turn may or
#: may not have run, so the batch is sent again with a redelivery note.
#: ``queued`` is absent too: the server's prompt queue is in memory, so an API
#: restart before the queued prompt runs would lose the batch. It is sent
#: again on the next pulse (no failure backoff), with the redelivery note.
DELIVERED_OUTCOMES = frozenset({"completed", "recovered", "dispatched"})

RETRY_INITIAL_SECONDS = 30
RETRY_MAX_SECONDS = 600
#: After a delivery that left a backlog, the next batch follows this soon, as
#: long as the backlog is modest. A larger one (a flood) drains at the pulse
#: interval instead, so attacker-chosen lines cannot buy a turn every 10 s.
DRAIN_SECONDS = 10
DRAIN_BACKLOG_LIMIT = 1000
#: Inbox lines kept for a retry after a failed spool write.
INBOX_RETRY_CAP = 20000
INGEST_FLUSH_SECONDS = 1.0
GRAPH_ERROR_RETRY_SECONDS = 120
HEALTH_CHECK_SECONDS = 60
ALERT_REPEAT_SECONDS = 3600
GRAPH_FAILING_MINUTES = 15
RELAY_FAILING_MINUTES = 15
BASELINE_SAVE_SECONDS = 300
PRUNE_SECONDS = 6 * 3600

BURST_DESTRUCTIVE_WINDOW = timedelta(minutes=5)
BURST_FAILED_LOGIN_WINDOW = timedelta(minutes=10)
BASELINE_CAP = 500
#: Accounts the baseline tracks; past this the least recently active is evicted.
BASELINE_ACTORS_CAP = 5000
#: Burst counters tracked at once; past this, counters idle for a window go.
BURST_KEYS_CAP = 5000
#: How late a record may arrive and still count toward a burst: Entra
#: publishes sign-ins minutes late, so arrival order is not event order.
BURST_LATE_ALLOWANCE = timedelta(minutes=30)
#: Records one counter keeps (at least this, else twice its threshold) and
#: all counters keep; past the total, the stalest half of the counters go.
BURST_RECORDS_MIN = 100
BURST_RECORDS_TOTAL_CAP = 200_000
#: Recent burst spans each counter remembers for its cooldown.
BURST_SPANS_KEPT = 8
#: Distinct values a burst line lists per field (error codes, IPs, hosts),
#: and the characters the list may use (the line renders a value up to 160).
BURST_LIST_CAP = 6
BURST_LIST_CHARS = 110
BURST_LIST_VALUE_CHARS = 48

#: Non-interactive sign-in failures worth a line: attack-shaped Entra error
#: codes (bad password, locked or malicious IP, disabled or unknown account,
#: bad domain, blocked by Conditional Access or security defaults). Every
#: other non-interactive failure is a token refresh, an MFA prompt or an
#: expiry: thousands a day, so they are dropped before enrichment and never
#: feed a failed-login burst.
NONINTERACTIVE_ATTACK_CODES = frozenset(
    {"50126", "50053", "50057", "50034", "50128", "53003", "530032"}
)

PAUSE_FILE = "paused"
BASELINE_FILE = "baseline.json"

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


# ── Config ──────────────────────────────────────────────────────────────────


@dataclass
class BusinessHours:
    """``"mon-fri 07:00-19:00"``: days (a range or comma list) and a time span."""

    days: frozenset[int] = frozenset(range(5))
    start: tuple[int, int] = (7, 0)
    end: tuple[int, int] = (19, 0)

    @classmethod
    def parse(cls, spec: str) -> "BusinessHours":
        spec = (spec or "").strip().lower()
        if not spec:
            return cls()
        match = re.fullmatch(
            r"(?:(?P<days>[a-z,\- ]+?)\s+)?(?P<sh>\d{1,2}):(?P<sm>\d{2})-(?P<eh>\d{1,2}):(?P<em>\d{2})",
            spec,
        )
        if not match:
            raise ValueError(f"invalid business hours {spec!r} (want e.g. 'mon-fri 07:00-19:00')")
        days: set[int] = set()
        for part in (match.group("days") or "mon-fri").replace(" ", "").split(","):
            if "-" in part:
                first, last = part.split("-", 1)
                a, b = _DAYS.index(first[:3]), _DAYS.index(last[:3])
                days.update(range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)])
            elif part:
                days.add(_DAYS.index(part[:3]))
        return cls(
            days=frozenset(days),
            start=(int(match.group("sh")), int(match.group("sm"))),
            end=(int(match.group("eh")), int(match.group("em"))),
        )

    def contains(self, moment: datetime, tz: tzinfo) -> bool:
        local = moment.astimezone(tz)
        if local.weekday() not in self.days:
            return False
        minutes = local.hour * 60 + local.minute
        return self.start[0] * 60 + self.start[1] <= minutes < self.end[0] * 60 + self.end[1]


@dataclass
class SecurityBotConfig:
    user_id: str = "default"
    thread_id: str = "security-triage"
    analyst_tool: str = "SecurityAnalyst"
    pulse_interval: int = 60
    alert_cooldown_seconds: int = 30
    max_lines: int = 500
    max_events: int = 10000
    syslog_tcp_port: int = 5514
    syslog_udp_port: int = 0
    syslog_allowed_senders: str = ""
    syslog_rate_per_second: float = 500.0
    graph_sources: tuple[str, ...] = ("entra_signins", "entra_audits", "defender_alerts")
    graph_poll_seconds: int = 120
    graph_lookback_minutes: int = 60
    device_refresh_minutes: int = 60
    timezone_name: str = "UTC"
    business_hours: str = "mon-fri 07:00-19:00"
    allowlist_accounts: str = ""
    home_countries: str = ""
    learning_days: int = 7
    burst_destructive_count: int = 50
    burst_failed_login_count: int = 5
    silence_minutes: int = 120
    retention_days: int = 90
    late_after_minutes: int = 15

    @property
    def tz(self) -> tzinfo:
        try:
            return ZoneInfo(self.timezone_name or "UTC")
        except Exception:  # noqa: BLE001 - a bad zone name falls back loudly
            logger.warning("Security bot: unknown timezone %r, using UTC", self.timezone_name)
            return timezone.utc


# ── Enrichment ──────────────────────────────────────────────────────────────


def normalize_account(value: str) -> str:
    """``DOMAIN\\joe``, ``joe@example.com`` and ``Joe`` all become ``joe``."""
    value = (value or "").strip().lower()
    if "\\" in value:
        value = value.rsplit("\\", 1)[1]
    if "@" in value:
        value = value.split("@", 1)[0]
    return value


def normalize_device(value: str) -> str:
    """Device names compare case-insensitively, without a DNS suffix, at the
    15-character NetBIOS length a NAS reports."""
    value = (value or "").strip().lower()
    if not value:
        return ""
    try:
        ipaddress.ip_address(value)
        return ""  # an address is not a device name
    except ValueError:
        pass  # not an address, so it is a device name
    return value.split(".", 1)[0][:15]


def _subnet(ip: str) -> str:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    prefix = 24 if address.version == 4 else 64
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def _is_failure(event: SecurityEvent) -> bool:
    if "fail" in event.kind:
        return True
    result = (event.detail.get("result") or event.detail.get("status") or "").lower()
    return result.startswith("fail") or result in {"failure", "denied", "interrupted"}


class Enricher:
    """Tags events in code, before the model sees them.

    Device tags come from the Intune inventory (or Graph's own managed flag on
    a sign-in); with no inventory loaded no device tag is written at all, since
    "unmanaged" on every line would be noise, not signal. First-seen tags come
    from a per-account baseline learned only from SUCCESSFUL activity (an
    attacker's failed attempts must not make their address "known") and are
    suppressed while the baseline is still learning.
    """

    def __init__(self, config: SecurityBotConfig, *, baseline_path: Optional[Path] = None) -> None:
        self.config = config
        self.tz = config.tz
        self.hours = BusinessHours.parse(config.business_hours)
        self.allowlist = {
            normalize_account(a) for a in config.allowlist_accounts.split(",") if a.strip()
        }
        self.devices: dict[str, dict[str, Any]] = {}
        self.devices_loaded = False
        self.devices_complete = True
        self.baseline_path = baseline_path
        self.baseline: dict[str, Any] = {"started": None, "actors": {}}
        self._baseline_dirty = False
        self._bursts: dict[tuple[str, str], _BurstWindow] = {}
        self._burst_records = 0
        #: The spans of the recent bursts raised per counter: no second one
        #: within a window of any of them.
        self._burst_fired: dict[tuple[str, str], list[tuple[datetime, datetime]]] = {}
        self.load_baseline()

    # -- inventory ---------------------------------------------------------

    def set_devices(self, devices: list[dict[str, Any]], *, complete: bool = True) -> None:
        """Load the inventory. An incomplete one (truncated at the API's page
        cap) tags the devices it holds but never calls a missing one unmanaged."""
        self.devices_complete = complete
        index: dict[str, dict[str, Any]] = {}
        for device in devices:
            if not isinstance(device, dict):
                continue
            name = normalize_device(str(device.get("deviceName") or device.get("device_name") or ""))
            if name:
                index[name] = device
        self.devices = index
        self.devices_loaded = True

    # -- baseline ----------------------------------------------------------

    def load_baseline(self) -> None:
        if self.baseline_path is None or not self.baseline_path.exists():
            return
        try:
            import json

            data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("Security bot: baseline unreadable (%s); relearning", exc)
            return
        if isinstance(data, dict) and isinstance(data.get("actors"), dict):
            self.baseline = data

    def save_baseline(self, *, force: bool = False) -> None:
        if self.baseline_path is None or not (self._baseline_dirty or force):
            return
        import json

        self.baseline_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self.baseline_path, json.dumps(self.baseline, sort_keys=True) + "\n")
        self._baseline_dirty = False

    def learning_until(self, now: datetime) -> datetime:
        started = self.baseline.get("started")
        if not started:
            self.baseline["started"] = now.isoformat()
            self._baseline_dirty = True
            started = self.baseline["started"]
        return datetime.fromisoformat(started) + timedelta(days=self.config.learning_days)

    def learning(self, now: datetime) -> bool:
        return now < self.learning_until(now)

    def _first_seen(self, actor: str, kind: str, value: str, *, learn: bool, now: datetime) -> bool:
        if not value:
            return False
        actors = self.baseline.setdefault("actors", {})
        record = actors.get(actor)
        if record is None:
            if not learn:
                return True
            if len(actors) >= BASELINE_ACTORS_CAP:
                # Bounded: the account least recently active is forgotten.
                stalest = min(actors, key=lambda a: str(actors[a].get("last") or ""))
                actors.pop(stalest, None)
            record = actors[actor] = {}
        if learn:
            record["last"] = now.isoformat()
        known: dict[str, str] = record.setdefault(kind, {})
        if value in known:
            return False
        if learn:
            if len(known) >= BASELINE_CAP:
                oldest = min(known, key=lambda k: known[k])
                known.pop(oldest, None)
            known[value] = now.isoformat()
            self._baseline_dirty = True
        return True

    # -- the pass ----------------------------------------------------------

    def enrich(self, event: SecurityEvent, *, now: Optional[datetime] = None) -> list[SecurityEvent]:
        """Tag ``event`` in place; returns any synthesized burst events."""
        now = now or utcnow()
        actor = normalize_account(event.actor)
        allowlisted = bool(actor) and actor in self.allowlist
        if allowlisted:
            event.add_tag("allowlisted")
            if event.priority != PRIORITY_HIGH:
                event.priority = PRIORITY_LOW

        self._tag_device(event)

        if actor and not allowlisted and event.source in {"dsm", "entra_signin", "syslog"}:
            learn = not _is_failure(event)
            # A non-interactive sign-in teaches only its country. It is spooled
            # only when its country is new or foreign, so a token replayed from
            # a domestic address is dropped; learning that address would hide
            # the attacker's later interactive sign-in from it.
            learn_address = learn and event.detail.get("signin_type") != "nonInteractiveUser"
            learning = self.learning(now)
            new_host = self._first_seen(actor, "hosts", normalize_device(event.host), learn=learn_address, now=now)
            new_subnet = self._first_seen(actor, "subnets", _subnet(event.ip), learn=learn_address, now=now)
            new_ip = self._first_seen(actor, "ips", event.ip, learn=learn_address, now=now)
            country = (event.detail.get("country") or "").strip().upper()
            new_country = self._first_seen(actor, "countries", country, learn=learn, now=now)
            if not learning:
                if new_host:
                    event.add_tag("first-seen-host")
                if new_subnet:
                    event.add_tag("first-seen-subnet")
                elif new_ip:
                    event.add_tag("first-seen-ip")
                if new_country:
                    event.add_tag("first-seen-country")

        if actor and not self.hours.contains(event.event_time, self.tz):
            event.add_tag("off-hours")

        if allowlisted:
            return []
        return self._bursts_for(event, actor, now)

    def _tag_device(self, event: SecurityEvent) -> None:
        managed_hint = (event.detail.get("device_managed") or "").lower()
        if managed_hint in {"true", "false"}:
            event.add_tag("managed" if managed_hint == "true" else "unmanaged-device")
            if (event.detail.get("device_compliant") or "").lower() == "false":
                event.add_tag("device-noncompliant")
            return
        name = normalize_device(event.host)
        if not name or not self.devices_loaded or event.source not in {"dsm", "syslog", "entra_signin"}:
            return
        device = self.devices.get(name)
        if device is None:
            if self.devices_complete:
                event.add_tag("unmanaged-device")
            return
        event.add_tag("managed")
        state = str(device.get("complianceState") or device.get("compliance_state") or "").lower()
        if state and state not in {"compliant", "ingraceperiod"}:
            event.add_tag("device-noncompliant")
        encrypted = device.get("isEncrypted", device.get("is_encrypted"))
        if encrypted is False:
            event.add_tag("not-encrypted")

    def _bursts_for(self, event: SecurityEvent, actor: str, now: datetime) -> list[SecurityEvent]:
        if not actor:
            return []
        if event.kind in DESTRUCTIVE_FILE_KINDS:
            return self._burst(
                event, actor, "destructive", self.config.burst_destructive_count,
                BURST_DESTRUCTIVE_WINDOW,
                "delete/rename/move file operations",
                now,
            )
        if _is_failure(event) and ("login" in event.kind or event.source == "entra_signin"):
            return self._burst(
                event, actor, "failed_login", self.config.burst_failed_login_count,
                BURST_FAILED_LOGIN_WINDOW,
                "failed sign-ins",
                now,
            )
        return []

    def forget(self, events: list[SecurityEvent]) -> None:
        """Undo the burst counting of events whose spool write failed.

        Counting happens before the write, and a counted record is never
        counted again; without this, the retry (or the Graph re-read) of a
        batch that failed to spool could never rebuild its burst. A burst
        event in ``events`` fired in that batch, so its cooldown goes too.
        """
        for event in events:
            actor = normalize_account(event.actor)
            if event.source == "collector" and event.kind.startswith("burst_"):
                spans = self._burst_fired.get((actor, event.kind[len("burst_"):]))
                first = parse_time(event.detail.get("first"))
                if spans and first is not None and (first, event.event_time) in spans:
                    spans.remove((first, event.event_time))
                continue
            for name in ("destructive", "failed_login"):
                win = self._bursts.get((actor, name))
                if win is not None:
                    self._burst_records -= win.remove(event.dedupe_key)

    def _drop_burst_key(self, key: tuple[str, str]) -> None:
        win = self._bursts.pop(key, None)
        if win is not None:
            self._burst_records -= len(win.keys)
        self._burst_fired.pop(key, None)

    def _prune_bursts(self, now: datetime) -> None:
        """Forget burst counters with nothing recent enough to count; if that
        is not enough (a flood of distinct accounts, or of records), the
        stalest half."""
        horizon = now - max(BURST_DESTRUCTIVE_WINDOW, BURST_FAILED_LOGIN_WINDOW) - BURST_LATE_ALLOWANCE
        for key in [k for k, win in self._bursts.items() if not win.times or win.times[-1] < horizon]:
            self._drop_burst_key(key)
        if len(self._bursts) >= BURST_KEYS_CAP or self._burst_records > BURST_RECORDS_TOTAL_CAP:
            by_age = sorted(self._bursts, key=lambda k: self._bursts[k].times[-1])
            for key in by_age[: max(1, len(by_age) // 2)]:
                self._drop_burst_key(key)

    def _burst(
        self,
        event: SecurityEvent,
        actor: str,
        name: str,
        threshold: int,
        window: timedelta,
        what: str,
        now: datetime,
    ) -> list[SecurityEvent]:
        if threshold <= 0:
            return []
        key = (actor, name)
        if (key not in self._bursts and len(self._bursts) >= BURST_KEYS_CAP) or (
            self._burst_records >= BURST_RECORDS_TOTAL_CAP
        ):
            self._prune_bursts(now)
        win = self._bursts.setdefault(key, _BurstWindow())
        # Never later than the wall clock: syslog timestamps are the sender's,
        # and a forged future date must not sit outside every window forever.
        when = min(event.event_time, now)
        # The horizon trails this counter's newest record, not the wall clock,
        # so a backlog caught up after an outage (in time order) still counts.
        newest = max(when, win.times[-1]) if win.times else when
        horizon = newest - window - BURST_LATE_ALLOWANCE
        self._burst_records -= win.drop_before(horizon)
        if when < horizon:
            return []  # too late to count
        record = _BurstRecord(when, event.host, event.ip, event.detail.get("error_code", ""))
        if not win.add(event.dedupe_key, record):
            # Already counted: the Graph overlap re-reads the last minutes on
            # every pass, and enrichment sees a record before the spool's
            # dedupe drops the repeat.
            return []
        self._burst_records += 1
        self._burst_records -= win.drop_oldest(max(BURST_RECORDS_MIN, 2 * threshold))
        # Every recent span is checked, not just the last one raised: a late
        # batch can raise an OLDER burst after a live one, and must not
        # reopen the live one's cooldown.
        spans = [s for s in self._burst_fired.get(key, []) if s[1] >= horizon]
        if any(start - window <= when <= end + window for start, end in spans):
            return []  # part of (or within a window of) a burst already raised
        first, last = win.densest(when, window)
        if last - first + 1 < threshold:
            return []
        spans.append((win.times[first], win.times[last]))
        self._burst_fired[key] = spans[-BURST_SPANS_KEPT:]
        event.add_tag("burst")
        records = [win.records[k] for k in win.keys[first : last + 1]]
        detail = {"threshold": str(threshold), "first": win.times[first].isoformat()}
        # A value every record shares renders as the line's own host=/ip=.
        # Otherwise the values are listed with a count of the records that
        # carry none, so one record from a known device cannot vouch for
        # the rest.
        host = _shared(records, "host", "hosts", detail)
        ip = _shared(records, "ip", "ips", detail)
        codes = _distinct(r.error_code for r in records)
        if codes:
            unknown = sum(1 for r in records if not r.error_code.strip())
            detail["error_codes"] = _listing(codes, unknown=unknown)
        minutes = int(window.total_seconds() // 60)
        burst = SecurityEvent(
            source="collector",
            kind=f"burst_{name}",
            event_time=win.times[last],
            actor=event.actor,
            host=host,
            ip=ip,
            priority=PRIORITY_HIGH,
            summary=f"{len(records)} {what} by {event.actor} within {minutes} minutes",
            detail=detail,
        )
        burst.add_tag("burst")
        return [burst]


@dataclass(frozen=True, slots=True)
class _BurstRecord:
    event_time: datetime
    host: str
    ip: str
    error_code: str


class _BurstWindow:
    """The DISTINCT records of one burst counter, in event-time order.

    Keyed by the event's dedupe key, so a record delivered again is counted
    once. Kept in time order rather than arrival order, because arrival order
    is not time order here: Entra publishes sign-ins minutes late while NAS
    lines for the same account arrive live, and a gap-filling Graph pass
    delivers older records after newer ones. A burst is any window-long run
    of records, so a late record still completes one.
    """

    __slots__ = ("times", "keys", "records")

    def __init__(self) -> None:
        self.times: list[datetime] = []
        self.keys: list[str] = []
        self.records: dict[str, _BurstRecord] = {}

    def add(self, key: str, record: _BurstRecord) -> bool:
        """Insert ``record``; False when ``key`` is already counted."""
        if key in self.records:
            return False
        index = bisect.bisect_right(self.times, record.event_time)
        self.times.insert(index, record.event_time)
        self.keys.insert(index, key)
        self.records[key] = record
        return True

    def remove(self, key: str) -> int:
        record = self.records.pop(key, None)
        if record is None:
            return 0
        lo = bisect.bisect_left(self.times, record.event_time)
        hi = bisect.bisect_right(self.times, record.event_time)
        for index in range(lo, hi):
            if self.keys[index] == key:
                del self.times[index]
                del self.keys[index]
                return 1
        return 0

    def _drop_first(self, count: int) -> int:
        for key in self.keys[:count]:
            self.records.pop(key, None)
        del self.times[:count]
        del self.keys[:count]
        return count

    def drop_before(self, horizon: datetime) -> int:
        """Forget records older than ``horizon``; returns how many went."""
        return self._drop_first(bisect.bisect_left(self.times, horizon))

    def drop_oldest(self, keep: int) -> int:
        """Keep at most ``keep`` records, the newest; returns how many went."""
        return self._drop_first(max(0, len(self.keys) - keep))

    def densest(self, when: datetime, window: timedelta) -> tuple[int, int]:
        """Index bounds of the window-long run of records that contains
        ``when`` and holds the most records."""
        best = (0, -1)
        start = bisect.bisect_left(self.times, when - window)
        index = start
        while index < len(self.times) and self.times[index] <= when:
            last = bisect.bisect_right(self.times, self.times[index] + window) - 1
            if last - index > best[1] - best[0]:
                best = (index, last)
            index += 1
        return best


def _distinct(values: Any) -> list[str]:
    """Non-empty values, first spelling of each kept, compared case-insensitively."""
    seen: dict[str, str] = {}
    for value in values:
        value = (value or "").strip()
        if value and value.lower() not in seen:
            seen[value.lower()] = value
    return sorted(seen.values(), key=str.lower)


def _listing(values: list[str], *, unknown: int = 0) -> str:
    """``a, b +3 more, unknown x2``: bounded in count and in characters (each
    value too, so one long hostile name cannot push the counts off the line)."""
    shown: list[str] = []
    for value in values[:BURST_LIST_CAP]:
        if len(value) > BURST_LIST_VALUE_CHARS:
            value = value[: BURST_LIST_VALUE_CHARS - 3] + "..."
        if shown and len(", ".join([*shown, value])) > BURST_LIST_CHARS:
            break
        shown.append(value)
    text = ", ".join(shown)
    if len(values) > len(shown):
        text += f" +{len(values) - len(shown)} more"
    if unknown:
        text += f", unknown x{unknown}"
    return text


def _shared(records: list[_BurstRecord], field_name: str, list_key: str, detail: dict[str, str]) -> str:
    """The value every record carries for ``field_name``, else ``""`` with the
    distinct values (and how many records had none) under ``list_key``."""
    values = _distinct(getattr(r, field_name) for r in records)
    unknown = sum(1 for r in records if not getattr(r, field_name).strip())
    if len(values) == 1 and not unknown:
        return values[0]
    if values:
        detail[list_key] = _listing(values, unknown=unknown)
    return ""


# ── Graph polling (through the API) ─────────────────────────────────────────


@dataclass
class SourceHealth:
    name: str
    status: str = "starting"
    detail: str = ""
    last_ok: Optional[float] = None
    failing_since: Optional[float] = None
    last_events: Optional[float] = None


class GraphPoller:
    """Polls ``POST /security/collect`` and spools what comes back.

    Cursors are persisted only AFTER the events they cover are spooled, so a
    crash between the two re-fetches (and dedupes) rather than skips.
    """

    def __init__(
        self,
        api: Any,
        *,
        user_id: str,
        sources: tuple[str, ...],
        cursors: dict[str, Optional[str]],
        on_events: Callable[[list[SecurityEvent]], Any],
        save_cursors: Callable[[dict[str, Optional[str]]], None],
        poll_seconds: int = 120,
        lookback_minutes: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        self._user_id = user_id
        self.sources = tuple(sources)
        self.cursors = dict(cursors)
        self._on_events = on_events
        self._save_cursors = save_cursors
        self._poll_seconds = max(60, int(poll_seconds))
        self._lookback = int(lookback_minutes)
        self._clock = clock
        self.health = {name: SourceHealth(name) for name in self.sources}

    async def poll_once(self) -> float:
        if not self.sources:
            return float(self._poll_seconds)
        try:
            response = await self._api.security_collect(
                user_id=self._user_id,
                sources=list(self.sources),
                cursors=dict(self.cursors),
                max_events=1000,
                initial_lookback_minutes=self._lookback,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure becomes source health
            now = self._clock()
            for health in self.health.values():
                health.status = "error"
                health.detail = f"collect request failed: {exc}"[:300]
                if health.failing_since is None:
                    health.failing_since = now
            logger.warning("Security bot: Graph collect failed: %s", exc)
            return float(GRAPH_ERROR_RETRY_SECONDS)
        results = (response or {}).get("results") if isinstance(response, dict) else None
        results = results if isinstance(results, dict) else {}
        delay = float(self._poll_seconds)
        now = self._clock()
        for name in self.sources:
            result = results.get(name)
            health = self.health[name]
            if not isinstance(result, dict):
                health.status, health.detail = "error", "no result for this source"
                health.failing_since = health.failing_since or now
                continue
            status = str(result.get("status") or "error")
            health.status = status
            health.detail = str(result.get("detail") or "")[:300]
            # Events and the cursor are usable under EVERY status (a pass that
            # read some pages before a 429 returns them with a cursor that
            # resumes after them), so spool first, then move the cursor.
            events = []
            for item in result.get("events") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    events.append(SecurityEvent.from_untrusted_dict(item))
                except (TypeError, ValueError):
                    continue
            if events:
                self._on_events(events)
                health.last_events = now
            cursor = result.get("cursor")
            if cursor:
                self.cursors[name] = str(cursor)
            if status in {"ok", "partial"}:
                # ``partial``: stopped early with a gap the next pass fills.
                health.last_ok = now
                health.failing_since = None
            elif status == "not_configured":
                health.failing_since = None
            else:
                health.failing_since = health.failing_since or now
                retry = result.get("retry_after_seconds")
                if status == "throttled" and retry:
                    delay = max(delay, float(retry))
        self._save_cursors(self.cursors)
        return delay


# ── Relay handler ───────────────────────────────────────────────────────────


class _TriageSSEHandler:
    """Collects a turn's outcome; the triage thread acts through its tools."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.saw_error = False
        self.error_text = ""
        self.tool_calls: list[str] = []

    async def flush_text(self, final: bool = False) -> None:
        return None

    async def on_thinking(self) -> None:
        return None

    async def on_response_chunk(self, content: str) -> None:
        return None

    async def on_compacting(self, message: str) -> None:
        return None

    async def on_compacted(self, summary: str, messages_removed: int, title: str) -> None:
        return None

    async def on_tool_call(self, name: str, args: dict[str, Any], call_id: str, count: int) -> None:
        self.tool_calls.append(name)

    async def on_tool_result(self, call_id: str, result: str, attachments: list[str]) -> None:
        return None

    async def on_tool_reload(self, tools: list[str], ttl: str) -> None:
        return None

    async def on_workspace_artifact(self, path: str) -> None:
        return None

    async def on_error(self, content: str) -> None:
        self.saw_error = True
        self.error_text = content

    async def on_iteration_limit(self, content: str) -> None:
        return None

    async def on_turn_rewound(self, content: str) -> None:
        # A refused turn was rewound server-side: the batch was not processed.
        self.saw_error = True
        self.error_text = content or "turn refused and rewound"

    async def on_done(self, tool_call_count: int) -> None:
        return None

    async def on_stream_end(self, tool_call_count: int) -> None:
        return None


# ── Dead-man's switch ───────────────────────────────────────────────────────


@dataclass
class _Condition:
    key: str
    active_since: Optional[float] = None
    alerted_at: Optional[float] = None
    message: str = ""


class DeadMansSwitch:
    """Owner alerts that need no model.

    A condition alerts once when it becomes true, repeats at most hourly while
    it stays true, and sends one "resolved" note when it clears after having
    alerted. An empty ``delivered_to`` from the API means nothing was
    delivered: the alert is retried on the next check instead of being
    counted as sent.
    """

    def __init__(self, send: Callable[[str], Any], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._send = send
        self._clock = clock
        self.conditions: dict[str, _Condition] = {}
        self.last_error = ""

    async def _deliver(self, message: str) -> bool:
        try:
            delivered = await self._send(message)
        except Exception as exc:  # noqa: BLE001 - the alert path must never raise
            self.last_error = f"alert send failed: {exc}"
            logger.error("Security bot: %s", self.last_error)
            return False
        if not delivered:
            self.last_error = "alert reached no destination (check the default notification profile)"
            logger.error("Security bot: %s: %s", self.last_error, message[:200])
            return False
        self.last_error = ""
        return True

    async def update(self, key: str, active: bool, message: str = "") -> None:
        now = self._clock()
        condition = self.conditions.setdefault(key, _Condition(key))
        if active:
            if condition.active_since is None:
                condition.active_since = now
            condition.message = message
            due = condition.alerted_at is None or now - condition.alerted_at >= ALERT_REPEAT_SECONDS
            if due and await self._deliver(message):
                condition.alerted_at = now
            return
        if condition.alerted_at is not None:
            resolved = f"[SECURITY BOT] Resolved: {key.replace('_', ' ')} is healthy again."
            if not await self._deliver(resolved):
                return  # keep the alerted state so the resolution is retried
        condition.active_since = None
        condition.alerted_at = None
        condition.message = ""


# ── The bot ─────────────────────────────────────────────────────────────────


class SecurityLogBot:
    """Owns the spool, the enricher, the inputs, the pulse, and the health loops."""

    def __init__(
        self,
        api: Any,
        config: SecurityBotConfig,
        *,
        data_dir: Path,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.api = api
        self.config = config
        self._clock = clock
        self._wall = wall_clock
        self.root = spool_root(data_dir, config.user_id)
        self.spool = SecuritySpool(self.root, clock=wall_clock)
        self.enricher = Enricher(config, baseline_path=self.root / BASELINE_FILE)
        self.tz = config.tz
        self._inbox: list[SecurityEvent] = []
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._urgent = False
        self._last_alert: float = float("-inf")
        self._next_pulse: float = clock() + config.pulse_interval
        self._retry_seconds = RETRY_INITIAL_SECONDS
        self._relay_failing_since: Optional[float] = None
        self.last_relay_error = ""
        self.last_delivery_at: Optional[float] = None
        self._closing = False
        self._tasks: list[asyncio.Task] = []
        self.receiver: Optional[SyslogReceiver] = None
        if config.syslog_tcp_port or config.syslog_udp_port:
            self.receiver = SyslogReceiver(
                on_message=self.on_syslog,
                tcp_port=config.syslog_tcp_port,
                udp_port=config.syslog_udp_port,
                allowed=parse_networks(config.syslog_allowed_senders),
                rate_per_second=config.syslog_rate_per_second,
                clock=clock,
            )
        cursors = self.spool.state.get("cursors")
        self.graph = GraphPoller(
            api,
            user_id=config.user_id,
            sources=config.graph_sources,
            cursors=cursors if isinstance(cursors, dict) else {},
            on_events=self.ingest_graph,
            save_cursors=self._save_cursors,
            poll_seconds=config.graph_poll_seconds,
            lookback_minutes=config.graph_lookback_minutes,
            clock=clock,
        )
        self.deadman = DeadMansSwitch(self._send_owner_alert, clock=clock)
        self._syslog_seen = bool(self.spool.state.get("syslog_seen"))
        self._reported_rate_drops = 0
        self.inbox_dropped = 0
        self.home_countries = {
            c.strip().upper() for c in (config.home_countries or "").split(",") if c.strip()
        }
        self.housekeeping_errors: list[str] = []
        self._hk_last = {"health": float("-inf"), "save": float("-inf"), "prune": float("-inf")}
        # Events a keep filter passed in a batch whose spool write failed:
        # the baseline has already learned from them, so on the re-fetch the
        # filter could drop what it kept; these keys keep the first verdict.
        self._kept_unwritten: dict[str, None] = {}

    # -- ingest ------------------------------------------------------------

    def sender_verified(self, transport: str) -> bool:
        """A syslog sender counts as verified only over TCP (a UDP source
        address can be forged) with a configured sender allowlist (the
        receiver has already refused anyone outside it)."""
        return transport == "tcp" and self.receiver is not None and bool(self.receiver.allowed)

    def on_syslog(self, text: str, peer: str, transport: str = "tcp") -> None:
        received = self._wall()
        message = parse_syslog(text, received=received, local_tz=self.tz, peer=peer)
        event = to_event(message, received=received)
        if event.priority == PRIORITY_HIGH and not self.sender_verified(transport):
            # Urgency read from an unverified line is the sender's claim, not
            # the collector's verdict: no fast path, and the model is told.
            event.priority = PRIORITY_NORMAL
            event.add_tag("claims-high")
        self._inbox.append(event)
        if not self._syslog_seen:
            self._syslog_seen = True
            self.spool.state["syslog_seen"] = True

    def flush_inbox(self) -> list[SecurityEvent]:
        events, self._inbox = self._inbox, []
        if not events:
            return []
        try:
            return self.ingest_now(events)
        except Exception:
            # Put the lines back in front of anything newer for the next
            # flush (bounded: on a long outage the oldest lines go, counted).
            self._inbox[:0] = events
            overflow = len(self._inbox) - INBOX_RETRY_CAP
            if overflow > 0:
                del self._inbox[:overflow]
                self.inbox_dropped += overflow
            raise

    def ingest_graph(self, events: list[SecurityEvent]) -> list[SecurityEvent]:
        """Graph events, with the high-volume non-interactive sign-ins filtered.

        Non-interactive sign-ins run to thousands an hour. A failure is kept
        only for an attack-shaped error code, and the rest are dropped BEFORE
        enrichment (they must not feed failed-login bursts). A success is
        enriched first, so the baseline learns its address and country, and
        kept only when its country is new for the account or outside
        ``home_countries``: a stolen token replayed from abroad shows here.
        """
        candidates = [
            e
            for e in events
            if not (
                e.detail.get("signin_type") == "nonInteractiveUser"
                and _is_failure(e)
                and e.detail.get("error_code") not in NONINTERACTIVE_ATTACK_CODES
            )
        ]
        return self.ingest_now(candidates, keep=self._keep_noninteractive_success)

    def _keep_noninteractive_success(self, event: SecurityEvent) -> bool:
        if event.detail.get("signin_type") != "nonInteractiveUser" or _is_failure(event):
            return True
        if "first-seen-country" in event.tags:
            return True
        country = (event.detail.get("country") or "").strip().upper()
        return bool(country and self.home_countries and country not in self.home_countries)

    def ingest_now(
        self,
        events: list[SecurityEvent],
        *,
        keep: Optional[Callable[[SecurityEvent], bool]] = None,
    ) -> list[SecurityEvent]:
        """Enrich, spool (fsynced), and wake the pulse for anything urgent.

        ``keep``, when given, decides after enrichment whether an event is
        spooled; one it rejects has still taught the baseline. A kept event
        whose spool write fails stays kept when the batch is fetched again.
        """
        now = self._wall()
        enriched: list[SecurityEvent] = []
        kept_keys: list[str] = []
        for event in events:
            extra = self.enricher.enrich(event, now=now)
            if keep is None:
                enriched.append(event)
            else:
                key = f"{event.source}:{event.source_id}" if event.source_id else ""
                if (key and key in self._kept_unwritten) or keep(event):
                    enriched.append(event)
                    if key:
                        kept_keys.append(key)
            enriched.extend(extra)
        try:
            accepted = self.spool.append(enriched)
        except Exception:
            self.enricher.forget([*events, *enriched])
            for key in kept_keys:
                self._kept_unwritten[key] = None
            overflow = len(self._kept_unwritten) - INBOX_RETRY_CAP
            for key in list(self._kept_unwritten)[: max(overflow, 0)]:
                del self._kept_unwritten[key]
            raise
        for key in kept_keys:
            self._kept_unwritten.pop(key, None)
        if any(e.priority == PRIORITY_HIGH for e in accepted):
            self._urgent = True
            self._wake.set()
        return accepted

    def _save_cursors(self, cursors: dict[str, Optional[str]]) -> None:
        self.spool.state["cursors"] = dict(cursors)
        self.spool.save_state()

    # -- the pulse ---------------------------------------------------------

    @property
    def paused(self) -> bool:
        return (self.root / PAUSE_FILE).exists()

    def next_action(self, now: float) -> tuple[Optional[str], float]:
        """``(kind, 0)`` when a delivery is due now, else ``(None, wait)``."""
        if self._urgent and now >= self._last_alert + self.config.alert_cooldown_seconds:
            return "alert", 0.0
        if now >= self._next_pulse:
            return "pulse", 0.0
        wait = self._next_pulse - now
        if self._urgent:
            wait = min(wait, self._last_alert + self.config.alert_cooldown_seconds - now)
        return None, max(0.05, wait)

    async def deliver(self, kind: str = "pulse") -> str:
        """Send the next batch.

        Returns ``empty``, ``paused``, ``delivered``, ``queued`` or ``failed``.
        """
        async with self._lock:
            now = self._clock()
            if self.paused:
                # The urgent flag survives a pause, so unpausing delivers it
                # at once; the cooldown stamp keeps a paused bot from spinning.
                self._next_pulse = now + self.config.pulse_interval
                if kind == "alert":
                    self._last_alert = now
                return "paused"
            if kind == "alert":
                self._urgent = False
                self._last_alert = now
            pending = self.spool.pending
            caps = dict(max_lines=self.config.max_lines, max_events=self.config.max_events)
            batch = select_batch(pending, **caps)
            early = False
            if kind == "alert":
                in_prefix = {e.seq for e in batch}
                highs = [e for e in pending if e.priority == PRIORITY_HIGH]
                if any(e.seq not in in_prefix for e in highs):
                    # A high event behind a routine backlog is not made to
                    # wait for it: the high events go now, out of order, and
                    # the backlog follows in later pulses.
                    batch = select_batch(highs, **caps)
                    early = True
            if not batch:
                self._next_pulse = now + self.config.pulse_interval
                return "empty"
            if not early and all(is_noise(e) for e in batch):
                # Nothing in it would render: no turn spent on an empty fence.
                # The events are spooled; they count as delivered.
                self.spool.commit(batch[-1].seq)
                backlog = len(self.spool.pending)
                self._next_pulse = now + (
                    DRAIN_SECONDS if 0 < backlog <= DRAIN_BACKLOG_LIMIT else self.config.pulse_interval
                )
                return "empty"
            if kind == "alert" and not any(e.priority == PRIORITY_HIGH for e in batch):
                kind = "pulse"
            batch_key = batch_id(batch)
            if early:
                batch_key = "h" + batch_key[1:]
            attempt = self.spool.record_attempt(batch_key)
            dropped = self.spool.dropped
            remaining = len(pending) - len(batch)
            notes = []
            if early:
                notes.append(
                    "These high-priority events were sent ahead of older routine events "
                    "that are still pending."
                )
            wall = self._wall()
            if self.enricher.learning(wall):
                until = self.enricher.learning_until(wall).astimezone(self.tz)
                notes.append(
                    f"Baseline still learning until {until:%Y-%m-%d}: first-seen tags are "
                    "suppressed until then."
                )
            prompt = compose_prompt(
                batch,
                now=wall,
                kind=kind,
                local_tz=self.tz,
                remaining=remaining,
                attempt=attempt,
                dropped=dropped,
                notes=notes,
                analyst_tool=self.config.analyst_tool,
                late_after=timedelta(minutes=self.config.late_after_minutes),
            )
            # The overflow trim must not drop what is being sent: the overflow
            # count reported later would then include delivered events.
            self.spool.inflight = {e.seq for e in batch}
            try:
                status, detail = await self._relay(prompt, batch_key=batch_key, attempt=attempt)
            finally:
                self.spool.inflight = set()
            now = self._clock()
            if status == "delivered":
                if early:
                    self.spool.commit_early([e.seq for e in batch], delivered_dropped=dropped)
                else:
                    self.spool.commit(batch[-1].seq, delivered_dropped=dropped)
                self.last_delivery_at = now
                self._relay_failing_since = None
                self.last_relay_error = ""
                self._retry_seconds = RETRY_INITIAL_SECONDS
                backlog = len(self.spool.pending)
                self._next_pulse = now + (
                    DRAIN_SECONDS if 0 < backlog <= DRAIN_BACKLOG_LIMIT else self.config.pulse_interval
                )
                return "delivered"
            self.last_relay_error = detail
            if self._relay_failing_since is None:
                self._relay_failing_since = now
            if status == "queued":
                # The thread was busy and the server queued the prompt in
                # memory. Not a failure (no backoff), but not landed either:
                # it goes again at the next pulse with the redelivery note,
                # still as an alert if it was one.
                self._next_pulse = now + self.config.pulse_interval
                if kind == "alert":
                    self._urgent = True
                    self._last_alert = self._next_pulse - self.config.alert_cooldown_seconds
                logger.info("Security bot: %s was queued behind a busy turn; resending", batch_key)
                return "queued"
            self._next_pulse = now + self._retry_seconds
            self._retry_seconds = min(RETRY_MAX_SECONDS, self._retry_seconds * 2)
            logger.warning("Security bot: delivery of %s failed: %s", batch_key, detail)
            return "failed"

    async def _relay(self, prompt: str, *, batch_key: str, attempt: int) -> tuple[str, str]:
        """Relay one prompt: ``("delivered", "")`` only when the server
        definitely ran it, else ``("queued"|"failed", detail)``."""
        from .sse_consumer import consume_chat_stream_with_recovery

        handler = _TriageSSEHandler(batch_key)
        # Always stamped: an unstamped turn reads as GUI-like and could park on
        # a fallback-consent prompt nobody will answer. "securitylog" is not a
        # park-capable platform, so this turn never parks.
        platform_origin = {
            "platform": PLATFORM,
            "channel_id": self.config.thread_id[:128],
            "message_id": f"{batch_key}-a{attempt}"[:128],
            "kind": "message",
        }
        try:
            outcome = await consume_chat_stream_with_recovery(
                self.api,
                handler,
                message=prompt,
                thread_id=self.config.thread_id,
                user_id=self.config.user_id,
                chat_kwargs=dict(platform_origin=platform_origin),
            )
        except Exception as stream_error:  # noqa: BLE001
            # No turn identity was established, so one re-POST cannot duplicate.
            # The sync route runs the turn to completion; it never queues.
            logger.warning("Security bot: stream relay failed pre-turn (%s); trying sync", stream_error)
            try:
                await self.api.chat(
                    prompt,
                    self.config.thread_id,
                    self.config.user_id,
                    platform_origin=platform_origin,
                )
            except Exception as sync_error:  # noqa: BLE001
                return "failed", f"relay failed: {sync_error}"[:300]
            return "delivered", ""
        if outcome == "queued":
            return "queued", "queued behind a busy turn on the triage thread"
        if outcome not in DELIVERED_OUTCOMES:
            return "failed", f"turn outcome {outcome!r}: {handler.error_text}"[:300]
        if handler.saw_error:
            return "failed", f"turn errored: {handler.error_text}"[:300]
        return "delivered", ""

    # -- health --------------------------------------------------------------

    async def _send_owner_alert(self, message: str) -> list[str]:
        return await self.api.send_external_notification(
            self.config.user_id, message, thread_id=self.config.thread_id
        )

    async def check_health(self) -> None:
        now = self._clock()
        wall = self._wall()
        # Syslog silence: armed only once a sender has ever been heard, and
        # only judged during business hours (a quiet night is normal).
        if self.receiver is not None:
            # Until the first line since start, silence counts from the start:
            # a restart is not hours of silence.
            last = self.receiver.last_message_at
            if last is None:
                last = self.receiver.started_at
            silent = (
                self._syslog_seen
                and self.enricher.hours.contains(wall, self.tz)
                and now - last > self.config.silence_minutes * 60
            )
            await self.deadman.update(
                "syslog_silent",
                silent,
                f"[SECURITY BOT] No syslog received for over {self.config.silence_minutes} "
                "minutes during business hours. Check the NAS Log Sending settings and that "
                "the security-bot container is reachable.",
            )
            drops = self.receiver.stats["rate_dropped"]
            if drops > self._reported_rate_drops:
                self.ingest_now([
                    SecurityEvent(
                        source="collector",
                        kind="syslog_rate_cap",
                        event_time=wall,
                        summary=(
                            f"{drops - self._reported_rate_drops} syslog messages dropped by the "
                            "rate cap (a flood can hide activity)"
                        ),
                    )
                ])
                self._reported_rate_drops = drops
        for name, health in self.graph.health.items():
            failing = (
                health.failing_since is not None
                and now - health.failing_since > GRAPH_FAILING_MINUTES * 60
            )
            await self.deadman.update(
                f"graph_{name}",
                failing,
                f"[SECURITY BOT] Microsoft Graph source {name} has failed for over "
                f"{GRAPH_FAILING_MINUTES} minutes ({health.status}). Check the app registration "
                f"credential and permissions. Detail: {health.detail}",
            )
        relay_failing = (
            self._relay_failing_since is not None
            and now - self._relay_failing_since > RELAY_FAILING_MINUTES * 60
        )
        await self.deadman.update(
            "relay_failing",
            relay_failing,
            f"[SECURITY BOT] Security events have not reached the triage thread for over "
            f"{RELAY_FAILING_MINUTES} minutes ({len(self.spool.pending)} pending). Check the API "
            f"and the model route. Detail: {self.last_relay_error}",
        )

    def heartbeat_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {
            "thread": self.config.thread_id,
            "nymeria_user": self.config.user_id,
            "pending": len(self.spool.pending),
            "committed_seq": self.spool.committed_seq,
            "dropped": self.spool.dropped,
            "paused": self.paused,
            "last_relay_error": self.last_relay_error[:200] or None,
            "devices_loaded": len(self.enricher.devices) if self.enricher.devices_loaded else None,
            "graph": {n: h.status for n, h in self.graph.health.items()},
            "alert_error": self.deadman.last_error or None,
            "housekeeping_errors": self.housekeeping_errors or None,
            "inbox_dropped": self.inbox_dropped or None,
            "day_cap": self.spool.state.get("day_cap"),
        }
        if self.receiver is not None:
            details["syslog"] = dict(self.receiver.stats)
        return details

    # -- loops ---------------------------------------------------------------

    async def _pulse_loop(self) -> None:
        while not self._closing:
            kind, wait = self.next_action(self._clock())
            if kind is None:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
                continue
            try:
                await self.deliver(kind)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # A crash before the relay (a full disk failing record_attempt)
                # is still a delivery failure: it must arm the relay alert.
                logger.error("Security bot: delivery crashed", exc_info=True)
                now = self._clock()
                self.last_relay_error = f"delivery crashed: {exc!r}"[:300]
                if self._relay_failing_since is None:
                    self._relay_failing_since = now
                self._next_pulse = now + RETRY_INITIAL_SECONDS

    async def _ingest_loop(self) -> None:
        while not self._closing:
            await asyncio.sleep(INGEST_FLUSH_SECONDS)
            try:
                self.flush_inbox()
            except Exception:  # noqa: BLE001 - flush_inbox kept the lines for the next flush
                logger.error("Security bot: spool write failed", exc_info=True)

    async def _graph_loop(self) -> None:
        while not self._closing:
            try:
                delay = await self.graph.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.error("Security bot: Graph poll crashed", exc_info=True)
                delay = GRAPH_ERROR_RETRY_SECONDS
            await asyncio.sleep(delay)

    async def refresh_devices(self) -> None:
        try:
            response = await self.api.security_devices(self.config.user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Security bot: device inventory fetch failed: %s", exc)
            return
        # ``partial`` is a truncated inventory (past the page cap): still the
        # best available, so it is used rather than no device tags at all.
        if isinstance(response, dict) and response.get("status") in {"ok", "partial"}:
            devices = response.get("devices")
            if isinstance(devices, list):
                self.enricher.set_devices(devices, complete=response.get("status") == "ok")
                logger.info("Security bot: %d managed devices loaded", len(self.enricher.devices))
        elif isinstance(response, dict):
            logger.info(
                "Security bot: device inventory %s: %s", response.get("status"), response.get("detail")
            )

    async def _devices_loop(self) -> None:
        while not self._closing:
            await self.refresh_devices()
            await asyncio.sleep(max(5, self.config.device_refresh_minutes) * 60)

    async def housekeep(self) -> None:
        """One housekeeping pass: heartbeat, health checks, saves, pruning.

        Each step is guarded on its own: a failing step (a full disk) is
        logged and reported in the heartbeat, and never takes the bot down.
        """
        from ..core.service_health import write_service_heartbeat

        now = self._clock()
        failures: list[str] = []
        api_ok = True
        try:
            api_ok = bool(await self.api.health())
        except Exception:  # noqa: BLE001 - an unreachable API is a status, not a crash
            api_ok = False

        async def step(name: str, action: Callable[[], Any]) -> None:
            try:
                result = action()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - reported below, never fatal
                failures.append(f"{name}: {exc!r}"[:200])
                logger.error("Security bot: housekeeping step %s failed", name, exc_info=True)

        if now - self._hk_last["health"] >= HEALTH_CHECK_SECONDS:
            self._hk_last["health"] = now
            await step("health", self.check_health)
        if now - self._hk_last["save"] >= BASELINE_SAVE_SECONDS:
            self._hk_last["save"] = now
            await step("baseline", self.enricher.save_baseline)
            await step("state", self.spool.save_state)
        if now - self._hk_last["prune"] >= PRUNE_SECONDS:
            self._hk_last["prune"] = now

            def prune() -> None:
                removed = self.spool.prune(self.config.retention_days)
                if removed:
                    logger.info("Security bot: pruned %d old spool files", removed)

            await step("prune", prune)
        self.housekeeping_errors = failures
        details = self.heartbeat_details()
        details["api_ok"] = api_ok
        healthy = api_ok and not failures
        await step(
            "heartbeat",
            lambda: write_service_heartbeat(
                SERVICE_NAME, status="ok" if healthy else "unhealthy", details=details
            ),
        )

    async def _housekeeping_loop(self) -> None:
        from ..core.service_health import HEARTBEAT_INTERVAL_SECONDS

        while not self._closing:
            await self.housekeep()
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def run(self) -> None:
        if self.receiver is not None:
            await self.receiver.start()
        loops = [self._pulse_loop(), self._ingest_loop(), self._housekeeping_loop()]
        if self.config.graph_sources:
            loops += [self._graph_loop(), self._devices_loop()]
        self._tasks = [asyncio.create_task(loop) for loop in loops]
        try:
            await asyncio.gather(*self._tasks)
        finally:
            await self.close()

    async def close(self) -> None:
        self._closing = True
        for task in self._tasks:
            task.cancel()
        if self.receiver is not None:
            await self.receiver.stop()
        with contextlib.suppress(Exception):
            self.flush_inbox()
        self.enricher.save_baseline()
        self.spool.save_state()


def build_config(settings: Any) -> SecurityBotConfig:
    """The bot's config from ``SECURITY_BOT_*`` settings."""
    import os

    sources = tuple(
        s.strip() for s in (settings.security_bot_graph_sources or "").split(",") if s.strip()
    )
    return SecurityBotConfig(
        user_id=settings.security_bot_nymeria_user_id or "default",
        thread_id=settings.security_bot_thread_id or "security-triage",
        analyst_tool=settings.security_bot_analyst_tool or "",
        pulse_interval=settings.security_bot_pulse_interval,
        alert_cooldown_seconds=settings.security_bot_alert_cooldown_seconds,
        max_lines=settings.security_bot_max_lines,
        max_events=settings.security_bot_max_events,
        syslog_tcp_port=settings.security_bot_syslog_tcp_port,
        syslog_udp_port=settings.security_bot_syslog_udp_port,
        syslog_allowed_senders=settings.security_bot_syslog_allowed_senders or "",
        graph_sources=sources,
        graph_poll_seconds=settings.security_bot_graph_poll_seconds,
        device_refresh_minutes=settings.security_bot_device_refresh_minutes,
        timezone_name=settings.security_bot_timezone or os.environ.get("TZ") or "UTC",
        business_hours=settings.security_bot_business_hours or "mon-fri 07:00-19:00",
        allowlist_accounts=settings.security_bot_allowlist_accounts or "",
        home_countries=settings.security_bot_home_countries or "",
        learning_days=settings.security_bot_learning_days,
        burst_destructive_count=settings.security_bot_burst_destructive_count,
        burst_failed_login_count=settings.security_bot_burst_failed_login_count,
        silence_minutes=settings.security_bot_silence_minutes,
        retention_days=settings.security_bot_retention_days,
    )
