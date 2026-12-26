# Slim Single-Process Launcher

`python3 run.py slim` runs everything Nymeria needs for local/personal use
in a **single Python process**: the REST API, the in-process ticker, the
watchdog sweep, and the Streamable HTTP MCP endpoint, all backed by SQLite
files in `data/`. There is no Docker, no Redis, and no Postgres.

This is the right launcher for:

- Trying Nymeria on a laptop in under a minute
- Self-hosting for one person on a VPS without docker compose
- Regression testing the sub-turn prompt queue locally (the queue + thread
  locks are process-local, so the single-process shape gives you the real
  semantics without a multi-container deployment)

For multi-user or production deployments use the Docker stack instead. See
[README.md](deployment-README.md) for the side-by-side comparison.

## Quick start

From a packaged install (`uv tool install nymeriaos`, then `nymeria init`):

```bash
nymeria slim
```

From a source checkout:

```bash
cd Nymeria
python3 run.py slim
```

That binds to `127.0.0.1:8000`. Override with flags:

```bash
python3 run.py slim --host 0.0.0.0 --port 8001
```

On first boot:

- `data/accounts.db` is created.
- `data/BOOTSTRAP_TOKEN.txt` is written (mode `0600`). Paste this `nym_<token>`
  value into the desktop/mobile Setup Wizard once.
- `data/SLIM_SERVICE_TOKEN.txt` is written (mode `0600`). This is an
  *internal* admin token that the in-process trigger-fire and
  command-service callers use to authenticate against the API in the same
  process (MCP tool calls forward the MCP caller's own token). **Do not** paste this into the Setup Wizard. It is a
  service credential, not a user credential.

## URLs

| Service | URL |
|---|---|
| REST API | `http://127.0.0.1:8000` |
| Health  | `http://127.0.0.1:8000/health` |
| MCP (Streamable HTTP) | `http://127.0.0.1:8000/mcp` |

## What the launcher does for you

`python3 run.py slim` applies the following runtime env overrides **before**
settings are cached, so the running process always uses SQLite even if
your shell or `.env.docker` exports Docker-oriented values:

- `DATABASE_BACKEND=sqlite`
- `REDIS_ENABLED=false` (and `REDIS_URL` is unset)
- `API_HOST` / `API_PORT` set to the launcher flags
- `NYMERIA_API_URL` set to a loopback URL the same process can reach

Then it constructs the FastAPI app with `slim_mode=True`, which:

- Forces the in-process ticker on (no separate worker container).
- Bootstraps the `bot-service` admin user and reuses or mints
  `SLIM_SERVICE_TOKEN.txt`.
- Mounts the MCP ASGI app at `/mcp` (before the SPA fallback route).
- The watchdog sweep rides the agent's in-process ticker (no separate
  startup task). It still respects `WATCHDOG_ENABLED=false` and the
  `NYMERIA_WATCHDOG_DISABLED` / flag-file kill switches.

## Flags

| Flag | Default | Purpose |
|---|---|---|
| `--host`, `-H` | `127.0.0.1` | Bind host |
| `--port`, `-p` | `8000` | Bind port |
| `--data-dir` | unset | Runtime data directory (writes `NYMERIA_DATA_DIR`) |
| `--missed-work-policy` | `run` | Startup policy for scheduled TODOs missed while offline: `run` executes them automatically, `ask` holds them until released |
| `--active-execution-stale-minutes` | `1440` | Minutes before an interrupted scheduled-TODO execution marker is considered stale |
| `--no-mcp` | off | Skip mounting `/mcp` (debug only) |
| `--no-watchdog` | off | Skip the watchdog ticker sub-loop (sets `NYMERIA_WATCHDOG_DISABLED`; debug only) |

More than one install on a host (a second slim install, or one beside a
Docker install): give each its own root and address it with the global flag
before the command, `nymeria --root <dir> slim` (any command takes it). See
"One root holds one install" under API Server and Paths in
[configuration.md](../configuration.md).

## On/off local operation

The default slim behavior is still server-like: if a scheduled TODO became
due while slim was stopped, startup rebuilds `todo_schedule.db` from TODO
files and the ticker runs the missed TODO on the next poll.

Desktop-managed or laptop-local installs can opt into ask mode:

```bash
python3 run.py slim --missed-work-policy ask --active-execution-stale-minutes 10
```

In ask mode, TODOs that were already overdue at startup are held in
`data/scheduler_state.json` and do not execute until an admin runs
`/scheduler release` from any client, or calls:

```bash
curl -X POST http://127.0.0.1:8000/scheduler/missed-work/run \
  -H "Authorization: Bearer nym_<admin-token>"
```

`/scheduler` (or `GET /scheduler/status` with an admin token) shows which
process runs the scheduler, the pending missed TODOs, the trigger catch-up
pause, last clean shutdown, and active execution marker count. Future TODOs
that become due after startup still run normally.

The active-execution stale window exists for interrupted local runs. If a
laptop sleeps or the process is killed while a scheduled TODO is in progress,
the marker prevents duplicate execution until it ages out. Keep the default
24-hour window for always-on servers; use a shorter value only for explicitly
desktop-managed local backends.

## Windows: native install and logon autostart

On Windows 11 the recommended shape is native Slim, installed with `uv` (which
fetches its own Python, so the Microsoft Store `python` stub does not matter).
`install.ps1` drives the whole flow: it installs `uv`, runs
`uv tool install nymeriaos`, puts `nymeria` on PATH, runs `nymeria init` then
`nymeria doctor`, and offers logon autostart. Fetch and run it in one line
from PowerShell:

```powershell
irm https://nymeriaos.com/install.ps1 | iex
```

With `-Nym` the same script installs only the terminal client
([Quick start](../getting-started/QUICKSTART.md#terminal-client)).

Update later with `nymeria upgrade`. On Windows it finishes in a new window,
because Windows keeps a running program's files locked: it waits for the
command to exit, closes every running NymeriaOS process (the backend and any
other `nymeria` window), upgrades, and re-runs the `NymeriaOS Slim` logon task
if a backend had been running. A log of the window lands beside its script in
`%TEMP%` (`nymeria-upgrade-<time>.log`). Config and data live
under `%USERPROFILE%\.nymeria` (the same `~/.nymeria` root every packaged
install uses), so they survive an upgrade.

Logon autostart is a per-user scheduled task named `NymeriaOS Slim`. It runs
`nymeria slim` through a generated `%USERPROFILE%\.nymeria\nymeria-slim-hidden.vbs`
launcher so no console window appears, and it runs in your interactive session
(no stored password). Manage it with:

```powershell
schtasks /run    /tn "NymeriaOS Slim"   # start now without logging out
schtasks /query  /tn "NymeriaOS Slim"   # check state
schtasks /delete /tn "NymeriaOS Slim" /f  # remove autostart
```

Because a desktop PC is an intermittent host (off overnight, asleep, logged
out), the On/off local operation semantics above apply directly: a TODO that
came due while you were logged out runs on the next startup catch-up sweep, and
the active-execution stale window guards a TODO interrupted by logoff or sleep.
Every Slim store is WAL and writes atomically, so a hard logoff
(`TerminateProcess`) loses at worst undrained observe hooks, never data. There
is no `nymeria service` backend on Windows yet; the scheduled task is the
supervision mechanism (for crash-restart supervision see WinSW).

## Subscription logins without Docker (native CLIProxy)

Subscription OAuth (Claude Max/Pro, ChatGPT, and the other CLIs) runs through
CLIProxy, a separate proxy program. On a bare-metal install the setup wizard's
"Where is CLIProxy?" step offers a third option besides pointing at an
existing proxy or starting a Docker container: **Set up CLIProxy natively here
(no Docker)**. It is shown for local and background-service hosting on Windows,
Linux and macOS (amd64 and arm64), and never for Docker hosting, because a
backend container cannot reach the native proxy's loopback-only listener.

What it does:

- Downloads the pinned upstream release (`router-for-me/CLIProxyAPI`, the same
  version as the Docker image pin) for this OS, checks it against a SHA-256
  written into Nymeria's code, and installs only the binary under
  `<root>/cliproxy/bin/`. Upstream publishes checksums but no signatures, so
  the in-code pin is the integrity check.
- Writes `<root>/cliproxy/native-config.yaml` (the same cloak settings as the
  Docker shape, in its own file so a Docker proxy's `config.yaml` is never
  touched; listener and management API on `127.0.0.1:8318` only) and the
  plaintext management secret beside it, then starts the proxy for the login
  step.
- Writes `CLIPROXY_NATIVE=true` to `config.env`. From then on `nymeria slim`
  (and the slim background service) runs the proxy as its own child: started
  at boot, restarted if it crashes, stopped on shutdown and on `/restart api`.
  The child is tied to the backend's lifetime (a Windows job object, Linux
  `PR_SET_PDEATHSIG`), so a hard-killed backend never strands a proxy holding
  the port. A proxy already answering with this install's management secret
  (for example one left running on macOS, which has no parent-death hook) is
  used as is rather than started twice; a server on the port that rejects the
  secret is refused rather than retried, because the proxy bans an IP after
  five bad secrets.

Logs go to `<root>/cliproxy/logs/cliproxy.log` (rotated once past 10 MB at
each start). Logins live in `<root>/cliproxy/auths/` and survive a re-run of
the wizard. To stop using it, re-run `nymeria init` and pick another option
(the line is dropped), or set `CLIPROXY_NATIVE=false`.

## Verifying the launch

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/scheduler/status -H "Authorization: Bearer nym_<admin-token>"
python3 run.py users list      # 'default' (admin), 'bot-service' (admin)
ls data/SLIM_SERVICE_TOKEN.txt # exists, mode 0600
ls data/BOOTSTRAP_TOKEN.txt    # only on first boot
```

A Streamable HTTP MCP client (e.g. Claude Code's `mcp` config) can connect
to `http://127.0.0.1:8000/mcp` using `SLIM_SERVICE_TOKEN.txt` as the bearer.

## Token files: a quick map

| File | Audience | Purpose | Persistence |
|---|---|---|---|
| `data/BOOTSTRAP_TOKEN.txt` | The human operator | First-run admin login for the Setup Wizard | Auto-deleted when first used |
| `data/SLIM_SERVICE_TOKEN.txt` | Slim's same-process callers (triggers, commands) | Internal admin service credential | Persists; reused on every boot |

## Docker users: what does NOT work

Setting `REDIS_ENABLED=false` in `.env.docker` does **not** collapse the
Docker stack to single-process semantics: `docker-compose.yml` hard-codes
Redis settings on the API container and runs a separate `worker` service.
For sub-turn-queue testing, use `python3 run.py slim` instead, or write a
temporary compose override that scales `worker` to zero and overrides API
env to `DATABASE_BACKEND=sqlite` + `REDIS_ENABLED=false` with no
`REDIS_URL`. That override is a test harness, not a Docker-stack fix.

## Known limitations

- This launcher is the right shape for one user, give or take. Heavy
  concurrent writes start queueing past ~10 active users.
- Cross-process work (e.g. the Docker stack's pending-prompt queue and
  thread locks) is **not** addressed by this launcher; it is a separate
  workstream tracked in the slim-single-process audit doc.
