//! `nym --export <thread>`: one thread written to a file, through the same
//! code as the session's `/export` (D104, D126, D194), and the line that
//! says where. It needs no terminal.

use crate::app::{self, CLOSED_PIPE, Settings};
use crate::args::{self, Args};
use crate::chat::{self, ExportRequest};
use crate::config::Ambient;
use crate::connect::connect;
use crate::export::{ExportArgs, Format};
use crate::signals::Signals;
use crate::stdio;

pub async fn run(settings: &Settings, args: &Args, reference: &str) -> u8 {
    let mut signals = match Signals::install() {
        Ok(signals) => signals,
        Err(error) => return app::fail(&format!("could not start: {error}")),
    };
    let work = async {
        let live = connect(&settings.connection, settings.local.as_ref())
            .await
            .map_err(|problem| problem.message)?;
        for warning in &live.warnings {
            stdio::err_line(warning);
        }
        let thread = app::named(&live.client, reference, "export").await?;
        let request = ExportRequest {
            thread_id: thread.id,
            args: export_args(args),
        };
        chat::export(live.client, request, Ambient::from_process().home).await
    };
    let said = match app::unless_signalled(&mut signals, work).await {
        Err(number) => return 128 + number,
        Ok(Err(reason)) => return app::fail(&reason),
        Ok(Ok(said)) => said,
    };
    match stdio::out(&format!("{said}\n")) {
        Ok(()) => 0,
        Err(error) if stdio::is_closed_pipe(&error) => CLOSED_PIPE,
        Err(error) => app::fail(&format!("could not say where it was written: {error}")),
    }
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
