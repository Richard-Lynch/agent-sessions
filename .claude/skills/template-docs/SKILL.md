---
# managed by template-core: updated with the template (lifecycle L12). Your own skills go beside it.
name: template-docs
description: Keep REPO.md, PURPOSE.md and MODULE.md valid and REPO.md's index fresh. Use when `make lint` fails on the docs check, after adding a top-level directory or module, or when the user asks to update the repo map.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make docs-index:*)
  - Bash(make lint:*)
---

# Keep the docs valid (L12)

The repo describes itself: `REPO.md` (the map, with a generated index), a `PURPOSE.md` in every
top-level directory and a `MODULE.md` in every module, each with frontmatter checked against a
schema. Navigate by REPO.md, then PURPOSE.md, then MODULE.md.

1. Edit the frontmatter by hand (never `depends_on`: `make deps-sync` writes it).
2. `make docs-index`: rewrites REPO.md's index from every PURPOSE.md and MODULE.md, and its
   required-checks table (`<!-- dk:checks -->`) from `.github/rulesets/`, adding the table when
   REPO.md has none. Run it after a ruleset changes (a template update, a stack added or removed).
3. `make lint`: its docs check names any file that breaks its schema, with the field.

A new top-level directory needs its own `PURPOSE.md` (name, purpose, owner, committed, contents)
before `make lint` passes.
