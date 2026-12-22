//! `/doctor terminal` and `/doctor api`: what this client found out about
//! the terminal, and how the backend answers. The Python client's
//! `commands/doctor.py` shows other rows (D105). Neither ever shows the token.

use std::time::Duration;

use nym_core::command::Owned;
use nym_core::state::CommandLevel;
use nym_core::text::sanitize;
use nym_protocol::Health;
use nym_term::caps::{Clipboard, ColorDepth, Reflow};

use super::super::clipboard_io::{Order, names};
use super::inspect::{aligned, fenced};
use super::link::running;
use super::{Chat, Effect, Phase, Terminal};
use crate::config::Source;
use crate::connect::Backend;

impl Chat {
    /// `/doctor terminal`: nothing is asked of the terminal, nothing sent.
    pub(super) fn doctor_terminal(
        &mut self,
        args: &str,
        text: &str,
        _now: Duration,
    ) -> Vec<Effect> {
        if !args.is_empty() {
            let output = "Usage: /doctor terminal".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        }
        let output = terminal_report(&self.terminal, self.animation, self.bursts.on());
        self.answer(text, output, CommandLevel::Info)
    }

    /// `/doctor api`: a timed `GET /health`, answered by
    /// [`Self::health_checked`].
    pub(super) fn doctor_api(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if !args.is_empty() {
            let output = "Usage: /doctor api".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        }
        if self.phase != Phase::Ready {
            let mut rows = self.origin_rows();
            rows.push(("Connection", "not connected".to_owned()));
            let output = format!("Backend\n{}", fenced(&aligned(&rows)));
            return self.answer(text, output, CommandLevel::Warning);
        }
        if let Some(effects) = self.local_refused(Owned::DoctorApi, text, now) {
            return effects;
        }
        let mut effects = self.accept(text);
        self.local = Some(running(Owned::DoctorApi, text.trim()));
        effects.push(Effect::Health);
        effects
    }

    /// The address, and where it and the token came from: the setting's or
    /// the file's name, never the token.
    fn origin_rows(&self) -> Vec<(&'static str, String)> {
        let from = |source: &Source| sanitize(&source.to_string()).into_owned();
        vec![
            ("Address", address(&self.api_url)),
            ("Address from", from(&self.origin.address)),
            (
                "Token from",
                self.origin
                    .token
                    .as_ref()
                    .map_or_else(|| "(no token)".to_owned(), from),
            ),
        ]
    }

    /// The health call answered: what it said and how long it took, in
    /// milliseconds, or why it failed and what that says of the backend.
    pub fn health_checked(&mut self, result: Result<(Health, u64), (String, Backend)>) {
        self.failing = match &result {
            Ok((health, _)) => !health.is_ok(),
            Err((_, backend)) => *backend == Backend::Failing,
        };
        let Some(running) = self.local.take() else {
            return;
        };
        let mut rows = self.origin_rows();
        let level = match result {
            Ok((health, took)) => {
                rows.push(("Status", sanitize(&health.status).into_owned()));
                rows.push((
                    "Version",
                    health.version.as_deref().map_or_else(
                        || "(not reported)".to_owned(),
                        |version| sanitize(version).into_owned(),
                    ),
                ));
                rows.push(("Health call", format!("{took} ms")));
                if health.is_ok() {
                    CommandLevel::Success
                } else {
                    CommandLevel::Warning
                }
            }
            Err((reason, _)) => {
                rows.push(("Health call", format!("failed: {reason}")));
                CommandLevel::Error
            }
        };
        if let Some(identity) = &self.identity {
            let mut who = sanitize(&identity.id).into_owned();
            let named: Vec<String> = [&identity.display_name, &identity.role]
                .into_iter()
                .filter(|part| !part.is_empty())
                .map(|part| sanitize(part).into_owned())
                .collect();
            if !named.is_empty() {
                who.push_str(&format!(" ({})", named.join(", ")));
            }
            rows.push(("Token of", who));
        }
        rows.push(("Acting as", sanitize(&self.user_id).into_owned()));
        rows.push((
            "Event feed",
            if self.feed_down { "down" } else { "connected" }.to_owned(),
        ));
        let output = format!("Backend\n{}", fenced(&aligned(&rows)));
        self.show_answer(&running.echo, output, level);
    }
}

/// The route `/copy` takes, in the order it is tried.
fn clipboard_route(terminal: &Terminal) -> String {
    let osc = match terminal.info.clipboard {
        Clipboard::Accepts => "taken by the terminal".to_owned(),
        Clipboard::Tmux => "through tmux".to_owned(),
        Clipboard::Unknown => "sent, not known to arrive".to_owned(),
        Clipboard::Refused(reason) => format!("not sent: {reason}"),
    };
    if terminal.native_first() {
        let programs = names(&terminal.native.tools);
        format!("{programs} if found, else the terminal: {osc}")
    } else if let Order::Terminal(why) = terminal.native.order {
        format!("{osc}; no clipboard program: {why}")
    } else {
        osc
    }
}

/// The address without user information, should it hold any.
fn address(url: &str) -> String {
    let url = sanitize(url);
    match url.split_once("://") {
        Some((scheme, rest)) => {
            let authority_end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
            let (authority, path) = rest.split_at(authority_end);
            let host = authority
                .rsplit_once('@')
                .map_or(authority, |(_, host)| host);
            format!("{scheme}://{host}{path}")
        }
        None => url.into_owned(),
    }
}

/// `/doctor terminal`'s rows. `bursts`: pastes are told apart by their
/// speed.
fn terminal_report(terminal: &Terminal, animation: bool, bursts: bool) -> String {
    let info = &terminal.info;
    let yes = |value: bool| if value { "yes" } else { "no" }.to_owned();
    let rows = [
        (
            "TERM",
            if terminal.term.is_empty() {
                "(not set)".to_owned()
            } else {
                sanitize(&terminal.term).into_owned()
            },
        ),
        (
            "Program",
            terminal.program.unwrap_or("(not named)").to_owned(),
        ),
        (
            "Colors",
            match info.color {
                ColorDepth::None => "none",
                ColorDepth::Ansi16 => "16",
                ColorDepth::Ansi256 => "256",
                ColorDepth::TrueColor => "24-bit",
            }
            .to_owned(),
        ),
        ("Unicode", yes(info.unicode)),
        ("Hyperlinks", yes(info.hyperlinks)),
        ("Synchronized output", yes(info.synchronized_output)),
        ("Clipboard (/copy)", clipboard_route(terminal)),
        (
            "Pastes",
            if bursts {
                "keys faster than typing are one paste"
            } else {
                "marked by the terminal (bracketed paste)"
            }
            .to_owned(),
        ),
        (
            "Narrowed rows",
            match info.reflow {
                Reflow::Rewraps => "re-wrapped",
                Reflow::Truncates => "cut",
            }
            .to_owned(),
        ),
        ("Clears scrollback", yes(info.clears_scrollback)),
        ("Multiplexer", yes(info.multiplexer)),
        ("Over SSH", yes(info.remote)),
        ("Animation", if animation { "on" } else { "off" }.to_owned()),
        (
            "Window",
            format!("{} columns, {} rows", terminal.columns, terminal.rows),
        ),
    ];
    format!("Terminal\n{}", fenced(&aligned(&rows)))
}
