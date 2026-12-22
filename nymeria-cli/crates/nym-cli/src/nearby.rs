//! A backend at another address on this machine, for the hint after the one
//! asked for did not answer as it should (D192; the Python client's
//! `suggest_reachable_backend`).
//!
//! The addresses are the user's own settings, never something an answer
//! named, and only ones on this machine. Each is asked for `GET /health`
//! with no token, no user and no client id, and of what answers only whether
//! it says it is up is used: whoever has the port, the hint shows none of
//! its text and does not vouch for it. Doing what the hint says sends no
//! token there but one given for it or saved for it.

use std::path::PathBuf;
use std::time::Duration;

use nym_core::text::sanitize;
use nym_protocol::{Client, ClientConfig, is_loopback_url};

use crate::config::{
    Ambient, CliConfig, Connection, DEFAULT_PORT, EnvFiles, Source, URL_VAR, api_port, from_env,
    is_port,
};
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
        let conventional = ambient
            .var(PORT_VAR)
            .filter(|port| is_port(port))
            .unwrap_or(DEFAULT_PORT);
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

    /// Whether the token `connection` carries is the saved login's, and that
    /// login is not for `address`.
    fn token_is_for_another(&self, connection: &Connection, address: &str) -> bool {
        let saved = |path| CliConfig::load(path).active().cloned();
        connection
            .token
            .as_ref()
            .is_some_and(|token| token.source == Source::Saved)
            && !self
                .cli_config
                .as_deref()
                .and_then(saved)
                .is_some_and(|profile| same_place(&profile.api_url, address))
    }
}

/// Why a launch with `connection` ends, with the hint under it when a
/// backend answers elsewhere on this machine and the one asked for did not
/// answer as it should.
pub async fn last_words(nearby: &Nearby, connection: &Connection, problem: Problem) -> String {
    let mut text = problem.message;
    let asked = &connection.api_url.value;
    if problem.backend != Backend::Fine
        && let Some(found) = nearby.look(asked, None, BEFORE_LEAVING).await
    {
        text.push('\n');
        text.push_str(&hint_for_a_launch(
            &found,
            nearby.token_is_for_another(connection, &found),
        ));
    }
    text
}

/// [`hint`] where there is no session to type `/login` in. A launch sends
/// the saved token to the address it is given (the parity matrix's CN04), so
/// with one saved for another address (`needs_token`) the hint asks for a
/// token along with it.
fn hint_for_a_launch(address: &str, needs_token: bool) -> String {
    let address = sanitize(address);
    let token = if needs_token {
        " and a token for it with --api-key (the saved login is for another address)"
    } else {
        ""
    };
    format!(
        "A backend answers at {address}. If that is the one you meant, pass --api-url \
         {address}{token}."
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

/// Whether two addresses name one backend, as far as their text can say:
/// one scheme, machine, port and path. The rule for every comparison of two
/// addresses, since it decides where a saved token goes unasked.
pub fn same_place(one: &str, other: &str) -> bool {
    spelling(one) == spelling(other)
}

/// One spelling for an address: the scheme and the host in lower case, a
/// host called `localhost` as `127.0.0.1` (the same machine), the path as
/// it is but for a trailing slash.
fn spelling(url: &str) -> String {
    let url = url.trim().trim_end_matches('/');
    let Some((scheme, rest)) = url.split_once("://") else {
        return url.to_owned();
    };
    let (host, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    let (name, port) = host.split_at(host.find(':').unwrap_or(host.len()));
    let name = if name.eq_ignore_ascii_case("localhost") {
        "127.0.0.1"
    } else {
        name
    };
    format!("{scheme}://{name}{port}").to_ascii_lowercase() + path
}

/// Whether a backend at `url` says it is up. Nothing identifies the user or
/// this session to it.
async fn up(url: &str) -> bool {
    let mut config = ClientConfig::new(url);
    config.connect_timeout = EACH / 2;
    config.request_deadline = EACH;
    let Ok(client) = Client::anonymous(config) else {
        return false;
    };
    client.health().await.is_ok_and(|health| health.is_ok())
}

#[cfg(test)]
mod tests;
