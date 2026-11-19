"""Shared fakes for the MCP OAuth suite (#539 to #542). Holds no tests.

Loopback HTTP is refused by the egress policy, so nothing here starts a real
server. Instead one :class:`FakeNet` answers at the three seams the feature
keeps for this: ``core.mcp_oauth._http`` (discovery, registration, refresh),
``core.mcp_manager.httpx_request_with_policy`` (the MCP JSON-RPC transport)
and ``core.oauth_callback_handler.httpx_request_with_policy`` (the code
exchange). Behind it sit a fake remote MCP server and a fake authorization
server that behave like the real thing (sessions bound to the token that
opened them, refresh-token rotation, paging) so the tests assert on what the
SERVER saw, not on calls the code under test made.

Named ``test_mcp_oauth_*`` only because the suite's file rule asks for that
prefix; it is imported by the sibling test files.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

MCP_URL = "https://mcp.notes.example/mcp"
ISSUER = "https://auth.notes.example"
AUTHZ = f"{ISSUER}/authorize"
TOKEN = f"{ISSUER}/token"
REGISTER = f"{ISSUER}/register"
PRM_URL = "https://mcp.notes.example/.well-known/oauth-protected-resource/mcp"
SERVER_ID = "notes"
PROVIDER = "mcp:notes"
PUBLIC_URL = "https://nymeria.example.test"
PUBLIC_CALLBACK = f"{PUBLIC_URL}/connect/credentials/oauth/callback"
LOCAL_CALLBACK = "http://localhost:8000/connect/credentials/oauth/callback"
# Deliberately NOT the client's own revision (2025-06-18): the header must
# carry what the server negotiated, not what the client asked for.
SERVER_PROTOCOL = "2025-03-26"
CHALLENGE = f'Bearer resource_metadata="{PRM_URL}", scope="notes:read"'


def response(
    status: int,
    *,
    json_body: Any = None,
    text: str = "",
    headers: Optional[dict[str, str]] = None,
    method: str = "GET",
    url: str = "https://fake.invalid/",
) -> httpx.Response:
    request = httpx.Request(method, url)
    if json_body is not None:
        return httpx.Response(status, json=json_body, headers=headers or {}, request=request)
    return httpx.Response(status, text=text, headers=headers or {}, request=request)


class FakeNet:
    """Routes ``(method, url)`` to handlers and records every request."""

    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], Callable[[dict], httpx.Response]] = {}
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def route(self, method: str, url: str, handler: Callable[[dict], httpx.Response]) -> None:
        self.handlers[(method.upper(), url)] = handler

    def json_route(self, method: str, url: str, body: Any, status: int = 200) -> None:
        self.route(method, url, lambda _call: response(status, json_body=body, method=method, url=url))

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers: dict[str, str] = {}
        client = kwargs.get("client")
        if client is not None:
            # What httpx itself would send: client defaults, then per-request.
            headers.update({k.lower(): v for k, v in client.headers.items()})
        headers.update({k.lower(): v for k, v in (kwargs.get("headers") or {}).items()})
        call = {
            "method": method.upper(),
            "url": url,
            "headers": headers,
            "json": kwargs.get("json"),
            "data": dict(kwargs.get("data") or {}),
            "follow_redirects": kwargs.get("follow_redirects"),
        }
        with self._lock:
            self.calls.append(call)
        handler = self.handlers.get((method.upper(), url))
        if handler is None:
            return response(404, text="not found", method=method, url=url)
        return handler(call)

    # ``core.mcp_oauth._http(method, url, **kwargs) -> response``
    def http(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return self.request(method, url, **kwargs)

    # ``httpx_request_with_policy(...) -> (response, redirect_chain, decision)``
    def policy(self, method: str, url: str, **kwargs: Any):
        return self.request(method, url, **kwargs), [], None

    def calls_to(self, url: str, method: Optional[str] = None) -> list[dict]:
        with self._lock:
            return [
                c for c in self.calls
                if c["url"] == url and (method is None or c["method"] == method.upper())
            ]

    def urls(self) -> list[str]:
        with self._lock:
            return [c["url"] for c in self.calls]


DEFAULT_TOOLS = [
    {
        "name": "search_notes",
        "description": "Search the user's notes",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
    }
]


class FakeMCPServer:
    """A streamable-HTTP MCP server. ``tokens`` maps accepted bearer tokens to
    the user they belong to; ``None`` means the server needs no auth."""

    def __init__(
        self,
        net: FakeNet,
        url: str = MCP_URL,
        *,
        tokens: Optional[dict[str, str]] = None,
        www_authenticate: str = CHALLENGE,
        tools: Optional[list[dict]] = None,
        page_size: Optional[int] = None,
        protocol: str = SERVER_PROTOCOL,
    ) -> None:
        self.url = url
        self.require_auth = tokens is not None
        self.tokens: dict[str, str] = dict(tokens or {})
        self.www_authenticate = www_authenticate
        self.tools = list(tools if tools is not None else DEFAULT_TOOLS)
        self.page_size = page_size
        self.protocol = protocol
        self.sessions: dict[str, str] = {}
        self.session_mismatches: list[dict] = []
        self.requests: list[dict] = []
        self.forbidden: dict[str, tuple[str, str]] = {}
        self.endless_pages: Optional[int] = None
        self.call_result: Callable[[str, dict, str], dict] = lambda name, args, user: {
            "content": [{"type": "text", "text": f"{name} for {user}: {json.dumps(args, sort_keys=True)}"}]
        }
        net.route("POST", url, self.handle)

    def rpc_requests(self, rpc_method: Optional[str] = None) -> list[dict]:
        return [r for r in self.requests if rpc_method is None or r["rpc"] == rpc_method]

    def handle(self, call: dict) -> httpx.Response:
        body = call["json"] or {}
        rpc = body.get("method")
        auth = call["headers"].get("authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        session = call["headers"].get("mcp-session-id")
        self.requests.append(
            {
                "rpc": rpc,
                "token": token,
                "session": session,
                "protocol": call["headers"].get("mcp-protocol-version"),
                "headers": call["headers"],
                "params": body.get("params"),
            }
        )
        if self.require_auth and token not in self.tokens:
            return response(
                401,
                json_body={"error": "invalid_token"},
                headers={"WWW-Authenticate": self.www_authenticate},
                method="POST",
                url=self.url,
            )
        if token in self.forbidden:
            text, www = self.forbidden[token]
            return response(
                403,
                text=text,
                headers={"WWW-Authenticate": www} if www else {},
                method="POST",
                url=self.url,
            )
        if session is not None and self.sessions.get(session) != token:
            self.session_mismatches.append({"session": session, "token": token, "rpc": rpc})
        user = self.tokens.get(token, "anonymous")
        if rpc == "notifications/initialized":
            return response(202, text="", method="POST", url=self.url)
        if rpc == "initialize":
            sid = f"sess-{len(self.sessions) + 1}"
            self.sessions[sid] = token
            return response(
                200,
                json_body={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "protocolVersion": self.protocol,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": sid},
                method="POST",
                url=self.url,
            )
        if rpc == "tools/list":
            cursor = int(((body.get("params") or {}).get("cursor")) or 0)
            if self.endless_pages is not None:
                result: dict[str, Any] = {"tools": [{"name": f"t{cursor}", "inputSchema": {}}]}
                if cursor + 1 < self.endless_pages:
                    result["nextCursor"] = str(cursor + 1)
            else:
                size = self.page_size or len(self.tools) or 1
                page = self.tools[cursor:cursor + size]
                result = {"tools": page}
                if cursor + size < len(self.tools):
                    result["nextCursor"] = str(cursor + size)
            return response(
                200,
                json_body={"jsonrpc": "2.0", "id": body.get("id"), "result": result},
                method="POST",
                url=self.url,
            )
        if rpc == "tools/call":
            params = body.get("params") or {}
            result = self.call_result(str(params.get("name") or ""), params.get("arguments") or {}, user)
            return response(
                200,
                json_body={"jsonrpc": "2.0", "id": body.get("id"), "result": result},
                method="POST",
                url=self.url,
            )
        return response(
            200,
            json_body={"jsonrpc": "2.0", "id": body.get("id"), "error": {"message": "no method"}},
            method="POST",
            url=self.url,
        )


class FakeAuthServer:
    """RFC 9728 + RFC 8414 metadata, RFC 7591 registration and a token endpoint
    that rotates refresh tokens (``rt-<user>-<n>`` becomes ``rt-<user>-<n+1>``
    and the access token ``at-<user>-<n+1>``)."""

    def __init__(
        self,
        net: FakeNet,
        *,
        mcp: Optional[FakeMCPServer] = None,
        prm: Optional[dict] = None,
        meta: Optional[dict] = None,
        registration: bool = True,
        local_redirects_only: bool = False,
    ) -> None:
        self.net = net
        # Fyxer's shape: dynamic registration refuses any redirect URI that is
        # not pre-approved, localhost or Raycast, with HTTP 400.
        self.local_redirects_only = local_redirects_only
        self.mcp = mcp
        self.prm = prm if prm is not None else {
            "resource": MCP_URL,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["notes:read", "notes:write"],
        }
        self.meta = meta if meta is not None else {
            "issuer": ISSUER,
            "authorization_endpoint": AUTHZ,
            "token_endpoint": TOKEN,
            "registration_endpoint": REGISTER if registration else "",
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }
        if not registration:
            self.meta.pop("registration_endpoint", None)
        self.registrations: list[dict] = []
        self.token_requests: list[dict] = []
        self.refresh_status = 200
        self.rotate = True
        self.before_token: Optional[Callable[[dict], None]] = None
        self.code_response: dict = {
            "access_token": "at-signin-1",
            "refresh_token": "rt-signin-1",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
        net.json_route("GET", PRM_URL, self.prm)
        net.json_route("GET", f"{ISSUER}/.well-known/oauth-authorization-server", self.meta)
        net.route("POST", REGISTER, self._register)
        net.route("POST", TOKEN, self._token)

    def _register(self, call: dict) -> httpx.Response:
        self.registrations.append(call["json"])
        uris = (call["json"] or {}).get("redirect_uris") or []
        if self.local_redirects_only and any(not u.startswith("http://localhost") for u in uris):
            bad = ", ".join(u for u in uris if not u.startswith("http://localhost"))
            return response(
                400,
                json_body={
                    "message": f"Invalid redirect_uris: {bad}. Only pre-approved URIs, "
                    "localhost, or Raycast URIs are allowed."
                },
                method="POST",
                url=REGISTER,
            )
        # A fresh id per registration, so a re-registration is observable.
        client_id = f"dcr-client-{len(self.registrations)}"
        return response(201, json_body={"client_id": client_id}, method="POST", url=REGISTER)

    def _token(self, call: dict) -> httpx.Response:
        form = dict(call["data"])
        self.token_requests.append(form)
        if self.before_token is not None:
            self.before_token(form)
        if form.get("grant_type") == "authorization_code":
            return response(200, json_body=self.code_response, method="POST", url=TOKEN)
        if self.refresh_status != 200:
            return response(
                self.refresh_status, json_body={"error": "invalid_grant"}, method="POST", url=TOKEN
            )
        old = str(form.get("refresh_token") or "")
        _rt, user, n = old.split("-")
        nxt = int(n) + 1
        access = f"at-{user}-{nxt}"
        if self.mcp is not None:
            self.mcp.tokens[access] = user
        body = {"access_token": access, "expires_in": 3600, "token_type": "Bearer"}
        if self.rotate:
            body["refresh_token"] = f"rt-{user}-{nxt}"
        return response(200, json_body=body, method="POST", url=TOKEN)

    def refreshes(self) -> list[dict]:
        return [r for r in self.token_requests if r.get("grant_type") == "refresh_token"]


# ---------------------------------------------------------------------------
# Environment: isolated vault, accounts, registry, manager, settings
# ---------------------------------------------------------------------------


@dataclass
class Env:
    tmp: Path
    net: FakeNet
    registry: Any
    manager: Any
    repo: Any
    settings: Any
    extras: dict = field(default_factory=dict)


def build_env(tmp_path: Path, monkeypatch: Any) -> Env:
    """Isolated stores plus the FakeNet wired at every HTTP seam.

    Every user-visible store is under ``tmp_path``; the process singletons
    (vault repo, MCP registry, MCP manager, prompt coordinator, refresh locks)
    are swapped for the test and restored by ``monkeypatch``.
    """
    from cryptography.fernet import Fernet

    import nymeria.config as config_mod
    import nymeria.core.auth_prompt_coordinator as coord_mod
    import nymeria.core.credential_vault as vault_mod
    from nymeria.config import get_settings
    from nymeria.core import mcp_manager, mcp_oauth, mcp_servers, oauth_callback_handler
    from nymeria.core.accounts import AccountsRepo

    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    settings = get_settings().model_copy(
        update={
            # ``data_dir`` is a property over this field: setting it directly
            # would leave every store pointed at the real data dir.
            "nymeria_data_dir": str(tmp_path),
            "nymeria_public_url": PUBLIC_URL,
            "api_port": 8000,
            "nymeria_published_api_port": None,
        }
    )
    assert settings.data_dir == tmp_path, "test settings must not reach the real data dir"
    import sys

    real_get_settings = config_mod.get_settings
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    # Modules that bound ``get_settings`` at import (mcp_runtime builds its
    # runtime dirs from it) would otherwise still reach the real data dir.
    for name, module in list(sys.modules.items()):
        if name.startswith("nymeria.") and getattr(module, "get_settings", None) is real_get_settings:
            monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(coord_mod, "_coordinator", None)

    accounts = AccountsRepo(tmp_path / "accounts.db")
    accounts.create_user("admin", "admin@example.com", "Admin", role="admin")
    accounts.create_user("alice", "alice@example.com", "Alice", role="user")
    accounts.create_user("bob", "bob@example.com", "Bob", role="user")
    repo = vault_mod.CredentialVaultRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(vault_mod, "_vault_repo", repo)

    monkeypatch.setattr(mcp_servers.MCPServerRegistry, "EXTERNAL_REFRESH_INTERVAL_SECONDS", 0.0)
    registry = mcp_servers.MCPServerRegistry(servers_dir=tmp_path / "mcp_servers")
    monkeypatch.setattr(mcp_servers, "_registry", registry)

    manager = mcp_manager.MCPServerManager()
    monkeypatch.setattr(mcp_manager, "_shared_mcp_manager", manager)
    monkeypatch.setattr(mcp_oauth, "_refresh_locks", {})
    monkeypatch.setattr(mcp_oauth, "_step_up_scopes", {})

    net = FakeNet()
    monkeypatch.setattr(mcp_oauth, "_http", net.http)
    monkeypatch.setattr(mcp_manager, "httpx_request_with_policy", net.policy)
    monkeypatch.setattr(mcp_manager, "validate_http_egress_url", lambda url, label=None: None)
    monkeypatch.setattr(oauth_callback_handler, "httpx_request_with_policy", net.policy)
    return Env(tmp=tmp_path, net=net, registry=registry, manager=manager, repo=repo, settings=settings)


def oauth_config(**overrides: Any) -> Any:
    from nymeria.tools.definitions.mcp_schema import MCPOAuthConfig

    values: dict[str, Any] = {
        "resource": MCP_URL,
        "issuer": ISSUER,
        "authorization_endpoint": AUTHZ,
        "token_endpoint": TOKEN,
        "registration_endpoint": REGISTER,
        "scopes": ["notes:read"],
        "registration": "dcr",
        "client_id": "dcr-client-1",
        "client_secret_ref": "",
        "redirect_uris": [PUBLIC_CALLBACK, LOCAL_CALLBACK],
    }
    values.update(overrides)
    return MCPOAuthConfig(**values)


def save_oauth_server(registry: Any, *, auth: Any = None, **overrides: Any) -> Any:
    """An approved (saved) OAuth server whose tool list is known."""
    from nymeria.tools.definitions.mcp_schema import MCPDiscoveredTool, MCPServerDefinition

    values: dict[str, Any] = {
        "id": SERVER_ID,
        "name": "Notes",
        "transport": "http",
        "url": MCP_URL,
        "auth": auth if auth is not None else oauth_config(),
        "install_status": "ready",
        "enabled": True,
        "discovered_tools": [
            MCPDiscoveredTool(
                name="search_notes",
                description="Search the user's notes",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            )
        ],
    }
    values.update(overrides)
    defn = MCPServerDefinition(**values)
    if "registered_tool_names" not in overrides:
        # What discover_tools records alongside the tool list.
        from nymeria.core.mcp_tool_names import registered_mcp_tool_names

        defn.registered_tool_names = registered_mcp_tool_names(defn, defn.discovered_tools)
    registry.save_server(defn)
    return defn


def iso_in(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat(timespec="seconds")


def seed_token(
    repo: Any,
    user: str,
    *,
    access: str,
    refresh: Optional[str] = None,
    expires_in: float = 3600,
    account_id: str = "default",
    provider: str = PROVIDER,
) -> Any:
    """A connected ``mcp:<id>`` vault row the way finalize leaves it."""
    secrets = {"access_token": access}
    if refresh:
        secrets["refresh_token"] = refresh
    expires = iso_in(expires_in)
    return repo.create_credential(
        owner_type="user",
        owner_user_id=user,
        name="Notes",
        provider=provider,
        kind="oauth_token",
        secret_fields=secrets,
        metadata={
            "provider_id": provider,
            "account_id": account_id,
            "email": "unknown",
            "expires_at": expires,
            "client_id": "dcr-client-1",
        },
        expires_at=expires,
        status="active",
        created_by_user_id=user,
    )


def secret(repo: Any, credential_id: str, field_name: str) -> str:
    return repo.get_secret_fields_for_test(credential_id, actor=repo.get_credential(credential_id).owner_user_id)[field_name]


def tool_for(registry: Any, raw_name: str = "search_notes", server_id: str = SERVER_ID) -> Any:
    from nymeria.core.mcp_tool_names import format_mcp_tool_name

    name = format_mcp_tool_name(server_id, raw_name)
    for tool in registry.get_all_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name} is not wrapped; have {[t.name for t in registry.get_all_tools()]}")


def call_as(tool: Any, user: Optional[str], args: Optional[dict] = None, thread: Optional[str] = None) -> str:
    """Invoke a wrapped MCP tool the way the graph does: the caller rides the
    runnable config, never the tool arguments."""
    import asyncio

    configurable: dict[str, Any] = {}
    if user is not None:
        configurable["user_id"] = user
        configurable["thread_id"] = thread or f"thread-{user}"
    return asyncio.run(tool.ainvoke(args or {"q": "x"}, config={"configurable": configurable}))
