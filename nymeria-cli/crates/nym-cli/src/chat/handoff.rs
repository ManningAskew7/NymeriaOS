//! What a program the session hands the terminal to (the editor, the
//! pager) works on: a private temporary file ([`TempFile`]), and how the
//! program ended ([`Ran`]).
//!
//! The handoff itself is the loop's (`chat/mod.rs`): stop reading input,
//! suspend the terminal, run the program on the blocking pool, and
//! afterwards the reverse. The loop keeps the file while the program runs,
//! so it is removed on every way out, also when a signal ends the session
//! with the program still open, and when the process ends without the loop
//! ([`remove_on_panic`], [`remove_live`]).

use std::fs::{self, OpenOptions};
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::ExitStatus;
use std::sync::{Mutex, Once, PoisonError};

use crate::files::io_reason;

/// How a program the terminal was handed to ended.
#[derive(Debug, PartialEq, Eq)]
pub struct Ran {
    /// `Err` is a sentence for the user.
    pub result: Result<(), String>,
    /// It did not end on its own terms (a signal ended it, or the shell it
    /// ran in reports one as 128 plus its number), so whatever it switched
    /// on in the terminal may still be on.
    pub abandoned: bool,
}

impl Ran {
    /// It could not be started or waited for: it changed nothing.
    pub const fn failed(reason: String) -> Self {
        Self {
            result: Err(reason),
            abandoned: false,
        }
    }

    /// It ended with `status`; `failure` says a status that is not success,
    /// from the words for it ([`ending`]).
    pub fn ended(status: ExitStatus, failure: impl FnOnce(String) -> String) -> Self {
        Self {
            result: if status.success() {
                Ok(())
            } else {
                Err(failure(ending(status)))
            },
            abandoned: status.code().is_none_or(|code| code > 128),
        }
    }
}

/// How a program ended, as a sentence goes on after its name.
pub fn ending(status: ExitStatus) -> String {
    status.code().map_or_else(
        || "was ended by a signal".to_owned(),
        |code| format!("ended with exit status {code}"),
    )
}

/// The directories of the files alive now. A panic ends the process
/// without running destructors (the terminal's panic hook exits), and so
/// does a signal the session does not hear, so [`remove_live`] removes
/// these.
static LIVE: Mutex<Vec<PathBuf>> = Mutex::new(Vec::new());

/// Has a panic remove every [`TempFile`] alive, before the hooks installed
/// earlier run (the terminal's restores it and ends the process).
pub fn remove_on_panic() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        let earlier = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            remove_live();
            earlier(info);
        }));
    });
}

/// Removes every [`TempFile`] alive, for a process about to end without
/// its destructors. Never waits.
pub fn remove_live() {
    remove_all(&LIVE);
}

/// Removes every directory listed. Never waits: a panic while the list is
/// held must not hang the process.
fn remove_all(live: &Mutex<Vec<PathBuf>>) {
    let directories = match live.try_lock() {
        Ok(directories) => directories,
        Err(std::sync::TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
        Err(std::sync::TryLockError::WouldBlock) => return,
    };
    for directory in directories.iter() {
        let _ = fs::remove_dir_all(directory);
    }
}

fn live() -> std::sync::MutexGuard<'static, Vec<PathBuf>> {
    LIVE.lock().unwrap_or_else(PoisonError::into_inner)
}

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
            live().push(directory.clone());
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
        prepared
            .map_err(|error| format!("Could not prepare a temporary file: {}.", io_reason(&error)))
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
        live().retain(|directory| *directory != self.directory);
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_live_file_is_listed_for_a_panic_until_it_is_dropped() {
        let file = TempFile::create("listed.txt", "text").expect("created");
        let directory = file.path().parent().expect("its directory").to_owned();
        assert!(live().contains(&directory));
        drop(file);
        assert!(!live().contains(&directory) && !directory.exists());
    }

    #[test]
    fn the_listed_directories_are_removed_even_from_a_poisoned_list() {
        let first = TempFile::create("one.txt", "1").expect("created");
        let second = TempFile::create("two.txt", "2").expect("created");
        let list = std::sync::Arc::new(Mutex::new(
            [&first, &second]
                .iter()
                .map(|file| file.path().parent().expect("a directory").to_owned())
                .collect::<Vec<_>>(),
        ));
        let poisoner = std::sync::Arc::clone(&list);
        let _ = std::thread::spawn(move || {
            let _held = poisoner.lock();
            panic!("poisons the list");
        })
        .join();
        remove_all(&list);
        assert!(!first.path().exists() && !second.path().exists());
        // A list another thread holds is left: a panic never waits.
        let held = list.lock().unwrap_or_else(PoisonError::into_inner);
        let (done, finished) = std::sync::mpsc::channel();
        let other = std::sync::Arc::clone(&list);
        std::thread::spawn(move || {
            remove_all(&other);
            let _ = done.send(());
        });
        assert!(
            finished
                .recv_timeout(std::time::Duration::from_secs(5))
                .is_ok(),
            "it did not wait for the list"
        );
        drop(held);
    }

    /// Run alone in a child process by the test below: a panic with a file
    /// alive.
    #[test]
    #[ignore = "run by a_panic_removes_the_files_of_a_handoff"]
    fn panics_with_a_file_alive() {
        let Some(report) = std::env::var_os("NYM_HANDOFF_PANIC_REPORT") else {
            return;
        };
        // As the terminal's hook does: the process ends, nothing unwinds.
        std::panic::set_hook(Box::new(|_| std::process::exit(101)));
        remove_on_panic();
        let file = TempFile::create("transcript.txt", "the whole conversation").expect("created");
        fs::write(report, file.path().to_string_lossy().as_bytes()).expect("reported");
        panic!("a panic during the handoff");
    }

    #[test]
    fn a_panic_removes_the_files_of_a_handoff() {
        let dir = crate::test_dir::TestDir::new("handoff-panic-report");
        let report = dir.join("report");
        let run = std::process::Command::new(std::env::current_exe().expect("this test binary"))
            .args([
                "--exact",
                "chat::handoff::tests::panics_with_a_file_alive",
                "--ignored",
                "--test-threads=1",
            ])
            .env("NYM_HANDOFF_PANIC_REPORT", &report)
            .output()
            .expect("ran");
        let path = PathBuf::from(fs::read_to_string(&report).expect("the file's path"));
        assert!(!run.status.success(), "it panicked");
        assert!(path.ends_with("transcript.txt"), "{}", path.display());
        assert!(
            !path.parent().expect("its directory").exists(),
            "removed by the panic"
        );
    }
}
