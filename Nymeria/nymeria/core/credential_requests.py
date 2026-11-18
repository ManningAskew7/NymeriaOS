"""What a credential request DOES: where it is announced, how the human can
fulfil it from any surface, and what happens when it closes.

``auth_prompt_coordinator`` holds the state (the open requests, in memory and
on disk); this module holds the behaviour, shared by the three doors a
request is reached through:

- the ``request_credential`` tool (opens or re-announces a request);
- the HTTP endpoints (desktop panel, hosted form, OAuth callback);
- the ``/auth`` command family (list, show, set, test, deny), which is how a
  human on a surface with no panel and no reachable link finishes one.

Three rules shape everything here:

1. The agent never holds a capability or a secret. The tool result carries
   the request code and the literal command line to relay, never a link
   token; ``/auth set`` is a slash command, so the value reaches the command
   dispatcher and the vault without a model turn ever running.
2. A link, a sign-in URL or a device code is never produced for a shared
   space. Whoever opens it first would be planting their own credential in
   the asker's account.
3. The tool tells the agent what it knows about delivery and nothing more:
   no surface acknowledges an ``auth_prompt``, so "rendered" is a statement
   about which surfaces have a renderer, never a receipt.
"""

from __future__ import annotations

import logging
import re
import secrets as _secrets
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

from .auth_prompt_coordinator import (
    LINK_TTL_SECONDS,
    PendingPrompt,
    get_auth_prompt_coordinator,
    hash_prompt_token,
    new_prompt_token,
    prompt_expires_at,
)
from .event_bus import publish_autonomous_event
from .thread_classification import classify_platform, is_shared_channel
from .turn_render import RenderTarget, render_target

logger = logging.getLogger(__name__)

# Surfaces whose bot renders an ``auth_prompt`` into the chat when a human
# message started the turn.
CHAT_PLATFORMS = frozenset({"telegram", "discord", "slack", "whatsapp", "teams"})
# The subset that also listens on the autonomous event bus, so a request from
# a turn nobody started (a TODO, a trigger) still reaches the thread's chat.
BUS_PLATFORMS = frozenset({"telegram", "discord"})

REDRIVE_SOURCE = "credential_request"
_EMAIL_SHAPE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,189}$")
# Outcomes that wake nobody: the request ran out unanswered.
# The parts of an OAuth announcement that let whoever reads them sign in on
# the request's behalf. Withheld from anything bound for a shared chat.
SIGN_IN_STEP_KEYS = frozenset(
    {
        "auth_url",
        "user_code",
        "verification_uri",
        "verification_uri_complete",
        "expires_in",
        "interval",
    }
)

# The human said no: the Cancel button, `/auth deny`, or refusing consent at
# the provider. Closing a panel is NOT in here (that is "not now": the
# request stays open).
_DECLINED_STATUSES = frozenset({"cancelled", "denied"})
# The only outcomes the requesting thread is woken for. Everything else (an
# expiry, an internal failure) closes quietly: a model turn costs money, and
# the user asked for it only when there is a result or a refusal to act on.
_WAKE_STATUSES = frozenset({"active"}) | _DECLINED_STATUSES
# Reasons on `auth_prompt_cancelled` that end one fulfilment step and leave
# the request open.
LEG_ENDED_REASONS = frozenset({"link_expired", "sign_in_failed"})


class CredentialRequestError(Exception):
    """A refusal a door renders in its own shape (HTTP detail, command error).

    ``message`` never contains a submitted value."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "invalid") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


# ---------------------------------------------------------------------------
# Where the request came from, and what that lets us say about delivery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestOrigin:
    """What the opening turn tells us about the human's surface.

    ``platform`` is a chat platform id, ``twitch``, or ``desktop`` for every
    thread with no chat route: the desktop app, the CLI, mobile, the REST API
    and MCP clients all look the same from inside a turn.
    """

    platform: str
    interactive: bool
    shared_space: bool

    @property
    def command_prefix(self) -> str:
        # Slack's client swallows a leading slash; its bot accepts "!".
        return "!" if self.platform == "slack" else "/"


def _bound_chats(thread_id: str) -> list[tuple[str, str]]:
    """Every chat a thread is bound to, as ``(provider, chat_id)``."""
    try:
        from .agent import get_current_agent

        agent = get_current_agent()
        repo = getattr(agent, "chat_bindings_repo", None)
        if repo is None:
            return []
        return [
            (str(binding.provider), str(binding.platform_chat_id))
            for binding in repo.list_thread_bindings(thread_id)
            if str(binding.provider) in CHAT_PLATFORMS
        ]
    except Exception:  # noqa: BLE001 - an unreadable binding store degrades to "no chat route"
        logger.debug("could not resolve chat bindings for %s", thread_id, exc_info=True)
    return []


# Platforms whose native thread ids end in the chat's own id, so the chat a
# message came from can be checked against the thread the bot named for it.
_THREAD_ID_NAMES_CHAT = frozenset({"telegram", "discord"})


def _thread_surface(thread_id: str) -> tuple[str, bool]:
    """``(platform, shared)`` for the chats a thread itself is shown in: its
    own platform chat and every chat bound to it, else ``desktop``."""
    platform = classify_platform(thread_id)
    shared = is_shared_channel(thread_id)
    native = platform in CHAT_PLATFORMS or platform == "twitch"
    bound = _bound_chats(thread_id)
    # Telegram chat ids say what they are (groups are negative). No other
    # platform's do, so any other bound chat is treated as shared:
    # withholding a link from a private chat costs the user one `/auth show`,
    # posting one into a channel cannot be undone. This holds for a platform's
    # own one-to-one thread too: a channel bound to it shows what it shows.
    shared = shared or any(
        provider != "telegram" or chat_id.startswith("-") for provider, chat_id in bound
    )
    if not native:
        platform = bound[0][0] if bound else "desktop"
    return platform, shared


def _target_surface(target: RenderTarget) -> Optional[tuple[str, bool]]:
    """``(platform, shared)`` for one place a turn is shown, None when the
    target names nothing."""
    thread = _thread_surface(target.thread_id) if target.thread_id else None
    if not target.platform:
        # No chat message behind it (an app or API client, a relay that
        # passes no origin): the thread it was sent to decides.
        return thread
    thread_platform, thread_shared = thread or ("desktop", False)
    if target.platform == "twitch":
        return "twitch", True
    if target.platform not in CHAT_PLATFORMS:
        # A platform this code does not know cannot be shown to be private.
        return thread_platform, True
    if target.platform == "telegram" and target.chat_id:
        # Telegram chat ids say what they are: groups are negative.
        return "telegram", thread_shared or target.chat_id.startswith("-")
    # No other chat id says whether the chat is one-to-one (and some doors
    # pass none), so the chat is private only when the thread the bot named
    # for it is that platform's own one-to-one thread and, where ids allow
    # the check, that very chat.
    private = (
        thread_platform == target.platform
        and not thread_shared
        and (
            not target.chat_id
            or target.platform not in _THREAD_ID_NAMES_CHAT
            or target.thread_id.endswith("_" + target.chat_id)
        )
    )
    return target.platform, not private


def resolve_origin(
    thread_id: str, config: Any = None, *, targets: Sequence[RenderTarget] = ()
) -> RequestOrigin:
    """Where a turn on ``thread_id`` is shown, and whether others can read it.

    ``targets`` are the places the turn's output goes besides the thread's
    own chat (``turn_render_targets`` for a running turn). "Shared" is
    decided by where output is RENDERED: one shared place makes the turn
    shared, whatever the thread it runs on looks like.
    """
    configurable = config.get("configurable") if isinstance(config, dict) else None
    configurable = configurable if isinstance(configurable, dict) else {}
    interactive = not bool(configurable.get("hook_is_autonomous"))
    thread_id = thread_id or ""
    platform, shared = _thread_surface(thread_id)
    named = False
    for target in targets:
        surface = _target_surface(target)
        if surface is None:
            continue
        shared = shared or surface[1]
        if (
            not named
            and surface[0] != "desktop"
            and (target.thread_id != thread_id or platform == "desktop")
        ):
            # The turn runs here but is shown there (`/quick`, `@thread`, a
            # chat that has another thread selected): that chat's bot is the
            # one that renders it.
            platform, named = surface[0], True
    return RequestOrigin(platform=platform, interactive=interactive, shared_space=shared)


def is_shared_surface(thread_id: Optional[str], *, platform_origin: Any = None) -> bool:
    """Would text typed into this thread's chat, by the chat message
    ``platform_origin`` when a bot relayed one, be seen by other people?"""
    if not thread_id:
        return False
    return resolve_origin(
        thread_id, targets=(render_target(thread_id, platform_origin),)
    ).shared_space


def command_typed_in_shared_chat(
    *, surface: Optional[str], thread_id: Optional[str], chat_private: Optional[bool]
) -> bool:
    """Was this command typed where other people can read it (and will its
    reply be shown there)?

    Decided from WHERE IT WAS TYPED, not from which thread is active: the
    desktop app, the CLI, mobile and API clients are private to their user
    whatever thread they have open. On a chat surface the bot's own verdict
    (``chat_private``) wins, since the bot knows a DM from a channel exactly.
    A chat surface that sends no verdict is private only when the thread is
    recognisably that platform's one-to-one chat; anything else (no thread,
    a thread of another kind) counts as shared.
    """
    if (surface or "") not in CHAT_PLATFORMS and surface != "twitch":
        return False
    if chat_private is not None:
        return not chat_private
    if not thread_id:
        return True
    origin = resolve_origin(thread_id)
    return origin.shared_space or origin.platform != surface


def describe_delivery(origin: RequestOrigin) -> dict[str, Any]:
    """What can honestly be said about the human seeing the request.

    ``rendered_in_chat`` is True when the surface has a renderer that posts
    into the chat, False when it is known to show nothing, None when it
    depends on which client the human happens to have open.
    """
    kind = "interactive" if origin.interactive else "autonomous"
    rendered: Optional[bool]
    if origin.platform == "twitch":
        rendered, reason = False, "Twitch chat never shows credential requests."
    elif origin.interactive and origin.platform in BUS_PLATFORMS:
        rendered, reason = True, f"The {origin.platform} bot posts it into the chat."
    elif origin.interactive and origin.platform in CHAT_PLATFORMS:
        # These bots render from their own turn's stream only.
        rendered, reason = (
            True,
            f"The {origin.platform} bot posts it into the chat when the message "
            "came from that chat (from another client only the desktop app shows it).",
        )
    elif not origin.interactive and origin.platform in BUS_PLATFORMS:
        rendered, reason = True, f"The {origin.platform} bot posts it into the thread's chat."
    elif not origin.interactive and origin.platform in CHAT_PLATFORMS:
        rendered, reason = (
            False,
            f"The {origin.platform} bot only shows requests from a turn a person started there.",
        )
    elif origin.interactive:
        rendered, reason = (
            None,
            "Only the Nymeria desktop app opens a panel; the CLI, mobile and API clients show nothing.",
        )
    else:
        rendered, reason = (
            None,
            "No person started this turn; a panel opens only if they have the desktop app open.",
        )
    if origin.shared_space and rendered:
        reason = "A notice was posted without the link, because this chat is shared."
    return {
        "origin": f"{kind}:{origin.platform}",
        "shared_space": origin.shared_space,
        "rendered_in_chat": rendered,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Ways to fulfil a request
# ---------------------------------------------------------------------------


def field_names(prompt: PendingPrompt) -> list[str]:
    fields = (prompt.metadata or {}).get("fields") or []
    return [str(f.get("name")) for f in fields if isinstance(f, dict) and f.get("name")]


def is_oauth(prompt: PendingPrompt) -> bool:
    return str((prompt.metadata or {}).get("mode") or "").startswith("oauth")


def display_name(prompt: PendingPrompt) -> str:
    return str((prompt.metadata or {}).get("display_name") or prompt.provider)


def command_line(prompt: PendingPrompt, prefix: str = "/") -> str:
    """The literal message a human sends to supply the value by command."""
    names = field_names(prompt)
    head = f"{prefix}auth set {prompt.request_code}"
    if is_oauth(prompt):
        return f"{head} <address of the page you landed on>"
    if len(names) <= 1:
        return f"{head} <value>"
    return head + " " + " ".join(f"{name}=<{name}>" for name in names)


def show_line(prompt: PendingPrompt, prefix: str = "/") -> str:
    return f"{prefix}auth show {prompt.request_code}"


def connect_url_for(public_url: Optional[str], prompt_id: str, token: str) -> Optional[str]:
    base = (public_url or "").strip().rstrip("/")
    if not base:
        return None
    # The token rides in the fragment: it never reaches the server's access
    # log, and the form copies it into an Authorization header.
    return f"{base}/connect/credentials/{prompt_id}#{token}"


def mint_link(prompt: PendingPrompt, public_url: Optional[str]) -> Optional[str]:
    """Issue a fresh hosted-form link for ``prompt``, voiding the last one.

    Returns None (and voids nothing) when there is no public URL to build
    one from."""
    if not (public_url or "").strip():
        return None
    token = new_prompt_token()
    expires_at, expires_iso = prompt_expires_at(LINK_TTL_SECONDS)
    rotated = get_auth_prompt_coordinator().rotate_token(
        prompt.prompt_id,
        token_hash=hash_prompt_token(token),
        token_expires_at=expires_at,
        token_expires_at_iso=expires_iso,
    )
    if not rotated:
        return None
    return connect_url_for(public_url, prompt.prompt_id, token)


def new_announce_id() -> str:
    return _secrets.token_urlsafe(6)


def is_paste_back(oauth_state: Any) -> bool:
    """Does this sign-in redirect to localhost, so a remote user has to
    hand the landing address back by command?"""
    if not isinstance(oauth_state, dict) or oauth_state.get("flow") != "auth_code":
        return False
    return str(oauth_state.get("redirect_uri") or "").startswith("http://localhost")


_START_ERROR_DEFAULT = (
    "The sign-in step could not be started. Ask the assistant to request the "
    "connection again."
)
_START_ERROR_COPY = {
    "missing_public_url": (
        "This sign-in needs a public address for Nymeria, which is not set up "
        "on this server. Ask the assistant to request the connection again; "
        "it can offer a way that works without one."
    ),
    "client_config_missing": (
        "This provider's sign-in is not configured on this server any more "
        "(its OAuth client settings are missing). An admin has to restore them."
    ),
    "device_code_request_failed": (
        "The provider did not issue a sign-in code just now. Try again in a minute."
    ),
}


async def restart_oauth_leg(prompt: PendingPrompt, settings: Any) -> dict[str, Any]:
    """Start a fresh sign-in leg for an open OAuth request: a new authorize
    URL (new state and PKCE pair) or a new device code and poller. Whatever
    leg was in flight stops working. Returns the step to show the user."""
    import asyncio

    from ..config.settings import browser_api_port
    from .oauth_device_flow import cancel_poll_task, poll_device_token, register_poll_task
    from .oauth_start import OAuthStartError, start_oauth_flow

    metadata = prompt.metadata
    outcome = await start_oauth_flow(
        provider_id=str(metadata.get("provider_id") or prompt.provider),
        flow_override=str(metadata.get("flow") or "") or None,
        use_localhost=bool(metadata.get("_use_localhost")),
        prompt_id=prompt.prompt_id,
        public_url=getattr(settings, "nymeria_public_url", None),
        api_port=browser_api_port(settings),
    )
    if isinstance(outcome, OAuthStartError):
        # The start error's own message is written for the assistant (it
        # talks about tool arguments); the person typing `/auth show` gets
        # what they can act on.
        logger.info(
            "credential request %s: sign-in step could not start (%s)",
            prompt.prompt_id,
            outcome.status,
        )
        raise CredentialRequestError(_START_ERROR_COPY.get(outcome.status, _START_ERROR_DEFAULT), code=outcome.status)
    cancel_poll_task(prompt.prompt_id)
    link_expires_at, link_expires_iso = prompt_expires_at(LINK_TTL_SECONDS)
    metadata.update(outcome.event_extras)
    metadata["_oauth_state"] = outcome.prompt_state
    metadata["link_expires_at"] = link_expires_iso
    metadata["announce_id"] = new_announce_id()
    prompt.token_expires_at = link_expires_at
    prompt.token_expires_at_iso = link_expires_iso
    get_auth_prompt_coordinator().persist(prompt.prompt_id)
    poll = outcome.device_poll
    if poll is not None:
        task = asyncio.create_task(
            poll_device_token(
                prompt_id=poll["prompt_id"],
                descriptor=poll["descriptor"],
                client_id=poll["client_id"],
                client_secret=poll["client_secret"] or None,
                device_code=poll["device_code"],
                interval=poll["interval"],
                expires_in=poll["expires_in"],
            ),
            name=f"oauth-device-poll-{prompt.prompt_id}",
        )
        register_poll_task(prompt.prompt_id, task)
    step = dict(outcome.event_extras)
    step["paste_back"] = is_paste_back(outcome.prompt_state)
    return step


# ---------------------------------------------------------------------------
# Supplying the value
# ---------------------------------------------------------------------------


def _unwrap(value: str) -> str:
    """Trim surrounding whitespace and one pair of the angle brackets people
    copy from the ``<value>`` placeholder. Only a single bracketed token is
    unwrapped (``<sk-abc>``): a value with brackets or spaces inside, such
    as an XML document, is the value itself. Nothing else is touched: quotes
    and backticks can be part of a secret."""
    text = value.strip()
    if len(text) >= 2 and text[0] == "<" and text[-1] == ">":
        inner = text[1:-1]
        if inner and not any(char in inner for char in "<> \t\r\n"):
            return inner
    return text


def parse_command_values(prompt: PendingPrompt, raw: str) -> dict[str, str]:
    """Turn the tail of ``/auth set <code> ...`` into the request's fields.

    One field: the whole tail is the value (so a JSON blob or a value with
    spaces survives), optionally written ``name=value``. Several fields:
    ``name=value`` pairs, split only where a KNOWN field name starts a pair,
    so values may contain spaces and equals signs. Errors never quote input.
    """
    names = field_names(prompt)
    text = (raw or "").strip()
    if not names:
        raise CredentialRequestError("This request takes no typed values.")
    if not text:
        raise CredentialRequestError("No value was given.")
    if len(names) == 1:
        name = names[0]
        value = text[len(name) + 1 :] if text.startswith(f"{name}=") else text
        value = _unwrap(value)
        if not value:
            raise CredentialRequestError("No value was given.")
        return {name: value}
    pattern = re.compile(r"(?:^|\s)(" + "|".join(re.escape(n) for n in names) + r")=")
    matches = list(pattern.finditer(text))
    expected = " ".join(f"{name}=<{name}>" for name in names)
    if not matches or text[: matches[0].start()].strip():
        raise CredentialRequestError(f"This request needs: {expected}")
    values: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        name = match.group(1)
        if name in values:
            raise CredentialRequestError(f"`{name}` was given twice. Expected: {expected}")
        values[name] = _unwrap(text[match.end() : end])
    missing = [name for name in names if not values.get(name)]
    if missing:
        raise CredentialRequestError("Missing: " + ", ".join(missing) + f". Expected: {expected}")
    return values


def _public_metadata(prompt: PendingPrompt) -> dict[str, Any]:
    """Request metadata safe to hand a provider tester: internal keys (the
    OAuth leg state among them) never reach loggers or third-party probes."""
    return {k: v for k, v in (prompt.metadata or {}).items() if not str(k).startswith("_")}


async def run_request_test(
    prompt: PendingPrompt,
    *,
    secret_fields: dict[str, str],
    account_label: Optional[str],
    settings: Any,
) -> Any:
    """Probe the submitted values against the provider. Saves nothing."""
    from .credential_tests import test_credential_fields

    metadata = _public_metadata(prompt)
    metadata["account_label"] = account_label
    return await test_credential_fields(
        provider=prompt.provider,
        kind=str(metadata.get("mode") or "api_key"),
        metadata=metadata,
        secret_fields=secret_fields,
        settings=settings,
    )


@dataclass
class SubmitOutcome:
    ok: bool
    test: Any  # CredentialTestResult
    attempts: int
    credential: Any  # CredentialRecord


async def submit_request_fields(
    prompt: PendingPrompt,
    *,
    secret_fields: dict[str, str],
    account_label: Optional[str],
    user_message: Optional[str],
    actor_user_id: str,
    repo: Any,
    settings: Any,
    via: str,
    resolved_in_thread: str = "",
) -> SubmitOutcome:
    """Save the values, test them, and close the request when the test passes.

    The one save path for the desktop panel, the hosted form and ``/auth
    set``. A failed test leaves the request open (the human retries, nobody
    is woken) with the record marked invalid. Only the owning account may
    answer, and one answer is checked at a time: a second one arriving
    meanwhile is refused instead of overwriting a value the first is about
    to report as saved.
    """
    if is_oauth(prompt):
        raise CredentialRequestError(
            "This request is a sign-in: finish it in your browser (or on the "
            "device-login page), not by submitting values.",
            status_code=409,
            code="oauth",
        )
    coordinator = get_auth_prompt_coordinator()
    current = repo.get_credential(prompt.credential_id)
    if current is None:
        raise CredentialRequestError("Credential not found", status_code=404, code="missing")
    if current.owner_user_id != actor_user_id:
        raise CredentialRequestError(
            "Credential is not owned by this user", status_code=403, code="forbidden"
        )
    with _SAVES_LOCK:
        if coordinator.get(prompt.prompt_id) is None:
            raise CredentialRequestError(
                "This request is already closed.", status_code=409, code="closed"
            )
        if prompt.prompt_id in _SAVES_IN_FLIGHT:
            raise CredentialRequestError(
                "Another answer to this request is being checked. Try again in a moment.",
                status_code=409,
                code="busy",
            )
        _SAVES_IN_FLIGHT.add(prompt.prompt_id)
    try:
        return await _save_and_test(
            prompt,
            current=current,
            secret_fields=secret_fields,
            account_label=account_label,
            user_message=user_message,
            actor_user_id=actor_user_id,
            repo=repo,
            settings=settings,
            via=via,
            resolved_in_thread=resolved_in_thread,
        )
    finally:
        with _SAVES_LOCK:
            _SAVES_IN_FLIGHT.discard(prompt.prompt_id)


# Requests with an answer being saved and tested right now.
_SAVES_IN_FLIGHT: set[str] = set()
_SAVES_LOCK = threading.Lock()


async def _save_and_test(
    prompt: PendingPrompt,
    *,
    current: Any,
    secret_fields: dict[str, str],
    account_label: Optional[str],
    user_message: Optional[str],
    actor_user_id: str,
    repo: Any,
    settings: Any,
    via: str,
    resolved_in_thread: str,
) -> SubmitOutcome:
    from . import secrets as nymeria_secrets

    coordinator = get_auth_prompt_coordinator()
    # Test first, write once: the row is touched only after the provider
    # answered and only while the request is still open. A check that raises
    # leaves nothing behind, and a decline that lands while the value is
    # being checked wins (the thread is told nothing was saved, and nothing
    # is).
    test_result = await run_request_test(
        prompt, secret_fields=secret_fields, account_label=account_label, settings=settings
    )
    if coordinator.get(prompt.prompt_id) is None:
        raise CredentialRequestError(
            "This request was closed while the value was being checked. Nothing was saved.",
            status_code=409,
            code="closed",
        )
    try:
        updated = repo.upsert_credential(
            credential_id=current.id,
            owner_type=current.owner_type,
            owner_user_id=current.owner_user_id,
            name=current.name,
            provider=current.provider,
            kind=current.kind,
            account_label=account_label if account_label is not None else current.account_label,
            metadata=current.metadata,
            scopes=current.scopes,
            allowed_targets=current.allowed_targets,
            expires_at=current.expires_at,
            status="active",
            secret_fields=secret_fields,
            actor_user_id=actor_user_id,
        )
    except (nymeria_secrets.SecretsKeyMissing, nymeria_secrets.SecretsKeyInvalid) as exc:
        raise CredentialRequestError(str(exc), status_code=503, code="secrets_key") from exc

    repo.mark_tested(
        updated.id,
        status="active" if test_result.ok else "invalid",
        actor_user_id=actor_user_id,
        details={
            "ok": test_result.ok,
            "verified": test_result.verified,
            "code": test_result.code,
            "message": test_result.message,
            **(test_result.metadata or {}),
        },
    )
    final_record = repo.get_credential(updated.id)
    if final_record is None:
        raise CredentialRequestError(
            f"Credential {updated.id} not found after save", status_code=404, code="missing"
        )

    if not test_result.ok:
        attempts = coordinator.record_attempt(prompt.prompt_id, error=test_result.message)
        return SubmitOutcome(ok=False, test=test_result, attempts=attempts, credential=final_record)

    def _announce() -> None:
        publish_autonomous_event(
            event_type="auth_prompt_resolved",
            thread_id=prompt.thread_id,
            user_id=prompt.user_id,
            task_id="",
            data=resolution_event_data(
                prompt,
                status="active",
                credential_id=final_record.id,
                via=via,
                resolved_in_thread=resolved_in_thread,
                verified=bool(test_result.verified),
            ),
        )

    # False = something else closed the request while this value was being
    # tested (the user declined it, it expired). The value is saved either
    # way; only the first resolver announces and wakes.
    coordinator.resolve(
        prompt.prompt_id,
        {
            "ok": True,
            "status": "active",
            "tested": test_result.verified,
            "test_status": "verified" if test_result.verified else "not_verified",
            "test_error": None,
            "message": test_result.message,
            "account_label": final_record.account_label,
            "credential_id": final_record.id,
            "user_message": user_message,
        },
        announce=_announce,
    )
    return SubmitOutcome(
        ok=True, test=test_result, attempts=prompt.attempts, credential=final_record
    )


def close_request(
    prompt: PendingPrompt,
    *,
    status: str,
    via: str,
    resolved_in_thread: str = "",
    last_test_error: Optional[str] = None,
    user_message: Optional[str] = None,
    message: Optional[str] = None,
) -> bool:
    """Close a request the human turned down (``cancelled``, ``denied``) and
    tell the surfaces. Returns False, having announced nothing, when the
    request was already closed."""

    def _announce() -> None:
        publish_autonomous_event(
            event_type="auth_prompt_cancelled",
            thread_id=prompt.thread_id,
            user_id=prompt.user_id,
            task_id="",
            data=resolution_event_data(
                prompt,
                reason=status,
                via=via,
                resolved_in_thread=resolved_in_thread,
                message=message,
            ),
        )

    payload: dict[str, Any] = {
        "ok": False,
        "status": status,
        "message": message,
        "user_message": user_message,
    }
    if last_test_error is not None:
        # Only when the caller has one: None here would mask the running
        # value the coordinator carries from earlier failed attempts.
        payload["last_test_error"] = last_test_error
    return get_auth_prompt_coordinator().resolve(prompt.prompt_id, payload, announce=_announce)


def paste_back_params(raw: str) -> Optional[tuple[str, str]]:
    """``(code, state)`` from a pasted OAuth redirect address, else None."""
    # An address, not a secret: quoting it in chat is common and harmless.
    text = _unwrap(raw or "").strip("\"'`")
    if "code=" not in text or "state=" not in text:
        return None
    try:
        query = parse_qs(urlsplit(text).query)
    except ValueError:
        return None
    code = (query.get("code") or [""])[0]
    state = (query.get("state") or [""])[0]
    return (code, state) if code and state else None


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def resolution_event_data(
    prompt: PendingPrompt,
    *,
    via: str,
    status: Optional[str] = None,
    reason: Optional[str] = None,
    credential_id: Optional[str] = None,
    resolved_in_thread: str = "",
    verified: Optional[bool] = None,
    message: Optional[str] = None,
    **extra: Any,
) -> dict[str, Any]:
    """Payload for ``auth_prompt_resolved`` / ``auth_prompt_cancelled``.

    Carries what a text surface needs to say one honest line: which request,
    how it ended, and whether the assistant is about to continue."""
    metadata = prompt.metadata or {}
    data: dict[str, Any] = {
        "prompt_id": prompt.prompt_id,
        "provider": prompt.provider,
        "display_name": display_name(prompt),
        "request_code": prompt.request_code,
        "via": via,
        "resolved_in_thread": resolved_in_thread,
        # True when only one fulfilment step ended (an expired link or code,
        # a failed sign-in): the request is still open and `/auth show`
        # starts another.
        "request_open": reason in LEG_ENDED_REASONS,
        # Whether the assistant is about to be woken with this outcome.
        "resume": bool(metadata.get("_resume")) and (status or reason) in _WAKE_STATUSES,
    }
    if status is not None:
        data["status"] = status
    if reason is not None:
        data["reason"] = reason
    if credential_id is not None:
        data["credential_id"] = credential_id
    if verified is not None:
        data["verified"] = verified
    if message is not None:
        data["message"] = message
    data.update(extra)
    return data


def _end_leg(prompt: PendingPrompt, *, reason: str, message: str, via: str) -> None:
    publish_autonomous_event(
        event_type="auth_prompt_cancelled",
        thread_id=prompt.thread_id,
        user_id=prompt.user_id,
        task_id="",
        data=resolution_event_data(
            prompt,
            reason=reason,
            via=via,
            message=message,
            # A request can lose several steps, so each such event names
            # itself: a surface that receives one copy twice renders it once.
            event_id=new_announce_id(),
        ),
    )


def expire_leg(prompt: PendingPrompt, message: str) -> None:
    """The fulfilment leg died (a device code ran out) but the request did
    not: tell the surfaces to drop the stale affordance and how to get a new
    one. The request stays open."""
    _end_leg(prompt, reason="link_expired", message=message, via="")


def fail_leg(prompt: PendingPrompt, message: str, *, last_error: Optional[str] = None) -> None:
    """A sign-in attempt failed (the provider refused the exchange, returned
    nothing usable, or could not be reached). Like a rejected API key, that
    is the human's to retry: the request stays open, the surfaces are told,
    and the assistant is not woken."""
    get_auth_prompt_coordinator().record_attempt(prompt.prompt_id, error=last_error or message)
    _end_leg(prompt, reason="sign_in_failed", message=message, via="oauth")


def sweep_expired_requests() -> int:
    """Close requests past their expiry and tell the surfaces. Wakes nobody."""
    from .oauth_device_flow import cancel_poll_task

    closed = get_auth_prompt_coordinator().sweep_expired()
    for prompt in closed:
        cancel_poll_task(prompt.prompt_id)
        publish_autonomous_event(
            event_type="auth_prompt_cancelled",
            thread_id=prompt.thread_id,
            user_id=prompt.user_id,
            task_id="",
            data=resolution_event_data(
                prompt,
                reason="expired",
                via="",
                message=f"The credential request for {display_name(prompt)} expired unanswered.",
            ),
        )
    return len(closed)


# ---------------------------------------------------------------------------
# Effects of a request closing
# ---------------------------------------------------------------------------


def apply_bind_target(*, credential_id: str, bind_target: str, actor_user_id: str) -> str:
    """Apply ``bind_target`` to the just-saved credential.

    Three coordinated writes, mirroring ``mcp_runtime._credential_ref_for_secret``:

    1. ``add_allowed_target``: lets the target read the secret at the vault.
    2. ``bind_credential``: the bookkeeping row the inspection tools show.
    3. ``mcp_manager.shutdown_server`` for an MCP target: env-var resolution
       runs once at spawn, so the connection must respawn to see the value.

    Returns a human-readable summary. Never raises: a bind failure is
    reported, and the credential stays saved.
    """
    try:
        target_type, _, target_id = bind_target.partition(":")
        target_type = target_type.strip()
        target_id = target_id.strip()
        if not target_type or not target_id:
            return f"bind_target={bind_target!r} invalid; skipped"

        from .credential_vault import get_credential_vault_repo

        repo = get_credential_vault_repo()
        try:
            repo.add_allowed_target(credential_id, target=bind_target, actor_user_id=actor_user_id)
        except Exception as e:  # noqa: BLE001
            logger.exception(
                "bind_target allowed_targets update failed credential=%s target=%s",
                credential_id,
                bind_target,
            )
            return f"bind failed (allowed_targets): {e}"

        try:
            repo.bind_credential(
                credential_id,
                target_type=target_type,
                target_id=target_id,
                actor_user_id=actor_user_id,
            )
        except Exception as e:  # noqa: BLE001
            logger.exception(
                "bind_target credential_bindings row failed credential=%s target=%s",
                credential_id,
                bind_target,
            )
            return f"bind failed (credential_bindings): {e}"

        if target_type == "mcp_server":
            try:
                from .mcp_manager import get_mcp_manager

                outcome = get_mcp_manager().shutdown_server(target_id)
                if outcome == "shutdown":
                    return f"bound to {bind_target}, connection restarted"
                if outcome == "skipped_in_use":
                    return (
                        f"bound to {bind_target}, but connection restart skipped "
                        "because a tool call is in flight (idle sweep will pick "
                        "it up)"
                    )
                return f"bound to {bind_target}, no live connection to restart"
            except Exception as e:  # noqa: BLE001
                logger.exception(
                    "bind_target shutdown_server failed credential=%s target=%s",
                    credential_id,
                    bind_target,
                )
                return f"bound to {bind_target}, but connection restart failed: {e}"

        return f"bound to {bind_target}"
    except Exception as e:  # noqa: BLE001
        logger.exception(
            "bind_target apply failed credential=%s target=%s", credential_id, bind_target
        )
        return f"bind failed: {e}"


def run_resolution_effects(
    prompt: PendingPrompt,
    payload: dict[str, Any],
    *,
    announce: Optional[Callable[[], None]] = None,
) -> None:
    """Everything that follows a request closing with an answer.

    Called by ``AuthPromptCoordinator.resolve`` in the resolver's own context
    (an endpoint, the OAuth callback's worker thread, a command), never from
    a future callback. The bind step is a small vault write and runs inline;
    the redrive runs a model turn, so it gets a thread of its own.
    """
    from .oauth_device_flow import cancel_poll_task

    cancel_poll_task(prompt.prompt_id)
    metadata = prompt.metadata or {}
    status = str(payload.get("status") or ("active" if payload.get("ok") else "error"))
    credential_id = str(payload.get("credential_id") or prompt.credential_id)
    bind_target = str(metadata.get("_bind_target") or "")
    bind_outcome: Optional[str] = None
    if bind_target and status == "active":
        bind_outcome = apply_bind_target(
            credential_id=credential_id,
            bind_target=bind_target,
            actor_user_id=prompt.user_id,
        )
    if announce is not None:
        # Between the bind and the wake: surfaces confirm to the human
        # before the assistant starts acting on the outcome.
        try:
            announce()
        except Exception:  # noqa: BLE001 - an unpublished event must not cost the wake
            logger.exception("credential request announce failed for prompt=%s", prompt.prompt_id)
    resume = bool(metadata.get("_resume")) and status in _WAKE_STATUSES
    logger.info(
        "credential request resolved prompt=%s provider=%s status=%s bind_target=%s "
        "bind_outcome=%s thread=%s resume=%s",
        prompt.prompt_id,
        prompt.provider,
        status,
        bind_target or "-",
        bind_outcome or "-",
        prompt.thread_id,
        resume,
    )
    if resume:
        text = build_redrive_prompt(
            prompt, payload, status=status, credential_id=credential_id, bind_outcome=bind_outcome
        )
        threading.Thread(
            target=_deliver_redrive,
            args=(prompt, text, status),
            name=f"credential-redrive-{prompt.prompt_id}",
            daemon=True,
        ).start()


def build_redrive_prompt(
    prompt: PendingPrompt,
    payload: dict[str, Any],
    *,
    status: str,
    credential_id: str,
    bind_outcome: Optional[str],
) -> str:
    """The message that wakes the requesting thread. Metadata only."""
    name = display_name(prompt)
    head = f"[Credential request {prompt.request_code} for {name}]"
    lines: list[str] = []
    if status == "active":
        if is_oauth(prompt):
            lines.append("The user signed in and the connection is saved.")
        elif payload.get("tested"):
            lines.append("The user supplied it; it is saved and the provider check passed.")
        else:
            lines.append(
                "The user supplied it and it is saved. This provider has no live check, "
                "so it is unverified until a tool uses it."
            )
        lines.append(f"credential_id: {credential_id}")
        # Reported by the provider, so only something shaped like an
        # address is passed on.
        email = str(payload.get("email") or "").strip()
        if _EMAIL_SHAPE.match(email):
            lines.append(f"Connected account: {email}")
        if bind_outcome:
            lines.append(f"Binding: {bind_outcome}")
        hook_message = str(payload.get("hook_message") or "").strip()
        if hook_message:
            lines.append(hook_message)
        lines.append("Continue the task that needed this credential.")
    elif status in _DECLINED_STATUSES:
        lines.append("The user declined this request; nothing was saved.")
        if str(payload.get("last_test_error") or "").strip():
            # The provider's own words stay out of your context: they are
            # third-party text and can echo fragments of what was typed.
            lines.append("An earlier attempt did not go through.")
        lines.append("Do not open another request for it unless they ask.")
    note = str(payload.get("user_message") or "").strip()
    if note:
        lines.append(f'Note the user left with it: "{note}"')
    return head + "\n" + "\n".join(lines)


def wake_requesting_thread(prompt: PendingPrompt, text: str, status: str) -> None:
    """Wake ``prompt.thread_id`` with the outcome (queued behind a busy turn,
    else a turn of its own)."""
    try:
        from .activity_log import ActivityType
        from .agent import get_current_agent
        from .completion_delivery import CompletionDelivery, submit_completion

        agent = get_current_agent()
        if agent is None:
            logger.info(
                "credential request %s resolved, but no agent is available to wake",
                prompt.prompt_id,
            )
            return
        name = display_name(prompt)
        fields = {
            "prompt_id": prompt.prompt_id,
            "request_code": prompt.request_code,
            "provider": prompt.provider,
            "status": status,
        }
        submit_completion(
            agent,
            CompletionDelivery(
                thread_id=prompt.thread_id,
                user_id=prompt.user_id,
                prompt_text=text,
                source=REDRIVE_SOURCE,
                source_id=prompt.prompt_id,
                source_label=f"{name} credential request",
                task_id=f"credential-request-{prompt.prompt_id}",
                label="Credential request",
                started_data=dict(fields),
                completed_data=dict(fields),
                activity_message=f"credential request for {name} closed: {status}",
                activity_metadata={"source": REDRIVE_SOURCE, **fields},
                activity_type=(
                    ActivityType.TASK_COMPLETED if status == "active" else ActivityType.TASK_FAILED
                ),
                # A thread the user stopped stays stopped: the saved
                # credential is there when they next speak.
                drop_on_abort=True,
            ),
        )
    except Exception:  # noqa: BLE001 - a failed wake must not disturb the resolver
        logger.exception("credential request redrive failed for prompt=%s", prompt.prompt_id)


# What the resolution thread calls. A module global so the suite can stand a
# recorder in for it (``tests/conftest.py`` does, for every test: a wake left
# running would land in whichever test came next).
_deliver_redrive = wake_requesting_thread


__all__ = [
    "BUS_PLATFORMS",
    "CHAT_PLATFORMS",
    "CredentialRequestError",
    "REDRIVE_SOURCE",
    "RequestOrigin",
    "SubmitOutcome",
    "apply_bind_target",
    "build_redrive_prompt",
    "close_request",
    "command_line",
    "SIGN_IN_STEP_KEYS",
    "connect_url_for",
    "describe_delivery",
    "display_name",
    "expire_leg",
    "fail_leg",
    "command_typed_in_shared_chat",
    "LEG_ENDED_REASONS",
    "field_names",
    "is_oauth",
    "is_paste_back",
    "is_shared_surface",
    "mint_link",
    "new_announce_id",
    "parse_command_values",
    "paste_back_params",
    "resolution_event_data",
    "resolve_origin",
    "restart_oauth_leg",
    "run_request_test",
    "run_resolution_effects",
    "show_line",
    "submit_request_fields",
    "sweep_expired_requests",
]
