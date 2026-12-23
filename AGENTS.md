<!-- Seeded by template-core: this file is yours. -->

# AGENTS.md

Rules for any agent working in agent-sessions.

## Find your way: REPO.md → PURPOSE.md → MODULE.md

Read the docs before the code. Three kinds of doc describe this repo, each with validated YAML
frontmatter (a flat subset: `key: value` or `key: [a, b]`, one per line):

- **`REPO.md`** (root): what the repo is, its stacks and entrypoints, and an index of every
  directory and module (between the `dk:index` markers; generated, never edited by hand).
- **`PURPOSE.md`** (every top-level directory): what the directory is for, who owns it (`template`
  or `project`) and whether it is committed.
- **`MODULE.md`** (every module under `python/src/<package>/modules/`): what the module does, its
  status, the interfaces it serves and `depends_on`, the other modules it may import.

## Rules

- **`make <target>` is the only entrypoint**, on the host and inside the devcontainer alike: on the
  host it runs the target in this checkout's devcontainer (starting or rebuilding it if needed).
  Never install tools on the host. `make check` is the gate: run it before declaring work done.
- **Git:** edit, commit and push from the host; the hooks run in the devcontainer. Work on a branch
  and open a PR (`gh pr create`): `main` only accepts squash-merged PRs with green CI.
- **After a PR merges**, update the main checkout (the first entry of `git worktree list`):
  `git -C <main checkout> pull --ff-only`. It should be on `main` with no pending changes. If it has
  uncommitted changes to tracked files or commits not on `origin/main`, or is not on `main`, leave
  it as it is and tell the owner: never stash, reset or switch it. If this session refuses git
  outside its own worktree, don't work around that: give the owner the command to run.
- **Lifecycles** (add a stack or module, take a template release, clean up...) are listed in
  `docs/template/lifecycles.md`, each with its make target and the `.claude/skills/template-*`
  skill that drives it: use them rather than the tools underneath.
- **After a release**, converge it onto the Mac with `.claude/skills/release-converge`.
- **Is it the template's problem?** If a failure involves a file headed `managed by template-core`
  or `Seeded by template-core`, `dk`, the make bridge, a hook, the devcontainer, CI or a Renovate
  preset, or began with a template update, `make template-why FILE=<path>` says whose it is. Don't
  patch an owned file: report it with the `template-friction` skill (`make friction`), and work
  around it only in a project-owned place, with a comment linking the issue.
- Every development operation is a make target (`make` lists them). Add this project's own to
  `project.mk`, with a `## ` description; never edit the template-owned `Makefile` or `stack.mk`.
- **Ownership.** Files headed `managed by template-core` are the template's: never edit them here;
  change the template and take it with `make update`. Files headed `Seeded by template-core` (this
  one, README.md, REPO.md, the config overlays such as `python/ruff.toml`) were written once and
  are yours. Answers change through `make update ARGS="-d <question>=<value>"`.
- Python: suppressions name the rule and give a reason (`# ruff: ignore[rule-name] why`); no `Any`,
  no `cast`. Add a new suppression only when it is truly required: restructure first (a constant
  for a magic value, or an existing helper that already carries a justified one, such as
  `claude.process.clean_env()` instead of a new `os.environ` read). An older ruff than the pinned one
  (for example the host formatter hook's) re-wraps `# ruff: ignore[...]` lines and drops the
  comment, so edit files that carry one with a script rather than Edit/Write, and check
  `git diff -U0 | grep 'ruff: ignore'` before committing.
- **Specs and issue bodies never name release numbers.** Parallel agents ship releases in between,
  so a written number goes stale within hours. Say "bump the version (minor for features, patch
  for fixes)" and order work with issue links ("after #25 merges", "blocked by #13"). Only a
  deliberate major may be named, as a milestone rather than a sequence.
- Python dependencies: `make python-add ARGS=<pkg>` (respects the cooldown), then commit
  `python/uv.lock`. Patterns for typing and pydantic: `docs/template/python.md`.
- Scripts are Python (stdlib where possible); shell only where clearly better.
- Session output and scratch files go in `logs/` (gitignored); local datasets in `data/`.
