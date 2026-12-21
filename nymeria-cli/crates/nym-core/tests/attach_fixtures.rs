//! The shared attachment fixtures (`conformance/cli/attachments/`), read
//! the way their README specifies: the type lists, extension table and caps
//! are the Python client's (its test holds the files to
//! `attachment_helpers.py`), every file of a given name and size is sent or
//! refused as Python's `build_attachment` decides, and every typed message
//! gives Python's message, files and errors (A1 to A5), except where a
//! vector's `rust` override names a planned difference (D120, D123, D129,
//! D130).
//!
//! The parse vectors run the way the session will: [`attach::parse`] with
//! the vector's files as what exists, an unclosed quote first, then each
//! file's problem (missing, a directory, refused by [`attach::check`]) in
//! token order, named as typed; and the notice said once it is sent.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use nym_core::attach::{self, Kind, OnDisk};
use serde_json::{Value, json};

const CWD: &str = "/cwd";
const HOME: &str = "/home/me";

fn read(name: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/attachments")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn strings(value: &Value) -> Vec<&str> {
    value
        .as_array()
        .expect("a list")
        .iter()
        .map(|item| item.as_str().expect("a string"))
        .collect()
}

fn sorted(mut list: Vec<&str>) -> Vec<&str> {
    list.sort_unstable();
    list
}

#[test]
fn the_type_lists_extension_table_and_caps_are_the_shared_ones() {
    let types = read("types.json");
    assert_eq!(
        sorted(attach::IMAGE_TYPES.to_vec()),
        strings(&types["image_types"])
    );
    assert_eq!(
        sorted(attach::DOCUMENT_TYPES.to_vec()),
        strings(&types["document_types"])
    );
    let table: BTreeMap<&str, &str> = attach::EXTENSION_TYPES.into_iter().collect();
    let shared: BTreeMap<&str, &str> = types["extension_types"]
        .as_object()
        .expect("an object")
        .iter()
        .map(|(extension, mime)| (extension.as_str(), mime.as_str().expect("a type")))
        .collect();
    assert_eq!(table, shared);
    assert_eq!(
        table.len(),
        attach::EXTENSION_TYPES.len(),
        "no extension twice"
    );
    assert_eq!(
        sorted(attach::GENERIC_TYPES.to_vec()),
        strings(&types["generic_types"])
    );
    assert_eq!(types["max_image_bytes"], attach::MAX_IMAGE_BYTES);
    assert_eq!(types["max_document_bytes"], attach::MAX_DOCUMENT_BYTES);
    assert_eq!(types["supported"], attach::SUPPORTED);
    assert_eq!(Kind::Image.max_bytes(), attach::MAX_IMAGE_BYTES);
    assert_eq!(Kind::Document.max_bytes(), attach::MAX_DOCUMENT_BYTES);
}

#[test]
fn each_file_is_sent_or_refused_as_python_decides() {
    let types = read("types.json");
    let vectors = types["check_vectors"].as_array().expect("vectors");
    assert!(vectors.len() >= 20);
    for vector in vectors {
        let name = vector["file_name"].as_str().expect("a name");
        let size = vector["size"].as_u64().expect("a size");
        let found = match attach::check(vector["declared"].as_str(), name, size) {
            Ok(accepted) => {
                json!({"file_type": accepted.kind.wire(), "mime_type": accepted.mime_type})
            }
            Err(error) => json!({"error": error}),
        };
        assert_eq!(found, vector["expected"], "{vector}");
    }
}

#[test]
fn an_unreadable_file_is_refused_with_the_reason() {
    for vector in read("types.json")["unreadable_vectors"]
        .as_array()
        .expect("vectors")
    {
        let path = Path::new(CWD).join(vector["file_name"].as_str().expect("a name"));
        let reason = vector["reason"].as_str().expect("a reason");
        assert_eq!(
            attach::unreadable(&path.display().to_string(), reason),
            vector["expected"]
                .as_str()
                .expect("a text")
                .replace("{cwd}", CWD)
        );
    }
}

/// The value the Rust client is held to: the `rust` override for `key`
/// when there is one, else the shared value (`kept` is Rust's alone and
/// empty unless overridden).
fn held<'a>(expected: &'a Value, key: &str) -> &'a Value {
    static EMPTY: Value = Value::Array(Vec::new());
    expected
        .get("rust")
        .and_then(|rust| rust.get(key))
        .or_else(|| expected.get(key))
        .unwrap_or(&EMPTY)
}

/// Where a vector's file lies: `~/x` under the home directory, anything
/// else under the working directory.
fn on_disk(name: &str) -> PathBuf {
    match name.strip_prefix("~/") {
        Some(rest) => Path::new(HOME).join(rest),
        None => Path::new(CWD).join(name),
    }
}

#[test]
fn each_message_gives_pythons_message_files_and_errors_unless_a_deviation_says_otherwise() {
    let vectors = read("parse.json")["vectors"]
        .as_array()
        .expect("vectors")
        .clone();
    assert!(vectors.len() >= 20);
    for vector in &vectors {
        let id = vector["id"].as_str().expect("an id");
        let disk: BTreeMap<PathBuf, &Value> = vector["files"]
            .as_object()
            .expect("files")
            .iter()
            .map(|(name, entry)| (on_disk(name), entry))
            .collect();
        let parsed = attach::parse(
            vector["text"].as_str().expect("a text"),
            Path::new(CWD),
            Some(Path::new(HOME)),
            |path| match disk.get(path) {
                None => OnDisk::Nothing,
                Some(Value::String(kind)) if kind == "dir" => OnDisk::Other,
                Some(_) => OnDisk::File,
            },
        );

        let mut attachments = Vec::new();
        let mut errors: Vec<String> = parsed
            .unclosed
            .iter()
            .map(|token| attach::unclosed(token))
            .collect();
        for (path, typed) in parsed.files.iter().zip(&parsed.typed) {
            let name = path
                .file_name()
                .map_or_else(String::new, |name| name.to_string_lossy().into_owned());
            match disk.get(path).copied() {
                None => errors.push(attach::not_found(typed)),
                Some(Value::String(kind)) if kind == "dir" => {
                    errors.push(attach::not_a_file(typed));
                }
                Some(size) => {
                    let size = size.as_u64().expect("a size");
                    match attach::check(None, &name, size) {
                        Ok(accepted) => attachments.push(json!({
                            "file_name": name,
                            "file_type": accepted.kind.wire(),
                            "mime_type": accepted.mime_type,
                            "size": size,
                        })),
                        Err(error) => errors.push(error),
                    }
                }
            }
        }

        let expected = &vector["expected"];
        assert_eq!(
            parsed.message,
            held(expected, "message").as_str().expect("text"),
            "{id}"
        );
        assert_eq!(
            Value::from(attachments),
            *held(expected, "attachments"),
            "{id}"
        );
        let want: Vec<String> = strings(held(expected, "errors"))
            .into_iter()
            .map(|error| error.replace("{cwd}", CWD).replace("{home}", HOME))
            .collect();
        assert_eq!(errors, want, "{id}");
        assert_eq!(parsed.kept, strings(held(expected, "kept")), "{id}");
        // The notice is the Rust client's alone: none unless given.
        assert_eq!(
            parsed.notice().as_deref(),
            held(expected, "notice").as_str(),
            "{id}"
        );
    }
}
