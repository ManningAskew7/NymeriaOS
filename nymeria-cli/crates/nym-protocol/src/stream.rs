//! A live event stream: an SSE response read payload by payload, with an
//! idle bound.
//!
//! Every stream the backend serves (`POST /chat`, the re-attach stream `GET
//! /threads/{id}/turn/stream`, the account feed `GET /autonomous/stream`) has
//! the same grammar, so one type reads them all. Payloads come out as their
//! exact text: parsing them into events belongs to the state core.

use std::collections::VecDeque;
use std::time::Duration;

use reqwest::header::CONTENT_TYPE;
use tokio::time::{Instant, timeout_at};

use crate::error::Error;
use crate::sse::{Decoder, Frame};
use crate::wire::PayloadSeq;

/// One payload, byte for byte as the server wrote it after `data: `.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Payload {
    /// The JSON text. Not validated: a malformed payload is the state core's
    /// diagnostic to report, not a reason to end the stream.
    pub text: Box<str>,
    /// The payload's `seq` field, when it has a non-negative integer one.
    /// Only this crate's tests read it: the client goes by the `seq` the
    /// state core parses out of `text`.
    pub seq: Option<u64>,
}

/// What [`EventStream::next`] hands out.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum StreamItem {
    Payload(Payload),
    /// A line over the decoder's size limit was dropped, so one event was
    /// lost. The stream itself goes on.
    Oversized,
}

/// The idle bound starts when the answer's head arrives and counts from the
/// last bytes received, keepalive comments included, so calling `next` again
/// (after a `select!` picked another branch) never extends it.
#[derive(Debug)]
pub struct EventStream {
    response: reqwest::Response,
    decoder: Decoder,
    ready: VecDeque<StreamItem>,
    idle: Duration,
    deadline: Instant,
    ended: bool,
}

impl EventStream {
    pub(crate) fn open(response: reqwest::Response, idle: Duration) -> Result<Self, Error> {
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default();
        if !content_type
            .to_ascii_lowercase()
            .starts_with("text/event-stream")
        {
            return Err(Error::Protocol(format!(
                "expected an event stream, got content type {content_type:?}"
            )));
        }
        Ok(Self {
            response,
            decoder: Decoder::new(),
            ready: VecDeque::new(),
            idle,
            deadline: Instant::now() + idle,
            ended: false,
        })
    }

    /// The next item. `Ok(None)` is a clean end: the server finished the
    /// response (with or without a terminal event; judging that is the
    /// caller's business). A connection failure mid-stream is
    /// [`Error::Transport`], silence longer than the idle bound is
    /// [`Error::TimedOut`], both with `answer_began` true; a line cut off by
    /// either is never handed out. After an end or an error the stream is
    /// finished and returns `Ok(None)`.
    ///
    /// # Errors
    ///
    /// [`Error::Transport`] or [`Error::TimedOut`], as above.
    pub async fn next(&mut self) -> Result<Option<StreamItem>, Error> {
        loop {
            if let Some(item) = self.ready.pop_front() {
                return Ok(Some(item));
            }
            if self.ended {
                return Ok(None);
            }
            let chunk = match timeout_at(self.deadline, self.response.chunk()).await {
                Ok(Ok(chunk)) => chunk,
                Ok(Err(error)) => {
                    self.ended = true;
                    return Err(Error::Transport {
                        reason: crate::client::root_cause(error),
                        answer_began: true,
                    });
                }
                Err(_) => {
                    self.ended = true;
                    return Err(Error::TimedOut {
                        after: self.idle,
                        answer_began: true,
                    });
                }
            };
            let frames = if let Some(bytes) = chunk {
                self.deadline = Instant::now() + self.idle;
                self.decoder.push(&bytes)
            } else {
                self.ended = true;
                self.decoder.finish()
            };
            self.ready.extend(frames.into_iter().map(item));
        }
    }
}

fn item(frame: Frame) -> StreamItem {
    match frame {
        Frame::Payload(text) => {
            let seq = serde_json::from_str::<PayloadSeq>(&text)
                .ok()
                .and_then(|found| found.seq);
            StreamItem::Payload(Payload {
                text: text.into_boxed_str(),
                seq,
            })
        }
        Frame::Oversized => StreamItem::Oversized,
    }
}
