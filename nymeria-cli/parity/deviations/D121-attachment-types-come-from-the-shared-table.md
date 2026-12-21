# D121: attachment types come from the shared extension table

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4, lane A2. Built in `nym-core` `attach.rs` (`check`, `resolve`, `unreadable`); the lists, table and caps are `conformance/cli/attachments/types.json`, which `nym-core/tests/attach_fixtures.rs` (`the_type_lists_extension_table_and_caps_are_the_shared_ones`, `each_file_is_sent_or_refused_as_python_decides`, `an_unreadable_file_is_refused_with_the_reason`) and `Nymeria/tests/test_cli_attachment_fixtures.py` hold to `attachment_helpers.py`; `~user` in `attach.rs` (`a_path_is_resolved_and_printed_as_pathlib_prints_it`). The session sends files since milestone 4 lane C (`nym-cli` `attach_io.rs`; `attach_io/tests.rs` `a_file_that_cannot_be_opened_says_the_systems_reason_without_its_number`).

## Python client

`input.py` `_build_path_attachment` asks `mimetypes.guess_type`, which reads the machine's MIME database, then `attachment_helpers.build_attachment` classifies what it says, falling back to the extension table only when the database names nothing (or something generic). Measured on the reference host (Ubuntu, Python 3.12, `/etc/mime.types`): `.jpe`, `.jfif` and `.text` are sent as JPEG images and plain text, `.xyz` is refused as `chemical/x-xyz`, `.zip` as `application/zip`. `Path.expanduser` expands `~user` as well as `~`. An unreadable file's reason is Python's `OSError` text (`[Errno 13] Permission denied: '/path'`).

## Rust client

- A file's type is the extension table's answer (`EXTENSION_TYPES`, the table the bots, both GUIs and the backend's classifier share), the same on every machine. An extension the table lacks is refused with the type `unknown`: `Unsupported file type unknown (a.zip). Supported: ...`.
- `~` and `~/...` are the home directory; `~user` is not looked up and reads as a relative path.
- The reason of an unreadable file is the operating system's error without its number (`Permission denied`).
- The type lists, the caps (10 MiB images, 20 MiB documents), every other sentence and the order of the checks are Python's.

## Why

One rule for every client cannot depend on the machine it runs on, and Python's own answer does: a file one host sends is refused on another. The table is what the backend reads documents by.
