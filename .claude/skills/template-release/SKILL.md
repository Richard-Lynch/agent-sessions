---
# managed by template-core: updated with the template (lifecycle L16). Your own skills go beside it.
name: template-release
description: Announce a change in this Python library's changelog and release it to PyPI - add a changelog fragment to a PR, open or update the release PR, and merge it. Use when a PR changes the package, the fragments check fails in `make check-core`, or the user asks to release, cut a version, bump the version or edit CHANGELOG.md.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make fragment:*)
  - Bash(make check-core:*)
  - Bash(git status:*)
  - Bash(git diff:*)
---

# Release a library (L16)

A PR never edits `[project].version` or adds a CHANGELOG section: it adds a changelog fragment,
and one release PR collects them (`python/changelog.d/README.md` has the types).

1. In each PR that changes `python/src/` or `pyproject.toml`'s `[project]`:
   `make fragment TYPE=<breaking|added|changed|deprecated|removed|fixed|security> TEXT="<one line>"`
   and commit the file it writes. A PR users would not notice (tests, docs, tooling) is labelled
   `no-changelog` instead (ask the user; Renovate's PRs carry it already). The label is declared
   in `.github/repo-settings.json`: if the repo lacks it, `make repo-apply` on the host creates it.
2. `make check-core` runs the fragments check against origin/main, as CI's core job does.
3. To release, on the host: `make release-pr ARGS=--dry-run` shows the version and the section;
   `make release-pr` (ask the user first: it force-pushes `release/next` and opens or updates the
   PR) rebuilds `release/next` from origin/main, bumps the version by the strongest fragment, writes
   the CHANGELOG section, refreshes `python/uv.lock` and deletes the fragments. The lock is
   refreshed with the host's `uv` (`uv lock --directory python`), not the devcontainer's: if CI's
   `uv sync --locked` then fails on the release PR, run `make python-setup` on its branch and push.
4. Merge the release PR once its checks pass; `release.yml` then publishes to TestPyPI and PyPI,
   tags `vX.Y.Z` and creates the GitHub release. Run `make release-pr` again whenever new fragments
   land before the merge: it rebuilds the branch, never rebases it.
