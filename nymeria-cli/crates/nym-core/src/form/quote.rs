//! The confirm's text work, written to give what the Python client gives:
//! Python's idea of white space, `shlex.quote`, the value quoting of
//! `form_contract._quote_value` and the one-pass placeholder substitution
//! of `substitute_template`. `conformance/cli/forms/quote-vectors.json`
//! holds Python's own answers on a fixed and a random set of inputs.

use std::borrow::Cow;

/// Python's `str.isspace` for one character: Unicode white space, plus the
/// four separators U+001C to U+001F, which Python counts and Rust does not.
pub(crate) fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `str.strip()` with no argument.
pub(crate) fn py_strip(text: &str) -> &str {
    text.trim_matches(is_py_space)
}

/// Python's `shlex.quote`: the text unchanged when every character is one
/// a POSIX shell reads literally, else wrapped in single quotes, each
/// single quote inside spelled `'"'"'`.
pub(crate) fn shlex_quote(text: &str) -> Cow<'_, str> {
    if text.is_empty() {
        return Cow::Borrowed("''");
    }
    let safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if text.chars().all(safe) {
        return Cow::Borrowed(text);
    }
    Cow::Owned(format!("'{}'", text.replace('\'', "'\"'\"'")))
}

/// One field value as the confirm puts it into the command: trimmed, and
/// quoted only when white space is left inside it, so the server's POSIX
/// tokenizer reads it as one argument. Blank gives "".
pub(crate) fn quote_value(value: &str) -> String {
    let stripped = py_strip(value);
    if stripped.chars().any(is_py_space) {
        shlex_quote(stripped).into_owned()
    } else {
        stripped.to_owned()
    }
}

/// Replaces each `{key}` of a known key with its value in one pass from the
/// left; where two keys could match at one place, the earlier key in
/// `values` wins (the alternation order of Python's pattern). A value is
/// written as it is and never read again, so a value that spells another
/// placeholder stays literal.
pub(crate) fn substitute(template: &str, values: &[(String, String)]) -> String {
    let mut out = String::with_capacity(template.len());
    let mut at = 0;
    while let Some(c) = template[at..].chars().next() {
        if c == '{' {
            let after = &template[at + 1..];
            let found = values.iter().find(|(key, _)| {
                after
                    .strip_prefix(key.as_str())
                    .is_some_and(|rest| rest.starts_with('}'))
            });
            if let Some((key, value)) = found {
                out.push_str(value);
                at += key.len() + 2;
                continue;
            }
        }
        out.push(c);
        at += c.len_utf8();
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn vectors() -> Value {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../../conformance/cli/forms/quote-vectors.json"
        );
        let text = std::fs::read_to_string(path).expect("the quoting vectors");
        serde_json::from_str(&text).expect("valid JSON")
    }

    #[test]
    fn quoting_gives_what_python_gives_on_every_vector() {
        let vectors = vectors();
        let cases = vectors["vectors"].as_array().expect("a list");
        assert!(cases.len() > 400, "the vector file lost its cases");
        for case in cases {
            let input = case["input"].as_str().expect("text");
            assert_eq!(
                shlex_quote(input),
                case["shlex_quote"].as_str().expect("text"),
                "shlex.quote of {input:?}"
            );
            assert_eq!(
                quote_value(input),
                case["quote_value"].as_str().expect("text"),
                "_quote_value of {input:?}"
            );
        }
    }

    #[test]
    fn white_space_is_exactly_what_python_calls_white_space() {
        let vectors = vectors();
        let python: Vec<u32> = vectors["isspace"]
            .as_array()
            .expect("a list")
            .iter()
            .map(|hex| u32::from_str_radix(hex.as_str().expect("text"), 16).expect("hex"))
            .collect();
        let ours: Vec<u32> = (0..=0x10_FFFF)
            .filter_map(char::from_u32)
            .filter(|&c| is_py_space(c))
            .map(u32::from)
            .collect();
        assert_eq!(ours, python);
    }

    fn values(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs
            .iter()
            .map(|(key, value)| ((*key).to_owned(), (*value).to_owned()))
            .collect()
    }

    #[test]
    fn a_value_that_spells_a_placeholder_is_not_expanded_again() {
        let values = values(&[("a", "{b}"), ("b", "{a}")]);
        assert_eq!(substitute("x {a} {b} {a}", &values), "x {b} {a} {b}");
    }

    #[test]
    fn unknown_placeholders_and_stray_braces_stay_as_they_are() {
        let values = values(&[("a", "1")]);
        assert_eq!(substitute("{c} {a {a}} }{", &values), "{c} {a 1} }{");
    }

    #[test]
    fn where_two_keys_match_at_one_place_the_first_key_wins() {
        // "{a}b}" holds both "{a}" and "{a}b}": Python's alternation tries
        // the keys in insertion order.
        assert_eq!(
            substitute("{a}b}", &values(&[("a", "1"), ("a}b", "2")])),
            "1b}"
        );
        assert_eq!(
            substitute("{a}b}", &values(&[("a}b", "2"), ("a", "1")])),
            "2"
        );
    }

    #[test]
    fn substitution_steps_over_multibyte_text() {
        let values = values(&[("ключ", "é")]);
        assert_eq!(substitute("🙂{ключ}ß", &values), "🙂éß");
    }
}
