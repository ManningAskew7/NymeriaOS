//! `nym -m TEXT`: send one message, write the reply, exit.
//!
//! What is written is decided in `nym_core::oneshot` (the Python client's
//! two formats); this module does the I/O around it: connect, pick the
//! thread, stream the turn, and end with the right status.
//!
//! - exit 0: the turn finished;
//! - exit 1: an error was reported (before the turn or by it);
//! - exit 130: interrupted with Ctrl+C. The backend is asked to stop the
//!   turn, and the output still ends the way a stopped turn ends;
//! - exit 128 plus the signal number for the other ending signals, which
//!   leave the turn running: its result is saved to the thread.
//!
//! Not built yet (milestone 2): rejoining a turn whose stream was lost. Such
//! a turn is reported as lost, and its result is in the thread's history.

use std::io;
use std::time::Duration;

use nym_core::event::{Event, JsonMap, Parsed};
use nym_core::oneshot::{self, OneShotJson, OneShotPlain};
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use nym_protocol::{Client, Error, EventStream, StreamItem};
use tokio::time::{Instant, sleep_until};

use crate::app::{self, CLOSED_PIPE, FAILED, Settings, Target};
use crate::args::{Args, Format};
use crate::connect::connect;
use crate::signals::Signals;
use crate::{stdio, threads};

/// The interrupt signal's number: the only one that stops the turn.
const INTERRUPT: u8 = 2;
/// How long an interrupted run waits for the backend to stop the turn and
/// end the stream by itself.
const STOP_WAIT: Duration = Duration::from_secs(5);

pub async fn run(settings: &Settings, args: &Args, message: &str) -> u8 {
    let mut signals = match Signals::install() {
        Ok(signals) => signals,
        Err(error) => return app::fail(&format!("could not start: {error}")),
    };

    // Until the message is sent, a signal just ends the run.
    let setup = async {
        let live = connect(&settings.connection, settings.local.as_ref())
            .await
            .map_err(|problem| problem.message)?;
        for warning in &live.warnings {
            stdio::err_line(warning);
        }
        let thread_id = match app::target(&live.client, args).await? {
            Target::Existing(thread) => thread.id,
            Target::New => {
                let id = threads::new_id();
                live.client
                    .claim(&id)
                    .await
                    .map_err(|error| format!("Cannot start a new thread: {error}"))?;
                id
            }
        };
        Ok::<_, String>((live.client, thread_id))
    };
    let (client, thread_id) = match app::unless_signalled(&mut signals, setup).await {
        Err(number) => return 128 + number,
        Ok(Err(reason)) => return app::fail(&reason),
        Ok(Ok(ready)) => ready,
    };

    let mut output = Output::new(args.format);
    let status = match turn(&client, &thread_id, message, &mut signals, &mut output).await {
        Ok(status) => status,
        Err(error) => return closed(&error),
    };
    match output.finish() {
        Ok(()) => status.unwrap_or(if output.failed() { FAILED } else { 0 }),
        Err(error) => closed(&error),
    }
}

/// Standard output failed: quietly when the reader just went away.
fn closed(error: &io::Error) -> u8 {
    if stdio::is_closed_pipe(error) {
        CLOSED_PIPE
    } else {
        app::fail(&format!("could not write the reply: {error}"))
    }
}

/// Sends the message and writes the turn. `Ok(Some(status))` when a signal
/// decided the exit status; `Err` when standard output failed.
async fn turn(
    client: &Client,
    thread_id: &str,
    message: &str,
    signals: &mut Signals,
    output: &mut Output,
) -> io::Result<Option<u8>> {
    let mut protocol = TurnStream::new(thread_id);
    let mut stream = match app::unless_signalled(signals, client.chat(thread_id, message)).await {
        Ok(Ok(stream)) => stream,
        Ok(Err(error)) => {
            output.event(&error_event(
                thread_id,
                &error.to_string(),
                request_error_code(&error),
            ))?;
            return Ok(None);
        }
        Err(number) => {
            // The request may have reached the server before the signal, so
            // the output must say how this run ended either way.
            if number == INTERRUPT {
                let stop = async { client.stop(thread_id).await.map(drop) };
                tokio::select! {
                    biased;
                    // A second signal: leave at once.
                    _ = signals.next() => {}
                    outcome = tokio::time::timeout(STOP_WAIT, stop) => report_stop(outcome.ok()),
                }
                output.event(&error_event(thread_id, INTERRUPTED, "cancelled"))?;
            } else {
                output.event(&error_event(thread_id, LEFT_RUNNING, "client_terminated"))?;
            }
            return Ok(Some(128 + number));
        }
    };

    // Set by the first interrupt: the stop request and when to stop waiting
    // for the stream to end by itself.
    let mut stopping: Option<(tokio::task::JoinHandle<Result<(), Error>>, Instant)> = None;
    let mut signalled = None;
    let end = loop {
        let give_up = stopping.as_ref().map(|(_, at)| *at);
        tokio::select! {
            biased;
            number = signals.next() => {
                if number != INTERRUPT || stopping.is_some() {
                    // Another ending signal, or a second Ctrl+C: leave now.
                    signalled = Some(number);
                    break None;
                }
                signalled = Some(number);
                let client = client.clone();
                let id = thread_id.to_owned();
                let stop = tokio::spawn(async move { client.stop(&id).await.map(drop) });
                stopping = Some((stop, Instant::now() + STOP_WAIT));
            }
            () = sleep_until(give_up.unwrap_or_else(Instant::now)), if give_up.is_some() => break None,
            item = next(&mut stream) => match item {
                Next::Payload(text) => {
                    if let Some(parsed) = protocol.accept(&text) {
                        output.event(&parsed)?;
                    }
                }
                Next::Oversized => stdio::err_line(
                    "Warning: the backend sent a message too large to read; it was skipped.",
                ),
                Next::End(end, cause) => break Some((end, cause)),
            },
        }
    };

    if let Some((stop, _)) = stopping {
        if stop.is_finished() {
            report_stop(stop.await.ok());
        } else if end.is_none() {
            // Neither the stream nor the stop request said how it went.
            report_stop(None);
        }
        // Otherwise the stream itself reported the end of the turn; the
        // answer to the stop request adds nothing.
    }
    match end {
        Some((end, cause)) => match protocol.finish(end) {
            Ending::Finished => {}
            Ending::LocalDone(done) => output.event(&done)?,
            Ending::Recover { .. } if signalled == Some(INTERRUPT) => {
                output.event(&error_event(thread_id, INTERRUPTED, "cancelled"))?;
            }
            Ending::Recover { .. } => {
                output.event(&protocol.turn_lost(client.base_url(), &cause))?;
            }
        },
        // Left before the stream ended.
        None if signalled == Some(INTERRUPT) => {
            output.event(&error_event(thread_id, INTERRUPTED, "cancelled"))?;
        }
        // Another signal: the turn was not stopped, and the output must not
        // read as a finished reply.
        None => output.event(&error_event(thread_id, LEFT_RUNNING, "client_terminated"))?,
    }
    Ok(signalled.map(|number| 128 + number))
}

/// What an interrupted run reports when the server did not say it first.
const INTERRUPTED: &str = "Interrupted.";
/// What a run ended by another signal reports.
const LEFT_RUNNING: &str = "Ended by a signal before the reply finished. The turn may still be running; its \
                            result is saved to the thread.";

/// Says so when the backend could not be asked to stop the turn.
fn report_stop(outcome: Option<Result<(), Error>>) {
    match outcome {
        Some(Ok(())) => {}
        Some(Err(error)) => stdio::err_line(&format!(
            "Warning: could not ask the backend to stop the turn ({error}); it may still be running."
        )),
        None => stdio::err_line(
            "Warning: the backend did not confirm the stop in time; the turn may still be running.",
        ),
    }
}

/// One step of the stream, with the two ways it ends folded together.
enum Next {
    Payload(Box<str>),
    Oversized,
    /// How the body ended, and why in words (for the "lost" report).
    End(StreamEnd, String),
}

async fn next(stream: &mut EventStream) -> Next {
    match stream.next().await {
        Ok(Some(StreamItem::Payload(payload))) => Next::Payload(payload.text),
        Ok(Some(StreamItem::Oversized)) => Next::Oversized,
        Ok(None) => Next::End(
            StreamEnd::Clean,
            "the stream ended without a result".to_owned(),
        ),
        Err(error) => Next::End(StreamEnd::Dropped, error.to_string()),
    }
}

/// The error codes the Python client gives a request that failed before its
/// stream began.
fn request_error_code(error: &Error) -> &'static str {
    match error {
        Error::Rejected(rejection) if matches!(rejection.status, 401 | 403 | 404) => {
            "api_auth_error"
        }
        _ => "api_transport_error",
    }
}

fn error_event(thread_id: &str, content: &str, code: &str) -> Parsed {
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::Error {
            content: content.to_owned(),
            code: code.to_owned(),
            details: JsonMap::new(),
        },
    }
}

/// The two output formats behind one face.
enum Output {
    Plain(OneShotPlain),
    Json(OneShotJson),
}

impl Output {
    fn new(format: Format) -> Self {
        match format {
            Format::Plain => Self::Plain(OneShotPlain::new()),
            Format::Json => Self::Json(OneShotJson::new()),
        }
    }

    fn event(&mut self, parsed: &Parsed) -> io::Result<()> {
        match self {
            Self::Plain(plain) => write_plain(&plain.event(parsed)),
            Self::Json(json) => write_json(json.event(parsed)),
        }
    }

    fn finish(&mut self) -> io::Result<()> {
        match self {
            Self::Plain(plain) => write_plain(&plain.finish()),
            Self::Json(json) => write_json(json.finish()),
        }
    }

    fn failed(&self) -> bool {
        match self {
            Self::Plain(plain) => plain.failed(),
            Self::Json(json) => json.failed(),
        }
    }
}

fn write_plain(output: &oneshot::PlainOutput) -> io::Result<()> {
    if !output.stderr.is_empty() {
        stdio::err_text(&output.stderr);
    }
    if output.stdout.is_empty() {
        return Ok(());
    }
    stdio::out(&output.stdout)
}

fn write_json(object: Option<serde_json::Value>) -> io::Result<()> {
    match object {
        Some(object) => stdio::out(&format!("{}\n", oneshot::line(&object))),
        None => Ok(()),
    }
}
