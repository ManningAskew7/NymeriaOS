"""Tests for the unified notification dispatch module."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import nymeria.core.notification_channels as nc
import nymeria.core.notification_destinations as nd
from nymeria.core.notification_channels import SendResult, _BaseChannel
from nymeria.core.notification_destinations import NotificationDestinationsRepo
from nymeria.core.notification_dispatch import (
    create_autonomous_notification,
    create_in_app_notification,
    get_in_app_notification_level,
    send_external_notifications,
    send_telegram_default,
    should_notify_autonomous,
    thread_has_telegram_route,
)


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_thread_config_manager(level: str = "notify_only"):
    tc = SimpleNamespace(in_app_notification_level=level)
    mgr = MagicMock()
    mgr.get_config.return_value = tc
    return mgr


def _settings(**overrides):
    defaults = {
        "telegram_bot_token": None,
        "telegram_default_chat_id": None,
        "discord_webhook_url": None,
        "slack_webhook_url": None,
        "teams_team_id": None,
        "teams_channel_id": None,
        "teams_account_id": None,
        "fcm_enabled": False,
        "data_dir": "/tmp/test-data",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# ── get_in_app_notification_level ────────────────────────────────────────────


def test_notification_level_returns_default_for_empty_thread_id():
    assert get_in_app_notification_level("", MagicMock()) == "notify_only"


def test_notification_level_returns_default_when_no_config():
    mgr = MagicMock()
    mgr.get_config.return_value = None
    assert get_in_app_notification_level("thread-1", mgr) == "notify_only"


def test_notification_level_reads_thread_config():
    mgr = _make_thread_config_manager("all_autonomous")
    assert get_in_app_notification_level("thread-1", mgr) == "all_autonomous"


def test_notification_level_returns_default_on_exception():
    mgr = MagicMock()
    mgr.get_config.side_effect = RuntimeError("db error")
    assert get_in_app_notification_level("thread-1", mgr) == "notify_only"


def test_notification_level_coerces_none_to_default():
    tc = SimpleNamespace(in_app_notification_level=None)
    mgr = MagicMock()
    mgr.get_config.return_value = tc
    assert get_in_app_notification_level("thread-1", mgr) == "notify_only"


def test_notification_level_coerces_empty_string_to_default():
    tc = SimpleNamespace(in_app_notification_level="")
    mgr = MagicMock()
    mgr.get_config.return_value = tc
    assert get_in_app_notification_level("thread-1", mgr) == "notify_only"


def test_notification_level_off():
    mgr = _make_thread_config_manager("off")
    assert get_in_app_notification_level("thread-1", mgr) == "off"


# ── should_notify_autonomous ─────────────────────────────────────────────────


def test_should_notify_true_for_all_autonomous():
    mgr = _make_thread_config_manager("all_autonomous")
    assert should_notify_autonomous("thread-1", mgr) is True


def test_should_notify_false_for_notify_only():
    mgr = _make_thread_config_manager("notify_only")
    assert should_notify_autonomous("thread-1", mgr) is False


def test_should_notify_false_for_off():
    mgr = _make_thread_config_manager("off")
    assert should_notify_autonomous("thread-1", mgr) is False


def test_should_notify_false_for_empty_thread():
    assert should_notify_autonomous("", MagicMock()) is False


# ── Platform senders — unconfigured returns None ─────────────────────────────


def test_telegram_default_returns_none_when_unconfigured():
    assert send_telegram_default("hi", _settings()) is None


def test_telegram_default_returns_none_without_chat_id():
    assert send_telegram_default("hi", _settings(telegram_bot_token="tok")) is None


# ── thread_has_telegram_route ────────────────────────────────────────────────


def test_telegram_route_empty_thread():
    assert thread_has_telegram_route("") is False


def test_telegram_route_telegram_prefix():
    assert thread_has_telegram_route("telegram_123") is True


def test_telegram_route_non_telegram_without_agent():
    fake_agent_mod = SimpleNamespace(get_current_agent=lambda: None)
    with patch.dict(sys.modules, {"nymeria.core.agent": fake_agent_mod}):
        assert thread_has_telegram_route("desktop-abc") is False


# ── create_in_app_notification ───────────────────────────────────────────────


def test_create_in_app_skips_when_off():
    result = create_in_app_notification("msg", "user-1", "thread-1", in_app_level="off")
    assert result is not None
    assert "Skipped" in result


def test_create_in_app_creates_notification():
    fake_notification = SimpleNamespace(id="notif-1")
    fake_notifications_mod = SimpleNamespace(create_notification=lambda **kw: fake_notification)
    fake_event_bus_mod = SimpleNamespace(publish_autonomous_event=lambda **kw: None)
    with patch.dict(sys.modules, {
        "nymeria.core.notifications": fake_notifications_mod,
        "nymeria.core.event_bus": fake_event_bus_mod,
    }):
        result = create_in_app_notification("hello world", "user-1", "thread-1")
        assert result is not None
        assert "Sent to Desktop" in result
        assert "notif-1" in result


# ── create_autonomous_notification ───────────────────────────────────────────


def test_autonomous_notification_skips_when_not_all_autonomous():
    mgr = _make_thread_config_manager("notify_only")
    calls = []
    fake_notifications_mod = SimpleNamespace(create_notification=lambda **kw: calls.append(kw))
    with patch.dict(sys.modules, {"nymeria.core.notifications": fake_notifications_mod}):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            summary="done",
            settings=_settings(),
            thread_config_manager=mgr,
        )
    assert len(calls) == 0


def test_autonomous_notification_creates_when_all_autonomous():
    mgr = _make_thread_config_manager("all_autonomous")
    calls = []
    fake_notifications_mod = SimpleNamespace(
        create_notification=lambda **kw: (calls.append(kw), SimpleNamespace(id="n1"))[-1],
    )
    with patch.dict(sys.modules, {"nymeria.core.notifications": fake_notifications_mod}):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            summary="Task completed successfully",
            settings=_settings(),
            thread_config_manager=mgr,
        )
    assert len(calls) == 1
    assert calls[0]["user_id"] == "user-1"
    assert calls[0]["thread_id"] == "thread-1"


def test_autonomous_notification_sends_fcm_when_enabled():
    mgr = _make_thread_config_manager("all_autonomous")
    fcm_calls = []
    fake_notifications_mod = SimpleNamespace(
        create_notification=lambda **kw: SimpleNamespace(id="n1"),
    )
    fake_fcm_mod = SimpleNamespace(
        send_to_all_devices=lambda **kw: fcm_calls.append(kw),
    )
    with patch.dict(sys.modules, {
        "nymeria.core.notifications": fake_notifications_mod,
        "nymeria.core.fcm": fake_fcm_mod,
    }):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            summary="FCM test",
            settings=_settings(fcm_enabled=True),
            thread_config_manager=mgr,
        )
    assert len(fcm_calls) == 1
    assert fcm_calls[0]["user_id"] == "user-1"


def test_autonomous_notification_skips_fcm_when_disabled():
    mgr = _make_thread_config_manager("all_autonomous")
    fcm_calls = []
    fake_notifications_mod = SimpleNamespace(
        create_notification=lambda **kw: SimpleNamespace(id="n1"),
    )
    fake_fcm_mod = SimpleNamespace(
        send_to_all_devices=lambda **kw: fcm_calls.append(kw),
    )
    with patch.dict(sys.modules, {
        "nymeria.core.notifications": fake_notifications_mod,
        "nymeria.core.fcm": fake_fcm_mod,
    }):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            summary="no FCM",
            settings=_settings(fcm_enabled=False),
            thread_config_manager=mgr,
        )
    assert len(fcm_calls) == 0


def test_autonomous_notification_skips_fcm_for_empty_summary():
    mgr = _make_thread_config_manager("all_autonomous")
    fcm_calls = []
    fake_notifications_mod = SimpleNamespace(
        create_notification=lambda **kw: SimpleNamespace(id="n1"),
    )
    fake_fcm_mod = SimpleNamespace(
        send_to_all_devices=lambda **kw: fcm_calls.append(kw),
    )
    with patch.dict(sys.modules, {
        "nymeria.core.notifications": fake_notifications_mod,
        "nymeria.core.fcm": fake_fcm_mod,
    }):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            summary="",
            settings=_settings(fcm_enabled=True),
            thread_config_manager=mgr,
        )
    assert len(fcm_calls) == 0


def test_autonomous_notification_with_task_id():
    mgr = _make_thread_config_manager("all_autonomous")
    calls = []
    fake_notifications_mod = SimpleNamespace(
        create_notification=lambda **kw: (calls.append(kw), SimpleNamespace(id="n1"))[-1],
    )
    with patch.dict(sys.modules, {"nymeria.core.notifications": fake_notifications_mod}):
        create_autonomous_notification(
            user_id="user-1",
            thread_id="thread-1",
            task_id="todo-42",
            summary="done",
            settings=_settings(),
            thread_config_manager=mgr,
        )
    assert calls[0]["task_id"] == "todo-42"


# ── send_external_notifications (channel-registry profile dispatch) ──────────
#
# send_external_notifications routes the watchdog sweep's external delivery
# through the user's "default" notification profile (the same channel registry
# the notify tool uses), instead of the old per-platform env senders.


class _FakeOKChannel(_BaseChannel):
    name = "faketest"

    def send(self, message, destination, ctx, repo):
        return SendResult.success("ok")


class _FakeBoomChannel(_BaseChannel):
    name = "faketest"

    def send(self, message, destination, ctx, repo):
        raise RuntimeError("channel boom")


def _tmp_repo(tmp_path: Path, monkeypatch) -> NotificationDestinationsRepo:
    nd.reset_destinations_repo_for_tests()
    repo = NotificationDestinationsRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(nd, "_repo", repo)
    return repo


def test_external_notifications_dispatches_via_default_profile(tmp_path, monkeypatch):
    repo = _tmp_repo(tmp_path, monkeypatch)
    monkeypatch.setitem(nc._REGISTRY, "faketest", _FakeOKChannel())
    repo.create_destination(user_id="u1", name="fake-dest", type="faketest")
    repo.create_profile(user_id="u1", name="default", destination_names=["fake-dest"])

    results = send_external_notifications("hello", _settings(), user_id="u1")
    assert results == ["fake-dest"]


def test_external_notifications_empty_when_no_profile(tmp_path, monkeypatch):
    # No env config => auto-seed creates nothing and no "default" profile exists,
    # so dispatch delivers to nothing.
    _tmp_repo(tmp_path, monkeypatch)
    results = send_external_notifications("hello", _settings(), user_id="u1")
    assert results == []


def test_external_notifications_isolates_channel_exception(tmp_path, monkeypatch):
    # A channel that raises is caught per-destination inside dispatch_to_profile;
    # the function returns an empty success list and never propagates.
    repo = _tmp_repo(tmp_path, monkeypatch)
    monkeypatch.setitem(nc._REGISTRY, "faketest", _FakeBoomChannel())
    repo.create_destination(user_id="u1", name="fake-dest", type="faketest")
    repo.create_profile(user_id="u1", name="default", destination_names=["fake-dest"])

    results = send_external_notifications("hello", _settings(), user_id="u1")
    assert results == []


# ── Callers use the shared module (regression / delegation checks) ───────────


def test_ticker_should_notify_delegates_to_shared_helper(monkeypatch):
    """Verify the Ticker's _should_create_autonomous_notification calls the
    shared helper rather than a local copy of the logic."""
    import nymeria.core.ticker as ticker_mod

    calls = []
    monkeypatch.setattr(
        ticker_mod,
        "should_notify_autonomous",
        lambda tid, tcm: (calls.append((tid, tcm)), True)[-1],
    )

    # After AGENT-019, the ticker holds the thread_config_manager directly
    # (DI), no longer reaches through ``self.agent``.
    fake_thread_config_manager = MagicMock()
    ticker = ticker_mod.Ticker.__new__(ticker_mod.Ticker)
    ticker.thread_config_manager = fake_thread_config_manager

    result = ticker._should_create_autonomous_notification("thread-x")
    assert result is True
    assert calls[0][0] == "thread-x"
    assert calls[0][1] is fake_thread_config_manager


def test_notify_tool_routes_through_dispatch():
    """The tool module dispatches through ``send_via_profile`` and
    ``get_in_app_notification_level`` from the dispatch module rather than
    calling per-platform helpers directly.
    """
    tool_mod = sys.modules["nymeria.tools.notify"]
    import nymeria.core.notification_dispatch as dispatch_mod

    assert tool_mod.send_via_profile is dispatch_mod.send_via_profile
    assert tool_mod.get_in_app_notification_level is dispatch_mod.get_in_app_notification_level


# ── #522: harness alerts go to the profile the user chose as their default ──


class _RecordingChannel(_BaseChannel):
    name = "faketest"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, message, destination, ctx, repo):
        self.sent.append((destination.name, message))
        return SendResult.success("ok")


def _two_profiles(tmp_path, monkeypatch) -> _RecordingChannel:
    """User u1 has a built-in ``default`` profile and their own ``work`` one."""
    repo = _tmp_repo(tmp_path, monkeypatch)
    channel = _RecordingChannel()
    monkeypatch.setitem(nc._REGISTRY, "faketest", channel)
    repo.create_destination(user_id="u1", name="old-dest", type="faketest")
    repo.create_destination(user_id="u1", name="work-dest", type="faketest")
    repo.create_profile(user_id="u1", name="default", destination_names=["old-dest"])
    repo.create_profile(user_id="u1", name="work", destination_names=["work-dest"])
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.create_in_app_notification",
        lambda *a, **kw: None,
    )
    return channel


def _choose_default_profile(tmp_path, name: str) -> None:
    from nymeria.core.user_profile import UserProfileManager

    with UserProfileManager(tmp_path).atomic_update("u1") as profile:
        profile.set_notification_preference("default_profile", name)


def test_an_owner_alert_goes_to_the_users_chosen_default_profile(tmp_path, monkeypatch):
    from nymeria.core.notification_dispatch import send_owner_alert

    channel = _two_profiles(tmp_path, monkeypatch)
    _choose_default_profile(tmp_path, "work")

    send_owner_alert(
        "[TAG] verdict.", _settings(data_dir=tmp_path), user_id="u1", thread_id="t1"
    )

    assert channel.sent == [("work-dest", "[TAG] verdict.")]


def test_an_owner_alert_uses_the_built_in_default_without_a_choice(tmp_path, monkeypatch):
    from nymeria.core.notification_dispatch import send_owner_alert

    channel = _two_profiles(tmp_path, monkeypatch)

    send_owner_alert(
        "[TAG] verdict.", _settings(data_dir=tmp_path), user_id="u1", thread_id="t1"
    )

    assert channel.sent == [("old-dest", "[TAG] verdict.")]


def test_a_deleted_chosen_profile_does_not_swallow_the_alert(tmp_path, monkeypatch):
    from nymeria.core.notification_dispatch import send_owner_alert

    channel = _two_profiles(tmp_path, monkeypatch)
    _choose_default_profile(tmp_path, "gone")

    send_owner_alert(
        "[TAG] verdict.", _settings(data_dir=tmp_path), user_id="u1", thread_id="t1"
    )

    assert channel.sent == [("old-dest", "[TAG] verdict.")]


def test_an_unreadable_profile_store_still_delivers_the_alert(tmp_path, monkeypatch):
    from nymeria.core import user_profile
    from nymeria.core.notification_dispatch import send_owner_alert

    channel = _two_profiles(tmp_path, monkeypatch)
    _choose_default_profile(tmp_path, "work")

    def boom(self, user_id="default"):
        raise OSError("profile store unreadable")

    monkeypatch.setattr(user_profile.UserProfileManager, "get_profile", boom)

    send_owner_alert(
        "[TAG] verdict.", _settings(data_dir=tmp_path), user_id="u1", thread_id="t1"
    )

    assert channel.sent == [("old-dest", "[TAG] verdict.")]


def test_external_notifications_follow_the_users_chosen_default_profile(
    tmp_path, monkeypatch
):
    # The watchdog sweep's external delivery had the same gap.
    channel = _two_profiles(tmp_path, monkeypatch)
    _choose_default_profile(tmp_path, "work")

    delivered = send_external_notifications(
        "stale todo", _settings(data_dir=tmp_path), user_id="u1"
    )

    assert delivered == ["work-dest"]
    assert channel.sent == [("work-dest", "stale todo")]


# ── #406: one summary cap, and the owner alert's in-app row ─────────────────


def test_owner_alert_row_and_live_event_are_the_message_cut_at_the_cap(
    tmp_path, monkeypatch
):
    """A user with no external destinations sees only the in-app row: it is
    the message's first NOTIFICATION_SUMMARY_MAX_CHARS characters, stored and
    published alike (cap semantics unchanged, now via the one constant)."""
    import nymeria.core.event_bus as event_bus_mod
    import nymeria.core.notifications as notifications_mod
    from nymeria.core.notification_dispatch import send_owner_alert
    from nymeria.core.notifications import (
        NOTIFICATION_SUMMARY_MAX_CHARS,
        NotificationStore,
    )

    _tmp_repo(tmp_path, monkeypatch)  # no destinations, no profiles
    store = NotificationStore(tmp_path)
    monkeypatch.setattr(notifications_mod, "_notification_store", store)
    events: list[dict] = []
    monkeypatch.setattr(
        event_bus_mod, "publish_autonomous_event", lambda **kw: events.append(kw)
    )
    message = "[TEST ALERT] Fix it with /triggers. " + "detail " * 60 + "END"
    assert len(message) > NOTIFICATION_SUMMARY_MAX_CHARS + 50

    send_owner_alert(
        message, _settings(data_dir=tmp_path), user_id="u1", thread_id="t1", task_id="k1"
    )

    rows = store.get_all("u1")
    assert [row.summary for row in rows] == [message[:NOTIFICATION_SUMMARY_MAX_CHARS]]
    assert rows[0].thread_id == "t1" and rows[0].task_id == "k1"
    assert [e["data"]["summary"] for e in events if e["event_type"] == "notification"] == [
        message[:NOTIFICATION_SUMMARY_MAX_CHARS]
    ]
    # The cap itself did not move: a code rollback on the same data dir must
    # still validate every stored row (old code pinned max_length=200).
    assert NOTIFICATION_SUMMARY_MAX_CHARS == 200


def test_the_store_model_enforces_the_same_cap():
    from pydantic import ValidationError

    from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS, Notification

    at_cap = "x" * NOTIFICATION_SUMMARY_MAX_CHARS
    assert Notification(user_id="u1", summary=at_cap).summary == at_cap
    with pytest.raises(ValidationError):
        Notification(user_id="u1", summary=at_cap + "x")


def test_alert_subject_clips_only_what_is_too_long():
    from nymeria.core.notifications import (
        ALERT_SUBJECT_MAX_CHARS,
        alert_subject,
        clip_alert_subject,
    )

    fits = "n" * ALERT_SUBJECT_MAX_CHARS
    assert alert_subject(fits, label="Full name") == (fits, "")
    over = "n" * (ALERT_SUBJECT_MAX_CHARS - 5) + " tail end"
    lead, tail = alert_subject(over, label="Full name")
    assert len(lead) == ALERT_SUBJECT_MAX_CHARS and lead.endswith("...")
    assert over.startswith(lead[:-3])
    assert tail == f' Full name: "{over}".'  # nothing lost externally
    assert clip_alert_subject(None) == "" and clip_alert_subject("") == ""


def test_a_subject_that_only_lost_whitespace_is_not_repeated():
    """The lead is one line, but collapsing whitespace is not a clip: no
    full-name tail for it, even when the raw text is past the limit."""
    from nymeria.core.notifications import ALERT_SUBJECT_MAX_CHARS, alert_subject

    assert alert_subject("Mail\nsweep", label="Full name") == ("Mail sweep", "")
    assert alert_subject("  Mail \t sweep ", label="Full name") == ("Mail sweep", "")
    spaced = "n" * 20 + " " * 30 + "n" * 10
    assert len(spaced) > ALERT_SUBJECT_MAX_CHARS
    assert alert_subject(spaced, label="Full name") == ("n" * 20 + " " + "n" * 10, "")


@pytest.mark.parametrize(
    ("cluster", "kept"),
    [
        ("e\u0301", 36),  # base + combining acute: never keep a bare "e"
        ("\u2764\ufe0f", 36),  # emoji + variation selector (an M* mark)
        ("\U0001F469\u200d\U0001F4BB", 35),  # ZWJ sequence: no joiner before "..."
    ],
    ids=["combining-mark", "variation-selector", "zwj-sequence"],
)
def test_the_subject_clip_never_splits_a_character_cluster(cluster, kept):
    """The cut backs off to the start of a cluster it would split, so the
    lead never shows a stripped accent or a dangling joiner; the tail still
    carries the whole subject."""
    from nymeria.core.notifications import alert_subject

    name = "x" * kept + cluster + " and the rest of a long trigger name"
    lead, tail = alert_subject(name, label="Full name")
    assert lead == "x" * kept + "..."
    assert tail == f' Full name: "{name}".'


def test_a_cluster_wholly_before_the_cut_is_kept():
    from nymeria.core.notifications import clip_alert_subject

    name = "x" * 30 + "e\u0301" + "y" * 20
    assert clip_alert_subject(name) == "x" * 30 + "e\u0301" + "y" * 5 + "..."


# ── The instance label on owner alerts ───────────────────────────────────────
#
# An operator running several instances against one notification destination
# cannot otherwise tell which one is alerting (a 2026-11-23 trigger alert was
# chased on the wrong box). The label is appended once, by the one dispatch
# seam every owner alert passes through, and only when one is configured.


@pytest.mark.parametrize(
    "label", [None, "", "   "], ids=["unset", "empty", "whitespace"]
)
def test_owner_alert_text_is_unchanged_without_an_instance_label(monkeypatch, label):
    from nymeria.core.notification_dispatch import send_owner_alert

    calls: list[dict] = []
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_via_profile",
        lambda **kw: calls.append(kw),
    )

    send_owner_alert(
        "[TAG] verdict.",
        _settings(harness_report_instance_label=label),
        user_id="owner",
        thread_id="t",
    )

    assert [c["message"] for c in calls] == ["[TAG] verdict."]


def test_owner_alert_text_ends_with_the_configured_instance_label(monkeypatch):
    from nymeria.core.notification_dispatch import send_owner_alert

    calls: list[dict] = []
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_via_profile",
        lambda **kw: calls.append(kw),
    )

    send_owner_alert(
        "[TAG] verdict.",
        _settings(harness_report_instance_label=" docker-work "),
        user_id="owner",
        thread_id="t",
    )

    assert [c["message"] for c in calls] == ["[TAG] verdict. Instance: docker-work."]


def test_a_settings_object_without_the_label_field_sends_plain_text(monkeypatch):
    """The test doubles across the suite are bare namespaces: no attribute
    means no label, never an AttributeError that costs the alert."""
    from nymeria.core.notification_dispatch import send_owner_alert

    calls: list[dict] = []
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_via_profile",
        lambda **kw: calls.append(kw),
    )

    send_owner_alert("[TAG] verdict.", _settings(), user_id="owner", thread_id="t")

    assert [c["message"] for c in calls] == ["[TAG] verdict."]


def test_the_in_app_fallback_row_carries_the_instance_label_too(monkeypatch):
    """When the profile machinery itself fails, the row written here is the
    only copy the operator gets, so it must say which instance as well."""
    from nymeria.core.notification_dispatch import send_owner_alert

    def boom(**kw):
        raise RuntimeError("destinations store unreadable")

    rows: list[tuple] = []
    monkeypatch.setattr("nymeria.core.notification_dispatch.send_via_profile", boom)
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.create_in_app_notification",
        lambda message, user_id, thread_id, task_id=None: rows.append(
            (message, user_id, thread_id, task_id)
        ),
    )

    send_owner_alert(
        "[TAG] verdict.",
        _settings(harness_report_instance_label="docker-work"),
        user_id="owner",
        thread_id="t",
        task_id="x",
    )

    assert rows == [("[TAG] verdict. Instance: docker-work.", "owner", "t", "x")]


def test_the_push_of_an_owner_alert_carries_the_instance_label(monkeypatch):
    """send_owner_alert_with_push: the phone reads the same text the profile
    destinations got."""
    import nymeria.core.fcm as fcm_module
    from nymeria.core.notification_dispatch import send_owner_alert_with_push

    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_via_profile", lambda **kw: None
    )
    pushed: list[str] = []
    monkeypatch.setattr(
        fcm_module, "send_to_all_devices", lambda **kw: pushed.append(kw["text"])
    )

    send_owner_alert_with_push(
        "[TAG] verdict.",
        _settings(harness_report_instance_label="docker-work", fcm_enabled=True),
        user_id="owner",
        thread_id="t",
    )

    assert pushed == ["[TAG] verdict. Instance: docker-work."]
