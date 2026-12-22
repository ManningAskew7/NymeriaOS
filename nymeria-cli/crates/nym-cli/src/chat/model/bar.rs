//! What the status bar says: the notice (and how long one shows), the
//! connection, what the turn on screen is doing, and when the bar next
//! changes by itself.

use std::time::Duration;

use nym_core::state::{CommandExchange, Entry, MessageStatus, Phase as ReplyPhase, TurnStatus};
use nym_core::text::sanitize;
use nym_render::status::{
    Activity, ActivityPhase, Connection as LinkState, NoticeLevel, StatusNotice, notice_is_cut,
};

use super::{Chat, Phase};

/// How long a status notice shows.
pub(super) const NOTICE_TTL: Duration = Duration::from_secs(6);

/// The spinner's frame time, and how often a busy bar is repainted.
pub const SPINNER_TICK: Duration = Duration::from_millis(100);

/// How often a busy bar is repainted with animation off: its elapsed time
/// shows whole seconds.
const SECOND_TICK: Duration = Duration::from_secs(1);

/// A reply that has streamed text and then gone quiet this long is
/// finishing up; one still waiting for its first output this long, on a
/// model call that does not reason, is composing a tool call.
const QUIET_TYPING: Duration = Duration::from_millis(1500);
const QUIET_PROCESSING: Duration = Duration::from_millis(1000);

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct TimedNotice {
    pub(super) notice: StatusNotice,
    /// `None`: until something replaces or clears it.
    pub(super) until: Option<Duration>,
}

impl Chat {
    /// The notice for the status bar, if one is showing.
    pub fn notice(&self, now: Duration) -> Option<StatusNotice> {
        if let Some(timed) = &self.notice
            && timed.until.is_none_or(|until| now < until)
        {
            return Some(timed.notice.clone());
        }
        if let Some(out) = &self.command_out {
            // The command's words only: an argument may be a secret.
            let waiting = self.commands.len();
            return Some(info(&if waiting == 0 {
                format!("Running {}...", out.words)
            } else {
                format!("Running {} ({waiting} more waiting)...", out.words)
            }));
        }
        if let Some(running) = self.linking.as_ref().or(self.local.as_ref()) {
            return Some(info(&format!("Running {}...", running.words)));
        }
        match self.phase {
            Phase::Connecting => Some(info(&format!("Connecting to {}...", self.api_url))),
            Phase::Waiting => Some(StatusNotice {
                level: NoticeLevel::Warning,
                ..info("Waiting for the backend")
            }),
            Phase::Stuck | Phase::Ready | Phase::SignedOut => None,
        }
    }

    pub fn connection(&self) -> LinkState {
        match self.phase {
            Phase::Connecting => LinkState::Unknown,
            Phase::SignedOut => LinkState::Disconnected,
            // It answers, and not as it should (D191).
            _ if self.failing => LinkState::Error,
            Phase::Waiting | Phase::Stuck => LinkState::Disconnected,
            Phase::Ready if self.feed_down => LinkState::Disconnected,
            Phase::Ready => LinkState::Ok {
                latency_ms: self.latency_ms,
            },
        }
    }

    /// What the activity segment says.
    pub fn activity(&self, now: Duration) -> Activity {
        if !self.running() {
            return Activity::Ready;
        }
        let since = self.session.turn.started_at.unwrap_or(now);
        let working = |phase, detail: String| Activity::Working {
            phase,
            elapsed: now.saturating_sub(since),
            detail,
        };
        if self.session.turn.status == TurnStatus::Queued {
            let holder = self
                .session
                .turn
                .queue
                .as_ref()
                .map(|queue| queue.holder.as_str())
                .filter(|holder| !holder.is_empty());
            return working(
                ActivityPhase::Waiting,
                format!("for {}", holder.unwrap_or("another turn")),
            );
        }
        if let Some(message) = &self.session.turn.compacting {
            // The server's stock message only repeats the label beside it.
            let stock = message.trim().to_lowercase().starts_with("compacting");
            let detail = if stock { "" } else { message };
            return working(ActivityPhase::Compacting, detail.to_owned());
        }
        let reply = self
            .session
            .segment()
            .iter()
            .rev()
            .find_map(|entry| match entry {
                Entry::Assistant(message) => Some(message),
                _ => None,
            });
        let Some(reply) = reply.filter(|reply| reply.status == MessageStatus::Streaming) else {
            return Activity::Busy;
        };
        let quiet = now.saturating_sub(reply.phase_since);
        let phase = match reply.phase {
            ReplyPhase::Typing if quiet >= QUIET_TYPING => ActivityPhase::Finalizing,
            ReplyPhase::Processing if quiet >= QUIET_PROCESSING && !reply.reasoning_call => {
                ActivityPhase::Formulating
            }
            ReplyPhase::Processing => ActivityPhase::Processing,
            ReplyPhase::Thinking => ActivityPhase::Thinking,
            ReplyPhase::Typing => ActivityPhase::Typing,
            ReplyPhase::Formulating => ActivityPhase::Formulating,
            ReplyPhase::Waiting => ActivityPhase::Waiting,
            ReplyPhase::ProcessingResults => ActivityPhase::ProcessingResults,
        };
        working(phase, String::new())
    }

    /// Whether the bar animates a spinner.
    pub fn animates(&self) -> bool {
        self.animation && self.running()
    }

    /// The next moment the screen changes without anything happening: a held
    /// Escape runs out, a paste goes quiet, a notice expires, a busy bar's
    /// time advances. `None` when the session is at rest, so an idle client
    /// wakes for nothing.
    pub fn deadline(&self, now: Duration) -> Option<Duration> {
        let notice = self
            .notice
            .as_ref()
            .and_then(|timed| timed.until)
            .filter(|until| *until > now);
        let unseen = (self.notice.is_none() && !self.unseen.is_empty()).then_some(now);
        let busy = self.running().then(|| {
            now + if self.animation {
                SPINNER_TICK
            } else {
                SECOND_TICK
            }
        });
        [
            self.escape.deadline(),
            self.bursts.deadline(),
            notice,
            unseen,
            busy,
        ]
        .into_iter()
        .flatten()
        .min()
    }

    pub(super) fn say(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Info, now);
    }

    pub(super) fn warn(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Warning, now);
    }

    /// Says it in the bar; one the bar cuts is also written to the
    /// transcript.
    pub(super) fn set_notice(&mut self, text: &str, level: NoticeLevel, now: Duration) {
        let notice = StatusNotice {
            text: text.to_owned(),
            level,
        };
        self.keep_long(&notice);
        self.show_notice(notice, now);
    }

    /// A notice the bar has no room for is written to the transcript, where
    /// all of it can be read: what to do about it is at its end. It comes at
    /// any moment, so it stands under a reply still being written, never in
    /// it. Said again while it still shows, or right after, it is not
    /// written twice.
    pub(super) fn keep_long(&mut self, notice: &StatusNotice) {
        let showing = self
            .notice
            .as_ref()
            .is_some_and(|timed| timed.notice == *notice);
        // As the transcript holds it.
        let note = Entry::Command(CommandExchange::note(sanitize(&notice.text)));
        if !showing && notice_is_cut(notice) && self.session.transcript.last() != Some(&note) {
            self.note_where_shown(notice.text.clone());
        }
    }

    /// Shows it in the bar alone, for as long as a notice shows.
    pub(super) fn show_notice(&mut self, notice: StatusNotice, now: Duration) {
        if let Some(away) = &mut self.away {
            away.say(notice.clone());
        }
        self.notice = Some(TimedNotice {
            notice,
            until: Some(now + NOTICE_TTL),
        });
    }
}

pub(super) fn info(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Info,
    }
}
