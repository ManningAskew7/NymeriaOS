//! The typed API client: one pooled HTTP/1.1 connection set per session,
//! the identity headers on every request, and the endpoints the terminal
//! client reads.
//!
//! Read-only calls never claim a thread. No endpoint takes a `claim`
//! parameter: the backend's read GETs (history, overview, status, re-attach)
//! check access with `claim=False` on their own. The calls that claim are
//! [`Client::claim`], which the app makes right before the first message to
//! a thread it just named, so a launch that sends nothing creates nothing,
//! and [`Client::claim_titled`], for the thread `/import` makes.
//!
//! Three requests answer with an event stream: a message ([`Client::chat`]),
//! rejoining a turn whose stream was lost ([`Client::attach`]), and the
//! account's feed ([`Client::feed`]). Each waits for its answer to begin,
//! then bounds only the silence between its bytes, never its length.

use std::fmt::{self, Write as _};
use std::hash::{BuildHasher, RandomState};
use std::net::IpAddr;
use std::sync::{Once, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use reqwest::Url;
use reqwest::header::{
    ACCEPT, AUTHORIZATION, CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue, RETRY_AFTER,
};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::Value;
use tokio::time::{Instant, timeout_at};

use crate::error::{Error, Rejection, without_os_code};
use crate::sse::DEFAULT_MAX_LINE;
use crate::stream::EventStream;
use crate::wire::{
    Attachment, ChatRequest, CommandOutcome, CommandRequest, Health, History, Identity,
    IssuedToken, Overview, Rewound, StopOutcome, ThreadList, ThreadStatus, ThreadSummary,
    ThreadTeam, ThreadTeams, TokenInfo,
};

/// Python's client allows 10 s to connect.
const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// How long a plain request waits for its answer to begin, and then for each
/// further part of it (Python's read timeout).
const DEFAULT_REQUEST_IDLE: Duration = Duration::from_secs(30);
/// The most a plain request may take in all, however steadily its answer
/// arrives.
const DEFAULT_REQUEST_DEADLINE: Duration = Duration::from_secs(120);
/// How long `POST /chat` waits for its answer to begin. At capacity the
/// server holds the answer while it waits for a turn slot
/// (`interactive_admission_wait_seconds`, at most 120 s), then admits or
/// sheds the message; this covers that ceiling with slack.
const DEFAULT_CHAT_RESPONSE_WAIT: Duration = Duration::from_secs(150);
/// Once a stream has begun, the server writes a keepalive comment after 25 s
/// of silence (`api/sse.py`), so a minute without a byte means the connection
/// is gone.
const DEFAULT_STREAM_IDLE: Duration = Duration::from_secs(60);

/// `POST /commands/execute` runs any slash command, some of them long:
/// Python gives it 300 s, to begin and in all.
const COMMAND_WAIT: Duration = Duration::from_secs(300);
/// A workspace download may take this long in all; the plain wait still
/// bounds each silence.
const DOWNLOAD_DEADLINE: Duration = Duration::from_secs(600);
/// Any longer bound (`Duration::MAX` for "no bound") is taken as this, so
/// deadline arithmetic cannot overflow.
const LONGEST_BOUND: Duration = Duration::from_secs(365 * 24 * 3600);
/// The largest plain answer read: the limit of one stream line.
const MAX_BODY: usize = DEFAULT_MAX_LINE;
/// How much of a refusal's body is read for its message.
const MAX_REJECTION_BODY: usize = 64 * 1024;

const USER_AGENT: &str = concat!("nym/", env!("CARGO_PKG_VERSION"));
const CLIENT_ID_HEADER: &str = "x-nymeria-client-id";
const ACT_AS_HEADER: &str = "x-nymeria-act-as";

/// Where to connect, as whom, and how long to wait. A bound longer than a
/// year is taken as a year.
#[derive(Clone)]
pub struct ClientConfig {
    /// `http(s)://host[:port][/prefix]`; a trailing `/` is ignored. No user
    /// name or password: the token authenticates. A loopback host
    /// (`localhost`, `127.0.0.0/8`, `::1`) is reached without the proxy the
    /// environment names; any other host goes through it.
    pub base_url: String,
    /// Sent as `Authorization: Bearer`. `None` or empty sends no header.
    pub token: Option<String>,
    /// Sent as `X-Nymeria-Act-As`. `None` or empty sends no header.
    pub act_as: Option<String>,
    /// Keep it below every wait below: a connect that outlasts a wait reads
    /// as a request that may have been sent.
    pub connect_timeout: Duration,
    /// A plain request's wait for its answer to begin, and for each further
    /// part of it.
    pub request_idle: Duration,
    /// A plain request's whole time, connect to last byte.
    pub request_deadline: Duration,
    /// `POST /chat`'s wait for its answer to begin.
    pub chat_response_wait: Duration,
    /// A stream's bound on silence once it has begun; keepalives count.
    pub stream_idle: Duration,
}

impl ClientConfig {
    #[must_use]
    pub fn new(base_url: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            token: None,
            act_as: None,
            connect_timeout: DEFAULT_CONNECT_TIMEOUT,
            request_idle: DEFAULT_REQUEST_IDLE,
            request_deadline: DEFAULT_REQUEST_DEADLINE,
            chat_response_wait: DEFAULT_CHAT_RESPONSE_WAIT,
            stream_idle: DEFAULT_STREAM_IDLE,
        }
    }
}

impl fmt::Debug for ClientConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let base_url = if self.base_url.contains('@') {
            "<hidden: it holds user info>"
        } else {
            self.base_url.as_str()
        };
        f.debug_struct("ClientConfig")
            .field("base_url", &base_url)
            .field("token", &self.token.as_ref().map(|_| "<set>"))
            .field("act_as", &self.act_as)
            .field("connect_timeout", &self.connect_timeout)
            .field("request_idle", &self.request_idle)
            .field("request_deadline", &self.request_deadline)
            .field("chat_response_wait", &self.chat_response_wait)
            .field("stream_idle", &self.stream_idle)
            .finish()
    }
}

/// The client id this process sends as `X-Nymeria-Client-Id`: one value for
/// the life of the process, shared by every [`Client`]. The account feed
/// subscribes with the same id, and the backend drops the events whose
/// origin is this id, so the client is not told about its own actions.
#[must_use]
pub fn client_id() -> &'static str {
    static ID: OnceLock<String> = OnceLock::new();
    ID.get_or_init(|| {
        // Unique, not secret: the standard library's per-process random
        // hash keys, over the process id and the clock.
        let seed = (
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|elapsed| elapsed.as_nanos())
                .unwrap_or_default(),
        );
        let high = RandomState::new().hash_one(seed);
        let low = RandomState::new().hash_one(seed);
        format!("nym-{high:016x}{low:016x}")
    })
}

/// A connection to one backend. Cheap to clone; clones share the pool.
#[derive(Clone, Debug)]
pub struct Client {
    http: reqwest::Client,
    base: Url,
    /// The user named in `X-Nymeria-Act-As`, if any; the feed names it too.
    act_as: Option<String>,
    plain: Bounds,
    chat_response_wait: Duration,
    stream_idle: Duration,
}

/// The bounds of one exchange.
#[derive(Clone, Copy, Debug)]
struct Bounds {
    /// For the answer to begin, then for each further part of it.
    wait: Duration,
    /// For the whole exchange.
    total: Duration,
}

/// [`Bounds`] started: the deadline is fixed when the exchange begins.
struct Clock {
    bounds: Bounds,
    deadline: Instant,
}

impl Clock {
    fn start(bounds: Bounds) -> Self {
        Self {
            bounds,
            deadline: Instant::now() + bounds.total,
        }
    }

    /// When the current wait ends, and the bound that ends it.
    fn next(&self) -> (Instant, Duration) {
        let wait_end = Instant::now() + self.bounds.wait;
        if wait_end < self.deadline {
            (wait_end, self.bounds.wait)
        } else {
            (self.deadline, self.bounds.total)
        }
    }
}

impl Client {
    /// # Errors
    ///
    /// [`Error::Invalid`] when the URL is not an `http(s)` base URL or holds
    /// a user name or password, or the token or user id cannot be carried in
    /// a header.
    pub fn new(config: ClientConfig) -> Result<Self, Error> {
        Self::build(config, true)
    }

    /// A client that says nothing of who asks: no token, no user and no
    /// [`client_id`], whatever `config` holds. For asking an address
    /// whether it is a backend before anything is trusted to it.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`], as [`Client::new`].
    pub fn anonymous(config: ClientConfig) -> Result<Self, Error> {
        let config = ClientConfig {
            token: None,
            act_as: None,
            ..config
        };
        Self::build(config, false)
    }

    fn build(config: ClientConfig, identified: bool) -> Result<Self, Error> {
        let base = base_url(&config.base_url)?;
        let mut headers = HeaderMap::new();
        if let Some(token) = config.token.as_deref().filter(|token| !token.is_empty()) {
            let mut value = HeaderValue::from_str(&format!("Bearer {token}")).map_err(|_| {
                Error::Invalid("the token holds characters a header cannot carry".to_owned())
            })?;
            value.set_sensitive(true);
            headers.insert(AUTHORIZATION, value);
        }
        let act_as = config.act_as.filter(|user| !user.is_empty());
        if let Some(user) = act_as.as_deref() {
            let value = HeaderValue::from_str(user).map_err(|_| {
                Error::Invalid(format!(
                    "the user id {user:?} holds characters a header cannot carry"
                ))
            })?;
            headers.insert(HeaderName::from_static(ACT_AS_HEADER), value);
        }
        if identified {
            headers.insert(
                HeaderName::from_static(CLIENT_ID_HEADER),
                HeaderValue::from_static(client_id()),
            );
        }
        install_crypto_provider();
        let mut builder = reqwest::Client::builder()
            .user_agent(USER_AGENT)
            .default_headers(headers)
            .connect_timeout(bounded(config.connect_timeout))
            // Python's client follows no redirects either: a 3xx is an answer.
            .redirect(reqwest::redirect::Policy::none());
        if is_loopback(&base) {
            // A proxy cannot reach this machine's loopback, and the token
            // would cross it in clear text.
            builder = builder.no_proxy();
            // Windows gives `localhost` as `::1` first, and lets a connection
            // to a port nothing listens on hang where others refuse it. A
            // backend listens on 127.0.0.1, so every launch waited out the
            // 300 ms before the next address is tried. Both still are.
            #[cfg(windows)]
            {
                use std::net::{Ipv4Addr, Ipv6Addr};
                // Port 0: the one in the URL.
                builder = builder.resolve_to_addrs(
                    "localhost",
                    &[
                        (Ipv4Addr::LOCALHOST, 0).into(),
                        (Ipv6Addr::LOCALHOST, 0).into(),
                    ],
                );
            }
        }
        let http = builder
            .build()
            .map_err(|error| Error::Invalid(root_cause(error)))?;
        Ok(Self {
            http,
            base,
            act_as,
            plain: Bounds {
                wait: bounded(config.request_idle),
                total: bounded(config.request_deadline),
            },
            chat_response_wait: bounded(config.chat_response_wait),
            stream_idle: bounded(config.stream_idle),
        })
    }

    /// The normalized base URL requests go to.
    #[must_use]
    pub fn base_url(&self) -> &str {
        self.base.as_str().trim_end_matches('/')
    }

    /// Whether the backend is on this machine (a loopback address).
    #[must_use]
    pub fn is_local(&self) -> bool {
        is_loopback(&self.base)
    }

    /// `GET /health`.
    ///
    /// # Errors
    ///
    /// Any [`Error`]; a server that answers but is not Nymeria usually gives
    /// [`Error::Protocol`] or [`Error::Rejected`].
    pub async fn health(&self) -> Result<Health, Error> {
        self.get_json("/health", &[]).await
    }

    /// `GET /me`: who the token is, or the user it acts as. A non-admin token
    /// acting as someone else is refused (403).
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn me(&self) -> Result<Identity, Error> {
        self.get_json("/me", &[]).await
    }

    /// `GET /threads`: the threads of the account (or of the act-as user),
    /// with recovered ones, as the Python client lists them. Rows without a
    /// thread id are left out.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn threads(&self) -> Result<Vec<ThreadSummary>, Error> {
        let list: ThreadList = self.get_json("/threads", &[]).await?;
        Ok(list
            .threads
            .into_iter()
            .filter(|thread| !thread.thread_id.is_empty())
            .collect())
    }

    /// `GET /thread-teams`: the callable teams the thread list groups by.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn thread_teams(&self) -> Result<Vec<ThreadTeam>, Error> {
        let teams: ThreadTeams = self.get_json("/thread-teams", &[]).await?;
        Ok(teams.teams)
    }

    /// `GET /threads/{id}/history?include_internal=...`.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a thread id the server could not address
    /// (empty, `.`, `..`); otherwise any [`Error`].
    pub async fn history(&self, thread_id: &str, include_internal: bool) -> Result<History, Error> {
        let include_internal = if include_internal { "true" } else { "false" };
        self.get_json(
            &format!("{}/history", thread_path(thread_id)?),
            &[("include_internal", include_internal)],
        )
        .await
    }

    /// `GET /threads/{id}/overview`.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn overview(&self, thread_id: &str) -> Result<Overview, Error> {
        self.get_json(&format!("{}/overview", thread_path(thread_id)?), &[])
            .await
    }

    /// `GET /overview`: what a new thread would start with, and the
    /// account's threads, todos and triggers as a whole. `None` from a
    /// backend older than the route, which answers 404.
    ///
    /// # Errors
    ///
    /// Any other [`Error`].
    pub async fn account_overview(&self) -> Result<Option<Overview>, Error> {
        match self.get_json("/overview", &[]).await {
            Ok(overview) => Ok(Some(overview)),
            Err(Error::Rejected(rejection)) if rejection.status == 404 => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// `GET /threads/{id}/status`.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn status(&self, thread_id: &str) -> Result<ThreadStatus, Error> {
        self.get_json(&format!("{}/status", thread_path(thread_id)?), &[])
            .await
    }

    /// `POST /threads/{id}/stop`: stop the thread's running turn. Queued
    /// messages come back in the answer instead of being discarded.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn stop(&self, thread_id: &str) -> Result<StopOutcome, Error> {
        let url = self.url(&format!("{}/stop", thread_path(thread_id)?), &[]);
        let body = exchange(self.http.post(url), self.plain).await?;
        decode("POST stop", &body)
    }

    /// `DELETE /threads/{queue_thread_id}/queue/{prompt_id}`: take a queued
    /// message back before a turn reads it, without stopping the turn. Name
    /// the thread its `prompt_queued` receipt named (`queue_thread_id`),
    /// which is another thread when a mention routed the message there. The
    /// server decides atomically against the turn taking it.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for an id the server could not address; otherwise
    /// any [`Error`]. Only the route's own 404 (detail code
    /// `prompt_not_queued`) means "not queued": any other 404 (an unknown
    /// user, a backend without the route) is an error, and so the message
    /// may still be queued.
    pub async fn withdraw(
        &self,
        queue_thread_id: &str,
        prompt_id: &str,
    ) -> Result<Withdrawal, Error> {
        let path = format!(
            "{}/queue/{}",
            thread_path(queue_thread_id)?,
            segment("prompt id", prompt_id)?
        );
        match exchange(self.http.delete(self.url(&path, &[])), self.plain).await {
            // The receipt's body (`{"withdrawn": true}`) adds nothing to the
            // status, and Python does not read it either.
            Ok(_) => Ok(Withdrawal::Withdrawn),
            Err(Error::Rejected(rejection))
                if rejection.status == 404 && rejection.code.as_deref() == Some(NOT_QUEUED) =>
            {
                Ok(Withdrawal::NotQueued)
            }
            Err(error) => Err(error),
        }
    }

    /// `POST /threads/{id}/rewind` with `{"to_message_id": message_id}`:
    /// removes the user message with that id (its history entry's
    /// `message_id`) and everything after it from the thread's stored
    /// state. Returns how many stored messages went; 0 when there was
    /// nothing to remove.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a thread id the server could not address;
    /// otherwise any [`Error`]. The server refuses while a turn holds the
    /// thread (409) and when the message is no longer in the thread's state
    /// (404); [`Rejection::message`](crate::Rejection::message) is its own
    /// sentence for either.
    pub async fn rewind_to(&self, thread_id: &str, message_id: &str) -> Result<u64, Error> {
        let request = self.post_json(
            &format!("{}/rewind", thread_path(thread_id)?),
            &serde_json::json!({ "to_message_id": message_id }),
        )?;
        let rewound: Rewound = decode("POST rewind", &exchange(request, self.plain).await?)?;
        Ok(rewound.removed)
    }

    /// `POST /threads/{id}/claim`: make a thread this client just named the
    /// caller's own, marked as a terminal thread, before its first message.
    /// Without it the first caller to send to the id would own it. The
    /// server answers "not found" when the id already belongs to someone
    /// else.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn claim(&self, thread_id: &str) -> Result<(), Error> {
        self.claim_with(thread_id, &serde_json::json!({"platform": "cli"}))
            .await
    }

    /// [`Client::claim`] with a title for the new thread, as the Python
    /// client's `/import` names the thread it makes.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn claim_titled(&self, thread_id: &str, title: &str) -> Result<(), Error> {
        self.claim_with(
            thread_id,
            &serde_json::json!({"title": title, "platform": "cli"}),
        )
        .await
    }

    async fn claim_with(&self, thread_id: &str, body: &Value) -> Result<(), Error> {
        let request = self.post_json(&format!("{}/claim", thread_path(thread_id)?), body)?;
        exchange(request, self.plain).await.map(drop)
    }

    /// `GET /threads` as the server wrote each row, for a caller that keeps
    /// a row whole (`/export` writes it into the file). Rows that are not
    /// objects are left out.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn thread_rows(&self) -> Result<Vec<Value>, Error> {
        let body: Value = self.get_json("/threads", &[]).await?;
        Ok(match body.get("threads") {
            Some(Value::Array(rows)) => {
                rows.iter().filter(|row| row.is_object()).cloned().collect()
            }
            _ => Vec::new(),
        })
    }

    /// `GET /me/tokens`: the tokens of the token's own account (never the
    /// act-as user's: build the client without one to ask). A bare list or
    /// one under `tokens`, as the Python client reads it.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn my_tokens(&self) -> Result<Vec<TokenInfo>, Error> {
        let body: Value = self.get_json("/me/tokens", &[]).await?;
        let rows = match body {
            Value::Array(rows) => rows,
            Value::Object(mut map) => match map.remove("tokens") {
                Some(Value::Array(rows)) => rows,
                _ => Vec::new(),
            },
            _ => Vec::new(),
        };
        Ok(rows
            .into_iter()
            .filter_map(|row| serde_json::from_value(row).ok())
            .collect())
    }

    /// `POST /me/tokens`: a new token for the account, labelled `label`.
    ///
    /// # Errors
    ///
    /// Any [`Error`]; an account at its token limit is [`Error::Rejected`]
    /// with status 409.
    pub async fn issue_token(&self, label: &str) -> Result<IssuedToken, Error> {
        let request = self.post_json("/me/tokens", &serde_json::json!({"label": label}))?;
        decode("POST /me/tokens", &exchange(request, self.plain).await?)
    }

    /// `DELETE /me/tokens/{prefix}`: revokes the account's token whose hash
    /// starts with `prefix`.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a prefix the server could not address;
    /// otherwise any [`Error`].
    pub async fn revoke_token(&self, prefix: &str) -> Result<(), Error> {
        let path = format!("/me/tokens/{}", segment("token prefix", prefix)?);
        exchange(self.http.delete(self.url(&path, &[])), self.plain)
            .await
            .map(drop)
    }

    /// `GET /workspace/download?path=...`: a workspace file, read in parts
    /// with [`Download::chunk`] so the caller can write it as it comes. The
    /// file may be at most `limit` bytes: a larger announced length is
    /// refused at once, and a body that grows past it stops there. Each
    /// silence is bounded by the plain wait, the whole by ten minutes.
    ///
    /// # Errors
    ///
    /// Any [`Error`]; a file the account may not read is
    /// [`Error::Rejected`] (403), a missing one 404.
    pub async fn download(&self, path: &str, limit: u64) -> Result<Download, Error> {
        let clock = Clock::start(Bounds {
            wait: self.plain.wait,
            total: DOWNLOAD_DEADLINE,
        });
        let request = self
            .http
            .get(self.url("/workspace/download", &[("path", path)]));
        let response = begin(request, clock.next()).await?;
        if !response.status().is_success() {
            return Err(reject(response, &clock).await);
        }
        if response
            .content_length()
            .is_some_and(|length| length > limit)
        {
            return Err(too_large(limit));
        }
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or("application/octet-stream")
            .to_owned();
        Ok(Download {
            response,
            clock,
            limit,
            read: 0,
            content_type,
        })
    }

    /// `GET /commands?actor=user&surface=cli&supports_forms=true`: the
    /// command catalog as this account (or the act-as user) sees it, each
    /// entry as the server wrote it. Reading the entries is the state
    /// core's job (`nym_core::command::Catalog`). The server builds it in
    /// memory, so the plain bounds apply.
    ///
    /// # Errors
    ///
    /// [`Error::Protocol`] when the answer is not a JSON list; otherwise any
    /// [`Error`].
    pub async fn commands(&self) -> Result<Vec<Value>, Error> {
        self.get_json(
            "/commands",
            &[
                ("actor", "user"),
                ("surface", "cli"),
                ("supports_forms", "true"),
            ],
        )
        .await
    }

    /// `POST /commands/execute`: run a slash command as the Python terminal
    /// client does (`source`, `actor` and `surface` as it sends them).
    /// `command` is sent exactly as given: pass the line as typed.
    /// `supports_forms` says this caller renders `data.form`; without it the
    /// server leaves forms out. Waits up to 300 s, to begin and in all: a
    /// command may test a provider or install a server before it answers.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a thread id the server could not address;
    /// otherwise any [`Error`]. A command can run and still fail: that is
    /// `success` false in the outcome, not an error. Check
    /// [`Error::delivery`] before running a command again.
    pub async fn execute_command(
        &self,
        command: &str,
        thread_id: Option<&str>,
        supports_forms: bool,
    ) -> Result<CommandOutcome, Error> {
        if let Some(thread_id) = thread_id {
            check_id("thread id", thread_id)?;
        }
        let request = self.post_json(
            "/commands/execute",
            &CommandRequest {
                command,
                thread_id,
                source: "cli",
                actor: "user",
                surface: "cli",
                supports_forms,
            },
        )?;
        let bounds = Bounds {
            wait: COMMAND_WAIT,
            total: COMMAND_WAIT,
        };
        decode("POST /commands/execute", &exchange(request, bounds).await?)
    }

    /// `POST /chat`: send `message` to `thread_id` and read the turn as it
    /// streams. A refusal before the stream starts (401, 403, 404, 409, 413,
    /// 422, 429) is [`Error::Rejected`] with the server's message and, for
    /// 429, its retry delay.
    ///
    /// A message sent while a turn holds the thread is this same request,
    /// on a connection of its own beside the turn's stream: the server
    /// queues it, and its own stream says so (`prompt_queued`, then what
    /// became of it). The payloads come out as they are; which of them
    /// count is the state core's to decide.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a thread id the server could not address;
    /// [`Error::Protocol`] when a success is not an event stream; otherwise
    /// any [`Error`]. Check [`Error::delivery`] before sending the message
    /// again.
    pub async fn chat(&self, thread_id: &str, message: &str) -> Result<EventStream, Error> {
        self.chat_with_attachments(thread_id, message, &[]).await
    }

    /// [`Client::chat`] with files. The body carries `attachments` only
    /// when there are any. A message the server refuses for its files is
    /// [`Error::Rejected`] with status 413 and the server's `detail.code`
    /// (`attachment_too_large`, `too_many_images`,
    /// `attachments_total_too_large`); those details carry no `message`, so
    /// the rejection's message is the detail object as JSON, limits
    /// included.
    ///
    /// # Errors
    ///
    /// As [`Client::chat`].
    pub async fn chat_with_attachments(
        &self,
        thread_id: &str,
        message: &str,
        attachments: &[Attachment],
    ) -> Result<EventStream, Error> {
        check_id("thread id", thread_id)?;
        let request = self.post_json(
            "/chat",
            &ChatRequest {
                message,
                thread_id,
                attachments,
                client: "cli",
                supports_reclaim_offers: true,
            },
        )?;
        self.open_stream(request, self.chat_response_wait).await
    }

    /// `GET /threads/{id}/turn/stream?from_seq=..[&turn_id=..]`: rejoin the
    /// thread's interactive turn (`turn_id`; with `None`, whichever turn the
    /// thread last ran) after its stream was lost. The server replays the
    /// turn's payloads whose `seq` is above `from_seq`, byte for byte as
    /// first sent, then follows the turn live; the stream opens with a
    /// `turn_attach` frame. A read: it never claims the thread.
    ///
    /// # Errors
    ///
    /// [`Error::Rejected`] with status 404 when there is no such turn to
    /// rejoin (none ran lately, its buffer expired, or the thread has run
    /// another turn since) and 410 when the server no longer holds every
    /// payload after `from_seq`: either way the turn cannot be rejoined.
    /// Otherwise as [`Client::chat`].
    pub async fn attach(
        &self,
        thread_id: &str,
        turn_id: Option<&str>,
        from_seq: u64,
    ) -> Result<EventStream, Error> {
        let from_seq = from_seq.to_string();
        let mut query = vec![("from_seq", from_seq.as_str())];
        if let Some(turn_id) = turn_id.filter(|id| !id.is_empty()) {
            query.push(("turn_id", turn_id));
        }
        let url = self.url(&format!("{}/turn/stream", thread_path(thread_id)?), &query);
        self.open_stream(self.http.get(url), self.plain.wait).await
    }

    /// `GET /autonomous/stream`: the account's feed (turns that started
    /// elsewhere, title changes, approvals waiting, `cli_config` commands).
    /// It subscribes as [`client_id`], so the server leaves out the events
    /// this process caused itself, and names the act-as user as `user_id`
    /// when there is one (the header is what the server goes by; without
    /// one, the token decides whose feed it is).
    ///
    /// The feed stays open until the server or the connection ends it. The
    /// server writes a keepalive after 10 s of silence, so only the stream
    /// idle bound applies.
    ///
    /// # Errors
    ///
    /// As [`Client::chat`].
    pub async fn feed(&self) -> Result<EventStream, Error> {
        let mut query = Vec::with_capacity(2);
        if let Some(user) = &self.act_as {
            query.push(("user_id", user.as_str()));
        }
        query.push(("client_id", client_id()));
        let url = self.url("/autonomous/stream", &query);
        self.open_stream(self.http.get(url), self.plain.wait).await
    }

    /// `POST /cli-config/{command_id}/result`: this client's answer to a
    /// `cli_config` command from the feed, the body as the server's schema
    /// has it (`ok`, `status`, and `data` or `error`). With several clients
    /// connected the first answer wins; a later one is accepted and changes
    /// nothing.
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for a command id the server could not address
    /// (empty, `.`, `..`); otherwise any [`Error`]. A body the server's
    /// schema refuses is [`Error::Rejected`] with status 422.
    pub async fn cli_config_result(&self, command_id: &str, body: &Value) -> Result<(), Error> {
        let path = format!("/cli-config/{}/result", segment("command id", command_id)?);
        exchange(self.post_json(&path, body)?, self.plain)
            .await
            .map(drop)
    }

    /// `GET /threads/{id}/history?include_internal=false&include_hidden_anchors=true`:
    /// [`Client::history`] plus a stub (`{"role": "user", "hidden": true,
    /// "content": "", "message_id": ...}`) for each user message the default
    /// history hides, such as an autonomous turn's wakeup, so the message a
    /// running turn answers can be found. A stub shifts the positional `id`
    /// of every entry after it.
    ///
    /// # Errors
    ///
    /// As [`Client::history`].
    pub async fn history_with_anchors(&self, thread_id: &str) -> Result<History, Error> {
        self.get_json(
            &format!("{}/history", thread_path(thread_id)?),
            &[
                ("include_internal", "false"),
                ("include_hidden_anchors", "true"),
            ],
        )
        .await
    }

    /// `GET /hooks/approvals`: the tool calls held for a decision the caller
    /// may give (an admin's include every account's). Each entry as the
    /// server wrote it; entries that are not objects are left out.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn hook_approvals(&self) -> Result<Vec<Value>, Error> {
        self.approvals("/hooks/approvals").await
    }

    /// `GET /llm/fallback-approvals`: the model swaps waiting for consent,
    /// as [`Client::hook_approvals`] gives them.
    ///
    /// # Errors
    ///
    /// Any [`Error`].
    pub async fn fallback_approvals(&self) -> Result<Vec<Value>, Error> {
        self.approvals("/llm/fallback-approvals").await
    }

    /// `POST /hooks/approvals/{record_id}/resolve` with `{"approved": ...}`
    /// and `note` when given (at most 500 characters, or the server answers
    /// 422).
    ///
    /// # Errors
    ///
    /// [`Error::Invalid`] for an id the server could not address; otherwise
    /// any [`Error`] but the two refusals [`Resolution`] names.
    pub async fn resolve_hook_approval(
        &self,
        record_id: &str,
        approved: bool,
        note: Option<&str>,
    ) -> Result<Resolution, Error> {
        let path = format!(
            "/hooks/approvals/{}/resolve",
            segment("approval id", record_id)?
        );
        let mut body = serde_json::json!({ "approved": approved });
        if let Some(note) = note {
            body["note"] = Value::from(note);
        }
        self.resolve(&path, &body).await
    }

    /// `POST /llm/fallback-approvals/{record_id}/resolve`: swap (`approved`)
    /// or not. `hold_seconds` is how long the fallback holds (the server's
    /// default when `None`; at most 604,800), `hold_permanent` holds it
    /// until reverted and wins over `hold_seconds`; both are ignored on a
    /// decline. `note` as for [`Client::resolve_hook_approval`].
    ///
    /// # Errors
    ///
    /// As [`Client::resolve_hook_approval`].
    pub async fn resolve_fallback_approval(
        &self,
        record_id: &str,
        approved: bool,
        hold_seconds: Option<u64>,
        hold_permanent: bool,
        note: Option<&str>,
    ) -> Result<Resolution, Error> {
        let path = format!(
            "/llm/fallback-approvals/{}/resolve",
            segment("prompt id", record_id)?
        );
        let mut body = serde_json::json!({
            "approved": approved,
            "hold_permanent": hold_permanent,
        });
        if let Some(seconds) = hold_seconds {
            body["hold_seconds"] = Value::from(seconds);
        }
        if let Some(note) = note {
            body["note"] = Value::from(note);
        }
        self.resolve(&path, &body).await
    }

    async fn approvals(&self, path: &str) -> Result<Vec<Value>, Error> {
        let body: Value = self.get_json(path, &[]).await?;
        Ok(match body.get("approvals") {
            Some(Value::Array(rows)) => {
                rows.iter().filter(|row| row.is_object()).cloned().collect()
            }
            _ => Vec::new(),
        })
    }

    async fn resolve(&self, path: &str, body: &Value) -> Result<Resolution, Error> {
        match exchange(self.post_json(path, body)?, self.plain).await {
            // The answer's body (record id, decision) adds nothing.
            Ok(_) => Ok(Resolution::Resolved),
            Err(Error::Rejected(rejection)) if rejection.status == 404 => Ok(Resolution::Gone),
            Err(Error::Rejected(rejection)) if rejection.status == 409 => Ok(Resolution::Stale),
            Err(error) => Err(error),
        }
    }

    /// Sends a request whose success is an event stream and waits up to
    /// `wait` for its answer to begin. A refusal's body is read within the
    /// plain bounds.
    async fn open_stream(
        &self,
        request: reqwest::RequestBuilder,
        wait: Duration,
    ) -> Result<EventStream, Error> {
        let request = request.header(ACCEPT, "text/event-stream");
        let response = begin(request, (Instant::now() + wait, wait)).await?;
        if !response.status().is_success() {
            return Err(reject(response, &Clock::start(self.plain)).await);
        }
        EventStream::open(response, self.stream_idle)
    }

    /// The URL of `path` (already escaped) under the base URL, with `query`
    /// form-encoded: any value is safe there, a server-supplied id included.
    fn url(&self, path: &str, query: &[(&str, &str)]) -> Url {
        let mut url = self.base.clone();
        let joined = format!("{}{path}", url.path().trim_end_matches('/'));
        url.set_path(&joined);
        if !query.is_empty() {
            url.query_pairs_mut().extend_pairs(query);
        }
        url
    }

    async fn get_json<T: DeserializeOwned>(
        &self,
        path: &str,
        query: &[(&str, &str)],
    ) -> Result<T, Error> {
        let request = self.http.get(self.url(path, query));
        let body = exchange(request, self.plain).await?;
        decode(&format!("GET {path}"), &body)
    }

    /// The request that posts `body` as JSON to `path` (already escaped).
    fn post_json(
        &self,
        path: &str,
        body: &impl Serialize,
    ) -> Result<reqwest::RequestBuilder, Error> {
        let body = serde_json::to_vec(body).map_err(|error| Error::Invalid(error.to_string()))?;
        Ok(self
            .http
            .post(self.url(path, &[]))
            .header(CONTENT_TYPE, "application/json")
            .body(body))
    }
}

/// The detail code of the withdraw route's own 404.
const NOT_QUEUED: &str = "prompt_not_queued";

/// What [`Client::withdraw`] found.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Withdrawal {
    /// It was still queued and now no turn will read it. Its own stream
    /// ends with error `withdrawn`.
    Withdrawn,
    /// The server no longer queues it: a turn took it, or a stop or a
    /// failure removed it. Its own stream says which.
    NotQueued,
}

/// What answering a prompt ([`Client::resolve_hook_approval`],
/// [`Client::resolve_fallback_approval`]) came to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Resolution {
    /// The waiting turn took the answer.
    Resolved,
    /// 404: no such prompt for this caller: answered elsewhere, timed out,
    /// or its turn ended (the server deletes it on each), or never theirs.
    Gone,
    /// 409: it was still on record but nothing waited on it any more (left
    /// by a restart); the server dropped it and published the outcome
    /// `stale`.
    Stale,
}

/// A download whose answer has begun ([`Client::download`]).
pub struct Download {
    response: reqwest::Response,
    clock: Clock,
    limit: u64,
    read: u64,
    /// As the server named it, else `application/octet-stream`. Unsanitized.
    pub content_type: String,
}

impl fmt::Debug for Download {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Download")
            .field("read", &self.read)
            .field("limit", &self.limit)
            .field("content_type", &self.content_type)
            .finish_non_exhaustive()
    }
}

impl Download {
    /// The next part of the file; `None` at its end.
    ///
    /// # Errors
    ///
    /// [`Error::Protocol`] once the file passes the limit; a bound running
    /// out or the connection failing as for any request.
    pub async fn chunk(&mut self) -> Result<Option<Vec<u8>>, Error> {
        let Some(chunk) = next_chunk(&mut self.response, &self.clock).await? else {
            return Ok(None);
        };
        let chunk = chunk.as_ref();
        self.read = self.read.saturating_add(chunk.len() as u64);
        if self.read > self.limit {
            return Err(too_large(self.limit));
        }
        Ok(Some(chunk.to_vec()))
    }
}

fn too_large(limit: u64) -> Error {
    let bound = if limit >= 1 << 20 && limit.is_multiple_of(1 << 20) {
        format!("{} MB", limit >> 20)
    } else {
        format!("{limit} bytes")
    };
    Error::Protocol(format!("the file is larger than {bound}"))
}

/// Sends a request and reads its whole answer within `bounds`. A non-success
/// status becomes [`Error::Rejected`].
async fn exchange(request: reqwest::RequestBuilder, bounds: Bounds) -> Result<Vec<u8>, Error> {
    let clock = Clock::start(bounds);
    let mut response = begin(request, clock.next()).await?;
    if !response.status().is_success() {
        return Err(reject(response, &clock).await);
    }
    let too_large = || Error::Protocol(format!("the answer is larger than {} MB", MAX_BODY >> 20));
    let mut body = Vec::new();
    while let Some(chunk) = next_chunk(&mut response, &clock).await? {
        if body.len() + chunk.as_ref().len() > MAX_BODY {
            return Err(too_large());
        }
        body.extend_from_slice(chunk.as_ref());
    }
    Ok(body)
}

/// Sends a request and waits, until `until`, for its answer to begin.
async fn begin(
    request: reqwest::RequestBuilder,
    (until, bound): (Instant, Duration),
) -> Result<reqwest::Response, Error> {
    match timeout_at(until, request.send()).await {
        Ok(Ok(response)) => Ok(response),
        Ok(Err(error)) if error.is_builder() => Err(Error::Invalid(root_cause(error))),
        Ok(Err(error)) if error.is_connect() && is_tls(&error) => {
            Err(Error::Tls(root_cause(error)))
        }
        Ok(Err(error)) if error.is_connect() => Err(Error::Unreachable(root_cause(error))),
        Ok(Err(error)) => Err(Error::Transport {
            reason: root_cause(error),
            answer_began: false,
        }),
        Err(_) => Err(Error::TimedOut {
            after: bound,
            answer_began: false,
        }),
    }
}

/// The next part of an answer that has begun; `None` at its end.
async fn next_chunk(
    response: &mut reqwest::Response,
    clock: &Clock,
) -> Result<Option<impl AsRef<[u8]> + use<>>, Error> {
    let (until, bound) = clock.next();
    match timeout_at(until, response.chunk()).await {
        Ok(Ok(chunk)) => Ok(chunk),
        Ok(Err(error)) => Err(Error::Transport {
            reason: root_cause(error),
            answer_began: true,
        }),
        Err(_) => Err(Error::TimedOut {
            after: bound,
            answer_began: true,
        }),
    }
}

/// A non-success answer: its status, `Retry-After`, and as much of the body
/// as can be read within the bounds and the cap. The status alone is still
/// an answer when the body cannot be read.
async fn reject(mut response: reqwest::Response, clock: &Clock) -> Error {
    let status = response.status().as_u16();
    let retry_after = response
        .headers()
        .get(RETRY_AFTER)
        .and_then(|value| value.to_str().ok())
        .map(str::to_owned);
    let mut body = Vec::new();
    let whole = loop {
        match next_chunk(&mut response, clock).await {
            Ok(Some(chunk)) => body.extend_from_slice(chunk.as_ref()),
            Ok(None) => break true,
            Err(_) => break false,
        }
        if body.len() > MAX_REJECTION_BODY {
            body.truncate(MAX_REJECTION_BODY);
            break false;
        }
    };
    Error::Rejected(Rejection::new(status, retry_after.as_deref(), &body, whole))
}

fn decode<T: DeserializeOwned>(request: &str, body: &[u8]) -> Result<T, Error> {
    serde_json::from_slice(body).map_err(|error| Error::Protocol(format!("{request}: {error}")))
}

fn bounded(bound: Duration) -> Duration {
    bound.min(LONGEST_BOUND)
}

/// `text` checked as a [`Client`] checks its base URL, normalized as
/// [`Client::base_url`] gives it, without building a client: for an address
/// the user types, before anything is sent there.
///
/// # Errors
///
/// [`Error::Invalid`], as [`Client::new`] refuses the address.
pub fn check_base_url(text: &str) -> Result<String, Error> {
    Ok(base_url(text)?.as_str().trim_end_matches('/').to_owned())
}

/// Whether `text` is an address on this machine, as [`Client::is_local`]
/// decides it; false for an address [`check_base_url`] refuses.
#[must_use]
pub fn is_loopback_url(text: &str) -> bool {
    base_url(text).is_ok_and(|url| is_loopback(&url))
}

/// `text` as an address may be shown: no user name, password, query or
/// fragment, any of which may be a secret. An address [`check_base_url`]
/// takes has none; one it refuses is still named to the user. Not cleaned
/// for a terminal.
#[must_use]
pub fn shown_address(text: &str) -> String {
    let text = text.trim();
    if let Ok(mut url) = Url::parse(text)
        && url.set_username("").is_ok()
        && url.set_password(None).is_ok()
    {
        url.set_query(None);
        url.set_fragment(None);
        return url.as_str().trim_end_matches('/').to_owned();
    }
    // No URL with a host: whatever comes before an `@` may be a password,
    // whatever characters it holds.
    let host = text.rsplit_once('@').map_or(text, |(_, host)| host);
    let end = host.find(['?', '#']).unwrap_or(host.len());
    host[..end].trim_end_matches('/').to_owned()
}

/// The base URL, checked. Its text is never echoed: it could hold a
/// password.
fn base_url(text: &str) -> Result<Url, Error> {
    let invalid = || {
        Error::Invalid(
            "it must start with http:// or https:// and hold no query or fragment".to_owned(),
        )
    };
    let url = Url::parse(text.trim()).map_err(|_| invalid())?;
    if !matches!(url.scheme(), "http" | "https")
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(invalid());
    }
    if !url.username().is_empty() || url.password().is_some() {
        // reqwest would send them as `Authorization: Basic` in place of the
        // token.
        return Err(Error::Invalid(
            "it must not hold a user name or a password; the token is what signs in".to_owned(),
        ));
    }
    Ok(url)
}

fn is_loopback(url: &Url) -> bool {
    let host = url.host_str().unwrap_or_default();
    host.eq_ignore_ascii_case("localhost")
        || host
            .trim_start_matches('[')
            .trim_end_matches(']')
            .parse::<IpAddr>()
            .is_ok_and(|address| address.is_loopback())
}

/// Ids the server could not address by path (`what` names the kind) are
/// refused everywhere, so no call creates a thread the others cannot reach.
/// URL parsing resolves `.` and `..` (escaped or not) as dot segments, so
/// they could only reach another path; an empty thread id would make the
/// server pick one.
fn check_id(what: &str, id: &str) -> Result<(), Error> {
    if matches!(id, "" | "." | "..") {
        return Err(Error::Invalid(format!(
            "{id:?} cannot be a {what}: the backend could not address it"
        )));
    }
    Ok(())
}

/// `/threads/<id>`.
fn thread_path(thread_id: &str) -> Result<String, Error> {
    Ok(format!("/threads/{}", segment("thread id", thread_id)?))
}

/// An id as one percent-encoded path segment: everything but unreserved
/// characters is escaped, so `a/b c?d` stays one segment and cannot start a
/// query.
fn segment(what: &str, id: &str) -> Result<String, Error> {
    check_id(what, id)?;
    let mut segment = String::with_capacity(id.len());
    for byte in id.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            segment.push(char::from(byte));
        } else {
            // Writing to a String cannot fail.
            let _ = write!(segment, "%{byte:02X}");
        }
    }
    Ok(segment)
}

/// A TLS failure anywhere in the cause chain. The handshake error arrives
/// inside `io::Error`s, whose `source` skips the error they wrap, so those
/// are opened by hand.
fn is_tls(error: &(dyn std::error::Error + 'static)) -> bool {
    let mut cause = Some(error);
    while let Some(current) = cause {
        if current.is::<rustls::Error>() {
            return true;
        }
        if let Some(inner) = current
            .downcast_ref::<std::io::Error>()
            .and_then(std::io::Error::get_ref)
            && is_tls(inner)
        {
            return true;
        }
        cause = current.source();
    }
    false
}

/// The innermost cause of a transport error as the end of a sentence
/// (`connection refused`), without the URL, which reqwest would otherwise
/// print, and without the system's error number.
pub(crate) fn root_cause(error: reqwest::Error) -> String {
    let error = error.without_url();
    let mut cause: &dyn std::error::Error = &error;
    while let Some(next) = cause.source() {
        cause = next;
    }
    let text = cause.to_string();
    let text = without_os_code(&text);
    // Lower case, unless the first word is an abbreviation.
    let mut characters = text.chars();
    match (characters.next(), characters.next()) {
        (Some(first), Some(second)) if second.is_lowercase() => {
            format!("{}{}", first.to_lowercase(), &text[first.len_utf8()..])
        }
        _ => text.to_owned(),
    }
}

/// TLS uses rustls on the ring provider. Installed once for the process;
/// when something else installed a provider first, reqwest uses that one.
#[expect(
    deprecated,
    reason = "rustls 0.23.48 deprecated ring for lacking post-quantum key exchange; \
              ring is kept because aws-lc-rs adds a C and assembly build to every target \
              (`deny.toml` bans it)"
)]
fn install_crypto_provider() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        let _ = rustls::crypto::ring::default_provider().install_default();
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_thread_id_is_one_escaped_segment() {
        assert_eq!(thread_path("a/b c?d").unwrap(), "/threads/a%2Fb%20c%3Fd");
        assert_eq!(thread_path("50%#é").unwrap(), "/threads/50%25%23%C3%A9");
        assert_eq!(thread_path("Az09-._~").unwrap(), "/threads/Az09-._~");
        assert_eq!(thread_path("...").unwrap(), "/threads/...");
    }

    #[test]
    fn dot_segments_and_the_empty_id_are_refused() {
        for id in ["", ".", ".."] {
            assert!(matches!(thread_path(id), Err(Error::Invalid(_))), "{id:?}");
        }
    }

    #[test]
    fn a_base_url_keeps_its_prefix_and_loses_its_trailing_slash() {
        let normalized = |text| {
            Client::new(ClientConfig::new(text))
                .unwrap()
                .base_url()
                .to_owned()
        };
        assert_eq!(
            normalized("http://localhost:8000/"),
            "http://localhost:8000"
        );
        assert_eq!(
            normalized(" https://example.invalid/nymeria/ "),
            "https://example.invalid/nymeria"
        );
        for bad in [
            "localhost:8000",
            "ftp://host",
            "http://host/?a=1",
            "http://host/#x",
            "",
        ] {
            assert!(matches!(base_url(bad), Err(Error::Invalid(_))), "{bad:?}");
        }
    }

    #[test]
    fn a_query_value_is_escaped_whole_and_the_prefix_is_kept() {
        let client = Client::new(ClientConfig::new("http://127.0.0.1:1/prefix/")).unwrap();
        let url = client.url(
            "/threads/t/turn/stream",
            &[("turn_id", "a&b=c d#e/?é+"), ("from_seq", "3")],
        );
        assert_eq!(
            url.as_str(),
            "http://127.0.0.1:1/prefix/threads/t/turn/stream\
             ?turn_id=a%26b%3Dc+d%23e%2F%3F%C3%A9%2B&from_seq=3"
        );
        assert_eq!(
            client.url("/health", &[]).as_str(),
            "http://127.0.0.1:1/prefix/health"
        );
    }

    #[test]
    fn only_localhost_and_loopback_addresses_are_loopback() {
        let loopback = |text| is_loopback(&Url::parse(text).unwrap());
        for host in [
            "http://localhost:8000",
            "http://LocalHost",
            "http://127.0.0.1:8000",
            "http://127.200.3.4",
            "http://[::1]:8000",
        ] {
            assert!(loopback(host), "{host}");
        }
        for host in [
            "http://example.com",
            "http://localhost.example.com",
            "http://10.0.0.1",
            "http://[::2]",
            "http://128.0.0.1",
        ] {
            assert!(!loopback(host), "{host}");
        }
    }

    #[test]
    fn the_client_id_is_fixed_for_the_process() {
        assert_eq!(client_id(), client_id());
        assert!(client_id().starts_with("nym-"));
        assert_eq!(client_id().len(), 36);
    }
}
