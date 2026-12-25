---
# managed by template-core: updated with the template (lifecycles L4, F4). Your own skills go beside it.
name: template-update
description: Take a newer template-core release into this repo, or check whether one is waiting. Use when the user asks to update the template, sync with template-core, review or fix a Renovate copier PR, or whether the repo is behind.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make drift:*)
  - Bash(make update:*)
  - Bash(make regenerate:*)
  - Bash(make check:*)
  - Bash(git status:*)
  - Bash(git diff:*)
---

# Take a template release (L4)

Renovate opens a PR for every template-core tag; its CI decides. To do it locally:

1. `make drift`: fails and names the version if a newer template-core release exists.
2. On a clean tree, `make update` (the newest tag) or `make update VERSION=vX.Y.Z`. It runs copier,
   `make setup`, refreshes REPO.md's index and runs the gate. When the release changes the dev
   image (a new dk), that refresh still ran the old dk: run `make docs-index` again (the next
   `make` rebuilds the devcontainer onto the new one) and commit REPO.md with the update.
3. Conflicts show as `<<<<<<<` markers or `.rej` files in owned files (`managed by template-core`):
   take the template's side unless the user says otherwise, since owned files are not yours to edit.
   Seeded files (`Seeded by template-core: yours`) are never touched by an update.
4. `make check` green, then commit: `chore: template-core vX.Y.Z`. In a python library the update
   changes template-owned files the fragments check may count as shipped (under `python/src/`, or
   `pyproject.toml`'s `[project]`): label the PR `no-changelog` (ask the user), or add a fragment
   with `make fragment` when users will see the change.
5. If the diff touches `.github/rulesets/` (a major release renames or adds required checks), the
   PR cannot merge while GitHub still requires the old checks: from the PR's branch, run
   `make repo-apply` (on the host, as a repo admin; ask the user first: it changes GitHub), then
   `make repo-check`. When the release notes say a new check's workflow has to be on main first
   (`disclosure gate`), apply after the merge instead. `make docs-index` refreshes REPO.md's required-checks table to match. Until
   GitHub matches, the weekly drift workflow's `rulesets` job fails and names the ruleset and field
   (or a required check that never reported on main); it only reports, and `make repo-apply` fixes it.

An option turned on later (a new interface, `has_docs`) brings its seeded files only with
`make update ARGS="-d reseed=[<stack>]"`. To turn an example off use `make example-off`, never a
bare `make update ARGS="-d python_example=false"`.

## Regenerate (F4)

When the repo has drifted far from the template (owned files edited by hand, an old layout, a
release that breaks pre-stable, D67), on a clean tree: `make regenerate` (or
`make regenerate VERSION=vX.Y.Z`) re-applies the template with the stored answers. Owned files
become the template's again; seeded files and project code are kept (a seed you deleted comes
back: delete it again). Review `git diff` with the user before committing. Rulesets follow as
in step 5: a regeneration across a major always changes them.
