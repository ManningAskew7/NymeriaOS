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
//! Which editor ([`choose`]): `$VISUAL`, then `$EDITOR`, then the first of
//! the usual ones there is (Notepad on Windows). The setting is a command
//! line, not a path (`code -w`, `emacs -nw`), so a shell runs it with the
//! file as one argument that the shell never parses.

use std::ffi::OsString;
use std::path::Path;
use std::process::Command;

use super::handoff::{Ran, TempFile};
use crate::files::io_reason;

/// The file the draft is written to.
pub const DRAFT_FILE: &str = "message.md";
/// The most text read back: a draft is a message, not a document.
const MAX_BYTES: u64 = 1024 * 1024;

/// The editors opened when the environment names none, the first the shell
/// finds: prompt_toolkit's, in its order.
const USUAL: [&str; 5] = ["editor", "nano", "pico", "vi", "emacs"];

/// Where a shell looks for programs when there is no `PATH`.
const STANDARD_PATH: &str = "/usr/bin:/bin";

/// The editor's command line: `$VISUAL`, else `$EDITOR`, else the first of
/// [`USUAL`] in a directory of `path` (the `PATH`), going by `exists`.
/// `Err` is what to tell the user; nothing opens then.
pub fn choose(
    var: impl Fn(&str) -> Option<String>,
    path: Option<OsString>,
    exists: impl Fn(&Path) -> bool,
) -> Result<String, String> {
    let set = ["VISUAL", "EDITOR"]
        .into_iter()
        .filter_map(&var)
        .map(|value| value.trim().to_owned())
        .find(|value| !value.is_empty());
    if let Some(command) = set {
        return Ok(command);
    }
    if cfg!(not(unix)) {
        return Ok("notepad".to_owned());
    }
    let path = path.unwrap_or_else(|| STANDARD_PATH.into());
    USUAL
        .into_iter()
        .find(|editor| {
            std::env::split_paths(&path).any(|directory| exists(&directory.join(editor)))
        })
        .map(str::to_owned)
        .ok_or_else(|| "No editor was found. Set EDITOR to the one to use.".to_owned())
}

/// Runs the editor on the file and waits for it. An `Err` result is a
/// sentence for the user; the draft then stays as it was.
pub fn run(file: &Path, editor: &str) -> Ran {
    match command(editor, file).status() {
        Ok(status) => Ran::ended(status, |ending| {
            format!("Draft unchanged: `{editor}` {ending}.")
        }),
        Err(error) => Ran::failed(format!(
            "Draft unchanged: could not run `{editor}` ({}).",
            io_reason(&error)
        )),
    }
}

/// The whole round in one call.
#[cfg(test)]
fn edit(draft: &str, editor: &str) -> Result<String, String> {
    let file = TempFile::create(DRAFT_FILE, draft)?;
    run(file.path(), editor).result?;
    read(&file)
}

/// The text as the editor left it. `Err` is a sentence for the user.
pub fn read(file: &TempFile) -> Result<String, String> {
    let path = file.path();
    let unread = |error: std::io::Error| {
        let why = io_reason(&error);
        format!("Draft unchanged: could not read the edited text ({why}).")
    };
    if std::fs::metadata(path).map_err(unread)?.len() > MAX_BYTES {
        return Err("Draft unchanged: the edited text is too large.".to_owned());
    }
    let bytes = std::fs::read(path).map_err(unread)?;
    Ok(String::from_utf8_lossy(&bytes).into_owned())
}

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
    use std::ffi::OsStr;
    use std::fs;

    use super::*;

    /// [`choose`] with these variables set and these programs installed.
    fn chosen(
        variables: &[(&str, &str)],
        path: Option<&OsStr>,
        installed: &[&str],
    ) -> Result<String, String> {
        choose(
            |name| {
                variables
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            },
            path.map(OsStr::to_owned),
            |path| installed.iter().any(|program| Path::new(program) == path),
        )
    }

    #[test]
    fn visual_wins_over_editor_and_blank_settings_do_not_count() {
        let there = ["/usr/bin/editor", "/usr/bin/nano"];
        let path = Some(OsStr::new("/usr/bin"));
        let editor = |variables: &[(&str, &str)]| chosen(variables, path, &there);
        assert_eq!(
            editor(&[("VISUAL", "code -w"), ("EDITOR", "vi")]).as_deref(),
            Ok("code -w")
        );
        assert_eq!(
            editor(&[("VISUAL", "  "), ("EDITOR", " emacs -nw ")]).as_deref(),
            Ok("emacs -nw")
        );
        assert_eq!(
            editor(&[("VISUAL", ""), ("EDITOR", " ")]).as_deref(),
            Ok("editor")
        );
    }

    #[test]
    fn with_neither_set_the_first_usual_editor_there_is_opens() {
        let path = Some(OsStr::new("/usr/local/bin:/usr/bin"));
        // One fewer each time, from the first choice to the last.
        let installed = [
            "/usr/bin/editor",
            "/usr/bin/nano",
            "/usr/local/bin/pico",
            "/usr/bin/vi",
            "/usr/local/bin/emacs",
        ];
        let opens = ["editor", "nano", "pico", "vi", "emacs"];
        for (index, editor) in opens.into_iter().enumerate() {
            assert_eq!(
                chosen(&[], path, &installed[index..]).as_deref(),
                Ok(editor),
                "{:?}",
                &installed[index..]
            );
        }
        // One the shell would not find is not there.
        assert_eq!(
            chosen(&[], path, &["/opt/bin/nano", "/usr/bin/vi"]).as_deref(),
            Ok("vi")
        );
        assert_eq!(
            chosen(&[], path, &["/opt/bin/nano"]),
            Err("No editor was found. Set EDITOR to the one to use.".to_owned())
        );
    }

    #[test]
    fn a_path_that_is_not_there_or_not_text_is_searched_as_the_shell_searches_it() {
        use std::os::unix::ffi::OsStrExt as _;
        // Without one a shell still finds what is in the standard places.
        assert_eq!(
            chosen(&[], None, &["/bin/vi", "/opt/bin/nano"]).as_deref(),
            Ok("vi")
        );
        let odd = OsStr::from_bytes(b"/home/caf\xe9/bin:/usr/bin");
        assert_eq!(
            chosen(&[], Some(odd), &["/usr/bin/vi"]).as_deref(),
            Ok("vi")
        );
    }

    #[test]
    fn the_editor_sees_the_draft_and_its_result_comes_back() {
        // An "editor" that checks what it was given and appends a line.
        let edited = edit(
            "the draft",
            "sh -c 'grep -q \"the draft\" \"$0\" && printf \" plus more\\n\" >> \"$0\"'",
        );
        assert_eq!(edited.as_deref(), Ok("the draft plus more\n"));
    }

    #[test]
    fn the_file_name_is_one_argument_whatever_the_draft_holds() {
        // The draft's text is data in a file: nothing in it reaches a shell.
        let draft = "$(touch /tmp/nym-edit-injected); `id`; \"quotes\" 'too'";
        let edited = edit(draft, "true");
        assert_eq!(edited.as_deref(), Ok(draft));
    }

    #[test]
    fn an_edited_text_too_large_for_a_message_is_refused() {
        let at_limit = edit("draft", "sh -c 'yes x | head -c 1048576 > \"$0\"'");
        assert_eq!(at_limit.map(|text| text.len()), Ok(1_048_576));
        let over =
            edit("draft", "sh -c 'yes x | head -c 1048577 > \"$0\"'").expect_err("too large");
        assert!(over.contains("too large"), "{over}");
    }

    #[test]
    fn a_file_whose_path_has_spaces_reaches_the_editor_whole() {
        // The system's temporary directory may have spaces in its path.
        let directory = crate::test_dir::TestDir::new("edit test with spaces");
        let path = directory.join("the draft.md");
        fs::write(&path, "before").expect("write");
        let ran = run(&path, "sh -c 'test -f \"$0\" && printf after > \"$0\"'");
        assert_eq!(ran.result, Ok(()));
        assert_eq!(fs::read_to_string(&path).expect("the file"), "after");
    }

    #[test]
    fn a_failing_or_missing_editor_is_reported_and_leaves_nothing_behind() {
        let failed = edit("draft", "false").expect_err("the editor failed");
        assert!(failed.contains("`false` ended with"), "{failed}");
        let missing = edit("draft", "/nonexistent/editor").expect_err("no such editor");
        assert!(missing.contains("/nonexistent/editor"), "{missing}");
    }

    #[test]
    fn an_editor_ended_by_a_signal_is_known_to_have_left_the_terminal_as_it_was() {
        // The session then switches off what the editor may have left on.
        let file = TempFile::create(DRAFT_FILE, "draft").expect("created");
        let killed = run(file.path(), "sh -c 'kill -KILL $$'");
        assert!(killed.abandoned && killed.result.is_err(), "{killed:?}");
        let failed = run(file.path(), "sh -c 'exit 3'");
        assert!(!failed.abandoned && failed.result.is_err(), "{failed:?}");
        let missing = run(file.path(), "/nonexistent/editor");
        assert!(!missing.abandoned, "{missing:?}");
        assert_eq!(
            run(file.path(), "true"),
            Ran {
                result: Ok(()),
                abandoned: false
            }
        );
    }

    #[test]
    fn the_file_is_private_and_removed_afterwards() {
        // The "editor" reports the modes it found as the new text: GNU's
        // `stat`, or else the BSD one (macOS).
        let edited = edit(
            "x",
            "sh -c 'd=\"$(dirname \"$0\")\"; { stat -c \"%a %n\" \"$0\" \"$d\" 2>/dev/null || stat -f \"%Lp %N\" \"$0\" \"$d\"; } > \"$0.out\"; mv \"$0.out\" \"$0\"'",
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
            "sh -c 'kill -INT $PPID; sleep 0.3; printf edited > \"$0\"'",
        );
        assert_eq!(edited.as_deref(), Ok("edited"));
    }

    #[test]
    fn what_the_editor_left_beside_the_file_goes_with_it() {
        // emacs, and vim with backups on, write a copy of the draft beside
        // the file.
        let file = TempFile::create(DRAFT_FILE, "private draft").expect("a file");
        let directory = file.path().parent().expect("a directory").to_owned();
        run(file.path(), "sh -c 'cp \"$0\" \"$0~\"'")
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
