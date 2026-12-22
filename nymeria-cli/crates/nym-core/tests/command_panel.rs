//! The slash panel without I/O on the recorded catalogs. The row lists pinned
//! here are the Python panel's (`rendering/slash_panel.py` `filter_commands`
//! on the same catalog), with the planned differences: `/transcript` is the
//! client's own, and the Python client's endpoint wrappers (`/history`,
//! `/model set`, ...) are not ported (D03).

use std::sync::LazyLock;

use nym_core::command::{
    Catalog, Enter, MAX_ROWS, OnEnter, PanelView, Row, SlashPanel, usage_hint, window_start,
};
use proptest::prelude::*;
use proptest::test_runner::Config;
use serde_json::Value;

fn entries(name: &str) -> Vec<Value> {
    match nym_testkit::corpus::json(format!("commands/catalog-{name}.json")) {
        Value::Array(entries) => entries,
        other => panic!("catalog-{name}.json is not a list: {other}"),
    }
}

static ADMIN: LazyLock<Catalog> = LazyLock::new(|| Catalog::new(&entries("admin")));
static USER: LazyLock<Catalog> = LazyLock::new(|| Catalog::new(&entries("user")));

fn texts(view: &PanelView<'_>) -> Vec<String> {
    view.rows.iter().map(|row| row.text.clone()).collect()
}

/// The word the Python panel draws for what Enter on the row does.
fn marker(row: &Row) -> &'static str {
    row.on_enter.map_or("", |on_enter| match on_enter {
        OnEnter::View => "shows",
        OnEnter::Picker => "panel",
        OnEnter::Menu => "menu",
        OnEnter::Args => "input",
        OnEnter::Acts => "runs",
        OnEnter::Confirm => "asks",
    })
}

/// The part of a view a renderer shows with room for every row.
struct Window<'v, 'c> {
    first: usize,
    shown: &'v [&'c Row],
    /// Matching rows that are not shown.
    more: usize,
}

fn window<'v, 'c>(view: &'v PanelView<'c>) -> Window<'v, 'c> {
    let total = view.rows.len();
    let shown = total.min(MAX_ROWS);
    let first = window_start(total, shown, view.selected);
    Window {
        first,
        shown: &view.rows[first..first + shown],
        more: total - shown,
    }
}

/// The rows a fresh panel offers under `draft`.
fn rows(draft: &str, catalog: &Catalog) -> Vec<String> {
    SlashPanel::default()
        .view(draft, catalog)
        .map(|view| texts(&view))
        .unwrap_or_default()
}

#[test]
fn a_bare_slash_opens_with_help_first_then_by_tier() {
    let mut panel = SlashPanel::default();
    let view = panel.view("/", &ADMIN).unwrap();
    assert_eq!(
        texts(&view)[..12],
        [
            "/help", "/clear", "/compact", "/context", "/fork", "/model", "/new", "/resume",
            "/status", "/stop", "/think", "/usage",
        ]
    );
    let tiers: Vec<_> = view.rows[1..].iter().map(|row| row.tier).collect();
    assert!(tiers.is_sorted(), "{tiers:?}");
    assert_eq!(view.rows.len(), 64);
    assert_eq!((view.selected, window(&view).first), (0, 0));
    assert_eq!(window(&view).shown.len(), MAX_ROWS);
    assert_eq!(window(&view).more, 64 - MAX_ROWS);
    // Root rows only, and no alias that is not a menu row of its own.
    assert!(view.rows.iter().all(|row| !row.text.contains(' ')));
    assert!(!texts(&view).contains(&"/t".to_owned()));
}

#[test]
fn typing_narrows_the_rows_and_an_exact_spelling_leads() {
    assert_eq!(
        rows("/t", &ADMIN),
        [
            "/t",
            "/think",
            "/team",
            "/theme",
            "/thread",
            "/todos",
            "/toolicon",
            "/tools",
            "/transcript",
            "/triggers",
            "/tasks",
            "/title",
            "/tokens",
        ]
    );
    assert_eq!(rows("/cl", &ADMIN), ["/clear", "/cls"]);
    assert_eq!(rows("/CL", &ADMIN), ["/clear", "/cls"]);
    assert_eq!(rows("/ti", &ADMIN), ["/title"]);
    assert_eq!(rows("/zz", &ADMIN), Vec::<String>::new());
    let thread = rows("/thread", &ADMIN);
    assert_eq!(thread[..3], ["/thread", "/thread branch", "/thread create"]);
    assert!(thread.contains(&"/thread rename".to_owned()));
}

#[test]
fn a_one_letter_alias_does_not_open_its_family() {
    assert!(rows("/t", &ADMIN).iter().all(|text| !text.contains(' ')));
    // A longer alias does.
    let threads = rows("/threads", &ADMIN);
    assert_eq!(threads[..2], ["/threads", "/thread branch"]);
    assert!(threads.contains(&"/thread show".to_owned()), "{threads:?}");
}

#[test]
fn after_a_space_the_rows_are_the_subcommands_under_what_was_typed() {
    assert_eq!(
        rows("/thread ", &ADMIN),
        [
            "/thread",
            "/thread branch",
            "/thread create",
            "/thread switch",
            "/thread compact",
            "/thread config",
            "/thread delete",
            "/thread history",
            "/thread list",
            "/thread pin",
            "/thread rename",
            "/thread show",
        ]
    );
    // Under an alias of the family, the family's rows.
    assert_eq!(
        rows("/threads ", &ADMIN)[1..],
        rows("/thread ", &ADMIN)[1..]
    );
    // An alias is offered once typed, when what it runs is not a row.
    assert_eq!(rows("/thread r", &ADMIN), ["/thread rename", "/thread rm"]);
}

#[test]
fn while_arguments_are_typed_the_panel_keeps_the_commands_own_row() {
    // The panel says "No matching commands" when it has no row (D195).
    let own = |draft: &str, row: &str| assert_eq!(rows(draft, &ADMIN), [row], "{draft:?}");
    own("/thread rename ", "/thread rename");
    own("/thread rename My trip", "/thread rename");
    own("/Thread  Rename My trip", "/thread rename");
    own("/thread rename My trip\nand more of it", "/thread rename");
    own("/title\nMy trip", "/title");
    // The spelling typed, not the one it stands for.
    own("/title My trip", "/title");
    own("/nymcorpusshow x", "/nymcorpusshow");
    // Through a root alias, the row the panel showed before the arguments.
    own("/config get theme", "/settings get");
    // A command that takes nothing is still the one the draft names.
    own("/thread show now", "/thread show");
    own("/cls ", "/cls");
    // Its row says how it is used.
    let mut panel = SlashPanel::default();
    let view = panel.view("/thread rename My trip", &ADMIN).unwrap();
    assert_eq!(
        (view.rows[0].hint.as_str(), marker(view.rows[0])),
        (" <title>", "input")
    );
    // Nothing matches a word no command starts with, nor a subcommand its
    // family does not have.
    for draft in [
        "/nosuchcommand",
        "/nosuchcommand x",
        "/thread nosuch",
        "/thread nosuch x",
        "/threads nosuch",
    ] {
        assert_eq!(rows(draft, &ADMIN), Vec::<String>::new(), "{draft:?}");
    }
    // A draft that stopped being a command has no panel at all.
    assert!(panel.view("thread rename My trip", &ADMIN).is_none());
}

#[test]
fn every_command_that_waits_for_input_keeps_a_row_while_it_is_typed() {
    for (name, catalog) in [("admin", &*ADMIN), ("user", &*USER)] {
        let waiting: Vec<String> = entries(name)
            .iter()
            .filter(|entry| entry["on_enter"] == "args")
            .map(|entry| format!("/{}", entry["name"].as_str().unwrap()))
            .collect();
        assert!(waiting.len() > 20, "{name}: {waiting:?}");
        for command in waiting {
            let filled = format!("{command} ");
            assert_eq!(
                SlashPanel::default().enter(&command, catalog),
                Some(Enter::Fill(filled.clone()))
            );
            assert_eq!(rows(&filled, catalog)[0], command, "{filled:?}");
            for input in ["x", "zz zz zz", "--zz=1"] {
                let draft = format!("{filled}{input}");
                assert_eq!(rows(&draft, catalog), [command.as_str()], "{draft:?}");
            }
        }
    }
}

#[test]
fn the_row_shown_beside_arguments_takes_no_key() {
    let mut panel = SlashPanel::default();
    let draft = "/thread rename My trip";
    assert!(panel.view(draft, &ADMIN).is_some());
    assert!(!panel.step(draft, &ADMIN, 1), "the arrows move the caret");
    assert_eq!(panel.tab(draft, &ADMIN), None, "Tab completes a path");
    assert_eq!(panel.enter(draft, &ADMIN), None, "the draft goes as typed");
    // Escape puts it away until the draft changes.
    assert!(panel.dismiss(draft));
    assert!(panel.view(draft, &ADMIN).is_none());
    assert!(panel.view("/thread rename My trips", &ADMIN).is_some());
}

#[test]
fn client_owned_commands_sit_inside_their_server_families() {
    assert_eq!(
        rows("/acct ", &ADMIN),
        [
            "/acct",
            "/account platforms",
            "/account show",
            "/account switch",
            "/account tokens",
            "/account tokens issue",
            "/account tokens revoke",
        ]
    );
    assert_eq!(
        rows("/doctor ", &ADMIN),
        [
            "/doctor",
            "/doctor api",
            "/doctor auth",
            "/doctor model",
            "/doctor terminal"
        ]
    );
    assert_eq!(
        rows("/artifacts ", &ADMIN),
        [
            "/artifacts",
            "/artifacts download",
            "/artifacts list",
            "/artifacts open"
        ]
    );
    // The client's own root and the words it reads first.
    assert_eq!(
        rows("/theme ", &ADMIN),
        ["/theme", "/theme reset", "/theme set", "/theme show"]
    );
    // The server's /help is the client's own.
    let mut panel = SlashPanel::default();
    let view = panel.view("/help", &ADMIN).unwrap();
    assert_eq!(view.rows.len(), 1);
    assert_eq!(view.rows[0].description, "Show help");
}

#[test]
fn rows_carry_what_the_python_panel_draws() {
    let mut panel = SlashPanel::default();
    let view = panel.view("/thread ", &ADMIN).unwrap();
    let rename = view
        .rows
        .iter()
        .find(|row| row.text == "/thread rename")
        .unwrap();
    assert_eq!(
        (
            rename.hint.as_str(),
            rename.description.as_str(),
            marker(rename)
        ),
        (" <title>", "Rename the active thread", "input")
    );
    assert_eq!(rename.target, None);
    let view = panel.view("/ti", &ADMIN).unwrap();
    assert_eq!(view.rows[0].target.as_deref(), Some("/thread rename"));
    for (draft, word) in [
        ("/clear", "asks"),
        ("/thread", "menu"),
        ("/cls", "runs"),
        ("/help", "shows"),
        ("/model", "panel"),
    ] {
        let view = panel.view(draft, &ADMIN).unwrap();
        assert_eq!(marker(view.rows[0]), word, "{draft}");
    }
    let clear = &panel.view("/clear", &ADMIN).unwrap().rows[0];
    assert_eq!(clear.on_enter, Some(OnEnter::Confirm));
}

#[test]
fn tab_writes_the_row_with_a_space_when_input_follows() {
    let mut panel = SlashPanel::default();
    assert_eq!(panel.tab("/thr", &ADMIN).as_deref(), Some("/thread "));
    assert_eq!(panel.tab("/cls", &ADMIN).as_deref(), Some("/cls"));
    assert_eq!(panel.tab("/ti", &ADMIN).as_deref(), Some("/title "));
    assert_eq!(
        panel.tab("/thread ren", &ADMIN).as_deref(),
        Some("/thread rename ")
    );
    assert_eq!(panel.tab("/zz", &ADMIN), None);
    assert_eq!(panel.tab("hello", &ADMIN), None);
    // The selected row, not the first.
    assert!(panel.step("/cl", &ADMIN, 1));
    assert_eq!(panel.tab("/cl", &ADMIN).as_deref(), Some("/cls"));
}

#[test]
fn enter_sends_an_exact_spelling_as_typed_else_the_selected_row() {
    let mut panel = SlashPanel::default();
    let send = |text: &str| Some(Enter::Send(text.to_owned()));
    assert_eq!(panel.enter("/Thread Show", &ADMIN), send("/Thread Show"));
    // After a space only what can follow is offered: here nothing.
    assert_eq!(panel.enter("/thread show  ", &ADMIN), None);
    assert_eq!(panel.enter("/thr", &ADMIN), send("/thread"));
    assert_eq!(panel.enter("/cl", &ADMIN), send("/clear"));
    assert!(panel.step("/cl", &ADMIN, 1));
    assert_eq!(panel.enter("/cl", &ADMIN), send("/cls"));
    // A command that needs input is written out first, then sent as typed.
    assert_eq!(
        panel.enter("/ti", &ADMIN),
        Some(Enter::Fill("/title ".to_owned()))
    );
    assert_eq!(
        panel.enter("/title", &ADMIN),
        Some(Enter::Fill("/title ".to_owned()))
    );
    // No row: the composer sends the draft itself.
    assert_eq!(panel.enter("/title my title", &ADMIN), None);
    assert_eq!(panel.enter("/nosuchcommand", &ADMIN), None);
}

#[test]
fn with_no_server_catalog_enter_leaves_a_typed_word_to_the_composer() {
    // The panel then lists the client's own commands only, so a server
    // command typed whole (`/status`) matches a client row by prefix
    // (`/statusbar`). Unless the draft spells the row or the user picked it
    // with the arrows, Enter is the composer's: the line goes as typed.
    let none = Catalog::default();
    let send = |text: &str| Some(Enter::Send(text.to_owned()));
    let mut panel = SlashPanel::default();
    for draft in ["/status", "/log", "/exp", "/cl"] {
        assert!(panel.view(draft, &none).is_some(), "{draft}: rows show");
        assert_eq!(panel.enter(draft, &none), None, "{draft}");
    }
    // A client command spelled whole is the panel's, as with a catalog.
    assert_eq!(panel.enter("/cls", &none), send("/cls"));
    assert_eq!(panel.enter("/CLS", &none), send("/CLS"));
    // So is a row picked with the arrows, until the draft changes.
    assert!(panel.step("/ex", &none, 1));
    assert!(panel.step("/ex", &none, -1));
    assert_eq!(panel.enter("/ex", &none), send("/exit"));
    assert_eq!(panel.enter("/exp", &none), None, "typing again unpicks it");
    // The bare slash is no word: Enter there is still help.
    assert_eq!(panel.enter("/", &none), send("/help"));
    // With a server catalog the selected row is taken, as before.
    assert_eq!(panel.enter("/cl", &ADMIN), send("/clear"));
}

#[test]
fn enter_keeps_a_spelling_that_reaches_the_row_through_a_root_alias() {
    // `/config get` shows the row `/settings get`; Enter writes in the
    // user's spelling, and the next Enter sends it as typed.
    assert_eq!(rows("/config get", &ADMIN), ["/settings get"]);
    let mut panel = SlashPanel::default();
    assert_eq!(
        panel.enter("/config get", &ADMIN),
        Some(Enter::Fill("/config get ".to_owned()))
    );
    assert_eq!(panel.enter("/config get ", &ADMIN), None);
    assert_eq!(
        panel.enter("/Hook List", &ADMIN),
        Some(Enter::Send("/Hook List".to_owned()))
    );
    // Only a whole spelling: a prefix still takes the selected row.
    assert_eq!(
        panel.enter("/hook li", &ADMIN),
        Some(Enter::Send("/hooks list".to_owned()))
    );
}

#[test]
fn escape_closes_the_panel_until_the_draft_changes() {
    let mut panel = SlashPanel::default();
    assert!(panel.view("/th", &ADMIN).is_some());
    assert!(panel.dismiss("/th"));
    assert!(panel.view("/th", &ADMIN).is_none());
    assert_eq!(panel.tab("/th", &ADMIN), None);
    assert_eq!(panel.enter("/th", &ADMIN), None);
    assert!(!panel.step("/th", &ADMIN, 1));
    // Escape again is the composer's (it may stop a turn).
    assert!(!panel.dismiss("/th"));
    assert!(panel.view("/thr", &ADMIN).is_some());
    // A closed panel under text that is no command.
    assert!(!panel.dismiss("hello"));
}

#[test]
fn up_and_down_wrap_and_the_window_follows_the_selection() {
    let mut panel = SlashPanel::default();
    assert!(panel.step("/", &ADMIN, -1));
    let view = panel.view("/", &ADMIN).unwrap();
    assert_eq!((view.selected, window(&view).first), (63, 54));
    assert_eq!(window(&view).shown.last().unwrap().text, view.rows[63].text);
    assert_eq!(window(&view).more, 54);
    assert!(panel.step("/", &ADMIN, 1));
    assert_eq!(panel.view("/", &ADMIN).unwrap().selected, 0);
    for _ in 0..12 {
        panel.step("/", &ADMIN, 1);
    }
    let view = panel.view("/", &ADMIN).unwrap();
    assert_eq!((view.selected, window(&view).first), (12, 3));
    // A new draft puts the selection back on its first row.
    let view = panel.view("/c", &ADMIN).unwrap();
    assert_eq!((view.selected, window(&view).first), (0, 0));
    assert!(
        !panel.step("/zz", &ADMIN, 1),
        "no row: the arrow is the composer's"
    );
}

#[test]
fn the_usage_hint_follows_an_exact_spelling() {
    assert_eq!(usage_hint("/thread rename", &ADMIN), " <title>");
    assert_eq!(usage_hint("/THREAD RENAME", &ADMIN), " <title>");
    assert_eq!(usage_hint("/thread rename ", &ADMIN), "<title>");
    assert_eq!(usage_hint("/title", &ADMIN), " <title>");
    assert_eq!(usage_hint("/thread renam", &ADMIN), "");
    assert_eq!(usage_hint("/thread rename x", &ADMIN), "");
    assert_eq!(usage_hint("/thread show", &ADMIN), "");
    assert_eq!(usage_hint("/thread rename\nx", &ADMIN), "");
    assert_eq!(usage_hint("thread rename", &ADMIN), "");
    // A usage that names a default subcommand is not a hint.
    assert_eq!(usage_hint("/theme", &ADMIN), "");
    assert_eq!(usage_hint("/import", &ADMIN), " <file>");
}

#[test]
fn a_non_admin_panel_lists_only_what_it_may_run() {
    assert!(rows("/en", &ADMIN).contains(&"/env".to_owned()));
    assert!(!rows("/en", &USER).contains(&"/env".to_owned()));
    let admin = rows("/", &ADMIN);
    let user = rows("/", &USER);
    assert!(user.len() < admin.len());
    assert!(user.iter().all(|text| admin.contains(text)), "{user:?}");
}

#[test]
fn a_user_alias_is_a_row_of_its_own_once_the_catalog_lists_it() {
    let mut panel = SlashPanel::default();
    let view = panel.view("/nym", &ADMIN).unwrap();
    let alias = view.rows[0];
    assert_eq!(
        (
            alias.text.as_str(),
            alias.description.as_str(),
            alias.target.as_deref()
        ),
        (
            "/nymcorpusshow",
            "Your alias for /thread show",
            Some("/thread show")
        )
    );
    assert_eq!(marker(alias), "shows");
    assert!(rows("/", &ADMIN).contains(&"/nymcorpusshow".to_owned()));
    // The same catalog fetched before the alias existed has no such row.
    let mut before = entries("admin");
    for entry in &mut before {
        entry["user_aliases"] = Value::Array(Vec::new());
    }
    assert_eq!(rows("/nym", &Catalog::new(&before)), Vec::<String>::new());
}

#[test]
fn with_no_catalog_the_panel_offers_the_clients_own_commands() {
    let none = Catalog::default();
    assert_eq!(rows("/cl", &none), ["/cls"]);
    assert_eq!(rows("/", &none)[0], "/help");
    assert_eq!(
        rows("/th", &none),
        ["/theme", "/theme reset", "/theme set", "/theme show"]
    );
    assert_eq!(rows("/account ", &none), ["/account switch"]);
}

proptest! {
    #![proptest_config(Config { failure_persistence: None, ..Config::default() })]

    #[test]
    fn the_selection_is_always_on_screen(
        draft in "/[a-z ]{0,8}",
        moves in proptest::collection::vec(-3isize..=3, 0..40),
    ) {
        let mut panel = SlashPanel::default();
        for delta in moves {
            panel.step(&draft, &ADMIN, delta);
            let view = panel.view(&draft, &ADMIN).unwrap();
            prop_assert!(window(&view).shown.len() <= MAX_ROWS);
            prop_assert_eq!(window(&view).shown.len() + window(&view).more, view.rows.len());
            if !view.rows.is_empty() {
                prop_assert!(view.selected < view.rows.len());
                let first = window(&view).first;
                prop_assert!(first <= view.selected && view.selected < first + MAX_ROWS);
            }
        }
    }
}
