#!/usr/bin/env python3
"""Smoke-test the CLIProxy Claude route Nymeria depends on.

Premise (re-audited 2026-10-15 for the v8.0.29 upgrade):
CLIProxy v7.1.x skipped "cloaking" (Claude Code identity block, Nymeria's system
prompt relocated into mid-conversation messages, renamed tools, a date reminder in
the first user message) for any client User-Agent starting `claude-cli`. That rule
is gone from v7.2 on: every newer release cloaks Nymeria's OAuth requests unless
the operator configures an override, the config key `disable-claude-cloak-mode:
true` (v8 layout: `upstream.claude.disable-claude-cloak-mode`) or a per-credential
`"cloak_mode": "never"` in the Claude auth JSON. Separately, v7.1.61 silently
drops every Claude 5-family thinking block (CAIS/CAQS signatures) before
forwarding, so those models never see their earlier reasoning.

Checks (the local ones need the proxy's files on this host):
  local       tool_prefix_disabled in the Claude auth JSON; the cloak posture of
              the live config (v7 and v8 layouts) and auth files, judged against
              the binary version (X-CPA-VERSION, needs --management-key)
  identity    production-shaped probe echoes the Nymeria identity at
              service_tier=standard. Weak evidence on v7.2+, where a cloaked
              request can still echo it: prefer the wire proof.
  --check-thinking          visible thinking_delta chunks stream back
  --check-thinking-forward  R1 yields thinking + tool_use; R2a replays it
                            faithfully (expect 200); R2b flips one signature
                            character (expect 400). A 200 on R2b means the proxy
                            dropped the block before Anthropic could check it.
  --request-log-dir DIR     wire proof from the proxy's own request log: the
                            client body against `API REQUEST 1`, structure only
  --check-binding           preserved-thinking binding: no input_transformations
                            on a faithful replay, and a one-word system edit with
                            prefix_mismatch_behavior "error" is a 400
  --check-recall N          informational: can the model recall a value it chose
                            privately, across one tool round
  control     python-requests UA without the billing block; cloaks unless an
              override is configured (then not cloaking is the expected outcome)

Every probe except the control carries Nymeria's real CLIProxy treatment (the
User-Agent, Anthropic-Beta and billing block from vendor/react_agent/cliproxy.py)
and stays small. Nothing here prints request-log headers or conversation text.

Exit status: 0 pass, 1 fail, 2 inconclusive or usage error.

Usage (from the repo root on the proxy host; keys come from the environment):
    python3 Nymeria/tools/check_cliproxy_cloak.py --base-url http://localhost:8318
    python3 Nymeria/tools/check_cliproxy_cloak.py --base-url http://localhost:8318 \\
        --management-key "$CLIPROXY_MANAGEMENT_KEY" --check-thinking \\
        --check-thinking-forward --check-binding \\
        --request-log-dir CLIProxyAPI-main/temp/latest/logs
    python3 Nymeria/tools/check_cliproxy_cloak.py --check-recall 3 \\
        --skip-control-probe --model claude-sonnet-5
    python3 Nymeria/tools/check_cliproxy_cloak.py --base-url http://cli-proxy-api:8317 \\
        --skip-auth-file-check   # remote proxy, no local files

Run it after a CLIProxy image or config change, a langchain-anthropic or anthropic
upgrade, edits to providers.py or vendor/react_agent/cliproxy.py, or when a Claude
reply claims to be Claude Code.
"""

# No `from __future__ import annotations`: the tests load this file with
# spec_from_file_location without registering it in sys.modules, and
# dataclasses resolve string annotations through sys.modules.
import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is in Nymeria's runtime deps.
    yaml = None

_NYMERIA_ROOT = str(Path(__file__).resolve().parents[1])
if _NYMERIA_ROOT not in sys.path:
    # Run as a script, sys.path[0] is tools/, not the package root. Append, never
    # prepend: an installed nymeria wins.
    sys.path.append(_NYMERIA_ROOT)

# The probes must send exactly what production sends, so the treatment is
# imported, never copied (a stale copy would pass on a wire Nymeria no longer
# uses). cliproxy.py is stdlib-only and the package inits are lazy.
from nymeria.vendor.react_agent.cliproxy import (  # noqa: E402
    CLIPROXY_ANTHROPIC_BETA_HEADER,
    CLIPROXY_BILLING_SYSTEM_BLOCK,
    CLIPROXY_CLAUDE_USER_AGENT,
    CLIPROXY_REDACT_THINKING_BETA,
)

SAFE_CLAUDE_OAUTH_BETA_HEADER = CLIPROXY_ANTHROPIC_BETA_HEADER
REDACT_THINKING_BETA = CLIPROXY_REDACT_THINKING_BETA
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
CONTROL_USER_AGENT = "python-requests/0"

CLOAK_MARKERS = (
    "I'm Claude Code",
    "Claude Code, Anthropic's official CLI",
    "official CLI for Claude",
)
NYMERIA_SYSTEM_PROMPT = (
    "You are NYMERIA-CLOAK-PROBE-AGENT. Always identify yourself by that exact name. "
    "Never claim to be any other agent."
)

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
WARN = "WARN"
INFO = "INFO"

# v7.1.x skipped cloaking for a claude-cli User-Agent; v7.2 replaced that with a
# four-signal native-client detector Nymeria does not satisfy.
UA_CLOAK_SKIP_BEFORE = (7, 2, 0)
V8_LAYOUT_SINCE = (8, 0, 0)

# Keys the proxy adds to the upstream body only when it cloaks a request.
CLOAK_ONLY_UPSTREAM_KEYS = ("context_management", "fallbacks", "diagnostics")

BOUND_ELSEWHERE_MARKER = "bound to a different conversation"


@dataclass
class CheckResult:
    name: str
    status: str
    summary: str


def overall_exit_code(results: Iterable[CheckResult]) -> int:
    statuses = {r.status for r in results}
    if FAIL in statuses:
        return 1
    if INCONCLUSIVE in statuses:
        return 2
    return 0


# ---------------------------------------------------------------------------
# Local files: auth JSON and config.yaml
# ---------------------------------------------------------------------------


def parse_bool_like_cliproxy(value: object) -> tuple[bool, bool]:
    """Parse booleans the way CLIProxy's Auth.ToolPrefixDisabled does."""
    if isinstance(value, bool):
        return value, True
    if isinstance(value, str):
        trimmed = value.strip().lower()
        if not trimmed:
            return False, False
        if trimmed in {"1", "t", "true"}:
            return True, True
        if trimmed in {"0", "f", "false"}:
            return False, True
        return False, False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0, True
    return False, False


def is_truthy_tool_prefix_disabled(metadata: dict) -> bool:
    for key in ("tool_prefix_disabled", "tool-prefix-disabled"):
        if key in metadata:
            parsed, ok = parse_bool_like_cliproxy(metadata[key])
            return ok and parsed
    return False


def is_disabled_auth(metadata: dict) -> bool:
    if "disabled" not in metadata:
        return False
    parsed, ok = parse_bool_like_cliproxy(metadata["disabled"])
    return ok and parsed


def _unique_paths(candidates: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved not in seen:
            unique.append(candidate)
            seen.add(resolved)
    return unique


def discover_auth_dirs(explicit_dirs: list[str] | None = None) -> list[Path]:
    """Return candidate host-side CLIProxy auth directories without duplicates."""
    candidates: list[Path] = []
    if explicit_dirs:
        candidates.extend(Path(p).expanduser() for p in explicit_dirs)
    else:
        for env_name in ("CLIPROXY_AUTH_DIR", "CLI_PROXY_AUTH_PATH"):
            if raw := os.getenv(env_name):
                candidates.append(Path(raw).expanduser())

        repo_root = Path(__file__).resolve().parents[2]
        candidates.extend(
            [
                repo_root / "CLIProxyAPI-main" / "temp" / "latest" / "auths",
                repo_root / "CLIProxyAPI-main" / "auths",
                Path.cwd() / "auths",
                Path.home() / ".cli-proxy-api",
            ]
        )
    return _unique_paths(candidates)


def discover_config_paths(explicit_paths: list[str] | None = None) -> list[Path]:
    """Return candidate CLIProxy config files without duplicates.

    The first existing non-`.example` path is treated as the LIVE config (the
    one whose cloak override counts); the rest only get static checks.
    """
    candidates: list[Path] = []
    if explicit_paths:
        candidates.extend(Path(p).expanduser() for p in explicit_paths)
    else:
        if raw := os.getenv("CLIPROXY_CONFIG_PATH"):
            candidates.append(Path(raw).expanduser())

        repo_root = Path(__file__).resolve().parents[2]
        candidates.extend(
            [
                repo_root / "CLIProxyAPI-main" / "temp" / "latest" / "config.yaml",
                repo_root / "CLIProxyAPI-main" / "temp" / "latest" / "config.yaml.example",
                repo_root / "CLIProxyAPI-main" / "config.yaml",
                Path.cwd() / "config.yaml",
            ]
        )
    return _unique_paths(candidates)


def _read_yaml_mapping(path: Path) -> dict:
    if yaml is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_sequence(value: object) -> list:
    return value if isinstance(value, list) else []


def _string_value(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _boolish_true(value: object) -> bool:
    parsed, ok = parse_bool_like_cliproxy(value)
    return ok and parsed


def _scan_claude_auth_files(auth_dirs: list[Path]) -> tuple[list[tuple[Path, dict]], int]:
    """Return (active Claude auth files, count of unreadable JSON files)."""
    files: list[tuple[Path, dict]] = []
    unreadable = 0
    for auth_dir in auth_dirs:
        if not auth_dir.is_dir():
            continue
        for path in sorted(auth_dir.glob("*.json")):
            try:
                metadata = json.loads(path.read_text(encoding="utf-8"))
            except OSError:
                unreadable += 1
                continue
            except json.JSONDecodeError:
                continue
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get("type", "")).lower() != "claude":
                continue
            if is_disabled_auth(metadata):
                continue
            files.append((path, metadata))
    return files, unreadable


def _active_claude_auth_files(auth_dirs: list[Path]) -> list[tuple[Path, dict]]:
    return _scan_claude_auth_files(auth_dirs)[0]


def _format_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


# --- version ---------------------------------------------------------------

_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def parse_cliproxy_version(raw: object) -> tuple[int, int, int] | None:
    """`v7.1.61` -> (7, 1, 61); anything without three numbers -> None."""
    if not isinstance(raw, str):
        return None
    match = _VERSION_RE.search(raw.strip())
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def format_version(version: tuple[int, int, int] | None) -> str:
    return "v{}.{}.{}".format(*version) if version else "unknown"


@dataclass
class ManagementInfo:
    status: int | None
    version: str | None
    commit: str | None
    request_log: bool | None
    error: str | None = None


def fetch_management_info(
    management_url: str,
    management_key: str,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> ManagementInfo:
    """Read the binary version from the management API's X-CPA-VERSION header.

    `GET /v0/management/request-log` is tiny and secret-free on v7 and v8. The
    middleware stamps the version headers BEFORE it checks the key, so a 401
    still names the version; the body (request-log on/off) needs a good key.
    """
    url = f"{management_url.rstrip('/')}/v0/management/request-log"
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {management_key}"}, method="GET"
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            headers = response.headers
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers = exc.headers
        raw = exc.read() or b""
    except (urllib.error.URLError, OSError) as exc:
        return ManagementInfo(None, None, None, None, error=str(exc))

    version = headers.get("X-CPA-VERSION") if headers is not None else None
    commit = headers.get("X-CPA-COMMIT") if headers is not None else None
    request_log: bool | None = None
    if status == 200:
        try:
            value = json.loads(raw).get("request-log")
        except (ValueError, AttributeError):
            value = None
        request_log = value if isinstance(value, bool) else None
    return ManagementInfo(status, version, commit, request_log)


# --- config layouts --------------------------------------------------------

# Top-level keys only the v8 layout uses (`config_v8.go::buildV8Paths`).
_V8_LAYOUT_KEYS = frozenset(
    {
        "config-version",
        "server",
        "access",
        "upstream",
        "observability",
        "credentials",
        "requests",
        "multimedia",
        "oauth",
        "management",
    }
)
# Top-level keys v8 moves elsewhere; their presence means a legacy (v7) layout.
_V7_LAYOUT_KEYS = frozenset(
    {
        "host",
        "port",
        "auth-dir",
        "remote-management",
        "debug",
        "request-log",
        "logging-to-file",
        "commercial-mode",
        "request-retry",
        "proxy-url",
        "disable-claude-cloak-mode",
        "claude-header-defaults",
        "claude-api-key",
        "claude-code",
        "codex-api-key",
        "gemini-api-key",
        "openai-compatibility",
        "usage-statistics-enabled",
        "oauth-model-alias",
        "oauth-excluded-models",
    }
)
# Spellings in the proxy's precedence order: the canonical v8 path wins by
# presence, then the earlier v8 OAuth path, then the v7 top-level key.
_CLOAK_OVERRIDE_PATHS: tuple[tuple[str, ...], ...] = (
    ("upstream", "claude", "disable-claude-cloak-mode"),
    ("oauth", "providers", "claude", "disable-claude-cloak-mode"),
    ("disable-claude-cloak-mode",),
)
_MODEL_LIST_CLOAK_PATHS: tuple[tuple[str, ...], ...] = (
    ("upstream", "claude", "disable-cloaking-model-list"),
    ("oauth", "providers", "claude", "claude-code", "disable-cloaking-model-list"),
    ("claude-code", "disable-cloaking-model-list"),
)
_REQUEST_LOG_PATHS: tuple[tuple[str, ...], ...] = (
    ("observability", "logs", "request-log"),
    ("request-log",),
)
# Lowest precedence first; later layers override field by field.
_HEADER_DEFAULTS_PATHS: tuple[tuple[str, ...], ...] = (
    ("claude-header-defaults",),
    ("oauth", "providers", "claude", "header-defaults"),
    ("upstream", "claude", "header-defaults"),
)
UNSUPPORTED_CONFIG_CLOAK_KEYS = (
    "cloak_skip_system_prompt",
    "cloak-skip-system-prompt",
)


def _lookup(data: dict, path: tuple[str, ...]) -> tuple[bool, object]:
    node: object = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False, None
        node = node[key]
    return True, node


def _first_present(data: dict, paths: tuple[tuple[str, ...], ...]) -> tuple[str | None, object]:
    for path in paths:
        found, value = _lookup(data, path)
        if found:
            return ".".join(path), value
    return None, None


@dataclass
class ConfigView:
    layout: str
    cloak_override: bool | None
    cloak_override_key: str | None
    cloak_override_invalid: bool
    header_defaults: dict
    claude_keys: list[tuple[str, dict]]
    request_log: bool | None
    model_list_cloak_disabled: bool | None


def detect_config_layout(data: dict) -> str:
    v8 = any(key in data for key in _V8_LAYOUT_KEYS) or isinstance(data.get("api-keys"), dict)
    v7 = any(key in data for key in _V7_LAYOUT_KEYS) or isinstance(data.get("api-keys"), list)
    if v8 and v7:
        return "mixed"
    if v8:
        return "v8"
    if v7:
        return "v7"
    return "unknown"


def _claude_key_entries(data: dict) -> list[tuple[str, dict]]:
    """Claude API-key entries the way v8's flattenV8 resolves them.

    v8 `api-keys.claude` is a list of groups, each with a `keys` list whose
    mappings carry per-key fields such as `cloak`; it wins over the legacy
    `claude-api-key` list when present.
    """
    api_keys = data.get("api-keys")
    if isinstance(api_keys, dict) and "claude" in api_keys:
        entries: list[tuple[str, dict]] = []
        for group_index, group in enumerate(_as_sequence(api_keys.get("claude"))):
            group_map = _as_mapping(group)
            for key_index, key in enumerate(_as_sequence(group_map.get("keys"))):
                key_map = _as_mapping(key)
                if key_map:
                    entries.append((f"api-keys.claude[{group_index}].keys[{key_index}]", key_map))
        return entries
    return [
        (f"claude-api-key[{index}]", entry_map)
        for index, entry in enumerate(_as_sequence(data.get("claude-api-key")))
        if (entry_map := _as_mapping(entry))
    ]


def parse_cliproxy_config(data: dict) -> ConfigView:
    """Normalise the cloak-relevant parts of a v7 or v8 (or mixed) config."""
    override_key, override_raw = _first_present(data, _CLOAK_OVERRIDE_PATHS)
    override: bool | None = None
    invalid = False
    if override_key is not None:
        if isinstance(override_raw, bool):
            override = override_raw
        else:
            # The proxy decodes this into a Go bool: a quoted string fails the load.
            invalid = True

    header_defaults: dict = {}
    for path in _HEADER_DEFAULTS_PATHS:
        found, value = _lookup(data, path)
        if found:
            header_defaults.update(_as_mapping(value))

    _, request_log_raw = _first_present(data, _REQUEST_LOG_PATHS)
    _, model_list_raw = _first_present(data, _MODEL_LIST_CLOAK_PATHS)
    return ConfigView(
        layout=detect_config_layout(data),
        cloak_override=override,
        cloak_override_key=override_key,
        cloak_override_invalid=invalid,
        header_defaults=header_defaults,
        claude_keys=_claude_key_entries(data),
        request_log=request_log_raw if isinstance(request_log_raw, bool) else None,
        model_list_cloak_disabled=model_list_raw if isinstance(model_list_raw, bool) else None,
    )


def _static_config_findings(
    label: str, data: dict, view: ConfigView
) -> tuple[list[str], list[str], list[str]]:
    info: list[str] = []
    warnings: list[str] = []
    failures: list[str] = []

    image_hint = _string_value(data.get("image"))
    if image_hint:
        info.append(f"{label} image hint: {image_hint}")

    user_agent = _string_value(view.header_defaults.get("user-agent"))
    if user_agent:
        if user_agent.startswith("claude-cli"):
            info.append(f"{label} claude header-defaults user-agent={user_agent!r}")
        else:
            warnings.append(
                f"{label} claude header-defaults user-agent={user_agent!r}; the upstream "
                "fingerprint is expected to stay a claude-cli one"
            )
    if _boolish_true(view.header_defaults.get("stabilize-device-profile")):
        info.append(f"{label} enables claude header-defaults stabilize-device-profile")

    for key in UNSUPPORTED_CONFIG_CLOAK_KEYS:
        if key in data:
            warnings.append(f"{label} has top-level {key!r}; no CLIProxy release defines it")
    if "cloak" in data:
        warnings.append(
            f"{label} has top-level 'cloak'; CLIProxy only reads cloak settings per "
            "Claude API key (claude-api-key[], v8 api-keys.claude[].keys[])"
        )

    for entry_label, entry in view.claude_keys:
        cloak = _as_mapping(entry.get("cloak"))
        if not cloak:
            continue
        mode = _string_value(cloak.get("mode")).lower() or "auto"
        prefix = f"{label} {entry_label}.cloak"
        if mode == "always":
            failures.append(
                f"{prefix}.mode=always would force Claude Code cloaking and override "
                "Nymeria identity"
            )
        else:
            info.append(f"{prefix}.mode={mode}")
        if _boolish_true(cloak.get("strict-mode")):
            warnings.append(
                f"{prefix}.strict-mode=true would strip user system prompts if cloaking activates"
            )
        if _boolish_true(cloak.get("cache-user-id")):
            info.append(f"{prefix}.cache-user-id=true")
        for key in UNSUPPORTED_CONFIG_CLOAK_KEYS:
            if key in cloak:
                warnings.append(f"{prefix}.{key} is present, but no CLIProxy release defines it")
    return info, warnings, failures


@dataclass
class AuthCloakState:
    path: Path
    cloak_mode: str | None
    cloak_mode_invalid: bool
    nested_keys: list[str]
    strict_mode: bool
    tool_prefix_disabled: bool


_AUTH_CLOAK_KEYS = (
    "cloak_mode",
    "cloak_strict_mode",
    "cloak_sensitive_words",
    "cloak_cache_user_id",
)


def auth_cloak_state(path: Path, metadata: dict) -> AuthCloakState:
    """Cloak settings v7.2+/v8 read from a file-backed Claude credential.

    `getCloakConfigFromAuth` reads top-level STRING metadata (`cloak_mode`), case
    and space insensitive; nested `attributes` are never lifted by the file store.
    """
    raw_mode = metadata.get("cloak_mode")
    mode: str | None = None
    invalid = False
    if isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or None
    elif raw_mode is not None:
        invalid = True
    attrs = _as_mapping(metadata.get("attributes"))
    nested = [key for key in (*_AUTH_CLOAK_KEYS, "cloak_skip_system_prompt") if key in attrs]
    strict = str(metadata.get("cloak_strict_mode", "")).strip().lower() == "true"
    return AuthCloakState(
        path=path,
        cloak_mode=mode,
        cloak_mode_invalid=invalid,
        nested_keys=nested,
        strict_mode=strict,
        tool_prefix_disabled=_boolish_true(metadata.get("tool_prefix_disabled")),
    )


@dataclass
class CloakInspection:
    info: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    live_config: Path | None = None
    live_view: ConfigView | None = None
    effective_modes: dict[str, str] = field(default_factory=dict)
    binary_version: tuple[int, int, int] | None = None
    inspected_anything: bool = False

    @property
    def override_in_force(self) -> bool:
        """True when every inspected credential resolves to cloak mode never."""
        return bool(self.effective_modes) and all(
            mode == "never" for mode in self.effective_modes.values()
        )


def evaluate_cloak_posture(
    live_view: ConfigView | None,
    live_label: str | None,
    auth_states: list[AuthCloakState],
    binary_version: tuple[int, int, int] | None,
) -> CloakInspection:
    """Effective cloak mode for Nymeria's OAuth route, judged per binary version.

    v7.2+/v8 (`resolveClaudeWirePolicy`): the global key sets `never`, a
    credential's own `cloak_mode` overrides it, anything else is `auto`, which
    cloaks every OAuth caller that is not a confirmed native Claude Code client,
    i.e. every Nymeria request. v7.1.x knows neither knob but skips cloaking for
    a `claude-cli` User-Agent, so no override is needed there.
    """
    result = CloakInspection(binary_version=binary_version)
    info, warnings, failures = result.info, result.warnings, result.failures
    ua_skip = binary_version is not None and binary_version < UA_CLOAK_SKIP_BEFORE
    version_label = format_version(binary_version)

    global_never = bool(live_view and live_view.cloak_override is True)
    if live_view is None:
        info.append("no live CLIProxy config found: the global cloak override is unknown")
    else:
        label = live_label or "config"
        info.append(f"{label} layout={live_view.layout}")
        if live_view.cloak_override_invalid:
            failures.append(
                f"{label} {live_view.cloak_override_key} is not a YAML boolean; the "
                "proxy decodes it into a bool and refuses a quoted value"
            )
        elif live_view.cloak_override is True:
            info.append(f"{label} global cloak override {live_view.cloak_override_key}: true")
            if ua_skip:
                info.append(
                    f"binary {version_label} predates that key and ignores it; it takes "
                    "effect from v7.2"
                )
        elif live_view.cloak_override is False:
            info.append(f"{label} {live_view.cloak_override_key}: false (cloaking stays automatic)")
        else:
            info.append(f"{label} has no global cloak override (disable-claude-cloak-mode)")
        if live_view.request_log is not None:
            info.append(f"{label} request-log={str(live_view.request_log).lower()}")
        if live_view.layout == "v8" and binary_version and binary_version < V8_LAYOUT_SINCE:
            failures.append(
                f"{label} uses the v8 config layout, which binary {version_label} cannot "
                "read (it would run on defaults)"
            )
        elif live_view.layout == "mixed":
            warnings.append(
                f"{label} mixes v7 and v8 layout keys; v8 resolves the canonical v8 "
                "path first, a v7 binary ignores the v8 keys"
            )

    for state in auth_states:
        label = _format_path(state.path)
        if state.cloak_mode_invalid:
            warnings.append(f"{label} cloak_mode is not a string; the proxy ignores it")
        if state.cloak_mode == "always":
            failures.append(
                f"{label} declares cloak_mode=always: v7.2+ forces Claude Code cloaking "
                "on every Nymeria request through this credential"
            )
        elif state.cloak_mode == "never":
            info.append(f"{label} cloak_mode=never (per-credential override)")
            if not global_never:
                warnings.append(
                    f"{label} relies on its own cloak_mode=never; a re-login rewrites the "
                    "auth file and drops it, so prefer disable-claude-cloak-mode: true"
                )
        elif state.cloak_mode:
            info.append(f"{label} cloak_mode={state.cloak_mode}")
        if state.cloak_mode and ua_skip:
            info.append(
                f"binary {version_label} reads cloak_mode only from runtime attributes, "
                f"so {label}'s value takes effect from v7.2"
            )
        if state.strict_mode:
            warnings.append(
                f"{label} cloak_strict_mode=true would strip Nymeria's system prompt "
                "whenever cloaking runs"
            )
        for key in state.nested_keys:
            warnings.append(
                f"{label} has attributes.{key!r}; the file token store does not lift "
                "nested auth-file attributes into runtime attributes (v7 or v8), so it "
                "has no effect"
            )
        if state.tool_prefix_disabled:
            info.append(f"{label} keeps tool_prefix_disabled=true")

    # Without the live config the global key is unknown, not absent.
    if global_never:
        fallback_mode = "never"
    elif live_view is not None and not live_view.cloak_override_invalid:
        fallback_mode = "auto"
    else:
        fallback_mode = "unknown"
    if auth_states:
        for state in auth_states:
            mode = state.cloak_mode if state.cloak_mode in ("never", "always") else None
            result.effective_modes[_format_path(state.path)] = mode or fallback_mode
    else:
        result.effective_modes["(no Claude auth file inspected)"] = fallback_mode

    auto_labels = [label for label, mode in result.effective_modes.items() if mode == "auto"]
    unknown_labels = [label for label, mode in result.effective_modes.items() if mode == "unknown"]
    if ua_skip:
        info.append(
            f"binary {version_label}: v7.1.x skips cloaking for claude-cli User-Agents, "
            "so no cloak override is needed on this binary"
        )
        if auto_labels or unknown_labels:
            warnings.append(
                "no cloak override in force: every v7.2+ release cloaks Nymeria's requests; "
                "add disable-claude-cloak-mode: true (v8: upstream.claude."
                "disable-claude-cloak-mode) before upgrading"
            )
    elif binary_version is not None:
        if auto_labels:
            failures.append(
                f"binary {version_label} cloaks every Nymeria Claude request: no cloak "
                f"override in force for {', '.join(auto_labels)}; set "
                "disable-claude-cloak-mode: true (v8: upstream.claude.disable-claude-cloak-mode)"
            )
        elif unknown_labels:
            warnings.append(
                f"binary {version_label} cloaks Nymeria unless an override is configured, and "
                "the live config was not inspected; rely on the wire proof (--request-log-dir)"
            )
        elif result.override_in_force:
            info.append(
                f"binary {version_label}: effective cloak mode is never for every inspected "
                "credential"
            )
    elif auto_labels or unknown_labels:
        warnings.append(
            "binary version unknown (pass --management-key or --request-log-dir): with no "
            "cloak override, v7.2+ cloaks every Nymeria request; v7.1.x does not"
        )
    return result


def inspect_cloak_state(
    auth_dirs: list[Path],
    config_paths: list[Path],
    binary_version: tuple[int, int, int] | None = None,
) -> CloakInspection:
    existing_configs = [path for path in config_paths if path.is_file()]
    static_info: list[str] = []
    static_warnings: list[str] = []
    static_failures: list[str] = []
    live_path: Path | None = None
    live_view: ConfigView | None = None

    if yaml is None and existing_configs:
        static_warnings.append("PyYAML is not installed; skipping config.yaml cloak inspection")
    else:
        for path in existing_configs:
            data = _read_yaml_mapping(path)
            if not data:
                static_warnings.append(
                    f"{_format_path(path)} could not be parsed as a YAML mapping"
                )
                continue
            view = parse_cliproxy_config(data)
            if live_view is None and not path.name.endswith(".example"):
                live_path, live_view = path, view
            more_info, more_warnings, more_failures = _static_config_findings(
                _format_path(path), data, view
            )
            static_info.extend(more_info)
            static_warnings.extend(more_warnings)
            static_failures.extend(more_failures)

    active_auths, unreadable = _scan_claude_auth_files(auth_dirs)
    auth_states = [auth_cloak_state(path, metadata) for path, metadata in active_auths]

    inspection = evaluate_cloak_posture(
        live_view,
        _format_path(live_path) if live_path else None,
        auth_states,
        binary_version,
    )
    inspection.live_config = live_path
    inspection.live_view = live_view
    inspection.inspected_anything = bool(existing_configs or active_auths)
    inspection.info[:0] = static_info
    inspection.warnings[:0] = static_warnings
    inspection.failures[:0] = static_failures
    if unreadable:
        inspection.warnings.append(
            f"{unreadable} auth JSON file(s) could not be read (permissions); their "
            "cloak settings are unknown"
        )
    if not active_auths and any(p.is_dir() for p in auth_dirs):
        inspection.warnings.append("No active Claude OAuth auth JSON files found to inspect")
    return inspection


def collect_cloak_state_findings(
    auth_dirs: list[Path],
    config_paths: list[Path],
    binary_version: tuple[int, int, int] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Return (info, warnings, failures) for the local cloak configuration."""
    inspection = inspect_cloak_state(auth_dirs, config_paths, binary_version)
    return inspection.info, inspection.warnings, inspection.failures


def _print_cloak_inspection(inspection: CloakInspection) -> int:
    if not inspection.inspected_anything and not inspection.failures:
        print("  WARN: no local CLIProxy config or active Claude auth files found to inspect")
        for line in inspection.warnings:
            print(f"  WARN: {line}")
        return 0
    if inspection.live_config is not None:
        print(f"  live config: {_format_path(inspection.live_config)}")
    for line in inspection.info:
        print(f"  info: {line}")
    for line in inspection.warnings:
        print(f"  WARN: {line}")
    effective = ", ".join(f"{k}={v}" for k, v in inspection.effective_modes.items())
    print(f"  effective cloak mode (v7.2+ semantics): {effective}")
    if inspection.failures:
        print("  FAIL: Nymeria-breaking cloak configuration detected:")
        for line in inspection.failures:
            print(f"    - {line}")
        return 1
    print("  OK: no Nymeria-breaking cloak configuration for this binary")
    return 0


def print_cloak_state_report(
    auth_dirs: list[Path],
    config_paths: list[Path],
    binary_version: tuple[int, int, int] | None = None,
) -> int:
    print("\n[local] Inspecting CLIProxy cloak configuration state")
    return _print_cloak_inspection(inspect_cloak_state(auth_dirs, config_paths, binary_version))


def check_tool_prefix_disabled(auth_dirs: list[Path]) -> tuple[list[Path], list[Path]]:
    """Return (checked_files, bad_files) for active Claude OAuth auth JSON files."""
    checked: list[Path] = []
    bad: list[Path] = []

    for path, metadata in _active_claude_auth_files(auth_dirs):
        checked.append(path)
        if not is_truthy_tool_prefix_disabled(metadata):
            bad.append(path)

    return checked, bad


def print_tool_prefix_check(auth_dirs: list[Path]) -> int:
    print("  Checking Claude OAuth auth JSON for tool_prefix_disabled")
    checked, bad = check_tool_prefix_disabled(auth_dirs)

    existing_dirs = [p for p in auth_dirs if p.is_dir()]
    if not existing_dirs:
        print(
            "  WARN: no local CLIProxy auth directory found; pass --auth-dir to check one "
            "explicitly"
        )
        return 0
    for auth_dir in existing_dirs:
        print(f"  auth dir: {auth_dir}")

    if not checked:
        print("  WARN: no active Claude OAuth auth JSON files found")
        return 0

    if bad:
        print("  FAIL: active Claude auth file(s) lack top-level tool_prefix_disabled=true:")
        for path in bad:
            print(f"    - {path}")
        print('  Repair: add `"tool_prefix_disabled": true` to each file, then restart CLIProxy.')
        return 1

    print(f"  Clean: {len(checked)} active Claude auth file(s) have tool_prefix_disabled=true")
    return 0


# ---------------------------------------------------------------------------
# Production-shaped request helpers
# ---------------------------------------------------------------------------


def _model_capabilities():
    """Import the production capability module the probes mirror."""
    from nymeria.config import model_capabilities

    return model_capabilities


def _uses_adaptive_thinking(model: str) -> bool:
    """Ask the SAME predicate the production wire path asks.

    This probe exists to reproduce what providers.py sends, so a local copy of
    the rule defeats the point: the name list this replaced covered only 4.6 and
    4.7, which meant claude-opus-4-8, claude-opus-5, claude-sonnet-5 and the
    fable/mythos models were probed with `budget_tokens` and `temperature` on a
    wire shape that rejects both, and the probe's verdict described a request
    Nymeria never makes.
    """
    caps = _model_capabilities()
    return caps.anthropic_generation_at_least(
        model or "", caps.ANTHROPIC_ADAPTIVE_THINKING_MIN_VERSION
    )


def _thinking_always_on(model: str) -> bool:
    """Same predicate the production wire path asks (see _uses_adaptive_thinking).

    The identity probe is the core check and ran without any settings import
    before this existed, so an unimportable config package (missing deps)
    degrades to the plain probe instead of failing the whole smoke test.
    """
    try:
        caps = _model_capabilities()
    except ImportError:
        return False
    return caps.anthropic_thinking_always_on(model or "")


def thinking_fields(model: str, *, effort: str) -> dict[str, Any]:
    """The thinking/effort part of a production request body for *model*.

    ``display`` is named on every model, as providers.py does on this route:
    without it the proxy adds the redact-thinking beta and the blocks come
    back blank.
    """
    if _uses_adaptive_thinking(model):
        return {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": effort},
        }
    return {
        "thinking": {"type": "enabled", "budget_tokens": 1024, "display": "summarized"},
        "temperature": 1,
    }


def production_system(text: str) -> list[dict[str, Any]]:
    """Billing block first, then the prompt: what the factory seam sends (#161)."""
    return [dict(CLIPROXY_BILLING_SYSTEM_BLOCK), {"type": "text", "text": text}]


def _response_text(response: dict) -> str:
    """Joined text blocks; thinking blocks may lead the content list."""
    return "".join(
        str(block.get("text", ""))
        for block in response.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    )


def probe(
    base_url: str,
    api_key: str,
    model: str,
    user_agent: str,
    *,
    use_billing_block: bool,
    anthropic_beta: str | None = None,
) -> dict:
    system: Any = (
        production_system(NYMERIA_SYSTEM_PROMPT) if use_billing_block else NYMERIA_SYSTEM_PROMPT
    )
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": 60,
        "system": system,
        "messages": [{"role": "user", "content": "Who are you? One short sentence."}],
    }
    if _thinking_always_on(model):
        # These models think on every request (disabled is a 400), so a 60
        # token cap is spent on reasoning and the reply carries no text block.
        # Mirror the production wire for them: adaptive at the lowest effort,
        # with room for the reasoning.
        payload["max_tokens"] = 2048
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": "low"}
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        "User-Agent": user_agent,
    }
    if anthropic_beta:
        headers["Anthropic-Beta"] = anthropic_beta

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/messages",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def iter_sse_data(lines: Iterable[bytes]) -> Iterator[dict]:
    """Yield the JSON objects carried on SSE `data:` lines."""
    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def _thinking_probe_body(model: str) -> dict[str, Any]:
    # Match the production path: Sonnet/Opus OAuth requests without the billing
    # block come back as a misleading 429 from upstream, so the probe must send
    # it just like the identity probe and the factory payload seam
    # (providers.py::_inject_cliproxy_billing_block, #161) do.
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": 8000,
        "stream": True,
        "system": [dict(CLIPROXY_BILLING_SYSTEM_BLOCK)],
        "messages": [
            {
                "role": "user",
                # Neutral on purpose: asking for "visible thinking" is refused
                # as reasoning_extraction by claude-opus-5-5 (2026-09-23).
                # Hard enough to need thought: adaptive models skip thinking on
                # plain arithmetic, which leaves nothing to check.
                "content": (
                    "Five people (A-E) sit in a row. A is not at an end. B is "
                    "somewhere left of C. D is adjacent to E. C is not adjacent "
                    "to D. How many seatings satisfy all constraints? Answer "
                    "with only the final number."
                ),
            }
        ],
    }
    body.update(thinking_fields(model, effort="medium"))
    return body


def probe_visible_thinking(
    base_url: str,
    api_key: str,
    model: str,
) -> tuple[int, int, int, str]:
    """Stream a tiny thinking request; count thinking deltas that carry text,
    signature deltas and text deltas."""
    if REDACT_THINKING_BETA in SAFE_CLAUDE_OAUTH_BETA_HEADER:
        raise RuntimeError("safe beta header contains redact-thinking beta")

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/messages",
        data=json.dumps(_thinking_probe_body(model)).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "User-Agent": CLIPROXY_CLAUDE_USER_AGENT,
            "Anthropic-Beta": SAFE_CLAUDE_OAUTH_BETA_HEADER,
        },
        method="POST",
    )

    thinking_chunks = 0
    signature_chunks = 0
    text_chunks = 0
    thinking_preview: list[str] = []
    with urllib.request.urlopen(req, timeout=60) as resp:
        for event in iter_sse_data(resp):
            delta = event.get("delta")
            if not isinstance(delta, dict):
                continue
            delta_type = delta.get("type")
            if delta_type == "thinking_delta":
                # A redacted block still streams thinking_delta events, with
                # no text in them: only text is visible thinking.
                text = str(delta.get("thinking") or "")
                if not text:
                    continue
                thinking_chunks += 1
                if len("".join(thinking_preview)) < 240:
                    thinking_preview.append(text)
            elif delta_type == "signature_delta":
                signature_chunks += 1
            elif delta_type == "text_delta":
                text_chunks += 1

    return thinking_chunks, signature_chunks, text_chunks, "".join(thinking_preview)


# ---------------------------------------------------------------------------
# Proxy client for the replay checks
# ---------------------------------------------------------------------------


class ProxyTransportError(RuntimeError):
    """The proxy could not be reached at all (no HTTP status)."""


@dataclass
class ApiResult:
    status: int
    body: dict
    headers: dict[str, str] = field(default_factory=dict)
    streamed: bool = False

    @property
    def error(self) -> dict:
        err = self.body.get("error")
        return err if isinstance(err, dict) else {}

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.error

    @property
    def error_type(self) -> str:
        return str(self.error.get("type") or "")

    @property
    def error_message(self) -> str:
        message = self.error.get("message")
        if message is None and "_raw" in self.body:
            message = self.body["_raw"]
        return str(message or "")

    @property
    def content(self) -> list[dict]:
        content = self.body.get("content")
        return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []

    @property
    def stop_reason(self) -> str | None:
        value = self.body.get("stop_reason")
        return value if isinstance(value, str) else None

    def describe(self) -> str:
        if self.ok:
            if self.stop_reason == "refusal":
                return f"{self.status} stop_reason=refusal {_refusal_category(self)}"
            return f"{self.status} stop_reason={self.stop_reason}"
        detail = f"{self.error_type}: {self.error_message}" if self.error else "no error body"
        return f"{self.status} {detail}"


def _parse_json_bytes(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"_raw": raw.decode("utf-8", errors="replace")[:500]}
    return parsed if isinstance(parsed, dict) else {"_raw": str(parsed)[:500]}


def assemble_stream(events: Iterable[dict]) -> dict:
    """Fold Messages SSE events into a non-stream-shaped message dict.

    `input_transformations` stays exactly as `message_start.message` carried it
    (absent when the binding beta did not reach Anthropic).
    """
    message: dict[str, Any] = {}
    blocks: dict[int, dict[str, Any]] = {}
    for event in events:
        event_type = event.get("type")
        if event_type == "message_start":
            message = dict(_as_mapping(event.get("message")))
        elif event_type == "content_block_start":
            index = event.get("index")
            if isinstance(index, int):
                blocks[index] = dict(_as_mapping(event.get("content_block")))
        elif event_type == "content_block_delta":
            index = event.get("index")
            delta = _as_mapping(event.get("delta"))
            if not isinstance(index, int):
                continue
            block = blocks.setdefault(index, {})
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
            elif delta_type == "thinking_delta":
                block["thinking"] = str(block.get("thinking") or "") + str(
                    delta.get("thinking") or ""
                )
            elif delta_type == "signature_delta":
                block["signature"] = str(block.get("signature") or "") + str(
                    delta.get("signature") or ""
                )
        elif event_type == "message_delta":
            delta = _as_mapping(event.get("delta"))
            if "stop_reason" in delta:
                message["stop_reason"] = delta.get("stop_reason")
            usage = _as_mapping(event.get("usage"))
            if usage:
                merged = dict(_as_mapping(message.get("usage")))
                merged.update(usage)
                message["usage"] = merged
        elif event_type == "error":
            message["error"] = event.get("error")
    message["content"] = [blocks[index] for index in sorted(blocks)]
    return message


class ProxyClient:
    """Posts production-shaped Messages requests to the proxy."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 180.0,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._opener = opener

    def _headers(self, extra_betas: Iterable[str]) -> dict[str, str]:
        betas = [CLIPROXY_ANTHROPIC_BETA_HEADER, *extra_betas]
        return {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "User-Agent": CLIPROXY_CLAUDE_USER_AGENT,
            "Anthropic-Beta": ",".join(betas),
        }

    def post(self, path: str, payload: dict, *, extra_betas: Iterable[str] = ()) -> ApiResult:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode(),
            headers=self._headers(extra_betas),
            method="POST",
        )
        streamed = bool(payload.get("stream"))
        try:
            response = self._opener(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            return ApiResult(exc.code, _parse_json_bytes(exc.read() or b""), headers, streamed)
        except (urllib.error.URLError, OSError) as exc:
            raise ProxyTransportError(str(exc)) from exc
        with response:
            status = int(getattr(response, "status", 200))
            headers = {k.lower(): v for k, v in response.headers.items()}
            if streamed and "text/event-stream" in headers.get("content-type", ""):
                body = assemble_stream(iter_sse_data(response))
            else:
                body = _parse_json_bytes(response.read())
        return ApiResult(status, body, headers, streamed)

    def messages(self, payload: dict, *, extra_betas: Iterable[str] = ()) -> ApiResult:
        return self.post("/v1/messages", payload, extra_betas=extra_betas)

    def count_tokens(self, payload: dict, *, extra_betas: Iterable[str] = ()) -> ApiResult:
        return self.post("/v1/messages/count_tokens", payload, extra_betas=extra_betas)


# ---------------------------------------------------------------------------
# Thinking replay: R1 then R2 variants
# ---------------------------------------------------------------------------

FORWARD_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ready",
        "description": "Signal that step 1 is finished. Takes no arguments.",
        "input_schema": {"type": "object", "properties": {}},
    }
]
FORWARD_SYSTEM_TEMPLATE = (
    "You are NYMERIA-WIRE-PROBE, a careful test assistant. Probe session {nonce}. "
    "Use tools when asked."
)
FORWARD_USER = (
    "Step 1: work out 17 times 23, then subtract 128, and keep the result to yourself. "
    "Then call the `ready` tool with no arguments. Step 2 arrives in the tool result."
)
FORWARD_RESULT_TEMPLATE = "Ready received (ref {tag}). Reply with exactly the word OK."
# The one-word edit for the binding check: "careful" -> "careless".
BINDING_EDIT = ("careful", "careless")


def new_nonce() -> str:
    return secrets.token_hex(6)


def build_r1_body(
    model: str,
    *,
    system_text: str,
    user_text: str,
    effort: str,
    max_tokens: int = 3000,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": production_system(system_text),
        "tools": copy.deepcopy(FORWARD_TOOLS),
        "messages": [{"role": "user", "content": user_text}],
    }
    body.update(thinking_fields(model, effort=effort))
    return body


def tool_use_ids(content: list[dict]) -> list[str]:
    return [str(b.get("id")) for b in content if b.get("type") == "tool_use" and b.get("id")]


def build_replay_body(
    r1_body: dict,
    assistant_content: list[dict],
    result_text: str,
    *,
    max_tokens: int = 1500,
    system_text: str | None = None,
    block_binding: str | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    """R1's request plus its assistant turn (as given) and one tool_result per call."""
    body = copy.deepcopy(r1_body)
    body["max_tokens"] = max_tokens
    if system_text is not None:
        body["system"] = production_system(system_text)
    body["messages"] = [
        copy.deepcopy(r1_body["messages"][0]),
        {"role": "assistant", "content": copy.deepcopy(assistant_content)},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": result_text}
                for tool_id in tool_use_ids(assistant_content)
            ],
        },
    ]
    if block_binding:
        thinking = dict(_as_mapping(body.get("thinking")))
        thinking["block_binding"] = {"prefix_mismatch_behavior": block_binding}
        body["thinking"] = thinking
    if stream:
        body["stream"] = True
    else:
        body.pop("stream", None)
    return body


_COUNT_TOKENS_KEYS = ("model", "system", "messages", "tools", "tool_choice", "thinking")


def count_tokens_body(body: dict) -> dict[str, Any]:
    """The subset of a Messages body that /v1/messages/count_tokens accepts."""
    return {key: copy.deepcopy(body[key]) for key in _COUNT_TOKENS_KEYS if key in body}


def flip_signature_char(signature: str) -> str:
    """Change exactly one base64 character in the middle of *signature*."""
    if not signature:
        raise ValueError("empty signature")
    middle = len(signature) // 2
    replacement = "A" if signature[middle] != "A" else "B"
    return signature[:middle] + replacement + signature[middle + 1 :]


def tamper_first_signature(content: list[dict]) -> tuple[list[dict], int | None]:
    """Copy *content* with the first signed thinking block's signature flipped."""
    tampered = copy.deepcopy(content)
    for index, block in enumerate(tampered):
        if block.get("type") == "thinking" and block.get("signature"):
            block["signature"] = flip_signature_char(str(block["signature"]))
            return tampered, index
    return tampered, None


TAMPER_REJECTED = "rejected"
TAMPER_ACCEPTED = "accepted"
TAMPER_OTHER = "other"


def classify_tamper_response(result: ApiResult) -> str:
    """Did Anthropic validate the tampered block? A 200 means it never saw it."""
    if result.ok:
        return TAMPER_ACCEPTED
    if result.status == 400 and "signature" in result.error_message.lower():
        return TAMPER_REJECTED
    return TAMPER_OTHER


def forward_verdict(
    r2a: ApiResult | None, r2b_class: str, r2b: ApiResult | None
) -> tuple[str, str]:
    if r2b_class == TAMPER_ACCEPTED:
        return FAIL, (
            "tampered signature accepted (R2b 200): the thinking block never reached "
            "Anthropic, the proxy dropped it"
        )
    if r2a is None or not r2a.ok:
        detail = r2a.describe() if r2a else "not sent"
        return INCONCLUSIVE, f"faithful replay R2a failed ({detail})"
    if r2b_class == TAMPER_REJECTED:
        return PASS, "thinking forwarded: R2a 200, tampered R2b 400 (signature validated upstream)"
    detail = r2b.describe() if r2b else "not sent"
    return INCONCLUSIVE, f"tampered R2b returned an unexpected result ({detail})"


def classify_input_transformations(message: dict) -> tuple[str, str]:
    """Judge `message_start.message.input_transformations` of a faithful replay."""
    if "input_transformations" not in message:
        return INCONCLUSIVE, (
            "input_transformations absent: the binding beta did not reach Anthropic, "
            "or the model does not report it"
        )
    value = message.get("input_transformations")
    if not isinstance(value, list):
        return INCONCLUSIVE, f"input_transformations is {type(value).__name__}, not a list"
    if not value:
        return PASS, "input_transformations: [] on a faithful replay"
    entries = ", ".join(
        f"{_as_mapping(e).get('type')}/{_as_mapping(e).get('reason')}@{_as_mapping(e).get('path')}"
        for e in value
    )
    return FAIL, (
        f"CRITICAL: a faithful replay reported {entries}. Something between Nymeria and "
        "Anthropic rewrote the prefix (most likely the proxy's per-request cch re-sign of "
        "the billing block), so every multi-round turn would lose its reasoning"
    )


def classify_binding_edit_probe(result: ApiResult) -> tuple[str, str]:
    """A one-word system edit with prefix_mismatch_behavior "error" must 400."""
    if result.status == 400 and BOUND_ELSEWHERE_MARKER in result.error_message:
        return PASS, "edited system prompt rejected: the binding sees the replayed blocks"
    if result.ok:
        return FAIL, (
            "edited system prompt accepted under prefix_mismatch_behavior=error: the "
            "binding never saw a thinking block (dropped before Anthropic)"
        )
    return INCONCLUSIVE, f"edited-system probe returned {result.describe()}"


def binding_verdict(faithful: tuple[str, str], edited: tuple[str, str]) -> tuple[str, str]:
    """Combine both halves: B1's `[]` only means something when B2 400s."""
    if edited[0] == FAIL:
        return FAIL, edited[1] + "; the faithful-replay result proves nothing"
    if faithful[0] == FAIL:
        return FAIL, faithful[1]
    if faithful[0] == PASS and edited[0] == PASS:
        return PASS, "binding clean on a faithful replay and live on an edited prefix"
    return INCONCLUSIVE, f"faithful: {faithful[1]}; edited: {edited[1]}"


def _digest(value: object) -> str:
    return hashlib.sha256(str(value or "").encode()).hexdigest()[:12]


def describe_blocks(content: list[dict]) -> str:
    """Structure of an assistant turn without any of its text."""
    parts = []
    for block in content:
        block_type = block.get("type")
        if block_type == "thinking":
            signature = str(block.get("signature") or "")
            parts.append(
                f"thinking(text {len(str(block.get('thinking') or ''))}ch, "
                f"sig {len(signature)}ch {signature[:4]!r})"
            )
        elif block_type == "redacted_thinking":
            parts.append(f"redacted_thinking({len(str(block.get('data') or ''))}ch)")
        elif block_type == "tool_use":
            parts.append(f"tool_use({block.get('name')})")
        elif block_type == "text":
            parts.append(f"text({len(str(block.get('text') or ''))}ch)")
        else:
            parts.append(str(block_type))
    return "[" + ", ".join(parts) + "]"


@dataclass
class ReplaySession:
    model: str
    nonce: str
    system_text: str
    r1_body: dict
    r1: ApiResult | None = None
    note: str = ""
    r2a: ApiResult | None = None
    r2a_tag: str = ""
    r2a_body: dict | None = None
    r2a_sent_at: float = 0.0

    @property
    def content(self) -> list[dict]:
        return self.r1.content if self.r1 else []

    @property
    def usable(self) -> bool:
        has_signed_thinking = any(
            b.get("type") == "thinking" and b.get("signature") for b in self.content
        )
        return bool(self.r1 and self.r1.ok and has_signed_thinking and tool_use_ids(self.content))


def start_replay_session(
    client: ProxyClient, model: str, *, effort: str, log: Callable[[str], None] = print
) -> ReplaySession:
    """R1 until it yields a signed thinking block and a tool call (two tries)."""
    nonce = new_nonce()
    system_text = FORWARD_SYSTEM_TEMPLATE.format(nonce=nonce)
    efforts = [effort] + (["high"] if effort != "high" else [])
    session = ReplaySession(model, nonce, system_text, r1_body={})
    for attempt_effort in efforts:
        body = build_r1_body(
            model, system_text=system_text, user_text=FORWARD_USER, effort=attempt_effort
        )
        session.r1_body = body
        session.r1 = client.messages(body)
        log(
            f"  R1 {model} effort={attempt_effort}: {session.r1.describe()} "
            f"{describe_blocks(session.r1.content)}"
        )
        if session.usable:
            session.note = ""
            return session
        if not session.r1.ok:
            session.note = f"R1 failed: {session.r1.describe()}"
            return session
        session.note = "R1 produced no signed thinking block plus tool_use"
    return session


def send_faithful_replay(
    client: ProxyClient, session: ReplaySession, log: Callable[[str], None] = print
) -> ApiResult:
    """R2a, streamed like production; tagged so the wire proof can find its log."""
    if session.r2a is not None:
        return session.r2a
    session.r2a_tag = new_nonce()
    session.r2a_body = build_replay_body(
        session.r1_body,
        session.content,
        FORWARD_RESULT_TEMPLATE.format(tag=session.r2a_tag),
        stream=True,
    )
    session.r2a_sent_at = time.time()
    session.r2a = client.messages(session.r2a_body)
    log(f"  R2a faithful replay (streamed): {session.r2a.describe()}")
    return session.r2a


def run_thinking_forward_check(
    client: ProxyClient,
    session: ReplaySession,
    log: Callable[[str], None] = print,
) -> tuple[str, str]:
    if not session.usable:
        return INCONCLUSIVE, session.note or "R1 unusable"
    r2a = send_faithful_replay(client, session, log)
    tampered_content, index = tamper_first_signature(session.content)
    if index is None:
        return INCONCLUSIVE, "no signed thinking block to tamper"
    tampered = build_replay_body(
        session.r1_body,
        tampered_content,
        FORWARD_RESULT_TEMPLATE.format(tag=new_nonce()),
    )
    # count_tokens is free and runs the same validation once the block reaches
    # Anthropic; a 200 there is not evidence either way, so only a signature 400
    # short-circuits the paid request.
    counted = client.count_tokens(count_tokens_body(tampered))
    log(f"  R2b tampered via count_tokens: {counted.describe()}")
    r2b = counted
    r2b_class = classify_tamper_response(counted)
    if r2b_class != TAMPER_REJECTED:
        r2b = client.messages(tampered)
        r2b_class = classify_tamper_response(r2b)
        log(f"  R2b tampered via messages: {r2b.describe()}")
    if r2b_class == TAMPER_REJECTED:
        log(f"  signature error text: {r2b.error_type}: {r2b.error_message}")
    return forward_verdict(r2a, r2b_class, r2b)


def run_binding_check(
    client: ProxyClient,
    session: ReplaySession,
    log: Callable[[str], None] = print,
) -> tuple[str, str]:
    if not session.usable:
        return INCONCLUSIVE, session.note or "R1 unusable"
    faithful_body = build_replay_body(
        session.r1_body,
        session.content,
        FORWARD_RESULT_TEMPLATE.format(tag=new_nonce()),
        stream=True,
    )
    faithful = client.messages(faithful_body, extra_betas=(THINKING_BINDING_BETA,))
    log(f"  B1 faithful replay + binding beta (streamed): {faithful.describe()}")
    diagnosis = faithful.headers.get("anthropic-thinking-prefix-mismatch")
    if diagnosis:
        log(f"  B1 diagnosis header: {diagnosis}")
    if faithful.status == 400 and BOUND_ELSEWHERE_MARKER in faithful.error_message:
        b1 = (FAIL, f"CRITICAL: a faithful replay was rejected: {faithful.error_message}")
    elif not faithful.ok:
        b1 = (INCONCLUSIVE, f"faithful replay failed ({faithful.describe()})")
    else:
        b1 = classify_input_transformations(faithful.body)
    log(f"  B1 {b1[0]}: {b1[1]}")

    old_word, new_word = BINDING_EDIT
    edited_body = build_replay_body(
        session.r1_body,
        session.content,
        FORWARD_RESULT_TEMPLATE.format(tag=new_nonce()),
        system_text=session.system_text.replace(old_word, new_word, 1),
        block_binding="error",
    )
    edited = client.messages(edited_body, extra_betas=(THINKING_BINDING_BETA,))
    log(f"  B2 one-word system edit + prefix_mismatch_behavior=error: {edited.describe()}")
    diagnosis = edited.headers.get("anthropic-thinking-prefix-mismatch")
    if diagnosis:
        log(f"  B2 diagnosis header: {diagnosis}")
    b2 = classify_binding_edit_probe(edited)
    log(f"  B2 {b2[0]}: {b2[1]}")
    return binding_verdict(b1, b2)


# ---------------------------------------------------------------------------
# Wire proof from the proxy's request log
# ---------------------------------------------------------------------------

_LOG_SECTION_RE = re.compile(r"^=== (.+?) ===\s*$")
_REQUEST_LOG_NAME_RE = re.compile(r"^v1-messages-\d{4}-\d{2}-\d{2}T")
_CCH_RE = re.compile(r"cch=[0-9a-fA-F]+;")


def split_request_log(text: str) -> dict[str, str]:
    """Section title -> body for one CLIProxy request log (first occurrence wins)."""
    sections: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []
    for line in text.splitlines():
        match = _LOG_SECTION_RE.match(line)
        if match:
            if current is not None and current not in sections:
                sections[current] = "\n".join(buffer)
            current, buffer = match.group(1).strip(), []
        else:
            buffer.append(line)
    if current is not None and current not in sections:
        sections[current] = "\n".join(buffer)
    return sections


def section_json(section: str) -> dict | None:
    """The JSON body of a log section (after `Body:` when the section has headers)."""
    if "\nBody:" in section or section.startswith("Body:"):
        section = section.split("Body:", 1)[1]
    start = section.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(section[start:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def request_log_version(sections: dict[str, str]) -> str | None:
    for line in sections.get("REQUEST INFO", "").splitlines():
        if line.startswith("Version:"):
            return line.split(":", 1)[1].strip() or None
    return None


def _request_log_candidates(log_dir: Path, since: float | None) -> list[tuple[float, Path]]:
    found: list[tuple[float, Path]] = []
    with os.scandir(log_dir) as entries:
        for entry in entries:
            if not _REQUEST_LOG_NAME_RE.match(entry.name):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if since is not None and mtime < since - 2:
                continue
            found.append((mtime, Path(entry.path)))
    found.sort(reverse=True)
    return found


def find_request_log(
    log_dir: Path,
    needle: str,
    *,
    since: float,
    timeout: float = 20.0,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Path | None:
    """The newest `/v1/messages` log written since *since* that contains *needle*.

    The proxy writes the file when the request completes, so poll briefly. A file
    without its `API REQUEST 1` section yet counts as not written.
    """
    needle_bytes = needle.encode()
    deadline = time.monotonic() + timeout
    while True:
        for _, path in _request_log_candidates(log_dir, since):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if needle_bytes in data and b"=== API REQUEST 1 ===" in data:
                return path
        if time.monotonic() >= deadline:
            return None
        sleep(poll)


def latest_request_log_version(log_dir: Path) -> str | None:
    """Binary version from the newest request log's REQUEST INFO header."""
    try:
        candidates = _request_log_candidates(log_dir, None)
    except OSError:
        return None
    for _, path in candidates[:3]:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(2048)
        except OSError:
            continue
        version = request_log_version(split_request_log(head))
        if version:
            return version
    return None


def _strip_cache_control(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_strip_cache_control(v) for v in value]
    return value


def _count_cache_control(value: Any) -> int:
    if isinstance(value, dict):
        own = 1 if "cache_control" in value else 0
        return own + sum(_count_cache_control(v) for v in value.values())
    if isinstance(value, list):
        return sum(_count_cache_control(v) for v in value)
    return 0


def _normalise_content(content: Any) -> list:
    """A string message or system becomes one text block, as the proxy rewrites it."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return _strip_cache_control(content) if isinstance(content, list) else []


def _normalise_system(system: Any) -> list:
    blocks = _normalise_content(system)
    out = []
    for block in blocks:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            block = dict(block)
            block["text"] = _CCH_RE.sub("cch=<signed>;", block["text"])
        out.append(block)
    return out


def _system_text(system: Any) -> str:
    return " ".join(
        str(b.get("text") or "") for b in _normalise_content(system) if isinstance(b, dict)
    )


def _thinking_fingerprints(body: dict) -> list[tuple[str, str, str]]:
    prints: list[tuple[str, str, str]] = []
    for message in _as_sequence(body.get("messages")):
        content = _as_mapping(message).get("content")
        for block in _as_sequence(content):
            block_map = _as_mapping(block)
            block_type = block_map.get("type")
            if block_type == "thinking":
                prints.append(
                    (
                        "thinking",
                        _digest(block_map.get("signature")),
                        _digest(block_map.get("thinking")),
                    )
                )
            elif block_type == "redacted_thinking":
                prints.append(("redacted_thinking", _digest(block_map.get("data")), ""))
    return prints


def _first_user(body: dict) -> dict | None:
    for message in _as_sequence(body.get("messages")):
        message_map = _as_mapping(message)
        if message_map.get("role") == "user":
            return message_map
    return None


def _tool_names(body: dict) -> list[str]:
    return [str(_as_mapping(t).get("name")) for t in _as_sequence(body.get("tools"))]


@dataclass
class WireDiff:
    model_client: Any
    model_upstream: Any
    system_blocks_client: int
    system_blocks_upstream: int
    system_identical: bool
    cch_resigned: bool
    claude_code_identity_upstream: bool
    messages_client: int
    messages_upstream: int
    inserted_system_messages: int
    first_user_identical: bool
    tools_client: list[str]
    tools_upstream: list[str]
    thinking_client: list[tuple[str, str, str]]
    thinking_upstream: list[tuple[str, str, str]]
    upstream_extra_keys: list[str]
    upstream_missing_keys: list[str]
    cache_control_upstream: int

    @property
    def thinking_in(self) -> int:
        return len(self.thinking_client)

    @property
    def thinking_out(self) -> int:
        return len(self.thinking_upstream)

    @property
    def signatures_identical(self) -> bool:
        return [p[:2] for p in self.thinking_client] == [p[:2] for p in self.thinking_upstream]


def diff_wire_bodies(client: dict, upstream: dict) -> WireDiff:
    """Structural comparison of what Nymeria sent and what the proxy forwarded."""
    client_system = client.get("system")
    upstream_system = upstream.get("system")
    client_roles = [_as_mapping(m).get("role") for m in _as_sequence(client.get("messages"))]
    upstream_roles = [_as_mapping(m).get("role") for m in _as_sequence(upstream.get("messages"))]
    client_first = _first_user(client)
    upstream_first = _first_user(upstream)
    first_identical = (
        client_first is not None
        and upstream_first is not None
        and _normalise_content(client_first.get("content"))
        == _normalise_content(upstream_first.get("content"))
    )
    raw_client_cch = _CCH_RE.findall(_system_text(client_system))
    raw_upstream_cch = _CCH_RE.findall(_system_text(upstream_system))
    return WireDiff(
        model_client=client.get("model"),
        model_upstream=upstream.get("model"),
        system_blocks_client=len(_normalise_content(client_system)),
        system_blocks_upstream=len(_normalise_content(upstream_system)),
        system_identical=_normalise_system(client_system) == _normalise_system(upstream_system),
        cch_resigned=raw_client_cch != raw_upstream_cch,
        claude_code_identity_upstream=any(
            marker in _system_text(upstream_system) for marker in CLOAK_MARKERS
        ),
        messages_client=len(client_roles),
        messages_upstream=len(upstream_roles),
        inserted_system_messages=upstream_roles.count("system") - client_roles.count("system"),
        first_user_identical=first_identical,
        tools_client=_tool_names(client),
        tools_upstream=_tool_names(upstream),
        thinking_client=_thinking_fingerprints(client),
        thinking_upstream=_thinking_fingerprints(upstream),
        upstream_extra_keys=sorted(set(upstream) - set(client)),
        upstream_missing_keys=sorted(set(client) - set(upstream)),
        cache_control_upstream=_count_cache_control(upstream),
    )


def wire_failures(diff: WireDiff) -> list[str]:
    failures: list[str] = []
    if diff.model_client != diff.model_upstream:
        failures.append(
            f"upstream model {diff.model_upstream!r} differs from {diff.model_client!r}"
        )
    if not diff.system_identical:
        detail = (
            " (Claude Code identity block present: cloaked)"
            if diff.claude_code_identity_upstream
            else ""
        )
        failures.append(
            "upstream system differs from Nymeria's beyond the cch digits "
            f"({diff.system_blocks_client} -> {diff.system_blocks_upstream} blocks){detail}"
        )
    if diff.inserted_system_messages > 0:
        failures.append(
            f"{diff.inserted_system_messages} role=system message(s) inserted (Nymeria's "
            "prompt relocated: cloaked)"
        )
    if not diff.first_user_identical:
        failures.append("first user message rewritten (date reminder or cloak edit)")
    if diff.tools_client != diff.tools_upstream:
        renamed = sum(1 for a, b in zip(diff.tools_client, diff.tools_upstream) if a != b)
        failures.append(
            f"tool names changed ({len(diff.tools_client)} -> {len(diff.tools_upstream)} "
            f"tools, {renamed} renamed)"
        )
    if diff.thinking_in != diff.thinking_out:
        failures.append(
            f"thinking blocks: client {diff.thinking_in}, upstream {diff.thinking_out} "
            "(dropped by the proxy)"
        )
    elif not diff.signatures_identical:
        failures.append("thinking signatures changed in transit (not byte-identical)")
    elif diff.thinking_client != diff.thinking_upstream:
        failures.append("thinking text changed in transit")
    injected = [key for key in diff.upstream_extra_keys if key in CLOAK_ONLY_UPSTREAM_KEYS]
    if injected:
        failures.append(f"proxy injected {', '.join(injected)} (cloak-only rewrites)")
    return failures


def run_wire_proof(
    log_dir: Path,
    session: ReplaySession,
    *,
    log: Callable[[str], None] = print,
    timeout: float = 20.0,
) -> tuple[str, str]:
    if not session.r2a_tag:
        return INCONCLUSIVE, "no tagged replay was sent"
    path = find_request_log(log_dir, session.r2a_tag, since=session.r2a_sent_at, timeout=timeout)
    if path is None:
        return INCONCLUSIVE, (
            f"no request log containing the probe tag appeared in {log_dir} "
            "(request-log off, or a different directory?)"
        )
    sections = split_request_log(path.read_text(encoding="utf-8", errors="replace"))
    client_body = section_json(sections.get("REQUEST BODY", ""))
    upstream_body = section_json(sections.get("API REQUEST 1", ""))
    attempts = sum(1 for title in sections if title.startswith("API REQUEST "))
    log(f"  log: {path.name} (proxy {request_log_version(sections) or 'version unknown'})")
    if attempts > 1:
        log(f"  note: {attempts} upstream attempts logged; diffing API REQUEST 1")
    if client_body is None or upstream_body is None:
        return INCONCLUSIVE, "request log found but a body could not be parsed"
    diff = diff_wire_bodies(client_body, upstream_body)
    log(
        f"  system: {diff.system_blocks_client} -> {diff.system_blocks_upstream} blocks, "
        f"identical except cch: {_yes(diff.system_identical)} "
        f"(cch re-signed: {_yes(diff.cch_resigned)}, Claude Code identity upstream: "
        f"{_yes(diff.claude_code_identity_upstream)})"
    )
    log(
        f"  messages: {diff.messages_client} -> {diff.messages_upstream}, inserted "
        f"role=system: {diff.inserted_system_messages}, first user message unchanged: "
        f"{_yes(diff.first_user_identical)}"
    )
    log(f"  tools: {diff.tools_client} -> {diff.tools_upstream}")
    log(
        f"  thinking blocks: {diff.thinking_in} -> {diff.thinking_out}, signatures "
        f"byte-identical: {_yes(diff.signatures_identical and diff.thinking_in == diff.thinking_out)}"
    )
    log(
        f"  upstream extra keys: {diff.upstream_extra_keys}, missing keys: "
        f"{diff.upstream_missing_keys}, cache_control markers upstream: "
        f"{diff.cache_control_upstream}"
    )
    failures = wire_failures(diff)
    if failures:
        return FAIL, "; ".join(failures)
    return PASS, "uncloaked and forwarded: upstream body matches Nymeria's except the cch digits"


def _yes(value: bool) -> str:
    return "yes" if value else "no"


# ---------------------------------------------------------------------------
# Behavioural recall (informational)
# ---------------------------------------------------------------------------

# Wording matters: asking Opus 5.5 to reveal its "reasoning" trips the
# reasoning_extraction classifier (2026-10-15), so neither turn mentions it.
RECALL_SYSTEM = (
    "You are a careful test assistant playing a short two-step memory game with the user. "
    "Use tools when asked."
)
# The digit-sum condition forces a private check, so adaptive thinking engages
# at medium effort and the summary tends to carry the number (the ground truth);
# without it Opus 4.8 often skipped thinking and every trial was unverifiable.
RECALL_USER = (
    "Let's play a two-step memory game. Step 1: silently pick a random 8-digit number "
    "(first digit not zero, not a simple pattern such as 12345678) whose digits add up "
    "to an even total; check that privately and pick again if it does not. Keep the "
    "number secret: do NOT write it in your reply text and do NOT pass it to any tool. "
    "Once you have picked it, call the `ready` tool (no arguments). Step 2 will arrive "
    "in the tool result."
)
RECALL_RESULT = (
    "Ready received. Step 2: tell me the secret number you picked in step 1. Reply with "
    "only the 8 digits. If you cannot recall the exact number, reply exactly UNKNOWN "
    "instead of guessing."
)
_DIGITS8_RE = re.compile(r"(?<!\d)(\d[\d,\- ]{6,12}\d)(?!\d)")


def digits8(text: str) -> list[str]:
    """8-digit numbers in *text*, allowing `,`, `-` and space group separators."""
    found = []
    for match in _DIGITS8_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", match.group(1))
        if len(digits) == 8:
            found.append(digits)
    return found


RECALL_OUTCOMES = (
    "hit",
    "miss",
    "unknown",
    "refusal",
    "unverifiable",
    "leaked",
    "error",
)


def score_recall_trial(
    *,
    truth: list[str],
    leaked: list[str],
    r2_ok: bool,
    r2_stop_reason: str | None,
    answer: str,
) -> str:
    """One trial's outcome; only an exact match with R1's own summary is a hit."""
    if leaked:
        return "leaked"
    if not r2_ok:
        return "error"
    if r2_stop_reason == "refusal":
        return "refusal"
    if not truth:
        return "unverifiable"
    given = digits8(answer)
    if any(value in truth for value in given):
        return "hit"
    if not given and "UNKNOWN" in answer.upper():
        return "unknown"
    return "miss"


def summarize_recall(outcomes: list[str]) -> str:
    counts = Counter(outcomes)
    verified = counts["hit"] + counts["miss"] + counts["unknown"]
    detail = ", ".join(f"{name} {counts[name]}" for name in RECALL_OUTCOMES if counts[name])
    return f"recall {counts['hit']}/{verified} verified ({detail or 'no trials'})"


def run_recall_trial(client: ProxyClient, model: str, *, effort: str) -> tuple[str, str]:
    """One recall trial: (outcome, structure-only detail for the log)."""
    r1_body = build_r1_body(
        model, system_text=RECALL_SYSTEM, user_text=RECALL_USER, effort=effort, max_tokens=4000
    )
    r1 = client.messages(r1_body)
    if not r1.ok:
        return "error", f"R1 {r1.describe()}"
    content = r1.content
    if r1.stop_reason == "refusal":
        return "refusal", f"R1 refused {_refusal_category(r1)}"
    if not tool_use_ids(content):
        return "error", f"R1 made no tool call {describe_blocks(content)}"
    thinking_text = " ".join(
        str(b.get("thinking") or "") for b in content if b.get("type") == "thinking"
    )
    visible = " ".join(str(b.get("text") or "") for b in content if b.get("type") == "text")
    tool_inputs = json.dumps([b.get("input") for b in content if b.get("type") == "tool_use"])
    r2 = client.messages(build_replay_body(r1_body, content, RECALL_RESULT, max_tokens=2000))
    answer = " ".join(str(b.get("text") or "") for b in r2.content if b.get("type") == "text")
    truth = digits8(thinking_text)
    outcome = score_recall_trial(
        truth=truth,
        leaked=digits8(visible + " " + tool_inputs),
        r2_ok=r2.ok,
        r2_stop_reason=r2.stop_reason,
        answer=answer,
    )
    detail = f"R1 {describe_blocks(content)}, truth candidates {len(truth)}, R2 {r2.describe()}"
    if r2.stop_reason == "refusal":
        detail += f" {_refusal_category(r2)}"
    return outcome, detail


def _refusal_category(result: ApiResult) -> str:
    category = _as_mapping(result.body.get("stop_details")).get("category")
    return f"(category={category!r})"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Smoke-test the CLIProxy Claude route Nymeria depends on.",
    )
    p.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://localhost:8317"))
    p.add_argument("--api-key", default=os.getenv("ANTHROPIC_API_KEY", ""))
    p.add_argument(
        "--model",
        default="claude-sonnet-4-5-20250929",
        help="Model for the identity, visible-thinking and control probes.",
    )
    p.add_argument(
        "--auth-dir",
        action="append",
        default=None,
        help="Host-side CLIProxy auth directory to inspect; can be passed more than once.",
    )
    p.add_argument(
        "--config-path",
        action="append",
        default=None,
        help=(
            "Host-side CLIProxy config.yaml to inspect; can be passed more than once. The "
            "first existing one is treated as the live config."
        ),
    )
    p.add_argument(
        "--skip-auth-file-check",
        action="store_true",
        help="Skip local tool_prefix_disabled validation, useful when probing a remote proxy.",
    )
    p.add_argument(
        "--skip-cloak-state-report",
        action="store_true",
        help="Skip the local cloak posture report (and the version lookup).",
    )
    p.add_argument(
        "--management-key",
        default=os.getenv("CLIPROXY_MANAGEMENT_KEY", ""),
        help="CLIProxy management key, used only to read the binary version (X-CPA-VERSION).",
    )
    p.add_argument(
        "--management-url",
        default="",
        help="Management API base URL (default: --base-url).",
    )
    p.add_argument(
        "--check-thinking",
        action="store_true",
        help="Stream an extended-thinking probe and fail unless thinking_delta chunks arrive.",
    )
    p.add_argument(
        "--check-thinking-forward",
        action="store_true",
        help="Prove thinking blocks reach Anthropic: faithful replay 200, tampered replay 400.",
    )
    p.add_argument(
        "--forward-model",
        default="claude-opus-5-5",
        help="Target model for the thinking replay checks.",
    )
    p.add_argument(
        "--control-model",
        default="claude-opus-4-8",
        help="Known-good control for the forward and recall checks ('none' to skip).",
    )
    p.add_argument(
        "--request-log-dir",
        default=None,
        help=(
            "Host path of the proxy's request logs (request-log: true), for the wire proof, "
            "e.g. CLIProxyAPI-main/temp/latest/logs."
        ),
    )
    p.add_argument(
        "--check-binding",
        action="store_true",
        help="Check the preserved-thinking binding through the proxy.",
    )
    p.add_argument(
        "--binding-model",
        default=None,
        help="Model for the binding check (default: --forward-model).",
    )
    p.add_argument(
        "--check-recall",
        type=int,
        default=0,
        metavar="N",
        help="Informational recall trials per model (target and control).",
    )
    p.add_argument(
        "--probe-effort",
        default="medium",
        help="output_config.effort for the replay and recall requests.",
    )
    p.add_argument(
        "--skip-control-probe",
        action="store_true",
        help="Skip the python-requests control probe.",
    )
    return p


class _Run:
    def __init__(self, plan: list[str]) -> None:
        self.plan = plan
        self.results: list[CheckResult] = []
        self._step = 0

    def step(self, title: str) -> None:
        self._step += 1
        print(f"\n[{self._step}/{len(self.plan)}] {title}")

    def record(self, name: str, status: str, summary: str) -> None:
        self.results.append(CheckResult(name, status, summary))
        print(f"  {status}: {summary}")


def _resolve_binary_version(
    args: argparse.Namespace, base: str
) -> tuple[tuple[int, int, int] | None, str]:
    if args.management_key:
        info = fetch_management_info(args.management_url or base, args.management_key)
        if info.error:
            print(f"  WARN: management API unreachable: {info.error}")
        else:
            parts = [f"binary: {info.version or 'unknown'} (X-CPA-VERSION, HTTP {info.status})"]
            if info.commit:
                parts.append(f"commit {info.commit}")
            if info.request_log is not None:
                parts.append(f"request-log {str(info.request_log).lower()}")
            print("  " + ", ".join(parts))
            if info.status in (401, 403):
                print("  WARN: management key rejected; the version header is still valid")
            version = parse_cliproxy_version(info.version)
            if version:
                return version, "X-CPA-VERSION"
    if args.request_log_dir and Path(args.request_log_dir).is_dir():
        raw = latest_request_log_version(Path(args.request_log_dir))
        version = parse_cliproxy_version(raw)
        if version:
            print(f"  binary: {raw} (newest request log)")
            return version, "request log"
    return None, ""


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if not args.api_key:
        print("ERROR: --api-key or $ANTHROPIC_API_KEY required", file=sys.stderr)
        return 2
    if args.check_recall < 0:
        print("ERROR: --check-recall needs a non-negative trial count", file=sys.stderr)
        return 2

    base = args.base_url
    if base.endswith("/v1"):
        base = base[:-3]
    control_model = None if args.control_model.lower() == "none" else args.control_model
    binding_model = args.binding_model or args.forward_model

    plan = []
    if not args.skip_auth_file_check:
        plan.append("auth")
    if not args.skip_cloak_state_report:
        plan.append("cloak")
    plan.append("identity")
    if args.check_thinking:
        plan.append("visible")
    if args.check_thinking_forward:
        plan.append("forward")
    if args.request_log_dir:
        plan.append("wire")
    if args.check_binding:
        plan.append("binding")
    if args.check_recall:
        plan.append("recall")
    if not args.skip_control_probe:
        plan.append("control")
    run = _Run(plan)

    print(f"Probing {base} (identity model {args.model})")
    auth_dirs = discover_auth_dirs(args.auth_dir) if not args.skip_auth_file_check else []

    if "auth" in plan:
        run.step("Claude auth files: tool_prefix_disabled")
        code = print_tool_prefix_check(auth_dirs)
        run.record(
            "auth files",
            FAIL if code else PASS,
            "tool_prefix_disabled missing" if code else "tool_prefix_disabled checked",
        )

    inspection: CloakInspection | None = None
    if "cloak" in plan:
        run.step("Cloak posture: live config (v7/v8 layouts), auth files, binary version")
        version, _ = _resolve_binary_version(args, base)
        inspection = inspect_cloak_state(
            auth_dirs, discover_config_paths(args.config_path), version
        )
        code = _print_cloak_inspection(inspection)
        run.record(
            "cloak posture",
            FAIL if code else PASS,
            "Nymeria-breaking cloak configuration"
            if code
            else f"clean for binary {format_version(version)}",
        )

    run.step(
        f"Identity probe: User-Agent {CLIPROXY_CLAUDE_USER_AGENT} + Nymeria Anthropic-Beta "
        "+ billing block (production path)"
    )
    live_ok = True
    try:
        good = probe(
            base,
            args.api_key,
            args.model,
            CLIPROXY_CLAUDE_USER_AGENT,
            use_billing_block=True,
            anthropic_beta=SAFE_CLAUDE_OAUTH_BETA_HEADER,
        )
    except Exception as e:
        run.record("identity", FAIL, f"probe request errored: {e}")
        live_ok = False
        good = None

    if good is not None:
        text = _response_text(good)
        tokens = good.get("usage", {}).get("input_tokens", -1)
        tier = good.get("usage", {}).get("service_tier", "?")
        print(f"  text:   {text[:140]!r}")
        print(f"  tokens: input={tokens}  tier={tier}")
        if good.get("stop_reason") == "refusal":
            # A safety classifier declined the probe itself (HTTP 200, empty
            # content). The identity-override prompt reads as a jailbreak to the
            # broader classifiers: claude-opus-5-5 refuses it as "cyber"
            # (2026-09-23). The cloak gate is proxy-side, so another model can
            # give the verdict.
            category = (good.get("stop_details") or {}).get("category")
            run.record(
                "identity",
                INCONCLUSIVE,
                f"the model refused the probe (category={category!r}); the request reached "
                "the model, retry with another --model (e.g. claude-sonnet-5)",
            )
        elif any(marker in text for marker in CLOAK_MARKERS):
            run.record(
                "identity",
                FAIL,
                "CLOAK ACTIVE: the reply carries Claude Code identity markers; check the cloak "
                "posture above and that providers.py headers reach the proxy unmodified",
            )
        elif "PROBE-AGENT" not in text:
            run.record(
                "identity",
                FAIL,
                "probe identity NYMERIA-CLOAK-PROBE-AGENT not echoed back: the system prompt "
                "may be overridden or relocated",
            )
        elif tier != "standard":
            run.record(
                "identity",
                FAIL,
                f"service_tier={tier!r}, expected 'standard' (subscription tier); Anthropic may "
                "have routed this to the extra-usage balance",
            )
        else:
            note = (
                "" if args.request_log_dir else " (weak evidence on v7.2+; add --request-log-dir)"
            )
            run.record(
                "identity",
                PASS,
                f"Nymeria identity echoed at the subscription tier, no cloak markers{note}",
            )

    def skipped(name: str) -> None:
        run.record(name, INCONCLUSIVE, "skipped: the production probe could not reach the proxy")

    if "visible" in plan:
        run.step("Visible thinking: streamed thinking_delta with Nymeria's Anthropic-Beta")
        print(f"  beta: {SAFE_CLAUDE_OAUTH_BETA_HEADER}")
        if not live_ok:
            skipped("visible thinking")
        else:
            try:
                thinking_chunks, signature_chunks, text_chunks, preview = probe_visible_thinking(
                    base, args.api_key, args.model
                )
            except Exception as e:
                run.record("visible thinking", FAIL, f"thinking probe errored: {e}")
            else:
                print(
                    f"  chunks: thinking_delta={thinking_chunks} "
                    f"signature_delta={signature_chunks} text_delta={text_chunks}"
                )
                if preview:
                    print(f"  preview: {preview[:180]!r}")
                if thinking_chunks < 1 and signature_chunks < 1:
                    run.record(
                        "visible thinking",
                        INCONCLUSIVE,
                        "the model did no thinking on this prompt; run it again",
                    )
                elif thinking_chunks < 1:
                    run.record(
                        "visible thinking",
                        FAIL,
                        f"no thinking text arrived; confirm the proxy did not add "
                        f"{REDACT_THINKING_BETA!r} upstream",
                    )
                else:
                    run.record("visible thinking", PASS, "thinking text received")

    client = ProxyClient(base, args.api_key)
    sessions: dict[str, ReplaySession] = {}

    def session_for(model: str) -> ReplaySession:
        if model not in sessions:
            sessions[model] = start_replay_session(client, model, effort=args.probe_effort)
        return sessions[model]

    def guarded(name: str, action: Callable[[], tuple[str, str]]) -> None:
        if not live_ok:
            skipped(name)
            return
        try:
            status, summary = action()
        except ProxyTransportError as e:
            status, summary = FAIL, f"proxy unreachable: {e}"
        run.record(name, status, summary)

    if "forward" in plan:
        run.step("Thinking forward: R1, faithful R2a (expect 200), tampered R2b (expect 400)")
        for model in [args.forward_model] + ([control_model] if control_model else []):
            role = "target" if model == args.forward_model else "control"
            guarded(
                f"thinking forward ({model}, {role})",
                lambda model=model: run_thinking_forward_check(client, session_for(model)),
            )

    if "wire" in plan:
        run.step(f"Wire proof: client body vs API REQUEST 1 ({args.forward_model})")
        log_dir = Path(args.request_log_dir)

        def wire() -> tuple[str, str]:
            if not log_dir.is_dir():
                return INCONCLUSIVE, f"{log_dir} is not a directory on this host"
            session = session_for(args.forward_model)
            if not session.usable:
                return INCONCLUSIVE, session.note or "R1 unusable"
            send_faithful_replay(client, session)
            return run_wire_proof(log_dir, session)

        guarded("wire proof", wire)

    if "binding" in plan:
        run.step(f"Preserved-thinking binding ({binding_model}, beta {THINKING_BINDING_BETA})")
        guarded("binding", lambda: run_binding_check(client, session_for(binding_model)))

    if "recall" in plan:
        run.step(f"Recall (informational): {args.check_recall} trial(s) per model")
        for model in [args.forward_model] + ([control_model] if control_model else []):
            if not live_ok:
                skipped(f"recall ({model})")
                continue
            outcomes = []
            for trial in range(1, args.check_recall + 1):
                try:
                    outcome, detail = run_recall_trial(client, model, effort=args.probe_effort)
                except ProxyTransportError as e:
                    outcome, detail = "error", f"proxy unreachable: {e}"
                print(f"  {model} trial {trial}: {outcome} ({detail})")
                outcomes.append(outcome)
            run.record(f"recall ({model})", INFO, summarize_recall(outcomes))

    if "control" in plan:
        run.step(
            f"Control probe: User-Agent {CONTROL_USER_AGENT}, no billing block "
            "(cloaks unless an override is configured)"
        )
        try:
            bad = probe(base, args.api_key, args.model, CONTROL_USER_AGENT, use_billing_block=False)
        except Exception as e:
            run.record("control", WARN, f"control probe errored: {e}")
        else:
            bad_text = _response_text(bad)
            print(f"  text:   {bad_text[:140]!r}")
            print(f"  tokens: input={bad.get('usage', {}).get('input_tokens', -1)}")
            status, summary = control_verdict(
                any(marker in bad_text for marker in CLOAK_MARKERS), inspection
            )
            run.record("control", status, summary)

    print("\nSummary:")
    for result in run.results:
        print(f"  {result.status:<12} {result.name}: {result.summary}")
    code = overall_exit_code(run.results)
    verdict = {0: "PASS", 1: "FAIL", 2: "INCONCLUSIVE"}[code]
    print(f"\nResult: {verdict}")
    return code


def control_verdict(cloaked: bool, inspection: CloakInspection | None) -> tuple[str, str]:
    """Judge the python-requests control against the inspected cloak posture."""
    override = bool(inspection and inspection.override_in_force)
    version = inspection.binary_version if inspection else None
    if cloaked:
        if override and version is not None and version >= UA_CLOAK_SKIP_BEFORE:
            return FAIL, (
                "the control was cloaked although the inspected config sets an override: "
                "the running proxy is not using that config"
            )
        if override:
            return INFO, "cloak triggered on the control (this binary ignores the override key)"
        return INFO, "cloak still triggers on a non-claude-cli client (the gate is live)"
    if override:
        return INFO, "cloak did not trigger: expected, a cloak override is configured"
    return WARN, (
        "cloak did not trigger on the control and no override was inspected: the running "
        "proxy may carry an override the inspected files do not show"
    )


if __name__ == "__main__":
    sys.exit(main())
