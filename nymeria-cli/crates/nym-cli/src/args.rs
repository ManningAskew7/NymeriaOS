//! The command line. Flags keep the Python client's spellings where they
//! still mean something (PLAN 4.14).

use std::path::PathBuf;

use clap::error::ErrorKind;
use clap::{CommandFactory, Parser, Subcommand, ValueEnum};

use crate::config::Flags;

/// The Nymeria terminal client.
#[derive(Clone, Debug, Parser, PartialEq, Eq)]
#[command(name = "nym", version, disable_help_subcommand = true)]
pub struct Args {
    /// Resume the most recently updated thread.
    #[arg(short = 'c', long = "continue", conflicts_with = "resume")]
    pub continue_last: bool,

    /// Resume a thread by id prefix or title.
    #[arg(short, long, value_name = "ID_OR_TITLE")]
    pub resume: Option<String>,

    /// Send one message, print the reply and exit. `-` reads the message
    /// from standard input.
    #[arg(short, long, value_name = "TEXT", allow_hyphen_values = true)]
    pub message: Option<String>,

    /// Output of a one-shot message.
    #[arg(long, value_enum, default_value_t = Format::Plain, requires = "message")]
    pub format: Format,

    /// Backend URL.
    #[arg(long, value_name = "URL", global = true)]
    pub api_url: Option<String>,

    /// Access token.
    #[arg(long, value_name = "TOKEN", global = true)]
    pub api_key: Option<String>,

    /// Act as this user (admin tokens only).
    #[arg(long, value_name = "ID", global = true)]
    pub user_id: Option<String>,

    /// Install root whose env files name the backend.
    #[arg(long, value_name = "DIR", global = true)]
    pub root: Option<PathBuf>,

    /// No spinner or other animation.
    #[arg(long)]
    pub no_animation: bool,

    /// ASCII glyphs only.
    #[arg(long)]
    pub ascii: bool,

    /// When to use color.
    #[arg(long, value_enum, default_value_t = Color::Auto, value_name = "WHEN")]
    pub color: Color,

    #[command(subcommand)]
    pub command: Option<Command>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Subcommand)]
pub enum Command {
    /// List the account's threads and exit.
    List,
    /// The scripted engine demo of milestone 0.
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

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Format {
    /// The reply text on standard output, everything else on standard error.
    #[default]
    Plain,
    /// One JSON object per line on standard output.
    Json,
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

    /// What the declarations cannot say: a subcommand takes no thread or
    /// message of its own, and one given before it must not be dropped
    /// without a word.
    fn checked(self) -> Result<Self, clap::Error> {
        let stray = [
            (self.continue_last, "--continue"),
            (self.resume.is_some(), "--resume"),
            (self.message.is_some(), "--message"),
        ]
        .into_iter()
        .find_map(|(given, flag)| given.then_some(flag));
        match (self.command, stray) {
            (Some(command), Some(flag)) => Err(Self::command().error(
                ErrorKind::ArgumentConflict,
                format!(
                    "the argument '{flag}' cannot be used with '{}'",
                    command.name()
                ),
            )),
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
        // The flags that mean something to a subcommand still pass.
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
        assert_eq!((args.format, args.color), (Format::Plain, Color::Auto));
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
        assert_eq!(args.format, Format::Json);
    }

    #[test]
    fn a_format_without_a_message_is_refused() {
        let error = parse(&["--format", "json"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::MissingRequiredArgument);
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
}
