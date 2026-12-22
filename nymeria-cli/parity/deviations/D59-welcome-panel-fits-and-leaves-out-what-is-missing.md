# D59: the welcome panel fits and leaves out what it does not know

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `welcome.rs` (`welcome_panel`) and `overview.rs` (`WelcomeInfo::from_overview`); tests `overview_inputs.rs`, `transcript_properties.rs` (`the_welcome_panel_fits_at_every_width`, `any_overview_maps_to_a_panel_and_a_bar_that_fit`), `welcome.rs` (`one_of_a_thing_is_said_in_the_singular`), snapshots `transcript_snapshots__welcome_*`.

## Python client

- The wolf (40 columns of braille) is always drawn, ASCII terminals included; where the box is narrower than the art, Rich folds each art row inside it. Fact rows are cut for a body of at least 28 columns, so in a narrower box they fold too.
- Every fact row is always shown. When the overview could not be fetched, or a section of it could not be built (the server then sends that section's defaults and names it in `section_errors`), the rows show zeros (`0 tools · 0 mcp · 0 callable`, `none`) beside the `WARNING fetch incomplete` footer.
- A value of the wrong type is turned into text with `str()` (`5`, `None`), or read as 0 for a count.
- A thread without a title shows its short id twice (`c0ffee12 · c0ffee12 · cli`).
- The `User` row falls back to the client's own user id when the overview has no display name.
- The `WARNING` footer lists failed sections in the order the server met them.

## Rust client

- The panel is never wider than the terminal at any width from 1 up: the box is dropped below 8 columns, the label column narrows from 13 to 9 columns below 30 columns of content, and the wolf shows only where it fits (40 columns of content) on a Unicode terminal. An ASCII terminal gets ` - ` separators and a `+-|` box.
- A fact whose data is missing has no row: a failed overview leaves the thread, the backend and the warning footer; a section named in `section_errors` reads as missing, so its defaults never show as the thread's figures. The model falls back to the context section's, as Python's does.
- A value of the wrong type leaves its fact out; a count must be a number.
- The short id shows once.
- The `User` row falls back to the overview's `user.id` (the client passes the overview and nothing else about the user).
- The footer rows are labelled `Config` and `Warning`; the second reads `could not read <sections>`, in name order (the protocol type keeps them in a sorted map).
- Counts agree with their noun (`1 tool`, `2 skills`), and the count of MCP tools is called that.
- The panel ends with what to do: `Type a message. / lists the commands, help lists the keys.`, under a rule of its own, wrapped where it does not fit.

## Why

R3: the panel renders at every width without exceeding it. A zero that reads as real is worse than a missing row next to a warning that says the fetch was incomplete. The order of failed sections carries no meaning. The first screen is the one place every user reads, and nothing on it said where to begin.
