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
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote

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
    assert _filter(fake.graph_calls[0]).startswith("lastUpdateDateTime ge 2026-11-20T01:30:00Z and")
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


def test_sources_ask_for_newest_first_wherever_graph_supports_orderby():
    # signIns (v1.0 and beta) and riskDetections support no $orderby (Graph
    # docs); sending one there would be a 400. directoryAudits documents no
    # default order, and alerts_v2 came back OLDEST first on a live tenant
    # despite its docs (2026-11-20), so those and incidents are explicit.
    fake = FakeGraph()
    fake.replies += [_page([]) for _ in sg.SOURCES]
    for source in sg.SOURCES:
        sg.collect(_client(fake), source, now=NOW)
    params = {c["url"].rsplit("/", 1)[-1]: c["params"] for c in fake.graph_calls}
    assert params["directoryAudits"]["$orderby"] == "activityDateTime desc"
    assert params["alerts_v2"]["$orderby"] == "lastUpdateDateTime desc"
    assert params["incidents"]["$orderby"] == "lastUpdateDateTime desc"
    for name in ("signIns", "riskDetections"):
        assert "$orderby" not in params[name], name

    fake.replies.append(_page([]))
    sg.lookup_directory_audits(_client(fake), since=NOW - timedelta(hours=1), until=NOW, limit=5)
    assert fake.graph_calls[-1]["params"]["$orderby"] == "activityDateTime desc"


def test_source_names_match_the_route_schema_literal():
    from typing import get_args

    from nymeria.api.schemas.security_logs import SecuritySource

    assert get_args(SecuritySource) == sg.SOURCE_NAMES
    assert sg.DEFAULT_SOURCES == ("entra_signins", "entra_audits", "defender_alerts")  # the new ones stay opt-in


# ── v2 sources: non-interactive and service principal sign-ins ────────────


def _beta_signin(i, minute, types, **extra):
    record = _signin(i, minute, signInEventTypes=types)
    record.update(extra)
    return record


def test_noninteractive_source_reads_beta_with_the_event_type_filter_and_marks_each_event():
    fake = FakeGraph()
    fake.replies.append(
        _page(
            [
                _beta_signin(1, 2, ["nonInteractiveUser"]),
                _beta_signin(2, 5, ["nonInteractiveUser"], status={"errorCode": 70044, "failureReason": "Refresh token expired"}),
            ]
        )
    )
    result = sg.collect(_client(fake), "signins_noninteractive", cursor="2026-11-20T02:00:00Z", now=NOW)

    [call] = fake.graph_calls
    assert call["url"] == "https://graph.microsoft.com/beta/auditLogs/signIns"
    assert _filter(call) == (
        "createdDateTime ge 2026-11-20T02:00:00Z and createdDateTime le 2026-11-20T03:00:00Z "
        "and signInEventTypes/any(t: t eq 'nonInteractiveUser')"
    )
    assert result.status == "ok"
    failed, ok = result.events  # oldest first
    # The bot's contract: source and normaliser unchanged, plus the two keys it filters on.
    assert failed.source == ok.source == "entra_signin"
    assert (failed.kind, failed.detail["signin_type"], failed.detail["error_code"]) == (
        "signin_failure", "nonInteractiveUser", "70044"
    )
    assert (ok.kind, ok.detail["signin_type"], ok.detail["error_code"], ok.detail["country"]) == (
        "signin_success", "nonInteractiveUser", "0", "AU"
    )
    assert failed.summary.startswith("Non-interactive sign-in by alice@contoso.com")
    # A v1.0 record (no signInEventTypes) carries error_code but no signin_type.
    plain = sg.normalize_signin(_signin(3, 1))
    assert plain.detail["error_code"] == "0" and "signin_type" not in plain.detail
    assert plain.summary.startswith("Sign-in by alice@contoso.com")


def test_service_principal_source_never_delivers_the_credentials_own_app():
    fake = FakeGraph()
    own = CLIENT.upper()  # Graph may differ in case from the saved id
    fake.replies.append(
        _page(
            [
                _beta_signin(1, 1, ["servicePrincipal"], userPrincipalName="", appId=own, servicePrincipalName="Nymeria Security"),
                _beta_signin(2, 2, ["servicePrincipal"], userPrincipalName="", appId="11112222-3333-4444-5555-666677778888",
                             appDisplayName="Backup Agent", servicePrincipalName="Backup Agent", resourceDisplayName="Microsoft Graph"),
                _beta_signin(3, 3, ["servicePrincipal"], userPrincipalName="", appId=own, servicePrincipalName="Nymeria Security"),
            ]
        )
    )
    result = sg.collect(_client(fake), "signins_service_principal", cursor="2026-11-20T02:00:00Z", now=NOW)

    assert _filter(fake.graph_calls[0]).endswith("and signInEventTypes/any(t: t eq 'servicePrincipal')")
    assert fake.graph_calls[0]["url"].startswith("https://graph.microsoft.com/beta/")
    [event] = result.events
    assert event.source_id == "si-2" and result.status == "ok"
    assert (event.actor, event.target, event.detail["signin_type"], event.detail["error_code"]) == (
        "Backup Agent", "Microsoft Graph", "servicePrincipal", "0"
    )
    assert event.summary == "Service principal sign-in by Backup Agent to Microsoft Graph succeeded"
    # The exclusion is this source's alone: a user feed keeps every record.
    fake.replies.append(_page([_beta_signin(4, 1, ["nonInteractiveUser"], appId=own)]))
    assert len(sg.collect(_client(fake), "signins_noninteractive", now=NOW).events) == 1


# ── v2 sources: Defender incidents, alert and incident change ids ─────────


def _alert(**extra):
    record = {"id": "da-1", "title": "Suspicious PowerShell", "severity": "low", "status": "new",
              "createdDateTime": "2026-11-20T01:00:00Z", "lastUpdateDateTime": "2026-11-20T02:55:00Z"}
    record.update(extra)
    return record


def _incident(**extra):
    record = {"id": "41", "displayName": "Multi-stage incident", "severity": "medium", "status": "active",
              "createdDateTime": "2026-11-20T01:00:00Z", "lastUpdateDateTime": "2026-11-20T02:50:00Z",
              "assignedTo": "soc@contoso.com", "classification": "unknown", "determination": "unknown",
              "systemTags": ["Lateral movement"],
              "alerts": [{"id": "da-1", "severity": "medium", "status": "new"}, {"id": "da-2", "severity": "low", "status": "resolved"}]}
    record.update(extra)
    return record


def test_an_alert_or_incident_whose_severity_or_status_changes_is_a_new_event():
    first = sg.normalize_alert(_alert())
    escalated = sg.normalize_alert(_alert(severity="high", lastUpdateDateTime="2026-11-20T02:58:00Z"))
    resolved = sg.normalize_alert(_alert(status="resolved"))
    unchanged = sg.normalize_alert(_alert())
    assert first.source_id == "da-1:low:new" and first.dedupe_key == unchanged.dedupe_key
    assert escalated.source_id == "da-1:high:new" and resolved.source_id == "da-1:low:resolved"
    assert len({first.dedupe_key, escalated.dedupe_key, resolved.dedupe_key}) == 3
    # Timed by the update (the collect window field), with the plain id kept for the detail tool.
    assert escalated.event_time == datetime(2026, 11, 20, 2, 58, tzinfo=timezone.utc)
    assert escalated.detail["alert_id"] == "da-1" and escalated.detail["created"] == "2026-11-20 01:00Z"
    assert escalated.priority == "high" and first.priority == "normal"

    incident = sg.normalize_incident(_incident())
    assert (incident.source, incident.kind, incident.source_id, incident.priority) == ("incident", "incident", "41:medium:active", "high")
    assert incident.event_time == datetime(2026, 11, 20, 2, 50, tzinfo=timezone.utc)
    assert incident.summary == "Defender incident (medium, active): Multi-stage incident"
    assert (incident.detail["incident_id"], incident.detail["alerts"], incident.detail["alert_severities"]) == ("41", "2", "low, medium")
    assert incident.detail["assigned"] == "soc@contoso.com" and incident.detail["tags"] == "Lateral movement"
    assert sg.normalize_incident(_incident(severity="informational")).priority == "normal"
    assert sg.normalize_incident(_incident(status="resolved")).source_id == "41:medium:resolved"


def test_defender_sources_window_on_the_last_update_and_incidents_expand_their_alerts():
    fake = FakeGraph()
    fake.replies += [_page([_alert()]), _page([_incident()])]
    alerts = sg.collect(_client(fake), "defender_alerts", cursor="2026-11-20T02:00:00Z", now=NOW)
    incidents = sg.collect(_client(fake), "defender_incidents", cursor="2026-11-20T02:00:00Z", now=NOW)

    alert_call, incident_call = fake.graph_calls
    assert _filter(alert_call) == "lastUpdateDateTime ge 2026-11-20T02:00:00Z and lastUpdateDateTime le 2026-11-20T03:00:00Z"
    assert incident_call["url"] == "https://graph.microsoft.com/v1.0/security/incidents"
    assert _filter(incident_call) == _filter(alert_call)
    assert incident_call["params"]["$expand"] == "alerts($select=id,severity,status)"
    assert [e.source_id for e in alerts.events] == ["da-1:low:new"]
    assert [e.source_id for e in incidents.events] == ["41:medium:active"]
    assert incidents.cursor == (NOW - sg.OVERLAP).isoformat()


# ── v2 source: the unified audit log (asynchronous query) ─────────────────


def _audit_record(i, operation, **audit) -> dict[str, Any]:
    data: dict[str, Any] = {"Workload": "Exchange", "ResultStatus": "True", "ClientIPAddress": "203.0.113.9"}
    data.update(audit)
    return {
        "id": f"ar-{i}",
        "createdDateTime": (NOW - timedelta(minutes=90 + i)).isoformat().replace("+00:00", "Z"),
        "auditLogRecordType": "ExchangeAdmin",
        "operation": operation,
        "service": "Exchange",
        "userType": "Admin",
        "userPrincipalName": "mallory@contoso.com",
        "objectId": "mallory@contoso.com\\Invoices",
        "auditData": data,
    }


def _query(status, query_id="q1"):
    return httpx.Response(200, json={"id": query_id, "status": status})


START_ISO = "2026-11-19T23:00:00+00:00"  # NOW - lookback 60 min - AUDIT_OVERLAP 180 min
END_ISO = "2026-11-20T02:45:00+00:00"  # NOW - AUDIT_LAG 15 min
PENDING = f"q:q1|{START_ISO}|{END_ISO}"  # the pre-2026-12-01 shape, without the creation stamp
PENDING_STAMPED = f"{PENDING}|{NOW.isoformat()}"  # created (or first seen) at NOW


def test_m365_audit_first_collect_creates_a_query_and_returns_a_pending_cursor():
    fake = FakeGraph()
    fake.replies.append(httpx.Response(201, json={"id": "q1", "status": "notStarted"}))
    result = sg.collect(_client(fake), "m365_audit", cursor=None, now=NOW)

    [call] = fake.graph_calls
    assert (call["method"], call["url"]) == ("POST", "https://graph.microsoft.com/v1.0/security/auditLog/queries")
    assert call["headers"]["Authorization"] == "Bearer tok-1"
    body = call["json"]
    assert body["@odata.type"] == "#microsoft.graph.security.auditLogQuery"
    assert (body["filterStartDateTime"], body["filterEndDateTime"]) == ("2026-11-19T23:00:00Z", "2026-11-20T02:45:00Z")
    assert body["operationFilters"] == list(sg.AUDIT_OPERATIONS)
    assert "New-InboxRule" in body["operationFilters"] and "SharingInvitationCreated" in body["operationFilters"]
    # The creation stamp (the analyst tool reads it back for its lag warning) and a per-call nonce (recovery).
    assert re.fullmatch(
        r"nymeria security bot 2026-11-19T23:00:00Z to 2026-11-20T02:45:00Z created 2026-11-20T03:00:00Z nonce [0-9a-f]{12}",
        body["displayName"],
    ), body["displayName"]
    assert result.status == "ok" and result.events == []
    assert result.cursor == PENDING_STAMPED
    assert "q1" in result.detail


def test_m365_audit_a_timed_out_create_recovers_its_query_from_the_list():
    posted: dict[str, str] = {}

    class Graph(FakeGraph):
        def __call__(self, method, url, **kwargs):
            if method == "POST" and url.endswith("/auditLog/queries"):
                self.calls.append({"method": method, "url": url, **kwargs})
                posted["name"] = kwargs["json"]["displayName"]
                raise httpx.ReadTimeout("read timed out")
            if method == "GET" and url.endswith("/auditLog/queries"):
                self.calls.append({"method": method, "url": url, **kwargs})
                return _page([{"id": "q-other", "displayName": "nymeria security bot x"}, {"id": "q-lost", "displayName": posted["name"]}])
            return super().__call__(method, url, **kwargs)

    result = sg.collect(_client(Graph()), "m365_audit", cursor=None, now=NOW)
    assert result.status == "ok" and result.cursor == f"q:q-lost|{START_ISO}|{END_ISO}|{NOW.isoformat()}"
    assert "q-lost" in result.detail


def test_m365_audit_a_running_query_is_only_checked_and_the_cursor_is_kept():
    fake = FakeGraph()
    fake.replies.append(_query("running"))
    result = sg.collect(_client(fake), "m365_audit", cursor=PENDING_STAMPED, now=NOW)
    [call] = fake.graph_calls
    assert (call["method"], call["url"]) == ("GET", "https://graph.microsoft.com/v1.0/security/auditLog/queries/q1")
    assert (result.status, result.events, result.cursor) == ("ok", [], PENDING_STAMPED)
    assert "running" in result.detail

    fake.replies.append(_query("notStarted"))
    assert sg.collect(_client(fake), "m365_audit", cursor=PENDING_STAMPED, now=NOW).cursor == PENDING_STAMPED


def test_m365_audit_a_succeeded_query_yields_deduped_events_and_moves_to_the_window_end():
    fake = FakeGraph()
    rule = _audit_record(
        1, "New-InboxRule", Parameters=[{"Name": "Name", "Value": "Invoices"}, {"Name": "ForwardTo", "Value": "attacker@evil.example"}]
    )
    link = _audit_record(
        2, "AnonymousLinkCreated", Workload="SharePoint", ClientIP="198.51.100.4", ClientIPAddress=None,
        ObjectId="https://contoso.sharepoint.com/sites/fin/Budget.xlsx", SourceFileName="Budget.xlsx", SharingLinkScope="Anonymous",
    )
    link.update(service="SharePoint", auditLogRecordType="SharePointSharingOperation", objectId="")
    fake.replies += [_query("succeeded"), _page([rule, link, dict(rule)])]  # the rule twice: deduped by id
    result = sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW)

    status_call, records_call = fake.graph_calls
    assert records_call["url"] == "https://graph.microsoft.com/v1.0/security/auditLog/queries/q1/records"
    assert records_call["params"]["$top"] == "500"
    assert result.status == "ok" and result.cursor == f"t:{END_ISO}"
    assert [e.source_id for e in result.events] == ["ar-2", "ar-1"]  # oldest first
    inbox, sharing = result.events[1], result.events[0]
    assert (inbox.source, inbox.kind, inbox.priority, inbox.actor, inbox.ip, inbox.target) == (
        "m365_audit", "audit_new_inboxrule", "high", "mallory@contoso.com", "203.0.113.9", "Invoices"
    )
    assert inbox.summary == "M365 audit New-InboxRule by mallory@contoso.com on Invoices (forwards mail)"
    assert inbox.detail["params"] == "Name=Invoices; ForwardTo=attacker@evil.example"
    assert inbox.detail["actions"] == "ForwardTo=attacker@evil.example"
    assert (sharing.priority, sharing.ip, sharing.target, sharing.detail["service"], sharing.detail["sharing_scope"]) == (
        "normal", "198.51.100.4", "Budget.xlsx", "SharePoint", "Anonymous"
    )


def test_m365_audit_a_throttled_partial_read_keeps_the_query_to_read_again():
    fake = FakeGraph()
    first = _audit_record(1, "Add-MailboxPermission")
    more = "https://graph.microsoft.com/v1.0/security/auditLog/queries/q1/records?$skiptoken=2"
    fake.replies += [_query("succeeded"), _page([first], next_link=more), httpx.Response(429, headers={"Retry-After": "120"})]
    result = sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW)
    assert [e.source_id for e in result.events] == ["ar-1"]
    assert result.status == "throttled" and result.cursor == PENDING and "read again" in result.detail


RETRY = "t:2026-11-20T02:00:00+00:00|2026-11-20T03:30:00+00:00"  # window start + overlap, NOW + backoff


def test_m365_audit_a_failed_or_vanished_query_retries_its_window_after_a_backoff():
    fake = FakeGraph()
    fake.replies.append(_query("failed"))
    failed = sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW)
    assert failed.status == "error" and failed.cursor == RETRY and failed.events == []
    assert "failed" in failed.detail and "queried again after 2026-11-20T03:30:00Z" in failed.detail

    fake.replies.append(httpx.Response(404, json={"error": {"code": "NotFound", "message": "Search request not found"}}))
    gone = sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW)
    assert gone.status == "error" and gone.cursor == RETRY

    # Inside the backoff nothing is asked for, however long past the 30-minute gate.
    calls = len(fake.graph_calls)
    waiting = sg.collect(_client(fake), "m365_audit", cursor=RETRY, now=NOW + timedelta(minutes=29))
    assert len(fake.graph_calls) == calls and waiting.status == "ok" and waiting.cursor == RETRY
    assert "after 2026-11-20T03:30:00Z" in waiting.detail

    # After it, the SAME window start is asked for again (not an hour wider).
    fake.replies.append(httpx.Response(201, json={"id": "q9", "status": "notStarted"}))
    retried = sg.collect(_client(fake), "m365_audit", cursor=RETRY, now=NOW + timedelta(minutes=31))
    body = fake.graph_calls[-1]["json"]
    assert body["filterStartDateTime"] == "2026-11-19T23:00:00Z" and body["filterEndDateTime"] == "2026-11-20T03:16:00Z"
    assert retried.status == "ok" and str(retried.cursor).startswith("q:q9|2026-11-19T23:00:00+00:00|")

    # A throttled status check keeps the pending query for next time.
    fake.replies.append(httpx.Response(429, headers={"Retry-After": "120"}))
    throttled = sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW)
    assert throttled.status == "throttled" and throttled.cursor == PENDING and throttled.retry_after_seconds == 120


def test_m365_audit_creates_no_new_query_until_the_window_adds_thirty_minutes():
    fake = FakeGraph()
    # last_end 02:20: the next window would end 02:45, only 25 new minutes.
    recent = f"t:{(NOW - timedelta(minutes=40)).isoformat()}"
    idle = sg.collect(_client(fake), "m365_audit", cursor=recent, now=NOW)
    assert fake.calls == [] and idle.status == "ok" and idle.cursor == recent
    assert "due after 2026-11-20T03:05:00Z" in idle.detail

    fake.replies.append(httpx.Response(201, json={"id": "q2", "status": "notStarted"}))
    due = sg.collect(_client(fake), "m365_audit", cursor=f"t:{(NOW - timedelta(minutes=45)).isoformat()}", now=NOW)
    body = fake.graph_calls[0]["json"]
    # [last_end - 180 min overlap, now - 15 min lag]
    assert (body["filterStartDateTime"], body["filterEndDateTime"]) == ("2026-11-19T23:15:00Z", "2026-11-20T02:45:00Z")
    assert due.cursor == f"q:q2|{(NOW - timedelta(minutes=225)).isoformat()}|{END_ISO}|{NOW.isoformat()}"


class _AuditService:
    """A unified audit log that answers each query with the records already
    PUBLISHED when the query was created (a record is published ``latency``
    after it happened), and succeeds every query at once."""

    def __init__(self, latency):
        self.latency = latency
        self.queries: dict[str, tuple[datetime, datetime, datetime]] = {}
        self.clock = NOW

    def __call__(self, method, url, **kwargs):
        if url.startswith(sg.LOGIN_ROOT):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 86400})
        if method == "POST":
            body = kwargs["json"]
            query_id = f"q{len(self.queries)}"
            start, end = sg.parse_time(body["filterStartDateTime"]), sg.parse_time(body["filterEndDateTime"])
            assert start is not None and end is not None
            self.queries[query_id] = (start, end, self.clock)
            return httpx.Response(201, json={"id": query_id, "status": "notStarted"})
        query_id = url.split("/queries/")[1].split("/")[0]
        if not url.endswith("/records"):
            return httpx.Response(200, json={"id": query_id, "status": "succeeded"})
        start, end, created = self.queries[query_id]
        records = []
        moment = start.replace(second=0, microsecond=0)
        while moment <= end:
            if moment >= start and moment + self.latency <= created:
                records.append(_audit_record(0, "New-InboxRule") | {"id": f"r-{moment:%H%M}", "createdDateTime": moment.isoformat()})
            moment += timedelta(minutes=5)
        return httpx.Response(200, json={"value": records})


def test_m365_audit_collects_every_record_published_within_the_tolerated_latency():
    # Exchange publishes 60 to 90 minutes late, sometimes later: polling every
    # two minutes for ten hours, every five-minute record that appears 150
    # minutes late is still collected once the cursor has warmed up.
    service = _AuditService(latency=timedelta(minutes=150))
    cursor, seen = None, set()
    for step in range(300):
        service.clock = NOW + timedelta(minutes=2 * step)
        client = _client(service, clock=lambda: service.clock.timestamp())
        result = sg.collect(client, "m365_audit", cursor=cursor, now=service.clock, max_events=5000)
        cursor = result.cursor
        seen.update(e.source_id for e in result.events)
    expected = {f"r-{NOW + timedelta(minutes=m):%H%M}" for m in range(240, 420, 5)}
    assert expected - seen == set()
    assert 18 <= len(service.queries) <= 22  # about one per 30 minutes, not one per 15


def test_m365_audit_an_unreadable_cursor_and_a_refused_create_keep_the_bot_going():
    fake = FakeGraph()
    fake.replies.append(httpx.Response(201, json={"id": "q3", "status": "notStarted"}))
    result = sg.collect(_client(fake), "m365_audit", cursor="q:nonsense", now=NOW)
    assert result.status == "ok" and str(result.cursor).startswith("q:q3|") and "unreadable" in result.detail

    fake.replies.append(httpx.Response(403, json={"error": {"code": "Forbidden", "message": "no"}}))
    refused = sg.collect(_client(fake), "m365_audit", cursor=None, now=NOW)
    assert refused.status == "forbidden" and "AuditLogsQuery.Read.All" in refused.detail and refused.cursor is None


@pytest.mark.parametrize(
    ("operation", "audit", "priority"),
    [
        ("New-InboxRule", {"Parameters": [{"Name": "Name", "Value": "x"}, {"Name": "ForwardTo", "Value": "a@b.c"}]}, "high"),
        ("Set-InboxRule", {"Parameters": [{"Name": "Identity", "Value": "x"}, {"Name": "RedirectTo", "Value": "a@b.c"}]}, "high"),
        ("New-InboxRule", {"Parameters": [{"Name": "Name", "Value": "x"}, {"Name": "DeleteMessage", "Value": "True"}]}, "high"),
        # Filing into Deleted Items IS a delete (owner decision 2026-12-01); the "Forward" in the NAME is not a forward.
        ("New-InboxRule", {"Parameters": [{"Name": "Name", "Value": "Forward later"}, {"Name": "MoveToFolder", "Value": "Deleted Items"}]}, "high"),
        ("New-InboxRule", {"Parameters": [{"Name": "Name", "Value": "Forward later"}, {"Name": "MoveToFolder", "Value": "Projects"}]}, "normal"),
        ("UpdateInboxRules", {"OperationProperties": [{"Name": "RuleOperation", "Value": "AddMailboxRule"},
                                                      {"Name": "RuleActions", "Value": "[{\"Type\":\"ForwardToRecipients\"}]"}]}, "high"),
        ("UpdateInboxRules", {"OperationProperties": [{"Name": "RuleOperation", "Value": "AddMailboxRule"},
                                                      {"Name": "RuleActions", "Value": "[{\"Type\":\"MoveToFolder\"}]"}]}, "normal"),
        ("Set-Mailbox", {"Parameters": [{"Name": "Identity", "Value": "x"}, {"Name": "ForwardingSmtpAddress", "Value": "smtp:a@b.c"}]}, "high"),
        ("Set-Mailbox", {"Parameters": [{"Name": "Identity", "Value": "x"}, {"Name": "DisplayName", "Value": "X"}]}, "normal"),
        ("Add-MailboxPermission", {}, "high"),
        ("Add-RecipientPermission", {}, "high"),
        ("New-TransportRule", {}, "high"),
        ("Set-TransportRule", {}, "high"),
        ("AnonymousLinkCreated", {"Workload": "SharePoint"}, "normal"),
        ("SharingInvitationCreated", {"Workload": "OneDrive", "TargetUserOrGroupName": "x@gmail.example", "TargetUserOrGroupType": "Guest"}, "normal"),
    ],
)
def test_audit_record_priority(operation, audit, priority):
    event = sg.normalize_audit_record(_audit_record(1, operation, **audit))
    assert event.priority == priority, event.summary
    assert event.detail["operation"] == operation


def test_audit_query_helpers_validate_ids_and_the_wait_polls_on_the_client_clock():
    fake = FakeGraph()
    for bad in ("../x", "a b", "", "q?x=1"):
        with pytest.raises(sg.GraphError):
            sg.audit_query_status(_client(fake), bad)
        with pytest.raises(sg.GraphError):
            sg.audit_query_records(_client(fake), bad, item_cap=10)
    assert fake.calls == []

    clock = Clock()
    slept: list[float] = []

    def tick(seconds: float) -> None:
        slept.append(seconds)
        clock.t += seconds

    fake.replies += [_query("notStarted"), _query("running"), _query("succeeded")]
    client = sg.GraphClient(_secret_cred(), request=fake, clock=clock, sleep=tick)
    assert sg.wait_audit_query(client, "q1", max_wait_seconds=60) == {"id": "q1", "status": "succeeded"}
    assert slept == [5.0, 5.0] and len(fake.graph_calls) == 3

    fake.replies += [_query("running"), _query("running")]
    assert sg.wait_audit_query(client, "q1", max_wait_seconds=6)["status"] == "running"  # one poll fits, the next would not
    assert len(fake.graph_calls) == 5


def test_post_sends_json_with_the_bearer_and_maps_a_403_to_the_permission():
    fake = FakeGraph()
    fake.replies.append(httpx.Response(403, json={"error": {"code": "Forbidden", "message": "nope"}}))
    with pytest.raises(sg.GraphError) as info:
        sg.run_hunting_query(_client(fake), "IdentityLogonEvents | take 1", timespan_days=99)
    assert info.value.status == "forbidden" and "ThreatHunting.Read.All" in info.value.detail
    [call] = fake.graph_calls
    assert (call["method"], call["url"]) == ("POST", "https://graph.microsoft.com/v1.0/security/runHuntingQuery")
    assert call["json"] == {"Query": "IdentityLogonEvents | take 1", "Timespan": "P30D"}  # days clamped to 30
    assert call["headers"]["Authorization"] == "Bearer tok-1" and call["params"] is None

    fake.replies.append(httpx.Response(200, json={"schema": [{"name": "Timestamp", "type": "DateTime"}, {"name": "AccountUpn", "type": "String"}],
                                                  "results": [{"Timestamp": "2026-11-20T01:00:00Z", "AccountUpn": "a@contoso.com"}]}))
    columns, rows = sg.run_hunting_query(_client(fake), "IdentityLogonEvents | take 1")
    assert columns == ["Timestamp", "AccountUpn"] and rows[0]["AccountUpn"] == "a@contoso.com"
    assert fake.graph_calls[-1]["json"]["Timespan"] == "P7D"
    with pytest.raises(sg.GraphError):
        sg.run_hunting_query(_client(fake), "   ")
    assert len(fake.graph_calls) == 2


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
    assert event.detail["device"] == "managed noncompliant"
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
        "status": "new",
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
        "defender", f"da-1:{severity}:new", "alice@contoso.com", "pc01.corp.local", "203.0.113.7"
    )
    assert event.detail["alert_id"] == "da-1" and event.detail["evidence"] == "3"
    assert event.event_time == datetime(2026, 11, 20, 2, 55, tzinfo=timezone.utc)  # created when never updated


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
    # Always beta (v1.0 has no event types and no authentication detail), interactive only unless asked.
    assert fake.graph_calls[0]["url"] == "https://graph.microsoft.com/beta/auditLogs/signIns"
    assert "signInEventTypes/any(t: t eq 'interactiveUser')" in flt

    fake.replies.append(_page([_beta_signin(2, 3, ["nonInteractiveUser"])]))
    events, _ = sg.lookup_signins(
        _client(fake), since=NOW - timedelta(hours=1), until=NOW, signin_types=["interactive", "non_interactive"]
    )
    assert fake.graph_calls[-1]["url"] == "https://graph.microsoft.com/beta/auditLogs/signIns"
    assert "signInEventTypes/any(t: t eq 'interactiveUser' or t eq 'nonInteractiveUser')" in _filter(fake.graph_calls[-1])
    assert events[0].detail["signin_type"] == "nonInteractiveUser"


# ── Analyst lookups: incidents, user profile, posture ─────────────────────


def test_incident_listing_filters_server_side_and_rejects_bad_values_before_any_call():
    fake = FakeGraph()
    with pytest.raises(sg.GraphError):
        sg.list_incidents(_client(fake), since=NOW - timedelta(days=7), until=NOW, min_severity="critical")
    with pytest.raises(sg.GraphError):
        sg.list_incidents(_client(fake), since=NOW - timedelta(days=7), until=NOW, status="open")
    assert fake.calls == []

    fake.replies.append(_page([_incident(), _incident(id="42", severity="high", lastUpdateDateTime="2026-11-20T02:59:00Z")]))
    events, more = sg.list_incidents(_client(fake), since=NOW - timedelta(days=7), until=NOW, min_severity="Medium", status="resolved", limit=10)
    [call] = fake.graph_calls
    flt = _filter(call)
    assert flt.startswith("lastUpdateDateTime ge 2026-11-13T03:00:00Z and lastUpdateDateTime le 2026-11-20T03:00:00Z")
    assert "(severity eq 'medium' or severity eq 'high')" in flt and "status eq 'resolved'" in flt
    assert call["params"]["$orderby"] == "lastUpdateDateTime desc" and call["params"]["$expand"].startswith("alerts(")
    assert [e.detail["incident_id"] for e in events] == ["42", "41"] and more is False  # newest update first


def test_incident_detail_expands_alerts_with_evidence_and_rejects_path_tricks():
    fake = FakeGraph()
    for bad in ("../41", "41/alerts", "4?1", ""):
        with pytest.raises(sg.GraphError):
            sg.incident_detail(_client(fake), bad)
    assert fake.calls == []
    fake.replies.append(httpx.Response(200, json=_incident(description="Lateral\nmovement", alerts=[
        {"id": "da-1", "title": "T1", "severity": "medium", "status": "new", "mitreTechniques": ["T1078"],
         "evidence": [{"@odata.type": "#microsoft.graph.security.ipEvidence", "ipAddress": "203.0.113.7", "verdict": "suspicious"}]}])))
    detail = sg.incident_detail(_client(fake), "41")
    assert fake.graph_calls[0]["url"] == "https://graph.microsoft.com/v1.0/security/incidents/41"
    assert fake.graph_calls[0]["params"] == {"$expand": "alerts"}
    assert detail["description"] == "Lateral movement" and detail["alert_count"] == 1 and detail["tags"] == "Lateral movement"
    [alert] = detail["alerts"]
    assert (alert["title"], alert["mitreTechniques"], alert["evidence_count"]) == ("T1", "T1078", 1)
    assert alert["evidence"][0]["ipAddress"] == "203.0.113.7"


def _profile_replies(fake, *, risk_reply=None):
    uid = "11111111-aaaa-bbbb-cccc-222222222222"
    fake.replies += [
        httpx.Response(200, json={"id": uid, "displayName": "Bob O'Brien", "userPrincipalName": "o'brien@contoso.com",
                                  "accountEnabled": True, "userType": "Member", "department": "Finance"}),
        httpx.Response(200, json={"id": uid, "signInActivity": {"lastSignInDateTime": "2026-11-20T01:00:00Z",
                                                                  "lastNonInteractiveSignInDateTime": "2026-11-20T02:00:00Z",
                                                                  "lastSignInRequestId": "r1"}}),
        _page([{"@odata.type": "#microsoft.graph.group", "displayName": "Finance"},
               {"@odata.type": "#microsoft.graph.directoryRole", "displayName": "Global Administrator",
                "roleTemplateId": "62e90394-69f5-4237-9190-012177145e10"},
               {"@odata.type": "#microsoft.graph.directoryRole", "displayName": "Global Reader", "roleTemplateId": "f2ef992c-3afb-46b9-b7cf-a126ee74c451"}]),
        httpx.Response(200, json={"id": uid, "isMfaRegistered": True, "isAdmin": True, "defaultMfaMethod": "microsoftAuthenticatorPush",
                                  "methodsRegistered": ["microsoftAuthenticatorPush", "mobilePhone"]}),
        risk_reply or _page([_risk(1, 50), dict(_risk(2, 10), riskLevel="high")]),
    ]
    return uid


def test_user_profile_reads_the_account_by_key_then_everything_else_by_object_id():
    fake = FakeGraph()
    uid = _profile_replies(fake)
    profile = sg.user_profile(_client(fake), "o'brien@contoso.com")

    urls = [c["url"] for c in fake.graph_calls]
    assert urls[0] == "https://graph.microsoft.com/v1.0/users/o%27brien%40contoso.com"
    assert fake.graph_calls[0]["params"]["$select"].startswith("id,displayName,userPrincipalName")
    assert urls[1] == f"https://graph.microsoft.com/v1.0/users/{uid}" and fake.graph_calls[1]["params"] == {"$select": "signInActivity"}
    assert urls[2] == f"https://graph.microsoft.com/v1.0/users/{uid}/transitiveMemberOf"
    assert urls[3] == f"https://graph.microsoft.com/v1.0/reports/authenticationMethods/userRegistrationDetails/{uid}"
    assert urls[4].endswith("/v1.0/identityProtection/riskDetections")
    assert _filter(fake.graph_calls[4]) == f"userId eq '{uid}'"
    assert profile["account"]["department"] == "Finance" and profile["account"]["accountEnabled"] == "True"
    assert profile["signin_activity"] == {"lastSignInDateTime": "2026-11-20T01:00:00Z", "lastNonInteractiveSignInDateTime": "2026-11-20T02:00:00Z"}
    assert profile["groups"] == ["Finance"] and profile["roles"] == ["Global Administrator (privileged)", "Global Reader"]
    assert profile["mfa"]["methodsRegistered"] == "microsoftAuthenticatorPush, mobilePhone" and profile["mfa"]["isAdmin"] == "True"
    assert [e.detail["risk"] for e in profile["risk"]] == ["high", "low"] and profile["notes"] == []


def test_user_profile_fails_soft_per_section_but_an_unknown_user_is_an_error():
    fake = FakeGraph()
    _profile_replies(fake, risk_reply=httpx.Response(403, json={"error": {"code": "Forbidden", "message": "no licence"}}))
    profile = sg.user_profile(_client(fake), "o'brien@contoso.com")
    assert profile["risk"] == [] and profile["groups"] == ["Finance"]
    assert len(profile["notes"]) == 1 and "IdentityRiskEvent.Read.All" in profile["notes"][0]

    fake.replies.append(httpx.Response(404, json={"error": {"code": "Request_ResourceNotFound", "message": "Resource does not exist"}}))
    with pytest.raises(sg.GraphError) as info:
        sg.user_profile(_client(fake), "nobody@contoso.com")
    assert info.value.status == "error" and "not found" in info.value.detail
    with pytest.raises(sg.GraphError):
        sg.user_profile(_client(fake), "../me")


def _policy(**extra):
    policy = {
        "displayName": "Require MFA for all users",
        "state": "enabled",
        "modifiedDateTime": "2026-10-01T00:00:00Z",
        "conditions": {
            "users": {"includeUsers": ["All"], "excludeUsers": ["break-glass-id"], "includeGroups": [], "includeRoles": []},
            "applications": {"includeApplications": ["All"], "excludeApplications": []},
            "clientAppTypes": ["all"],
            "locations": {"includeLocations": ["All"], "excludeLocations": ["AllTrusted"]},
            "signInRiskLevels": ["high", "medium"],
        },
        "grantControls": {"operator": "OR", "builtInControls": ["mfa", "compliantDevice"]},
        "sessionControls": {"signInFrequency": {"value": 1}, "persistentBrowser": None},
    }
    policy.update(extra)
    return policy


def test_tenant_posture_summarises_policies_locations_roles_and_mfa():
    fake = FakeGraph()
    fake.replies += [
        _page([_policy(), _policy(displayName="Block legacy auth", state="enabledForReportingButNotEnforced",
                                  conditions={"users": {"includeRoles": ["r1", "r2"]}, "applications": {"includeApplications": ["app1"]},
                                              "clientAppTypes": ["exchangeActiveSync", "other"]},
                                  grantControls={"operator": "OR", "builtInControls": ["block"]}, sessionControls=None)]),
        _page([{"@odata.type": "#microsoft.graph.ipNamedLocation", "displayName": "Office", "isTrusted": True,
                "ipRanges": [{"cidrAddress": "203.0.113.0/24"}]},
               {"@odata.type": "#microsoft.graph.countryNamedLocation", "displayName": "Home countries", "countriesAndRegions": ["AU", "NZ"]}]),
        httpx.Response(200, json={"isEnabled": False}),
        _page([
            {"roleDefinitionId": "62e90394-69f5-4237-9190-012177145e10", "directoryScopeId": "/",
             "principal": {"@odata.type": "#microsoft.graph.user", "userPrincipalName": "admin@contoso.com"}},
            {"roleDefinitionId": "62E90394-69F5-4237-9190-012177145E10", "directoryScopeId": "/",
             "principal": {"@odata.type": "#microsoft.graph.group", "displayName": "Tier0 admins"}},
            {"roleDefinitionId": "29232cdf-9323-42fd-ade2-1d097af3e4de", "directoryScopeId": "/administrativeUnits/au1",
             "principal": {"@odata.type": "#microsoft.graph.servicePrincipal", "displayName": "Mail tool"}},
            {"roleDefinitionId": "f2ef992c-3afb-46b9-b7cf-a126ee74c451", "directoryScopeId": "/",
             "principal": {"@odata.type": "#microsoft.graph.user", "userPrincipalName": "reader@contoso.com"}},
        ]),
        _page([
            {"userPrincipalName": "admin@contoso.com", "isMfaRegistered": True, "isAdmin": True, "userType": "member"},
            {"userPrincipalName": "bob@contoso.com", "isMfaRegistered": False, "isAdmin": False, "userType": "member"},
            {"userPrincipalName": "helpdesk@contoso.com", "isMfaRegistered": False, "isAdmin": True, "userType": "member"},
            {"userPrincipalName": "guest_gmail.com#EXT#@contoso.com", "isMfaRegistered": False, "isAdmin": False, "userType": "guest"},
        ]),
    ]
    posture = sg.tenant_posture(_client(fake))

    urls = [c["url"].rsplit("/", 1)[-1] for c in fake.graph_calls]
    assert urls == ["policies", "namedLocations", "identitySecurityDefaultsEnforcementPolicy", "roleAssignments", "userRegistrationDetails"]
    assert fake.graph_calls[3]["params"]["$expand"] == "principal($select=id,displayName,userPrincipalName)"
    mfa_policy, legacy = posture["policies"]
    assert mfa_policy == {
        "name": "Require MFA for all users", "state": "enabled", "users": "all (excluding 1 users)", "apps": "all",
        "conditions": "locations, sign-in risk high/medium", "grant": "OR: mfa, compliantDevice", "session": "signInFrequency",
        "modified": "2026-10-01 00:00Z",
    }
    assert (legacy["users"], legacy["apps"], legacy["conditions"], legacy["grant"]) == (
        "2 roles", "1 apps", "client apps exchangeActiveSync/other", "block"
    )
    assert posture["named_locations"] == [
        {"name": "Office", "type": "ip", "trusted": "true", "ranges": "203.0.113.0/24"},
        {"name": "Home countries", "type": "country", "trusted": "", "countries": "AU, NZ"},  # no isTrusted on a country location
    ]
    assert posture["security_defaults"] == "disabled"
    assert posture["role_holders"] == {
        "Global Administrator": ["admin@contoso.com", "Tier0 admins (group)"],
        "Exchange Administrator": ["Mail tool (app) (scope /administrativeUnits/au1)"],
    }  # Global Reader is not privileged; ids match case-insensitively
    assert posture["mfa"] == {
        "members": 3, "members_registered": 1, "guests": 1, "admins": 2,
        "members_without_mfa": ["bob@contoso.com", "helpdesk@contoso.com"], "admins_without_mfa": ["helpdesk@contoso.com"],
    }
    assert posture["notes"] == []


def test_tenant_posture_fails_soft_naming_each_missing_permission():
    fake = FakeGraph()
    denied = lambda: httpx.Response(403, json={"error": {"code": "Forbidden", "message": "Insufficient privileges"}})  # noqa: E731
    fake.replies += [denied(), _page([]), denied(), denied(), denied()]
    posture = sg.tenant_posture(_client(fake))
    assert posture["policies"] == [] and posture["named_locations"] == [] and posture["role_holders"] == {} and posture["mfa"] == {}
    notes = "\n".join(posture["notes"])
    assert len(posture["notes"]) == 4
    for permission in ("Policy.Read.All", "RoleManagement.Read.Directory", "UserAuthenticationMethod.Read.All"):
        assert permission in notes
    assert len(fake.graph_calls) == 5  # one denial never stops the next section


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


# ── 2026-12-01 harness-report fixes: honest empties and richer normalisers ──

UID = "11111111-aaaa-bbbb-cccc-222222222222"
HOUR_AGO = NOW - timedelta(hours=1)
LONG_FOLDER_ID = "AAMkAGI2TG93AAA=" + "Q" * 130  # an Exchange folder id, far past the 200-char display cut


def _directory_audit(i, actor_upn, actor_id=UID, **extra):
    record = {
        "id": f"au-{i}",
        "activityDateTime": (NOW - timedelta(minutes=i)).isoformat().replace("+00:00", "Z"),
        "activityDisplayName": "Update user",
        "category": "UserManagement",
        "result": "success",
        "initiatedBy": {"user": {"id": actor_id, "userPrincipalName": actor_upn}},
        "targetResources": [{"userPrincipalName": "bob@contoso.com", "type": "User"}],
    }
    record.update(extra)
    return record


class _CaseSensitiveDirectory:
    """A Graph that keeps directory audits in the directory's casing and
    compares ``eq`` case-sensitively (the live tenant, 2026-11-30), while
    ``/users/{key}`` resolves case-insensitively. ``users`` maps a
    lower-cased UPN to its object id."""

    def __init__(self, records, users):
        self.records = records
        self.users = users
        self.calls: list[dict] = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if url.startswith(sg.LOGIN_ROOT):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if "/users/" in url:
            key = unquote(url.rsplit("/users/", 1)[1]).lower()
            if key in self.users:
                return httpx.Response(200, json={"id": self.users[key]})
            return httpx.Response(404, json={"error": {"code": "Request_ResourceNotFound", "message": "no such user"}})
        flt = kwargs["params"]["$filter"]
        wanted_ids = re.findall(r"initiatedBy/user/id eq '([^']+)'", flt)
        wanted_upns = re.findall(r"initiatedBy/user/userPrincipalName eq '([^']+)'", flt)
        hits = [
            r
            for r in self.records
            if (not wanted_ids or r["initiatedBy"]["user"]["id"] in wanted_ids)
            and (not wanted_upns or r["initiatedBy"]["user"]["userPrincipalName"] in wanted_upns)
        ]
        return httpx.Response(200, json={"value": hits})

    @property
    def graph_calls(self):
        return [c for c in self.calls if not c["url"].startswith(sg.LOGIN_ROOT)]


def test_directory_audit_actor_is_resolved_to_its_object_id_so_any_casing_matches():
    graph = _CaseSensitiveDirectory([_directory_audit(1, "Global-Admin@contoso.com")], {"global-admin@contoso.com": UID})
    found = sg.lookup_directory_audits(_client(graph), since=HOUR_AGO, until=NOW, actor="global-admin@contoso.com")

    lookup, audits = graph.graph_calls
    assert lookup["url"] == "https://graph.microsoft.com/v1.0/users/global-admin%40contoso.com"
    assert lookup["params"] == {"$select": "id"}
    assert f"initiatedBy/user/id eq '{UID}'" in _filter(audits) and "userPrincipalName" not in _filter(audits)
    assert [e.source_id for e in found.events] == ["au-1"] and found.actor_note == ""
    assert found.records[0]["id"] == "au-1" and found.truncated is False


def test_an_unresolvable_actor_falls_back_to_the_upn_as_typed_or_lower_cased_and_says_so():
    stored = _directory_audit(1, "Global-Admin@contoso.com")
    graph = _CaseSensitiveDirectory([stored], {})  # deleted account: the directory has no entry
    found = sg.lookup_directory_audits(_client(graph), since=HOUR_AGO, until=NOW, actor="Global-Admin@contoso.com")
    assert (
        "(initiatedBy/user/userPrincipalName eq 'Global-Admin@contoso.com' or "
        "initiatedBy/user/userPrincipalName eq 'global-admin@contoso.com')"
    ) in _filter(graph.graph_calls[-1])
    assert [e.source_id for e in found.events] == ["au-1"]
    assert "not found in the directory" in found.actor_note and "case-sensitively" in found.actor_note

    # Typed in lower case already: one clause, and the stored casing is missed (the note warns of exactly that).
    graph = _CaseSensitiveDirectory([stored], {})
    found = sg.lookup_directory_audits(_client(graph), since=HOUR_AGO, until=NOW, actor="global-admin@contoso.com")
    assert _filter(graph.graph_calls[-1]).count("userPrincipalName eq") == 1 and found.events == []
    assert "global-admin@contoso.com" in found.actor_note

    # Forbidden (no Directory.Read.All) falls back too and names the permission; a throttle is not a reason to guess.
    fake = FakeGraph()
    fake.replies += [httpx.Response(403, json={"error": {"code": "Authorization_RequestDenied", "message": "no"}}), _page([])]
    found = sg.lookup_directory_audits(_client(fake), since=HOUR_AGO, until=NOW, actor="x@contoso.com")
    assert "Directory.Read.All" in found.actor_note and "userPrincipalName eq 'x@contoso.com'" in _filter(fake.graph_calls[-1])
    fake.replies.append(httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(sg.GraphError) as info:
        sg.lookup_directory_audits(_client(fake), since=HOUR_AGO, until=NOW, actor="x@contoso.com")
    assert info.value.status == "throttled"
    # A key that is not a UPN or id is never sent to /users.
    fake.replies.append(_page([]))
    found = sg.lookup_directory_audits(_client(fake), since=HOUR_AGO, until=NOW, actor="who knows?")
    assert fake.graph_calls[-1]["url"].endswith("/directoryAudits") and "not a user principal name" in found.actor_note


def _app_role_grant() -> dict[str, Any]:
    return {
        "id": "au-9",
        "activityDateTime": "2026-11-20T02:50:00Z",
        "activityDisplayName": "Add app role assignment grant to user",
        "category": "ApplicationManagement",
        "result": "success",
        "initiatedBy": {"user": {"id": UID, "userPrincipalName": "Global-Admin@contoso.com"}},
        "targetResources": [
            {
                "id": "sp-1",
                "displayName": "ExampleSharePointApp",
                "type": "ServicePrincipal",
                "modifiedProperties": [
                    {"displayName": "AppRole.Id", "oldValue": None, "newValue": "\"00000000-0000-0000-0000-000000000000\""},
                    {"displayName": "DelegatedPermissionGrant.Scope", "oldValue": "\"User.Read\"",
                     "newValue": "[\"User.Read\",\"Mail.ReadWrite\",\"offline_access\"]"},
                    {"displayName": "User.UPN", "oldValue": None, "newValue": "\"victim@contoso.com\""},
                ],
            },
            {"id": "u-7", "userPrincipalName": "victim@contoso.com", "type": "User", "modifiedProperties": []},
        ],
    }


def test_a_directory_audit_names_every_target_and_an_allowlisted_activity_carries_old_and_new_values():
    event = sg.normalize_directory_audit(_app_role_grant())
    assert event.target == "ExampleSharePointApp (+1 more)"
    assert event.detail["targets"] == "ExampleSharePointApp, victim@contoso.com"
    assert event.detail["changed"] == "AppRole.Id, DelegatedPermissionGrant.Scope, User.UPN"
    assert event.detail["changes"] == (
        "AppRole.Id: 00000000-0000-0000-0000-000000000000; "
        "DelegatedPermissionGrant.Scope: User.Read -> User.Read, Mail.ReadWrite, offline_access; "
        "User.UPN: victim@contoso.com"
    )
    # A routine activity keeps the property names only, and one target needs no list.
    routine = sg.normalize_directory_audit(_audit("Update user"))
    assert routine.detail["changed"] == "Role.DisplayName"
    assert "changes" not in routine.detail and "targets" not in routine.detail
    # A removed value says so; a value cut at 80 on the line is whole for the tool.
    record = _app_role_grant()
    props = record["targetResources"][0]["modifiedProperties"]
    props[1]["newValue"] = json.dumps(["https://evil.example/" + "x" * 200])
    props[0]["newValue"] = None
    props[0]["oldValue"] = "\"old-role\""
    cut = sg.normalize_directory_audit(record).detail["changes"]
    assert cut.startswith("AppRole.Id: old-role -> (removed); DelegatedPermissionGrant.Scope: User.Read -> https://evil.example/" + "x" * 20)
    assert "x" * 100 not in cut
    assert sg.directory_audit_changes(record)[1] == ("DelegatedPermissionGrant.Scope", "User.Read", "https://evil.example/" + "x" * 200)


def test_the_target_filter_sees_every_target_of_a_record():
    fake = FakeGraph()
    fake.replies.append(_page([_app_role_grant(), _directory_audit(2, "admin@contoso.com")]))
    found = sg.lookup_directory_audits(_client(fake), since=HOUR_AGO, until=NOW, target="VICTIM@")
    assert [e.source_id for e in found.events] == ["au-9"] and [r["id"] for r in found.records] == ["au-9"]


def test_an_expanded_ipv6_ip_filter_is_compressed_and_a_non_address_is_refused():
    fake = FakeGraph()
    fake.replies += [_page([]), _page([])]
    sg.lookup_signins(_client(fake), since=HOUR_AGO, until=NOW, ip="2001:0db8:0000:0000:0000:0000:0000:0001")
    assert "ipAddress eq '2001:db8::1'" in _filter(fake.graph_calls[-1])
    sg.lookup_signins(_client(fake), since=HOUR_AGO, until=NOW, ip=" 203.0.113.5 ")
    assert "ipAddress eq '203.0.113.5'" in _filter(fake.graph_calls[-1])
    with pytest.raises(ValueError, match="IPv4 or IPv6"):
        sg.lookup_signins(_client(fake), since=HOUR_AGO, until=NOW, ip="203.0.113.5:443")
    assert len(fake.graph_calls) == 2


def test_signin_types_and_app_filter_build_one_event_type_clause_on_beta():
    fake = FakeGraph()
    fake.replies.append(_page([_beta_signin(1, 1, ["servicePrincipal"], userPrincipalName="", appDisplayName="ExampleSharePointApp",
                                            servicePrincipalName="ExampleSharePointApp", ipAddress="198.51.100.25")]))
    events, _ = sg.lookup_signins(
        _client(fake), since=HOUR_AGO, until=NOW, signin_types=["service_principal"], app="ExampleSharePointApp"
    )
    [call] = fake.graph_calls
    assert call["url"] == "https://graph.microsoft.com/beta/auditLogs/signIns"
    assert "signInEventTypes/any(t: t eq 'servicePrincipal')" in _filter(call)
    assert "appDisplayName eq 'ExampleSharePointApp'" in _filter(call) and "appId" not in _filter(call)
    [event] = events
    assert (event.detail["signin_type"], event.ip, event.actor) == ("servicePrincipal", "198.51.100.25", "ExampleSharePointApp")

    # A GUID app filters on appId; several types make ONE clause in canonical order.
    fake.replies.append(_page([]))
    sg.lookup_signins(_client(fake), since=HOUR_AGO, until=NOW, signin_types=["managed_identity", "interactive"], app="11112222-3333-4444-5555-666677778888")
    flt = _filter(fake.graph_calls[-1])
    assert "signInEventTypes/any(t: t eq 'interactiveUser' or t eq 'managedIdentity')" in flt
    assert "appId eq '11112222-3333-4444-5555-666677778888'" in flt and flt.count("signInEventTypes") == 1


def test_parse_signin_types_accepts_spellings_keeps_the_alias_and_rejects_unknown_names():
    assert sg.parse_signin_types("") == ["interactive"]
    assert sg.parse_signin_types("", include_non_interactive=True) == ["interactive", "non_interactive"]
    assert sg.parse_signin_types("service principal, Non-Interactive") == ["non_interactive", "service_principal"]
    assert sg.parse_signin_types("service_principal", include_non_interactive=True) == ["non_interactive", "service_principal"]
    with pytest.raises(ValueError, match="unknown: guest"):
        sg.parse_signin_types("interactive, guest")


def test_signin_auth_detail_and_device_flags_fit_the_twelve_key_budget():
    record = _beta_signin(
        1, 2, ["interactiveUser"],
        authenticationRequirement="multiFactorAuthentication",
        authenticationDetails=[
            {"authenticationMethod": "Password", "succeeded": True},
            {"authenticationMethod": "Mobile app notification", "succeeded": False},
            {"authenticationMethod": "Passkey (device-bound)", "succeeded": True},
            {"authenticationMethod": "Passkey (device-bound)", "succeeded": True},
        ],
        resourceDisplayName="Microsoft Graph", clientAppUsed="Browser", conditionalAccessStatus="success", riskLevelDuringSignIn="low",
    )
    record["deviceDetail"]["operatingSystem"] = "Windows 11"
    event = sg.normalize_signin(record)
    assert event.detail["auth"] == "mfa: Password + Passkey (device-bound)"
    assert event.detail["device"] == "managed noncompliant"
    # Every fact of a full record renders: the dict is exactly the 12 keys SecurityEvent keeps.
    assert set(event.detail) == {
        "result", "error_code", "signin_type", "country", "app", "resource", "client_app", "device", "os", "risk", "ca", "auth"
    }
    assert sg.normalize_signin(_beta_signin(2, 1, ["interactiveUser"], authenticationRequirement="singleFactorAuthentication")).detail["auth"] == "single"
    assert sg.normalize_signin(_beta_signin(3, 1, ["interactiveUser"], authenticationDetails=[
        {"authenticationMethod": "Previously satisfied", "succeeded": True}])).detail["auth"] == "Previously satisfied"
    assert "auth" not in sg.normalize_signin(_signin(4, 1)).detail  # a v1.0 record
    assert sg.normalize_signin(_signin(5, 1, deviceDetail={"displayName": "PC", "isManaged": False})).detail["device"] == "unmanaged"
    assert "device" not in sg.normalize_signin(_signin(6, 1, deviceDetail={})).detail


def test_the_auth_method_filter_matches_client_side_over_a_full_fetch():
    fake = FakeGraph()
    fake.replies.append(_page([
        _beta_signin(1, 1, ["interactiveUser"], authenticationDetails=[{"authenticationMethod": "Password", "succeeded": True}]),
        _beta_signin(2, 2, ["interactiveUser"], authenticationDetails=[{"authenticationMethod": "Passkey (device-bound)", "succeeded": True}]),
    ]))
    events, more = sg.lookup_signins(_client(fake), since=HOUR_AGO, until=NOW, auth_method="PASSKEY", limit=1)
    assert fake.graph_calls[0]["params"]["$top"] == "500"
    assert [e.source_id for e in events] == ["si-2"] and more is False


@pytest.mark.parametrize(
    ("operation", "params", "priority", "label"),
    [
        # Outlook's constant companions must not count (every rule carries them).
        ("New-InboxRule", {"Name": "Security", "AlwaysDeleteOutlookRulesBlob": "False", "Force": "False", "MoveToFolder": "Security"}, "normal", ""),
        ("Set-InboxRule", {"Identity": "Rule1", "AlwaysDeleteOutlookRulesBlob": "False", "ApplyCategory": "Blue", "MarkImportance": "High"}, "normal", ""),
        ("Set-Mailbox", {"Identity": "x", "SCLDeleteEnabled": "False"}, "normal", ""),
        ("Set-Mailbox", {"Identity": "x", "ForwardingSmtpAddress": "$null", "DeliverToMailboxAndForward": "False"}, "normal", ""),  # a forward REMOVED
        ("New-InboxRule", {"Name": "Invoices", "AlwaysDeleteOutlookRulesBlob": "False", "ForwardTo": "attacker@evil.example"}, "high", "(forwards mail)"),
        ("Set-InboxRule", {"Identity": "x", "RedirectTo": "a@b.c"}, "high", "(redirects mail)"),
        ("New-InboxRule", {"Name": "x", "DeleteMessage": "True"}, "high", "(deletes mail)"),
        ("New-InboxRule", {"Name": "x", "ForwardAsAttachmentTo": "a@b.c", "SoftDeleteMessage": "True"}, "high", "(forwards and deletes mail)"),
        ("Set-Mailbox", {"Identity": "x", "ForwardingSmtpAddress": "smtp:a@b.c", "DeliverToMailboxAndForward": "True"}, "high", "(forwards mail)"),
        ("New-InboxRule", {"Name": ".", "MarkAsRead": "True", "MoveToFolder": "mallory@contoso.com:\\RSS Feeds"}, "high", "(hides mail)"),
        ("New-InboxRule", {"Name": ".", "MarkAsRead": "True", "MoveToFolder": "Archive"}, "high", "(hides mail)"),
        ("New-InboxRule", {"Name": ".", "MarkAsRead": "True", "MoveToFolder": "Projects"}, "normal", ""),  # read, but an ordinary folder
        ("New-InboxRule", {"Name": ".", "MoveToFolder": "RSS Feeds"}, "high", "(hides mail)"),  # the hiding folder alone is the pattern
        ("UpdateInboxRules", {"RuleOperation": "AddMailboxRule",
                              "RuleActions": '[{"Type":"MarkAsRead"},{"Type":"MoveToFolder","FolderName":"RSS Subscriptions"}]'}, "high", "(hides mail)"),
        ("UpdateInboxRules", {"RuleOperation": "AddMailboxRule", "RuleActions": '[{"Type":"ForwardToRecipients"},{"Type":"Delete"}]'}, "high", "(forwards and deletes mail)"),
        # Review round 1: Deleted Items is a delete; folder names match whole (leaf), not as substrings.
        ("New-InboxRule", {"Name": ".", "MoveToFolder": "mallory@contoso.com:\\Deleted Items"}, "high", "(deletes mail)"),
        ("New-InboxRule", {"Name": ".", "MarkAsRead": "True", "MoveToFolder": "Archived Projects"}, "normal", ""),
        ("UpdateInboxRules", {"RuleOperation": "AddMailboxRule",
                              "RuleActions": '[{"Type":"MarkAsRead"},{"Type":"MoveToFolder","FolderName":"Release Notes"}]'}, "normal", ""),
        ("UpdateInboxRules", {"RuleOperation": "AddMailboxRule", "RuleActions": '[{"Type":"MoveToFolder","FolderName":"Junk Email"}]'}, "high", "(hides mail)"),
        # A forward past the 200-char display cut (a long FolderId before it) must still classify.
        ("UpdateInboxRules", {"RuleOperation": "AddMailboxRule",
                              "RuleActions": '[{"Type":"MarkAsRead"},{"Type":"MoveToFolder","FolderId":"' + LONG_FOLDER_ID + '"},'
                                             '{"Type":"ForwardToRecipients","Recipients":["x@evil.example"]}]'}, "high", "(forwards mail)"),
    ],
)
def test_rule_classification_reads_action_parameters_not_parameter_names(operation, params, priority, label):
    key = "OperationProperties" if operation == "UpdateInboxRules" else "Parameters"
    event = sg.normalize_audit_record(_audit_record(1, operation, **{key: [{"Name": n, "Value": v} for n, v in params.items()]}))
    assert event.priority == priority, event.summary
    if label:
        assert event.summary.endswith(label), event.summary
    else:
        assert "mail)" not in event.summary, event.summary


def test_a_ual_azure_ad_record_takes_its_pairs_from_modified_properties_and_its_target_from_the_user_upn():
    sp_id = "11112222-3333-4444-5555-666677778888"
    record = _audit_record(
        3, "Add app role assignment grant to user.", Workload="AzureActiveDirectory", ClientIPAddress=None, ActorIpAddress="203.0.113.77",
        ObjectId=sp_id,
        Target=[{"ID": sp_id, "Type": 2}, {"ID": "victim@contoso.com", "Type": 5}],
        ModifiedProperties=[
            {"Name": "AppRole.Id", "NewValue": "00000000-0000-0000-0000-000000000000", "OldValue": ""},
            {"Name": "User.UPN", "NewValue": "victim@contoso.com", "OldValue": ""},
            {"Name": "ServicePrincipal.DisplayName", "NewValue": "Backup Agent", "OldValue": "Old Agent"},
        ],
        ExtendedProperties=[{"Name": "additionalDetails", "Value": "{\"AppId\":\"" + sp_id + "\"}"}, {"Name": "extendedAuditEventCategory", "Value": "User"}],
    )
    record.update(service="AzureActiveDirectory", auditLogRecordType="AzureActiveDirectory", objectId=sp_id)
    event = sg.normalize_audit_record(record)
    assert event.detail["params"] == (
        "AppRole.Id=00000000-0000-0000-0000-000000000000; User.UPN=victim@contoso.com; "
        f"ServicePrincipal.DisplayName=Backup Agent (was Old Agent); AppId={sp_id}"
    )
    assert (event.target, event.ip, event.detail["object"]) == ("victim@contoso.com", "203.0.113.77", sp_id)
    assert event.summary == "M365 audit Add app role assignment grant to user. by mallory@contoso.com on victim@contoso.com"
    assert "actions" not in event.detail and event.priority == "normal"
    # Without a User.UPN property the UPN-shaped Target id is used, then the first id, then the object.
    del record["auditData"]["ModifiedProperties"][1]
    assert sg.normalize_audit_record(record).target == "victim@contoso.com"
    record["auditData"]["Target"] = [{"ID": sp_id, "Type": 2}]
    assert sg.normalize_audit_record(record).target == sp_id


def test_m365_audit_a_query_pending_past_the_age_limit_is_treated_as_failed_and_its_window_retried():
    fake = FakeGraph()
    stale = f"{PENDING}|{(NOW - timedelta(hours=2, minutes=1)).isoformat()}"
    fake.replies.append(_query("running"))
    result = sg.collect(_client(fake), "m365_audit", cursor=stale, now=NOW)
    assert result.status == "error" and result.cursor == RETRY and result.events == []
    assert "running since 2026-11-20T00:59:00Z" in result.detail and "2 h limit" in result.detail
    assert "queried again after 2026-11-20T03:30:00Z" in result.detail

    # Just inside the limit: still waiting, cursor kept as is.
    fresh = f"{PENDING}|{(NOW - timedelta(hours=1, minutes=59)).isoformat()}"
    fake.replies.append(_query("running"))
    waiting = sg.collect(_client(fake), "m365_audit", cursor=fresh, now=NOW)
    assert waiting.status == "ok" and waiting.cursor == fresh

    # A cursor written before the stamp existed is stamped when first seen, so it ages from there.
    fake.replies.append(_query("notStarted"))
    assert sg.collect(_client(fake), "m365_audit", cursor=PENDING, now=NOW).cursor == PENDING_STAMPED

    # A fourth part that is not a time makes the cursor unreadable (default lookback, new query).
    fake.replies.append(httpx.Response(201, json={"id": "q5", "status": "notStarted"}))
    assert "unreadable" in sg.collect(_client(fake), "m365_audit", cursor=f"{PENDING}|nonsense", now=NOW).detail


def test_a_query_creation_timeout_recovers_the_id_by_its_nonce_or_says_the_outcome_is_unknown():
    posted: dict[str, str] = {}

    class TimingOutGraph(FakeGraph):
        def __call__(self, method, url, **kwargs):
            if method == "POST" and url.endswith("/auditLog/queries"):
                self.calls.append({"method": method, "url": url, **kwargs})
                posted["name"] = kwargs["json"]["displayName"]
                raise httpx.ReadTimeout("read timed out")
            return super().__call__(method, url, **kwargs)

    graph = TimingOutGraph()
    client = _client(graph)
    name = "nymeria audit search 2026-11-20 00:00Z to 2026-11-20 02:00Z"
    stamped = f"{name} created 2026-11-20T03:00:00Z nonce abc123def456"
    graph.replies.append(_page([
        {"id": "q-old", "displayName": "nymeria audit search 2026-11-19 nonce 000000000000"},
        {"id": "q-new", "displayName": stamped},
    ]))
    query_id = sg.create_audit_query(client, since=NOW - timedelta(hours=3), until=HOUR_AGO, operations=["New-InboxRule"],
                                     name=name, created=NOW, nonce="abc123def456")
    assert query_id == "q-new" and posted["name"] == stamped
    post, listing = graph.graph_calls
    assert (listing["method"], listing["url"]) == ("GET", "https://graph.microsoft.com/v1.0/security/auditLog/queries")

    # No listed query carries the marker: the outcome is unknown, and said so.
    graph.replies.append(_page([{"id": "q-old", "displayName": "other"}]))
    with pytest.raises(sg.GraphError) as info:
        sg.create_audit_query(client, since=NOW - timedelta(hours=3), until=HOUR_AGO, nonce="abc123def456")
    assert "unknown" in info.value.detail and "quota" in info.value.detail and "listing" not in info.value.detail
    # The listing failing too is reported inside that error.
    graph.replies.append(httpx.Response(503, json={"error": {"code": "ServiceUnavailable", "message": "busy"}}))
    with pytest.raises(sg.GraphError) as info:
        sg.create_audit_query(client, since=NOW - timedelta(hours=3), until=HOUR_AGO, nonce="abc123def456")
    assert "listing the queries" in info.value.detail and "busy" in info.value.detail
    # Without a nonce the transport error propagates as is, and nothing is listed.
    calls = len(graph.graph_calls)
    with pytest.raises(sg.GraphTransportError):
        sg.create_audit_query(client, since=NOW - timedelta(hours=3), until=HOUR_AGO)
    assert len(graph.graph_calls) == calls + 1


def test_a_connect_failure_never_triggers_the_recovery_scan_and_a_budget_cut_scan_says_so():
    # Connect phase: the request never reached Graph, so no query can exist; nothing is listed.
    fake = FakeGraph()
    fake.replies.append(httpx.ConnectTimeout("no route to host"))
    with pytest.raises(sg.GraphTransportError) as info:
        sg.create_audit_query(_client(fake), since=NOW - timedelta(hours=3), until=HOUR_AGO, nonce="abc123def456")
    assert info.value.reached is False and len(fake.graph_calls) == 1
    fake.replies.append(httpx.ConnectError("refused"))
    with pytest.raises(sg.GraphTransportError):
        sg.create_audit_query(_client(fake), since=NOW - timedelta(hours=3), until=HOUR_AGO, nonce="abc123def456")
    assert len(fake.graph_calls) == 2

    # Sent, no answer, and the budget runs out after the first page of the list: the error must not claim the
    # marker is absent from a list it mostly never read.
    clock = Clock()
    fake = FakeGraph()
    link = "https://graph.microsoft.com/v1.0/security/auditLog/queries?$skiptoken=2"
    fake.replies += [httpx.ReadTimeout("timed out"), _page([{"id": "q-other", "displayName": "x"}], link)]
    client = sg.GraphClient(_secret_cred(), request=_slow(fake, clock, graph_seconds=45), clock=clock, deadline_seconds=90)
    with pytest.raises(sg.GraphError) as info:
        sg.create_audit_query(client, since=NOW - timedelta(hours=3), until=HOUR_AGO, nonce="abc123def456")
    assert "could only be partly read" in info.value.detail and "unknown" in info.value.detail
    assert len(fake.graph_calls) == 2  # the POST and one page; the second page did not fit the budget
    # The helper reports (id, cut): a hit on a fully read list, and no hit on a list the page cap cut.
    fake.replies.append(_page([{"id": "q-hit", "displayName": "y nonce abc123def456"}]))
    assert sg.find_audit_query(_client(fake), "nonce abc123def456") == ("q-hit", False)
    fake.replies.append(_page([{"id": "q-other", "displayName": "x"}], link))
    assert sg.find_audit_query(_client(fake), "nonce abc123def456", page_cap=1) == ("", True)
