"""Chat approval of a RISKY MCP install by an admin's thread (plan D4, B16).

A confirmation-required install plan (a stdio command, a git repo, a bundle)
used to be installable only through the REST/UI path, where ``confirmed``
comes from an admin's own authenticated request. This module is the interim
guard that lets the agent drive it from chat instead, until backlog #545 adds
a button or command approval. The threat it answers is the one the old rule
answered: ``confirmed`` is an LLM-supplied tool argument, so honouring it on
its own would let a prompt-injected admin thread self-approve an arbitrary
launch. The guard makes the approval depend on something the model cannot
produce: a LATER turn that a human started.

The contract, as the two call sites in ``tools/search_mcp.py`` apply it:

1. The first install/retry call for a risky plan installs nothing. It mints
   an approval token bound to (user, thread, action, plan fingerprint) and
   stamped with the identity of the turn that minted it, and returns the
   risk explanation for the agent to relay before ending its turn.
2. ``confirmed=true`` with the token is refused in the turn that minted it
   (same holder-turn identity), in any turn the harness did not stamp as
   started by a human on an interactive surface, for another thread, user
   or action, for a changed plan, after expiry, and after one use.
3. Text inside a tool result can satisfy none of that: the turn identity is
   the holder-turn buffer the chat doors open (``core/turn_stream_buffer``),
   and the origin stamps are what ``graph_run_config`` wrote for the turn.

Origin: ``hook_is_autonomous`` folds in every autonomous source (TODO
ticker, trigger, watchdog, dream, background bash, the worker's
``is_self_invoke`` relays, callable requests and handoffs) and is absent on
a config no graph run stamped; ``hook_holder_kind`` is the turn's source
label, "user" for the chat doors. Nested calls (``tool_invoke``, ``nym.*``)
inherit both stamps from the turn that made them, so they are judged as
that turn, and the same-turn check then refuses them. ``nym.thread`` into
a callable thread runs with ``hook_is_autonomous`` False but holder kind
"callable", which is why the holder kind is checked as well. Absent stamps
fail closed.

Turn identity: every door that runs a turn through ``core/turn_runner`` opens
one live buffer per holder turn (``POST /chat`` streaming, the CLI, the chat
bots, the MCP server, every autonomous turn via the stream bridge). The sync
door (``/chat/sync``, the in-process webhook bots) opens none, so a redeem
from it fails closed with ``unknown_turn``; a mint from it records no turn
and the token is then redeemable from a streaming door only.

Records: one durable JSON file per pending approval under the shared
``ApprovalRecordStore`` (``data_dir/mcp_install_approvals/``), so a resolve
surface (#545) can list and act on the same record, plus an in-process copy
that is the AUTHORITY for every check. The file is agent-writable, so a
planted file is never a token (the #346/#385 shape); an API restart between
mint and redeem simply means a fresh token is minted and the user is asked
again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, List, Optional

from .approval_records import ApprovalRecordStore
from .mcp_execution_gate import compute_mcp_revision_hash
from .time_utils import parse_usage_timestamp as _parse_iso
from .time_utils import utc_now as _utc_now
from .turn_stream_buffer import STATE_LIVE, get_turn_stream_registry

logger = logging.getLogger(__name__)

#: How long a minted token stays redeemable. Long enough for the user to read
#: the explanation and answer, short enough that a token left in a transcript
#: does not outlive the conversation it was minted in.
APPROVAL_TTL_SECONDS = 30 * 60

#: Pending tokens one user may hold at once (distinct plans). Bounds the disk
#: and memory a minting loop can claim; a re-request for the same plan reuses
#: its pending token instead of minting another.
MAX_PENDING_PER_USER = 20

#: Durable records older than expiry by this slack are crash orphans.
STALE_RECORD_SLACK_SECONDS = 300

ACTIONS = ("install", "retry")

#: The ``hook_holder_kind`` stamps of a turn a human started. Every chat door
#: stamps "user" (the API coerces a client-sent source to it unless the
#: request is an ``is_self_invoke`` relay); callable, handoff, request, dream,
#: ticker, trigger, watchdog and background-bash turns stamp their own kind.
INTERACTIVE_HOLDER_KINDS = frozenset({"user"})

#: Plan fields that describe WHAT WOULD RUN. ``preview_token``,
#: ``candidate_id``, ``can_install`` and the config bookkeeping are left out:
#: they differ between a preview-token call and a source call for the same
#: plan, and supplying a config value at redeem time must not read as a
#: changed plan.
_PLAN_FINGERPRINT_KEYS = (
    "source_type",
    "runtime_type",
    "source_url",
    "bundle_path",
    "command_preview",
    "install_steps",
    "risk_signals",
)

_STORE = ApprovalRecordStore("mcp_install_approvals", noun="MCP install approval")

# token -> the minted record. The authority for redeem (see the module
# docstring); the disk twin exists for resolve surfaces and crash orphans.
_LIVE: Dict[str, Dict[str, Any]] = {}
_LIVE_LOCK = threading.Lock()


def approvals_dir():
    return _STORE.dir()


def plan_fingerprint(action: str, server_id: str, defn: Any, plan: Dict[str, Any]) -> str:
    """Content hash of what a token approves: the action, the server id, the
    definition's launch surface (the same hash the execution gate approves,
    so an on-disk edit of the command between mint and redeem invalidates
    the token) and the plan fields that say what would run."""
    surface = {
        "action": action,
        "server_id": server_id,
        "launch": compute_mcp_revision_hash(defn),
        "plan": {key: plan.get(key) for key in _PLAN_FINGERPRINT_KEYS},
    }
    canonical = json.dumps(surface, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def turn_identity(thread_id: str) -> Optional[str]:
    """The id of the holder turn now running on ``thread_id``, or None when
    no live turn is on record (the sync door, or no turn at all)."""
    buffer = get_turn_stream_registry().get(thread_id)
    if buffer is None or buffer.state != STATE_LIVE:
        return None
    return buffer.turn_id


def turn_is_interactive(config: Any) -> bool:
    """True only when the run config says a human started this turn on an
    interactive surface. Unknown (unstamped) fails closed."""
    configurable = config.get("configurable") if isinstance(config, dict) else None
    if not isinstance(configurable, dict):
        return False
    autonomous = configurable.get("hook_is_autonomous")
    if autonomous is None or bool(autonomous):
        return False
    return str(configurable.get("hook_holder_kind") or "") in INTERACTIVE_HOLDER_KINDS


def risk_explanation(risk_signals: List[Dict[str, Any]]) -> str:
    """The plan's risk signals as plain-language lines for the agent to relay."""
    lines = []
    for signal in risk_signals or ():
        if not isinstance(signal, dict):
            continue
        label = str(signal.get("label") or signal.get("id") or "risk")
        severity = str(signal.get("severity") or "low")
        description = str(signal.get("description") or "").strip()
        flag = ", needs approval" if signal.get("requires_confirmation") else ""
        line = f"- {label} ({severity}{flag})"
        lines.append(f"{line}: {description}" if description else line)
    return "\n".join(lines) if lines else "- This install needs approval before it runs."


@dataclass(frozen=True)
class ApprovalOutcome:
    """What a call site does next: install (``approved``) or return the
    refusal/first-call payload built by :meth:`payload`."""

    approved: bool
    reason: str
    record: Optional[Dict[str, Any]]
    message: str

    def payload(self, *, server_id: str, plan: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "requires_confirmation": True,
            "installed": False,
            "server_id": server_id,
            "message": self.message,
            "risk_explanation": risk_explanation(list(plan.get("risk_signals") or [])),
            "risk_signals": plan.get("risk_signals") or [],
            "plan": plan,
        }
        if self.reason:
            body["approval_refused"] = self.reason
        if self.record is not None:
            body["approval_token"] = self.record["record_id"]
            body["approval_expires_at"] = self.record["expires_at"]
        return body


def _caller_is_admin(user_id: str) -> bool:
    """Role check against the live agent's account store; fails closed."""
    try:
        from .agent import get_current_agent

        agent = get_current_agent()
        if agent is None or not user_id:
            return False
        user = agent.accounts_repo.get_user_by_id(user_id)
        return bool(user) and getattr(user, "role", "") == "admin"
    except Exception:  # noqa: BLE001 - any lookup fault denies
        logger.debug("mcp install approval: role lookup failed", exc_info=True)
        return False


def _expired(record: Dict[str, Any], now: Any) -> bool:
    expiry = _parse_iso(record.get("expires_at"))
    return expiry is None or expiry <= now


def _forget(token: str) -> None:
    with _LIVE_LOCK:
        _LIVE.pop(token, None)
    _STORE.delete(token)


def _sweep_live(now: Any) -> None:
    """Drop expired in-process records (and their files) on every mint and
    redeem, so the map never grows past what is live."""
    with _LIVE_LOCK:
        stale = [token for token, record in _LIVE.items() if _expired(record, now)]
        for token in stale:
            _LIVE.pop(token, None)
    for token in stale:
        _STORE.delete(token)


def _pending_for(
    *, user_id: str, thread_id: str, action: str, fingerprint: str
) -> Optional[Dict[str, Any]]:
    with _LIVE_LOCK:
        for record in _LIVE.values():
            if (
                record.get("user_id") == user_id
                and record.get("thread_id") == thread_id
                and record.get("action") == action
                and record.get("plan_hash") == fingerprint
            ):
                return dict(record)
    return None


def _mint(
    *,
    action: str,
    user_id: str,
    thread_id: str,
    server_id: str,
    fingerprint: str,
    plan: Dict[str, Any],
    now: Any,
) -> Optional[Dict[str, Any]]:
    """Write a fresh record (memory first, then disk). None at the per-user cap."""
    with _LIVE_LOCK:
        held = sum(1 for record in _LIVE.values() if record.get("user_id") == user_id)
    if held >= MAX_PENDING_PER_USER:
        return None
    record = {
        "record_id": uuid.uuid4().hex,
        "kind": "mcp_install_approval",
        "action": action,
        "user_id": user_id,
        "thread_id": thread_id,
        "server_id": server_id,
        "plan_hash": fingerprint,
        "minted_turn_id": turn_identity(thread_id) or "",
        "parsed_summary": str(plan.get("parsed_summary") or ""),
        "risk_signals": list(plan.get("risk_signals") or []),
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat(),
    }
    with _LIVE_LOCK:
        _LIVE[record["record_id"]] = dict(record)
    try:
        _STORE.write(record)
    except Exception:  # noqa: BLE001 - the in-process copy is the authority
        logger.warning("could not persist MCP install approval %s", record["record_id"], exc_info=True)
    return record


def _redeem(
    token: str,
    *,
    action: str,
    user_id: str,
    thread_id: str,
    fingerprint: str,
    config: Any,
    now: Any,
) -> str:
    """Why ``token`` cannot be redeemed here, or "" after consuming it."""
    with _LIVE_LOCK:
        record = _LIVE.get(token)
    if record is None:
        return "unknown_token"
    if _expired(record, now):
        _forget(token)
        return "expired"
    if (
        record.get("user_id") != user_id
        or record.get("thread_id") != thread_id
        or record.get("action") != action
    ):
        return "unknown_token"
    if not _caller_is_admin(user_id):
        return "not_admin"
    if record.get("plan_hash") != fingerprint:
        return "plan_changed"
    if not turn_is_interactive(config):
        return "not_interactive"
    turn = turn_identity(thread_id)
    if turn is None:
        return "unknown_turn"
    if turn == record.get("minted_turn_id"):
        return "same_turn"
    _forget(token)
    return ""


_NEXT_STEP = (
    "Tell the user plainly what would run and why it is risky, then END YOUR "
    "TURN and wait for their answer. If they approve in their next message, "
    "call this action again with the same arguments plus confirmed=true and "
    "approval_token=\"{token}\". The token works only in a later turn that the "
    "user starts on this thread, only for this exact plan, once, and until "
    "{expires}. It is refused in the turn that minted it, so do not retry now."
)

_REFUSALS = {
    "missing_token": "confirmed=true needs the approval_token from the earlier result.",
    "same_turn": (
        "The approval token was minted in this turn, so it cannot be redeemed yet. "
        "End your turn and ask the user; call again with the same token once "
        "their reply has started a new turn."
    ),
    "not_interactive": (
        "This turn was not started by the user on an interactive surface (it is "
        "autonomous, nested, a callable-thread call, or unattributed), so no "
        "approval token can be redeemed in it. The user must approve from a chat "
        "turn on this thread; if nobody is watching, use notify."
    ),
    "unknown_turn": (
        "Nymeria could not identify this turn (no live streaming turn on this "
        "thread), so the approval cannot be verified. Ask the user to approve "
        "from the desktop app, the CLI or a streaming chat client."
    ),
    "unknown_token": (
        "The approval token is not valid here: unknown, already used, minted by "
        "an earlier server process, or bound to another thread, user or action."
    ),
    "expired": "The approval token has expired.",
    "plan_changed": (
        "The install plan differs from the one the token was issued for, so the "
        "token does not apply."
    ),
    "not_admin": "Only an admin account's thread can approve a risky MCP install.",
}


def approve_risky_install(
    *,
    action: str,
    user_id: str,
    thread_id: str,
    config: Any,
    server_id: str,
    defn: Any,
    plan: Dict[str, Any],
    confirmed: bool,
    approval_token: str,
) -> ApprovalOutcome:
    """Decide one install/retry call for a confirmation-required plan.

    Redeems ``approval_token`` when ``confirmed`` and every check in the
    module docstring passes (the token is consumed first, so a failing
    install never leaves a reusable token). Otherwise returns the pending
    token for this exact plan (reused when one is live, minted when not)
    with the reason the redeem failed, if one was attempted, and the
    instruction the agent must relay.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown approval action {action!r}")
    now = _utc_now()
    fingerprint = plan_fingerprint(action, server_id, defn, plan)
    reason = ""
    if confirmed:
        if approval_token:
            # Before the sweep, so a token that expired reads as expired
            # rather than unknown.
            reason = _redeem(
                approval_token,
                action=action,
                user_id=user_id,
                thread_id=thread_id,
                fingerprint=fingerprint,
                config=config,
                now=now,
            )
            if not reason:
                return ApprovalOutcome(approved=True, reason="", record=None, message="")
        else:
            reason = "missing_token"

    _sweep_live(now)
    record = _pending_for(
        user_id=user_id, thread_id=thread_id, action=action, fingerprint=fingerprint
    )
    if record is None:
        record = _mint(
            action=action,
            user_id=user_id,
            thread_id=thread_id,
            server_id=server_id,
            fingerprint=fingerprint,
            plan=plan,
            now=now,
        )
    if record is None:
        return ApprovalOutcome(
            approved=False,
            reason="pending_cap",
            record=None,
            message=(
                f"Nothing was installed: this user already holds {MAX_PENDING_PER_USER} "
                "pending MCP install approvals. Wait for them to expire, then ask again."
            ),
        )
    if reason == "same_turn":
        # The token is still good for the next turn: say so, without the
        # mint instruction that would read as "a new token was issued".
        message = f"Nothing was installed. {_REFUSALS[reason]}"
    else:
        parts = ["Nothing was installed."]
        if reason:
            parts.append(_REFUSALS[reason])
        parts.append(
            _NEXT_STEP.format(token=record["record_id"], expires=record["expires_at"])
        )
        message = " ".join(parts)
    return ApprovalOutcome(approved=False, reason=reason, record=record, message=message)


def list_pending(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Live (in-process) pending approvals, newest first; for resolve surfaces."""
    now = _utc_now()
    _sweep_live(now)
    with _LIVE_LOCK:
        rows = [dict(record) for record in _LIVE.values()]
    if user_id is not None:
        rows = [row for row in rows if row.get("user_id") == user_id]
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return rows


def sweep_stale_records() -> int:
    """Remove crash-orphaned record files (past expiry + slack)."""
    return _STORE.sweep_stale(STALE_RECORD_SLACK_SECONDS)


def _reset_for_tests() -> None:
    with _LIVE_LOCK:
        _LIVE.clear()


__all__ = [
    "ACTIONS",
    "APPROVAL_TTL_SECONDS",
    "ApprovalOutcome",
    "INTERACTIVE_HOLDER_KINDS",
    "MAX_PENDING_PER_USER",
    "approvals_dir",
    "approve_risky_install",
    "list_pending",
    "plan_fingerprint",
    "risk_explanation",
    "sweep_stale_records",
    "turn_identity",
    "turn_is_interactive",
]
