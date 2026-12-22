# D133: prompts already waiting are found, and each form waits its turn

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane B; the account filter and the timed Escape since the milestone 5 review fixes (lane P). `nym-cli` `chat/model/prompts.rs` (`Prompts`, `prompt_arrived`, `prompt_event`, `open_waiting_prompt`, `screen_free`, `prompt_put_back`, `prompt_left`), `chat/model/watching.rs` (`open_thread` asks for the lists), `chat/model/feed.rs` (`feed`: and when the feed comes back), `chat/model.rs` (`tick`: a form the timer closed), `chat/watch_io.rs` (`pending`: both lists side by side, off the loop). Tests: `chat/model/tests/prompts.rs` (`p4_escape_leaves_the_prompt_pending_and_its_later_end_is_one_line`, `p6_a_second_prompt_waits_for_the_first_form_and_none_is_lost`, `p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`, `only_the_signed_in_accounts_prompts_from_the_lists_are_shown`, `a_prompt_the_question_about_leaving_put_back_opens_when_a_timed_escape_closes_it`, `a_commands_form_that_takes_a_prompts_place_gives_it_back_when_it_closes`, `a_prompt_waits_behind_the_path_menu_the_history_search_and_a_stop_on_the_way_out`, `lists_read_again_never_ask_a_prompt_whose_form_is_open_or_whose_end_was_said`), `chat/model/tests.rs` (`the_feeds_state_is_the_connection_shown`), `tests/watch_pty.rs` (`p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice`).

## Python client

Prompts arrive on the account feed only, and the feed has no replay: a prompt published before the client connected, or while its feed was down, is never shown (`/hooks approvals` lists it). A prompt that arrives while a form is open replaces that form.

## Rust client

- The waiting lists (`GET /hooks/approvals`, `GET /llm/fallback-approvals`) are read when a thread is opened (launch, switch, opened again in place) and when the feed comes back after a loss; a prompt for the open thread opens as a form.
- Only the signed-in account's prompts are shown: the lists give an admin every account's records, so an entry counts only when its `user_id` is the signed-in identity's id. An entry naming no account is dropped (the server lists one to its owner only by that id, so for a non-admin none reaches the list, and for an admin it could be anyone's). The feed is filtered by the server to the account (and to the account acted as), so its prompts are kept as they come.
- One form at a time: a prompt that arrives while another form, a panel, a menu, a search, the stop on the way out, the editor or the pager is up waits, a status notice says so, and it opens when the screen is free (also when a timer closes the form in its way). A form that takes its place (a command's result, the question about leaving) puts it back first in line. None is lost, and its arrival line is printed once.
- Escape leaves the prompt pending on the server, says which command answers it, and it is not opened again this session.

## Why

A prompt nobody sees is a turn stuck until it times out (a hook as denied, a swap as approved), and one form replacing another loses the first decision without a word. Another account's approval answered by an admin who opened its thread would be decided by the wrong person.
