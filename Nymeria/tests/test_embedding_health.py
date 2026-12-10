"""An embedding provider that stays down reaches the operator (#668).

Every semantic surface degrades to keyword matching when an embedding call
fails and says so only in its own result. On 2026-10-16 a prepaid balance ran
out and two instances ran keyword-only for 55 days before anyone read a log.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from nymeria.core import embedding_health as health
from nymeria.core.embedding_client import EmbeddingClient

QUOTA_ERROR = (
    "embedding call failed: RateLimitError: Error code: 429 - {'error': "
    "{'message': 'You exceeded your current quota', 'code': 'insufficient_quota'}}"
)


class _World:
    """The clock, the admins and the alerts this module would send."""

    def __init__(self, tmp_path) -> None:
        self.mono = 1000.0
        self.now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
        self.admins = ["owner"]
        self.alerts: list[tuple[str, str]] = []
        self.state_path = tmp_path / health.STATE_FILENAME

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.now += timedelta(seconds=seconds)

    def send(self, message: str, *, user_id: str, **kwargs) -> None:
        self.alerts.append((user_id, message))

    def plant_record(self, **fields) -> None:
        self.state_path.write_text(json.dumps(fields), encoding="utf-8")

    def restart_process(self) -> None:
        """A new process: the streak is gone, the record on disk is not."""
        health.reset_for_tests()


@pytest.fixture
def world(tmp_path, monkeypatch) -> _World:
    w = _World(tmp_path)
    monkeypatch.setattr(health, "_monotonic", lambda: w.mono)
    monkeypatch.setattr(health, "_utcnow", lambda: w.now)
    monkeypatch.setattr(health, "_spawn", lambda work: work())
    monkeypatch.setattr(health, "_state_path", lambda: w.state_path)
    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_owner_alert_with_push", w.send
    )
    monkeypatch.setattr(health, "_admin_ids", lambda: list(w.admins))
    return w


def _fail(
    world: _World,
    times: int = 1,
    every: float = 0.0,
    error: str = QUOTA_ERROR,
    provider: str = "openai",
    model: str = "text-embedding-3-small",
):
    for _ in range(times):
        world.advance(every)
        health.note_failure(provider, model, error)


def _outage(world: _World) -> None:
    """Fail steadily for just past the alert threshold."""
    _fail(world, times=4, every=health.ALERT_AFTER_SECONDS / 3)


def test_a_short_run_of_failures_alerts_nobody(world):
    # A blip: many failures, well inside the window.
    _fail(world, times=50, every=1)

    assert world.alerts == []
    assert not world.state_path.exists()


def test_a_long_gap_with_too_few_failures_alerts_nobody(world):
    # Two failed calls a day apart on an idle instance are not an outage yet.
    _fail(world, times=2, every=86_400)

    assert world.alerts == []


def test_a_sustained_outage_alerts_each_admin_once(world):
    world.admins = ["owner", "second-admin"]

    _outage(world)
    _fail(world, times=20, every=60)  # it keeps failing

    assert [user for user, _ in world.alerts] == ["owner", "second-admin"]
    message = world.alerts[0][1]
    assert message.startswith("[EMBEDDINGS DOWN]")
    assert "keyword matching only" in message
    assert "out of credit or over quota" in message
    assert "openai" in message and "text-embedding-3-small" in message
    assert "insufficient_quota" in message
    assert json.loads(world.state_path.read_text())["provider"] == "openai"


def test_a_restart_in_the_middle_of_an_outage_does_not_alert_again(world):
    _outage(world)
    assert len(world.alerts) == 1

    world.restart_process()  # deploy-sync restarts on every push
    world.advance(3600)
    _outage(world)

    assert len(world.alerts) == 1


def test_an_outage_that_lasts_gets_a_reminder_that_counts_from_its_start(world):
    _outage(world)
    world.restart_process()
    world.advance(health.REMIND_AFTER.total_seconds())

    _outage(world)

    assert len(world.alerts) == 2
    reminder = world.alerts[1][1]
    assert "still down (7 days)" in reminder


def test_a_success_ends_the_outage_and_the_next_one_alerts(world):
    _outage(world)
    assert world.state_path.exists()

    health.note_success()
    assert not world.state_path.exists()

    _outage(world)
    assert len(world.alerts) == 2
    assert "still down" not in world.alerts[1][1]


def test_recovery_after_a_restart_clears_the_record_too(world):
    _outage(world)
    world.restart_process()

    health.note_success()  # the first call of the new process works

    assert not world.state_path.exists()


def test_a_success_between_failures_restarts_the_clock(world):
    _fail(world, times=3, every=health.ALERT_AFTER_SECONDS / 3 - 1)
    health.note_success()
    _fail(world, times=3, every=health.ALERT_AFTER_SECONDS / 3 - 1)

    assert world.alerts == []


def test_an_alert_fault_never_raises_into_the_embedding_call(world, monkeypatch):
    def boom() -> list[str]:
        raise RuntimeError("accounts store unreadable")

    monkeypatch.setattr(health, "_admin_ids", boom)

    _outage(world)

    assert world.alerts == []


def test_a_record_that_cannot_be_saved_does_not_turn_into_an_alert_an_hour(
    world, monkeypatch, caplog
):
    # A read-only or full data dir: the admins have the alert, only the
    # restart dedupe is lost. Keyed on the file alone, every hourly pass of
    # this process sent it again.
    def read_only(path, text):
        raise OSError("read-only file system")

    monkeypatch.setattr("nymeria.core.storage_paths.write_text_atomic", read_only)

    with caplog.at_level("WARNING", logger=health.logger.name):
        _outage(world)
        _fail(world, times=5, every=health.RETRY_DISPATCH_SECONDS)

    assert len(world.alerts) == 1
    assert "a restart during this outage will alert again" in caplog.text

    # The weekly reminder still comes, from memory alone.
    _fail(world, times=1, every=health.REMIND_AFTER.total_seconds())
    assert len(world.alerts) == 2
    assert "still down" in world.alerts[1][1]


def test_with_no_admin_the_outage_is_logged_and_tried_again_later(world, caplog):
    world.admins = []

    with caplog.at_level("WARNING", logger=health.logger.name):
        _outage(world)

    assert world.alerts == [] and not world.state_path.exists()
    assert "no enabled human admin" in caplog.text

    world.admins = ["owner"]
    _fail(world, times=1, every=60)
    assert world.alerts == []  # not on every failed call
    _fail(world, times=1, every=health.RETRY_DISPATCH_SECONDS)
    assert [user for user, _ in world.alerts] == ["owner"]


def test_the_admins_are_read_from_the_accounts_store_with_no_agent_running(
    tmp_path, monkeypatch
):
    # The Docker worker embeds (it indexes completed TODOs) and builds no
    # agent: an agent-based lookup found nobody there, so its alert never went.
    from nymeria.core import agent as agent_module
    from nymeria.core.accounts import AccountsRepo
    from nymeria.core.service_bootstrap import SLIM_SERVICE_USER_ID

    settings = SimpleNamespace(data_dir=tmp_path)
    repo = AccountsRepo.from_settings(settings, tmp_path / "accounts.db")
    repo.create_user("owner", "owner@example.com", "Owner", role="admin")
    repo.create_user("second", "second@example.com", "Second", role="admin")
    repo.create_user("guest", "guest@example.com", "Guest", role="user")
    repo.create_user(SLIM_SERVICE_USER_ID, "bot@example.com", "Bot", role="admin")
    repo.set_disabled("second", True)
    monkeypatch.setattr("nymeria.config.get_settings", lambda: settings)
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: None)

    assert health._admin_ids() == ["owner"]


def test_with_no_accounts_store_nobody_is_found_and_none_is_created(tmp_path, monkeypatch):
    monkeypatch.setattr("nymeria.config.get_settings", lambda: SimpleNamespace(data_dir=tmp_path))

    assert health._admin_ids() == []
    assert not (tmp_path / "accounts.db").exists()


@pytest.mark.parametrize("fails_again", [False, True], ids=["recovered", "recovered-then-failed-again"])
def test_a_recovery_while_the_alert_is_being_sent_does_not_mute_the_next_outage(
    world, monkeypatch, fails_again
):
    # Sending to every admin takes seconds. A success in that window used to
    # find no record to clear, and the record written afterwards outlived
    # the outage: the next one read as "announced" and stayed silent for a
    # week, backdated to the first.
    def recover_mid_send(message: str, *, user_id: str, **kwargs) -> None:
        world.alerts.append((user_id, message))
        if len(world.alerts) == 1:
            health.note_success()
            if fails_again:
                health.note_failure("openai", "text-embedding-3-small", QUOTA_ERROR)

    monkeypatch.setattr(
        "nymeria.core.notification_dispatch.send_owner_alert_with_push", recover_mid_send
    )

    _outage(world)
    assert len(world.alerts) == 1
    assert not world.state_path.exists()

    world.advance(3600)
    health.note_success()
    _outage(world)

    assert len(world.alerts) == 2
    assert "is down (15 minutes)" in world.alerts[1][1]


# -- The record on disk ------------------------------------------------------


def test_a_record_of_another_provider_neither_mutes_nor_backdates_the_alert(world):
    # The operator switched embedder mid-outage; the old one never succeeded
    # to clear its record, and the new one is now down too.
    world.plant_record(
        alerted_at=(world.now - timedelta(days=2)).isoformat(),
        started_at=(world.now - timedelta(days=30)).isoformat(),
        provider="openai",
        model="text-embedding-3-small",
    )

    _fail(world, times=4, every=health.ALERT_AFTER_SECONDS / 3, provider="cohere", model="embed-v4")

    assert len(world.alerts) == 1
    message = world.alerts[0][1]
    assert "is down (15 minutes)" in message
    assert json.loads(world.state_path.read_text())["provider"] == "cohere"


@pytest.mark.parametrize(
    "alerted_at",
    ["2026-12-10T09:00:00", "2031-01-01T00:00:00+00:00", "not a time", 17],
    ids=["no-timezone", "in-the-future", "garbage", "wrong-type"],
)
def test_a_record_with_an_unusable_time_reads_as_no_record(world, alerted_at):
    # A hand-edited, planted or clock-skewed record must not mute the alert
    # (a naive time used to raise before the outage was even logged).
    world.plant_record(
        alerted_at=alerted_at,
        started_at=alerted_at,
        provider="openai",
        model="text-embedding-3-small",
    )

    _outage(world)

    assert len(world.alerts) == 1
    assert "is down (15 minutes)" in world.alerts[0][1]


def test_a_different_provider_or_model_starts_its_own_clock(world):
    third = health.ALERT_AFTER_SECONDS / 3
    _fail(world, times=3, every=third)  # openai, 10 minutes so far
    _fail(world, times=3, every=third, provider="cohere", model="embed-v4")

    # 20 minutes of failures in all, but neither run has lasted 15.
    assert world.alerts == []

    _fail(world, times=2, every=third, provider="cohere", model="embed-v4")
    assert len(world.alerts) == 1
    assert "Provider: cohere" in world.alerts[0][1]


def test_the_suite_keeps_the_outage_record_off_the_checkout(tmp_path):
    # conftest pins the record per test: a process's first successful remote
    # embed deletes it, and the settings data dir is the checkout's own.
    from nymeria.config import get_settings

    assert health._state_path().parent == tmp_path
    assert health._state_path().parent != get_settings().data_dir


# -- The alert text ----------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "remedy"),
    [
        (QUOTA_ERROR, "out of credit or over quota"),
        ("embedding call failed: 429 You have no credits remaining", "out of credit"),
        ("embedding call failed: AuthenticationError: 401 Incorrect API key", "rejected the key"),
        ("embedding call failed: APITimeoutError: Request timed out.", "Check the provider's status"),
    ],
)
def test_the_alert_names_the_remedy_for_the_kind_of_failure(world, error, remedy):
    _fail(world, times=4, every=health.ALERT_AFTER_SECONDS / 3, error=error)

    assert remedy in world.alerts[0][1]


@pytest.mark.parametrize(
    "error",
    [
        QUOTA_ERROR,
        "embedding call failed: AuthenticationError: 401 Incorrect API key",
        "embedding call failed: APITimeoutError: Request timed out.",
    ],
    ids=["quota", "key", "other"],
)
@pytest.mark.parametrize("days_down", [0, 55])
def test_the_in_app_row_holds_the_whole_remedy(world, error, days_down):
    # The in-app row keeps 200 characters (#406): verdict and remedy must
    # both fit, even on the reminder of a long outage.
    from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS

    _fail(world, times=4, every=health.ALERT_AFTER_SECONDS / 3, error=error)
    if days_down:
        _fail(world, times=1, every=days_down * 86_400, error=error)

    row = world.alerts[-1][1][:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert row.startswith("[EMBEDDINGS DOWN] The embedding provider is ")
    assert row.rstrip().endswith("(Settings > RAG).") or "(Settings > RAG). " in row


@pytest.mark.parametrize(
    ("minutes", "shown"),
    [(1, "1 minute"), (59, "59 minutes"), (90, "1 hour"), (150, "2 hours"), (60 * 72, "3 days")],
)
def test_the_duration_reads_naturally(world, minutes, shown):
    streak = health._Streak(
        "openai", "m1", 0.0, world.now - timedelta(minutes=minutes), 3, "boom"
    )

    assert f"is down ({shown})." in health.outage_message(streak, reminder=False, now=world.now)


def test_the_providers_words_come_last_and_are_bounded(world):
    _fail(world, times=4, every=health.ALERT_AFTER_SECONDS / 3, error="boom " * 2000)

    message = world.alerts[0][1]
    assert len(message) < 800
    assert message.index("Last error:") > message.index("Settings > RAG")
    assert message.endswith("...")


# -- The real client feeds the tracker --------------------------------------


class _FakeEmbeddings:
    def __init__(self, behave) -> None:
        self._behave = behave

    def create(self, input, **kwargs):
        return self._behave(input)


def _client(behave) -> EmbeddingClient:
    client = EmbeddingClient(provider="openai", api_key="sk-test", model="m1", dimensions=3)
    fake = SimpleNamespace(embeddings=_FakeEmbeddings(behave))
    fake.with_options = lambda **kw: fake
    client._openai_client = fake
    return client


def _vectors(inputs):
    return SimpleNamespace(
        data=[SimpleNamespace(index=i, embedding=[0.1, 0.2, 0.3]) for i in range(len(inputs))]
    )


def test_a_client_whose_every_call_fails_raises_the_alert(world):
    def out_of_credit(inputs):
        raise RuntimeError("Error code: 429 - insufficient_quota")

    client = _client(out_of_credit)

    for _ in range(4):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        assert client.embed_batch(["hello"]) == [None]

    assert len(world.alerts) == 1
    assert "model: m1" in world.alerts[0][1]
    assert "insufficient_quota" in world.alerts[0][1]


def test_a_client_that_recovers_ends_the_outage(world):
    answers = {"fail": True}

    def flaky(inputs):
        if answers["fail"]:
            raise RuntimeError("Error code: 429 - insufficient_quota")
        return _vectors(inputs)

    client = _client(flaky)
    for _ in range(4):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        client.embed_batch(["hello"])
    assert world.state_path.exists()

    answers["fail"] = False
    assert client.embed_batch(["hello"]) == [[0.1, 0.2, 0.3]]

    assert not world.state_path.exists()


def test_a_partly_answered_batch_is_a_success_not_a_failure(world):
    def half(inputs):
        return SimpleNamespace(data=_vectors(inputs).data[:1])

    client = _client(half)
    _outage(world)
    assert world.state_path.exists()

    for _ in range(4):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        answered = client.embed_batch(["hello", "world"])
    assert answered[0] is not None and answered[1] is None

    # The provider answers: the outage is over, and no new one is counted.
    assert not world.state_path.exists()
    assert len(world.alerts) == 1


@pytest.mark.parametrize("api_key", [None, "cpx-gatekeeper-key"])
def test_a_missing_or_unusable_key_is_not_an_outage(world, api_key):
    # A config state, named by the caller's own warning. It never succeeds,
    # so tracked it would alert weekly forever.
    client = EmbeddingClient(provider="openai", api_key=api_key, model="m1", dimensions=3)
    assert client.availability_error() is not None

    for _ in range(6):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        assert client.embed_batch(["hello"]) == [None]

    assert world.alerts == []


def test_a_local_embedder_is_not_tracked(world, monkeypatch):
    client = EmbeddingClient(provider="local", model="nope", dimensions=3)
    monkeypatch.setattr(client, "_embed_local", lambda inputs: [None] * len(inputs))

    for _ in range(4):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        client.embed_batch(["hello"])

    assert world.alerts == []
