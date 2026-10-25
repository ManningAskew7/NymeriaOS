"""The suite's process-environment hermeticity (conftest layer 3, #294) and
the per-test store pins that keep tests out of the checkout's ``data/``.

Locks two properties of layer 3: environment written during COLLECTION never
reaches a test, and the restore is a true two-way sync (drops additions, puts
back deletions). Why layer 3 exists, what it does and does not promise, and
why it is a hook rather than an autouse fixture: the comment on
``_PRISTINE_ENV`` in ``conftest.py``. The activity-log tests below pin the
``_hermetic_activity_log`` fixture (#402, #474): without it the singleton
resolved to the developer's real ``data/activity/`` and 13 tests wrote rows
there on every run.
"""

from __future__ import annotations

import os

from conftest import _PRISTINE_ENV, _restore_pristine_env  # type: ignore[import-not-found]

# Module-level, so this runs during COLLECTION: the exact shape of the #294
# bug, and the half a per-test snapshot taken after collection would miss.
os.environ["NYMERIA_294_COLLECTION_PROBE"] = "leaked-at-import"


def test_env_written_during_collection_never_reaches_a_test():
    assert "NYMERIA_294_COLLECTION_PROBE" not in os.environ
    assert "NYMERIA_294_COLLECTION_PROBE" not in _PRISTINE_ENV


def test_restore_drops_a_variable_a_test_added():
    os.environ["NYMERIA_294_RUNTIME_PROBE"] = "leaked-during-a-test"
    try:
        _restore_pristine_env()
        assert "NYMERIA_294_RUNTIME_PROBE" not in os.environ
    finally:
        os.environ.pop("NYMERIA_294_RUNTIME_PROBE", None)


def test_restore_puts_back_a_variable_a_test_deleted():
    # NYMERIA_PROJECT_ROOT is in the snapshot (conftest sets it above its own
    # first `nymeria` import) and losing it would mis-point the whole suite,
    # so the restore is also what keeps a deleting test from poisoning others.
    key = "NYMERIA_PROJECT_ROOT"
    original = os.environ[key]
    try:
        del os.environ[key]
        _restore_pristine_env()
        assert os.environ[key] == original
    finally:
        os.environ[key] = original


# --- per-test store pins: the activity-log singleton (#402, #474) -----------


def test_activity_log_singleton_is_pinned_to_the_test_not_the_checkout(tmp_path):
    """An unpatched test's activity rows land beside its own tmp_path (in
    the per-test basetemp), never under ``get_settings().data_dir`` (the
    checkout, under the suite) and never inside tmp_path itself."""
    from pathlib import Path

    from nymeria.config import get_settings
    from nymeria.core.activity_log import (
        ActivityType,
        get_activity_log,
        log_activity,
        log_external_edit,
    )

    log = get_activity_log()

    # Named for THIS test's tmp_path: a shared or session-only pin inside the
    # basetemp would satisfy the two containment checks and still leak rows
    # from one test into the next.
    assert log.activity_dir.parent.name == f"{tmp_path.name}-activity"
    assert log.activity_dir.is_relative_to(tmp_path.parent)
    assert not log.activity_dir.is_relative_to(tmp_path)
    assert not log.activity_dir.is_relative_to(Path(get_settings().data_dir))

    log_activity(ActivityType.TODO_ADDED, "hermeticity probe", user_id="hermeticity-probe")
    log_external_edit("triggers", "hermeticity probe edit", user_id="hermeticity-probe")

    messages = [e.message for e in log.get_entries(user_id="hermeticity-probe")]
    assert len(messages) == 2
    assert "hermeticity probe" in messages
    # log_external_edit prefixes the store name; get_entries is newest first.
    assert any(m.endswith("hermeticity probe edit") for m in messages)
    assert (log.activity_dir / "hermeticity-probe.jsonl").is_file()
    assert get_activity_log() is log  # the pin is still a cached singleton
