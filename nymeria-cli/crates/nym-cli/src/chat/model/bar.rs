//! What the status bar says: the notice (and how long one shows), the
//! connection, what the turn on screen is doing, the reading again of what
//! nothing announces, and when the bar next changes by itself.

use std::time::Duration;

use nym_core::state::{CommandExchange, Entry, MessageStatus, Phase as ReplyPhase, TurnStatus};
use nym_core::text::sanitize;
use nym_render::status::{
    Activity, ActivityPhase, Connection as LinkState, NoticeLevel, StatusNotice, notice_is_cut,
};

use nym_protocol::Overview;

use super::{Chat, Effect, Phase};

/// How long a status notice shows.
pub(super) const NOTICE_TTL: Duration = Duration::from_secs(6);

/// The spinner's frame time, and how often a busy bar is repainted.
pub const SPINNER_TICK: Duration = Duration::from_millis(100);

/// How often a busy bar is repainted with animation off: its elapsed time
/// shows whole seconds.
const SECOND_TICK: Duration = Duration::from_secs(1);

/// How often what the server says of the thread is read again while nothing
/// happens here. No event tells this client that the model was changed
/// elsewhere, or that another thread last worked an hour ago.
pub(super) const POLL_EVERY: Duration = Duration::from_secs(60);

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

    /// The next poll is a whole interval away. The answer to one still out
    /// is dropped: it was asked over the connection before this one, or
    /// before what made it stale.
    pub(super) fn poll_later(&mut self, now: Duration) {
        self.poll_at = Some(now + POLL_EVERY);
        self.polls += 1;
    }

    /// Something here may have changed what the bar shows (a command, a
    /// turn's tools): it is read again at once.
    pub(super) fn poll_soon(&mut self, now: Duration) {
        self.poll_at = Some(now);
        self.polls += 1;
    }

    /// When the next poll is due; `None` while nothing could answer it.
    fn poll_due(&self) -> Option<Duration> {
        self.poll_at
            .filter(|_| self.phase == Phase::Ready && !self.feed_down)
    }

    pub(super) fn poll(&mut self, now: Duration) -> Option<Effect> {
        if self.poll_due().is_none_or(|due| now < due) {
            return None;
        }
        self.poll_later(now);
        Some(Effect::Poll {
            thread_id: self.polled_thread(),
            number: self.polls,
        })
    }

    /// The thread the overview on screen is about: the open one, or the one
    /// a command wrote to before its first message. `None`: the account's.
    fn polled_thread(&self) -> Option<String> {
        let started = self.thread.is_some() || self.new_thread_written;
        self.thread_or_new().filter(|_| started).map(str::to_owned)
    }

    /// A poll was answered: how long the health check took, and the
    /// overview, each `None` when it could not be read (what was known then
    /// stays). The overview is newer than any hint, so it takes their place,
    /// and at rest its context figures take that of the last turn's: the
    /// model, the compaction setting or the context itself may have changed
    /// since. A running turn's own are newer. True when anything changed.
    pub fn polled(
        &mut self,
        thread_id: Option<&str>,
        number: u64,
        latency_ms: Option<u64>,
        overview: Option<Overview>,
    ) -> bool {
        // A later poll, another connection or another thread since.
        if self.polls != number || self.polled_thread().as_deref() != thread_id {
            return false;
        }
        let mut changed = false;
        if latency_ms.is_some() && self.latency_ms != latency_ms {
            self.latency_ms = latency_ms;
            changed = true;
        }
        if let Some(overview) = overview {
            let hinted = self.hints_settled();
            let failed = overview.section_errors.contains_key("context");
            if !self.running() && !failed {
                changed |= self.session.context_read_again(&overview.context);
            }
            let shown = match thread_id {
                Some(_) => &mut self.overview,
                None => &mut self.account,
            };
            let read = Some(Ok(overview));
            changed |= hinted || *shown != read;
            *shown = read;
        }
        changed
    }

    /// The server has been asked since: what the hints said is in its
    /// answer, or was undone. The model stays as the last this session heard
    /// of, for an answer that names none. True when there was a hint.
    pub(super) fn hints_settled(&mut self) -> bool {
        let model = self.model_hint.take();
        let hinted = model.is_some() | self.reasoning_hint.take().is_some();
        if let Some(model) = model {
            self.session.model = model;
        }
        hinted
    }

    /// The next moment something is to do without anything happening: a held
    /// Escape runs out, a paste goes quiet, a notice expires, a busy bar's
    /// time advances, a poll is due. An idle client wakes for the poll alone.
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
            self.poll_due(),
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
