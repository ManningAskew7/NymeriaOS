//! The work behind `/export`, `/import` and `/artifacts download`, beside
//! the session loop: the requests, and the files (through `files.rs`, which
//! never writes over a file unasked). Each answers with what to show.

use std::path::PathBuf;
use std::time::SystemTime;

use nym_core::text::{self, counted, sanitize, size};
use nym_protocol::Client;
use serde_json::Value;

use super::model::{DownloadRequest, ExportRequest, Saved};
use crate::export::{self, Export, Format, Imported};
use crate::files::{self, FILE_LIMIT, Pending};

/// An export's text, and how much is in it.
struct Rendered {
    text: String,
    messages: usize,
    format: Format,
}

impl Rendered {
    /// The answer: what was exported. Where to follows it.
    fn said(&self) -> String {
        format!(
            "Exported {} ({}, {}) to",
            counted(self.messages, "message", "messages"),
            self.format.name(),
            size(self.text.len() as u64)
        )
    }
}

/// `/export`: the thread written to a file in the format asked for. The
/// destination is checked first, so a refusal costs no request.
pub async fn export(
    client: Client,
    request: ExportRequest,
    home: Option<PathBuf>,
) -> Result<Saved, String> {
    let now = SystemTime::now();
    let args = &request.args;
    let name = files::safe_name(&export::default_name(&request.thread_id, args.format, now));
    let dest = files::destination(args.output.as_deref(), &name, home.as_deref());
    let force = args.force;
    files::check_free(&dest, force).map_err(|error| capitalized(&error))?;
    let rendered = render(&client, request, now).await?;
    blocking(move || {
        let path =
            files::save(&dest, &rendered.text, force).map_err(|error| capitalized(&error))?;
        Ok(Saved {
            said: rendered.said(),
            path: files::shown(&path),
        })
    })
    .await
}

/// `nym --export -o -`: the same text for standard output, and the answer.
pub async fn export_text(
    client: Client,
    request: ExportRequest,
) -> Result<(String, String), String> {
    let rendered = render(&client, request, SystemTime::now()).await?;
    let said = format!("{} standard output.", rendered.said());
    Ok((rendered.text, said))
}

/// Reads the history and the thread's row, and writes them in the format
/// asked for.
async fn render(
    client: &Client,
    request: ExportRequest,
    now: SystemTime,
) -> Result<Rendered, String> {
    let ExportRequest { thread_id, args } = request;
    let (history, rows) = tokio::join!(client.history(&thread_id, true), client.thread_rows());
    let history = history.map_err(|error| failed("Could not read the thread's history", &error))?;
    // The rest is work on the whole thread: off the session's thread, which
    // draws and reads keys meanwhile.
    blocking(move || {
        let mut messages: Vec<Value> = history
            .messages
            .iter()
            .filter_map(|raw| serde_json::from_str::<Value>(raw.get()).ok())
            .filter(Value::is_object)
            .collect();
        if args.sanitize {
            messages = export::sanitize_messages(messages);
        }
        // The row is only the title and metadata: a list that cannot be
        // read leaves them out, as in the Python client.
        let row = rows.ok().and_then(|rows| {
            rows.into_iter().find(|row| {
                ["thread_id", "id"]
                    .iter()
                    .filter_map(|key| row.get(*key).and_then(Value::as_str))
                    .find(|id| !id.is_empty())
                    == Some(thread_id.as_str())
            })
        });
        let title = export::title(row.as_ref());
        let text = export::render(
            &Export {
                thread_id: &thread_id,
                title: &title,
                messages: &messages,
                row: row.as_ref(),
                now,
            },
            args.format,
        );
        Ok(Rendered {
            text,
            messages: messages.len(),
            format: args.format,
        })
    })
    .await
}

/// `/import`: the named file read (at most [`FILE_LIMIT`]), then a new
/// thread claimed under its title. Only the title goes to the backend, as
/// in the Python client.
pub async fn import(
    client: Client,
    path: String,
    thread_id: String,
    home: Option<PathBuf>,
) -> Result<(String, Imported, String), String> {
    let source = files::expand(&path, home.as_deref());
    let file_name = source
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    let text = tokio::task::spawn_blocking(move || files::read_text(&source, FILE_LIMIT))
        .await
        .map_err(|_| "Something went wrong while reading the file.".to_owned())??;
    let imported = export::read_import(&text, &file_name)?;
    client
        .claim_titled(&thread_id, &imported.title)
        .await
        .map_err(|error| failed("Could not start the new thread", &error))?;
    Ok((thread_id, imported, file_name))
}

/// `/artifacts download`: the file streamed into a private temporary file
/// where it goes, at most [`FILE_LIMIT`], then put in place. Nothing is
/// left behind by a refusal or a failure.
pub async fn download(
    client: Client,
    request: DownloadRequest,
    home: Option<PathBuf>,
) -> Result<Saved, String> {
    let name = files::safe_name(&request.name);
    let dest = files::destination(request.output.as_deref(), &name, home.as_deref());
    files::check_free(&dest, request.force).map_err(|error| capitalized(&error))?;
    let failed = |error: &dyn std::fmt::Display| {
        format!(
            "Could not download {}: {}",
            sanitize(&request.path),
            text::sentence(&error.to_string())
        )
    };
    let mut download = client
        .download(&request.path, FILE_LIMIT)
        .await
        .map_err(|error| failed(&error))?;
    // Every file step runs off the session's thread; a failed one drops
    // the pending file there, which removes it.
    let mut pending =
        blocking(move || Pending::create(&dest, FILE_LIMIT).map_err(|error| error.to_string()))
            .await
            .map_err(|error| failed(&error))?;
    while let Some(chunk) = download.chunk().await.map_err(|error| failed(&error))? {
        pending = blocking(move || {
            pending.write(&chunk).map_err(|error| error.to_string())?;
            Ok(pending)
        })
        .await
        .map_err(|error| failed(&error))?;
    }
    let size = pending.size();
    let force = request.force;
    let path = blocking(move || pending.place(force).map_err(|error| error.to_string()))
        .await
        .map_err(|error| failed(&error))?;
    Ok(Saved {
        said: format!(
            "Downloaded {} ({}, {}) to",
            sanitize(&name),
            text::size(size),
            sanitize(&download.content_type)
        ),
        path: files::shown(&path),
    })
}

/// `work` on a thread for blocking work. Its answer, or a sentence when the
/// thread was lost.
async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    tokio::task::spawn_blocking(work)
        .await
        .unwrap_or_else(|_| Err("Something went wrong while writing the file.".to_owned()))
}

/// `what` failed, and why.
fn failed(what: &str, error: &nym_protocol::Error) -> String {
    text::sentence(&format!("{what}: {error}"))
}

/// A save refusal as a sentence of its own.
fn capitalized(error: &files::SaveError) -> String {
    let text = error.to_string();
    let mut chars = text.chars();
    chars.next().map_or_else(String::new, |first| {
        format!("{}{}.", first.to_uppercase(), chars.as_str())
    })
}

#[cfg(test)]
mod tests;
