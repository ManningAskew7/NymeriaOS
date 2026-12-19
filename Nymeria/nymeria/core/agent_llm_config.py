"""Per-thread LLM configuration resolution.

Extracted from ``NymeriaAgent``. Builds an :class:`LLMConfig` by layering
per-thread overrides on top of global settings, resolving provider
credentials through the credential vault, deriving CLIProxy-compatible
base URLs for cross-provider overrides, and assembling the fallback
provider chain.

The host-dependent functions take a narrow ``LLMConfigHost`` capability
bundle (a ``Protocol``) instead of the whole ``NymeriaAgent`` god-object: it
enumerates exactly the settings, thread-config manager, accounts repo,
credential vault, thread-lock manager, and cache-invalidation method they
touch. ``NymeriaAgent`` satisfies the Protocol structurally, so its thin
facade methods pass ``self`` unchanged and external callers (agent_graph,
agent_compaction, thread_overview, the chat/settings/threads routers, and the
platform bot routers) keep their existing call shape. A hand-built stub
satisfies the same Protocol, so resolution is unit-testable without a
``NymeriaAgent``. The seam mirrors ``core/turn_executor.py``.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Protocol, runtime_checkable


from ..config.llm_providers import (
    cliproxy_base_url_for_provider,
    is_openai_compatible_provider,
    normalize_llm_provider,
    resolve_provider_route,
    resolve_provider_base_url,
)
from ..config.model_tiers import split_provider_model
from ..config.local_llm import (
    detect_local_server_type,
    is_local_llm_base_url,
    query_local_context_length,
    query_ollama_num_ctx,
)
from ..config.model_capabilities import (
    clamp_reasoning_effort,
    register_model_metadata,
    supported_reasoning_efforts,
)
from ..vendor.react_agent import LLMConfig, LLMFallbackConfig
from .llm_credentials import (
    contains_credential_reference,
    get_llm_provider_credential,
    resolve_credential_references,
    secret_is_caller_owned,
)
from .llm_provider_utils import (
    base_url_destination_key,
    configured_llm_destinations,
    destination_redirects_away_from_config,
    gatekeeper_base_url,
    gatekeeper_key_astray,
    stored_llm_key_for,
)
from .thread_config import ActiveLLMFallback, ThreadConfig
from .time_utils import ensure_aware_utc, utc_now


logger = logging.getLogger(__name__)

_LOCAL_PROVIDER_IDS = {"ollama", "lmstudio", "llamacpp", "vllm", "localai", "litellm", "tgi"}


@runtime_checkable
class LLMConfigHost(Protocol):
    """Narrow capability surface LLM-config resolution needs from a host.

    ``NymeriaAgent`` satisfies this structurally, so the facade methods pass
    ``self`` unchanged; a hand-built stub satisfies it for isolated unit
    tests. Data collaborators are typed ``Any`` (``settings`` alone carries
    two dozen fields the resolver reads, and ``accounts_repo`` /
    ``credential_vault`` / ``_thread_locks`` are read defensively via
    ``getattr`` because bare agents may lack them); ``invalidate_thread_config_cache``
    carries its real signature.
    """

    settings: Any
    thread_config_manager: Any
    accounts_repo: Any
    credential_vault: Any
    _thread_locks: Any

    def invalidate_thread_config_cache(self, thread_id: str) -> None: ...


def _resolve_thread_llm_override(thread_value: Any, global_value: Any) -> Any:
    """Resolve a thread LLM override against its global fallback."""
    if thread_value is None:
        return global_value
    if isinstance(thread_value, str) and thread_value == "":
        return global_value
    return thread_value


def _parse_llm_fallback_models(value: Any) -> list[str]:
    """Parse comma/newline-separated fallback model settings."""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = value.replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        raw_items = [value]

    models: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        model = str(item or "").strip()
        if not model or model in seen:
            continue
        seen.add(model)
        models.append(model)
    return models


def _positive_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _split_llm_fallback_ref(
    value: str,
    default_provider: str,
) -> tuple[str, str]:
    """Split provider:model fallback refs while preserving model IDs with colons.

    Delegates to the shared splitter so fallback entries and model-role refs
    parse the ``provider:model`` convention identically.
    """
    return split_provider_model(value, default_provider)


def _active_fallback_is_expired(active: ActiveLLMFallback) -> bool:
    # expires_at is None for a permanent hold, which never auto-expires.
    if active.expires_at is None:
        return False
    return ensure_aware_utc(active.expires_at) <= utc_now()


def live_active_fallback(tc: Any) -> ActiveLLMFallback | None:
    """``tc``'s fallback hold when it is live (unexpired, or permanent),
    else None. Eviction is lazy, so an expired record can still sit on a
    config; a writer that reports a hold must not claim that one."""
    active = getattr(tc, "active_llm_fallback", None)
    if active is None or _active_fallback_is_expired(active):
        return None
    return active


THINKING_DISPLAY_UNSUPPORTED_EVENT = "thinking_display_unsupported"

# (thread id, model) pairs already told that "updates" does not apply. In
# memory on purpose: the notice is a courtesy, so once per process per thread
# and model is enough, and persisting it would mean a thread-config write
# (and a graph rebuild) at the start of a turn.
_THINKING_DISPLAY_NOTICED: set[tuple[str, str]] = set()


def thinking_display_unsupported_message(model: str) -> str:
    """The one sentence every surface shows when "updates" cannot apply."""
    name = str(model or "").strip() or "this model"
    return (
        f"Updates are not supported for {name}, "
        "continuing in summarized reasoning mode."
    )


def thinking_display_unsupported_notice(
    host: LLMConfigHost, thread_id: str
) -> dict[str, Any] | None:
    """A turn-start notice when this thread asks for "updates" and will not
    get it, or None.

    Only where something is being withheld: a model that writes progress
    updates (``anthropic_writes_progress_updates``), reached over a route
    that cannot serve the mode, so its long notes stay folded into reasoning.
    A thread on another provider, or on an older Claude, that merely inherits
    a global "updates" loses nothing (its text before a tool call arrives as
    written), so it stays silent; ``/think display`` still answers for any
    model when asked. Once per thread and model.
    """
    tc_obj = host.thread_config_manager.get_config(thread_id) if thread_id else None
    wanted = _resolve_thread_llm_override(
        getattr(getattr(tc_obj, "llm_config", None), "thinking_display", None),
        getattr(host.settings, "llm_thinking_display", None),
    )
    if str(wanted or "").strip().lower() != "updates":
        return None
    from ..vendor.react_agent.providers import resolve_thinking_display

    # Only a thread that asks for "updates" gets this far, and for it route
    # and model are what decide, so the full config is resolved (once more
    # per interactive turn on such a thread, served or not: a served thread
    # is never remembered, since its model can change). Through the agent's
    # facade when there is one (the test seam), else the resolver itself.
    resolver = getattr(host, "_get_llm_config_for_thread", None)
    config = (
        resolver(thread_id)
        if callable(resolver)
        else get_llm_config_for_thread(host, thread_id)
    )
    if resolve_thinking_display(config) == "updates":
        return None
    model = str(config.model or "")
    from ..config.model_capabilities import anthropic_writes_progress_updates

    if not anthropic_writes_progress_updates(model):
        return None
    key = (thread_id, model)
    if key in _THINKING_DISPLAY_NOTICED:
        return None
    _THINKING_DISPLAY_NOTICED.add(key)
    return {
        "type": THINKING_DISPLAY_UNSUPPORTED_EVENT,
        "model": model,
        "content": thinking_display_unsupported_message(model),
    }


# Dedup set for the one-shot clamp warning. Keyed on (provider, model,
# requested effort) so a saved over-ask logs once, not once per chat turn.
# Mirrors the _DOWNGRADED_ROUTE_WARNED pattern in config/llm_providers.py.
_CLAMPED_EFFORT_WARNED: set[tuple[str, str, str]] = set()


def _clamp_reasoning_effort_for_model(
    provider: str,
    model: Any,
    effort: Any,
    provider_route: Any = None,
) -> Any:
    """Clamp the resolved reasoning effort onto the model's supported ladder.

    None/empty stays "unset/inherit" and is passed through untouched. When the
    requested level is unsupported, the clamped value is returned and a
    one-shot warning is logged per (provider, model, requested effort).
    """
    effort_text = str(effort or "").strip().lower()
    if not effort_text:
        return effort

    model_text = str(model or "")
    clamped = clamp_reasoning_effort(provider, model_text, effort_text, provider_route)
    if clamped != effort_text:
        warn_key = (provider, model_text, effort_text)
        if warn_key not in _CLAMPED_EFFORT_WARNED:
            _CLAMPED_EFFORT_WARNED.add(warn_key)
            supported = supported_reasoning_efforts(provider, model_text, provider_route)
            logger.warning(
                "[LLM] Model %s (%s) does not support reasoning effort %r "
                "(supported: %s). Clamping to %r.",
                model_text or "unknown",
                provider,
                effort_text,
                ", ".join(supported) or "none",
                clamped,
            )
        return clamped
    return effort_text


def _thread_is_busy(host: LLMConfigHost, thread_id: str) -> bool:
    locks = getattr(host, "_thread_locks", None)
    if locks is None or not hasattr(locks, "get_lock_info"):
        return False
    try:
        return locks.get_lock_info(thread_id) is not None
    except Exception:
        return False


def fallback_end_note_stamp(
    active: ActiveLLMFallback,
    *,
    reason: str,
    now_on: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """The end-note latch stamp for a clearing hold (built only by
    :func:`end_active_fallback_in_place`, which every clear surface shares).

    from = the fallback that was holding; to = ``now_on``, the model the
    thread runs once the hold is gone (its configured model). The hold's own
    ``source_*`` is only the fallback for a caller with no configured model:
    after a hold-on-hold it names the intermediate fallback that failed, and
    after a model change it names the model the user just moved away from
    (#236, F5).
    """
    from ..vendor.react_agent.nodes import fallback_note_stamp

    to_provider, to_model = now_on or ("", "")
    if not to_model:
        to_provider, to_model = active.source_provider, active.source_model
    return fallback_note_stamp(
        {
            "from_provider": active.provider,
            "from_model": active.model,
            "to_provider": to_provider or active.source_provider,
            "to_model": to_model,
            "reason": reason,
        },
        kind="refusal" if active.reason == "refusal" else "transport",
        phase="end",
    )


def _global_llm_settings(settings: Any) -> Any:
    """The settings a hold-release decision reads the global route from: the
    caller's (the agent's, the same object resolution reads), else the
    process settings."""
    if settings is not None:
        return settings
    from ..config import get_settings

    return get_settings()


def configured_provider_model(llm_config: Any, settings: Any) -> tuple[str, str]:
    """The (provider, model) a thread is CONFIGURED to run, hold ignored:
    its override when set, else the global default. The same per-field rule
    resolution applies (:func:`_resolve_thread_llm_override`)."""
    settings = _global_llm_settings(settings)
    provider = _resolve_thread_llm_override(
        getattr(llm_config, "provider", None) if llm_config is not None else None,
        getattr(settings, "llm_provider", None),
    )
    model = _resolve_thread_llm_override(
        getattr(llm_config, "model", None) if llm_config is not None else None,
        getattr(settings, "llm_model", None),
    )
    return (
        normalize_llm_provider(str(provider)) if provider else "",
        str(model or "").strip(),
    )


def _route_identity(llm_config: Any, settings: Any) -> tuple[Any, ...]:
    """What a thread's LLM override routes to, for the hold-release diff.

    Provider and model compare EFFECTIVE (thread value else global), so
    pinning the global model or clearing an override equal to it is no
    change. The thread-only route pins compare as stored: ``x or None``,
    except ``base_url``, where ``""`` (explicit direct API) and ``None``
    (inherit) are different routes.
    """

    def own(attr: str) -> Any:
        value = getattr(llm_config, attr, None) if llm_config is not None else None
        return value if attr == "base_url" else (value or None)

    provider, model = configured_provider_model(llm_config, settings)
    return (
        provider,
        model,
        own("base_url"),
        own("api_key"),
        own("provider_route"),
        own("openai_api_mode"),
    )


def route_changed(before: Any, after: Any, settings: Any = None) -> bool:
    """Whether a thread-config write changed the thread's configured route
    (provider, model, base URL, key, provider route, API mode). Effort,
    temperature, compaction and consent-mode edits are not route changes."""
    return _route_identity(before, settings) != _route_identity(after, settings)


def end_active_fallback_in_place(
    tc: Any,
    *,
    reason: str,
    settings: Any = None,
) -> ActiveLLMFallback | None:
    """Clear ``tc``'s fallback hold and latch the model-facing end note on
    ``tc``. Never saves: the caller's own save persists both mutations (a
    route that saved here would be clobbered by its later save).

    ``reason`` is "expired", "reverted", "changed" or "recovered" (the
    primary answered a reclaim probe, #439). The note names the model the
    thread is configured to run AFTER the caller's write (F5).
    Returns the cleared hold, or None when there was none: an earlier,
    still-unconsumed end note is then left untouched.

    A pending note of another kind (the rejected-destination notice) is not
    dropped: it is composed INTO the end note (#458), see
    :func:`compose_pending_note`. A stale pending END note is replaced.
    """
    active = getattr(tc, "active_llm_fallback", None)
    if active is None:
        return None
    end_note = fallback_end_note_stamp(
        active,
        reason=reason,
        now_on=configured_provider_model(getattr(tc, "llm_config", None), settings),
    )
    tc.pending_fallback_note = compose_pending_note(
        getattr(tc, "pending_fallback_note", None), end_note
    )
    tc.active_llm_fallback = None
    return active


def _folded_notes(note: Any) -> list[dict[str, Any]]:
    """The full stamps a composed note carries in ``merged_from``."""
    if not isinstance(note, dict):
        return []
    return [
        dict(f)
        for f in (note.get("merged_from") or [])
        if isinstance(f, dict) and f.get("text")
    ]


def compose_pending_note(
    pending: dict[str, Any] | None, new: dict[str, Any]
) -> dict[str, Any]:
    """One latch slot, two facts: fold a pending note's facts into ``new``.

    The slot is a single stamp whose ``text`` is the exact-suffix strip
    contract, so two notes become ONE stamp: ``text`` grows to cover both
    blocks, oldest first (the in-turn ``nodes._attach_fallback_note`` merge
    rule), ``new`` keeps the switch facts, and ``merged_from`` carries each
    folded stamp IN FULL (text included) so history can render it as its own
    notice and :func:`restore_folded_notes` can put it back when the end
    note it rode on is superseded. A pending END note is not kept as such
    (a second hold-end supersedes it) but whatever it had folded in is.
    """
    if not isinstance(pending, dict) or not pending.get("text"):
        return new
    carried = _folded_notes(pending) if pending.get("phase") == "end" else [dict(pending)]
    if not carried:
        return new
    merged = {k: v for k, v in new.items() if k != "merged_from"}
    merged["text"] = "\n\n".join([*(f["text"] for f in carried), new["text"]])
    merged["merged_from"] = [
        {k: v for k, v in f.items() if k != "merged_from"} for f in carried
    ]
    return merged


def restore_folded_notes(note: Any) -> dict[str, Any] | None:
    """The pending note that remains when a composed END note is dropped: its
    folded stamps, re-composed oldest first, or None when it carried none."""
    carried = _folded_notes(note)
    if not carried:
        return None
    result = carried[0]
    for extra in carried[1:]:
        result = compose_pending_note(result, extra)
    return result


def drop_destination_note(note: Any) -> dict[str, Any] | None:
    """``note`` without any rejected-destination fact: None for a bare
    destination note; a composed end note keeps its own text and the other
    folded stamps."""
    if not isinstance(note, dict):
        return None
    if note.get("kind") == "destination":
        return None
    carried = _folded_notes(note)
    if not any(f.get("kind") == "destination" for f in carried):
        return note
    own_text = str(note.get("text") or "")
    prefix = "\n\n".join(f["text"] for f in carried) + "\n\n"
    if own_text.startswith(prefix):
        own_text = own_text[len(prefix):]
    own = {k: v for k, v in note.items() if k != "merged_from"}
    own["text"] = own_text
    remaining = restore_folded_notes(
        {"merged_from": [f for f in carried if f.get("kind") != "destination"]}
    )
    return compose_pending_note(remaining, own)


def note_row_after_reset(tc: Any, *, thread_id: str, settings: Any = None) -> Any:
    """What a thread-config RESET must keep: the model-facing notes (#442).

    Reset deletes the whole config row, and with it a live hold and any
    still-unconsumed note, so the next turn's model was never told it left
    the fallback. Returns a fresh ``ThreadConfig`` carrying only
    ``pending_fallback_note``: the old pending note, with a live hold ended on
    top of it through the #236 release rule as a user revert (so the reason is
    "changed" when the reset also removed a route override, "expired" for an
    unevicted expired hold, else "reverted"; the note names the GLOBAL model,
    since no override survives a reset). None when nothing is worth keeping.

    Not carried: the ``rejected_llm_base_url`` memo, and, when the reset
    removes the thread's own ``base_url`` override, a pending destination
    notice (its "this thread is configured with" premise is gone with the
    override); a refusal that came from a user-owned credential rather than
    the thread's config is still true and still carried. ``thread_id`` is the
    route's, not the file body's: the store is agent-writable.
    """
    if tc is None:
        return None
    from .thread_config import ThreadConfig

    pending = getattr(tc, "pending_fallback_note", None)
    before_llm = getattr(tc, "llm_config", None)
    if getattr(before_llm, "base_url", None):
        pending = drop_destination_note(pending)
    row = ThreadConfig(thread_id=thread_id)
    row.pending_fallback_note = pending
    row.active_llm_fallback = getattr(tc, "active_llm_fallback", None)
    release_fallback_for_config_write(
        row, before_llm=before_llm, settings=settings, revert=True
    )
    return row if row.pending_fallback_note else None


def release_fallback_for_config_write(
    tc: Any,
    *,
    before_llm: Any,
    settings: Any = None,
    revert: bool = False,
    keep: bool = False,
) -> ActiveLLMFallback | None:
    """THE hold-release rule for a thread-config write, shared by every door
    (``PATCH /threads/{id}/config``, the in-process command client, the
    CLIProxy thread apply, the workflow ``threads.configure`` verb), so the
    two TurnExecutor shapes cannot drift (#236).

    Call it once, after every field of the write is applied to ``tc`` and
    before the save; ``before_llm`` is a COPY of ``tc.llm_config`` taken
    before the write. The hold ends when:

    - ``revert``: an explicit revert or user route choice (the
      ``clear_active_fallback`` flag: ``/fallback revert``, the GUI and bot
      Revert buttons, a user's ``/model``/``/provider switch`` while
      held). Reason "changed" if the route also moved, else
      "reverted".
    - the write changed the configured route (:func:`route_changed`) and
      ``keep`` is not set. Reason "changed".

    ``keep`` is every writer that is not an explicit user: the agent's
    slash commands, any other non-user command actor, and the workflow
    ``threads.configure`` verb (workflow code is agent-authored). Their
    config saves; the hold, the outage safety net the agent is barred from
    reverting, stays until a user ends it (F3).

    A hold that has expired but is not yet evicted (eviction is lazy) ends
    with reason "expired" whenever this rule ends it: the expiry is the
    truer account of why it is gone.

    Anything else (effort, temperature, instructions, tools, a GUI Save
    resubmitting an unchanged route) keeps the hold.
    """
    active = getattr(tc, "active_llm_fallback", None)
    if active is None:
        return None
    changed = route_changed(before_llm, getattr(tc, "llm_config", None), settings)
    if revert:
        reason = "changed" if changed else "reverted"
    elif changed and not keep:
        reason = "changed"
    else:
        return None
    if _active_fallback_is_expired(active):
        reason = "expired"
    return end_active_fallback_in_place(tc, reason=reason, settings=settings)


def _reportable_destination(raw: str | None, resolved: str | None) -> str:
    """What may be named in a log, a persisted field and the model's context.

    Everything downstream of a refusal is a disclosure channel: a WARNING log,
    a field persisted to disk, a ``GET /threads/{id}/config`` response, and
    note text folded into the next turn's message. Two reductions get it there
    safely.

    The KEY, never the URL. Scheme, host and port carry no userinfo, path or
    query, and the key is also the exact granularity the decision was made at.

    And nothing at all when the field INTERPOLATED, because ``base_url``
    accepts ``${credential:...}`` like every other explicit LLM field, so the
    resolved value can BE a decrypted secret. Keying is not enough on its own:
    a hostname needs no dots, so a bare secret keys to ``http://<the secret>``.
    The cost is that two different references read as the same destination, so
    swapping one for another does not re-note; a credential reference in a
    base URL is pathological enough that losing that precision is fine.
    """
    if contains_credential_reference(raw):
        return "a credential reference"
    return base_url_destination_key(resolved) or "an unparseable address"


def _latch_rejected_destination_note(
    host: LLMConfigHost,
    thread_id: str,
    thread_config: Any,
    rejected: str,
) -> None:
    """Tell the user once that their base_url was ignored, not once per turn.

    ``rejected`` is a destination KEY (scheme, host and port), never a raw
    base URL: see the assignment site for why that distinction is load-bearing.

    Guarded on the REFUSED DESTINATION, not on the note itself: the latch is
    consumed at the start of the next turn, so without this a persistently bad
    config would re-latch on every turn, which is exactly the per-turn
    injection the fallback-note precedent forbids. A changed destination is a
    new fact, so it re-notes. That same guard is what bounds the write: config
    resolution runs on read paths too (thread overview, ``file_read``), and
    without it every one of them would persist a file.

    Best-effort by design. This runs inside per-turn config resolution, so a
    failure to persist the notice must not fail the turn: the security decision
    has already been made and logged at WARNING above, and the note is how the
    user is told, not how the credential is protected.
    """
    # The PARENT ThreadConfig, not its `llm_config` child: the latch fields
    # live on the parent, and pydantic rejects an unknown attribute silently
    # enough (a ValueError into the swallow below) to look like nothing
    # happened.
    if thread_config is None or not thread_id:
        return
    if getattr(thread_config, "rejected_llm_base_url", None) == rejected:
        return
    # One pending note, one slot. A fallback note already waiting is the end of
    # an episode the model is mid-way through and has not been told about yet;
    # overwriting it would drop that fact entirely. Deferring costs nothing:
    # nothing is written, so the guard above still misses next turn and the
    # notice re-latches once the slot is free.
    if getattr(thread_config, "pending_fallback_note", None):
        logger.debug(
            "Deferring the rejected-destination note for thread %s; a "
            "fallback note is already pending", thread_id,
        )
        return
    try:
        thread_config.rejected_llm_base_url = rejected
        thread_config.pending_fallback_note = rejected_destination_note_stamp(rejected)
        if host.thread_config_manager.save_config(thread_config):
            host.invalidate_thread_config_cache(thread_id)
        else:
            logger.warning(
                "Could not persist the rejected-base_url notice for thread %s; "
                "the destination was still refused", thread_id,
            )
    except Exception:  # noqa: BLE001 - the notice is not the control
        # WARNING, not debug. This swallow exists so a notice failure cannot
        # fail a turn, but it once hid a plain programming error (the wrong
        # config object was passed) for a full test run. A control that cannot
        # fail the turn still has to be able to complain.
        logger.warning(
            "Failed to latch rejected-destination note for thread %s; the "
            "destination was still refused", thread_id, exc_info=True,
        )


def _clear_rejected_destination(
    host: LLMConfigHost,
    thread_id: str,
    thread_config: Any,
) -> None:
    """Forget a past refusal once the thread names an accepted destination.

    Without this the field means "ever refused" and never stops meaning it: it
    would pin ``has_persistable_state()`` true forever, so the config file could
    never be deleted again, and a bad-then-fixed-then-same-bad sequence would
    be silent, because the latch guard above would still match. Clearing here
    makes it mean "currently refused", which is the only reading either of
    those behaviours is correct under.
    """
    if thread_config is None or not thread_id:
        return
    if getattr(thread_config, "rejected_llm_base_url", None) is None:
        return
    try:
        thread_config.rejected_llm_base_url = None
        if host.thread_config_manager.save_config(thread_config):
            host.invalidate_thread_config_cache(thread_id)
    except Exception:  # noqa: BLE001 - bookkeeping, not the control
        logger.warning(
            "Failed to clear the rejected-destination marker for thread %s",
            thread_id, exc_info=True,
        )


def rejected_destination_note_stamp(rejected: str) -> dict[str, Any]:
    """The once-only note for a per-thread base_url the gate refused.

    Reuses the fallback-note stamp rather than inventing a second notice path:
    the shape is the same (a persisted, once-only explanation that the
    EFFECTIVE config differs from the REQUESTED one) and, more importantly, the
    stamped ``text`` is the exact-suffix strip contract every reader already
    honours, so history strips it from the rendered bubble and re-emits it as a
    typed notice for free. ``kind="destination"`` is what stops it rendering as
    a model switch (``agent_history._fallback_notice_summary``).
    """
    from ..vendor.react_agent.nodes import fallback_note_stamp

    return fallback_note_stamp(
        {"reason": "unconfigured_destination"},
        kind="destination",
        phase="rejected",
        text=(
            "[System info]: This thread is configured with a custom model "
            f"endpoint ({rejected}) that this deployment is not set up to use, "
            "so it was ignored and the configured provider answered instead. "
            "The server's provider credential is deliberately never sent to an "
            "address the deployment has not been configured for. To use this "
            "endpoint, set an api_key on this thread as well, or ask an "
            "administrator to configure it. Tell the user this if it is "
            "relevant to what they asked."
        ),
    )


def clear_active_llm_fallback(
    host: LLMConfigHost,
    thread_id: str,
    *,
    reason: str,
    expected_activated_at: Any = None,
):
    """Clear a thread's active fallback hold and latch the model-facing end note.

    The load-and-save wrapper over :func:`end_active_fallback_in_place` for a
    clear that is not part of a config write (the expiry sweep, the turn-start
    eviction and the primary reclaim, #439). Stamps
    ``ThreadConfig.pending_fallback_note`` so the next turn (any source) tells
    the model which model it is on now (persisted-context principle; the
    latch shape is the ``fallback_note`` message stamp). ``reason`` is
    "expired", "reverted", "changed" or "recovered".

    ``expected_activated_at`` pins the clear to ONE hold: when given and the
    hold on disk was activated at a different time (a revert and a new hold
    landed between the caller's read and this one), nothing is cleared.
    Returns the cleared ``ActiveLLMFallback`` record, or None when there was
    nothing to clear or the save failed.
    """
    if not thread_id:
        return None
    tc = host.thread_config_manager.get_config(thread_id)
    if tc is None:
        return None
    current = tc.active_llm_fallback
    if (
        expected_activated_at is not None
        and current is not None
        and ensure_aware_utc(current.activated_at)
        != ensure_aware_utc(expected_activated_at)
    ):
        return None
    active = end_active_fallback_in_place(
        tc, reason=reason, settings=getattr(host, "settings", None)
    )
    if active is None:
        return None
    # Always save (never delete): the latch itself is state worth keeping even
    # on an otherwise-default config; the consume path runs the save-or-delete
    # choice once the latch is gone.
    if not host.thread_config_manager.save_config(tc):
        logger.warning("Failed to clear LLM fallback for thread %s", thread_id)
        return None
    host.invalidate_thread_config_cache(thread_id)
    logger.info(
        "Cleared %s LLM fallback for thread %s (%s/%s)",
        reason, thread_id, active.provider, active.model,
    )
    return active


def clear_expired_llm_fallback_if_idle(
    host: LLMConfigHost,
    thread_id: str,
) -> bool:
    """Clear an expired active fallback once no turn is using that thread."""
    if not thread_id:
        return False
    tc = host.thread_config_manager.get_config(thread_id)
    if tc is None:
        return False
    active = tc.active_llm_fallback
    if active is None or not _active_fallback_is_expired(active):
        return False
    if _thread_is_busy(host, thread_id):
        return False
    return clear_active_llm_fallback(host, thread_id, reason="expired") is not None


def consume_pending_fallback_note(
    host: LLMConfigHost,
    thread_id: str,
) -> dict[str, Any] | None:
    """Pop the latched end-note stamp for this thread's next turn, or None.

    Clearing the latch persists BEFORE the note is returned; if that save
    fails the note is withheld this turn (deferred to a later successful
    consume) rather than risking a duplicate injection every turn.
    """
    if not thread_id:
        return None
    tc = host.thread_config_manager.get_config(thread_id)
    note = getattr(tc, "pending_fallback_note", None) if tc is not None else None
    if not note:
        return None
    tc.pending_fallback_note = None
    saved = (
        host.thread_config_manager.save_config(tc)
        if tc.has_persistable_state()
        else host.thread_config_manager.delete_config(thread_id)
    )
    if not saved:
        logger.warning(
            "Failed to clear pending fallback note for thread %s; "
            "withholding it this turn", thread_id,
        )
        return None
    host.invalidate_thread_config_cache(thread_id)
    return dict(note)


def activate_temporary_llm_fallback(
    host: LLMConfigHost,
    thread_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist the selected fallback as this thread's temporary effective LLM.

    The hold duration is taken from a user-approved choice on the payload when
    present (``hold_permanent`` for an until-manually-reverted hold, or
    ``hold_seconds`` for a specific duration), otherwise from the global
    ``llm_fallback_hold_seconds`` default. A permanent hold persists an
    ``ActiveLLMFallback`` with ``expires_at=None``; a non-positive,
    non-permanent hold persists nothing (no cross-turn hold).

    The hold's ``hold_origin`` is "user" when the payload carries a human's
    approval (``hold_origin`` from the consent decision, or a permanent
    hold, which only a human can pick) and "automatic" otherwise (#439: the
    primary reclaim never auto-ends a hold a human chose).
    """
    permanent = bool(payload.get("hold_permanent"))
    hold_origin = (
        "user" if permanent or payload.get("hold_origin") == "user" else "automatic"
    )
    if not permanent:
        raw_hold = payload.get("hold_seconds")
        if raw_hold is None:
            raw_hold = getattr(host.settings, "llm_fallback_hold_seconds", 7200)
        try:
            hold_seconds = int(raw_hold or 0)
        except (TypeError, ValueError):
            hold_seconds = 7200
        hold_seconds = max(0, min(604800, hold_seconds))
    else:
        hold_seconds = 0

    if not thread_id or (not permanent and hold_seconds <= 0):
        return {"hold_seconds": hold_seconds, "expires_at": None, "permanent": permanent}

    provider = str(payload.get("to_provider") or "").strip()
    model = str(payload.get("to_model") or "").strip()
    source_provider = str(payload.get("from_provider") or "").strip()
    source_model = str(payload.get("from_model") or "").strip()
    if not provider or not model:
        return {"hold_seconds": hold_seconds, "expires_at": None, "permanent": permanent}

    activated_at = utc_now()
    expires_at = None if permanent else activated_at + timedelta(seconds=hold_seconds)
    tc = host.thread_config_manager.get_config(thread_id)
    if tc is None:
        tc = ThreadConfig(thread_id=thread_id)
    # A hold-end note latched by a previous hold's expiry/revert is obsolete
    # the moment a new hold activates: delivering "back on the primary" while
    # a different fallback is live would misinform the model. The swap note
    # for THIS activation supersedes it. A pending note of another kind (the
    # rejected-destination notice) is still true and stays, including one the
    # dropped end note had folded in (#458).
    pending = tc.pending_fallback_note
    if isinstance(pending, dict) and pending.get("phase") == "end":
        tc.pending_fallback_note = restore_folded_notes(pending)
    tc.active_llm_fallback = ActiveLLMFallback(
        provider=provider,
        model=model,
        source_provider=source_provider,
        source_model=source_model,
        hold_seconds=hold_seconds,
        activated_at=activated_at,
        expires_at=expires_at,
        provider_route=payload.get("to_provider_route"),
        openai_api_mode=payload.get("to_openai_api_mode"),
        reason=payload.get("reason"),
        http_status=payload.get("http_status"),
        hold_origin=hold_origin,
    )
    if not host.thread_config_manager.save_config(tc):
        logger.warning("Failed to activate LLM fallback for thread %s", thread_id)
    else:
        host.invalidate_thread_config_cache(thread_id)
        logger.warning(
            "Activated temporary LLM fallback for thread %s: %s/%s for %s",
            thread_id,
            provider,
            model,
            "permanent (until reverted)" if permanent else f"{hold_seconds}s",
        )
    return {
        "hold_seconds": hold_seconds,
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
        "permanent": permanent,
    }


def _speaks_openai_wire(provider: str | None, provider_route: str | None) -> bool:
    """True when ``openai_api_mode`` is meaningful for this provider/route
    pair (#153). ONE spelling for the primary and fallback-candidate gates;
    unregistered/"custom" providers pass via the openai_compat route
    default, so the gate never nulls a provider that reads the mode."""
    return bool(
        is_openai_compatible_provider(provider) or provider_route == "openai_compat"
    )


def get_llm_config_for_thread(
    host: LLMConfigHost,
    thread_id: str = "",
    acting_user_id: str | None = None,
    *,
    ignore_active_fallback: bool = False,
) -> LLMConfig:
    """Build LLMConfig with per-thread overrides applied on top of global settings.

    ``acting_user_id`` is the turn's authenticated user, used ONLY as the
    credential-owner fallback when the thread has no ``thread_owners`` row
    (dev-todo #76): autonomous turns run on synthetic, never-claimed thread
    ids (``todo-<id>``, trigger threads), and without an owner the vault
    lookup narrows to system-owned credentials, silently diverging from the
    interactive path whenever the LLM credential is a user-owned vault
    record. An existing owner row always wins over the acting user.

    ``ignore_active_fallback`` resolves the CONFIGURED primary as if no hold
    existed: the route a reclaim probe must test (#439). That path is a pure
    read, because it runs off the turn lock, in the background: it evicts
    nothing, latches or clears no rejected-destination note, and builds no
    activation or consent callback. The E10-01 destination gate still
    decides the destination, exactly as for a turn: a probe never carries
    the operator's key to an address the deployment is not configured for.
    """
    if thread_id and not ignore_active_fallback:
        clear_expired_llm_fallback_if_idle(host, thread_id)

    tc_obj = None
    tc = None
    active_fallback = None
    if thread_id:
        tc_obj = host.thread_config_manager.get_config(thread_id)
        if tc_obj:
            tc = tc_obj.llm_config
            if not ignore_active_fallback:
                active_fallback = tc_obj.active_llm_fallback

    def resolve(attr: str, global_value: Any) -> Any:
        thread_value = getattr(tc, attr, None) if tc else None
        return _resolve_thread_llm_override(thread_value, global_value)

    provider = normalize_llm_provider(resolve("provider", host.settings.llm_provider))
    configured_provider = provider
    global_provider = normalize_llm_provider(host.settings.llm_provider)
    if active_fallback:
        provider = normalize_llm_provider(active_fallback.provider)
    provider_route = resolve_provider_route(
        provider,
        route_override=(
            active_fallback.provider_route
            if active_fallback and active_fallback.provider_route
            else getattr(tc, "provider_route", None) if tc else None
        ),
        global_route=getattr(host.settings, "llm_provider_route", None),
    )
    openai_api_mode = (
        active_fallback.openai_api_mode
        if active_fallback and active_fallback.openai_api_mode
        else resolve("openai_api_mode", host.settings.openai_api_mode)
    )
    if openai_api_mode and not _speaks_openai_wire(provider, provider_route):
        # The mode is an OpenAI-wire concept. Carrying it onto google or
        # anthropic effective configs only fed the overview a wire the
        # provider does not speak (#153: `cliproxy Antigravity (responses)`
        # on a host with OPENAI_API_MODE set). Behavior-neutral at dispatch:
        # every consumer spells `mode or <provider default>` and the
        # non-openai factories never read it (providers.py notes the stray
        # field as ignorable at DEBUG); this gate just stops the display
        # layers from believing it.
        openai_api_mode = None
    model = resolve("model", host.settings.llm_model)
    if active_fallback:
        model = active_fallback.model
    temperature = resolve("temperature", host.settings.llm_temperature)
    max_tokens = resolve("max_tokens", host.settings.llm_max_tokens)
    extended_thinking = resolve("extended_thinking", host.settings.llm_extended_thinking)
    reasoning_effort = resolve("reasoning_effort", host.settings.llm_reasoning_effort)
    # Clamp onto the resolved model's supported ladder so LLMConfig always
    # carries an effort value the provider can honor ("off" stays explicit and
    # wins over extended_thinking inside the provider factories).
    reasoning_effort = _clamp_reasoning_effort_for_model(
        provider,
        model,
        reasoning_effort,
        provider_route,
    )
    thinking_display = resolve(
        "thinking_display", getattr(host.settings, "llm_thinking_display", None)
    )
    use_model_defaults = resolve("use_model_defaults", host.settings.llm_use_model_defaults)
    context_length_override = _positive_int(
        resolve("context_length", getattr(host.settings, "llm_context_length", None))
    )
    ollama_num_ctx_override = _positive_int(
        resolve("ollama_num_ctx", getattr(host.settings, "llm_ollama_num_ctx", None))
    )

    top_p = host.settings.llm_top_p
    frequency_penalty = host.settings.llm_frequency_penalty
    presence_penalty = host.settings.llm_presence_penalty

    # When use_model_defaults is enabled, don't send temperature/top_p/frequency_penalty/
    # presence_penalty — let the provider apply model-specific optimal defaults.
    if use_model_defaults:
        temperature = None
        top_p = None
        frequency_penalty = None
        presence_penalty = None

    owner_user_id = (
        host.accounts_repo.get_thread_owner(thread_id)
        if thread_id and hasattr(host, "accounts_repo")
        else None
    )
    if owner_user_id is None and acting_user_id:
        # Unclaimed (usually synthetic autonomous) thread: resolve
        # credentials as the acting user so their user-owned vault records
        # apply exactly as on an interactive thread. See the docstring.
        owner_user_id = acting_user_id
    credential_vault = getattr(host, "credential_vault", None)

    provider_credentials: dict[str, Any] = {}

    def vault_credential_for(credential_provider: str):
        credential_provider = normalize_llm_provider(credential_provider)
        if credential_provider not in provider_credentials:
            provider_credentials[credential_provider] = get_llm_provider_credential(
                credential_provider,
                vault=credential_vault,
                owner_user_id=owner_user_id,
                thread_id=thread_id or None,
            )
        return provider_credentials[credential_provider]

    def resolve_explicit_secret(value: str | None, credential_provider: str) -> str | None:
        return resolve_credential_references(
            value,
            vault=credential_vault,
            owner_user_id=owner_user_id,
            provider=credential_provider,
            thread_id=thread_id or None,
        )

    provider_credential = vault_credential_for(provider)

    # Resolve base_url: per-thread override > global when the thread is using
    # the global provider. Empty string ("") = explicit direct API.
    active_uses_configured_provider = (
        not active_fallback or provider == configured_provider
    )

    # SECURITY GATE (E10-01). The per-thread `base_url` is caller-supplied and
    # the route that sets it is deliberately NOT admin-gated, so without this a
    # non-admin names an address and the server mails the OPERATOR's provider
    # key to it, on every turn, along with the global system prompt. The check
    # lives HERE rather than on the route because `thread_configs/<id>.json` is
    # reachable by `file_write`, a seed tool (P4-03): a validated PATCH schema
    # is bypassed by one file write.
    #
    # A redirection is refused only when the OPERATOR's credential would ride
    # to it. A caller spending their OWN key at their own address is the
    # existing bring-your-own-endpoint capability and is left alone. There is
    # deliberately NO role exemption: the threat this placement was chosen for
    # is a config file planted by `file_write`, whose author is not the thread
    # owner, and on the documented solo deployment the default user IS the
    # admin, so an admin exemption would disable the control exactly where the
    # planted-file threat lives.
    #
    # Ask about the key that will ACTUALLY SHIP, not about whether the caller
    # owns one somewhere. The two are different questions because the key
    # precedence below is thread override > vault record > environment: a
    # caller who owns any user-owned record for this provider owns "a"
    # credential, but if their thread also names the operator's record as an
    # explicit override then the operator's key is what leaves. So this
    # mirrors that precedence arm for arm, with one exception spelled out at
    # the assignment far below: on the GLOBAL CLIProxy the deployment's key
    # ships even past a caller-owned record. Answering "the caller's own"
    # here is still the right input to the gate, since that one key is only
    # ever handed out for the global host (`global_cliproxy_key_for`).
    thread_api_key_raw = resolve("api_key", None) if active_uses_configured_provider else None
    thread_api_key = (
        resolve_explicit_secret(thread_api_key_raw, provider)
        if thread_api_key_raw is not None
        else None
    )
    # ONE question, asked once and reused by the assignment far below. The
    # RESOLVED key decides, because a falsy one is not "no key": the provider
    # factory backfills the operator's env key whenever `config.api_key` is
    # empty, so an empty secret field would otherwise buy a caller the operator
    # credential at an address of their choosing while looking like they had
    # brought their own. An empty override therefore falls through to the arms
    # below, on BOTH sites.
    #
    # They have to stay one variable rather than two equivalent-looking tests.
    # When this asked about the resolved value and the assignment asked about
    # raw presence, a `${credential:<own-record>.<empty-field>}` override was a
    # complete bypass: provenance skipped to the vault arm and answered "the
    # caller's own key", while the empty string shipped and the factory
    # backfilled the operator's. One record satisfied both halves.
    thread_supplies_key = bool(thread_api_key)
    if thread_supplies_key:
        key_is_callers_own = secret_is_caller_owned(
            thread_api_key_raw, vault=credential_vault, owner_user_id=owner_user_id
        )
    elif provider_credential and provider_credential.api_key:
        # The vault lookup already narrows to records this caller may read, so
        # a user-owned one here is the caller's own.
        key_is_callers_own = provider_credential.owner_type == "user"
    else:
        # Environment or settings, i.e. the deployment's.
        key_is_callers_own = False

    rejected_destination: str | None = None

    def refuse_destination(
        candidate: str | None, *, raw: str | None, reported: str | None = None
    ) -> bool:
        """True when *candidate* may not carry the key resolved above.

        Applied at EVERY caller-provenance destination source, not just the
        per-thread field. A vault record the caller wrote carries a base_url
        too, and it is consulted even by a thread that names no destination of
        its own, so gating only the obvious field left the same theft one
        indirection away.
        """
        nonlocal rejected_destination
        if not candidate or key_is_callers_own:
            return False
        if not destination_redirects_away_from_config(
            candidate,
            configured=configured_llm_destinations(
                provider, provider_route=provider_route, settings=host.settings
            ),
        ):
            return False
        # Fall through to the configured destination rather than refusing the
        # turn: the operator's rule is to make the bad artifact inert, not to
        # stop the agent acting. The user is told once, via the note latched
        # below. First refusal wins the notice; they name the same problem.
        if rejected_destination is None:
            rejected_destination = reported or _reportable_destination(raw, candidate)
        logger.warning(
            "Thread %s names LLM destination %s, which is not one this "
            "deployment is configured for; ignoring it and using the "
            "configured provider so the operator credential is not sent "
            "there. Set the thread's own api_key to use this address.",
            thread_id,
            rejected_destination,
        )
        return True

    base_url: str | None = None
    thread_named_destination = bool(
        tc and tc.base_url is not None and active_uses_configured_provider
    )
    if thread_named_destination and tc is not None:
        candidate = resolve_explicit_secret(tc.base_url or None, provider)
        if refuse_destination(candidate, raw=tc.base_url):
            thread_named_destination = False
        else:
            base_url = candidate

    if not thread_named_destination:
        if provider != global_provider:
            # Per-thread provider differs from global. CLIProxy fronts both
            # providers on one host, so derive the matching URL from the
            # global one. Without this, the "Anthropic (Subscription)"
            # per-thread option silently falls through to api.anthropic.com
            # direct + ANTHROPIC_DIRECT_API_KEY, billing per-token instead of
            # using the subscription, and the openai arm lands on
            # api.openai.com holding a proxy-local key that will not
            # authenticate there. Derived from settings, so this arm is CONFIG
            # provenance by construction and the gate above must never see it.
            base_url = cliproxy_base_url_for_provider(provider, host.settings.llm_base_url)
        else:
            base_url = resolve_explicit_secret(host.settings.llm_base_url, provider)

    if not base_url and provider_credential and provider_credential.base_url:
        # The second caller-provenance destination source. A SYSTEM-owned
        # record is the operator's own configuration and is not gated; a
        # user-owned one is a caller-supplied address like any other, and
        # `auth_write` lets an agent create those.
        #
        # Tested as "is it explicitly the operator's", NOT as "is it not the
        # caller's". The two spellings agree on the two real values and differ
        # on everything else, and the difference decides whether an UNKNOWN
        # provenance is gated or waved through. This site and the
        # `key_is_callers_own` one above want opposite defaults, so neither
        # value of the field is safe at both: the only arrangement that fails
        # closed at both is for each to name the value it is willing to act on.
        if provider_credential.owner_type == "system" or not refuse_destination(
            provider_credential.base_url,
            raw=provider_credential.base_url,
            # Named by provenance rather than keyed. The value is a decrypted
            # vault field, so it gets the treatment an interpolated one gets:
            # a base URL that arrived as a secret must not be keyed into a
            # WARNING log, a persisted field and the model's next turn just
            # because it happens not to spell `${credential:...}` itself.
            reported="an address from a stored credential",
        ):
            base_url = provider_credential.base_url
    if not base_url:
        base_url = resolve_provider_base_url(
            provider,
            provider_route=provider_route,
            settings=host.settings,
            include_default=False,
        )

    if ignore_active_fallback:
        # A pure read (see the docstring): the refusal above already chose
        # the configured destination; the note bookkeeping is the turn's job.
        pass
    elif rejected_destination is not None:
        _latch_rejected_destination_note(host, thread_id, tc_obj, rejected_destination)
    else:
        # Unconditional, not just when a destination was accepted: removing the
        # offending base_url is the natural fix and has to clear the marker too,
        # or it would stay set forever. Cheap, because the clear early-returns
        # when there is nothing to forget.
        _clear_rejected_destination(host, thread_id, tc_obj)

    def global_route_key(for_provider: str) -> str | None:
        """A stored credential for the GLOBAL provider, for a cross-provider
        route: it outranks the settings slot on the global route itself, so it
        must here too (`global_cliproxy_key_for`). Asked only across providers,
        so a same-provider thread costs no second vault read.

        A record that names an address other than the global one is a key for
        THAT address (a direct `sk-ant` key naming api.anthropic.com), not the
        proxy's: the same reading the thread provider's own record gets, so
        the settings slot answers instead."""
        if for_provider == global_provider:
            return None
        global_credential = vault_credential_for(global_provider)
        if not global_credential or not global_credential.api_key:
            return None
        named = global_credential.base_url
        if named and base_url_destination_key(named) != base_url_destination_key(
            getattr(host.settings, "llm_base_url", None)
        ):
            return None
        return global_credential.api_key

    # Resolve the API key: the thread's own override, then `stored_llm_key_for`
    # (the global route's key for a route onto the global CLIProxy from another
    # provider, then the vault record, then the per-provider env key and the
    # generic proxy-mode key). Lets a thread point at a different CLIProxy
    # sidecar with its own auth without touching global settings.
    #
    # This is `key_is_callers_own`'s precedence with ONE difference, and the
    # difference is safe by construction rather than by the gate: on the
    # global proxy the deployment's key ships even where the caller owns a
    # record, because that record is a key for the PROVIDER and the proxy
    # rejects it. `global_cliproxy_key_for` hands that key out for the global
    # host only, so a caller whose own key licensed an address of their
    # choosing still gets their own key at that address and nothing else.
    if thread_supplies_key:
        api_key = thread_api_key
    else:
        api_key = stored_llm_key_for(
            provider,
            base_url,
            settings=host.settings,
            credential=provider_credential,
            global_key=global_route_key(provider),
        )
    # A proxy key with no address goes to the proxy, not to the vendor: the
    # global route may have moved off the CLIProxy this thread still uses.
    base_url = gatekeeper_base_url(provider, base_url, api_key, settings=host.settings)

    probe_base_url = base_url
    if not probe_base_url and provider in _LOCAL_PROVIDER_IDS:
        probe_base_url = resolve_provider_base_url(
            provider,
            provider_route=provider_route,
            settings=host.settings,
            include_default=True,
        )

    context_length = context_length_override
    ollama_num_ctx = ollama_num_ctx_override
    if model and probe_base_url and is_local_llm_base_url(probe_base_url):
        server_type = detect_local_server_type(probe_base_url, api_key=api_key)
        if context_length is None:
            context_length = query_local_context_length(
                str(model),
                probe_base_url,
                api_key=api_key,
                server_type=server_type,
            )
        if ollama_num_ctx is None and (server_type == "ollama" or provider == "ollama"):
            detected_num_ctx = query_ollama_num_ctx(
                str(model),
                probe_base_url,
                api_key=api_key,
            )
            if detected_num_ctx:
                if context_length_override and detected_num_ctx > context_length_override:
                    ollama_num_ctx = context_length_override
                else:
                    ollama_num_ctx = detected_num_ctx

    if model and context_length:
        register_model_metadata(
            model_id=str(model),
            name=str(model),
            context_length=context_length,
        )

    def base_url_for_provider(fallback_provider: str) -> str | None:
        if fallback_provider == provider:
            return base_url
        fallback_credential = vault_credential_for(fallback_provider)
        if fallback_provider == global_provider:
            resolved_global_base = resolve_explicit_secret(
                host.settings.llm_base_url,
                fallback_provider,
            )
            if resolved_global_base:
                return resolved_global_base
        # Never reads the per-thread base_url, so a refused destination cannot
        # reappear on a fallback candidate: this chain is settings, vault and
        # registry only.
        derived = cliproxy_base_url_for_provider(fallback_provider, host.settings.llm_base_url)
        if derived:
            return derived
        if fallback_credential and fallback_credential.base_url:
            return fallback_credential.base_url
        env_base_url = resolve_provider_base_url(
            fallback_provider,
            provider_route=resolve_provider_route(
                fallback_provider,
                global_route=getattr(host.settings, "llm_provider_route", None),
            ),
            settings=host.settings,
            include_default=False,
        )
        if env_base_url:
            return env_base_url
        return None

    def api_key_for_provider(
        fallback_provider: str,
        fallback_base_url: str | None,
    ) -> str | None:
        if fallback_provider == provider and thread_supplies_key:
            # The guard makes the two providers the same string, so this is
            # exactly the key resolved above (see `thread_supplies_key`); it
            # used to re-resolve, decrypting the same secret a second time.
            return thread_api_key
        return stored_llm_key_for(
            fallback_provider,
            fallback_base_url,
            settings=host.settings,
            credential=vault_credential_for(fallback_provider),
            global_key=global_route_key(fallback_provider),
        )

    fallbacks: list[LLMFallbackConfig] = []
    for fallback_ref in _parse_llm_fallback_models(
        getattr(host.settings, "llm_fallback_models", "")
    ):
        fallback_provider, fallback_model = _split_llm_fallback_ref(
            fallback_ref,
            str(provider),
        )
        if not fallback_model or (
            fallback_provider == provider and fallback_model == model
        ):
            continue
        fallback_base_url = base_url_for_provider(fallback_provider)
        fallback_api_key = api_key_for_provider(fallback_provider, fallback_base_url)
        fallback_base_url = gatekeeper_base_url(
            fallback_provider, fallback_base_url, fallback_api_key, settings=host.settings
        )
        if gatekeeper_key_astray(fallback_provider, fallback_base_url, fallback_api_key):
            # A fallback that can only fail, after handing the proxy's key to
            # the vendor: no proxy address is known for it.
            logger.debug(
                "Skipping fallback %s/%s: only a CLIProxy key is stored for it and"
                " no proxy address is known",
                fallback_provider,
                fallback_model,
            )
            continue
        fallback_route = (
            provider_route
            if fallback_provider == provider
            else resolve_provider_route(
                fallback_provider,
                global_route=getattr(host.settings, "llm_provider_route", None),
            )
        )
        fallbacks.append(
            LLMFallbackConfig(
                provider=fallback_provider,
                provider_route=fallback_route,
                model=fallback_model,
                api_key=fallback_api_key,
                base_url=fallback_base_url,
                openai_api_mode=(
                    resolve("openai_api_mode", host.settings.openai_api_mode)
                    if _speaks_openai_wire(fallback_provider, fallback_route)
                    else None  # same gate as the primary (#153)
                ),
                context_length=None,
                ollama_num_ctx=None,
            )
        )

    # Consent policy for model switches (transport fallback + refusal swap):
    # effective mode = thread override else global, None-inherit via resolve().
    # The policy crosses the vendored boundary ONLY inside the decision
    # callback's closure; LLMConfig carries no mode fields.
    fallback_switch_mode = resolve(
        "fallback_switch_mode", getattr(host.settings, "llm_fallback_switch_mode", "auto")
    )
    refusal_swap_mode = resolve(
        "refusal_swap_mode", getattr(host.settings, "llm_refusal_swap_mode", "ask")
    )
    fallback_prompt_timeout = getattr(
        host.settings, "llm_fallback_prompt_timeout_seconds", 180
    )
    decision_callback = None
    if thread_id and not ignore_active_fallback:
        from .fallback_approvals import make_fallback_decision_callback

        decision_callback = make_fallback_decision_callback(
            thread_id=thread_id,
            user_id=str(owner_user_id or acting_user_id or ""),
            switch_mode=fallback_switch_mode,
            refusal_mode=refusal_swap_mode,
            prompt_timeout_seconds=fallback_prompt_timeout,
            default_hold_seconds=getattr(host.settings, "llm_fallback_hold_seconds", 7200),
        )

    return LLMConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=temperature,
        max_tokens=max_tokens,
        top_p=top_p,
        top_k=host.settings.llm_top_k,
        frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
        reasoning_effort=reasoning_effort,
        extended_thinking=extended_thinking,
        thinking_display=thinking_display,
        # Stable cache-routing key so stateless full-history replay can hit
        # upstream prefix caches (see the LLMConfig field comment). Synthetic
        # thread ids (todo-<id>, trigger threads) are stable per logical
        # conversation, which is exactly the granularity the cache wants.
        prompt_cache_key=f"nym-{thread_id}" if thread_id else None,
        context_length=context_length,
        ollama_num_ctx=ollama_num_ctx,
        provider_route=provider_route,
        openai_api_mode=openai_api_mode,
        stream_max_retries=host.settings.llm_stream_max_retries,
        stream_retry_initial_delay=host.settings.llm_stream_retry_initial_delay,
        stream_retry_max_delay=host.settings.llm_stream_retry_max_delay,
        fallback_hold_seconds=getattr(host.settings, "llm_fallback_hold_seconds", 7200),
        fallbacks=fallbacks,
        fallback_activation_callback=(
            (lambda payload: activate_temporary_llm_fallback(host, thread_id, payload))
            if thread_id and not ignore_active_fallback
            else None
        ),
        fallback_decision_callback=decision_callback,
    )
