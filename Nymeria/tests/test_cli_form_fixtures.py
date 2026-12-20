"""The shared form fixtures, run through the Python CLI.

Every fixture under the repository's ``conformance/cli/forms/fixtures/`` is a
``POST /commands/execute`` response (recorded from a live backend, or built
by the server's own producer functions) plus what a terminal client must do
with it: the form it adapts to (or none), the client actions its state hints
ask for, and for each session of panel actions the state after every action
and the line the confirm sends. ``conformance/cli/forms/tools/expect.py``
computes all of that from the shipped ``form_contract.py`` and
``rendering/form_panel.py``; these tests hold the committed files to that
code, keep every deliberate Rust difference named and real, check the
quoting vectors against Python itself, and keep the recordings scrubbed.

The Rust client reads the same files; ``conformance/cli/forms/README.md``
is the contract. Regenerate after an intended client change with
``python3 conformance/cli/forms/tools/expect.py --write`` from the repo root.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import re
import shlex
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from nymeria.triggers.cli.commands import form_contract

REPO_ROOT = Path(__file__).resolve().parents[2]
FORMS = REPO_ROOT / "conformance" / "cli" / "forms"


def _load_expect() -> ModuleType:
    """The fixtures' own tool, loaded by path (it is not a package)."""

    spec = importlib.util.spec_from_file_location("forms_expect", FORMS / "tools" / "expect.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


expect = _load_expect()
run = asyncio.run

PATHS = expect.fixture_paths()
IDS = [path.stem for path in PATHS]


def _fixture(path: Path) -> dict[str, Any]:
    return expect.read_json(path)


def test_the_fixtures_hold_every_kind_of_form_the_plan_names() -> None:
    assert set(IDS) >= {
        "model-picker",
        "generated-picker",
        "scope-picker",
        "family-menu",
        "checkbox-form",
        "confirm-question",
        "chain-first-step",
        "chain-text-step",
        "chain-later-step",
        "unusable-version-2",
        "hints-every-key",
    }
    fixtures = [_fixture(path) for path in PATHS]
    assert {fixture["source"] for fixture in fixtures} == {"recorded", "synthetic"}
    assert all(fixture["id"] == path.stem for fixture, path in zip(fixtures, PATHS))
    secret = [
        fixture["id"]
        for fixture in fixtures
        if fixture["expected"]["form"]
        and any(
            (tab["view"]["input"] or {}).get("secret") for tab in fixture["expected"]["form"]["tabs"]
        )
    ]
    assert "chain-first-step" in secret and "chain-later-step" in secret


@pytest.mark.parametrize("path", PATHS, ids=IDS)
def test_fixture_is_what_the_python_client_does(path: Path) -> None:
    fixture = _fixture(path)

    actual = run(expect.recompute(fixture))

    assert actual["expected"]["form"] == fixture["expected"]["form"]
    assert actual["expected"]["hints"] == fixture["expected"]["hints"]
    for computed, stored in zip(actual["sessions"], fixture["sessions"], strict=True):
        assert computed["steps"] == stored["steps"], stored["description"]
        assert computed["dispatch"] == stored["dispatch"], stored["description"]
    assert actual == fixture


def _overridden(fixture: dict[str, Any]) -> list[dict[str, Any]]:
    objects = [fixture["expected"]]
    for session in fixture["sessions"]:
        objects.append(session)
        objects.extend(session["steps"])
    return [item for item in objects if "rust" in item]


def test_every_rust_difference_names_its_deviation_and_still_differs() -> None:
    deviations = {path.name.split("-", 1)[0] for path in expect.DEVIATIONS_DIR.glob("D*.md")}
    seen = 0
    for path in PATHS:
        fixture = _fixture(path)
        for item in _overridden(fixture):
            seen += 1
            assert item.get("deviation") in deviations, (path.stem, item.get("deviation"))
            for key, rust_value in item["rust"].items():
                # A Rust value equal to Python's is a stale override: the
                # deviation no longer shows on this fixture.
                assert rust_value != item[key], (path.stem, key)
    assert seen >= 6


def test_quoting_vectors_are_what_python_gives() -> None:
    vectors = expect.read_json(expect.QUOTE_VECTORS_FILE)
    assert len(vectors["vectors"]) > 400
    for case in vectors["vectors"]:
        assert shlex.quote(case["input"]) == case["shlex_quote"], case["input"]
        assert form_contract._quote_value(case["input"]) == case["quote_value"], case["input"]  # noqa: SLF001
    assert vectors["isspace"] == [f"{code:04x}" for code in range(0x110000) if chr(code).isspace()]


def test_a_broken_confirm_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    # The harness must see a client change, not only echo itself: drop the
    # quoting and the fixture that types a spaced value no longer matches.
    fixture = _fixture(FORMS / "fixtures" / "chain-first-step.json")
    monkeypatch.setattr(form_contract, "_quote_value", lambda value: value.strip())

    actual = run(expect.recompute(copy.deepcopy(fixture)))

    assert [session["dispatch"] for session in actual["sessions"]] != [
        session["dispatch"] for session in fixture["sessions"]
    ]


_FORBIDDEN = {
    "test thread id": re.compile(r"\bbugtest-"),
    "bearer header": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    "nymeria token": re.compile(r"\bnym_[A-Za-z0-9_-]{16,}"),
    "api key": re.compile(r"\b(?:sk|cpx|pk|rk)-[A-Za-z0-9_-]{16,}"),
    "host path": re.compile(r"(?<![A-Za-z0-9_.-])/(?:home|opt|root|Users)/"),
    "uuid": re.compile(r"(?i)(?<![0-9a-f-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    "hex id": re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])"),
    "timestamp": re.compile(r"\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}"),
}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def leaks(text: str) -> list[str]:
    """What in ``text`` looks like a real identifier (independent of the
    scrubber, so a scrubber bug cannot pass its own check)."""

    found = [name for name, pattern in _FORBIDDEN.items() if pattern.search(text)]
    return found + [m for m in _EMAIL.findall(text) if not m.endswith("@example.invalid")]


@pytest.mark.parametrize("path", PATHS, ids=IDS)
def test_fixture_carries_no_real_identifiers(path: Path) -> None:
    assert leaks(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "injected",
    [
        "bugtest-nym-m3-forms-1a2b3c",
        "Bearer abcdefgh12345678",
        "/home/someone/notes",
        "someone@example.com",
        "2026-12-20T03:10:36",
        "3f2a91c0-77d1-4e1b-9a0c-5b6d7e8f9a01",
    ],
)
def test_the_scan_catches_an_unscrubbed_value(injected: str) -> None:
    fixture = _fixture(FORMS / "fixtures" / "think-picker.json")
    fixture["response"]["markdown"] += f" {injected}"
    assert leaks(json.dumps(fixture, ensure_ascii=False))
