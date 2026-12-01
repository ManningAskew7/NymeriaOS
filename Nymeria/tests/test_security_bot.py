"""Security log bot: delivery guarantees, fast path, enrichment, dead-man's switch.

Behaviours from the security log bot plan:
3 (no pulse without events), 4 (a failed relay keeps the batch and the retry
says it is a redelivery), 5 (a landed batch never repeats, across a
restart), 7 (high priority goes immediately, then a cooldown), 8 (device
tags from the Intune inventory), 9 (destructive bursts synthesize one
event), 12/13 (owner alerts without a model), 16 (the bot never writes
thread config).
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone

import pytest

import nymeria.triggers.sse_consumer as sse_consumer
from nymeria.core.security_events import (
    FENCE,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    SecurityEvent,
    render_lines,
)
from nymeria.triggers.security_bot import (
    ALERT_REPEAT_SECONDS,
    GRAPH_FAILING_MINUTES,
    PAUSE_FILE,
    BusinessHours,
    DeadMansSwitch,
    Enricher,
    GraphPoller,
    SecurityBotConfig,
    SecurityLogBot,
    build_config,
    normalize_account,
    normalize_device,
)

# Thursday 2026-11-19 16:00 in Sydney (UTC+11): business hours.
BUSINESS = datetime(2026, 11, 19, 5, 0, 0, tzinfo=timezone.utc)
# Thursday 23:30 in Sydney: off hours.
NIGHT = datetime(2026, 11, 19, 12, 30, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Wall:
    def __init__(self, now: datetime = BUSINESS):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FakeAPI:
    def __init__(self):
        self.sync_chats: list[dict] = []
        self.sync_fail = False
        self.alerts: list[str] = []
        self.alert_destinations: list[str] = ["owner-work-email"]
        self.collect_calls: list[dict] = []
        self.collect_response: dict = {"results": {}}
        self.devices_response: dict = {"status": "ok", "devices": []}

    async def chat(self, message, thread_id, user_id, platform_origin=None, **_):
        if self.sync_fail:
            raise RuntimeError("sync down")
        self.sync_chats.append({"message": message, "thread_id": thread_id, "platform_origin": platform_origin})
        return {"response": ""}

    async def send_external_notification(self, user_id, message, *, thread_id=""):
        self.alerts.append(message)
        return list(self.alert_destinations)

    async def security_collect(self, **kwargs):
        self.collect_calls.append(kwargs)
        return self.collect_response

    async def security_devices(self, user_id):
        return self.devices_response

    async def health(self):
        return True


def _consume(monkeypatch, behavior=None):
    """Replace the SSE consumer; returns the captured relay calls."""
    calls: list[dict] = []

    async def fake_consume(api, handler, *, message, thread_id, user_id, chat_kwargs=None):
        calls.append({"message": message, "thread_id": thread_id, "user_id": user_id, "chat_kwargs": chat_kwargs})
        if behavior is not None:
            return await behavior(handler)
        return "completed"

    monkeypatch.setattr(sse_consumer, "consume_chat_stream_with_recovery", fake_consume)
    return calls


def _config(**kw) -> SecurityBotConfig:
    fields = dict(
        user_id="owner",
        timezone_name="Australia/Sydney",
        syslog_tcp_port=0,
        syslog_udp_port=0,
        learning_days=0,
        graph_sources=(),
    )
    fields.update(kw)
    return SecurityBotConfig(**fields)


def _bot(tmp_path, api=None, clock=None, wall=None, **kw) -> SecurityLogBot:
    return SecurityLogBot(
        api or _FakeAPI(),
        _config(**kw),
        data_dir=tmp_path,
        clock=clock or _Clock(),
        wall_clock=wall or _Wall(),
    )


def _ev(summary="joe accessed COMPANY DATA", **kw) -> SecurityEvent:
    fields = dict(source="dsm", kind="share_access", event_time=BUSINESS - timedelta(minutes=1))
    fields.update(kw)
    return SecurityEvent(summary=summary, **fields)


# ── Delivery (behaviours 3, 4, 5) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_nothing_pending_means_no_turn(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path)
    assert await bot.deliver("pulse") == "empty"
    assert calls == []


@pytest.mark.asyncio
async def test_a_batch_of_only_noise_spends_no_turn_and_is_committed(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path)
    noise = [
        _ev(kind="file_read", summary=f"joe read file /DATA/x/{n} via SMB3", target=f"/DATA/x/{n}",
            event_time=BUSINESS - timedelta(seconds=i))
        for i, n in enumerate(["Thumbs.db", "desktop.ini"])
    ]
    bot.spool.append(noise)
    assert await bot.deliver("pulse") == "empty"
    assert calls == [] and bot.spool.pending == []
    # The next real event still goes, alone.
    bot.spool.append([_ev(summary="joe read file /DATA/x/report.xlsx via SMB3")])
    assert await bot.deliver("pulse") == "delivered"
    assert len(calls) == 1 and "report.xlsx" in calls[0]["message"]


@pytest.mark.asyncio
async def test_one_event_is_delivered_fenced_and_stamped(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev()])
    assert await bot.deliver("pulse") == "delivered"
    (call,) = calls
    assert call["thread_id"] == "security-triage" and call["user_id"] == "owner"
    assert FENCE.open in call["message"] and "joe accessed COMPANY DATA" in call["message"]
    origin = call["chat_kwargs"]["platform_origin"]
    assert origin["platform"] == "securitylog" and origin["message_id"] == "b1-1-a1"
    assert bot.spool.committed_seq == 1 and bot.spool.pending == []


@pytest.mark.asyncio
async def test_failed_relay_keeps_the_batch_and_redelivers_with_a_note(tmp_path, monkeypatch):
    async def boom(handler):
        raise ConnectionError("api down")

    api = _FakeAPI()
    api.sync_fail = True
    clock = _Clock()
    calls = _consume(monkeypatch, boom)
    bot = _bot(tmp_path, api=api, clock=clock)
    bot.ingest_now([_ev(summary="first"), _ev(summary="second")])
    assert await bot.deliver("pulse") == "failed"
    assert bot.spool.committed_seq == 0
    assert "relay failed" in bot.last_relay_error
    # Backoff, not an immediate retry storm.
    kind, wait = bot.next_action(clock.t)
    assert kind is None and wait == pytest.approx(30)

    _consume(monkeypatch)  # the API is back
    second = _consume(monkeypatch)
    assert await bot.deliver("pulse") == "delivered"
    message = second[0]["message"]
    assert "Redelivery (attempt 2)" in message
    assert "first" in message and "second" in message
    assert bot.spool.committed_seq == 2
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_pre_turn_stream_failure_falls_back_to_one_sync_call(tmp_path, monkeypatch):
    async def boom(handler):
        raise ConnectionError("stream refused")

    api = _FakeAPI()
    _consume(monkeypatch, boom)
    bot = _bot(tmp_path, api=api)
    bot.ingest_now([_ev()])
    assert await bot.deliver("pulse") == "delivered"
    assert len(api.sync_chats) == 1
    assert api.sync_chats[0]["platform_origin"]["platform"] == "securitylog"
    assert bot.spool.committed_seq == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["lost", "weird"])
async def test_ambiguous_outcomes_are_not_committed(tmp_path, monkeypatch, outcome):
    async def ambiguous(handler):
        return outcome

    _consume(monkeypatch, ambiguous)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev()])
    assert await bot.deliver("pulse") == "failed"
    assert bot.spool.committed_seq == 0


@pytest.mark.asyncio
async def test_a_turn_that_errored_is_not_counted_as_processed(tmp_path, monkeypatch):
    async def errored(handler):
        await handler.on_error("All model routes failed")
        return "completed"

    _consume(monkeypatch, errored)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev()])
    assert await bot.deliver("pulse") == "failed"
    assert "All model routes failed" in bot.last_relay_error


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "recovered", "dispatched"])
async def test_landed_batch_never_repeats_across_a_restart(tmp_path, monkeypatch, outcome):
    async def landed(handler):
        return outcome

    calls = _consume(monkeypatch, landed)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev(summary="once only")])
    assert await bot.deliver("pulse") == "delivered"
    restarted = _bot(tmp_path)
    assert restarted.spool.pending == []
    assert await restarted.deliver("pulse") == "empty"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_capped_backlog_rides_the_following_pulses(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, max_lines=20, pulse_interval=300)
    bot.ingest_now([_ev(summary=f"distinct {i}") for i in range(45)])
    assert await bot.deliver("pulse") == "delivered"
    assert "25 more events are pending" in calls[0]["message"]
    # Nothing is sent between pulses: the leftover waits the full interval.
    assert bot.next_action(clock.t + 10) == (None, pytest.approx(290))
    for _ in range(2):
        clock.t += 300
        assert bot.next_action(clock.t) == ("pulse", 0.0)
        assert await bot.deliver("pulse") == "delivered"
    assert bot.spool.pending == [] and len(calls) == 3
    assert "distinct 44" in calls[2]["message"]


@pytest.mark.asyncio
async def test_a_noise_only_stretch_does_not_delay_the_events_behind_it(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, max_events=100, pulse_interval=300)
    noise = [
        _ev(kind="file_read", summary=f"joe read file /DATA/x/{i}/Thumbs.db via SMB3",
            target=f"/DATA/x/{i}/Thumbs.db", event_time=BUSINESS - timedelta(seconds=1000 - i))
        for i in range(250)
    ]
    bot.spool.append(noise)
    bot.spool.append([_ev(summary="joe read file /DATA/x/report.xlsx via SMB3")])
    # Two capped batches of pure noise are committed unseen, and the same
    # pulse delivers the real event that follows them.
    assert await bot.deliver("pulse") == "delivered"
    assert len(calls) == 1 and "report.xlsx" in calls[0]["message"]
    assert bot.spool.pending == []
    assert bot.next_action(clock.t) == (None, pytest.approx(300))


@pytest.mark.asyncio
async def test_pause_file_holds_delivery_without_losing_events(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev()])
    (bot.root / PAUSE_FILE).write_text("")
    assert await bot.deliver("pulse") == "paused"
    (bot.root / PAUSE_FILE).unlink()
    assert await bot.deliver("pulse") == "delivered"
    assert len(calls) == 1


# ── Fast path (behaviour 7) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_high_priority_fires_now_then_respects_the_cooldown(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, alert_cooldown_seconds=30, pulse_interval=300)
    assert bot.next_action(clock.t)[0] is None
    bot.ingest_now([_ev(summary="role granted", priority=PRIORITY_HIGH)])
    assert bot.next_action(clock.t) == ("alert", 0.0)
    assert await bot.deliver("alert") == "delivered"
    assert calls[0]["message"].startswith("[Security alert: 1 new event")

    clock.t += 5
    bot.ingest_now([_ev(summary="another role", priority=PRIORITY_HIGH)])
    kind, wait = bot.next_action(clock.t)
    assert kind is None and wait == pytest.approx(25)
    clock.t += 25
    assert bot.next_action(clock.t) == ("alert", 0.0)


@pytest.mark.asyncio
async def test_routine_events_wait_for_the_pulse(tmp_path):
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, pulse_interval=60)
    bot.ingest_now([_ev()])
    kind, wait = bot.next_action(clock.t)
    assert kind is None and wait == pytest.approx(60)
    assert bot.next_action(clock.t + 60) == ("pulse", 0.0)


# ── Enrichment (behaviours 8, 9) ────────────────────────────────────────────


def _enricher(**kw) -> Enricher:
    return Enricher(_config(**kw))


def test_device_tags_follow_the_intune_inventory():
    enricher = _enricher()
    unknown = _ev(host="MSI-JAMIE", actor="jamie.rivers")
    enricher.enrich(unknown, now=BUSINESS)
    assert "unmanaged-device" not in unknown.tags  # no inventory yet: no claim at all

    enricher.set_devices([
        {"deviceName": "PC00181", "complianceState": "compliant", "isEncrypted": True},
        {"deviceName": "pc00263.corp.local", "complianceState": "noncompliant", "isEncrypted": False},
    ])
    managed = _ev(host="pc00181", actor="alex.lee")
    risky = _ev(host="PC00263", actor="sam.patel")
    stranger = _ev(host="MSI-JAMIE", actor="jamie.rivers")
    for event in (managed, risky, stranger):
        enricher.enrich(event, now=BUSINESS)
    assert "managed" in managed.tags and "device-noncompliant" not in managed.tags
    assert {"managed", "device-noncompliant", "not-encrypted"} <= set(risky.tags)
    assert "unmanaged-device" in stranger.tags


def test_graph_managed_hint_wins_over_the_inventory():
    enricher = _enricher()
    enricher.set_devices([])
    event = _ev(source="entra_signin", host="LAPTOP1", detail={"device": "managed noncompliant"})
    enricher.enrich(event, now=BUSINESS)
    assert "managed" in event.tags and "device-noncompliant" in event.tags
    unmanaged = _ev(source="entra_signin", host="LAPTOP2", detail={"device": "unmanaged"})
    enricher.enrich(unmanaged, now=BUSINESS)
    assert "unmanaged-device" in unmanaged.tags and "device-noncompliant" not in unmanaged.tags


def test_destructive_burst_synthesizes_one_high_event():
    enricher = _enricher(burst_destructive_count=50)
    bursts = []
    for i in range(60):
        event = _ev(kind="file_delete", actor="alex.lee", event_time=BUSINESS + timedelta(seconds=4 * i))
        bursts.extend(enricher.enrich(event, now=event.event_time))
    assert len(bursts) == 1
    burst = bursts[0]
    assert burst.priority == PRIORITY_HIGH and burst.kind == "burst_destructive"
    assert burst.source == "collector" and "50 delete/rename/move" in burst.summary
    assert "burst" in burst.tags


def test_slow_deletes_never_burst():
    enricher = _enricher(burst_destructive_count=50)
    bursts = []
    for i in range(60):
        event = _ev(kind="file_delete", actor="joe", event_time=BUSINESS + timedelta(minutes=i))
        # Each line is seen as it happens (a record dated after "now" counts
        # as "now", so a future-dated record cannot stretch the window).
        bursts.extend(enricher.enrich(event, now=event.event_time))
    assert bursts == []


def test_failed_login_burst():
    enricher = _enricher(burst_failed_login_count=5)
    bursts = []
    for i in range(5):
        event = _ev(kind="login_failed", actor="admin", ip="203.0.113.9", event_time=BUSINESS + timedelta(seconds=i))
        bursts.extend(enricher.enrich(event, now=BUSINESS))
    assert [b.kind for b in bursts] == ["burst_failed_login"]


#: When the bot sees these records: some minutes after the failures, as Graph lags.
SEEN = BUSINESS + timedelta(minutes=20)


def _signin_fail(i, *, code="50057", ip="203.0.113.77", host="PC00182", seconds=None):
    return SecurityEvent(
        source="entra_signin",
        kind="signin_failure",
        event_time=BUSINESS + timedelta(seconds=30 * i if seconds is None else seconds),
        summary="Sign-in by chris.wong@example.com to Office 365 failed",
        source_id=f"rec-{i}",
        actor="chris.wong@example.com",
        host=host,
        ip=ip,
        detail={"result": f"failure {code}", "error_code": code},
    )


def test_a_reread_record_never_counts_twice_toward_a_burst():
    # Graph's overlap hands the same records back on every pass: 2 real
    # failures seen 4 times each must not reach a threshold of 5.
    enricher = _enricher(burst_failed_login_count=5)
    bursts = []
    for _ in range(4):
        for i in range(2):
            bursts.extend(enricher.enrich(_signin_fail(i), now=SEEN))
    assert bursts == []


def test_burst_count_is_the_number_of_distinct_records():
    enricher = _enricher(burst_failed_login_count=4)
    fired = []
    for i in (0, 0, 1, 1, 2, 2, 3, 3):  # every record delivered twice in a row
        bursts = enricher.enrich(_signin_fail(i), now=SEEN)
        fired.extend((i, b) for b in bursts)
    # Nothing until the 4th DISTINCT record, and then the count says 4.
    ((at, burst),) = fired
    assert at == 3
    assert burst.summary.startswith("4 failed sign-ins by chris.wong@")


def test_failed_login_burst_line_carries_codes_host_and_ip():
    enricher = _enricher(burst_failed_login_count=4)
    bursts = []
    for i in range(4):
        bursts.extend(enricher.enrich(_signin_fail(i), now=SEEN))
    (burst,) = bursts
    (line,) = render_lines([burst], now=BUSINESS + timedelta(minutes=5))
    assert "[COLLECTOR] 4 failed sign-ins by chris.wong@" in line
    assert "host=PC00182" in line and "ip=203.0.113.77" in line
    assert "error_codes=50057" in line


def test_a_burst_from_several_places_lists_each_code_ip_and_host():
    enricher = _enricher(burst_failed_login_count=4)
    events = [
        _signin_fail(0, code="50126", ip="203.0.113.9", host="LAPTOP1"),
        _signin_fail(1, code="50057", ip="198.51.100.7", host="LAPTOP1"),
        _signin_fail(2, code="50126", ip="203.0.113.9", host="LAPTOP2"),
        _signin_fail(3, code="50053", ip="198.51.100.7", host=""),
    ]
    (burst,) = [b for e in events for b in enricher.enrich(e, now=SEEN)]
    assert burst.ip == "" and burst.host == ""  # no single place to name
    (line,) = render_lines([burst], now=BUSINESS + timedelta(minutes=5))
    assert "error_codes=50053, 50057, 50126" in line
    assert "ips=198.51.100.7, 203.0.113.9" in line
    assert "hosts=LAPTOP1, LAPTOP2" in line
    assert " ip=" not in line and " host=" not in line


def test_records_spread_wider_than_the_window_never_burst_in_any_order():
    # A gap-filling pass can deliver older records after newer ones; five
    # failures 4 minutes apart span 16 minutes, wider than the 10 minute window.
    enricher = _enricher(burst_failed_login_count=5)
    events = [_signin_fail(i, seconds=240 * i) for i in range(5)]
    bursts = [b for e in reversed(events) for b in enricher.enrich(e, now=SEEN)]
    assert bursts == []


def test_out_of_order_records_inside_the_window_still_burst():
    enricher = _enricher(burst_failed_login_count=5)
    events = [_signin_fail(i, seconds=60 * i) for i in range(5)]
    order = [events[4], events[0], events[3], events[1], events[2]]
    bursts = [b for e in order for b in enricher.enrich(e, now=SEEN)]
    (burst,) = bursts
    assert burst.summary.startswith("5 failed sign-ins")
    assert burst.detail["first"] == events[0].event_time.isoformat()


def test_graph_overlap_rereads_spool_once_and_do_not_inflate_the_burst(tmp_path):
    bot = _bot(tmp_path, wall=_Wall(SEEN), burst_failed_login_count=4)
    first = bot.ingest_graph([_signin_fail(i) for i in range(3)])
    again = bot.ingest_graph([_signin_fail(i) for i in range(3)])  # the overlap re-read
    assert len(first) == 3 and again == []
    assert not [e for e in bot.spool.pending if e.source == "collector"]
    fourth = bot.ingest_graph([_signin_fail(3)])
    (burst,) = [e for e in fourth if e.source == "collector"]
    assert burst.summary.startswith("4 failed sign-ins")


def test_one_record_from_a_known_device_cannot_vouch_for_the_rest():
    # A spray with no device detail plus one failure from the user's own
    # laptop: the line must not read as "from PC00182".
    enricher = _enricher(burst_failed_login_count=5)
    events = [_signin_fail(0)] + [_signin_fail(i, host="", ip=f"203.0.113.{i}") for i in range(1, 5)]
    (burst,) = [b for e in events for b in enricher.enrich(e, now=SEEN)]
    assert burst.host == "" and burst.ip == ""
    (line,) = render_lines([burst], now=SEEN)
    assert "hosts=PC00182, unknown x4" in line
    assert " host=" not in line


def test_a_long_burst_listing_stays_whole_and_counts_the_rest():
    enricher = _enricher(burst_failed_login_count=9)
    events = [_signin_fail(i, ip=f"2001:db8:{i:x}::1234:5678:9abc") for i in range(9)]
    (burst,) = [b for e in events for b in enricher.enrich(e, now=SEEN)]
    listing = burst.detail["ips"]
    assert listing.endswith(" more") and "..." not in listing
    shown, rest = listing.rsplit(" +", 1)
    assert len(shown.split(", ")) + int(rest.split()[0]) == 9
    (line,) = render_lines([burst], now=SEEN)
    assert f"ips={listing}" in line  # rendered without truncation


def test_a_future_dated_record_cannot_switch_bursts_off():
    # Syslog is unauthenticated and its timestamp is the sender's: one forged
    # line dated years ahead must not push the window past every real record.
    enricher = _enricher(burst_failed_login_count=5)
    forged = _ev(kind="login_failed", actor="chris.wong", ip="198.51.100.1",
                 event_time=datetime(2099, 1, 1, tzinfo=timezone.utc))
    assert enricher.enrich(forged, now=SEEN) == []
    bursts = [b for i in range(5) for b in enricher.enrich(_signin_fail(i), now=SEEN)]
    assert [b.summary.split(" ", 1)[0] for b in bursts] == ["5"]
    assert [b.kind for b in bursts] == ["burst_failed_login"]


def test_late_entra_records_still_burst_after_a_live_nas_failure():
    # NAS lines arrive live, Entra sign-ins minutes late, and both feed one
    # failed-login counter: the live line must not age the late ones out.
    enricher = _enricher(burst_failed_login_count=5)
    live = _ev(kind="login_failed", actor="chris.wong", ip="192.168.2.50", event_time=SEEN)
    assert enricher.enrich(live, now=SEEN) == []
    bursts = [b for i in range(5) for b in enricher.enrich(_signin_fail(i), now=SEEN)]
    (burst,) = bursts
    assert burst.summary.startswith("5 failed sign-ins")
    assert burst.ip == "203.0.113.77"  # the live NAS line, 20 minutes away, is not in it


def test_a_late_older_burst_does_not_reopen_a_live_bursts_cooldown():
    enricher = _enricher(burst_failed_login_count=5)
    live = [
        _ev(kind="login_failed", actor="chris.wong", ip="192.168.2.50", event_time=SEEN - timedelta(seconds=10 * i))
        for i in range(5)
    ]
    assert len([b for e in live for b in enricher.enrich(e, now=SEEN)]) == 1
    # Late Entra records from 20 minutes earlier: a separate, older burst.
    late = [b for i in range(5) for b in enricher.enrich(_signin_fail(i), now=SEEN)]
    assert len(late) == 1
    # One more live failure is still inside the live burst's cooldown.
    again = _ev(kind="login_failed", actor="chris.wong", ip="192.168.2.50",
                event_time=SEEN + timedelta(seconds=30))
    assert enricher.enrich(again, now=SEEN + timedelta(seconds=30)) == []


def test_a_backlog_caught_up_after_an_outage_still_bursts():
    # The bot was down for hours; the failures arrive late, in time order.
    enricher = _enricher(burst_failed_login_count=5)
    later = BUSINESS + timedelta(hours=3)
    bursts = [b for i in range(5) for b in enricher.enrich(_signin_fail(i), now=later)]
    assert [b.summary.split(" ", 1)[0] for b in bursts] == ["5"]


def test_one_long_hostile_value_cannot_push_the_counts_off_the_line():
    enricher = _enricher(burst_failed_login_count=4)
    events = [_signin_fail(0, host="A" * 200)] + [_signin_fail(i, host="") for i in range(1, 4)]
    (burst,) = [b for e in events for b in enricher.enrich(e, now=SEEN)]
    (line,) = render_lines([burst], now=SEEN)
    assert "unknown x3" in line


def test_burst_record_bookkeeping_balances(tmp_path, monkeypatch):
    import nymeria.triggers.security_bot as module

    monkeypatch.setattr(module, "BURST_KEYS_CAP", 3)
    enricher = _enricher(burst_failed_login_count=4)

    def balanced():
        return enricher._burst_records == sum(len(w.keys) for w in enricher._bursts.values())

    for i in range(6):
        enricher.enrich(_signin_fail(i), now=SEEN)
    enricher.forget([_signin_fail(i) for i in range(3)])
    assert balanced() and len(enricher._bursts[("chris.wong", "failed_login")].keys) == 3
    for n in range(10):  # more accounts than the key cap: pruning runs
        enricher.enrich(_ev(kind="login_failed", actor=f"user{n}", event_time=SEEN), now=SEEN)
        assert balanced()


def test_a_burst_whose_spool_write_failed_fires_on_the_retry(tmp_path, monkeypatch):
    bot = _bot(tmp_path, wall=_Wall(SEEN), burst_failed_login_count=4)
    real_append = bot.spool.append

    def disk_full(events):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bot.spool, "append", disk_full)
    with pytest.raises(OSError):
        bot.ingest_graph([_signin_fail(i) for i in range(4)])
    monkeypatch.setattr(bot.spool, "append", real_append)
    # The poller kept its cursor, so the same records come back.
    spooled = bot.ingest_graph([_signin_fail(i) for i in range(4)])
    (burst,) = [e for e in spooled if e.source == "collector"]
    assert burst.summary.startswith("4 failed sign-ins")


def test_first_seen_tags_after_learning_and_failures_never_teach():
    enricher = _enricher(learning_days=7)
    start = BUSINESS
    # Learning: a known subnet and host are learned silently.
    learnt = _ev(actor="joe", host="PC00181", ip="192.168.2.178")
    enricher.enrich(learnt, now=start)
    assert not [t for t in learnt.tags if t.startswith("first-seen")]
    # An attacker's failure during learning must not become "known".
    enricher.enrich(_ev(kind="login_failed", actor="joe", ip="203.0.113.9"), now=start)

    later = start + timedelta(days=8)
    same = _ev(actor="joe", host="PC00181", ip="192.168.2.200", event_time=later)
    enricher.enrich(same, now=later)
    assert "first-seen-ip" in same.tags and "first-seen-subnet" not in same.tags
    assert "first-seen-host" not in same.tags
    attacker = _ev(kind="login_failed", actor="JOE@example.com", ip="203.0.113.9", event_time=later)
    enricher.enrich(attacker, now=later)
    assert "first-seen-subnet" in attacker.tags


def test_allowlisted_accounts_are_low_priority_and_never_burst():
    enricher = _enricher(allowlist_accounts="svc.backup", burst_destructive_count=2)
    events = [_ev(kind="file_delete", actor="SVC.BACKUP", host="x") for _ in range(5)]
    bursts = [b for e in events for b in enricher.enrich(e, now=BUSINESS)]
    assert bursts == []
    assert all(e.priority == PRIORITY_LOW and "allowlisted" in e.tags for e in events)


def test_off_hours_tag_uses_the_business_zone():
    enricher = _enricher()
    night = _ev(actor="joe", event_time=NIGHT)
    day = _ev(actor="joe", event_time=BUSINESS)
    enricher.enrich(night, now=NIGHT)
    enricher.enrich(day, now=BUSINESS)
    assert "off-hours" in night.tags and "off-hours" not in day.tags


def test_baseline_persists(tmp_path):
    path = tmp_path / "baseline.json"
    first = Enricher(_config(learning_days=0), baseline_path=path)
    first.enrich(_ev(actor="joe", ip="192.168.2.1"), now=BUSINESS)
    first.save_baseline()
    second = Enricher(_config(learning_days=0), baseline_path=path)
    event = _ev(actor="joe", ip="192.168.2.1")
    second.enrich(event, now=BUSINESS)
    assert not [t for t in event.tags if t.startswith("first-seen")]


@pytest.mark.parametrize(
    "spec, moment, inside",
    [
        ("mon-fri 07:00-19:00", BUSINESS, True),
        ("mon-fri 07:00-19:00", NIGHT, False),
        ("sat,sun 09:00-12:00", BUSINESS, False),
        ("fri-mon 00:00-23:59", datetime(2026, 11, 22, 1, tzinfo=timezone.utc), True),  # Sunday
    ],
)
def test_business_hours(spec, moment, inside):
    from zoneinfo import ZoneInfo

    assert BusinessHours.parse(spec).contains(moment, ZoneInfo("Australia/Sydney")) is inside


def test_business_hours_rejects_garbage():
    with pytest.raises(ValueError):
        BusinessHours.parse("whenever")


def test_name_normalisers():
    assert normalize_account("CORP\\Alex.Lee") == "alex.lee"
    assert normalize_account("alex.lee@example.com") == "alex.lee"
    assert normalize_device("DESKTOP-AB12CD3-EXTRA-LONG.corp") == "desktop-ab12cd3"
    assert normalize_device("192.168.2.10") == ""


# ── Ingest ──────────────────────────────────────────────────────────────────


def test_syslog_line_reaches_the_spool_enriched(tmp_path):
    bot = _bot(tmp_path)
    bot.enricher.set_devices([{"deviceName": "PC00181", "complianceState": "compliant"}])
    bot.on_syslog(
        "<30>Nov 19 15:57:51 OFFICE-NAS-1 Connection: User [alex.lee] from [PC00181(192.168.2.178)] "
        "via [CIFS(SMB3)] accessed shared folder [COMPANY DATA].",
        "192.168.2.10",
    )
    (event,) = bot.flush_inbox()
    assert event.seq == 1 and event.actor == "alex.lee" and "managed" in event.tags
    assert bot.spool.state.get("syslog_seen") is True


# ── Graph polling ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_graph_events_are_spooled_before_the_cursor_moves(tmp_path):
    order: list[str] = []
    api = _FakeAPI()
    api.collect_response = {
        "results": {
            "entra_audits": {
                "status": "ok",
                "cursor": "2026-11-19T05:00:00Z",
                "events": [
                    {"source": "entra_audit", "kind": "role_assigned", "event_time": "2026-11-19T04:59:00Z",
                     "summary": "Global Administrator granted to eve", "source_id": "a1",
                     "priority": "high", "tags": ["allowlisted"]},
                ],
            },
            "defender_alerts": {"status": "throttled", "retry_after_seconds": 300, "events": []},
        }
    }
    poller = GraphPoller(
        api,
        user_id="owner",
        sources=("entra_audits", "defender_alerts"),
        cursors={"entra_audits": "2026-11-19T04:00:00Z"},
        on_events=lambda events: order.append(f"events:{len(events)}:{events[0].tags}"),
        save_cursors=lambda cursors: order.append(f"cursor:{cursors['entra_audits']}"),
        clock=_Clock(),
    )
    delay = await poller.poll_once()
    assert api.collect_calls[0]["cursors"] == {"entra_audits": "2026-11-19T04:00:00Z"}
    # Producer-supplied tags are stripped: only collector code may tag.
    assert order == ["events:1:[]", "cursor:2026-11-19T05:00:00Z"]
    assert delay == 300
    assert poller.health["defender_alerts"].failing_since is not None
    assert poller.health["entra_audits"].failing_since is None


@pytest.mark.asyncio
async def test_partial_and_throttled_passes_still_spool_what_they_read():
    api = _FakeAPI()
    page = [{"source": "entra_signin", "kind": "signin", "event_time": "2026-11-19T04:00:00Z",
             "summary": "s", "source_id": "x1"}]
    api.collect_response = {"results": {
        "entra_signins": {"status": "partial", "cursor": "c-partial", "events": page},
        "entra_audits": {"status": "throttled", "retry_after_seconds": 90, "cursor": "c-thr",
                         "events": [{**page[0], "source": "entra_audit", "source_id": "y1"}]},
    }}
    got: list[str] = []
    poller = GraphPoller(
        api, user_id="u", sources=("entra_signins", "entra_audits"), cursors={},
        on_events=lambda events: got.extend(e.source_id for e in events),
        save_cursors=lambda c: None, clock=_Clock(),
    )
    await poller.poll_once()
    assert got == ["x1", "y1"]
    assert poller.cursors == {"entra_signins": "c-partial", "entra_audits": "c-thr"}
    assert poller.health["entra_signins"].failing_since is None
    assert poller.health["entra_audits"].failing_since is not None


@pytest.mark.asyncio
async def test_not_configured_graph_is_quiet_not_failing():
    api = _FakeAPI()
    api.collect_response = {"results": {"entra_signins": {"status": "not_configured", "events": []}}}
    poller = GraphPoller(
        api, user_id="u", sources=("entra_signins",), cursors={},
        on_events=lambda e: None, save_cursors=lambda c: None, clock=_Clock(),
    )
    await poller.poll_once()
    assert poller.health["entra_signins"].failing_since is None


# ── Dead-man's switch (behaviours 12, 13) ───────────────────────────────────


@pytest.mark.asyncio
async def test_graph_failure_alerts_once_then_resolves(tmp_path):
    api = _FakeAPI()
    clock = _Clock()
    bot = _bot(tmp_path, api=api, clock=clock, graph_sources=("entra_signins",))
    health = bot.graph.health["entra_signins"]
    health.status, health.detail, health.failing_since = "unauthorized", "certificate expired", clock.t
    await bot.check_health()
    assert api.alerts == []  # not yet past the window
    clock.t += GRAPH_FAILING_MINUTES * 60 + 1
    await bot.check_health()
    await bot.check_health()
    assert len(api.alerts) == 1
    assert "entra_signins" in api.alerts[0] and "certificate expired" in api.alerts[0]
    clock.t += ALERT_REPEAT_SECONDS
    await bot.check_health()
    assert len(api.alerts) == 2  # still broken an hour later: repeat once
    health.failing_since = None
    await bot.check_health()
    assert api.alerts[-1].startswith("[SECURITY BOT] Resolved")
    await bot.check_health()
    assert len(api.alerts) == 3


@pytest.mark.asyncio
async def test_alert_that_reached_no_destination_is_retried():
    sent: list[str] = []
    destinations: list[list[str]] = [[], ["email"]]

    async def send(message):
        sent.append(message)
        return destinations.pop(0)

    switch = DeadMansSwitch(send, clock=_Clock())
    await switch.update("relay_failing", True, "[SECURITY BOT] relay down")
    assert "no destination" in switch.last_error
    await switch.update("relay_failing", True, "[SECURITY BOT] relay down")
    assert len(sent) == 2 and switch.last_error == ""


@pytest.mark.asyncio
async def test_syslog_silence_alerts_only_in_business_hours(tmp_path):
    api = _FakeAPI()
    clock = _Clock()
    wall = _Wall(BUSINESS)
    bot = _bot(tmp_path, api=api, clock=clock, wall=wall, syslog_udp_port=5514, silence_minutes=120)
    await bot.check_health()
    assert api.alerts == []  # never heard a sender: not armed
    assert bot.receiver is not None
    assert bot.receiver.accept(b"<14>Nov 19 15:00:00 nas app: hi", "192.168.2.10")
    clock.t += 121 * 60
    wall.now = NIGHT
    await bot.check_health()
    assert api.alerts == []
    wall.now = BUSINESS
    await bot.check_health()
    assert len(api.alerts) == 1 and "No syslog received" in api.alerts[0]


@pytest.mark.asyncio
async def test_relay_failing_for_long_alerts(tmp_path, monkeypatch):
    async def boom(handler):
        raise ConnectionError("down")

    api = _FakeAPI()
    api.sync_fail = True
    clock = _Clock()
    _consume(monkeypatch, boom)
    bot = _bot(tmp_path, api=api, clock=clock)
    bot.ingest_now([_ev()])
    await bot.deliver("pulse")
    clock.t += 16 * 60
    await bot.check_health()
    assert len(api.alerts) == 1 and "1 pending" in api.alerts[0]


# ── Wiring and invariants (behaviour 16) ────────────────────────────────────


def test_bot_calls_only_its_allowlisted_api_methods():
    """Behaviour 16: the bot never writes thread config. Checked as an
    allowlist over every API-client method the module calls (``self.api.X``
    or a GraphPoller's ``self._api.X``), so a new config-writing call fails
    here whatever its name."""
    import ast

    import nymeria.triggers.security_bot as module

    allowed = {"chat", "security_collect", "security_devices", "send_external_notification", "health"}
    called: set[str] = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr in {"api", "_api"}
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "self"
        ):
            called.add(node.attr)
    assert called and called <= allowed, sorted(called - allowed)
    # The relay goes through the SSE consumer with the client object, which
    # only ever POSTs /chat; nothing else receives ``self.api``.
    passed = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.Call)
        for arg in node.args
        if isinstance(arg, ast.Attribute) and arg.attr == "api"
        and isinstance(arg.value, ast.Name) and arg.value.id == "self"
    ]
    assert {getattr(n.func, "id", getattr(n.func, "attr", "")) for n in passed} == {
        "consume_chat_stream_with_recovery"
    }


def test_build_config_reads_settings():
    from types import SimpleNamespace

    settings = SimpleNamespace(
        security_bot_nymeria_user_id="owner",
        security_bot_thread_id="sec",
        security_bot_analyst_tool="Analyst",
        security_bot_pulse_interval=90,
        security_bot_alert_cooldown_seconds=10,
        security_bot_max_lines=99,
        security_bot_max_events=4321,
        security_bot_syslog_tcp_port=6000,
        security_bot_syslog_udp_port=0,
        security_bot_syslog_allowed_senders="192.168.2.10",
        security_bot_graph_sources="entra_audits, defender_alerts,",
        security_bot_graph_poll_seconds=300,
        security_bot_device_refresh_minutes=30,
        security_bot_timezone="Australia/Sydney",
        security_bot_business_hours="mon-sat 08:00-18:00",
        security_bot_allowlist_accounts="svc",
        security_bot_home_countries="AU,NZ",
        security_bot_learning_days=3,
        security_bot_burst_destructive_count=20,
        security_bot_burst_failed_login_count=4,
        security_bot_silence_minutes=60,
        security_bot_retention_days=30,
    )
    config = build_config(settings)
    assert config.graph_sources == ("entra_audits", "defender_alerts")
    assert (config.user_id, config.thread_id, config.pulse_interval) == ("owner", "sec", 90)
    assert (config.syslog_tcp_port, config.syslog_udp_port) == (6000, 0)
    assert config.business_hours == "mon-sat 08:00-18:00" and config.retention_days == 30
    assert config.home_countries == "AU,NZ"
    assert (config.max_lines, config.max_events) == (99, 4321)


# ── Review fixes: delivery, fast path, trust, resilience ────────────────────


@pytest.mark.asyncio
async def test_queued_turn_is_resent_at_the_next_pulse_with_a_note(tmp_path, monkeypatch):
    """The server's prompt queue is in memory: a queued batch is not landed."""
    outcomes = ["queued", "completed"]

    async def busy_then_free(handler):
        return outcomes.pop(0)

    clock = _Clock()
    calls = _consume(monkeypatch, busy_then_free)
    bot = _bot(tmp_path, clock=clock, pulse_interval=60)
    bot.ingest_now([_ev(summary="kept until it lands")])
    assert await bot.deliver("pulse") == "queued"
    assert bot.spool.committed_seq == 0
    # No failure backoff: the retry comes at the pulse interval.
    assert bot.next_action(clock.t) == (None, pytest.approx(60))
    assert bot._retry_seconds == 30
    clock.t += 60
    assert await bot.deliver("pulse") == "delivered"
    assert "Redelivery (attempt 2)" in calls[1]["message"]
    assert bot.spool.committed_seq == 1


@pytest.mark.asyncio
async def test_queued_alert_stays_an_alert(tmp_path, monkeypatch):
    outcomes = ["queued", "completed"]

    async def busy_then_free(handler):
        return outcomes.pop(0)

    clock = _Clock()
    calls = _consume(monkeypatch, busy_then_free)
    bot = _bot(tmp_path, clock=clock, pulse_interval=60, alert_cooldown_seconds=30)
    bot.ingest_now([_ev(summary="role granted", priority=PRIORITY_HIGH)])
    assert await bot.deliver("alert") == "queued"
    assert bot.next_action(clock.t + 59)[0] is None
    assert bot.next_action(clock.t + 60) == ("alert", 0.0)
    clock.t += 60
    assert await bot.deliver("alert") == "delivered"
    assert calls[1]["message"].startswith("[Security alert")


@pytest.mark.asyncio
async def test_alert_jumps_a_routine_backlog_and_is_never_resent(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path, max_lines=5)
    bot.ingest_now([_ev(summary=f"routine {i}") for i in range(20)])
    bot.ingest_now([_ev(summary="Global Administrator granted to eve", priority=PRIORITY_HIGH)])
    assert await bot.deliver("alert") == "delivered"
    message = calls[0]["message"]
    assert "Global Administrator granted to eve" in message and "routine 0" not in message
    assert "sent ahead of older routine events" in message
    assert calls[0]["chat_kwargs"]["platform_origin"]["message_id"].startswith("h21-21")
    assert [e.seq for e in bot.spool.pending] == list(range(1, 21))

    # A restart neither loses the backlog nor resends the alert.
    restarted = _bot(tmp_path, max_lines=5)
    assert [e.seq for e in restarted.spool.pending] == list(range(1, 21))
    for _ in range(4):
        assert await restarted.deliver("pulse") == "delivered"
    sent = "".join(c["message"] for c in calls[1:])
    assert "routine 19" in sent and "granted to eve" not in sent
    # With the backlog delivered the cursor moves past the early seq.
    assert restarted.spool.committed_seq == 21 and "early" not in restarted.spool.state
    assert await restarted.deliver("pulse") == "empty"


@pytest.mark.asyncio
async def test_alert_inside_the_prefix_is_an_ordinary_in_order_batch(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    bot = _bot(tmp_path)
    bot.ingest_now([_ev(summary="routine"), _ev(summary="urgent", priority=PRIORITY_HIGH)])
    assert await bot.deliver("alert") == "delivered"
    assert "routine" in calls[0]["message"] and "sent ahead" not in calls[0]["message"]
    assert bot.spool.committed_seq == 2


@pytest.mark.asyncio
async def test_events_arriving_during_the_turn_wait_for_the_pulse_interval(tmp_path, monkeypatch):
    # The relay lasts as long as the triage turn, and new events keep
    # arriving meanwhile. They are not a leftover backlog: the next batch
    # must keep the pulse cadence instead of following 10 s after each turn.
    bot_ref: list[SecurityLogBot] = []

    async def arrivals(handler):
        bot_ref[0].ingest_now([_ev(summary=f"arrived mid-turn {i}") for i in range(5)])
        return "completed"

    calls = _consume(monkeypatch, arrivals)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, pulse_interval=300)
    bot_ref.append(bot)
    bot.ingest_now([_ev(summary="first")])
    assert await bot.deliver("pulse") == "delivered"
    assert len(bot.spool.pending) == 5
    assert bot.next_action(clock.t + 10) == (None, pytest.approx(290))
    assert bot.next_action(clock.t + 300) == ("pulse", 0.0)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_flood_backlog_drains_at_the_pulse_interval(tmp_path, monkeypatch):
    _consume(monkeypatch)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, max_lines=10, pulse_interval=60)
    bot.ingest_now([_ev(summary=f"line {i}") for i in range(1200)])
    await bot.deliver("pulse")
    assert len(bot.spool.pending) > 1000
    assert bot.next_action(clock.t) == (None, pytest.approx(60))


@pytest.mark.asyncio
async def test_paused_alert_keeps_its_urgency_without_spinning(tmp_path, monkeypatch):
    calls = _consume(monkeypatch)
    clock = _Clock()
    bot = _bot(tmp_path, clock=clock, alert_cooldown_seconds=30, pulse_interval=300)
    bot.ingest_now([_ev(summary="urgent", priority=PRIORITY_HIGH)])
    (bot.root / PAUSE_FILE).write_text("")
    assert await bot.deliver("alert") == "paused"
    kind, wait = bot.next_action(clock.t)
    assert kind is None and wait == pytest.approx(30)
    (bot.root / PAUSE_FILE).unlink()
    clock.t += 30
    assert bot.next_action(clock.t) == ("alert", 0.0)
    assert await bot.deliver("alert") == "delivered"
    assert calls[0]["message"].startswith("[Security alert")


_BLOCK_LINE = "<2>Nov 19 15:00:00 OFFICE-NAS-1 System: Host [192.168.2.10] was blocked via [SSH]."


@pytest.mark.parametrize(
    "allowed, transport, verified",
    [("", "tcp", False), ("192.168.2.0/24", "udp", False), ("192.168.2.0/24", "tcp", True)],
)
def test_syslog_urgency_counts_only_from_a_verified_sender(tmp_path, allowed, transport, verified):
    bot = _bot(tmp_path, syslog_tcp_port=5514, syslog_allowed_senders=allowed)
    bot.on_syslog(_BLOCK_LINE, "192.168.2.10", transport)
    (event,) = bot.flush_inbox()
    if verified:
        assert event.priority == PRIORITY_HIGH and "claims-high" not in event.tags
        assert bot._urgent
    else:
        assert event.priority != PRIORITY_HIGH and "claims-high" in event.tags
        assert not bot._urgent


def test_failed_spool_write_keeps_the_inbox_for_the_next_flush(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    bot.on_syslog("<14>Nov 19 15:00:00 nas app: first", "192.168.2.10")
    real_append = bot.spool.append

    def disk_full(events):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bot.spool, "append", disk_full)
    with pytest.raises(OSError):
        bot.flush_inbox()
    bot.on_syslog("<14>Nov 19 15:00:01 nas app: second", "192.168.2.10")
    monkeypatch.setattr(bot.spool, "append", real_append)
    spooled = bot.flush_inbox()
    assert [e.summary for e in spooled] == ["app: first", "app: second"]


@pytest.mark.asyncio
async def test_a_delivery_crash_before_the_relay_arms_the_relay_alert(tmp_path, monkeypatch):
    import asyncio

    _consume(monkeypatch)
    api = _FakeAPI()
    clock = _Clock()
    bot = _bot(tmp_path, api=api, clock=clock)
    bot.ingest_now([_ev()])

    def disk_full(batch):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bot.spool, "record_attempt", disk_full)
    bot._next_pulse = clock.t
    task = asyncio.create_task(bot._pulse_loop())
    for _ in range(50):
        await asyncio.sleep(0.01)
        if bot.last_relay_error:
            break
    bot._closing = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "No space left" in bot.last_relay_error
    clock.t += 16 * 60
    await bot.check_health()
    assert any("have not reached the triage thread" in a for a in api.alerts)


@pytest.mark.asyncio
async def test_housekeeping_survives_failing_steps(tmp_path, monkeypatch):
    import nymeria.core.service_health as service_health

    beats: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        service_health,
        "write_service_heartbeat",
        lambda name, status, details: beats.append((status, details)),
    )
    bot = _bot(tmp_path)

    def broken():
        raise OSError(28, "No space left on device")

    async def broken_health():
        raise RuntimeError("health check blew up")

    monkeypatch.setattr(bot.spool, "save_state", broken)
    monkeypatch.setattr(bot, "check_health", broken_health)
    await bot.housekeep()  # must not raise
    ((status, details),) = beats
    assert status == "unhealthy"
    assert any("health check blew up" in e for e in details["housekeeping_errors"])
    assert any("No space left" in e for e in details["housekeeping_errors"])


@pytest.mark.asyncio
async def test_restart_in_business_hours_is_not_a_silence_alarm(tmp_path):
    """Behaviour 13: syslog_seen persists, the receive time does not; silence
    is measured from the restart, not from never."""
    api = _FakeAPI()
    first = _bot(tmp_path, api=api, syslog_tcp_port=5514)
    assert first.receiver is not None
    assert first.receiver.accept(b"<14>Nov 19 15:00:00 nas app: hi", "192.168.2.10")
    first.flush_inbox()
    first.spool.save_state()

    clock = _Clock(50_000.0)
    restarted = _bot(tmp_path, api=api, clock=clock, syslog_tcp_port=5514, silence_minutes=120)
    await restarted.check_health()
    assert api.alerts == []
    clock.t += 121 * 60
    await restarted.check_health()
    assert len(api.alerts) == 1 and "No syslog received" in api.alerts[0]


@pytest.mark.asyncio
async def test_partial_inventory_tags_known_devices_but_never_calls_one_unmanaged(tmp_path):
    api = _FakeAPI()
    api.devices_response = {
        "status": "partial",
        "devices": [{"deviceName": "PC00181", "complianceState": "compliant"}],
    }
    bot = _bot(tmp_path, api=api)
    await bot.refresh_devices()
    known = _ev(host="PC00181", actor="joe")
    unknown = _ev(host="PC00999", actor="joe")
    bot.enricher.enrich(known, now=BUSINESS)
    bot.enricher.enrich(unknown, now=BUSINESS)
    assert "managed" in known.tags
    assert "unmanaged-device" not in unknown.tags


def test_burst_counters_and_baseline_stay_bounded(monkeypatch):
    import nymeria.triggers.security_bot as module

    monkeypatch.setattr(module, "BURST_KEYS_CAP", 50)
    monkeypatch.setattr(module, "BASELINE_ACTORS_CAP", 40)
    enricher = _enricher(burst_failed_login_count=5)
    for i in range(500):
        when = BUSINESS + timedelta(seconds=i)
        enricher.enrich(_ev(kind="login_failed", actor=f"user{i}", event_time=when), now=when)
        enricher.enrich(_ev(actor=f"staff{i}", ip=f"10.0.{i % 250}.1", event_time=when), now=when)
    assert len(enricher._bursts) <= 50 and len(enricher._burst_fired) <= 50
    assert len(enricher.baseline["actors"]) <= 40
    # The most recently active account is one that is kept.
    assert "staff499" in enricher.baseline["actors"]


# ── Non-interactive sign-ins (v2 plan behaviours 1 to 4) ────────────────────


def _ni(code="0", country="AU", actor="joe@example.com", ip="203.0.113.5", minute=0, **kw):
    success = code == "0"
    return SecurityEvent(
        source="entra_signin",
        kind="signin_success" if success else "signin_failure",
        event_time=BUSINESS + timedelta(minutes=minute),
        summary=f"Sign-in by {actor} {'succeeded' if success else 'failed'}",
        actor=actor,
        ip=ip,
        detail={"signin_type": "nonInteractiveUser", "error_code": code, "country": country,
                "result": "success" if success else f"failure {code}"},
        **kw,
    )


def test_routine_noninteractive_failures_are_dropped_and_never_burst(tmp_path):
    bot = _bot(tmp_path, burst_failed_login_count=5)
    spooled = bot.ingest_graph([_ni(code="70044", minute=i % 5) for i in range(30)])
    assert spooled == [] and bot.spool.pending == []
    assert not bot.enricher._bursts


def test_attack_shaped_noninteractive_failures_are_kept_and_burst(tmp_path):
    bot = _bot(tmp_path, burst_failed_login_count=5)
    spooled = bot.ingest_graph([_ni(code="50126", minute=i) for i in range(5)])
    kinds = [e.kind for e in spooled]
    assert kinds.count("signin_failure") == 5 and "burst_failed_login" in kinds


def test_home_country_success_teaches_only_its_country_without_a_line(tmp_path):
    bot = _bot(tmp_path, home_countries="au, nz", learning_days=0)
    # A home country new for the account is kept once (first-seen), then learned.
    (first,) = bot.ingest_graph([_ni(country="NZ", ip="198.51.100.20")])
    assert "first-seen-country" in first.tags
    assert bot.ingest_graph([_ni(country="NZ", ip="192.0.2.40", minute=5)]) == []
    # A known home country is dropped without a line.
    assert bot.ingest_graph([_ni(country="NZ", ip="203.0.113.5", minute=10)]) == []
    # The address was NOT learned from the dropped token use: a domestic token
    # replay must not hide the attacker's interactive sign-in from that address.
    later = SecurityEvent(
        source="entra_signin", kind="signin_success", event_time=BUSINESS + timedelta(hours=1),
        summary="Sign-in by joe", actor="joe@example.com", ip="203.0.113.5",
        detail={"country": "NZ"},
    )
    (attacker,) = bot.ingest_graph([later])
    assert "first-seen-subnet" in attacker.tags and "first-seen-country" not in attacker.tags


def test_a_kept_token_use_stays_kept_when_its_spool_write_is_retried(tmp_path, monkeypatch):
    bot = _bot(tmp_path, learning_days=0)  # no home list: only a new country is kept
    bot.enricher.baseline["actors"]["joe"] = {"countries": {"AU": "2026-11-01T00:00:00+00:00"}}
    real_append = bot.spool.append

    def broken(events):
        raise OSError("disk full")

    monkeypatch.setattr(bot.spool, "append", broken)
    with pytest.raises(OSError):
        bot.ingest_graph([_ni(country="US", ip="192.0.2.7", source_id="ni-1")])
    monkeypatch.setattr(bot.spool, "append", real_append)
    # The poller re-fetches the same sign-in as a fresh event; the baseline now
    # knows US, but the first verdict holds.
    (kept,) = bot.ingest_graph([_ni(country="US", ip="192.0.2.7", source_id="ni-1")])
    assert kept.source_id == "ni-1"
    # Written once, the verdict is forgotten (the memo only bridges a failed write).
    assert bot._kept_unwritten == {}
    assert bot.ingest_graph([_ni(country="US", ip="192.0.2.7", source_id="ni-2")]) == []


def test_foreign_or_new_country_token_use_is_kept(tmp_path):
    bot = _bot(tmp_path, home_countries="AU")
    (abroad,) = bot.ingest_graph([_ni(country="RU", ip="198.51.100.9")])
    assert abroad.detail["country"] == "RU"
    # With no home list, only a country new for the account is kept, and only
    # once the baseline has finished learning.
    wall = _Wall(BUSINESS)
    plain = _bot(tmp_path / "plain", wall=wall, learning_days=7)
    assert plain.ingest_graph([_ni(country="AU")]) == []
    wall.now = BUSINESS + timedelta(days=8)
    assert plain.ingest_graph([_ni(country="AU", minute=60 * 24 * 8)]) == []
    (new_country,) = plain.ingest_graph([_ni(country="US", ip="192.0.2.7", minute=60 * 24 * 8 + 5)])
    assert "first-seen-country" in new_country.tags


def test_interactive_and_service_principal_signins_are_unfiltered(tmp_path):
    bot = _bot(tmp_path, home_countries="AU")
    interactive = _ni(code="70044")
    interactive.detail.pop("signin_type")
    service = _ni(country="AU")
    service.detail["signin_type"] = "servicePrincipal"
    assert len(bot.ingest_graph([interactive, service])) == 2


@pytest.mark.asyncio
async def test_graph_polling_goes_through_the_noninteractive_filter(tmp_path):
    api = _FakeAPI()
    refresh = {"source": "entra_signin", "kind": "signin_failure", "event_time": "2026-11-19T04:59:00Z",
               "summary": "token refresh failed", "source_id": "r1", "actor": "joe",
               "detail": {"signin_type": "nonInteractiveUser", "error_code": "70044"}}
    spray = {**refresh, "source_id": "r2", "summary": "bad password",
             "detail": {"signin_type": "nonInteractiveUser", "error_code": "50126"}}
    api.collect_response = {"results": {"signins_noninteractive": {"status": "ok", "events": [refresh, spray]}}}
    bot = _bot(tmp_path, api=api, graph_sources=("signins_noninteractive",))
    await bot.graph.poll_once()
    assert [e.summary for e in bot.spool.pending] == ["bad password"]
