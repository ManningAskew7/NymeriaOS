# skills_bundled/

Built-in SKILL.md bundles shipped with Nymeria. Each subdirectory contains a SKILL.md file.

## Contents

Default-on (listed on every thread of a fresh profile; the list is
`DEFAULT_GLOBAL_SKILLS` in `nymeria/core/user_profile.py`):

- `nymeria-resources/`: guidance skill, binds nothing: map of the on-disk resource stores and the rules for editing them as files
- `tool-management/`: kit: find, enable, and build tools, including HTTP/API-backed ones
- `skill-management/`: kit: find, install, create, and edit Skills and Skill Kits
- `mcp-management/`: kit: find, install, test, and manage MCP servers
- `credential-management/`: kit: request, inspect, and clean up credentials and connections
- `callable-thread-builder/`: kit: design callable helper threads and callable teams
- `trigger-management/`: kit: create and troubleshoot event triggers
- `hook-management/`: kit: create and troubleshoot lifecycle hooks
- `workflow-authoring/`: kit: author, test, and publish nym-SDK workflows
- `browser-control/`: kit: drive the user's Chrome via the `chrome_*` tools (needs the browser extension)

Not default-on:

- `cli-customization/`: kit: read and reconfigure the terminal CLI status bars (found via search or `/kit`)
- `orchestrate/`: internal kit driven by `/orchestrate`
- `regression-noop/`: no-op skill used as a regression test fixture

## Writing rules

- A kit binds its tools only when activated; until then a thread sees just the
  `name` and `description`, so the description must say what the kit does,
  when to load it ("Load this when ..."), and what it is not for.
- The tool descriptions carry each tool's contract; a kit body carries the
  cross-tool procedure: deleting every SKILL.md must leave each tool usable
  from its own description. `tests/test_bundled_skill_bodies.py` gates the
  bodies (every tool a body names is real and reachable, every kit it names
  exists, no manifest shrinks silently).
- Do not declare `allowed-tools`: it is advisory portable metadata that these
  kits do not use.
- Only `SKILL.md` is packaged into the wheel today, so keep a bundled skill to
  that one file.

Bundled skills are read-only at runtime; edit them here and commit. User- and
agent-authored skills live separately under the runtime data dir
(`data/skills/{global,users}/`), created via the `skill_write` tool.
