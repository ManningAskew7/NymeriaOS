"""LLM thread titles on the optional background model.

The heuristic title lands inline; with a background model set, a short LLM
title replaces it off the turn path, unless a rename landed first. Unset, or
an unusable answer, keeps the heuristic title.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from nymeria.config.settings import Settings
from nymeria.core import thread_titles
from nymeria.core.thread_metadata import ThreadMetadataManager

BACKGROUND = "claude-haiku-4-5-20251001"


def _settings(**kwargs: Any) -> Settings:
    kwargs.setdefault("llm_provider", "anthropic")
    kwargs.setdefault("llm_model", "claude-main")
    kwargs.setdefault("llm_base_url", None)
    kwargs.setdefault("llm_background_model", None)
    kwargs.setdefault("llm_background_base_url", None)
    kwargs.setdefault("anthropic_api_key", "sk-test")
    return Settings(_env_file=None, **kwargs)


class _Publisher:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


def _fake_model(monkeypatch, reply: Any = "Budget Review For Q3", *, raises: Optional[Exception] = None):
    """Fake create_llm; returns the list of message lists each call was sent."""
    from nymeria.vendor.react_agent import providers

    sent: list[Any] = []

    class _LLM:
        def invoke(self, messages, config=None):
            sent.append(messages)
            if raises is not None:
                raise raises
            return SimpleNamespace(content=reply, response_metadata={})

    monkeypatch.setattr(providers, "create_llm", lambda config: _LLM())
    return sent


def _agent(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(thread_metadata_manager=ThreadMetadataManager(tmp_path))


def _heuristic(agent, message: str = "can you look over my q3 budget numbers and tell me what you think") -> str:
    title = agent.thread_metadata_manager.auto_title("alice", "t1", message)
    assert title
    return title


def _title_of(agent) -> str:
    return agent.thread_metadata_manager.get_store("alice").threads["t1"].title


def _run_job(agent, heuristic: str, publisher, settings=None) -> Optional[str]:
    return thread_titles._title_job(
        agent,
        settings or _settings(llm_background_model=BACKGROUND),
        "alice",
        "t1",
        heuristic,
        "can you look over my q3 budget numbers",
        "Sure. Revenue is up 4% and costs are flat.",
        publisher,
    )


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Budget Review For Q3", "Budget Review For Q3"),
        ('  "Budget Review For Q3."  ', "Budget Review For Q3"),
        ("Title: **Budget Review**", "Budget Review"),
        ("", None),
        ("   ", None),
        ("Budget Review\nSecond line", None),
        ("x" * 61, None),
    ],
)
def test_clean_title(raw, expected):
    assert thread_titles.clean_title(raw) == expected


def test_llm_title_replaces_the_heuristic_and_reaches_every_client(monkeypatch, tmp_path):
    sent = _fake_model(monkeypatch)
    agent = _agent(tmp_path)
    heuristic = _heuristic(agent)
    publisher = _Publisher()

    assert _run_job(agent, heuristic, publisher) == "Budget Review For Q3"

    assert _title_of(agent) == "Budget Review For Q3"
    assert agent.thread_metadata_manager.get_store("alice").threads["t1"].title_source == "auto"
    # No origin client id: the client that sent the message updates too.
    assert publisher.events == [
        {
            "event_type": "thread_updated",
            "thread_id": "t1",
            "user_id": "alice",
            "data": {"title": "Budget Review For Q3", "title_source": "auto"},
        }
    ]
    prompt = sent[0][-1].content
    assert "can you look over my q3 budget numbers" in prompt and "Revenue is up 4%" in prompt


def test_the_prompt_caps_each_input(monkeypatch):
    sent = _fake_model(monkeypatch)
    thread_titles.generate_llm_title(
        _settings(llm_background_model=BACKGROUND), "q" * 5000, "z" * 5000
    )
    prompt = sent[0][-1].content
    assert prompt.count("q") == thread_titles.TITLE_INPUT_CHAR_CAP
    assert prompt.count("z") == thread_titles.TITLE_INPUT_CHAR_CAP


def test_a_rename_before_the_llm_title_returns_wins(monkeypatch, tmp_path):
    _fake_model(monkeypatch)
    agent = _agent(tmp_path)
    heuristic = _heuristic(agent)
    agent.thread_metadata_manager.set_title("alice", "t1", "My budget chat", source="user")
    publisher = _Publisher()

    assert _run_job(agent, heuristic, publisher) is None

    assert _title_of(agent) == "My budget chat"
    assert publisher.events == []


@pytest.mark.parametrize(
    "fake",
    [
        {"raises": RuntimeError("upstream 500")},
        {"reply": ""},
        {"reply": "A title\nwith two lines"},
        {"reply": "y" * 80},
    ],
    ids=["error", "empty", "multi-line", "too-long"],
)
def test_an_unusable_answer_keeps_the_heuristic_title(monkeypatch, tmp_path, fake):
    _fake_model(monkeypatch, **fake)
    agent = _agent(tmp_path)
    heuristic = _heuristic(agent)
    publisher = _Publisher()

    assert _run_job(agent, heuristic, publisher) is None

    assert _title_of(agent) == heuristic
    assert publisher.events == []


@pytest.mark.asyncio
async def test_unset_background_schedules_nothing(monkeypatch, tmp_path):
    from nymeria.vendor.react_agent import providers

    monkeypatch.setattr(providers, "create_llm", lambda config: pytest.fail("no call when unset"))
    agent = _agent(tmp_path)
    heuristic = _heuristic(agent)

    future = thread_titles.schedule_llm_title(
        agent, _settings(), user_id="alice", thread_id="t1", heuristic_title=heuristic,
        first_message="m", first_reply="r", publish_sync_event=_Publisher(),
    )

    assert future is None
    assert _title_of(agent) == heuristic


@pytest.mark.asyncio
async def test_scheduling_returns_before_the_model_answers(monkeypatch, tmp_path):
    release = threading.Event()

    def slow_title(settings, first_message, first_reply):
        assert release.wait(5)
        return "Budget Review For Q3"

    monkeypatch.setattr(thread_titles, "generate_llm_title", slow_title)
    agent = _agent(tmp_path)
    heuristic = _heuristic(agent)

    future = thread_titles.schedule_llm_title(
        agent, _settings(llm_background_model=BACKGROUND), user_id="alice", thread_id="t1",
        heuristic_title=heuristic, first_message="m", first_reply="r",
    )

    assert future is not None and not future.done()
    assert _title_of(agent) == heuristic
    release.set()
    assert await asyncio.wait_for(future, 5) == "Budget Review For Q3"
    assert _title_of(agent) == "Budget Review For Q3"


# --- the turn runner hook -------------------------------------------------------


class _TurnAgent:
    def __init__(self, tmp_path, settings: Settings, *, fail: bool = False) -> None:
        self.thread_metadata_manager = ThreadMetadataManager(tmp_path)
        self.settings = settings
        self.thread_config_manager = object()
        self.accounts_repo = object()
        self.fail = fail

    async def astream(self, message: str, **kwargs: Any):
        started = kwargs.get("_on_turn_started")
        if started is not None:
            started()
        yield {"type": "response", "content": "Sure, "}
        if self.fail:
            yield {"type": "error", "content": "provider exploded"}
            return
        yield {"type": "response", "content": "revenue is up."}


async def _turn(
    monkeypatch,
    tmp_path,
    *,
    auto_title: bool = True,
    metadata_title: Optional[str] = None,
    fail: bool = False,
):
    from nymeria.core import turn_runner

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(thread_titles, "schedule_llm_title", lambda *a, **kw: calls.append(kw))
    agent = _TurnAgent(tmp_path, _settings(llm_background_model=BACKGROUND), fail=fail)
    if metadata_title is not None:
        agent.thread_metadata_manager.set_title("alice", "t1", metadata_title, source="platform")
    spec = turn_runner.TurnSpec(
        message="look at my q3 budget", thread_id="t1", user_id="alice",
        auto_title=auto_title, publish_sync_event=_Publisher(),
    )
    await turn_runner.run_turn(agent, spec)
    return calls


@pytest.mark.asyncio
async def test_the_first_completed_turn_schedules_an_llm_title(monkeypatch, tmp_path):
    calls = await _turn(monkeypatch, tmp_path)

    assert len(calls) == 1
    assert calls[0]["heuristic_title"] == "look at my q3 budget"
    assert calls[0]["first_message"] == "look at my q3 budget"
    assert calls[0]["first_reply"] == "Sure, revenue is up."


@pytest.mark.asyncio
async def test_untitled_turns_never_schedule_one(monkeypatch, tmp_path):
    # Self-invoked and autonomous turns run with auto_title off.
    assert await _turn(monkeypatch, tmp_path, auto_title=False) == []


@pytest.mark.asyncio
async def test_a_platform_titled_thread_never_schedules_one(monkeypatch, tmp_path):
    assert await _turn(monkeypatch, tmp_path, metadata_title="#general") == []


@pytest.mark.asyncio
async def test_a_failed_turn_never_schedules_one(monkeypatch, tmp_path):
    assert await _turn(monkeypatch, tmp_path, fail=True) == []
