"""The label every text surface puts ahead of a progress update.

A progress update is a note the model wrote for the user between tool calls
that the API returned as a thinking block holding a SUMMARY
(``thinking.display: "updates"``). The text that follows the label is that
summary, not the model's wording, and the label says so. The chat apps and
the terminal client share it; the desktop and mobile apps render their own
"Update (summary)" block.

Standard library only: the terminal client's reducer imports this on its
render path, and the thin client must never load the agent harness (which
``sse_consumer``, the label's first home, pulls in).
"""

from __future__ import annotations

# Italic where the surface renders markdown.
UPDATE_NOTE_LABEL = "_Update (summary):_ "

__all__ = ["UPDATE_NOTE_LABEL"]
