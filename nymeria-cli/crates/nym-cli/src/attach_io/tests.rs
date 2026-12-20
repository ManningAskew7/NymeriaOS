//! The disk side of `@file` attachments against files a test makes (A1,
//! A2, A3, A6, R1): what Enter checks, in Python's order and words, what a
//! send reads, and what a completion lists.

use std::fs;

use nym_protocol::Attachment;

use super::*;
use crate::test_dir::TestDir;

const MIB: u64 = 1024 * 1024;

fn file(dir: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let path = dir.join(name);
    fs::write(&path, bytes).expect("written");
    path
}

#[test]
fn a_message_naming_files_is_checked_and_keeps_its_paths_not_their_bytes() {
    // A1, A3.
    let dir = TestDir::new("attach-ok");
    let notes = file(&dir, "notes.md", b"# hi");
    let photo = file(&dir, "a b.png", b"\x89PNG....");
    let checked = check_line(r#"see @notes.md and @"a b.png" now"#, &dir, None).expect("checked");
    assert_eq!(
        checked,
        Checked {
            message: "see and now".to_owned(),
            files: vec![notes.clone(), photo],
        }
    );
    // A lone token naming a file is that file alone (D123).
    let checked = check_line("@notes.md", &dir, None).expect("checked");
    assert_eq!(checked.message, "[attachment]");
    assert_eq!(checked.files, [notes]);
    // A word that names nothing and does not look like a path stays text.
    let checked = check_line("ping @bob", &dir, None).expect("checked");
    assert_eq!(
        checked,
        Checked {
            message: "ping @bob".to_owned(),
            files: Vec::new(),
        }
    );
}

#[test]
fn each_problem_is_said_in_pythons_words_and_the_first_one_wins() {
    // A2: exists, is a file, opens, type, size, in that order per file.
    let dir = TestDir::new("attach-refused");
    fs::create_dir(dir.join("sub")).expect("a directory");
    file(&dir, "tool.exe", b"MZ");
    let big = file(&dir, "big.png", b"");
    File::options()
        .write(true)
        .open(&big)
        .and_then(|file| file.set_len(10 * MIB + 1))
        .expect("a sparse image over the cap");
    let shown = dir.display();
    let refused = |line: &str| check_line(line, &dir, None).expect_err("refused");
    assert_eq!(
        refused("read @gone.txt"),
        format!("Attachment not found: {shown}/gone.txt")
    );
    assert_eq!(
        refused("read @sub/"),
        format!("Attachment is not a file: {shown}/sub")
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
        refused("see @gone.txt @big.png"),
        format!("Attachment not found: {shown}/gone.txt"),
        "the first file's problem"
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
        check_line("read @locked.txt", &dir, None),
        Err(format!(
            "Could not read attachment {}: Permission denied",
            locked.display()
        ))
    );
    fs::set_permissions(&locked, fs::Permissions::from_mode(0o600)).expect("unlocked");
}

#[test]
fn a_send_reads_each_file_again_and_refuses_one_that_changed_or_went() {
    // R1 and Q4: what was checked on Enter is read only when sent.
    let dir = TestDir::new("attach-read");
    let notes = file(&dir, "notes.md", b"# hi");
    let photo = file(&dir, "p.PNG", b"\x89PNG");
    assert_eq!(
        read_files(&[notes.clone(), photo.clone()]),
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
        read_files(&[notes.clone(), photo]),
        Err("Image p.PNG is too large (10 MB; max 10 MB).".to_owned())
    );
    fs::remove_file(&notes).expect("removed");
    assert_eq!(
        read_files(std::slice::from_ref(&notes)),
        Err(format!("Attachment not found: {}", notes.display()))
    );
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
