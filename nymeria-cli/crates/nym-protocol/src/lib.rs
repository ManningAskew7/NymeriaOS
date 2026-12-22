//! Wire layer of the Nymeria terminal client: SSE framing, the wire types,
//! and the typed API client.
//!
//! Stream payloads leave this crate as their exact text plus `seq`; turning
//! them into events is `nym-core`'s job, so this crate does not depend on it.

mod client;
mod error;
pub mod sse;
mod stream;
mod version;
mod wire;

pub use client::{
    Client, ClientConfig, DEFAULT_CHAT_RESPONSE_WAIT, DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_REQUEST_DEADLINE, DEFAULT_REQUEST_IDLE, DEFAULT_STREAM_IDLE, Download, Resolution,
    Withdrawal, check_base_url, client_id, is_loopback_url, shown_address,
};
pub use error::{Delivery, Error, Rejection, without_os_code};
pub use stream::{EventStream, Payload, StreamItem};
pub use version::{MIN_BACKEND_VERSION, VersionWarning, version_warning};
pub use wire::{
    Attachment, CommandLevel, CommandOutcome, Health, History, Identity, IssuedToken,
    RestoredPrompt, Section, StopOutcome, StopStatus, ThreadOverview, ThreadStatus, ThreadSummary,
    ThreadTeam, TokenInfo, TurnState, TurnStatus,
};
