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

use std::path::Path;
use std::process::Command;

use super::handoff::{Ran, TempFile};

/// The file the draft is written to.
pub const DRAFT_FILE: &str = "message.md";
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

/// Runs the editor on the file and waits for it. An `Err` result is a
/// sentence for the user; the draft then stays as it was.
pub fn run(file: &Path, editor: Option<&str>) -> Ran {
    let editor = editor.unwrap_or(DEFAULT_EDITOR);
    match command(editor, file).status() {
        Ok(status) => Ran::ended(status, |status| {
            format!("`{editor}` ended with {status}; the draft is unchanged")
        }),
        Err(error) => Ran::failed(format!("could not run `{editor}` ({error})")),
    }
}

/// The whole round in one call.
#[cfg(test)]
fn edit(draft: &str, editor: Option<&str>) -> Result<String, String> {
    let file = TempFile::create(DRAFT_FILE, draft)?;
    run(file.path(), editor).result?;
    read(&file)
}

/// The text as the editor left it. `Err` is a sentence for the user.
pub fn read(file: &TempFile) -> Result<String, String> {
    let path = file.path();
    let size = std::fs::metadata(path)
        .map_err(|error| format!("could not read the edited text ({error})"))?
        .len();
    if size > MAX_BYTES {
        return Err(
            "the edited text is too large for a message; the draft is unchanged".to_owned(),
        );
    }
    let bytes =
        std::fs::read(path).map_err(|error| format!("could not read the edited text ({error})"))?;
    Ok(String::from_utf8_lossy(&bytes).into_owned())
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

#[cfg(all(test, unix))]
mod tests {
    use std::fs;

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
        let directory = crate::test_dir::TestDir::new("edit test with spaces");
        let path = directory.join("the draft.md");
        fs::write(&path, "before").expect("write");
        let ran = run(
            &path,
            Some("sh -c 'test -f \"$0\" && printf after > \"$0\"'"),
        );
        assert_eq!(ran.result, Ok(()));
        assert_eq!(fs::read_to_string(&path).expect("the file"), "after");
    }

    #[test]
    fn a_failing_or_missing_editor_is_reported_and_leaves_nothing_behind() {
        let failed = edit("draft", Some("false")).expect_err("the editor failed");
        assert!(failed.contains("`false` ended with"), "{failed}");
        let missing = edit("draft", Some("/nonexistent/editor")).expect_err("no such editor");
        assert!(missing.contains("/nonexistent/editor"), "{missing}");
    }

    #[test]
    fn an_editor_ended_by_a_signal_is_known_to_have_left_the_terminal_as_it_was() {
        // The session then switches off what the editor may have left on.
        let file = TempFile::create(DRAFT_FILE, "draft").expect("created");
        let killed = run(file.path(), Some("sh -c 'kill -KILL $$'"));
        assert!(killed.abandoned && killed.result.is_err(), "{killed:?}");
        let failed = run(file.path(), Some("sh -c 'exit 3'"));
        assert!(!failed.abandoned && failed.result.is_err(), "{failed:?}");
        let missing = run(file.path(), Some("/nonexistent/editor"));
        assert!(!missing.abandoned, "{missing:?}");
        assert_eq!(
            run(file.path(), Some("true")),
            Ran {
                result: Ok(()),
                abandoned: false
            }
        );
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
        let file = TempFile::create(DRAFT_FILE, "private draft").expect("a file");
        let directory = file.path().parent().expect("a directory").to_owned();
        run(file.path(), Some("sh -c 'cp \"$0\" \"$0~\"'"))
            .result
            .expect("ran");
        assert!(directory.join("message.md~").exists());
        drop(file);
        assert!(!directory.exists(), "{}", directory.display());
    }

    #[test]
    fn the_file_goes_when_it_is_let_go_while_the_editor_still_runs() {
        // The session ended (a signal) with the editor open.
        let file = TempFile::create(DRAFT_FILE, "private draft").expect("a file");
        let path = file.path().to_owned();
        assert!(path.exists());
        drop(file);
        assert!(!path.exists() && !path.parent().expect("a directory").exists());
    }
}
