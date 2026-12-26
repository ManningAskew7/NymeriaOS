//! What `/login` and `/account switch` ask of a backend: proving a token at
//! an address, acting as a user, and swapping a short-lived token for a
//! long-lived one before it is saved (the Python client's
//! `commands/connection.py` `_connect_and_save` and `_durable_credential`).
//! Also [`Secret`], the type a token travels in: its `Debug` never shows it,
//! and it has no `Display`, so no notice, error or log line can carry one.

use nym_core::text::{one_line, sanitize, sentence};
use nym_protocol::{Client, ClientConfig, Error, IssuedToken, Rejection, TokenInfo};
use sha2::{Digest, Sha256};

use crate::config::{DEFAULT_USER, Sourced};
use crate::connect::{Live, version_warnings};
use crate::utc::{self, Civil};

/// A token expiring this soon (seconds) is swapped before it is saved: the
/// first-run bootstrap token lives 24 hours, personal tokens months.
const SHORT_LIVED: i64 = 7 * 86_400;
/// The label a token issued for this client carries, before the host name.
const LABEL_PREFIX: &str = "nymeria-cli";

/// A token. Compared and cloned, never shown.
#[derive(Clone, Default, PartialEq, Eq)]
pub struct Secret(String);

impl Secret {
    pub const fn new(token: String) -> Self {
        Self(token)
    }

    /// The token itself, for the one place that sends or saves it.
    pub fn expose(&self) -> &str {
        &self.0
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

impl std::fmt::Debug for Secret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Secret(<hidden>)")
    }
}

/// Where a session connects, and the user it acts as (`default`: the
/// token's own).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Place {
    pub api_url: String,
    pub user_id: String,
}

/// Why a token could not be proven.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Refusal {
    /// The backend did not answer as a Nymeria backend: another token
    /// cannot help.
    Unreachable(String),
    /// The backend refused the token (or the user it acts as).
    Token {
        status: u16,
        /// The backend's reason, cleaned.
        detail: String,
        message: String,
    },
}

impl Refusal {
    pub fn message(&self) -> &str {
        match self {
            Self::Unreachable(message) | Self::Token { message, .. } => message,
        }
    }
}

/// A line for the transcript, and whether it warns.
pub type Said = (String, bool);

/// Proves `token` at `place`: the backend answers `GET /health` as a ready
/// Nymeria backend, asked with no token and no user, and only then `GET /me`
/// accepts the token (acting as the place's user unless that is `default`).
/// Nothing else is sent.
pub async fn prove(place: &Place, token: &Sourced<Secret>) -> Result<Live, Refusal> {
    let url = one_line(&place.api_url);
    let unusable = |error| Refusal::Unreachable(sentence(&format!("Cannot use {url}: {error}")));
    let mut config = ClientConfig::new(place.api_url.clone());
    config.token = Some(token.value.expose().to_owned());
    if place.user_id != DEFAULT_USER {
        config.act_as = Some(place.user_id.clone());
    }
    let stranger = Client::anonymous(config.clone()).map_err(unusable)?;
    let client = Client::new(config).map_err(unusable)?;
    let asked = std::time::Instant::now();
    let health = stranger
        .health()
        .await
        .map_err(|error| Refusal::Unreachable(no_answer(&url, &error)))?;
    let latency_ms = u64::try_from(asked.elapsed().as_millis()).unwrap_or(u64::MAX);
    if !health.is_ok() {
        return Err(Refusal::Unreachable(if health.status.trim().is_empty() {
            format!("{url} answered, but not as a Nymeria backend.")
        } else {
            format!(
                "{url} is not ready yet (status {}).",
                sanitize(&health.status)
            )
        }));
    }
    let identity = match client.me().await {
        Ok(identity) => identity,
        // 404: the user acted as is not there, as the Python client's
        // `_is_auth_error` reads it. Another token or user can help.
        Err(Error::Rejected(rejection)) if rejection.is_auth() || rejection.status == 404 => {
            let user = sanitize(&place.user_id);
            return Err(Refusal::Token {
                status: rejection.status,
                detail: sanitize(&rejection.message).into_owned(),
                message: if rejection.status == 403 && place.user_id != DEFAULT_USER {
                    may_not_act_as(&url, &user, &rejection)
                } else {
                    format!("{url} refused the token for {user}: {rejection}")
                },
            });
        }
        Err(error) => {
            return Err(Refusal::Unreachable(format!(
                "Could not check the token at {url}: {}",
                sentence(&error.to_string())
            )));
        }
    };
    Ok(Live {
        client,
        token: token.clone(),
        identity,
        warnings: version_warnings(&health),
        latency_ms,
        backend_version: health.version.unwrap_or_default(),
        saved_at: None,
    })
}

/// The backend's answer to acting as `user` with a token that may not. It
/// gives a 403 at `/me` for one thing only (`triggers/api.py`
/// `resolve_authenticated_user`): a valid token that is not an admin's,
/// acting as somebody else. Another token for the same account would be
/// refused the same. `api_url` and `user` are clean.
pub fn may_not_act_as(api_url: &str, user: &str, rejection: &Rejection) -> String {
    format!(
        "{api_url} does not let this token act as {user}: {} Acting as somebody else takes an \
         admin's token.",
        sentence(&rejection.to_string())
    )
}

/// The label a token this client has issued carries: `nymeria-cli <host>`.
pub fn token_label() -> String {
    format!("{LABEL_PREFIX} {}", host_name())
}

/// This machine's name: `HOSTNAME` or `COMPUTERNAME` where one is set, else
/// what the system calls itself, which is what Python's `socket.gethostname`
/// gives.
fn host_name() -> String {
    let from_env = ["HOSTNAME", "COMPUTERNAME"]
        .iter()
        .find_map(|name| std::env::var(name).ok());
    from_env
        .or_else(system_name)
        .map(|name| sanitize(name.trim()).into_owned())
        .filter(|name| !name.is_empty())
        .unwrap_or_else(|| "unknown-host".to_owned())
}

#[cfg(unix)]
fn system_name() -> Option<String> {
    let name = rustix::system::uname();
    Some(name.nodename().to_string_lossy().into_owned())
}

/// Windows always sets `COMPUTERNAME`.
#[cfg(not(unix))]
fn system_name() -> Option<String> {
    None
}

/// Settles which token a proven login keeps, and keeps it with `keep` (the
/// save; its error is the sentence to show). The typed token is kept when
/// it lives long, or when `swap` is false (the login cannot be saved, so a
/// new token would be left live and unsaved). One expiring within seven
/// days, or whose expiry cannot be read, is swapped for a new token
/// (`label`) proven at `place`, kept instead. The exchange runs as the
/// token's owner, never acting as another user. Any step failing keeps the
/// typed token, with Python's warning. A token issued on the way is either
/// kept or revoked: if keeping it fails, the typed token lasts for the
/// session. Returns the connection to use and what to say about it.
pub async fn durable(
    place: &Place,
    live: Live,
    label: &str,
    now: i64,
    swap: bool,
    keep: impl FnOnce(&Secret) -> Result<(), String>,
) -> (Live, Vec<Said>) {
    let exchanged = if swap {
        exchange(place, &live, label, now).await
    } else {
        Exchanged::Kept(None)
    };
    match exchanged {
        Exchanged::Kept(note) => {
            let mut said: Vec<Said> = note.into_iter().collect();
            if let Err(why) = keep(&live.token.value) {
                said.push((why, true));
            }
            (live, said)
        }
        Exchanged::Issued(issued) => {
            let Issued {
                durable,
                owner,
                prefix,
                note,
            } = *issued;
            match keep(&durable.token.value) {
                Ok(()) => (durable, vec![(note, false)]),
                Err(why) => {
                    let after = if owner.revoke_token(&prefix).await.is_ok() {
                        "The long-lived token created for it was revoked.".to_owned()
                    } else {
                        format!(
                            "A long-lived token (label {label}) was created for it and could not \
                             be revoked: run /account tokens revoke {prefix}."
                        )
                    };
                    (live, vec![(format!("{why} {after}"), true)])
                }
            }
        }
    }
}

/// How the exchange went: the typed token stays (with a warning when the
/// exchange failed), or a new one was issued and proven.
enum Exchanged {
    Kept(Option<Said>),
    Issued(Box<Issued>),
}

/// A token issued and proven, not yet kept: revoked with `owner` by
/// `prefix` if it cannot be.
struct Issued {
    durable: Live,
    owner: Client,
    prefix: String,
    /// What to say once it is kept.
    note: String,
}

async fn exchange(place: &Place, live: &Live, label: &str, now: i64) -> Exchanged {
    let mut config = ClientConfig::new(place.api_url.clone());
    config.token = Some(live.token.value.expose().to_owned());
    let owner = match Client::new(config) {
        Ok(owner) => owner,
        Err(error) => return Exchanged::Kept(Some(not_swapped(&describe(&error)))),
    };
    let record = match owner.my_tokens().await {
        Ok(records) => own_record(&records, live.token.value.expose()).cloned(),
        Err(error) => return Exchanged::Kept(Some(not_swapped(&describe(&error)))),
    };
    let Some(record) = record else {
        return Exchanged::Kept(Some(not_swapped(
            "this token is missing from the account's token list",
        )));
    };
    let expires = utc::parse_iso(&record.expires_at);
    if expires.is_some_and(|at| at - now > SHORT_LIVED) {
        return Exchanged::Kept(None);
    }
    let issued = match owner.issue_token(label).await {
        Ok(issued) => issued,
        Err(error) => return Exchanged::Kept(Some(not_swapped(&describe(&error)))),
    };
    let prefix = issued_prefix(&issued);
    // Issued for the token given, so it is named by where that came from.
    let raw = Sourced::new(
        Secret::new(issued.raw_token.trim().to_owned()),
        live.token.source.clone(),
    );
    let failure = if raw.value.is_empty() {
        "the token exchange returned no token".to_owned()
    } else {
        match prove(place, &raw).await {
            Ok(durable) => {
                let when = expires.map_or_else(
                    || "has no expiry date nym can read".to_owned(),
                    |at| {
                        let at = Civil::from_unix(at);
                        format!(
                            "expires {} {:02}:{:02} UTC",
                            at.date("-"),
                            at.hour,
                            at.minute
                        )
                    },
                );
                let note = format!(
                    "The token you entered {when}, so a long-lived one (label {label}) was \
                     created and saved in its place."
                );
                return Exchanged::Issued(Box::new(Issued {
                    durable,
                    owner,
                    prefix,
                    note,
                }));
            }
            Err(refusal) => refusal.message().to_owned(),
        }
    };
    // Best effort: the warning about the token kept is what matters.
    let _ = owner.revoke_token(&prefix).await;
    Exchanged::Kept(Some(not_swapped(&failure)))
}

fn not_swapped(why: &str) -> Said {
    (
        format!(
            "Could not swap this token for a long-lived one ({why}). If it is the 24-hour \
             bootstrap token it will stop working when it expires: run /account tokens issue \
             now, then /login again with the new token."
        ),
        true,
    )
}

/// One short clause for why the exchange did not happen, as Python's
/// `_describe_exception`: a status, else the error's first line.
fn describe(error: &Error) -> String {
    match error {
        Error::Rejected(rejection) => format!("HTTP {}", rejection.status),
        other => other
            .to_string()
            .lines()
            .next()
            .unwrap_or_default()
            .to_owned(),
    }
}

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// The record of `token` in a `GET /me/tokens` listing: the one whose hash
/// prefix the token's sha256 starts with.
fn own_record<'a>(records: &'a [TokenInfo], token: &str) -> Option<&'a TokenInfo> {
    let digest = sha256_hex(token);
    records.iter().find(|record| {
        !record.token_hash_prefix.is_empty() && digest.starts_with(&record.token_hash_prefix)
    })
}

/// How the backend addresses an issued token: the prefix it reported, else
/// the whole hash (a valid prefix of itself).
fn issued_prefix(issued: &IssuedToken) -> String {
    let prefix = issued.metadata.token_hash_prefix.trim();
    if prefix.is_empty() {
        sha256_hex(issued.raw_token.trim())
    } else {
        prefix.to_owned()
    }
}

/// Why a request of a connected session failed, to follow a colon. A 401
/// says that the token is what the backend refused, and what to do about it
/// (Python's `token_rejected_message`); no connection names the address;
/// anything else is the error's own words. Never the token.
pub fn request_failed(api_url: &str, error: &Error) -> String {
    let api_url = one_line(api_url);
    match error {
        Error::Rejected(rejection) if rejection.status == 401 => format!(
            "{api_url} refused the token ({rejection}): it has probably expired or been revoked. \
             Run /login in nym with a new one (create one with `nymeria users issue-token \
             <user-id>` on the host)."
        ),
        Error::Unreachable(reason) => {
            format!("nothing answers at {api_url} ({})", sanitize(reason))
        }
        _ => error.to_string(),
    }
}

/// The sentence for an address whose health check got no answer. `place`:
/// the address as shown, with what set it where that helps.
pub fn no_answer(place: &str, error: &Error) -> String {
    match error {
        Error::Unreachable(reason) => {
            sentence(&format!("Nothing answers at {place}: {}", sanitize(reason)))
        }
        _ => sentence(&format!("Could not connect to {place}: {error}")),
    }
}

/// Why `/login` asks for a token after trying the saved one (Python's
/// `saved_token_refused_reason`). Never the token.
pub fn saved_token_refused(api_url: &str, status: u16, detail: &str, user_id: &str) -> String {
    let reason = if detail.is_empty() {
        String::new()
    } else {
        format!(" ({detail})")
    };
    match status {
        401 => format!(
            "{api_url} refused the saved token{reason}: it has probably expired or been revoked. \
             Paste a new one (create one with `nymeria users issue-token {user_id}` on the host)."
        ),
        _ if detail.is_empty() => {
            format!("{api_url} refused the saved token (HTTP {status}).")
        }
        _ => format!("{api_url} refused the saved token (HTTP {status}: {detail})."),
    }
}

/// The sentence a cancelled `/login` adds after the saved token was refused
/// (Python's `saved_token_refused_cancel_note`).
pub fn saved_token_cancel_note(api_url: &str, status: u16, user_id: &str) -> String {
    if status == 401 {
        format!(
            "The saved token is refused by {api_url}: create a new one with `nymeria users \
             issue-token {user_id}` on the host."
        )
    } else {
        format!("The saved token is refused by {api_url} (HTTP {status}).")
    }
}

#[cfg(test)]
mod tests;
