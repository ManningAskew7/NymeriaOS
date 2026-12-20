//! Response bodies of the endpoints the client reads, as the server writes
//! them (`api/schemas/` and the routers in the backend).
//!
//! Tolerance is the rule, so an older or newer backend still reads: unknown
//! fields are ignored, absent fields take defaults, and a field holding a
//! value of the wrong type takes its default instead of failing the whole
//! response (`lenient`). A list element that cannot be read is skipped. A
//! closed set of values (a turn state) keeps an unknown value as `Other`.

use std::collections::BTreeMap;
use std::fmt;

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde::de::{DeserializeOwned, Deserializer};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{Map, Value};

use crate::version::{MIN_BACKEND_VERSION, VersionWarning, version_warning};

/// Reads a field, falling back to its default when the value has the wrong
/// type. Pair with `#[serde(default)]` for absent fields.
fn lenient<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: DeserializeOwned + Default,
{
    let value = Value::deserialize(deserializer)?;
    Ok(serde_json::from_value(value).unwrap_or_default())
}

/// Reads a list, skipping the elements that cannot be read.
fn lenient_list<'de, D, T>(deserializer: D) -> Result<Vec<T>, D::Error>
where
    D: Deserializer<'de>,
    T: DeserializeOwned,
{
    Ok(match Value::deserialize(deserializer)? {
        Value::Array(items) => items
            .into_iter()
            .filter_map(|item| serde_json::from_value(item).ok())
            .collect(),
        _ => Vec::new(),
    })
}

/// `GET /health`.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct Health {
    /// `ok` from a Nymeria backend.
    #[serde(deserialize_with = "lenient")]
    pub status: String,
    #[serde(deserialize_with = "lenient")]
    pub version: Option<String>,
    /// Whether the deployment is already set up.
    #[serde(deserialize_with = "lenient")]
    pub configured: bool,
}

impl Health {
    #[must_use]
    pub fn is_ok(&self) -> bool {
        self.status == "ok"
    }

    /// The warning to show once when this backend is older than
    /// [`MIN_BACKEND_VERSION`] or does not say its version.
    #[must_use]
    pub fn version_warning(&self) -> Option<VersionWarning> {
        version_warning(self.version.as_deref(), MIN_BACKEND_VERSION)
    }
}

/// `GET /me`: who the token, or the user it acts as, is.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct Identity {
    #[serde(deserialize_with = "lenient")]
    pub id: String,
    #[serde(deserialize_with = "lenient")]
    pub email: String,
    #[serde(deserialize_with = "lenient")]
    pub display_name: String,
    /// `admin` or `user`.
    #[serde(deserialize_with = "lenient")]
    pub role: String,
}

/// One row of `GET /me/tokens`. The server never lists a token itself, only
/// the leading characters of its sha256 hash, by which it also addresses it.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct TokenInfo {
    #[serde(deserialize_with = "lenient")]
    pub token_hash_prefix: String,
    #[serde(deserialize_with = "lenient")]
    pub label: String,
    /// ISO 8601 text as the server wrote it.
    #[serde(deserialize_with = "lenient")]
    pub expires_at: String,
}

/// `POST /me/tokens`: a new token, the one time the server shows it. Its
/// `Debug` leaves the token out.
#[derive(Clone, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct IssuedToken {
    #[serde(deserialize_with = "lenient")]
    pub raw_token: String,
    #[serde(deserialize_with = "lenient")]
    pub metadata: TokenInfo,
}

impl std::fmt::Debug for IssuedToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("IssuedToken")
            .field("raw_token", &"<hidden>")
            .field("metadata", &self.metadata)
            .finish()
    }
}

/// One row of `GET /threads`.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct ThreadSummary {
    #[serde(deserialize_with = "lenient")]
    pub thread_id: String,
    /// Empty when the thread has no title of its own.
    #[serde(deserialize_with = "lenient")]
    pub title: String,
    /// How the title was set: `default`, `auto`, `user`, `callable`, ...
    #[serde(deserialize_with = "lenient")]
    pub title_source: String,
    #[serde(deserialize_with = "lenient")]
    pub pinned: bool,
    #[serde(deserialize_with = "lenient")]
    pub platform: String,
    /// ISO 8601 text as the server wrote it.
    #[serde(deserialize_with = "lenient")]
    pub created_at: Option<String>,
    #[serde(deserialize_with = "lenient")]
    pub updated_at: Option<String>,
    #[serde(deserialize_with = "lenient")]
    pub callable: bool,
    /// A platform thread (Discord channel, Telegram group) the bots drive.
    #[serde(deserialize_with = "lenient")]
    pub shared: bool,
    /// Found through leftover resources rather than ownership.
    #[serde(deserialize_with = "lenient")]
    pub recovered: bool,
}

#[derive(Deserialize)]
pub(crate) struct ThreadList {
    #[serde(default, deserialize_with = "lenient_list")]
    pub(crate) threads: Vec<ThreadSummary>,
}

/// One callable team of `GET /thread-teams`; the thread list groups by them.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct ThreadTeam {
    #[serde(deserialize_with = "lenient")]
    pub id: String,
    #[serde(deserialize_with = "lenient")]
    pub name: String,
    #[serde(deserialize_with = "lenient_list")]
    pub thread_ids: Vec<String>,
}

#[derive(Deserialize)]
pub(crate) struct ThreadTeams {
    #[serde(default, deserialize_with = "lenient_list")]
    pub(crate) teams: Vec<ThreadTeam>,
}

/// `GET /threads/{id}/history`. The messages are handed out as their JSON
/// text: turning them into transcript entries is the state core's job.
#[derive(Clone, Debug, Default)]
pub struct History {
    pub thread_id: String,
    pub messages: Vec<Box<RawValue>>,
}

impl<'de> Deserialize<'de> for History {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        struct Wire {
            #[serde(default, deserialize_with = "lenient")]
            thread_id: String,
            #[serde(default)]
            messages: Option<Box<RawValue>>,
        }
        let wire = Wire::deserialize(deserializer)?;
        Ok(Self {
            thread_id: wire.thread_id,
            messages: wire
                .messages
                .and_then(|raw| serde_json::from_str(raw.get()).ok())
                .unwrap_or_default(),
        })
    }
}

/// One section of the thread overview. The server types each section as a
/// free-form object, so the client does too.
pub type Section = Map<String, Value>;

/// `GET /threads/{id}/overview`: the resolved read model behind the status
/// bar.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct ThreadOverview {
    #[serde(deserialize_with = "lenient")]
    pub thread: Section,
    #[serde(deserialize_with = "lenient")]
    pub status: Section,
    #[serde(deserialize_with = "lenient")]
    pub context: Section,
    #[serde(deserialize_with = "lenient")]
    pub config_summary: Section,
    #[serde(deserialize_with = "lenient")]
    pub llm: Section,
    #[serde(deserialize_with = "lenient")]
    pub callable: Section,
    #[serde(deserialize_with = "lenient")]
    pub tools: Section,
    #[serde(deserialize_with = "lenient")]
    pub mcp: Section,
    #[serde(deserialize_with = "lenient")]
    pub skills: Section,
    #[serde(deserialize_with = "lenient")]
    pub todos: Section,
    #[serde(deserialize_with = "lenient")]
    pub triggers: Section,
    #[serde(deserialize_with = "lenient")]
    pub chat_apps: Section,
    #[serde(deserialize_with = "lenient")]
    pub user: Section,
    /// Sections the server could not build, with its reason for each.
    #[serde(deserialize_with = "lenient")]
    pub section_errors: BTreeMap<String, String>,
}

/// `GET /threads/{id}/status`.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct ThreadStatus {
    #[serde(deserialize_with = "lenient")]
    pub thread_id: String,
    /// Opaque marker of the latest checkpoint.
    #[serde(deserialize_with = "lenient")]
    pub revision: Option<String>,
    /// A turn holds the thread right now.
    #[serde(deserialize_with = "lenient")]
    pub processing: bool,
    /// The thread's attachable turn, live or recently finished.
    #[serde(deserialize_with = "lenient")]
    pub turn: Option<TurnStatus>,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct TurnStatus {
    #[serde(deserialize_with = "lenient")]
    pub turn_id: String,
    #[serde(deserialize_with = "lenient")]
    pub state: TurnState,
    #[serde(deserialize_with = "lenient")]
    pub last_seq: u64,
    #[serde(deserialize_with = "lenient")]
    pub truncated: bool,
    #[serde(deserialize_with = "lenient")]
    pub user_message_id: Option<String>,
    /// `user` (interactive) or `autonomous`.
    #[serde(deserialize_with = "lenient")]
    pub holder_kind: String,
    #[serde(deserialize_with = "lenient")]
    pub source_label: Option<String>,
    #[serde(deserialize_with = "lenient")]
    pub user_message_internal: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(from = "String")]
pub enum TurnState {
    Live,
    Done,
    Error,
    Aborted,
    /// A state this client does not know, kept as sent.
    Other(String),
}

impl Default for TurnState {
    fn default() -> Self {
        Self::Other(String::new())
    }
}

impl From<String> for TurnState {
    fn from(text: String) -> Self {
        match text.as_str() {
            "live" => Self::Live,
            "done" => Self::Done,
            "error" => Self::Error,
            "aborted" => Self::Aborted,
            _ => Self::Other(text),
        }
    }
}

/// `POST /threads/{id}/stop`.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct StopOutcome {
    #[serde(deserialize_with = "lenient")]
    pub status: StopStatus,
    /// Who held the thread when the stop arrived.
    #[serde(deserialize_with = "lenient")]
    pub holder: Option<String>,
    #[serde(deserialize_with = "lenient")]
    pub held_seconds: f64,
    /// Queued messages handed back instead of discarded, oldest first.
    #[serde(deserialize_with = "lenient_list")]
    pub restored_prompts: Vec<RestoredPrompt>,
    #[serde(deserialize_with = "lenient")]
    pub message: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(from = "String")]
pub enum StopStatus {
    /// A turn was running and will stop at its next boundary.
    Stopping,
    /// Nothing was running.
    Idle,
    Other(String),
}

impl Default for StopStatus {
    fn default() -> Self {
        Self::Other(String::new())
    }
}

impl From<String> for StopStatus {
    fn from(text: String) -> Self {
        match text.as_str() {
            "stopping" => Self::Stopping,
            "idle" => Self::Idle,
            _ => Self::Other(text),
        }
    }
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct RestoredPrompt {
    /// The message as the user typed it.
    #[serde(deserialize_with = "lenient")]
    pub text: String,
    #[serde(deserialize_with = "lenient")]
    pub prompt_id: Option<String>,
    #[serde(deserialize_with = "lenient")]
    pub source_label: Option<String>,
    /// The account that queued it: a stop hands back every user's queued
    /// messages, not only this client's.
    #[serde(deserialize_with = "lenient")]
    pub user_id: Option<String>,
}

/// `POST /threads/{id}/rewind`: the one field the client reads.
#[derive(Default, Deserialize)]
#[serde(default)]
pub(crate) struct Rewound {
    /// Stored messages removed (a user message and every message answering
    /// it, per exchange).
    #[serde(deserialize_with = "lenient")]
    pub(crate) removed: u64,
}

/// One file sent with a message: an entry of `POST /chat` `attachments`
/// (the server's `FileData`). The file travels as a base64 data URL, which
/// `Debug` never shows: it prints the file's name, type and size only.
#[derive(Clone, PartialEq, Eq, Serialize)]
pub struct Attachment {
    file_type: String,
    data_url: String,
    mime_type: String,
    file_name: String,
    #[serde(skip)]
    size: usize,
}

impl Attachment {
    /// The entry for a file's `bytes`. `file_type` (`image` or `document`)
    /// and `mime_type` are the attachment rules' answer for it
    /// (`nym_core::attach::check`); nothing is checked here.
    #[must_use]
    pub fn new(file_type: &str, mime_type: &str, file_name: &str, bytes: &[u8]) -> Self {
        let mut data_url = format!("data:{mime_type};base64,");
        STANDARD.encode_string(bytes, &mut data_url);
        Self {
            file_type: file_type.to_owned(),
            data_url,
            mime_type: mime_type.to_owned(),
            file_name: file_name.to_owned(),
            size: bytes.len(),
        }
    }
}

impl fmt::Debug for Attachment {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Attachment")
            .field("file_type", &self.file_type)
            .field("mime_type", &self.mime_type)
            .field("file_name", &self.file_name)
            .field("size", &self.size)
            .finish_non_exhaustive()
    }
}

/// Reads `success`: true when absent, as the Python client reads it
/// (`payload.get("success", True)`), and true for a value that is not a
/// boolean.
fn success<'de, D: Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    Ok(Value::deserialize(deserializer)?.as_bool().unwrap_or(true))
}

const fn yes() -> bool {
    true
}

/// `POST /commands/execute`: a slash command's result. Unknown fields are
/// ignored and every field has a default.
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct CommandOutcome {
    /// False when the command failed or was refused; true when absent.
    #[serde(default = "yes", deserialize_with = "success")]
    pub success: bool,
    /// The result as markdown, the form every surface can show.
    #[serde(default, deserialize_with = "lenient")]
    pub markdown: String,
    /// The command as the server resolved it.
    #[serde(default, deserialize_with = "lenient")]
    pub command: String,
    #[serde(default, deserialize_with = "lenient")]
    pub level: CommandLevel,
    /// The structured result as sent (a form, state hints, ...); empty when
    /// absent.
    #[serde(default, deserialize_with = "lenient")]
    pub data: Section,
}

impl Default for CommandOutcome {
    fn default() -> Self {
        Self {
            success: true,
            markdown: String::new(),
            command: String::new(),
            level: CommandLevel::default(),
            data: Section::new(),
        }
    }
}

impl CommandOutcome {
    /// The server refused the line because it runs inside a turn
    /// (`data.execution_kind` is `chat_stream`): send it again as a chat
    /// message. A catalog that did not know the command (none fetched yet,
    /// a stale one, a flat alias such as `/orchestrate_clear`) sent it here.
    #[must_use]
    pub fn runs_as_chat(&self) -> bool {
        !self.success
            && self.data.get("execution_kind").and_then(Value::as_str) == Some("chat_stream")
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize)]
#[serde(from = "String")]
pub enum CommandLevel {
    /// The server's default.
    #[default]
    Info,
    Success,
    Warning,
    Error,
    Other(String),
}

impl From<String> for CommandLevel {
    fn from(text: String) -> Self {
        match text.as_str() {
            "info" => Self::Info,
            "success" => Self::Success,
            "warning" => Self::Warning,
            "error" => Self::Error,
            _ => Self::Other(text),
        }
    }
}

/// The body of `POST /commands/execute`, with the caller fields the Python
/// terminal client sends.
#[derive(Serialize)]
pub(crate) struct CommandRequest<'a> {
    pub(crate) command: &'a str,
    pub(crate) thread_id: Option<&'a str>,
    pub(crate) source: &'static str,
    pub(crate) actor: &'static str,
    pub(crate) surface: &'static str,
    /// Sent only when true, as Python does.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub(crate) supports_forms: bool,
}

/// The body of `POST /chat` as this client sends it. The body `user_id` is
/// left out: the server ignores it and takes the identity from the token
/// and `X-Nymeria-Act-As`.
#[derive(Serialize)]
pub(crate) struct ChatRequest<'a> {
    pub(crate) message: &'a str,
    pub(crate) thread_id: &'a str,
    /// Sent only when there are any, as Python does.
    #[serde(skip_serializing_if = "<[_]>::is_empty")]
    pub(crate) attachments: &'a [Attachment],
    /// This client can show a fallback hold's reclaim offer (backlog #439).
    pub(crate) supports_reclaim_offers: bool,
}

/// The one field of a stream payload the protocol layer reads.
#[derive(Deserialize)]
pub(crate) struct PayloadSeq {
    #[serde(default, deserialize_with = "lenient")]
    pub(crate) seq: Option<u64>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_status_ok_is_a_healthy_backend() {
        let health = |body| serde_json::from_str::<Health>(body).unwrap().is_ok();
        assert!(health(r#"{"status": "ok"}"#));
        for body in [r#"{"status": "starting"}"#, r#"{"status": "OK "}"#, "{}"] {
            assert!(!health(body), "{body}");
        }
    }

    #[test]
    fn an_attachment_is_the_servers_file_data_with_standard_padded_base64() {
        let cases: [(&[u8], &str); 5] = [
            (b"", ""),
            (b"f", "Zg=="),
            (b"fo", "Zm8="),
            (b"foo", "Zm9v"),
            (b"\xff\xfe\x00", "//4A"),
        ];
        for (bytes, encoded) in cases {
            let attachment = Attachment::new("image", "image/png", "a b.png", bytes);
            assert_eq!(
                serde_json::to_value(&attachment).unwrap(),
                serde_json::json!({
                    "file_type": "image",
                    "data_url": format!("data:image/png;base64,{encoded}"),
                    "mime_type": "image/png",
                    "file_name": "a b.png",
                }),
            );
        }
    }

    #[test]
    fn known_states_are_read_as_their_variants() {
        let turn = |state: &str| TurnState::from(state.to_owned());
        assert_eq!(
            ["live", "done", "error", "aborted"].map(turn),
            [
                TurnState::Live,
                TurnState::Done,
                TurnState::Error,
                TurnState::Aborted
            ]
        );
        let stop = |status: &str| StopStatus::from(status.to_owned());
        assert_eq!(
            ["stopping", "idle"].map(stop),
            [StopStatus::Stopping, StopStatus::Idle]
        );
        let level = |level: &str| CommandLevel::from(level.to_owned());
        assert_eq!(
            ["info", "success", "warning", "error", "debug"].map(level),
            [
                CommandLevel::Info,
                CommandLevel::Success,
                CommandLevel::Warning,
                CommandLevel::Error,
                CommandLevel::Other("debug".to_owned())
            ]
        );
    }
}
