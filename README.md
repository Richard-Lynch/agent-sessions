<!-- Seeded by template-core: this file is yours. -->
# agent-sessions

Run, list, attach to and supervise Claude Code sessions: one command line (`ccs`) and an MCP
server over the same functions, built on Claude Code's own background sessions (`claude --bg`).

```bash
uv tool install code-is-magic-agent-sessions   # installs the `ccs` command
ccs --version
ccs mcp                                        # the MCP server, over stdio
```

Status: early. Built so far: `ccs new` (a background session with Remote Control on, then
attach; `-d` to leave it detached), `ccs attach`, `ccs stop`, `ccs resume` (bare, same id;
`--fork` for a copy), `ccs adopt` (move a session running in VS Code, a plain tab or a legacy tmux
pane into a background session; `--all-legacy --manifest` drains them; like `resume`, it refuses a
folder that is not trusted before stopping anything, and `--trust` approves it), `ccs list` (an fzf
picker on a terminal; `--plain`/`--json`/`--all`, with interactive sessions placed by process
ancestry and stopped transcripts joined in), `ccs doctor`, `ccs peek` (the screen from `claude logs`, rendered), `ccs send` (a message typed
through a private `claude attach` pty into an EMPTY input box, confirmed, then detached; refused on
a permission prompt, in shell mode, on a stopped or unknown session, on a keepalive session or when
another terminal is attached), `ccs rename`, `ccs heal` / `ccs restart` / `ccs keep` and the hidden `ccs supervise` loop
(keeps every `[[keepalive]]` entry alive and reachable, bound to its session id by key), `ccs
claude …` (passthrough), shell completion of live session names, and `ccs mcp` (`ccs mcp install`
registers it with claude) with `list_sessions`, `new_session`, `resume_session`, `stop_session`
(only sessions cc started, never a keepalive one), `peek`, `send_message`, `heal_session`,
`keepalive_status` and `version`. Preferences live in `~/.config/cc/config.toml` (the package's
own defaults are generic: the cwd, `~`, claude's permission mode). macOS first; it needs Claude
Code 2.1.311 or later.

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

Merge a PR that bumps `[project].version` in `python/pyproject.toml` and adds its section to
`python/CHANGELOG.md`. CI then publishes to TestPyPI and PyPI (Trusted Publishing), tags the
version and creates the GitHub release.
