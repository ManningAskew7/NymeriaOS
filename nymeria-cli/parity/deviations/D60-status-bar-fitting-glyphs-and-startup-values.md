# D60: status bar notice fitting, ASCII bar, values at startup

- **Area:** Status bar
- **Status:** implemented
- **State:** `nym-render` `status.rs` (`fit`, the `context_bar` segment) and `overview.rs` (`StatusInput::from_overview`), `nym-cli` `chat/screen.rs` (`status_input`, `thread_title`); tests `transcript_properties.rs` (`the_bar_drops_by_priority_and_keeps_its_notice`), `status_layout.rs` (`a_long_compaction_message_is_cut_and_leaves_an_error_its_place`), `overview_inputs.rs`, `chat/screen.rs` (`the_short_id_stands_in_only_where_no_title_is_known`), `tests/session_pty.rs` (`a_thread_the_overview_has_no_title_for_keeps_the_listed_one`), snapshots `transcript_snapshots__status_bar_*`.

## Python client

- A notice that has to be placed after dropping segments is left out when three cells or fewer remain for it, even when it is that short and fits whole.
- The server's words beside the activity (a compaction's own message, who holds the thread) are shown at any length (`status_bar.py` `activity_segment`); a long one leaves no room for the notice.
- The `context_bar` segment draws `█` and `░` on every terminal, ASCII-only ones included.
- At startup the bar shows a thread label from the thread lookup that opened the thread (its title, or `New Chat`), or `new thread` while none is open; no reasoning segment until `/think` runs in this session; no context figures until the first turn ends or reports its usage.

## Rust client

- A notice that fits whole in what remains is shown; a longer one still needs four cells.
- The words beside the activity are cut at 30 cells, as the thread title is, so an error said meanwhile still shows.
- On an ASCII terminal the context bar draws `#` and `-`.
- At startup the bar takes from the thread overview what it knows: the title (a new thread shows `New Chat`, the server's default title), the model, the reasoning setting labelled as `/think` labels it (`think high`, `think on` for adaptive thinking at the model's own effort), and the context figures. The last turn's rate and price still wait for a turn this session sees. Where the overview has no title (it could not be read, or its thread section failed) the thread list's stands in, and only without that one the id's first eight characters. While no thread is open the bar names none, and the model and reasoning are those a new one starts with (D30), read again after each command; signed out it shows neither.

## Why

R2 says the notice segment is never dropped, and a three-cell notice that fits is no reason to break that. An ASCII terminal is chosen because it cannot draw block glyphs. A bar that drops the reasoning segment and the context figures on every restart reports less than the client knows; the overview the welcome panel already fetched carries them.
