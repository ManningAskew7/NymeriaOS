//! The shared conformance corpus at the repository root (`conformance/cli/`,
//! whose README is the contract), as the tests of every crate read it.

use std::path::{Path, PathBuf};

use serde_json::Value;

/// The address the exporter's recording client was given: what a message that
/// names the backend names in `expected.json`.
pub const BASE_URL: &str = "http://conformance.invalid";

/// `conformance/cli/<path>`: a directory or a file of the corpus. An
/// absolute path stays as it is.
#[must_use]
pub fn path(path: impl AsRef<Path>) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli")
        .join(path)
}

/// The text of a corpus file, by its [`path`].
///
/// # Panics
///
/// Panics, naming the file, when it cannot be read.
#[must_use]
pub fn text(file: impl AsRef<Path>) -> String {
    let file = path(file);
    std::fs::read_to_string(&file).unwrap_or_else(|error| panic!("{}: {error}", file.display()))
}

/// The value of a corpus JSON file, by its [`path`].
///
/// # Panics
///
/// Panics, naming the file, when it cannot be read or is not JSON.
#[must_use]
pub fn json(file: impl AsRef<Path>) -> Value {
    let file = path(file);
    serde_json::from_str(&text(&file)).unwrap_or_else(|error| panic!("{}: {error}", file.display()))
}

/// The entries of a corpus directory, sorted by path.
///
/// # Panics
///
/// Panics, naming the directory, when it cannot be listed.
#[must_use]
pub fn entries(directory: impl AsRef<Path>) -> Vec<PathBuf> {
    let directory = path(directory);
    let mut entries: Vec<PathBuf> = std::fs::read_dir(&directory)
        .unwrap_or_else(|error| panic!("{}: {error}", directory.display()))
        .map(|entry| entry.expect("a directory entry").path())
        .collect();
    entries.sort();
    entries
}

/// The JSON files of a corpus directory with the name each has without its
/// extension, sorted.
///
/// # Panics
///
/// Panics when one of them cannot be read or is not JSON.
#[must_use]
pub fn json_files(directory: impl AsRef<Path>) -> Vec<(String, Value)> {
    entries(directory)
        .into_iter()
        .filter(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .map(|path| {
            let stem = path.file_stem().expect("a name").to_string_lossy();
            (stem.into_owned(), json(&path))
        })
        .collect()
}

/// The scenario directory of a stream fixture (`streams/<id>/`).
#[must_use]
pub fn stream(id: &str) -> PathBuf {
    path("streams").join(id)
}

/// One line of a recorded stream.
pub struct Line {
    pub delay_ms: u64,
    /// The payload bytes exactly as the server sent them.
    pub payload: String,
}

/// The lines of a recorded stream (`stream.jsonl`, `feed.jsonl`,
/// `attach.jsonl`): `{"delay_ms":N,"data":<payload>}` with `data` last, so
/// the payload is the text after `"data":` up to the final brace.
///
/// # Panics
///
/// Panics when the file cannot be read or a line is not of that form.
#[must_use]
pub fn lines(file: impl AsRef<Path>) -> Vec<Line> {
    text(file)
        .split('\n')
        .filter(|line| !line.is_empty())
        .map(line)
        .collect()
}

fn line(text: &str) -> Line {
    let wrapper: Value =
        serde_json::from_str(text).unwrap_or_else(|error| panic!("bad line {text}: {error}"));
    let start = text.find("\"data\":").expect("a data key") + "\"data\":".len();
    let payload = text[start..].strip_suffix('}').expect("a closing brace");
    assert_eq!(
        serde_json::from_str::<Value>(payload).ok().as_ref(),
        wrapper.get("data"),
        "data is not the last key: {text}"
    );
    Line {
        delay_ms: wrapper.get("delay_ms").and_then(Value::as_u64).unwrap_or(0),
        payload: payload.to_owned(),
    }
}

/// A recorded turn: a scenario of `streams/`.
pub struct Fixture {
    pub id: String,
    pub dir: PathBuf,
    pub meta: Value,
    pub lines: Vec<Line>,
    pub expected: Value,
    /// The thread's history once the turn was stored, where it was recorded.
    pub history: Option<Value>,
}

impl Fixture {
    /// A text of the chat request the turn answered (`thread_id`,
    /// `message`).
    ///
    /// # Panics
    ///
    /// Panics when the request has none by that name.
    #[must_use]
    pub fn request(&self, key: &str) -> &str {
        self.meta["request"]["body"][key]
            .as_str()
            .unwrap_or_else(|| panic!("{}: request body has no {key}", self.id))
    }
}

/// Every recorded turn, sorted by directory name. A new scenario is picked
/// up without touching a test.
///
/// # Panics
///
/// Panics when one is not laid out as the README says.
#[must_use]
pub fn streams() -> Vec<Fixture> {
    entries("streams")
        .into_iter()
        .filter(|dir| dir.join("meta.json").is_file())
        .map(|dir| {
            let meta = json(dir.join("meta.json"));
            let history = dir.join("history.json");
            Fixture {
                id: meta["id"].as_str().expect("an id").to_owned(),
                lines: lines(dir.join("stream.jsonl")),
                expected: json(dir.join("expected.json")),
                history: history.is_file().then(|| json(&history)),
                meta,
                dir,
            }
        })
        .collect()
}
