"""CLIProxy smoke test: config layouts, cloak posture and the binary version gate.

Fixtures are built from the documented config STRUCTURE (v7 top-level keys, the
v8 `upstream`/`api-keys`/`observability` layout of `config_v8.go`), never from a
real config or auth file.
"""

import email.message
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "check_cliproxy_cloak.py"
SPEC = importlib.util.spec_from_file_location("check_cliproxy_cloak_config", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
cloak = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cloak)


V7_CONFIG = {
    "port": 8317,
    "api-keys": ["client-key"],
    "request-log": True,
    "disable-claude-cloak-mode": True,
    "claude-header-defaults": {"user-agent": "claude-cli/2.1.280 (external, cli)"},
    "claude-api-key": [{"api-key": "k1", "cloak": {"mode": "never"}}],
}

V8_CONFIG = {
    "config-version": 8,
    "server": {"port": 8317},
    "access": {"api-keys": ["client-key"]},
    "observability": {"logs": {"request-log": True}},
    "upstream": {
        "claude": {
            "disable-claude-cloak-mode": True,
            "disable-cloaking-model-list": True,
            "header-defaults": {"user-agent": "claude-cli/2.1.280 (external, cli)"},
        }
    },
    "api-keys": {
        "claude": [
            {
                "name": "claude-1",
                "base-url": "https://api.anthropic.com",
                "keys": [{"api-key": "k1"}, {"api-key": "k2", "cloak": {"mode": "always"}}],
            }
        ]
    },
}


# ---------------------------------------------------------------------------
# Layout parsing
# ---------------------------------------------------------------------------


def test_v7_layout_reads_top_level_keys():
    view = cloak.parse_cliproxy_config(V7_CONFIG)

    assert view.layout == "v7"
    assert view.cloak_override is True
    assert view.cloak_override_key == "disable-claude-cloak-mode"
    assert view.request_log is True
    assert view.header_defaults["user-agent"].startswith("claude-cli/2.1.280")
    assert [label for label, _ in view.claude_keys] == ["claude-api-key[0]"]


def test_v8_layout_reads_upstream_and_grouped_api_keys():
    view = cloak.parse_cliproxy_config(V8_CONFIG)

    assert view.layout == "v8"
    assert view.cloak_override is True
    assert view.cloak_override_key == "upstream.claude.disable-claude-cloak-mode"
    assert view.request_log is True
    assert view.model_list_cloak_disabled is True
    assert view.header_defaults["user-agent"].startswith("claude-cli/2.1.280")
    # Each key mapping inside each group is one credential; cloak lives per key.
    assert [label for label, _ in view.claude_keys] == [
        "api-keys.claude[0].keys[0]",
        "api-keys.claude[0].keys[1]",
    ]
    assert view.claude_keys[1][1]["cloak"] == {"mode": "always"}


def test_v8_canonical_cloak_key_wins_over_the_legacy_spelling():
    # flattenV8 copies the canonical path over the top-level one by presence,
    # so an explicit false there beats a stale legacy true.
    data = {
        "disable-claude-cloak-mode": True,
        "upstream": {"claude": {"disable-claude-cloak-mode": False}},
    }

    view = cloak.parse_cliproxy_config(data)

    assert view.layout == "mixed"
    assert view.cloak_override is False
    assert view.cloak_override_key == "upstream.claude.disable-claude-cloak-mode"


def test_earlier_v8_oauth_spelling_is_honoured_when_canonical_is_absent():
    data = {
        "config-version": 8,
        "oauth": {"providers": {"claude": {"disable-claude-cloak-mode": True}}},
    }

    view = cloak.parse_cliproxy_config(data)

    assert view.cloak_override is True
    assert view.cloak_override_key == "oauth.providers.claude.disable-claude-cloak-mode"


def test_quoted_cloak_override_is_invalid_not_true():
    view = cloak.parse_cliproxy_config({"disable-claude-cloak-mode": "true"})

    assert view.cloak_override is None
    assert view.cloak_override_invalid is True
    posture = cloak.evaluate_cloak_posture(view, "config.yaml", [], (8, 0, 29))
    assert any("not a YAML boolean" in line for line in posture.failures)


def test_v8_grouped_key_forced_cloak_fails_the_static_check(tmp_path: Path):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(V8_CONFIG), encoding="utf-8")  # JSON is valid YAML

    _, _, failures = cloak.collect_cloak_state_findings([], [config], (8, 0, 29))

    assert any("api-keys.claude[0].keys[1].cloak.mode=always" in line for line in failures)


# ---------------------------------------------------------------------------
# Effective cloak posture, judged per binary version
# ---------------------------------------------------------------------------


def _view(data: dict):
    return cloak.parse_cliproxy_config(data)


def _auth(tmp_path: Path, **fields):
    path = tmp_path / "claude-x.json"
    return cloak.auth_cloak_state(path, {"type": "claude", **fields})


@pytest.mark.parametrize(
    ("version", "config", "auth_fields", "fails", "warning_fragment"),
    [
        # v7.1.x skips cloaking for the claude-cli UA: no override needed.
        ((7, 1, 61), {"port": 8317}, {}, False, "before upgrading"),
        # Every v7.2+ binary cloaks Nymeria without an override.
        ((7, 3, 20), {"port": 8317}, {}, True, None),
        ((8, 0, 29), {"config-version": 8}, {}, True, None),
        # Global key: uncloaked.
        ((8, 0, 29), V8_CONFIG, {}, False, None),
        ((7, 3, 20), {"disable-claude-cloak-mode": True}, {}, False, None),
        # Per-credential never: uncloaked, but fragile across re-login.
        ((8, 0, 29), {"config-version": 8}, {"cloak_mode": "never"}, False, "re-login"),
        # A credential's own "always" beats the global never.
        ((8, 0, 29), V8_CONFIG, {"cloak_mode": "always"}, True, None),
        # Unknown binary: warn, never fail on the missing override alone.
        (None, {"port": 8317}, {}, False, "binary version unknown"),
    ],
)
def test_cloak_posture_version_gate(
    tmp_path, version, config, auth_fields, fails, warning_fragment
):
    posture = cloak.evaluate_cloak_posture(
        _view(config), "config.yaml", [_auth(tmp_path, **auth_fields)], version
    )

    assert bool(posture.failures) is fails, posture.failures
    if warning_fragment:
        assert any(warning_fragment in line for line in posture.warnings), posture.warnings


def test_missing_override_failure_names_the_fix(tmp_path):
    posture = cloak.evaluate_cloak_posture(
        _view({"port": 8317}), "config.yaml", [_auth(tmp_path)], (7, 3, 20)
    )

    assert len(posture.failures) == 1
    assert "cloaks every Nymeria Claude request" in posture.failures[0]
    assert "disable-claude-cloak-mode: true" in posture.failures[0]
    assert posture.effective_modes == {str(tmp_path / "claude-x.json"): "auto"}
    assert posture.override_in_force is False


def test_remote_proxy_without_a_live_config_is_unknown_not_failed():
    # No config inspected: the global key is unknown, so a v8 binary is a
    # warning pointing at the wire proof, not a false failure.
    posture = cloak.evaluate_cloak_posture(None, None, [], (8, 0, 29))

    assert posture.failures == []
    assert posture.effective_modes == {"(no Claude auth file inspected)": "unknown"}
    assert any("wire proof" in line for line in posture.warnings)


def test_v8_layout_fails_on_a_v7_binary():
    posture = cloak.evaluate_cloak_posture(_view(V8_CONFIG), "config.yaml", [], (7, 1, 61))

    assert any("cannot read" in line for line in posture.failures)


def test_nested_attribute_cloak_mode_is_ignored_like_the_proxy(tmp_path):
    state = _auth(tmp_path, attributes={"cloak_mode": "never"})

    assert state.cloak_mode is None
    assert state.nested_keys == ["cloak_mode"]
    posture = cloak.evaluate_cloak_posture(
        _view({"port": 8317}), "config.yaml", [state], (8, 0, 29)
    )
    assert posture.failures  # still cloaked: the nested value has no effect


def test_live_config_is_the_first_non_example_file(tmp_path: Path):
    example = tmp_path / "config.yaml.example"
    example.write_text("disable-claude-cloak-mode: true\n", encoding="utf-8")
    live = tmp_path / "config.yaml"
    live.write_text("port: 8317\n", encoding="utf-8")

    inspection = cloak.inspect_cloak_state([], [example, live], (8, 0, 29))

    # The example's override must not count as the running proxy's.
    assert inspection.live_config == live
    assert inspection.failures


def test_unreadable_auth_files_are_reported(tmp_path: Path, monkeypatch):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    (auth_dir / "locked.json").write_text("{}", encoding="utf-8")
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "locked.json":
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    inspection = cloak.inspect_cloak_state([auth_dir], [], None)

    assert any("1 auth JSON file(s) could not be read" in w for w in inspection.warnings)


# ---------------------------------------------------------------------------
# Binary version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("v7.1.61", (7, 1, 61)),
        ("8.0.29", (8, 0, 29)),
        (" v7.10.2-rc1 ", (7, 10, 2)),
        ("dev", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_cliproxy_version(raw, expected):
    assert cloak.parse_cliproxy_version(raw) == expected


def test_version_gate_compares_numerically_not_lexically():
    # "7.10" > "7.2" numerically; a string compare would say otherwise.
    assert cloak.parse_cliproxy_version("v7.10.0") >= cloak.UA_CLOAK_SKIP_BEFORE
    assert cloak.parse_cliproxy_version("v7.1.99") < cloak.UA_CLOAK_SKIP_BEFORE


class _Response:
    def __init__(self, status: int, headers: email.message.Message, body: bytes):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _headers(**values: str) -> email.message.Message:
    message = email.message.Message()
    for key, value in values.items():
        message[key.replace("_", "-")] = value
    return message


def test_management_version_and_request_log_from_a_good_key():
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return _Response(
            200,
            _headers(X_CPA_VERSION="v8.0.29", X_CPA_COMMIT="abc123"),
            b'{"request-log": true}',
        )

    info = cloak.fetch_management_info("http://proxy:8317/", "mgmt-key", opener=opener)

    assert seen["url"] == "http://proxy:8317/v0/management/request-log"
    assert seen["auth"] == "Bearer mgmt-key"
    assert (info.status, info.version, info.commit, info.request_log) == (
        200,
        "v8.0.29",
        "abc123",
        True,
    )


def test_management_version_survives_a_rejected_key():
    # The middleware stamps X-CPA-VERSION before the key check.
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            _headers(X_CPA_VERSION="v7.1.61"),
            io.BytesIO(b'{"error":"invalid management key"}'),
        )

    info = cloak.fetch_management_info("http://proxy:8317", "wrong", opener=opener)

    assert (info.status, info.version, info.request_log) == (401, "v7.1.61", None)


def test_management_unreachable_is_reported_not_raised():
    def opener(request, timeout):
        raise urllib.error.URLError("connection refused")

    info = cloak.fetch_management_info("http://proxy:8317", "k", opener=opener)

    assert info.version is None
    assert info.error and "connection refused" in info.error
