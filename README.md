<!-- Seeded by template-core: this file is yours. -->
# agent-sessions

Run, list, attach to and supervise Claude Code sessions. `ccs` is one command line and an MCP
server over the same functions. Each session runs in ccs's own tmux server (the default) or as
one of Claude Code's own background sessions (`claude --bg`), and moves between the two keeping its
conversation; every session it starts has Remote Control on, so it shows up in the Claude app on
your phone, and you attach to it, detach (Ctrl+Z) and leave it running (Shift+Ctrl+Z opens the agents view from a tmux session). It adds names, defaults, a picker,
safe message delivery, supervision of always-on "keepalive" sessions, and an MCP surface so one
Claude session can start and manage others. `ccs heavy -- COMMAND` is a machine-wide queue for
heavy jobs (`make check`, test matrices): only `[heavy] slots` of them run at once, whichever
session, repo or terminal starts them.

Requires macOS (the only platform it is tested on), Python 3.13+ and Claude Code 2.1.311 or later.
`fzf` is optional and turns `ccs list` into a picker.

```bash
uv tool install code-is-magic-agent-sessions   # installs the `ccs` command
```

## Quick start

```bash
ccs ~/code/my-repo          # new background session there, attached; Ctrl+Z detaches to the shell, it keeps running
ccs list                    # every session: a picker on a terminal (enter attaches, ? lists its keys)
ccs attach my-repo-0930     # back into a session by name or id
ccs peek my-repo-0930       # its screen, without attaching
ccs send my-repo-0930 "run the tests"   # type a message into it, confirmed
ccs stop my-repo-0930       # stop it; `ccs resume my-repo-0930` brings it back
ccs doctor                  # what cc can see, and what is wrong
```

`ccs mcp install` registers the MCP server with Claude Code, so any session can list, start, peek
at and message others. Preferences live in `~/.config/cc/config.toml`.

Use several Claude subscriptions with [accounts](python/docs/usage.md#accounts); a session stays
on the account it started on.

Docs: [quick start](python/docs/quickstart.md), [usage](python/docs/usage.md) (every command, the
config file, keepalive and supervision, the MCP tools) and
[release notes](python/docs/release-notes.md). Changes: [CHANGELOG](python/CHANGELOG.md).

Generated from [template-core](https://github.com/Richard-Lynch/template-core):
`.copier-answers.yml` records the version and answers; Renovate opens a PR for each template release
(or `make update` takes it locally, and `make drift` says whether you are behind). Start with
[REPO.md](REPO.md), the map of this repo.

## Develop

Host needs: docker (with compose), python3 and node (for the devcontainer CLI). Everything else runs
in this checkout's devcontainer, the same one CI uses. Each checkout and git worktree gets its own.

```bash
make bootstrap # once, after `copier copy`: git init, devcontainer, first commit, GitHub repo, CI
make up         # build/start the devcontainer (postCreate: `make setup` = deps + git hooks)
make            # list targets; on the host every target runs in this checkout's container
make check      # the gate: every hook and linter, types, tests
make fix        # format + autofix
make clean      # remove all this checkout made in Docker (`make down` keeps the volumes)
make test-on PYTHON=3.13 # tests on another interpreter of the support window
make build               # sdist + wheel into python/dist/
make python-docs  # docs with live reload; `make urls` prints the address
make urls       # host addresses of the dev servers (ports are Docker-assigned per checkout)
```

Every lifecycle (add a stack or a module, take a template release, clean up) is a make target
with a Claude Code skill: [docs/template/lifecycles.md](docs/template/lifecycles.md).

Commit and push as usual from the host or the container: the git hooks run in the devcontainer.
`main` is protected: changes land by squash-merged PR once CI is green. Repository settings
(rulesets, environments, Pages) are code in `.github/`: `make repo-check`, `make repo-apply`.

## Release

Each PR that changes the package adds a fragment with `make fragment TYPE=<type> TEXT="…"`
(see [python/changelog.d/README.md](python/changelog.d/README.md)); it never edits the version or
`python/CHANGELOG.md`. `make release-pr` opens the release PR (`release/next`), which bumps
`[project].version` and writes the CHANGELOG section from the fragments. Merging it makes CI
publish to TestPyPI and PyPI (Trusted Publishing), tag the version and create the GitHub release.
