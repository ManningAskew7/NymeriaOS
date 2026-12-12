"""Integrity and status tests for the provider credential-spec registry.

Permanent guardrails replacing the one-time migration verifier
(``scripts/verify_credential_spec_migration.py``): registry invariants, alias
resolution, taxonomy-based tool association, and the vault-backed
``provider_credential_status`` helper.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from nymeria.tools.credential_registry import (
    CredentialFieldGroup,
    ProviderCredentialSpec,
    get_provider_spec,
    iter_provider_specs,
    provider_credential_status,
    register_provider_spec,
    spec_for_tool,
    variant_specs,
)


def _spec(provider: str, **overrides) -> ProviderCredentialSpec:
    defaults = dict(
        provider=provider,
        aliases=(f"{provider}_api",),
        groups=(
            CredentialFieldGroup(role="base_url", names=("base_url", "url"), required=False),
            CredentialFieldGroup(role="token", names=("api_key", "token", "value")),
        ),
        hint_fields=("api_key", "value"),
        env_var="TESTREG_KEY",
        display_name=provider.title(),
    )
    defaults.update(overrides)
    return ProviderCredentialSpec(**defaults)


# ---------------------------------------------------------------------------
# Registration semantics
# ---------------------------------------------------------------------------


def test_register_is_idempotent_for_identical_specs():
    """An identical re-registration is accepted and REFRESHES the stored
    instance (the #277 class-blind contract: after a module reload the store
    converges onto the current class), preserving field values exactly."""
    from dataclasses import astuple

    first = register_provider_spec(_spec("testreg_idem"))
    second = _spec("testreg_idem")
    returned = register_provider_spec(second)
    assert returned is second
    assert astuple(returned) == astuple(first)
    assert get_provider_spec("testreg_idem") is second


def test_conflicting_registration_raises():
    register_provider_spec(_spec("testreg_conflict"))
    with pytest.raises(ValueError, match="conflicting"):
        register_provider_spec(_spec("testreg_conflict", env_var="OTHER"))


def test_alias_overlap_resolves_to_canonical_owner_regardless_of_order():
    # Alias registered first, canonical later: canonical takes the name over.
    one = register_provider_spec(_spec("testreg_ov_one", aliases=("testreg_ov_shared_a",)))
    shared_a = register_provider_spec(_spec("testreg_ov_shared_a", aliases=()))
    assert get_provider_spec("testreg_ov_shared_a") is shared_a
    assert get_provider_spec("testreg_ov_one") is one
    # Canonical registered first, alias later: canonical keeps the name.
    shared_b = register_provider_spec(_spec("testreg_ov_shared_b", aliases=()))
    two = register_provider_spec(_spec("testreg_ov_two", aliases=("testreg_ov_shared_b",)))
    assert get_provider_spec("testreg_ov_shared_b") is shared_b
    assert get_provider_spec("testreg_ov_two") is two


def test_alias_overlap_between_two_aliases_first_registrant_wins():
    first = register_provider_spec(_spec("testreg_aa_first", aliases=("testreg_aa_shared",)))
    second = register_provider_spec(_spec("testreg_aa_second", aliases=("testreg_aa_shared",)))
    assert get_provider_spec("testreg_aa_shared") is first
    assert get_provider_spec("testreg_aa_second") is second
    # The losing spec's aliases tuple is untouched (runtime lookup unaffected).
    assert second.aliases == ("testreg_aa_shared",)


def test_colliding_canonical_provider_names_raise():
    register_provider_spec(_spec("testreg_canon_clash"))
    with pytest.raises(ValueError, match="canonical provider names collide"):
        register_provider_spec(_spec("testreg-canon-clash", aliases=()))


def test_duplicate_group_roles_rejected():
    with pytest.raises(ValueError, match="duplicate group roles"):
        register_provider_spec(
            _spec(
                "testreg_dup_roles",
                groups=(
                    CredentialFieldGroup(role="token", names=("a",)),
                    CredentialFieldGroup(role="token", names=("b",)),
                ),
            )
        )


def test_lookup_resolves_canonical_alias_and_dash_underscore_variants():
    spec = register_provider_spec(_spec("testreg_look_up"))
    assert get_provider_spec("testreg_look_up") is spec
    assert get_provider_spec("testreg_look_up_api") is spec
    assert get_provider_spec("testreg-look-up") is spec
    assert get_provider_spec("TESTREG_LOOK_UP") is spec
    assert get_provider_spec("unknown_provider_name") is None


def test_group_lookup_is_loud_on_role_typos():
    spec = _spec("testreg_roles")
    assert spec.group("token") == ("api_key", "token", "value")
    with pytest.raises(KeyError, match="no credential field group"):
        spec.group("tokn")


# ---------------------------------------------------------------------------
# Ground-truth spot checks (exemplar module) and tool association
# ---------------------------------------------------------------------------


def test_todoist_and_trello_specs_match_pre_refactor_literals():
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    todoist = get_provider_spec("todoist")
    assert todoist is not None
    assert todoist.aliases == ("todoist_api",)
    assert todoist.group("token") == ("api_key", "access_token", "token", "value")
    assert todoist.group("base_url") == ("base_url", "url")
    base = next(g for g in todoist.groups if g.role == "base_url")
    assert base.required is False
    assert todoist.hint_fields == ("api_key", "access_token", "value")
    assert todoist.env_var == "TODOIST_API_KEY"

    trello = get_provider_spec("trello_api")
    assert trello is not None and trello.provider == "trello"
    assert {g.names for g in trello.groups} == {
        ("base_url", "url"),
        ("api_key", "key"),
        ("api_token", "token", "value"),
    }
    assert {g.role for g in trello.groups if g.required} == {"api_key", "api_token"}


def test_spec_for_tool_resolves_via_taxonomy_and_defaults_to_none():
    import nymeria.tools.productivity_service_integrations  # noqa: F401

    spec = spec_for_tool("todoist_list_tasks")
    assert spec is not None and spec.provider == "todoist"
    assert spec_for_tool("definitely_not_an_integration_tool") is None
    assert spec_for_tool("") is None


def test_every_spec_is_reachable_from_some_catalog_tool():
    """Every registered provider must be resolvable from at least one catalog
    tool name, via the taxonomy or an explicit ``tools`` claim; otherwise its
    ``services``/``tools`` claim is a typo."""
    from nymeria.tools import CATALOG_TOOLS
    from nymeria.tools.integration_taxonomy import get_integration_grouping

    catalog = set(CATALOG_TOOLS)
    services_in_catalog = set()
    for name in catalog:
        grouping = get_integration_grouping(name)
        if grouping:
            services_in_catalog.add(grouping["service"])

    def claims_a_tool(spec) -> bool:
        return bool(set(spec.service_keys) & services_in_catalog or set(spec.tools) & catalog)

    def reachable(spec) -> bool:
        # An account variant is reached through its base, by a call argument.
        if spec.variant_of:
            base = get_provider_spec(spec.variant_of)
            return base is not None and base.provider == spec.variant_of and claims_a_tool(base)
        return claims_a_tool(spec)

    unreachable = [
        spec.provider
        for spec in iter_provider_specs()
        if not spec.provider.startswith("testreg_") and not reachable(spec)
    ]
    assert unreachable == [], f"specs unreachable from any catalog tool: {unreachable}"


def test_spec_for_tool_prefers_explicit_tool_claim_over_taxonomy():
    import nymeria.tools.web_search_integrations  # noqa: F401

    # All web_search_* tools share the coarse taxonomy service "web"; the
    # explicit spec.tools claims must disambiguate them.
    for tool_name, provider in (
        ("web_search_tavily", "tavily"),
        ("web_search_exa_ai", "exa"),
        ("web_search_brave", "brave"),
        ("web_search_searxng", "searxng"),
    ):
        spec = spec_for_tool(tool_name)
        assert spec is not None and spec.provider == provider


# ---------------------------------------------------------------------------
# Account variants: one tool, a provider per account, picked by a call argument
# ---------------------------------------------------------------------------


def _variant_family():
    base = register_provider_spec(
        _spec("testreg_var_base", aliases=(), tools=("testreg_var_tool",))
    )
    paper = register_provider_spec(
        _spec("testreg_var_paper", aliases=(), variant_of="testreg_var_base", variant_arg=("account", "paper"))
    )
    return base, paper


def test_a_call_argument_selects_the_account_variant():
    base, paper = _variant_family()

    assert spec_for_tool("testreg_var_tool", {"account": "paper"}) is paper
    assert spec_for_tool("testreg_var_tool", {"account": " PAPER "}) is paper
    assert variant_specs(base) == [paper]


@pytest.mark.parametrize("args", [None, {}, {"account": "live"}, {"other": "paper"}, {"account": None}, "paper"])
def test_a_call_that_selects_no_variant_resolves_to_the_base(args):
    base, _ = _variant_family()

    assert spec_for_tool("testreg_var_tool", args) is base


def test_a_variant_claims_no_tool_or_service_of_its_own():
    _, paper = _variant_family()

    assert paper.service_keys == ()
    # A provider claims its own name as a taxonomy service by default; a
    # variant must not, or tools named after it would resolve to it directly.
    from nymeria.tools import credential_registry

    assert "testreg_var_base" in credential_registry._SERVICE_INDEX
    assert "testreg_var_paper" not in credential_registry._SERVICE_INDEX
    assert variant_specs(paper) == []


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"variant_of": "testreg_var_base"}, "together"),
        ({"variant_arg": ("account", "x")}, "together"),
        ({"variant_of": "testreg_var_base", "variant_arg": ("account",)}, "together"),
        ({"variant_of": "testreg_var_base", "variant_arg": ("account", "")}, "together"),
        ({"variant_of": "testreg_var_base", "variant_arg": ("account", 7)}, "together"),
        ({"variant_of": "testreg_var_bad", "variant_arg": ("account", "x")}, "variant of itself"),
        ({"variant_of": "testreg_var_base", "variant_arg": ("account", "x"), "tools": ("t",)}, "cannot claim"),
        ({"variant_of": "testreg_var_base", "variant_arg": ("account", "x"), "services": ("s",)}, "cannot claim"),
    ],
)
def test_a_malformed_variant_is_refused_at_registration(overrides, reason):
    with pytest.raises(ValueError, match=reason):
        register_provider_spec(_spec("testreg_var_bad", aliases=(), **overrides))
    assert get_provider_spec("testreg_var_bad") is None


def test_two_providers_cannot_be_the_same_variant_of_one_base():
    _variant_family()

    with pytest.raises(ValueError, match="claimed by both"):
        register_provider_spec(
            _spec("testreg_var_paper_two", aliases=(), variant_of="testreg_var_base", variant_arg=("account", "paper"))
        )


def test_a_variant_cannot_hang_off_another_variant():
    _variant_family()

    with pytest.raises(ValueError, match="is itself a variant"):
        register_provider_spec(
            _spec("testreg_var_nested", aliases=(), variant_of="testreg_var_paper", variant_arg=("account", "nested"))
        )
    assert get_provider_spec("testreg_var_nested") is None


def test_a_variant_cannot_share_a_name_with_its_base():
    """The separate names are what keep one account's record off another account's call."""
    register_provider_spec(_spec("testreg_var_named", aliases=("testreg_var_shared",), tools=("testreg_var_named_tool",)))

    with pytest.raises(ValueError, match="shares the name"):
        register_provider_spec(
            _spec(
                "testreg_var_named_paper",
                aliases=("testreg_var_shared",),
                variant_of="testreg_var_named",
                variant_arg=("account", "paper"),
            )
        )
    assert get_provider_spec("testreg_var_named_paper") is None


# ---------------------------------------------------------------------------
# provider_credential_status against a real tmp vault
# ---------------------------------------------------------------------------


@dataclass
class _Settings:
    data_dir: Path


def _vault(tmp_path, monkeypatch):
    from nymeria.core.accounts import AccountsRepo
    from nymeria.core.credential_vault import CredentialVaultRepo

    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    settings = _Settings(data_dir=tmp_path)

    import nymeria.config as config_mod

    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

    db_path = tmp_path / "accounts.db"
    accounts = AccountsRepo(db_path)
    accounts.create_user("alice", "alice@example.com", "Alice")

    import nymeria.core.credential_vault as vault_mod

    repo = CredentialVaultRepo(db_path)
    monkeypatch.setattr(vault_mod, "_vault_repo", repo)
    return repo


def test_status_needs_setup_pending_connected(tmp_path, monkeypatch):
    repo = _vault(tmp_path, monkeypatch)
    spec = _spec("testreg_status")

    assert provider_credential_status(spec, "alice") == "needs_setup"

    pending = repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="pending one",
        provider="testreg_status",
        kind="api_key",
        status="pending_setup",
    )
    assert pending is not None
    assert provider_credential_status(spec, "alice") == "pending"

    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="working one",
        provider="testreg_status_api",  # alias-named record still matches
        kind="api_key",
        secret_fields={"api_key": "sk-test-value"},
    )
    assert provider_credential_status(spec, "alice") == "connected"
    # Another user sees nothing.
    assert provider_credential_status(spec, "bob") == "needs_setup"


def test_status_requires_every_required_group(tmp_path, monkeypatch):
    repo = _vault(tmp_path, monkeypatch)
    spec = _spec(
        "testreg_twofield",
        groups=(
            CredentialFieldGroup(role="api_key", names=("api_key", "key")),
            CredentialFieldGroup(role="api_token", names=("api_token", "token")),
        ),
        hint_fields=("api_key", "api_token"),
    )
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="half saved",
        provider="testreg_twofield",
        kind="api_key",
        secret_fields={"api_key": "only-the-key"},
    )
    assert provider_credential_status(spec, "alice") == "needs_setup"
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="fully saved",
        provider="testreg_twofield",
        kind="api_key",
        secret_fields={"key": "the-key", "token": "the-token"},  # alt names count
    )
    assert provider_credential_status(spec, "alice") == "connected"


def test_status_optional_when_no_required_groups(tmp_path, monkeypatch):
    repo = _vault(tmp_path, monkeypatch)
    spec = _spec(
        "testreg_optional",
        groups=(
            CredentialFieldGroup(role="base_url", names=("base_url", "url"), required=False),
        ),
        hint_fields=(),
    )
    assert provider_credential_status(spec, "alice") == "optional"
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="override",
        provider="testreg_optional",
        kind="api_key",
        secret_fields={"base_url": "https://example.test"},
    )
    assert provider_credential_status(spec, "alice") == "connected"


def test_status_counts_system_credentials(tmp_path, monkeypatch):
    repo = _vault(tmp_path, monkeypatch)
    spec = _spec("testreg_system")
    repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="ops-provisioned",
        provider="testreg_system",
        kind="api_key",
        secret_fields={"api_key": "system-key"},
    )
    assert provider_credential_status(spec, "alice") == "connected"


# ---------------------------------------------------------------------------
# Batch helpers: provider_credential_status_map / auth_status_for_tools
# ---------------------------------------------------------------------------


def test_status_map_agrees_with_single_spec_helper(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import provider_credential_status_map

    repo = _vault(tmp_path, monkeypatch)
    todoist = get_provider_spec("todoist")
    assert todoist is not None

    # Empty vault: both helpers agree on needs_setup.
    assert provider_credential_status(todoist, "alice") == "needs_setup"
    assert provider_credential_status_map([todoist], "alice") == {"todoist": "needs_setup"}

    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="todoist key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "sk-x"},
    )
    assert provider_credential_status(todoist, "alice") == "connected"
    assert provider_credential_status_map([todoist], "alice") == {"todoist": "connected"}


def test_status_map_dedupes_duplicate_specs_for_same_provider(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import provider_credential_status_map

    _vault(tmp_path, monkeypatch)
    todoist = get_provider_spec("todoist")
    assert todoist is not None

    # The same provider passed multiple times collapses to one entry.
    result = provider_credential_status_map([todoist, todoist], "alice")
    assert result == {"todoist": "needs_setup"}


def test_status_map_reads_vault_once_for_many_specs(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import provider_credential_status_map

    repo = _vault(tmp_path, monkeypatch)
    todoist = get_provider_spec("todoist")
    trello = get_provider_spec("trello")
    assert todoist is not None and trello is not None

    calls = {"count": 0}
    real_list = repo.list_credentials

    def counting(*args, **kwargs):
        calls["count"] += 1
        return real_list(*args, **kwargs)

    monkeypatch.setattr(repo, "list_credentials", counting)

    provider_credential_status_map([todoist, trello], "alice")
    # Two distinct providers, one batched vault metadata read.
    assert calls["count"] == 1


def test_auth_status_for_tools_only_spec_mapped_tools(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import auth_status_for_tools

    _vault(tmp_path, monkeypatch)

    result = auth_status_for_tools(
        ["todoist_list_tasks", "get_current_time", "definitely_not_a_tool"],
        "alice",
    )
    # Provider-mapped tool present; spec-less and unknown tools absent.
    assert result["todoist_list_tasks"] == ("todoist", "needs_setup")
    assert "get_current_time" not in result
    assert "definitely_not_a_tool" not in result


def test_auth_status_for_tools_reflects_connected(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import auth_status_for_tools

    repo = _vault(tmp_path, monkeypatch)
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="todoist key",
        provider="todoist",
        kind="api_key",
        secret_fields={"api_key": "sk-x"},
    )
    result = auth_status_for_tools(["todoist_list_tasks"], "alice")
    assert result["todoist_list_tasks"] == ("todoist", "connected")


def test_status_map_pending_optional_and_alias(tmp_path, monkeypatch):
    from nymeria.tools.credential_registry import provider_credential_status_map

    repo = _vault(tmp_path, monkeypatch)

    pending_spec = _spec("testreg_map_pending")
    optional_spec = _spec(
        "testreg_map_optional",
        groups=(
            CredentialFieldGroup(role="base_url", names=("base_url", "url"), required=False),
        ),
        hint_fields=(),
    )
    alias_spec = _spec("testreg_map_alias")  # aliases=("testreg_map_alias_api",)

    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="pending one",
        provider="testreg_map_pending",
        kind="api_key",
        status="pending_setup",
    )
    # Saved under the ALIAS provider name; must still count for alias_spec.
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="alias saved",
        provider="testreg_map_alias_api",
        kind="api_key",
        secret_fields={"api_key": "sk-alias"},
    )

    result = provider_credential_status_map(
        [pending_spec, optional_spec, alias_spec], "alice"
    )
    assert result["testreg_map_pending"] == "pending"
    assert result["testreg_map_optional"] == "optional"
    assert result["testreg_map_alias"] == "connected"


def test_status_map_counts_system_credentials(tmp_path, monkeypatch):
    from nymeria.tools.credential_registry import provider_credential_status_map

    repo = _vault(tmp_path, monkeypatch)
    spec = _spec("testreg_map_system")
    repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="ops-provisioned",
        provider="testreg_map_system",
        kind="api_key",
        secret_fields={"api_key": "system-key"},
    )
    assert provider_credential_status_map([spec], "alice") == {
        "testreg_map_system": "connected"
    }


def test_batch_helpers_survive_vault_outage(tmp_path, monkeypatch):
    import nymeria.tools.productivity_service_integrations  # noqa: F401
    from nymeria.tools.credential_registry import (
        auth_status_for_tools,
        provider_credential_status_map,
    )

    repo = _vault(tmp_path, monkeypatch)
    # Seed a would-be "connected" record; the outage must still NOT report it.
    repo.create_credential(
        owner_type="user",
        owner_user_id="alice",
        name="would connect",
        provider="testreg_outage_req",
        kind="api_key",
        secret_fields={"api_key": "sk-x"},
    )

    required_spec = _spec("testreg_outage_req")
    optional_spec = _spec(
        "testreg_outage_opt",
        groups=(
            CredentialFieldGroup(role="base_url", names=("base_url", "url"), required=False),
        ),
        hint_fields=(),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("vault down")

    monkeypatch.setattr(repo, "list_credentials", boom)

    result = provider_credential_status_map([required_spec, optional_spec], "alice")
    # Understate, never overstate: a required-group provider reads needs_setup,
    # an optional-only provider reads optional, and nothing reads connected.
    assert result["testreg_outage_req"] == "needs_setup"
    assert result["testreg_outage_opt"] == "optional"
    assert "connected" not in result.values()

    # auth_status_for_tools degrades the same way and does not raise.
    pairs = auth_status_for_tools(["todoist_list_tasks"], "alice")
    assert pairs["todoist_list_tasks"] == ("todoist", "needs_setup")
