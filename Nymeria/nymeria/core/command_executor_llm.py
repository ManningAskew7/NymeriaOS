"""LLM-domain command bodies for the central command service.

House style: new backend handler families live in their own domain mixin
module rather than being appended to the ~5,000-line ``command_service.py``.
``_CommandExecutor`` inherits :class:`LLMCommandsMixin`, which owns the
``/fallback`` family (chain verbs plus the consent children, each a
registered child path), ``/think`` (catalog aliases ``/reasoning`` and
``/thinking``; scope-aware since the 2026-07 config-group migration: with an
active thread it writes that thread's llm_config, an explicit trailing
``global``/``thread`` token overrides), and the ``/provider`` family ported
from the retired CLI ``triggers/cli/commands/provider.py`` module (minus the
CLI-local credential file, which was retired with it: provider secrets live
in backend settings/env and the credential vault). The chained ``/provider
setup`` flow lives in the sibling ``command_executor_provider_setup.py``
mixin and the ``/provider cliproxy`` OAuth chain in
``command_executor_cliproxy.py``. Handler methods are resolved by
``CommandService.execute`` via ``getattr(executor, "_cmd_<path>")``.

Nothing is imported from ``command_service`` here, so the module stays a
runtime leaf with no import cycle (``command_service`` imports this module,
not the reverse).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

import httpx

if TYPE_CHECKING:
    from ..cliproxy.catalog import CLIProxyProviderSpec
    from ..config.llm_providers import LLMProviderSpec
    from .command_service import _CommandExecutor

from .command_forms import (
    CommandOutput,
    command_data,
    command_error,
    command_info,
    command_success,
    form_option,
    form_payload,
    form_tab,
    radio_field,
    search_field,
    table_cell,
    text_field,
)
from .command_params import BoundArgs

logger = logging.getLogger(__name__)


def _parse_hold_expiry(value: Any) -> datetime | None:
    """Aware-UTC expiry from a thread-config payload, or None if unreadable.

    Both command client shapes serialize through ``model_dump(mode="json")``,
    so the reachable input is an ISO-8601 string with an offset (the model's
    own validator guarantees awareness); the tz guard is one line of
    defence against an unvalidated payload, read as UTC to match that
    validator.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ── Provider catalog (ported from the retired CLI provider command) ──────────

# Maps /provider set credential fields to backend settings keys. Adding a
# provider here requires the matching fields on the /settings model. Only
# these providers have credential-bearing settings fields, so /provider set
# (and the rich credential status) stays scoped to them; switch and test
# accept ANY registered provider spec.
PROVIDER_SECRET_SETTINGS = {
    "anthropic": {
        "api_key": "anthropic_api_key",
        "direct_api_key": "anthropic_direct_api_key",
    },
    "openai": {"api_key": "openai_api_key"},
    "openrouter": {"api_key": "openrouter_api_key"},
}

OPENAI_API_MODES = {"chat_completions", "responses"}
PROVIDERS = tuple(PROVIDER_SECRET_SETTINGS)

_TIER_BADGES = {
    "native": "[NATIVE]",
    "gateway": "[GATEWAY]",
    "unverified": "[UNVERIFIED]",
}
_TIER_ORDER = ("native", "gateway", "unverified")
# Width of a provider's note preview in the /provider list table.
_NOTE_PREVIEW_CHARS = 80
# Where a fallback hold's one reclaim offer can be shown (#439,
# ``fallback_approvals.reclaim_offer_renders``); the GUIs join with #454.
_RECLAIM_OFFER_SURFACES = "a turn from a chat bot or the CLI"

# Claude models DO serve through the proxy's OpenAI-compatible path (the
# proxy translates), but only the anthropic provider path carries the
# CLIProxy treatment (cloak-skip UA + billing fingerprint, both applied in
# ``vendor/react_agent/providers.py``), so the working-but-degraded
# combination gets a warning wherever it can be chosen.
CLAUDE_VIA_OPENAI_ROUTE_WARNING = (
    "a Claude model on the OpenAI-compatible CLIProxy route skips the"
    " Claude OAuth treatment (identity cloak bypass and billing"
    " fingerprint), so identity and subscription tier can drift. Prefer"
    " the claude target: /provider cliproxy claude."
)

_THINK_LEVELS = ("low", "medium", "high", "xhigh", "max")
# The whole /think value space: the registry declares this as the command's
# choices, so the dispatcher rejects exactly what the handler cannot act on
# and the picker's option list cannot drift from the accepted set.
THINK_VALUES = ("off", "on", *_THINK_LEVELS)
THINK_DISPLAY_VALUES = ("summarized", "updates")
# What `/think display` accepts: the two modes, plus `inherit` to drop a
# thread's override so it follows the global default again.
THINK_DISPLAY_INHERIT = "inherit"
THINK_DISPLAY_CHOICES = (*THINK_DISPLAY_VALUES, THINK_DISPLAY_INHERIT)


def _sentence(message: Any) -> str:
    """A provider's error text, closed off so the advice after it reads apart."""
    text = str(message or "").strip() or "unknown error"
    return text if text[-1] in ".!?" else f"{text}."


def _looks_like_field_pair(arg: str, allowed: Mapping[str, str]) -> bool:
    """Whether one ``/provider set`` token is ``field=value`` or a bare key.

    A key may itself hold ``=`` (base64 padding), so only a short word before
    the sign reads as a field name.
    """
    name, sign, _value = arg.partition("=")
    if not sign:
        return False
    folded = name.strip().casefold().replace("-", "_")
    return folded in allowed or bool(re.fullmatch(r"[a-z][a-z_]{0,23}", folded))


def custom_model_tab(placeholder: str, submit_command: str) -> dict[str, Any]:
    """The custom-model escape hatch tab shared by the chained model steps
    (LLM-domain copy over the pure ``command_forms`` contract builders)."""

    return form_tab(
        "Model",
        [text_field("model", label="Model id", placeholder=placeholder)],
        submit_command=submit_command,
    )


def model_select_form(
    options: list[dict[str, Any]], scope: str
) -> dict[str, Any]:
    """The standalone model-picker payload, shared by bare ``/model`` and
    the ``/provider switch`` handoff (one builder so the two cannot drift;
    the chained steps share their tail via ``model_pick_tab`` below)."""

    return form_payload(
        "Select model",
        [
            form_tab(
                "Models",
                [
                    search_field("filter", placeholder="Filter models…"),
                    radio_field("model", options),
                ],
            )
        ],
        submit_command=f"model {{model}} {scope}",
        footer_hint="Enter apply · Esc cancel",
    )


def model_pick_tab(
    options: list[dict[str, Any]],
    preselect: str,
    preselect_meta: str,
    submit_command: str,
) -> dict[str, Any]:
    """The identical tail of the chained model steps (takes ownership of
    ``options``): surface a held decision missing from the listed set as a
    current row, append the custom escape hatch, build the filter + radio
    tab. Everything upstream of this (data source, cache keying, option
    metas, fallbacks) is deliberately per-chain: notably the setup chain's
    model list doubles as its credential probe, so its cache is
    fingerprint-keyed to the pending credentials, while the cliproxy list
    is credential-free."""

    if preselect and all(option["id"] != preselect for option in options):
        options.insert(
            0, form_option(preselect, meta=preselect_meta, current=True)
        )
    options.append(form_option("custom", label="Custom model id…"))
    return form_tab(
        "Model",
        [
            search_field("filter", placeholder="Filter models…"),
            radio_field("model", options),
        ],
        submit_command=submit_command,
    )


# How many models ``/model list`` shows unless asked for all of them.
MODEL_LIST_LIMIT = 25


def format_model_list(
    models: list[dict[str, Any]],
    *,
    source: str,
    current: str = "",
    base_url: str = "",
    every_command: str | None = None,
) -> str:
    """A provider's models as lines, the first :data:`MODEL_LIST_LIMIT` of them
    unless ``every_command`` is None (the caller asked for all). Otherwise it is
    the command that shows the rest, named under a shortened list."""
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url
    from .command_service import fmt_tokens

    def row(m: dict[str, Any]) -> str:
        model_id = m.get("id") or m.get("name", "?")
        ctx_len = m.get("context_length") or m.get("context_window")
        ctx_str = f" | {fmt_tokens(ctx_len)} ctx" if ctx_len else ""
        marker = " (current)" if model_id == current else ""
        return f"- {model_id}{marker}{ctx_str}"

    lines = [f"Available Models: {len(models)} from {source}"]
    shown = models if every_command is None else models[:MODEL_LIST_LIMIT]
    # Group by source only against a CLIProxy pool (it spans every
    # logged-in subscription, and the flat view is how Claude ids read
    # as a bug on a Gemini route) and only when the DISPLAYED rows span
    # more than one source. Direct providers carry owned_by too
    # (OpenAI: system/openai/openai-internal) and there it is noise,
    # so the gate is the runtime's own URL predicate. Headings and
    # rows stay at column 0: the outcome renderer dedents the first
    # body line, so indented group blocks would render lopsided.
    via_cliproxy = bool(base_url) and looks_like_cliproxy_url(base_url)
    owners = {str(m.get("owned_by") or "") for m in shown}
    if via_cliproxy and len({owner for owner in owners if owner}) > 1:
        groups: dict[str, list[dict[str, Any]]] = {}
        for m in shown:
            groups.setdefault(str(m.get("owned_by") or ""), []).append(m)
        for owner in sorted(groups, key=lambda o: (o == "", o)):
            lines.append(f"[{owner or 'unattributed'}]")
            lines.extend(row(m) for m in groups[owner])
    else:
        lines.extend(row(m) for m in shown)
    if len(shown) < len(models):
        lines.append(f"(showing {len(shown)} of {len(models)})")
        lines.append(f"See all of them with `{every_command}`.")
    return "\n".join(lines)


class LLMCommandsMixin:
    """LLM-domain command bodies mixed into ``_CommandExecutor``.

    The host (:class:`nymeria.core.command_service._CommandExecutor`) provides
    ``api``, ``thread_id`` and ``user_id``; the annotations below let the
    static checker see them on the mixin in isolation.
    """

    api: Any
    thread_id: str
    user_id: str
    actor: str
    is_admin: bool | None
    surface: str | None
    _service: Any

    if TYPE_CHECKING:
        def _require_thread(self) -> CommandOutput | None: ...
        def _usage_error(
            self, name: str, *, hint: str | None = None
        ) -> CommandOutput: ...
        def _command_offerable(self, name: str) -> bool: ...
        def _agent(self) -> Any: ...
        async def _list_threads(self) -> list[Any]: ...
        def _current_setting_value(self, key: str) -> Any: ...
        def _alert_applied_agent_settings(
            self, result: dict, new_values: dict, old_values: dict | None = None
        ) -> None: ...

    # ── Fallback chain + consent prompts ──────────────────────────────────

    async def _fallback_thread_allowed(self) -> bool:
        """Owner guard for the thread-scoped fallback surfaces.

        The executor context receives a caller-supplied ``thread_id`` with no
        pre-validated ownership (unlike the REST config path, which runs
        ``_require_thread_access``), so status/revert verify the thread is in
        this user's visible list before reading or clearing its config.
        Admins pass unconditionally, mirroring the REST rule.
        """
        from ..tools.utils import is_admin

        if not self.thread_id:
            return False
        if is_admin(self.user_id, agent=self._agent()):
            return True
        threads = await self._list_threads()
        return any(
            str(t.get("thread_id") or t.get("id") or "") == self.thread_id
            for t in threads
        )

    # ── Active fallback hold (shared display path, #159) ──────────────────

    @staticmethod
    def _hold_from_thread_config(thread_config: Any) -> dict[str, Any] | None:
        """The active, unexpired fallback hold from a thread-config payload.

        Reads the ``GET /threads/{id}/config`` dict shape. Eviction of an
        expired hold is lazy (LLM-build time, idle threads only), so the
        expiry is re-checked here rather than trusted: a stale record must
        not claim an active hold. An unreadable expiry reads as expired for
        the same reason.
        """
        hold = (
            thread_config.get("active_llm_fallback")
            if isinstance(thread_config, dict)
            else None
        )
        if not isinstance(hold, dict):
            return None
        expires = hold.get("expires_at")
        if expires is None:
            return hold  # Permanent hold: only /fallback revert ends it.
        expiry = _parse_hold_expiry(expires)
        if expiry is None or expiry <= datetime.now(timezone.utc):
            return None
        return hold

    def _hold_summary(
        self, hold: Mapping[str, Any], *, include_origin: bool = False
    ) -> str:
        """The one hold line every command text surface shares (#159).

        ``/status``, bare ``/fallback``, and ``/fallback status`` all render
        the hold through this helper (differing only in the label in front),
        so the copy cannot drift between surfaces. The revert pointer is
        actor-aware: ``/fallback revert`` is ``agent_allowed=False`` (the
        agent must not resolve its own model-swap consent), so the agent
        actor is told the revert is the user's, not nudged into a command
        it is hard-refused from.
        """
        provider = str(hold.get("provider") or "?")
        model = str(hold.get("model") or "?")
        origin = ""
        if include_origin:
            origin = (
                f" (from {hold.get('source_model') or '?'}; "
                f"reason: {hold.get('reason') or '?'})"
            )
        expires = hold.get("expires_at")
        if expires is None:
            when = "permanent"
        else:
            expiry = _parse_hold_expiry(expires)
            # Callers filter through _hold_from_thread_config, which drops
            # unparseable expiries; the fallback arm is defence for a
            # future unfiltered caller, not a reachable state.
            when = (
                "until "
                + expiry.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
                + " UTC"
                if expiry is not None
                else "expiry unknown"
            )
        revert = (
            "(user can revert with /fallback revert)"
            if getattr(self, "actor", "user") == "agent"
            else "(revert: /fallback revert)"
        )
        return f"{provider}/{model}{origin} {when} {revert}"

    async def _thread_config_for_display(self) -> dict[str, Any] | None:
        """The active thread's config payload for read-only rendering.

        ``get_thread_config`` is the same source the GUI chip reads and is
        implemented on BOTH command client shapes; the in-process
        thread-config manager is absent in the HTTP shape, which used to
        silently drop the hold section. Access enforcement lives in the
        client (404/refusal for a foreign thread), so any failure renders
        as "nothing to show" rather than an error or a cross-thread leak.
        """
        if not self.thread_id:
            return None
        try:
            thread_config = await self.api.get_thread_config(self.thread_id)
        except Exception:  # noqa: BLE001 - any refusal means nothing to show.
            return None
        return thread_config if isinstance(thread_config, dict) else None

    async def _active_hold_for_display(self) -> dict[str, Any] | None:
        """Access-checked active hold for command rendering, or None."""
        return self._hold_from_thread_config(
            await self._thread_config_for_display()
        )

    # ── The model readout (bare /model and /model show) ───────────────────

    def _model_readout(
        self, settings: Mapping[str, Any], thread_config: Any
    ) -> str:
        """The global model, this thread's override and a live hold.

        Bare ``/model`` shows this above its picker; ``/model show`` is the
        same text alone, so the two cannot drift.
        """
        llm_cfg = (thread_config or {}).get("llm_config") or {}
        thread_model = llm_cfg.get("model")
        lines = [
            f"global: {settings.get('llm_model', '?')} ({settings.get('llm_provider', '?')})"
        ]
        if thread_model:
            lines.append(f"this thread: {thread_model} (override)")
        else:
            lines.append("this thread: using global default")
        # A live hold wins resolution, so the read names it (#236, F2): the
        # same hold line /status renders, plus why it started.
        hold = self._hold_from_thread_config(thread_config)
        if hold is not None:
            lines.append(
                "fallback hold (active): " + self._hold_summary(hold, include_origin=True)
            )
        if hold is not None and getattr(self, "actor", "user") == "user":
            lines.append(
                "set with: /model <name> [global|thread] (a thread model ends the hold)"
            )
        else:
            lines.append("set with: /model <name> [global|thread]")
        return "\n".join(lines)

    async def _cmd_model_show(self, bound: BoundArgs) -> str:
        settings = await self.api.get_settings()
        thread_config = (
            await self.api.get_thread_config(self.thread_id) if self.thread_id else None
        )
        return self._model_readout(settings, thread_config)

    def _hold_release_kwargs(
        self, hold: Mapping[str, Any] | None
    ) -> dict[str, bool]:
        """The hold flag a thread-scope route command sends with its write
        (#236). Empty without a live hold, so that write is unchanged.

        A user's ``/model`` and ``/provider switch`` are an explicit route
        choice and end the hold even when they
        re-assert the configured model (the natural "get me back" move,
        which the route-change diff alone would read as no change). Every
        other actor keeps it (F3): ``/fallback revert`` is the user's, and
        the hold is the outage safety net, so only an explicit user ends
        it. Keyed on ``actor != "user"``, not ``== "agent"``, so the
        declared but unused "system" actor (and any later one) keeps the
        hold too: the closed default, as for the gating carve-out
        (``_agent_settings_write_block``).
        """
        if not hold:
            return {}
        if getattr(self, "actor", "user") == "user":
            return {"clear_active_fallback": True}
        return {"keep_active_fallback": True}

    async def _write_thread_route(
        self, llm_config: dict[str, Any], hold: Mapping[str, Any] | None
    ) -> str:
        """The thread-scope route commands' shared write (``/model ...
        thread``, ``/provider switch ... thread``):
        the route plus the actor's hold flag, under the one hold-release
        rule (#236). Returns the reply suffix naming what happened to a
        live hold ("" without one, so the reply is unchanged)."""
        # An empty route is sent as no route: an empty ``llm_config`` would
        # create one on a thread that has none.
        written = await self.api.update_thread_config(
            self.thread_id,
            user_id=self.user_id,
            **({"llm_config": llm_config} if llm_config else {}),
            **self._hold_release_kwargs(hold),
        )
        return self._hold_outcome_note(hold, written)

    def _hold_outcome_note(
        self, hold: Mapping[str, Any] | None, written: Any
    ) -> str:
        """The reply suffix for a thread-config write that met a live hold:
        ended (naming the fallback it was on) or still active (the shared
        hold line, actor-aware revert pointer). Empty without a hold, so
        the reply stays byte-identical, and when the write result is
        unreadable rather than guessing."""
        if (
            not hold
            or not isinstance(written, Mapping)
            or "active_llm_fallback" not in written
        ):
            return ""
        if written.get("active_llm_fallback"):
            return f" The fallback hold stays active: {self._hold_summary(hold)}"
        return (
            " Ended the fallback hold (was on "
            f"{hold.get('provider') or '?'}/{hold.get('model') or '?'})."
        )

    async def _cmd_fallback(self, bound: BoundArgs) -> str:
        """Bare ``/fallback``: the chain listing, as it has always been.

        Every verb (list/add/remove/set/clear and the consent family) is a
        registered child path, so the registry's longest-prefix match routes
        it to ``_cmd_fallback_<sub>`` and nothing but the bare form reaches
        here.
        """
        return await self._cmd_fallback_list(bound)

    async def _cmd_fallback_list(self, bound: BoundArgs) -> str:
        settings = await self.api.get_settings()
        chain = self._fallback_chain(settings)
        primary = str(settings.get("llm_model", "") or "").strip() or "Unknown"
        provider = str(settings.get("llm_provider", "") or "").strip()
        lines = [f"Primary: {primary}" + (f" ({provider})" if provider else "")]
        hold = await self._active_hold_for_display()
        if hold is not None:
            # Above the chain: while a hold runs, the chain listing alone
            # reads as "you are on the primary", which is exactly the
            # dishonesty #159 was filed about.
            lines.append(
                "Active hold (this thread): " + self._hold_summary(hold)
            )
        if chain:
            lines += [f"  {i}. {model}" for i, model in enumerate(chain, start=1)]
        else:
            lines.append("  (no fallback models configured)")
        return "Model Fallbacks\n" + "\n".join(lines)

    async def _cmd_fallback_add(self, bound: BoundArgs) -> str | CommandOutput:
        model = str(bound.get("model") or "").strip()
        position = bound.get("position")
        if position is not None and position < 1:
            return command_error("Position must be 1 or greater.")
        settings = await self.api.get_settings()
        chain = self._fallback_chain(settings)
        next_chain = [m for m in chain if m != model]
        if position is None:
            next_chain.append(model)
        else:
            next_chain.insert(min(position - 1, len(next_chain)), model)
        return await self._save_fallback_chain(
            next_chain, f"Added fallback model: {model}"
        )

    async def _cmd_fallback_remove(self, bound: BoundArgs) -> str | CommandOutput:
        model = str(bound.get("model") or "").strip()
        settings = await self.api.get_settings()
        chain = self._fallback_chain(settings)
        next_chain = [m for m in chain if m != model]
        if len(next_chain) == len(chain):
            return command_error(f"Fallback model is not configured: {model}")
        return await self._save_fallback_chain(
            next_chain, f"Removed fallback model: {model}"
        )

    async def _cmd_fallback_set(self, bound: BoundArgs) -> str | CommandOutput:
        next_chain = self._dedupe_models(bound.get("models") or [])
        if not next_chain:
            # The binder guarantees at least one token, but a blank one
            # ("/fallback set ''") still dedupes away to nothing.
            return self._usage_error("fallback set")
        label = " -> ".join(next_chain)
        return await self._save_fallback_chain(
            next_chain, f"Fallback chain set: {label}"
        )

    async def _cmd_fallback_clear(self, bound: BoundArgs) -> str | CommandOutput:
        return await self._save_fallback_chain([], "Cleared fallback chain.")

    async def _fallback_status_markdown(self) -> str:
        """The consent modes plus the active thread's fallback hold, if any."""
        settings = await self.api.get_settings()
        lines = [
            f"Switch mode: {settings.get('llm_fallback_switch_mode') or 'auto'} "
            f"(transport errors), refusal swap: "
            f"{settings.get('llm_refusal_swap_mode') or 'ask'}",
            f"Default hold: {int(settings.get('llm_fallback_hold_seconds') or 0)}s, "
            f"prompt timeout: "
            f"{int(settings.get('llm_fallback_prompt_timeout_seconds') or 0)}s",
        ]
        if self.thread_id and await self._fallback_thread_allowed():
            # Read via get_thread_config (both command client shapes), not
            # the in-process manager: the HTTP shape has no manager and used
            # to silently drop this whole section.
            thread_config = await self._thread_config_for_display()
            llm = (thread_config or {}).get("llm_config") or {}
            overrides = []
            if llm.get("fallback_switch_mode"):
                overrides.append(f"switch mode={llm['fallback_switch_mode']}")
            if llm.get("refusal_swap_mode"):
                overrides.append(f"refusal swap={llm['refusal_swap_mode']}")
            if overrides:
                lines.append("Thread overrides: " + ", ".join(overrides))
            hold = self._hold_from_thread_config(thread_config)
            if hold is None:
                lines.append("This thread: no fallback hold active.")
            else:
                lines.append(
                    "This thread: on "
                    + self._hold_summary(hold, include_origin=True)
                )
                reclaim = self._reclaim_line(
                    (thread_config or {}).get("fallback_reclaim"), hold
                )
                if reclaim:
                    lines.append(reclaim)
        return "Fallback status\n" + "\n".join(lines)

    def _reclaim_line(
        self, reclaim: Any, hold: Mapping[str, Any]
    ) -> str | None:
        """The primary-reclaim line under a live hold (#439), from the
        derived ``fallback_reclaim`` block of the thread-config payload
        (computed in the API process, so both command client shapes see the
        same probe state). None when the payload carries no block (an older
        server)."""
        if not isinstance(reclaim, Mapping):
            return None
        state = str(reclaim.get("state") or "")
        reason = str(hold.get("reason") or "?")

        def at(value: Any) -> str:
            parsed = _parse_hold_expiry(value) if value else None
            return (
                parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") + " UTC"
                if parsed is not None
                else "?"
            )

        revert = (
            "the user can revert with /fallback revert"
            if getattr(self, "actor", "user") == "agent"
            else "revert: /fallback revert"
        )
        if state == "offered":
            return (
                "Reclaim: the primary answered again at "
                f"{at(reclaim.get('offered_at'))}; the hold stays ({revert})."
            )
        if state == "off":
            return "Reclaim: off (LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS is 0)."
        if state == "excluded":
            return f"Reclaim: not checked for a {reason} hold."
        if state == "stopped":
            return (
                "Reclaim: stopped for this hold (the primary rejected the probe "
                "request itself)."
            )
        if state == "checking":
            return "Reclaim: checking the primary now."
        if state == "recovered":
            return (
                "Reclaim: the primary answered a probe; the hold ends at the "
                "next turn start."
            )
        if state == "offer_pending":
            return (
                "Reclaim: the primary answered a probe; the hold stays and the "
                f"offer to switch back waits for {_RECLAIM_OFFER_SURFACES} "
                f"({revert})."
            )
        if state == "expired":
            return "Reclaim: the hold expired; it ends at the next turn start."
        line = (
            "Reclaim: next check at the first turn after "
            f"{at(reclaim.get('next_check_at'))}"
        )
        if reclaim.get("action") == "offer":
            # Offer holds are only checked where the offer can be shown.
            line += f" in {_RECLAIM_OFFER_SURFACES}"
        verdict = reclaim.get("last_verdict")
        if verdict:
            line += f" (last: {verdict} at {at(reclaim.get('last_checked_at'))})"
        return line + "."

    async def _fallback_revert_markdown(self) -> str | CommandOutput:
        """Clear the active thread's fallback hold (permanent or timed)."""
        missing = self._require_thread()
        if missing:
            return missing
        if not await self._fallback_thread_allowed():
            # Same non-leaking shape as the REST 404: existence is not
            # disclosed to a non-owner.
            return command_error("No thread matching this id.")
        # Through the client door, both shapes (#236): the in-process
        # manager is absent on the HTTP command shape, where this used to
        # answer "Thread configuration is unavailable." The door applies the
        # shared hold-release rule, which latches the end note.
        config = await self._thread_config_for_display()
        if config is None:
            return command_error("Thread configuration is unavailable.")
        active = config.get("active_llm_fallback")
        if not isinstance(active, dict):
            return "This thread has no active fallback hold."
        try:
            written = await self.api.update_thread_config(
                self.thread_id, user_id=self.user_id, clear_active_fallback=True
            )
        except Exception:  # noqa: BLE001 - reported, never raised at the user.
            logger.warning(
                "/fallback revert failed for thread %s", self.thread_id, exc_info=True
            )
            return command_error("Failed to clear the fallback hold.")
        if not isinstance(written, Mapping) or written.get("active_llm_fallback"):
            return command_error("Failed to clear the fallback hold.")
        return command_success(
            "Fallback hold cleared; this thread returns to its "
            f"configured model (was on {active.get('provider') or '?'}/"
            f"{active.get('model') or '?'})."
        )

    # -- registered child-path handlers (Phase 3) ---------------------------
    #
    # The registry's longest-prefix match dispatches "/fallback <sub>" to
    # these directly (the parent never parses these tokens), and
    # CommandService.execute rejects agent callers pre-dispatch for the
    # agent_allowed=False registrations, so no actor re-check is needed here.

    async def _cmd_fallback_status(self, bound: BoundArgs) -> str:
        return await self._fallback_status_markdown()

    async def _cmd_fallback_revert(self, bound: BoundArgs) -> str | CommandOutput:
        return await self._fallback_revert_markdown()

    async def _cmd_fallback_approvals(self, bound: BoundArgs) -> str:
        return self._fallback_approvals_markdown()

    # approve/deny keep the legacy signature: their tail is "[minutes|
    # permanent] [note]", where a note that happens to start with a number
    # is deliberately read as minutes and any other word falls through into
    # free text. That ambiguity is not expressible as declared params.
    async def _cmd_fallback_approve(
        self, args: list[str], rest: str
    ) -> str | CommandOutput:
        return self._resolve_fallback_approval(args, approved=True)

    async def _cmd_fallback_deny(
        self, args: list[str], rest: str
    ) -> str | CommandOutput:
        return self._resolve_fallback_approval(args, approved=False)

    def _visible_fallback_approvals(self) -> list[dict]:
        from ..tools.utils import is_admin
        from .fallback_approvals import list_pending

        if is_admin(self.user_id, agent=self._agent()):
            return list_pending()
        return list_pending(self.user_id)

    def _fallback_approvals_markdown(self) -> str:
        records = self._visible_fallback_approvals()
        if not records:
            return "No pending fallback prompts."
        lines = [
            f"Pending fallback prompts: {len(records)}",
            "",
            "| ID | Kind | From | To | Expires | Thread |",
            "|---|---|---|---|---|---|",
        ]
        for r in records:
            lines.append(
                f"| `{r.get('record_id')}` | {r.get('kind') or 'transport'} "
                f"| {table_cell(r.get('from_model') or '?')} "
                f"| {table_cell(r.get('to_model') or '?')} "
                f"| {r.get('expires_at') or '?'} | {r.get('thread_id') or '?'} |"
            )
        lines.append("")
        lines.append(
            "Resolve with /fallback approve <id> [minutes|permanent] [note] "
            "or /fallback deny <id> [note]. Unanswered prompts auto-swap."
        )
        return "\n".join(lines)

    def _resolve_fallback_approval(
        self, args: list[str], *, approved: bool
    ) -> CommandOutput:
        """Shared approve/deny path: prefix-resolve, authorize, wake the park.

        Mirrors the REST endpoint's semantics (owner-or-admin; a resolve with
        no live waiter cleans the stale record). On approve, an optional
        second token picks the hold: integer minutes or ``permanent``.
        """
        verb = "approve" if approved else "deny"
        usage = command_error(
            f"Usage: /fallback {verb} <prompt-id>"
            + (" [minutes|permanent] [note]" if approved else " [note]")
        )
        if not args:
            return usage
        from .fallback_approvals import (
            delete_record,
            get_fallback_approval_coordinator,
            publish_resolved_event,
        )

        prefix = args[0]
        hold_seconds: int | None = None
        hold_permanent = False
        note_args = args[1:]
        if approved and note_args:
            token = note_args[0].lower()
            if token in {"permanent", "perm", "forever"}:
                hold_permanent = True
                note_args = note_args[1:]
            else:
                try:
                    hold_seconds = max(0, int(token)) * 60
                    note_args = note_args[1:]
                except ValueError:
                    # Not a minutes count: the token is part of the free-text
                    # note, so leave note_args untouched.
                    pass
        note = " ".join(note_args).strip()
        visible = self._visible_fallback_approvals()
        matches = [
            r for r in visible if str(r.get("record_id") or "").startswith(prefix)
        ]
        if not matches:
            return command_error(
                f"No pending fallback prompt matching '{prefix}'."
            )
        if len(matches) > 1:
            ids = ", ".join(sorted(str(r.get("record_id")) for r in matches))
            return command_error(
                f"'{prefix}' matches multiple prompts: {ids}. "
                "Use a longer id."
            )
        record = matches[0]
        record_id = str(record.get("record_id") or "")
        woke = get_fallback_approval_coordinator().resolve(
            record_id,
            approved=approved,
            resolved_by=self.user_id,
            hold_seconds=hold_seconds,
            hold_permanent=hold_permanent,
            note=note,
        )
        if not woke:
            delete_record(record_id)
            publish_resolved_event(record, outcome="stale", resolved_by=self.user_id)
            return command_error(
                f"Prompt `{record_id}` is no longer pending (it timed "
                "out and auto-swapped, was resolved elsewhere, or its turn ended)."
            )
        if approved:
            hold_label = (
                " permanently"
                if hold_permanent
                else (f" for {hold_seconds // 60} minutes" if hold_seconds else "")
            )
            return command_success(
                f"Swapping to {record.get('to_model') or 'the fallback'}"
                f"{hold_label} ({record_id})."
            )
        return command_success(f"Declined the model swap ({record_id}).")

    async def _save_fallback_chain(
        self, chain: list[str], message: str
    ) -> CommandOutput:
        result = await self.api.update_settings(
            user_id=self.user_id, llm_fallback_models=",".join(chain)
        )
        if result.get("restart_required"):
            message += " (restart required to take effect)"
        return command_success(message)

    @staticmethod
    def _fallback_chain(settings: dict) -> list[str]:
        raw = settings.get("llm_fallback_models", [])
        if isinstance(raw, str):
            raw = raw.replace("\n", ",").split(",")
        elif not isinstance(raw, (list, tuple)):
            raw = [raw]
        return LLMCommandsMixin._dedupe_models(raw)

    @staticmethod
    def _dedupe_models(values) -> list[str]:
        output: list[str] = []
        seen: set[str] = set()
        for value in values:
            model = str(value or "").strip()
            if model and model not in seen:
                output.append(model)
                seen.add(model)
        return output

    # ── Think / reasoning ─────────────────────────────────────────────────

    async def _cmd_think(self, bound: BoundArgs) -> str | CommandOutput:
        """Show or change thinking mode, scoped like /model.

        Default scope is the active thread when there is one, else global; a
        trailing ``global`` or ``thread`` token overrides. ``/reasoning`` and
        ``/thinking`` are catalog aliases of this handler.
        """
        value = str(bound.get("mode") or "")
        scope = str(bound.get("scope") or "")
        if not value:
            if scope:
                # A scope with nothing to write: the show output is
                # scope-wide already, so name the missing level.
                return self._usage_error(
                    "think", hint="Name a level to write that scope."
                )
            return await self._think_show()

        if not scope:
            scope = "thread" if self.thread_id else "global"
        if scope == "thread":
            thread_error = self._require_thread()
            if thread_error:
                return thread_error
            return await self._think_set_thread(value)
        return await self._think_set_global(value)

    async def _think_show(self) -> str | CommandOutput:
        settings = await self.api.get_settings()
        global_thinking = bool(settings.get("llm_extended_thinking", False))
        global_effort = str(settings.get("llm_reasoning_effort") or "")

        override_thinking: bool | None = None
        override_effort: str | None = None
        thread_llm: Mapping[str, Any] = {}
        if self.thread_id:
            tc = await self.api.get_thread_config(self.thread_id)
            raw_llm = (tc or {}).get("llm_config") or {}
            if isinstance(raw_llm, Mapping):
                thread_llm = raw_llm
                if thread_llm.get("extended_thinking") is not None:
                    override_thinking = bool(thread_llm.get("extended_thinking"))
                raw_effort = thread_llm.get("reasoning_effort")
                # "" is explicit inherit at the LLMConfig choke point
                # (_resolve_thread_llm_override), not an override.
                if raw_effort is not None and str(raw_effort) != "":
                    override_effort = str(raw_effort)

        effective_thinking = (
            override_thinking if override_thinking is not None else global_thinking
        )
        effective_effort = (
            override_effort if override_effort is not None else global_effort
        )
        if str(effective_effort or "").lower() == "off":
            # Explicit effort "off" wins over extended_thinking.
            effective_thinking = False
        elif str(effective_effort or "").lower() in _THINK_LEVELS:
            # An explicit level enables thinking at every provider factory
            # (they gate on extended_thinking OR a set effort), so report it
            # as on even when the extended_thinking flag itself is False.
            effective_thinking = True

        provider, model = self._resolve_provider_model(settings, thread_llm)
        runs_at = self._clamp_for_model(provider, model, effective_effort)
        ladder = self._model_ladder(provider, model)

        state_label = "on" if effective_thinking else "off"
        effort_label = effective_effort or "default"
        if runs_at and effective_effort and runs_at != effective_effort:
            effort_label = f"{effective_effort} (runs at {runs_at})"

        rows = [
            f"Thinking: {state_label}",
            f"  Global     {'on' if global_thinking else 'off'},"
            f" effort: {global_effort or 'default'}",
        ]
        if self.thread_id:
            if override_thinking is not None or override_effort is not None:
                override_label = (
                    "-" if override_thinking is None
                    else ("on" if override_thinking else "off")
                )
                rows.append(
                    f"  Thread     {override_label},"
                    f" effort: {override_effort or 'default'} (override)"
                )
            else:
                rows.append("  Thread     none (using global)")
        rows.append(f"  Effective  {state_label}, effort: {effort_label}")
        if ladder:
            rows.append(f"  Supported  {', '.join(ladder)} ({model})")
        rows.append("Set with: /think <off|on|low|medium|high|xhigh|max> [global|thread]")
        text = "\n".join(rows)
        form = self._think_picker_form(
            provider=provider,
            model=model,
            global_current=self._think_current_value(global_thinking, global_effort),
            thread_current=self._think_current_value(
                effective_thinking, effective_effort
            ),
        )
        return command_info(text, data=command_data(form=form))

    @staticmethod
    def _think_current_value(enabled: bool, effort: str | None) -> str:
        """Collapse the (enabled, effort) pair onto the /think value space."""
        level = str(effort or "").lower()
        if level == "off":
            return "off"
        if level in _THINK_LEVELS:
            return level
        return "on" if enabled else "off"

    def _think_picker_form(
        self,
        *,
        provider: str,
        model: str,
        global_current: str,
        thread_current: str,
    ) -> dict[str, Any]:
        """The thinking-level picker attached to bare ``/think``.

        One tab per writable scope ("This thread" only with an active
        thread), each submitting the scoped set command via its tab-level
        template; option meta carries the active model's clamp notes so an
        unhonored level is visible before it is chosen.
        """

        def _options(current: str) -> list[dict[str, Any]]:
            options: list[dict[str, Any]] = []
            for value in ("off", "on", *_THINK_LEVELS):
                meta = ""
                description = ""
                if value == "on":
                    description = "enable (default effort)"
                elif value == "off":
                    description = "disable thinking"
                    clamped = self._clamp_for_model(provider, model, "off")
                    if clamped and clamped != "off":
                        meta = f"cannot disable, runs at {clamped}"
                else:
                    clamped = self._clamp_for_model(provider, model, value)
                    if clamped and clamped != value:
                        meta = f"runs at {clamped}"
                options.append(
                    form_option(
                        value,
                        meta=meta,
                        description=description,
                        current=value == current,
                    )
                )
            return options

        # Distinct field keys per tab: the renderer's FormState keys its
        # cursor by field key alone, so a shared key would let the LAST
        # tab's current value park the cursor on every tab (Enter would
        # then apply the other scope's level). The per-tab submit template
        # names its own key, so cursor state stays scope-local.
        tabs: list[dict[str, Any]] = []
        if self.thread_id:
            tabs.append(
                form_tab(
                    "This thread",
                    [radio_field("thread_level", _options(thread_current))],
                    submit_command="think {thread_level} thread",
                )
            )
        tabs.append(
            form_tab(
                "Global",
                [radio_field("global_level", _options(global_current))],
                submit_command="think {global_level} global",
            )
        )
        # The form-level default mirrors the bare command's scope default:
        # thread when one is active, else global.
        default_submit = (
            "think {thread_level} thread"
            if self.thread_id
            else "think {global_level} global"
        )
        footer = (
            "←→ tab · Enter apply · Esc cancel"
            if len(tabs) > 1
            else "Enter apply · Esc cancel"
        )
        return form_payload(
            "Thinking",
            tabs,
            submit_command=default_submit,
            footer_hint=footer,
        )

    async def _think_set_global(self, value: str) -> str | CommandOutput:
        settings = await self.api.get_settings()
        provider, model = self._resolve_provider_model(settings, {})
        if value == "off":
            # Persist effort="off" so the explicit off wins over any saved
            # effort level (and over extended_thinking on other surfaces).
            await self.api.update_settings(
                user_id=self.user_id,
                llm_extended_thinking=False,
                llm_reasoning_effort="off",
            )
            _, note = self._think_clamp_note(provider, model, "off")
            return self._think_output(
                f"Thinking disabled (global).{note}",
                enabled=False,
                effort="off",
                provider=provider,
                model=model,
            )
        if value == "on":
            effort = str(settings.get("llm_reasoning_effort") or "").lower()
            if effort == "off":
                # A persisted effort "off" wins over extended_thinking, so
                # clear it (explicit null) back to provider-default behavior.
                await self.api.update_settings(
                    user_id=self.user_id,
                    llm_extended_thinking=True,
                    llm_reasoning_effort=None,
                )
                return self._think_output(
                    "Thinking enabled (global, effort reset to default).",
                    enabled=True,
                    effort="",
                    provider=provider,
                    model=model,
                )
            await self.api.update_settings(
                user_id=self.user_id, llm_extended_thinking=True
            )
            return self._think_output(
                "Thinking enabled (global).",
                enabled=True,
                effort=str(settings.get("llm_reasoning_effort") or ""),
                provider=provider,
                model=model,
            )
        await self.api.update_settings(
            user_id=self.user_id,
            llm_extended_thinking=True,
            llm_reasoning_effort=value,
        )
        _, note = self._think_clamp_note(provider, model, value)
        return self._think_output(
            f"Thinking enabled (global), effort: {value}.{note}",
            enabled=True,
            effort=value,
            provider=provider,
            model=model,
        )

    async def _think_set_thread(self, value: str) -> str | CommandOutput:
        settings = await self.api.get_settings()
        tc = await self.api.get_thread_config(self.thread_id)
        raw_llm = (tc or {}).get("llm_config") or {}
        thread_llm = raw_llm if isinstance(raw_llm, Mapping) else {}
        provider, model = self._resolve_provider_model(settings, thread_llm)

        llm_config: dict[str, Any]
        message: str
        enabled: bool
        effort: str
        if value == "off":
            # Persist effort="off" so a thread-level off wins over a global
            # effort level.
            llm_config = {"extended_thinking": False, "reasoning_effort": "off"}
            _, note = self._think_clamp_note(provider, model, "off")
            message = f"Thinking disabled (this thread).{note}"
            enabled, effort = False, "off"
        elif value == "on":
            llm_config = {"extended_thinking": True}
            thread_effort = str(thread_llm.get("reasoning_effort") or "").lower()
            global_effort = str(settings.get("llm_reasoning_effort") or "").lower()
            # What the choke point would resolve after this write: a
            # thread-level "off" is cleared to "" (explicit inherit), so the
            # global effort applies again. A globally persisted "off" still
            # wins over a thread-level on; there is no thread-side marker
            # that can neutralize it, so guide instead of writing a no-op.
            post_thread_effort = "" if thread_effort == "off" else thread_effort
            if (post_thread_effort or global_effort) == "off":
                return command_error(
                    "The global reasoning effort is persisted as"
                    " 'off', which wins over a thread-level on. Use /think on"
                    " global to re-enable globally, or set an explicit level"
                    " for this thread, e.g. /think medium."
                )
            if thread_effort == "off":
                llm_config["reasoning_effort"] = ""
                message = (
                    "Thinking enabled (this thread,"
                    " effort restored to the global setting)."
                )
                effort = global_effort
            else:
                message = "Thinking enabled (this thread)."
                effort = post_thread_effort or global_effort
            enabled = True
        else:
            llm_config = {"extended_thinking": True, "reasoning_effort": value}
            _, note = self._think_clamp_note(provider, model, value)
            message = f"Thinking enabled (this thread), effort: {value}.{note}"
            enabled, effort = True, value

        # An effort change is not a route change, so a fallback hold stays
        # (#236, F1); the reply says so rather than implying the configured
        # model is the one that will run.
        hold = self._hold_from_thread_config(tc)
        written = await self.api.update_thread_config(
            self.thread_id, user_id=self.user_id, llm_config=llm_config
        )
        return self._think_output(
            message + self._hold_outcome_note(hold, written),
            enabled=enabled,
            effort=effort,
            provider=provider,
            model=model,
        )

    # ── Think display (summarized or updates) ─────────────────────────────

    async def _cmd_think_display(self, bound: BoundArgs) -> str | CommandOutput:
        """Show or change how Claude's thinking is requested and shown.

        ``summarized`` keeps reasoning visible; ``updates`` hides it and shows
        the notes the model writes between tool calls instead. Scoped like
        /think: the active thread by default, ``global`` for the default.
        """
        value = str(bound.get("mode") or "").lower()
        scope = str(bound.get("scope") or "")
        if not value:
            if scope:
                return self._usage_error(
                    "think display", hint="Name a mode to write that scope."
                )
            return await self._think_display_show()
        if not scope:
            scope = "thread" if self.thread_id else "global"
        if value == THINK_DISPLAY_INHERIT:
            if scope != "thread":
                return self._usage_error(
                    "think display",
                    hint="inherit clears a thread's override; the global default is summarized or updates.",
                )
            thread_error = self._require_thread()
            if thread_error:
                return thread_error
            # An explicit null: the thread config keeps every key a write omits.
            await self.api.update_thread_config(
                self.thread_id,
                user_id=self.user_id,
                llm_config={"thinking_display": None},
            )
            settings = await self.api.get_settings()
            global_mode = str(settings.get("llm_thinking_display") or "summarized")
            return command_success(
                f"Thinking display: this thread follows the global default ({global_mode})."
            )

        settings = await self.api.get_settings()
        if scope == "thread":
            thread_error = self._require_thread()
            if thread_error:
                return thread_error
            await self.api.update_thread_config(
                self.thread_id,
                user_id=self.user_id,
                llm_config={"thinking_display": value},
            )
            _mode, supported, model = await self._think_display_state(settings)
            where = "this thread"
        else:
            await self.api.update_settings(
                user_id=self.user_id, llm_thinking_display=value
            )
            provider, model = self._resolve_provider_model(settings, {})
            supported = self._think_display_supported(
                provider, model, settings.get("llm_base_url")
            )
            where = "global"

        message = f"Thinking display: {value} ({where})."
        if value == "updates":
            if supported:
                message += (
                    " Reasoning is hidden; notes the model writes between tool"
                    " calls are shown, marked as summaries."
                )
            else:
                from .agent_llm_config import thinking_display_unsupported_message

                message += " " + thinking_display_unsupported_message(model)
        return command_success(
            message,
            data=command_data(
                state={
                    "thinking_display": {
                        "mode": value,
                        "effective": value if supported else "summarized",
                        "supported": supported,
                    }
                }
            ),
        )

    async def _think_display_show(self) -> str | CommandOutput:
        settings = await self.api.get_settings()
        global_mode = str(settings.get("llm_thinking_display") or "summarized")
        mode, supported, model = await self._think_display_state(settings)
        lines = [f"Thinking display: {mode if supported else 'summarized'}"]
        if self.thread_id:
            tc = await self.api.get_thread_config(self.thread_id)
            raw_llm = (tc or {}).get("llm_config") or {}
            thread_mode = (
                str(raw_llm.get("thinking_display") or "")
                if isinstance(raw_llm, Mapping)
                else ""
            )
            lines.append(f"This thread: {thread_mode or 'inherits global'}")
        lines.append(f"Global: {global_mode}")
        if mode == "updates" and not supported:
            from .agent_llm_config import thinking_display_unsupported_message

            lines.append(thinking_display_unsupported_message(model))
        lines.append(
            "summarized shows reasoning; updates hides it and shows the notes"
            " the model writes between tool calls (supported Claude models"
            " only). Change with /think display <summarized|updates>"
            " [thread|global]; /think display inherit drops this thread's"
            " override."
        )
        return command_success("\n".join(lines))

    async def _think_display_state(
        self, settings: Mapping[str, Any]
    ) -> tuple[str, bool, str]:
        """(mode asked for, whether "updates" can be served, model) for the
        active thread, else for the global default. The thread answer comes
        from the server's resolved route (overview), which knows a base URL
        the settings payload does not show."""
        if self.thread_id and hasattr(self.api, "get_thread_overview"):
            try:
                overview = await self.api.get_thread_overview(
                    self.thread_id, user_id=self.user_id
                )
            except Exception:  # noqa: BLE001 - fall back to the settings read
                overview = None
            llm = (overview or {}).get("llm") if isinstance(overview, Mapping) else None
            if isinstance(llm, Mapping) and "thinking_display_supported" in llm:
                return (
                    str(llm.get("thinking_display") or "summarized"),
                    bool(llm.get("thinking_display_supported")),
                    str(llm.get("model") or ""),
                )
        thread_llm: Mapping[str, Any] = {}
        if self.thread_id:
            tc = await self.api.get_thread_config(self.thread_id)
            raw_llm = (tc or {}).get("llm_config") or {}
            thread_llm = raw_llm if isinstance(raw_llm, Mapping) else {}
        provider, model = self._resolve_provider_model(settings, thread_llm)
        base_url = thread_llm.get("base_url")
        if base_url is None:
            base_url = settings.get("llm_base_url")
        mode = str(
            thread_llm.get("thinking_display")
            or settings.get("llm_thinking_display")
            or "summarized"
        )
        return mode, self._think_display_supported(provider, model, base_url), model

    @staticmethod
    def _think_display_supported(provider: str, model: str, base_url: Any) -> bool:
        try:
            from ..vendor.react_agent.providers import (
                thinking_display_updates_supported,
            )

            return thinking_display_updates_supported(provider, model, base_url)
        except Exception:  # noqa: BLE001
            return False

    def _think_output(
        self,
        message: str,
        *,
        enabled: bool,
        effort: str,
        provider: str,
        model: str,
    ) -> CommandOutput:
        """Confirm a thinking change (``message`` is the body, no sentinel)
        and attach the ``reasoning`` state hint so clients (the CLI status
        bar's thinking label) can sync without a follow-up fetch. The hint
        carries the level the model will actually run at."""
        effective = (
            self._clamp_for_model(provider, model, effort) if effort else effort
        )
        return command_success(
            message,
            data=command_data(
                state={
                    "reasoning": {
                        "enabled": enabled and str(effort).lower() != "off",
                        "effort": effective or effort or "",
                    }
                }
            ),
        )

    @staticmethod
    def _resolve_provider_model(
        settings: Mapping[str, Any] | None,
        thread_llm: Mapping[str, Any] | None,
    ) -> tuple[str, str]:
        """Resolve the active provider/model from thread overrides over globals."""
        provider = str((settings or {}).get("llm_provider") or "")
        model = str((settings or {}).get("llm_model") or "")
        if thread_llm:
            provider = str(thread_llm.get("provider") or "") or provider
            model = str(thread_llm.get("model") or "") or model
        return provider, model

    @staticmethod
    def _clamp_for_model(provider: str, model: str, effort: str) -> str:
        if not model or not effort:
            return effort
        try:
            from ..config.model_capabilities import clamp_reasoning_effort

            return clamp_reasoning_effort(provider, model, effort)
        except Exception:
            return effort

    @staticmethod
    def _model_ladder(provider: str, model: str) -> tuple | None:
        """Supported effort levels for the active model; None when unresolvable."""
        if not model:
            return None
        try:
            from ..config.model_capabilities import supported_reasoning_efforts

            return supported_reasoning_efforts(provider, model)
        except Exception:
            return None

    @staticmethod
    def _think_clamp_note(provider: str, model: str, effort: str) -> tuple[str, str]:
        """Return (effective effort, human note) for the given model.

        The note is empty when the requested level is honored as-is; otherwise
        it names the level the model actually runs at.
        """
        effective = LLMCommandsMixin._clamp_for_model(provider, model, effort)
        if not effective or effective == effort:
            return effort, ""
        if effort == "off":
            return effective, (
                f" Note: {model} cannot disable thinking; it runs at {effective}."
            )
        return effective, f" Note: {model} runs at {effective}."

    # ── Provider ──────────────────────────────────────────────────────────

    async def _cmd_provider(self, bound: BoundArgs) -> str | CommandOutput:
        raw_provider = str(bound.get("provider") or "")
        if raw_provider:
            # /provider <name>: the per-provider action step (the picker's
            # Providers tab submits exactly this). Registered subcommands
            # never reach here: longest-prefix dispatch routes them first.
            return await self._provider_action(raw_provider)
        from ..config.llm_providers import get_llm_provider_spec

        settings = await self.api.get_settings()
        status = await self._provider_status_map()
        # Canonical id, not the raw token: llm_provider may hold an alias
        # (claude, qwen, aws, ...) and an alias-keyed lookup read a fully
        # authenticated provider as "not managed by /provider".
        active_provider = self._canonical_provider(settings.get("llm_provider", ""))
        active = status.get(active_provider)
        active_spec = get_llm_provider_spec(active_provider) if active_provider else None

        tier_text = "unknown"
        if active_spec is not None:
            tier_text = f"{active_spec.tier} {_TIER_BADGES[active_spec.tier]}"
        credential_text = (
            self._status_text(active)
            if active
            else (
                "not shown here (/provider test checks it)"
                if active_provider and active_provider not in PROVIDER_SECRET_SETTINGS
                else "missing key"
            )
        )
        # An applied CLIProxy route is stored as a plain anthropic/openai
        # provider plus a proxy base URL, so the card would otherwise
        # present a subscription as a direct-API credential.
        base_url = str(settings.get("llm_base_url", "") or "")
        base_url_text = base_url or "Provider default"
        if self._active_route_is_cliproxy(settings):
            base_url_text = f"{base_url_text} (via CLIProxy)"
        rows = [
            (
                "Active provider",
                self._provider_label(active_provider) if active_provider else "Unknown",
            ),
            ("Tier", tier_text),
            ("Model", settings.get("llm_model", "") or "Unknown"),
            ("Base URL", base_url_text),
            ("Credential", credential_text),
        ]
        if active_spec is not None and active_spec.notes_for_user:
            rows.append(("Note", active_spec.notes_for_user))
        lines = ["Provider"]
        lines.extend(self._kv_lines(rows))
        verbs = ["setup", "list", "set", "switch", "test"]
        if self._command_offerable("provider cliproxy"):
            verbs.append("cliproxy")
        verbs.append("reasoning-passback")
        lines.append(f"Manage with: /provider [{'|'.join(verbs)}]")
        text = "\n".join(lines)
        # The picker submits into the ungated per-provider action step
        # (/provider <name>), which itself scopes its tabs to the caller,
        # so every caller gets the browse form; only the CLIProxy tab is
        # cosmetically dropped for callers its submit target refuses.
        form = await self._provider_picker_form(settings, status)
        if form is None:
            return text
        return command_info(text, data=command_data(form=form))

    async def _provider_picker_form(
        self,
        settings: Mapping[str, Any],
        status: Mapping[str, Mapping[str, str]],
    ) -> dict[str, Any] | None:
        """The browse entry point attached to bare ``/provider``.

        Tab "Providers" lists every registered API-key provider spec grouped
        by tier (native, gateway, unverified; registration order within a
        tier) and submits into the per-provider ACTION step (``/provider
        <name>``: use globally / use for this thread / set up / test), so
        browsing serves switching and authenticating alike. Tab "CLIProxy"
        lists the subscription-OAuth catalog and submits the ``/provider
        cliproxy`` guidance command; it is dropped cosmetically for callers
        its submit target refuses (non-admins, the agent). The markdown
        fallback always rides alongside, so form-less frontends lose
        nothing.
        """
        from ..cliproxy.catalog import list_cliproxy_providers
        from .command_option_resolvers import resolve_providers

        # Option building lives in the shared resolver (one builder serves
        # this picker, generated forms, and autocomplete); the already
        # fetched settings/status ride along so nothing is read twice. The
        # cast is type-level only: resolvers are typed against the composed
        # _CommandExecutor, and this mixin only ever runs as part of one.
        provider_options = await resolve_providers(
            cast("_CommandExecutor", self), settings=settings, status=status
        )
        if not provider_options:
            return None

        tabs = [
            form_tab(
                "Providers",
                [
                    search_field("filter", placeholder="Filter providers…"),
                    radio_field("provider", provider_options),
                ],
                submit_command="provider {provider}",
            )
        ]
        if self._command_offerable("provider cliproxy"):
            tabs.append(
                form_tab(
                    "CLIProxy",
                    [
                        radio_field(
                            "target",
                            self._cliproxy_options(list(list_cliproxy_providers())),
                        )
                    ],
                    submit_command="provider cliproxy {target}",
                )
            )

        return form_payload(
            "Provider",
            tabs,
            submit_command="provider {provider}",
            footer_hint="←→ tab · Enter select · Esc cancel",
        )

    async def _provider_action(self, raw: str) -> str | CommandOutput:
        """The per-provider action step: one provider's status plus a form
        of next moves (use for this thread, make it the global default,
        set up credentials, CLIProxy login, test).

        Every tab submits a REAL registered command, so authorization
        stays entirely at the dispatch gate (admin, agent_allowed,
        blocked_surfaces); tab and option visibility here is cosmetic,
        the executor's established is_admin stance. Choice tabs (Use,
        CLIProxy) substitute a selected value into their template; Set up
        and Test are fieldless ACTION tabs (#139) whose placeholder-free
        templates dispatch as-is on Enter, with ``description`` telling
        the user what Enter will do.
        """
        from ..cliproxy.catalog import list_cliproxy_providers
        from ..config.llm_providers import get_llm_provider_spec

        spec = get_llm_provider_spec(raw)
        if spec is None:
            # A mistyped SUBCOMMAND lands here too now that one token is
            # valid grammar; keep the guidance layer's suggestion instead
            # of misdiagnosing "lst" as an unknown provider.
            import difflib

            service = self._service
            info = service.find_command("provider") if service else None
            close = difflib.get_close_matches(
                self._normalize_provider(raw),
                list(info.subcommands) if info else [],
                n=1,
                cutoff=0.6,
            )
            if close:
                return self._usage_error(
                    "provider", hint=f"Did you mean `/provider {close[0]}`?"
                )
            return self._unknown_provider_error(raw)
        provider = spec.id

        settings = await self.api.get_settings()
        # Alias-safe comparisons: llm_provider and the thread override may
        # hold a registry ALIAS (claude, qwen, aws, ...) while `provider`
        # is the canonical spec id; a casefold-only compare read an
        # in-use provider as idle and parked the scope radio on the wrong
        # option.
        active_provider = self._canonical_provider(settings.get("llm_provider", ""))
        thread_provider = ""
        if self.thread_id:
            tc = await self.api.get_thread_config(self.thread_id)
            llm_cfg = (tc or {}).get("llm_config") or {}
            thread_provider = self._canonical_provider(llm_cfg.get("provider", ""))
        targets = [
            proxy
            for proxy in list_cliproxy_providers()
            if proxy.nymeria_provider == provider
        ]

        if provider in PROVIDER_SECRET_SETTINGS:
            status = await self._provider_status_map()
            credential = self._status_text(status.get(provider))
        else:
            # The status map is an admin-gated env listing that only knows
            # the managed trio; skip the fetch when its answer is unused.
            credential = "not shown here"
        rows = [
            ("Id", provider),
            ("Tier", f"{spec.tier} {_TIER_BADGES[spec.tier]}"),
            ("Credential", credential),
        ]
        if provider not in PROVIDER_SECRET_SETTINGS and spec.requires_api_key:
            env_name = spec.api_key_env_vars[0] if spec.api_key_env_vars else ""
            if env_name:
                rows.append(("Key env var", env_name))
        if spec.notes_for_user:
            rows.append(("Note", spec.notes_for_user))
        scope_note = []
        if provider == active_provider:
            scope_note.append("the global default")
        if provider == thread_provider:
            scope_note.append("this thread's override")
        if scope_note:
            rows.append(("In use as", " and ".join(scope_note)))
        offer_setup = self._command_offerable("provider setup")
        offer_cliproxy = self._command_offerable("provider cliproxy")
        offer_test = self._command_offerable("provider test")
        base_url = str(settings.get("llm_base_url", "") or "").strip()
        if base_url:
            rows.append(
                ("Base URL", f"{base_url} (server default; a switch works out its own)")
            )
        lines = [f"Provider: {self._provider_label(provider)}"]
        lines.extend(self._kv_lines(rows))
        scopes = []
        if self.thread_id:
            scopes.append("thread")
        if self.is_admin is not False:
            scopes.append("global")
        acts = []
        if scopes:
            token = " [global|thread]" if len(scopes) == 2 else f" {scopes[0]}"
            acts.append(f"/provider switch {provider}{token}")
        if offer_setup:
            acts.append(f"/provider setup {provider}")
        if offer_cliproxy:
            acts.extend(f"/provider cliproxy {proxy.id}" for proxy in targets)
        if offer_test:
            acts.append(f"/provider test {provider}")
        if spec.requires_api_key and self._command_offerable("provider set"):
            acts.append(f"`/provider set {provider} <key>`")
        if acts:
            lines.append("Act: " + " · ".join(acts))
        text = "\n".join(lines)

        form = self._provider_action_form(
            spec,
            targets,
            active_provider=active_provider,
            thread_provider=thread_provider,
        )
        if form is None:
            return text
        return command_info(text, data=command_data(form=form))

    def _provider_action_form(
        self,
        spec: "LLMProviderSpec",
        targets: list["CLIProxyProviderSpec"],
        *,
        active_provider: str,
        thread_provider: str,
    ) -> dict[str, Any] | None:
        """Tabs of next moves for one provider; None when nothing applies.

        Tab visibility derives from ``_command_offerable`` (the registry
        flags), never from hand-copied conditions. Field keys are distinct
        per tab (scope/method/target/probe): the CLI form state keys its
        cursor by field key alone, so a shared key would park every tab's
        cursor on the last tab's current value.
        """
        provider = spec.id
        tabs: list[dict[str, Any]] = []

        if self.thread_id and self.is_admin is not False:
            # The bare switch, which is what "use this provider" usually means.
            tabs.append(
                form_tab(
                    "Switch",
                    [],
                    submit_command=f"provider switch {provider}",
                    description="Move this conversation and the server default (tested first)",
                )
            )

        scope_options: list[dict[str, Any]] = []
        if self.thread_id:
            scope_options.append(
                form_option(
                    "thread",
                    label="Only this conversation",
                    meta="per-thread override",
                    current=provider == thread_provider,
                )
            )
        if self.is_admin is not False:
            # The one non-registry condition: the global scope's admin
            # gate is per-scope inside _cmd_provider_switch, not a
            # registry flag.
            scope_options.append(
                form_option(
                    "global",
                    label="Only the server default",
                    meta="admin",
                    current=provider == active_provider,
                )
            )
        if scope_options:
            tabs.append(
                form_tab(
                    "Use",
                    [radio_field("scope", scope_options)],
                    submit_command=f"provider switch {provider} {{scope}}",
                )
            )

        # Set up and Test are single ACTIONS, not choices: fieldless tabs
        # whose placeholder-free templates dispatch as-is on Enter (#139).
        # They replaced one-option radios whose option id doubled as the
        # command argument (the retired live-token workaround).
        if self._command_offerable("provider setup"):
            tabs.append(
                form_tab(
                    "Set up",
                    [],
                    submit_command=f"provider setup {provider}",
                    description="Chained setup: key · mode · base URL · model · test",
                )
            )
        if targets and self._command_offerable("provider cliproxy"):
            tabs.append(
                form_tab(
                    "CLIProxy",
                    [radio_field("target", self._cliproxy_options(targets))],
                    submit_command="provider cliproxy {target}",
                )
            )
        if self._command_offerable("provider test"):
            tabs.append(
                form_tab(
                    "Test",
                    [],
                    submit_command=f"provider test {provider}",
                    description="Run a connectivity test (writes nothing)",
                )
            )

        if not tabs:
            return None
        # No form-level footer_hint: the client renders a per-tab footer
        # (choice tabs get the apply hint, fieldless action tabs get the
        # run hint), and a payload-level hint would override all of them.
        return form_payload(
            f"Provider: {self._provider_label(provider)}",
            tabs,
            submit_command=f"provider switch {provider} {{scope}}",
        )

    @staticmethod
    def _cliproxy_options(
        specs: list["CLIProxyProviderSpec"],
    ) -> list[dict[str, Any]]:
        """CLIProxy target radio options, shared by the picker and the
        per-provider action step."""
        return [
            form_option(
                proxy.id,
                label=proxy.label,
                meta=(
                    f"routes as {proxy.nymeria_provider}"
                    + (f" ({proxy.api_mode})" if proxy.api_mode else "")
                ),
            )
            for proxy in specs
        ]

    @staticmethod
    def _kv_lines(rows: list[tuple[str, str]]) -> list[str]:
        """The two-space aligned label/value block the provider cards share."""
        width = max(len(label) for label, _value in rows)
        return [f"  {label:<{width}}  {value}" for label, value in rows]

    def _canonical_provider(self, value: Any) -> str:
        """Resolve a stored provider value (possibly an ALIAS) to its spec id.

        Falls back to the casefolded raw token for unregistered values so
        equality against a canonical id still fails cleanly.
        """
        from ..config.llm_providers import get_llm_provider_spec

        raw = self._normalize_provider(value)
        spec = get_llm_provider_spec(raw) if raw else None
        return spec.id if spec else raw

    async def _named_provider_models(
        self, named: str, *, every: bool
    ) -> str | CommandOutput:
        """What ``GET /models/available?provider=`` answers this account.

        The provider as a server default would reach it, whatever route this
        conversation is on: ``/model list`` alone answers that question.
        """
        from ..config.llm_providers import get_llm_provider_spec

        spec = get_llm_provider_spec(named)
        if spec is None:
            return self._unknown_provider_error(named)
        models = await self.api.list_available_models(spec.id, self.user_id)
        if not models:
            return command_info(
                f"{spec.id} returned no models. It may have no working key here, "
                f"or offer no list. `/provider {spec.id}` says which key it takes."
            )
        try:
            settings = await self.api.get_settings()
        except httpx.HTTPStatusError:
            # The settings route is for admins; without it the list is the
            # same, only not grouped by subscription.
            settings = {}
        is_default = self._canonical_provider(settings.get("llm_provider")) == spec.id
        return format_model_list(
            models,
            source=spec.id,
            base_url=str(settings.get("llm_base_url") or "") if is_default else "",
            every_command=None if every else f"/model list {spec.id} --all",
        )

    async def _cmd_provider_list(self, bound: BoundArgs) -> str | CommandOutput:
        """The provider table: CLIProxy targets, then the registry by tier.

        Default view is deliberately SHORT. The registry carries 130+
        specs of which the unverified tier is the overwhelming majority,
        and a table that long used to be cut mid-row by the output
        budget, which is worse than omitting rows: it reads as complete.
        ``--all`` and ``--tier`` are the escape hatches, and the default
        view's footer says how many rows it withheld and how to see them
        (only the default view: once a ``--tier`` names the scope,
        counting what that scope excludes is noise).
        """
        tier_filter = str(bound.get("tier") or "").strip().casefold()
        show_all = bool(bound.get("all")) or tier_filter == "unverified"

        if tier_filter == "cliproxy" and not self._command_offerable(
            "provider cliproxy"
        ):
            # The cliproxy tier is the ONE whose rows this caller may not
            # be shown, and it is not a registry tier, so without this the
            # filtered view renders as a bare header: an empty answer that
            # reads like "there are none". Say why instead. No disclosure
            # cost: the gate itself refuses this caller in the same terms.
            return command_error(
                "The cliproxy tier lists subscription targets managed by "
                "/provider cliproxy, which is not available to you on this "
                "surface. /provider list shows the registry providers."
            )

        settings = await self.api.get_settings()
        status = await self._provider_status_map()
        entries = self._provider_entries(settings, status)

        grouped: dict[str, list[dict[str, Any]]] = {tier: [] for tier in _TIER_ORDER}
        for entry in entries:
            grouped[entry["tier"]].append(entry)

        # The unverified tier is filtered, never the curated ones: an
        # ACTIVE unverified provider always shows (hiding what you are
        # currently using would be the one unforgivable omission).
        hidden = 0
        if not show_all:
            kept = [entry for entry in grouped["unverified"] if entry["active"]]
            hidden = len(grouped["unverified"]) - len(kept)
            grouped["unverified"] = kept

        via_cliproxy = self._active_route_is_cliproxy(settings)
        notes_clipped = False
        lines = ["Providers (grouped by tier)"]
        lines.extend(self._cliproxy_list_section(settings, tier_filter))
        header = "  Provider                    Active  Status          Source"
        for tier in _TIER_ORDER:
            if tier_filter and tier_filter != tier:
                continue
            tier_rows = grouped.get(tier, [])
            if not tier_rows:
                continue
            lines.append("")
            lines.append(f"  {_TIER_BADGES[tier]}")
            lines.append(header)
            for entry in tier_rows:
                active = "yes" if entry["active"] else "no"
                source = entry["source"] or "-"
                if entry["active"] and via_cliproxy:
                    source = f"{source} (via CLIProxy)"
                lines.append(
                    f"  {entry['provider']:<26}  {active:<6} "
                    f"{entry['status']:<14} {source}"
                )
                if entry["tier"] == "unverified" and entry["notes_for_user"]:
                    note = entry["notes_for_user"]
                    preview = self._note_preview(note)
                    # Compare lengths rather than sniffing a trailing
                    # ellipsis: a note may legitimately end in one.
                    notes_clipped = notes_clipped or len(preview) < len(
                        " ".join(note.split())
                    )
                    lines.append(f"    Note: {preview}")
        if notes_clipped:
            lines.append("")
            lines.append("  Full provider notes: /provider <id>")
        # Only in the DEFAULT view: an explicit --tier already states the
        # caller's scope, so counting what that scope excludes is noise.
        if hidden and not tier_filter:
            lines.append("")
            lines.append(
                f"  {hidden} more unverified providers: /provider list --all"
            )
        return "\n".join(lines)

    @staticmethod
    def _note_preview(note: str) -> str:
        """One-line preview of a registry provider's user note.

        The registry's ``notes_for_user`` are full paragraphs: 26 of them
        totalling ~4.7k chars, which was 43% of the whole ``--all``
        listing. That is signal when you are reading ABOUT a provider and
        noise when you are scanning FOR one, so the table previews and
        the provider card (``/provider <id>``) keeps the full text.
        """
        collapsed = " ".join(note.split())
        if len(collapsed) <= _NOTE_PREVIEW_CHARS:
            return collapsed
        return collapsed[: _NOTE_PREVIEW_CHARS - 3].rstrip() + "..."

    def _cliproxy_list_section(
        self, settings: Mapping[str, Any], tier_filter: str
    ) -> list[str]:
        """The ``[CLIPROXY]`` block: subscription targets, from the catalog.

        Catalog-only on purpose. Login badges would need a management-API
        round trip, which /provider cliproxy already does as its own job;
        keeping the table offline means it renders identically whether or
        not CLIProxy management is configured, and never makes the common
        listing wait on a network call.

        Hidden when the command it advertises would refuse the caller
        (non-admin, agent, chat platform), matching how the picker form
        already gates the same tab. That is cosmetic: the refusal itself
        stays at the dispatch gate.
        """
        from ..cliproxy.catalog import list_cliproxy_providers

        if tier_filter and tier_filter != "cliproxy":
            return []
        if not self._command_offerable("provider cliproxy"):
            return []
        targets = list_cliproxy_providers()
        if not targets:
            return []
        active_note = (
            "  Active route runs through CLIProxy."
            if self._active_route_is_cliproxy(settings)
            else ""
        )
        lines = [
            "",
            "  [CLIPROXY]  subscription OAuth, manage with /provider cliproxy",
            "  Target                      Routes as   Default model",
        ]
        for proxy in targets:
            lines.append(
                f"  {proxy.id:<26}  {proxy.nymeria_provider:<10}  "
                f"{proxy.default_model or '-'}"
            )
        if active_note:
            lines.append(active_note)
        return lines

    @staticmethod
    def _active_route_is_cliproxy(settings: Mapping[str, Any]) -> bool:
        """Whether the active route's base URL points at a CLIProxy.

        An applied CLIProxy route persists as a plain ``anthropic``/
        ``openai`` provider plus a proxy base URL, so without this the
        table shows a subscription as an ordinary direct-API credential.
        Deliberately reports the MECHANISM, not the target: four of the
        six targets share one provider and api_mode, so naming which
        subscription is serving would be a guess.

        Detection is the SAME predicate the provider factory uses to
        decide whether to apply the CLIProxy treatment (cloak UA, beta
        header, billing block). It is host- and port-shaped, so a
        CLIProxy behind a vanity hostname on 443 is untagged here, and a
        non-CLIProxy server on 8317/8318 is tagged. That is deliberate:
        agreeing with what the runtime actually DOES to the route beats
        being independently more accurate about it, since a tag that
        disagreed with the applied treatment would be the more confusing
        of the two errors.
        """
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url

        base_url = str(settings.get("llm_base_url") or "").strip()
        return bool(base_url) and looks_like_cliproxy_url(base_url)

    async def _cmd_provider_set(self, bound: BoundArgs) -> str | CommandOutput:
        """Store a provider's key. Any registered provider takes a bare value;
        the managed trio also takes ``field=value`` pairs."""
        from ..config.llm_providers import get_llm_provider_spec

        raw_provider = str(bound.get("provider") or "")
        spec = get_llm_provider_spec(raw_provider)
        if spec is None:
            return self._unknown_provider_error(raw_provider)
        provider = spec.id
        if provider in PROVIDER_SECRET_SETTINGS:
            values, error = self._parse_provider_values(
                provider, bound.get("values") or []
            )
            if error:
                return command_error(error)
            patch = {
                PROVIDER_SECRET_SETTINGS[provider][key]: value
                for key, value in values.items()
            }
            fields = ", ".join(sorted(values))
        else:
            args = [str(arg) for arg in bound.get("values") or []]
            value = args[0].strip() if len(args) == 1 else ""
            names = {"api_key", "key", *(n.casefold() for n in spec.api_key_env_vars)}
            if _looks_like_field_pair(value, {}):
                # `GROQ_API_KEY=gsk_...` copied out of an env file. The name is
                # ours to read; stored with the key, it IS the key, and a
                # success reply would say it was saved.
                name, _sign, rest = value.partition("=")
                known = name.strip().casefold().replace("-", "_") in names
                value = rest.strip() if known else ""
            if not value:
                return command_error(
                    f"Expected one key: `/provider set {provider} <key>` "
                    "(what you typed is not repeated in case it is a secret)."
                )
            # The generic slot, addressed to THIS provider: its key can be
            # stored before anything switches to it.
            patch = {"llm_api_key": value, "llm_api_key_provider": provider}
            fields = "api_key"
        result = await self.api.update_settings(user_id=self.user_id, **patch)
        message = f"Saved the {spec.label} key ({fields})."
        settings = await self.api.get_settings()
        if self._canonical_provider(settings.get("llm_provider")) != provider:
            message += f" Next: /provider switch {provider}"
        elif "direct_api_key" in fields and settings.get("llm_base_url"):
            message += (
                f" It is for {spec.label}'s own API; the current route goes to"
                f" {settings['llm_base_url']} and does not use it."
            )
        else:
            message += " Check it with /provider test"
        if result.get("restart_required"):
            message += " (restart required first)"
        return command_success(message)

    async def _cmd_provider_switch(self, bound: BoundArgs) -> str | CommandOutput:
        """Move to another provider in one command.

        A provider is a whole route: address, key, and the model under that
        provider's own id. The server plans and TESTS the new route first
        (``core/provider_switch.py``), and only an answering route is written,
        so a switch never leaves a conversation on something broken.

        Bare, it moves the server default and this conversation together: what
        someone typing "switch to X" in a chat means. ``global`` moves only the
        default, ``thread`` only this conversation. The default is admin-only;
        the gate lives HERE rather than in the registry so anyone can still
        move their own conversation (the ``/model`` precedent; backlog #138
        tracks the per-user provider story).
        """
        from ..config.llm_providers import get_llm_provider_spec
        from .provider_switch import CLIPROXY_PSEUDO_PROVIDER, looks_like_api_key

        raw_provider = str(bound.get("provider") or "")
        if self._normalize_provider(raw_provider) == CLIPROXY_PSEUDO_PROVIDER:
            provider = CLIPROXY_PSEUDO_PROVIDER
        else:
            # Registry lookup, not a declared choice set: it resolves aliases
            # (claude -> anthropic) over 130+ live provider specs.
            spec = get_llm_provider_spec(raw_provider)
            if spec is None:
                return self._unknown_provider_error(raw_provider)
            provider = spec.id
        model = str(bound.get("model") or "").strip()
        scope = str(bound.get("scope") or "both")
        force = bool(bound.get("force"))
        if looks_like_api_key(model):
            # Never repeated, never sent anywhere. The dispatcher reads the
            # same shape, so the bots delete the message that carried it.
            return command_error(
                "That looks like an API key, not a model (not repeated here)."
                f" Nothing was changed. To store it: `/provider set {provider} <key>`"
            )

        if scope == "thread":
            thread_error = self._require_thread()
            if thread_error:
                return thread_error
        elif self.is_admin is False:
            # Blocks only on a definite False, mirroring the dispatch gate, so
            # a context whose role nobody resolved keeps its access.
            if scope == "global" or not self.thread_id:
                return command_error(
                    "/provider switch <provider> global requires an"
                    " admin user. You can still switch this conversation:"
                    f" /provider switch {provider} thread."
                )
            scope = "thread"
        if scope == "both" and not self.thread_id:
            scope = "global"

        plan = await self.api.plan_llm_route(
            {
                "provider": provider,
                "model": model or None,
                "scope": scope,
                "thread_id": self.thread_id or None,
                "force": force,
            },
            user_id=self.user_id,
        )
        retype = " ".join(
            ["/provider switch", provider, *([model] if model else [])]
        )
        suffix = f" {scope}" if scope != "both" else ""
        if plan.get("status") != "ready":
            return self._switch_refusal(
                plan, provider=provider, model=model, scope=scope,
                retype=retype, suffix=suffix, force=force,
            )

        settings_patch = dict(plan.get("settings") or {})
        restart = False
        if settings_patch:
            before = {
                key: self._current_setting_value(key) for key in settings_patch
            }
            result = await self.api.update_settings(
                user_id=self.user_id, **settings_patch
            )
            self._alert_applied_agent_settings(result, settings_patch, before)
            restart = bool(result.get("restart_required"))
        hold_note = ""
        if scope == "global" and self.thread_id:
            hold = await self._active_hold_for_display()
            if hold:
                hold_note = (
                    "This conversation stays on its fallback hold:"
                    f" {self._hold_summary(hold)}"
                )
        elif self.thread_id:
            thread_patch = dict(plan.get("thread") or {})
            # A user's switch is an explicit route choice and ends a live
            # fallback hold; any other actor's keeps it (#236, F1/F3).
            hold = await self._active_hold_for_display()
            if thread_patch or hold:
                try:
                    hold_note = await self._write_thread_route(thread_patch, hold)
                except Exception as exc:  # noqa: BLE001 - say how far it got.
                    if not settings_patch:
                        raise
                    logger.warning("provider switch: thread write failed", exc_info=True)
                    route = plan.get("route") or {}
                    return command_error(
                        "Half done. The server default is now"
                        f" {self._provider_label(str(route.get('provider') or provider))},"
                        " but this conversation could not be updated"
                        f" ({_sentence(exc)[:-1]}). To finish:"
                        f" /provider switch {provider} thread"
                    )
        return command_success(
            await self._switch_reply(
                plan, scope=scope, settings_patch=settings_patch,
                hold_note=hold_note, restart=restart,
            )
        )

    async def _switch_reply(
        self,
        plan: Mapping[str, Any],
        *,
        scope: str,
        settings_patch: Mapping[str, Any],
        hold_note: str,
        restart: bool,
    ) -> str:
        """What a completed switch did, one fact per line (it is read on a
        phone): who moved, the model each now runs, where it goes, and the
        way back."""
        route = plan.get("route") or {}
        label = self._provider_label(str(route.get("provider") or ""))
        if route.get("via_cliproxy"):
            label += " through the CLIProxy"
        model = str(route.get("model") or "?")
        address = str(route.get("base_url") or "")
        lines: list[str] = []
        if scope == "thread":
            lines.append(f"This conversation now uses {label}.")
            lines.append(f"- Model: {model}")
            lines.append("- The server default is unchanged.")
        elif scope == "global":
            lines.append(f"The server default is now {label}.")
            lines.append(f"- Model: {model}")
        else:
            default_model = str(settings_patch.get("llm_model") or "")
            if not default_model:
                settings = await self.api.get_settings()
                default_model = str(settings.get("llm_model") or model)
            moved = settings_patch or plan.get("thread") or hold_note
            lines.append(f"{'Switched to' if moved else 'Already on'} {label}.")
            lines.append(f"- This conversation: {model}")
            lines.append(f"- Server default: {default_model}")
        if plan.get("tested"):
            lines.append(
                f"- Tested: it answers{f' at {address}' if address else ''}."
            )
        else:
            lines.append(
                "- Not tested"
                + (f" (address: {address})." if address else ".")
                + (
                    " Check it with /provider test."
                    if plan.get("testable", True)
                    and self._command_offerable("provider test")
                    else " Send a message to try it."
                )
            )
        lines += [f"- {note}" for note in plan.get("notes") or []]
        if "api_key" in (plan.get("thread") or {}):
            lines.append("- This conversation's own API key was removed with its old route.")
        if scope == "global":
            own = await self._own_route_note(str(route.get("provider") or ""))
            if own:
                lines.append(f"- {own}")
        if hold_note:
            lines.append(f"- {hold_note.strip()}")
        lines += self._way_back(plan, scope=scope, settings_patch=settings_patch)
        if restart:
            lines.append("Restart required.")
        return "\n".join(lines)

    @staticmethod
    def _way_back(
        plan: Mapping[str, Any], *, scope: str, settings_patch: Mapping[str, Any]
    ) -> list[str]:
        """The commands that undo this switch, or none when nothing moved
        provider. A model is named only when the bare command would not find it
        again: it was replaced rather than translated."""
        from .provider_switch import model_key

        route = plan.get("route") or {}
        was = plan.get("previous") or {}
        now, now_model = str(route.get("provider") or ""), str(route.get("model") or "")
        provider, model = str(was.get("provider") or ""), str(was.get("model") or "")
        own, own_model = str(was.get("own_provider") or ""), str(was.get("own_model") or "")

        def command(to: str, named: str, at: str, *, always: bool = False) -> str:
            kept = model_key(named) == model_key(at)
            return f"/provider switch {to}" + ("" if kept and not always else f" {named}")

        new_default = str(settings_patch.get("llm_model") or model)
        if scope == "thread":
            back = [f"{command(own, own_model, now_model)} thread"] if own != now else []
        elif provider == now:
            back = []
        elif scope == "global":
            back = [f"{command(provider, model, new_default)} global"]
        elif own == provider and own_model == model:
            # It followed the default, or agreed with it: one command again.
            back = [command(provider, model, new_default)]
        elif own == provider and command(provider, model, new_default) == command(
            own, own_model, now_model
        ):
            # Both were only translated, so the bare command translates back.
            back = [command(provider, model, new_default)]
        else:
            back = [
                f"{command(provider, model, new_default)} global",
                f"{command(own, own_model, now_model, always=True)} thread",
            ]
        if not back:
            return []
        lines = [f"To go back: {' and then '.join(back)}"]
        if plan.get("previous_base_url"):
            lines.append(
                "The old address was set by hand, so also: /env set"
                f" llm_base_url {plan['previous_base_url']}"
            )
        return lines

    async def _own_route_note(self, provider: str) -> str:
        """Says that this conversation did NOT move with a default-only write,
        when a provider or address of its own is what keeps it where it is. One
        with only a model of its own does follow the default: the plan's notes
        cover it."""
        config = await self._thread_config_for_display()
        own = (config or {}).get("llm_config") or {}
        if own.get("provider") is None and own.get("base_url") is None:
            return ""
        named = " ".join(str(own[name]) for name in ("provider", "model") if own.get(name))
        return (
            "This conversation keeps its own route"
            + (f" ({named})" if named else "")
            + f". To move it too: /provider switch {provider}"
        )

    def _switch_refusal(
        self,
        plan: Mapping[str, Any],
        *,
        provider: str,
        model: str,
        scope: str,
        retype: str,
        suffix: str,
        force: bool = False,
    ) -> CommandOutput:
        """Why nothing was switched, and the one thing to type next."""
        status = str(plan.get("status") or "failed")
        route = plan.get("route") or {}
        target = str(route.get("provider") or provider)
        label = self._provider_label(target)
        address = str(route.get("base_url") or "")

        if status == "choose_model":
            models = [str(item) for item in plan.get("models") or []]
            wanted = str(plan.get("wanted") or "")
            if not models and int(plan.get("model_count") or 0) == 0:
                via = " through the CLIProxy" if route.get("via_cliproxy") else ""
                unchecked = not plan.get("testable", True)
                text = (
                    f"{label}{via} gave no list of models to pick from"
                    + (
                        ", and it cannot be tested from here"
                        if unchecked
                        else ""
                    )
                    + ". Nothing was changed. Name the model:"
                    f" `/provider switch {provider} <model>"
                    + (" --force" if unchecked or force else "")
                    + f"{suffix}`"
                )
                return command_error(text)
            head = (
                f"{label} does not list {wanted}."
                if wanted
                else f"Which {label} model?"
            )
            count = int(plan.get("model_count") or len(models))
            text = (
                f"{head}\nNothing was changed. Pick one"
                + (f" ({len(models)} of {count} shown)" if count > len(models) else "")
                + f": `/provider switch {provider} <model>{suffix}`"
            )
            form = form_payload(
                f"{label}: pick a model",
                [
                    form_tab(
                        "Model",
                        [radio_field("model", [form_option(item) for item in models])],
                    )
                ],
                submit_command=f"provider switch {provider} {{model}}{suffix}",
                footer_hint="Enter switch · Esc cancel",
            )
            return command_info(text, data=command_data(form=form))
        if status == "untestable":
            return command_error(
                f"{label} cannot be checked from here, so nothing was changed."
                f" To switch without a test: {retype} --force{suffix}"
            )
        if status == "no_proxy":
            return command_error(
                "There is no CLIProxy route to switch to: this server has no"
                " proxy address on record"
                + (
                    ", or a key of the provider's own takes its place for a"
                    " single conversation (try without thread)"
                    if scope == "thread"
                    else ""
                )
                + ". Nothing was changed. To record the address:"
                " `/env set cliproxy_management_url <http://host:8318>`"
            )
        if status == "no_key":
            can_store = self._command_offerable("provider set")
            if plan.get("problem") == "gatekeeper_key":
                text = (
                    f"The only {label} key stored here is the CLIProxy's own,"
                    " and there is no CLIProxy address to use it with. Nothing"
                    " was changed."
                )
                if can_store:
                    text += (
                        " Either give the proxy's address (`/env set"
                        " cliproxy_management_url <http://host:8318>`) or store"
                        f" a real key (`/provider set {target} <key>`), then"
                        f" {retype}{suffix}"
                    )
                return command_error(text)
            if plan.get("problem") == "vendor_key":
                text = (
                    f"The {label} key stored here is for {label} itself, and the"
                    " CLIProxy does not take it. Nothing was changed."
                )
                if scope != "thread" and self.thread_id and plan.get("thread_rides_proxy"):
                    text += (
                        " One conversation can use the CLIProxy's own login:"
                        f" {retype} thread"
                    )
                return command_error(text)
            text = f"No API key is stored for {label}. Nothing was changed."
            if can_store:
                text += f" Store one: `/provider set {target} <key>`, then {retype}{suffix}"
            elif self.is_admin is False:
                text += " An admin has to store one first."
            else:
                # The command itself is blocked here (a public Discord channel,
                # an agent), not the person.
                text += (
                    f" Store one with /provider set {target} from a private chat,"
                    f" the CLI or the app, then {retype}{suffix}"
                )
            if scope != "thread" and self.thread_id and plan.get("thread_rides_proxy"):
                text += (
                    ". Or use the CLIProxy's own login for this conversation"
                    f" only: {retype} thread"
                )
            return command_error(text)
        message = _sentence(plan.get("message"))
        tested = str(route.get("model") or "")
        where = f" at {address}" if address else ""
        asked = f" Asked {tested}{where}:" if tested else ""
        hint = str(plan.get("hint") or "")
        return command_error(
            f"{label} did not answer, so nothing was changed.{asked} {message}"
            + (f" {hint}" if hint else "")
            + (
                "\nThe CLIProxy's own login can serve this conversation:"
                f" {retype} thread"
                if scope != "thread" and self.thread_id and plan.get("thread_rides_proxy")
                else ""
            )
            + f"\nTo switch anyway: {retype} --force{suffix}"
        )

    async def _cmd_provider_test(self, bound: BoundArgs) -> str | CommandOutput:
        """Ask a provider for one word, with the model that matters.

        For the provider this conversation is on, that is this conversation's
        own model and address. Testing the server default instead told a user
        about a route they were not using, and on a CLIProxy that pauses a
        login after one model's limit it broke the one they were (2026-12-17).
        """
        from ..config.llm_providers import get_llm_provider_spec

        settings = await self.api.get_settings()
        config = await self._thread_config_for_display()
        own = (config or {}).get("llm_config") or {}
        active = self._canonical_provider(
            own.get("provider") or settings.get("llm_provider")
        )
        raw = str(bound.get("provider") or active)
        spec = get_llm_provider_spec(raw)
        if spec is None:
            return self._unknown_provider_error(raw or "<active>")
        label = self._provider_label(spec.id)

        # The provider this conversation is on: its own route as it stands.
        # Any other: a dry run of switching to it, so "test" and "switch"
        # cannot disagree. That is the BARE switch, the one the reply names:
        # one conversation alone can resolve to another address and key.
        request: dict[str, Any] = {
            "scope": "thread" if self.thread_id else "global",
            "thread_id": self.thread_id or None,
        }
        if spec.id != active:
            request["provider"] = spec.id
            request["scope"] = "both" if self.thread_id else "global"
        plan = await self.api.plan_llm_route(request, user_id=self.user_id)
        if plan.get("status") == "choose_model":
            # It does not offer this conversation's model. Any model proves the
            # provider answers; the switch is where the choice gets asked.
            offered = [plan.get("default_model"), *(plan.get("models") or [])]
            stand_in = next((str(item) for item in offered if item), "")
            if not stand_in and plan.get("testable", True):
                return command_error(
                    f"{label} lists no model to test with."
                    f" Name one: `/provider switch {spec.id} <model>`"
                )
            if stand_in:
                plan = await self.api.plan_llm_route(
                    {**request, "model": stand_in}, user_id=self.user_id
                )
            else:
                plan = {**plan, "status": "untestable"}
        if plan.get("status") == "untestable":
            return command_info(
                f"{label} cannot be tested from here. Nothing was sent."
            )
        if plan.get("status") == "no_key":
            return self._switch_refusal(
                plan, provider=spec.id, model="", scope=str(request["scope"]),
                retype=f"/provider test {spec.id}", suffix="",
            )
        route = plan.get("route") or {}
        model = str(route.get("model") or "?")
        address = str(route.get("base_url") or "")
        where = f" at {address}" if address else ""
        hold = self._hold_from_thread_config(config) if spec.id == active else None
        held = (
            " This conversation is on its fallback for now, so its messages go"
            f" there instead: {self._hold_summary(hold)}"
            if hold
            else ""
        )
        if plan.get("status") == "ready":
            return command_success(
                f"{label} provider test succeeded: {model} answered{where}."
                + (
                    f" To use it: /provider switch {spec.id}"
                    if spec.id != active
                    else ""
                )
                + held
            )
        hint = str(plan.get("hint") or "")
        return command_error(
            f"{label} provider test failed (asked {model}{where}):"
            f" {_sentence(plan.get('message'))}" + (f" {hint}" if hint else "") + held
        )

    async def _claude_on_openai_cliproxy_note(self, scope: str) -> str:
        """The B14 drift note for /model, or "" when not applicable.

        Applicable when the EFFECTIVE route for the written scope is the
        openai provider over a CLIProxy-shaped base URL (thread overrides
        win for scope "thread"). Best effort: any lookup fault returns ""
        rather than failing a successful model write.
        """
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url

        try:
            settings = await self.api.get_settings()
        except Exception:  # noqa: BLE001 - the note degrades, never fails.
            return ""
        provider = str(settings.get("llm_provider") or "")
        base_url = str(settings.get("llm_base_url") or "")
        if scope == "thread" and self.thread_id:
            try:
                tc = await self.api.get_thread_config(self.thread_id)
            except Exception:  # noqa: BLE001 - same degrade stance.
                tc = None
            llm = (tc or {}).get("llm_config") or {}
            if isinstance(llm, Mapping):
                provider = str(llm.get("provider") or "") or provider
                base_url = str(llm.get("base_url") or "") or base_url
        if self._canonical_provider(provider) != "openai":
            return ""
        if not base_url or not looks_like_cliproxy_url(base_url):
            return ""
        return f" Note: {CLAUDE_VIA_OPENAI_ROUTE_WARNING}"


    _RP_STATUS_TEXT = {
        "active": "active (confirmed on the last turn)",
        "wired": "wired (capable, not yet confirmed on a turn)",
        "dropped": "DROPPED (reasoning is generated but not passed back)",
        "not_applicable": "not applicable (reasoning off, or the model can't reason)",
    }

    async def _cmd_provider_reasoning_passback(
        self, bound: BoundArgs
    ) -> str | CommandOutput:
        """Show whether prior-turn reasoning is replayed to the active model."""
        from ..vendor.react_agent.reasoning_passback import (
            classify_reasoning_passback,
            resolve_status_with_observation,
        )

        provider = model = api_mode = ""
        rp: dict[str, Any] | None = None

        agent = self._agent()
        resolver = (
            getattr(agent, "_get_llm_config_for_thread", None) if agent else None
        )
        effective: Any = None
        if callable(resolver):
            try:
                effective = resolver(self.thread_id or "")
            except Exception:  # noqa: BLE001
                effective = None

        if effective is not None:
            info = classify_reasoning_passback(effective)
            status, confirmed_at = resolve_status_with_observation(
                info, self.thread_id or None
            )
            provider = str(getattr(effective, "provider", "") or "")
            model = str(getattr(effective, "model", "") or "")
            api_mode = str(getattr(effective, "openai_api_mode", "") or "")
            rp = {**info.as_dict(), "status": status, "last_confirmed_at": confirmed_at}
        else:
            if self.thread_id and hasattr(self.api, "get_thread_overview"):
                overview = await self.api.get_thread_overview(
                    self.thread_id, user_id=self.user_id
                )
                llm = (overview or {}).get("llm") or {}
                rp = llm.get("reasoning_passback")
                provider = str(llm.get("provider", "") or "")
                model = str(llm.get("model", "") or "")
                api_mode = str(llm.get("api_mode", "") or "")
            if not rp:
                return command_error(
                    "Reasoning-passback status is unavailable here. "
                    "Send a message to activate a thread, then retry."
                )

        scope_word = "thread" if self.thread_id else "global"
        status = str(rp.get("status", ""))
        status_text = self._RP_STATUS_TEXT.get(status, status or "unknown")
        confirmed_at = rp.get("last_confirmed_at")
        if status == "active" and confirmed_at:
            from datetime import datetime

            try:
                when = datetime.fromtimestamp(float(confirmed_at)).isoformat(
                    timespec="seconds"
                )
                status_text += f" ({when})"
            except (ValueError, OSError, OverflowError):
                pass  # bad timestamp: skip the confirmed-at annotation

        turns = {
            "all_turns": "every assistant turn",
            "tool_call_turns_only": "tool-call turns only",
            "none": "not replayed",
        }.get(str(rp.get("scope", "")), str(rp.get("scope", "")))

        rows = [
            ("Provider", provider or "Unknown"),
            ("Model", model or "Unknown"),
            ("API mode", api_mode or "-"),
            ("Mechanism", str(rp.get("mechanism_label", ""))),
            ("Fidelity", str(rp.get("fidelity", ""))),
            ("Replayed on", turns),
            ("Reasoning", "on" if rp.get("reasoning_enabled") else "off"),
            ("Status", status_text),
            ("Verified", "yes (round-trip smoke-tested)" if rp.get("verified") else "no"),
        ]
        width = max(len(label) for label, _ in rows)
        lines = [f"Reasoning passback ({scope_word} scope)"]
        for label, value in rows:
            lines.append(f"  {label:<{width}}  {value}")
        caveats = rp.get("caveats") or []
        if caveats:
            lines.append("Caveats:")
            for caveat in caveats:
                lines.append(f"  - {caveat}")
        return "\n".join(lines)

    async def _provider_status_map(self) -> dict[str, dict[str, str]]:
        """Server-side credential presence per managed provider.

        Best effort: the env listing is admin-gated, so non-admin callers see
        ``unknown`` statuses instead of an error.
        """
        env_fields: dict[str, str] = {}
        env_error = ""
        try:
            data = await self.api.get_env_vars(user_id=self.user_id)
            for entry in data.get("entries", []):
                if not isinstance(entry, Mapping):
                    continue
                name = str(entry.get("name") or "")
                if name:
                    env_fields[name] = "set" if entry.get("is_set") else "missing"
        except Exception:  # noqa: BLE001 - status views degrade, never fail.
            env_error = "unavailable (admin only)"

        statuses: dict[str, dict[str, str]] = {}
        for provider in PROVIDERS:
            server_set = any(
                env_fields.get(setting) == "set"
                for setting in PROVIDER_SECRET_SETTINGS[provider].values()
            )
            if server_set:
                statuses[provider] = {"status": "authenticated", "source": "server"}
            elif env_error:
                statuses[provider] = {"status": "unknown", "source": env_error}
            else:
                statuses[provider] = {"status": "missing key", "source": ""}
        return statuses

    @staticmethod
    def _provider_entries(
        settings: Mapping[str, Any],
        status: Mapping[str, Mapping[str, str]],
    ) -> list[dict[str, Any]]:
        from ..config.llm_providers import (
            get_llm_provider_spec,
            list_llm_provider_specs,
        )

        # Canonicalize through the spec registry so an alias in llm_provider
        # marks its canonical spec active instead of appending a ghost
        # "unknown provider" entry.
        raw_active = LLMCommandsMixin._normalize_provider(
            settings.get("llm_provider", "")
        )
        active_spec = get_llm_provider_spec(raw_active)
        active_provider = active_spec.id if active_spec is not None else raw_active
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for spec in list_llm_provider_specs():
            provider = spec.id
            seen.add(provider)
            if provider in PROVIDER_SECRET_SETTINGS:
                status_entry = status.get(provider, {})
                status_text = status_entry.get("status", "missing key")
                source_text = status_entry.get("source", "")
            else:
                status_text = "n/a"
                source_text = ""
            entries.append(
                {
                    "provider": provider,
                    "label": spec.label,
                    "tier": spec.tier,
                    "notes_for_user": spec.notes_for_user,
                    "active": provider == active_provider,
                    "status": status_text,
                    "source": source_text,
                }
            )
        # Surface an active provider that isn't registered (custom or removed)
        # at the top of the unverified group so the status line stays legible.
        if active_provider and active_provider not in seen:
            entries.append(
                {
                    "provider": active_provider,
                    "label": active_provider,
                    "tier": "unverified",
                    "notes_for_user": "",
                    "active": True,
                    "status": "unknown provider",
                    "source": "",
                }
            )
        return entries

    @staticmethod
    def _parse_provider_values(
        provider: str,
        args: list[str],
    ) -> tuple[dict[str, str], str]:
        allowed = PROVIDER_SECRET_SETTINGS[provider]
        values: dict[str, str] = {}
        if len(args) == 1 and not _looks_like_field_pair(args[0], allowed):
            # One bare value is the key itself. Anthropic has two slots, and
            # the key's own shape says which: a CLIProxy gatekeeper, or a real
            # key for api.anthropic.com.
            from ..vendor.react_agent.cliproxy import (
                looks_like_cliproxy_gatekeeper_key,
            )

            value = args[0].strip()
            field = (
                "direct_api_key"
                if "direct_api_key" in allowed
                and not looks_like_cliproxy_gatekeeper_key(value)
                else "api_key"
            )
            return {field: value}, ""
        for arg in args:
            if "=" not in arg:
                # Deliberately do not echo the raw token: a mis-typed
                # invocation may paste a bare secret as the value.
                return {}, (
                    "Expected one key, or key=value credential fields "
                    "(bare value not echoed in case it is a secret). "
                    f"Allowed fields: {', '.join(sorted(allowed))}."
                )
            key, value = arg.split("=", 1)
            key = str(key or "").strip().casefold().replace("-", "_")
            value = value.strip()
            # The name as an env file spells it: OPENROUTER_API_KEY=...
            key = {setting: field for field, setting in allowed.items()}.get(key, key)
            if key not in allowed:
                return {}, (
                    f"Unsupported {LLMCommandsMixin._provider_label(provider)} "
                    "credential field. "
                    f"Allowed fields: {', '.join(sorted(allowed))}"
                )
            if not value:
                return {}, f"Credential field {key} cannot be blank."
            values[key] = value
        return values, ""

    @staticmethod
    def _provider_label(provider: str) -> str:
        canonical = LLMCommandsMixin._normalize_provider(provider)
        try:
            from ..config.llm_providers import get_llm_provider_spec

            spec = get_llm_provider_spec(canonical) if canonical else None
        except Exception:
            spec = None
        if spec is not None:
            return spec.label
        return str(provider or "Unknown")

    @staticmethod
    def _normalize_provider(value: Any) -> str:
        return str(value or "").strip().casefold()

    @staticmethod
    def _status_text(entry: Mapping[str, str] | None) -> str:
        if not entry:
            return "missing key"
        source = entry.get("source", "")
        status = entry.get("status", "missing key")
        return f"{status} ({source})" if source else status

    def _unknown_provider_error(self, provider: str) -> CommandOutput:
        """The shared "no such provider" failure, returned as-is by every
        handler that resolves a provider name (also the setup mixin's).

        Names the CLIProxy path too, because a subscription target is the
        likeliest thing a caller means by a name the registry does not
        know. The three targets that are not also registry ids dispatch
        straight from /provider, so they never reach here; the rest of
        the catalog needs the pointer. Gated on offerability so a caller
        the command would refuse is not sent at it.
        """
        from .provider_switch import looks_like_api_key

        if looks_like_api_key(provider):
            return command_error(
                "That looks like an API key where the provider's name goes (not"
                " repeated here). Nothing was changed. To store one:"
                " `/provider set <provider> <key>`"
            )
        hint = "Run /provider list to see the registered providers."
        if self._command_offerable("provider cliproxy"):
            hint += (
                " Subscription (OAuth) targets are a separate catalog: "
                "/provider cliproxy."
            )
        return command_error(f"Unknown provider: {provider}. {hint}")
