---
name: callable-thread-builder
description: Design and organise callable helper threads (persistent
  specialists your threads invoke by name, each with its own context, tools
  and model) and the callable teams that decide which helpers can see each
  other. Load this when the user wants a reusable specialist, a job a named
  helper should own, a crew of helpers, or teams created, renamed, or
  reorganized. Not for a one-off sub-task (call spawn_thread directly), nor
  for instructions this thread should follow itself (use skill-management).
metadata:
  nymeria:
    required_tools:
      - spawn_thread
      - team_manage
    tool_ttl: 2h
---

# Callable Threads and Teams

A callable thread is a second agent the user owns: its own conversation,
memory, tools and model, exposed to other threads as a tool. You build one
with `spawn_thread` (a default tool, whose description carries every
argument) and group them with `team_manage`. This kit is the design
procedure around those two.

## Is a helper the right shape?

- A persistent specialist with its own context that is asked for things
  again and again ("my inbox manager", "the research desk"): a callable
  thread. This kit.
- Know-how plus tools that THIS thread, or any thread, should pick up and
  follow inline: a Skill Kit (`skill-management` kit). Cheaper, no second
  agent, no handoff.
- Fixed steps that should run as code without an agent thinking each time:
  a workflow (`workflow-authoring` kit).
- A one-off chunk of work: `spawn_thread` with a `ttl_hours`, so the thread
  is removed after sitting idle that long (add `make_callable=False` if
  nothing should call it again). No design needed, and no need for this kit.

A helper costs a full agent turn per request and starts with none of the
caller's conversation (unless you spawn it with `mode="branched"`, which
copies the conversation so far into it). Choose a helper when isolation is
the point: a separate context that stays focused, a different model, a
narrower or wider tool set, or work that should continue while the caller
does something else.

## Design the helper before spawning it

1. Write down its job: what it owns, what a request to it must contain, and
   what its reply looks like.
2. Write `instructions` with the first two sentences doing double duty: the
   opening of the instructions becomes the helper's tool description, which
   is all a calling thread reads when deciding whether to use it. Lead with
   what it does and what to send it. Put operating detail after that.
3. Choose tools by ADDING what the role needs (`tool_queries` first, exact
   names when you know them). A helper starts with the user's default tools
   and tools are only ever added on top, so "passing only the tools it
   needs" does not narrow anything. To narrow, name tools in
   `disabled_tools`, or strip the core set with `include_core_tools=False`.
   Narrow deliberately and say so to the user: a helper without files or
   memory is safer and also less capable.
4. Pick the model on purpose. The `background` role suits a narrow, fully
   specified job on the user's cheap or local model; `main` or an explicit
   model suits judgement.
5. Giving it a kit. `kit=` lists a kit on the helper and binds the kit's
   tools, but only for that kit's usual window (a couple of hours for the
   built-in kits). After that the helper still knows the kit and can load it
   again itself, but no longer holds the tools. For a standing specialist,
   name the tools it must always have in `optional_tools` as well, which
   binds them for good, and say in its instructions which kit holds its
   procedure.
6. Decide its lifetime. A standing specialist is permanent (the default). A
   helper for one project gets `ttl_hours`, so it disappears after going
   idle that long.
7. Spawn it, read the result for its thread id, tool name and team, and
   check the resolved tools are what you intended before telling the user it
   is ready. A refused spawn still counts against the hourly spawn limit, so
   get the arguments right instead of probing.

## Calling a helper is a request, not a function call

Both `spawn_thread(prompt=...)` and the helper's own tool send a REQUEST.
You get a receipt with a request id straight away. The helper works in its
own turn and answers with its reply tool, and that answer reaches you once,
as a new prompt on your thread. So:

- Long work: send the request, tell the user it is under way, and end your
  turn. Carry on when the reply arrives. Do not sit waiting.
- A quick question you need answered to continue: pass `wait_seconds` and
  the reply comes back inline if it lands in time. If it does not, the
  request is still open: `wait_for_reply` waits again or checks progress.
- Several helpers in parallel: send each request without a wait, end the
  turn, and act on the replies as they come.
- A helper cannot ask you a follow-up mid-task and does not see your
  conversation. Put the goal, the constraints, any identifiers or file paths
  it needs, and the shape of the answer you want into the request itself.
- Only what the helper sends through its reply reaches you. If a reply is
  thin, send a follow-up request: the helper keeps its own context, so you
  do not re-explain the task.
- A request does not wait for ever. If the helper has gone quiet you are
  nudged after about half an hour, and a request with no reply after a day
  is closed with a no-reply notice. For work that long, have the helper
  report progress in a reply and send it a fresh request to continue.

## Changing or retiring a helper

Neither tool in this kit edits a helper's instructions, tools or model once
it exists (`team_manage` only moves it between teams), so do not promise to
"update" a helper in place. The honest options:

- Tell the user what should change; they can edit the thread's tools,
  instructions and model in the app's thread settings.
- Replace it: spawn a corrected helper, then delete the old one with
  `spawn_thread(action="delete", ...)`. Deleting works only from the thread
  that spawned it, and it removes that helper's history.
- From code: a workflow can reconfigure a thread the user owns (the
  `workflow-authoring` kit, `nym.threads.configure`). Worth it when helpers
  are managed by a routine, not for a one-off change.
- As a last resort, a thread's configuration is a file; the
  `nymeria-resources` skill covers editing one directly and its risks.

Before replacing a helper the user has been working with, say what will be
lost (its conversation and notepad) and keep any instructions they wrote.

## Teams

A callable team is an isolation bubble, in both directions: a thread in a
team sees only that team's callables, and a thread in no team sees only
unteamed callables ("no team" is itself a bubble). Teams exist to keep
crews from cluttering each other's tool lists and to let a crew share team
memory.

- A spawned helper joins the spawning thread's team unless `team=` says
  otherwise (`team="none"` makes an unteamed child of a teamed parent). A
  helper spawned into a different team than its parent cannot be called by
  that parent afterwards.
- `team_manage(action="create")` makes an EMPTY team: the thread you are in
  is not a member. Add it with `thread="current"` if it is to call the team.
- Moving a thread changes what it can call AND who can call it, from each
  affected thread's next turn. The classic mistake: putting the helpers in a
  new team while the coordinating thread stays outside it, which leaves the
  coordinator unable to call any of them. A coordinator belongs in the team
  it coordinates.
- Before any restructure, `team_manage(action="list")` and `show` the teams
  involved, then tell the user in plain words who will gain and lose access
  to whom. Do not bulk-move threads the user did not name.
- Deleting a team does not delete its threads; they become unteamed. It
  does destroy the team's shared memory. Tell the user before deleting a
  team that holds any.

## Not the right kit?

- Reusable instructions plus tools, followed inline: `skill-management`
  (a kit can also declare thread templates: a helper created the first time
  the kit's template tool is called).
- A routine as saved code: `workflow-authoring`.
- Finding the exact tool names a helper should have: `tool-management`.
- A helper that should wake on a schedule or an outside event: the TODO or
  trigger has to be created from the helper's OWN thread, because both bind
  to the thread that creates them. Send the helper a request asking it to
  set up its recurring `nym_todo` (or its trigger, with the
  `trigger-management` kit); creating one yourself would wake you, not it.

## Output

Tell the user the helper's name and what it is for, how to ask for it in
future, which tools and model it has (and anything you deliberately left
out), whether it is permanent or temporary, and its team. For team changes,
give the resulting membership and what each side can now reach. If a spawn
failed, say so with the error; never describe a helper that does not exist.
