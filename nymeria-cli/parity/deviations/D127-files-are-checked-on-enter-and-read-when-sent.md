# D127: a message's files are checked on Enter and read when it is sent; a refused message comes back

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4, lane C. `nym-cli` `attach_io.rs` (the disk: `Check::run`, `read_files`), `chat/model/attach.rs` (Enter, `checked`, the paths kept per message), `chat/model/steer.rs` (`submit_message`, `start`), `turn_io.rs` (reading, `attachment_error`, `too_large`), `chat/model.rs` (`turn_ended`: hand back on `NotSent` or `queue_image_attachments_unsupported`). Tests: `attach_io/tests.rs`, `chat/model/tests/attach.rs`, `turn_io.rs` (`a_messages_files_are_read_when_it_is_sent_and_go_in_its_request`, `a_file_that_cannot_be_read_sends_nothing_and_says_why`, `a_message_the_server_refuses_for_its_files_says_so_from_the_code`, `each_refusal_code_has_its_sentence_and_a_limit_reads_as_a_size`), `tests/attach_pty.rs` (`a_message_with_a_file_arrives_with_it_and_its_bytes_go_nowhere_else`, `a_path_that_names_no_file_keeps_the_draft_and_says_why`).

## Python client

`input.py` `parse_composer_submission` reads every file on Enter, on the event loop, and the submission holds the bytes until it is sent, also while it waits behind a turn. A 413 (`attachment_too_large`, `too_many_images`, `attachments_total_too_large`, whose detail has no message) and a busy thread's refusal of images (`queue_image_attachments_unsupported`) end the turn as errors; the message is not given back.

## Rust client

- Enter asks the disk off the event loop which tokens name files and whether each may be sent (it exists, is a file, opens, its type and size are accepted), in Python's order and words; nothing is read and nothing is taken until it answers. A problem keeps the draft and says the first one. A message typed while an answer is out stays in the composer (`Not sent yet: ...`), so it cannot overtake the one before.
- The message holds paths. Its files are read when its request is made (by the turn's driver, off the event loop, before a new thread is claimed), so a message that waited sends the files as they are then; one that changed past its cap or went meanwhile sends nothing and comes back to the composer as typed, its tokens included, with the reason under its echo.
- A 413 is said in words made from its code and limits (`The server refused the message: big.png is larger than the 5 MB an image may be for claude-x.`), and the message comes back as typed; so does one a busy thread refused for its images.
- A message with files never goes into a running turn (the backend's queue cannot carry them): it waits and starts a turn of its own, as a leading `@` or `/` does.
- File bytes go into the request and nowhere else: not the transcript (a pill with the name and type), the history file (the line as typed), a notice, `Debug` (`Attachment` prints name, type and size) or `/details`.

## Why

Reading files on the loop freezes typing on a slow disk, and holding bytes for a message that waits keeps megabytes in memory for nothing. A refusal the user cannot act on is lost work: the message and its files come back with the reason.
