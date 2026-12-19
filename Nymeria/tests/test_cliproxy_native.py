"""Native (no-Docker) CLIProxy: the pinned install, the shared config writer,
the supervisor slim runs, and the wizard's third endpoint option.

Supervisor tests drive REAL child processes: a tiny stand-in proxy (written
per test) that reads ``-config`` like the real binary, listens on the
configured port, and checks the management secret, so spawn, adopt, respawn,
stop and the parent-death tie are observed, not mocked.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import textwrap
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest
import yaml

from nymeria.cliproxy import native
from nymeria.cliproxy.native import (
    NativeProxyError,
    NativeProxySupervisor,
    install_binary,
    platform_key,
    render_config_yaml,
    write_native_config,
)

# --- helpers ------------------------------------------------------------------------

FAKE_PROXY = textwrap.dedent(
    r'''
    import json, os, re, sys, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    # A lifetime cap: a crashed test or a mutation run (job object disabled)
    # must never strand a stand-in holding a port for the rest of the day.
    threading.Timer(600, lambda: os._exit(0)).start()

    config = open(sys.argv[sys.argv.index("-config") + 1], encoding="utf-8").read()
    port = int(re.search(r"^port: (\d+)", config, re.M).group(1))
    host = re.search(r'^host: "([^"]+)"', config, re.M).group(1)
    secret = re.search(r'secret-key: "([^"]+)"', config).group(1)
    with open("env.json", "w", encoding="utf-8") as fh:
        json.dump(dict(os.environ), fh)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/v0/management/"):
                with open("mgmt_hits.txt", "a", encoding="utf-8") as hits:
                    hits.write(self.headers.get("Authorization", "") + "\n")
                ok = self.headers.get("Authorization") == f"Bearer {secret}"
                self.send_response(200 if ok else 401)
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    ThreadingHTTPServer((host, port), Handler).serve_forever()
    '''
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.0):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False


def _wait_for(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def fake_proxy(tmp_path):
    script = tmp_path / "fake_proxy.py"
    script.write_text(FAKE_PROXY, encoding="utf-8")
    return script


def _supervisor_class(script: Path):
    class FakeBinarySupervisor(NativeProxySupervisor):
        def argv(self) -> list[str]:
            return [sys.executable, str(script), "-config", str(self.layout.config)]

    return FakeBinarySupervisor


def _deployment(tmp_path: Path, port: int, secret: str = "cpm-secret") -> Path:
    directory = tmp_path / "cliproxy"
    write_native_config(
        directory, management_secret=secret, gatekeeper_key="cpx-gate", port=port
    )
    return directory


def _start_foreign(script: Path, tmp_path: Path, port: int, secret: str) -> subprocess.Popen:
    """A proxy NOT started by a supervisor (someone else's, or the wizard's)."""
    other = tmp_path / f"other-{secret}"
    write_native_config(other, management_secret=secret, gatekeeper_key="cpx-x", port=port)
    proc = subprocess.Popen(
        [sys.executable, str(script), "-config", str(other / "native-config.yaml")],
        cwd=str(other),
        env=dict(os.environ),
    )
    if not _wait_for(lambda: _alive(port)):
        proc.kill()
        proc.wait(timeout=10)
        raise AssertionError("the stand-in proxy did not come up")
    return proc


# --- pin and platform ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Windows", "AMD64", "windows_amd64"),
        ("Windows", "ARM64", "windows_aarch64"),
        ("Linux", "x86_64", "linux_amd64"),
        ("Linux", "aarch64", "linux_aarch64"),
        ("Darwin", "arm64", "darwin_aarch64"),
        ("Darwin", "x86_64", "darwin_amd64"),
        ("Linux", "armv7l", None),
        ("FreeBSD", "amd64", None),
    ],
)
def test_platform_key_maps_hosts_to_pinned_assets(system, machine, expected):
    assert platform_key(system, machine) == expected


def test_every_pinned_asset_is_the_pinned_version_with_a_full_sha256():
    for key, (asset, digest) in native.NATIVE_ASSETS.items():
        assert asset.startswith(f"CLIProxyAPI_{native.NATIVE_VERSION}_{key}")
        assert len(digest) == 64 and int(digest, 16) >= 0


def test_native_pin_matches_the_docker_image_tag():
    from nymeria.setup.cliproxy_deploy import CLIPROXY_PINNED_IMAGE

    assert f":v{native.NATIVE_VERSION}@" in CLIPROXY_PINNED_IMAGE


# --- config -------------------------------------------------------------------------

# The Docker generator's config.yaml as it was hand-written before the shared
# writer existed: the refactor must not change a byte of it.
_LEGACY_DOCKER_CONFIG = "\n".join([
    'host: "0.0.0.0"',
    "port: 8317",
    "",
    'auth-dir: "/root/.cli-proxy-api"',
    "",
    "# Data-plane gatekeeper keys: what Nymeria sends as its LLM API key.",
    "api-keys:",
    '  - "cpx-test"',
    "",
    "request-retry: 1",
    "",
    "# Keep Nymeria's Claude requests UNCLOAKED. From v7.2 the proxy cloaks",
    "# every OAuth caller that is not a confirmed native Claude Code client:",
    "# it rewrites the system prompt and billing block, renames every tool",
    "# and injects context management. Nymeria sends its own billing",
    "# fingerprint and must reach Anthropic as sent.",
    "disable-claude-cloak-mode: true",
    "",
    "# Serve real model ids on the Claude-format /v1/models list (v7.2+",
    "# otherwise disguises every non-Claude id there).",
    "claude-code:",
    "  disable-cloaking-model-list: true",
    "",
    "# Pause only the model a rate limit names. Without this, v8.0.29 reads",
    "# one model family running out of its own weekly allowance as the whole",
    "# login being out, and refuses every Claude model until that resets.",
    "claude:",
    "  model-level-cooling: true",
    "",
    "# Management API (/v0/management). The proxy bcrypt-hashes secret-key",
    "# on first start; the plaintext lives in MANAGEMENT_SECRET.txt (0600).",
    "remote-management:",
    '  secret-key: "cpm-test"',
    "  allow-remote: true",
    "  disable-control-panel: false",
    "",
])


def test_docker_config_is_byte_identical_after_the_shared_writer(tmp_path):
    from nymeria.setup.cliproxy_deploy import generate_cliproxy_deployment

    generate_cliproxy_deployment(
        tmp_path / "cliproxy", management_secret="cpm-test", gatekeeper_key="cpx-test"
    )
    written = (tmp_path / "cliproxy" / "config.yaml").read_text(encoding="utf-8")
    assert written == _LEGACY_DOCKER_CONFIG


def test_native_config_is_loopback_only_with_the_same_cloak_keys(tmp_path):
    layout = write_native_config(
        tmp_path / "with space" / "cliproxy",
        management_secret="cpm-native",
        gatekeeper_key="cpx-native",
    )
    config = yaml.safe_load(layout.config.read_text(encoding="utf-8"))
    assert config["host"] == "127.0.0.1"
    assert config["port"] == 8318
    assert config["auth-dir"] == layout.auths.resolve().as_posix()
    assert "\\" not in config["auth-dir"]
    assert config["remote-management"] == {
        "secret-key": "cpm-native",
        "allow-remote": False,
        "disable-control-panel": False,
    }
    docker = yaml.safe_load(_LEGACY_DOCKER_CONFIG)
    assert set(config) == set(docker)
    for key in ("disable-claude-cloak-mode", "claude-code", "claude", "request-retry"):
        assert config[key] == docker[key]
    # A real YAML true at the path v8.0.29 reads: one model's weekly limit
    # must not pause every model on the login.
    assert config["claude"] == {"model-level-cooling": True}
    assert config["api-keys"] == ["cpx-native"]
    assert (layout.directory / "MANAGEMENT_SECRET.txt").read_text().strip().endswith("cpm-native")


def test_config_values_with_quotes_stay_one_scalar():
    text = render_config_yaml(
        host="127.0.0.1",
        port=1,
        auth_dir='C:/odd "dir"/auths',
        gatekeeper_key="cpx-1",
        management_secret='a"b\\c',
        allow_remote=False,
    )
    config = yaml.safe_load(text)
    assert config["auth-dir"] == 'C:/odd "dir"/auths'
    assert config["remote-management"]["secret-key"] == 'a"b\\c'


# --- install ------------------------------------------------------------------------


def _zip_with(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as bundle:
        for name, data in entries.items():
            bundle.writestr(name, data)
    return buf.getvalue()


def _targz_with(entries: dict[str, bytes], symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as bundle:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
        if symlink:
            link = tarfile.TarInfo(symlink)
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            bundle.addfile(link)
    return buf.getvalue()


def _pin(monkeypatch, key: str, payload: bytes) -> str:
    asset = native.NATIVE_ASSETS[key][0]
    monkeypatch.setitem(
        native.NATIVE_ASSETS, key, (asset, hashlib.sha256(payload).hexdigest())
    )
    return asset


class _Downloads:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.urls: list[str] = []

    def __call__(self, url: str, dest: Path) -> None:
        self.urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payload)


def test_install_verifies_extracts_only_the_binary_and_is_idempotent(monkeypatch, tmp_path):
    payload = _zip_with({
        "cli-proxy-api.exe": b"MZ-binary",
        "README.md": b"readme",
        "../escape.txt": b"traversal",
    })
    asset = _pin(monkeypatch, "windows_amd64", payload)
    downloads = _Downloads(payload)

    binary = install_binary(tmp_path / "cliproxy", key="windows_amd64", download=downloads)

    assert binary == tmp_path / "cliproxy" / "bin" / "cli-proxy-api.exe"
    assert binary.read_bytes() == b"MZ-binary"
    assert downloads.urls == [native.NATIVE_RELEASE_URL + asset]
    assert sorted(p.name for p in binary.parent.iterdir()) == ["VERSION", "cli-proxy-api.exe"]
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "cliproxy" / "downloads" / asset).exists()

    install_binary(tmp_path / "cliproxy", key="windows_amd64", download=downloads)
    assert len(downloads.urls) == 1, "a present pinned binary must not be re-downloaded"


def test_install_from_targz_ignores_links_and_other_members(monkeypatch, tmp_path):
    payload = _targz_with(
        {"cli-proxy-api": b"\x7fELF", "config.example.yaml": b"x: 1"},
        symlink="evil-link",
    )
    _pin(monkeypatch, "linux_amd64", payload)
    binary = install_binary(tmp_path / "cliproxy", key="linux_amd64", download=_Downloads(payload))
    assert binary.read_bytes() == b"\x7fELF"
    assert sorted(p.name for p in binary.parent.iterdir()) == ["VERSION", "cli-proxy-api"]
    if os.name != "nt":
        assert binary.stat().st_mode & 0o111


def test_install_refuses_a_download_that_does_not_match_the_pin(tmp_path):
    payload = _zip_with({"cli-proxy-api.exe": b"tampered"})
    with pytest.raises(NativeProxyError, match="integrity check"):
        install_binary(tmp_path / "cliproxy", key="windows_amd64", download=_Downloads(payload))
    assert not (tmp_path / "cliproxy" / "bin" / "cli-proxy-api.exe").exists()
    assert list((tmp_path / "cliproxy" / "downloads").iterdir()) == []


def test_install_reinstalls_when_the_marker_names_another_pin(monkeypatch, tmp_path):
    payload = _zip_with({"cli-proxy-api.exe": b"new"})
    _pin(monkeypatch, "windows_amd64", payload)
    bin_dir = tmp_path / "cliproxy" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "cli-proxy-api.exe").write_bytes(b"old")
    (bin_dir / "VERSION").write_text("8.0.1 deadbeef\n")
    downloads = _Downloads(payload)
    install_binary(tmp_path / "cliproxy", key="windows_amd64", download=downloads)
    assert (bin_dir / "cli-proxy-api.exe").read_bytes() == b"new"
    assert len(downloads.urls) == 1


def test_install_refuses_an_unsupported_platform(tmp_path):
    with pytest.raises(NativeProxyError, match="no native CLIProxy build"):
        install_binary(tmp_path, key="freebsd_amd64")


# --- supervisor (real child processes) ----------------------------------------------


def test_supervisor_spawns_with_a_scrubbed_env_and_stop_ends_it(monkeypatch, fake_proxy, tmp_path):
    port = _free_port()
    directory = _deployment(tmp_path, port)
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", "vault-master-key")
    monkeypatch.setenv("NYMERIA_SERVICE_TOKEN", "nym_service")
    supervisor = _supervisor_class(fake_proxy)(
        directory, management_secret="cpm-secret", port=port, monitor=False
    )
    try:
        result = supervisor.start(wait=True)
        assert result is not None and result.ok and result.mode == "spawned", result
        assert _alive(port)
        child_env = json.loads((directory / "env.json").read_text(encoding="utf-8"))
        assert "NYMERIA_SECRETS_KEY" not in child_env
        assert "NYMERIA_SERVICE_TOKEN" not in child_env
        assert "PATH" in child_env or "Path" in child_env
    finally:
        supervisor.stop()
    assert _wait_for(lambda: not _alive(port)), "stop() must end an owned proxy"


def test_supervisor_respawns_a_crashed_proxy(fake_proxy, tmp_path):
    port = _free_port()
    directory = _deployment(tmp_path, port)
    supervisor = _supervisor_class(fake_proxy)(
        directory, management_secret="cpm-secret", port=port, monitor_interval=0.2
    )
    try:
        assert supervisor.start(wait=True).ok
        first = supervisor.process
        assert first is not None
        first.kill()
        first.wait(timeout=10)
        assert _wait_for(
            lambda: supervisor.process is not None
            and supervisor.process.pid != first.pid
            and _alive(port)
        ), "the monitor must bring a dead proxy back"
    finally:
        supervisor.stop()


def test_supervisor_adopts_its_own_running_proxy_and_never_stops_it(fake_proxy, tmp_path):
    port = _free_port()
    existing = _start_foreign(fake_proxy, tmp_path, port, secret="cpm-secret")
    try:
        directory = _deployment(tmp_path, port)
        supervisor = _supervisor_class(fake_proxy)(
            directory, management_secret="cpm-secret", port=port, monitor=False
        )
        result = supervisor.start(wait=True)
        assert result is not None and result.mode == "adopted"
        assert supervisor.process is None
        supervisor.stop()
        assert existing.poll() is None and _alive(port), "an adopted proxy is not ours to stop"
    finally:
        existing.kill()
        existing.wait(timeout=10)


def test_supervisor_refuses_a_port_held_by_a_foreign_server(fake_proxy, tmp_path):
    port = _free_port()
    foreign = _start_foreign(fake_proxy, tmp_path, port, secret="someone-else")
    try:
        directory = _deployment(tmp_path, port)
        supervisor = _supervisor_class(fake_proxy)(
            directory, management_secret="cpm-secret", port=port, monitor=False
        )
        result = supervisor.start(wait=True)
        supervisor.stop()
        assert result is not None and not result.ok
        assert "rejected" in result.detail and str(port) in result.detail
        assert supervisor.process is None
        assert not (directory / "env.json").exists(), "nothing may be spawned into a held port"
    finally:
        foreign.kill()
        foreign.wait(timeout=10)


def test_supervisor_reports_a_binary_that_exits_at_once(tmp_path):
    port = _free_port()
    directory = _deployment(tmp_path, port)
    crash = tmp_path / "crash.py"
    crash.write_text("import sys; print('bad config: boom'); sys.exit(3)\n", encoding="utf-8")

    class Crashing(NativeProxySupervisor):
        def argv(self) -> list[str]:
            return [sys.executable, str(crash)]

    supervisor = Crashing(directory, management_secret="cpm-secret", port=port, monitor=False)
    result = supervisor.start(wait=True)
    supervisor.stop()
    assert result is not None and not result.ok
    assert "code 3" in result.detail and "bad config: boom" in result.detail


def _hits(directory: Path) -> list[str]:
    path = directory / "mgmt_hits.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_the_secret_is_sent_once_per_start_even_while_monitoring(fake_proxy, tmp_path):
    """The proxy bans an IP after 5 bad secrets: the monitor's probe sends none."""
    port = _free_port()
    foreign = _start_foreign(fake_proxy, tmp_path, port, secret="someone-else")
    try:
        directory = _deployment(tmp_path, port)
        supervisor = _supervisor_class(fake_proxy)(
            directory, management_secret="cpm-secret", port=port, monitor_interval=0.1
        )
        result = supervisor.start(wait=True)
        time.sleep(1.5)  # ~15 monitor ticks
        supervisor.stop()
        assert result is not None and not result.ok
        assert _hits(tmp_path / "other-someone-else") == ["Bearer cpm-secret"]
    finally:
        foreign.kill()
        foreign.wait(timeout=10)


def test_a_failing_restart_never_ends_supervision(fake_proxy, tmp_path):
    port = _free_port()
    directory = _deployment(tmp_path, port)
    calls = {"n": 0}

    class Flaky(_supervisor_class(fake_proxy)):
        def _spawn(self) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("exec format error")
            super()._spawn()

    supervisor = Flaky(directory, management_secret="cpm-secret", port=port, monitor_interval=0.1)
    try:
        assert supervisor.start(wait=True).ok
        first = supervisor.process
        assert first is not None
        first.kill()
        first.wait(timeout=10)
        # Restart 1 raises; the thread must survive and a later one succeed.
        assert _wait_for(lambda: calls["n"] >= 3 and _alive(port), timeout=20)
        assert supervisor._thread is not None and supervisor._thread.is_alive()
    finally:
        supervisor.stop()


def test_probes_ignore_an_http_proxy_in_the_environment(monkeypatch, fake_proxy, tmp_path):
    """A loopback probe through HTTP_PROXY would see the proxy, not ours."""
    port = _free_port()
    existing = _start_foreign(fake_proxy, tmp_path, port, secret="cpm-secret")
    try:
        for name in ("HTTP_PROXY", "http_proxy"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        # A fresh global opener: one built at call time would now read the
        # proxy from the environment, which is exactly the regression.
        monkeypatch.setattr(urllib.request, "_opener", None)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        directory = _deployment(tmp_path, port)
        supervisor = _supervisor_class(fake_proxy)(
            directory, management_secret="cpm-secret", port=port, monitor=False
        )
        result = supervisor.start(wait=True)
        supervisor.stop()
        assert result is not None and result.mode == "adopted"
    finally:
        existing.kill()
        existing.wait(timeout=10)


def test_the_linux_preexec_imports_nothing_after_fork():
    """oom.py measured a preexec that imported ctypes wedging the spawn."""
    import ast
    import inspect

    tree = ast.parse(textwrap.dedent(inspect.getsource(native._linux_die_with_parent)))
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    native._linux_die_with_parent()  # never raises, on any platform


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has no parent-death hook; adopt covers it")
def test_a_hard_killed_parent_takes_the_proxy_with_it(fake_proxy, tmp_path):
    """Windows job object / Linux PR_SET_PDEATHSIG: no orphan holds the port."""
    port = _free_port()
    directory = _deployment(tmp_path, port)
    parent_code = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        from nymeria.cliproxy.native import NativeProxySupervisor

        class S(NativeProxySupervisor):
            def argv(self):
                return [sys.executable, {str(fake_proxy)!r}, "-config", str(self.layout.config)]

        s = S(Path({str(directory)!r}), management_secret="cpm-secret", port={port}, monitor=False, health_timeout=90)
        r = s.start(wait=True)
        print(r.mode, flush=True)
        time.sleep(120)
        """
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        stdout=subprocess.PIPE,
        text=True,
        env=dict(os.environ),
    )
    try:
        assert parent.stdout is not None
        assert parent.stdout.readline().strip() == "spawned"
        assert _alive(port)
        parent.kill()  # TerminateProcess / SIGKILL: no teardown runs
        parent.wait(timeout=10)
        assert _wait_for(lambda: not _alive(port), timeout=45), "the proxy outlived its hard-killed parent"
    finally:
        if parent.poll() is None:
            parent.kill()


# --- the backend's supervisor -------------------------------------------------------


class _RecordingSupervisor:
    instances: list["_RecordingSupervisor"] = []

    def __init__(self, directory, **kwargs) -> None:
        self.directory = directory
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        _RecordingSupervisor.instances.append(self)

    def start(self, *, wait: bool = True):
        self.started = True

    def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def recording_supervisor(monkeypatch):
    _RecordingSupervisor.instances = []
    monkeypatch.setattr(native, "NativeProxySupervisor", _RecordingSupervisor)
    monkeypatch.setattr(native, "_ACTIVE", None)
    return _RecordingSupervisor


def _settings(**values):
    from types import SimpleNamespace

    return SimpleNamespace(**values)


def test_backend_starts_nothing_without_the_flag(recording_supervisor, tmp_path):
    assert native.start_for_backend(_settings(cliproxy_native=False, cliproxy_management_key="k"), tmp_path) is None
    assert native.start_for_backend(_settings(cliproxy_native=True, cliproxy_management_key=""), tmp_path) is None
    assert recording_supervisor.instances == []


def test_backend_runs_the_proxy_and_child_teardown_stops_it(recording_supervisor, tmp_path):
    from nymeria.core.child_teardown import terminate_owned_children

    supervisor = native.start_for_backend(
        _settings(cliproxy_native=True, cliproxy_management_key=" cpm-k "), tmp_path
    )
    assert supervisor is not None and supervisor.started
    assert supervisor.directory == tmp_path / "cliproxy"
    assert supervisor.kwargs["management_secret"] == "cpm-k"
    assert supervisor.kwargs["install_if_missing"] is True
    # A second startup call (e.g. a second app build) does not start another.
    assert native.start_for_backend(
        _settings(cliproxy_native=True, cliproxy_management_key="cpm-k"), tmp_path
    ) is supervisor
    terminate_owned_children()
    assert supervisor.stopped


def test_slim_app_startup_starts_the_native_proxy(recording_supervisor, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from nymeria.config.settings import get_settings
    from nymeria.triggers import api as api_module

    monkeypatch.setenv("NYMERIA_PROJECT_ROOT", str(tmp_path))
    settings = get_settings()
    monkeypatch.setattr(settings, "cliproxy_native", True, raising=False)
    monkeypatch.setattr(settings, "cliproxy_management_key", "cpm-k", raising=False)
    app = api_module.FastAPI()
    api_module._register_native_cliproxy_lifecycle(app)
    with TestClient(app):
        pass
    (supervisor,) = recording_supervisor.instances
    assert supervisor.started
    assert supervisor.directory == tmp_path / "cliproxy"


# --- setup side ---------------------------------------------------------------------


def test_a_long_docker_error_keeps_its_first_words():
    from nymeria.setup.cliproxy_deploy import clip_detail

    message = (
        "unable to get image 'eceasy/cli-proxy-api:v8.0.29@sha256:" + "b" * 64 + "': "
        "error during connect: Get \"http://%2F%2F.%2Fpipe%2FdockerDesktopLinuxEngine/"
        "v1.51/images/" + "x" * 200 + "/json\": open //./pipe/dockerDesktopLinuxEngine: "
        "The system cannot find the file specified."
    )
    clipped = clip_detail(message)
    assert clipped.startswith("unable to get image")
    assert clipped.endswith("The system cannot find the file specified.")
    assert len(clipped) <= 400
    assert clip_detail("short") == "short"


def test_compose_up_reports_the_start_of_a_long_error(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from nymeria.setup import cliproxy_deploy

    long_error = "unable to get image " + "y" * 900 + " the end"
    monkeypatch.setattr(
        cliproxy_deploy.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=long_error),
    )
    ok, detail = cliproxy_deploy.compose_up(tmp_path)
    assert not ok and detail.startswith("unable to get image")


@pytest.fixture
def provisioning(monkeypatch, fake_proxy):
    """provision_native_cliproxy for real, with the stand-in binary."""
    from nymeria.setup import cliproxy_deploy

    monkeypatch.setattr(cliproxy_deploy, "NativeProxySupervisor", _supervisor_class(fake_proxy))
    monkeypatch.setattr(cliproxy_deploy, "install_binary", lambda directory, log: directory)
    monkeypatch.setattr(cliproxy_deploy, "_WIZARD_PROXY", None)
    yield cliproxy_deploy
    cliproxy_deploy.stop_wizard_native_proxy()


def test_provisioning_starts_a_wizard_proxy_without_touching_docker_config(provisioning, tmp_path):
    port = _free_port()
    directory = tmp_path / "cliproxy"
    directory.mkdir()
    (directory / "config.yaml").write_text("docker: shape\n", encoding="utf-8")

    ok, detail, deployment = provisioning.provision_native_cliproxy(
        directory, management_secret="cpm-p", gatekeeper_key="cpx-p", port=port
    )

    assert ok and detail == "spawned", detail
    assert deployment.management_url == f"http://localhost:{port}"
    assert (directory / "config.yaml").read_text(encoding="utf-8") == "docker: shape\n"
    native_config = yaml.safe_load((directory / "native-config.yaml").read_text(encoding="utf-8"))
    assert native_config["api-keys"] == ["cpx-p"] and native_config["port"] == port
    assert provisioning._WIZARD_PROXY is not None and _alive(port)
    provisioning.stop_wizard_native_proxy()
    assert provisioning._WIZARD_PROXY is None
    assert _wait_for(lambda: not _alive(port)), "the wizard's own proxy ends at handoff"


def test_reprovisioning_adopts_the_running_proxy_and_keeps_its_config(
    provisioning, fake_proxy, tmp_path
):
    port = _free_port()
    directory = tmp_path / "cliproxy"
    write_native_config(directory, management_secret="cpm-p", gatekeeper_key="cpx-p", port=port)
    config = directory / "native-config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "# knob saved through the API\n", encoding="utf-8")
    slims = subprocess.Popen(
        [sys.executable, str(fake_proxy), "-config", str(config)],
        cwd=str(directory),
        env=dict(os.environ),
    )
    try:
        assert _wait_for(lambda: _alive(port))
        ok, detail, _deployment = provisioning.provision_native_cliproxy(
            directory, management_secret="cpm-p", gatekeeper_key="cpx-p", port=port
        )
        assert ok and detail == "adopted", detail
        assert config.read_text(encoding="utf-8").endswith("# knob saved through the API\n")
        provisioning.stop_wizard_native_proxy()
        assert slims.poll() is None, "slim's proxy is not the wizard's to stop"
    finally:
        slims.kill()
        slims.wait(timeout=10)


def test_provisioning_refuses_while_the_docker_container_holds_the_port(
    provisioning, fake_proxy, monkeypatch, tmp_path
):
    port = _free_port()
    existing = _start_foreign(fake_proxy, tmp_path, port, secret="cpm-p")
    try:
        monkeypatch.setattr(provisioning, "_docker_proxy_running", lambda directory: True)
        installs: list = []
        monkeypatch.setattr(provisioning, "install_binary", lambda directory, log: installs.append(directory))
        ok, detail, _deployment = provisioning.provision_native_cliproxy(
            tmp_path / "cliproxy", management_secret="cpm-p", gatekeeper_key="cpx-p", port=port
        )
        assert not ok and "docker compose down" in detail
        assert installs == [] and not (tmp_path / "cliproxy" / "native-config.yaml").exists()
        assert provisioning._WIZARD_PROXY is None
    finally:
        existing.kill()
        existing.wait(timeout=10)


def test_read_existing_secrets_falls_back_to_the_native_config(tmp_path):
    from nymeria.setup.cliproxy_deploy import read_existing_secrets

    write_native_config(tmp_path, management_secret="cpm-n", gatekeeper_key="cpx-n")
    assert read_existing_secrets(tmp_path) == ("cpm-n", "cpx-n")


def test_hydrate_keeps_native_only_for_the_native_endpoint():
    from nymeria.setup.hydrate import _hydrate_cliproxy
    from nymeria.setup.state import WizardState

    values = {"CLIPROXY_NATIVE": "true", "CLIPROXY_MANAGEMENT_URL": "http://localhost:8318"}
    state = WizardState()
    _hydrate_cliproxy(state, values)
    assert state.cliproxy_native is True

    elsewhere = WizardState(cliproxy_management_url="http://proxy.lan:8318")
    _hydrate_cliproxy(elsewhere, values)
    assert elsewhere.cliproxy_native is False


def test_the_auth_step_no_longer_says_docker_is_required_on_bare_metal(monkeypatch):
    from nymeria.onboarding import HostingOption, ProviderAuthMethod
    from nymeria.setup import environment
    from nymeria.setup.state import WizardState
    from nymeria.setup.steps.auth import _capability_warning

    monkeypatch.setattr(environment, "docker_available", lambda: False)
    monkeypatch.setattr(native, "native_supported", lambda: True)
    local = WizardState(hosting=HostingOption.LOCAL)
    docker = WizardState(hosting=HostingOption.DOCKER)
    assert _capability_warning(ProviderAuthMethod.CLIPROXY_OAUTH, local) == ""
    assert "No Docker detected" in _capability_warning(ProviderAuthMethod.CLIPROXY_OAUTH, docker)


def test_run_next_action_hands_the_wizard_proxy_off_first(monkeypatch, tmp_path):
    from rich.console import Console

    from nymeria.setup import cliproxy_deploy, finalize
    from nymeria.setup.state import WizardState

    calls: list[str] = []

    class Wizardish:
        def stop(self) -> None:
            calls.append("stop")

    monkeypatch.setattr(cliproxy_deploy, "_WIZARD_PROXY", Wizardish())
    monkeypatch.setattr(
        finalize, "print_next_action", lambda *a, **k: calls.append("print")
    )
    finalize.run_next_action(WizardState(), Console(file=io.StringIO()), root=tmp_path)
    assert calls == ["stop", "print"]
    assert cliproxy_deploy._WIZARD_PROXY is None


def test_native_env_line_only_for_bare_metal_hosting():
    from nymeria.onboarding import HostingOption, ProviderAuthMethod
    from nymeria.setup.finalize import _resolve_extra_env
    from nymeria.setup.state import WizardState

    def env_for(hosting):
        state = WizardState(
            auth_method=ProviderAuthMethod.CLIPROXY_OAUTH,
            cliproxy_provider="claude",
            cliproxy_management_url="http://localhost:8318",
            cliproxy_management_key="cpm-k",
            cliproxy_native=True,
            hosting=hosting,
        )
        return _resolve_extra_env(state)

    assert env_for(HostingOption.LOCAL).get("CLIPROXY_NATIVE") == "true"
    assert env_for(HostingOption.SERVICE).get("CLIPROXY_NATIVE") == "true"
    assert "CLIPROXY_NATIVE" not in env_for(HostingOption.DOCKER)


def test_reconfigure_keeps_the_native_flag_and_leaving_the_branch_drops_it(monkeypatch, tmp_path):
    from _setup_wizard_helpers import (  # type: ignore[import-not-found]
        _cliproxy_first_run,
        _env_line,
        _stub_llm,
    )
    from nymeria.setup.runner import main as setup_main

    root = tmp_path / "init"
    _cliproxy_first_run(monkeypatch, root)
    config = root / "config.env"
    config.write_text(config.read_text(encoding="utf-8") + "CLIPROXY_NATIVE=true\n", encoding="utf-8")

    # Untouched reconfigure: hydrate restores the flag, finalize re-produces it.
    assert setup_main(
        ["--root", str(root), "--non-interactive", "--skip-llm-test"]
    ) == 0
    assert _env_line(config.read_text(encoding="utf-8"), "CLIPROXY_NATIVE") == "true"

    # Leaving the subscription branch retires it.
    _stub_llm(monkeypatch)
    assert setup_main(
        ["--auth-method", "api_key", "--provider", "anthropic",
         "--model", "claude-opus-5", "--api-key", "sk-ant-test",
         "--root", str(root), "--non-interactive", "--skip-llm-test"]
    ) == 0
    assert _env_line(config.read_text(encoding="utf-8"), "CLIPROXY_NATIVE") is None


# --- the wizard step ----------------------------------------------------------------


def _endpoint_app(monkeypatch, tmp_path, *, hosting, native_ok=True):
    from nymeria.onboarding import ProviderAuthMethod
    from nymeria.setup import finalize as finalize_mod
    from nymeria.setup.app import SetupWizardApp
    from nymeria.setup.state import WizardState
    from nymeria.setup.steps import cliproxy as cliproxy_steps

    monkeypatch.setattr(cliproxy_steps, "native_supported", lambda: native_ok)
    monkeypatch.setattr(
        finalize_mod, "resolve_runtime_root", lambda state, for_docker=False: tmp_path
    )
    state = WizardState(auth_method=ProviderAuthMethod.CLIPROXY_OAUTH, hosting=hosting)
    app = SetupWizardApp(state, steps=[cliproxy_steps.make_cliproxy_endpoint_step()])
    return app, state, cliproxy_steps


async def _composed(pilot, app) -> None:
    """Wait until the endpoint step has drawn its options (slow under load)."""
    for _ in range(250):
        await pilot.pause(0.02)
        if _option_ids(app):
            return
    raise AssertionError("the endpoint step never composed")


def _option_ids(app) -> list[str]:
    from textual.widgets import RadioButton

    return [b.id for b in app.screen.query(RadioButton) if (b.id or "").startswith("cliproxy-mode-")]


def test_endpoint_step_offers_native_only_off_docker(monkeypatch, tmp_path):
    from nymeria.onboarding import HostingOption

    async def options(hosting, native_ok=True):
        app, _state, _mod = _endpoint_app(
            monkeypatch, tmp_path, hosting=hosting, native_ok=native_ok
        )
        async with app.run_test() as pilot:
            # Wait for the step to compose (slow under parallel load).
            for _ in range(200):
                await pilot.pause(0.02)
                ids = _option_ids(app)
                if len(ids) >= 2:
                    return ids
            return _option_ids(app)

    assert asyncio.run(options(HostingOption.LOCAL)) == [
        "cliproxy-mode-existing", "cliproxy-mode-docker", "cliproxy-mode-native",
    ]
    assert asyncio.run(options(HostingOption.SERVICE))[-1] == "cliproxy-mode-native"
    assert asyncio.run(options(HostingOption.DOCKER)) == [
        "cliproxy-mode-existing", "cliproxy-mode-docker",
    ]
    assert asyncio.run(options(HostingOption.LOCAL, native_ok=False)) == [
        "cliproxy-mode-existing", "cliproxy-mode-docker",
    ]


def test_picking_native_provisions_and_records_the_endpoint(monkeypatch, tmp_path):
    from nymeria.onboarding import HostingOption
    from nymeria.setup.cliproxy_deploy import CLIProxyDeployment

    app, state, cliproxy_steps = _endpoint_app(monkeypatch, tmp_path, hosting=HostingOption.LOCAL)
    provisioned: list[dict] = []

    def fake_provision(directory, *, management_secret, gatekeeper_key, log):
        provisioned.append(
            {"directory": directory, "secret": management_secret, "gatekeeper": gatekeeper_key}
        )
        log("Downloading CLIProxy 8.0.29: 50%")
        return True, "spawned", CLIProxyDeployment(
            directory=directory,
            management_url="http://localhost:8318",
            management_secret=management_secret,
            gatekeeper_key=gatekeeper_key,
        )

    class ReadyClient:
        def __init__(self, url, secret) -> None:
            self.url, self.secret = url, secret

        async def list_auth_files(self):
            return []

    monkeypatch.setattr(cliproxy_steps, "provision_native_cliproxy", fake_provision)
    monkeypatch.setattr(cliproxy_steps, "CLIProxyManagementClient", ReadyClient)
    docker_calls: list = []
    monkeypatch.setattr(cliproxy_steps, "compose_up", lambda *a, **k: docker_calls.append(a))

    async def drive():
        async with app.run_test() as pilot:
            await _composed(pilot, app)
            app.screen.query_one("#cliproxy-mode-native").value = True
            await pilot.pause(0.05)
            step = app.screen
            assert step._selected_mode() == "native"
            assert step.collect() is False  # provisioning starts in the background
            for _ in range(100):
                await pilot.pause(0.02)
                if state.cliproxy_native:
                    break

    asyncio.run(drive())
    (call,) = provisioned
    assert call["directory"] == tmp_path / "cliproxy"
    assert call["secret"].startswith("cpm-") and call["gatekeeper"].startswith("cpx-")
    assert state.cliproxy_native is True and state.cliproxy_deploy is True
    assert state.cliproxy_management_url == "http://localhost:8318"
    assert state.cliproxy_management_key == call["secret"]
    assert state.cliproxy_gatekeeper_key == call["gatekeeper"]
    assert docker_calls == []


def test_a_failed_native_start_shows_why_and_stays_on_the_step(monkeypatch, tmp_path):
    from textual.widgets import Static

    from nymeria.onboarding import HostingOption
    from nymeria.setup.cliproxy_deploy import CLIProxyDeployment

    app, state, cliproxy_steps = _endpoint_app(monkeypatch, tmp_path, hosting=HostingOption.LOCAL)

    def failing(directory, *, management_secret, gatekeeper_key, log):
        return False, "CLIProxyAPI_8.0.29_windows_amd64.zip failed its integrity check", CLIProxyDeployment(
            directory, "http://localhost:8318", management_secret, gatekeeper_key
        )

    monkeypatch.setattr(cliproxy_steps, "provision_native_cliproxy", failing)

    async def drive():
        async with app.run_test() as pilot:
            await _composed(pilot, app)
            app.screen.query_one("#cliproxy-mode-native").value = True
            await pilot.pause(0.05)
            step = app.screen
            step.collect()
            for _ in range(50):
                await pilot.pause(0.02)
                if not step._deploying:
                    break
            errors = " ".join(str(w.render()) for w in app.screen.query(Static))
            return errors, step._deploy_done

    errors, done = asyncio.run(drive())
    assert "integrity check" in errors
    assert done is False and state.cliproxy_native is False


def test_a_native_reconfigure_comes_back_to_the_native_option(monkeypatch, tmp_path):
    from nymeria.onboarding import HostingOption

    app, state, cliproxy_steps = _endpoint_app(monkeypatch, tmp_path, hosting=HostingOption.LOCAL)
    state.cliproxy_native = True

    async def drive():
        async with app.run_test() as pilot:
            await _composed(pilot, app)
            return app.screen._selected_mode()

    assert asyncio.run(drive()) == "native"


def test_picking_an_existing_proxy_clears_a_native_flag(monkeypatch, tmp_path):
    from textual.widgets import Input

    from nymeria.onboarding import HostingOption

    app, state, cliproxy_steps = _endpoint_app(monkeypatch, tmp_path, hosting=HostingOption.LOCAL)
    state.cliproxy_native = True

    async def drive():
        async with app.run_test() as pilot:
            await _composed(pilot, app)
            app.screen.query_one("#cliproxy-mode-existing").value = True
            app.screen.query_one("#cliproxy-key", Input).value = "cpm-mine"
            await pilot.pause(0.05)
            return app.screen.collect()

    assert asyncio.run(drive()) is True
    assert state.cliproxy_native is False
