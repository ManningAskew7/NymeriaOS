"""Shared finalize logic for OAuth flows.

Both the auth-code callback endpoint (``GET /connect/credentials/oauth/callback``)
and the device-code poller end here. Given a fresh token bundle from the
provider, this module:

1. Fetches userinfo (email, name) to derive ``account_id`` and label the
   credential.
2. Upserts the pending vault placeholder into an ``active`` ``oauth_token``
   credential, writing ``access_token``/``refresh_token`` as encrypted secret
   fields and stashing ``scopes``/``email``/``expires_at`` in metadata.
3. Fires the descriptor's optional ``post_save_hook`` (e.g. gmail MCP
   credential export).
4. Resolves the coordinator future so the prompt done-callback can run.
5. Publishes ``auth_prompt_resolved`` so clients can close the active prompt.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional


import httpx

from ..config.oauth_providers import OAuthProviderDescriptor, get_oauth_provider
from . import secrets as nymeria_secrets
from .auth_prompt_coordinator import (
    PendingPrompt,
    get_auth_prompt_coordinator,
)
from .credential_requests import fail_leg, resolution_event_data
from .credential_vault import (
    CredentialVaultRepo,
    get_credential_vault_repo,
)
from .event_bus import publish_autonomous_event
from .http_policy import HTTPPolicyRedirectLimit, HTTPPolicyViolation, httpx_request_with_policy

logger = logging.getLogger(__name__)


_USERINFO_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class OAuthFinalizeResult:
    ok: bool
    status: str  # "active" | "user_exited" | "denied" | "expired" | "error"
    credential_id: Optional[str]
    email: Optional[str]
    name: Optional[str]
    scopes: list[str]
    message: str
    hook_message: Optional[str] = None


def _fetch_userinfo(
    descriptor: OAuthProviderDescriptor,
    access_token: str,
) -> tuple[str, str, Optional[str]]:
    """Fetch ``(email, display_name, userinfo_sub)``. Falls back to placeholders.

    Microsoft Graph's ``/me`` returns ``mail``/``userPrincipalName``/``displayName``.
    Google's ``oauth2/v2/userinfo`` returns ``email``/``name``/``id``.
    """
    try:
        response = httpx.get(
            descriptor.userinfo_uri,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=_USERINFO_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            logger.debug(
                "userinfo fetch returned %s for %s",
                response.status_code,
                descriptor.provider_id,
            )
            return "unknown", "Unknown User", None
        payload = response.json()
    except Exception:
        logger.debug("userinfo fetch failed for %s", descriptor.provider_id, exc_info=True)
        return "unknown", "Unknown User", None

    if "userPrincipalName" in payload or "displayName" in payload:
        email = payload.get("mail") or payload.get("userPrincipalName") or "unknown"
        name = payload.get("displayName") or "Unknown User"
        sub = payload.get("id")
    else:
        email = payload.get("email") or "unknown"
        name = payload.get("name") or "Unknown User"
        sub = payload.get("id") or payload.get("sub")
    return email, name, sub


def _account_id(descriptor: OAuthProviderDescriptor, email: str, sub: Optional[str]) -> str:
    if descriptor.account_id_strategy == "userinfo_sub" and sub:
        return str(sub)
    if descriptor.account_id_strategy == "token_claims" and (not email or email == "unknown"):
        # No userinfo endpoint and no email claim: the subject, else one
        # account per user per server ("default"), so a reconnect replaces
        # the earlier row instead of piling up "unknown" accounts.
        return str(sub) if sub else "default"
    safe = (email or "unknown").lower().replace("@", "_at_").replace(".", "_")
    return safe or "unknown"


def _now_plus_seconds_iso(seconds: int) -> tuple[float, str]:
    seconds = max(0, int(seconds or 0))
    wall_seconds = time.time() + seconds
    iso = datetime.fromtimestamp(wall_seconds, tz=timezone.utc).isoformat(timespec="seconds")
    return wall_seconds, iso


def _matching_oauth_credentials(
    *,
    repo: CredentialVaultRepo,
    current: Any,
    account_id: str,
) -> list[Any]:
    """Find active/pending same-account OAuth rows that this reconnect replaces."""
    owner_user_id = getattr(current, "owner_user_id", None)
    if not owner_user_id:
        return []
    try:
        records = repo.list_credentials(owner_user_id=owner_user_id, include_disabled=False)
    except Exception:
        logger.debug("Failed to list credentials while checking OAuth duplicates", exc_info=True)
        return []
    matches: list[Any] = []
    for record in records:
        if record.id == current.id:
            continue
        metadata = record.metadata or {}
        if record.kind == "legacy_token_cache":
            provider_matches = record.provider == current.provider or (
                current.provider == "outlook" and record.provider == "microsoft"
            )
            legacy_account_ids = {
                str(account.get("account_id"))
                for account in metadata.get("accounts") or []
                if isinstance(account, dict) and account.get("account_id")
            }
            if provider_matches and account_id in legacy_account_ids:
                matches.append(record)
            continue
        if record.provider != current.provider or record.kind != "oauth_token":
            continue
        record_account_id = str(metadata.get("account_id") or "")
        if record_account_id == account_id:
            matches.append(record)
            continue
        if record.status == "pending_setup" and metadata.get("oauth_pending") is True:
            matches.append(record)
    return matches


def _merged_allowed_targets(current: Any, replacements: list[Any]) -> list[str]:
    """Union the reach of every row folded into the survivor.

    This is also why ``_copy_replacement_bindings`` does not need to widen: a
    replaced row's grants arrive here, so re-pointing its bindings cannot leave
    the survivor bound to a target it may not read.

    Returns the empty union as-is rather than falling back to a default. An
    empty list is now a deliberate lockout, so a truthy fallback would silently
    re-grant, on the next token refresh, a row an operator had locked.
    """
    merged: list[str] = []
    for record in [current, *replacements]:
        for target in record.allowed_targets or []:
            if target not in merged:
                merged.append(target)
    return merged


def _copy_replacement_bindings(
    *,
    repo: CredentialVaultRepo,
    replacements: list[Any],
    target_credential_id: str,
    actor_user_id: Optional[str],
) -> None:
    for replacement in replacements:
        try:
            bindings = repo.list_bindings(replacement.id)
        except Exception:
            logger.debug("Failed to list bindings for replaced credential %s", replacement.id, exc_info=True)
            continue
        for binding in bindings:
            try:
                repo.bind_credential(
                    target_credential_id,
                    target_type=str(binding.get("target_type") or ""),
                    target_id=str(binding.get("target_id") or ""),
                    binding_name=binding.get("binding_name"),
                    actor_user_id=actor_user_id,
                )
            except Exception:
                logger.debug(
                    "Failed to copy binding %s from %s to %s",
                    binding.get("id"),
                    replacement.id,
                    target_credential_id,
                    exc_info=True,
                )


def _disable_replaced_credentials(
    *,
    repo: CredentialVaultRepo,
    replacements: list[Any],
    actor_user_id: Optional[str],
) -> None:
    for replacement in replacements:
        try:
            repo.disable_credential(replacement.id, actor_user_id=actor_user_id)
        except Exception:
            logger.debug("Failed to disable replaced OAuth credential %s", replacement.id, exc_info=True)


def _fail(
    prompt: PendingPrompt,
    message: str,
    *,
    credential_id: Optional[str],
    close: bool = False,
) -> OAuthFinalizeResult:
    """Record a finalize failure and return the matching result.

    By default the SIGN-IN failed, not the request: it stays open, the
    surfaces are told, and the user retries with a fresh step (``fail_leg``).
    ``close=True`` is for a failure no retry can fix (the pending vault row
    is gone): the request closes without waking the assistant.
    """
    if close:
        fail_oauth_prompt(prompt=prompt, status="error", message=message)
    else:
        fail_leg(prompt, message)
    return OAuthFinalizeResult(
        ok=False,
        status="error",
        credential_id=credential_id,
        email=None,
        name=None,
        scopes=[],
        message=message,
    )


def finalize_oauth_credential(
    *,
    prompt: PendingPrompt,
    descriptor: OAuthProviderDescriptor,
    token_data: dict[str, Any],
    source: str = "oauth_callback",
    repo: Optional[CredentialVaultRepo] = None,
) -> OAuthFinalizeResult:
    """Promote the pending credential to ``active`` and resolve the future.

    ``token_data`` is the JSON body from a successful token-exchange (auth-code)
    or device-code poll. Required keys: ``access_token``. Optional:
    ``refresh_token``, ``expires_in``, ``scope`` (space-separated).

    ``source`` is stamped on ``metadata["source"]`` so operators can tell
    whether the token landed via the browser callback or the device-code
    poller. Use ``"oauth_device_flow"`` for the latter.
    """
    coordinator = get_auth_prompt_coordinator()
    if repo is None:
        repo = get_credential_vault_repo()

    access_token = str(token_data.get("access_token") or "")
    if not access_token:
        return _fail(
            prompt,
            "Provider returned no access_token.",
            credential_id=prompt.credential_id,
        )

    refresh_token = token_data.get("refresh_token") or ""
    expires_in = int(token_data.get("expires_in") or 3600)
    scope_field = token_data.get("scope")
    if isinstance(scope_field, str) and scope_field.strip():
        granted_scopes = scope_field.split()
    else:
        granted_scopes = list(descriptor.scopes)

    if descriptor.account_id_strategy == "token_claims" or not descriptor.userinfo_uri:
        from .mcp_oauth import identity_from_token_data

        email, name, sub = identity_from_token_data(token_data)
    else:
        email, name, sub = _fetch_userinfo(descriptor, access_token)
    account_id = _account_id(descriptor, email, sub)
    _expires_wall, expires_at_iso = _now_plus_seconds_iso(expires_in)

    current = repo.get_credential(prompt.credential_id)
    if current is None:
        return _fail(
            prompt,
            "Pending credential record vanished before completion.",
            credential_id=None,
            close=True,
        )
    if current.owner_user_id != prompt.user_id:
        # The tokens about to be stored belong to whoever signed in for
        # THIS request; they never go into a row another account owns.
        logger.error(
            "OAuth finalize refused: request %s (user=%s) points at a credential owned by %s",
            prompt.prompt_id,
            prompt.user_id,
            current.owner_user_id,
        )
        return _fail(
            prompt,
            "This request does not match its credential record.",
            credential_id=None,
            close=True,
        )

    replacements = _matching_oauth_credentials(
        repo=repo,
        current=current,
        account_id=account_id,
    )
    replacement_ids = [record.id for record in replacements]

    metadata = dict(current.metadata or {})
    oauth_state = metadata.get("_oauth_state") or {}
    client_id_from_state = oauth_state.get("client_id") if isinstance(oauth_state, dict) else None
    metadata.update(
        {
            "provider_id": descriptor.provider_id,
            "account_id": account_id,
            "email": email,
            "name": name,
            "scopes": granted_scopes,
            "expires_at": expires_at_iso,
            # Informational only. Nothing reads this back: metadata is
            # caller-writable over `POST`/`PATCH /credentials`, so every refresh
            # and exchange path resolves the endpoint from the registry instead
            # (`auth_cache_utils._resolve_provider_token_uri`). Kept because the
            # documented record shape includes it and readers may display it.
            "token_uri": descriptor.token_uri,
            "source": source,
            "userinfo_sub": sub,
        }
    )
    if replacement_ids:
        metadata["replaced_credential_ids"] = replacement_ids
    if client_id_from_state and not metadata.get("client_id"):
        # Stash the client_id at the top level so refresh paths in
        # auth_cache_utils can find it without re-reading _oauth_state
        # (which gets popped below).
        metadata["client_id"] = str(client_id_from_state)
    metadata.pop("oauth_pending", None)
    metadata.pop("oauth_state", None)
    metadata.pop("_oauth_state", None)

    secret_fields = {"access_token": access_token}
    if refresh_token:
        secret_fields["refresh_token"] = str(refresh_token)

    try:
        updated = repo.upsert_credential(
            credential_id=current.id,
            owner_type=current.owner_type,
            owner_user_id=current.owner_user_id,
            name=name if name and name != "Unknown User" else current.name,
            provider=current.provider,
            kind="oauth_token",
            account_label=email if email and email != "unknown" else current.account_label,
            metadata=metadata,
            scopes=granted_scopes,
            allowed_targets=_merged_allowed_targets(current, replacements),
            expires_at=expires_at_iso,
            status="active",
            secret_fields=secret_fields,
            actor_user_id=current.owner_user_id,
        )
    except (nymeria_secrets.SecretsKeyMissing, nymeria_secrets.SecretsKeyInvalid) as exc:
        message = (
            f"Cannot encrypt OAuth tokens: {exc}. Ask the user to configure "
            "NYMERIA_SECRETS_KEY before retrying."
        )
        logger.error("OAuth finalize failed due to vault secrets-key error: %s", exc)
        return _fail(prompt, message, credential_id=prompt.credential_id)
    except Exception as exc:  # noqa: BLE001 - safety net: report, never raise into the callback
        logger.exception("OAuth finalize crashed during upsert_credential")
        return _fail(
            prompt,
            f"Failed to store OAuth credential: {exc}",
            credential_id=prompt.credential_id,
        )

    if replacements:
        _copy_replacement_bindings(
            repo=repo,
            replacements=replacements,
            target_credential_id=updated.id,
            actor_user_id=current.owner_user_id,
        )
        _disable_replaced_credentials(
            repo=repo,
            replacements=replacements,
            actor_user_id=current.owner_user_id,
        )

    hook_message: Optional[str] = None
    if descriptor.post_save_hook is not None and current.owner_user_id:
        try:
            hook_message = descriptor.post_save_hook(current.owner_user_id, account_id)
        except Exception:
            logger.warning(
                "OAuth post_save_hook failed for provider=%s account=%s",
                descriptor.provider_id,
                account_id,
                exc_info=True,
            )
            hook_message = (
                f"Connected, but provider-specific post-save step failed for {descriptor.display_name}."
            )

    if descriptor.post_connect_hook is not None and current.owner_user_id:
        try:
            connect_message = descriptor.post_connect_hook(
                current.owner_user_id,
                account_id,
                prompt.thread_id or None,
                descriptor.provider_id,
            )
        except Exception:
            logger.warning(
                "OAuth post_connect_hook failed for provider=%s", descriptor.provider_id,
                exc_info=True,
            )
            connect_message = None
        if connect_message:
            hook_message = (
                f"{hook_message}\n{connect_message}" if hook_message else connect_message
            )

    connected_msg = (
        f"Connected {descriptor.display_name} as {email}."
        if email and email != "unknown"
        else f"Connected {descriptor.display_name}."
    )
    def _announce() -> None:
        publish_autonomous_event(
            event_type="auth_prompt_resolved",
            thread_id=prompt.thread_id,
            user_id=prompt.user_id,
            task_id="",
            data=resolution_event_data(
                prompt,
                status="active",
                credential_id=updated.id,
                via="oauth",
                # The provider issued tokens for this account: that is the check.
                verified=True,
                message=connected_msg,
                email=email,
                name=name,
            ),
        )

    closed = coordinator.resolve(
        prompt.prompt_id,
        {
            "ok": True,
            "status": "active",
            "credential_id": updated.id,
            "email": email,
            "name": name,
            "scopes": granted_scopes,
            "account_label": updated.account_label,
            "message": connected_msg,
            "hook_message": hook_message,
        },
        announce=_announce,
    )
    if not closed:
        # Declined or expired while the sign-in was finishing. The tokens
        # are saved (the user did sign in); nothing is announced or woken.
        logger.info(
            "OAuth sign-in for request %s finished after the request had closed",
            prompt.prompt_id,
        )

    return OAuthFinalizeResult(
        ok=True,
        status="active",
        credential_id=updated.id,
        email=email,
        name=name,
        scopes=granted_scopes,
        message=connected_msg,
        hook_message=hook_message,
    )


def fail_oauth_prompt(
    *,
    prompt: PendingPrompt,
    status: str,
    message: str,
    last_error: Optional[str] = None,
) -> None:
    """CLOSE a pending OAuth request without a credential.

    For the outcomes that end the request: the user refused consent at the
    provider (``status="denied"``, which the requesting thread is told), or
    a failure no retry can fix. A sign-in attempt that merely failed goes
    through ``credential_requests.fail_leg`` and leaves the request open."""
    payload: dict[str, Any] = {
        "ok": False,
        "status": status,
        "credential_id": prompt.credential_id,
        "message": message,
    }
    if last_error is not None:
        payload["last_test_error"] = last_error

    def _announce() -> None:
        publish_autonomous_event(
            event_type="auth_prompt_cancelled",
            thread_id=prompt.thread_id,
            user_id=prompt.user_id,
            task_id="",
            data=resolution_event_data(prompt, reason=status, via="oauth", message=message),
        )

    get_auth_prompt_coordinator().resolve(prompt.prompt_id, payload, announce=_announce)


_TOKEN_EXCHANGE_TIMEOUT_SECONDS = 30.0


def _policy_token_post(url: str, data: dict[str, Any]) -> Any:
    """Code exchange through the egress policy (runtime MCP descriptors)."""
    response, _chain, _decision = httpx_request_with_policy(
        "POST",
        url,
        data=data,
        headers={"Accept": "application/json"},
        timeout=_TOKEN_EXCHANGE_TIMEOUT_SECONDS,
        follow_redirects=False,
    )
    return response


def _configured_client_secret(descriptor: OAuthProviderDescriptor) -> str:
    """The provider's client secret as configuration holds it right now
    (empty for a public client, or when configuration no longer resolves)."""
    from .oauth_start import OAuthStartError, _resolve_client_config

    config = _resolve_client_config(descriptor)
    if isinstance(config, OAuthStartError):
        return ""
    return str(config.get("client_secret") or "")


@dataclass(frozen=True)
class AuthCodeCallbackResult:
    """Returned by :func:`handle_auth_code_callback`. ``title`` and ``message``
    feed the success/failure HTML page the user sees in the browser."""

    ok: bool
    title: str
    message: str
    status_code: int


async def handle_auth_code_callback(
    *,
    code: Optional[str],
    state: Optional[str],
    error: Optional[str] = None,
) -> AuthCodeCallbackResult:
    """Resolve a pending OAuth ``auth_code`` prompt from a provider redirect.

    The static callback path does not carry the prompt id; both the
    ``prompt_id`` and the verification nonce are packed into ``state``
    by :func:`oauth_start._pack_state` and unpacked here. The nonce is
    then compared against the hash stored on the prompt at start time.
    """
    from .oauth_start import unpack_state

    coordinator = get_auth_prompt_coordinator()

    if not state:
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="Missing state parameter. Start the flow again from Nymeria.",
            status_code=400,
        )

    unpacked = unpack_state(state)
    if unpacked is None:
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="State parameter was malformed. Start the flow again from Nymeria.",
            status_code=400,
        )
    prompt_id, nonce = unpacked

    prompt = coordinator.get(prompt_id)
    if prompt is None:
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=(
                "This sign-in link has already been used, or its request has "
                "closed. Ask Nymeria to request the connection again."
            ),
            status_code=400,
        )
    if prompt.link_expired:
        # The LINK ran out, not the request: nothing is resolved, so a fresh
        # link still completes it. Checked before the state compare so a
        # stale address gets the useful answer.
        return AuthCodeCallbackResult(
            ok=False,
            title="Sign-in Link Expired",
            message=(
                "This sign-in link has expired, but the request is still open. "
                f"In your chat with Nymeria, send /auth show {prompt.request_code} "
                "for a fresh link."
            ),
            status_code=400,
        )

    fresh_step = (
        f"In your chat with Nymeria, send /auth show {prompt.request_code} for a fresh link."
    )
    # Verify the OAuth ``state`` against the dedicated state-hash stashed at
    # start time (distinct from the hosted-form bearer token, because the raw
    # state ends up in the user's browser URL during the provider redirect)
    # and SPEND it: one redirect per sign-in link acts on the request, so a
    # duplicated or replayed callback can neither complete nor fail it.
    if not coordinator.take_oauth_state(prompt_id, nonce):
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=(
                "This sign-in link has already been used or was replaced by a "
                f"newer one. {fresh_step}"
            ),
            status_code=400,
        )

    still_open = f"The request is still open. {fresh_step}"

    if error == "access_denied":
        # RFC 6749 4.1.2.1: the user (or their admin) refused consent. The
        # one redirect error that is a decline; the thread is told.
        fail_oauth_prompt(
            prompt=prompt,
            status="denied",
            message="Sign-in was refused at the provider.",
            last_error=error,
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Denied",
            message="Sign-in was refused at the provider.",
            status_code=400,
        )
    if error:
        # Anything else (server_error, temporarily_unavailable, a scope the
        # provider rejects) is a failed attempt, not a decision by the user.
        fail_leg(
            prompt,
            "The provider could not complete the sign-in. " + still_open,
            last_error=str(error)[:200],
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="The provider could not complete the sign-in. " + still_open,
            status_code=400,
        )

    if not code:
        fail_leg(prompt, "The provider returned no authorization code. " + still_open)
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="No authorization code was returned. " + still_open,
            status_code=400,
        )

    oauth_state = (prompt.metadata or {}).get("_oauth_state") or {}
    descriptor = get_oauth_provider(oauth_state.get("provider_id") or prompt.provider)
    if descriptor is None:
        fail_leg(prompt, "Provider descriptor not found at callback time.")
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="Provider descriptor not found. This is a bug.",
            status_code=500,
        )

    client_id = oauth_state.get("client_id") or ""
    # The secret is never persisted with the request: after a restart the
    # rehydrated state lacks it and it is read back from configuration.
    client_secret = oauth_state.get("client_secret") or _configured_client_secret(descriptor)
    redirect_uri = oauth_state.get("redirect_uri") or ""
    code_verifier = oauth_state.get("code_verifier")
    if not client_id or not redirect_uri:
        fail_leg(prompt, "The sign-in step was incomplete. " + still_open)
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="Internal OAuth state is incomplete. " + still_open,
            status_code=500,
        )

    data = {
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if client_secret:
        data["client_secret"] = client_secret
    if code_verifier:
        data["code_verifier"] = code_verifier
    for key, value in descriptor.extra_token_params.items():
        data.setdefault(key, value)

    try:
        if descriptor.egress_policy:
            # Endpoint from a remote server's metadata (pinned at approval):
            # checked against the egress policy, DNS-pinned, no redirects.
            response = await asyncio.to_thread(
                _policy_token_post, descriptor.token_uri, data
            )
        else:
            async with httpx.AsyncClient(timeout=_TOKEN_EXCHANGE_TIMEOUT_SECONDS) as client:
                response = await client.post(descriptor.token_uri, data=data)
    except (HTTPPolicyViolation, HTTPPolicyRedirectLimit) as exc:
        fail_leg(
            prompt,
            f"{descriptor.display_name}'s token endpoint is blocked by the egress policy. "
            + still_open,
            last_error=str(exc),
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message="The token endpoint is blocked by this server's egress policy. " + still_open,
            status_code=502,
        )
    except httpx.HTTPError as exc:
        fail_leg(
            prompt,
            f"Could not reach {descriptor.display_name} to finish the sign-in. " + still_open,
            last_error=str(exc),
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=(
                f"Could not reach {descriptor.display_name} to exchange the code. " + still_open
            ),
            status_code=502,
        )

    if response.status_code != 200:
        body_text = response.text[:300] if response.text else ""
        fail_leg(
            prompt,
            f"{descriptor.display_name} rejected the sign-in "
            f"(HTTP {response.status_code}). " + still_open,
            last_error=body_text or None,
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=(
                f"{descriptor.display_name} rejected the token exchange "
                f"(HTTP {response.status_code}). " + still_open
            ),
            status_code=400,
        )

    try:
        token_data = response.json()
    except Exception:
        fail_leg(
            prompt,
            f"{descriptor.display_name} returned an unexpected response. " + still_open,
        )
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=f"{descriptor.display_name} returned an unexpected response.",
            status_code=502,
        )

    # Run the (synchronous, blocking) finalize off the event loop: it does a
    # blocking userinfo HTTP fetch plus synchronous SQLite writes, and a slow
    # provider would otherwise stall every request on this worker. Its side
    # effects are thread-safe (coordinator.resolve wakes the future via
    # call_soon_threadsafe; the event bus uses a thread-safe queue).
    result = await asyncio.to_thread(
        finalize_oauth_credential,
        prompt=prompt,
        descriptor=descriptor,
        token_data=token_data,
    )
    if not result.ok:
        return AuthCodeCallbackResult(
            ok=False,
            title="Authentication Failed",
            message=result.message,
            status_code=500,
        )

    return AuthCodeCallbackResult(
        ok=True,
        title="Authentication Successful",
        message=(
            f"You can close this tab and return to Nymeria. "
            f"Connected as {result.email}."
            if result.email and result.email != "unknown"
            else "You can close this tab and return to Nymeria."
        ),
        status_code=200,
    )


__all__ = [
    "AuthCodeCallbackResult",
    "OAuthFinalizeResult",
    "finalize_oauth_credential",
    "fail_oauth_prompt",
    "handle_auth_code_callback",
]
