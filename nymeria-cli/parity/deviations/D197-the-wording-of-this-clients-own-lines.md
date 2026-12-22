# D197: the wording of this client's own lines

- **Area:** Wording
- **Status:** implemented
- **State:** Milestone 7 close-out. Every crate; the shared pieces are `nym-core` `text.rs` (`counted`, `size`, `sentence`), `nym-protocol` `error.rs` (`without_os_code`), `nym-cli` `chat/model/bar.rs` (`set_notice`, `keep_long`) and `args.rs` (the help). Tests: `nym-core` `text.rs` (`a_count_agrees_with_its_noun`, `a_size_is_in_the_unit_a_person_reads`, `a_sentence_gets_one_full_stop`), `nym-cli` `chat/model/tests/notices.rs`, `chat/screen.rs` (`a_long_notice_at_any_moment_of_a_reply_changes_no_row_of_it`, `a_long_notice_during_a_turn_the_provider_refuses_is_printed_once`, `the_path_of_a_written_file_is_printed_exactly_as_it_is`), `turn_io.rs` (`a_refused_message_is_one_error_and_says_whether_the_backend_took_it`), `attach_io.rs` (`a_file_that_cannot_be_opened_says_the_systems_reason_without_its_number`), `args.rs` (`the_help_says_how_to_start_and_what_overrides_the_saved_login`), `tests/modes.rs` (`a_mode_that_reaches_nobody_names_a_backend_that_answers_elsewhere_on_this_machine`). Wording that one behavior needs is with that behavior's file.

## Python client

Its own sentences, help texts and notices, written over a long time: a server, a backend or an API; a request, a reply or a response; an error as the library raised it. A status notice is cut to the width and is nowhere else.

## Rust client

What this client says by itself is written for the person reading it, in its own words. It is not the Python client's wording, and a difference in wording alone is not a parity failure.

**One word for one thing.** The *backend* is at an *address*; a *token* signs in to it; what is kept of both is the *saved login*. This program is *nym*. A *thread* holds *turns*; a turn answers with a *reply*, before which there may be *thinking*. The user types in the *composer*; what stands there is a *draft*; a message sent while a turn runs is a *queued message*. What returns is *back in the composer*. A turn is *stopped*, a form *closed*, a login *cancelled*. *Live updates* are what the backend sends unasked. *Could not* is for something tried, *Cannot* for something that is not possible.

**How a line is put.**

- What happened to the user's work comes first, then why, then what to do: `Nothing was removed: ...`, `The message was not sent: nothing answers at http://localhost:8000 (connection refused). It is back in the composer.`
- An error of the system or a library never stands alone, and its number (`(os error 111)`) is not shown.
- Counts agree with their noun (`1 skill`, `2 skills`, never `skill(s)`), and carry separators (`75,000 bytes`). Sizes are in the unit a person reads (`118 KB`, `10 MB`).
- Paths that may be long stand on a row of their own (`/export`, `/artifacts download`), printed exactly as they are: nothing in one is markdown.
- What the client is about to do is said as it will be, and what it cannot know is not claimed (`it may still be queued`).

**A notice too long for the bar.** The bar has 60 cells for a notice, `Warning: ` included. One that is cut there is also written to the transcript, whole, so what to do about it can be read. It stands under a reply that is still being written, and leaves that reply whole (D66, D89). It is written once: not again while it still shows, nor when it is the last thing written. The limit of that: two such notices that take turns are written each time, since neither is then the last. Before the thread is on screen it is one of the launch's notes. The bar's copy of an error the transcript already shows is not written a second time.

**The help texts** (`nym --help`), which open with what plain `nym` does and close with examples, the environment variables and where help is inside the session:

| Flag | Python client | Rust client |
| --- | --- | --- |
| `-c` | Resume the most recently updated thread | Open the most recently updated thread |
| `-r` | Resume a specific thread by ID prefix or title substring | Open a thread by id, start of the id, title or part of the title |
| `-m` | Send a single message, stream the response to stdout, and exit. Use '-' to read from stdin. | Send one message, print the reply and exit. `-` reads the message from standard input |
| `--export` | Export a thread to a file and exit (use with --format and --output) | Export a thread, named as for `-r`, to a file and exit |
| `-o` | Output file path for --export (default: auto-generated) | Write the export here; the extension sets the format, `-` is standard output |
| `--format` | Output format for oneshot (plain\|json) or --export (json\|md\|jsonl) | Set the output format. With `-m`: plain (default) or json. With `--export`: json (default), md or jsonl |
| `--api-url` | Nymeria API URL for API transport mode | Connect to the backend at this address |
| `--api-key` | Nymeria API key for API transport mode | Sign in with this token |
| `--user-id` | User ID for CLI requests (default: default) | Act as this user (admin tokens only) |
| `--root` | Project root (where this install's config.env or .env and data live) for this command, ... | Read the address and token from the install in this directory |
| `--no-animation` | Disable spinner/status animation in CLI renderers | Turn off the spinner |
| `--ascii` | Prefer ASCII-only CLI output in renderers | Draw with ASCII characters only |
| `--color` | Color output policy for future CLI renderers (default: auto) | Choose when to use color |

`--force`, and what stands under the flags, have no counterpart there.

**What stays the Python client's.** Lines the shared corpus compares (`conformance/cli/`): how a turn's end, a tool, a compaction or a refusal reads in the transcript, what is said when queued messages come back or a stop is asked, and a form's default key row. Also the words of the server, which are shown as they come: its commands' output, its forms, and its command descriptions.

## Why

The first screens and the errors are read by somebody who does not know the code. Two words for one thing read as two things, and advice cut off at the bar's edge is no advice. Copying the older wording line by line would have kept both, and neither client's users move between them sentence by sentence.
