"""Agent-facing tool: ``request_credential`` opens a durable credential
request so the user can supply a credential (or sign in) from wherever they
are, runs a connection test, and lands the secret in the vault. The agent
never sees the secret, and never holds a link to the request either.

Modes:
    api_key / pat / form: the user enters the value in the desktop panel, in
        a hosted form reached by a one-time link, or by sending the ``/auth
        set`` slash command the tool result spells out. A slash command goes
        to the command dispatcher, not to a model turn.
    oauth: ``auth_code`` (browser redirect to a hosted callback) or
        ``device_code`` (RFC 8628, a short code entered on a second device).
        Auto-degrades to ``device_code`` when no ``NYMERIA_PUBLIC_URL`` is
        configured and the provider supports it.

State lives in ``nymeria/core/auth_prompt_coordinator.py`` (the request
registry, memory plus disk); behaviour shared with the HTTP endpoints and the
``/auth`` commands lives in ``nymeria/core/credential_requests.py``.

Contract: the tool returns IMMEDIATELY with ``status="dispatched"`` and an
honest ``delivery`` block. Nothing acknowledges an ``auth_prompt`` event, so
the result says which surfaces have a renderer and what the agent should tell
the user, never that a prompt is on screen. The request stays open for hours;
when the user saves or declines, the requesting thread is woken with the
outcome unless the agent passed ``resume=False``.
"""

from __future__ import annotations
from .registry import ToolGroup, register_tool_group

import asyncio
import json
import logging
import re
from typing import Annotated, Any, Optional

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from .. import config as config_mod
from ..config.settings import browser_api_port
from ..core.auth_prompt_coordinator import (
    LINK_TTL_SECONDS,
    PendingPrompt,
    clamp_request_ttl,
    get_auth_prompt_coordinator,
    hash_prompt_token,
    new_prompt_id,
    new_prompt_token,
    prompt_expires_at,
)
from ..core.credential_requests import (
    SIGN_IN_STEP_KEYS,
    RequestOrigin,
    apply_bind_target as _apply_bind_target,
    command_line,
    connect_url_for,
    describe_delivery,
    is_oauth,
    is_paste_back,
    new_announce_id,
    resolve_origin,
    show_line,
)
from ..core.credential_vault import get_credential_vault_repo
from ..core.event_bus import publish_autonomous_event
from ..core.oauth_device_flow import (
    cancel_poll_task,
    poll_device_token,
    register_poll_task,
)
from ..core.turn_render import turn_render_targets
from ..core.oauth_start import OAuthStartError, OAuthStartResult, start_oauth_flow
from .utils import get_thread_id, get_user_id

logger = logging.getLogger(__name__)


_MAX_DESCRIPTION_CHARS = 2000  # Bound the markdown payload sent over SSE
_MAX_DISPLAY_NAME_CHARS = 80  # Shown in every surface's one-line notices
_MAX_INSTRUCTIONS_CHARS = 4000  # Step-by-step text can be longer than description
_METHODS = ("auto", "link", "command")

# Format for bind_target: ``"type:id"``. The type whitelist matches existing
# allowed_targets conventions (``mcp_server:<id>`` used by mcp_runtime,
# ``native_tool:<name>`` used by native_credentials).
_BIND_TARGET_RE = re.compile(r"^(mcp_server|native_tool):[A-Za-z0-9_\-]{1,64}$")


def _generic_fields(provider: str) -> list[dict[str, Any]]:
    """Fallback field schema when the caller doesn't supply ``fields`` and
    no descriptor is available. One secret value, named ``value``."""
    return [
        {
            "name": "value",
            "label": f"{provider} API key",
            "secret": True,
            "placeholder": "",
            "help": "",
        }
    ]


def _existing_accounts_for(repo: Any, user_id: str, provider: str) -> list[dict[str, Any]]:
    provider_norm = provider.strip().lower()
    out: list[dict[str, Any]] = []
    for record in repo.list_credentials(owner_user_id=user_id, include_system=False, include_disabled=False):
        if (record.provider or "").strip().lower() != provider_norm:
            continue
        out.append(
            {
                "credential_id": record.id,
                "name": record.name,
                "account_label": record.account_label,
                "status": record.status,
                "last_used_at": record.last_used_at,
                "last_tested_at": record.last_tested_at,
            }
        )
    return out


def _safe_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip any caller-supplied field values; only the schema is allowed
    over SSE. Secret values must come from the user, never from the agent."""
    out: list[dict[str, Any]] = []
    for raw in fields or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "label": str(raw.get("label") or name),
                "secret": bool(raw.get("secret", True)),
                "placeholder": str(raw.get("placeholder") or ""),
                "help": str(raw.get("help") or ""),
                "kind": str(raw.get("kind") or ("password" if raw.get("secret", True) else "text")),
            }
        )
    return out


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str)


def _reusable_request(
    coordinator: Any,
    repo: Any,
    *,
    user_id: str,
    thread_id: str,
    provider: str,
    account_label: str,
    oauth: bool,
    kind: str,
) -> Optional[PendingPrompt]:
    """An open request this call should re-announce instead of duplicating:
    same thread, provider, account label and kind, whose vault row is still
    unfinished."""
    for prompt in coordinator.list_for_user(user_id):
        if prompt.thread_id != thread_id or prompt.provider != provider:
            continue
        if is_oauth(prompt) != oauth:
            continue
        if str((prompt.metadata or {}).get("account_label") or "") != account_label:
            continue
        record = repo.get_credential(prompt.credential_id)
        if record is None or record.status not in {"pending_setup", "invalid"}:
            continue
        if not oauth and record.kind != kind:
            # The vault row was created as another kind; a new row is the
            # honest answer, not a row whose kind no longer matches.
            continue
        return prompt
    return None


def _agent_message(
    *,
    prompt: PendingPrompt,
    origin: RequestOrigin,
    delivery: dict[str, Any],
    capture: Optional[str],
    can_link: bool,
    resume: bool,
    reused: bool,
) -> str:
    """What the agent is told to do next. States only what is known."""
    prefix = origin.command_prefix
    name = str(prompt.metadata.get("display_name") or prompt.provider)
    oauth = is_oauth(prompt)
    by_command = command_line(prompt, prefix)
    fresh = show_line(prompt, prefix)
    rendered = delivery["rendered_in_chat"]
    parts = [
        f"Credential request {prompt.request_code} for {name} is open until "
        f"{prompt.expires_at_iso}."
    ]
    if reused:
        parts.append("It replaces your earlier request for the same thing.")

    # Said on surfaces that show nothing. The agent may be relaying into a
    # room this turn cannot see (a callable thread or sub-agent answering a
    # turn that is shown in a group), so the instruction always names where.
    where = "in a private chat with Nymeria or in a Nymeria app, never in a group or channel"
    alternative = (
        f"tell them to send `{fresh}` {where}, to get the sign-in step"
        if oauth
        else f"tell them to send `{by_command}` as one message {where}, replacing "
        "the placeholder (it goes straight to the credential vault, not to you)"
    )
    if origin.shared_space:
        parts.append(
            "This chat is shared, so no link, sign-in address or code was posted "
            "in it. Tell the user to message Nymeria privately, or open any "
            f"private Nymeria client, and send `{prefix}auth` to finish. Never "
            "ask for the secret in this chat."
        )
    elif rendered:
        if oauth:
            parts.append("The sign-in step has been posted in the chat. Tell the user to follow it.")
        elif capture == "link":
            parts.append(
                f"A one-time setup link (valid {LINK_TTL_SECONDS // 60} minutes) has "
                "been posted in the chat. Tell the user to open it. You do not have "
                "the link and must not invent one."
            )
        else:
            parts.append(
                f"The chat shows what to send. Tell the user to send `{by_command}` "
                "as one message, replacing the placeholder. It goes straight to the "
                "credential vault; you will not see it."
            )
    else:
        if rendered is None and origin.interactive:
            parts.append(
                "If the user is in the Nymeria desktop app, a panel has opened "
                f"there. On any other client nothing appears: {alternative}."
            )
        elif origin.interactive:
            parts.append(f"Nothing is shown to the user on this surface: {alternative}.")
        else:
            parts.append(
                "No person started this turn, so nobody may be watching, and "
                + (
                    "this surface shows them nothing. "
                    if rendered is False
                    else "a panel opens only if they have the desktop app open. "
                )
                + f"The request waits: they can send `{prefix}auth` from any "
                "client to see it. If the task matters, tell them it is waiting "
                f"(the notify tool reaches them), naming request {prompt.request_code}."
            )

    if not origin.shared_space and (oauth or capture == "link"):
        if oauth or rendered:
            parts.append(f"If the link or code runs out, `{fresh}` gives a fresh one.")
        else:
            # Nothing posted a link on this surface, so say how to get one.
            parts.append(
                f"Sending `{fresh}` gives them a one-time link to a web form "
                "instead, and a fresh one whenever it runs out."
            )
    if not oauth and not origin.shared_space:
        if capture == "link":
            parts.append(
                'If the user would rather type it in chat, call this tool again with method="command".'
            )
        elif can_link:
            parts.append(
                'If the user would rather use a web form, call this tool again with method="link".'
            )
    parts.append(
        "You will be woken with the result when they finish or decline, so do "
        "not poll and do not ask them to say when they are done."
        if resume
        else "No follow-up turn will fire for this request (resume=false); the "
        "user will tell you when they want to carry on."
    )
    return " ".join(parts)


@tool
async def request_credential(
    provider: str,
    kind: str = "api_key",
    account_label: str = "",
    display_name: str = "",
    description: str = "",
    instructions: str = "",
    fields: Optional[list[dict[str, Any]]] = None,
    timeout_seconds: int = 0,
    flow: str = "",
    use_localhost: bool = False,
    bind_target: str = "",
    method: str = "auto",
    resume: bool = True,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Ask the user for a credential; the secret never passes through you.

    Opens a durable credential request the user can finish from any surface.

    How the user finishes depends on where they are, and the result tells you
    which applies and exactly what to say:

    - Nymeria desktop app: a panel opens.
    - Chat apps (Telegram, Discord, Slack, WhatsApp, Teams): the bot posts a
      one-time setup link, or the exact slash command to send.
    - Anywhere at all (CLI, mobile, a chat with no link): the user sends the
      ``command_line`` from the result, for example ``/auth set K7Q2 <value>``.
      A slash command is handled by the harness and goes straight to the
      credential vault. It is never sent to you or to the model provider.
      It belongs in a private chat with Nymeria or in a Nymeria app only:
      never tell anyone to send it in a group or channel, even when you
      are answering another agent and cannot see where its user is.
    - A shared chat (group, server channel): nothing sensitive is posted
      there. Tell the user to message Nymeria privately and send ``/auth``.

    For ``kind="oauth"`` the user is sent through the provider's sign-in
    (browser redirect for ``flow="auth_code"``, a short code for
    ``flow="device_code"``). Tokens land in the vault as
    ``kind="oauth_token"``.

    Read ``delivery`` and ``message`` in the result and relay what they say.
    Never tell the user a prompt or panel is on their screen unless the result
    says the chat shows it: nothing confirms delivery, and on many surfaces
    nothing appears at all. You never receive a setup link, so never write
    one. Never ask the user to paste the secret as an ordinary chat message.

    The request stays open for hours and survives a restart. You get no
    result now: when the user saves it or declines (the panel's Cancel,
    ``/auth deny``, or refusing consent at the provider), this thread is
    woken with the outcome: saved and verified or unverified, the credential
    id, the bind result, any note the user left (set ``resume=False`` to
    prevent that). A wrong value, a failed sign-in or a closed panel never
    wakes you: the user is told directly, the request stays open and they
    retry. A request that expires wakes nobody. Calling this tool again
    for the same provider in this thread re-announces the open request, so use
    that to switch ``method`` when the user says the first way does not suit.

    Args:
        provider: Service identifier. For OAuth, must be in the registry
            (``google_calendar``, ``google_gmail``, ``google_docs``,
            ``google_analytics``, ``google_business_profile``,
            ``google_youtube``, ``google_youtube_readonly``,
            ``google_youtube_creator``, ``outlook``), or ``mcp:<server id>``
            for an installed remote MCP server that signs in with OAuth (its
            install result says ``needs_auth``, or its tools say "You have not
            connected ... yet"). An ``mcp:`` sign-in is per user: the tokens
            serve only the user who signs in, the browser flow (``auth_code``)
            is the only one, and no ``bind_target`` is needed; each sign-in
            binds the server's tools to the thread that asked (the first one
            also lists them).
            For API-key modes any lowercase identifier works.
        kind: ``"api_key"`` (default), ``"pat"``, ``"oauth"``, or ``"form"``.
            ``"pat"`` and ``"form"`` are asked for exactly like
            ``"api_key"``; the kind is only recorded on the credential.
        account_label: Optional label for multi-account scenarios
            (e.g. ``"work"``, ``"personal"``).
        display_name: Optional human-readable name shown to the user.
            Defaults to the descriptor's display name or the provider id.
        description: Optional 1 to 2 sentence summary of what this connection
            is for (markdown supported). Keep it short.
        instructions: Optional step-by-step instructions for HOW the user
            obtains or signs in to this credential (markdown supported):
            where in the provider's dashboard the key lives, which account to
            pick during consent. Shown with the request on every surface.
        fields: Optional schema of fields, each
            ``{name, label, secret, placeholder, help, kind}``. ``kind`` is
            ``"password"`` (default for secret=True), ``"text"``, or
            ``"textarea"`` (multiline values like service-account JSON).
            Omit for a single ``value`` field. With several fields the
            command form is ``name=value`` pairs. Ignored for ``kind="oauth"``.
        timeout_seconds: How long the request stays open, in seconds
            (600 to 604800; default 86400, one day; smaller values are raised
            to 600). Links and sign-in steps are shorter-lived and can be
            re-issued for as long as the request is open.
        flow: For ``kind="oauth"`` only. ``"auth_code"`` for browser-redirect,
            ``"device_code"`` for a short code. Only ``outlook`` supports
            ``device_code``; the Google providers and ``mcp:`` servers are
            ``auth_code`` only and answer ``unsupported_flow`` to it. Omit to
            use the provider default: ``auth_code``, except that Outlook
            falls back to ``device_code`` by itself when no redirect address
            is available. So ``missing_public_url`` is never fixed by
            ``device_code``: use ``use_localhost``, or an admin sets
            ``NYMERIA_PUBLIC_URL``.
        use_localhost: For ``kind="oauth"`` only. Builds the auth_code
            redirect at ``http://localhost:<port>`` instead of
            ``NYMERIA_PUBLIC_URL``. Works directly when the user's browser is
            on the Nymeria machine. For a remote user the page they land on
            after approving will not load: they copy its address and send it
            with the ``command_line`` from the result. Set only after the
            user agrees.
        bind_target: Optional ``"type:id"`` binding applied automatically
            once the user finishes (never while the request is pending). It
            ADDS that target to the credential's readers and records the
            binding; the default readers stay. ``"native_tool:<name>"``
            makes that tool prefer this credential over others saved for
            the provider. ``"mcp_server:<id>"`` lets that MCP server read it
            and restarts the server's connection, but a server reads a
            credential only where its env or headers reference it as
            ``${credential:<credential_id>.<field>}``: binding does NOT
            fill in a key an installed server is still missing (that
            server keeps pointing at its own empty record). ``manage_mcp``
            describes how to give an MCP server a key. Bind failures are
            non-fatal: the credential still saves and the outcome you are
            woken with reports the failure.
            Validated against ``^(mcp_server|native_tool):[A-Za-z0-9_-]{1,64}$``.
        method: For non-OAuth kinds, how a chat-app user is asked to supply
            the value. ``"link"``: a one-time link (good for 15 minutes) to a
            web form on this Nymeria server; the value never touches the chat
            platform, but it needs ``NYMERIA_PUBLIC_URL`` and the user must
            be able to open a link. ``"command"``: the user sends the slash
            command in chat; works everywhere with no public URL, but the
            value passes through the chat platform and may stay in the
            user's own chat history (the bot deletes that message where the
            platform lets it).
            ``"auto"`` (default): link when a public URL is configured, else
            command. The command is accepted either way; this only chooses
            what the user is shown. Pick by what you know of the user, and
            switch if they ask.
        resume: When True (default) this thread is woken with the outcome
            when the user saves or declines. Pass False when the user only
            wants the credential set up for later and no task is waiting.

    Returns:
        JSON string. On success ``ok=True``, ``status="dispatched"``,
        ``credential_id`` (the vault record, created now with status
        ``pending_setup`` and no value until the user saves),
        ``prompt_id``, ``request_code``, ``provider``,
        ``method`` (``link``, ``command`` or ``oauth``), ``expires_at``,
        ``timeout_seconds``, ``resume``, ``reused`` (true when this call
        re-announced an open request instead of creating one), ``delivery``
        (``origin``, ``shared_space``, ``rendered_in_chat``: true, false, or
        null when it depends on the client; ``reason``) and ``message``
        (what to tell the user). ``command_line`` is present for non-OAuth
        requests and localhost paste-back sign-ins, never for a shared
        chat. On error ``ok=False`` with ``message`` saying what to do next
        and ``status`` one of
        ``missing_public_url``, ``unknown_provider``, ``unsupported_flow``,
        ``client_config_missing``, ``device_code_request_failed``,
        ``redirect_not_registered`` (an ``mcp:`` server's OAuth client was
        registered for another address: an admin re-runs its install, or
        retry with ``use_localhost=True``),
        ``invalid_bind_target``, ``error``.

    The tool does not block, so it is safe alongside other tool calls.
    """
    user_id = get_user_id(config)
    thread_id = get_thread_id(config)
    provider_norm = (provider or "").strip().lower()
    if not provider_norm:
        return _json({"ok": False, "status": "error", "message": "provider is required"})
    lifetime = clamp_request_ttl(timeout_seconds)
    kind_norm = (kind or "api_key").strip().lower()
    if kind_norm not in {"api_key", "pat", "oauth", "form"}:
        kind_norm = "api_key"
    method_norm = (method or "auto").strip().lower()
    if method_norm not in _METHODS:
        method_norm = "auto"
    label_norm = account_label.strip()

    bind_target_norm = (bind_target or "").strip()
    if bind_target_norm and not _BIND_TARGET_RE.match(bind_target_norm):
        return _json(
            {
                "ok": False,
                "status": "invalid_bind_target",
                "message": (
                    f"bind_target={bind_target_norm!r} is not valid. Use "
                    "'mcp_server:<id>' or 'native_tool:<name>' where <id>/<name> "
                    "is 1-64 chars matching [A-Za-z0-9_-]."
                ),
            }
        )

    repo = get_credential_vault_repo()
    coordinator = get_auth_prompt_coordinator()
    settings = config_mod.get_settings()
    public_url = (getattr(settings, "nymeria_public_url", None) or "").strip()
    # Where this turn is SHOWN decides what may be sent: a turn typed in a
    # group (`/quick`, `@thread`) runs on another thread but streams back there.
    origin = resolve_origin(thread_id, config, targets=turn_render_targets(thread_id))
    is_oauth_request = kind_norm == "oauth"

    capture: Optional[str] = None
    if not is_oauth_request:
        if method_norm == "link" and not public_url:
            return _json(
                {
                    "ok": False,
                    "status": "missing_public_url",
                    "credential_id": None,
                    "message": (
                        "method=\"link\" needs NYMERIA_PUBLIC_URL, which is not "
                        "configured on this server, so no setup link can be built. "
                        "Call again with method=\"command\" (or leave it \"auto\"): "
                        "the user then sends a slash command in chat. An admin can "
                        "enable links with `/env set NYMERIA_PUBLIC_URL <public https url>`."
                    ),
                }
            )
        capture = "link" if method_norm == "link" or (method_norm == "auto" and public_url) else "command"

    existing = _reusable_request(
        coordinator,
        repo,
        user_id=user_id,
        thread_id=thread_id,
        provider=provider_norm,
        account_label=label_norm,
        oauth=is_oauth_request,
        kind=kind_norm,
    )
    prompt_id = existing.prompt_id if existing is not None else new_prompt_id()
    label_display = display_name.strip()[:_MAX_DISPLAY_NAME_CHARS] or provider_norm

    oauth_result: Optional[OAuthStartResult] = None
    oauth_display_name = label_display
    if is_oauth_request:
        start_outcome = await start_oauth_flow(
            provider_id=provider_norm,
            flow_override=flow or None,
            use_localhost=use_localhost,
            prompt_id=prompt_id,
            public_url=public_url or None,
            api_port=browser_api_port(settings),
        )
        if isinstance(start_outcome, OAuthStartError):
            # Nothing was opened or changed: report to the agent and stop.
            return _json(
                {
                    "ok": False,
                    "status": start_outcome.status,
                    "credential_id": None,
                    "message": start_outcome.message,
                }
            )
        oauth_result = start_outcome
        oauth_display_name = oauth_result.event_extras.get("display_name") or label_display

    pending_fields = (
        []
        if is_oauth_request
        else (_safe_fields(fields) if fields else _generic_fields(label_display))
    )
    safe_description = (description or "").strip()[:_MAX_DESCRIPTION_CHARS]
    safe_instructions = (instructions or "").strip()[:_MAX_INSTRUCTIONS_CHARS]
    shown_name = oauth_display_name if is_oauth_request else label_display
    cred_name = f"{shown_name} ({label_norm})" if label_norm else shown_name

    if existing is not None:
        credential_id = existing.credential_id
    else:
        record = repo.create_credential(
            owner_type="user",
            owner_user_id=user_id,
            name=cred_name,
            provider=provider_norm,
            kind="oauth_token" if is_oauth_request else kind_norm,
            account_label=label_norm or None,
            status="pending_setup",
            metadata={
                "setup_session": True,
                "prompt_id": prompt_id,
                "mode": kind_norm,
                "required_fields": [f["name"] for f in pending_fields],
                "source": "request_credential",
                **(
                    {"oauth_pending": True, "provider_id": oauth_result.event_extras.get("provider_id")}
                    if oauth_result is not None
                    else {}
                ),
            },
            created_by_user_id=user_id,
        )
        credential_id = record.id

    request_expires_at, request_expires_iso = prompt_expires_at(lifetime)
    link_expires_at, link_expires_iso = prompt_expires_at(LINK_TTL_SECONDS)
    # A link is issued only where it will be shown to one person: never for a
    # shared chat, and never when the user is being asked to use the command.
    prompt_token = (
        new_prompt_token()
        if capture == "link" and public_url and not origin.shared_space
        else None
    )
    connect_url = connect_url_for(public_url, prompt_id, prompt_token) if prompt_token else None

    existing_accounts = _existing_accounts_for(repo, user_id, provider_norm)
    event_payload: dict[str, Any] = {
        "prompt_id": prompt_id,
        "credential_id": credential_id,
        "provider": provider_norm,
        "display_name": shown_name,
        "description": safe_description,
        "instructions": safe_instructions,
        "account_label": label_norm,
        "existing_accounts": existing_accounts,
        # How long the link or sign-in step is good for; the request itself
        # stays open until ``expires_at``.
        "timeout_seconds": LINK_TTL_SECONDS,
        "expires_at": request_expires_iso,
        "link_expires_at": link_expires_iso,
        "announce_id": new_announce_id(),
        "shared_space": origin.shared_space,
        "resume": bool(resume),
    }
    # A shared chat gets the request and nothing that completes it. The
    # sign-in leg built above only proved the provider is configured; it is
    # dropped here (no address or code published, no state kept, no poller)
    # and a fresh one starts when the asker sends `/auth show` privately.
    live_oauth = oauth_result if oauth_result is not None and not origin.shared_space else None
    if oauth_result is not None:
        event_payload.update(
            {
                key: value
                for key, value in oauth_result.event_extras.items()
                if live_oauth is not None or key not in SIGN_IN_STEP_KEYS
            }
        )
    else:
        event_payload.update(
            {
                "mode": kind_norm,
                "fields": pending_fields,
                "capture": capture,
                "connect_url": connect_url,
                "connect_url_required": False,
                "connect_url_error": None,
            }
        )

    metadata = dict(event_payload)
    if live_oauth is not None:
        metadata["_oauth_state"] = live_oauth.prompt_state
    if bind_target_norm:
        metadata["_bind_target"] = bind_target_norm
    metadata["_resume"] = bool(resume)
    # Remembered so `/auth show` can start a fresh sign-in leg the same way.
    metadata["_use_localhost"] = bool(use_localhost)

    if existing is None:
        coordinator.register(
            prompt_id=prompt_id,
            credential_id=credential_id,
            user_id=user_id,
            thread_id=thread_id,
            provider=provider_norm,
            metadata=metadata,
            token_hash=hash_prompt_token(prompt_token) if prompt_token else None,
            token_expires_at=link_expires_at,
            token_expires_at_iso=link_expires_iso,
            expires_at=request_expires_at,
        )
    else:
        # Re-announce: same request, same vault row and code, a new way in.
        # Whatever leg was in flight (a device-code poller, the old link) is
        # replaced by the one built above.
        cancel_poll_task(prompt_id)
        # A second call that names no bind target keeps the first one's:
        # re-announcing must not quietly drop what the credential was for.
        kept_target = (existing.metadata or {}).get("_bind_target")
        if kept_target and "_bind_target" not in metadata:
            metadata["_bind_target"] = kept_target
        existing.metadata = metadata
        existing.token_hash = hash_prompt_token(prompt_token) if prompt_token else None
        existing.token_expires_at = link_expires_at
        existing.token_expires_at_iso = link_expires_iso
        existing.expires_at = request_expires_at
        existing.expires_at_iso = request_expires_iso
        coordinator.persist(prompt_id)
    prompt = coordinator.get(prompt_id)
    if prompt is None:
        return _json(
            {"ok": False, "status": "error", "message": "The credential request could not be opened."}
        )

    # The command line is part of the request's public face: surfaces show it
    # verbatim, already spelled for the chat the request came from.
    paste_back = live_oauth is not None and is_paste_back(live_oauth.prompt_state)
    by_command = command_line(prompt, origin.command_prefix)
    event_payload["request_code"] = prompt.request_code
    # Not for a shared chat: the line is an invitation to type the value
    # where it stands, and `/auth` withholds it from a shared listing too.
    if (not is_oauth_request or paste_back) and not origin.shared_space:
        event_payload["command_line"] = by_command
    if paste_back:
        event_payload["instructions"] = (
            (safe_instructions + "\n\n" if safe_instructions else "")
            + "After you approve, your browser goes to a localhost address. If "
            "that page does not load, copy its full address and send: "
            + by_command
        )[:_MAX_INSTRUCTIONS_CHARS]
    if origin.shared_space:
        # The one payload reaches every client, the asker's private ones
        # included (a desktop panel with nothing to click): say where the
        # step went.
        event_payload["instructions"] = (
            (safe_instructions + "\n\n" if safe_instructions else "")
            + "This request came from a shared chat, so no link or sign-in step "
            "is shown with it. In a private Nymeria chat or client, send: "
            + show_line(prompt, origin.command_prefix)
        )[:_MAX_INSTRUCTIONS_CHARS]
    prompt.metadata.update(
        {k: event_payload[k] for k in ("request_code", "command_line", "instructions") if k in event_payload}
    )
    coordinator.persist(prompt_id)

    publish_autonomous_event(
        event_type="auth_prompt",
        thread_id=thread_id,
        user_id=user_id,
        task_id="",
        data=event_payload,
    )
    try:
        await adispatch_custom_event("auth_prompt", event_payload, config=config)
    except RuntimeError:
        logger.debug("request_credential custom event skipped outside a parent run")

    # Spawn the device-code poller AFTER publishing the event (so the user
    # sees the code before the first poll attempt). The Task handle lives in a
    # module-level registry, not on prompt.metadata: an asyncio.Task is not
    # JSON serialisable and metadata is persisted.
    poll_kwargs = live_oauth.device_poll if live_oauth is not None else None
    if poll_kwargs is not None:
        poll_task = asyncio.create_task(
            poll_device_token(
                prompt_id=poll_kwargs["prompt_id"],
                descriptor=poll_kwargs["descriptor"],
                client_id=poll_kwargs["client_id"],
                client_secret=poll_kwargs["client_secret"] or None,
                device_code=poll_kwargs["device_code"],
                interval=poll_kwargs["interval"],
                expires_in=poll_kwargs["expires_in"],
            ),
            name=f"oauth-device-poll-{prompt_id}",
        )
        register_poll_task(prompt_id, poll_task)

    delivery = describe_delivery(origin)
    logger.info(
        "request_credential opened prompt=%s provider=%s user=%s lifetime=%ds mode=%s "
        "capture=%s origin=%s reused=%s",
        prompt_id,
        provider_norm,
        user_id,
        lifetime,
        event_payload.get("mode") or kind_norm,
        capture or "-",
        delivery["origin"],
        existing is not None,
    )

    result: dict[str, Any] = {
        "ok": True,
        "status": "dispatched",
        "credential_id": credential_id,
        "prompt_id": prompt_id,
        "request_code": prompt.request_code,
        "provider": provider_norm,
        "method": "oauth" if is_oauth_request else capture,
        "expires_at": request_expires_iso,
        "timeout_seconds": lifetime,
        "resume": bool(resume),
        "reused": existing is not None,
        "delivery": delivery,
        "message": _agent_message(
            prompt=prompt,
            origin=origin,
            delivery=delivery,
            capture=capture,
            can_link=bool(public_url),
            resume=bool(resume),
            reused=existing is not None,
        ),
    }
    if "command_line" in event_payload:
        result["command_line"] = by_command
    return _json(result)


REQUEST_CREDENTIAL_TOOLS = [request_credential]


__all__ = ["request_credential", "REQUEST_CREDENTIAL_TOOLS", "_apply_bind_target"]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="request_credential", tools=tuple(REQUEST_CREDENTIAL_TOOLS)))
