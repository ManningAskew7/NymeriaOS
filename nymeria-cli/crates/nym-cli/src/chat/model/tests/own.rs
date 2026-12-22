//! The client's own look and session commands (milestone 3b, lane A):
//! `/theme`, `/toolicon`, `/statusbar`, `/details`, `/copy`, `/transcript`.
//! The ids (T1, S4, ...) are the expected behaviors of the lane's report.

use nym_core::row::Color;
use nym_core::state::{
    Artifact, AssistantMessage, CommandLevel, Diagnostic, ErrorNotice, Phase as ReplyPhase, Step,
    ToolStatus, ToolStep,
};
use nym_render::status::{Bar, SegmentGroup, SegmentKey, SegmentRef};
use nym_term::caps::{Clipboard, Platform, TerminalInfo};
use serde_json::json;

use super::super::inspect::COPY_LIMIT;
use super::commands::{exchanges, run};
use super::*;
use crate::chat::clipboard_io::{Copied, Native, Order};
use crate::look::{Appearance, AppearanceEdit};

const CONFIG: &str = "/home/someone/.nymeria/cli.json";

/// A connected session whose `cli.json` is at [`CONFIG`].
fn session() -> Chat {
    let mut chat = ready();
    chat.config_path = Some(CONFIG.to_owned());
    chat
}

/// The answer to `line`: its exchange's output and level, after checking
/// that the line left the composer and nothing went to the server (A1, A3).
fn answered(chat: &mut Chat, line: &str) -> (String, CommandLevel, Vec<Effect>) {
    let before = exchanges(chat).len();
    let effects = run(chat, line, at(1));
    assert!(
        !effects.iter().any(|effect| matches!(
            effect,
            Effect::Execute { .. } | Effect::Send { .. } | Effect::FetchCatalog
        )),
        "{line}: {effects:?}"
    );
    assert_eq!(chat.composer.text(), "", "{line}: the line was taken");
    let all = exchanges(chat);
    assert_eq!(all.len(), before + 1, "{line}: one exchange");
    let exchange = all[before];
    assert_eq!(exchange.line, line);
    (exchange.output.clone(), exchange.level, effects)
}

/// The change `line` hands the loop to save, with what it says once saved.
fn customize(chat: &mut Chat, line: &str) -> (AppearanceEdit, String) {
    let effects = run(chat, line, at(1));
    assert_eq!(chat.composer.text(), "", "{line}");
    let found = effects.into_iter().find_map(|effect| match effect {
        Effect::Customize {
            line: echoed,
            edit,
            done,
        } => {
            assert_eq!(echoed, line);
            Some((edit, done))
        }
        _ => None,
    });
    found.unwrap_or_else(|| panic!("{line}: no change to save; {:?}", exchanges(chat)))
}

/// Saves as the loop does with a file that holds `file` now.
fn save(chat: &mut Chat, line: &str, mut file: Appearance) -> String {
    let (edit, done) = customize(chat, line);
    edit.apply(&mut file);
    chat.customized(line, &done, Ok(file));
    let last = (*exchanges(chat).last().expect("an answer")).clone();
    assert_eq!(last.level, CommandLevel::Success, "{}", last.output);
    last.output
}

/// A refused argument: an error exchange, nothing to save, no change (A2).
fn refused(chat: &mut Chat, line: &str) -> String {
    let look = chat.appearance();
    let (output, level, effects) = answered(chat, line);
    assert_eq!(level, CommandLevel::Error, "{line}: {output}");
    assert!(
        !effects
            .iter()
            .any(|effect| matches!(effect, Effect::Customize { .. })),
        "{line}"
    );
    assert_eq!(chat.appearance(), look, "{line}: nothing changed");
    output
}

// ----- /theme ---------------------------------------------------------------

#[test]
fn the_theme_lists_every_slot_its_color_and_where_it_is_kept() {
    // T1.
    let mut chat = session();
    save(
        &mut chat,
        "/theme set prompt #ff0000",
        Appearance::default(),
    );
    for line in ["/theme", "/theme show", "/THEME SHOW"] {
        let (output, level, _) = answered(&mut chat, line);
        assert_eq!(level, CommandLevel::Info);
        let lines: Vec<&str> = output.lines().collect();
        assert_eq!(lines[0], "Theme");
        assert_eq!(lines[1], "  status_fg         #E8EAED  default");
        assert!(
            lines.contains(&"  prompt            #FF0000  custom"),
            "{output}"
        );
        assert!(
            lines.contains(&"  input_bg          #151A24  default"),
            "{output}"
        );
        assert_eq!(lines.len(), 1 + 23 + 2, "{output}");
        assert_eq!(lines.last(), Some(&format!("Config: {CONFIG}").as_str()));
    }
}

#[test]
fn a_theme_change_is_saved_first_and_then_drawn() {
    // T2, F5.
    let mut chat = session();
    let (edit, done) = customize(&mut chat, "/theme set PROMPT #ff00aa");
    assert_eq!(
        edit,
        AppearanceEdit::SetColor {
            slot: "prompt",
            color: "#FF00AA".to_owned()
        }
    );
    assert_eq!(done, "Set prompt to #FF00AA.");
    assert_eq!(
        chat.theme,
        Theme::default(),
        "nothing applied before the save"
    );
    let mut file = Appearance::default();
    edit.apply(&mut file);
    chat.customized("/theme set PROMPT #ff00aa", &done, Ok(file));
    assert_eq!(chat.theme.prompt, Color::Rgb(0xFF, 0x00, 0xAA));
    assert_eq!(
        exchanges(&chat).last().expect("an answer").output,
        format!("Set prompt to #FF00AA. Saved {CONFIG}.")
    );
    // Its default color is no override.
    let mut chat = session();
    let (edit, _) = customize(&mut chat, "/theme set prompt #bbddfb");
    let mut file = Appearance::default();
    edit.apply(&mut file);
    assert!(file.colors.is_empty(), "{file:?}");
}

#[test]
fn a_bad_theme_argument_changes_nothing_and_says_what_is_valid() {
    // T3, T5, T6, A2.
    let mut chat = session();
    let unknown = refused(&mut chat, "/theme set accent #ffffff");
    assert!(
        unknown.starts_with("Unknown theme slot: accent. Supported slots: status_fg, status_bg,"),
        "{unknown}"
    );
    for (line, said) in [
        (
            "/theme set prompt #fff",
            "Invalid color '#fff'. Use #RRGGBB.",
        ),
        ("/theme set prompt", "Usage: /theme set <slot> <#RRGGBB>"),
        (
            "/theme set prompt #ffffff extra",
            "Usage: /theme set <slot> <#RRGGBB>",
        ),
        (
            "/theme preset dark",
            "Unknown theme preset: dark. Available presets: default",
        ),
        ("/theme preset", "Usage: /theme preset default"),
        ("/theme reset a b", "Usage: /theme reset [slot]"),
        ("/theme show x", "Usage: /theme show"),
        (
            "/theme frobnicate",
            "Usage: /theme show | /theme preset default | /theme set <slot> <#RRGGBB> | \
             /theme reset [slot]",
        ),
        ("/theme set prompt 'unclosed", "A quote is not closed."),
    ] {
        assert_eq!(refused(&mut chat, line), said, "{line}");
    }
}

#[test]
fn theme_resets_and_the_preset_say_what_they_did() {
    // T4, T5.
    let mut chat = session();
    assert_eq!(
        customize(&mut chat, "/theme reset Prompt"),
        (
            AppearanceEdit::ResetColor("prompt"),
            "Reset prompt to #BBDDFB.".to_owned()
        )
    );
    assert_eq!(
        customize(&mut chat, "/theme reset"),
        (
            AppearanceEdit::ResetColors,
            "Reset all theme overrides.".to_owned()
        )
    );
    assert_eq!(
        customize(&mut chat, "/theme preset DEFAULT"),
        (
            AppearanceEdit::ResetColors,
            "Theme preset default applied.".to_owned()
        )
    );
}

#[test]
fn a_change_that_could_not_be_saved_changes_nothing() {
    // F3.
    let mut chat = session();
    let (_, done) = customize(&mut chat, "/theme set prompt #ff0000");
    chat.customized(
        "/theme set prompt #ff0000",
        &done,
        Err(format!(
            "{CONFIG} is not in a format this client knows, so it was left unchanged"
        )),
    );
    assert_eq!(chat.theme, Theme::default());
    let answer = (*exchanges(&chat).last().expect("an answer")).clone();
    assert_eq!(answer.level, CommandLevel::Error);
    assert!(
        answer.output.starts_with("Nothing changed: "),
        "{}",
        answer.output
    );
}

#[test]
fn with_nowhere_to_save_a_change_lasts_for_the_session_and_says_so() {
    // F4.
    let mut chat = ready();
    let output = save(&mut chat, "/toolicon ✦", Appearance::default());
    assert!(
        output.starts_with("Set tool icon to ✦. Not saved: there is no home directory"),
        "{output}"
    );
    assert_eq!(chat.options.tool_icon, "✦");
    let (shown, _, _) = answered(&mut chat, "/toolicon");
    assert!(
        shown.ends_with("Config: none (no home directory, so changes last for this session)"),
        "{shown}"
    );
}

#[test]
fn a_saved_look_is_the_files_whole_look() {
    // F2: what another client saved meanwhile comes with the change.
    let mut chat = session();
    let file = Appearance {
        tool_icon: Some("⊛".to_owned()),
        ..Appearance::default()
    };
    save(&mut chat, "/theme set tool #00ff00", file);
    assert_eq!(chat.theme.tool, Color::Rgb(0, 255, 0));
    assert_eq!(chat.options.tool_icon, "⊛");
}

// ----- /toolicon ------------------------------------------------------------

#[test]
fn the_tool_icon_shows_sets_and_resets() {
    // I1, I2, I4.
    let mut chat = session();
    let (output, level, _) = answered(&mut chat, "/toolicon");
    assert_eq!(level, CommandLevel::Info);
    assert_eq!(
        output,
        format!(
            "Tool icon: ❖  (default)\nSuggestions: ❖  ❈  ✦  ⊛  ✣\n\nSet with /toolicon <glyph>. \
             Config: {CONFIG}"
        )
    );
    for line in ["/toolicon ✦", "/toolicon set ✦", "/toolicon SET ✦"] {
        assert_eq!(
            customize(&mut chat, line),
            (
                AppearanceEdit::SetToolIcon("✦".to_owned()),
                "Set tool icon to ✦.".to_owned()
            ),
            "{line}"
        );
    }
    save(&mut chat, "/toolicon ✦", Appearance::default());
    assert_eq!(chat.options.tool_icon, "✦");
    let (output, _, _) = answered(&mut chat, "/toolicon show");
    assert!(output.starts_with("Tool icon: ✦  (custom)"), "{output}");
    let file = chat.appearance();
    let output = save(&mut chat, "/toolicon reset", file);
    assert_eq!(output, format!("Reset tool icon to ❖. Saved {CONFIG}."));
    assert_eq!(chat.options.tool_icon, "❖");
}

#[test]
fn a_tool_icon_that_is_not_one_cell_is_refused() {
    // I3, A2.
    let mut chat = session();
    for (line, said) in [
        (
            "/toolicon ab",
            "Invalid tool icon 'ab'. Use a single one-cell glyph, e.g. ❖ ❈ ✦ ⊛ ✣.",
        ),
        (
            "/toolicon 🦀",
            "Invalid tool icon '🦀'. Use a single one-cell glyph, e.g. ❖ ❈ ✦ ⊛ ✣.",
        ),
        ("/toolicon set \"\"", "Tool icon cannot be empty."),
        ("/toolicon set", "Usage: /toolicon set <glyph>"),
        ("/toolicon show x", "Usage: /toolicon show"),
        ("/toolicon reset x", "Usage: /toolicon reset"),
        (
            "/toolicon a b",
            "Usage: /toolicon [show] | /toolicon <glyph> | /toolicon set <glyph> | \
             /toolicon reset",
        ),
    ] {
        assert_eq!(refused(&mut chat, line), said, "{line}");
    }
}

// ----- /statusbar -----------------------------------------------------------

#[test]
fn the_status_bars_are_set_as_the_python_client_sets_them() {
    // S2, S3, S5, A2 (quotes group a segment).
    let mut chat = session();
    assert_eq!(
        customize(
            &mut chat,
            "/statusbar set under Context tps \"text:hi there\""
        ),
        (
            AppearanceEdit::SetBar {
                bar: Bar::Under,
                refs: vec![
                    SegmentRef::Group(SegmentGroup::Context),
                    SegmentRef::Key(SegmentKey::Tps),
                    SegmentRef::Text("hi there".to_owned()),
                ]
            },
            "Set under bar to: context tps text:hi there.".to_owned()
        )
    );
    assert_eq!(
        customize(&mut chat, "/statusbar set summary OFF"),
        (
            AppearanceEdit::SetBar {
                bar: Bar::Turn,
                refs: Vec::new()
            },
            "Hid the turn line.".to_owned()
        )
    );
    assert_eq!(
        customize(&mut chat, "/statusbar reset under"),
        (
            AppearanceEdit::ResetBar(Bar::Under),
            "Hid the under bar.".to_owned()
        )
    );
    assert_eq!(
        customize(&mut chat, "/statusbar reset"),
        (
            AppearanceEdit::ResetBars,
            "Reset all status bars to defaults.".to_owned()
        )
    );
    save(
        &mut chat,
        "/statusbar set under model text:x",
        Appearance::default(),
    );
    assert_eq!(
        chat.layout.under,
        [
            SegmentRef::Key(SegmentKey::Model),
            SegmentRef::Text("x".to_owned())
        ]
    );
    let file = chat.appearance();
    save(&mut chat, "/statusbar set turn tps", file);
    assert_eq!(
        chat.options.turn_layout,
        Some(vec![SegmentRef::Key(SegmentKey::Tps)]),
        "the summary line follows"
    );
}

#[test]
fn a_bad_status_bar_argument_changes_nothing() {
    // S3, S5, A2.
    let mut chat = session();
    for (line, said) in [
        (
            "/statusbar set top off",
            "The top bar cannot be hidden; use /statusbar reset top to restore the default \
             segments.",
        ),
        (
            "/statusbar set side model",
            "Unknown bar: side. Use one of: top, under, turn",
        ),
        ("/statusbar set under \"text:open", "A quote is not closed."),
        (
            "/statusbar reset top under",
            "Usage: /statusbar reset [top|under|turn]",
        ),
        ("/statusbar show all", "Usage: /statusbar show"),
    ] {
        assert_eq!(refused(&mut chat, line), said, "{line}");
    }
    let unknown = refused(&mut chat, "/statusbar set under bogus");
    assert!(
        unknown.starts_with("Unknown segment: bogus. The segments are activity, notice,"),
        "{unknown}"
    );
    let usage = refused(&mut chat, "/statusbar set top");
    assert!(
        usage.starts_with("Usage: /statusbar set <top|under|turn> <segment...> (e.g."),
        "{usage}"
    );
}

#[test]
fn a_typed_script_segment_is_saved_with_the_whole_rest_as_its_command() {
    // Milestone 5, S1.
    let mut chat = session();
    let said = save(
        &mut chat,
        r#"/statusbar set under model "script:git -C ~/src branch --show-current""#,
        Appearance::default(),
    );
    assert_eq!(
        said,
        format!(
            "Set under bar to: model script:git -C ~/src branch --show-current. Saved {CONFIG}."
        )
    );
    assert_eq!(
        chat.layout.under,
        [
            SegmentRef::Key(SegmentKey::Model),
            SegmentRef::Script("git -C ~/src branch --show-current".to_owned())
        ]
    );
    assert_eq!(
        refused(&mut chat, "/statusbar set under script:"),
        "script: needs a command, e.g. script:~/bin/statusline.sh"
    );
}

#[test]
fn a_script_or_text_segment_split_at_its_spaces_is_shown_quoted() {
    // Live check L6 (D151).
    let mut chat = session();
    let said = refused(
        &mut chat,
        "/statusbar set under script:date +%H:%M:%S model",
    );
    let (first, hint) = said.split_once('\n').expect("two lines");
    assert!(
        first.starts_with("Unknown segment: +%H:%M:%S. The segments are"),
        "{said}"
    );
    assert_eq!(
        hint,
        "A script: or text: segment with spaces is written in quotes: \"script:date +%H:%M:%S\""
    );
    let said = refused(&mut chat, "/statusbar set turn model text:on call today");
    assert!(
        said.ends_with("written in quotes: \"text:on call today\""),
        "{said}"
    );
    // Nothing custom before it: the word is simply unknown.
    let said = refused(&mut chat, "/statusbar set under model bogus");
    assert!(!said.contains("quotes"), "{said}");
}

#[test]
fn the_status_bar_listing_says_what_a_script_segment_is() {
    // S1.
    let mut chat = session();
    save(&mut chat, "/statusbar set turn off", Appearance::default());
    let (output, level, _) = answered(&mut chat, "/statusbar");
    assert_eq!(level, CommandLevel::Info);
    let lines: Vec<&str> = output.lines().collect();
    assert_eq!(lines[0], "Status bars");
    assert!(lines[1].starts_with("  top    (default) activity notice context_percent"));
    assert_eq!(lines[2], "  under  (hidden)");
    assert_eq!(lines[3], "  turn   (hidden)  (after each turn)");
    assert!(
        output.contains("\nscript:<command> shows the first line it prints\n"),
        "{output}"
    );
    assert_eq!(lines.last(), Some(&format!("Config: {CONFIG}").as_str()));
}

#[test]
fn before_the_connection_a_look_command_answers_in_a_launch_note() {
    // A1.
    let mut chat = chat();
    chat.config_path = Some(CONFIG.to_owned());
    run(&mut chat, "/toolicon", at(1));
    assert!(chat.session.transcript.is_empty());
    assert!(
        chat.notes()
            .iter()
            .any(|note| note.text().starts_with("Tool icon: ❖"))
    );
}

// ----- /details -------------------------------------------------------------

fn tool(id: &str, name: &str, args: serde_json::Value, result: serde_json::Value) -> Step {
    Step::Tool(Box::new(ToolStep {
        id: id.to_owned(),
        name: name.to_owned(),
        args: args.as_object().cloned().unwrap_or_default(),
        result,
        status: ToolStatus::Success,
        artifacts: Vec::new(),
        duration_ms: None,
        started: None,
        ended: None,
    }))
}

fn reply_of(steps: Vec<Step>) -> Entry {
    let mut message = AssistantMessage::new(ReplyPhase::Processing, at(0));
    message.status = nym_core::state::MessageStatus::Complete;
    message.steps = steps;
    Entry::Assistant(message)
}

/// Two replies: one with a thinking step and a tool call, a later one with
/// a tool call whose result reads like markdown.
fn inspected() -> Chat {
    let mut chat = session();
    chat.session.transcript.push(reply_of(vec![
        Step::Thinking("First   I look\nat the files.".to_owned()),
        tool(
            "call_a1",
            "read_file",
            json!({"path": "notes.md", "lines": 3}),
            json!({"ok": true}),
        ),
        Step::Text("Read it.".to_owned()),
    ]));
    chat.session.transcript.push(reply_of(vec![
        tool(
            "call_b2",
            "bash",
            json!({"command": "ls"}),
            json!("# not a heading\n**not bold** ```"),
        ),
        Step::Text("Listed.".to_owned()),
    ]));
    chat
}

fn details_of(chat: &mut Chat, line: &str) -> String {
    let (output, level, _) = answered(chat, line);
    assert_eq!(level, CommandLevel::Info, "{line}: {output}");
    output
}

#[test]
fn details_shows_the_newest_hidden_part_by_default() {
    // D1, D2, D9.
    let mut chat = inspected();
    let output = details_of(&mut chat, "/details");
    assert_eq!(
        output,
        "Tool details: `bash` (success)\n````\n  ID         call_b2\n  Name       bash\n  \
         Status     success\n  Arguments  {\n               \"command\": \"ls\"\n             \
         }\n  Result     # not a heading\n             **not bold** ```\n````"
    );
    assert_eq!(details_of(&mut chat, "/details last"), output);
    // An artifact is newer news than any step; an error newer still.
    chat.session.artifacts.push(Artifact {
        path: "out/report.pdf".to_owned(),
        name: "report.pdf".to_owned(),
        mime_type: "application/pdf".to_owned(),
        size_bytes: Some(1536),
    });
    assert_eq!(
        details_of(&mut chat, "/details"),
        "Artifact details\n```\n  Name  report.pdf\n  Path  out/report.pdf\n  MIME  \
         application/pdf\n  Size  2 KB\n```"
    );
    chat.session.errors.push(ErrorNotice {
        code: "rate_limited".to_owned(),
        text: "Slow down.".to_owned(),
        details: json!({"retry": 3}).as_object().cloned().unwrap_or_default(),
    });
    assert_eq!(
        details_of(&mut chat, "/details recent"),
        "Error details\n```\n{\n  \"code\": \"rate_limited\",\n  \"content\": \"Slow down.\",\n  \
         \"details\": {\n    \"retry\": 3\n  }\n}\n```"
    );
}

#[test]
fn details_finds_a_tool_call_by_index_or_by_name() {
    // D2.
    let mut chat = inspected();
    let heading = |output: String| output.lines().next().unwrap_or_default().to_owned();
    for (line, expected) in [
        ("/details tool 1", "Tool details: `read_file` (success)"),
        ("/details tools -1", "Tool details: `bash` (success)"),
        (
            "/details tool_call -2",
            "Tool details: `read_file` (success)",
        ),
        (
            "/details tool CALL_A",
            "Tool details: `read_file` (success)",
        ),
        // By its id when it has one, as the Python client finds it.
        ("/details tool B2", "Tool details: `bash` (success)"),
    ] {
        assert_eq!(heading(details_of(&mut chat, line)), expected, "{line}");
    }
    for line in [
        "/details tool 0",
        "/details tool 3",
        "/details tool nothing",
    ] {
        assert_eq!(
            details_of(&mut chat, line),
            "No tool details found.",
            "{line}"
        );
    }
    let args = details_of(&mut chat, "/details tool 1");
    assert!(
        args.contains("  Arguments  {\n               \"lines\": 3,\n               \"path\""),
        "sorted keys, kept under their column: {args}"
    );
}

#[test]
fn a_tool_name_that_reads_like_markdown_is_shown_as_written() {
    // D2, D99: the heading is read as markdown, so the name sits in a code
    // span, whose text is taken as written up to the next backtick.
    let mut chat = session();
    for name in ["[read](https://x)", "**x**", "a`b"] {
        chat.session
            .transcript
            .push(reply_of(vec![tool("call_1", name, json!({}), json!("ok"))]));
    }
    let heading = |output: String| output.lines().next().unwrap_or_default().to_owned();
    assert_eq!(
        heading(details_of(&mut chat, "/details tool 1")),
        "Tool details: `[read](https://x)` (success)"
    );
    assert_eq!(
        heading(details_of(&mut chat, "/details tool 2")),
        "Tool details: `**x**` (success)"
    );
    assert_eq!(
        heading(details_of(&mut chat, "/details tool 3")),
        "Tool details: `ab` (success)",
        "a backtick would end the span early"
    );
}

#[test]
fn details_shows_thinking_errors_artifacts_and_unknown_events() {
    // D3, D4, D5, D6, D7.
    let mut chat = inspected();
    assert_eq!(
        details_of(&mut chat, "/details thinking"),
        "Thinking details\n```\nFirst   I look\nat the files.\n```"
    );
    assert_eq!(
        details_of(&mut chat, "/details thought \"first i look\""),
        details_of(&mut chat, "/details thinking 1"),
        "found by its first words, spacing folded"
    );
    assert_eq!(
        details_of(&mut chat, "/details errors"),
        "No errors details found."
    );
    assert_eq!(
        details_of(&mut chat, "/details artifact"),
        "No artifact details found."
    );
    chat.session.diagnostics.push(Diagnostic {
        source_type: "brand_new_event".to_owned(),
        message: "Unknown event type".to_owned(),
        payload: json!({"x": 1}).as_object().cloned().unwrap_or_default(),
    });
    assert_eq!(
        details_of(&mut chat, "/details diagnostic brand"),
        "Diagnostic details\n```\n{\n  \"message\": \"Unknown event type\",\n  \"payload\": \
         {\n    \"x\": 1\n  },\n  \"source_type\": \"brand_new_event\"\n}\n```"
    );
    let (usage, level, _) = answered(&mut chat, "/details everything");
    assert_eq!(level, CommandLevel::Error);
    assert_eq!(
        usage,
        "Usage: /details [tool|thinking|artifact|error|diagnostic] [id-or-index] [--full]"
    );
}

#[test]
fn details_are_bounded_unless_asked_for_in_full() {
    // D8.
    let mut chat = session();
    let long = "x".repeat(5000);
    chat.session
        .transcript
        .push(reply_of(vec![Step::Thinking(long.clone())]));
    let body = |output: &str| {
        let inner = output
            .strip_prefix("Thinking details\n```\n")
            .and_then(|rest| rest.strip_suffix("\n```"))
            .expect("a fenced body");
        inner.to_owned()
    };
    let bounded = body(&details_of(&mut chat, "/details thinking"));
    assert_eq!(
        bounded,
        format!("{}\n... truncated ...", "x".repeat(4000 - 24))
    );
    assert_eq!(
        body(&details_of(&mut chat, "/details thinking --full")),
        long
    );
    let small = body(&details_of(&mut chat, "/details --limit=10 thinking"));
    assert_eq!(
        small,
        format!("{}\n... truncated ...", "x".repeat(100 - 24))
    );
    let unreadable = body(&details_of(&mut chat, "/details thinking --limit=lots"));
    assert_eq!(unreadable, bounded);
    // As Python's `max(100, int(value))` reads it.
    let at_least = format!("{}\n... truncated ...", "x".repeat(100 - 24));
    for word in [
        "--limit=-5",
        "--limit=+10",
        "--limit=-99999999999999999999999",
    ] {
        let line = format!("/details thinking {word}");
        assert_eq!(body(&details_of(&mut chat, &line)), at_least, "{word}");
    }
    let one_thousand = format!("{}\n... truncated ...", "x".repeat(1000 - 24));
    assert_eq!(
        body(&details_of(&mut chat, "/details thinking --limit=1_000")),
        one_thousand
    );
    assert_eq!(
        body(&details_of(
            &mut chat,
            "/details thinking --limit=99999999999999999999999"
        )),
        long,
        "too large to read is no limit"
    );
    for word in [
        "--limit=1__000",
        "--limit=_1",
        "--limit=1_",
        "--limit=",
        "--limit=-",
    ] {
        let line = format!("/details thinking {word}");
        assert_eq!(body(&details_of(&mut chat, &line)), bounded, "{word}");
    }
}

// ----- /copy ----------------------------------------------------------------

/// A session with two replies: an older plain one and a newer one with two
/// code blocks, a thinking step and an error at its end.
fn copyable(route: Clipboard) -> Chat {
    let mut chat = session();
    chat.terminal.info.clipboard = route;
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("The older reply.".to_owned())]));
    chat.session.transcript.push(reply_of(vec![
        Step::Thinking("private reasoning".to_owned()),
        Step::Text("Run:\n```sh\nls -la\n```\nthen\n```\n  cat x  \n```\n".to_owned()),
        Step::Error("It broke.".to_owned()),
    ]));
    chat
}

/// The text a clipboard write carries, decoded.
fn carried(write: &str) -> String {
    let start = write.find("52;c;").expect("an OSC 52 write") + 5;
    let end = write[start..].find('\u{7}').expect("its end") + start;
    let encoded = &write[start..end];
    let alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut bits = 0_u32;
    let mut count = 0;
    let mut bytes = Vec::new();
    for character in encoded.chars().filter(|c| *c != '=') {
        let value = u32::try_from(alphabet.find(character).expect("base64")).expect("small");
        bits = bits << 6 | value;
        count += 6;
        if count >= 8 {
            count -= 8;
            bytes.push(u8::try_from(bits >> count & 0xFF).expect("a byte"));
        }
    }
    String::from_utf8(bytes).expect("UTF-8")
}

#[test]
fn copy_sends_the_newest_reply_through_the_terminal_and_says_how_much() {
    // C1.
    let mut chat = copyable(Clipboard::Accepts);
    let Some(Entry::Assistant(newest)) = chat.session.transcript.last() else {
        panic!("a reply");
    };
    let expected = newest.response_text();
    let (output, level, effects) = answered(&mut chat, "/copy");
    assert!(
        effects.contains(&Effect::Remember("/copy".to_owned())),
        "kept for Up"
    );
    assert!(expected.contains("It broke.") && !expected.contains("private reasoning"));
    assert_eq!(level, CommandLevel::Success);
    assert_eq!(
        output,
        format!(
            "Copied the reply to the clipboard ({} characters).",
            expected.chars().count()
        )
    );
    assert!(!output.contains("ls -la"), "never the text itself");
    let write = chat.take_clipboard().expect("a write for the next frame");
    assert_eq!(carried(&write), expected);
    assert_eq!(chat.take_clipboard(), None, "written once");
}

#[test]
fn copy_picks_a_reply_by_number_or_its_code_blocks() {
    // C2, C3.
    let mut chat = copyable(Clipboard::Accepts);
    answered(&mut chat, "/copy 2");
    assert_eq!(
        carried(&chat.take_clipboard().expect("a write")),
        "The older reply."
    );
    let (output, _, _) = answered(&mut chat, "/copy CODE");
    assert_eq!(
        output,
        "Copied the code blocks to the clipboard (13 characters)."
    );
    assert_eq!(
        carried(&chat.take_clipboard().expect("a write")),
        "ls -la\n\ncat x"
    );
    for (line, said) in [
        ("/copy 3", "There are only 2 replies to copy."),
        ("/copy 0", "There are only 2 replies to copy."),
        (
            "/copy 99999999999999999999999",
            "There are only 2 replies to copy.",
        ),
        ("/copy last", "Usage: /copy [N|code]"),
    ] {
        let (output, level, _) = answered(&mut chat, line);
        assert_eq!(
            (output.as_str(), level),
            (said, CommandLevel::Error),
            "{line}"
        );
        assert_eq!(chat.take_clipboard(), None, "{line}");
    }
}

#[test]
fn copy_takes_a_reply_a_notice_came_in_the_middle_of_whole_and_counts_it_once() {
    // D66: the reducer holds that reply in two parts, the notice between.
    let mut chat = copyable(Clipboard::Accepts);
    chat.session.start_turn("go", Vec::new(), at(1));
    let thread = chat.session.thread_id.clone();
    for payload in [
        json!({"type": "response", "content": "Before the retry, "}),
        json!({"type": "provider_retry", "model": "m", "attempt": 1, "max_retries": 3, "reason": "overloaded"}),
        json!({"type": "response", "content": "after it."}),
        json!({"type": "done", "status": "complete"}),
    ] {
        let parsed =
            nym_core::event::parse(&payload.to_string(), thread.as_deref()).expect("a payload");
        chat.session.apply(&parsed, at(2));
    }
    answered(&mut chat, "/copy");
    assert_eq!(
        carried(&chat.take_clipboard().expect("a write")),
        "Before the retry, after it."
    );
    answered(&mut chat, "/copy 2");
    assert!(carried(&chat.take_clipboard().expect("a write")).contains("ls -la"));
    let (output, _, _) = answered(&mut chat, "/copy 4");
    assert_eq!(output, "There are only 3 replies to copy.");
}

#[test]
fn copy_has_nothing_to_send_without_a_reply_or_its_text() {
    // C2, C3.
    let mut chat = session();
    let (output, level, _) = answered(&mut chat, "/copy");
    assert_eq!(
        (output.as_str(), level),
        ("There is no reply in this thread yet.", CommandLevel::Error)
    );
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("   ".to_owned())]));
    assert_eq!(answered(&mut chat, "/copy").0, "That reply has no text.");
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("no code here".to_owned())]));
    assert_eq!(
        answered(&mut chat, "/copy code").0,
        "There is no code block in the reply."
    );
    assert_eq!(chat.take_clipboard(), None);
}

#[test]
fn copy_follows_the_route_the_environment_named() {
    // C4, C5.
    let mut chat = copyable(Clipboard::Refused(
        "Apple Terminal does not take clipboard writes",
    ));
    let (output, level, _) = answered(&mut chat, "/copy");
    assert_eq!(level, CommandLevel::Error);
    assert!(
        output.starts_with("Nothing was copied: Apple Terminal does not take clipboard writes."),
        "{output}"
    );
    assert_eq!(chat.take_clipboard(), None);

    let mut chat = copyable(Clipboard::Tmux);
    let (output, level, _) = answered(&mut chat, "/copy 2");
    assert_eq!(level, CommandLevel::Success);
    assert!(
        output.contains("through tmux") && output.contains("set-clipboard on"),
        "{output}"
    );
    assert!(
        chat.take_clipboard()
            .expect("a write")
            .contains("\u{1b}Ptmux;")
    );

    let mut chat = copyable(Clipboard::Unknown);
    let (output, _, _) = answered(&mut chat, "/copy 2");
    assert!(
        output.contains("not known to take clipboard writes"),
        "{output}"
    );
    assert!(chat.take_clipboard().is_some());

    let mut chat = copyable(Clipboard::Accepts);
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("é".repeat(37_501))]));
    let (output, level, _) = answered(&mut chat, "/copy");
    assert_eq!(level, CommandLevel::Error);
    assert_eq!(
        output,
        "Nothing was copied: the reply is 75,002 bytes, and a terminal takes 75,000 bytes at most \
         this way."
    );
    assert_eq!(chat.take_clipboard(), None);
    let code = format!("```\n{}\n```", "x".repeat(75_001));
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text(code)]));
    let (output, _, _) = answered(&mut chat, "/copy code");
    assert!(
        output.starts_with("Nothing was copied: the code blocks are 75,001 bytes, and "),
        "{output}"
    );
}

#[test]
fn copy_sends_exactly_the_limit_and_refuses_one_byte_more() {
    // C4: 75,000 bytes encode to exactly 100,000 bytes of base64.
    let mut chat = copyable(Clipboard::Accepts);
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("x".repeat(75_000))]));
    let (output, level, _) = answered(&mut chat, "/copy");
    assert_eq!(
        (output.as_str(), level),
        (
            "Copied the reply to the clipboard (75,000 characters).",
            CommandLevel::Success
        )
    );
    let write = chat.take_clipboard().expect("a write");
    let start = write.find("52;c;").expect("an OSC 52 write") + 5;
    let end = write[start..].find('\u{7}').expect("its end") + start;
    assert_eq!(end - start, 100_000, "the base64 form is at most 100,000");

    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("x".repeat(75_001))]));
    let (output, level, _) = answered(&mut chat, "/copy");
    assert_eq!(level, CommandLevel::Error);
    assert!(
        output.starts_with("Nothing was copied: the reply is 75,001 bytes"),
        "{output}"
    );
    assert_eq!(chat.take_clipboard(), None);
}

#[test]
fn a_refused_copy_names_the_setting_that_sends_it_anyway() {
    // C5, D27.
    let mut chat = copyable(Clipboard::Refused("GNU screen drops clipboard writes"));
    let (output, _, _) = answered(&mut chat, "/copy");
    assert!(
        output.ends_with("NYM_CLIPBOARD=osc52 sends it anyway."),
        "{output}"
    );
}

// ----- /copy through a clipboard program (D27) ------------------------------

/// A session on this machine whose environment names a display, so
/// `xclip` and `xsel` can reach the clipboard.
fn with_programs(route: Clipboard) -> Chat {
    let mut chat = copyable(route);
    chat.terminal.native = Native::detect(Platform::Unix, |name| {
        (name == "DISPLAY").then(|| ":0".to_owned())
    });
    chat
}

/// The copies handed to a clipboard program: the text and the programs.
fn programs_asked(effects: &[Effect]) -> Vec<(String, Vec<&'static str>)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Copy { text, tools } => Some((
                text.clone(),
                tools.iter().map(|tool| tool.program).collect(),
            )),
            _ => None,
        })
        .collect()
}

fn newest_reply(chat: &Chat) -> String {
    let Some(Entry::Assistant(newest)) = chat.session.transcript.last() else {
        panic!("a reply");
    };
    newest.response_text()
}

fn last_answer(chat: &Chat) -> (String, CommandLevel) {
    let exchange = *exchanges(chat).last().expect("an exchange");
    (exchange.output.clone(), exchange.level)
}

#[test]
fn copy_goes_to_a_clipboard_program_where_the_terminal_is_not_known_to_take_it() {
    for route in [
        Clipboard::Unknown,
        Clipboard::Refused("Apple Terminal does not take clipboard writes"),
    ] {
        let mut chat = with_programs(route);
        let expected = newest_reply(&chat);
        let effects = run(&mut chat, "/copy", at(1));
        assert_eq!(
            programs_asked(&effects),
            [(expected.clone(), vec!["xclip", "xsel"])],
            "{route:?}"
        );
        assert_eq!(chat.take_clipboard(), None, "nothing through the terminal");
        chat.copy_done(Copied::Done("xsel"));
        assert_eq!(
            last_answer(&chat),
            (
                format!(
                    "Copied the reply to the clipboard with xsel ({} characters).",
                    expected.chars().count()
                ),
                CommandLevel::Success
            )
        );
        assert_eq!(chat.take_clipboard(), None);
    }
}

#[test]
fn a_terminal_that_takes_clipboard_writes_and_a_session_over_ssh_keep_the_terminal_route() {
    for route in [Clipboard::Accepts, Clipboard::Tmux] {
        let mut chat = with_programs(route);
        let (_, level, effects) = answered(&mut chat, "/copy");
        assert!(programs_asked(&effects).is_empty(), "{route:?}");
        assert_eq!(level, CommandLevel::Success);
        assert!(chat.take_clipboard().is_some(), "{route:?}");
    }
    // Over SSH a program would fill the remote machine's clipboard.
    let mut chat = with_programs(Clipboard::Unknown);
    chat.terminal.info.remote = true;
    let (output, _, effects) = answered(&mut chat, "/copy");
    assert!(programs_asked(&effects).is_empty());
    assert!(
        output.starts_with("Sent the reply to the terminal's clipboard"),
        "{output}"
    );
    assert!(chat.take_clipboard().is_some(), "OSC 52, the route home");
    let mut chat = with_programs(Clipboard::Refused(
        "Apple Terminal does not take clipboard writes",
    ));
    chat.terminal.info.remote = true;
    chat.terminal.native.order = Order::Program;
    let (output, level, effects) = answered(&mut chat, "/copy");
    assert!(
        programs_asked(&effects).is_empty(),
        "not even when asked for"
    );
    assert_eq!(level, CommandLevel::Error);
    assert!(
        output.starts_with("Nothing was copied: Apple Terminal does not take clipboard writes."),
        "{output}"
    );
    // No display named: nothing can reach a clipboard, the terminal it is.
    let mut chat = copyable(Clipboard::Unknown);
    chat.terminal.native = Native::detect(Platform::Unix, |_| None);
    let (_, _, effects) = answered(&mut chat, "/copy");
    assert!(programs_asked(&effects).is_empty());
    assert!(chat.take_clipboard().is_some());
}

#[test]
fn nym_clipboard_native_tries_the_program_before_a_terminal_that_takes_writes() {
    let mut chat = with_programs(Clipboard::Accepts);
    chat.terminal.native.order = Order::Program;
    let effects = run(&mut chat, "/copy 2", at(1));
    assert_eq!(
        programs_asked(&effects),
        [("The older reply.".to_owned(), vec!["xclip", "xsel"])]
    );
    // It fails: the terminal, which takes them, gets the text after all.
    chat.copy_done(Copied::Failed {
        program: "xclip",
        reason: "it ended with status 1".to_owned(),
    });
    let (output, level) = last_answer(&chat);
    assert_eq!(level, CommandLevel::Warning);
    assert_eq!(
        output,
        "xclip could not copy: it ended with status 1. Copied the reply to the clipboard (16 \
         characters)."
    );
    assert_eq!(
        carried(&chat.take_clipboard().expect("a write")),
        "The older reply."
    );
}

#[test]
fn nym_clipboard_terminal_and_gnu_screen_never_start_a_program() {
    for vars in [
        [("DISPLAY", ":0"), ("NYM_CLIPBOARD", "terminal")],
        // A screen session may have been attached from another machine.
        [("DISPLAY", ":0"), ("STY", "1234.pts-0.host")],
    ] {
        let mut chat = copyable(Clipboard::Unknown);
        chat.terminal.native = Native::detect(Platform::Unix, |name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_owned())
        });
        assert_eq!(programs(&chat), ["xclip", "xsel"], "{vars:?}");
        let (output, _, effects) = answered(&mut chat, "/copy");
        assert!(programs_asked(&effects).is_empty(), "{vars:?}");
        assert!(
            output.starts_with("Sent the reply to the terminal's clipboard"),
            "{output}"
        );
        assert!(chat.take_clipboard().is_some());
    }
}

#[test]
fn with_the_tests_setting_no_platform_runs_its_program_first() {
    // What the pseudo-terminal tests give the binary: TERM pinned, no
    // display, no SSH variables, and NYM_CLIPBOARD=terminal, without which
    // macOS would run the real pbcopy.
    for platform in [Platform::Unix, Platform::Mac, Platform::Windows] {
        let terminal = |setting: &str| {
            let env = |name: &str| match name {
                "TERM" => Some("xterm-256color".to_owned()),
                "NYM_CLIPBOARD" => Some(setting.to_owned()),
                _ => None,
            };
            Terminal {
                info: TerminalInfo::detect_on(platform, env),
                native: Native::detect(platform, env),
                ..Terminal::default()
            }
        };
        assert!(!terminal("terminal").native_first(), "{platform:?}");
        assert_eq!(
            terminal("").native_first(),
            platform != Platform::Unix,
            "{platform:?}: a program that needs no display goes first"
        );
    }
}

/// The programs the session's terminal could copy with.
fn programs(chat: &Chat) -> Vec<&'static str> {
    chat.terminal
        .native
        .tools
        .iter()
        .map(|tool| tool.program)
        .collect()
}

#[test]
fn when_no_program_copies_the_terminal_route_is_taken_and_said() {
    let mut chat = with_programs(Clipboard::Unknown);
    let expected = newest_reply(&chat);
    run(&mut chat, "/copy", at(1));
    chat.copy_done(Copied::NoTool);
    let (output, level) = last_answer(&chat);
    assert_eq!(level, CommandLevel::Warning);
    assert!(
        output.starts_with(
            "No clipboard program was found (looked for xclip or xsel). Sent the reply to the \
             terminal's clipboard"
        ),
        "{output}"
    );
    assert_eq!(carried(&chat.take_clipboard().expect("a write")), expected);

    let mut chat = with_programs(Clipboard::Refused(
        "Apple Terminal does not take clipboard writes",
    ));
    run(&mut chat, "/copy", at(1));
    chat.copy_done(Copied::Failed {
        program: "xclip",
        reason: "it did not finish in time".to_owned(),
    });
    let (output, level) = last_answer(&chat);
    assert_eq!(level, CommandLevel::Error);
    assert!(
        output.starts_with(
            "xclip could not copy: it did not finish in time. Nothing was copied: Apple Terminal does not take clipboard writes."
        ),
        "{output}"
    );
    assert_eq!(chat.take_clipboard(), None);
}

#[test]
fn a_program_takes_more_than_a_terminal_write_carries() {
    let mut chat = with_programs(Clipboard::Unknown);
    chat.session
        .transcript
        .push(reply_of(vec![Step::Text("x".repeat(COPY_LIMIT + 1))]));
    let effects = run(&mut chat, "/copy", at(1));
    assert_eq!(programs_asked(&effects)[0].0.len(), COPY_LIMIT + 1);
    chat.copy_done(Copied::Done("xclip"));
    assert_eq!(last_answer(&chat).1, CommandLevel::Success);
    // Without the program the terminal's limit holds.
    run(&mut chat, "/copy", at(2));
    chat.copy_done(Copied::NoTool);
    let (output, level) = last_answer(&chat);
    assert_eq!(level, CommandLevel::Error);
    assert!(
        output.contains("Nothing was copied: the reply is 75,001 bytes"),
        "{output}"
    );
    assert_eq!(chat.take_clipboard(), None);
}

#[test]
fn a_second_copy_waits_for_the_program_of_the_first() {
    let mut chat = with_programs(Clipboard::Unknown);
    run(&mut chat, "/copy", at(1));
    let effects = run(&mut chat, "/copy 2", at(2));
    assert!(programs_asked(&effects).is_empty());
    assert_eq!(
        chat.notice.as_ref().map(|timed| timed.notice.text.as_str()),
        Some("/copy has to wait: /copy is running.")
    );
    // An answer with no copy out is let go.
    chat.copy_done(Copied::Done("xclip"));
    let answers = exchanges(&chat).len();
    chat.copy_done(Copied::Done("xclip"));
    assert_eq!(exchanges(&chat).len(), answers);
}

// ----- /transcript ----------------------------------------------------------

#[test]
fn the_transcript_goes_to_the_pager_unless_there_is_nothing_to_page() {
    // X1, X2, X3, X6.
    let mut chat = session();
    let (output, level, _) = answered(&mut chat, "/transcript");
    assert_eq!(
        (output.as_str(), level),
        ("The transcript is empty.", CommandLevel::Info)
    );
    let (output, level, _) = answered(&mut chat, "/transcript now");
    assert_eq!(
        (output.as_str(), level),
        ("Usage: /transcript", CommandLevel::Error)
    );

    let mut chat = inspected();
    let effects = run(&mut chat, "/transcript", at(1));
    assert_eq!(acts(effects), [Effect::OpenPager]);
    assert_eq!(chat.composer.text(), "");
    let shown = exchanges(&chat).len();
    chat.paged(Ok(()), at(2));
    assert_eq!(
        exchanges(&chat).len(),
        shown,
        "back from the pager: nothing to say"
    );
    chat.paged(Err("No pager to show the transcript in.".to_owned()), at(3));
    let said = (*exchanges(&chat).last().expect("an answer")).clone();
    assert_eq!(said.level, CommandLevel::Error);
    assert_eq!(said.output, "No pager to show the transcript in.");
}
