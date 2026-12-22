//! `nym --export <thread>`: one thread written to a file, through the same
//! code as the session's `/export` (D104, D126, D194), and the line that
//! says where; or, for `-o -`, written to standard output, with that line on
//! standard error. It needs no terminal.

use std::io::{self, IsTerminal as _};

use nym_core::text::sanitize;

use crate::app::{self, CLOSED_PIPE, Settings};
use crate::args::{self, Args};
use crate::chat::{self, ExportRequest};
use crate::config::Ambient;
use crate::export::{ExportArgs, Format};
use crate::files::io_reason;
use crate::signals::Signals;
use crate::stdio;

pub async fn run(settings: &Settings, args: &Args, reference: &str) -> u8 {
    let mut signals = match Signals::install() {
        Ok(signals) => signals,
        Err(error) => return app::cannot_start(&error),
    };
    let work = async {
        let live = app::connect(settings).await?;
        let thread = app::named(&live.client, reference).await?;
        let request = ExportRequest {
            thread_id: thread.id,
            args: export_args(args),
        };
        // Written, or why the last step of it failed.
        let written = if request.args.to_stdout() {
            let (text, said) = chat::export_text(live.client, request).await?;
            let printed = print(text).await;
            printed
                .map(|()| stdio::err_line(&said))
                .map_err(|error| ("Could not write the export", error))
        } else {
            let home = Ambient::from_process().home;
            let said = chat::export(live.client, request, home).await?;
            stdio::out(&format!("{said}\n")).map_err(|error| {
                (
                    "The export was written, but nym could not print where",
                    error,
                )
            })
        };
        Ok::<_, String>(written)
    };
    match app::unless_signalled(&mut signals, work).await {
        Err(number) => 128 + number,
        Ok(Err(reason)) => app::fail(&reason),
        Ok(Ok(Ok(()))) => 0,
        Ok(Ok(Err((_, error)))) if stdio::is_closed_pipe(&error) => CLOSED_PIPE,
        Ok(Ok(Err((what, error)))) => app::fail(&format!("{what}: {}.", io_reason(&error))),
    }
}

/// An export on standard output, ending in a line break. A pipe or a file
/// gets it exactly; a terminal gets it cleaned, since what people and
/// programs wrote into a thread would act on it. On a thread of its own: a
/// reader that has stopped reading must not hold up a signal.
async fn print(mut text: String) -> io::Result<()> {
    if !text.ends_with('\n') {
        text.push('\n');
    }
    if io::stdout().is_terminal() {
        text = sanitize(&text).into_owned();
    }
    tokio::task::spawn_blocking(move || stdio::out(&text))
        .await
        .unwrap_or_else(|_| Err(io::Error::other("the write stopped unexpectedly")))
}

/// The flags as `/export` takes them: a format named wins over the file's
/// extension, and with neither it is JSON.
fn export_args(args: &Args) -> ExportArgs {
    let named = args.format.and_then(|format| match format {
        args::Format::Json => Some(Format::Json),
        args::Format::Md => Some(Format::Markdown),
        args::Format::Jsonl => Some(Format::Lines),
        args::Format::Plain => None,
    });
    ExportArgs {
        format: named
            .or_else(|| args.output.as_deref().and_then(Format::of_file))
            .unwrap_or(Format::Json),
        output: args.output.clone(),
        sanitize: false,
        force: args.force,
    }
}
