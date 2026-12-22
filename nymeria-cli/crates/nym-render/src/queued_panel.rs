//! The queued panel, as the Python client draws it
//! (`rendering/queued_panel.py`): the messages typed during a turn that no
//! turn has read yet, oldest first, so the user sees what the model has not
//! seen. Which messages those are, and in what order, is the steering
//! machine's to say; this draws the list it is given.
//!
//! ```text
//! queued 1: also check the logs
//! queued 2: and the second host
//! queued 3: then summarise
//! +2 more queued (Down takes them back)
//! ```
//!
//! A message is one row: its white space folded to single spaces, cut to
//! the width with `...`, its text cleaned like every other row. The last
//! row ends with the key that takes them back, while it does and where
//! there is room for it beside the message. The panel sits
//! under the composer, above any slash or form panel, in the live region
//! only: nothing here reaches scrollback.

use nym_core::row::{Attrs, Row, Span, Style};

use nym_core::text::{one_line, truncate, width};

use crate::footer::FooterCtx;
use crate::plain::fit_row;

/// Messages listed at most; the rest are counted (`QUEUED_PANEL_MAX_ROWS`).
pub const MAX_ROWS: usize = 3;

/// The columns a message keeps before the key beside it gives way.
const TEXT_MIN_WIDTH: usize = 16;

/// The rows the panel takes for `count` queued messages when nothing is
/// short of room: none for none, one per message up to three, and a count
/// row past three.
#[must_use]
pub const fn queued_panel_height(count: usize) -> usize {
    if count > MAX_ROWS {
        MAX_ROWS + 1
    } else {
        count
    }
}

/// The panel for `messages` (oldest first, each the text it sends), with
/// the key that takes them back while `down_recalls` (not while the key has
/// another use, as in a form below), at most `max_rows` rows tall (`footer::panel_room` when it is the last part
/// under the composer). Short of room it lists fewer messages and keeps
/// the count of the rest; with one row it lists the oldest alone. Each row
/// is one terminal row no wider than the width, with no trailing space.
///
/// ```ignore
/// let room = panel_room(capacity, composer.text_rows(), below.len());
/// below.extend(queued_panel_rows(&queued, true, room, &footer_ctx));
/// ```
#[must_use]
pub fn queued_panel_rows<S: AsRef<str>>(
    messages: &[S],
    down_recalls: bool,
    max_rows: usize,
    ctx: &FooterCtx<'_>,
) -> Vec<Row> {
    let columns = ctx.width.max(1);
    let theme = ctx.theme;
    let count = messages.len();
    let room = queued_panel_height(count).min(max_rows);
    let shown = if count <= room.min(MAX_ROWS) {
        count
    } else if room <= 1 {
        room
    } else {
        room - 1
    };
    let counted = shown < count && shown < room;
    let hint = match count {
        _ if !down_recalls => "",
        1 => " (Down takes it back)",
        _ => " (Down takes them back)",
    };
    let quiet = Style::fg(theme.separator);
    let mut rows: Vec<Row> = messages[..shown]
        .iter()
        .enumerate()
        .map(|(index, message)| {
            let label = format!("queued {}: ", index + 1);
            let left = columns.saturating_sub(width(&label));
            let last = index + 1 == shown && !counted;
            let hint = if last && left >= TEXT_MIN_WIDTH + width(hint) {
                hint
            } else {
                ""
            };
            let text = truncate(&one_line(message.as_ref()), left - width(hint));
            fit_row(
                [
                    Span::styled(label, Style::fg(theme.prompt_busy).attr(Attrs::BOLD)),
                    Span::styled(text, Style::fg(theme.status_fg)),
                    Span::styled(hint, quiet),
                ],
                columns,
            )
        })
        .collect();
    if counted {
        let more = format!("+{} more queued", count - shown);
        let line = format!("{more}{hint}");
        let line = if width(&line) <= columns { line } else { more };
        rows.push(fit_row(
            [Span::styled(truncate(&line, columns), quiet)],
            columns,
        ));
    }
    rows
}
