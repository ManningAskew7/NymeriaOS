//! Measures what streaming costs per frame: a long reply (the test fixtures
//! repeated) pushed in small chunks, with `commit` and `tail` after each, as
//! the terminal engine would call them. Also times the syntax set load. Runs
//! once highlighted and once plain, which separates the highlighter's share
//! (its regexes compile lazily, on the first line of each language) from
//! the markdown work.
//!
//! `cargo run --release -p nym-render --example stream_cost`
#![allow(clippy::print_stdout)]

use std::time::{Duration, Instant};

use nym_render::{
    Highlighter, MarkdownStream, PlainCode, RenderCaps, RenderCtx, SyntectHighlighter, Theme,
    highlight,
};

const FIXTURES: &[&str] = &[
    include_str!("../tests/fixtures/paragraphs.md"),
    include_str!("../tests/fixtures/lists.md"),
    include_str!("../tests/fixtures/code_in_list.md"),
    include_str!("../tests/fixtures/table.md"),
    include_str!("../tests/fixtures/late_bold.md"),
    include_str!("../tests/fixtures/fences.md"),
    include_str!("../tests/fixtures/cjk_emoji.md"),
    include_str!("../tests/fixtures/long_url.md"),
    include_str!("../tests/fixtures/mixed.md"),
];

fn main() {
    let load = Instant::now();
    highlight::load_syntaxes();
    println!("syntax set load: {:?}", load.elapsed());

    let theme = Theme::default();
    let backends: [(&str, &dyn Highlighter); 2] =
        [("highlighted", &SyntectHighlighter), ("plain", &PlainCode)];
    for ((label, repeat), (backend, highlighter)) in [("small reply", 1), ("long reply", 12)]
        .into_iter()
        .flat_map(|reply| backends.map(|backend| (reply, backend)))
    {
        let ctx = RenderCtx {
            width: 100,
            theme: &theme,
            caps: RenderCaps::default(),
            highlighter,
        };
        let mut reply = String::new();
        for _ in 0..repeat {
            for fixture in FIXTURES {
                reply.push_str(fixture);
                reply.push('\n');
            }
        }
        let chunks: Vec<&str> = reply
            .char_indices()
            .step_by(12)
            .map(|(at, _)| at)
            .chain([reply.len()])
            .collect::<Vec<_>>()
            .windows(2)
            .map(|pair| &reply[pair[0]..pair[1]])
            .collect();
        let mut stream = MarkdownStream::new();
        let mut worst = Duration::ZERO;
        let mut rows = 0;
        let start = Instant::now();
        for chunk in &chunks {
            let frame = Instant::now();
            stream.push(chunk);
            rows += stream.frame(&ctx).0.len();
            worst = worst.max(frame.elapsed());
        }
        stream.flush();
        rows += stream.frame(&ctx).0.len();
        let total = start.elapsed();
        println!(
            "{label}, {backend}: {} bytes, {} chunks, {rows} rows, total {total:?}, mean frame {:?}, worst frame {worst:?}",
            reply.len(),
            chunks.len(),
            total / chunks.len() as u32,
        );
    }
}
