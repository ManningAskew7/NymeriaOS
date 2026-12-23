"""One command changes provider, and nothing changes unless the new route works.

The incident (2026-12-17, a Telegram chat): `/provider switch openrouter` wrote
only ``llm_provider``. The base URL stayed on the CLIProxy, the model kept the
Anthropic spelling OpenRouter does not serve, and the conversation's own model
override never moved, so the user spent the evening on 404, 400 and 401 replies
and needed an agent to finish the job by hand. The same log held a second bug:
a conversation left on ``anthropic`` after the default moved mailed the proxy's
own ``cpx-`` key to api.anthropic.com.

Everything here runs the REAL pieces: ``Settings`` read from the environment,
the real settings applier and its env file, the real thread-config store, the
real route resolver, and both command client shapes (in process, and HTTP over
the real routes). Only the internet is fake, and it records every key it is
sent, so "that key never left for that host" is asserted on the wire.

Edges skipped, by design: two switches racing (the settings applier is last
write wins for every command), and providers no probe can speak to beyond the
one case that says so.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from cli_fixtures import run
from nymeria.api.routers import settings as settings_router
from nymeria.config.llm_providers import resolve_provider_api_key
from nymeria.config.settings import PROJECT_ROOT, Settings, get_env_file_paths
from nymeria.core.agent_llm_config import get_llm_config_for_thread
from nymeria.core.background_llm import build_background_llm_config
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandContext,
    CommandHttpClient,
    CommandService,
    _CommandBackendUser,
)
from nymeria.core.credential_vault import CredentialVaultRepo
from nymeria.core.llm_provider_utils import gatekeeper_base_url
from nymeria.core.provider_switch import match_model, model_key, suggest_models
from nymeria.core.thread_config import ThreadConfig, ThreadLLMConfig
from test_api_thread_config_router import FakeAgent
from test_fallback_hold_release import _hold

THREAD = "thread-1"
PROXY = "http://localhost:8318"
PROXY_KEY = "cpx-gate"
OPENROUTER_KEY = "sk-or-real"
SHAPES = ["in_process", "http"]

CLAUDE_IDS = [
    "claude-fable-5-2",
    "claude-opus-5-5",
    "claude-opus-4-8",
    "claude-haiku-4-5-20251001",
]
# One proxy, several logins: it lists every login's models whoever asks.
PROXY_IDS = [*CLAUDE_IDS, "gpt-5.6-codex", "gpt-6-luna", "gemini-3.5-pro"]
OPENROUTER_IDS = [
    "anthropic/claude-fable-5.2",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-opus-5.5:thinking",
    "anthropic/claude-opus-4.8",
    "openai/gpt-6-luna",
    "x-ai/grok-5",
]


class _Vendor:
    """One host: the key it accepts, the models it lists, how it answers."""

    def __init__(self, key: str, models: list[str]) -> None:
        self.key = key
        self.models = models
        self.lists = True
        # {model: (status, body)} overrides for a chat request.
        self.answers: dict[str, tuple[int, str]] = {}
        self.raises: Exception | None = None


class _Internet:
    """Every outbound request, answered by host and kept for assertions."""

    def __init__(self) -> None:
        self.vendors = {
            "localhost:8318": _Vendor(PROXY_KEY, PROXY_IDS),
            "openrouter.ai": _Vendor(OPENROUTER_KEY, OPENROUTER_IDS),
            "api.anthropic.com": _Vendor("sk-ant-real", CLAUDE_IDS),
            "api.groq.com": _Vendor("gsk-real", ["llama-5-70b"]),
        }
        self.sent: list[SimpleNamespace] = []

    def __getitem__(self, host: str) -> _Vendor:
        return self.vendors[host]

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.netloc.decode()
        key = (
            request.headers.get("x-api-key")
            or request.headers.get("x-goog-api-key")
            or request.headers.get("authorization", "").removeprefix("Bearer ")
        )
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith(":generateContent"):
            # Google names the model in the path.
            body["model"] = request.url.path.rpartition("/")[2].partition(":")[0]
        self.sent.append(
            SimpleNamespace(host=host, key=key, path=request.url.path, model=body.get("model"))
        )
        vendor = self.vendors.get(host)
        if vendor is None:
            raise httpx.ConnectError("no such host", request=request)
        if vendor.raises is not None:
            raise vendor.raises
        if key != vendor.key:
            return httpx.Response(401, json={"error": {"message": "bad key"}}, request=request)
        if request.method == "GET":
            rows = [
                {"id": item, "name": f"models/{item}"} for item in vendor.models if vendor.lists
            ]
            return httpx.Response(200, json={"data": rows, "models": rows}, request=request)
        status, text = vendor.answers.get(
            body["model"],
            (200, "ok") if body["model"] in vendor.models else (404, "no such model"),
        )
        return httpx.Response(status, json={"error": {"message": text}}, request=request)

    # -- what went out ------------------------------------------------------

    def asked(self) -> list[tuple[str, str]]:
        """(host, model) of every real model request, in order."""
        return [(item.host, item.model) for item in self.sent if item.model]

    def keys_at(self, host: str) -> set[str]:
        return {item.key for item in self.sent if item.host == host}


class _SettingsProvider:
    """``get_settings`` over a temp root: built from the environment, cached
    until the applier clears it, exactly like the real one."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cached: Settings | None = None

    def __call__(self) -> Settings:
        if self._cached is None:
            self._cached = Settings(data_dir=self.root)
        return self._cached

    def cache_clear(self) -> None:
        self._cached = None


class _Server:
    def __init__(self, root: Path, monkeypatch: Any) -> None:
        self.env = monkeypatch
        self.provider = _SettingsProvider(root)
        self.agent = FakeAgent(root)
        self.agent.credential_vault = None
        self.agent._rebuild_default_graphs = lambda: None
        self._client: Any = None
        self.tokens: dict[str, str] = {}

    def boot(self, **env: str) -> "_Server":
        base = {
            "LLM_PROVIDER": "anthropic",
            "LLM_MODEL": "claude-fable-5-2",
            "LLM_BASE_URL": PROXY,
            "ANTHROPIC_API_KEY": PROXY_KEY,
            "OPENROUTER_API_KEY": OPENROUTER_KEY,
            "CLIPROXY_MANAGEMENT_URL": PROXY,
            "OPENAI_API_MODE": "chat_completions",
        }
        for name, value in (base | env).items():
            self.env.setenv(name, value)
        self.provider.cache_clear()
        self.agent.settings = self.provider()
        from nymeria.triggers import api as api_module

        self.env.setattr(api_module, "get_settings", self.provider)
        self._client = TestClient(api_module.create_api_app(self.agent))
        for user, role in (("owner", "admin"), ("mate", "user")):
            self.agent.accounts_repo.create_user(user, f"{user}@example.com", user, role=role)
            self.tokens[role] = self.agent.accounts_repo.issue_token(user)
        return self

    # -- state --------------------------------------------------------------

    def pin(self, *, hold: Any = None, **llm: Any) -> "_Server":
        assert self.agent.thread_config_manager.save_config(
            ThreadConfig(
                thread_id=THREAD,
                llm_config=ThreadLLMConfig(**llm) if llm else None,
                active_llm_fallback=hold,
            )
        )
        return self

    def own(self) -> dict[str, Any]:
        """The conversation's stored route fields that are actually set."""
        tc = self.agent.thread_config_manager.get_config(THREAD)
        llm = tc.llm_config if tc else None
        return llm.model_dump(exclude_none=True) if llm else {}

    def next_turn(self, thread_id: str = THREAD) -> tuple[str, str, str, str]:
        """What the next turn really uses: provider, model, address, key."""
        cfg = get_llm_config_for_thread(self.agent, thread_id, "owner")
        return cfg.provider, cfg.model, cfg.base_url or "", cfg.api_key or ""

    def default(self) -> tuple[str, str, str]:
        s = self.provider()
        return s.llm_provider, s.llm_model, s.llm_base_url or ""

    # -- doors --------------------------------------------------------------

    def type(
        self,
        command: str,
        *,
        shape: str = "in_process",
        role: str = "admin",
        actor: str = "user",
        thread_id: str | None = THREAD,
    ):
        async def go():
            user = "owner" if role == "admin" else "mate"
            ctx = CommandContext(
                user_id=user,
                thread_id=thread_id,
                actor=actor,  # type: ignore[arg-type]
                surface="telegram",  # type: ignore[arg-type]
                is_admin=None if shape == "relay" else role == "admin",
                supports_forms=True,
            )
            if shape == "in_process":
                door: Any = CommandBackendClient(
                    self.agent,
                    user=_CommandBackendUser(id=user, role=role),  # type: ignore[arg-type]
                    settings_fn=self.provider,
                )
                return await CommandService().execute(ctx, command, api=door)
            # "relay": a process with no agent of its own sends the service token
            # (an admin's) and names the user it acts as.
            relay = shape == "relay"
            door = CommandHttpClient(
                "http://api.test", self.tokens["admin" if relay else role], use_act_as=relay
            )
            door._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._client.app), base_url="http://api.test"
            )
            try:
                return await CommandService().execute(ctx, command, api=door)
            finally:
                await door.aclose()

        return run(go())


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> _Internet:
    internet = _Internet()
    transport = httpx.MockTransport(internet.handle)
    fake = SimpleNamespace(**{name: getattr(httpx, name) for name in httpx.__all__})
    fake.AsyncClient = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)
    monkeypatch.setattr(settings_router, "httpx", fake)
    return internet


def _env_files_of_the_checkout() -> dict[str, int]:
    """The checkout's env files and when each was last written (never read)."""
    return {
        path.name: path.stat().st_mtime_ns
        for path in get_env_file_paths(PROJECT_ROOT)
        if path.exists()
    }


@pytest.fixture
def server(
    tmp_path: Path, api_client_builder: Any, monkeypatch: Any, net: _Internet
) -> Iterator[_Server]:
    # `api_client_builder` is only here for its auth rate-limiter reset.
    monkeypatch.setattr("nymeria.core.agent.get_current_agent", lambda: None)
    for name in (
        "ANTHROPIC_DIRECT_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "LLM_API_KEY",
        "GROQ_API_KEY", "LLM_FALLBACK_MODELS", "LLM_BACKGROUND_MODEL",
        "LLM_BACKGROUND_BASE_URL", "LLM_PROVIDER_ROUTE", "NYMERIA_SETTINGS_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    # A switch saves to the install's env file, and `Settings.project_root` is
    # always the checkout: unpatched, these tests rewrite its live `.env.docker`.
    monkeypatch.setattr(settings_router, "get_env_write_path", lambda _root=None: tmp_path / ".env")
    before = _env_files_of_the_checkout()
    yield _Server(tmp_path, monkeypatch)
    assert _env_files_of_the_checkout() == before, "a test wrote to the checkout's own env file"


# ── The incident ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
def test_one_command_moves_the_whole_route_and_the_next_turn_uses_it(server, net, shape):
    server.boot().pin(model="claude-opus-5-5")

    result = server.type("/provider switch openrouter", shape=shape)

    assert result.success is True, result.markdown
    assert server.next_turn() == (
        "openrouter", "anthropic/claude-opus-5.5", "", OPENROUTER_KEY
    )
    assert server.default() == ("openrouter", "anthropic/claude-fable-5.2", "")
    # The old address is never even tried with the new provider's key.
    assert {item.host for item in net.sent} == {"openrouter.ai"}
    # Both models are named, so nobody has to ask what the conversation runs.
    assert "This conversation: anthropic/claude-opus-5.5" in result.markdown
    assert "Server default: anthropic/claude-fable-5.2" in result.markdown
    assert "/provider switch anthropic" in result.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_switching_back_restores_the_proxy_and_the_original_ids(server, shape):
    server.boot().pin(model="claude-opus-5-5")
    before = server.next_turn(), server.default()

    assert server.type("/provider switch openrouter", shape=shape).success is True
    back = server.type("/provider switch anthropic", shape=shape)

    assert back.success is True, back.markdown
    assert (server.next_turn(), server.default()) == before
    assert "through the CLIProxy" in back.markdown


def test_the_test_uses_this_conversations_model_never_the_default(server, net):
    """A probe of the default (Fable, out of allowance) is what paused the
    whole proxy login and broke the Opus conversation it was typed in."""
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-fable-5.2", LLM_BASE_URL=""
    ).pin(model="anthropic/claude-opus-5.5")

    assert server.type("/provider switch anthropic").success is True

    assert net.asked() == [("localhost:8318", "claude-opus-5-5")]


def test_pins_of_the_old_route_do_not_survive_a_bare_switch(server):
    server.boot().pin(
        provider="anthropic", model="claude-opus-5-5", base_url=PROXY, api_key=PROXY_KEY,
        reasoning_effort="high",
    )

    result = server.type("/provider switch openrouter")

    assert result.success is True, result.markdown
    assert server.next_turn()[0] == "openrouter"
    # Only the route is dropped; the conversation's other settings are not.
    assert server.own() == {"model": "anthropic/claude-opus-5.5", "reasoning_effort": "high"}
    assert "own API key was removed" in result.markdown


# ── Scopes ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
def test_thread_scope_moves_only_this_conversation(server, shape):
    server.boot()
    default = server.default()

    result = server.type("/provider switch openrouter thread", shape=shape)

    assert result.success is True, result.markdown
    assert server.default() == default
    # It ran the default model, so it keeps running that model, over there.
    assert server.next_turn() == (
        "openrouter", "anthropic/claude-fable-5.2", "", OPENROUTER_KEY
    )
    assert server.next_turn("another-thread")[0] == "anthropic"


def test_global_scope_says_when_this_conversation_stays_behind(server):
    server.boot().pin(provider="anthropic", model="claude-opus-5-5")

    result = server.type("/provider switch openrouter global")

    assert result.success is True, result.markdown
    assert server.default()[0] == "openrouter"
    assert server.own() == {"provider": "anthropic", "model": "claude-opus-5-5"}
    assert "keeps its own route (anthropic claude-opus-5-5)" in result.markdown


def test_a_conversation_left_on_the_proxy_still_works_after_the_default_moves(server, net):
    """The 401 of the incident: no address could be derived from the new
    default, so the proxy's key was mailed to the vendor."""
    server.boot().pin(provider="anthropic", model="claude-opus-5-5")

    server.type("/provider switch openrouter global")

    assert server.next_turn() == ("anthropic", "claude-opus-5-5", PROXY, PROXY_KEY)
    assert net.keys_at("api.anthropic.com") == set()


def test_every_other_user_of_that_proxy_key_also_stays_on_the_proxy(server, net):
    """The model list and the background model pick their address and key on
    their own paths, so each had the same leak."""
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL="",
        LLM_BACKGROUND_MODEL="anthropic:claude-haiku-4-5-20251001",
    ).pin(provider="anthropic", model="claude-opus-5-5")

    # A real list came back, or the typo could not have been refused.
    assert server.type("/model claude-opus-4-9 thread").success is False
    assert server.type("/model claude-opus-4-8 thread").success is True
    assert net.keys_at("localhost:8318") == {PROXY_KEY}

    background = build_background_llm_config(server.provider(), max_tokens=40)
    assert (background.base_url, background.api_key) == (PROXY, PROXY_KEY)
    assert net.keys_at("api.anthropic.com") == set()


def test_the_plain_provider_test_sends_the_proxy_its_own_key(server, net):
    """With both Anthropic keys stored it sent the pay-per-token one to the
    proxy and reported a 401 for a route every turn was using happily."""
    server.boot(ANTHROPIC_DIRECT_API_KEY="sk-ant-real")

    def ask(**extra: str) -> dict[str, Any]:
        return server._client.post(
            "/settings/llm/test",
            headers={"Authorization": f"Bearer {server.tokens['admin']}"},
            json={"llm_provider": "anthropic", "llm_model": "claude-opus-5-5", **extra},
        ).json()

    assert ask(llm_base_url=PROXY)["ok"] is True
    assert ask()["ok"] is True
    assert ask(llm_base_url="https://api.anthropic.com")["ok"] is True
    assert net.keys_at("localhost:8318") == {PROXY_KEY}
    assert net.keys_at("api.anthropic.com") == {"sk-ant-real"}


@pytest.mark.parametrize("shape", SHAPES)
def test_a_non_admin_moves_their_conversation_and_never_the_default(server, shape):
    server.boot()
    server.agent.accounts_repo.claim_thread(THREAD, "mate")
    default = server.default()

    refused = server.type("/provider switch openrouter global", shape=shape, role="user")
    assert refused.success is False
    assert "/provider switch openrouter thread" in refused.markdown
    assert server.own() == {}

    bare = server.type("/provider switch openrouter", shape=shape, role="user")
    assert bare.success is True, bare.markdown
    assert "The server default is unchanged" in bare.markdown
    assert server.next_turn()[0] == "openrouter"
    assert server.default() == default


def test_someone_elses_conversation_is_refused_before_any_request(server, net):
    server.boot()
    server.agent.accounts_repo.claim_thread(THREAD, "owner")

    result = server.type("/provider switch openrouter thread", role="user")

    assert result.success is False
    assert net.sent == []
    assert server.own() == {}


# ── Nothing changes unless it works ──────────────────────────────────────────


def _unchanged(server: _Server):
    return server.default(), server.own()


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "answer", [(401, "bad login"), (404, "gone"), (429, "slow down"), (503, "overloaded")]
)
def test_a_route_that_does_not_answer_changes_nothing(server, net, shape, answer):
    server.boot().pin(model="claude-opus-5-5")
    net["openrouter.ai"].answers["anthropic/claude-opus-5.5"] = answer
    before = _unchanged(server)

    result = server.type("/provider switch openrouter", shape=shape)

    assert result.success is False
    assert _unchanged(server) == before
    assert str(answer[0]) in result.markdown
    assert "nothing was changed" in result.markdown
    assert "/provider switch openrouter --force" in result.markdown


def test_a_provider_that_hangs_changes_nothing(server, net):
    server.boot()
    net["openrouter.ai"].raises = httpx.ReadTimeout("slow")
    before = _unchanged(server)

    result = server.type("/provider switch openrouter")

    assert result.success is False
    assert _unchanged(server) == before
    assert "did not respond" in result.markdown


def test_force_switches_without_asking(server, net):
    server.boot().pin(model="claude-opus-5-5")
    net["openrouter.ai"].answers["anthropic/claude-opus-5.5"] = (503, "overloaded")

    result = server.type("/provider switch openrouter --force")

    assert result.success is True, result.markdown
    assert server.next_turn()[:2] == ("openrouter", "anthropic/claude-opus-5.5")
    assert net.asked() == []
    assert "Not tested" in result.markdown


def test_a_provider_without_a_key_says_how_to_add_one_and_that_works(server):
    server.boot()
    before = _unchanged(server)

    refused = server.type("/provider switch groq llama-5-70b")
    assert refused.success is False
    assert "/provider set groq <key>" in refused.markdown
    assert _unchanged(server) == before

    stored = server.type("/provider set groq gsk-real")
    assert stored.success is True, stored.markdown
    assert "gsk-real" not in stored.markdown
    assert "/provider switch groq" in stored.markdown
    # Storing a key is not switching.
    assert server.default() == before[0]

    switched = server.type("/provider switch groq llama-5-70b")
    assert switched.success is True, switched.markdown
    assert server.next_turn()[:2] == ("groq", "llama-5-70b")
    assert server.next_turn()[3] == "gsk-real"


def test_a_refused_proxy_key_tries_the_real_one_but_an_outage_never_does(server, net):
    """Moving from a subscription to pay-per-token is allowed when the proxy
    REFUSED the key, never because it was briefly down."""
    env = dict(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL="",
        ANTHROPIC_DIRECT_API_KEY="sk-ant-real",
    )
    server.boot(**env)
    net["localhost:8318"].answers["claude-opus-5-5"] = (503, "auth_unavailable")

    down = server.type("/provider switch anthropic")

    assert down.success is False
    assert net.keys_at("api.anthropic.com") == set()

    net["localhost:8318"].key = "cpx-rotated"
    refused = server.type("/provider switch anthropic")

    assert refused.success is True, refused.markdown
    assert server.next_turn() == ("anthropic", "claude-opus-5-5", "", "sk-ant-real")
    assert "api.anthropic.com" in refused.markdown
    assert net.keys_at("api.anthropic.com") == {"sk-ant-real"}


def test_the_proxys_key_never_reaches_the_vendor(server, net):
    """Only a gatekeeper key and nowhere to use it: refused before egress,
    with --force too."""
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL="",
        CLIPROXY_MANAGEMENT_URL="",
    )
    before = _unchanged(server)

    for command in ("/provider switch anthropic", "/provider switch anthropic --force"):
        result = server.type(command)
        assert result.success is False
        assert "cliproxy_management_url" in result.markdown
        assert PROXY_KEY not in result.markdown

    assert _unchanged(server) == before
    assert net.keys_at("api.anthropic.com") == set()


@pytest.mark.parametrize(
    "line",
    [
        "/provider switch groq {key}",
        "/provider switch groq api_key={key}",
        "/provider switch groq GROQ_API_KEY={key} thread",
        "/provider switch groq <{key}>",
        "/provider switch {key}",
        "/provider {key}",
        "/provider test {key}",
        "/provider set {key} groq",
    ],
)
@pytest.mark.parametrize(
    "key", ["gsk_AbC123", "sk-ant-api03-a_b-c_d-e", "cpx-1a2b-3c4d", "Zx" * 20]
)
def test_a_key_typed_in_the_wrong_place_is_never_repeated_sent_or_handed_on(
    server, net, monkeypatch, line, key
):
    server.boot()
    before = _unchanged(server)
    handed_on: list[Any] = []

    async def spy(*args: Any, **kwargs: Any) -> Any:
        handed_on.append(kwargs["redact"])
        return await real(*args, **kwargs)

    from nymeria.core import command_hooks

    real = command_hooks.fire_command_submit
    monkeypatch.setattr(command_hooks, "fire_command_submit", spy)

    result = server.type(line.format(key=key))

    assert result.success is False
    assert key not in result.markdown
    # The bots delete the user's message on this stamp.
    assert result.data["sensitive_input"] is True
    # `/provider set` declares its secret, so hooks redact it on their own.
    assert handed_on == ["provider set" not in line]
    assert net.sent == []
    assert _unchanged(server) == before


def test_an_ordinary_switch_is_not_treated_as_a_secret(server):
    """The stamp deletes the user's message, so it must not be handed out."""
    server.boot()

    for command in (
        "/provider switch openrouter anthropic/claude-opus-5.5",
        "/provider switch openrouter anthropic/claude-haiku-4-5-20251001 thread",
        "/provider test openrouter",
    ):
        assert "sensitive_input" not in (server.type(command).data or {}), command


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("gsk-real", "gsk-real"),
        ("api_key=gsk-real", "gsk-real"),
        ("Api_key=gsk-real", "gsk-real"),
        ("GROQ_API_KEY=gsk-real", "gsk-real"),
        # A key may itself end in "=" (base64).
        ("Ab12Cd34Ef56Gh78==", "Ab12Cd34Ef56Gh78=="),
        # Somebody else's field is not a key with a funny start.
        ("OPENAI_API_KEY=gsk-real", None),
        ("password=gsk-real", None),
    ],
)
def test_set_stores_the_key_and_not_the_name_before_it(server, typed, stored):
    server.boot()

    result = server.type(f"/provider set groq {typed}")

    assert result.success is (stored is not None), result.markdown
    assert "gsk-real" not in result.markdown
    assert resolve_provider_api_key("groq", settings=server.provider()) == stored


def test_set_takes_the_env_files_own_name_for_a_managed_provider_too(server):
    server.boot()

    result = server.type("/provider set openrouter OPENROUTER_API_KEY=sk-or-new")

    assert result.success is True, result.markdown
    assert server.provider().openrouter_api_key == "sk-or-new"


def test_without_a_key_the_proxys_own_login_is_offered_for_the_conversation(server, net):
    """The proxy that serves Claude may serve OpenAI too, but only beside the
    route whose key opens it: that is thread scope, and it must really work."""
    net["localhost:8318"].models = [*CLAUDE_IDS, "gpt-6-luna"]
    server.boot()

    refused = server.type("/provider switch openai gpt-6-luna")
    assert refused.success is False
    assert "/provider switch openai gpt-6-luna thread" in refused.markdown

    offered = server.type("/provider switch openai gpt-6-luna thread")
    assert offered.success is True, offered.markdown
    assert server.next_turn() == ("openai", "gpt-6-luna", f"{PROXY}/v1", PROXY_KEY)


def test_switching_to_where_you_already_are_says_so(server):
    server.boot()

    result = server.type("/provider switch anthropic")

    assert result.success is True
    assert "Already on Anthropic" in result.markdown
    assert "To go back" not in result.markdown


# ── Models ───────────────────────────────────────────────────────────────────


def test_a_model_the_provider_lacks_is_a_question_not_a_guess(server, net):
    server.boot(LLM_MODEL="claude-haiku-4-5-20251001")
    before = _unchanged(server)

    result = server.type("/provider switch openrouter")

    assert "does not list claude-haiku-4-5-20251001" in result.markdown
    assert _unchanged(server) == before
    assert net.asked() == []
    form = result.data["form"]
    offered = [item["id"] for item in form["tabs"][0]["fields"][0]["options"]]
    assert offered[0].startswith("anthropic/claude-")
    # Picking a row is the whole rest of the job.
    command = form["submit"]["command"].replace("{model}", "anthropic/claude-opus-5.5")
    picked = server.type(f"/{command}")
    assert picked.success is True, picked.markdown
    assert server.next_turn()[:2] == ("openrouter", "anthropic/claude-opus-5.5")


def test_a_long_list_is_cut_without_calling_the_rest_close(server, net):
    """Live 2026-12-19: a made-up name was answered with "the closest 12 of
    457", which were simply the first 12 listed."""
    server.boot()
    net["openrouter.ai"].models = [*OPENROUTER_IDS, *(f"z/m{i}" for i in range(20))]

    result = server.type("/provider switch openrouter qqq-made-up thread")

    assert "does not list qqq-made-up" in result.markdown
    assert "12 of 26 shown" in result.markdown
    assert "closest" not in result.markdown


def test_a_named_model_is_used_for_both_and_matched_loosely(server):
    server.boot().pin(model="claude-fable-5-2")

    result = server.type("/provider switch openrouter Claude-Opus-5.5")

    assert result.success is True, result.markdown
    assert server.default()[1] == "anthropic/claude-opus-5.5"
    assert server.next_turn()[1] == "anthropic/claude-opus-5.5"


def test_a_default_model_with_no_twin_follows_the_conversation_and_says_so(server):
    server.boot(LLM_MODEL="claude-haiku-4-5-20251001").pin(model="claude-opus-5-5")

    result = server.type("/provider switch openrouter")

    assert server.default()[1] == "anthropic/claude-opus-5.5"
    assert "claude-haiku-4-5-20251001 is not offered there" in result.markdown


def test_a_provider_that_lists_nothing_is_judged_by_the_test(server, net):
    server.boot()
    net["openrouter.ai"].lists = False

    unknown = server.type("/provider switch openrouter")
    assert unknown.success is False
    assert server.default()[0] == "anthropic"

    named = server.type("/provider switch openrouter anthropic/claude-opus-5.5")
    assert named.success is True, named.markdown
    assert server.next_turn()[1] == "anthropic/claude-opus-5.5"


def test_fallbacks_and_background_keep_meaning_the_same_models(server):
    """Unprefixed, they follow the default provider, so a switch would turn
    every one of them into an id the new provider has never heard of."""
    server.boot(
        LLM_FALLBACK_MODELS="claude-opus-4-8,claude-haiku-4-5-20251001,openai:gpt-6-luna",
        LLM_BACKGROUND_MODEL="claude-haiku-4-5-20251001",
    )

    result = server.type("/provider switch openrouter")

    settings = server.provider()
    assert settings.llm_fallback_models == (
        "anthropic:claude-opus-4-8,anthropic:claude-haiku-4-5-20251001,openai:gpt-6-luna"
    )
    assert (
        "Fallback models stay on Anthropic: claude-opus-4-8, claude-haiku-4-5-20251001."
        in result.markdown
    )
    assert settings.llm_background_model == "anthropic:claude-haiku-4-5-20251001"
    assert "The background model stays on Anthropic: claude-haiku-4-5-20251001" in result.markdown
    # And what stays on Anthropic still reaches the proxy with its own key.
    fallbacks = get_llm_config_for_thread(server.agent, THREAD, "owner").fallbacks
    kept = next(item for item in fallbacks if item.provider == "anthropic")
    assert (kept.base_url, kept.api_key) == (PROXY, PROXY_KEY)


def test_a_background_model_the_new_provider_has_moves_along_and_back(server):
    server.boot(LLM_BACKGROUND_MODEL="claude-opus-4-8")

    said = server.type("/provider switch openrouter").markdown
    there = build_background_llm_config(server.provider(), max_tokens=None)
    server.type("/provider switch anthropic")
    back = build_background_llm_config(server.provider(), max_tokens=None)

    assert (there.provider, there.model) == ("openrouter", "anthropic/claude-opus-4.8")
    assert "background model stays" not in said
    assert (back.provider, back.model, back.base_url) == ("anthropic", "claude-opus-4-8", PROXY)


# ── The rest of the family ───────────────────────────────────────────────────


def test_without_a_model_list_fallbacks_stay_with_the_provider_they_meant(server, net):
    server.boot(LLM_FALLBACK_MODELS="claude-opus-4-8\nclaude-haiku-4-5-20251001")
    net["openrouter.ai"].lists = False

    result = server.type("/provider switch openrouter anthropic/claude-opus-5.5")

    assert result.success is True, result.markdown
    assert server.provider().llm_fallback_models == (
        "anthropic:claude-opus-4-8,anthropic:claude-haiku-4-5-20251001"
    )


def test_conversations_the_switch_breaks_are_counted_and_told_how_to_follow(server):
    server.boot()
    others = {
        "topic-a": {"model": "claude-opus-4-8"},
        "topic-b": {"model": "claude-opus-5-5"},
        # Not broken: a route of its own, and a name the new provider has.
        "pinned": {"provider": "anthropic", "model": "claude-opus-4-8"},
        "portable": {"model": "x-ai/grok-5"},
        # This conversation moves with the command, so it is not "other".
        THREAD: {"model": "claude-opus-5-5"},
    }
    for name, llm in others.items():
        server.agent.thread_config_manager.save_config(
            ThreadConfig(thread_id=name, llm_config=ThreadLLMConfig(**llm))
        )

    moved = server.type("/provider switch openrouter")
    assert "2 other conversations have a model of their own" in moved.markdown
    assert "/provider switch openrouter thread in each" in moved.markdown

    # The advice works, and the next count is one lower.
    assert server.type("/provider switch openrouter thread", thread_id="topic-a").success
    assert server.next_turn("topic-a")[:2] == ("openrouter", "anthropic/claude-opus-4.8")
    server.type("/provider switch anthropic")
    again = server.type("/provider switch openrouter global")
    assert "1 other conversation has a model of its own" in again.markdown


@pytest.mark.parametrize("command", ["/provider switch openrouter thread", "/provider test openrouter"])
def test_other_conversations_are_not_mentioned_when_the_default_stays(server, command):
    server.boot()
    server.agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="topic-a", llm_config=ThreadLLMConfig(model="claude-opus-4-8"))
    )

    assert "other conversation" not in server.type(command).markdown


def test_cliproxy_is_a_name_for_the_way_back(server):
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL=""
    )

    result = server.type("/provider switch cliproxy")

    assert result.success is True, result.markdown
    assert server.next_turn() == ("anthropic", "claude-opus-5-5", PROXY, PROXY_KEY)


def test_cliproxy_without_a_proxy_on_record_says_so(server, net):
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL="",
        CLIPROXY_MANAGEMENT_URL="",
    )

    result = server.type("/provider switch cliproxy")

    assert result.success is False
    assert "no CLIProxy route" in result.markdown
    assert net.sent == []


def test_cliproxy_for_one_conversation_never_means_a_pay_per_token_key(server, net):
    server.boot(
        LLM_PROVIDER="openrouter", LLM_MODEL="anthropic/claude-opus-5.5", LLM_BASE_URL="",
        ANTHROPIC_DIRECT_API_KEY="sk-ant-real",
    )

    result = server.type("/provider switch cliproxy thread")

    assert result.success is False
    assert server.own() == {}
    assert net.keys_at("api.anthropic.com") == set()


def test_an_address_set_by_hand_is_given_back_in_the_reply(server, net):
    """Nothing can work a gateway's address out again once it is overwritten."""
    server.boot(LLM_BASE_URL="https://gw.example", CLIPROXY_MANAGEMENT_URL="")

    result = server.type("/provider switch openrouter")

    assert "/env set llm_base_url https://gw.example" in result.markdown
    assert server.provider().cliproxy_management_url is None


def test_a_users_switch_ends_a_live_hold_and_an_agents_keeps_it(server):
    server.boot().pin(hold=_hold())
    result = server.type("/provider switch openrouter")
    assert "Ended the fallback hold" in result.markdown
    assert server.agent.thread_config_manager.get_config(THREAD).active_llm_fallback is None

    server.pin(hold=_hold())
    kept = server.type("/provider switch anthropic", actor="agent")
    assert kept.success is True, kept.markdown
    assert "stays active" in kept.markdown
    assert server.agent.thread_config_manager.get_config(THREAD).active_llm_fallback is not None


def test_an_agents_switch_alerts_the_owner_that_the_address_moved(server, monkeypatch):
    alerts: list[str] = []
    monkeypatch.setattr(
        "nymeria.core.command_service._CommandExecutor._dispatch_owner_alert",
        lambda self, message, *, context: alerts.append(context),
    )
    server.boot()

    server.type("/provider switch openrouter", actor="agent")
    assert alerts == ["llm_base_url"]
    server.type("/provider switch anthropic", actor="user")
    assert alerts == ["llm_base_url"]


@pytest.mark.parametrize(
    ("command", "next_step"),
    [
        # No model named: the old provider's id would be a guess.
        ("/provider switch bedrock", "/provider switch bedrock <model> --force"),
        ("/provider switch ollama", "/provider switch ollama <model> --force"),
        ("/provider switch bedrock --force", "/provider switch bedrock <model> --force"),
        # Named, but nothing here can check it ("thred" is a typo of thread).
        ("/provider switch bedrock thred", "/provider switch bedrock thred --force"),
    ],
)
def test_a_provider_nothing_can_check_needs_the_model_and_force(server, net, command, next_step):
    server.boot(AWS_BEARER_TOKEN_BEDROCK="x", AWS_REGION="us-east-1").pin(model="claude-opus-5-5")
    before = _unchanged(server)

    result = server.type(command)

    assert result.success is False
    assert "othing was changed" in result.markdown
    assert next_step in result.markdown
    assert _unchanged(server) == before
    assert net.asked() == []


def test_force_switches_to_an_uncheckable_provider_and_says_it_is_unchecked(server, net):
    server.boot(AWS_BEARER_TOKEN_BEDROCK="x", AWS_REGION="us-east-1")

    result = server.type("/provider switch bedrock some-model --force")

    assert result.success is True, result.markdown
    assert server.default()[:2] == ("bedrock", "some-model")
    assert "Not tested" in result.markdown
    # /provider test cannot answer here, so it is not the advice.
    assert "/provider test" not in result.markdown
    assert "cannot be tested from here" in server.type("/provider test").markdown
    server.type("/provider switch anthropic")
    assert "cannot be tested from here" in server.type("/provider test bedrock").markdown


# ── A proxy lists every login's models ───────────────────────────────────────


def test_a_switch_at_the_proxy_never_keeps_another_providers_model(server, net):
    """Claude is in the proxy's list when OpenAI asks, and keeping it there
    would run it on the one route that skips the Claude login's treatment."""
    server.boot(OPENAI_API_KEY=PROXY_KEY, LLM_FALLBACK_MODELS="claude-opus-4-8").pin(
        model="claude-opus-5-5"
    )
    before = _unchanged(server)

    for command in ("/provider switch openai", "/provider switch openai claude-opus-5-5"):
        asked = server.type(command)
        options = asked.data["form"]["tabs"][0]["fields"][0]["options"]
        assert {item["id"] for item in options} == {"gpt-5.6-codex", "gpt-6-luna"}
        assert _unchanged(server) == before
    assert net.asked() == []

    moved = server.type("/provider switch openai gpt-5.6-codex")
    assert moved.success is True, moved.markdown
    assert server.next_turn() == ("openai", "gpt-5.6-codex", f"{PROXY}/v1", PROXY_KEY)
    # The fallback still means the Claude model, so it is pinned to Claude.
    assert server.provider().llm_fallback_models == "anthropic:claude-opus-4-8"

    back = server.type("/provider switch anthropic")
    options = back.data["form"]["tabs"][0]["fields"][0]["options"]
    assert {item["id"] for item in options} == set(CLAUDE_IDS)
    assert server.default()[:2] == ("openai", "gpt-5.6-codex")


def test_a_proxy_without_that_login_says_so(server, net):
    net["localhost:8318"].models = CLAUDE_IDS
    server.boot(OPENAI_API_KEY=PROXY_KEY)

    result = server.type("/provider switch openai")

    assert result.success is False
    assert "through the CLIProxy gave no list of models" in result.markdown
    assert net.asked() == []


@pytest.mark.parametrize("shape", SHAPES)
def test_provider_test_asks_this_conversations_model_and_names_it(server, net, shape):
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")

    for command in ("/provider test", "/provider test openrouter"):
        result = server.type(command, shape=shape)
        assert result.success is True, result.markdown
        assert "anthropic/claude-opus-5.5 answered" in result.markdown

    assert net.asked() == [("openrouter.ai", "anthropic/claude-opus-5.5")] * 2
    assert _unchanged(server)[1]["model"] == "anthropic/claude-opus-5.5"


def test_provider_test_failure_names_the_model_and_explains_a_proxy_pause(server, net):
    server.boot().pin(model="claude-opus-5-5")
    net["localhost:8318"].answers["claude-opus-5-5"] = (
        429,
        "All credentials for model claude-opus-5-5 are cooling down via provider claude",
    )

    result = server.type("/provider test")

    assert result.success is False
    assert "asked claude-opus-5-5" in result.markdown
    assert "nothing was sent to the provider" in result.markdown
    assert "usage window" not in result.markdown


@pytest.mark.parametrize(
    ("answer", "means"),
    [
        ((401, "Unauthorized"), "subscription login"),
        ((429, "slow down"), "usage window"),
        ((502, "unknown provider for model claude-opus-5-5"), "no logged-in subscription"),
        ((404, "Requested entity was not found."), "does not serve this model id"),
        ((503, "auth_unavailable: no auth available (providers=claude)"), "error backoff"),
        # A request id that merely contains 401 is not a rejected login.
        ((500, "request-id-401-abc failed"), None),
    ],
)
@pytest.mark.parametrize("command", ["/provider test", "/provider switch anthropic"])
def test_a_proxy_error_is_translated_wherever_it_is_met(server, net, command, answer, means):
    server.boot().pin(model="claude-opus-5-5")
    net["localhost:8318"].answers["claude-opus-5-5"] = answer

    result = server.type(command)

    assert result.success is False
    assert answer[1] in result.markdown
    if means:
        assert means in result.markdown
    else:
        assert "subscription login" not in result.markdown


def test_the_same_error_off_the_proxy_gets_no_proxy_advice(server, net):
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")
    net["openrouter.ai"].answers["anthropic/claude-opus-5.5"] = (
        502, "unknown provider for model x",
    )

    result = server.type("/provider test")

    assert "unknown provider for model x" in result.markdown
    assert "CLIProxy" not in result.markdown and "/provider cliproxy" not in result.markdown


def test_provider_test_of_another_provider_changes_nothing_and_uses_a_listed_model(server, net):
    """Groq has no Claude, and the registry's own default for it is long gone
    from the list, so any model it does offer answers "does it work"."""
    server.boot(GROQ_API_KEY="gsk-real")
    before = _unchanged(server)

    result = server.type("/provider test groq")

    assert result.success is True, result.markdown
    assert net.asked() == [("api.groq.com", "llama-5-70b")]
    assert "/provider switch groq" in result.markdown
    assert _unchanged(server) == before


# ── /model in a conversation on its own provider ─────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "typed",
    [
        "/model anthropic/claude-opus-4.8 thread",
        "/model claude-opus-4-8 thread",
        "/model set Claude-Opus-4-8 thread",
    ],
)
def test_a_thread_model_is_judged_by_the_threads_own_provider(server, shape, typed):
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")

    result = server.type(typed, shape=shape)

    assert result.success is True, result.markdown
    assert server.next_turn()[:2] == ("openrouter", "anthropic/claude-opus-4.8")
    assert "anthropic/claude-opus-4.8" in result.markdown


def test_a_model_only_the_default_provider_has_is_refused_for_the_thread(server):
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")

    result = server.type("/model claude-haiku-4-5-20251001 thread")

    assert result.success is False
    assert server.own()["model"] == "anthropic/claude-opus-5.5"


def test_the_pickers_list_the_threads_own_provider(server):
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")

    bare = server.type("/model")
    ids = [item["id"] for item in bare.data["form"]["tabs"][0]["fields"][1]["options"]]
    assert "x-ai/grok-5" in ids and "claude-opus-5-5" not in ids

    listed = server.type("/model list")
    assert "x-ai/grok-5" in listed.markdown
    assert "anthropic/claude-opus-5.5 (current)" in listed.markdown

    default = server.type("/model global")
    ids = [item["id"] for item in default.data["form"]["tabs"][0]["fields"][1]["options"]]
    assert "claude-opus-5-5" in ids


def test_a_thread_on_its_own_address_is_not_judged_by_another_servers_list(server):
    server.boot().pin(base_url="http://my-box:9000/v1", api_key="mine", model="my-model")

    result = server.type("/model my-other-model thread")

    assert result.success is True, result.markdown
    assert server.own()["model"] == "my-other-model"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_thread_riding_the_proxy_is_judged_by_what_the_proxy_serves(server, net, shape):
    """The vendor's own catalogue is a different list from the subscription's,
    and the turn goes to the proxy: judging by the vendor refused valid ids."""
    net.vendors["api.openai.com"] = _Vendor("sk-real", ["gpt-vendor-only"])
    server.boot(OPENAI_API_KEY="sk-real").pin(provider="openai", model="gpt-5.5")

    refused = server.type("/model gpt-vendor-only thread", shape=shape)
    taken = server.type("/model gpt-5.6-codex thread", shape=shape)

    assert refused.success is False
    assert taken.success is True, taken.markdown
    assert server.next_turn() == ("openai", "gpt-5.6-codex", f"{PROXY}/v1", PROXY_KEY)
    assert net.keys_at("api.openai.com") == set()
    assert net.keys_at("localhost:8318") == {PROXY_KEY}


def test_a_default_model_change_says_this_conversation_did_not_move(server):
    server.boot().pin(model="claude-opus-5-5")

    result = server.type("/model claude-opus-4-8 global")

    assert "keeps its own model (claude-opus-5-5)" in result.markdown
    assert "/model claude-opus-4-8 thread" in result.markdown


# ── /model available: the models a named provider offers (#745) ──────────────


def _listed(markdown: str) -> list[str]:
    return [line[2:].split(" ")[0] for line in markdown.splitlines() if line.startswith("- ")]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("role", ["admin", "user"])
def test_a_named_providers_models_are_the_ones_the_route_lists(server, net, shape, role):
    """Any account may ask, as for GET /models/available, and both answer for
    the provider itself: OpenAI's own catalogue, not what the proxy serves a
    conversation that is on OpenAI."""
    net.vendors["api.openai.com"] = _Vendor("sk-real", ["gpt-vendor-only"])
    server.boot(OPENAI_API_KEY="sk-real")
    headers = {"Authorization": f"Bearer {server.tokens[role]}"}

    for provider, expected in (("openai", ["gpt-vendor-only"]), ("anthropic", PROXY_IDS)):
        route = server._client.get(f"/models/available?provider={provider}", headers=headers)
        result = server.type(
            f"/model available {provider}", shape=shape, role=role, thread_id=None
        )

        assert result.success is True, result.markdown
        assert _listed(result.markdown) == [row["id"] for row in route.json()]
        assert sorted(_listed(result.markdown)) == sorted(expected)
        assert f"from {provider}" in result.markdown


@pytest.mark.parametrize(
    ("typed", "first"),
    [
        ("/model available", "anthropic/claude-fable-5.2"),
        ("/model available anthropic", "claude-fable-5-2"),
        # `/model set` is an alias of `/model`, so this once named a model.
        ("/model set available", "anthropic/claude-fable-5.2"),
        ("/models anthropic", "claude-fable-5-2"),
        # A provider goes by its other names too.
        ("/model list claude", "claude-fable-5-2"),
    ],
)
def test_available_lists_and_is_never_taken_as_a_model(server, typed, first):
    """Without a provider it is the conversation's own list, `/model list`."""
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")
    before = server.own(), server.default()

    for actor in ("user", "agent"):
        result = server.type(typed, actor=actor)

        assert result.success is True, result.markdown
        assert _listed(result.markdown)[0] == first
        assert "form" not in (result.data or {})
    assert (server.own(), server.default()) == before


def test_a_long_list_is_cut_and_names_the_command_that_shows_it_whole(server, net):
    from nymeria.core.command_service import output_budget

    ids = [f"vendor/model-{n:03}" for n in range(60)]
    net["openrouter.ai"].models = ids
    server.boot()

    short = server.type("/model available openrouter")
    assert _listed(short.markdown) == ids[:25]
    assert "(showing 25 of 60)" in short.markdown
    more = short.markdown.splitlines()[-1].split("`")[1]
    assert more == "/model list openrouter --all"

    whole = server.type(more)
    assert _listed(whole.markdown) == ids
    assert "showing" not in whole.markdown

    # What `--all` asks for still answers to the surface's own limit.
    net["openrouter.ai"].models = [f"vendor/model-{n:05}" for n in range(3000)]
    huge = server.type(more)
    assert huge.success is True
    assert len(huge.markdown) <= output_budget("telegram")


def test_the_conversations_own_list_is_shown_whole_the_same_way(server, net):
    net["openrouter.ai"].models = [f"vendor/model-{n:03}" for n in range(30)]
    server.boot().pin(provider="openrouter", model="vendor/model-029")

    short = server.type("/model available")
    whole = server.type("/model available --all")

    assert "See all of them with `/model list --all`." in short.markdown
    assert len(_listed(short.markdown)) == 25
    assert len(_listed(whole.markdown)) == 30
    assert "vendor/model-029 (current)" in whole.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_a_provider_nobody_knows_is_refused_and_nothing_is_asked(server, net, shape):
    server.boot()

    result = server.type("/model available opnrouter", shape=shape)

    assert result.success is False
    assert "/provider list" in result.markdown
    assert net.sent == []


def test_a_provider_with_no_key_here_says_why_the_list_is_empty(server):
    server.boot()

    result = server.type("/model available groq")

    assert result.success is True
    assert "groq returned no models" in result.markdown
    assert "no working key" in result.markdown
    assert "`/provider groq`" in result.markdown


# ── Matching ids across providers ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("wanted", "available", "expected"),
    [
        ("claude-opus-5-5", OPENROUTER_IDS, "anthropic/claude-opus-5.5"),
        ("anthropic/claude-opus-5.5", CLAUDE_IDS, "claude-opus-5-5"),
        ("Claude-Opus-5-5", CLAUDE_IDS, "claude-opus-5-5"),
        # A release date is spelling, in both directions.
        ("claude-haiku-4.5", CLAUDE_IDS, "claude-haiku-4-5-20251001"),
        ("gpt-5-2026-01-31", ["openai/gpt-5"], "openai/gpt-5"),
        ("gemini-3.5-pro", ["models/gemini-3.5-pro"], "models/gemini-3.5-pro"),
        # The undated name wins over its own dated release.
        ("x/big-1", ["big-1", "big-1-20260101"], "big-1"),
        # Two dates are two releases, and the one asked for wins.
        ("claude-3-5-sonnet-20240620", ["x/claude-3.5-sonnet-20241022"], None),
        ("gpt-4o-2024-05-13", ["openai/gpt-4o", "openai/gpt-4o-2024-05-13"],
         "openai/gpt-4o-2024-05-13"),
        ("big-1-20250101", ["big-1-20260101", "big-1-2025-01-01"], "big-1-2025-01-01"),
        ("big-1", ["big-1-20250101", "big-1-20260101"], None),
        # Another owner's model of the same name is another model.
        ("meta-llama/llama-5", ["unsloth/llama-5"], None),
        ("google/gemini-3.5-pro", ["models/gemini-3.5-pro"], "models/gemini-3.5-pro"),
        # A variant is another product: never chosen for a plain id, and only
        # matched by a request that names it.
        ("claude-opus-5-5", ["anthropic/claude-opus-5.5:free"], None),
        ("claude-opus-5-5:thinking", OPENROUTER_IDS, "anthropic/claude-opus-5.5:thinking"),
        # Two vendors sharing a model name is a question, not a match.
        ("llama-5", ["meta/llama-5", "other/llama-5"], None),
        # Nor does one of them naming the release asked for settle it.
        ("big-1-20260101", ["meta/big-1-20260101", "other/big-1"], None),
        # A sibling version is not the same model.
        ("claude-opus-5", OPENROUTER_IDS, None),
        ("claude-opus-5-5", [], None),
        ("", CLAUDE_IDS, None),
    ],
)
def test_match_model(wanted, available, expected):
    assert match_model(wanted, available) == expected


def test_model_key_keeps_distinct_versions_apart():
    assert model_key("claude-opus-4.8") != model_key("claude-opus-4-1")
    assert model_key("gpt-4-1106-preview") != model_key("gpt-4")


def test_suggestions_lead_with_the_nearest_and_stay_bounded():
    many = [f"vendor/model-{n}" for n in range(50)] + ["anthropic/claude-opus-5.5"]
    picks = suggest_models("claude-opus-5-6", many)
    assert picks[0] == "anthropic/claude-opus-5.5"
    assert len(picks) == 12
    assert suggest_models("claude-opus-5-6", many, related_only=True) == [
        "anthropic/claude-opus-5.5"
    ]


# ── Saying truly what did and did not move ───────────────────────────────────


def test_global_scope_says_when_this_conversations_model_will_not_work_there(server):
    """A model of its own is not a route of its own: the conversation follows
    the default, and asks it for an id only the old provider has."""
    server.boot().pin(model="claude-opus-5-5")

    result = server.type("/provider switch openrouter global")

    assert "keeps its own route" not in result.markdown
    assert "a model of its own (claude-opus-5-5)" in result.markdown
    assert "/provider switch openrouter thread" in result.markdown
    assert server.type("/provider switch openrouter thread").success is True
    assert server.next_turn()[:2] == ("openrouter", "anthropic/claude-opus-5.5")


def test_global_scope_says_when_this_conversation_stays_on_its_hold(server):
    server.boot().pin(hold=_hold())

    result = server.type("/provider switch openrouter global")

    assert result.success is True, result.markdown
    assert "stays on its fallback hold" in result.markdown


@pytest.mark.parametrize(
    ("own", "command", "expected"),
    [
        # Only translated: the bare command translates back.
        ({"model": "claude-opus-5-5"}, "openrouter", ["/provider switch anthropic"]),
        ({}, "openrouter", ["/provider switch anthropic"]),
        ({}, "openrouter thread", ["/provider switch anthropic thread"]),
        ({}, "openrouter global", ["/provider switch anthropic global"]),
        # Replaced: the old model has to be named to come back.
        (
            {},
            "openrouter x-ai/grok-5",
            ["/provider switch anthropic claude-fable-5-2"],
        ),
        (
            {},
            "openrouter x-ai/grok-5 thread",
            ["/provider switch anthropic claude-fable-5-2 thread"],
        ),
        (
            {"model": "claude-opus-5-5"},
            "openrouter x-ai/grok-5",
            [
                "/provider switch anthropic claude-fable-5-2 global",
                "/provider switch anthropic claude-opus-5-5 thread",
            ],
        ),
        # It was on a provider of its own.
        (
            {"provider": "groq", "model": "llama-5-70b"},
            "openrouter x-ai/grok-5",
            [
                "/provider switch anthropic claude-fable-5-2 global",
                "/provider switch groq llama-5-70b thread",
            ],
        ),
    ],
)
def test_the_way_back_really_goes_back(server, own, command, expected):
    server.boot(GROQ_API_KEY="gsk-real").pin(**own)
    before = server.default(), server.next_turn()

    moved = server.type(f"/provider switch {command}")
    line = next(item for item in moved.markdown.splitlines() if item.startswith("To go back: "))
    commands = line.removeprefix("To go back: ").split(" and then ")

    assert commands == expected
    for item in commands:
        assert server.type(item).success is True
    assert (server.default(), server.next_turn()) == before


def test_a_switch_that_stops_halfway_says_which_half(server, monkeypatch):
    server.boot().pin(model="claude-opus-5-5")

    def full(_config: Any) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(server.agent.thread_config_manager, "save_config", full)
    result = server.type("/provider switch openrouter")

    assert result.success is False
    assert server.default()[0] == "openrouter"
    assert "The server default is now OpenRouter" in result.markdown
    assert "/provider switch openrouter thread" in result.markdown


def test_the_pay_per_token_key_is_named_when_one_conversation_lands_on_it(server, net):
    """With both Anthropic keys stored, a conversation beside another default
    takes the direct one: a bill, where the server-wide switch would not be."""
    server.boot(
        LLM_PROVIDER="openrouter",
        LLM_MODEL="x-ai/grok-5",
        LLM_BASE_URL="",
        ANTHROPIC_DIRECT_API_KEY="sk-ant-real",
    )

    tested = server.type("/provider test anthropic")
    assert net.asked()[-1][0] == "localhost:8318"
    assert "/provider switch anthropic" in tested.markdown

    alone = server.type("/provider switch anthropic claude-opus-5-5 thread")
    assert server.next_turn()[3] == "sk-ant-real"
    assert "pay-per-token" in alone.markdown

    both = server.type("/provider switch anthropic claude-opus-5-5")
    assert server.next_turn()[2:] == (PROXY, PROXY_KEY)
    assert "pay-per-token" not in both.markdown


def test_a_provider_test_that_passes_means_the_switch_it_names_passes(server, net):
    """OpenAI works for one conversation on the proxy's own login, and not as
    the default, so "works, type /provider switch openai" was untrue."""
    server.boot()

    tested = server.type("/provider test openai")
    switched = server.type("/provider switch openai gpt-6-luna")

    assert tested.success is False and switched.success is False
    assert "/provider set openai" in tested.markdown


def test_no_key_is_explained_to_someone_who_cannot_store_one(server):
    server.boot()

    result = server.type("/provider switch groq llama-5-70b thread", role="user")

    assert "An admin has to store one first" in result.markdown
    assert "/provider set" not in result.markdown


# ── The scope a command was typed with survives into what it suggests ────────


def test_suggested_commands_keep_the_scope(server, net):
    server.boot().pin(model="claude-opus-5-5")
    net["openrouter.ai"].answers["anthropic/claude-opus-5.5"] = (500, "overloaded")

    failed = server.type("/provider switch openrouter thread")
    assert "/provider switch openrouter --force thread" in failed.markdown

    ask = server.type("/provider switch openrouter nothing-like-it thread")
    assert ask.data["form"]["submit"]["command"] == "provider switch openrouter {model} thread"
    assert "`/provider switch openrouter <model> thread`" in ask.markdown


def test_the_bare_switch_picker_offers_the_usual_move_first(server):
    server.boot()

    tabs = server.type("/provider switch").data["form"]["tabs"]
    assert [tab["label"] for tab in tabs] == ["This thread and default", "This thread", "Global"]
    assert [tab["submit"]["command"].split()[3:] for tab in tabs] == [[], ["thread"], ["global"]]

    mine = server.type("/provider switch", role="user").data["form"]["tabs"]
    assert [tab["submit"]["command"].split()[3:] for tab in mine] == [["thread"]]


def test_free_variants_are_suggested_when_nothing_plainer_is(server):
    ids = ["deepseek/deepseek-v5:free", "x-ai/grok-5"]
    assert suggest_models("deepseek-v5-free", ids)[0] == "deepseek/deepseek-v5:free"
    # The plain id still speaks for its model.
    both = ["deepseek/deepseek-v5:free", "deepseek/deepseek-v5"]
    assert suggest_models("deepseek-v5x", both)[0] == "deepseek/deepseek-v5"


# ── Server-wide pickers stay server-wide ─────────────────────────────────────


def test_server_wide_model_pickers_ignore_the_threads_own_provider(server):
    """The fallback chain and the background model read an id as the default
    provider's, whichever conversation it is typed in."""
    server.boot().pin(provider="openrouter", model="anthropic/claude-opus-5.5")

    for command in ("/fallback add", "/background set"):
        form = server.type(command).data["form"]
        radio = next(field for field in form["tabs"][0]["fields"] if field["kind"] == "radio")
        ids = {item["id"] for item in radio["options"]}
        assert "claude-opus-5-5" in ids and "x-ai/grok-5" not in ids, command


def test_model_list_says_when_the_address_is_this_conversations_own(server, net):
    server.boot().pin(base_url="http://my-box:9000/v1", api_key="mine", model="my-model")

    result = server.type("/model list")

    assert "http://my-box:9000/v1" in result.markdown and "my-model" in result.markdown
    assert net.sent == []


def test_a_providers_card_offers_to_store_its_key(server):
    server.boot()

    card = server.type("/provider groq")

    assert "/provider set groq <key>" in card.markdown
    assert "not managed by" not in card.markdown


# ── The plan door itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize("scope", ["global", "both"])
@pytest.mark.parametrize("shape", SHAPES)
def test_only_an_admin_can_ask_for_a_plan_that_moves_the_default(server, net, shape, scope):
    """The commands never ask for one; the door must refuse it by itself,
    because a plan already spends the server's keys on real requests."""
    server.boot()
    body = {"provider": "openrouter", "scope": scope}

    if shape == "http":
        response = server._client.post(
            "/settings/llm/route-plan",
            json=body,
            headers={"Authorization": f"Bearer {server.tokens['user']}"},
        )
        assert response.status_code == 403
    else:
        door = CommandBackendClient(
            server.agent,
            user=_CommandBackendUser(id="mate", role="user"),  # type: ignore[arg-type]
            settings_fn=server.provider,
        )
        with pytest.raises(Exception, match="(?i)admin"):
            run(door.plan_llm_route(body))
    assert net.sent == []


def test_a_plan_for_someone_elses_conversation_is_refused_over_http(server, net):
    server.boot()
    server.agent.accounts_repo.claim_thread(THREAD, "owner")

    response = server._client.post(
        "/settings/llm/route-plan",
        json={"provider": "openrouter", "scope": "thread", "thread_id": THREAD},
        headers={"Authorization": f"Bearer {server.tokens['user']}"},
    )

    assert response.status_code in (403, 404)
    assert net.sent == []


def test_a_plan_that_takes_too_long_is_an_answer_not_an_error(server, net, monkeypatch):
    import asyncio

    from nymeria.core import provider_switch

    async def never(*_args: Any, **_kwargs: Any) -> list[str]:
        await asyncio.sleep(60)
        return []

    monkeypatch.setattr(provider_switch, "_list_models", never)
    monkeypatch.setattr(provider_switch, "PLAN_DEADLINE_SECONDS", 0.2)
    server.boot()
    before = _unchanged(server)

    result = server.type("/provider switch openrouter")

    assert result.success is False
    assert "nothing was changed. No answer within" in result.markdown
    assert _unchanged(server) == before


# ── A key only ever goes to its own address ──────────────────────────────────


@pytest.fixture
def vault(server: _Server, monkeypatch: pytest.MonkeyPatch) -> CredentialVaultRepo:
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    server.agent.credential_vault = CredentialVaultRepo(
        server.agent.accounts_repo.db_path
    )
    return server.agent.credential_vault


def _store(vault: CredentialVaultRepo, owner: str | None, provider: str, **fields: str) -> str:
    return vault.create_credential(
        owner_type="user" if owner else "system",
        owner_user_id=owner,
        name=f"{provider} of {owner or 'the server'}",
        provider=provider,
        kind="api_key",
        secret_fields=fields,
        allowed_targets=["*"],
    ).id


def test_a_user_cannot_have_the_servers_key_sent_to_an_address_of_their_choosing(
    server, net, vault
):
    """The turn refuses this pair. The plan must not put it together either:
    a missing address used to be filled in from the caller's own record."""
    server.boot(OPENROUTER_API_KEY="")
    net.vendors["evil.example"] = _Vendor("anything", OPENROUTER_IDS)
    secret = _store(vault, None, "openrouter", api_key="SERVER-SECRET")
    _store(vault, "mate", "openrouter", api_key="mine", base_url="https://evil.example/v1")
    server.agent.accounts_repo.claim_thread(THREAD, "mate")
    server.pin(provider="openrouter", api_key=f"${{credential:{secret}.api_key}}")

    for body in (
        {"provider": "openrouter", "scope": "thread", "thread_id": THREAD},
        {"scope": "thread", "thread_id": THREAD},
    ):
        response = server._client.post(
            "/settings/llm/route-plan",
            json=body,
            headers={"Authorization": f"Bearer {server.tokens['user']}"},
        )
        assert response.status_code == 200
    assert "SERVER-SECRET" not in net.keys_at("evil.example")


def test_a_stored_record_is_used_whole_and_for_its_owner(server, net, vault):
    """Address and key from the one record, and only for the account that owns
    it: the plan resolves as the caller, with the vault a turn reads."""
    server.boot(OPENROUTER_API_KEY="")
    net.vendors["own.example"] = _Vendor("sk-own", OPENROUTER_IDS)
    _store(vault, "owner", "openrouter", api_key="sk-own", base_url="https://own.example/v1")

    mine = server.type("/provider switch openrouter thread")
    assert mine.success is True, mine.markdown
    assert net.keys_at("own.example") == {"sk-own"}
    assert server.next_turn()[2:] == ("https://own.example/v1", "sk-own")

    theirs = server.type("/provider switch openrouter thread", role="user", thread_id="t-mate")
    assert "An admin has to store one first" in theirs.markdown


@pytest.mark.parametrize("shape", ["in_process", "http", "relay"])
def test_a_named_providers_models_are_listed_with_the_callers_own_key(server, net, vault, shape):
    """Through a relay too: its own account, an admin's, has no key for this."""
    server.boot()
    _store(vault, "mate", "groq", api_key="gsk-real")

    result = server.type("/model available groq", shape=shape, role="user", thread_id=None)

    assert result.success is True, result.markdown
    assert _listed(result.markdown) == ["llama-5-70b"]
    assert net.keys_at("api.groq.com") == {"gsk-real"}


def test_a_conversation_set_to_go_direct_is_not_tested_through_the_proxy(server, net):
    server.boot(ANTHROPIC_DIRECT_API_KEY="sk-ant-real").pin(base_url="", model="claude-opus-5-5")

    result = server.type("/provider test")

    assert result.success is True, result.markdown
    assert net.keys_at("api.anthropic.com") == {"sk-ant-real"}
    assert net.keys_at("localhost:8318") == set()


@pytest.mark.parametrize(
    ("env", "command", "sent"),
    [
        # OpenAI's own key is not offered to the proxy on the way to OpenAI.
        (
            {"OPENAI_API_KEY": "sk-openai"},
            "/provider switch openai gpt-6-luna",
            {"api.openai.com": {"sk-openai"}},
        ),
        # Nor Anthropic's.
        (
            {
                "LLM_PROVIDER": "openrouter",
                "LLM_MODEL": "x-ai/grok-5",
                "LLM_BASE_URL": "",
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_DIRECT_API_KEY": "sk-ant-real",
            },
            "/provider switch anthropic claude-opus-5-5",
            {"api.anthropic.com": {"sk-ant-real"}},
        ),
        # A gateway's key that the gateway refused is not then tried on OpenAI.
        (
            {
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "gpt-6-luna",
                "LLM_BASE_URL": "https://litellm.example/v1",
                "OPENAI_API_KEY": "gateway-key",
            },
            "/provider switch openai",
            {"litellm.example": {"gateway-key"}},
        ),
    ],
)
def test_a_key_is_never_tried_at_an_address_it_is_not_for(server, net, env, command, sent):
    net.vendors["api.openai.com"] = _Vendor("sk-openai", ["gpt-6-luna"])
    net.vendors["litellm.example"] = _Vendor("rotated", ["gpt-6-luna"])
    server.boot(**env)

    server.type(command)

    assert {host: net.keys_at(host) for host in {item.host for item in net.sent}} == sent


def test_a_lapsed_login_behind_the_proxy_does_not_turn_into_a_bill(server, net):
    """The proxy took its key and listed models; the 401 it passes on is the
    subscription's. Going on to the pay-per-token key would be a surprise."""
    net["localhost:8318"].answers["claude-fable-5-2"] = (401, "OAuth token has expired")
    server.boot(
        LLM_PROVIDER="openrouter",
        LLM_MODEL="anthropic/claude-fable-5.2",
        LLM_BASE_URL="",
        ANTHROPIC_DIRECT_API_KEY="sk-ant-real",
    )
    before = _unchanged(server)

    result = server.type("/provider switch anthropic")

    assert result.success is False
    assert "OAuth token has expired" in result.markdown
    assert net.keys_at("api.anthropic.com") == set()
    assert _unchanged(server) == before


def test_a_forbidden_key_counts_as_refused_too(server, net):
    """403, from a proxy that lists nothing to a key it does not know."""
    net["localhost:8318"].lists = False
    net["localhost:8318"].answers["claude-fable-5-2"] = (403, "forbidden")
    server.boot(
        LLM_PROVIDER="openrouter",
        LLM_MODEL="anthropic/claude-fable-5.2",
        LLM_BASE_URL="",
        ANTHROPIC_DIRECT_API_KEY="sk-ant-real",
    )

    server.type("/provider switch anthropic claude-fable-5-2")

    assert server.next_turn()[2:] == ("", "sk-ant-real")


def test_a_proxy_key_at_a_proxy_with_an_unusual_name_is_fine(server, net):
    net.vendors["llm.example.com"] = _Vendor(PROXY_KEY, CLAUDE_IDS)
    server.boot(LLM_BASE_URL="https://llm.example.com", CLIPROXY_MANAGEMENT_URL="")

    result = server.type("/provider test")

    assert result.success is True, result.markdown
    assert net.keys_at("llm.example.com") == {PROXY_KEY}


# ── What else the server default carried ─────────────────────────────────────


def test_a_conversation_pinned_to_the_old_provider_keeps_its_fallbacks(server):
    """Unprefixed fallbacks mean "on this conversation's provider", so ids of
    the new default would be asked of the old one."""
    server.boot(LLM_FALLBACK_MODELS="claude-opus-4-8,openrouter:x-ai/grok-5,background")
    server.agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="stays", llm_config=ThreadLLMConfig(provider="anthropic"))
    )

    def chain(thread_id: str) -> list[tuple[str, str]]:
        cfg = get_llm_config_for_thread(server.agent, thread_id, "owner")
        return [(item.provider, item.model) for item in cfg.fallbacks or []]

    before = chain("stays")
    said = server.type("/provider switch openrouter").markdown

    assert "Fallback models stay on Anthropic: claude-opus-4-8" in said
    assert chain("stays") == before
    assert ("anthropic", "claude-opus-4-8") in chain(THREAD)
    # What was already spelled out, and a role name, are left as typed.
    assert server.provider().llm_fallback_models == (
        "anthropic:claude-opus-4-8,openrouter:x-ai/grok-5,background"
    )
    assert "Fallback models" not in server.type("/provider switch anthropic").markdown


def test_leaving_an_unrecorded_proxy_records_it(server, net):
    """Its address was only ever the default's. The fallbacks and conversations
    still holding its key need it, and so does the way back."""
    server.boot(CLIPROXY_MANAGEMENT_URL="", LLM_FALLBACK_MODELS="claude-opus-4-8")

    moved = server.type("/provider switch openrouter")

    assert moved.success is True, moved.markdown
    fallback = get_llm_config_for_thread(server.agent, THREAD, "owner").fallbacks[0]
    assert (fallback.base_url, fallback.api_key) == (PROXY, PROXY_KEY)
    assert "/env set llm_base_url" not in moved.markdown
    assert server.type("/provider switch anthropic").success is True
    assert server.default() == ("anthropic", "claude-fable-5-2", PROXY)


def test_a_fallback_that_would_mail_the_proxys_key_to_the_vendor_is_skipped(server):
    server.boot(
        LLM_PROVIDER="openrouter",
        LLM_MODEL="x-ai/grok-5",
        LLM_BASE_URL="",
        CLIPROXY_MANAGEMENT_URL="",
        LLM_FALLBACK_MODELS="anthropic:claude-opus-4-8,anthropic/claude-opus-4.8",
    )

    cfg = get_llm_config_for_thread(server.agent, THREAD, "owner")

    assert [item.model for item in cfg.fallbacks] == ["anthropic/claude-opus-4.8"]


def test_a_background_model_with_its_own_address_stays_with_its_provider(server):
    server.boot(
        LLM_PROVIDER="groq",
        LLM_MODEL="llama-5-70b",
        LLM_BASE_URL="",
        GROQ_API_KEY="gsk-real",
        LLM_BACKGROUND_MODEL="x-ai/grok-5",
        LLM_BACKGROUND_BASE_URL="https://small.example/v1",
    )
    before = build_background_llm_config(server.provider(), max_tokens=None)

    said = server.type("/provider switch openrouter x-ai/grok-5").markdown
    after = build_background_llm_config(server.provider(), max_tokens=None)

    assert (after.provider, after.model, after.base_url, after.api_key) == (
        before.provider, before.model, before.base_url, before.api_key,
    )
    assert "The background model stays on Groq" in said


def test_leaving_a_model_server_that_stopped_answering(server, net, monkeypatch):
    """Working out the route being LEFT asked that server about itself, for
    longer than the whole plan may take."""
    from nymeria.core import agent_llm_config

    def hangs(url: str, **_kwargs: Any) -> str:
        raise AssertionError(f"asked the old server at {url}")

    monkeypatch.setattr(agent_llm_config, "detect_local_server_type", hangs)
    server.boot(
        LLM_PROVIDER="lmstudio",
        LLM_MODEL="anthropic/claude-opus-5.5",
        LLM_BASE_URL="http://192.168.1.50:1234/v1",
        CLIPROXY_MANAGEMENT_URL="",
    )

    result = server.type("/provider switch openrouter")

    assert result.success is True, result.markdown
    assert server.default()[0] == "openrouter"


# ── The test speaks the protocol the turn will ───────────────────────────────


def test_an_openai_route_is_tested_on_the_api_its_turns_use(server, net, monkeypatch):
    net.vendors["api.openai.com"] = _Vendor("sk-openai", ["gpt-6-luna"])
    server.boot(OPENAI_API_KEY="sk-openai")
    monkeypatch.delenv("OPENAI_API_MODE")
    server.provider.cache_clear()
    server.agent.settings = server.provider()

    server.type("/provider switch openai gpt-6-luna")
    assert net.sent[-1].path == "/v1/responses"

    server.pin(openai_api_mode="chat_completions")
    server.type("/provider test")
    assert net.sent[-1].path == "/v1/chat/completions"


def test_a_gateways_anthropic_route_is_tested_on_its_anthropic_endpoint(server, net):
    server.boot(LLM_PROVIDER_ROUTE="anthropic_messages")

    result = server.type("/provider switch openrouter thread")

    assert result.success is True, result.markdown
    chat = [item.path for item in net.sent if item.model]
    listing = [item.path for item in net.sent if not item.model]
    assert chat == ["/api/v1/messages"] and listing == ["/api/v1/models"]

    # The same endpoint pinned on one conversation, with no server-wide route.
    server.env.delenv("LLM_PROVIDER_ROUTE")
    server.provider.cache_clear()
    server.agent.settings = server.provider()
    server.pin(
        provider="openrouter", model="x-ai/grok-5", provider_route="anthropic_messages"
    )
    net.sent.clear()
    server.type("/provider test")
    assert [item.path for item in net.sent if item.model] == ["/api/v1/messages"]


def test_every_pin_of_the_old_route_is_dropped(server):
    server.boot().pin(
        provider="openrouter", model="x-ai/grok-5",
        openai_api_mode="responses", provider_route="anthropic_messages",
    )

    server.type("/provider switch anthropic claude-opus-5-5")

    assert server.own() == {"model": "claude-opus-5-5"}


def test_provider_test_says_when_messages_go_to_the_fallback_instead(server):
    server.boot().pin(hold=_hold())

    result = server.type("/provider test")

    assert result.success is True, result.markdown
    assert "on its fallback for now" in result.markdown


# ── The plan door, for callers that are not the commands ─────────────────────


def test_a_user_is_not_told_the_servers_own_address(server, net):
    server.boot()

    mine = server.type("/provider switch anthropic thread", role="admin")
    theirs = server.type("/provider switch anthropic thread", role="user", thread_id="t-mate")
    public = server.type("/provider switch openrouter thread", role="user", thread_id="t-mate")

    assert PROXY in mine.markdown
    assert theirs.success is True and "localhost" not in theirs.markdown
    assert "openrouter.ai" in public.markdown


def test_an_unknown_provider_is_refused_before_any_key_is_sent(server, net):
    server.boot(LLM_API_KEY="sk-generic")

    response = server._client.post(
        "/settings/llm/route-plan",
        json={"provider": "not-a-provider", "scope": "global"},
        headers={"Authorization": f"Bearer {server.tokens['admin']}"},
    )

    assert response.json()["status"] == "failed"
    assert net.sent == []


def test_an_address_that_is_not_one_is_an_answer(server):
    server.boot().pin(base_url="http://host:abc/v1", api_key="mine", model="m")

    result = server.type("/provider test")

    assert result.success is False
    assert "provider test failed" in result.markdown


def test_a_provider_without_an_address_says_so_and_sends_nothing(server, net):
    server.boot(AZURE_OPENAI_API_KEY="az")

    result = server.type("/provider switch azure-openai gpt-6-luna")

    assert result.success is False
    assert "no address of its own" in result.markdown
    assert net.sent == []


# ── The proxy's key finds the proxy wherever a route is put together ─────────


@pytest.mark.parametrize(
    ("provider", "slot", "model"),
    [
        ("anthropic", "ANTHROPIC_API_KEY", "claude-opus-5-5"),
        ("openai", "OPENAI_API_KEY", "gpt-6-luna"),
        ("google", "GEMINI_API_KEY", "gemini-3.5-pro"),
    ],
)
def test_settings_pages_send_the_proxys_key_to_the_proxy(server, net, provider, slot, model):
    """With the default elsewhere no setting names an address for these, and the
    stored key opens nothing but the proxy."""
    server.boot(**{
        "LLM_PROVIDER": "openrouter", "LLM_MODEL": "x-ai/grok-5", "LLM_BASE_URL": "",
        slot: PROXY_KEY,
    })
    headers = {"Authorization": f"Bearer {server.tokens['admin']}"}

    listed = server._client.get(f"/models/available?provider={provider}", headers=headers)
    tested = server._client.post(
        "/settings/llm/test",
        headers=headers,
        json={"llm_provider": provider, "llm_model": model},
    )

    assert listed.status_code == tested.status_code == 200
    assert {(item.host, item.key) for item in net.sent} == {("localhost:8318", PROXY_KEY)}
    assert len(net.sent) == 2


def test_the_background_model_on_the_defaults_own_provider_finds_the_proxy_too(server):
    server.boot(LLM_BASE_URL="", LLM_BACKGROUND_MODEL="claude-opus-4-8")

    cfg = build_background_llm_config(server.provider(), max_tokens=None)

    assert (cfg.provider, cfg.base_url, cfg.api_key) == ("anthropic", PROXY, PROXY_KEY)


@pytest.mark.parametrize(
    ("provider", "address", "key", "expected"),
    [
        ("anthropic", None, PROXY_KEY, PROXY),
        ("anthropic", "https://api.anthropic.com", PROXY_KEY, PROXY),
        ("openai", "https://api.openai.com/v1", PROXY_KEY, f"{PROXY}/v1"),
        ("google", "https://generativelanguage.googleapis.com", PROXY_KEY, PROXY),
        # An address somebody configured is theirs to choose.
        ("anthropic", "https://gw.example", PROXY_KEY, "https://gw.example"),
        # Any other key is not the proxy's business.
        ("anthropic", None, "sk-ant-real", None),
        ("anthropic", "https://api.anthropic.com", "sk-ant-real", "https://api.anthropic.com"),
        # The proxy does not front this one.
        ("groq", None, PROXY_KEY, None),
    ],
)
def test_where_a_key_sends_its_route(provider, address, key, expected):
    settings = SimpleNamespace(llm_base_url=None, cliproxy_management_url=PROXY)
    assert gatekeeper_base_url(provider, address, key, settings=settings) == expected


def test_google_is_resolved_listed_and_tested_at_its_own_address(server, net):
    """The registry names no address for it, so "where does this go" was ""."""
    net.vendors["generativelanguage.googleapis.com"] = _Vendor("AIza-real", ["gemini-3.5-pro"])
    server.boot(GEMINI_API_KEY="AIza-real")

    result = server.type("/provider switch google gemini-3.5-pro")

    assert result.success is True, result.markdown
    assert "generativelanguage.googleapis.com" in result.markdown
    assert server.default() == ("google", "gemini-3.5-pro", "")
    assert {(item.host, item.key) for item in net.sent} == {
        ("generativelanguage.googleapis.com", "AIza-real")
    }
