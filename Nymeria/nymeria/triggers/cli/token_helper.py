"""``nymeria cli-token``: sign another terminal client in to this machine's backend.

The Rust client (``nym``) does not open ``accounts.db``. On a native install
it runs this command instead, once, and saves the token it prints. The
command runs the whole round trip of ``transport/local_login.py`` (mint a
token in this install's store, present it to the backend, confirm that THIS
store saw it checked) through the same function the Python client's own
sign-in uses (``transport.api.local_token_round_trip``).

Contract with the caller:

- stdout carries the token and a line feed, and ONLY on success: a token is
  printed after this install's store confirmed the backend verified it, never
  before. Nothing else is ever written to stdout.
- stderr carries one line saying why not.
- Exit status: 0 a token was printed; 3 no backend answers at the URL (try
  again when one does); 4 this command cannot sign in there (the caller
  needs a token from the user); 2 usage (argparse).
- On every outcome but 0, no new live token is left behind: one that was
  minted is revoked, also when the command is interrupted, runs past its
  deadline, or cannot write its output.

It refuses any URL that is not a loopback address by itself (whoever answers
receives the token), honors the ``NYMERIA_CLI_LOCAL_LOGIN=0`` opt-out and the
``/logout`` opt-out recorded in the caller's ``cli.json``, and never reads or
writes that file's token: saving is the caller's job. The token's label is
scoped to that file, so signing in again replaces only its own earlier token.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

EXIT_OK = 0
EXIT_BACKEND_DOWN = 3
EXIT_CANNOT_SIGN_IN = 4

# Shorter than any caller should wait, so the caller never has to kill this
# process while it holds a token it has not yet confirmed or revoked.
DEFAULT_DEADLINE_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class HelperResult:
    """One run's outcome: ``token`` is set exactly when ``code`` is 0."""

    code: int
    token: str = field(default="", repr=False)
    reason: str = ""


def _cannot(reason: str) -> HelperResult:
    return HelperResult(EXIT_CANNOT_SIGN_IN, reason=reason)


async def sign_in(
    api_url: str,
    cli_config: Path,
    user_id: str = "default",
    *,
    local_install: Any | None = None,
    api_client_factory: Callable[..., Any] | None = None,
    minted: list[str] | None = None,
) -> HelperResult:
    """Run the round trip for ``cli_config``'s client against ``api_url``.

    ``local_install`` and ``api_client_factory`` are the test seams; the
    command passes neither (this install's store, the real API client).
    ``minted`` collects every token this run created, whether or not the
    run gets to return: ``run`` revokes whatever was not handed over.
    """

    from ...triggers.api_client import NymeriaAPIClient
    from .credentials import local_auto_login_enabled
    from .transport.api import (
        APIConnectionConfig,
        _backend_answers,
        is_loopback_url,
        local_token_round_trip,
    )
    from .transport.local_login import find_local_install

    factory = api_client_factory or NymeriaAPIClient
    api_url = api_url.strip().rstrip("/")
    user_id = user_id.strip() or "default"
    if not is_loopback_url(api_url):
        # Whoever answers at the URL receives the token: only this machine.
        return _cannot(
            f"{api_url or 'the given URL'} is not an address on this machine; "
            "local sign-in only reaches a loopback backend"
        )
    if _has_user_info(api_url):
        # The HTTP client would send that as the credential in place of the
        # token, so the check could never pass.
        return _cannot("the backend address must not carry a user name or password")
    if not local_auto_login_enabled(cli_config):
        return _cannot("local sign-in is turned off for this profile (it was signed out)")
    install = local_install if local_install is not None else find_local_install(cli_config)
    if install is None:
        return _cannot("local sign-in is turned off (NYMERIA_CLI_LOCAL_LOGIN)")
    accounts = install.accounts
    if accounts is None:
        return _cannot(
            "this install has no account store here (a Docker install keeps it in a volume)"
        )
    if not await _backend_answers(api_url, api_client_factory=factory):
        return HelperResult(
            EXIT_BACKEND_DOWN, reason=f"no Nymeria backend is answering at {api_url}"
        )

    config = APIConnectionConfig(api_url=api_url, user_id=user_id)
    trip = await local_token_round_trip(
        config,
        accounts,
        api_client_factory=factory,
        on_minted=minted.append if minted is not None else None,
    )
    if trip.outcome == "kept" and trip.client is not None:
        try:
            await trip.client.close()
        except Exception:  # noqa: BLE001 - the token stands; only a socket is left to the GC.
            pass
        return HelperResult(EXIT_OK, token=trip.token)
    if trip.outcome == "down":
        return HelperResult(
            EXIT_BACKEND_DOWN, reason=f"the backend at {api_url} stopped answering"
        )
    if trip.outcome == "not_this_install":
        return _cannot(
            f"the backend at {api_url} did not check the token against this install's "
            "account store, so it is probably a different install"
        )
    if trip.outcome == "issue_failed":
        return _cannot(f"this install's account store could not issue a token ({trip.message})")
    return _cannot(trip.message or f"the backend at {api_url} refused the sign-in check")


def _has_user_info(api_url: str) -> bool:
    try:
        parts = urlsplit(api_url)
        return parts.username is not None or parts.password is not None
    except ValueError:
        return True


async def _bounded(
    api_url: str,
    cli_config: Path,
    user_id: str,
    deadline: float,
    **seams: Any,
) -> HelperResult:
    """``sign_in`` under a deadline, cancelled cleanly on SIGTERM or SIGHUP
    (the caller ending it, the terminal going away).

    Cancelling lets the round trip's own cleanup revoke a token that was
    minted but not confirmed, which a plain process death would leave live.
    """

    task = asyncio.ensure_future(sign_in(api_url, cli_config, user_id, **seams))
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            loop.add_signal_handler(number, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # Windows, or not the main thread: the deadline still applies.
    try:
        return await asyncio.wait_for(task, timeout=deadline)
    except asyncio.TimeoutError:
        return _cannot(f"the sign-in check at {api_url} did not finish within {deadline:g} s")
    except asyncio.CancelledError:
        return _cannot("interrupted")


def run(
    api_url: str,
    cli_config: str | Path,
    user_id: str = "default",
    *,
    deadline: float = DEFAULT_DEADLINE_SECONDS,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    **seams: Any,
) -> int:
    """The command: print the token or the reason, return the exit status.

    Holds the contract's last line in one place: a token this run minted is
    either written to stdout whole, or revoked, whatever ended the run (an
    outcome, the deadline, a signal, an exception, a closed pipe).
    """

    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    config_path = Path(cli_config).expanduser()
    minted: list[str] = []
    handed_over = ""
    try:
        try:
            result = asyncio.run(
                _bounded(api_url, config_path, user_id, deadline, minted=minted, **seams)
            )
        except KeyboardInterrupt:
            result = _cannot("interrupted")
        if result.code == EXIT_OK:
            try:
                out.write(result.token + "\n")
                out.flush()
                handed_over = result.token
            except (OSError, ValueError) as exc:
                # Nobody received it. The interpreter flushes stdout again
                # at exit and would fail the same way: give it somewhere
                # harmless to write.
                _silence(out)
                result = _cannot(f"could not write the token ({type(exc).__name__})")
    finally:
        for token in minted:
            if token != handed_over:
                _revoke(token, user_id, config_path, seams.get("local_install"))
    if result.code != EXIT_OK:
        try:
            err.write(f"nymeria cli-token: {result.reason}\n")
            err.flush()
        except (OSError, ValueError):
            pass  # Nobody is listening on stderr either; the status still says it.
    return result.code


def _silence(stream: TextIO) -> None:
    """Point a broken standard output at the null device."""

    if stream is not sys.stdout:
        return
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, sys.stdout.fileno())
        os.close(null)
    except (OSError, ValueError):
        pass  # Best effort: the exit status is what the caller reads.


def _revoke(token: str, user_id: str, cli_config: Path, local_install: Any | None) -> None:
    from .transport.local_login import find_local_install

    try:
        install = local_install if local_install is not None else find_local_install(cli_config)
        accounts = install.accounts if install is not None else None
        if accounts is not None:
            accounts.revoke_token(token, user_id.strip() or "default")
    except Exception:  # noqa: BLE001 - best effort, as in the round trip itself.
        pass


__all__ = [
    "DEFAULT_DEADLINE_SECONDS",
    "EXIT_BACKEND_DOWN",
    "EXIT_CANNOT_SIGN_IN",
    "EXIT_OK",
    "HelperResult",
    "run",
    "sign_in",
]
