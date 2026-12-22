//! Files the user asked for: where one goes, a name from the server made
//! safe to create, writing one without ever going over a file (or through
//! a link) unasked, and reading one within a bound.
//!
//! A file is written into a private temporary file beside where it goes,
//! then put in place in one step: a hard link, which fails when anything is
//! there (a dangling link included) and never follows a link, or, with
//! `--force`, a rename, which replaces what is there (a link itself, not
//! what it points at). A file never placed is removed.
//!
//! The client's own files (`cli.json`, the history, the kept catalog) are
//! written the same way by [`write_private`], which always replaces and
//! follows a link the user made of one.

use std::fs::{File, OpenOptions};
use std::io::{self, Read as _, Write as _};
use std::path::{Path, PathBuf};

use nym_core::text::{one_line, size};
use nym_protocol::without_os_code;

/// The most a downloaded or imported file may hold (Python's cap on a
/// download). An export has no cap.
pub const FILE_LIMIT: u64 = 50 * 1024 * 1024;
/// A name longer than this, in bytes, is cut (most file systems take 255).
const NAME_LIMIT: usize = 200;
/// Names Windows keeps for devices, whatever the extension: its list on
/// "Naming Files, Paths, and Namespaces", superscript digits included, and
/// the console's two.
const DEVICE_NAMES: [&str; 32] = [
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM0",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "COM\u{b9}",
    "COM\u{b2}",
    "COM\u{b3}",
    "LPT0",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
    "LPT\u{b9}",
    "LPT\u{b2}",
    "LPT\u{b3}",
    "CONIN$",
    "CONOUT$",
];

/// A server-given name as one path component that is safe to create: its
/// last segment only, no separators or control characters, no characters
/// Windows refuses, no leading dot (no hidden file), trailing dots and
/// spaces trimmed, never `.` or `..`, a Windows device name prefixed with
/// `_`, at most 200 bytes. Nothing left: `artifact`.
pub fn safe_name(raw: &str) -> String {
    let last = raw.rsplit(['/', '\\']).next().unwrap_or_default();
    let cleaned: String = last
        .chars()
        .map(|character| {
            if character.is_control()
                || matches!(character, '<' | '>' | ':' | '"' | '|' | '?' | '*')
            {
                '_'
            } else {
                character
            }
        })
        .collect();
    let mut name = cleaned
        .trim_start_matches(['.', ' '])
        .trim_end_matches(['.', ' '])
        .to_owned();
    if name.len() > NAME_LIMIT {
        let mut end = NAME_LIMIT;
        while !name.is_char_boundary(end) {
            end -= 1;
        }
        name.truncate(end);
        name = name.trim_end_matches(['.', ' ']).to_owned();
    }
    if name.is_empty() {
        return "artifact".to_owned();
    }
    let stem = name.split('.').next().unwrap_or_default();
    if DEVICE_NAMES
        .iter()
        .any(|device| device.eq_ignore_ascii_case(stem.trim_end()))
    {
        name.insert(0, '_');
    }
    name
}

/// Where a file goes: `output` as typed (`~` expanded), else `name` in the
/// working directory. An `output` that is a directory, or ends with a
/// separator, takes `name` inside it.
pub fn destination(output: Option<&str>, name: &str, home: Option<&Path>) -> PathBuf {
    let Some(output) = output.filter(|output| !output.trim().is_empty()) else {
        return PathBuf::from(name);
    };
    let path = expand(output, home);
    if output.ends_with(['/', '\\']) || path.is_dir() {
        path.join(name)
    } else {
        path
    }
}

/// `path` as typed, a leading `~` taken as the home directory.
pub fn expand(path: &str, home: Option<&Path>) -> PathBuf {
    match (path.strip_prefix('~'), home) {
        (Some(""), Some(home)) => home.to_path_buf(),
        (Some(rest), Some(home)) if rest.starts_with(['/', '\\']) => home.join(&rest[1..]),
        _ => PathBuf::from(path),
    }
}

/// The path as the answer shows it: absolute, when it can be made so.
pub fn shown(path: &Path) -> String {
    let path = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    one_line(&path.display().to_string())
}

/// The system's reason for a failed file or process step, without the
/// error number the standard library adds: `Permission denied`.
pub fn io_reason(error: &io::Error) -> String {
    without_os_code(&error.to_string()).to_owned()
}

/// Why a file was not saved.
#[derive(Debug)]
pub enum SaveError {
    /// Something is there, and `--force` was not given.
    Exists(PathBuf),
    /// What is there is no file: a pipe, a device, a directory. Never
    /// replaced, so `--force` is no advice.
    NotAFile(PathBuf),
    /// More than the limit arrived. A second guard: a download's own limit
    /// (`Client::download`) refuses it before it gets here.
    TooLarge(u64),
    Io(PathBuf, io::Error),
}

impl std::fmt::Display for SaveError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Exists(path) => write!(
                f,
                "{} already exists; add --force to replace it",
                shown(path)
            ),
            Self::NotAFile(path) => write!(
                f,
                "{} exists and is not a regular file, so it was left alone",
                shown(path)
            ),
            Self::TooLarge(limit) => write!(f, "the file is larger than {}", size(*limit)),
            Self::Io(path, error) => {
                write!(f, "could not write {}: {}", shown(path), io_reason(error))
            }
        }
    }
}

/// Refuses a destination that is already there: one that is not a file, or
/// a link to such, always; a file or a link (one that points nowhere
/// included) unless `force`. Checked before any work, and again when the
/// file is put in place.
pub fn check_free(dest: &Path, force: bool) -> Result<(), SaveError> {
    if dest.symlink_metadata().is_err() {
        return Ok(());
    }
    if dest.metadata().is_ok_and(|there| !there.is_file()) {
        return Err(SaveError::NotAFile(dest.to_path_buf()));
    }
    if force {
        Ok(())
    } else {
        Err(SaveError::Exists(dest.to_path_buf()))
    }
}

/// The directory `path` is in.
fn parent_of(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."))
}

/// Creates a temporary file beside `dest`, readable by its owner alone from
/// the start: `.<name>.<process>-<n>.<suffix>`. The name is one no other
/// write has: another may be running in this directory, and a file a crash
/// left behind is never taken over.
fn temp_beside(dest: &Path, suffix: &str) -> io::Result<(File, PathBuf)> {
    let name = dest
        .file_name()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "not a file path"))?;
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    for attempt in 0..100_u32 {
        let mut temp_name = std::ffi::OsString::from(".");
        temp_name.push(name);
        temp_name.push(format!(".{}-{attempt}.{suffix}", std::process::id()));
        let temp = parent_of(dest).join(temp_name);
        match options.open(&temp) {
            Ok(file) => return Ok((file, temp)),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "no free temporary name beside it",
    ))
}

/// A file being written: a private temporary file beside its destination,
/// removed unless [`Pending::place`] put it there.
pub struct Pending {
    dest: PathBuf,
    temp: PathBuf,
    file: Option<File>,
    written: u64,
    limit: u64,
}

impl Pending {
    /// Creates the temporary file (and the destination's missing parent
    /// directories) for at most `limit` bytes.
    pub fn create(dest: &Path, limit: u64) -> Result<Self, SaveError> {
        let fail = |error| SaveError::Io(dest.to_path_buf(), error);
        std::fs::create_dir_all(parent_of(dest)).map_err(fail)?;
        let (file, temp) = temp_beside(dest, "part").map_err(fail)?;
        Ok(Self {
            dest: dest.to_path_buf(),
            temp,
            file: Some(file),
            written: 0,
            limit,
        })
    }

    pub fn write(&mut self, bytes: &[u8]) -> Result<(), SaveError> {
        self.written += bytes.len() as u64;
        if self.written > self.limit {
            return Err(SaveError::TooLarge(self.limit));
        }
        let file = self
            .file
            .as_mut()
            .ok_or_else(|| SaveError::Io(self.dest.clone(), io::Error::other("already closed")))?;
        file.write_all(bytes)
            .map_err(|error| SaveError::Io(self.dest.clone(), error))
    }

    /// Bytes written so far.
    pub const fn size(&self) -> u64 {
        self.written
    }

    /// Puts the file in place: never over anything unless `force`, never
    /// through a link. Returns where it is.
    pub fn place(mut self, force: bool) -> Result<PathBuf, SaveError> {
        let fail = |error| SaveError::Io(self.dest.clone(), error);
        if let Some(file) = self.file.take() {
            file.sync_all().map_err(fail)?;
        }
        if force {
            check_free(&self.dest, true)?;
            std::fs::rename(&self.temp, &self.dest).map_err(fail)?;
        } else {
            match std::fs::hard_link(&self.temp, &self.dest) {
                Ok(()) => {}
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                    return Err(SaveError::Exists(self.dest.clone()));
                }
                // A file system without hard links: the same check, then a
                // rename (the window between them is the user's own).
                Err(_) => {
                    check_free(&self.dest, false)?;
                    std::fs::rename(&self.temp, &self.dest).map_err(fail)?;
                }
            }
        }
        // The link made, the temporary name goes (a rename left none).
        let _ = std::fs::remove_file(&self.temp);
        Ok(self.dest.clone())
    }
}

impl Drop for Pending {
    fn drop(&mut self) {
        drop(self.file.take());
        // After a placing rename this names nothing.
        let _ = std::fs::remove_file(&self.temp);
    }
}

/// Writes `text` to `dest` as [`Pending`] does: never over anything unless
/// `force`. Returns where it is.
pub fn save(dest: &Path, text: &str, force: bool) -> Result<PathBuf, SaveError> {
    check_free(dest, force)?;
    let mut pending = Pending::create(dest, u64::MAX)?;
    pending.write(text.as_bytes())?;
    pending.place(force)
}

/// Writes `bytes` to `path` through a temporary file in the same
/// directory, then renames it into place. The temporary file is created
/// owner-only, so the token is never readable by others, not even briefly.
/// A directory this call creates is owner-only too; an existing one keeps
/// its permissions. A `path` that is a symbolic link stays one: the file it
/// names is replaced, as the Python client's write in place changes it.
pub(crate) fn write_private(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let path = &link_target(path)?;
    let parent = parent_of(path);
    if !parent.exists() {
        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
        builder.create(parent)?;
    }
    let (mut file, temp) = temp_beside(path, "tmp")?;
    let result = (|| {
        file.write_all(bytes)?;
        file.sync_all()?;
        std::fs::rename(&temp, path)
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(&temp);
    }
    result
}

/// The file `path` names once every symbolic link is followed; `path`
/// itself when it is no link or does not exist.
fn link_target(path: &Path) -> io::Result<PathBuf> {
    let mut path = path.to_path_buf();
    // The kernel's own limit on links in one lookup.
    for _ in 0..40 {
        match std::fs::symlink_metadata(&path) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                let target = std::fs::read_link(&path)?;
                path = match path.parent() {
                    Some(parent) if target.is_relative() => parent.join(target),
                    _ => target,
                };
            }
            _ => return Ok(path),
        }
    }
    Err(io::Error::other("too many levels of symbolic links"))
}

/// Reads the file at `path` (the one named, links followed as the user
/// typed them) as text, at most `limit` bytes. `Err` is the answer.
pub fn read_text(path: &Path, limit: u64) -> Result<String, String> {
    let shown = one_line(&path.display().to_string());
    if !path.is_file() {
        return Err(format!("There is no file at {shown}."));
    }
    let failed = |error: io::Error| format!("Could not read {shown}: {}.", io_reason(&error));
    let file = File::open(path).map_err(failed)?;
    let mut bytes = Vec::new();
    file.take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(failed)?;
    if bytes.len() as u64 > limit {
        return Err(format!(
            "{shown} is larger than {}, the most nym reads.",
            size(limit)
        ));
    }
    String::from_utf8(bytes).map_err(|_| format!("Could not read {shown}: it is not UTF-8 text."))
}

#[cfg(test)]
mod tests;
