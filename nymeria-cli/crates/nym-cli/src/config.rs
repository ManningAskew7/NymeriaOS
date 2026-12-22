//! Where the client connects and as whom: flags, the environment, the
//! install's env files, and the saved profile in `cli.json`; and the look
//! the user chose (colors, tool icon, status bars), saved in the same file.
//!
//! Everything here is a pure function of an [`Ambient`] (environment
//! variables and the home directory) and of files read from paths that the
//! caller passes in, so tests never touch the real home directory.
//!
//! The Python client shares `cli.json` with this one. Three rules follow
//! from how it treats the file and are kept here: the `version` field is
//! never changed, keys this client does not know are kept, and every write
//! reads the file again first.

use std::collections::BTreeMap;
use std::fmt;
use std::io::{self, Write as _};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use nym_core::text::one_line;
use nym_render::StatusBarLayout;
use serde_json::{Map, Value};

use crate::files::io_reason;
use crate::look::{Appearance, AppearanceEdit, STATUS_BAR_KEY};
use crate::nearby::same_place;
use crate::utc::Civil;

/// Token variables, in the order they are tried.
pub const TOKEN_VARS: [&str; 3] = [
    "NYMERIA_CLI_API_KEY",
    "NYMERIA_SERVICE_TOKEN",
    "NYMERIA_API_KEY",
];
pub(crate) const URL_VAR: &str = "NYMERIA_API_URL";
const PORT_VAR: &str = "API_PORT";

/// The only keys read from an install's env files. Nothing else in those
/// files is looked at, and nothing is put into the process environment.
const CONNECTION_KEYS: [&str; 5] = [
    URL_VAR,
    PORT_VAR,
    TOKEN_VARS[0],
    TOKEN_VARS[1],
    TOKEN_VARS[2],
];

/// Env files of an install root, in load order: a later file wins.
pub const ENV_FILENAMES: [&str; 3] = [".env", "config.env", ".env.docker"];

/// The directory in the user's home that holds `cli.json` and, by default,
/// the install.
const HOME_DIRECTORY: &str = ".nymeria";
pub(crate) const DEFAULT_PORT: &str = "8000";
const CONFIG_VERSION: u64 = 1;
const DEFAULT_PROFILE: &str = "default";
const DEFAULT_USER: &str = "default";

/// The process surroundings the resolution depends on.
#[derive(Clone, Debug, Default)]
pub struct Ambient {
    pub env: BTreeMap<String, String>,
    pub home: Option<PathBuf>,
}

impl Ambient {
    /// The real environment. Variables that are not valid Unicode are
    /// skipped: none of the ones read here can usefully hold such a value.
    pub fn from_process() -> Self {
        Self {
            env: std::env::vars_os()
                .filter_map(|(key, value)| {
                    Some((key.into_string().ok()?, value.into_string().ok()?))
                })
                .collect(),
            home: std::env::home_dir(),
        }
    }

    /// A variable's value, trimmed; blank counts as unset.
    pub fn var(&self, name: &str) -> Option<&str> {
        non_blank(self.env.get(name)?)
    }
}

fn non_blank(value: &str) -> Option<&str> {
    let value = value.trim();
    (!value.is_empty()).then_some(value)
}

/// What the command line supplied.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Flags {
    pub api_url: Option<String>,
    pub api_key: Option<String>,
    pub user_id: Option<String>,
    pub root: Option<PathBuf>,
}

/// Where a resolved value came from.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum Source {
    Flag(&'static str),
    Env(&'static str),
    EnvFile {
        var: &'static str,
        path: PathBuf,
    },
    Saved,
    /// The default address, on the port `API_PORT` gives: where that is set.
    Port(Box<Source>),
    /// Given to `/login` in this session.
    Login,
    /// Issued to this client by the install on this machine.
    Install,
    #[default]
    Default,
}

impl Source {
    /// A flag or the environment (shell or env file) chose this value, as
    /// opposed to a saved login or the built-in default.
    pub fn is_explicit(&self) -> bool {
        matches!(self, Self::Flag(_) | Self::Env(_) | Self::EnvFile { .. })
    }

    /// The source as a message puts it beside the value: `set by --api-url`,
    /// `from the saved login`.
    pub fn phrase(&self) -> String {
        match self {
            Self::Flag(_) | Self::Env(_) | Self::EnvFile { .. } | Self::Port(_) => {
                format!("set by {self}")
            }
            Self::Saved | Self::Login | Self::Install | Self::Default => format!("from {self}"),
        }
    }
}

/// The setting's name alone, which says what it is: a flag, a variable (with
/// its file, when one sets it), or the login.
impl fmt::Display for Source {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Flag(flag) => write!(f, "{flag}"),
            Self::Env(var) => write!(f, "{var}"),
            Self::EnvFile { var, path } => write!(f, "{var} in {}", path.display()),
            Self::Saved => f.write_str("the saved login"),
            Self::Port(set_in) => set_in.fmt(f),
            Self::Login => f.write_str("/login"),
            Self::Install => f.write_str("this install's sign-in"),
            Self::Default => f.write_str("the default"),
        }
    }
}

/// A value and where it came from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Sourced<T> {
    pub value: T,
    pub source: Source,
}

impl<T> Sourced<T> {
    pub const fn new(value: T, source: Source) -> Self {
        Self { value, source }
    }
}

/// Where a session's address and its token came from, for `/doctor api`:
/// never the token. No token: nothing to sign in with.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Origin {
    pub address: Source,
    pub token: Option<Source>,
}

/// The resolved connection.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Connection {
    /// Base URL without a trailing slash.
    pub api_url: Sourced<String>,
    pub token: Option<Sourced<String>>,
    pub user_id: Sourced<String>,
}

impl Connection {
    /// A flag or the environment supplied the URL or the token. Such a
    /// launch is taken at its word: no silent reconnect of a saved login
    /// and no local sign-in in its place.
    pub fn explicit(&self) -> bool {
        self.api_url.source.is_explicit()
            || self
                .token
                .as_ref()
                .is_some_and(|token| token.source.is_explicit())
    }

    pub fn origin(&self) -> Origin {
        Origin {
            address: self.api_url.source.clone(),
            token: self.token.as_ref().map(|token| token.source.clone()),
        }
    }
}

/// The install root: `--root`, else `NYMERIA_PROJECT_ROOT`, else
/// `~/.nymeria`, where a default install keeps its `config.env`. `None`
/// when none of them is known (no home directory).
pub fn install_root(flags: &Flags, ambient: &Ambient) -> Option<PathBuf> {
    if let Some(root) = &flags.root {
        return Some(root.clone());
    }
    if let Some(root) = ambient.var("NYMERIA_PROJECT_ROOT") {
        return Some(expand_tilde(root, ambient));
    }
    Some(ambient.home.as_ref()?.join(HOME_DIRECTORY))
}

/// The path of `cli.json`: `NYMERIA_CLI_CONFIG`, else `~/.nymeria/cli.json`.
pub fn cli_config_path(ambient: &Ambient) -> Option<PathBuf> {
    if let Some(path) = ambient.var("NYMERIA_CLI_CONFIG") {
        return Some(expand_tilde(path, ambient));
    }
    Some(ambient.home.as_ref()?.join(HOME_DIRECTORY).join("cli.json"))
}

fn expand_tilde(path: &str, ambient: &Ambient) -> PathBuf {
    match (path.strip_prefix('~'), &ambient.home) {
        (Some(""), Some(home)) => home.clone(),
        (Some(rest), Some(home)) if rest.starts_with(['/', '\\']) => home.join(&rest[1..]),
        _ => PathBuf::from(path),
    }
}

/// Connection keys found in an install's env files.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct EnvFiles {
    values: BTreeMap<&'static str, (String, PathBuf)>,
}

impl EnvFiles {
    /// Reads the connection keys from the root's env files. A missing or
    /// unreadable file is skipped. A later file wins; a blank value never
    /// replaces a set one.
    pub fn read(root: &Path) -> Self {
        let mut found = Self::default();
        for name in ENV_FILENAMES {
            let path = root.join(name);
            let Ok(text) = std::fs::read_to_string(&path) else {
                continue;
            };
            found.absorb(&text, &path);
        }
        found
    }

    fn absorb(&mut self, text: &str, path: &Path) {
        for (key, value) in parse_dotenv(text) {
            let Some(known) = CONNECTION_KEYS.iter().find(|known| **known == key) else {
                continue;
            };
            if let Some(value) = non_blank(&value) {
                self.values
                    .insert(known, (value.to_owned(), path.to_path_buf()));
            }
        }
    }

    fn get(&self, var: &'static str) -> Option<Sourced<String>> {
        let (value, path) = self.values.get(var)?;
        Some(Sourced::new(
            value.clone(),
            Source::EnvFile {
                var,
                path: path.clone(),
            },
        ))
    }
}

/// Parses dotenv text into its assignments, in order. Supported: comments,
/// an `export ` prefix, single-quoted values (literal), double-quoted
/// values (with `\n`, `\t`, `\r`, `\"`, `\\` escapes), and bare values (cut
/// at a ` #` comment, trimmed). A quoted value ends at its closing quote on
/// the same line. No `${VAR}` expansion: a connection key never needs it,
/// and expanding would mean reading the rest of the file as trusted input.
pub fn parse_dotenv(text: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        let line = line.strip_prefix("export ").map_or(line, str::trim_start);
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((key, rest)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        if key.is_empty()
            || !key
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '.')
        {
            continue;
        }
        out.push((key.to_owned(), dotenv_value(rest.trim_start())));
    }
    out
}

fn dotenv_value(rest: &str) -> String {
    if let Some(body) = rest.strip_prefix('\'') {
        return body.split('\'').next().unwrap_or_default().to_owned();
    }
    if let Some(body) = rest.strip_prefix('"') {
        let mut value = String::new();
        let mut chars = body.chars();
        while let Some(c) = chars.next() {
            match c {
                '"' => break,
                '\\' => match chars.next() {
                    Some('n') => value.push('\n'),
                    Some('t') => value.push('\t'),
                    Some('r') => value.push('\r'),
                    Some(other) => value.push(other),
                    None => value.push('\\'),
                },
                other => value.push(other),
            }
        }
        return value;
    }
    let bare = match rest.find(" #") {
        Some(at) => &rest[..at],
        None => rest,
    };
    bare.trim().to_owned()
}

/// One saved connection.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Profile {
    pub api_url: String,
    pub api_key: String,
    pub user_id: String,
}

/// What this client reads from `cli.json`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CliConfig {
    pub active_profile: Option<String>,
    pub profiles: BTreeMap<String, Profile>,
    /// `false` after a logout: do not sign in locally on launch.
    pub local_auto_login: bool,
}

impl CliConfig {
    /// The active profile, when the file names one that exists.
    pub fn active(&self) -> Option<&Profile> {
        self.profiles.get(self.active_profile.as_deref()?)
    }

    /// Loads the file. Unreadable, not JSON, not an object, or a version
    /// this client does not know: an empty config, exactly as the Python
    /// client reads it. The file is never modified by a load.
    pub fn load(path: &Path) -> Self {
        let empty = Self {
            local_auto_login: true,
            ..Self::default()
        };
        match read_document(path) {
            Ok(Some(document)) => Self::from_document(&document),
            Ok(None) | Err(_) => empty,
        }
    }

    fn from_document(document: &Map<String, Value>) -> Self {
        let mut profiles = BTreeMap::new();
        if let Some(Value::Object(raw)) = document.get("profiles") {
            for (name, item) in raw {
                let Some(api_url) = clean(item.get("api_url")) else {
                    continue;
                };
                profiles.insert(
                    name.clone(),
                    Profile {
                        api_url: api_url.trim_end_matches('/').to_owned(),
                        api_key: clean(item.get("api_key")).unwrap_or_default().to_owned(),
                        user_id: clean(item.get("user_id"))
                            .unwrap_or(DEFAULT_USER)
                            .to_owned(),
                    },
                );
            }
        }
        let active_profile = clean(document.get("active_profile"))
            .filter(|name| profiles.contains_key(*name))
            .map(str::to_owned);
        Self {
            active_profile,
            profiles,
            local_auto_login: document.get("local_auto_login") != Some(&Value::Bool(false)),
        }
    }
}

fn clean(value: Option<&Value>) -> Option<&str> {
    non_blank(value?.as_str()?)
}

/// Why `cli.json` could not be written.
#[derive(Debug)]
pub enum SaveError {
    /// The file exists but is not a version 1 config. It is left alone:
    /// overwriting it could destroy another client's logins.
    UnknownFormat(PathBuf),
    Io(PathBuf, io::Error),
}

impl fmt::Display for SaveError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::UnknownFormat(path) => write!(
                f,
                "{} is not in a format nym knows, so it was left unchanged",
                shown(path)
            ),
            Self::Io(path, error) => {
                write!(f, "could not write {}: {}", shown(path), io_reason(error))
            }
        }
    }
}

impl std::error::Error for SaveError {}

/// The path as a message names it: it is the user's text (a variable, or a
/// home directory).
fn shown(path: &Path) -> String {
    one_line(&path.display().to_string())
}

/// The file as a JSON object: `Ok(None)` when it does not exist, an error
/// when it exists but is not a version 1 config.
fn read_document(path: &Path) -> Result<Option<Map<String, Value>>, SaveError> {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(SaveError::Io(path.to_path_buf(), error)),
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(document))
            if document.get("version").and_then(Value::as_u64) == Some(CONFIG_VERSION) =>
        {
            Ok(Some(document))
        }
        _ => Err(SaveError::UnknownFormat(path.to_path_buf())),
    }
}

/// Saves `profile` as the active login and turns local sign-in back on
/// ([`update`]).
///
/// The file is read again first, so a login the other client saved in the
/// meantime survives, as does every key this client does not know (inside
/// the profile too). The write is atomic and the file is owner-only from
/// the moment it exists.
pub fn save_active_profile(path: &Path, profile: &Profile) -> Result<(), SaveError> {
    save_active_profile_at(path, profile, SystemTime::now())
}

fn save_active_profile_at(
    path: &Path,
    profile: &Profile,
    now: SystemTime,
) -> Result<(), SaveError> {
    update(path, |document| {
        let stamp = Value::from(Civil::of(now).iso());
        let profiles = document
            .entry("profiles")
            .or_insert_with(|| Value::Object(Map::new()));
        if !profiles.is_object() {
            *profiles = Value::Object(Map::new());
        }
        let Some(profiles) = profiles.as_object_mut() else {
            unreachable!("set to an object just above");
        };
        let entry = profiles
            .entry(DEFAULT_PROFILE)
            .or_insert_with(|| Value::Object(Map::new()));
        if !entry.is_object() {
            *entry = Value::Object(Map::new());
        }
        let Some(entry) = entry.as_object_mut() else {
            unreachable!("set to an object just above");
        };
        entry.insert(
            "api_url".into(),
            Value::from(profile.api_url.trim().trim_end_matches('/')),
        );
        entry.insert("api_key".into(), Value::from(profile.api_key.trim()));
        entry.insert(
            "user_id".into(),
            Value::from(non_blank(&profile.user_id).unwrap_or(DEFAULT_USER)),
        );
        if clean(entry.get("created_at")).is_none() {
            entry.insert("created_at".into(), stamp.clone());
        }
        entry.insert("updated_at".into(), stamp);

        document.insert("active_profile".into(), Value::from(DEFAULT_PROFILE));
        // Present only as `false`, after a logout. A fresh login clears it.
        document.remove("local_auto_login");
    })
}

/// `/logout`: removes the active login from `cli.json` as the Python
/// client's `remove_active_profile_token` does (the whole profile entry,
/// `active_profile` null, the other profiles kept) and turns local sign-in
/// off (`local_auto_login` false, as its `set_local_auto_login`), in one
/// write ([`update`]). Returns the login removed, `None` when no active one
/// was saved.
pub fn sign_out(path: &Path) -> Result<Option<Profile>, SaveError> {
    update(path, |document| {
        let removed = CliConfig::from_document(document).active().cloned();
        // The name as the login was found under: blanks around it trimmed.
        if let Some(name) = clean(document.get("active_profile")).map(str::to_owned)
            && let Some(Value::Object(profiles)) = document.get_mut("profiles")
        {
            profiles.remove(&name);
        }
        document.insert("active_profile".into(), Value::Null);
        document.insert("local_auto_login".into(), Value::Bool(false));
        removed
    })
}

/// The status bar layout in `cli.json`, read as the Python client's
/// `load_statusbar_layout` reads it ([`load_appearance`]).
pub fn load_status_bar(path: &Path) -> StatusBarLayout {
    load_appearance(path).layout
}

/// Saves `layout` as the `status_bar` section (the default layout removes
/// it), in the Python client's shape so both clients share it ([`update`]).
pub fn save_status_bar(path: &Path, layout: &StatusBarLayout) -> Result<(), SaveError> {
    update(path, |document| {
        replace_section(document, STATUS_BAR_KEY, layout.to_section());
    })
}

/// This client's own key in `cli.json`: what leaving during a turn does
/// without asking. The Python client never reads it, and every one of its
/// writers merges into the file it read, so the key survives them.
const LEAVE_KEY: &str = "nym_leave_during_turn";

/// What leaving during a turn does, once the user said so for good.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LeaveChoice {
    /// Leave; the turn goes on on the server.
    Running,
    /// Stop the turn first, then leave.
    Stop,
}

impl LeaveChoice {
    const fn word(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Stop => "stop",
        }
    }
}

/// The saved answer, if one was saved and this build knows it. The file is
/// never modified.
pub fn load_leave_choice(path: &Path) -> Option<LeaveChoice> {
    let document = read_object(path).ok()??;
    [LeaveChoice::Running, LeaveChoice::Stop]
        .into_iter()
        .find(|choice| document.get(LEAVE_KEY).and_then(Value::as_str) == Some(choice.word()))
}

/// Saves `choice` under this client's own key ([`update`]).
pub fn save_leave_choice(path: &Path, choice: LeaveChoice) -> Result<(), SaveError> {
    update(path, |document| {
        document.insert(
            LEAVE_KEY.to_owned(),
            Value::String(choice.word().to_owned()),
        );
    })
}

/// The look the user chose (colors, tool icon, status bars), read as the
/// Python client reads each part: from any JSON object, whatever its
/// `version`. A missing or unreadable file, or one that is not a JSON
/// object, is the default look. The file is never modified.
pub fn load_appearance(path: &Path) -> Appearance {
    match read_object(path) {
        Ok(Some(document)) => Appearance::from_document(&document),
        Ok(None) | Err(_) => Appearance::default(),
    }
}

/// Applies `edit` to the look as the file holds it now (the other client
/// may have changed it since launch), saves the one section the edit
/// changes ([`update`]), and returns the look as saved.
pub fn save_appearance(path: &Path, edit: &AppearanceEdit) -> Result<Appearance, SaveError> {
    update(path, |document| {
        let mut appearance = Appearance::from_document(document);
        edit.apply(&mut appearance);
        replace_section(document, edit.key(), appearance.section(edit.key()));
        appearance
    })
}

/// Rewrites `cli.json` through `edit`, which changes the file's object in
/// place. The file is read again first and every key `edit` leaves alone
/// is kept. A file without a `version` (the Python client's theme and
/// status bar savers write none) is version 1 from then on, so a login can
/// be saved into it later. A file of another version, or one that is not a
/// JSON object, is left alone and nothing is written. The write is atomic
/// and owner-only, as for a login.
pub(crate) fn update<T>(
    path: &Path,
    edit: impl FnOnce(&mut Map<String, Value>) -> T,
) -> Result<T, SaveError> {
    // One rewrite at a time in this process (`/logout` runs on its own
    // thread): two at once would each write back what they read, and the
    // later would undo the earlier.
    static REWRITING: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _alone = REWRITING
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let mut document = writable_document(path)?;
    let result = edit(&mut document);
    let mut text = serde_json::to_string_pretty(&sorted(Value::Object(document)))
        .map_err(|error| SaveError::Io(path.to_path_buf(), io::Error::other(error)))?;
    text.push('\n');
    #[cfg(unix)]
    close_home(path);
    write_private(path, text.as_bytes())
        .map_err(|error| SaveError::Io(path.to_path_buf(), error))?;
    Ok(result)
}

/// Makes the `.nymeria` directory `path` is in its owner's alone (0700), as
/// the Python client does whenever it writes a login. A `.nymeria` that is
/// a symbolic link has the directory it names closed; a file that is one
/// leaves the directory of its target alone. A directory of any other name
/// is one the user chose (`NYMERIA_CLI_CONFIG`) and keeps its mode (D193).
/// Failing is no reason not to save: the file itself is always private.
#[cfg(unix)]
fn close_home(path: &Path) {
    use std::os::unix::fs::PermissionsExt as _;
    let Some(home) = path.parent().filter(|parent| {
        parent
            .file_name()
            .is_some_and(|name| name == HOME_DIRECTORY)
    }) else {
        return;
    };
    if let Ok(found) = std::fs::metadata(home)
        && found.permissions().mode() & 0o777 != 0o700
    {
        let _ = std::fs::set_permissions(home, std::fs::Permissions::from_mode(0o700));
    }
}

/// Whether [`update`] would rewrite the file as it is now: an error says
/// why not. Nothing is written.
pub fn check_writable(path: &Path) -> Result<(), SaveError> {
    writable_document(path).map(drop)
}

/// The file's object as [`update`] starts from it: missing is empty, no
/// `version` is version 1 from now on, another version is refused.
fn writable_document(path: &Path) -> Result<Map<String, Value>, SaveError> {
    let mut document = read_object(path)?.unwrap_or_default();
    match document.get("version") {
        None => {
            document.insert("version".into(), Value::from(CONFIG_VERSION));
        }
        Some(version) if version.as_u64() == Some(CONFIG_VERSION) => {}
        Some(_) => return Err(SaveError::UnknownFormat(path.to_path_buf())),
    }
    Ok(document)
}

/// Sets `key` to `section`, or removes it for `None`.
fn replace_section(document: &mut Map<String, Value>, key: &str, section: Option<Value>) {
    match section {
        Some(section) => {
            document.insert(key.to_owned(), section);
        }
        None => {
            document.remove(key);
        }
    }
}

/// The file as a JSON object of any version: `Ok(None)` when it does not
/// exist, an error when it is unreadable or not a JSON object.
fn read_object(path: &Path) -> Result<Option<Map<String, Value>>, SaveError> {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(SaveError::Io(path.to_path_buf(), error)),
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(document)) => Ok(Some(document)),
        _ => Err(SaveError::UnknownFormat(path.to_path_buf())),
    }
}

/// The value with every object's keys in sorted order, which is how the
/// Python client writes the file. Stated here, not left to the JSON
/// library: its map keeps insertion order when another crate turns that
/// feature on.
pub(crate) fn sorted(value: Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut entries: Vec<(String, Value)> = map.into_iter().collect();
            entries.sort_by(|a, b| a.0.cmp(&b.0));
            Value::Object(
                entries
                    .into_iter()
                    .map(|(key, value)| (key, sorted(value)))
                    .collect(),
            )
        }
        Value::Array(items) => Value::Array(items.into_iter().map(sorted).collect()),
        other => other,
    }
}

/// Writes `bytes` to `path` through a temporary file in the same
/// directory, then renames it into place. The temporary file is created
/// owner-only, so the token is never readable by others, not even briefly.
/// A directory this call creates is owner-only too; an existing one keeps
/// its permissions. A `path` that is a symbolic link stays one: the file it
/// names is replaced, as the Python client's write in place changes it.
pub(crate) fn write_private(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let path = &link_target(path)?;
    let parent = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    if !parent.exists() {
        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
        builder.create(parent)?;
    }
    let name = path
        .file_name()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "not a file path"))?;
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    // A name no other write has: another thread may be writing beside it,
    // and a file a crash left behind is never taken over.
    let mut opened = None;
    for attempt in 0..100_u32 {
        let mut temp_name = std::ffi::OsString::from(".");
        temp_name.push(name);
        temp_name.push(format!(".{}-{attempt}.tmp", std::process::id()));
        let temp = parent.join(temp_name);
        match options.open(&temp) {
            Ok(file) => {
                opened = Some((file, temp));
                break;
            }
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error),
        }
    }
    let (mut file, temp) = opened.ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::AlreadyExists,
            "no free temporary name beside it",
        )
    })?;
    let result = (|| {
        file.write_all(bytes)?;
        file.sync_all()?;
        std::fs::rename(&temp, path)
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(&temp);
    }
    result
}

/// The file `path` names once every symbolic link is followed; `path`
/// itself when it is no link or does not exist.
fn link_target(path: &Path) -> io::Result<PathBuf> {
    let mut path = path.to_path_buf();
    // The kernel's own limit on links in one lookup.
    for _ in 0..40 {
        match std::fs::symlink_metadata(&path) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                let target = std::fs::read_link(&path)?;
                path = match path.parent() {
                    Some(parent) if target.is_relative() => parent.join(target),
                    _ => target,
                };
            }
            _ => return Ok(path),
        }
    }
    Err(io::Error::other("too many levels of symbolic links"))
}

/// A connection variable: from the shell, else from an install env file.
pub(crate) fn from_env(
    ambient: &Ambient,
    env_files: &EnvFiles,
    var: &'static str,
) -> Option<Sourced<String>> {
    ambient
        .var(var)
        .map(|value| Sourced::new(value.to_owned(), Source::Env(var)))
        .or_else(|| env_files.get(var))
}

/// The port the install says its backend listens on, when it says one that
/// is a number.
pub(crate) fn api_port(ambient: &Ambient, env_files: &EnvFiles) -> Option<Sourced<String>> {
    from_env(ambient, env_files, PORT_VAR).filter(|port| is_port(&port.value))
}

/// Whether a port setting is a number: anything else would put its own text
/// into an address.
pub(crate) fn is_port(text: &str) -> bool {
    text.bytes().all(|b| b.is_ascii_digit())
}

/// Resolves the connection. First non-blank wins, per value:
///
/// - URL: `--api-url`, `NYMERIA_API_URL`, the saved login, then
///   `http://localhost:<API_PORT>` (8000 when `API_PORT` is not a number).
/// - Token: `--api-key`, the first set of [`TOKEN_VARS`], the saved login.
/// - User: `--user-id`, the saved login, `default`.
///
/// A variable set in the shell wins over the same variable in an install
/// env file (deviation D44: the Python client lets the file win).
///
/// The saved token goes with the saved login's own spelling of the address,
/// when another was given for that place: `localhost` may lead to another
/// program than the `127.0.0.1` it was saved for (D101).
pub fn resolve(
    flags: &Flags,
    ambient: &Ambient,
    env_files: &EnvFiles,
    saved: Option<&Profile>,
) -> Connection {
    let from_env = |var: &'static str| from_env(ambient, env_files, var);
    let flag = |value: &Option<String>, name: &'static str| {
        non_blank(value.as_deref()?).map(|value| Sourced::new(value.to_owned(), Source::Flag(name)))
    };

    let mut api_url = flag(&flags.api_url, "--api-url")
        .or_else(|| from_env(URL_VAR))
        .or_else(|| saved.map(|profile| Sourced::new(profile.api_url.clone(), Source::Saved)))
        .unwrap_or_else(|| {
            let (port, source) = api_port(ambient, env_files).map_or_else(
                || (DEFAULT_PORT.to_owned(), Source::Default),
                |port| (port.value, Source::Port(Box::new(port.source))),
            );
            Sourced::new(format!("http://localhost:{port}"), source)
        });
    api_url.value = api_url.value.trim_end_matches('/').to_owned();

    let token = flag(&flags.api_key, "--api-key")
        .or_else(|| TOKEN_VARS.into_iter().find_map(from_env))
        .or_else(|| {
            let key = non_blank(&saved?.api_key)?;
            Some(Sourced::new(key.to_owned(), Source::Saved))
        });

    if let Some(saved) = saved
        && token
            .as_ref()
            .is_some_and(|token| token.source == Source::Saved)
        && same_place(&saved.api_url, &api_url.value)
    {
        api_url.value.clone_from(&saved.api_url);
    }

    let user_id = flag(&flags.user_id, "--user-id")
        .or_else(|| saved.map(|profile| Sourced::new(profile.user_id.clone(), Source::Saved)))
        .unwrap_or_else(|| Sourced::new(DEFAULT_USER.to_owned(), Source::Default));

    Connection {
        api_url,
        token,
        user_id,
    }
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, UNIX_EPOCH};

    use super::*;

    /// A fresh directory under the system temp dir, removed on drop.
    struct TempDir(crate::test_dir::TestDir);

    impl TempDir {
        fn new(label: &str) -> Self {
            Self(crate::test_dir::TestDir::new(&format!("config-{label}")))
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    fn ambient(pairs: &[(&str, &str)]) -> Ambient {
        Ambient {
            env: pairs
                .iter()
                .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
                .collect(),
            home: Some(PathBuf::from("/home/someone")),
        }
    }

    fn saved() -> Profile {
        Profile {
            api_url: "https://saved.example".into(),
            api_key: "nym_saved".into(),
            user_id: "sam".into(),
        }
    }

    fn files(dir: &TempDir, name: &str, text: &str) -> EnvFiles {
        std::fs::write(dir.path().join(name), text).expect("write env file");
        EnvFiles::read(dir.path())
    }

    // K1: precedence, one rung at a time, each value naming its source.

    #[test]
    fn nothing_set_gives_the_local_default_and_no_token() {
        let got = resolve(&Flags::default(), &ambient(&[]), &EnvFiles::default(), None);
        assert_eq!(got.api_url.value, "http://localhost:8000");
        assert_eq!(got.api_url.source, Source::Default);
        assert_eq!(got.token, None);
        assert_eq!(got.user_id.value, "default");
        assert!(!got.explicit());
    }

    #[test]
    fn the_default_url_uses_the_installs_port() {
        let dir = TempDir::new("port");
        let env_files = files(&dir, "config.env", "API_PORT=8010\n");
        let got = resolve(&Flags::default(), &ambient(&[]), &env_files, None);
        assert_eq!(got.api_url.value, "http://localhost:8010");
        // Where the port is set, so an error or `/doctor api` names it.
        assert_eq!(
            got.api_url.source.to_string(),
            format!("API_PORT in {}", dir.path().join("config.env").display())
        );
        assert!(!got.explicit(), "a port is not an explicit URL");
    }

    #[test]
    fn a_port_that_is_not_a_number_is_ignored() {
        let got = resolve(
            &Flags::default(),
            &ambient(&[("API_PORT", "80a0")]),
            &EnvFiles::default(),
            None,
        );
        assert_eq!(got.api_url.value, "http://localhost:8000");
    }

    #[test]
    fn a_saved_login_beats_the_default_and_is_not_explicit() {
        let dir = TempDir::new("saved");
        let env_files = files(&dir, "config.env", "API_PORT=8010\n");
        let profile = saved();
        let got = resolve(&Flags::default(), &ambient(&[]), &env_files, Some(&profile));
        assert_eq!(
            got.api_url,
            Sourced::new("https://saved.example".into(), Source::Saved)
        );
        assert_eq!(
            got.token,
            Some(Sourced::new("nym_saved".into(), Source::Saved))
        );
        assert_eq!(got.user_id, Sourced::new("sam".into(), Source::Saved));
        assert!(!got.explicit());
    }

    #[test]
    fn an_env_file_beats_the_saved_login_and_names_its_file() {
        let dir = TempDir::new("envfile");
        let env_files = files(
            &dir,
            ".env.docker",
            "NYMERIA_API_URL=http://stack:8000/\nNYMERIA_SERVICE_TOKEN=nym_service\n",
        );
        let profile = saved();
        let got = resolve(&Flags::default(), &ambient(&[]), &env_files, Some(&profile));
        assert_eq!(got.api_url.value, "http://stack:8000");
        let path = dir.path().join(".env.docker");
        assert_eq!(
            got.api_url.source,
            Source::EnvFile {
                var: "NYMERIA_API_URL",
                path: path.clone()
            }
        );
        let token = got.token.clone().expect("token");
        assert_eq!(token.value, "nym_service");
        assert_eq!(
            token.source.to_string(),
            format!("NYMERIA_SERVICE_TOKEN in {}", path.display())
        );
        assert!(got.explicit());
        assert_eq!(got.user_id.value, "sam", "the saved user still applies");
    }

    #[test]
    fn the_shell_beats_an_env_file() {
        let dir = TempDir::new("shell");
        let env_files = files(
            &dir,
            "config.env",
            "NYMERIA_API_URL=http://file:1\nNYMERIA_API_KEY=nym_file\n",
        );
        let got = resolve(
            &Flags::default(),
            &ambient(&[
                ("NYMERIA_API_URL", "http://shell:2"),
                ("NYMERIA_API_KEY", "nym_shell"),
            ]),
            &env_files,
            None,
        );
        assert_eq!(
            got.api_url,
            Sourced::new("http://shell:2".into(), Source::Env("NYMERIA_API_URL"))
        );
        assert_eq!(
            got.token,
            Some(Sourced::new(
                "nym_shell".into(),
                Source::Env("NYMERIA_API_KEY")
            ))
        );
    }

    #[test]
    fn token_variables_are_tried_in_order_across_shell_and_files() {
        let dir = TempDir::new("order");
        // The file holds the first-priority variable, the shell the last.
        let env_files = files(&dir, ".env", "NYMERIA_CLI_API_KEY=nym_cli\n");
        let got = resolve(
            &Flags::default(),
            &ambient(&[
                ("NYMERIA_API_KEY", "nym_api"),
                ("NYMERIA_SERVICE_TOKEN", "nym_service"),
            ]),
            &env_files,
            None,
        );
        assert_eq!(got.token.expect("token").value, "nym_cli");

        let got = resolve(
            &Flags::default(),
            &ambient(&[
                ("NYMERIA_API_KEY", "nym_api"),
                ("NYMERIA_SERVICE_TOKEN", "nym_service"),
            ]),
            &EnvFiles::default(),
            None,
        );
        assert_eq!(got.token.expect("token").value, "nym_service");
    }

    #[test]
    fn flags_beat_everything() {
        let flags = Flags {
            api_url: Some(" https://flag.example/// ".into()),
            api_key: Some("nym_flag".into()),
            user_id: Some("default".into()),
            root: None,
        };
        let profile = saved();
        let got = resolve(
            &flags,
            &ambient(&[
                ("NYMERIA_API_URL", "http://shell:2"),
                ("NYMERIA_CLI_API_KEY", "nym_shell"),
            ]),
            &EnvFiles::default(),
            Some(&profile),
        );
        assert_eq!(
            got.api_url,
            Sourced::new("https://flag.example".into(), Source::Flag("--api-url"))
        );
        assert_eq!(got.token.expect("token").source, Source::Flag("--api-key"));
        assert_eq!(
            got.user_id,
            Sourced::new("default".into(), Source::Flag("--user-id")),
            "an explicit default user is still the user's choice"
        );
    }

    #[test]
    fn the_saved_token_keeps_the_address_to_its_own_spelling() {
        // D101: `localhost` and `127.0.0.1` are one address, and may be two
        // programs.
        let (saved_at, given) = ("http://127.0.0.1:8000", "http://localhost:8000");
        let profile = Profile {
            api_url: saved_at.into(),
            ..saved()
        };
        let at = |url: &str, token: Option<&str>| {
            let flags = Flags {
                api_url: Some(url.into()),
                api_key: token.map(str::to_owned),
                ..Flags::default()
            };
            resolve(&flags, &ambient(&[]), &EnvFiles::default(), Some(&profile)).api_url
        };
        let flag = |url: &str| Sourced::new(url.to_owned(), Source::Flag("--api-url"));
        assert_eq!(at(given, None), flag(saved_at), "still the flag's choice");
        // Any other token goes where it was told to, and so does this one
        // for another place (the parity matrix's CN04).
        assert_eq!(at(given, Some("nym_flag")), flag(given));
        assert_eq!(
            at("http://localhost:8010", None),
            flag("http://localhost:8010")
        );
    }

    #[test]
    fn blank_values_count_as_unset() {
        let flags = Flags {
            api_url: Some("  ".into()),
            api_key: Some(String::new()),
            ..Flags::default()
        };
        let profile = Profile {
            api_key: "  ".into(),
            ..saved()
        };
        let got = resolve(
            &flags,
            &ambient(&[("NYMERIA_API_URL", " "), ("NYMERIA_CLI_API_KEY", "")]),
            &EnvFiles::default(),
            Some(&profile),
        );
        assert_eq!(got.api_url.source, Source::Saved);
        assert_eq!(got.token, None, "a saved login without a token gives none");
    }

    // K3: env files.

    #[test]
    fn only_connection_keys_are_taken_from_env_files() {
        let dir = TempDir::new("keys");
        let env_files = files(
            &dir,
            "config.env",
            "OPENAI_API_KEY=sk-secret\nPOSTGRES_PASSWORD=hunter2\nAPI_PORT=8010\n",
        );
        let kept: Vec<_> = env_files.values.keys().copied().collect();
        assert_eq!(kept, ["API_PORT"]);
        assert!(!format!("{env_files:?}").contains("sk-secret"));
        assert!(!format!("{env_files:?}").contains("hunter2"));
    }

    #[test]
    fn a_later_env_file_wins_and_a_blank_never_replaces_a_value() {
        let dir = TempDir::new("later");
        std::fs::write(
            dir.path().join(".env"),
            "API_PORT=1111\nNYMERIA_API_KEY=nym_a\n",
        )
        .unwrap();
        std::fs::write(
            dir.path().join("config.env"),
            "API_PORT=2222\nNYMERIA_API_KEY=\n",
        )
        .unwrap();
        let env_files = EnvFiles::read(dir.path());
        assert_eq!(env_files.get("API_PORT").unwrap().value, "2222");
        assert_eq!(env_files.get("NYMERIA_API_KEY").unwrap().value, "nym_a");
    }

    #[test]
    fn a_root_without_env_files_reads_nothing() {
        let dir = TempDir::new("empty");
        assert_eq!(EnvFiles::read(dir.path()), EnvFiles::default());
        assert_eq!(
            EnvFiles::read(&dir.path().join("missing")),
            EnvFiles::default()
        );
    }

    #[test]
    fn dotenv_grammar() {
        let text = concat!(
            "# a comment\n",
            "\n",
            "PLAIN=value\n",
            "  SPACED = padded value  \n",
            "export EXPORTED=yes\n",
            "COMMENTED=keep # drop\n",
            "HASH=a#b\n",
            "SINGLE='lit # $X \\n'\n",
            "DOUBLE=\"a \\\"b\\\" \\n c\" # tail\n",
            "EMPTY=\n",
            "no equals sign\n",
            "=novalue\n",
            "BAD KEY=x\n",
            "URL=http://host:1/path?a=b\n",
        );
        let got = parse_dotenv(text);
        let want = [
            ("PLAIN", "value"),
            ("SPACED", "padded value"),
            ("EXPORTED", "yes"),
            ("COMMENTED", "keep"),
            ("HASH", "a#b"),
            ("SINGLE", "lit # $X \\n"),
            ("DOUBLE", "a \"b\" \n c"),
            ("EMPTY", ""),
            ("URL", "http://host:1/path?a=b"),
        ];
        let got: Vec<(&str, &str)> = got.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        assert_eq!(got, want);
    }

    #[test]
    fn crlf_env_files_parse_the_same() {
        assert_eq!(
            parse_dotenv("API_PORT=8010\r\nNYMERIA_API_KEY=\"k\"\r\n"),
            [
                ("API_PORT".to_owned(), "8010".to_owned()),
                ("NYMERIA_API_KEY".to_owned(), "k".to_owned())
            ]
        );
    }

    // Roots and paths.

    #[test]
    fn install_root_order() {
        let flags = Flags {
            root: Some("/flag/root".into()),
            ..Flags::default()
        };
        let env = ambient(&[("NYMERIA_PROJECT_ROOT", "~/install")]);
        assert_eq!(install_root(&flags, &env), Some("/flag/root".into()));
        assert_eq!(
            install_root(&Flags::default(), &env),
            Some("/home/someone/install".into())
        );
        assert_eq!(
            install_root(&Flags::default(), &ambient(&[])),
            Some("/home/someone/.nymeria".into())
        );
        let homeless = Ambient::default();
        assert_eq!(install_root(&Flags::default(), &homeless), None);
    }

    #[test]
    fn cli_config_path_order() {
        assert_eq!(
            cli_config_path(&ambient(&[("NYMERIA_CLI_CONFIG", "~/x/cli.json")])),
            Some("/home/someone/x/cli.json".into())
        );
        assert_eq!(
            cli_config_path(&ambient(&[("NYMERIA_CLI_CONFIG", "/abs/cli.json")])),
            Some("/abs/cli.json".into())
        );
        assert_eq!(
            cli_config_path(&ambient(&[])),
            Some("/home/someone/.nymeria/cli.json".into())
        );
        assert_eq!(
            cli_config_path(&ambient(&[("NYMERIA_CLI_CONFIG", "~other/cli.json")])),
            Some("~other/cli.json".into()),
            "another user's home is not expanded"
        );
        assert_eq!(cli_config_path(&Ambient::default()), None);
    }

    // K2: cli.json.

    const PYTHON_WRITTEN: &str = r##"{
  "active_profile": "default",
  "profiles": {
    "default": {
      "api_key": "nym_old",
      "api_url": "http://localhost:8010/",
      "created_at": "2026-07-24T01:02:03+00:00",
      "updated_at": "2026-07-24T01:02:03+00:00",
      "user_id": "default",
      "written_by_a_newer_client": {"keep": true}
    },
    "work": {
      "api_key": "",
      "api_url": "https://work.example",
      "future_field": [1, 2]
    },
    "broken": {"api_key": "nym_x"}
  },
  "status_bar": {"top": ["model", "context"]},
  "theme": {"accent": "#88c0d0"},
  "version": 1
}
"##;

    #[test]
    fn load_reads_what_the_python_client_wrote() {
        let dir = TempDir::new("load");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_WRITTEN).unwrap();
        let config = CliConfig::load(&path);
        assert_eq!(config.active_profile.as_deref(), Some("default"));
        assert_eq!(
            config.active(),
            Some(&Profile {
                api_url: "http://localhost:8010".into(),
                api_key: "nym_old".into(),
                user_id: "default".into(),
            })
        );
        assert_eq!(config.profiles["work"].user_id, "default");
        assert!(
            !config.profiles.contains_key("broken"),
            "no URL, no profile"
        );
        assert!(config.local_auto_login);
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            PYTHON_WRITTEN,
            "a load never writes"
        );
    }

    #[test]
    fn load_recovers_to_empty() {
        let dir = TempDir::new("recover");
        let path = dir.path().join("cli.json");
        for text in [
            "not json",
            "[1]",
            r#"{"version": 2, "active_profile": "default", "profiles": {"default": {"api_url": "http://x"}}}"#,
        ] {
            std::fs::write(&path, text).unwrap();
            let config = CliConfig::load(&path);
            assert_eq!(config.active(), None, "{text}");
            assert!(config.profiles.is_empty(), "{text}");
            assert!(config.local_auto_login, "{text}");
        }
        assert_eq!(
            CliConfig::load(&dir.path().join("missing.json")).active(),
            None
        );
    }

    #[test]
    fn an_active_profile_that_does_not_exist_is_none() {
        let dir = TempDir::new("dangling");
        let path = dir.path().join("cli.json");
        std::fs::write(
            &path,
            r#"{"version": 1, "active_profile": "gone", "profiles": {}, "local_auto_login": false}"#,
        )
        .unwrap();
        let config = CliConfig::load(&path);
        assert_eq!(config.active_profile, None);
        assert!(!config.local_auto_login);
    }

    fn new_profile() -> Profile {
        Profile {
            api_url: " http://localhost:8010/ ".into(),
            api_key: " nym_new ".into(),
            user_id: String::new(),
        }
    }

    #[test]
    fn save_keeps_everything_it_does_not_own() {
        let dir = TempDir::new("save");
        let path = dir.path().join("cli.json");
        std::fs::write(
            &path,
            PYTHON_WRITTEN.replace(
                "\"version\": 1",
                "\"local_auto_login\": false, \"version\": 1",
            ),
        )
        .unwrap();
        let now = UNIX_EPOCH + Duration::from_secs(1_797_664_800); // 2026-12-19T07:20:00Z
        save_active_profile_at(&path, &new_profile(), now).unwrap();

        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(written["version"], 1);
        assert_eq!(written["theme"]["accent"], "#88c0d0");
        assert_eq!(written["status_bar"]["top"][1], "context");
        assert_eq!(written["profiles"]["work"]["future_field"][1], 2);
        assert_eq!(written["profiles"]["broken"]["api_key"], "nym_x");
        assert_eq!(written["active_profile"], "default");
        assert!(
            written.get("local_auto_login").is_none(),
            "a login re-enables it"
        );
        let default = &written["profiles"]["default"];
        assert_eq!(default["api_url"], "http://localhost:8010");
        assert_eq!(default["api_key"], "nym_new");
        assert_eq!(default["user_id"], "default");
        assert_eq!(default["created_at"], "2026-07-24T01:02:03+00:00", "kept");
        assert_eq!(default["written_by_a_newer_client"]["keep"], true);
        assert_eq!(default["updated_at"], "2026-12-19T07:20:00+00:00");

        // The Python client reads the result as the same login.
        let config = CliConfig::load(&path);
        assert_eq!(config.active().unwrap().api_key, "nym_new");
        assert!(config.local_auto_login);
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(text.ends_with("}\n"));
        assert!(
            text.starts_with("{\n  \"active_profile\""),
            "sorted keys, two-space indent"
        );
        let at = |needle: &str| {
            text.find(needle)
                .unwrap_or_else(|| panic!("{needle} missing"))
        };
        assert!(at("\"profiles\"") < at("\"status_bar\""));
        assert!(at("\"theme\"") < at("\"version\""));
        assert!(
            at("\"api_key\": \"nym_new\"") < at("\"api_url\": \"http://localhost:8010\""),
            "keys inside a profile are sorted too"
        );
    }

    #[test]
    fn save_creates_a_private_file_and_directory() {
        let dir = TempDir::new("create");
        let path = dir.path().join("nested").join("cli.json");
        save_active_profile(&path, &new_profile()).unwrap();
        let config = CliConfig::load(&path);
        assert_eq!(config.active().unwrap().api_url, "http://localhost:8010");
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(written["version"], 1);
        assert_eq!(
            written["profiles"]["default"]["created_at"],
            written["profiles"]["default"]["updated_at"]
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt as _;
            let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode(&path), 0o600);
            assert_eq!(mode(path.parent().unwrap()), 0o700);
        }
        // A fresh file is written with sorted keys, whatever order the
        // writer filled them in.
        let text = std::fs::read_to_string(&path).unwrap();
        let keys: Vec<&str> = text
            .lines()
            .filter_map(|line| line.trim_start().strip_prefix('"')?.split('"').next())
            .collect();
        assert_eq!(
            keys,
            [
                "active_profile",
                "profiles",
                "default",
                "api_key",
                "api_url",
                "created_at",
                "updated_at",
                "user_id",
                "version"
            ]
        );
        let leftovers: Vec<_> = std::fs::read_dir(path.parent().unwrap())
            .unwrap()
            .map(|entry| entry.unwrap().file_name())
            .collect();
        assert_eq!(leftovers, ["cli.json"], "no temporary file is left");
    }

    #[cfg(unix)]
    #[test]
    fn save_replaces_a_wider_file_with_a_private_one() {
        use std::os::unix::fs::PermissionsExt as _;
        let dir = TempDir::new("mode");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_WRITTEN).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        save_active_profile(&path, &new_profile()).unwrap();
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }

    /// FL10: every write of the file closes the `.nymeria` it is in. The
    /// Python client closes it when it writes a login, and at no other.
    #[cfg(unix)]
    #[test]
    fn every_write_closes_the_nymeria_directory_and_no_other() {
        use std::os::unix::fs::{PermissionsExt as _, symlink};
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
        let open = |p: &Path| {
            std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o755)).unwrap();
        };
        let dir = TempDir::new("close-home");

        // A directory another program made open is closed by a login, and
        // again by a logout and a change of the look.
        let home = dir.path().join(".nymeria");
        std::fs::create_dir(&home).unwrap();
        let path = home.join("cli.json");
        open(&home);
        save_active_profile(&path, &new_profile()).unwrap();
        assert_eq!(mode(&home), 0o700, "after a login");
        open(&home);
        save_leave_choice(&path, LeaveChoice::Stop).unwrap();
        assert_eq!(mode(&home), 0o700, "after another write");
        open(&home);
        sign_out(&path).unwrap();
        assert_eq!(mode(&home), 0o700, "after a logout");

        // A link: the directory it names is closed, and the link stays.
        let moved = dir.path().join("moved");
        std::fs::rename(&home, &moved).unwrap();
        symlink(&moved, &home).unwrap();
        open(&moved);
        save_active_profile(&path, &new_profile()).unwrap();
        assert_eq!(mode(&moved), 0o700, "the linked directory");
        assert!(std::fs::symlink_metadata(&home).unwrap().is_symlink());

        // A linked file: its own `.nymeria` is closed, not the directory
        // the file lies in.
        let dotfiles = dir.path().join("dotfiles");
        std::fs::create_dir(&dotfiles).unwrap();
        std::fs::rename(moved.join("cli.json"), dotfiles.join("cli.json")).unwrap();
        symlink(dotfiles.join("cli.json"), moved.join("cli.json")).unwrap();
        open(&moved);
        open(&dotfiles);
        save_active_profile(&path, &new_profile()).unwrap();
        assert_eq!((mode(&moved), mode(&dotfiles)), (0o700, 0o755));

        // A directory of the user's choice keeps its mode: closing it is
        // not this client's to do (`NYMERIA_CLI_CONFIG` may name a file in
        // the home directory itself).
        let chosen = dotfiles.join("nymeria.json");
        save_active_profile(&chosen, &new_profile()).unwrap();
        assert_eq!(mode(&dotfiles), 0o755);
        assert_eq!(mode(&chosen), 0o600);
    }

    #[test]
    fn save_refuses_a_file_it_does_not_understand() {
        let dir = TempDir::new("refuse");
        let path = dir.path().join("cli.json");
        for text in ["not json", r#"{"version": 2, "profiles": {"x": 1}}"#, "[]"] {
            std::fs::write(&path, text).unwrap();
            let error = save_active_profile(&path, &new_profile()).unwrap_err();
            assert!(matches!(error, SaveError::UnknownFormat(_)), "{text}");
            assert_eq!(
                std::fs::read_to_string(&path).unwrap(),
                text,
                "left unchanged"
            );
            assert!(!error.to_string().contains("nym_new"));
        }
    }

    #[test]
    fn a_login_saves_into_a_file_the_python_look_savers_wrote_without_a_version() {
        let dir = TempDir::new("versionless");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, r##"{"theme": {"accent": "#88c0d0"}}"##).unwrap();
        save_active_profile(&path, &new_profile()).expect("saved");
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(written["version"], 1);
        assert_eq!(written["theme"]["accent"], "#88c0d0");
        let saved = CliConfig::load(&path).active().cloned().expect("the login");
        assert_eq!(saved.api_key, "nym_new");
    }

    #[test]
    fn sign_out_removes_the_active_login_and_local_sign_in_and_keeps_the_rest() {
        // O1, O3.
        let dir = TempDir::new("sign-out");
        let path = dir.path().join("cli.json");
        std::fs::write(
            &path,
            r##"{"version": 1, "active_profile": "work", "profiles": {"work": {"api_url": "https://w.example", "api_key": "nym_work", "user_id": "sam"}, "home": {"api_url": "http://localhost:8000", "api_key": "nym_home"}}, "theme": {"accent": "#88c0d0"}}"##,
        )
        .unwrap();
        let removed = sign_out(&path).expect("written").expect("the active login");
        assert_eq!(
            (removed.api_url.as_str(), removed.user_id.as_str()),
            ("https://w.example", "sam")
        );
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(!text.contains("nym_work"), "{text}");
        let written: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(
            written,
            serde_json::json!({
                "active_profile": null,
                "local_auto_login": false,
                "profiles": {"home": {"api_url": "http://localhost:8000", "api_key": "nym_home"}},
                "theme": {"accent": "#88c0d0"},
                "version": 1,
            })
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt as _;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
        let config = CliConfig::load(&path);
        assert_eq!(config.active(), None);
        assert!(!config.local_auto_login, "the next launch does not sign in");
        assert_eq!(sign_out(&path).expect("written"), None, "nothing active");
        // A login turns local sign-in back on.
        save_active_profile(&path, &new_profile()).unwrap();
        assert!(CliConfig::load(&path).local_auto_login);
        // A file this client does not understand is left as it is.
        for text in ["not json", r#"{"version": 2, "active_profile": "x"}"#] {
            std::fs::write(&path, text).unwrap();
            assert!(matches!(sign_out(&path), Err(SaveError::UnknownFormat(_))));
            assert_eq!(std::fs::read_to_string(&path).unwrap(), text);
        }
    }

    #[test]
    fn sign_out_removes_the_login_it_names_when_the_active_name_is_padded() {
        // O1: the active name is read trimmed, as the Python client's
        // `remove_active_profile_token` pops it.
        let dir = TempDir::new("sign-out-padded");
        let path = dir.path().join("cli.json");
        std::fs::write(
            &path,
            r#"{"version": 1, "active_profile": " work ", "profiles": {"work": {"api_url": "https://w.example", "api_key": "nym_work"}}}"#,
        )
        .unwrap();
        let removed = sign_out(&path).expect("written").expect("the active login");
        assert_eq!(removed.api_url, "https://w.example");
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(
            !text.contains("nym_work"),
            "the login said removed is gone: {text}"
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_linked_file_stays_a_link_and_its_target_is_written() {
        // A `cli.json` kept elsewhere (dotfiles) and linked in.
        let dir = TempDir::new("linked");
        let dotfiles = dir.path().join("dotfiles");
        std::fs::create_dir(&dotfiles).unwrap();
        let target = dotfiles.join("cli.json");
        std::fs::write(&target, r##"{"theme": {"accent": "#88c0d0"}}"##).unwrap();
        let home = dir.path().join("home");
        std::fs::create_dir(&home).unwrap();
        // A relative link to a relative link: both are followed.
        std::os::unix::fs::symlink("../dotfiles/cli.json", home.join("real.json")).unwrap();
        let path = home.join("cli.json");
        std::os::unix::fs::symlink("real.json", &path).unwrap();

        save_active_profile(&path, &new_profile()).expect("saved");
        let kind = |p: &Path| std::fs::symlink_metadata(p).unwrap().file_type();
        assert!(kind(&path).is_symlink() && kind(&home.join("real.json")).is_symlink());
        let written = std::fs::read_to_string(&target).unwrap();
        assert!(
            written.contains("nym_new") && written.contains("#88c0d0"),
            "{written}"
        );
        let beside: Vec<_> = std::fs::read_dir(&dotfiles)
            .unwrap()
            .map(|entry| entry.unwrap().file_name())
            .collect();
        assert_eq!(beside, ["cli.json"], "no temporary file is left");
        assert_eq!(CliConfig::load(&path).active().unwrap().api_key, "nym_new");

        // A link to nothing yet: the file is made where it points.
        let fresh = dir.path().join("fresh.json");
        std::os::unix::fs::symlink(dotfiles.join("new.json"), &fresh).unwrap();
        save_status_bar(&fresh, &layout_of(None, &["model"], None)).expect("saved");
        assert!(kind(&fresh).is_symlink());
        assert!(dotfiles.join("new.json").is_file());

        // A loop is an error, not a hang, and nothing is written.
        let looped = dir.path().join("loop.json");
        std::os::unix::fs::symlink("loop.json", &looped).unwrap();
        assert!(matches!(
            save_active_profile(&looped, &new_profile()),
            Err(SaveError::Io(..))
        ));
    }

    #[test]
    fn a_write_never_takes_over_a_temporary_file_it_did_not_make() {
        // A crash can leave `.cli.json.<pid>-0.tmp`; a later write in a
        // process with the same id must not unlink or reuse it.
        let dir = TempDir::new("leftover");
        let path = dir.path().join("cli.json");
        let pid = std::process::id();
        let others = [
            format!(".cli.json.{pid}.tmp"),
            format!(".cli.json.{pid}-0.tmp"),
        ];
        for name in &others {
            std::fs::write(dir.path().join(name), "another writer's").unwrap();
        }
        save_active_profile(&path, &new_profile()).expect("saved");
        for name in &others {
            assert_eq!(
                std::fs::read_to_string(dir.path().join(name)).unwrap(),
                "another writer's",
                "{name}"
            );
        }
        let mut names: Vec<_> = std::fs::read_dir(dir.path())
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        let mut expected = vec!["cli.json".to_owned()];
        expected.extend(others.iter().cloned());
        expected.sort();
        assert_eq!(names, expected, "this write left nothing of its own");
        // A failed rename removes the write's own temporary file.
        let blocked = dir.path().join("blocked");
        std::fs::create_dir_all(blocked.join("full")).unwrap();
        assert!(write_private(&blocked, b"{}").is_err());
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 4);
    }

    #[test]
    fn a_look_change_racing_a_logout_never_undoes_it_or_misreports() {
        // `/logout` writes on its own thread while the loop may save a
        // look change. Every answer must match the file.
        let dir = TempDir::new("race");
        let path = dir.path().join("cli.json");
        for round in 0..300 {
            save_active_profile(&path, &new_profile()).expect("a fresh login");
            let barrier = std::sync::Barrier::new(2);
            let (logout, look) = std::thread::scope(|scope| {
                let logout = scope.spawn(|| {
                    barrier.wait();
                    sign_out(&path)
                });
                barrier.wait();
                let icon = if round % 2 == 0 { "*" } else { "+" };
                let look = save_appearance(&path, &AppearanceEdit::SetToolIcon(icon.to_owned()));
                (logout.join().expect("no panic"), look)
            });
            let logout = logout.unwrap_or_else(|error| panic!("round {round}: logout {error}"));
            let look = look.unwrap_or_else(|error| panic!("round {round}: look {error}"));
            assert!(logout.is_some(), "round {round}: the login was there");
            let text = std::fs::read_to_string(&path).unwrap();
            assert!(
                !text.contains("nym_new"),
                "round {round}: logout said removed, the file still has it: {text}"
            );
            assert_eq!(
                load_appearance(&path).tool_icon,
                look.tool_icon,
                "round {round}: the look said saved is in the file"
            );
        }
    }

    // K3: the status bar section, shared with the Python client's
    // `statusbar_config.py`.

    /// A `cli.json` as the Python client leaves it after `/theme`, a login
    /// and `/statusbar` (sorted keys, two-space indent), with a hand edit in
    /// the layout: a name in capitals, an unknown name and a number.
    const PYTHON_STATUS_BAR: &str = r##"{
  "active_profile": "default",
  "profiles": {
    "default": {
      "api_key": "nym_old",
      "api_url": "http://localhost:8010",
      "user_id": "default"
    }
  },
  "status_bar": {
    "top": ["activity", "MODEL", "context", "no_such_segment", 7, "text:  build 42"],
    "turn": [],
    "under_prompt": ["cwd", "script:~/bin/line.sh", "brand"]
  },
  "theme": {"accent": "#88c0d0"},
  "version": 1
}
"##;

    fn layout_of(top: Option<&[&str]>, under: &[&str], turn: Option<&[&str]>) -> StatusBarLayout {
        let refs = |names: &[&str]| -> Vec<nym_render::status::SegmentRef> {
            names
                .iter()
                .map(|name| nym_render::status::SegmentRef::parse(name).unwrap())
                .collect()
        };
        StatusBarLayout {
            top: top.map(refs),
            under: refs(under),
            turn: turn.map(refs),
        }
    }

    #[test]
    fn status_bar_reads_what_the_python_client_wrote() {
        let dir = TempDir::new("bar-load");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_STATUS_BAR).unwrap();
        assert_eq!(
            load_status_bar(&path),
            layout_of(
                Some(&["activity", "model", "context", "text:  build 42"]),
                &["cwd", "script:~/bin/line.sh", "brand"],
                Some(&[]),
            ),
            "names normalized, unknown items dropped, an empty turn list kept as hidden"
        );
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            PYTHON_STATUS_BAR,
            "a load never writes"
        );
    }

    #[test]
    fn status_bar_round_trips_in_the_python_shape() {
        let dir = TempDir::new("bar-trip");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_STATUS_BAR).unwrap();
        save_status_bar(&path, &load_status_bar(&path)).unwrap();

        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(
            written["status_bar"],
            serde_json::json!({
                "top": ["activity", "model", "context", "text:  build 42"],
                "turn": [],
                "under_prompt": ["cwd", "script:~/bin/line.sh", "brand"],
            }),
            "what the Python client's save_statusbar_layout writes for this layout"
        );
        assert_eq!(written["version"], 1);
        assert_eq!(written["theme"]["accent"], "#88c0d0");
        assert_eq!(written["profiles"]["default"]["api_key"], "nym_old");
        assert_eq!(
            CliConfig::load(&path).active().unwrap().api_url,
            "http://localhost:8010",
            "the login is untouched"
        );
        let text = std::fs::read_to_string(&path).unwrap();
        let at = |needle: &str| text.find(needle).unwrap();
        assert!(at("\"status_bar\"") < at("\"theme\""), "sorted keys");
        assert!(at("\"top\"") < at("\"turn\"") && at("\"turn\"") < at("\"under_prompt\""));
        assert_eq!(
            load_status_bar(&path),
            layout_of(
                Some(&["activity", "model", "context", "text:  build 42"]),
                &["cwd", "script:~/bin/line.sh", "brand"],
                Some(&[]),
            )
        );
    }

    #[test]
    fn the_leave_choice_is_a_key_of_its_own_beside_the_python_clients() {
        let dir = TempDir::new("leave-choice");
        let path = dir.path().join("cli.json");
        assert_eq!(load_leave_choice(&path), None, "no file");
        std::fs::write(&path, PYTHON_STATUS_BAR).unwrap();
        let before: Value = serde_json::from_str(PYTHON_STATUS_BAR).unwrap();
        assert_eq!(load_leave_choice(&path), None, "never saved");

        save_leave_choice(&path, LeaveChoice::Stop).unwrap();
        assert_eq!(load_leave_choice(&path), Some(LeaveChoice::Stop));
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(written["nym_leave_during_turn"], "stop");
        for (key, value) in before.as_object().unwrap() {
            assert_eq!(&written[key], value, "{key} is kept");
        }
        save_leave_choice(&path, LeaveChoice::Running).unwrap();
        assert_eq!(load_leave_choice(&path), Some(LeaveChoice::Running));

        // A word this build does not know asks again.
        std::fs::write(&path, r#"{"nym_leave_during_turn": "later"}"#).unwrap();
        assert_eq!(load_leave_choice(&path), None);
    }

    #[test]
    fn the_default_layout_removes_the_section_and_defaults_are_left_out() {
        let dir = TempDir::new("bar-default");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_STATUS_BAR).unwrap();
        save_status_bar(&path, &layout_of(None, &[], Some(&["tps"]))).unwrap();
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(
            written["status_bar"],
            serde_json::json!({"turn": ["tps"]}),
            "a default top and a hidden under bar are not written"
        );

        save_status_bar(&path, &StatusBarLayout::default()).unwrap();
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert!(written.get("status_bar").is_none());
        assert_eq!(written["theme"]["accent"], "#88c0d0");
        assert_eq!(load_status_bar(&path), StatusBarLayout::default());
    }

    #[test]
    fn status_bar_saves_into_a_file_without_a_version_or_no_file() {
        let dir = TempDir::new("bar-versionless");
        let path = dir.path().join("cli.json");
        // What the Python client's /theme leaves before any login.
        std::fs::write(&path, "{\n  \"theme\": {\"accent\": \"#88c0d0\"}\n}\n").unwrap();
        let layout = layout_of(Some(&["model"]), &[], None);
        save_status_bar(&path, &layout).unwrap();
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(written["theme"]["accent"], "#88c0d0");
        assert_eq!(written["version"], 1, "a login can be saved into it now");
        assert_eq!(load_status_bar(&path), layout);
        save_active_profile(&path, &new_profile()).unwrap();
        assert_eq!(load_status_bar(&path), layout, "a login keeps the layout");

        let fresh = dir.path().join("new").join("cli.json");
        save_status_bar(&fresh, &layout).unwrap();
        assert_eq!(load_status_bar(&fresh), layout);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt as _;
            let mode = std::fs::metadata(&fresh).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn status_bar_save_refuses_a_file_it_does_not_understand() {
        let dir = TempDir::new("bar-refuse");
        let path = dir.path().join("cli.json");
        let layout = layout_of(Some(&["model"]), &[], None);
        for text in [
            "not json",
            "[]",
            r#"{"version": 2, "profiles": {"x": 1}}"#,
            r#"{"version": "1"}"#,
        ] {
            std::fs::write(&path, text).unwrap();
            let error = save_status_bar(&path, &layout).unwrap_err();
            assert!(matches!(error, SaveError::UnknownFormat(_)), "{text}");
            assert_eq!(
                std::fs::read_to_string(&path).unwrap(),
                text,
                "left unchanged"
            );
        }
    }

    #[test]
    fn status_bar_load_reads_any_object_and_recovers_to_the_default() {
        let dir = TempDir::new("bar-recover");
        let path = dir.path().join("cli.json");
        let cases = [
            // The Python client reads the section whatever the version says.
            (
                r#"{"version": 2, "status_bar": {"top": ["tps"]}}"#,
                layout_of(Some(&["tps"]), &[], None),
            ),
            // Every ref of a pinned bar dropped: the default, not a blank bar.
            (
                r#"{"status_bar": {"top": ["nope", 3], "turn": ["gone"]}}"#,
                StatusBarLayout::default(),
            ),
            (
                r#"{"status_bar": {"top": "model", "under_prompt": "cwd", "turn": null}}"#,
                StatusBarLayout::default(),
            ),
            (r#"{"status_bar": ["model"]}"#, StatusBarLayout::default()),
            ("not json", StatusBarLayout::default()),
            ("[1]", StatusBarLayout::default()),
        ];
        for (text, expected) in cases {
            std::fs::write(&path, text).unwrap();
            assert_eq!(load_status_bar(&path), expected, "{text}");
        }
        assert_eq!(
            load_status_bar(&dir.path().join("missing.json")),
            StatusBarLayout::default()
        );
    }

    const PYTHON_LOOK: &str = r##"{
  "profiles": {"default": {"api_url": "http://localhost:8010", "api_key": "nym_old"}},
  "status_bar": {"under_prompt": ["model", "script:~/bin/line.sh"]},
  "theme": {"Prompt": "#ff0000", "accent": "#88c0d0", "error": "red", "tool": "#d8c8ff"},
  "tool_icon": " \u2726 ",
  "an_unknown_key": [1, 2],
  "version": 1
}
"##;

    fn written(path: &Path) -> Value {
        serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
    }

    #[test]
    fn the_look_reads_what_the_python_client_wrote() {
        // F1.
        let dir = TempDir::new("look-load");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_LOOK).unwrap();
        let look = load_appearance(&path);
        assert_eq!(
            look.colors,
            BTreeMap::from([("prompt".to_owned(), "#FF0000".to_owned())]),
            "slots in any case, colors upper-cased, unknown slots, bad colors and defaults dropped"
        );
        assert_eq!(look.tool_icon.as_deref(), Some("✦"));
        assert_eq!(
            look.layout,
            layout_of(None, &["model", "script:~/bin/line.sh"], None)
        );
        for (text, icon) in [
            (r#"{"tool_icon": "ab"}"#, None),
            (r#"{"tool_icon": "❖"}"#, None),
            // Python's `str(value or "")`: a digit is a glyph, 0 is none.
            (r#"{"tool_icon": 7}"#, Some("7")),
            (r#"{"tool_icon": 0}"#, None),
            (r#"{"tool_icon": 12}"#, None),
            (r#"{"tool_icon": 7.5}"#, None),
            (r#"{"tool_icon": true}"#, None),
            (r#"{"version": 9, "tool_icon": "*"}"#, Some("*")),
        ] {
            std::fs::write(&path, text).unwrap();
            assert_eq!(load_appearance(&path).tool_icon.as_deref(), icon, "{text}");
        }
        std::fs::write(&path, "not json").unwrap();
        assert_eq!(load_appearance(&path), Appearance::default());
    }

    #[test]
    fn a_look_change_rewrites_its_own_section_and_keeps_the_rest() {
        // F2.
        let dir = TempDir::new("look-save");
        let path = dir.path().join("cli.json");
        std::fs::write(&path, PYTHON_LOOK).unwrap();
        let saved = save_appearance(
            &path,
            &AppearanceEdit::SetColor {
                slot: "error",
                color: "#00FF00".to_owned(),
            },
        )
        .unwrap();
        let file = written(&path);
        assert_eq!(
            file["theme"],
            serde_json::json!({"error": "#00FF00", "prompt": "#FF0000"}),
            "the Python client's shape: valid overrides only"
        );
        assert_eq!(
            file["tool_icon"], " \u{2726} ",
            "another section is left as written"
        );
        assert_eq!(
            file["status_bar"],
            serde_json::json!({"under_prompt": ["model", "script:~/bin/line.sh"]})
        );
        assert_eq!(file["an_unknown_key"], serde_json::json!([1, 2]));
        assert_eq!(file["profiles"]["default"]["api_key"], "nym_old");
        assert_eq!(file["version"], 1);
        assert_eq!(
            saved,
            load_appearance(&path),
            "what is applied is what was saved"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt as _;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }

        save_appearance(&path, &AppearanceEdit::SetToolIcon("⊛".to_owned())).unwrap();
        assert_eq!(written(&path)["tool_icon"], "⊛");
        save_appearance(&path, &AppearanceEdit::ResetToolIcon).unwrap();
        save_appearance(&path, &AppearanceEdit::ResetColors).unwrap();
        let file = written(&path);
        assert!(
            file.get("tool_icon").is_none() && file.get("theme").is_none(),
            "{file}"
        );
        assert_eq!(file["an_unknown_key"], serde_json::json!([1, 2]));
        let bar = nym_render::status::Bar::Turn;
        save_appearance(&path, &AppearanceEdit::ResetBar(bar)).unwrap();
        assert_eq!(
            written(&path)["status_bar"],
            serde_json::json!({"under_prompt": ["model", "script:~/bin/line.sh"]}),
            "a script segment the Python client set survives a change here"
        );
    }

    #[test]
    fn a_look_change_starts_from_the_file_as_it_is_now() {
        // F2: what the other client saved since launch is kept.
        let dir = TempDir::new("look-reread");
        let path = dir.path().join("cli.json");
        std::fs::write(
            &path,
            r##"{"tool_icon": "⊛", "theme": {"tool": "#010203"}}"##,
        )
        .unwrap();
        let saved = save_appearance(
            &path,
            &AppearanceEdit::SetColor {
                slot: "prompt",
                color: "#FF0000".to_owned(),
            },
        )
        .unwrap();
        assert_eq!(saved.tool_icon.as_deref(), Some("⊛"));
        assert_eq!(saved.colors.len(), 2, "{saved:?}");
        assert_eq!(written(&path)["version"], 1);

        let fresh = dir.path().join("new").join("cli.json");
        save_appearance(&fresh, &AppearanceEdit::SetToolIcon("✦".to_owned())).unwrap();
        assert_eq!(
            written(&fresh),
            serde_json::json!({"tool_icon": "✦", "version": 1})
        );
    }

    #[test]
    fn a_look_change_refuses_a_file_it_does_not_understand() {
        // F3.
        let dir = TempDir::new("look-refuse");
        let path = dir.path().join("cli.json");
        for text in [
            "not json",
            "[]",
            r#"{"version": 2, "theme": {}}"#,
            r#"{"version": "1"}"#,
        ] {
            std::fs::write(&path, text).unwrap();
            let error = save_appearance(&path, &AppearanceEdit::ResetColors).unwrap_err();
            assert!(matches!(error, SaveError::UnknownFormat(_)), "{text}");
            assert_eq!(
                std::fs::read_to_string(&path).unwrap(),
                text,
                "left unchanged"
            );
        }
    }

    #[test]
    fn iso_timestamps() {
        let at = |seconds| Civil::of(UNIX_EPOCH + Duration::from_secs(seconds)).iso();
        assert_eq!(at(0), "1970-01-01T00:00:00+00:00");
        assert_eq!(at(951_782_399), "2000-02-28T23:59:59+00:00");
        assert_eq!(at(951_782_400), "2000-02-29T00:00:00+00:00");
        assert_eq!(at(951_868_800), "2000-03-01T00:00:00+00:00");
        assert_eq!(at(1_797_664_800), "2026-12-19T07:20:00+00:00");
        assert_eq!(at(4_102_444_799), "2099-12-31T23:59:59+00:00");
    }
}
