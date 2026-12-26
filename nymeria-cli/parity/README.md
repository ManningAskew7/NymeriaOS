# Parity with the Python terminal client

The Rust client was built beside the Python client
(`Nymeria/nymeria/triggers/cli/`) until it could do what that client does, and
this directory is how that was judged. **The Python client was retired on
2026-12-26, so this register is frozen.** It stays as the record of what
differs and why, and the code and tests cite it by number. A file here is
edited when the behavior it describes changes; new behavior needs no file.

- **`deviations/`**: every place the Rust client differs on purpose. One short
  file each: what the Python client does, what the Rust client does, and why.
  A difference without a file here is a parity failure, not a design choice.
  A file's status is `implemented` when the behavior shipped with its test.
- **`MATRIX.md`**: one row per behavior of the Python client (commands, key
  bindings, event types, flags, status segments, form features), marked
  `same`, `deviation` (with its file), `gap` (with the backlog item that
  closes it) or `dropped` (with the reason). The parity gate is "no `gap`
  rows".
- **Names without a file here.** `PLAN.md` (the design), `m0-results.md` to
  `m7-results.md` (what each milestone built and measured), the inventories and
  numbers such as `#590` (the backlog) are the maintainer's own working notes.
  They are cited here and in code comments to say where a decision was taken;
  they are not in this repository, and nothing needs them.
- **The shared corpus** lives at the repo root in `conformance/cli/`: recorded
  event streams with the expected reduced state, read by both test suites. A
  wire-contract change lands with a new or updated fixture.

## Deviations register

| Id | Area | Rust client |
| --- | --- | --- |
| [D01](deviations/D01-commands-forwarded-as-typed.md) | Commands | Forwarded as typed |
| [D02](deviations/D02-no-json-token-stripping.md) | Commands | No token scanning; `--json` reaches the server (the `--command --json` runner is not built) |
| [D03](deviations/D03-endpoint-wrappers-are-server-commands.md) | Commands | Server commands |
| [D04](deviations/D04-help-shows-server-cards.md) | Commands | Server cards plus local entries |
| [D05](deviations/D05-catalog-over-http.md) | Catalog | HTTP, role-aware; a failed fetch is tried again, an oversized catalog refused |
| [D06](deviations/D06-background-turns-attach.md) | Background turns | Attached to the turn's own stream behind a stand-in; a thread opened mid-turn shows history to the turn's message, then the turn; the feed draws only a task with nothing to attach; a turn that cannot be placed is said, not drawn |
| [D07](deviations/D07-no-row-padding.md) | Rendering | No padding |
| [D08](deviations/D08-code-blocks-flush-left.md) | Rendering | Flush-left, soft-wrapped, delimited by a label row |
| [D09](deviations/D09-ordered-list-period.md) | Rendering | `1. item` |
| [D10](deviations/D10-tool-arguments-as-typed.md) | Rendering | Shown as typed |
| [D11](deviations/D11-user-echo-keeps-whitespace.md) | Rendering | Preserved |
| [D12](deviations/D12-code-streams-line-by-line.md) | Streaming | Line by line |
| [D13](deviations/D13-resize-policy.md) | Resize | `smart`: a narrowing reprints the transcript from data (newest 3,000 rows), a widening repaints the footer only |
| [D14](deviations/D14-compaction-keeps-transcript.md) | State | Notice only |
| [D15](deviations/D15-escape-acts-quickly.md) | Input | About 50 ms on every terminal, not configurable |
| [D16](deviations/D16-quit-mid-turn-asks.md) | Lifecycle | Ask once: leave it running, stop and leave, or stay; an "always" answer is kept in `cli.json`; a signal never asks |
| [D17](deviations/D17-startup-errors-exit-nonzero.md) | Lifecycle | Exit non-zero; a history that cannot be read ends the launch |
| [D18](deviations/D18-thread-claimed-on-first-send.md) | Lifecycle | A new thread that cannot be claimed is sent nothing (both clients claim with the first message) |
| [D19](deviations/D19-api-only.md) | Transport | API only |
| [D20](deviations/D20-local-sign-in-helper.md) | Auth | Runs `nymeria cli-token`; never opens the account store |
| [D21](deviations/D21-history-file-location.md) | Files | Client-owned path |
| [D22](deviations/D22-rejected-stream-error-shown.md) | Transport | Read and shown |
| [D23](deviations/D23-feed-reconnect-backoff.md) | Feed | Real backoff with a cap |
| [D24](deviations/D24-no-setext-headings.md) | Rendering | Not recognized; `---` is a rule |
| [D25](deviations/D25-background-turns-update-usage.md) | State | An attached turn's `done` updates context, usage and time |
| [D26](deviations/D26-no-upward-root-search.md) | Files | `--root`, the environment variable, or `~/.nymeria` only |
| [D27](deviations/D27-copy-over-ssh.md) | Clipboard | `/copy` through the terminal (OSC 52), so over SSH too; the route from the environment (`NYM_CLIPBOARD=osc52` overrides a refusal), the size bounded; on this machine, where the terminal is unknown or refuses it, a clipboard program first (`wl-copy`, `xclip`, `xsel`, `pbcopy`, `clip.exe`; `NYM_CLIPBOARD=native` asks for it, `terminal` refuses it), never over SSH or inside GNU screen, given only the variables it needs |
| [D28](deviations/D28-path-completion-menu-and-history-search.md) | Input | Completion menu; real history search |
| [D29](deviations/D29-large-paste-placeholder.md) | Input | A paste over 1,000 characters or 10 lines is one element drawn as `[pasted text #N: ...]`, sent, queued, edited and remembered in full; what comes back is text |
| [D30](deviations/D30-status-labels-from-overview.md) | Status bar | Overview only: the thread's, or the account's while none is open |
| [D31](deviations/D31-reference-definitions-shown-as-text.md) | Rendering | Shown as text; references do not resolve |
| [D32](deviations/D32-raw-html-shown-as-text.md) | Rendering | Literal text |
| [D33](deviations/D33-ctrl-d-exits-only-when-empty.md) | Input | Exit when empty, else delete forward |
| [D34](deviations/D34-alt-enter-newline-in-forms.md) | Input | Works in forms too |
| [D35](deviations/D35-up-down-move-by-screen-rows.md) | Input | Screen rows; history from the first or last row |
| [D36](deviations/D36-history-suggestion-rules.md) | Input | Whole-draft prefix, single line; End accepts; never in a form |
| [D37](deviations/D37-history-edits-forgotten-after-walk.md) | Input | Kept during the walk only; when something else takes the composer, the draft under the walk and an entry the user changed are both kept |
| [D38](deviations/D38-backspace-deletes-a-whole-cluster.md) | Input | One grapheme cluster |
| [D39](deviations/D39-ctrl-c-clear-is-undoable.md) | Input | Undo restores the text |
| [D40](deviations/D40-stricter-input-cleaning.md) | Input | Escapes, controls, bidi controls removed |
| [D41](deviations/D41-secret-fields-leave-no-trace.md) | Input | No kill ring, undo or suggestion |
| [D42](deviations/D42-draft-swaps-not-undoable.md) | Input | Undo history starts fresh; what the editor or a hand-back adds is one undoable edit |
| [D43](deviations/D43-table-header-needs-leading-pipe.md) | Rendering | Recognized only with a leading pipe |
| [D44](deviations/D44-shell-beats-install-env-file.md) | Files | The shell wins; the file is read for five keys only |
| [D45](deviations/D45-identifies-itself-on-every-request.md) | Transport | Every request carries a client id and a `nym` user agent |
| [D46](deviations/D46-streams-have-an-idle-bound.md) | Transport | Streams, requests and answer sizes are bounded |
| [D47](deviations/D47-thread-ids-are-always-encoded.md) | Transport | Always one encoded path segment; `.`, `..` and empty refused |
| [D48](deviations/D48-backend-version-is-checked.md) | Transport | Warns once when the backend is older than the client supports |
| [D49](deviations/D49-one-shot-json-ends-on-done.md) | One-shot | A `done` object is always last |
| [D50](deviations/D50-resumed-history-reads-as-streamed.md) | State | A resumed history has the entries the live stream built |
| [D51](deviations/D51-usage-from-each-dones-own-figures.md) | State | A `done` without figures adds no usage |
| [D52](deviations/D52-retry-notice-without-budget.md) | State | `(2)` instead of `(2/None)` |
| [D53](deviations/D53-plain-one-shot-output-is-cleaned.md) | One-shot | Plain output is cleaned; JSON stays raw |
| [D54](deviations/D54-server-text-cleaned-into-state.md) | State | Server text is cleaned on its way into the state, control sequences whole |
| [D55](deviations/D55-malformed-and-out-of-range-frames.md) | State | Non-object and too-deep frames are diagnostics; containers as JSON; figures saturate |
| [D56](deviations/D56-settled-entries-never-change.md) | State | Settled entries never change; output after a finished turn opens a new reply |
| [D57](deviations/D57-notices-carry-no-clock-time.md) | Rendering | `System` rules and autonomous headers show no time |
| [D58](deviations/D58-stream-error-is-one-block.md) | Rendering | One indented `Error:` block in the reply, plain text, nothing on standard error |
| [D59](deviations/D59-welcome-panel-fits-and-leaves-out-what-is-missing.md) | Rendering | Fits any width; facts without data (failed sections included) have no row; ends with what to do; with no thread open, the next todo without its time and nothing in place of an account overview that is missing |
| [D60](deviations/D60-status-bar-fitting-glyphs-and-startup-values.md) | Status bar | A short notice that fits shows; the server's words beside the activity are cut at 30 cells; `#`/`-` bar in ASCII; title, reasoning and context from the overview at startup |
| [D61](deviations/D61-live-and-replayed-rows-are-the-same.md) | Rendering | Tool rows carry their artifacts; verbose reasoning as one document; a tool reload is one line under the reply; no payload rows, live or replayed |
| [D62](deviations/D62-one-shot-interrupts-and-exit-statuses.md) | One-shot | Ctrl+C stops the turn, or takes back a message only queued; shell exit statuses; a lost stream is rejoined, or said when it cannot be; `list` ends quietly on a closed pipe too |
| [D63](deviations/D63-list-prints-the-servers-listing.md) | Commands | `nym list` prints the server's `/thread list` text line for line; a failed listing exits 1 |
| [D64](deviations/D64-transport-refuses-unsafe-addresses.md) | Transport | No user information in the address; loopback never proxied; certificate failures named |
| [D65](deviations/D65-dropped-launch-flags.md) | Launch | Transport flags and positional threads are usage errors; `list` is a subcommand; contradicting flags are usage errors |
| [D66](deviations/D66-a-mid-reply-notice-stays-where-it-came.md) | Rendering | A notice about the turn that arrives mid-reply stays where it came: the reply's later output goes on below it, in a second part of the same reply. Anything else this client says stands under the whole reply |
| [D67](deviations/D67-lost-before-the-turn-started-is-not-adopted.md) | Transport | A stream lost before `turn_started` is not rejoined; the error says to look in the thread before sending again |
| [D68](deviations/D68-a-rejoined-turns-end-is-final.md) | Transport | A rejoin that delivered the turn's end is finished; no wait after the last attempt; replayed duplicates dropped |
| [D69](deviations/D69-a-rejoin-is-said.md) | Transport | The bar says when a lost stream is being rejoined and when it is back |
| [D70](deviations/D70-another-turn-on-the-thread-ends-a-rejoin.md) | Transport | A rejoin ends at once when another turn has the thread |
| [D71](deviations/D71-messages-typed-before-the-connection-wait.md) | Lifecycle | Composer before the connection; early messages wait and are sent; nothing is accepted when the launch cannot connect; `NYMERIA_HEADER_TIMEOUT` not read |
| [D72](deviations/D72-a-failed-turn-hands-waiting-messages-back.md) | Queue | After an error or a stop, waiting messages go back to the composer; none is sent |
| [D73](deviations/D73-clear-and-redraw-reprint-the-transcript.md) | Rendering | `clear`, `/redraw` and Ctrl+L reprint from data and clear scrollback; newest 3,000 rows |
| [D74](deviations/D74-a-stop-that-came-too-early-is-sent-again.md) | Lifecycle | A stop answered "nothing running" (or not answered) before the turn began is sent again, once, when it begins |
| [D75](deviations/D75-a-layout-is-never-saved-over-an-unreadable-settings-file.md) | Files | An unreadable `cli.json` is left alone; the layout is then not applied |
| [D76](deviations/D76-leaving-says-what-is-left-behind.md) | Lifecycle | The reply so far stays; lines for a running turn, messages still queued on the server, unsent or brought back (one that may hold a secret is not kept, and the line says so); no farewell |
| [D77](deviations/D77-the-composer-shows-what-does-not-fit.md) | Rendering | Scroll marks on a tall draft, a search label, a count of tail rows above |
| [D78](deviations/D78-small-differences-of-the-chat-session.md) | Input | `/verbose` wording, Alt after Escape, feed errors noted once |
| [D79](deviations/D79-a-chat-stream-answer-is-sent-again-as-chat.md) | Commands | A line the server says runs in a turn is sent again as chat, once; every spelling of `/stop` stops locally |
| [D80](deviations/D80-the-slash-panel-closes-and-sends-what-was-typed.md) | Input | Escape closes the panel (a second stops the turn); Enter sends the user's own spelling |
| [D81](deviations/D81-the-command-catalog-is-kept-on-disk.md) | Catalog | Kept on disk per address and acting user; the panel works before the backend answers |
| [D82](deviations/D82-the-history-rule-reads-words-not-shell-tokens.md) | Commands | The secret rule splits at white space; with no catalog, any unknown command with arguments is kept out |
| [D85](deviations/D85-a-form-sends-its-line-unfolded.md) | Forms | The substituted line keeps its runs of spaces |
| [D86](deviations/D86-small-differences-of-the-form-engine.md) | Forms | Non-text values, the submitted tab, case folding, kept drafts |
| [D89](deviations/D89-command-exchanges-live-in-the-transcript.md) | Rendering | A command's line and result are a transcript entry |
| [D90](deviations/D90-command-output-look.md) | Rendering | Small differences in how command output is drawn |
| [D91](deviations/D91-form-field-label-on-the-composer-rule.md) | Rendering | A form step's field label sits on the composer's top rule |
| [D92](deviations/D92-panels-in-the-live-region.md) | Rendering | Panels give way by their own order, tag what Enter does and name the keys; the name column grows with the width; a search field shows its placeholder alone |
| [D93](deviations/D93-slash-panel-tags-are-five-words.md) | Input | Tags `form`, `args`, `asks`, `runs`, `shows` |
| [D94](deviations/D94-commands-run-one-at-a-time-beside-the-turn.md) | Commands | One command out at a time, in order; the bar names it; leaving says it |
| [D95](deviations/D95-a-thread-switch-starts-the-screen-again.md) | Commands | A switch replays from the new thread; queued messages come back; a message typed while it loads stays in the composer; an open form closes; a running turn is left running once its message reached the server |
| [D96](deviations/D96-forms-in-the-session.md) | Forms | A step is echoed (secret ones by their words); closing a form the user had begun, or whose step is out, says what happened to it, and closing any other says nothing |
| [D97](deviations/D97-small-differences-of-commands-in-the-session.md) | Commands | A command before the first message uses the id that message claims; bare `help` shows the keys |
| [D98](deviations/D98-look-commands-save-only-their-change.md) | Commands | `/theme`, `/toolicon`, `/statusbar` save only their change, never over an unreadable `cli.json` |
| [D99](deviations/D99-details-small-differences.md) | Commands | `/details` adds a `diagnostic` target and shows payloads as text in a fence |
| [D100](deviations/D100-transcript-in-a-pager.md) | Commands | `/transcript` (new) hands the whole transcript to `$PAGER` or `less` |
| [D101](deviations/D101-connection-changes-in-the-session.md) | Commands | `/login` steps are masked local forms; a change waits, is proven first, changes nothing on failure; a saved token goes only to the address it was saved for; another backend or identity starts a new thread; `/reconnect` proves the session's own token first, the saved login or local sign-in only after a 401 |
| [D102](deviations/D102-logout-says-what-it-removed.md) | Commands | `/logout` says what it removed, refuses an unreadable `cli.json`, leaves the session signed out |
| [D103](deviations/D103-artifact-download-saves-the-file.md) | Commands | `/artifacts download` saves the file (`--output`, `--force`) under a safe name, capped and never over a file |
| [D104](deviations/D104-export-never-writes-over-a-file.md) | Commands | `/export` adds `--force` and never writes over a file unasked; owner-only file; `/import` capped at 50 MiB |
| [D105](deviations/D105-doctor-rows.md) | Commands | `/doctor terminal` and `api` show this client's rows; `api` times the health call |
| [D106](deviations/D106-a-switch-lets-sent-messages-go.md) | Queue | A switch hands back what waited here, lets messages sent into the turn left stay with it, and still returns what a stop or withdrawal took out of a queue |
| [D107](deviations/D107-ctrl-c-withdraws-a-request-only-queued.md) | Queue | A stop (the one-shot's Ctrl+C too) while this client's request is only queued behind another turn withdraws that request; the other turn keeps running |
| [D108](deviations/D108-steering-holds-where-python-breaks-its-rules.md) | Queue | Three steering races keep their rules: a recall keeps each warning, a lost receipt never returns a text twice, nothing goes into a turn being stopped |
| [D120](deviations/D120-file-tokens-quote-paths-and-plain-words-stay-text.md) | Input | `@"a path with spaces"` is one token, never a mention, never dropped (an unclosed quote is refused); an `@word` that names nothing and is no plain path stays text |
| [D121](deviations/D121-attachment-types-come-from-the-shared-table.md) | Input | A file's type is the shared extension table's, the same on every machine; `~user` not looked up |
| [D122](deviations/D122-the-queued-panel-gives-way-and-keeps-its-count.md) | Rendering | Short of room the queued panel lists fewer messages and keeps its count; its last row names the key that takes the messages back while it does; above a slash or form panel |
| [D123](deviations/D123-a-lone-path-is-the-file-alone.md) | Input | A message that is one `@path` naming a file is that file alone (`[attachment]`) and Tab completes it; a leading `@file` before text is said to be a mention |
| [D124](deviations/D124-retry-sends-its-files-again.md) | Commands | `/retry` rewinds only the message it names (history read first, by message id, refused when in doubt), sends the files again from their paths, keeps a new prompt as typed, waits for a running turn |
| [D125](deviations/D125-undo-asks-in-a-step-and-keeps-scrollback.md) | Commands | `/undo` rewinds only the message it names, asks in a local step quoting its head, waits for a running turn, leaves scrollback alone and says so |
| [D126](deviations/D126-export-format-from-the-file-name.md) | Commands | `/export --output name.md` takes its format from the name; a format word wins |
| [D127](deviations/D127-files-are-checked-on-enter-and-read-when-sent.md) | Input | Files checked off the loop on Enter, opened once, read when sent; a hung disk given up on; a refused message (413, images into a busy thread) comes back with words |
| [D128](deviations/D128-a-script-segment-is-cleaned-and-dies-with-its-group.md) | Status bar | A `script:` segment's line is cleaned; its command's process group is killed on a timeout and on every way out, a panic included; Windows runs one-line commands only |
| [D129](deviations/D129-a-word-that-only-looks-like-a-file-is-sent-as-text.md) | Input | An `@word` that only looks like a file name (`@pytest.fixture`, `@v1.2`) and names none is sent as text, with one notice |
| [D130](deviations/D130-attachment-problems-name-the-path-as-typed.md) | Input | Attachment problems name the path as typed, a long one cut in the middle keeping the file name |
| [D131](deviations/D131-prompt-answers-go-over-rest.md) | Prompts | Answered over REST off the loop, nothing echoed; one line per record, every outcome worded, naming who when this answer did not take; a failed answer says why and is not retried |
| [D132](deviations/D132-a-prompt-form-ignores-an-early-enter.md) | Prompts | Enter does nothing for 750 ms after a prompt's form opens or the editor or pager returns; no form opens under them; no typed filter |
| [D133](deviations/D133-prompts-already-waiting-are-found-and-wait-their-turn.md) | Prompts | The waiting lists are read when a thread opens and when the feed comes back, the signed-in account's only; one form at a time, the rest wait; Escape leaves it pending |
| [D134](deviations/D134-a-prompt-on-another-thread-is-a-notice.md) | Prompts | A prompt on another thread is a status notice naming the command that answers it, the tool and the thread; several at once are counted in one |
| [D135](deviations/D135-small-differences-of-the-prompt-forms.md) | Prompts | Holds sent in exact seconds, refused holds not offered, `·` in the swap hint, server text on one line |
| [D136](deviations/D136-ctrl-c-stops-a-turn-started-elsewhere.md) | Background turns | Ctrl+C stops a turn this client did not start; typing steers it as an own turn's |
| [D137](deviations/D137-leaving-a-turn-started-elsewhere-never-asks.md) | Lifecycle | Leaving during a turn started elsewhere never asks; the way out says it runs on |
| [D138](deviations/D138-the-threads-status-is-read-at-moments-never-polled.md) | Background turns | The thread's status is read at open, the feed's first connection and its return, and turn signals, never on a timer |
| [D139](deviations/D139-pastes-told-apart-by-their-speed.md) | Input | Where no paste event arrives (Windows console, Linux console, `NYM_PASTE_BURST=on`), keys faster than typing are one paste whose line breaks send nothing and answer no form; held keys land where they were typed |
| [D140](deviations/D140-windows-console-items-written-blind.md) | Platform | Windows: 24-bit color, Ctrl+C, Ctrl+Break and closing the console restore and exit as signals, no bracketed paste or kitty push, paste bursts (a CRLF typed as two keys is one line break), `clip.exe`; written blind, never run |
| [D150](deviations/D150-stop-requested-leaves-when-the-turn-settles.md) | Lifecycle | "Stop requested." also leaves the bar once the stopped turn settles; an answer after the turn settled shows none |
| [D151](deviations/D151-a-split-script-segment-is-shown-quoted.md) | Status bar | A `script:` or `text:` segment split at its spaces is refused with the segment shown quoted |
| [D160](deviations/D160-an-approvals-arguments-are-shown-whole.md) | Prompts | An approval's arguments are printed whole (up to the server's 2,000 characters), wrapped, above its form |
| [D161](deviations/D161-no-color-follows-its-convention-and-wins.md) | Launch | An empty `NO_COLOR` is unset, a set one beats `FORCE_COLOR` and leaves the spinner alone; `FORCE_COLOR` reads as its convention (`0`/`false` off, `1`/`true` 16, `2` 256, else 24-bit); `CLICOLOR_FORCE` never changes the depth |
| [D162](deviations/D162-color-depth-from-the-terminal-program.md) | Launch | Without `COLORTERM`, known terminal programs get 24-bit color and any other `TERM` 16; GNU screen gets what its `TERM` names |
| [D163](deviations/D163-unicode-from-the-locale-and-output-always-utf8.md) | Terminal | Unicode from the locale variables; output always UTF-8, nothing becomes `?` |
| [D164](deviations/D164-ci-changes-nothing.md) | Modes | `CI` is not read |
| [D165](deviations/D165-one-shot-errors-go-to-standard-error.md) | One-shot | Every error is one plain `Error:` line on standard error |
| [D166](deviations/D166-a-backend-not-there-yet-is-tried-every-two-seconds.md) | Connection | A backend not there yet is tried again every 2 s |
| [D167](deviations/D167-words-after-a-command-that-takes-none-are-an-error.md) | Commands | Words after `/exit`, `/cls` or `/redraw` are a usage error; the text stays |
| [D168](deviations/D168-ctrl-z-undoes.md) | Input | Ctrl+Z undoes; Alt+Z and Ctrl+Shift+Z redo |
| [D169](deviations/D169-selection-is-the-terminals-own.md) | Input | No selection in the composer; the terminal's own selection |
| [D170](deviations/D170-a-form-step-has-no-editor-or-path-completion.md) | Forms | The editor key and `@path` completion do nothing in a form |
| [D171](deviations/D171-the-secret-mask-counts-grapheme-clusters.md) | Forms | The secret mask counts grapheme clusters |
| [D172](deviations/D172-a-data-line-without-the-space-is-read.md) | Transport | A `data:` line without the space is read |
| [D173](deviations/D173-autolinks-show-once-and-images-as-links.md) | Rendering | An autolink shows its address once; an image reads `alt (address)` |
| [D174](deviations/D174-quotes-and-lists-commit-per-leaf-block.md) | Streaming | Quotes and lists commit leaf by leaf |
| [D175](deviations/D175-ascii-mode-changes-the-chrome-not-the-text.md) | Rendering | One renderer; ASCII mode swaps only the chrome |
| [D176](deviations/D176-unknown-keys-in-a-profile-are-kept.md) | Files | Keys and entries a save does not own in `profiles` are kept |
| [D177](deviations/D177-a-panic-on-any-thread-restores-and-ends-the-client.md) | Lifecycle | A panic on any thread restores the terminal and exits 101 |
| [D178](deviations/D178-links-are-terminal-hyperlinks-where-known-to-work.md) | Rendering | OSC 8 hyperlinks on terminals known to take them, never in a multiplexer (tmux, Zellij, GNU screen) |
| [D179](deviations/D179-the-queued-count-is-in-the-panel-and-the-bar-segment.md) | Queue | Held messages are counted by the queued panel and segment; no `Queued message` notice |
| [D180](deviations/D180-a-request-left-queued-says-where-its-reply-goes.md) | Queue | A request whose stream ends while still queued says its reply will be in the thread |
| [D181](deviations/D181-no-log-file-and-no-log-level.md) | Files | No log file and no `--log-level` (dropped) |
| [D182](deviations/D182-a-dumb-terminal-is-refused.md) | Modes | A dumb or unset `TERM` is refused before anything is drawn, exit 2, naming what works |
| [D183](deviations/D183-sync-output-switches-the-frame-brackets.md) | Terminal | `NYMERIA_CLI_SYNC_OUTPUT` takes Python's spellings and switches the frame brackets; no probe |
| [D184](deviations/D184-the-window-title-on-windows-and-its-cleaning.md) | Terminal | The window title is given back for the editor and the pager, on Windows by the console and the shell; a title's escape sequences are removed whole, and it is never cut inside a character |
| [D185](deviations/D185-emacs-keys-not-carried-over.md) | Input | prompt_toolkit's rarer emacs keys (macros, counts, the mark, last arguments, quoted insert and more) are not commands here; Alt+C leaves `3rd` as it is |
| [D186](deviations/D186-the-activity-time-is-the-turns.md) | Status bar | The time beside the activity is the turn's in every phase, from when its message was drawn |
| [D187](deviations/D187-a-refused-message-never-joins-a-draft.md) | Background turns | The messages the provider refused come back as typed, into a blank draft only; else a notice says Up finds them (one that may hold a secret goes below the draft) |
| [D188](deviations/D188-which-editor-opens-when-none-is-set.md) | Input | With no editor set, the usual ones, `editor` first, are looked up on the `PATH` (Notepad on Windows); a configured one that fails is reported, and so is having none |
| [D190](deviations/D190-doctor-api-names-where-the-connection-came-from.md) | Connection | `/doctor api` says where the address and the token came from; no startup notice |
| [D191](deviations/D191-api-error-is-an-answer-disconnected-is-none.md) | Status bar | `api error` when something answered with a failure, `disconnected` when nothing did |
| [D192](deviations/D192-a-hint-at-another-backend-on-this-machine.md) | Connection | The hint at another backend on this machine asks with no token, does not vouch for what answers, and never leads a saved token there; a launch that ends for its address gives it too |
| [D193](deviations/D193-only-the-nymeria-directory-is-closed.md) | Files | A write to `cli.json` sets `.nymeria` to 0700, and no other directory |
| [D194](deviations/D194-export-from-the-command-line.md) | Launch | `nym --export` is `/export`: threads by title, the saved login, a working default format, `--force`, `-o -` for standard output; what is not a file is never written over |
| [D195](deviations/D195-the-commands-own-row-while-its-arguments-are-typed.md) | Slash menu | While a command's arguments are typed the panel shows that command's row, not `No matching commands` |
| [D196](deviations/D196-what-arrives-during-the-editor-is-kept.md) | Input | What comes back while the editor has the draft goes below its text; notices said meanwhile are said again after it |
| [D197](deviations/D197-the-wording-of-this-clients-own-lines.md) | Wording | What this client says by itself is in its own words (one word for one thing, what happened first, no system error number); a notice too long for the bar is also written to the transcript, once; lines the shared corpus compares stay as they are |
| [D198](deviations/D198-a-signal-always-ends-the-process.md) | Lifecycle | A signal ends the process within about five seconds also when the session is stuck: a second thread puts the terminal back and exits with 128 plus the signal |
| [D199](deviations/D199-the-default-bar-and-its-reading-again.md) | Status bar | The default bar is activity, model/effort, context against its trigger and window, other active threads and latency; it is read again after each command and turn and once a minute at rest |

## Open gaps

The `gap` rows of [`MATRIX.md`](MATRIX.md) (its gap index says where each is filed).
