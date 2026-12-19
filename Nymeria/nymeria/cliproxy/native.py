"""Docker-free CLIProxy: the pinned upstream release binary, run as a child.

The Docker shapes run CLIProxy from a digest-pinned image. A bare-metal install
(slim, or the slim background service) can instead run the same upstream
release as a plain process: upstream (`router-for-me/CLIProxyAPI`) publishes a
prebuilt archive per OS/arch for every tag, and nothing in the container is
needed beyond the binary, a config.yaml and an auth directory. Nymeria only
ever talks to the proxy over HTTP on loopback, so how it was started is
invisible to everything else.

Three pieces live here because the slim runtime needs them, and the setup
wizard imports them (never the reverse):

- The pin. Version and per-asset SHA-256 are written IN CODE. Upstream ships a
  ``checksums.txt`` but no signatures, so a hash fetched beside the archive
  would only prove the download matches whatever the release page says today;
  the pin is what stops a swapped asset. Bumping it means re-running the cloak
  smoke test (``Nymeria/tools/check_cliproxy_cloak.py``) against the new
  binary, exactly as for the Docker image digest in ``setup/cliproxy_deploy.py``.
- ``render_config_yaml``: the ONE config writer, shared with the Docker
  generator, so the cloak keys (load-bearing: without them the proxy rewrites
  Nymeria's Claude requests) cannot drift between the two shapes.
- ``NativeProxySupervisor``: adopt-or-spawn, a liveness monitor that respawns
  a crashed proxy, and a child tied to its parent's life (a Windows job object
  with kill-on-close, Linux ``PR_SET_PDEATHSIG``), so a hard-killed backend
  never strands an orphan proxy holding the port.

Measured on Windows 11 with the v8.0.29 build (2026-11-24): binds exactly the
configured host, answers the management API from loopback with
``allow-remote: false``, accepts an absolute forward-slash ``auth-dir``,
bcrypt-rewrites ``secret-key`` in place on first start, and logs to stdout.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..oom import _PRCTL
from ..subprocess_env import NETWORK_RUNTIME_PASSTHROUGH, scrubbed_subprocess_env

logger = logging.getLogger(__name__)

# --- the pin ---------------------------------------------------------------------

# Same upstream tag as the Docker image digest (setup/cliproxy_deploy.py
# CLIPROXY_PINNED_IMAGE): keep the two in lockstep.
NATIVE_VERSION = "8.0.29"
NATIVE_RELEASE_URL = (
    "https://github.com/router-for-me/CLIProxyAPI/releases/download/"
    f"v{NATIVE_VERSION}/"
)

# platform key -> (release asset name, SHA-256 of that asset). Hashes copied
# from the release's checksums.txt on 2026-11-24 and re-verified locally for
# the windows_amd64 and linux_amd64 archives.
NATIVE_ASSETS: dict[str, tuple[str, str]] = {
    "windows_amd64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_windows_amd64.zip",
        "f8f8de202bbe767354057baf5923b1b6959a283997ed8d695581e19e7dbf35ad",
    ),
    "windows_aarch64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_windows_aarch64.zip",
        "3a957f4cdb23c0fce9d36e9960d88d36c3526583550444929a15acbd5248358d",
    ),
    "linux_amd64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_linux_amd64.tar.gz",
        "78a277a5e74495103147a138d530c33d72c17b213d2538e474b1860eb3c4bc34",
    ),
    "linux_aarch64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_linux_aarch64.tar.gz",
        "1ae4455dac49316b96c06fc60c78c39fb28f8224fc65d94f1abcfe6d697d3d78",
    ),
    "darwin_amd64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_darwin_amd64.tar.gz",
        "ad42747bc1cf247da2a23f1804f2760d1d416db014b5590f32c2d7df3f4f54ba",
    ),
    "darwin_aarch64": (
        f"CLIProxyAPI_{NATIVE_VERSION}_darwin_aarch64.tar.gz",
        "70fcb92a7e045dcbcb52cc63854ef723c1cb77c720923faa45d6081eeece21d0",
    ),
}

# The host port every non-Docker caller already uses for the proxy (the
# Docker generator publishes the container's 8317 here too), so a native
# deployment is a drop-in for the URL written to config.env.
NATIVE_PORT = 8318

# The config.env flag that makes the backend (slim) supervise a native proxy.
CLIPROXY_NATIVE_ENV = "CLIPROXY_NATIVE"
MANAGEMENT_SECRET_FILENAME = "MANAGEMENT_SECRET.txt"
NATIVE_CONFIG_FILENAME = "native-config.yaml"
VERSION_MARKER = "VERSION"
LOG_FILENAME = "cliproxy.log"
# The proxy logs every request; rotate once at spawn past this size.
LOG_ROTATE_BYTES = 10 * 1024 * 1024


class NativeProxyError(RuntimeError):
    """A native CLIProxy could not be installed or started; the message says why."""


def platform_key(system: str | None = None, machine: str | None = None) -> str | None:
    """The NATIVE_ASSETS key for this host, or None when upstream ships none."""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    arch = {
        "amd64": "amd64",
        "x86_64": "amd64",
        "x64": "amd64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }.get(machine)
    if system not in {"windows", "linux", "darwin"} or arch is None:
        return None
    key = f"{system}_{arch}"
    return key if key in NATIVE_ASSETS else None


def native_supported() -> bool:
    return platform_key() is not None


def binary_name(key: str) -> str:
    return "cli-proxy-api.exe" if key.startswith("windows") else "cli-proxy-api"


@dataclass(frozen=True)
class NativeLayout:
    """Where a native deployment keeps its files (``<root>/cliproxy``)."""

    directory: Path

    @property
    def bin_dir(self) -> Path:
        return self.directory / "bin"

    @property
    def config(self) -> Path:
        # Its own file, never the Docker shape's config.yaml: the proxy
        # hot-reloads its config on write (auth-dir and allow-remote
        # included), so a shared file let one shape's wizard run rewrite the
        # other's live proxy. Both shapes share auths/ and the secret file.
        return self.directory / NATIVE_CONFIG_FILENAME

    @property
    def auths(self) -> Path:
        return self.directory / "auths"

    @property
    def logs(self) -> Path:
        return self.directory / "logs"

    @property
    def downloads(self) -> Path:
        return self.directory / "downloads"

    def binary(self, key: str | None = None) -> Path:
        key = key or platform_key() or ""
        return self.bin_dir / binary_name(key)


# --- config ----------------------------------------------------------------------


def render_config_yaml(
    *,
    host: str,
    port: int,
    auth_dir: str,
    gatekeeper_key: str,
    management_secret: str,
    allow_remote: bool,
) -> str:
    """CLIProxy's config.yaml, for either shape.

    Scalars go through ``json.dumps``: a JSON string is a valid YAML
    double-quoted scalar, so a path or secret carrying a quote or backslash
    stays one value (and the Docker shape's output is byte-identical to the
    hand-quoted lines it replaced).
    """
    lines = [
        f"host: {json.dumps(host)}",
        f"port: {int(port)}",
        "",
        f"auth-dir: {json.dumps(auth_dir)}",
        "",
        "# Data-plane gatekeeper keys: what Nymeria sends as its LLM API key.",
        "api-keys:",
        f"  - {json.dumps(gatekeeper_key)}",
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
        f"# on first start; the plaintext lives in {MANAGEMENT_SECRET_FILENAME} (0600).",
        "remote-management:",
        f"  secret-key: {json.dumps(management_secret)}",
        f"  allow-remote: {'true' if allow_remote else 'false'}",
        "  disable-control-panel: false",
        "",
    ]
    return "\n".join(lines)


def write_management_secret(directory: Path, management_secret: str) -> Path:
    """The plaintext management secret beside config.yaml (0600)."""
    secret_path = directory / MANAGEMENT_SECRET_FILENAME
    secret_path.write_text(
        "# CLIProxy remote-management secret (plaintext; config.yaml holds a "
        "bcrypt hash after first start).\n" + management_secret + "\n",
        encoding="utf-8",
    )
    secret_path.chmod(0o600)
    return secret_path


def write_native_config(
    directory: Path,
    *,
    management_secret: str,
    gatekeeper_key: str,
    port: int = NATIVE_PORT,
) -> NativeLayout:
    """Write a native deployment's config (native-config.yaml) + secret file.

    Loopback-only on both planes: the proxy binds 127.0.0.1 (there is no
    Docker port mapping in front of it to do that job) and its management API
    refuses non-loopback callers. Existing ``auths/`` are kept, so a re-run or
    a switch from the Docker shape on the same root keeps its logins.
    """
    layout = NativeLayout(directory)
    for path in (layout.directory, layout.auths, layout.logs):
        path.mkdir(parents=True, exist_ok=True)
    layout.config.write_text(
        render_config_yaml(
            host="127.0.0.1",
            port=port,
            auth_dir=layout.auths.resolve().as_posix(),
            gatekeeper_key=gatekeeper_key,
            management_secret=management_secret,
            allow_remote=False,
        ),
        encoding="utf-8",
    )
    write_management_secret(layout.directory, management_secret)
    return layout


# --- install ---------------------------------------------------------------------

Downloader = Callable[[str, Path], None]


def _download(url: str, dest: Path, *, log: Callable[[str], None] = logger.info) -> None:
    """Stream ``url`` to ``dest`` (via a .part file) with coarse progress."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "nymeria-cliproxy/1"})
    with urllib.request.urlopen(request, timeout=60) as resp, open(tmp, "wb") as fh:  # noqa: S310 - pinned https URL
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -25
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if total:
                pct = int(done * 100 / total)
                if pct >= last_pct + 25:
                    last_pct = pct
                    log(f"Downloading CLIProxy {NATIVE_VERSION}: {pct}%")
    tmp.replace(dest)


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extract_binary(archive: Path, member: str, dest: Path) -> None:
    """Copy exactly the top-level ``member`` out of ``archive`` to ``dest``.

    Nothing else is extracted, and the member is matched by exact name, so a
    traversal or symlink entry in an archive off the network never lands on
    disk.
    """
    tmp = dest.with_name(dest.name + ".new")
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            try:
                info = bundle.getinfo(member)
            except KeyError:
                raise NativeProxyError(f"{archive.name} has no {member}") from None
            with bundle.open(info) as src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            try:
                info = bundle.getmember(member)
            except KeyError:
                raise NativeProxyError(f"{archive.name} has no {member}") from None
            if not info.isfile():
                raise NativeProxyError(f"{member} in {archive.name} is not a regular file")
            src = bundle.extractfile(info)
            if src is None:
                raise NativeProxyError(f"could not read {member} from {archive.name}")
            with src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
    if os.name != "nt":
        tmp.chmod(0o755)
    try:
        os.replace(tmp, dest)
    except PermissionError as exc:
        tmp.unlink(missing_ok=True)
        raise NativeProxyError(
            f"could not replace {dest}: it is in use. Stop Nymeria (and any "
            "running CLIProxy) and try again."
        ) from exc


def install_binary(
    directory: Path,
    *,
    key: str | None = None,
    download: Downloader | None = None,
    log: Callable[[str], None] = logger.info,
) -> Path:
    """Install the pinned binary under ``<directory>/bin`` and return its path.

    A no-op when that exact pinned asset is already installed (the VERSION
    marker records the asset hash, not just the version). The archive is
    verified against the in-code SHA-256 before anything is extracted, and
    deleted afterwards.
    """
    key = key or platform_key()
    if key is None or key not in NATIVE_ASSETS:
        raise NativeProxyError(
            f"no native CLIProxy build for {platform.system()} {platform.machine()}; "
            "use the Docker option or point at an existing proxy"
        )
    asset, expected = NATIVE_ASSETS[key]
    layout = NativeLayout(directory)
    binary = layout.binary(key)
    marker = layout.bin_dir / VERSION_MARKER
    stamp = f"{NATIVE_VERSION} {expected}"
    try:
        if binary.is_file() and marker.read_text(encoding="utf-8").strip() == stamp:
            return binary
    except OSError:
        pass  # no marker yet: install below

    archive = layout.downloads / asset
    fetch = download or (lambda url, dest: _download(url, dest, log=log))
    try:
        fetch(NATIVE_RELEASE_URL + asset, archive)
    except NativeProxyError:
        raise
    except Exception as exc:  # noqa: BLE001 - any transport failure is one message
        raise NativeProxyError(f"could not download {asset}: {exc}") from exc
    actual = _sha256_of(archive)
    if actual != expected:
        archive.unlink(missing_ok=True)
        raise NativeProxyError(
            f"{asset} failed its integrity check (sha256 {actual}, pinned "
            f"{expected}); nothing was installed"
        )
    layout.bin_dir.mkdir(parents=True, exist_ok=True)
    _extract_binary(archive, binary_name(key), binary)
    marker.write_text(stamp + "\n", encoding="utf-8")
    archive.unlink(missing_ok=True)
    log(f"Installed CLIProxy {NATIVE_VERSION} at {binary}")
    return binary


# --- process lifetime helpers ----------------------------------------------------


def _windows_kill_on_close_job(process: subprocess.Popen) -> object | None:
    """Put ``process`` in a job that dies with this process. Returns the handle.

    Windows does not end a child when its parent dies, so without this a
    backend killed at logoff (``TerminateProcess``) leaves the proxy running
    and holding the port. The job handle is owned by THIS process: when the
    process ends for any reason the OS closes the handle and, with
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, kills every process in the job.
    Returns None (logged) when the API refuses; the adopt path then covers the
    orphan on the next start.
    """
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_extended_limit_information = 9
    job_object_limit_kill_on_job_close = 0x2000

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        logger.warning("CreateJobObject failed (%s)", ctypes.get_last_error())  # type: ignore[attr-defined]
        return None
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = job_object_limit_kill_on_job_close
    ok = kernel32.SetInformationJobObject(
        job, job_object_extended_limit_information,
        ctypes.byref(limits), ctypes.sizeof(limits),
    ) and kernel32.AssignProcessToJobObject(job, int(process._handle))  # type: ignore[attr-defined]
    if not ok:
        logger.warning(
            "Could not tie CLIProxy to this process's lifetime (error %s)",
            ctypes.get_last_error(),  # type: ignore[attr-defined]
        )
        kernel32.CloseHandle(job)
        return None
    return job


def _windows_close_handle(handle: object) -> None:
    import ctypes

    try:
        from ctypes import wintypes

        close = ctypes.WinDLL("kernel32").CloseHandle  # type: ignore[attr-defined]
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        logger.debug("CloseHandle failed", exc_info=True)


_PR_SET_PDEATHSIG = 1
_SIGTERM = int(getattr(signal, "SIGTERM", 15))


def _linux_die_with_parent() -> None:
    """preexec: SIGTERM this child when the spawning THREAD's process dies.

    PR_SET_PDEATHSIG fires when the thread that forked the child exits, not
    only the process, which is why every spawn happens on the supervisor's own
    long-lived thread (never a pool worker that might be retired).

    Runs post-fork in a copy of a many-threaded process, so it imports and
    resolves NOTHING: ``oom._PRCTL`` is bound and warmed at import time for
    exactly this reason (a preexec that imported ctypes was measured wedging
    the spawn forever; see ``oom._resolve_prctl``). BaseException, because
    anything escaping a preexec_fn fails the spawn in the parent.
    """
    try:
        if _PRCTL is not None:
            _PRCTL(_PR_SET_PDEATHSIG, _SIGTERM, 0, 0, 0)
    except BaseException:  # noqa: BLE001 - must never fail the spawn
        pass  # the adopt path covers an orphan on the next start


def _rotate_log(path: Path) -> None:
    try:
        if path.stat().st_size > LOG_ROTATE_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass  # no log yet, or it is locked: keep appending


def _tail(path: Path, lines: int = 8) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


# --- supervisor ------------------------------------------------------------------

# Loopback probes go direct: no env or system proxy may sit in between.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(frozen=True)
class StartResult:
    ok: bool
    mode: str  # "spawned" | "adopted" | "failed"
    detail: str = ""


class NativeProxySupervisor:
    """Run (or adopt) the native proxy and keep it running.

    One daemon thread owns everything: the initial start, every spawn, and the
    monitor. Spawning from that one long-lived thread is what makes the Linux
    parent-death signal reliable (see ``_linux_die_with_parent``).

    Adopt-or-spawn: a proxy already answering on the port that ACCEPTS our
    management secret is ours (only our config carries it), typically the
    wizard's, a previous run's orphan on a platform with no parent-death
    hook, or the Docker shape on the same root. It is used, not owned: stop()
    leaves it alone. A server on the port that rejects the secret is someone
    else's: the start refuses rather than retry, because the proxy bans an IP
    after five bad secrets. The monitor's own liveness probe sends no secret.
    """

    def __init__(
        self,
        directory: Path,
        *,
        management_secret: str,
        port: int = NATIVE_PORT,
        install_if_missing: bool = False,
        monitor: bool = True,
        health_timeout: float = 30.0,
        monitor_interval: float = 10.0,
    ) -> None:
        self.layout = NativeLayout(directory)
        self.management_secret = management_secret
        self.port = port
        self.install_if_missing = install_if_missing
        self.monitor = monitor
        self.health_timeout = health_timeout
        self.monitor_interval = monitor_interval
        self.process: Optional[subprocess.Popen] = None
        self.mode = "stopped"
        self._job: object | None = None
        self._stop = threading.Event()
        self._started = threading.Event()
        self._result: StartResult | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- overridable seams (tests substitute a fake proxy) --

    def argv(self) -> list[str]:
        return [str(self.layout.binary()), "-config", str(self.layout.config)]

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # -- probes --

    def _alive(self) -> bool:
        """Anything listening on the port (no credential sent).

        An HTTP error or a non-HTTP reply is still a held port. Direct, never
        through an HTTP(S)_PROXY or the Windows system proxy: urllib has no
        loopback bypass, and a proxy's error page would read as "alive" and
        then receive the management secret.
        """
        try:
            with _DIRECT.open(self.base_url() + "/", timeout=2.0):
                return True
        except urllib.error.HTTPError:
            return True
        except http.client.HTTPException:
            return True
        except (urllib.error.URLError, OSError):
            return False

    def listening(self) -> bool:
        """Is anything holding the port? Sends no credential."""
        return self._alive()

    def _accepts_secret(self) -> bool:
        """Does the listener take OUR secret? Sent at most once per start."""
        request = urllib.request.Request(
            self.base_url() + "/v0/management/auth-files",
            headers={"Authorization": f"Bearer {self.management_secret}"},
        )
        try:
            with _DIRECT.open(request, timeout=5.0) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            return False

    # -- lifecycle --

    def start(self, *, wait: bool = True) -> StartResult | None:
        """Start the supervisor thread; with ``wait``, return the first result."""
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="nymeria-cliproxy", daemon=True
                )
                self._thread.start()
        if not wait:
            return None
        self._started.wait(self.health_timeout + 120.0)
        return self._result or StartResult(False, "failed", "CLIProxy did not start in time")

    def _attempt(self) -> StartResult:
        """One start attempt that can never kill the supervisor thread."""
        try:
            return self._start_once()
        except Exception as exc:  # noqa: BLE001 - reported, never raised off-thread
            logger.exception("Native CLIProxy start failed")
            self.mode = "failed"
            return StartResult(False, "failed", str(exc) or type(exc).__name__)

    def _run(self) -> None:
        self._result = self._attempt()
        self._started.set()
        if self._result.ok:
            logger.info("Native CLIProxy %s at %s", self._result.mode, self.base_url())
        else:
            logger.error("Native CLIProxy did not start: %s", self._result.detail)
        backoff = self.monitor_interval
        next_attempt = 0.0
        # No monitor (the wizard's proxy): just hold the thread, and with it
        # the parent-death tie, until stop().
        while not self._stop.wait(self.monitor_interval if self.monitor else None):
            try:
                needs_restart = self._needs_restart()
            except Exception:  # noqa: BLE001 - a probe must not end supervision
                logger.debug("Native CLIProxy liveness probe failed", exc_info=True)
                continue
            if not needs_restart:
                backoff = self.monitor_interval
                continue
            if time.monotonic() < next_attempt:
                continue
            logger.warning("Native CLIProxy is down; restarting it")
            result = self._attempt()
            if result.ok:
                logger.info("Native CLIProxy %s again at %s", result.mode, self.base_url())
                backoff = self.monitor_interval
            else:
                logger.error("Native CLIProxy restart failed: %s", result.detail)
                backoff = min(backoff * 2, 300.0)
                next_attempt = time.monotonic() + backoff

    def _needs_restart(self) -> bool:
        if self.mode == "spawned" and self.process is not None:
            return self.process.poll() is not None
        # Adopted, or a failed start: restart only when nothing answers.
        return not self._alive()

    def _start_once(self) -> StartResult:
        if self._alive():
            if self._accepts_secret():
                self.mode = "adopted"
                return StartResult(True, "adopted", "an existing CLIProxy with this install's secret is running")
            self.mode = "failed"
            return StartResult(
                False,
                "failed",
                f"port {self.port} is held by another server that rejected this "
                "install's management secret; stop it or free the port",
            )
        if not self.layout.config.is_file():
            self.mode = "failed"
            return StartResult(False, "failed", f"{self.layout.config} is missing; re-run `nymeria init`")
        if self.install_if_missing and not self.layout.binary().is_file():
            install_binary(self.layout.directory)
        if not Path(self.argv()[0]).is_file():
            self.mode = "failed"
            return StartResult(False, "failed", f"{self.argv()[0]} is missing; re-run `nymeria init`")
        self._spawn()
        deadline = time.monotonic() + self.health_timeout
        log_path = self.layout.logs / LOG_FILENAME
        while time.monotonic() < deadline:
            proc = self.process
            if proc is not None and proc.poll() is not None:
                self.mode = "failed"
                tail = _tail(log_path)
                return StartResult(
                    False,
                    "failed",
                    f"CLIProxy exited with code {proc.returncode}"
                    + (f":\n{tail}" if tail else f"; see {log_path}"),
                )
            if self._alive():
                self.mode = "spawned"
                return StartResult(True, "spawned")
            if self._stop.wait(0.25):
                break
        self._terminate_owned()
        self.mode = "failed"
        return StartResult(False, "failed", f"CLIProxy did not answer within {int(self.health_timeout)}s; see {log_path}")

    def _spawn(self) -> None:
        self._terminate_owned()
        self.layout.logs.mkdir(parents=True, exist_ok=True)
        log_path = self.layout.logs / LOG_FILENAME
        _rotate_log(log_path)
        # The proxy's whole job is outbound TLS to the providers, so the
        # network extras ride along; nothing that authenticates Nymeria does.
        env = scrubbed_subprocess_env(NETWORK_RUNTIME_PASSTHROUGH)
        kwargs: dict = {}
        if sys.platform == "win32":
            # No console window (a hidden logon-task backend would otherwise
            # pop one) and its own group, so a Ctrl+C in the parent's console
            # never reaches it; teardown ends it instead.
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True
            if sys.platform.startswith("linux"):
                kwargs["preexec_fn"] = _linux_die_with_parent
        with open(log_path, "ab") as log_file:
            self.process = subprocess.Popen(
                self.argv(),
                cwd=str(self.layout.directory),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
                **kwargs,
            )
        if sys.platform == "win32":
            self._job = _windows_kill_on_close_job(self.process)
        self.mode = "spawned"

    def _terminate_owned(self) -> None:
        proc, self.process = self.process, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    logger.warning("CLIProxy pid %s did not exit after kill", proc.pid)
        job, self._job = self._job, None
        if job is not None:
            _windows_close_handle(job)

    def stop(self) -> None:
        """Stop monitoring and end an owned proxy; an adopted one is left running."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._terminate_owned()
        self.mode = "stopped"


# --- the backend's supervisor ----------------------------------------------------

_ACTIVE: NativeProxySupervisor | None = None
_ACTIVE_LOCK = threading.Lock()


def start_for_backend(settings, project_root: Path) -> NativeProxySupervisor | None:
    """Slim startup: run the native proxy when this install uses one.

    ``CLIPROXY_NATIVE=true`` (written by the wizard's native option) opts in.
    Non-blocking: the supervisor thread starts, spawns and monitors; the API
    keeps booting meanwhile. The binary is re-fetched if it went missing.
    """
    global _ACTIVE
    if not getattr(settings, "cliproxy_native", False):
        return None
    secret = (getattr(settings, "cliproxy_management_key", None) or "").strip()
    if not secret:
        logger.error(
            "CLIPROXY_NATIVE is on but CLIPROXY_MANAGEMENT_KEY is unset; not "
            "starting the native CLIProxy (re-run `nymeria init`)"
        )
        return None
    with _ACTIVE_LOCK:
        if _ACTIVE is not None:
            return _ACTIVE
        supervisor = NativeProxySupervisor(
            project_root / "cliproxy",
            management_secret=secret,
            install_if_missing=True,
        )
        supervisor.start(wait=False)
        _ACTIVE = supervisor
        return supervisor


def stop_for_backend() -> None:
    """Teardown hook (child_teardown): end the backend's proxy. Never raises."""
    global _ACTIVE
    with _ACTIVE_LOCK:
        supervisor, _ACTIVE = _ACTIVE, None
    if supervisor is None:
        return
    try:
        supervisor.stop()
    except Exception:  # noqa: BLE001 - teardown is best-effort by contract
        logger.warning("Native CLIProxy teardown failed", exc_info=True)


__all__ = [
    "CLIPROXY_NATIVE_ENV",
    "MANAGEMENT_SECRET_FILENAME",
    "NATIVE_ASSETS",
    "NATIVE_CONFIG_FILENAME",
    "NATIVE_PORT",
    "NATIVE_VERSION",
    "NativeLayout",
    "NativeProxyError",
    "NativeProxySupervisor",
    "StartResult",
    "install_binary",
    "native_supported",
    "platform_key",
    "render_config_yaml",
    "start_for_backend",
    "stop_for_backend",
    "write_management_secret",
    "write_native_config",
]
