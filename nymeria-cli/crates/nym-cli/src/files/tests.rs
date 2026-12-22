//! Saving and reading files the user asked for (behaviors E3, A3, A4, I1,
//! I2): never over a file or through a link unasked, nothing left behind.

use super::*;
use crate::test_dir::TestDir;

/// A fresh directory under the system temp dir, removed on drop.
/// A scratch directory, removed when the test lets go of it.
struct Scratch(TestDir);

impl Scratch {
    fn new(label: &str) -> Self {
        Self(TestDir::new(&format!("files-{label}")))
    }

    /// The names in the directory, sorted.
    fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(&self.0)
            .expect("listed")
            .map(|entry| {
                entry
                    .expect("an entry")
                    .file_name()
                    .to_string_lossy()
                    .into_owned()
            })
            .collect();
        names.sort();
        names
    }
}

#[test]
fn a_server_name_becomes_one_safe_component() {
    let cases = [
        ("report.pdf", "report.pdf"),
        ("/workspace/out/report.pdf", "report.pdf"),
        ("..\\..\\windows\\evil.exe", "evil.exe"),
        ("../../.bashrc", "bashrc"),
        ("..", "artifact"),
        (".", "artifact"),
        ("", "artifact"),
        ("dir/", "artifact"),
        ("a\u{1b}[31mb\nc.txt", "a_[31mb_c.txt"),
        ("what?<is>:this|*\".txt", "what__is__this___.txt"),
        ("trailing. . ", "trailing"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("lpt9.tar.gz", "_lpt9.tar.gz"),
        ("console.txt", "console.txt"),
        // Every name Windows keeps (its naming-files page): 0 and the
        // superscript digits too, and the console's own two.
        ("COM0", "_COM0"),
        ("lpt0.log", "_lpt0.log"),
        ("COM\u{b9}.txt", "_COM\u{b9}.txt"),
        ("com\u{b2}", "_com\u{b2}"),
        ("LPT\u{b3}", "_LPT\u{b3}"),
        ("CONIN$", "_CONIN$"),
        ("conout$.txt", "_conout$.txt"),
        ("COM10", "COM10"),
        ("LPT\u{b4}", "LPT\u{b4}"),
    ];
    for (raw, safe) in cases {
        assert_eq!(safe_name(raw), safe, "{raw:?}");
    }
    let long = format!("{}.txt", "é".repeat(150));
    let cut = safe_name(&long);
    assert!(cut.len() <= NAME_LIMIT, "{}", cut.len());
    assert!(
        cut.chars().all(|character| character == 'é'),
        "cut at a character boundary"
    );
}

#[test]
fn the_destination_is_the_output_given_or_the_name_here() {
    let scratch = Scratch::new("dest");
    let home = scratch.0.join("home");
    std::fs::create_dir_all(&home).unwrap();
    assert_eq!(destination(None, "a.json", None), PathBuf::from("a.json"));
    assert_eq!(
        destination(Some("  "), "a.json", None),
        PathBuf::from("a.json")
    );
    assert_eq!(
        destination(Some("~/notes.md"), "a.json", Some(&home)),
        home.join("notes.md")
    );
    let directory = scratch.0.to_string_lossy().into_owned();
    assert_eq!(
        destination(Some(&directory), "a.json", None),
        scratch.0.join("a.json"),
        "an existing directory takes the name inside it"
    );
    assert_eq!(
        destination(Some("new-dir/"), "a.json", None),
        PathBuf::from("new-dir/").join("a.json"),
        "so does a path ending with a separator"
    );
}

#[test]
fn a_save_never_replaces_a_file_unasked_and_leaves_nothing_behind() {
    let scratch = Scratch::new("save");
    let dest = scratch.0.join("deep").join("er").join("out.json");
    let placed = save(&dest, "first", false).expect("saved, parents made");
    assert_eq!(placed, dest);
    assert_eq!(std::fs::read_to_string(&dest).unwrap(), "first");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        let mode = std::fs::metadata(&dest).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "owner-only");
    }
    let refused = save(&dest, "second", false).unwrap_err();
    assert!(matches!(refused, SaveError::Exists(_)), "{refused:?}");
    assert!(
        refused
            .to_string()
            .ends_with("already exists; add --force to replace it")
    );
    assert_eq!(std::fs::read_to_string(&dest).unwrap(), "first");
    save(&dest, "second", true).expect("--force replaces it");
    assert_eq!(std::fs::read_to_string(&dest).unwrap(), "second");
    let directory = dest.parent().unwrap();
    let left: Vec<_> = std::fs::read_dir(directory).unwrap().collect();
    assert_eq!(left.len(), 1, "no temporary file stays");
}

#[cfg(unix)]
#[test]
fn a_link_where_the_file_goes_is_never_followed() {
    let scratch = Scratch::new("link");
    let target = scratch.0.join("target.txt");
    std::fs::write(&target, "precious").unwrap();
    let link = scratch.0.join("out.txt");
    std::os::unix::fs::symlink(&target, &link).unwrap();
    assert!(matches!(save(&link, "x", false), Err(SaveError::Exists(_))));
    // A dangling link counts as something there.
    let dangling = scratch.0.join("dangling.txt");
    std::os::unix::fs::symlink(scratch.0.join("nowhere"), &dangling).unwrap();
    assert!(matches!(
        save(&dangling, "x", false),
        Err(SaveError::Exists(_))
    ));
    assert!(!scratch.0.join("nowhere").exists());
    // Asked to replace, the link itself is replaced, not what it points at.
    save(&link, "new", true).unwrap();
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "precious");
    assert!(
        !std::fs::symlink_metadata(&link)
            .unwrap()
            .file_type()
            .is_symlink()
    );
    assert_eq!(std::fs::read_to_string(&link).unwrap(), "new");
}

#[test]
fn placing_never_replaces_what_arrived_after_the_check_unless_forced() {
    // The pre-check passed, then something appeared where the file goes
    // (another program, a second save): placing refuses and keeps it.
    let scratch = Scratch::new("place");
    let dest = scratch.0.join("out.json");
    check_free(&dest, false).expect("free at first");
    let mut pending = Pending::create(&dest, 100).unwrap();
    pending.write(b"mine").unwrap();
    std::fs::write(&dest, "arrived meanwhile").unwrap();
    let refused = pending.place(false).unwrap_err();
    assert!(matches!(refused, SaveError::Exists(_)), "{refused:?}");
    assert_eq!(std::fs::read_to_string(&dest).unwrap(), "arrived meanwhile");
    assert_eq!(scratch.names(), ["out.json"], "the temporary file went");
    // Forced, it is replaced.
    let mut pending = Pending::create(&dest, 100).unwrap();
    pending.write(b"mine").unwrap();
    pending.place(true).expect("replaced");
    assert_eq!(std::fs::read_to_string(&dest).unwrap(), "mine");
    assert_eq!(scratch.names(), ["out.json"]);
}

#[cfg(unix)]
#[test]
fn the_pre_check_counts_a_link_as_there_without_following_it() {
    // A link to nothing is something there; a link to a file is not
    // judged by that file.
    let scratch = Scratch::new("check");
    let dangling = scratch.0.join("dangling");
    std::os::unix::fs::symlink(scratch.0.join("nowhere"), &dangling).unwrap();
    assert!(matches!(
        check_free(&dangling, false),
        Err(SaveError::Exists(_))
    ));
    assert!(check_free(&dangling, true).is_ok(), "forced, it goes");
    assert!(check_free(&scratch.0.join("free"), false).is_ok());
}

#[test]
fn what_is_there_and_is_no_file_is_never_replaced() {
    let scratch = Scratch::new("not-a-file");
    let dest = scratch.0.join("out.json");
    std::fs::create_dir(&dest).unwrap();
    for force in [false, true] {
        let refused = check_free(&dest, force).unwrap_err();
        assert!(matches!(refused, SaveError::NotAFile(_)), "{refused:?}");
        assert!(!refused.to_string().contains("--force"), "{refused}");
    }
    // One that arrived after the check.
    std::fs::remove_dir(&dest).unwrap();
    let mut pending = Pending::create(&dest, 100).unwrap();
    pending.write(b"mine").unwrap();
    std::fs::create_dir(&dest).unwrap();
    let refused = pending.place(true).unwrap_err();
    assert!(matches!(refused, SaveError::NotAFile(_)), "{refused:?}");
    assert!(dest.is_dir());
    assert_eq!(scratch.names(), ["out.json"], "the temporary file went");
}

#[test]
fn a_file_over_its_limit_is_refused_and_removed() {
    let scratch = Scratch::new("limit");
    let dest = scratch.0.join("big.bin");
    let mut pending = Pending::create(&dest, 10).unwrap();
    pending.write(b"12345").unwrap();
    assert_eq!(pending.size(), 5);
    let error = pending.write(b"678901").unwrap_err();
    assert!(matches!(error, SaveError::TooLarge(10)), "{error:?}");
    drop(pending);
    assert_eq!(scratch.names(), Vec::<String>::new(), "nothing left behind");
    // A write never placed goes too.
    let mut pending = Pending::create(&dest, 10).unwrap();
    pending.write(b"1").unwrap();
    drop(pending);
    assert_eq!(scratch.names(), Vec::<String>::new());
}

#[test]
fn a_named_file_is_read_within_its_bound() {
    let scratch = Scratch::new("read");
    let path = scratch.0.join("thread.json");
    assert_eq!(
        read_text(&path, 100),
        Err(format!("There is no file at {}.", path.display()))
    );
    assert_eq!(
        read_text(&scratch.0, 100),
        Err(format!("There is no file at {}.", scratch.0.display())),
        "a directory is not a file"
    );
    std::fs::write(&path, "{\"messages\": []}").unwrap();
    assert_eq!(read_text(&path, 100).as_deref(), Ok("{\"messages\": []}"));
    let refused = read_text(&path, 5).unwrap_err();
    assert!(refused.contains("is larger than"), "{refused}");
    std::fs::write(&path, [0xff, 0xfe]).unwrap();
    assert!(read_text(&path, 100).unwrap_err().contains("not UTF-8"));
}

#[test]
fn a_path_is_named_on_one_line_and_without_control_characters() {
    let scratch = Scratch::new("named");
    let path = scratch.0.join("a\nb\u{1b}[31mred.json");
    let named = format!("{}/a bred.json", scratch.0.display());
    assert_eq!(shown(&path), named);
    assert_eq!(
        read_text(&path, 100),
        Err(format!("There is no file at {named}."))
    );
}
