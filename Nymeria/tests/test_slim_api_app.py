"""Tests for slim-mode wiring inside ``create_api_app``."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.routing import Mount

from nymeria.core.accounts import AccountsRepo
from nymeria.triggers import api as api_module


class _FakeAgent:
    """Minimal stand-in for NymeriaAgent. Only fields the API touches."""

    def __init__(self, data_dir: Path) -> None:
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.settings = SimpleNamespace(llm_model="fake-model")
        self.thread_metadata_manager = SimpleNamespace()
        self.thread_config_manager = SimpleNamespace()
        self._synced = 0

    def sync_agent_tools(self) -> None:
        self._synced += 1


def _slim_settings(tmp_path: Path) -> Any:
    return SimpleNamespace(
        data_dir=tmp_path,
        nymeria_service_token=None,
        redis_enabled=False,
        redis_url=None,
        fcm_enabled=False,
        fcm_credentials_json=None,
        watchdog_enabled=True,
        watchdog_interval_minutes=1,
        todo_staleness_minutes=10,
        api_host="127.0.0.1",
        api_port=8000,
        api_docs_enabled=False,
        nymeria_debug=False,
        default_executor_max_workers=32,
        cors_origins_list=["http://localhost:1420"],
    )


def _patch_slim_mcp_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the real FastMCP session-manager lifecycle hook in tests.

    The session manager can only be ``run()`` once per FastMCP instance,
    and our tests construct multiple apps backed by the same module-level
    instance.  We unit-test the mount behavior here and rely on the smoke
    test (``python run.py slim`` + curl /mcp/) for the real
    session-manager path.
    """
    monkeypatch.setattr(
        api_module,
        "_register_slim_mcp_lifecycle",
        lambda app, fastmcp_app: None,
    )


def test_create_api_app_slim_mounts_mcp_before_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)

    monkeypatch.setattr(
        api_module,
        "_register_frontend_routes",
        lambda app, frontend_dir: None,
    )
    _patch_slim_mcp_lifecycle(monkeypatch)

    mounted = {"called": False}

    def _fake_factory(api_url=None, service_token=None):  # noqa: ANN001
        mounted["called"] = True
        mounted["api_url"] = api_url
        mounted["service_token"] = service_token

        async def _asgi(scope, receive, send):  # pragma: no cover - never called
            return

        return _asgi

    monkeypatch.setattr("nymeria.mcp_server.create_mcp_asgi_app", _fake_factory)

    agent = _FakeAgent(tmp_path)

    app = api_module.create_api_app(
        agent,
        slim_mode=True,
        slim_base_url="http://127.0.0.1:8000",
    )

    assert mounted["called"] is True
    assert mounted["api_url"] == "http://127.0.0.1:8000"
    assert isinstance(mounted["service_token"], str) and mounted["service_token"].startswith("nym_")

    mcp_routes = [r for r in app.routes if isinstance(r, Mount) and r.path == "/mcp"]
    assert len(mcp_routes) == 1, "slim mode must mount the MCP ASGI app at /mcp"


@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/mcp?session=1"])
def test_the_embedded_mcp_server_answers_at_the_bare_path_and_below_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """#660: a client config carries ``/mcp`` from the Docker shape, where it
    is the endpoint. The REAL web-UI routes stay registered here: their GET
    catch-all is what answered the bare POST with 405. No redirect either,
    because a client may not re-send its body or bearer across one."""
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    _patch_slim_mcp_lifecycle(monkeypatch)
    seen: list[dict[str, Any]] = []

    async def _fake_mcp(scope, receive, send):  # noqa: ANN001
        message = await receive()
        seen.append(
            {
                "method": scope["method"],
                "query": scope["query_string"],
                "auth": dict(scope["headers"]).get(b"authorization"),
                "body": message.get("body"),
            }
        )
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    monkeypatch.setattr(
        "nymeria.mcp_server.create_mcp_asgi_app", lambda **kwargs: _fake_mcp
    )
    app = api_module.create_api_app(
        _FakeAgent(tmp_path), slim_mode=True, slim_base_url="http://127.0.0.1:8000"
    )

    from fastapi.testclient import TestClient

    response = TestClient(app, follow_redirects=False).post(
        path, content=b'{"jsonrpc":"2.0"}', headers={"Authorization": "Bearer nym_t"}
    )

    assert (response.status_code, response.text) == (200, "mcp")
    assert seen == [
        {
            "method": "POST",
            "query": b"session=1" if "?" in path else b"",
            "auth": b"Bearer nym_t",
            "body": b'{"jsonrpc":"2.0"}',
        }
    ]


def test_the_bare_mcp_path_is_found_below_a_root_path_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Served under a prefix (``root_path``), the request path carries it."""
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    _patch_slim_mcp_lifecycle(monkeypatch)

    async def _fake_mcp(scope, receive, send):  # noqa: ANN001
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    monkeypatch.setattr(
        "nymeria.mcp_server.create_mcp_asgi_app", lambda **kwargs: _fake_mcp
    )
    app = api_module.create_api_app(
        _FakeAgent(tmp_path), slim_mode=True, slim_base_url="http://127.0.0.1:8000"
    )

    from fastapi.testclient import TestClient

    client = TestClient(app, root_path="/nym", follow_redirects=False)
    response = client.post("/nym/mcp", content=b"{}")

    assert (response.status_code, response.text) == (200, "mcp")


def test_a_path_that_only_starts_like_the_mcp_mount_does_not_reach_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    _patch_slim_mcp_lifecycle(monkeypatch)
    reached: list[str] = []

    async def _fake_mcp(scope, receive, send):  # noqa: ANN001
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    monkeypatch.setattr(
        "nymeria.mcp_server.create_mcp_asgi_app", lambda **kwargs: _fake_mcp
    )
    app = api_module.create_api_app(
        _FakeAgent(tmp_path), slim_mode=True, slim_base_url="http://127.0.0.1:8000"
    )

    from fastapi.testclient import TestClient

    response = TestClient(app, follow_redirects=False).post("/mcpx", content=b"{}")

    assert response.text != "mcp" and reached == []


def test_create_api_app_registers_no_watchdog_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The standalone watchdog lifecycle is gone (folded into the ticker).

    The stale-TODO sweep rides the agent's in-process Ticker
    (``core/watchdog_sweep.py``), so slim app construction must not
    register any watchdog startup/shutdown handlers or app.state attrs.
    """
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_module,
        "_register_frontend_routes",
        lambda app, frontend_dir: None,
    )
    _patch_slim_mcp_lifecycle(monkeypatch)

    async def _noop_asgi(scope, receive, send):  # pragma: no cover - never called
        return

    monkeypatch.setattr(
        "nymeria.mcp_server.create_mcp_asgi_app",
        lambda **kwargs: _noop_asgi,
    )

    agent = _FakeAgent(tmp_path)
    app = api_module.create_api_app(
        agent,
        slim_mode=True,
        slim_base_url="http://127.0.0.1:8000",
    )

    from fastapi.testclient import TestClient

    with TestClient(app):
        assert not hasattr(app.state, "slim_watchdog_worker")
        assert not hasattr(app.state, "slim_watchdog_task")
        assert not hasattr(app.state, "slim_watchdog_client")


def test_only_a_slim_app_starts_the_native_cliproxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLIPROXY_NATIVE is a slim feature: the slim app registers the startup
    hook (which itself checks the flag); the plain API app never does."""
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_module, "_register_frontend_routes", lambda app, frontend_dir: None
    )
    _patch_slim_mcp_lifecycle(monkeypatch)
    monkeypatch.setattr(
        "nymeria.mcp_server.create_mcp_asgi_app", lambda **kwargs: (lambda *a: None)
    )

    slim = api_module.create_api_app(
        _FakeAgent(tmp_path), slim_mode=True, slim_base_url="http://127.0.0.1:8000"
    )
    plain = api_module.create_api_app(_FakeAgent(tmp_path))

    def startup_names(app):
        return [getattr(fn, "__name__", "") for fn in app.router.on_startup]

    assert "_start_native_cliproxy" in startup_names(slim)
    assert "_start_native_cliproxy" not in startup_names(plain)


def test_child_teardown_is_the_apps_last_shutdown_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill the children AFTER the observe-hook drain, never before (#303).

    Both are shutdown handlers and they run in registration order. A hook's
    ``run_command`` child cut off mid-flight would make the drain above report
    a failure the teardown itself caused, so the teardown is registered last on
    purpose and this pins the order rather than the comment saying so.
    """
    settings = _slim_settings(tmp_path)
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_module, "_register_frontend_routes", lambda app, frontend_dir: None
    )
    _patch_slim_mcp_lifecycle(monkeypatch)

    app = api_module.create_api_app(_FakeAgent(tmp_path))

    names = [getattr(fn, "__name__", "") for fn in app.router.on_shutdown]
    assert "_terminate_child_processes" in names
    assert names.index("_terminate_child_processes") > names.index(
        "_drain_observe_hooks"
    )
