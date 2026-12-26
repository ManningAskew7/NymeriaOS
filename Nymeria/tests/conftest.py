from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

# Suite hermeticity, layer 1 (backlog #101 entry 20): pin the project root to
# this checkout BEFORE the first `nymeria` import below. Importing any
# `nymeria.*` module runs `configure_project_root()` and freezes both
# `config.settings.PROJECT_ROOT` and the Settings dotenv paths at import time,
# so an ambient NYMERIA_PROJECT_ROOT (e.g. a multi-instance operator export)
# would silently point the whole suite at another instance's config.env.
os.environ["NYMERIA_PROJECT_ROOT"] = str(Path(__file__).resolve().parents[1])
# The thin CLI's local sign-in stays off for every test, subprocess launches
# included: a tokenless `nymeria cli` probes the loopback backend and mints a
# token in `get_settings().data_dir / accounts.db`, which under the suite is
# the CHECKOUT's data dir, and the probe would reach whatever backend this box
# runs. Set before the env snapshot, so per-test restores keep it. Tests of the
# feature pass `local_install=` to `select_agent_client` themselves.
os.environ["NYMERIA_CLI_LOCAL_LOGIN"] = "0"

from nymeria.config.settings import (  # noqa: E402
    reset_env_loading_state_for_tests as _reset_env_loading_state,
    suppress_env_file_loading as _suppress_env_file_loading,
)
from nymeria.triggers import api as api_module  # noqa: E402

# Suite hermeticity, layer 2: with the root pinned, the checkout's own .env /
# config.env / .env.docker are still sitting there to be read (a stray
# .env.docker is exactly why `_offline_tool_search_singleton` below exists), and
# reading them is how the suite ends up running against live operator config
# (#294).
#
# Since #302 those files reach Settings through ONE materializing call
# (`load_env_files_into_environ`, made at boot by run.py and idempotently by
# `get_settings()`), so suppressing that call is the defense: no
# `Settings()` and no `cache_clear()` anywhere in the suite can pull the
# checkout's files into `os.environ`. The one other reader, the provider-key
# dotenv fallback in `config/llm_providers.py`, asks the same switch
# (`env_file_reads_suppressed`). Real env vars keep their normal
# precedence; a test that WANTS a file names its own project_root (tmp_path),
# which stays served. Composes with the suite-wide `clear_settings_cache`
# fixture below.
_suppress_env_file_loading()

# Suite hermeticity, layer 3: pin the process environment itself.
#
# Layers 1 and 2 make every Settings() resolve from real env vars only. That
# is a hole, not a floor: anything writing to `os.environ` between here and a
# test defeats both, because real env vars are exactly what is left. The
# measured case (backlog #294) was `run.py`, whose import-time
# `load_dotenv(..., override=True)` merged the operator's real `.env.docker`
# into the process during COLLECTION, since two test modules import `run` at
# module scope. 65 of that file's 72 keys map to Settings fields, so most of
# the suite silently ran against live deployment config on any machine with a
# populated checkout, and the only visible symptom was two Twitch tests that
# read as an xdist flake. Production code under test writes env too (backlog
# #299).
#
# So snapshot the environment here, while it is still clean (conftest is
# imported before any test module), and restore it before every test. Real
# shell exports are part of the snapshot and keep their normal precedence:
# this guarantees only that no test inherits another's writes, whenever those
# happened.
#
# A HOOK rather than an autouse fixture, deliberately. Autouse fixtures of one
# scope are ordered by registration, which pytest builds from `dir()`, i.e.
# ALPHABETICALLY: as a fixture named `pristine_process_env` this ran LAST of
# the four here (measured with `--setup-show`), after `clear_settings_cache`
# and both `_offline_*` fixtures. Nothing breaks today because none of them
# touch `os.environ`, but the guarantee would have been the reverse of the one
# written above, and the next env-touching fixture whose name sorts earlier
# would have inherited the previous test's leak in silence. `tryfirst` on
# `pytest_runtest_setup` runs before `item.setup()`, so it precedes every
# fixture regardless of name and scope, including module- and class-scoped
# ones set up during a test's setup phase.
# Rich honours FORCE_COLOR even on a captured, non-tty stdout, and the wizard
# tests assert on plain captured text: with it set, "port 8010 is already in
# use" arrives as "port \x1b[1;36m8010\x1b[0m is already in use" and nine
# setup tests fail. Claude Code's shell exports FORCE_COLOR=3 (2026-09-07), so
# drop it before the snapshot pins the environment for every test.
os.environ.pop("FORCE_COLOR", None)
_PRISTINE_ENV = dict(os.environ)

# pytest rewrites PYTEST_CURRENT_TEST per phase and pops it UNGUARDED at
# teardown, so deleting it here would be a KeyError waiting on a hook-ordering
# change. It is absent from the snapshot only because the snapshot predates
# the first test.
_PYTEST_OWNED_ENV = frozenset({"PYTEST_CURRENT_TEST"})


def _restore_pristine_env() -> None:
    """Reset ``os.environ`` to the snapshot taken at conftest import.

    Applies the key-level difference rather than `clear()` + `update()`: the
    common case is no difference at all, and a blanket rewrite would reissue
    `unsetenv`/`putenv` for every key of every test while briefly unsetting
    PYTEST_CURRENT_TEST.
    """
    for key in [
        key
        for key in os.environ
        if key not in _PRISTINE_ENV and key not in _PYTEST_OWNED_ENV
    ]:
        del os.environ[key]
    for key, value in _PRISTINE_ENV.items():
        if os.environ.get(key) != value:
            os.environ[key] = value


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Layer 3: start every test from the pre-collection environment.

    Layer 3b, same idea one level up: drop the env-load flag and any runtime
    shape pins a previous test registered. Those live in module state that
    outlives a test, and a pin re-applied into a later test's environment is
    exactly the cross-test leak layer 3 exists to prevent (measured: a slim
    launcher test's API_HOST/PORT pins reappearing inside a fat-CLI test).
    """
    _restore_pristine_env()
    _reset_env_loading_state()
    # API lifespan shutdown closes turn admission process-wide. Each test
    # models a fresh runtime, often constructing apps without entering lifespan.
    # Reset admission only; never hide leaked live tasks by clearing the registry.
    from nymeria.core.turn_runner import open_turn_runner

    open_turn_runner()


@pytest.fixture(autouse=True, scope="session")
def _isolated_user_alias_store(tmp_path_factory: pytest.TempPathFactory):
    """Suite hermeticity for the #133 user-alias store.

    The dispatch seam reads the singleton repo on every unknown leading
    token, so without this an unfixtured `CommandService().execute()` test
    opens the checkout's REAL `data/accounts.db` and an operator's own alias
    row (user ids like "alice" are common to both) could change unrelated
    test outcomes. Session-scoped: one empty throwaway table; tests that
    write aliases use their own function-scoped fixture on top.
    """
    from nymeria.core import user_aliases as _ua

    _ua._repo = _ua.UserAliasesRepo(
        tmp_path_factory.mktemp("user-aliases") / "accounts.db"
    )
    yield
    _ua.reset_user_aliases_repo_for_tests()


@dataclass
class ApiTestSettings:
    data_dir: Path
    nymeria_api_key: str | None = "legacy-secret"
    database_backend: str = "sqlite"
    postgres_uri: str | None = None
    redis_enabled: bool = False
    redis_url: str | None = None
    fcm_enabled: bool = False
    fcm_credentials_json: str | None = None
    context_management: str = "none"
    sliding_window_cycles: int = 20
    active_threads_window_minutes: int = 60
    global_memory_char_limit: int = 22_000
    thread_memory_char_limit: int = 42_000
    team_memory_char_limit: int = 32_000
    todo_auto_archive_days: int = 7
    twitch_chatlog_retention_days: int = 14
    scheduler_missed_work_policy: str = "run"
    scheduler_active_execution_stale_minutes: int = 1440
    default_executor_max_workers: int = 32
    max_concurrent_interactive: int = 0
    interactive_admission_wait_seconds: float = 0.0
    hooks_run_command_enabled: bool = False
    nymeria_debug: bool = False
    api_docs_enabled: bool = False
    whatsapp_access_token: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_base_url: str = "https://graph.facebook.com/v19.0"
    whatsapp_webhook_verify_token: str | None = None
    whatsapp_app_secret: str | None = None
    whatsapp_show_tool_events: bool = False
    teams_bot_app_id: str | None = None
    teams_bot_app_password: str | None = None
    teams_bot_tenant_id: str | None = None
    teams_bot_respond_mode: str = "mention"
    teams_bot_validate_auth: bool = False
    teams_bot_show_tool_events: bool = False
    teams_bot_token_url: str = "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token"
    teams_bot_openid_config_url: str = "https://login.botframework.com/v1/.well-known/openidconfiguration"
    cors_origins_list: list[str] | None = None

    def __post_init__(self) -> None:
        if self.cors_origins_list is None:
            self.cors_origins_list = [
                "http://localhost:1420",
                "tauri://localhost",
                "http://tauri.localhost",
                "https://tauri.localhost",
                "http://localhost:8000",
            ]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "nymeria.db"


class ApiTestClientBuilder:
    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self._monkeypatch = monkeypatch

    def settings(self, data_dir: Path, **overrides: Any) -> ApiTestSettings:
        return ApiTestSettings(data_dir=data_dir, **overrides)

    def create_checkpoint_table(self, settings: ApiTestSettings) -> None:
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("CREATE TABLE checkpoints (thread_id TEXT)")
            conn.commit()

    def client(self, agent: Any, settings: ApiTestSettings) -> TestClient:
        self._monkeypatch.setattr(api_module, "get_settings", lambda: settings)
        return TestClient(api_module.create_api_app(agent))

    def authenticated_client(
        self,
        agent: Any,
        settings: ApiTestSettings,
        *,
        user_id: str = "owner",
        email: str | None = None,
        display_name: str | None = None,
        role: str = "user",
    ) -> tuple[TestClient, str]:
        client = self.client(agent, settings)
        agent.accounts_repo.create_user(
            user_id,
            email or f"{user_id}@example.com",
            display_name or user_id.title(),
            role=role,
        )
        return client, agent.accounts_repo.issue_token(user_id)

    @staticmethod
    def auth(token: str, **headers: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", **headers}


@pytest.fixture(autouse=True)
def _offline_tool_search_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the shared tool-search catalog offline during the suite.

    ``get_tool_search_index()`` builds a process singleton from
    ``settings.embedding_api_key``. Historically a developer shell or a stray
    ``.env.docker`` on the path populated that key, so the first semantic
    tool search made a live OpenAI embeddings call (the dotenv half of that
    leak is now closed by the module-level env-file neutralization above; a
    shell-exported key still applies). Without a client timeout that hung for
    the SDK default and tripped pytest-timeout; even with the new bounded
    timeout, unit tests should never reach the network.

    Pre-seed the singleton with a keyless index so the real
    ``is_semantic_available`` logic returns False and search degrades to the
    in-process lexical ranking instantly. Tests that construct their own
    ``ToolSearchIndex`` are unaffected; a test that wants semantic mode can
    re-patch the singleton with a fake embedder.
    """
    from nymeria.core import tool_search_index as tsi

    monkeypatch.setattr(
        tsi, "_DEFAULT_INDEX", tsi.ToolSearchIndex(embedding_api_key=None)
    )


@pytest.fixture(autouse=True)
def _offline_environment_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep `nymeria init` runs from probing the real host.

    Every init run (`setup_main`/`run_init`) caches a detection report on the
    wizard state: loopback socket probes, /proc/meminfo, docker/systemd
    markers, and in interactive mode real `docker info` subprocesses. Stubbed
    suite-wide so no test depends on this machine's docker/systemd/port state
    (a `--hosting docker` test must not fail on a host without docker).
    Gating tests re-patch `runner.detect_environment` with crafted reports;
    detection unit tests call `nymeria.setup.environment` directly, which this
    does not touch. The start command's image probe (#314) is stubbed at its
    finalize seam for the same reason: this host's real `nymeria-full:local`
    (or `nymeria-single:local`) image must not decide a test's `--build`.
    """
    from nymeria.onboarding import HostingOption
    from nymeria.setup import finalize as finalize_module
    from nymeria.setup import runner as runner_module
    from nymeria.setup.environment import EnvironmentReport

    monkeypatch.setattr(finalize_module, "_full_image_has_local_rag", lambda: None)
    monkeypatch.setattr(finalize_module, "_single_image_has_bots", lambda: None)

    monkeypatch.setattr(
        runner_module,
        "detect_environment",
        lambda **_kw: EnvironmentReport(
            os_label="Linux test",
            is_windows=False,
            docker_available=True,
            recommended_hosting=HostingOption.LOCAL,
        ),
    )


@pytest.fixture(autouse=True)
def _offline_service_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep this host's installed service units out of every test.

    `service_install.installed_artifact_path` looks under the real home for
    the per-user unit (systemd), plist (launchd) or shim. The wizard reads the
    unit back to learn which install it runs (#101 entry 41), and its
    start-now and closing output branch on the answer, so on a developer box
    whose dogfood instance runs as `nymeria.service` a test would see ANOTHER
    install's service and take a different path than on a clean host. Every
    test therefore starts on a host with no unit installed; tests that need
    one patch the function with a path to a unit they wrote (as before), and
    the function's own tests call the real one, imported at module scope.
    It covers the server browser's rig units too (`_browser_service_for`
    reads the same function), so a future rig test that writes a real unit
    under a fake home sees "not installed" unless it patches this back.
    """
    from nymeria import service_install as service_install_module

    monkeypatch.setattr(
        service_install_module, "installed_artifact_path", lambda *_a, **_k: None
    )


@pytest.fixture(autouse=True)
def _hermetic_custom_tool_retirements(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Point the custom-tool retirement record (#391) at a per-test SQLite file.

    The process singleton opens `<data_dir>/accounts.db`, and under the suite
    `get_settings().data_dir` is the checkout's own `Nymeria/data/`, so an
    unpatched REST delete or `tool_create` publish in a router or tool test
    wrote a real retirement row into the developer's database (it happened
    once, on the day the record shipped). Every test now resolves to its own
    file, lazily: nothing is created unless the test touches the record (an
    eager per-test SQLite file measured 11 ms each, two minutes over the
    suite). Tests that assert on the record patch the getter or read the
    module global.
    """
    from nymeria.core import custom_tool_retirements as retirements_module

    monkeypatch.setattr(retirements_module, "_repo", None)
    monkeypatch.setattr(
        retirements_module, "_default_db_path", lambda: tmp_path / "retirements.db",
    )


@pytest.fixture(autouse=True)
def _hermetic_chat_bindings_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Point the agent-less chat-bindings repo at a per-test SQLite file.

    ``chat_bindings.get_chat_bindings_repo`` builds a singleton over
    ``<data_dir>/accounts.db`` whenever no agent is live, and under the suite
    that is the checkout's own database: any notification test that reaches
    the Telegram route check would otherwise create tables in, and read
    bindings from, the developer's real accounts. Lazy, like the retirement
    pin above: nothing is created unless a test touches the repo.
    """
    from nymeria.core import chat_bindings as chat_bindings_module

    monkeypatch.setattr(chat_bindings_module, "_shared_repo", None)
    monkeypatch.setattr(
        chat_bindings_module, "_default_db_path", lambda: tmp_path / "accounts.db",
    )


@pytest.fixture(autouse=True)
def _hermetic_disk_thread_stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the agent-less notification stores off the checkout's data dir.

    ``notification_dispatch.disk_thread_stores`` opens the thread-config,
    thread-metadata, accounts and profile stores under ``settings.data_dir``
    whenever the ``notify`` tool runs with no agent, and under the suite
    that is the checkout's own ``Nymeria/data/`` unless a test fakes
    settings: an agent-less notify test would create tables in the
    developer's real ``accounts.db``. A test that passes its own data dir
    keeps it; only the checkout's is redirected (sibling-placed and lazy,
    like the pins above). The per-data-dir cache starts empty for every
    test.
    """
    from nymeria.core import notification_dispatch

    checkout_data = (Path(__file__).resolve().parent.parent / "data").resolve()
    redirected = tmp_path.parent / f"{tmp_path.name}-disk-thread-stores"

    def data_dir(settings) -> Path:
        chosen = Path(settings.data_dir)
        return redirected if chosen.resolve() == checkout_data else chosen

    monkeypatch.setattr(notification_dispatch, "_disk_thread_stores", {})
    monkeypatch.setattr(notification_dispatch, "_stores_data_dir", data_dir)


@pytest.fixture(autouse=True)
def _offline_server_browser_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the server-browser launcher off the network and off this host's rig.

    `nymeria init` provisions a headless Chrome by default, and the wizard hook
    runs for every finalize: unstubbed, a generic wizard test read Google's
    Chrome for Testing feed and downloaded a real ~150 MB browser into its
    tmp_path (the suite once did exactly that, silently, for minutes). Both HTTP
    primitives raise here, so `install`/`provision` take their documented
    failure path in milliseconds and the wizard finishes as it would on an
    offline host. Launcher tests pass their own `fetch=`/`download=` fakes and
    are unaffected; a test that forgets one now fails with this message instead
    of reaching the internet.

    The env key goes too: a dogfood box exports `SERVER_BROWSER_HOME`, and the
    CLI-shaped resolver reads the process env first, so without this a test
    would resolve (and could re-bake) the developer's own live rig.
    """
    import urllib.error

    from nymeria import server_browser as sb

    def _offline(url, *_args, **_kwargs):
        raise urllib.error.URLError(
            f"the test suite is offline; the launcher tried to fetch {url}. Pass "
            "fetch=/download= fakes, or stub sb.install / sb.provision."
        )

    monkeypatch.setattr(sb, "_fetch_bytes", _offline)
    monkeypatch.setattr(sb, "_download_file", _offline)
    monkeypatch.delenv(sb.HOME_ENV_KEY, raising=False)


@pytest.fixture(autouse=True)
def _offline_cliproxy_management(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the wizard's CLIProxy management client off every real proxy.

    The reference host runs a live CLIProxy on `localhost:8318`, the URL most
    wizard tests type, and the proxy bans an IP after 5 bad management
    attempts: an unfaked test with a fake key would lock production (and the
    end-user instances behind the same proxy) out. Finalize itself reads the
    gatekeeper through this client since the #101 entry 2 credential check,
    so the exposure is no longer limited to the login steps. Every call here
    raises `CLIProxyUnreachable`, and the client reports an unresolvable
    `.invalid` base URL, so the data-plane probe the check derives from it
    (with a supplied gatekeeper it skips the management read) cannot reach a
    live proxy either. `_fake_cliproxy_client` (and any test that patches
    the class itself) overrides it.
    """
    from nymeria.cliproxy.management_client import CLIProxyUnreachable
    from nymeria.setup import cliproxy_login

    class _OfflineManagementClient:
        def __init__(self, base_url: str, *_args, **_kwargs) -> None:
            self.configured_url = base_url
            self.base_url = "http://cliproxy-offline.invalid"

        def __getattr__(self, name: str):
            async def _refuse(*_args, **_kwargs):
                raise CLIProxyUnreachable(
                    f"the test suite is offline; {name} tried to reach the proxy "
                    f"at {self.configured_url}. Use _fake_cliproxy_client."
                )

            return _refuse

    monkeypatch.setattr(cliproxy_login, "CLIProxyManagementClient", _OfflineManagementClient)


@pytest.fixture(autouse=True)
def clear_settings_cache():
    """Reset the cached ``get_settings()`` between tests, suite-wide.

    Previously duplicated as a byte-identical per-file autouse fixture in ~34
    test modules (optimization slice 34 F1). ``get_settings`` is a side-effect
    free ``lru_cache``, so clearing it at every test boundary only increases
    isolation. Modules that need to clear additional caches (e.g. a tool's token
    cache) define their own same-named autouse fixture, which overrides this one
    for that module.
    """
    from nymeria.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fresh_embedding_health(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Start every test with no embedding-outage streak, and keep the
    tracker off the checkout.

    ``core/embedding_health.py`` keeps a process-wide failure streak and,
    once one has lasted 15 minutes, alerts the admins and writes a record
    under ``get_settings().data_dir`` (the CHECKOUT under the suite); a
    process's first successful remote embed DELETES that record. Many tests
    fail or fake a remote embedder: unpinned, the first fake success in any
    test removed the checkout's live record, and failures could add up
    across a long worker run into one "outage" with a real notification
    row. So the streak is reset, the record lives in the test's own temp
    dir, and no alert thread is ever started (the module's own tests
    install their inline runner over this).
    """
    from nymeria.core import embedding_health

    embedding_health.reset_for_tests()
    record = tmp_path / embedding_health.STATE_FILENAME
    monkeypatch.setattr(embedding_health, "_state_path", lambda: record)
    monkeypatch.setattr(embedding_health, "_spawn", lambda work: None)


@pytest.fixture(autouse=True)
def _fresh_activity_compaction_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with zeroed activity-log compaction counters.

    ``core/activity_log.py`` compacts a user's log every
    ``COMPACTION_APPEND_INTERVAL`` appends, counted in a module-global dict
    that otherwise survives from test to test. Under xdist the earlier tests
    on a worker pushed a shared id (``owner``, ``default``) toward the
    interval, so compaction fired inside whichever test made the crossing
    append; one that had patched ``get_settings`` with a partial fake then
    died on ``activity_retention_hours`` (the 2026-10-12 flake in
    ``test_trigger_action_success_resets_health``, order-dependent, never
    reproducible alone). A test that wants compaction makes its own appends.
    """
    from nymeria.core import activity_log

    monkeypatch.setattr(activity_log, "_append_counters", {})


@pytest.fixture(autouse=True)
def _hermetic_credential_requests(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give every test its own credential-request registry, memory and disk.

    The registry (``core/auth_prompt_coordinator.py``) mirrors each open
    request to ``get_settings().data_dir / "credential_requests"``, which
    under the suite is the checkout's own ``Nymeria/data/`` unless a test
    fakes settings, and its in-memory half is a process singleton that would
    otherwise carry one test's open requests (and their request codes) into
    the next. Lazy and sibling-placed like the activity-log pin: the store
    only mkdirs on its first write, beside ``tmp_path`` rather than inside
    it. A test that simulates a restart drops the singleton itself and keeps
    this directory.
    """
    from nymeria.core import auth_prompt_coordinator

    store_root = tmp_path.parent / f"{tmp_path.name}-credential-requests"
    monkeypatch.setattr(auth_prompt_coordinator._STORE, "dir", lambda: store_root)
    # A request that closes with a result wakes its thread from a daemon
    # thread of its own. Left real, that wake outlives the test that caused
    # it and lands on whatever agent the next test in this worker installed.
    # A test that wants to observe wakes installs its own recorder; the real
    # function is exercised directly (``wake_requesting_thread``).
    from nymeria.core import credential_requests

    monkeypatch.setattr(credential_requests, "_deliver_redrive", lambda prompt, text, status: None)
    monkeypatch.setattr(auth_prompt_coordinator, "_coordinator", None)


@pytest.fixture(autouse=True)
def _hermetic_user_requests(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give every test its own ``@thread`` request store.

    The chat route records a request (``core/user_requests.py``) for every
    user prompt it dispatches to a mentioned thread, under
    ``get_settings().data_dir / "user_requests"``: the checkout's own
    ``Nymeria/data/`` under the suite. Sibling-placed and lazy like the
    credential-request pin above.
    """
    from nymeria.core import user_requests

    store_root = tmp_path.parent / f"{tmp_path.name}-user-requests"
    monkeypatch.setattr(user_requests._STORE, "dir", lambda: store_root)


@pytest.fixture(scope="session", autouse=True)
def _hermetic_activity_log_base(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Session floor under ``_hermetic_activity_log``: never ``None``.

    The per-test pin restores whatever value it found when it is torn down.
    With the module's own ``None`` there, a writer that outlives its test (a
    background thread, a module-scoped teardown) would rebuild the singleton
    from ``get_settings().data_dir``, the checkout. Set once per session, the
    restored value is this throwaway directory instead.
    """
    from nymeria.core import activity_log

    activity_log._activity_log = activity_log.ActivityLog(
        tmp_path_factory.mktemp("activity-base")
    )


@pytest.fixture(autouse=True)
def _hermetic_activity_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the activity-log singleton at a per-test directory (#402, #474).

    ``get_activity_log()`` builds its singleton from ``get_settings().data_dir``,
    which under the suite is the checkout's own ``Nymeria/data/``, and the
    managers under test (custom tools, MCP registry, triggers, skills, teams,
    thread config) log ``external_edit`` rows through that singleton however
    hermetic their own paths are. Measured 2026-10-25: 13 tests in
    ``test_resource_layout.py`` appended 21 rows to the developer's real
    ``data/activity/{default,u1}.jsonl``, and whichever test first built the
    singleton on a worker froze its directory for every later test there
    (a stale tmp dir when that test had faked settings). Eager, unlike the
    retirements pin: the constructor only mkdirs, in a SIBLING of the test's
    ``tmp_path`` (same basetemp, same rotation), so a test that
    creates ``tmp_path / "data"`` itself or asserts ``tmp_path`` is empty
    sees nothing of it. A test that wants a rebuild from its own settings
    still sets the module global to ``None``.
    """
    from nymeria.core import activity_log

    activity_root = tmp_path.parent / f"{tmp_path.name}-activity"
    monkeypatch.setattr(
        activity_log, "_activity_log", activity_log.ActivityLog(activity_root),
    )


@pytest.fixture
def api_client_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ApiTestClientBuilder]:
    api_module._reset_auth_failure_rate_limiter_for_tests()
    yield ApiTestClientBuilder(monkeypatch)
    api_module._reset_auth_failure_rate_limiter_for_tests()
