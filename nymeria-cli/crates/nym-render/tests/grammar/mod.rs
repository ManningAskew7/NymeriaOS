//! Generated replies for the differential properties, ported from review
//! round 1's search: free lines built from inline pieces behind random line
//! prefixes, or documents built from nested block templates (lists, quotes,
//! fences, tables, indented code, HTML, definitions, lazy lines), then cut
//! into chunks anywhere, at any width from 1 to 80.

use nym_render::RenderCaps;
use proptest::collection::vec;
use proptest::option;
use proptest::prelude::*;
use proptest::sample::{Index, select};

/// Words, every delimiter, link and image parts, HTML including comment and
/// instruction forms, entities and numeric character references (some
/// decode to control or format characters), escapes, CJK, emoji with
/// variation selectors, keycaps and joiners, pipes, URLs and tabs.
const INLINE: &[&str] = &[
    "a",
    "bb",
    "ccc",
    "word",
    "words",
    "longerword",
    "x",
    "the",
    "and",
    "*",
    "**",
    "***",
    "_",
    "__",
    "~",
    "~~",
    "`",
    "``",
    "```",
    "[",
    "]",
    "](u)",
    "](https://x.io/p)",
    "![",
    "](u",
    ")",
    "(",
    "[x]",
    "[]",
    "<",
    ">",
    "<b>",
    "</b>",
    "<a href=\"x > y\">",
    "<!--",
    "-->",
    "<br>",
    "<http://x.io/a>",
    "<a@b.co>",
    "<?",
    "?>",
    "&",
    "&amp;",
    "&#42;",
    "&copy;",
    "&am",
    ";",
    "&#27;",
    "&#x9b;",
    "&#x202E;",
    "&#x200B;",
    "&#7;",
    "&#9;",
    "&#10;",
    "&#13;",
    "&#x2705;",
    "&#xFE0F;",
    "\\",
    "\\*",
    "\\`",
    "\\[",
    "\\|",
    "\u{65e5}\u{672c}",
    "\u{8a9e}",
    "\u{1f600}",
    "\u{26a0}",
    "\u{2714}",
    "\u{2705}",
    "\u{FE0F}",
    "\u{FE0E}",
    "\u{20E3}",
    "1\u{FE0F}\u{20E3}",
    "\u{301}",
    "\u{200D}",
    "\u{1f468}",
    "\u{1f1e6}",
    "\u{1f1fa}",
    "e",
    "!",
    "1",
    "#",
    "|",
    "https://example.com/a/b/c/d/e/f/g/h/i/j",
    "http://x.io",
    "\t",
    "1.",
    "-",
    "*a*",
    "**b**",
    "`c`",
    "[t](u)",
    "[t](https://a.example/&#27;]8;;e)",
    "_d_",
    "~~s~~",
    "a*b",
    "a_b",
    "2 * 3",
];

const PREFIX: &[&str] = &[
    "", "", "", "", "", "# ", "## ", "###### ", "####### ", "> ", ">", "> > ", "- ", "* ", "+ ",
    "1. ", "2. ", "10. ", "1) ", "-\t", "  ", "   ", "    ", "      ", "\t", "> - ", "- > ",
    "  - ", "    - ", "[x]: ", "- [ ] ", "1. - ", "   1. ",
];

/// Whole lines that open, close or reinterpret blocks.
const SPECIAL: &[&str] = &[
    "",
    "",
    "   ",
    "---",
    "***",
    "___",
    "- - -",
    "===",
    "=",
    "--",
    "-",
    "* * *",
    "```",
    "```demo",
    "```rust",
    "````",
    "~~~",
    "~~~demo",
    "``` x",
    "```&#27;[31m",
    "```demo &#x202E;",
    "  ```",
    "> ```",
    "   ```demo",
    "| a | b |",
    "|---|---|",
    "| :-- | --: |",
    "a | b",
    "--- | ---",
    "|---|",
    "| x | y | z |",
    "| `a|b` | c |",
    "<div>",
    "</div>",
    "<!--",
    "-->",
    "<pre>",
    "</pre>",
    "<details>",
    "[x]: https://y.io",
    "[y]: /u 'title",
    "'t'",
    "- [x] done",
    "[^1]: note",
    ">",
    "- ",
    "1.",
    "#",
    "> ---",
    "  ---",
    "    code line",
    "\tcode",
    "- ```",
    "* * * *",
];

const WORDS: &[&str] = &[
    "alpha", "beta", "gamma", "delta", "eps", "zeta", "theta", "iota", "kappa", "lambda",
];

fn piece() -> impl Strategy<Value = String> {
    prop_oneof![
        12 => select(INLINE).prop_map(str::to_owned),
        1 => (1usize..40).prop_map(|n| "w".repeat(n)),
    ]
}

/// Pieces joined by single spaces mostly, sometimes by nothing, two spaces
/// or a tab.
fn joined(
    pieces: impl Strategy<Value = String>,
    count: std::ops::Range<usize>,
) -> impl Strategy<Value = String> {
    vec(
        (
            select(&["", " ", " ", " ", " ", " ", "  ", "\t"][..]),
            pieces,
        ),
        count,
    )
    .prop_map(|parts| {
        let mut line = String::new();
        for (index, (gap, piece)) in parts.into_iter().enumerate() {
            if index > 0 {
                line.push_str(gap);
            }
            line.push_str(&piece);
        }
        line
    })
}

/// Prose for block templates: mostly plain words, some inline pieces.
fn text(count: std::ops::Range<usize>) -> impl Strategy<Value = String> {
    let word = prop_oneof![
        5 => select(WORDS).prop_map(str::to_owned),
        1 => (1usize..30).prop_map(|n| "w".repeat(n)),
        4 => select(INLINE).prop_map(str::to_owned),
    ];
    joined(word, count)
}

fn line_end() -> impl Strategy<Value = &'static str> {
    select(&["", "", "", "", "", "", "", "", "", "", "", "  ", "\\", " "][..])
}

fn free_line() -> impl Strategy<Value = String> {
    let built = (
        select(PREFIX),
        option::weighted(0.15, select(PREFIX)),
        joined(piece(), 1..10),
        line_end(),
    )
        .prop_map(|(prefix, second, body, end)| {
            format!("{prefix}{}{body}{end}", second.unwrap_or(""))
        });
    prop_oneof![3 => select(SPECIAL).prop_map(str::to_owned), 7 => built]
}

/// Lines joined by line feeds (one in twenty a CRLF), the last one ending
/// the reply with or without a line feed.
fn join_lines(lines: Vec<String>, crlf: &[bool], trailing: bool) -> String {
    let count = lines.len();
    let mut doc = String::new();
    for (index, line) in lines.into_iter().enumerate() {
        doc.push_str(&line);
        if index + 1 < count || trailing {
            doc.push_str(if crlf[index % crlf.len()] {
                "\r\n"
            } else {
                "\n"
            });
        }
    }
    doc
}

fn free_doc() -> impl Strategy<Value = String> {
    (
        vec(free_line(), 1..8),
        vec(prop::bool::weighted(0.05), 4),
        prop::bool::weighted(0.6),
    )
        .prop_map(|(lines, crlf, trailing)| join_lines(lines, &crlf, trailing))
}

fn paragraph() -> impl Strategy<Value = Vec<String>> {
    vec(
        (
            text(1..14),
            select(&["", "", "", "", "", "", "", "", "  ", "\\"][..]),
        ),
        1..=4,
    )
    .prop_map(|lines| lines.into_iter().map(|(line, end)| line + end).collect())
}

fn fence() -> impl Strategy<Value = Vec<String>> {
    (
        select(&["```", "````", "~~~", "```demo", "~~~demo", "```rust"][..]),
        vec(option::weighted(0.85, text(1..6)), 0..5),
        0usize..5,
    )
        .prop_map(|(fence, lines, close)| {
            let mut block = vec![fence.to_owned()];
            block.extend(lines.into_iter().map(Option::unwrap_or_default));
            let closer = fence.trim_end_matches(|c: char| c.is_ascii_alphabetic());
            match close {
                0 => {}
                1 => block.push("```".to_owned()),
                2 => block.push("``````".to_owned()),
                3 => block.push("~~~~".to_owned()),
                _ => block.push(closer.to_owned()),
            }
            block
        })
}

fn table_row(cells: &[String], lead: bool, close: bool) -> String {
    let mut row = String::new();
    if lead {
        row.push_str("| ");
    }
    row.push_str(&cells.join(" | "));
    if close {
        row.push_str(" |");
    }
    row
}

fn table() -> impl Strategy<Value = Vec<String>> {
    (1usize..=4)
        .prop_flat_map(|columns| {
            (
                vec(text(1..3), columns),
                prop::bool::weighted(0.7),
                any::<bool>(),
                vec(select(&["---|", ":--|", "--:|", ":-:|"][..]), columns),
                vec(
                    (
                        vec(text(1..3), 1..=columns + 1),
                        prop::bool::weighted(0.7),
                        any::<bool>(),
                    ),
                    0..4,
                ),
                option::weighted(0.3, text(1..3)),
            )
        })
        .prop_map(|(head, lead, close, aligns, body, after)| {
            let mut block = vec![table_row(&head, lead, close || !lead)];
            block.push(format!("|{}", aligns.concat()));
            for (cells, lead, close) in body {
                block.push(table_row(&cells, lead, close));
            }
            block.extend(after);
            block
        })
}

fn single_line() -> impl Strategy<Value = Vec<String>> {
    select(
        &[
            "---",
            "***",
            "___",
            "- - -",
            "===",
            "# Heading",
            "## Two",
            "###### six",
        ][..],
    )
    .prop_map(|line| vec![line.to_owned()])
}

fn indented_code() -> impl Strategy<Value = Vec<String>> {
    vec((text(1..4), prop::bool::weighted(0.3)), 1..=3).prop_map(|lines| {
        let mut block = Vec::new();
        for (line, blank) in lines {
            block.push(format!("    {line}"));
            if blank {
                block.push(String::new());
            }
        }
        block
    })
}

fn html() -> impl Strategy<Value = Vec<String>> {
    (
        select(&["<div>", "<!-- c", "<pre>", "<details>"][..]),
        text(1..4),
        select(&["</div>", "-->", "</pre>", "", "x"][..]),
    )
        .prop_map(|(open, body, close)| vec![open.to_owned(), body, close.to_owned()])
}

fn definition() -> impl Strategy<Value = Vec<String>> {
    (
        select(&["[x]: https://y.io", "[y]: /u 'ti", "[z]:", "[^1]: note"][..]),
        select(&["'tle'", "/dest", "text", ""][..]),
    )
        .prop_map(|(def, next)| vec![def.to_owned(), next.to_owned()])
}

/// One block's lines, containers nested up to three deep.
fn block() -> impl Strategy<Value = Vec<String>> {
    let leaf = prop_oneof![
        3 => paragraph(),
        1 => fence(),
        1 => table(),
        1 => single_line(),
        1 => indented_code(),
        1 => html(),
        1 => definition(),
    ];
    leaf.prop_recursive(3, 24, 3, |inner| {
        let list = (
            any::<bool>(),
            select(&[1u64, 1, 8, 9, 98, 0][..]),
            vec(
                (
                    vec((inner.clone(), any::<bool>()), 1..=2),
                    select(&["- ", "- ", "* ", "+ "][..]),
                    prop::bool::weighted(0.9),
                    vec(prop::bool::weighted(0.1), 4),
                    prop::bool::weighted(0.3),
                ),
                1..=4,
            ),
        )
            .prop_map(|(ordered, start, items)| {
                let mut lines = Vec::new();
                for (index, (blocks, bullet, dot, lazy, blank_after)) in
                    items.into_iter().enumerate()
                {
                    let marker = if ordered {
                        format!("{}{} ", start + index as u64, if dot { "." } else { ")" })
                    } else {
                        bullet.to_owned()
                    };
                    let indent = " ".repeat(marker.len());
                    let mut inner_lines = Vec::new();
                    for (block, blank_before) in blocks {
                        if !inner_lines.is_empty() && blank_before {
                            inner_lines.push(String::new());
                        }
                        inner_lines.extend(block);
                    }
                    for (at, line) in inner_lines.into_iter().enumerate() {
                        if at == 0 {
                            lines.push(format!("{marker}{line}"));
                        } else if line.is_empty() || lazy[at % lazy.len()] {
                            // Blank, or a lazy or under-indented line.
                            lines.push(line);
                        } else {
                            lines.push(format!("{indent}{line}"));
                        }
                    }
                    if blank_after {
                        lines.push(String::new());
                    }
                }
                lines
            });
        let quote =
            (vec(inner, 1..=2), vec(prop::bool::weighted(0.08), 4)).prop_map(|(blocks, lazy)| {
                let mut inner_lines: Vec<String> = Vec::new();
                for block in blocks {
                    if !inner_lines.is_empty() {
                        inner_lines.push(String::new());
                    }
                    inner_lines.extend(block);
                }
                inner_lines
                    .into_iter()
                    .enumerate()
                    .map(|(at, line)| {
                        if lazy[at % lazy.len()] {
                            line
                        } else if line.is_empty() {
                            ">".to_owned()
                        } else {
                            format!("> {line}")
                        }
                    })
                    .collect()
            });
        prop_oneof![list, quote]
    })
}

fn block_doc() -> impl Strategy<Value = String> {
    (
        vec((block(), prop::bool::weighted(0.7)), 1..=4),
        prop::bool::weighted(0.6),
    )
        .prop_map(|(blocks, trailing)| {
            let mut lines: Vec<String> = Vec::new();
            for (block, blank_before) in blocks {
                if !lines.is_empty() && blank_before {
                    lines.push(String::new());
                }
                lines.extend(block);
            }
            join_lines(lines, &[false], trailing)
        })
}

/// A reply, how it arrives, and what it is shown on.
#[derive(Clone, Debug)]
pub struct Case {
    pub chunks: Vec<String>,
    pub width: usize,
    pub caps: RenderCaps,
    /// The push before which the highlighter becomes ready, if it starts
    /// out loading (it is always ready by the final frame).
    pub ready_at: Option<usize>,
}

/// Replies up to this long are cut at every char boundary one time in
/// four (longer ones fall back to random cuts). Every frame re-renders the
/// whole reply, so the cost is quadratic, and the debug-build suite has to
/// stay fast.
const EVERY_CHAR_UP_TO: usize = 200;

/// Characters whose arrival in a later chunk changes what came before
/// them: a selector or keycap mark re-clusters the grapheme before it, a
/// delimiter or bracket closes or opens a span, `|` makes a header, a line
/// feed completes a line.
fn pivotal(c: char) -> bool {
    matches!(
        c,
        '\u{FE0F}'
            | '\u{FE0E}'
            | '\u{20E3}'
            | '\u{200D}'
            | '|'
            | '\\'
            | '\n'
            | '*'
            | '_'
            | '`'
            | '~'
            | '['
            | ']'
            | '('
            | '!'
            | '<'
            | '>'
            | '&'
            | ';'
    )
}

#[derive(Clone, Copy, Debug)]
enum Chunking {
    /// At every char boundary (short replies only).
    EveryChar,
    /// Just before and just after every pivotal character.
    Pivotal,
    /// At random char boundaries.
    Random,
}

/// `doc` cut as `how` says (`cuts` are the random boundaries).
fn cut(doc: &str, how: Chunking, cuts: &[Index]) -> Vec<String> {
    let bounds: Vec<usize> = doc.char_indices().map(|(at, _)| at).skip(1).collect();
    let mut points: Vec<usize> = match how {
        Chunking::EveryChar if doc.len() <= EVERY_CHAR_UP_TO => bounds,
        Chunking::Pivotal => doc
            .char_indices()
            .filter(|(_, c)| pivotal(*c))
            .flat_map(|(at, c)| [at, at + c.len_utf8()])
            .filter(|at| *at > 0 && *at < doc.len())
            .collect(),
        _ if bounds.is_empty() => Vec::new(),
        _ => cuts
            .iter()
            .map(|cut| bounds[cut.index(bounds.len())])
            .collect(),
    };
    points.sort_unstable();
    points.dedup();
    let mut chunks = Vec::new();
    let mut start = 0;
    for point in points {
        chunks.push(doc[start..point].to_owned());
        start = point;
    }
    chunks.push(doc[start..].to_owned());
    chunks
}

pub fn case() -> impl Strategy<Value = Case> {
    (
        prop_oneof![free_doc(), block_doc()],
        prop_oneof![
            Just(Chunking::EveryChar),
            Just(Chunking::Pivotal),
            Just(Chunking::Random),
            Just(Chunking::Random),
        ],
        vec(any::<Index>(), 0..24),
        1usize..=80,
        prop::bool::weighted(0.9),
        prop::bool::weighted(0.3),
        option::weighted(0.15, any::<Index>()),
    )
        .prop_map(|(doc, how, cuts, width, unicode, hyperlinks, ready)| {
            let chunks = cut(&doc, how, &cuts);
            let ready_at = ready.map(|at| at.index(chunks.len() + 1));
            Case {
                chunks,
                width,
                caps: RenderCaps {
                    unicode,
                    hyperlinks,
                    color: true,
                },
                ready_at,
            }
        })
}
