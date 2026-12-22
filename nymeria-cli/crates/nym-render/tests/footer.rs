//! The live region (m2 plan, Slice R item 2): tail, one blank row, status
//! bar, composer, rows below, in that order; when it does not fit, the tail
//! gives way first (its last rows under an "N rows above" row), then the
//! rows below from the bottom, then composer text rows down to the caret's;
//! never more rows than the capacity, none wider than the width, the caret
//! always on a returned row. A panel under the composer (plan m3, lane R
//! item 5) is rendered at `panel_room` rows: it gets what the composer and
//! the under bar leave, gives way before them by its own order (the
//! selected row last), and the tail gives way before it.
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use nym_core::composer::{LayoutRequest, layout};
use nym_core::row::{Row, Span, Style};
use nym_render::composer::{ComposerRows, PromptState, composer_rows, composer_text_width};
use nym_render::footer::{
    FooterCtx, FooterParts, LiveRegion, composer_max_rows, footer_rows, live_region, panel_room,
};
use nym_render::slash_panel::{MarkerKind, SlashPanelView, SlashRow, slash_panel_rows};
use nym_render::{RenderCaps, Theme};
use proptest::prelude::*;
use transcript_support::{UNICODE, annotate, texts, theme};

/// A composer showing every one of `lines` text rows (`l0`, `l1`, ...) with
/// the caret at the end of line `caret`.
fn composer(lines: usize, caret: usize, width: usize, theme: &Theme) -> ComposerRows {
    let text: Vec<String> = (0..lines).map(|line| format!("l{line}")).collect();
    let text = text.join("\n");
    let at = text
        .match_indices('\n')
        .nth(caret)
        .map_or(text.len(), |(i, _)| i);
    let laid_out = layout(&LayoutRequest {
        max_rows: lines,
        ..LayoutRequest::new(&text, at, composer_text_width(width))
    });
    composer_rows(
        &laid_out,
        PromptState::Idle,
        None,
        &FooterCtx {
            width,
            theme,
            caps: UNICODE,
        },
    )
}

fn labelled(prefix: &str, count: usize) -> Vec<Row> {
    (0..count)
        .map(|index| Row::plain(format!("{prefix}{index}")))
        .collect()
}

struct Case {
    tail: usize,
    lines: usize,
    caret: usize,
    below: usize,
}

fn region(case: &Case, capacity: usize, width: usize) -> LiveRegion {
    let theme = theme();
    live_region(
        FooterParts {
            tail: labelled("t", case.tail),
            status: Row::plain("status"),
            composer: composer(case.lines, case.caret, width, &theme),
            below: labelled("b", case.below),
        },
        capacity,
        &FooterCtx {
            width,
            theme: &theme,
            caps: UNICODE,
        },
    )
}

fn rule(width: usize) -> String {
    "─".repeat(width)
}

#[test]
fn everything_in_order_with_one_blank_row_above_the_status_bar() {
    let case = Case {
        tail: 2,
        lines: 2,
        caret: 1,
        below: 1,
    };
    let got = region(&case, 40, 20);
    assert_eq!(
        texts(&got.rows),
        [
            "t0".into(),
            "t1".into(),
            String::new(),
            "status".into(),
            rule(20),
            "› l0".into(),
            "  l1".into(),
            rule(20),
            "b0".into(),
        ]
    );
    assert_eq!(got.caret, Some((6, 4)), "after `l1`");
}

#[test]
fn the_blank_row_stays_when_there_is_no_tail() {
    let got = region(
        &Case {
            tail: 0,
            lines: 1,
            caret: 0,
            below: 0,
        },
        40,
        20,
    );
    assert_eq!(
        texts(&got.rows),
        [
            String::new(),
            "status".into(),
            rule(20),
            "› l0".into(),
            rule(20)
        ]
    );
    assert_eq!(got.caret, Some((3, 4)));
}

#[test]
fn a_tail_too_tall_shows_its_last_rows_under_a_count() {
    let case = Case {
        tail: 10,
        lines: 1,
        caret: 0,
        below: 0,
    };
    // The footer takes five rows; four are left for the tail.
    let got = region(&case, footer_rows(1, 0) + 4, 30);
    assert_eq!(got.rows.len(), 9);
    assert_eq!(
        annotate(&got.rows[..5]),
        "|  [sep:... 7 rows above]\n|t7\n|t8\n|t9\n|\n"
    );
    assert_eq!(got.caret, Some((7, 4)));
}

#[test]
fn rows_below_give_way_from_the_bottom_before_any_composer_row() {
    let case = Case {
        tail: 3,
        lines: 3,
        caret: 2,
        below: 3,
    };
    let got = region(&case, footer_rows(3, 1), 20);
    assert_eq!(
        texts(&got.rows),
        [
            String::new(),
            "status".into(),
            rule(20),
            "› l0".into(),
            "  l1".into(),
            "  l2".into(),
            rule(20),
            "b0".into(),
        ],
        "no tail, the first row below only"
    );
}

#[test]
fn composer_rows_give_way_down_to_the_caret_row_and_what_it_follows() {
    let theme = theme();
    for (caret, kept) in [
        (0, ["› l0", "  l1"]),
        (1, ["› l0", "  l1"]),
        (3, ["  l2", "  l3"]),
    ] {
        let got = live_region(
            FooterParts {
                tail: labelled("t", 2),
                status: Row::plain("status"),
                composer: composer(5, caret, 20, &theme),
                below: labelled("b", 2),
            },
            footer_rows(2, 0),
            &FooterCtx {
                width: 20,
                theme: &theme,
                caps: UNICODE,
            },
        );
        assert_eq!(
            texts(&got.rows),
            [
                String::new(),
                "status".into(),
                rule(20),
                kept[0].into(),
                kept[1].into(),
                rule(20),
            ],
            "caret on line {caret}"
        );
        let (row, _) = got.caret.unwrap();
        assert_eq!(
            got.rows[row].text().trim_start_matches(['›', ' ']),
            format!("l{caret}")
        );
    }
}

#[test]
fn a_tiny_terminal_keeps_the_caret_row_last() {
    let case = Case {
        tail: 4,
        lines: 3,
        caret: 1,
        below: 2,
    };
    let expected: [&[&str]; 6] = [
        &[],
        &["  l1"],
        &["status", "  l1"],
        &["status", "─", "  l1"],
        &["status", "─", "  l1", "─"],
        &["", "status", "─", "  l1", "─"],
    ];
    for (capacity, want) in expected.iter().enumerate() {
        let got = region(&case, capacity, 1);
        let shown: Vec<String> = got.rows.iter().map(Row::text).collect();
        let want: Vec<String> = want
            .iter()
            .map(|row| {
                // At width 1 every row is cut to its first column.
                row.chars().next().map(String::from).unwrap_or_default()
            })
            .collect();
        assert_eq!(shown, want, "capacity {capacity}");
        match got.caret {
            None => assert_eq!(capacity, 0),
            Some((row, column)) => {
                assert_eq!(column, 0);
                assert_eq!(got.rows[row].text(), " ", "the caret's text row");
            }
        }
    }
}

#[test]
fn footer_sizes_for_the_tail_budget_and_the_composer_layout() {
    assert_eq!(
        footer_rows(1, 0),
        5,
        "blank, status, two rules, one text row"
    );
    assert_eq!(footer_rows(3, 2), 9);
    for (capacity, rows) in [(0, 1), (4, 1), (5, 1), (6, 2), (9, 5), (10, 6), (100, 6)] {
        assert_eq!(composer_max_rows(capacity), rows, "capacity {capacity}");
    }
}

#[test]
fn rows_wider_than_the_width_are_cut_and_trailing_space_is_kept() {
    let theme = theme();
    let bar = Style::default().on(nym_core::row::Color::Indexed(4));
    let got = live_region(
        FooterParts {
            tail: vec![Row::plain("日")],
            status: Row::plain("x".repeat(50)),
            composer: composer(1, 0, 10, &theme),
            below: vec![Row::from_spans(vec![Span::styled(
                format!("hi{}", " ".repeat(12)),
                bar,
            )])],
        },
        20,
        &FooterCtx {
            width: 10,
            theme: &theme,
            caps: UNICODE,
        },
    );
    assert!(got.rows.iter().all(|row| row.width() <= 10));
    assert_eq!(got.rows[2].text(), "x".repeat(10));
    assert_eq!(
        got.rows.last().unwrap().spans,
        [Span::styled(format!("hi{}", " ".repeat(8)), bar)],
        "a background bar is cut to the width, not trimmed"
    );
    let narrow = live_region(
        FooterParts {
            tail: vec![Row::plain("日")],
            status: Row::plain("s"),
            composer: composer(1, 0, 1, &theme),
            below: Vec::new(),
        },
        20,
        &FooterCtx {
            width: 1,
            theme: &theme,
            caps: UNICODE,
        },
    );
    assert_eq!(
        narrow.rows[0].text(),
        "",
        "a two-column character is cut whole"
    );
}

/// A slash panel of `count` rows (`/c00`, `/c01`, ...) with `selected`.
fn slash_view(count: usize, selected: usize) -> SlashPanelView {
    SlashPanelView {
        rows: (0..count)
            .map(|index| SlashRow {
                command: format!("/c{index:02}"),
                hint: String::new(),
                marker: "shows".to_owned(),
                kind: MarkerKind::Shows,
                description: format!("row {index}"),
                alias_of: None,
            })
            .collect(),
        selected,
        keys: String::new(),
    }
}

/// The region with `under` rows (`u0`, ...) under the composer and then
/// the panel, rendered at the room [`panel_room`] leaves it.
fn region_with_panel(
    case: &Case,
    under: usize,
    view: &SlashPanelView,
    capacity: usize,
    width: usize,
) -> (LiveRegion, usize) {
    let theme = theme();
    let ctx = FooterCtx {
        width,
        theme: &theme,
        caps: UNICODE,
    };
    let composer = composer(case.lines, case.caret, width, &theme);
    let room = panel_room(capacity, composer.text_rows(), under);
    let mut below = labelled("u", under);
    below.extend(slash_panel_rows(view, room, &ctx));
    let region = live_region(
        FooterParts {
            tail: labelled("t", case.tail),
            status: Row::plain("status"),
            composer,
            below,
        },
        capacity,
        &ctx,
    );
    (region, room)
}

/// Whether a row is drawn on the selection color.
fn highlighted(row: &Row) -> bool {
    row.spans
        .iter()
        .any(|span| span.style.bg != nym_core::row::Color::Default)
}

#[test]
fn a_panel_gets_the_room_the_composer_leaves_and_the_tail_goes_first() {
    let case = Case {
        tail: 3,
        lines: 2,
        caret: 1,
        below: 0,
    };
    let view = slash_view(15, 7);
    // Blank, status, two rules, two text rows and the under bar take
    // seven rows; five are left for the panel and none for the tail.
    let (got, room) = region_with_panel(&case, 1, &view, 12, 40);
    assert_eq!(room, 5);
    assert_eq!(
        texts(&got.rows),
        [
            String::new(),
            "status".into(),
            rule(40),
            "› l0".into(),
            "  l1".into(),
            rule(40),
            "u0".into(),
            "/c04              shows  row 4".into(),
            "/c05              shows  row 5".into(),
            "/c06              shows  row 6".into(),
            "/c07              shows  row 7".into(),
            "+11 more, keep typing to filter".into(),
        ]
    );
    assert!(highlighted(&got.rows[10]), "the selected row");
    assert_eq!(got.caret, Some((4, 4)));

    // Three rows less: the panel narrows to its selected row and count,
    // then to the selected row alone; the composer keeps every row.
    let (got, _) = region_with_panel(&case, 1, &view, 9, 40);
    assert_eq!(
        texts(&got.rows[6..]),
        [
            "u0",
            "/c07              shows  row 7",
            "+14 more, keep typing to filter"
        ]
    );
    let (got, _) = region_with_panel(&case, 1, &view, 8, 40);
    assert_eq!(
        texts(&got.rows[6..]),
        ["u0", "/c07              shows  row 7"]
    );
    let (got, room) = region_with_panel(&case, 1, &view, 7, 40);
    assert_eq!(room, 0);
    assert_eq!(texts(&got.rows[3..]), ["› l0", "  l1", &rule(40), "u0"]);
}

/// The group each row of a region built by [`region`] at width 60 belongs
/// to, in the order they must appear.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Group {
    Marker,
    Tail,
    Gap,
    Status,
    Top,
    Text,
    Bottom,
    Below,
}

fn groups(rows: &[Row]) -> Vec<Group> {
    let mut seen_rule = false;
    rows.iter()
        .map(|row| {
            let shown = row.text();
            if shown.starts_with("  ... ") {
                Group::Marker
            } else if shown.starts_with('t') {
                Group::Tail
            } else if shown.is_empty() {
                Group::Gap
            } else if shown == "status" {
                Group::Status
            } else if shown.starts_with('─') {
                let group = if seen_rule { Group::Bottom } else { Group::Top };
                seen_rule = true;
                group
            } else if shown.starts_with('b') {
                Group::Below
            } else {
                Group::Text
            }
        })
        .collect()
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 2000,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Any parts in any capacity: what fits is shown exactly; what does not
    /// gives way in the fixed order, and room is never left unused.
    #[test]
    fn the_region_gives_way_in_order_and_uses_its_room(
        tail in 0usize..30,
        lines in 1usize..=6,
        caret_pick in 0usize..6,
        below in 0usize..5,
        capacity in 0usize..45,
    ) {
        let case = Case { tail, lines, caret: caret_pick % lines, below };
        let got = region(&case, capacity, 60);
        let footer = footer_rows(lines, below);
        prop_assert_eq!(got.rows.len(), capacity.min(tail + footer));

        let theme = theme();
        if capacity >= tail + footer {
            let mut whole = labelled("t", tail);
            whole.extend([Row::blank(), Row::plain("status")]);
            whole.extend(composer(lines, case.caret, 60, &theme).rows());
            whole.extend(labelled("b", below));
            prop_assert_eq!(&got.rows, &whole);
        }

        let kinds = groups(&got.rows);
        prop_assert!(kinds.windows(2).all(|pair| pair[0] <= pair[1]), "{:?}", kinds);
        let count = |group: Group| kinds.iter().filter(|kind| **kind == group).count();
        let tail_shown = count(Group::Tail) + count(Group::Marker);
        if count(Group::Below) < below {
            prop_assert_eq!(tail_shown, 0, "the tail went before a row below: {:?}", kinds);
        }
        if count(Group::Text) < lines {
            prop_assert_eq!(count(Group::Below), 0, "rows below went before composer rows");
        }
        let chrome = count(Group::Gap) + count(Group::Status) + count(Group::Top) + count(Group::Bottom);
        if chrome < 4 {
            prop_assert!(count(Group::Text) <= 1, "chrome went before composer rows: {:?}", kinds);
        }
        if count(Group::Marker) == 1 {
            let shown = count(Group::Tail);
            prop_assert_eq!(got.rows[0].text(), format!("  ... {} rows above", tail - shown));
            prop_assert_eq!(texts(&got.rows[1..=shown]), texts(&labelled("t", tail)[tail - shown..]));
        }

        match got.caret {
            None => prop_assert_eq!(capacity, 0),
            Some((row, column)) => {
                prop_assert!(row < got.rows.len());
                let shown = got.rows[row].text();
                prop_assert_eq!(shown.trim_start_matches(['›', ' ']), format!("l{}", case.caret));
                prop_assert!(column < 60);
            }
        }
    }

    /// With a panel rendered at `panel_room`: never more rows than the
    /// capacity; the tail goes before any panel row, the panel before the
    /// under bar, and the under bar before any composer text row; the
    /// selected row is the panel's last to go; the caret stays on its row.
    #[test]
    fn a_panel_gives_way_before_the_composer_and_keeps_its_selected_row(
        tail in 0usize..20,
        lines in 1usize..=6,
        caret_pick in 0usize..6,
        under in 0usize..3,
        rows in 0usize..25,
        selected in 0usize..30,
        capacity in 0usize..45,
    ) {
        let case = Case { tail, lines, caret: caret_pick % lines, below: 0 };
        let view = slash_view(rows, selected);
        let (got, room) = region_with_panel(&case, under, &view, capacity, 60);
        prop_assert!(got.rows.len() <= capacity);
        let shown = |prefix: &[char]| got.rows.iter().filter(|row| row.text().starts_with(prefix)).count();
        let panel_shown = shown(&['/', '+', 'N']);
        let full = {
            let theme = theme();
            slash_panel_rows(&view, usize::MAX, &FooterCtx { width: 60, theme: &theme, caps: UNICODE }).len()
        };
        prop_assert_eq!(panel_shown, full.min(room));
        let tail_shown = got.rows.iter().filter(|row| {
            let shown = row.text();
            shown.starts_with('t') || shown.starts_with("  ... ")
        }).count();
        if panel_shown < full {
            prop_assert_eq!(tail_shown, 0, "the tail went before a panel row");
        }
        if shown(&['u']) < under {
            prop_assert_eq!(panel_shown, 0, "the under bar went before a panel row");
        }
        if shown_text(&got.rows) < lines {
            prop_assert_eq!(shown(&['u']) + panel_shown, 0, "rows below went before composer rows");
        }
        if panel_shown > 0 && rows > 0 {
            prop_assert_eq!(got.rows.iter().filter(|row| highlighted(row)).count(), 1, "the selected row");
        }
        match got.caret {
            None => prop_assert_eq!(capacity, 0),
            Some((row, _)) => {
                let shown = got.rows[row].text();
                prop_assert_eq!(shown.trim_start_matches(['›', ' ']), format!("l{}", case.caret));
            }
        }
    }

    /// At any width and capacity no row is wider than the width and the
    /// caret is left of the edge.
    #[test]
    fn no_row_overflows_at_any_width(
        tail in 0usize..12,
        lines in 1usize..=6,
        caret_pick in 0usize..6,
        below in 0usize..4,
        capacity in 0usize..30,
        width in 1usize..=200,
    ) {
        let theme = theme();
        let long = "日本語 and a long line ".repeat(20);
        let got = live_region(
            FooterParts {
                tail: vec![Row::plain(long.clone()); tail],
                status: Row::plain(long.clone()),
                composer: composer(lines, caret_pick % lines, width, &theme),
                below: vec![Row::plain(long); below],
            },
            capacity,
            &FooterCtx { width, theme: &theme, caps: RenderCaps::default() },
        );
        prop_assert!(got.rows.len() <= capacity);
        for row in &got.rows {
            prop_assert!(row.width() <= width, "{} wide at {}", row.width(), width);
        }
        if let Some((row, column)) = got.caret {
            prop_assert!(row < got.rows.len() && column < width);
        }
    }
}

/// Composer text rows in a region built by [`region_with_panel`] at width
/// 60: they start with the glyph or the indent and hold `l<n>`.
fn shown_text(rows: &[Row]) -> usize {
    rows.iter()
        .filter(|row| {
            let shown = row.text();
            shown.trim_start_matches(['›', ' ']).starts_with('l')
                && (shown.starts_with("› ") || shown.starts_with("  "))
        })
        .count()
}
