//! What the watcher says in words: about a turn it cannot show, and the
//! line that ends a turn drawn from the feed when the rest of it cannot be.

use serde_json::Value;

use crate::event::{Event, JsonMap, Parsed};
use crate::text::one_line;

/// Why a running turn is said rather than drawn (plan decision 4).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Why {
    /// It names no message it answers (a halted turn carried on): its
    /// buffer starts where it resumed, and the history holds the rest.
    NoAnchor,
    /// The server kept too little of it to replay from its start.
    Truncated,
    /// Its message is not in the thread's history, even loaded again.
    AnchorMissing,
    /// The server keeps no copy of it, and its start was not seen.
    NoBuffer,
    /// More of it arrived than is held while its place was looked for.
    TooLong,
}

/// A line about a turn this client did not start.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Note {
    /// A turn is running that is not shown. `source` names what started
    /// it, as the server labels it, when it does.
    NotShown { why: Why, source: String },
    /// The turn not shown has ended; `error` is its failure, when it failed
    /// (empty when the failure came without words).
    Ended { error: Option<String> },
    /// The end of the turn not shown can no longer be told.
    LostTrack,
    /// A turn ran on this thread, start to end, without being shown.
    RanUnseen,
}

impl Note {
    /// The line, server text cleaned and folded onto it (D54).
    #[must_use]
    pub fn line(&self) -> String {
        match self {
            Self::NotShown { why, source } => {
                let source = one_line(source);
                let source = if source.is_empty() {
                    String::new()
                } else {
                    format!(" ({source})")
                };
                let why = match why {
                    Why::NoAnchor => "it carries on an earlier turn",
                    Why::Truncated => "it is too long to replay",
                    Why::AnchorMissing => "its message is not in the thread's history",
                    Why::NoBuffer => "the backend keeps no copy of it to replay",
                    Why::TooLong => "too much of it arrived before its start could be placed",
                };
                format!(
                    "A turn{source} is running on this thread and cannot be shown live: {why}. \
                     Its reply will be in the thread's history."
                )
            }
            Self::Ended { error: None } => {
                "The turn that was not shown has ended. Reopen the thread to read it.".to_owned()
            }
            Self::Ended { error: Some(error) } => match one_line(error) {
                error if error.is_empty() => "The turn that was not shown failed.".to_owned(),
                error => format!("The turn that was not shown failed: {error}"),
            },
            Self::LostTrack => "This client can no longer tell when the turn that was not shown \
                                ends; its reply will be in the thread's history."
                .to_owned(),
            Self::RanUnseen => {
                "A turn ran on this thread that was not shown here. Reopen the thread to read it."
                    .to_owned()
            }
        }
    }
}

/// Why a turn drawn from the feed (or attached) stops being drawn before
/// its end.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Cut {
    /// The account feed dropped.
    FeedLost,
    /// Another turn began on the thread before this one's end arrived, or
    /// one of this client's own took the screen.
    Superseded,
}

/// The `turn_lost` error that ends a turn whose rest cannot be drawn: the
/// reducer closes its reply with it, as it closes an own turn whose stream
/// could not be rejoined.
#[must_use]
pub fn cut(thread_id: &str, why: Cut) -> Parsed {
    let content = match why {
        Cut::FeedLost => {
            "The event feed dropped while this turn was showing; the rest of its reply is in \
             the thread's history."
        }
        Cut::Superseded => {
            "This turn is no longer followed here; the rest of its reply is in the thread's \
             history."
        }
    };
    let mut details = JsonMap::new();
    details.insert(
        "cause".to_owned(),
        Value::from(match why {
            Cut::FeedLost => "feed_lost",
            Cut::Superseded => "superseded",
        }),
    );
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::Error {
            content: content.to_owned(),
            code: "turn_lost".to_owned(),
            details,
        },
    }
}

/// The autonomous marker for an attached turn: the `task_started` the
/// reducer draws for the feed's own, with the status block's source label
/// as its prompt (plan decision 3a). The attach stream has no start of its
/// own.
#[must_use]
pub fn marker(thread_id: &str, source_label: &str) -> Parsed {
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::TaskStarted {
            task_id: String::new(),
            prompt: source_label.to_owned(),
            todo_id: String::new(),
            source: String::new(),
        },
    }
}
