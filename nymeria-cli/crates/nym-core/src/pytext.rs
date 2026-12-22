//! Python's rules for text and truth, stated once.
//!
//! The backend and the Python client read values with `str.strip`,
//! `str.splitlines`, `str(x or "")` and truthiness. Where this client reads
//! the same values it must decide as they do, and Rust's own rules differ:
//! Python counts the separators U+001C to U+001F as white space, and breaks
//! lines on ten characters.

use serde_json::Value;

use crate::pyjson;

/// `str.isspace` for one character: Unicode white space plus the four
/// separators U+001C to U+001F, which Python counts and Rust does not.
#[must_use]
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `str.strip()` with no argument.
#[must_use]
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// The characters `str.splitlines()` breaks on.
pub(crate) fn is_line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\u{b}'
            | '\u{c}'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

/// `str.splitlines()`: a CRLF is one break, and a break at the end starts
/// no further line.
pub(crate) fn lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((index, c)) = chars.next() {
        if !is_line_break(c) {
            continue;
        }
        lines.push(&text[start..index]);
        start = index + c.len_utf8();
        if c == '\r' && chars.peek().is_some_and(|&(_, next)| next == '\n') {
            chars.next();
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// `str.title()`: a letter after a non-letter is upper case, every other
/// letter lower case.
#[must_use]
pub fn title_case(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut in_word = false;
    for c in text.chars() {
        if c.is_alphabetic() {
            if in_word {
                out.extend(c.to_lowercase());
            } else {
                out.extend(c.to_uppercase());
            }
            in_word = true;
        } else {
            out.push(c);
            in_word = false;
        }
    }
    out
}

/// The truth of a JSON value: null, false, zero and empty text, lists and
/// objects are false.
#[must_use]
pub fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|number| number != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// `a or b` for texts.
pub(crate) fn or<'a>(text: &'a str, default: &'a str) -> &'a str {
    if text.is_empty() { default } else { text }
}

/// Text of a value: strings as they are, other scalars as `str()` spells
/// them (`True`, `5`, `4.8`), absent and null as "".
pub(crate) fn text(value: Option<&Value>) -> String {
    match value {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(text)) => text.clone(),
        Some(Value::Bool(flag)) => if *flag { "True" } else { "False" }.to_owned(),
        // Python prints its repr of a container (`{'k': 'v'}`); this is its
        // JSON (`{"k": "v"}`), deviation D55. No server sends one here.
        Some(other) => pyjson::dumps(other),
    }
}

/// `str(x or "")`: a falsy value is "", anything else its text.
pub(crate) fn truthy_text(value: Option<&Value>) -> String {
    text(value.filter(|value| truthy(value)))
}

/// `int(x)` for a number: floats truncate toward zero.
pub(crate) fn truncated_int(value: &Value) -> Option<i64> {
    let number = value.as_number()?;
    number
        .as_i64()
        .or_else(|| number.as_f64().map(|float| float as i64))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn strip_takes_the_separators_rust_does_not_call_white_space() {
        assert_eq!(strip("\u{1c}\u{1d} \u{a0}a b\u{1e}\u{1f}\n"), "a b");
        // A zero width space is no white space to either.
        assert_eq!(strip("\u{200b}a"), "\u{200b}a");
        assert_eq!(strip(" \u{1f} "), "");
    }

    #[test]
    fn lines_break_where_splitlines_does() {
        assert_eq!(
            lines("a\r\nb\rc\n\nd\u{b}e\u{85}f\u{2028}g\u{1c}h\n"),
            ["a", "b", "c", "", "d", "e", "f", "g", "h"]
        );
        assert_eq!(lines(""), Vec::<&str>::new());
        assert_eq!(lines("\n"), [""]);
        // U+001F is white space and no line break.
        assert_eq!(lines("a\u{1f}b"), ["a\u{1f}b"]);
    }

    #[test]
    fn title_case_starts_a_word_after_every_non_letter() {
        assert_eq!(
            title_case("tool_result of BOB's 3rd"),
            "Tool_Result Of Bob'S 3Rd"
        );
        assert_eq!(title_case("élan ÉTÉ"), "Élan Été");
        assert_eq!(title_case(""), "");
    }

    #[test]
    fn a_value_is_true_unless_it_is_null_false_zero_or_empty() {
        for falsy in [
            json!(null),
            json!(false),
            json!(0),
            json!(0.0),
            json!(-0.0),
            json!(""),
            json!([]),
            json!({}),
        ] {
            assert!(!truthy(&falsy), "{falsy}");
            assert_eq!(truthy_text(Some(&falsy)), "", "{falsy}");
        }
        for (value, spelled) in [
            (json!(true), "True"),
            (json!(-1), "-1"),
            (json!(0.5), "0.5"),
            (json!(" "), " "),
            (json!("0"), "0"),
            (json!([0]), "[0]"),
            (json!({"a": null}), r#"{"a": null}"#),
        ] {
            assert!(truthy(&value), "{value}");
            assert_eq!(truthy_text(Some(&value)), spelled);
        }
        assert_eq!(truthy_text(None), "");
        // Only `or ""` turns a false value into nothing.
        assert_eq!(text(Some(&json!(0))), "0");
        assert_eq!(text(Some(&json!(false))), "False");
    }

    #[test]
    fn a_float_is_cut_toward_zero_and_text_is_no_number() {
        assert_eq!(truncated_int(&json!(12.9)), Some(12));
        assert_eq!(truncated_int(&json!(-12.9)), Some(-12));
        assert_eq!(truncated_int(&json!(7)), Some(7));
        assert_eq!(truncated_int(&json!("7")), None);
        assert_eq!(truncated_int(&json!(true)), None);
    }
}
