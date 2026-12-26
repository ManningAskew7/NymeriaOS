"""Collects the license texts of everything compiled into ``nym``.

    python third_party_licenses.py <target> <output file> [name=license file ...]

Crates come from Cargo.lock; ``name=file`` adds what is linked in without being
one (musl, in the static Linux builds). The binary carries its dependencies' code, and their licenses ask for their
text to travel with it. The text is read from the crates themselves, so it
follows Cargo.lock with nothing to maintain. Run after a build (or with the
registry reachable): the crates' sources must be on this machine.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT_CRATE = "nym-cli"
_LICENSE_FILE = re.compile(r"(licen[cs]e|copying|notice|copyright|acknowledg)", re.IGNORECASE)


def compiled_in(metadata: dict) -> list[dict]:
    """The third-party packages the binary is built from, by name.

    Follows normal dependencies only: what is needed to build or to test is
    not in the binary.
    """
    packages = {package["id"]: package for package in metadata["packages"]}
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    waiting = [i for i, package in packages.items() if package["name"] == ROOT_CRATE]
    seen: set[str] = set()
    while waiting:
        current = waiting.pop()
        if current in seen:
            continue
        seen.add(current)
        for dependency in nodes[current]["deps"]:
            if any(kind["kind"] is None for kind in dependency["dep_kinds"]):
                waiting.append(dependency["pkg"])
    third_party = [packages[i] for i in seen if packages[i]["source"]]
    return sorted(third_party, key=lambda package: (package["name"], package["version"]))


def license_files(directory: Path) -> list[Path]:
    """License files at the top of a crate, and in a folder named for them."""
    found = []
    for path in sorted(directory.iterdir()):
        if not _LICENSE_FILE.search(path.name) or path.suffix in {".rs", ".toml"}:
            continue
        if path.is_file():
            found.append(path)
        elif path.is_dir():
            found.extend(sorted(p for p in path.rglob("*") if p.is_file()))
    return found


def render(packages: list[dict], extra: dict[str, str] | None = None) -> str:
    """One entry per part; a text many parts share is printed once."""
    texts: dict[str, list[str]] = {}
    lines = [
        "nym is built with the software listed here. Each part keeps its own",
        "license; the texts follow the list.",
        "",
    ]
    for package in packages:
        label = f"{package['name']} {package['version']}"
        where = package.get("repository") or "crates.io"
        lines.append(f"- {label}: {package.get('license') or 'see its text'} ({where})")
        for path in license_files(Path(package["manifest_path"]).parent):
            text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip()
            holders = texts.setdefault(text, [])
            if text and label not in holders:
                holders.append(label)
    for label, text in (extra or {}).items():
        lines.append(f"- {label}: see its text")
        texts.setdefault(text.strip(), []).append(label)
    for text, holders in texts.items():
        if text:
            lines += ["", "=" * 78, ", ".join(holders), "=" * 78, "", text]
    return "\n".join(lines) + "\n"


def main() -> int:
    target, output, *named = sys.argv[1:]
    extra = {
        name: Path(path).read_text(encoding="utf-8", errors="replace")
        for name, path in (item.split("=", 1) for item in named)
    }
    metadata = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", target],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        stdout=subprocess.PIPE,
    )
    packages = compiled_in(json.loads(metadata.stdout))
    if not packages:
        print("error: no third-party packages found", file=sys.stderr)
        return 1
    Path(output).write_text(render(packages, extra), encoding="utf-8", newline="\n")
    print(f"{len(packages)} packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
