# NymeriaOS Quick Start Guide

Get NymeriaOS running in under 10 minutes.

## Prerequisites

- **Python 3.11+** - Check with `python3 --version`. If you install with `uv`
  (below), uv can fetch a matching Python for you, so you do not have to install
  one first.
- **An installer** - [`uv`](https://docs.astral.sh/uv/) (recommended) or `pipx`
  (`python3 -m pip install --user pipx`).
- **LLM API Key** - From one of:
  - [Anthropic](https://console.anthropic.com/) (recommended)
  - [OpenAI](https://platform.openai.com/)
  - [OpenRouter](https://openrouter.ai/)

## Step 1: Install NymeriaOS

### Two install channels

- **Stable** installs the published `nymeriaos` package from PyPI. It is the
  recommended path, and the one to use on Windows.
- **Source** clones the repository and installs it in editable mode. Pick this
  one if you want to read or change the code, let the agent modify its own
  source, or run either Docker shape (both build from the checkout).

### One-line installer (front door)

The installer lets you pick a track and runs the right commands for you:

```bash
curl -fsSL https://nymeriaos.com/install.sh | sh
```

On Windows, in PowerShell:

```powershell
irm https://nymeriaos.com/install.ps1 | iex
```

It asks whether you want **Slim** (simpler, best for a few users; single process
on SQLite via `uv`, no Docker), **Full** (more robust, Postgres and Redis; runs in
Docker, so the script clones the repository and builds the images locally, and
it can install Docker for you on Linux), or **Source** (hackable: a git checkout
with an editable install, for working on Nymeria or letting the agent modify its
own source). Non-interactive use: `... | sh -s -- --slim`, `--full`, or
`--source`. `--nym` installs only [the terminal client](#terminal-client).
Cautious users can download and read the script first:

```bash
curl -fsSL https://nymeriaos.com/install.sh -o install.sh
```

The short URLs redirect to the scripts in the public repository,
`https://raw.githubusercontent.com/ManningAskew7/NymeriaOS/main/install.sh`
and `install.ps1` beside it; fetch those directly if you would rather not go
through the redirect.

### Terminal client

`nym` is the terminal chat: one native binary for Linux, macOS and Windows. It
works with a backend on the same machine or on another one, and is installed on
its own:

```bash
curl -fsSL https://nymeriaos.com/install.sh | sh -s -- --nym
```

On Windows, in PowerShell:

```powershell
& ([scriptblock]::Create((irm https://nymeriaos.com/install.ps1))) -Nym
```

The script downloads the build for your machine from the newest
[release](https://github.com/ManningAskew7/NymeriaOS/releases) that has one,
checks it against its published SHA-256, and puts it in `~/.local/bin`. Run the
same command again to update; `nymeria upgrade` does not touch it. Then start
`nym`. With a backend installed on the same machine it signs itself in; for
another one, type `/login https://your.backend` inside it. The full guide is
[`nymeria-cli/README.md`](https://github.com/ManningAskew7/NymeriaOS/blob/main/nymeria-cli/README.md).

### Manual install: the Stable channel

`uv` is the recommended installer (it is fast and can fetch a matching Python
for you); `pipx` also works.

With `uv` (recommended):

```bash
uv tool install nymeriaos
nymeria init
nymeria doctor
nymeria slim
```

Update later with `nymeria upgrade`. It runs the upgrade that matches how you
installed (`uv tool upgrade nymeriaos` or `pipx upgrade nymeriaos`), shows the
plan and asks first, then restarts the background service so it runs the new
version (`--dry-run` shows the plan only, `--yes` skips the question). An
editable source checkout is updated with `git pull` instead, and the command
says so. With `NYMERIA_PYPI_SIMPLE_INDEX_URL` set, as for the installers, it
upgrades from that index.

On Windows, `nymeria upgrade` finishes in a new window: it waits for the
command to exit, closes every running NymeriaOS process (the backend and any
other `nymeria` window, forcibly, since a background process cannot be asked
to quit), upgrades, and re-runs the `NymeriaOS Slim` logon task if a backend
had been running. If something refuses to close, it stops without upgrading
and says so, rather than leave a half-replaced install. If you run uv by
hand instead, stop NymeriaOS first (the wizard, `nymeria slim`, or the
background service) before any `uv tool install` or `uv tool upgrade` of
`nymeriaos`. uv rebuilds the tool's environment, and Windows keeps a running
program's files locked, so an install attempted while it runs stops halfway and
leaves a half-deleted install (the repair is the same command, run again with
nothing running). For the same reason `nymeria init` on Windows does not
install the local semantic-memory extra itself: it points you at
`nymeria upgrade --add-extra local-rag` to run once setup has finished.

`nymeria upgrade --add-extra <extra>` (repeatable) adds an optional extra to a
uv tool install the same careful way, keeping the extras you already have: for
example `local-rag` (local semantic memory) or `voice-local` (in-process
voice). It also works on an editable source install.

With `pipx`:

```bash
pipx install nymeriaos
nymeria init
nymeria doctor
nymeria slim
```

To try NymeriaOS without a persistent install, run it ephemerally with
`uvx --from nymeriaos nymeria slim`.

### Manual install: the Source channel

This is the hackable install. Edits under the checkout, yours or the agent's
own, apply on the next restart, and git gives you diff/branch/revert safety:

```bash
git clone https://github.com/ManningAskew7/NymeriaOS.git ~/NymeriaOS
uv tool install --editable ~/NymeriaOS/Nymeria
nymeria init
```

Update later with `git -C ~/NymeriaOS pull --ff-only`, then restart the backend.
Re-run `uv tool install --editable ~/NymeriaOS/Nymeria` only when the
dependencies changed.

A source install is also what unlocks the Docker shapes, both the single
container and the full Postgres + Redis stack: they build their images from the
checkout, and the wizard detects the checkout automatically. The beta ships no
container images, so every Docker path needs a checkout.

### Extras

The default install is lean. Optional chat-platform bots and heavy integrations
install as extras, for example `uv tool install "nymeriaos[discord]"` (or
`pipx install "nymeriaos[discord]"`). Use `nymeriaos[bots]` for every chat platform,
or combine extras like `nymeriaos[postgres,redis,voice]`. Available extras:
`discord`, `telegram`, `slack`, `bots`, `postgres`, `redis`, `voice`,
`browser`, `firebase`, `all`.

### First run: `nymeria init`

`nymeria init` opens an interactive setup wizard. The first screen picks the
setup depth. Quickstart (the recommended default) asks only the essentials:
how to host the backend, the LLM, your timezone (detected, you just confirm
it), and remote access. The LLM step offers three equal paths: paste a
provider API key (the picker shows where to get each key, including the free
tiers: Google AI Studio, OpenRouter `:free` models, NVIDIA NIM), log in with
an existing AI subscription through CLIProxy (behind a terms-of-service
disclaimer; on a bare-metal install setup can run CLIProxy natively, with no
Docker, see [deployment-slim.md](../deployment/deployment-slim.md)), or run a
free local model with Ollama (no account at all; the
wizard lists your installed models and checks the server is running).
Everything
else gets free, keyless defaults you can change later in the app: local
semantic memory, keyless in-process web search (DDGS metasearch on every
shape; picking SearXNG instead still deploys its bundled container on
Docker), the built-in page fetcher, local voice on
bare-metal installs, and the default bundled skill kits. Full setup walks every step
instead (tool families, embeddings, image generation, voice, context tuning,
agent limits). A third option, finishing setup in the desktop app, is on the
way.

Hosting: run the backend directly, install a background service, or run it in
Docker. The Docker options need a source checkout, because the beta publishes
no container images and the compose files build them locally. Move with the
arrow keys, Enter to advance, Esc to go back a step, and Ctrl+Q to quit. A
review screen confirms before anything is written.

After you confirm, NymeriaOS validates the provider key with a small LLM API
call (unless you pass `--skip-llm-test`), writes `~/.nymeria/config.env`, creates
`~/.nymeria/data/`, and mints the first bootstrap admin token. The token handoff
and a capability summary print to the terminal after the wizard closes. Optional
provider keys (embeddings, OpenAI tools, Gemini, Perplexity) can be supplied with
flags now and will get their own wizard steps later.

Local semantic memory (the quickstart default) needs the `local-rag` extra:
sentence-transformers plus PyTorch, a few hundred MB, with the models
downloading on first use. On Linux and macOS the wizard offers to install it
on the spot. On Windows it prints a command to run after setup instead,
`nymeria upgrade --add-extra local-rag`, which closes NymeriaOS first and
restarts the logon task afterwards (the raw uv command is printed too); the
capability summary shows semantic memory as not ready until then.

On a fresh interactive install that starts the backend from the wizard ("Start
now" with local or background-service hosting), the wizard also opens your
browser once the backend is healthy, already signed in: the web UI consumes a
one-time `#token=` URL fragment, exchanges it for a long-lived personal token,
and scrubs it from the address bar. You never have to see or paste a token on
that path. The printed handoff remains for every other case (Docker, SSH,
headless, reconfigures), and pasting the bootstrap token still works as
before.

The wizard ends on a summary card: where the install lives (root, config,
data), how to sign in (the web UI URL, the remote URL if you set one up, and
the one-time token or the file that holds it), the start commands, which
capabilities are ready, how to start a chat-app bot, and a few follow-up
commands. Paths and commands print on one line each, so they copy cleanly.
Lost it (a cleared terminal, a closed window)? `nymeria info` prints the same
card again from the config on disk, adds whether the backend is running right
now, and says if the token was already used or has expired (with the command
that mints a new one). It shows the token itself only when its output is a
terminal; `--show-token` / `--no-show-token` override that, so a piped or
logged run never carries the token by accident.

For unattended setup, `nymeria init --non-interactive` takes flags instead of
prompting (see "Scripted setup" below). `nymeria doctor` checks the installed
Python version, config files, data directory, LLM connectivity, local databases,
optional Redis/voice setup, bundled frontend, and API port before you start the
server, plus the SearXNG search backend with one test search when SearXNG is in
your default tools.

Packaged installs store config and writable data under `~/.nymeria/` by
default. After `nymeria api` starts, open `http://localhost:8000`; the backend
serves the bundled web UI from the same origin (the full client, see
[frontends/web-client.md](../frontends/web-client.md)).

### Docker From A Source Checkout

Use this path when you want the full local service stack:

```bash
cd nymeria-desktop
npm install
npm run build
cd ../Nymeria
cp .env.docker.example .env.docker
# Edit .env.docker and add your LLM provider/key plus REDIS_PASSWORD and POSTGRES_PASSWORD.
DISCORD_BOT_TOKEN=disabled docker compose --env-file .env.docker up -d --build
```

The API will be available at `http://localhost:8000`. The compose file mounts
`nymeria-desktop/build` into the API container, so rebuild the frontend after
frontend changes if you are using the backend-served web UI. On first boot,
read the bootstrap account token from the shared Docker data volume or from the
API logs. From the `Nymeria/` directory:

```bash
docker compose --env-file .env.docker exec api cat /data/BOOTSTRAP_TOKEN.txt
docker compose --env-file .env.docker logs api
```

Paste the token into the web UI setup wizard.

For the full source-checkout service stack above, use the compose flow directly
rather than `nymeria init`. Create `.env.docker` from the example and edit it in
the source checkout so provider credentials are written to the Docker runtime
config, not to a packaged `config.env`.

### Source-Checkout Development

Use this path when you are changing backend code locally:

```bash
cd Nymeria
python3 -m pip install --user -r requirements.txt
```

From a source checkout, you can also install the backend package in editable
mode. This uses `pyproject.toml` and keeps the `nymeria` package importable
while you work:

```bash
python3 -m pip install --user -e .
```

SQLite is the default backend and needs no extra packages. If you want local
development to use PostgreSQL instead, install the Postgres checkpoint extras
after the base dependencies:

```bash
python3 -m pip install --user -r requirements-postgres.txt
# or, when using the package metadata:
python3 -m pip install --user -e ".[postgres]"
```

## Step 2: Configure Environment

Packaged installs normally do this through `nymeria init`; source and Docker
launches usually use dotenv files.

For a full local/Docker config template:

```bash
cp .env.docker.example .env.docker
```

Or create `.env` manually for a lighter local setup. The runtime loads `.env`,
`config.env`, and `.env.docker` if present.

## Step 3: Set Your API Keys

Edit `.env`, `config.env`, or `.env.docker` and fill in the required values:

### Account token

The legacy shared `NYMERIA_API_KEY` was retired in the multi-user refactor. The
first time setup or API boot finds an empty accounts DB it auto-creates a
`default` admin user and writes the raw account token to
`<data_dir>/BOOTSTRAP_TOKEN.txt` (mode 0600). `nymeria init` prints the token
file path and a platform-specific copy command that reads the `nym_<token>` value
from the file without putting the token itself in shell history (and, on the
interactive local happy path, opens the browser already signed in so no paste
is needed at all). Paste that
`nym_<token>` account token into the desktop/mobile Setup Wizard, not an
LLM provider API key, then delete the file. See
[accounts.md](../agent-systems/accounts.md) for the full account model and the
`python3 run.py users` CLI for provisioning additional users. Beta scope:
multi-user operation is not yet tested or supported, so run one deployment per
person and use the owner (admin) account; additional accounts are experimental.

### Set Your LLM Provider API Key

For Anthropic (default):
```ini
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-<key>
```

For OpenAI:
```ini
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-<key>
```

For OpenRouter:
```ini
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-<key>
```

Optional capability keys:

```ini
EMBEDDING_API_KEY=sk-<key>       # Semantic memory/RAG/skill search
OPENAI_API_KEY=sk-<key>          # OpenAI image generation/STT/OpenAI-backed tools
# OPENAI_DIRECT_API_KEY=sk-<key> # the same tools when OPENAI_API_KEY is a CLIProxy (codex, gemini-cli, kimi, grok) key
GEMINI_API_KEY=<key>             # Gemini image generation and TTS tools
# GEMINI_DIRECT_API_KEY=<key>    # the same tools when GEMINI_API_KEY is a CLIProxy (antigravity) key
PERPLEXITY_API_KEY=pplx-<key>    # Web search
```

If `LLM_PROVIDER=openai`, the primary `OPENAI_API_KEY` also covers optional
OpenAI-backed features.

For scripted setup in CI or an offline support session, `nymeria init` accepts
`--non-interactive` plus `--provider`, `--model`, and `--api-key` (all three are
required for a fresh install), and `--root` / `--data-dir` to control where
config and data are written. `--auth-method local_model` scripts the local
branch: it pins `--provider ollama` (an explicit `--provider` wins) and
needs no `--api-key`, just `--model` (for example `qwen3:8b`). Optional connection flags are `--base-url` and
`--api-mode responses|chat_completions` for OpenAI-compatible providers, plus
`--hosting local|service|docker` and `--port` (the API listen port, default
8000; the wizard asks the same question interactively and warns when the port
is already in use). `--next-action print_commands|cli|start_api_open_frontend`
selects the closing handoff. Optional capability keys can be supplied with
`--embedding-api-key`, `--openai-api-key`, `--gemini-api-key`, and
`--perplexity-api-key`. Add `--quick` to apply the Quickstart tier's keyless
defaults (free local RAG, keyless web search and fetch, local voice on bare
metal, all skill kits) to the scripted setup, for example:

```bash
nymeria init --non-interactive --quick --provider anthropic \
  --model claude-opus-4-8 --api-key sk-ant-... --start
```

Re-running `nymeria init --non-interactive` against an existing install
reconfigures it: the current values load from disk and only the flags you pass
change, so omitted flags (including `--api-key`) keep their current values.
Add `--skip-llm-test` to write config without the live checks (the provider
key test and the post-start chat smoke test), and `--force` to discard the
existing `config.env` and rebuild it from flags alone. Add `--run-doctor` for
the quick post-init doctor check, or `--full-doctor` when you also want doctor
to make its own live LLM check. On a Docker install, settings saved in the app
(`/data/settings.env`) override `.env.docker`; when a reconfigure changes a
route or credential key the app also saved, the wizard asks whether to drop
the app's copy (headless runs warn; `--clear-app-overrides` drops them
without asking). A section run such as `nymeria init provider` ends by naming
the `docker compose ... up -d` command that applies the change.

To diagnose an existing install without changing files, run:

```bash
nymeria doctor
```

If you are offline or intentionally testing without provider access, use
`nymeria doctor --skip-llm-test` to keep the rest of the checks useful.

## Step 4: Start the Backend

For solo/local use the simplest path is `python3 run.py slim`, which runs
the API, ticker (including the watchdog sweep), and MCP in a single process backed by SQLite;
no Docker, no Redis, no Postgres:

```bash
python3 run.py slim
```

You should see:
```
Starting NymeriaOS SLIM (single-process) on 127.0.0.1:8000
  - Mode: SQLite + in-process ticker + embedded MCP
  - Internal API URL: http://127.0.0.1:8000
  - Data directory: <data_dir>
  - MCP endpoint: http://127.0.0.1:8000/mcp
```

`python3 run.py slim` writes an internal `data/SLIM_SERVICE_TOKEN.txt`
(mode 0600) on first boot so embedded MCP and trigger fires
can authenticate against the API in the same process. That is NOT the
human bootstrap token; paste `data/BOOTSTRAP_TOKEN.txt` into the desktop
Setup Wizard, not `SLIM_SERVICE_TOKEN.txt`. See
[deployment-slim.md](../deployment/deployment-slim.md) for the full launcher reference.

For source-checkout API-only development, use:

```bash
python3 run.py api
```

When installed as a package, use:

```bash
nymeria slim
# or
nymeria api
```

`nymeria api` prints:
```
Starting NymeriaOS API server on 0.0.0.0:8000
  - API docs: disabled (set NYMERIA_API_DOCS=true to enable)
```

For full multi-process Docker deployments with separate API, worker, MCP,
PostgreSQL, and Redis services, use the Docker Compose path above.

### Backend Validation

Install the development requirements when you want to run backend linting,
tests, or coverage. Docker production images intentionally omit `pytest`,
`pytest-cov`, `ruff`, and other dev-only packages:

```bash
python3 -m pip install --user -r requirements-dev.txt
# or, when using the package metadata:
python3 -m pip install --user -e ".[dev]"
python3 -m ruff check nymeria tests run.py
python3 -m pytest tests --cov=nymeria --cov=run --cov-report=term --cov-fail-under=38
```

## Step 5: Open the Web UI or Desktop App

For package installs and source checkouts with a bundled frontend, open:

```text
http://localhost:8000
```

The backend-served web UI auto-detects the current origin as the API URL after
`/health` succeeds. It is the same app as the desktop build and the primary
GUI for the beta; see [frontends/web-client.md](../frontends/web-client.md)
for the first-run flow, what stays desktop-only, token storage, and remote
access.

For the Windows desktop app, download the installer (`.exe`) attached to a
release on the
[Releases page](https://github.com/ManningAskew7/NymeriaOS/releases). It is
unsigned for the beta, so Windows SmartScreen shows a warning: click "More
info", then "Run anyway". The app is a client only. It does not bundle or
start a backend; it connects to any backend URL with an account token. Then:

1. Start or choose a separately installed backend
2. Open the NymeriaOS desktop app
3. The setup wizard will guide you through:
   - Entering the backend URL (default: `http://localhost:8000`)
   - Pasting a `nym_<token>` account token, such as the bootstrap token from
     `<data_dir>/BOOTSTRAP_TOKEN.txt` on a first local backend boot
   - Testing the connection

After an admin token is connected, provider configuration is separate from the
client connection wizard. Open Settings > Provider > Open Wizard to test and
save a direct provider key or point the backend at an already-running CLIProxy
OAuth endpoint. These settings are deployment-wide and affect all users who
inherit the global provider. Installed desktop builds are client-only: they do
not start a backend, start CLIProxy, run OAuth login, or write backend config
files directly.

## You're Done!

Start chatting with NymeriaOS. Here are some things to try:

- "Remember that my name is [your name]"
- "Create a TODO to remind me to check email in 2 hours"
- "What can you help me with?"

---

## Troubleshooting

### "Invalid API key" / 401 from the desktop app

The legacy `NYMERIA_API_KEY` shared key was retired. Authentication now uses
per-user account tokens. Read `<data_dir>/BOOTSTRAP_TOKEN.txt` (written
automatically on the first API boot) for the bootstrap admin token. To create a
new user and first token:
`python3 run.py users add <email> --role user --id <slug>`. To issue another
token for an existing user without revoking old tokens:
`python3 run.py users issue-token <id-or-email> --label <device>`. Both flows
are documented in [accounts.md](../agent-systems/accounts.md).

### "No API key for LLM provider"

Make sure you've set the API key for your chosen provider in your environment file:
- `ANTHROPIC_API_KEY` for Anthropic
- `OPENAI_API_KEY` for OpenAI
- `OPENROUTER_API_KEY` for OpenRouter

### "Cannot connect to server"

1. Check the backend is running: `python3 run.py api`
2. Check the URL in the desktop app matches the backend
3. Check firewall isn't blocking the API port (8000 by default; `API_PORT`
   in your config if you chose another at setup)

### Desktop app shows blank screen

1. Open DevTools (Ctrl+Shift+I or Cmd+Option+I)
2. Check Console for errors
3. Try clearing localStorage and refreshing

---

## Next Steps

- Read the full documentation in `docs/`
- Customize Nymeria's personality in `nymeria/config/soul.md`
- Explore other entry points like `python3 run.py cli` (the old terminal client, retired in favor of [`nym`](#terminal-client)), `python3 run.py worker`, or `python3 run.py mcp`
- Run as foreground gateway: `python3 run.py service run`
- Install the slim backend as a background service (starts at boot/login, restarts on crash): `python3 run.py service install`; manage it with `python3 run.py service status|restart|uninstall` (or the `nymeria service ...` console script)
- Enable tab completion: `python3 run.py completion bash >> ~/.bashrc && source ~/.bashrc` (also supports `zsh` and `fish`)

## Getting Help

- GitHub Issues: Report bugs or request features
- Check logs in `data/logs/` for debugging
