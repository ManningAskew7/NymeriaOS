//! `@file` attachments, the part that asks the disk: which tokens of a
//! message name files and whether each may be sent (on Enter), the files
//! read when the message is sent, and the entries an `@path` being
//! completed may name. Every function here blocks; callers run them off
//! the event loop. The rules are `nym_core::attach`'s.
//!
//! A file is checked on Enter in the Python client's order (it exists, is
//! a file, can be opened, its type and size are accepted) without reading
//! it, and read only when its message is sent, so a message that waits
//! holds paths, never bytes. The bytes go straight into the request's
//! attachments: nothing else keeps them.

use std::fs::{self, File};
use std::io::{self, Read as _};
use std::path::{MAIN_SEPARATOR, Path, PathBuf};

use nym_core::attach::{self, Accepted, OnDisk};
use nym_protocol::Attachment;

/// Directory entries read for one completion at most, and candidates
/// offered: a huge directory costs a bounded walk and a short menu.
const MAX_SCANNED: usize = 10_000;
const MAX_SHOWN: usize = 200;

/// What a submit asks the disk.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Check {
    /// A typed line: which `@` tokens name files, and whether each may be
    /// sent.
    Line(String),
    /// Files to send again (`/retry`).
    Files(Vec<PathBuf>),
}

impl Check {
    /// The message and its files (`Files` leaves the message empty), or
    /// the first problem, in the Python client's words.
    pub fn run(self, cwd: &Path, home: Option<&Path>) -> Result<Checked, String> {
        match self {
            Self::Line(line) => check_line(&line, cwd, home),
            Self::Files(files) => {
                check_files(&files)?;
                Ok(Checked {
                    message: String::new(),
                    files,
                })
            }
        }
    }
}

/// A message whose files may all be sent.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Checked {
    /// What is sent as the message's text.
    pub message: String,
    /// The files, resolved, in the order typed.
    pub files: Vec<PathBuf>,
}

/// Reads `line`'s `@` tokens against the disk and checks every file it
/// names. `Err` is the first problem, in the Python client's words.
fn check_line(line: &str, cwd: &Path, home: Option<&Path>) -> Result<Checked, String> {
    let parsed = attach::parse(line, cwd, home, on_disk);
    check_files(&parsed.files)?;
    Ok(Checked {
        message: parsed.message,
        files: parsed.files,
    })
}

/// Checks each file in order, as on Enter. `Err` is the first problem.
fn check_files(files: &[PathBuf]) -> Result<(), String> {
    for path in files {
        stat(path)?;
    }
    Ok(())
}

/// Reads every file, checking each again: one may have changed, or gone,
/// since its message was typed. `Err` is the first problem.
pub fn read_files(files: &[PathBuf]) -> Result<Vec<Attachment>, String> {
    files.iter().map(|path| read(path)).collect()
}

/// What is at `path`: a link is followed, and a path that cannot be asked
/// about names nothing.
fn on_disk(path: &Path) -> OnDisk {
    match fs::metadata(path) {
        Err(_) => OnDisk::Nothing,
        Ok(metadata) if metadata.is_file() => OnDisk::File,
        Ok(_) => OnDisk::Other,
    }
}

/// The entries `prefix` (the `@path` typed so far, quotes off) may go on
/// to name, written as it was typed: its directory part kept (`~` too),
/// then the entry's name, a directory's ending in `/`. Hidden
/// entries only when the name typed starts with a dot; sorted; bounded.
/// A directory that cannot be read lists nothing.
pub fn complete(prefix: &str, cwd: &Path, home: Option<&Path>) -> Vec<String> {
    let typed = if prefix == "~" { "~/" } else { prefix };
    let split = typed
        .rfind(['/', MAIN_SEPARATOR])
        .map_or(0, |separator| separator + 1);
    let (directory, start) = typed.split_at(split);
    let listed = if directory.is_empty() {
        cwd.to_path_buf()
    } else {
        attach::resolve(directory, cwd, home)
    };
    let Ok(entries) = fs::read_dir(&listed) else {
        return Vec::new();
    };
    let mut found: Vec<String> = entries
        .take(MAX_SCANNED)
        .filter_map(Result::ok)
        .filter_map(|entry| {
            // A name that is not text cannot be typed back.
            let name = entry.file_name().into_string().ok()?;
            let shown =
                name.starts_with(start) && (!name.starts_with('.') || start.starts_with('.'));
            shown.then(|| {
                // A link to a directory is one to complete into.
                let marker = if entry.path().is_dir() { "/" } else { "" };
                format!("{directory}{name}{marker}")
            })
        })
        .collect();
    found.sort();
    found.truncate(MAX_SHOWN);
    found
}

/// A file as Enter checks it: its name, and what it may be sent as.
fn stat(path: &Path) -> Result<(String, Accepted), String> {
    let metadata = fs::metadata(path).map_err(|_| attach::not_found(path))?;
    if !metadata.is_file() {
        return Err(attach::not_a_file(path));
    }
    File::open(path).map_err(|error| attach::unreadable(path, &reason(&error)))?;
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    let accepted = attach::check(None, &name, metadata.len())?;
    Ok((name, accepted))
}

fn read(path: &Path) -> Result<Attachment, String> {
    let (name, accepted) = stat(path)?;
    let mut bytes = Vec::new();
    File::open(path)
        // One more than the cap: a file that grew past it is refused below
        // without reading the rest.
        .and_then(|file| {
            file.take(accepted.kind.max_bytes() + 1)
                .read_to_end(&mut bytes)
        })
        .map_err(|error| attach::unreadable(path, &reason(&error)))?;
    attach::check(None, &name, bytes.len() as u64)?;
    Ok(Attachment::new(
        accepted.kind.wire(),
        &accepted.mime_type,
        &name,
        &bytes,
    ))
}

/// The system's reason, without the error number this client's I/O
/// library appends (`Permission denied`, as Python says it).
fn reason(error: &io::Error) -> String {
    let text = error.to_string();
    match text.rfind(" (os error ") {
        Some(at) if text.ends_with(')') => text[..at].to_owned(),
        _ => text,
    }
}

#[cfg(test)]
mod tests;
