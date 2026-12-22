//! JSON text written byte for byte the way Python's `json.dumps` writes it.
//!
//! Two consumers need Python's exact bytes: the conformance digest (sorted
//! keys, no whitespace; `conformance/cli/README.md`, "Digests") and the
//! one-shot `--format json` lines that scripts parse (insertion order, the
//! default `", "` and `": "` separators). Both write non-ASCII unescaped and
//! floats in Python `repr` form, which no JSON library reproduces: `1e-05`,
//! `1e+16`, `4.8`, `0.0`. An export, the values a tool row shows and the
//! snapshot a `script:` segment reads are written the same way.

use serde_json::Value;

/// The digest input: keys sorted by code point at every depth, no
/// whitespace, UTF-8, non-ASCII unescaped (`json.dumps(sort_keys=True,
/// separators=(",", ":"), ensure_ascii=False)`).
#[must_use]
pub fn canonical(value: &Value) -> String {
    let mut out = String::new();
    write(&mut out, value, true);
    out
}

/// `value` with every object's keys in code point order (`sort_keys`).
/// Stated here, not left to the JSON library: its map keeps insertion order
/// when another crate turns that feature on.
#[must_use]
pub fn sorted(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by_key(|(key, _)| *key);
            Value::Object(
                entries
                    .into_iter()
                    .map(|(key, value)| (key.clone(), sorted(value)))
                    .collect(),
            )
        }
        Value::Array(items) => Value::Array(items.iter().map(sorted).collect()),
        other => other.clone(),
    }
}

/// One line as Python's `json.dumps(value, ensure_ascii=False)` prints it:
/// keys in the map's own order, `", "` and `": "` separators.
#[must_use]
pub fn dumps(value: &Value) -> String {
    let mut out = String::new();
    write(&mut out, value, false);
    out
}

/// `json.dumps(value, indent=indent, ensure_ascii=False)`: keys in the
/// map's own order, each item on a line of its own indented `indent`
/// spaces a level, `": "` after a key, empty lists and objects as `[]` and
/// `{}`.
#[must_use]
pub fn dumps_indented(value: &Value, indent: usize) -> String {
    let mut out = String::new();
    write_indented(&mut out, value, indent, 0);
    out
}

fn write_indented(out: &mut String, value: &Value, indent: usize, depth: usize) {
    let newline = |out: &mut String, depth: usize| {
        out.push('\n');
        out.push_str(&" ".repeat(indent * depth));
    };
    match value {
        Value::Array(items) if !items.is_empty() => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                newline(out, depth + 1);
                write_indented(out, item, indent, depth + 1);
            }
            newline(out, depth);
            out.push(']');
        }
        Value::Object(map) if !map.is_empty() => {
            out.push('{');
            for (index, (key, item)) in map.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                newline(out, depth + 1);
                write_str(out, key);
                out.push_str(": ");
                write_indented(out, item, indent, depth + 1);
            }
            newline(out, depth);
            out.push('}');
        }
        other => write(out, other, false),
    }
}

fn write(out: &mut String, value: &Value, canonical: bool) {
    let (comma, colon) = if canonical { (",", ":") } else { (", ", ": ") };
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => match (number.as_i64(), number.as_u64(), number.as_f64()) {
            (Some(int), _, _) => out.push_str(&int.to_string()),
            (None, Some(int), _) => out.push_str(&int.to_string()),
            (None, None, Some(float)) => out.push_str(&float_repr(float)),
            (None, None, None) => out.push_str("null"),
        },
        Value::String(text) => write_str(out, text),
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push_str(comma);
                }
                write(out, item, canonical);
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            if canonical {
                // Byte order of UTF-8 is code point order.
                entries.sort_by(|a, b| a.0.cmp(b.0));
            }
            out.push('{');
            for (index, (key, item)) in entries.into_iter().enumerate() {
                if index > 0 {
                    out.push_str(comma);
                }
                write_str(out, key);
                out.push_str(colon);
                write(out, item, canonical);
            }
            out.push('}');
        }
    }
}

/// `json.dumps(ensure_ascii=False)` escaping: the quote, the backslash and
/// the C0 controls; `\b \f \n \r \t` in short form, others as lowercase
/// `\u00xx`. Nothing else is escaped (not DEL, not C1, not U+2028).
fn write_str(out: &mut String, text: &str) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if u32::from(c) < 0x20 => out.push_str(&format!("\\u{:04x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Python's `repr(float)`: the shortest digits that round-trip, positional
/// from 1e-4 up to (not including) 1e16 with at least one fractional digit,
/// exponential outside that range with a signed exponent of at least two
/// digits. Non-finite values never occur in JSON-derived data and are
/// written as Python writes them.
#[must_use]
pub fn float_repr(value: f64) -> String {
    if value.is_nan() {
        return "NaN".to_owned();
    }
    if value.is_infinite() {
        return if value > 0.0 { "Infinity" } else { "-Infinity" }.to_owned();
    }
    // `{:e}` gives the shortest round-trip digits, as `d.ddde<exp>`.
    let scientific = format!("{value:e}");
    let (mantissa, exponent) = scientific.split_once('e').unwrap_or((&scientific, "0"));
    let (sign, mantissa) = match mantissa.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", mantissa),
    };
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let exponent: i64 = exponent.parse().unwrap_or(0);
    // The value is 0.DIGITS times ten to the power of `point`.
    let point = exponent + 1;
    let mut out = String::from(sign);
    if point <= -4 || point > 16 {
        let (first, rest) = digits.split_at(1.min(digits.len()));
        out.push_str(first);
        if !rest.is_empty() {
            out.push('.');
            out.push_str(rest);
        }
        let magnitude = exponent.unsigned_abs();
        out.push_str(&format!(
            "e{}{magnitude:02}",
            if exponent < 0 { '-' } else { '+' }
        ));
    } else if point <= 0 {
        out.push_str("0.");
        out.push_str(&"0".repeat(point.unsigned_abs() as usize));
        out.push_str(&digits);
    } else {
        let point = point as usize;
        if point >= digits.len() {
            out.push_str(&digits);
            out.push_str(&"0".repeat(point - digits.len()));
            out.push_str(".0");
        } else {
            out.push_str(&digits[..point]);
            out.push('.');
            out.push_str(&digits[point..]);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn floats_print_as_python_repr() {
        // Each expected string is what CPython 3.12 prints for repr(x).
        let cases = [
            (4.8, "4.8"),
            (1.0, "1.0"),
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1e-5, "1e-05"),
            (1.5e-10, "1.5e-10"),
            (0.0001, "0.0001"),
            (1e16, "1e+16"),
            (1.5e16, "1.5e+16"),
            (1e15, "1000000000000000.0"),
            (123.456, "123.456"),
            (1.781, "1.781"),
            (0.1 + 0.2, "0.30000000000000004"),
            (946_684_800.034_616, "946684800.034616"),
            (-2.5e300, "-2.5e+300"),
            (5e-324, "5e-324"),
            (12_345_678_901_234_567_890.0, "1.2345678901234567e+19"),
        ];
        for (value, expected) in cases {
            assert_eq!(float_repr(value), expected, "repr of {value:e}");
        }
    }

    #[test]
    fn canonical_sorts_keys_and_escapes_like_python() {
        let value = json!({"b": [1, 2.0, null, true], "a": "q\"\\\n\t\u{1}\u{7f}é\u{2028}", "é": {}, "Z": []});
        // json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert_eq!(
            canonical(&value),
            "{\"Z\":[],\"a\":\"q\\\"\\\\\\n\\t\\u0001\u{7f}é\u{2028}\",\"b\":[1,2.0,null,true],\"é\":{}}"
        );
    }

    #[test]
    fn indented_dumps_write_what_python_writes() {
        let value: Value = serde_json::from_str(
            r#"{"version": 1, "x": {"b": [1.0, "日本", {}], "a": []}, "e": {}, "n": null}"#,
        )
        .expect("valid JSON");
        // json.dumps(v, indent=2, ensure_ascii=False)
        assert_eq!(
            dumps_indented(&value, 2),
            "{\n  \"version\": 1,\n  \"x\": {\n    \"b\": [\n      1.0,\n      \"日本\",\n      {}\n    ],\n    \"a\": []\n  },\n  \"e\": {},\n  \"n\": null\n}"
        );
        assert_eq!(dumps_indented(&json!([]), 2), "[]");
        assert_eq!(dumps_indented(&json!("a\"b"), 2), "\"a\\\"b\"");
    }

    #[test]
    fn dumps_keeps_insertion_order_and_python_separators() {
        let value: Value =
            serde_json::from_str(r#"{"type": "x", "b": {"z": 1, "a": [1.0, "日本"]}}"#)
                .expect("valid JSON");
        assert_eq!(
            dumps(&value),
            r#"{"type": "x", "b": {"z": 1, "a": [1.0, "日本"]}}"#
        );
    }
}
