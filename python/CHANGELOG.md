<!-- Seeded by template-core: yours. -->
# Changelog

Releasing is merging a PR that bumps `[project].version` and adds its section here: the release
workflow publishes to PyPI and uses the section as the GitHub release notes.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions: [SemVer](https://semver.org).

## [0.1.0]

### Added

- First release of agent-sessions.
- `ccs new`: `claude --bg --remote-control --name …` in a directory (a path, a name under
  `[new] code_dir`, `owner/repo` or a git URL), workspace trust pre-accepted, a per-session debug
  file `<logdir>/<id>.debug.log`, and an honest outcome: started, RC pending or RC connected (the
  bridge's `state=connected` line plus the phone link from `claude logs`). Raw `claude` flags cc
  sets itself are refused.
- `ccs attach`, `ccs stop`, `ccs list --plain/--json [--all]` with the normalised STATE (idle,
  busy, waiting, shell, stopped, failed, dead, unknown) and an RC column from the debug file, and
  `ccs claude …` passthrough. Shell completion offers live session names and ids.
- `~/.config/cc/config.toml`: `[new]`, `[list]`, `[logs]`, `[supervise]` and `[[keepalive]]`
  entries, each of which must name `key` and `permission`.
- MCP: `list_sessions`, read-only.
- The registry (spec §6): interactive sessions placed by process ancestry only (`VS Code
  (external)`, `iTerm (external)`, `tmux:<server> (legacy)`, `Unknown (external)`), never by
  environment variables; legacy tmux servers read from `$TMUX_TMPDIR`/`/private/tmp/tmux-<uid>`
  with a 2 s timeout each and `cannot read` as a state of its own; transcripts of sessions cc did
  not start (head and tail bytes only, cached on path/mtime/size) listed as `stopped` with
  `--all`; every source's read status in `list --json` and `doctor`.
- `ccs resume [NAME|ID]`: bare `claude --bg --resume <uuid>` keeps the id and the saved options;
  `--fork` starts a copy with new ones; a transcript gets cc's full flags. Several stopped
  sessions sharing a name are listed with their ids; a removed directory is refused.
- `ccs adopt NAME|PID`: warns, confirms (`--yes`), stops exactly that pid (its start time is
  checked before every signal: SIGCONT, SIGTERM, SIGKILL after 10 s) and resumes its uuid with
  Remote Control on. Refused mid-turn unless `--force`. `--all-legacy --manifest FILE` writes the
  manifest first, skips busy sessions, and `--retry` takes them later. tmux is never touched.
- `ccs list` on a terminal is an fzf picker (enter attaches or resumes, ctrl-x stops, preview =
  `claude logs`); `--plain` keeps the table.
- `ccs doctor`: versions, the daemon, each source's status, unknown status values, keepalive
  pins and saved flags, a `cc` shadowing `/usr/bin/cc`, Claude sessions left in legacy panes.
