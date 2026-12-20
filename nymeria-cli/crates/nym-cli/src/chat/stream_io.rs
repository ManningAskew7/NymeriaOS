//! The session's chat requests, each driven by `turn_io` and keyed by the
//! steering machine's id for its message: the turn on screen, a turn a
//! switch left, and messages sent into the running turn, read side by side.
//! Their updates arrive through one channel, each stream's in order.

use std::collections::HashMap;

use nym_core::steering::MessageId;
use nym_protocol::{Client, Delivery};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

use crate::turn_io::{self, TurnEnd, TurnRequest, TurnUpdate};

pub struct Streams {
    sender: mpsc::UnboundedSender<(MessageId, TurnUpdate)>,
    updates: mpsc::UnboundedReceiver<(MessageId, TurnUpdate)>,
    readers: HashMap<MessageId, JoinHandle<()>>,
}

impl Streams {
    pub fn new() -> Self {
        let (sender, updates) = mpsc::unbounded_channel();
        Self {
            sender,
            updates,
            readers: HashMap::new(),
        }
    }

    /// Starts driving `request`. A driver gone without a word ends its turn
    /// with nothing known.
    pub fn start(&mut self, id: MessageId, client: Client, request: TurnRequest) {
        let mut turn = turn_io::spawn(client, request);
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

    /// The next update of any stream. Never `None`: this holds a sender.
    pub async fn next(&mut self) -> Option<(MessageId, TurnUpdate)> {
        self.updates.recv().await
    }

    /// The stream ended: nothing more comes from it.
    pub fn ended(&mut self, id: MessageId) {
        self.readers.remove(&id);
    }

    /// Stops reading the stream: its request goes on on the server.
    /// Updates already on their way are for an id the session has let go.
    pub fn release(&mut self, id: MessageId) {
        if let Some(reader) = self.readers.remove(&id) {
            reader.abort();
        }
    }
}

impl Drop for Streams {
    fn drop(&mut self) {
        for reader in self.readers.values() {
            reader.abort();
        }
    }
}
