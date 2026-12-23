"""The questions a thread that has not started yet asks its user.

Every client's new-thread page shows these (the desktop and mobile page cycles
through them, a terminal banner prints one): they are written in the thread's
own voice because what they teach is that a thread can be told what to be, and
sets itself up from there. One list, served by ``GET /overview``, so the
clients never carry their own copies.

Each ``prompt`` is the OPENING of a message, not a whole one: a client puts it
in the composer for the user to finish. Name only what a thread can really do
from a fresh start with its default tools.
"""

from __future__ import annotations

from typing import NamedTuple


class ThreadStarter(NamedTuple):
    question: str
    prompt: str


THREAD_STARTERS: tuple[ThreadStarter, ...] = (
    ThreadStarter(
        "What's my role?",
        "Your role in this thread: ",
    ),
    ThreadStarter(
        "How should I be configured?",
        "Set yourself up with the model, tools and instructions you need to ",
    ),
    ThreadStarter(
        "What should I remember?",
        "Remember this for all my threads: ",
    ),
    ThreadStarter(
        "What should I do while you're away?",
        "Every weekday at 8 am, ",
    ),
    ThreadStarter(
        "What should I keep an eye on?",
        "Let me know when ",
    ),
    ThreadStarter(
        "Who should I work with?",
        "Start a few threads with their own roles to help you ",
    ),
    ThreadStarter(
        "What should I check with you first?",
        "Always ask me before you ",
    ),
)


__all__ = ["THREAD_STARTERS", "ThreadStarter"]
