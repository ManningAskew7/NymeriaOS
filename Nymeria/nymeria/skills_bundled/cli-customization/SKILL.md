---
name: cli-customization
description: Read and reconfigure the user's Nymeria terminal CLI status bars
  (segment order, which is also what a narrow terminal keeps, a second
  under-prompt bar, static labels, script segments).
  Load this when the user asks to change, simplify, or extend what their CLI
  status line shows. Not for desktop or mobile app settings.
metadata:
  nymeria:
    required_tools:
      - cli_statusbar_get
      - cli_statusbar_set
    tool_ttl: 2h
---

# CLI Customization

The Nymeria terminal client renders a status bar above the composer and
can render a second, hidden-by-default bar below it. Both are
user-configurable, and this kit lets you make those changes for the user:
the same edits they could make themselves with the local `/statusbar`
command, applied live in every CLI session they have open and persisted in
their local `cli.json`.

Requirement: the user must have a CLI session connected. The tools error
out after a short timeout otherwise; that error means "no CLI is open",
not a fault in your call. These tools do not affect the desktop or mobile
apps.

## The layout model

Two bars, each an ordered list of segment refs:

- `top`: the main bar above the composer. When unset it follows the
  built-in default order (which gains new segments across upgrades);
  setting it pins exactly the listed segments.
- `under`: a second bar below the composer. Empty means hidden.

A segment ref is one of:

- a built-in key (listed below in the default bar's priority order)
- an extra key, rendered only in a pinned layout: `thread` (its title,
  "Main"), `model`, `reasoning` ("think high"), `context_percent` ("ctx
  23%", how close compaction is), `context_tokens` ("45k/200k", tokens over
  the compaction point), `tps` (the last turn's tokens per second, "48
  t/s"), `cwd` ("~/proj"), `turn_time` (the last turn's wall time), `cost`
  (its price), `context_window` (share of the model's window, "5% of 1M"),
  `context_bar` (the fill graphic), `brand` (the "Nymeria" label)
- the group key `context`: expands in place to `context_percent`,
  `context_window`, `context_tokens`, `context_bar`, in that order (layouts
  saved before the context figures were split into separate segments use
  it, and keep showing every figure)
- `text:<literal>`: a static label (e.g. `text:PROD`)
- `script:<command>`: a script segment run periodically on the user's own
  machine (JSON snapshot on stdin, first stdout line shown). You can READ
  these via `cli_statusbar_get`, but you can NOT push them: both the tool
  and the CLI reject `script:` refs from this channel, because they
  execute code on the user's machine. If a script segment is the right
  answer, give the user the exact local command to run themselves, e.g.
  `/statusbar set under "script:git branch --show-current"`.

## Order is priority

A bar's order is its priority order: the leftmost segment matters most. When
the terminal is too narrow for the whole bar, segments drop from the right,
one at a time, so the least important go first. A segment is shown whole or
not at all, and one too wide for the space left ends the bar there, even
when a shorter segment after it would fit. Two exceptions:

- A notice (an error or warning) is never dropped: when it does not fit
  whole it is cut with "..." to the room left, keeping at least 20 cells
  by dropping the segments just before it (never the first). Nothing
  follows a cut notice. Beside a first segment that leaves under 20
  cells it gets what is left; only a terminal leaving 3 cells or fewer
  beside the first segment has no room for it.
- The bar is never blank: a first segment wider than the whole terminal
  is cut to the width, ending in "..." from 4 cells up and cut bare at 1
  to 3 cells.

Free-text segments have a fixed maximum width and are shortened with "..."
inside the segment before any of this, so one long value cannot push the
rest off the bar: the thread title 30 cells, the model 40, a notice 60, and
the cwd 30 (it keeps the END of the path). `text:` labels and `script:`
output are not capped: keep them short, or put them late in the bar.

The default top bar, most important first (a healthy idle bar reads
`Ready | claude-opus-5-5/high | 45k/200k/1M [██░░░░░░░░] | Active threads 2 | api 249ms`):

1. `activity`: Ready, or the working state and its timer
2. `notice`: transient errors and warnings
3. `model_effort`: the model and its reasoning effort
4. `context_usage`: what is in use, where compaction starts, the model's
   window, and a bar that fills toward compaction. It reads as compaction is
   set: `45k/200k/1M`, `18%/80%/1M` for a percentage, `3/5 turns/1M` for a
   sliding window, `45k/1M` when compaction is off
5. `queued`: messages waiting to send ("queued 2")
6. `active_threads`: the user's other threads that are working or ran a turn
   in the last hour ("Active threads 2")
7. `connection`: API health and latency ("api 249ms", or "api error" and
   "disconnected" when broken)

An older terminal client has a different default bar and refuses
`model_effort`, `context_usage` and `active_threads`. `cli_statusbar_get`
returns the keys the connected client knows (`builtin_segments`,
`extra_segments`): build the list from those.

The extras are not in the default bar. To show one, pin the full default
list with it added where it should rank (examples below).

While the connection is broken the default bar moves `connection` up to
right after `activity`: once the disconnect notice expires it is the only
lasting sign. A healthy latency reading stays near the end.

A pinned bar follows the same rule with the user's own order: whatever they
list first survives the narrowest terminal, so when they ask to keep
something visible on a small window, pin the FULL list with it moved toward
the front rather than removing others. A pinned bar keeps `connection`
where it is listed, healthy or not, so keep it early there. A segment with
nothing to show (no notice, nothing queued, no figures before the first
turn) takes no room.

## Workflow

1. `cli_statusbar_get` first: see the current layout and the built-in keys
   before changing anything.
2. `cli_statusbar_set` with the bar name and the FULL ordered segment
   list you want (it replaces the bar, it does not append). An empty list
   resets: `top` back to the default order, `under` back to hidden.
3. Read the returned layout back to the user so they know what changed.

Examples:

- "only show the essentials" with a pinned minimal top bar (keep
  `notice` and `connection` early, they are the alerts):
  `cli_statusbar_set(bar="top", segments=["activity", "notice", "connection", "context_usage"])`
- "my status bar hides the thread count on my laptop screen": pin the full
  default list with `active_threads` moved forward, nothing removed:
  `cli_statusbar_set(bar="top", segments=["activity", "notice", "active_threads", "model_effort", "context_usage", "queued", "connection"])`
- "show the thread's title and the folder again": pin the full default list
  with `thread` and `cwd` added:
  `cli_statusbar_set(bar="top", segments=["activity", "notice", "thread", "model_effort", "context_usage", "queued", "active_threads", "connection", "cwd"])`
- "show a static label under my prompt":
  `cli_statusbar_set(bar="under", segments=["text:PROD", "context"])`
- "show the git branch under my prompt": script segments are user-installed
  only, so reply with the command for them to run:
  `/statusbar set under "script:git branch --show-current"`
- "put everything back": `cli_statusbar_set(bar="top", segments=[])` and
  `cli_statusbar_set(bar="under", segments=[])`

## Cautions

- Prefer keeping `activity`, `notice` and `connection` in the top bar,
  near the front: they carry busy state, error notices and a broken
  connection. Warn the user when asked to remove them or move them late
  (in a pinned bar a narrow terminal drops a late `connection` first).
- When suggesting a `script:` command for the user to install, keep it
  fast and read-only, and never suggest commands that write, delete, or
  send data.
- Changes persist across CLI restarts. If the user just wants a look, say
  how to revert (`/statusbar reset`, or an empty `segments` list).
