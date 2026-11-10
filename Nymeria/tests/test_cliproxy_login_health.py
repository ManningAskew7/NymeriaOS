"""CLIProxy login watch (2026-10-21, after the 2026-10-19 silent outage).

The shared Claude login's refresh token expired; the proxy kept "retrying"
it, every Claude-backed instance failed for ~37 h, and the operator heard
about it from a user. These tests pin the watch's observable contract: who
gets told what, when, and how often. Entry shapes are copied from the live
v8.0.29 `GET /v0/management/auth-files` listing (nanosecond +08:00 stamps
included), trimmed to the fields the watch reads.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nymeria.cliproxy import login_health as lh
from nymeria.cliproxy.management_client import CLIProxyAuthError, CLIProxyUnreachable

NOW = datetime(2026, 10, 20, 19, 30, tzinfo=timezone.utc)
CLAUDE_ACCOUNT = "owner@example.com"


def _stamp(dt: datetime) -> str:
    """The proxy's own format: +08:00 offset, nanosecond fraction."""
    local = dt.astimezone(timezone(timedelta(hours=8)))
    return local.strftime("%Y-%m-%dT%H:%M:%S") + ".918943581+08:00"


def _claude(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "claude-owner@example.com.json",
        "name": "claude-owner@example.com.json",
        "provider": "claude",
        "type": "claude",
        "account": CLAUDE_ACCOUNT,
        "email": CLAUDE_ACCOUNT,
        "disabled": False,
        "unavailable": False,
        "status": "active",
        "status_message": "",
        "last_refresh": _stamp(NOW - timedelta(hours=1)),
    }
    entry.update(overrides)
    return entry


def _lapsed_claude(message: str = "invalid grant (retrying)") -> dict[str, Any]:
    # The live entry at diagnosis time: error status, refresh 36 h stale.
    return _claude(
        status="error",
        status_message=message,
        unavailable=True,
        last_refresh=_stamp(NOW - timedelta(hours=36)),
    )


def _codex(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "codex-owner@example.com-pro.json",
        "name": "codex-owner@example.com-pro.json",
        "provider": "codex",
        "type": "codex",
        "account": CLAUDE_ACCOUNT,
        "disabled": False,
        "unavailable": False,
        "status": "active",
        "status_message": "",
        "last_refresh": _stamp(NOW - timedelta(hours=30)),
    }
    entry.update(overrides)
    return entry


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict]]:
    """Each owner alert the watch sends: ``(admin_id, message, extra kwargs)``.

    The sweep imports the sender function-locally at call time, so patching
    the dispatch module attribute intercepts it. What that sender delivers
    (in-app row, profile destinations, push) is covered end to end in the
    "#514" section below, against the real dispatch.
    """
    captured: list[tuple[str, str, dict]] = []

    def _capture(message: str, settings=None, *, user_id: str, **kwargs):
        captured.append((user_id, message, kwargs))

    from nymeria.core import notification_dispatch

    monkeypatch.setattr(notification_dispatch, "send_owner_alert_with_push", _capture)
    return captured


def _sweep(entries: list[dict[str, Any]], tmp_path: Path, *, now: datetime = NOW,
           admins: tuple[str, ...] = ("alice", "bob")) -> int:
    return lh.sweep_login_health(entries, tmp_path, admin_ids=admins, now=now)


# ── B1 / B2: a lapsed login notifies every admin once ──────────────────────


@pytest.mark.parametrize(
    "message",
    [
        "invalid grant (retrying)",
        "unauthorized (refresh token invalid)",
        "token expired",
        "unauthorized",
        "invalid_grant",
    ],
)
def test_lapsed_login_notifies_every_admin_with_the_relogin_command(
    message: str, tmp_path: Path, sent: list
) -> None:
    assert _sweep([_lapsed_claude(message)], tmp_path) == 1

    assert [user for user, _, _ in sent] == ["alice", "bob"]
    summary = sent[0][1]
    # The notification centre keeps 200 characters: state and command must
    # land inside them, ahead of the proxy's own words.
    head = summary[:200]
    assert "lapsed" in head
    assert "/provider cliproxy claude" in head
    assert CLAUDE_ACCOUNT in head
    assert message in summary
    # #406 owner-alert convention: the note leads with its [TAG].
    assert summary.startswith("[LOGIN LAPSED] ")


def test_lapsed_login_is_notified_once_across_passes_and_restarts(
    tmp_path: Path, sent: list
) -> None:
    _sweep([_lapsed_claude()], tmp_path)
    sent.clear()

    # Later passes in the same outage (the state file is the only memory, so
    # this is also the restart case).
    assert _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(minutes=15)) == 0
    assert _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(hours=6)) == 0
    assert sent == []


def test_lapsed_login_is_logged_on_every_pass(
    tmp_path: Path, sent: list, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=lh.__name__)
    _sweep([_lapsed_claude()], tmp_path)
    _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(minutes=15))

    lapse_lines = [r for r in caplog.records if "has lapsed" in r.getMessage()]
    assert len(lapse_lines) == 2


# ── B3 / B4: the Claude early warning ──────────────────────────────────────


def test_stale_claude_refresh_warns_before_the_outage_then_escalates(
    tmp_path: Path, sent: list
) -> None:
    # Last good refresh 5 h ago: the 4 h scheduled refresh failed and the
    # 8 h access token has about 3 h left. Status still reads active.
    stale = _claude(last_refresh=_stamp(NOW - timedelta(hours=5)))

    assert _sweep([stale], tmp_path) == 1
    summary = sent[0][1]
    assert "failing its token refresh" in summary
    assert "in about 3 hours" in summary
    assert "/provider cliproxy claude" in summary[:200]

    # Same state next pass: quiet.
    sent.clear()
    assert _sweep([stale], tmp_path, now=NOW + timedelta(minutes=15)) == 0
    assert sent == []

    # The token dies: the lapse is a NEW, higher phase and notifies again.
    assert _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(hours=4)) == 1
    assert "has lapsed" in sent[-1][1]


def test_claude_refresh_within_the_cadence_is_healthy(tmp_path: Path, sent: list) -> None:
    fresh = _claude(last_refresh=_stamp(NOW - timedelta(hours=4, minutes=20)))

    assert _sweep([fresh], tmp_path) == 0
    assert sent == []
    assert not (tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME).exists()


def test_stale_claude_past_token_expiry_reads_lapsed_even_without_a_status(
    tmp_path: Path, sent: list
) -> None:
    # No auth-family status message, but 9 h since the last refresh: the 8 h
    # token is gone, so this is an outage, not an early warning.
    dead = _claude(last_refresh=_stamp(NOW - timedelta(hours=9)))

    assert _sweep([dead], tmp_path) == 1
    assert "has lapsed" in sent[0][1]


def test_under_an_hour_left_says_within_the_hour(tmp_path: Path, sent: list) -> None:
    late = _claude(last_refresh=_stamp(NOW - timedelta(hours=7, minutes=30)))

    _sweep([late], tmp_path)

    assert "within the hour" in sent[0][1]


def test_other_providers_get_no_stale_refresh_warning_but_do_get_lapse_alerts(
    tmp_path: Path, sent: list
) -> None:
    # Codex refreshes on its own (daily-ish) cadence the watch does not know.
    assert _sweep([_codex()], tmp_path) == 0
    assert sent == []

    lapsed_codex = _codex(status="error", status_message="unauthorized", unavailable=True)
    assert _sweep([lapsed_codex], tmp_path) == 1
    assert "/provider cliproxy codex" in sent[0][1]


# ── B5 / B6 / B7: what must NOT alert ──────────────────────────────────────


@pytest.mark.parametrize(
    "message",
    [
        "transient upstream error",
        "quota exhausted",
        "not_found",
        "request failed",
        "cloudflare challenge",
        "payment_required",
    ],
)
def test_per_request_cooldowns_never_alert(message: str, tmp_path: Path, sent: list) -> None:
    cooling = _claude(status="error", status_message=message, unavailable=True)

    assert _sweep([cooling], tmp_path) == 0
    assert sent == []


def test_disabled_logins_never_alert(tmp_path: Path, sent: list) -> None:
    # The live codex-plus file: disabled, refresh failing forever.
    disabled = _lapsed_claude() | {"disabled": True}
    status_disabled = _lapsed_claude("disabled (invalid grant)") | {"status": "disabled"}

    assert _sweep([disabled, status_disabled], tmp_path) == 0
    assert sent == []


def test_fresh_relogin_beside_the_dead_legacy_file_reads_healthy(
    tmp_path: Path, sent: list
) -> None:
    # v8 writes claude-<hash>-<email>.json and merges the legacy file only
    # after the first request; meanwhile both list for the same account.
    relogin = _claude(
        id="claude-1a2b-owner@example.com.json",
        name="claude-1a2b-owner@example.com.json",
        last_refresh=_stamp(NOW - timedelta(minutes=5)),
    )

    assert _sweep([_lapsed_claude(), relogin], tmp_path) == 0
    assert sent == []


def test_a_second_account_lapsing_is_reported_on_its_own(tmp_path: Path, sent: list) -> None:
    other = _lapsed_claude() | {
        "name": "claude-other@example.com.json",
        "account": "other@example.com",
        "email": "other@example.com",
    }

    assert _sweep([_claude(), other], tmp_path) == 1
    assert "other@example.com" in sent[0][1]


# ── B8: recovery closes the loop and re-arms ───────────────────────────────


def test_recovery_sends_one_healthy_note_and_rearms(tmp_path: Path, sent: list) -> None:
    _sweep([_lapsed_claude()], tmp_path)
    sent.clear()

    later = NOW + timedelta(hours=2)
    healthy = _claude(last_refresh=_stamp(later - timedelta(minutes=1)))
    assert _sweep([healthy], tmp_path, now=later) == 1
    assert [user for user, _, _ in sent] == ["alice", "bob"]
    assert "healthy again" in sent[0][1]

    sent.clear()
    assert _sweep([healthy], tmp_path, now=later + timedelta(minutes=15)) == 0
    assert sent == []

    # Re-armed: the next lapse is news again.
    assert _sweep([_lapsed_claude()], tmp_path, now=later + timedelta(days=30)) == 1
    assert "has lapsed" in sent[-1][1]


def test_a_login_that_vanishes_is_dropped_silently(tmp_path: Path, sent: list) -> None:
    _sweep([_lapsed_claude()], tmp_path)
    sent.clear()

    assert _sweep([], tmp_path, now=NOW + timedelta(minutes=15)) == 0
    assert sent == []
    state = json.loads((tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME).read_text())
    assert state == {}


def test_corrupt_state_reads_as_empty(tmp_path: Path, sent: list) -> None:
    (tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME).write_text("{not json")

    assert _sweep([_lapsed_claude()], tmp_path) == 1


# ── B11: nobody to tell ────────────────────────────────────────────────────


def test_no_admins_logs_and_does_not_crash(
    tmp_path: Path, sent: list, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=lh.__name__)

    _sweep([_lapsed_claude()], tmp_path, admins=())

    assert sent == []
    assert any("no enabled human admin" in r.getMessage() for r in caplog.records)


# ── B9 / B10: the pass and its management-key latch ────────────────────────


class _Client:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls = 0

    async def list_auth_files(self) -> list[dict[str, Any]]:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _settings(tmp_path: Path, *, key: str = "secret-1", minutes: int = 15) -> SimpleNamespace:
    return SimpleNamespace(
        cliproxy_login_check_minutes=minutes,
        cliproxy_management_key=key,
        data_dir=str(tmp_path),
    )


def _pass(watch: lh.CLIProxyLoginWatch, settings: SimpleNamespace, client: _Client | None) -> int:
    import asyncio

    factory_calls: list[Any] = []

    def _factory(value: Any) -> _Client | None:
        factory_calls.append(value)
        return client

    result = asyncio.run(
        watch.run_pass(
            settings,
            client_factory=_factory,
            admin_ids_getter=lambda: ["alice"],
            now=NOW,
        )
    )
    return result


def test_pass_notifies_from_the_fetched_listing(tmp_path: Path, sent: list) -> None:
    watch = lh.CLIProxyLoginWatch()
    client = _Client([_lapsed_claude()])

    assert _pass(watch, _settings(tmp_path), client) == 1
    assert sent[0][0] == "alice"


def test_bad_management_key_stops_calls_until_the_key_changes(
    tmp_path: Path, sent: list
) -> None:
    # The proxy bans the IP after 5 bad keys; one strike must be the last
    # until an operator fixes the key.
    watch = lh.CLIProxyLoginWatch()
    client = _Client(CLIProxyAuthError("rejected"))

    for _ in range(6):
        _pass(watch, _settings(tmp_path), client)
    assert client.calls == 1

    client.result = [_lapsed_claude()]
    assert _pass(watch, _settings(tmp_path, key="secret-2"), client) == 1
    assert client.calls == 2


def test_unreachable_proxy_neither_notifies_nor_latches(tmp_path: Path, sent: list) -> None:
    watch = lh.CLIProxyLoginWatch()
    client = _Client(CLIProxyUnreachable("connection refused"))

    assert _pass(watch, _settings(tmp_path), client) == 0
    assert _pass(watch, _settings(tmp_path), client) == 0
    assert client.calls == 2
    assert sent == []

    client.result = [_lapsed_claude()]
    assert _pass(watch, _settings(tmp_path), client) == 1


def test_zero_minutes_disables_the_pass(tmp_path: Path, sent: list) -> None:
    watch = lh.CLIProxyLoginWatch()
    client = _Client([_lapsed_claude()])

    assert _pass(watch, _settings(tmp_path, minutes=0), client) == 0
    assert client.calls == 0
    assert sent == []


def test_unconfigured_management_makes_no_call(tmp_path: Path, sent: list) -> None:
    watch = lh.CLIProxyLoginWatch()

    assert _pass(watch, _settings(tmp_path), None) == 0
    assert sent == []


# ── the shared classifier's timestamp reading ──────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-10-19T06:50:45.918943581+08:00", datetime(2026, 10, 18, 22, 50, 45, 918943, tzinfo=timezone.utc)),
        ("2026-10-18T22:50:45Z", datetime(2026, 10, 18, 22, 50, 45, tzinfo=timezone.utc)),
        ("2026-10-18T22:50:45", datetime(2026, 10, 18, 22, 50, 45, tzinfo=timezone.utc)),
        ("", None),
        (None, None),
        ("not a time", None),
    ],
)
def test_proxy_timestamps_parse_to_utc(raw: Any, expected: datetime | None) -> None:
    assert lh.parse_proxy_timestamp(raw) == expected


# ── review follow-ups: the restart blind spot, no-admin passes, details ────


def _seed_state(tmp_path: Path, phase: int) -> None:
    key = f"claude:{CLAUDE_ACCOUNT}"
    (tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME).write_text(json.dumps({key: phase}))


def test_proxy_restart_mid_warning_is_not_announced_as_recovery(
    tmp_path: Path, sent: list
) -> None:
    # The proxy zeroes last_refresh when it loads auth files at boot; a login
    # still failing its refresh then lists `active` with no last_refresh.
    _seed_state(tmp_path, lh.REFRESH_FAILING)
    restarted = _claude()
    del restarted["last_refresh"]

    assert _sweep([restarted], tmp_path) == 0
    assert sent == []
    state = json.loads((tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME).read_text())
    assert state == {f"claude:{CLAUDE_ACCOUNT}": lh.REFRESH_FAILING}

    # Evidence arrives (a refresh succeeds): now it is news.
    recovered = _claude(last_refresh=_stamp(NOW - timedelta(minutes=2)))
    assert _sweep([recovered], tmp_path, now=NOW + timedelta(minutes=15)) == 1
    assert "healthy again" in sent[0][1]


def test_proxy_restart_with_an_unexplained_error_holds_a_lapse(
    tmp_path: Path, sent: list
) -> None:
    # At boot the proxy reconciles an expired token to `error` before the
    # failed refresh writes a reason.
    _seed_state(tmp_path, lh.LAPSED)
    booting = _claude(status="error", status_message="", unavailable=True)
    del booting["last_refresh"]

    assert _sweep([booting], tmp_path) == 0
    assert sent == []


def test_fresh_login_without_a_refresh_yet_clears_a_lapse(tmp_path: Path, sent: list) -> None:
    # A new login lists `active` with no last_refresh until its first refresh;
    # the error status clearing is itself the evidence a lapse is over.
    _seed_state(tmp_path, lh.LAPSED)
    fresh = _claude()
    del fresh["last_refresh"]

    assert _sweep([fresh], tmp_path) == 1
    assert "healthy again" in sent[0][1]


def test_no_admin_pass_does_not_use_up_the_alert(tmp_path: Path, sent: list) -> None:
    assert _sweep([_lapsed_claude()], tmp_path, admins=()) == 0
    assert sent == []

    # An admin enabled mid-outage still hears about it.
    assert _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(minutes=15)) == 1
    assert "has lapsed" in sent[0][1]


def test_timing_lapse_does_not_quote_an_unrelated_cooldown(tmp_path: Path, sent: list) -> None:
    dead = _claude(
        status="error",
        status_message="quota exhausted",
        unavailable=True,
        last_refresh=_stamp(NOW - timedelta(hours=9)),
    )

    _sweep([dead], tmp_path)

    assert "quota exhausted" not in sent[0][1]
    assert "access token expired" in sent[0][1]


def test_admin_lookup_runs_off_the_event_loop(tmp_path: Path, sent: list) -> None:
    import asyncio
    import threading

    seen: list[bool] = []

    def _admins() -> list[str]:
        seen.append(threading.current_thread() is threading.main_thread())
        return ["alice"]

    asyncio.run(
        lh.CLIProxyLoginWatch().run_pass(
            _settings(tmp_path),
            client_factory=lambda _s: _Client([_lapsed_claude()]),
            admin_ids_getter=_admins,
            now=NOW,
        )
    )

    assert seen == [False]


@pytest.mark.parametrize(
    "raw, micros",
    [
        ("2026-10-19T06:50:45.5+08:00", 500000),
        ("2026-10-19T06:50:45.123+08:00", 123000),
    ],
)
def test_short_fraction_stamps_parse(raw: str, micros: int) -> None:
    parsed = lh.parse_proxy_timestamp(raw)
    assert parsed is not None and parsed.microsecond == micros


# ── #514: the notes are owner alerts (in-app row + profile + push) ─────────
#
# These run the REAL dispatch: destinations repo, in-app store, the email
# channel and the FCM fan-out, faking only the wire (Graph sendMail, the
# token lookup, Firebase). Alice has an email destination in her default
# profile; Bob has none.


@pytest.fixture()
def routed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from unittest.mock import MagicMock

    from cryptography.fernet import Fernet

    import nymeria.config as config_mod
    import nymeria.core.notification_channels as nc
    import nymeria.core.notification_destinations as nd
    import nymeria.core.notifications as notifications_mod
    from nymeria.core.notification_destinations import NotificationDestinationsRepo

    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    nd.reset_destinations_repo_for_tests()
    repo = NotificationDestinationsRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(nd, "_repo", repo)
    store = notifications_mod.NotificationStore(tmp_path)
    monkeypatch.setattr(notifications_mod, "_notification_store", store)
    settings = SimpleNamespace(
        data_dir=tmp_path,
        fcm_enabled=False,
        telegram_bot_token=None,
        telegram_default_chat_id=None,
        discord_webhook_url=None,
        slack_webhook_url=None,
        teams_team_id=None,
        teams_channel_id=None,
        teams_account_id=None,
    )
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

    mails: list[dict[str, Any]] = []

    def _send(method, url, headers=None, json=None, timeout=None):
        if url.endswith("/me/sendMail"):
            mails.append(json["message"])
        return MagicMock(status_code=202)

    monkeypatch.setattr(nc, "_send_with_egress_policy", _send)
    monkeypatch.setattr(
        "nymeria.tools.outlook_email.get_access_token",
        lambda user_id, account_id=None, *, thread_id=None: "tok",
    )
    pushes: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "nymeria.core.fcm.send_to_all_devices", lambda **kw: pushes.append(kw)
    )

    repo.create_destination(
        user_id="alice", name="mail", type="email_outlook",
        config={"to": "alice@example.com", "subject_prefix": "[Nymeria]"},
    )
    repo.create_profile(user_id="alice", name="default", destination_names=["mail"])
    return SimpleNamespace(
        repo=repo, store=store, settings=settings, mails=mails, pushes=pushes
    )


def _rows(routed: SimpleNamespace, user: str) -> list[str]:
    return [row.summary for row in routed.store.get_all(user)]


def test_lapse_reaches_the_admins_email_and_in_app_once_per_rise(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    assert _sweep([_lapsed_claude()], tmp_path) == 1

    assert len(routed.mails) == 1
    mail = routed.mails[0]
    assert mail["toRecipients"] == [{"emailAddress": {"address": "alice@example.com"}}]
    assert mail["subject"].startswith("[Nymeria] [LOGIN LAPSED] CLIProxy claude login")
    assert "has lapsed" in mail["body"]["content"]
    assert "/provider cliproxy claude" in mail["body"]["content"]
    # One in-app row per admin; Bob (no destinations) still gets his.
    assert len(_rows(routed, "alice")) == 1
    assert _rows(routed, "alice")[0].startswith("[LOGIN LAPSED] ")
    assert len(_rows(routed, "bob")) == 1

    # Later passes and a restart (state re-read from disk): nothing more.
    _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(minutes=15))
    _sweep([_lapsed_claude()], tmp_path, now=NOW + timedelta(hours=6))
    assert len(routed.mails) == 1
    assert len(_rows(routed, "alice")) == 1
    assert len(_rows(routed, "bob")) == 1


def test_recovery_reaches_the_admins_email_and_in_app_once(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    _sweep([_lapsed_claude()], tmp_path)
    later = NOW + timedelta(hours=2)
    healthy = _claude(last_refresh=_stamp(later - timedelta(minutes=1)))

    assert _sweep([healthy], tmp_path, now=later) == 1
    _sweep([healthy], tmp_path, now=later + timedelta(minutes=15))

    assert len(routed.mails) == 2
    assert routed.mails[1]["subject"].startswith("[Nymeria] [LOGIN RECOVERED] ")
    assert "healthy again" in routed.mails[1]["body"]["content"]
    assert len(_rows(routed, "alice")) == 2
    bob = _rows(routed, "bob")
    assert len(bob) == 2
    assert sum("healthy again" in row for row in bob) == 1


def test_no_admin_sends_nothing_anywhere_and_keeps_the_alert(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    assert _sweep([_lapsed_claude()], tmp_path, admins=()) == 0

    assert routed.mails == []
    assert routed.pushes == []
    assert _rows(routed, "alice") == []
    state_path = tmp_path / lh.LOGIN_HEALTH_STATE_FILENAME
    assert not state_path.exists() or json.loads(state_path.read_text()) == {}


def test_admin_with_push_enabled_still_gets_exactly_one_push(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    # Before #514 the watch pushed to every registered device of each admin
    # whenever FCM was enabled, with no destination needed. FCM never
    # auto-seeds a destination, so the owner-alert route alone would drop it.
    routed.settings.fcm_enabled = True

    _sweep([_lapsed_claude()], tmp_path, admins=("alice",))

    assert len(routed.pushes) == 1
    push = routed.pushes[0]
    assert push["user_id"] == "alice"
    assert push["text"].startswith("[LOGIN LAPSED] ")
    assert len(routed.mails) == 1
    assert len(_rows(routed, "alice")) == 1


def test_admin_whose_profile_already_pushes_gets_no_second_push(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    routed.settings.fcm_enabled = True
    routed.repo.create_destination(user_id="alice", name="phone", type="fcm", config={})
    profile = routed.repo.get_profile_by_name(user_id="alice", name="default")
    routed.repo.update_profile(
        user_id="alice", profile_id=profile.id, destination_names=["mail", "phone"]
    )

    _sweep([_lapsed_claude()], tmp_path, admins=("alice",))

    assert len(routed.pushes) == 1
    assert routed.pushes[0]["user_id"] == "alice"
    assert len(_rows(routed, "alice")) == 1


def test_admin_with_push_disabled_gets_no_push(
    tmp_path: Path, routed: SimpleNamespace
) -> None:
    # fcm_enabled is the one switch for the watch's push, as it was before.
    assert routed.settings.fcm_enabled is False

    _sweep([_lapsed_claude()], tmp_path, admins=("alice",))

    assert routed.pushes == []
    assert len(routed.mails) == 1
    assert len(_rows(routed, "alice")) == 1


def test_a_profile_push_pinned_to_one_device_does_not_silence_the_others(
    tmp_path: Path, routed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A hand-added fcm destination may pin ONE device. Counting that as "the
    # push already went out" would leave the admin's other devices silent,
    # which the pre-#514 broadcast never did.
    routed.settings.fcm_enabled = True
    pinned: list[str] = []
    monkeypatch.setattr(
        "nymeria.core.fcm.send_push",
        lambda token, text, **kw: pinned.append(token) or True,
    )
    routed.repo.create_destination(
        user_id="alice", name="phone", type="fcm", config={},
        secret_fields={"device_token": "device-1"},
    )
    profile = routed.repo.get_profile_by_name(user_id="alice", name="default")
    routed.repo.update_profile(
        user_id="alice", profile_id=profile.id, destination_names=["mail", "phone"]
    )

    _sweep([_lapsed_claude()], tmp_path, admins=("alice",))

    assert pinned == ["device-1"]
    assert len(routed.pushes) == 1 and routed.pushes[0]["user_id"] == "alice"
    assert len(_rows(routed, "alice")) == 1


def test_a_broken_destinations_store_still_leaves_the_row_and_the_push(
    tmp_path: Path, routed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The old path wrote the in-app row before anything else could fail. A
    # fault in the profile machinery must not turn an outage alert into
    # nothing at all.
    import nymeria.core.notification_channels as nc

    routed.settings.fcm_enabled = True

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("destinations store unreadable")

    monkeypatch.setattr(nc, "ensure_seeded_destinations", _boom)

    assert _sweep([_lapsed_claude()], tmp_path, admins=("alice",)) == 1

    assert routed.mails == []
    rows = _rows(routed, "alice")
    assert len(rows) == 1 and rows[0].startswith("[LOGIN LAPSED] ")
    assert len(routed.pushes) == 1
