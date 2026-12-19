//! The composer's history on disk: what Up recalls in the next session.
//!
//! A file of this client's own beside `cli.json` (so `NYMERIA_CLI_CONFIG`
//! moves both), one JSON string per line, oldest first. JSON because a
//! prompt can span lines; a line that does not parse is skipped. The Python
//! client keeps its history elsewhere, in another format, and neither reads
//! the other's.
//!
//! Prompts are private: the file is created for its owner only. Nothing that
//! starts with `/` is ever written (the caller's rule): a command line can
//! carry a token, and the rule that tells which ones do arrives with the
//! commands.
//!
//! History is a convenience. Every failure here is silent: a session works
//! the same without the file.

use std::fs::{File, OpenOptions};
use std::io::{BufRead as _, BufReader, Read as _, Write as _};
use std::path::{Path, PathBuf};

/// The file's name beside `cli.json`.
const FILE_NAME: &str = "nym_history";
/// Entries kept when the file is tidied.
const KEEP: usize = 1000;
/// The file is tidied at load once it holds this many lines.
const TIDY_AT: usize = 2 * KEEP;
/// A line longer than this is not read: nobody recalls a megabyte.
const MAX_LINE_BYTES: usize = 256 * 1024;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HistoryFile {
    path: PathBuf,
}

impl HistoryFile {
    /// The history that belongs to this saved-login file; `None` when there
    /// is no such file location (no home directory).
    pub fn beside(cli_config: Option<&Path>) -> Option<Self> {
        let directory = cli_config?.parent()?;
        Some(Self {
            path: directory.join(FILE_NAME),
        })
    }

    /// The saved entries, oldest first, at most [`KEEP`]. A file that has
    /// grown past [`TIDY_AT`] lines is rewritten with what was kept.
    pub fn load(&self) -> Vec<String> {
        let Ok(file) = File::open(&self.path) else {
            return Vec::new();
        };
        let mut entries = Vec::new();
        let mut lines = 0_usize;
        let mut reader = BufReader::new(file);
        let mut line = Vec::new();
        loop {
            line.clear();
            // One more byte than a line may have: enough to tell that it is
            // too long without reading all of it into memory.
            let limit = MAX_LINE_BYTES as u64 + 1;
            match (&mut reader).take(limit).read_until(b'\n', &mut line) {
                Ok(0) => break,
                Ok(_) => {}
                // The file cannot be read further. What was not read is not
                // known to be gone, so the file is left as it is.
                Err(_) => return entries,
            }
            lines += 1;
            if line.last() != Some(&b'\n') && line.len() > MAX_LINE_BYTES {
                // Too long: skip the rest of it.
                let mut rest = Vec::new();
                loop {
                    rest.clear();
                    match (&mut reader).take(limit).read_until(b'\n', &mut rest) {
                        Ok(0) => break,
                        Ok(_) if rest.last() == Some(&b'\n') => break,
                        Ok(_) => {}
                        Err(_) => return entries,
                    }
                }
                continue;
            }
            // Each line stands alone: one that is not text, or not a JSON
            // string, is skipped and the ones after it still count.
            if let Ok(text) = std::str::from_utf8(&line)
                && let Ok(entry) = serde_json::from_str::<String>(text.trim_end())
            {
                entries.push(entry);
            }
        }
        if entries.len() > KEEP {
            entries.drain(..entries.len() - KEEP);
        }
        if lines >= TIDY_AT {
            self.rewrite(&entries);
        }
        entries
    }

    /// Adds one entry at the end.
    pub fn append(&self, entry: &str) {
        let Ok(line) = serde_json::to_string(entry) else {
            return;
        };
        if line.len() > MAX_LINE_BYTES {
            return;
        }
        if let Ok(mut file) = open(&self.path) {
            let _ = file.write_all(format!("{line}\n").as_bytes());
        }
    }

    /// Replaces the file with `entries`, through a temporary file of this
    /// process's own (never one that was already there), so a reader never
    /// sees half of it.
    fn rewrite(&self, entries: &[String]) {
        let mut text = String::new();
        for entry in entries {
            if let Ok(line) = serde_json::to_string(entry) {
                text.push_str(&line);
                text.push('\n');
            }
        }
        let _ = crate::config::write_private(&self.path, text.as_bytes());
    }
}

/// Opens for appending, created for the owner only.
fn open(path: &Path) -> std::io::Result<File> {
    let mut options = OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        options.mode(0o600);
    }
    options.open(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let directory =
            std::env::temp_dir().join(format!("nym-history-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).expect("scratch directory");
        directory
    }

    fn history_in(directory: &Path) -> HistoryFile {
        HistoryFile::beside(Some(&directory.join("cli.json"))).expect("a location")
    }

    #[test]
    fn it_lives_beside_the_saved_login() {
        let file =
            HistoryFile::beside(Some(Path::new("/home/u/.nymeria/cli.json"))).expect("a location");
        assert_eq!(file.path, Path::new("/home/u/.nymeria/nym_history"));
        assert_eq!(HistoryFile::beside(None), None);
    }

    #[test]
    fn entries_come_back_in_order_with_their_line_breaks() {
        let directory = scratch("order");
        let file = history_in(&directory);
        assert_eq!(file.load(), Vec::<String>::new(), "no file yet");
        file.append("first");
        file.append("two\nlines \"quoted\" \\ and a tab\t");
        file.append("日本語 🙂");
        assert_eq!(
            file.load(),
            vec![
                "first".to_owned(),
                "two\nlines \"quoted\" \\ and a tab\t".to_owned(),
                "日本語 🙂".to_owned(),
            ]
        );
        // One entry per physical line, whatever it holds.
        let raw = std::fs::read_to_string(&file.path).expect("the file");
        assert_eq!(raw.lines().count(), 3);
    }

    #[cfg(unix)]
    #[test]
    fn the_file_is_the_owners_alone() {
        use std::os::unix::fs::PermissionsExt as _;
        let directory = scratch("mode");
        let file = history_in(&directory);
        file.append("private");
        let mode = std::fs::metadata(&file.path)
            .expect("the file")
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
    }

    #[test]
    fn lines_that_do_not_parse_are_skipped() {
        let directory = scratch("garbage");
        let file = history_in(&directory);
        std::fs::write(
            &file.path,
            "\"good\"\nnot json\n{\"an\":\"object\"}\n\n\"also good\"\n",
        )
        .expect("write");
        assert_eq!(file.load(), vec!["good".to_owned(), "also good".to_owned()]);
    }

    #[test]
    fn a_long_file_is_cut_to_its_newest_entries_and_tidied() {
        let directory = scratch("tidy");
        let file = history_in(&directory);
        let mut raw = String::new();
        for index in 0..TIDY_AT + 5 {
            raw.push_str(&format!("\"entry {index}\"\n"));
        }
        std::fs::write(&file.path, raw).expect("write");
        let loaded = file.load();
        assert_eq!(loaded.len(), KEEP);
        assert_eq!(loaded.first().map(String::as_str), Some("entry 1005"));
        assert_eq!(loaded.last().map(String::as_str), Some("entry 2004"));
        // The file itself was shortened, and still loads the same.
        let raw = std::fs::read_to_string(&file.path).expect("the file");
        assert_eq!(raw.lines().count(), KEEP);
        assert_eq!(file.load(), loaded);
    }

    #[test]
    fn a_line_that_is_not_text_or_is_too_long_hides_nothing_after_it() {
        let directory = scratch("bad-bytes");
        let file = history_in(&directory);
        let mut raw = b"\"before\"\n\"bad \xff byte\"\n\"between\"\n".to_vec();
        raw.push(b'"');
        raw.extend(std::iter::repeat_n(b'x', MAX_LINE_BYTES + 10));
        raw.extend_from_slice(b"\"\n\"after\"\n");
        std::fs::write(&file.path, raw).expect("write");
        assert_eq!(
            file.load(),
            vec![
                "before".to_owned(),
                "between".to_owned(),
                "after".to_owned()
            ]
        );
    }

    #[test]
    fn an_entry_over_the_line_limit_is_neither_written_nor_read() {
        let directory = scratch("limit");
        let file = history_in(&directory);
        // As JSON lines: exactly the limit, and one byte over it.
        let at_limit = "x".repeat(MAX_LINE_BYTES - 2);
        let over = "y".repeat(MAX_LINE_BYTES - 1);
        file.append(&over);
        assert!(!file.path.exists(), "nothing was written");
        file.append(&at_limit);
        assert_eq!(file.load(), vec![at_limit.clone()]);
        // Nor is one read that another program wrote.
        let mut raw = std::fs::read(&file.path).expect("the file");
        raw.extend_from_slice(format!("\"{over}\"\n\"after\"\n").as_bytes());
        std::fs::write(&file.path, raw).expect("write");
        assert_eq!(file.load(), vec![at_limit, "after".to_owned()]);
    }

    #[test]
    fn a_tidy_keeps_the_newest_entries_whatever_came_before_them() {
        let directory = scratch("tidy-bad");
        let file = history_in(&directory);
        let mut raw = Vec::new();
        for index in 0..TIDY_AT {
            raw.extend_from_slice(format!("\"entry {index}\"\n").as_bytes());
        }
        // A damaged line in the middle, then the newest entries.
        raw.extend_from_slice(b"\"bad \xff byte\"\n\"newest\"\n");
        std::fs::write(&file.path, raw).expect("write");
        let loaded = file.load();
        assert_eq!(loaded.last().map(String::as_str), Some("newest"));
        assert_eq!(loaded.len(), KEEP);
        // The tidied file still ends with it.
        assert_eq!(
            file.load().last().map(String::as_str),
            Some("newest"),
            "the tidy kept it"
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_tidy_never_writes_through_a_file_that_was_already_there() {
        let directory = scratch("tidy-symlink");
        let file = history_in(&directory);
        let mut raw = String::new();
        for index in 0..TIDY_AT {
            raw.push_str(&format!("\"entry {index}\"\n"));
        }
        std::fs::write(&file.path, raw).expect("write");
        // Someone planted links where a temporary file might go.
        let victim = directory.join("victim");
        std::fs::write(&victim, "precious").expect("write");
        for name in [
            "nym_history.tmp".to_owned(),
            format!(".nym_history.{}.tmp", std::process::id()),
        ] {
            std::os::unix::fs::symlink(&victim, directory.join(name)).expect("symlink");
        }
        assert_eq!(file.load().len(), KEEP);
        assert_eq!(
            std::fs::read_to_string(&victim).expect("the victim"),
            "precious"
        );
        // The history is still a file of its own, and was tidied.
        assert!(
            !std::fs::symlink_metadata(&file.path)
                .expect("the history")
                .file_type()
                .is_symlink()
        );
        let tidied = std::fs::read_to_string(&file.path).expect("the history");
        assert_eq!(tidied.lines().count(), KEEP);
    }

    #[test]
    fn a_missing_directory_is_no_error() {
        let file = HistoryFile::beside(Some(Path::new("/nonexistent/place/cli.json")))
            .expect("a location");
        file.append("lost");
        assert_eq!(file.load(), Vec::<String>::new());
    }
}
