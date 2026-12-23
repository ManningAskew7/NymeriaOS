//! The work behind the connection commands, beside the session loop: a
//! login proven and kept in `cli.json` (only once it is proven), for
//! `/reconnect` the session's own token proven again, else the saved login
//! or this machine's sign-in (D101), acting as another user, the launch's
//! thread for a first connection, and `/logout`'s write. The model decides
//! what to ask for; this asks.

use std::path::{Path, PathBuf};

use nym_core::text::{one_line, sanitize};
use nym_protocol::{Client, is_loopback_url, shown_address};

use super::loader::{self, Opening};
use super::model::{Link, LinkOutcome, Linked, NOT_CONNECTED};
use crate::args::Args;
use crate::config::{self, CliConfig, Connection, DEFAULT_USER, Profile, Source, Sourced};
use crate::connect::{Backend, Live, connect};
use crate::local_signin::LocalSignIn;
use crate::login::{self, Place, Refusal, Said, Secret};
use crate::nearby::{self, Nearby};
use crate::utc;

/// What a connection change starts from: the session as it is.
pub struct Here {
    pub cli_config: Option<PathBuf>,
    pub local: Option<LocalSignIn>,
    pub nearby: Nearby,
    pub args: Args,
    /// The session's address and user now, where the address came from, and
    /// its token when connected.
    pub place: Place,
    pub address_from: Source,
    pub token: Option<Sourced<Secret>>,
    /// Who the session is signed in as while it has a thread open. The same
    /// place and user keep that thread.
    pub open_as: Option<String>,
}

impl Here {
    /// `message`, with the hint at a backend elsewhere on this machine when
    /// `failed` is here and did not answer as it should.
    async fn failed(&self, failed: &str, message: String) -> Done {
        // The session's own backend is no news to it.
        let in_use = self.token.as_ref().map(|_| self.place.api_url.as_str());
        let text = match self.nearby.look(failed, in_use, nearby::BESIDE).await {
            Some(address) => format!("{message} {}", nearby::hint(&address)),
            None => message,
        };
        (LinkOutcome::Failed(text), None)
    }
}

/// How it went, and the connection to use from now on when it held.
pub type Done = (LinkOutcome, Option<(Client, Sourced<Secret>)>);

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

/// `/login`: the token typed, proven at the address `asked` for, or (on this
/// machine) the one saved for this very place, proven at the address it was
/// saved for, however `asked` spells it; a short-lived one swapped; then,
/// and only then, saved. A token saved for another address is never tried
/// here: with none for this one, the answer is to ask for it, and nothing
/// has been sent.
async fn login(asked: Place, token: Option<Secret>, first: bool, here: &Here) -> Done {
    let typed = token.is_some();
    let mut place = asked.clone();
    let token = match token {
        Some(token) => Sourced::new(token, Source::Login),
        None => {
            let saved = here
                .cli_config
                .as_deref()
                .map(CliConfig::load)
                .and_then(|config| config.active().cloned())
                .filter(|profile| !profile.api_key.is_empty())
                .filter(|profile| nearby::same_place(&profile.api_url, &place.api_url));
            match saved {
                Some(profile) => {
                    place.api_url = profile.api_url;
                    Sourced::new(Secret::new(profile.api_key), Source::Saved)
                }
                None => {
                    return (
                        LinkOutcome::AskToken {
                            place: asked,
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
        // The token is good and may not act as this user: another would be
        // refused the same.
        Err(Refusal::Token {
            status: 403,
            message,
            ..
        }) if place.user_id != DEFAULT_USER => {
            let text = format!(
                "{message} To use the token's own account, run /login {} --user-id default.",
                one_line(&place.api_url)
            );
            return (LinkOutcome::Failed(text), None);
        }
        Err(Refusal::Token { status, detail, .. }) if !typed => {
            let refused = Some((status, detail));
            let place = asked;
            return (LinkOutcome::AskToken { place, refused }, None);
        }
        Err(Refusal::Unreachable(message)) => return here.failed(&place.api_url, message).await,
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
            one_line(&place.api_url),
            sanitize(&place.user_id)
        ),
        false,
    )];
    said.extend(notes);
    finish(place, Source::Login, live, said, first, here).await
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
                let from = here.address_from.clone();
                return finish(place, from, live, said, first, here).await;
            }
            Err(Refusal::Token {
                status: 401,
                message,
                ..
            }) => refused = Some((&token.value, message)),
            Err(Refusal::Unreachable(message)) => {
                return here.failed(&place.api_url, message).await;
            }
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
                    None => "There is no saved login to reconnect with. Run /login.".to_owned(),
                };
                return (LinkOutcome::Failed(text), None);
            }
            (
                Connection {
                    api_url: Sourced::new(here.place.api_url.clone(), here.address_from.clone()),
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
            if problem.backend == Backend::Fine {
                (LinkOutcome::Failed(text), None)
            } else {
                here.failed(&connection.api_url.value, text).await
            }
        }
        Ok(mut live) => {
            let address = live.address(&connection.api_url);
            let place = Place {
                api_url: address.value,
                user_id: connection.user_id.value,
            };
            let from = address.source;
            let mut said = vec![(reconnected(&place), false)];
            if refused.is_some() {
                let text = format!("The session's token was refused, so {used} was used.");
                said.push((text, true));
            }
            // A sign-in's own note says what it did: part of the answer.
            said.extend(live.warnings.drain(..).map(|warning| (warning, true)));
            finish(place, from, live, said, first, here).await
        }
    }
}

fn reconnected(place: &Place) -> String {
    format!(
        "Reconnected to {} as {}.",
        one_line(&place.api_url),
        sanitize(&place.user_id)
    )
}

/// `/account switch`: the session's backend and token, acting as
/// `user_id`. Nothing is saved, as in the Python client.
async fn switch(user_id: String, here: &Here) -> Done {
    let Some(token) = &here.token else {
        return (LinkOutcome::Failed(NOT_CONNECTED.to_owned()), None);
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
            let mut now = format!("Now acting as {}", sanitize(&place.user_id));
            let display = sanitize(&live.identity.display_name);
            if !display.trim().is_empty() {
                now.push_str(&format!(" ({})", display.trim()));
            }
            now.push('.');
            let said = vec![(now, false)];
            let from = here.address_from.clone();
            finish(place, from, live, said, false, here).await
        }
    }
}

/// A proven connection as the model takes it. For the session's first, the
/// thread the launch asked for is read too; one that cannot be read is said,
/// and a new thread is open instead.
async fn finish(
    place: Place,
    address_from: Source,
    live: Live,
    mut said: Vec<Said>,
    first: bool,
    here: &Here,
) -> Done {
    let stays = here.open_as.as_ref() == Some(&live.identity.id)
        && nearby::same_place(&here.place.api_url, &place.api_url);
    let opening = match (first, stays) {
        (true, _) => Opening::Asked(&here.args),
        (false, true) => Opening::Kept,
        (false, false) => Opening::New,
    };
    let mut settled = loader::settle(live, address_from, opening).await;
    if let Some(reason) = settled.unopened {
        said.push((format!("{reason} A new thread is open instead."), true));
        settled.connected.account = loader::read_account(&settled.client).await;
    }
    let linked = Linked {
        place,
        connected: settled.connected,
        said,
    };
    (
        LinkOutcome::Linked(Box::new(linked)),
        Some((settled.client, settled.token)),
    )
}

/// `/logout`'s write: what was removed (`Ok`, the answer) or why nothing
/// changed. The session disconnects only after `Ok`.
pub fn logout(cli_config: Option<&Path>) -> Result<String, String> {
    const AFTER: &str = "Run /login to connect again.";
    let Some(path) = cli_config else {
        return Ok(format!(
            "Logged out. There is no saved login here to remove. {AFTER}"
        ));
    };
    match config::sign_out(path) {
        Ok(Some(profile)) => Ok(format!(
            "Logged out: the saved login for {} as {} was removed. {AFTER}",
            one_line(&shown_address(&profile.api_url)),
            sanitize(&profile.user_id)
        )),
        Ok(None) => Ok(format!("Logged out. No saved login was active. {AFTER}")),
        Err(error) => Err(format!("Not logged out, nothing changed: {error}.")),
    }
}

#[cfg(test)]
mod tests;
