//! Reading the shared corpus at the repo root (`conformance/cli/`), as its
//! README specifies. Each test crate uses part of it.

#![allow(dead_code)]

use std::path::{Path, PathBuf};

use serde_json::Value;

/// The base URL the exporter's fixture client uses.
pub const FIXTURE_BASE_URL: &str = "http://conformance.invalid";

pub struct Fixture {
    pub id: String,
    pub dir: PathBuf,
    pub meta: Value,
    pub lines: Vec<Line>,
    pub expected: Value,
    pub history: Option<Value>,
}

pub struct Line {
    pub delay_ms: u64,
    /// The payload bytes exactly as the server sent them.
    pub payload: String,
}

pub fn streams_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/streams")
}

/// A file the exporter generates beside a fixture's stream.
pub fn generated(fixture: &Fixture, name: &str) -> String {
    std::fs::read_to_string(fixture.dir.join(name)).unwrap_or_else(|error| {
        panic!(
            "{}/{name}: {error}; regenerate with python3 conformance/cli/tools/exporter.py --write {}",
            fixture.id, fixture.id
        )
    })
}

pub fn read_json(path: &Path) -> Value {
    let text =
        std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

/// `{"delay_ms":N,"data":<payload>}` with `data` last: the payload is the
/// text after `"data":` up to the final brace.
pub fn stream_line(text: &str) -> Line {
    let wrapper: Value =
        serde_json::from_str(text).unwrap_or_else(|error| panic!("bad line {text}: {error}"));
    let start = text.find("\"data\":").expect("a data key") + "\"data\":".len();
    let payload = text[start..text.len() - 1].to_owned();
    assert_eq!(
        serde_json::from_str::<Value>(&payload).ok().as_ref(),
        wrapper.get("data"),
        "data is not the last key: {text}"
    );
    Line {
        delay_ms: wrapper.get("delay_ms").and_then(Value::as_u64).unwrap_or(0),
        payload,
    }
}

pub fn fixtures() -> Vec<Fixture> {
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(streams_dir())
        .expect("the corpus at conformance/cli/streams")
        .map(|entry| entry.expect("a directory entry").path())
        .filter(|path| path.join("meta.json").is_file())
        .collect();
    dirs.sort();
    dirs.iter()
        .map(|dir| {
            let meta = read_json(&dir.join("meta.json"));
            let stream = std::fs::read_to_string(dir.join("stream.jsonl")).expect("stream.jsonl");
            let history = dir.join("history.json");
            Fixture {
                id: meta["id"].as_str().expect("an id").to_owned(),
                lines: stream
                    .split('\n')
                    .filter(|line| !line.is_empty())
                    .map(stream_line)
                    .collect(),
                expected: read_json(&dir.join("expected.json")),
                history: history.is_file().then(|| read_json(&history)),
                dir: dir.clone(),
                meta,
            }
        })
        .collect()
}

pub fn request_text(fixture: &Fixture, key: &str) -> String {
    fixture.meta["request"]["body"][key]
        .as_str()
        .unwrap_or_else(|| panic!("{}: request body has no {key}", fixture.id))
        .to_owned()
}
