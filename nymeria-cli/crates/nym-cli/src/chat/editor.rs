//! The external editor for the draft (Ctrl+X Ctrl+E).
//!
//! The draft goes into a private temporary file ([`TempFile`]), the user's
//! editor runs on it with the terminal handed back completely ([`run`]), and
//! the file's text comes back as the draft. The caller does the handoff
//! (stop reading input, suspend the terminal, and afterwards the reverse)
//! and keeps the file: it is removed when the caller lets go of it, on
//! every way out, also when the session ends while the editor still runs.
//! [`run`] blocks, so it goes on the blocking pool.
//!
//! Which editor: `$VISUAL`, then `$EDITOR`, then `vi` (Notepad on Windows).
//! The setting is a command line, not a path (`code -w`, `emacs -nw`), so a
//! shell runs it with the file as one argument that the shell never parses.

use std::fs::{self, OpenOptions};
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::Command;

/// The most text read back: a draft is a message, not a document.
const MAX_BYTES: u64 = 1024 * 1024;

/// The editor command line from the environment, if one is set.
pub fn configured(var: impl Fn(&str) -> Option<String>) -> Option<String> {
    ["VISUAL", "EDITOR"]
        .into_iter()
        .filter_map(var)
        .map(|value| value.trim().to_owned())
        .find(|value| !value.is_empty())
}

/// Runs the editor on the file and waits for it. `Err` is a sentence for
/// the user; the draft then stays as it was.
pub fn run(file: &Path, editor: Option<&str>) -> Result<(), String> {
    let editor = editor.unwrap_or(DEFAULT_EDITOR);
    let status = command(editor, file)
        .status()
        .map_err(|error| format!("could not run `{editor}` ({error})"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!(
            "`{editor}` ended with {status}; the draft is unchanged"
        ))
    }
}

/// The whole round in one call.
#[cfg(test)]
fn edit(draft: &str, editor: Option<&str>) -> Result<String, String> {
    let file = TempFile::create(draft)?;
    run(file.path(), editor)?;
    file.read()
}

#[cfg(unix)]
const DEFAULT_EDITOR: &str = "vi";
#[cfg(not(unix))]
const DEFAULT_EDITOR: &str = "notepad";

/// The editor's command line run by the shell, with the file passed beside
/// it as an argument, never spliced into it.
#[cfg(unix)]
fn command(editor: &str, file: &Path) -> Command {
    // The shell outlives an interrupt meant for the editor (Ctrl+C in an
    // editor that leaves the terminal's signal keys on reaches the whole
    // foreground group): a shell killed by it would report the editor as
    // ended while it still has the terminal. A trap with an action, unlike
    // an ignored signal, is not passed on to the editor.
    let mut command = Command::new("sh");
    command
        .arg("-c")
        .arg(format!("trap : INT QUIT; {editor} \"$1\""))
        .arg("sh")
        .arg(file);
    command
}

#[cfg(windows)]
fn command(editor: &str, file: &Path) -> Command {
    use std::os::windows::process::CommandExt as _;
    // `cmd /C` takes the rest of the line as it is written, so it is passed
    // raw: the standard quoting would escape the inner quotes in a way
    // `cmd` does not read. The path is quoted and comes from this client
    // (the temporary directory plus a name made here).
    let mut command = Command::new("cmd");
    command
        .arg("/C")
        .raw_arg(format!("\"{editor} \"{}\"\"", file.display()));
    command
}

#[cfg(not(any(unix, windows)))]
fn command(editor: &str, file: &Path) -> Command {
    let mut command = Command::new(editor);
    command.arg(file);
    command
}

/// The draft in a file, in a directory only this user can enter. Both are
/// removed when this is dropped, with whatever else the editor left in the
/// directory (a backup copy of the draft, a swap file).
pub struct TempFile {
    directory: PathBuf,
    path: PathBuf,
}

impl TempFile {
    /// `Err` is a sentence for the user.
    pub fn create(text: &str) -> Result<Self, String> {
        let prepared = (|| {
            let directory = private_directory()?;
            let path = directory.join("message.md");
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

    /// The text as the editor left it. `Err` is a sentence for the user.
    pub fn read(&self) -> Result<String, String> {
        let size = fs::metadata(&self.path)
            .map_err(|error| format!("could not read the edited text ({error})"))?
            .len();
        if size > MAX_BYTES {
            return Err(
                "the edited text is too large for a message; the draft is unchanged".to_owned(),
            );
        }
        let bytes = fs::read(&self.path)
            .map_err(|error| format!("could not read the edited text ({error})"))?;
        Ok(String::from_utf8_lossy(&bytes).into_owned())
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
        let directory = base.join(format!("nym-edit-{random:016x}"));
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

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn visual_wins_over_editor_and_blank_settings_do_not_count() {
        let env = |pairs: &'static [(&'static str, &'static str)]| {
            move |name: &str| {
                pairs
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            }
        };
        assert_eq!(
            configured(env(&[("VISUAL", "code -w"), ("EDITOR", "vi")])).as_deref(),
            Some("code -w")
        );
        assert_eq!(
            configured(env(&[("VISUAL", "  "), ("EDITOR", " nano ")])).as_deref(),
            Some("nano")
        );
        assert_eq!(configured(env(&[])), None);
    }

    #[test]
    fn the_editor_sees_the_draft_and_its_result_comes_back() {
        // An "editor" that checks what it was given and appends a line.
        let edited = edit(
            "the draft",
            Some("sh -c 'grep -q \"the draft\" \"$0\" && printf \" plus more\\n\" >> \"$0\"'"),
        );
        assert_eq!(edited.as_deref(), Ok("the draft plus more\n"));
    }

    #[test]
    fn the_file_name_is_one_argument_whatever_the_draft_holds() {
        // The draft's text is data in a file: nothing in it reaches a shell.
        let draft = "$(touch /tmp/nym-edit-injected); `id`; \"quotes\" 'too'";
        let edited = edit(draft, Some("true"));
        assert_eq!(edited.as_deref(), Ok(draft));
    }

    #[test]
    fn an_edited_text_too_large_for_a_message_is_refused() {
        let at_limit = edit("draft", Some("sh -c 'yes x | head -c 1048576 > \"$0\"'"));
        assert_eq!(at_limit.map(|text| text.len()), Ok(1_048_576));
        let over =
            edit("draft", Some("sh -c 'yes x | head -c 1048577 > \"$0\"'")).expect_err("too large");
        assert!(over.contains("too large"), "{over}");
    }

    #[test]
    fn a_file_whose_path_has_spaces_reaches_the_editor_whole() {
        // The system's temporary directory may have spaces in its path.
        let directory = std::env::temp_dir().join(format!("nym edit test {}", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        fs::create_dir_all(&directory).expect("a directory");
        let path = directory.join("the draft.md");
        fs::write(&path, "before").expect("write");
        let ran = run(
            &path,
            Some("sh -c 'test -f \"$0\" && printf after > \"$0\"'"),
        );
        assert_eq!(ran, Ok(()));
        assert_eq!(fs::read_to_string(&path).expect("the file"), "after");
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn a_failing_or_missing_editor_is_reported_and_leaves_nothing_behind() {
        let failed = edit("draft", Some("false")).expect_err("the editor failed");
        assert!(failed.contains("`false` ended with"), "{failed}");
        let missing = edit("draft", Some("/nonexistent/editor")).expect_err("no such editor");
        assert!(missing.contains("/nonexistent/editor"), "{missing}");
    }

    #[test]
    fn the_file_is_private_and_removed_afterwards() {
        // The "editor" reports the modes it found as the new text.
        let edited = edit(
            "x",
            Some("sh -c 'stat -c \"%a %n\" \"$0\" \"$(dirname \"$0\")\" > \"$0.out\"; mv \"$0.out\" \"$0\"'"),
        )
        .expect("ran");
        let mut lines = edited.lines();
        let file = lines.next().expect("the file's line");
        let directory = lines.next().expect("the directory's line");
        assert!(file.starts_with("600 "), "{file}");
        assert!(directory.starts_with("700 "), "{directory}");
        let path = Path::new(file.split_once(' ').expect("a path").1);
        assert!(!path.exists(), "the file is gone");
        assert!(
            !path.parent().expect("a directory").exists(),
            "and its directory"
        );
    }

    #[test]
    fn an_interrupt_meant_for_the_editor_does_not_end_the_wait_for_it() {
        // The "editor" interrupts the shell that runs it, as the terminal
        // does to the whole foreground group, and only then does its work.
        let edited = edit(
            "draft",
            Some("sh -c 'kill -INT $PPID; sleep 0.3; printf edited > \"$0\"'"),
        );
        assert_eq!(edited.as_deref(), Ok("edited"));
    }

    #[test]
    fn what_the_editor_left_beside_the_file_goes_with_it() {
        // emacs, and vim with backups on, write a copy of the draft beside
        // the file.
        let file = TempFile::create("private draft").expect("a file");
        let directory = file.path().parent().expect("a directory").to_owned();
        run(file.path(), Some("sh -c 'cp \"$0\" \"$0~\"'")).expect("ran");
        assert!(directory.join("message.md~").exists());
        drop(file);
        assert!(!directory.exists(), "{}", directory.display());
    }

    #[test]
    fn the_file_goes_when_it_is_let_go_while_the_editor_still_runs() {
        // The session ended (a signal) with the editor open.
        let file = TempFile::create("private draft").expect("a file");
        let path = file.path().to_owned();
        assert!(path.exists());
        drop(file);
        assert!(!path.exists() && !path.parent().expect("a directory").exists());
    }
}
