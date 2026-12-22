//! `nym --export <thread>` with the real binary and no terminal, against the
//! mock backend (LF18, LF19): the file it writes, the line that says where,
//! what it refuses to write over, standard output (`-o -`), and its exit
//! statuses.

mod support;

use std::io::Read as _;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use nym_testkit::backend::{Gate, MockBackend, Reply};
use serde_json::{Value, json};
use support::{NYM, TOKEN, fresh_home};

struct Run {
    status: i32,
    stdout: String,
    stderr: String,
}

/// Starts `nym <arguments>` in `directory`, with nothing of this machine's
/// own setup and no terminal on any end.
fn start(directory: &Path, url: &str, arguments: &[&str]) -> Child {
    Command::new(NYM)
        .args(arguments)
        .current_dir(directory)
        .env_clear()
        .env("HOME", directory)
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .env("NYM_NEARBY_PORT", "1")
        .env("NYMERIA_API_URL", url)
        .env("NYMERIA_CLI_API_KEY", TOKEN)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("start nym")
}

fn finish(child: Child) -> Run {
    let output = child.wait_with_output().expect("nym exits");
    let text = |bytes| String::from_utf8(bytes).expect("UTF-8");
    Run {
        // A status without a code is a death by signal: never expected.
        status: output.status.code().unwrap_or(-1),
        stdout: text(output.stdout),
        stderr: text(output.stderr),
    }
}

fn nym(directory: &Path, url: &str, arguments: &[&str]) -> Run {
    finish(start(directory, url, arguments))
}

#[cfg(unix)]
fn terminate(child: &Child) {
    let sent = Command::new("kill")
        .args(["-TERM", &child.id().to_string()])
        .status();
    assert!(sent.expect("run kill").success());
}

/// Waits until the backend was asked for the history.
#[cfg(unix)]
fn wait_for_the_history_request(backend: &MockBackend) {
    let deadline = Instant::now() + support::WAIT;
    while !backend
        .requests()
        .iter()
        .any(|request| request.path.ends_with("/history"))
    {
        assert!(Instant::now() < deadline, "the history was never asked for");
        std::thread::sleep(Duration::from_millis(5));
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
    // The path is a line of its own, whole: it can be taken as it is.
    let said: Vec<&str> = run.stdout.lines().collect();
    assert_eq!(said.len(), 2, "{}", run.stdout);
    let size = std::fs::metadata(path).expect("metadata").len();
    assert_eq!(
        said[0],
        format!("Exported 2 messages (JSON, {size} bytes) to")
    );
    assert!(
        said[1].starts_with('/') && said[1].ends_with(name),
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
        run.stdout.ends_with("/trip.md\n") && run.stdout.contains(" (Markdown, "),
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
        "No thread matching \"nonesuch\". `nym list` shows them.",
    );
    fails(
        &url,
        &["--export", "1a2b", "-o", "/dev/null/x.md"],
        "/dev/null/x.md",
    );
    fails(
        "http://127.0.0.1:1",
        &["--export", "1a2b"],
        "Nothing answers at http://127.0.0.1:1 ",
    );
    // An ambiguous name lists the titles it fits, whatever is in them.
    let titled = json!({"threads": [
        {"thread_id": "1a2b3c4d5e6f", "title": "Trip \u{1b}]0;owned\u{7}\u{1b}[2J one"},
        {"thread_id": "9f8e7d6c5b4a", "title": "Trip\nError: two"},
    ]});
    backend.respond("GET", "/threads", Reply::json(200, titled.to_string()));
    fails(
        &url,
        &["--export", "trip"],
        "2 threads match \"trip\": 1a2b3c4d5e6f Trip one, 9f8e7d6c5b4a Trip Error: two. Use more \
         of the title or the id.\n",
    );
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(500, r#"{"detail": "database is locked"}"#),
    );
    fails(&url, &["--export", "1a2b"], "database is locked");
    backend.respond("GET", "/threads", Reply::json(500, r#"{"detail": "boom"}"#));
    fails(
        &url,
        &["--export", "1a2b"],
        "Could not list the threads: HTTP 500: boom.",
    );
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

#[test]
fn a_dash_writes_the_export_to_standard_output_and_the_answer_beside_it() {
    let backend = backend();
    let home = fresh_home("export-dash");
    let url = backend.base_url();
    let run = nym(&home, &url, &["--export", "1a2b", "-o", "-"]);
    assert_eq!(run.status, 0, "{}", run.stderr);
    let export: Value = serde_json::from_str(&run.stdout).expect("the JSON export, alone");
    assert_eq!(export["title"], "Trip notes");
    assert_eq!(export["message_count"], 2);
    assert!(run.stdout.ends_with("}\n"), "{:?}", run.stdout);
    assert!(
        run.stderr.starts_with("Exported 2 messages (JSON, ")
            && run.stderr.ends_with(" bytes) to standard output.\n"),
        "{}",
        run.stderr
    );
    assert_eq!(run.stderr.lines().count(), 1, "{}", run.stderr);

    // The bytes of a file: a pipe gets what the thread holds, unchanged.
    let raw = "\u{1b}[2J| a\ttab \u{202e}|";
    let history = json!({"messages": [{"role": "user", "content": raw}]});
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(200, history.to_string()),
    );
    let arguments = ["--export", "1a2b", "-o", "-", "--format", "md"];
    let run = nym(&home, &url, &arguments);
    assert!(run.stdout.starts_with("# Trip notes"), "{}", run.stdout);
    assert!(run.stdout.contains(raw), "{:?}", run.stdout);
    assert!(files(&home).is_empty(), "{:?}", files(&home));
    // A file of that name can still be asked for.
    let run = nym(&home, &url, &["--export", "1a2b", "-o", "./-"]);
    assert_eq!(run.status, 0, "{}", run.stderr);
    assert_eq!(files(&home), [home.join("-")]);
}

/// A terminal is not a file: what was written into a thread does not act on
/// the one it is shown in.
#[cfg(unix)]
#[test]
fn an_export_to_a_terminal_is_cleaned() {
    let backend = backend();
    let history = json!({"messages": [
        {"role": "user", "content": "\u{1b}]0;owned\u{7}before\u{1b}[2Jafter"},
    ]});
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(200, history.to_string()),
    );
    let test = "export-terminal";
    fresh_home(test);
    let session =
        support::start_connected(test, &backend, "--export 1a2b -o - --format md", 100, 30);
    session.wait_for_text("exit=0", support::WAIT);
    support::assert_restored(&session);
    let emu = session.emu();
    assert_eq!(emu.count("beforeafter"), 1, "{:#?}", emu.all_text());
    assert_eq!(emu.count("Exported 1 message (Markdown, "), 1);
}

#[test]
fn a_tilde_in_the_file_is_the_home_directory() {
    let backend = backend();
    let home = fresh_home("export-tilde");
    let elsewhere = home.join("work");
    std::fs::create_dir(&elsewhere).expect("a directory to run in");
    let output = Command::new(NYM)
        .args(["--export", "1a2b", "-o", "~/trip.md"])
        .current_dir(&elsewhere)
        .env_clear()
        .env("HOME", &home)
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .env("NYM_NEARBY_PORT", "1")
        .env("NYMERIA_API_URL", backend.base_url())
        .env("NYMERIA_CLI_API_KEY", TOKEN)
        .stdin(Stdio::null())
        .output()
        .expect("run nym");
    assert_eq!(output.status.code(), Some(0));
    assert_eq!(files(&home), [home.join("trip.md")]);
    assert_eq!(std::fs::read_dir(&elsewhere).expect("listed").count(), 0);
}

#[test]
fn what_the_connection_warns_of_is_said_on_standard_error() {
    let backend = backend();
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "ok", "version": "0.0.1"}"#),
    );
    let home = fresh_home("export-old-backend");
    let run = nym(
        &home,
        &backend.base_url(),
        &["--export", "1a2b", "-o", "trip.json"],
    );
    assert_eq!(run.status, 0, "{}", run.stderr);
    assert!(
        run.stderr
            .starts_with("The backend runs 0.0.1, older than "),
        "{}",
        run.stderr
    );
    assert!(run.stdout.starts_with("Exported 2 messages (JSON, "));
}

/// The answer could not be said, and the file is there all the same.
#[cfg(unix)]
#[test]
fn a_reader_that_went_away_ends_it_with_the_shells_status_for_it() {
    let backend = backend();
    let home = fresh_home("export-closed");
    let gate = Gate::new();
    let history = json!({"messages": [{"role": "user", "content": "Where to?"}]});
    backend.respond(
        "GET",
        "/threads/1a2b3c4d5e6f/history",
        Reply::json(200, history.to_string()).after(&gate),
    );
    let url = backend.base_url();
    let mut file = start(&home, &url, &["--export", "1a2b", "-o", "trip.json"]);
    let mut dash = start(&home, &url, &["--export", "1a2b", "-o", "-"]);
    // The readers leave before there is anything to read.
    drop(file.stdout.take());
    drop(dash.stdout.take());
    gate.open();
    for (child, what) in [(file, "a file"), (dash, "standard output")] {
        let run = finish(child);
        assert_eq!((run.status, run.stderr.as_str()), (141, ""), "{what}");
    }
    assert_eq!(files(&home), [home.join("trip.json")]);
}

/// A signal ends it at each of its waits: the backend's answer, and a reader
/// that has stopped reading. Nothing is left behind.
#[cfg(unix)]
#[test]
fn a_signal_ends_it_with_its_own_status_and_leaves_no_file() {
    let backend = backend();
    let home = fresh_home("export-signal");
    let url = backend.base_url();
    let never = Gate::new();
    let path = "/threads/1a2b3c4d5e6f/history";
    let answer = |text: String| {
        let history = json!({"messages": [{"role": "user", "content": text}]});
        Reply::json(200, history.to_string())
    };
    backend.respond("GET", path, answer("Where to?".to_owned()).after(&never));
    let waiting = start(&home, &url, &["--export", "1a2b", "-o", "trip.json"]);
    wait_for_the_history_request(&backend);
    terminate(&waiting);
    let run = finish(waiting);
    assert_eq!((run.status, run.stdout.as_str()), (143, ""));
    assert!(files(&home).is_empty(), "{:?}", files(&home));

    // More than a pipe holds, and nobody takes it.
    let backend = self::backend();
    backend.respond("GET", path, answer("long ".repeat(200_000)));
    let mut stuck = start(&home, &backend.base_url(), &["--export", "1a2b", "-o", "-"]);
    let mut pipe = stuck.stdout.take().expect("a pipe");
    let mut first = [0_u8; 1];
    pipe.read_exact(&mut first).expect("it has begun to write");
    terminate(&stuck);
    let deadline = Instant::now() + support::WAIT;
    let ended = loop {
        if let Some(status) = stuck.try_wait().expect("ask for its end") {
            break status;
        }
        if Instant::now() > deadline {
            let _ = stuck.kill();
            panic!("a reader that has stopped reading held up the signal");
        }
        std::thread::sleep(Duration::from_millis(5));
    };
    assert_eq!(ended.code(), Some(143));
    drop(pipe);
}

/// What is there and is no file is refused, forced or not, and `--force` is
/// no advice.
#[cfg(unix)]
#[test]
fn a_pipe_or_a_device_is_never_written_over() {
    let backend = backend();
    let home = fresh_home("export-special");
    let url = backend.base_url();
    let made = Command::new("mkfifo").arg(home.join("pipe")).status();
    assert!(made.expect("run mkfifo").success());
    std::os::unix::fs::symlink(home.join("pipe"), home.join("link")).expect("a link");
    let kinds = || {
        ["pipe", "link"].map(|name| {
            let there = std::fs::symlink_metadata(home.join(name)).expect("still there");
            there.file_type()
        })
    };
    let before = kinds();
    for arguments in [
        &["-o", "pipe"][..],
        &["-o", "pipe", "--force"],
        &["-o", "link"],
        &["-o", "link", "--force"],
        // Never forced here: were the refusal broken, it would be this
        // machine's.
        &["-o", "/dev/null"],
    ] {
        let run = nym(&home, &url, &[&["--export", "1a2b"], arguments].concat());
        assert_eq!((run.status, run.stdout.as_str()), (1, ""), "{arguments:?}");
        assert!(
            run.stderr.starts_with("Error: ")
                && run
                    .stderr
                    .ends_with(" exists and is not a regular file, so it was left alone.\n"),
            "{}",
            run.stderr
        );
    }
    assert_eq!(kinds(), before);
}
