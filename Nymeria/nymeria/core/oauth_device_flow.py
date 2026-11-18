"""RFC 8628 device-code polling loop for OAuth providers.

The flow:

1. ``request_credential(kind="oauth", flow="device_code", ...)`` performs the
   initial ``POST {device_authorization_uri}`` (in ``oauth_start``) to obtain
   the ``device_code``/``user_code``/``verification_uri``/``interval``/``expires_in``.
2. It then spawns :func:`poll_device_token` as an asyncio task and registers
   the task in this module's in-memory ``_POLL_TASKS`` map so cancellation can
   interrupt cleanly without storing non-JSON data on ``PendingPrompt``.
3. The poller posts to ``{token_uri}`` at the provider-suggested ``interval``.
   On any of the RFC 8628 error codes:
       - ``authorization_pending`` → keep polling.
       - ``slow_down`` → increase interval by 5s and keep polling.
       - ``access_denied`` → the user refused: the request closes as declined.
       - ``expired_token``, or the local deadline → the CODE ran out; the
         request stays open and ``/auth show`` starts a new leg.
       - anything else → the attempt failed; the request stays open.
   On success it hands off to :func:`finalize_oauth_credential`, which writes
   the vault record and resolves the request.

This module never touches the agent directly; the only public surface is the
poll task, which the start helper schedules.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Optional

import httpx

from ..config.oauth_providers import OAuthProviderDescriptor
from .auth_prompt_coordinator import get_auth_prompt_coordinator
from .credential_requests import expire_leg, fail_leg
from .oauth_callback_handler import fail_oauth_prompt, finalize_oauth_credential

logger = logging.getLogger(__name__)


_DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_DENIED_MESSAGE = "The user declined the sign-in at the provider."
_HTTP_TIMEOUT_SECONDS = 30.0
_MIN_INTERVAL_SECONDS = 1
_MAX_INTERVAL_SECONDS = 60

# In-memory registry of running poll tasks, keyed by prompt_id. The task
# itself is not JSON-serialisable so it must not live on PendingPrompt.metadata
# (anyone iterating that dict for SSE/logs would crash). The poller removes
# its own entry on exit; the start tool registers its entry after spawn.
# Reached from the event loop AND from worker threads (the sweep, the finalize
# a poller hands to a thread), hence the lock.
_POLL_TASKS: dict[str, "asyncio.Task[None]"] = {}
_POLL_TASKS_LOCK = threading.Lock()


def register_poll_task(prompt_id: str, task: "asyncio.Task[None]") -> None:
    """Track a poll task so it can be cancelled when the request resolves or
    a newer sign-in leg replaces it. A leg it replaces is cancelled here."""
    with _POLL_TASKS_LOCK:
        previous = _POLL_TASKS.get(prompt_id)
        _POLL_TASKS[prompt_id] = task
    if previous is not None and previous is not task:
        _cancel(previous)


def _cancel(task: "asyncio.Task[None]") -> None:
    """Cancel ``task`` from any thread. ``Task.cancel`` is not thread-safe,
    and a poller that just finalized is cancelled from the worker thread it
    handed the finalize to."""
    if task.done():
        return
    try:
        task.get_loop().call_soon_threadsafe(task.cancel)
    except RuntimeError:
        logger.debug("device-code poll task's loop is closed; nothing to cancel")


def cancel_poll_task(prompt_id: str) -> None:
    """Cancel and forget the poll task for ``prompt_id`` if one is running."""
    with _POLL_TASKS_LOCK:
        task = _POLL_TASKS.pop(prompt_id, None)
    if task is not None:
        _cancel(task)


def _forget_poll_task(prompt_id: str, task: Optional["asyncio.Task[None]"]) -> None:
    """Drop the registry entry only if it is still ``task``'s own: by the
    time a cancelled poller unwinds, a newer leg may be registered under the
    same request, and popping that would leave it uncancellable."""
    with _POLL_TASKS_LOCK:
        if task is not None and _POLL_TASKS.get(prompt_id) is task:
            del _POLL_TASKS[prompt_id]


async def poll_device_token(
    *,
    prompt_id: str,
    descriptor: OAuthProviderDescriptor,
    client_id: str,
    client_secret: str | None,
    device_code: str,
    interval: int,
    expires_in: int,
) -> None:
    """Poll ``descriptor.token_uri`` until success, refusal, failure or expiry.

    Finishes the request (or ends this leg) as a side effect. Logs but does
    not raise.
    """
    coordinator = get_auth_prompt_coordinator()
    this_task = asyncio.current_task()
    if coordinator.get(prompt_id) is None:
        logger.debug("device-code poll started for missing prompt=%s", prompt_id)
        return

    deadline = asyncio.get_running_loop().time() + max(1, int(expires_in or 0))
    current_interval = max(_MIN_INTERVAL_SECONDS, min(_MAX_INTERVAL_SECONDS, int(interval or 5)))

    def _still_this_leg() -> Optional[Any]:
        """The open request, if this poller is still its current leg. A leg
        that was replaced (``/auth show``) must not speak for the request:
        its code is dead to the user even while the provider still honours
        it."""
        with _POLL_TASKS_LOCK:
            current = _POLL_TASKS.get(prompt_id)
        if current is not None and current is not this_task:
            return None
        return coordinator.get(prompt_id)

    def _leg_expired() -> None:
        # The code ran out; the request did not. Surfaces drop the stale
        # code and offer a fresh one (/auth show).
        fresh = _still_this_leg()
        if fresh is not None:
            expire_leg(
                fresh,
                f"The sign-in code for {descriptor.display_name} expired "
                "before it was used. The request is still open.",
            )

    def _leg_failed(message: str, last_error: Optional[str] = None) -> None:
        fresh = _still_this_leg()
        if fresh is not None:
            fail_leg(fresh, message, last_error=last_error)

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
            while True:
                # Sleep first: RFC 8628 says "the client MUST wait at least
                # the number of seconds specified by the 'interval' parameter".
                await asyncio.sleep(current_interval)

                if asyncio.get_running_loop().time() > deadline:
                    _leg_expired()
                    return

                data = {
                    "grant_type": _DEVICE_GRANT_TYPE,
                    "client_id": client_id,
                    "device_code": device_code,
                }
                if client_secret:
                    data["client_secret"] = client_secret

                try:
                    response = await client.post(descriptor.token_uri, data=data)
                except httpx.HTTPError as exc:
                    logger.warning(
                        "device-code poll transient error for %s: %s",
                        descriptor.provider_id,
                        exc,
                    )
                    continue

                payload = _safe_json(response)
                if response.status_code == 200 and "access_token" in payload:
                    fresh = _still_this_leg()
                    if fresh is None:
                        logger.debug(
                            "device-code poll: prompt %s closed or leg replaced before finalize",
                            prompt_id,
                        )
                        return
                    # Run the synchronous, blocking finalize (userinfo HTTP +
                    # SQLite writes) off the event loop. Its side effects are
                    # thread-safe; see oauth_callback_handler for details.
                    await asyncio.to_thread(
                        finalize_oauth_credential,
                        prompt=fresh,
                        descriptor=descriptor,
                        token_data=payload,
                        source="oauth_device_flow",
                    )
                    return

                error = payload.get("error") or ""
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    current_interval = min(_MAX_INTERVAL_SECONDS, current_interval + 5)
                    continue
                if error == "expired_token":
                    # The provider noticed before the local deadline did:
                    # same event, same outcome.
                    _leg_expired()
                    return
                if error == "access_denied":
                    fresh = _still_this_leg()
                    if fresh is not None:
                        fail_oauth_prompt(
                            prompt=fresh, status="denied", message=_DENIED_MESSAGE
                        )
                    return

                # Unknown error or HTTP failure with no recognised payload.
                message = (
                    payload.get("error_description")
                    or payload.get("error")
                    or f"Provider returned HTTP {response.status_code}."
                )
                _leg_failed(
                    f"The sign-in with {descriptor.display_name} failed: {message} "
                    "The request is still open.",
                    last_error=str(message),
                )
                return
    except asyncio.CancelledError:
        # The request closed, or a newer leg replaced this one. Whoever
        # cancelled owns what happens next.
        logger.debug("device-code poll cancelled for prompt=%s", prompt_id)
        raise
    except Exception as exc:  # noqa: BLE001 - top-level safety net
        logger.exception(
            "device-code poll crashed for prompt=%s provider=%s",
            prompt_id,
            descriptor.provider_id,
        )
        _leg_failed(
            f"The sign-in with {descriptor.display_name} stopped unexpectedly. "
            "The request is still open.",
            last_error=str(exc),
        )
    finally:
        _forget_poll_task(prompt_id, this_task)


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
        if isinstance(body, dict):
            return body
    except Exception:
        logger.debug("device-code poll response was not valid JSON", exc_info=True)
    return {}


__all__ = ["poll_device_token", "register_poll_task", "cancel_poll_task"]
