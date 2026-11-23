"""Generate and start a self-contained CLIProxy deployment.

Used by the wizard's CLIProxy endpoint step when no proxy is reachable, in one
of two shapes under the install root's `cliproxy/` directory:

- Docker: a digest-pinned compose + config.yaml + the plaintext management
  secret at 0600, brought up with `docker compose up -d`. The proxy is an
  external prod dependency pulled from Docker Hub; nothing here builds from or
  depends on a vendored source tree.
- Native (bare-metal installs, no Docker): the same upstream release as a
  pinned, hash-checked binary (`nymeria.cliproxy.native`), started here for
  the login step and handed to the backend before it starts
  (`stop_wizard_native_proxy`); `nymeria slim` then supervises its own.
"""

from __future__ import annotations

import atexit
import re
import secrets
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..cliproxy.management_client import mint_gatekeeper_key
from ..cliproxy.native import (
    MANAGEMENT_SECRET_FILENAME,
    NATIVE_CONFIG_FILENAME,
    NATIVE_PORT,
    NativeProxyError,
    NativeProxySupervisor,
    install_binary,
    native_supported,
    render_config_yaml,
    write_management_secret,
    write_native_config,
)
from ..subprocess_env import (
    DOCKER_CLI_PASSTHROUGH,
    NETWORK_RUNTIME_PASSTHROUGH,
    scrubbed_subprocess_env,
)
from .environment import docker_available

# Digest-pinned: floating tags can be reassigned upstream and the cloak gate
# has moved twice (v6.9.0 -> v6.9.36, then from v7.2 any caller that is not a
# confirmed native Claude Code client is cloaked). v8.0.29 is the baseline
# (source-audited 2026-10-15 for the Claude route and every management route
# Nymeria calls; re-verify with Nymeria/tools/check_cliproxy_cloak.py). Unlike
# v7.1.61 it forwards Claude 5-family thinking blocks instead of dropping them,
# but it is only correct for Nymeria with the cloak keys the generated
# config.yaml writes below.
CLIPROXY_PINNED_IMAGE = (
    "eceasy/cli-proxy-api:v8.0.29@sha256:"
    "b98590c932e2a372e61d53e175a3abe4e8a22118667b2de3ad71514cbf1e3eb6"
)

# Matches a gatekeeper entry in config.yaml however the YAML is quoted: the
# generator writes `- "cpx-..."`, but a config the proxy re-saved (a knob
# write, or the control panel moving it to the v8 layout under `access:`)
# may carry it single-quoted or bare.
_GATEKEEPER_LINE = re.compile(r"""^-\s+(["']?)(cpx-[^"'\s#]+)\1\s*(?:#.*)?$""")

# Host port for a generated deployment (container always listens on 8317; a
# native deployment listens here directly).
CLIPROXY_HOST_PORT = NATIVE_PORT


def mint_management_secret() -> str:
    return "cpm-nymeria-" + secrets.token_urlsafe(24)


@dataclass(frozen=True)
class CLIProxyDeployment:
    directory: Path
    management_url: str
    management_secret: str
    gatekeeper_key: str


def read_existing_secrets(
    directory: Path,
    config_names: tuple[str, ...] = ("config.yaml", NATIVE_CONFIG_FILENAME),
) -> tuple[str | None, str | None]:
    """Recover (management_secret, gatekeeper_key) from a prior deployment.

    A re-run must reuse the original plaintext secret: the running container
    already bcrypt-hashed it, so regenerating config.yaml with a fresh one
    would lock the wizard out of its own proxy. The gatekeeper is read back
    from the generated config's api-keys block: the Docker shape's
    config.yaml first, else the native shape's own file, so a switch between
    shapes on one root keeps the same keys (and the shared auths/).
    """
    secret = None
    gatekeeper = None
    secret_path = directory / MANAGEMENT_SECRET_FILENAME
    try:
        lines = [
            line.strip()
            for line in secret_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if lines:
            secret = lines[-1]
    except OSError:
        # No prior deployment (or unreadable): caller mints fresh secrets.
        pass
    for name in config_names:
        try:
            for line in (directory / name).read_text(encoding="utf-8").splitlines():
                match = _GATEKEEPER_LINE.match(line.strip())
                if match:
                    gatekeeper = match.group(2)
                    break
        except OSError:
            # Same: a missing config just means nothing to reuse from it.
            continue
        if gatekeeper:
            break
    return secret, gatekeeper


def generate_cliproxy_deployment(
    directory: Path,
    *,
    management_secret: str,
    gatekeeper_key: str,
    join_network: str | None = None,
    loopback_only: bool = True,
) -> CLIProxyDeployment:
    """Write the deployment files (idempotent; existing auths/ are kept).

    `join_network` attaches the container to an external Docker network with
    the `cli-proxy-api` alias so a full-stack backend can reach it by name;
    pass the stack's edge network (e.g. `nymeria_edge`) when relevant.

    `loopback_only` (the default) publishes the host port on 127.0.0.1.
    Docker-published ports insert iptables rules AHEAD of UFW, so a bare
    publish is internet-reachable on a public-IP host regardless of the
    firewall; the proxy fronts OAuth subscriptions and its management API,
    so it must never be internet-facing. Pass False only for the
    single-container backend shape, which reaches the proxy through
    `host.docker.internal` (traffic arrives on the Docker bridge, not
    loopback, so a loopback bind would be unreachable from the container).
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "auths").mkdir(exist_ok=True)
    (directory / "logs").mkdir(exist_ok=True)

    # Container-side paths; the management API takes remote callers because
    # the host's (and other containers') requests arrive over the Docker
    # network, not loopback. The shared writer keeps the cloak keys identical
    # to the native shape's.
    (directory / "config.yaml").write_text(
        render_config_yaml(
            host="0.0.0.0",
            port=8317,
            auth_dir="/root/.cli-proxy-api",
            gatekeeper_key=gatekeeper_key,
            management_secret=management_secret,
            allow_remote=True,
        ),
        encoding="utf-8",
    )
    write_management_secret(directory, management_secret)

    network_lines: list[str] = []
    if join_network:
        network_lines = [
            "    networks:",
            "      default: {}",
            f"      {join_network}:",
            "        aliases:",
            "          - cli-proxy-api",
            "",
            "networks:",
            f"  {join_network}:",
            "    external: true",
        ]
    if loopback_only:
        port_lines = [
            "    ports:",
            "      # Loopback-bound on purpose: Docker-published ports insert",
            "      # iptables rules ahead of UFW, so a bare publish would be",
            "      # internet-reachable on a public-IP host despite the firewall.",
            "      # Containers on a joined network reach the proxy by the",
            "      # cli-proxy-api alias on 8317 instead.",
            f'      - "127.0.0.1:{CLIPROXY_HOST_PORT}:8317"',
        ]
    else:
        port_lines = [
            "    ports:",
            "      # Published on ALL interfaces: the single-container backend",
            "      # reaches the proxy via host.docker.internal, which arrives on",
            "      # the Docker bridge, not loopback. Docker-published ports",
            "      # bypass UFW (iptables precedence), so on a public-IP host",
            "      # restrict this port at the network edge or via the",
            "      # DOCKER-USER iptables chain.",
            f'      - "{CLIPROXY_HOST_PORT}:8317"',
        ]
    compose_lines = [
        "services:",
        "  cli-proxy-api:",
        "    # PINNED to a digest; bumping it requires re-running",
        "    # Nymeria/tools/check_cliproxy_cloak.py (the cloak smoke test).",
        f"    image: {CLIPROXY_PINNED_IMAGE}",
        "    pull_policy: missing",
        "    container_name: nymeria-cliproxy",
        *port_lines,
        "    volumes:",
        "      - ./config.yaml:/CLIProxyAPI/config.yaml",
        "      - ./auths:/root/.cli-proxy-api",
        "      - ./logs:/CLIProxyAPI/logs",
        "    restart: unless-stopped",
        *network_lines,
        "",
    ]
    (directory / "docker-compose.yml").write_text(
        "\n".join(compose_lines), encoding="utf-8"
    )

    return CLIProxyDeployment(
        directory=directory,
        management_url=f"http://localhost:{CLIPROXY_HOST_PORT}",
        management_secret=management_secret,
        gatekeeper_key=gatekeeper_key,
    )


def network_create_command(name: str) -> list[str]:
    """The `docker network create` argv that makes compose ADOPT the network.

    Compose names a project network `<project>_<key>` and, on `up`, checks an
    existing network's labels before reusing it: created bare, the stack's
    later `up` refuses with a label-mismatch error instead of joining it. The
    full stack runs from the `Nymeria/` checkout dir (project `nymeria`) and
    declares `edge`, so the labels follow from the name.
    """
    project, _, key = name.rpartition("_")
    return [
        "docker", "network", "create",
        "--label", f"com.docker.compose.network={key}",
        "--label", f"com.docker.compose.project={project}",
        name,
    ]


def ensure_external_network(name: str, *, timeout: float = 30.0) -> tuple[bool, str]:
    """Create the external network ``name`` unless it exists; (ok, detail).

    A fresh host has no `nymeria_edge` yet: the stack that would create it
    comes up AFTER the proxy the wizard is starting now, and compose refuses
    to start a service on a missing external network (#313). Idempotent: an
    existing network is left untouched, labels and all. On failure the
    detail carries the exact command to run by hand.
    """
    try:
        probe = subprocess.run(
            ["docker", "network", "inspect", name],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=scrubbed_subprocess_env(DOCKER_CLI_PASSTHROUGH),
        )
        if probe.returncode == 0:
            return True, ""
        command = network_create_command(name)
        created = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=scrubbed_subprocess_env(DOCKER_CLI_PASSTHROUGH),
        )
    except FileNotFoundError:
        return False, "docker is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return False, f"docker network setup timed out after {int(timeout)}s"
    if created.returncode == 0:
        return True, ""
    stderr = (created.stderr or created.stdout or "").strip()[-400:]
    why = f" ({stderr})" if stderr else ""
    return False, (
        f"could not create the Docker network {name}{why}. Create it by hand, "
        f"then retry: {shlex.join(command)}"
    )


def compose_up(
    directory: Path, *, join_network: str | None = None, timeout: float = 300.0
) -> tuple[bool, str]:
    """`docker compose up -d` the generated deployment; (ok, detail).

    `join_network` is the external network the generated compose joins (the
    full stack's `nymeria_edge`); it is created first when missing, since
    compose will not bring up a service on an absent external network.
    """
    if join_network:
        ok, detail = ensure_external_network(join_network)
        if not ok:
            return False, detail
    try:
        result = subprocess.run(
            ["docker", "compose", "up", "-d"],
            cwd=str(directory),
            capture_output=True,
            text=True,
            timeout=timeout,
            # The compose file this writes carries literal values rather than
            # ${VAR} substitutions, so compose needs no deployment variables:
            # just the daemon coordinates and, since it pulls an image, the
            # host's proxy and CA settings.
            env=scrubbed_subprocess_env(
                (*DOCKER_CLI_PASSTHROUGH, *NETWORK_RUNTIME_PASSTHROUGH)
            ),
        )
    except FileNotFoundError:
        return False, "docker is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return False, f"docker compose up timed out after {int(timeout)}s"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return False, clip_detail(detail) or "docker compose up failed"
    return True, ""


def clip_detail(detail: str, limit: int = 400) -> str:
    """Shorten a tool's error output, keeping its START and its end.

    Docker leads with the sentence that matters ("unable to get image ...:
    error during connect ... dockerDesktopLinuxEngine ...") and buries it
    under the request path, so keeping only the tail showed users a message
    that began mid-word ("ble to get image").
    """
    if len(detail) <= limit:
        return detail
    half = (limit - 5) // 2
    return detail[:half].rstrip() + " ... " + detail[-half:].lstrip()


# --- native (no Docker) ------------------------------------------------------------

# The proxy the wizard started for the login step. Process-scoped: it is tied
# to the wizard's lifetime (job object / parent-death signal), handed off
# before any backend start, and stopped at exit as a last resort.
_WIZARD_PROXY: NativeProxySupervisor | None = None


def _docker_proxy_running(directory: Path) -> bool:
    """True when this root's Docker-shape proxy container is up.

    Asked only when a generated compose exists here and the port is held:
    that container shares this install's secret, so the native start would
    otherwise ADOPT it, and the two would then fight over the port at every
    boot (the container restarts unless stopped).
    """
    if not (directory / "docker-compose.yml").is_file() or not docker_available():
        return False
    try:
        probe = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", "nymeria-cliproxy"],
            capture_output=True,
            text=True,
            timeout=15,
            env=scrubbed_subprocess_env(DOCKER_CLI_PASSTHROUGH),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0 and probe.stdout.strip() == "true"


def provision_native_cliproxy(
    directory: Path,
    *,
    management_secret: str,
    gatekeeper_key: str,
    log: Callable[[str], None] = lambda _message: None,
    port: int = CLIPROXY_HOST_PORT,
) -> tuple[bool, str, CLIProxyDeployment]:
    """Install the pinned binary, write its config, and start it; (ok, detail, deployment).

    Safe to repeat, and it looks before it writes. The proxy hot-reloads its
    config, so nothing here rewrites a file a running proxy reads:

    - The native config is its own file (never the Docker shape's
      config.yaml) and is only written when missing or carrying other keys,
      so a re-run keeps knobs saved through the management API.
    - A Docker-shape container of this root still holding the port is
      refused with the command that stops it, rather than adopted.
    - A proxy of this install already answering (slim's, on a reconfigure)
      is adopted as is; one that rejects the secret is refused, once.
    """
    global _WIZARD_PROXY
    deployment = CLIProxyDeployment(
        directory=directory,
        management_url=f"http://localhost:{port}",
        management_secret=management_secret,
        gatekeeper_key=gatekeeper_key,
    )
    stop_wizard_native_proxy()
    supervisor = NativeProxySupervisor(
        directory, management_secret=management_secret, port=port, monitor=False
    )
    if supervisor.listening() and _docker_proxy_running(directory):
        return False, (
            "the CLIProxy container from an earlier Docker setup is still "
            f"running on port {port}. Stop it first (`docker compose down` in "
            f"{directory}), then pick this option again"
        ), deployment
    try:
        install_binary(directory, log=log)
    except NativeProxyError as exc:
        return False, str(exc), deployment
    on_disk = read_existing_secrets(directory, config_names=(NATIVE_CONFIG_FILENAME,))
    if on_disk != (management_secret, gatekeeper_key):
        write_native_config(
            directory,
            management_secret=management_secret,
            gatekeeper_key=gatekeeper_key,
            port=port,
        )
    log("Starting CLIProxy...")
    result = supervisor.start(wait=True)
    if result is None or not result.ok:
        supervisor.stop()
        return False, result.detail if result else "CLIProxy did not start", deployment
    _WIZARD_PROXY = supervisor
    return True, result.mode, deployment


def stop_wizard_native_proxy() -> None:
    """End the wizard's own proxy (an adopted one keeps running). Never raises.

    Called before any backend start so `nymeria slim` spawns, and so owns,
    its own proxy; a proxy the wizard merely adopted belongs to whoever
    started it and is left alone.
    """
    global _WIZARD_PROXY
    supervisor, _WIZARD_PROXY = _WIZARD_PROXY, None
    if supervisor is None:
        return
    try:
        supervisor.stop()
    except Exception:  # noqa: BLE001 - a handoff must never fail the wizard
        pass


atexit.register(stop_wizard_native_proxy)


__all__ = [
    "CLIPROXY_HOST_PORT",
    "read_existing_secrets",
    "CLIPROXY_PINNED_IMAGE",
    "CLIProxyDeployment",
    "MANAGEMENT_SECRET_FILENAME",
    "clip_detail",
    "compose_up",
    "docker_available",
    "ensure_external_network",
    "generate_cliproxy_deployment",
    "mint_gatekeeper_key",
    "mint_management_secret",
    "native_supported",
    "network_create_command",
    "provision_native_cliproxy",
    "stop_wizard_native_proxy",
]
