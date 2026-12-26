# Release Workflow

The release pipeline lives in `.github/workflows/release.yml`. It runs on
tags matching `v*` and can also be started manually from GitHub Actions.

## What The Workflow Builds

The `python-package` job builds the Python distribution artifacts:

1. Installs the desktop frontend dependencies with Node 20.
2. Runs `npm run build` in `nymeria-desktop/`.
3. Copies `nymeria-desktop/build/` into `Nymeria/nymeria/frontend/`, which is
   the package-data location shipped by `pyproject.toml`.
4. Verifies the tag matches the synchronized backend, desktop and terminal
   client version with
   `python scripts/sync_versions.py --check --tag "$GITHUB_REF_NAME"`.
5. Builds the wheel and source distribution with `python -m build`.
6. Runs `twine check` before uploading artifacts.

Before that metadata check, `scripts/check_wheel_contents.py` opens the built
wheel and fails the job unless every runtime data file is inside it (the
wizard's Textual stylesheet, the web UI bundle, the persona prompt, the
bundled catalogs, the wizard assets). A wheel ships only what
`[tool.setuptools.package-data]` declares, and a source checkout hides an
undeclared file completely, so this is the only place the gap can show
before users do; `0.2.0b1` shipped without `setup/theme.tcss` and crashed
`nymeria init` for exactly that reason. Run it locally on the output of
`python -m build --wheel` when adding a non-Python file to the package.

The `windows-desktop` job builds the Windows desktop installer:

1. Installs the desktop frontend dependencies with Node 20.
2. Verifies the tag matches the synchronized backend/desktop version with
   `python scripts/sync_versions.py --check --tag "$env:GITHUB_REF_NAME"`.
3. Sets up Rust for the Tauri build.
4. Runs `npm run tauri build` on `windows-latest`.
5. Uploads the NSIS installer from
   `nymeria-desktop/src-tauri/target/release/bundle/nsis/*.exe`.

The Windows installer is a client-only Tauri frontend. It does not build,
stage, or bundle `Nymeria/dist/nymeria-backend.exe`, and the release workflow
does not invoke PyInstaller. The PyInstaller spec remains manual-only and is
not a release gate. Testers must start or point to a separately installed
backend, then enter the backend URL and a `nym_...` account token in the
desktop setup wizard.

For a local Windows build from a checkout, install Rust and the Tauri CLI before
running `npm run tauri build`:

```powershell
cargo install tauri-cli --locked
```

The `terminal-client` job builds `nym` (`nymeria-cli/`) by calling
`.github/workflows/nym-build.yml`: six targets (Linux, macOS and Windows, each
on x86_64 and arm64), each on a machine of its own platform. Every target is
one archive, `nym-<target>.tar.gz` (`.zip` on Windows), with a `.sha256` beside
it. The archive holds the binary, `LICENSE`, and the license texts of what is
compiled in. The macOS and Windows jobs also run the client's tests, after the
upload; on a tag a failure there is reported without holding the release back,
so make a trial build first (below). `install.sh --nym` and `install.ps1 -Nym` find the archives by name in
the newest release that has them, so a renamed archive breaks both. The
binaries are not signed. Start `nym-build.yml` by hand for a trial build that
publishes nothing.

The GitHub Release job downloads these artifacts and attaches the `.whl`,
`.tar.gz`, Windows installer `.exe`, and terminal client files to the tag's
release. It waits for all three jobs, so a failed terminal client build holds
the release page back (PyPI does not wait). Tags containing `alpha`, `beta`, or
`rc` are marked as prereleases.

The `docker-images` job builds three container images (`nymeria-full`,
`nymeria-slim`, and `nymeria-single`) and can optionally push them to the
GitHub Container Registry. **Image publishing is off for the beta.** The job
pushes only when the repository variable `PUBLISH_IMAGES` is `true` AND the
workflow ran on a `v*` tag; that variable is unset, so the job builds without
pushing, as a smoke test. The namespace defaults to the registry path for the
repository owner and can be overridden via the `IMAGE_NAMESPACE` repository
variable.

Because the beta ships no container images, every Docker path builds from a
source checkout: the `install.sh --full` track clones the repository and
builds locally, and a `nymeria init` Docker setup needs the checkout too. The
image-based compose file that also ships inside the wheel
(`nymeria/setup/assets/`, kept byte-identical to
`Nymeria/docker-compose.single.published.yml` by a drift test in
`tests/test_setup_wizard_docker.py`) stays dormant until `PUBLISH_IMAGES` is turned
on; when it is, init pins `NYMERIA_VERSION` in `.env.docker` to the installed
package version, which matches the image tag (the release tag with `v`
stripped).

## Publishing The Python Package

Two independent, opt-in jobs can publish the wheel and source distribution
built by `python-package`. Both reuse that job's uploaded artifact (the exact
files that passed `twine check`, with the desktop frontend already bundled in),
so you can enable either, both, or neither.

`private-python-index` uploads to a private index with Twine. It runs on every
`v*` tag but skips itself unless the three repository secrets
`NYMERIA_PYPI_REPOSITORY_URL`, `NYMERIA_PYPI_USERNAME`, and
`NYMERIA_PYPI_PASSWORD` are set (pointing at a private simple index you
host). This is the recommended path during a closed beta: testers install with
`uv tool install nymeriaos --index <simple-index-url>`.

`pypi-publish` uploads to public PyPI (pypi.org) using tokenless OIDC (Trusted
Publishing), so there are no secrets to store. Like the image job it is opt-in
and tag-only: it runs only when the repository variable `PUBLISH_PYPI` is `true`
AND the workflow ran on a `v*` tag, and stays dormant otherwise. This is what
lets the default `install.sh` Slim track (`uv tool install nymeriaos`) resolve
from public PyPI.

One-time setup before flipping `PUBLISH_PYPI` (no code change needed):

1. Own the `nymeriaos` name on pypi.org (register the project name, e.g. by
   publishing one release manually, so the name exists and is yours).
2. On PyPI, under the project's Manage, Publishing page, add a GitHub Trusted
   Publisher bound to this owner/repository, workflow filename `release.yml`,
   and environment name `pypi`.
3. On GitHub, under Settings, Environments, create an environment named `pypi`.
   Optionally add a protection rule so only `v*` tags (or a named approver) can
   deploy to it.
4. Set the repository variable `PUBLISH_PYPI=true`.

The job runs in the `pypi` environment with only `id-token: write` (no other
elevated scope is required, because the same-run artifact download works with
the default token), publishes with `pypa/gh-action-pypi-publish@release/v1`,
passes `skip-existing` so re-running an already-published tag is idempotent, and
emits PEP 740 attestations by default.

## Release Steps

```bash
python scripts/sync_versions.py --set 0.2.0-beta.1
git add Nymeria/nymeria/__init__.py nymeria-desktop/package.json nymeria-desktop/src-tauri/Cargo.toml nymeria-desktop/src-tauri/Cargo.lock nymeria-desktop/src-tauri/tauri.conf.json nymeria-cli/Cargo.toml nymeria-cli/Cargo.lock
git commit -m "Bump version to 0.2.0-beta.1"
git tag v0.2.0-beta.1
git push origin main v0.2.0-beta.1
```

After the workflow finishes, confirm the GitHub Release has the wheel, source
distribution, Windows installer, and twelve `nym-*` files attached. `PUBLISH_IMAGES` stays off for
the beta, so expect no container images in the registry. If `PUBLISH_PYPI` is
enabled, confirm the new version appears at
`https://pypi.org/project/nymeriaos/`.
