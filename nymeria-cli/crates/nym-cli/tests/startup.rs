//! What a start costs (EB2 of the plan): `nym --version` answers within
//! 20 ms and the first frame is drawn within 50 ms, before any network.
//!
//! A loaded machine only ever makes a run slower, so the quickest of many
//! runs is what is measured, and one run inside the bound is proof: these
//! tests fail when no run gets there, which is a start that costs more, not
//! a busy machine. They hold for the unoptimized build, which is several
//! times slower than the one released.

#![cfg(unix)]

mod support;

use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use nym_testkit::backend::{MockBackend, Reply};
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
    fresh_home("startup");
    one_run_within(Duration::from_millis(50), "the first frame", || {
        let started = Instant::now();
        let session = start(
            "startup",
            "",
            &[("NYMERIA_API_URL", &url), ("NYMERIA_CLI_API_KEY", TOKEN)],
            100,
            30,
        );
        while session.emu().count("Connecting to") == 0 {
            assert!(started.elapsed() < support::WAIT, "no frame at all");
            std::thread::sleep(Duration::from_micros(200));
        }
        started.elapsed()
    });
}
