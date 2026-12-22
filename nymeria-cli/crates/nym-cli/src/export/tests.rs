//! `/export`'s formats and `/import`'s reading, against what the Python
//! client's `commands/export.py` writes (behaviors E2, E4, E5, I2, I3).

use std::time::{Duration, UNIX_EPOCH};

use serde_json::{Value, json};

use super::*;

/// 2026-12-20T03:04:05.000250Z.
fn now() -> SystemTime {
    UNIX_EPOCH + Duration::from_micros(1_797_735_845_000_250)
}

fn messages() -> Vec<Value> {
    serde_json::from_str(
        r#"[
        {"role": "user", "content": "Héllo", "id": 1},
        {"type": "ai", "content": [{"type": "text", "text": "Hi"}, {"content": "there"}, 7],
         "toolCalls": [{"name": "web_search"}, {"function": {"name": "bash"}}, {"x": 1}]},
        {"role": "tool", "content": "short"},
        {"role": "custom_role-x", "content": null}
    ]"#,
    )
    .unwrap()
}

fn export<'a>(messages: &'a [Value], row: Option<&'a Value>) -> Export<'a> {
    Export {
        thread_id: "1a2b3c4d5e",
        title: "Trip plans",
        messages,
        row,
        now: now(),
    }
}

#[test]
fn the_json_export_is_pythons_document_indented_as_python_indents_it() {
    let messages = messages();
    let row = json!({"thread_id": "1a2b3c4d5e", "title": "Trip plans"});
    let text = render(&export(&messages, Some(&row)), Format::Json);
    let document: Value = serde_json::from_str(&text).unwrap();
    let keys: Vec<&str> = document
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        keys,
        [
            "version",
            "exported_at",
            "thread_id",
            "title",
            "message_count",
            "messages",
            "thread_metadata"
        ]
    );
    assert_eq!(document["exported_at"], "2026-12-20T03:04:05.000250+00:00");
    assert_eq!(document["message_count"], 4);
    assert_eq!(document["messages"], Value::Array(messages.clone()));
    assert!(
        text.starts_with("{\n  \"version\": 1,\n  \"exported_at\""),
        "{text}"
    );
    assert!(
        text.contains("\"content\": \"Héllo\""),
        "non-ASCII kept: {text}"
    );
    assert!(
        !text.ends_with('\n'),
        "Python's dumps ends without a line feed"
    );
    // An unlisted thread has no metadata key at all.
    let text = render(&export(&messages, None), Format::Json);
    assert!(!text.contains("thread_metadata"));
}

#[test]
fn the_markdown_export_labels_roles_and_tool_calls_as_python_does() {
    let messages = messages();
    let text = render(&export(&messages, None), Format::Markdown);
    let expected = "# Trip plans\n\nThread: `1a2b3c4d5e`  \nExported: 2026-12-20 03:04:05 UTC  \n\
                    Messages: 4\n\n---\n\n### You\n\nHéllo\n\n---\n\n### Nymeria\n\nHi there 7\n\n\
                    > **Tool call:** `web_search`\n> **Tool call:** `bash`\n> **Tool call:** \
                    `unknown`\n\n---\n\n### Tool\n\nshort\n\n---\n\n### Custom_Role-X\n\n---\n";
    assert_eq!(text, expected);
}

#[test]
fn the_lines_export_is_one_python_dumps_per_message() {
    let messages = messages();
    let text = render(&export(&messages, None), Format::Lines);
    let lines: Vec<&str> = text.lines().collect();
    assert_eq!(lines.len(), 4);
    assert_eq!(lines[0], r#"{"role": "user", "content": "Héllo", "id": 1}"#);
    assert!(text.ends_with('\n'));
    assert_eq!(render(&export(&[], None), Format::Lines), "");
}

#[test]
fn sanitize_replaces_long_or_listed_tool_output_only() {
    let long = "é".repeat(201);
    let messages = vec![
        json!({"role": "tool", "content": long}),
        json!({"role": "tool", "content": "é".repeat(200)}),
        json!({"type": "TOOL", "content": [{"text": "x"}]}),
        json!({"role": "user", "content": long}),
    ];
    let cleaned = sanitize_messages(messages);
    assert_eq!(cleaned[0]["content"], SANITIZED);
    assert_eq!(
        cleaned[1]["content"],
        "é".repeat(200),
        "200 characters stay"
    );
    assert_eq!(cleaned[2]["content"], SANITIZED);
    assert_eq!(cleaned[3]["content"], long, "not a tool message");
}

#[test]
fn export_words_read_as_python_reads_them_plus_force() {
    let words =
        |line: &str| -> Vec<String> { line.split_whitespace().map(str::to_owned).collect() };
    let args = export_args(&words("MD --output notes.md --sanitize --force")).unwrap();
    assert_eq!(
        args,
        ExportArgs {
            format: Format::Markdown,
            output: Some("notes.md".to_owned()),
            sanitize: true,
            force: true,
        }
    );
    let args = export_args(&words("-o a.json jsonl extra")).unwrap();
    assert_eq!(
        (args.format, args.output.as_deref()),
        (Format::Lines, Some("a.json"))
    );
    assert_eq!(
        export_args(&words("--output=x=y.json"))
            .unwrap()
            .output
            .as_deref(),
        Some("x=y.json")
    );
    assert_eq!(export_args(&[]).unwrap().format, Format::Json);
    assert_eq!(
        export_args(&words("pdf")),
        Err("There is no format \"pdf\". Use json, md or jsonl.".to_owned())
    );
    // `--output` with nothing after it is a format word, as in Python.
    assert_eq!(
        export_args(&words("--output")),
        Err("There is no format \"--output\". Use json, md or jsonl.".to_owned())
    );
}

#[test]
fn an_output_name_gives_the_format_unless_a_format_word_is_typed() {
    // D126: `--output notes.md` alone writes Markdown, as its name says.
    let words =
        |line: &str| -> Vec<String> { line.split_whitespace().map(str::to_owned).collect() };
    let format = |line: &str| export_args(&words(line)).unwrap().format;
    assert_eq!(format("--output notes.md"), Format::Markdown);
    assert_eq!(format("-o ~/a/log.JSONL"), Format::Lines);
    assert_eq!(format("--output=thread.json"), Format::Json);
    assert_eq!(format("--force -o notes.Md"), Format::Markdown);
    assert_eq!(
        format("json --output notes.md"),
        Format::Json,
        "the word wins"
    );
    assert_eq!(
        format("--output notes.txt"),
        Format::Json,
        "else the default"
    );
    assert_eq!(format("--output md"), Format::Json, "a name, no extension");
    assert_eq!(format("--output dir.md/notes"), Format::Json);
}

#[test]
fn the_default_name_and_title_are_pythons() {
    assert_eq!(
        default_name("1a2b3c4d5e6f", Format::Markdown, now()),
        "nymeria-export-1a2b3c4d-20261220-030405.md"
    );
    assert_eq!(title(None), "New Chat");
    assert_eq!(title(Some(&json!({"title": "  "}))), "New Chat");
    assert_eq!(title(Some(&json!({"title": " Trip "}))), "Trip");
}

#[test]
fn an_import_reads_the_title_and_counts_as_python_does() {
    let text = r#"{"title": "", "thread_title": "Old", "messages": [{"role": "user"}, {"type": "human"}, {"role": "ai"}]}"#;
    assert_eq!(
        read_import(text, "x.json"),
        Ok(Imported {
            title: "Old".to_owned(),
            messages: 3,
        })
    );
    let untitled = read_import(r#"{"messages": []}"#, "trip.json").unwrap();
    assert_eq!(untitled.title, "Import from trip.json");
    assert_eq!(
        read_import("[1]", "x"),
        Err(
            "This is not an exported thread: a JSON export has a \"messages\" list. /export json \
             writes one."
                .to_owned()
        )
    );
    assert_eq!(
        read_import(r#"{"messages": {}}"#, "x"),
        Err(
            "This is not an exported thread: a JSON export has a \"messages\" list. /export json \
             writes one."
                .to_owned()
        )
    );
    assert!(
        read_import("{", "x")
            .unwrap_err()
            .starts_with("This is not JSON: ")
    );
}
