"""Shared secondary-LLM extraction step for content-reading tools.

`run_extraction` takes already-read content plus a natural-language instruction
and asks a dedicated, optional model to read it and return only what was asked
for. It is used by `fetch_url_nymeria` (web pages/PDFs) and `file_read` (local
files) so both surface the same `extraction_prompt` knob with one implementation.

The model is the user's optional `background` model (`LLM_BACKGROUND_MODEL`;
route rules in `core/background_llm.py`). There is no fallback to the main
model: with background unset this returns an `[Error]:` telling the agent to
read without `extraction_prompt` (callers also check up front, before any fetch
or read). The nested call severs callbacks so its tokens never leak into the
parent agent's live SSE transcript.
"""

from __future__ import annotations

import logging
from typing import NamedTuple

logger = logging.getLogger(__name__)


class ExtractionResult(NamedTuple):
    """What one extraction produced, and whether the model was cut mid-output.

    ``truncated`` is the #198 completeness signal: True when the response's
    own metadata says generation stopped at the output ceiling
    (finish_reason length/max_tokens, stop_reason max_tokens, or the
    Responses-API status=incomplete), judged provider-blind by
    ``vendor.react_agent.nodes.is_truncated_metadata``. Callers render it
    beside their ``[Extracted by ...]`` attribution so a cut table cannot
    read as a complete one. Error results carry ``truncated=False``: the
    error string is the whole story there.
    """

    text: str
    model: str
    truncated: bool = False


def extraction_attribution(model: str, truncated: bool) -> str:
    """The one spelling of the ``[Extracted by ...]`` attribution (#198).

    Shared by the attribution-rendering consumers (chrome_read_text,
    fetch_url_nymeria, file_read) so the completeness claim and its
    retraction cannot drift apart per tool. chrome_find consumes
    run_extraction too but has no attribution tag to amend: it renders its
    own find-specific clause (a cut match list is a PREFIX, so a miss is
    not evidence of absence), reusing the "hit its output limit mid-answer"
    spelling. The plain form reads as a completeness claim, which is
    exactly why the truncated form must replace it rather than ride beside
    it: a cut extraction ends mid-structure with no visible seam.
    """
    if not truncated:
        return f"[Extracted by {model}]"
    return (
        f"[Extracted by {model}; the extraction hit its output limit "
        "mid-answer, so the tail may be missing. Narrow the "
        "extraction_prompt to the part you need, or read without it.]"
    )

# Cap on cleaned content handed to the secondary model (~30k tokens). Content
# past this is dropped before the model sees it; map-reduce is out of scope, so
# callers should grep/sed huge inputs to the relevant section first.
EXTRACTION_INPUT_CHAR_BUDGET = 120_000

# Backoff before the single transient-fault retry in run_extraction. Short on
# purpose: this runs inside a user-facing tool call.
_EXTRACTION_RETRY_DELAY_SECONDS = 1.0


def _is_transient_extraction_error(error: Exception) -> bool:
    """True for faults worth one quick in-tool retry.

    Inherits the chat path's ``is_retryable_llm_error`` classification (5xx,
    timeouts, connection drops, and its 408/409/425 statuses) MINUS rate
    limits: on a CLIProxy route a 429 means a subscription quota window
    measured in hours, where retrying inside a tool call adds latency for
    nothing (#161: a user turn is worth the wait; a tool sub-call is not).
    The 429 exclusion checks status and text independently on purpose: the
    text guard stays correct even if the upstream predicate ever grows a
    rate-limit text marker.
    """
    from ..core.agent_results import extract_http_status_code
    from ..vendor.react_agent.nodes import is_retryable_llm_error

    if extract_http_status_code(error) == 429:
        return False
    text = str(error).casefold()
    if "rate limit" in text or "rate_limit" in text:
        return False
    return is_retryable_llm_error(error)


# Output budget for one extraction answer. Deliberately short: extraction
# returns only what the prompt asked for, and the #198 truncation flag tells the
# agent when a cut happened.
EXTRACTION_MAX_OUTPUT_TOKENS = 1500


def extraction_unset_error() -> str:
    """The `[Error]:` an extraction_prompt call returns when background is unset."""
    from ..core.background_llm import background_unset_error

    return background_unset_error(
        "extraction_prompt",
        "Call again without extraction_prompt to get the raw content.",
    )


def extraction_available() -> bool:
    """True when a background model is set, so extraction_prompt can run.

    Callers check this BEFORE fetching or reading, so an unset background
    costs no wasted fetch: the agent re-calls without extraction_prompt.
    """
    from ..config import get_settings
    from ..core.background_llm import background_configured

    return background_configured(get_settings())


def build_extraction_llm_config(settings):
    """The background route with extraction's output budget (seam for tests)."""
    from ..core.background_llm import build_background_llm_config

    return build_background_llm_config(
        settings, max_tokens=EXTRACTION_MAX_OUTPUT_TOKENS, request_timeout=90
    )


def run_extraction(content: str, prompt: str) -> ExtractionResult:
    """Read already-cleaned content with the secondary model and extract per the prompt.

    Returns ``ExtractionResult(text, model_name, truncated)``. On any failure
    ``text`` is an ``[Error]: ...`` string and ``model_name`` is empty.
    Callers check ``text.startswith("[Error]:")`` before rendering the model
    attribution, and render ``truncated`` beside it (see ExtractionResult).
    """
    import time

    from langchain_core.messages import HumanMessage, SystemMessage

    from ..config import get_settings
    from ..vendor.react_agent.providers import create_llm

    from ..core.background_llm import BackgroundModelNotConfigured

    config = None
    try:
        try:
            config = build_extraction_llm_config(get_settings())
        except BackgroundModelNotConfigured:
            return ExtractionResult(extraction_unset_error(), "")
        if not config.model:
            return ExtractionResult(extraction_unset_error(), "")
        llm = create_llm(config)
        instruction = prompt.strip() or "Summarize the key points of this content."
        messages = [
            SystemMessage(
                content=(
                    "You extract and summarize content. Be accurate and concise, "
                    "and use only the provided text."
                )
            ),
            HumanMessage(content=f"{instruction}\n\n---\nCONTENT:\n{content[:EXTRACTION_INPUT_CHAR_BUDGET]}"),
        ]
        # callbacks=[] severs this nested call from the parent agent's
        # astream_events stream, so the extraction lands ONLY in the tool result
        # and never leaks token-by-token into the live transcript (mirrors the
        # callbacks=[] isolation used for chat()-from-inside-a-tool in agent.py).
        # One deliberate retry on transient faults only; see
        # _is_transient_extraction_error for why 429 is excluded.
        result = None
        for attempt in (0, 1):
            try:
                result = llm.invoke(messages, config={"callbacks": []})
                break
            except Exception as invoke_error:
                if attempt == 0 and _is_transient_extraction_error(invoke_error):
                    logger.warning(
                        "run_extraction transient failure (%s); retrying once",
                        type(invoke_error).__name__,
                    )
                    time.sleep(_EXTRACTION_RETRY_DELAY_SECONDS)
                    continue
                raise
        text = getattr(result, "content", "")
        if isinstance(text, list):
            # Anthropic-style content blocks: keep text parts, tolerate None/non-dicts.
            parts: list[str] = []
            for part in text:
                value = part.get("text") if isinstance(part, dict) else part
                if value:
                    parts.append(str(value))
            text = " ".join(parts)
        text = (text or "").strip()
        if not text:
            return ExtractionResult("[Error]: Extraction model returned no content.", "")
        from ..vendor.react_agent.nodes import is_truncated_metadata

        # The response's own stop reason is the one deterministic witness of
        # an output-ceiling cut (#198): the text of a mid-table cut looks
        # complete, which is the whole defect.
        truncated = is_truncated_metadata(getattr(result, "response_metadata", None) or {})
        return ExtractionResult(text, (config.model or ""), truncated)
    except Exception as e:  # noqa: BLE001 - never leak provider URLs/keys from the exception text
        logger.error("run_extraction failed: %s", e, exc_info=True)
        detail = f"{type(e).__name__} (see server logs)"
        hint = ""
        try:
            # Shared canned CLIProxy copy, no URLs or keys (#148/#161): before
            # this, a documented quota-window condition surfaced as a bare
            # exception class name and read as a mystery provider bug.
            from ..core.agent_results import extract_http_status_code
            from ..core.llm_provider_utils import cliproxy_failure_hint

            hint = cliproxy_failure_hint(
                getattr(config, "base_url", None) or "",
                str(e),
                status_code=extract_http_status_code(e),
            )
        except Exception:  # noqa: BLE001 - the hint must never break error reporting
            hint = ""
        if hint:
            detail = f"{detail}. {hint}"
        return ExtractionResult(f"[Error]: Extraction step failed: {detail}", "")
