//! `/export`, `/import` and `/artifacts download` end to end against the
//! mock backend and a scratch directory (behaviors E2 to E4, I2, I3, A2 to
//! A4).

use nym_protocol::ClientConfig;
use nym_testkit::backend::{MockBackend, Reply};
use serde_json::{Value, json};

use super::*;
use crate::export::{ExportArgs, Format};

struct Scratch(PathBuf);

impl Scratch {
    fn new(label: &str) -> Self {
        static NEXT: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
        let unique = NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "nym-file-io-{label}-{}-{unique}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).expect("scratch directory");
        Self(path)
    }

    fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(&self.0)
            .expect("listed")
            .map(|entry| {
                entry
                    .expect("an entry")
                    .file_name()
                    .to_string_lossy()
                    .into_owned()
            })
            .collect();
        names.sort();
        names
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn client(backend: &MockBackend) -> Client {
    let mut config = ClientConfig::new(backend.base_url());
    config.token = Some("nym_test".to_owned());
    Client::new(config).expect("a client")
}

fn export_to(path: &std::path::Path, format: Format, force: bool) -> ExportRequest {
    ExportRequest {
        thread_id: "thread-1".to_owned(),
        args: ExportArgs {
            format,
            output: Some(path.to_string_lossy().into_owned()),
            sanitize: false,
            force,
        },
    }
}

fn history_backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::json(
            200,
            r#"{"thread_id": "thread-1", "messages": [{"role": "user", "content": "hi"}, 5, {"role": "ai", "content": "hello"}]}"#,
        ),
    );
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [{"thread_id": "other"}, {"thread_id": "thread-1", "title": "Trip"}]}"#,
        ),
    );
    backend
}

#[tokio::test]
async fn an_export_writes_the_thread_and_never_over_a_file_unasked() {
    let backend = history_backend();
    let scratch = Scratch::new("export");
    let dest = scratch.0.join("trip.json");
    let said = export(
        client(&backend),
        export_to(&dest, Format::Json, false),
        None,
    )
    .await
    .expect("exported");
    assert!(said.starts_with("Exported 2 messages to "), "{said}");
    assert!(
        said.contains(&dest.display().to_string()) && said.contains("(json, "),
        "{said}"
    );
    let written: Value = serde_json::from_str(&std::fs::read_to_string(&dest).unwrap()).unwrap();
    assert_eq!(written["title"], "Trip");
    assert_eq!(
        written["thread_metadata"],
        json!({"thread_id": "thread-1", "title": "Trip"})
    );
    assert_eq!(
        written["messages"][1],
        json!({"role": "ai", "content": "hello"})
    );
    let history = backend
        .requests()
        .into_iter()
        .find(|request| request.path.ends_with("/history"))
        .unwrap();
    assert_eq!(history.query.as_deref(), Some("include_internal=true"));

    // There now: refused before any request, the file untouched.
    let asked = backend.requests().len();
    let refused = export(
        client(&backend),
        export_to(&dest, Format::Markdown, false),
        None,
    )
    .await
    .unwrap_err();
    assert!(
        refused.ends_with("already exists; add --force to replace it."),
        "{refused}"
    );
    assert_eq!(backend.requests().len(), asked);
    assert!(std::fs::read_to_string(&dest).unwrap().starts_with('{'));
    export(
        client(&backend),
        export_to(&dest, Format::Markdown, true),
        None,
    )
    .await
    .expect("--force replaces it");
    assert!(
        std::fs::read_to_string(&dest)
            .unwrap()
            .starts_with("# Trip")
    );
    assert_eq!(scratch.names(), ["trip.json"], "nothing else left");
}

#[tokio::test]
async fn an_export_whose_history_cannot_be_read_writes_nothing() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::json(404, r#"{"detail": "gone"}"#),
    );
    backend.respond("GET", "/threads", Reply::json(200, r#"{"threads": []}"#));
    let scratch = Scratch::new("export-fail");
    let dest = scratch.0.join("x.json");
    let failed = export(
        client(&backend),
        export_to(&dest, Format::Json, false),
        None,
    )
    .await
    .unwrap_err();
    assert!(
        failed.starts_with("Could not read the thread's history: "),
        "{failed}"
    );
    assert_eq!(scratch.names(), Vec::<String>::new());
}

#[tokio::test]
async fn an_import_reads_the_named_file_and_claims_a_thread_under_its_title() {
    let backend = MockBackend::start();
    backend.respond("POST", "/threads/*/claim", Reply::json(200, "{}"));
    let scratch = Scratch::new("import");
    let file = scratch.0.join("trip.json");
    std::fs::write(
        &file,
        r#"{"title": "Trip", "messages": [{"role": "user", "content": "secret plans"}, {"role": "ai"}]}"#,
    )
    .unwrap();
    let (thread_id, imported, name) = import(
        client(&backend),
        file.to_string_lossy().into_owned(),
        "0000abcd".to_owned(),
        None,
    )
    .await
    .expect("imported");
    assert_eq!(
        (thread_id.as_str(), name.as_str()),
        ("0000abcd", "trip.json")
    );
    assert_eq!((imported.messages, imported.from_user), (2, 1));
    let requests = backend.requests();
    assert_eq!(requests.len(), 1, "one request");
    assert_eq!(requests[0].path, "/threads/0000abcd/claim");
    let body: Value = serde_json::from_slice(&requests[0].body).unwrap();
    assert_eq!(
        body,
        json!({"title": "Trip", "platform": "cli"}),
        "only the title goes"
    );

    let missing = scratch.0.join("nope.json");
    let refused = import(
        client(&backend),
        missing.to_string_lossy().into_owned(),
        "0000abcd".to_owned(),
        None,
    )
    .await
    .unwrap_err();
    assert_eq!(refused, format!("File not found: {}", missing.display()));
    // `~` is the home directory.
    let found = import(
        client(&backend),
        "~/trip.json".to_owned(),
        "0000abce".to_owned(),
        Some(scratch.0.clone()),
    )
    .await;
    assert!(found.is_ok(), "{found:?}");
}

fn download_to(output: &std::path::Path, name: &str, force: bool) -> DownloadRequest {
    DownloadRequest {
        path: "/workspace/out/report.pdf".to_owned(),
        name: name.to_owned(),
        output: Some(format!("{}/", output.display())),
        force,
    }
}

#[tokio::test]
async fn a_download_is_saved_under_a_safe_name_in_the_place_asked() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::raw(200, "application/pdf", b"%PDF-1.7 tiny".to_vec()),
    );
    let scratch = Scratch::new("download");
    let said = download(
        client(&backend),
        download_to(&scratch.0, "../../.profile", false),
        None,
    )
    .await
    .expect("saved");
    assert_eq!(
        scratch.names(),
        ["profile"],
        "one safe component, no dot file"
    );
    assert_eq!(
        std::fs::read(scratch.0.join("profile")).unwrap(),
        b"%PDF-1.7 tiny"
    );
    assert!(
        said.starts_with("Downloaded artifact: profile (13 bytes, application/pdf) to "),
        "{said}"
    );
    let request = backend.requests().pop().unwrap();
    assert_eq!(
        request.query.as_deref(),
        Some("path=%2Fworkspace%2Fout%2Freport.pdf")
    );
    // Not over what is there, unless asked: refused before any request.
    let asked = backend.requests().len();
    let refused = download(
        client(&backend),
        download_to(&scratch.0, "profile", false),
        None,
    )
    .await
    .unwrap_err();
    assert!(refused.contains("already exists; add --force"), "{refused}");
    assert_eq!(backend.requests().len(), asked, "nothing was asked for");
    download(
        client(&backend),
        download_to(&scratch.0, "profile", true),
        None,
    )
    .await
    .expect("--force replaces it");
    assert_eq!(scratch.names(), ["profile"]);
}

#[tokio::test]
async fn a_refused_or_oversized_download_leaves_nothing_behind() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::json(404, r#"{"detail": "File not found"}"#),
    );
    let scratch = Scratch::new("download-fail");
    let refused = download(
        client(&backend),
        download_to(&scratch.0, "report.pdf", false),
        None,
    )
    .await
    .unwrap_err();
    assert!(
        refused.starts_with("Could not download artifact /workspace/out/report.pdf: "),
        "{refused}"
    );
    assert!(refused.contains("404"), "{refused}");
    assert_eq!(scratch.names(), Vec::<String>::new());

    // A body past the cap, with no length announced up front.
    let big = vec![b'x'; usize::try_from(FILE_LIMIT).unwrap() + 1];
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::raw(200, "application/octet-stream", big)
            .chunked(1 << 20, std::time::Duration::ZERO),
    );
    let refused = download(
        client(&backend),
        download_to(&scratch.0, "big.bin", false),
        None,
    )
    .await
    .unwrap_err();
    assert!(refused.contains("larger than 50 MiB"), "{refused}");
    assert_eq!(
        scratch.names(),
        Vec::<String>::new(),
        "the partial file is gone"
    );
}

/// Bytes this thread has written so far, by the kernel's count.
#[cfg(target_os = "linux")]
fn written_by_this_thread() -> u64 {
    std::fs::read_to_string("/proc/thread-self/io")
        .expect("the thread's I/O counters")
        .lines()
        .find_map(|line| line.strip_prefix("wchar:"))
        .and_then(|count| count.trim().parse().ok())
        .expect("a write count")
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn the_files_are_written_off_the_sessions_thread() {
    // The session's loop runs on one thread: a slow disk must not stall
    // its keys and frames. The test's runtime is that one thread too.
    const BIG: usize = 4 << 20;
    const SPARE: u64 = 256 << 10;
    let scratch = Scratch::new("off-thread");
    let backend = MockBackend::start();
    let message = json!({"role": "user", "content": "x".repeat(BIG)});
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::json(
            200,
            json!({"thread_id": "thread-1", "messages": [message]}).to_string(),
        ),
    );
    backend.respond("GET", "/threads", Reply::json(200, r#"{"threads": []}"#));
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::raw(200, "application/octet-stream", vec![b'x'; BIG])
            .chunked(64 << 10, std::time::Duration::ZERO),
    );

    let before = written_by_this_thread();
    let dest = scratch.0.join("big.json");
    export(
        client(&backend),
        export_to(&dest, Format::Json, false),
        None,
    )
    .await
    .expect("exported");
    let by_export = written_by_this_thread() - before;
    assert!(std::fs::metadata(&dest).unwrap().len() > BIG as u64);
    assert!(by_export < SPARE, "the export wrote {by_export} bytes here");

    let before = written_by_this_thread();
    download(
        client(&backend),
        download_to(&scratch.0, "big.bin", false),
        None,
    )
    .await
    .expect("downloaded");
    let by_download = written_by_this_thread() - before;
    assert_eq!(
        std::fs::metadata(scratch.0.join("big.bin")).unwrap().len(),
        BIG as u64
    );
    assert!(
        by_download < SPARE,
        "the download wrote {by_download} bytes here"
    );
}
