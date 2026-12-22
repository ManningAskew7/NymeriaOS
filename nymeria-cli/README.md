# nym: the Nymeria terminal client, in Rust

`nym` is a second terminal client for Nymeria, written in Rust. It does what
`nymeria cli` (the Python client) does: chat with a thread, run slash
commands and their forms, send messages into a running turn, attach files,
and keep a status bar. It is one native binary that starts at once (the
release build answers `nym --version` in about a millisecond), prints into
your terminal's own scrollback (no full-screen mode, so selecting and
copying text works as in any shell), and talks to a running backend over
its HTTP API only.

**State: an experiment.** The Python client is still the one that ships.
`nym` runs beside it, shares its saved login, and is not published: there
is no release, package or installer yet, so you build it from source. Some
things the Python client does are still missing (see
[Known limits](#known-limits)), and a few are done differently on purpose
([What differs from the Python client](#what-differs-from-the-python-client)).

## Contents

- [Build and install](#build-and-install)
- [Start it](#start-it)
- [Connecting](#connecting)
- [Keys](#keys)
- [Commands](#commands)
- [Messages during a turn](#messages-during-a-turn)
- [Files](#files)
- [Leaving](#leaving)
- [The status bar](#the-status-bar)
- [What differs from the Python client](#what-differs-from-the-python-client)
- [Platforms](#platforms)
- [Known limits](#known-limits)

## Build and install

You need:

- **Rust through rustup.** The toolchain version is pinned in
  `rust-toolchain.toml`; rustup installs it the first time you build here.
- **A C compiler.** The TLS stack (`ring`) compiles some C and assembly:
  `cc` or `gcc` on Linux, the Xcode command line tools on macOS, the Visual
  Studio C++ build tools on Windows (on Windows on arm64, also `clang` on
  `PATH`).

From this directory (`nymeria-cli/`):

```bash
cargo install --path crates/nym-cli --locked
```

That builds a release binary and puts `nym` in `~/.cargo/bin`. `--locked`
builds exactly the dependency versions in `Cargo.lock`. To remove it:
`cargo uninstall nym-cli`.

### A static Linux binary

A binary linked against musl runs on any Linux of its architecture, with
nothing else installed. One way to build it, with zig as the C compiler
and linker:

```bash
rustup target add x86_64-unknown-linux-musl
python3 -m venv ~/.venvs/zigbuild
~/.venvs/zigbuild/bin/pip install ziglang cargo-zigbuild
PATH="$HOME/.venvs/zigbuild/bin:$PATH" \
  cargo zigbuild --release --locked -p nym-cli --target x86_64-unknown-linux-musl
```

The binary is `target/x86_64-unknown-linux-musl/release/nym`; copy it
anywhere on your `PATH`. Use `aarch64-unknown-linux-musl` for 64-bit Arm.

## Start it

| Command | What it does |
| --- | --- |
| `nym` | Opens a new thread. |
| `nym -c` | Continues the thread updated most recently. |
| `nym -r <id-or-title>` | Opens a thread by id, id prefix, title or part of a title (the backend's `/thread switch` rules). |
| `nym -m "text"` | Sends one message, prints the reply and exits. `-m -` reads the message from standard input. Add `-r` or `-c` to send it to an existing thread. |
| `nym -m "text" --format json` | The same, as one JSON object per line on standard output, ending with a `done` object. |
| `nym --export <id-or-title>` | Writes a thread to a file, prints where and exits. `-o PATH` (`--output`) names the file, and its extension the format (`.json`, `.md`, `.jsonl`); `--format` names the format itself. JSON and a name of its own in the current directory unless you say otherwise. `-o -` writes the export to standard output. Never writes over a file unless you add `--force`. |
| `nym list` | Prints the account's threads (the server's `/thread list`) and exits. |
| `nym --help`, `nym --version` | What they say. |

Display flags: `--color auto|always|never` (`NO_COLOR` and `FORCE_COLOR`
are honored), `--ascii` (ASCII glyphs only), `--no-animation` (no spinner;
`NYMERIA_CLI_ANIMATION=0` does the same).
`NYMERIA_CLI_SYNC_OUTPUT=0` stops the synchronized-output brackets around
each frame (`false`, `no` and `off` work for both variables, in any case).

The session names the window after the open thread (`Nymeria` until it
has a title) and puts the shell's title back on the way out. It leaves the
title alone on Windows and on terminals that print the sequence as text
(`TERM=linux`, `eterm`). With `TERM=dumb`, or `TERM` unset outside
Windows, the session cannot be drawn, so `nym` says so and exits 2;
`nym -m`, `nym --export` and `nym list` still work. Where only the variable
is missing, `TERM=xterm-256color nym` starts the session.

A one-shot `nym -m` exits 0 when the turn finished, 1 on an error, and 130
when you stop it with Ctrl+C (the backend is asked to stop the turn).
`nym --export` exits 0 when the export is written and 1 on an error. Flags
that do not go together exit 2, and a signal ends any of these with 128 plus
its number. When whatever reads standard output has gone (`| head`), the exit
status is 141, as a shell gives it; an export to a file is written all the
same. A launch that cannot connect with a setting you gave it explicitly
exits 1.

## Connecting

Each value is taken from the first place that has one:

| Value | Where it comes from, in order |
| --- | --- |
| Backend address | `--api-url`; `NYMERIA_API_URL`; the saved login; `http://localhost:<API_PORT>` (port 8000 when `API_PORT` is unset) |
| Token | `--api-key`; `NYMERIA_CLI_API_KEY`, `NYMERIA_SERVICE_TOKEN`, `NYMERIA_API_KEY` (in that order); the saved login |
| User | `--user-id` (admin tokens only, to act as another user); the saved login; `default` |

The environment variables are read from your shell first and then from the
install's env files: `.env`, `config.env` and `.env.docker` in the install
root (`--root`, else `NYMERIA_PROJECT_ROOT`, else `~/.nymeria`). Only those
five keys (`NYMERIA_API_URL`, `API_PORT` and the three token variables) are
read from the files. A variable set in your shell wins over the same one in
a file.

**The saved login** is `~/.nymeria/cli.json` (or the file
`NYMERIA_CLI_CONFIG` names), the same file the Python client uses: a login
saved by either client works in both. `nym` keeps the keys it does not know
and never changes the file's `version`. On Unix each save makes the file
readable only by you, and the `.nymeria` directory it is in too; a
directory of another name keeps the permissions you gave it.

**A flag or an environment variable is taken at its word.** If the backend
it names cannot be reached, or refuses the token, the launch ends with an
error. A saved login whose backend is not answering starts the session
disconnected and keeps trying; you can type meanwhile, and what you send
waits until the connection is there. `/help` works too: it shows the
commands as of the last connection.

**When a backend on this machine does not answer**, `nym` looks once for one
at your other local addresses (`API_PORT`, `NYMERIA_API_URL`, port 8000,
your saved logins) and names the first that answers, with the `/login` that
goes there. It asks each only whether it is up, and sends no token. A
launch that ends there (an address you gave for this run, or `nym -m`,
`nym list` and `nym --export`) names it under the error, with the
`--api-url` to pass, and says when that address needs a token of its own
(`--api-key`).

**Where a saved token goes.** `/login` and `/reconnect` send a saved token
only to the address it was saved for; for any other address `/login` asks
for one. A launch does send the saved token to the address `--api-url` or
`NYMERIA_API_URL` names, so pass that backend's own token with it.

**When the backend refuses the token** (401), it has expired or was
revoked: `/login` takes a new one. When it does not let the token act as
the user you named (403), the token is good, but only an admin's can act as
somebody else: `--user-id default` uses the token's own account.

The status bar's connection reads `disconnected` when nothing answers or
you are signed out, and `api error` when something answers at the address
with a failure.

**Local sign-in.** With no token anywhere and a backend on this machine (a
loopback address), `nym` signs itself in by running the Python install's
own command once:

```bash
nymeria cli-token --api-url <url> --cli-config <cli.json path> --user-id <user>
```

(with `--root <dir>` before `cli-token` when the launch named an install
root). That command mints a token in the install's account store, checks that the
backend accepts it, and prints it; `nym` saves it in `cli.json`. `nym` never
opens the account store itself. Set `NYMERIA_CLI_HELPER` to the `nymeria`
command to run when it is not the one on your `PATH`. After `/logout`,
local sign-in stays off until you sign in again with `/login`; the command
itself also honors `NYMERIA_CLI_LOCAL_LOGIN=0`.

**Inside the session:**

| Command | What it does |
| --- | --- |
| `/login [api-url] [--user-id <id>]` | Connects to a backend. It asks for the address and the token in steps under the composer (the token step is masked; at the saved login's own address on this machine the saved token is tried first), proves the token before anything changes, swaps a token that expires within seven days for a longer-lived one, and saves the login. If it fails, the session stays as it was. |
| `/logout` | Disconnects, removes the saved token from `cli.json` and says what it removed. |
| `/reconnect` | Proves the session's own token again. Only when there is none, or the backend refuses it, does it use the saved login (if that holds a different token), else local sign-in; the answer says which. A backend that does not answer is not a reason to try another token. |
| `/account switch <user-id>` | Acts as another user on the same backend (admin tokens only). |
| `/doctor api` | Checks the connection, times the health call, and says where the address and the token came from (a flag, a variable, an env file, the saved login). It never shows the token. |

A different backend or user opens a new thread.

## Keys

The composer is a small editor with the usual shell keys. Type `help` (the
bare word) for a one-paragraph summary inside the client.

**Sending and new lines**

| Key | What it does |
| --- | --- |
| Enter | Sends the message. With a single unescaped `\` before the caret, inserts a line break instead. |
| Ctrl+J, Alt+Enter, Shift+Enter, Ctrl+Enter | Inserts a line break. Shift+Enter and Ctrl+Enter only where the terminal reports them (terminals with the kitty keyboard protocol). |
| Ctrl+X Ctrl+E | Opens the draft in your editor (`$VISUAL`, else `$EDITOR`, else the first your `PATH` has of `editor`, `nano`, `pico`, `vi` and `emacs`; Notepad on Windows). What comes back to the draft meanwhile goes below the editor's text. |

**Moving and editing**

| Key | What it does |
| --- | --- |
| Left, Right, Ctrl+B, Ctrl+F | One character. |
| Ctrl+Left, Ctrl+Right, Alt+B, Alt+F | One word. |
| Home, End, Ctrl+A, Ctrl+E | Start and end of the line. |
| Ctrl+Home, Ctrl+End | Start and end of the draft. |
| Up, Down, Ctrl+P, Ctrl+N | One row as wrapped on screen; from the first or last row, older or newer history. |
| Page Up, Page Down | Older or newer history, from any row. |
| Alt+<, Alt+> | The oldest history entry; back to your draft. |
| Backspace, Delete | Delete one character (a whole emoji or accented letter). |
| Ctrl+D | On an empty draft, leaves; otherwise deletes forward. |
| Ctrl+K, Ctrl+U | Delete to the end or the start of the line. |
| Ctrl+W | Delete the word before the caret (up to white space). |
| Alt+Backspace, Ctrl+Backspace | Delete the word before the caret. Ctrl+Backspace only where the terminal tells it apart (many send it as a plain Backspace). |
| Alt+D, Ctrl+Delete | Delete the word after the caret. |
| Ctrl+Y, Alt+Y | Paste what was deleted last; then cycle through older deletions. |
| Ctrl+T | Swap the characters on either side of the caret (at the end of a line, the last two). |
| Alt+U, Alt+L, Alt+C | Upper case, lower case or capitalize from the caret to the end of the word. |
| Ctrl+Z, Ctrl+_, Ctrl+X Ctrl+U | Undo. |
| Alt+Z, Ctrl+Shift+Z | Redo. Ctrl+Shift+Z only where the terminal tells it apart from Ctrl+Z. |
| Ctrl+L | Clears the screen and prints the transcript again. |

**History.** Up and Down, or Page Up and Page Down, walk earlier messages
(a draft you started is kept while you walk). Ctrl+R searches history
backwards; type to narrow it, Ctrl+R and Ctrl+S step to older and newer
matches, Enter keeps the match without sending it, Escape puts your draft
back. When the caret is at the end of a draft that starts an earlier
message, the rest of that message is shown after the caret; Right, End,
Ctrl+F or Ctrl+E takes it. History is kept in `nym_history` beside
`cli.json` (the last 1,000 messages; on Unix the file is readable only by
you); lines that may carry a secret and anything typed into a form are
never written. A message the model's provider refuses comes back to an
empty composer for you to change; with a draft there already, a notice says
so and Up finds the message (one that may carry a secret goes below the
draft instead).

**Stopping and clearing**

| Key | What it does |
| --- | --- |
| Escape | Stops the running turn. Closes a list or form that is open. |
| Ctrl+C | Stops the running turn; with no turn, clears the draft (Ctrl+Z brings it back). It never leaves the client. |
| Ctrl+G | Cancels a form or a search. |

Escape acts after about 50 ms, so the first byte of an arrow key that
arrived in pieces over a slow link is not taken for an Escape. Escape and
then another key at once counts as Alt with that key.

**Pastes.** A paste goes in as one edit and never sends, whatever line
breaks it holds. One of more than 1,000 characters or 10 lines shows as
`[pasted text #1: 1,234 chars, 42 lines]`: the arrow keys, Backspace,
Delete, the word keys and undo take it as one piece, you can type before
and after it, and it is sent, queued, opened in the editor and kept in
history in full (a message over 256 KB is sent but not kept in the
history file). Text that comes back (from the editor, a stopped turn,
history) is plain text again. Where the terminal sends a paste as typed
keys (the Windows console, the Linux console), keys that arrive faster than
anyone types are taken as one paste, which adds about 8 ms to every key;
`NYM_PASTE_BURST=on` does the same on another terminal without bracketed
paste, and `off` stops it. `/doctor terminal` says which applies. Such a
paste answers no form, and a key you press after it (Ctrl+C, Escape, an
arrow) still acts.

**Lists under the composer.** Typing `/` opens the list of commands that
match: Up and Down move, Tab writes the selected one in, Enter runs it,
Escape closes the list. While you type what a command takes, its own line
stays there: how it is used and what it does. Tab on an `@path` completes
the file name; several matches open a menu (Tab and Down next, Shift+Tab
and Up previous, Enter takes it).

The function keys do nothing. To scroll, use your terminal.

## Commands

A line that starts with `/` is a command. Almost every command is the
server's: `nym` sends the line to the backend exactly as you typed it, and
the server decides what it means, so a command added to the backend works
here without a new client. The list under the composer comes from the
server's catalog, which `nym` keeps on disk per backend and user so it is
there before the backend answers.

Commands that run inside a turn (`/compact` and the like) are sent as chat
messages. `/stop`, however you spell it, stops the running turn here.
Commands run one at a time, in the order you typed them; the status bar
names the one that is out. Escape cannot stop a command: the server
finishes it.

**Forms.** Some commands answer with a question: a list to choose from,
fields to fill in, sometimes on tabs. It appears under the composer. Up and
Down choose, Space ticks an item in a list that takes several, Tab or Left
and Right at the ends of the text move between tabs, Enter answers, Escape
cancels. A secret field is masked, and nothing typed into a form goes into
history.

**The client's own commands.** These touch your terminal, your files or
the session itself, so `nym` runs them; `/help` lists them with the
server's, and `/help <command>` shows each one's card.

| Command | What it does |
| --- | --- |
| `/help [command \| all [category]]` | The server's help, with these commands added. |
| `/cls`, `clear` | Clears the screen and scrollback and starts the view fresh. |
| `/redraw` | Prints the transcript again. |
| `/exit`, `/quit`, `/q` | Leaves (see [Leaving](#leaving)). The bare words `exit`, `quit` and `q` work too. |
| `/verbose [on\|off\|status]` | Keep the model's thinking in the transcript, or not. |
| `/details [tool\|thinking\|artifact\|error\|diagnostic] [id-or-index] [--full]` | Shows what the transcript keeps folded: tool arguments and results, thinking, artifacts, errors. |
| `/transcript` | Opens the whole transcript in a pager (`$PAGER`, else `less`). |
| `/copy [N\|code]` | Copies the last reply (or the Nth from the end, or the code blocks of the last one) to the clipboard. |
| `/export [json\|md\|jsonl] [--output PATH] [--sanitize] [--force]` | Writes this thread to a file, named `nymeria-export-...` in the current directory unless `--output` says where. Never writes over a file unless you add `--force`, nor over a pipe or a device at all. |
| `/import <file>` | Imports an exported thread as a new thread. |
| `/artifacts open <index-or-path>` | Shows where an artifact is and what it holds. |
| `/artifacts download <index-or-path> [--output PATH] [--force]` | Saves a workspace artifact to this machine. |
| `/retry [new prompt]` | Sends your last message again (with its files) for a new reply, or a new prompt in its place. |
| `/undo [--yes]` | Removes the last exchange from the thread, after asking. |
| `/theme`, `/toolicon`, `/statusbar` | Colors, the tool-row icon and the status bars (see below). Saved in `cli.json`, shared with the Python client. |
| `/login`, `/logout`, `/reconnect`, `/account switch` | See [Connecting](#connecting). |
| `/doctor terminal`, `/doctor api` | What this terminal supports; the connection. |

**Clipboard.** `/copy` writes through the terminal (OSC 52), so it also
reaches your own machine's clipboard over SSH and through tmux (tmux needs
`set-clipboard on`, or `allow-passthrough on` with an outer terminal that
takes clipboard writes). Where the terminal is known to refuse them (GNU
screen), `/copy` says so; `NYM_CLIPBOARD=osc52` sends them
anyway. A reply over 75,000 bytes is not copied that way. On your own
machine (not over SSH), where the terminal is not known to take them,
`/copy` first gives the text to a clipboard program found on your PATH:
`wl-copy` (Wayland), `xclip` or `xsel` (X), `pbcopy` (macOS), `clip.exe`
(Windows), with no size limit, and the answer names it; without one it
falls back to the terminal. `NYM_CLIPBOARD=native` uses the program first
whatever the terminal takes, and `NYM_CLIPBOARD=terminal` never uses one.
Over SSH a program is never used: it would fill the remote machine's
clipboard. Nor inside GNU screen, which may be attached from another
machine, unless `NYM_CLIPBOARD=native` says so. The program gets only the
environment it needs (the display, the locale, the home), never a token.

**Prompts from the server.** A tool call held for your approval, or a
question about swapping to a fallback model, opens as a small form under
the composer, with the tool's full arguments printed above it: arrows
choose, Enter decides, Escape leaves it for later (`/hooks approvals` lists
what waits). Enter is ignored for the first moment after the form opens and
after anything else is typed into it, so a line you were typing cannot
answer it; it never opens while the editor or the pager has the terminal.
Only your own account's prompts are shown. A prompt that was already
waiting when you open a thread is found then. One for another thread shows
as a notice naming that thread.

**Turns you did not start.** A scheduled task, a trigger, or a message you
sent from another device on the open thread is drawn live as it runs, once.
Typing during it sends your message into it, and Escape, Ctrl+C or `/stop`
stops it. Opening a thread while a turn runs on it shows the history, then
that turn.

## Messages during a turn

You can keep typing while a reply streams.

- A plain message you send during a turn goes to the backend at once: the
  running turn reads it at its next step, or it runs as a turn of its own
  if the turn has already finished. It shows in a small queued panel above
  the composer until the turn has read it.
- A message with an attached file, or that starts with `/` or `@`, waits in
  this client and runs as its own turn when nothing is ahead of it. So
  does anything typed behind it.
- Down at the end of the draft takes queued messages back into the
  composer.
- When you stop the turn (Escape, Ctrl+C or `/stop`), or it ends in an
  error, the messages still waiting come back to the composer; none is sent
  behind your back.

## Files

Put `@` before a path to attach that file to a message:
`summarize @notes.md`. Quote a path with spaces: `@"meeting notes.pdf"`. A
message that is only `@path` sends the file alone. Tab completes the path.

| Kind | Types | Largest |
| --- | --- | --- |
| Images | `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp` | 10 MiB |
| Documents | `.pdf`, `.txt`, `.md`, `.markdown`, `.csv`, `.docx`, `.xlsx` | 20 MiB |

The type comes from the file name. Files are checked when you press Enter
and read when the message is sent; a problem names the path as you typed
it. An `@word` that names no file and does not look like a path (`@bob`,
`@pytest.fixture`) is sent as text.

## Leaving

Ctrl+D on an empty draft, `/exit`, or the bare words `exit`, `quit` or `q`
leave. With no turn running, the client leaves at once.

**While a turn runs**, it asks under the composer: leave the turn running
(its reply will be in the thread), stop it and leave, or stay. Two more
choices keep your answer for next time ("Always leave it running", "Always
stop it and leave"); they are saved in `cli.json` under
`nym_leave_during_turn`, and removing that key brings the question back.
Asking to leave again while the question is open leaves at once. A signal
(closing the terminal, `kill`) never asks.

The reply so far stays in scrollback. The lines printed on the way out say
what is still running on the server, what is still queued there, and what
was not sent (Up recalls it next time). Every way out puts your terminal
back as it was; a signal exits with 128 plus its number.

## The status bar

A bar above the composer shows, most important first: what the client is
doing (`Ready`, or the phase and time of the running turn), a notice (for a
few seconds; an error of the running turn is one too), how full the context
is, queued messages, the thread, the model, the reasoning level, token
counts, speed, the connection and the working directory. What does not fit
is dropped from the end. After each turn a summary line shows its time and
speed.

`/statusbar` changes which segments each bar shows:

```text
/statusbar show
/statusbar set top activity thread model context_percent
/statusbar set under cwd connection
/statusbar set turn turn_time cost
/statusbar reset [top|under|turn]
```

`top` is the bar above the composer, `under` an optional bar below it,
`turn` the end-of-turn line. The segments are `activity`, `notice`,
`context_percent`, `queued`, `thread`, `model`, `reasoning`,
`context_tokens`, `tps`, `connection`, `cwd`, and the extras `turn_time`,
`cost`, `context_window`, `context_bar`, `brand` (`context` stands for all
four context figures).

**Script segments.** `script:<command>` runs your own command for a
segment, for example `/statusbar set under script:~/bin/git-branch.sh`.
The command runs through `/bin/sh -c` (`cmd /C` on Windows, one line only)
when the layout changes and then every 5 seconds, with a 4 second limit. It
reads a JSON snapshot of the session on standard input (model, working
directory, thread, connection, whether a turn is running, context figures,
token totals) and the first line it prints is the segment, cleaned of
control characters and cut to 200 characters. A command that fails or
prints nothing keeps its last line. In the end-of-turn line (`turn`) the
segment is what the command showed when the turn ended. Script segments
are only set from this machine: an agent changing the layout remotely
cannot add one.

## What differs from the Python client

Every difference kept on purpose has a short file in `parity/deviations/`,
listed in [`parity/README.md`](parity/README.md). The ones you will notice
first:

1. **Leaving during a turn asks** what to do with the turn (D16); the
   Python client leaves at once.
2. **Escape stops a turn after about 50 ms**, not about a second (D15).
3. **Ctrl+D leaves only on an empty draft**; otherwise it deletes forward
   (D33).
4. **Up and Down move through the wrapped rows on screen** before they
   reach history (D35).
5. **History is the client's own** (`nym_history`): Up does not recall what
   you typed in the Python client, and the reverse (D21). Ctrl+R is a real
   search, and Tab on `@path` opens a menu (D28).
6. **`/redraw` and Ctrl+L clear the scrollback and reprint the
   transcript** (its newest 3,000 rows) where the terminal allows it;
   `clear` also clears it and starts again from the welcome panel (D73). A
   compaction keeps the transcript on screen and adds a notice (D14).
7. **`/copy` goes through the terminal (OSC 52)**, so it works over SSH;
   on your own machine, where the terminal does not take it, it uses
   `wl-copy`, `xclip`, `xsel`, `pbcopy` or `clip.exe` (D27).
8. **`/help` shows the server's cards** with this client's commands added
   (D04), and server commands are sent exactly as typed (D01).
9. **`/export` and `/artifacts download` never write over a file** unless
   you add `--force` (D103, D104); `/transcript` is new (D100).
10. **Only the HTTP API:** there is no in-process mode, so `--fat`,
    `--thin`, `-t` and a thread named without `-r` are usage errors, and
    `list` is a subcommand (D19, D65).
11. **Local sign-in runs `nymeria cli-token`** instead of opening the
    account store (D20).
12. **`@file` rules:** a quoted path is one file, a message of one path is
    the file alone, and an `@word` that names nothing is text (D120, D123,
    D129).
13. **A large paste is one element** of the draft, sent in full (D29), and
    a paste the terminal types out as keys is still one paste (D139).

## Platforms

| Platform | State |
| --- | --- |
| Linux, x86_64 | Built and tested: the full test suite (including the emulator and pseudo-terminal tests against the real binary) runs here, and it is used day to day. The static musl build was run here too. |
| Linux, arm64 | The static musl build links. Never run. |
| macOS (Intel and Apple silicon) | Never built and never run. Every crate compiles for it, but linking needs Apple's SDK, so it cannot be built on Linux. A manual GitHub workflow (`nym-build.yml`) builds it and runs the whole test suite on macOS runners; that workflow has not been run yet. |
| Windows (x86_64 and arm64) | Never run. The Windows code is type-checked, and an x86_64 build links (with the GNU target). The console items (24-bit color, Ctrl+C, Ctrl+Break and closing the window, the modes, paste bursts, `clip.exe`) are written blind (D140). The same workflow builds the MSVC binaries and runs the library crates' tests there (the client's own tests are written for Unix); it has not been run yet. |

## Known limits

- **Windows input.** The input library reads Windows console records,
  which carry no paste events: a paste arrives as typed keys and is told
  apart by its speed (D139). Not observed (it has never run on Windows);
  read from the code.
- **Pastes typed out as keys** (Windows, the Linux console): one of fewer
  than three different keys is typed, so a short one ending in a line
  break sends, and so does a paste of nothing but blank lines (each is an
  Enter). Keys are timed when the client reads them: typing that queued up
  while it was busy, or that a slow link delivered in one lump, can count
  as a paste, and its Enter then adds a line instead of sending.
- **Clipboard on Linux** reaches a clipboard program only with a display
  named (`WAYLAND_DISPLAY` or `DISPLAY`); over SSH only the terminal's
  route (OSC 52) is used.
- **The window title** is never set on Windows.
- **The kitty keyboard flags** survive if the client is killed with
  SIGKILL; run `reset` in the shell afterwards.
- **A terminal closed at the very moment a key arrives** can, rarely (about
  one time in a thousand of those), leave `nym` running with nothing to
  read, and then only `kill -9` ends it. The cause is in the input library,
  which reads a closed terminal without end.
- **Local sign-in needs the Python install's `nymeria` command.** With only
  `nym` on a machine, pass `--api-key` or use `/login`.
