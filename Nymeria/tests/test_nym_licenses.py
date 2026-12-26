"""The license texts shipped in each ``nym`` archive (nymeria-cli/tools)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "third_party_licenses", ROOT / "nymeria-cli" / "tools" / "third_party_licenses.py"
)
assert _spec is not None and _spec.loader is not None
licenses = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(licenses)


def _crate(root: Path, name: str, source: str | None = "registry", **files: str) -> dict:
    directory = root / name
    directory.mkdir()
    (directory / "Cargo.toml").write_text("", encoding="utf-8")
    for filename, text in files.items():
        (directory / filename.replace("_", "-")).write_text(text, encoding="utf-8")
    return {
        "id": name,
        "name": name,
        "version": "1.0.0",
        "source": source,
        "license": "MIT",
        "repository": f"https://example.org/{name}",
        "manifest_path": str(directory / "Cargo.toml"),
    }


def _dep(name: str, *kinds: str | None) -> dict:
    return {"pkg": name, "dep_kinds": [{"kind": kind} for kind in kinds]}


def test_only_what_is_compiled_in_is_listed(tmp_path: Path) -> None:
    metadata = {
        "packages": [
            _crate(tmp_path, "nym-cli", source=None),
            _crate(tmp_path, "nym-core", source=None),
            *(_crate(tmp_path, n) for n in ("zlib", "through-core", "only-tests", "only-build", "both")),
        ],
        "resolve": {
            "nodes": [
                {
                    "id": "nym-cli",
                    "deps": [
                        _dep("nym-core", None),
                        _dep("zlib", None),
                        _dep("only-tests", "dev"),
                        _dep("only-build", "build"),
                        _dep("both", "dev", None),
                    ],
                },
                {"id": "nym-core", "deps": [_dep("through-core", None)]},
                *({"id": n, "deps": []} for n in ("zlib", "through-core", "only-tests", "only-build", "both")),
            ]
        },
    }
    names = [package["name"] for package in licenses.compiled_in(metadata)]
    assert names == ["both", "through-core", "zlib"]


def test_every_text_is_there_and_a_shared_one_only_once(tmp_path: Path) -> None:
    packages = [
        _crate(tmp_path, "a", LICENSE_APACHE="the apache text", LICENSE_MIT="mit, by a"),
        _crate(tmp_path, "b", LICENSE_APACHE="the apache text\n", NOTICE="b says"),
        _crate(tmp_path, "c", README="no license here"),
    ]
    text = licenses.render(packages, {"musl": "musl is by its authors\n"})
    assert "- musl: see its text" in text and "musl is by its authors" in text
    assert text.count("the apache text") == 1
    assert "a 1.0.0, b 1.0.0\n" in text
    assert "mit, by a" in text and "b says" in text
    assert "- c 1.0.0: MIT (https://example.org/c)" in text
    assert "no license here" not in text
