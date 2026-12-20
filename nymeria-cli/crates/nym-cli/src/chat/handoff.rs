//! What a program the session hands the terminal to (the editor, the
//! pager) works on: a private temporary file ([`TempFile`]).
//!
//! The handoff itself is the loop's (`chat/mod.rs`): stop reading input,
//! suspend the terminal, run the program on the blocking pool, and
//! afterwards the reverse. The loop keeps the file while the program runs,
//! so it is removed on every way out, also when a signal ends the session
//! with the program still open.

use std::fs::{self, OpenOptions};
use std::io::Write as _;
use std::path::{Path, PathBuf};

/// Text in a file, in a directory only this user can enter. Both are
/// removed when this is dropped, with whatever else the program left in the
/// directory (an editor's backup copy, a swap file).
pub struct TempFile {
    directory: PathBuf,
    path: PathBuf,
}

impl TempFile {
    /// `text` in a file called `name`. `Err` is a sentence for the user.
    pub fn create(name: &str, text: &str) -> Result<Self, String> {
        let prepared = (|| {
            let directory = private_directory()?;
            let path = directory.join(name);
            // From here on the directory is removed on failure too.
            let file = Self { directory, path };
            let mut options = OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt as _;
                options.mode(0o600);
            }
            options.open(&file.path)?.write_all(text.as_bytes())?;
            Ok::<_, std::io::Error>(file)
        })();
        prepared.map_err(|error| format!("could not prepare a file ({error})"))
    }

    pub fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempFile {
    fn drop(&mut self) {
        // The directory was made here, for this file, under a name nobody
        // else had: all of it is this client's to remove.
        let _ = fs::remove_dir_all(&self.directory);
    }
}

/// A new directory under the system's temporary one, for its owner only.
/// `create_dir` fails when the name exists, so a directory someone else
/// prepared is never used.
fn private_directory() -> std::io::Result<PathBuf> {
    use std::hash::{BuildHasher as _, RandomState};
    let base = std::env::temp_dir();
    let mut last = None;
    for attempt in 0..8_u32 {
        // The standard library seeds each `RandomState` from the system's
        // random source.
        let random = RandomState::new().hash_one((std::process::id(), attempt));
        let directory = base.join(format!("nym-handoff-{random:016x}"));
        // Only the Unix build changes it.
        #[cfg_attr(not(unix), allow(unused_mut))]
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt as _;
            builder.mode(0o700);
        }
        match builder.create(&directory) {
            Ok(()) => return Ok(directory),
            Err(error) => last = Some(error),
        }
    }
    Err(last.unwrap_or_else(|| std::io::Error::other("no temporary directory")))
}
