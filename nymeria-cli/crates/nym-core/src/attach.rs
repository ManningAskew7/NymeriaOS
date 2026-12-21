//! `@file` attachments, the part without I/O: which `@` tokens of a message
//! name files, the message left once they are taken out, and whether a file
//! of a given name and size may be sent, with the Python client's words for
//! every refusal. Reading the files and asking the file system what exists
//! are the caller's; the answers come in as arguments.
//!
//! The rules are the Python client's (`triggers/cli/input.py`
//! `parse_composer_submission`, `triggers/attachment_helpers.py`), with
//! these differences: `@"a path with spaces"` is one token, never a
//! mention, and one whose quote does not close is refused (D120); an
//! `@word` that names nothing on disk stays text unless it is plainly a
//! path, so `ping @bob` and `@pytest.fixture` are sent as typed instead of
//! being refused (D120, D129); a message that is one `@path` naming a file
//! is that file alone (D123); a refusal names the path as typed, its middle
//! cut when long (D130). The type lists and caps are shared with every
//! other client through `conformance/cli/attachments/`, which both test
//! suites read.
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

use crate::text;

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
        if file_name.is_empty() {
            return Err(format!("Unsupported file type {label}. {SUPPORTED}"));
        }
        let named = said(&format!("Unsupported file type {label} ("), file_name, ").");
        return Err(format!("{named} {SUPPORTED}"));
    };
    if size > kind.max_bytes() {
        let sizes = format!(
            " is too large ({} MB; max {} MB).",
            size / MIB,
            kind.max_bytes() / MIB
        );
        return Err(said(&format!("{} ", kind.word()), file_name, &sizes));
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

/// `Attachment not found: <path>`, the path as the user typed it (D130).
#[must_use]
pub fn not_found(shown: &str) -> String {
    said("Attachment not found: ", shown, "")
}

/// `Attachment is not a file: <path>`.
#[must_use]
pub fn not_a_file(shown: &str) -> String {
    said("Attachment is not a file: ", shown, "")
}

/// `Could not read attachment <path>: <reason>`. The reason is the
/// operating system's error as this client words it, never the file's
/// content.
#[must_use]
pub fn unreadable(shown: &str, reason: &str) -> String {
    said("Could not read attachment ", shown, &format!(": {reason}"))
}

/// `Attachment quote not closed: <token>`: an `@"` token whose quote does
/// not close on its line, from its `@` to the end of the line (D120).
#[must_use]
pub fn unclosed(token: &str) -> String {
    said("Attachment quote not closed: ", token, "")
}

/// `Attachment did not answer: <path>`: the disk was given up on (a hung
/// network mount), so nothing was sent.
#[must_use]
pub fn no_answer(shown: &str) -> String {
    said("Attachment did not answer: ", shown, "")
}

/// The cells a refusal may take for the status bar's notice (60 cells,
/// `Warning: ` first) to show it whole: the path or name in it is cut in
/// its middle to fit (D130), never below [`LEAST_CELLS`].
const SAID_CELLS: usize = 51;
const LEAST_CELLS: usize = 16;
const ELLIPSIS: &str = "...";

/// `lead`, `shown` cut to the room the words around it leave, `tail`.
fn said(lead: &str, shown: &str, tail: &str) -> String {
    let room = SAID_CELLS
        .saturating_sub(text::width(lead) + text::width(tail))
        .max(LEAST_CELLS);
    format!("{lead}{}{tail}", fit(shown, room))
}

/// `shown` in at most `room` cells, cut in its middle: its last part (the
/// file name, with the separator before it) kept whole when some of the
/// start still fits beside it, else the start and end of the name.
fn fit(shown: &str, room: usize) -> String {
    if text::width(shown) <= room {
        return shown.to_owned();
    }
    let room = room.saturating_sub(ELLIPSIS.len());
    let name = shown.rfind(['/', '\\']).map_or(shown, |at| &shown[at..]);
    let end_room = if text::width(name) < room {
        text::width(name)
    } else {
        room / 2
    };
    let end = suffix_fitting(shown, end_room);
    let (start, _) = text::prefix_fitting(shown, room - text::width(end));
    format!("{start}{ELLIPSIS}{end}")
}

/// The longest suffix of `text` that fits in `max` cells, cut on a
/// grapheme boundary.
fn suffix_fitting(text: &str, max: usize) -> &str {
    let mut used = 0;
    let mut start = text.len();
    for grapheme in text::graphemes(text).rev() {
        used += text::grapheme_width(grapheme);
        if used > max {
            break;
        }
        start -= grapheme.len();
    }
    &text[start..]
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
    /// typed (trimmed) when no token names a file; `[attachment]` (or
    /// `[attachments]`) when the files are all there is (a message whose
    /// files are not all accepted is not sent, so this assumes they are).
    pub message: String,
    /// The files to attach, in the order typed, resolved against the
    /// working directory (`~` against the home directory).
    pub files: Vec<PathBuf>,
    /// Each file's path as typed (quotes off), for what is said about it.
    pub typed: Vec<String>,
    /// The `@` words left in the message as text, as typed (D120).
    pub kept: Vec<String>,
    /// The first `@"` token whose quote does not close on its line, from
    /// its `@` to the end of the line: the message is refused
    /// ([`unclosed`]), whatever its files.
    pub unclosed: Option<String>,
    /// The leading mention when it names a file: sent as a mention, as
    /// Python sends it, and the user is told ([`Parsed::notice`], D123).
    pub mention_file: Option<String>,
}

impl Parsed {
    /// What the user is told once the message is sent: that a leading
    /// `@file` went as a thread mention (D123), or that a word naming no
    /// file but looking like a file name was sent as text (D129).
    #[must_use]
    pub fn notice(&self) -> Option<String> {
        if let Some(token) = &self.mention_file {
            return Some(said(
                "",
                token,
                " is read as a thread mention; files go after the text.",
            ));
        }
        let mut named = self
            .kept
            .iter()
            .filter(|word| looks_like_a_file_name(&word[1..]));
        let first = named.next()?;
        Some(match named.count() {
            0 => said("", first, " names no file, so it was sent as text."),
            more => said(
                "",
                first,
                &format!(" and {more} more name no file, so they were sent as text."),
            ),
        })
    }
}

/// Reads the `@` tokens of `text`, the composer's text as submitted.
///
/// A token starts at an `@` at the start of the text or after white space
/// and runs to the next white space; `@"..."` is one token up to its closing
/// quote on the same line, and what follows that quote stays text (a quote
/// that does not close on its line makes [`Parsed::unclosed`]). A line
/// whose first character is `/` is a command and is never read. The
/// message's first unquoted token names a thread (a mention), never a file,
/// unless it is the whole message and names a file (D123). Any other token
/// is a file when it is quoted, is plainly a path (a `/` or `\`, a leading
/// `~`), or names something on disk; any other `@word` stays text (D120,
/// D129). `on_disk` is asked about those words and the mention, with the
/// resolved path.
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
    let mention = mention_start(text);
    let alone = alone(text, &found);
    let mut parsed = Parsed::default();
    let mut removed = Vec::new();
    for token in found {
        let typed = &text[token.span.clone()];
        let path = resolve(token.path, cwd, home);
        let file = match token.kind {
            TokenKind::Unclosed => {
                parsed.unclosed.get_or_insert_with(|| typed.to_owned());
                continue;
            }
            TokenKind::Quoted => true,
            TokenKind::Plain if Some(token.span.start) == mention => {
                let named = on_disk(&path) == OnDisk::File;
                if named && !alone {
                    parsed.mention_file = Some(typed.to_owned());
                }
                named && alone
            }
            TokenKind::Plain => plainly_a_path(token.path) || on_disk(&path) != OnDisk::Nothing,
        };
        if file {
            removed.push(token.span);
            parsed.files.push(path);
            parsed.typed.push(token.path.to_owned());
        } else if Some(token.span.start) != mention {
            parsed.kept.push(typed.to_owned());
        }
    }
    parsed.message = if parsed.files.is_empty() {
        stripped.to_owned()
    } else {
        message_without(text, &removed)
    };
    parsed
}

/// Whether `text` may name a file, so the disk has to be asked before it
/// is sent: it is no command and has an `@` token (a mention too, which
/// may name a file the user meant to send). Pure: what [`parse`] makes of
/// it needs the disk.
#[must_use]
pub fn may_name_files(text: &str) -> bool {
    !py_strip(text).starts_with('/') && !tokens(text).is_empty()
}

/// The message once the file tokens at `removed` are taken out (Python's
/// `_remove_attachment_tokens`), or the placeholder when nothing is left.
fn message_without(text: &str, removed: &[Range<usize>]) -> String {
    let left = fold_spaces(&without(text, removed));
    match py_strip(&left) {
        "" if removed.len() == 1 => "[attachment]".to_owned(),
        "" => "[attachments]".to_owned(),
        left => left.to_owned(),
    }
}

/// Whether the message is one token and nothing else (white space around
/// it aside): no mention to the server, which reads `@x` as one only with a
/// prompt after it (`core/mention.py` `_parse_mention_prefix`).
fn alone(text: &str, found: &[Token<'_>]) -> bool {
    matches!(found, [token] if Some(token.span.start) == mention_start(text)
        && text[token.span.end..].chars().all(is_py_space))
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

/// One `@` token: its span in the text (from the `@`), the path it names
/// (quotes taken off), and how it was written.
struct Token<'a> {
    span: Range<usize>,
    path: &'a str,
    kind: TokenKind,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum TokenKind {
    Plain,
    /// `@"..."`, closed on its line.
    Quoted,
    /// `@"...` with no closing quote on its line: the span runs to the end
    /// of the line.
    Unclosed,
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

/// The token whose `@` is at `at`, if one starts there. `@""` quotes no
/// path, so it is read as a plain word.
fn token_at(text: &str, at: usize) -> Option<Token<'_>> {
    let after = at + 1;
    if let Some(inner) = text[after..].strip_prefix('"') {
        let start = after + 1;
        let line = inner.find('\n').unwrap_or(inner.len());
        match inner[..line].find('"') {
            Some(close) if close > 0 => {
                return Some(Token {
                    span: at..start + close + 1,
                    path: &text[start..start + close],
                    kind: TokenKind::Quoted,
                });
            }
            None => {
                return Some(Token {
                    span: at..start + line,
                    path: &text[start..start + line],
                    kind: TokenKind::Unclosed,
                });
            }
            Some(_) => {}
        }
    }
    let end = text[after..]
        .find(is_py_space)
        .map_or(text.len(), |offset| after + offset);
    (end > after).then(|| Token {
        span: at..end,
        path: &text[after..end],
        kind: TokenKind::Plain,
    })
}

/// Where the message's leading mention starts: the first character after
/// leading white space, when it is an `@` with something after it.
fn mention_start(text: &str) -> Option<usize> {
    let rest = text.trim_start_matches(is_py_space);
    (rest.starts_with('@') && rest.len() > 1).then(|| text.len() - rest.len())
}

/// Whether an unquoted token is plainly meant as a path, so it is a file
/// even when nothing is there: it has a separator or starts with `~`
/// (`./` and `../` have a separator).
fn plainly_a_path(path: &str) -> bool {
    path.contains(['/', '\\']) || path.starts_with('~')
}

/// Whether a word reads as a file name: a dot with something after it
/// (`notes.md`, `.env`, `v1.2`), not a trailing full stop.
fn looks_like_a_file_name(word: &str) -> bool {
    word.rfind('.').is_some_and(|dot| dot + 1 < word.len())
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
    fn a_missing_word_is_a_file_only_when_it_is_plainly_a_path() {
        // D129: a separator or a leading `~` (or quotes) make a path, which
        // is refused when missing; any other word naming nothing is text,
        // so dotted words in pasted code reach the model as typed.
        let mut asked = Vec::new();
        let found = parse(
            r#"@thread see @sub/b @~/c @~d @./d @../e @"f g" @a.txt @.env @v1.2 @pytest.fixture @bob @carol,"#,
            &cwd(),
            None,
            |path| {
                asked.push(path.to_path_buf());
                OnDisk::Nothing
            },
        );
        let words = ["a.txt", ".env", "v1.2", "pytest.fixture", "bob", "carol,"];
        let mut expected = vec![PathBuf::from("/work/thread")];
        expected.extend(words.iter().map(|word| cwd().join(word)));
        assert_eq!(asked, expected, "the mention and the words, nothing else");
        assert_eq!(
            found.kept,
            [
                "@a.txt",
                "@.env",
                "@v1.2",
                "@pytest.fixture",
                "@bob",
                "@carol,"
            ]
        );
        assert_eq!(found.typed, ["sub/b", "~/c", "~d", "./d", "../e", "f g"]);
        assert_eq!(
            found.message,
            "@thread see @a.txt @.env @v1.2 @pytest.fixture @bob @carol,"
        );
    }

    #[test]
    fn a_word_that_names_something_on_disk_is_a_file() {
        for (text, existing, message) in [
            ("read @README please", &["README"][..], "read please"),
            (
                "use @pytest.fixture now",
                &["pytest.fixture"][..],
                "use now",
            ),
        ] {
            let found = parsed(text, existing);
            assert_eq!(found.files, [cwd().join(existing[0])], "{text:?}");
            assert_eq!(found.message, message, "{text:?}");
            assert!(found.kept.is_empty(), "{text:?}");
            assert_eq!(found.notice(), None, "{text:?}");
        }
    }

    #[test]
    fn a_word_that_looks_like_a_file_name_but_names_none_is_said_once() {
        let notice = |text| parsed(text, &[]).notice();
        assert_eq!(
            notice("see @pytest.fixture please").as_deref(),
            Some("@pytest.fixture names no file, so it was sent as text.")
        );
        assert_eq!(
            notice("@thread-2 bump @v1.2 and @v1.3 and @.env").as_deref(),
            Some("@v1.2 and 2 more name no file, so they were sent as text.")
        );
        // A plain word, a trailing full stop or a mention: nothing to say.
        for text in ["ping @bob", "thanks @bob.", "@thread-2.1 hi"] {
            assert_eq!(notice(text), None, "{text:?}");
        }
    }

    #[test]
    fn an_unclosed_quote_is_refused_whatever_else_the_message_holds() {
        // From its `@` to the end of its line; tokens on later lines are
        // still read.
        for (text, token) in [
            (r#"x @"my notes"#, r#"@"my notes"#),
            ("x @\"a b\ny @c.txt", r#"@"a b"#),
            (r#"@"lone"#, r#"@"lone"#),
            (r#"@"a" @"b"#, r#"@"b"#),
        ] {
            let found = parsed(text, &["a", "c.txt"]);
            assert_eq!(found.unclosed.as_deref(), Some(token), "{text:?}");
        }
        assert_eq!(
            unclosed(r#"@"my notes"#),
            r#"Attachment quote not closed: @"my notes"#
        );
        // Quotes that close, or `@""`, which quotes nothing and is a word.
        for text in [r#"x @"a b" y"#, r#"x @"" y"#, "x @a\"b"] {
            assert_eq!(parsed(text, &[]).unclosed, None, "{text:?}");
        }
        assert_eq!(parsed(r#"x @"" y"#, &[]).kept, [r#"@"""#]);
    }

    #[test]
    fn a_quoted_path_is_a_file_whatever_follows_its_closing_quote() {
        // What follows the closing quote (punctuation) stays text.
        for (text, message) in [
            (r#"see @"my notes.md", thanks"#, "see , thanks"),
            (r#"see @"my notes.md"."#, "see ."),
            (r#"(see @"my notes.md")"#, "(see )"),
            ("x @\"my notes.md\"\ty", "x y"),
        ] {
            let found = parsed(text, &["my notes.md"]);
            assert_eq!(
                (found.files.as_slice(), found.message.as_str()),
                (&[PathBuf::from("/work/my notes.md")][..], message),
                "{text:?}"
            );
            assert_eq!(found.typed, ["my notes.md"], "{text:?}");
        }
        // A quoted path names no thread, so it is a file at the start too.
        let found = parsed(r#"@"my notes.md" summarise"#, &[]);
        assert_eq!(
            (found.files, found.message.as_str()),
            (vec![PathBuf::from("/work/my notes.md")], "summarise")
        );
        let found = parsed(r#"@"a.md" @"b.md""#, &["a.md", "b.md"]);
        assert_eq!(found.message, "[attachments]");
    }

    #[test]
    fn tokens_follow_python_white_space_and_skip_the_mid_word_at() {
        // U+001C counts as white space for Python; `a@b` is no token.
        let found = parsed("x\u{1c}@a.txt mail a@b.c", &["a.txt"]);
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
            assert_eq!(found.notice(), None, "{text:?}");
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
    fn a_leading_mention_naming_a_file_is_sent_as_typed_and_said() {
        let found = parsed("@a.txt summarise this", &["a.txt"]);
        assert_eq!(
            (found.files.as_slice(), found.message.as_str()),
            (&[] as &[PathBuf], "@a.txt summarise this")
        );
        assert_eq!(
            found.notice().as_deref(),
            Some("@a.txt is read as a thread mention; files go after the text.")
        );
        // It is said before a word that names no file.
        let found = parsed("@a.txt see @v1.2", &["a.txt"]);
        assert_eq!(found.mention_file.as_deref(), Some("@a.txt"));
        assert!(
            found
                .notice()
                .is_some_and(|notice| notice.starts_with("@a.txt is"))
        );
        // A mention naming nothing, or a directory: nothing to say.
        for (text, existing) in [("@thread-2 hi", &[][..]), ("@sub hi", &["sub/"][..])] {
            assert_eq!(parsed(text, existing).notice(), None, "{text:?}");
        }
    }

    #[test]
    fn only_a_line_with_a_token_needs_the_disk() {
        for text in [
            "see @a.txt",
            "ping @bob",
            "@a.txt",
            r#"@"a b""#,
            "@x hi @y",
            "@thread-2 hi",
            r#"x @"open"#,
        ] {
            assert!(may_name_files(text), "{text:?}");
        }
        for text in ["hello", "mail a@b.c", "hello @ world", "/x @a.txt", "@"] {
            assert!(!may_name_files(text), "{text:?}");
        }
    }

    #[test]
    fn a_refusal_names_the_path_as_typed_and_cuts_a_long_one_in_the_middle() {
        // D130: the status bar shows 60 cells, `Warning: ` first.
        assert_eq!(
            not_found("notes/missing.txt"),
            "Attachment not found: notes/missing.txt"
        );
        let long = "~/projects/clients/acme/quarterly/reports/missing-report.pdf";
        let said = not_found(long);
        assert_eq!(said, "Attachment not found: ~/proje.../missing-report.pdf");
        assert!(text::width(&said) <= SAID_CELLS, "{said}");
        // A name too long for the room keeps its start and its end.
        let name = "a-very-long-file-name-that-goes-on-and-on-forever.pdf";
        let said = not_a_file(name);
        assert_eq!(said, "Attachment is not a file: a-very-long...forever.pdf");
        assert!(text::width(&said) <= SAID_CELLS, "{said}");
        // Each refusal keeps the name and the words around it.
        let shown = "/srv/a/very/deep/tree/of/folders/locked.txt";
        assert_eq!(
            unreadable(shown, "Permission denied"),
            "Could not read attachment /s.../locked.txt: Permission denied"
        );
        assert_eq!(
            check(None, "an-image-with-a-long-name-2026.png", 11 * MIB),
            Err("Image an-imag...26.png is too large (11 MB; max 10 MB).".to_owned())
        );
        let unsupported = check(None, "installer-for-windows-x64.exe", 1).expect_err("refused");
        assert!(
            unsupported.starts_with("Unsupported file type unknown (installe...x64.exe). "),
            "{unsupported}"
        );
        // A short one is Python's words.
        assert_eq!(not_a_file("/cwd/sub"), "Attachment is not a file: /cwd/sub");
    }

    #[test]
    fn folding_keeps_a_single_tab_and_folds_mixed_runs() {
        assert_eq!(fold_spaces("a\tb  c \t d   "), "a\tb c d ");
        assert_eq!(fold_spaces("x\n\ny"), "x\n\ny");
    }
}
