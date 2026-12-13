# 05: Existing multi-harness session managers and orchestrators

Research date 2026-12-13. Stream 5 of the multi-harness study (see `../BRIEF.md`).

## Summary

1. **Yes, the category exists and is crowded.** At least 45 live tools manage several coding-agent
   harnesses at once. None is a drop-in replacement for ccs, but one comes close.
2. **Agent of Empires (AoE)** is the nearest thing to "ccs, multi-harness": MIT, Rust, CLI + TUI +
   web dashboard, a daemon, tmux sessions plus an ACP "structured view", worktrees, a gated `send`,
   an MCP control server with scoped credentials, per-harness config-dir accounts with rate-limit
   failover, and pi/Codex/opencode/Claude support. Verified in source at `6b35052`.
3. **Recommendation: do not adopt any of them outright; extend ccs, copy AoE's adapter design, and
   trial herdr as the terminal backend instead of writing a raw tmux one.** Reasons are in
   [Answer 2](#answer-2-adopt-build-on-or-copy).
4. What adoption would cost: every alternative reaches the phone through **its own** web page or
   mobile app. None of the ones read here builds on Claude Code's `--bg` daemon or manages Remote
   Control, so the official Claude app stops being the phone surface.
5. **Everyone converges on the same adapter shape**: a static per-harness record (binary, resume
   flag, yolo flag, hook events, ready markers, permission keys) plus a three-state detector
   (idle / working / blocked), fed by hooks first and screen rules second.
6. The serious tools now run **two integration paths side by side**: the native TUI in a terminal
   they own, and a structured path (ACP, Codex app-server, Claude Agent SDK, opencode server, pi
   RPC) for a chat view, approvals and reliable turn boundaries.
7. Screen detection is declarative in the two best implementations (AoE and herdr ship one TOML
   manifest per agent); herdr updates its manifests remotely between releases.
8. The generic "wrap any TUI and parse it into messages" adapter has been abandoned by its main
   author: `coder/agentapi` is archived and marked deprecated.
9. ccs's defensible niche: Claude's native background daemon and Remote Control (with RC health and
   heal), the keepalive supervisor, one list that includes sessions it did not start, and
   usage-aware account allocation at launch.
10. What ccs lacks against the field: other harnesses, remote approvals, `wait_for`, structured
    transcript reads, scoped MCP access for child sessions, and mid-conversation limit failover.

## Evidence key

- **[gh]** GitHub API metadata (stars, licence, language, latest release, last push) fetched
  2026-12-13 with `gh api graphql`. "NOASSERTION" means GitHub could not classify the licence file.
- **[src]** read in a shallow clone under `~/code/open-source/<name>` at the SHA given.
- **[readme]** stated in the repo's README or bundled docs at HEAD on 2026-12-13 (a vendor claim,
  not verified in code).
- **[web]** a web search result; treated as weak.
- **[unverified]** not checked here. First-party harness features (Claude Code, Codex, opencode,
  pi) belong to streams 01-04 and are only pointed at.

Clones read (nothing was run or installed):

| Repo                              | SHA        | Path                                        |
| --------------------------------- | ---------- | ------------------------------------------- |
| agent-of-empires/agent-of-empires | `6b35052`  | `~/code/open-source/agent-of-empires`       |
| asheshgoplani/agent-deck          | `aa270d3`  | `~/code/open-source/agent-deck`             |
| awslabs/cli-agent-orchestrator    | `6673446`  | `~/code/open-source/cli-agent-orchestrator` |
| herdrdev/herdr                    | `fc0f99a`  | `~/code/open-source/herdr`                  |
| getpaseo/paseo                    | `381fb41`  | `~/code/open-source/paseo`                  |
| pingdotgg/t3code                  | `d0ef07d0` | `~/code/open-source/t3code`                 |
| kbwo/ccmanager                    | `b0948dd`  | `~/code/open-source/ccmanager`              |
| smtg-ai/claude-squad              | `070eb93`  | `~/code/open-source/claude-squad`           |

Renames found while verifying the candidate list [gh]: `superset-sh/superset` is now
`ParadevAI/Paradev`; `coder/mux` is now `coder/xum`; `ComposioHQ/agent-orchestrator` is now
`OrchestratorInc/agent-orchestrator`; `steveyegge/gastown` and `beads` moved to `gastownhall/`;
`ruvnet/claude-flow` is `ruvnet/ruflo`; `zen-mcp-server` is `pal-mcp-server`; Crystal is Nimbalyst;
`sst/opencode` is `anomalyco/opencode`; `badlogic/pi-mono` is `earendil-works/pi`.

## The survey

Columns: **Integration** is how it drives each harness. **Agents drive it** is the surface an
agent can use to control the tool (MCP or otherwise) and any inter-agent messaging.

### A. Terminal-native session managers (CLI/TUI first, own the agent's terminal)

| #   | Tool                                         | Repo, licence, language, latest release, stars [gh]                                                                          | Harnesses                                                                                                                                                | Integration                                                                                                                                                                                                                          | Session model                                                                         | Remote / phone                                                                                                                 | Agents drive it                                                                                                                                                                                                                   | Accounts / quota                                                                                                                                                                                                                             | What is actually going on                                                                    |
| --- | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 1   | **Agent of Empires**                         | `agent-of-empires/agent-of-empires`, MIT, Rust, v1.28.0 2026-12-11, 5.5k                                                     | Claude, opencode, Codex, pi, Vibe, Gemini (deprecated), Antigravity, Cursor, Copilot, Droid, Hermes, Kiro, Kimi, Qwen, omp [src `src/agents.rs:616-990`] | tmux pane + per-agent hooks + TOML screen manifests; second path over ACP with bundled `claude-agent-acp`, `codex-acp`, `pi-acp` [src `src/acp/adapters.rs:20`]                                                                      | Daemon (`aoe serve`), tmux session per agent, optional worktree and Docker sandbox    | Own web dashboard/PWA over Tailscale Funnel or Cloudflare tunnel, QR pairing, push [src docs `guides/web-dashboard.md:20,104`] | MCP over HTTP at `/mcp`: `create_session`, `send`, `send_to_parent`, `read_output`, `wait_for`, `list_approvals`, `approve`, `whoami`; child sessions get a scoped credential (`tree`/`profile`/`full`) [src `docs/api.md:59-69`] | Per-tool `agent_config_dir` exported as `CLAUDE_CONFIG_DIR`/`CODEX_HOME`/`OPENCODE_CONFIG_DIR`/`PI_CODING_AGENT_DIR`; park on limit, auto-resume, optional failover pool (host Claude only) [src `docs/guides/configuration.md:149-151,249`] | The closest match to ccs's whole feature list across harnesses. Large and fast-moving        |
| 2   | **agent-deck**                               | `asheshgoplani/agent-deck`, MIT, Go, v1.16.45 2026-12-12, 1.4k                                                               | Claude, Codex, Gemini, opencode, pi, Hermes, Antigravity, Kimi, Devin [src `internal/harness/table.go:34-73`]                                            | tmux + Go prompt detectors per tool + harness hooks writing `hooks/<id>.json`; for Claude it prefers Claude Code's per-session messaging socket and falls back to tmux keys [src `internal/send/claudesocket.go:24-50,208-237`]      | tmux session per agent, `state.db`, worktrees, Docker sandbox                         | `agent-deck web` (token URL, phone layout), SSH remotes; "conductor" agent reports over Telegram/Slack/Discord [readme]        | Conductor and watchers; an `agentdeck` MCP server exists (seen in `docs/assistants/skills/openclaw/SKILL.md:9`, tool list not read)                                                                                               | Named accounts per profile, `--account`, quota read from Claude's statusline `rate_limits` block [src `internal/quota/claude.go:29-36`, `docs/guide/sessions.md:40-93`]                                                                      | AoE's ancestor (AoE credits it). Same idea, Go, self-described research preview              |
| 3   | **herdr**                                    | `herdrdev/herdr`, Apache-2.0, Rust, latest release unverified, 55k                                                           | 24 agents incl. Claude, Codex, opencode, pi, Cursor, Copilot, Amp, Kiro [src `src/detect/mod.rs:50-76`]                                                  | It **is** the terminal (a tmux replacement with its own PTY server). State from per-agent TOML manifests, or the agent self-reports with `herdr pane report-agent` [src `src/detect/manifests/*.toml`, docs `add-herdr-support.mdx`] | Background server keeps panes alive; restores layout and resumes agents after restart | SSH to saved machines; no web UI or MCP found by grep of the docs                                                              | CLI + socket API + agent skill: `herdr agent start/prompt --wait/wait --until blocked/read/send-keys` [src docs `agent-automation.mdx:49-117`]                                                                                    | none found                                                                                                                                                                                                                                   | Agent-aware multiplexer, not a manager. A ready-made terminal substrate with state detection |
| 4   | **Claude Squad**                             | `smtg-ai/claude-squad`, AGPL-3.0, Go, v1.0.20 2026-08-20, 9.0k                                                               | Claude, Codex, opencode, Amp, Aider, Gemini                                                                                                              | tmux + two or three literal strings per agent to spot a prompt [src `session/tmux/tmux.go:246-259`]                                                                                                                                  | tmux session + worktree per task                                                      | none                                                                                                                           | none                                                                                                                                                                                                                              | none                                                                                                                                                                                                                                         | The original. Simple, slowing down, AGPL                                                     |
| 5   | **ccmanager**                                | `kbwo/ccmanager`, MIT, TypeScript, v4.4.11 2026-10-27, 1.3k                                                                  | Claude, Gemini, Codex, Cursor, Copilot, Cline, opencode, Kimi, Grok                                                                                      | Own PTY (no tmux) + one `StateDetector` class per agent over a headless terminal buffer [src `src/services/stateDetector/types.ts:3`]                                                                                                | Child PTYs of the TUI; worktrees                                                      | none                                                                                                                           | none                                                                                                                                                                                                                              | none                                                                                                                                                                                                                                         | Tidy per-agent detector classes; a TUI only                                                  |
| 6   | **workmux**                                  | `raine/workmux`, MIT, Rust, v0.1.286 2026-12-01, 3.1k                                                                        | any CLI agent                                                                                                                                            | tmux/zellij/kitty windows + status via agent hooks [readme]                                                                                                                                                                          | worktree + window per task, merge and cleanup                                         | none                                                                                                                           | `/worktree` skill to delegate                                                                                                                                                                                                     | none                                                                                                                                                                                                                                         | Worktree and window lifecycle done well; not a session manager                               |
| 7   | **NTM**                                      | `Dicklesworthstone/ntm`, licence NOASSERTION, Go, v1.41.0 2026-12-06, 0.5k                                                   | Claude, Codex, Antigravity, Grok, omp                                                                                                                    | tmux panes; quota and rate-limit screen classification [readme]                                                                                                                                                                      | named tmux sessions, worktrees                                                        | local REST/WebSocket API                                                                                                       | "robot" JSON surfaces, Agent Mail, file reservations                                                                                                                                                                              | `ntm quota`, `ntm rotate all-limited` [readme]                                                                                                                                                                                               | Power-user control plane with a mailbox; unclear licence                                     |
| 8   | **cmux**                                     | `manaflow-ai/cmux`, GPL per README, Swift, v0.65.2.2 2026-10-27, 29k                                                         | Claude, Codex, opencode and others via hooks                                                                                                             | macOS terminal app (Ghostty); `cmux hooks setup` installs agent hooks for notifications and resume [readme]                                                                                                                          | terminal tabs                                                                         | none                                                                                                                           | CLI + socket API                                                                                                                                                                                                                  | none                                                                                                                                                                                                                                         | A terminal emulator with agent notifications; macOS GUI                                      |
| 9   | **uzi**                                      | `devflowinc/uzi`, MIT, Go, v0.0.2 2025-06-03, 0.6k                                                                           | any                                                                                                                                                      | tmux + worktrees                                                                                                                                                                                                                     |                                                                                       |                                                                                                                                |                                                                                                                                                                                                                                   |                                                                                                                                                                                                                                              | Dead since June 2025                                                                         |
| 10  | **tmux-agent-status**, **Tmux-Orchestrator** | `samleeney/tmux-agent-status` (no licence, last push 2026-09); `Jedward23/Tmux-Orchestrator` (no licence, last push 2025-07) | Claude, Codex                                                                                                                                            | tmux status scripts                                                                                                                                                                                                                  |                                                                                       |                                                                                                                                |                                                                                                                                                                                                                                   |                                                                                                                                                                                                                                              | Small or dead; nothing to take                                                               |

### B. Daemon plus apps (GUI, web and mobile first, structured integration)

| #   | Tool                                                                                                                                    | Repo, licence, language, latest release, stars [gh]                                           | Harnesses                                                                               | Integration                                                                                                                                                                                                | Session model                                            | Remote / phone                                                         | Agents drive it                                                                                                                 | Accounts / quota                                                              | What is actually going on                                                                                               |
| --- | --------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| 11  | **Paseo**                                                                                                                               | `getpaseo/paseo`, Apache-2.0 (with a third-party notice), TypeScript, v0.21.2 2026-12-13, 28k | Claude, Codex, Copilot, opencode, pi, Antigravity, Cursor, Kimi, Kiro, generic ACP      | No terminal scraping. Claude Agent SDK `0.3.326` [src `packages/server/package.json:120`], Codex app-server, opencode server, pi RPC, ACP for the rest [src `packages/server/src/server/agent/providers/`] | Local daemon; worktree per agent                         | Native iOS/Android + web through an end-to-end encrypted relay         | Daemon MCP server (`agent-mcp`): agents launch and message agents across providers [src `agent/mcp-server.ts:47`]               | usage read per provider (`rate-limit-usage.ts`); account switching unverified | The cleanest structured adapter interface. GUI-first; replaces the native TUI                                           |
| 12  | **T3 Code**                                                                                                                             | `pingdotgg/t3code`, MIT (code only, not the brand), TypeScript, v0.1.16 2026-12-12, 99k       | Claude, Codex, opencode, Grok, Antigravity, Kiro, pi, generic ACP                       | Claude Agent SDK and Codex app-server [src `apps/server/package.json:37,109`], ACP                                                                                                                         | Server + desktop/web/mobile clients; worktree per thread | iOS/Android apps; LAN, Tailscale or "T3 Connect"                       | OAuth MCP endpoint: `t3_thread_launch`, `t3_thread_wait`, `t3_thread_read`, `delegate_task` [src `docs/user/outside-agents.md`] | unverified                                                                    | Very popular GUI; drives your logged-in agents through their SDKs                                                       |
| 13  | **Happy**                                                                                                                               | `slopus/happy`, MIT, Swift/TypeScript, cli-1.2.5 2026-09-22, 25k                              | Claude, Codex, Grok, Antigravity, opencode, ACP agents                                  | CLI wrapper + relay server [readme]                                                                                                                                                                        | wrapper process per session                              | Native mobile apps, E2E encrypted relay                                | subagent delegation across models [readme]                                                                                      | reuses subscriptions                                                          | A phone client for agents; the thing Remote Control competes with                                                       |
| 14  | **HAPI**                                                                                                                                | `tiann/hapi`, AGPL-3.0, TypeScript, v0.37.3 2026-12-07, 5.6k                                  | Claude, Codex, Cursor, Grok, opencode, Kimi, Copilot, Antigravity, pi                   | "Wraps the official CLI"; local to remote handoff; shared Codex sessions (Codex 0.154+) [readme]                                                                                                           | hub + wrapped sessions                                   | iOS/Android (paid), PWA, Telegram mini app; WireGuard relay, Tailscale | unverified                                                                                                                      | unverified                                                                    | Local-first Happy alternative; AGPL                                                                                     |
| 15  | **Orca**                                                                                                                                | `stablyai/orca`, MIT, TypeScript, v1.4.309 2026-12-13, 179k                                   | Claude, Codex, Grok, Antigravity and others                                             | "Chat or Terminal" per agent, conversation moves between the two [readme]                                                                                                                                  | desktop app + remote server; worktrees; cloud VMs        | iOS/Android apps; Slack/Linear/GitHub bots                             | CLI for agents to create worktrees and start workers                                                                            | usage tracking and account switching [readme]                                 | The biggest by stars; a desktop IDE with bots, not a CLI tool                                                           |
| 16  | **Paradev** (was Superset)                                                                                                              | `ParadevAI/Paradev`, MIT, TypeScript, desktop-v2.0.16 2026-12-08, 17k                         | Claude, Codex, opencode, Cursor, Gemini, Amp; chat view for Claude, Codex, opencode, pi | terminal per workspace + chat mode [readme]                                                                                                                                                                | worktree per task; cloud workspaces                      | iOS/Android (Pro plan), remote access (Pro)                            | CLI, SDK and MCP server [readme]                                                                                                | own subscriptions                                                             | Open-core desktop app; remote features are paid                                                                         |
| 17  | **Orchestrator.inc** (was Composio agent-orchestrator)                                                                                  | `OrchestratorInc/agent-orchestrator`, Apache-2.0, TypeScript, v0.16.0 2026-12-12, 16k         | several CLIs                                                                            | daemon + `ao` CLI [readme]                                                                                                                                                                                 | worktree per worker, PR/CI follow-through                | iOS/Android apps, cloud                                                | orchestrator agent spawns workers                                                                                               | unverified                                                                    | Task-to-merged-PR fleet manager; desktop-first, telemetry includes GitHub username                                      |
| 18  | **Vibe Kanban**                                                                                                                         | `BloopAI/vibe-kanban`, Apache-2.0, Rust, v0.1.48 2026-12-05, 29k                              | 10+ incl. Claude, Codex, Gemini, Copilot, Amp, Cursor, opencode, Droid, Qwen            | per-agent executors (not read)                                                                                                                                                                             | workspace = branch + terminal + dev server               | web UI; relay tunnel mode                                              | MCP server [readme]                                                                                                             | none found                                                                    | Kanban planning and diff review around agents                                                                           |
| 19  | **Nimbalyst** (was Crystal)                                                                                                             | `nimbalyst/nimbalyst`, MIT, TypeScript, v0.85.2 2026-12-07, 2.2k                              | Codex, Claude; opencode and Copilot alpha                                               | desktop app                                                                                                                                                                                                | worktree per session, kanban                             | iOS companion                                                          | MCP client                                                                                                                      | none found                                                                    | Visual workspace; GUI only                                                                                              |
| 20  | **emdash** ("Classic")                                                                                                                  | `generalaction/emdash`, Apache-2.0, TypeScript, v1.2.19 2026-12-10, 6.4k                      | Claude, Codex, opencode and more                                                        | terminal per agent + lifecycle hooks written to the agent's user config [readme]                                                                                                                           | worktree per agent; SSH remotes                          | none                                                                   | none found                                                                                                                      | none                                                                          | Desktop app; the "Classic" name suggests a successor exists                                                             |
| 21  | **Maestro**                                                                                                                             | `RunMaestro/Maestro`, AGPL-3.0, TypeScript, v1.0.5 2026-12-12, 3.7k                           | Claude, Codex, opencode, Droid, Copilot, Qwen, omp                                      | headless one-shot per turn, not the interactive TUI [readme]                                                                                                                                               | desktop app; worktrees; playbooks                        | built-in web server with QR, Cloudflare tunnel                         | `maestro-cli`; MCP server is for its docs only                                                                                  | resends a prompt on quota or 529                                              | Batch runner with a GUI; AGPL                                                                                           |
| 22  | **xum** (was coder/mux)                                                                                                                 | `coder/xum`, AGPL-3.0, TypeScript, v0.32.5 2026-11-22, 2.1k                                   | none: it is its own agent, multi-model                                                  | own agent loop                                                                                                                                                                                             | local, worktree or SSH runtimes                          |                                                                        |                                                                                                                                 |                                                                               | Not a harness manager                                                                                                   |
| 23  | **Sculptor**                                                                                                                            | `imbue-ai/sculptor`, MIT, Python, v0.50.0 2026-11-16, 0.3k                                    | unverified                                                                              | desktop app                                                                                                                                                                                                | workspaces (worktrees)                                   |                                                                        |                                                                                                                                 |                                                                               | Research preview                                                                                                        |
| 24  | **CloudCLI** (claudecodeui)                                                                                                             | `siteboon/claudecodeui`, AGPL-3.0, TypeScript, v1.37.13 2026-12-10, 15k                       | Claude, opencode, Cursor, Codex                                                         | reads and writes `~/.claude`; chat + shell                                                                                                                                                                 | discovers every session on disk                          | responsive web; paid cloud                                             | CoAgent plugin leads workers                                                                                                    | own subscriptions                                                             | Web UI over Claude's files; positions itself against Remote Control ("only exposes the single active session") [readme] |
| 25  | **Conductor**                                                                                                                           | conductor.build, closed, macOS app                                                            | Claude, Codex, Cursor, opencode [web]                                                   | unverified                                                                                                                                                                                                 | workspace + branch per task                              | unverified                                                             | unverified                                                                                                                      | unverified                                                                    | Closed GUI. One competitor blog claims a November 2026 acquisition and cloud shutdown [web, unconfirmed]                |
| 26  | **VibeTunnel**, **agentboard**, **opcode**, **1code**, **AionUi**, **jean**, **parallel-code**, **cline/kanban**, **sidecar**, **amux** | see [gh] list below                                                                           | various                                                                                 | browser terminal or desktop GUI                                                                                                                                                                            |                                                          |                                                                        |                                                                                                                                 |                                                                               | GUI or web wrappers; VibeTunnel has no push since 2026-08, 1code is archived, opcode's last release is 2025-08          |

### C. Orchestrators (roles, mailboxes, swarms)

| #   | Tool                                                                                                     | Repo, licence, language, latest release, stars [gh]                                                                                                                                                           | Harnesses                                                                                                                                  | Integration                                                                                                                                                   | Session model                                                   | Remote / phone                 | Agents drive it                                                                                                                                                      | Accounts / quota         | What is actually going on                                                                                         |
| --- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- | ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------ | ----------------------------------------------------------------------------------------------------------------- |
| 27  | **CAO** (cli-agent-orchestrator)                                                                         | `awslabs/cli-agent-orchestrator`, Apache-2.0, **Python**, v2.6.0 2026-12-07, 2.0k                                                                                                                             | Claude, Codex, opencode, Kiro, Cursor, Copilot, Grok, Kimi, Qwen, Antigravity, Hermes, omp, MiniMax. **No pi provider** [src `providers/`] | tmux **or herdr** backend [src `backends/tmux_backend.py`, `herdr_backend.py`]; one `BaseProvider` subclass per CLI doing regex over the raw pipe-pane stream | Local HTTP server + terminals; inbox service delivers when idle | web attach to a terminal       | MCP server: `handoff` (sync), `assign` (async), `send_message`, `answer_user_prompt`, `list_siblings`, `get_handoff_result` [src `mcp_server/server.py:295,636,947`] | none found               | The crew feature, already written in Python against tmux. Providers are 500 to 3,700 lines each                   |
| 28  | **Gas Town** + **Beads**                                                                                 | `gastownhall/gastown`, MIT, Go, v1.2.1 2026-06-06 (pushed 2026-11), 19k; `gastownhall/beads`, MIT, Go, v1.4.0 2026-12-10, 30k                                                                                 | Claude, Copilot, Codex, Gemini                                                                                                             | tmux-backed roles (Mayor, Witness, Refinery, polecats), Dolt database, git-backed "hooks" for state                                                           | daemon (`gt up`), worktrees                                     | none                           | mailboxes, identities, handoffs; dispatch scheduler caps concurrency                                                                                                 | rate-limit governor only | A whole opinionated factory. Beads (issue memory) is separable and popular                                        |
| 29  | **ruflo** (was claude-flow)                                                                              | `ruvnet/ruflo`, MIT, TypeScript, v3.87.0 2026-12-11, 84k                                                                                                                                                      | Claude, Codex, Antigravity                                                                                                                 | plugin + hooks + MCP server installed into the harness                                                                                                        | swarms inside one harness                                       | "phone connector" add-on       | MCP server                                                                                                                                                           | none                     | A meta-harness inside Claude Code, not a session manager                                                          |
| 30  | **OpenClaw** + **acpx**                                                                                  | `openclaw/openclaw`, MIT, TypeScript, v2026.12.10, 396k; `openclaw/acpx`, MIT, TypeScript, v0.25.0 2026-12-12, 3.5k                                                                                           | any ACP agent                                                                                                                              | acpx is a headless ACP client CLI with NDJSON output and persistent sessions [readme]                                                                         | gateway daemon; chat channels                                   | Telegram, Slack, WhatsApp etc. | agents call `acpx <agent> ...`                                                                                                                                       | none                     | A personal-assistant gateway. acpx is the useful part: ACP from a shell                                           |
| 31  | **Mission Control**, **Paperclip**, **OpenAI Symphony**, **ralph-orchestrator**, **ccswarm**, **Omnara** | `builderz-labs/mission-control` MIT 6.6k; `paperclipai/paperclip` 121k; `openai/symphony` Apache-2.0 28k; `mikeyobrien/ralph-orchestrator` MIT 3.2k; `nwiizo/ccswarm` MIT; `omnara-ai/omnara` Apache-2.0 3.5k | Claude, Codex, OpenClaw and others                                                                                                         | task boards and run loops over headless runs                                                                                                                  | task = isolated run                                             | web dashboards                 | REST, MCP                                                                                                                                                            | spend tracking           | Work-management layers (tasks, budgets, org charts). Omnara pivoted from phone client to a managed-agent platform |

### D. Agents-as-MCP bridges, protocols and account tools

| #   | Tool                      | Repo, licence, language, latest release, stars [gh]                                                                                                        | What is actually going on                                                                                                                                                                                                                      |
| --- | ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 32  | **PAL MCP** (was zen-mcp) | `BeehiveInnovations/pal-mcp-server`, NOASSERTION, Python, v9.8.2 2025-12-15 (pushed 2026-11), 12k                                                          | MCP server that lets one CLI call other models and, through its "CLI-to-CLI bridge", other CLIs as one-shot subagents. No sessions                                                                                                             |
| 33  | **Agent-MCP**             | `rinadelph/Agent-MCP`, NOASSERTION, TypeScript, last push 2026-03, 1.3k                                                                                    | Stale                                                                                                                                                                                                                                          |
| 34  | **mcp_agent_mail**        | `Dicklesworthstone/mcp_agent_mail`, Python, 2.3k                                                                                                           | Mailbox over MCP for agents; marked deprecated in favour of a Rust rewrite                                                                                                                                                                     |
| 35  | **coder/agentapi**        | MIT, Go, v0.12.2, 1.5k, **archived**                                                                                                                       | HTTP API over a scraped TUI. README: "deprecated and no longer maintained" in favour of official SDKs                                                                                                                                          |
| 36  | **Agent Client Protocol** | `agentclientprotocol/agent-client-protocol`, Apache-2.0, schema v1.38.0 2026-12-11, 4.9k; `agentclientprotocol/claude-agent-acp` v0.117.1 2026-12-11, 2.9k | The structured protocol everyone's second path uses. `zed-industries/codex-acp` is archived (2026-07); which Codex ACP adapter AoE pins was not checked                                                                                        |
| 37  | **Toad**                  | `batrachianai/toad`, AGPL-3.0, Python, v0.6.20 2026-05-26, 3.5k                                                                                            | ACP TUI front end; no release since May                                                                                                                                                                                                        |
| 38  | **cc-switch**, **magpie** | `farion1231/cc-switch`, MIT, Rust, v4.0.53, 161k; `yetone/magpie`, 48k                                                                                     | Account and provider switchers. magpie pools subscriptions across agents with quota-aware routing (`smart`, `pace`) [readme]; this re-routes one vendor's subscription to another vendor's agent, a terms-of-service question for stream 01/02 |
| 39  | **atuin**                 | `atuinsh/atuin`, 33k                                                                                                                                       | Now indexes and syncs agent sessions ("searchable, resumable") [gh description]; not read further                                                                                                                                              |

### E. First-party surfaces (owned by streams 01-04; listed for completeness)

| #   | Surface                                                             | Status here                                                                                                                                       |
| --- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| 40  | Claude Code agents view, `claude --bg`, Remote Control, agent teams | Claude only. What ccs is built on. See streams 01/02 [unverified here]                                                                            |
| 41  | Codex app, Codex cloud, `codex app-server`, Codex as MCP server     | Codex only. app-server is what Paseo and T3 Code integrate [src]. See the Codex stream                                                            |
| 42  | opencode server / web / desktop                                     | opencode only, but multi-provider. Paseo runs a shared opencode server [src `providers/opencode-server-manager.test.ts`]. See the opencode stream |
| 43  | Zed agent panel (ACP threads), JetBrains                            | Editor-bound ACP clients. Zed 96k stars, v1.32.0 [gh]. No CLI or phone surface [unverified]                                                       |
| 44  | Warp                                                                | `warpdotdev/warp` is now public, AGPL-3.0, Rust, 66k [gh]. Agent management is in a terminal app [unverified]                                     |
| 45  | Amp threads, Kiro, Jules, Terragon                                  | Vendor clouds or single-vendor tools [unverified]. `terragon-labs/terragon` does not resolve on GitHub; status unknown                            |

## Detail: the adapter layers that were read

### Agent of Empires (`6b35052`)

One static record per agent. `src/agents.rs:408`:

```rust
pub struct AgentDef<'a> {
    pub name: &'a str,
    pub display_name: &'a str,
    pub binary: &'a str,
    pub launch_subcommand: Option<&'a str>,
    pub aliases: &'a [&'a str],
    pub detection: DetectionMethod<'a>,          // Which(bin) | RunWithArg(bin, arg)
    pub yolo: Option<YoloMode<'a>>,              // CliFlag | EnvVar | AlwaysYolo | EitherGeneration
    pub spans_agent_generations: bool,
    pub instruction_flag: Option<&'a str>,
    pub oneshot_flag: Option<&'a str>,
    pub model_flag: Option<&'a str>,
    pub set_default_command: bool,
    pub detect_status: fn(&str) -> Status,
    pub container_env: &'a [(&'a str, &'a str)],
    pub hook_config: Option<AgentHookConfig<'a>>,
    pub trust: Option<&'a AgentTrustDeclaration>,
    pub sidecar_hooks: Option<SidecarHooks>,
    pub session_support: Option<SessionSupport<'a>>,
    pub fork_strategy: ForkStrategy,
    pub fork_host_only: bool,
    pub host_only: bool,
    pub send_keys_enter_delay_ms: u64,
    pub ready_markers: &'a [&'a str],
    pub install_hint: &'a str,
    pub permission_response: Option<PermissionResponse<'a>>,
    pub lifecycle: AgentLifecycle,
}
```

- **Resume** is data, not code (`src/agents.rs:101`):
  `enum ResumeStrategy { Flag(&str), FlagPair { existing, new_session }, Subcommand(&str) }`.
  Codex is `Subcommand("resume")`, opencode `Flag("--session")`, Gemini `Flag("--resume")`.
- **Session id capture** is a per-agent backend enum (`src/agents.rs:111`): Claude, OpenCode, Codex,
  Gemini, HookSidecar, Pi and so on. For Codex the id comes from the `SessionStart` hook payload,
  which "fires at the first turn rather than at launch" (`src/agents.rs:512-526`).
- **State from hooks** is a table mapping each harness's hook event names onto four states
  (`HookStatus { Running, Waiting, Idle, Error }`, `src/agents.rs:10`). Codex
  (`src/agents.rs:512`): `SessionStart`→Idle, `UserPromptSubmit`→Running, `PreToolUse`→Running,
  `PermissionRequest`→Waiting, `PostToolUse`→Running, `Stop`→Idle. Kiro has no waiting event at all
  (`KIRO_SIDECAR_EVENTS`), so hooks alone cannot see its permission prompts.
- **State from the screen** is one TOML manifest per agent under `src/tmux/detect/manifests/`
  (claude, codex, opencode, pi, cursor, copilot, gemini, qwen, droid, omp). Rules carry `state`,
  `priority`, a `region` (for example `after(divider)`), `contains`, `line_regex` and `not` clauses.
  User-configured rules outrank the manifest (`src/tmux/status_detection.rs:11`). Captured ANSI
  fixtures back the input-line parser (`tests/fixtures/input-line/claude-*.ans`).
- **Send** types into the pane after checks: refused with `waiting` when the rules see a dialog,
  with `input_line_busy` when the composer holds a person's draft, with `agent_blocked` for plugin
  markers. The docs are frank that "this check is only as good as the rules: a dialog they don't
  recognise ... is typed into" (`docs/api.md:62`). Codex needs a 150 ms pause before Enter because
  its "120ms paste-burst window swallows an earlier Enter" (`src/agents.rs`, codex entry).
- **Permission answers** are key sequences per agent (`PermissionResponse { allow, allow_always,
deny }`, `src/agents.rs:456`): Codex `y`/`a`/`d`; opencode Enter, Right-Enter-Enter, Right-Right-Enter.
- **Version drift** is modelled: `AgentGeneration { Legacy, Current, Unknown }` (`src/agents.rs:53`)
  picks between two flag sets after probing the binary's help, and "a launch that depends on the
  answer refuses rather than guess".
- **Structured path**: sessions have `view = terminal | structured`. Structured runs the agent
  through an ACP adapter; `aoe send` then reports `Sent`, `Steered into` or `Queued`
  (`src/cli/send.rs:26-55`) and approvals become data (`list_approvals`, `approve`).
- **Remote Control**: the only trace is a test passing `--remote-control` as an extra Claude
  argument (`src/cli/session.rs:3510`). AoE does not manage or monitor it. No use of `claude --bg`,
  `claude agents` or `claude attach` was found by grep.

### herdr (`fc0f99a`)

- Three states plus unknown (`src/detect/mod.rs:11`): `Idle`, `Working`, `Blocked`, `Unknown`.
- 24 agents recognised (`src/detect/mod.rs:50`), 22 bundled manifests (`src/detect/manifests/`),
  updated from herdr.dev without a release (`agents.mdx`, "Detection manifests").
- Agents can instead report their own state. Every pane gets `HERDR_ENV`, `HERDR_PANE_ID`,
  `HERDR_BIN_PATH`, `HERDR_SOCKET_PATH`, and the agent runs
  `"$HERDR_BIN_PATH" pane report-agent "$HERDR_PANE_ID" --source X --agent X --state working --seq N`
  plus a resume command after `--` (`add-herdr-support.mdx`). opencode, pi, Kimi and Kilo "also
  report state" through installed integrations.
- Stated failure mode: "If no manifest rule matches for a known agent, Herdr falls back to `idle`
  ... automation that trusts a mistaken idle state can type into an approval dialog" (`agents.mdx`).
- Automation verbs an agent or script can call: `herdr agent start NAME --kind codex`,
  `agent prompt NAME "..." --wait --timeout`, `agent wait NAME --until blocked`, `agent read NAME
--source recent-unwrapped --lines N`, `agent send-keys NAME esc` (`agent-automation.mdx`).
- CAO already treats it as interchangeable with tmux (`backends/herdr_backend.py`).

### CAO (`6673446`, Python)

`src/cli_agent_orchestrator/providers/base.py:88`, the abstract methods of `BaseProvider`:

```python
async def initialize(self) -> bool                                # :199 start the CLI
def get_status(self, buffer: str) -> TerminalStatus               # :208 raw pipe-pane stream
def extract_last_message_from_script(self, script_output: str) -> str   # :464
def exit_cli(self) -> str                                         # :476
def cleanup(self) -> bool | None                                  # :485
```

with per-provider knobs as properties: `paste_enter_count`, `paste_submit_delay`,
`accepts_input_while_processing` (true for Claude: its TUI buffers input), and
`blocks_orchestrated_input_while_waiting_user_answer` (added after "an inbox message was pasted
into an open Claude Code AskUserQuestion dialog, which swallowed the text and answered itself",
`base.py:405-420`). Status enum (`models/terminal.py:14`): `unknown`, `idle`, `processing`,
`completed`, `waiting_user_answer`, `error`. The terminal is abstracted separately
(`backends/base.py:83`, `TerminalBackend`: `create_session`, `send_keys`, `send_special_key`,
`get_history`, `pipe_pane`, `attach_session` ...). The input contract warns that the buffer is the
raw byte stream, not a rendered snapshot, and that detectors tuned on snapshots misfire
(`base.py:212-222`). Provider files are long: `codex.py` 3,485 lines, `claude_code.py` 2,111.

### agent-deck (`aa270d3`)

- Static harness table (`internal/harness/table.go:12`): name, binary, version args, **auth status
  command** (`claude auth status`, `codex login status`), install and login commands.
- Screen detection is hand-written Go per tool (`internal/tmux/detector.go:16-27`,
  `hasClaudePrompt`, `hasCodexPromptMarker`, `hasOpencodeBusyIndicator`, `pi_patterns.go`).
- Hooks: the harness runs `agent-deck hook-handler`, which writes `hooks/<instance-id>.json`,
  watched with fsnotify (`docs/architecture.md:30-49`).
- **Claude sends go over Claude Code's own per-session messaging socket when one is available**,
  after vetting peer protocol, pid liveness, process start time, socket ownership and a key file,
  and fall back to tmux only for pre-write failures (`internal/send/claudesocket.go:24-50,214-237`).
  This is an undocumented Claude Code internal; worth stream 01/02 confirming, because it is a
  better `ccs send` transport than typing.
- The send guard never clears a person's draft; it waits, then refuses
  (`internal/send/guard.go:80-110`). ccs already behaves this way.
- Quota comes from the `rate_limits` block (`five_hour`, `seven_day`, `spend_limit`) that Claude
  pipes to a statusline command (`internal/quota/claude.go:29-36`).

### Paseo (`381fb41`) and T3 Code (`d0ef07d0`): the structured shape

`packages/server/src/server/agent/agent-sdk-types.ts:856` and `:1030` (abridged):

```ts
export interface AgentClient {
  readonly provider: AgentProvider;
  readonly capabilities: AgentCapabilityFlags;
  createSession(config, launchContext?, options?): Promise<AgentSession>;
  resumeSession(
    handle: AgentPersistenceHandle,
    overrides?,
    launchContext?,
    options?,
  ): Promise<AgentSession>;
}
export interface AgentSession {
  readonly id: string | null;
  startTurn(prompt, options?): Promise<{ turnId: string }>;
  steerActiveTurn?(prompt, options): Promise<SteerResult>;
  subscribe(callback: (event: AgentStreamEvent) => void): () => void;
  streamHistory(): AsyncGenerator<AgentStreamEvent>;
  getPendingPermissions(): AgentPermissionRequest[];
  respondToPermission(
    requestId,
    response,
  ): Promise<AgentPermissionResult | void>;
  describePersistence(): AgentPersistenceHandle | null;
  interrupt(): Promise<void>;
  forceInterrupt?(): Promise<void>;
}
```

Events (`:456`): `thread_started`, `turn_started`, `turn_completed`, `usage_updated`,
`mode_changed`, `model_changed` and more. State is never guessed: a turn is running between
`turn_started` and `turn_completed`, and blocked when `getPendingPermissions()` is non-empty.
Per-harness transport: Claude through `@anthropic-ai/claude-agent-sdk`, Codex through
`codex app-server` (`providers/codex/app-server-transport.ts`), opencode through its server, pi
through RPC (`providers/pi/rpc-types.ts`), everything else through `generic-acp-agent.ts`. T3 Code
makes the same choices (`apps/server/package.json:37,109`).

### ccmanager and Claude Squad: the simple end

- ccmanager (`src/services/stateDetector/types.ts:3`):
  `detectState(terminal, currentState): SessionState`, one class per agent. Codex is "waiting" on
  `allow command?`, `[y/n]`, `enter to submit`; "busy" on `/esc.*interrupt/i`; otherwise idle.
- Claude Squad (`session/tmux/tmux.go:246-259`): a prompt exists if the pane contains
  `No, and tell Claude what to do differently` (Claude), `(Y)es/(N)o/(D)on't ask again` (Aider) or
  `Yes, allow once` (Gemini). That is the whole detector.

## Answer 1: coverage matrix

ccs features (rows) against the eight most relevant alternatives. **yes / partial / no**; `?` means
not verified. AoE, agent-deck, herdr, CAO, Paseo and T3 Code were read in source; Orca and HAPI
only in their READMEs.

| #   | ccs feature                                            | AoE                                                             | agent-deck                            | herdr                           | CAO                          | Paseo                      | T3 Code                   | Orca                  | HAPI          |
| --- | ------------------------------------------------------ | --------------------------------------------------------------- | ------------------------------------- | ------------------------------- | ---------------------------- | -------------------------- | ------------------------- | --------------------- | ------------- |
| 1   | Background sessions that outlive the terminal          | yes (tmux + daemon)                                             | yes (tmux)                            | yes (own server)                | yes (tmux/herdr)             | yes (daemon)               | yes (server)              | yes                   | yes           |
| 2   | Phone through Claude's own Remote Control / Claude app | no (flag pass-through only)                                     | ?                                     | no                              | no                           | no                         | no                        | ?                     | no (own apps) |
| 3   | Phone through its own web page or app                  | yes                                                             | yes                                   | partial (SSH)                   | partial (web attach)         | yes                        | yes                       | yes                   | yes           |
| 4   | One list including sessions it did not start           | partial (imports Claude transcripts)                            | ?                                     | partial (any pane inside herdr) | no                           | partial (session import)   | ?                         | ?                     | ?             |
| 5   | Picker / TUI                                           | yes                                                             | yes                                   | yes                             | no                           | no (GUI)                   | no (GUI)                  | no (GUI)              | no (apps)     |
| 6   | Peek without attaching                                 | yes                                                             | yes                                   | yes                             | yes                          | yes                        | yes                       | ?                     | ?             |
| 7   | Gated, confirmed send                                  | yes                                                             | yes                                   | partial                         | yes                          | yes (structured)           | yes (structured)          | ?                     | ?             |
| 8   | Stop / resume / fork                                   | yes                                                             | yes                                   | partial (resume)                | partial                      | yes                        | yes                       | ?                     | ?             |
| 9   | Keepalive supervision of always-on sessions            | partial (revive on send, resume after limit)                    | partial (conductor, self-heal)        | no                              | ?                            | partial (restart recovery) | ?                         | ?                     | ?             |
| 10  | Several accounts side by side                          | yes                                                             | yes                                   | no                              | no                           | ?                          | ?                         | yes                   | ?             |
| 11  | Usage-aware allocation                                 | partial (reactive failover, host Claude only)                   | partial (quota shown, default switch) | no                              | no                           | partial (usage shown)      | ?                         | partial (usage shown) | ?             |
| 12  | Worktree per session                                   | yes                                                             | yes                                   | yes                             | partial                      | yes                        | yes                       | yes                   | ?             |
| 13  | MCP server so agents start/list/peek/message           | yes                                                             | partial                               | no (CLI + socket + skill)       | yes                          | yes                        | yes                       | partial (CLI)         | ?             |
| 14  | Codex, opencode and pi                                 | yes                                                             | yes                                   | yes                             | partial (no pi)              | yes                        | yes                       | partial               | yes           |
| 15  | Crew: workers, mailbox, escalation                     | partial (parent/child, `send_to_parent`, `wait_for`, approvals) | yes (conductor, inboxes)              | partial (prompt + wait)         | yes (handoff, assign, inbox) | partial                    | partial (`delegate_task`) | yes                   | ?             |
| 16  | CLI-first                                              | yes                                                             | yes                                   | yes                             | yes                          | partial                    | no                        | no                    | no            |

## Answer 2: adopt, build on, or copy

| #   | Option                                                                              | Verdict                                                         | Why                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --- | ----------------------------------------------------------------------------------- | --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | **Adopt AoE outright**                                                              | No, but it is the one to try hands-on before committing         | It covers rows 1, 3, 5-8, 10, 12-16. It does not use Claude's background daemon or manage Remote Control, so the Claude app stops being the phone surface (you get AoE's PWA through a tunnel you must secure). No keepalive supervisor, no allocation at launch, no listing of foreign live sessions. Rust, about 48k lines in `src/tmux` + `src/hooks` alone, releasing several times a week: we could not carry patches                             |
| 2   | Adopt agent-deck, CAO, Paseo, T3 Code, Orca, Happy/HAPI                             | No                                                              | agent-deck: self-described research preview, same Remote Control gap. CAO: orchestration only, no accounts, no pi, no phone. Paseo/T3/Orca: GUI-first, replace the native TUI with an SDK chat view, and drive Claude through the Agent SDK (subscription-auth terms need stream 01/02's answer). Happy/HAPI: phone clients, not managers; HAPI is AGPL                                                                                                |
| 3   | **Build on herdr as the terminal backend**                                          | Yes, as an experiment, in place of the planned raw tmux backend | Apache-2.0, one binary via Homebrew. It already gives detach/persist, idle/working/blocked for 24 agents with remotely updated manifests, `agent prompt --wait`, `agent read`, `agent wait --until blocked`, resume after restart. ccs would shell out to a CLI exactly as it shells out to `claude` today. CAO sets the precedent of tmux and herdr behind one interface. Risks: a young single-vendor project, no MCP, phone access is ccs's problem |
| 4   | **Build on ACP adapters for the structured path**                                   | Yes, later                                                      | `claude-agent-acp`, a Codex ACP adapter and `pi-acp` exist and AoE pins all three. `acpx` (MIT) drives any of them from a shell with NDJSON output. This is the route to approvals-as-data and reliable turn ends without scraping. Not needed for a first multi-harness release                                                                                                                                                                       |
| 5   | Build on AoE as a daemon (ccs fronts `aoe`'s HTTP/MCP API for non-Claude harnesses) | No                                                              | Two daemons, two session stores, two send gates. If AoE is good enough to depend on, option 1 is the honest choice                                                                                                                                                                                                                                                                                                                                     |
| 6   | Depend on CAO as a Python library                                                   | No                                                              | Same language and Apache-2.0, but it is a server with its own database and tmux session model, and its providers assume its inbox. Copy the interface instead                                                                                                                                                                                                                                                                                          |
| 7   | **Copy design: AoE `AgentDef` + TOML manifests**                                    | Yes                                                             | The best harness registry seen. MIT, so manifests and hook-event tables can be vendored with attribution rather than rediscovered                                                                                                                                                                                                                                                                                                                      |
| 8   | **Copy design: CAO `BaseProvider` / `TerminalBackend` split**                       | Yes                                                             | Python, and it separates "which CLI" from "which terminal", which is the split ccs needs for `bg`, tmux and herdr backends                                                                                                                                                                                                                                                                                                                             |
| 9   | **Copy design: AoE's MCP tool set**                                                 | Yes                                                             | `wait_for`, `read_output` with `since` paging, `list_approvals`/`approve`, `send_to_parent`, `whoami`, per-session `mcp_access` scopes and `idempotency_key` on create are exactly the crew primitives                                                                                                                                                                                                                                                 |
| 10  | Copy: agent-deck's Claude messaging-socket send and statusline quota reader         | Investigate                                                     | Both rest on Claude Code internals; stream 01/02 should confirm them before ccs relies on either                                                                                                                                                                                                                                                                                                                                                       |

## Answer 3: what the adapter layers converge on

1. **A static record per harness**, not a class hierarchy: binary, detection command, resume
   strategy (flag, flag pair or subcommand), one-shot flag, model flag, yolo flag or env var,
   instruction flag, config-dir env var, auth-status command, install hint. AoE and agent-deck both
   do this; CAO uses classes and its provider files run to thousands of lines.
2. **Three states**: idle, working, blocked (plus unknown/error). Every tool read uses this set
   under different names. ccs's `idle`/`busy`/`waiting` already matches.
3. **Two state sources, hooks first**: the harness's lifecycle hooks write a status file keyed by
   pane or instance; screen rules fill the gaps and cover harnesses without hooks. AoE, agent-deck,
   herdr, emdash, cmux and workmux all install hooks into the agent's user config.
4. **Hooks also publish the session id** needed for resume, because most harnesses mint it after
   launch (Codex at the first turn).
5. **Declarative screen rules** (TOML with regions, priorities and negations) have replaced
   hand-written matchers in the two most active projects, with recorded screen fixtures as tests.
6. **A send gate**: refuse when blocked, refuse when the composer holds a draft, paste, wait a
   per-agent delay, press Enter, check the result. ccs, AoE, agent-deck and CAO all arrived here.
7. **A second, structured path** for a chat view: ACP as the common denominator, vendor protocols
   where they are richer (Codex app-server, Claude Agent SDK, opencode server, pi RPC).
8. **MCP as the agent-facing control surface**, usually HTTP with a bearer token, with child
   sessions given a narrower credential than the user.

Known failure modes, each seen in source or docs:

| #   | Failure                                                                                 | Evidence                                                                                                                                    |
| --- | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Screen rules rot with every TUI release                                                 | AoE `AgentGeneration` legacy/current split; herdr ships manifest updates out of band; agent-deck's detector is 1,200 lines of special cases |
| 2   | An unrecognised dialog reads as idle, and automation types into an approval             | herdr `agents.mdx` "Blocked state"; AoE `docs/api.md:62`; CAO `base.py:405-420` (message swallowed by AskUserQuestion)                      |
| 3   | Enter swallowed by paste-burst detection                                                | AoE Codex entry: 150 ms delay; CAO `paste_enter_count`, `paste_submit_delay`                                                                |
| 4   | Raw byte stream versus rendered snapshot                                                | CAO `base.py:212-222`                                                                                                                       |
| 5   | Hooks do not cover every state, and edit the user's config                              | AoE `KIRO_SIDECAR_EVENTS` has no waiting event; emdash README notes it adds marked entries to user config                                   |
| 6   | Session id not known at launch                                                          | AoE `src/agents.rs:512-526`                                                                                                                 |
| 7   | ACP adapters that never acknowledge turn completion                                     | AoE `docs/structured-view/troubleshooting.md:74` ("Restarting worker" after a turn looked done)                                             |
| 8   | Structured path gives up the native TUI, and with it Remote Control and `claude attach` | Paseo and T3 Code depend on the Agent SDK instead of the `claude` TUI                                                                       |
| 9   | Wrapper processes hide the real agent from process-based detection                      | herdr `HERDR_AGENT` hint for sandbox wrappers                                                                                               |
| 10  | The universal scraper is a dead end                                                     | `coder/agentapi` archived, README says to use official SDKs                                                                                 |

## Answer 4: niche and gaps

What ccs has that none of the tools read here do:

1. **Claude's own background daemon as the backend** (`claude --bg`, `claude attach`, `claude
logs`), so nothing runs in tmux and Claude's own agents view keeps working. No use of these
   commands was found in AoE; the others own a tmux/PTY or use the SDK.
2. **Remote Control as a managed feature**: on for every session, health read from the debug file,
   `heal`, phone link reported at launch. Sessions appear in the official Claude app with no tunnel
   or third-party relay to secure. CloudCLI's README treats Remote Control as the competitor.
3. **Keepalive sessions under a supervisor** that keeps an always-on launcher reachable.
4. **One list of every Claude session on the machine**, including ones started in VS Code or
   iTerm, with where each runs.
5. **Account choice at launch from usage**, with pools, per-repo rules and per-account command
   shims. Others switch after hitting a limit (AoE, Maestro) or only display quota.
6. Small surface: one Python package, no daemon of its own, no web server to expose.

Caveat: items 1, 2 and 4 are Claude-specific by construction. They are a reason to keep ccs for
Claude, not evidence that the same quality is achievable for other harnesses.

What the field has that ccs lacks:

| #   | Capability                                                                                | Best example                                                |
| --- | ----------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| 1   | Codex, opencode, pi and a dozen more harnesses                                            | AoE, herdr, agent-deck                                      |
| 2   | Answer permission prompts remotely, as data                                               | AoE `list_approvals`/`approve`; Paseo `respondToPermission` |
| 3   | `wait_for` a session to reach a state, with a timeout                                     | AoE MCP; `herdr agent wait`                                 |
| 4   | Read a transcript incrementally (`since` cursor) rather than a screen                     | AoE `read_output`                                           |
| 5   | Scoped MCP credentials per child session                                                  | AoE `mcp_access` tree/profile/full                          |
| 6   | Park on a rate limit, auto-resume at reset, fail over to another account mid-conversation | AoE `acp.rate_limit_*`                                      |
| 7   | Hand a conversation to a different harness with a recap                                   | AoE "Switch Agent"; T3 Code                                 |
| 8   | Docker sandbox per session                                                                | AoE, agent-deck                                             |
| 9   | Sessions on other machines in the same list                                               | herdr, agent-deck (SSH), Paseo (relay)                      |
| 10  | Chat-channel bridges (Telegram, Slack) and push notifications                             | agent-deck conductor, AoE push, HAPI                        |
| 11  | Diff review and PR flow                                                                   | Vibe Kanban, AoE, T3 Code                                   |
| 12  | Idempotent session creation                                                               | AoE `idempotency_key`                                       |

## What ccs would need to build

If ccs is extended rather than replaced:

1. A **harness registry** shaped like AoE's `AgentDef` (static data per harness) and a
   **backend interface** shaped like CAO's `TerminalBackend`, so `bg` (Claude only), tmux and herdr
   sit behind one contract and "which CLI" is independent of "which terminal".
2. A **state source per harness**: hook-to-state tables (copy AoE's event names) writing a status
   file, with screen manifests as fallback. With herdr as backend, this is delegated to herdr.
3. **Session-id capture and resume** per harness (hook payload or on-disk store), per streams 01-04.
4. The **send gate generalised**: per-harness ready markers, Enter delay, and blocked detection.
5. **Config-dir accounts per harness** (`CODEX_HOME`, `OPENCODE_CONFIG_DIR`,
   `PI_CODING_AGENT_DIR`), which is how AoE generalises what ccs does with Claude config dirs.
6. A **phone story for non-Claude sessions**, since Remote Control is Claude-only. Options: none at
   first (reach them through a Claude launcher session and the MCP tools), or a later web surface.
7. MCP additions for crew: `wait_for`, cursor-based reads, approvals, parent/child and scopes.

## What this could replace or own in ccs

| #   | ccs piece                                  | Could be owned by                                          | Note                                                                 |
| --- | ------------------------------------------ | ---------------------------------------------------------- | -------------------------------------------------------------------- |
| 1   | Planned tmux backend                       | herdr                                                      | Detach, persistence, state and prompt/wait/read for 24 agents        |
| 2   | Per-harness screen parsing                 | herdr manifests, or AoE manifests vendored under MIT       | Avoids writing detectors from scratch                                |
| 3   | Structured control of non-Claude harnesses | ACP adapters via acpx                                      | Later; gives approvals and turn ends                                 |
| 4   | Crew (workers, mailbox, escalation)        | Design from AoE's MCP tools and CAO's handoff/assign/inbox | Do not adopt Gas Town or ruflo wholesale                             |
| 5   | Everything                                 | AoE                                                        | Only if the owner accepts losing the Claude app as the phone surface |

## Open questions

1. Is losing Claude-app phone access acceptable for non-Claude sessions, or for all sessions? This
   decides between "extend ccs" and "adopt AoE".
2. Does a Claude session started by AoE with `--remote-control` as an extra argument show up and
   stay healthy in the Claude app? Untested; a one-hour trial would answer it.
3. Is Claude Code's per-session messaging socket (used by agent-deck) stable enough for `ccs send`?
   For stream 01/02.
4. Do herdr's manifests hold up for Codex, opencode and pi at their current versions, and does
   `herdr agent prompt --wait` confirm delivery the way `ccs send` does? Needs a hands-on test.
5. Which Codex ACP adapter is current, given `zed-industries/codex-acp` is archived?
6. Terms of service for driving a Claude subscription through the Agent SDK (Paseo, T3 Code) or
   pooling subscriptions across vendors (magpie). For stream 01/02; it bounds option 4.
7. Not verified here: Conductor's status, Terragon's status, Orca and HAPI internals, the
   agent-deck MCP tool list, herdr's latest release tag, and every first-party row in section E.

## Sources

- GitHub API metadata for every repository named above, fetched 2026-12-13.
- Source and bundled docs of the eight clones listed under "Evidence key".
- READMEs at HEAD for: slopus/happy, tiann/hapi, BloopAI/vibe-kanban, ParadevAI/Paradev,
  generalaction/emdash, stablyai/orca, RunMaestro/Maestro, OrchestratorInc/agent-orchestrator,
  gastownhall/gastown, Dicklesworthstone/ntm, raine/workmux, omnara-ai/omnara, manaflow-ai/cmux,
  coder/xum, imbue-ai/sculptor, builderz-labs/mission-control, siteboon/claudecodeui,
  openclaw/acpx, BeehiveInnovations/pal-mcp-server, paperclipai/paperclip, nimbalyst/nimbalyst,
  coder/agentapi, amantus-ai/vibetunnel, yetone/magpie, ruvnet/ruflo.
- Web search (weak): [Conductor docs](https://www.conductor.build/docs),
  [Conductor pricing](https://www.conductor.build/pricing),
  [Hashnode: Conductor alternatives](https://hashnode.com/blog/conductor-alternatives.md),
  [amux: best Claude Code session managers 2026](https://amux.io/guides/best-claude-code-session-managers-2026/),
  [Nimbalyst: best session managers](https://www.nimbalyst.com/blog/best-session-managers-for-claude-code-and-codex/).
