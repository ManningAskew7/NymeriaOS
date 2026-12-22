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
    Client, ClientConfig, Download, Resolution, Withdrawal, check_base_url, client_id,
    is_loopback_url, shown_address,
};
pub use error::{Delivery, Error, Rejection, without_os_code};
pub use stream::{EventStream, Payload, StreamItem};
pub use version::{MIN_BACKEND_VERSION, VersionWarning};
pub use wire::{
    Attachment, CommandLevel, CommandOutcome, Health, History, Identity, IssuedToken,
    RestoredPrompt, Section, StopOutcome, StopStatus, ThreadOverview, ThreadStatus, ThreadSummary,
    ThreadTeam, TokenInfo, TurnState, TurnStatus,
};
