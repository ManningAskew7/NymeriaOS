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
    DEFAULT_REQUEST_DEADLINE, DEFAULT_REQUEST_IDLE, DEFAULT_STREAM_IDLE, client_id,
};
pub use error::{Delivery, Error, Rejection};
pub use stream::{EventStream, Payload, StreamItem};
pub use version::{MIN_BACKEND_VERSION, VersionWarning, version_warning};
pub use wire::{
    CommandLevel, CommandOutcome, Health, History, Identity, RestoredPrompt, Section, StopOutcome,
    StopStatus, ThreadOverview, ThreadStatus, ThreadSummary, ThreadTeam, TurnState, TurnStatus,
};
