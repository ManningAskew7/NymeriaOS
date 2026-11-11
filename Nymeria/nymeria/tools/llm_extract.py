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

# The result type and the call itself are shared with every background call
# (core/background_llm.py); the extraction name stays for the tools that render
# its attribution, and the re-export keeps one import site for tool callers.
from ..core.background_llm import BackgroundResult as ExtractionResult
from ..core.background_llm import invoke_background as invoke_background

logger = logging.getLogger(__name__)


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

# Output budget for one extraction answer. Deliberately short: extraction
# returns only what the prompt asked for, and the #198 truncation flag tells the
# agent when a cut happened.
EXTRACTION_MAX_OUTPUT_TOKENS = 1500

# One extraction request's window, and the longest ONE ``run_extraction`` can
# take: ``invoke_background`` retries a transient fault (a timeout is one)
# once after a short pause, so a hung endpoint costs two windows. A caller
# that runs several extractions in one tool call budgets its own kill timeout
# from the second figure (web_fetch).
EXTRACTION_REQUEST_TIMEOUT = 90
EXTRACTION_MAX_SECONDS = 2 * EXTRACTION_REQUEST_TIMEOUT + 5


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
        settings,
        max_tokens=EXTRACTION_MAX_OUTPUT_TOKENS,
        request_timeout=EXTRACTION_REQUEST_TIMEOUT,
    )


def run_extraction(content: str, prompt: str) -> ExtractionResult:
    """Read already-cleaned content with the background model and extract per the prompt.

    Returns ``ExtractionResult(text, model_name, truncated)``. On any failure
    ``text`` is an ``[Error]: ...`` string and ``model_name`` is empty.
    Callers check ``text.startswith("[Error]:")`` before rendering the model
    attribution, and render ``truncated`` beside it (see ExtractionResult).
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    from ..config import get_settings
    from ..core.background_llm import BackgroundModelNotConfigured

    try:
        config = build_extraction_llm_config(get_settings())
    except BackgroundModelNotConfigured:
        return ExtractionResult(extraction_unset_error(), "")
    except Exception as e:  # noqa: BLE001 - a config fault is a tool error, not a crash
        logger.error("run_extraction config failed: %s", e, exc_info=True)
        return ExtractionResult(
            f"[Error]: Extraction step failed: {type(e).__name__} (see server logs)", ""
        )
    if not config.model:
        return ExtractionResult(extraction_unset_error(), "")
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
    return invoke_background(config, messages, label="Extraction")
