"""Thread @mention parsing and resolution."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class MentionCandidate:
    """Thread candidate surfaced when a mention is ambiguous."""

    thread_id: str
    title: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MentionTarget:
    """Resolved target thread and stripped prompt."""

    thread_id: str
    title: str
    reference: str
    message: str


@dataclass(frozen=True, slots=True)
class MentionAmbiguity:
    """Multiple threads matched the same mention reference."""

    reference: str
    candidates: tuple[MentionCandidate, ...]


MentionResolution = MentionTarget | MentionAmbiguity | None


def resolve_thread_mention(
    message: str,
    *,
    user_id: str,
    thread_metadata_manager: Any,
    accounts_repo: Any,
    thread_config_manager: Any | None = None,
) -> MentionResolution:
    """Resolve a leading ``@thread`` prefix to a user-visible thread.

    Resolution order follows the CLI gap task:
    exact title match, unique title substring match, then unique ID prefix.
    If no thread matches, return ``None`` so natural text beginning with ``@``
    remains a normal message.
    """

    parsed = _parse_mention_prefix(message)
    if parsed is None:
        return None

    reference, prompt = parsed
    candidates = _visible_threads(
        user_id=user_id,
        thread_metadata_manager=thread_metadata_manager,
        accounts_repo=accounts_repo,
        thread_config_manager=thread_config_manager,
    )
    if not candidates:
        return None

    resolved = _resolve_against_candidates(reference, prompt, candidates)
    return resolved


@dataclass(frozen=True, slots=True)
class ThreadLabel:
    """How a thread is named to the user, the way the resolver names it.

    ``label`` is the callable name, else the metadata title, else the id
    (exactly the candidate title ``resolve_thread_mention`` matches).
    ``unique`` is False when another of the user's threads answers to the
    same label, so ``@label`` would be ambiguous and the id must be shown.
    """

    thread_id: str
    label: str
    unique: bool

    @property
    def display(self) -> str:
        """``label``, or ``label (id)`` when the label alone is ambiguous."""
        if self.unique or not self.label or self.label == self.thread_id:
            return self.label or self.thread_id
        return f"{self.label} ({self.thread_id})"


def thread_label(
    thread_id: str,
    *,
    user_id: str,
    thread_metadata_manager: Any,
    accounts_repo: Any,
    thread_config_manager: Any | None = None,
) -> ThreadLabel | None:
    """The user-facing label of ``thread_id`` among ``user_id``'s threads.

    None when the thread is not one of the user's (nothing to name it by).
    Never raises: a label is decoration, never worth a failed send.
    """
    if not thread_id:
        return None
    try:
        candidates = _visible_threads(
            user_id=user_id,
            thread_metadata_manager=thread_metadata_manager,
            accounts_repo=accounts_repo,
            thread_config_manager=thread_config_manager,
        )
    except Exception:  # noqa: BLE001 - decoration only
        return None
    own = next((c for c in candidates if c.thread_id == thread_id), None)
    if own is None:
        return None
    key = own.title.casefold()
    shared = any(
        other.thread_id != thread_id
        and any(alias.casefold() == key for alias in (other.aliases or (other.title,)))
        for other in candidates
    )
    return ThreadLabel(thread_id=thread_id, label=own.title, unique=not shared)


def ambiguity_message(ambiguity: "MentionAmbiguity", *, limit: int = 5) -> str:
    """The user-facing refusal for an ambiguous ``@ref``: every match as
    ``label (id)`` and the way out (address it by id)."""
    shown = ambiguity.candidates[:limit]
    labels = ", ".join(f"{c.title} ({c.thread_id})" for c in shown)
    suffix = "..." if len(ambiguity.candidates) > limit else ""
    example = shown[0].thread_id if shown else "<thread id>"
    return (
        f"@{ambiguity.reference} matches multiple threads: {labels}{suffix}. "
        f"Nothing was sent. Address one by its id instead, for example @{example}."
    )


def mention_required_message(message: str) -> str:
    """Refusal copy for a router chat (``require_mention``) whose message did
    not address a thread it could resolve."""
    if not message.lstrip().startswith("@"):
        return (
            "This chat is not bound to a thread, so a message must start with "
            "@<thread name or id> to reach one. Nothing was sent."
        )
    parsed = _parse_mention_prefix(message)
    if parsed is None:
        return "Write your message after the @<thread>. Nothing was sent."
    return (
        f"No thread of yours matches @{parsed[0]}. Use the thread's name or "
        "id (a name with spaces goes in quotes). Nothing was sent."
    )


def _parse_mention_prefix(message: str) -> tuple[str, str] | None:
    stripped = message.lstrip()
    if not stripped.startswith("@"):
        return None

    remainder = stripped[1:]
    if not remainder:
        return None

    if remainder.startswith('"'):
        closing = remainder.find('"', 1)
        if closing <= 1:
            return None
        reference = remainder[1:closing].strip()
        prompt = remainder[closing + 1 :].lstrip()
    else:
        parts = remainder.split(None, 1)
        reference = parts[0].strip()
        prompt = parts[1].lstrip() if len(parts) > 1 else ""

    if not reference or not prompt:
        return None
    return reference, prompt


def _visible_threads(
    *,
    user_id: str,
    thread_metadata_manager: Any,
    accounts_repo: Any,
    thread_config_manager: Any | None,
) -> tuple[MentionCandidate, ...]:
    try:
        owned_ids = set(accounts_repo.list_threads_for_user(user_id))
    except Exception:  # noqa: BLE001 - mention resolution must be best effort.
        owned_ids = set()

    try:
        store = thread_metadata_manager.get_store(user_id)
        metadata = dict(getattr(store, "threads", {}) or {})
    except Exception:  # noqa: BLE001 - fall back to owned IDs if metadata is bad.
        metadata = {}

    thread_ids = set(owned_ids)
    if not owned_ids:
        thread_ids.update(metadata)

    candidates: list[MentionCandidate] = []
    for thread_id in sorted(thread_ids):
        meta = metadata.get(thread_id)
        metadata_title = str(getattr(meta, "title", "") or "").strip()
        callable_name = _callable_name(thread_config_manager, thread_id)
        title = callable_name or metadata_title or thread_id
        aliases = _aliases(title, metadata_title, callable_name)
        candidates.append(
            MentionCandidate(thread_id=thread_id, title=title, aliases=aliases)
        )
    return tuple(candidates)


def _callable_name(thread_config_manager: Any | None, thread_id: str) -> str:
    if thread_config_manager is None:
        return ""
    try:
        config = thread_config_manager.get_config(thread_id)
    except Exception:  # noqa: BLE001 - mention resolution must be best effort.
        return ""
    if not config or not getattr(config, "callable", False):
        return ""
    return str(getattr(config, "callable_name", "") or "").strip()


def _aliases(*values: str) -> tuple[str, ...]:
    aliases: list[str] = []
    seen: set[str] = set()
    for value in values:
        alias = str(value or "").strip()
        key = alias.casefold()
        if not alias or key in seen:
            continue
        aliases.append(alias)
        seen.add(key)
    return tuple(aliases)


def _resolve_against_candidates(
    reference: str,
    prompt: str,
    candidates: Iterable[MentionCandidate],
) -> MentionResolution:
    candidate_tuple = tuple(candidates)
    reference_key = reference.casefold()

    exact_title = _matching_candidates(
        candidate_tuple,
        lambda alias: alias.casefold() == reference_key,
    )
    if exact_title:
        return _target_or_ambiguity(reference, prompt, exact_title)

    title_substring = _matching_candidates(
        candidate_tuple,
        lambda alias: reference_key in alias.casefold(),
    )
    if title_substring:
        return _target_or_ambiguity(reference, prompt, title_substring)

    id_prefix = [
        candidate
        for candidate in candidate_tuple
        if candidate.thread_id.casefold().startswith(reference_key)
    ]
    if id_prefix:
        return _target_or_ambiguity(reference, prompt, id_prefix)

    return None


def _matching_candidates(
    candidates: Iterable[MentionCandidate],
    matches: Callable[[str], bool],
) -> list[MentionCandidate]:
    selected: list[MentionCandidate] = []
    seen: set[str] = set()
    for candidate in candidates:
        aliases = candidate.aliases or (candidate.title,)
        if not any(matches(alias) for alias in aliases):
            continue
        if candidate.thread_id in seen:
            continue
        selected.append(candidate)
        seen.add(candidate.thread_id)
    return selected


def _target_or_ambiguity(
    reference: str,
    prompt: str,
    candidates: list[MentionCandidate],
) -> MentionTarget | MentionAmbiguity:
    ordered = tuple(
        sorted(candidates, key=lambda item: (item.title.casefold(), item.thread_id))
    )
    if len(ordered) == 1:
        candidate = ordered[0]
        return MentionTarget(
            thread_id=candidate.thread_id,
            title=candidate.title,
            reference=reference,
            message=prompt,
        )
    return MentionAmbiguity(reference=reference, candidates=ordered)


__all__ = [
    "MentionAmbiguity",
    "MentionCandidate",
    "MentionResolution",
    "MentionTarget",
    "ThreadLabel",
    "ambiguity_message",
    "mention_required_message",
    "resolve_thread_mention",
    "thread_label",
]
