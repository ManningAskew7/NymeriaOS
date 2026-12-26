# nym: the Nymeria terminal client, in Rust

`nym` is a terminal chat for Nymeria: one native binary that talks to a
running backend over HTTP and prints into your terminal's own scrollback, so
scrolling, selecting and copying work as in any shell. It replaces
`nymeria cli` (the Python client), which is retired and no longer
maintained. It has the version number of the NymeriaOS release it came with.

## Quick start

Linux and macOS:

```bash
curl -fsSL https://nymeriaos.com/install.sh | sh -s -- --nym
```

Windows, in PowerShell:

```powershell
& ([scriptblock]::Create((irm https://nymeriaos.com/install.ps1))) -Nym
```

That puts the build for your machine in `~/.local/bin`; the same command
updates it ([Installing](#installing)). Then:

```bash
nym        # a new thread
nym -c     # the last one
```

With a backend installed on this machine, `nym` signs itself in. For another
one, start `nym` and type `/login https://your.backend`; it asks for a token
(`nymeria users issue-token default` makes one on the backend's machine).

| Key | What it does |
| --- | --- |
| Enter / Ctrl+J | Send / new line |
| `/` | The commands, as you type |
| `@path` | Attach a file, after your text |
| Esc | Stop the reply, or close a list |
| Ctrl+D | Leave (on an empty line) |
| `help` | The keys |

`/thread switch` changes thread. **`/model <id> thread` changes this thread's
model; without `thread` it changes the default for every thread**
([The model](#the-model)).

## What does not work yet

- **macOS:** new. Built for every release; nobody has used it there yet.
- **Windows:** new. The basics work in a console; the window closing,
  `/copy`, the editor and the pager have not been tried.
- **Windows and Linux on arm64:** new. Built for every release; nobody has used
  them there yet.
- **`/model set <id>`** changes the default for every thread. In the Python
  client it changes only the open thread. How it should work here is not
  decided yet.

[Platforms](#platforms) has the details. Everything else the Python client
does is here, or left out on purpose ([`parity/`](parity/README.md) lists
it all). One limit to know on Linux: **signing itself in needs the Python
install's `nymeria` command.** With only `nym` on the machine, use `/login`.

## Keys

The composer, where you type, is a small editor with the usual shell keys.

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

**Stopping and clearing**

| Key | What it does |
| --- | --- |
| Esc | Stops the running turn. Closes a list or form that is open. |
| Ctrl+C | Stops the running turn; with no turn, clears the draft (Ctrl+Z brings it back). It never leaves `nym`. |
| Ctrl+G | Closes a form or a search. |

Esc acts after about 50 ms, so the first byte of an arrow key that arrived in
pieces over a slow link is not taken for an Esc. Esc and then another key at
once counts as Alt with that key.

The function keys do nothing. To scroll, use your terminal.

**History.** Up and Down, or Page Up and Page Down, walk earlier messages (a
draft you started is kept while you walk). Ctrl+R searches history
backwards; type to narrow it, Ctrl+R and Ctrl+S step to older and newer
matches, Enter keeps the match without sending it, Esc puts your draft back.
When the caret is at the end of a draft that starts an earlier message, the
rest of that message is shown after the caret; Right, End, Ctrl+F or Ctrl+E
takes it. The last 1,000 messages are kept in `nym_history`, a file beside
the saved login that on Unix only you can read. Lines that may carry a
secret, and anything typed into a form, are never written.

A message the model's provider refuses is back in the composer for you to
change; with a draft there already, a notice says so and Up finds the message
(one that may carry a secret goes below the draft instead).

**Pastes.** A paste goes in as one edit and never sends, whatever line breaks
it holds. One of more than 1,000 characters or 10 lines shows as
`[pasted text #1: 1,234 chars, 42 lines]`: the keys take it as one piece, you
can type before and after it, and it is sent and kept in full (over 256 KB it
is sent but not kept in history). What comes back from the editor, a stopped
turn or history is plain text again. A terminal that types a paste out as
keys is a case of its own ([Terminals](#terminals)).

**Completing a path.** Tab on an `@path` completes the file name; several
matches open a menu (Tab and Down next, Shift+Tab and Up previous, Enter
takes it).

## Commands

A line that starts with `/` is a command. Typing `/` opens the list of those
that match: Up and Down move, Tab writes the selected one in, Esc closes the
list. Its last row names these keys and what Enter does on the selected
command, and the word beside each command says the same:

| Tag | What Enter does |
| --- | --- |
| `form` | Sends the command; a list to choose from or a form opens. |
| `args` | Writes the command in for you to finish. Enter again sends it as it is. |
| `runs` | Runs the command at once. |
| `shows` | Prints something. Nothing changes. |
| `asks` | Asks you first. |

Until `nym` has the backend's list (on the very first start), the start of a
command is sent as you typed it, and the last row says `Enter send as typed`.

While you type what a command takes, its own line stays there: how it is used
and what it does.

### The backend's commands

`nym` sends these to the backend exactly as you typed them, so a command
added there works here without a new `nym`. `/help` lists them all. The ones
you will use most:

| Command | What it does |
| --- | --- |
| `/thread switch [id-or-title]`, `/resume` | Opens another thread; alone, a list to pick from. |
| `/thread create [title]`, `/new` | Starts a new thread and opens it. |
| `/thread list` | Lists your threads. |
| `/thread rename <title>`, `/rename` | Renames this thread. |
| `/model`, `/think` | The model and how much it thinks (below). |
| `/compact [focus]` | Summarizes the thread so far to make room in the context. |
| `/clear` | Clears the thread's history, after asking. (`clear` without the slash only clears the screen.) |
| `/status`, `/context`, `/usage` | This thread's model and state; what fills the context; tokens and cost. |

Commands run one at a time, in the order you typed them, also while a reply
streams; the status bar names the one that is out. Esc cannot stop a command:
the backend finishes it.

### The model

| You type | What changes |
| --- | --- |
| `/model` | Opens a list. What you pick is this thread's model. |
| `/model <id> thread` | This thread's model. |
| `/model <id>` | **The default for every thread** that has no model of its own. Only an admin may; anyone else is refused and told to add `thread`. |
| `/model set <id>` | The same as `/model <id>`, **so the default too**. In the Python client this is the command that changes only the open thread. |

`/model show` says what this thread uses, `/model list` what there is.
`/think <level>` (`off`, `on`, `low` to `max`) is the other way round: it
changes this thread, and `/think <level> global` the default.

### Forms and prompts

**Forms.** Some commands answer with a question: a list to choose from,
fields to fill in, sometimes on tabs. It appears under the composer. Up and
Down choose, Space ticks an item in a list that takes several, Tab or Left
and Right at the ends of the text move between tabs, Enter answers, Esc
closes it and sends nothing. A secret field is masked.

**Prompts.** A tool call held for your approval, or a question about swapping
to a fallback model, opens as a small form with the tool's full arguments
printed above it: arrows choose, Enter decides, Esc leaves it for later
(`/hooks approvals` lists what waits). Enter is ignored for the first moment
after the form opens and after anything else is typed into it, so a line you
were typing cannot answer it. Only your own account's prompts are shown. One
for another thread shows as a notice: the command to answer it with, and the
start of that thread's id. Several at once are counted in one notice.

### The commands of nym itself

These touch your terminal, your files or the connection, so `nym` runs them.
`/help <command>` shows each one's card.

| Command | What it does |
| --- | --- |
| `/help [command \| all [category]]` | The backend's help, with these commands added. |
| `/exit`, `/quit`, `/q` | Leaves ([Leaving](#leaving)). The bare words `exit`, `quit` and `q` work too. |
| `/cls`, `clear` | Clears the screen (and the scrollback, where the terminal allows it) and starts the view fresh. The thread keeps its history. |
| `/redraw` | Clears the same way and prints the transcript again (its newest 3,000 rows). So does Ctrl+L. |
| `/verbose [on\|off\|status]` | Shows the model's thinking in full, or as a preview line. |
| `/details [tool\|thinking\|artifact\|error\|diagnostic] [id-or-index] [--full]` | Shows what the transcript keeps folded: tool arguments and results, thinking, artifacts, errors. |
| `/transcript` | Opens the whole transcript in a pager (`$PAGER`, else `less`). |
| `/copy [N\|code]` | Copies the last reply (or the Nth from the end, or the code blocks of the last one) to the clipboard. |
| `/export [json\|md\|jsonl] [--output PATH] [--sanitize] [--force]` | Writes this thread to a file, named `nymeria-export-...` in the current directory unless `--output` says where. Never writes over a file unless you add `--force`, nor over a pipe or a device at all. |
| `/import <file>` | Starts a new thread with the title of an exported one. The messages are not copied. |
| `/artifacts open <index-or-path>` | Shows where an artifact is and what it holds. |
| `/artifacts download <index-or-path> [--output PATH] [--force]` | Saves a workspace artifact to this machine. |
| `/retry [new prompt]` | Sends your last message again (with its files) for a new reply, or a new prompt in its place. |
| `/undo [--yes]` | Removes the last exchange from the thread, after asking. |
| `/theme set <slot> <#RRGGBB>`, `/theme reset [slot]` | Changes a color; `/theme show` lists the slots. |
| `/toolicon <glyph>`, `/toolicon reset` | Changes the mark in front of a tool call. |
| `/statusbar` | Changes the status bar ([The status bar](#the-status-bar)). |
| `/login`, `/logout`, `/reconnect`, `/account switch` | The connection ([Connecting](#connecting)). |
| `/doctor terminal`, `/doctor api` | What this terminal supports; the state of the connection. |

`/copy` also works over SSH and in tmux, where it reaches the clipboard of
the machine you sit at. If a copy does not arrive, `/doctor terminal` says
which way it went, and [Terminals](#terminals) how to change it.

## Messages during a turn

You can keep typing while a reply streams.

- A plain message you send during a turn goes to the backend at once: the
  running turn reads it at its next step, or it runs as a turn of its own if
  the turn has already finished. It shows in a small panel under the composer
  until the turn has read it.
- A message with an attached file, one that starts with `@`, and a command
  that is a turn of its own (`/compact` and the like) wait in `nym` and run
  when nothing is ahead of them. So does anything typed behind them. Other
  commands run at once, beside the turn.
- Down at the end of the draft takes queued messages back into the composer.
- When you stop the turn (Esc, Ctrl+C or `/stop`), or it ends in an error,
  the messages still waiting are back in the composer; none is sent behind
  your back.

**Turns you did not start.** A scheduled task, a trigger, or a message you
sent from another device on the open thread is drawn live as it runs. Typing
during it sends your message into it, and Esc, Ctrl+C or `/stop` stops it.

## Files

Put `@` before a path to attach that file to a message:
`summarize @notes.md`. Quote a path with spaces: `@"meeting notes.pdf"`. A
message that is only `@path` sends the file alone. Tab completes the path.

Put the text first: a message that starts with `@notes.md` and goes on is
read as one for a thread of that name, and the file is not attached (`nym`
says so).

| Kind | Types | Largest |
| --- | --- | --- |
| Images | `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp` | 10 MB |
| Documents | `.pdf`, `.txt`, `.md`, `.markdown`, `.csv`, `.docx`, `.xlsx` | 20 MB |

The type comes from the file name. Files are checked when you press Enter and
read when the message is sent; a problem names the path as you typed it. An
`@word` that names no file and does not look like a path (`@bob`,
`@pytest.fixture`) is sent as text.

## Leaving

Ctrl+D on an empty draft, `/exit`, or the bare words `exit`, `quit` or `q`
leave. With no turn running, `nym` leaves at once.

**While a turn runs**, it asks under the composer: leave the turn running
(its reply will be in the thread), stop it and leave, or stay. Two more
choices keep your answer for next time ("Always leave it running", "Always
stop it and leave"); they are saved in `cli.json` under
`nym_leave_during_turn`, and removing that key brings the question back.
Asking to leave again while the question is open leaves at once. A turn you
did not start is left running without a question. A signal (closing the
terminal, `kill`) never asks.

The reply so far stays in scrollback. The lines printed on the way out say
what is still running on the backend, what is still queued there, and what was
not sent (Up recalls it next time). Every way out puts your terminal back as
it was, except `kill -9`: run `reset` in the shell after that. A signal ends
`nym` with status 128 plus its number, after about five seconds if `nym`
itself is stuck.

## The status bar

A bar above the composer shows, most important first: what `nym` is doing
(`Ready`, or the phase and time of the running turn), a notice (for a few
seconds, and in the transcript too when it is too long for the bar; an error
of the running turn is one too), the model and its reasoning effort, how full
the context is, queued messages, your other active threads, and the
connection. What does not fit is dropped from the end. After each turn a
summary line shows its time and speed.

```text
Ready | claude-opus-5-6/medium | 35k/200k/1M [██░░░░░░░░] | Active threads 3 | api 62ms
```

The context reads as you set compaction. The last figure is always the
model's window, and the bar fills toward the point where compaction starts:

| Compaction | Reads |
| --- | --- |
| At a token count | `35k/200k/1M`: in use, the trigger, the window |
| At a percentage | `18%/80%/1M`: in use, the trigger, the window |
| Sliding window | `12/50 turns/1M`: turns held, turns kept, the window |
| Off | `35k/1M`: in use, the window |

It turns to a warning color at 80% of the window and an error color at 95%.

`Active threads` counts your other threads that are working now or ran a turn
in the last 60 minutes (the server's `ACTIVE_THREADS_WINDOW_MINUTES`). The
thread you are in is not counted.

The model and effort are the ones your next message gets. The bar is read
again after each command, at the end of each turn, when a lost connection is
back and once a minute, so a change made in another app shows within a minute.

The connection reads `disconnected` when nothing answers or you are signed
out, and `api error` when something answers at the address with a failure.

`/statusbar` changes which segments each bar shows. The choice is saved, and
the Python client uses it too.

```text
/statusbar show
/statusbar set top activity notice thread model_effort context_usage
/statusbar set under cwd connection
/statusbar set turn turn_time cost
/statusbar reset [top|under|turn]
```

`top` is the bar above the composer, `under` an optional bar below it, `turn`
the line after each turn (`off` in place of the segments hides either of
these two). The default segments are `activity`, `notice`, `model_effort`,
`context_usage`, `queued`, `active_threads` and `connection`. The extras are
`thread`, `model`, `reasoning`, `context_percent`, `context_tokens`, `tps`,
`cwd`, `turn_time`, `cost`, `context_window`, `context_bar` and `brand`
(`context` stands for the four single context figures).

`text:<words>` shows words of your own, and `script:<command>` the first line
a command prints, run again every 5 seconds, for example
`/statusbar set under script:~/bin/git-branch.sh`. One with spaces goes in
quotes: `"text:my laptop"`. [Script segments](#script-segments) has the rules.

## Connecting

Each value is taken from the first place that has one:

| Value | Where it comes from, in order |
| --- | --- |
| Address | `--api-url`; `NYMERIA_API_URL`; the saved login; `http://localhost:<API_PORT>` (port 8000 when `API_PORT` is unset) |
| Token | `--api-key`; `NYMERIA_CLI_API_KEY`, `NYMERIA_SERVICE_TOKEN`, `NYMERIA_API_KEY` (in that order); the saved login |
| User | `--user-id` (admin tokens only, to act as another user); the saved login; `default` |

The variables are read from your shell first, then from the install's `.env`,
`config.env` and `.env.docker` (the later file wins). The install is
`--root`, else `NYMERIA_PROJECT_ROOT`, else `~/.nymeria`. Nothing but those
five variables is read from the files.

**The saved login** is `~/.nymeria/cli.json` (or the file
`NYMERIA_CLI_CONFIG` names), shared with the Python client: a login saved by
either works in both. On Unix only you can read it.

**In a session:**

| Command | What it does |
| --- | --- |
| `/login [address] [--user-id <id>]` | Connects to a backend. It asks for the address and the token (masked; for the saved address on this machine it tries the saved token first), proves the token before anything changes, and saves the login. A token that expires within seven days is swapped for a longer-lived one. If it fails, the session stays as it was. |
| `/logout` | Disconnects and removes the saved login, address and all. |
| `/reconnect` | Tries the session's own token again. Only when there is none, or the backend refuses it, does it use the saved login, else sign itself in as below; the answer says which. |
| `/account switch <user-id>` | Acts as another user on the same backend (admin tokens only). |
| `/doctor api` | Checks the connection and says where the address and the token came from. It never shows the token. |

A different backend or user opens a new thread.

**`nym` signs itself in** when there is no token anywhere and the address is
on this machine. It runs the Python install's `nymeria cli-token`, which makes
a token, and saves that as the login. It does the same once when the backend
of the saved login refuses the saved token. `NYMERIA_CLI_HELPER` names the
command when `nymeria` on your `PATH` is not the one. After `/logout` it does
not sign itself in again until you use `/login`;
`NYMERIA_CLI_LOCAL_LOGIN=0` turns it off too.

**When the backend does not answer**, it depends on what named it. A saved
login starts the session disconnected and keeps trying; you can type
meanwhile, and what you send waits. An address or a token from a flag or a
variable is taken at its word: the launch ends with an error. If the address
is on this machine, `nym` also looks once at your other local addresses
(`API_PORT`, `NYMERIA_API_URL`, port 8000, your saved logins) and names the
first that answers. It asks them only whether they are up, and sends no token.

**When the backend refuses the token** (401), it has expired or was revoked:
`/login` takes a new one. When it does not let the token act as the user you
named (403), the token is good, but only an admin's can act as somebody else:
`--user-id default` uses the token's own account.

**Where a saved token goes.** `/login` and `/reconnect` send a saved token
only to the address it was saved for. A launch does send it to the address
`--api-url` or `NYMERIA_API_URL` names, so pass that backend's own token with
it. When that address is the saved one spelled another way (`localhost` for
`127.0.0.1`), `nym` connects to it as it was saved.

## What differs from the Python client

Beside `/model set` ([The model](#the-model)), you will notice these first:

- **Leaving during a turn asks** what to do with the turn. The Python client
  leaves at once.
- **Esc stops a reply right away**, not after about a second.
- **Ctrl+D leaves only on an empty draft.** Otherwise it deletes forward.
- **Up and Down move through the rows on screen** before they reach history.
- **Each client keeps its own history.** Up does not recall what you typed in
  the other one.

[`parity/README.md`](parity/README.md) lists every difference kept on
purpose.

## Scripting and exit statuses

| Command | What it does |
| --- | --- |
| `nym -c`, `--continue` | Opens the most recently updated thread. |
| `nym -r <id-or-title>`, `--resume` | Opens a thread by id, start of the id, title or part of the title. |
| `nym -m "text"`, `--message` | Sends one message to a new thread, prints the reply and exits. `-m -` reads the message from standard input. Add `-r` or `-c` for a thread you have. The text is sent as it is: `@path` attaches nothing here. |
| `nym -m "text" --format json` | The same, as one JSON object per line, ending with a `done` object. |
| `nym --export <id-or-title>` | Writes a thread to a file, prints where and exits. `-o PATH` (`--output`) names the file, and its extension the format (`.json`, `.md`, `.jsonl`); `--format` names the format itself. JSON and a name of its own in the current directory unless you say otherwise. `-o -` writes to standard output. Never writes over a file unless you add `--force`. |
| `nym list` | Prints your threads and exits. |

The connection flags (`--api-url`, `--api-key`, `--user-id`, `--root`) go
with all of them. `--ascii`, `--color auto|always|never` and `--no-animation`
change only what the interactive session draws: `-m`, `--export` and `list`
ignore them, and after the word `list` they are an error.

| Status | When |
| --- | --- |
| 0 | It worked. |
| 1 | An error, a backend that could not be reached included. |
| 2 | Flags that do not go together, or a terminal the session cannot draw on. |
| 130 | You stopped `nym -m` with Ctrl+C. The backend is asked to stop the turn. |
| 128 plus a number | Another signal of that number. The turn of a `nym -m` runs on. (`nym -m` does not hear a signal while what reads its output has stopped reading.) |
| 141 | What read standard output has gone (`\| head`). An export to a file is written all the same. |

## Terminals

**Color and motion.** `NO_COLOR` turns color off and wins over
`FORCE_COLOR`, which sets how many colors to use (`0` none, `1` 16, `2` 256,
`3` 24-bit); `--color always` or `never` wins over both.
`NYMERIA_CLI_ANIMATION=0` is `--no-animation`. With a locale that is not UTF-8
(`LC_ALL`, `LC_CTYPE`, `LANG`) `nym` draws in ASCII, as with `--ascii`.

The values of the `NYM_` and `NYMERIA_CLI_` variables in this section are
read in any case (`OFF` is `off`), and one that is not known is ignored.

**A window made narrower.** `nym` clears the screen and prints the transcript
again, where the terminal allows it. `NYM_RESIZE=keep` never prints it again;
`NYM_RESIZE=replay` does so when the window gets wider too.

**Flicker.** Each frame is sent as one synchronized update.
`NYMERIA_CLI_SYNC_OUTPUT=0` leaves the marks for that out, for a terminal that
shows them.

**`TERM`.** With `TERM=dumb`, or `TERM` unset outside Windows, the session
cannot be drawn, so `nym` says so and exits 2; `-m`, `--export` and `list`
still work. Where only the variable is missing, `TERM=xterm-256color nym`
starts the session.

**The window title** is the open thread's (`Nymeria` until it has one), and
your shell's own comes back when you leave. It is left alone on
terminals that would print it as text (`TERM=linux`, `eterm`).

**Clipboard.** `/copy` has two ways:

- *Through the terminal* (OSC 52), up to 75,000 bytes. This is the way over
  SSH. tmux needs `set-clipboard on`, or `allow-passthrough on` with an outer
  terminal that takes clipboard writes. GNU screen, GNOME Terminal and its
  kin, and Apple Terminal do not take them, and `/copy` says so.
- *Through a program* on your `PATH`, of any size: `wl-copy` (with
  `WAYLAND_DISPLAY` set), `xclip` or `xsel` (with `DISPLAY` set), `pbcopy`,
  `clip.exe`. This comes first on your own machine when the terminal is not
  known to take the other way. Never over SSH, where it would fill the wrong
  machine's clipboard, and inside GNU screen only with
  `NYM_CLIPBOARD=native`. The program is given no token.

`NYM_CLIPBOARD=osc52` always writes through the terminal,
`NYM_CLIPBOARD=native` tries the program first, and `NYM_CLIPBOARD=terminal`
never uses one.

**Pastes typed out as keys.** The Linux console and Windows send a paste as if
you had typed it. There, keys that arrive faster than anyone types are taken
as one paste, which adds about 8 ms to every key. A paste of fewer than three
different keys is still typed, so a short one that ends in a line break sends.
Typing that queued up while `nym` was busy, or that a slow link delivered in
one lump, can count as a paste, and its Enter then adds a line instead of
sending. `NYM_PASTE_BURST=on` does the same on another terminal without paste
events, `off` stops it, and `/doctor terminal` says which applies.

### Script segments

The command of a `script:` segment runs through `/bin/sh -c` (`cmd /C` on
Windows, one line only) when the layout changes and then every 5 seconds,
with a 4 second limit. It reads a JSON snapshot of the session on standard
input (model, working directory, thread, connection, whether a turn is
running, context figures, token totals), and the first line it prints is the
segment, cut to 200 characters. One that fails or prints nothing keeps its
last line. In the line after a turn, the segment is what the command showed
when the turn ended. An agent that changes the status bar cannot add one.

## Installing

The install scripts look for the newest
[release](https://github.com/ManningAskew7/NymeriaOS/releases) that has a build
for your machine, check the download against its published SHA-256, run it
once, and only then put it in `~/.local/bin` (`%USERPROFILE%\.local\bin` on
Windows). A failed check leaves the `nym` you have untouched. Nothing else is
installed. To update, run the same command again; on Windows, close `nym`
first. To remove it, delete the file.

By hand: download `nym-<your platform>.tar.gz` (`.zip` on Windows) and its
`.sha256` from the release, and put `nym` anywhere on your `PATH`. The
binaries are not signed: macOS stops one that a browser downloaded
(`xattr -d com.apple.quarantine nym` lets it run), and Windows may warn. The
install scripts do not run into this on macOS.

The archive also holds `LICENSE` and the licenses of what `nym` is built with
(`THIRD-PARTY-LICENSES.txt`, `RUST-LIBRARY-COPYRIGHT.html`).

## Building from source

```bash
git clone https://github.com/ManningAskew7/NymeriaOS.git
cd NymeriaOS/nymeria-cli
cargo install --path crates/nym-cli --locked
```

It needs:

- **Rust through rustup.** The version is pinned in `rust-toolchain.toml`;
  rustup installs it the first time you build here.
- **A C compiler**, for the TLS code (`ring`): `cc` or `gcc` on Linux, the
  Xcode command line tools on macOS, the Visual Studio C++ build tools on
  Windows (on Windows on arm64, also `clang` on `PATH`).

`cargo install` puts `nym` in `~/.cargo/bin`, and `--locked` builds exactly
the versions in `Cargo.lock`. `cargo uninstall nym-cli` removes it.

**A static Linux binary** runs on any Linux of its architecture with nothing
else installed. One way to build it, with zig as the C compiler and linker:

```bash
rustup target add x86_64-unknown-linux-musl
python3 -m venv ~/.venvs/zigbuild
~/.venvs/zigbuild/bin/pip install ziglang cargo-zigbuild
PATH="$HOME/.venvs/zigbuild/bin:$PATH" \
  cargo zigbuild --release --locked -p nym-cli --target x86_64-unknown-linux-musl
```

The binary is `target/x86_64-unknown-linux-musl/release/nym`; copy it
anywhere on your `PATH`. Use `aarch64-unknown-linux-musl` for 64-bit Arm.

## Platforms

| Platform | State |
| --- | --- |
| Linux, x86_64 | Built and tested: the full test suite runs here, against the real binary in a pseudo-terminal too. The static build was run here as well. |
| Linux, arm64 | Built and started on an arm64 machine for every release. The tests that drive the real binary pass under an emulator (`qemu`), all but the one that times the first frame. Nobody has used it on an arm64 machine yet. |
| macOS (Intel and Apple silicon) | Built and started on a Mac for every release, where the test suite runs too. Nobody has used it on a Mac yet. |
| Windows, x86_64 | Built with the Visual Studio tools and run on Windows 11. Tests drive the real binary in a console there: drawing, typing, pastes, Ctrl+C, resizing and leaving. Closing the window, `clip.exe`, the editor and the pager are written from the documentation and have not been seen working. |
| Windows, arm64 | Built and started on an arm64 machine for every release, where the library tests run. Nobody has used it there yet. |

`.github/workflows/nym-build.yml` builds all six on machines of their own for
each release.
