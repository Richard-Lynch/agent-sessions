---
# managed by template-core: updated with the template (lifecycle L14). Your own skills go beside it.
name: template-friction
description: Decide whether a problem comes from template-core (an owned or seeded file, dk, the make bridge, the devcontainer or compose, the CI workflows, a Renovate preset, an update) rather than this project's code, and report it to template-core instead of patching around it. Use when a make target, hook, CI job, dk command or `make update` fails in a way the project's own code doesn't explain, or before editing a file headed `managed by template-core`.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make template-why:*)
---

# Report template friction (L14)

This repo is generated from template-core and kept in step with it. A problem the template
causes is fixed once in template-core and reaches every repo through `make update`, not here.

## Is it the template's problem?

Likely, if any of these hold:

- the file involved says `managed by template-core` (owned) or `Seeded by template-core` (seeded);
- the error comes from `dk`, the make bridge (`make/bridge.mk`, `tools/dev.py`), a git hook, the
  devcontainer or compose, a `workflows-*` CI job or a Renovate preset;
- it started right after `make update` or a Renovate copier PR.

`make template-why FILE=<path> [FILE="a b"]` says, for each path, whether it is owned, seeded, example
or project, which layer owns it, the template version, and whether an owned file was edited here.
Project paths are this repo's to fix as usual.

## The rule

Never hand-edit an owned file: the next update conflicts, and the fix never reaches the fleet. If
you must unblock now, work around it in a project-owned place (`project.mk`, a config overlay such
as `python/ruff.toml`, your own code) with a comment linking the friction issue.

## Report it

1. Write a draft to `logs/friction-<short-slug>.md` (logs/ is gitignored):

   ```markdown
   # <one-line title: what breaks, where>

   ## What happened
   <the command, and its output trimmed to what matters>

   ## Expected
   <what should have happened>

   ## Workaround
   <what you did locally, or "none">

   ## Paths
   <one owned or seeded path per line>
   ```

2. `make friction FILE=logs/friction-<slug>.md ARGS=--dry-run`: shows the issue it would file on
   template-core (with this repo, its template version, stacks, dk version and each path's owner
   added) or the open `friction` issue it would comment on instead.
3. Show the user the dry run. Only when they agree, `make friction FILE=logs/friction-<slug>.md`
   (it asks for approval: it writes to GitHub). Report the issue URL, and put it in any workaround's
   comment.

When the fix is released, the issue is commented with the version: take it with `make update`.
