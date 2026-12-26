//! The disk side of `@file` attachments against files a test makes (A1,
//! A2, A3, A6, R1): what Enter checks, in Python's order and words, what a
//! send reads, and what a completion lists.

use std::fs;
use std::time::Duration;

use nym_protocol::Attachment;

use super::*;
use crate::test_dir::TestDir;

const MIB: u64 = 1024 * 1024;

fn file(dir: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let path = dir.join(name);
    fs::write(&path, bytes).expect("written");
    path
}

fn line(text: &str, dir: &Path) -> Result<Checked, String> {
    check_line(text, dir, None, &Asking::default())
}

fn read_all(files: &[PathBuf]) -> Result<Vec<Attachment>, String> {
    read_files(files, &Asking::default())
}

#[test]
fn a_message_naming_files_is_checked_and_keeps_its_paths_not_their_bytes() {
    // A1, A3.
    let dir = TestDir::new("attach-ok");
    let notes = file(&dir, "notes.md", b"# hi");
    let photo = file(&dir, "a b.png", b"\x89PNG....");
    let checked = line(r#"see @notes.md and @"a b.png" now"#, &dir).expect("checked");
    assert_eq!(
        checked,
        Checked {
            message: "see and now".to_owned(),
            files: vec![notes.clone(), photo],
            notice: None,
        }
    );
    // A lone token naming a file is that file alone (D123).
    let checked = line("@notes.md", &dir).expect("checked");
    assert_eq!(checked.message, "[attachment]");
    assert_eq!(checked.files, [notes]);
    // A word that names nothing stays text; one that looks like a file
    // name is said (D129).
    for (text, notice) in [
        ("ping @bob", None),
        (
            "use @pytest.fixture",
            Some("@pytest.fixture names no file, so it was sent as text."),
        ),
    ] {
        assert_eq!(
            line(text, &dir),
            Ok(Checked {
                message: text.to_owned(),
                files: Vec::new(),
                notice: notice.map(str::to_owned),
            })
        );
    }
}

#[test]
fn each_problem_is_said_in_pythons_words_named_as_typed_and_the_first_one_wins() {
    // A2: exists, is a file, opens, type, size, in that order per file;
    // the path as typed (D130), an unclosed quote before any file.
    let dir = TestDir::new("attach-refused");
    fs::create_dir(dir.join("sub")).expect("a directory");
    file(&dir, "tool.exe", b"MZ");
    let big = file(&dir, "big.png", b"");
    File::options()
        .write(true)
        .open(&big)
        .and_then(|file| file.set_len(10 * MIB + 1))
        .expect("a sparse image over the cap");
    let refused = |text: &str| line(text, &dir).expect_err("refused");
    assert_eq!(
        refused("read @./gone.txt"),
        "Attachment not found: ./gone.txt"
    );
    assert_eq!(
        refused("read @sub/gone/x.txt"),
        "Attachment not found: sub/gone/x.txt"
    );
    assert_eq!(refused("read @sub/"), "Attachment is not a file: sub/");
    assert_eq!(
        refused("read @tool.exe/x.txt"),
        "Attachment not found: tool.exe/x.txt",
        "a path through a file names nothing"
    );
    assert_eq!(
        refused("run @tool.exe"),
        format!(
            "Unsupported file type unknown (tool.exe). {}",
            attach::SUPPORTED
        )
    );
    assert_eq!(
        refused("see @big.png"),
        "Image big.png is too large (10 MB; max 10 MB)."
    );
    assert_eq!(
        refused("see @./gone.txt @big.png"),
        "Attachment not found: ./gone.txt",
        "the first file's problem"
    );
    assert_eq!(
        refused(r#"see @big.png @"a b"#),
        r#"Attachment quote not closed: @"a b"#,
        "an unclosed quote first"
    );
}

#[cfg(unix)]
#[test]
fn a_file_that_cannot_be_opened_says_the_systems_reason_without_its_number() {
    use std::os::unix::fs::PermissionsExt as _;
    let dir = TestDir::new("attach-locked");
    let locked = file(&dir, "locked.txt", b"secret");
    fs::set_permissions(&locked, fs::Permissions::from_mode(0o000)).expect("locked");
    if File::open(&locked).is_ok() {
        // Run as a user the permission does not stop: nothing to see.
        return;
    }
    assert_eq!(
        line("read @locked.txt", &dir),
        Err("Could not read attachment locked.txt: Permission denied".to_owned())
    );
    fs::set_permissions(&locked, fs::Permissions::from_mode(0o600)).expect("unlocked");
    // A directory that cannot be opened is still no file, in Python's words.
    let shut = dir.join("shut.md");
    fs::create_dir(&shut).expect("a directory");
    fs::set_permissions(&shut, fs::Permissions::from_mode(0o000)).expect("shut");
    let said = line("read @shut.md", &dir);
    // Opened again before the assert: a shut directory outlives the guard.
    fs::set_permissions(&shut, fs::Permissions::from_mode(0o700)).expect("opened");
    assert_eq!(said, Err("Attachment is not a file: shut.md".to_owned()));
}

#[test]
fn a_send_reads_each_file_again_and_refuses_one_that_changed_or_went() {
    // R1 and Q4: what was checked on Enter is read only when sent.
    let dir = TestDir::new("attach-read");
    let notes = file(&dir, "notes.md", b"# hi");
    let photo = file(&dir, "p.PNG", b"\x89PNG");
    assert_eq!(
        read_all(&[notes.clone(), photo.clone()]),
        Ok(vec![
            Attachment::new("document", "text/markdown", "notes.md", b"# hi"),
            Attachment::new("image", "image/png", "p.PNG", b"\x89PNG"),
        ])
    );
    File::options()
        .write(true)
        .open(&photo)
        .and_then(|file| file.set_len(10 * MIB + 1))
        .expect("grown past the cap");
    assert_eq!(
        read_all(&[notes.clone(), photo]),
        Err("Image p.PNG is too large (10 MB; max 10 MB).".to_owned())
    );
    fs::remove_file(&notes).expect("removed");
    assert_eq!(
        read_all(std::slice::from_ref(&notes)),
        Err(attach::not_found(&notes.display().to_string()))
    );
}

/// A file read as it grows: `len` bytes, then the end. Counts what was
/// taken from it.
struct Growing {
    len: u64,
    taken: std::rc::Rc<std::cell::Cell<u64>>,
}

impl io::Read for Growing {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let left = self.len - self.taken.get();
        let count = buffer
            .len()
            .min(usize::try_from(left).unwrap_or(usize::MAX));
        buffer[..count].fill(b'x');
        self.taken.set(self.taken.get() + count as u64);
        Ok(count)
    }
}

#[test]
fn a_file_that_grew_past_its_cap_is_refused_without_reading_the_rest() {
    // Its size was checked before the read; what is read is checked again,
    // and the read stops one byte past the cap.
    let accepted = attach::check(None, "notes.txt", 1).expect("a document");
    let cap = accepted.kind.max_bytes();
    let taken = std::rc::Rc::default();
    let grown = Growing {
        len: cap + 5 * MIB,
        taken: std::rc::Rc::clone(&taken),
    };
    let read = read_bounded(
        grown,
        "notes.txt",
        "notes.txt",
        &accepted,
        &Asking::default(),
    );
    assert_eq!(
        read,
        Err("Document notes.txt is too large (20 MB; max 20 MB).".to_owned())
    );
    assert_eq!(taken.get(), cap + 1, "one byte past the cap, no more");
    let whole = Growing {
        len: cap,
        taken: std::rc::Rc::default(),
    };
    let read = read_bounded(
        whole,
        "notes.txt",
        "notes.txt",
        &accepted,
        &Asking::default(),
    );
    assert_eq!(read.map(|bytes| bytes.len() as u64), Ok(cap));
}

#[cfg(unix)]
#[test]
fn a_pipe_a_device_or_a_directory_is_refused_at_once() {
    // A plain open of a pipe with no writer would wait for one: every
    // special file is refused, on Enter and at the read, without waiting.
    use std::os::unix::fs::symlink;
    use std::sync::mpsc;

    let dir = TestDir::new("attach-special");
    let fifo = dir.join("pipe.txt");
    let made = std::process::Command::new("mkfifo")
        .arg(&fifo)
        .status()
        .expect("mkfifo");
    assert!(made.success());
    symlink("/dev/zero", dir.join("zero.txt")).expect("a link to a device");
    symlink(&fifo, dir.join("link.md")).expect("a link to the pipe");
    fs::create_dir(dir.join("d.md")).expect("a directory named like a file");
    for name in ["pipe.txt", "zero.txt", "link.md", "d.md"] {
        let (tx, rx) = mpsc::channel();
        let (text, at) = (format!("see @{name}"), dir.to_path_buf());
        std::thread::spawn(move || {
            let _ = tx.send(line(&text, &at));
        });
        let answer = rx
            .recv_timeout(Duration::from_secs(5))
            .unwrap_or_else(|_| panic!("{name}: the check waited"));
        assert_eq!(answer, Err(format!("Attachment is not a file: {name}")));
        let (tx, rx) = mpsc::channel();
        let path = dir.join(name);
        std::thread::spawn(move || {
            let _ = tx.send(read_all(&[path]));
        });
        let read = rx
            .recv_timeout(Duration::from_secs(5))
            .unwrap_or_else(|_| panic!("{name}: the read waited"));
        assert_eq!(
            read,
            Err(attach::not_a_file(&dir.join(name).display().to_string()))
        );
    }
}

#[tokio::test]
async fn a_disk_that_stops_answering_is_given_up_on_and_named() {
    // A hung mount: the work asks about a path and never comes back. The
    // waits leave a busy machine time to start the work.
    let (hold, held) = std::sync::mpsc::channel::<()>();
    let answer = off_the_loop(Duration::from_millis(1000), move |asking| {
        asking.about("/mnt/nas/report.pdf");
        let _ = held.recv();
        Ok(())
    })
    .await;
    assert_eq!(
        answer,
        Err("Attachment did not answer: /mnt/nas/report.pdf".to_owned())
    );
    drop(hold);
    // A slow disk that keeps answering is waited for, past the wait.
    let answer = off_the_loop(Duration::from_millis(1000), |asking| {
        for _ in 0..6 {
            std::thread::sleep(Duration::from_millis(250));
            asking.answered();
        }
        Ok("read")
    })
    .await;
    assert_eq!(answer, Ok("read"));
}

#[test]
fn a_listing_looks_at_ten_thousand_entries_at_most() {
    // A huge directory costs a bounded walk: an entry past the bound is
    // never offered.
    let looked = std::cell::Cell::new(0);
    let names = (0..=MAX_SCANNED).map(|index| {
        looked.set(looked.get() + 1);
        Some(if index == MAX_SCANNED {
            "wanted.md".to_owned()
        } else {
            format!("other-{index}")
        })
    });
    assert_eq!(
        candidates(names, "", "want", |_| false),
        Vec::<String>::new()
    );
    assert_eq!(looked.get(), MAX_SCANNED);
    // Within it, it is offered; a name that could not be read is skipped.
    let names = [None, Some("wanted.md".to_owned())].into_iter();
    assert_eq!(candidates(names, "d/", "want", |_| false), ["d/wanted.md"]);
}

#[test]
fn a_completion_lists_matching_entries_as_typed_with_directories_marked() {
    // A6, D28.
    let dir = TestDir::new("attach-complete");
    fs::create_dir_all(dir.join("src/inner")).expect("directories");
    file(&dir, "setup.py", b"");
    file(&dir, "Setup.cfg", b"");
    file(&dir, ".secret", b"");
    file(&dir, "src/main.rs", b"");
    file(&dir, "src/.hidden.rs", b"");
    assert_eq!(complete("s", &dir, None), ["setup.py", "src/"]);
    assert_eq!(complete("src/", &dir, None), ["src/inner/", "src/main.rs"]);
    assert_eq!(complete("src/.", &dir, None), ["src/.hidden.rs"]);
    assert_eq!(complete(".", &dir, None), [".secret"]);
    assert!(
        complete("", &dir, None)
            .iter()
            .all(|name| !name.starts_with('.'))
    );
    assert_eq!(complete("nothing", &dir, None), Vec::<String>::new());
    assert_eq!(complete("setup.py/", &dir, None), Vec::<String>::new());
    // An absolute path is listed where it says.
    let absolute = format!("{}/src/m", dir.display());
    assert_eq!(
        complete(&absolute, Path::new("/"), None),
        [format!("{}/src/main.rs", dir.display())]
    );
}

#[test]
fn a_completion_under_home_keeps_the_tilde_and_a_long_listing_is_cut() {
    let home = TestDir::new("attach-home");
    file(&home, "notes.md", b"");
    let elsewhere = TestDir::new("attach-cwd");
    assert_eq!(complete("~/no", &elsewhere, Some(&home)), ["~/notes.md"]);
    assert_eq!(complete("~", &elsewhere, Some(&home)), ["~/notes.md"]);
    for index in 0..MAX_SHOWN + 5 {
        file(&elsewhere, &format!("f{index:03}"), b"");
    }
    let listed = complete("f", &elsewhere, None);
    assert_eq!(listed.len(), MAX_SHOWN);
    assert_eq!(listed[0], "f000", "sorted before it is cut");
}
