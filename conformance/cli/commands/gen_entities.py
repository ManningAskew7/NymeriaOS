"""Prints nym-core's `command/entities.rs` from Python's own HTML tables.

The Rust client reads a message for a command the way the server does
(`core/command_text.py`), and that reading starts with `html.unescape`. This
writes the tables it uses, so the two decode the same references. From the
repository root:

    python3 conformance/cli/commands/gen_entities.py > \
        nymeria-cli/crates/nym-core/src/command/entities.rs

`Nymeria/tests/test_cli_command_corpus.py` checks the file is current.
"""

from __future__ import annotations

import html.entities
from html import _invalid_charrefs  # type: ignore[attr-defined]


def lit(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if ch in '"\\':
            out.append("\\" + ch)
        elif 0x20 <= o < 0x7F:
            out.append(ch)
        else:
            out.append("\\u{%x}" % o)
    return '"' + "".join(out) + '"'


def render() -> str:
    names = sorted(html.entities.html5)
    lines: list[str] = []
    w = lines.append
    w("//! Python's HTML character references, so the command reading decodes a")
    w("//! message exactly as the server's `html.unescape` does. Generated from")
    w("//! Python's `html.entities.html5` and `html._invalid_charrefs`; do not")
    w("//! edit by hand. The recipe is in `secret.rs`.")
    w("")
    w("/// Every named reference, with and without its `;` where HTML allows the")
    w("/// bare form, sorted by name for a binary search.")
    w("#[rustfmt::skip]")
    w(f"pub(super) static NAMED: [(&str, &str); {len(names)}] = [")
    for n in names:
        w(f"    ({lit(n)}, {lit(html.entities.html5[n])}),")
    w("];")
    w("")
    w("/// Numeric references HTML reads as another character (Windows-1252 in")
    w("/// the C1 range, the null character, a carriage return).")
    items = sorted(_invalid_charrefs.items())
    w("#[rustfmt::skip]")
    w(f"pub(super) static NUMERIC_REPLACED: [(u32, char); {len(items)}] = [")
    for k, v in items:
        w(f"    (0x{k:02x}, '{lit(v)[1:-1]}'),")
    w("];")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(render(), end="")
