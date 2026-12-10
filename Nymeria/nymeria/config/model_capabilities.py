"""Model capability registry for Nymeria.

Fetches model capabilities dynamically from OpenRouter API. Unknown models
fall back to the bundled LiteLLM catalog (via pricing_table, offline), then
to the static lists in this module.
"""

import asyncio
import logging
import math
import re
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NamedTuple, Optional, Set, TypedDict

import httpx

if TYPE_CHECKING:
    from .pricing_table import CatalogCapabilities

logger = logging.getLogger(__name__)

TEXT_DOCUMENT_MIME_TYPES = {
    "text/plain",
    "text/markdown",
    "text/csv",
}

#: Word and Excel documents (the modern zip formats only; python-docx and
#: openpyxl cannot read the legacy .doc/.xls). The attachment sandbox
#: extracts both to text, so the model needs no file modality for them.
OFFICE_DOCUMENT_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

SUPPORTED_DOCUMENT_MIME_TYPES = (
    TEXT_DOCUMENT_MIME_TYPES | OFFICE_DOCUMENT_MIME_TYPES | {"application/pdf"}
)

EXTENSION_MIME_FALLBACKS = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


# ============================================================================
# Unified ModelInfo cache
# ============================================================================

@dataclass
class ModelInfo:
    """Unified model metadata from OpenRouter API."""

    id: str                                          # "anthropic/claude-sonnet-4"
    name: str = ""                                   # "Claude Sonnet 4"
    context_length: int = 0
    max_completion_tokens: Optional[int] = None
    input_modalities: Set[str] = field(default_factory=set)
    supported_parameters: Set[str] = field(default_factory=set)
    # Provider-published effort ladder (Anthropic /v1/models capabilities tree).
    # None means the provider reported nothing; the static family table applies.
    reasoning_efforts: Optional[tuple] = None
    default_temperature: Optional[float] = None
    default_top_p: Optional[float] = None
    default_frequency_penalty: Optional[float] = None
    pricing_prompt: Optional[float] = None           # USD per token
    pricing_completion: Optional[float] = None       # USD per token
    tokenizer: Optional[str] = None                  # "Claude", "GPT", "Llama3"
    # Provider-published attachment limits. None when the provider does not
    # report a per-model number; callers should fall back to the family table.
    max_images_per_request: Optional[int] = None
    max_image_bytes: Optional[int] = None
    max_image_dimension: Optional[int] = None  # long edge in pixels
    max_pdf_pages: Optional[int] = None
    max_total_attachment_bytes: Optional[int] = None


# Single unified cache: model_id (lowercase) -> ModelInfo
_model_cache: Dict[str, ModelInfo] = {}
_live_model_cache: Dict[str, ModelInfo] = {}
_cache_timestamp: float = 0
_cache_populated: bool = False
_cache_failure_timestamp: float = 0
_CACHE_TTL_SECONDS = 3600  # Refresh cache every hour
_CACHE_FAILURE_TTL_SECONDS = 60  # Avoid repeated sync fetches during outages
_cache_lock = threading.Lock()
_cache_refresh_lock = threading.Lock()

# Provider-rejection learning (see mark_model_input_unsupported): canonical
# model key -> wall-clock time the model was marked image/file-incapable. The
# mark is a self-correcting backstop, not a durable verdict, so it self-heals:
# an expired mark is evicted from the live cache on the next lookup so the model
# re-derives its real capability (a genuinely text-only model simply re-learns
# on its next rejected turn). This bounds the blast radius of a rare
# misclassified/transient rejection to the TTL instead of the process lifetime.
_input_unsupported_marks: Dict[str, float] = {}
_INPUT_UNSUPPORTED_MARK_TTL_SECONDS = 3600.0  # re-probe a marked model hourly

# Default context limits for common models (fallback when API unavailable)
# NOTE on the Claude rows below: 20 of the 23 are also derivable from
# _anthropic_family_context_limit, and this tier outranks it, so they are a
# deliberate override rather than dead weight. They are kept because the rule
# abstains on vendor-prefixed spellings (bedrock/anthropic.claude-opus-4-8,
# openrouter/anthropic/claude-opus-4-8) that these rows still answer through
# their bare candidate; deleting them drops those ids to the 128k default.
# The cost is that the rule alone cannot move a first-party window, so
# test_curated_claude_rows_agree_with_the_family_rule pins the two together and
# fails if a boundary change lands in only one of them.
DEFAULT_CONTEXT_LIMITS = {
    "anthropic/claude-3-opus": 200000,
    "anthropic/claude-3-sonnet": 200000,
    "anthropic/claude-3-haiku": 200000,
    "anthropic/claude-3.5-sonnet": 200000,
    "anthropic/claude-3.5-haiku": 200000,
    "anthropic/claude-sonnet-4": 200000,
    "anthropic/claude-opus-4": 200000,
    "anthropic/claude-opus-4-6": 1000000,
    "anthropic/claude-opus-4-7": 1000000,
    "anthropic/claude-opus-4-8": 1000000,
    "anthropic/claude-sonnet-4-6": 1000000,
    "anthropic/claude-sonnet-5": 1000000,
    "anthropic/claude-fable-5": 1000000,
    "anthropic/claude-mythos-5": 1000000,
    "claude-sonnet-4": 200000,
    "claude-opus-4": 200000,
    "claude-opus-4-6": 1000000,
    "claude-opus-4-7": 1000000,
    "claude-opus-4-8": 1000000,
    "claude-sonnet-4-6": 1000000,
    # 5-generation Claude models (fable/mythos/sonnet-5) postdate the bundled
    # LiteLLM catalog snapshot, so without curated entries they fell through
    # every tier to the 128k "_default" (which then clamped compaction
    # thresholds and looked exactly like a max-output leak; slim-dogfood
    # backlog #101 entry 18). All three are 1M-context models.
    "claude-sonnet-5": 1000000,
    "claude-fable-5": 1000000,
    "claude-mythos-5": 1000000,
    "openai/gpt-5.5": 1050000,
    "openai/gpt-5.5-pro": 1050000,
    "gpt-5.5": 1050000,
    "gpt-5.5-pro": 1050000,
    "gpt-5.5-2026-04-23": 1050000,
    "gpt-5.5-pro-2026-04-23": 1050000,
    "openai/gpt-5.4": 1050000,
    "openai/gpt-5.4-pro": 1050000,
    "gpt-5.4": 1050000,
    "gpt-5.4-pro": 1050000,
    "openai/gpt-5.4-mini": 400000,
    "openai/gpt-5.4-nano": 400000,
    "gpt-5.4-mini": 400000,
    "gpt-5.4-nano": 400000,
    "openai/gpt-5.3-codex": 400000,
    "openai/gpt-5.3-codex-spark": 128000,
    "gpt-5.3-codex": 400000,
    "gpt-5.3-codex-spark": 128000,
    "openai/gpt-5.2": 400000,
    "openai/gpt-5.2-codex": 400000,
    "gpt-5.2": 400000,
    "gpt-5.2-codex": 400000,
    "openai/gpt-5.1": 400000,
    "openai/gpt-5.1-codex": 400000,
    "openai/gpt-5.1-codex-mini": 400000,
    "openai/gpt-5.1-codex-max": 400000,
    "gpt-5.1": 400000,
    "gpt-5.1-codex": 400000,
    "gpt-5.1-codex-mini": 400000,
    "gpt-5.1-codex-max": 400000,
    "openai/gpt-5": 400000,
    "openai/gpt-5-mini": 400000,
    "openai/gpt-5-nano": 400000,
    "openai/gpt-5-codex": 400000,
    "openai/gpt-5-codex-mini": 400000,
    "gpt-5": 400000,
    "gpt-5-mini": 400000,
    "gpt-5-nano": 400000,
    "gpt-5-codex": 400000,
    "gpt-5-codex-mini": 400000,
    "openai/gpt-4o": 128000,
    "openai/gpt-4o-mini": 128000,
    "openai/gpt-4-turbo": 128000,
    "gpt-4o": 128000,
    "gpt-4o-mini": 128000,
    "google/gemini-1.5-pro": 1000000,
    "google/gemini-1.5-flash": 1000000,
    "google/gemini-2.0-flash": 1000000,
    "google/gemini-2.5-pro": 1000000,
    # BARE spellings of the vendor-prefixed rows above. Not redundant: candidate
    # generation synthesizes a vendor prefix for OpenAI-looking ids only, so a
    # bare `claude-3-opus` or `gemini-1.5-pro` never reaches its `anthropic/` or
    # `google/` row, and the family rule abstains on legacy version-first Claude
    # names. They used to be answered by the substring pass's reverse direction,
    # which was removed below because it is an over-claim mechanism; naming them
    # here is the honest way to keep the answer. Same values as their prefixed
    # twins, no new numbers.
    "claude-3-opus": 200000,
    "claude-3-sonnet": 200000,
    "claude-3.5-sonnet": 200000,
    "gemini-1.5-pro": 1000000,
    "gemini-1.5-flash": 1000000,
    "gemini-2.0-flash": 1000000,
    "gemini-2.5-pro": 1000000,
    # CLIProxy subscription defaults that no other tier answers. The bundled
    # LiteLLM catalog does carry moonshot and xai rows, but only under vendor
    # prefixes (moonshot/kimi-k2.5, xai/grok-4.3), and candidate generation
    # synthesizes a prefix for OpenAI-looking ids only, so the BARE ids these
    # subscriptions actually serve can never reach them (gap G3 in the
    # model-capability-resolution plan, where the general fix lives). Until
    # then they fell through to the 128k "_default", which capped
    # the compaction threshold at a HALF to a TWENTIETH of the real window.
    # These rows are that stopgap, named rather than derived. Each number is the
    # vendor's own
    # published context length (platform.kimi.ai, docs.x.ai), independently
    # matched by the proxy's channel definition; where the two disagreed we
    # trusted neither (see the model-capability-resolution plan).
    # Context windows only: xai documents 128000 as the max_completion_tokens
    # DEFAULT rather than a ceiling, and Moonshot publishes no output cap for
    # K2.5, so neither belongs in an output table.
    # Caveat carried deliberately: Moonshot states its coding-plan API is a
    # separate service and publishes no limits for it, so a subscription route
    # could serve less than 256k. The exposure is bounded because the
    # compaction trigger is min(operator threshold, this limit).
    "kimi-k2.5": 262144,
    "moonshot/kimi-k2.5": 262144,
    # 2026-08-07 kimi/grok pass: the newer kimi lineage and grok-4.5, from the
    # proxy's live model registry (models.json, hot-swapped every 3h) at the
    # audit date; source-audit-verified only, no live kimi/grok login observed
    # (the coding-plan caveat above applies to all kimi rows). kimi-k3-256k
    # MUST keep its own row: it is the smaller-window variant of kimi-k3, and
    # the substring pass resolves longest-known-name-first, so dropping it
    # would hand it k3's 1M (the over-claim direction). kimi-k2.7-code is the
    # SHORTEST alias on purpose (see grok-code-fast below): the substring pass
    # also answers kimi-k2.7-code-highspeed with this one row.
    "kimi-k2.6": 262144,
    "moonshot/kimi-k2.6": 262144,
    "kimi-k2.7-code": 262144,
    "moonshot/kimi-k2.7-code": 262144,
    "kimi-k3": 1048576,
    "moonshot/kimi-k3": 1048576,
    "kimi-k3-256k": 262144,
    "moonshot/kimi-k3-256k": 262144,
    "grok-4.3": 1000000,
    "xai/grok-4.3": 1000000,
    "grok-4.5": 500000,
    "xai/grok-4.5": 500000,
    "grok-composer-2.5-fast": 200000,
    "xai/grok-composer-2.5-fast": 200000,
    "grok-build-0.1": 256000,
    "xai/grok-build-0.1": 256000,
    # Same model under its published aliases. The SHORTEST alias is the key on
    # purpose: the substring pass matches a known name inside a longer requested
    # id, so this one row also answers grok-code-fast-1 and
    # grok-code-fast-1-0825, while a "-1" key would answer neither of the other
    # two.
    "grok-code-fast": 256000,
    "xai/grok-code-fast": 256000,
    # The antigravity channel's flash lineage (quality-suffixed live-pool ids
    # like gemini-3.6-flash-high/-low). No catalog row exists for 3.6 yet;
    # the bundled catalog answers 1,048,576 for every gemini-3 flash row it
    # does know (3-flash-preview, 3.5-flash), matching Google's published
    # flash-family window. SHORTEST alias on purpose (see grok-code-fast
    # above): this one row also answers the -high/-low/-extra-low suffixes.
    "gemini-3.6-flash": 1048576,
    "google/gemini-3.6-flash": 1048576,
    "_default": 128000,
}

# Length-desc ordering of the (non-default) entries for the substring fallback
# in get_context_limit. Precomputed once at import: the sort key never changes,
# so re-sorting on every cache-miss call is pure repeated work. Stable sort keeps
# the dict insertion order among equal-length keys, matching the prior inline sort.
_DEFAULT_CONTEXT_LIMITS_BY_LEN = sorted(
    ((name, limit) for name, limit in DEFAULT_CONTEXT_LIMITS.items() if name != "_default"),
    key=lambda item: len(item[0]),
    reverse=True,
)

_OPENAI_SNAPSHOT_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_CAPABILITY_SNAPSHOT_SUFFIX_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")
_REASONING_SUFFIX_RE = re.compile(r"\((?:none|minimal|low|medium|high|xhigh|max|off)\)$")


def _dedupe_preserving_order(values: List[str]) -> List[str]:
    seen = set()
    result = []
    for value in values:
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


def _looks_like_openai_model(model_id: str) -> bool:
    return model_id.startswith(("gpt-", "chatgpt-", "codex-")) or re.match(r"^o\d", model_id) is not None


def _strip_openai_snapshot_suffix(model_id: str) -> str:
    return _OPENAI_SNAPSHOT_SUFFIX_RE.sub("", model_id)


def _is_safe_cache_variant_match(requested: str, cached: str) -> bool:
    """Match OpenRouter-style variants without collapsing distinct model IDs.

    Variants such as ``:online`` share the same base model. Hyphenated names
    like ``gpt-5.4`` and ``gpt-5.4-mini`` are distinct models and must not be
    treated as prefix aliases.
    """
    return requested.startswith(f"{cached}:") or cached.startswith(f"{requested}:")


def _model_id_candidates(model_id: str) -> List[str]:
    """Return metadata lookup candidates for provider-qualified and bare IDs.

    CLIProxy's OpenAI-compatible endpoint exposes bare IDs such as ``gpt-5.5``,
    while OpenRouter metadata uses provider-qualified IDs like
    ``openai/gpt-5.5``. Generate both forms so runtime metadata remains useful
    even when the proxy's /v1/models response is intentionally minimal.
    """
    if not model_id:
        return []

    raw = _REASONING_SUFFIX_RE.sub("", model_id.strip().lower())
    if not raw:
        return []

    candidates = [raw]

    provider = ""
    bare = raw
    if "/" in raw:
        provider, bare = raw.split("/", 1)
        candidates.append(bare)

    stripped_raw = _strip_openai_snapshot_suffix(raw)
    stripped_bare = _strip_openai_snapshot_suffix(bare)
    candidates.extend([stripped_raw, stripped_bare])

    if _looks_like_openai_model(bare):
        candidates.append(f"openai/{bare}")
        candidates.append(f"openai/{stripped_bare}")
    elif provider == "openai" and _looks_like_openai_model(stripped_bare):
        candidates.append(f"openai/{stripped_bare}")

    return _dedupe_preserving_order(candidates)


def _without_provider_prefix(model_id: str) -> str:
    if "/" in model_id:
        return model_id.split("/", 1)[1]
    return model_id


def _runtime_cache_key(model_id: str) -> str:
    """Canonical key for the runtime model caches.

    The first lookup candidate (lowercased, reasoning suffix stripped), so the
    two writers into ``_live_model_cache`` agree: ``register_model_metadata``
    stores what a provider listing said, ``mark_model_input_unsupported`` stores
    what the provider actually rejected, and a mark must be able to find and be
    found by the registration for the same model. Falls back to a plain
    lowercase for ids that reduce to nothing.
    """
    candidates = _model_id_candidates(model_id)
    return candidates[0] if candidates else model_id.strip().lower()


def _capability_id_candidates(model_id: str) -> List[str]:
    """Return fallback capability candidates for provider-qualified and bare IDs."""
    candidates = _model_id_candidates(model_id)
    candidates.extend(_without_provider_prefix(candidate) for candidate in list(candidates))
    return _dedupe_preserving_order(candidates)


def _is_safe_capability_match(requested: str, known: str) -> bool:
    """Match exact IDs, OpenRouter variants, and immutable snapshots only."""
    if requested == known:
        return True

    if requested.startswith(f"{known}:"):
        return True

    if not requested.startswith(known):
        return False

    suffix = requested[len(known):]
    return bool(_CAPABILITY_SNAPSHOT_SUFFIX_RE.fullmatch(suffix))


def _safe_float(value, allow_zero: bool = False) -> Optional[float]:
    """Safely parse a pricing string or number to float."""
    if value is None:
        return None
    try:
        f = float(value)
        if allow_zero:
            return f if f >= 0 else None
        return f if f > 0 else None
    except (ValueError, TypeError):
        return None


# ============================================================================
# Per-family attachment-limit table
# ============================================================================
#
# Neither Anthropic's nor OpenAI's /v1/models endpoint reports per-model
# attachment count / size caps, so the cap table is hardcoded by family.
# Sources (research brief 2026-05-20):
#   Anthropic: platform.claude.com/docs/en/build-with-claude/vision +
#     /pdf-support. 100 images/request on 200K-context models, 5 MB inline
#     per image, 32 MB total request, 100 PDF pages on 200K context.
#   OpenAI: developers.openai.com/api/docs/guides/images-vision +
#     /pdf-files. ~1500 images/request, 512 MB total, 50 MB per file input.
#   Gemini: ai.google.dev/gemini-api. 3000 files/request, 100 MB inline,
#     1000 pages per PDF.
# Family matching is substring-based against the lowercased model id; the
# first matching family wins, so list more specific patterns first. Family rows
# override the defaults KEY BY KEY, so a row carries only what it genuinely
# changes (the stale-marker-list lesson below: a row repeating a default reads
# as if it differs).

# Safe long edge, in pixels, for one image sent as vision input.
#
# MEASURED 2026-08-17: a 1368x2088 browser screenshot, small in bytes and well
# inside every byte cap, ended the whole turn with an Anthropic 400: "At least
# one of the image dimensions exceed max allowed size for many-image requests:
# 2000 pixels". The higher 8000px ceiling applies only to requests carrying few
# images, and the image window's default IS the model's max-images cap (100 on
# Claude), so a replayed image can never assume it is in a small request. 2000
# is therefore the ceiling that always holds, and it is high enough to leave a
# 1080p capture, a phone photo in portrait, or a 2K screenshot untouched.
DEFAULT_MAX_IMAGE_DIMENSION = 2000

_DEFAULT_ATTACHMENT_LIMITS: Dict[str, Optional[int]] = {
    "max_images_per_request": 16,
    "max_image_bytes": 5 * 1024 * 1024,
    "max_image_dimension": DEFAULT_MAX_IMAGE_DIMENSION,
    "max_pdf_pages": 100,
    "max_total_bytes": 32 * 1024 * 1024,
}

_ATTACHMENT_LIMITS_BY_FAMILY: List[tuple[tuple[str, ...], Dict[str, Optional[int]]]] = [
    # All Claude models, modern and legacy. A 12-name 4.x tuple used to sit
    # above this row carrying byte-identical limits, so it never changed an
    # answer while reading as if it did, and every model released after it was
    # written (claude-opus-5, fable, mythos) was already served by this row.
    # Same stale-marker-list shape the version ordinal replaced elsewhere in
    # this file: if the 4.x profile ever genuinely diverges, add it back with
    # the numbers that differ.
    (
        ("claude-", "anthropic/"),
        {
            "max_images_per_request": 100,
            "max_image_bytes": 5 * 1024 * 1024,
            "max_pdf_pages": 100,
            "max_total_bytes": 32 * 1024 * 1024,
        },
    ),
    # OpenAI GPT-5 / 4.x / codex family.
    (
        ("gpt-5", "gpt-4o", "gpt-4.1", "chatgpt-", "codex-", "openai/"),
        {
            "max_images_per_request": 1500,
            "max_image_bytes": 20 * 1024 * 1024,
            # OpenAI does not publish a per-PDF page cap; per-file 50 MB cap
            # is enforced via max_image_bytes for file_input on Responses.
            "max_pdf_pages": None,
            "max_total_bytes": 512 * 1024 * 1024,
        },
    ),
    # Google Gemini.
    (
        ("gemini-", "google/"),
        {
            "max_images_per_request": 3000,
            "max_image_bytes": 20 * 1024 * 1024,
            "max_pdf_pages": 1000,
            "max_total_bytes": 100 * 1024 * 1024,
        },
    ),
]


def _resolve_attachment_limits(model_id: str) -> Dict[str, Optional[int]]:
    """Pattern-match a model id against the per-family attachment-limit table.

    A family row layers over the defaults rather than replacing them, so a key
    only a family diverges on (or a key added later) needs one entry, not one
    per row. An explicit ``None`` in a row still wins (OpenAI's max_pdf_pages).
    """
    limits = dict(_DEFAULT_ATTACHMENT_LIMITS)
    if not model_id:
        return limits
    lowered = model_id.lower()
    for patterns, family in _ATTACHMENT_LIMITS_BY_FAMILY:
        if any(p in lowered for p in patterns):
            limits.update(family)
            break
    return limits


# ============================================================================
# Reasoning-effort capability table
# ============================================================================
#
# Nymeria's reasoning-effort axis is a six-step scale. "off" means thinking is
# explicitly disabled (and wins over extended_thinking=True); None stays
# "unset/inherit" and never reaches these helpers. Per-model support is static
# family knowledge (research brief 2026-06): provider /models endpoints do not
# report effort ladders, so the table is hardcoded like the attachment limits
# above. Family matching is substring/pattern based on the lowercased model id
# with any CLIProxy effort suffix (e.g. "(xhigh)") stripped first.

EFFORT_LEVELS: tuple = ("off", "low", "medium", "high", "xhigh", "max")

_EFFORT_RANK: Dict[str, int] = {level: rank for rank, level in enumerate(EFFORT_LEVELS)}

# Unknown model/provider: assume the common ladder but nothing above "high".
_DEFAULT_REASONING_EFFORTS: tuple = ("off", "low", "medium", "high")

_OPENAI_GPT5_MINOR_RE = re.compile(r"gpt-5\.(\d+)")
_OPENAI_O_SERIES_RE = re.compile(r"^o\d")
_GROK_4_MINOR_RE = re.compile(r"grok-4(?:\.(\d+))?")


# The minor group is bounded to one or two digits AND may not be followed by a
# further digit, so it can never swallow an 8-digit snapshot date. Handling the
# date inside the pattern is the only robust option: an anchored pre-strip is
# defeated by any trailing decoration (":beta", "-v1:0", "(xhigh)"), and those
# forms reach this helper raw because providers.py passes config.model verbatim.
_ANTHROPIC_MODEL_VERSION_RE = re.compile(
    r"claude-(?:opus|sonnet|haiku)-(\d+)(?:[-.](\d{1,2})(?!\d))?"
)


def anthropic_model_version(model_text: str) -> Optional[tuple]:
    """Parse (major, minor) from a Claude model id, hyphen or dot separated.

    Matches the modern family-first naming only (claude-opus-4-8,
    claude-sonnet-4.6, claude-opus-5); legacy version-first ids
    (claude-3-5-sonnet) return None and take the legacy budget path. A
    missing minor parses as 0 so future major bumps land on the newest API
    shape instead of the legacy one.

    Dated snapshot ids are handled inside the pattern rather than by stripping,
    so arbitrary trailing decoration cannot defeat it. On a bare-major id the
    date used to be eaten by the minor group: ``claude-opus-4-20250514`` parsed
    as ``(4, 20250514)``, which compares ``>= (4, 7)`` and made
    ``_create_anthropic_llm`` treat the original Opus 4 / Sonnet 4 as the 4.7+
    API shape, suppressing ``temperature`` and selecting adaptive thinking
    instead of the budget-token path those models actually take. Dated ids with
    an explicit minor (``claude-sonnet-4-5-20250929``) were always fine, which
    is why this hid for so long.
    """
    match = _ANTHROPIC_MODEL_VERSION_RE.search((model_text or "").lower())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2) or 0))


# First generation using adaptive thinking instead of explicit budget tokens.
# Shared so the wire-shape gate in providers.py and the "adaptive" labels in the
# CLI header and thread overview cannot drift apart. Every one of those three
# sites reads THIS name: an inline (4, 6) at any of them re-opens the drift this
# constant exists to close.
ANTHROPIC_ADAPTIVE_THINKING_MIN_VERSION = (4, 6)

# First generation that rejects sampling parameters (temperature, top_p, top_k)
# and explicit thinking budgets. A SEPARATE axis from adaptive thinking above and
# from the hi-res image tier below, which share this value today by coincidence:
# 4.6 takes adaptive thinking while still accepting sampling params, so folding
# these into one constant would silently couple two independent wire rules.
ANTHROPIC_NO_SAMPLING_PARAMS_MIN_VERSION = (4, 7)

# First family-first generation whose thinking cannot be disabled:
# ``thinking: {type: "disabled"}`` 400s at every effort level (claude-opus-5-5,
# measured live through CLIProxy 2026-09-23). fable/mythos predate this ordinal
# and are always-on too. Ordinal rather than a name list so the next bump lands
# on the safe side: wrongly treating a model as always-on costs its "off" tier
# (it degrades to "low") and forces thinking on for threads that never asked
# for it (every turn pays for adaptive reasoning); wrongly treating one as
# disableable breaks structured output and any path that relies on it.
ANTHROPIC_THINKING_ALWAYS_ON_MIN_VERSION = (5, 5)


def anthropic_generation_at_least(model_text: str, minimum: tuple) -> bool:
    """True when a Claude id is at or above ``minimum`` (major, minor).

    The one predicate behind every "is this the newer Claude wire/behavior
    generation" question: the 4.7+ API shape in ``providers.py``, the hi-res
    image geometry below, and the adaptive-thinking labels in the CLI header and
    thread overview. Each of those was its own hardcoded name list, and all of
    them had already gone stale on claude-opus-5.

    fable and mythos always qualify: they postdate the ordinal scheme and share
    the newest surface, matching how ``_anthropic_reasoning_efforts`` treats
    them. An unparseable id is False, so legacy version-first names keep the
    older behavior.
    """
    text = (model_text or "").lower()
    if "fable" in text or "mythos" in text:
        return True
    version = anthropic_model_version(text)
    return version is not None and version >= minimum


def anthropic_thinking_always_on(model_text: str) -> bool:
    """True when a Claude model rejects disabled thinking (no "off" effort tier).

    Named so the effort ladder below, the wire shape in ``providers.py`` and the
    CLI header / thread overview labels all ask the same question: fable and
    mythos, plus every family-first id at or above
    ``ANTHROPIC_THINKING_ALWAYS_ON_MIN_VERSION``.
    """
    return anthropic_generation_at_least(model_text, ANTHROPIC_THINKING_ALWAYS_ON_MIN_VERSION)


# First version, per family, that writes "progress updates": a note the model
# writes for the user between tool calls can come back as its own signed
# ``thinking`` block carrying a server-written summary instead of as text
# (Anthropic's thinking guide, "Progress updates between tool calls": Fable 5 to
# 5.2, Mythos 5.1 and 5.2, Opus 5.5, Sonnet 5.5). Per family because the
# families did not gain it at one ordinal (Mythos 5 and the Mythos preview
# predate it), and Haiku is absent on purpose: Haiku 5.5 is not on the list.
# Ordinal within a family so the next bump lands here without an edit. The
# costs of a wrong guess are uneven: a model wrongly included has its notes
# capped at 200 characters and may be sent a ``display`` value it rejects with a
# 400; one wrongly excluded only keeps today's behavior.
_ANTHROPIC_PROGRESS_UPDATES_MIN_VERSION = {
    "fable": (5, 0),
    "mythos": (5, 1),
    "opus": (5, 5),
    "sonnet": (5, 5),
}

# Same bounded-minor shape as ``_ANTHROPIC_MODEL_VERSION_RE`` (a snapshot date
# must never parse as the minor), widened to the fable and mythos families,
# which that pattern does not read. The MAJOR is bounded the same way, and has
# to be: a legacy version-first id puts the snapshot date straight after the
# family (``claude-3-5-sonnet-20241022``, Bedrock's default model), and an
# unbounded major read that date as generation 20241022. No ``claude-`` anchor,
# so a bare ``fable-5-2`` still reads.
_ANTHROPIC_FAMILY_VERSION_RE = re.compile(
    r"(fable|mythos|opus|sonnet|haiku)-(\d{1,2})(?!\d)(?:[-.](\d{1,2})(?!\d))?"
)


def anthropic_writes_progress_updates(model_text: str) -> bool:
    """True when a Claude model can return a between-tool-calls note as a
    summarized ``thinking`` block (see the table above).

    A fact about the MODEL, whatever route serves it: the conversion happens
    at Anthropic, so a gateway or a cloud platform fronting the same model
    shows it too. Whether a route can ask for those notes separately
    (``thinking.display: "updates"``) is a narrower question the provider
    factory answers.
    """
    match = _ANTHROPIC_FAMILY_VERSION_RE.search((model_text or "").lower())
    if not match:
        return False
    minimum = _ANTHROPIC_PROGRESS_UPDATES_MIN_VERSION.get(match.group(1))
    if minimum is None:
        return False
    return (int(match.group(2)), int(match.group(3) or 0)) >= minimum


def _anthropic_reasoning_efforts(model_text: str) -> tuple:
    """Effort ladder for Claude models (direct Anthropic API shapes).

    Version-ordinal rules so newly released models land on the right shape
    without a table edit; exact ladders come from the live /v1/models
    capabilities tree when available (see _live_reasoning_efforts).
    """
    if anthropic_thinking_always_on(model_text):
        # Thinking cannot be disabled on these models; no "off" tier.
        return ("low", "medium", "high", "xhigh", "max")
    version = anthropic_model_version(model_text)
    if version is not None and version >= (4, 7):
        return EFFORT_LEVELS
    if version == (4, 6):
        # 4.6 adaptive supports max but has no xhigh tier.
        return ("off", "low", "medium", "high", "max")
    # Legacy budget-token path (4.5 and older): every tier maps to a budget.
    return EFFORT_LEVELS


def _openai_reasoning_efforts(model_text: str) -> tuple:
    """Effort ladder for OpenAI models (Responses/Chat Completions)."""
    minor_match = _OPENAI_GPT5_MINOR_RE.search(model_text)
    minor = int(minor_match.group(1)) if minor_match else None
    if "codex" in model_text:
        # Codex models cannot disable reasoning. xhigh ships on codex-max and
        # the gpt-5.2+ codex lineage (model pages list it for gpt-5.2-codex,
        # gpt-5.3-codex, gpt-5.5-codex); the mini/spark variants are not
        # documented with xhigh.
        has_xhigh = "codex-max" in model_text or (
            minor is not None
            and minor >= 2
            and "mini" not in model_text
            and "spark" not in model_text
        )
        if has_xhigh:
            return ("low", "medium", "high", "xhigh")
        return ("low", "medium", "high")
    if _OPENAI_O_SERIES_RE.match(model_text):
        # o-series accepts low/medium/high only. Omitting the reasoning
        # parameter lets the model reason at its default (medium), which
        # contradicts "off", so "off" is not in the ladder and the clamp
        # maps it to "low".
        return ("low", "medium", "high")
    if "gpt-5" in model_text and "-pro" in model_text:
        # Pro models reject the lower tiers outright. gpt-5-pro accepts only
        # "high"; the gpt-5.2-pro page lists medium/high/xhigh and later pro
        # releases follow that shape. None of them can disable reasoning.
        if minor is not None and minor >= 2:
            return ("medium", "high", "xhigh")
        return ("high",)
    if minor is not None:
        if minor >= 2:
            return ("off", "low", "medium", "high", "xhigh")
        return ("off", "low", "medium", "high")
    if "gpt-5" in model_text:
        # gpt-5 base lineage: "off" maps to effort "minimal" on the wire.
        return ("off", "low", "medium", "high")
    return _DEFAULT_REASONING_EFFORTS


def _google_reasoning_efforts(model_text: str) -> tuple:
    """Effort ladder for Gemini models.

    The serving registries (CLIProxy's gemini-cli and antigravity channels)
    validate thinking LEVELS strictly, a hard 400 rather than a clamp, and
    the 3.x pro ids accept low/high ONLY (verified in the CLIProxy registry
    for the gemini-cli previews and the antigravity -high/-low forms,
    2026-08-05); the flash lineage also accepts medium. "off" stays on the
    ladder even though 3.x+ cannot fully disable thinking. Per wire: the
    chat_completions path sends the explicit "none", which bypasses level
    validation (ModeNone) and floors to the lowest level with thoughts
    hidden; the native google path (antigravity default since 2026-08-07)
    pairs the floor level/budget with include_thoughts=False, since
    langchain's typed thinking_level has no "none". Same honest off, two
    spellings. Exotic variants (flash-image) carry narrower per-model sets
    this static ladder cannot know; a management-API-driven ladder is the
    complete fix (backlog #150, which also tracks whether Google's NATIVE
    surface accepts medium on 3.x pro, where the CLIProxy registries do
    not).
    """
    if "gemini-3" in model_text or "gemini-4" in model_text:
        if "flash" in model_text:
            return ("off", "low", "medium", "high")
        return ("off", "low", "high")
    # Gemini <= 2.5 thinking_budget: every tier maps to a budget value.
    return EFFORT_LEVELS


def _xai_reasoning_efforts(model_text: str) -> tuple:
    """Effort ladder for xAI Grok models.

    grok-4.3 is the only current lineage with a real "none" level (proxy
    registry + live models.json, 2026-08-07 xai channel audit), so only it
    advertises off. The rest of the reasoning-capable set (grok-4.5,
    grok-4.20-multi-agent, grok-3-mini) publishes low|medium|high with no
    disable: requesting off there floors to low on the wire, so advertising
    it would lie (same no-off precedent as Baseten). The plain grok-4.20
    ids declare no thinking config at all (effort is stripped silently), so
    only off is honest there. xhigh/minimal/max are hard 400s on the
    CLIProxy xai channel's openai-family surfaces, never a downgrade, so
    they stay off every grok ladder; the model(value) suffix remains the
    clamping escape hatch. One deliberate tension: grok-4.5's tiers are
    real for direct xAI and for v7.2.x proxies, but the pinned v7.1.61
    CLIProxy deletes its whole reasoning config (hardcoded allowlist), so
    effort there is display-only until the #151 upgrade; the catalog
    default stays grok-4.3 for exactly that reason (this ladder has no
    route context, so it describes the model, not the pinned proxy).
    """
    if "grok-3-mini" in model_text:
        return ("low", "medium", "high")
    if "grok-build" in model_text or "grok-composer" in model_text:
        # Both declare no thinking config on the live registry (and the
        # pinned proxy deletes their reasoning object before the POST), so
        # effort cannot be transmitted; only off is honest.
        return ("off",)
    minor_match = _GROK_4_MINOR_RE.search(model_text)
    if minor_match:
        minor = int(minor_match.group(1)) if minor_match.group(1) else 0
        if minor < 2:
            # grok-4 / grok-4-fast / grok-4.1-fast 400 on any reasoning_effort
            # value; the only honest tier is "off" (param omitted entirely).
            return ("off",)
        if minor == 20:
            # grok-4.20-multi-agent declares low|medium|high (no none); the
            # plain -reasoning/-non-reasoning ids declare no thinking config.
            if "multi-agent" in model_text:
                return ("low", "medium", "high")
            return ("off",)
        if minor >= 5:
            # grok-4.5+: low|medium|high, no none level.
            return ("low", "medium", "high")
    return ("off", "low", "medium", "high")


def _kimi_reasoning_efforts(model_text: str) -> tuple:
    """Effort ladder for Kimi models on level-based wires (CLIProxy kimi).

    The proxy's kimi registry declares levels low|high on every thinking
    model, k3 adds max, and zero (off) is allowed on the k2 thinking
    lineage but not on k2.7-code or k3 (live models.json, 2026-08-07 kimi
    channel audit). Unsupported levels CLAMP on this channel (cross-family
    validation), so this ladder is honesty, not 400-avoidance. Plain
    kimi-k2 has no thinking support at all: effort is stripped silently,
    so only off is honest. Direct Moonshot (provider moonshotai) keeps its
    binary thinking.type ladder via the partner arm, which resolves first;
    this arm answers the CLIProxy route, whose provider id is openai.
    Scope note: dispatch is model-keyed, so any other non-partner host
    serving a kimi id (groq, cerebras, deepinfra) also lands here; the
    same convention the grok and gemini arms already follow.
    """
    if "kimi-k3" in model_text:
        return ("low", "high", "max")
    if "kimi-k2.7" in model_text:
        return ("low", "high")
    if re.search(r"kimi-k2(-\d{4})?$", model_text) or (
        "kimi-k2" in model_text and "instruct" in model_text
    ):
        # kimi-k2, its dated variants and the Instruct spins: non-thinking,
        # effort is stripped upstream, so only off is honest. Deliberately
        # NARROW (review-caught 2026-08-07): Venice spells K2.5 as
        # "kimi-k2-5", and a broad dot-less "kimi-k2" test disabled
        # reasoning on a thinking model.
        return ("off",)
    return ("off", "low", "high")


# OpenRouter's unified reasoning config normalizes effort across models and
# accepts up to xhigh; "off" sends effort "none" so thinking is actively
# disabled rather than left at the upstream default.
_OPENROUTER_UNIFIED_LADDER: tuple = ("off", "low", "medium", "high", "xhigh")

# Partners whose wire carries only an on/off thinking toggle. "medium" is the
# single honest "on" tier (mirrors OpenRouter's enabled=true meaning medium).
_PARTNER_BINARY_THINKING: tuple = ("off", "medium")

# DeepSeek's V4 thinking contract: effort high|max (low/medium coerce to high,
# xhigh to max upstream); thinking.type=disabled turns it off.
_DEEPSEEK_V4_LADDER: tuple = ("off", "high", "max")


def _partner_wire_reasoning_efforts(
    provider_text: str,
    bare_model: str,
    provider_route: Optional[str] = None,
) -> Optional[tuple]:
    """Effort ladders for OpenAI-compatible partner providers (June 2026).

    These reflect what each partner's request builder can actually express on
    the wire, not the hosted model's family: advertising a tier the request
    cannot transmit would make the clamp and every "effective" display lie.
    Returns None for providers whose ladder is decided elsewhere.
    """
    if provider_text in {"vercel", "aihubmix"}:
        # Both speak the OpenRouter-style unified reasoning config.
        return _OPENROUTER_UNIFIED_LADDER
    if provider_text in {"fireworks-ai", "firepass"}:
        # reasoning_effort accepts none/low/medium/high/xhigh/max.
        return EFFORT_LEVELS
    if provider_text == "deepseek":
        return _DEEPSEEK_V4_LADDER
    if provider_text in {
        "alibaba",
        "alibaba-cn",
        "alibaba-coding-plan",
        "alibaba-coding-plan-cn",
        "qwen-oauth",
    }:
        # enable_thinking is a boolean; no level control on the compat path.
        return _PARTNER_BINARY_THINKING
    if provider_text in {"moonshotai", "moonshotai-cn"}:
        # thinking.type enabled|disabled only.
        return _PARTNER_BINARY_THINKING
    if provider_text == "togetherai":
        if "deepseek-v4" in bare_model:
            return _DEEPSEEK_V4_LADDER
        # reasoning.enabled boolean for everything else.
        return _PARTNER_BINARY_THINKING
    if provider_text == "novita-ai":
        # enable_thinking boolean.
        return _PARTNER_BINARY_THINKING
    if provider_text == "baseten":
        # Reasoning cannot be disabled on Baseten's thinking-default models;
        # reasoning_effort low/medium/high, plus xhigh on DeepSeek V4 Pro.
        if "deepseek-v4" in bare_model:
            return ("low", "medium", "high", "xhigh")
        return ("low", "medium", "high")
    if provider_text == "litellm":
        if provider_route == "anthropic_messages":
            # Native Claude shapes flow through _create_anthropic_llm; the
            # family ladder applies.
            return None
        # Unified reasoning_effort none|low|medium|high passthrough.
        return ("off", "low", "medium", "high")
    return None


def _live_reasoning_efforts(model_text: str) -> Optional[tuple]:
    """Peek provider-published effort ladders from the live runtime cache.

    Read-only: never triggers a network refresh, so the clamp hot path and
    offline tests stay deterministic. Populated today by the Anthropic
    /v1/models fetcher (capabilities.effort tree).
    """
    for candidate in _model_id_candidates(model_text):
        info = _live_model_cache.get(candidate)
        if info is not None and info.reasoning_efforts:
            return info.reasoning_efforts
    return None


def _cached_openrouter_reasoning_support(model_text: str) -> Optional[bool]:
    """Peek whether OpenRouter metadata says a model takes reasoning config.

    Returns None when no metadata is cached (never fetches). False means the
    catalog positively lists supported_parameters without "reasoning".
    """
    for cache in (_live_model_cache, _model_cache):
        for candidate in _model_id_candidates(model_text):
            info = cache.get(candidate)
            if info is not None and info.supported_parameters:
                return "reasoning" in info.supported_parameters
    return None


def supported_reasoning_efforts(
    provider: str,
    model: str,
    provider_route: Optional[str] = None,
) -> tuple:
    """Return the effort levels a provider/model pair supports, rank-ordered.

    Resolution order: OpenRouter unified ladder (catalog-aware), gpt-oss
    floor, partner wire ladders, live provider-published ladders (Anthropic
    capabilities tree), then static family-pattern knowledge. Unknown models
    fall back to the conservative ladder ("off", "low", "medium", "high").
    Never triggers a network fetch.
    """
    provider_text = (provider or "").strip().lower()
    model_text = _REASONING_SUFFIX_RE.sub("", (model or "").strip().lower())
    bare_model = _without_provider_prefix(model_text)

    if provider_text == "openrouter" and provider_route != "anthropic_messages":
        # Under the anthropic_messages route OpenRouter dispatches to
        # _create_anthropic_llm, which maps effort onto Anthropic thinking
        # budgets / output_config, not OpenRouter's unified ladder. Fall through
        # so an anthropic/* model resolves the Claude family ladder (mirrors how
        # litellm+anthropic_messages defers to the family below).
        if _cached_openrouter_reasoning_support(model_text) is False:
            # Catalog says this model takes no reasoning config at all.
            return ("off",)
        return _OPENROUTER_UNIFIED_LADDER
    if "gpt-oss" in bare_model:
        # gpt-oss (Groq, Ollama, Fireworks, etc.) cannot disable reasoning.
        return ("low", "medium", "high")
    partner = _partner_wire_reasoning_efforts(provider_text, bare_model, provider_route)
    if partner is not None:
        return partner
    if (
        provider_text == "anthropic"
        or "claude" in bare_model
        or "fable" in bare_model
        or "mythos" in bare_model
    ):
        live = _live_reasoning_efforts(model_text)
        if live:
            return live
        return _anthropic_reasoning_efforts(bare_model)
    if provider_text == "xai" or "grok" in bare_model:
        return _xai_reasoning_efforts(bare_model)
    if "kimi" in bare_model:
        # CLIProxy kimi threads carry provider "openai" with a kimi model
        # id; the moonshotai partner arm above never fires for them.
        return _kimi_reasoning_efforts(bare_model)
    if provider_text == "google" or "gemini" in bare_model:
        return _google_reasoning_efforts(bare_model)
    if provider_text == "openai" or _looks_like_openai_model(bare_model):
        return _openai_reasoning_efforts(bare_model)
    return _DEFAULT_REASONING_EFFORTS


def max_reasoning_effort(
    provider: str,
    model: str,
    provider_route: Optional[str] = None,
) -> str:
    """Return the highest-ranked effort level the provider/model supports."""
    supported = supported_reasoning_efforts(provider, model, provider_route)
    return max(supported, key=lambda level: _EFFORT_RANK[level])


def clamp_reasoning_effort(
    provider: str,
    model: str,
    effort: str,
    provider_route: Optional[str] = None,
) -> str:
    """Clamp a requested effort level onto the provider/model's ladder.

    Rules (in order):
    - Supported as requested: returned unchanged.
    - Requested at or above the model's highest tier: the model's highest tier
      (an over-ask means "most thinking available", e.g. xhigh on an Anthropic
      4.6 model clamps UP to max).
    - Unsupported mid-ladder or below-floor (e.g. "off" on a model that cannot
      disable thinking): the next supported tier above the request.

    Unknown tokens are returned unchanged; the provider factories keep their
    defensive ``.get(effort, default)`` fallbacks.
    """
    requested = str(effort or "").strip().lower()
    if requested not in _EFFORT_RANK:
        return requested

    supported = supported_reasoning_efforts(provider, model, provider_route)
    if requested in supported:
        return requested

    requested_rank = _EFFORT_RANK[requested]
    supported_ranks = sorted(_EFFORT_RANK[level] for level in supported)
    if requested_rank >= supported_ranks[-1]:
        return EFFORT_LEVELS[supported_ranks[-1]]
    for rank in supported_ranks:
        if rank > requested_rank:
            return EFFORT_LEVELS[rank]
    return EFFORT_LEVELS[supported_ranks[0]]


def _fetch_openrouter_models() -> Dict[str, ModelInfo]:
    """Fetch model metadata from OpenRouter API and populate unified cache."""
    try:
        response = httpx.get(
            "https://openrouter.ai/api/v1/models",
            timeout=10.0
        )
        response.raise_for_status()
        data = response.json()

        cache: Dict[str, ModelInfo] = {}
        for model in data.get("data", []):
            model_id = model.get("id", "")
            if not model_id:
                continue

            model_key = model_id.lower()
            architecture = model.get("architecture", {})
            top_provider = model.get("top_provider", {})
            pricing = model.get("pricing", {})

            # Supported parameters
            supported_params = set()
            raw_params = model.get("supported_parameters") or []
            if isinstance(raw_params, list):
                supported_params = {str(p) for p in raw_params}

            # Default parameters
            default_params = model.get("default_parameters", {}) or {}

            # Max completion tokens
            max_completion = top_provider.get("max_completion_tokens")
            if not (max_completion and isinstance(max_completion, int)):
                max_completion = None

            info = ModelInfo(
                id=model_id,
                name=model.get("name", model_id),
                context_length=model.get("context_length", 0) or 0,
                max_completion_tokens=max_completion,
                input_modalities=set(architecture.get("input_modalities") or []),
                supported_parameters=supported_params,
                default_temperature=_safe_float(default_params.get("temperature"), allow_zero=True),
                default_top_p=_safe_float(default_params.get("top_p"), allow_zero=True),
                default_frequency_penalty=_safe_float(default_params.get("frequency_penalty"), allow_zero=True),
                pricing_prompt=_safe_float(pricing.get("prompt")),
                pricing_completion=_safe_float(pricing.get("completion")),
                tokenizer=architecture.get("tokenizer"),
            )

            cache[model_key] = info

        logger.info(f"Fetched metadata for {len(cache)} models from OpenRouter")
        return cache

    except Exception as e:
        logger.warning(f"Failed to fetch OpenRouter models: {e}")
        return {}


def _fetch_anthropic_models(
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, ModelInfo]:
    """Fetch model metadata from Anthropic /v1/models (or CLIProxy passthrough).

    Anthropic's response includes ``capabilities.image_input.supported`` and
    ``capabilities.pdf_input.supported`` per model, which lets the agent decide
    natively whether a Claude model accepts attachments rather than relying on
    the static fallback table. The endpoint requires an API key; if the env
    doesn't have one, the call is a no-op.
    """
    import os as _os

    if api_key is None:
        api_key = _os.environ.get("ANTHROPIC_API_KEY", "")
    if base_url is None:
        configured_base = _os.environ.get("LLM_BASE_URL", "").strip()
        configured_provider = _os.environ.get("LLM_PROVIDER", "").strip().lower()
        if configured_provider == "anthropic" and configured_base:
            base_url = configured_base.rstrip("/")
        else:
            base_url = "https://api.anthropic.com"

    if not api_key:
        logger.debug("Skipping Anthropic /v1/models fetch — no api key configured")
        return {}

    url = f"{base_url}/v1/models"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    try:
        response = httpx.get(url, headers=headers, timeout=10.0)
        response.raise_for_status()
        data = response.json()
    except Exception as e:
        logger.warning(f"Failed to fetch Anthropic models from {url}: {e}")
        return {}

    cache: Dict[str, ModelInfo] = {}
    for model in data.get("data", []):
        model_id = model.get("id") or ""
        if not model_id:
            continue

        capabilities_obj = model.get("capabilities") or {}
        input_modalities: Set[str] = {"text"}
        image_reported = "image_input" in capabilities_obj
        pdf_reported = "pdf_input" in capabilities_obj
        if (capabilities_obj.get("image_input") or {}).get("supported"):
            input_modalities.add("image")
        if (capabilities_obj.get("pdf_input") or {}).get("supported"):
            input_modalities.add("file")
        # Some Anthropic-compatible gateways (notably CLIProxy) return /v1/models
        # without a capabilities block. Do NOT assert text-only in that case: it
        # would mark every vision-capable Claude model as non-vision in the live
        # cache (which is authoritative over the static fallback) and silently
        # disable all image input. Defer to the fallbacks for any modality the
        # provider did not explicitly report; their terminal default is now
        # OPTIMISTIC (vision/document unless a non-visual model type), so a
        # brand-new multimodal slug this proxy omits is not marked vision-blind.
        if not image_reported and _vision_fallback(model_id):
            input_modalities.add("image")
        if not pdf_reported and _documents_fallback(model_id):
            input_modalities.add("file")
        reasoning_efforts = parse_anthropic_reasoning_capabilities(capabilities_obj)

        context_length = int(model.get("max_input_tokens") or 0)
        # Anthropic names the output ceiling ``max_tokens`` on the model object:
        # the same name as the request parameter it bounds. There is NO
        # ``max_output_tokens`` field in the API, so reading that name silently
        # resolved to None for every model and this tier never learned a single
        # cap (the fallthrough to the catalog tier hid it). ``max_output_tokens``
        # is kept only as a secondary alias for Anthropic-compatible gateways
        # that invent the friendlier name.
        max_output = model.get("max_tokens")
        if max_output is None:
            max_output = model.get("max_output_tokens")
        max_completion_tokens = (
            int(max_output) if isinstance(max_output, (int, float)) and max_output > 0 else None
        )

        family_limits = _resolve_attachment_limits(model_id)

        info = ModelInfo(
            id=model_id,
            name=model.get("display_name") or model.get("name") or model_id,
            context_length=context_length,
            max_completion_tokens=max_completion_tokens,
            input_modalities=input_modalities,
            reasoning_efforts=reasoning_efforts,
            max_images_per_request=family_limits.get("max_images_per_request"),
            max_image_bytes=family_limits.get("max_image_bytes"),
            max_image_dimension=family_limits.get("max_image_dimension"),
            max_pdf_pages=family_limits.get("max_pdf_pages"),
            max_total_attachment_bytes=family_limits.get("max_total_bytes"),
        )
        cache[model_id.lower()] = info

    logger.info(f"Fetched metadata for {len(cache)} models from Anthropic")
    return cache


def parse_anthropic_reasoning_capabilities(capabilities: Any) -> Optional[tuple]:
    """Extract a rank-ordered effort ladder from an Anthropic capabilities tree.

    Anthropic's /v1/models response carries per-effort-level support booleans
    (``capabilities.effort.<level>.supported``) plus thinking-type flags
    (``capabilities.thinking.types.<type>.supported``). "off" is derived from
    the ``disabled`` thinking type since it never appears in the effort tree.
    Returns None when the response has no effort tree (older proxies, missing
    capabilities) so the static family table applies.
    """
    if not isinstance(capabilities, dict):
        return None
    effort_tree = capabilities.get("effort")
    if not isinstance(effort_tree, dict) or not effort_tree:
        return None
    levels = {
        level
        for level in EFFORT_LEVELS
        if isinstance(effort_tree.get(level), dict)
        and effort_tree[level].get("supported")
    }
    if not levels:
        return None
    thinking_types = (capabilities.get("thinking") or {}).get("types")
    if isinstance(thinking_types, dict) and (
        (thinking_types.get("disabled") or {}).get("supported")
    ):
        levels.add("off")
    return tuple(level for level in EFFORT_LEVELS if level in levels)


def refresh_anthropic_models(
    *,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> int:
    """Fetch Anthropic /v1/models and merge into the live cache.

    Intended to be called once at agent startup when ``LLM_PROVIDER=anthropic``
    (direct or via CLIProxy). Safe to call repeatedly. Returns the number of
    models registered. The merge writes to the runtime live cache so a later
    OpenRouter refresh does not overwrite the Anthropic capability bits.
    """
    fetched = _fetch_anthropic_models(base_url=base_url, api_key=api_key)
    if not fetched:
        return 0
    with _cache_lock:
        for key, info in fetched.items():
            _live_model_cache[key] = info
            # Seed _model_cache too so prefix lookups during the next
            # OpenRouter refresh cycle still see Anthropic data.
            _model_cache.setdefault(key, info)
    return len(fetched)


# ============================================================================
# Provider cap probe
# ============================================================================
#
# Why this exists. Every other tier depends on someone having written the
# model down in advance: the provider's own /models response, a curated table,
# or the vendored community catalog. All three fail on a model newer than the
# data, and a metadata-blind gateway (CLIProxy's /v1/models returns a bare
# ``{id, object, created, owned_by}`` list; OpenAI's is the same shape) fails
# on every model, forever, no matter how well maintained the catalogs are.
#
# The provider itself always knows. An over-limit ``max_tokens`` is rejected
# with a message that names the real ceiling, and the rejection happens BEFORE
# inference, so asking costs nothing. This is the only tier that was correct
# about every model measured, including ones absent from every catalog.

# Discovered ceilings keyed by "<base_url>|<model>". A cached None is a
# negative result (the probe ran and learned nothing), so a gateway that does
# not speak this dialect is asked at most once per failure TTL rather than on
# every LLM construction.
_probe_cache: Dict[str, Optional[int]] = {}
_probe_cache_ts: Dict[str, float] = {}
_PROBE_TTL_SECONDS = 24 * 60 * 60
_PROBE_FAILURE_TTL_SECONDS = 15 * 60

# A negative result comes in two kinds, and only one earns the long TTL above.
# DEFINITIVE: the endpoint answered and the answer was not the documented
# rejection (it accepted the request, or refused it in other words). Asking
# again soon learns nothing. TRANSIENT: the endpoint could not answer at all
# (the connection failed or timed out, or it came back 5xx/429/408). That says
# nothing about the dialect, so it is retried after this short window,
# doubling per consecutive transient failure and capped at the long TTL.
#
# Measured 2026-12-08 (local slim): a scheduled TODO started a turn 9 s before
# the native CLIProxy was listening. The refused connection was cached for the
# full 15 minutes, and all 52 resolutions in that window (three turns) fell to
# langchain-anthropic's 4096 while the proxy sat ready.
#
# The backoff is load-bearing, do not replace it with a flat short TTL:
# ``nodes._warm_max_output_ceiling`` runs the BLOCKING probe before each LLM
# call, so an endpoint that hangs until the timeout would otherwise delay a
# turn every 30 s for as long as it stayed down. With doubling, an outage
# costs about six probes in its first 16 minutes (two before this split) and
# then settles at one per long TTL, the rate the single TTL always allowed.
_PROBE_TRANSIENT_RETRY_SECONDS = 30
# 501 is the one 5xx that IS a verdict (the endpoint does not implement this).
_PROBE_TRANSIENT_STATUS_CODES = frozenset({408, 429})
_PROBE_DEFINITIVE_5XX_STATUS_CODES = frozenset({501})
# Consecutive transient failures per key. Absent means the last result was a
# ceiling or a definitive negative; every cache write sets or clears it, so it
# can never describe a stale entry. While it is set, the entry (a None, or the
# last known ceiling kept through the outage) stands only until the retry.
_probe_transient_streak: Dict[str, int] = {}
# A streak describes ONE outage. Failures further apart than this are separate
# outages, so a process that sat idle after a bad evening does not greet the
# next morning's restart race with the fully backed-off wait.
_PROBE_STREAK_MEMORY_SECONDS = 2 * _PROBE_FAILURE_TTL_SECONDS

# Keys with a background warm already running, so N concurrent turns that all
# miss the cache spawn one thread between them rather than one thread each.
_probe_inflight: Set[str] = set()

# Anthropic's rejection, verbatim:
#   "max_tokens: 99999999 > 128000, which is the maximum allowed number of
#    output tokens for claude-sonnet-5"
_MAX_TOKENS_CEILING_RE = re.compile(
    r">\s*(\d[\d_]*)\s*,?\s*which is the maximum allowed number of output tokens",
    re.IGNORECASE,
)

# Chosen to exceed any plausible real ceiling so the request is always refused.
# Note ``max_tokens`` is a ceiling and not an allocation: in the pathological
# case where a provider ACCEPTS this, the model answers the one-word prompt and
# stops at end_turn, costing a handful of tokens rather than the full budget.
_PROBE_REQUEST_MAX_TOKENS = 99_999_999


def _probe_cache_key(model_id: str, base_url: str) -> str:
    return f"{base_url.rstrip('/')}|{model_id.strip().lower()}"


def _probe_retry_delay(transient_streak: int) -> float:
    """Wait before re-asking after ``transient_streak`` failures in a row."""
    # Clamp the exponent: the streak is unbounded across a long outage.
    doublings = min(max(transient_streak, 1) - 1, 16)
    return min(
        _PROBE_FAILURE_TTL_SECONDS,
        _PROBE_TRANSIENT_RETRY_SECONDS * (2**doublings),
    )


def _probe_cached(key: str) -> tuple[bool, Optional[int]]:
    """Read the probe cache. Returns (hit, ceiling); a hit can carry None.

    The one place a cache entry's lifetime is decided.
    """
    now = time.time()
    with _cache_lock:
        if key not in _probe_cache:
            return False, None
        cached = _probe_cache[key]
        age = now - _probe_cache_ts.get(key, 0.0)
        streak = _probe_transient_streak.get(key, 0)
        if streak > 0:
            ttl = _probe_retry_delay(streak)
        elif cached is not None:
            ttl = _PROBE_TTL_SECONDS
        else:
            ttl = _PROBE_FAILURE_TTL_SECONDS
        if age > ttl:
            return False, None
        return True, cached


def _warm_probe_in_background(
    model_id: str, *, base_url: str, api_key: str, timeout: float
) -> None:
    """Run the blocking probe on a throwaway thread, once per key at a time."""
    key = _probe_cache_key(model_id, base_url)
    with _cache_lock:
        if key in _probe_inflight:
            return
        _probe_inflight.add(key)

    def _run() -> None:
        try:
            _probe_max_output_tokens_blocking(
                model_id, base_url=base_url, api_key=api_key, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"background max_tokens probe failed for {model_id}: {exc}")
        finally:
            with _cache_lock:
                _probe_inflight.discard(key)

    threading.Thread(
        target=_run, name=f"probe-max-tokens-{model_id}", daemon=True
    ).start()


def probe_max_output_tokens(
    model_id: str,
    *,
    base_url: str,
    api_key: str,
    timeout: float = 8.0,
) -> Optional[int]:
    """Loop-safe front door to the provider ceiling probe.

    THE POINT OF THIS WRAPPER: the probe is blocking ``httpx`` I/O, and its
    callers (the Anthropic LLM factory, and the streaming opt-up in
    ``nodes.py``) both run on the API's asyncio loop. Calling the blocking body
    from there stalls EVERY request in the process for up to ``timeout``
    seconds, and the failure TTL is short, so an endpoint that simply does not
    speak this dialect would re-stall the loop every 15 minutes forever. Both
    call sites were measured doing exactly that before this split existed.

    So: a cache hit answers inline on any thread. A miss on a thread with a
    running loop NEVER blocks it; it kicks off a background warm and reports
    "unknown" for this turn, which costs that one turn the opt-up and nothing
    else. Off-loop callers (and the background warm itself) take the blocking
    path and populate the cache for everyone.
    """
    if not model_id or not base_url or not api_key:
        return None

    key = _probe_cache_key(model_id, base_url)
    hit, cached = _probe_cached(key)
    if hit:
        return cached

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _probe_max_output_tokens_blocking(
            model_id, base_url=base_url, api_key=api_key, timeout=timeout
        )

    _warm_probe_in_background(
        model_id, base_url=base_url, api_key=api_key, timeout=timeout
    )
    return None


def _probe_max_output_tokens_blocking(
    model_id: str,
    *,
    base_url: str,
    api_key: str,
    timeout: float = 8.0,
) -> Optional[int]:
    """Ask the provider for ``model_id``'s real output ceiling.

    Sends a deliberately over-limit ``max_tokens`` and reads the ceiling out of
    the ``invalid_request_error``. Returns None when the endpoint does not
    speak this dialect, which is a normal outcome, not an error: the caller
    falls through to the next tier.

    Cached per (base_url, model) so the network cost is once per TTL, not once
    per LLM construction. Fails soft on every unexpected shape: only a 4xx
    carrying the documented message is trusted, so a 200, a 5xx, an auth
    failure, or a reworded error all resolve to None rather than to a wrong
    number. How long that None stands depends on whether the endpoint answered
    at all (see ``_PROBE_TRANSIENT_RETRY_SECONDS``).
    """
    if not model_id or not base_url or not api_key:
        return None

    key = _probe_cache_key(model_id, base_url)
    # Read BEFORE the cache: a write by another probe after this read then
    # always carries a timestamp >= started, which is how a race is spotted
    # below. (An equal timestamp written before the read would have been a
    # fresh hit, so a coarse clock cannot fake one.)
    started = time.time()
    hit, cached = _probe_cached(key)
    if hit:
        return cached

    ceiling: Optional[int] = None
    # Why the endpoint could not answer; empty once it has answered anything.
    transient = ""
    response = None
    try:
        response = httpx.post(
            f"{base_url.rstrip('/')}/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model_id,
                "max_tokens": _PROBE_REQUEST_MAX_TOKENS,
                "messages": [{"role": "user", "content": "hi"}],
            },
            timeout=timeout,
        )
    except Exception as exc:
        # Refused, timed out, reset, unresolved: no verdict on the dialect.
        # Anything else that raises (a malformed URL, an unsupported scheme)
        # will raise the same way in 30 s, so it stays a definitive negative.
        if isinstance(exc, httpx.TransportError) and not isinstance(
            exc, httpx.UnsupportedProtocol
        ):
            transient = type(exc).__name__
        logger.debug(f"max_tokens probe failed for {model_id}: {exc}")

    if response is not None:
        try:
            status = int(response.status_code)
            if (
                status >= 500 and status not in _PROBE_DEFINITIVE_5XX_STATUS_CODES
            ) or status in _PROBE_TRANSIENT_STATUS_CODES:
                # The server (or a gateway with no auth loaded, CLIProxy's 503
                # auth_unavailable) failed or throttled: not a verdict either.
                transient = f"HTTP {status}"
            elif 400 <= status < 500:
                # Only a client-side rejection carries the ceiling. Anything
                # else means the endpoint does not validate this the way we
                # expect.
                message = ""
                try:
                    payload = response.json()
                    error = payload.get("error")
                    if isinstance(error, dict):
                        message = str(error.get("message") or "")
                    elif isinstance(error, str):
                        message = error
                except ValueError:
                    message = response.text or ""
                match = _MAX_TOKENS_CEILING_RE.search(message)
                if match:
                    parsed = int(match.group(1).replace("_", ""))
                    if parsed > 0:
                        ceiling = parsed
        except Exception as exc:
            # The endpoint answered in a shape nobody expected: definitive.
            logger.debug(f"max_tokens probe unreadable for {model_id}: {exc}")

    result = ceiling
    retry_in = 0.0
    with _cache_lock:
        previous = _probe_cache.get(key)
        previous_ts = _probe_cache_ts.get(key, 0.0)
        # Another probe for this key finished while this one was on the wire
        # (two turns warming at once, or a warm racing the background thread).
        raced = key in _probe_cache and previous_ts >= started
        if ceiling is None and raced and (previous is not None or transient):
            # Never overwrite a ceiling a concurrent probe just learned. And a
            # probe that could not reach the endpoint adds nothing to what the
            # other one recorded: one outage seen twice is still one failure
            # (counting both would double the wait before the first retry).
            return previous
        if ceiling is None and transient:
            streak = _probe_transient_streak.get(key, 0)
            if started - previous_ts > _PROBE_STREAK_MEMORY_SECONDS:
                streak = 0
            streak += 1
            _probe_transient_streak[key] = streak
            retry_in = _probe_retry_delay(streak)
            # Keep serving the last known ceiling through the outage (an
            # entry past its long TTL whose re-check hit a blip): a ceiling
            # does not stop being true because the endpoint is unreachable,
            # and dropping it would put the model back on 4096 until the
            # retry. The streak bounds how long it stands unverified.
            result = previous
        else:
            _probe_transient_streak.pop(key, None)
        _probe_cache[key] = result
        _probe_cache_ts[key] = time.time()

    if ceiling:
        logger.info(
            f"[LLM] Probed provider for {model_id} output ceiling: {ceiling} "
            f"(no catalog tier knew this model)"
        )
    elif retry_in:
        # WARNING, and bounded by the backoff: without a last known ceiling,
        # every resolution for the model falls back to the client library
        # default until a retry succeeds.
        standing = (
            f"keeping the last known ceiling {result}"
            if result
            else "until it succeeds the model's output ceiling is unknown"
        )
        logger.warning(
            f"[LLM] Output-ceiling probe for {model_id} got no answer "
            f"({transient}); retrying in {int(retry_in)}s, {standing}."
        )
    return result


def _ensure_cache() -> Dict[str, ModelInfo]:
    """Ensure cache is populated and not stale."""
    global _model_cache, _cache_timestamp, _cache_populated, _cache_failure_timestamp

    now = time.time()
    with _cache_lock:
        if _cache_populated and (now - _cache_timestamp) <= _CACHE_TTL_SECONDS:
            return _model_cache
        if (
            _cache_failure_timestamp
            and (now - _cache_failure_timestamp) <= _CACHE_FAILURE_TTL_SECONDS
        ):
            return _model_cache

    with _cache_refresh_lock:
        now = time.time()
        with _cache_lock:
            if _cache_populated and (now - _cache_timestamp) <= _CACHE_TTL_SECONDS:
                return _model_cache
            if (
                _cache_failure_timestamp
                and (now - _cache_failure_timestamp) <= _CACHE_FAILURE_TTL_SECONDS
            ):
                return _model_cache

        result = _fetch_openrouter_models()
        with _cache_lock:
            if result:
                _model_cache = {**result, **_model_cache}
                _cache_timestamp = time.time()
                _cache_populated = True
                _cache_failure_timestamp = 0
            else:
                _cache_failure_timestamp = time.time()

            return _model_cache


def _prune_expired_input_marks(candidates: List[str]) -> None:
    """Evict any provider-rejection mark (see mark_model_input_unsupported) whose
    TTL has lapsed, so the model re-derives its real capability on this lookup.

    Fast no-op in the overwhelmingly common case (no model has ever been marked).
    Only prunes the candidate keys for this lookup, under the cache lock.
    """
    if not _input_unsupported_marks:
        return
    now = time.time()
    with _cache_lock:
        for candidate in candidates:
            marked_at = _input_unsupported_marks.get(candidate)
            if marked_at is None:
                continue
            if now - marked_at > _INPUT_UNSUPPORTED_MARK_TTL_SECONDS:
                _input_unsupported_marks.pop(candidate, None)
                _live_model_cache.pop(candidate, None)


def _lookup_model(model_id: str) -> Optional[ModelInfo]:
    """Look up a model by ID with prefix-match fallback."""
    if not model_id:
        return None

    candidates = _model_id_candidates(model_id)
    _prune_expired_input_marks(candidates)

    # Runtime /models responses from the selected provider are authoritative
    # for that exact provider, and this lookup avoids an OpenRouter fetch when
    # live metadata was just registered for context-window stats.
    for candidate in candidates:
        if candidate in _live_model_cache:
            return _live_model_cache[candidate]

    # Snapshot the live cache before iterating: a concurrent turn can insert a
    # new key here (mark_model_input_unsupported runs on the send-time hot path),
    # which would otherwise raise "dictionary changed size during iteration".
    for cached_id, info in list(_live_model_cache.items()):
        if any(_is_safe_cache_variant_match(candidate, cached_id) for candidate in candidates):
            return info

    cache = _ensure_cache()

    # Direct and provider-alias matches
    for candidate in candidates:
        if candidate in cache:
            return cache[candidate]

    # Prefix matching (e.g., "anthropic/claude-3-sonnet" matches "anthropic/claude-3-sonnet:beta").
    # Snapshotted for the same reason as the live cache above: register_model_metadata
    # inserts new keys here from other threads, and this walk holds no lock.
    for cached_id, info in list(cache.items()):
        if any(_is_safe_cache_variant_match(candidate, cached_id) for candidate in candidates):
            return info

    return None


def _check_modality(model_id: str, modality: str) -> Optional[bool]:
    """Check if a model supports a specific input modality."""
    if not model_id:
        return False

    info = _lookup_model(model_id)
    if info is None:
        return None  # Unknown model
    if not info.input_modalities:
        # Cached entry carrying no modality data at all. This is "unknown", not
        # "supports nothing": ModelInfo defaults the field to an empty set, so
        # ANY registration that omits modalities (a bare gateway /v1/models
        # listing, a context-length-only probe) minted an entry that answered a
        # definite False for every modality. Because the live cache outranks the
        # curated tables and the optimistic fallback, opening the model picker
        # was enough to disable image and file input for every CLIProxy model
        # for the life of the process. Returning None lets the fallbacks answer.
        return None

    return modality in info.input_modalities


# ============================================================================
# Fallback static lists (used when API is unavailable)
# ============================================================================

# Capability flags. ``document`` is a subset of ``vision`` for every model in the
# tables below (a document-capable model is always vision-capable), so each model
# is either vision-only or vision+document.
_VISION = frozenset({"vision"})
_VISION_DOCUMENT = frozenset({"vision", "document"})

# Canonical per-provider capability tables: each model is listed ONCE by its
# provider-bare, dotted id (e.g. "claude-opus-4.6", "gpt-5.5", "gemini-2.5-pro")
# mapped to its capability flags. The runtime id-form sets below are regenerated
# from these tables by the expanders, which mirror what the separator-sensitive
# fallback matcher needs (_capability_id_candidates / _is_safe_capability_match
# do NOT normalize dot vs hyphen): Anthropic ids are stored as both the
# "anthropic/<dotted>" and the hyphenated bare form; OpenAI/Gemini ids only as
# the "<provider>/<dotted>" form (the matcher re-derives bare and openai-prefixed
# variants). Adding a model is now a single table row, not up to four set edits.

_ANTHROPIC_CAPABILITY_MODELS: Dict[str, frozenset[str]] = {
    "claude-3-opus": _VISION_DOCUMENT,
    "claude-3-sonnet": _VISION_DOCUMENT,
    "claude-3-haiku": _VISION_DOCUMENT,
    "claude-3.5-sonnet": _VISION_DOCUMENT,
    "claude-3.5-haiku": _VISION_DOCUMENT,
    "claude-3.7-sonnet": _VISION_DOCUMENT,
    "claude-haiku-4.5": _VISION_DOCUMENT,
    "claude-sonnet-4": _VISION_DOCUMENT,
    "claude-sonnet-4.5": _VISION_DOCUMENT,
    "claude-sonnet-4.6": _VISION_DOCUMENT,
    "claude-opus-4": _VISION_DOCUMENT,
    "claude-opus-4.1": _VISION_DOCUMENT,
    "claude-opus-4.5": _VISION_DOCUMENT,
    "claude-opus-4.6": _VISION_DOCUMENT,
    "claude-opus-4.7": _VISION_DOCUMENT,
    "claude-opus-4.8": _VISION_DOCUMENT,
    # Vision-only AND provider-form-only (see _ANTHROPIC_PROVIDER_FORM_ONLY): this
    # entry historically appears only as "anthropic/claude-opus-4.6-fast" and only
    # in the vision set. Both asymmetries are likely unintentional drift (flagged
    # as finding F7 of optimization slice 24, config); preserved verbatim
    # pending a capability-data decision, not "fixed" by this refactor.
    "claude-opus-4.6-fast": _VISION,
}

# Anthropic ids stored ONLY as the "anthropic/<dotted>" provider form (no
# hyphenated bare form), overriding the default both-forms expansion.
_ANTHROPIC_PROVIDER_FORM_ONLY = frozenset({"claude-opus-4.6-fast"})

_OPENAI_CAPABILITY_MODELS: Dict[str, frozenset[str]] = {
    "gpt-4o": _VISION_DOCUMENT,
    "gpt-4o-mini": _VISION_DOCUMENT,
    "gpt-4-turbo": _VISION,
    "gpt-4.1": _VISION_DOCUMENT,
    "gpt-4.1-mini": _VISION_DOCUMENT,
    "gpt-4.1-nano": _VISION_DOCUMENT,
    "gpt-5": _VISION_DOCUMENT,
    "gpt-5-chat": _VISION_DOCUMENT,
    "gpt-5-chat-latest": _VISION_DOCUMENT,
    "gpt-5-mini": _VISION_DOCUMENT,
    "gpt-5-nano": _VISION_DOCUMENT,
    "gpt-5-pro": _VISION_DOCUMENT,
    "gpt-5-codex": _VISION,
    "gpt-5-codex-mini": _VISION,
    "gpt-5.1": _VISION_DOCUMENT,
    "gpt-5.1-chat": _VISION_DOCUMENT,
    "gpt-5.1-codex": _VISION,
    "gpt-5.1-codex-max": _VISION,
    "gpt-5.1-codex-mini": _VISION,
    "gpt-5.2": _VISION_DOCUMENT,
    "gpt-5.2-chat": _VISION_DOCUMENT,
    "gpt-5.2-codex": _VISION,
    "gpt-5.2-pro": _VISION_DOCUMENT,
    "gpt-5.3-chat": _VISION_DOCUMENT,
    "gpt-5.3-codex": _VISION_DOCUMENT,
    "gpt-5.4": _VISION_DOCUMENT,
    "gpt-5.4-mini": _VISION_DOCUMENT,
    "gpt-5.4-nano": _VISION_DOCUMENT,
    "gpt-5.4-pro": _VISION_DOCUMENT,
    "gpt-5.5": _VISION_DOCUMENT,
    "gpt-5.5-pro": _VISION_DOCUMENT,
}

_GEMINI_CAPABILITY_MODELS: Dict[str, frozenset[str]] = {
    "gemini-1.5-pro": _VISION_DOCUMENT,
    "gemini-1.5-flash": _VISION_DOCUMENT,
    "gemini-2.0-flash": _VISION_DOCUMENT,
    "gemini-2.5-pro": _VISION_DOCUMENT,
    "gemini-2.5-pro-preview": _VISION_DOCUMENT,
    "gemini-2.5-pro-preview-05-06": _VISION_DOCUMENT,
    "gemini-2.5-flash": _VISION_DOCUMENT,
    "gemini-2.5-flash-preview": _VISION_DOCUMENT,
    "gemini-2.5-flash-lite": _VISION_DOCUMENT,
    "gemini-2.5-flash-lite-preview-09-2025": _VISION_DOCUMENT,
    "gemini-2.5-flash-image": _VISION,
    "gemini-3-pro-preview": _VISION_DOCUMENT,
    "gemini-3-pro-image-preview": _VISION,
    "gemini-3-flash-preview": _VISION_DOCUMENT,
    "gemini-3.1-pro-preview": _VISION_DOCUMENT,
    "gemini-3.1-pro-preview-customtools": _VISION_DOCUMENT,
    "gemini-3.1-flash-lite-preview": _VISION_DOCUMENT,
    "gemini-3.1-flash-image-preview": _VISION,
    # Current stable Flash (the registry default for the google provider).
    "gemini-3.5-flash": _VISION_DOCUMENT,
}

# Vision-capable models that live only in the VISION_CAPABLE_MODELS union (no
# document support, no per-provider table): the OpenRouter-hosted Llama vision
# models, stored in their provider-qualified form only.
_EXTRA_VISION_MODELS = frozenset({
    "meta-llama/llama-3.2-11b-vision-instruct",
    "meta-llama/llama-3.2-90b-vision-instruct",
})


def _anthropic_id_forms(canonical: str) -> Set[str]:
    """Runtime id-forms for an Anthropic canonical id.

    Both the ``anthropic/<dotted>`` form and the hyphenated bare form, because
    the fallback matcher is dot/hyphen separator-sensitive, except the
    provider-form-only legacy ids which carry no bare form.
    """
    forms = {f"anthropic/{canonical}"}
    if canonical not in _ANTHROPIC_PROVIDER_FORM_ONLY:
        forms.add(canonical.replace(".", "-"))
    return forms


def _prefixed_id_forms(prefix: str, canonical: str) -> Set[str]:
    """Runtime id-forms for an OpenAI/Gemini canonical id (provider form only)."""
    return {f"{prefix}/{canonical}"}


def _capability_models_for(
    models: Dict[str, frozenset[str]],
    modality: str,
    id_forms: Callable[[str], Set[str]],
) -> Set[str]:
    """Expand a canonical capability table into the runtime set for one modality."""
    out: Set[str] = set()
    for canonical, flags in models.items():
        if modality in flags:
            out |= id_forms(canonical)
    return out


ANTHROPIC_VISION_CAPABLE_MODELS = _capability_models_for(
    _ANTHROPIC_CAPABILITY_MODELS, "vision", _anthropic_id_forms
)
ANTHROPIC_DOCUMENT_CAPABLE_MODELS = _capability_models_for(
    _ANTHROPIC_CAPABILITY_MODELS, "document", _anthropic_id_forms
)
OPENAI_VISION_CAPABLE_MODELS = _capability_models_for(
    _OPENAI_CAPABILITY_MODELS, "vision", lambda c: _prefixed_id_forms("openai", c)
)
OPENAI_DOCUMENT_CAPABLE_MODELS = _capability_models_for(
    _OPENAI_CAPABILITY_MODELS, "document", lambda c: _prefixed_id_forms("openai", c)
)
GEMINI_VISION_CAPABLE_MODELS = _capability_models_for(
    _GEMINI_CAPABILITY_MODELS, "vision", lambda c: _prefixed_id_forms("google", c)
)
GEMINI_DOCUMENT_CAPABLE_MODELS = _capability_models_for(
    _GEMINI_CAPABILITY_MODELS, "document", lambda c: _prefixed_id_forms("google", c)
)

VISION_CAPABLE_MODELS = (
    ANTHROPIC_VISION_CAPABLE_MODELS
    | OPENAI_VISION_CAPABLE_MODELS
    | GEMINI_VISION_CAPABLE_MODELS
    | set(_EXTRA_VISION_MODELS)
)

DOCUMENT_CAPABLE_MODELS = (
    ANTHROPIC_DOCUMENT_CAPABLE_MODELS
    | OPENAI_DOCUMENT_CAPABLE_MODELS
    | GEMINI_DOCUMENT_CAPABLE_MODELS
)


def _fallback_check(model_id: str, model_set: Set[str]) -> bool:
    """Fallback capability matching against static model sets."""
    if not model_id:
        return False

    requested_candidates = _capability_id_candidates(model_id)

    for known_model in model_set:
        known_lower = known_model.lower()
        known_candidates = _capability_id_candidates(known_lower)
        if any(
            _is_safe_capability_match(requested, known)
            for requested in requested_candidates
            for known in known_candidates
        ):
            return True

    return False


# ============================================================================
# Bundled-catalog tier (LiteLLM snapshot via pricing_table)
# ============================================================================
#
# Live runtime caches (the configured provider's /models data plus the
# OpenRouter catalog fetch) always resolve first: they are authoritative for
# the deployment (e.g. OpenRouter serving limits legitimately diverge from
# native ones). Below them, the bundled LiteLLM catalog (~2,700 models,
# offline, refreshed daily in memory by the pricing path) fills the gap the
# curated data leaves, but the curated data OUTRANKS the catalog on both
# axes, for two different reasons:
#
# - Context limits: exact ``DEFAULT_CONTEXT_LIMITS`` matches beat the
#   catalog because the two sources measure different things for some
#   providers: the curated table stores TOTAL context windows while LiteLLM's
#   ``max_input_tokens`` is an input-only budget (e.g. gpt-5 is 400000 total
#   but 272000 input in the catalog). The catalog then beats the fuzzy
#   substring guess and the 128k default below it: exact catalog data for an
#   uncurated model is far better than either.
# - Vision/document flags: a vision-listed model is a complete curated
#   opinion on both axes (listed vision-only means a deliberate "no
#   documents"). LiteLLM's ``supports_pdf_input`` tracks API-level file
#   plumbing, not native document modality, and contradicts the curated
#   tables for e.g. the codex and image-generation families. The catalog
#   answers only for models the curated tables do not know at all; uncurated
#   siblings of curated families (e.g. "codex-mini-latest") take the catalog
#   verdict. Below the catalog the terminal default is OPTIMISTIC (vision +
#   document) rather than a blanket False, denied only for non-vision model
#   TYPES (``_is_non_visual_model``): capability-blind gateways such as CLIProxy
#   report no modalities at all, so a brand-new multimodal model would otherwise
#   be marked vision-blind (image input silently stripped) until it was
#   hand-added to the curated table. See ``_vision_fallback``.
#
# The catalog's per-effort-level booleans are deliberately NOT wired into the
# reasoning-effort ladders: those stay on the curated family tables, which
# encode wire-level knowledge a single supports_reasoning flag cannot.


def _catalog_capabilities(model_id: str) -> "Optional[CatalogCapabilities]":
    """Read context/capability hints for ``model_id`` from the LiteLLM catalog.

    Read-only and offline-safe (never triggers the catalog's network refresh).
    The import is function-local because ``pricing_table`` imports this module
    at top level.
    """
    if not model_id:
        return None
    from . import pricing_table

    normalized = _REASONING_SUFFIX_RE.sub("", model_id.strip().lower())
    if not normalized:
        return None
    return pricing_table.get_catalog_capabilities("", normalized)


# Model families that, by TYPE, do not accept image input, so the optimistic
# terminal default of the capability fallbacks must not mark them vision/document
# capable. This is a stable, type-based guard (model categories, not versioned
# slugs), so it does not reintroduce per-model maintenance. Legacy text-only CHAT
# models (claude-2, gpt-3.5) are NOT listed here: the catalog's positive
# "text-only" verdict already denies them one tier above the terminal default.
# Curated image-editing models (e.g. gemini-*-image) resolve True from the curated
# tables above this guard, so listing image-generation brand tokens cannot
# override them.
_NON_VISUAL_MODEL_MARKERS: tuple = (
    "embed",                    # text-embedding-3, embedding-001, nomic-embed, voyage-*
    "whisper", "tts", "stt", "speech",   # audio in/out
    "moderation",               # text moderation classifiers
    "rerank",                   # rerankers
    # Image-GENERATION families (produce images; not vision-input chat models).
    "dall-e", "dalle", "gpt-image", "imagen",
    "stable-diffusion", "flux", "midjourney",
)


def _is_non_visual_model(model_id: str) -> bool:
    """Whether a model is, by type, not a vision-input chat model.

    Used only by the OPTIMISTIC terminal default of the capability fallbacks: an
    unknown model is assumed vision/document capable UNLESS it matches one of
    these stable non-chat / image-generation categories. An empty id is treated
    as non-visual so a blank model never resolves optimistically.
    """
    if not model_id:
        return True
    lowered = model_id.lower()
    return any(marker in lowered for marker in _NON_VISUAL_MODEL_MARKERS)


def _vision_fallback(model_id: str) -> bool:
    """Vision capability with no live metadata cached.

    Tiering: the curated tables (a definite opinion) win, then the offline
    LiteLLM catalog when it carries a verdict (True OR False), then an OPTIMISTIC
    default: an unknown model is assumed vision-capable unless it is a non-vision
    model TYPE (``_is_non_visual_model``). The default is optimistic because
    capability-blind gateways (notably CLIProxy) report no modalities at all, so
    a brand-new multimodal model would otherwise be marked vision-blind until it
    was hand-added to the curated table. The error-driven strip-and-retry (a
    later phase) is the provider-truth safety net for the rare new text-only chat
    model that slips through.
    """
    if _fallback_check(model_id, VISION_CAPABLE_MODELS):
        return True
    catalog = _catalog_capabilities(model_id)
    if catalog is not None and catalog.supports_vision is not None:
        return catalog.supports_vision
    return not _is_non_visual_model(model_id)


def _documents_fallback(model_id: str) -> bool:
    """Document capability with no live metadata cached.

    Membership in the VISION set marks a model as curated at all (document is
    a pinned subset of vision), so for those models the DOCUMENT set is the
    curated verdict in both directions and the catalog is not consulted (see
    the tiering note above). Uncurated models take the catalog's explicit
    ``supports_pdf_input`` verdict, then DEFER to the vision verdict: document is
    a subset of vision, so the optimistic terminal default must not grant
    documents to a model that resolves non-vision (e.g. a catalog model with a
    definite ``supports_vision=False`` and no pdf flag). ``_vision_fallback``
    itself applies the optimistic default and the non-visual-type guard.
    """
    if _fallback_check(model_id, VISION_CAPABLE_MODELS):
        return _fallback_check(model_id, DOCUMENT_CAPABLE_MODELS)
    catalog = _catalog_capabilities(model_id)
    if catalog is not None and catalog.supports_pdf_input is not None:
        return catalog.supports_pdf_input
    return _vision_fallback(model_id)


# ============================================================================
# Public API — existing functions (same signatures, same behavior)
# ============================================================================

def supports_vision(model_id: str) -> bool:
    """Check if a model supports vision/image input."""
    result = _check_modality(model_id, "image")
    if result is not None:
        return result
    return _vision_fallback(model_id)


def supports_documents(model_id: str) -> bool:
    """Check if a model supports document/file input (PDFs, text files, etc.)."""
    result = _check_modality(model_id, "file")
    if result is not None:
        return result
    return _documents_fallback(model_id)


def get_model_modalities(model_id: str) -> Set[str]:
    """Get all input modalities supported by a model."""
    if not model_id:
        return set()

    info = _lookup_model(model_id)
    if info is not None:
        return info.input_modalities.copy()

    return set()


def refresh_capabilities_cache() -> int:
    """Force refresh the capabilities cache."""
    global _model_cache, _cache_timestamp, _cache_populated, _cache_failure_timestamp

    result = _fetch_openrouter_models()
    with _cache_lock:
        _model_cache = result
        _cache_timestamp = time.time()
        _cache_populated = True
        _cache_failure_timestamp = 0 if result else _cache_timestamp

    return len(result)


def register_model_metadata(
    *,
    model_id: str,
    name: str = "",
    context_length: int | None = None,
    max_completion_tokens: int | None = None,
    input_modalities: Set[str] | None = None,
    supported_parameters: Set[str] | None = None,
    reasoning_efforts: tuple | None = None,
    default_temperature: float | None = None,
    default_top_p: float | None = None,
    default_frequency_penalty: float | None = None,
    pricing_prompt: float | None = None,
    pricing_completion: float | None = None,
    tokenizer: str | None = None,
    max_images_per_request: int | None = None,
    max_image_bytes: int | None = None,
    max_pdf_pages: int | None = None,
    max_total_attachment_bytes: int | None = None,
) -> None:
    """Merge provider-returned model metadata into the runtime cache.

    OpenAI-compatible ``/models`` endpoints do not have one universal schema,
    but several providers expose context length and output limits there. Cache
    those hints when seen so context-window percentages use provider metadata
    instead of only OpenRouter's catalog or static fallbacks.
    """
    if not model_id:
        return

    # Per-field "provided" filter: an entry mapped to None here means the caller
    # did not supply a meaningful value, so the existing cached value (or the
    # dataclass default) survives the merge. Numeric limits treat <= 0 as
    # "not provided"; name/tokenizer treat "" as "not provided". Anything left in
    # ``updates`` overrides the base via ``dataclasses.replace``, so adding a new
    # ModelInfo field only needs one row here (no risk of forgetting the
    # existing-value fallback, the silent data-loss trap of the old hand merge).
    provided: dict[str, Any] = {
        "name": name or None,
        "context_length": context_length if (context_length and context_length > 0) else None,
        "max_completion_tokens": (
            max_completion_tokens if (max_completion_tokens and max_completion_tokens > 0) else None
        ),
        # EMPTY SETS ARE "NOT PROVIDED", not "provided and empty". A bare
        # gateway listing (CLIProxy's /v1/models is {id, object, created,
        # owned_by} and nothing else) yields [] here, and an empty set is falsy
        # but not None, so it used to survive this filter and land in
        # _live_model_cache, the tier that outranks the curated tables AND the
        # optimistic fallback. Effect: merely opening the model picker
        # (GET /models/available registers every listed model) permanently
        # marked every CLIProxy model as accepting no image or file input, for
        # the life of the process. A provider that genuinely serves a
        # modality-free model has no way to say so through this API, which is
        # the correct trade: the deny direction here silently disables
        # attachments, while the allow direction is self-correcting through
        # mark_model_input_unsupported on the first real rejection.
        "input_modalities": input_modalities or None,
        "supported_parameters": supported_parameters or None,
        "reasoning_efforts": reasoning_efforts,
        "default_temperature": default_temperature,
        "default_top_p": default_top_p,
        "default_frequency_penalty": default_frequency_penalty,
        "pricing_prompt": pricing_prompt,
        "pricing_completion": pricing_completion,
        "tokenizer": tokenizer or None,
        "max_images_per_request": max_images_per_request,
        "max_image_bytes": max_image_bytes,
        "max_pdf_pages": max_pdf_pages,
        "max_total_attachment_bytes": max_total_attachment_bytes,
    }
    updates = {field_name: value for field_name, value in provided.items() if value is not None}

    key = _runtime_cache_key(model_id)
    with _cache_lock:
        # Merge onto the LIVE entry when there is one. The live cache is the tier
        # every read path consults first, so it is the authoritative base, and it
        # is the only place mark_model_input_unsupported writes: rebuilding from
        # _model_cache instead let a hollow re-registration silently erase a
        # learned provider rejection (open the model picker, which re-registers
        # every listed model with no modality data, and the next turn re-sent the
        # attachment the provider had already refused). A fresh entry defaults
        # name to model_id (ModelInfo's own default is "").
        base = (
            _live_model_cache.get(key)
            or _model_cache.get(key)
            or ModelInfo(id=model_id, name=model_id)
        )
        # Always own independent copies of the mutable set fields so a later
        # mutation of the cached entry never aliases a prior cache generation or
        # the caller's set.
        info = replace(
            base,
            # Keep the canonical id an existing entry already published: a
            # reasoning-suffixed spelling ("gpt-5.5(xhigh)") canonicalizes onto
            # the same key, and it should not rewrite the id that /models shows.
            id=base.id or model_id,
            input_modalities=set(updates.pop("input_modalities", base.input_modalities)),
            supported_parameters=set(updates.pop("supported_parameters", base.supported_parameters)),
            **updates,
        )
        _live_model_cache[key] = info
        if input_modalities:
            # Explicit provider metadata supersedes the learned mark, so retire
            # the mark with it. Left behind, its TTL would later fire and evict
            # this freshly registered live entry (see _prune_expired_input_marks).
            _input_unsupported_marks.pop(key, None)
        if key in _input_unsupported_marks:
            # A learned rejection is live-cache-only BY DESIGN (see
            # mark_model_input_unsupported), and this mirror is what would leak
            # it into the base cache: the TTL sweep evicts the live entry and
            # the mark, so a narrowed set copied down here would survive the
            # expiry and pin the model text-only for the process lifetime, with
            # no mark left to expire. Mirror everything else, keep the base
            # cache's own modality view.
            previous = _model_cache.get(key)
            _model_cache[key] = replace(
                info,
                input_modalities=set(previous.input_modalities) if previous else set(),
            )
        else:
            _model_cache[key] = info


def mark_model_input_unsupported(model_id: str, *modalities: str) -> None:
    """Record that a model does NOT accept one or more input modalities.

    Self-correcting learning for the optimistic capability default (Phase 1): the
    provider is the ground truth. When a model rejects an image/PDF at send time
    (see the strip-and-retry in ``vendor/react_agent/nodes.py``), drop those
    modalities from the model's authoritative live-cache entry so subsequent
    turns strip the attachment proactively via the image window instead of
    re-hitting the provider. Creates a text-only entry when the model was not
    cached. In-process only (a restart re-arms the optimistic default and the
    first rejected turn re-learns), which is acceptable for a backstop.

    ``modalities`` defaults to ("image", "file") when omitted. "text" is never
    removed.
    """
    if not model_id:
        return
    drop = {m for m in (modalities or ("image", "file")) if m and m != "text"}
    if not drop:
        return

    # Key on the SAME canonical form every read path uses (reasoning-suffix
    # stripped, lowercased): keying on a bare ``model_id.lower()`` would land the
    # mark under an id the ``supports_vision`` lookup never resolves, so the model
    # would re-hit the provider rejection and re-mark every turn forever.
    # register_model_metadata keys the same way, so a listing and a rejection for
    # one model always land on one entry.
    key = _runtime_cache_key(model_id)
    with _cache_lock:
        base = _live_model_cache.get(key) or _model_cache.get(key)
        if base is not None:
            known = set(base.input_modalities)
            if not known:
                # Cached but modality-free: "unknown", not "supports nothing"
                # (the same reading _check_modality takes). Seed from the
                # optimistic default so marking only "file" does not silently
                # also deny image on a model that never rejected one, which is
                # exactly what the absent-model branch below exists to avoid.
                known = {"text", "image", "file"}
            remaining = (known - drop) | {"text"}
            if remaining == base.input_modalities:
                return
            info = replace(base, id=base.id, input_modalities=remaining)
        else:
            # Absent model: seed from the optimistic default (text + the image/
            # file modalities Phase 1 assumes) and remove ONLY what was named, so
            # marking just "file" does not silently also drop image.
            remaining = {"text", "image", "file"} - drop
            info = ModelInfo(id=model_id, name=model_id, input_modalities=remaining)
        # Write ONLY the live cache: it is consulted first and always wins the
        # tiering, so mirroring into _model_cache would be redundant and would
        # widen the concurrent new-key-insert surface on the large OpenRouter
        # cache that lock-free readers iterate.
        _live_model_cache[key] = info
        _input_unsupported_marks[key] = time.time()
    logger.info(
        "[CAPABILITIES] Marked %s input-unsupported for %s (provider rejection); "
        "future turns will strip these attachments",
        model_id,
        ", ".join(sorted(drop)),
    )


# Context windows for FIRST-PARTY Anthropic model ids, as a family rule instead
# of a name list. This is the last resort before the global "_default", and it
# fires only where every metadata tier missed.
#
# Ordinal matching mirrors _anthropic_reasoning_efforts ("newly released models
# land on the right shape without a table edit"). A curated name list
# demonstrably does not hold: the 5-generation rows added for fable/mythos/
# sonnet-5 did not cover claude-opus-5, which then silently clamped a configured
# 400k compaction threshold to 128k (slim-dogfood backlog #101).
#
# SCOPE IS THE WHOLE DESIGN. Gateway operators resize the window in both
# directions, so a first-party id tells us Anthropic's window while a gateway id
# tells us nothing about what that gateway chose to serve. Hence the prefix is
# CHECKED rather than stripped: an ungated version of this rule over-claims on
# real rows in the bundled catalog, every one of them gateway-prefixed. Legacy
# version-first ids are abstained on separately (see below).
#
# The measured audit behind those two sentences (row counts, the distribution,
# the worst over-claim) lives in shipped/07's 2026-07-28 capability-resolution
# review follow-ups entry and is enforced, not just recorded, by
# test_family_rule_never_over_claims_against_the_real_bundle.
_ANTHROPIC_STANDARD_CONTEXT = 200000
_ANTHROPIC_LONG_CONTEXT = 1000000
# First family-first version shipping the 1M window (opus/sonnet 4.6 and up).
_ANTHROPIC_LONG_CONTEXT_MIN_VERSION = (4, 6)
# Haiku crossed to 1M later than its siblings: 4.5 shipped at 200k beside 1M
# Opus/Sonnet, and 5.5 is the first Haiku at 1M (Anthropic's models overview,
# read 2026-11-23). No Haiku was published between the two, so an id that
# parses below this is treated as 200k: the under-claiming direction.
_ANTHROPIC_HAIKU_LONG_CONTEXT_MIN_VERSION = (5, 5)
# Bare-id prefixes Anthropic itself ships. CLIProxy spells the research models
# claude-fable-5 / claude-mythos-5, but accept the unprefixed forms too.
_ANTHROPIC_FIRST_PARTY_PREFIXES = ("claude-", "fable-", "mythos-")

# Model ids already warned about in _warn_unknown_context_limit. Model ids are
# free text settable per thread by the agent itself (/model,
# nym.threads.configure), so this is capped rather than trusted to stay small.
_context_default_warned: Set[str] = set()
_CONTEXT_WARN_CACHE_MAX = 512


def _is_first_party_anthropic_id(model_id: str) -> bool:
    """True only for ids naming Anthropic's own hosted model.

    Accepts a bare id and the ``anthropic/`` vendor namespace. Rejects every
    gateway form, including the slash kind (``bedrock/...``, ``snowflake/...``,
    ``github_copilot/...``, ``azure_ai/...``, ``openrouter/anthropic/...``) and
    the Bedrock dotted kind (``anthropic.claude-v2``, ``us.anthropic....``),
    because those serve windows the vendor does not set.
    """
    text = (model_id or "").strip().lower()
    if "/" in text:
        vendor, _, rest = text.rpartition("/")
        if vendor != "anthropic":
            return False
        text = rest
    return text.startswith(_ANTHROPIC_FIRST_PARTY_PREFIXES)


def _anthropic_family_context_limit(model_id: str) -> Optional[int]:
    """Context window for a first-party Claude id, else None.

    None means "no opinion": the caller falls through to the tiers below, which
    is the correct answer for gateway-hosted variants and for the legacy
    version-first generation this rule deliberately does not model.
    """
    if not _is_first_party_anthropic_id(model_id):
        return None
    bare = _without_provider_prefix((model_id or "").strip().lower())

    if "haiku" in bare:
        # Haiku has its OWN threshold: the 4.5 generation shipped at 200k
        # alongside 1M Opus/Sonnet, so the sibling rule below must not claim
        # it. This used to return 200k for every Haiku, which went stale when
        # Haiku 5.5 shipped at 1M: a thread on claude-haiku-5-5 had a
        # configured 250k compaction threshold clamped to about 100k and
        # compacted some 25 times a day (2026-11-23). The asymmetry between
        # the two error directions is mild but real: under-claiming just
        # compacts early, while over-claiming defers compaction until the
        # provider rejects the turn, which agent.py recovers from
        # (is_context_overflow_error -> rewind_and_compact) at the cost of a
        # wasted round trip. The same asymmetry applies to the >= (4, 6) rule
        # below if a future opus or sonnet ever ships at 200k.
        haiku_version = anthropic_model_version(bare)
        if (
            haiku_version is not None
            and haiku_version >= _ANTHROPIC_HAIKU_LONG_CONTEXT_MIN_VERSION
        ):
            return _ANTHROPIC_LONG_CONTEXT
        return _ANTHROPIC_STANDARD_CONTEXT
    if "fable" in bare or "mythos" in bare:
        return _ANTHROPIC_LONG_CONTEXT

    version = anthropic_model_version(bare)
    if version is None:
        # Legacy version-first ids (claude-3-5-sonnet at 200k, but claude-2 and
        # claude-instant at 100k). The rule models the modern family-first
        # naming only; guessing across that split would over-claim by 2x on the
        # older half, so say nothing and let the catalog answer.
        return None
    if version >= _ANTHROPIC_LONG_CONTEXT_MIN_VERSION:
        return _ANTHROPIC_LONG_CONTEXT
    return _ANTHROPIC_STANDARD_CONTEXT


def _warn_unknown_context_limit(model_id: str) -> None:
    """Warn once per model when every context tier missed.

    Mirrors the ``[LLM] No output ceiling known ...`` warning in
    ``providers.py``: a silently wrong context window is not cosmetic, because
    ``agent_compaction.compact_trigger_tokens`` clamps the operator's
    configured compaction threshold to ``usable_context_ceiling(limit)``, so
    the guess moves the trigger and misreports occupancy in the status bar. Warn-once because this sits on the
    per-turn compaction path.
    """
    key = (model_id or "").strip().lower()
    if not key or key in _context_default_warned:
        return
    if len(_context_default_warned) >= _CONTEXT_WARN_CACHE_MAX:
        # Agent-settable free text cannot be allowed to grow this without
        # bound. Clearing rather than refusing keeps the warning alive for
        # whatever the deployment is actually running now.
        _context_default_warned.clear()
    _context_default_warned.add(key)
    logger.warning(
        "[CAPABILITIES] No context window known for %s: no live provider "
        "metadata, no curated entry, no catalog entry. Assuming %d tokens, "
        "which also caps this model's compaction threshold.",
        model_id,
        DEFAULT_CONTEXT_LIMITS["_default"],
    )


def get_context_limit(model_id: str) -> int:
    """Get context window size (in tokens) for a model."""
    if not model_id:
        return DEFAULT_CONTEXT_LIMITS["_default"]

    info = _lookup_model(model_id)
    if info is not None and info.context_length > 0:
        return info.context_length

    # Exact curated matches first: the curated table stores TOTAL context
    # windows while the catalog's max_input_tokens is an input-only budget
    # for some providers (see the tiering note above _catalog_capabilities).
    candidates = _model_id_candidates(model_id)
    for candidate in candidates:
        limit = DEFAULT_CONTEXT_LIMITS.get(candidate)
        if limit:
            return limit

    # First-party family knowledge, ABOVE the catalog for the same reason the
    # curated table is: it is maintained here against the vendor's published
    # windows, while the bundled snapshot records whatever tier a third party
    # wrote down. On the shipped bundle the two disagree on exactly one
    # first-party row, claude-sonnet-4-20250514, where the catalog carries
    # Sonnet 4's 1M beta tier as if it were the default and the family rule's
    # 200k is correct. Trusting the catalog there yields min(400000, 1000000) =
    # 400000 against a real 200k window, which is the overflow direction.
    #
    # This placement is also what makes _is_first_party_anthropic_id do any
    # work: below the catalog the rule was unreachable, because the curated or
    # catalog tier answers every Claude row in the bundle first, so the gate
    # guarded nothing. Above it, the gate is what keeps first-party windows off
    # the gateway rows an ungated rule would over-claim.
    #
    # It does NOT make gateway ids safe in general, and this rule should not be
    # read as claiming that. The curated tier above still answers a
    # gateway-qualified id from its BARE candidate, so "azure_ai/claude-opus-4-6"
    # takes claude-opus-4-6's 1M even though the catalog knows it serves 200k,
    # and the substring pass below leaks the same way. Both predate this change
    # and both need the provider-aware resolution pass to fix properly; the gate
    # only guarantees this rule is not a third source of the same error.
    family_limit = _anthropic_family_context_limit(model_id)
    if family_limit:
        return family_limit

    # Catalog tier: exact-candidate catalog data beats the fuzzy substring
    # guess and the 128k default below.
    catalog = _catalog_capabilities(model_id)
    if catalog is not None and catalog.max_input_tokens:
        return catalog.max_input_tokens

    # Substring pass. NOT a metadata tier: it is the curated name list matched
    # by prefix, so an unlisted sibling gets the nearest listed relative
    # ("claude-opus-4-9" would take the bare "claude-opus-4" row's 200k). It
    # also matches against the FULL id, so it re-applies first-party names to
    # gateway ids the family rule deliberately abstained on. Left in place as
    # pre-existing behavior, but it is why abstaining is not by itself enough
    # to keep first-party numbers off a gateway model.
    #
    # ONE DIRECTION ONLY: a known name inside the requested id. The reverse (a
    # requested id inside a longer known name) meant a SHORTER real model
    # inherited a LARGER sibling's window, which is the over-claim direction and
    # is never what the shorter name denotes: "kimi-k2" (131072 on the live
    # channel) was reading "kimi-k2.5"'s 262144, and "grok-4" (256k) read
    # "grok-4.3"'s 1M.
    #
    # That direction WAS load-bearing for one thing, and it is worth knowing
    # why: it is how a bare id reached a vendor-prefixed curated row, so
    # dropping it also cost "claude-3-opus", "gemini-1.5-pro" and their
    # siblings their windows. Those are named as bare rows above instead, which
    # is the honest fix, since the reverse match was answering them by accident.
    # Measured over 5503 ids (the bundled catalog, every prefix-stripped bare
    # form of those keys, and every id the six CLIProxy channels serve), what
    # remains lost is "codex-mini" and the degenerate fragment "nano", both of
    # which were inheriting an unrelated 400k row and are better at the default.
    # Variant and dated spellings ("grok-4.3-latest", "claude-3-opus@20240229")
    # keep resolving, because those are the requested-id-is-longer case.
    model_lower = model_id.lower()
    for known_model, limit in _DEFAULT_CONTEXT_LIMITS_BY_LEN:
        if known_model.lower() in model_lower:
            return limit

    _warn_unknown_context_limit(model_id)
    return DEFAULT_CONTEXT_LIMITS["_default"]


def get_max_output_tokens(model_id: str) -> Optional[int]:
    """Get the maximum output token limit for a model."""
    if not model_id:
        return None

    info = _lookup_model(model_id)
    raw_max_output = info.max_completion_tokens if info is not None else None
    if raw_max_output is None:
        # Catalog tier: same fallback order as get_context_limit.
        catalog = _catalog_capabilities(model_id)
        raw_max_output = catalog.max_output_tokens if catalog is not None else None
    if raw_max_output is None:
        return None

    # Safety cap: never exceed 50% of context window.
    context_limit = get_context_limit(model_id)
    safety_cap = context_limit // 2
    if raw_max_output > safety_cap:
        logger.info(
            f"Capping max_output_tokens for {model_id}: "
            f"{raw_max_output} -> {safety_cap} (50% of {context_limit} context)"
        )
        return safety_cap

    return raw_max_output


# Token-mode compaction clamp (#115). An absolute threshold at or above the
# usable window would put the trigger on the window edge, leaving no room for
# the reply, so it is clamped to the window minus an output reserve: the cap
# the request will carry (configured, else the discovered per-model ceiling,
# see ``compaction_output_reserve``), else this fraction of the window, which
# is the percentage-mode default read the other way round (an oversized
# setting then degrades to the trigger percentage mode would pick). The
# reserve never takes more than half the window, so a cap sized near a small
# model's window cannot force a compaction every turn. Lives here rather than
# in ``core/agent_compaction.py`` so the CLI status bar can share it.
COMPACT_CLAMP_DEFAULT_RESERVE_FRACTION = 0.2
COMPACT_CLAMP_MIN_USABLE_FRACTION = 0.5


def usable_context_ceiling(model_limit: int, output_reserve: Optional[int] = None) -> int:
    """Largest prompt size that still leaves the reply its room.

    ``output_reserve`` is the output cap the request will carry; ``None`` or
    a non-positive value means unknown and applies the default fraction.
    """
    limit = max(1, int(model_limit))
    reserve = int(output_reserve) if output_reserve else 0
    if reserve <= 0:
        reserve = int(limit * COMPACT_CLAMP_DEFAULT_RESERVE_FRACTION)
    floor = int(limit * COMPACT_CLAMP_MIN_USABLE_FRACTION)
    return max(1, limit - reserve, floor)


def compaction_output_reserve(model_id: str, configured_cap: Optional[int] = None) -> Optional[int]:
    """The output reserve the compaction clamp subtracts, or None when unknown.

    The configured cap (thread ``max_tokens``, else ``LLM_MAX_TOKENS``,
    already merged into the thread's ``LLMConfig``) wins; otherwise the
    per-model ceiling the provider factory would send anyway
    (``get_max_output_tokens``: offline tiers only, no probe, so a
    probe-only model resolves to None and gets the default fraction).
    """
    try:
        cap = int(configured_cap) if configured_cap else 0
    except (TypeError, ValueError):
        cap = 0
    if cap > 0:
        return cap
    try:
        discovered = get_max_output_tokens(model_id)
    except Exception:  # noqa: BLE001 - a capability miss must not touch a turn
        logger.debug("compaction_output_reserve: lookup failed for %s", model_id, exc_info=True)
        return None
    return int(discovered) if discovered and discovered > 0 else None


# ============================================================================
# New public API
# ============================================================================

def get_supported_parameters(model_id: str) -> Set[str]:
    """Get the set of API parameters a model supports (e.g. 'tools', 'reasoning', 'temperature')."""
    info = _lookup_model(model_id)
    if info is not None:
        return info.supported_parameters.copy()
    return set()


def get_model_defaults(model_id: str) -> Dict[str, float]:
    """Get model-specific default parameter values (temperature, top_p, frequency_penalty)."""
    info = _lookup_model(model_id)
    if info is None:
        return {}

    defaults: Dict[str, float] = {}
    if info.default_temperature is not None:
        defaults["temperature"] = info.default_temperature
    if info.default_top_p is not None:
        defaults["top_p"] = info.default_top_p
    if info.default_frequency_penalty is not None:
        defaults["frequency_penalty"] = info.default_frequency_penalty
    return defaults


def get_model_info(model_id: str) -> Optional[ModelInfo]:
    """Get full model metadata. Returns None if model is unknown."""
    return _lookup_model(model_id)


def list_all_models() -> List[ModelInfo]:
    """Return all cached model metadata entries."""
    cache = _ensure_cache()
    merged = {**cache, **_live_model_cache}
    return list(merged.values())


def get_cache_timestamp() -> float:
    """Return the timestamp of the last cache refresh (0 if never fetched)."""
    return _cache_timestamp


# ============================================================================
# Attachment utilities (unchanged)
# ============================================================================

def infer_mime_type(mime_type: str, file_name: str = "") -> str:
    """Infer a stable MIME type from explicit MIME and optional filename."""
    mime = (mime_type or "").strip().lower()

    if mime and mime not in {"application/octet-stream", "binary/octet-stream"}:
        return mime

    suffix = Path(file_name or "").suffix.lower()
    return EXTENSION_MIME_FALLBACKS.get(suffix, mime)


def normalize_attachment_file_type(file_type: str, mime_type: str, file_name: str = "") -> str:
    """Normalize attachment file type to 'image' | 'document' | 'unknown'."""
    normalized = (file_type or "").strip().lower()
    inferred_mime = infer_mime_type(mime_type, file_name)

    if normalized in {"image", "document"}:
        return normalized
    if inferred_mime.startswith("image/"):
        return "image"
    if inferred_mime in SUPPORTED_DOCUMENT_MIME_TYPES:
        return "document"
    return "unknown"


class AttachmentCompatibilityReport(TypedDict):
    compatible: bool
    model_input_modalities: List[str]
    required_modalities: List[str]
    unsupported_modalities: List[str]
    warnings: List[str]


class _ClassifiedAttachment(NamedTuple):
    """The outcome of classifying one attachment in the compatibility loop.

    Exactly one of the four shapes is produced per attachment:
    - image:          ("image", False, False, None)
    - pdf document:   ("file",  True,  False, None)
    - text or Office document: ("text", False, False, None)
    - other/unknown:  (None,    False, True,  "<warning>")
    """

    required_modality: Optional[str]
    is_pdf: bool
    unsupported: bool
    warning: Optional[str]


def _classify_attachment(attachment: Dict[str, str]) -> _ClassifiedAttachment:
    """Classify one attachment into the modality it requires (or flag it unsupported)."""
    mime_type = infer_mime_type(
        attachment.get("mime_type", ""),
        attachment.get("file_name", ""),
    )
    file_type = normalize_attachment_file_type(
        attachment.get("file_type", ""),
        mime_type,
        attachment.get("file_name", ""),
    )

    if file_type == "image":
        return _ClassifiedAttachment("image", False, False, None)

    if file_type == "document":
        if mime_type == "application/pdf":
            return _ClassifiedAttachment("file", True, False, None)

        # Office documents ride the text modality: the sandbox extracts them
        # and the agent reads the text with its file tools (#674).
        if mime_type in TEXT_DOCUMENT_MIME_TYPES or mime_type in OFFICE_DOCUMENT_MIME_TYPES:
            return _ClassifiedAttachment("text", False, False, None)

        return _ClassifiedAttachment(
            None,
            False,
            True,
            f"Unsupported document type '{mime_type or 'unknown'}'. "
            "Supported documents are PDF, DOCX, XLSX, TXT, MD, and CSV.",
        )

    return _ClassifiedAttachment(
        None,
        False,
        True,
        "Unsupported attachment type. Supported types are image and document.",
    )


def _modality_supported(model_id: str, modality: str, modalities: Set[str]) -> bool:
    """Whether a required ``modality`` is supported by the model.

    Prefer machine-readable reported ``modalities`` when present; otherwise fall
    back to the static capability tables. ``text`` has no static fallback, so an
    unreported text modality is treated as supported (mirroring the prior
    ``... and modalities and ...`` guard that skipped the text check entirely
    when no modalities were reported).
    """
    if modalities:
        return modality in modalities
    if modality == "image":
        return supports_vision(model_id)
    if modality == "file":
        return supports_documents(model_id)
    return True


def evaluate_attachment_compatibility(
    model_id: str,
    provider: str,
    attachments: Optional[List[Dict[str, str]]],
) -> AttachmentCompatibilityReport:
    """Evaluate whether attachments are likely compatible with a model."""
    normalized_provider = (provider or "").strip().lower()
    # Anthropic and OpenRouter both expose machine-readable input modalities;
    # for other providers we rely on the static fallback tables.
    consult_live_modalities = normalized_provider in {"openrouter", "anthropic"}
    modalities = get_model_modalities(model_id) if consult_live_modalities else set()

    required_modalities: Set[str] = set()
    unsupported_modalities: Set[str] = set()
    warnings: List[str] = []
    has_pdf = False

    for attachment in attachments or []:
        classified = _classify_attachment(attachment)
        if classified.required_modality is not None:
            required_modalities.add(classified.required_modality)
        if classified.is_pdf:
            has_pdf = True
        if classified.unsupported:
            unsupported_modalities.add("document")
        if classified.warning is not None:
            warnings.append(classified.warning)

    # The image and text checks are provider-agnostic: reported modalities win,
    # else the static capability fallback (and text has no static fallback).
    if "image" in required_modalities and not _modality_supported(model_id, "image", modalities):
        unsupported_modalities.add("image")

    # PDFs are the one provider-specific case: OpenRouter can pre-parse PDFs even
    # for models without native file input, so it warns rather than blocking.
    if has_pdf:
        if normalized_provider == "openrouter":
            if modalities and "file" not in modalities:
                warnings.append(
                    "This model does not report native file input. OpenRouter may parse PDFs before sending text to the model."
                )
        elif not _modality_supported(model_id, "file", modalities):
            unsupported_modalities.add("file")

    if "text" in required_modalities and not _modality_supported(model_id, "text", modalities):
        unsupported_modalities.add("text")

    return {
        "compatible": len(unsupported_modalities) == 0,
        "model_input_modalities": sorted(modalities),
        "required_modalities": sorted(required_modalities),
        "unsupported_modalities": sorted(unsupported_modalities),
        "warnings": warnings,
    }


def get_attachment_limits(model_id: str) -> Dict[str, Optional[int]]:
    """Return per-model attachment caps as a flat dict.

    Provider /v1/models endpoints do not return these numbers today, so the
    primary source is the per-family table at the top of this module. When a
    live fetcher (Anthropic, future) populates ModelInfo with explicit caps,
    those override the family default for the keys they fill.

    Keys: ``max_images_per_request``, ``max_image_bytes``,
    ``max_image_dimension`` (long edge in pixels; resolve it through
    ``core.image_limits.get_model_max_image_dimension``), ``max_pdf_pages``,
    ``max_total_bytes`` (request payload cap).
    """
    limits = _resolve_attachment_limits(model_id)
    info = _lookup_model(model_id)
    if info is not None:
        if info.max_images_per_request is not None:
            limits["max_images_per_request"] = info.max_images_per_request
        if info.max_image_bytes is not None:
            limits["max_image_bytes"] = info.max_image_bytes
        if info.max_image_dimension is not None:
            limits["max_image_dimension"] = info.max_image_dimension
        if info.max_pdf_pages is not None:
            limits["max_pdf_pages"] = info.max_pdf_pages
        if info.max_total_attachment_bytes is not None:
            limits["max_total_bytes"] = info.max_total_attachment_bytes
    return limits


# ============================================================================
# Per-provider image-token estimation
# ============================================================================
#
# A LOCAL estimate of how many input tokens one image costs, used ONLY as a
# fallback when the provider does not report image tokens in its usage metadata
# (providers that do already fold image tokens into ``prompt_tokens``, so adding
# this on top would double-count). Formulas mirror the public token math as of
# 2026-06; treat the numbers as estimates, not exact billing.

# Anthropic tiles an image into 28x28-pixel patches (one patch per visual
# token) after clamping the long edge to a per-model ceiling. Most models cap at
# 1568 tokens / 1568px; the 4.7-and-up generations raise that to 4784 tokens /
# 2576px.
#
# This was a hardcoded name list (opus-4-7/4-8, fable-5, mythos-5) standing in
# for what is really the same ordinal set providers.py calls is_47_plus. It had
# already gone stale: claude-opus-5 and claude-sonnet-5 missed it, so a large
# image on the current default model was estimated at 1568 tokens instead of
# 4784, a 3x under-count feeding image-aware compaction sizing. Same defect
# class as the context table two functions up, fixed the same way.
_ANTHROPIC_HIRES_MIN_VERSION = (4, 7)


def _is_anthropic_hires_image_model(model_id: str) -> bool:
    """True for Claude generations using the 2576px / 4784-token image ceiling.

    Deliberately NOT gated on _is_first_party_anthropic_id: patch geometry is a
    property of the model, so it travels with a gateway-hosted copy, unlike the
    context window a gateway may truncate.

    Note this does NOT carve out haiku, unlike the context rule above: haiku
    crosses to the long context window at its own version but is not a
    distinct image tier, so a haiku between the two thresholds would correctly
    read as hi-res here while still resolving 200k there.

    Known imprecision: github_copilot spells Opus 4.1 "claude-opus-41", which
    parses as major 41 and reads as hi-res. The error direction is safe (an
    over-estimated image over-counts context and compacts early), and the
    alternative, bounding the major to one digit, would make a future major-10
    model parse as None and fall back to the LEGACY wire shape in providers.py,
    which is a far worse failure.
    """
    return anthropic_generation_at_least(model_id, _ANTHROPIC_HIRES_MIN_VERSION)


_ANTHROPIC_PATCH_PX = 28
_ANTHROPIC_TOKENS_STD = 1568
_ANTHROPIC_LONG_EDGE_STD = 1568
_ANTHROPIC_TOKENS_HIRES = 4784
_ANTHROPIC_LONG_EDGE_HIRES = 2576

# Flat per-image estimate when dimensions are unknown or the family is
# unrecognized: roughly a 1-megapixel image on the standard Anthropic model.
_DEFAULT_IMAGE_TOKENS = 1300


def _image_token_family(model_id: str) -> str:
    """Return ``'anthropic' | 'openai' | 'gemini' | ''`` for image-token math."""
    if not model_id:
        return ""
    lowered = model_id.lower()
    if any(p in lowered for p in ("claude", "anthropic", "fable", "mythos")):
        return "anthropic"
    if any(p in lowered for p in ("gpt", "openai", "chatgpt", "codex")):
        return "openai"
    if "gemini" in lowered or "google" in lowered:
        return "gemini"
    return ""


def estimate_image_tokens(
    model_id: str,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> int:
    """Estimate the input-token cost of one image for ``model_id``.

    Per-provider formulas:

    - Anthropic: 28x28-pixel patches (one patch per visual token) after the long
      edge is clamped to the per-model ceiling (1568px, or 2576px on hi-res
      models), capped at 1568 / 4784 tokens.
    - OpenAI: 85 base tokens + 170 per 512x512 tile, after fitting within
      2048x2048 and scaling the shortest side to 768px (the GPT-4o/4.1 model; a
      reasonable approximation for newer patch-based models).
    - Gemini: 258 tokens when both dimensions are <= 384px, else 258 per
      768x768 tile.

    Falls back to a flat conservative estimate when dimensions are unavailable
    or the family is unrecognized. This is a fallback estimator only (see the
    section comment): never add it on top of provider-reported image tokens.
    """
    family = _image_token_family(model_id)
    if not width or not height or width <= 0 or height <= 0:
        return _DEFAULT_IMAGE_TOKENS

    if family == "anthropic":
        hires = _is_anthropic_hires_image_model(model_id)
        long_edge = _ANTHROPIC_LONG_EDGE_HIRES if hires else _ANTHROPIC_LONG_EDGE_STD
        token_cap = _ANTHROPIC_TOKENS_HIRES if hires else _ANTHROPIC_TOKENS_STD
        w, h = float(width), float(height)
        longest = max(w, h)
        if longest > long_edge:
            scale = long_edge / longest
            w *= scale
            h *= scale
        tokens = math.ceil(w / _ANTHROPIC_PATCH_PX) * math.ceil(h / _ANTHROPIC_PATCH_PX)
        return min(tokens, token_cap)

    if family == "openai":
        w, h = float(width), float(height)
        longest = max(w, h)
        if longest > 2048:
            scale = 2048 / longest
            w *= scale
            h *= scale
        shortest = min(w, h)
        if shortest > 768:
            scale = 768 / shortest
            w *= scale
            h *= scale
        tiles = math.ceil(w / 512) * math.ceil(h / 512)
        return 85 + 170 * tiles

    if family == "gemini":
        if width <= 384 and height <= 384:
            return 258
        tiles = math.ceil(width / 768) * math.ceil(height / 768)
        return 258 * tiles

    return _DEFAULT_IMAGE_TOKENS
