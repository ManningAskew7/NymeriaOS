//! The settings file's path, which a variable gives as it likes, takes one
//! line of the session's answer: a line break in it would make the rest of
//! it look like a line of the client's own.

#![cfg(unix)]

mod support;

use nym_testkit::backend::MockBackend;
use support::{READY, TOKEN, WAIT, fresh_home, leave, serve, start};

#[test]
fn the_settings_file_is_named_on_one_line() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let test = "config-line-break";
    let config = fresh_home(test).join("a\nb").join("cli.json");
    let mut session = start(
        test,
        "",
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
            ("NYMERIA_CLI_CONFIG", config.to_str().expect("a UTF-8 path")),
        ],
        240,
        30,
    );
    session.wait_for_text(READY, WAIT);
    session.send(b"/theme\r");
    session.wait_for_text(&format!("{test}/a b/cli.json"), WAIT);
    leave(session);
}
