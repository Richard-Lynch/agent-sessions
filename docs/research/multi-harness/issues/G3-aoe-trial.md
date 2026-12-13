# G3: Agent of Empires trial, on the same tasks as G1 and G2

Labels: `multi-harness`, `experiment`. Size: S (about two hours). **Needs the owner**: it installs a
tool that asks to write hook entries into each agent's settings, and it ends with a phone test.

## Why

Agent of Empires (AoE; MIT, Rust) already does most of what the multi-harness work would build:
a daemon with recovery, tmux and structured sessions, worktrees, config-directory accounts, a full
CLI with JSON, an MCP server with scoped child credentials, and a web page with push. One research
stream recommended adopting it with ccs as a companion. Its known weak points for this owner are
unproven Codex resume on macOS with a ChatGPT login, thin pi support, structured control only
through pinned adapters, and hook writes into settings files that the ccs accounts share.

The point of this trial is a **measured comparison**, not a pass or fail: for each thing that does
not work, note what it would cost to fix or live with.

Background and the full step table with commands: `docs/research/multi-harness/findings/07-aoe-adopt-vs-build.md`,
section 10 ("Trial"). Read at commit `6b35052`; record the version installed.

## Before starting

1. Back up `~/.claude/settings.json`, each ccs account directory's settings, and `~/.codex`.
2. Note AoE's app directory (`~/.agent-of-empires` on macOS).
3. Use a throwaway repo. To undo: `aoe serve --stop`, `aoe uninstall`, restore the backups.
4. Do not enable `--remote` (a public tunnel). Use `--tailnet` only.

## Steps (commands are in the findings file)

| #   | Step                                                                                                 | Gate? |
| --- | ---------------------------------------------------------------------------------------------------- | ----- |
| 1   | Install; `aoe agents`; `aoe hooks status`                                                            |       |
| 2   | Hook writes: decline first and check state still works; then approve and diff every settings file    | Yes   |
| 3   | Send gate and wait: send, wait for idle, capture; then send while a draft is in the composer         | Yes   |
| 4   | Codex, pi and opencode: start, send, stop, start again; same conversation and a captured session id  | Yes   |
| 5   | Worktree creation and naming                                                                         |       |
| 6   | Account by launch hook: `before_session` printing `CLAUDE_CONFIG_DIR=…`; trust and restart behaviour | Yes   |
| 7   | Structured view: history, and answering an approval from the CLI; note which login the adapter used  |       |
| 8   | MCP from a Claude session: `whoami`, create a Codex child, `wait_for`, `read_output`                 |       |
| 9   | Phone over the tailnet: list, open, send, approve, push with the phone locked                        |       |
| 10  | Daemon restart, then reboot or tmux-server kill: what comes back                                     |       |
| 11  | `aoe session import --dry-run`                                                                       |       |

## Additions for a fair comparison with G1 and G2

1. Run the same Codex tasks as G1 rows 3 to 7 through AoE (steer, interrupt, approval, stop): what
   can AoE do in terminal view and in structured view?
2. Run the same pi tasks as G2 rows 4 and 8 (send without typing, an approval) through AoE.
3. For each failed or thin step, write one line: fix upstream, fix in a companion, or live with it,
   and a rough size.

## Output

`docs/research/multi-harness/gates/G3.md`: version, the table with results, the settings diffs
(no secrets), and the remediation list. A short paragraph: what a ccs companion would have to add on
top of what was seen.

## Done when

The four gate steps and the comparison additions have results, and the owner has what they need to
answer decision 2 in the report (own a small engine, or a working setup in weeks).
