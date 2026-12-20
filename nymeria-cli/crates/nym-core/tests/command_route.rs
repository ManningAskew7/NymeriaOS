//! Routing a submitted line (PLAN 4.12, milestone 3 EB 2, 3 and 5) against
//! the recorded catalogs in `conformance/cli/commands/`.

use std::path::PathBuf;

use nym_core::command::{Catalog, OWNED, Owned, Route, route};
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

fn class(route: Route<'_>) -> &'static str {
    match route {
        Route::Message => "message",
        Route::Stop => "stop",
        Route::Owned { .. } => "owned",
        Route::ChatStream => "chat_stream",
        Route::Forward => "forward",
    }
}

#[test]
fn every_recorded_exchange_routes_as_its_fixture_says() {
    let catalogs = [
        ("admin", catalog("admin")),
        ("user", catalog("user")),
        ("none", catalog("none")),
    ];
    let Value::Array(exchanges) = corpus("exchanges.json") else {
        panic!("exchanges.json is not a list");
    };
    assert!(exchanges.len() >= 20, "the corpus lost exchanges");
    let mut wrong = Vec::new();
    for exchange in &exchanges {
        let typed = exchange["typed"].as_str().unwrap();
        let held = exchange["catalog"].as_str().unwrap();
        let (_, catalog) = catalogs.iter().find(|(name, _)| *name == held).unwrap();
        let got = class(route(typed, catalog));
        if got != exchange["route"] {
            wrong.push(format!(
                "{typed:?} with {held}: {got}, fixture {}",
                exchange["route"]
            ));
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

#[test]
fn stop_is_local_in_any_spelling_of_its_first_word() {
    for catalog in [catalog("admin"), Catalog::default()] {
        for line in [
            "/stop",
            "/STOP",
            "/Stop now please",
            "  /stop  ",
            "/stop\tnow",
        ] {
            assert_eq!(route(line, &catalog), Route::Stop, "{line:?}");
        }
        assert_eq!(route("/stopwatch", &catalog), Route::Forward);
        assert_eq!(route("stop", &catalog), Route::Message);
    }
}

#[test]
fn every_spelling_the_catalog_gives_stop_is_local() {
    let entries: Vec<Value> = serde_json::from_str(
        r#"[{"path": ["stop"], "aliases": ["/halt"], "user_aliases": ["/whoa"]},
            {"path": ["thread", "show"], "user_aliases": ["/ts"]}]"#,
    )
    .unwrap();
    let catalog = Catalog::new(&entries);
    for line in ["/halt", "/whoa now", "/WHOA"] {
        assert_eq!(route(line, &catalog), Route::Stop, "{line:?}");
    }
    assert_eq!(route("/ts", &catalog), Route::Forward);
    assert_eq!(route("/halt", &Catalog::default()), Route::Forward);
}

#[test]
fn a_chat_stream_command_is_a_chat_message_only_when_the_catalog_says_so() {
    let admin = catalog("admin");
    for line in [
        "/compact",
        "/COMPACT",
        "/skill some-skill do the thing",
        "/orchestrate clear",
        "/btw what was that?",
        "/quick hello",
    ] {
        assert_eq!(route(line, &admin), Route::ChatStream, "{line:?}");
        assert_eq!(route(line, &Catalog::default()), Route::Forward, "{line:?}");
    }
    // A flat alias is not keyed (Python's registry skips it too): the server
    // answers it, and the session sends it on as chat (D79).
    assert_eq!(route("/orchestrate_clear", &admin), Route::Forward);
}

#[test]
fn server_commands_and_unknown_words_are_forwarded() {
    let admin = catalog("admin");
    for line in [
        "/thread show",
        "/thread rename \"two  spaces\"",
        "/title new",
        "/t show",
        "/nymcorpusshow",
        "/nosuchcommand foo",
        "/doctor auth",
        "/account show",
        "/model set some-model",
        "/",
        "//",
        "/etc/hosts",
    ] {
        assert_eq!(route(line, &admin), Route::Forward, "{line:?}");
    }
}

#[test]
fn a_line_without_a_leading_slash_is_a_message() {
    let admin = catalog("admin");
    for line in [
        "",
        "   ",
        "hello",
        "exit",
        " hi /stop",
        "summarise /auth for me",
        "\\/stop",
    ] {
        assert_eq!(route(line, &admin), Route::Message, "{line:?}");
    }
}

#[test]
fn owned_commands_win_over_the_catalog_and_carry_the_rest_of_the_line() {
    let admin = catalog("admin");
    let owned = |line| match route(line, &admin) {
        Route::Owned { command, args } => Some((command, args)),
        _ => None,
    };
    // The server lists help too; the client's own wins (D04).
    assert_eq!(owned("/help"), Some((Owned::Help, "")));
    assert_eq!(owned("/h think"), Some((Owned::Help, "think")));
    assert_eq!(
        owned("/HELP all   Thread "),
        Some((Owned::Help, "all   Thread"))
    );
    assert_eq!(
        owned("/theme set accent #ffffff"),
        Some((Owned::Theme, "set accent #ffffff"))
    );
    assert_eq!(owned("/q"), Some((Owned::Exit, "")));
    assert_eq!(
        owned("/connect http://h:8000"),
        Some((Owned::Login, "http://h:8000"))
    );
    // A family subcommand under any spelling of its family the catalog knows.
    assert_eq!(
        owned("/account switch bob"),
        Some((Owned::AccountSwitch, "bob"))
    );
    assert_eq!(owned("/acct su bob"), Some((Owned::AccountSwitch, "bob")));
    assert_eq!(
        owned("/ACCT  SU  bob  x"),
        Some((Owned::AccountSwitch, "bob  x"))
    );
    assert_eq!(
        owned("/artifact get 2"),
        Some((Owned::ArtifactsDownload, "2"))
    );
    assert_eq!(owned("/doctor terminal"), Some((Owned::DoctorTerminal, "")));
    assert_eq!(owned("/doctor api"), Some((Owned::DoctorApi, "")));
    // Without a catalog the family's own name still works, its alias does not.
    let none = Catalog::default();
    assert!(matches!(
        route("/account switch bob", &none),
        Route::Owned {
            command: Owned::AccountSwitch,
            ..
        }
    ));
    assert_eq!(route("/acct su bob", &none), Route::Forward);
    // The subcommand word alone is not the command.
    assert_eq!(route("/su bob", &admin), Route::Forward);
    assert_eq!(route("/switch other-thread", &admin), Route::Forward);
}

#[test]
fn every_owned_command_routes_to_itself_under_every_spelling() {
    let admin = catalog("admin");
    for entry in OWNED {
        let (family, last) = match entry.name.split_once(' ') {
            Some((family, last)) => (Some(family), last),
            None => (None, entry.name),
        };
        for spelling in std::iter::once(last).chain(entry.aliases.iter().copied()) {
            let line = match family {
                Some(family) => format!("/{family} {spelling} x"),
                None => format!("/{spelling} x"),
            };
            assert_eq!(
                route(&line, &admin),
                Route::Owned {
                    command: entry.command,
                    args: "x"
                },
                "{line:?}"
            );
        }
    }
}

#[test]
fn the_owned_table_is_in_the_order_of_its_enum() {
    for (index, entry) in OWNED.iter().enumerate() {
        assert_eq!(entry.command as usize, index, "{}", entry.name);
        assert_eq!(entry.command.spec(), entry);
        assert!(
            entry.usage.starts_with(&format!("/{}", entry.name)),
            "{}",
            entry.usage
        );
        for subcommand in entry.subcommands {
            let spelling = format!("/{} {}", entry.name, subcommand.name);
            assert!(
                subcommand.usage.starts_with(&spelling),
                "{}",
                subcommand.usage
            );
            // A word the command reads first routes as the command itself.
            assert_eq!(
                route(&format!("{spelling} x"), &Catalog::default()),
                Route::Owned {
                    command: entry.command,
                    args: &format!("{} x", subcommand.name)
                }
            );
        }
    }
}
