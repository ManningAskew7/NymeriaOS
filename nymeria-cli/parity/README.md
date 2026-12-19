# Parity with the Python terminal client

The Rust client runs beside the Python client (`Nymeria/nymeria/triggers/cli/`)
until it can do everything that client does. This directory is how "everything"
is judged.

- **`deviations/`**: every place the Rust client differs on purpose. One short
  file each: what the Python client does, what the Rust client does, and why.
  A difference without a file here is a parity failure, not a design choice.
  Set a file's status to `implemented` when the behavior ships with its test.
- **`MATRIX.md`** (added when the first user-facing milestone lands): one row
  per behavior of the Python client (commands, key bindings, event types,
  flags, status segments, form features), marked `same`, `deviation` (with its
  file), `gap` (with the milestone that closes it) or `dropped` (with the
  reason). The parity gate is "no `gap` rows".
- **The shared corpus** lives at the repo root in `conformance/cli/`: recorded
  event streams with the expected reduced state, read by both test suites. A
  wire-contract change lands with a new or updated fixture.

## Deviations register

| Id | Area | Rust client |
| --- | --- | --- |
| [D01](deviations/D01-commands-forwarded-as-typed.md) | Commands | Forwarded as typed |
| [D02](deviations/D02-no-json-token-stripping.md) | Commands | No token scanning; `--command --json` runner |
| [D03](deviations/D03-endpoint-wrappers-are-server-commands.md) | Commands | Server commands |
| [D04](deviations/D04-help-shows-server-cards.md) | Commands | Server cards plus local entries |
| [D05](deviations/D05-catalog-over-http.md) | Catalog | HTTP, role-aware |
| [D06](deviations/D06-background-turns-attach.md) | Background turns | Attach to the turn stream; feed rendering only as a scoped fallback |
| [D07](deviations/D07-no-row-padding.md) | Rendering | No padding |
| [D08](deviations/D08-code-blocks-flush-left.md) | Rendering | Flush-left, soft-wrapped, delimited by a label row |
| [D09](deviations/D09-ordered-list-period.md) | Rendering | `1. item` |
| [D10](deviations/D10-tool-arguments-as-typed.md) | Rendering | Shown as typed |
| [D11](deviations/D11-user-echo-keeps-whitespace.md) | Rendering | Preserved |
| [D12](deviations/D12-code-streams-line-by-line.md) | Streaming | Line by line |
| [D13](deviations/D13-resize-policy.md) | Resize | `smart`, lossless replay |
| [D14](deviations/D14-compaction-keeps-transcript.md) | State | Notice only |
| [D15](deviations/D15-escape-acts-quickly.md) | Input | About 50 ms, configurable; instant with unambiguous key reporting |
| [D16](deviations/D16-quit-mid-turn-asks.md) | Lifecycle | Ask once |
| [D17](deviations/D17-startup-errors-exit-nonzero.md) | Lifecycle | Exit non-zero |
| [D18](deviations/D18-thread-claimed-on-first-send.md) | Lifecycle | Claimed on first send |
| [D19](deviations/D19-api-only.md) | Transport | API only |
| [D20](deviations/D20-local-sign-in-helper.md) | Auth | Helper subcommand or `/login` |
| [D21](deviations/D21-history-file-location.md) | Files | Client-owned path |
| [D22](deviations/D22-rejected-stream-error-shown.md) | Transport | Read and shown |
| [D23](deviations/D23-feed-reconnect-backoff.md) | Feed | Real backoff with a cap |
| [D24](deviations/D24-no-setext-headings.md) | Rendering | Not recognized; `---` is a rule |
| [D25](deviations/D25-background-turns-update-usage.md) | State | They do |
| [D26](deviations/D26-no-upward-root-search.md) | Files | `--root`, the environment variable, or `~/.nymeria` only |
| [D27](deviations/D27-copy-over-ssh.md) | Clipboard | Also the local clipboard over SSH (OSC 52) |
| [D28](deviations/D28-path-completion-menu-and-history-search.md) | Input | Completion menu; real history search |
| [D29](deviations/D29-large-paste-placeholder.md) | Input | Collapsed to a placeholder (optional) |
| [D30](deviations/D30-status-labels-from-overview.md) | Status bar | Overview only |
| [D31](deviations/D31-reference-definitions-shown-as-text.md) | Rendering | Shown as text; references do not resolve |
| [D32](deviations/D32-raw-html-shown-as-text.md) | Rendering | Literal text |
| [D33](deviations/D33-ctrl-d-exits-only-when-empty.md) | Input | Exit when empty, else delete forward |
| [D34](deviations/D34-alt-enter-newline-in-forms.md) | Input | Works in forms too |
| [D35](deviations/D35-up-down-move-by-screen-rows.md) | Input | Screen rows; history from the first or last row |
| [D36](deviations/D36-history-suggestion-rules.md) | Input | Whole-draft prefix, single line; End accepts |
| [D37](deviations/D37-history-edits-forgotten-after-walk.md) | Input | Kept during the walk only |
| [D38](deviations/D38-backspace-deletes-a-whole-cluster.md) | Input | One grapheme cluster |
| [D39](deviations/D39-ctrl-c-clear-is-undoable.md) | Input | Undo restores the text |
| [D40](deviations/D40-stricter-input-cleaning.md) | Input | Escapes, controls, bidi controls removed |
| [D41](deviations/D41-secret-fields-leave-no-trace.md) | Input | No kill ring, undo or suggestion |
| [D42](deviations/D42-draft-swaps-not-undoable.md) | Input | Undo history starts fresh |
| [D43](deviations/D43-table-header-needs-leading-pipe.md) | Rendering | Recognized only with a leading pipe |
