<!-- Seeded by template-core: yours. Delete this directory to stop using changelog fragments. -->
# Changelog fragments

A PR that changes what the package's users get (anything under `src/`, or `pyproject.toml`'s
`[project]` table other than `version`) adds one file here instead of editing `CHANGELOG.md`, so
PRs merge in any order without conflicts. One release PR later collects them into `CHANGELOG.md`.

Add one with `make fragment TYPE=<type> TEXT="<one line for the changelog>"`. It writes
`<slug>.<type>.md`, the slug taken from the branch name (`ARGS="--slug name"` picks another).

| Type         | For                                  | Bumps                       |
| ------------ | ------------------------------------ | --------------------------- |
| `breaking`   | a change that breaks callers         | major (minor while 0.x)     |
| `removed`    | something taken away                 | major (minor while 0.x)     |
| `added`      | a new feature                        | minor                       |
| `deprecated` | something that will go               | minor                       |
| `changed`    | a change in existing behaviour       | patch                       |
| `fixed`      | a bug fix                            | patch                       |
| `security`   | a vulnerability fixed                | patch                       |
| `notes`      | plain-language release notes (extra) | none: it needs a typed one  |

The body is the bullet's text; the release adds the PR number. The gate (`make check-core`, CI's
core job) fails a PR that changes a shipped path without a fragment, or that edits
`[project].version` or a CHANGELOG version heading outside a `release/*` branch. When users see no
change (tests, docs, tooling), label the PR `no-changelog` instead; Renovate's PRs carry it.
`.github/repo-settings.json` declares the label, so `make repo-apply` creates it in the repo.

To release, `make release-pr` on the host opens (or updates) the one release PR, `release/next`: it
bumps `[project].version` by the strongest fragment, writes the CHANGELOG section and deletes the
fragments. Merging it runs `release.yml`, which publishes the package and tags the release.
