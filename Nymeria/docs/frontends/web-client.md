# Web Client

The backend serves a full web client at its own origin: open
`http://localhost:8000` (or your deployment's URL) and you are in the same
app the desktop build ships. For the beta, this is the primary GUI: no
install, no signing, works on any machine with a browser, including phones.

## What it is

The web client is the desktop app's SvelteKit build (adapter-static with an
`index.html` SPA fallback), bundled into the Python package at
`nymeria/frontend/` and served by the API process in both deployment shapes:

- `/_app/*` and root assets (favicon, brand mark) are served statically.
- Browser routes fall back to `index.html` (the SPA router takes over);
  API-shaped misses still 404 rather than swallowing errors.
- Concrete API routes always win over frontend paths.
- Every response carries a Content-Security-Policy whose `script-src` has no
  `'unsafe-inline'`: the bundle's own inline scripts are admitted by sha256
  hash, computed from the `index.html` actually served and recomputed
  whenever that file changes on disk (so a bundle rebuilt under a running
  backend still loads; restart anyway, because a NEW root-level asset is
  only routed at startup), with CR and CRLF folded to LF first. The browser hashes the parsed script text, not
  the file bytes, so a bundle built from a CRLF checkout would otherwise have
  every inline script (theme and preference pre-boot included) silently
  blocked while the page still rendered.

Because it is the same build, features arrive in the web client and the
desktop app together. The differences are only where the desktop shell adds
OS integration (see below).

## First run

The happy path needs no token at all: a fresh interactive `nymeria init`
that starts the backend opens your browser already signed in via a one-time
`#token=` URL fragment (consumed once, scrubbed from the address bar,
exchanged for a long-lived personal token). See the "First-run browser
handoff" section in [agent-systems/accounts.md](../agent-systems/accounts.md).

On every other path (Docker, headless installs, a second device or
browser): open the backend URL. The client probes the serving origin's
`/health`, and because a page served by a Nymeria backend is standing in
front of a deployment that already exists, it opens on a token-only sign-in
(one field, Verify shows the account name and role, Sign in) instead of the
full setup hub. Paste an account token (the bootstrap token from
`<data_dir>/BOOTSTRAP_TOKEN.txt` on a first boot, or a token minted with
`run.py users`), and you are in. "Open full setup" on that screen reaches the
hub (backend URL field, provider, RAG and integration sections) for a fresh
install or for pointing the app at a different server. The Tauri desktop app
has no serving origin, so on a first open (or after a sign-out) it asks its
STORED backend URL instead: `GET /health` carries a coarse `configured`
flag (the deployment has been claimed and its provider is set), and a backend that
reports it opens the same sign-in view with that URL prefilled; a browser
build not served by a backend opens on the hub directly. Routing lives in
`src/lib/utils/firstRun.ts`.

## Starting a thread

Opening the app shows the new-chat page: the message box in the middle of the
window, under a question in the new thread's own voice ("What's my role?",
"How should I be configured?"). The questions change every few seconds, and
hold still while you type or point at them; click one and it begins your
message for you. One line under the box says what is going on across your
account: threads at work, and the next scheduled task.

Nothing exists yet at this point. The thread, and its row in the sidebar, comes
into being with your first message or with the first setting you save for it, so
you can pick its model, tools or instructions from the header before you say
anything, and leave without leaving an empty thread behind. A slash command that
only shows something (`/help`) starts no thread; one that changes this thread
(`/model <name> thread`) does.

Reloading the page keeps the thread you had open. Opening the app again, or a
second window, starts on the new-chat page; your threads are in the sidebar.
(The Outlook add-in reopens its last thread instead, since Outlook rebuilds the
pane with every email.)

## Sending while a turn is running

A follow-up appears in the queue while its receipt is pending. X withdraws that
specific request without stopping the active turn. An early X waits for the
receipt; if the request has already started its own turn, it appears as a normal
user message and streaming reply. Stop then controls that turn. A failed
withdrawal stays visible with a retry action. Closing the app or losing its
connection leaves accepted work running on the server.

Requests waiting at a tool-round boundary are sent together for one model
continuation. An expanded **Batched inputs** block shows every separate request,
its source and the exact input text, followed by the shared reply. This includes
autonomous inputs and system notices. Reloading the thread keeps the same
grouping. A single queued request uses **Queued input**.

## What is desktop-only

Everything else works from the browser, including admin settings, thread
config, tools and MCP management, workflows, hooks, dashboards, and (for
admins) CLIProxy subscription management, which is backend-first REST and
fully usable from the web client. Only the OS-integration conveniences are
desktop-shell-only and hide themselves in a browser:

- Local backend process management (start/stop/status of a shell-managed
  backend, the startup splash).
- The CLIProxy local-sidecar container start/stop buttons (the management
  panel itself works everywhere).
- OS keychain token storage, the system tray, and native auto-config.

If you prefer the installed desktop app (currently Windows), grab the
`.exe` attached to a release on the
[Releases page](https://github.com/ManningAskew7/NymeriaOS/releases). It is
the same UI as a thin client over the identical backend URL + token flow. The
installer is unsigned for the beta, so Windows SmartScreen shows a warning:
click "More info", then "Run anyway".

## Token storage caveat

In a browser, your account token is stored in the browser's localStorage
(keys prefixed `secfallback:`), not an OS keychain: localStorage is
readable by any script running on the page, so it is one notch weaker than
the desktop shell's keychain. For the beta's supported topologies
(localhost, a private tailnet, or an HTTPS tunnel you control) this is an
accepted tradeoff; do not expose the backend origin to hostile pages, and
prefer the desktop app if keychain-backed storage matters to you. Signing
out clears the stored token.

## Remote access

To reach the web client from other devices, put the backend behind one of
the supported remote-access paths (Tailscale Serve, a Cloudflare tunnel, or
your own reverse proxy with HTTPS, e.g. Caddy). The init wizard can guide
Tailscale and Cloudflare end to end. Details and tradeoffs:
[deployment/deployment-remote-access.md](../deployment/deployment-remote-access.md).
A phone browser against a tailnet or tunnel URL is the supported interim
mobile client for the beta.

## Rebuilding the UI from source

Package installs ship the built frontend; source installs can refresh it
after frontend changes:

```bash
./scripts/build_frontend.sh   # repo root; builds and bundles, then restart the backend
```

The script mirrors the release pipeline's exact build-and-bundle steps
(`npm install && npm run build` in `nymeria-desktop/`, then a copy into
`Nymeria/nymeria/frontend/`). This applies to the Docker source stack too:
the API serves the package copy `nymeria/frontend/` (bind-mounted with the
rest of the Python source) whenever it holds a build, and the
`nymeria-desktop/build` mount is only a fallback for when it does not. So
run the script on the host, then `docker compose restart api`; no image
rebuild is needed.
