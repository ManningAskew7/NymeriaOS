//! `@file` attachments, the part that asks the disk: which tokens of a
//! message name files and whether each may be sent (on Enter), the files
//! read when the message is sent, and the entries an `@path` being
//! completed may name. Every function here blocks; callers run them off
//! the event loop. The rules are `nym_core::attach`'s.
//!
//! A file is checked on Enter in the Python client's order where it can be
//! (it exists, is a file, can be opened, its type and size are accepted)
//! without reading it, and read only when its message is sent, so a
//! message that waits holds paths, never bytes. Each time it is opened
//! once, without blocking (a pipe or a device would hold a plain open),
//! and checked and read on that one handle. The bytes go straight into the
//! request's attachments: nothing else keeps them.
//!
//! A disk that stops answering (a hung network mount) is given up on after
//! [`DISK_WAIT`] with no answer ([`off_the_loop`]): the path it was asked
//! about is named and nothing is sent.

use std::fs::{self, File};
use std::io::{self, Read as _};
use std::path::{MAIN_SEPARATOR, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use nym_core::attach::{self, Accepted, OnDisk};
use nym_protocol::Attachment;

/// Directory entries read for one completion at most, and candidates
/// offered: a huge directory costs a bounded walk and a short menu.
const MAX_SCANNED: usize = 10_000;
const MAX_SHOWN: usize = 200;

/// How long the disk may go without answering a check or a read (a file
/// looked up, opened, or a piece of it read) before it is given up on.
pub const DISK_WAIT: Duration = Duration::from_secs(15);

/// A read takes a file this much at a time, each piece an answer.
const READ_PIECE: usize = 256 * 1024;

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
    pub fn run(self, cwd: &Path, home: Option<&Path>, asking: &Asking) -> Result<Checked, String> {
        match self {
            Self::Line(line) => check_line(&line, cwd, home, asking),
            Self::Files(files) => {
                for path in &files {
                    open(path, &path.display().to_string(), asking)?;
                }
                Ok(Checked {
                    files,
                    ..Checked::default()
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
    /// What the user is told once it is sent ([`attach::Parsed::notice`]).
    pub notice: Option<String>,
}

/// Reads `line`'s `@` tokens against the disk and checks every file it
/// names. `Err` is the first problem: an unclosed quote, then each file's
/// in order, named as typed.
fn check_line(
    line: &str,
    cwd: &Path,
    home: Option<&Path>,
    asking: &Asking,
) -> Result<Checked, String> {
    let parsed = attach::parse(line, cwd, home, |path| {
        asking.about(&path.display().to_string());
        on_disk(path)
    });
    if let Some(token) = &parsed.unclosed {
        return Err(attach::unclosed(token));
    }
    for (path, typed) in parsed.files.iter().zip(&parsed.typed) {
        open(path, typed, asking)?;
    }
    Ok(Checked {
        notice: parsed.notice(),
        message: parsed.message,
        files: parsed.files,
    })
}

/// Reads every file, checking each again: one may have changed, or gone,
/// since its message was typed. `Err` is the first problem.
pub fn read_files(files: &[PathBuf], asking: &Asking) -> Result<Vec<Attachment>, String> {
    files.iter().map(|path| read(path, asking)).collect()
}

/// What blocking disk work is asking about: the waiting side reads it to
/// tell a disk that is slow from one that stopped answering.
#[derive(Clone, Debug, Default)]
pub struct Asking(Arc<Asked>);

#[derive(Debug, Default)]
struct Asked {
    path: Mutex<String>,
    answers: AtomicU64,
}

impl Asking {
    /// The disk is asked about `shown` next.
    fn about(&self, shown: &str) {
        if let Ok(mut path) = self.0.path.lock() {
            shown.clone_into(&mut path);
        }
        self.answered();
    }

    /// The disk answered something.
    fn answered(&self) {
        self.0.answers.fetch_add(1, Ordering::Relaxed);
    }

    fn answers(&self) -> u64 {
        self.0.answers.load(Ordering::Relaxed)
    }

    fn no_answer(&self) -> String {
        let path = self
            .0
            .path
            .lock()
            .map(|path| path.clone())
            .unwrap_or_default();
        attach::no_answer(&path)
    }
}

/// Runs `work` off the event loop and waits for it as long as the disk
/// keeps answering: `wait` with no answer gives up, naming the path it was
/// asked about. The work is left to finish, or hang, on its own.
pub async fn off_the_loop<T: Send + 'static>(
    wait: Duration,
    work: impl FnOnce(&Asking) -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    let asking = Asking::default();
    let mut task = tokio::task::spawn_blocking({
        let asking = asking.clone();
        move || work(&asking)
    });
    let mut seen = asking.answers();
    loop {
        match tokio::time::timeout(wait, &mut task).await {
            Ok(done) => {
                return done.unwrap_or_else(|_| Err("The files could not be read.".to_owned()));
            }
            Err(_) if asking.answers() == seen => return Err(asking.no_answer()),
            Err(_) => seen = asking.answers(),
        }
    }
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
    // A name that is not text cannot be typed back.
    let names = entries.map(|entry| entry.ok()?.file_name().into_string().ok());
    // A link to a directory is one to complete into.
    candidates(names, directory, start, |name| listed.join(name).is_dir())
}

/// The entries of a listing (`None`: one that cannot be read or typed
/// back) that `start` may go on to name, after `directory` as typed: at
/// most [`MAX_SCANNED`] looked at, sorted, at most [`MAX_SHOWN`] offered.
fn candidates(
    names: impl Iterator<Item = Option<String>>,
    directory: &str,
    start: &str,
    is_dir: impl Fn(&str) -> bool,
) -> Vec<String> {
    let mut found: Vec<String> = names
        .take(MAX_SCANNED)
        .flatten()
        .filter(|name| {
            name.starts_with(start) && (!name.starts_with('.') || start.starts_with('.'))
        })
        .map(|name| {
            let marker = if is_dir(&name) { "/" } else { "" };
            format!("{directory}{name}{marker}")
        })
        .collect();
    found.sort();
    found.truncate(MAX_SHOWN);
    found
}

/// `path` opened once, without blocking, and checked on that handle: a
/// regular file of a type and size that may be sent. `shown` is how the
/// refusal names it. Returns the handle, ready to read, and the file's name
/// and kind.
fn open(path: &Path, shown: &str, asking: &Asking) -> Result<(File, String, Accepted), String> {
    asking.about(shown);
    let file = open_without_blocking(path).map_err(|error| match error.kind() {
        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory => attach::not_found(shown),
        // A directory cannot be opened on every system: its words still
        // say what it is.
        _ if fs::metadata(path).is_ok_and(|metadata| !metadata.is_file()) => {
            attach::not_a_file(shown)
        }
        _ => attach::unreadable(shown, &reason(&error)),
    })?;
    let metadata = file
        .metadata()
        .map_err(|error| attach::unreadable(shown, &reason(&error)))?;
    if !metadata.is_file() {
        return Err(attach::not_a_file(shown));
    }
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    let accepted = attach::check(None, &name, metadata.len())?;
    asking.answered();
    Ok((file, name, accepted))
}

/// Opens `path` to read. On Unix without blocking: a pipe with no writer,
/// or a device, would hold a plain open until something came. A regular
/// file reads the same either way, and is put back to blocking reads.
fn open_without_blocking(path: &Path) -> io::Result<File> {
    let mut options = File::options();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        options.custom_flags(rustix::fs::OFlags::NONBLOCK.bits().cast_signed());
    }
    options.open(path)
}

fn read(path: &Path, asking: &Asking) -> Result<Attachment, String> {
    let shown = path.display().to_string();
    let (file, name, accepted) = open(path, &shown, asking)?;
    #[cfg(unix)]
    rustix::io::ioctl_fionbio(&file, false)
        .map_err(|error| attach::unreadable(&shown, &reason(&error.into())))?;
    let bytes = read_bounded(file, &name, &shown, &accepted, asking)?;
    Ok(Attachment::new(
        accepted.kind.wire(),
        &accepted.mime_type,
        &name,
        &bytes,
    ))
}

/// The bytes of a file checked as `accepted`, read a piece at a time, each
/// piece an answer from the disk. At most one byte past the cap is read: a
/// file that grew past it since it was looked at is refused without
/// reading the rest.
fn read_bounded(
    file: impl io::Read,
    name: &str,
    shown: &str,
    accepted: &Accepted,
    asking: &Asking,
) -> Result<Vec<u8>, String> {
    let mut rest = file.take(accepted.kind.max_bytes() + 1);
    let mut bytes = Vec::new();
    let mut piece = vec![0; READ_PIECE];
    loop {
        match rest.read(&mut piece) {
            Ok(0) => break,
            Ok(read) => {
                bytes.extend_from_slice(&piece[..read]);
                asking.answered();
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(attach::unreadable(shown, &reason(&error))),
        }
    }
    attach::check(None, name, bytes.len() as u64)?;
    Ok(bytes)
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
