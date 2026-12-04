---
# managed by template-core: updated with the template (lifecycles L3, L9b). Your own skills go beside it.
name: template-stack
description: Add a stack (python, db, web...) to this repo or remove one, through make. Use when the user wants to add or remove a stack, a language or a layer such as a database, or asks what stacks the repo has.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make add-stack:*)
  - Bash(make remove-stack:*)
  - Bash(make check:*)
  - Bash(git status:*)
---

# Add or remove a stack (L3, L9b)

The stacks are the top-level directories with a `stack.mk` (`python/`, `db/`...); `.copier-answers.yml`
lists them under `stacks`. Each stack is a template-core layer: never create or delete one by hand.

## Add one (L3)

1. The tree must be clean (`git status`): commit or stash first. The commands refuse a dirty tree.
2. `make add-stack STACK=<stack>`: copier brings the stack's directory, its seeds and its wiring
   (compose include, CI caller, ruleset, CODEOWNERS line). Nothing else changes but the shared files.
3. `make check`: the next `make` on the host rebuilds the devcontainer first (its config changed),
   and the stack's setup may write its lockfile (`web/pnpm-lock.yaml`): check `git status`.
4. Commit everything as one change, e.g. `feat: add the db stack`, and open its PR.
5. Once it is merged, `make repo-apply` (on the host, as a repo admin; ask the user first: it
   changes GitHub) makes the stack's `ci-<stack>` ruleset live, so its checks are required.

## Remove one (L9b)

1. Move anything you want to keep out of the stack's directory: it is deleted, edits included.
2. On a clean tree, `make remove-stack STACK=<stack>`, then `make check`, then commit and open the PR.
3. The PR cannot merge while the stack's ruleset still requires checks it no longer runs: from the
   PR's branch, `make repo-apply` (ask the user first) deletes that ruleset. `make repo-check` then
   matches.

If a command fails, report its output; don't work around it with copier or git directly.
