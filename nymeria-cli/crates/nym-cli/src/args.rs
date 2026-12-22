//! The command line. Flags keep the Python client's spellings where they
//! still mean something (PLAN 4.14).

use std::path::PathBuf;

use clap::error::ErrorKind;
use clap::{CommandFactory, Parser, Subcommand, ValueEnum};

use crate::config::Flags;

/// Under the flags of `nym --help`: what no flag says.
const AFTER_HELP: &str = "\
Plain `nym` opens a new thread. It connects to the backend of the saved login,
else to http://localhost:8000. The install is ~/.nymeria unless --root names it.

These variables override the saved login, and a flag overrides them:
  NYMERIA_API_URL       the backend's address
  NYMERIA_CLI_API_KEY   the token
  NYMERIA_PROJECT_ROOT  the install, as --root
NO_COLOR turns color off, as --color never.

Examples:
  nym -c
  nym -m \"text\"
  nym --export <title> -o notes.md

Inside: / lists the commands, help lists the keys.";

/// The heading of the flags only the interactive session reads.
const DRAWING: &str = "Drawing, in the interactive session only";

/// The Nymeria terminal client.
#[derive(Clone, Debug, Parser, PartialEq, Eq)]
#[command(name = "nym", version, disable_help_subcommand = true, after_help = AFTER_HELP)]
pub struct Args {
    /// Open the most recently updated thread.
    #[arg(short = 'c', long = "continue", conflicts_with = "resume")]
    pub continue_last: bool,

    /// Open a thread by id, start of the id, title or part of the title.
    #[arg(short, long, value_name = "ID_OR_TITLE")]
    pub resume: Option<String>,

    /// Send one message, print the reply and exit. `-` reads the message
    /// from standard input.
    #[arg(short, long, value_name = "TEXT", allow_hyphen_values = true)]
    pub message: Option<String>,

    /// Export a thread, named as for `-r`, to a file and exit.
    #[arg(
        long,
        value_name = "ID_OR_TITLE",
        conflicts_with_all = ["continue_last", "resume", "message"]
    )]
    pub export: Option<String>,

    /// Write the export here; the extension sets the format, `-` is
    /// standard output.
    #[arg(short, long, value_name = "PATH")]
    pub output: Option<String>,

    /// Replace the export file if it exists.
    #[arg(long)]
    pub force: bool,

    /// Set the output format. With `-m`: plain (default) or json. With
    /// `--export`: json (default), md or jsonl.
    #[arg(long, value_enum)]
    pub format: Option<Format>,

    /// Connect to the backend at this address.
    #[arg(long, value_name = "URL", global = true)]
    pub api_url: Option<String>,

    /// Sign in with this token.
    #[arg(long, value_name = "TOKEN", global = true)]
    pub api_key: Option<String>,

    /// Act as this user (admin tokens only).
    #[arg(long, value_name = "ID", global = true)]
    pub user_id: Option<String>,

    /// Read the address and token from the install in this directory.
    #[arg(long, value_name = "DIR", global = true)]
    pub root: Option<PathBuf>,

    /// Turn off the spinner.
    #[arg(long, help_heading = DRAWING)]
    pub no_animation: bool,

    /// Draw with ASCII characters only.
    #[arg(long, help_heading = DRAWING)]
    pub ascii: bool,

    /// Choose when to use color.
    #[arg(
        long,
        value_enum,
        default_value_t = Color::Auto,
        value_name = "WHEN",
        help_heading = DRAWING
    )]
    pub color: Color,

    #[command(subcommand)]
    pub command: Option<Command>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Subcommand)]
pub enum Command {
    /// List the account's threads and exit.
    List,
    /// Play a canned reply without a backend, to try the drawing on this
    /// terminal (for work on `nym` itself).
    #[command(hide = true)]
    Demo,
}

impl Command {
    const fn name(self) -> &'static str {
        match self {
            Self::List => "list",
            Self::Demo => "demo",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
pub enum Format {
    /// The reply on standard output, everything else on standard error.
    Plain,
    /// With `-m`, one JSON object per line. With `--export`, one JSON
    /// document.
    Json,
    /// Markdown.
    Md,
    /// One JSON object per line.
    Jsonl,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Color {
    #[default]
    Auto,
    Always,
    Never,
}

impl Args {
    /// Parses the process's command line.
    pub fn from_command_line() -> Result<Self, clap::Error> {
        Self::try_parse()?.checked()
    }

    /// What the declarations cannot say. A flag that says what to do is an
    /// error in a mode that would not do it: a subcommand takes no thread or
    /// message, only an export writes a file, and a message and an export
    /// have different formats. The drawing flags (`--no-animation`,
    /// `--ascii`, `--color`) are not checked: only the interactive session
    /// reads them (`look.rs`), and every other mode ignores them. (The
    /// parser does not report a missing `--export` to a flag that needs it
    /// beside `--message`, which excludes it.)
    fn checked(self) -> Result<Self, clap::Error> {
        let given = |flags: &[(bool, &'static str)]| {
            flags
                .iter()
                .find_map(|(given, flag)| given.then_some(*flag))
        };
        let thread_or_message = given(&[
            (self.continue_last, "--continue"),
            (self.resume.is_some(), "--resume"),
            (self.message.is_some(), "--message"),
            (self.export.is_some(), "--export"),
        ]);
        if let (Some(command), Some(flag)) = (self.command, thread_or_message) {
            let name = command.name();
            return wrong(
                ErrorKind::ArgumentConflict,
                &format!("the argument '{flag}' cannot be used with '{name}'"),
            );
        }
        let for_a_file = given(&[(self.output.is_some(), "--output"), (self.force, "--force")]);
        if let (None, Some(flag)) = (&self.export, for_a_file) {
            return wrong(
                ErrorKind::MissingRequiredArgument,
                &format!("the argument '{flag}' needs '--export'"),
            );
        }
        let Some(format) = self.format else {
            return Ok(self);
        };
        let of_a_file = matches!(format, Format::Json | Format::Md | Format::Jsonl);
        let of_a_message = matches!(format, Format::Plain | Format::Json);
        match (&self.message, &self.export) {
            (None, None) => wrong(
                ErrorKind::MissingRequiredArgument,
                "the argument '--format' needs '--message' or '--export'",
            ),
            (Some(_), _) if !of_a_message => wrong(
                ErrorKind::InvalidValue,
                "the '--format' of a message is plain or json",
            ),
            (None, Some(_)) if !of_a_file => wrong(
                ErrorKind::InvalidValue,
                "the '--format' of an export is json, md or jsonl",
            ),
            _ => Ok(self),
        }
    }

    /// The connection flags, for [`crate::config::resolve`].
    pub fn flags(&self) -> Flags {
        Flags {
            api_url: self.api_url.clone(),
            api_key: self.api_key.clone(),
            user_id: self.user_id.clone(),
            root: self.root.clone(),
        }
    }
}

/// A usage error of this client's own, as the parser reports its own.
fn wrong(kind: ErrorKind, text: &str) -> Result<Args, clap::Error> {
    Err(Args::command().error(kind, text))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(line: &[&str]) -> Result<Args, clap::Error> {
        Args::try_parse_from(std::iter::once("nym").chain(line.iter().copied()))?.checked()
    }

    #[test]
    fn a_thread_or_a_message_given_with_a_subcommand_is_an_error_not_dropped() {
        for line in [
            &["-m", "hi", "list"][..],
            &["-c", "list"],
            &["-r", "notes", "list"],
            &["-r", "x", "-m", "hi", "--format", "json", "list"],
            &["--message", "hi", "demo"],
        ] {
            let error = parse(line).unwrap_err();
            assert_eq!(error.kind(), ErrorKind::ArgumentConflict, "{line:?}");
            assert_eq!(error.exit_code(), 2);
        }
        let said = parse(&["-m", "hi", "list"]).unwrap_err().to_string();
        assert!(
            said.contains("'--message'") && said.contains("'list'"),
            "{said}"
        );
        // A connection flag means something to a subcommand. A drawing flag
        // does not, and is ignored, not refused.
        assert!(parse(&["--api-url", "http://x", "--ascii", "list"]).is_ok());
    }

    #[test]
    fn the_definition_is_consistent() {
        use clap::CommandFactory as _;
        Args::command().debug_assert();
    }

    #[test]
    fn bare_launch_has_no_mode() {
        let args = parse(&[]).unwrap();
        assert_eq!(args.command, None);
        assert_eq!(args.message, None);
        assert!(!args.continue_last);
        assert_eq!(args.flags(), Flags::default());
        assert_eq!((args.format, args.color), (None, Color::Auto));
    }

    #[test]
    fn connection_flags_reach_the_resolver_before_or_after_a_subcommand() {
        let want = Flags {
            api_url: Some("http://h:1".into()),
            api_key: Some("nym_x".into()),
            user_id: Some("sam".into()),
            root: Some("/r".into()),
        };
        let line = [
            "--api-url",
            "http://h:1",
            "--api-key",
            "nym_x",
            "--user-id",
            "sam",
            "--root",
            "/r",
        ];
        let before: Vec<&str> = line.iter().copied().chain(["list"]).collect();
        let after: Vec<&str> = ["list"].into_iter().chain(line).collect();
        for case in [before, after] {
            let args = parse(&case).unwrap();
            assert_eq!(args.command, Some(Command::List));
            assert_eq!(args.flags(), want);
        }
    }

    #[test]
    fn one_shot_takes_any_text_including_a_dash_and_a_leading_hyphen() {
        assert_eq!(
            parse(&["-m", "hello there"]).unwrap().message.as_deref(),
            Some("hello there")
        );
        assert_eq!(parse(&["-m", "-"]).unwrap().message.as_deref(), Some("-"));
        assert_eq!(
            parse(&["--message", "-5 degrees"])
                .unwrap()
                .message
                .as_deref(),
            Some("-5 degrees")
        );
        let args = parse(&["-r", "notes", "-m", "hi", "--format", "json"]).unwrap();
        assert_eq!(args.resume.as_deref(), Some("notes"));
        assert_eq!(args.format, Some(Format::Json));
    }

    #[test]
    fn a_format_without_a_message_or_an_export_is_refused() {
        let error = parse(&["--format", "json"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::MissingRequiredArgument);
        assert_eq!(error.exit_code(), 2);
    }

    #[test]
    fn an_export_takes_a_thread_a_file_and_the_formats_a_file_has() {
        // LF18, LF19.
        let args = parse(&["--export", "Trip notes", "-o", "trip.md", "--force"]).unwrap();
        assert_eq!(args.export.as_deref(), Some("Trip notes"));
        assert_eq!(args.output.as_deref(), Some("trip.md"));
        assert!(args.force && args.format.is_none());
        for (word, format) in [
            ("json", Format::Json),
            ("md", Format::Md),
            ("jsonl", Format::Jsonl),
        ] {
            let args = parse(&["--export", "1a2b", "--format", word]).unwrap();
            assert_eq!(args.format, Some(format));
        }
        // What a message prints is no format of a file.
        let error = parse(&["--export", "1a2b", "--format", "plain"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::InvalidValue);
        assert!(error.to_string().contains("json, md or jsonl"), "{error}");
    }

    #[test]
    fn an_export_is_a_mode_of_its_own_and_its_flags_mean_nothing_without_it() {
        for line in [
            &["--export", "x", "-m", "hi"][..],
            &["--export", "x", "-r", "y"],
            &["--export", "x", "-c"],
            &["--export", "x", "list"],
        ] {
            let error = parse(line).unwrap_err();
            assert_eq!(error.kind(), ErrorKind::ArgumentConflict, "{line:?}");
            assert_eq!(error.exit_code(), 2);
        }
        for line in [
            &["-o", "x.md"][..],
            &["--force"],
            &["-m", "hi", "-o", "x.md"],
            &["-m", "hi", "--force"],
        ] {
            let error = parse(line).unwrap_err();
            assert_eq!(error.kind(), ErrorKind::MissingRequiredArgument, "{line:?}");
        }
    }

    #[test]
    fn continue_and_resume_exclude_each_other() {
        let error = parse(&["-c", "-r", "x"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::ArgumentConflict);
        assert!(parse(&["-c"]).unwrap().continue_last);
    }

    #[test]
    fn unknown_values_and_dropped_flags_are_errors() {
        assert_eq!(
            parse(&["--format", "md", "-m", "x"]).unwrap_err().kind(),
            ErrorKind::InvalidValue
        );
        assert_eq!(
            parse(&["--color", "sometimes"]).unwrap_err().kind(),
            ErrorKind::InvalidValue
        );
        for dropped in [
            "--fat",
            "--thin",
            "--keep-db-backend",
            "--rich-scroll-region",
        ] {
            assert_eq!(
                parse(&[dropped]).unwrap_err().kind(),
                ErrorKind::UnknownArgument,
                "{dropped}"
            );
        }
        assert_eq!(
            parse(&["-t", "x"]).unwrap_err().kind(),
            ErrorKind::UnknownArgument
        );
    }

    #[test]
    fn version_and_help_are_handled_by_the_parser() {
        assert_eq!(
            parse(&["--version"]).unwrap_err().kind(),
            ErrorKind::DisplayVersion
        );
        assert_eq!(
            parse(&["-V"]).unwrap_err().kind(),
            ErrorKind::DisplayVersion
        );
        let help = parse(&["--help"]).unwrap_err();
        assert_eq!(help.kind(), ErrorKind::DisplayHelp);
        let text = help.to_string();
        assert!(text.contains("list"), "{text}");
        assert!(!text.contains("demo"), "the demo is hidden: {text}");
    }

    #[test]
    fn every_flag_says_what_it_does_in_one_voice() {
        let command = Args::command();
        let said: Vec<(&str, String)> = command
            .get_arguments()
            .map(|flag| {
                let name = flag.get_long().expect("every flag has a long name");
                (name, flag.get_help().expect(name).to_string())
            })
            .collect();
        let said: Vec<(&str, &str)> = said.iter().map(|(name, help)| (*name, &**help)).collect();
        assert_eq!(
            said,
            [
                ("continue", "Open the most recently updated thread"),
                (
                    "resume",
                    "Open a thread by id, start of the id, title or part of the title"
                ),
                (
                    "message",
                    "Send one message, print the reply and exit. `-` reads the message from \
                     standard input"
                ),
                (
                    "export",
                    "Export a thread, named as for `-r`, to a file and exit"
                ),
                (
                    "output",
                    "Write the export here; the extension sets the format, `-` is standard output"
                ),
                ("force", "Replace the export file if it exists"),
                (
                    "format",
                    "Set the output format. With `-m`: plain (default) or json. With \
                     `--export`: json (default), md or jsonl"
                ),
                ("api-url", "Connect to the backend at this address"),
                ("api-key", "Sign in with this token"),
                ("user-id", "Act as this user (admin tokens only)"),
                (
                    "root",
                    "Read the address and token from the install in this directory"
                ),
                ("no-animation", "Turn off the spinner"),
                ("ascii", "Draw with ASCII characters only"),
                ("color", "Choose when to use color"),
            ]
        );
    }

    #[test]
    fn the_help_says_how_to_start_and_what_overrides_the_saved_login() {
        for flag in ["-h", "--help"] {
            let text = parse(&[flag]).unwrap_err().to_string();
            for said in [
                "Plain `nym` opens a new thread.",
                "http://localhost:8000",
                "~/.nymeria",
                "NYMERIA_API_URL",
                "NYMERIA_CLI_API_KEY",
                "NYMERIA_PROJECT_ROOT",
                "NO_COLOR",
                "  nym -c\n",
                "  nym -m \"text\"\n",
                "  nym --export <title> -o notes.md\n",
            ] {
                assert!(text.contains(said), "{flag}: no {said:?} in {text}");
            }
            assert!(
                text.trim_end()
                    .ends_with("\nInside: / lists the commands, help lists the keys."),
                "{flag}: {text}"
            );
        }
    }

    #[test]
    fn the_flags_only_a_session_reads_are_listed_apart() {
        let text = parse(&["--help"]).unwrap_err().to_string();
        let (before, drawing) = text
            .split_once("Drawing, in the interactive session only:\n")
            .expect(&text);
        for flag in ["--no-animation", "--ascii", "--color <WHEN>"] {
            assert!(drawing.contains(flag), "{flag}: {text}");
            assert!(!before.contains(flag), "{flag}: {text}");
        }
    }

    #[test]
    fn the_hidden_subcommand_says_what_it_is() {
        let text = parse(&["demo", "--help"]).unwrap_err().to_string();
        assert!(
            text.starts_with(
                "Play a canned reply without a backend, to try the drawing on this terminal"
            ),
            "{text}"
        );
    }
}
