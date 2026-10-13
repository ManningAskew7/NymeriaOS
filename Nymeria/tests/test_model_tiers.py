"""Unit tests for the model-role resolver (main / background)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nymeria.config.model_tiers import (
    BackgroundModelNotConfigured,
    RoleRef,
    background_configured,
    canonical_role,
    is_model_role,
    resolve_role,
    split_provider_model,
)


def _settings(**overrides):
    base = dict(
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-6",
        llm_background_model=None,
        llm_background_base_url=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_role_spellings_map_to_two_roles() -> None:
    # Legacy spellings stay accepted so stored kits and workflows keep working.
    assert canonical_role("main") == "main"
    assert canonical_role(" Default ") == "main"
    assert canonical_role("SMART") == "main"
    assert canonical_role("background") == "background"
    assert canonical_role("fast") == "background"
    assert canonical_role("claude-sonnet-4-6") is None
    assert canonical_role(None) is None
    assert is_model_role("fast")
    assert not is_model_role("turbo")


def test_main_is_the_global_primary_pair() -> None:
    for spelling in ("main", "default", "smart"):
        assert resolve_role(spelling, _settings()) == RoleRef(
            "anthropic", "claude-sonnet-4-6", None
        )


def test_background_unset_raises_and_never_falls_back() -> None:
    # Unset means "the user has not chosen": no main-model fallback, no
    # built-in cheap default (either would spend without asking).
    for spelling in ("background", "fast"):
        with pytest.raises(BackgroundModelNotConfigured) as excinfo:
            resolve_role(spelling, _settings())
        assert "/background set" in str(excinfo.value)
    # Whitespace is not a model.
    with pytest.raises(BackgroundModelNotConfigured):
        resolve_role("background", _settings(llm_background_model="   "))


def test_a_role_name_stored_as_the_background_model_counts_as_unset() -> None:
    # "main" is not a model id: calling a model literally named "main" would
    # 404 with no hint, so every background feature reports how to fix it.
    for stored in ("main", "background", "Fast"):
        settings = _settings(llm_background_model=stored)
        assert not background_configured(settings)
        with pytest.raises(BackgroundModelNotConfigured) as excinfo:
            resolve_role("background", settings)
        assert "role name, not a model id" in str(excinfo.value)
        assert "/background set" in str(excinfo.value)


def test_background_bare_model_resolves_against_the_global_provider() -> None:
    assert resolve_role(
        "background", _settings(llm_background_model="claude-haiku-4-5-20251001")
    ) == RoleRef("anthropic", "claude-haiku-4-5-20251001", None)


def test_background_cross_provider_and_base_url_override() -> None:
    s = _settings(
        llm_background_model="openai:qwen2.5-7b",
        llm_background_base_url=" http://localhost:1234/v1 ",
    )
    assert resolve_role("fast", s) == RoleRef(
        "openai", "qwen2.5-7b", "http://localhost:1234/v1"
    )


def test_unknown_value_is_not_a_role() -> None:
    assert resolve_role("turbo", _settings()) is None
    assert resolve_role("openai:gpt-x", _settings()) is None


def test_resolve_role_accepts_mapping_settings() -> None:
    # command_service passes a dict from the settings API, not an object.
    mapping = {
        "llm_provider": "openai",
        "llm_model": "gpt-x",
        "llm_background_model": "gpt-mini",
    }
    assert resolve_role("main", mapping) == RoleRef("openai", "gpt-x", None)
    assert resolve_role("background", mapping) == RoleRef("openai", "gpt-mini", None)
    assert background_configured(mapping)
    assert not background_configured({"llm_background_model": ""})


def test_split_preserves_model_ids_with_colons() -> None:
    # A colon that is not a known provider prefix stays part of the model id.
    assert split_provider_model("gpt-4:turbo", "anthropic") == (
        "anthropic",
        "gpt-4:turbo",
    )
    assert split_provider_model("openai:gpt-4o-mini", "anthropic") == (
        "openai",
        "gpt-4o-mini",
    )
