---
name: release-converge
description: Converge a new agent-sessions release onto this Mac after it is published. Use after a release, to roll out a new version, or to pin the new version.
user-invocable: true
disable-model-invocation: false
---

> Extends `quick:release-converge`. Load it first with the Skill tool; this file holds only this repo's overrides.

If the Skill tool cannot load `quick:release-converge`, retry once after a minute (plugins can still be loading at session start). If it still fails, read the base file from the installed plugin cache (`~/.claude/plugins/cache/cc-marketplace/quick/<version>/skills/release-converge/SKILL.md`) and say so in the report; stop only if that is missing too, naming the `quick` plugin (cc-marketplace) as the one to enable.

If this session refuses git outside its own worktree (worktree-isolated sessions do), don't route around the refusal: run the converge from a session started in `~/code/ansible-mac`, or stop and ask the owner to run `git -C ~/code/dotfiles pull --ff-only`.

## Inputs (base skill's table)

| #   | Input             | Value                                                                                                                                                                  |
| --- | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Package name      | `code-is-magic-agent-sessions` (PyPI)                                                                                                                                  |
| 2   | Version           | the one `.github/workflows/release.yml` published; it runs on each push to main that bumps `[project].version`                                                         |
| 3   | Index             | PyPI                                                                                                                                                                   |
| 4   | Dotfiles pin line | Richard-Lynch/dotfiles `ansible/layers/common.yml`, `uv_packages_common` entry `name: code-is-magic-agent-sessions`, `version:` under `# renovate: datasource=pypi depName=code-is-magic-agent-sessions` |
| 5   | Ansible tags      | `packages-uv,agent-sessions`; add `shell-completions` only when completion items change                                                                                |
| 6   | Services          | the supervisor LaunchAgent only; running `ccs mcp` servers inside Claude sessions are not restarted (see Caveats)                                                                                            |
| 7   | Converge lock     | the base default; no override                                                                                                                                          |
| 8   | Dotfiles checkout | `~/code/dotfiles`                                                                                                                                                      |

## Step 3 (New config keys) and step 4 (Argument spec)

- Per-account keys (`config_dir`, `label`, `cli_alias`) live under `agent_sessions_accounts` in dotfiles `ansible/machines/<host>.yml`; pools under `agent_sessions_pools`; every other `config.toml` table in `agent_sessions_config_base` (`ansible/layers/common.yml`).
- Never edit `~/.config/cc/config.toml` by hand: the role renders it.
- Arg spec: ansible-mac `roles/agent_sessions/meta/argument_specs.yml`. The role validates `config.toml` with the installed package's loader, so the new release must be installed first.

## Step 9 (Restart and validate)

Restart the supervisor without asking: `launchctl kickstart -k gui/<uid>/com.rlynch79.cc-supervise`, with the literal uid from `id -u` (the auto-mode classifier refuses `$UID`; label `agent_sessions_supervise_label` in the machine file). Confirm the restart from launchd, not `ccs list`: `launchctl print gui/<uid>/com.rlynch79.cc-supervise` shows a new `pid` and a higher `runs` than before. cc-launcher is a supervised session, not the supervisor, so its STARTED time may not change. Verified 2026-12-13 during the 0.19.0 converge: the kickstart leaves every other running session alive (`ccs list` NAME/STATE identical before and after).

Validate, in order:

1. `ccs --version` shows the new version.
2. `ccs account aliases --check` exits 0 (exit 3 means a shim is out of sync).
3. `ccs claude --account sub1 auth status --text` and `ccs claude --account sub2 auth status --text` each show a signed-in Claude subscription, and the two are different logins: compare the two emails in the shell without printing them (for example, test whether they are equal and print only the result). The machine file's `label` (for example "Max, first") is a human name and won't appear in the output. Never paste an email or org into a PR or report; say "distinct logins: yes/no".
4. `ccs claude --account sub1 mcp get cc` and `ccs claude --account sub2 mcp get cc` (read-only; never hand-set `CLAUDE_CONFIG_DIR`). Expected command `~/.local/bin/ccs` with args `mcp` once #44 ships, the uv venv path before.
5. `head -1 ~/.cache/ccs/init.zsh` shows the new version after one `ccs` run (#45).

## Caveats (step 10, Report)

`ccs mcp` servers inside running Claude sessions keep the old code until those sessions restart. Say so in the report; do not restart the owner's sessions.
