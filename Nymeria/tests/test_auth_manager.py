from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from nymeria.core.accounts import AccountsRepo
from nymeria.core.credential_tests import CredentialTestResult
from nymeria.core.credential_vault import CredentialVaultRepo
from nymeria.tools.auth_manager import (
    _NormalizedFilters,
    _normalize_filters,
    auth_bindings,
    auth_cleanup,
    auth_inspect,
    auth_test,
    auth_write,
)


@dataclass
class _Settings:
    data_dir: Path


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    settings = _Settings(data_dir=tmp_path)

    import nymeria.config as config_mod
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

    db_path = tmp_path / "accounts.db"
    accounts = AccountsRepo(db_path)
    accounts.create_user("alice", "alice@example.com", "Alice")

    import nymeria.core.credential_vault as vault_mod
    vault_mod._vault_repo = CredentialVaultRepo(db_path)
    return vault_mod._vault_repo


def _config(user_id: str = "alice") -> dict:
    return {"configurable": {"user_id": user_id, "thread_id": "auth-manager-test"}}


def _inspect(args: dict) -> dict:
    return json.loads(auth_inspect.invoke(args, config=_config()))


def _cleanup(args: dict) -> dict:
    return json.loads(auth_cleanup.invoke(args, config=_config()))


def _bindings(args: dict) -> dict:
    return json.loads(auth_bindings.invoke(args, config=_config()))


def test_auth_inspect_filtered_list_never_returns_secret_values(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Example",
        provider="example",
        kind="api_key",
        status="active",
        secret_fields={"value": "super-secret-value"},
        created_by_user_id="alice",
    )

    body = _inspect({"view": "list", "provider": "example"})
    dumped = json.dumps(body)
    assert body["ok"] is True
    assert body["total"] == 1
    assert body["credentials"][0]["id"] == record.id
    assert "super-secret-value" not in dumped
    assert body["credentials"][0]["secret_fields"] == ["value"]


def test_auth_cleanup_stale_oauth_dry_run_then_disable(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    active = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Alex Outlook",
        provider="outlook",
        kind="oauth_token",
        status="active",
        account_label="manning@example.com",
        metadata={
            "account_id": "manning_at_example_com",
            "email": "manning@example.com",
            "expires_at": "2026-05-25T00:00:00+00:00",
        },
        secret_fields={"access_token": "new-access", "refresh_token": "new-refresh"},
        allowed_targets=["native_tool:*"],
        created_by_user_id="alice",
    )
    pending = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Pending Outlook",
        provider="outlook",
        kind="oauth_token",
        status="pending_setup",
        metadata={"oauth_pending": True, "prompt_id": "prompt-old"},
        created_by_user_id="alice",
    )
    legacy = repo.upsert_legacy_cache(
        "alice",
        "microsoft.json",
        {
            "accounts": {
                "manning_at_example_com": {
                    "email": "manning@example.com",
                    "access_token": "old-access",
                    "refresh_token": "old-refresh",
                    "expires_at": 0,
                }
            }
        },
    )

    preview = _cleanup({"operation": "stale_oauth", "provider": "outlook"})
    candidate_ids = {row["credential_id"] for row in preview["candidates"]}
    assert preview["dry_run"] is True
    assert active.id not in candidate_ids
    assert pending.id in candidate_ids
    assert legacy.id in candidate_ids
    assert repo.get_credential(pending.id).status == "pending_setup"
    assert repo.get_credential(legacy.id).status == "active"

    applied = _cleanup({"operation": "stale_oauth", "provider": "outlook", "dry_run": False})
    assert set(applied["disabled"]) == {pending.id, legacy.id}
    assert repo.get_credential(active.id).status == "active"
    assert repo.get_credential(pending.id).status == "disabled"
    assert repo.get_credential(legacy.id).status == "disabled"


def test_normalize_filters_lowercases_enums_and_strips_opaque_ids():
    result = _normalize_filters(
        provider="  OutLook ",
        kind=" OAuth_Token ",
        status=" Active ",
        account_id="  Acct-ID_42 ",
        prompt_id="  Prompt-7 ",
        limit=10,
    )
    assert isinstance(result, _NormalizedFilters)
    # provider/kind/status are case-insensitive enums: stripped and lowercased.
    assert result.provider == "outlook"
    assert result.kind == "oauth_token"
    assert result.status == "active"
    # account_id/prompt_id are opaque identifiers: stripped but case preserved.
    assert result.account_id == "Acct-ID_42"
    assert result.prompt_id == "Prompt-7"
    assert result.max_rows == 10


def test_normalize_filters_handles_empty_and_clamps_max_rows():
    # Empty strings stay empty; limit 0 falls back to the default 100.
    assert _normalize_filters("", "", "", "", "", 0) == _NormalizedFilters(
        "", "", "", "", "", 100
    )
    # max_rows clamps to the floor of 1 and ceiling of 500.
    assert _normalize_filters("", "", "", "", "", 1).max_rows == 1
    assert _normalize_filters("", "", "", "", "", 9999).max_rows == 500
    assert _normalize_filters("", "", "", "", "", -5).max_rows == 1


def test_auth_inspect_provider_filter_is_case_and_whitespace_normalized(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Example",
        provider="example",
        kind="api_key",
        status="active",
        secret_fields={"value": "secret"},
        created_by_user_id="alice",
    )

    # A messy-cased, padded provider filter still matches the stored "example",
    # proving the normalization helper output flows into the record filter.
    body = _inspect({"view": "list", "provider": "  ExAmPle "})
    assert body["ok"] is True
    assert body["total"] == 1
    assert body["credentials"][0]["id"] == record.id


def test_auth_cleanup_provider_filter_is_case_and_whitespace_normalized(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Example",
        provider="example",
        kind="api_key",
        status="active",
        secret_fields={"value": "secret"},
        created_by_user_id="alice",
    )

    # Same wiring proof for auth_cleanup's independent call site: a messy-cased
    # provider filter matches the stored "example" through disable_matching.
    body = _cleanup({"operation": "disable_matching", "provider": "  ExAmPle ", "dry_run": True})
    assert body["ok"] is True
    assert body["dry_run"] is True
    assert body["matched_count"] == 1
    assert body["matched"][0]["id"] == record.id


def test_auth_bindings_bind_updates_allowed_targets(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Example",
        provider="example",
        kind="api_key",
        status="active",
        secret_fields={"value": "secret"},
        created_by_user_id="alice",
    )

    body = _bindings(
        {
            "operation": "bind",
            "credential_id": record.id,
            "target_type": "native_tool",
            "target_id": "example_tool",
        }
    )
    assert body["ok"] is True
    binding_id = body["binding_id"]
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert "native_tool:example_tool" in updated.allowed_targets
    assert repo.list_bindings(record.id)

    unbound = _bindings({"operation": "unbind", "binding_id": binding_id})
    assert unbound["ok"] is True
    assert unbound["deleted"] is True
    assert unbound["allowed_target"] == "native_tool:example_tool"
    assert unbound["allowed_target_removed"] is True
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert "native_tool:example_tool" not in updated.allowed_targets
    assert repo.list_bindings(record.id) == []


def test_auth_bindings_bind_adds_a_reader_and_keeps_the_ones_it_had(tmp_path, monkeypatch):
    # The other half of the bind_target contrast below: a bind widens.
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Example",
        provider="example",
        kind="api_key",
        status="active",
        secret_fields={"value": "secret"},
    )
    before = list(record.allowed_targets)
    # An API key saved with no target named is readable by its kind's defaults.
    assert "native_tool:*" in before
    assert "mcp_server:*" not in before

    body = _bindings(
        {
            "operation": "bind",
            "credential_id": record.id,
            "target_type": "mcp_server",
            "target_id": "keyed",
        }
    )

    assert body["ok"] is True
    after = repo.get_credential(record.id).allowed_targets
    assert sorted(after) == sorted([*before, "mcp_server:keyed"])


# ---------------------------------------------------------------------------
# auth_test
# ---------------------------------------------------------------------------


def _test(args: dict, user_id: str = "alice") -> dict:
    return json.loads(asyncio.run(auth_test.ainvoke(args, config=_config(user_id))))


def _patch_probe(monkeypatch, *, ok: bool, code: str = "verified", calls: list | None = None):
    async def fake_probe(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return CredentialTestResult(
            ok=ok,
            message="probe ran" if ok else "probe failed",
            code=code if ok else "http_error",
            verified=True,
            # A failure here is the provider refusing the key.
            metadata=None if ok else {"status_code": 401},
        )

    import nymeria.core.credential_tests as tests_mod

    monkeypatch.setattr(tests_mod, "test_credential_fields", fake_probe)


def test_auth_test_by_credential_id_marks_active_on_success(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="todoist key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "sk-super-secret-value"},
    )
    calls: list = []
    _patch_probe(monkeypatch, ok=True, calls=calls)
    body = _test({"credential_id": record.id})
    assert body["ok"] is True
    assert body["probe"]["code"] == "verified"
    assert body["status_updated"] is True
    assert calls and calls[0]["secret_fields"] == {"api_key": "sk-super-secret-value"}
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert updated.status == "active"
    assert updated.last_tested_at
    # The secret value never leaks into the tool output.
    assert "sk-super-secret-value" not in json.dumps(body)


def test_auth_test_marks_invalid_on_probe_failure(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="bad key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "sk-broken"},
    )
    _patch_probe(monkeypatch, ok=False)
    body = _test({"credential_id": record.id})
    assert body["ok"] is False
    assert body["probe"]["ok"] is False
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert updated.status == "invalid"


def _provider_answers(monkeypatch, outcome):
    """Stand in for the provider at the HTTP layer, under the real tester."""
    import nymeria.core.http_policy as http_policy

    def fake_request(method, url, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        response = httpx.Response(outcome, text="x", request=httpx.Request(method, url))
        return response, [], None

    monkeypatch.setattr(http_policy, "httpx_request_with_policy", fake_request)


def _todoist_key(repo, *, status="active"):
    return repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="todoist key",
        provider="todoist",
        kind="api_key",
        status=status,
        secret_fields={"api_key": "good-key"},
    )


# #604: a probe that fails for a reason unrelated to the key used to mark the
# record invalid. Tools resolve active records only, so a provider hiccup took
# a working key out of service, and the next lookup read "no active
# credential found": the agent's natural move was to ask for a key again.


@pytest.mark.parametrize(
    "outage",
    [503, 429, 408, httpx.ConnectError("connection refused"), httpx.ReadTimeout("timed out")],
    ids=["provider-5xx", "rate-limited", "request-timeout", "network-down", "timeout"],
)
def test_a_probe_that_says_nothing_about_the_key_leaves_it_in_service(tmp_path, monkeypatch, outage):
    repo = _setup(tmp_path, monkeypatch)
    record = _todoist_key(repo)
    before = repo.get_credential(record.id)

    _provider_answers(monkeypatch, outage)
    body = _test({"provider": "todoist"})

    assert body["ok"] is False
    assert body["status_updated"] is False
    assert "left as it is" in body["probe"]["note"]
    after = repo.get_credential(record.id)
    assert after.status == "active"
    assert after.updated_at == before.updated_at  # the record did not change
    assert after.last_tested_at  # the test is still on record

    # The provider is back: the same lookup finds the key and passes.
    _provider_answers(monkeypatch, 200)
    assert _test({"provider": "todoist"})["ok"] is True


# Not only 401 and 403: Brave refuses a bad key with 422 and xAI with 400.
@pytest.mark.parametrize("refusal", [401, 403, 400, 422])
def test_a_key_the_provider_refuses_is_marked_invalid(tmp_path, monkeypatch, refusal):
    repo = _setup(tmp_path, monkeypatch)
    record = _todoist_key(repo)

    _provider_answers(monkeypatch, refusal)
    body = _test({"credential_id": record.id})

    assert body["ok"] is False
    assert body["status_updated"] is True
    assert "note" not in body["probe"]
    assert repo.get_credential(record.id).status == "invalid"


def test_an_inconclusive_probe_does_not_revive_an_invalid_record(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = _todoist_key(repo, status="invalid")

    _provider_answers(monkeypatch, 503)
    assert _test({"credential_id": record.id})["ok"] is False

    assert repo.get_credential(record.id).status == "invalid"


def test_an_invalid_record_is_found_by_status_and_restored_by_a_passing_test(tmp_path, monkeypatch):
    # The recovery credential-management teaches. The Settings test button
    # marks a record invalid on any failed test, an outage included, and from
    # then on a lookup by provider reads exactly like "nothing saved".
    repo = _setup(tmp_path, monkeypatch)
    record = _todoist_key(repo, status="invalid")

    _provider_answers(monkeypatch, 200)
    lookup = _test({"provider": "todoist"})
    assert lookup["ok"] is False
    assert lookup["error"] == "no active credential found"
    assert lookup["pending_setup"] == 0
    assert repo.get_credential(record.id).status == "invalid"

    # The way back: find it by status, test it by id.
    listed = _inspect({"view": "list", "provider": "todoist", "status": "invalid"})
    assert [row["id"] for row in listed["credentials"]] == [record.id]
    assert _test({"credential_id": record.id})["ok"] is True
    assert repo.get_credential(record.id).status == "active"
    assert _test({"provider": "todoist"})["ok"] is True


def test_a_pending_record_is_not_probed_and_stays_pending(tmp_path, monkeypatch):
    """The user has not filled it in: there is nothing to test, and it must keep reading as waiting."""
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user", owner_user_id="alice", name="requested", provider="todoist",
        kind="api_key", status="pending_setup",
    )
    calls: list = []
    _patch_probe(monkeypatch, ok=True, calls=calls)

    body = _test({"credential_id": record.id})

    assert calls == []
    assert body["ok"] is False
    assert body["probe"]["code"] == "pending_setup"
    assert body["status_updated"] is False
    after = repo.get_credential(record.id)
    assert after.status == "pending_setup"
    assert after.last_tested_at is None


def test_a_pending_record_that_holds_a_value_is_probed(tmp_path, monkeypatch):
    """REST can save a value onto a pending record without changing its status; a pass activates it."""
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user", owner_user_id="alice", name="filled", provider="todoist",
        kind="api_key", status="pending_setup", secret_fields={"api_key": "good-key"},
    )
    _provider_answers(monkeypatch, 200)

    body = _test({"credential_id": record.id})

    assert body["ok"] is True
    assert repo.get_credential(record.id).status == "active"


def test_an_inconclusive_test_is_still_on_the_audit_trail(tmp_path, monkeypatch):
    import sqlite3

    repo = _setup(tmp_path, monkeypatch)
    record = _todoist_key(repo)
    _provider_answers(monkeypatch, 503)

    _test({"credential_id": record.id})

    with sqlite3.connect(repo.db_path) as conn:
        rows = conn.execute(
            "SELECT details_json FROM credential_audit_events WHERE credential_id = ? AND event_type = 'tested'",
            (record.id,),
        ).fetchall()
    assert len(rows) == 1
    details = json.loads(rows[0][0])
    assert details["status"] == "active" and details["status_changed"] is False
    assert details["code"] == "http_error" and details["status_code"] == 503


def test_auth_test_provider_prefers_user_owned_over_system(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="system key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "system-value"},
    )
    mine = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="my key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "my-value"},
    )
    _patch_probe(monkeypatch, ok=True)
    body = _test({"provider": "todoist"})
    assert body["credential"]["id"] == mine.id
    assert body["other_matches"] == 1


def test_auth_test_system_credential_probe_gated_and_status_untouched(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="ops key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "system-value"},
    )
    calls: list = []
    _patch_probe(monkeypatch, ok=False, calls=calls)
    body = _test({"credential_id": record.id})
    # Non-admins never live-probe system credentials (REST parity): the probe
    # function is not called and no secret fields are fetched.
    assert calls == []
    assert body["probe"]["code"] == "admin_only"
    assert body["status_updated"] is False
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert updated.status == "active"
    assert "system-value" not in json.dumps(body)


def test_auth_test_system_credential_admin_probes_but_never_mutates_status(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="ops key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "system-value"},
    )
    calls: list = []
    _patch_probe(monkeypatch, ok=False, calls=calls)

    import nymeria.tools.auth_manager as auth_manager_mod

    monkeypatch.setattr(auth_manager_mod, "is_admin", lambda user_id, **kwargs: True)
    body = _test({"credential_id": record.id})
    assert calls, "admin probe should run against the system credential"
    assert body["probe"]["ok"] is False
    # Write-conservatism: even an admin's auth_test never flips a system
    # record's status (the REST route is the admin mutation surface).
    assert body["status_updated"] is False
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert updated.status == "active"


def test_auth_test_unmapped_tool_reports_not_required(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    body = _test({"tool_name": "definitely_not_an_integration_tool"})
    assert body["ok"] is True
    assert body["auth"] == "not_required"


def test_auth_test_mapped_tool_resolves_provider_and_hints_setup(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401  (registers specs)

    _setup(tmp_path, monkeypatch)
    body = _test({"tool_name": "todoist_list_tasks"})
    assert body["ok"] is False
    assert body["provider"] == "todoist"
    assert body["error"] == "no active credential found"
    assert "todoist" in body["setup_hint"]


def test_auth_test_reports_missing_required_fields(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    repo = _setup(tmp_path, monkeypatch)
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="half a trello",
        provider="trello",
        kind="api_key",
        secret_fields={"api_key": "the-key-only"},
    )
    _patch_probe(monkeypatch, ok=True)
    body = _test({"provider": "trello"})
    assert body["fields_ok"] is False
    roles = {entry["role"] for entry in body["missing_fields"]}
    assert roles == {"api_token"}
    # Probe succeeded but a required field is missing: overall not ok.
    assert body["ok"] is False


def test_auth_test_cross_user_credential_is_not_found(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    AccountsRepo(tmp_path / "accounts.db").create_user("bob", "bob@example.com", "Bob")
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="bob",
        name="bobs key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "bobs-secret"},
    )
    body = _test({"credential_id": record.id})
    assert body["ok"] is False
    assert body["error"] == "credential not found"


def test_auth_test_requires_a_target(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    body = _test({})
    assert body["ok"] is False
    assert "provide credential_id" in body["error"]


def test_auth_test_pending_only_reports_pending(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="pending",
        provider="todoist",
        kind="api_key",
        status="pending_setup",
    )
    body = _test({"provider": "todoist"})
    assert body["ok"] is False
    assert body["pending_setup"] == 1


def test_auth_test_probes_a_record_saved_under_a_declared_alias(tmp_path, monkeypatch):
    # #244 through a real door: REST create, setup sessions and
    # request_credential store the provider spelling verbatim, so a record
    # saved as `todoist_api` (a declared Todoist alias, which the Todoist tools
    # DO find) must be probed by the Todoist tester. Only the network probe is
    # faked; dispatch is real. Before the fix this answered `no_tester` and
    # marked the unprobed record active.
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="todoist alias key",
        provider="todoist_api",
        kind="api_key",
        secret_fields={"api_key": "td-alias-it244"},
    )
    import nymeria.core.credential_tests as tests_mod

    probed: list[tuple[str, dict]] = []

    async def fake_probe(url, *, headers, secrets, timeout=10.0):
        _ = secrets, timeout
        probed.append((url, headers))
        return CredentialTestResult(
            ok=False, message="HTTP 401", code="http_error", metadata={"status_code": 401}
        )

    monkeypatch.setattr(tests_mod, "_get_json_probe", fake_probe)

    body = _test({"credential_id": record.id})

    assert body["probe"]["code"] == "http_error"
    assert probed == [
        (
            "https://api.todoist.com/api/v1/projects",
            {"Authorization": "Bearer td-alias-it244"},
        )
    ]
    updated = repo.get_credential(record.id)
    assert updated is not None
    assert updated.status == "invalid"
    assert "td-alias-it244" not in json.dumps(body)


# ---------------------------------------------------------------------------
# auth_write
# ---------------------------------------------------------------------------


def _write(args: dict, user_id: str = "alice") -> dict:
    return json.loads(asyncio.run(auth_write.ainvoke(args, config=_config(user_id))))


def test_auth_write_create_saves_probes_and_never_echoes_secrets(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401  (registers specs)

    repo = _setup(tmp_path, monkeypatch)
    calls: list = []
    _patch_probe(monkeypatch, ok=True, calls=calls)
    body = _write(
        {
            "operation": "create",
            "provider": "todoist",
            "secret_fields": json.dumps({"api_key": "sk-pasted-in-chat"}),
        }
    )
    assert body["ok"] is True
    assert body["operation"] == "create"
    assert body["credential"]["provider"] == "todoist"
    # Field NAMES only, never values, anywhere in the response.
    assert body["credential"]["secret_fields"] == ["api_key"]
    assert "sk-pasted-in-chat" not in json.dumps(body)
    assert body["warnings"] == []
    assert "reminder" in body
    # Auto-test ran against the stored ciphertext and marked the record.
    assert calls and calls[0]["secret_fields"] == {"api_key": "sk-pasted-in-chat"}
    assert body["probe"]["ok"] is True
    assert body["status_updated"] is True
    stored = repo.get_credential(body["credential"]["id"])
    assert stored is not None
    assert stored.status == "active"
    assert stored.last_tested_at


def test_auth_write_create_unknown_provider_warns_with_nearest_known(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    _setup(tmp_path, monkeypatch)
    _patch_probe(monkeypatch, ok=True)
    body = _write(
        {
            "operation": "create",
            "provider": "todist",
            "secret_fields": json.dumps({"api_key": "sk-x"}),
        }
    )
    assert body["ok"] is True  # saved anyway: warning, not refusal
    assert any("not a known provider" in w for w in body["warnings"])
    assert any("todoist" in w for w in body["warnings"])


def test_auth_write_create_known_provider_missing_required_field_warns(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    _setup(tmp_path, monkeypatch)
    _patch_probe(monkeypatch, ok=True)
    body = _write(
        {
            "operation": "create",
            "provider": "trello",
            "secret_fields": json.dumps({"api_key": "key-only"}),
        }
    )
    assert body["ok"] is True
    assert any("api_token" in w for w in body["warnings"])


def test_auth_write_create_with_bind_target_binds_and_allows(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    _patch_probe(monkeypatch, ok=True)
    body = _write(
        {
            "operation": "create",
            "provider": "example",
            "secret_fields": json.dumps({"value": "sk-x"}),
            "bind_target": "native_tool:example_tool",
        }
    )
    assert body["ok"] is True
    assert body["binding_id"]
    stored = repo.get_credential(body["credential"]["id"])
    assert "native_tool:example_tool" in stored.allowed_targets
    bindings = repo.list_bindings(stored.id)
    assert bindings and bindings[0]["target_type"] == "native_tool"


def test_auth_write_create_bind_target_scopes_the_key_to_that_one_reader(tmp_path, monkeypatch):
    # bind_target on create does not work like auth_bindings: it REPLACES the
    # kind's default readers, so the tools that would have found the key by
    # provider no longer can.
    repo = _setup(tmp_path, monkeypatch)
    _patch_probe(monkeypatch, ok=True)
    fields = json.dumps({"value": "sk-x"})

    unscoped = _write({"operation": "create", "provider": "example", "secret_fields": fields})
    scoped = _write(
        {
            "operation": "create",
            "provider": "example_two",
            "secret_fields": fields,
            "bind_target": "mcp_server:keyed",
        }
    )

    assert "native_tool:*" in repo.get_credential(unscoped["credential"]["id"]).allowed_targets
    assert repo.get_credential(scoped["credential"]["id"]).allowed_targets == ["mcp_server:keyed"]
    assert scoped["credential"]["allowed_targets"] == ["mcp_server:keyed"]


def test_auth_write_create_run_test_false_skips_probe(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    calls: list = []
    _patch_probe(monkeypatch, ok=True, calls=calls)
    body = _write(
        {
            "operation": "create",
            "provider": "example",
            "secret_fields": json.dumps({"value": "sk-x"}),
            "run_test": False,
        }
    )
    assert body["ok"] is True
    assert calls == []
    assert "probe" not in body


def test_auth_write_update_renames_provider_and_keeps_secrets(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="my todoist",
        provider="todoist-personal",
        kind="api_key",
        secret_fields={"api_key": "sk-keepme"},
        metadata={"note": "old", "stale": "yes"},
        scopes=["tasks:read"],
        allowed_targets=["native_tool:todoist_list_tasks"],
        account_label="personal",
        expires_at="2027-01-01T00:00:00+00:00",
    )
    body = _write(
        {
            "operation": "update",
            "credential_id": record.id,
            "provider": "todoist",
            "metadata": json.dumps({"note": "new", "stale": None}),
        }
    )
    assert body["ok"] is True
    updated = repo.get_credential(record.id)
    assert updated.provider == "todoist"
    assert updated.secret_fields == ["api_key"]  # secrets untouched
    assert updated.metadata == {"note": "new"}  # merge + null removal
    # Fields the tool must re-thread through upsert_credential survive.
    assert updated.scopes == ["tasks:read"]
    assert updated.allowed_targets == ["native_tool:todoist_list_tasks"]
    assert updated.account_label == "personal"
    assert updated.expires_at == "2027-01-01T00:00:00+00:00"
    # The runtime lookup now finds it under the canonical provider key.
    from nymeria.tools.native_credentials import get_native_credential_value

    value = get_native_credential_value(
        provider="todoist",
        field_names=("api_key",),
        tool_name="todoist_list_tasks",
        config=_config("alice"),
    )
    assert value is not None and value.value == "sk-keepme"
    assert "sk-keepme" not in json.dumps(body)


def test_auth_write_update_canonicalizes_alias_provider_rename(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="todoist-personal",
        kind="api_key",
        secret_fields={"api_key": "sk-x"},
    )
    body = _write({"operation": "update", "credential_id": record.id, "provider": "todoist_api"})
    assert body["ok"] is True
    # Renaming to a known alias stores the canonical provider key.
    assert repo.get_credential(record.id).provider == "todoist"


def test_auth_write_replace_secret_failing_probe_marks_successor_invalid(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    _patch_probe(monkeypatch, ok=False)
    old = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="example",
        kind="api_key",
        secret_fields={"value": "sk-old"},
    )
    body = _write(
        {
            "operation": "replace_secret",
            "credential_id": old.id,
            "secret_fields": json.dumps({"value": "sk-bad"}),
        }
    )
    # Documented tradeoff: the old record is disabled regardless; a failing
    # probe leaves the successor marked invalid and the response says so.
    assert body["probe"]["ok"] is False
    assert repo.get_credential(old.id).status == "disabled"
    assert repo.get_credential(body["credential"]["id"]).status == "invalid"


def test_auth_write_create_keeps_a_new_key_in_service_when_the_probe_is_inconclusive(tmp_path, monkeypatch):
    """#604: a key saved during a provider outage is not written off before it was ever judged."""
    repo = _setup(tmp_path, monkeypatch)
    _provider_answers(monkeypatch, 503)

    body = _write(
        {
            "operation": "create",
            "provider": "todoist",
            "secret_fields": json.dumps({"api_key": "td-new"}),
        }
    )

    assert body["probe"]["ok"] is False
    assert body["status_updated"] is False
    assert "left as it is" in body["probe"]["note"]
    assert repo.get_credential(body["credential"]["id"]).status == "active"


def test_auth_write_replace_secret_keeps_the_successor_in_service_when_the_probe_is_inconclusive(
    tmp_path, monkeypatch
):
    repo = _setup(tmp_path, monkeypatch)
    old = _todoist_key(repo)
    _provider_answers(monkeypatch, 503)

    body = _write(
        {
            "operation": "replace_secret",
            "credential_id": old.id,
            "secret_fields": json.dumps({"api_key": "td-rotated"}),
        }
    )

    assert body["probe"]["ok"] is False and body["status_updated"] is False
    assert "left as it is" in body["probe"]["note"]
    assert repo.get_credential(old.id).status == "disabled"
    assert repo.get_credential(body["credential"]["id"]).status == "active"


def test_auth_write_create_bind_without_test_returns_fresh_snapshot(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    body = _write(
        {
            "operation": "create",
            "provider": "example",
            "secret_fields": json.dumps({"value": "sk-x"}),
            "bind_target": "native_tool:example_tool",
            "run_test": False,
        }
    )
    assert body["ok"] is True
    # The returned snapshot reflects the bind even with the probe skipped.
    assert body["credential"]["allowed_targets"] == ["native_tool:example_tool"]


def test_auth_write_update_rejects_secret_fields(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="example",
        kind="api_key",
        secret_fields={"value": "sk-x"},
    )
    body = _write(
        {
            "operation": "update",
            "credential_id": record.id,
            "secret_fields": json.dumps({"value": "sk-new"}),
        }
    )
    assert body["ok"] is False
    assert "replace_secret" in body["error"]


def test_auth_write_cross_user_and_system_records_denied(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    accounts = AccountsRepo(tmp_path / "accounts.db")
    accounts.create_user("bob", "bob@example.com", "Bob")
    bobs = repo.create_credential(
        owner_type="user",
        owner_user_id="bob",
        name="bobs",
        provider="example",
        kind="api_key",
        secret_fields={"value": "bob-secret"},
    )
    system = repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="ops",
        provider="example",
        kind="api_key",
        secret_fields={"value": "system-secret"},
    )
    for cid in (bobs.id, system.id):
        for op in ("update", "replace_secret"):
            body = _write(
                {
                    "operation": op,
                    "credential_id": cid,
                    "provider": "renamed",
                    "secret_fields": json.dumps({"value": "sk-evil"}) if op == "replace_secret" else "",
                }
            )
            assert body["ok"] is False
            assert body["error"] == "credential not found"


def test_auth_write_replace_secret_disables_old_and_copies_everything(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    calls: list = []
    _patch_probe(monkeypatch, ok=True, calls=calls)
    old = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="rotating key",
        provider="example",
        kind="api_key",
        secret_fields={"value": "sk-old"},
        metadata={"env": "prod"},
        allowed_targets=["native_tool:example_tool"],
    )
    repo.bind_credential(
        old.id,
        target_type="native_tool",
        target_id="example_tool",
        actor_user_id="alice",
    )
    body = _write(
        {
            "operation": "replace_secret",
            "credential_id": old.id,
            "secret_fields": json.dumps({"value": "sk-new"}),
        }
    )
    assert body["ok"] is True
    assert body["replaced_credential_id"] == old.id
    assert body["replaced_status"] == "disabled"
    successor_id = body["credential"]["id"]
    assert successor_id != old.id
    # Old disabled, successor carries metadata/targets/bindings.
    assert repo.get_credential(old.id).status == "disabled"
    successor = repo.get_credential(successor_id)
    assert successor.status == "active"
    assert successor.metadata == {"env": "prod"}
    assert successor.allowed_targets == ["native_tool:example_tool"]
    assert body["copied_bindings"] == 1
    bindings = repo.list_bindings(successor_id)
    assert bindings and bindings[0]["target_id"] == "example_tool"
    # The probe ran against the NEW secret; neither value leaks.
    assert calls and calls[-1]["secret_fields"] == {"value": "sk-new"}
    assert "sk-new" not in json.dumps(body) and "sk-old" not in json.dumps(body)


def test_auth_write_invalid_json_and_bind_target_are_loud(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    body = _write({"operation": "create", "provider": "x", "secret_fields": "not json"})
    assert body["ok"] is False and "not valid JSON" in body["error"]
    body = _write(
        {
            "operation": "create",
            "provider": "x",
            "secret_fields": json.dumps({"value": "sk"}),
            "bind_target": "missing-colon",
        }
    )
    assert body["ok"] is False and "target_type:target_id" in body["error"]
    body = _write(
        {
            "operation": "create",
            "provider": "x",
            "secret_fields": json.dumps({"value": ""}),
        }
    )
    assert body["ok"] is False and "non-empty" in body["error"]
    body = _write(
        {
            "operation": "create",
            "provider": "x",
            "secret_fields": json.dumps({"value": "   "}),  # whitespace-only
        }
    )
    assert body["ok"] is False and "non-empty" in body["error"]


def test_auth_write_bind_target_rejected_outside_create(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="example",
        kind="api_key",
        secret_fields={"value": "sk-x"},
    )
    body = _write(
        {
            "operation": "update",
            "credential_id": record.id,
            "name": "renamed",
            "bind_target": "native_tool:example_tool",
        }
    )
    assert body["ok"] is False and "auth_bindings" in body["error"]


def test_auth_write_update_reports_previous_provider_on_rename(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="old-key",
        kind="api_key",
        secret_fields={"value": "sk-x"},
    )
    body = _write({"operation": "update", "credential_id": record.id, "provider": "new-key"})
    assert body["ok"] is True
    assert body["previous_provider"] == "old-key"
    body = _write({"operation": "update", "credential_id": record.id, "name": "just a rename"})
    assert body["ok"] is True
    assert "previous_provider" not in body


@pytest.mark.parametrize("stored_kind", ["oauth_token", "pat", "secret", "form"])
@pytest.mark.parametrize("omitted", [{}, {"kind": ""}, {"kind": "   "}])
def test_auth_write_update_without_kind_keeps_the_record_kind(
    tmp_path, monkeypatch, stored_kind, omitted
):
    # An update names only what it changes. `kind` used to default to
    # "api_key", so a rename rewrote every row's kind to api_key.
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="before",
        provider="example",
        kind=stored_kind,
        secret_fields={"value": "sk-x"},
    )
    body = _write({"operation": "update", "credential_id": record.id, "name": "after", **omitted})
    assert body["ok"] is True
    assert body["credential"]["name"] == "after"
    assert body["credential"]["kind"] == stored_kind
    assert repo.get_credential(record.id).kind == stored_kind


def test_auth_write_update_rename_keeps_a_signed_in_oauth_account_listed(tmp_path, monkeypatch):
    # The consequence that made the reset matter: every OAuth reader keys on
    # kind == "oauth_token", so a renamed sign-in stopped being an account.
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="Outlook",
        provider="outlook",
        kind="oauth_token",
        account_label="work@example.com",
        metadata={"account_id": "work", "email": "work@example.com"},
        allowed_targets=["native_tool:*"],
        secret_fields={"access_token": "tok"},
        created_by_user_id="alice",
    )
    body = _write({"operation": "update", "credential_id": record.id, "name": "Work mailbox"})
    assert body["ok"] is True
    accounts = _inspect({"view": "oauth_accounts"})["accounts"]
    assert [(row["account_id"], row["active_count"]) for row in accounts] == [("work", 1)]
    assert accounts[0]["credentials"][0]["name"] == "Work mailbox"


def test_auth_write_update_with_explicit_kind_changes_it(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch)
    record = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="x",
        provider="example",
        kind="api_key",
        secret_fields={"value": "sk-x"},
    )
    body = _write({"operation": "update", "credential_id": record.id, "kind": " pat "})
    assert body["ok"] is True
    assert repo.get_credential(record.id).kind == "pat"


@pytest.mark.parametrize(
    "kind_args, expected",
    [({}, "api_key"), ({"kind": ""}, "api_key"), ({"kind": "  "}, "api_key"), ({"kind": "pat"}, "pat")],
)
def test_auth_write_create_kind_defaults_to_api_key(tmp_path, monkeypatch, kind_args, expected):
    repo = _setup(tmp_path, monkeypatch)
    body = _write(
        {
            "operation": "create",
            "provider": "example",
            "secret_fields": json.dumps({"value": "sk-x"}),
            "run_test": False,
            **kind_args,
        }
    )
    assert body["ok"] is True
    assert repo.get_credential(body["credential"]["id"]).kind == expected


def test_auth_inspect_oauth_accounts_shows_thread_bindings(tmp_path, monkeypatch):
    # A thread binding made through auth_bindings is visible on the account
    # row, so a thread can see which mailbox it resolves to by default. The
    # wildcard target is authorization, not a binding, and stays out.
    repo = _setup(tmp_path, monkeypatch)

    def _mint(account_id: str, email: str, targets: list[str]):
        return repo.create_credential(
            owner_type="user",
            owner_user_id="alice",
            name=email,
            provider="outlook",
            kind="oauth_token",
            status="active",
            account_label=email,
            metadata={"account_id": account_id, "email": email},
            allowed_targets=targets,
            secret_fields={"access_token": "tok"},
            created_by_user_id="alice",
        )

    sales = _mint("sales", "sales@_prv_a.example", ["native_tool:*", "thread:*"])
    beta = _mint("beta", "beta@fa.example", ["native_tool:*"])
    body = _bindings(
        {
            "operation": "bind",
            "credential_id": beta.id,
            "target_type": "thread",
            "target_id": "thread-beta",
        }
    )
    assert body["ok"] is True

    rows = {row["account_id"]: row for row in _inspect({"view": "oauth_accounts"})["accounts"]}
    assert rows["beta"]["bound_threads"] == ["thread-beta"]
    assert rows["sales"]["bound_threads"] == []
    assert sales.id in {c["id"] for c in rows["sales"]["credentials"]}
