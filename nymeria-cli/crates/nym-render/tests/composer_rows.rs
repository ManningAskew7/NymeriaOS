//! The composer as live rows (m2 plan, Slice R item 1): the Python client's
//! look (rules in `input_border`, the bold `› ` glyph colored by the prompt
//! state, continuation rows indented by the glyph), the ASCII fallback, the
//! marks of text scrolled out of view, the reverse search label, and at
//! every width from 1 to 200 rows that never overflow with the caret inside.
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use nym_core::composer::{Layout, LayoutRequest, SearchStatus, layout};
use nym_core::row::Row;
use nym_core::text;
use nym_render::composer::{ComposerRows, PromptState, composer_rows, composer_text_width};
use nym_render::footer::FooterCtx;
use nym_render::{RenderCaps, Theme};
use proptest::prelude::*;
use transcript_support::{ASCII, UNICODE, annotate, theme};

fn ctx(width: usize, theme: &Theme, caps: RenderCaps) -> FooterCtx<'_> {
    FooterCtx { width, theme, caps }
}

/// The layout the app would make at this terminal width.
fn lay(text: &str, caret: usize, width: usize, max_rows: usize, top: usize) -> Layout {
    layout(&LayoutRequest {
        max_rows,
        top,
        ..LayoutRequest::new(text, caret, composer_text_width(width))
    })
}

fn draw(text: &str, caret: usize, width: usize, prompt: PromptState) -> ComposerRows {
    let theme = theme();
    composer_rows(
        &lay(text, caret, width, 6, 0),
        prompt,
        None,
        &ctx(width, &theme, UNICODE),
    )
}

fn rule(width: usize) -> String {
    format!("[border:{}]", "─".repeat(width))
}

#[test]
fn rules_frame_the_text_and_the_glyph_opens_its_first_row() {
    let text = "hello world\nsecond line";
    let composer = draw(text, text.len(), 20, PromptState::Idle);
    assert_eq!(
        annotate(&composer.rows()),
        format!(
            "|{}\n|[prompt,b:› ]hello world\n|  second line\n|{}\n",
            rule(20),
            rule(20)
        )
    );
    assert_eq!(composer.caret(), (2, 13), "after `line`, past the indent");
    assert_eq!(composer.text_rows(), 2);
}

#[test]
fn the_glyph_color_follows_the_prompt_state_and_stays_bold() {
    for (prompt, slot) in [
        (PromptState::Idle, "prompt"),
        (PromptState::Busy, "busy"),
        (PromptState::Error, "perror"),
    ] {
        let rows = draw("hi", 2, 20, prompt).rows();
        assert_eq!(
            annotate(&rows[1..2]),
            format!("|[{slot},b:› ]hi\n"),
            "{prompt:?}"
        );
    }
}

#[test]
fn a_text_step_shows_the_pen_and_names_its_field_on_the_top_rule() {
    let field = PromptState::Form {
        field: Some("API key"),
        busy: false,
    };
    let rows = draw("hi", 2, 24, field).rows();
    assert_eq!(
        annotate(&rows[..2]),
        "|[border:──] [accent,b:API key] [border:─────────────]\n|[accent,b:✎ ]hi\n"
    );
    let unnamed = PromptState::Form {
        field: Some(" \n "),
        busy: false,
    };
    assert_eq!(
        draw("", 0, 24, unnamed).rows()[0].text(),
        format!("── Input {}", "─".repeat(15)),
        "a field with no label is the Input"
    );
    let busy = PromptState::Form {
        field: Some("Code"),
        busy: true,
    };
    assert_eq!(
        annotate(&draw("hi", 2, 24, busy).rows()[..2]),
        format!(
            "|[border:──] [busy,b:Code] [border:{}]\n|[busy,b:✎ ]hi\n",
            "─".repeat(16)
        ),
        "a submit in flight takes the busy color"
    );
}

#[test]
fn a_list_step_shows_the_dot_and_leaves_the_rule_plain() {
    let list = PromptState::Form {
        field: None,
        busy: false,
    };
    let rows = draw("son", 3, 20, list).rows();
    assert_eq!(
        annotate(&rows[..2]),
        format!("|{}\n|[accent,b:◉ ]son\n", rule(20))
    );
    assert_eq!(
        draw("son", 3, 20, list).caret(),
        (1, 5),
        "the glyph is two columns"
    );
}

#[test]
fn form_glyphs_fall_back_to_ascii_and_the_label_is_cleaned() {
    let theme = theme();
    let draw = |field: Option<&str>| {
        composer_rows(
            &lay("x", 1, 30, 6, 0),
            PromptState::Form { field, busy: false },
            None,
            &ctx(30, &theme, ASCII),
        )
        .rows()
    };
    let rows = draw(Some("to\u{1b}[2Jk\u{202e}en\tname"));
    assert_eq!(rows[0].text(), format!("-- token name {}", "-".repeat(16)));
    assert_eq!(rows[1].text(), "> x");
    assert_eq!(draw(None)[1].text(), "> x");
}

#[test]
fn a_secret_field_is_drawn_masked_and_a_search_still_wins_the_rule() {
    let theme = theme();
    let secret = "sk-live-0123456789abcdef";
    let field = PromptState::Form {
        field: Some("Token"),
        busy: false,
    };
    let laid_out = layout(&LayoutRequest {
        mask: true,
        ..LayoutRequest::new(secret, secret.len(), composer_text_width(40))
    });
    let rows = composer_rows(&laid_out, field, None, &ctx(40, &theme, UNICODE)).rows();
    let shown: String = rows.iter().map(Row::text).collect();
    assert!(!shown.contains("0123"), "{shown}");
    assert!(shown.contains("cdef"), "the last four show: {shown}");
    assert!(
        rows[0].text().contains(" Token "),
        "the label is not masked"
    );

    let rows = composer_rows(
        &laid_out,
        field,
        Some(SearchStatus {
            query: "q",
            failing: false,
        }),
        &ctx(40, &theme, UNICODE),
    )
    .rows();
    assert!(rows[0].text().contains("(reverse-i-search)`q'"));
    assert!(!rows[0].text().contains("Token"));
}

#[test]
fn ascii_terminals_get_ascii_rules_and_glyph() {
    let theme = theme();
    let composer = composer_rows(
        &lay("hi", 2, 12, 6, 0),
        PromptState::Idle,
        None,
        &ctx(12, &theme, ASCII),
    );
    assert_eq!(
        annotate(&composer.rows()),
        "|[border:------------]\n|[prompt,b:> ]hi\n|[border:------------]\n"
    );
}

#[test]
fn an_empty_draft_is_the_glyph_alone_with_the_caret_after_it() {
    let composer = draw("", 0, 30, PromptState::Idle);
    assert_eq!(annotate(&composer.rows()[1..2]), "|[prompt,b:› ]\n");
    assert_eq!(composer.caret(), (1, 2));
}

#[test]
fn wrapped_text_continues_under_the_text_not_under_the_glyph() {
    // Terminal width 10: 8 columns for text, one of them the caret's.
    let text = "abcdefghijklmn";
    let composer = draw(text, text.len(), 10, PromptState::Idle);
    let rows = composer.rows();
    assert_eq!(
        rows.iter().map(Row::text).collect::<Vec<_>>(),
        [
            "─".repeat(10),
            "› abcdefg".into(),
            "  hijklmn".into(),
            "─".repeat(10)
        ]
    );
    assert_eq!(composer.caret(), (2, 9), "the last column, kept for it");
}

#[test]
fn wide_characters_keep_whole_and_the_caret_counts_cells() {
    let text = "日本語日本語";
    let composer = draw(text, text.len(), 9, PromptState::Idle);
    let rows = composer.rows();
    assert_eq!(rows[1].text(), "› 日本語");
    assert_eq!(rows[2].text(), "  日本語");
    assert!(rows.iter().all(|row| row.width() <= 9));
    assert_eq!(composer.caret(), (2, 8));
}

#[test]
fn scrolled_text_says_how_many_rows_are_out_of_view_on_each_side() {
    let theme = theme();
    let text = "l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10";
    let at_line = |line: usize| {
        text.match_indices('\n')
            .nth(line - 1)
            .map_or(text.len(), |(i, _)| i)
    };
    let draw = |caret: usize, top: usize, caps: RenderCaps| {
        composer_rows(
            &lay(text, caret, 24, 3, top),
            PromptState::Idle,
            None,
            &ctx(24, &theme, caps),
        )
        .rows()
    };

    // At the end: seven rows above, none below, and no glyph (the text's
    // first row is out of view).
    let rows = draw(text.len(), 0, UNICODE);
    assert_eq!(
        annotate(&rows),
        "|[border:─────────────] [sep:↑ 7 more] [border:─]\n|  l8\n|  l9\n|  l10\n|[border:────────────────────────]\n"
    );
    // At the start: the glyph, and the rest below.
    let rows = draw(0, 0, UNICODE);
    assert_eq!(rows[1].text(), "› l1");
    assert_eq!(rows[0].text(), "─".repeat(24));
    assert_eq!(rows[4].text(), format!("{} ↓ 7 more ─", "─".repeat(13)));
    // In the middle: both.
    let rows = draw(at_line(5), 3, UNICODE);
    assert_eq!(
        rows.iter().map(Row::text).collect::<Vec<_>>(),
        [
            format!("{} ↑ 3 more ─", "─".repeat(13)),
            "  l4".into(),
            "  l5".into(),
            "  l6".into(),
            format!("{} ↓ 4 more ─", "─".repeat(13)),
        ]
    );
    // ASCII arrows.
    let rows = draw(at_line(5), 3, ASCII);
    assert_eq!(rows[0].text(), format!("{} ^ 3 more -", "-".repeat(13)));
    assert_eq!(rows[4].text(), format!("{} v 4 more -", "-".repeat(13)));
}

#[test]
fn a_reverse_search_names_itself_on_the_top_rule() {
    let theme = theme();
    let draw = |query: &str, failing: bool, width: usize| {
        composer_rows(
            &lay("git status", 0, width, 6, 0),
            PromptState::Idle,
            Some(SearchStatus { query, failing }),
            &ctx(width, &theme, UNICODE),
        )
        .rows()
    };
    assert_eq!(
        annotate(&draw("sta", false, 40)[..1]),
        "|[border:──] [accent:(reverse-i-search)`sta'] [border:─────────────]\n"
    );
    assert_eq!(
        annotate(&draw("zz", true, 40)[..1]),
        "|[border:──] [busy:(failed reverse-i-search)`zz'] [border:───────]\n"
    );
    // Too narrow for the whole label: cut, and the rule still fills the row.
    let rows = draw("sta", false, 16);
    assert_eq!(rows[0].text(), "── (reverse... ─");
    assert_eq!(rows[0].width(), 16);
}

#[test]
fn the_search_label_outlasts_the_scroll_mark() {
    let theme = theme();
    let text = "1\n2\n3\n4\n5";
    let draw = |width: usize| {
        composer_rows(
            &lay(text, text.len(), width, 2, 0),
            PromptState::Idle,
            Some(SearchStatus {
                query: "",
                failing: false,
            }),
            &ctx(width, &theme, UNICODE),
        )
        .rows()[0]
            .text()
    };
    assert_eq!(
        draw(40),
        format!("── (reverse-i-search)`' {} ↑ 3 more ─", "─".repeat(5))
    );
    assert_eq!(
        draw(30),
        format!("── (reverse-i-search)`' {}", "─".repeat(6))
    );
}

#[test]
fn search_text_is_cleaned_before_it_is_drawn() {
    let theme = theme();
    let rows = composer_rows(
        &lay("x", 1, 60, 6, 0),
        PromptState::Idle,
        Some(SearchStatus {
            query: "a\u{1b}[2Jb\u{202e}c",
            failing: false,
        }),
        &ctx(60, &theme, UNICODE),
    )
    .rows();
    assert!(rows[0].text().contains("`abc'"), "{}", rows[0].text());
}

#[test]
fn the_text_width_leaves_room_for_the_glyph_and_is_never_zero() {
    assert_eq!(composer_text_width(80), 78);
    assert_eq!(composer_text_width(5), 3);
    for width in 0..=2 {
        assert_eq!(composer_text_width(width), 1, "0 would read as unknown");
    }
}

/// Text the composer can hold, with what it should never hold mixed in.
fn piece() -> impl Strategy<Value = &'static str> {
    prop::sample::select(vec![
        "a",
        "word ",
        "  ",
        "\n",
        "\t",
        "日本",
        "🙂",
        "e\u{301}",
        // One cluster three columns wide.
        "👨\u{200D}❤",
        "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "\u{1b}[31m",
        "\u{202e}",
        "\u{200b}",
    ])
}

fn prompt() -> impl Strategy<Value = PromptState<'static>> {
    prop::sample::select(vec![
        PromptState::Idle,
        PromptState::Busy,
        PromptState::Error,
        PromptState::Form {
            field: Some("API key"),
            busy: false,
        },
        PromptState::Form {
            field: Some("\u{1b}[2J\u{202e}"),
            busy: true,
        },
        PromptState::Form {
            field: None,
            busy: false,
        },
    ])
}

/// The glyph the first text row opens with.
fn glyph_for(prompt: PromptState<'_>, unicode: bool) -> &'static str {
    match (unicode, prompt) {
        (false, _) => "> ",
        (true, PromptState::Form { field: Some(_), .. }) => "✎ ",
        (true, PromptState::Form { field: None, .. }) => "◉ ",
        (true, _) => "› ",
    }
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 1000,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Any draft at any width from 1 to 200: one row per layout row plus two
    /// rules, none wider than the width, nothing unsafe in a span, the caret
    /// on a text row and left of the edge, the glyph exactly when the
    /// text's first row shows; and from width 5 up, nothing the layout laid
    /// out is cut (the text width and the drawing agree).
    #[test]
    fn any_composer_fits_its_width(
        pieces in prop::collection::vec(piece(), 0..40),
        caret_pick in 0usize..1000,
        width in 1usize..=200,
        max_rows in 1usize..=6,
        top in 0usize..30,
        prompt in prompt(),
        unicode in any::<bool>(),
        search in prop::option::of(("[a-z\u{1b}\u{202e} ]{0,30}", any::<bool>())),
        mask in any::<bool>(),
    ) {
        let draft: String = pieces.concat();
        let boundaries: Vec<usize> = text::graphemes(&draft)
            .scan(0, |at, grapheme| { let start = *at; *at += grapheme.len(); Some(start) })
            .chain([draft.len()])
            .collect();
        let caret = boundaries[caret_pick % boundaries.len()];
        let laid_out = layout(&LayoutRequest {
            max_rows,
            top,
            mask,
            ..LayoutRequest::new(&draft, caret, composer_text_width(width))
        });
        let theme = theme();
        let caps = RenderCaps { unicode, hyperlinks: false, color: true };
        let search = search.as_ref().map(|(query, failing)| SearchStatus { query, failing: *failing });
        let composer = composer_rows(&laid_out, prompt, search, &ctx(width, &theme, caps));
        let rows = composer.rows();

        prop_assert_eq!(rows.len(), laid_out.rows.len() + 2);
        prop_assert_eq!(composer.text_rows(), laid_out.rows.len());
        for (index, row) in rows.iter().enumerate() {
            prop_assert!(row.width() <= width, "row {} is {} wide at {}: {:?}", index, row.width(), width, row.text());
            for span in &row.spans {
                prop_assert!(
                    !span.text.chars().any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'),
                    "row {}: {:?}", index, span.text
                );
            }
        }
        let (row, column) = composer.caret();
        prop_assert!((1..=laid_out.rows.len()).contains(&row), "caret row {}", row);
        prop_assert!(column < width, "caret column {} at width {}", column, width);

        let rule = if unicode { "─" } else { "-" };
        let glyph = glyph_for(prompt, unicode);
        for border in [&rows[0], &rows[rows.len() - 1]] {
            let shown = border.text();
            prop_assert!(shown.starts_with(rule) && shown.ends_with(rule), "{:?}", shown);
            prop_assert_eq!(border.width(), width, "a rule spans the row");
        }
        if width >= 2 {
            prop_assert_eq!(rows[1].text().starts_with(glyph), laid_out.top == 0);
        }
        if width >= 5 {
            for (index, (drawn, source)) in rows[1..rows.len() - 1].iter().zip(&laid_out.rows).enumerate() {
                // An over-wide cluster is the one thing the layout lets
                // overhang; it is cut here.
                if source.width() <= composer_text_width(width) {
                    let lead = if index == 0 && laid_out.top == 0 { glyph } else { "  " };
                    prop_assert_eq!(drawn.text(), format!("{lead}{}", text::sanitize(&source.text())));
                }
            }
        }
    }
}
