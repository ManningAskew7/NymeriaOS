# D91: a form step's field label sits on the composer's top rule

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 3, lane R. `nym-render` `composer.rs` (`PromptState::Form`); tests `nym-render/tests/composer_rows.rs` (`a_text_step_shows_the_pen_and_names_its_field_on_the_top_rule`, `a_list_step_shows_the_dot_and_leaves_the_rule_plain`, `form_glyphs_fall_back_to_ascii_and_the_label_is_cleaned`, `a_secret_field_is_drawn_masked_and_a_search_still_wins_the_rule`). The refused submit: `nym-cli` `chat/model/attach.rs` (`checked`), `chat/screen.rs` (`the_prompt_takes_the_error_color_when_a_submit_is_refused_for_its_files`).

## Python client

While a form step takes what is typed, the prompt becomes `✎ {label} › ` for a text field (`Input` when it has no label) and `◉ › ` for a list step, in the accent color (the busy color while a submit is in flight); the composer's text starts after it, so the text width changes with the label. A submit refused for its files gives the prompt the error color until the next submit, over every other state.

## Rust client

The glyph is `✎ ` for a text field and `◉ ` for a list or action step (`> ` in ASCII), two columns as always, in the accent color, the busy color while busy; the field's label (`Input` when empty) is drawn on the composer's top rule, where a reverse search names itself (a search in progress wins the place). A submit refused for its files colors the glyph with the `prompt_error` slot, over a running turn's color too, until the next submit; a form opened meanwhile keeps its own glyph and color.

## Why

The composer's text width is one function of the terminal width (`composer_text_width`), shared by the layout, the caret movement and the drawing; a prompt as wide as a label would make it depend on the form and let a long label squeeze the text to nothing. The rule already carries labels of this kind.
