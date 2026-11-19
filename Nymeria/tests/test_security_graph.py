"""core/security_graph.py: the app-only Graph client behind the security bot.

Driven through a fake transport (the ``request`` seam), so every assertion is
about what went on the wire and what came back: token mint for secret and
certificate, the cursor window filter, nextLink paging to the cap and the gap
it leaves in the cursor (and the whole-window gap when records arrive out of
time order), the newest-first ``$orderby`` per source, the time budget
(first page, per-request timeout, 401 retry, inline 429 wait), 429/401/403
mapping, the off-host nextLink refusal, and the normalisers' priorities.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from nymeria.core import security_graph as sg

NOW = datetime(2026, 11, 20, 3, 0, 0, tzinfo=timezone.utc)
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture(autouse=True)
def _fresh_caches():
    sg.clear_token_cache()
    sg._DEVICE_CACHE.clear()
    yield
    sg.clear_token_cache()
    sg._DEVICE_CACHE.clear()


class FakeGraph:
    """Records every request; answers token posts and queued Graph replies."""

    def __init__(self, *, expires_in: int = 3600):
        self.calls: list[dict] = []
        self.replies: list = []
        self.token_replies: list = []
        self.tokens_minted = 0
        self.expires_in = expires_in

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if url.startswith(sg.LOGIN_ROOT):
            if self.token_replies:
                return self.token_replies.pop(0)
            self.tokens_minted += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{self.tokens_minted}", "expires_in": self.expires_in}
            )
        if not self.replies:
            raise AssertionError(f"unexpected Graph call {url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def graph_calls(self):
        return [c for c in self.calls if not c["url"].startswith(sg.LOGIN_ROOT)]

    @property
    def token_calls(self):
        return [c for c in self.calls if c["url"].startswith(sg.LOGIN_ROOT)]


def _page(items, next_link=None):
    body = {"value": items}
    if next_link:
        body["@odata.nextLink"] = next_link
    return httpx.Response(200, json=body)


def _secret_cred(**kw):
    return sg.GraphAppCredential(tenant_id=TENANT, client_id=CLIENT, client_secret="s3cret", **kw)


def _client(fake, cred=None, **kw):
    kw.setdefault("clock", lambda: NOW.timestamp())
    return sg.GraphClient(cred or _secret_cred(), request=fake, **kw)


def _signin(i, minute, **extra):
    record = {
        "id": f"si-{i}",
        "createdDateTime": (NOW - timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"),
        "userPrincipalName": "alice@contoso.com",
        "appDisplayName": "Office 365",
        "ipAddress": "203.0.113.5",
        "status": {"errorCode": 0},
        "deviceDetail": {"displayName": "PC01", "isManaged": True, "isCompliant": False},
        "location": {"countryOrRegion": "AU"},
    }
    record.update(extra)
    return record


def _filter(call):
    return call["params"]["$filter"]


# ── Token mint ──────────────────────────────────────────────────────────────


def test_secret_token_is_minted_once_and_cached_until_sixty_seconds_before_expiry():
    clock = {"t": NOW.timestamp()}
    fake = FakeGraph(expires_in=3600)
    client = sg.GraphClient(_secret_cred(), request=fake, clock=lambda: clock["t"])

    assert client.token() == "tok-1"
    [mint] = fake.token_calls
    assert mint["url"] == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert mint["data"] == {
        "client_id": CLIENT,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
        "client_secret": "s3cret",
    }
    clock["t"] += 3600 - 61
    assert client.token() == "tok-1"
    assert len(fake.token_calls) == 1
    clock["t"] += 2  # now inside the 60 s margin
    assert client.token() == "tok-2"
    assert len(fake.token_calls) == 2


def _cert_and_key(*, days: int = 365):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nymeria-security")])
    start = datetime.now(timezone.utc) - timedelta(days=2)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return cert, key, cert_pem, key_pem


def test_certificate_token_sends_a_signed_rs256_assertion_with_the_sha256_thumbprint():
    cert, key, cert_pem, key_pem = _cert_and_key()
    cred = sg.GraphAppCredential(
        tenant_id=TENANT, client_id=CLIENT, certificate_pem=cert_pem, private_key_pem=key_pem
    )
    fake = FakeGraph()
    _client(fake, cred, clock=lambda: datetime.now(timezone.utc).timestamp()).token()

    [mint] = fake.token_calls
    form = mint["data"]
    assert "client_secret" not in form
    assert form["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
    assertion = form["client_assertion"]
    header = jwt.get_unverified_header(assertion)
    expected_thumb = (
        base64.urlsafe_b64encode(hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).digest())
        .rstrip(b"=")
        .decode()
    )
    assert header["alg"] == "RS256" and header["x5t#S256"] == expected_thumb
    claims = jwt.decode(
        assertion,
        key.public_key(),
        algorithms=["RS256"],
        audience=f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
    )
    assert claims["iss"] == claims["sub"] == CLIENT
    assert claims["exp"] > claims["iat"] and claims["jti"]


def test_a_combined_pem_holding_certificate_and_key_also_signs():
    _cert, key, cert_pem, key_pem = _cert_and_key()
    cred = sg.GraphAppCredential(tenant_id=TENANT, client_id=CLIENT, certificate_pem=cert_pem + key_pem)
    assert cred.problem() == ""
    fake = FakeGraph()
    _client(fake, cred, clock=lambda: datetime.now(timezone.utc).timestamp()).token()
    jwt.decode(
        fake.token_calls[0]["data"]["client_assertion"],
        key.public_key(),
        algorithms=["RS256"],
        options={"verify_aud": False},
    )


def test_an_expired_certificate_is_unauthorized_before_anything_is_sent():
    _cert, _key, cert_pem, key_pem = _cert_and_key(days=1)  # started 2 days ago
    cred = sg.GraphAppCredential(
        tenant_id=TENANT, client_id=CLIENT, certificate_pem=cert_pem, private_key_pem=key_pem
    )
    fake = FakeGraph()
    result = sg.collect(_client(fake, cred, clock=lambda: datetime.now(timezone.utc).timestamp()), "entra_signins")
    assert result.status == "unauthorized"
    assert "expired" in result.detail
    assert fake.calls == []


def test_a_rejected_secret_maps_to_unauthorized_with_the_entra_reason():
    fake = FakeGraph()
    fake.token_replies.append(
        httpx.Response(
            401,
            json={
                "error": "invalid_client",
                "error_description": "AADSTS7000222: The provided client secret keys are expired.\r\nTrace ID: x",
            },
        )
    )
    result = sg.collect(_client(fake), "entra_audits", cursor="2026-11-20T02:00:00Z", now=NOW)
    assert result.status == "unauthorized"
    assert "AADSTS7000222" in result.detail and "Trace ID" not in result.detail
    assert result.cursor == "2026-11-20T02:00:00Z"  # unchanged, retried next pass
    assert fake.graph_calls == []


def test_no_credential_and_an_incomplete_one_are_not_configured():
    assert sg.collect(None, "entra_signins").status == "not_configured"
    fake = FakeGraph()
    bare = sg.GraphAppCredential(tenant_id=TENANT, client_id=CLIENT)
    result = sg.collect(_client(fake, bare), "entra_signins", now=NOW)
    assert result.status == "not_configured" and "client_secret" in result.detail
    assert fake.calls == []


def test_tenant_ids_that_would_bend_the_token_url_are_refused():
    for tenant in ("../evil", "a/b", "contoso.com?x=1", ""):
        assert sg.GraphAppCredential(tenant_id=tenant, client_id=CLIENT, client_secret="s").problem()
    assert sg.GraphAppCredential(tenant_id="contoso.onmicrosoft.com", client_id=CLIENT, client_secret="s").problem() == ""


# ── Collect: cursor window, paging, gap ───────────────────────────────────


def test_a_cursor_bounds_the_filter_and_a_drained_window_advances_to_now_minus_overlap():
    fake = FakeGraph()
    fake.replies.append(_page([_signin(1, 30), _signin(2, 5)]))
    result = sg.collect(_client(fake), "entra_signins", cursor="2026-11-20T02:00:00+00:00", now=NOW)

    [call] = fake.graph_calls
    assert call["url"] == "https://graph.microsoft.com/v1.0/auditLogs/signIns"
    assert _filter(call) == "createdDateTime ge 2026-11-20T02:00:00Z and createdDateTime le 2026-11-20T03:00:00Z"
    assert call["headers"]["Authorization"] == "Bearer tok-1"
    assert result.status == "ok"
    assert [e.source_id for e in result.events] == ["si-1", "si-2"]  # oldest first
    assert result.cursor == (NOW - sg.OVERLAP).isoformat()


def test_a_null_cursor_uses_the_initial_lookback():
    fake = FakeGraph()
    fake.replies.append(_page([]))
    sg.collect(_client(fake), "defender_alerts", cursor=None, initial_lookback_minutes=90, now=NOW)
    assert _filter(fake.graph_calls[0]).startswith("createdDateTime ge 2026-11-20T01:30:00Z and")
    assert fake.graph_calls[0]["url"].endswith("/v1.0/security/alerts_v2")


def test_nextlink_paging_stops_at_the_cap_and_the_gap_is_filled_next_pass():
    link = "https://graph.microsoft.com/v1.0/auditLogs/signIns?$skiptoken={}"
    fake = FakeGraph()
    # Newest first, as Graph serves sign-ins: pages hold minutes 1..5, 6..10, ...
    for page in range(5):
        items = [_signin(page * 5 + j, page * 5 + j + 1) for j in range(5)]
        fake.replies.append(_page(items, link.format(page + 1)))
    first = sg.collect(_client(fake), "entra_signins", cursor="2026-11-20T02:00:00Z", page_cap=3, now=NOW)

    assert len(fake.graph_calls) == 3
    assert [c["url"] for c in fake.graph_calls[1:]] == [link.format(1), link.format(2)]
    assert all(c["params"] is None for c in fake.graph_calls[1:])  # the link carries the query
    assert first.status == "partial" and len(first.events) == 15
    oldest = min(e.event_time for e in first.events)
    assert first.cursor is not None
    start, gap_end, resume = first.cursor.split("|")
    assert (start, gap_end) == ("2026-11-20T02:00:00+00:00", oldest.isoformat())
    assert resume == (NOW - sg.OVERLAP).isoformat()

    # Next pass: only the undelivered older part, then back to the resume point.
    fake.replies[:] = [_page([_signin(99, 40)])]
    second = sg.collect(_client(fake), "entra_signins", cursor=first.cursor, page_cap=3, now=NOW)
    assert _filter(fake.graph_calls[-1]) == (
        f"createdDateTime ge 2026-11-20T02:00:00Z and createdDateTime le {sg._graph_time(oldest, ceil=True)}"
    )
    assert second.status == "ok" and [e.source_id for e in second.events] == ["si-99"]
    assert second.cursor == resume


def test_max_events_truncates_to_the_newest_and_leaves_a_gap():
    fake = FakeGraph()
    fake.replies.append(_page([_signin(i, i + 1) for i in range(8)], "https://graph.microsoft.com/v1.0/x?$skiptoken=1"))
    result = sg.collect(_client(fake), "entra_signins", cursor="2026-11-20T02:00:00Z", max_events=5, now=NOW)
    assert fake.graph_calls[0]["params"]["$top"] == "5"
    assert len(fake.graph_calls) == 1
    assert len(result.events) == 5 and result.status == "partial"
    assert {e.source_id for e in result.events} == {"si-0", "si-1", "si-2", "si-3", "si-4"}  # newest five
    assert result.cursor is not None and "|" in result.cursor


def test_an_off_host_nextlink_is_never_followed_with_the_token():
    fake = FakeGraph()
    fake.replies.append(_page([_signin(1, 2)], "https://graph.microsoft.com.evil.example/v1.0/steal"))
    result = sg.collect(_client(fake), "entra_signins", cursor="2026-11-20T02:00:00Z", now=NOW)
    assert len(fake.graph_calls) == 1
    assert not any("evil" in c["url"] for c in fake.calls)
    assert result.status == "error" and "off graph.microsoft.com" in result.detail
    assert [e.source_id for e in result.events] == ["si-1"]  # what was read is kept


# ── Order: the gap cursor needs newest-first paging ───────────────────────


def _risk(i, minute):
    return {
        "id": f"rd-{i}",
        "riskEventType": "unfamiliarFeatures",
        "riskLevel": "low",
        "detectedDateTime": (NOW - timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"),
        "userPrincipalName": "a@contoso.com",
    }


def test_directory_audits_are_asked_for_newest_first_and_the_rest_send_no_orderby():
    # signIns, alerts_v2 and riskDetections support no $orderby (Graph v1.0
    # docs); sending one there would be a 400. directoryAudits supports it
    # and documents no default order, so it must be explicit.
    fake = FakeGraph()
    fake.replies += [_page([]) for _ in sg.SOURCES]
    for source in sg.SOURCES:
        sg.collect(_client(fake), source, now=NOW)
    params = {c["url"].rsplit("/", 1)[-1]: c["params"] for c in fake.graph_calls}
    assert params["directoryAudits"]["$orderby"] == "activityDateTime desc"
    for name in ("signIns", "alerts_v2", "riskDetections"):
        assert "$orderby" not in params[name], name

    fake.replies.append(_page([]))
    sg.lookup_directory_audits(_client(fake), since=NOW - timedelta(hours=1), until=NOW, limit=5)
    assert fake.graph_calls[-1]["params"]["$orderby"] == "activityDateTime desc"


def test_a_truncated_pass_that_arrived_out_of_order_keeps_the_whole_window_as_the_gap():
    # Oldest first: the delivered page is NOT the newest suffix of the
    # window, so ending the gap at the oldest delivered record would skip
    # everything newer that sat on the unread pages.
    fake = FakeGraph()
    fake.replies.append(
        _page([_risk(1, 50), _risk(2, 45), _risk(3, 40)], "https://graph.microsoft.com/v1.0/x?$skiptoken=2")
    )
    first = sg.collect(_client(fake), "risk_detections", cursor="2026-11-20T02:00:00Z", page_cap=1, now=NOW)

    assert first.status == "partial" and "out of time order" in first.detail
    assert len(first.events) == 3
    assert first.cursor == "|".join(
        ["2026-11-20T02:00:00+00:00", NOW.isoformat(), (NOW - sg.OVERLAP).isoformat()]
    )

    # The next pass re-reads the WHOLE window, not just [start, oldest].
    fake.replies.append(_page([]))
    sg.collect(_client(fake), "risk_detections", cursor=first.cursor, page_cap=1, now=NOW)
    assert _filter(fake.graph_calls[-1]).endswith("detectedDateTime le 2026-11-20T03:00:00Z")


def test_a_quiet_spell_at_the_top_of_the_window_still_trusts_newest_first_paging():
    # Newest first, but nothing in the last 20 minutes (a quiet night). The
    # delivered set IS the newest suffix, so the gap must still shrink to the
    # oldest delivered record; keeping the whole window here would re-read
    # the same capped page forever and never advance.
    link = "https://graph.microsoft.com/v1.0/auditLogs/signIns?$skiptoken=2"
    fake = FakeGraph()
    fake.replies.append(_page([_signin(i, 20 + i) for i in range(5)], link))
    result = sg.collect(_client(fake), "entra_signins", cursor="2026-11-20T02:00:00Z", page_cap=1, now=NOW)

    assert result.status == "partial" and "out of time order" not in result.detail
    assert result.cursor is not None
    _start, gap_end, _resume = result.cursor.split("|")
    assert gap_end == (NOW - timedelta(minutes=24)).isoformat()


# ── Time budget ────────────────────────────────────────────────────────────


class Clock:
    def __init__(self, t: float = NOW.timestamp()):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _slow(fake, clock, *, graph_seconds=0.0, token_seconds=0.0):
    """A transport where each Graph call or token mint takes simulated time."""

    def request(method, url, **kwargs):
        clock.t += token_seconds if url.startswith(sg.LOGIN_ROOT) else graph_seconds
        return fake(method, url, **kwargs)

    return request


def test_a_spent_budget_skips_even_the_first_page_and_keeps_the_cursor():
    clock = Clock()
    fake = FakeGraph()
    client = sg.GraphClient(_secret_cred(), request=fake, clock=clock, deadline_seconds=75)
    clock.t += 73  # 2 s left: less than a request needs
    result = sg.collect(client, "entra_audits", cursor="2026-11-20T02:00:00Z", now=NOW)

    assert result.status == "partial" and "time budget" in result.detail
    assert result.cursor == "2026-11-20T02:00:00Z" and result.events == []
    assert fake.calls == []


def test_request_timeouts_are_capped_at_the_budget_left():
    clock = Clock()
    fake = FakeGraph()
    fake.replies.append(_page([_signin(1, 2)]))
    client = sg.GraphClient(
        _secret_cred(), request=_slow(fake, clock, token_seconds=50), clock=clock, deadline_seconds=75
    )
    result = sg.collect(client, "entra_signins", now=NOW)

    assert result.status == "ok"
    # Token mint with 75 s left gets the usual 30 s; it then takes 50 s, so
    # the GET is given only the 25 s that remain.
    assert [c["timeout"] for c in fake.calls] == [30.0, 25.0]


def test_a_slow_token_mint_that_spends_the_budget_stops_before_the_get():
    clock = Clock()
    fake = FakeGraph()
    fake.replies.append(_page([_signin(1, 2)]))
    client = sg.GraphClient(
        _secret_cred(), request=_slow(fake, clock, token_seconds=73), clock=clock, deadline_seconds=75
    )
    result = sg.collect(client, "entra_signins", cursor="2026-11-20T02:00:00Z", now=NOW)

    assert result.status == "partial" and result.cursor == "2026-11-20T02:00:00Z"
    assert fake.graph_calls == []


def test_a_401_retry_is_not_started_past_the_budget():
    clock = Clock()
    fake = FakeGraph()
    fake.replies += [httpx.Response(401), _page([_signin(1, 2)])]
    client = sg.GraphClient(
        _secret_cred(), request=_slow(fake, clock, graph_seconds=73), clock=clock, deadline_seconds=75
    )
    result = sg.collect(client, "entra_audits", cursor="2026-11-20T02:00:00Z", now=NOW)

    assert result.status == "partial" and result.cursor == "2026-11-20T02:00:00Z"
    assert len(fake.graph_calls) == 1 and fake.tokens_minted == 1


def test_an_inline_429_wait_that_would_overrun_the_budget_is_skipped():
    clock = Clock()
    slept: list[float] = []
    fake = FakeGraph()
    fake.replies += [httpx.Response(429, headers={"Retry-After": "5"}), _page([_signin(1, 2)])]
    client = sg.GraphClient(
        _secret_cred(),
        request=_slow(fake, clock, graph_seconds=68),  # 7 s left: 5 s wait + 3 s request does not fit
        clock=clock,
        sleep=slept.append,
        deadline_seconds=75,
    )
    result = sg.collect(client, "entra_signins", cursor="2026-11-20T02:00:00Z", now=NOW)

    assert slept == [] and len(fake.graph_calls) == 1
    assert result.status == "throttled" and result.retry_after_seconds == 5
    assert result.cursor == "2026-11-20T02:00:00Z"


# ── Error mapping ──────────────────────────────────────────────────────────


def test_a_short_429_is_waited_out_once_and_retried():
    slept: list[float] = []
    fake = FakeGraph()
    fake.replies += [httpx.Response(429, headers={"Retry-After": "2"}), _page([_signin(1, 2)])]
    result = sg.collect(_client(fake, sleep=slept.append), "entra_signins", now=NOW)
    assert slept == [2.0]
    assert len(fake.graph_calls) == 2 and result.status == "ok" and len(result.events) == 1


def test_a_long_429_returns_throttled_with_retry_after_and_the_cursor_unchanged():
    slept: list[float] = []
    fake = FakeGraph()
    fake.replies.append(httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"code": "TooManyRequests", "message": "slow down"}}))
    result = sg.collect(_client(fake, sleep=slept.append), "entra_signins", cursor="2026-11-20T02:00:00Z", now=NOW)
    assert slept == []
    assert result.status == "throttled" and result.retry_after_seconds == 120
    assert result.cursor == "2026-11-20T02:00:00Z" and result.events == []
    assert result.to_dict()["retry_after_seconds"] == 120


def test_a_429_without_retry_after_gets_a_default_backoff():
    fake = FakeGraph()
    fake.replies.append(httpx.Response(429))
    result = sg.collect(_client(fake), "risk_detections", now=NOW)
    assert result.status == "throttled" and result.retry_after_seconds == sg.DEFAULT_RETRY_AFTER_SECONDS


def test_a_401_re_mints_the_token_once_then_maps_to_unauthorized():
    fake = FakeGraph()
    fake.replies += [httpx.Response(401), _page([])]
    assert sg.collect(_client(fake), "entra_audits", now=NOW).status == "ok"
    assert fake.tokens_minted == 2
    assert fake.graph_calls[1]["headers"]["Authorization"] == "Bearer tok-2"

    sg.clear_token_cache()
    fake = FakeGraph()
    fake.replies += [httpx.Response(401), httpx.Response(401)]
    result = sg.collect(_client(fake), "entra_audits", now=NOW)
    assert result.status == "unauthorized" and len(fake.graph_calls) == 2


def test_a_403_is_forbidden_and_names_the_permission_needed():
    fake = FakeGraph()
    fake.replies.append(
        httpx.Response(
            403,
            json={"error": {"code": "Authentication_RequestFromNonPremiumTenantOrB2CTenant", "message": "no premium"}},
        )
    )
    result = sg.collect(_client(fake), "entra_signins", now=NOW)
    assert result.status == "forbidden"
    assert "AuditLog.Read.All" in result.detail and "NonPremium" in result.detail


def test_transport_failures_and_unknown_sources_never_raise():
    fake = FakeGraph()
    fake.replies.append(httpx.ConnectError("boom"))
    assert sg.collect(_client(fake), "entra_signins", now=NOW).status == "error"
    assert sg.collect(_client(FakeGraph()), "dsm", now=NOW).status == "unknown_source"


def test_the_default_transport_is_the_egress_policy_with_redirects_off(monkeypatch):
    seen = {}

    def fake_policy(method, url, **kwargs):
        seen.update(method=method, url=url, follow_redirects=kwargs.get("follow_redirects"))
        return httpx.Response(200, json={"access_token": "t", "expires_in": 3600}), [], None

    import nymeria.core.http_policy as http_policy

    monkeypatch.setattr(http_policy, "httpx_request_with_policy", fake_policy)
    assert sg.GraphClient(_secret_cred()).token() == "t"
    assert seen == {
        "method": "POST",
        "url": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
        "follow_redirects": False,
    }


# ── Normalisers ────────────────────────────────────────────────────────────


def test_signin_normaliser_fields_and_risk_priority():
    event = sg.normalize_signin(
        _signin(
            7,
            3,
            status={"errorCode": 50126, "failureReason": "Invalid username or password"},
            riskLevelDuringSignIn="medium",
        )
    )
    assert (event.source, event.kind, event.source_id) == ("entra_signin", "signin_failure", "si-7")
    assert (event.actor, event.host, event.ip, event.target) == (
        "alice@contoso.com", "PC01", "203.0.113.5", "Office 365"
    )
    assert event.detail["device_managed"] == "true" and event.detail["device_compliant"] == "false"
    assert event.detail["country"] == "AU" and event.detail["risk"] == "medium"
    assert event.detail["result"] == "failure 50126 Invalid username or password"
    assert event.priority == "high"
    assert event.tags == [] and event.seq == 0 and event.received_time is None
    calm = sg.normalize_signin(_signin(8, 3, riskLevelDuringSignIn="hidden"))
    assert calm.priority == "normal" and calm.kind == "signin_success" and "risk" not in calm.detail


def _audit(activity, category="UserManagement"):
    return {
        "id": "au-1",
        "activityDateTime": "2026-11-20T02:50:00Z",
        "activityDisplayName": activity,
        "category": category,
        "result": "success",
        "initiatedBy": {"user": {"userPrincipalName": "admin@contoso.com", "ipAddress": "198.51.100.9"}},
        "targetResources": [
            {"displayName": "Bob", "userPrincipalName": "bob@contoso.com", "type": "User",
             "modifiedProperties": [{"displayName": "Role.DisplayName"}]},
        ],
    }


@pytest.mark.parametrize(
    "activity",
    [
        "Add member to role",
        "Add eligible member to role",
        "User deleted security info",
        "Admin deleted security info",
        "Reset password (by admin)",
        "Consent to application",
        "Add delegated permission grant",
        "Update application – Certificates and secrets management ",
        "Update application - Certificates and secrets management",
        "Add service principal credentials",
        "Update Conditional Access policy",
        "Delete Conditional Access policy",
        "Add user",
        "Delete user",
    ],
)
def test_high_priority_directory_audits(activity):
    assert sg.normalize_directory_audit(_audit(activity)).priority == "high"


@pytest.mark.parametrize("activity", ["Update user", "Add group", "Add member to group", "Change user license"])
def test_routine_directory_audits_stay_normal(activity):
    assert sg.normalize_directory_audit(_audit(activity)).priority == "normal"


def test_directory_audit_fields():
    event = sg.normalize_directory_audit(_audit("Add member to role", "RoleManagement"))
    assert (event.source, event.kind, event.actor, event.ip, event.target) == (
        "entra_audit", "audit_rolemanagement", "admin@contoso.com", "198.51.100.9", "bob@contoso.com"
    )
    assert event.summary == "Add member to role by admin@contoso.com on bob@contoso.com"
    assert event.detail["changed"] == "Role.DisplayName"
    app_made = _audit("Update user")
    app_made["initiatedBy"] = {"app": {"displayName": "Sync Agent"}}
    assert sg.normalize_directory_audit(app_made).actor == "app:Sync Agent"


@pytest.mark.parametrize(("severity", "priority"), [("high", "high"), ("medium", "high"), ("low", "normal"), ("informational", "normal")])
def test_alert_priority_follows_severity(severity, priority):
    record = {
        "id": "da-1",
        "title": "Suspicious PowerShell",
        "severity": severity,
        "createdDateTime": "2026-11-20T02:55:00Z",
        "evidence": [
            {"@odata.type": "#microsoft.graph.security.deviceEvidence", "deviceDnsName": "pc01.corp.local"},
            {"@odata.type": "#microsoft.graph.security.userEvidence", "userAccount": {"userPrincipalName": "alice@contoso.com"}},
            {"@odata.type": "#microsoft.graph.security.ipEvidence", "ipAddress": "203.0.113.7"},
        ],
    }
    event = sg.normalize_alert(record)
    assert event.priority == priority
    assert (event.source, event.source_id, event.actor, event.host, event.ip) == (
        "defender", "da-1", "alice@contoso.com", "pc01.corp.local", "203.0.113.7"
    )
    assert event.detail["evidence"] == "3"


def test_risk_detection_priority():
    record = {"id": "rd-1", "riskEventType": "unfamiliarFeatures", "riskLevel": "high",
              "detectedDateTime": "2026-11-20T02:00:00Z", "userPrincipalName": "a@b.c", "ipAddress": "1.2.3.4"}
    event = sg.normalize_risk_detection(record)
    assert (event.source, event.priority, event.kind) == ("identity_risk", "high", "unfamiliarfeatures")
    record["riskLevel"] = "low"
    assert sg.normalize_risk_detection(record).priority == "normal"


# ── Devices and lookups ───────────────────────────────────────────────────


def test_device_inventory_selects_fields_and_pages():
    fake = FakeGraph()
    fake.replies += [
        _page([{"deviceName": "PC01", "complianceState": "compliant", "isEncrypted": True, "extra": "x"}],
              "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices?$skiptoken=2"),
        _page([{"deviceName": "LAPTOP-7", "complianceState": "noncompliant", "isEncrypted": False}]),
    ]
    rows, truncated = sg.fetch_devices(_client(fake))
    first = fake.graph_calls[0]
    assert first["url"].endswith("/v1.0/deviceManagement/managedDevices")
    assert first["params"]["$select"].split(",") == list(sg.DEVICE_FIELDS)
    assert truncated is False and [r["deviceName"] for r in rows] == ["PC01", "LAPTOP-7"]
    assert rows[0]["isEncrypted"] is True and "extra" not in rows[0]
    assert sg.find_devices(rows, name="pc01.corp.local") == [rows[0]]
    assert sg.find_devices(rows, name="laptop") == [rows[1]]


def test_signin_lookup_quotes_odata_and_filters_by_user():
    fake = FakeGraph()
    fake.replies.append(_page([_signin(1, 2)]))
    sg.lookup_signins(_client(fake), since=NOW - timedelta(hours=1), until=NOW, user="o'brien@contoso.com",
                      failures_only=True, limit=10)
    flt = _filter(fake.graph_calls[0])
    assert "userPrincipalName eq 'o''brien@contoso.com'" in flt
    assert "status/errorCode ne 0" in flt


def test_alert_detail_rejects_path_tricks_before_any_call():
    fake = FakeGraph()
    for bad in ("../me", "a/b", "x?y", ""):
        with pytest.raises(sg.GraphError):
            sg.alert_detail(_client(fake), bad)
    assert fake.calls == []
    fake.replies.append(httpx.Response(200, json={"id": "da1", "title": "T", "evidence": [
        {"@odata.type": "#microsoft.graph.security.processEvidence", "processCommandLine": "powershell -enc AAA",
         "imageFile": {"fileName": "powershell.exe", "sha256": "ab" * 32}, "verdict": "suspicious"}]}))
    detail = sg.alert_detail(_client(fake), "da1")
    assert fake.graph_calls[0]["url"] == "https://graph.microsoft.com/v1.0/security/alerts_v2/da1"
    assert detail["evidence_count"] == 1
    assert detail["evidence"][0]["processCommandLine"] == "powershell -enc AAA"
    assert detail["evidence"][0]["fileName"] == "powershell.exe"
