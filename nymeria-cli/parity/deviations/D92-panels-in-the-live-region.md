# D92: panels give way by their own order, stop at their text, and tag what Enter does

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 3, lane R. `nym-render` `slash_panel.rs`, `form_panel.rs`, `footer.rs` (`panel_room`), `theme.rs` (`tag_form`, `tag_args`); tests `nym-render/tests/slash_panel_rows.rs`, `form_panel_rows.rs`, `footer.rs` (`a_panel_gets_the_room_the_composer_leaves_and_the_tail_goes_first`, `a_panel_gives_way_before_the_composer_and_keeps_its_selected_row`), `nym-cli` `chat/model/tests/forms.rs` (`every_forms_footer_is_ascii_on_a_terminal_without_unicode`).

## Python client

The slash panel (`rendering/slash_panel.py`) and the form panel (`rendering/form_panel.py`) always take their full height (up to ten rows plus a count, and the form's title, rail, input line, rows and footer); a short terminal clips them. Every row is padded to the full width, the selected row's highlight running to the edge. A narrow slash panel keeps a few columns of description and shrinks the name column first. The marker word (`shows`, `panel`, `menu`, `input`, `runs`, `asks`) is drawn in the diagnostic color, `runs` and `asks` in bold warning.

## Rust client

A panel is drawn at the rows the live region leaves it (`footer::panel_room`), and gives way by its own order: the slash panel's window narrows around the selected row, then the count goes; the form panel's option rows narrow around the cursor's row, then its footer, step rail, hidden-row counts, filter line and title go, in that order. The selected row (or a text step's instruction, or an action's line) goes last. The tail gives way before any panel row, a panel before the under bar, and both before a composer text row. No row is padded: the selected row's highlight ends at its last character (the active step's pill keeps its closing space, which shows). Every slash row carries a tag for what Enter does, from the session's word and a kind: a command that opens a form is tagged `◉` in the `tag_form` color and one that needs arguments `✎` in `tag_args`, both bold, the rest dim (`*` and `~` in ASCII); as the width shrinks the description goes first, then the name column, and the tag last. ASCII terminals get ASCII marks in what a panel draws itself (`( )`, `(*)`, `>`, `^`, `v`, `-`, `...`, `->`, and the busy line `Working... - Esc dismiss`). A form's footer is words handed to the panel (`chat/model/panels.rs` `form_view`: the server's `footer_hint`, else the step's default words from `nym-core` `form/mod.rs` `Form::footer`, also for this client's own forms); on an ASCII terminal the panel spells their glyphs out (`Up/Down`, `Left/Right`, `-`, `...`) and draws any other character outside ASCII as `?` (`form_panel.rs` `ascii_keys`), so no footer holds one.

## Why

The live region never exceeds the screen (behavior 27) and the caret's row always survives; clipping from the bottom would cut the selected row first, the one row that must show. No padding follows D07's rule for copied text and keeps the region's rows the width of their text. The tag follows the user's request that every row say plainly whether Enter opens a form or needs arguments typed; a glyph keeps that readable without color, and a description cut to three columns says less than a whole tag.
