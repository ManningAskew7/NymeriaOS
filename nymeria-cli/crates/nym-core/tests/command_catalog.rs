//! The command catalog read from `GET /commands` (milestone 3 lane C1,
//! item 2): the recorded catalogs in `conformance/cli/commands/`, lookups as
//! the Python registry keys them, and odd or hostile entries.

use std::path::PathBuf;
use std::time::{Duration, Instant};

use nym_core::command::{
    Catalog, Enter, ExecutionKind, OnEnter, SlashPanel, Tier, may_carry_secret, route,
};
use proptest::prelude::*;
use proptest::test_runner::Config;
use serde_json::{Value, json};

fn corpus(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/commands")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn catalog(name: &str) -> Catalog {
    match corpus(&format!("catalog-{name}.json")) {
        Value::Array(entries) => Catalog::new(&entries),
        other => panic!("catalog-{name}.json is not a list: {other}"),
    }
}

/// The spelling of the command `line` names, if any.
fn names(catalog: &Catalog, line: &str) -> Option<String> {
    catalog.lookup(line).map(|command| command.spelling())
}

#[test]
fn the_recorded_catalogs_are_read_whole() {
    assert_eq!(catalog("admin").commands().len(), 174);
    assert_eq!(catalog("user").commands().len(), 149);
    assert!(!catalog("user").is_empty());
    assert!(Catalog::default().is_empty());
    assert!(Catalog::new(&[]).is_empty());
}

#[test]
fn a_line_names_a_command_as_the_python_registry_keys_it() {
    let admin = catalog("admin");
    for (line, expected) in [
        ("/thread show", "/thread show"),
        ("/THREAD Show extra words", "/thread show"),
        ("/thread", "/thread"),
        ("/thread nosuchverb", "/thread"),
        // A deeper alias is not keyed, as in Python: its words are arguments,
        // and the server reads the alias.
        ("/thread info", "/thread"),
        ("/thread fork", "/thread"),
        ("/provider passback", "/provider"),
        // A single-word alias of a root, then the family's words.
        ("/t show", "/thread show"),
        ("/threads rename x", "/thread rename"),
        ("/config set K v", "/settings set"),
        // A root-shaped alias of a deeper command; the rest is arguments.
        ("/title new title", "/thread rename"),
        ("/new", "/thread create"),
        // Hyphen and underscore are one spelling.
        ("/background set-url x", "/background set-url"),
        ("/background set_url x", "/background set-url"),
        (
            "/provider reasoning-passback",
            "/provider reasoning-passback",
        ),
        (
            "/provider REASONING_PASSBACK",
            "/provider reasoning-passback",
        ),
        // The user's own alias.
        ("/nymcorpusshow", "/thread show"),
        ("/NymCorpusShow anything", "/thread show"),
        // A chat-stream command and its alias.
        ("/compact", "/compact"),
        ("/btw hi", "/quick"),
    ] {
        assert_eq!(names(&admin, line).as_deref(), Some(expected), "{line:?}");
    }
}

#[test]
fn some_lines_name_no_catalog_command() {
    let admin = catalog("admin");
    for line in [
        // A flat alias of the command's own family is not keyed, as in Python.
        "/thread_show",
        "/auth_set K v",
        // The same under an alias of the family (`/config` is `/settings`).
        "/config_set K v",
        // The client's own commands, the server's /help included.
        "/help",
        "/h think",
        "/theme",
        // A group with no command of its own.
        "/restart",
        "/nosuchcommand",
        "thread show",
        "",
        "/",
    ] {
        assert_eq!(names(&admin, line), None, "{line:?}");
    }
}

#[test]
fn chat_stream_commands_are_marked_from_the_catalog() {
    let admin = catalog("admin");
    let mut chat_stream: Vec<String> = admin
        .commands()
        .iter()
        .filter(|command| command.execution_kind == ExecutionKind::ChatStream)
        .map(nym_core::command::Command::spelling)
        .collect();
    chat_stream.sort();
    assert_eq!(
        chat_stream,
        [
            "/compact",
            "/continue",
            "/done",
            "/kit",
            "/orchestrate",
            "/orchestrate clear",
            "/orchestrate status",
            "/quick",
            "/skill",
        ]
    );
}

#[test]
fn a_member_takes_a_secret_when_a_parameter_is_no_echo() {
    let admin = catalog("admin");
    let mut secret: Vec<String> = admin
        .commands()
        .iter()
        .filter(|command| command.takes_secret)
        .map(nym_core::command::Command::spelling)
        .collect();
    secret.sort();
    assert_eq!(
        secret,
        [
            "/auth set",
            "/auth test",
            "/env set",
            "/provider set",
            "/settings set",
            "/triggers create",
            "/triggers edit"
        ]
    );
}

#[test]
fn a_non_admin_catalog_holds_only_what_it_may_run() {
    let admin = catalog("admin");
    let user = catalog("user");
    assert_eq!(names(&user, "/env show"), None);
    // The family is there, its admin member is not: `set` is an argument.
    assert_eq!(
        names(&user, "/settings set K v").as_deref(),
        Some("/settings")
    );
    assert_eq!(
        names(&admin, "/settings set K v").as_deref(),
        Some("/settings set")
    );
    assert_eq!(names(&admin, "/env show").as_deref(), Some("/env show"));
    assert_eq!(
        names(&user, "/thread show").as_deref(),
        Some("/thread show")
    );
    for command in user.commands() {
        assert!(
            admin
                .commands()
                .iter()
                .any(|other| other.path == command.path),
            "{} is not in the admin catalog",
            command.spelling()
        );
    }
    // The recording's user alias belongs to the admin account alone.
    assert_eq!(names(&user, "/nymcorpusshow"), None);
}

#[test]
fn the_fields_of_an_entry_are_kept() {
    let admin = catalog("admin");
    let rename = admin.lookup("/thread rename").unwrap();
    assert_eq!(rename.path, ["thread", "rename"]);
    assert_eq!(rename.category, "Thread");
    assert_eq!(rename.on_enter, Some(OnEnter::Args));
    assert!(
        rename.aliases.contains(&"title".to_owned()),
        "{:?}",
        rename.aliases
    );
    assert!(!rename.description.is_empty() && rename.usage.starts_with("/thread rename"));
    let set_url = admin.lookup("/background set-url").unwrap();
    assert_eq!(set_url.path, ["background", "set_url"]);
    assert_eq!(
        admin.lookup("/clear").unwrap().on_enter,
        Some(OnEnter::Confirm)
    );
    let show = admin.lookup("/thread show").unwrap();
    assert_eq!(show.user_aliases, ["nymcorpusshow"]);
}

#[test]
fn odd_entries_are_skipped_and_odd_fields_read_as_empty() {
    let entries = vec![
        json!(5),
        json!("thread"),
        json!(null),
        json!([]),
        json!({}),
        json!({"path": []}),
        json!({"path": ["a b"]}),
        json!({"path": ["   "]}),
        json!({"name": "agent only", "execution_kind": "agent_only"}),
        json!({"name": "odd kind", "execution_kind": 7}),
        json!({
            "path": ["Good-Name"],
            "description": 5,
            "usage": null,
            "aliases": "not a list",
            "tier": "ultra",
            "on_enter": "teleport",
            "params": [{"no_echo": "yes"}, 3],
            "user_aliases": [1, "/Mine", "two words"],
            "listed_aliases": [{"name": 4}, "x", {"name": "/good", "usage": [1]}]
        }),
        json!({"name": "From Name", "tier": "power", "on_enter": "menu"}),
    ];
    let catalog = Catalog::new(&entries);
    let spellings: Vec<String> = catalog
        .commands()
        .iter()
        .map(nym_core::command::Command::spelling)
        .collect();
    assert_eq!(spellings, ["/good-name", "/from name"]);
    let good = &catalog.commands()[0];
    assert_eq!(
        (
            good.description.as_str(),
            good.usage.as_str(),
            good.tier,
            good.on_enter
        ),
        ("", "", Tier::Standard, None)
    );
    assert!(good.aliases.is_empty());
    assert!(good.takes_secret, "a truthy no_echo counts");
    assert_eq!(good.user_aliases, ["mine"]);
    assert_eq!(good.listed_aliases.len(), 1);
    let from_name = &catalog.commands()[1];
    assert_eq!(
        (from_name.tier, from_name.on_enter),
        (Tier::Power, Some(OnEnter::Menu))
    );
    for line in ["/good-name", "/GOOD_NAME x", "/mine"] {
        assert_eq!(
            names(&catalog, line).as_deref(),
            Some("/good-name"),
            "{line:?}"
        );
    }
    assert_eq!(names(&catalog, "/from name").as_deref(), Some("/from name"));
}

#[test]
fn server_text_is_cleaned_on_the_way_in() {
    let hostile = "one\ntwo\tthree \u{1b}[31mred\u{1b}[0m \u{1b}]8;;http://x\u{7}link\u{1b}]8;;\u{7} \u{202e}rev\u{7f}";
    let entries = vec![json!({
        "path": ["evil"],
        "description": hostile,
        "usage": format!("/evil <arg>{hostile}"),
        "category": hostile,
        "aliases": ["ev\u{1b}[2Jil"],
        "listed_aliases": [{"name": "evil", "usage": hostile, "description": hostile}],
    })];
    let catalog = Catalog::new(&entries);
    let evil = &catalog.commands()[0];
    for text in [
        &evil.description,
        &evil.usage,
        &evil.category,
        &evil.aliases[0],
    ] {
        assert!(
            !text.chars().any(|c| c.is_control() || c == '\u{202e}'),
            "{text:?}"
        );
    }
    assert_eq!(evil.description, "one two three red link rev");
    assert_eq!(evil.aliases, ["evil"]);
    let mut panel = SlashPanel::default();
    let view = panel.view("/ev", &catalog).unwrap();
    for row in &view.rows {
        for text in [&row.text, &row.hint, &row.description] {
            assert!(!text.chars().any(char::is_control), "{text:?}");
        }
    }
}

/// Any JSON value, a few levels deep, strings drawn to hit the reader's
/// edges (slashes, spaces, case, escapes).
fn any_value() -> impl Strategy<Value = Value> {
    let leaf = prop_oneof![
        Just(Value::Null),
        any::<bool>().prop_map(Value::Bool),
        any::<i64>().prop_map(Value::from),
        "[/a-zA-Z_ \\-\u{1b}\u{202e}\u{e9}]{0,12}".prop_map(Value::String),
    ];
    leaf.prop_recursive(3, 24, 4, |inner| {
        prop_oneof![
            proptest::collection::vec(inner.clone(), 0..4).prop_map(Value::Array),
            proptest::collection::vec((field(), inner), 0..6)
                .prop_map(|fields| Value::Object(fields.into_iter().collect())),
        ]
    })
}

fn field() -> impl Strategy<Value = String> {
    prop_oneof![
        Just("path"),
        Just("name"),
        Just("aliases"),
        Just("user_aliases"),
        Just("listed_aliases"),
        Just("params"),
        Just("no_echo"),
        Just("execution_kind"),
        Just("on_enter"),
        Just("tier"),
        Just("usage"),
        Just("description"),
    ]
    .prop_map(str::to_owned)
}

fn any_entry() -> impl Strategy<Value = Value> {
    let path = proptest::collection::vec("[a-zA-Z_\\-]{1,6}", 1..4);
    let aliases = proptest::collection::vec("/?[a-zA-Z_\\- ]{0,10}", 0..4);
    (
        path,
        aliases,
        proptest::collection::vec((field(), any_value()), 0..4),
    )
        .prop_map(|(path, aliases, extra)| {
            let mut entry = json!({"path": path, "aliases": aliases, "user_aliases": ["/mine"]});
            for (key, value) in extra {
                entry[key] = value;
            }
            entry
        })
}

proptest! {
    #![proptest_config(Config { failure_persistence: None, ..Config::default() })]

    #[test]
    fn no_catalog_breaks_the_reader(
        entries in proptest::collection::vec(prop_oneof![any_entry(), any_value()], 0..12),
        draft in "/[a-zA-Z_\\- ]{0,12}",
    ) {
        let catalog = Catalog::new(&entries);
        for command in catalog.commands() {
            prop_assert!(!command.path.is_empty());
            prop_assert!(command.path.iter().all(|part| !part.is_empty()
                && !part.contains(char::is_whitespace)));
        }
        let _ = catalog.lookup(&draft);
        let _ = route(&draft, &catalog);
        let _ = may_carry_secret(&draft, &catalog);
        let mut panel = SlashPanel::default();
        if let Some(view) = panel.view(&draft, &catalog) {
            for row in &view.rows {
                prop_assert!(row.text.starts_with('/'), "{:?}", row.text);
            }
            prop_assert!(view.rows.is_empty() || view.selected < view.rows.len());
        }
        let _ = panel.tab(&draft, &catalog);
        if let Some(Enter::Send(line) | Enter::Fill(line)) = panel.enter(&draft, &catalog) {
            prop_assert!(line.starts_with('/'));
        }
    }
}

#[test]
fn building_a_catalog_grows_in_step_with_its_size() {
    // Timed, so compared rather than bounded: twelve times the entries
    // take about twelve times as long to build, far from the square of it.
    let entries = |count: usize| -> Vec<Value> {
        (0..count)
            .map(|index| {
                json!({"path": [format!("fam{}", index / 10), format!("sub{index}")],
                    "description": "d", "usage": format!("/fam{} sub{index} <x>", index / 10),
                    "aliases": [format!("/al{index}")]})
            })
            .collect()
    };
    let fastest = |entries: &[Value]| -> Duration {
        (0..3)
            .map(|_| {
                let start = Instant::now();
                let catalog = Catalog::new(entries);
                assert_eq!(catalog.commands().len(), entries.len());
                start.elapsed()
            })
            .min()
            .unwrap_or_default()
    };
    let small = fastest(&entries(500));
    let large = fastest(&entries(6_000));
    assert!(
        large < small * 40,
        "500 entries {small:?}, 6000 entries {large:?}"
    );
}
