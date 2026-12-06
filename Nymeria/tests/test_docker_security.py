from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_SECURITY_OPT = ["no-new-privileges:true"]
EXPECTED_CAP_DROP = ["ALL"]
# Approved per-service exceptions to the "no cap_add" rule. Each entry is
# justified inline below. New entries must be reviewed because cap_add
# undoes part of the cap_drop ALL hardening baseline.
PERMITTED_CAP_ADD = {
    # caddy: needs NET_BIND_SERVICE to bind 80/443. Cannot be avoided
    # without sysctl host tweaks or losing automatic Let's Encrypt
    # (which requires :80 for ACME HTTP-01).
    "caddy": {"NET_BIND_SERVICE"},
    # searxng: its entrypoint starts as root, chowns /etc/searxng, then drops
    # to an unprivileged uid. CHOWN + SETGID + SETUID are the minimum caps that
    # privilege-drop path needs on top of the cap_drop ALL baseline. Matches the
    # upstream searxng-docker posture.
    "searxng": {"CHOWN", "SETGID", "SETUID"},
}

# Services whose entrypoint cannot run under no-new-privileges. searxng's
# root -> unprivileged drop relies on its granted setuid/setgid caps, which
# no-new-privileges can break; upstream searxng-docker omits it for the same
# reason. cap_drop ALL plus the minimal cap_add above is the compensating
# control. New entries must be reviewed.
NO_NEW_PRIVILEGES_EXEMPT = {"searxng"}


def _load_compose(filename: str) -> dict:
    with (ROOT / filename).open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _assert_service_hardening(services: dict) -> None:
    for name, service in services.items():
        if name in NO_NEW_PRIVILEGES_EXEMPT:
            assert not service.get("security_opt"), (
                f"{name} is exempt from no-new-privileges and must leave "
                "security_opt unset (see NO_NEW_PRIVILEGES_EXEMPT)"
            )
        else:
            assert service.get("security_opt") == EXPECTED_SECURITY_OPT, name
        assert service.get("cap_drop") == EXPECTED_CAP_DROP, name
        cap_add = set(service.get("cap_add") or [])
        permitted = PERMITTED_CAP_ADD.get(name, set())
        assert cap_add <= permitted, (
            f"{name} adds disallowed capabilities {cap_add - permitted}; "
            f"only {permitted or 'none'} are permitted for this service"
        )


def test_main_compose_services_drop_linux_capabilities() -> None:
    services = _load_compose("docker-compose.yml")["services"]

    _assert_service_hardening(services)


def test_postgres_and_redis_use_read_only_rootfs_with_persistent_data_volumes() -> None:
    services = _load_compose("docker-compose.yml")["services"]

    postgres = services["postgres"]
    assert postgres.get("user") == "postgres"
    assert postgres.get("read_only") is True
    assert set(postgres.get("tmpfs", [])) >= {"/tmp", "/var/run/postgresql"}
    assert "postgres_data:/var/lib/postgresql/data" in postgres["volumes"]

    redis = services["redis"]
    assert redis.get("user") == "redis"
    assert redis.get("read_only") is True
    assert set(redis.get("tmpfs", [])) >= {"/tmp"}
    assert "redis_data:/data" in redis["volumes"]


def test_compose_timezone_defaults_are_consistent() -> None:
    services = _load_compose("docker-compose.yml")["services"]
    api_env = services["api"]["environment"]

    assert api_env["TZ"] == "${USER_TIMEZONE:-UTC}"
    assert api_env["USER_TIMEZONE"] == "${USER_TIMEZONE:-UTC}"


def test_compose_watchdog_default_matches_documented_default() -> None:
    """The watchdog sweep settings ride the api-env anchor (shared with the
    worker, whose ticker hosts the sweep)."""
    services = _load_compose("docker-compose.yml")["services"]
    api_env = services["api"]["environment"]

    assert api_env["WATCHDOG_INTERVAL_MINUTES"] == "${WATCHDOG_INTERVAL_MINUTES:-5}"
    # The env kill switch must pass through so operators can flip it
    # per-deployment (the sweep re-reads it every cycle).
    assert api_env["NYMERIA_WATCHDOG_DISABLED"] == "${NYMERIA_WATCHDOG_DISABLED:-}"


def test_compose_passes_an_unset_fallback_chain_through_as_no_chain(monkeypatch) -> None:
    """An unset or cleared LLM_FALLBACK_MODELS must reach the containers as no
    chain: compose used to substitute a literal Haiku default, so a fresh
    stack got a fallback nobody configured and `/fallback clear` (an empty
    value) silently restored it."""
    from nymeria.config.settings import Settings

    services = _load_compose("docker-compose.yml")["services"]
    for name in ("api", "worker"):
        value = services[name]["environment"]["LLM_FALLBACK_MODELS"]
        assert value == "${LLM_FALLBACK_MODELS:-}", name

    # What the container sees when the variable is unset or empty upstream:
    # an empty env value, which the env source drops, leaving the code default.
    monkeypatch.setenv("LLM_FALLBACK_MODELS", "")
    assert Settings(_env_file=None).llm_fallback_models is None


def test_no_standalone_watchdog_service_remains() -> None:
    """Backlog #78 folded the watchdog into the worker's ticker; a watchdog
    service reappearing in compose means the fold regressed."""
    services = _load_compose("docker-compose.yml")["services"]
    assert "watchdog" not in services


def test_nymeria_services_use_expected_runtime_images() -> None:
    services = _load_compose("docker-compose.yml")["services"]

    full_services = {"api", "worker"}
    slim_services = {"discord-bot", "telegram-bot", "twitch-bot", "twitch-chatter", "security-bot", "mcp"}

    for service_name in full_services:
        service = services[service_name]
        assert service["image"] == "nymeria-full:local"
        assert service["build"]["dockerfile"] == "Dockerfile.full"

    for service_name in slim_services:
        service = services[service_name]
        assert service["image"] == "nymeria-slim:local"
        assert service["build"]["dockerfile"] == "Dockerfile.slim"


def test_slim_dockerfile_omits_agent_workstation_dependencies() -> None:
    dockerfile = (ROOT / "Dockerfile.slim").read_text(encoding="utf-8")

    assert "kalilinux/kali-rolling" not in dockerfile
    assert "playwright install" not in dockerfile
    assert "npm install" not in dockerfile
    assert "requirements-dev.txt" not in dockerfile
    assert "pytest" not in dockerfile


def test_non_api_services_use_runtime_health_checks() -> None:
    services = _load_compose("docker-compose.yml")["services"]

    for service_name in (
        "worker",
        "discord-bot",
        "telegram-bot",
        "twitch-bot",
        "twitch-chatter",
        "security-bot",
        "mcp",
    ):
        healthcheck = services[service_name]["healthcheck"]["test"]
        command = " ".join(healthcheck)

        assert "pgrep" not in command
        assert "nymeria.core.service_health" in command


def test_shared_dockerfile_has_no_built_in_healthcheck() -> None:
    full_dockerfile = (ROOT / "Dockerfile.full").read_text(encoding="utf-8")
    slim_dockerfile = (ROOT / "Dockerfile.slim").read_text(encoding="utf-8")

    assert "HEALTHCHECK" not in full_dockerfile
    assert "HEALTHCHECK" not in slim_dockerfile


AGENT_SERVICES = {"api", "worker"}
THIN_CLIENT_SERVICES = {
    "mcp",
    "discord-bot",
    "telegram-bot",
    "slack-bot",
    "twitch-bot",
    "twitch-chatter",
    "security-bot",
}
INFRA_SERVICES = {"postgres", "redis"}
# Services not subject to the standard hardening contract (operator-installed
# optional add-ons that come from external images with their own deployment
# stories — currently the GPU voice service). The CPU speaches sidecar is NOT
# exempt: it is the recommended voice profile, so it carries real limits.
EXEMPT_SERVICES = {"qwen3-tts"}
SOURCE_BIND_MOUNT_TARGETS = (
    "/app/nymeria",
    "/app/run.py",
)


def test_thin_client_services_use_read_only_rootfs_with_tmpfs() -> None:
    """Thin-client containers (chat bots, mcp) must lock down
    their rootfs. They never spawn the agent or run bash_execute — there
    is no legitimate reason for them to write outside /tmp or the data
    volume, so an attacker who compromises one should not be able to
    persist artifacts in the container layer.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name in THIN_CLIENT_SERVICES:
        service = services[name]
        assert service.get("read_only") is True, f"{name} must set read_only: true"
        tmpfs = set(service.get("tmpfs") or [])
        assert {"/tmp", "/home/nymeria"} <= tmpfs, (
            f"{name} tmpfs must cover /tmp and /home/nymeria, got {tmpfs}"
        )


def test_agent_services_keep_writable_rootfs_with_tmp_tmpfs() -> None:
    """Agent-bearing containers (api, worker) intentionally keep a writable
    rootfs so the agent can install packages, modify system config, and
    extend its own sandbox at runtime. The container boundary (cap_drop
    ALL minus the install caps below + no-new-privileges + read-only
    bind mounts + network segmentation) is the security boundary.

    See the ``x-agent-fs`` anchor in docker-compose.yml for design notes.
    Do not "fix" the asymmetry by adding read_only: true here — that would
    break runtime ``apt-get`` / ``pip install`` workflows the agent relies
    on for self-extension.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name in AGENT_SERVICES:
        service = services[name]
        assert service.get("read_only") in (None, False), (
            f"{name} must NOT set read_only: true (agent needs writable rootfs)"
        )
        tmpfs = set(service.get("tmpfs") or [])
        assert "/tmp" in tmpfs, f"{name} should still mount tmpfs /tmp for hygiene"


def test_agent_services_use_non_root_runtime_without_install_caps() -> None:
    """Agent-bearing containers inherit Dockerfile USER nymeria and do not
    add package-install capabilities in the production compose profile.
    Runtime apt/dpkg installs must use a separate explicit maintenance path.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name in AGENT_SERVICES:
        service = services[name]
        assert service.get("user") not in ("0:0", "0", "root"), (
            f"{name} must not override Dockerfile USER nymeria"
        )
        assert not service.get("cap_add"), f"{name} must not add Linux capabilities"


def test_source_bind_mounts_are_read_only() -> None:
    """Bind mounts of host source (./nymeria, ./run.py) must
    be read-only inside the container. A container compromise should not
    let an attacker overwrite the host's source tree.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name, service in services.items():
        for entry in service.get("volumes", []) or []:
            if not isinstance(entry, str):
                continue
            for target in SOURCE_BIND_MOUNT_TARGETS:
                if f":{target}:" in entry or entry.endswith(f":{target}"):
                    assert entry.endswith(":ro"), (
                        f"{name}: source bind mount must be read-only: {entry!r}"
                    )


def test_no_service_mounts_full_env_file() -> None:
    services = _load_compose("docker-compose.yml")["services"]
    for name, service in services.items():
        for entry in service.get("volumes", []) or []:
            assert ".env.docker" not in str(entry), (
                f"{name} must not mount the full .env.docker secret file"
            )


def test_thin_clients_receive_minimal_environment() -> None:
    services = _load_compose("docker-compose.yml")["services"]
    forbidden = {
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "EMBEDDING_API_KEY",
        "POSTGRES_URI",
        "REDIS_URL",
        "NYMERIA_SECRETS_KEY",
        "FIREBASE_CREDENTIALS_PATH",
        "GOOGLE_OAUTH_CREDENTIALS",
    }
    for name in THIN_CLIENT_SERVICES:
        env = services[name].get("environment") or {}
        assert "NYMERIA_SERVICE_TOKEN" in env, f"{name} needs the API service token"
        leaked = forbidden.intersection(env)
        assert not leaked, f"{name} receives unrelated high-value secrets: {leaked}"


def test_services_have_resource_limits() -> None:
    """Every long-running service must declare mem_limit and pids_limit so
    a runaway process can't exhaust host memory or fork-bomb the kernel.
    Voice services (operator-installed GPU profile) are exempt.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name, service in services.items():
        if name in EXEMPT_SERVICES:
            continue
        assert service.get("mem_limit"), f"{name} must set mem_limit"
        assert service.get("pids_limit"), f"{name} must set pids_limit"


def test_caddy_is_only_publicly_exposed_service() -> None:
    """Production deployments expose only Caddy on 80/443. Every other
    host-published port must bind to 127.0.0.1 so it is reachable via SSH
    tunnel for local dev but not from the public internet.

    Voice services are optional, but their host ports must still be
    loopback-only by default.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name, service in services.items():
        for entry in service.get("ports") or []:
            port_str = entry if isinstance(entry, str) else str(entry.get("published", ""))
            if name == "caddy":
                assert port_str in {"80:80", "443:443"}, (
                    f"caddy must only publish 80/443, got {port_str!r}"
                )
            else:
                assert port_str.startswith("127.0.0.1:"), (
                    f"{name} must bind host port to 127.0.0.1, got {port_str!r}"
                )


def test_network_segmentation_isolates_data_plane() -> None:
    """Postgres and Redis are only reachable from services that legitimately
    speak SQL or RESP. A compromised chat-bot container should not be able
    to open a socket to the database directly.
    """
    cfg = _load_compose("docker-compose.yml")
    services = cfg["services"]
    networks = cfg["networks"]

    assert set(networks.keys()) == {"edge", "backend"}, (
        f"compose must define exactly edge and backend networks, got {set(networks.keys())}"
    )

    expected_data_plane = {"postgres", "redis", "api", "worker"}
    for name, service in services.items():
        if name in EXEMPT_SERVICES:
            continue
        nets = set(service.get("networks") or [])
        if name in expected_data_plane:
            assert "backend" in nets, f"{name} must be on the backend network"
        else:
            assert "backend" not in nets, (
                f"{name} must NOT be on the backend network — it has no "
                f"reason to speak to postgres or redis directly"
            )

    # Data-only services should never touch the edge network.
    for name in ("postgres", "redis"):
        nets = set(services[name].get("networks") or [])
        assert "edge" not in nets, (
            f"{name} must not be on edge — only api and worker proxy "
            f"to it from inside backend"
        )


def test_caddy_service_is_present_and_hardened() -> None:
    """Caddy must exist as the public-facing reverse proxy with the same
    hardening baseline as every other thin-client service, plus the one
    permitted exception (NET_BIND_SERVICE for low-port binding).
    """
    services = _load_compose("docker-compose.yml")["services"]
    assert "caddy" in services, "caddy reverse proxy service is required"
    caddy = services["caddy"]
    assert caddy.get("read_only") is True
    assert caddy.get("cap_drop") == ["ALL"]
    assert set(caddy.get("cap_add") or []) == {"NET_BIND_SERVICE"}
    assert caddy.get("security_opt") == ["no-new-privileges:true"]
    # Must mount the Caddyfile read-only.
    assert any(
        isinstance(v, str)
        and v.startswith("./caddy/Caddyfile:/etc/caddy/Caddyfile")
        and v.endswith(":ro")
        for v in caddy.get("volumes") or []
    ), "caddy must mount ./caddy/Caddyfile read-only"


def _caddy_mcp_matcher_paths() -> set[str]:
    """The paths the Caddyfile's MCP matcher routes to the mcp container."""
    lines = [line.strip() for line in (ROOT / "caddy" / "Caddyfile").read_text().splitlines()]
    proxies = [line for line in lines if line.startswith("reverse_proxy") and "mcp:8001" in line]
    assert len(proxies) == 1, proxies
    target = proxies[0].split()[1]
    if not target.startswith("@"):
        return {target}
    (definition,) = [line for line in lines if line.startswith(f"{target} path ")]
    return set(definition.split()[2:])


def test_caddy_routes_the_bare_mcp_endpoint_to_the_mcp_server() -> None:
    """The streamable-HTTP endpoint is the bare /mcp path: a /mcp/* matcher
    alone sent it to the API, which answered 405 (#429)."""
    paths = _caddy_mcp_matcher_paths()
    assert "/mcp" in paths
    assert "/mcp/*" in paths
    # Nothing broader: /mcpanything must stay with the API.
    assert paths <= {"/mcp", "/mcp/*"}


def test_infra_images_are_digest_pinned() -> None:
    """Third-party images we don't build by default must be
    pinned to a sha256 digest, not a floating tag. A tag like
    ``postgres:15-alpine`` can be re-pointed by the image author or a
    compromised registry; a digest is content-addressed and stable.

    Locally-built images (``nymeria-full:local``, ``nymeria-slim:local``)
    are exempt because we build them from our own Dockerfiles. Optional
    GPU voice images are handled by an explicit-image test below.
    """
    services = _load_compose("docker-compose.yml")["services"]
    must_pin = {"postgres", "redis", "caddy"}
    for name in must_pin:
        image = services[name].get("image", "")
        assert "@sha256:" in image, (
            f"{name} image {image!r} must be digest-pinned (@sha256:...)"
        )


def test_no_floating_latest_tag() -> None:
    """No service may pull ``:latest``. Pinning to an explicit version or
    digest is a soft baseline against accidental upgrades.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name, service in services.items():
        image = service.get("image", "")
        # Locally-built images use the `:local` tag — that's intentional.
        if image.endswith(":local"):
            continue
        assert not image.endswith(":latest"), (
            f"{name} uses :latest tag; pin to a specific version or digest"
        )


def test_voice_images_are_digest_pinned() -> None:
    """qwen3-tts (GPU add-on) keeps the fail-fast placeholder digest; the
    recommended CPU sidecar (speaches) defaults to a real pinned digest so
    the voice profile works out of the box without drifting on a tag.
    """
    services = _load_compose("docker-compose.yml")["services"]
    for name in ("qwen3-tts", "speaches"):
        image = services[name].get("image", "")
        assert "@sha256:" in image, f"{name} must use digest-pinned image syntax"
        assert ":latest" not in image, f"{name} must not default to :latest"


def test_app_dockerfiles_drop_to_non_root_user() -> None:
    """Both app images must end execution as the ``nymeria`` user.

    Running app containers as uid 999 (matching the named-volume ownership
    set by the Dockerfile's chown) is what lets SQLite write its journal
    files under /data. The earlier root + cap_drop ALL combination silently
    broke the scheduled-TODO flow because root without CAP_DAC_OVERRIDE
    could not create files in a dir owned by another uid.
    """
    for dockerfile_name in ("Dockerfile.full", "Dockerfile.slim"):
        content = (ROOT / dockerfile_name).read_text(encoding="utf-8")
        user_directives = [
            line.strip()
            for line in content.splitlines()
            if line.strip().startswith("USER ")
        ]
        assert user_directives, f"{dockerfile_name} has no USER directive"
        assert user_directives[-1] == "USER nymeria", (
            f"{dockerfile_name} must end as USER nymeria, got {user_directives[-1]!r}"
        )


def test_security_sensitive_dependency_floors_or_pins_are_bumped() -> None:
    from packaging.requirements import Requirement
    from packaging.version import Version

    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")

    # Minimum security floor each dependency must meet. These were raised in
    # response to known advisories; the assertion is that requirements.txt
    # cannot install a version BELOW the floor. Raising the floor in
    # requirements.txt above these values is the desired direction and must
    # not fail this test, so we compare the parsed lower bound semantically
    # rather than matching exact strings (which drifts every time a floor or
    # pin is bumped).
    minimum_floors = {
        "fastapi": "0.136.1",
        "starlette": "1.0.0",
        "pydantic": "2.13.4",
        "httpx": "0.27.1",
        "requests": "2.32.0",
        "urllib3": "2.2.2",
        "PyYAML": "6.0.2",
        "Jinja2": "3.1.6",
        "Pillow": "10.4.0",
        "cryptography": "42.0.4",
    }

    # Parse "name -> Requirement" from requirements.txt, skipping comments and
    # -r includes.
    parsed: dict[str, Requirement] = {}
    for raw_line in requirements.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        try:
            req = Requirement(line)
        except Exception:
            continue
        parsed[req.name.lower()] = req

    for name, floor in minimum_floors.items():
        req = parsed.get(name.lower())
        assert req is not None, f"{name} missing from requirements.txt"
        lower_bounds = [
            Version(spec.version)
            for spec in req.specifier
            if spec.operator in (">=", "==", "~=")
        ]
        assert lower_bounds, f"{name} has no lower-bound or pin in {req.specifier!r}"
        effective_floor = max(lower_bounds)
        assert effective_floor >= Version(floor), (
            f"{name} floor {effective_floor} is below the required security "
            f"floor {floor}"
        )


def test_full_image_local_rag_opt_in_is_a_build_arg() -> None:
    """The wizard's local RAG stack (granite + Ettin) runs in-process via the
    optional local-rag extra, which the lean default image omits. The opt-in has
    to reach the IMAGE, so it rides as a compose build arg interpolated from
    `.env.docker` (`NYMERIA_LOCAL_RAG=1`, written by `nymeria init` for a local
    pick) and Dockerfile.full installs the extra only when it is set. Pins both
    halves so the flag cannot silently stop reaching the build."""
    services = _load_compose("docker-compose.yml")["services"]
    for service_name in ("api", "worker"):
        args = services[service_name]["build"].get("args") or {}
        assert args.get("NYMERIA_LOCAL_RAG") == "${NYMERIA_LOCAL_RAG:-0}", (
            f"{service_name} must pass NYMERIA_LOCAL_RAG through as an inert-default build arg"
        )
    dockerfile = (ROOT / "Dockerfile.full").read_text(encoding="utf-8")
    assert "ARG NYMERIA_LOCAL_RAG=0" in dockerfile
    install = dockerfile[dockerfile.index("ARG NYMERIA_LOCAL_RAG=0"):]
    assert 'if [ "$NYMERIA_LOCAL_RAG" = "1" ]' in install
    assert "sentence-transformers" in install
    # CPU-only torch: the default index would pull the multi-GB CUDA build.
    assert "download.pytorch.org/whl/cpu" in install
    # The slim (thin-client) image never carries the extra.
    assert "sentence-transformers" not in (ROOT / "Dockerfile.slim").read_text(encoding="utf-8")


def test_twitch_chatter_service_is_a_pinned_silent_viewer_on_its_own_env_file() -> None:
    """The second Twitch bot (the silent chatter viewer): its own
    profile, role and commands pinned in compose (env_file cannot override
    them), no broadcaster token, per-bot values from an OPTIONAL env file so a
    stack without the bot still validates, and the original service untouched."""
    services = _load_compose("docker-compose.yml")["services"]
    chatter = services["twitch-chatter"]
    env = chatter["environment"]

    assert chatter["profiles"] == ["twitch-chatter"]
    assert env["TWITCH_BOT_ROLE"] == "chatter"
    assert env["TWITCH_CHAT_COMMANDS"] == "false"
    assert "TWITCH_BROADCASTER_TOKEN" not in env
    assert "TWITCH_CHANNEL" not in env  # per bot: comes from the env file
    assert chatter["env_file"] == [{"path": ".env.twitch-chatter", "required": False}]
    assert chatter["command"] == services["twitch-bot"]["command"]
    assert chatter["container_name"] != services["twitch-bot"]["container_name"]

    original = services["twitch-bot"]["environment"]
    assert original["TWITCH_BOT_ROLE"] == "${TWITCH_BOT_ROLE:-moderator}"
    assert "TWITCH_CHAT_COMMANDS" not in original  # default (on) for the mod bot
    assert services["twitch-bot"]["profiles"] == ["twitch"]


# --- #408: the api and worker load the whole .env.docker ------------------


def test_only_the_api_and_worker_load_the_deployment_env_file() -> None:
    """The full env file reaches the two backend processes (every setting an
    operator writes there, secrets included, is theirs to read) and NOT the
    thin clients, which keep receiving only what they declare."""
    services = _load_compose("docker-compose.yml")["services"]

    for name in ("api", "worker"):
        assert services[name].get("env_file") == [
            {"path": ".env.docker", "required": False}
        ], name
    for name, service in services.items():
        if name in ("api", "worker"):
            continue
        for entry in service.get("env_file") or []:
            path = entry["path"] if isinstance(entry, dict) else entry
            assert Path(path).name != ".env.docker", (
                f"{name} loads the whole deployment env file; thin clients get "
                "declared variables only"
            )


def _render_compose(project_dir: Path, *env_file: Path, **env: str) -> dict:
    """``docker compose config`` of the real compose file, with relative
    paths (its env_file entries) resolved against ``project_dir``."""
    import json
    import os
    import shutil
    import subprocess

    import pytest

    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available")
    command = [
        "docker", "compose",
        "-f", str(ROOT / "docker-compose.yml"),
        "--project-directory", str(project_dir),
    ]
    for path in env_file:
        command += ["--env-file", str(path)]
    command += ["config", "--format", "json"]
    # Interpolation prefers the shell environment over --env-file, so an
    # ambient value would reshape the render: drop the ones these tests
    # assert on or that reshape the project (COMPOSE_FILE, _PROFILES, ...).
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("POSTGRES_", "REDIS_", "COMPOSE_", "API_"))
    }
    done = subprocess.run(  # env-gate: test-only docker CLI render, no secrets
        command,
        env={**base, "DISCORD_BOT_TOKEN": "disabled", **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0 and "is not a docker command" in (done.stderr or ""):
        pytest.skip("docker compose plugin not available")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["services"]


def test_a_setting_compose_never_named_reaches_the_api_and_worker(tmp_path) -> None:
    """The measured #408 gap: SCHEDULER_* were set in .env.docker and the
    worker, which runs the only scheduler in this shape, never saw them. The
    compose file's own pins still win over the file, and the thin clients
    still get nothing they do not declare."""
    env_file = tmp_path / ".env.docker"
    env_file.write_text(
        "POSTGRES_PASSWORD=pw\n"
        "REDIS_PASSWORD=pw\n"
        "SCHEDULER_RUN_STUCK_ALERT_MINUTES=7\n"
        "TRIGGER_FAILURE_PAUSE_AFTER=9\n"
        # Host-shaped values the container shape must override:
        "NYMERIA_DATA_DIR=/host/nymeria/data\n"
        "API_PORT=8123\n"
        "API_HOST=127.0.0.1\n"
        "NYMERIA_API_URL=http://localhost:8123\n",
        encoding="utf-8",
    )

    services = _render_compose(tmp_path, env_file)

    for name in ("api", "worker"):
        env = services[name]["environment"]
        assert env["SCHEDULER_RUN_STUCK_ALERT_MINUTES"] == "7", name
        assert env["TRIGGER_FAILURE_PAUSE_AFTER"] == "9", name
        assert env["NYMERIA_DATA_DIR"] == "/data", name
        assert env["API_PORT"] == "8000", name
        assert env["API_HOST"] == "0.0.0.0", name
    assert services["worker"]["environment"]["NYMERIA_API_URL"] == "http://nymeria-api:8000"
    # The host side of the api's port mapping still follows API_PORT.
    assert any(
        str(port.get("published")) == "8123" and int(port.get("target", 0)) == 8000
        for port in services["api"]["ports"]
    )
    assert "SCHEDULER_RUN_STUCK_ALERT_MINUTES" not in services["mcp"]["environment"]


def test_the_worker_runs_on_the_api_environment_plus_its_own_pins(tmp_path) -> None:
    """One shared anchor: a pin added to the api but not the worker (or the
    reverse) would split the two processes that share one data dir."""
    env_file = tmp_path / ".env.docker"
    env_file.write_text("POSTGRES_PASSWORD=pw\nREDIS_PASSWORD=pw\n", encoding="utf-8")

    services = _render_compose(tmp_path, env_file)

    api, worker = services["api"]["environment"], services["worker"]["environment"]
    assert set(worker) - set(api) == {"WORKER_MODE", "NYMERIA_API_URL"}
    assert set(api) - set(worker) == set()
    assert {k for k in api if api[k] != worker[k]} == set()


def test_the_stack_still_renders_without_an_env_file(tmp_path) -> None:
    services = _render_compose(tmp_path, POSTGRES_PASSWORD="pw", REDIS_PASSWORD="pw")

    assert services["worker"]["environment"]["NYMERIA_DATA_DIR"] == "/data"


def _named_volume_targets(service: dict, compose: dict) -> set[str]:
    targets = set()
    for mount in service.get("volumes", []):
        source, _, rest = str(mount).partition(":")
        if source in (compose.get("volumes") or {}):
            targets.add(rest.split(":")[0])
    return targets


def test_runtime_settings_persist_on_a_named_volume() -> None:
    # #254: without NYMERIA_SETTINGS_FILE a setting changed in the app landed
    # in /app/.env, the container's writable layer, and vanished on the next
    # recreate. Every agent-running service must name a file whose directory
    # is a NAMED volume, the only mount here that survives `up -d`.
    for filename, services in (
        ("docker-compose.yml", ("api", "worker")),
        ("docker-compose.single.yml", None),
        ("docker-compose.single.published.yml", None),
    ):
        compose = _load_compose(filename)
        for name in services or compose["services"]:
            service = compose["services"][name]
            env = service.get("environment") or {}
            if services is None and ("NYMERIA_DATA_DIR" not in env or service.get("profiles")):
                continue  # a sidecar (searxng, a bot), not the Nymeria service
            settings_file = env.get("NYMERIA_SETTINGS_FILE")
            assert settings_file, f"{filename}:{name} sets no NYMERIA_SETTINGS_FILE"
            parent = str(Path(settings_file).parent)
            assert parent in _named_volume_targets(service, compose), (
                f"{filename}:{name}: {settings_file} is not on a named volume"
            )


# #101 entry 15 of 2026-08-23: the single-container shape runs chat-app bots as
# profile-gated sidecars from its own image. Twitch stays out: its stream
# listener pulls PyAV (bundled ffmpeg) and streamlink, about 120 MB installed,
# against about 3 MB for the other three.
SINGLE_BOT_PLATFORMS = ("discord", "telegram", "slack")
SINGLE_COMPOSES = (
    "docker-compose.single.yml",
    "docker-compose.single.published.yml",
    "nymeria/setup/assets/docker-compose.single.published.yml",
)


def _extra_names(extra: str) -> set[str]:
    import re
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    specs = data["project"]["optional-dependencies"][extra]
    return {re.split(r"[<>=!~\[;\s]", spec, maxsplit=1)[0].lower() for spec in specs}


def _requirement_names(filename: str) -> set[str]:
    import re

    names = set()
    for raw in (ROOT / filename).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            names.add(re.split(r"[<>=!~\[;\s]", line, maxsplit=1)[0].lower())
    return names


def test_single_image_carries_the_chat_bot_sdks_but_not_twitch() -> None:
    import shlex

    dockerfile = (ROOT / "Dockerfile.single").read_text(encoding="utf-8")
    # The pip RUN instruction itself (continuations joined), not a comment.
    logical = dockerfile.replace("\\\n", " ").splitlines()
    [pip_run] = [line for line in logical if line.startswith("RUN pip install")]
    words = shlex.split(pip_run.split("&&", 1)[0])
    installed = [words[i + 1] for i, word in enumerate(words) if word == "-r"]
    assert installed == ["requirements.txt", "requirements-bots-chat.txt"]
    chat = _requirement_names("requirements-bots-chat.txt")
    expected = set().union(*(_extra_names(p) for p in SINGLE_BOT_PLATFORMS))
    assert chat == expected
    assert not chat & _extra_names("twitch")
    # The full image still gets every platform (requirements-bots includes it).
    assert "-r requirements-bots-chat.txt" in (ROOT / "requirements-bots.txt").read_text()


@pytest.mark.parametrize("filename", SINGLE_COMPOSES)
def test_single_compose_bots_are_hardened_thin_clients(filename: str) -> None:
    compose = _load_compose(filename)
    services = compose["services"]
    app = services["nymeria-single"]
    full = _load_compose("docker-compose.yml")["services"]
    forbidden = {
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
        "EMBEDDING_API_KEY", "NYMERIA_SECRETS_KEY", "GOOGLE_OAUTH_CREDENTIALS",
    }
    bots = {name for name, svc in services.items() if "-bot" in " ".join(svc.get("command") or [])}
    assert bots == {f"{p}-bot" for p in SINGLE_BOT_PLATFORMS}, bots
    for platform in SINGLE_BOT_PLATFORMS:
        name = f"{platform}-bot"
        bot = services[name]
        where = f"{filename}:{name}"
        assert bot["profiles"] == [platform], where
        assert bot["image"] == app["image"], where
        # Same image, same way of getting it: the source compose builds it
        # (a bot-only `up` must not try to pull a local tag); the published
        # one pulls it like the app does.
        assert bot.get("build") == app.get("build"), where
        assert bot.get("pull_policy") == app.get("pull_policy"), where
        assert bot["command"] == [
            "python", "run.py", name, "--api-url", "http://nymeria-single:8000"
        ], where
        # Never the whole env file: it carries the vault key and every
        # provider key. The same curated keys as the full stack's bot.
        assert "env_file" not in bot, where
        env = bot.get("environment") or {}
        assert set(env) == set(full[name]["environment"]), where
        assert not forbidden & set(env), where
        assert env["NYMERIA_DATA_DIR"] == "/data", where
        # The service token the app self-mints lives on the data volume.
        assert "nymeria_single_data:/data" in bot["volumes"], where
        for entry in bot["volumes"]:
            if entry.startswith("./"):
                assert entry.endswith(":ro"), where
        assert bot["read_only"] is True, where
        assert {"/tmp", "/home/nymeria"} <= set(bot["tmpfs"]), where
        assert bot["security_opt"] == EXPECTED_SECURITY_OPT, where
        assert bot["cap_drop"] == EXPECTED_CAP_DROP, where
        assert bot.get("mem_limit") and bot.get("pids_limit"), where
        assert bot["depends_on"]["nymeria-single"]["condition"] == "service_healthy", where
        health = " ".join(bot["healthcheck"]["test"])
        assert f"service_health check {name} --api-url http://nymeria-single:8000" in health, where
