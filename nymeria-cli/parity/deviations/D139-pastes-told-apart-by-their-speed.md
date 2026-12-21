# D139: pastes told apart by their speed

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 6, lane PW. `nym-core` `composer/burst.rs` (`PasteBursts`, `KEY_GAP`, `MIN_KEYS`, `QUIET`), `nym-term` `caps.rs` (`TerminalInfo::paste_bursts`, `NYM_PASTE_BURST`), `io.rs` (`InputStream::next_batch`: keys that arrived together are handled at one moment), `nym-cli` `chat/model.rs` (after the Escape filter; `tick` hands on a paste that went quiet), `chat/mod.rs` (one clock reading a batch), `chat/model/doctor.rs` (the `Pastes` row). Tests: `composer/burst.rs`, `caps.rs` (`paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`), `chat/model/tests/pastes.rs`, `tests/paste_pty.rs` (`keys_typed_out_faster_than_typing_are_one_paste_and_its_line_break_sends_nothing`).

## Python client

prompt_toolkit relies on bracketed paste. Where the terminal sends a paste as plain keys, its first line break is Enter and sends the first line.

## Rust client

Where no paste event arrives, keys that come faster than a person types are collected and inserted as one paste: one edit, a large one collapsed (D29), and Enter inside it is a line break, never a submit. The rule, on arrival times:

- a key that adds text (a character, Enter, Ctrl+J, Tab) is held for 8 ms (`KEY_GAP`, Codex's character interval); each such key sooner than that joins the run;
- a run of 3 keys (`MIN_KEYS`) is a paste, which then takes every key until 60 ms pass without one (`QUIET`, Codex's Windows idle timeout, long enough for a paste delivered in pieces). A key that adds no text (an arrow, Backspace, a Ctrl or Alt chord) is dropped there, as cleaning drops its bytes from a bracketed paste;
- a shorter run is handed on key by key, in order, so fast typing followed by Enter still sends;
- the same key again while it is all the run holds starts the run afresh: a held key's repeats never make a paste;
- the detector comes after the Escape filter, so the rest of a key split after its Escape is still dropped, not pasted;
- a submit cannot overtake held text: keys leave the detector in the order they came, and the only way to send is a key that passed through it.

It is on with Windows console input and on the Linux console (`TERM=linux`), where no paste event arrives, and off elsewhere, where bracketed paste delivers pastes. `NYM_PASTE_BURST=on` or `off` overrides that. A paste event switches it off for the rest of the session, since the terminal has shown that it delivers pastes. `/doctor terminal` says which it is.

Limits: every typed key waits 8 ms; a paste of fewer than 3 keys is typed (one ending in a line break sends); a paste that begins with one key repeated types those keys before the rest is pasted (the text is the same); a key repeat faster than 8 ms followed at once by another key can be read as a paste.

## Why

A paste must never send itself, whatever the terminal. Bracketed paste stays the path where the terminal has it.
