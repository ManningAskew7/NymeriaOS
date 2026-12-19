Sure. Here is the short version: the scheduler runs every minute, picks up the TODOs that are due, and hands each one to the API, which runs it as an ordinary turn on the TODO's thread.

The longer answer has a few moving parts. The ticker holds a lock per data directory, so two processes never fire the same TODO, and a recurring TODO is re-armed *before* its run starts, so a crash mid-run does not lose the next occurrence.
Lines that the model hard-wrapped
keep flowing into the same paragraph, and a trailing backslash\
forces a line break, as do two trailing spaces  
like this.

Entities decode: fish &amp; chips, &copy; 2026, &#42;not emphasis&#42;, and an escaped \*star\*.

Inline code such as `select_tools_for_graph()` and ~~struck text~~ render inline; so does a `code span that is long enough to wrap across the edge of a narrow terminal`.
