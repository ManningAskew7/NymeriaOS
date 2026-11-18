"""Where the turn now running on a thread is shown.

A turn can run on one thread and be shown somewhere else: ``/quick`` typed
in a group runs on a fresh thread, ``@thread`` dispatch runs on the target,
and both stream back to the chat they were typed in. Anything that must not
be shown to a room (a credential link, a sign-in code) therefore has to ask
where the TURN is rendered, not what the thread looks like.

One record per live turn. The request that holds the turn opens it, every
prompt queued into that turn adds its own place (the rest of the turn
streams there too), and it is dropped when the turn ends.

Deliberately not ``core/bot_reactions``: that registry is latest-wins per
thread and is written when a request ARRIVES, which is right for "react to
the latest message" and wrong here, because a prompt queued from the desktop
app would erase the fact that the running turn is being shown in a group.

A turn started by another turn (a callable thread, a sub-agent, a wake-up)
runs through the same runner and records only its own thread: it inherits
nothing from the turn that started it.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class RenderTarget:
    """One place a turn's output is shown.

    ``thread_id`` is the thread the request was SENT to (for ``/quick`` and
    ``@thread`` dispatch that is not the thread the turn runs on), and
    ``platform`` plus ``chat_id`` are the chat message a bot relayed, when
    one did.
    """

    thread_id: str = ""
    platform: str = ""
    chat_id: str = ""


def render_target(thread_id: Optional[str], platform_origin: Any = None) -> RenderTarget:
    """Build a target from a door's inputs (``platform_origin`` may be the
    request model, the stamped dict, or None)."""
    if isinstance(platform_origin, dict):
        platform, chat_id = platform_origin.get("platform"), platform_origin.get("channel_id")
    else:
        platform = getattr(platform_origin, "platform", None)
        chat_id = getattr(platform_origin, "channel_id", None)
    return RenderTarget(
        thread_id=str(thread_id or ""), platform=str(platform or ""), chat_id=str(chat_id or "")
    )


# thread id -> every place its running turn is shown, each with the token of
# the request it lives and dies with.
_TURN_RENDERS: dict[str, list[tuple[object, RenderTarget]]] = {}
# thread id -> the token of the request holding the turn (a door that can
# tell: the streaming route). Queued prompts live as long as that holder.
_HOLDERS: dict[str, object] = {}
_TURN_RENDERS_LOCK = threading.Lock()


def begin_turn_render(thread_id: str, target: RenderTarget) -> object:
    """A request now HOLDS the turn on ``thread_id``, shown in ``target``.
    Returns the token ``end_turn_render`` needs."""
    token = object()
    with _TURN_RENDERS_LOCK:
        _TURN_RENDERS.setdefault(thread_id, []).append((token, target))
        _HOLDERS[thread_id] = token
    return token


def join_turn_render(thread_id: str, target: RenderTarget) -> None:
    """A prompt queued into the turn running on ``thread_id`` is shown in
    ``target`` too, for as long as that turn runs (the request that queued
    it returns long before). With no turn on record there is nothing to
    join: every turn the API runs is opened by a door or the turn runner."""
    with _TURN_RENDERS_LOCK:
        entries = _TURN_RENDERS.get(thread_id)
        if not entries:
            return
        owner = _HOLDERS.get(thread_id, entries[0][0])
        if (owner, target) not in entries:
            entries.append((owner, target))


def enter_turn_render(thread_id: str, target: RenderTarget) -> object:
    """For a door that cannot tell holding a turn from waiting for one or
    being answered by one (the sync route, the in-process bot door): its
    place is on record for the whole of its call, whichever happens. Pass
    the result to ``end_turn_render``."""
    token = object()
    with _TURN_RENDERS_LOCK:
        _TURN_RENDERS.setdefault(thread_id, []).append((token, target))
    return token


def end_turn_render(thread_id: str, token: Optional[object]) -> None:
    """Drop what ``token`` put on record (its own place and the queued
    prompts that lived with it). Other requests' places are left alone."""
    if token is None:
        return
    with _TURN_RENDERS_LOCK:
        entries = [entry for entry in _TURN_RENDERS.get(thread_id, ()) if entry[0] is not token]
        if entries:
            _TURN_RENDERS[thread_id] = entries
        else:
            _TURN_RENDERS.pop(thread_id, None)
        if _HOLDERS.get(thread_id) is token:
            _HOLDERS.pop(thread_id, None)


def turn_render_targets(thread_id: str) -> tuple[RenderTarget, ...]:
    """Every place the turn now running on ``thread_id`` is shown (empty
    when no door or runner has one on record)."""
    with _TURN_RENDERS_LOCK:
        return tuple(dict.fromkeys(target for _, target in _TURN_RENDERS.get(thread_id, ())))
