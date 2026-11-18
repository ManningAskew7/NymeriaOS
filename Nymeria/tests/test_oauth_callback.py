"""Unit tests for the OAuth auth-code callback handler.

``handle_auth_code_callback`` is the function the static
``/connect/credentials/oauth/callback`` endpoint delegates to. Once a
provider redirects the user's browser back, this handler:

1. Verifies the ``state`` parameter against the hash stashed on the
   pending prompt (defence against CSRF / replayed callbacks).
2. Exchanges the authorization code for tokens at the provider's token
   endpoint.
3. Promotes the placeholder vault credential to ``active`` via
   ``finalize_oauth_credential``.
4. Resolves the coordinator future so the prompt done-callback can run.
5. Renders a success/failure HTML page (the caller does the rendering;
   we just return the title/message/status).

These tests stub the provider HTTP exchanges so they run offline.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from nymeria.config.oauth_providers import OAUTH_PROVIDERS
from nymeria.core.auth_prompt_coordinator import (
    get_auth_prompt_coordinator,
    hash_prompt_token,
    new_prompt_id,
    new_prompt_token,
)
from nymeria.core.oauth_callback_handler import (
    _fail,
    handle_auth_code_callback,
)
from nymeria.core.oauth_device_flow import poll_device_token
from nymeria.core.oauth_start import _pack_state


@dataclass
class _Settings:
    data_dir: Path
    api_port: int = 8000
    nymeria_public_url: str | None = "https://nymeria.example.test"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fresh coordinator + isolated vault + secret key for each test."""
    import nymeria.core.auth_prompt_coordinator as coord_mod
    coord_mod._coordinator = None

    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())

    settings = _Settings(data_dir=tmp_path)
    import nymeria.config as config_mod
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    # Seed the users table before the vault repo so the credentials FK works.
    from nymeria.core.accounts import AccountsRepo
    accounts = AccountsRepo(tmp_path / "accounts.db")
    accounts.create_user("default", "default@example.com", "Default", role="admin")
    import nymeria.core.credential_vault as vault_mod
    vault_mod._vault_repo = vault_mod.CredentialVaultRepo(tmp_path / "accounts.db")
    yield settings, vault_mod._vault_repo


async def _register_pending_prompt(
    *,
    provider: str = "google_calendar",
    prompt_id: str | None = None,
):
    """Create a pending OAuth prompt the way ``request_credential`` would,
    minus the SSE event. Returns ``(prompt, raw_nonce, packed_state)``."""
    coord = get_auth_prompt_coordinator()
    pid = prompt_id or new_prompt_id()

    from nymeria.core.credential_vault import get_credential_vault_repo

    repo = get_credential_vault_repo()
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="default",
        name="Google Calendar (pending)",
        provider=provider,
        kind="oauth_token",
        account_label=None,
        status="pending_setup",
        metadata={"setup_session": True, "prompt_id": pid, "oauth_pending": True},
        created_by_user_id="default",
    )

    coord.register(
        prompt_id=pid,
        credential_id=record.id,
        user_id="default",
        thread_id="oauth-thread",
        provider=provider,
    )

    descriptor = OAUTH_PROVIDERS[provider]
    nonce = new_prompt_token()
    state_hash = hash_prompt_token(nonce)
    state_token = _pack_state(pid, nonce)

    prompt = coord.get(pid)
    assert prompt is not None
    prompt.metadata = {
        "_oauth_state": {
            "provider_id": descriptor.provider_id,
            "flow": "auth_code",
            "redirect_uri": "https://nymeria.example.test/connect/credentials/oauth/callback",
            "client_id": "test-client-id",
            "client_secret": "test-secret",
            "token_uri": descriptor.token_uri,
            "code_verifier": "abc123",
            "scopes": list(descriptor.scopes),
            "state_token_hash": state_hash,
        }
    }
    return prompt, nonce, state_token


# ---------------------------------------------------------------------------
# State / parameter validation
# ---------------------------------------------------------------------------


def test_missing_state_returns_400(env):
    result = asyncio.run(handle_auth_code_callback(code="x", state=None))
    assert result.ok is False
    assert result.status_code == 400
    assert "state" in result.message.lower()


def test_malformed_state_returns_400(env):
    # Missing the prompt_id:nonce separator.
    result = asyncio.run(handle_auth_code_callback(code="x", state="malformed"))
    assert result.ok is False
    assert result.status_code == 400
    assert "malformed" in result.message.lower()


def test_unknown_prompt_id_returns_400(env):
    fake_state = _pack_state("nonexistent-prompt", "anynonce")
    result = asyncio.run(handle_auth_code_callback(code="x", state=fake_state))
    assert result.ok is False
    assert result.status_code == 400
    assert "expired" in result.message.lower() or "used" in result.message.lower()


def test_state_hash_mismatch_returns_400(env):
    async def run():
        prompt, _real_nonce, _packed = await _register_pending_prompt()
        forged_state = _pack_state(prompt.prompt_id, "wrong-nonce")
        return await handle_auth_code_callback(code="x", state=forged_state)

    result = asyncio.run(run())
    assert result.ok is False
    assert result.status_code == 400
    assert "already been used or was replaced" in result.message
    # The prompt must still be pending, a state-mismatched callback is
    # treated as a replay attempt and must not poison the future.
    coord = get_auth_prompt_coordinator()
    with coord._lock:
        assert any(p.user_id == "default" for p in coord._prompts.values())


def test_provider_error_param_resolves_as_denied(env):
    """If the provider redirects with ``error=access_denied`` we mark the
    pending prompt as denied so the agent gets a structured failure."""

    async def run():
        prompt, _, state = await _register_pending_prompt()
        return prompt, await handle_auth_code_callback(
            code=None, state=state, error="access_denied"
        )

    prompt, result = asyncio.run(run())
    assert result.ok is False
    assert result.status_code == 400
    assert "refused at the provider" in result.message
    # ``resolve`` removes the prompt from the coordinator dict, but the
    # ``PendingPrompt`` reference we captured still holds the future.
    assert prompt.future.done()
    payload = prompt.future.result()
    assert payload["ok"] is False
    assert payload["status"] == "denied"


def test_missing_code_fails_the_sign_in_not_the_request(env):
    """Provider didn't return ``error`` but also didn't return ``code``: the
    sign-in attempt failed. The request stays open for another attempt and
    the vault is untouched."""

    async def run():
        prompt, _, state = await _register_pending_prompt()
        return prompt, state, await handle_auth_code_callback(code=None, state=state)

    prompt, state, result = asyncio.run(run())
    assert result.ok is False
    assert result.status_code == 400
    assert f"/auth show {prompt.request_code}" in result.message
    assert not prompt.future.done()
    still_open = get_auth_prompt_coordinator().get(prompt.prompt_id)
    assert still_open is not None and still_open.attempts == 1
    _settings, repo = env
    assert repo.list_credentials(owner_user_id="default")[0].status == "pending_setup"
    # The link was spent by that redirect: replaying it does nothing more.
    replay = asyncio.run(handle_auth_code_callback(code="late-code", state=state))
    assert replay.status_code == 400
    assert get_auth_prompt_coordinator().get(prompt.prompt_id).attempts == 1


# ---------------------------------------------------------------------------
# Happy path, token exchange + vault write
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        # ``response.text`` is only read on error.
        self.text = ""

    def json(self):
        return self._payload


class _FakeAsyncClient:
    """Replace ``httpx.AsyncClient`` so token exchange + userinfo can be
    canned per request. Both auth_code callback and ``_fetch_userinfo`` go
    through this stub."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, *_args, **_kwargs):
        if "oauth2.googleapis.com/token" in url or "token" in url:
            return _FakeResponse(
                payload={
                    "access_token": "ya29.a0_test",
                    "refresh_token": "1//rt_test",
                    "expires_in": 3599,
                    "scope": " ".join(OAUTH_PROVIDERS["google_calendar"].scopes),
                    "token_type": "Bearer",
                }
            )
        return _FakeResponse(payload={})


def _stub_userinfo(monkeypatch, email: str = "user@example.com", name: str = "User One"):
    """Replace ``httpx.get`` (sync) used by ``_fetch_userinfo``."""
    import nymeria.core.oauth_callback_handler as handler_mod

    class _SyncResponse:
        status_code = 200

        def json(self):
            return {"email": email, "name": name, "id": "uid-12345"}

    def _fake_get(*_args, **_kwargs):
        return _SyncResponse()

    monkeypatch.setattr(handler_mod.httpx, "get", _fake_get)


def test_happy_path_promotes_vault_credential(env, monkeypatch):
    """Valid state + code → token exchanged → vault credential goes from
    pending_setup to active with kind=oauth_token + access/refresh secrets."""
    import nymeria.core.oauth_callback_handler as handler_mod
    monkeypatch.setattr(handler_mod.httpx, "AsyncClient", _FakeAsyncClient)
    _stub_userinfo(monkeypatch)

    async def run():
        prompt, _, state = await _register_pending_prompt()
        return prompt, await handle_auth_code_callback(code="auth-code-123", state=state)

    prompt, result = asyncio.run(run())
    assert result.ok is True
    assert result.status_code == 200
    assert "user@example.com" in result.message

    _settings, repo = env
    creds = repo.list_credentials(owner_user_id="default")
    assert len(creds) == 1
    active = creds[0]
    assert active.id == prompt.credential_id
    assert active.status == "active"
    assert active.kind == "oauth_token"
    assert active.provider == "google_calendar"
    metadata = active.metadata or {}
    assert metadata["email"] == "user@example.com"
    assert metadata["provider_id"] == "google_calendar"
    assert "expires_at" in metadata
    # The ephemeral ``_oauth_state`` blob must be cleaned up at finalize
    # time, it contains client_secret + code_verifier and shouldn't linger.
    assert "_oauth_state" not in metadata
    assert metadata.get("oauth_pending") is None
    # Secret fields are encrypted at rest; decrypt and confirm presence via
    # the owner-test accessor (no allowed_targets check on this path).
    secret_fields = repo.get_secret_fields_for_test(
        active.id, actor="default"
    )
    assert set(secret_fields) >= {"access_token", "refresh_token"}
    assert secret_fields["access_token"] == "ya29.a0_test"
    assert secret_fields["refresh_token"] == "1//rt_test"

    # The waiting future was resolved with status=active.
    payload = prompt.future.result()
    assert payload["ok"] is True
    assert payload["status"] == "active"
    assert payload["credential_id"] == active.id
    assert payload["email"] == "user@example.com"


def test_happy_path_replaces_stale_same_account_oauth_credentials(env, monkeypatch):
    """A reconnect should make the new prompt credential authoritative for
    the provider account, carry over target metadata, and disable stale rows."""
    import nymeria.core.oauth_callback_handler as handler_mod
    monkeypatch.setattr(handler_mod.httpx, "AsyncClient", _FakeAsyncClient)
    _stub_userinfo(monkeypatch)

    async def run():
        prompt, _, state = await _register_pending_prompt()
        _settings, repo = env
        stale = repo.create_credential(
            owner_type="user",
            owner_user_id="default",
            name="Old Google Calendar",
            provider="google_calendar",
            kind="oauth_token",
            account_label="user@example.com",
            status="active",
            metadata={
                "account_id": "user_at_example_com",
                "email": "user@example.com",
                "name": "User One",
                "expires_at": "2026-01-01T00:00:00+00:00",
            },
            scopes=list(OAUTH_PROVIDERS["google_calendar"].scopes),
            allowed_targets=["native_tool:calendar_read"],
            secret_fields={"access_token": "old-access", "refresh_token": "old-refresh"},
            created_by_user_id="default",
        )
        repo.bind_credential(
            stale.id,
            target_type="native_tool",
            target_id="calendar_read",
            actor_user_id="default",
        )
        legacy = repo.upsert_legacy_cache(
            "default",
            "google_calendar.json",
            {
                "accounts": {
                    "user_at_example_com": {
                        "email": "user@example.com",
                        "access_token": "legacy-access",
                        "refresh_token": "legacy-refresh",
                        "expires_at": 0,
                    }
                }
            },
        )
        return prompt, stale, legacy, await handle_auth_code_callback(code="auth-code-123", state=state)

    prompt, stale, legacy, result = asyncio.run(run())
    assert result.ok is True

    _settings, repo = env
    active = repo.get_credential(prompt.credential_id)
    old = repo.get_credential(stale.id)
    legacy_record = repo.get_credential(legacy.id)
    assert active is not None
    assert old is not None
    assert legacy_record is not None
    assert active.status == "active"
    assert old.status == "disabled"
    assert legacy_record.status == "disabled"
    assert "native_tool:calendar_read" in active.allowed_targets
    assert stale.id in (active.metadata or {}).get("replaced_credential_ids", [])
    assert legacy.id in (active.metadata or {}).get("replaced_credential_ids", [])
    copied = repo.list_bindings(active.id)
    assert any(row["target_type"] == "native_tool" and row["target_id"] == "calendar_read" for row in copied)


def test_token_exchange_http_error_leaves_the_request_open(env, monkeypatch):
    """If the provider's token endpoint returns 4xx/5xx, that sign-in failed:
    the request stays open, the vault record stays in pending_setup, and the
    page says how to get a fresh link."""

    class _ErrAsyncClient(_FakeAsyncClient):
        async def post(self, *_args, **_kwargs):
            return _FakeResponse(status_code=400, payload={"error": "invalid_grant"})

    import nymeria.core.oauth_callback_handler as handler_mod
    monkeypatch.setattr(handler_mod.httpx, "AsyncClient", _ErrAsyncClient)

    async def run():
        prompt, _, state = await _register_pending_prompt()
        return prompt, await handle_auth_code_callback(code="bad-code", state=state)

    prompt, result = asyncio.run(run())
    assert result.ok is False
    assert result.status_code == 400
    assert f"/auth show {prompt.request_code}" in result.message
    assert not prompt.future.done()
    still_open = get_auth_prompt_coordinator().get(prompt.prompt_id)
    assert still_open is not None
    assert still_open.last_test_error
    _settings, repo = env
    creds = repo.list_credentials(owner_user_id="default")
    assert creds[0].status == "pending_setup"


def test_missing_oauth_state_blob_returns_500(env, monkeypatch):
    """If ``_oauth_state`` was somehow not stashed at start time (or was
    wiped), the callback must refuse rather than silently writing tokens
    against an unknown client_id."""
    import nymeria.core.oauth_callback_handler as handler_mod
    monkeypatch.setattr(handler_mod.httpx, "AsyncClient", _FakeAsyncClient)
    _stub_userinfo(monkeypatch)

    async def run():
        prompt, _, state = await _register_pending_prompt()
        # Wipe the OAuth state blob but keep the state_token_hash so we get
        # past the state-match check first.
        oauth_state = prompt.metadata["_oauth_state"]
        prompt.metadata["_oauth_state"] = {
            "state_token_hash": oauth_state["state_token_hash"]
        }
        return await handle_auth_code_callback(code="x", state=state)

    result = asyncio.run(run())
    assert result.ok is False
    assert result.status_code == 500
    assert "incomplete" in result.message.lower()


# ---------------------------------------------------------------------------
# F6: the shared ``_fail`` failure-result helper
# ---------------------------------------------------------------------------


def test_fail_helper_keeps_a_retryable_failure_open_and_closes_a_hopeless_one(env):
    """``_fail`` returns the error ``OAuthFinalizeResult`` either way. By
    default the sign-in failed and the request stays open; ``close=True``
    (the pending vault row is gone) ends the request."""

    async def run():
        retryable, _, _ = await _register_pending_prompt()
        hopeless, _, _ = await _register_pending_prompt()
        result_open = _fail(retryable, "boom", credential_id=retryable.credential_id)
        result_closed = _fail(hopeless, "vanished", credential_id=None, close=True)
        return retryable, hopeless, result_open, result_closed

    retryable, hopeless, result_open, result_closed = asyncio.run(run())

    # Returned dataclass shape.
    assert result_open.ok is False
    assert result_open.status == "error"
    assert result_open.credential_id == retryable.credential_id
    assert result_open.message == "boom"
    assert result_open.email is None
    assert result_open.name is None
    assert result_open.scopes == []
    assert result_closed.credential_id is None

    coord = get_auth_prompt_coordinator()
    assert not retryable.future.done()
    assert coord.get(retryable.prompt_id).last_test_error == "boom"

    assert coord.get(hopeless.prompt_id) is None
    payload = hopeless.future.result()
    assert payload["ok"] is False
    assert payload["status"] == "error"
    assert payload["message"] == "vanished"
    # ``coordinator.resolve`` always merges the running attempt totals in.
    assert "attempts" in payload


# ---------------------------------------------------------------------------
# F7: finalize runs off the event loop (asyncio.to_thread)
# ---------------------------------------------------------------------------


def test_callback_finalize_runs_off_event_loop(env, monkeypatch):
    """The blocking ``finalize_oauth_credential`` must run in a worker thread,
    not on the API event loop, so a slow userinfo fetch can't stall the loop."""
    import nymeria.core.oauth_callback_handler as handler_mod

    monkeypatch.setattr(handler_mod.httpx, "AsyncClient", _FakeAsyncClient)
    _stub_userinfo(monkeypatch)

    main_ident = threading.get_ident()
    recorded: dict[str, int] = {}
    real_finalize = handler_mod.finalize_oauth_credential

    def _spy(**kwargs):
        recorded["ident"] = threading.get_ident()
        return real_finalize(**kwargs)

    monkeypatch.setattr(handler_mod, "finalize_oauth_credential", _spy)

    async def run():
        _prompt, _, state = await _register_pending_prompt()
        return await handle_auth_code_callback(code="auth-code-123", state=state)

    result = asyncio.run(run())
    assert result.ok is True
    assert recorded.get("ident") is not None
    assert recorded["ident"] != main_ident


def test_device_flow_finalize_runs_off_event_loop(env, monkeypatch):
    """The device-code poller hands a successful token off to ``finalize`` via
    ``asyncio.to_thread`` too, and the credential is promoted to active."""
    import nymeria.core.oauth_device_flow as poll_mod

    _stub_userinfo(monkeypatch)

    class _DeviceAsyncClient(_FakeAsyncClient):
        async def post(self, url, *_args, **_kwargs):
            return _FakeResponse(
                payload={
                    "access_token": "dev_access",
                    "refresh_token": "dev_refresh",
                    "expires_in": 3599,
                    "token_type": "Bearer",
                }
            )

    monkeypatch.setattr(poll_mod.httpx, "AsyncClient", _DeviceAsyncClient)

    main_ident = threading.get_ident()
    recorded: dict[str, int] = {}
    real_finalize = poll_mod.finalize_oauth_credential

    def _spy(**kwargs):
        recorded["ident"] = threading.get_ident()
        return real_finalize(**kwargs)

    monkeypatch.setattr(poll_mod, "finalize_oauth_credential", _spy)

    async def run():
        prompt, _, _ = await _register_pending_prompt()
        descriptor = OAUTH_PROVIDERS["google_calendar"]
        await poll_device_token(
            prompt_id=prompt.prompt_id,
            descriptor=descriptor,
            client_id="cid",
            client_secret=None,
            device_code="dev-code",
            interval=1,
            expires_in=30,
        )
        return prompt

    prompt = asyncio.run(run())
    assert recorded.get("ident") is not None
    assert recorded["ident"] != main_ident

    _settings, repo = env
    active = repo.get_credential(prompt.credential_id)
    assert active is not None
    assert active.status == "active"
    assert active.kind == "oauth_token"
