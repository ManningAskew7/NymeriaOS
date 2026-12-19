"""The thin CLI signing itself in to this machine's own backend.

A launch with no configured token, whose settings put the API on loopback,
mints a durable token in the install's account store and connects (see
``nymeria/triggers/cli/transport/local_login.py``). These tests drive
``select_agent_client`` against a REAL account store in a temp dir and a
fake backend that checks bearer tokens against a store of its own choosing,
so "the URL serves this install", "it serves a different install", and "it
answers yes to anything" are real token checks, not scripted answers.

The suite sets ``NYMERIA_CLI_LOCAL_LOGIN=0`` (conftest), which turns the real
launch's lookup off; these tests pass ``local_install=`` explicitly.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from cli_fixtures import run
from nymeria.core.accounts import BOOTSTRAP_USER_ID, AccountsRepo
from nymeria.triggers.cli.commands import CommandContext, CommandRegistry, ListCommandOutputSink
from nymeria.triggers.cli.commands import connection
from nymeria.triggers.cli.credentials import CLIConnectionProfile, load_cli_config, save_active_profile
from nymeria.triggers.cli.transport import api as transport_api
from nymeria.triggers.cli.transport import local_login as local_login_module
from nymeria.triggers.cli.transport.api import (
    LOCAL_LOGIN_FAILED,
    APIAgentClient,
    APITransportStartupError,
    attempt_saved_reconnect,
    select_agent_client,
)
from nymeria.triggers.cli.transport.disconnected import DisconnectedAgentClient
from nymeria.triggers.cli.transport.local_login import LocalInstall, local_token_label
from nymeria.triggers.cli.transport.api import APIConnectionConfig as _Config, local_token_round_trip as _round_trip

LOCAL_URL = "http://localhost:8000"


class Runtime:
    def __init__(
        self,
        *,
        api_url: str | None = None,
        api_key: str | None = None,
        user_id: str = "default",
    ) -> None:
        self.transport = "api"
        self.api_url = api_url
        self.api_key = api_key
        self.user_id = user_id
        self.user_id_explicit = user_id != "default"


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://api/me")
    response = httpx.Response(code, json={"detail": "Invalid API key"}, request=request)
    return httpx.HTTPStatusError("Invalid API key", request=request, response=response)


class Backend:
    """A fake Nymeria API.

    ``repo`` set: /me checks the bearer against that store (``verify_token``,
    which stamps the token as used there). ``accept_anything``: /me says yes
    to any bearer without looking it up, like a squatter or a proxy would.
    """

    def __init__(
        self, repo: AccountsRepo | None, *, up: bool = True, accept_anything: bool = False
    ) -> None:
        self.repo = repo
        self.up = up
        self.accept_anything = accept_anything
        self.seen_keys: list[str] = []

    def factory(self, *, base_url: str, api_key: str) -> Any:
        backend = self

        class Client:
            def __init__(self) -> None:
                self.base_url = base_url
                self.api_key = api_key

            async def health(self) -> bool:
                if not backend.up:
                    raise httpx.ConnectError("refused")
                return True

            async def get_me(self, act_as: str | None = None) -> dict[str, Any]:
                backend.seen_keys.append(api_key)
                if backend.accept_anything:
                    return {"id": "default", "role": "admin"}
                user = backend.repo.verify_token(api_key) if backend.repo else None
                if user is None:
                    raise _status_error(401)
                return {"id": user.id, "role": user.role}

            async def close(self) -> None:
                return None

        return Client()


def _store(tmp_path: Path, name: str = "install") -> tuple[AccountsRepo, LocalInstall]:
    db = tmp_path / name / "accounts.db"
    db.parent.mkdir(parents=True)
    repo = AccountsRepo(db)
    repo.create_user(BOOTSTRAP_USER_ID, "owner@localhost", "Owner", role="admin")
    return repo, LocalInstall(db_path=db)


@pytest.fixture
def cli_json(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "cli.json"
    monkeypatch.setenv("NYMERIA_CLI_CONFIG", str(path))
    return path


def _select(
    backend: Backend,
    install: LocalInstall | None,
    *,
    environ: dict[str, str] | None = None,
    saved: CLIConnectionProfile | None = None,
    **runtime: Any,
):
    async def launch() -> Any:
        try:
            return await select_agent_client(
                Runtime(**runtime),
                api_client_factory=backend.factory,
                environ=environ or {},
                saved_profile=saved,
                local_install=install,
            )
        except APITransportStartupError as exc:  # --api-key exits on a 401
            return exc

    return run(launch())


def _live_local_tokens(repo: AccountsRepo, user_id: str = BOOTSTRAP_USER_ID) -> list[Any]:
    return [
        record
        for record in repo.list_tokens_for_user(user_id)
        if record.label == local_token_label() and record.revoked_at is None
    ]


# --- a fresh native install connects by itself -----------------------------


def test_a_tokenless_local_launch_signs_in_saves_and_says_so(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)

    client = _select(Backend(repo), install)

    assert isinstance(client, APIAgentClient)
    assert client.base_url == LOCAL_URL
    assert "Connected to the local backend at http://localhost:8000" in client.startup_notice
    assert "/login connects to a different backend" in client.startup_notice
    saved = load_cli_config(cli_json).active
    assert saved is not None and saved.api_url == LOCAL_URL
    # The saved token is a real, durable token of this install's owner.
    user = repo.verify_token(saved.api_key)
    assert user is not None and user.id == BOOTSTRAP_USER_ID
    assert len(_live_local_tokens(repo)) == 1


def test_the_next_launch_connects_silently_from_the_saved_profile(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    backend = Backend(repo)
    _select(backend, install)

    again = _select(backend, install, saved=load_cli_config(cli_json).active)

    assert isinstance(again, APIAgentClient)
    assert again.startup_notice == ""
    assert len(_live_local_tokens(repo)) == 1  # nothing new was minted


def test_it_never_uses_the_bootstrap_token(tmp_path, cli_json) -> None:
    # The bootstrap file is the web UI's sign-in handoff; its first use
    # deletes it, so the CLI must leave it alone.
    repo, install = _store(tmp_path)
    token_file = install.db_path.parent / "BOOTSTRAP_TOKEN.txt"
    token_file.write_text(repo.issue_token(BOOTSTRAP_USER_ID, label="bootstrap"), encoding="utf-8")
    backend = Backend(repo)

    _select(backend, install)

    assert token_file.exists()
    assert token_file.read_text(encoding="utf-8") not in backend.seen_keys


# --- the backend is not up yet ---------------------------------------------


def test_a_down_backend_mints_nothing_and_signs_in_once_it_is_up(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    backend = Backend(repo, up=False)

    waiting = _select(backend, install)

    assert isinstance(waiting, DisconnectedAgentClient)
    assert waiting.can_local_login
    assert "No Nymeria backend is answering at http://localhost:8000 yet" in waiting.startup_error
    assert "nymeria info" in waiting.startup_error
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []
    # Still down: the retry reports "keep waiting".
    assert run(attempt_saved_reconnect(waiting)) is None

    backend.up = True
    live = run(attempt_saved_reconnect(waiting))

    assert isinstance(live, APIAgentClient)
    assert live.signed_in_locally
    assert load_cli_config(cli_json).active is not None


def test_reconnect_command_retries_the_local_sign_in(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    backend = Backend(repo, up=False)
    waiting = _select(backend, install)
    actions: list[Any] = []
    registry = CommandRegistry(include_builtins=False)
    connection.register(registry)
    context = CommandContext(
        client=waiting,
        output=ListCommandOutputSink(),
        dispatch_state=actions.append,
        thread_id="thread-1",
        user_id="default",
        metadata={"cli_config_path": cli_json},
    )

    down = run(registry.dispatch_async(context, "/reconnect"))
    assert down.ok is False
    assert "No Nymeria backend is answering at http://localhost:8000" in down.messages[0].content

    backend.up = True
    result = run(registry.dispatch_async(context, "/reconnect"))

    assert result.ok is True
    assert actions[-1]["type"] == "replace_client"
    assert isinstance(actions[-1]["client"], APIAgentClient)
    assert "Connected to the local backend" in result.messages[0].content


def test_two_waiting_terminals_share_one_token(tmp_path, cli_json) -> None:
    # Both wait on one backend; the first to sign in saves its token, and the
    # second reuses it instead of minting one that would revoke the first's.
    repo, install = _store(tmp_path)
    backend = Backend(repo, up=False)
    first = _select(backend, install)
    second = _select(backend, install)
    backend.up = True

    one = run(attempt_saved_reconnect(first))
    two = run(attempt_saved_reconnect(second))

    assert isinstance(one, APIAgentClient) and isinstance(two, APIAgentClient)
    # The first terminal's live session still holds a working token.
    assert one.api.api_key == two.api.api_key
    assert repo.verify_token(one.api.api_key) is not None
    assert len(_live_local_tokens(repo)) == 1


def test_a_store_the_backend_creates_on_first_boot_is_found_by_the_retry(
    tmp_path, cli_json
) -> None:
    db = tmp_path / "fresh" / "accounts.db"
    install = LocalInstall(db_path=db)
    backend = Backend(None, up=False)

    before = _select(backend, install)
    # No store and nothing up: the plain "not connected" copy, no promise of
    # an automatic sign-in and nothing polling an empty port.
    assert isinstance(before, DisconnectedAgentClient)
    assert not before.can_local_login and before.startup_error == ""

    db.parent.mkdir(parents=True)
    repo = AccountsRepo(db)
    repo.create_user(BOOTSTRAP_USER_ID, "owner@localhost", "Owner", role="admin")
    backend.repo = repo
    backend.up = True

    assert isinstance(_select(backend, install), APIAgentClient)


# --- the URL serves something else ---------------------------------------


def test_a_different_install_gets_its_token_revoked(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    other_repo, _ = _store(tmp_path, "other-install")

    client = _select(Backend(other_repo), install)

    assert isinstance(client, DisconnectedAgentClient)
    assert not client.can_local_login
    assert "probably a different install" in client.startup_error
    assert "/login" in client.startup_error
    assert _live_local_tokens(repo) == []  # minted, refused, revoked
    assert load_cli_config(cli_json).active is None


def test_a_listener_that_accepts_any_token_never_keeps_one(tmp_path, cli_json) -> None:
    # A squatter or proxy on the port answers /me with 200 for anything. It
    # never checked the token against this store, so the token is revoked
    # and nothing is saved.
    repo, install = _store(tmp_path)
    backend = Backend(None, accept_anything=True)

    client = _select(backend, install)

    assert isinstance(client, DisconnectedAgentClient)
    assert "probably a different install" in client.startup_error
    assert len(backend.seen_keys) == 1
    assert repo.verify_token(backend.seen_keys[0]) is None  # revoked
    assert load_cli_config(cli_json).active is None


def test_a_failed_retry_raises_its_complete_message(tmp_path, cli_json) -> None:
    _, install = _store(tmp_path)
    other_repo, _ = _store(tmp_path, "other-install")
    backend = Backend(other_repo, up=False)
    waiting = _select(backend, install)
    backend.up = True

    with pytest.raises(APITransportStartupError) as caught:
        run(attempt_saved_reconnect(waiting))

    assert caught.value.code == LOCAL_LOGIN_FAILED
    assert "probably a different install" in caught.value.message


# --- no account store this process can use ------------------------------


def test_a_backend_without_a_local_store_points_at_login(tmp_path, cli_json) -> None:
    # A Docker install: its accounts live in a named volume, not on the host.
    client = _select(Backend(None), LocalInstall(db_path=tmp_path / "none" / "accounts.db"))

    assert isinstance(client, DisconnectedAgentClient)
    assert "A Nymeria backend is running at http://localhost:8000" in client.startup_error
    assert "/login" in client.startup_error and "nymeria info" in client.startup_error


def test_a_mint_failure_names_its_reason(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)

    client = _select(Backend(repo), install, user_id="nobody")

    assert isinstance(client, DisconnectedAgentClient)
    assert "could not issue a token (UserNotFound" in client.startup_error


def _point_settings_at(monkeypatch, data_dir: Path) -> None:
    monkeypatch.setattr("nymeria.config.get_settings", lambda: SimpleNamespace(data_dir=data_dir))


def test_find_local_install_points_at_the_store_and_never_creates_one(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("NYMERIA_CLI_LOCAL_LOGIN", raising=False)
    data_dir = tmp_path / "data"
    _point_settings_at(monkeypatch, data_dir)

    found = local_login_module.find_local_install()

    assert found is not None and found.db_path == data_dir / "accounts.db"
    assert found.accounts is None
    assert not (data_dir / "accounts.db").exists()


@pytest.mark.parametrize("value", ["0", "false", "off"])
def test_the_env_opt_out_turns_it_off(tmp_path, monkeypatch, value) -> None:
    _store(tmp_path, "data")
    _point_settings_at(monkeypatch, tmp_path / "data")
    monkeypatch.setenv("NYMERIA_CLI_LOCAL_LOGIN", value)

    assert local_login_module.find_local_install() is None


# --- the user's own choices win ------------------------------------------


def test_after_logout_a_launch_stays_disconnected_until_a_login(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    backend = Backend(repo)
    assert isinstance(_select(backend, install), APIAgentClient)
    pasted = repo.issue_token(BOOTSTRAP_USER_ID, label="pasted")
    registry = CommandRegistry(include_builtins=False)
    connection.register(registry)
    context = CommandContext(
        client=None,
        output=ListCommandOutputSink(),
        dispatch_state=[].append,
        prompt_handler=lambda _prompt: LOCAL_URL,
        secret_prompt_handler=lambda _prompt: pasted,
        thread_id="thread-1",
        user_id="default",
        metadata={"cli_config_path": cli_json, "api_client_factory": backend.factory},
    )
    assert run(registry.dispatch_async(context, "/logout")).ok is True
    assert json.loads(cli_json.read_text(encoding="utf-8"))["local_auto_login"] is False

    after = _select(backend, install)

    assert isinstance(after, DisconnectedAgentClient)
    assert not after.can_local_login
    assert after.startup_error == ""  # the plain "Not connected. Run /login" copy

    # A real /login re-allows the local sign-in for later launches.
    assert run(registry.dispatch_async(context, "/login")).ok is True
    assert json.loads(cli_json.read_text(encoding="utf-8"))["local_auto_login"] is True
    cli_json.write_text(
        json.dumps({"version": 1, "active_profile": None, "profiles": {}, "local_auto_login": True}),
        encoding="utf-8",
    )
    assert isinstance(_select(backend, install), APIAgentClient)


@pytest.mark.parametrize("source", ["flag", "env"])
def test_a_configured_token_is_never_replaced(tmp_path, cli_json, source) -> None:
    repo, install = _store(tmp_path)
    environ = {"NYMERIA_CLI_API_KEY": "nym_wrong"} if source == "env" else {}

    outcome = _select(
        Backend(repo), install, environ=environ, api_key="nym_wrong" if source == "flag" else None
    )

    # A flag exits and an env token lands in the REPL with its own copy
    # (#101 15a); neither is swapped for a local token.
    assert not isinstance(outcome, APIAgentClient)
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


@pytest.mark.parametrize("source", ["flag", "env"])
def test_a_saved_remote_profile_survives_a_local_url_override(tmp_path, cli_json, source) -> None:
    # The saved token is a remote server's; a flag or env file points this
    # launch at localhost, which refuses it. The remote profile must stay.
    repo, install = _store(tmp_path)
    save_active_profile(api_url="https://nymeria.example.com", api_key="nym_remote", path=cli_json)
    environ = {"NYMERIA_API_URL": LOCAL_URL} if source == "env" else {}

    outcome = _select(
        Backend(repo),
        install,
        environ=environ,
        saved=load_cli_config(cli_json).active,
        api_url=LOCAL_URL if source == "flag" else None,
    )

    assert not isinstance(outcome, APIAgentClient)
    saved = load_cli_config(cli_json).active
    assert saved is not None
    assert (saved.api_url, saved.api_key) == ("https://nymeria.example.com", "nym_remote")
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


def test_a_remote_url_is_never_signed_in_to(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)

    client = _select(Backend(repo), install, api_url="https://nymeria.example.com")

    assert isinstance(client, DisconnectedAgentClient)
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


# --- a saved token the local backend refuses ----------------------------


def test_a_refused_saved_local_token_is_replaced_and_says_so(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    save_active_profile(api_url=LOCAL_URL, api_key="nym_from_before_a_reinit", path=cli_json)

    client = _select(Backend(repo), install, saved=load_cli_config(cli_json).active)

    assert isinstance(client, APIAgentClient)
    assert "Your saved CLI token was refused" in client.startup_notice
    saved = load_cli_config(cli_json).active
    assert saved is not None and repo.verify_token(saved.api_key) is not None


def test_a_replacement_is_the_profiles_own_users_token(tmp_path, cli_json) -> None:
    # A saved non-admin profile must not come back as an admin token acting
    # as that user.
    repo, install = _store(tmp_path)
    repo.create_user("alice", "alice@example.com", "Alice")
    save_active_profile(api_url=LOCAL_URL, api_key="nym_expired", user_id="alice", path=cli_json)

    client = _select(Backend(repo), install, saved=load_cli_config(cli_json).active)

    assert isinstance(client, APIAgentClient)
    saved = load_cli_config(cli_json).active
    assert saved is not None and saved.user_id == "alice"
    user = repo.verify_token(saved.api_key)
    assert user is not None and user.id == "alice"


# --- repeat sign-ins never pile up --------------------------------------


def _age_tokens(install: LocalInstall, seconds: int) -> None:
    """Move every token's mint time ``seconds`` into the past."""

    import sqlite3
    from datetime import datetime, timedelta, timezone

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
    with sqlite3.connect(install.db_path) as conn:
        conn.execute("UPDATE user_tokens SET created_at = ?", (stamp,))


def test_repeat_sign_ins_keep_one_local_token(tmp_path, cli_json) -> None:
    repo, install = _store(tmp_path)
    backend = Backend(repo)
    for _ in range(3):
        _age_tokens(install, 120)
        cli_json.unlink(missing_ok=True)
        assert isinstance(_select(backend, install), APIAgentClient)

    assert len(_live_local_tokens(repo)) == 1
    saved = load_cli_config(cli_json).active
    assert saved is not None and repo.verify_token(saved.api_key) is not None


def test_a_sign_in_spares_a_token_minted_moments_ago(tmp_path, cli_json) -> None:
    # Two clients waiting on one backend can sign in at the same moment, each
    # with its own token. Neither may revoke the other's: its holder was just
    # told the token is good. The next sign-in, later, cleans up.
    repo, install = _store(tmp_path)
    backend = Backend(repo)
    accounts = install.accounts
    assert accounts is not None

    async def sign_in() -> str:
        trip = await _round_trip(
            _Config(api_url=LOCAL_URL), accounts, api_client_factory=backend.factory
        )
        assert trip.outcome == "kept"
        return trip.token

    first = asyncio.run(sign_in())
    second = asyncio.run(sign_in())
    assert repo.verify_token(first) is not None, "a token seconds old is left alone"
    assert repo.verify_token(second) is not None

    _age_tokens(install, 61)
    third = asyncio.run(sign_in())
    assert repo.verify_token(first) is None and repo.verify_token(second) is None
    assert repo.verify_token(third) is not None


def test_a_second_profile_file_keeps_its_own_token(tmp_path, monkeypatch) -> None:
    # Another cli.json on this host (NYMERIA_CLI_CONFIG, another account's
    # home) signs in with its own label, so neither revokes the other.
    repo, install = _store(tmp_path)
    backend = Backend(repo)
    first, second = tmp_path / "a" / "cli.json", tmp_path / "b" / "cli.json"
    monkeypatch.setenv("NYMERIA_CLI_CONFIG", str(first))
    _select(backend, install)
    monkeypatch.setenv("NYMERIA_CLI_CONFIG", str(second))
    _select(backend, install)

    for path in (first, second):
        saved = load_cli_config(path).active
        assert saved is not None and repo.verify_token(saved.api_key) is not None


def test_an_unwritable_profile_still_connects_and_says_so(tmp_path, cli_json, monkeypatch) -> None:
    repo, install = _store(tmp_path)

    def refuse(**_kwargs: Any) -> None:
        raise PermissionError("cli.json is read-only")

    monkeypatch.setattr(transport_api, "save_active_profile", refuse)

    client = _select(Backend(repo), install)

    assert isinstance(client, APIAgentClient)
    assert "could not be saved to the CLI profile" in client.startup_notice
    assert "PermissionError" in client.startup_notice


# --- the plumbing ------------------------------------------------------------


def test_the_rich_repl_says_it_will_sign_in_by_itself(tmp_path, cli_json) -> None:
    from nymeria.triggers.cli.repl_runtime import _can_retry_connection, _disconnected_notice_text

    repo, install = _store(tmp_path)
    waiting = _select(Backend(repo, up=False), install)

    assert _can_retry_connection(waiting)
    assert "signs in by itself once it is up" in _disconnected_notice_text(
        waiting, auto_reconnect=True
    )
    # The plain REPL has no watcher, so it points at /reconnect instead.
    assert "then run /reconnect" in _disconnected_notice_text(waiting)


def test_the_launch_hands_select_the_local_install(monkeypatch) -> None:
    from nymeria.triggers.cli.app import CLIApp

    marker = LocalInstall(db_path=Path("marker.db"))
    seen: dict[str, Any] = {}

    async def fake_select(runtime_config: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return DisconnectedAgentClient()

    monkeypatch.setattr(local_login_module, "find_local_install", lambda: marker)
    monkeypatch.setattr(transport_api, "select_agent_client", fake_select)

    run(CLIApp(None, thread_id="thread-1")._select_agent_client())

    assert seen["local_install"] is marker


def test_the_suite_keeps_real_launches_off() -> None:
    # The conftest pin this file relies on, for every import style and for
    # subprocess launches of `nymeria cli` alike.
    assert os.environ.get("NYMERIA_CLI_LOCAL_LOGIN") == "0"
    assert local_login_module.find_local_install() is None
