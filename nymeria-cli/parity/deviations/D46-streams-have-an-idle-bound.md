# D46: requests and streams are bounded

- **Area:** Transport
- **Status:** implemented
- **State:** Built and tested in `nym-protocol`; user-facing since milestone 1.

## Python client

Allows 300 seconds without data on the chat request and has no bound at all on its other event streams. A connection that died without a reset can hang the turn for minutes, or for good. Response bodies are read whole, whatever their size.

## Rust client

- An event stream that has started and then delivers no bytes for 60 seconds ends with an idle timeout, which the turn protocol treats like a dropped connection. The server sends a keepalive comment every 25 seconds, and keepalives count as data.
- The answer to a sent message may take 150 seconds to begin (the server can hold a turn in its admission queue before the stream opens).
- Plain requests: 10 seconds to connect, 30 seconds per read, 120 seconds in all. A forwarded command may take 300 seconds, because some commands run work before they answer.
- One answer, and one stream line, is capped at 32 MiB; a refusal's body at 64 KiB. Larger is a protocol error, not memory.

## Why

A dead connection should be detected, then recovered by re-attaching, not waited out. Two missed keepalives plus slack is the shortest bound that a healthy stream cannot hit. The caps keep a broken or hostile server from exhausting the client.
