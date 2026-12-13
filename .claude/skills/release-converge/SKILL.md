---
name: release-converge
description: Converge a new agent-sessions release onto this Mac after it is published. Use after a release, to roll out a new version, or to pin the new version.
user-invocable: true
disable-model-invocation: false
---

> Extends `quick:release-converge`. Load it first with the Skill tool; this file holds only this repo's overrides.

If the Skill tool cannot load `quick:release-converge`, say so, name the `quick` plugin (cc-marketplace) as the one to enable, and stop.

## Inputs (base skill's table)

| #   | Input             | Value                                                                                                                                                                  |
| --- | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Package name      | `code-is-magic-agent-sessions` (PyPI)                                                                                                                                  |
| 2   | Version           | the one `.github/workflows/release.yml` published; it runs on each push to main that bumps `[project].version`                                                         |
| 3   | Index             | PyPI                                                                                                                                                                   |
| 4   | Dotfiles pin line | Richard-Lynch/dotfiles `ansible/layers/common.yml`, `uv_packages_common` entry `name: code-is-magic-agent-sessions`, `version:` under `# renovate: datasource=pypi depName=code-is-magic-agent-sessions` |
| 5   | Ansible tags      | `packages-uv,agent-sessions`; add `shell-completions` only when completion items change                                                                                |
| 6   | Services          | the supervisor LaunchAgent, and the running `ccs mcp` servers (see Caveats)                                                                                            |
| 7   | Converge lock     | the base default; no override                                                                                                                                          |
| 8   | Dotfiles checkout | `~/code/dotfiles`                                                                                                                                                      |

## Step 3 and 4: config

- Per-account keys (`config_dir`, `label`, `cli_alias`) live under `agent_sessions_accounts` in dotfiles `ansible/machines/<host>.yml`; pools under `agent_sessions_pools`; every other `config.toml` table in `agent_sessions_config_base` (`ansible/layers/common.yml`).
- Never edit `~/.config/cc/config.toml` by hand: the role renders it.
- Arg spec: ansible-mac `roles/agent_sessions/meta/argument_specs.yml`. The role validates `config.toml` with the installed package's loader, so the new release must be installed first.

## Step 9: restart and validate

Restart the supervisor without asking: `launchctl kickstart -k gui/$UID/com.rlynch79.cc-supervise` (label `agent_sessions_supervise_label` in the machine file). Then `ccs list` shows `cc-launcher` back.

Validate, in order:

1. `ccs --version` shows the new version.
2. `ccs account aliases --check` exits 0 (exit 3 means a shim is out of sync).
3. `cc1 auth status --text` and `cc2 auth status --text` match each account's `label` in the machine file. Never paste an email or org into a PR or report.
4. `claude mcp get cc` for the home account and `cc2 mcp get cc` for sub2 (read-only; never hand-set `CLAUDE_CONFIG_DIR`). Expected command `~/.local/bin/ccs` with args `mcp` once #44 ships, the uv venv path before.
5. `head -1 ~/.cache/ccs/init.zsh` shows the new version after one `ccs` run (#45).

## Caveats (report step)

`ccs mcp` servers inside running Claude sessions keep the old code until those sessions restart. Say so in the report; do not restart the owner's sessions. `cc-launcher` restarts with the supervisor.
