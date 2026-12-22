//! A backend that is up and takes any token, for the unit tests that
//! connect to one.

use nym_testkit::backend::{MockBackend, Reply};

pub const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.8"}"#;
pub const ME: &str =
    r#"{"id": "sam", "email": "sam@example.com", "display_name": "Sam", "role": "admin"}"#;

pub fn backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    backend
}
