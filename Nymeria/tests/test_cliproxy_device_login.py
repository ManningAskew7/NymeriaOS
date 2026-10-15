"""xAI/grok device-flow login across the command surfaces (CLIProxy v8.0.29).

From CLIProxy v7.2 the xai auth-url start is a device flow whose answer
carries ``flow: "device"``, ``user_code`` and ``expires_in`` (v8.0.29
``auth_files_provider_oauth.go`` RequestXAIToken). The management client
reports those (``tests/test_cliproxy_management_client.py``) and the REST
route passes them on (``tests/test_cliproxy_router.py``). This file covers
the remaining two hops:

- the in-process command facade twin (``CommandBackendClient``), which must
  return the same start fields as the route, the proxy's flow included;
- the ``/provider cliproxy`` chain, which must show the code on every
  render of the login rail and offer no paste step for a device flow.

Edges deliberately not repeated here: the flow and expires_in parsing
matrix (management-client tests) and the HTTP facade twin, which returns
the route's JSON untouched (``tests/test_command_service.py``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from cli_fixtures import run
from nymeria.api.routers import cliproxy as cliproxy_router_module
from nymeria.core import provider_setup
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandContext,
    CommandService,
    _CommandBackendUser,
)

DEVICE_START = {
    "url": "https://accounts.x.ai/device?user_code=WXYZ-1234",
    "state": "xai-1700000000",
    "flow": "device",
    "user_code": "WXYZ-1234",
    "expires_in": 1800,
}
CODE_LINE = "Code to enter if the page asks for one: WXYZ-1234"


@pytest.fixture(autouse=True)
def _clear_pending_logins():
    provider_setup._pending_cliproxy.clear()
    yield
    provider_setup._pending_cliproxy.clear()


# ── in-process facade twin ───────────────────────────────────────────────────


class _StartOnlyClient:
    """Stands in for CLIProxyManagementClient behind the in-process twin."""

    start_result: dict[str, Any] = {}

    def __init__(self, base_url: str, secret: str, **_kwargs: Any) -> None:
        self.base_url = base_url

    async def start_oauth(self, spec, *, project_id=None):
        return dict(type(self).start_result)


def _admin_backend() -> CommandBackendClient:
    return CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: SimpleNamespace(
            cliproxy_management_url="http://proxy.test:8317",
            cliproxy_management_key="cpm-secret",
        ),
    )


def test_in_process_start_carries_the_device_code(monkeypatch) -> None:
    monkeypatch.setattr(cliproxy_router_module, "CLIProxyManagementClient", _StartOnlyClient)
    monkeypatch.setattr(_StartOnlyClient, "start_result", dict(DEVICE_START))

    started = run(_admin_backend().cliproxy_oauth_start("grok"))

    # The same fields the REST route returns, so both TurnExecutor shapes
    # hand the chain the code.
    assert started == {
        "provider": "grok",
        "flow": "device",
        "url": "https://accounts.x.ai/device?user_code=WXYZ-1234",
        "state": "xai-1700000000",
        "user_code": "WXYZ-1234",
        "expires_in": 1800,
    }


def test_in_process_start_reports_the_proxys_flow(monkeypatch) -> None:
    """A v7.1 proxy serves grok as a browser flow; the catalog says device.
    The twin must report the proxy's answer, or the chain hides the paste
    step that login needs."""
    monkeypatch.setattr(cliproxy_router_module, "CLIProxyManagementClient", _StartOnlyClient)
    monkeypatch.setattr(
        _StartOnlyClient,
        "start_result",
        {
            "url": "https://auth.x.ai/authorize?state=s1",
            "state": "s1",
            "flow": "browser",
            "user_code": "",
            "expires_in": None,
        },
    )

    started = run(_admin_backend().cliproxy_oauth_start("grok"))

    assert started["flow"] == "browser"
    assert started["user_code"] == ""
    assert started["expires_in"] is None


# ── /provider cliproxy chain ─────────────────────────────────────────────────


class _ChainApi:
    """The facade methods the target, login and check steps call."""

    def __init__(self, start_result: dict[str, Any]) -> None:
        self.start_results = [dict(start_result)]
        self.calls: list[str] = []

    async def get_env_vars(self, *, user_id: str | None = None) -> dict[str, Any]:
        return {
            "entries": [
                {"name": "cliproxy_management_url", "is_set": True},
                {"name": "cliproxy_management_key", "is_set": True},
            ]
        }

    async def cliproxy_auth_files(
        self, provider: str | None = None, *, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append("auth_files")
        return []

    async def cliproxy_oauth_start(
        self, provider: str, *, user_id: str | None = None
    ) -> dict[str, Any]:
        self.calls.append("oauth_start")
        result = self.start_results[0]
        if len(self.start_results) > 1:
            self.start_results.pop(0)
        return {"provider": provider, **result}

    async def cliproxy_oauth_status(
        self, state: str, provider: str, *, user_id: str | None = None
    ) -> dict[str, Any]:
        self.calls.append("oauth_status")
        return {"status": "wait"}


def _run_chain(api: _ChainApi, command: str):
    return run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
                supports_forms=True,
            ),
            command,
            api=api,
        )
    )


def _tab_labels(result) -> list[str]:
    form = (result.data or {}).get("form")
    assert form is not None, result.markdown
    return [tab["label"] for tab in form["tabs"]]


def test_chain_login_rail_shows_the_device_code_on_every_render() -> None:
    api = _ChainApi(DEVICE_START)
    _run_chain(api, "/provider cliproxy grok")

    started = _run_chain(api, "/provider cliproxy login")
    assert CODE_LINE in started.markdown
    assert "https://accounts.x.ai/device?user_code=WXYZ-1234" in started.markdown
    # A device flow has nothing to paste.
    assert _tab_labels(started) == ["Target", "Status"]
    assert "/provider cliproxy paste" not in started.markdown

    # A later status check re-renders the rail from the stored record.
    checked = _run_chain(api, "/provider cliproxy check")
    assert "Still waiting" in checked.markdown
    assert CODE_LINE in checked.markdown
    pending = provider_setup.get_cliproxy_login("alice")
    assert pending is not None
    assert (pending.flow, pending.user_code) == ("device", "WXYZ-1234")


def test_chain_restart_never_reshows_a_previous_code() -> None:
    """A restart that comes back as a browser flow (no code) must not keep
    printing the earlier device code."""
    api = _ChainApi(DEVICE_START)
    api.start_results.append(
        {
            "flow": "browser",
            "url": "https://auth.x.ai/authorize?state=s2",
            "state": "s2",
            "user_code": "",
            "expires_in": None,
        }
    )
    _run_chain(api, "/provider cliproxy grok")
    assert CODE_LINE in _run_chain(api, "/provider cliproxy login").markdown

    restarted = _run_chain(api, "/provider cliproxy restart")

    assert "Code to enter" not in restarted.markdown
    assert _tab_labels(restarted) == ["Target", "Paste", "Status"]
    pending = provider_setup.get_cliproxy_login("alice")
    assert pending is not None and pending.user_code == ""


def test_chain_device_login_without_a_code_prints_no_code_line() -> None:
    """v7.1 kimi starts carry no user_code: the rail must not print an
    empty code line."""
    api = _ChainApi({"flow": "device", "url": "https://kimi.example/device", "state": "kmi-1"})
    _run_chain(api, "/provider cliproxy kimi")

    started = _run_chain(api, "/provider cliproxy login")

    assert "Code to enter" not in started.markdown
    assert _tab_labels(started) == ["Target", "Status"]


def _later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    import time

    base = time.monotonic()
    monkeypatch.setattr(provider_setup.time, "monotonic", lambda: base + seconds)


def test_chain_device_login_outlives_the_idle_ttl_until_its_code_expires(monkeypatch) -> None:
    """A device code lives 30 minutes: a user who approves after the 10-minute
    idle TTL must still find the login when they run check."""
    api = _ChainApi(DEVICE_START)
    _run_chain(api, "/provider cliproxy grok")
    _run_chain(api, "/provider cliproxy login")

    _later(monkeypatch, provider_setup.PENDING_SETUP_TTL_SECONDS + 300)
    assert provider_setup.get_cliproxy_login("alice") is not None


def test_chain_device_login_still_expires_after_its_code(monkeypatch) -> None:
    api = _ChainApi(DEVICE_START)
    _run_chain(api, "/provider cliproxy grok")
    _run_chain(api, "/provider cliproxy login")

    _later(monkeypatch, 1800 + provider_setup.PENDING_SETUP_TTL_SECONDS + 5)
    assert provider_setup.get_cliproxy_login("alice") is None


def test_chain_browser_login_keeps_the_idle_ttl(monkeypatch) -> None:
    api = _ChainApi({"flow": "browser", "url": "https://auth.example/a?state=s", "state": "s"})
    _run_chain(api, "/provider cliproxy grok")
    _run_chain(api, "/provider cliproxy login")

    _later(monkeypatch, provider_setup.PENDING_SETUP_TTL_SECONDS + 5)
    assert provider_setup.get_cliproxy_login("alice") is None


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -5, 0, True, "1800"])
def test_non_finite_or_non_positive_expires_in_is_ignored(value) -> None:
    from nymeria.cliproxy.management_client import _positive_int

    assert _positive_int(value) is None
