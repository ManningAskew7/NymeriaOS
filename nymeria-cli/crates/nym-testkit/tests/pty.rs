//! What a program under test sees of the machine the tests run on.

#![cfg(unix)]

use std::process::Command;
use std::time::Duration;

use nym_testkit::pty::PtySession;

const WAIT: Duration = Duration::from_secs(20);

/// Variables that change what the client draws, runs or connects to.
const READ_BY_THE_CLIENT: [&str; 44] = [
    "ALACRITTY_WINDOW_ID",
    "API_PORT",
    "CLICOLOR_FORCE",
    "COLORTERM",
    "DISPLAY",
    "EDITOR",
    "FORCE_COLOR",
    "GHOSTTY_RESOURCES_DIR",
    "KITTY_WINDOW_ID",
    "KONSOLE_VERSION",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LESS",
    "NO_COLOR",
    "NYMERIA_API_KEY",
    "NYMERIA_API_URL",
    "NYMERIA_CLI_ANIMATION",
    "NYMERIA_CLI_API_KEY",
    "NYMERIA_CLI_CONFIG",
    "NYMERIA_CLI_HELPER",
    "NYMERIA_CLI_SYNC_OUTPUT",
    "NYMERIA_PROJECT_ROOT",
    "NYMERIA_SERVICE_TOKEN",
    "NYM_CLIPBOARD",
    "NYM_DEMO_RESIZE",
    "NYM_DEMO_TICK_MS",
    "NYM_NEARBY_PORT",
    "NYM_PASTE_BURST",
    "NYM_RESIZE",
    "PAGER",
    "SSH_CONNECTION",
    "SSH_TTY",
    "STY",
    "TERM",
    "TERM_PROGRAM",
    "TMUX",
    "VISUAL",
    "VTE_VERSION",
    "WAYLAND_DISPLAY",
    "WEZTERM_PANE",
    "WT_SESSION",
    "XTERM_VERSION",
    "ZELLIJ",
];

#[test]
fn the_developers_own_settings_do_not_reach_the_program() {
    // A test cannot change its own environment: it runs itself again with
    // the variables set, as a developer's shell would have them.
    const NAME: &str = "the_developers_own_settings_do_not_reach_the_program";
    const AGAIN: &str = "TESTKIT_SETTINGS_ARE_SET";
    if std::env::var_os(AGAIN).is_none() {
        let output = Command::new(std::env::current_exe().expect("this program"))
            .args(["--exact", NAME, "--nocapture"])
            .env(AGAIN, "1")
            .envs(READ_BY_THE_CLIENT.map(|name| (name, "the-developers-own")))
            .output()
            .expect("run this test again");
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        return;
    }
    let mut session = PtySession::spawn(
        "/bin/sh",
        &["-c", "env | sort; echo the-end"],
        &[("PAGER", "the-tests-own")],
        300,
        100,
    );
    assert!(session.wait_exit(WAIT));
    let shown = session.emu().all_text();
    let leaked: Vec<&String> = shown
        .iter()
        .filter(|line| line.contains("the-developers-own"))
        .collect();
    assert!(leaked.is_empty(), "{leaked:#?}");
    for expected in ["TERM=xterm-256color", "PAGER=the-tests-own", "the-end"] {
        assert!(
            shown.iter().any(|line| line.trim_end() == expected),
            "no {expected}: {shown:#?}"
        );
    }
}
