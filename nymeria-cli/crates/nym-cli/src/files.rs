//! Files the user asked for: where one goes, a name from the server made
//! safe to create, writing one without ever going over a file (or through
//! a link) unasked, and reading one within a bound.
//!
//! A file is written into a private temporary file beside where it goes,
//! then put in place in one step: a hard link, which fails when anything is
//! there (a dangling link included) and never follows a link, or, with
//! `--force`, a rename, which replaces what is there (a link itself, not
//! what it points at). A file never placed is removed.

use std::fs::{File, OpenOptions};
use std::io::{self, Read as _, Write as _};
use std::path::{Path, PathBuf};

use nym_core::text::{one_line, size};
use nym_protocol::without_os_code;

/// The most a saved or read file may hold (Python's cap on a download).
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
    /// More than the limit arrived.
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
        let parent = dest
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        std::fs::create_dir_all(parent).map_err(fail)?;
        let name = dest.file_name().ok_or_else(|| {
            fail(io::Error::new(
                io::ErrorKind::InvalidInput,
                "not a file path",
            ))
        })?;
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        // A unique name: another save into this directory may be running.
        for attempt in 0..100_u32 {
            let mut temp_name = std::ffi::OsString::from(".");
            temp_name.push(name);
            temp_name.push(format!(".{}-{attempt}.part", std::process::id()));
            let temp = parent.join(temp_name);
            match options.open(&temp) {
                Ok(file) => {
                    return Ok(Self {
                        dest: dest.to_path_buf(),
                        temp,
                        file: Some(file),
                        written: 0,
                        limit,
                    });
                }
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                Err(error) => return Err(fail(error)),
            }
        }
        Err(fail(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "no free temporary name beside it",
        )))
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
