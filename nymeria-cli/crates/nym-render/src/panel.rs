//! What the slash panel and the form panel share: their columns and the look
//! of the selected row.

use nym_core::row::Style;

use crate::theme::Theme;

/// The narrowest name column, room permitting.
pub(crate) const NAME_MIN_WIDTH: usize = 14;
/// The blank columns between two columns.
pub(crate) const GUTTER: usize = 2;

/// `style` as a panel's row draws it: on the highlight when it is selected.
pub(crate) const fn on_row(style: Style, selected: bool, theme: &Theme) -> Style {
    if selected {
        style.on(theme.input_border)
    } else {
        style
    }
}
