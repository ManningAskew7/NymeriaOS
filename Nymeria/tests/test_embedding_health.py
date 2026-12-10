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
        self.send_error: Exception | None = None
        self.state_path = tmp_path / health.STATE_FILENAME

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.now += timedelta(seconds=seconds)

    def send(self, message: str, *, user_id: str, **kwargs) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.alerts.append((user_id, message))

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
    monkeypatch.setattr(
        "nymeria.core.service_bootstrap.active_human_admin_ids",
        lambda repo=None: list(w.admins),
    )
    return w


def _fail(world: _World, times: int = 1, every: float = 0.0, error: str = QUOTA_ERROR):
    for _ in range(times):
        world.advance(every)
        health.note_failure("openai", "text-embedding-3-small", error)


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
    assert "still failing (7 days)" in reminder


def test_a_success_ends_the_outage_and_the_next_one_alerts(world):
    _outage(world)
    assert world.state_path.exists()

    health.note_success()
    assert not world.state_path.exists()

    _outage(world)
    assert len(world.alerts) == 2
    assert "still failing" not in world.alerts[1][1]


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


def test_a_failed_send_never_raises_and_is_tried_again_later(world):
    world.send_error = RuntimeError("notification store unreadable")

    _outage(world)  # must not raise into the embedding call
    assert world.alerts == [] and not world.state_path.exists()

    world.send_error = None
    _fail(world, times=1, every=60)
    assert world.alerts == []  # not on every failed call
    _fail(world, times=1, every=health.RETRY_DISPATCH_SECONDS)
    assert len(world.alerts) == 1


def test_with_no_admin_the_outage_is_logged_and_not_marked_announced(world, caplog):
    world.admins = []

    with caplog.at_level("WARNING", logger=health.logger.name):
        _outage(world)

    assert world.alerts == [] and not world.state_path.exists()
    assert "no enabled human admin" in caplog.text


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


def test_a_local_embedder_is_not_tracked(world, monkeypatch):
    client = EmbeddingClient(provider="local", model="nope", dimensions=3)
    monkeypatch.setattr(client, "_embed_local", lambda inputs: [None] * len(inputs))

    for _ in range(4):
        world.advance(health.ALERT_AFTER_SECONDS / 3)
        client.embed_batch(["hello"])

    assert world.alerts == []
