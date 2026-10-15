"""TUI-free CLIProxy login helpers shared by the wizard and headless setup.

The interactive CLIProxy branch (`steps/cliproxy.py`) and the non-interactive
path both drive the proxy's `/v0/management` API: list auth files, start and
complete OAuth, resolve the cpx- gatekeeper key. The pure parts live here so
the headless path never imports Textual; the step module re-imports them.

The management client never retries 401/403 (the proxy bans an IP after 5 bad
attempts), and the proxy's `/get-auth-status` never proves a login on its own
(v7.1 answers "ok" for unknown or expired sessions; v7.2+ forgets a completed
one after a minute), so every login is confirmed against `list_auth_files`
through `confirm_login_landed` before it is trusted.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.markup import escape

from ..cliproxy.catalog import CLIProxyProviderSpec, get_cliproxy_provider
from ..cliproxy.management_client import (
    CLIProxyAuthError,
    CLIProxyManagementClient,
    CLIProxyManagementError,
    CLIProxyUnreachable,
    CLIProxyUnsupported,
    SESSION_EXPIRY_GUARD_SECONDS,
    SESSION_OK_GUARD_SECONDS,
    active_login_entry,
    present_login_entry,
    auth_entry_matches_spec,
    confirm_login_landed,
    import_auth_file,
    login_account_label,
    resolve_or_mint_gatekeeper,
    device_code_instruction,
)
from .environment import browser_launch_blocked_reason
from .state import WizardState

logger = logging.getLogger(__name__)

LOGIN_POLL_INTERVAL_SECONDS = 2.0
# Poll no longer than the management client trusts a paste-less "ok" from a
# v7.1 proxy (SESSION_OK_GUARD_SECONDS): past that the confirm can only
# answer a relogin with the stale-session refusal, so the loop ends on the
# neutral session-expired message instead of an accusatory error.
LOGIN_TIMEOUT_SECONDS = SESSION_OK_GUARD_SECONDS
# Ceiling for a start that reports its own lifetime (a v7.2+ device code,
# up to 30 minutes for xAI): such a start proves a v7.2+ proxy, whose
# sessions live that long, so polling may follow the code's lifetime, but
# never past the expiry guard window.
DEVICE_LOGIN_TIMEOUT_CAP_SECONDS = SESSION_EXPIRY_GUARD_SECONDS


def login_timeout_seconds(expires_in: Optional[int]) -> float:
    """How long to poll a started login (start_oauth's ``expires_in``)
    before calling it expired.

    The code's own lifetime when the proxy reported one (capped), else
    LOGIN_TIMEOUT_SECONDS. Read at call time so tests can shrink it.
    """
    if expires_in and expires_in > 0:
        return float(min(expires_in, DEVICE_LOGIN_TIMEOUT_CAP_SECONDS))
    return LOGIN_TIMEOUT_SECONDS


def _browser_launch_blocked() -> bool:
    """Never auto-open a browser the user cannot see.

    SSH sessions (hermes-agent's signal set) plus the headless-host signals
    from setup.environment (container, no graphical session, no browser).
    The printed URL and the paste flow cover those hosts.
    """
    return bool(browser_launch_blocked_reason())


def management_credentials(state: WizardState) -> tuple[str, str]:
    """Effective (url, key) for driving the proxy from this machine.

    A blank key during a reconfigure means "keep the one on disk": it is read
    back from the located env file at use time (for the client only, never
    into the UI), mirroring the present-only secret policy.
    """
    url = (state.cliproxy_management_url or "").strip().rstrip("/")
    key = (state.cliproxy_management_key or "").strip()
    if url and key:
        return url, key
    if state.reconfigure and "CLIPROXY_MANAGEMENT_KEY" in state.present_env_keys:
        try:
            from dotenv import dotenv_values

            from .hydrate import _locate_config

            located = _locate_config(state)
            if located is not None:
                values = dotenv_values(str(located[0]))
                key = key or (values.get("CLIPROXY_MANAGEMENT_KEY") or "").strip()
                url = url or (values.get("CLIPROXY_MANAGEMENT_URL") or "").strip().rstrip("/")
        except OSError:
            # Unreadable env file: behave as not-configured; the endpoint
            # step asks for the values instead.
            pass
    return url, key


def make_management_client(state: WizardState) -> CLIProxyManagementClient | None:
    url, key = management_credentials(state)
    if not url or not key:
        return None
    return CLIProxyManagementClient(url, key)


async def verify_login_serves(
    client: CLIProxyManagementClient,
    spec: CLIProxyProviderSpec,
    *,
    model: str = "",
    api_key: str = "",
) -> tuple[str, str]:
    """``(verdict, detail)`` from ONE real completion through the proxy.

    The auth-file list (what "logged in" means everywhere else) keeps a
    revoked or expired token, and a GET /v1/models is answered from the
    proxy's own registry, so neither proves the subscription serves traffic
    (#101 entry 2). This is the backend's own check,
    ``api/routers/cliproxy.py::verify_cliproxy_credential`` (the
    ``/provider test`` probe with the cloak-skip identity and the billing
    block, gatekeeper read-only), not a second probe: raw-HTTP copies of that
    payload drift. Verdicts: ``ok``, ``auth_failed`` (401/403 upstream: log
    in again), ``inconclusive`` (quota window, transient, or anything else;
    never a reason to block). ``model`` defaults to the spec's default;
    ``api_key`` is the gatekeeper the run will write (else the proxy's own).

    The router is imported at call time (the setup package stays
    import-light, and the tests patch the probe on the settings router) and
    OFF the event loop: a cold import of the API layer takes about a second,
    which would freeze the TUI's keys mid-check.
    """
    try:
        module = await asyncio.to_thread(
            importlib.import_module, "nymeria.api.routers.cliproxy"
        )
        return await module.verify_cliproxy_credential(
            client, client.base_url, spec, model=model, api_key=api_key or None
        )
    except Exception as exc:  # noqa: BLE001 (a check must never crash setup)
        logger.debug("CLIProxy credential check failed", exc_info=True)
        return "inconclusive", str(exc) or type(exc).__name__


async def ensure_gatekeeper_key(
    state: WizardState, client: CLIProxyManagementClient
) -> None:
    """Fill `state.cliproxy_gatekeeper_key` from the proxy's api-keys list.

    Thin wizard-state wrapper over the shared
    `management_client.resolve_or_mint_gatekeeper` (also used by the REST
    apply-route fallback).
    """
    if state.cliproxy_gatekeeper_key.strip():
        return
    state.cliproxy_gatekeeper_key = await resolve_or_mint_gatekeeper(client)


async def ensure_claude_tool_prefix_disabled(client: CLIProxyManagementClient) -> None:
    """Keep tool_prefix_disabled true on every Claude auth file.

    Inert on v7 proxies, required if one is rolled back to v6.9.36. Raises
    `CLIProxyManagementError` on failure; callers treat it as best-effort
    hardening and never fail a completed login over it.
    """
    claude_spec = get_cliproxy_provider("claude")
    for entry in await client.list_auth_files():
        if claude_spec is not None and auth_entry_matches_spec(
            entry, claude_spec
        ):
            name = str(entry.get("name") or "")
            if name:
                await client.ensure_tool_prefix_disabled(name)


# --- headless (non-interactive) orchestration --------------------------------


def _start_paste_reader() -> "queue.Queue[str]":
    """Feed stripped stdin lines into a queue from a daemon thread.

    Module-level seam so tests can substitute a pre-filled queue. The thread
    is a daemon and is deliberately not run through the asyncio executor: a
    pending readline must never block process exit, and executor shutdown
    would wait on it.
    """
    lines: "queue.Queue[str]" = queue.Queue()

    def _read() -> None:
        try:
            for line in sys.stdin:
                lines.put(line.strip())
        except Exception:  # noqa: BLE001 (closed/odd stdin just ends the reader)
            pass

    threading.Thread(target=_read, daemon=True, name="cliproxy-login-stdin").start()
    return lines


async def _post_login_console(
    state: WizardState, client: CLIProxyManagementClient, spec: CLIProxyProviderSpec
) -> None:
    """Post-login hardening shared by the import and console-login paths."""
    if spec.id == "claude":
        try:
            await ensure_claude_tool_prefix_disabled(client)
        except CLIProxyManagementError as exc:
            # Best-effort hardening; never fail a completed login over it.
            logger.warning("tool_prefix_disabled fixup failed: %s", exc)
    state.cliproxy_logged_in = True


async def _import_auth_file(
    state: WizardState,
    client: CLIProxyManagementClient,
    spec: CLIProxyProviderSpec,
    console: Console,
    path: Path,
) -> bool:
    """Upload an auth-file JSON and confirm the proxy registered it as an
    active login (console adapter over the shared trust ladder,
    management_client.import_auth_file)."""
    if path.suffix.lower() != ".json":
        console.print(
            f"[red]--cliproxy-auth-file expects a .json auth file, got "
            f"{escape(path.name)}.[/red]"
        )
        return False
    try:
        content = path.read_bytes()
    except OSError as exc:
        console.print(f"[red]Cannot read {escape(str(path))}: {escape(str(exc))}[/red]")
        return False
    try:
        status, detail, account = await import_auth_file(
            client, spec, path.name, content
        )
    except ValueError as exc:
        console.print(f"[red]{escape(path.name)}: {escape(str(exc))}.[/red]")
        return False
    except CLIProxyManagementError as exc:
        console.print(f"[red]Auth-file upload failed: {escape(str(exc))}[/red]")
        return False
    if status != "ok":
        console.print(f"[red]{escape(detail)}[/red]")
        return False
    console.print(
        f"[green]Imported {escape(path.name)}:[/green] active {spec.label} "
        f"login{f' as {escape(account)}' if account else ''}."
    )
    await _post_login_console(state, client, spec)
    return True


# Shared with the wizard login step (setup/steps/cliproxy.py) so the two
# surfaces cannot drift. Both causes named: the usual self-clearing backoff,
# and the revoked login that presents identically (upstream 401 also marks
# the entry unavailable with a retry timer).
CLIPROXY_BACKOFF_NOTE = (
    "temporarily backing off; this usually clears on its own, but a revoked"
    " login shows the same way"
)


def _confirm_backoff_relogin() -> bool:
    """y/N prompt for forcing a fresh OAuth over a backing-off login.

    Without this escape a REVOKED credential (which presents as backing off)
    would be unfixable from the console path; the wizard's equivalent is
    Ctrl+R. EOF/closed stdin defaults to NO so scripted runs keep the skip.
    """
    try:
        answer = input(
            "Start a fresh login anyway (fixes a revoked login)? [y/N] "
        )
    except (EOFError, OSError):
        return False
    return answer.strip().casefold() in {"y", "yes"}


async def _login_console(
    state: WizardState,
    client: CLIProxyManagementClient,
    spec: CLIProxyProviderSpec,
    console: Console,
) -> bool:
    """Complete the OAuth login from a plain terminal (no TUI).

    Prints the login URL; browser flows read an optionally pasted redirect URL
    from stdin (the headless-host path), device flows print the user code and
    only poll. Which of the two is the proxy's call (start_oauth's flow), not
    the catalog's. Login state is confirmed against the auth-file list
    (confirm_login_landed) because the status endpoint alone proves nothing.
    """
    try:
        files = await client.list_auth_files()
    except CLIProxyManagementError as exc:
        console.print(f"[red]Cannot reach the proxy: {escape(str(exc))}[/red]")
        return False
    # PRESENT, not active (#149): a backing-off login must not auto-trigger
    # a fresh OAuth (the usual backoff clears on its own), but the console
    # keeps a y/N escape because a revoked login presents the same way.
    # The verify-step preflight below deliberately stays on the strict
    # active_login_entry: proving a credential SERVES is its whole job.
    entry = present_login_entry(files, spec)
    if entry is not None:
        account = login_account_label(entry)
        who = f" as {escape(account)}" if account else ""
        if entry.get("unavailable"):
            console.print(
                f"[yellow]Already logged in to {spec.label}{who}"
                f" ({CLIPROXY_BACKOFF_NOTE}).[/yellow]"
            )
            if not _confirm_backoff_relogin():
                await _post_login_console(state, client, spec)
                return True
            # Fall through to a fresh OAuth.
        else:
            console.print(
                f"[green]Already logged in to {spec.label}{who}.[/green]"
            )
            await _post_login_console(state, client, spec)
            return True

    try:
        started = await client.start_oauth(spec)
    except CLIProxyUnsupported:
        # No "upgrade the proxy" advice: the one target a current proxy
        # lacks (gemini-cli) was removed upstream, so newer is not the fix.
        console.print(
            f"[red]This proxy build does not offer a {spec.label} login; "
            "pick another subscription.[/red]"
        )
        return False
    except CLIProxyManagementError as exc:
        console.print(f"[red]Could not start the login: {escape(str(exc))}[/red]")
        return False

    console.print("\nOpen this URL to approve the login:")
    console.print(started["url"], markup=False, soft_wrap=True)
    pasted_lines: "queue.Queue[str] | None" = None
    if (started.get("flow") or spec.flow) == "device":
        code_line = device_code_instruction(started.get("user_code"))
        if code_line:
            console.print(code_line, markup=False)
        console.print(
            "Open the link above on any device and approve the login; setup "
            "polls until it completes."
        )
    else:
        if not _browser_launch_blocked():
            try:
                webbrowser.open(started["url"])
            except Exception as exc:  # noqa: BLE001 (best-effort; URL is printed)
                logger.debug("webbrowser.open failed: %s", exc)
        console.print(
            "Approve the login in your browser. If it ends on an unreachable "
            "localhost page, paste that page's full URL here and press Enter; "
            "otherwise just wait."
        )
        pasted_lines = _start_paste_reader()

    deadline = time.monotonic() + login_timeout_seconds(started.get("expires_in"))
    while time.monotonic() < deadline:
        if pasted_lines is not None:
            pasted = ""
            try:
                while True:
                    pasted = pasted_lines.get_nowait() or pasted
            except queue.Empty:
                pass  # queue drained; the latest non-empty paste wins
            if pasted:
                try:
                    await client.oauth_callback(spec, redirect_url=pasted)
                except CLIProxyAuthError as exc:
                    # A management-auth failure is never retried (the proxy
                    # bans the IP after 5); inviting a re-paste would burn
                    # the remaining budget.
                    console.print(
                        f"[red]{escape(str(exc))}[/red] Check "
                        "--cliproxy-management-key."
                    )
                    return False
                except CLIProxyManagementError as exc:
                    # Non-fatal: a mangled paste can be retried.
                    console.print(
                        f"[red]The proxy rejected the callback: "
                        f"{escape(str(exc))}[/red] Paste the full redirect URL "
                        "again."
                    )
        # confirm_login_landed is THE confirm-on-ok implementation (a bare
        # polled ok proves nothing; see management_client).
        try:
            status, detail = await confirm_login_landed(
                client, started["state"], spec
            )
        except CLIProxyManagementError as exc:
            console.print(
                f"[red]Lost contact with the proxy: {escape(str(exc))}[/red]"
            )
            return False
        if status == "ok":
            console.print(
                f"\n[green]Logged in to {spec.label}"
                f"{f' as {escape(detail)}' if detail else ''}.[/green]"
            )
            await _post_login_console(state, client, spec)
            return True
        if status == "error":
            console.print(
                f"[red]{escape(detail)}[/red]"
                if detail
                else "[red]The provider reported a login error; re-run "
                "--cliproxy-login to try again.[/red]"
            )
            return False
        await asyncio.sleep(LOGIN_POLL_INTERVAL_SECONDS)
    console.print(
        "[red]The login session expired; re-run --cliproxy-login "
        "to restart it.[/red]"
    )
    return False


async def _preflight(
    state: WizardState,
    client: CLIProxyManagementClient | None,
    spec: CLIProxyProviderSpec,
    console: Console,
    *,
    gatekeeper_available: bool,
) -> int:
    """Verify the proxy actually holds a login for the chosen provider.

    Returns 0 to proceed (verified, or unverifiable-but-survivable) and 2 on
    a fatal problem (no login, bad management secret, or an unreachable proxy
    the run still needs for the gatekeeper key).
    """
    if client is None:
        # Gatekeeper supplied without a management key: nothing to verify with.
        console.print(
            "[yellow]Cannot verify the subscription login without "
            "--cliproxy-management-key; continuing unverified.[/yellow]"
        )
        return 0
    try:
        files = await client.list_auth_files()
    except CLIProxyAuthError as exc:
        # Never retried: the proxy bans an IP after 5 bad management attempts.
        console.print(
            f"[red]{escape(str(exc))}[/red] Check --cliproxy-management-key."
        )
        return 2
    except CLIProxyUnreachable as exc:
        message = (
            f"Could not reach the proxy at {escape(client.base_url)} to verify "
            f"the login ({escape(str(exc))}). It may be a backend-facing URL "
            "this machine cannot reach; pass a host-reachable "
            "--cliproxy-management-url to verify."
        )
        if gatekeeper_available:
            console.print(f"[yellow]{message} Continuing unverified.[/yellow]")
            return 0
        console.print(
            f"[red]{message} Without it the gatekeeper key cannot be read or "
            "minted either.[/red]"
        )
        return 2
    except CLIProxyManagementError as exc:
        console.print(f"[red]Cannot reach the proxy: {escape(str(exc))}[/red]")
        return 2
    entry = active_login_entry(files, spec)
    if entry is None:
        console.print(
            f"[red]No active {spec.label} login on the proxy.[/red] Complete "
            "it with --cliproxy-login, import a saved auth file with "
            "--cliproxy-auth-file, or run `nymeria init` interactively. Pass "
            "--skip-llm-test to write the config anyway."
        )
        return 2
    account = login_account_label(entry)
    console.print(
        f"[green]Verified:[/green] {spec.label} login active"
        f"{f' as {escape(account)}' if account else ''}."
    )
    state.cliproxy_logged_in = True
    return 0


def prepare_headless_cliproxy(
    state: WizardState,
    *,
    console: Console,
    login: bool = False,
    auth_file: str | Path | None = None,
    strict: bool = True,
) -> int:
    """Headless CLIProxy preparation for `--non-interactive` runs.

    Validates the branch inputs against the post-hydrate state, optionally
    imports an auth file or runs a console OAuth login, verifies the chosen
    provider holds an active login on the proxy, and fills the gatekeeper key
    through the management API when it was not supplied. Returns 0 to proceed
    to finalize and 2 on a fatal error (message already printed); raises
    SystemExit for missing-flag errors, matching the runner's style.

    `strict=False` (a plain reconfigure of an already-routed install) turns a
    failed preflight into a warning instead of a failure: the run is editing
    something else and must not be blocked by a lapsed subscription login.
    """
    spec = get_cliproxy_provider(state.cliproxy_provider or "")
    if spec is None:
        raise SystemExit(
            "--cliproxy-provider is required with --non-interactive "
            "--auth-method cliproxy_oauth"
        )
    url, _key = management_credentials(state)
    if not url:
        raise SystemExit(
            "--cliproxy-management-url is required with "
            "--non-interactive --auth-method cliproxy_oauth"
        )
    from .finalize import cliproxy_key_env_override, gatekeeper_on_disk

    key_env = cliproxy_key_env_override(state)
    # A key on disk is the gatekeeper unless it is the vendor's own key (#431)
    # or another gateway's (#433): neither is a proxy bearer, so a gatekeeper
    # is read or minted instead.
    key_on_disk = gatekeeper_on_disk(state, key_env)
    gatekeeper_available = bool(state.cliproxy_gatekeeper_key.strip() or key_on_disk)
    client = make_management_client(state)
    if client is None and (login or auth_file):
        raise SystemExit(
            "--cliproxy-login and --cliproxy-auth-file need "
            "--cliproxy-management-key (or an existing install that recorded "
            "it) to drive the proxy's management API"
        )
    # A strict run is about the subscription route itself: finalize checks
    # the credential even with the gatekeeper on disk, and a rejection stops.
    state.cliproxy_verify_strict = strict
    if client is None and not gatekeeper_available:
        raise SystemExit(
            "--cliproxy-gatekeeper-key or --cliproxy-management-key is "
            "required with --non-interactive --auth-method cliproxy_oauth (a "
            "management key lets setup read or mint the cpx- gatekeeper key "
            "itself; --cliproxy-login or the interactive wizard completes the "
            "OAuth login)"
        )

    async def _run() -> int:
        assert spec is not None
        if auth_file is not None:
            assert client is not None
            if not await _import_auth_file(
                state, client, spec, console, Path(auth_file)
            ):
                return 2
        elif login:
            assert client is not None
            if not await _login_console(state, client, spec, console):
                return 2
        elif state.skip_llm_test:
            console.print("[yellow]Skipping the CLIProxy login preflight.[/yellow]")
        else:
            rc = await _preflight(
                state, client, spec, console,
                gatekeeper_available=gatekeeper_available,
            )
            if rc != 0:
                if strict:
                    return rc
                console.print(
                    "[yellow]Continuing anyway: this reconfigure leaves the "
                    "LLM route unchanged.[/yellow]"
                )
        if (
            client is not None
            and not state.cliproxy_gatekeeper_key.strip()
            and not key_on_disk
        ):
            try:
                await ensure_gatekeeper_key(state, client)
            except CLIProxyManagementError as exc:
                console.print(
                    f"[red]Could not read or mint a cpx- gatekeeper key "
                    f"through the management API: {escape(str(exc))}.[/red] "
                    "Pass --cliproxy-gatekeeper-key explicitly."
                )
                return 2
        return 0

    return asyncio.run(_run())


__all__ = [
    "DEVICE_LOGIN_TIMEOUT_CAP_SECONDS",
    "LOGIN_POLL_INTERVAL_SECONDS",
    "LOGIN_TIMEOUT_SECONDS",
    "active_login_entry",
    "device_code_instruction",
    "ensure_claude_tool_prefix_disabled",
    "ensure_gatekeeper_key",
    "login_account_label",
    "login_timeout_seconds",
    "make_management_client",
    "management_credentials",
    "prepare_headless_cliproxy",
]
