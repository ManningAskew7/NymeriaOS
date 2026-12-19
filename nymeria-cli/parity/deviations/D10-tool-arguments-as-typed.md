# D10: tool arguments as typed

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `transcript/tool_row.rs` (`argument`, `result_preview`); unit tests there.

## Python client

Tool argument previews, and result previews of a non-string result, are JSON with non-ASCII escaped (`"\u65e5\u672c"`).

## Rust client

Shown as typed (`"日本"`). Characters a terminal would act on are still removed.

## Why

Readability.
