# D99: small differences of `/details`

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane A. `nym-cli` `chat/model/inspect.rs` (`details`, `payload_text`, `bounded`, `fenced`). Tests: `chat/model/tests/look_and_inspect.rs` (`details_shows_the_newest_hidden_part_by_default`, `details_finds_a_tool_call_by_index_or_by_name`, `details_shows_thinking_errors_artifacts_and_unknown_events`, `details_are_bounded_unless_asked_for_in_full`, `a_tool_name_that_reads_like_markdown_is_shown_as_written`).

## Python client

`commands/doctor.py` `_handle_details` and `rendering/details.py`: targets `tool`, `thinking`, `artifact`, `error` (and their plurals); the rows are Rich markdown with a title, a timestamp on errors, JSON escaped to ASCII, and continuation lines of a multi-line value flush left. An unknown target falls through to the usage line as an info result.

## Rust client

- One more target, `diagnostic` (`diagnostics`): frames this client could not read (PLAN 4.9: "Unknown types become a diagnostic visible in `/details`"). The usage line names it.
- The body is shown in a fence longer than any backtick run in it, so a `#` or `*` in a tool result is text, not markdown. A string result is shown as its text, not as a JSON string; JSON keeps its non-ASCII characters.
- A multi-line value's continuation lines are indented under its first line.
- The tool's name in the heading is a code span, so a name such as `[x](https://...)` shows as typed.
- No timestamp (D57) and no second title line for artifacts. No `Payload` row on `/details artifact`: the session keeps an artifact's description, not its payload (the payload is the artifact itself, which `/artifacts` reads).
- An unknown target is an error with the usage line.

## Why

A details view exists to show the payload exactly; reading it as markdown or escaping it changes what the user sees. Diagnostics had nowhere else to be seen.
