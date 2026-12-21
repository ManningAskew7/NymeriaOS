//! `nym -m TEXT`: send one message, write the reply, exit.
//!
//! What is written is decided in `nym_core::oneshot` (the Python client's
//! two formats); this module does the I/O around it: connect, pick the
//! thread, run the turn through the driver the chat session uses
//! (`turn_io`), and end with the right status.
//!
//! - exit 0: the turn finished;
//! - exit 1: an error was reported (before the turn or by it);
//! - exit 130: interrupted with Ctrl+C. The backend is asked to stop the
//!   turn (or, while the message is only queued behind another turn, to
//!   take it back), and the output still ends the way a stopped turn ends;
//! - exit 128 plus the signal number for the other ending signals, which
//!   leave the turn running: its result is saved to the thread.
//!
//! A stream lost mid-turn is rejoined where it stopped, silently; only a
//! turn that cannot be rejoined is reported lost, with a pointer to the
//! thread's history.

use std::io;
use std::time::Duration;

use nym_core::event::{Event, JsonMap, Parsed, QueueKind};
use nym_core::oneshot::{self, OneShotJson, OneShotPlain};
use nym_protocol::{Client, Error, StopOutcome, StopStatus, Withdrawal};
use tokio::time::{Instant, sleep_until};

use crate::app::{self, CLOSED_PIPE, FAILED, Settings, Target};
use crate::args::{Args, Format};
use crate::connect::connect;
use crate::signals::Signals;
use crate::turn_io::{self, TurnRequest, TurnUpdate};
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

    // Until the message is sent, a signal just ends the run. The claim of a
    // new thread belongs here, not to the turn: a signal must not let the
    // message go out after it.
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

/// How the wait for the turn ended.
enum Exit {
    /// The driver ended: the turn's own events said how it went.
    Ended,
    /// The stream ended without the turn's end after the stop was asked
    /// for: the turn was stopped, not lost, so it is not rejoined.
    StoppedUnseen,
    /// The message was taken back out of the queue before any turn read it.
    Withdrawn,
    /// A signal or the stop's time limit ended the wait first.
    Left,
    /// The driver went away without ending the turn (a defect in this
    /// client): nothing is known, and the output must not read as a
    /// finished reply.
    Died,
}

/// What an interrupt asked of the backend, and what came of it.
struct Stopping {
    /// The stop request in flight, until its answer is read.
    request: Option<tokio::task::JoinHandle<Result<StopOutcome, Error>>>,
    /// The withdrawal in flight, until its answer is read: the message was
    /// only queued behind another turn, so it is taken back rather than the
    /// thread stopped, which would stop that turn and empty the queue
    /// (deviation D107).
    withdrawal: Option<tokio::task::JoinHandle<Result<Withdrawal, Error>>>,
    /// When to stop waiting for the turn to end by itself.
    give_up: Instant,
    /// The stop's answer, once read. `None` in it: the request failed to
    /// run.
    answer: Option<Option<Result<StopOutcome, Error>>>,
    /// Asked before this run's turn took the thread.
    before: bool,
    /// A stop asked before the turn took the thread found nothing running,
    /// or could not be asked (or a withdrawal found the message gone from
    /// the queue): it is asked again once, when the turn takes the thread
    /// (deviation D74).
    early: bool,
    /// The stop was asked again: never a third time.
    resent: bool,
    /// The withdrawal could not be asked: why, for the way out.
    not_withdrawn: Option<String>,
}

impl Stopping {
    /// Ctrl+C: the message only queued is withdrawn, else the thread is
    /// stopped.
    fn new(
        client: &Client,
        thread_id: &str,
        queued: Option<&(String, String)>,
        holds: bool,
    ) -> Self {
        let (request, withdrawal) = match queued {
            Some((prompt_id, queue_thread)) => (
                None,
                Some(withdraw_request(client, queue_thread, prompt_id)),
            ),
            None => (Some(stop_request(client, thread_id)), None),
        };
        Self {
            request,
            withdrawal,
            give_up: Instant::now() + STOP_WAIT,
            answer: None,
            before: !holds,
            early: false,
            resent: false,
            not_withdrawn: None,
        }
    }

    /// Asks again, once, and gives the turn the same time to end.
    fn ask_again(&mut self, client: &Client, thread_id: &str) {
        self.early = false;
        self.resent = true;
        self.answer = None;
        self.request = Some(stop_request(client, thread_id));
        self.give_up = Instant::now() + STOP_WAIT;
    }

    /// The warning the run ends with, when the backend could not be asked
    /// or did not confirm in time; `left`: no ending came from the stream.
    fn warning(&self, left: bool) -> Option<String> {
        if let Some(why) = &self.not_withdrawn {
            return Some(why.clone());
        }
        match &self.answer {
            Some(Some(Err(error))) => Some(format!(
                "Warning: could not ask the backend to stop the turn ({error}); it may still be \
                 running."
            )),
            Some(None) => Some(STOP_LOST.to_owned()),
            // It found nothing, and no turn showed up in time to ask again.
            Some(Some(Ok(_))) if self.early => Some(UNCONFIRMED.to_owned()),
            Some(Some(Ok(_))) => None,
            None if left => Some(UNCONFIRMED.to_owned()),
            None => None,
        }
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
    // Dropped on return, which stops the reading and leaves the turn to
    // the server.
    let mut turn = turn_io::spawn(
        client.clone(),
        TurnRequest {
            thread_id: thread_id.to_owned(),
            message: message.to_owned(),
            claim_first: false,
            steered: false,
            // As the Python client's `-m`: the text as given.
            files: Vec::new(),
        },
    );
    // Set by the first interrupt: what was asked and when to stop waiting
    // for the turn to end by itself.
    let mut stopping: Option<Stopping> = None;
    let mut signalled = None;
    // The turn took the thread (`turn_started`): from then on a stop has a
    // turn to stop. Before, its request may wait in a thread's queue: its
    // prompt id, and the thread whose queue holds it.
    let mut holds = false;
    let mut queued: Option<(String, String)> = None;
    let exit = loop {
        let give_up = stopping.as_ref().map(|stopping| stopping.give_up);
        tokio::select! {
            biased;
            number = signals.next() => {
                signalled = Some(number);
                if number != INTERRUPT || stopping.is_some() {
                    // Another ending signal, or a second Ctrl+C: leave now.
                    break Exit::Left;
                }
                stopping = Some(Stopping::new(client, thread_id, queued.as_ref(), holds));
            }
            () = sleep_until(give_up.unwrap_or_else(Instant::now)), if give_up.is_some() => {
                break Exit::Left;
            }
            answer = answered(&mut stopping) => {
                if let Some(stopping) = &mut stopping {
                    match answer {
                        Answered::Withdraw(answer) => {
                            stopping.withdrawal = None;
                            match answer {
                                Some(Ok(Withdrawal::Withdrawn)) => break Exit::Withdrawn,
                                // It left the queue meanwhile. A turn of its
                                // own is stopped, now or when it takes the
                                // thread; one the turn ahead took in leaves
                                // nothing to stop.
                                Some(Ok(Withdrawal::NotQueued)) if holds => {
                                    stopping.ask_again(client, thread_id);
                                }
                                Some(Ok(Withdrawal::NotQueued)) => stopping.early = queued.is_some(),
                                unanswered => {
                                    let why = match unanswered {
                                        Some(Err(error)) => error.to_string(),
                                        _ => "the request failed inside this client".to_owned(),
                                    };
                                    stopping.not_withdrawn = Some(format!(
                                        "Warning: could not take the message back out of the \
                                         queue ({why}); it may still run."
                                    ));
                                    break Exit::Left;
                                }
                            }
                        }
                        Answered::Stop(answer) => {
                            stopping.request = None;
                            // "Nothing is running", or no answer, to a stop
                            // asked before the turn took the thread: the
                            // message was sent, so its turn is still to
                            // come; or it took the thread while the stop was
                            // on its way, and is asked again now.
                            let stopped = matches!(&answer, Some(Ok(outcome)) if outcome.status != StopStatus::Idle);
                            let again = !stopped && stopping.before && !stopping.resent;
                            stopping.early = again && !holds;
                            stopping.answer = Some(answer);
                            if again && holds {
                                stopping.ask_again(client, thread_id);
                            }
                        }
                    }
                }
            }
            update = turn.next() => match update {
                Some(TurnUpdate::Started(_)) => {
                    holds = true;
                    queued = None;
                    if let Some(stopping) = stopping.as_mut().filter(|stopping| stopping.early) {
                        // The turn the first stop was too early for.
                        stopping.ask_again(client, thread_id);
                    }
                }
                Some(TurnUpdate::Event(parsed)) => {
                    match &parsed.event {
                        Event::PromptQueue {
                            kind: QueueKind::PromptQueued,
                            prompt_id,
                            queue_thread_id,
                            ..
                        } if !holds && !prompt_id.is_empty() => {
                            let queue_thread = if queue_thread_id.is_empty() {
                                thread_id
                            } else {
                                queue_thread_id
                            };
                            queued = Some((prompt_id.clone(), queue_thread.to_owned()));
                        }
                        // Its request picked up by the turn it waited behind:
                        // there is no turn of its own to stop any more.
                        Event::PromptQueue {
                            kind: QueueKind::PromptInjected,
                            prompt_ids,
                            ..
                        } if queued.as_ref().is_some_and(|(own, _)| prompt_ids.contains(own)) => {
                            queued = None;
                            if let Some(stopping) = &mut stopping {
                                stopping.early = false;
                            }
                        }
                        _ => {}
                    }
                    output.event(&parsed)?;
                }
                Some(TurnUpdate::Oversized) => stdio::err_line(
                    "Warning: the backend sent a message too large to read; it was skipped.",
                ),
                Some(TurnUpdate::Rejoining { .. }) if stopping.is_some() => {
                    break Exit::StoppedUnseen;
                }
                Some(
                    TurnUpdate::Read
                    | TurnUpdate::Claimed
                    | TurnUpdate::Sent
                    | TurnUpdate::Rejoining { .. }
                    | TurnUpdate::Rejoined,
                ) => {}
                Some(TurnUpdate::Ended(_)) => break Exit::Ended,
                None => break Exit::Died,
            },
        }
    };

    if let Some(warning) = stopping
        .as_ref()
        .and_then(|stopping| stopping.warning(matches!(exit, Exit::Left)))
    {
        stdio::err_line(&warning);
    }
    match exit {
        Exit::Ended => {}
        Exit::Died => output.event(&error_event(thread_id, DIED, "client_error"))?,
        Exit::StoppedUnseen => output.event(&error_event(thread_id, INTERRUPTED, "cancelled"))?,
        Exit::Withdrawn => output.event(&error_event(thread_id, WITHDRAWN, "cancelled"))?,
        Exit::Left if signalled == Some(INTERRUPT) => {
            output.event(&error_event(thread_id, INTERRUPTED, "cancelled"))?;
        }
        // Another signal: the turn was not stopped, and the output must not
        // read as a finished reply.
        Exit::Left => output.event(&error_event(thread_id, LEFT_RUNNING, "client_terminated"))?,
    }
    Ok(signalled.map(|number| 128 + number))
}

/// What an interrupted run reports when the server did not say it first.
const INTERRUPTED: &str = "Interrupted.";
/// What a run reports whose message was taken back out of the queue.
const WITHDRAWN: &str =
    "Taken back out of the queue before it ran; the turn ahead of it keeps running.";
/// What a run ended by another signal reports.
const LEFT_RUNNING: &str = "Ended by a signal before the reply finished. The turn may still be running; its \
                            result is saved to the thread.";

/// What a run reports when the part of this client that follows the turn
/// went away without a word.
const DIED: &str = "The client stopped following this turn because of an internal error. The turn may still \
                    be running; its result is saved to the thread.";

/// The warning when the stop's answer did not settle it in time.
const UNCONFIRMED: &str =
    "Warning: the backend did not confirm the stop in time; the turn may still be running.";
/// The warning when the stop request failed inside this client.
const STOP_LOST: &str = "Warning: the stop request failed inside this client before the backend \
                         answered; the turn may still be running.";

/// Asks the backend to stop whatever holds the thread.
fn stop_request(
    client: &Client,
    thread_id: &str,
) -> tokio::task::JoinHandle<Result<StopOutcome, Error>> {
    let client = client.clone();
    let id = thread_id.to_owned();
    tokio::spawn(async move { client.stop(&id).await })
}

/// Asks the backend to take the message back out of `queue_thread`'s
/// queue, leaving the turn ahead of it alone.
fn withdraw_request(
    client: &Client,
    queue_thread: &str,
    prompt_id: &str,
) -> tokio::task::JoinHandle<Result<Withdrawal, Error>> {
    let client = client.clone();
    let (thread, prompt) = (queue_thread.to_owned(), prompt_id.to_owned());
    tokio::spawn(async move { client.withdraw(&thread, &prompt).await })
}

/// An answer to what the interrupt asked. `None` in it: the request's task
/// failed.
enum Answered {
    Stop(Option<Result<StopOutcome, Error>>),
    Withdraw(Option<Result<Withdrawal, Error>>),
}

/// The answer to the request in flight (one at a time); never, when there
/// is none.
async fn answered(stopping: &mut Option<Stopping>) -> Answered {
    let Some(stopping) = stopping.as_mut() else {
        return std::future::pending().await;
    };
    if let Some(request) = stopping.withdrawal.as_mut() {
        return Answered::Withdraw(request.await.ok());
    }
    match stopping.request.as_mut() {
        Some(request) => Answered::Stop(request.await.ok()),
        None => std::future::pending().await,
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

#[cfg(test)]
mod tests {
    use super::*;

    fn stopping(answer: Option<Option<Result<StopOutcome, Error>>>) -> Stopping {
        Stopping {
            request: None,
            withdrawal: None,
            give_up: Instant::now(),
            answer,
            before: false,
            early: false,
            resent: false,
            not_withdrawn: None,
        }
    }

    #[test]
    fn a_stop_whose_request_died_in_this_client_says_so_rather_than_blaming_the_backend() {
        // The request's task ended without an answer: a defect here, not a
        // slow backend.
        for left in [true, false] {
            assert_eq!(
                stopping(Some(None)).warning(left).as_deref(),
                Some(
                    "Warning: the stop request failed inside this client before the backend \
                     answered; the turn may still be running."
                )
            );
        }
        // Not answered by the time the run gave up waiting: the backend's.
        assert_eq!(
            stopping(None).warning(true).as_deref(),
            Some(
                "Warning: the backend did not confirm the stop in time; the turn may still be running."
            )
        );
        assert_eq!(stopping(None).warning(false), None);
    }
}
