"""OAuth for remote MCP servers, with credentials per user (#539, #540).

A remote MCP server that answers 401 is signed in to by each user, with their
own account, through the same ``request_credential(kind="oauth", ...)`` flow the
native OAuth tools use. This module owns the MCP-specific halves:

- **Discovery** (``discover_authorization``), run when an admin's install or
  retry follows the server's 401: ``WWW-Authenticate resource_metadata`` (RFC
  9728), then the path-suffixed and root protected-resource metadata, then the
  authorization server's RFC 8414 / OpenID metadata in the MCP spec's order.
  The issuer must match, PKCE ``S256`` must be advertised (refused if absent,
  as the spec requires) and every fetch goes through the egress policy
  (``core/http_policy.py``: https only, private ranges and redirect hops
  checked, DNS pinned), because these URLs come from the remote server.
- **Client registration** (``prepare_server_oauth``): an admin-supplied
  pre-registered client, else RFC 7591 dynamic registration as a public PKCE
  client with this instance's two callbacks. The result is PINNED into the
  server definition (``MCPServerDefinition.auth``), which is part of the
  execution approval hash: a token endpoint is where a grant proof is sent,
  so it comes from an approved record, never from caller-writable data (root
  ``SECURITY.md`` 2.5).
- **Provider ids** ``mcp:<server id>``: ``config/oauth_providers.get_oauth_provider``
  resolves them here (``descriptor_for_provider``) from the APPROVED definition
  only, so start, ``/auth show`` restart, callback and refresh all fail closed
  for a server that is missing, unapproved or edited on disk.
- **Per-user tokens** (``get_access_token``): the calling user's vault row for
  ``mcp:<id>``, chosen with the same thread-bound, fail-closed account
  selection the Outlook tools use, refreshed before expiry (with RFC 8707
  ``resource``) under a per-credential lock, because some servers rotate
  refresh tokens. Nobody else's token is ever used for a call.
- **First connection** (``_post_connect``): the first successful sign-in
  discovers the server's tool list with that user's token, marks the server
  ready, and binds the tools to the requesting thread.

Not here: the JSON-RPC transport (``core/mcp_manager.py``, which asks this
module for a bearer per call) and the generic OAuth start/callback
(``core/oauth_start.py``, ``core/oauth_callback_handler.py``).
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

PROVIDER_PREFIX = "mcp:"
_HTTP_TIMEOUT_SECONDS = 20.0
_REFRESH_SKEW_SECONDS = 60.0
_MAX_METADATA_BYTES = 256 * 1024


# ---------------------------------------------------------------------------
# Errors and small types
# ---------------------------------------------------------------------------


class MCPOAuthSetupError(RuntimeError):
    """The server wants OAuth but its metadata cannot be used safely or at all."""


class MCPAuthRequired(RuntimeError):
    """The calling user has no usable connection to this server.

    ``str(exc)`` is written for the agent and names the next tool call.
    """

    def __init__(self, message: str, *, server_id: str = "") -> None:
        super().__init__(message)
        self.server_id = server_id


class MCPNeedsAuth(MCPAuthRequired):
    """Discovery found an OAuth server: the definition was saved ``needs_auth``
    with its endpoints pinned and a client registered. Not a failure: the
    install is done up to the user's own sign-in, which ``str(exc)`` names."""


def needs_auth_message(
    server_id: str, server_name: str, issuer: str, *, localhost_only: bool = False
) -> str:
    name = server_name or server_id
    paste_back = (
        " This service accepts only a localhost sign-in address: the sign-in page "
        "redirects to localhost, which will not load in a remote browser, and the "
        "user sends that address back as the request explains (paste-back)."
        if localhost_only
        else ""
    )
    return (
        f"[needs_auth] MCP server '{server_id}' is installed and requires each user to "
        f"sign in with their own {name} account (OAuth, authorization server {issuer}). "
        "Its tools appear after the first sign-in. Next step: "
        f'request_credential(kind="oauth", provider="{provider_id_for(server_id)}", '
        f'display_name="{name}") (credential-management kit); when the user has signed '
        "in, the tools are listed and bound to the requesting thread." + paste_back
    )


class MCPHTTPStatusError(RuntimeError):
    """An MCP HTTP request got a 4xx/5xx. Keeps the auth-relevant parts.

    A RuntimeError whose text is unchanged from the pre-OAuth client
    (``HTTP <status>: <body>``), so every existing ``except RuntimeError`` and
    every stored ``last_error`` reads the same.
    """

    def __init__(self, status: int, body: str, www_authenticate: str = "") -> None:
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body
        self.www_authenticate = www_authenticate


@dataclass(frozen=True)
class MCPCallPrincipal:
    """Who is making an MCP call: captured from the tool call's runnable config
    BEFORE the thread-pool hop (which does not carry context variables)."""

    user_id: str
    thread_id: Optional[str] = None


def provider_id_for(server_id: str) -> str:
    return f"{PROVIDER_PREFIX}{server_id}"


def server_id_from_provider(provider_id: Optional[str]) -> Optional[str]:
    raw = str(provider_id or "").strip().lower()
    if not raw.startswith(PROVIDER_PREFIX):
        return None
    server_id = raw[len(PROVIDER_PREFIX):].strip()
    return server_id or None


def connect_instruction(server_id: str, server_name: str, reason: str) -> str:
    """The agent-facing refusal for a call with no usable connection."""
    name = server_name or server_id
    return (
        f"[Error]: {reason} Each user signs in to {name} with their own account. "
        f'Connect it with request_credential(kind="oauth", provider="{provider_id_for(server_id)}", '
        f'display_name="{name}") (the credential-management kit covers the flow), '
        "then retry this call after the user has signed in."
    )


# ---------------------------------------------------------------------------
# HTTP (every request goes through the egress policy)
# ---------------------------------------------------------------------------


def _http(method: str, url: str, **kwargs: Any) -> Any:
    """One egress-policy request. Module-level so tests can script it."""
    from .http_policy import httpx_request_with_policy

    kwargs.setdefault("timeout", _HTTP_TIMEOUT_SECONDS)
    response, _chain, _decision = httpx_request_with_policy(method, url, **kwargs)
    return response


def _require_https(url: str, label: str) -> str:
    parts = urlsplit(str(url or "").strip())
    if parts.scheme != "https" or not parts.netloc:
        raise MCPOAuthSetupError(f"{label} must be an https URL (got {url!r}).")
    return urlunsplit(parts)


def _get_json(url: str, label: str) -> Optional[dict]:
    """GET ``url`` as JSON. ``None`` on 404/405 (try the next candidate)."""
    from .http_policy import HTTPPolicyRedirectLimit, HTTPPolicyViolation

    try:
        response = _http("GET", url, headers={"Accept": "application/json"})
    except (HTTPPolicyViolation, HTTPPolicyRedirectLimit) as exc:
        raise MCPOAuthSetupError(f"{label} at {url} is blocked by the egress policy: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - network failure, reported to the admin
        raise MCPOAuthSetupError(f"Could not fetch {label} from {url}: {exc}") from exc
    if response.status_code in (404, 405, 410):
        return None
    if response.status_code != 200:
        raise MCPOAuthSetupError(f"{label} at {url} answered HTTP {response.status_code}.")
    if len(response.content or b"") > _MAX_METADATA_BYTES:
        raise MCPOAuthSetupError(f"{label} at {url} is too large to be metadata.")
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise MCPOAuthSetupError(f"{label} at {url} is not JSON.") from exc
    if not isinstance(payload, dict):
        raise MCPOAuthSetupError(f"{label} at {url} is not a JSON object.")
    return payload


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def parse_www_authenticate(value: Optional[str]) -> dict[str, str]:
    """The auth-params of a ``Bearer`` challenge (lower-cased keys).

    Handles quoted values with commas and escaped quotes. Other schemes in the
    same header are ignored.
    """
    text = str(value or "")
    start = _bearer_scheme_end(text)
    if start < 0:
        return {}
    i = start
    params: dict[str, str] = {}
    n = len(text)
    while i < n:
        while i < n and text[i] in " ,\t":
            i += 1
        key_start = i
        while i < n and (text[i].isalnum() or text[i] in "_-"):
            i += 1
        key = text[key_start:i].strip().lower()
        while i < n and text[i] in " \t":
            i += 1
        if not key or i >= n or text[i] != "=":
            break  # next challenge scheme, or malformed
        i += 1
        while i < n and text[i] in " \t":
            i += 1
        if i < n and text[i] == '"':
            i += 1
            chars: list[str] = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    i += 1
                chars.append(text[i])
                i += 1
            i += 1  # closing quote
            params[key] = "".join(chars)
        else:
            value_start = i
            while i < n and text[i] not in ", \t":
                i += 1
            params[key] = text[value_start:i]
    return params


def _bearer_scheme_end(text: str) -> int:
    """Index just past a ``Bearer`` scheme token, or -1.

    The scheme must stand as its own token (start of header, or after a comma
    or whitespace, and followed by whitespace, a comma, or the end), outside
    any quoted string, so "bearer" inside another scheme's realm never counts.
    """
    n = len(text)
    i = 0
    in_quotes = False
    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_quotes = False
            i += 1
            continue
        if ch == '"':
            in_quotes = True
            i += 1
            continue
        if (
            text[i : i + 6].lower() == "bearer"
            and (i == 0 or text[i - 1] in " ,\t")
            and (i + 6 == n or text[i + 6] in " ,\t")
        ):
            return i + 6
        i += 1
    return -1


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def _resource_covers(resource: str, server_url: str) -> bool:
    """True when ``resource`` is ``server_url`` or a path-segment prefix of it."""
    base = resource.rstrip("/")
    url = server_url.rstrip("/")
    return url == base or url.startswith(base + "/")


def _require_public_endpoint(url: str, label: str) -> str:
    """Refuse an endpoint the API will call itself when it names a private,
    loopback or otherwise blocked host literal (the egress policy, without a
    DNS lookup; the live call still goes through the full DNS-pinned policy).
    """
    from .http_policy import validate_http_egress_url

    try:
        validate_http_egress_url(url, label=label, resolve_dns=False)
    except ValueError as exc:
        raise MCPOAuthSetupError(f"{label} is refused by the egress policy: {exc}") from exc
    return url


def _prm_candidates(server_url: str, header_url: Optional[str]) -> list[str]:
    parts = urlsplit(server_url)
    path = parts.path.rstrip("/")
    candidates = []
    if header_url:
        candidates.append(header_url)
    if path:
        candidates.append(f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{path}")
    candidates.append(f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource")
    seen: set[str] = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]


def _as_metadata_candidates(issuer: str) -> list[str]:
    """RFC 8414 then OpenID discovery, in the MCP spec's order."""
    parts = urlsplit(issuer)
    base = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if path:
        return [
            f"{base}/.well-known/oauth-authorization-server{path}",
            f"{base}/.well-known/openid-configuration{path}",
            f"{base}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{base}/.well-known/oauth-authorization-server",
        f"{base}/.well-known/openid-configuration",
    ]


def _same_issuer(a: str, b: str) -> bool:
    return str(a or "").rstrip("/") == str(b or "").rstrip("/")


def discover_authorization(server_url: str, www_authenticate: Optional[str]) -> dict[str, Any]:
    """Resolve a 401-ing MCP server's authorization setup, validated.

    Returns ``{resource, issuer, authorization_endpoint, token_endpoint,
    registration_endpoint, scopes}``. Raises :class:`MCPOAuthSetupError` with an
    admin-readable reason when anything is missing or unsafe.
    """
    server_url = _require_https(server_url, "The MCP server URL")
    challenge = parse_www_authenticate(www_authenticate)

    header_prm = challenge.get("resource_metadata") or None
    if header_prm:
        header_prm = _require_https(header_prm, "The resource_metadata URL")

    prm: Optional[dict] = None
    prm_url = ""
    for candidate in _prm_candidates(server_url, header_prm):
        prm = _get_json(candidate, "protected-resource metadata")
        if prm is not None:
            prm_url = candidate
            break
    if prm is None:
        raise MCPOAuthSetupError(
            "The server asked for authorization but publishes no protected-resource "
            "metadata (RFC 9728), so its authorization server cannot be found."
        )

    resource = str(prm.get("resource") or "").strip() or server_url
    resource = _require_https(resource, "The protected resource identifier")
    # RFC 9728 3.3: the metadata must describe THIS server. A resource on
    # another origin, or not a prefix of the server URL, is a mismatch.
    if _origin(resource) != _origin(server_url) or not _resource_covers(resource, server_url):
        raise MCPOAuthSetupError(
            f"The protected-resource metadata at {prm_url} names resource {resource}, "
            f"which does not cover {server_url}."
        )

    servers = prm.get("authorization_servers") or []
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise MCPOAuthSetupError(
            f"The protected-resource metadata at {prm_url} lists no authorization server."
        )
    issuer = _require_https(servers[0], "The authorization server")

    meta: Optional[dict] = None
    for candidate in _as_metadata_candidates(issuer):
        meta = _get_json(candidate, "authorization server metadata")
        if meta is not None:
            break
    if meta is None:
        raise MCPOAuthSetupError(
            f"The authorization server {issuer} publishes no OAuth or OpenID metadata."
        )
    if not _same_issuer(str(meta.get("issuer") or ""), issuer):
        raise MCPOAuthSetupError(
            f"The authorization server metadata names issuer {meta.get('issuer')!r}, "
            f"not {issuer}: refusing a metadata document for another issuer."
        )
    methods = meta.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise MCPOAuthSetupError(
            f"The authorization server {issuer} does not advertise PKCE S256 "
            "(code_challenge_methods_supported), which the MCP authorization spec requires."
        )
    grants = meta.get("grant_types_supported")
    if isinstance(grants, list) and grants and "authorization_code" not in grants:
        raise MCPOAuthSetupError(
            f"The authorization server {issuer} does not support the authorization_code grant."
        )

    authorization_endpoint = _require_https(
        str(meta.get("authorization_endpoint") or ""), "The authorization endpoint"
    )
    token_endpoint = _require_public_endpoint(
        _require_https(str(meta.get("token_endpoint") or ""), "The token endpoint"),
        "The token endpoint",
    )
    registration_endpoint = str(meta.get("registration_endpoint") or "").strip()
    if registration_endpoint:
        registration_endpoint = _require_public_endpoint(
            _require_https(registration_endpoint, "The registration endpoint"),
            "The registration endpoint",
        )

    scope_text = challenge.get("scope") or ""
    scopes = scope_text.split() if scope_text else []
    if not scopes:
        supported = prm.get("scopes_supported")
        if isinstance(supported, list):
            scopes = [str(s) for s in supported if isinstance(s, str) and s.strip()]

    return {
        "resource": resource,
        "issuer": issuer,
        "authorization_endpoint": authorization_endpoint,
        "token_endpoint": token_endpoint,
        "registration_endpoint": registration_endpoint,
        "scopes": scopes,
    }


# ---------------------------------------------------------------------------
# Client registration
# ---------------------------------------------------------------------------


def redirect_uris_for_instance(settings: Any = None) -> list[str]:
    """The callbacks this instance's OAuth flow can use (``core/oauth_start.py``):
    the public URL's, when set, and the localhost one (paste-back)."""
    from ..config.settings import browser_api_port
    from .oauth_start import _build_redirect_uri

    if settings is None:
        from ..config import get_settings

        settings = get_settings()
    uris: list[str] = []
    public = _build_redirect_uri(
        getattr(settings, "nymeria_public_url", None) or None,
        browser_api_port(settings),
        use_localhost=False,
    )
    if public:
        uris.append(public)
    local = _build_redirect_uri(None, browser_api_port(settings), use_localhost=True)
    if local and local not in uris:
        uris.append(local)
    return uris


def register_client(registration_endpoint: str, redirect_uris: list[str]) -> str:
    """RFC 7591 dynamic registration as a public PKCE client. Returns the client id."""
    from .http_policy import HTTPPolicyRedirectLimit, HTTPPolicyViolation

    body = {
        "client_name": "Nymeria",
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "application_type": "web",
    }
    try:
        response = _http(
            "POST",
            registration_endpoint,
            json=body,
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
    except (HTTPPolicyViolation, HTTPPolicyRedirectLimit) as exc:
        raise MCPOAuthSetupError(f"Client registration is blocked by the egress policy: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise MCPOAuthSetupError(f"Client registration failed: {exc}") from exc
    if response.status_code not in (200, 201):
        raise MCPOAuthSetupError(
            f"The authorization server refused client registration (HTTP "
            f"{response.status_code}): {(response.text or '')[:200]}"
        )
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise MCPOAuthSetupError("Client registration returned no JSON.") from exc
    client_id = str((payload or {}).get("client_id") or "").strip()
    if not client_id:
        raise MCPOAuthSetupError("Client registration returned no client_id.")
    return client_id


def _is_localhost_uri(uri: str) -> bool:
    return str(uri).startswith("http://localhost")


def register_client_for_instance(
    registration_endpoint: str, redirect_uris: list[str]
) -> tuple[str, list[str]]:
    """Register with every callback; if the server refuses them (HTTP 400),
    register again with the localhost callback alone.

    Some services (Fyxer) accept only pre-approved, localhost or Raycast
    redirect URIs from dynamic registration. A localhost-only client still
    works for a remote user: the sign-in redirects to localhost and the user
    hands the landing address back (paste-back, ``core/credential_requests.py``).
    Returns ``(client_id, the redirect URIs actually registered)``.
    """
    try:
        return register_client(registration_endpoint, redirect_uris), list(redirect_uris)
    except MCPOAuthSetupError as exc:
        local_only = [u for u in redirect_uris if _is_localhost_uri(u)]
        if "(HTTP 400)" not in str(exc) or not local_only or local_only == list(redirect_uris):
            raise
        logger.info(
            "MCP OAuth: %s refused the public callback; registering the localhost one only",
            registration_endpoint,
        )
        return register_client(registration_endpoint, local_only), local_only


def _redirects_current(registered: list[str], instance: list[str]) -> bool:
    """Is a client registered with ``registered`` still right for this instance?

    True when it carries every current callback, or exactly the current
    localhost one (a service that refused the public callback)."""
    have = set(registered or [])
    if have == set(instance):
        return True
    local = {u for u in instance if _is_localhost_uri(u)}
    return bool(local) and have == local


def prepare_server_oauth(
    server_url: str,
    www_authenticate: Optional[str],
    *,
    client_id: str = "",
    client_secret_ref: str = "",
    settings: Any = None,
) -> Any:
    """Discover and register: the ``MCPOAuthConfig`` to pin on the definition.

    A ``client_id`` supplied by the admin (a pre-registered app, which GitHub
    and Asana require) is used as is; otherwise the server must offer dynamic
    registration.
    """
    from ..tools.definitions.mcp_schema import MCPOAuthConfig

    found = discover_authorization(server_url, www_authenticate)
    redirect_uris = redirect_uris_for_instance(settings)
    if client_id.strip():
        registration = "preregistered"
        final_client_id = client_id.strip()
    elif found["registration_endpoint"]:
        registration = "dcr"
        final_client_id, redirect_uris = register_client_for_instance(
            found["registration_endpoint"], redirect_uris
        )
    else:
        raise MCPOAuthSetupError(
            f"The authorization server {found['issuer']} offers no dynamic client "
            "registration. An admin registers an OAuth app with the service "
            f"(redirect URIs: {', '.join(redirect_uris)}) and installs over the REST "
            "API: POST /mcp-servers/install (or /mcp-servers/{id}/retry for a saved "
            "draft) with oauth_client_id and, if one was issued, oauth_client_secret. "
            "The manage_mcp tool takes neither."
        )
    return MCPOAuthConfig(
        resource=found["resource"],
        issuer=found["issuer"],
        authorization_endpoint=found["authorization_endpoint"],
        token_endpoint=found["token_endpoint"],
        registration_endpoint=found["registration_endpoint"],
        scopes=found["scopes"],
        registration=registration,
        client_id=final_client_id,
        client_secret_ref=client_secret_ref,
        redirect_uris=redirect_uris,
    )


def probe_www_authenticate(server_url: str) -> str:
    """The ``WWW-Authenticate`` header an unauthenticated ``initialize`` gets.

    Empty when the server does not answer 401 (or the probe fails); discovery
    then falls back to the well-known metadata locations.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "nymeria", "version": "1"},
        },
    }
    try:
        response = _http(
            "POST",
            server_url,
            json=body,
            headers={"Accept": "application/json, text/event-stream"},
            follow_redirects=False,
        )
    except Exception:  # noqa: BLE001
        logger.debug("MCP OAuth probe of %s failed", server_url, exc_info=True)
        return ""
    if getattr(response, "status_code", 0) != 401:
        return ""
    return str(response.headers.get("WWW-Authenticate") or "")


_PINNED_FIELDS = (
    "resource",
    "issuer",
    "authorization_endpoint",
    "token_endpoint",
    "registration_endpoint",
)


def refresh_pinned_oauth(
    server_url: str, current: Any, *, trusted: bool, settings: Any = None
) -> tuple[Any, str]:
    """Re-run discovery for a server that already has ``auth`` pinned.

    ``trusted`` says whether ``current`` is what an admin approved (the
    definition passes its execution gate). Returns ``(auth, note)``.

    Trusted: ``auth`` is ``current`` itself when nothing security-relevant
    changed (scopes alone are refreshed); otherwise endpoints come from the
    LIVE server, a dynamically registered client is registered again, and a
    pre-registered client keeps its id and secret (the admin updates the
    app's redirect list at the service).

    Untrusted (edited on disk since the last admin save): nothing in
    ``current`` is reused, not even the client id. The live server must offer
    dynamic registration and a fresh client is registered; otherwise
    :class:`MCPOAuthSetupError`. Also raised when the live setup is unusable.
    """
    from ..tools.definitions.mcp_schema import MCPOAuthConfig

    found = discover_authorization(server_url, probe_www_authenticate(server_url) or None)
    redirect_uris = redirect_uris_for_instance(settings)
    if not trusted:
        if not found["registration_endpoint"]:
            raise MCPOAuthSetupError(
                "its sign-in setup was changed outside an admin save, and the service "
                "offers no dynamic client registration to replace it; an admin "
                "reinstalls the server over the REST API (POST /mcp-servers/install "
                "with oauth_client_id)."
            )
        fresh_id, accepted = register_client_for_instance(
            found["registration_endpoint"], redirect_uris
        )
        rebuilt = MCPOAuthConfig(
            resource=found["resource"],
            issuer=found["issuer"],
            authorization_endpoint=found["authorization_endpoint"],
            token_endpoint=found["token_endpoint"],
            registration_endpoint=found["registration_endpoint"],
            scopes=found["scopes"],
            registration="dcr",
            client_id=fresh_id,
            client_secret_ref="",
            redirect_uris=accepted,
        )
        return rebuilt, (
            "sign-in setup rebuilt from the live server and a new client registered "
            "(the stored one did not match its approval); users sign in again"
        )
    endpoints_same = all(found[f] == getattr(current, f) for f in _PINNED_FIELDS)
    redirects_same = _redirects_current(list(current.redirect_uris or []), redirect_uris)
    if endpoints_same and redirects_same:
        if list(found["scopes"]) != list(current.scopes):
            updated = current.model_copy(update={"scopes": list(found["scopes"])})
            return updated, "scopes refreshed"
        return current, ""
    if current.registration == "preregistered":
        client_id = current.client_id
        note = "sign-in endpoints re-pinned from the live server"
        if not redirects_same:
            note += (
                "; this instance's redirect URIs changed, so update the OAuth app at the "
                f"service to allow: {', '.join(redirect_uris)}"
            )
    elif found["registration_endpoint"]:
        client_id, redirect_uris = register_client_for_instance(
            found["registration_endpoint"], redirect_uris
        )
        note = "sign-in endpoints re-pinned and a new client registered; users sign in again"
    else:
        raise MCPOAuthSetupError(
            f"The authorization server {found['issuer']} no longer offers dynamic client "
            "registration; reinstall with a pre-registered client id."
        )
    auth = MCPOAuthConfig(
        resource=found["resource"],
        issuer=found["issuer"],
        authorization_endpoint=found["authorization_endpoint"],
        token_endpoint=found["token_endpoint"],
        registration_endpoint=found["registration_endpoint"],
        scopes=found["scopes"],
        registration=current.registration,
        client_id=client_id,
        client_secret_ref=current.client_secret_ref if current.registration == "preregistered" else "",
        redirect_uris=redirect_uris,
    )
    return auth, note


# ---------------------------------------------------------------------------
# Provider descriptors (``mcp:<server id>``)
# ---------------------------------------------------------------------------


def _approved_oauth_server(server_id: str) -> Any:
    """The live definition when it is approved and OAuth, else ``None``."""
    from .mcp_execution_gate import mcp_execution_gate
    from .mcp_servers import get_mcp_server_registry

    try:
        defn = get_mcp_server_registry().get_server(server_id)
    except Exception:
        logger.warning("MCP OAuth: registry lookup failed for %s", server_id, exc_info=True)
        return None
    if defn is None or defn.auth is None or defn.transport != "http":
        return None
    if mcp_execution_gate(defn):
        return None
    return defn


def _client_config(defn: Any) -> dict[str, str]:
    auth = defn.auth
    secret = ""
    if auth.client_secret_ref:
        from .credential_vault import SYSTEM_ACTOR
        from .secret_interpolation import resolve_env_and_credential_refs

        secret = resolve_env_and_credential_refs(
            auth.client_secret_ref,
            actor=SYSTEM_ACTOR,
            target_type="mcp_server",
            target_id=defn.id,
            missing_env="empty",
        )
    return {
        "client_id": auth.client_id,
        "client_secret": secret,
        "auth_uri": auth.authorization_endpoint,
    }


# Step-up scopes (spec: a 403 ``insufficient_scope`` names the scopes a call
# needs; the client re-authorizes with the union). Kept in memory per server
# and token endpoint, OUTSIDE the approved definition: the server can only
# widen what the user is ASKED to grant at its own authorization server, never
# what is granted, so it needs no re-approval. A restart forgets them; the next
# 403 records them again.
_MAX_STEP_UP_SCOPES = 20
_SCOPE_TOKEN = re.compile(r"^[\x21\x23-\x5B\x5D-\x7E]{1,128}$")  # RFC 6749 3.3
_step_up_scopes: dict[tuple[str, str], list[str]] = {}
_step_up_guard = threading.Lock()


def record_step_up_scopes(server_id: str, token_endpoint: str, scope_text: str) -> list[str]:
    """Remember scopes a server demanded in an ``insufficient_scope`` challenge.

    Returns the scopes recorded for that server so far. Malformed scope tokens
    are dropped; at most ``_MAX_STEP_UP_SCOPES`` are kept per server.
    """
    key = (str(server_id), str(token_endpoint))
    wanted = [t for t in str(scope_text or "").split() if _SCOPE_TOKEN.match(t)]
    with _step_up_guard:
        current = _step_up_scopes.setdefault(key, [])
        for token in wanted:
            if token not in current and len(current) < _MAX_STEP_UP_SCOPES:
                current.append(token)
        return list(current)


def note_insufficient_scope(server_id: str, scope_text: str) -> None:
    """Record a 403 ``insufficient_scope`` challenge for the next sign-in.

    Only for an approved OAuth server; anything else is ignored (best effort:
    the caller still returns the reconnect instruction either way).
    """
    try:
        defn = _approved_oauth_server(server_id)
    except Exception:  # noqa: BLE001
        logger.debug("step-up scope lookup failed for %s", server_id, exc_info=True)
        return
    if defn is None or defn.auth is None:
        return
    record_step_up_scopes(defn.id, defn.auth.token_endpoint, scope_text)


def _scopes_with_step_up(server_id: str, auth: Any) -> tuple[str, ...]:
    with _step_up_guard:
        extra = list(_step_up_scopes.get((str(server_id), str(auth.token_endpoint)), ()))
    scopes = list(auth.scopes)
    scopes.extend(t for t in extra if t not in scopes)
    return tuple(scopes)


def descriptor_for_provider(provider_id: Optional[str]) -> Any:
    """An ``OAuthProviderDescriptor`` for ``mcp:<id>``, or ``None``.

    Built fresh from the approved definition on every lookup, so a server that
    is deleted, disabled from OAuth, or edited on disk stops resolving at once.
    """
    from ..config.oauth_providers import OAuthProviderDescriptor

    server_id = server_id_from_provider(provider_id)
    if not server_id:
        return None
    defn = _approved_oauth_server(server_id)
    if defn is None:
        return None
    auth = defn.auth
    resource = {"resource": auth.resource}
    return OAuthProviderDescriptor(
        provider_id=provider_id_for(defn.id),
        display_name=defn.name or defn.id,
        auth_uri=auth.authorization_endpoint,
        token_uri=auth.token_endpoint,
        userinfo_uri="",
        scopes=_scopes_with_step_up(defn.id, auth),
        supported_flows=frozenset({"auth_code"}),
        default_flow="auth_code",
        uses_pkce=True,
        extra_authorize_params=dict(resource),
        extra_token_params=dict(resource),
        account_id_strategy="token_claims",
        client_config_resolver=lambda: _client_config(defn),
        egress_policy=True,
        allowed_redirect_uris=tuple(auth.redirect_uris),
        post_connect_hook=_post_connect,
        notes=(
            f"MCP server {defn.name or defn.id} ({defn.url}). Each user signs in "
            "with their own account; the tokens are used only for that user's calls."
        ),
    )


# ---------------------------------------------------------------------------
# Identity from the token response (no userinfo endpoint in MCP)
# ---------------------------------------------------------------------------


def _jwt_claims(token: Any) -> dict:
    """The payload of a JWT, UNVERIFIED. Labels only, never an authorization input."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        segment = token.split(".")[1]
        padded = segment + "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except Exception:  # noqa: BLE001
        return {}
    return claims if isinstance(claims, dict) else {}


def identity_from_token_data(token_data: dict) -> tuple[str, str, Optional[str]]:
    """``(email, display_name, subject)`` from an ``id_token`` or a JWT access
    token. ``("unknown", "Unknown User", None)`` when neither carries any."""
    for token in (token_data.get("id_token"), token_data.get("access_token")):
        claims = _jwt_claims(token)
        if not claims:
            continue
        sub = claims.get("sub")
        email = claims.get("email") or claims.get("preferred_username") or ""
        name = claims.get("name") or email or ""
        if sub or email:
            return (
                str(email) if email else "unknown",
                str(name) if name else "Unknown User",
                str(sub) if sub else None,
            )
    return "unknown", "Unknown User", None


# ---------------------------------------------------------------------------
# Per-user access tokens
# ---------------------------------------------------------------------------

_refresh_locks: dict[str, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def _lock_for(credential_id: str) -> threading.Lock:
    with _refresh_locks_guard:
        lock = _refresh_locks.get(credential_id)
        if lock is None:
            lock = threading.Lock()
            _refresh_locks[credential_id] = lock
        return lock


def _cache_filename(server_id: str) -> str:
    # The vault holds MCP tokens; the legacy file half of the resolver is never
    # written for them, but it needs a filesystem-safe name (no ":").
    return f"mcp_{server_id}.json"


def _resolve_source(server_id: str, user_id: str, thread_id: Optional[str]) -> Any:
    from ..tools.auth_cache_utils import resolve_oauth_cache

    return resolve_oauth_cache(
        user_id,
        provider_id_for(server_id),
        cache_filename=_cache_filename(server_id),
        thread_id=thread_id,
    )


def _refresh_grant(defn: Any, account: dict) -> dict:
    """POST a refresh grant to the PINNED token endpoint. Returns the token JSON.

    Raises :class:`MCPAuthRequired` when the grant is refused (revoked,
    expired, rotated elsewhere) and RuntimeError on a transport failure.
    """
    from .http_policy import HTTPPolicyRedirectLimit, HTTPPolicyViolation

    refresh_token = str(account.get("refresh_token") or "")
    if not refresh_token:
        raise MCPAuthRequired(
            connect_instruction(
                defn.id,
                defn.name,
                f"The {defn.name or defn.id} sign-in has expired and the server issued "
                "no refresh token.",
            ),
            server_id=defn.id,
        )
    client = _client_config(defn)
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client["client_id"],
        "resource": defn.auth.resource,
    }
    if client.get("client_secret"):
        data["client_secret"] = client["client_secret"]
    try:
        response = _http(
            "POST",
            defn.auth.token_endpoint,
            data=data,
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
    except (HTTPPolicyViolation, HTTPPolicyRedirectLimit) as exc:
        raise RuntimeError(f"token refresh blocked by the egress policy: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"token refresh failed: {exc}") from exc
    if response.status_code in (400, 401):
        raise MCPAuthRequired(
            connect_instruction(
                defn.id,
                defn.name,
                f"The {defn.name or defn.id} sign-in was revoked or has expired "
                f"(refresh refused, HTTP {response.status_code}).",
            ),
            server_id=defn.id,
        )
    if response.status_code != 200:
        raise RuntimeError(f"token refresh answered HTTP {response.status_code}")
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("token refresh returned no JSON") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise RuntimeError("token refresh returned no access_token")
    return payload


def get_access_token(
    server_id: str,
    principal: MCPCallPrincipal,
    *,
    account_id: Optional[str] = None,
    force_refresh: bool = False,
    stale_token: Optional[str] = None,
) -> tuple[str, str]:
    """``(account_id, access_token)`` for ``principal`` on ``server_id``.

    ``force_refresh`` (after a 401) refreshes unless another call already
    replaced ``stale_token``. Raises :class:`MCPAuthRequired` with the
    agent-facing next step when the user has no usable connection.
    """
    from ..tools.auth_cache_utils import OAuthAccountSelectionError, select_oauth_account

    defn = _approved_oauth_server(server_id)
    if defn is None:
        raise MCPAuthRequired(
            f"[Error]: MCP server '{server_id}' has no approved sign-in configuration. "
            "An admin re-runs its install (manage_mcp retry) to approve it.",
            server_id=server_id,
        )
    if not principal.user_id:
        raise MCPAuthRequired(
            f"[Error]: MCP server '{server_id}' needs the calling user's own sign-in, "
            "and this call carries no user.",
            server_id=server_id,
        )

    def _select() -> tuple[Any, str, dict]:
        try:
            source = _resolve_source(server_id, principal.user_id, principal.thread_id)
            chosen_id, chosen = select_oauth_account(
                source.accounts,
                account_id,
                thread_id=principal.thread_id,
                thread_bound=source.thread_bound,
                provider_label=defn.name or server_id,
            )
        except OAuthAccountSelectionError as exc:
            if "No authenticated" in str(exc):
                raise MCPAuthRequired(
                    connect_instruction(
                        server_id,
                        defn.name,
                        f"You have not connected {defn.name or server_id} yet.",
                    ),
                    server_id=server_id,
                ) from exc
            raise MCPAuthRequired(f"[Error]: {exc}", server_id=server_id) from exc
        return source, chosen_id, chosen

    source, chosen_id, account = _select()
    token = str(account.get("access_token") or "")
    expires_at = float(account.get("expires_at") or 0)
    fresh = bool(token) and (not expires_at or expires_at - time.time() > _REFRESH_SKEW_SECONDS)
    if fresh and not force_refresh:
        return chosen_id, token

    credential_id = str(account.get("_vault_credential_id") or f"{principal.user_id}:{chosen_id}")
    with _lock_for(credential_id):
        # Another call may have refreshed while this one waited: re-read.
        source, chosen_id, account = _select()
        token = str(account.get("access_token") or "")
        expires_at = float(account.get("expires_at") or 0)
        replaced = bool(stale_token) and token and token != stale_token
        still_fresh = bool(token) and (
            not expires_at or expires_at - time.time() > _REFRESH_SKEW_SECONDS
        )
        if replaced or (still_fresh and not force_refresh):
            return chosen_id, token

        payload = _refresh_grant(defn, account)
        account["access_token"] = str(payload["access_token"])
        if payload.get("refresh_token"):
            account["refresh_token"] = str(payload["refresh_token"])
        expires_in = int(payload.get("expires_in") or 3600)
        account["expires_at"] = time.time() + max(0, expires_in)
        scope = payload.get("scope")
        if isinstance(scope, str) and scope.strip():
            account["scopes"] = scope.split()
        source.cache.setdefault("accounts", {})[chosen_id] = account
        source.persist(source.cache)
        return chosen_id, account["access_token"]


# ---------------------------------------------------------------------------
# First connection: discover the tool list, bind it to the requesting thread
# ---------------------------------------------------------------------------


def _post_connect(user_id: str, account_id: str, thread_id: Optional[str], provider_id: str) -> Optional[str]:
    """Runs after a user's ``mcp:<id>`` sign-in is stored. Returns a message for
    the requesting thread (or ``None``). Never raises."""
    from .mcp_servers import get_mcp_server_registry

    server_id = server_id_from_provider(provider_id)
    if not server_id:
        return None
    registry = get_mcp_server_registry()
    defn = registry.get_server(server_id)
    if defn is None:
        return None
    # Discovery below SAVES the definition, which re-stamps its approval. A
    # sign-in (any user) must never approve a definition edited on disk since
    # an admin last saved it, so re-check the gate first and touch nothing if
    # it fails.
    if _approved_oauth_server(server_id) is None:
        return (
            f"Signed in, but {defn.name or server_id} is not approved to run in its "
            "current form; an admin must retry the install."
        )
    principal = MCPCallPrincipal(user_id=user_id, thread_id=thread_id)
    discovered_now = False
    if defn.install_status == "needs_auth" or not defn.discovered_tools:
        try:
            registry.discover_tools(server_id, principal=principal)
        except Exception as exc:  # noqa: BLE001
            logger.warning("MCP OAuth: discovery after sign-in failed for %s", server_id, exc_info=True)
            return (
                f"Signed in, but listing {defn.name or server_id}'s tools failed: {exc}. "
                "Retry with manage_mcp(action=\"discover\")."
            )
        discovered_now = True
        defn = registry.get_server(server_id) or defn
        defn.install_status = "ready"
        defn.enabled = True
        defn.last_error = None
        registry.save_server(defn)

    tool_names = list(defn.registered_tool_names or [])
    try:
        from .agent import get_current_agent

        agent = get_current_agent()
        if agent is not None and discovered_now and hasattr(agent, "reload_mcp_server_tools"):
            agent.reload_mcp_server_tools()
    except Exception:  # noqa: BLE001
        logger.warning("MCP OAuth: tool reload after sign-in failed", exc_info=True)

    bound_text = ""
    if thread_id and tool_names:
        try:
            from ..tools.tool_search import bind_tools_for_thread

            binding = bind_tools_for_thread(
                tool_names,
                "",
                thread_id,
                user_id,
                strict=False,
                source="mcp_install",
                reason=f"signed in to MCP server {server_id}",
            )
            bound_text = f" Bound to this thread: {binding.text}"
        except Exception:  # noqa: BLE001
            logger.warning("MCP OAuth: binding tools after sign-in failed", exc_info=True)
    if discovered_now:
        return (
            f"{defn.name or server_id} is connected and its {len(tool_names)} tool(s) are "
            f"ready: {', '.join(tool_names) or '(none)'}.{bound_text}"
        )
    return f"{defn.name or server_id} is connected for this user.{bound_text}"


__all__ = [
    "MCPAuthRequired",
    "MCPCallPrincipal",
    "MCPHTTPStatusError",
    "MCPOAuthSetupError",
    "PROVIDER_PREFIX",
    "connect_instruction",
    "descriptor_for_provider",
    "discover_authorization",
    "get_access_token",
    "identity_from_token_data",
    "note_insufficient_scope",
    "parse_www_authenticate",
    "prepare_server_oauth",
    "provider_id_for",
    "record_step_up_scopes",
    "probe_www_authenticate",
    "redirect_uris_for_instance",
    "register_client_for_instance",
    "refresh_pinned_oauth",
    "register_client",
    "server_id_from_provider",
]
