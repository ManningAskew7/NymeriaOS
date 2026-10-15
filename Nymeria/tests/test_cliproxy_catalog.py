"""Route-shape invariants for the CLIProxy provider catalog.

The catalog is the single source of truth for how each CLI subscription
routes into Nymeria's LLM settings (provider, base-URL shape, key setting,
API mode). The wizard, the /cliproxy router, and both frontends consume it,
so these tests pin the shapes the runtime depends on (see
core/agent_llm_config.py for the ANTHROPIC_API_KEY vs ANTHROPIC_DIRECT_API_KEY
split and vendor/react_agent/providers.py for the root-vs-/v1 handling).
"""

from __future__ import annotations

import pytest

from nymeria.cliproxy.catalog import (
    CLIPROXY_PROVIDERS,
    cliproxy_channel_label,
    cliproxy_data_plane_url,
    get_cliproxy_provider,
    list_cliproxy_providers,
)


def test_every_entry_has_a_complete_route_shape():
    for spec in list_cliproxy_providers():
        assert spec.id and spec.label and spec.oauth_endpoint, spec
        assert spec.flow in ("browser", "device"), spec.id
        assert spec.nymeria_provider in ("anthropic", "openai", "google"), spec.id
        assert spec.url_shape in ("root", "v1"), spec.id
        # By catalog invariant every key_setting is a ServerSettingsUpdate
        # field name (the global apply-route setattrs it verbatim).
        assert spec.key_setting in (
            "anthropic_api_key",
            "openai_api_key",
            "gemini_api_key",
        ), spec.id
        assert spec.default_model, spec.id
        # Browser flows complete via POST /oauth-callback and need the
        # normalizer name; a target without one can only complete
        # server-side, so it must be a device flow. (A device target MAY
        # keep a callback name for an older proxy that served it as a
        # browser flow: grok, pinned below.)
        if spec.flow == "browser":
            assert spec.callback_provider, spec.id
        if spec.callback_provider is None:
            assert spec.flow == "device", spec.id


def test_grok_is_a_device_flow_that_keeps_its_v71_callback_name():
    """S3: CLIProxy v7.2+ serves xAI as a device flow (v8.0.29
    RequestXAIToken), so the catalog says device. v7.1 served it as a
    browser PKCE flow; keeping the "xai" callback name lets start_oauth
    read an unannounced v7.1 start as browser and keep the paste path."""
    spec = get_cliproxy_provider("grok")
    assert spec is not None
    assert spec.flow == "device"
    assert spec.callback_provider == "xai"
    assert "device" in spec.description.lower()
    assert "7.1.x proxies only" not in spec.description


def test_gemini_cli_says_it_is_gone_from_current_proxies():
    """S4: removed upstream in v7.2.20, so the probe hides it on the pin;
    the entry stays (v7.1 rollback) but must not read as a live option."""
    spec = get_cliproxy_provider("gemini-cli")
    assert spec is not None
    assert "removed from CLIProxy v7.2.20" in spec.description
    assert "Antigravity" in spec.description


def test_claude_routes_anthropic_root_with_gatekeeper_key():
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    assert spec.nymeria_provider == "anthropic"
    assert spec.url_shape == "root"
    # The cpx- gatekeeper goes to ANTHROPIC_API_KEY, never the DIRECT slot.
    assert spec.key_env_var == "ANTHROPIC_API_KEY"
    assert spec.api_mode == ""


def test_codex_routes_openai_v1_responses():
    spec = get_cliproxy_provider("codex")
    assert spec is not None
    assert spec.nymeria_provider == "openai"
    assert spec.url_shape == "v1"
    assert spec.api_mode == "responses"
    assert spec.key_env_var == "OPENAI_API_KEY"


def test_generic_clis_route_openai_v1_chat_completions():
    """gemini-cli and kimi stay on chat_completions deliberately: for
    gemini-cli it is the least-bad wire (native inbound destroys thought
    signatures), and for kimi it is the channel's BEST wire (the openai to
    openai pair is a byte-level passthrough, while the kimi responses
    translator drops replayed reasoning items and sampling params; kimi
    channel audit 2026-08-07)."""
    for provider_id in ("gemini-cli", "kimi"):
        spec = get_cliproxy_provider(provider_id)
        assert spec is not None, provider_id
        assert spec.nymeria_provider == "openai", provider_id
        assert spec.url_shape == "v1", provider_id
        assert spec.api_mode == "chat_completions", provider_id


def test_grok_routes_openai_v1_responses():
    """Grok rides /v1/responses like codex, because the xai channel's
    upstream format IS codex: that surface is a near byte-for-byte
    passthrough (reasoning items stream and replay across turns, no
    injected medium effort default, upstream failures produce terminal
    events), while the chat_completions translator silently drops replayed
    reasoning_content and injects effort medium when omitted (xai channel
    audit 2026-08-07)."""
    spec = get_cliproxy_provider("grok")
    assert spec is not None
    assert spec.nymeria_provider == "openai"
    assert spec.url_shape == "v1"
    assert spec.api_mode == "responses"


def test_kimi_and_grok_default_models():
    """kimi-k3 is the user-priority default (newest, 1M context per the
    proxy's live registry; source-audit-verified, no live login yet).
    grok-4.3 stays default over grok-4.5 until the xai channel is
    re-verified on the upgraded proxy (backlog #151): v7.1.61 deletes
    grok-4.5's reasoning config before the POST, so it would think
    invisibly there."""
    kimi = get_cliproxy_provider("kimi")
    grok = get_cliproxy_provider("grok")
    assert kimi is not None and grok is not None
    assert kimi.default_model == "kimi-k3"
    assert grok.default_model == "grok-4.3"


def test_antigravity_routes_google_native_at_the_proxy_root():
    """Antigravity rides the native Gemini wire, not the OpenAI shim.

    The native inbound surface is the lossless one: real functionCall
    thoughtSignatures round-trip (the OpenAI translator replaces every one
    with the bypass sentinel, which measurably degrades long agentic
    loops), and the translator never manufactures an empty model turn.
    Root URL because the google-genai SDK appends /v1beta/models/... to
    its base itself; the key lands in GEMINI_API_KEY, which the google
    factory reads. Live-verified 2026-08-07
    (docs: private/cliproxy-gemini-native-inbound-2026-08.md; the
    surface audit's antigravity x native row corroborates)."""
    spec = get_cliproxy_provider("antigravity")
    assert spec is not None
    assert spec.nymeria_provider == "google"
    assert spec.url_shape == "root"
    assert spec.api_mode == ""
    assert spec.key_env_var == "GEMINI_API_KEY"
    # Bare host root: the SDK appends /v1beta itself; a /v1 here would
    # produce /v1/v1beta/... and break routing.
    assert (
        cliproxy_data_plane_url("http://localhost:8318/", spec)
        == "http://localhost:8318"
    )


def test_gemini_cli_carries_tos_warning():
    spec = get_cliproxy_provider("gemini-cli")
    assert spec is not None
    assert spec.tos_warning


def test_gemini_cli_is_demoted_to_legacy_below_antigravity():
    """Every Gemini-channel surface steers users to Antigravity.

    Consumers (wizard, /provider list, GET /cliproxy/status, desktop
    picker) render the catalog in declaration order and show the label
    and description verbatim, so the ordering and the wording ARE the
    steering mechanism; there is no separate UI rule."""
    ids = [spec.id for spec in list_cliproxy_providers()]
    assert ids.index("antigravity") < ids.index("gemini-cli")
    spec = get_cliproxy_provider("gemini-cli")
    assert spec is not None
    assert "legacy" in spec.label.lower()
    assert spec.description.startswith("LEGACY")
    assert "antigravity" in spec.description.lower()


def test_kimi_is_a_device_flow():
    spec = get_cliproxy_provider("kimi")
    assert spec is not None
    assert spec.flow == "device"
    assert spec.callback_provider is None


def test_grok_uses_the_xai_oauth_endpoint():
    spec = get_cliproxy_provider("grok")
    assert spec is not None
    assert spec.oauth_endpoint == "xai"
    assert spec.callback_provider == "xai"
    # Lookup by endpoint name resolves too (callback handling convenience).
    assert get_cliproxy_provider("xai") is spec


def test_catalog_ids_are_unique():
    ids = [spec.id for spec in CLIPROXY_PROVIDERS]
    assert len(ids) == len(set(ids))


def test_data_plane_url_root_vs_v1():
    claude = get_cliproxy_provider("claude")
    codex = get_cliproxy_provider("codex")
    assert claude is not None and codex is not None
    base = "http://cli-proxy-api:8317"
    assert cliproxy_data_plane_url(base, claude) == "http://cli-proxy-api:8317"
    assert cliproxy_data_plane_url(base, codex) == "http://cli-proxy-api:8317/v1"
    # Trailing slashes and an accidental /v1 on the management URL normalize.
    assert (
        cliproxy_data_plane_url("http://localhost:8318/v1/", claude)
        == "http://localhost:8318"
    )
    assert (
        cliproxy_data_plane_url("http://localhost:8318/", codex)
        == "http://localhost:8318/v1"
    )


def test_default_models_resolve_real_context_windows(monkeypatch):
    """Every catalog default_model must resolve its context window from a
    real tier (curated row, bundled catalog, or family rule), never the
    128k _default: the default is what a fresh subscription login compacts
    against, and a silent 128k cap on a 1M-window model was a review
    finding (2026-08-05, antigravity's gemini-3.6-flash-high)."""
    from nymeria.config import model_capabilities as mc

    monkeypatch.setattr(mc, "_fetch_openrouter_models", lambda: {})
    for spec in CLIPROXY_PROVIDERS:
        limit = mc.get_context_limit(spec.default_model)
        assert limit and limit > 128000, (spec.id, spec.default_model, limit)


def test_model_owner_set_only_where_verified():
    """owned_by attribution for the proxy's flat /v1/models pool. Verified
    live on v7.1.61 for claude/codex/gemini-cli and, since the first real
    antigravity login (2026-08-05), for antigravity too. Kimi and grok
    MUST stay unset until observed on a live login: consumers partition on
    this field, and a wrong guess would bury real models."""
    owners = {
        spec.id: spec.model_owner for spec in CLIPROXY_PROVIDERS
    }
    assert owners == {
        "claude": "anthropic",
        "codex": "openai",
        "gemini-cli": "google",
        "antigravity": "antigravity",
        "kimi": "",
        "grok": "",
    }


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        # Provider slot alone names the channel for the single-channel slots.
        ("anthropic", "claude-fable-5", "Claude"),
        ("anthropic", "", "Claude"),
        ("google", "gemini-3.6-flash-high", "Antigravity"),
        ("google", "", "Antigravity"),
        # The openai slot is the shared compat surface: the model id names
        # the channel.
        ("openai", "gpt-5.5", "Codex"),
        ("openai", "codex-mini", "Codex"),
        ("openai", "claude-fable-5", "Claude"),
        ("openai", "kimi-k2.5", "Kimi"),
        ("openai", "grok-4.3", "Grok"),
        # Either Google channel can serve a gemini id on the compat wire,
        # so the channel stays generic (plan decision: no spelling
        # heuristic).
        ("openai", "gemini-3.6-flash-high", "Gemini"),
        ("openai", "gemini-3-pro-preview", "Gemini"),
        # Case-insensitive on both axes.
        ("OpenAI", "GPT-5.5", "Codex"),
        ("Anthropic", "claude-fable-5", "Claude"),
    ],
)
def test_channel_label_names_the_serving_channel(provider, model, expected):
    assert cliproxy_channel_label(provider, model) == expected


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        # gpt-oss ids were observed in the ANTIGRAVITY pool (catalog note,
        # 2026-08-05), so the Codex guess would be wrong: stay unknown.
        ("openai", "gpt-oss-120b"),
        # Unrecognized ids and empty models on the shared surface.
        ("openai", "llama-3-70b"),
        ("openai", ""),
        # Slots no CLIProxy channel routes as.
        ("openrouter", "gpt-5.5"),
        ("custom", "gemini-3-pro"),
        ("", "gpt-5.5"),
    ],
)
def test_channel_label_returns_empty_when_channel_is_not_inferable(provider, model):
    assert cliproxy_channel_label(provider, model) == ""


def test_channel_label_covers_every_catalog_spec():
    """Register-style ratchet tying the label tables to the spec rows.

    cliproxy_channel_label's provider/prefix tables restate what the
    CLIPROXY_PROVIDERS rows determine, and nothing else ties the two
    together: without this, a future spec (new provider slot or new model
    family) would silently render the channel-blind fallback. gemini-cli
    deliberately maps to the generic "Gemini" (either Google channel can
    serve a gemini id on the compat wire). A new spec must land a row here,
    which is the decision this test exists to force.
    """
    labels = {
        spec.id: cliproxy_channel_label(spec.nymeria_provider, spec.default_model)
        for spec in CLIPROXY_PROVIDERS
    }
    assert labels == {
        "claude": "Claude",
        "codex": "Codex",
        "antigravity": "Antigravity",
        "gemini-cli": "Gemini",
        "kimi": "Kimi",
        "grok": "Grok",
    }


def test_channel_label_strips_padded_inputs():
    assert cliproxy_channel_label("  openai  ", "  GPT-5.5  ") == "Codex"
    assert cliproxy_channel_label(" Anthropic ", "") == "Claude"
    assert cliproxy_channel_label("openai", "   ") == ""


def test_claude_default_model_is_current():
    """claude-opus-5 is proven serving on the OAuth surface (live 2026-08-10
    global default); claude-opus-4-7 was stale on the browse page, and
    claude-fable-5 was observed 404 on OAuth (2026-07-01), so it is not the
    default until observed serving."""
    claude = get_cliproxy_provider("claude")
    assert claude is not None
    assert claude.default_model == "claude-opus-5"
