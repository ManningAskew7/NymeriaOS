//! A backend at another address on this machine, for the hint after the one
//! asked for did not answer as it should (D192; the Python client's
//! `suggest_reachable_backend`).
//!
//! The addresses are the user's own settings, never something an answer
//! named, and only ones on this machine. Each is asked for `GET /health`
//! with no token and no user, and of what answers only whether it says it is
//! up is used: whoever has the port, the hint shows none of its text and
//! does not vouch for it.

use std::path::PathBuf;
use std::time::Duration;

use nym_core::text::sanitize;
use nym_protocol::{Client, ClientConfig, is_loopback_url};

use crate::config::{Ambient, CliConfig, DEFAULT_PORT, EnvFiles, URL_VAR, api_port, from_env};
use crate::connect::{Backend, Problem};

/// The conventional port, when it is another one. The tests set it: the
/// machine they run on may have a backend of its own on 8000.
const PORT_VAR: &str = "NYM_NEARBY_PORT";
/// How long one address may take: a listening port on this machine answers
/// at once, and a closed one refuses at once.
const EACH: Duration = Duration::from_millis(750);
/// How long all of them together may take while the session waits or goes
/// on beside the look.
pub const BESIDE: Duration = Duration::from_secs(2);
/// The same for a launch that is over once the look is.
pub const BEFORE_LEAVING: Duration = Duration::from_secs(1);

/// Where else on this machine a backend may be.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Nearby {
    /// From the launch's settings, the likeliest first.
    addresses: Vec<String>,
    /// `cli.json`: the addresses of its saved logins come last.
    cli_config: Option<PathBuf>,
}

impl Nearby {
    pub fn from_settings(
        ambient: &Ambient,
        env_files: &EnvFiles,
        cli_config: Option<PathBuf>,
    ) -> Self {
        let here = |port: &str| format!("http://127.0.0.1:{port}");
        let conventional = ambient.var(PORT_VAR).unwrap_or(DEFAULT_PORT);
        Self {
            addresses: [
                api_port(ambient, env_files).map(|port| here(&port.value)),
                from_env(ambient, env_files, URL_VAR)
                    .map(|url| url.value.trim_end_matches('/').to_owned()),
                Some(here(conventional)),
            ]
            .into_iter()
            .flatten()
            .collect(),
            cli_config,
        }
    }

    /// The first of the addresses where a backend says it is up, for one on
    /// this machine that failed, looked for no longer than `within`.
    /// `in_use`: the session's own, which needs no hint. `None` when `failed`
    /// is on another machine: what runs here has nothing to do with it.
    pub async fn look(
        &self,
        failed: &str,
        in_use: Option<&str>,
        within: Duration,
    ) -> Option<String> {
        if !is_loopback_url(failed) {
            return None;
        }
        let look = async {
            for url in self.candidates(failed, in_use) {
                if up(&url).await {
                    return Some(url);
                }
            }
            None
        };
        tokio::time::timeout(within, look).await.ok().flatten()
    }

    /// The addresses to ask, each once: on this machine, and neither the one
    /// that failed nor the session's own.
    fn candidates(&self, failed: &str, in_use: Option<&str>) -> Vec<String> {
        let mut known = vec![spelling(failed)];
        known.extend(in_use.map(spelling));
        let mut addresses = self.addresses.clone();
        if let Some(path) = &self.cli_config {
            let saved = CliConfig::load(path).profiles.into_values();
            addresses.extend(saved.map(|profile| profile.api_url));
        }
        addresses.retain(|address| {
            let spelling = spelling(address);
            let ask = is_loopback_url(address) && !known.contains(&spelling);
            known.push(spelling);
            ask
        });
        addresses
    }
}

/// Why a launch ends, with the hint under it when a backend answers
/// elsewhere on this machine and the one asked for (`address`) did not
/// answer as it should.
pub async fn last_words(nearby: &Nearby, address: &str, problem: Problem) -> String {
    let mut text = problem.message;
    if problem.backend != Backend::Fine
        && let Some(found) = nearby.look(address, None, BEFORE_LEAVING).await
    {
        text.push('\n');
        text.push_str(&hint_for_a_launch(&found));
    }
    text
}

/// [`hint`] where there is no session to type `/login` in.
fn hint_for_a_launch(address: &str) -> String {
    let address = sanitize(address);
    format!(
        "A backend answers at {address}. If that is the one you meant, pass --api-url {address}."
    )
}

/// The hint for an address [`Nearby::look`] found.
pub fn hint(address: &str) -> String {
    let address = sanitize(address);
    format!(
        "A backend answers at {address}. If that is the one you meant, /login {address} connects \
         to it."
    )
}

/// One spelling for an address: `localhost` and `127.0.0.1` are the same
/// machine.
fn spelling(url: &str) -> String {
    url.trim()
        .trim_end_matches('/')
        .to_ascii_lowercase()
        .replacen("://localhost", "://127.0.0.1", 1)
}

/// Whether a backend at `url` says it is up. Nothing identifies the user to
/// it.
async fn up(url: &str) -> bool {
    let mut config = ClientConfig::new(url);
    config.connect_timeout = EACH / 2;
    config.request_deadline = EACH;
    let Ok(client) = Client::new(config) else {
        return false;
    };
    client.health().await.is_ok_and(|health| health.is_ok())
}

#[cfg(test)]
mod tests;
