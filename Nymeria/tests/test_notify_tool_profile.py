"""Tests for the refactored ``notify`` tool: profile resolution, audit-log
behaviour (every call writes an in-app row regardless of channel), and
backward compatibility with the legacy ``platform`` arg.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet

import importlib

import nymeria.core.notification_destinations as nd
from nymeria.core.notification_destinations import NotificationDestinationsRepo
from nymeria.tools.notify import notify

# ``nymeria.tools.__init__.py`` re-exports ``notify`` (the StructuredTool)
# which shadows the module attribute, so a plain ``import ... as`` returns
# the tool, not the module. Resolve through importlib to get the module.
notify_mod = importlib.import_module("nymeria.tools.notify")


@pytest.fixture()
def fake_env(tmp_path: Path, monkeypatch):
    """Wire the destinations repo, notification store, and agent fakes onto
    a tmp data dir so the notify tool runs end-to-end without touching real
    user data.
    """
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())

    # Reset the destinations-repo singleton + point it at the tmp DB.
    nd.reset_destinations_repo_for_tests()
    repo = NotificationDestinationsRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(nd, "_repo", repo)

    # Settings: no env-config destinations so auto-seed creates nothing.
    settings = SimpleNamespace(
        data_dir=tmp_path,
        telegram_bot_token=None,
        telegram_default_chat_id=None,
        discord_webhook_url=None,
        slack_webhook_url=None,
        teams_team_id=None,
        teams_channel_id=None,
        teams_account_id=None,
        fcm_enabled=False,
    )
    monkeypatch.setattr(notify_mod, "get_settings", lambda: settings)
    # notification_dispatch.send_via_profile uses a function-local import for
    # get_settings, and the notify tool passes ``settings`` through explicitly,
    # so no module-level monkeypatch is needed there.

    # In-app store -> tmp dir.
    from nymeria.core.notifications import NotificationStore
    import nymeria.core.notifications as notifications_mod

    store = NotificationStore(tmp_path)
    notifications_mod._notification_store = store

    # Fake agent: thread config = no overrides; profile manager returns no
    # user-level default. The notify tool reaches both via get_current_agent.
    thread_config_manager = MagicMock()
    thread_config_manager.get_config.return_value = SimpleNamespace(
        in_app_notification_level="notify_only",
        notification_profile=None,
    )

    fake_profile = SimpleNamespace()
    fake_profile.get_notification_preferences = lambda: {"default_profile": "default"}
    profile_manager = MagicMock()
    profile_manager.get_profile.return_value = fake_profile

    agent = SimpleNamespace(
        thread_config_manager=thread_config_manager,
        profile_manager=profile_manager,
    )
    def fake_get_current_agent():
        return agent

    import nymeria.core.agent as agent_mod
    monkeypatch.setattr(agent_mod, "get_current_agent", fake_get_current_agent)
    # notification_dispatch also imports get_in_app_notification_level which
    # reads thread_config_manager directly; no patch needed because the agent
    # is wired above.

    return SimpleNamespace(
        repo=repo, store=store, settings=settings, agent=agent,
    )


def _invoke(message="hello", **kwargs):
    return notify.invoke(
        {"message": message, **kwargs},
        config={"configurable": {"user_id": "alice", "thread_id": "t1"}},
    )


# -- audit log -------------------------------------------------------------


def test_notify_with_no_profile_still_writes_in_app_row(fake_env):
    """The in-app feed is the audit log: even when no destinations exist,
    a row is created so the user sees something happened.
    """
    result = _invoke("nothing configured")
    assert "Logged" in result or "delivered" in result.lower()
    rows = fake_env.store.get_all("alice")
    assert len(rows) == 1
    assert rows[0].summary == "nothing configured"
    assert rows[0].delivered_to == []
    assert rows[0].profile == "default"


def test_notify_via_webhook_profile_logs_audit_with_destination(fake_env):
    fake_env.repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com/hook"},
    )
    fake_env.repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=200),
    ):
        result = _invoke("audit me")
    assert "delivered to hook" in result.lower() or "success" in result.lower()
    rows = fake_env.store.get_all("alice")
    assert len(rows) == 1
    row = rows[0]
    assert row.delivered_to == ["hook"]
    assert row.profile == "default"
    assert row.attempted == ["hook"]


def test_notify_records_partial_failure_in_audit_log(fake_env):
    fake_env.repo.create_destination(
        user_id="alice", name="ok", type="webhook",
        config={"url": "https://ok.example.com"},
    )
    fake_env.repo.create_destination(
        user_id="alice", name="bad", type="webhook",
        config={"url": "https://bad.example.com"},
    )
    fake_env.repo.create_profile(
        user_id="alice", name="default",
        destination_names=["ok", "bad"],
    )

    def fake_send(method, url, headers=None, json=None, timeout=None):
        if "bad" in url:
            return MagicMock(status_code=500, text="server error")
        return MagicMock(status_code=200)

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        _invoke("split outcome")

    rows = fake_env.store.get_all("alice")
    assert len(rows) == 1
    row = rows[0]
    assert row.delivered_to == ["ok"]
    assert "bad" in row.errors
    assert sorted(row.attempted) == ["bad", "ok"]


def test_notify_skips_audit_when_in_app_level_off(fake_env):
    """Per-thread setting in_app_notification_level=off suppresses the audit
    log row even though external destinations still fire.
    """
    fake_env.repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com/hook"},
    )
    fake_env.repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    fake_env.agent.thread_config_manager.get_config.return_value = SimpleNamespace(
        in_app_notification_level="off",
        notification_profile=None,
    )

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=200),
    ):
        _invoke("silent please")
    assert fake_env.store.get_all("alice") == []


# -- profile resolution ----------------------------------------------------


def test_notify_explicit_profile_overrides_default(fake_env):
    fake_env.repo.create_destination(
        user_id="alice", name="phone", type="webhook",
        config={"url": "https://phone.example.com"},
    )
    fake_env.repo.create_destination(
        user_id="alice", name="email", type="webhook",
        config={"url": "https://email.example.com"},
    )
    fake_env.repo.create_profile(
        user_id="alice", name="default", destination_names=["phone"],
    )
    fake_env.repo.create_profile(
        user_id="alice", name="urgent", destination_names=["email"],
    )
    seen_urls = []

    def fake_send(method, url, headers=None, json=None, timeout=None):
        seen_urls.append(url)
        return MagicMock(status_code=200)

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        _invoke("send me urgent", profile="urgent")
    assert seen_urls == ["https://email.example.com"]


def test_notify_thread_override_takes_precedence_over_user_default(fake_env):
    fake_env.repo.create_destination(
        user_id="alice", name="phone", type="webhook",
        config={"url": "https://phone.example.com"},
    )
    fake_env.repo.create_destination(
        user_id="alice", name="email", type="webhook",
        config={"url": "https://email.example.com"},
    )
    fake_env.repo.create_profile(
        user_id="alice", name="default", destination_names=["phone"],
    )
    fake_env.repo.create_profile(
        user_id="alice", name="quiet", destination_names=["email"],
    )

    fake_env.agent.thread_config_manager.get_config.return_value = SimpleNamespace(
        in_app_notification_level="notify_only",
        notification_profile="quiet",
    )

    seen_urls = []
    def fake_send(method, url, headers=None, json=None, timeout=None):
        seen_urls.append(url)
        return MagicMock(status_code=200)

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        _invoke("thread override")
    assert seen_urls == ["https://email.example.com"]


def _two_profiles_for_alice(fake_env) -> list:
    """Alice has the built-in ``default`` profile and her own ``work`` one;
    returns the list each delivered URL is appended to."""
    for name in ("phone", "work"):
        fake_env.repo.create_destination(
            user_id="alice", name=name, type="webhook",
            config={"url": f"https://{name}.example.com"},
        )
    fake_env.repo.create_profile(
        user_id="alice", name="default", destination_names=["phone"],
    )
    fake_env.repo.create_profile(
        user_id="alice", name="work", destination_names=["work"],
    )
    return []


def _choose_default_profile(fake_env, name: str) -> None:
    """Alice picks ``name`` as her default profile: on disk, and in what the
    fake agent's profile manager answers, so a test holds whichever of the
    two the tool reads."""
    from nymeria.core.user_profile import UserProfileManager

    with UserProfileManager(fake_env.settings.data_dir).atomic_update("alice") as profile:
        profile.set_notification_preference("default_profile", name)
    fake_env.agent.profile_manager.get_profile.return_value = SimpleNamespace(
        get_notification_preferences=lambda: {"default_profile": name}
    )


def _send_recording(seen_urls: list, **kwargs):
    def fake_send(method, url, headers=None, json=None, timeout=None):
        seen_urls.append(url)
        return MagicMock(status_code=200)

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        return _invoke("routed", **kwargs)


def test_notify_follows_the_users_chosen_default_where_no_agent_runs(
    fake_env, monkeypatch
):
    """#522: a poll trigger's notify action runs this tool on the Docker
    worker, which builds no agent. The preference was read through the
    agent, so every such notification went to the built-in profile."""
    import nymeria.core.agent as agent_mod

    seen_urls = _two_profiles_for_alice(fake_env)
    _choose_default_profile(fake_env, "work")
    monkeypatch.setattr(agent_mod, "get_current_agent", lambda: None)

    result = _send_recording(seen_urls)

    assert seen_urls == ["https://work.example.com"]
    assert "delivered to work" in result


def test_notify_with_a_deleted_chosen_profile_uses_the_built_in_default(fake_env):
    # Before, a chosen default that had been deleted resolved to a profile
    # with no destinations and the message left the app nowhere.
    seen_urls = _two_profiles_for_alice(fake_env)
    _choose_default_profile(fake_env, "gone")

    result = _send_recording(seen_urls)

    assert seen_urls == ["https://phone.example.com"]
    assert "delivered to phone" in result


def test_notify_without_a_chosen_default_uses_the_built_in_default(fake_env):
    seen_urls = _two_profiles_for_alice(fake_env)

    _send_recording(seen_urls)

    assert seen_urls == ["https://phone.example.com"]


def test_the_workflow_notify_verb_follows_the_users_chosen_default(
    fake_env, monkeypatch
):
    # nym.notify passed no user default at all, so it always used the
    # built-in profile (#522).
    import asyncio

    from nymeria.core.workflows import verbs_effects
    from nymeria.core.workflows.registry import VerbContext

    seen_urls = _two_profiles_for_alice(fake_env)
    _choose_default_profile(fake_env, "work")
    monkeypatch.setattr("nymeria.config.get_settings", lambda: fake_env.settings)

    def fake_send(method, url, headers=None, json=None, timeout=None):
        seen_urls.append(url)
        return MagicMock(status_code=200)

    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        ctx = VerbContext(user_id="alice", thread_id="t1", run_id="r1")
        result = asyncio.run(
            verbs_effects._notify_verb(ctx, "notify", {"message": "from a workflow"})
        )
        explicit = asyncio.run(
            verbs_effects._notify_verb(
                ctx, "notify", {"message": "from a workflow", "profile": "default"}
            )
        )

    assert result["profile"] == "work"
    assert explicit["profile"] == "default"
    assert seen_urls == ["https://work.example.com", "https://phone.example.com"]


# -- backward compatibility ------------------------------------------------


def test_notify_legacy_platform_arg_is_accepted(fake_env):
    """``platform="discord"`` (legacy) should not raise -- the notify tool
    accepts it and falls back to the user's default profile (since the
    legacy mapping target ``discord-default`` does not exist in the empty
    setup). Verifies the BC alias path doesn't crash.
    """
    result = _invoke("legacy", platform="discord")
    # No destinations -> "[Logged]" path, but most importantly no exception.
    assert isinstance(result, str)
    assert fake_env.store.get_all("alice")


# -- #677: the thread's own facts where no agent runs (the Docker worker) ---
# A poll trigger's notify action runs this tool in the worker, which builds
# no agent. The thread's profile, in-app level and label were read through
# the agent, so there they all read as their defaults.


@pytest.fixture()
def no_agent(fake_env, monkeypatch):
    """The worker's situation: no agent, the real stores under the data dir."""
    import nymeria.core.agent as agent_mod
    from nymeria.core.accounts import AccountsRepo
    from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager
    from nymeria.core.thread_metadata import ThreadMetadataManager

    monkeypatch.setattr(agent_mod, "get_current_agent", lambda: None)
    data_dir = fake_env.settings.data_dir
    accounts = AccountsRepo(data_dir / "accounts.db")
    accounts.create_user("alice", "alice@example.com", "Alice")
    accounts.claim_thread("t1", "alice")
    configs = ThreadConfigManager(data_dir)

    def set_thread(**fields):
        assert configs.save_config(ThreadConfig(thread_id="t1", **fields))

    def set_title(title: str):
        ThreadMetadataManager(data_dir).upsert_thread("alice", "t1", title=title)

    return SimpleNamespace(set_thread=set_thread, set_title=set_title, **vars(fake_env))


def test_the_threads_profile_is_followed_where_no_agent_runs(no_agent):
    seen_urls = _two_profiles_for_alice(no_agent)
    no_agent.set_thread(notification_profile="work")

    result = _send_recording(seen_urls)

    assert seen_urls == ["https://work.example.com"]
    assert "delivered to work" in result


def test_a_thread_with_in_app_off_writes_no_row_where_no_agent_runs(no_agent):
    seen_urls = _two_profiles_for_alice(no_agent)
    no_agent.set_thread(in_app_notification_level="off")

    _send_recording(seen_urls)

    assert seen_urls == ["https://phone.example.com"]  # the external send still goes out
    assert no_agent.store.get_all("alice") == []


def test_the_message_carries_the_threads_label_where_no_agent_runs(no_agent):
    no_agent.set_title("Ops desk")

    _invoke("disk is full")

    assert [row.summary for row in no_agent.store.get_all("alice")] == ["[Ops desk]\ndisk is full"]


def test_the_label_preference_is_honoured_where_no_agent_runs(no_agent):
    from nymeria.core.user_profile import UserProfileManager

    no_agent.set_title("Ops desk")
    _invoke("first")
    with UserProfileManager(no_agent.settings.data_dir).atomic_update("alice") as profile:
        profile.set_notification_preference("show_sender_label", False)
    _invoke("second")

    summaries = sorted(row.summary for row in no_agent.store.get_all("alice"))
    assert summaries == ["[Ops desk]\nfirst", "second"]


def test_an_accounts_store_that_will_not_open_costs_only_the_label(no_agent, monkeypatch):
    """The thread's profile needs the config store alone; one bad store must not lose it."""
    from nymeria.core.accounts import AccountsRepo

    attempts = []

    def broken(cls, settings, db_path):
        attempts.append(db_path)
        raise OSError("database is locked")

    monkeypatch.setattr(AccountsRepo, "from_settings", classmethod(broken))
    seen_urls = _two_profiles_for_alice(no_agent)
    no_agent.set_thread(notification_profile="work")
    no_agent.set_title("Ops desk")

    first = _send_recording(seen_urls)
    second = _send_recording(seen_urls)

    assert seen_urls == ["https://work.example.com"] * 2
    assert "delivered to work" in first and "delivered to work" in second
    assert len(attempts) == 1  # not re-opened (and re-waited on) for every send


def test_a_trigger_notify_action_follows_the_threads_settings_where_no_agent_runs(no_agent):
    """The path the worker takes: TriggerManager._fire_notify, then the tool."""
    from nymeria.core.trigger_manager import TriggerManager

    seen_urls = _two_profiles_for_alice(no_agent)
    no_agent.set_thread(notification_profile="work", in_app_notification_level="off")
    trigger = SimpleNamespace(id="trg1", thread_id="t1")

    def fake_send(method, url, headers=None, json=None, timeout=None):
        seen_urls.append(url)
        return MagicMock(status_code=200)

    with patch("nymeria.core.notification_channels._send_with_egress_policy", side_effect=fake_send):
        TriggerManager._fire_notify(
            SimpleNamespace(), {"message_template": "price moved"}, {}, "alice", trigger
        )

    assert seen_urls == ["https://work.example.com"]
    assert no_agent.store.get_all("alice") == []


def test_nothing_sent_and_nothing_recorded_is_not_reported_as_logged(no_agent):
    """In-app off and no destinations: the message exists nowhere, and the result says so."""
    no_agent.set_thread(in_app_notification_level="off")

    result = _invoke("into the void")

    assert result.startswith("[Not delivered]")
    assert no_agent.store.get_all("alice") == []


def test_a_thread_change_is_seen_by_the_next_send_where_no_agent_runs(no_agent):
    """The API process writes these files; the worker must not hold a stale copy."""
    seen_urls = _two_profiles_for_alice(no_agent)

    _send_recording(seen_urls)
    no_agent.set_thread(notification_profile="work")
    _send_recording(seen_urls)
    no_agent.set_thread(notification_profile=None)
    _send_recording(seen_urls)

    assert seen_urls == [
        "https://phone.example.com",
        "https://work.example.com",
        "https://phone.example.com",
    ]


def test_the_suite_never_opens_the_checkouts_own_stores():
    """The conftest pin: unfaked settings point at the checkout's data dir, which must not be opened."""
    from nymeria.config import get_settings
    from nymeria.core.notification_dispatch import disk_thread_stores

    settings = get_settings()
    stores = disk_thread_stores(settings)

    assert stores is not None
    opened = Path(stores.thread_config_manager.configs_dir).resolve()
    assert Path(settings.data_dir).resolve() not in (opened, *opened.parents)
