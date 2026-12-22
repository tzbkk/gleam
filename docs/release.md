# Release process

Releases are cut by pushing a `v*` tag. The `publish` workflow
(`.github/workflows/publish.yml`) uploads to PyPI **if and only if** both
hold: a new `v*` tag was pushed, and the `ci` workflow succeeded on that
exact commit (a `ci-gate` job waits for the ci run of the tagged commit and
fails closed). PyPI uploads use trusted publishing (OIDC); no API token is
stored anywhere.

## One-time PyPI setup

Configure GitHub trusted publishing on pypi.org (Account settings →
Publishing → "Add a pending publisher"):

- PyPI project name: `debian-gleam`
- Owner: `tzbkk`
- Repository: `gleam`
- Workflow filename: `publish.yml`
- Environment name: `pypi`

The first successful publish creates the project. The `publish` job runs in
the GitHub environment `pypi`; add protection rules there if you want
manual approval before uploads.

**Naming**: the PyPI distribution name is `debian-gleam` because plain
`gleam` on PyPI is an unrelated 2014 package (interactive visualization,
last upload 0.1.2). The import package and the `gleam` console script keep
their names; only the distribution name differs.

## Cutting a release

1. Set the new version in `pyproject.toml` (`version = "X.Y.Z"`) — it is
   the single source of truth; `gleam version` and the package metadata
   follow it. Refresh `uv.lock` so its root `debian-gleam` package records
   the same version:
   ```bash
   uv lock
   ```
   Both workflows run `uv sync --locked`; had the lock been stale, `uv sync`
   would rewrite it in the tagged checkout, leaving tracked `uv.lock`
   modified and turning the dynamic version into
   `X.Y.Z+git0.g<hash>.dirty`, which fails the publish version check.
2. Regenerate the goldens, because the version is part of them: observation
   ids are content hashes and the provenance User-Agent carries the
   package version, so every bump changes one observation id. Expect
   exactly one changed golden, `tests/goldens/investigate-completed-ok.json`
   (one line, the id only); review that diff and commit it with the bump.
   ```bash
    uv run --no-sync python tests/goldens/regenerate.py
   git diff --stat tests/goldens/
   ```
   Any other changed golden is a bug to fix, not a release step.
3. Prove the installed package, not only the source tree. A source-tree
   checkout reads `pyproject.toml` directly; an installed package has no
   such file and must get the version from the `debian-gleam` distribution
   metadata, which the unit tests only simulate:
   ```bash
   uv build --out-dir dist && uv venv /tmp/gleam-wheel
   uv pip install --python /tmp/gleam-wheel/bin/python dist/debian_gleam-X.Y.Z-py3-none-any.whl
   /tmp/gleam-wheel/bin/python -m gleam version    # must print X.Y.Z
   ```
4. Commit the bump, the refreshed `uv.lock` and the regenerated golden
   (suite green), then tag and push:
   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```
5. The `publish` workflow starts, waits for the ci run of that commit,
   then verifies `tag == pyproject version == gleam version`, builds and
   checks the sdist/wheel (twine, package data, LICENSE), and uploads.

A failed ci, a version mismatch, or no tag means nothing is published.

## Notes

- `ci.yml` triggers on every push, including tags. That is load-bearing:
  the gate needs a ci run for the tagged commit. Do not filter ci to
  branches only.
- Distributions are built once (in the `build` job) and published from the
  uploaded artifact, so what is checked is exactly what is uploaded.
- A source git checkout reports the dynamic version: the pyproject base
  plus `+git<N>.g<hash>` (`.dirty` while tracked files differ), e.g.
  `0.2.4+git87.gf3e5b1d`; on the exact clean tag it prints the plain base,
  which is what the publish check compares. The provenance User-Agent
  keeps the release base alone (`gleam/X.Y.Z`), so observation ids and the
  pinned goldens move only when the pyproject version does.
