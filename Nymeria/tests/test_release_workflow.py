import json
import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
NYM_BUILD_WORKFLOW = ROOT / ".github" / "workflows" / "nym-build.yml"
DESKTOP_PACKAGE_JSON = ROOT / "nymeria-desktop" / "package.json"
DESKTOP_CARGO_LOCK = ROOT / "nymeria-desktop" / "src-tauri" / "Cargo.lock"
TAURI_CONFIG = ROOT / "nymeria-desktop" / "src-tauri" / "tauri.conf.json"
TAURI_PROCESS_MANAGER = ROOT / "nymeria-desktop" / "src-tauri" / "src" / "process_manager.rs"
FORBIDDEN_DESKTOP_BACKEND_BUNDLE_PATTERNS = (
    "pyinstaller",
    "nymeria-backend.spec",
    "nymeria-backend.exe",
    "verify_desktop_bundle_contract.py",
)


def _load_release_workflow() -> dict:
    with RELEASE_WORKFLOW.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _run_commands(job: dict) -> list[str]:
    commands = []
    for step in job["steps"]:
        run = step.get("run")
        if run:
            commands.append(" ".join(run.split()))
    return commands


def _assert_no_desktop_backend_bundle_steps(commands: list[str]) -> None:
    command_text = "\n".join(commands).lower()
    for forbidden in FORBIDDEN_DESKTOP_BACKEND_BUNDLE_PATTERNS:
        assert forbidden.lower() not in command_text


def test_release_workflow_runs_on_version_tags() -> None:
    workflow = _load_release_workflow()

    triggers = workflow["on"]
    assert triggers["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in triggers


def test_release_workflow_builds_frontend_into_python_package() -> None:
    jobs = _load_release_workflow()["jobs"]

    build_job = jobs["python-package"]
    commands = _run_commands(build_job)

    assert any(
        step.get("uses", "").startswith("actions/setup-node@")
        for step in build_job["steps"]
    )
    assert any(command == "npm install" for command in commands)
    assert any(command == "npm run build" for command in commands)
    assert any(
        "cp -a nymeria-desktop/build/. Nymeria/nymeria/frontend/" in command
        for command in commands
    )
    assert any("test -f Nymeria/nymeria/frontend/index.html" in command for command in commands)
    assert any("test -d Nymeria/nymeria/frontend/_app" in command for command in commands)


def test_release_workflow_builds_and_checks_python_distributions() -> None:
    jobs = _load_release_workflow()["jobs"]

    build_job = jobs["python-package"]
    commands = _run_commands(build_job)

    assert 'python scripts/sync_versions.py --check --tag "$GITHUB_REF_NAME"' in commands
    assert "python -m build" in commands
    assert "python -m twine check dist/*.whl dist/*.tar.gz" in commands
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == "nymeria-python-dist"
        and "Nymeria/dist/*.whl" in step.get("with", {}).get("path", "")
        and "Nymeria/dist/*.tar.gz" in step.get("with", {}).get("path", "")
        for step in build_job["steps"]
    )


def test_release_workflow_checks_wheel_contents_before_publishing() -> None:
    """The 0.2.0b1 wheel shipped without the wizard stylesheet because nothing
    ever looked inside a built wheel; the check must run on the wheel the job
    built, before twine and before any upload step."""
    jobs = _load_release_workflow()["jobs"]
    commands = _run_commands(jobs["python-package"])
    check = [i for i, c in enumerate(commands) if "scripts/check_wheel_contents.py dist/*.whl" in c]
    assert check, "python-package must run scripts/check_wheel_contents.py on dist/*.whl"
    build = [i for i, c in enumerate(commands) if "python -m build" in c]
    twine = [i for i, c in enumerate(commands) if "twine check" in c]
    assert build and build[0] < check[0] < twine[0], "the wheel check must sit between build and twine"


def test_release_workflow_builds_windows_desktop_installer() -> None:
    jobs = _load_release_workflow()["jobs"]

    windows_job = jobs["windows-desktop"]
    assert windows_job["runs-on"] == "windows-latest"

    commands = _run_commands(windows_job)
    assert any(
        step.get("uses", "").startswith("actions/setup-node@")
        for step in windows_job["steps"]
    )
    assert any(
        "rustup toolchain install stable --profile minimal" in command
        for command in commands
    )
    assert "npm install" in commands
    assert "npm run tauri build" in commands
    _assert_no_desktop_backend_bundle_steps(commands)
    assert not any(
        "Nymeria/nymeria/frontend" in command
        or "nymeria-desktop/build" in command
        for command in commands
    )

    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == "nymeria-windows-installer"
        and step.get("with", {}).get("path")
        == "nymeria-desktop/src-tauri/target/release/bundle/nsis/*.exe"
        for step in windows_job["steps"]
    )


def _tauri_npm_ranges() -> dict[str, str]:
    """Declared npm ranges for the Tauri packages `tauri build` version-checks."""
    with DESKTOP_PACKAGE_JSON.open("r", encoding="utf-8") as handle:
        package = json.load(handle)
    declared = {**package.get("devDependencies", {}), **package.get("dependencies", {})}
    return {
        name: spec
        for name, spec in declared.items()
        if name == "@tauri-apps/api" or name.startswith("@tauri-apps/plugin-")
    }


def _locked_crate_version(crate: str) -> str:
    lock = DESKTOP_CARGO_LOCK.read_text(encoding="utf-8")
    match = re.search(rf'^name = "{re.escape(crate)}"\nversion = "([^"]+)"', lock, re.MULTILINE)
    assert match, f"{crate} is not in Cargo.lock"
    return match.group(1)


def test_tauri_npm_packages_are_pinned_to_their_crates_minor() -> None:
    # `tauri build` refuses to run when an npm package and its Rust crate are
    # on different major.minor releases. The desktop has no npm lockfile, so
    # a caret range floats to the newest release at build time while
    # Cargo.lock holds the crate still: the 0.2.0-beta.7 Windows installer
    # failed on exactly that (plugin-opener `^2` resolved 2.7 against a 2.5
    # crate). A tilde range on the crate's own minor cannot drift.
    ranges = _tauri_npm_ranges()
    assert "@tauri-apps/api" in ranges and len(ranges) >= 2
    for name, spec in ranges.items():
        crate = "tauri" if name == "@tauri-apps/api" else name.replace("@tauri-apps/", "tauri-")
        major, minor = _locked_crate_version(crate).split(".")[:2]
        match = re.fullmatch(r"~(\d+)\.(\d+)\.\d+", spec)
        assert match, f"{name} is declared {spec!r}: pin it with a tilde range (~{major}.{minor}.0)"
        assert match.groups() == (major, minor), (
            f"{name} {spec} is not on {crate} {major}.{minor} (Cargo.lock): "
            "tauri build rejects mismatched minors"
        )


def test_tauri_config_does_not_bundle_backend_resource() -> None:
    with TAURI_CONFIG.open("r", encoding="utf-8") as handle:
        config = json.load(handle)

    resources = json.dumps(config["bundle"].get("resources", {})).lower()
    assert "nymeria-backend.exe" not in resources
    assert "nymeria/dist" not in resources


def test_tauri_shell_does_not_discover_or_spawn_bundled_backend() -> None:
    source = TAURI_PROCESS_MANAGER.read_text(encoding="utf-8").lower()

    assert "nymeria-backend.exe" not in source
    assert "bundled_resource" not in source
    assert "has_bundled_backend" not in source
    assert "pyinstaller" not in source
    assert 'arg("run.py")' in source
    assert 'backend_command("api")' in source


def test_obsolete_desktop_bundle_contract_gate_is_removed() -> None:
    assert not (ROOT / "scripts" / "verify_desktop_bundle_contract.py").exists()
    assert not (ROOT / "Nymeria" / "tests" / "test_desktop_bundle_contract.py").exists()


def test_release_workflow_uploads_dist_files_to_github_release() -> None:
    jobs = _load_release_workflow()["jobs"]

    release_job = jobs["github-release"]
    commands = _run_commands(release_job)

    assert release_job["needs"] == ["python-package", "windows-desktop", "terminal-client"]
    assert release_job["permissions"]["contents"] == "write"
    assert any(
        step.get("uses", "").startswith("actions/download-artifact@")
        and step.get("with", {}).get("name") == "nymeria-python-dist"
        for step in release_job["steps"]
    )
    assert any(
        step.get("uses", "").startswith("actions/download-artifact@")
        and step.get("with", {}).get("name") == "nymeria-windows-installer"
        for step in release_job["steps"]
    )
    assert any("gh release upload" in command for command in commands)
    assert any("gh release create" in command for command in commands)
    assert any("desktop-dist/*.exe" in command for command in commands)


# What install.sh and install.ps1 can ask for, by the name they build.
NYM_ARCHIVES = {
    "nym-x86_64-unknown-linux-musl.tar.gz",
    "nym-aarch64-unknown-linux-musl.tar.gz",
    "nym-x86_64-apple-darwin.tar.gz",
    "nym-aarch64-apple-darwin.tar.gz",
    "nym-x86_64-pc-windows-msvc.zip",
    "nym-aarch64-pc-windows-msvc.zip",
}


def _nym_build() -> dict:
    return yaml.safe_load(NYM_BUILD_WORKFLOW.read_text(encoding="utf-8"))


def test_release_attaches_the_terminal_client_archives() -> None:
    jobs = _load_release_workflow()["jobs"]
    assert jobs["terminal-client"]["uses"] == "./.github/workflows/nym-build.yml"
    # PyYAML reads the bare key `on` as True.
    assert "workflow_call" in _nym_build()[True]

    release_job = jobs["github-release"]
    download = next(
        step["with"] for step in release_job["steps"] if step.get("with", {}).get("pattern")
    )
    assert download == {"pattern": "nym-*", "merge-multiple": True, "path": "nym-dist"}
    publish = [c for c in _run_commands(release_job) if "gh release" in c]
    assert publish and publish[0].count("nym-dist/*") == 2, "both create and upload attach them"


def test_the_build_makes_every_archive_the_installers_ask_for() -> None:
    build = _nym_build()["jobs"]["build"]
    targets = {entry["target"] for entry in build["strategy"]["matrix"]["include"]}
    built = {f"nym-{t}.zip" if "windows" in t else f"nym-{t}.tar.gz" for t in targets}
    assert built == NYM_ARCHIVES
    scripts = "\n".join(step.get("run", "") for step in build["steps"])
    assert "dist/nym-${{ matrix.target }}.tar.gz" in scripts
    assert "dist/nym-${{ matrix.target }}.zip" in scripts

    installers = (ROOT / "install.sh").read_text(encoding="utf-8") + (
        ROOT / "install.ps1"
    ).read_text(encoding="utf-8")
    for target in targets:
        assert target in installers, f"no installer asks for {target}"


def test_a_called_build_never_shares_the_releases_concurrency_group() -> None:
    # In a called workflow `github.workflow` is the caller's name ("Release"),
    # and group names ignore case: the release would wait on itself.
    group = _nym_build()["concurrency"]["group"]
    assert "github.workflow" not in group
    assert group != _load_release_workflow()["concurrency"]["group"]


def test_release_workflow_optionally_publishes_to_private_python_index() -> None:
    jobs = _load_release_workflow()["jobs"]

    private_index_job = jobs["private-python-index"]
    commands = _run_commands(private_index_job)
    publish_step = next(
        step
        for step in private_index_job["steps"]
        if step.get("name") == "Publish to private Python index"
    )

    assert publish_step["env"]["TWINE_REPOSITORY_URL"] == "${{ secrets.NYMERIA_PYPI_REPOSITORY_URL }}"
    assert publish_step["env"]["TWINE_USERNAME"] == "${{ secrets.NYMERIA_PYPI_USERNAME }}"
    assert publish_step["env"]["TWINE_PASSWORD"] == "${{ secrets.NYMERIA_PYPI_PASSWORD }}"
    assert any("Private Python index publish skipped" in command for command in commands)
    assert any("python -m twine upload --non-interactive --skip-existing" in command for command in commands)
