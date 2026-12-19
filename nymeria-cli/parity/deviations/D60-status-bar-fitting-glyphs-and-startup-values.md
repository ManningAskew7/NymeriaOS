# D60: status bar notice fitting, ASCII bar, values at startup

- **Area:** Status bar
- **Status:** implemented
- **State:** `nym-render` `status.rs` (`fit`, the `context_bar` segment) and `overview.rs` (`StatusInput::from_overview`); tests `transcript_properties.rs` (`the_bar_drops_by_priority_and_keeps_its_notice`), `overview_inputs.rs`, snapshots `transcript_snapshots__status_bar_*`. The startup values are user-facing once the app slice fills the bar with `StatusInput::from_overview`.

## Python client

- A notice that has to be placed after dropping segments is left out when three cells or fewer remain for it, even when it is that short and fits whole.
- The `context_bar` segment draws `█` and `░` on every terminal, ASCII-only ones included.
- At startup the bar shows a thread label from the thread lookup that opened the thread (its title, or `New Chat`), or the id's first eight characters for a new thread; no reasoning segment until `/think` runs in this session; no context figures until the first turn ends or reports its usage.

## Rust client

- A notice that fits whole in what remains is shown; a longer one still needs four cells.
- On an ASCII terminal the context bar draws `#` and `-`.
- At startup the bar takes from the thread overview what it knows: the title (the id's first eight characters when it has none, so a new thread shows `New Chat`, the server's default title), the model, the reasoning setting labelled as `/think` labels it (`think high`, `think on` for adaptive thinking at the model's own effort), and the context figures. The last turn's rate and price still wait for a turn this session sees.

## Why

R2 says the notice segment is never dropped, and a three-cell notice that fits is no reason to break that. An ASCII terminal is chosen because it cannot draw block glyphs. A bar that drops the reasoning segment and the context figures on every restart reports less than the client knows; the overview the welcome panel already fetched carries them.
