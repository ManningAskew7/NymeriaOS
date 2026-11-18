"""Registry of open credential requests, in memory and on disk.

A credential request is what ``request_credential`` opens: a pending vault
row plus the state needed to let the human fill it in from wherever they are.
The request outlives the turn that opened it, the API process, and any one
link to it:

- The REQUEST lives for hours (``expires_at``, default 24 h). It is held in
  this process and mirrored to a durable JSON record
  (``data_dir/credential_requests/<prompt_id>.json``), so an API restart
  leaves it listable and fulfillable.
- A LINK is a short-lived capability onto a pending request (the hosted-form
  bearer token, an OAuth state nonce): minutes, replaceable. Only the token's
  hash is kept, here and on disk.
- The ``request_code`` is a short human-typable handle for the ``/auth``
  commands. It is NOT a capability: a command is authorized by the caller's
  resolved account owning the request.

Resolution (``resolve``) is the one exit every fulfilment path takes: the
hosted form and desktop endpoints, the OAuth callback, the device-code
poller, and ``/auth set``. It removes the request from both stores and runs
the post-resolution effects (``credential_requests.run_resolution_effects``:
bind target, thread redrive) directly, in the caller's context. The
``asyncio.Future`` each registered prompt carries is kept only as a result
carrier for callers that want to observe the outcome; nothing awaits it and
no effect depends on it, because a future's callbacks never run once the
loop that created it has closed (a request opened from a short-lived bridge
loop used to lose its bind step that way).

What is persisted is deliberately less than what is held in memory, and it
is SEALED. Anything that would act as a bearer capability at rest is dropped
(the tokened ``connect_url``, the ``auth_url`` carrying the raw OAuth state,
device codes and the provider client secret). A hosted-form link survives a
restart for the rest of its minutes because its token HASH is kept, and a
browser consent already in flight completes because the leg state (PKCE
verifier, state hash) is kept; a device code does not (no poller is resumed)
and ``/auth show`` starts a fresh one. Everything
else, including the fields that carry authority (whose request this is, which
vault row it fills, the link token hash, the bind target), is written as one
Fernet blob under the instance secrets key and read back ONLY from that blob:
the data directory is reachable by the agent's file tools, and a record
trusted in plaintext would let a planted file aim a request at any vault row
(the #346 / #385 class). The file holds the blob and its own id, nothing
else. With no secrets key nothing is written and
a request lives in memory only (a deployment without the key cannot save a
credential anyway).

Single-process: the in-memory half lives in the API process. Every reader of
a request goes through :meth:`AuthPromptCoordinator.get`, which falls back to
the durable record, so a second process would see the request but not the
other's attempt counters.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from .approval_records import ApprovalRecordStore
from .future_rendezvous import safe_set_result

logger = logging.getLogger(__name__)

DEFAULT_REQUEST_TTL_SECONDS = 24 * 3600
MIN_REQUEST_TTL_SECONDS = 600
MAX_REQUEST_TTL_SECONDS = 7 * 24 * 3600
# How long one link (form token, OAuth state) stays valid. A request can mint
# any number of them over its life; each new one voids the last.
LINK_TTL_SECONDS = 900
REQUEST_SWEEP_INTERVAL_SECONDS = 300

_PROMPT_TOKEN_BYTES = 32
# No I, L, O, 0 or 1: the code is read off one screen and typed on another.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 4

_STORE = ApprovalRecordStore("credential_requests", noun="credential request")

# Payload keys that work as a capability by themselves and so never go to
# disk: the tokened hosted-form URL, the authorize URL carrying the raw OAuth
# state, and the device-flow codes.
_NEVER_PERSISTED_KEYS = frozenset(
    {
        "connect_url",
        "auth_url",
        "user_code",
        "device_code",
        "verification_uri_complete",
    }
)
_OAUTH_STATE_KEY = "_oauth_state"


@dataclass
class PendingPrompt:
    prompt_id: str
    credential_id: str
    user_id: str
    thread_id: str
    provider: str
    # Result carrier only (see the module docstring). None for a request
    # rehydrated from disk outside a running loop.
    future: Optional[asyncio.Future] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    token_hash: Optional[str] = None
    # Wall-clock epoch seconds, so a link's expiry survives a restart.
    token_expires_at: Optional[float] = None
    token_expires_at_iso: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    # Wall-clock epoch seconds at which the REQUEST closes unanswered.
    expires_at: Optional[float] = None
    expires_at_iso: Optional[str] = None
    request_code: str = ""
    attempts: int = 0
    last_test_error: Optional[str] = None

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and time.time() > self.expires_at

    @property
    def link_expired(self) -> bool:
        return self.token_expires_at is not None and time.time() > self.token_expires_at


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


# Never written, sealed or not: the client secret is re-read from
# configuration at exchange time, and a device code is useless at rest (no
# poller is resumed after a restart; ``/auth show`` starts a new leg).
_OAUTH_STATE_NEVER_PERSISTED = frozenset({"client_secret", "device_code"})


def _seal(payload: dict[str, Any]) -> Optional[str]:
    """Encrypt a request for the durable record. None when no usable secrets
    key is configured: the request then lives in memory only."""
    try:
        from . import secrets as nymeria_secrets

        return nymeria_secrets.encrypt(json.dumps(payload, default=str))
    except Exception:  # noqa: BLE001 - key missing or invalid; degrade, never fail the request
        return None


def _unseal(blob: Any) -> Optional[dict[str, Any]]:
    if not isinstance(blob, str) or not blob:
        return None
    try:
        from . import secrets as nymeria_secrets

        payload = json.loads(nymeria_secrets.decrypt(blob))
    except Exception:  # noqa: BLE001 - rotated key, torn or planted record: not a request
        return None
    return payload if isinstance(payload, dict) else None


def _record_from_prompt(prompt: PendingPrompt) -> Optional[dict[str, Any]]:
    """The durable record for ``prompt``, or None when it cannot be sealed."""
    metadata = {
        key: value
        for key, value in (prompt.metadata or {}).items()
        if key not in _NEVER_PERSISTED_KEYS and key != _OAUTH_STATE_KEY
    }
    oauth_state = (prompt.metadata or {}).get(_OAUTH_STATE_KEY)
    if isinstance(oauth_state, dict) and oauth_state:
        metadata[_OAUTH_STATE_KEY] = {
            key: value
            for key, value in oauth_state.items()
            if key not in _OAUTH_STATE_NEVER_PERSISTED
        }
    expires_at = prompt.expires_at or (time.time() + DEFAULT_REQUEST_TTL_SECONDS)
    sealed = _seal(
        {
            "prompt_id": prompt.prompt_id,
            "credential_id": prompt.credential_id,
            "user_id": prompt.user_id,
            "thread_id": prompt.thread_id,
            "provider": prompt.provider,
            "request_code": prompt.request_code,
            "created_at": prompt.created_at,
            "expires_at": expires_at,
            "token_hash": prompt.token_hash,
            "token_expires_at": prompt.token_expires_at,
            "token_expires_at_iso": prompt.token_expires_at_iso,
            "attempts": prompt.attempts,
            "last_test_error": prompt.last_test_error,
            "metadata": metadata,
        }
    )
    if sealed is None:
        return None
    # Nothing beside the blob: an owner or expiry column in plaintext would
    # be agent-writable, and anything read from it (who sees the request in
    # their list, when it is swept) could be steered by editing the file.
    return {"record_id": prompt.prompt_id, "sealed": sealed}


def _prompt_from_record(record: dict[str, Any]) -> Optional[PendingPrompt]:
    """Rebuild a request from its durable record, trusting only the sealed
    copy. A record that does not open, or whose sealed id is not the file's
    own (a blob copied under another name), is not a request."""
    sealed = _unseal(record.get("sealed"))
    if sealed is None:
        return None
    prompt_id = str(sealed.get("prompt_id") or "")
    credential_id = str(sealed.get("credential_id") or "")
    user_id = str(sealed.get("user_id") or "")
    if not prompt_id or prompt_id != str(record.get("record_id") or ""):
        return None
    if not credential_id or not user_id:
        return None
    metadata = sealed.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    expires_at = _epoch(sealed.get("expires_at"))
    try:
        future: Optional[asyncio.Future] = asyncio.get_running_loop().create_future()
    except RuntimeError:
        future = None
    token_expires_at = sealed.get("token_expires_at")
    attempts = sealed.get("attempts")
    return PendingPrompt(
        prompt_id=prompt_id,
        credential_id=credential_id,
        user_id=user_id,
        thread_id=str(sealed.get("thread_id") or ""),
        provider=str(sealed.get("provider") or ""),
        future=future,
        metadata=metadata,
        token_hash=sealed.get("token_hash") or None,
        token_expires_at=float(token_expires_at) if isinstance(token_expires_at, (int, float)) else None,
        token_expires_at_iso=sealed.get("token_expires_at_iso") or None,
        created_at=_epoch(sealed.get("created_at")) or time.time(),
        expires_at=expires_at,
        expires_at_iso=_iso(expires_at) if expires_at is not None else None,
        request_code=str(sealed.get("request_code") or ""),
        attempts=attempts if isinstance(attempts, int) else 0,
        last_test_error=sealed.get("last_test_error") or None,
    )


class AuthPromptCoordinator:
    """Tracks open credential requests keyed by ``prompt_id``."""

    def __init__(self) -> None:
        self._items: dict[str, PendingPrompt] = {}
        # Ids closed by this process, with when to forget them. The record
        # directory is agent-writable, so a genuine record copied while its
        # request was open could be put back after the request closed: this
        # keeps such a copy from re-opening it. Memory only, so the guard
        # ends at a restart (backlog #531 carries the durable version).
        self._closed: dict[str, float] = {}
        self._lock = threading.Lock()

    @property
    def _prompts(self) -> dict[str, PendingPrompt]:
        """Read alias for the in-memory registry (kept for readability/tests)."""
        return self._items

    # Registration and persistence

    def register(
        self,
        *,
        prompt_id: str,
        credential_id: str,
        user_id: str,
        thread_id: str,
        provider: str,
        metadata: Optional[dict[str, Any]] = None,
        token_hash: Optional[str] = None,
        token_expires_at: Optional[float] = None,
        token_expires_at_iso: Optional[str] = None,
        expires_at: Optional[float] = None,
        request_code: str = "",
    ) -> asyncio.Future:
        """Open a request and return its result-carrier future. Must be called
        from within a running event loop (tools run via
        ``SafeToolNode.ainvoke``)."""
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        closes_at = expires_at if expires_at is not None else time.time() + DEFAULT_REQUEST_TTL_SECONDS
        prompt = PendingPrompt(
            prompt_id=prompt_id,
            credential_id=credential_id,
            user_id=user_id,
            thread_id=thread_id,
            provider=provider,
            future=future,
            metadata=metadata or {},
            token_hash=token_hash,
            token_expires_at=token_expires_at,
            token_expires_at_iso=token_expires_at_iso,
            expires_at=closes_at,
            expires_at_iso=_iso(closes_at),
            request_code=request_code or self._mint_code(user_id),
        )
        with self._lock:
            self._items[prompt_id] = prompt
        self.persist(prompt_id)
        return future

    def persist(self, prompt_id: str) -> None:
        """Mirror the in-memory request to its durable record. Call after
        changing anything a restart must not lose (metadata, the link)."""
        # Written under the lock, and only while the request is still open:
        # a write racing a close would otherwise put a resolved request back
        # on disk, listable and fulfillable again until it expired.
        with self._lock:
            prompt = self._items.get(prompt_id)
            if prompt is None:
                return
            try:
                record = _record_from_prompt(prompt)
                if record is None:
                    logger.debug(
                        "credential request %s kept in memory only (no secrets key)", prompt_id
                    )
                    return
                _STORE.write(record)
            except Exception:  # noqa: BLE001 - durability is best effort; the request still works in memory
                logger.warning("could not persist credential request %s", prompt_id, exc_info=True)

    def _mint_code(self, user_id: str) -> str:
        taken = {prompt.request_code for prompt in self.list_for_user(user_id)}
        for _ in range(64):
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
            if code not in taken:
                return code
        return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH * 2))

    # Lookup

    def get(self, prompt_id: str) -> Optional[PendingPrompt]:
        """The open request, from memory or rehydrated from disk. A request
        past its expiry reads as gone (the sweep closes it out)."""
        with self._lock:
            prompt = self._items.get(prompt_id)
        if prompt is None:
            prompt = self._rehydrate(prompt_id)
        if prompt is None or prompt.expired:
            return None
        return prompt

    def _rehydrate(self, prompt_id: str) -> Optional[PendingPrompt]:
        if not prompt_id or _STORE.canonical_id(prompt_id) != prompt_id:
            return None
        # Read and adopt under the lock: a close that lands between the read
        # and the insert would otherwise leave a resolved request back in
        # memory, resolvable a second time.
        with self._lock:
            held = self._items.get(prompt_id)
            if held is not None:
                return held
            prompt = self._load_open_locked(prompt_id)
            if prompt is None:
                return None
            self._items[prompt_id] = prompt
            return prompt

    def _load_open_locked(self, prompt_id: str) -> Optional[PendingPrompt]:
        """The request a durable record describes, unless this process has
        already closed it (then the record is a put-back copy and is
        removed). Caller holds the lock."""
        if prompt_id in self._closed:
            _STORE.delete(prompt_id)
            return None
        record = _STORE.load(prompt_id)
        return _prompt_from_record(record) if record is not None else None

    def list_for_user(self, user_id: str) -> list[PendingPrompt]:
        """Every open request ``user_id`` owns, oldest first, including ones
        that exist only on disk (opened before the last restart)."""
        # Every record is opened and judged by its sealed owner; there is no
        # plaintext owner column to filter on (see ``_record_from_prompt``).
        # Open requests number a handful per instance.
        try:
            durable_ids = [str(record.get("record_id") or "") for record in _STORE.list()]
        except Exception:  # noqa: BLE001 - an unreadable store must not hide in-memory requests
            logger.warning("could not list durable credential requests", exc_info=True)
            durable_ids = []
        for prompt_id in durable_ids:
            self.get(prompt_id)
        with self._lock:
            owned = [prompt for prompt in self._items.values() if prompt.user_id == user_id]
        return sorted((p for p in owned if not p.expired), key=lambda p: p.created_at)

    def find_by_code(self, user_id: str, code: str) -> Optional[PendingPrompt]:
        wanted = (code or "").strip().upper()
        if not wanted:
            return None
        for prompt in self.list_for_user(user_id):
            if prompt.request_code.upper() == wanted:
                return prompt
        return None

    def get_for_user_thread(self, *, user_id: str, thread_id: str) -> Optional[PendingPrompt]:
        """Return the oldest open request for ``user_id``/``thread_id``."""
        matches = [p for p in self.list_for_user(user_id) if p.thread_id == thread_id]
        return matches[0] if matches else None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._items)

    def snapshot(self) -> list[PendingPrompt]:
        """Every request held in memory, insertion order."""
        with self._lock:
            return list(self._items.values())

    # Links

    def verify_prompt_token(self, prompt_id: str, raw_token: str) -> Optional[PendingPrompt]:
        """Resolve a hosted-form token to its open request."""
        if not raw_token:
            return None
        prompt = self.get(prompt_id)
        if prompt is None or not prompt.token_hash or prompt.link_expired:
            return None
        if not hmac.compare_digest(hash_prompt_token(raw_token), prompt.token_hash):
            return None
        return prompt

    def take_oauth_state(self, prompt_id: str, raw_nonce: str) -> bool:
        """Check an OAuth ``state`` nonce against the request's current
        sign-in leg and spend it. One callback per leg gets True: a replayed
        or duplicated redirect, or one from a leg ``/auth show`` replaced,
        gets False and can neither complete nor fail the request."""
        prompt = self.get(prompt_id)
        if prompt is None or not raw_nonce:
            return False
        with self._lock:
            state = (prompt.metadata or {}).get(_OAUTH_STATE_KEY)
            if not isinstance(state, dict):
                return False
            expected = state.get("state_token_hash")
            if not expected or not hmac.compare_digest(hash_prompt_token(raw_nonce), str(expected)):
                return False
            state["state_token_hash"] = None
        self.persist(prompt_id)
        return True

    def rotate_token(
        self,
        prompt_id: str,
        *,
        token_hash: Optional[str],
        token_expires_at: Optional[float],
        token_expires_at_iso: Optional[str],
    ) -> bool:
        """Replace the request's link token (voiding the previous link)."""
        prompt = self.get(prompt_id)
        if prompt is None:
            return False
        prompt.token_hash = token_hash
        prompt.token_expires_at = token_expires_at
        prompt.token_expires_at_iso = token_expires_at_iso
        self.persist(prompt_id)
        return True

    def record_attempt(self, prompt_id: str, *, error: Optional[str]) -> int:
        """Bump the attempt counter (call after a failed test)."""
        prompt = self.get(prompt_id)
        if prompt is None:
            return 0
        with self._lock:
            prompt.attempts += 1
            prompt.last_test_error = error
            attempts = prompt.attempts
        self.persist(prompt_id)
        return attempts

    # Closing a request

    def _close(self, prompt_id: str) -> Optional[PendingPrompt]:
        """Remove the request from memory and disk; the caller owns what
        happens next. Closes an expired request too (``get`` hides those)."""
        # One lock across memory and disk: whichever resolver gets here first
        # takes the request, and every other one finds nothing.
        with self._lock:
            prompt = self._items.pop(prompt_id, None)
            if prompt is None and prompt_id and _STORE.canonical_id(prompt_id) == prompt_id:
                prompt = self._load_open_locked(prompt_id)
            if prompt is not None:
                _STORE.delete(prompt_id)
                now = time.time()
                self._closed = {k: v for k, v in self._closed.items() if v > now}
                # For as long as any copy of its record could still open:
                # a re-announce can shorten the request's own expiry, so
                # that is not the bound.
                self._closed[prompt_id] = now + MAX_REQUEST_TTL_SECONDS
            return prompt

    def discard(self, prompt_id: str) -> None:
        """Drop a request without resolving it or running any effect."""
        self._close(prompt_id)

    def resolve(
        self,
        prompt_id: str,
        result: dict[str, Any],
        *,
        announce: Optional[Callable[[], None]] = None,
    ) -> bool:
        """Close the request with ``result`` and run its effects. Returns
        False if there is nothing to close (already resolved, expired and
        swept, or never registered), and then nothing runs.

        ``announce`` publishes the outcome to the surfaces. It runs only for
        the resolver that actually closed the request, after the bind step
        and BEFORE the requesting thread is woken, so the human sees the
        confirmation ahead of anything the assistant does with it."""
        prompt = self._close(prompt_id)
        if prompt is None:
            return False
        # Running totals first, so the caller's payload can override them.
        payload = {
            "attempts": prompt.attempts,
            "last_test_error": prompt.last_test_error,
            **result,
        }
        _wake(prompt.future, payload)
        try:
            from .credential_requests import run_resolution_effects

            run_resolution_effects(prompt, payload, announce=announce)
        except Exception:  # noqa: BLE001 - the resolving endpoint must still answer
            logger.exception("credential request effects failed for prompt=%s", prompt_id)
        return True

    def sweep_expired(self) -> list[PendingPrompt]:
        """Close every request past its expiry, in memory or on disk, and
        return them so the caller can tell the surfaces. No effects run: an
        unanswered request wakes nobody."""
        now = time.time()
        with self._lock:
            expired_ids = {
                prompt_id
                for prompt_id, prompt in self._items.items()
                if prompt.expires_at is not None and now > prompt.expires_at
            }
        # Disk-only requests (opened before the last restart) are judged by
        # their sealed expiry, not by anything beside it. A record that does
        # not open (torn or planted file, or a secrets key that is missing
        # or wrong on THIS boot) is removed only once it is older than any
        # request can live: deleting sooner would throw away every open
        # request over one boot with a misconfigured key.
        try:
            for record in _STORE.list():
                record_id = str(record.get("record_id") or "")
                with self._lock:
                    if record_id in self._items:
                        continue
                disk_prompt = _prompt_from_record(record)
                if disk_prompt is None:
                    if _record_age(record_id, now) > MAX_REQUEST_TTL_SECONDS:
                        _STORE.delete(record_id)
                elif disk_prompt.expires_at is not None and now > disk_prompt.expires_at:
                    expired_ids.add(record_id)
        except Exception:  # noqa: BLE001
            logger.warning("could not scan durable credential requests", exc_info=True)
        closed: list[PendingPrompt] = []
        for prompt_id in sorted(pid for pid in expired_ids if pid):
            prompt = self._close(prompt_id)
            if prompt is None:
                continue
            logger.info(
                "credential request %s (provider=%s, user=%s) expired unanswered",
                prompt.prompt_id,
                prompt.provider,
                prompt.user_id,
            )
            _wake(
                prompt.future,
                {
                    "ok": False,
                    "status": "swept",
                    "attempts": prompt.attempts,
                    "last_test_error": prompt.last_test_error,
                },
            )
            closed.append(prompt)
        return closed


def _record_age(record_id: str, now: float) -> float:
    """Seconds since the durable record was last written; 0 when unknown."""
    try:
        return now - _STORE.record_path(record_id).stat().st_mtime
    except (OSError, ValueError):
        return 0.0


def _wake(future: Optional[asyncio.Future], payload: dict[str, Any]) -> None:
    """Set ``payload`` on the result carrier, on its own loop. A missing,
    finished, or loop-less future is skipped: nothing depends on it."""
    if future is None or future.done():
        return
    try:
        future.get_loop().call_soon_threadsafe(safe_set_result, future, payload)
    except RuntimeError:
        logger.debug("credential request result carrier skipped (loop closed)")


_coordinator: Optional[AuthPromptCoordinator] = None


def get_auth_prompt_coordinator() -> AuthPromptCoordinator:
    global _coordinator
    if _coordinator is None:
        _coordinator = AuthPromptCoordinator()
    return _coordinator


def new_prompt_id() -> str:
    return f"prompt_{secrets.token_urlsafe(16)}"


def new_prompt_token() -> str:
    return secrets.token_urlsafe(_PROMPT_TOKEN_BYTES)


def hash_prompt_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def prompt_expires_at(timeout_seconds: int) -> tuple[float, str]:
    """``(epoch_seconds, iso)`` for a deadline ``timeout_seconds`` from now."""
    seconds = max(1, int(timeout_seconds))
    wall_expiry = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return wall_expiry.timestamp(), wall_expiry.isoformat(timespec="seconds")


def clamp_request_ttl(value: Any) -> int:
    """Bound a caller-supplied request lifetime to the supported window."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REQUEST_TTL_SECONDS
    if seconds <= 0:
        return DEFAULT_REQUEST_TTL_SECONDS
    return max(MIN_REQUEST_TTL_SECONDS, min(MAX_REQUEST_TTL_SECONDS, seconds))


__all__ = [
    "AuthPromptCoordinator",
    "DEFAULT_REQUEST_TTL_SECONDS",
    "LINK_TTL_SECONDS",
    "MAX_REQUEST_TTL_SECONDS",
    "MIN_REQUEST_TTL_SECONDS",
    "PendingPrompt",
    "REQUEST_SWEEP_INTERVAL_SECONDS",
    "clamp_request_ttl",
    "get_auth_prompt_coordinator",
    "hash_prompt_token",
    "new_prompt_id",
    "new_prompt_token",
    "prompt_expires_at",
]
