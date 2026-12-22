//! What a start costs (EB2 of the plan): `nym --version` answers within
//! 20 ms and the first frame is drawn within 50 ms, before any network.
//!
//! A loaded machine only ever makes a run slower, so the quickest of many
//! runs is what is measured, and one run inside the bound is proof: these
//! tests fail when no run gets there, which is a start that costs more, not
//! a busy machine. They hold for the unoptimized build, which is several
//! times slower than the one released.
//!
//! What they cannot see, from the machine they were written on: the version
//! took 2.4 ms there, so a start 17 ms longer passes; the first frame took
//! 19 ms with the catalogs a full home keeps (6 ms with none), so one 30 ms
//! later passes. In the released build that frame took 11 ms (4 ms with
//! none).

#![cfg(unix)]

mod support;

use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use nym_testkit::backend::{MockBackend, Reply, corpus_commands_dir};
use serde_json::{Value, json};
use support::{HEALTH, NYM, TOKEN, fresh_home, start};

/// How long a quick enough run is waited for.
const PATIENCE: Duration = Duration::from_secs(20);

/// Runs `once` until it takes less than `bound`; panics with the quickest
/// run when none does.
fn one_run_within(bound: Duration, what: &str, mut once: impl FnMut() -> Duration) {
    let started = Instant::now();
    let mut quickest = Duration::MAX;
    let mut runs = 0;
    while started.elapsed() < PATIENCE || runs < 5 {
        quickest = quickest.min(once());
        runs += 1;
        if quickest < bound {
            return;
        }
    }
    panic!("{what}: the quickest of {runs} runs took {quickest:?}, not under {bound:?}");
}

#[test]
fn the_version_is_printed_within_20_ms() {
    one_run_within(Duration::from_millis(20), "nym --version", || {
        let started = Instant::now();
        let output = Command::new(NYM)
            .arg("--version")
            .env_clear()
            .env("NYM_NEARBY_PORT", "1")
            .stdin(Stdio::null())
            .output()
            .expect("run nym");
        let took = started.elapsed();
        assert!(output.status.success() && output.stdout.starts_with(b"nym "));
        took
    });
}

#[test]
fn the_first_frame_is_drawn_within_50_ms_and_waits_for_no_answer() {
    // The backend takes its time: the frame cannot have waited for it.
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, HEALTH).delay(PATIENCE * 3),
    );
    let url = backend.base_url();
    // What a start reads is not an empty home: the file keeps the catalogs
    // of four backends, and this one's is the last.
    keep_catalogs(&fresh_home("startup"), &url);
    let environment = [
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", TOKEN),
    ];
    one_run_within(Duration::from_millis(50), "the first frame", || {
        let started = Instant::now();
        let session = start("startup", "", &environment, 100, 30);
        while session.emu().count("Connecting to") == 0 {
            assert!(started.elapsed() < support::WAIT, "no frame at all");
            std::thread::sleep(Duration::from_micros(200));
        }
        started.elapsed()
    });
    // It was read, not missed: the panel lists its commands.
    let mut session = start("startup", "", &environment, 100, 30);
    session.wait_for_text("Connecting to", support::WAIT);
    session.send(b"/thread ren");
    session.wait_for_text("/thread rename", support::WAIT);
}

/// Four backends' catalogs of the recorded size in `home`, as the client
/// keeps them.
fn keep_catalogs(home: &Path, url: &str) {
    let recorded = std::fs::read_to_string(corpus_commands_dir().join("catalog-admin.json"))
        .expect("the recorded catalog");
    let commands: Value = serde_json::from_str(&recorded).expect("JSON");
    let kept: Vec<Value> = [
        "http://one.test",
        "http://two.test",
        "http://three.test",
        url,
    ]
    .iter()
    .map(|address| {
        json!({
            "api_url": address,
            "user": "default",
            "identity": "default",
            "backend_version": "0.2.0-beta.8",
            "commands": commands,
        })
    })
    .collect();
    let file = json!({"version": 1, "catalogs": kept});
    std::fs::write(home.join("nym_catalog.json"), file.to_string()).expect("written");
}
