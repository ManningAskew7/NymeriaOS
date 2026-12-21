# D163: Unicode is read from the locale variables, and the output is always UTF-8

- **Area:** Terminal
- **Status:** implemented
- **State:** `nym-term` `caps.rs` (`detect_unicode`); frames are Rust strings written as their UTF-8 bytes by `io.rs`, the only module that writes to the terminal. Tests: `caps.rs` (`locale_decides_unicode_and_ssh_marks_remote`). That nothing is replaced on output has no test of its own: no code path encodes to anything else.

## Python client

- `_detect_unicode_support` (`capabilities.py` lines 713 to 723) asks the stdout stream's encoding first, and only without one reads `LC_ALL`, `LC_CTYPE` and `LANG`, then the locale's preferred encoding. Python usually reports UTF-8 on stdout even under `LANG=C` (its C-locale coercion), so the client draws Unicode there.
- `replace_unencodable_output` (`capabilities.py` line 376, called from `app.py` line 376 before the REPL starts) makes stdout and stderr print `?` for any character their encoding cannot carry (a lone surrogate, or on a legacy code page anything outside it).

## Rust client

- Unicode glyphs are chosen from the first of `LC_ALL`, `LC_CTYPE`, `LANG` that is set: a value naming UTF-8 means Unicode, any other value (`C`, `POSIX`, a Latin-1 locale) means ASCII glyphs. With none set, Unicode. `--ascii` forces ASCII.
- Output is always UTF-8. Text is never re-encoded, so nothing becomes `?`; a lone surrogate cannot exist in a Rust string, and server text is cleaned on its way in (D54).

## Why

The terminal decodes what it is sent by the locale, not by the encoding a Python process picked for itself, so the locale is the better witness of what will draw. Re-encoding exists to stop Python's stream from raising; UTF-8 out of a UTF-8 string cannot fail.
