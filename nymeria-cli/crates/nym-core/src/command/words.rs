//! The arguments of a command this client runs itself, read into words as
//! the Python client reads its own commands' lines (`shlex.split`, POSIX
//! rules): white space (space, tab, line feed, carriage return) separates
//! words; single quotes keep everything up to the next single quote;
//! double quotes keep everything up to the next unescaped double quote,
//! where a backslash escapes only `"` and `\`; outside quotes a backslash
//! takes the next character as it is. Quoted parts join the word around
//! them, and `""` alone is an empty word.
//!
//! Server commands are never read here: they are sent as typed (D01).

/// The words of `args`.
///
/// # Errors
/// An unclosed quote or a backslash at the end, as a sentence.
///
/// ```
/// use nym_core::command::split_words;
/// assert_eq!(
///     split_words(r#"set under "text:hi there" tps"#).unwrap(),
///     ["set", "under", "text:hi there", "tps"]
/// );
/// assert_eq!(split_words("a 'b").unwrap_err(), "A quote is not closed.");
/// ```
pub fn split_words(args: &str) -> Result<Vec<String>, String> {
    let mut words = Vec::new();
    let mut word = String::new();
    // A quote was opened in this word: it counts even when empty.
    let mut started = false;
    let mut chars = args.chars();
    while let Some(character) = chars.next() {
        match character {
            ' ' | '\t' | '\n' | '\r' => {
                if started {
                    words.push(std::mem::take(&mut word));
                    started = false;
                }
            }
            '\'' => {
                started = true;
                loop {
                    match chars.next() {
                        Some('\'') => break,
                        Some(quoted) => word.push(quoted),
                        None => return Err(UNCLOSED.to_owned()),
                    }
                }
            }
            '"' => {
                started = true;
                loop {
                    match chars.next() {
                        Some('"') => break,
                        Some('\\') => match chars.next() {
                            Some(escaped @ ('"' | '\\')) => word.push(escaped),
                            Some(other) => {
                                word.push('\\');
                                word.push(other);
                            }
                            None => return Err(NO_ESCAPED.to_owned()),
                        },
                        Some(quoted) => word.push(quoted),
                        None => return Err(UNCLOSED.to_owned()),
                    }
                }
            }
            '\\' => {
                started = true;
                match chars.next() {
                    Some(escaped) => word.push(escaped),
                    None => return Err(NO_ESCAPED.to_owned()),
                }
            }
            other => {
                started = true;
                word.push(other);
            }
        }
    }
    if started {
        words.push(word);
    }
    Ok(words)
}

const UNCLOSED: &str = "A quote is not closed.";
const NO_ESCAPED: &str = "The line ends in a backslash with nothing after it.";

#[cfg(test)]
mod tests {
    use super::*;

    fn words(args: &str) -> Vec<String> {
        split_words(args).unwrap_or_else(|error| panic!("{args:?}: {error}"))
    }

    #[test]
    fn white_space_separates_and_runs_of_it_count_once() {
        assert_eq!(words("  a \t b\n c\r "), ["a", "b", "c"]);
        assert!(words("").is_empty());
        assert!(words("   ").is_empty());
    }

    #[test]
    fn other_unicode_space_is_part_of_a_word_as_in_python() {
        // shlex's whitespace is the four ASCII characters only.
        assert_eq!(words("a\u{a0}b c"), ["a\u{a0}b", "c"]);
    }

    #[test]
    fn quotes_group_and_join_the_word_around_them() {
        assert_eq!(words(r#""a b" c"#), ["a b", "c"]);
        assert_eq!(words("'a b' c"), ["a b", "c"]);
        assert_eq!(words(r#"text:"hi there"!"#), ["text:hi there!"]);
        assert_eq!(words(r#"'it"s' "it's""#), ["it\"s", "it's"]);
    }

    #[test]
    fn empty_quotes_are_an_empty_word() {
        assert_eq!(words(r#"set "" x"#), ["set", "", "x"]);
        assert_eq!(words("''"), [""]);
    }

    #[test]
    fn backslashes_follow_posix_rules() {
        // Outside quotes: the next character as it is.
        assert_eq!(words(r"a\ b \#c \\"), ["a b", "#c", "\\"]);
        // In double quotes: only `"` and `\` are escaped.
        assert_eq!(words(r#""a\"b\\c\d""#), [r#"a"b\c\d"#]);
        // In single quotes: nothing is.
        assert_eq!(words(r"'a\b'"), [r"a\b"]);
    }

    #[test]
    fn unclosed_quotes_and_a_trailing_backslash_are_errors() {
        assert_eq!(split_words("a 'b").unwrap_err(), "A quote is not closed.");
        assert_eq!(
            split_words(r#"a "b"#).unwrap_err(),
            "A quote is not closed."
        );
        assert_eq!(
            split_words(r#"a "b\"#).unwrap_err(),
            "The line ends in a backslash with nothing after it."
        );
        assert_eq!(
            split_words(r"a b\").unwrap_err(),
            "The line ends in a backslash with nothing after it."
        );
    }
}
