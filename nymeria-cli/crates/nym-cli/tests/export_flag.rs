//! `nym --export <thread>` with the real binary and no terminal, against the
//! mock backend (LF18, LF19): the file it writes, the line that says where,
//! what it refuses to write over, and its exit statuses.

mod support;

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use nym_testkit::backend::{MockBackend, Reply};
use serde_json::{Value, json};
use support::{NYM, TOKEN, fresh_home};

struct Run {
    status: i32,
    stdout: String,
    stderr: String,
}

/// Runs `nym <arguments>` in `directory`, with nothing of this machine's own
/// setup and no terminal on any end.
fn nym(directory: &Path, url: &str, arguments: &[&str]) -> Run {
    let output = Command::new(NYM)
        .args(arguments)
        .current_dir(directory)
        .env_clear()
        .env("HOME", directory)
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .env("NYM_NEARBY_PORT", "1")
        .env("NYMERIA_API_URL", url)
        .env("NYMERIA_CLI_API_KEY", TOKEN)
        .stdin(Stdio::null())
        .output()
        .expect("run nym");
    let text = |bytes| String::from_utf8(bytes).expect("UTF-8");
    Run {
        status: output.status.code().unwrap_or(-1),
        stdout: text(output.stdout),
        stderr: text(output.stderr),
    }
}

/// A backend with two threads, the first with a question and its answer.
fn backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, support::HEALTH));
    backend.respond("GET", "/me", Reply::json(200, support::ME));
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            json!({"threads": [
                {"thread_id": "1a2b3c4d5e6f", "title": "Trip notes", "updated_at": "2026-01-02T00:00:00+00:00"},
                {"thread_id": "9f8e7d6c5b4a", "title": "Shopping", "updated_at": "2026-01-01T00:00:00+00:00"},
            ]})
            .to_string(),
        ),
    );
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(
            200,
            json!({"messages": [
                {"role": "user", "content": "Where to?"},
                {"role": "assistant", "content": "Lisbon."},
            ]})
            .to_string(),
        ),
    );
    backend
}

/// The files in `directory` that are this test's to look at.
fn files(directory: &Path) -> Vec<PathBuf> {
    let mut found: Vec<PathBuf> = std::fs::read_dir(directory)
        .expect("listed")
        .map(|entry| entry.expect("an entry").path())
        .filter(|path| path.is_file())
        .collect();
    found.sort();
    found
}

#[test]
fn an_export_writes_the_thread_under_the_default_name_and_says_where() {
    let backend = backend();
    let home = fresh_home("export-default");
    // By an id prefix, as `-r` takes it.
    let run = nym(&home, &backend.base_url(), &["--export", "1a2b"]);
    assert_eq!((run.status, run.stderr.as_str()), (0, ""));
    let written = files(&home);
    assert_eq!(written.len(), 1, "{written:?}");
    let path = written[0].to_str().expect("a UTF-8 path");
    let name = written[0].file_name().and_then(|name| name.to_str());
    let name = name.expect("a name");
    assert!(
        name.starts_with("nymeria-export-1a2b3c4d-") && name.ends_with(".json"),
        "{name}"
    );
    assert_eq!(run.stdout.lines().count(), 1, "{}", run.stdout);
    assert!(
        run.stdout.starts_with("Exported 2 messages to ") && run.stdout.contains(name),
        "{} for {path}",
        run.stdout
    );
    let export: Value = serde_json::from_str(&std::fs::read_to_string(path).expect("read"))
        .expect("the JSON export");
    let text = export.to_string();
    assert!(
        text.contains("1a2b3c4d5e6f") && text.contains("Trip notes"),
        "{text}"
    );
    assert!(
        text.contains("Where to?") && text.contains("Lisbon."),
        "{text}"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        let mode = std::fs::metadata(path)
            .expect("metadata")
            .permissions()
            .mode();
        assert_eq!(
            mode & 0o777,
            0o600,
            "the owner's only, as /export writes it"
        );
    }
    // Reading is all it does to the thread.
    assert!(support::writes(&backend).is_empty());
}

#[test]
fn the_file_named_gives_the_format_and_a_format_named_wins() {
    let backend = backend();
    let home = fresh_home("export-named");
    let url = backend.base_url();
    // By its title, whatever the case.
    let run = nym(&home, &url, &["--export", "trip NOTES", "-o", "trip.md"]);
    assert_eq!((run.status, run.stderr.as_str()), (0, ""), "{}", run.stdout);
    let text = std::fs::read_to_string(home.join("trip.md")).expect("written");
    assert!(text.starts_with("# Trip notes"), "{text}");
    assert!(text.contains("Lisbon."), "{text}");
    assert!(
        run.stdout.contains("trip.md") && run.stdout.contains("(md, "),
        "{}",
        run.stdout
    );

    let run = nym(&home, &url, &["--export", "1a2b", "--output", "trip.jsonl"]);
    assert_eq!(run.status, 0, "{}", run.stderr);
    let lines = std::fs::read_to_string(home.join("trip.jsonl")).expect("written");
    assert!(lines.lines().count() > 1, "{lines}");
    for line in lines.lines() {
        serde_json::from_str::<Value>(line).expect("a JSON line");
    }

    let arguments = ["--export", "1a2b", "-o", "odd.md", "--format", "json"];
    let run = nym(&home, &url, &arguments);
    assert_eq!(run.status, 0, "{}", run.stderr);
    let text = std::fs::read_to_string(home.join("odd.md")).expect("written");
    serde_json::from_str::<Value>(&text).expect("JSON, as asked");
}

#[test]
fn a_file_that_is_there_is_kept_unless_forced() {
    let backend = backend();
    let home = fresh_home("export-kept");
    let url = backend.base_url();
    std::fs::write(home.join("trip.md"), "my own notes").expect("write");
    let run = nym(&home, &url, &["--export", "1a2b", "-o", "trip.md"]);
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert_eq!(run.stderr.lines().count(), 1, "{}", run.stderr);
    assert!(
        run.stderr.starts_with("Error: ") && run.stderr.contains("already exists; add --force"),
        "{}",
        run.stderr
    );
    let kept = std::fs::read_to_string(home.join("trip.md")).expect("still there");
    assert_eq!(kept, "my own notes");

    let run = nym(
        &home,
        &url,
        &["--export", "1a2b", "-o", "trip.md", "--force"],
    );
    assert_eq!((run.status, run.stderr.as_str()), (0, ""));
    let replaced = std::fs::read_to_string(home.join("trip.md")).expect("written");
    assert!(replaced.contains("Lisbon."), "{replaced}");
}

#[test]
fn a_failure_is_one_line_and_status_1_and_leaves_no_file() {
    let backend = backend();
    let home = fresh_home("export-fails");
    let url = backend.base_url();
    let fails = |url: &str, arguments: &[&str], needle: &str| {
        let run = nym(&home, url, arguments);
        assert_eq!((run.status, run.stdout.as_str()), (1, ""), "{arguments:?}");
        assert_eq!(run.stderr.lines().count(), 1, "{}", run.stderr);
        assert!(run.stderr.starts_with("Error: "), "{}", run.stderr);
        assert!(run.stderr.contains(needle), "{needle} in {}", run.stderr);
        assert!(!run.stderr.contains(TOKEN), "{}", run.stderr);
        assert!(files(&home).is_empty(), "{:?}", files(&home));
    };
    fails(
        &url,
        &["--export", "nonesuch"],
        "No thread matching 'nonesuch'.",
    );
    fails(
        &url,
        &["--export", "1a2b", "-o", "/dev/null/x.md"],
        "/dev/null/x.md",
    );
    fails("http://127.0.0.1:1", &["--export", "1a2b"], "Cannot reach");
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(500, r#"{"detail": "database is locked"}"#),
    );
    fails(&url, &["--export", "1a2b"], "database is locked");
    backend.respond("GET", "/threads", Reply::json(500, r#"{"detail": "boom"}"#));
    fails(&url, &["--export", "1a2b"], "Cannot export thread '1a2b'");
}

#[test]
fn combinations_that_make_no_sense_are_usage_errors_and_ask_nothing() {
    let backend = backend();
    let home = fresh_home("export-usage");
    for arguments in [
        &["--export", "1a2b", "-m", "hi"][..],
        &["--export", "1a2b", "list"],
        &["--export", "1a2b", "-c"],
        &["--export", "1a2b", "-r", "9f8e"],
        &["--export", "1a2b", "--format", "plain"],
        &["--export"],
        &["-o", "trip.md"],
        &["-m", "hi", "-o", "trip.md"],
        &["list", "-o", "trip.md"],
        &["-m", "hi", "--format", "md"],
    ] {
        let run = nym(&home, &backend.base_url(), arguments);
        assert_eq!(run.status, 2, "{arguments:?}: {}", run.stderr);
        assert!(run.stdout.is_empty(), "{arguments:?}: {}", run.stdout);
        assert!(!run.stderr.is_empty(), "{arguments:?}");
    }
    assert!(backend.requests().is_empty());
    assert!(files(&home).is_empty());
}
