# Subagent fixtures

`agent-*.meta.json` are Claude Code 2.1.311's per-subagent meta files
(`<projects>/<encoded cwd>/<uuid>/subagents/`), recorded on 2026-12-13 (issue #65) with the
descriptions, tool-use ids and paths replaced. One of each shape seen on the machine:

- `a1111…`: a background subagent still running (no `finished`), spawned in a worktree;
- `a2222…`: a background subagent still running;
- `a3333…`: a background subagent that ended (`"finished": true`);
- `a4444…`: a foreground subagent that ended;
- `ascout-one-…`: a teammate (`teamName`), which never gains `finished`.

`agents_subagents.json` (one folder up) is a `claude agents --json` listing of the same day, its
names, ids and paths replaced; `coordinator` carries the `idle` status the issue reported for a
session waiting on its background subagents.
