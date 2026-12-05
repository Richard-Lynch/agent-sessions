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
