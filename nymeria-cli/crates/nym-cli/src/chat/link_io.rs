//! The work behind the connection commands, beside the session loop: a
//! login proven and kept in `cli.json` (only once it is proven), the saved
//! login or this machine's sign-in for `/reconnect`, acting as another
//! user, the launch's thread for a first connection, and `/logout`'s write.
//! The model decides what to ask for; this asks.

use std::path::{Path, PathBuf};

use nym_core::text::sanitize;
use nym_protocol::{Client, is_loopback_url};

use super::loader;
use super::model::{Connected, Link, LinkOutcome, Linked, Opened};
use crate::app::{self, Target};
use crate::args::Args;
use crate::config::{self, CliConfig, Connection, Profile, Source, Sourced};
use crate::connect::{Live, connect};
use crate::local_signin::LocalSignIn;
use crate::login::{self, Place, Refusal, Said, Secret};
use crate::utc;

/// What a connection change starts from: the session as it is.
pub struct Here {
    pub cli_config: Option<PathBuf>,
    pub local: Option<LocalSignIn>,
    pub args: Args,
    /// The session's address and user now, and its token when connected.
    pub place: Place,
    pub token: Option<Secret>,
}

/// How it went, and the connection to use from now on when it held.
pub type Done = (LinkOutcome, Option<(Client, Secret)>);

/// Makes the change `link` asks for.
pub async fn run(link: Link, here: Here) -> Done {
    match link {
        Link::Login {
            place,
            token,
            first,
        } => login(place, token, first, &here).await,
        Link::Reconnect { first } => reconnect(first, &here).await,
        Link::Switch { user_id } => switch(user_id, &here).await,
    }
}

/// `/login`: the token typed, or (on this machine) the saved one, proven at
/// `place`; a short-lived one swapped; then, and only then, saved.
async fn login(place: Place, token: Option<Secret>, first: bool, here: &Here) -> Done {
    let typed = token.is_some();
    let token = match token {
        Some(token) => token,
        None => {
            let saved = here
                .cli_config
                .as_deref()
                .map(CliConfig::load)
                .and_then(|config| config.active().cloned())
                .filter(|profile| !profile.api_key.is_empty());
            match saved {
                Some(profile) => Secret::new(profile.api_key),
                None => {
                    return (
                        LinkOutcome::AskToken {
                            place,
                            refused: None,
                        },
                        None,
                    );
                }
            }
        }
    };
    let live = match login::prove(&place, &token).await {
        Ok(live) => live,
        Err(Refusal::Token { status, detail, .. }) if !typed => {
            let refused = Some((status, detail));
            return (LinkOutcome::AskToken { place, refused }, None);
        }
        Err(refusal) => return (LinkOutcome::Failed(refusal.message().to_owned()), None),
    };
    // A new token is issued only for a login that can be saved: one never
    // saved is never left live.
    let path = here.cli_config.as_deref();
    let swap = path.is_some_and(|path| config::check_writable(path).is_ok());
    let profile = |token: &Secret| Profile {
        api_url: place.api_url.clone(),
        api_key: token.expose().to_owned(),
        user_id: place.user_id.clone(),
    };
    let keep = |token: &Secret| match path {
        Some(path) => config::save_active_profile(path, &profile(token)).map_err(|error| {
            format!("The login could not be saved ({error}), so it lasts for this session.")
        }),
        None => Err(
            "There is no home directory to save the login in, so it lasts for this session."
                .to_owned(),
        ),
    };
    let label = login::token_label();
    let (live, notes) = login::durable(&place, live, &label, utc::now_unix(), swap, keep).await;
    let mut said = vec![(
        format!(
            "Connected to {} as {}.",
            sanitize(&place.api_url),
            sanitize(&place.user_id)
        ),
        false,
    )];
    said.extend(notes);
    finish(place, live, said, first, here).await
}

/// `/reconnect`: the session's own address and token, proven again. With
/// none, or when the backend refuses it (401: revoked, or replaced by a
/// login in another terminal), what a launch would use: the saved login,
/// unless it is the token just refused, then this machine's own sign-in
/// where the launch may use it; the answer says which (D101). A backend
/// that does not answer is no reason to try another token.
async fn reconnect(first: bool, here: &Here) -> Done {
    let mut refused = None;
    if let Some(token) = &here.token {
        let place = here.place.clone();
        match login::prove(&place, token).await {
            Ok(live) => {
                let said = vec![(reconnected(&place), false)];
                return finish(place, live, said, first, here).await;
            }
            Err(Refusal::Token {
                status: 401,
                message,
                ..
            }) => refused = Some((token, message)),
            Err(refusal) => return (LinkOutcome::Failed(refusal.message().to_owned()), None),
        }
    }
    let saved = here.cli_config.as_deref().map(CliConfig::load);
    let profile = saved
        .as_ref()
        .and_then(CliConfig::active)
        .filter(|profile| !profile.api_key.is_empty())
        .filter(|profile| {
            refused
                .as_ref()
                .is_none_or(|(token, _)| profile.api_key != token.expose())
        })
        .cloned();
    let (connection, used) = match profile {
        Some(profile) => (
            Connection {
                api_url: Sourced::new(profile.api_url, Source::Saved),
                token: Some(Sourced::new(profile.api_key, Source::Saved)),
                user_id: Sourced::new(profile.user_id, Source::Saved),
            },
            "the saved login",
        ),
        None => {
            let may_sign_in = here.local.is_some()
                && is_loopback_url(&here.place.api_url)
                && saved.is_none_or(|config| config.local_auto_login);
            if !may_sign_in {
                let text = match refused {
                    Some((_, message)) => {
                        format!("{message} There is no other login to reconnect with.")
                    }
                    None => "No saved connection to reconnect to. Run /login first.".to_owned(),
                };
                return (LinkOutcome::Failed(text), None);
            }
            (
                Connection {
                    api_url: Sourced::new(here.place.api_url.clone(), Source::Default),
                    token: None,
                    user_id: Sourced::new(here.place.user_id.clone(), Source::Default),
                },
                "this machine's sign-in",
            )
        }
    };
    match connect(&connection, here.local.as_ref()).await {
        Err(problem) => {
            let text = match refused {
                Some((_, message)) => format!("{message} Then {used} failed: {}", problem.message),
                None => problem.message,
            };
            (LinkOutcome::Failed(text), None)
        }
        Ok(mut live) => {
            let place = Place {
                api_url: connection.api_url.value,
                user_id: connection.user_id.value,
            };
            let mut said = vec![(reconnected(&place), false)];
            if refused.is_some() {
                let text = format!("The session's token was refused, so {used} was used.");
                said.push((text, true));
            }
            // A sign-in's own note says what it did: part of the answer.
            said.extend(live.warnings.drain(..).map(|warning| (warning, true)));
            finish(place, live, said, first, here).await
        }
    }
}

fn reconnected(place: &Place) -> String {
    format!(
        "Reconnected to {} as {}.",
        sanitize(&place.api_url),
        sanitize(&place.user_id)
    )
}

/// `/account switch`: the session's backend and token, acting as
/// `user_id`. Nothing is saved, as in the Python client.
async fn switch(user_id: String, here: &Here) -> Done {
    let Some(token) = &here.token else {
        let text = "Not connected: /login connects first.";
        return (LinkOutcome::Failed(text.to_owned()), None);
    };
    let place = Place {
        api_url: here.place.api_url.clone(),
        user_id,
    };
    match login::prove(&place, token).await {
        Err(refusal) => {
            let text = format!(
                "Could not switch to {}: {}",
                sanitize(&place.user_id),
                refusal.message()
            );
            (LinkOutcome::Failed(text), None)
        }
        Ok(live) => {
            let display = if live.identity.display_name.is_empty() {
                &place.user_id
            } else {
                &live.identity.display_name
            };
            let said = vec![(
                format!(
                    "Switched account: {} {}",
                    sanitize(&place.user_id),
                    sanitize(display)
                ),
                false,
            )];
            finish(place, live, said, false, here).await
        }
    }
}

/// A proven connection as the model takes it. For the session's first, the
/// thread the launch asked for is read too; one that cannot be read is said,
/// and a new thread is open instead.
async fn finish(place: Place, live: Live, mut said: Vec<Said>, first: bool, here: &Here) -> Done {
    let opened = if first {
        match open_target(&live.client, &here.args).await {
            Ok(opened) => opened,
            Err(reason) => {
                said.push((format!("{reason} A new thread is open instead."), true));
                None
            }
        }
    } else {
        None
    };
    let Live {
        client,
        token,
        identity,
        warnings,
        latency_ms,
        backend_version,
    } = live;
    let connected = Connected {
        identity,
        latency_ms,
        warnings,
        backend_version,
        opened,
    };
    let linked = Linked {
        place,
        connected,
        said,
    };
    (LinkOutcome::Linked(Box::new(linked)), Some((client, token)))
}

async fn open_target(client: &Client, args: &Args) -> Result<Option<Opened>, String> {
    match app::target(client, args).await? {
        Target::New => Ok(None),
        Target::Existing(thread) => loader::open(client, thread).await.map(Some),
    }
}

/// `/logout`'s write: what was removed (`Ok`, the answer) or why nothing
/// changed. The session disconnects only after `Ok`.
pub fn logout(cli_config: Option<&Path>) -> Result<String, String> {
    const AFTER: &str = "Not connected. Run /login to reconnect.";
    let Some(path) = cli_config else {
        return Ok(format!(
            "Logged out. There is no saved login here to remove. {AFTER}"
        ));
    };
    match config::sign_out(path) {
        Ok(Some(profile)) => Ok(format!(
            "Logged out: the saved login for {} as {} was removed. {AFTER}",
            sanitize(&profile.api_url),
            sanitize(&profile.user_id)
        )),
        Ok(None) => Ok(format!("Logged out. No saved login was active. {AFTER}")),
        Err(error) => Err(format!("Not logged out, nothing changed: {error}.")),
    }
}

#[cfg(test)]
mod tests;
