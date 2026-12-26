"""Nymeria settings management using Pydantic.

Every env var here is documented for users in ``docs/configuration.md``
(field descriptions below are the short form; the doc carries the rationale).
Keep the two in sync when adding or changing a setting.
"""

import logging
import os
import sys
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic_settings.sources import EnvSettingsSource

from .._env_overrides import FIELD_ENV_OVERRIDES
from .._runtime_paths import default_user_project_root, is_installed_location
from .secret_keys import SettingKeyClass, classify_setting_key, direct_key_slot
from .llm_providers import (
    get_llm_provider_spec,
    normalize_llm_provider,
    provider_requires_api_key,
    resolve_provider_api_key,
)

if TYPE_CHECKING:
    # vendor_keys imports this module's host predicates lazily; the type only.
    from .vendor_keys import RouteFacts

logger = logging.getLogger(__name__)


_PROJECT_ROOT_MARKERS: Tuple[Tuple[str, ...], ...] = (
    ("run.py", "nymeria/config/soul.md"),
    ("docker-compose.yml", "nymeria/config/settings.py"),
)


def is_google_api_host(base_url: str) -> bool:
    """True when ``base_url`` is one of Google's own API hosts (googleapis.com)."""
    from urllib.parse import urlparse

    target = base_url if "://" in base_url else f"https://{base_url}"
    try:
        host = (urlparse(target).hostname or "").lower()
    except ValueError:
        return False
    return host == "googleapis.com" or host.endswith(".googleapis.com")


def is_openai_api_host(base_url: str) -> bool:
    """True when ``base_url`` is one of OpenAI's own API hosts (openai.com)."""
    from urllib.parse import urlparse

    target = base_url if "://" in base_url else f"https://{base_url}"
    try:
        host = (urlparse(target).hostname or "").lower()
    except ValueError:
        return False
    return host == "openai.com" or host.endswith(".openai.com")


def _find_project_root(start: Path) -> Optional[Path]:
    """Find a Nymeria backend root by walking up from ``start``."""
    current = start.resolve()
    if current.is_file():
        current = current.parent

    for candidate in (current, *current.parents):
        for markers in _PROJECT_ROOT_MARKERS:
            if all((candidate / marker).exists() for marker in markers):
                return candidate
    return None


def _get_project_root() -> Path:
    """Get project root, supporting PyInstaller frozen builds.

    Resolution order:
    1. NYMERIA_PROJECT_ROOT env var (set by Tauri launcher/package entrypoints)
    2. PyInstaller frozen exe: ~/.nymeria user runtime root
    3. Marker discovery above this module, then the current working directory
    4. Compatibility fallback: three levels up from this file
    """
    env_root = os.environ.get("NYMERIA_PROJECT_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return default_user_project_root()

    module_path = Path(__file__).resolve()

    # Installed wheel: the shipped top-level run.py makes the source-checkout
    # markers match inside site-packages, so skip marker discovery and use the
    # writable per-user root. Mirrors _runtime_paths.configure_project_root,
    # which normally sets NYMERIA_PROJECT_ROOT before this runs; this keeps a
    # direct settings import (bypassing that call) from stranding data in
    # site-packages.
    if is_installed_location(module_path):
        return default_user_project_root()

    discovered_root = _find_project_root(module_path.parent)
    if discovered_root:
        return discovered_root

    cwd_root = _find_project_root(Path.cwd())
    if cwd_root:
        return cwd_root

    return module_path.parent.parent.parent


PROJECT_ROOT = _get_project_root()
PACKAGE_ROOT = Path(__file__).resolve().parent.parent
ENV_FILENAMES = (".env", "config.env", ".env.docker")
DEFAULT_CORS_ORIGINS = (
    "http://localhost:1420,"
    "tauri://localhost,"
    "http://tauri.localhost,"
    "https://tauri.localhost,"
    "http://localhost:8000"
)
DEFAULT_USER_TIMEZONE = "UTC"
MAX_LLM_OUTPUT_TOKENS = 1_000_000
# The keyed web search backends, env var -> Settings attribute. One list for the
# startup warning (Settings.has_web_search_backend) and the wizard's capability
# summary (setup/finalize.py), so the two cannot disagree again (#101 entry 12).
# web_search_ddgs is absent on purpose: it needs no key.
_WEB_SEARCH_BACKEND_SETTINGS: Mapping[str, str] = {
    "PERPLEXITY_API_KEY": "perplexity_api_key",
    "TAVILY_API_KEY": "tavily_api_key",
    "EXA_API_KEY": "exa_api_key",
    "FIRECRAWL_API_KEY": "firecrawl_api_key",
    "BRAVE_API_KEY": "brave_api_key",
    "SEARXNG_BASE_URL": "searxng_base_url",
}
WEB_SEARCH_BACKEND_ENV_VARS: Tuple[str, ...] = tuple(_WEB_SEARCH_BACKEND_SETTINGS)
ReasoningEffort = Literal["off", "low", "medium", "high", "xhigh", "max"]
ThinkingDisplay = Literal["summarized", "updates"]


SETTINGS_FILE_ENV = "NYMERIA_SETTINGS_FILE"
# Keys the container shapes pin in their compose `environment:` block, which the
# runtime settings file may never override and a settings write refuses while
# one is configured. Four of them are writable through PATCH /settings, and a
# value saved to a DURABLE file would outlive every recreate: one
# `/settings set nymeria_data_dir ...` would point api and worker at an empty
# data dir (every token invalid) with no recreate to clear it (#254 review).
# The rest are listed so a hand edit of the file cannot move them either.
CONTAINER_PINNED_KEYS: frozenset[str] = frozenset({
    "API_HOST",
    "API_PORT",
    "DATABASE_BACKEND",
    "NYMERIA_API_URL",
    "NYMERIA_DATA_DIR",
    "NYMERIA_PROJECT_ROOT",
    # Derived from the same expression as the API port mapping (#101 entry
    # 19); a durable copy would outlive a later port change.
    "NYMERIA_PUBLISHED_API_PORT",
    "NYMERIA_SETTINGS_FILE",
    "NYMERIA_WORKSPACE_DIR",
    "POSTGRES_URI",
    "REDIS_ENABLED",
    "REDIS_URL",
})
# The root this process booted with. `_is_process_root` compares against it,
# not the mutable PROJECT_ROOT global, because `doctor --project-root` swaps
# that global to inspect ANOTHER install (#254 review).
_PROCESS_ROOT = PROJECT_ROOT


def runtime_settings_file() -> Optional[Path]:
    """The durable file runtime settings changes go to, when the shape names one.

    Set by the container shapes (``/data/settings.env`` on the data volume).
    Their project root is the image tree ``/app``, so without it a settings
    change made in the app (``PATCH /settings``, ``/model ... global``) was
    written to ``/app/.env`` in the container's writable layer: it applied on
    a restart and vanished on the next ``up -d`` recreate, silently (#254,
    #101 entry 18 of 2026-08-24). Moving the project root to ``/data`` instead
    is wrong for the full stack, where the root also anchors the exec
    sandbox's creation roots and self-modification.

    Read from the PROCESS environment only (compose sets it), never from an env
    file, because it decides which env files are read. A relative value is
    taken against the project root. Loaded LAST (see ``get_env_file_paths``),
    so a value saved at runtime wins over the root env files and over the
    container environment; ``runtime_settings_overrides`` names what it won
    over, for the startup log. Denied to the file tools and to sandboxed
    commands like the other credential stores: provider keys are written here.
    """
    raw = os.environ.get(SETTINGS_FILE_ENV, "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def _is_process_root(root: Path) -> bool:
    try:
        return Path(root).resolve() == _PROCESS_ROOT.resolve()
    except OSError:
        return False


def local_rag_keys(
    embedding_provider: Optional[str],
    rerank_provider: Optional[str],
    rerank_enabled: bool,
) -> List[str]:
    """Env keys whose value makes the runtime load a local sentence-transformers model.

    Each predicate mirrors its consumer, so the startup warning and
    ``nymeria doctor`` fire exactly when the runtime would reach for the
    package: ``EmbeddingClient`` normalizes its provider (strip, lower), while
    ``rag_search_tool`` compares the reranker exactly and only when reranking
    is enabled. Config does not import either (nor setup's install-time twin,
    ``local_rag_install.requires_local_rag``).
    """
    keys: List[str] = []
    if (embedding_provider or "").strip().lower() == "local":
        keys.append("EMBEDDING_PROVIDER")
    if rerank_enabled and rerank_provider == "local":
        keys.append("RAG_RERANK_PROVIDER")
    return keys


def local_rag_keys_without_extra(
    embedding_provider: Optional[str],
    rerank_provider: Optional[str],
    rerank_enabled: bool,
) -> List[str]:
    """``local_rag_keys`` while ``sentence_transformers`` is not importable, else []."""
    keys = local_rag_keys(embedding_provider, rerank_provider, rerank_enabled)
    if not keys:
        return []
    from importlib.util import find_spec

    return [] if find_spec("sentence_transformers") is not None else keys


def describe_missing_local_rag(keys: List[str]) -> str:
    """What stops working when ``keys`` point at a local model the install lacks."""
    losses = []
    if "EMBEDDING_PROVIDER" in keys:
        losses.append("memory, skill, and tool search run without embeddings")
    if "RAG_RERANK_PROVIDER" in keys:
        losses.append("memory search results are not reranked")
    return (
        f"{' and '.join(key + '=local' for key in keys)} needs the local-rag "
        "extra (sentence-transformers), which this install lacks, so "
        f"{' and '.join(losses)}"
    )


def get_env_file_paths(project_root: Path | None = None) -> Tuple[Path, ...]:
    """Return environment files loaded for a runtime project root, in load order.

    The runtime settings file (``runtime_settings_file``) belongs to THIS
    process, so it is appended only for this process's own root: a caller
    inspecting another install (``doctor``, the wizard) never sees it.
    """
    root = project_root or PROJECT_ROOT
    paths = tuple(root / filename for filename in ENV_FILENAMES)
    runtime = runtime_settings_file()
    if runtime is not None and runtime not in paths and _is_process_root(root):
        paths += (runtime,)
    return paths


def get_env_write_path(project_root: Path | None = None) -> Path:
    """Return the dotenv file that should receive runtime settings updates."""
    root = project_root or PROJECT_ROOT

    runtime = runtime_settings_file()
    if runtime is not None and _is_process_root(root):
        return runtime

    # Match load precedence: .env, config.env, then .env.docker. Updating the
    # highest-precedence existing file prevents lower files from being shadowed
    # after restart.
    for path in reversed(get_env_file_paths(root)):
        if path.exists():
            return path

    # Source checkouts conventionally use .env for light local setup. Packaged
    # installs use config.env under the writable runtime root.
    if _find_project_root(root) == root:
        return root / ".env"
    return root / "config.env"


# --- boot-time env-file materialization (#302) -------------------------------
#
# The env files are read into ``os.environ`` ONCE, at boot, by
# ``load_env_files_into_environ`` below, and ``Settings`` carries no
# ``env_file`` of its own. The dotenv source stays in the chain so an explicit
# ``Settings(_env_file=...)`` still works (``doctor.py`` uses it to inspect a
# DIFFERENT project root), but by default it has nothing to read.
#
# Before this, ``env_file`` was baked into ``model_config`` and the dotenv
# source sat UNDER the env source, where it FILLED GAPS rather than being
# shadowed. Any key the process did not hold non-empty was served from the FILE
# on every settings reload: an out-of-band file edit half-applied with no graph
# rebuild and no ``restart_required``, and a key the runtime deliberately popped
# (slim's ``REDIS_URL``) came straight back. The process is authoritative once
# started, so "what is this deployment running" has exactly one answer, and
# applying a file edit is an explicit act (``POST /settings/reload``, or a
# restart).

_env_files_loaded = False
_env_file_loading_suppressed = False
_env_load_lock = threading.RLock()
_runtime_pins: dict[str, Optional[str]] = {}
# The env files the last load read, in order (#101 entry 6: the boot warning
# inspects only what this process actually loaded, never re-reads a root).
_loaded_env_files: Tuple[Path, ...] = ()
# The process environment as it was BEFORE the first env-file load (#434): on
# the container shapes that is the compose environment, i.e. the `.env.docker`
# values. Captured once and never refreshed, because after the first load
# `os.environ` already holds the runtime settings file's values, so any later
# snapshot would compare the file against itself (a reload used to empty the
# override report that way). Values never leave memory; they were already in
# `os.environ` at boot.
_boot_environ: Optional[dict[str, str]] = None
# What the root env files (not the runtime file) set at the last load.
_root_env_values: dict[str, str] = {}
# Keys the runtime settings file applied at the last load.
_runtime_applied_keys: frozenset[str] = frozenset()


def _apply_runtime_settings_file(path: Path) -> frozenset[str]:
    """Merge the runtime settings file into os.environ; return the keys applied.

    ``load_dotenv(override=True)`` semantics, minus ``CONTAINER_PINNED_KEYS``,
    which stay whatever the shape set. What the file overrides is computed
    separately and live (``runtime_settings_shadows``), against the boot
    environment rather than whatever ``os.environ`` held just before this ran.
    """
    from dotenv import dotenv_values

    applied: set[str] = set()
    for key, value in dotenv_values(path).items():
        if value is None or key in CONTAINER_PINNED_KEYS:
            continue
        os.environ[key] = value
        applied.add(key)
    return frozenset(applied)


def env_file_source(key: str, value: str) -> Optional[Path]:
    """The last env file this process loaded that sets ``key`` to ``value``.

    ``None`` when no loaded file does, i.e. the value came from the process
    environment itself (a shell export, a service unit). Lets a client say
    WHERE an ambient credential came from (#101 entry 15a: a lost root export
    had the CLI take another install's token from its `.env.docker`). Reads
    only files the last boot load recorded, never a root on its own.
    """
    from dotenv import dotenv_values

    for path in reversed(_loaded_env_files):
        try:
            if dotenv_values(path).get(key) == value:
                return path
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    return None


def _in_container() -> bool:
    """True inside a Docker or Podman container (their marker files)."""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


DOCKER_API_URL = "http://nymeria-api:8000"


def thin_client_api_url(explicit: Optional[str] = None) -> str:
    """The API a thin client (chat bot, MCP server, ``slash_command``) dials.

    ``explicit`` (a ``--api-url`` flag), else ``NYMERIA_API_URL``, else inside a
    container the full stack's compose service, else this install's own
    loopback API: the ``API_PORT`` the boot load read from the root's config
    (``nymeria init`` writes it; :8000 when unset). The host fallback used to
    be the Docker service name for the bots and :8000 for MCP, so a bot on a
    native install dialed a hostname only a compose network resolves (#101
    entry 11b). Every compose file passes ``--api-url`` or sets the env var,
    so the container branch is a last resort, not the Docker path.
    """

    env = os.environ
    url = (explicit or "").strip() or (env.get("NYMERIA_API_URL") or "").strip()
    if url:
        return url.rstrip("/")
    if _in_container():
        return DOCKER_API_URL
    port = (env.get("API_PORT") or "").strip()
    return f"http://localhost:{port if port.isdigit() else 8000}"


def _port_number(value: Any) -> Optional[int]:
    text = str(value if value is not None else "").strip()
    # isascii: str.isdigit accepts superscripts ("8²") that int() rejects,
    # and fullwidth digits no operator means.
    if text.isascii() and text.isdigit() and 1 <= int(text) <= 65535:
        return int(text)
    return None


def browser_api_port(settings: Any) -> int:
    """The port a browser on this host reaches the API at.

    ``API_PORT`` is where the process LISTENS. Inside both Docker shapes that
    is the container side of the port mapping (pinned 8000), while the browser
    reaches the host side, so every compose file passes the host side as
    ``NYMERIA_PUBLISHED_API_PORT`` (the same expression as its mapping). A
    browser-facing ``localhost`` URL (the OAuth redirect) uses this; a
    self-call inside the process keeps ``api_port`` (#101 entry 19 of
    2026-08-24: the redirect sent consent on an 8020 install to :8000, on the
    reference host a different instance). Duck-typed so settings stand-ins
    without the field keep working.
    """

    published = _port_number(getattr(settings, "nymeria_published_api_port", None))
    if published is not None:
        return published
    return int(getattr(settings, "api_port", None) or 8000)


def _docker_service_host(value: str) -> Optional[str]:
    """The host of a URL value when it looks like a Docker service name, else None.

    Dotless, not ``localhost``, not an IP literal: the names a compose network
    resolves (``postgres``, ``nymeria-api``, ``cli-proxy-api-latest``) and a
    host outside the stack does not. Only the host is returned, never the URL,
    which can carry credentials.
    """
    import ipaddress
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(value.strip())
        host = parts.hostname
    except ValueError:
        return None
    if not parts.scheme or not host or host == "localhost" or "." in host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return None


# --- what the runtime settings file shadows (#434) ----------------------------
#
# On the container shapes a value saved in the app lives in the runtime settings
# file, which loads LAST and wins over the compose environment the wizard's
# `.env.docker` feeds. Neither side can see the other's file, so a stale app
# copy silently beats every later wizard run (an old OPENAI_API_KEY becoming a
# proxy's bearer, a stale proxy LLM_BASE_URL under a direct route). The report
# below is computed LIVE from the file and the boot baseline, so a reload or an
# in-app save never makes it lie, and it carries key NAMES and classes only.

ShadowKind = Literal["override", "blanked", "app_only"]


@dataclass(frozen=True)
class RuntimeSettingsShadow:
    """One key the runtime settings file sets, judged against the boot baseline.

    ``kind``: ``override`` (a DIFFERENT non-empty value was set elsewhere),
    ``blanked`` (an empty line masks a non-empty value set elsewhere) or
    ``app_only`` (nothing else sets it; compose's ``${VAR:-}`` empty string
    counts as nothing, #254 review). Only the first two shadow anything.
    """

    key: str
    key_class: SettingKeyClass
    kind: ShadowKind

    @property
    def shadows(self) -> bool:
        return self.kind != "app_only"

    @property
    def severe(self) -> bool:
        """A credential or a route key is shadowed: the one that can misroute a key."""
        return self.shadows and self.key_class != "setting"

    def label(self) -> str:
        notes: List[str] = [self.key_class] if self.key_class != "setting" else []
        if self.kind == "blanked":
            notes.append("saved empty")
        return f"{self.key} ({', '.join(notes)})" if notes else self.key


def _runtime_settings_values() -> dict[str, str]:
    """The runtime settings file's current key/value pairs; {} when absent or unreadable."""
    runtime = runtime_settings_file()
    if runtime is None:
        return {}
    from dotenv import dotenv_values

    try:
        if not runtime.is_file():
            return {}
        values = dotenv_values(runtime)
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return {key: value for key, value in values.items() if value is not None}


def launch_environment() -> dict[str, str]:
    """A copy of the process environment from BEFORE the first env-file load.

    What the shell (or the service unit, or compose) handed this process,
    without anything the boot load merged in from a root's env files. Setup
    code that hands an environment to ANOTHER install, or judges what the
    user's shell exports, must start here rather than from ``os.environ``,
    which holds the launch root's config (#101 entry 6, #451). Falls back to
    the live environment when nothing has loaded yet (an entry point that
    never went through ``run.py``, or a test).
    """
    with _env_load_lock:
        return dict(_boot_environ if _boot_environ is not None else os.environ)


def runtime_settings_baseline(key: str) -> Optional[str]:
    """The value ``key`` would hold in this process WITHOUT the runtime settings file.

    The boot environment, overlaid by what the root env files set at the last
    load, with the shape's registered pins winning. None means unset. Never
    logged or returned to a caller outside the process.
    """
    with _env_load_lock:
        if key in _runtime_pins:
            return _runtime_pins[key]
        if key in _root_env_values:
            return _root_env_values[key]
        boot = _boot_environ if _boot_environ is not None else os.environ
        return boot.get(key)


def runtime_settings_shadows() -> Tuple[RuntimeSettingsShadow, ...]:
    """Every key the runtime settings file sets, classed and judged, sorted by key.

    Empty when the shape names no runtime file. ``CONTAINER_PINNED_KEYS`` are
    never applied from the file, so they shadow nothing (see
    ``runtime_settings_ignored``); an empty line over an unset key changes
    nothing and is skipped.
    """
    shadows: List[RuntimeSettingsShadow] = []
    for key, value in sorted(_runtime_settings_values().items()):
        if key in CONTAINER_PINNED_KEYS:
            continue
        baseline = runtime_settings_baseline(key)
        if baseline:
            if value == baseline:
                continue
            kind: ShadowKind = "blanked" if value == "" else "override"
        elif value == "":
            continue
        else:
            kind = "app_only"
        shadows.append(RuntimeSettingsShadow(key, classify_setting_key(key), kind))
    return tuple(shadows)


def runtime_settings_overrides() -> Tuple[str, ...]:
    """Keys whose runtime-settings-file value shadows one set elsewhere, sorted.

    Names only, never values (most are secrets or harmless, and the log line
    this feeds must be safe either way). On the container shapes "elsewhere" is
    the compose environment, usually a value from ``.env.docker``, so this is
    the list of ".env.docker edits that will not take effect". Live, so it
    stays right after ``POST /settings/reload`` and an in-app save (#434).
    """
    return tuple(shadow.key for shadow in runtime_settings_shadows() if shadow.shadows)


def runtime_settings_ignored() -> Tuple[str, ...]:
    """Container-pinned keys the runtime settings file names, which never apply."""
    return tuple(
        sorted(key for key in _runtime_settings_values() if key in CONTAINER_PINNED_KEYS)
    )


# What the wizard on the HOST learns about the file (#435). A superset of the
# shadow kinds: `same` is a copy that changes nothing now (equal to the value
# set elsewhere, or an empty line over nothing). The shadow report skips it,
# but the wizard cannot: a copy equal to the OLD `.env.docker` value still
# beats the new one once the stack is recreated.
SettingsFileKind = Literal["override", "blanked", "app_only", "same"]


def _effective_setting(values: Mapping[str, str], key: str) -> str:
    """``key`` as this process sees it with the file applied (the file wins)."""
    return values[key] if key in values else os.environ.get(key, "")


def _slot_shape(
    values: Mapping[str, str],
    slot: str,
    prior_route: Optional[Mapping[str, "RouteFacts"]],
) -> Optional[str]:
    """The shape of the file's ``slot`` value under the route it was saved beside.

    That route is the APP's effective one: the file's ``LLM_PROVIDER`` and
    ``LLM_BASE_URL`` where it sets them, else the route the copy lived under
    without them. Without ``prior_route`` that is this process's own
    environment (true before a recreate). With it (``vendor_keys.RouteFacts``
    per slot, booleans the wizard derived from the OLD `.env.docker`), the
    process's environment is already the NEW route (the wizard's post-start
    check), so the facts stand in for it; a part they do not know makes a
    vendor-shaped value ``unknown`` rather than a guess (#435 review).
    """
    from .vendor_keys import (
        UNKNOWN_ROUTE,
        VENDOR_KEY_SLOTS,
        RouteFacts,
        route_facts,
        shape_under_route,
        shared_slot_shape,
    )

    value = values[slot]
    if prior_route is None:
        return shared_slot_shape(
            slot,
            value,
            provider=_effective_setting(values, "LLM_PROVIDER"),
            base_url=_effective_setting(values, "LLM_BASE_URL"),
        )
    if slot not in VENDOR_KEY_SLOTS:
        return None
    prior = prior_route.get(slot, UNKNOWN_ROUTE)
    in_file = route_facts(
        slot, provider=values.get("LLM_PROVIDER"), base_url=values.get("LLM_BASE_URL")
    )
    facts = RouteFacts(
        in_file.provider if "LLM_PROVIDER" in values else prior.provider,
        in_file.base_url if "LLM_BASE_URL" in values else prior.base_url,
    )
    return shape_under_route(slot, value, feeds_gateway=facts.feeds_gateway)


def runtime_settings_file_report(
    *, prior_route: Optional[Mapping[str, "RouteFacts"]] = None
) -> dict[str, Any]:
    """Names, classes and booleans for every key the runtime settings file sets.

    The in-container half of the wizard's reconfigure check (#435): the
    wizard runs on the host, reads this over ``compose exec`` stdout, and
    never sees a value, so nothing here carries one. ``{"file": bool,
    "keys": [...]}``, one entry per key the file sets (container-pinned keys
    excepted, they never apply), sorted: ``key``, ``class`` (#434's
    classifier), ``kind`` (``SettingsFileKind``, judged against this
    process's baseline exactly like ``runtime_settings_shadows``) and
    ``empty`` (the line is blank). A shared provider slot with a direct twin
    (``config.vendor_keys``) also carries ``shape`` (``vendor``, ``gateway``,
    ``gatekeeper``, ``unknown`` or None) judged under the app's effective
    route (``_slot_shape``; ``prior_route`` as there), and ``direct_set``
    (the direct slot holds a value with the file applied).
    """
    from .vendor_keys import VENDOR_KEY_SLOTS

    runtime = runtime_settings_file()
    if runtime is None:
        return {"file": False, "keys": []}
    values = _runtime_settings_values()
    entries: List[dict[str, Any]] = []
    for key, value in sorted(values.items()):
        if key in CONTAINER_PINNED_KEYS:
            continue
        baseline = runtime_settings_baseline(key)
        if value == (baseline or ""):
            kind: SettingsFileKind = "same"
        elif not baseline:
            kind = "app_only"
        else:
            kind = "blanked" if value == "" else "override"
        entry: dict[str, Any] = {
            "key": key,
            "class": classify_setting_key(key),
            "kind": kind,
            "empty": value == "",
        }
        slot = VENDOR_KEY_SLOTS.get(key)
        if slot is not None:
            entry["shape"] = _slot_shape(values, key, prior_route)
            entry["direct_set"] = bool(_effective_setting(values, slot.direct).strip())
        entries.append(entry)
    return {"file": runtime.is_file(), "keys": entries}


def shadow_labels(shadows: Sequence[RuntimeSettingsShadow]) -> str:
    """``OPENAI_API_KEY (credential), LLM_BASE_URL (route), USER_TIMEZONE``."""
    return ", ".join(shadow.label() for shadow in shadows)


def direct_slot_hints(shadows: Sequence[RuntimeSettingsShadow]) -> List[str]:
    """One data-loss note per shadowed shared key slot that has a direct twin.

    Clearing the app's copy of OPENAI_API_KEY discards it, and that copy may
    be the user's only record of a real OpenAI key (the #431 class).
    """
    hints = []
    for shadow in shadows:
        slot = direct_key_slot(shadow.key)
        if slot and shadow.shadows:
            hints.append(
                f"Clearing {shadow.key} discards the app's copy: if it is a real "
                f"key you still need, save it as {slot} first."
            )
    return hints


SETTINGS_CLEAR_REMEDY = "/settings clear <KEY>"


def describe_runtime_settings_file() -> Optional[str]:
    """One startup log line about the runtime settings file, or None when unset.

    Says where app-made settings changes are saved, and names (never values)
    the keys that file overrides, which is the list of ``.env.docker`` edits
    that will not take effect until the app's copy is cleared or changed.
    """
    runtime = runtime_settings_file()
    if runtime is None:
        return None
    line = f"Settings changed in the app are saved to {runtime} ({SETTINGS_FILE_ENV})."
    overrides = [shadow for shadow in runtime_settings_shadows() if shadow.shadows]
    if overrides:
        line += (
            f" It loads last and overrides {len(overrides)} value(s) set elsewhere "
            f"(for example in .env.docker): {shadow_labels(overrides)}. Change them "
            f"in the app, or run {SETTINGS_CLEAR_REMEDY} to use the other value."
        )
    ignored = runtime_settings_ignored()
    if ignored:
        line += (
            f" Ignored (the container configuration fixes them): "
            f"{', '.join(ignored)}."
        )
    return line


def describe_runtime_settings_warning() -> Optional[str]:
    """A WARNING-level startup line when a credential or route key is shadowed.

    The same names as the INFO line, singled out because these are the keys
    whose stale app copy can send a credential to the wrong place (#434).
    """
    runtime = runtime_settings_file()
    if runtime is None:
        return None
    severe = [shadow for shadow in runtime_settings_shadows() if shadow.severe]
    if not severe:
        return None
    return " ".join(
        [
            f"The app's saved settings ({runtime}) override {len(severe)} "
            "credential or route value(s) set elsewhere (for example in "
            f".env.docker), so those values are not in effect: "
            f"{shadow_labels(severe)}. If that is not intended, an admin can run "
            f"{SETTINGS_CLEAR_REMEDY}.",
            *direct_slot_hints(severe),
        ]
    )


def restore_runtime_settings_baseline(key: str) -> Optional[str]:
    """Put ``os.environ[key]`` back to its value without the runtime file.

    The clear path's process half (the file half is the caller's): returns the
    restored value, None when the key is now unset.
    """
    with _env_load_lock:
        value = runtime_settings_baseline(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
        return value


RemovalStatus = Literal[
    "cleared",
    "relocated",
    "not_saved",
    "pinned_line_removed",
    "unparsable",
    "relocation_refused",
    "malformed",
]


class RuntimeSettingsReadError(OSError):
    """The runtime settings file could not be read or parsed, and so nothing
    was written.

    Raised by ``remove_runtime_settings_keys`` only before it writes, apart
    from a failed WRITE (a plain ``OSError``), so the #434 clear route keeps
    answering a read failure 400 "Nothing was changed" as it did, and only
    when that is true. A failed re-read after the write raises nothing.
    """


def _read_runtime_settings(runtime: Path) -> tuple[List[str], dict[str, str]]:
    """The file's lines and raw values, or ``RuntimeSettingsReadError``."""
    from dotenv import dotenv_values

    try:
        lines = runtime.read_text(encoding="utf-8").splitlines()
        # Raw text (no ${VAR} expansion): a relocated value is re-written, so
        # the next load expands it exactly as it expanded the original line.
        raw = dotenv_values(runtime, interpolate=False)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeSettingsReadError(
            f"cannot read the runtime settings file ({type(exc).__name__})"
        ) from exc
    return lines, {key: value for key, value in raw.items() if value is not None}


def remove_runtime_settings_keys(
    keys: Sequence[str],
    *,
    relocate: Optional[Mapping[str, str]] = None,
    prior_route: Optional[Mapping[str, "RouteFacts"]] = None,
) -> dict[str, RemovalStatus]:
    """Remove every line for each key from the runtime settings file.

    The FILE half of a clear, shared by #434's ``/settings clear`` applier
    (``api/routers/settings.py::clear_server_setting``, which owns the process
    half: restore, rebind, rebuild) and #435's wizard, which runs this in a
    fresh process inside the container over ``compose exec`` so no value
    crosses the boundary. One atomic 0600 replace through the shared writer
    for the whole call, comments and other lines kept.

    ``relocate`` maps a shared slot to its direct twin (``OPENAI_API_KEY`` to
    ``OPENAI_DIRECT_API_KEY``): the slot's value moves to the direct slot IN
    THIS FILE instead of being discarded (the #431 class), in the same
    replace as the drop. Re-checked here, because the file may have changed
    since the wizard's probe: the value must still be vendor-shaped under the
    app's effective route (``_slot_shape``, ``prior_route`` as the report
    takes it) and the direct slot empty with the file applied; otherwise the
    slot is KEPT (``relocation_refused``), never cleared without its
    promised move. A relocated slot need not also be listed in ``keys``.

    Per-key status: ``cleared``; ``relocated``; ``not_saved`` (no line);
    ``pinned_line_removed`` (a ``CONTAINER_PINNED_KEYS`` line, whose value the
    file never moved); ``unparsable`` (the file sets the key on a line the
    writer cannot replace, such as ``export KEY=...``: left alone and never
    claimed removed); ``relocation_refused``; ``malformed`` (not a key name,
    or a relocation pair that is not a known slot and its twin). Raises
    ``RuntimeSettingsReadError`` when the file cannot be read before anything
    is written, and a plain ``OSError`` when the write fails (nothing
    replaced). When the re-read after the write fails, the replace has
    landed: it logs a warning (names only) and returns the statuses computed
    from the first read, unrefined. A shape with no runtime file reports
    every well-formed key ``not_saved``.
    """
    from .env_file import env_line_key, format_env_value, is_env_key_name, write_env_file
    from .vendor_keys import VENDOR_KEY_SLOTS

    moves = dict(relocate or {})
    status: dict[str, RemovalStatus] = {}
    runtime = runtime_settings_file()
    lines: List[str] = []
    values: dict[str, str] = {}
    if runtime is not None and runtime.is_file():
        lines, values = _read_runtime_settings(runtime)
    line_keys = {env_line_key(line) for line in lines}
    produced: List[Tuple[str, str]] = []
    drop: List[str] = []
    for key in dict.fromkeys([*keys, *moves]):
        slot = VENDOR_KEY_SLOTS.get(key)
        if not is_env_key_name(key) or (
            key in moves and (slot is None or slot.direct != moves[key])
        ):
            status[key] = "malformed"
            continue
        if key not in values:
            status[key] = "not_saved"
            continue
        if key not in line_keys:
            status[key] = "unparsable"
            continue
        if key in moves and slot is not None:
            vendor = _slot_shape(values, key, prior_route) == "vendor"
            if not vendor or _effective_setting(values, slot.direct).strip():
                status[key] = "relocation_refused"
                continue
            produced.append((slot.direct, format_env_value(values[key])))
            status[key] = "relocated"
        else:
            status[key] = (
                "pinned_line_removed" if key in CONTAINER_PINNED_KEYS else "cleared"
            )
        drop.append(key)
    if runtime is None or not drop:
        return status
    write_env_file(runtime, produced, merge=True, drop=drop)
    # A second line for the key in a shape the writer cannot drop (beside one
    # it could) still sets it: say so rather than claim it removed.
    try:
        _lines, remaining = _read_runtime_settings(runtime)
    except RuntimeSettingsReadError as exc:
        # The replace above already landed, so raising would tell a caller
        # the clear failed (the #434 route would roll its process value back
        # to the app's copy the file no longer holds). The re-read only
        # refines ``cleared`` into ``unparsable``: report what was computed
        # (#435 Phase A review).
        logger.warning(
            "Rewrote the runtime settings file without %s but could not read "
            "it back to check for a line the writer cannot remove (%s)",
            ", ".join(drop),
            exc,
        )
        return status
    for key in drop:
        if remaining.get(key) is not None:
            status[key] = "unparsable"
    return status


def environ_without_runtime_settings(environ: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``environ`` with the runtime settings file's keys at their baseline.

    For an in-place restart (``/restart api`` re-execs with this process's
    environment): without it the restarted image would BOOT with the file's
    values already in its environment, so its baseline would be the file
    itself and every shadow would vanish from the report, and a later clear
    would restore the very value it removed. The restarted image's own boot
    load applies the file again. A no-op when the shape names no file.
    """
    env = dict(environ)
    if runtime_settings_file() is None:
        return env
    with _env_load_lock:
        keys = set(_runtime_settings_values()) | set(_runtime_applied_keys)
        for key in keys - CONTAINER_PINNED_KEYS:
            value = runtime_settings_baseline(key)
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def register_runtime_pins(pins: Mapping[str, Optional[str]]) -> None:
    """Record env keys the runtime SHAPE owns, which a config file may not set.

    ``run.py`` pins a handful of keys when it launches a shape: slim forces
    SQLite and REMOVES ``REDIS_URL`` so the process cannot reach a cross-process
    bus; the fat CLI does the same for its transport. Those pins used to hold
    only because they were written after the one dotenv load, which was never
    the whole story: the dotenv settings source filled gaps under ``os.environ``
    forever, so any settings reload served ``REDIS_URL`` back from the file
    (#302). Registering them here re-applies them after every load instead.

    A value of ``None`` means "this key must stay ABSENT", which is the only way
    to express a deliberate removal: an empty string is a different statement
    and ``_NonEmptyEnvSource`` treats it as unset anyway.

    Applies only the pins it is HANDED, never the whole accumulated set. One
    process registers one shape, so the distinction is invisible in production,
    but re-applying everything would let a second registration resurrect a
    first's pins, which is the same "wrote process-wide state nobody asked for"
    shape as #299. Re-applying everything belongs after a LOAD, which is the
    only moment a file can have overwritten a pin.
    """
    with _env_load_lock:
        _runtime_pins.update(pins)
        _apply_pins(pins)


def _apply_runtime_pins() -> None:
    _apply_pins(_runtime_pins)


def _apply_pins(pins: Mapping[str, Optional[str]]) -> None:
    for key, value in pins.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def suppress_env_file_loading() -> None:
    """Make the default-root load a permanent no-op, for test hermeticity.

    The test suite must never materialize the checkout's real ``.env`` /
    ``config.env`` / ``.env.docker`` into ``os.environ``: that is backlog #294,
    where an import-time ``load_dotenv(override=True)`` silently ran the whole
    suite against live operator config. ``tests/conftest.py`` calls this at
    import, before the first ``get_settings()``, so no test can pull the
    checkout's files in even by clearing the settings cache.

    Scoped to OTHER installs only: a caller that names a ``project_root``
    somewhere else is taking responsibility for the files it reads (a test
    pointing at ``tmp_path``, ``doctor`` inspecting another install), and is
    still served. Naming THIS checkout's root is not an escape hatch, because
    the caller that would name it is not aware it is doing so:
    ``Settings.project_root`` is a property returning the global, so every
    ``settings.project_root`` argument in the codebase resolves to the default
    chain by another name. There is no un-suppress.

    Every reader of those files has to ask, not only the loader:
    ``env_file_reads_suppressed`` is the question, and the provider-key dotenv
    fallback asks it too.
    """
    global _env_file_loading_suppressed
    with _env_load_lock:
        _env_file_loading_suppressed = True


def env_file_reads_suppressed(project_root: Path | None = None) -> bool:
    """True when ``suppress_env_file_loading`` covers a read of this root's files.

    The loader below is not the only reader: ``llm_providers.resolve_env_value``
    falls back to parsing the env files itself, and until it asked this
    question it read the checkout's real ``.env.docker`` under the suite
    whenever a test's settings object left a provider key unset. The operator's
    live key then stood in for the missing one, and a failing assertion printed
    it. Same scope rule as the loader: the default root and this checkout's
    root are suppressed, a root named elsewhere is still served.
    """
    return _env_file_loading_suppressed and (
        project_root is None or Path(project_root) == PROJECT_ROOT
    )


@dataclass(frozen=True)
class EnvLoadingState:
    """What the last env load recorded, for a caller that may undo that load.

    ``POST /settings/reload`` loads the files and then rolls back on a 400 or
    403; restoring ``os.environ`` alone would leave the REJECTED load's record
    of what the root files and the runtime file set, so the #434 baseline
    would then judge (and a later clear restore) against a value that was
    never applied. The boot environment is not here: it is captured once and
    no load replaces it.
    """

    loaded_env_files: Tuple[Path, ...]
    root_env_values: Mapping[str, str]
    runtime_applied_keys: frozenset[str]


def env_loading_state() -> EnvLoadingState:
    """Snapshot what the last env load recorded (see :class:`EnvLoadingState`)."""
    with _env_load_lock:
        return EnvLoadingState(
            _loaded_env_files, dict(_root_env_values), _runtime_applied_keys
        )


def restore_env_loading_state(state: EnvLoadingState) -> None:
    """Put back a snapshot from :func:`env_loading_state` (a rolled-back load)."""
    global _loaded_env_files, _root_env_values, _runtime_applied_keys
    with _env_load_lock:
        _loaded_env_files = state.loaded_env_files
        _root_env_values = dict(state.root_env_values)
        _runtime_applied_keys = state.runtime_applied_keys


def reset_env_loading_state_for_tests() -> None:
    """Drop the load flag and the registered pins, for test isolation.

    Deliberately does NOT clear the suppression flag: that one is the suite's
    hermeticity guarantee (#294) and must survive every test.
    """
    global _env_files_loaded, _loaded_env_files, _boot_environ, _root_env_values
    global _runtime_applied_keys
    with _env_load_lock:
        _env_files_loaded = False
        _runtime_pins.clear()
        _loaded_env_files = ()
        _boot_environ = None
        _root_env_values = {}
        _runtime_applied_keys = frozenset()


def load_env_files_into_environ(
    project_root: Optional[Path] = None, *, force: bool = False
) -> List[Path]:
    """Merge the deployment's env files into ``os.environ``. Returns what loaded.

    The ONE place env files are read into the process. ``override=True``, so the
    file beats an inherited value, which is what ``run.py`` has always done and
    what makes a restart apply a config-file edit.

    Idempotent by default: the first call wins and later ones are no-ops, so a
    ``get_settings()`` after boot can never undo a runtime pin applied since
    (``run.py`` pops ``REDIS_URL`` for slim AFTER loading the files). ``force``
    is the explicit reload path, and re-applies the registered pins afterwards
    so a file can never reintroduce what a shape removed.

    Every file is guarded individually and a failure is skipped, not raised: a
    non-UTF-8 byte in a password or a Notepad UTF-16 BOM must not stop a process
    from starting on the rest of its configuration.
    """
    global _env_files_loaded, _loaded_env_files, _boot_environ, _root_env_values
    global _runtime_applied_keys
    with _env_load_lock:
        if env_file_reads_suppressed(project_root):
            return []
        if _env_files_loaded and not force:
            return []

        from dotenv import dotenv_values, load_dotenv

        # The baseline the runtime settings file is judged against (#434):
        # captured on the FIRST load only, even when the file does not exist
        # yet (a fresh volume; a later in-app save creates it).
        if _boot_environ is None:
            _boot_environ = dict(os.environ)

        runtime = runtime_settings_file()
        applied: frozenset[str] = frozenset()
        root_values: dict[str, str] = {}
        loaded: List[Path] = []
        for path in get_env_file_paths(project_root):
            try:
                if not path.exists():
                    continue
                if path == runtime:
                    applied = _apply_runtime_settings_file(path)
                else:
                    load_dotenv(path, override=True)
                    for key, value in dotenv_values(path).items():
                        if value is not None and key in os.environ:
                            root_values[key] = os.environ[key]
            except (OSError, UnicodeDecodeError, ValueError):
                logger.warning("Skipping unreadable env file: %s", path, exc_info=True)
                continue
            loaded.append(path)

        _loaded_env_files = tuple(loaded)
        _root_env_values = root_values
        _runtime_applied_keys = applied

        _env_files_loaded = True
        _apply_runtime_pins()
        return loaded


class _NonEmptyEnvSource(EnvSettingsSource):
    """
    Env settings source that treats empty-string values as missing.

    Docker Compose expansions like ``${VAR:-}`` inject empty strings into
    the container environment even when the variable is unset upstream.
    Because pydantic-settings prioritizes env vars over .env files, those
    empty strings shadow real values in the .env file and silently break
    optional integrations (e.g. web search). Treating empty strings as
    missing here lets the dotenv source win the merge.
    """

    def __call__(self):
        return {k: v for k, v in super().__call__().items() if v != ""}


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        # No `env_file` on purpose (#302): the files are materialized into
        # os.environ once at boot by `load_env_files_into_environ`, so a running
        # process never re-reads them behind its own back. `env_file_encoding`
        # still applies to a caller that passes `_env_file=` explicitly.
        env_file_encoding="utf-8",
        extra="ignore",
        # Keep field-name construction working for the aliased S3 fields (env reads
        # still resolve via their AliasChoices; this only re-enables Settings(s3_*=)).
        populate_by_name=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        # `dotenv_settings` stays in the chain but reads nothing unless a caller
        # passes `_env_file=` (doctor, inspecting another project root). The
        # deployment's own files reach Settings through os.environ instead, so
        # they cannot fill gaps under it after boot (#302).
        return (
            init_settings,
            _NonEmptyEnvSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )

    @model_validator(mode="before")
    @classmethod
    def empty_strings_to_none(cls, values):
        """Convert empty string env vars to None for Optional fields."""
        if isinstance(values, dict):
            for key, value in values.items():
                if value == "":
                    values[key] = None
        return values

    @model_validator(mode="after")
    def reject_wildcard_cors_with_credentials(self):
        """Reject wildcard CORS origins because the API allows credentials."""
        if "*" in self.cors_origins_list:
            raise ValueError(
                "CORS_ORIGINS cannot include '*' while credentialed CORS is enabled. "
                "List explicit origins instead."
            )
        return self

    # API Authentication — legacy shared key, retired. Kept as a field so
    # existing `.env.docker` values don't raise validation errors, but the
    # server no longer accepts it; authentication is per-user account
    # tokens only. See docs/agent-systems/accounts.md.
    nymeria_api_key: Optional[str] = Field(
        default=None,
        description="Deprecated — per-user account tokens are authoritative. Safe to delete from .env.",
    )

    # Service token — an admin-role Nymeria account token used by bots, the
    # ticker, the watchdog, and other trusted internal callers. Combined with
    # an ``X-Nymeria-Act-As: <user_id>`` header it lets shared infrastructure
    # make API calls on behalf of each user without holding their raw tokens.
    # Created via ``python run.py users add bot-service --role admin``.
    nymeria_service_token: Optional[str] = Field(
        default=None,
        description="Admin-role service token used by bots/ticker/watchdog for act-as calls",
    )
    nymeria_public_url: Optional[str] = Field(
        default=None,
        description=(
            "Public browser base URL for hosted credential setup links, "
            "for example https://nymeria.example.com"
        ),
    )
    # Raw text, parsed by browser_api_port: a hand-edited typo warns at boot
    # (validate_runtime) rather than failing it.
    nymeria_published_api_port: Optional[str] = Field(
        default=None,
        description=(
            "Host-side port a browser on this machine reaches the API at, when "
            "it differs from API_PORT (a Docker port mapping). Every compose "
            "file sets it; OAuth localhost redirects use it"
        ),
    )
    nymeria_error_report_email: Optional[str] = Field(
        default=None,
        description=(
            "Destination address for the in-app 'report a problem' email, sent "
            "via the Outlook email tool. If unset, the report endpoint returns "
            "503 instead of emailing anyone."
        ),
    )
    harness_report_dir: Optional[str] = Field(
        default=None,
        description=(
            "Existing directory the harness_report tool drops agent-filed "
            "issue reports into (one new markdown file per report), for "
            "operator triage. Unset disables the tool with an honest "
            "refusal; the tool never creates the directory itself."
        ),
    )
    harness_report_instance_label: Optional[str] = Field(
        default=None,
        description=(
            "Deployment label stamped into harness_report files and appended "
            "to every owner alert so multi-instance operators can tell them "
            "apart. harness_report files default to the hostname when unset; "
            "owner alerts carry no label then (a single instance needs none)."
        ),
    )
    server_browser_home: Optional[str] = Field(
        default=None,
        description=(
            "Home directory of this install's server browser (the headless "
            "Chrome for Testing running the Nymeria browser extension beside "
            "the backend; written by nymeria init, which retires it when a "
            "reconfigure finds no rig. nymeria browser configure --home "
            "writes no env key: it records a non-default home in "
            "<root>/data/server-browser-home instead). Its presence tells "
            "the chrome_* tools that the rig's own account HAS a server "
            "browser, so a no-browser refusal points at nymeria browser "
            "status rather than at an extension popup the server browser "
            "does not have; the path itself is informational."
        ),
    )
    harness_report_email: Optional[str] = Field(
        default=None,
        description=(
            "Destination address each filed harness report is additionally "
            "emailed to (file attached), in the background over the owner "
            "account's connected Outlook credential, mirroring the /report "
            "endpoint. Unset disables the email copy; the file leg is "
            "unaffected."
        ),
    )
    account_token_ttl_days: int = Field(
        default=90,
        ge=1,
        description="Lifetime, in days, for newly issued Nymeria account tokens",
    )
    account_server_browser_token_ttl_days: int = Field(
        default=3650,
        ge=1,
        description=(
            "Lifetime, in days, for the token baked into the server browser. "
            "Long on purpose: it is a machine credential with no renewal path "
            "and no human in the loop, so the ordinary account lifetime would "
            "silently break every install's browser tools. Re-running "
            "`nymeria browser configure` revokes and re-mints it at any time."
        ),
    )
    account_max_active_tokens_per_user: int = Field(
        default=10,
        ge=1,
        description="Maximum non-revoked, non-expired account tokens per user",
    )
    account_bootstrap_token_ttl_hours: int = Field(
        default=24,
        ge=1,
        description="Lifetime, in hours, for the first-run bootstrap admin token",
    )
    service_token_warn_days: int = Field(
        default=14,
        ge=0,
        description=(
            "Warn admins when a service-shaped account token (the bot-service "
            "user, or any token whose label contains 'service') is within this "
            "many days of expiry; 0 disables the warning sweep"
        ),
    )
    nymeria_allow_self_edit: bool = Field(
        default=True,
        description="Allow admin-only self_file_write/delete/reload tools to mutate Nymeria source",
    )
    nymeria_allow_unsandboxed_mcp_install: bool = Field(
        default=True,
        description="Allow managed MCP installs that execute downloaded package code without an external sandbox",
    )
    nymeria_enforce_mcp_stdio_allowlist: bool = Field(
        default=True,
        description="Restrict MCP stdio launches to the SAFE_STDIO_COMMANDS allowlist (plus nymeria_mcp_extra_stdio_commands)",
    )
    nymeria_mcp_extra_stdio_commands: str = Field(
        default="",
        description="Comma-separated extra launcher basenames to add to the MCP stdio allowlist (e.g. 'docker,podman')",
    )
    nymeria_confine_file_to_workspace: bool = Field(
        default=False,
        description="Restrict file_write and file_edit write targets to NYMERIA_WORKSPACE_DIR",
    )

    # Data directory override (for Docker volumes)
    nymeria_data_dir: Optional[str] = Field(
        default=None,
        description="Override data directory path (useful for Docker volumes)"
    )

    # User-data snapshot (backup/restore) artifact directory override
    nymeria_snapshots_dir: Optional[str] = Field(
        default=None,
        description=(
            "Override the directory snapshot artifacts are written to "
            "(default: <data_dir>/snapshots)"
        ),
    )

    # Redis Event Bus Configuration
    redis_url: Optional[str] = Field(
        default=None,
        description="Redis connection URL (e.g., redis://localhost:6379)"
    )
    redis_enabled: bool = Field(
        default=False,
        description="Enable Redis event bus for cross-container communication"
    )

    # CORS Configuration (for remote frontends)
    cors_origins: str = Field(
        default=DEFAULT_CORS_ORIGINS,
        description="Comma-separated list of allowed CORS origins"
    )

    # Worker mode flag
    worker_mode: bool = Field(
        default=False,
        description="Run in worker mode (ticker only, no API server)"
    )

    # Messaging Platform Credentials - Telegram
    telegram_bot_token: Optional[str] = Field(
        default=None,
        description="Telegram bot token from @BotFather"
    )
    telegram_default_chat_id: Optional[str] = Field(
        default=None,
        description="Default Telegram chat ID for notifications"
    )
    telegram_bot_username: Optional[str] = Field(
        default=None,
        description="Public username of the Telegram bot (without @). Used to "
                    "build t.me/<bot>?start=... deep links in the desktop wizard. "
                    "Optional — the bot reports it on startup if not set.",
    )
    telegram_reaction_trigger_enabled: bool = Field(
        default=False,
        description="Fire an agent turn when a user adds an emoji reaction in "
                    "a private Telegram chat with the bot (any emoji; each "
                    "reaction costs a full agent turn). Off by default.",
    )

    # Messaging Platform Credentials - Discord
    discord_webhook_url: Optional[str] = Field(
        default=None,
        description="Discord webhook URL for notifications"
    )
    discord_bot_token: Optional[str] = Field(
        default=None,
        description="Discord bot token for two-way communication"
    )
    discord_mode: Literal["gateway", "webhook"] = Field(
        default="gateway",
        description="Discord connection mode: gateway (WebSocket) or webhook"
    )
    discord_respond_mode: Literal["mention", "all"] = Field(
        default="mention",
        description="Guild behavior: mention (only @Nymeria) or all (every message)"
    )
    discord_reaction_trigger_enabled: bool = Field(
        default=False,
        description="Fire an agent turn when a user adds an emoji reaction to "
                    "one of the bot's own Discord messages (any emoji; each "
                    "reaction costs a full agent turn). Off by default.",
    )
    discord_default_account: Optional[str] = Field(
        default=None,
        description="Nymeria account user_id that UNLINKED Discord senders "
                    "resolve to when they message from a guild listed in "
                    "DISCORD_DEFAULT_ACCOUNT_GUILDS (shared-server "
                    "deployments: everyone in the server uses one account "
                    "with no per-user linking). Explicit platform links "
                    "always win; DMs never fall back. Requires the guild "
                    "allowlist to also be set. Point this at a NON-admin "
                    "account: the resolved account's role applies, so an "
                    "admin account would hand admin-gated commands and "
                    "approval prompts to every guild member.",
    )
    discord_default_account_guilds: Optional[str] = Field(
        default=None,
        description="Comma-separated Discord guild (server) id allowlist for "
                    "DISCORD_DEFAULT_ACCOUNT. Deliberately explicit with no "
                    "wildcard: Discord applications are public-invitable by "
                    "default, so an unrestricted fallback would grant any "
                    "guild that invites the bot access to the account.",
    )

    # Messaging Platform Credentials - Twitch
    twitch_client_id: Optional[str] = Field(default=None, description="Twitch application Client ID")
    twitch_client_secret: Optional[str] = Field(default=None, description="Twitch application Client Secret")
    twitch_bot_access_token: Optional[str] = Field(default=None, description="Twitch bot user access token")
    twitch_bot_refresh_token: Optional[str] = Field(default=None, description="Twitch bot refresh token")
    twitch_bot_user_id: Optional[str] = Field(default=None, description="Twitch bot numeric user ID")
    twitch_broadcaster_token: Optional[str] = Field(default=None, description="Broadcaster's OAuth token (channel:bot scope)")
    twitch_broadcaster_refresh_token: Optional[str] = Field(default=None, description="Broadcaster's refresh token")
    twitch_channel: Optional[str] = Field(default=None, description="Twitch channel to join")
    twitch_system_prompt: Optional[str] = Field(
        default=None,
        max_length=50000,
        description="Optional initial Twitch thread system prompt. Existing thread config takes precedence.",
    )
    twitch_buffer_size: int = Field(default=500, ge=50, le=5000, description="Chat message ring buffer size")
    twitch_pulse_enabled: bool = Field(default=True, description="Enable periodic chat pulse")
    twitch_pulse_interval: int = Field(default=300, ge=60, le=3600, description="Seconds between pulse checks")
    twitch_pulse_min_messages: int = Field(default=10, ge=1, le=100, description="Minimum new messages before pulse fires")
    twitch_pulse_message_count: int = Field(default=100, ge=10, le=500, description="Messages to include in pulse context")
    twitch_command_context_count: int = Field(default=50, ge=5, le=200, description="Messages to include with !ask context")
    twitch_respond_mode: str = Field(default="command", description="Response mode: command (only !commands)")
    twitch_chatlog_retention_days: int = Field(
        default=14, ge=1, le=365, description="Days of per-chatter Twitch chat log kept by the API"
    )
    twitch_bot_role: Literal["moderator", "chatter"] = Field(
        default="moderator",
        description=(
            "Bot role in the channel: moderator (mod EventSub subscriptions, "
            "!ask for subs/VIPs/mods) or chatter (a plain viewer account in any "
            "channel: chat-only subscriptions, !ask open to everyone)"
        ),
    )
    twitch_operator_logins: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated Twitch logins allowed the control commands "
            "(!stop, !start, !pulse, !clear, !context) without a mod badge, and "
            "staff whispers when those are on; the operator's own account when "
            "the bot sits in someone else's channel"
        ),
    )
    twitch_listen_enabled: bool = Field(
        default=False,
        description=(
            "Transcribe the live broadcast audio (STT_* provider) into the chat "
            "buffer as [STREAM] lines so the agent hears the streamer; needs "
            "nymeriaos[twitch] (streamlink + av)"
        ),
    )
    twitch_listen_window_seconds: int = Field(
        default=12, ge=5, le=30, description="Seconds of stream audio per STT window"
    )
    twitch_listen_diarize: bool = Field(
        default=False,
        description=(
            "Label who is speaking in [STREAM] lines (OpenAI gpt-4o-transcribe-diarize "
            "by default); measured about 10x the STT cost of plain transcription"
        ),
    )
    twitch_listen_stt_model: Optional[str] = Field(
        default=None,
        description=(
            "STT model for the stream listener only (STT_MODEL stays for everything "
            "else); unset with TWITCH_LISTEN_DIARIZE on means the provider's "
            "diarizing default"
        ),
    )
    twitch_listen_speakers: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated Name=/path/clip.wav pairs (up to 4; WAV, 2 to 10 s of "
            "that person alone): voices that match are labelled by name, others "
            "Speaker A, B (needs TWITCH_LISTEN_DIARIZE)"
        ),
    )
    twitch_listen_wake_words: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated extra words that wake the bot when heard on stream "
            "(the bot's own login and display name always do)"
        ),
    )
    twitch_reaction_check_seconds: int = Field(
        default=75,
        ge=0,
        le=600,
        description=(
            "Seconds after a chat send before the bot re-reads chat and stream "
            "for the reaction to its message; 0 disables"
        ),
    )
    twitch_nymeria_user_id: Optional[str] = Field(
        default=None,
        description=(
            "Nymeria account the Twitch bot relays as (thread, credential vault, "
            "memories, chat log); default: the owner account"
        ),
    )
    twitch_thread_id: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Thread the Twitch bot drives; default twitch_<channel>. Set it to keep one "
            "thread while the bot moves between channels"
        ),
    )
    twitch_chat_commands: bool = Field(
        default=True,
        description=(
            "Serve the ! chat commands and the @mention ask; off makes the bot a silent "
            "reader that acts only through the pulse, the reaction check, and the wake"
        ),
    )
    twitch_whispers_enabled: bool = Field(
        default=False,
        description=(
            "Take prompts from Twitch whispers to the bot account, only from the "
            "watched channel's broadcaster, its current moderators, and "
            "TWITCH_OPERATOR_LOGINS. Needs user:manage:whispers on the bot token "
            "and, to confirm moderators, moderation:read on the broadcaster token"
        ),
    )
    # YouTube half of the Twitch bot (multistreamers): the bot reads the live
    # YouTube chat through the API with the relay account's google_youtube
    # vault grants (no Google credentials in the bot itself).
    youtube_chat_enabled: bool = Field(
        default=False,
        description=(
            "Twitch bot: also read the streamer's live YouTube chat into every prompt "
            "as a separate section (needs the google_youtube vault grant, plus "
            "google_youtube_readonly or google_youtube_creator from the streamer "
            "for auto-detection)"
        ),
    )
    youtube_chat_poll_seconds: int = Field(
        default=30,
        ge=10,
        le=300,
        description=(
            "Twitch bot: seconds between YouTube live chat reads while attached "
            "(each read is 1 to 5 units of the 10,000/day YouTube API quota)"
        ),
    )

    # Security log bot (run.py security-bot; docs/chat-apps/security-bot.md)
    security_bot_nymeria_user_id: Optional[str] = Field(
        default=None, description="Security bot: Nymeria user it relays as (default 'default')"
    )
    security_bot_thread_id: str = Field(
        default="security-triage", max_length=200, description="Security bot: triage thread id"
    )
    security_bot_analyst_tool: str = Field(
        default="SecurityAnalyst",
        max_length=64,
        description=(
            "Security bot: callable analyst tool, the triage thread's only escalation in the pulse's "
            "action menu (empty: no analyst, the menu offers notify instead)"
        ),
    )
    security_bot_pulse_interval: int = Field(
        default=60, ge=15, le=3600, description="Security bot: seconds between pulses while events are pending"
    )
    security_bot_alert_cooldown_seconds: int = Field(
        default=30, ge=0, le=3600, description="Security bot: minimum seconds between immediate high-priority turns"
    )
    security_bot_max_lines: int = Field(
        default=500,
        ge=20,
        le=1000,
        description="Security bot: rendered lines per batch (repeats and routine NAS operations in one folder share a line)",
    )
    security_bot_max_events: int = Field(
        default=10000,
        ge=100,
        le=20000,
        description="Security bot: events per batch, however few lines they render to (at most the 20,000-event backlog cap)",
    )
    security_bot_syslog_tcp_port: int = Field(
        default=5514, ge=0, le=65535, description="Security bot: syslog TCP listen port (0 disables)"
    )
    security_bot_syslog_udp_port: int = Field(
        default=0, ge=0, le=65535, description="Security bot: syslog UDP port (0, the default, disables)"
    )
    security_bot_syslog_allowed_senders: Optional[str] = Field(
        default=None,
        description="Security bot: comma-separated sender addresses or CIDRs (empty allows any)",
    )
    security_bot_graph_sources: str = Field(
        default="entra_signins,entra_audits,defender_alerts",
        description=(
            "Security bot: Microsoft Graph sources polled through the API (comma list of "
            "entra_signins, entra_audits, defender_alerts, risk_detections; empty disables "
            "Graph and the device inventory)"
        ),
    )
    security_bot_graph_poll_seconds: int = Field(
        default=120, ge=60, le=3600, description="Security bot: seconds between Graph polls"
    )
    security_bot_device_refresh_minutes: int = Field(
        default=60, ge=5, le=1440, description="Security bot: minutes between Intune inventory refreshes"
    )
    security_bot_timezone: Optional[str] = Field(
        default=None,
        description="Security bot: IANA zone for business hours and BSD syslog stamps (default TZ, else UTC)",
    )
    security_bot_business_hours: str = Field(
        default="mon-fri 07:00-19:00",
        description="Security bot: business hours ('mon-fri 07:00-19:00'); outside them events get {off-hours}",
    )
    security_bot_allowlist_accounts: Optional[str] = Field(
        default=None,
        description="Security bot: comma-separated service accounts tagged {allowlisted} and kept out of baselines",
    )
    security_bot_home_countries: Optional[str] = Field(
        default=None,
        description="Security bot: comma-separated ISO country codes; a non-interactive sign-in from elsewhere is kept",
    )
    security_bot_learning_days: int = Field(
        default=7, ge=0, le=90, description="Security bot: days of baseline learning before first-seen tags appear"
    )
    security_bot_burst_destructive_count: int = Field(
        default=50,
        ge=0,
        le=10000,
        description="Security bot: delete/rename/move operations by one account in 5 minutes that raise a burst (0 disables)",
    )
    security_bot_burst_failed_login_count: int = Field(
        default=5,
        ge=0,
        le=1000,
        description="Security bot: failed sign-ins by one account in 10 minutes that raise a burst (0 disables)",
    )
    security_bot_silence_minutes: int = Field(
        default=120,
        ge=10,
        le=10080,
        description="Security bot: business-hours syslog silence before the owner is alerted",
    )
    security_bot_retention_days: int = Field(
        default=90, ge=7, le=3650, description="Security bot: days of spooled events kept for search"
    )

    # Messaging Platform Credentials - Slack
    slack_webhook_url: Optional[str] = Field(
        default=None,
        description="Slack webhook URL for notifications"
    )
    slack_bot_token: Optional[str] = Field(
        default=None,
        description="Slack bot token for two-way communication"
    )
    slack_app_token: Optional[str] = Field(
        default=None,
        description="Slack app-level token for Socket Mode (xapp-...)",
    )
    slack_respond_mode: Literal["mention", "all"] = Field(
        default="mention",
        description="Slack channel behavior: mention (default) or all",
    )
    slack_show_tool_events: bool = Field(
        default=False,
        description="Show Slack tool-call/tool-result messages during streaming",
    )

    teams_bot_app_id: Optional[str] = Field(
        default=None,
        description="Microsoft Teams bot App ID for Bot Framework replies",
    )
    teams_bot_app_password: Optional[str] = Field(
        default=None,
        description="Microsoft Teams bot client secret for Bot Framework replies",
    )
    teams_bot_tenant_id: Optional[str] = Field(
        default=None,
        description="Microsoft Teams bot tenant ID used during Azure app setup",
    )
    teams_bot_respond_mode: Literal["mention", "all"] = Field(
        default="mention",
        description="Microsoft Teams group/channel behavior: mention (default) or all",
    )
    teams_bot_validate_auth: bool = Field(
        default=True,
        description=(
            "Deprecated compatibility setting; Bot Framework JWT validation is always "
            "enforced on incoming Microsoft Teams webhooks"
        ),
    )
    teams_bot_show_tool_events: bool = Field(
        default=False,
        description="Show compact tool-call/tool-result messages during Microsoft Teams streaming",
    )
    teams_bot_token_url: str = Field(
        default="https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token",
        description="Bot Framework OAuth token URL for Microsoft Teams replies",
    )
    teams_bot_openid_config_url: str = Field(
        default="https://login.botframework.com/v1/.well-known/openidconfiguration",
        description="Bot Framework OpenID metadata URL for incoming Teams webhook JWT validation",
    )

    # Microsoft Teams notifications (uses Outlook OAuth token + Graph API)
    teams_team_id: Optional[str] = Field(
        default=None,
        description="Microsoft Teams team ID for notifications"
    )
    teams_channel_id: Optional[str] = Field(
        default=None,
        description="Microsoft Teams channel ID for notifications"
    )
    teams_account_id: Optional[str] = Field(
        default=None,
        description="Outlook account ID to use for Teams (must have ChannelMessage.Send scope)"
    )
    microsoft_graph_access_token: Optional[str] = Field(
        default=None,
        description="Microsoft Graph OAuth access token fallback for native productivity tools",
    )
    microsoft_graph_base_url: str = Field(
        default="https://graph.microsoft.com/v1.0",
        description="Microsoft Graph API base URL",
    )
    outlook_default_account_id: Optional[str] = Field(
        default=None,
        description="Default Outlook account ID for email tools (used when agent doesn't specify one)"
    )

    # LLM Configuration
    llm_provider: str = Field(
        default="anthropic", description="LLM provider"
    )
    llm_model: str = Field(
        default="claude-sonnet-4-6", description="Model identifier"
    )
    llm_background_model: Optional[str] = Field(
        default=None,
        description=(
            "Optional background model: utility work (extraction_prompt, "
            "Outlook attachment reading, thread titles, workflow LLM steps, RAG "
            "blurbs and rerank) and cheap sub-agents (the 'background' model "
            "role). A model ID for the active provider, or provider:model for "
            "any known provider; a cheap cloud model or a local one. Unset "
            "means those features are off or fall back to non-LLM behaviour: "
            "nothing picks a model on the user's behalf."
        ),
    )
    llm_background_base_url: Optional[str] = Field(
        default=None,
        description=(
            "Optional base URL override for the background model, e.g. a local "
            "model server or CLIProxy. Blank inherits the resolved provider's "
            "base URL."
        ),
    )
    llm_fallback_models: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated ordered fallback model chain. Entries may be "
            "model IDs for the active provider or provider:model for any "
            "known provider. Unset means no fallback: a primary failure ends "
            "the turn with copy naming how to add one (there is deliberately "
            "no code-default model, which silently switched every install "
            "that never configured one)."
        ),
    )
    llm_fallback_hold_seconds: int = Field(
        default=7200,
        ge=0,
        le=604800,
        description=(
            "Seconds to keep a successful fallback provider/model active for a "
            "thread after primary retry exhaustion. 0 disables timed thread hold. "
            "Used as the default hold when a switch is auto-applied or a consent "
            "prompt times out; a consented switch may choose its own hold."
        ),
    )
    llm_fallback_reclaim_interval_seconds: int = Field(
        default=600,
        ge=0,
        le=86400,
        description=(
            "Primary reclaim for a fallback hold (#439). A held thread whose "
            "hold is at least this old sends one tiny probe to its configured "
            "primary at the start of a turn (in the background; the verdict "
            "applies at the next turn start). When the primary answers, a "
            "hold nobody chose ends; a hold the user chose (approved at an "
            "ask prompt, or permanent) gets one offer to revert instead. Also "
            "the base of the probe "
            "backoff (doubling, capped at max(interval, 1 hour)). 0 disables "
            "probing. Refusal and invalid-request holds are never probed."
        ),
    )
    llm_fallback_switch_mode: Literal["auto", "ask"] = Field(
        default="auto",
        description=(
            "How an automatic model fallback (primary exhausted its retries on a "
            "retryable error) is applied. 'auto' switches silently (default, "
            "unchanged behavior). 'ask' pauses a consent-capable interactive turn "
            "and asks whether to swap to the fallback or fail the turn; if "
            "unanswered within llm_fallback_prompt_timeout_seconds it auto-swaps. "
            "Autonomous/background turns and non-interactive channels always "
            "auto-swap regardless of this setting."
        ),
    )
    llm_fallback_prompt_timeout_seconds: int = Field(
        default=180,
        ge=10,
        le=600,
        description=(
            "How long an 'ask'-mode fallback consent prompt waits for the user "
            "before auto-swapping to the fallback model."
        ),
    )
    llm_refusal_swap_mode: Literal["off", "ask", "auto"] = Field(
        default="ask",
        description=(
            "Whether an empty provider refusal (the model's safety classifier "
            "ended the response before any text or tool call, e.g. Fable 5's "
            "stop_reason='refusal') swaps the turn to the next fallback model "
            "and re-runs the call. 'ask' (default since the consent card "
            "shipped) pauses a consent-capable interactive turn to ask "
            "(timeout auto-swaps); autonomous/background turns and "
            "non-interactive channels auto-swap immediately. 'auto' swaps "
            "silently everywhere. 'off' disables swapping entirely and keeps "
            "the rewind-and-restore recovery. Partial-output refusals are "
            "never swapped."
        ),
    )
    llm_temperature: float = Field(default=1.0, ge=0.0, le=2.0)

    # Advanced LLM settings (optional - only sent if explicitly set)
    llm_max_tokens: Optional[int] = Field(
        default=None, ge=1, le=MAX_LLM_OUTPUT_TOKENS, description="Maximum output tokens"
    )
    llm_top_p: Optional[float] = Field(
        default=None, ge=0.0, le=1.0, description="Nucleus sampling threshold"
    )
    llm_top_k: Optional[int] = Field(
        default=None, ge=1, le=100, description="Top-k sampling"
    )
    llm_frequency_penalty: Optional[float] = Field(
        default=None, ge=-2.0, le=2.0, description="Reduce repetition of token sequences"
    )
    llm_presence_penalty: Optional[float] = Field(
        default=None, ge=-2.0, le=2.0, description="Encourage new topics"
    )
    llm_reasoning_effort: Optional[ReasoningEffort] = Field(
        default=None,
        description=(
            "Reasoning effort for compatible models: off, low, medium, high, "
            "xhigh, max. 'off' explicitly disables thinking and wins over "
            "llm_extended_thinking; unset (None) inherits provider defaults. "
            "Values above a model's ladder are clamped per-model at run time."
        ),
    )
    llm_extended_thinking: bool = Field(
        default=False, description="Enable extended thinking/reasoning for compatible models"
    )
    llm_thinking_display: ThinkingDisplay = Field(
        default="summarized",
        description=(
            "How Claude's thinking is requested and shown: 'summarized' "
            "(reasoning visible; a status note written between tool calls can "
            "be folded into it) or 'updates' (reasoning hidden; those notes "
            "shown as text, marked as summaries). 'updates' applies only to "
            "Claude models that write such notes, on the Anthropic API or "
            "CLIProxy; every other model and route stays on 'summarized'."
        ),
    )
    dynamic_tool_binding: bool = Field(
        default=True,
        description=(
            "Resolve tools per-step in the model node instead of rebuilding the "
            "graph on enable. Eliminates the Command(goto=END) + tool_reload_resume "
            "round-trip when tools change mid-turn. Default; set False to use the "
            "legacy rebuild path as a fallback. The tool executor resolves "
            "newly-created or newly-installed tools from the live registry before "
            "rejecting post-build tool calls."
        ),
    )
    sequential_tool_execution: bool = Field(
        default=False,
        description=(
            "Run a turn's tool calls one at a time in the order the model emitted "
            "them, instead of concurrently. Off by default (concurrent). This is the "
            "deterministic, no-model-reliance counterpart to the run_tools_in_order "
            "control tool; overridable per-thread."
        ),
    )
    allow_unbound_tool_calls: bool = Field(
        default=False,
        description=(
            "When True (dynamic binding only), let the model dispatch a tool by "
            "emitting a call for it even if the tool is not in its bound list, so "
            "long as the tool passes the same deferred gates as tool_invoke "
            "(management denylist, role gates, disabled_tools). Enabling this also "
            "drops the resident tool_invoke tool from the bound schema to save "
            "tokens, since direct unbound calls make it redundant. Off by default: "
            "a call for an unbound tool is refused with a redirect to tool_invoke "
            "(one-off) or tool_manage (bind). Only enable it on providers that "
            "reliably emit calls for tools not present in the schema."
        ),
    )
    hooks_enabled: bool = Field(
        default=True,
        description=(
            "Master kill switch for lifecycle hooks. When off, no hook fires on "
            "any thread (a debug/escape hatch). Individual hooks have their own "
            "enabled flag; this sits on top. Overridable per-thread."
        ),
    )
    agent_command_access: Literal["full", "standard"] = Field(
        default="full",
        description=(
            "How much of the slash-command surface an agent may run through "
            "its slash_command tool. 'full': an admin account's agent, on a "
            "thread its owner started and only its owner writes in, runs "
            "every command except those no agent may run (the human-only "
            "consent commands and commands that act on its own running "
            "turn). 'standard': every agent keeps to the commands open to "
            "all agents, without the admin-only ones. This is the runtime "
            "form of the Unleashed security profile. Agents cannot change it."
        ),
    )
    agent_command_access_threads: str = Field(
        default="",
        description=(
            "Per-thread exceptions to AGENT_COMMAND_ACCESS, comma-separated "
            "thread_id=full or thread_id=standard entries. A thread other "
            "people can write in (a guild channel, a group chat, a stream "
            "chat, or a thread bound to one) and a thread its owner did not "
            "start (spawned, called, a trigger's, a dream copy) get standard "
            "access unless listed here as full; a private thread can be pinned to "
            "standard. Never raises a thread above AGENT_COMMAND_ACCESS. "
            "Agents cannot change it."
        ),
    )
    hooks_run_command_enabled: bool = Field(
        default=False,
        description=(
            "Allow the run_command lifecycle-hook action, which executes a shell "
            "command on the backend host as the API process user (remote code "
            "execution for whoever can author one). Off by default; when on, "
            "authoring is still admin-only. Gated at authoring AND execution time."
        ),
    )
    llm_use_model_defaults: bool = Field(
        default=False,
        description="Use model-specific defaults for temperature/top_p/frequency_penalty instead of global values"
    )
    llm_base_url: Optional[str] = Field(
        default=None,
        description="Override base URL for LLM API (e.g., local proxy at http://localhost:8318/v1)"
    )
    llm_context_length: Optional[int] = Field(
        default=None,
        ge=1_000,
        le=2_000_000,
        description="Manual context window override for the selected LLM model"
    )
    llm_ollama_num_ctx: Optional[int] = Field(
        default=None,
        ge=1_000,
        le=2_000_000,
        description="Ollama num_ctx override passed in extra_body.options.num_ctx"
    )
    llm_provider_route: Optional[Literal["native", "openai_compat", "anthropic_messages"]] = Field(
        default=None,
        description=(
            "Default provider adapter route when the selected provider supports "
            "multiple routes. None uses the provider registry default."
        ),
    )
    openai_api_mode: Optional[Literal["chat_completions", "responses"]] = Field(
        default=None,
        description="Default OpenAI-compatible API mode when no per-thread override is set: 'responses' or 'chat_completions'. None (the default) means 'use each provider's own default' (Responses for OpenAI and Responses-native gateways, Chat Completions for OpenRouter and the rest), resolved from the provider registry's default_api_mode"
    )
    llm_stream_max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="Max retries for transient LLM call/stream failures before any model output is emitted"
    )
    llm_stream_retry_initial_delay: float = Field(
        default=1.0,
        ge=0.0,
        le=60.0,
        description="Initial backoff delay in seconds for transient LLM call/stream retries"
    )
    llm_stream_retry_max_delay: float = Field(
        default=8.0,
        ge=0.0,
        le=300.0,
        description="Maximum backoff delay in seconds for transient LLM call/stream retries"
    )

    # CLIProxy management API (subscription OAuth sidecar). Distinct from
    # llm_base_url: this is the control plane (/v0/management) used to drive
    # OAuth logins, auth files, and proxy settings; the data plane stays on
    # the regular LLM_* fields.
    cliproxy_management_url: Optional[str] = Field(
        default=None,
        description=(
            "CLIProxy base URL for the management API, host root without /v1 "
            "(e.g. http://cli-proxy-api:8317 from the Docker stack, "
            "http://localhost:8318 from the host). Unset disables CLIProxy "
            "management features."
        ),
    )
    cliproxy_management_key: Optional[str] = Field(
        default=None,
        description=(
            "CLIProxy remote-management secret (plaintext; the proxy stores a "
            "bcrypt hash at rest). Sent as a Bearer token to /v0/management."
        ),
    )
    cliproxy_native: bool = Field(
        default=False,
        description=(
            "Run the pinned native (no-Docker) CLIProxy build from "
            "<root>/cliproxy/ as a child of `nymeria slim`: started with the "
            "backend, restarted if it crashes, stopped with it. Written by "
            "the setup wizard's no-Docker CLIProxy option; needs "
            "CLIPROXY_MANAGEMENT_KEY. Applies on restart"
        ),
    )
    cliproxy_login_check_minutes: int = Field(
        default=15,
        ge=0,
        le=1440,
        description=(
            "How often the API process reads the CLIProxy auth-file list and "
            "notifies admins when a subscription login lapses, when a Claude "
            "login starts failing its token refresh (a few hours before "
            "requests fail), and when it recovers. Needs the management URL "
            "and key; 0 disables. Interval changes apply on restart"
        ),
    )

    # API Keys
    openai_api_key: Optional[str] = Field(
        default=None,
        description=(
            "OpenAI API key: the openai LLM route, plus OpenAI image generation "
            "and speech unless it holds a gateway key"
        ),
    )
    openai_direct_api_key: Optional[str] = Field(
        default=None,
        description=(
            "Direct OpenAI API key for OpenAI image generation and speech; wins "
            "over OPENAI_API_KEY, and is the only key they use when "
            "OPENAI_API_KEY holds a gateway key (a CLIProxy codex, gemini-cli, "
            "kimi or grok route, or an openai route through another base URL)"
        ),
    )
    anthropic_api_key: Optional[str] = Field(default=None)
    anthropic_direct_api_key: Optional[str] = Field(default=None, description="Direct Anthropic API key (pay-per-token), used when base_url is empty")
    openrouter_api_key: Optional[str] = Field(default=None)
    perplexity_api_key: Optional[str] = Field(default=None)
    perplexity_search_model: str = Field(
        default="low",
        description=(
            "Default Perplexity Agent API preset for web_search_perplexity "
            "(fast, low, medium, high, xhigh); legacy sonar model ids map to their "
            "preset, and a provider/model id from GET /v1/models is sent as the model"
        ),
    )
    tavily_api_key: Optional[str] = Field(default=None, description="Tavily API key for web_search_tavily")
    exa_api_key: Optional[str] = Field(default=None, description="Exa API key for web_search_exa_ai")
    firecrawl_api_key: Optional[str] = Field(default=None, description="Firecrawl API key for web_search_firecrawl")
    brave_api_key: Optional[str] = Field(default=None, description="Brave Search API key for web_search_brave")
    wolfram_alpha_app_id: Optional[str] = Field(default=None, description="Wolfram|Alpha AppID for wolfram_alpha_query")
    searxng_base_url: Optional[str] = Field(default=None, description="Base URL for a SearXNG instance")
    replicate_api_key: Optional[str] = Field(default=None, description="Replicate API token for image_gen_replicate")
    fal_api_key: Optional[str] = Field(default=None, description="fal.ai API key for image_gen_fal")
    bfl_api_key: Optional[str] = Field(default=None, description="Black Forest Labs API key for image_gen_flux")
    nasa_api_key: Optional[str] = Field(default=None, description="NASA API key for nasa_apod")
    openweathermap_api_key: Optional[str] = Field(default=None, description="OpenWeatherMap API key for weather tools")
    google_books_api_key: Optional[str] = Field(default=None, description="Optional Google Books API key fallback")
    google_books_base_url: str = Field(default="https://www.googleapis.com/books/v1", description="Google Books API base URL")
    youtube_api_key: Optional[str] = Field(default=None, description="YouTube Data API key fallback")
    youtube_base_url: str = Field(default="https://www.googleapis.com/youtube/v3", description="YouTube Data API base URL")
    spotify_access_token: Optional[str] = Field(default=None, description="Optional Spotify bearer token fallback")
    spotify_client_id: Optional[str] = Field(default=None, description="Spotify client ID for client credentials fallback")
    spotify_client_secret: Optional[str] = Field(default=None, description="Spotify client secret for client credentials fallback")
    spotify_base_url: str = Field(default="https://api.spotify.com/v1", description="Spotify Web API base URL")
    spotify_accounts_base_url: str = Field(default="https://accounts.spotify.com", description="Spotify Accounts API base URL")
    reddit_access_token: Optional[str] = Field(default=None, description="Optional Reddit OAuth bearer token fallback")
    reddit_refresh_token: Optional[str] = Field(default=None, description="Optional Reddit OAuth refresh token fallback")
    reddit_client_id: Optional[str] = Field(default=None, description="Reddit OAuth client ID fallback")
    reddit_client_secret: Optional[str] = Field(default=None, description="Reddit OAuth client secret fallback")
    reddit_base_url: str = Field(default="https://oauth.reddit.com", description="Reddit OAuth API base URL")
    reddit_public_base_url: str = Field(default="https://www.reddit.com", description="Reddit public JSON API base URL")
    reddit_token_url: str = Field(default="https://www.reddit.com/api/v1/access_token", description="Reddit OAuth token URL")
    discourse_api_key: Optional[str] = Field(default=None, description="Discourse API key fallback")
    discourse_api_username: Optional[str] = Field(default=None, description="Discourse API username fallback")
    discourse_base_url: Optional[str] = Field(default=None, description="Discourse forum base URL")
    medium_access_token: Optional[str] = Field(default=None, description="Medium access token fallback")
    medium_base_url: str = Field(default="https://api.medium.com/v1", description="Medium API base URL")
    bamboohr_api_key: Optional[str] = Field(default=None, description="BambooHR API key fallback")
    bamboohr_subdomain: Optional[str] = Field(default=None, description="BambooHR company subdomain fallback")
    bamboohr_base_url: str = Field(default="https://api.bamboohr.com/api/gateway.php", description="BambooHR API gateway base URL")
    beeminder_access_token: Optional[str] = Field(default=None, description="Beeminder auth token fallback")
    beeminder_base_url: str = Field(default="https://www.beeminder.com/api/v1", description="Beeminder API base URL")
    clockify_api_key: Optional[str] = Field(default=None, description="Clockify API key fallback")
    clockify_base_url: str = Field(default="https://api.clockify.me/api/v1", description="Clockify API base URL")
    harvest_access_token: Optional[str] = Field(default=None, description="Harvest access token fallback")
    harvest_account_id: Optional[str] = Field(default=None, description="Harvest account ID fallback")
    harvest_base_url: str = Field(default="https://api.harvestapp.com/v2", description="Harvest API base URL")
    oura_access_token: Optional[str] = Field(default=None, description="Oura access token fallback")
    oura_base_url: str = Field(default="https://api.ouraring.com/v2", description="Oura API base URL")
    strava_access_token: Optional[str] = Field(default=None, description="Strava access token fallback")
    strava_base_url: str = Field(default="https://www.strava.com/api/v3", description="Strava API base URL")
    homeassistant_access_token: Optional[str] = Field(default=None, description="Home Assistant long-lived access token fallback")
    homeassistant_base_url: Optional[str] = Field(default=None, description="Home Assistant API base URL, usually http://host:8123/api")
    philips_hue_access_token: Optional[str] = Field(default=None, description="Philips Hue access token fallback")
    philips_hue_username: Optional[str] = Field(default=None, description="Philips Hue bridge username fallback")
    philips_hue_base_url: str = Field(default="https://api.meethue.com/route", description="Philips Hue routed API base URL")
    activecampaign_api_key: Optional[str] = Field(default=None, description="ActiveCampaign API key fallback")
    activecampaign_base_url: Optional[str] = Field(default=None, description="ActiveCampaign account API URL, e.g. https://account.api-us1.com")
    convertkit_api_secret: Optional[str] = Field(default=None, description="ConvertKit API secret fallback")
    convertkit_base_url: str = Field(default="https://api.convertkit.com/v3", description="ConvertKit API base URL")
    getresponse_api_key: Optional[str] = Field(default=None, description="GetResponse API key fallback")
    getresponse_base_url: str = Field(default="https://api.getresponse.com/v3", description="GetResponse API base URL")
    mailerlite_api_key: Optional[str] = Field(default=None, description="MailerLite API key fallback")
    mailerlite_base_url: str = Field(default="https://connect.mailerlite.com/api", description="MailerLite API base URL")
    mailerlite_classic_api: bool = Field(default=False, description="Use MailerLite Classic API authentication/header style")
    customerio_tracking_site_id: Optional[str] = Field(default=None, description="Customer.io tracking site ID fallback")
    customerio_tracking_api_key: Optional[str] = Field(default=None, description="Customer.io tracking API key fallback")
    customerio_app_api_key: Optional[str] = Field(default=None, description="Customer.io app API key fallback")
    customerio_region: str = Field(default="track.customer.io", description="Customer.io tracking region host")
    customerio_tracking_base_url: Optional[str] = Field(default=None, description="Customer.io tracking API base URL")
    customerio_app_base_url: Optional[str] = Field(default=None, description="Customer.io app API base URL")
    iterable_api_key: Optional[str] = Field(default=None, description="Iterable API key fallback")
    iterable_base_url: str = Field(default="https://api.iterable.com/api", description="Iterable API base URL")
    posthog_api_key: Optional[str] = Field(default=None, description="PostHog project API key fallback")
    posthog_base_url: str = Field(default="https://app.posthog.com", description="PostHog API base URL")
    segment_write_key: Optional[str] = Field(default=None, description="Segment write key fallback")
    segment_base_url: str = Field(default="https://api.segment.io/v1", description="Segment tracking API base URL")
    actionnetwork_api_key: Optional[str] = Field(default=None, description="Action Network API key fallback")
    actionnetwork_base_url: str = Field(default="https://actionnetwork.org/api/v2", description="Action Network API base URL")
    autopilot_api_key: Optional[str] = Field(default=None, description="Autopilot API key fallback")
    autopilot_base_url: str = Field(default="https://api2.autopilothq.com/v1", description="Autopilot API base URL")
    egoi_api_key: Optional[str] = Field(default=None, description="E-goi API key fallback")
    egoi_base_url: str = Field(default="https://api.egoiapp.com", description="E-goi API base URL")
    vero_auth_token: Optional[str] = Field(default=None, description="Vero auth token fallback")
    vero_base_url: str = Field(default="https://api.getvero.com/api/v2", description="Vero API base URL")
    lemlist_api_key: Optional[str] = Field(default=None, description="Lemlist API key fallback")
    lemlist_base_url: str = Field(default="https://api.lemlist.com/api", description="Lemlist API base URL")
    sendy_url: Optional[str] = Field(default=None, description="Sendy site URL fallback")
    sendy_base_url: Optional[str] = Field(default=None, description="Sendy base URL fallback")
    sendy_api_key: Optional[str] = Field(default=None, description="Sendy API key fallback")
    emelia_api_key: Optional[str] = Field(default=None, description="Emelia API key fallback")
    emelia_graphql_url: str = Field(default="https://graphql.emelia.io/graphql", description="Emelia GraphQL URL")
    npm_registry_url: str = Field(default="https://registry.npmjs.org", description="npm registry base URL for npm tools")
    graphql_endpoint: Optional[str] = Field(default=None, description="Generic GraphQL endpoint fallback")
    graphql_bearer_token: Optional[str] = Field(default=None, description="Generic GraphQL bearer token fallback")
    graphql_api_key: Optional[str] = Field(default=None, description="Generic GraphQL API key fallback")
    graphql_api_key_header: str = Field(default="x-api-key", description="Generic GraphQL API key header name")
    graphql_headers_json: str = Field(default="{}", description="Generic GraphQL default headers as a JSON object")
    totp_secret: Optional[str] = Field(default=None, description="Base32 TOTP secret fallback")
    crypto_hmac_secret: Optional[str] = Field(default=None, description="Crypto HMAC secret fallback")
    crypto_sign_private_key: Optional[str] = Field(default=None, description="Crypto signing private key PEM fallback")
    crypto_sign_private_key_passphrase: Optional[str] = Field(default=None, description="Crypto signing private key passphrase fallback")
    jwt_secret: Optional[str] = Field(default=None, description="JWT HMAC secret fallback")
    jwt_private_key: Optional[str] = Field(default=None, description="JWT signing private key PEM fallback")
    jwt_public_key: Optional[str] = Field(default=None, description="JWT verification public key PEM fallback")
    jwt_algorithm: str = Field(default="HS256", description="Default JWT signing/verification algorithm")
    github_token: Optional[str] = Field(default=None, description="GitHub API token fallback for developer platform tools")
    github_api_base_url: str = Field(default="https://api.github.com", description="GitHub API base URL")
    gitlab_token: Optional[str] = Field(default=None, description="GitLab API token fallback for developer platform tools")
    gitlab_base_url: str = Field(default="https://gitlab.com/api/v4", description="GitLab API base URL or instance URL")
    circleci_api_token: Optional[str] = Field(default=None, description="CircleCI API token fallback")
    circleci_base_url: str = Field(default="https://circleci.com/api/v2", description="CircleCI API base URL")
    travisci_api_token: Optional[str] = Field(default=None, description="Travis CI API token fallback")
    travisci_base_url: str = Field(default="https://api.travis-ci.com", description="Travis CI API base URL")
    jenkins_base_url: Optional[str] = Field(default=None, description="Jenkins instance base URL fallback")
    jenkins_username: Optional[str] = Field(default=None, description="Jenkins username fallback")
    jenkins_api_token: Optional[str] = Field(default=None, description="Jenkins API token fallback")
    dropbox_access_token: Optional[str] = Field(default=None, description="Dropbox access token fallback")
    dropbox_api_base_url: str = Field(default="https://api.dropboxapi.com/2", description="Dropbox API base URL")
    dropbox_content_base_url: str = Field(default="https://content.dropboxapi.com/2", description="Dropbox content API base URL")
    nextcloud_webdav_url: Optional[str] = Field(default=None, description="Nextcloud WebDAV URL fallback")
    nextcloud_username: Optional[str] = Field(default=None, description="Nextcloud username fallback")
    nextcloud_password: Optional[str] = Field(default=None, description="Nextcloud password or app password fallback")
    nextcloud_access_token: Optional[str] = Field(default=None, description="Nextcloud OAuth access token fallback")
    # The dotenv var written for these (by PATCH /settings and `nymeria init`) follows
    # AWS SDK naming, so the field must read that same var. The canonical var comes from
    # the shared `FIELD_ENV_OVERRIDES` table (the single source of truth, also used by
    # `api/schemas/settings.py`); the legacy `S3_*` name stays accepted as the second
    # AliasChoices entry so existing configs keep working. Drift between the alias and
    # the table is caught by `tests/test_settings_env_mapping.py`.
    s3_access_key_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(FIELD_ENV_OVERRIDES["s3_access_key_id"], "S3_ACCESS_KEY_ID"),
        description="AWS access key ID fallback",
    )
    s3_secret_access_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(FIELD_ENV_OVERRIDES["s3_secret_access_key"], "S3_SECRET_ACCESS_KEY"),
        description="AWS secret access key fallback",
    )
    s3_session_token: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(FIELD_ENV_OVERRIDES["s3_session_token"], "S3_SESSION_TOKEN"),
        description="AWS session token fallback",
    )
    s3_region: str = Field(
        default="us-east-1",
        validation_alias=AliasChoices(FIELD_ENV_OVERRIDES["s3_region"], "S3_REGION"),
        description="AWS region fallback",
    )
    s3_endpoint_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(FIELD_ENV_OVERRIDES["s3_endpoint_url"], "S3_ENDPOINT_URL"),
        description="S3-compatible endpoint URL fallback",
    )
    s3_force_path_style: bool = Field(default=False, description="Use path-style S3 addressing")
    clearbit_api_key: Optional[str] = Field(default=None, description="Clearbit API key fallback")
    clearbit_company_base_url: str = Field(default="https://company-stream.clearbit.com", description="Clearbit company API base URL")
    clearbit_person_base_url: str = Field(default="https://person-stream.clearbit.com", description="Clearbit person API base URL")
    clearbit_autocomplete_base_url: str = Field(default="https://autocomplete.clearbit.com", description="Clearbit autocomplete API base URL")
    uplead_api_key: Optional[str] = Field(default=None, description="Uplead API key fallback")
    uplead_base_url: str = Field(default="https://api.uplead.com/v2", description="Uplead API base URL")
    dropcontact_api_key: Optional[str] = Field(default=None, description="Dropcontact API key fallback")
    dropcontact_base_url: str = Field(default="https://api.dropcontact.io", description="Dropcontact API base URL")
    humantic_api_key: Optional[str] = Field(default=None, description="Humantic AI API key fallback")
    humantic_base_url: str = Field(default="https://api.humantic.ai/v1", description="Humantic AI API base URL")
    lonescale_api_key: Optional[str] = Field(default=None, description="LoneScale API key fallback")
    lonescale_base_url: str = Field(default="https://public-api.lonescale.com", description="LoneScale API base URL")
    uproc_email: Optional[str] = Field(default=None, description="uProc account email fallback")
    uproc_api_key: Optional[str] = Field(default=None, description="uProc API key fallback")
    uproc_base_url: str = Field(default="https://api.uproc.io/api/v2", description="uProc API base URL")
    bitly_token: Optional[str] = Field(default=None, description="Bitly API token fallback")
    bitly_base_url: str = Field(default="https://api-ssl.bitly.com/v4", description="Bitly API base URL")
    brandfetch_api_key: Optional[str] = Field(default=None, description="Brandfetch API key fallback")
    brandfetch_base_url: str = Field(default="https://api.brandfetch.io/v2", description="Brandfetch API base URL")
    marketstack_api_key: Optional[str] = Field(default=None, description="Marketstack API key fallback")
    marketstack_base_url: str = Field(default="https://api.marketstack.com/v1", description="Marketstack API base URL")
    deepl_api_key: Optional[str] = Field(default=None, description="DeepL API key fallback")
    deepl_api_plan: str = Field(default="pro", description="DeepL API plan: pro or free")
    deepl_base_url: Optional[str] = Field(default=None, description="DeepL API base URL override")
    lingvanex_api_key: Optional[str] = Field(default=None, description="LingvaNex API key fallback")
    lingvanex_base_url: str = Field(default="https://api-b2b.backenster.com/b1/api/v3", description="LingvaNex API base URL")
    apitemplate_api_key: Optional[str] = Field(default=None, description="APITemplate API key fallback")
    apitemplate_base_url: str = Field(default="https://api.apitemplate.io/v1", description="APITemplate API base URL")
    onesimple_api_token: Optional[str] = Field(default=None, description="One Simple API token fallback")
    onesimple_base_url: str = Field(default="https://onesimpleapi.com/api", description="One Simple API base URL")
    dhl_api_key: Optional[str] = Field(default=None, description="DHL API key fallback")
    dhl_base_url: str = Field(default="https://api-eu.dhl.com", description="DHL API base URL")
    onfleet_api_key: Optional[str] = Field(default=None, description="Onfleet API key fallback")
    onfleet_base_url: str = Field(default="https://onfleet.com/api/v2", description="Onfleet API base URL")
    phantombuster_api_key: Optional[str] = Field(default=None, description="Phantombuster API key fallback")
    phantombuster_base_url: str = Field(default="https://api.phantombuster.com/api/v2", description="Phantombuster API base URL")
    erpnext_api_key: Optional[str] = Field(default=None, description="ERPNext API key fallback")
    erpnext_api_secret: Optional[str] = Field(default=None, description="ERPNext API secret fallback")
    erpnext_base_url: Optional[str] = Field(default=None, description="ERPNext site base URL")
    erpnext_subdomain: Optional[str] = Field(default=None, description="ERPNext cloud site subdomain fallback")
    erpnext_cloud_domain: str = Field(default="erpnext.com", description="ERPNext cloud domain")
    odoo_url: Optional[str] = Field(default=None, description="Odoo site URL fallback")
    odoo_username: Optional[str] = Field(default=None, description="Odoo username fallback")
    odoo_password: Optional[str] = Field(default=None, description="Odoo password or API key fallback")
    odoo_database: Optional[str] = Field(default=None, description="Odoo database name fallback")
    invoiceninja_api_token: Optional[str] = Field(default=None, description="Invoice Ninja API token fallback")
    invoiceninja_secret: Optional[str] = Field(default=None, description="Invoice Ninja v5 API secret fallback")
    invoiceninja_base_url: str = Field(default="https://invoicing.co", description="Invoice Ninja API base URL")
    invoiceninja_api_version: str = Field(default="v5", description="Invoice Ninja API version: v4 or v5")
    demio_api_key: Optional[str] = Field(default=None, description="Demio API key fallback")
    demio_api_secret: Optional[str] = Field(default=None, description="Demio API secret fallback")
    demio_base_url: str = Field(default="https://my.demio.com/api/v1", description="Demio API base URL")
    zoom_access_token: Optional[str] = Field(default=None, description="Zoom OAuth or bearer access token fallback")
    zoom_base_url: str = Field(default="https://api.zoom.us/v2", description="Zoom API base URL")
    gotowebinar_access_token: Optional[str] = Field(default=None, description="GoToWebinar OAuth access token fallback")
    gotowebinar_account_key: Optional[str] = Field(default=None, description="GoToWebinar account key fallback")
    gotowebinar_organizer_key: Optional[str] = Field(default=None, description="GoToWebinar organizer key fallback")
    gotowebinar_base_url: str = Field(default="https://api.getgo.com/G2W/rest/v2", description="GoToWebinar API base URL")
    todoist_api_key: Optional[str] = Field(default=None, description="Todoist API key fallback")
    todoist_base_url: str = Field(default="https://api.todoist.com/api/v1", description="Todoist API base URL")
    trello_api_key: Optional[str] = Field(default=None, description="Trello API key fallback")
    trello_api_token: Optional[str] = Field(default=None, description="Trello API token fallback")
    trello_base_url: str = Field(default="https://api.trello.com/1", description="Trello API base URL")
    raindrop_access_token: Optional[str] = Field(default=None, description="Raindrop access token fallback")
    raindrop_base_url: str = Field(default="https://api.raindrop.io/rest/v1", description="Raindrop API base URL")
    yourls_url: Optional[str] = Field(default=None, description="YOURLS site or API URL fallback")
    yourls_signature: Optional[str] = Field(default=None, description="YOURLS signature token fallback")
    yourls_username: Optional[str] = Field(default=None, description="YOURLS username fallback")
    yourls_password: Optional[str] = Field(default=None, description="YOURLS password fallback")
    asana_access_token: Optional[str] = Field(default=None, description="Asana personal access token fallback")
    asana_base_url: str = Field(default="https://app.asana.com/api/1.0", description="Asana API base URL")
    linear_api_key: Optional[str] = Field(default=None, description="Linear API key fallback")
    linear_api_url: str = Field(default="https://api.linear.app/graphql", description="Linear GraphQL API URL")
    jira_email: Optional[str] = Field(default=None, description="Jira Cloud account email fallback")
    jira_api_token: Optional[str] = Field(default=None, description="Jira Cloud API token fallback")
    jira_access_token: Optional[str] = Field(default=None, description="Jira OAuth/bearer token fallback")
    jira_base_url: Optional[str] = Field(default=None, description="Jira site base URL, e.g. https://example.atlassian.net")
    clickup_access_token: Optional[str] = Field(default=None, description="ClickUp access token fallback")
    clickup_base_url: str = Field(default="https://api.clickup.com/api/v2", description="ClickUp API base URL")
    monday_api_token: Optional[str] = Field(default=None, description="Monday API token fallback")
    monday_api_url: str = Field(default="https://api.monday.com/v2", description="Monday GraphQL API URL")
    taiga_auth_token: Optional[str] = Field(default=None, description="Taiga auth token fallback")
    taiga_username: Optional[str] = Field(default=None, description="Taiga username fallback")
    taiga_password: Optional[str] = Field(default=None, description="Taiga password fallback")
    taiga_base_url: str = Field(default="https://api.taiga.io/api/v1", description="Taiga API base URL")
    wekan_base_url: Optional[str] = Field(default=None, description="Wekan instance base URL")
    wekan_token: Optional[str] = Field(default=None, description="Wekan session token fallback")
    wekan_username: Optional[str] = Field(default=None, description="Wekan username fallback")
    wekan_password: Optional[str] = Field(default=None, description="Wekan password fallback")
    slack_bot_token: Optional[str] = Field(default=None, description="Slack bot token fallback")
    slack_access_token: Optional[str] = Field(default=None, description="Slack access token fallback")
    slack_base_url: str = Field(default="https://slack.com/api", description="Slack Web API base URL")
    notion_api_key: Optional[str] = Field(default=None, description="Notion API key fallback")
    notion_version: str = Field(default="2026-03-11", description="Notion API version")
    notion_base_url: str = Field(default="https://api.notion.com/v1", description="Notion API base URL")
    airtable_access_token: Optional[str] = Field(default=None, description="Airtable personal access token fallback")
    airtable_api_key: Optional[str] = Field(default=None, description="Airtable legacy API key fallback")
    airtable_base_url: str = Field(default="https://api.airtable.com/v0", description="Airtable API base URL")
    hubspot_access_token: Optional[str] = Field(default=None, description="HubSpot private app/OAuth token fallback")
    hubspot_base_url: str = Field(default="https://api.hubapi.com", description="HubSpot API base URL")
    zendesk_email: Optional[str] = Field(default=None, description="Zendesk email fallback for API token auth")
    zendesk_api_token: Optional[str] = Field(default=None, description="Zendesk API token fallback")
    zendesk_access_token: Optional[str] = Field(default=None, description="Zendesk OAuth access token fallback")
    zendesk_subdomain: Optional[str] = Field(default=None, description="Zendesk subdomain fallback")
    zendesk_base_url: Optional[str] = Field(default=None, description="Zendesk API base URL override")
    mailchimp_api_key: Optional[str] = Field(default=None, description="Mailchimp API key fallback")
    mailchimp_access_token: Optional[str] = Field(default=None, description="Mailchimp OAuth access token fallback")
    mailchimp_server_prefix: Optional[str] = Field(default=None, description="Mailchimp server prefix, e.g. us21")
    mailchimp_base_url: Optional[str] = Field(default=None, description="Mailchimp Marketing API base URL override")
    mautic_base_url: Optional[str] = Field(default=None, description="Mautic instance base URL fallback")
    mautic_access_token: Optional[str] = Field(default=None, description="Mautic OAuth/bearer access token fallback")
    mautic_username: Optional[str] = Field(default=None, description="Mautic basic-auth username fallback")
    mautic_password: Optional[str] = Field(default=None, description="Mautic basic-auth password fallback")
    freshdesk_api_key: Optional[str] = Field(default=None, description="Freshdesk API key fallback")
    freshdesk_domain: Optional[str] = Field(default=None, description="Freshdesk account subdomain fallback")
    freshdesk_base_url: Optional[str] = Field(default=None, description="Freshdesk API base URL override")
    freshservice_api_key: Optional[str] = Field(default=None, description="Freshservice API key fallback")
    freshservice_domain: Optional[str] = Field(default=None, description="Freshservice account subdomain fallback")
    freshservice_base_url: Optional[str] = Field(default=None, description="Freshservice API base URL override")
    servicenow_base_url: Optional[str] = Field(default=None, description="ServiceNow API base URL override")
    servicenow_instance: Optional[str] = Field(default=None, description="ServiceNow instance subdomain fallback")
    servicenow_access_token: Optional[str] = Field(default=None, description="ServiceNow OAuth access token fallback")
    servicenow_username: Optional[str] = Field(default=None, description="ServiceNow basic-auth username fallback")
    servicenow_password: Optional[str] = Field(default=None, description="ServiceNow basic-auth password fallback")
    zammad_base_url: Optional[str] = Field(default=None, description="Zammad API base URL fallback")
    zammad_token: Optional[str] = Field(default=None, description="Zammad token fallback")
    zammad_username: Optional[str] = Field(default=None, description="Zammad basic-auth username fallback")
    zammad_password: Optional[str] = Field(default=None, description="Zammad basic-auth password fallback")
    helpscout_access_token: Optional[str] = Field(default=None, description="Help Scout OAuth access token fallback")
    helpscout_base_url: str = Field(default="https://api.helpscout.net/v2", description="Help Scout API base URL")
    intercom_access_token: Optional[str] = Field(default=None, description="Intercom access token fallback")
    intercom_base_url: str = Field(default="https://api.intercom.io", description="Intercom API base URL")
    intercom_version: str = Field(default="2.11", description="Intercom API version")
    drift_access_token: Optional[str] = Field(default=None, description="Drift access token fallback")
    drift_base_url: str = Field(default="https://driftapi.com", description="Drift API base URL")
    salesforce_instance_url: Optional[str] = Field(default=None, description="Salesforce instance URL fallback")
    salesforce_access_token: Optional[str] = Field(default=None, description="Salesforce OAuth access token fallback")
    salesforce_base_url: Optional[str] = Field(default=None, description="Salesforce API base URL override")
    salesforce_api_version: str = Field(default="v59.0", description="Salesforce REST API version")
    zoho_crm_access_token: Optional[str] = Field(default=None, description="Zoho CRM OAuth access token fallback")
    zoho_crm_api_domain: Optional[str] = Field(default=None, description="Zoho CRM API domain fallback")
    zoho_crm_base_url: str = Field(default="https://www.zohoapis.com/crm/v2", description="Zoho CRM API base URL")
    freshworks_crm_api_key: Optional[str] = Field(default=None, description="Freshworks CRM API key fallback")
    freshworks_crm_domain: Optional[str] = Field(default=None, description="Freshworks CRM account domain fallback")
    freshworks_crm_base_url: Optional[str] = Field(default=None, description="Freshworks CRM API base URL override")
    salesmate_session_token: Optional[str] = Field(default=None, description="Salesmate session token fallback")
    salesmate_link_name: Optional[str] = Field(default=None, description="Salesmate link name fallback")
    salesmate_base_url: str = Field(default="https://apis.salesmate.io", description="Salesmate API base URL")
    pipedrive_api_token: Optional[str] = Field(default=None, description="Pipedrive API token fallback")
    pipedrive_access_token: Optional[str] = Field(default=None, description="Pipedrive OAuth access token fallback")
    pipedrive_base_url: str = Field(default="https://api.pipedrive.com/api/v2", description="Pipedrive API base URL")
    copper_api_key: Optional[str] = Field(default=None, description="Copper API key fallback")
    copper_email: Optional[str] = Field(default=None, description="Copper user email fallback")
    copper_base_url: str = Field(default="https://api.copper.com/developer_api/v1", description="Copper API base URL")
    agilecrm_email: Optional[str] = Field(default=None, description="Agile CRM account email fallback")
    agilecrm_api_key: Optional[str] = Field(default=None, description="Agile CRM API key fallback")
    agilecrm_subdomain: Optional[str] = Field(default=None, description="Agile CRM account subdomain fallback")
    agilecrm_base_url: Optional[str] = Field(default=None, description="Agile CRM API base URL override")
    monica_access_token: Optional[str] = Field(default=None, description="Monica CRM API token fallback")
    monica_base_url: str = Field(default="https://app.monicahq.com/api", description="Monica CRM API base URL")
    affinity_api_key: Optional[str] = Field(default=None, description="Affinity API key fallback")
    affinity_base_url: str = Field(default="https://api.affinity.co", description="Affinity API base URL")
    keap_access_token: Optional[str] = Field(default=None, description="Keap OAuth access token fallback")
    keap_base_url: str = Field(default="https://api.infusionsoft.com/crm/rest/v1", description="Keap REST API base URL")
    twilio_account_sid: Optional[str] = Field(default=None, description="Twilio account SID fallback")
    twilio_auth_token: Optional[str] = Field(default=None, description="Twilio auth token or API key secret fallback")
    twilio_api_key_sid: Optional[str] = Field(default=None, description="Optional Twilio API key SID fallback")
    twilio_base_url: str = Field(default="https://api.twilio.com/2010-04-01", description="Twilio API base URL")
    sendgrid_api_key: Optional[str] = Field(default=None, description="SendGrid API key fallback")
    sendgrid_base_url: str = Field(default="https://api.sendgrid.com/v3", description="SendGrid API base URL")
    mailgun_api_key: Optional[str] = Field(default=None, description="Mailgun API key fallback")
    mailgun_domain: Optional[str] = Field(default=None, description="Mailgun sending domain fallback")
    mailgun_base_url: str = Field(default="https://api.mailgun.net/v3", description="Mailgun API base URL")
    brevo_api_key: Optional[str] = Field(default=None, description="Brevo API key fallback")
    brevo_base_url: str = Field(default="https://api.brevo.com/v3", description="Brevo API base URL")
    mailjet_api_key: Optional[str] = Field(default=None, description="Mailjet email API key fallback")
    mailjet_secret_key: Optional[str] = Field(default=None, description="Mailjet email secret key fallback")
    mailjet_sms_token: Optional[str] = Field(default=None, description="Mailjet SMS token fallback")
    mailjet_base_url: str = Field(default="https://api.mailjet.com", description="Mailjet API base URL")
    mandrill_api_key: Optional[str] = Field(default=None, description="Mandrill / Mailchimp Transactional API key fallback")
    mandrill_base_url: str = Field(default="https://mandrillapp.com/api/1.0", description="Mandrill API base URL")
    messagebird_access_key: Optional[str] = Field(default=None, description="MessageBird access key fallback")
    messagebird_base_url: str = Field(default="https://rest.messagebird.com", description="MessageBird API base URL")
    mocean_api_key: Optional[str] = Field(default=None, description="Mocean API key fallback")
    mocean_api_secret: Optional[str] = Field(default=None, description="Mocean API secret fallback")
    mocean_base_url: str = Field(default="https://rest.moceanapi.com", description="Mocean API base URL")
    msg91_auth_key: Optional[str] = Field(default=None, description="MSG91 authentication key fallback")
    msg91_base_url: str = Field(default="https://api.msg91.com/api", description="MSG91 API base URL")
    plivo_auth_id: Optional[str] = Field(default=None, description="Plivo auth ID fallback")
    plivo_auth_token: Optional[str] = Field(default=None, description="Plivo auth token fallback")
    plivo_base_url: str = Field(default="https://api.plivo.com/v1", description="Plivo API base URL")
    vonage_api_key: Optional[str] = Field(default=None, description="Vonage API key fallback")
    vonage_api_secret: Optional[str] = Field(default=None, description="Vonage API secret fallback")
    vonage_base_url: str = Field(default="https://rest.nexmo.com", description="Vonage REST API base URL")
    seven_api_key: Optional[str] = Field(default=None, description="seven.io API key fallback")
    seven_base_url: str = Field(default="https://gateway.seven.io/api", description="seven.io API base URL")
    stripe_secret_key: Optional[str] = Field(default=None, description="Stripe secret key fallback")
    stripe_base_url: str = Field(default="https://api.stripe.com/v1", description="Stripe API base URL")
    shopify_shop: Optional[str] = Field(default=None, description="Shopify shop subdomain or myshopify.com host fallback")
    shopify_access_token: Optional[str] = Field(default=None, description="Shopify Admin API access token fallback")
    shopify_api_key: Optional[str] = Field(default=None, description="Legacy Shopify API key fallback")
    shopify_password: Optional[str] = Field(default=None, description="Legacy Shopify Admin API password fallback")
    shopify_api_version: str = Field(default="2026-01", description="Shopify Admin REST API version")
    shopify_base_url: Optional[str] = Field(default=None, description="Shopify Admin REST API base URL override")
    woocommerce_url: Optional[str] = Field(default=None, description="WooCommerce site URL fallback")
    woocommerce_base_url: Optional[str] = Field(default=None, description="WooCommerce REST API base URL override")
    woocommerce_consumer_key: Optional[str] = Field(default=None, description="WooCommerce consumer key fallback")
    woocommerce_consumer_secret: Optional[str] = Field(default=None, description="WooCommerce consumer secret fallback")
    chargebee_api_key: Optional[str] = Field(default=None, description="Chargebee API key fallback")
    chargebee_site: Optional[str] = Field(default=None, description="Chargebee site subdomain fallback")
    chargebee_base_url: Optional[str] = Field(default=None, description="Chargebee API base URL override")
    paddle_vendor_id: Optional[str] = Field(default=None, description="Paddle vendor ID fallback")
    paddle_vendor_auth_code: Optional[str] = Field(default=None, description="Paddle vendor auth code fallback")
    paddle_sandbox: bool = Field(default=False, description="Use Paddle sandbox vendor API")
    paddle_base_url: Optional[str] = Field(default=None, description="Paddle vendor API base URL override")
    profitwell_api_token: Optional[str] = Field(default=None, description="ProfitWell API token fallback")
    profitwell_base_url: str = Field(default="https://api.profitwell.com/v2", description="ProfitWell API base URL")
    tapfiliate_api_key: Optional[str] = Field(default=None, description="Tapfiliate API key fallback")
    tapfiliate_base_url: str = Field(default="https://api.tapfiliate.com/1.6", description="Tapfiliate API base URL")
    magento_host: Optional[str] = Field(default=None, description="Magento site host fallback")
    magento_base_url: Optional[str] = Field(default=None, description="Magento REST API base URL override")
    magento_access_token: Optional[str] = Field(default=None, description="Magento access token fallback")
    unleashed_api_id: Optional[str] = Field(default=None, description="Unleashed API ID fallback")
    unleashed_api_key: Optional[str] = Field(default=None, description="Unleashed API key fallback")
    unleashed_base_url: str = Field(default="https://api.unleashedsoftware.com", description="Unleashed API base URL")
    quickbooks_access_token: Optional[str] = Field(default=None, description="QuickBooks Online OAuth access token fallback")
    quickbooks_realm_id: Optional[str] = Field(default=None, description="QuickBooks Online company/realm ID fallback")
    quickbooks_environment: str = Field(default="production", description="QuickBooks environment: production or sandbox")
    quickbooks_base_url: Optional[str] = Field(default=None, description="QuickBooks Online API base URL override")
    xero_access_token: Optional[str] = Field(default=None, description="Xero OAuth access token fallback")
    xero_tenant_id: Optional[str] = Field(default=None, description="Xero tenant/organization ID fallback")
    xero_base_url: str = Field(default="https://api.xero.com/api.xro/2.0", description="Xero Accounting API base URL")
    xero_connections_url: str = Field(default="https://api.xero.com/connections", description="Xero connections API URL")
    pushbullet_access_token: Optional[str] = Field(default=None, description="Pushbullet access token fallback")
    pushbullet_base_url: str = Field(default="https://api.pushbullet.com/v2", description="Pushbullet API base URL")
    pushcut_api_key: Optional[str] = Field(default=None, description="Pushcut API key fallback")
    pushcut_base_url: str = Field(default="https://api.pushcut.io/v1", description="Pushcut API base URL")
    gotify_base_url: Optional[str] = Field(default=None, description="Gotify server base URL fallback")
    gotify_app_token: Optional[str] = Field(default=None, description="Gotify application token fallback")
    gotify_client_token: Optional[str] = Field(default=None, description="Gotify client token fallback")
    pushover_api_token: Optional[str] = Field(default=None, description="Pushover application API token fallback")
    pushover_user_key: Optional[str] = Field(default=None, description="Pushover user or group key fallback")
    pushover_base_url: str = Field(default="https://api.pushover.net/1", description="Pushover API base URL")
    signl4_team_secret: Optional[str] = Field(default=None, description="SIGNL4 team secret fallback")
    signl4_webhook_url: Optional[str] = Field(default=None, description="SIGNL4 full webhook URL fallback")
    signl4_base_url: str = Field(default="https://connect.signl4.com/webhook", description="SIGNL4 webhook base URL")
    wordpress_url: Optional[str] = Field(default=None, description="WordPress site URL fallback")
    wordpress_username: Optional[str] = Field(default=None, description="WordPress username fallback")
    wordpress_password: Optional[str] = Field(default=None, description="WordPress application password fallback")
    strapi_url: Optional[str] = Field(default=None, description="Strapi API/site URL fallback")
    strapi_api_token: Optional[str] = Field(default=None, description="Strapi API token fallback")
    strapi_email: Optional[str] = Field(default=None, description="Strapi local auth email fallback")
    strapi_password: Optional[str] = Field(default=None, description="Strapi local auth password fallback")
    strapi_api_version: str = Field(default="v4", description="Strapi REST API version, v4 or v3")
    contentful_space_id: Optional[str] = Field(default=None, description="Contentful space ID fallback")
    contentful_delivery_token: Optional[str] = Field(default=None, description="Contentful delivery API token fallback")
    contentful_preview_token: Optional[str] = Field(default=None, description="Contentful preview API token fallback")
    contentful_base_url: str = Field(default="https://cdn.contentful.com", description="Contentful delivery API base URL")
    contentful_preview_base_url: str = Field(
        default="https://preview.contentful.com",
        description="Contentful preview API base URL",
    )
    ghost_url: Optional[str] = Field(default=None, description="Ghost site URL fallback")
    ghost_content_api_key: Optional[str] = Field(default=None, description="Ghost Content API key fallback")
    ghost_admin_api_key: Optional[str] = Field(default=None, description="Ghost Admin API key fallback")
    ghost_api_version: str = Field(default="v5.0", description="Ghost Admin API Accept-Version header")
    storyblok_content_token: Optional[str] = Field(default=None, description="Storyblok Content API token fallback")
    storyblok_management_token: Optional[str] = Field(default=None, description="Storyblok Management API token fallback")
    storyblok_space_id: Optional[str] = Field(default=None, description="Storyblok space ID fallback")
    storyblok_content_base_url: str = Field(default="https://api.storyblok.com/v2/cdn", description="Storyblok Content API base URL")
    storyblok_management_base_url: str = Field(default="https://mapi.storyblok.com/v1", description="Storyblok Management API base URL")
    webflow_access_token: Optional[str] = Field(default=None, description="Webflow access token fallback")
    webflow_base_url: str = Field(default="https://api.webflow.com/v2", description="Webflow API base URL")
    netlify_access_token: Optional[str] = Field(default=None, description="Netlify access token fallback")
    netlify_base_url: str = Field(default="https://api.netlify.com/api/v1", description="Netlify API base URL")
    rundeck_base_url: Optional[str] = Field(default=None, description="Rundeck instance base URL fallback")
    rundeck_token: Optional[str] = Field(default=None, description="Rundeck API token fallback")
    uptimerobot_api_key: Optional[str] = Field(default=None, description="UptimeRobot API key fallback")
    uptimerobot_base_url: str = Field(default="https://api.uptimerobot.com/v2", description="UptimeRobot API base URL")
    pagerduty_api_token: Optional[str] = Field(default=None, description="PagerDuty API token fallback")
    pagerduty_from_email: Optional[str] = Field(default=None, description="PagerDuty From email fallback")
    pagerduty_base_url: str = Field(default="https://api.pagerduty.com", description="PagerDuty API base URL")
    sentry_auth_token: Optional[str] = Field(default=None, description="Sentry auth token fallback")
    sentry_base_url: str = Field(default="https://sentry.io", description="Sentry API base URL")
    cloudflare_api_token: Optional[str] = Field(default=None, description="Cloudflare API token fallback")
    cloudflare_base_url: str = Field(default="https://api.cloudflare.com/client/v4", description="Cloudflare API base URL")
    grafana_api_token: Optional[str] = Field(default=None, description="Grafana API token fallback")
    grafana_base_url: Optional[str] = Field(default=None, description="Grafana base URL fallback")
    metabase_base_url: Optional[str] = Field(default=None, description="Metabase base URL fallback")
    metabase_session_token: Optional[str] = Field(default=None, description="Metabase session token fallback")
    metabase_api_key: Optional[str] = Field(default=None, description="Metabase API key fallback")
    metabase_username: Optional[str] = Field(default=None, description="Metabase username fallback")
    metabase_password: Optional[str] = Field(default=None, description="Metabase password fallback")
    elasticsearch_base_url: Optional[str] = Field(default=None, description="Elasticsearch base URL fallback")
    elasticsearch_api_key: Optional[str] = Field(default=None, description="Elasticsearch API key fallback")
    elasticsearch_bearer_token: Optional[str] = Field(default=None, description="Elasticsearch bearer token fallback")
    elasticsearch_username: Optional[str] = Field(default=None, description="Elasticsearch username fallback")
    elasticsearch_password: Optional[str] = Field(default=None, description="Elasticsearch password fallback")
    elasticsearch_ignore_ssl_issues: bool = Field(default=False, description="Ignore Elasticsearch SSL certificate verification")
    splunk_base_url: Optional[str] = Field(default=None, description="Splunk base URL fallback")
    splunk_auth_token: Optional[str] = Field(default=None, description="Splunk auth token fallback")
    splunk_allow_unauthorized_certs: bool = Field(default=False, description="Allow self-signed Splunk certificates")
    urlscan_api_key: Optional[str] = Field(default=None, description="urlscan.io API key fallback")
    urlscan_base_url: str = Field(default="https://urlscan.io/api/v1", description="urlscan.io API base URL")
    hunter_api_key: Optional[str] = Field(default=None, description="Hunter API key fallback")
    hunter_base_url: str = Field(default="https://api.hunter.io/v2", description="Hunter API base URL")
    mailcheck_api_key: Optional[str] = Field(default=None, description="Mailcheck API key fallback")
    mailcheck_base_url: str = Field(default="https://api.mailcheck.co/v1", description="Mailcheck API base URL")
    peekalink_api_key: Optional[str] = Field(default=None, description="Peekalink API key fallback")
    peekalink_base_url: str = Field(default="https://api.peekalink.io", description="Peekalink API base URL")
    jina_api_key: Optional[str] = Field(default=None, description="Jina AI API key fallback")
    jina_reader_base_url: str = Field(default="https://r.jina.ai", description="Jina Reader API base URL")
    jina_search_base_url: str = Field(default="https://s.jina.ai", description="Jina Search API base URL")
    jina_deepsearch_base_url: str = Field(default="https://deepsearch.jina.ai/v1", description="Jina DeepSearch API base URL")
    misp_base_url: Optional[str] = Field(default=None, description="MISP base URL fallback")
    misp_api_key: Optional[str] = Field(default=None, description="MISP API key fallback")
    misp_allow_unauthorized_certs: bool = Field(default=False, description="Allow self-signed MISP certificates")
    thehive_base_url: Optional[str] = Field(default=None, description="TheHive base URL fallback")
    thehive_api_key: Optional[str] = Field(default=None, description="TheHive API key fallback")
    thehive_api_version: str = Field(default="v1", description="TheHive API version hint")
    thehive_allow_unauthorized_certs: bool = Field(default=False, description="Allow self-signed TheHive certificates")
    securityscorecard_api_key: Optional[str] = Field(default=None, description="SecurityScorecard API key fallback")
    securityscorecard_base_url: str = Field(default="https://api.securityscorecard.io", description="SecurityScorecard API base URL")
    okta_access_token: Optional[str] = Field(default=None, description="Okta SSWS API token fallback")
    okta_domain: Optional[str] = Field(default=None, description="Okta org domain fallback")
    okta_base_url: Optional[str] = Field(default=None, description="Okta org base URL override")
    elastic_security_base_url: Optional[str] = Field(default=None, description="Elastic Security Kibana base URL fallback")
    elastic_security_api_key: Optional[str] = Field(default=None, description="Elastic Security API key fallback")
    elastic_security_username: Optional[str] = Field(default=None, description="Elastic Security basic-auth username fallback")
    elastic_security_password: Optional[str] = Field(default=None, description="Elastic Security basic-auth password fallback")
    baserow_api_token: Optional[str] = Field(default=None, description="Baserow API or database token fallback")
    baserow_base_url: str = Field(default="https://api.baserow.io", description="Baserow API base URL")
    supabase_url: Optional[str] = Field(default=None, description="Supabase project URL fallback")
    supabase_service_role_key: Optional[str] = Field(default=None, description="Supabase service role key fallback")
    supabase_api_key: Optional[str] = Field(default=None, description="Supabase anon/API key fallback")
    supabase_base_url: Optional[str] = Field(default=None, description="Supabase REST API base URL override")
    quickbase_hostname: Optional[str] = Field(default=None, description="Quickbase realm hostname fallback")
    quickbase_user_token: Optional[str] = Field(default=None, description="Quickbase user token fallback")
    quickbase_base_url: str = Field(default="https://api.quickbase.com/v1", description="Quickbase API base URL")
    seatable_api_token: Optional[str] = Field(default=None, description="SeaTable API token fallback")
    seatable_base_url: str = Field(default="https://cloud.seatable.io", description="SeaTable API base URL")
    stackby_api_key: Optional[str] = Field(default=None, description="Stackby API key fallback")
    stackby_base_url: str = Field(default="https://stackby.com/api/betav1", description="Stackby API base URL")
    nocodb_api_token: Optional[str] = Field(default=None, description="NocoDB API token fallback")
    nocodb_base_url: str = Field(default="https://app.nocodb.com", description="NocoDB API base URL")
    nocodb_auth_header: str = Field(default="xc-token", description="NocoDB auth header name: xc-token or xc-auth")
    coda_api_token: Optional[str] = Field(default=None, description="Coda API token fallback")
    coda_base_url: str = Field(default="https://coda.io/apis/v1", description="Coda API base URL")
    grist_api_key: Optional[str] = Field(default=None, description="Grist API key fallback")
    grist_base_url: str = Field(default="https://docs.getgrist.com/api", description="Grist API base URL")
    adalo_api_key: Optional[str] = Field(default=None, description="Adalo API key fallback")
    adalo_app_id: Optional[str] = Field(default=None, description="Adalo app ID fallback")
    adalo_base_url: Optional[str] = Field(default=None, description="Adalo app API base URL override")
    bubble_api_token: Optional[str] = Field(default=None, description="Bubble Data API token fallback")
    bubble_app_name: Optional[str] = Field(default=None, description="Bubble app name fallback")
    bubble_environment: str = Field(default="live", description="Bubble environment: live or development")
    bubble_domain: Optional[str] = Field(default=None, description="Bubble self-hosted/custom domain fallback")
    bubble_base_url: Optional[str] = Field(default=None, description="Bubble API base URL override")
    cockpit_base_url: Optional[str] = Field(default=None, description="Cockpit site or API base URL fallback")
    cockpit_access_token: Optional[str] = Field(default=None, description="Cockpit access token fallback")
    kobotoolbox_api_token: Optional[str] = Field(default=None, description="KoBoToolbox API token fallback")
    kobotoolbox_base_url: str = Field(default="https://kf.kobotoolbox.org", description="KoBoToolbox API root URL")
    telegram_api_base_url: str = Field(default="https://api.telegram.org", description="Telegram Bot API base URL")
    whatsapp_access_token: Optional[str] = Field(default=None, description="WhatsApp Business Cloud access token fallback")
    whatsapp_business_account_id: Optional[str] = Field(default=None, description="WhatsApp Business account ID fallback")
    whatsapp_phone_number_id: Optional[str] = Field(default=None, description="WhatsApp sender phone number ID fallback")
    whatsapp_base_url: str = Field(default="https://graph.facebook.com/v19.0", description="WhatsApp Graph API base URL")
    whatsapp_webhook_verify_token: Optional[str] = Field(default=None, description="WhatsApp Cloud webhook verification token")
    whatsapp_app_secret: Optional[str] = Field(default=None, description="Meta app secret for WhatsApp webhook signature verification")
    whatsapp_show_tool_events: bool = Field(default=False, description="Show compact tool-call events in WhatsApp bot replies")
    facebook_access_token: Optional[str] = Field(default=None, description="Facebook Graph API access token fallback")
    facebook_app_secret: Optional[str] = Field(default=None, description="Facebook app secret fallback for appsecret_proof")
    facebook_graph_base_url: str = Field(default="https://graph.facebook.com/v23.0", description="Facebook Graph API base URL")
    linkedin_access_token: Optional[str] = Field(default=None, description="LinkedIn OAuth access token fallback")
    linkedin_base_url: str = Field(default="https://api.linkedin.com", description="LinkedIn API base URL")
    linkedin_api_version: str = Field(default="202604", description="LinkedIn REST API version header")
    twitter_bearer_token: Optional[str] = Field(default=None, description="X/Twitter bearer token fallback")
    twitter_access_token: Optional[str] = Field(default=None, description="X/Twitter OAuth access token fallback")
    twitter_api_base_url: str = Field(default="https://api.twitter.com/2", description="X/Twitter API v2 base URL")
    discord_base_url: str = Field(default="https://discord.com/api/v10", description="Discord REST API base URL")
    embedding_api_key: Optional[str] = Field(
        default=None,
        description="API key for semantic embeddings. Separate from OPENAI_API_KEY so CLIProxy gatekeeper keys do not break embeddings.",
    )
    embedding_base_url: Optional[str] = Field(
        default=None,
        description="Optional OpenAI-compatible base URL for embeddings",
    )
    embedding_model: str = Field(
        default="text-embedding-3-small",
        description="Embedding model name for memory, skill, and tool semantic search (a sentence-transformers id when embedding_provider='local')",
    )
    embedding_provider: str = Field(
        default="openai",
        description="Embedding backend for the memory, skills, and tool-search indexes (shared core/embedding_client.py dispatch): 'openai' (any OpenAI-compatible endpoint, including Voyage), 'cohere' (native v2/embed, e.g. embed-v4.0), 'gemini' (native batchEmbedContents, e.g. gemini-embedding-001), or 'local' (in-process sentence-transformers, e.g. granite, needs the optional local-rag extra). Defaults to 'openai' so existing deployments are unchanged.",
    )
    embedding_dimensions: Optional[int] = Field(
        default=None,
        description="Vector width for the memory index (the sqlite-vec vec0 column width and the accepted embedding length). None keeps the legacy 1536 slot. Set to a model's native or Matryoshka width (1024 for Cohere/Gemini/Voyage, 384 for granite). Changing this on an existing deployment requires re-embedding the memory DB (the vec0 width is fixed at table creation).",
    )
    embedding_input_type: Optional[str] = Field(
        default=None,
        description="Asymmetric query/document prompting scheme for OpenAI-compatible embedders. 'voyage' sends input_type=query for queries and input_type=document for ingested chunks (Voyage models). None for symmetric models (OpenAI text-embedding-3-*). Native cohere/gemini providers handle asymmetry internally and ignore this.",
    )

    # RAG retrieval tuning (native memory index). Defaults track measured-best
    # retrieval: fusion upgraded to RRF, and recency defaults OFF (the recency
    # multiplier demoted older evidence and dragged hybrid below the BM25 floor in
    # eval; turning it off was the single biggest ndcg/MRR lever, see rag_eval).
    rag_fusion_method: str = Field(
        default="rrf",
        description="Hybrid fusion for rag_search: 'rrf' (rank-based, default) or 'weighted' (legacy rank blend)",
    )
    rag_retrieval_mode: str = Field(
        default="hybrid",
        description="Retrieval mode for rag_search: 'hybrid' (BM25 + vector, default) or 'vector' (vector-only). Hybrid is the robust default: if the embedder underperforms or is misconfigured, BM25 still salvages the ranking so RAG stays useful. Vector-only typically scores a little higher with a strong embedder, but returns nothing if embeddings fail.",
    )
    rag_recency_enabled: bool = Field(
        default=False,
        description="Apply a per-chunk_type recency soft-multiplier after fusion so older chunks are gently down-ranked (never filtered). Defaults OFF: eval showed it demotes older evidence and costs roughly 4% ndcg / 8% MRR on the real corpus (it dragged hybrid below the BM25 floor), and reconciliation already handles staleness.",
    )
    rag_prose_priority_enabled: bool = Field(
        default=True,
        description="Rank user/assistant prose above tool-result text: after fusion, demote a chunk by the share of it that is templated tool output.",
    )
    rag_prose_priority_weight: float = Field(
        default=0.4,
        description="Strength of the prose-priority demotion (0 = off, 1 = a 100%-tool chunk loses all score). Applied as score *= 1 - weight * tool_fraction.",
    )
    rag_contextual_enabled: bool = Field(
        default=False,
        description="Contextual Retrieval: prepend an LLM-written context blurb to each chunk before embedding. Big recall win but adds one LLM call per chunk at ingest, so off by default.",
    )
    rag_rerank_enabled: bool = Field(
        default=False,
        description="Rerank rag_search top-N with an LLM listwise rerank. Off by default (adds latency and tokens per search).",
    )
    rag_rerank_top_n: int = Field(
        default=20,
        description="When rag_rerank_enabled, how many fused candidates to rerank before truncating to the requested limit",
    )
    rag_rerank_provider: str = Field(
        default="llm",
        description="Reranker backend used when rag_rerank_enabled. 'llm' (default): listwise rerank via the thread's own model, no extra key. 'voyage' / 'cohere' / 'zeroentropy': managed rerank API (needs rag_rerank_api_key and rag_rerank_model). 'local': a sentence-transformers cross-encoder (needs rag_rerank_model and the optional local-rerank extra; runs on CPU/GPU, fully private).",
    )
    rag_rerank_model: Optional[str] = Field(
        default=None,
        description="Model id for the managed or local reranker, e.g. 'rerank-2.5'/'rerank-2.5-lite' (Voyage), 'zerank-2' (ZeroEntropy), 'rerank-v3.5' (Cohere), or a cross-encoder id for 'local'. Ignored for the 'llm' provider.",
    )
    rag_rerank_api_key: Optional[str] = Field(
        default=None,
        description="API key for the managed reranker (Voyage/Cohere/ZeroEntropy). May equal EMBEDDING_API_KEY when the same vendor powers both embedding and reranking (e.g. Voyage embed + Voyage rerank). Ignored for the 'llm' and 'local' providers.",
    )
    rag_rerank_local_onnx_file: Optional[str] = Field(
        default=None,
        description="Optional ONNX graph file for the 'local' cross-encoder reranker (e.g. 'onnx/model_quint8_avx2.onnx', the int8 build for an avx2-only CPU). None uses the default torch backend.",
    )
    rag_embed_tool_results: bool = Field(
        default=True,
        description="Embed tool-result content into the memory index as first-class 'tool' chunks (retrievable via rag_search) so the agent can recall what tools returned. On by default. Tool-heavy turns produce many near-identical payloads, so tool chunks are deduplicated hard at ingest (canonical-JSON exact hash plus the semantic near-duplicate guard).",
    )
    rag_tool_result_max_chars: int = Field(
        default=2000,
        description="Max characters of a tool result embedded as a 'tool' chunk before truncation. Larger than rag_result_max_chars because JSON payloads carry signal throughout, not just at the start.",
    )
    rag_dedup_enabled: bool = Field(
        default=True,
        description="Suppress near-duplicate rag_search results so twin chunks (overlapping windows, live-vs-flush copies) do not consume several of the top-k slots.",
    )
    rag_dedup_threshold: float = Field(
        default=0.9,
        description="Token-set Jaccard at/above which two rag_search results count as near-duplicates and the lower-scored one is dropped (1 = only identical prose collapses).",
    )
    rag_ingest_dedup_enabled: bool = Field(
        default=True,
        description="At ingest, skip embedding a new conversation chunk when it is a near-duplicate (cosine >= rag_ingest_dedup_threshold) of an existing same-user conversation chunk, so paraphrased or re-embedded content (e.g. memory text echoed back into a turn) does not pile up near-duplicate chunks that crowd the first-stage pool. The exact prose-core hash guard always runs regardless; this is the semantic extension. Does not touch memory chunks (which upsert) or todo chunks.",
    )
    rag_ingest_dedup_threshold: float = Field(
        default=0.97,
        description="Cosine similarity at/above which a new conversation chunk is treated as a near-duplicate of an existing one and skipped at ingest (see rag_ingest_dedup_enabled). High by design (near-verbatim) so legitimately distinct turns about the same topic are not dropped.",
    )
    rag_result_max_chars: int = Field(
        default=1000,
        description="Max characters of each rag_search result snippet before it is truncated and ellipsized.",
    )
    rag_anchor_enabled: bool = Field(
        default=True,
        description="Honor the rag_search 'around' date anchor: softly bias retrieval toward a date the agent inferred from the user's phrasing, without excluding strong matches from other times. When off, 'around' is ignored.",
    )
    rag_anchor_weight: float = Field(
        default=0.5,
        description="RRF weight of the anchor recall branch relative to the vector/BM25 branches (1.0 each). Higher surfaces on-date chunks more strongly; 0.5 keeps the date a guide rather than a ruler.",
    )
    rag_anchor_floor: float = Field(
        default=0.4,
        description="Lower bound of the anchor time-multiplier (0 = a far-off chunk can be fully demoted, 1 = the anchor stops mattering). At 0.4 a strongly-relevant chunk far from the date keeps 40% of its fused score, so the date guides but never filters.",
    )

    # Gemini: the google LLM route's key, plus the DIRECT Google callers (Gemini
    # TTS, image generation), which read it through
    # ``gemini_media_api_key`` so a gateway's key never goes to Google.
    gemini_api_key: Optional[str] = Field(
        default=None,
        description=(
            "Google Gemini API key: the google LLM route, plus Gemini TTS and image "
            "generation unless it holds a gateway key"
        ),
    )
    gemini_direct_api_key: Optional[str] = Field(
        default=None,
        description=(
            "Direct Google Gemini API key for Gemini TTS and image generation; "
            "wins over GEMINI_API_KEY, and is the only "
            "key they use when GEMINI_API_KEY holds a gateway key (a CLIProxy "
            "antigravity route)"
        ),
    )

    # MCP discovery registries
    mcp_registry_url: str = Field(
        default="https://registry.modelcontextprotocol.io",
        description="Base URL of the official MCP registry used by search_mcp/install_mcp_server",
    )
    smithery_api_key: Optional[str] = Field(
        default=None,
        description="Optional Smithery API key; unlocks private/verified listings when set",
    )

    # Database - SQLite by default, PostgreSQL optional for power users
    database_backend: Literal["sqlite", "postgres", "memory"] = Field(
        default="sqlite", description="Database backend: sqlite (default), postgres, or memory"
    )
    sqlite_path: Optional[str] = Field(
        default=None, description="SQLite database path (default: data/nymeria.db)"
    )
    postgres_uri: Optional[str] = Field(
        default=None, description="PostgreSQL connection URI (only if database_backend=postgres)"
    )
    postgres_pool_min_size: int = Field(
        default=1,
        ge=0,
        description="Connections the shared LangGraph checkpointer pool keeps open (postgres backend only)",
    )
    postgres_pool_max_size: int = Field(
        default=10,
        ge=1,
        description="Connection ceiling for the shared LangGraph checkpointer pool (postgres backend only)",
    )

    @property
    def db_path(self) -> Path:
        """Get the SQLite database path."""
        if self.sqlite_path:
            path = Path(self.sqlite_path).expanduser()
            if path.is_absolute():
                return path
            return self.project_root / path
        return self.data_dir / "nymeria.db"

    # User Timezone
    user_timezone: str = Field(
        default=DEFAULT_USER_TIMEZONE,
        description="IANA timezone for the user (e.g., 'America/New_York', 'Europe/London')"
    )

    # Scheduler Configuration
    ticker_poll_interval: int = Field(
        default=5,
        ge=1,
        le=60,
        description="Seconds between ticker polls for due tasks"
    )
    max_concurrent_autonomous: int = Field(
        default=5,
        ge=0,
        description="Max concurrent autonomous tasks (0 = unlimited)"
    )
    # Interactive admission control (backlog #83): global ceiling on
    # concurrent interactive turns in the API process. 0 keeps the feature
    # off (no behavior change for existing deployments); at the ceiling a
    # chat request waits up to interactive_admission_wait_seconds for a slot
    # and is then shed with 429 + Retry-After. Enforcement lives in
    # core/interactive_admission.py.
    max_concurrent_interactive: int = Field(
        default=0,
        ge=0,
        description="Max concurrent interactive chat turns across all users (0 = unlimited)"
    )
    interactive_admission_wait_seconds: float = Field(
        default=10.0,
        ge=0.0,
        le=120.0,
        description=(
            "Seconds an over-capacity interactive chat request may wait for "
            "a free turn slot before it is rejected with 429 (0 = reject "
            "immediately; only meaningful when max_concurrent_interactive > 0)"
        ),
    )
    scheduler_missed_work_policy: Literal["run", "ask"] = Field(
        default="run",
        description=(
            "Startup policy for scheduled TODOs that became due while the "
            "scheduler was offline: run immediately, or ask by holding them "
            "until an admin releases missed work."
        ),
    )
    scheduler_active_execution_stale_minutes: int = Field(
        default=1440,
        ge=1,
        le=10080,
        description=(
            "Minutes before an active scheduled TODO execution marker is "
            "considered stale after an interrupted scheduler process."
        ),
    )
    scheduler_failure_alert_after: int = Field(
        default=2,
        ge=0,
        le=100,
        description=(
            "Consecutive failed occurrences of a recurring scheduled TODO "
            "before the owner is alerted once (in-app plus external "
            "notification destinations). 0 disables the alert."
        ),
    )
    scheduler_failure_pause_after: int = Field(
        default=5,
        ge=0,
        le=1000,
        description=(
            "Consecutive failed occurrences of a recurring scheduled TODO "
            "before its schedule is auto-paused with a resumable marker "
            "(recurrence is kept; rescheduling resumes it). 0 disables "
            "auto-pause."
        ),
    )
    scheduler_skip_alert_after: int = Field(
        default=1,
        ge=0,
        le=1000,
        description=(
            "Scheduled occurrences one late run of a recurring TODO must "
            "have let pass unrun before the owner is alerted (in-app plus "
            "external notification destinations). 0 disables the alert; "
            "the task_skipped activity row is always written."
        ),
    )
    scheduler_skip_alert_cooldown_minutes: int = Field(
        default=1440,
        ge=0,
        le=10080,
        description=(
            "Minimum minutes between skipped-occurrence alerts for one "
            "recurring TODO, so a series that keeps overrunning its "
            "interval or a restart-heavy host alerts at most this often. "
            "0 alerts on every qualifying late run."
        ),
    )
    scheduler_run_stuck_alert_minutes: int = Field(
        default=60,
        ge=0,
        le=10080,
        description=(
            "Minutes a scheduled TODO's run may go on before it is reported "
            "once as possibly stuck (a WARNING, a task_skipped activity row "
            "and an owner alert): nothing times a run out, and while it "
            "runs its TODO does not run again. 0 disables the report."
        ),
    )
    trigger_failure_alert_after: int = Field(
        default=2,
        ge=0,
        le=100,
        description=(
            "Consecutive failed ACTION fires of a trigger before the owner is "
            "alerted once. Deliberately separate from the scheduler keys "
            "above: a trigger's failures accrue per event batch, not per "
            "time slot, so the two policies run on different clocks. 0 "
            "disables the alert."
        ),
    )
    trigger_failure_pause_after: int = Field(
        default=5,
        ge=0,
        le=1000,
        description=(
            "Consecutive failed ACTION fires of a trigger before it is "
            "auto-paused, stopping both its polling and its webhook fires "
            "until it is resumed (/triggers resume). Source-check failures "
            "never auto-pause a trigger; they back off and self-heal. 0 "
            "disables auto-pause."
        ),
    )
    trigger_failure_alert_cooldown_minutes: int = Field(
        default=180,
        ge=0,
        le=10080,
        description=(
            "Minimum minutes between action-failure ALERTS for one trigger. "
            "A flapping trigger (fails, succeeds, fails) resets its streak "
            "every time and so never reaches the pause threshold, which "
            "without this would alert once per episode forever. The PAUSE "
            "alert is never suppressed. 0 disables the cooldown."
        ),
    )
    trigger_busy_alert_after_minutes: int = Field(
        default=30,
        ge=0,
        le=10080,
        description=(
            "Minutes a trigger may keep finding its thread busy (every fire "
            "deferred because the thread's lock could not be taken) before "
            "the owner is alerted once, naming the busy thread. A deferral "
            "is not an action failure: it counts toward no threshold and "
            "never auto-pauses. The run ends with the next fire that "
            "actually runs, or a resume. 0 disables the alert."
        ),
    )
    # Context Management Settings
    context_management: Literal["auto_compact", "sliding_window", "none"] = Field(
        default="auto_compact",
        description="Strategy: auto_compact (default), sliding_window (legacy), none"
    )
    compact_threshold: float = Field(
        default=0.8,
        ge=0.05,
        le=0.95,
        description="Trigger auto-compact at this percentage of context window (used when compact_threshold_mode='percentage')"
    )
    compact_threshold_mode: Literal["percentage", "tokens"] = Field(
        default="tokens",
        description="Whether auto-compact trigger uses 'percentage' of context window or an absolute 'tokens' count"
    )
    compact_threshold_tokens: int = Field(
        default=200_000,
        ge=1_000,
        le=2_000_000,
        description="Trigger auto-compact when input tokens reach this absolute count (used when compact_threshold_mode='tokens'); clamped at runtime to the model's usable window (context limit minus the configured or discovered output cap, else 20% of it)"
    )
    compact_keep_messages: int = Field(
        default=4,
        ge=2,
        le=20,
        description="Minimum messages before compaction is allowed (summary replaces all)"
    )
    # Idle compaction: when a turn ends with the context at or above the size
    # floor and the thread then sits idle, compact it in the background while
    # the provider's prompt-cache prefix is still warm, so the next prompt
    # does not re-write the whole context at full uncached price. The floor
    # is an absolute token count or a percent of the auto-compact trigger
    # (idle_compact_min_mode). Timing is the fixed idle delay, or, with
    # idle_compact_cache_aware, shortly before the cache lifetime the
    # provider reported for the thread's last request runs out.
    idle_compact_enabled: bool = Field(
        default=False,
        description="Compact a large idle thread in the background while its prompt cache is still warm (opt-in)"
    )
    idle_compact_after_seconds: int = Field(
        default=210,
        ge=30,
        le=3600,
        description="Idle seconds after a turn before idle compaction fires (default sits inside a 5-minute prompt-cache lifetime)"
    )
    idle_compact_min_mode: Literal["tokens", "percentage"] = Field(
        default="tokens",
        description="Whether the idle-compaction size floor is an absolute 'tokens' count or a 'percentage' of the auto-compact trigger"
    )
    idle_compact_min_tokens: int = Field(
        default=100_000,
        ge=1_000,
        le=2_000_000,
        description="Idle-compact only when the context holds at least this many tokens (idle_compact_min_mode='tokens'); never above the auto-compact trigger"
    )
    idle_compact_min_pct: int = Field(
        default=85,
        ge=10,
        le=100,
        description="Idle-compact only when the context is at least this percent of the auto-compact trigger (idle_compact_min_mode='percentage')"
    )
    idle_compact_cache_aware: bool = Field(
        default=False,
        description="EXPERIMENTAL: time idle compaction off the prompt-cache lifetime the provider reported (just before it expires); falls back to idle_compact_after_seconds when no lifetime is reported"
    )
    # Legacy sliding window (renamed for clarity)
    sliding_window_cycles: int = Field(
        default=5,
        ge=1,
        le=50,
        description="Legacy: cycles to keep when using sliding_window mode"
    )

    # Concurrency
    lock_timeout: int = Field(
        default=120,
        ge=30,
        le=600,
        description="Seconds to wait for per-thread lock before timing out"
    )
    default_executor_max_workers: int = Field(
        default=32,
        ge=8,
        le=256,
        description=(
            "Worker-thread ceiling for the asyncio default executor in the "
            "API process (all to_thread/run_in_executor(None) blocking work)"
        ),
    )
    checkpoint_executor_max_workers: int = Field(
        default=8,
        ge=1,
        le=64,
        description=(
            "Worker-thread ceiling for the dedicated LangGraph checkpoint "
            "I/O executor; keep at or below POSTGRES_POOL_MAX_SIZE on the "
            "postgres backend so checkpoint threads never queue on connections"
        ),
    )
    tool_timeout: int = Field(
        default=300,
        ge=30,
        le=900,
        description="Max seconds a single tool/agent invocation can run before being terminated (default 5 minutes)"
    )
    callable_wait_max_seconds: int = Field(
        default=600,
        ge=30,
        le=21600,
        description=(
            "Per-call ceiling on an inline wait for another thread's reply "
            "(a callable tool's wait_seconds, wait_for_reply's timeout_seconds, "
            "spawn_thread's wait_seconds). Waits are chainable; the tool-node "
            "kill for a waiting call is the clamped wait plus 60 s, independent "
            "of tool_timeout."
        ),
    )
    tool_output_max_chars: int = Field(
        default=100000,
        ge=1000,
        le=2000000,
        description="Maximum characters stored for a single tool result; oversized results keep head and tail with a truncation marker"
    )
    tool_timing_in_results: bool = Field(
        default=False,
        description=(
            "Append each tool result's server-measured duration (e.g. "
            "\"[Duration: 3.4s]\") to the result text the model sees. Off by "
            "default; when on it costs a few tokens per tool call and gives "
            "the agent execution-time context."
        ),
    )
    bash_env_passthrough: str = Field(
        default="",
        description=(
            "Comma-separated extra environment variable NAMES to expose to the "
            "bash_execute and powershell_execute tools beyond their base allowlist "
            "(PATH, HOME, LANG, LC_ALL, TMPDIR). Both otherwise run with a scrubbed "
            "environment so the API process's secrets (DB/Redis passwords, "
            "provider API keys, service tokens) never leak into command output "
            "or LLM context. Add names here (e.g. 'GH_TOKEN,AWS_PROFILE') only "
            "if a command genuinely needs them. Names are case-sensitive and "
            "matched exactly; unknown names are ignored."
        ),
    )

    exec_sandbox_enabled: bool = Field(
        default=True,
        description=(
            "Confine commands the agent runs to a Landlock filesystem sandbox "
            "(Linux only). The sandbox subtracts rather than allowlists: a "
            "command reaches everything it did before except /proc, which is "
            "what stops a shell reading the deployment's secrets out of the "
            "process environment. The credential stores under the data dir are "
            "denied too WHERE THEY SIT OUTSIDE the working tree, as they do on "
            "the Docker deployment; where they sit inside it (a source "
            "checkout, whose data dir is under the project root) they stay "
            "readable, because denying a path there would stop commands "
            "reading files they had just written. Move the data dir outside "
            "the working tree to have them denied, and see the startup log "
            "line naming what was left reachable. The dotenv files are never "
            "denied: they live in the project root by construction, so they "
            "fall under the same rule. Costs about 0.1s per call, the "
            "process-table tools (ps, top, and pgrep/pkill, which return empty "
            "rather than erroring), and anything needing privilege (sudo, "
            "ping, mount), because Landlock requires the kernel's no_new_privs "
            "flag. Ignored where the kernel cannot enforce it (non-Linux, or "
            "Landlock absent): commands run unsandboxed with one warning at "
            "startup."
        ),
    )

    # Claude Code bridge (the claude_code tool). When NYMERIA_CLAUDE_CODE_URL is
    # set the tool relays runs to a host-side runner service (where the repo and
    # real Claude Code auth live); unset, it runs Claude Code locally in-process
    # (slim / desktop). The runner is the policy boundary: it re-resolves the
    # working-directory allowlist and run config from its own host environment.
    nymeria_claude_code_url: Optional[str] = Field(
        default=None,
        description="Base URL of the host Claude Code runner. Unset = run Claude Code locally in-process.",
    )
    nymeria_claude_code_token: Optional[str] = Field(
        default=None,
        description="Bearer token shared between the claude_code tool and the runner service.",
    )
    nymeria_claude_code_roots: Optional[str] = Field(
        default=None,
        description="Allowed working-directory roots for claude_code (os.pathsep or comma separated). Empty = project root only.",
    )
    nymeria_claude_code_model: Optional[str] = Field(
        default=None,
        description="Model alias/id Claude Code runs with (e.g. opus). None = Claude Code's own default.",
    )
    nymeria_claude_code_fallback_model: Optional[str] = Field(
        default=None,
        description="Fallback model for Claude Code when the primary is unavailable.",
    )
    nymeria_claude_code_max_turns: Optional[int] = Field(
        default=None,
        ge=1,
        le=1000,
        description="Cap on Claude Code ReAct turns per run. None = no explicit cap (budget/timeout still apply).",
    )
    nymeria_claude_code_max_budget_usd: Optional[float] = Field(
        default=None,
        ge=0,
        description="Per-run USD budget cap for Claude Code. None = no cap (subscription auth bills $0).",
    )
    nymeria_claude_code_disallowed_tools: Optional[str] = Field(
        default=None,
        description="Override the hard Claude Code deny list (os.pathsep or comma separated rule specs). None = built-in defaults (rm, git push, sudo, ...).",
    )
    nymeria_claude_code_bare: bool = Field(
        default=False,
        description="Run Claude Code with --bare (skips hooks/CLAUDE.md; forces ANTHROPIC_API_KEY auth instead of OAuth/keychain).",
    )
    nymeria_claude_code_default_mode: str = Field(
        default="dontAsk",
        description="Default Claude Code permission mode when the agent does not pass one (default/plan/acceptEdits/dontAsk/auto/bypass).",
    )
    nymeria_claude_code_block_seconds: Optional[int] = Field(
        default=None,
        ge=0,
        le=900,
        description="Max seconds the claude_code tool blocks inline before detaching a long run to the background. None = derive from tool_timeout.",
    )
    nymeria_mcp_chat_wait_seconds: Optional[int] = Field(
        default=None,
        ge=1,
        le=3600,
        description="Default seconds the MCP chat tool waits on mode='ask' before returning a partial transcript plus a resume token. None = derive from tool_timeout, the bound an in-process tool call has. The MCP client's transport timeout must exceed whatever is in play.",
    )
    nymeria_claude_code_max_concurrency: int = Field(
        default=2,
        ge=1,
        le=64,
        description="Max concurrent Claude Code runs the host runner executes at once. Bounds host memory under bursts of parallel runs.",
    )
    nymeria_claude_code_allowed_models: Optional[str] = Field(
        default=None,
        description="Allowlist of models a per-thread override may request on the runner (os.pathsep or comma separated). None = accept any requested model (budget caps still apply).",
    )

    global_memory_char_limit: int = Field(
        default=22_000,
        ge=1,
        le=2000000,
        description="Maximum persisted characters across a user's global (profile) memories"
    )
    thread_memory_char_limit: int = Field(
        default=42_000,
        ge=1,
        le=2000000,
        description="Default maximum characters in a thread's notepad; a thread can override its own"
    )
    team_memory_char_limit: int = Field(
        default=32_000,
        ge=1,
        le=2000000,
        description="Maximum persisted characters across one team's shared memories"
    )
    memory_max_entries: int = Field(
        default=1000,
        ge=1,
        le=10000,
        description="Maximum number of global key-value memories per user, and of shared memories per team"
    )
    memory_value_max_chars: int = Field(
        default=1000,
        ge=50,
        le=100000,
        description="Maximum characters stored per global memory value; longer values are truncated"
    )
    agent_max_iterations: int = Field(
        default=500,
        ge=10,
        le=10000,
        description="Maximum agent loop iterations per turn (safety backstop; callable threads use their own per-thread cap)"
    )

    # Watchdog/TODO Configuration
    watchdog_enabled: bool = Field(
        default=True,
        description="Enable watchdog to monitor TODO staleness"
    )
    watchdog_interval_minutes: int = Field(
        default=5,
        ge=1,
        le=60,
        description="Minutes between watchdog checks for stale TODOs"
    )
    todo_staleness_minutes: int = Field(
        default=20,
        ge=5,
        le=1440,
        description="Minutes without update before a TODO is considered stale"
    )
    todo_auto_archive_days: int = Field(
        default=7,
        ge=1,
        le=30,
        description="Days after completion before TODOs are auto-archived"
    )
    activity_retention_hours: int = Field(
        default=12,
        ge=1,
        le=168,
        description="Hours to retain activity log entries (1-168)"
    )
    active_threads_window_minutes: int = Field(
        default=60,
        ge=1,
        le=1440,
        description="How recently a thread must have run a turn for a client's 'Active threads' figure to count it (1-1440 minutes); bounded by the activity log's retention"
    )

    # Dreaming defaults. Global fallbacks for the per-thread DreamingConfig
    # gating fields: a thread that leaves a field blank inherits the value here,
    # resolved live at dream time. Dreaming itself stays opt-in per thread.
    dream_default_min_interval_hours: int = Field(
        default=6,
        ge=1,
        le=168,
        description="Default shortest gap between dreams when a thread does not override it"
    )
    dream_default_min_idle_minutes: int = Field(
        default=30,
        ge=5,
        le=10080,
        description="Default idle time before a dream may start when a thread does not override it"
    )
    dream_default_min_turns_since_last: int = Field(
        default=10,
        ge=1,
        le=10000,
        description="Default new user turns required since the last dream when a thread does not override it"
    )
    dream_default_model: Optional[str] = Field(
        default=None,
        description="Default model for dream turns when a thread does not override it (blank uses the global LLM model)"
    )

    # Server Configuration
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000)
    nymeria_debug: bool = Field(
        default=False,
        description="Enable debug-only server behavior such as FastAPI documentation routes",
    )
    nymeria_api_docs: bool = Field(
        default=False,
        description="Expose FastAPI Swagger, ReDoc, and OpenAPI schema routes",
    )

    @property
    def api_docs_enabled(self) -> bool:
        """Return whether interactive API docs/schema routes should be exposed."""
        return self.nymeria_debug or self.nymeria_api_docs

    # Log file rotation (used by all modes for the persistent file handler)
    service_log_file: str = Field(
        default="service.log",
        description=(
            "Rotating log filename for the api/slim process; other run.py "
            "subcommands derive their own from it (worker.log, telegram.log, ...)"
        ),
    )
    service_log_max_bytes: int = Field(
        default=10 * 1024 * 1024,  # 10MB
        description="Max log file size before rotation"
    )
    service_log_backup_count: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Number of backup log files to keep"
    )

    # Voice / TTS Configuration
    tts_provider: Literal["none", "openai", "kokoro", "qwen3", "gemini", "cartesia", "elevenlabs", "edge"] = Field(  # type: ignore[assignment]
        default="none",
        description=(
            "TTS provider: none, openai, kokoro (local CPU or speaches sidecar), "
            "qwen3 (local GPU sidecar), gemini, cartesia, elevenlabs, edge (free, keyless)"
        ),
    )
    tts_base_url: Optional[str] = Field(
        default=None,
        description=(
            "TTS API base URL. For kokoro: unset runs in-process "
            "(nymeriaos[voice-local]); set it to use a speaches sidecar"
        )
    )
    tts_api_key: Optional[str] = Field(
        default=None, description="TTS API key (the openai provider falls back to OPENAI_DIRECT_API_KEY, else OPENAI_API_KEY unless it holds a gateway key)"
    )
    tts_model: Optional[str] = Field(
        default=None,
        description="TTS model name (per-provider default when unset, e.g. gpt-4o-mini-tts for openai)",
    )
    tts_voice: Optional[str] = Field(
        default=None,
        description="TTS voice identifier (per-provider default when unset; Cartesia requires a voice UUID)",
    )
    tts_output_format: str = Field(default="mp3", description="TTS output format: mp3, wav, opus, aac")
    tts_speed: float = Field(default=1.0, ge=0.25, le=4.0, description="TTS playback speed")

    # Voice / STT Configuration
    stt_provider: Literal["none", "openai", "groq", "faster-whisper"] = Field(
        default="none", description="STT provider: none, openai, groq, faster-whisper (local CPU or speaches sidecar)"
    )
    stt_base_url: Optional[str] = Field(
        default=None,
        description=(
            "STT API base URL. For faster-whisper: unset runs in-process "
            "(nymeriaos[voice-local]); set it to use a speaches sidecar"
        )
    )
    stt_api_key: Optional[str] = Field(
        default=None, description="STT API key (the openai provider falls back to OPENAI_DIRECT_API_KEY, else OPENAI_API_KEY unless it holds a gateway key; Groq also reads GROQ_API_KEY)"
    )
    stt_model: Optional[str] = Field(
        default=None,
        description=(
            "STT model name (per-provider default when unset: gpt-4o-mini-transcribe "
            "for openai, whisper-large-v3-turbo for groq, small for local faster-whisper)"
        ),
    )
    stt_language: Optional[str] = Field(
        default=None, description="STT language hint (ISO 639-1, e.g., 'en')"
    )
    groq_api_key: Optional[str] = Field(
        default=None,
        description="Groq API key (Groq STT; the LLM provider registry reads the same env var)",
    )

    # Voice default thread
    voice_default_thread_id: Optional[str] = Field(
        default=None,
        description="Default thread ID for voice/watch interactions (uses 'watch-default' if not set)"
    )

    # FCM Push Notifications
    fcm_enabled: bool = Field(default=False, description="Enable FCM push notifications to registered devices")
    fcm_credentials_json: Optional[str] = Field(
        default=None, description="Path to Firebase service account JSON file"
    )

    # Logging
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO")
    audit_log_enabled: bool = Field(default=True)

    # HTTP tool egress policy. Internal/private/link-local/metadata targets are
    # blocked by default; add exact host or host:port entries only when Nymeria
    # should intentionally reach local/self-hosted HTTP services.
    http_internal_allowlist: str = Field(
        default="",
        description="Comma-separated exact internal HTTP hosts or host:port pairs allowed for HTTP tools",
    )
    http_domain_allowlist: str = Field(
        default="",
        description="Optional comma-separated public domain allowlist for HTTP tools",
    )
    http_domain_blocklist: str = Field(
        default="",
        description="Comma-separated public domain blocklist for HTTP tools",
    )
    http_max_redirects: int = Field(
        default=5,
        ge=0,
        le=20,
        description="Maximum redirects followed by HTTP tools",
    )
    http_allow_https_to_http_redirect: bool = Field(
        default=False,
        description="Allow HTTP tools to follow redirects from HTTPS to HTTP",
    )

    # Paths
    @property
    def project_root(self) -> Path:
        """Get the project root directory."""
        return PROJECT_ROOT

    @property
    def data_dir(self) -> Path:
        """
        Get the data directory.

        Uses nymeria_data_dir if set (for Docker volumes), otherwise falls back
        to project_root/data for local development.
        """
        if self.nymeria_data_dir:
            path = Path(self.nymeria_data_dir).expanduser()
            if path.is_absolute():
                return path
            return self.project_root / path
        return self.project_root / "data"

    @property
    def soul_path(self) -> Path:
        """Get the path to the packaged soul.md system prompt (shipped default)."""
        return PACKAGE_ROOT / "config" / "soul.md"

    @property
    def system_prompt_override_path(self) -> Path:
        """Get the path to the user-editable system-prompt override.

        Lives in the (writable, gitignored) data dir so the packaged soul.md is
        never mutated. When this file exists and is non-empty, load_soul() uses
        it instead of soul.md; deleting it restores the shipped default.
        """
        return self.data_dir / "system_prompt.md"

    @property
    def dream_prompt_path(self) -> Path:
        """Get the path to the packaged dream-cycle system prompt (shipped default)."""
        return PACKAGE_ROOT / "config" / "dream_prompt.md"

    @property
    def dream_prompt_override_path(self) -> Path:
        """Path to the user-editable dream system-prompt override.

        Mirrors system_prompt_override_path: lives in the writable data dir so the
        packaged dream_prompt.md is never mutated. Non-empty override wins; deleting
        it restores the shipped default. This is the global default that a thread's
        per-thread DreamingConfig.system_prompt can in turn override.
        """
        return self.data_dir / "dream_prompt.md"

    @property
    def dream_kickoff_path(self) -> Path:
        """Get the path to the packaged dream kickoff prompt (shipped default).

        The kickoff is the first user message sent to the dreaming thread; it is a
        template with {parent_thread_id} and {parent_instructions} placeholders.
        """
        return PACKAGE_ROOT / "config" / "dream_kickoff.md"

    @property
    def dream_kickoff_override_path(self) -> Path:
        """Path to the user-editable dream kickoff override (data dir)."""
        return self.data_dir / "dream_kickoff.md"

    @property
    def logs_dir(self) -> Path:
        """Get the logs directory."""
        return self.data_dir / "logs"

    @property
    def users_dir(self) -> Path:
        """Get the users directory for profile storage."""
        return self.data_dir / "users"

    @property
    def backups_dir(self) -> Path:
        """Get the backups directory for self-modification."""
        return self.data_dir / "backups"

    @property
    def snapshots_dir(self) -> Path:
        """Directory user-data snapshot artifacts are written to.

        Distinct from backups_dir, which belongs to the self-modification
        source-file rollback system.
        """
        if self.nymeria_snapshots_dir:
            path = Path(self.nymeria_snapshots_dir).expanduser()
            if path.is_absolute():
                return path
            return self.project_root / path
        return self.data_dir / "snapshots"

    @property
    def custom_tools_dir(self) -> Path:
        """Get the custom tools directory."""
        return self.data_dir / "custom_tools"

    @property
    def mcp_servers_dir(self) -> Path:
        """Get the MCP servers configuration directory."""
        return self.data_dir / "mcp_servers"

    @property
    def skills_dir(self) -> Path:
        """Get the Agent Skills data directory (user-installed + global skills)."""
        return self.data_dir / "skills"

    @property
    def bundled_skills_dir(self) -> Path:
        """Get the repo-bundled skills directory (ships with Nymeria)."""
        return PACKAGE_ROOT / "skills_bundled"

    @property
    def bundled_hooks_dir(self) -> Path:
        """Get the repo-bundled hook-template directory (ships with Nymeria)."""
        return PACKAGE_ROOT / "hooks_bundled"

    @property
    def bundled_workflows_dir(self) -> Path:
        """Get the repo-bundled workflow-template directory (ships with Nymeria)."""
        return PACKAGE_ROOT / "workflows_bundled"

    @property
    def cors_origins_list(self) -> List[str]:
        """Get CORS origins as a list."""
        if self.cors_origins == "*":
            return ["*"]
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    def get_api_key_for_provider(self) -> Optional[str]:
        """Get the API key for the configured LLM provider."""
        provider = normalize_llm_provider(self.llm_provider)
        if provider == "anthropic":
            if self.llm_base_url:
                return self.anthropic_api_key
            return self.anthropic_direct_api_key or self.anthropic_api_key

        return resolve_provider_api_key(provider, settings=self)

    def gemini_key_is_gateway_owned(self) -> bool:
        """True when ``gemini_api_key`` holds a gateway's key rather than Google's.

        GEMINI_API_KEY is the google LLM route's key slot, so a CLIProxy
        antigravity route (apply-route, the wizard branch, the GUI) writes the
        proxy-local gatekeeper there. Google rejects that key, and sending it is
        handing a deployment secret to a third party, so the direct callers
        must skip it. Two signals, either suffices: the ``cpx-`` shape every
        minted gatekeeper has (the embedding guard's precedent), and a google
        route with a base URL off Google's own hosts, which is the rule
        ``get_api_key_for_provider`` applies to anthropic (a configured base
        URL means the slot feeds that gateway). Google's own OpenAI-compatible
        shim lives on googleapis.com, so a real key routed there still counts.
        """
        key = (self.gemini_api_key or "").strip()
        if not key:
            return False
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

        if looks_like_cliproxy_gatekeeper_key(key):
            return True
        return self._llm_route_is_gateway("google", is_google_api_host)

    def _llm_route_is_gateway(
        self, provider: str, is_vendor_host: Callable[[str], bool]
    ) -> bool:
        """True when the global ``provider`` route's base URL is off the
        vendor's own hosts, so that provider's key slot feeds a gateway (a
        proxy, a local server, a third party) whatever it holds right now."""
        if normalize_llm_provider(self.llm_provider) != provider:
            return False
        base_url = (self.llm_base_url or "").strip()
        return bool(base_url) and not is_vendor_host(base_url)

    @property
    def gemini_media_api_key(self) -> Optional[str]:
        """The key for DIRECT Google calls: Gemini TTS and image generation.

        GEMINI_DIRECT_API_KEY first, else GEMINI_API_KEY unless it holds a
        gateway's key (``gemini_key_is_gateway_owned``). The LLM route never
        reads this: it keeps GEMINI_API_KEY, which is the gateway's key there.
        """
        direct = (self.gemini_direct_api_key or "").strip()
        if direct and not self._gemini_direct_key_is_gatekeeper():
            return direct
        if self.gemini_key_is_gateway_owned():
            return None
        return (self.gemini_api_key or "").strip() or None

    def _gemini_direct_key_is_gatekeeper(self) -> bool:
        """True when a CLIProxy gatekeeper was pasted into the direct slot.

        The runtime hint says "set GEMINI_DIRECT_API_KEY" beside a ``cpx-``
        GEMINI_API_KEY line, so copying that line over is the likely mistake;
        the direct slot is screened like the other one rather than trusted.
        """
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

        return looks_like_cliproxy_gatekeeper_key(self.gemini_direct_api_key or "")

    def gemini_media_key_hint(self) -> str:
        """What to set when ``gemini_media_api_key`` is empty, for error text."""
        if self._gemini_direct_key_is_gatekeeper():
            return (
                "GEMINI_DIRECT_API_KEY to a real Google key (it holds a CLIProxy "
                "gateway key, which Google does not accept)"
            )
        if self.gemini_key_is_gateway_owned():
            return (
                "GEMINI_DIRECT_API_KEY (GEMINI_API_KEY holds this deployment's "
                "LLM gateway key, which Google does not accept)"
            )
        if self._llm_route_is_gateway("google", is_google_api_host):
            # Empty slot on a gateway route: "set GEMINI_API_KEY" would put a
            # real key where the gateway, not Google, receives it.
            return (
                "GEMINI_DIRECT_API_KEY (the google LLM route goes through a "
                "gateway, which owns GEMINI_API_KEY)"
            )
        return "GEMINI_API_KEY"

    def openai_key_is_gateway_owned(self) -> bool:
        """True when ``openai_api_key`` holds a gateway's key rather than OpenAI's.

        The OpenAI twin of ``gemini_key_is_gateway_owned`` (#428). A CLIProxy
        codex, gemini-cli, kimi or grok route writes the proxy's gatekeeper
        into OPENAI_API_KEY, and only the ``openai`` provider reads that slot,
        so an openai route with a base URL off OpenAI's own hosts feeds the
        slot to that gateway (a local server, a proxy, a third party). Direct
        OpenAI callers must skip it either way: OpenAI rejects the key, and
        sending it hands a secret to a party it does not belong to. The cost
        of the broad rule is a forwarding proxy that carries a real OpenAI key:
        its media calls ask for OPENAI_DIRECT_API_KEY rather than guessing.
        """
        key = (self.openai_api_key or "").strip()
        if not key:
            return False
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

        if looks_like_cliproxy_gatekeeper_key(key):
            return True
        return self._llm_route_is_gateway("openai", is_openai_api_host)

    @property
    def openai_media_api_key(self) -> Optional[str]:
        """The key for DIRECT OpenAI calls: image generation, TTS and STT.

        OPENAI_DIRECT_API_KEY first, else OPENAI_API_KEY unless it holds a
        gateway's key (``openai_key_is_gateway_owned``). The LLM route never
        reads this: it keeps OPENAI_API_KEY, which is the gateway's key there.
        """
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

        direct = (self.openai_direct_api_key or "").strip()
        if direct and not looks_like_cliproxy_gatekeeper_key(direct):
            return direct
        if self.openai_key_is_gateway_owned():
            return None
        return (self.openai_api_key or "").strip() or None

    def openai_media_key_hint(self) -> str:
        """What to set when ``openai_media_api_key`` is empty, for error text."""
        from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

        if looks_like_cliproxy_gatekeeper_key(self.openai_direct_api_key or ""):
            return (
                "OPENAI_DIRECT_API_KEY to a real OpenAI key (it holds a CLIProxy "
                "gateway key, which OpenAI does not accept)"
            )
        if self.openai_key_is_gateway_owned():
            return (
                "OPENAI_DIRECT_API_KEY (OPENAI_API_KEY holds this deployment's "
                "LLM gateway key, which OpenAI does not accept)"
            )
        if self._llm_route_is_gateway("openai", is_openai_api_host):
            # Empty slot on a gateway route: "set OPENAI_API_KEY" would put a
            # real key where the gateway, not OpenAI, receives it.
            return (
                "OPENAI_DIRECT_API_KEY (the openai LLM route goes through a "
                "gateway, which owns OPENAI_API_KEY)"
            )
        return "OPENAI_API_KEY"

    def load_soul(self) -> str:
        """Load the base system prompt.

        Precedence: a non-empty user override (system_prompt_override_path) wins,
        otherwise the packaged soul.md, otherwise a minimal fallback.
        """
        override_path = self.system_prompt_override_path
        if override_path.exists():
            override_text = override_path.read_text(encoding="utf-8").strip()
            if override_text:
                return override_text
        if self.soul_path.exists():
            return self.soul_path.read_text(encoding="utf-8")
        return "You are Nymeria, a helpful AI assistant."

    def load_dream_prompt(self) -> str:
        """Load the dream-cycle system prompt (global default).

        Precedence: a non-empty data-dir override wins, otherwise the packaged
        dream_prompt.md, otherwise a minimal fallback. A thread's per-thread
        DreamingConfig.system_prompt (resolved in invoke_dream) overrides this.
        """
        override_path = self.dream_prompt_override_path
        if override_path.exists():
            override_text = override_path.read_text(encoding="utf-8").strip()
            if override_text:
                return override_text
        if self.dream_prompt_path.exists():
            return self.dream_prompt_path.read_text(encoding="utf-8")
        return (
            "You are in a dream cycle. Read the parent thread's memory and "
            "instructions, prune what's stale, tweak instructions if patterns "
            "have emerged, and schedule TODOs only when justified."
        )

    def load_dream_kickoff_prompt(self) -> str:
        """Load the dream kickoff prompt template (global default).

        Same precedence as load_dream_prompt: data-dir override, then the packaged
        dream_kickoff.md, then a hardcoded fallback. The returned text is a template
        with {parent_thread_id} and {parent_instructions} placeholders that
        _build_initial_prompt substitutes. A thread's per-thread
        DreamingConfig.kickoff_prompt (resolved in invoke_dream) overrides this.
        """
        override_path = self.dream_kickoff_override_path
        if override_path.exists():
            override_text = override_path.read_text(encoding="utf-8").strip()
            if override_text:
                return override_text
        if self.dream_kickoff_path.exists():
            return self.dream_kickoff_path.read_text(encoding="utf-8")
        return (
            "[Dream cycle starting]\n"
            "parent_thread_id: {parent_thread_id}\n\n"
            "Current parent instructions (verbatim, may be empty):\n"
            "----- BEGIN INSTRUCTIONS -----\n"
            "{parent_instructions}\n"
            "----- END INSTRUCTIONS -----\n\n"
            "Begin the cycle. Phase 1: orient. Read memory before acting."
        )

    def validate_runtime(self, *, server_process: bool = True) -> Tuple[List[str], List[str]]:
        """
        Validate runtime configuration settings.

        Args:
            server_process: False for a thin client (the MCP server, the chat
                bots). Those relay to the API and deliberately run without the
                server's LLM key, search backends, vault key, and embedder, so
                warning about any of them there is a false alarm that tells a
                correctly configured stack to change something.

        Returns:
            Tuple of (errors, warnings) lists.
            - errors: Critical issues that prevent startup
            - warnings: Non-critical issues that should be noted
        """
        errors: List[str] = []
        warnings: List[str] = []

        # NYMERIA_API_KEY is retired — authentication uses per-user account
        # tokens minted via ``python run.py users add``. The bootstrap admin
        # token is written to data/BOOTSTRAP_TOKEN.txt on first run. See
        # docs/agent-systems/accounts.md.
        #
        # Internal callers (bots, ticker, watchdog, slash_command, triggers)
        # need NYMERIA_SERVICE_TOKEN to call the API with X-Nymeria-Act-As.
        if not self.nymeria_service_token:
            warnings.append(
                "NYMERIA_SERVICE_TOKEN not set. Internal callers (bots, ticker, "
                "watchdog, trigger fires, slash commands) will be unable to "
                "authenticate. Create an admin account and paste its token:\n"
                "  python run.py users add bot-service@localhost --role admin --id bot-service"
            )

        # A Docker install's config loaded by a process outside Docker (#101
        # entry 6). Every role, thin clients included: a host bot pointed at
        # http://nymeria-api:8000 cannot reach the API either.
        docker_leak = self._docker_env_leak_warning(server_process=server_process)
        if docker_leak:
            warnings.append(docker_leak)

        # Check database backend configuration
        if self.database_backend == "postgres" and not self.postgres_uri:
            errors.append(
                "DATABASE_BACKEND is 'postgres' but POSTGRES_URI is not set.\n"
                "  Either set POSTGRES_URI or change DATABASE_BACKEND to 'sqlite'."
            )

        if server_process:
            warnings.extend(self._server_dependency_warnings())

        return errors, warnings

    def _docker_env_leak_warning(self, *, server_process: bool) -> Optional[str]:
        """Name what a loaded `.env.docker` does to a process outside Docker.

        Containers never see the file (`.dockerignore` excludes it; compose
        injects it as the environment), so loading it at all means a host
        process sharing a root with a Docker install. Reports keys it overrides
        in the local config at the same root, and in-effect URLs whose host is
        a Docker service name; key and host names only, never values. Silent
        when neither applies: a host process may use the file on purpose. A
        thin client hears only about the one URL it dials (NYMERIA_API_URL):
        the server's LLM route and overrides are not its concern (review).
        """
        docker_file = next(
            (path for path in _loaded_env_files if path.name == ".env.docker"), None
        )
        if docker_file is None or _in_container():
            return None
        from dotenv import dotenv_values

        try:
            docker_values = {
                key: value
                for key, value in dotenv_values(docker_file).items()
                if value is not None
            }
        except (OSError, UnicodeDecodeError, ValueError):
            return None

        overridden: set[str] = set()
        local_names: List[str] = []
        for path in _loaded_env_files if server_process else ():
            if path.name not in (".env", "config.env"):
                continue
            try:
                local_values = dotenv_values(path)
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            hits = {
                key
                for key, value in local_values.items()
                if value is not None and key in docker_values and docker_values[key] != value
            }
            if hits:
                overridden |= hits
                local_names.append(path.name)

        unused = set()
        if self.database_backend != "postgres":
            unused.add("POSTGRES_URI")
        if not self.redis_enabled:
            unused.add("REDIS_URL")
        hosts = []
        for key, value in docker_values.items():
            if key in unused or os.environ.get(key) != value:
                continue
            if not server_process and key != "NYMERIA_API_URL":
                continue
            host = _docker_service_host(value)
            if host:
                hosts.append(f"{key} ({host})")

        if not overridden and not hosts:
            return None
        lines = [
            f".env.docker in {docker_file.parent} (a Docker install's config) is "
            "loaded into this process, which runs outside Docker."
        ]
        if overridden:
            lines.append(
                f"  It overrides {len(overridden)} value(s) from "
                f"{' and '.join(local_names)}: {', '.join(sorted(overridden))}."
            )
        if hosts:
            lines.append(
                "  These name Docker service hosts, which resolve only inside the "
                f"stack's network: {', '.join(sorted(hosts))}."
            )
        lines.append(
            "  Give this install its own root: set NYMERIA_PROJECT_ROOT to another "
            "directory, then run nymeria init there."
        )
        return "\n".join(lines)

    def _server_dependency_warnings(self) -> List[str]:
        """Warnings about what only an agent-running process uses (see validate_runtime)."""
        warnings: List[str] = []

        # Check for LLM provider API key
        provider_key = self.get_api_key_for_provider()
        provider = normalize_llm_provider(self.llm_provider)
        provider_spec = get_llm_provider_spec(provider)
        if not provider_key and provider_requires_api_key(provider):
            env_hint = ""
            if provider_spec and provider_spec.api_key_env_vars:
                env_hint = ", ".join(provider_spec.api_key_env_vars)
            else:
                env_hint = f"{provider.upper()}_API_KEY"
            warnings.append(
                f"No env API key for LLM provider '{self.llm_provider}'.\n"
                f"  Set one of: {env_hint}; or save an active credential-vault "
                f"record for provider '{provider}' with secret field 'api_key'."
            )

        # Warnings for optional features
        if not self.has_web_search_backend():
            warnings.append(
                "No web search backend is available: the keyless ddgs package is "
                "not installed and no search backend is configured.\n"
                "  Set one of: " + ", ".join(WEB_SEARCH_BACKEND_ENV_VARS) + " "
                "(nymeria init offers each), save one in the credential vault, "
                "or reinstall NymeriaOS to restore ddgs."
            )

        # The credential vault key (#101 entry 17 of 2026-08-24). The wizard
        # mints it; a compose stood up by hand does not, and the first sign
        # used to be a failed credential save deep in some UI. A warning, not a
        # self-mint: core/secrets.py keeps the key off the disk the encrypted
        # data lives on, and a minted key would silently orphan every stored
        # secret the day an operator set their own.
        from ..core.secrets import (
            SECRETS_KEY_ENV_VAR,
            SECRETS_KEY_MINT_COMMAND,
            secrets_key_problem,
        )

        key_problem = secrets_key_problem()
        apply_hint = (
            "  Then restart (a Docker container needs up -d, which re-reads the "
            "env file; restart does not)."
        )
        if key_problem == "missing":
            warnings.append(
                f"{SECRETS_KEY_ENV_VAR} not set: saving any credential (provider "
                "and integration API keys, bot tokens, OAuth logins) will fail.\n"
                "  Generate one and add it to your env file (.env.docker or "
                f"config.env):\n  {SECRETS_KEY_MINT_COMMAND}\n{apply_hint}\n"
                "  Keep it: a new key cannot read what an old one saved."
            )
        elif key_problem == "invalid":
            warnings.append(
                f"{SECRETS_KEY_ENV_VAR} is set but is not a valid key (44 url-safe "
                "base64 characters ending in '=', no b'' around it): saving or "
                "reading any credential will fail.\n"
                "  If it was changed by mistake, restore the original value (a "
                "new key cannot read what the old one saved); if nothing was "
                f"saved yet, replace it with a fresh one:\n  {SECRETS_KEY_MINT_COMMAND}\n"
                f"{apply_hint}"
            )

        published = (self.nymeria_published_api_port or "").strip()
        if published and _port_number(published) is None:
            warnings.append(
                f"NYMERIA_PUBLISHED_API_PORT={published!r} is not a port number "
                f"(1-65535): OAuth localhost redirects use API_PORT "
                f"({self.api_port}) instead.\n"
                "  Set it to the host side of the API's port mapping, or remove it "
                "on an install that is not behind one."
            )

        # A local embedder or reranker on an install without the local-rag
        # extra (#101 entry 21 of 2026-08-24): chat works, retrieval quietly
        # degrades, and the only trace was an error line at first use.
        missing = local_rag_keys_without_extra(
            self.embedding_provider, self.rag_rerank_provider, self.rag_rerank_enabled
        )
        if missing:
            warnings.append(
                describe_missing_local_rag(missing) + ".\n"
                "  Install the extra (pip or uv: nymeriaos[local-rag]; the full "
                "Docker stack: NYMERIA_LOCAL_RAG=1 in .env.docker, then up -d "
                "--build; the single-container image does not carry it), or "
                "choose a hosted provider with nymeria init."
            )

        return warnings

    def has_web_search_backend(self) -> bool:
        """True when at least one web search tool can work without more setup.

        ``web_search_ddgs`` is keyless and ``ddgs`` is a core dependency, so on
        a normal install this is always True. The keyed backends count when
        their settings value is set. A credential-vault record is not visible
        here (the vault needs the database), which is why the startup warning
        this feeds names the vault as a remedy rather than claiming search is
        impossible. Before #101 entry 12 the warning knew only Perplexity and
        told every Exa, SearXNG, or ddgs install that search was unavailable.
        """
        from importlib.util import find_spec

        if any(getattr(self, attr, None) for attr in _WEB_SEARCH_BACKEND_SETTINGS.values()):
            return True
        return find_spec("ddgs") is not None


@lru_cache
def get_settings() -> Settings:
    """Get the cached settings instance, materializing env files on first use.

    The load is idempotent, so this is a no-op on every path that went through
    ``run.py`` (which loads them before applying its shape pins) and the safety
    net for one that did not: a library import, a bare script, an embedded use.

    After boot the process is authoritative. Clearing this cache re-reads
    ``os.environ`` and never the files, so a reload cannot half-apply a config
    file edit behind the caller's back (#302); applying one is an explicit act,
    via ``POST /settings/reload`` or a restart.
    """
    load_env_files_into_environ()
    return Settings()
