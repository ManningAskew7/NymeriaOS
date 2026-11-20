"""POST /security/collect and GET /security/devices (api/routers/security_logs.py).

Plan behaviours 11, 12 and 14 at the HTTP surface: only an admin token may
call (acting as the owner), the credential read is the EFFECTIVE user's,
Graph failures come back as per-source statuses rather than errors, and the
response carries SecurityEvent dicts plus the cursor to send back.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx
import pytest

from nymeria.core import security_graph as sg
from nymeria.core.accounts import AccountsRepo
from nymeria.tools import security_logs as tools_mod

# The route runs on the real clock, so a cursor must sit in the real past.
RECENT = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeAgent:
    def __init__(self, data_dir: Path):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")

    def sync_agent_tools(self):
        pass


def _user(agent: FakeAgent, user_id: str, role: Literal["admin", "user"] = "user") -> str:
    agent.accounts_repo.create_user(user_id, f"{user_id}@example.com", user_id.title(), role=role)
    return agent.accounts_repo.issue_token(user_id)


CRED = sg.GraphAppCredential(
    tenant_id="11111111-2222-3333-4444-555555555555",
    client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    client_secret="s3cret",
)


@pytest.fixture
def graph(monkeypatch):
    """Fake Graph behind the default transport, plus a recording credential resolver."""
    sg.clear_token_cache()
    state = {"resolved_for": [], "calls": [], "replies": {}, "creds": {"owner": CRED}}

    def fake_request(method, url, **kwargs):
        state["calls"].append((method, url, kwargs))
        if url.startswith(sg.LOGIN_ROOT):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        for path, reply in state["replies"].items():
            if url.startswith(sg.GRAPH_ROOT + path):
                return reply() if callable(reply) else reply
        return httpx.Response(200, json={"value": []})

    def fake_resolve(user_id, consumer):
        state["resolved_for"].append((user_id, consumer))
        if user_id not in state["creds"]:
            raise tools_mod.CredentialNotConfigured("No microsoft_security credential is available.")
        return state["creds"][user_id]

    monkeypatch.setattr(sg, "_policy_request", fake_request)
    monkeypatch.setattr(tools_mod, "resolve_security_credential", fake_resolve)
    yield state
    sg.clear_token_cache()


@pytest.fixture
def api(tmp_path, api_client_builder):
    agent = FakeAgent(tmp_path)
    client = api_client_builder.client(agent, api_client_builder.settings(tmp_path))
    tokens = {
        "admin": _user(agent, "svc", role="admin"),
        "owner": _user(agent, "owner"),
        "mallory": _user(agent, "mallory"),
    }
    return client, tokens, api_client_builder.auth


def test_non_admin_callers_are_refused_with_or_without_act_as(api, graph):
    client, tokens, auth = api
    for headers in (
        auth(tokens["owner"]),
        auth(tokens["mallory"], **{"X-Nymeria-Act-As": "owner"}),
        auth(tokens["owner"], **{"X-Nymeria-Act-As": "owner"}),
    ):
        assert client.post("/security/collect", json={}, headers=headers).status_code == 403
        assert client.get("/security/devices", headers=headers).status_code == 403
    assert client.post("/security/collect", json={}).status_code == 401
    assert graph["resolved_for"] == [] and graph["calls"] == []


def test_admin_acting_as_the_owner_collects_with_the_owners_credential(api, graph):
    client, tokens, auth = api
    graph["replies"]["/v1.0/auditLogs/signIns"] = httpx.Response(
        200,
        json={
            "value": [
                {
                    "id": "si-1",
                    "createdDateTime": "2026-11-20T02:59:00Z",
                    "userPrincipalName": "alice@contoso.com",
                    "appDisplayName": "Office 365",
                    "ipAddress": "203.0.113.5",
                    "status": {"errorCode": 0},
                    "riskLevelDuringSignIn": "high",
                }
            ]
        },
    )
    resp = client.post(
        "/security/collect",
        json={
            "sources": ["entra_signins", "entra_audits"],
            "cursors": {"entra_signins": RECENT, "entra_audits": None},
            "max_events": 50,
        },
        headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}),
    )
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert set(results) == {"entra_signins", "entra_audits"}
    assert graph["resolved_for"] == [("owner", "security_collect")]
    signins = results["entra_signins"]
    assert signins["status"] == "ok" and signins["retry_after_seconds"] is None
    [event] = signins["events"]
    assert (event["source"], event["source_id"], event["priority"], event["actor"]) == (
        "entra_signin", "si-1", "high", "alice@contoso.com"
    )
    assert event["tags"] == [] and event["seq"] == 0
    assert signins["cursor"] and signins["cursor"] != RECENT
    filters = [kw["params"]["$filter"] for _m, url, kw in graph["calls"] if "signIns" in url]
    assert filters and filters[0].startswith(f"createdDateTime ge {RECENT} and")
    assert results["entra_audits"]["status"] == "ok" and results["entra_audits"]["events"] == []


def test_omitted_sources_mean_the_three_defaults_and_risk_stays_opt_in(api, graph):
    client, tokens, auth = api
    resp = client.post("/security/collect", json={}, headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}))
    assert set(resp.json()["results"]) == {"entra_signins", "entra_audits", "defender_alerts"}
    assert not any("riskDetections" in url for _m, url, _k in graph["calls"])


def test_graph_failures_are_per_source_statuses_not_errors(api, graph):
    client, tokens, auth = api
    graph["replies"]["/v1.0/auditLogs/signIns"] = httpx.Response(429, headers={"Retry-After": "90"})
    graph["replies"]["/v1.0/security/alerts_v2"] = httpx.Response(
        403, json={"error": {"code": "Forbidden", "message": "Missing role"}}
    )
    resp = client.post(
        "/security/collect",
        json={"sources": ["entra_signins", "defender_alerts", "entra_audits"], "cursors": {"entra_signins": "2026-11-20T01:00:00Z"}},
        headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}),
    )
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert results["entra_signins"]["status"] == "throttled"
    assert results["entra_signins"]["retry_after_seconds"] == 90
    assert results["entra_signins"]["cursor"] == "2026-11-20T01:00:00Z"
    assert results["defender_alerts"]["status"] == "forbidden"
    assert "SecurityAlert.Read.All" in results["defender_alerts"]["detail"]
    assert results["entra_audits"]["status"] == "ok"


def test_a_slow_graph_keeps_the_whole_collect_inside_the_budget(api, graph, monkeypatch):
    """Finding 8: every source shares one 75 s budget, a request never runs
    past it, and a source left without time keeps its cursor for next pass."""
    from nymeria.api.routers import security_logs as router_mod

    client, tokens, auth = api
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(sg, "_wall_clock", lambda: clock["t"])
    inner = sg._policy_request
    graph_timeouts: list[tuple[str, float]] = []
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def slow_graph(method, url, **kwargs):
        # A Graph that answers each request just as its timeout runs out.
        if not url.startswith(sg.LOGIN_ROOT):
            graph_timeouts.append((url.split("?")[0].rsplit("/", 1)[-1], kwargs["timeout"]))
            clock["t"] += kwargs["timeout"]
        return inner(method, url, **kwargs)

    monkeypatch.setattr(sg, "_policy_request", slow_graph)
    graph["replies"]["/v1.0/auditLogs/signIns"] = lambda: httpx.Response(
        200,
        json={
            "value": [{"id": f"si-{len(graph_timeouts)}", "createdDateTime": an_hour_ago, "status": {"errorCode": 0}}],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/auditLogs/signIns?$skiptoken=more",
        },
    )
    started = clock["t"]
    resp = client.post(
        "/security/collect",
        json={
            "sources": ["entra_signins", "entra_audits", "defender_alerts", "risk_detections"],
            "cursors": {"entra_signins": RECENT, "risk_detections": RECENT},
        },
        headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}),
    )
    results = resp.json()["results"]

    assert clock["t"] - started <= router_mod.COLLECT_BUDGET_SECONDS
    # signIns' share (75/4) stops it after one page, so audits and alerts
    # each still get theirs; alerts' request is cut to the 15 s left.
    assert graph_timeouts == [("signIns", 30.0), ("directoryAudits", 30.0), ("alerts_v2", 15.0)]
    assert results["entra_signins"]["status"] == "partial" and len(results["entra_signins"]["events"]) == 1
    assert "|" in results["entra_signins"]["cursor"]
    assert results["entra_audits"]["status"] == "ok" and results["defender_alerts"]["status"] == "ok"
    risk = results["risk_detections"]
    assert risk["status"] == "partial" and "time budget" in risk["detail"]
    assert risk["cursor"] == RECENT and risk["events"] == []


def test_opt_in_v2_sources_collect_through_the_route(api, graph):
    """Each new source answers by name: the beta sign-in feed keeps the bot's
    detail contract, incidents carry the change id, and the audit log source
    hands back its pending query as the cursor."""
    client, tokens, auth = api
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    graph["replies"]["/beta/auditLogs/signIns"] = httpx.Response(
        200,
        json={"value": [{"id": "si-9", "createdDateTime": an_hour_ago, "userPrincipalName": "alice@contoso.com",
                         "signInEventTypes": ["nonInteractiveUser"], "status": {"errorCode": 50126, "failureReason": "Invalid password"},
                         "location": {"countryOrRegion": "RU"}}]},
    )
    graph["replies"]["/v1.0/security/incidents"] = httpx.Response(
        200,
        json={"value": [{"id": "41", "displayName": "Multi-stage incident", "severity": "medium", "status": "active",
                         "lastUpdateDateTime": an_hour_ago, "alerts": [{"id": "da-1", "severity": "medium", "status": "new"}]}]},
    )
    graph["replies"]["/v1.0/security/auditLog/queries"] = httpx.Response(201, json={"id": "q1", "status": "notStarted"})
    resp = client.post(
        "/security/collect",
        json={"sources": ["signins_noninteractive", "defender_incidents", "m365_audit"], "cursors": {"signins_noninteractive": RECENT}},
        headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}),
    )
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert set(results) == {"signins_noninteractive", "defender_incidents", "m365_audit"}

    [signin] = results["signins_noninteractive"]["events"]
    assert (signin["source"], signin["kind"], signin["actor"]) == ("entra_signin", "signin_failure", "alice@contoso.com")
    assert (signin["detail"]["signin_type"], signin["detail"]["error_code"], signin["detail"]["country"]) == ("nonInteractiveUser", "50126", "RU")
    beta_calls = [kw for _m, url, kw in graph["calls"] if url.startswith(sg.GRAPH_ROOT + "/beta/auditLogs/signIns")]
    assert beta_calls and "signInEventTypes/any(t: t eq 'nonInteractiveUser')" in beta_calls[0]["params"]["$filter"]

    [incident] = results["defender_incidents"]["events"]
    assert (incident["source"], incident["source_id"], incident["priority"], incident["detail"]["alerts"]) == ("incident", "41:medium:active", "high", "1")

    audit = results["m365_audit"]
    assert audit["status"] == "ok" and audit["events"] == [] and audit["cursor"].startswith("q:q1|")
    [(method, _url, kw)] = [c for c in graph["calls"] if "auditLog/queries" in c[1]]
    assert method == "POST" and kw["json"]["operationFilters"] == list(sg.AUDIT_OPERATIONS)
    assert not any("/v1.0/auditLogs/signIns" in url for _m, url, _k in graph["calls"])  # the defaults were not implied


def test_a_user_with_no_credential_gets_not_configured_and_no_graph_call(api, graph):
    client, tokens, auth = api
    resp = client.post(
        "/security/collect",
        json={"sources": ["entra_signins"], "cursors": {"entra_signins": "2026-11-20T01:00:00Z"}},
        headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "mallory"}),
    )
    result = resp.json()["results"]["entra_signins"]
    assert result["status"] == "not_configured" and "microsoft_security" in result["detail"]
    assert result["cursor"] == "2026-11-20T01:00:00Z"
    assert graph["calls"] == []
    devices = client.get("/security/devices", headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "mallory"}))
    assert devices.status_code == 200 and devices.json()["status"] == "not_configured"


def test_bad_bodies_are_rejected(api, graph):
    client, tokens, auth = api
    headers = auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"})
    for body in ({"sources": ["dsm"]}, {"max_events": 0}, {"max_events": 100000}, {"cursors": {"nope": "x"}}):
        assert client.post("/security/collect", json=body, headers=headers).status_code == 422
    assert graph["calls"] == []


def test_devices_returns_the_inventory(api, graph):
    client, tokens, auth = api
    graph["replies"]["/v1.0/deviceManagement/managedDevices"] = httpx.Response(
        200, json={"value": [{"deviceName": "PC01", "complianceState": "compliant", "isEncrypted": True}]}
    )
    resp = client.get("/security/devices", headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"}))
    body = resp.json()
    assert resp.status_code == 200 and body["status"] == "ok" and body["fetched_at"]
    assert body["devices"][0]["deviceName"] == "PC01" and body["devices"][0]["isEncrypted"] is True
    graph["replies"]["/v1.0/deviceManagement/managedDevices"] = httpx.Response(403, json={})
    denied = client.get("/security/devices", headers=auth(tokens["admin"], **{"X-Nymeria-Act-As": "owner"})).json()
    assert denied["status"] == "forbidden" and "DeviceManagementManagedDevices.Read.All" in denied["detail"]


@pytest.mark.asyncio
async def test_api_client_methods_act_as_the_user_with_a_bounded_timeout(monkeypatch):
    from nymeria.triggers.api_client import NymeriaAPIClient

    seen = []

    async def fake_request(self, method, path, **kwargs):
        seen.append((method, path, kwargs))
        return {"ok": True}

    monkeypatch.setattr(NymeriaAPIClient, "_request", fake_request)
    client = NymeriaAPIClient("http://api", "tok")
    await client.security_collect(
        user_id="owner", sources=["entra_signins"], cursors={"entra_signins": "c1"}, max_events=10,
        initial_lookback_minutes=30,
    )
    await client.security_devices("owner")
    (m1, p1, k1), (m2, p2, k2) = seen
    assert (m1, p1, k1["act_as"]) == ("POST", "/security/collect", "owner")
    assert k1["json_body"] == {
        "sources": ["entra_signins"], "cursors": {"entra_signins": "c1"}, "max_events": 10,
        "initial_lookback_minutes": 30,
    }
    assert (m2, p2, k2["act_as"]) == ("GET", "/security/devices", "owner")
    # Collect: above the route's true worst case (budget plus the in-flight
    # request overrunning by two per-phase timeouts), so the bot never times
    # out a pass the API is still finishing.
    from nymeria.api.routers.security_logs import COLLECT_BUDGET_SECONDS

    worst_case = COLLECT_BUDGET_SECONDS + 2 * sg.REQUEST_TIMEOUT_SECONDS
    assert k1["timeout"].read == 180 and k1["timeout"].read >= worst_case + 30
    # Devices pages through Graph under the same route budget: same bound.
    assert k2["timeout"].read == 180 and k2["timeout"].read >= worst_case + 30
