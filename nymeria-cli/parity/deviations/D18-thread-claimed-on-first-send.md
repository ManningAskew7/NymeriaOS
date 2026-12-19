# D18: thread claimed on first send

- **Area:** Lifecycle
- **Status:** planned
- **State:** One-shot (`-m`) and the read-only view are built and tested in milestone 1; the interactive send comes with the composer.

## Python client

Claims a new thread on every launch, before anything is sent, so a launch that is closed again leaves an empty thread behind. A claim that fails is ignored and the message is sent anyway.

## Rust client

A launch that sends nothing asks the backend only to read: it creates and claims nothing. A new thread is claimed when its first message is about to be sent. If that claim is refused, the message is not sent and the run ends with the reason.

## Why

No empty threads. And a thread that could not be claimed for the terminal would otherwise be created unclaimed by the send, which is the state the claim exists to prevent.
