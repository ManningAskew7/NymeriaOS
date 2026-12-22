//! The commands this client runs itself (PLAN 4.12): the ones that touch the
//! terminal, local files or the session's own state. Five of them are
//! subcommands of a server family (`/account switch`, `/artifacts open`,
//! `/artifacts download`, `/doctor terminal`, `/doctor api`); the slash panel
//! lists those inside their family, and they are matched under any of the
//! family's server spellings (`/acct switch`).
//!
//! `/help` is here too: the client shows the server's help cards and adds
//! these commands to them (deviation D04).

use super::catalog::{OnEnter, Tier};

/// A command this client runs itself.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Owned {
    Help,
    Cls,
    Exit,
    Redraw,
    Verbose,
    Details,
    Transcript,
    Theme,
    Toolicon,
    Statusbar,
    Login,
    Logout,
    Reconnect,
    AccountSwitch,
    Copy,
    Export,
    Import,
    ArtifactsOpen,
    ArtifactsDownload,
    Retry,
    Undo,
    DoctorTerminal,
    DoctorApi,
}

impl Owned {
    /// Its entry in [`OWNED`].
    #[must_use]
    pub fn spec(self) -> &'static OwnedCommand {
        // The table is in the enum's order: a test checks it.
        &OWNED[self as usize]
    }
}

/// How the slash panel and `/help` present a command this client owns.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct OwnedCommand {
    pub command: Owned,
    /// One word, or a server family and its subcommand (`account switch`).
    pub name: &'static str,
    /// Other spellings of the last word: `quit` and `q` for `exit`, `su` for
    /// `account switch`.
    pub aliases: &'static [&'static str],
    /// From the root: `/account switch <user-id>`.
    pub usage: &'static str,
    pub description: &'static str,
    pub on_enter: OnEnter,
    pub tier: Tier,
    /// The `/help` category it is listed under, one of the server's: the
    /// Python client's category where the server has it, else `Thread`.
    pub category: &'static str,
    /// The words the command reads first (`/theme set`), listed in the panel
    /// as the Python client lists them. They route as the command itself,
    /// with the word in its arguments.
    pub subcommands: &'static [OwnedSubcommand],
}

/// A first word a client-owned command reads, shown as a panel row.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct OwnedSubcommand {
    pub name: &'static str,
    /// From the root: `/theme set <slot> <#RRGGBB>`.
    pub usage: &'static str,
    pub description: &'static str,
    pub on_enter: OnEnter,
}

const fn owned(
    command: Owned,
    name: &'static str,
    aliases: &'static [&'static str],
    usage: &'static str,
    description: &'static str,
    on_enter: OnEnter,
    category: &'static str,
) -> OwnedCommand {
    OwnedCommand {
        command,
        name,
        aliases,
        usage,
        description,
        on_enter,
        tier: Tier::Standard,
        category,
        subcommands: &[],
    }
}

const fn sub(
    name: &'static str,
    usage: &'static str,
    description: &'static str,
    on_enter: OnEnter,
) -> OwnedSubcommand {
    OwnedSubcommand {
        name,
        usage,
        description,
        on_enter,
    }
}

const SYSTEM: &str = "System";
const THREAD: &str = "Thread";
const PERSONAL: &str = "Personal";

/// The client's own commands, PLAN 4.12's list, in its order.
pub const OWNED: &[OwnedCommand] = &[
    OwnedCommand {
        tier: Tier::Essential,
        ..owned(
            Owned::Help,
            "help",
            &["h"],
            "/help [command|all [category]]",
            "Show help",
            OnEnter::View,
            "General",
        )
    },
    owned(
        Owned::Cls,
        "cls",
        &[],
        "/cls",
        "Clear the screen and the scrollback",
        OnEnter::Acts,
        SYSTEM,
    ),
    owned(
        Owned::Exit,
        "exit",
        &["quit", "q"],
        "/exit",
        "Leave nym",
        OnEnter::Acts,
        SYSTEM,
    ),
    owned(
        Owned::Redraw,
        "redraw",
        &[],
        "/redraw",
        "Print the transcript again",
        OnEnter::Acts,
        SYSTEM,
    ),
    owned(
        Owned::Verbose,
        "verbose",
        &[],
        "/verbose [on|off|status]",
        "Show the model's thinking in full, or as a preview line",
        OnEnter::View,
        SYSTEM,
    ),
    owned(
        Owned::Details,
        "details",
        &[],
        "/details [tool|thinking|artifact|error|diagnostic] [id-or-index] [--full]",
        "Show the hidden details of recent transcript entries",
        OnEnter::View,
        PERSONAL,
    ),
    owned(
        Owned::Transcript,
        "transcript",
        &[],
        "/transcript",
        "Open the whole transcript in the pager",
        OnEnter::View,
        SYSTEM,
    ),
    OwnedCommand {
        subcommands: &[
            // `/theme preset default` works too, and does what `reset` does.
            sub("show", "/theme show", "Show the colors", OnEnter::View),
            sub(
                "set",
                "/theme set <slot> <#RRGGBB>",
                "Set one color",
                OnEnter::Args,
            ),
            sub(
                "reset",
                "/theme reset [slot]",
                "Reset one color, or every change",
                OnEnter::Acts,
            ),
        ],
        ..owned(
            Owned::Theme,
            "theme",
            &[],
            "/theme show",
            "Customize this terminal's colors",
            OnEnter::View,
            SYSTEM,
        )
    },
    OwnedCommand {
        subcommands: &[
            sub(
                "show",
                "/toolicon show",
                "Show the tool-row icon",
                OnEnter::View,
            ),
            sub(
                "set",
                "/toolicon set <glyph>",
                "Set the tool-row icon",
                OnEnter::Args,
            ),
            sub(
                "reset",
                "/toolicon reset",
                "Put the default icon back",
                OnEnter::Acts,
            ),
        ],
        ..owned(
            Owned::Toolicon,
            "toolicon",
            &[],
            "/toolicon <glyph>",
            "Customize the tool-row icon",
            OnEnter::View,
            SYSTEM,
        )
    },
    OwnedCommand {
        subcommands: &[
            sub(
                "show",
                "/statusbar show",
                "Show the status bar layout",
                OnEnter::View,
            ),
            sub(
                "set",
                "/statusbar set <top|under|turn> <segment...>",
                "Set one bar's segments, in order",
                OnEnter::Args,
            ),
            sub(
                "reset",
                "/statusbar reset [top|under|turn]",
                "Reset one bar, or the whole layout",
                OnEnter::Acts,
            ),
        ],
        ..owned(
            Owned::Statusbar,
            "statusbar",
            &[],
            "/statusbar show",
            "Customize the status bars",
            OnEnter::View,
            SYSTEM,
        )
    },
    owned(
        Owned::Login,
        "login",
        &["connect"],
        "/login [address] [--user-id <id>]",
        "Connect to a Nymeria backend",
        // Typed alone it asks for the address, then for the token.
        OnEnter::Picker,
        SYSTEM,
    ),
    owned(
        Owned::Logout,
        "logout",
        &[],
        "/logout",
        "Disconnect and remove the saved token",
        OnEnter::Acts,
        SYSTEM,
    ),
    owned(
        Owned::Reconnect,
        "reconnect",
        &[],
        "/reconnect",
        "Check the connection again, and sign in again if needed",
        OnEnter::Acts,
        SYSTEM,
    ),
    owned(
        Owned::AccountSwitch,
        "account switch",
        &["su"],
        "/account switch <user-id>",
        "Act as another user",
        OnEnter::Args,
        PERSONAL,
    ),
    owned(
        Owned::Copy,
        "copy",
        &[],
        "/copy [N|code]",
        "Copy a reply to the clipboard",
        OnEnter::Acts,
        THREAD,
    ),
    owned(
        Owned::Export,
        "export",
        &[],
        // `--force` is this client's (D104): it never writes over a file
        // unasked.
        "/export [json|md|jsonl] [--output PATH] [--sanitize] [--force]",
        "Export this thread to a file",
        OnEnter::Acts,
        THREAD,
    ),
    owned(
        Owned::Import,
        "import",
        &[],
        "/import <file>",
        "Start a new thread with an exported thread's title (messages are not copied)",
        OnEnter::Args,
        THREAD,
    ),
    owned(
        Owned::ArtifactsOpen,
        "artifacts open",
        &[],
        "/artifacts open <index-or-path>",
        "Show where an artifact is and what it holds",
        OnEnter::Args,
        PERSONAL,
    ),
    owned(
        Owned::ArtifactsDownload,
        "artifacts download",
        &["get"],
        // This client saves the file, so it takes where (D103).
        "/artifacts download <index-or-path> [--output PATH] [--force]",
        "Save a workspace artifact to this machine",
        OnEnter::Args,
        PERSONAL,
    ),
    owned(
        Owned::Retry,
        "retry",
        &[],
        "/retry [new prompt]",
        "Send the last message again for a new reply",
        OnEnter::Acts,
        THREAD,
    ),
    owned(
        Owned::Undo,
        "undo",
        &[],
        "/undo [--yes]",
        "Remove the last exchange",
        OnEnter::Confirm,
        THREAD,
    ),
    owned(
        Owned::DoctorTerminal,
        "doctor terminal",
        &[],
        "/doctor terminal",
        "Show what this terminal supports",
        OnEnter::View,
        SYSTEM,
    ),
    owned(
        Owned::DoctorApi,
        "doctor api",
        &[],
        "/doctor api",
        "Check the connection to the backend",
        OnEnter::View,
        SYSTEM,
    ),
];
