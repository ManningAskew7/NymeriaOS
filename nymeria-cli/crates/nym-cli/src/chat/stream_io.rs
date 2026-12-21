//! The session's turn streams, each driven by `turn_io` and read side by
//! side: its chat requests, keyed by the steering machine's id for their
//! message (the turn on screen, a turn a switch left, messages sent into
//! the running turn), and the turns this client did not start, keyed by
//! the watcher's ticket. Their updates arrive through one channel per set,
//! each stream's in order.

use std::collections::HashMap;
use std::hash::Hash;

use nym_protocol::Delivery;
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

use crate::turn_io::{TurnEnd, TurnHandle, TurnUpdate};

pub struct Streams<K> {
    sender: mpsc::UnboundedSender<(K, TurnUpdate)>,
    updates: mpsc::UnboundedReceiver<(K, TurnUpdate)>,
    readers: HashMap<K, JoinHandle<()>>,
}

impl<K: Copy + Eq + Hash + Send + 'static> Streams<K> {
    pub fn new() -> Self {
        let (sender, updates) = mpsc::unbounded_channel();
        Self {
            sender,
            updates,
            readers: HashMap::new(),
        }
    }

    /// Starts reading `turn`. A driver gone without a word ends its turn
    /// with nothing known.
    pub fn start(&mut self, id: K, mut turn: TurnHandle) {
        let sender = self.sender.clone();
        let reader = tokio::spawn(async move {
            let mut ended = false;
            while let Some(update) = turn.next().await {
                ended = matches!(update, TurnUpdate::Ended(_));
                let _ = sender.send((id, update));
            }
            if !ended {
                let end = TurnEnd {
                    delivery: Delivery::Unanswered,
                };
                let _ = sender.send((id, TurnUpdate::Ended(end)));
            }
        });
        self.readers.insert(id, reader);
    }

    /// A stream that cannot be opened (no connection): it ends at once,
    /// with nothing known.
    pub fn end_now(&mut self, id: K) {
        let end = TurnEnd {
            delivery: Delivery::NotSent,
        };
        let _ = self.sender.send((id, TurnUpdate::Ended(end)));
    }

    /// The next update of any stream. Never `None`: this holds a sender.
    pub async fn next(&mut self) -> Option<(K, TurnUpdate)> {
        self.updates.recv().await
    }

    /// The stream ended: nothing more comes from it.
    pub fn ended(&mut self, id: K) {
        self.readers.remove(&id);
    }

    /// Stops reading the stream: its request goes on on the server.
    /// Updates already on their way are for an id the session has let go.
    pub fn release(&mut self, id: K) {
        if let Some(reader) = self.readers.remove(&id) {
            reader.abort();
        }
    }
}

impl<K> Drop for Streams<K> {
    fn drop(&mut self) {
        for reader in self.readers.values() {
            reader.abort();
        }
    }
}
