"""LLM thread titles on the optional background model.

The heuristic title (``thread_metadata.generate_title``: the first message,
truncated) is set inline when a thread's first turn completes. When a
background model is set, :func:`schedule_llm_title` then asks it for a short
title OFF the turn path (the done event never waits on it) and swaps it in with
a compare-and-set, so a rename that lands first, by anyone, always wins. The
new title is published as ``thread_updated`` with no origin client id, so the
client that sent the message updates too.

With background unset nothing here runs and titles stay heuristic. A failed,
empty, multi-line or over-long answer also keeps the heuristic title: the job
is one narrow call with a fixed prompt and a validated output, so a weak or
local model can do it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TITLE_MAX_CHARS = 60
# Each of the first user message and the first reply is capped to this many
# characters before the call: enough to name the topic, cheap on any model.
TITLE_INPUT_CHAR_CAP = 1500
_TITLE_MAX_OUTPUT_TOKENS = 40
_TITLE_TIMEOUT_SECONDS = 30

_TITLE_SYSTEM = (
    "You name chat conversations. Reply with one short title, 3 to 6 words, that "
    "says what the conversation is about. Plain text on one line: no quotes, no "
    "trailing punctuation, no prefix such as 'Title:'."
)

_PREFIX_RE = re.compile(r"^\s*title\s*:\s*", re.IGNORECASE)
_WRAPPERS = "\"'`*_“”‘’"


def clean_title(raw: str) -> Optional[str]:
    """Normalise a model's answer into a title, or None when it is unusable.

    Unusable: empty, more than one line, or longer than ``TITLE_MAX_CHARS``
    after the cleanup (a model that ignored the brief is not trusted to have
    named the thread well either).
    """
    text = (raw or "").strip()
    if not text or "\n" in text:
        return None
    text = _PREFIX_RE.sub("", text).strip().strip(_WRAPPERS).strip()
    text = text.rstrip(".").strip()
    text = " ".join(text.split())
    if not text or len(text) > TITLE_MAX_CHARS:
        return None
    return text


def generate_llm_title(settings: Any, first_message: str, first_reply: str) -> Optional[str]:
    """One background call for a title; None when unset, on failure, or when unusable."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from .background_llm import (
        BackgroundModelNotConfigured,
        build_background_llm_config,
        invoke_background,
    )

    try:
        config = build_background_llm_config(
            settings, max_tokens=_TITLE_MAX_OUTPUT_TOKENS, request_timeout=_TITLE_TIMEOUT_SECONDS
        )
    except BackgroundModelNotConfigured:
        return None
    prompt = (
        f"First user message:\n{first_message.strip()[:TITLE_INPUT_CHAR_CAP]}\n\n"
        f"First reply:\n{first_reply.strip()[:TITLE_INPUT_CHAR_CAP]}\n\n"
        "Title:"
    )
    result = invoke_background(
        config,
        [SystemMessage(content=_TITLE_SYSTEM), HumanMessage(content=prompt)],
        label="Title",
    )
    if result.text.startswith("[Error]:"):
        logger.info("LLM thread title skipped: %s", result.text)
        return None
    return clean_title(result.text)


def _title_job(
    agent: Any,
    settings: Any,
    user_id: str,
    thread_id: str,
    heuristic_title: str,
    first_message: str,
    first_reply: str,
    publish_sync_event: Optional[Callable[..., Any]],
) -> Optional[str]:
    """Generate, compare-and-set, publish. Returns the applied title, or None."""
    try:
        title = generate_llm_title(settings, first_message, first_reply)
        if not title or title == heuristic_title:
            return None
        if not agent.thread_metadata_manager.replace_auto_title(
            user_id, thread_id, heuristic_title, title
        ):
            return None  # renamed (or deleted) while the model was thinking
        if publish_sync_event is not None:
            publish_sync_event(
                event_type="thread_updated",
                thread_id=thread_id,
                user_id=user_id,
                data={"title": title, "title_source": "auto"},
            )
        return title
    except Exception:  # noqa: BLE001 - a title is never worth a failure anywhere
        logger.warning("LLM thread title failed for %s", thread_id, exc_info=True)
        return None


def schedule_llm_title(
    agent: Any,
    settings: Any,
    *,
    user_id: str,
    thread_id: str,
    heuristic_title: str,
    first_message: str,
    first_reply: str,
    publish_sync_event: Optional[Callable[..., Any]] = None,
) -> Optional[asyncio.Future]:
    """Queue an LLM title on the default executor; None when background is unset.

    Called from the running turn loop right after the heuristic title lands,
    so it must return at once: the call runs on the executor, never inline.
    """
    from .background_llm import background_configured

    if settings is None or not background_configured(settings):
        return None
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(
        None,
        _title_job,
        agent,
        settings,
        user_id,
        thread_id,
        heuristic_title,
        first_message,
        first_reply,
        publish_sync_event,
    )
