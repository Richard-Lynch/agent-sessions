# Lifecycles (template-core)

<!-- managed by template-core: generated from its lifecycles.toml, updated with it. -->

Each operation in this repo's life, from creation to cleanup: the `make` target that does
it, and the Claude Code skill (`.claude/skills/template-*`) that drives that target. Use
the target, never the tools underneath it.

| ID | Lifecycle | Target | How | Verifies | Skill |
| --- | --- | --- | --- | --- | --- |
| L1 | Create a repo | `make bootstrap` | `uvx copier copy gh:Richard-Lynch/template-core <dir>` (the one raw command, OD-8), then `make bootstrap` in it | one commit, pushed to a new GitHub repo, settings applied, first CI run green | `cc-marketplace:new-repo` |
| L3 | Add a stack | `make add-stack` `make repo-apply` | `make add-stack STACK=<stack>` on a clean tree, `make check` (the host rebuilds the devcontainer), commit with any lockfile it made; after merging, `make repo-apply` adds the stack's ruleset | the stack's directory and seeds arrive; every other path is unchanged but the shared ones; the gate passes; after merging, its `ci-<stack>` ruleset is live | `template-stack` |
| L4 | Take a template release | `make update` `make drift` `make repo-apply` | merge Renovate's copier PR, or `make update [VERSION=vX.Y.Z]`; `make drift` (and the weekly drift workflow) says whether one is waiting; when it changes `.github/rulesets/`, `make repo-apply` from the PR's branch before merging, or the drift workflow's rulesets job fails | `_commit` is the new tag, no conflicts, the gate passes, GitHub's rulesets match .github/ | `template-update` |
| L9b | Remove a stack | `make remove-stack` `make repo-apply` | `make remove-stack STACK=<stack>` on a clean tree, commit, open the PR, then `make repo-apply` from that branch: it deletes the stack's ruleset, whose checks the PR no longer runs | the stack's directory and wiring are gone; the gate passes; its ruleset is gone, so no PR waits on its checks | `template-stack` |
| L9d | Clean up a checkout | `make clean` | `make clean` on the host (`make down` stops the containers but keeps the volumes) | nothing this checkout made is left in Docker (containers, volumes, images) | `template-clean` |
| L12 | Keep the docs valid | `make docs-index` `make lint` | edit the frontmatter or a ruleset, `make docs-index`; `make lint` runs `dk docs check` | REPO.md, every PURPOSE.md and MODULE.md match their schemas; REPO.md's index and required-checks table (from .github/rulesets/) are fresh | `template-docs` |
| L14 | Report template friction | `make template-why` `make friction` | `make template-why FILE=<path>`; draft in logs/, `make friction FILE=<draft> ARGS=--dry-run`, then without it once the user agrees | the problem is the template's (owned or seeded path, dk, bridge, CI, preset); one deduped friction issue on template-core carries the repo's facts | `template-friction` |
| L16 | Release a library | `make fragment` `make release-pr` | each PR adds `make fragment TYPE=<type> TEXT=...` (CI's check-core checks it); `make release-pr` on the host opens or updates release/next; merge it, and release.yml publishes and tags | each PR that changes what users get carries a fragment (or the no-changelog label); one release PR bumps the version and writes the CHANGELOG section from them; merging it publishes and tags | `template-release` |
| F4 | Regenerate a repo | `make regenerate` `make repo-apply` | on a clean tree, `make regenerate [VERSION=vX.Y.Z]` (copier recopy with the stored answers), review the diff, commit; across a major the required checks change, so `make repo-apply` from the PR's branch before it can merge | owned files are the template's again, seeds and project code are untouched, the gate passes, GitHub's rulesets match .github/ | `template-update` |
