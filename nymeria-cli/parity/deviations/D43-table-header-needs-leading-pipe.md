# D43: a table header must start with a pipe

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/`; tests `nym-render/tests/behaviors.rs` (`eb17_a_header_without_a_leading_pipe_is_paragraph_text_in_any_chunking`), `regressions.rs` (`a_first_line_that_gains_a_pipe_late_never_becomes_a_table`).

## Python client

A table whose header row has no leading `|` (`Name | Role` over `---|---`) renders as a table.

## Rust client

A table is recognized only when its header row starts with `|`. A header without one stays paragraph text, followed by its rows as text.

## Why

While a line is still arriving, nothing tells a paragraph from a pipe-less table header: the `|` can come later in the line and the delimiter row on the next. Rows of that line already printed to scrollback would then have to become a table header, which a print-once transcript cannot do (found in review: the table never appeared at all). Models write tables with leading pipes almost without exception. The alternative, holding every one-line paragraph until its line ends, gives up early commits for the commonest shape of model output.
