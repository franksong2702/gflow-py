# Releasing gflow-py

1. Move the `## [Unreleased]` entries in `CHANGELOG.md` under a new `## [X.Y.Z] - YYYY-MM-DD`
   heading, and add the compare link at the bottom.
2. Bump the version in **both** `pyproject.toml` and `src/gflow/__init__.py`, and the
   `gflow-py` entry in `uv.lock` (or run `uv lock`). `tests/test_release_hygiene.py`
   fails if these four disagree.
3. Merge that PR to `main` with CI green.
4. Tag and push: `git tag vX.Y.Z && git push origin vX.Y.Z`.
   The **Release** workflow checks the tag matches the version, builds the sdist and
   wheel, smoke-tests `gflow --version` from the wheel, and creates the GitHub release
   with the CHANGELOG section as notes.

To dry-run the build without releasing: Actions → Release → *Run workflow*.

Users can pin a release with
`uv tool install "gflow-py[browser,mcp] @ git+https://github.com/franksong2702/gflow-py.git@vX.Y.Z"`.

PyPI publishing is not set up yet. To add it, configure a PyPI Trusted Publisher for
this repo and workflow, then add a `pypa/gh-action-pypi-publish` step to the `release` job.
