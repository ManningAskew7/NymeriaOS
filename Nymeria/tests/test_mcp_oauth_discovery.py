"""MCP OAuth discovery and client registration (#539, plan B1/B2).

``core/mcp_oauth.py`` follows a 401-ing remote MCP server to its
authorization server: RFC 9728 protected-resource metadata (header URL, then
path-suffixed, then root), RFC 8414 / OpenID metadata in the MCP spec's
order, then RFC 7591 registration unless an admin supplied a client. These
URLs come from the remote server, so every fetch must go through the egress
policy and every unusable answer must be refused with a reason.

Edges skipped on purpose: oversized and non-JSON metadata bodies (the size
and parse guards are one-liners with no branch worth a mutation), and the
``grant_types_supported`` refusal (same shape as the S256 one).
"""

from __future__ import annotations

from typing import Any

import pytest

from test_mcp_oauth_fakes import (  # type: ignore[import-not-found]
    AUTHZ,
    CHALLENGE,
    ISSUER,
    LOCAL_CALLBACK,
    MCP_URL,
    PRM_URL,
    PUBLIC_CALLBACK,
    REGISTER,
    TOKEN,
    FakeAuthServer,
    FakeNet,
    build_env,
)

from nymeria.core import mcp_oauth
from nymeria.core.mcp_oauth import (
    MCPOAuthSetupError,
    discover_authorization,
    parse_www_authenticate,
    prepare_server_oauth,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    yield built
    built.manager.shutdown_all()


# ---------------------------------------------------------------------------
# WWW-Authenticate
# ---------------------------------------------------------------------------


def test_www_authenticate_quoted_commas_and_escapes_survive():
    header = (
        'Bearer realm="a, b", error="insufficient_scope", '
        'scope="notes:read notes:write", error_description="say \\"hi\\", then go", '
        f'resource_metadata="{PRM_URL}"'
    )
    params = parse_www_authenticate(header)
    assert params == {
        "realm": "a, b",
        "error": "insufficient_scope",
        "scope": "notes:read notes:write",
        "error_description": 'say "hi", then go',
        "resource_metadata": PRM_URL,
    }


def test_www_authenticate_other_schemes_are_ignored():
    # A Basic challenge before and a DPoP challenge after the Bearer one: only
    # the Bearer params come back, and the following scheme's params do not
    # leak into them.
    header = f'Basic realm="files", Bearer resource_metadata="{PRM_URL}", scope=notes:read, DPoP algs="ES256"'
    assert parse_www_authenticate(header) == {"resource_metadata": PRM_URL, "scope": "notes:read"}
    assert parse_www_authenticate('Basic realm="x"') == {}
    assert parse_www_authenticate("") == {}
    assert parse_www_authenticate(None) == {}


def test_www_authenticate_bearer_word_inside_another_scheme_is_not_the_scheme():
    # "bearer" appearing inside an earlier challenge's quoted realm is text, not
    # the Bearer scheme: the real Bearer challenge after it must still parse.
    header = f'Basic realm="send a bearer token", Bearer resource_metadata="{PRM_URL}"'
    assert parse_www_authenticate(header) == {"resource_metadata": PRM_URL}


# ---------------------------------------------------------------------------
# Candidate order
# ---------------------------------------------------------------------------


def _meta(issuer: str = ISSUER, **overrides: Any) -> dict:
    meta = {
        "issuer": issuer,
        "authorization_endpoint": AUTHZ,
        "token_endpoint": TOKEN,
        "registration_endpoint": REGISTER,
        "code_challenge_methods_supported": ["S256"],
    }
    meta.update(overrides)
    return meta


def _prm(**overrides: Any) -> dict:
    prm = {"resource": MCP_URL, "authorization_servers": [ISSUER], "scopes_supported": ["notes:read"]}
    prm.update(overrides)
    return prm


def test_prm_is_tried_header_url_then_path_suffixed_then_root(env):
    net = env.net
    header_url = "https://meta.notes.example/prm"
    net.json_route("GET", "https://mcp.notes.example/.well-known/oauth-protected-resource", _prm())
    net.json_route("GET", f"{ISSUER}/.well-known/oauth-authorization-server", _meta())

    found = discover_authorization(MCP_URL, f'Bearer resource_metadata="{header_url}"')

    assert found["token_endpoint"] == TOKEN
    prm_gets = [u for u in net.urls() if "oauth-protected-resource" in u or u == header_url]
    assert prm_gets == [
        header_url,
        "https://mcp.notes.example/.well-known/oauth-protected-resource/mcp",
        "https://mcp.notes.example/.well-known/oauth-protected-resource",
    ]


def test_prm_header_url_wins_when_it_answers(env):
    net = env.net
    header_url = "https://meta.notes.example/prm"
    net.json_route("GET", header_url, _prm(scopes_supported=["from-header"]))
    net.json_route("GET", PRM_URL, _prm(scopes_supported=["from-path"]))
    net.json_route("GET", f"{ISSUER}/.well-known/oauth-authorization-server", _meta())

    found = discover_authorization(MCP_URL, f'Bearer resource_metadata="{header_url}"')

    assert found["scopes"] == ["from-header"]
    assert PRM_URL not in net.urls()


def test_as_metadata_order_for_an_issuer_without_a_path(env):
    net = env.net
    net.json_route("GET", PRM_URL, _prm())
    net.json_route("GET", f"{ISSUER}/.well-known/openid-configuration", _meta())

    discover_authorization(MCP_URL, None)

    as_gets = [u for u in net.urls() if u.startswith(ISSUER)]
    assert as_gets == [
        f"{ISSUER}/.well-known/oauth-authorization-server",
        f"{ISSUER}/.well-known/openid-configuration",
    ]


def test_as_metadata_order_for_an_issuer_with_a_path(env):
    net = env.net
    issuer = "https://auth.notes.example/tenant1"
    net.json_route("GET", PRM_URL, _prm(authorization_servers=[issuer]))
    net.json_route("GET", f"{issuer}/.well-known/openid-configuration", _meta(issuer))

    found = discover_authorization(MCP_URL, None)

    assert found["issuer"] == issuer
    as_gets = [u for u in net.urls() if u.startswith("https://auth.notes.example")]
    assert as_gets == [
        "https://auth.notes.example/.well-known/oauth-authorization-server/tenant1",
        "https://auth.notes.example/.well-known/openid-configuration/tenant1",
        "https://auth.notes.example/tenant1/.well-known/openid-configuration",
    ]


# ---------------------------------------------------------------------------
# Refusals (B2)
# ---------------------------------------------------------------------------


def _discover_with(env, *, prm: dict | None = None, meta: dict | None = None, challenge: str | None = None):
    net = env.net
    net.json_route("GET", PRM_URL, prm if prm is not None else _prm())
    net.json_route("GET", f"{ISSUER}/.well-known/oauth-authorization-server", meta if meta is not None else _meta())
    return discover_authorization(MCP_URL, challenge)


def test_issuer_mismatch_is_refused(env):
    with pytest.raises(MCPOAuthSetupError, match="issuer"):
        _discover_with(env, meta=_meta(issuer="https://evil.example"))


@pytest.mark.parametrize("methods", [["plain"], [], None, "S256"])
def test_missing_s256_is_refused(env, methods):
    meta = _meta()
    if methods is None:
        meta.pop("code_challenge_methods_supported")
    else:
        meta["code_challenge_methods_supported"] = methods
    with pytest.raises(MCPOAuthSetupError, match="S256"):
        _discover_with(env, meta=meta)


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("token_endpoint", "http://auth.notes.example/token"),
        ("authorization_endpoint", "http://auth.notes.example/authorize"),
        ("registration_endpoint", "http://auth.notes.example/register"),
    ],
)
def test_non_https_endpoint_is_refused(env, field_name, value):
    with pytest.raises(MCPOAuthSetupError, match="https"):
        _discover_with(env, meta=_meta(**{field_name: value}))


def test_non_https_server_and_authorization_server_are_refused(env):
    with pytest.raises(MCPOAuthSetupError, match="https"):
        discover_authorization("http://mcp.notes.example/mcp", None)
    with pytest.raises(MCPOAuthSetupError, match="https"):
        _discover_with(env, prm=_prm(authorization_servers=["http://auth.notes.example"]))
    with pytest.raises(MCPOAuthSetupError, match="https"):
        discover_authorization(MCP_URL, 'Bearer resource_metadata="http://mcp.notes.example/prm"')


def test_private_address_token_endpoint_is_refused_at_install(env):
    # B2: "a non-https or private-address endpoint, install refuses with a
    # reason naming the check". The token endpoint is never fetched during
    # install (the registration endpoint is, through the egress policy, see
    # the policy tests below), so only an explicit check at discovery can
    # refuse it before the server is pinned and approved.
    with pytest.raises(MCPOAuthSetupError):
        _discover_with(env, meta=_meta(token_endpoint="https://10.0.0.5/oauth/token"))


@pytest.mark.parametrize(
    "resource",
    [
        "https://other.example/mcp",  # another origin
        "https://mcp.notes.example/other",  # same origin, does not cover /mcp
        "https://mcp.notes.example/mc",  # string prefix, not a path prefix
    ],
)
def test_resource_that_does_not_cover_the_server_is_refused(env, resource):
    with pytest.raises(MCPOAuthSetupError, match="does not cover"):
        _discover_with(env, prm=_prm(resource=resource))


def test_resource_that_is_a_path_prefix_is_accepted(env):
    found = _discover_with(env, prm=_prm(resource="https://mcp.notes.example/"))
    assert found["resource"] == "https://mcp.notes.example/"


@pytest.mark.parametrize("servers", [[], None, [42], "https://auth.notes.example"])
def test_no_authorization_servers_is_refused(env, servers):
    prm = _prm()
    if servers is None:
        prm.pop("authorization_servers")
    else:
        prm["authorization_servers"] = servers
    with pytest.raises(MCPOAuthSetupError, match="no authorization server"):
        _discover_with(env, prm=prm)


def test_no_prm_anywhere_is_refused(env):
    with pytest.raises(MCPOAuthSetupError, match="protected-resource metadata"):
        discover_authorization(MCP_URL, CHALLENGE)


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------


def test_scopes_come_from_the_challenge_first(env):
    found = _discover_with(
        env,
        prm=_prm(scopes_supported=["prm:a", "prm:b"]),
        challenge=f'Bearer resource_metadata="{PRM_URL}", scope="ch:a ch:b"',
    )
    assert found["scopes"] == ["ch:a", "ch:b"]


def test_scopes_fall_back_to_prm_when_the_challenge_names_none(env):
    found = _discover_with(
        env,
        prm=_prm(scopes_supported=["prm:a", "", 7, "prm:b"]),
        challenge=f'Bearer resource_metadata="{PRM_URL}"',
    )
    assert found["scopes"] == ["prm:a", "prm:b"]


def test_no_scopes_anywhere_gives_an_empty_list(env):
    prm = _prm()
    prm.pop("scopes_supported")
    found = _discover_with(env, prm=prm, challenge=f'Bearer resource_metadata="{PRM_URL}"')
    assert found["scopes"] == []


# ---------------------------------------------------------------------------
# Every fetch goes through the egress policy
# ---------------------------------------------------------------------------


def test_every_discovery_and_registration_fetch_goes_through_the_policy(monkeypatch):
    """Not scripted at ``_http``: the REAL ``_http`` runs, and the policy
    function it must call is the recorder. Every URL discovery and DCR touch
    must appear there, with redirects off on the registration POST."""
    from nymeria.core import http_policy

    net = FakeNet()
    FakeAuthServer(net)
    monkeypatch.setattr(http_policy, "httpx_request_with_policy", net.policy)

    found = discover_authorization(MCP_URL, CHALLENGE)
    client_id = mcp_oauth.register_client(found["registration_endpoint"], [PUBLIC_CALLBACK])

    assert client_id == "dcr-client-1"
    assert net.urls() == [PRM_URL, f"{ISSUER}/.well-known/oauth-authorization-server", REGISTER]
    assert net.calls_to(REGISTER)[0]["follow_redirects"] is False


def test_the_real_policy_blocks_a_private_metadata_url():
    """Unscripted: a resource_metadata URL on a private address never gets
    fetched; the egress policy refuses it and discovery says so."""
    with pytest.raises(MCPOAuthSetupError, match="egress policy"):
        discover_authorization(MCP_URL, 'Bearer resource_metadata="https://10.0.0.5/prm"')


# ---------------------------------------------------------------------------
# Client registration
# ---------------------------------------------------------------------------


def test_dcr_registers_a_public_pkce_client_with_both_callbacks(env):
    auth = FakeAuthServer(env.net)

    pinned = prepare_server_oauth(MCP_URL, CHALLENGE)

    assert len(auth.registrations) == 1
    body = auth.registrations[0]
    assert body["token_endpoint_auth_method"] == "none"
    assert body["redirect_uris"] == [PUBLIC_CALLBACK, LOCAL_CALLBACK]
    assert set(body["grant_types"]) == {"authorization_code", "refresh_token"}
    assert body["response_types"] == ["code"]
    assert "client_secret" not in body
    assert pinned.client_id == "dcr-client-1"
    assert pinned.registration == "dcr"
    assert pinned.redirect_uris == [PUBLIC_CALLBACK, LOCAL_CALLBACK]
    assert (pinned.token_endpoint, pinned.authorization_endpoint, pinned.issuer, pinned.resource) == (
        TOKEN,
        AUTHZ,
        ISSUER,
        MCP_URL,
    )
    assert pinned.scopes == ["notes:read"]


def test_dcr_without_a_public_url_registers_only_localhost(env):
    env.settings.nymeria_public_url = None
    auth = FakeAuthServer(env.net)
    prepare_server_oauth(MCP_URL, CHALLENGE)
    assert auth.registrations[0]["redirect_uris"] == [LOCAL_CALLBACK]


@pytest.mark.parametrize(
    "status, body, needle",
    [
        # A refusal is judged by its status, even when the error body happens
        # to carry a client_id (some servers echo the request back).
        (400, {"error": "invalid_redirect_uri", "client_id": "echoed"}, "refused client registration (HTTP 400)"),
        (403, {"client_id": "echoed"}, "refused client registration (HTTP 403)"),
        (201, {"no_client_id": True}, "no client_id"),
        (500, {}, "refused client registration (HTTP 500)"),
    ],
)
def test_dcr_refusal_maps_to_a_setup_error(env, status, body, needle):
    FakeAuthServer(env.net)
    env.net.json_route("POST", REGISTER, body, status=status)
    with pytest.raises(MCPOAuthSetupError) as excinfo:
        prepare_server_oauth(MCP_URL, CHALLENGE)
    assert needle in str(excinfo.value)


def test_preregistered_client_skips_dcr(env):
    auth = FakeAuthServer(env.net)

    pinned = prepare_server_oauth(MCP_URL, CHALLENGE, client_id="  pre-123  ", client_secret_ref="${credential:cred_abc.value}")

    assert auth.registrations == []
    assert env.net.calls_to(REGISTER) == []
    assert pinned.client_id == "pre-123"
    assert pinned.registration == "preregistered"
    assert pinned.client_secret_ref == "${credential:cred_abc.value}"


def test_no_dcr_and_no_client_id_refuses_naming_the_redirect_uris(env):
    FakeAuthServer(env.net, registration=False)
    with pytest.raises(MCPOAuthSetupError) as excinfo:
        prepare_server_oauth(MCP_URL, CHALLENGE)
    message = str(excinfo.value)
    assert "dynamic client registration" in message
    assert PUBLIC_CALLBACK in message
    assert LOCAL_CALLBACK in message
