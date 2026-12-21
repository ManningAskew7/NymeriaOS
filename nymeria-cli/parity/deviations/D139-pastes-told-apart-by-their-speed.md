# D139: pastes told apart by their speed

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 6, lane PW; the review fixes after it (a paste that starts with a repeated key, keys after a paste, held keys and forms opening meanwhile). `nym-core` `composer/burst.rs` (`PasteBursts`, `Released`, `paste_text`, `KEY_GAP`, `MIN_KEYS`, `QUIET`), `nym-term` `caps.rs` (`TerminalInfo::paste_bursts`, `NYM_PASTE_BURST`), `io.rs` (`InputStream::next_batch`: keys that arrived together are handled at one moment), `nym-cli` `chat/model.rs` (after the Escape filter, an Escape counted from when it was pressed; `tick` hands on a paste that went quiet; `hand_on_held`: held keys go where they were typed), `chat/model/prompts.rs` (`open_waiting_prompt` waits while keys are held), `chat/model/panels.rs` (`join_put_aside`), `chat/mod.rs` (one clock reading a batch), `chat/model/doctor.rs` (the `Pastes` row). Tests: `composer/burst.rs`, `nym-term` `io.rs` (`an_end_or_an_error_behind_a_batch_ends_the_input_after_it`), `caps.rs` (`paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`), `chat/model/tests/pastes.rs` (from `keys_faster_than_typing_are_one_paste_whose_line_breaks_submit_nothing` to `typing_read_in_one_batch_is_taken_as_a_paste_a_known_limit`), `tests/paste_pty.rs` (`keys_typed_out_faster_than_typing_are_one_paste_and_its_line_break_sends_nothing`).

## Python client

prompt_toolkit relies on bracketed paste. Where the terminal sends a paste as plain keys, its first line break is Enter and sends the first line.

## Rust client

Where no paste event arrives, keys that come faster than a person types are collected and inserted as one paste: one edit, a large one collapsed (D29), and Enter inside it is a line break, never a submit or a form's answer. The rule, on arrival times:

- a key that adds text (a character, Enter, Ctrl+J, Tab) is held for 8 ms (`KEY_GAP`, Codex's character interval); each such key sooner than that joins the run;
- a run of 3 keys (`MIN_KEYS`) is a paste, a key's back-to-back repeats counted once: a held key's repeats never make a paste (they are typed when the run ends), and a paste that starts with a blank line or two tabs is one paste from its first key. The paste then takes every key that adds text until 60 ms pass without one (`QUIET`, Codex's Windows idle timeout, long enough for a paste delivered in pieces);
- a key that adds no text (an arrow, Backspace, a Ctrl or Alt chord) pressed within 8 ms of the paste's last key came with it and is dropped, as cleaning drops its bytes from a bracketed paste, and it does not keep the paste open; one pressed later ends the paste, which goes in first, and then acts, so Ctrl+C, Escape and Ctrl+D after a paste are never lost;
- inside a paste, an Enter followed at once by Ctrl+J or Ctrl+Enter is one line break (in case the Windows console types a pasted CRLF as two keys: a guess, D140); a blank line stays two;
- a shorter run is handed on key by key, in order, so fast typing followed by Enter still sends;
- the detector comes after the Escape filter, so the rest of a key split after its Escape is still dropped, not pasted; an Escape the filter lets go counts from when it was pressed;
- a submit cannot overtake held text: keys leave the detector in the order they came, and the only way to send is a key that passed through it;
- held keys go where they were typed: no prompt's form opens while keys are held (it opens once they are handed on, with no notice for a wait nobody sees), and when a command's form opens meanwhile, what was typed into the chat draft joins the draft it put aside (at its end, as text) rather than the form's field; keys typed into a form that closes by itself meanwhile go with it.

It is on with Windows console input and on the Linux console (`TERM=linux`), where no paste event arrives, and off elsewhere, where bracketed paste delivers pastes. `NYM_PASTE_BURST=on` or `off` overrides that. A paste event switches it off for the rest of the session, since the terminal has shown that it delivers pastes. `/doctor terminal` says which it is.

Limits:

- every typed key waits 8 ms;
- a paste of fewer than 3 different keys is typed: a short one ending in a line break sends, and so does one that is nothing but one key repeated (three blank lines are three Enters);
- a key repeat faster than 8 ms followed at once by two other keys can be read as a paste;
- the arrival time is when the client read the keys: typing that queued up while the client was busy, or that a lag spike over a slow link delivered together, is read at one moment and can count as a paste, so its Enter becomes a line break and nothing is sent.

## Why

A paste must never send itself or answer a form, whatever the terminal. Bracketed paste stays the path where the terminal has it.
