//! The non-interactive modes of the real binary against the mock backend:
//! `nym list` (L1) and the one-shot `nym -m` in both formats (M1, M2), with
//! their exit statuses, what goes to which stream, and what the backend is
//! asked. Expected behaviors: plan-m1 L1, M1, M2, EB7, and D18 (a thread is
//! claimed on its first send); since milestone 2 the one-shot rejoins a
//! lost stream (EB28, EB29, D67).

use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use nym_testkit::backend::{
    EventScript, LiveStream, MockBackend, RecordedRequest, Reply, corpus_streams_dir,
};
use serde_json::{Value, json};

const NYM: &str = env!("CARGO_BIN_EXE_nym");
const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.8", "configured": true}"#;
const ME: &str =
    r#"{"id": "default", "email": "owner@localhost", "display_name": "Owner", "role": "admin"}"#;
const TOKEN: &str = "nym_test_token";

/// A backend that is up and accepts the token.
fn backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    backend
}

/// An empty home directory, so no saved login and no install env file of
/// the machine running the tests is read.
fn home(test: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("modes-{test}"));
    std::fs::create_dir_all(&dir).expect("create the test home");
    dir
}

struct Run {
    status: i32,
    stdout: String,
    stderr: String,
    took: Duration,
}

struct Running {
    child: Child,
    stdout: std::thread::JoinHandle<String>,
    stderr: std::thread::JoinHandle<String>,
    started: Instant,
}

impl Running {
    fn signal(&self, name: &str) {
        let status = Command::new("kill")
            .args([format!("-{name}"), self.child.id().to_string()])
            .status()
            .expect("run kill");
        assert!(status.success(), "kill -{name}");
    }

    fn finish(mut self) -> Run {
        let deadline = Instant::now() + Duration::from_secs(30);
        let status = loop {
            if let Some(status) = self.child.try_wait().expect("poll nym") {
                break status;
            }
            if Instant::now() > deadline {
                let _ = self.child.kill();
                panic!("nym did not exit");
            }
            std::thread::sleep(Duration::from_millis(5));
        };
        Run {
            // A status without a code is a death by signal: never expected.
            status: status.code().unwrap_or(-1),
            stdout: self.stdout.join().expect("stdout reader"),
            stderr: self.stderr.join().expect("stderr reader"),
            took: self.started.elapsed(),
        }
    }
}

/// Starts `nym` connected to `backend` through the environment.
fn start(test: &str, backend: &MockBackend, arguments: &[&str], stdin: Option<&str>) -> Running {
    start_with(
        test,
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
        ],
        arguments,
        stdin,
    )
}

fn start_with(
    test: &str,
    environment: &[(&str, &str)],
    arguments: &[&str],
    stdin: Option<&str>,
) -> Running {
    let mut command = Command::new(NYM);
    command
        .args(arguments)
        .env_clear()
        .env("HOME", home(test))
        // Never the machine's own `nymeria` command.
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (name, value) in environment {
        command.env(name, value);
    }
    let started = Instant::now();
    let mut child = command.spawn().expect("start nym");
    if let Some(text) = stdin {
        let mut pipe = child.stdin.take().expect("stdin pipe");
        pipe.write_all(text.as_bytes()).expect("write stdin");
    }
    let reader = |mut pipe: Box<dyn std::io::Read + Send>| {
        std::thread::spawn(move || {
            let mut text = String::new();
            pipe.read_to_string(&mut text).expect("read the output");
            text
        })
    };
    Running {
        stdout: reader(Box::new(child.stdout.take().expect("stdout pipe"))),
        stderr: reader(Box::new(child.stderr.take().expect("stderr pipe"))),
        child,
        started,
    }
}

fn run(test: &str, backend: &MockBackend, arguments: &[&str]) -> Run {
    start(test, backend, arguments, None).finish()
}

fn sent(backend: &MockBackend, method: &str, path: &str) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method && request.path == path)
        .collect()
}

fn body(request: &RecordedRequest) -> Value {
    serde_json::from_slice(&request.body).expect("a JSON body")
}

/// Waits until the backend has seen `method path`.
fn wait_for_request(backend: &MockBackend, method: &str, path_end: &str) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while !backend
        .requests()
        .iter()
        .any(|request| request.method == method && request.path.ends_with(path_end))
    {
        assert!(
            Instant::now() < deadline,
            "no {method} ...{path_end} arrived"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
}

fn payload(value: &Value) -> String {
    value.to_string()
}

// ---------------------------------------------------------------- nym list

const LISTING: &str = "### Threads\n\nRecent\n    * ID        Pin  Title        Platform\n      1a2b3c4d       Notes  on x  cli\n";

#[test]
fn list_prints_the_servers_layout_and_exits_zero() {
    let backend = backend();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            json!({"success": true, "markdown": LISTING, "command": "thread list", "level": "info"})
                .to_string(),
        ),
    );
    let run = run("list-ok", &backend, &["list"]);
    assert_eq!(
        run.stdout,
        "Threads\n\nRecent\n    * ID        Pin  Title        Platform\n      1a2b3c4d       Notes  on x  cli\n"
    );
    assert_eq!((run.status, run.stderr.as_str()), (0, ""));

    let commands = sent(&backend, "POST", "/commands/execute");
    assert_eq!(commands.len(), 1);
    assert_eq!(body(&commands[0])["command"], "/thread list");
    assert_eq!(
        commands[0].header("authorization"),
        Some(format!("Bearer {TOKEN}").as_str())
    );
    // Reading the list creates nothing.
    assert!(
        backend
            .requests()
            .iter()
            .all(|request| !request.path.contains("claim") && request.path != "/chat")
    );
}

#[test]
fn a_reader_that_went_away_ends_list_quietly_with_the_shell_status_for_it() {
    let backend = backend();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            json!({"success": true, "markdown": LISTING, "command": "thread list", "level": "info"})
                .to_string(),
        )
        .delay(Duration::from_millis(400)),
    );
    let mut child = Command::new(NYM)
        .arg("list")
        .env_clear()
        .env("HOME", home("closed-pipe"))
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .env("NYMERIA_API_URL", backend.base_url())
        .env("NYMERIA_CLI_API_KEY", TOKEN)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("start nym");
    // The reader leaves before the listing arrives, as `nym list | head -0`.
    drop(child.stdout.take());
    let output = child.wait_with_output().expect("nym exits");
    assert_eq!(output.status.code(), Some(141));
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
}

#[test]
fn list_with_a_rejected_token_exits_one_with_the_servers_reason() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me",
        Reply::json(401, r#"{"detail": "Invalid API key"}"#),
    );
    let run = start_with(
        "list-rejected",
        &[],
        &[
            "list",
            "--api-url",
            &backend.base_url(),
            "--api-key",
            "nym_wrong",
        ],
        None,
    )
    .finish();
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert!(run.stderr.starts_with("Error: "), "{}", run.stderr);
    assert!(run.stderr.contains("Invalid API key"), "{}", run.stderr);
    assert!(run.stderr.contains("--api-key"), "{}", run.stderr);
    assert!(
        !run.stderr.contains("nym_wrong"),
        "the token is never shown"
    );
    assert!(sent(&backend, "POST", "/commands/execute").is_empty());
}

#[test]
fn list_says_so_when_nothing_answers_and_when_the_command_fails() {
    // A port nothing listens on.
    // Port 1: no test that binds port 0 is ever handed it.
    let free = 1;
    let run = start_with(
        "list-down",
        &[
            ("NYMERIA_API_URL", &format!("http://127.0.0.1:{free}")),
            ("NYMERIA_CLI_API_KEY", TOKEN),
        ],
        &["list"],
        None,
    )
    .finish();
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert!(
        run.stderr
            .starts_with("Error: Cannot reach http://127.0.0.1:"),
        "{}",
        run.stderr
    );

    let backend = backend();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            r#"{"success": false, "markdown": "**Error:** threads are unavailable", "level": "error"}"#,
        ),
    );
    let run = self::run("list-failed", &backend, &["list"]);
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert_eq!(run.stderr, "**Error:** threads are unavailable\n");
}

#[test]
fn an_old_backend_is_served_with_one_warning_on_stderr() {
    let backend = backend();
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "ok", "version": "0.1.0"}"#),
    );
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(200, r#"{"success": true, "markdown": "No threads yet."}"#),
    );
    let run = run("list-old", &backend, &["list"]);
    assert_eq!((run.status, run.stdout.as_str()), (0, "No threads yet.\n"));
    assert_eq!(run.stderr.lines().count(), 1, "{}", run.stderr);
    assert!(run.stderr.contains("0.1.0"), "{}", run.stderr);
}

// ------------------------------------------------------------- nym -m TEXT

struct Fixture {
    id: String,
    thread_id: String,
    dir: PathBuf,
}

fn fixtures() -> Vec<Fixture> {
    let mut all: Vec<Fixture> = std::fs::read_dir(corpus_streams_dir())
        .expect("the corpus")
        .map(|entry| entry.expect("a corpus entry").path())
        .filter(|dir| dir.join("stream.jsonl").is_file())
        .map(|dir| {
            let meta: Value = serde_json::from_str(
                &std::fs::read_to_string(dir.join("meta.json")).expect("meta.json"),
            )
            .expect("meta.json is JSON");
            Fixture {
                id: meta["id"].as_str().expect("id").to_owned(),
                thread_id: meta["request"]["body"]["thread_id"]
                    .as_str()
                    .expect("the request's thread")
                    .to_owned(),
                dir,
            }
        })
        .collect();
    all.sort_by(|a, b| a.id.cmp(&b.id));
    assert!(all.len() >= 17, "the corpus shrank: {}", all.len());
    all
}

/// A backend that answers a message to the fixture's thread with the
/// fixture's stream.
fn fixture_backend(fixture: &Fixture) -> MockBackend {
    let backend = backend();
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            json!({"threads": [{"thread_id": fixture.thread_id, "title": "Recorded"}]}).to_string(),
        ),
    );
    backend.respond(
        "POST",
        "/chat",
        Reply::events(
            EventScript::from_fixture(&fixture.dir)
                .expect("the fixture's stream")
                .delay_scale(0.0),
        ),
    );
    backend
}

fn is_done(line: &str) -> bool {
    serde_json::from_str::<Value>(line).is_ok_and(|object| object["type"] == "done")
}

#[test]
fn every_corpus_stream_prints_the_python_clients_plain_output() {
    let mut problems = Vec::new();
    for fixture in fixtures() {
        let backend = fixture_backend(&fixture);
        let run = run(
            &format!("plain-{}", fixture.id),
            &backend,
            &["-r", &fixture.thread_id, "-m", "hello"],
        );
        let python: Value = serde_json::from_str(
            &std::fs::read_to_string(fixture.dir.join("oneshot-plain.json")).expect("reference"),
        )
        .expect("reference JSON");
        let failed = python["stderr"]
            .as_str()
            .expect("stderr")
            .lines()
            .any(|line| line.starts_with("Error: "));
        if python["stdout"] != run.stdout.as_str() {
            problems.push(format!(
                "{}: stdout {:?}, expected {}",
                fixture.id, run.stdout, python["stdout"]
            ));
        }
        if python["stderr"] != run.stderr.as_str() {
            problems.push(format!(
                "{}: stderr {:?}, expected {}",
                fixture.id, run.stderr, python["stderr"]
            ));
        }
        if run.status != i32::from(failed) {
            problems.push(format!("{}: exit {}", fixture.id, run.status));
        }
    }
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}

#[test]
fn every_corpus_stream_prints_the_python_clients_json_lines_then_a_done() {
    let mut problems = Vec::new();
    for fixture in fixtures() {
        let backend = fixture_backend(&fixture);
        let run = run(
            &format!("json-{}", fixture.id),
            &backend,
            &["-r", &fixture.thread_id, "-m", "hello", "--format", "json"],
        );
        let reference =
            std::fs::read_to_string(fixture.dir.join("oneshot-json.jsonl")).expect("reference");
        let python: Vec<&str> = reference.lines().collect();
        let rust: Vec<&str> = run.stdout.lines().collect();
        // D49: one more line when Python's last line is not a done.
        let extra = usize::from(!python.last().copied().is_some_and(is_done));
        if rust.len() != python.len() + extra
            || rust[..python.len().min(rust.len())] != python[..]
            || !rust.last().copied().is_some_and(is_done)
            || !run.stdout.ends_with('\n')
        {
            problems.push(format!(
                "{}: got {rust:#?}\nexpected {python:#?} plus {extra} done",
                fixture.id
            ));
        }
        let failed = rust.iter().any(|line| {
            serde_json::from_str::<Value>(line).is_ok_and(|object| object["type"] == "error")
        });
        if run.status != i32::from(failed) || !run.stderr.is_empty() {
            problems.push(format!(
                "{}: exit {}, stderr {:?}",
                fixture.id, run.status, run.stderr
            ));
        }
    }
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}

fn reply_script() -> EventScript {
    EventScript::new()
        .payload(
            Duration::ZERO,
            payload(&json!({"type": "turn_started", "turn_id": "t1", "seq": 1})),
        )
        .payload(
            Duration::ZERO,
            payload(&json!({"type": "response", "content": "Hi there.", "seq": 2})),
        )
}

fn done_payload(seq: u64) -> String {
    payload(&json!({"type": "done", "model": "m", "status": "complete", "seq": seq}))
}

/// The id in a claim route, checked for the shape a new id has.
fn claimed_id(claim: &RecordedRequest) -> String {
    let id = claim
        .path
        .strip_prefix("/threads/")
        .and_then(|rest| rest.strip_suffix("/claim"))
        .expect("the claim route");
    assert_eq!(id.len(), 8, "{id}");
    assert!(id.bytes().all(|b| b.is_ascii_hexdigit()), "{id}");
    id.to_owned()
}

fn claims(backend: &MockBackend) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.path.ends_with("/claim"))
        .collect()
}

#[test]
fn a_message_without_a_thread_claims_a_new_one_then_sends_to_it() {
    let backend = backend();
    backend.respond(
        "POST",
        "/threads/*/claim",
        Reply::json(200, r#"{"owner": "default"}"#),
    );
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3))),
    );
    let run = run("new-thread", &backend, &["-m", "  hello  "]);
    assert_eq!(
        (run.status, run.stdout.as_str(), run.stderr.as_str()),
        (0, "Hi there.\n", "")
    );

    let claims = claims(&backend);
    assert_eq!(claims.len(), 1);
    assert_eq!(claims[0].method, "POST");
    assert_eq!(body(&claims[0]), json!({"platform": "cli"}));
    let id = claimed_id(&claims[0]);
    let chats = sent(&backend, "POST", "/chat");
    assert_eq!(chats.len(), 1);
    assert_eq!(body(&chats[0])["thread_id"], id.as_str());
    assert_eq!(body(&chats[0])["message"], "hello");
    // The claim comes first, and the thread list is not read for a new thread.
    let order: Vec<String> = backend.requests().into_iter().map(|r| r.path).collect();
    assert_eq!(
        order,
        ["/health", "/me", &format!("/threads/{id}/claim"), "/chat"]
    );
}

#[test]
fn a_new_thread_that_cannot_be_claimed_is_never_sent_to() {
    // No claim route: the backend answers 404, as it does for an id that
    // already belongs to someone else.
    let backend = backend();
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3))),
    );
    let run = run("new-thread-refused", &backend, &["-m", "hello"]);
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert!(
        run.stderr.starts_with("Error: Cannot start a new thread: "),
        "{}",
        run.stderr
    );
    assert_eq!(claims(&backend).len(), 1);
    assert!(sent(&backend, "POST", "/chat").is_empty());
}

#[test]
fn an_empty_message_is_an_error_and_nothing_is_asked() {
    let backend = backend();
    for (name, arguments, stdin) in [
        ("empty-arg", vec!["-m", "   "], None),
        ("empty-stdin", vec!["-m", "-"], Some(" \n\t\n")),
    ] {
        let run = start(name, &backend, &arguments, stdin).finish();
        assert_eq!((run.status, run.stdout.as_str()), (1, ""), "{name}");
        assert_eq!(run.stderr, "Error: empty message\n", "{name}");
    }
    assert!(backend.requests().is_empty(), "{:?}", backend.requests());
}

fn one_thread(backend: &MockBackend) {
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [{"thread_id": "1a2b3c4d", "title": "Notes"}, {"thread_id": "9f9f9f9f", "title": "Other"}]}"#,
        ),
    );
}

#[test]
fn the_message_goes_to_the_resumed_thread_from_standard_input_trimmed() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3))),
    );
    let run = start(
        "stdin",
        &backend,
        &["-r", "notes", "-m", "-"],
        Some("  first line\nsecond line \n\n"),
    )
    .finish();
    assert_eq!(
        (run.status, run.stdout.as_str(), run.stderr.as_str()),
        (0, "Hi there.\n", "")
    );
    let chats = sent(&backend, "POST", "/chat");
    assert_eq!(chats.len(), 1);
    assert_eq!(body(&chats[0])["thread_id"], "1a2b3c4d");
    assert_eq!(body(&chats[0])["message"], "first line\nsecond line");
    // An existing thread is not claimed again.
    assert!(
        backend
            .requests()
            .iter()
            .all(|request| !request.path.ends_with("/claim"))
    );
}

#[test]
fn a_thread_that_does_not_resolve_ends_the_run_before_anything_is_sent() {
    let backend = backend();
    one_thread(&backend);
    let run = run("no-match", &backend, &["-r", "zzz", "-m", "hi"]);
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert_eq!(run.stderr, "Error: No thread matching 'zzz'.\n");
    assert!(sent(&backend, "POST", "/chat").is_empty());
}

#[test]
fn a_refused_message_is_an_error_in_both_formats() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::json(429, r#"{"detail": "Too many turns are running"}"#),
    );
    let plain = run("refused-plain", &backend, &["-c", "-m", "hi"]);
    assert_eq!((plain.status, plain.stdout.as_str()), (1, ""));
    assert!(
        plain.stderr.starts_with("Error: ") && plain.stderr.contains("Too many turns are running"),
        "{}",
        plain.stderr
    );

    let json = run(
        "refused-json",
        &backend,
        &["-c", "-m", "hi", "--format", "json"],
    );
    let lines: Vec<Value> = json
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 2, "{}", json.stdout);
    assert_eq!(lines[0]["type"], "error");
    assert_eq!(lines[0]["code"], "api_transport_error");
    assert!(
        lines[0]["content"]
            .as_str()
            .is_some_and(|text| text.contains("Too many turns are running"))
    );
    assert_eq!(
        lines[1],
        json!({"type": "done", "model": "", "status": "error", "dispatched_to": {}})
    );
    assert_eq!((json.status, json.stderr.as_str()), (1, ""));

    // A refusal of the token or the thread carries the Python client's
    // auth code.
    backend.respond(
        "POST",
        "/chat",
        Reply::json(403, r#"{"detail": "Not your thread"}"#),
    );
    let json = run(
        "refused-auth",
        &backend,
        &["-c", "-m", "hi", "--format", "json"],
    );
    let first: Value =
        serde_json::from_str(json.stdout.lines().next().expect("a line")).expect("a JSON line");
    assert_eq!(first["code"], "api_auth_error");
    assert_eq!(json.status, 1);
}

// ---------------------------------------------- a lost stream (milestone 2)

const STATUS: &str = "/threads/1a2b3c4d/status";
const ATTACH: &str = "/threads/1a2b3c4d/turn/stream";

/// A whole turn of the resumed thread, `turn_started` to `done`.
fn whole_turn() -> Vec<String> {
    vec![
        payload(&json!({"type": "turn_started", "turn_id": "t1", "seq": 1})),
        payload(&json!({"type": "response", "content": "Hi there.", "seq": 2})),
        payload(&json!({"type": "response", "content": " More text.", "seq": 3})),
        payload(&json!({"type": "response", "content": " The end.", "seq": 4})),
        done_payload(5),
    ]
}

fn script_of(payloads: &[String]) -> EventScript {
    payloads.iter().fold(EventScript::new(), |script, payload| {
        script.payload(Duration::ZERO, payload.clone())
    })
}

/// The status of a thread whose turn `t1` is still running.
fn turn_running() -> Reply {
    Reply::json(
        200,
        json!({"thread_id": "1a2b3c4d", "processing": true, "turn": {"turn_id": "t1", "state": "live"}})
            .to_string(),
    )
}

/// EB28 for the one-shot: the reply comes out as if nothing happened.
#[test]
fn a_stream_cut_mid_turn_is_rejoined_and_the_reply_printed_once() {
    for format in ["plain", "json"] {
        let arguments = ["-c", "-m", "hi", "--format", format];
        let whole = backend();
        one_thread(&whole);
        whole.respond("POST", "/chat", Reply::events(script_of(&whole_turn())));
        let reference = run(&format!("whole-{format}"), &whole, &arguments);
        assert_eq!(reference.status, 0, "{}", reference.stderr);

        let backend = backend();
        one_thread(&backend);
        // Two payloads, then the connection drops inside the third.
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script_of(&whole_turn()).cut_after(2, 9)),
        );
        backend.respond("GET", STATUS, turn_running());
        let mut buffer = vec![payload(&json!({"type": "turn_attach", "turn_id": "t1"}))];
        buffer.extend(whole_turn());
        backend.respond("GET", ATTACH, Reply::replay(script_of(&buffer)));
        let cut = run(&format!("rejoined-{format}"), &backend, &arguments);

        assert_eq!(
            (cut.status, cut.stdout.as_str(), cut.stderr.as_str()),
            (0, reference.stdout.as_str(), reference.stderr.as_str()),
            "{format}"
        );
        assert!(
            reference.stdout.contains("The end."),
            "{}",
            reference.stdout
        );
        let attaches = sent(&backend, "GET", ATTACH);
        assert_eq!(attaches.len(), 1, "{format}");
        assert_eq!(attaches[0].query.as_deref(), Some("from_seq=2&turn_id=t1"));
        assert_eq!(sent(&backend, "POST", "/chat").len(), 1, "sent once");
    }
}

/// EB29: a backend restarted mid-turn has no turn to rejoin.
#[test]
fn a_turn_lost_to_a_restarted_backend_is_reported_after_one_status_check() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(script_of(&whole_turn()).drop_after(2)),
    );
    backend.respond(
        "GET",
        STATUS,
        Reply::json(
            200,
            r#"{"thread_id": "1a2b3c4d", "processing": false, "turn": null}"#,
        ),
    );
    let run = run(
        "restarted",
        &backend,
        &["-c", "-m", "hi", "--format", "json"],
    );
    let lines: Vec<Value> = run
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 3, "{}", run.stdout);
    assert_eq!(
        lines[0],
        json!({"type": "response", "content": "Hi there."})
    );
    assert_eq!(lines[1]["code"], "turn_lost");
    assert!(
        lines[1]["content"]
            .as_str()
            .is_some_and(|text| text.contains("saved to the thread history")),
        "{}",
        lines[1]
    );
    assert_eq!(lines[2]["status"], "error");
    assert_eq!((run.status, run.stderr.as_str()), (1, ""));
    assert_eq!(sent(&backend, "GET", STATUS).len(), 1);
    assert!(sent(&backend, "GET", ATTACH).is_empty());
    assert!(run.took < Duration::from_secs(5), "{:?}", run.took);
}

/// Deviation D67: a stream lost before the turn was named is not rejoined.
#[test]
fn a_stream_lost_before_the_turn_was_named_says_where_the_reply_will_be() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(EventScript::new().drop_after(0)),
    );
    backend.respond("GET", STATUS, turn_running());
    let run = run("unconfirmed", &backend, &["-c", "-m", "hi"]);
    assert_eq!((run.status, run.stdout.as_str()), (1, ""));
    assert!(
        run.stderr.starts_with(
            "Error: The connection dropped before the backend named the turn it started for this message, \
             so the reply cannot be followed here. The backend took the message: check the thread's history"
        ),
        "{}",
        run.stderr
    );
    assert!(sent(&backend, "GET", STATUS).is_empty(), "nothing adopted");
}

#[test]
fn an_interrupted_turn_whose_stream_ends_unfinished_is_reported_interrupted_not_lost() {
    let backend = backend();
    one_thread(&backend);
    let stream = LiveStream::new();
    for payload in &whole_turn()[..2] {
        stream.send(payload.clone());
    }
    backend.respond("POST", "/chat", Reply::live(&stream));
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "stopping"}"#),
    );
    // Were the turn rejoined, it would read as lost.
    backend.respond("GET", STATUS, turn_running());
    let running = start_open_turn("interrupt-cut", &backend, "json");
    running.signal("INT");
    wait_for_request(&backend, "POST", "/stop");
    stream.cut();
    let run = running.finish();

    assert_eq!(run.status, 130);
    let lines: Vec<Value> = run
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 3, "{}", run.stdout);
    assert_eq!(lines[0]["content"], "Hi there.");
    assert_eq!(
        lines[1],
        json!({"type": "error", "content": "Interrupted.", "code": "cancelled"})
    );
    assert_eq!(lines[2]["status"], "cancelled");
    assert_eq!(run.stderr, "");
    assert!(
        run.took < Duration::from_secs(5),
        "no stop wait: {:?}",
        run.took
    );
}

#[test]
fn a_dispatched_turn_whose_stream_ends_without_a_done_gets_one_naming_its_thread() {
    // The recorded dispatched turn, without its last line (the done).
    let fixture = corpus_streams_dir().join("dispatched");
    let stream = std::fs::read_to_string(fixture.join("stream.jsonl")).expect("the stream");
    let mut payloads: Vec<String> = stream
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).expect("a corpus line")["data"].to_string())
        .collect();
    let done = payloads.pop().expect("a last line");
    assert!(done.contains(r#""type":"done""#), "{done}");
    let script = payloads
        .into_iter()
        .fold(EventScript::new(), |script, payload| {
            script.payload(Duration::ZERO, payload)
        });

    let backend = backend();
    one_thread(&backend);
    backend.respond("POST", "/chat", Reply::events(script));
    let run = run(
        "dispatched-no-done",
        &backend,
        &["-c", "-m", "hi", "--format", "json"],
    );
    let last: Value =
        serde_json::from_str(run.stdout.lines().last().expect("a line")).expect("a JSON line");
    assert_eq!(last["type"], "done");
    assert_eq!(last["status"], "complete");
    assert_eq!(last["dispatched_to"]["thread_id"], "thread-2", "{last}");
    assert_eq!(run.status, 0);
}

// ------------------------------------------------------------- interrupts

/// A turn that started, said something, and then stays open.
fn open_turn(backend: &MockBackend) {
    one_thread(backend);
    backend.respond("POST", "/chat", Reply::events(reply_script().hold_open()));
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "stopping"}"#),
    );
}

/// Starts a one-shot on the open turn and waits until its reply text is out.
fn start_open_turn(test: &str, backend: &MockBackend, format: &str) -> Running {
    let running = start(test, backend, &["-c", "-m", "hi", "--format", format], None);
    wait_for_request(backend, "POST", "/chat");
    // The reply is on its way to stdout; give the two payloads time to land.
    std::thread::sleep(Duration::from_millis(300));
    running
}

#[test]
fn ctrl_c_asks_the_backend_to_stop_and_exits_130_with_a_cancelled_ending() {
    let backend = backend();
    open_turn(&backend);
    let running = start_open_turn("interrupt", &backend, "json");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(sent(&backend, "POST", "/threads/1a2b3c4d/stop").len(), 1);
    let lines: Vec<Value> = run
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 3, "{}", run.stdout);
    assert_eq!(lines[0]["content"], "Hi there.");
    assert_eq!(
        lines[1],
        json!({"type": "error", "content": "Interrupted.", "code": "cancelled"})
    );
    assert_eq!(lines[2]["status"], "cancelled");
    // The stream never ended by itself: the run waited its bound, not more.
    assert!(
        run.took >= Duration::from_secs(5) && run.took < Duration::from_secs(12),
        "{:?}",
        run.took
    );
    assert_eq!(run.stderr, "");
}

#[test]
fn a_second_ctrl_c_leaves_at_once() {
    let backend = backend();
    open_turn(&backend);
    let running = start_open_turn("interrupt-twice", &backend, "plain");
    running.signal("INT");
    wait_for_request(&backend, "POST", "/stop");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert!(run.took < Duration::from_secs(4), "{:?}", run.took);
    assert_eq!(run.stdout, "Hi there.\n");
    assert_eq!(run.stderr, "Error: Interrupted.\n");
}

#[test]
fn a_terminate_signal_exits_143_and_leaves_the_turn_running() {
    let backend = backend();
    open_turn(&backend);
    let running = start_open_turn("terminate", &backend, "json");
    running.signal("TERM");
    let run = running.finish();

    assert_eq!(run.status, 143);
    assert!(run.took < Duration::from_secs(4), "{:?}", run.took);
    assert!(sent(&backend, "POST", "/threads/1a2b3c4d/stop").is_empty());
    // The output says the reply did not finish, and still ends with a done
    // object (D49) that does not read as a completed turn.
    let lines: Vec<Value> = run
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 3, "{}", run.stdout);
    assert_eq!(lines[1]["type"], "error");
    assert_eq!(lines[1]["code"], "client_terminated");
    assert_eq!(lines[2]["type"], "done");
    assert_eq!(lines[2]["status"], "error");
}

#[test]
fn a_signal_before_the_message_is_sent_just_ends_the_run() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, HEALTH).delay(Duration::from_secs(20)),
    );
    let running = start("early-signal", &backend, &["-c", "-m", "hi"], None);
    wait_for_request(&backend, "GET", "/health");
    running.signal("INT");
    let run = running.finish();
    assert_eq!(
        (run.status, run.stdout.as_str(), run.stderr.as_str()),
        (130, "", "")
    );
    assert!(run.took < Duration::from_secs(10), "{:?}", run.took);
    assert_eq!(backend.requests().len(), 1, "{:?}", backend.requests());
}

#[test]
fn a_stop_the_backend_refuses_is_said_on_stderr() {
    let backend = backend();
    open_turn(&backend);
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(500, r#"{"detail": "stop failed"}"#),
    );
    let running = start_open_turn("stop-refused", &backend, "plain");
    running.signal("INT");
    wait_for_request(&backend, "POST", "/stop");
    std::thread::sleep(Duration::from_millis(300));
    running.signal("INT");
    let run = running.finish();
    assert_eq!(run.status, 130);
    assert!(
        run.stderr
            .contains("could not ask the backend to stop the turn")
            && run.stderr.contains("stop failed"),
        "{}",
        run.stderr
    );
}

/// A message that was sent but whose stream has not opened yet (the server
/// holds a turn in its admission queue before answering).
fn waiting_turn(backend: &MockBackend) {
    one_thread(backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3)))
            .delay(Duration::from_secs(30)),
    );
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "stopping"}"#).delay(Duration::from_secs(30)),
    );
}

#[test]
fn a_terminate_signal_while_the_message_waits_for_its_stream_is_not_a_finished_turn() {
    let backend = backend();
    waiting_turn(&backend);
    let running = start(
        "terminate-waiting",
        &backend,
        &["-c", "-m", "hi", "--format", "json"],
        None,
    );
    wait_for_request(&backend, "POST", "/chat");
    running.signal("TERM");
    let run = running.finish();

    assert_eq!(run.status, 143);
    assert!(run.took < Duration::from_secs(10), "{:?}", run.took);
    // The request reached the server: the turn may be running, and the
    // output must not read as a completed one.
    let lines: Vec<Value> = run
        .stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("a JSON line"))
        .collect();
    assert_eq!(lines.len(), 2, "{}", run.stdout);
    assert_eq!(lines[0]["type"], "error");
    assert_eq!(lines[0]["code"], "client_terminated");
    assert_eq!(lines[1]["type"], "done");
    assert_eq!(lines[1]["status"], "error");
    assert!(sent(&backend, "POST", "/threads/1a2b3c4d/stop").is_empty());
}

#[test]
fn a_second_ctrl_c_while_the_message_waits_for_its_stream_leaves_at_once() {
    let backend = backend();
    waiting_turn(&backend);
    let running = start(
        "interrupt-twice-waiting",
        &backend,
        &["-c", "-m", "hi"],
        None,
    );
    wait_for_request(&backend, "POST", "/chat");
    running.signal("INT");
    wait_for_request(&backend, "POST", "/stop");
    let second = Instant::now();
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert!(
        second.elapsed() < Duration::from_secs(2),
        "{:?}",
        second.elapsed()
    );
    assert_eq!(run.stdout, "");
    // The stop was never answered, so the message may still run: said as
    // when the stream had begun (one path since milestone 2).
    assert_eq!(
        run.stderr,
        "Warning: the backend did not confirm the stop in time; the turn may still be running.\n\
         Error: Interrupted.\n"
    );
}

#[test]
fn a_stream_that_reports_the_stop_needs_no_word_from_the_stop_request() {
    let backend = backend();
    one_thread(&backend);
    // The stream ends by itself about a second after the interrupt, with
    // the server's own account; the stop request answers later than that.
    backend.respond(
        "POST",
        "/chat",
        Reply::events(
            reply_script()
                .payload(
                    Duration::from_millis(1800),
                    json!({"type": "error", "content": "Stopped.", "code": "cancelled", "seq": 3, "turn_id": "turn-1", "thread_id": "1a2b3c4d"}).to_string(),
                )
                .payload(
                    Duration::ZERO,
                    json!({"type": "done", "status": "cancelled", "seq": 4, "turn_id": "turn-1", "thread_id": "1a2b3c4d"}).to_string(),
                )
                .delay_scale(1.0),
        ),
    );
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "stopping"}"#).delay(Duration::from_secs(4)),
    );
    let running = start_open_turn("stop-slow-answer", &backend, "plain");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(run.stdout, "Hi there.\n");
    assert_eq!(
        run.stderr, "Error: Stopped.\n",
        "no warning about a stop that happened"
    );
    assert!(run.took < Duration::from_secs(4), "{:?}", run.took);
}

#[test]
fn a_stop_that_came_before_the_turn_began_is_asked_again_once_the_turn_shows() {
    let backend = backend();
    one_thread(&backend);
    // The server takes a while to start the turn (its admission queue), and
    // the turn ends by its own account once it has been stopped.
    backend.respond(
        "POST",
        "/chat",
        Reply::events(
            reply_script()
                .payload(
                    Duration::from_millis(1500),
                    json!({"type": "error", "content": "Stopped.", "code": "cancelled", "seq": 3, "turn_id": "t1", "thread_id": "1a2b3c4d"}).to_string(),
                )
                .payload(
                    Duration::ZERO,
                    json!({"type": "done", "status": "cancelled", "seq": 4, "turn_id": "t1", "thread_id": "1a2b3c4d"}).to_string(),
                )
                .delay_scale(1.0),
        )
        .delay(Duration::from_millis(1500)),
    );
    // The first stop finds nothing running yet.
    backend.respond_in_order(
        "POST",
        "/threads/1a2b3c4d/stop",
        vec![
            Reply::json(200, r#"{"status": "idle"}"#),
            Reply::json(200, r#"{"status": "stopping"}"#),
        ],
    );
    let running = start("stop-early", &backend, &["-c", "-m", "hi"], None);
    wait_for_request(&backend, "POST", "/chat");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(
        sent(&backend, "POST", "/threads/1a2b3c4d/stop").len(),
        2,
        "the turn that began after the first stop is stopped too"
    );
    assert_eq!(run.stdout, "Hi there.\n");
    assert_eq!(run.stderr, "Error: Stopped.\n");
}

#[test]
fn a_stop_that_came_too_early_is_asked_again_only_when_the_turn_takes_the_thread() {
    // D74, as in the session: the request waits in the thread's queue, and
    // the turn ahead picks it up. No turn of its own ever takes the thread,
    // so the stop that found nothing is not asked again at the events that
    // came first, nor at a turn start the stream mirrors after its message
    // was picked up (the holder's, not its own).
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(
            EventScript::new()
                .payload(
                    Duration::ZERO,
                    payload(&json!({"type": "prompt_queued", "prompt_id": "p-1",
                        "queue_thread_id": "1a2b3c4d", "position": 1, "seq": 1})),
                )
                .payload(
                    Duration::from_millis(300),
                    payload(&json!({"type": "prompt_injected", "prompt_ids": ["p-1"], "seq": 2})),
                )
                .payload(
                    Duration::ZERO,
                    payload(&json!({"type": "turn_started", "turn_id": "t-ahead", "seq": 3})),
                )
                .payload(Duration::ZERO, done_payload(4))
                .delay_scale(1.0),
        )
        .delay(Duration::from_millis(1500)),
    );
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "idle"}"#),
    );
    let running = start("stop-queued", &backend, &["-c", "-m", "hi"], None);
    wait_for_request(&backend, "POST", "/chat");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(
        sent(&backend, "POST", "/threads/1a2b3c4d/stop").len(),
        1,
        "{}",
        run.stderr
    );
}

#[test]
fn a_stop_answered_after_the_turn_took_the_thread_is_asked_again_at_once() {
    // The turn took the thread while the stop was on its way: nothing more
    // of it comes for longer than the run waits, so only asking again at
    // once can stop it.
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(
            EventScript::new()
                .payload(
                    Duration::ZERO,
                    payload(&json!({"type": "turn_started", "turn_id": "t1", "seq": 1})),
                )
                .payload(Duration::from_secs(60), done_payload(2))
                .delay_scale(1.0),
        ),
    );
    backend.respond_in_order(
        "POST",
        "/threads/1a2b3c4d/stop",
        vec![
            Reply::json(200, r#"{"status": "idle"}"#).delay(Duration::from_millis(1000)),
            Reply::json(200, r#"{"status": "stopping"}"#),
        ],
    );
    let running = start("stop-raced", &backend, &["-c", "-m", "hi"], None);
    wait_for_request(&backend, "POST", "/chat");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(
        sent(&backend, "POST", "/threads/1a2b3c4d/stop").len(),
        2,
        "{}",
        run.stderr
    );
}

#[test]
fn a_stop_that_found_nothing_to_stop_is_not_taken_for_a_stopped_turn() {
    let backend = backend();
    one_thread(&backend);
    // The message was sent; its turn does not show within the wait.
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3)))
            .delay(Duration::from_secs(30)),
    );
    backend.respond(
        "POST",
        "/threads/1a2b3c4d/stop",
        Reply::json(200, r#"{"status": "idle"}"#),
    );
    let running = start("stop-nothing", &backend, &["-c", "-m", "hi"], None);
    wait_for_request(&backend, "POST", "/chat");
    running.signal("INT");
    let run = running.finish();

    assert_eq!(run.status, 130);
    assert_eq!(run.stdout, "");
    assert_eq!(
        run.stderr,
        "Warning: the backend did not confirm the stop in time; the turn may still be running.\n\
         Error: Interrupted.\n"
    );
    assert_eq!(sent(&backend, "POST", "/threads/1a2b3c4d/stop").len(), 1);
}

// ---- a backend on this machine, no token: the install signs the client in ----

const LOCAL_TOKEN: &str = "nym_from_this_install_0123456789";

/// An emptied home holding a stand-in for the install's `nymeria` command,
/// which prints a token. Returns the command's path.
fn install_that_signs_in(test: &str) -> PathBuf {
    use std::os::unix::fs::PermissionsExt as _;
    let home = home(test);
    let _ = std::fs::remove_dir_all(&home);
    std::fs::create_dir_all(&home).expect("create the test home");
    let command = home.join("nymeria");
    std::fs::write(
        &command,
        format!("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$0.args\"\nprintf '{LOCAL_TOKEN}\\n'\n"),
    )
    .expect("write the command");
    std::fs::set_permissions(&command, std::fs::Permissions::from_mode(0o700)).expect("chmod");
    command
}

#[test]
fn a_one_shot_without_a_token_signs_in_locally_and_keeps_stdout_for_the_reply() {
    let backend = backend();
    one_thread(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::events(reply_script().payload(Duration::ZERO, done_payload(3))),
    );
    let test = "local-one-shot";
    let command = install_that_signs_in(test);
    let run = start_with(
        test,
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            (
                "NYMERIA_CLI_HELPER",
                command.to_str().expect("a UTF-8 path"),
            ),
        ],
        &["-r", "notes", "-m", "hello"],
        None,
    )
    .finish();
    assert_eq!(
        (run.status, run.stdout.as_str()),
        (0, "Hi there.\n"),
        "{}",
        run.stderr
    );
    // Said once, beside the output, without the token.
    assert_eq!(
        run.stderr.matches("Signed in to the local backend").count(),
        1,
        "{}",
        run.stderr
    );
    assert!(!run.stderr.contains(LOCAL_TOKEN), "{}", run.stderr);
    let chats = sent(&backend, "POST", "/chat");
    assert_eq!(chats.len(), 1);
    assert_eq!(
        chats[0].header("authorization"),
        Some(format!("Bearer {LOCAL_TOKEN}").as_str())
    );
}

#[test]
fn list_without_a_token_signs_in_locally() {
    let backend = backend();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            json!({"success": true, "markdown": LISTING, "command": "thread list", "level": "info"})
                .to_string(),
        ),
    );
    let test = "local-list";
    let command = install_that_signs_in(test);
    let run = start_with(
        test,
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            (
                "NYMERIA_CLI_HELPER",
                command.to_str().expect("a UTF-8 path"),
            ),
        ],
        &["list"],
        None,
    )
    .finish();
    assert_eq!(run.status, 0, "{}", run.stderr);
    assert!(run.stdout.starts_with("Threads\n"), "{}", run.stdout);
    let commands = sent(&backend, "POST", "/commands/execute");
    assert_eq!(
        commands[0].header("authorization"),
        Some(format!("Bearer {LOCAL_TOKEN}").as_str())
    );
}
