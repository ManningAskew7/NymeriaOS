# Parity matrix: the Python terminal client against `nym`

One row per behavior of the Python client (`Nymeria/nymeria/triggers/cli/`), judged against the Rust client in this directory's crates, as of main at `c871314e`. The parity gate (`Nymeria/docs/private/plans/rust-cli-port/PLAN.md` section 9.3) is "no `gap` rows".

- **`same`**: `nym` does it the same way. Evidence is a test (`path::function`, paths under `nymeria-cli/crates/`), a shared fixture under `conformance/cli/`, or "read in code" naming the Rust file where no test exists.
- **`deviation`**: differs on purpose. `Dnn` is the file in `deviations/` (register: `README.md`).
- **`gap`**: Python does it and `nym` does not, does it wrongly, or does it differently with no deviation file. The evidence says where it is filed: a backlog number (`Nymeria/docs/private/plans/backlog/`) or `unfiled`. A difference with no deviation file stays a gap until a file records it or the code changes. Where the behavior a row names holds and only a detail differs (wording, the stream a message goes to), the row is `same` and the detail is listed under [Differences with no deviation file](#differences-with-no-deviation-file).
- **`dropped`**: deliberately not carried over, with the reason and where the decision is recorded.

Shorthand in the evidence column: "differential" is `nym-core/tests/differential.rs::random_streams_reduce_as_the_python_client_reduces_them` (generated streams reduced by both clients' reducers); "fixture `name`" is a case of `conformance/cli/commands/exchanges.json` (section 5) or a file in `conformance/cli/forms/fixtures/` (section 8); "vector `name`" is a case of `conformance/cli/attachments/parse.json`; `snapshots__*` and `transcript_snapshots__*` are reviewed snapshots in `nym-render/tests/snapshots/`. Python paths are relative to `Nymeria/nymeria/triggers/cli/` unless rooted. The rows were seeded from the four inventories in `Nymeria/docs/private/plans/rust-cli-port/` and checked against the Python code, which won where they disagree (commit `6b5fc20b` made six of the Python client's endpoint wrappers server commands).

## Counts

| Section | same | deviation | gap | dropped | Rows |
| --- | --- | --- | --- | --- | --- |
| [1. Launch flags and environment variables](#1-launch-flags-and-environment-variables) | 21 | 10 | 13 | 4 | 48 |
| [2. Modes](#2-modes) | 17 | 9 | 4 | 1 | 31 |
| [3. Connection, sign-in and accounts](#3-connection-sign-in-and-accounts) | 15 | 8 | 4 | 0 | 27 |
| [4. The client's own commands](#4-the-clients-own-commands) | 13 | 30 | 2 | 0 | 45 |
| [5. Server commands](#5-server-commands) | 10 | 13 | 7 | 1 | 31 |
| [6. Key bindings](#6-key-bindings) | 19 | 13 | 7 | 0 | 39 |
| [7. Slash menu and completion](#7-slash-menu-and-completion) | 17 | 14 | 0 | 0 | 31 |
| [8. Forms](#8-forms) | 31 | 13 | 3 | 0 | 47 |
| [9. Chat stream event types](#9-chat-stream-event-types) | 44 | 13 | 1 | 0 | 58 |
| [10. Account feed event types](#10-account-feed-event-types) | 10 | 13 | 0 | 0 | 23 |
| [11. Rendering](#11-rendering) | 43 | 24 | 5 | 2 | 74 |
| [12. The status bar](#12-the-status-bar) | 26 | 6 | 4 | 2 | 38 |
| [13. Messages during a turn](#13-messages-during-a-turn) | 17 | 9 | 1 | 0 | 27 |
| [14. Attachments](#14-attachments) | 11 | 11 | 0 | 0 | 22 |
| [15. Background turns and prompts](#15-background-turns-and-prompts) | 6 | 18 | 1 | 0 | 25 |
| [16. cli.json and files](#16-clijson-and-files) | 14 | 8 | 3 | 0 | 25 |
| [17. Lifecycle](#17-lifecycle) | 3 | 14 | 2 | 0 | 19 |
| [18. Terminal handling](#18-terminal-handling) | 6 | 5 | 3 | 3 | 17 |
| [19. Platforms](#19-platforms) | 2 | 6 | 3 | 1 | 12 |
| **Total** | **325** | **237** | **63** | **14** | **639** |

Closing sections: [Gap index](#gap-index), [Differences with no deviation file](#differences-with-no-deviation-file), [Expected behaviors with no test](#expected-behaviors-with-no-test), [Not established](#not-established), [Register notes](#register-notes).

## 1. Launch flags and environment variables

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| LF01 | Positional `thread_ref` words open a thread (deprecated) | deviation | D65; a positional word is a usage error in `nym-cli/src/args.rs` (no positional declared) |
| LF02 | The positional word `list` lists threads and exits | deviation | D65 (`list` is a subcommand); `nym-cli/src/args.rs::connection_flags_reach_the_resolver_before_or_after_a_subcommand` |
| LF03 | `--thread`, `--thread-id`, `-t` name a thread (deprecated) | deviation | D65; `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` (`-t`) |
| LF04 | `-c`/`--continue` opens the most recently updated thread | same | `nym-cli/src/args.rs::continue_and_resume_exclude_each_other`, `nym-cli/tests/session_pty.rs::continue_opens_the_most_recent_thread_and_ctrl_c_does_not_leave` |
| LF05 | `-r`/`--resume ID_OR_TITLE` opens a named thread | same | `nym-cli/src/args.rs::one_shot_takes_any_text_including_a_dash_and_a_leading_hyphen`, `nym-cli/tests/session_pty.rs::resuming_a_thread_shows_the_welcome_its_history_and_a_status_bar_until_quit` |
| LF06 | `-c` together with `-r` is accepted and `-c` wins (app.py:549) | gap | unfiled; difference with no deviation file: a usage error, exit 2, `nym-cli/src/args.rs::continue_and_resume_exclude_each_other` |
| LF07 | `--transport api\|local\|auto`, `--fat`, `--thin` pick the engine | deviation | D65, D19; `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` (`--fat`, `--thin`; `--transport` is refused as unknown, untested) |
| LF08 | `--keep-db-backend` (fat mode) | dropped | Fat mode is out of scope (D19); PLAN.md 4.14 lists it dropped; `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` |
| LF09 | `--renderer rich\|plain\|auto` | dropped | One renderer; PLAN.md 4.14 (dropped) and 13 (renderer paths not ported); unknown to `nym-cli/src/args.rs`, untested |
| LF10 | `--rich-scroll-region`, `--no-rich-scroll-region` | dropped | No scroll regions (nymeria-cli/CLAUDE.md rule); PLAN.md 4.14; `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` |
| LF11 | `--api-url URL` beats every other address source | same | `nym-cli/src/config.rs::flags_beat_everything` |
| LF12 | `--api-key TOKEN` beats every other token source | same | `nym-cli/src/config.rs::flags_beat_everything` |
| LF13 | `--user-id ID` names the user to act as (default `default`) | same | `nym-cli/src/config.rs::flags_beat_everything`, `nym-cli/src/connect.rs::a_named_user_is_acted_as_and_the_default_one_is_not` (header rule: D45) |
| LF14 | `-m TEXT`; `-m -` reads stdin; a value may start with `-` | same | `nym-cli/src/args.rs::one_shot_takes_any_text_including_a_dash_and_a_leading_hyphen` |
| LF15 | `--format plain\|json` shapes the one-shot output | same | `nym-cli/tests/modes.rs::every_corpus_stream_prints_the_python_clients_plain_output`, `nym-cli/tests/modes.rs::every_corpus_stream_prints_the_python_clients_json_lines_then_a_done` |
| LF16 | `--format md\|jsonl` with `-m` falls back to plain (app.py:293-295) | gap | unfiled; difference with no deviation file: a usage error, `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` |
| LF17 | `--format` without `-m` is accepted (it serves `--export`) | deviation | D65; `nym-cli/src/args.rs::a_format_without_a_message_is_refused` |
| LF18 | `--export THREAD_ID` writes a thread to a file and exits, 0 or 1 (run.py:700-736) | gap | unfiled; PLAN.md 4.14 keeps the flag (`nym --export <thread>`), `nym-cli/src/args.rs` has none; the in-session `/export` exists (D104, D126) |
| LF19 | `--output`/`-o PATH` names the `--export` file | gap | unfiled; not built, as LF18 |
| LF20 | `--no-animation` stops the spinner | same | `nym-cli/src/chat/model/tests.rs::a_session_at_rest_has_nothing_to_wake_for` |
| LF21 | `--ascii` uses ASCII glyphs only | same | `nym-cli/src/look.rs::the_flags_override_what_the_terminal_announced` |
| LF22 | `--color auto\|always\|never` | same | `nym-cli/src/look.rs::the_flags_override_what_the_terminal_announced`, `nym-cli/src/args.rs::unknown_values_and_dropped_flags_are_errors` |
| LF23 | Global `--root DIR` (before `cli` only) names the install: env files, data dir, no discovery | deviation | D26 (no upward search), D21 (no data dir); `nym-cli/src/args.rs::connection_flags_reach_the_resolver_before_or_after_a_subcommand`, `nym-cli/src/config.rs::install_root_order` |
| LF24 | Global `--log-level`/`-l` sets the level of `logs/cli.log` | gap | unfiled; no flag and no log file (FL19); the Python client sets its own logger to CRITICAL anyway (run.py:659) |
| LF25 | `nymeria --version` prints the version and exits 0 | same | `nym-cli/src/args.rs::version_and_help_are_handled_by_the_parser` (`nym <version>`) |
| LF26 | `list` with `-c` or `-r` lists and ignores them; `-m` with `list` sends and ignores `list` | gap | unfiled; difference with no deviation file: a usage error, exit 2, `nym-cli/src/args.rs::a_thread_or_a_message_given_with_a_subcommand_is_an_error_not_dropped` |
| LF27 | `NYMERIA_PROJECT_ROOT` names the root; without it, discovery walks up from the working directory | deviation | D26; `nym-cli/src/config.rs::install_root_order` |
| LF28 | `NYMERIA_API_URL` names the backend after `--api-url` | same | `nym-cli/src/config.rs::the_shell_beats_an_env_file`, `nym-cli/src/config.rs::flags_beat_everything` |
| LF29 | Token variables tried in order: `NYMERIA_CLI_API_KEY`, `NYMERIA_SERVICE_TOKEN`, `NYMERIA_API_KEY` | same | `nym-cli/src/config.rs::token_variables_are_tried_in_order_across_shell_and_files` |
| LF30 | `API_PORT` sets the default address's port; a non-number is ignored | same | `nym-cli/src/config.rs::the_default_url_uses_the_installs_port`, `nym-cli/src/config.rs::a_port_that_is_not_a_number_is_ignored` |
| LF31 | Blank values count as unset | same | `nym-cli/src/config.rs::blank_values_count_as_unset` |
| LF32 | The root's `.env`, `config.env`, `.env.docker` are loaded whole into the environment, a file beating the shell | deviation | D44; `nym-cli/src/config.rs::only_connection_keys_are_taken_from_env_files`, `nym-cli/src/config.rs::a_later_env_file_wins_and_a_blank_never_replaces_a_value`, `nym-cli/src/config.rs::dotenv_grammar` |
| LF33 | `NYMERIA_DATA_DIR` moves `cli_history` and `logs/` | deviation | D21 (history beside `cli.json`, not read); no log file (FL19) |
| LF34 | `NYMERIA_CLI_CONFIG` moves `cli.json` (`~` expanded) | same | `nym-cli/src/config.rs::cli_config_path_order` |
| LF35 | `NYMERIA_CLI_LOCAL_LOGIN=0\|false\|no\|off` turns local sign-in off (local_login.py:169) | deviation | D20: honored by `nymeria cli-token` (token_helper.py:104-108), so `nym` runs it once and says its refusal; `nym-cli/src/connect.rs::the_commands_refusals_are_said_and_no_login_is_saved` |
| LF36 | `NYMERIA_CLI_RICH_SCROLL_REGION` toggles the scroll-region footer | dropped | No scroll regions; PLAN.md 4.14 drops the matching flag; not read |
| LF37 | `NYMERIA_CLI_SYNC_OUTPUT` on, off (`0`, `false`, `no`, `off`) or auto decides idle repaints by a DECRQM probe (capabilities.py:411-428) | gap | unfiled; difference with no deviation file: frames are always bracketed and only `0` turns that off (the probe's drop: TH08), `nym-term/src/caps.rs::synchronized_output_can_be_switched_off` |
| LF38 | `NYMERIA_CLI_ANIMATION=0\|false\|no\|off` stops animation (capabilities.py:612) | gap | unfiled; not read, only `--no-animation` |
| LF39 | `NYMERIA_HEADER_TIMEOUT` bounds the startup header fetch, 5 s (header.py:23) | gap | unfiled; not read; D46's plain request bounds apply and nothing waits on it (D71) |
| LF40 | `NO_COLOR` turns color off | same | `nym-term/src/caps.rs::no_color_beats_every_other_color_signal` |
| LF41 | `NO_COLOR` counts even when empty, `FORCE_COLOR` beats it, and it also stops animation (capabilities.py:147, 192-200, 636) | gap | unfiled; difference with no deviation file: an empty `NO_COLOR` is unset, `NO_COLOR` beats `FORCE_COLOR`, the spinner stays; `nym-term/src/caps.rs::no_color_beats_every_other_color_signal` |
| LF42 | `FORCE_COLOR` 1, 2, 3 give 16, 256, 24-bit color; 0 or false none | same | `nym-term/src/caps.rs::force_color_levels_follow_the_convention` |
| LF43 | `CLICOLOR_FORCE` forces color like `FORCE_COLOR` (capabilities.py:148-150, 669) | gap | unfiled; not read in `nym-term/src/caps.rs` |
| LF44 | `COLORTERM=truecolor\|24bit` gives 24-bit color | same | `nym-term/src/caps.rs::color_depth_follows_colorterm_term_and_force_color` |
| LF45 | Without `COLORTERM`, depth from `TERM` alone (`-direct`, `256color`, known families 16, else none) | gap | unfiled; difference with no deviation file: known terminal programs get 24-bit and any other `TERM` 16, `nym-term/src/caps.rs::color_depth_follows_colorterm_term_and_force_color` |
| LF46 | `TERM=dumb` means no color (its mode: MD03) | same | `nym-term/src/caps.rs::no_color_beats_every_other_color_signal` |
| LF47 | Unicode from the stdout encoding, then `LC_ALL`, `LC_CTYPE`, `LANG` (capabilities.py:713-722) | gap | unfiled; difference with no deviation file: locale variables only, so `LANG=C` gives ASCII where Python's UTF-8 stdout does not, `nym-term/src/caps.rs::locale_decides_unicode_and_ssh_marks_remote` |
| LF48 | `VISUAL`, then `EDITOR` pick the external editor (prompt_toolkit `open_in_editor`) | same | `nym-cli/src/chat/editor.rs::visual_wins_over_editor_and_blank_settings_do_not_count` (fallback: KB08) |

## 2. Modes

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| MD01 | On a terminal, the interactive session: welcome, transcript, composer, status bar | same | `nym-cli/tests/session_pty.rs::a_bare_launch_connects_shows_the_welcome_and_asks_only_who_it_is`, `nym-cli/tests/session_pty.rs::the_welcome_names_the_backend_address_also_on_this_machine` |
| MD02 | Stdin or stdout not a terminal: the plain REPL reads lines and prints plain text | dropped | Renderer paths not ported, PLAN.md 4.14 (`--renderer`) and 13; `nym` says it needs a terminal, names `-m`, exits 1: `nym-cli/tests/session_pty.rs::with_its_output_piped_or_its_input_not_a_terminal_it_says_so`, `nym-cli/tests/session_pty.rs::with_its_output_sent_to_a_file_it_says_so_and_draws_nothing_there` |
| MD03 | `TERM` empty or `dumb` on a terminal: `auto` picks the plain REPL (capabilities.py:268-269) | gap | unfiled; the full engine runs (raw mode, cursor moves) with color and scrollback clearing off, `nym-term/src/caps.rs::scrollback_clearing_is_assumed_except_where_known_missing` |
| MD04 | `CI` set on a terminal: `auto` picks the plain REPL (capabilities.py:146, 270-271) | gap | unfiled; `CI` is read nowhere in `nymeria-cli/crates` |
| MD05 | `list` forwards `/thread list` and shows it through the command renderer | deviation | D63; `nym-cli/tests/modes.rs::list_prints_the_servers_layout_and_exits_zero` |
| MD06 | `list` exits 0 whether or not the listing worked | deviation | D63, D17; `nym-cli/tests/modes.rs::list_says_so_when_nothing_answers_and_when_the_command_fails`, `nym-cli/tests/modes.rs::list_with_a_rejected_token_exits_one_with_the_servers_reason` |
| MD07 | `list` into a closed pipe ends in an unhandled broken-pipe error | gap | unfiled; difference with no deviation file (D62 says it for `-m` only): quiet exit 141, `nym-cli/tests/modes.rs::a_reader_that_went_away_ends_list_quietly_with_the_shell_status_for_it` |
| MD08 | `list` without a token signs in locally first | same | `nym-cli/tests/modes.rs::list_without_a_token_signs_in_locally` |
| MD09 | One-shot plain: the reply on stdout, the rest on stderr | same | `nym-cli/tests/modes.rs::every_corpus_stream_prints_the_python_clients_plain_output`, `nym-core/tests/oneshot.rs::every_fixture_writes_what_the_python_client_writes_in_plain_format` |
| MD10 | One-shot plain stderr lines: `[thinking]`, `> tool`, `< tool (status) preview`, `[dispatched]`, `Error:` | same | `nym-core/tests/oneshot.rs::plain_stderr_lines_follow_oneshot_py` |
| MD11 | One-shot plain output is written as the server sent it | deviation | D53; `nym-core/tests/oneshot.rs::plain_output_is_cleaned_where_json_output_is_raw` |
| MD12 | One-shot JSON: one object per line on stdout in `rendering/oneshot.py`'s shapes, not always ending in `done` | deviation | D49; `nym-core/tests/oneshot.rs::every_fixture_prints_what_the_python_client_prints_then_a_done` |
| MD13 | `-m -` reads all of stdin, stripped | same | `nym-cli/tests/modes.rs::the_message_goes_to_the_resumed_thread_from_standard_input_trimmed` |
| MD14 | An empty message: `Error: empty message`, exit 1, nothing sent | same | `nym-cli/tests/modes.rs::an_empty_message_is_an_error_and_nothing_is_asked` |
| MD15 | A one-shot that cannot connect: `Error: <notice>`, exit 1, no waiting | same | read in code: `nym-cli/src/oneshot.rs` (`run`, the setup block) (no test); wording differs |
| MD16 | A one-shot that signed in locally says so on stderr only | same | `nym-cli/tests/modes.rs::a_one_shot_without_a_token_signs_in_locally_and_keeps_stdout_for_the_reply` |
| MD17 | `-m` with `-r` or `-c` resolves first; a miss prints the error and exits 1 | same | `nym-cli/tests/modes.rs::a_thread_that_does_not_resolve_ends_the_run_before_anything_is_sent` (stream: Differences) |
| MD18 | A one-shot to a new thread claims it best effort and sends even when the claim fails | deviation | D18; `nym-cli/tests/modes.rs::a_message_without_a_thread_claims_a_new_one_then_sends_to_it`, `nym-cli/tests/modes.rs::a_new_thread_that_cannot_be_claimed_is_never_sent_to` |
| MD19 | A one-shot stream lost mid-turn may adopt another turn (#737 defect 9) | deviation | D62, D67, D68; `nym-cli/tests/modes.rs::a_stream_cut_mid_turn_is_rejoined_and_the_reply_printed_once` |
| MD20 | `-r` rules: exact id, unique id prefix, exact title, unique case-folded title substring; the first rule that matches decides | same | `nym-cli/src/threads.rs::an_exact_id_wins_even_when_it_is_also_a_prefix_or_a_title_word`, `nym-cli/src/threads.rs::an_ambiguous_prefix_is_not_rescued_by_a_title_match`, `nym-cli/src/threads.rs::a_title_substring_matches_without_regard_to_case`, `nym-cli/src/threads.rs::whitespace_in_the_reference_is_collapsed` |
| MD21 | Ambiguity: `Ambiguous: N threads match 'ref': <id> <title>, ...`, five at most | same | `nym-cli/src/threads.rs::an_ambiguity_names_at_most_five_candidates_but_counts_all` |
| MD22 | A miss: `No thread matching 'ref'.` | same | `nym-cli/src/threads.rs::nothing_matching_and_blank_references_are_missing`, `nym-cli/tests/session_pty.rs::a_thread_that_does_not_resolve_ends_the_launch_with_the_reason` |
| MD23 | An interactive `-r` or `-c` that does not resolve prints the error and exits 0 | deviation | D17; `nym-cli/tests/session_pty.rs::a_thread_that_does_not_resolve_ends_the_launch_with_the_reason` (exit 1) |
| MD24 | A failed thread listing: `Cannot open thread 'ref': ...` or `Cannot continue: ...` | same | read in code: `nym-cli/src/app.rs` (`target`) (no test) |
| MD25 | `-c` takes the highest `updated_at`, else `created_at`; the first listed among equals | same | `nym-cli/src/threads.rs::continue_picks_the_latest_update_falling_back_to_creation`, `nym-cli/src/threads.rs::continue_with_equal_stamps_takes_the_first_listed` |
| MD26 | `-c` with no threads: `No threads found to continue.` | same | `nym-cli/src/threads.rs::continue_without_threads_says_so` |
| MD27 | A resumed thread's history is replayed above the prompt | same | `nym-cli/tests/session_pty.rs::resuming_a_thread_shows_the_welcome_its_history_and_a_status_bar_until_quit` (how it reads: D50) |
| MD28 | A history that cannot be loaded prints one warning and the session goes on (app.py:1271-1280) | gap | unfiled; difference with no deviation file: the launch ends, exit 1, `nym-cli/tests/session_pty.rs::a_history_that_cannot_be_read_ends_the_launch_with_the_reason` |
| MD29 | Thread facts the header cannot read do not stop the session | same | `nym-cli/tests/session_pty.rs::an_overview_that_cannot_be_read_is_a_warning_not_the_end` |
| MD30 | A bare launch claims a new thread (eight hex digits) before anything is sent | deviation | D18; `nym-cli/src/threads.rs::a_new_id_is_eight_hex_digits_and_differs_each_time`, `nym-cli/tests/chat_pty.rs::a_new_thread_is_claimed_before_its_first_message` |
| MD31 | The prompt appears once connected or given up; a message sent while disconnected is refused | deviation | D71; `nym-cli/tests/chat_pty.rs::the_composer_is_there_before_the_backend_answers_and_early_messages_go_out_in_order` |

## 3. Connection, sign-in and accounts

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| CN01 | Address: `--api-url`, `NYMERIA_API_URL`, saved login, `http://localhost:<API_PORT>`, else `:8000`; trailing `/` dropped | same | `nym-cli/src/config.rs::flags_beat_everything`, `nym-cli/src/config.rs::a_saved_login_beats_the_default_and_is_not_explicit`, `nym-cli/src/config.rs::the_default_url_uses_the_installs_port` |
| CN02 | Token: `--api-key`, the first token variable, the saved login, else none | same | `nym-cli/src/config.rs::token_variables_are_tried_in_order_across_shell_and_files` |
| CN03 | User: an explicit `--user-id`, the saved login's user, else `default` | same | `nym-cli/src/config.rs::a_saved_login_beats_the_default_and_is_not_explicit`, `nym-cli/src/config.rs::flags_beat_everything` |
| CN04 | The saved token goes to whatever address a flag or the environment names | same | read in code: `nym-cli/src/config.rs` (`resolve`) (no test); open in both clients as #741 |
| CN05 | `GET /health`, then `GET /me`, in sequence | same | `nym-cli/src/connect.rs::a_backend_that_accepts_the_token_is_live_with_its_identity` |
| CN06 | `X-Nymeria-Act-As` on every call, `default` included; no client id, no user agent | deviation | D45; `nym-protocol/tests/client.rs::every_request_carries_token_client_id_user_agent_and_act_as`, `nym-cli/src/connect.rs::a_named_user_is_acted_as_and_the_default_one_is_not` |
| CN07 | `/health` is checked for `ok` only, no version | deviation | D48; `nym-protocol/tests/client.rs::health_returns_the_version_and_an_older_backend_gives_one_warning`, `nym-cli/tests/session_pty.rs::an_old_backend_is_shown_with_one_warning_above_the_thread` |
| CN08 | The address is used as given: user info allowed, a loopback backend may go through the environment's proxy | deviation | D64; `nym-protocol/tests/client.rs::a_base_url_with_a_user_or_password_is_refused_without_echoing_it`, `nym-protocol/tests/client.rs::a_loopback_backend_is_reached_without_the_environment_proxy`, `nym-cli/src/connect.rs::an_address_that_cannot_be_used_is_refused_before_any_request` |
| CN09 | No token and no local sign-in: the session starts disconnected and says how to sign in | same | `nym-cli/src/connect.rs::without_a_token_nothing_is_asked_and_the_launch_is_stuck`, `nym-cli/tests/session_pty.rs::without_a_login_or_a_way_to_get_one_it_says_how_to_sign_in_and_stays` (advice copy: Differences) |
| CN10 | A saved or default address that does not answer (also 5xx, 429, still starting): start disconnected, reconnect silently | same | `nym-cli/tests/session_pty.rs::a_saved_login_whose_backend_is_down_waits_and_connects_when_it_appears`, `nym-cli/src/connect.rs::a_backend_that_is_still_coming_up_is_waited_for`, `nym-cli/tests/chat_pty.rs::a_session_waiting_for_its_backend_writes_nothing_between_retries` |
| CN11 | The silent reconnect polls every 3 s (repl_runtime.py:166) | gap | unfiled; difference with no deviation file: every 2 s (`nym-cli/src/chat/loader.rs` `RETRY_EVERY`), recorded only in m1-results.md section 3 |
| CN12 | An address from a flag or the environment that does not answer: `Error:` and the launch ends, exit 0 | deviation | D17; `nym-cli/src/connect.rs::a_silent_address_is_retried_only_when_nobody_chose_it_explicitly`, `nym-cli/src/connect.rs::an_address_named_for_this_run_whose_backend_goes_away_ends_the_launch` |
| CN13 | A token from the environment (shell or env file) refused with 401: a disconnected session naming the variable and its file (api.py:1117-1129) | deviation | D17; `nym-cli/src/connect.rs::a_refused_token_names_where_it_came_from_and_never_the_token` (ends, exit 1) |
| CN14 | A `--api-key` token refused with 401: the reason, then the launch ends, exit 0 | deviation | D17; `nym-cli/tests/session_pty.rs::an_explicit_token_the_backend_refuses_ends_the_launch_with_the_servers_reason` |
| CN15 | A saved token refused with 401 by its remote backend: disconnected, no retry, says how to get a new token | same | `nym-cli/src/connect.rs::a_refused_token_names_where_it_came_from_and_never_the_token` (wording differs) |
| CN16 | The saved token refused with 401 at an address from the environment: disconnected (api.py:1163-1171) | same | read in code: `nym-cli/src/connect.rs` (`rejected_problem`: a saved token is `Stuck`) (no test) |
| CN17 | A 403 at `/me` is not treated as a bad token: saved login `<message> Run /login to reconnect.`, explicit setting the error | gap | unfiled; difference with no deviation file: 401 and 403 both read as a refused token (`nym-protocol/src/error.rs` `is_auth`), advice is to replace it; no test |
| CN18 | Errors name the flag, variable or env file a value came from, never the token | same | `nym-cli/src/connect.rs::a_refused_token_names_where_it_came_from_and_never_the_token`, `nym-cli/src/config.rs::an_env_file_beats_the_saved_login_and_names_its_file` |
| CN19 | Connected with a value from an env file: one startup notice naming the file (api.py:980-996) | gap | unfiled; a source is named only in errors |
| CN20 | After a failed connection at startup, `/login` or `/reconnect`, a hint at a backend answering at another loopback address (`suggest_reachable_backend`, `transport/api.py:1325`, called at `:1181` and `commands/connection.py:282`) | gap | unfiled (listed only in parity/README.md Open gaps, milestone 3) |
| CN21 | A tokenless launch at a loopback address signs itself in, in process (mint, present, confirm, revoke older) | deviation | D20; `nym-cli/src/connect.rs::without_a_token_a_local_backend_is_signed_in_to_and_the_login_saved`, `nym-cli/src/connect.rs::the_install_root_of_the_launch_is_passed_on`, `nym-cli/tests/session_pty.rs::without_a_token_a_backend_on_this_machine_is_signed_in_to_through_the_install` |
| CN22 | Local sign-in only for loopback, never after `/logout`, never instead of a configured token | same | `nym-cli/src/connect.rs::a_backend_that_is_not_on_this_machine_is_never_signed_in_to_this_way`, `nym-cli/src/connect.rs::a_signed_out_profile_is_not_signed_back_in`, `nym-cli/src/connect.rs::a_configured_token_is_never_replaced_by_a_local_sign_in` (loopback set: D101) |
| CN23 | A local backend that is down is waited for, then signed in to | same | `nym-cli/src/connect.rs::a_local_backend_that_is_down_is_waited_for_without_running_the_command` |
| CN24 | A saved local token its backend refuses is replaced once, and said | same | `nym-cli/src/connect.rs::a_saved_token_its_own_backend_refuses_is_replaced_once_and_said` |
| CN25 | A token another terminal saved meanwhile is used, none minted | same | `nym-cli/src/connect.rs::a_login_another_terminal_saved_meanwhile_is_used_and_none_is_minted` |
| CN26 | One notice after a local sign-in, plus why a save failed | same | `nym-cli/src/connect.rs::a_login_that_cannot_be_saved_still_connects_and_says_so` (wording: Differences) |
| CN27 | A sign-in in flight is part of the client process | deviation | D20 (own process group, never killed); `nym-cli/src/connect.rs::the_command_runs_in_a_process_group_of_its_own` |

## 4. The client's own commands

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| OC01 | `/help` lists every command of the local registry by category, in Python's own descriptions | deviation | D04 |
| OC02 | `/help <query>` filters names, descriptions and categories by substring | deviation | D04 (`/help <command>` is the server's card, or this client's for its own) |
| OC03 | `/help` with no connection still lists every command (the catalog is read in process) | gap | unfiled; no deviation file: with no connection `/help` shows the keys only (`nym-cli/src/chat/model/commands.rs:279-298`; read in code, no test) |
| OC04 | `/h` runs `/help` | same | `nym-core/tests/command_route.rs::every_owned_command_routes_to_itself_under_every_spelling`; fixture `conformance/cli/commands/exchanges.json` `owned-help` |
| OC05 | `/cls` resets the view and repaints from the top; scrollback kept | deviation | D73 |
| OC06 | `/exit`, `/quit`, `/q` at rest leave the client | same | `nym-cli/src/chat/model/tests.rs::leaving_words_and_keys` |
| OC07 | `/exit` and `/cls` ignore words after them (`/exit now` leaves) | gap | unfiled; no deviation file: words after `/exit`, `/cls` or `/redraw` are a usage error and the text stays, `nym-cli/src/chat/model/tests.rs::a_leaving_command_with_words_after_it_does_not_leave` |
| OC08 | Bare `exit`, `quit`, `q` (any case) leave; a message that only starts with one is a message | same | `nym-cli/src/chat/model/tests.rs::leaving_words_and_keys` |
| OC09 | Bare `clear` resets the session view and redraws the header; scrollback kept | deviation | D73 |
| OC10 | Bare `help` runs `/help` | deviation | D97 |
| OC11 | `/theme show` lists the slots as `cli.json` holds them, read each time | deviation | D98 |
| OC12 | `/theme preset default`, `set <slot> <#RRGGBB>`, `reset [slot]`: slot and color checked, `default` the only preset | same | `nym-cli/src/chat/model/tests/own.rs::a_bad_theme_argument_changes_nothing_and_says_what_is_valid`, `::theme_resets_and_the_preset_say_what_they_did` |
| OC13 | A look change (`/theme`, `/toolicon`, `/statusbar`) writes its whole section from memory, over a file it cannot read | deviation | D98 |
| OC14 | `/toolicon` and `/toolicon show`: the icon, five suggestions, read from the file | deviation | D98 (same text: `nym-cli/src/chat/model/tests/own.rs::the_tool_icon_shows_sets_and_resets`) |
| OC15 | `/toolicon set <glyph>` and bare `/toolicon <glyph>`; one codepoint of one cell | same | `nym-cli/src/chat/model/tests/own.rs::the_tool_icon_shows_sets_and_resets`, `::a_tool_icon_that_is_not_one_cell_is_refused` |
| OC16 | `/toolicon reset` | same | `nym-cli/src/chat/model/tests/own.rs::the_tool_icon_shows_sets_and_resets` |
| OC17 | `/statusbar show` lists the layout as the file holds it | deviation | D98 |
| OC18 | `/statusbar set <top\|under\|turn> <segment...>`: `off` hides, the top bar cannot be hidden, quotes group a segment | same | `nym-cli/src/chat/model/tests/own.rs::the_status_bars_are_set_as_the_python_client_sets_them`, `::a_bad_status_bar_argument_changes_nothing` |
| OC19 | An unknown word after a `script:` or `text:` segment is named as a segment of its own | deviation | D151 |
| OC20 | `/statusbar reset [bar]` | same | `nym-cli/src/chat/model/tests/own.rs::the_status_bars_are_set_as_the_python_client_sets_them` |
| OC21 | `/copy [N\|code]`: the Nth reply back or its code blocks; out of range and bad words refused | same | `nym-cli/src/chat/model/tests/own.rs::copy_picks_a_reply_by_number_or_its_code_blocks`, `::copy_has_nothing_to_send_without_a_reply_or_its_text` |
| OC22 | `/copy` runs `pbcopy`, `xclip`, `xsel` or `wl-copy` where the client runs | deviation | D27 |
| OC23 | `/redraw` repaints the visible screen | deviation | D73 |
| OC24 | `/verbose on\|off\|status` in Python's words | deviation | D78 |
| OC25 | `/details [tool\|thinking\|artifact\|error] [ref]` | deviation | D99 |
| OC26 | `/details --full` and `--limit=N` (4000 by default, at least 100) | same | `nym-cli/src/chat/model/tests/own.rs::details_are_bounded_unless_asked_for_in_full` |
| OC27 | `/doctor terminal` lists the renderer's capability object | deviation | D105 |
| OC28 | `/doctor api` shows the connection label and `ok` or `failed` | deviation | D105 |
| OC29 | `/artifacts open <index-or-path>`, reading the history again when none is held | deviation | D103 |
| OC30 | `/artifacts download` (alias `get`) reports a download and writes nothing (#737 defect 2) | deviation | D103 |
| OC31 | `/login` (alias `/connect`) `[url] [--user-id]` prompts inline for the address and a secret token | deviation | D101 |
| OC32 | `/login` tries the saved token first on a loopback address; 401, 403 or 404 asks for one | deviation | D101 (the loopback set differs) |
| OC33 | `/login` swaps a token expiring within 7 days for a long-lived one, then saves; a save that fails after the swap leaves the new token live | deviation | D101; `nym-cli/src/login/tests.rs::a_swapped_token_is_kept_or_revoked_never_left_live`, `nym-cli/tests/link_pty.rs::a_typed_token_connects_and_is_kept_only_in_the_saved_login` |
| OC34 | `/reconnect` uses the saved login, else says to `/login` first | deviation | D101 |
| OC35 | `/logout` removes the active profile, writes over an unreadable `cli.json`, one fixed answer | deviation | D102 |
| OC36 | `/account switch <user-id>` (alias `su`, family alias `acct`) checks `/me` as that user | deviation | D101 |
| OC37 | `/login` and `/account switch` keep the thread id across a change of backend or identity (#737 defect 17) | deviation | D101 |
| OC38 | `/export [json\|md\|jsonl] [-o PATH] [--sanitize]` writes over any file, through a link, default mode | deviation | D104 |
| OC39 | Export name `nymeria-export-<id8>-<ts>.<ext>`; JSON, Markdown and JSONL as Python writes them; `--sanitize` | same | `nym-cli/src/export/tests.rs::the_default_name_and_title_are_pythons`, `::the_json_export_is_pythons_document_indented_as_python_indents_it`, `::the_markdown_export_labels_roles_and_tool_calls_as_python_does`, `::the_lines_export_is_one_python_dumps_per_message`, `::sanitize_replaces_long_or_listed_tool_output_only` |
| OC40 | `/export` takes its format from the first word only, JSON by default | deviation | D126 |
| OC41 | `/import <file>` claims an empty thread under the file's title and says the history was not replayed | same | `nym-cli/src/export/tests.rs::an_import_reads_the_title_and_counts_as_python_does`, `nym-cli/src/chat/model/tests/lane.rs::an_import_claims_a_thread_and_switches_to_it` |
| OC42 | `/import` reads a file of any size | deviation | D104 |
| OC43 | `/retry [prompt]` rewinds one step and sends the last message again, or the prompt | deviation | D124 |
| OC44 | `/undo` needs `--yes` or `-y`, else "Confirmation required for /undo ..." | deviation | D125 |
| OC45 | Own commands read their words shell-style; an unclosed quote answers `Could not parse command: ...` | same | `nym-core/src/command/words.rs::unclosed_quotes_and_a_trailing_backslash_are_errors`, `nym-cli/src/chat/model/tests/own.rs::a_bad_theme_argument_changes_nothing_and_says_what_is_valid` |

## 5. Server commands

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| SC01 | A first word the registry does not resolve is forwarded raw (less `--json` tokens) | same | `nym-core/tests/command_route.rs::server_commands_and_unknown_words_are_forwarded`; fixture `exchanges.json` `unknown-command` |
| SC02 | A catalog command is re-composed: shell split, the canonical path for an alias, words re-quoted (since `6b5fc20b`), single spaces | deviation | D01 |
| SC03 | An unbalanced quote (an apostrophe in prose) blocks the line locally: `Could not parse command` | deviation | D01; fixture `apostrophe` |
| SC04 | `--json` anywhere is stripped and the result printed as JSON | deviation | D02 |
| SC05 | Sent with `source=cli`, `actor=user`, `surface=cli`, `supports_forms`, the thread id and the act-as user | same | `nym-protocol/tests/commands.rs::every_recorded_line_is_sent_as_typed_and_its_answer_read`; fixture `exchanges.json` request bodies |
| SC06 | Before the first message the launch's thread id is sent | deviation | D97 |
| SC07 | Result markdown at its level; empty is `Done.` or `Command returned no output.` | same | `nym-cli/src/chat/model/tests/commands.rs::an_empty_result_says_done_or_that_there_was_no_output`, `::an_error_result_shows_as_an_error_and_the_session_goes_on` |
| SC08 | `**Done.**`, `**Error:**`, `**Warning:**` become glyphs; Rich draws the rest | deviation | D90 |
| SC09 | Output printed above the prompt, no echo of the line, nothing kept for a redraw | deviation | D89 |
| SC10 | Each line runs in a task of its own: commands side by side, results in the server's order | deviation | D94 |
| SC11 | `data.state` hints applied: model, reasoning, label; the refresh hints reload the header | deviation | D97 |
| SC12 | A `switch_thread` hint draws the new thread's history from the top | deviation | D95 |
| SC13 | `data.form` opens a form; the markdown prints too, or only the step notes when there are some | same | `nym-cli/src/chat/model/tests/commands.rs::a_chains_next_step_replaces_the_form_and_its_notes_are_the_output`, `nym-cli/tests/commands_pty.rs::a_form_filters_submits_its_line_and_closes_on_the_answer` |
| SC14 | A line the catalog marks `chat_stream` is sent as a chat message, as typed | same | `nym-core/tests/command_route.rs::a_chat_stream_command_is_a_chat_message_only_when_the_catalog_says_so`; fixture `chat-stream` |
| SC15 | A forwarded line the server answers as chat-stream is shown as an error (#737 defect 4) | deviation | D79 |
| SC16 | `/stop` as the first word (any case, any words after) stops locally | same | `nym-core/tests/command_route.rs::stop_is_local_in_any_spelling_of_its_first_word`; fixture `stop` |
| SC17 | An alias of `/stop` (the user's own included) is forwarded | deviation | D79 |
| SC18 | A 401 from a command gets the token copy (`<url> rejected the CLI token ... Run /login again`) | gap | unfiled |
| SC19 | A handler or transport fault is contained as `Command failed: <exc>` | deviation | D94 |
| SC20 | A command while disconnected answers `Not connected. Run /login ...` | deviation | D71, D102 |
| SC21 | `/model show` forwards (server command since `6b5fc20b`) | same | `nym-core/tests/command_route.rs::server_commands_and_unknown_words_are_forwarded` |
| SC22 | `/model set <id>` writes the thread's model (`PATCH /threads/{id}/config`) | gap | #590 (`nym` forwards it; the server's alias writes the global default for an admin); fixture `endpoint-wrapper` |
| SC23 | `/model available [provider]` lists a provider's models (`GET /models/available`) | gap | unfiled (no server spelling; `/model list` takes no provider) |
| SC24 | `/tools defaults [list\|add\|remove]` edits the default core toolset | gap | #745 (server spellings: `/tools list core`, `/tools enable\|disable <name> global`) |
| SC25 | `/tools defaults set\|reset` writes or clears the whole default list | gap | #745 |
| SC26 | `/tools search <query>` forwards (server command since `6b5fc20b`) | same | `nym-core/tests/command_route.rs::server_commands_and_unknown_words_are_forwarded` |
| SC27 | `/tools test <custom-id> [args]` calls the custom tool's test route | gap | #745 |
| SC28 | `/triggers create\|edit\|test` forward (server commands since `6b5fc20b`); conditions settable in neither client | same | `nym-core/tests/command_route.rs::server_commands_and_unknown_words_are_forwarded`; conditions: #745 |
| SC29 | `/mcp add` (alias `install`) posts an install the route now refuses without a `preview_token` | gap | #745 |
| SC30 | `/history` forwards to the server's alias of `/thread history` | same | `nym-core/tests/command_route.rs::server_commands_and_unknown_words_are_forwarded` |
| SC31 | Local handlers under roots the catalog claims (`/tools list\|enable\|disable`, `/triggers list ...`, `/mcp list ...`, `/memory`, `/skills`, `/activity`, `/context`, `/compact`, `/account tokens\|platforms`, `/doctor auth\|model`) | dropped | unreachable in Python too (backend wins the root, `Nymeria/nymeria/triggers/cli/commands/registry.py:108-152`); PLAN.md 4.12 |

## 6. Key bindings

Python sources: `Nymeria/nymeria/triggers/cli/input.py` (`ComposerController._build_key_bindings`, 657-842), `repl_runtime.py:2245-2274`, and the prompt_toolkit 3.0.52 defaults the client leaves live. Inventory: `Nymeria/docs/private/plans/rust-cli-port/inventory-rendering-input.md` 4.2 to 4.5.

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| KB01 | Enter sends the draft; a blank draft sends nothing and is cleared (`input.py:660-666`, `:416-418`) | same | `nym-core/src/composer/tests.rs::enter_submits_and_the_text_stays_until_the_app_finishes_the_submit`, `::enter_on_blank_text_submits_nothing_and_clears_it`; `nym-cli/src/chat/model/tests.rs::enter_sends_the_message_and_echoes_it` |
| KB02 | Enter after an unescaped trailing backslash (an odd run, after `rstrip`) turns the backslash into a line feed instead of sending (`input.py:432-444`, `:1133-1142`) | same | `nym-core/src/composer/tests.rs::enter_after_an_unescaped_backslash_inserts_a_newline_instead`, `::the_backslash_rule_skips_line_feeds_after_the_backslash_as_python_does` (a backslash that ends a paste: D29) |
| KB03 | Ctrl+J inserts a line feed (`input.py:668-670`) | same | `nym-core/src/composer/tests.rs::ctrl_j_inserts_a_newline`; `nym-core/src/composer/keymap.rs::enter_submits_and_every_modified_enter_inserts_a_newline` |
| KB04 | Shift+Enter (kitty `ESC[13;2u`, mapped to Ctrl+J at import) inserts a line feed (`input.py:55-57`) | same | `nym-core/src/composer/tests.rs::shift_enter_inserts_a_newline`; `nym-core/src/composer/keymap.rs::enter_submits_and_every_modified_enter_inserts_a_newline` (Ctrl+Enter too) |
| KB05 | Alt+Enter (Escape then Enter) inserts a line feed while no form is open (`input.py:672-679`) | same | `nym-core/src/composer/tests.rs::alt_enter_inserts_a_newline`; `nym-cli/src/chat/model/tests.rs::alt_enter_that_arrives_in_two_pieces_is_a_new_line_not_a_submit` (the 50 ms wait: D78) |
| KB06 | The Alt+Enter newline binding is off while a form is open (`input.py:676`) | deviation | D34 (Rust puts a line feed in the step's text, which the value drops: `nym-core/src/form/mod.rs` `one_line`; read in code, no session test). What Python does instead: Not established |
| KB07 | Ctrl+X Ctrl+E opens the draft in an external editor and its text replaces the draft (`input.py:838-840`, `:508-509`) | same | `nym-core/src/composer/keymap.rs::ctrl_x_ctrl_e_is_a_chord_and_a_broken_chord_maps_the_second_key`; `nym-core/src/composer/tests.rs::ctrl_x_ctrl_e_asks_for_the_editor_and_its_result_is_one_undo_step`; `nym-cli/src/chat/model/tests.rs::the_editor_key_asks_for_the_editor_and_its_text_becomes_the_draft`; `nym-cli/tests/chat_pty.rs::the_editor_gets_the_terminal_and_its_text_becomes_the_draft` |
| KB08 | With neither `$VISUAL` nor `$EDITOR` set, the editor is the first of `/usr/bin/editor`, `nano`, `pico`, `vi`, `emacs` that exists, and nothing opens on Windows (prompt_toolkit `buffer.py` `_open_file_in_editor`) | gap | unfiled. Rust runs `vi`, Notepad on Windows (`nym-cli/src/chat/editor.rs` `DEFAULT_EDITOR`; `nym-cli/src/chat/editor.rs::visual_wins_over_editor_and_blank_settings_do_not_count`) |
| KB09 | Ctrl+D leaves whatever the composer holds (`repl_runtime.py:2247-2250`) | deviation | D33 (and D16 during a turn) |
| KB10 | Ctrl+L clears the visible screen and replays the transcript, scrollback kept (`repl_runtime.py:2252-2254`) | deviation | D73 (`nym-core/src/composer/tests.rs::ctrl_l_asks_for_a_redraw`, `nym-cli/src/chat/model/tests.rs::clear_and_redraw`) |
| KB11 | Ctrl+C at rest clears the composer for good and never exits (`input.py:451-457`) | deviation | D39 |
| KB12 | Ctrl+C during a turn asks for a stop and keeps the draft; presses while the stop is in flight are swallowed (#11) (`input.py:451-455`) | same | `nym-core/src/composer/tests.rs::ctrl_c_during_a_turn_interrupts_and_keeps_the_text`; `nym-cli/src/chat/model/tests.rs::ctrl_c_during_a_turn_asks_to_stop_once`; `nym-cli/tests/chat_pty.rs::ctrl_c_asks_for_a_stop_once_and_what_was_sent_into_the_turn_comes_back_once` (a request only queued: D107) |
| KB13 | A lone Escape stops a running turn after the 0.5 s chord wait plus prompt_toolkit's own flush, about 1 s (`input.py:813-820`; `repl_runtime.py:161`, `:2274`) | deviation | D15 |
| KB14 | Escape or Ctrl+C with no turn running stops nothing (`input.py:459-471`) | same | `nym-cli/src/chat/model/tests.rs::escape_and_ctrl_c_stop_nothing_when_no_turn_runs` |
| KB15 | Escape never stops the turn while the draft starts with `/`, a form is open or a completion is active (`input.py:459-480`) | gap | unfiled. Form and menu cases match (`nym-cli/src/chat/model/tests/commands.rs::escape_or_ctrl_g_closes_a_form_and_sends_nothing`, `nym-core/src/composer/tests.rs::escape_closes_the_menu_and_typing_closes_it_and_types`), but on a `/` draft Rust's first Escape closes the panel (D80) and a second one stops the turn: read in code, `nym-core/src/command/panel.rs` `dismiss`, `nym-cli/src/chat/model/panels.rs` `panel_key`, `nym-cli/src/chat/model.rs` `outcome` |
| KB16 | An Alt chord nobody binds (Escape then a key) never acts as a lone Escape (`input.py:952-968`) | same | `nym-cli/src/chat/escape.rs::another_key_inside_the_wait_is_that_key_with_alt`; `nym-cli/src/chat/model/tests/commands.rs::a_key_right_after_escape_is_still_its_alt_form_with_the_panel_open`; `nym-core/src/composer/keymap.rs::typed_characters_insert_but_alt_and_ctrl_letters_do_not` |
| KB17 | Up and Down move a form list's cursor, wrapping (`input.py:705-719`) | same | `nym-core/tests/form_state.rs::a_cursor_moved_past_either_end_wraps_around`; `nym-cli/src/chat/model/tests/commands.rs::every_recorded_form_session_typed_into_the_session_sends_its_line` |
| KB18 | Up and Down in a form text step move the caret and never reach history (`input.py:721-738`, `:572-586`) | same | `nym-core/src/composer/tests.rs::up_and_down_in_a_form_text_step_move_the_caret_and_never_touch_history` (by screen rows: D35) |
| KB19 | Down on the draft's last line, on the newest history entry, with messages queued and no form, panel or menu, takes them all back, joined by `---` lines (`input.py:740-748`, `:482-501`; `repl_runtime.py:566-593`) | same | `nym-core/src/composer/tests.rs::down_on_the_last_row_with_no_newer_history_recalls_queued_messages`; `nym-cli/src/chat/model/tests.rs::down_on_an_empty_draft_takes_waiting_messages_back_without_stopping`; `nym-cli/tests/chat_pty.rs::down_takes_a_message_sent_into_the_turn_back_and_the_turn_goes_on` |
| KB20 | Left with the caret at the start, Right with it at the end, step to the previous or next tab of a multi-step form (`input.py:750-764`, `:591-617`) | same | read in code, no test: `nym-cli/src/chat/model/panels.rs` `form_key` (`Action::Left if several_tabs && caret == 0`, `Action::Right if several_tabs && at_end`) |
| KB21 | Tab and Shift+Tab step to the next or previous tab of a multi-step form, mid-text too (`input.py:766-784`) | same | `nym-cli/src/chat/model/tests/commands.rs::every_recorded_form_session_typed_into_the_session_sends_its_line` (presses Tab and Shift+Tab); `nym-core/tests/form_state.rs::each_tab_keeps_its_own_typed_text_while_the_user_steps_between_them` |
| KB22 | Space toggles the cursor's row of a checkbox list and types nothing (`input.py:786-792`) | same | `nym-core/tests/form_state.rs::space_checks_and_unchecks_only_in_a_checkbox_list`; `nym-cli/src/chat/model/tests/commands.rs::every_recorded_form_session_typed_into_the_session_sends_its_line` |
| KB23 | A lone Escape or Ctrl+G cancels an open form (`input.py:799-828`) | same | `nym-cli/src/chat/model/tests/commands.rs::escape_or_ctrl_g_closes_a_form_and_sends_nothing`; `nym-core/src/composer/tests.rs::ctrl_g_is_handed_to_the_app_as_abort` (the wait: D15; the closing note: D96) |
| KB24 | Ctrl+R starts history-lines completion with nothing drawn (vestigial) (`input.py:834-836`) | deviation | D28 |
| KB25 | Up and Down walk history from the first or last logical line (prompt_toolkit `auto_up`, `auto_down`) | deviation | D35 |
| KB26 | Right or Ctrl+F at the end accepts the history suggestion, matched against any line of an entry | deviation | D36 |
| KB27 | An edit to a recalled history entry stays until the buffer is reset | deviation | D37 |
| KB28 | Backspace and Delete remove one code point | deviation | D38 |
| KB29 | The inherited emacs set both share: Home, End, Ctrl+A/E, Ctrl+B/F, Ctrl+Left/Right and Alt+B/F by word, Ctrl+Home/End, Ctrl+N/P, Ctrl+K, Ctrl+U, Ctrl+W, Alt+Backspace, Alt+D, Ctrl+Delete, Ctrl+Y, Alt+Y, Ctrl+H, Ctrl+_ and Ctrl+X Ctrl+U undo (prompt_toolkit `emacs.py`, `basic.py`) | same | `nym-core/src/composer/tests.rs::home_and_ctrl_a_go_to_the_start_of_the_current_line`, `::end_and_ctrl_e_go_to_the_end_of_the_current_line`, `::ctrl_home_and_ctrl_end_go_to_the_ends_of_the_buffer`, `::left_right_and_ctrl_b_ctrl_f_move_one_grapheme`, `::alt_b_alt_f_and_ctrl_arrows_move_by_word`, `::ctrl_k_kills_to_the_line_end_and_joins_lines_at_the_end`, `::ctrl_u_kills_to_the_line_start_and_joins_lines_at_the_start`, `::ctrl_w_kills_a_whitespace_delimited_word`, `::alt_backspace_kills_a_small_word`, `::alt_d_kills_the_next_word`, `::ctrl_y_yanks_and_alt_y_cycles_older_kills_in_one_undo_step`, `::the_kill_ring_survives_a_submit`; `nym-core/src/composer/keymap.rs::word_and_buffer_motions_have_their_modifier_spellings`, `::redo_has_a_spelling_for_every_terminal` |
| KB30 | Ctrl+Z inserts a literal Ctrl+Z character, and there is no redo (prompt_toolkit `basic.py` `_insert_ctrl_z`) | gap | unfiled. Rust: Ctrl+Z undoes, Alt+Z and Ctrl+Shift+Z redo (`nym-core/src/composer/keymap.rs` `map_ctrl`; `nym-core/src/composer/tests.rs::ctrl_z_undoes_a_word_at_a_time_and_ctrl_shift_z_redoes`) |
| KB31 | Page Up and Page Down walk history (prompt_toolkit `basic.py`, `previous-history` and `next-history`) | gap | unfiled. Rust leaves them unbound (`nym-core/src/composer/keymap.rs` `map`; `nym-core/src/composer/tests.rs::page_and_function_keys_leave_the_composer_alone`; `nymeria-cli/README.md` "Keys") |
| KB32 | Function keys do nothing (prompt_toolkit `basic.py` ignore list) | same | `nym-core/src/composer/tests.rs::page_and_function_keys_leave_the_composer_alone` |
| KB33 | Shift+arrows, Shift+Home/End and Ctrl+Shift+arrows select text; typing or Backspace replaces the selection (prompt_toolkit `defaults.py` `load_emacs_shift_selection_bindings`) | gap | unfiled. Rust has no selection; a shifted arrow only moves the caret (`nym-core/src/composer/keymap.rs` `map`) |
| KB34 | prompt_toolkit's other emacs commands: Ctrl+T transpose, Alt+U/L/C case a word, Alt+\ delete spaces, Alt+< and Alt+> history ends, Alt+. and Alt+_ last argument, Alt+Ctrl+Y, Alt+#, Ctrl+O, Ctrl+Q quoted insert, Ctrl+X ( ) e macros, Alt+digit arguments (prompt_toolkit `emacs.py`, `basic.py`) | gap | unfiled. No Rust key: `nym-core/src/composer/keymap.rs` `map_ctrl` and `map_char` map them to nothing, and no record says which commands of the "comparable emacs set" (inventory 4.1) were left out |
| KB35 | A bracketed paste is one insert and never sends, whatever line breaks it holds | same | `nym-core/src/composer/tests.rs::a_multi_line_paste_is_one_edit_and_never_submits`; `nym-cli/src/chat/model/tests.rs::a_pasted_text_with_line_breaks_is_one_draft_and_nothing_is_sent`; `nym-cli/tests/chat_pty.rs::ctrl_c_at_rest_clears_the_draft_and_a_paste_is_one_draft_that_enter_sends` |
| KB36 | A multi-line paste fills the buffer as text; nothing collapses to a placeholder (`input.py:1022-1038`) | deviation | D29 |
| KB37 | A paste the terminal sends as plain keys: its first line break is Enter and sends | deviation | D139 |
| KB38 | Typed and pasted text loses only the bracketed-paste markers and NUL; CR and CRLF become LF (`input.py:1022-1038`) | deviation | D40 |
| KB39 | Inside a form, Ctrl+X Ctrl+E opens the editor on the step's value (no form filter, `input.py:838-840`), and Tab in a one-step form completes an `@path` in it (Tab steps only with several tabs, `input.py:770-784`) | gap | unfiled. Rust ignores both in a form: `nym-cli/src/chat/model/panels.rs` `form_key` ("Neither the editor nor a path completion fills a form's step"); read in code |

## 7. Slash menu and completion

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| SP01 | The panel shows while the draft starts with `/` and no form is open | same | `nym-cli/src/chat/model/tests/commands.rs::slash_opens_the_panel_with_help_first_and_typing_narrows_it` |
| SP02 | Escape with the panel open stops no turn and the panel stays open | deviation | D80 |
| SP03 | At most ten rows, then `+N more, keep typing to filter` | same | `nym-render/tests/slash_panel_rows.rs::at_most_ten_rows_show_and_a_last_row_counts_the_rest` |
| SP04 | The panel takes its full height; a short terminal clips it | deviation | D92 |
| SP05 | `No matching commands` when nothing matches | same | `nym-render/tests/slash_panel_rows.rs::nothing_matching_says_so` |
| SP06 | Root rows by tier then alphabetical; bare `/` leads with `/help` | same | `nym-core/tests/command_panel.rs::a_bare_slash_opens_with_help_first_then_by_tier` |
| SP07 | An exact spelling leads | same | `nym-core/tests/command_panel.rs::typing_narrows_the_rows_and_an_exact_spelling_leads` |
| SP08 | A draft naming one family (exact, or a prefix only it shares) lists the family under its root row | same | `nym-core/tests/command_panel.rs::typing_narrows_the_rows_and_an_exact_spelling_leads`, `::a_one_letter_alias_does_not_open_its_family` |
| SP09 | A one-letter alias does not open a family | same | `nym-core/tests/command_panel.rs::a_one_letter_alias_does_not_open_its_family` |
| SP10 | Plain aliases only from the second character, and only when what they run is not a row | same | `nym-core/tests/command_panel.rs::typing_narrows_the_rows_and_an_exact_spelling_leads`, `::after_a_space_the_rows_are_the_subcommands_under_what_was_typed` |
| SP11 | After a space: the subcommands under what was typed (a root alias read as its root), led by the typed command | same | `nym-core/tests/command_panel.rs::after_a_space_the_rows_are_the_subcommands_under_what_was_typed` |
| SP12 | Client-owned subcommands sit inside their server families (`/account switch`, `/doctor api`) | same | `nym-core/tests/command_panel.rs::client_owned_commands_sit_inside_their_server_families` |
| SP13 | Marker words `shows`, `panel`, `menu`, `input`, `runs`, `asks` | deviation | D93 |
| SP14 | Markers in the diagnostic color, `runs` and `asks` in bold warning | deviation | D92 |
| SP15 | An alias row shows `→ target` before its description | same | `nym-render/tests/slash_panel_rows.rs::ascii_terminals_get_an_ascii_arrow`, `nym-core/tests/command_panel.rs::rows_carry_what_the_python_panel_draws` |
| SP16 | Selected row: `status_fg` on `input_border`, padded to the full width | deviation | D92 |
| SP17 | Narrow width: the name column shrinks first, then the description goes, then the marker | deviation | D92 |
| SP18 | Tab writes the selected row (a space after it when input follows) and sends nothing | same | `nym-core/tests/command_panel.rs::tab_writes_the_row_with_a_space_when_input_follows` |
| SP19 | Enter writes the row's spelling and sends it; an `args` row only fills | deviation | D80 |
| SP20 | Up and Down wrap and the window follows; on a recalled history entry they walk the history | same | `nym-core/tests/command_panel.rs::up_and_down_wrap_and_the_window_follows_the_selection`, `nym-cli/src/chat/model/tests/commands.rs::up_and_down_move_the_panel_selection_and_leave_queued_messages_alone` |
| SP21 | Usage hint after an exact spelling, caret at the end, single line, in place of the history ghost | same | `nym-core/tests/command_panel.rs::the_usage_hint_follows_an_exact_spelling`, `nym-render/tests/slash_panel_rows.rs::the_usage_hint_is_ghost_text_after_the_typed_command` |
| SP22 | The catalog is read in process, admin forced, whatever the account | deviation | D05 |
| SP23 | The catalog is read before the prompt opens; nothing kept on disk | deviation | D81 |
| SP24 | The catalog is read once per launch, never again | deviation | D05 |
| SP25 | The user's own aliases are rows of their own ("Your alias for ..."), an `args` marker read as `runs` | same | `nym-core/tests/command_panel.rs::a_user_alias_is_a_row_of_its_own_once_the_catalog_lists_it` |
| SP26 | An alias made mid-session runs (raw forward) but is not listed until the next launch | deviation | D05 |
| SP27 | Unlisted root aliases of deeper commands (`/title`) are off the bare menu and offered once typed | same | `nym-core/tests/command_panel.rs::typing_narrows_the_rows_and_an_exact_spelling_leads`, `::a_bare_slash_opens_with_help_first_then_by_tier` |
| SP28 | A listed alias (`/new`) is a row of its own with the catalog's description and usage | same | `nym-core/tests/command_panel.rs::a_bare_slash_opens_with_help_first_then_by_tier` |
| SP29 | Rows include the local wrappers (`/model set`, `/model available`, `/tools defaults`, `/tools test`, `/mcp add`) and Python's own texts | deviation | D80 |
| SP30 | The panel always lists the whole catalog: it is read in process before the prompt | deviation | D80 (with no catalog yet the rows are this client's own only), D81 |
| SP31 | Catalog text cleaned when drawn | deviation | D80 |

## 8. Forms

Python sources: `Nymeria/nymeria/triggers/cli/commands/form_contract.py`, `rendering/form_panel.py`, `repl_runtime.py:1211-1430`, both after 312435e9 (key hints per tab) and 822864e5 (cursor after filtering). Inventory: `inventory-rendering-input.md` 5. Shared fixtures: `conformance/cli/forms/fixtures/`, held by `nym-core/tests/form_fixtures.rs` and `Nymeria/tests/test_cli_form_fixtures.py`.

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| FO01 | Only contract version 1 is read; another version, no title or no form-level `submit.command` gives no form, and the result's markdown shows (`form_contract.py:34-51`) | same | fixtures `unusable-version-2`, `unusable-version-text`, `unusable-blank-title`, `unusable-no-submit`, `unusable-not-an-object`, `odd-version-float` (`nym-core/tests/form_fixtures.rs::every_payload_adapts_to_the_expected_form_or_to_none`); `nym-core/tests/form_state.rs::a_form_of_another_version_or_shape_is_no_form`; `nym-cli/src/chat/model/tests/commands.rs::a_form_of_a_version_this_client_does_not_know_shows_the_markdown`; `nym-cli/tests/commands_pty.rs::a_form_this_client_cannot_read_shows_the_markdown` |
| FO02 | A tab with no label is dropped; a tab needs a radio or checkbox list or a text field (a search field alone is not enough); no usable tab gives no form (`form_contract.py:244-276`, `:63-64`) | same | fixtures `unusable-search-only`, `unusable-no-tabs`, `odd-dropped-parts`; `nym-core/tests/form_fixtures.rs::every_payload_adapts_to_the_expected_form_or_to_none` |
| FO03 | A fieldless tab is an action (#139): it needs its own template holding no `{`, Enter sends it as it is, its description shows (`form_contract.py:255-271`) | same | fixtures `confirm-question`, `unusable-fieldless-without-template`, `unusable-action-with-placeholder`, `odd-unknown-kind-becomes-action`; `nym-render/tests/form_panel_rows.rs::an_action_step_says_what_enter_runs` |
| FO04 | A field of unknown kind or with no key is dropped; an option with no id is dropped, and a list left with none is dropped (`form_contract.py:279-326`) | same | fixtures `odd-dropped-parts`, `unusable-options-without-ids`; `nym-core/tests/form_fixtures.rs::every_payload_adapts_to_the_expected_form_or_to_none` |
| FO05 | A number, list or other non-string value where text belongs is read through `str()` (forms and state hints) | deviation | D86 (fixture `deviation-non-text-values`) |
| FO06 | Duplicate tab labels: the first one's template wins, and Enter on a later tab sends it (`form_contract.py:59-62`, `:187-194`) | deviation | D86 (fixture `deviation-duplicate-labels`) |
| FO07 | The form opens on the first tab flagged `active`, else the first tab; a chain re-sends the reached steps with the next one active (`form_panel.py:251-258`) | same | fixtures `odd-two-active-tabs`, `chain-later-step`; `nym-core/tests/form_state.rs::a_chain_step_opens_on_its_active_step_with_the_reached_steps_on_the_rail` |
| FO08 | A radio list's cursor opens on its `current` option; a checkbox list opens with its `current` options checked (`form_panel.py:259-274`) | same | fixtures `model-picker`, `think-picker`, `checkbox-form`; `nym-core/tests/form_fixtures.rs::every_payload_adapts_to_the_expected_form_or_to_none` |
| FO09 | The composer's text filters the active tab's list (substring of label, id or meta; line breaks dropped), on any tab with a list (`form_panel.py:187-206`, `:300-328`) | same | `nym-core/tests/form_state.rs::arrows_move_the_selection_typing_filters_and_enter_sends_the_row_under_the_cursor`; `nym-cli/tests/commands_pty.rs::a_form_filters_submits_its_line_and_closes_on_the_answer` |
| FO10 | The filter folds case with `str.casefold` | deviation | D86 (fixture `deviation-case-folding`) |
| FO11 | A changed filter keeps the cursor on its option while that option is listed, else puts it on the first match (`form_panel.py:300-328`, since 822864e5) | same | `nym-core/tests/form_state.rs::a_narrowed_filter_keeps_the_cursor_on_a_row_still_listed`, `::a_narrowed_filter_puts_the_cursor_on_the_first_match`, `::an_unchanged_filter_leaves_a_moved_cursor_alone`; the fixture sessions (`conformance/cli/forms/README.md`) |
| FO12 | Stepping to a tab whose kept text holds a line break puts its cursor on the first row | deviation | D86 (fixture `deviation-draft-line-break`) |
| FO13 | Each step keeps its own typed text: leaving stashes it, returning brings it back (`form_panel.py:341-366`) | same | `nym-core/tests/form_state.rs::each_tab_keeps_its_own_typed_text_while_the_user_steps_between_them`; `nym-cli/src/chat/model/tests/commands.rs::every_recorded_form_session_typed_into_the_session_sends_its_line` (checks the composer after each step) |
| FO14 | A one-tab form never steps and leaves the composer alone (`form_panel.py:353-354`) | same | `nym-core/tests/form_state.rs::a_single_tab_form_does_not_step_and_keeps_the_composer_as_it_is` |
| FO15 | Enter fills the active tab's template, else the form's: a radio gives its id, a checkbox its checked ids sorted, each quoted, joined by one space, a text or search field its typed value; a value with white space inside is `shlex.quote`d (`form_contract.py:197-230`; `form_panel.py:385-402`) | same | `nym-core/src/form/quote.rs::quoting_gives_what_python_gives_on_every_vector` (`conformance/cli/forms/quote-vectors.json`); fixtures `checkbox-form`, `repeated-key`; `nym-core/tests/form_fixtures.rs::every_session_passes_through_the_expected_states_and_sends_the_expected_line`; `nym-core/tests/form_state.rs::a_value_with_white_space_inside_reaches_the_server_as_one_argument_as_typed` |
| FO16 | Substitution is one pass: a value that spells `{other}` is never expanded again (`form_contract.py:136-151`) | same | `nym-core/src/form/quote.rs::a_value_that_spells_a_placeholder_is_not_expanded_again`; fixture `substitution-once` |
| FO17 | When every value the template names is blank, Enter closes the form quietly (`form_contract.py:165-178`) | same | `nym-core/tests/form_state.rs::a_quiet_close_leaves_the_form_open_to_keys`, `::a_filter_that_matches_nothing_leaves_nothing_to_move_to_or_send`; `nym-cli/src/chat/model/tests/commands.rs::every_recorded_form_session_typed_into_the_session_sends_its_line` ("a quiet close") |
| FO18 | The filled line is split on white space and rejoined before it is sent (`form_contract.py:175-184`) | deviation | D85 |
| FO19 | A confirm question (`confirm=True` command) is an action tab that sends the typed line with `--yes` | same | `nym-core/tests/form_state.rs::a_confirm_question_sends_the_typed_line_with_yes_whatever_is_typed`; `nym-cli/src/chat/model/tests/commands.rs::a_confirm_question_sends_the_line_with_yes`; `nym-cli/tests/commands_pty.rs::a_confirm_question_sends_the_line_with_yes` |
| FO20 | A step's submit prints no line of its own; only its result shows (`repl_runtime.py:1411-1430`) | deviation | D96 (the step's line is echoed) |
| FO21 | After Enter the panel stays up frozen with `Working… · Esc dismiss`; Enter does nothing more; Escape closes it without cancelling the call; Ctrl+C, Ctrl+D and Ctrl+L still act (`repl_runtime.py:1361-1375`, `:1418-1428`; `form_panel.py:410-417`) | same | `nym-core/tests/form_state.rs::a_form_waiting_on_its_submit_ignores_every_key_but_shows_what_was_sent`; `nym-render/tests/form_panel_rows.rs::a_submitted_step_is_frozen_and_says_it_is_working`; `nym-cli/src/chat/model/tests/commands.rs::a_form_waiting_on_its_step_is_frozen_and_closing_it_says_the_step_goes_on` |
| FO22 | Escape or Ctrl+G prints `{title} - dismissed` (`repl_runtime.py:1377-1395`) | deviation | D96 |
| FO23 | A step's answer that lands after the form was closed is handled by the panel's own reset | deviation | D96 (shows its output, opens nothing) |
| FO24 | Opening a form puts the chat draft aside and empties the composer; a chained step keeps that stash; closing brings the draft back (`repl_runtime.py:1296-1317`) | same | `nym-cli/src/chat/model/tests/commands.rs::a_form_puts_the_chat_draft_aside_and_its_answer_closes_it`, `::a_chains_next_step_replaces_the_form_and_its_notes_are_the_output`; `nym-cli/src/chat/model/tests/crossings.rs::what_was_handed_back_during_a_form_survives_ctrl_g_and_a_chains_next_step` |
| FO25 | The chat draft comes back with its caret where it was (`repl_runtime.py:1303`, `:1314-1317`) | gap | unfiled. Rust puts the caret at the end: `nym-cli/src/chat/model/panels.rs` `close_form` calls `Composer::load`, whose `nym-core/src/composer/buffer.rs` `from_text` sets it there; read in code |
| FO26 | Messages handed back while a form is open (a stop, a failed turn) join the put-aside draft, `---` separated, never the step's value (`repl_runtime.py:566-593`) | same | `nym-cli/src/chat/model/tests/crossings.rs::a_stop_answered_while_a_form_is_open_hands_back_into_the_put_aside_draft`, `::a_message_that_never_left_comes_back_beside_a_secret_step_not_inside_it` |
| FO27 | The result's markdown is printed beside the form, or the form's `notes` in its place (`commands/backend.py:567-595`) | same | `nym-cli/src/chat/model/tests/commands.rs::a_chains_next_step_replaces_the_form_and_its_notes_are_the_output` |
| FO28 | A secret text step: the composer shows bullets except the last 4 characters of its last line, all bullets under 9 characters, no history ghost; the value reaches no history (`input.py:206-253`, `:325-353`) | same | `nym-core/src/composer/layout.rs::masking_shows_only_the_last_four_graphemes`; `nym-render/tests/composer_rows.rs::a_secret_field_is_drawn_masked_and_a_search_still_wins_the_rule`; `nym-cli/src/chat/model/tests/commands.rs::a_secret_step_is_masked_and_reaches_no_history_echo_or_bar`, `::a_secret_steps_value_stays_hidden_where_the_line_rule_would_let_it_through`; `nym-cli/tests/commands_pty.rs::secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk` |
| FO29 | The mask counts characters (code points) for the 4 shown and the 9 threshold (`input.py:233-243`) | gap | unfiled. Rust counts grapheme clusters: `nym-core/src/composer/layout.rs` `reveal_from` |
| FO30 | A secret step shares the kill ring and the undo stack | deviation | D41 |
| FO31 | Swapping the buffer for a step keeps the undo stack | deviation | D42 |
| FO32 | No step's typed text enters the history: form Enter never reaches `append_to_history` (`input.py:325-331`) | same | `nym-cli/src/chat/model/tests/commands.rs::a_secret_step_is_masked_and_reaches_no_history_echo_or_bar` (a secret step); a plain step is read in code only, no test: `nym-cli/src/chat/model/panels.rs` `submit_form` sends through `pending`, never remembers |
| FO33 | A non-secret form step shows the history ghost, and Right or Ctrl+F at the end of a one-step form takes it into the value (`input.py:350-353`) | gap | unfiled. Rust offers no ghost in any form step: `nym-cli/src/chat/model.rs` `context` (`suggest: form.is_none() && ...`); D36 speaks of secret fields only |
| FO34 | The composer prompt reads `✎ {label} › ` on a text step and `◉ › ` on a list step | deviation | D91 |
| FO35 | Panel header `{title}  ({position}/{total})`, the count only with a list; a rail of ` {label} ` pills when there is more than one tab (`form_panel.py:486-494`, `:520-545`) | same | `nym-render/tests/form_panel_rows.rs::a_radio_list_shows_its_title_rail_filter_rows_and_keys` |
| FO36 | Search row: `Filter: ` then the typed text, else the placeholder, else `type to filter` (`form_panel.py:598-608`) | same | `nym-render/tests/form_panel_rows.rs::a_search_field_shows_its_placeholder_until_something_is_typed` |
| FO37 | A text step's row is an instruction: `↑ type or paste in the prompt above · e.g. {placeholder}`, then `{N} chars entered · Enter to submit`, and `submitted, working…` while busy (`form_panel.py:548-597`) | same | `nym-render/tests/form_panel_rows.rs::a_text_step_points_up_at_the_composer_and_says_only_how_much_was_typed` |
| FO38 | An action's row: `▸ {description}`, else `▸ Press Enter to run` (`form_panel.py:618-637`) | same | `nym-render/tests/form_panel_rows.rs::an_action_step_says_what_enter_runs` |
| FO39 | Option rows: caret `› `, `[x]` or `[ ]`, `◉` or `○`, a name column of `clamp(max(14, longest+2), 48, width-4)`, then meta or description (`form_panel.py:640-719`) | same | `nym-render/tests/form_panel_rows.rs::a_radio_list_shows_its_title_rail_filter_rows_and_keys`, `::checkbox_rows_show_their_toggles_and_the_space_key` |
| FO40 | At most 10 option rows in a window that follows the cursor, then `↑ N more above · ↓ M more below` (`form_panel.py:686-695`, `:722-733`) | same | `nym-render/tests/form_panel_rows.rs::more_than_ten_options_scroll_with_counts_above_and_below` |
| FO41 | `No matches` when the filter leaves nothing (`form_panel.py:652-653`) | same | `nym-render/tests/form_panel_rows.rs::a_filter_that_leaves_nothing_says_no_matches` |
| FO42 | Footer by kind: radio `↑↓ move · Enter set · Esc close`, checkbox adds `Space toggle`, text `←→ move · Tab step · Enter submit · Esc close`, action `←→ step · Enter run · Esc close`, a one-tab text or action drops its step keys, a list tab on a rail leads with `←→ step` (312435e9); busy `Working… · Esc dismiss`; a server `footer_hint` wins over all but busy (`form_panel.py:40-46`, `:410-436`) | same | `nym-core/tests/form_state.rs::the_footer_names_the_keys_of_the_step_unless_the_server_worded_it`; each fixture tab's `footer` (`nym-core/tests/form_fixtures.rs::every_payload_adapts_to_the_expected_form_or_to_none`); `nym-render/tests/form_panel_rows.rs::the_servers_footer_is_drawn_instead_of_the_default_keys` |
| FO43 | Panels take their full height (a short terminal clips them) and every row is padded to the width | deviation | D92 |
| FO44 | State hints `model`, `reasoning` and `thread_label` update the session at once (`form_contract.py:91-128`) (as a command result: SC11) | same | `nym-core/tests/hints.rs::every_response_gives_the_actions_the_python_client_dispatches`; `nym-cli/src/chat/model/tests/commands.rs::a_model_reasoning_or_label_hint_is_the_new_value_at_once`; fixtures `hint-model`, `hint-reasoning`, `hint-thread-label` |
| FO45 | State hint `switch_thread`, with its label, switches the session's thread (`form_contract.py:116-124`) (as a command result: SC12) | same | `nym-core/tests/hints.rs::a_switch_names_the_thread_and_its_title_when_the_server_gives_one`; `nym-cli/src/chat/model/tests/commands.rs::a_switch_hint_opens_the_thread_and_the_next_message_goes_there`; fixture `hint-switch-thread` |
| FO46 | `thread_metadata_updated` and `thread_context_updated` refresh the header snapshot (`form_contract.py:130-133`) | deviation | D97 |
| FO47 | Unknown state keys and wrong shapes are ignored (`form_contract.py:91-133`) | same | `nym-core/tests/hints.rs::a_state_that_is_not_an_object_gives_no_hints`; fixtures `hint-unknown-key`, `hints-ignored-shapes` |

## 9. Chat stream event types

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| EV01 | SSE grammar: one JSON object per `data: ` line; blank lines, `: keepalive` comments, `event:`/`id:`/`retry:` lines and `data: :` comment payloads ignored; no multi-line data | same | `nym-protocol/src/sse.rs::data_lines_become_payloads_and_everything_else_is_ignored`, `::empty_and_comment_payloads_are_skipped`, `::a_line_is_held_until_its_line_break_arrives` |
| EV02 | A `data:` line with no space after the colon is not a payload (prefix is exactly `data: `) | gap | unfiled: Rust reads it (`nym-protocol/src/sse.rs::carriage_returns_and_a_missing_space_are_tolerated`); no deviation file. The server never sends it |
| EV03 | No idle bound on a stream; keepalives do nothing | deviation | D46; `nym-protocol/tests/client.rs::keepalive_comments_reset_the_idle_bound_and_yield_nothing`, `::silence_past_the_idle_bound_is_an_idle_timeout` |
| EV04 | A line of any length is read | deviation | D46; `nym-protocol/src/sse.rs::an_oversized_line_is_dropped_once_and_the_stream_recovers`, `nym-cli/src/chat/model/tests.rs::an_oversized_event_is_reported` |
| EV05 | Text that is not JSON, and `data: null`, are skipped without trace; bare `NaN`/`Infinity` are read | same | `nym-core/src/event.rs::non_json_and_null_are_dropped_and_other_values_are_malformed`, `::non_finite_numbers_from_python_read_as_null`, `nym-core/tests/turn_protocol.rs::text_that_is_not_json_is_skipped`, `::a_done_with_a_non_finite_figure_still_ends_the_turn` |
| EV06 | A non-object payload ends the stream (`api_transport_error`); deep nesting read; containers shown as repr; figures beyond 64 bits exact | deviation | D55; `nym-core/tests/reducer.rs::a_payload_that_is_not_an_object_is_one_diagnostic`, `nym-core/src/event.rs::a_payload_too_deep_to_read_leaves_a_diagnostic`, `nym-core/tests/reducer.rs::usage_saturates_instead_of_overflowing` |
| EV07 | `{type, thread_id, data: {...}}` envelope: nested object is the payload, outer identity keys as defaults; `thread_id` falls back to the request's | same | `nym-core/src/event.rs::thread_id_falls_back_to_the_default_and_the_envelope_is_unwrapped` |
| EV08 | camelCase aliases, defaults and coercions (`_first`, `_text`, `_optional_int`, Python `str()` of scalars) | same | `nym-core/src/event.rs::aliases_defaults_and_coercions_follow_events_py`; `nym-core/tests/differential.rs::random_streams_reduce_as_the_python_client_reduces_them` |
| EV09 | Unknown type: one diagnostic `Unknown stream event type: X` (`Malformed stream event: missing type.` without one); nothing else changes | same | `nym-core/tests/reducer.rs::an_unknown_event_adds_one_diagnostic_and_changes_nothing_else` |
| EV10 | An event naming another thread moves the session to it | same | `nym-core/tests/reducer.rs::an_event_for_another_thread_moves_the_session_there` |
| EV11 | `turn_started`: the stream's identity and proof the request took the thread; never reduced | same | `nym-core/tests/turn_protocol.rs::turn_started_is_the_streams_identity_not_an_event`, `nym-cli/src/turn_io.rs::turn_started_is_handed_out_in_its_place_and_never_as_an_event` |
| EV12 | `turn_attach` on a chat stream is an unknown-type diagnostic | same | `nym-core/tests/reducer.rs::a_re_attach_frame_on_a_chat_stream_is_an_unknown_event` |
| EV13 | `turn_replay_gap`: error with the buffer's fixed text, code `turn_replay_gap`; nothing after it is read | same | `nym-core/tests/turn_protocol.rs::a_replay_gap_is_an_error_and_nothing_after_it_is_read`; `conformance/cli/streams/replay-gap` |
| EV14 | `llm_call_started`: reply phase Processing, reasoning flag kept | same | `nym-cli/src/chat/model/tests.rs::a_reasoning_call_that_is_quiet_is_still_processing`; differential |
| EV15 | `context_usage`: occupancy keys merge into context stats; ignored for a dispatched turn or a negative reading | same | `nym-core/tests/reducer.rs::a_negative_context_reading_is_ignored`; differential |
| EV16 | `thinking`: reasoning step | same | `conformance/cli/streams/thinking-reply`, `resume-thinking-tool` |
| EV17 | `thinking` with `update`: a progress step that never merges into reply text; an empty one adds nothing | same | `nym-core/tests/reducer.rs::a_progress_update_never_merges_into_reply_text`, `::an_empty_progress_update_adds_nothing` |
| EV18 | `tool_call_delta`: phase Formulating, turn streaming | same | `nym-core/tests/differential.rs::random_streams_reduce_as_the_python_client_reduces_them` |
| EV19 | `tool_call`/`tool_result`: matched by id, else first running call of that name, else a step of its own; failed status reads as error; calls without id stay apart | same | `nym-core/tests/reducer.rs::tool_results_match_their_call_by_id`, `::a_result_without_an_id_goes_to_the_first_running_call_of_that_name`, `::a_result_matching_nothing_is_a_step_of_its_own`, `::a_failed_tool_result_reads_as_an_error`, `::calls_without_an_id_stay_apart`; `conformance/cli/streams/tool-call`, `parallel-tools` |
| EV20 | `workspace_artifact`: top-level fields merged into the artifact, attached to its tool step; before any reply it opens one | same | `nym-core/tests/reducer.rs::an_artifact_attaches_to_its_tool_step`, `::an_artifact_before_any_reply_opens_one_and_the_turn_streams` (drawing: D61) |
| EV21 | `response`: reply text | same | `conformance/cli/streams/plain-reply`, `markdown-reply` |
| EV22 | `tool_reload`: on the open reply, else a `Tools reloaded` notice | same | `nym-core/tests/reducer.rs::a_tool_reload_during_a_reply_belongs_to_the_reply`, `nym-core/tests/settled.rs::a_tool_reload_after_the_turn_is_a_notice_of_its_own` (drawing: D61) |
| EV23 | `dispatched`: dispatch info on the reply; the dispatched `done` updates neither context, model nor usage | same | `conformance/cli/streams/dispatched`; `nym-core/tests/reducer.rs::a_reply_opened_by_a_dispatch_streams`, `::a_dispatched_done_updates_neither_context_model_nor_usage` |
| EV24 | A dispatched stream ending cleanly without a terminal ends on a local `done`; a dropped one is rejoined on the origin thread | same | `nym-core/tests/turn_protocol.rs::a_dispatched_turn_ends_on_a_local_done`, `nym-cli/src/turn_io.rs::a_dispatched_turn_ends_on_a_local_done_naming_its_thread` |
| EV25 | `queued` (thread lock): status queued; bar `Waiting...` with `thread lock: holder` | same | `nym-cli/src/chat/model/tests.rs::a_turn_waiting_for_a_lock_nobody_is_named_for_says_only_that_it_waits`; differential |
| EV26 | `prompt_queued` records its id; `prompt_injected` adds each absorbed user message (or a `Picked up mid-turn:` marker, 160 chars) and closes the reply | same | `conformance/cli/streams/queued-absorbed`, `queued-absorbed-queuer`; `nym-core/tests/reducer.rs::an_absorbed_user_message_closes_the_reply_and_the_next_output_opens_one`; `nym-core/src/state/copy.rs::autonomous_and_queued_markers_summarize_their_prompt` |
| EV27 | `prompt_absorbed`, `turn_halted`, `fanout_dropped`: no state change | same | `conformance/cli/streams/queued-absorbed` (turn_halted); differential (prompt_absorbed, turn_halted); `fanout_dropped`: read in code: `nym-core/src/state/mod.rs` (no test) |
| EV28 | `compacting`: bar `Compacting...` until an event proves it over | same | `nym-cli/src/chat/model/tests.rs::a_compaction_shows_as_compacting_until_it_is_over`, `nym-core/tests/reducer.rs::output_ends_a_compaction_in_progress` |
| EV29 | `compacted`/`compact_result`: discards the transcript | deviation | D14; `nym-core/tests/reducer.rs::compaction_inserts_a_notice_and_keeps_the_transcript`, `::a_compaction_that_does_not_resume_ends_the_turn`; `conformance/cli/streams/compaction-auto-resume` |
| EV30 | `context_attached`: annotates the last user message | same | `nym-core/tests/reducer.rs::attached_context_annotates_the_message_it_came_with` (after the turn: D56, `nym-core/tests/settled.rs::context_attached_after_the_turn_rewrites_no_settled_message`) |
| EV31 | `iteration_limit`: notice, default `Reached turn safety limit.` | same | differential (29 events) |
| EV32 | `turn_rewound`: cuts back over a run of user messages, never on an autonomous rewind; notice | same | `nym-core/tests/reducer.rs::a_rewind_cuts_back_over_a_run_of_user_messages`, `::an_autonomous_rewind_cuts_nothing`, `::a_rewind_stops_at_an_autonomous_turn` |
| EV33 | `hook_approval(_resolved)`, `fallback_prompt(_resolved)`, `cli_config`: the reducer leaves them to the runtime | same | read in code: `nym-core/src/state/mod.rs` (`Interactive` arm; no test); handling in BG and FD rows |
| EV34 | `provider_fallback`: one line (refusal and error forms, hold phrase, superseded note) | same | `nym-core/src/state/copy.rs::hold_phrases_and_fallback_lines_match_sse_consumer`; differential |
| EV35 | `fallback_hold_reclaimed`: one line, expiry as UTC clock | same | `nym-core/src/state/copy.rs::reclaim_line_reads_the_expiry_in_utc`; differential |
| EV36 | `provider_retry`: `Retrying m (2/None): ...` when no budget | deviation | D52; `nym-core/src/state/copy.rs::retry_line_never_prints_a_missing_budget` |
| EV37 | `error`: error record, error text in the reply, turn error, timing closed; a later `done` keeps it an error | same | `conformance/cli/streams/error-mid-turn`, `turn-crash`; `nym-core/tests/reducer.rs::an_error_then_a_done_stays_an_error` (drawing: D58) |
| EV38 | `error` code `cancelled`: `Stopped.` marker, running tools cancelled, no error record, not terminal | same | `conformance/cli/streams/stop-mid-turn`, `resume-stopped`; `nym-core/tests/reducer.rs::a_cancelled_error_ends_the_turn_as_stopped` |
| EV39 | `error` codes `restored`, `withdrawn` and the client's `queue_observer_lost` end a queued message's own stream; never reduced | same | `nym-core/src/steering/observer.rs::an_error_before_any_pickup_ends_the_request`, `::a_stream_that_never_said_how_it_ended_is_lost`; `conformance/cli/queues/stop-restore-first.json`, `stranded-withdrawn.json`, `observer-lost-without-receipt.json` |
| EV40 | `turn_lost` after a rejoin gives up: fixed text, details `api_url` and `cause` | same | `nym-core/tests/turn_protocol.rs::a_lost_turn_is_an_error_naming_where_it_was_lost`, `nym-cli/tests/chat_pty.rs::a_turn_the_backend_lost_is_reported_and_the_prompt_works_again` |
| EV41 | `done`: context stats, model, tool count; `cancelled` status cancels running tools; first title names an untitled thread | same | `nym-core/tests/reducer.rs::a_cancelled_done_cancels_the_running_tools`, `nym-cli/src/chat/model/tests.rs::the_first_title_a_turn_reports_names_an_untitled_thread` |
| EV42 | Session usage: a `done` without figures re-adds the previous turn's tokens | deviation | D51; `nym-core/tests/reducer.rs::a_done_without_figures_adds_no_usage`, `::usage_accumulates_from_done_only` |
| EV43 | Notice texts: `output_truncated`, `image_input_unsupported`, `thinking_display_unsupported`, `hook_activity` | same | `nym-core/src/event.rs::notice_events_carry_python_text_and_dedupe_keys`; differential |
| EV44 | Notice texts: `auth_prompt`, `auth_prompt_resolved` (none when `via: command`), `auth_prompt_cancelled` (none for user cancels) | same | `nym-core/src/event.rs::notice_events_carry_python_text_and_dedupe_keys`; differential (resolved, cancelled) |
| EV45 | Notice texts: `ui_prompt`, `workflow_approval`, `workflow_approval_resolved`, `workflow_run_finished` (none on success) | same | differential (all four) |
| EV46 | Dedupe keys (`auth_prompt*` by prompt and announce id; `ui_prompt`/`workflow_*` by prompt or record id; run by `run_id`): shown once since the last compaction | same | `nym-core/tests/reducer.rs::an_announcement_that_arrives_twice_is_shown_once` |
| EV47 | Eight silent types render nothing | same | `turn_resumed`, `empty_turn`, `response_refused`: differential, `nym-core/src/event.rs::notice_events_carry_python_text_and_dedupe_keys`; the other five: read in code: `nym-core/src/event.rs` (`SILENT_TYPES`; no test) |
| EV48 | Rejoin: status read at once, attach from the last `seq` shown, wait 2 s times the attempt up to 15 s, 20 checks, count restarts when events flow; a thread running nothing or a 404/410 gives up | same | `nym-core/tests/turn_protocol.rs::rejoining_checks_the_status_at_once_and_attaches_from_the_last_seq_shown`, `::a_status_that_cannot_be_read_waits_two_seconds_more_each_time_up_to_fifteen`, `::events_that_flow_start_the_attempt_count_again`, `::a_thread_running_nothing_gives_the_turn_up_after_one_check`, `::a_turn_the_server_no_longer_holds_is_lost_at_once`; `nym-cli/tests/chat_pty.rs::a_dropped_stream_is_rejoined_with_nothing_lost_or_printed_twice` |
| EV49 | A clean end without a terminal on a held turn is rejoined; a terminal ends the turn however the body ends; a stream that never held a turn, or showed `prompt_queued`, is finished | same | `nym-core/tests/turn_protocol.rs::turn_started_is_the_streams_identity_not_an_event`, `::a_terminal_event_ends_the_turn_however_the_body_ends`, `::a_clean_end_that_never_held_a_turn_is_finished`, `::only_prompt_queued_proves_a_queued_request` |
| EV50 | A stream lost before `turn_started` rejoins whatever turn holds the thread (#737 defect 9) | deviation | D67; `nym-core/tests/turn_protocol.rs::a_stream_lost_before_the_turn_was_named_is_never_rejoined`, `::a_queued_request_whose_stream_drops_is_over_and_is_not_called_lost`, `nym-cli/src/turn_io.rs::a_stream_lost_before_its_turn_was_named_is_never_rejoined` |
| EV51 | Rejoin after the turn's end, wait after the last attempt, replayed duplicates | deviation | D68; `nym-core/tests/turn_protocol.rs::the_turns_end_finishes_the_rejoin_however_its_stream_then_ends`, `::twenty_status_checks_without_the_turn_give_it_up_with_no_wait_after_the_last`, `::events_after_the_cursor_are_shown_once_and_advance_it` |
| EV52 | Nothing on screen says a lost stream is being rejoined | deviation | D69; `nym-cli/src/chat/model/tests.rs::a_lost_stream_shows_until_it_is_rejoined` |
| EV53 | Another turn holding the thread is waited out to the last attempt | deviation | D70; `nym-core/tests/turn_protocol.rs::another_turn_holding_the_thread_ends_the_rejoin_at_once`, `nym-cli/src/turn_io.rs::another_turn_holding_the_thread_ends_the_rejoin_after_one_check` |
| EV54 | Activity phase: Processing turns Formulating after 1.0 s quiet (not for a reasoning call); Typing turns Finalizing after 1.5 s; Thinking, Compacting, Waiting, Processing results | same | `nym-cli/src/chat/model/tests.rs::the_activity_changes_phase_the_moment_a_quiet_time_is_up`, `::the_activity_follows_the_reply`, `::a_turn_whose_reply_is_over_reads_as_busy_until_it_ends` |
| EV55 | Turn timing: length when the start was seen; a turn joined mid-way gets an outcome and no length; a redundant ending changes nothing | same | `nym-core/tests/settled.rs::a_turn_joined_mid_way_has_an_outcome_and_no_duration`, `::a_finished_turn_records_its_summary_once`, `::an_errored_turn_summary_takes_the_figures_of_its_done` |
| EV56 | History loader: stored history builds its own shapes | deviation | D50; `nym-core/tests/history.rs::a_plain_reply_loads_as_it_streamed`, `::a_message_absorbed_mid_turn_loads_as_it_streamed`, `nym-core/tests/corpus.rs::every_history_loads_to_its_expected_state` |
| EV57 | Server text kept as sent in the state | deviation | D54; `nym-core/tests/reducer.rs::server_text_is_cleaned_on_its_way_into_the_transcript`, `::an_escape_sequence_cut_across_two_chunks_cleans_as_if_whole` |
| EV58 | Output after a finished turn can change earlier entries | deviation | D56; `nym-core/tests/settled.rs::output_after_a_finished_turn_opens_a_new_reply_below_its_summary` |

## 10. Account feed event types

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| FD01 | Subscribes `GET /autonomous/stream` with `user_id` and `client_id`, Act-As the signed-in user | same | `nym-protocol/tests/client.rs::the_feed_subscribes_as_this_process_and_names_the_act_as_user` |
| FD02 | Client id only on the feed; mutating requests carry none, so the client's own events come back | deviation | D45; `nym-protocol/tests/client.rs::every_request_carries_token_client_id_user_agent_and_act_as`, `::every_client_in_the_process_sends_the_same_client_id` |
| FD03 | Feed stream has no bound | deviation | D46; `nym-protocol/tests/client.rs::the_feed_has_no_length_bound_only_an_idle_one`, `nym-cli/src/chat/feed.rs::a_payload_too_large_to_read_is_skipped_and_the_feed_goes_on` |
| FD04 | `fanout` copies dropped, read from the raw payload with Python truthiness | same | `nym-cli/src/chat/feed.rs::the_copy_mark_is_read_from_the_raw_payload`, `nym-core/src/watch/tests.rs::a_feed_event_reads_its_fanout_mark_and_task_with_pythons_truth`, `nym-cli/src/chat/model/tests.rs::copies_made_for_queued_prompts_change_nothing` |
| FD05 | `cli_config` is client-scoped: handled whatever thread is open | same | `nym-cli/src/chat/model/tests.rs::an_agents_status_bar_command_is_handed_to_the_loop_whatever_thread_is_open`, `::a_status_bar_command_without_a_type_is_still_answered` |
| FD06 | `statusbar_get`/`statusbar_set` decided against the layout as saved now, persisted, applied, announced and acknowledged at `POST /cli-config/{id}/result`; a save failure applies nothing and tells the agent | same | `nym-cli/src/chat/mod.rs::an_agents_bar_command_is_decided_against_the_layout_as_saved_now`, `nym-cli/tests/chat_pty.rs::a_pushed_layout_that_cannot_be_saved_is_not_applied_and_the_agent_is_told`, `nym-protocol/tests/client.rs::a_cli_config_answer_is_posted_as_given_to_the_commands_own_route`, `nym-cli/src/chat/model/tests.rs::a_saved_layout_change_is_applied_and_announced` |
| FD07 | A pushed `script:` segment is refused | same | `nym-cli/tests/script_pty.rs::a_script_segment_an_agent_pushes_is_refused_and_never_runs` |
| FD08 | Thread filter: events of other threads (and with no thread open) dropped | same | `nym-cli/src/chat/model/tests.rs::a_new_title_for_the_open_thread_is_shown_and_other_threads_are_ignored`, `::with_no_thread_open_feed_events_about_no_thread_are_not_this_sessions` |
| FD09 | An `error` with no thread is a 5 s warning notice (first line) | deviation | D78; `nym-cli/src/chat/model/tests.rs::an_error_on_the_feed_about_no_thread_is_said_once` |
| FD10 | `thread_updated` with a title retitles the open thread | same | `nym-cli/src/chat/model/tests.rs::a_new_title_for_the_open_thread_is_shown_and_other_threads_are_ignored`; `nym-cli/tests/chat_pty.rs::the_feed_renames_the_thread_closes_a_prompt_answered_elsewhere_and_answers_a_bar_command` |
| FD11 | Other unknown feed types dropped silently | deviation | D06 (named in its State only, U1): `nym-cli/src/chat/model/tests/watching.rs::u1_an_unknown_event_on_the_feed_or_a_watched_stream_is_counted_and_the_session_goes_on` |
| FD12 | `task_started` for the open thread: marker `Autonomous task started:`/`Autonomous TODO started:` and a new reply, drawn from the feed | deviation | D06 (attach; feed draws only a task with nothing to attach); `nym-cli/src/chat/model/tests/watching.rs::w1_a_scheduled_task_is_drawn_once_from_its_stream_behind_its_marker`, `::w7_a_task_with_no_turn_to_attach_is_drawn_from_the_feed_until_its_completion`; `conformance/cli/watch/scheduled-task` |
| FD13 | `task_completed`: adds only text not already streamed; empty content with `error_message` reads `Task failed: <message>`; error record `autonomous_task_error` | same | `nym-core/tests/reducer.rs::a_task_completion_adds_only_what_was_not_streamed`, `::a_task_completion_after_an_absorbed_message_opens_a_new_reply`, `nym-core/tests/settled.rs::a_task_completion_after_its_done_repeats_nothing`; differential (3 cases with empty content and `error_message`) |
| FD14 | Every feed event of the open thread goes through the reducer, whatever task (#654 gap 1) | deviation | D06; `nym-core/src/watch/tests.rs::w8_a_turn_attached_takes_nothing_from_the_feed`, `::w8_an_own_turn_on_screen_takes_nothing_from_the_feed` |
| FD15 | A run's late `task_completed` lands on the next turn (#642 gap 2) | deviation | D06; `nym-core/src/watch/tests.rs::w7_another_tasks_completion_does_not_end_the_turn_drawn_from_the_feed`, `::the_feeds_late_tail_of_a_turn_attached_at_open_changes_nothing` |
| FD16 | A background turn's `context_usage` moves the context bar; session usage never changes | deviation | D25; `nym-cli/src/chat/model/tests/watching.rs::w1_a_scheduled_task_is_drawn_once_from_its_stream_behind_its_marker` |
| FD17 | `message_added`: a diagnostic, ignored | deviation | D06, D138 (another device's message is looked for and its turn attached); `nym-core/src/watch/tests.rs::w2_another_devices_message_is_echoed_then_its_turn_attached`, `::a_message_of_the_assistant_or_a_fanout_copy_starts_no_lookup` |
| FD18 | Reconnect waits about 1 s every time (#737 defect 6) | deviation | D23; `nym-cli/src/chat/feed.rs::the_delay_doubles_up_to_its_cap`, `::a_lost_feed_is_said_once_and_reconnected_with_a_growing_wait` |
| FD19 | A failed feed connection becomes an error with no thread: a 5 s warning on every retry | deviation | D23 (bar segment `disconnected` while down); `nym-cli/src/chat/model/tests.rs::the_feeds_state_is_the_connection_shown` |
| FD20 | Events published while the feed is down are lost; nothing looks again (#642 gap 1) | deviation | D138, D133 (status and prompt lists read when the feed comes back); `nym-core/src/watch/tests.rs::w13_the_feed_back_with_nothing_on_screen_looks_once`, `nym-cli/src/chat/model/tests/watching.rs::w13_a_turn_found_when_the_feed_came_back_is_drawn_after_reading_the_thread_again` |
| FD21 | A turn that ran entirely while the feed was down is not shown until the thread is opened again | same | read in code: `nym-core/src/watch/mod.rs` (`feed_up` looks for a live turn only; no test); #736 follow-up, `m5-results.md` section 5 |
| FD22 | `hook_approval`/`fallback_prompt` arrive on the feed only and open forms for the open thread | deviation | D133, D134 (rows BG13 to BG22) |
| FD23 | Each connection's events stay with it (a new feed never delivers the old one's) | same | `nym-cli/src/chat/feed.rs::a_new_connections_feed_never_carries_what_the_old_one_sent` |

## 11. Rendering

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| RN01 | Reply prose is wrapped to the width inside the reply gutter | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__paragraphs_40`, `snapshots__paragraphs_80`) |
| RN02 | Soft breaks join words; a hard break (two spaces or a trailing backslash) breaks the row | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__paragraphs_*`), `nym-render/tests/regressions.rs::a_trailing_backslash_holds_its_word_until_the_next_line`, `nym-render/tests/regressions.rs::definitions_in_different_containers_get_no_hard_break` |
| RN03 | HTML entities and backslash escapes decode (`&amp;`, `&copy;`, `&#42;`, `\*`) | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__paragraphs_*`, fixture `paragraphs.md` line 9) |
| RN04 | Strong, emphasis and strikethrough are styled inline | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__paragraphs_*`, `snapshots__mixed_*`) |
| RN05 | Inline code is styled and wraps like a word run | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__paragraphs_*`) |
| RN06 | Bullet lists use `•` with nested indentation; tight and loose lists look alike | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__lists_40`, `snapshots__lists_80`), `nym-render/tests/behaviors.rs::tight_and_loose_lists_look_the_same` |
| RN07 | Ordered list markers have no period (`1 item`) | deviation | D09 |
| RN08 | Block quotes carry a `▌ ` bar | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__mixed_*`, `snapshots__code_in_list_*`) |
| RN09 | ATX headings are styled by level (`NymeriaHeading`) | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__mixed_*`) |
| RN10 | Setext headings (`===` or `---` under a paragraph) | deviation | D24 |
| RN11 | A thematic break draws a rule (`NymeriaHR`) | same | `nym-render/tests/behaviors.rs::a_dash_line_after_a_paragraph_is_a_rule_and_changes_nothing_above_it` |
| RN12 | An inline link shows as `text (url)` (Rich, `hyperlinks=False`, rich_markdown.py:195) | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__links_40`, `snapshots__links_80`) on a terminal without hyperlinks (with them: TH10) |
| RN13 | An autolink or bare email shows its text and its target: `url (url)`, `a@b (mailto:a@b)` | gap | unfiled; difference with no deviation file: shown once, the target suffix left out when it equals the text (`nym-render/src/markdown/parse.rs` `text_is_dest`) |
| RN14 | An image shows as `🌆 alt` (Rich `ImageItem`, no URL) | gap | unfiled; difference with no deviation file: shown as `alt (url)` like a link |
| RN15 | Reference link definitions | deviation | D31 |
| RN16 | Raw HTML, `<br>`, `<kbd>` | deviation | D32 |
| RN17 | Tables draw in Rich's SIMPLE box with a styled header (`NymeriaTable`) | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__table_40`, `snapshots__table_80`) |
| RN18 | A table header without a leading pipe still starts a table | deviation | D43 |
| RN19 | Rows are padded with spaces to the full width | deviation | D07 |
| RN20 | Code blocks are indented and hard-wrapped, with no label | deviation | D08 |
| RN21 | Code is highlighted with the nord theme | same | `nym-render/tests/syntect.rs::loads_lazily_and_highlights_with_state_across_lines` |
| RN22 | Fence handling: a shorter fence does not close a longer one; a fence in a list item ends with the item | same | `nym-render/tests/behaviors.rs::eb16_a_shorter_fence_does_not_close_a_longer_one`, `nym-render/tests/behaviors.rs::eb16_a_fence_in_a_list_item_ends_with_the_item` |
| RN23 | Streamed code is held until its fence closes | deviation | D12 (`nym-render/tests/behaviors.rs::eb16_code_lines_commit_before_the_fence_closes`) |
| RN24 | One blank row between blocks | same | `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__mixed_*`); m1-results.md line 22 (five real threads compared) |
| RN25 | While streaming, the unfinished paragraph is the only provisional text | same | `nym-render/tests/behaviors.rs::eb15_plain_paragraph_shows_at_most_one_provisional_row` |
| RN26 | Open markup (bold, code span, link) holds its rows until it closes | same | `nym-render/tests/behaviors.rs::eb15_open_bold_holds_its_rows`, `nym-render/tests/behaviors.rs::eb15_open_code_span_holds_its_rows`, `nym-render/tests/behaviors.rs::eb15_open_link_holds_its_rows` |
| RN27 | A table is shown only once it is complete | same | `nym-render/tests/behaviors.rs::eb17_nothing_of_a_table_commits_before_it_is_complete` |
| RN28 | A block quote or loose list is committed as one whole block (the block splitter) | gap | unfiled; difference with no deviation file: committed per leaf block as it completes, recorded only as a finding in m0-results.md section 3 ("Lists and quotes commit per leaf") |
| RN29 | Ordered list markers are padded to the widest number, so a list waits until it is whole | dropped | Each marker takes its own width so items stream; m0-results.md section 3; `nym-render/tests/snapshots.rs::fixtures_render_as_reviewed` (`snapshots__lists_*`) |
| RN30 | The output does not depend on how the stream was chunked, and history replay equals the live render | same | `nym-render/tests/properties.rs::any_chunking_commits_the_same_rows`, `nym-render/tests/properties.rs::replay_matches_a_fresh_render`, `nym-render/tests/properties.rs::width_change_mid_stream_loses_nothing`, `nym-render/tests/transcript_live.rs::every_frame_of_every_fixture_equals_the_render_from_data` |
| RN31 | The user's message is echoed with its prompt marker and an attachment count | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__user_echo_unicode`, `transcript_snapshots__user_echo_ascii`) |
| RN32 | The echo collapses whitespace | deviation | D11 |
| RN33 | Reasoning shows as a one-line thinking preview | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__reasoning_preview_*`) |
| RN34 | Verbose mode prints the reasoning text | deviation | D61 (`transcript_snapshots__reasoning_verbose_*`) |
| RN35 | Progress updates print with their label inside the reply | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__reply_*`) |
| RN36 | Blank rows around progress updates | deviation | D61 |
| RN37 | A dispatched reply is headed `Response from <title> (<short id>)` | same | `nym-render/tests/transcript_snapshots.rs::corpus_turns_render_as_reviewed` (`transcript_snapshots__corpus_dispatched`) |
| RN38 | A tool row: icon or status marker, name, argument preview, duration, result preview, on one row | same | `nym-render/tests/transcript_snapshots.rs::corpus_turns_render_as_reviewed` (`transcript_snapshots__corpus_tool-call`), `nym-cli/tests/chat_pty.rs::a_running_tool_shows_its_time_passing_and_lands_as_one_row` |
| RN39 | The argument preview is bare tokens or compact JSON | same | `nym-render/src/transcript/tool_row.rs::arguments_are_bare_tokens_or_json` |
| RN40 | Argument previews escape non-ASCII characters | deviation | D10 |
| RN41 | Result previews drop control and escape sequences | same | `nym-render/src/transcript/tool_row.rs::previews_drop_what_a_terminal_would_act_on` |
| RN42 | Tool durations formatted as the Python client formats them | same | `nym-render/src/transcript/tool_row.rs::durations_read_like_the_python_client` |
| RN43 | An errored tool row shows its error preview; a cancelled one is marked `!` and says `cancelled` | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__reply_*`) |
| RN44 | A running row is printed when the screen needs room and its finished row follows | same | `nym-render/tests/transcript_frontier.rs::running_rows_committed_for_room_are_followed_by_their_finished_rows`, `nym-render/tests/transcript_frontier.rs::a_running_row_stays_live_while_there_is_room` |
| RN45 | Parallel tool calls get one row each in call order | same | `nym-render/tests/transcript_snapshots.rs::corpus_turns_render_as_reviewed` (`transcript_snapshots__corpus_parallel-tools`) |
| RN46 | Artifacts: a suffix on the tool row in the live render | deviation | D61 (`nym-render/tests/transcript_frontier.rs::an_artifact_sent_after_its_tool_result_is_in_the_printed_row`) |
| RN47 | The tool icon comes from the theme | same | `nym-render/src/theme.rs::a_tool_icon_is_one_character_one_cell_wide` |
| RN48 | Verbose mode prints full arguments, results and context rows | deviation | D61 |
| RN49 | The autonomous-turn marker carries a time | deviation | D57 |
| RN50 | Queued, absorbed and stopped markers | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__notices_*`), `nym-render/tests/transcript_snapshots.rs::corpus_turns_render_as_reviewed` (`transcript_snapshots__corpus_queued-absorbed`) |
| RN51 | System notices print as a rule with the time | deviation | D57 |
| RN52 | The compaction notice text | same | `nym-render/tests/transcript_snapshots.rs::corpus_turns_render_as_reviewed` (`transcript_snapshots__corpus_compaction-auto-resume`) |
| RN53 | Iteration-limit and provider-fallback notices | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__notices_*`) |
| RN54 | The tools-reloaded notice | deviation | D61 |
| RN55 | A notice mid-reply prints where it came live, but a redraw or a replay moves it below the reply | deviation | D66; `nym-render/tests/transcript_frontier.rs::a_notice_that_comes_mid_reply_is_printed_where_it_came_once_the_reply_goes_on`, `nym-core/tests/settled.rs::notes_mid_reply_stay_above_what_streams_after_them` |
| RN56 | A stream error prints in the transcript | deviation | D58 |
| RN57 | Diagnostics and errors are written to stderr | dropped | PLAN.md 4.3 ("The client writes nothing to stderr while interactive"); D55 |
| RN58 | A turn ends with a blank row and the turn-summary line (rich_repl.py:1428-1438) | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__turn_summaries_*`); read in code: `nym-render/src/transcript/mod.rs` `summary_rows` |
| RN59 | A stopped or failed turn says so in the summary, and a failed one drops tokens per second | same | `nym-render/tests/transcript_snapshots.rs::entry_kinds_render_as_reviewed` (`transcript_snapshots__turn_summaries_*`) |
| RN60 | The turn summary is never replayed from history (rich_repl.py:1446-1451) | deviation | D73 (a reprint draws from data; a resumed history has no summary) |
| RN61 | Welcome panel: boxed, titled, the wolf, clamped to 79 columns | same | `nym-render/tests/transcript_snapshots.rs::welcome_panels_render_as_reviewed` (`transcript_snapshots__welcome_*`), `nym-render/tests/transcript_properties.rs::the_welcome_panel_fits_at_every_width` |
| RN62 | Welcome rows Thread to Backend, then CONFIG and WARNING rows | same | `nym-render/tests/overview_inputs.rs::the_fixture_overview_fills_the_panel_as_the_python_client_does`, `transcript_snapshots__welcome_*` |
| RN63 | Welcome panel details that differ | deviation | D59 |
| RN64 | Provider, thinking and context labels fall back to the backend configuration | deviation | D30 |
| RN65 | Command output: aligned rows, tables, fences, lists, the level glyph, the error voice | same | `nym-render/tests/exchange_output.rs::aligned_rows_tables_fences_and_lists_are_drawn_as_the_python_client_draws_them`, `nym-render/tests/exchange_output.rs::an_error_result_shows_in_the_error_voice_and_the_level_is_the_fallback`, `transcript_snapshots__command_exchanges_*` |
| RN66 | Command output details (glyph wrap, bare `**Done.**`, links, fences drawn as markdown, indented first line as code) | deviation | D90 |
| RN67 | Command output is not echoed and not kept on replay | deviation | D89 |
| RN68 | ASCII mode renders markdown through a separate line renderer, not Rich (markdown.py:88) | gap | unfiled; difference with no deviation file: one renderer, ASCII changes only the glyphs |
| RN69 | ASCII mode replaces bullets, dashes, curly quotes and non-breaking spaces inside the text (markdown.py:240 `_ascii_line`) | gap | unfiled; the text keeps its characters, only drawn chrome turns ASCII |
| RN70 | ASCII chrome: rules, markers and glyphs | same | `transcript_snapshots__*_ascii` (all four snapshot tests in `nym-render/tests/transcript_snapshots.rs`), `nym-render/tests/composer_rows.rs::ascii_terminals_get_ascii_rules_and_glyph`, `nym-render/tests/snapshots.rs::ascii_glyphs_and_terminal_hyperlinks` |
| RN71 | The theme's 23 drawn slots default to the Python colors | same | `nym-render/src/theme.rs::every_drawn_slot_defaults_to_the_python_clients_color` |
| RN72 | Markdown element styles come from theme slots | same | read in code: `nym-render/src/theme.rs` (no test) |
| RN73 | `cli.json` theme overrides; bad entries skipped | same | `nym-render/src/theme.rs::overrides_color_their_slot_and_bad_entries_are_skipped`, `nym-render/src/theme.rs::slots_and_colors_read_as_the_python_client_reads_them` |
| RN74 | Colors are reduced to the terminal's depth | same | `nym-term/src/encode.rs::colors_reduce_to_the_terminal_depth`, `nym-term/src/encode.rs::gray_maps_to_the_gray_ramp_not_the_cube` |

## 12. The status bar

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| SB01 | Default segments and order | same | `nym-render/tests/status_layout.rs::key_names_are_the_python_clients`, `nym-render/tests/transcript_properties.rs::missing_data_leaves_segments_out` |
| SB02 | A segment with no data is left out, with its separator | same | `nym-render/tests/transcript_properties.rs::missing_data_leaves_segments_out`, `nym-render/tests/transcript_snapshots.rs::status_bars_render_as_reviewed` (`transcript_snapshots__status_bar_*`) |
| SB03 | Too narrow: segments drop by priority, the notice stays | same | `nym-render/tests/transcript_properties.rs::the_bar_drops_by_priority_and_keeps_its_notice`, `nym-render/tests/transcript_properties.rs::any_bar_renders_a_clean_row_that_fits` |
| SB04 | The notice is cut to 60 columns, never below 20 | same | `nym-render/tests/transcript_properties.rs::the_bar_drops_by_priority_and_keeps_its_notice` |
| SB05 | A notice of three cells or fewer | deviation | D60 |
| SB06 | Activity phases and labels follow the turn, compaction included | same | `nym-cli/src/chat/model/tests.rs::the_activity_follows_the_reply`, `nym-cli/src/chat/model/tests.rs::the_activity_changes_phase_the_moment_a_quiet_time_is_up`, `nym-cli/src/chat/model/tests.rs::a_compaction_shows_as_compacting_until_it_is_over` |
| SB07 | Activity detail: a bare `thread lock` or `thread lock: <holder>`, and a compaction's own message (indicator.py:289-304) | gap | unfiled; difference with no deviation file: `nym-cli/src/chat/model.rs` `activity` shows neither, and times every phase from the turn start |
| SB08 | Spinner frames advance every 100 ms during a turn | same | `nym-cli/src/chat/screen.rs::the_spinner_moves_while_a_turn_runs` |
| SB09 | The bar repaints every 100 ms while idle | dropped | Nothing is written at rest; PLAN.md section 5 and m0-results.md; `nym-cli/tests/chat_pty.rs::an_idle_session_writes_nothing_to_the_terminal`, `nym-cli/tests/chat_pty.rs::an_idle_session_writes_nothing_after_a_turn_either` |
| SB10 | Notices last 6 s and carry a level prefix and color | same | `nym-cli/src/chat/model/tests.rs::a_session_at_rest_has_nothing_to_wake_for` (`NOTICE_TTL`), `transcript_snapshots__status_bar_*` |
| SB11 | The latest stream error shows as an `Error:` notice | gap | unfiled; no error-level bar notice is ever set (`nym-cli/src/chat/model.rs` sets info and warning only); the error is in the transcript (D58) |
| SB12 | Context shown as a percentage of the compaction trigger | same | `nym-render/tests/transcript_snapshots.rs::status_bars_render_as_reviewed` (`transcript_snapshots__status_bar_*`, `ctx 91%`) |
| SB13 | Context turns warning at 80% and error at 95% | same | read in code: `nym-render/src/status.rs` `context_piece` (no test) |
| SB14 | Token counts are cut, not rounded | same | `nym-render/src/status.rs::token_counts_are_cut_not_rounded` |
| SB15 | The trigger falls back to local settings | deviation | D30 |
| SB16 | Queued prompt count | same | `transcript_snapshots__status_bar_*` |
| SB17 | The thread title is cut to 30 columns | same | `nym-render/src/status.rs::long_titles_and_models_are_cut_to_their_caps` |
| SB18 | Values shown before the overview arrives | deviation | D60 |
| SB19 | The model is cut to 40 columns | same | `nym-render/src/status.rs::long_titles_and_models_are_cut_to_their_caps` |
| SB20 | Reasoning reads `think <effort>` or `think on` (app.py:1093) | same | `nym-cli/src/chat/screen.rs::a_hint_from_a_command_is_in_the_bar_at_once` |
| SB21 | Tokens per second of the last turn | same | `transcript_snapshots__status_bar_*` |
| SB22 | Connection reads `api <N>ms` or `disconnected` and ranks right after the activity | same | `transcript_snapshots__status_bar_*`, `nym-cli/src/chat/model/tests.rs::the_feeds_state_is_the_connection_shown` |
| SB23 | Connection reads `api error` when the probe fails with an answer (header.py:43) | gap | unfiled; never produced, the bar shows `disconnected` |
| SB24 | Connection reads `local` in-process | dropped | D19 (API only) |
| SB25 | The working directory keeps its end from a separator | same | `nym-render/src/status.rs::cwd_keeps_its_end_from_a_separator` |
| SB26 | Extra segment `turn_time` says how the turn ended | same | `nym-cli/src/chat/screen.rs::a_bar_that_shows_the_last_turns_time_says_how_it_ended`, `nym-render/src/status.rs::durations_read_as_python_formats_them` |
| SB27 | Extra segments `cost`, `context_window`, `context_bar`, `brand` | same | read in code: `nym-render/src/status.rs` (no test) |
| SB28 | `context_bar` glyphs in ASCII mode | deviation | D60 |
| SB29 | Group `context` expands in place; a segment named twice shows once | same | `nym-render/tests/status_layout.rs::a_group_expands_in_place_and_a_segment_named_twice_shows_once` |
| SB30 | `text:` segments and reference spelling | same | `nym-render/tests/status_layout.rs::refs_parse_as_the_python_client_normalizes_them` |
| SB31 | `script:` segments: the command gets a JSON snapshot on stdin, its first non-blank line shows, each command runs once per refresh, a hung one is killed | same | `nym-core/src/script.rs::s6_the_snapshot_carries_the_python_clients_keys_in_its_order`, `nym-render/tests/status_layout.rs::every_script_command_of_the_three_bars_runs_once_in_first_seen_order`, `nym-render/tests/status_layout.rs::a_script_segment_shows_its_commands_last_line_cleaned_and_nothing_before_one`, `nym-cli/tests/script_pty.rs::a_script_segment_typed_here_shows_its_first_line_and_reads_the_session`, `nym-cli/tests/script_pty.rs::a_command_that_hangs_is_killed_with_its_child_and_the_session_goes_on` |
| SB32 | Script output cleaning, process group, busy handling, Windows `.cmd` | deviation | D128 |
| SB33 | `script:` segments show in the end-of-turn summary line (repl_runtime.py:976) | gap | #736 (milestone 4 follow-up); parity/README.md open gaps |
| SB34 | Three bars: the status bar, one under the composer, the turn summary | same | `nym-cli/src/chat/screen.rs::a_bar_set_under_the_composer_is_drawn_under_it`, `nym-render/tests/status_layout.rs::statusbar_set_pins_hides_and_resets_one_bar_at_a_time` |
| SB35 | Layouts persist in `cli.json` `status_bar`; the default writes nothing | same | `nym-render/tests/status_layout.rs::a_section_reads_as_the_python_loader_reads_it`, `nym-render/tests/status_layout.rs::a_layout_writes_the_python_shape_and_the_default_writes_nothing` |
| SB36 | `off`, `none`, `hidden` hide a bar; bad requests refused with the Python wording | same | `nym-render/tests/status_layout.rs::statusbar_set_pins_hides_and_resets_one_bar_at_a_time`, `nym-render/tests/status_layout.rs::every_refusal_answers_with_the_python_wording_and_changes_nothing` |
| SB37 | A layout that cannot be saved over an unreadable `cli.json` | deviation | D75 (`nym-render/tests/status_layout.rs::a_layout_that_could_not_be_saved_is_reported_as_python_reports_it`, `nym-cli/tests/chat_pty.rs::a_pushed_layout_that_cannot_be_saved_is_not_applied_and_the_agent_is_told`) |
| SB38 | With the saved backend down, the bar shows it and the session connects when it appears | same | `nym-cli/tests/session_pty.rs::a_saved_login_whose_backend_is_down_waits_and_connects_when_it_appears` (wording: Differences; retry interval: CN11) |

## 13. Messages during a turn

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| TQ01 | A plain message typed while a stream on screen holds the thread (its `turn_started` seen) is sent into the turn at once, not echoed, and listed | same | `nym-core/src/steering/tests.rs::a_message_typed_while_the_turn_holds_the_thread_is_sent_into_it_and_listed`, `nym-cli/tests/chat_pty.rs::typing_during_a_stream_is_kept_and_a_message_submitted_meanwhile_goes_into_the_turn`; `conformance/cli/queues/two-quick-messages.json` |
| TQ02 | Before the turn shows it holds the thread, a message waits locally and runs next | same | `nym-core/src/steering/tests.rs::a_message_typed_before_the_turn_shows_it_holds_the_thread_waits_and_runs_next`; `conformance/cli/queues/typed-before-the-turn-holds-the-thread.json` |
| TQ03 | Files, a leading `@` or a command wait in the local deque and hold everything behind them | same | `nym-core/src/steering/tests.rs::files_a_leading_at_or_a_command_wait_here_and_hold_what_follows`; `conformance/cli/queues/attachment-holds-the-line.json`, `mention-waits.json` |
| TQ04 | One unanswered steered message at a time: the next waits for the first's receipt or outcome | same | `nym-core/src/steering/tests.rs::a_second_quick_message_waits_until_the_first_is_answered`; `conformance/cli/queues/two-quick-messages.json` |
| TQ05 | What waits locally starts after the turn, in order, one turn at a time | same | `nym-cli/src/chat/model/tests.rs::a_message_submitted_during_a_turn_waits_and_follows_it`, `::a_message_never_jumps_ahead_of_ones_already_waiting`, `::a_message_queued_during_a_turn_is_listed_until_it_goes` |
| TQ06 | A steered message leaves the panel only when the turn on screen shows it (`prompt_injected`), where it is echoed; a receipt after the injection settles it | same | `nym-core/src/steering/tests.rs::a_message_leaves_the_panel_only_when_the_turn_on_screen_shows_it`, `::a_message_the_turn_showed_before_its_receipt_is_done_when_the_receipt_comes`; `conformance/cli/queues/picked-up-before-the-receipt.json`, `absorbed-at-a-boundary.json`, `picked-up-out-of-sight.json` |
| TQ07 | A steered message that took the thread renders as its own turn after the one on screen | same | `nym-core/src/steering/tests.rs::a_message_that_took_the_thread_renders_after_the_turn_on_screen`; `conformance/cli/queues/message-becomes-its-own-turn.json` |
| TQ08 | Queued panel: `queued N: text` rows, at most three plus `+K more queued`, padded, full height, last in the footer | deviation | D122; `nym-render/tests/queued_panel_rows.rs::past_three_messages_the_rest_are_counted_on_a_row_of_their_own`, `::short_of_room_fewer_messages_show_and_the_count_stays`, `nym-cli/src/chat/screen.rs::the_queued_panel_is_under_the_composer_above_the_slash_panel_and_never_in_scrollback` |
| TQ09 | A message held locally sets the status notice `Queued message (1)` / `Queued messages (N)`, cleared when idle | gap | unfiled: no such notice in the Rust client (grep); the count shows only in the panel and the `queued` segment |
| TQ10 | Down (no panel open) takes every queued message back: waits for receipts, withdraws each on the server, returns all in order, the turn goes on; `Taking queued messages back...` then the count | same | `nym-core/src/steering/tests.rs::recall_withdraws_what_the_backend_holds_and_returns_everything_in_order`, `::recall_waits_for_the_receipt_of_a_message_just_sent`, `::a_message_typed_during_a_recall_is_sent_once_it_is_over`, `nym-cli/tests/chat_pty.rs::down_takes_a_message_sent_into_the_turn_back_and_the_turn_goes_on`; `conformance/cli/queues/recall-partial-failure.json` |
| TQ11 | Stop keys Ctrl+C, Escape (after its chord wait) and `/stop`; one stop in flight, repeats swallowed | same | `nym-cli/src/chat/model/tests.rs::ctrl_c_during_a_turn_asks_to_stop_once`, `::escape_stops_a_turn_after_its_wait_and_a_split_arrow_key_stops_nothing`, `::the_clients_own_commands`, `nym-cli/tests/chat_pty.rs::ctrl_c_asks_for_a_stop_once_and_what_was_sent_into_the_turn_comes_back_once` |
| TQ12 | `Stopping...` while the stop is out; then `Stop requested`, `Nothing is running on this thread` or `Could not reach the backend to stop the turn` (warning), with `; N queued message(s) returned to the composer.` | same | `nym-core/src/steering/tests.rs::stop_with_one_sent_one_waiting`, `::a_stop_that_cannot_be_asked_still_returns_what_waits_here`, `nym-cli/src/chat/model/tests.rs::a_stop_hands_waiting_messages_back_and_sends_none`, `::a_turn_that_completes_while_the_stop_is_in_flight_sends_nothing_after_it`, `::a_stop_that_could_not_be_asked_says_so` |
| TQ13 | `Stop requested.` stays in the bar until replaced | deviation | D150; `nym-cli/src/chat/model/tests/watching.rs::stop_requested_leaves_the_bar_when_the_stopped_turn_settles` |
| TQ14 | The stop's `restored_prompts` and the `restored` error on a message's own stream return each text once, whichever comes first; other clients' prompts too | same | `nym-core/src/steering/tests.rs::a_stop_returns_each_queued_message_once_when_its_answer_comes_first`, `::a_stop_returns_each_queued_message_once_when_the_stream_restore_comes_first`, `::a_stop_returns_other_clients_prompts_too`; `conformance/cli/queues/stop-answer-first.json`, `stop-restore-first.json`, `other-clients-prompts-in-the-stop.json` |
| TQ15 | The local deque is drained into the composer at the stop; nothing is sent after it; a message typed while the stop is out waits for its answer | same | `nym-cli/src/chat/model/tests.rs::a_stop_hands_waiting_messages_back_and_sends_none`, `::a_message_submitted_while_a_stop_is_still_being_asked_waits_for_its_answer`; `conformance/cli/queues/typed-after-the-stop-answered.json` |
| TQ16 | A stop answered idle ends the turn the screen still shows (a background one) with a made-up `cancelled` then `done` | deviation | D06 (every turn on screen ends by its own stream or the feed's loss line); `nym-cli/src/chat/model/tests/watching.rs::a_watched_stream_ending_without_its_done_is_closed_here`; feed-drawn case not established |
| TQ17 | A message in flight at the stop that then takes the thread is stopped again; kept off screen and returned if cancelled before output, else shown (#596 residue) | same | `nym-core/src/steering/tests.rs::a_message_that_takes_the_thread_after_a_stop_is_stopped_and_returned`, `::a_late_turn_that_ran_before_its_stop_arrived_is_shown`; `conformance/cli/queues/late-turn-after-stop.json`, `late-turn-that-ran.json` (backend fix #597) |
| TQ18 | After an error or a stop, waiting messages go back to the composer and none is sent | deviation | D72; `nym-cli/src/chat/model/tests.rs::a_failed_turn_hands_waiting_messages_back`, `nym-core/src/steering/tests.rs::a_failed_turn_hands_back_what_waited_instead_of_sending_it`; `conformance/cli/queues/failed-turn-with-messages-waiting.json` |
| TQ19 | A stop answered "nothing running" before the turn took the thread is not sent again | deviation | D74; `nym-core/src/steering/tests.rs::a_stop_that_found_nothing_before_the_turn_took_the_thread_is_sent_again_when_it_does`, `nym-cli/src/chat/model/tests/steering.rs::a_stop_that_came_before_the_turn_took_the_thread_is_sent_again_when_it_does`; `conformance/cli/queues/stop-before-the-turn-took-the-thread.json` |
| TQ20 | Ctrl+C while the own request is only queued behind another turn stops the whole thread | deviation | D107; `nym-core/src/steering/tests.rs::a_stop_while_this_clients_request_is_only_queued_withdraws_it`, `nym-protocol/tests/mid_turn.rs::withdraw_tells_withdrawn_from_not_queued_and_any_other_answer_is_an_error`; `conformance/cli/queues/queued-only-request-withdrawn.json` |
| TQ21 | Three steering races (#737 defects 13 to 15: recall loses a reason, lost receipt returns a text twice, a late turn takes new messages) | deviation | D108; `conformance/cli/queues/observer-lost-during-a-recall.json`, `recall-across-a-rendered-turn.json`, `stop-answer-before-a-lost-receipt.json`, `lost-receipt-before-the-stop-answer.json`, `typed-while-a-late-turn-shows.json`; `nym-core/src/steering/tests.rs::nothing_is_sent_into_a_late_turn_shown_while_its_stop_is_out` |
| TQ22 | Thread switch with messages outstanding | deviation | D106; `nym-core/src/steering/tests.rs::a_thread_switch_returns_what_waited_and_lets_sent_messages_go`, `nym-cli/src/chat/model/tests/steering.rs::a_switch_lets_messages_sent_into_the_turn_go_once_they_reached_the_server`; `conformance/cli/queues/thread-switch-with-messages-outstanding.json` |
| TQ23 | A message left queued when the turn ends is withdrawn and returned once; a failed withdrawal comes back with a warning | same | `nym-core/src/steering/tests.rs::a_message_left_queued_when_the_turn_ends_is_withdrawn_and_returned_once`, `::a_stranded_message_whose_withdrawal_fails_comes_back_with_a_warning`; `conformance/cli/queues/stranded-withdrawn.json`, `stranded-unreachable.json`, `stranded-not-queued.json`, `stranded-withdrawn-stream-first.json` |
| TQ24 | A message stream lost before its receipt returns the text with `Message returned to the composer: ...`; after a receipt it stays listed | same | `nym-core/src/steering/tests.rs::a_stream_dropped_before_any_receipt_returns_the_message_with_a_warning`, `::a_stream_dropped_after_the_receipt_keeps_the_message_listed`; `conformance/cli/queues/observer-lost-without-receipt.json`, `observer-lost-after-receipt.json`, `observer-lost-then-turn-ends.json` |
| TQ25 | Stop and receipt orderings (stop before the receipt, without one, picked up first) settle each message once | same | `nym-core/src/steering/tests.rs::a_stop_naming_a_message_before_its_receipt_settles_it_when_the_receipt_comes`; `conformance/cli/queues/stop-before-the-receipt.json`, `stop-without-a-receipt.json`, `recall-racing-a-stop.json` |
| TQ26 | A steered message the server refuses (413, images into a busy thread) | deviation | D127; `nym-cli/src/turn_io.rs::a_message_the_server_refuses_for_its_files_says_so_from_the_code`, `::each_refusal_code_has_its_sentence_and_a_limit_reads_as_a_size` |
| TQ27 | The 34 queue scripts hold for both clients' machines | same | `nym-core/tests/queue_scripts.rs::every_queue_script_holds_for_the_steering_machine`, `::the_scripts_cover_the_races_the_plan_names` |

## 14. Attachments

Python sources: `Nymeria/nymeria/triggers/cli/input.py` (`parse_composer_submission` and helpers, 1041-1202; `ComposerCompleter`, 129-174), `Nymeria/nymeria/triggers/attachment_helpers.py`. Inventory: `inventory-rendering-input.md` 4.4. Shared vectors: `conformance/cli/attachments/parse.json` and `types.json`, held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`.

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| AT01 | An `@` token starts at the text's start or after white space and runs to the next white space; a mid-word `@` and a lone `@` are text (`input.py:61`, `:1155-1172`) | same | vectors `one-file`, `mid-word-at`, `lone-at`, `token-after-line-break`, `token-after-unicode-space` (`nym-core/tests/attach_fixtures.rs::each_message_gives_pythons_message_files_and_errors_unless_a_deviation_says_otherwise`); `nym-core/src/attach.rs::tokens_follow_python_white_space_and_skip_the_mid_word_at` |
| AT02 | The message's first token is a thread mention, kept as text and never a file (`input.py:1053-1056`, `:1145-1152`) | same | vectors `leading-mention`, `indented-mention`, `lone-token-naming-nothing`, `lone-token-naming-a-directory`; `nym-cli/src/chat/model/tests/attach.rs::a_line_without_a_token_goes_at_once_and_a_mention_or_a_word_naming_nothing_as_typed` |
| AT03 | A message that is one `@token` naming a file is still a mention (sent as the text, no file), and `@file` before text is a mention with nothing said | deviation | D123 |
| AT04 | A message whose stripped text starts with `/` is never scanned (`input.py:1048-1050`) | same | vector `slash-command` |
| AT05 | Every other token is a file path: one naming nothing refuses the message (`ping @bob`, `@pytest.fixture`) | deviation | D120, D129 |
| AT06 | A path with a space cannot be written (`@"my file"` looks for `"my`) | deviation | D120 |
| AT07 | A relative path resolves against the working directory, `~` and `~/...` against the home directory (`input.py:1161-1163`) | same | vectors `home-directory`, `word-that-exists`; `nym-core/src/attach.rs::a_path_is_resolved_and_printed_as_pathlib_prints_it` |
| AT08 | `~user` is expanded by `Path.expanduser` | deviation | D121 |
| AT09 | A file's type comes from the machine's MIME database (`mimetypes.guess_type`), then the extension table (`input.py:1197`) | deviation | D121 |
| AT10 | Allowed: JPEG, PNG, GIF, WebP images up to 10 MiB; PDF, TXT, MD, CSV, DOCX, XLSX documents up to 20 MiB; Python's sentences for an unsupported type and a file too large (`attachment_helpers.py:14-133`) | same | `conformance/cli/attachments/types.json`; `nym-core/tests/attach_fixtures.rs::the_type_lists_extension_table_and_caps_are_the_shared_ones`, `::each_file_is_sent_or_refused_as_python_decides`; vectors `unsupported-type`, `too-large` |
| AT11 | No cap on files per message (the bots' `MAX_FILES_PER_MESSAGE` is not applied here); a file named twice goes twice | same | vector `duplicate-file`; the absent cap is read in code only, no test: neither `nym-core/src/attach.rs` nor `nym-cli/src/attach_io.rs` counts files |
| AT12 | Every token is checked; a problem keeps the draft, the first one shows as a status-bar warning, and the prompt glyph takes the error color (`input.py:410-415`, `:1060-1068`; `app.py:1341-1350`) | same | `nym-cli/src/chat/model/tests/attach.rs::a_problem_with_a_file_keeps_the_draft_and_says_the_first_one`; `nym-cli/tests/attach_pty.rs::a_path_that_names_no_file_keeps_the_draft_and_says_why`; vector `errors-in-order` (its wording: D130; the glyph: D91) |
| AT13 | A refusal names the resolved absolute path, and the status line cuts a long one at its end (`input.py:1191-1202`) | deviation | D130 |
| AT14 | An unreadable file's reason is Python's `OSError` text with its errno | deviation | D121 |
| AT15 | With file tokens taken out, every run of two or more spaces or tabs in the whole message folds to one space (`input.py:1070`, `:1175-1188`) | same | vectors `one-file`, `two-files-folded-spacing`; `nym-core/src/attach.rs::folding_keeps_a_single_tab_and_folds_mixed_runs` |
| AT16 | A message with no file token is sent trimmed, its spacing kept (`input.py:1057-1058`) | same | vectors `plain`, `spacing-kept-without-tokens` |
| AT17 | Files are read on Enter, on the event loop, and the bytes are held until the message is sent | deviation | D127 |
| AT18 | Each file goes in the chat request as `file_type`, a base64 `data_url`, `mime_type`, `file_name`; the echo adds a `N attachment(s)` line; the history keeps the line as typed (`attachment_helpers.py:124-133`; `rendering/rich_repl.py:830-837`) | same | `nym-cli/src/turn_io.rs::a_messages_files_are_read_when_it_is_sent_and_go_in_its_request`; `nym-cli/tests/attach_pty.rs::a_message_with_a_file_arrives_with_it_and_its_bytes_go_nowhere_else` (waits for `1 attachment`) |
| AT19 | A message with files typed during a turn is never steered into it: it waits in the client's queue and starts a turn of its own (`steering.py`) (also section 13) | same | `nym-cli/src/chat/model/tests/attach.rs::a_message_with_files_typed_during_a_turn_waits_and_starts_a_turn_of_its_own` |
| AT20 | A 413 or `queue_image_attachments_unsupported` ends the turn as an error, and the message is not given back | deviation | D127 |
| AT21 | Tab on a non-leading `@` token completes paths under the working directory (`expanduser`, meta `attach file`): the first press writes the common prefix, later presses cycle with no menu drawn; never on the leading mention (`input.py:129-174`) | deviation | D28 (the menu), D123 (a line that is so far one token completes) |
| AT22 | `/retry` sends the last message again without its files (the payload names them, `app.py` sends the text alone) (also section 4) | deviation | D124 |

## 15. Background turns and prompts

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| BG01 | A background turn is drawn from the account feed (dual feed) | deviation | D06; `nym-cli/tests/watch_pty.rs::w1_a_scheduled_task_that_fires_at_rest_is_drawn_once_behind_its_marker`, `nym-core/tests/watch_fixtures.rs::the_recorded_feed_of_a_turn_begun_while_watching_attaches_it_once`; `conformance/cli/watch/scheduled-task` |
| BG02 | Autonomous marker words (`Autonomous task started:`/`Autonomous TODO started:` with the prompt summarized) and no running tools carried | same | `nym-core/src/state/copy.rs::autonomous_and_queued_markers_summarize_their_prompt`, `nym-core/tests/reducer.rs::an_autonomous_task_starts_with_no_running_tools` |
| BG03 | A turn already running when a thread is opened is not drawn | deviation | D06; `nym-cli/src/chat/model/tests/watching.rs::w3_a_thread_opened_mid_turn_draws_its_history_to_the_turns_message_then_the_turn`, `nym-core/tests/watch_fixtures.rs::a_thread_opened_mid_turn_reduces_its_attach_stream_to_the_expected_projection` |
| BG04 | Another device's message: no user entry, its turn lands in the last reply | deviation | D06; `nym-cli/tests/watch_pty.rs::w2_another_devices_message_is_shown_then_its_turn_is_drawn_live_once`; `conformance/cli/watch/other-device-turn` |
| BG05 | Every background turn is drawn, placed or not | deviation | D06 (a turn that cannot be placed is said); `nym-cli/src/chat/model/tests/watching.rs::w6_a_turn_with_no_message_to_place_is_said_and_its_end_told_without_a_partial_copy` |
| BG06 | A background turn is believed from feed events (`_note_background_turn`), ended by its `task_completed`, a promoted request, a stop or any feed end, with a 1.0 s grace | deviation | D138, D06; `nym-core/src/watch/tests.rs::w5_a_message_is_looked_for_again_until_its_turn_appears`, `::the_status_answering_before_task_started_attaches_and_the_late_start_changes_nothing` |
| BG07 | A feed blip ends the believed turn and takes steered messages back (#654 gap 3) | deviation | D06 (an attached stream is rejoined; a feed-drawn turn ends with a line); `nym-cli/src/chat/model/tests/watching.rs::w9_a_watched_stream_lost_is_rejoined_and_ends_as_an_own_turns_would`, `nym-core/src/watch/tests.rs::the_feed_lost_during_a_feed_drawn_turn_ends_it_with_a_line_and_nothing_more_of_it` |
| BG08 | A plain message typed during a background turn the feed shows is steered into it (#654) | same | `nym-core/src/steering/tests.rs::w11_a_plain_message_typed_during_a_watched_turn_is_sent_into_it_and_listed`, `nym-cli/tests/watch_pty.rs::w11_a_message_typed_during_a_watched_turn_goes_into_it_and_ctrl_c_asks_one_stop` |
| BG09 | A message with files or a leading `@` during a background turn takes the idle path and interleaves (#654 gap 1) | deviation | D136; `nym-core/src/steering/tests.rs::w11_a_message_with_files_waits_for_the_watched_turn_to_end_then_starts_its_own`, `nym-cli/src/chat/model/tests/watching.rs::w11_a_message_with_a_leading_at_waits_until_the_watched_turn_ends` |
| BG10 | Only a typed `/stop` stops a background turn; Ctrl+C clears the composer (#654 gap 2) | deviation | D136; `nym-cli/src/chat/model/tests/watching.rs::w11_ctrl_c_during_a_watched_turn_asks_one_stop_and_leaving_never_asks`, `nym-cli/tests/watch_pty.rs::w11_a_thread_opened_mid_turn_at_launch_is_stopped_on_that_thread_by_ctrl_c` |
| BG11 | A request sent while an unseen background turn holds the thread runs as its own; its mirror is dropped once the feed renders the holder (`fanout_dropped` among the mirror starts) | deviation | D06, D136 (an unseen turn is said, a typed message queues behind it, D107); `nym-cli/src/chat/model/tests.rs::a_message_left_queued_behind_another_turn_says_where_its_reply_will_be` |
| BG12 | Approval form: note `Approval needed: <tool> (<question>)`, rows Approve (60-cell argument preview) and Deny | same | `nym-core/src/prompt/tests.rs::p1_a_hook_approval_asks_with_its_preview_beside_approve`, `::p1_a_hook_without_a_question_or_tool_name_uses_pythons_defaults`, `::p1_the_preview_is_one_clean_line_cut_to_sixty_cells`, `::p1_a_hook_row_answers_approved_or_not_and_nothing_else` |
| BG13 | Arguments only as the Approve row's 60-cell preview | deviation | D160; `nym-core/src/prompt/tests.rs::the_note_carries_every_argument_up_to_the_servers_cap_and_the_row_their_start`, `nym-cli/src/chat/model/tests/prompts.rs::the_arrival_note_carries_every_argument_and_the_row_only_their_start` |
| BG14 | The answer runs `/hooks approve\|deny <id>` or `/fallback approve <id> <minutes\|permanent>` / `/fallback deny <id>` through the command path | deviation | D131; `nym-protocol/tests/prompts.rs::a_hook_approval_is_answered_at_its_exact_id_with_a_typed_body`, `::a_model_swap_is_answered_with_its_hold`, `nym-cli/src/chat/model/tests/prompts.rs::p1_an_approval_opens_a_form_whose_enter_sends_the_row_and_one_line_tells_the_end` |
| BG15 | `*_resolved` closes a stale form and prints its line; unknown outcomes read "no longer pending" | deviation | D131 (every outcome worded, who named); `nym-cli/src/chat/model/tests/prompts.rs::p5_a_prompt_ended_elsewhere_closes_its_form_and_says_who`, `nym-core/src/prompt/tests.rs::p5_every_hook_outcome_is_one_line`, `::p5_every_swap_outcome_is_one_line`, `nym-cli/src/chat/model/tests.rs::an_approval_answered_elsewhere_says_how_it_ended` |
| BG16 | A failed answer prints the command's error | deviation | D131; `nym-cli/src/chat/model/tests/prompts.rs::p8_a_resolve_call_that_fails_says_why_once_and_retries_nothing`, `nym-core/src/prompt/tests.rs::p8_the_resolve_calls_answer_is_one_line_for_each_way_it_ends` |
| BG17 | Model-swap form: note `Model swap consent: <model> refused this turn ...` or `... is failing`, a row per hold with the default marked, `Swap until reverted` when allowed, `Don't swap` by kind | same | `nym-core/src/prompt/tests.rs::p2_a_swap_lists_a_row_per_hold_with_the_default_marked`, `::p2_until_reverted_only_when_allowed_and_the_decline_by_kind`, `::p2_the_default_hold_falls_back_as_python_marks_it`, `::p2_a_failure_without_reason_or_status_is_a_provider_error` |
| BG18 | Hold sent in whole minutes (floor 1), every listed hold offered, `-` in the hint, server text as written | deviation | D135; `nym-core/src/prompt/tests.rs::p2_the_answer_carries_the_hold_in_seconds`, `::p2_holds_the_server_would_refuse_are_not_offered` |
| BG19 | A prompt published before the client listened is never shown (#737 defect 20); a new prompt replaces an open form; Escape cancels the form | deviation | D133; `nym-cli/src/chat/model/tests/prompts.rs::p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`, `::p6_a_second_prompt_waits_for_the_first_form_and_none_is_lost`, `::p4_escape_leaves_the_prompt_pending_and_its_later_end_is_one_line`, `::only_the_signed_in_accounts_prompts_from_the_lists_are_shown` (stale records in the lists: #749) |
| BG20 | A prompt on another thread shows nothing | deviation | D134; `nym-core/src/prompt/tests.rs::p7_a_prompt_on_another_thread_is_a_notice_naming_it`, `nym-cli/src/chat/model/tests/prompts.rs::prompts_on_other_threads_in_a_burst_are_counted_in_one_notice_and_each_is_told_once` |
| BG21 | Enter decides at once; typed text filters the rows | deviation | D132; `nym-cli/src/chat/model/tests/prompts.rs::p3_enter_within_750_ms_of_the_form_opening_sends_nothing`, `::typing_into_a_prompts_form_filters_nothing_restarts_its_guard_and_loses_no_draft`, `nym-cli/tests/watch_pty.rs::p1_p3_an_approval_opens_a_form_that_ignores_an_early_enter_and_sends_the_row_chosen` |
| BG22 | A refusal rewind (`turn_rewound`, interactive only) hands the refused prompt back to the composer, never resent (#105) | gap | unfiled: nothing in `nym-cli` reads `TurnRewound` (grep); Python `repl_runtime.py:130-147`, `:767-769` |
| BG23 | A credential request (`auth_prompt*`) is one notice, once, from the feed and the turn's own stream alike; none for another thread | same | `nym-cli/src/chat/model/tests/watching.rs::n1_a_credential_request_on_the_feed_is_said_once_also_beside_its_turns_copy`, `nym-cli/tests/watch_pty.rs::n1_a_credential_request_is_shown_once_from_the_feed_and_its_turn_and_not_for_another_thread` |
| BG24 | A notice of a background task is drawn with that task's turn | deviation | D06 (kept for a task being looked for, drawn once); `nym-cli/src/chat/model/tests/watching.rs::n1_a_notice_while_its_task_is_looked_for_is_drawn_once_with_the_turn_drawn_from_the_feed`, `::n1_a_notice_of_a_turn_said_not_drawn_is_drawn_once` |
| BG25 | `ui_prompt` and `workflow_approval` are one-line notices pointing at the desktop app; not answerable from the terminal | same | differential (both); #601 is open for both clients |

## 16. cli.json and files

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| FL01 | `~/.nymeria/cli.json`, or `NYMERIA_CLI_CONFIG` (`~` expanded) | same | `nym-cli/src/config.rs::cli_config_path_order` |
| FL02 | A file that is unreadable, not JSON, not an object or not `version` 1 loads as empty and is not touched | same | `nym-cli/src/config.rs::load_recovers_to_empty` |
| FL03 | `profiles`: an entry needs `api_url` (trailing `/` dropped); `api_key` may be empty; `user_id` defaults to `default` | same | `nym-cli/src/config.rs::load_reads_what_the_python_client_wrote` |
| FL04 | `active_profile` counts only when it names a profile | same | `nym-cli/src/config.rs::an_active_profile_that_does_not_exist_is_none` |
| FL05 | A login saves profile `default` as active; `created_at` kept, `updated_at` UTC ISO seconds | same | `nym-cli/src/config.rs::save_keeps_everything_it_does_not_own`, `nym-cli/src/config.rs::iso_timestamps` |
| FL06 | Unknown top-level keys survive every write | same | `nym-cli/src/config.rs::save_keeps_everything_it_does_not_own` |
| FL07 | Unknown keys inside a profile entry are dropped on save (credentials.py:219-231) | gap | unfiled; difference with no deviation file: kept, `nym-cli/src/config.rs::save_keeps_everything_it_does_not_own` |
| FL08 | Sorted keys, two-space indent, trailing newline | same | `nym-cli/src/config.rs::save_keeps_everything_it_does_not_own`, `nym-cli/src/config.rs::save_creates_a_private_file_and_directory` |
| FL09 | Atomic write, file 0600 from creation | same | `nym-cli/src/config.rs::save_creates_a_private_file_and_directory`, `nym-cli/src/config.rs::save_replaces_a_wider_file_with_a_private_one`, `nym-cli/src/config.rs::a_write_never_takes_over_a_temporary_file_it_did_not_make` |
| FL10 | The directory is made 0700 and an existing one is chmodded to 0700 on every write (credentials.py:186-187) | gap | unfiled; difference with no deviation file: only a directory it creates is 0700, `nym-cli/src/config.rs::save_creates_a_private_file_and_directory` |
| FL11 | A file that cannot be read, or of another version, is overwritten by a write (#737 defect 17) | deviation | D75; `nym-cli/src/config.rs::save_refuses_a_file_it_does_not_understand` |
| FL12 | A file with no `version` (look savers) is not a login file until a login writes one | deviation | D75; `nym-cli/src/config.rs::a_login_saves_into_a_file_the_python_look_savers_wrote_without_a_version` |
| FL13 | A symbolic link is written through | deviation | D75; `nym-cli/src/config.rs::a_linked_file_stays_a_link_and_its_target_is_written` |
| FL14 | `local_auto_login: false` after `/logout`; a login turns it back on | same | `nym-cli/src/config.rs::sign_out_removes_the_active_login_and_local_sign_in_and_keeps_the_rest`, `nym-cli/src/connect.rs::a_signed_out_profile_is_not_signed_back_in` |
| FL15 | `theme` section read from any JSON object | same | `nym-cli/src/config.rs::the_look_reads_what_the_python_client_wrote` (writing: D98) |
| FL16 | `status_bar` section read from any JSON object | same | `nym-cli/src/config.rs::status_bar_reads_what_the_python_client_wrote` (writing: D75, D98) |
| FL17 | `tool_icon` key | same | `nym-cli/src/config.rs::the_look_reads_what_the_python_client_wrote` |
| FL18 | Input history in `<data_dir>/cli_history` (prompt_toolkit `FileHistory`) | deviation | D21 (`nym_history` beside `cli.json`, JSON lines, 1000 kept, 0600); `nym-cli/src/chat/history_file.rs::it_lives_beside_the_saved_login`, `nym-cli/src/chat/history_file.rs::the_file_is_the_owners_alone`, `nym-cli/tests/chat_pty.rs::sent_messages_and_commands_are_remembered_for_the_next_session` |
| FL19 | `<data_dir>/logs/cli.log`, created, nearly empty | gap | unfiled; `nym` writes no log file |
| FL20 | A line that may carry a secret is never written to history | same | `nym-cli/tests/commands_pty.rs::secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk` (word reading: D82) |
| FL21 | `<data_dir>/accounts.db` opened in process by the local sign-in | deviation | D20 (never opened; the install's command does it) |
| FL22 | No command catalog on disk (Rust adds `nym_catalog.json`) | deviation | D81; `nym-cli/src/catalog_cache.rs::it_lives_beside_the_saved_login`, `nym-cli/src/catalog_cache.rs::the_file_is_the_owners_alone` |
| FL23 | No saved answer for leaving mid-turn (Rust adds the key `nym_leave_during_turn`) | deviation | D16; `nym-cli/src/config.rs::the_leave_choice_is_a_key_of_its_own_beside_the_python_clients` |
| FL24 | The external editor's draft is a private temporary file, removed afterwards | same | `nym-cli/src/chat/editor.rs::the_file_is_private_and_removed_afterwards`, `nym-cli/src/chat/handoff.rs::a_panic_removes_the_files_of_a_handoff` |
| FL25 | No transcript file (Rust's `/transcript` writes one for the pager) | deviation | D100 |

## 17. Lifecycle

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| LC01 | The exit words print `Goodbye!` (repl_runtime.py:2381-2388, registry.py:621) | deviation | D76 |
| LC02 | Leaving during a turn leaves it running, silently | deviation | D16; `nym-cli/tests/chat_pty.rs::leaving_during_a_turn_asks_once_and_the_answer_can_be_kept`, `nym-cli/src/chat/model/tests/steering.rs::leaving_at_rest_never_asks` |
| LC03 | Last line `Use nymeria cli --resume <id> to return to this thread.` (repl_runtime.py:2320) | deviation | D76 (`Resume with: nym -r <id>`, the id one shell word); `nym-cli/src/chat/mod.rs::the_resume_hint_is_one_shell_word`, `nym-cli/tests/session_pty.rs::a_terminate_signal_restores_the_terminal_and_still_prints_the_hint` |
| LC04 | The hint names the launch's new thread even when nothing was sent | deviation | D76, D18 (no hint without a thread on the server) |
| LC05 | Nothing is said about a running turn or queued messages on the way out | deviation | D76; `nym-cli/tests/chat_pty.rs::leaving_says_what_is_still_queued_on_the_server_and_what_was_not_sent`, `nym-cli/src/chat/model/tests/steering.rs::the_leaving_lines_say_what_is_still_queued_and_what_was_saved` |
| LC06 | The live footer is erased before the hint (repl_runtime.py:2312) | same | `nym-cli/src/chat/screen.rs::leaving_prints_what_was_still_live_and_erases_the_footer` |
| LC07 | No way to leave before startup ends (the prompt waits for it) | deviation | D71; `nym-cli/tests/session_pty.rs::quitting_before_the_thread_has_loaded_still_says_how_to_come_back` |
| LC08 | SIGTERM: no handler; the process dies without its cleanup (raw mode, title, hint) | deviation | D16 (restore, exit 128 plus the signal); `nym-cli/tests/session_pty.rs::a_terminate_signal_restores_the_terminal_and_still_prints_the_hint` (143) |
| LC09 | SIGHUP: no handler, as SIGTERM | deviation | D16; `nym-cli/tests/chat_pty.rs::a_signal_during_a_turn_leaves_without_asking_and_the_turn_goes_on` (129) |
| LC10 | An external SIGINT raises KeyboardInterrupt out of the app: cleanup, then a traceback (inferred) | deviation | D16; `nym-cli/tests/demo_pty.rs::an_interrupt_signal_ends_the_client_like_a_terminate_signal` (same `signals.rs`, 130) |
| LC11 | SIGQUIT: the default action | deviation | D16; read in code: `nym-cli/src/signals.rs` (131) (no test) |
| LC12 | No pager handoff (Rust ends a pager first when a signal arrives) | deviation | D100; `nym-cli/tests/own_pty.rs::a_signal_while_the_pager_runs_ends_the_pager_first_and_restores_the_terminal` |
| LC13 | Windows console close, logoff, shutdown, Ctrl+Break: no handler | deviation | D140; `nym-cli/src/signals.rs::console_events_exit_as_the_signals_they_stand_for` |
| LC14 | Interactive statuses: 0 on leaving, 0 on a startup error, 2 on a usage error | deviation | D17 (startup error 1); `nym-cli/tests/session_pty.rs::resuming_a_thread_shows_the_welcome_its_history_and_a_status_bar_until_quit` (0), `nym-cli/src/args.rs::a_thread_or_a_message_given_with_a_subcommand_is_an_error_not_dropped` (2) |
| LC15 | One-shot statuses 0 on success, 1 on failure | same | `nym-cli/tests/modes.rs::a_refused_message_is_an_error_in_both_formats` |
| LC16 | One-shot Ctrl+C, other signals, closed pipe: Python's own interrupt or a traceback, turn left running | deviation | D62; `nym-cli/tests/modes.rs::ctrl_c_asks_the_backend_to_stop_and_exits_130_with_a_cancelled_ending`, `nym-cli/tests/modes.rs::a_terminate_signal_exits_143_and_leaves_the_turn_running`, `nym-cli/tests/modes.rs::a_signal_before_the_message_is_sent_just_ends_the_run` |
| LC17 | An uncaught exception prints a traceback after the cleanup ran, exit 1 | gap | unfiled; difference with no deviation file: a panic restores the terminal and exits 101 (`nym-term/src/io.rs` hook), `nym-cli/tests/demo_pty.rs::a_panic_restores_the_terminal_before_the_report_is_printed` |
| LC18 | An error in a background task prints a traceback over the transcript, waits for Enter, the session goes on (repl_runtime.py:2705-2721) | gap | unfiled; difference with no deviation file: a panic on any thread ends the client, `nym-cli/tests/demo_pty.rs::a_panic_on_a_worker_thread_ends_the_client_with_the_terminal_restored` |
| LC19 | A failed turn keeps the prompt alive (app.py:1692) | same | `nym-cli/tests/chat_pty.rs::a_turn_the_backend_lost_is_reported_and_the_prompt_works_again` |

## 18. Terminal handling

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| TH01 | No alternate screen and no mouse capture (repl_runtime.py:2266-2267) | same | `nym-term/tests/engine.rs::the_engine_never_enters_the_alternate_screen_enables_the_mouse_or_asks_a_question` |
| TH02 | The footer stays at the bottom and the transcript scrolls above it | same | `nym-term/tests/engine.rs::a_shrinking_footer_stays_at_the_bottom_and_commits_fill_the_gap`, `nym-render/tests/footer.rs::everything_in_order_with_one_blank_row_above_the_status_bar` |
| TH03 | A scroll-region footer, with a fallback below 12 rows | dropped | No scroll regions; PLAN.md 4.3; `nym-render/tests/footer.rs::a_tiny_terminal_keeps_the_caret_row_last` |
| TH04 | The composer grows from 1 to 6 rows, then scrolls | same | `nym-cli/src/chat/screen.rs::moving_up_inside_a_long_draft_scrolls_it_only_when_the_caret_leaves_the_view`; read in code: `nym-render/src/composer.rs` `MAX_COMPOSER_ROWS` |
| TH05 | Rows scrolled out of the composer are not marked | deviation | D77 (`nym-render/tests/composer_rows.rs::scrolled_text_says_how_many_rows_are_out_of_view_on_each_side`) |
| TH06 | A resize clears and replays the transcript | deviation | D13 (`nym-cli/tests/chat_pty.rs::a_resize_during_a_stream_prints_nothing_twice`) |
| TH07 | Clearing and redrawing the screen (`/clear`, Ctrl+L) | deviation | D73 (`nym-term/tests/engine.rs::replay_clears_everything_and_reprints_once`) |
| TH08 | Synchronized output decided by a DECRQM 2026 probe | dropped | Frames always bracketed, "There is no blocking startup probe", PLAN.md 4.3; `nym-term/tests/engine.rs::a_frame_leaves_autowrap_on_and_balances_the_synchronized_update` |
| TH09 | The window title is pushed, set to the thread title (cleaned), cleared and popped on exit; skipped on `linux` and `eterm`; on Windows through the console API (`terminal_title.py`) | gap | unfiled (listed only in parity/README.md Open gaps, milestone 3, and nymeria-cli/README.md Known limits); `nym-term/src/modes.rs` pushes and pops the title and sets none |
| TH10 | Links are never terminal hyperlinks (rich_markdown.py:195) | gap | unfiled; difference with no deviation file: on known terminals the link text is wrapped in OSC 8 (`nym-term/src/encode.rs::hyperlinks_wrap_the_span_and_close_before_the_row_ends`, `nym-render/tests/snapshots.rs::ascii_glyphs_and_terminal_hyperlinks`); planned in PLAN.md 4.3 |
| TH11 | `/copy` uses the clipboard of the machine the client runs on | deviation | D27 |
| TH12 | Bracketed paste is on | same | `nym-term/src/modes.rs::unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer`, `nym-cli/tests/paste_pty.rs::a_large_bracketed_paste_shows_its_label_and_reaches_the_backend_whole` |
| TH13 | No enhanced key reporting is asked for | deviation | D15 (kitty flags pushed; decision table in m0-results.md section 6) |
| TH14 | Output the stream encoding cannot carry is replaced with `?` (capabilities.py:376, app.py:376) | gap | unfiled; difference with no deviation file: UTF-8 is always written (`nym-term/src/io.rs`) |
| TH15 | The terminal caret is placed in the composer (IME input) | same | `nym-term/tests/engine.rs::first_frame_paints_the_live_region_at_the_cursor_and_places_the_caret` |
| TH16 | Cursor position reports are requested | dropped | m0-results.md section 3 ("No startup cursor seed") and nymeria-cli/CLAUDE.md rules; `nym-term/tests/engine.rs::the_engine_never_enters_the_alternate_screen_enables_the_mouse_or_asks_a_question` |
| TH17 | Every way out restores the terminal modes | same | `nym-cli/tests/script_pty.rs::every_way_out_kills_the_running_commands_and_restores_the_terminal` |

## 19. Platforms

| Id | Behavior (Python client) | Status | Evidence |
| --- | --- | --- | --- |
| PL01 | Linux x86_64 | same | The pty suites run there, e.g. `nym-cli/tests/session_pty.rs::a_saved_login_whose_backend_is_down_waits_and_connects_when_it_appears`; nymeria-cli/README.md Platforms (tested) |
| PL02 | Linux arm64 | gap | #736 (rest of milestone 6); nymeria-cli/README.md Platforms: musl builds link, never run |
| PL03 | macOS | gap | #736 (rest of milestone 6); nymeria-cli/README.md Platforms: never built or run |
| PL04 | Windows Terminal is recognized by `WT_SESSION` and gets 24-bit color (capabilities.py:315, 660) | deviation | D140 (`nym-term/src/caps.rs::windows_consoles_get_24_bit_color_and_the_color_variables_still_rule`) |
| PL05 | The Windows console gets VT processing and the same renderer | deviation | D140 |
| PL06 | Multi-line `script:` commands on Windows run through a temporary `.cmd` | deviation | D128 |
| PL07 | Windows console control events end the client | deviation | D140 (`nym-cli/src/signals.rs::console_events_exit_as_the_signals_they_stand_for`) |
| PL08 | Pasting in a console with no bracketed paste | deviation | D139 (`nym-term/src/caps.rs::paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`) |
| PL09 | The Windows clipboard | deviation | D27 (`nym-cli/src/chat/clipboard_io.rs::clip_exe_reads_utf16_after_a_byte_order_mark`) |
| PL10 | Characters outside the BMP typed on Windows arrive as one character | same | read in code: crossterm 0.29 `src/event/source/windows.rs` `surrogate_buffer` (no test; never run, D140) |
| PL11 | Inside tmux, screen or zellij frames count as not atomic, without a probe (capabilities.py:431-475) | dropped | Frames always bracketed and nothing repaints at rest, PLAN.md 4.3; extras off in multiplexers, m0-results.md section 3; `nym-term/src/caps.rs::multiplexers_are_detected_and_zellij_turns_extras_off` |
| PL12 | The Windows client ships and its first run works | gap | #736 (rest of milestone 6); parity/README.md open gaps |

## Gap index

| Filed under | Rows |
| --- | --- |
| #590 | SC22 |
| #736 (milestone 6, milestone 4 follow-ups) | SB33, PL02, PL03, PL12 |
| #745 | SC24, SC25, SC27, SC29 |
| unfiled, a behavior not built | LF18, LF19, LF24, LF38, LF39, LF43, MD04, CN19, CN20, SC18, SC23, FL19, SB11, SB23, TQ09, BG22, TH09 |
| unfiled, a difference with no deviation file | LF06, LF16, LF26, LF37, LF41, LF45, LF47, MD03, MD07, MD28, CN11, CN17, OC03, OC07, KB08, KB15, KB30, KB31, KB33, KB34, KB39, FO25, FO29, FO33, EV02, RN13, RN14, RN28, RN68, RN69, SB07, FL07, FL10, LC17, LC18, TH10, TH14 |

## Differences with no deviation file

The gap rows of the last line above, plus details on `same` rows. Python first, then Rust.

- LF06, LF26: `-c` with `-r`, and `-c`, `-r` or `-m` with `list`: one silently wins; a usage error, exit 2.
- LF16: `--format md|jsonl` with `-m`: plain output; a usage error.
- LF37: `NYMERIA_CLI_SYNC_OUTPUT` takes on, off and auto spellings; only `0` counts.
- LF41: an empty `NO_COLOR` counts, `FORCE_COLOR` beats it, it stops the spinner; empty is unset, it beats `FORCE_COLOR`, the spinner stays.
- LF45: color depth from `TERM` alone without `COLORTERM`; known terminal programs get 24-bit and any `TERM` at least 16 colors.
- LF47: Unicode from the stdout encoding first; from the locale variables only (`LANG=C` gives ASCII).
- MD03, MD04: `TERM` empty or `dumb`, or `CI` set, picks the plain REPL; the full engine runs.
- MD07: `list` into a closed pipe ends in a traceback; quiet exit 141 (D62 says it for `-m` only).
- MD17 (row `same`): a one-shot resolution error goes to stdout in red when stdout is a terminal; always to stderr.
- MD28: an unreadable history is a warning and the session goes on; the launch ends, exit 1.
- CN09, CN15, CN26 (rows `same`): the sign-in advice points at `/login`; `nym-cli/src/connect.rs` `SIGN_IN_ADVICE` and the saved-token advice still say to sign in with the Python client, and the local sign-in note drops "Not the one you meant? /login connects to a different backend."
- CN11: the silent reconnect polls every 3 s; every 2 s (recorded only in `m1-results.md` section 3).
- CN17: a 403 at `/me` is not a bad token; 401 and 403 both read as a refused token.
- OC03: `/help` with no connection lists every command; it shows the keys only.
- OC07: words after `/exit` or `/cls` are ignored; a usage error, the text stays.
- KB08: with neither `VISUAL` nor `EDITOR`, `/usr/bin/editor`, `nano`, `pico`, `vi`, `emacs` (nothing on Windows); `vi` (Notepad on Windows).
- KB15: Escape never stops a turn while the draft starts with `/`; the first Escape closes the panel (D80) and the second stops the turn.
- KB30: Ctrl+Z inserts a literal 0x1A and nothing redoes; Ctrl+Z undoes, Alt+Z and Ctrl+Shift+Z redo.
- KB31: Page Up and Page Down walk history; unbound.
- KB33: Shift+arrow selection; none.
- KB34: Ctrl+T, Alt+U/L/C, Alt+\, Alt+< and Alt+>, Alt+. and Alt+_, Ctrl+Q and other prompt_toolkit emacs commands; no keys.
- KB39: in a form, Ctrl+X Ctrl+E edits the step's value (a secret too) and Tab completes an `@path` in a one-step form; both ignored.
- FO25: the put-aside chat draft comes back with its caret where it was; at the end.
- FO29: the secret mask counts code points; grapheme clusters.
- FO33: a non-secret form step shows the history ghost; no step does (D36 speaks of secret steps only).
- EV02: a `data:` line without the space is dropped; read (the server never sends one).
- `nym-cli/src/chat/model.rs:1199-1203`: a request that ends still queued behind another turn says "The message is queued behind a turn already running on this thread. Its reply will be in the thread's history."; D107 and D136 describe the case, not this line.
- RN13: autolinks and emails show `url (url)` and `a@b (mailto:a@b)`; once, without the suffix.
- RN14: an image shows `🌆 alt`; `alt (url)`.
- RN28: a block quote or loose list commits as one block; per leaf block (recorded only as a finding in `m0-results.md` section 3).
- RN68, RN69: ASCII mode is a separate line renderer that replaces bullets, dashes, curly quotes and non-breaking spaces in the text; one renderer with ASCII chrome, the text keeps its characters.
- SB07: the activity names a lock holder or a compaction's message and times each phase from its own start; neither, timed from the turn's start.
- SB38 (row `same`): waiting for the saved backend is a warning that it will reconnect; an info notice "Waiting for the backend".
- FL07: unknown keys inside a profile entry are dropped on save; kept.
- FL10: an existing `~/.nymeria` is made 0700 on every write; only a directory `nym` creates.
- LC17: an uncaught exception prints a traceback after the cleanup, exit 1; a panic restores the terminal, exit 101.
- LC18: an error in a background task prints a traceback and the session goes on; a panic on any thread ends the client.
- TH09 (row `gap`): beyond setting no title, `nym` writes the title push and pop on every terminal, `TERM=linux` and `eterm` included.
- TH10: links are never terminal hyperlinks; OSC 8 on known terminals (planned in PLAN.md 4.3, no deviation file).
- TH14: output the encoding cannot carry becomes `?`; UTF-8 always.

## Expected behaviors with no test

PLAN.md section 6, behaviors 1 to 43, checked for a test in this tree. Every behavior not listed has at least one; a listed one has none, or a test of part of it.

| EB | No test for | What exists |
| --- | --- | --- |
| 2 | All of it: `nym --version` under 20 ms, first paint under 50 ms | Measured once on a release build (`m1-results.md` section 2: 1.8 ms and 4.2 ms); nothing checks it again |
| 4 | The 60 s window and the wakeup count (`strace`) | `nym-cli/tests/chat_pty.rs::an_idle_session_writes_nothing_to_the_terminal` and `::an_idle_session_writes_nothing_after_a_turn_either` count bytes over 2 to 3 s; the minute under `strace` was measured on the milestone 0 spike only (`m0-results.md`) |
| 10 | The tmux copy-mode half | `nym-render/tests/behaviors.rs::code_lines_copy_back_exactly_except_tabs_and_trailing_blanks`, `nym-term/tests/engine.rs::a_soft_wrapped_commit_copies_as_one_line_and_reflows_when_widened` copy through the test emulator |
| 13 | The text landing on the local clipboard | `nym-cli/tests/paste_pty.rs::copy_over_ssh_goes_through_the_terminal_and_starts_no_program` asserts the OSC 52 bytes, not what a terminal does with them |
| 22 | The time bounds (one frame for Ctrl+C, the escape timeout plus one frame for Escape) | `nym-cli/tests/chat_pty.rs::ctrl_c_asks_for_a_stop_once_and_what_was_sent_into_the_turn_comes_back_once`, `::escape_stops_a_turn_and_an_arrow_key_that_arrived_in_pieces_does_not` assert one stop and the split arrow, not latency |
| 28 | A drop that lasts about a minute | `nym-cli/tests/chat_pty.rs::a_dropped_stream_is_rejoined_with_nothing_lost_or_printed_twice`, `nym-cli/tests/modes.rs::a_stream_cut_mid_turn_is_rejoined_and_the_reply_printed_once` drop for seconds (`m2-results.md` states the limit) |

## Not established

| Row or behavior | What was checked |
| --- | --- |
| Tab completion of command spellings with the description as meta (Python `CommandCompleter`; no row) | Whether any spelling reaches it that the panel does not offer: Tab goes to the panel whenever a row matches and no completion menu is drawn. Read `input.py:102-126`, `:476-525`, `rendering/slash_panel.py:79-88`; `nym-core/tests/command_panel.rs::tab_writes_the_row_with_a_space_when_input_follows`. Not run |
| KB06 | What Python does with Alt+Enter in a form: its own binding is off, and prompt_toolkit's `escape, enter` accept-line looks live (`input.py:356`, `:672-677`), which would send the step's value as a chat message (a secret one too). Read, not run; if it holds, D34's Python column is wrong and it is a Python defect |
| KB30, KB31, KB33, KB34 | Python side read from the installed prompt_toolkit 3.0.52 (`basic.py`, `emacs.py`, `defaults.py`) and `repl_runtime.py:2263-2272`, not run |
| Undo step size | prompt_toolkit may undo a run of typing as one step; `nym` undoes a word at a time (`nym-core/src/composer/tests.rs::ctrl_z_undoes_a_word_at_a_time_and_ctrl_shift_z_redoes`). Not measured |
| Right or Ctrl+F after an exact slash spelling (Python) | The usage hint hides the history ghost (`input.py:1118-1123`); the key may still insert the hidden suggestion. Not run |
| Escape after Python's invisible Tab cycling | Whether a completion state left behind keeps Escape from stopping the turn (`input.py:471`). Not run |
| SC02 | Whether the `quoted-spaces` exchange still differs now that Python re-quotes each word (`commands/backend.py:476-486`). Read, not run |
| SC07 | How Python draws a failed result whose level is `info` (Rust shows it as an error). Read `commands/backend.py:549-615` only |
| SC23, SC24 | What the server answers to `/model available` and `/tools defaults add X` typed in `nym`. Read `core/registry_defaults.py`, not run |
| EV05 | Rust reads bare `NaN` and `Infinity` as `null`, Python as a float; whether any visible figure differs was not checked |
| EV27, EV33, EV47 | `fanout_dropped`, `thinking_reasoning_dropped`, `empty_turn_retry`, `reply_suppressed`, `ui_prompt_result`, `workflow_step`, `hook_approval_resolved`, `fallback_prompt(_resolved)` never occur in the differential streams; rows rest on reading `nym-core/src/event.rs` and `state/mod.rs` |
| TQ16 | A feed-drawn task on screen when a stop answers "nothing running": Python ends it as stopped (`repl_runtime.py:2460-2465`); `nym-core/src/watch/mod.rs` has no stop handling. Not run |
| BG11 | Python's exact screen for a request queued behind a background turn the feed later draws (`app.py:1765-1789`). Not traced |
| LC08 to LC11 | Python's SIGTERM, SIGHUP, SIGINT and SIGQUIT behavior is inferred from prompt_toolkit's defaults (as `inventory-runtime.md` says), not run; also a signal during Python's external editor |
| `COLUMNS` and `LINES` (no row) | Python's capability size reads them through `shutil.get_terminal_size` (`capabilities.py:731-734`) but the Rich console gets an explicit width (`rendering/rich_repl.py:1545-1565`); `nym` never reads them |
| Python at startup on a 5xx or 404 from `/me`, or a `/health` that is not `ok` (no row) | `RECONNECTABLE_STARTUP_CODES` not read; `nym` waits on 5xx, 429 and "starting" for a saved login (`nym-cli/src/connect.rs::a_failure_of_the_identity_call_that_is_not_about_the_token_says_so`) |
| `NYMERIA_SETTINGS_FILE` (no row) | Whether Python loads it after the env files (`inventory-runtime.md` 2.4 says so); `nym` reads only `.env`, `config.env`, `.env.docker` |
| PL04, PL05, PL07 to PL10 | Windows code is type-checked only (D140); also not checked: a console without VT support, the Proactor `WinError 10054` case (Python filters it, `repl_runtime.py:2696`), output under a legacy code page |

## Register notes

Places where the register or a results document disagrees with the code, found while filling the matrix.

- Status `planned` though built: D02 (only the `--command --json` runner is missing), D03 (six wrappers became server commands in `6b5fc20b`, so its "11 endpoint wrappers" are five, and "`nym list` is the one command the session forwards" is stale), D34, D41, D42, D51 (session usage now reaches users through the `script:` snapshot), D120, D121.
- D01: its Python section predates `6b5fc20b`, which re-quotes each word; what still differs is the alias spelling, the spacing between words and the apostrophe refusal.
- D06 names the counting of unknown feed events (FD11) in its State line only.
- D15 is the only file that mentions the kitty key flags; the decision is in `m0-results.md` section 6.
- D17: "usage errors exit 2" is not a deviation (Python's argparse exits 2 too).
- D23: its Python section leaves out the 5 s warning on every failed feed reconnect (FD19).
- D28: State "Half user-facing" is stale; both halves are.
- D36 does not say that no form step gets a suggestion (FO33).
- D65 does not record the refusals of LF06, LF16 and LF26, nor name `--renderer`, `--keep-db-backend`, `--rich-scroll-region` (dropped in PLAN.md 4.14), `--log-level`, `--export` and `-o`.
- D71 speaks of messages only; commands typed before the connection follow the same rule (`nym-cli/src/chat/model/tests/commands.rs::a_command_typed_before_the_connection_runs_once_connected_or_comes_back`).
- D76 does not say the resume hint's words change (`Resume with: nym -r <id>`).
- D80: its Python section, and the module comment of `nym-core/tests/command_panel.rs`, list `/history` among Python's wrapper rows (a server alias since `6b5fc20b`); it does not say a second Escape stops the turn (KB15).
- D92 says ASCII terminals get ASCII marks throughout, but the session hands the renderer `nym-core`'s footer words, so a form footer keeps `↑↓`, `←→`, `·` and `…` there (a Rust defect against its own record).
- D128: its first bullet says Python-only breaks join their lines; `nym-core/src/script.rs` splits on them (`s2_the_segment_is_the_first_line_that_is_not_blank`).
- D150: its Python section says `Stop requested.` has no time limit; Python's notice takes the 6 s default (`rendering/status_bar.py` `DEFAULT_NOTICE_TTL_SECONDS`, `_notice_is_active`).
- MD02 and the lost plain REPL are recorded only as PLAN.md's drop of `--renderer`; a deviation file would make it explicit and could cover MD03 and MD04.
- `m5-results.md` section 6 says Python guards Enter on a prompt form at opening; it has no guard (D132 is right).
- `nym-cli/src/chat/feed.rs`: its module comment says turns started elsewhere are ignored; milestone 5 draws them.
- Backlog #737: defect 3 (`/import` makes an empty thread) is shared, not avoided; defect 5 is partly fixed by `6b5fc20b`. #736's milestone 3b follow-ups (`/reconnect` on a flag or environment connection, `/export` format from the file name) are done (D101, D126).
- The parity README's Open gaps rows for the reachable-backend hint and the window title have no backlog number; LF18 and LF19 are tracked nowhere.
