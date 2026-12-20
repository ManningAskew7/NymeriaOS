//! `@file` attachments, the part without I/O: which `@` tokens of a message
//! name files, the message left once they are taken out, and whether a file
//! of a given name and size may be sent, with the Python client's words for
//! every refusal. Reading the files and asking the file system what exists
//! are the caller's; the answers come in as arguments.
//!
//! The rules are the Python client's (`triggers/cli/input.py`
//! `parse_composer_submission`, `triggers/attachment_helpers.py`), with
//! these differences: `@"a path with spaces"` is one token, and an `@word`
//! that names nothing on disk and does not look like a path stays text, so
//! `ping @bob` is sent as typed instead of being refused (D120); a message
//! that is one `@path` naming a file is that file alone (D123). The type
//! lists and caps are shared with every other client through
//! `conformance/cli/attachments/`, which both test suites read.
//!
//! ```ignore
//! let parsed = attach::parse(&text, &cwd, home.as_deref(), on_disk);
//! for path in &parsed.files {
//!     // stat and read off the event loop, then:
//!     let name = path.file_name().map(|n| n.to_string_lossy()).unwrap_or_default();
//!     let accepted = attach::check(None, &name, bytes.len() as u64)?;
//! }
//! ```

use std::ops::Range;
use std::path::{Path, PathBuf};

/// The largest image sent, in bytes (`MAX_IMAGE_BYTES`).
pub const MAX_IMAGE_BYTES: u64 = 10 * MIB;
/// The largest document sent, in bytes (`MAX_DOC_BYTES`).
pub const MAX_DOCUMENT_BYTES: u64 = 20 * MIB;
const MIB: u64 = 1024 * 1024;

/// The image types sent (`ALLOWED_IMAGE_MIME`).
pub const IMAGE_TYPES: [&str; 4] = ["image/jpeg", "image/png", "image/gif", "image/webp"];
/// The document types sent (`ALLOWED_DOC_MIME`).
pub const DOCUMENT_TYPES: [&str; 6] = [
    "application/pdf",
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
];
/// A file's type by its extension (`EXT_TO_MIME`), lower case with the dot.
/// This client has no MIME database of its own: a file's type is this
/// table's answer for its name (D121).
pub const EXTENSION_TYPES: [(&str, &str); 12] = [
    (".md", "text/markdown"),
    (".markdown", "text/markdown"),
    (".txt", "text/plain"),
    (".csv", "text/csv"),
    (".pdf", "application/pdf"),
    (
        ".docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    (
        ".xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
    (".png", "image/png"),
    (".gif", "image/gif"),
    (".webp", "image/webp"),
];
/// Declared types that say nothing, so the extension decides
/// (`_GENERIC_BINARY_TYPES`).
pub const GENERIC_TYPES: [&str; 2] = ["application/octet-stream", "binary/octet-stream"];
/// The end of the unsupported-type refusal (`supported_types_message`).
pub const SUPPORTED: &str =
    "Supported: images (JPEG, PNG, GIF, WebP) and documents (PDF, DOCX, XLSX, TXT, MD, CSV).";

/// What the server is told a file is (`file_type` on the wire).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Image,
    Document,
}

impl Kind {
    /// The wire's `file_type`: `image` or `document`.
    #[must_use]
    pub const fn wire(self) -> &'static str {
        match self {
            Self::Image => "image",
            Self::Document => "document",
        }
    }

    /// The size cap for this kind.
    #[must_use]
    pub const fn max_bytes(self) -> u64 {
        match self {
            Self::Image => MAX_IMAGE_BYTES,
            Self::Document => MAX_DOCUMENT_BYTES,
        }
    }

    const fn word(self) -> &'static str {
        match self {
            Self::Image => "Image",
            Self::Document => "Document",
        }
    }
}

/// A file that may be sent: its kind and its type.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Accepted {
    pub kind: Kind,
    pub mime_type: String,
}

/// Whether a file named `file_name` of `size` bytes may be sent, as
/// `build_attachment(raw, declared, file_name)` decides it: its type first
/// (the declared type unless it is empty or generic, else the extension's),
/// then the cap for its kind. The refusal is Python's sentence. The caller
/// sends no declared type today (`None`): a file read from disk has only
/// its name.
///
/// # Errors
///
/// The refusal, in the Python client's words.
pub fn check(declared: Option<&str>, file_name: &str, size: u64) -> Result<Accepted, String> {
    let mime = infer_mime_type(declared, Some(file_name).filter(|name| !name.is_empty()));
    let Some(kind) = mime.as_deref().and_then(classify) else {
        let label = mime.as_deref().unwrap_or("unknown");
        let name = if file_name.is_empty() {
            String::new()
        } else {
            format!(" ({file_name})")
        };
        return Err(format!("Unsupported file type {label}{name}. {SUPPORTED}"));
    };
    if size > kind.max_bytes() {
        return Err(format!(
            "{} {file_name} is too large ({} MB; max {} MB).",
            kind.word(),
            size / MIB,
            kind.max_bytes() / MIB
        ));
    }
    Ok(Accepted {
        kind,
        mime_type: mime.unwrap_or_default(),
    })
}

/// Python's `infer_mime_type`: the declared type, bare (parameters
/// dropped) and lower case, unless it is empty or generic; else the
/// extension's type; else the declared type lower cased, or nothing.
fn infer_mime_type(declared: Option<&str>, file_name: Option<&str>) -> Option<String> {
    let declared = declared.filter(|declared| !declared.is_empty());
    if let Some(declared) = declared {
        let bare = py_strip(declared.split(';').next().unwrap_or_default()).to_lowercase();
        if !bare.is_empty() && !GENERIC_TYPES.contains(&bare.as_str()) {
            return Some(bare);
        }
    }
    if let Some(name) = file_name
        && let Some(dot) = name.rfind('.')
    {
        let extension = name[dot..].to_lowercase();
        if let Some((_, mime)) = EXTENSION_TYPES
            .iter()
            .find(|(known, _)| *known == extension)
        {
            return Some((*mime).to_owned());
        }
    }
    declared.map(str::to_lowercase)
}

fn classify(mime: &str) -> Option<Kind> {
    if IMAGE_TYPES.contains(&mime) {
        Some(Kind::Image)
    } else if DOCUMENT_TYPES.contains(&mime) {
        Some(Kind::Document)
    } else {
        None
    }
}

/// `Attachment not found: <path>`.
#[must_use]
pub fn not_found(path: &Path) -> String {
    format!("Attachment not found: {}", path.display())
}

/// `Attachment is not a file: <path>`.
#[must_use]
pub fn not_a_file(path: &Path) -> String {
    format!("Attachment is not a file: {}", path.display())
}

/// `Could not read attachment <path>: <reason>`. The reason is the
/// operating system's error as this client words it, never the file's
/// content.
#[must_use]
pub fn unreadable(path: &Path, reason: &str) -> String {
    format!("Could not read attachment {}: {reason}", path.display())
}

/// What is at a path, as the caller's file system answers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OnDisk {
    Nothing,
    File,
    /// A directory or anything else that is not a regular file.
    Other,
}

/// A message with its `@file` tokens read.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Parsed {
    /// What is sent as the message: the text with the file tokens taken out
    /// and runs of spaces and tabs folded to one space, trimmed; the text as
    /// typed (trimmed) when no token names a file; `[attachment]` when the
    /// file is all there is (a message whose files are not all accepted is
    /// not sent, so this assumes they are).
    pub message: String,
    /// The files to attach, in the order typed, resolved against the
    /// working directory (`~` against the home directory).
    pub files: Vec<PathBuf>,
    /// The `@` words left in the message as text, as typed (D120).
    pub kept: Vec<String>,
}

/// Reads the `@` tokens of `text`, the composer's text as submitted.
///
/// A token starts at an `@` at the start of the text or after white space
/// and runs to the next white space; `@"..."` is one token up to its closing
/// quote (on the same line, followed by white space or the end). A line
/// whose first character is `/` is a command and is never read, and the
/// message's first token names a thread (a mention), never a file, unless
/// it is the whole message and names a file (D123). Any other token is a
/// file when it is quoted, looks like a path (a `/` or `\`, an extension, a
/// leading `~` or `.`), or names something on disk; any other `@word` stays
/// text. `on_disk` is asked only about those words and a lone token, with
/// the resolved path.
pub fn parse(
    text: &str,
    cwd: &Path,
    home: Option<&Path>,
    mut on_disk: impl FnMut(&Path) -> OnDisk,
) -> Parsed {
    let stripped = py_strip(text);
    if stripped.starts_with('/') {
        return Parsed {
            message: stripped.to_owned(),
            ..Parsed::default()
        };
    }
    let found = tokens(text);
    if let Some(token) = lone(text, &found) {
        let path = resolve(token.path, cwd, home);
        if on_disk(&path) == OnDisk::File {
            return Parsed {
                message: message_without(text, std::slice::from_ref(&token.span)),
                files: vec![path],
                kept: Vec::new(),
            };
        }
    }
    let mention = mention_start(text);
    let mut removed = Vec::new();
    let mut files = Vec::new();
    let mut kept = Vec::new();
    for token in found {
        if Some(token.span.start) == mention {
            continue;
        }
        let path = resolve(token.path, cwd, home);
        if token.quoted || looks_like_path(token.path) || on_disk(&path) != OnDisk::Nothing {
            removed.push(token.span);
            files.push(path);
        } else {
            kept.push(text[token.span].to_owned());
        }
    }
    let message = if files.is_empty() {
        stripped.to_owned()
    } else {
        message_without(text, &removed)
    };
    Parsed {
        message,
        files,
        kept,
    }
}

/// Whether `text` may name a file, so the disk has to be asked before it
/// is sent: it is no command, and has an `@` token that is no mention, or
/// is one token alone. Pure: what [`parse`] makes of it needs the disk.
#[must_use]
pub fn may_name_files(text: &str) -> bool {
    if py_strip(text).starts_with('/') {
        return false;
    }
    let found = tokens(text);
    let mention = mention_start(text);
    lone(text, &found).is_some() || found.iter().any(|token| Some(token.span.start) != mention)
}

/// The message once the file tokens at `removed` are taken out (Python's
/// `_remove_attachment_tokens`), or the placeholder when nothing is left.
/// Only a lone `@path` leaves nothing (D123): otherwise the first token is
/// a mention and stays, so Python's `[attachments]` cannot be reached.
fn message_without(text: &str, removed: &[Range<usize>]) -> String {
    let left = fold_spaces(&without(text, removed));
    match py_strip(&left) {
        "" => "[attachment]".to_owned(),
        left => left.to_owned(),
    }
}

/// The message's one token when it is all the message holds (white space
/// around it aside): no mention to the server, which reads `@x` as one only
/// with a prompt after it (`core/mention.py` `_parse_mention_prefix`).
fn lone<'t, 'a>(text: &str, found: &'t [Token<'a>]) -> Option<&'t Token<'a>> {
    let [token] = found else {
        return None;
    };
    let alone = Some(token.span.start) == mention_start(text)
        && text[token.span.end..].chars().all(is_py_space);
    alone.then_some(token)
}

/// `path` as typed after `@`, made absolute: `~` and `~/...` under `home`
/// (left as typed without one), a relative path under `cwd` (absolute),
/// then normalized as Python's `pathlib` prints it (no `.` segments, no
/// doubled or trailing separator; `..` is kept).
#[must_use]
pub fn resolve(path: &str, cwd: &Path, home: Option<&Path>) -> PathBuf {
    let typed = match (path.strip_prefix('~'), home) {
        (Some(""), Some(home)) => home.to_path_buf(),
        (Some(rest), Some(home)) if rest.starts_with(['/', std::path::MAIN_SEPARATOR]) => {
            home.join(&rest[1..])
        }
        _ => PathBuf::from(path),
    };
    cwd.join(typed).components().collect()
}

/// One `@` token: its span in the text (from the `@`), and the path it
/// names (quotes taken off).
struct Token<'a> {
    span: Range<usize>,
    path: &'a str,
    quoted: bool,
}

fn tokens(text: &str) -> Vec<Token<'_>> {
    let mut found = Vec::new();
    let mut previous: Option<char> = None;
    let mut at = 0;
    while let Some(c) = text[at..].chars().next() {
        if c == '@'
            && previous.is_none_or(is_py_space)
            && let Some(token) = token_at(text, at)
        {
            at = token.span.end;
            previous = text[..at].chars().next_back();
            found.push(token);
            continue;
        }
        previous = Some(c);
        at += c.len_utf8();
    }
    found
}

/// The token whose `@` is at `at`, if one starts there.
fn token_at(text: &str, at: usize) -> Option<Token<'_>> {
    let after = at + 1;
    if let Some(inner) = text[after..].strip_prefix('"')
        && let Some(close) = inner.find(['"', '\n'])
        && inner[close..].starts_with('"')
        && close > 0
        && inner[close + 1..].chars().next().is_none_or(is_py_space)
    {
        let start = after + 1;
        return Some(Token {
            span: at..start + close + 1,
            path: &text[start..start + close],
            quoted: true,
        });
    }
    let end = text[after..]
        .find(is_py_space)
        .map_or(text.len(), |offset| after + offset);
    (end > after).then(|| Token {
        span: at..end,
        path: &text[after..end],
        quoted: false,
    })
}

/// Where the message's leading mention starts: the first character after
/// leading white space, when it is an `@` with something after it.
fn mention_start(text: &str) -> Option<usize> {
    let rest = text.trim_start_matches(is_py_space);
    (rest.starts_with('@') && rest.len() > 1).then(|| text.len() - rest.len())
}

/// Whether an unquoted token reads as a path even when nothing is there: a
/// separator, an extension (a dot with something on both sides), or a
/// leading `~` or `.`.
fn looks_like_path(path: &str) -> bool {
    path.contains(['/', '\\'])
        || path.starts_with(['~', '.'])
        || path
            .rfind('.')
            .is_some_and(|dot| dot > 0 && dot + 1 < path.len())
}

fn without(text: &str, spans: &[Range<usize>]) -> String {
    let mut left = String::with_capacity(text.len());
    let mut from = 0;
    for span in spans {
        left.push_str(&text[from..span.start]);
        from = span.end;
    }
    left.push_str(&text[from..]);
    left
}

/// Python's `re.sub(r"[ \t]{2,}", " ", text)`.
fn fold_spaces(text: &str) -> String {
    let mut folded = String::with_capacity(text.len());
    let mut run = String::new();
    for c in text.chars() {
        if c == ' ' || c == '\t' {
            run.push(c);
            continue;
        }
        flush_run(&mut folded, &mut run);
        folded.push(c);
    }
    flush_run(&mut folded, &mut run);
    folded
}

fn flush_run(folded: &mut String, run: &mut String) {
    if run.chars().count() > 1 {
        folded.push(' ');
    } else {
        folded.push_str(run);
    }
    run.clear();
}

/// Python's `str.isspace` for one character: Unicode white space plus the
/// four separators U+001C to U+001F, which Python counts and Rust does not.
fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `str.strip()` with no argument.
fn py_strip(text: &str) -> &str {
    text.trim_matches(is_py_space)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cwd() -> PathBuf {
        PathBuf::from("/work")
    }

    /// `existing` are files; a name ending in `/` is a directory.
    fn parsed(text: &str, existing: &[&str]) -> Parsed {
        parse(text, &cwd(), Some(Path::new("/home/me")), |path| {
            existing
                .iter()
                .find(|name| cwd().join(name.trim_end_matches('/')) == path)
                .map_or(OnDisk::Nothing, |name| {
                    if name.ends_with('/') {
                        OnDisk::Other
                    } else {
                        OnDisk::File
                    }
                })
        })
    }

    #[test]
    fn a_path_is_resolved_and_printed_as_pathlib_prints_it() {
        let home = Path::new("/home/me");
        let resolved = |typed| resolve(typed, &cwd(), Some(home));
        assert_eq!(resolved("a.txt"), Path::new("/work/a.txt"));
        assert_eq!(resolved("./a//b/./c.txt"), Path::new("/work/a/b/c.txt"));
        assert_eq!(resolved("sub/"), Path::new("/work/sub"));
        assert_eq!(resolved("../up.txt"), Path::new("/work/../up.txt"));
        assert_eq!(resolved("/abs/x.md"), Path::new("/abs/x.md"));
        assert_eq!(resolved("~"), Path::new("/home/me"));
        assert_eq!(resolved("~/notes.md"), Path::new("/home/me/notes.md"));
        // Another user's home is not looked up (D121); without a home, `~`
        // stays as typed.
        assert_eq!(resolved("~bob/x.md"), Path::new("/work/~bob/x.md"));
        assert_eq!(resolve("~/x.md", &cwd(), None), Path::new("/work/~/x.md"));
    }

    #[test]
    fn exists_is_asked_only_about_words_that_do_not_look_like_paths() {
        let mut asked = Vec::new();
        let found = parse(
            r#"see @a.txt @sub/b @~/c @.env @"d e" @bob @carol,"#,
            &cwd(),
            None,
            |path| {
                asked.push(path.to_path_buf());
                OnDisk::Nothing
            },
        );
        assert_eq!(
            asked,
            [PathBuf::from("/work/bob"), PathBuf::from("/work/carol,")]
        );
        assert_eq!(found.kept, ["@bob", "@carol,"]);
        assert_eq!(found.files.len(), 5);
        assert_eq!(found.message, "see @bob @carol,");
    }

    #[test]
    fn a_word_that_names_something_on_disk_is_a_file() {
        let found = parsed("read @README please", &["README"]);
        assert_eq!(found.files, [PathBuf::from("/work/README")]);
        assert_eq!(found.message, "read please");
        assert!(found.kept.is_empty());
    }

    #[test]
    fn a_quote_must_close_on_its_line_and_end_the_token() {
        // Unclosed, closed after a line break, closed but followed by text,
        // or empty: none is a quoted token, so the plain rule reads the
        // word, which names nothing and stays text.
        for (text, word) in [
            (r#"x @"a b"#, r#"@"a"#),
            ("x @\"a\nb\"", r#"@"a"#),
            (r#"x @"a"b c"#, r#"@"a"b"#),
            (r#"x @"" y"#, r#"@"""#),
        ] {
            let found = parsed(text, &[]);
            assert_eq!(
                (
                    found.files.as_slice(),
                    found.kept.as_slice(),
                    found.message.as_str()
                ),
                (&[] as &[PathBuf], &[word.to_owned()][..], text),
                "{text:?}"
            );
        }
        let found = parsed("x @\"a b.pdf\"\ty", &[]);
        assert_eq!(found.files, [PathBuf::from("/work/a b.pdf")]);
        assert_eq!(found.message, "x y");
    }

    #[test]
    fn tokens_follow_python_white_space_and_skip_the_mid_word_at() {
        // U+001C counts as white space for Python; `a@b` is no token.
        let found = parsed("x\u{1c}@a.txt mail a@b.c", &[]);
        assert_eq!(found.files, [PathBuf::from("/work/a.txt")]);
        assert_eq!(found.message, "x\u{1c} mail a@b.c");
    }

    #[test]
    fn a_lone_token_naming_a_file_is_that_file_alone_and_anything_else_a_mention() {
        // D123: the server reads `@x` as a mention only with a prompt after
        // it, so a lone token is a file when there is one to send.
        for text in ["@a.txt", "  @a.txt \t", "@a.txt\n"] {
            let found = parsed(text, &["a.txt"]);
            assert_eq!(found.files, [PathBuf::from("/work/a.txt")], "{text:?}");
            assert_eq!(found.message, "[attachment]", "{text:?}");
        }
        let found = parsed(r#"@"my notes.md""#, &["my notes.md"]);
        assert_eq!(
            (found.files, found.message.as_str()),
            (vec![PathBuf::from("/work/my notes.md")], "[attachment]")
        );
        // Nothing there, a directory, or a prompt after it: a mention, sent
        // as typed (trimmed).
        for (text, existing) in [
            ("@thread-2", &[][..]),
            (" @sub ", &["sub/"][..]),
            ("@a.txt summarise", &["a.txt"][..]),
        ] {
            let found = parsed(text, existing);
            assert!(found.files.is_empty(), "{text:?}");
            assert_eq!(found.message, text.trim(), "{text:?}");
        }
    }

    #[test]
    fn only_a_line_that_may_name_a_file_needs_the_disk() {
        for text in ["see @a.txt", "ping @bob", "@a.txt", r#"@"a b""#, "@x hi @y"] {
            assert!(may_name_files(text), "{text:?}");
        }
        for text in [
            "hello",
            "@thread-2 hi",
            "mail a@b.c",
            "hello @ world",
            "/x @a.txt",
            "@",
        ] {
            assert!(!may_name_files(text), "{text:?}");
        }
    }

    #[test]
    fn folding_keeps_a_single_tab_and_folds_mixed_runs() {
        assert_eq!(fold_spaces("a\tb  c \t d   "), "a\tb c d ");
        assert_eq!(fold_spaces("x\n\ny"), "x\n\ny");
    }
}
