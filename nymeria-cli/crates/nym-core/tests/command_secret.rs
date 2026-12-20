//! The history rule (milestone 3 EB 25): which submitted lines may carry a
//! secret, against the shared vectors in `conformance/cli/commands/`.

use std::path::PathBuf;
use std::sync::LazyLock;

use nym_core::command::{Catalog, may_carry_secret};
use proptest::prelude::*;
use proptest::test_runner::Config;
use serde_json::Value;

fn corpus(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/commands")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn catalog(name: &str) -> Catalog {
    match name {
        "none" => Catalog::default(),
        _ => match corpus(&format!("catalog-{name}.json")) {
            Value::Array(entries) => Catalog::new(&entries),
            other => panic!("catalog-{name}.json is not a list: {other}"),
        },
    }
}

static ADMIN: LazyLock<Catalog> = LazyLock::new(|| catalog("admin"));

fn vectors() -> Vec<Value> {
    match corpus("secrets.json").get("vectors") {
        Some(Value::Array(vectors)) => vectors.clone(),
        _ => panic!("secrets.json has no vectors"),
    }
}

#[test]
fn every_secret_vector_gets_its_answer() {
    let catalogs = [
        ("admin", catalog("admin")),
        ("user", catalog("user")),
        ("none", catalog("none")),
    ];
    let vectors = vectors();
    assert!(vectors.len() >= 50, "the corpus lost vectors");
    let mut wrong = Vec::new();
    for vector in &vectors {
        let line = vector["line"].as_str().unwrap();
        let held = vector["catalog"].as_str().unwrap();
        let (_, catalog) = catalogs.iter().find(|(name, _)| *name == held).unwrap();
        let expected = vector["secret"].as_bool().unwrap();
        if may_carry_secret(line, catalog) != expected {
            wrong.push(format!("{line:?} with {held}: expected {expected}"));
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

#[test]
fn both_answers_appear_under_every_catalog() {
    for held in ["admin", "user", "none"] {
        let answers: Vec<bool> = vectors()
            .iter()
            .filter(|vector| vector["catalog"] == held)
            .map(|vector| vector["secret"].as_bool().unwrap())
            .collect();
        assert!(
            answers.contains(&true) && answers.contains(&false),
            "{held}"
        );
    }
}

#[test]
fn a_vector_that_names_a_deviation_differs_from_python() {
    for vector in vectors() {
        if let Some(python) = vector.get("python") {
            assert_ne!(python, &vector["secret"], "{vector}");
            assert!(
                vector["deviation"]
                    .as_str()
                    .is_some_and(|id| id.starts_with('D'))
            );
        }
    }
}

#[test]
fn a_catalog_member_that_takes_a_secret_makes_its_family_count() {
    // A family outside the fallback roots, known only from `no_echo`.
    let entries: Vec<Value> = serde_json::from_str(
        r#"[{"path": ["vault"], "name": "vault"},
            {"path": ["vault", "put"], "name": "vault put",
             "params": [{"name": "value", "no_echo": true}]},
            {"path": ["vault", "list"], "name": "vault list"},
            {"path": ["notes"], "name": "notes"},
            {"path": ["notes", "add"], "name": "notes add"}]"#,
    )
    .unwrap();
    let catalog = Catalog::new(&entries);
    assert!(may_carry_secret("/vault put K value", &catalog));
    assert!(may_carry_secret("/vault list everything", &catalog));
    assert!(!may_carry_secret("/vault list", &catalog));
    assert!(!may_carry_secret("/notes add some text", &catalog));
    // The fallback roots hold even when the catalog shows no such member.
    assert!(may_carry_secret("/auth set K value", &catalog));
}

proptest! {
    #![proptest_config(Config { failure_persistence: None, ..Config::default() })]

    #[test]
    fn no_text_panics_the_rule(text in "\\PC{0,80}|[/!@&#;`*> a-z\u{ad}\u{200b}\u{ff0f}\n]{0,40}") {
        let _ = may_carry_secret(&text, &ADMIN);
        let _ = may_carry_secret(&text, &Catalog::default());
    }

    #[test]
    fn a_secret_line_stays_secret_after_lines_of_prose(
        prose in proptest::collection::vec("[A-Za-z ,.?']{0,30}", 0..4),
    ) {
        let mut text = prose.join("\n");
        if !text.is_empty() {
            text.push('\n');
        }
        text.push_str("/auth set KEY TYPED-SECRET-VALUE");
        prop_assert!(may_carry_secret(&text, &ADMIN), "{text:?}");
    }

    #[test]
    fn prose_with_no_command_start_is_never_secret(text in "[A-Za-z0-9 ,.?'\n]{0,60}") {
        prop_assert!(!may_carry_secret(&text, &Catalog::default()));
    }
}
