"""Generate and start a self-contained CLIProxy deployment.

Used by the wizard's CLIProxy endpoint step when no proxy is reachable: writes
a minimal `cliproxy/` directory (digest-pinned compose + config.yaml + the
plaintext management secret at 0600) under the install root and brings it up
with `docker compose up -d`. The proxy is an external prod dependency pulled
from Docker Hub; nothing here builds from or depends on a vendored source
tree.
"""

from __future__ import annotations

import re
import secrets
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Re-exported for the module's historical import surface; the mint itself
# lives with the management client so the REST apply-route fallback can use
# it without importing setup.
from ..cliproxy.management_client import mint_gatekeeper_key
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

# Host port for a generated deployment (container always listens on 8317).
CLIPROXY_HOST_PORT = 8318

MANAGEMENT_SECRET_FILENAME = "MANAGEMENT_SECRET.txt"


def mint_management_secret() -> str:
    return "cpm-nymeria-" + secrets.token_urlsafe(24)


@dataclass(frozen=True)
class CLIProxyDeployment:
    directory: Path
    management_url: str
    management_secret: str
    gatekeeper_key: str


def read_existing_secrets(directory: Path) -> tuple[str | None, str | None]:
    """Recover (management_secret, gatekeeper_key) from a prior deployment.

    A re-run must reuse the original plaintext secret: the running container
    already bcrypt-hashed it, so regenerating config.yaml with a fresh one
    would lock the wizard out of its own proxy. The gatekeeper is read back
    from the generated config.yaml's api-keys block.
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
    try:
        for line in (directory / "config.yaml").read_text(encoding="utf-8").splitlines():
            match = _GATEKEEPER_LINE.match(line.strip())
            if match:
                gatekeeper = match.group(2)
                break
    except OSError:
        # Same: a missing config.yaml just means nothing to reuse.
        pass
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

    config_lines = [
        'host: "0.0.0.0"',
        "port: 8317",
        "",
        'auth-dir: "/root/.cli-proxy-api"',
        "",
        "# Data-plane gatekeeper keys: what Nymeria sends as its LLM API key.",
        "api-keys:",
        f'  - "{gatekeeper_key}"',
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
        "# Management API (/v0/management). The proxy bcrypt-hashes secret-key",
        f"# on first start; the plaintext lives in {MANAGEMENT_SECRET_FILENAME} (0600).",
        "remote-management:",
        f'  secret-key: "{management_secret}"',
        "  allow-remote: true",
        "  disable-control-panel: false",
        "",
    ]
    (directory / "config.yaml").write_text("\n".join(config_lines), encoding="utf-8")

    secret_path = directory / MANAGEMENT_SECRET_FILENAME
    secret_path.write_text(
        "# CLIProxy remote-management secret (plaintext; config.yaml holds a "
        "bcrypt hash after first start).\n" + management_secret + "\n",
        encoding="utf-8",
    )
    secret_path.chmod(0o600)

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
        return False, detail[-400:] or "docker compose up failed"
    return True, ""


__all__ = [
    "CLIPROXY_HOST_PORT",
    "read_existing_secrets",
    "CLIPROXY_PINNED_IMAGE",
    "CLIProxyDeployment",
    "MANAGEMENT_SECRET_FILENAME",
    "compose_up",
    "docker_available",
    "ensure_external_network",
    "generate_cliproxy_deployment",
    "mint_gatekeeper_key",
    "mint_management_secret",
    "network_create_command",
]
