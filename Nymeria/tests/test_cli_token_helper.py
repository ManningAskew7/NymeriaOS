"""``nymeria cli-token``: the local sign-in round trip as one command.

The Rust terminal client runs this helper instead of opening the account
store itself (``nymeria/triggers/cli/token_helper.py``). Its contract is the
subject here: a token on stdout only after THIS install's store saw the
backend verify it, and on every other outcome nothing on stdout, a non-zero
status, and no new live token left behind.

Driven like ``test_cli_local_login.py``: a real account store in a temp dir
and a fake backend that checks bearer tokens against a store of its choosing.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from nymeria.core.accounts import BOOTSTRAP_USER_ID, AccountsRepo
from nymeria.triggers.cli import token_helper
from nymeria.triggers.cli.token_helper import (
    EXIT_BACKEND_DOWN,
    EXIT_CANNOT_SIGN_IN,
    EXIT_OK,
)
from nymeria.triggers.cli.transport.api import APIConnectionConfig, local_token_round_trip
from nymeria.triggers.cli.transport.local_login import LocalInstall, local_token_label
from test_cli_local_login import Backend, _age_tokens, _status_error, _store

LOCAL_URL = "http://localhost:8000"


class Outcome:
    def __init__(self, code: int, stdout: str, stderr: str) -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr


def _helper(
    backend: Backend,
    install: LocalInstall | None,
    cli_json: Path,
    *,
    api_url: str = LOCAL_URL,
    user_id: str = "default",
    deadline: float = 10.0,
    stdout: Any = None,
) -> Outcome:
    out = io.StringIO() if stdout is None else stdout
    err = io.StringIO()
    seams: dict[str, Any] = {"api_client_factory": backend.factory}
    if install is not None:
        seams["local_install"] = install
    code = token_helper.run(
        api_url, cli_json, user_id, deadline=deadline, stdout=out, stderr=err, **seams
    )
    return Outcome(code, out.getvalue() if isinstance(out, io.StringIO) else "", err.getvalue())


def _install(tmp_path: Path, cli_json: Path, name: str = "install") -> tuple[AccountsRepo, LocalInstall]:
    """A store whose tokens are labelled for ``cli_json``, as the command builds it."""

    repo, install = _store(tmp_path, name)
    return repo, LocalInstall(db_path=install.db_path, cli_config_path=cli_json)


def _live_tokens(repo: AccountsRepo, user_id: str = BOOTSTRAP_USER_ID) -> list[Any]:
    return [record for record in repo.list_tokens_for_user(user_id) if record.revoked_at is None]


@pytest.fixture
def cli_json(tmp_path) -> Path:
    # Deliberately NOT this process's own cli.json (NYMERIA_CLI_CONFIG): the
    # helper signs ANOTHER client in, and must scope everything to its file.
    return tmp_path / "other-client" / "cli.json"


# --- success ----------------------------------------------------------------


def test_it_prints_a_verified_token_alone_on_stdout(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)

    result = _helper(Backend(repo), install, cli_json)

    assert result.code == EXIT_OK
    assert result.stderr == ""
    assert result.stdout.endswith("\n") and result.stdout.count("\n") == 1
    token = result.stdout.rstrip("\n")
    user = repo.verify_token(token)
    assert user is not None and user.id == BOOTSTRAP_USER_ID
    # Exactly one live token, labelled for the caller's profile file.
    live = _live_tokens(repo)
    assert [record.label for record in live] == [local_token_label(cli_json)]
    assert local_token_label(cli_json) != local_token_label()


def test_it_never_touches_the_callers_profile_file(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    assert _helper(Backend(repo), install, cli_json).code == EXIT_OK
    assert not cli_json.exists() and not cli_json.parent.exists()

    cli_json.parent.mkdir(parents=True)
    before = json.dumps({"version": 1, "active_profile": None, "profiles": {}, "extra": [1, 2]})
    cli_json.write_text(before, encoding="utf-8")
    assert _helper(Backend(repo), install, cli_json).code == EXIT_OK
    assert cli_json.read_text(encoding="utf-8") == before


def test_signing_in_again_replaces_only_that_files_token(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = Backend(repo)
    other_file = tmp_path / "second" / "cli.json"
    other = LocalInstall(db_path=install.db_path, cli_config_path=other_file)

    first = _helper(backend, install, cli_json).stdout.strip()
    theirs = _helper(backend, other, other_file).stdout.strip()
    # Long enough ago that it cannot be a sign-in still under way.
    _age_tokens(install, 120)
    second = _helper(backend, install, cli_json).stdout.strip()

    assert repo.verify_token(first) is None, "the file's earlier token is revoked"
    assert repo.verify_token(second) is not None
    assert repo.verify_token(theirs) is not None, "another profile file's token stays"
    assert len(_live_tokens(repo)) == 2


def test_the_token_is_the_named_users_own(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    repo.create_user("sam", "sam@example.com", "Sam", role="user")

    token = _helper(Backend(repo), install, cli_json, user_id="sam").stdout.strip()

    user = repo.verify_token(token)
    assert user is not None and user.id == "sam" and user.role == "user"
    assert _live_tokens(repo) == []  # nothing minted for the owner


# --- it only reaches this machine ---------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://nymeria.example.com",
        "http://10.0.0.5:8000",
        "http://localhost.example.com:8000",
        "http://127.0.0.1@example.com:8000",
        "http://example.com/?http://localhost:8000",
        "localhost:8000",
        "",
    ],
)
def test_a_url_that_is_not_loopback_is_refused_before_anything_happens(
    tmp_path, cli_json, url
) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = Backend(repo, accept_anything=True)
    probes: list[str] = []
    factory = backend.factory

    def recording_factory(*, base_url: str, api_key: str) -> Any:
        probes.append(base_url)
        return factory(base_url=base_url, api_key=api_key)

    backend.factory = recording_factory  # type: ignore[method-assign]

    result = _helper(backend, install, cli_json, api_url=url)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "not an address on this machine" in result.stderr
    assert probes == [] and backend.seen_keys == [], "nothing was sent anywhere"
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == [], "nothing was minted"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8010/", "http://[::1]:8000", "http://LOCALHOST:8000"])
def test_every_spelling_of_this_machine_is_accepted(tmp_path, cli_json, url) -> None:
    repo, install = _install(tmp_path, cli_json)
    result = _helper(Backend(repo), install, cli_json, api_url=url)
    assert result.code == EXIT_OK and repo.verify_token(result.stdout.strip()) is not None


# --- no token is left with a stranger --------------------------------------------


def test_a_down_backend_mints_nothing_and_says_try_later(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)

    result = _helper(Backend(repo, up=False), install, cli_json)

    assert result.code == EXIT_BACKEND_DOWN
    assert result.stdout == ""
    assert result.stderr == f"nymeria cli-token: no Nymeria backend is answering at {LOCAL_URL}\n"
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


def test_a_different_installs_backend_gets_its_token_revoked(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    other_repo, _ = _store(tmp_path, "other-install")
    backend = Backend(other_repo)

    result = _helper(backend, install, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "different install" in result.stderr
    assert len(backend.seen_keys) == 1, "a token was presented"
    assert repo.verify_token(backend.seen_keys[0]) is None, "and it is dead"
    assert _live_tokens(repo) == []


def test_a_listener_that_accepts_anything_never_gets_a_live_token(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = Backend(None, accept_anything=True)

    result = _helper(backend, install, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "did not check the token against this install's account store" in result.stderr
    assert len(backend.seen_keys) == 1
    assert repo.verify_token(backend.seen_keys[0]) is None
    assert _live_tokens(repo) == []


class _VanishingBackend(Backend):
    """Answers the first health probe, then is gone."""

    def factory(self, *, base_url: str, api_key: str) -> Any:
        client = super().factory(base_url=base_url, api_key=api_key)
        backend = self
        answer = client.health

        async def health() -> bool:
            try:
                return await answer()
            finally:
                backend.up = False

        client.health = health
        return client


def test_a_backend_that_goes_down_midway_leaves_nothing_and_says_try_later(
    tmp_path, cli_json
) -> None:
    repo, install = _install(tmp_path, cli_json)

    result = _helper(_VanishingBackend(repo), install, cli_json)

    assert result.code == EXIT_BACKEND_DOWN
    assert result.stdout == ""
    assert "stopped answering" in result.stderr
    assert len(repo.list_tokens_for_user(BOOTSTRAP_USER_ID)) == 1, "one was minted"
    assert _live_tokens(repo) == [], "and revoked"


class _HangingBackend(Backend):
    """Answers the health probe, then never answers the identity check."""

    def factory(self, *, base_url: str, api_key: str) -> Any:
        client = super().factory(base_url=base_url, api_key=api_key)
        backend = self

        async def get_me(act_as: str | None = None) -> dict[str, Any]:
            backend.seen_keys.append(api_key)
            await asyncio.sleep(3600)
            return {}

        client.get_me = get_me
        return client


def test_running_past_the_deadline_revokes_the_token_it_presented(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = _HangingBackend(repo)

    started = time.monotonic()
    result = _helper(backend, install, cli_json, deadline=0.3)

    assert time.monotonic() - started < 3.0, "the deadline is the one it was given"
    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "did not finish within 0.3 s" in result.stderr
    assert len(backend.seen_keys) == 1, "a token was on the wire"
    assert repo.verify_token(backend.seen_keys[0]) is None
    assert _live_tokens(repo) == []


def test_a_cancelled_round_trip_revokes_the_token_it_presented(tmp_path, cli_json) -> None:
    # What a SIGTERM does to the command: the round trip is cancelled midway.
    repo, install = _install(tmp_path, cli_json)
    backend = _HangingBackend(repo)
    accounts = install.accounts
    assert accounts is not None

    async def scenario() -> None:
        trip = asyncio.ensure_future(
            local_token_round_trip(
                APIConnectionConfig(api_url=LOCAL_URL),
                accounts,
                api_client_factory=backend.factory,
            )
        )
        while not backend.seen_keys:
            await asyncio.sleep(0.01)
        assert repo.verify_token(backend.seen_keys[0]) is not None, "live while presented"
        trip.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trip

    asyncio.run(scenario())

    assert repo.verify_token(backend.seen_keys[0]) is None
    assert _live_tokens(repo) == []


class _ClosedPipe(io.StringIO):
    def write(self, text: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")


def test_a_token_nobody_could_be_told_is_revoked(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = Backend(repo)

    result = _helper(backend, install, cli_json, stdout=_ClosedPipe())

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert "could not write the token" in result.stderr
    assert backend.seen_keys[-1] not in result.stderr, "the reason never carries the token"
    assert repo.verify_token(backend.seen_keys[-1]) is None
    assert _live_tokens(repo) == []


# --- when it cannot sign in at all ----------------------------------------------


def test_without_a_store_it_says_so(tmp_path, cli_json) -> None:
    missing = LocalInstall(db_path=tmp_path / "nowhere" / "accounts.db", cli_config_path=cli_json)

    result = _helper(Backend(None, accept_anything=True), missing, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "no account store" in result.stderr
    assert not (tmp_path / "nowhere").exists(), "the store is never created"


def test_an_unknown_user_is_a_reason_not_a_crash(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)

    result = _helper(Backend(repo), install, cli_json, user_id="nobody")

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "could not issue a token" in result.stderr
    assert _live_tokens(repo) == []


def test_the_environment_opt_out_turns_it_off(tmp_path, cli_json) -> None:
    # The suite runs with NYMERIA_CLI_LOCAL_LOGIN=0 (conftest); with no
    # install handed in, the command looks for its own and finds it off.
    backend = Backend(None, accept_anything=True)

    result = _helper(backend, None, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "NYMERIA_CLI_LOCAL_LOGIN" in result.stderr
    assert backend.seen_keys == []


def test_a_signed_out_profile_is_not_signed_back_in(tmp_path, cli_json) -> None:
    repo, install = _install(tmp_path, cli_json)
    cli_json.parent.mkdir(parents=True)
    cli_json.write_text(
        json.dumps({"version": 1, "active_profile": None, "profiles": {}, "local_auto_login": False}),
        encoding="utf-8",
    )
    backend = Backend(repo)

    result = _helper(backend, install, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert "signed out" in result.stderr
    assert backend.seen_keys == [] and repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


# --- the command line ------------------------------------------------------------


def test_run_py_dispatches_the_subcommand_with_its_arguments(monkeypatch) -> None:
    import run as run_module

    args = run_module.build_parser().parse_args(
        ["cli-token", "--api-url", LOCAL_URL, "--cli-config", "/x/cli.json", "--user-id", "sam"]
    )
    assert args.command == "cli-token"
    command = run_module.COMMANDS["cli-token"]
    assert command.exits is True and not command.full_validation

    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        token_helper, "run", lambda *call: seen.append(call) or EXIT_CANNOT_SIGN_IN
    )
    assert run_module.run_cli_token(args) == EXIT_CANNOT_SIGN_IN
    assert seen == [(LOCAL_URL, "/x/cli.json", "sam")]

    defaults = run_module.build_parser().parse_args(
        ["cli-token", "--api-url", LOCAL_URL, "--cli-config", "/x/cli.json"]
    )
    assert defaults.user_id == "default"


@pytest.mark.parametrize(
    "argv",
    [
        ["cli-token"],
        ["cli-token", "--api-url", LOCAL_URL],
        ["cli-token", "--cli-config", "/x/cli.json"],
    ],
)
def test_both_arguments_are_required(argv, capsys) -> None:
    import run as run_module

    with pytest.raises(SystemExit) as exit_info:
        run_module.build_parser().parse_args(argv)
    assert exit_info.value.code == 2
    assert capsys.readouterr().out == "", "a usage error writes nothing to stdout"


# --- the same contract when the run is cut short ------------------------------

_CHILD = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from nymeria.triggers.cli import token_helper
    from nymeria.triggers.cli.transport.local_login import LocalInstall

    db, cli_json, seen = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])

    class Client:
        def __init__(self, *, base_url, api_key):
            self.api_key = api_key
        async def health(self):
            return True
        async def get_me(self, act_as=None):
            # Whoever listens now holds the token; then it never answers.
            seen.write_text(self.api_key, encoding="utf-8")
            await asyncio.sleep(3600)
        async def close(self):
            return None

    sys.exit(token_helper.run(
        "http://localhost:8000", cli_json, deadline=60.0,
        local_install=LocalInstall(db_path=db, cli_config_path=cli_json),
        api_client_factory=Client,
    ))
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_mid_sign_in_revokes_the_token_already_presented(tmp_path, cli_json, name) -> None:
    # The real command in a real process: the signal handling is the subject.
    repo, install = _install(tmp_path, cli_json)
    script, seen = tmp_path / "child.py", tmp_path / "seen"
    script.write_text(_CHILD, encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, str(script), str(install.db_path), str(cli_json), str(seen)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )
    try:
        deadline = time.monotonic() + 60
        while not seen.exists() or not seen.read_text(encoding="utf-8"):
            assert child.poll() is None, child.stderr.read() if child.stderr else ""
            assert time.monotonic() < deadline, "the child never presented a token"
            time.sleep(0.02)
        presented = seen.read_text(encoding="utf-8")
        assert repo.verify_token(presented) is not None, "live while presented"

        child.send_signal(getattr(signal, name))
        stdout, stderr = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()

    assert child.returncode == EXIT_CANNOT_SIGN_IN, stderr
    assert stdout == ""
    assert "interrupted" in stderr
    assert repo.verify_token(presented) is None
    assert _live_tokens(repo) == []


class _SlowToClose(Backend):
    """Accepts any token, like something that is not this install's backend,
    and takes its time closing the connection."""

    def __init__(self, repo: AccountsRepo | None) -> None:
        super().__init__(repo, accept_anything=True)
        self.closing = asyncio.Event()

    def factory(self, *, base_url: str, api_key: str) -> Any:
        client = super().factory(base_url=base_url, api_key=api_key)
        backend = self

        async def close() -> None:
            if api_key in backend.seen_keys:
                backend.closing.set()
                await asyncio.sleep(3600)

        client.close = close
        return client


def test_a_cancel_during_the_cleanup_still_revokes(tmp_path, cli_json) -> None:
    # The token is being thrown away (whatever answered was not this install)
    # and a second cancellation lands while the connection closes.
    repo, install = _install(tmp_path, cli_json)
    accounts = install.accounts
    assert accounts is not None

    async def scenario() -> str:
        backend = _SlowToClose(repo)
        trip = asyncio.ensure_future(
            local_token_round_trip(
                APIConnectionConfig(api_url=LOCAL_URL), accounts, api_client_factory=backend.factory
            )
        )
        await backend.closing.wait()
        trip.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trip
        return backend.seen_keys[0]

    presented = asyncio.run(scenario())

    assert repo.verify_token(presented) is None
    assert _live_tokens(repo) == []


class _SlowToCloseOwn(Backend):
    """This install's backend, whose connection is slow to close once a
    token was checked on it (the health probe's own client closes at once)."""

    def factory(self, *, base_url: str, api_key: str) -> Any:
        client = super().factory(base_url=base_url, api_key=api_key)
        backend = self

        async def close() -> None:
            if api_key in backend.seen_keys:
                await asyncio.sleep(3600)

        client.close = close
        return client


def test_a_confirmed_token_that_was_never_printed_is_revoked(tmp_path, cli_json) -> None:
    # The backend confirmed the token, then the deadline struck before the
    # command got to print it: nobody holds it, so it must not stay live.
    repo, install = _install(tmp_path, cli_json)
    backend = _SlowToCloseOwn(repo)

    result = _helper(backend, install, cli_json, deadline=0.5)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert len(backend.seen_keys) == 1 and repo.verify_token(backend.seen_keys[0]) is None
    assert _live_tokens(repo) == []


@pytest.mark.parametrize("status", [403, 404])
def test_a_backend_that_refuses_the_check_outright_gets_no_live_token(
    tmp_path, cli_json, status
) -> None:
    repo, install = _install(tmp_path, cli_json)

    class Refusing(Backend):
        def factory(self, *, base_url: str, api_key: str) -> Any:
            client = super().factory(base_url=base_url, api_key=api_key)
            backend = self

            async def get_me(act_as: str | None = None) -> dict[str, Any]:
                backend.seen_keys.append(api_key)
                raise _status_error(status)

            client.get_me = get_me
            return client

    backend = Refusing(repo)
    result = _helper(backend, install, cli_json)

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert result.stdout == ""
    assert result.stderr.startswith("nymeria cli-token: ") and len(result.stderr.strip()) > 25
    assert repo.verify_token(backend.seen_keys[0]) is None
    assert _live_tokens(repo) == []


def test_an_address_with_a_user_name_in_it_is_refused_before_anything_is_minted(
    tmp_path, cli_json
) -> None:
    repo, install = _install(tmp_path, cli_json)
    backend = Backend(repo)

    result = _helper(backend, install, cli_json, api_url="http://someone:pw@localhost:8000")

    assert result.code == EXIT_CANNOT_SIGN_IN
    assert "user name or password" in result.stderr
    assert backend.seen_keys == []
    assert repo.list_tokens_for_user(BOOTSTRAP_USER_ID) == []


def test_a_result_never_shows_its_token_when_printed_for_debugging() -> None:
    from nymeria.triggers.cli.transport.api import LocalRoundTrip

    secret = "nym_do_not_log_me"
    assert secret not in repr(token_helper.HelperResult(EXIT_OK, token=secret))
    assert secret not in repr(LocalRoundTrip("kept", token=secret))
