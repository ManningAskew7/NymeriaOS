# D90: small differences in how a command's output is drawn

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 3, lane R; fences since milestone 4 lane C, the closing-fence rule since its review fixes (`command_output.rs` `blocks_are_cut_as_the_python_splitter_cuts_complete_text`, `exchange_output.rs` `aligned_rows_tables_fences_and_lists_are_drawn_as_the_python_client_draws_them`). `nym-render` `command_output.rs`; tests `nym-render/tests/exchange_output.rs` (the Python references in its comments were taken by running the Python client's `RichConsoleCommandOutputSink` at width 40), `transcript_snapshots.rs` (`command_exchanges_*`).

## Python client

`rendering/command_output.py` keeps aligned lines verbatim in a two-column gutter, pops `**Done.**`, `**Error:**` and `**Warning:**` (or an error or warning level) into a `✓`, `✗` or `!` glyph, and renders fences, tables, rules and unaligned headings and lists through Rich. Along the way: the glyph line wraps back to column 0; a result that is only `**Done.**` prints nothing at all; a link in a verbatim line prints as `\text` (the line is escaped for Rich before the link pattern is applied, so the pattern never matches: `rendering/markdown.py` `render_inline_rich`); Rich adds a blank row before a list or table that opens the output; a block whose first line is indented four spaces is drawn as code.

## Rust client

Same gutter, glyphs (`+`, `x`, `!` in ASCII), block rules and colors, with these differences: the glyph line wraps inside the gutter; a glyph with nothing after it shows its word (`✓ Done.`, `✗ Error.`), so an echoed command never stands without its outcome; a link shows its text; no blank row opens the output; an indented first line is aligned text, kept verbatim (commands indent to align, not to quote code); a fenced block is its body, each line as written in the gutter with no styling and no marker rows; a fence opens only when a closing fence follows (a closing fence takes no info string), so a lone line of backticks or tildes, an underline, is text and the output after it keeps its look; a fence that opens ends the paragraph before it (`/doctor` and `/details` write a label line straight above a fence, which Python's splitter and this client's before lane C read as one paragraph, drawing the backticks as lines of their own); a table needs its leading pipe (D43). The output's blank row comes from the exchange's spacing (D89).

## Why

The first three are defects of the Python sink (lost alignment, a silent result, a stray backslash). A fence in command output quotes a payload or rows that are already laid out: drawn as markdown it showed lone backtick lines, and a highlighter has nothing to add to it. The leading blank row is a Rich layout artifact that no other output has. An indented first line in command output is a usage table far more often than code. D08 and D43 apply to every markdown block this client draws.
