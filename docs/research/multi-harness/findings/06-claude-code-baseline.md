# Research stream 6: Claude Code as baseline harness

Date: 2026-12-13. Claude Code checked: **2.1.311** (`claude --version`, [run]). Docs: code.claude.com index at https://code.claude.com/docs/llms.txt, pages fetched as markdown on this date. Nothing was run beyond `--help` and a few doc and GitHub API fetches. No sessions were started.

## Summary

1. Claude Code has a native background layer: `claude --bg`, agent view (`claude agents`), `attach`/`logs`/`stop`/`rm`, and a per-user supervisor. `claude agents --json` is the documented read surface for state.
2. Remote Control (claude.ai/code and the mobile app) is outbound-only and needs a claude.ai subscription. API keys are not supported.
3. Headless `claude -p` with `--output-format stream-json` / `--input-format stream-json`, plus the Python and TypeScript Agent SDK, are the stable programmatic surfaces.
4. Hooks have 35 events, including `Stop`, `Notification`, `PermissionRequest`, `SessionStart` and `SessionEnd`.
5. There is no documented way to push text into a running background process from a script. The supported routes are the agent-view peek reply, the `--resume --bg` copy, cross-session messaging (local inbox socket), channels (MCP push), and SDK streaming input.
6. Native ACP is not present. An issue asking for it was closed as not planned on 2026-02-09. The official ACP adapter is a separate npm package built on the Agent SDK.
7. Subagents, agent teams (experimental), and dynamic workflows cover multi-agent work. Worktrees are native via `--worktree`.
8. `CLAUDE_CONFIG_DIR` isolates accounts. The supervisor also runs as a separate instance per config dir.
9. Policy: third-party developers may not offer claude.ai login or route requests through subscription credentials. Other harnesses must use API keys. Details are in the Risks row and open question 6.
10. Several internal state files are documented as not stable. ccs should read only the documented surfaces listed in section (b).

## Checklist

Marks: [doc] stated in official docs, [run] observed from the installed binary's help, [unverified] not confirmed.

| #   | Row                          | Claude Code answer                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Mark                     | Source                                                                                                                                                                                                                           |
| --- | ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Install and versions         | Native installer (`curl -fsSL https://claude.ai/install.sh \| bash`, auto-updates). Homebrew casks `claude-code` (stable, about a week behind) and `claude-code@latest` (no auto-update). Version 2.1.311 installed. Licence: Commercial or Consumer Terms. Release cadence and source repo not verified (changelog fetch returned nothing).                                                                                                                                                                                                                                                                                                                                                                        | [doc] [run] [unverified] | https://code.claude.com/docs/en/setup.md ; https://code.claude.com/docs/en/legal-and-compliance.md                                                                                                                               |
| 2   | Launch modes                 | Interactive `claude`. Headless `claude -p` (`--bg` is rejected with `-p`). Background `claude --bg` / `--background`. Server mode `claude remote-control` (`--spawn same-dir\|worktree\|session`, `--capacity 32`). Agent SDK. No HTTP or JSON-RPC server.                                                                                                                                                                                                                                                                                                                                                                                                                                                          | [doc] [run]              | https://code.claude.com/docs/en/cli-reference.md ; https://code.claude.com/docs/en/agent-view.md ; https://code.claude.com/docs/en/remote-control.md                                                                             |
| 3   | Session identity and storage | Session IDs are UUIDs. Background sessions also get a short ID (for example `7c5dcf5d`). Transcripts are JSONL at `~/.claude/projects/<encoded-cwd>/*.jsonl`, or under `$CLAUDE_CONFIG_DIR/projects/`. Background state is at `~/.claude/jobs/<id>/state.json` (documented as not a stable interface) and `~/.claude/daemon/roster.json`. Titles come from `--name`, `/rename`, or an auto-name from the prompt.                                                                                                                                                                                                                                                                                                    | [doc]                    | https://code.claude.com/docs/en/agent-sdk/sessions.md ; https://code.claude.com/docs/en/agent-view.md                                                                                                                            |
| 4   | Listing and live state       | `claude agents --json [--all] [--cwd <path>]`. `state` is one of working, blocked, done, failed, stopped. `status` is busy, waiting or idle. `waitingFor` is permission prompt, input needed, sandbox request, worker request or dialog open. The supervisor registry is internal.                                                                                                                                                                                                                                                                                                                                                                                                                                  | [doc]                    | https://code.claude.com/docs/en/agent-view.md (sections "Read session state from a script" and "List sessions as JSON")                                                                                                          |
| 5   | Resume, continue, fork       | `--resume [id\|name\|path]`, `--continue`, `--fork-session`, `--session-id <uuid>`, `--from-pr`, `--teleport`. Resume works across directories. `--bg --resume <id>` continues in place under the same ID on v2.1.257 or later, or starts a copy and prints a note. Cross-machine resume goes through `--teleport` for cloud sessions, or a SessionStore adapter in the SDK.                                                                                                                                                                                                                                                                                                                                        | [doc]                    | https://code.claude.com/docs/en/cli-reference.md ; https://code.claude.com/docs/en/sessions.md ; https://code.claude.com/docs/en/agent-sdk/session-storage.md                                                                    |
| 6   | Attach, detach, remote       | `claude attach <id\|name>`. Detach with `←` on an empty prompt or Ctrl+Z. Remote Control provides phone and browser access with no tmux needed. tmux or iTerm2 is only for agent-team split panes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | [doc] [run]              | https://code.claude.com/docs/en/agent-view.md ; https://code.claude.com/docs/en/remote-control.md ; https://code.claude.com/docs/en/agent-teams.md                                                                               |
| 7   | Peek                         | `claude logs <id\|name>` prints recent terminal output (raw text, not structured). Agent-view peek (Space) shows the last output or the blocking question. Structured peek is not in `claude agents --json`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | [doc] [run]              | https://code.claude.com/docs/en/agent-view.md ; `claude logs --help`                                                                                                                                                             |
| 8   | Send into a running session  | No documented scriptable injection into a live background process. Routes: (a) peek-panel reply, which queues into the message queue while working, or answers a pending question; (b) `claude --resume <id> --bg "<prompt>"`, which continues in place or starts a copy; (c) cross-session `SendMessage` (a model tool, not a CLI) over a per-session Unix socket on macOS and Linux, requiring v2.1.224 or later; (d) channels (MCP push, research preview); (e) SDK streaming input to `ClaudeSDKClient` or `query()`. Socket wire protocol not documented.                                                                                                                                                      | [doc] [unverified]       | https://code.claude.com/docs/en/agent-view.md ; https://code.claude.com/docs/en/cross-session-messaging.md ; https://code.claude.com/docs/en/channels.md ; https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode.md |
| 9   | Stop and interrupt           | `claude stop <id>` keeps the conversation. `claude rm <id>` deletes it and its worktree. Agent view uses Ctrl+X (twice to delete), or `/stop` as a reply. `-p` run: SIGTERM exits 143 and leaves the turn unrecorded. SDK: `interrupt()` on `ClaudeSDKClient` or `Query`. `Interrupt` hook event exists.                                                                                                                                                                                                                                                                                                                                                                                                            | [doc] [run]              | https://code.claude.com/docs/en/agent-view.md ; https://code.claude.com/docs/en/headless.md ; https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode.md                                                              |
| 10  | Programmatic surface         | Headless: `--output-format text\|json\|stream-json`, `--input-format stream-json`, `--include-partial-messages`, `--include-hook-events`, `--json-schema`, `--max-budget-usd`, `--permission-prompts host\|none`, `--permission-prompt-tool`, `--replay-user-messages`, `--forward-subagent-text`. SDK (Python and TypeScript): `query()`, `ClaudeSDKClient`, `canUseTool`, hooks, `interrupt()`, resume, continue, fork, `SessionStore`, in-process MCP tools. Message types include `AssistantMessage`, `ResultMessage` (`session_id`, `total_cost_usd`), `SDKUserMessage`, `SDKResultMessage`. Stability guarantees not stated. Native ACP: none.                                                                | [doc] [run] [unverified] | https://code.claude.com/docs/en/headless.md ; https://code.claude.com/docs/en/agent-sdk/overview.md ; https://code.claude.com/docs/en/agent-sdk/streaming-output.md                                                              |
| 11  | Hooks, notifications, events | 35 events: SessionStart, Setup, UserPromptSubmit, UserPromptExpansion, PreSkillShellCommand, PreToolUse, PermissionRequest, PermissionDenied, PostToolUse, PostToolUseFailure, PostToolBatch, Notification, MessageDisplay, SubagentStart, SubagentStop, TaskCreated, TaskCompleted, Stop, StopFailure, Interrupt, TeammateIdle, InstructionsLoaded, ConfigChange, CwdChanged, DirectoryAdded, FileChanged, WorktreeCreate, WorktreeRemove, PreCompact, PostCompact, PreModelSwitch, PostModelSwitch, Elicitation, ElicitationResult, SessionEnd. Handler types include command, HTTP, prompt and agent, with async hooks. Notification matchers include permission_prompt and idle_prompt. Plugins can ship hooks. | [doc]                    | https://code.claude.com/docs/en/hooks.md ; https://code.claude.com/docs/en/agent-sdk/hooks.md                                                                                                                                    |
| 12  | MCP                          | Client: `claude mcp add`, `add-json`, `list`, `get`, `remove`, `login`, `logout`, `reset-project-choices`. Project `.mcp.json` servers need per-server approval. Server: `claude mcp serve` (help only, tool list not verified). Channels are MCP servers with a notification capability.                                                                                                                                                                                                                                                                                                                                                                                                                           | [doc] [run]              | https://code.claude.com/docs/en/mcp.md ; https://code.claude.com/docs/en/channels-reference.md ; `claude mcp --help`                                                                                                             |
| 13  | Accounts, auth, config dir   | Auth: claude.ai OAuth (Pro, Max, Ultra, Team, Enterprise), Console API key or keyless profile, cloud providers (Bedrock, Vertex, Foundry, Claude Platform on AWS), gateways. `CLAUDE_CONFIG_DIR` gives each account its own directory, and the supervisor runs as a separate instance under it. Usage: `/usage` in a session (plan bars, "rate limited until"). `--output-format json` returns `total_cost_usd` (API users). OpenTelemetry via `CLAUDE_CODE_ENABLE_TELEMETRY`. No CLI command for plan limits was found in help. Also `claude setup-token`.                                                                                                                                                         | [doc] [run]              | https://code.claude.com/docs/en/authentication.md ; https://code.claude.com/docs/en/costs.md ; https://code.claude.com/docs/en/env-vars.md ; https://code.claude.com/docs/en/monitoring-usage.md                                 |
| 14  | Worktrees and cwd            | `--worktree`/`-w [name]`, `--tmux`. Worktree at `.claude/worktrees/<name>/` on branch `worktree-<name>`. `--bg --worktree` supported. `WorktreeCreate`/`WorktreeRemove` hooks for non-git VCS. `.worktreeinclude` copies gitignored files. `worktree.bgIsolation` setting. Directories need workspace trust on first use.                                                                                                                                                                                                                                                                                                                                                                                           | [doc] [run]              | https://code.claude.com/docs/en/worktrees.md                                                                                                                                                                                     |
| 15  | Permissions and sandbox      | Modes: default, acceptEdits, auto, plan, dontAsk, bypassPermissions (plus manual, per help). Sandboxing is documented. Prompts surface to: the agent-view "Needs input" state, Remote Control (phone), channel permission relay (`claude/channel/permission`), the SDK `canUseTool` callback, the `PermissionRequest` hook, or are auto-denied with `--permission-prompts none`.                                                                                                                                                                                                                                                                                                                                    | [doc] [run]              | https://code.claude.com/docs/en/permission-modes.md ; https://code.claude.com/docs/en/agent-sdk/permissions.md ; https://code.claude.com/docs/en/agent-sdk/user-input.md                                                         |
| 16  | Multi-agent and messaging    | Subagents (in-session, and background or foreground). Agent teams: experimental, off by default (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`), not spawned in `-p` or SDK. Teammate display in-process or split panes (tmux or iTerm2). Dynamic workflows: script-held orchestration, on paid plans and API. Cross-session messaging (`ListAgents`, `SendMessage`, `notify_when_idle`, `/list-agents`). Subagents inside a background session are not separate agent-view rows.                                                                                                                                                                                                                                        | [doc]                    | https://code.claude.com/docs/en/sub-agents.md ; https://code.claude.com/docs/en/agent-teams.md ; https://code.claude.com/docs/en/workflows.md ; https://code.claude.com/docs/en/cross-session-messaging.md                       |
| 17  | Models and providers         | Claude models only, via aliases (`fable`, `opus`, `sonnet`) or full names, with `--fallback-model`. Providers: Anthropic API, Bedrock, Google Cloud Agent Platform, Microsoft Foundry, Claude Platform on AWS, and gateways. Support for non-Claude models through a gateway was not verified.                                                                                                                                                                                                                                                                                                                                                                                                                      | [doc] [run] [unverified] | https://code.claude.com/docs/en/model-config.md ; https://code.claude.com/docs/en/third-party-integrations.md                                                                                                                    |
| 18  | Risks                        | Research-preview labels: agent view, channels. Agent teams are experimental. Remote Control availability depends on feature flags (`CLAUDE_CODE_DISABLE_FEATURE_FLAGS` disables it). Internal files (`jobs/*/state.json`, `daemon/roster.json`, `daemon.json`, socket paths) are documented as not stable. Subscription policy: see the Policy section below.                                                                                                                                                                                                                                                                                                                                                       | [doc]                    | https://code.claude.com/docs/en/agent-view.md ; https://code.claude.com/docs/en/remote-control.md ; https://code.claude.com/docs/en/legal-and-compliance.md                                                                      |

## Detail sections

### Background sessions, agent view, daemon [doc] [run]

- `claude --bg "<prompt>"` prints `backgrounded · <short-id> · <name>` and the commands `claude agents`, `attach`, `logs`, `stop`. `--name` sets the display name. `--agent <name> --bg` runs a named subagent as the main agent.
- Agent view (`claude agents`) groups sessions into Needs input, Working and Completed. It is marked as research preview.
- The supervisor keeps working, blocked and attached processes running. It stops a finished process that has been unattached for about an hour (pin with Ctrl+T). After an auto-update it restarts itself.
- If the supervisor itself stops, sessions stop after about a minute unless `claude agents` is run again.
- `claude daemon status|logs|run|stop|uninstall` exists. `claude daemon --help` says service install is disabled in this version and the daemon "runs on demand and exits when the last client disconnects". This needs reconciling with the agent-view claim that background sessions survive without an attached terminal (open question 4).
- Turn off with `disableAgentView` or `CLAUDE_CODE_DISABLE_AGENT_VIEW`.
- Sources: https://code.claude.com/docs/en/agent-view.md ; `claude --help`, `claude daemon --help`.

### Remote Control [doc] [run]

- Requires a claude.ai subscription (Pro, Max, Ultra, Team or Enterprise). API keys are not supported. Team and Enterprise need an Owner to enable it. Not available through Bedrock, Vertex or Foundry, or through an enterprise gateway.
- Outbound HTTPS only. The transcript is stored on Anthropic servers while connected. Zero Data Retention does not cover RC in the HIPAA configuration.
- Server mode (`claude remote-control`) runs many sessions. Interactive mode allows one remote session per process.
- Trusted Devices is optional and off by default.
- Sources: https://code.claude.com/docs/en/remote-control.md ; https://code.claude.com/docs/en/legal-and-compliance.md

### Headless and streaming [doc] [run]

- `claude -p` reads stdin (10 MB cap). `--bare` skips hooks, LSP, plugins sync, auto-memory and CLAUDE.md discovery, and makes auth ANTHROPIC_API_KEY or `apiKeyHelper` only. Docs say `--bare` will become the default for `-p` later.
- `stream-json` input keeps a process open. If stdin and stdout both close, background commands and monitors stop.
- Sources: https://code.claude.com/docs/en/headless.md

### Agent SDK [doc]

- Sessions: `continue: true` or `ClaudeSDKClient` (no ID handling), `resume=<session_id>`, and `fork`. The session ID comes from the `ResultMessage` or `SDKResultMessage`.
- Transcripts are stored under `~/.claude/projects/<encoded-cwd>/*.jsonl` (or `$CLAUDE_CONFIG_DIR/projects/`). `CLAUDE_CODE_PROJECT_DIR_NAME` overrides the directory name. `SessionStore` mirrors transcripts to external storage with `load`, `listSessions` and `listSessionSummaries` hooks.
- Streaming input via `ClaudeSDKClient` or async generators. `interrupt()` ends the turn with `error_during_execution`.
- Permissions: evaluation order is hooks, deny rules, ask rules, permission mode, allow rules, then `canUseTool`. Auto-approved tools never reach `canUseTool`.
- `canUseTool` is for approvals and questions (`AskUserQuestion`).
- Sources: https://code.claude.com/docs/en/agent-sdk/sessions.md ; https://code.claude.com/docs/en/agent-sdk/session-storage.md ; https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode.md ; https://code.claude.com/docs/en/agent-sdk/permissions.md ; https://code.claude.com/docs/en/agent-sdk/user-input.md

### Hooks [doc]

- The full table of 35 events with matchers is at https://code.claude.com/docs/en/hooks.md (events section starts around line 1319 of the markdown).
- `PermissionRequest` answers permission decisions. `Stop` fires when Claude finishes responding. `Notification` covers permission_prompt, idle_prompt, and elicitation events. `SessionEnd` gives a reason. `StopFailure` gives an error type including rate_limit and billing_error.

### Channels [doc]

- Research preview. Requires claude.ai or Console API-key auth. Not on Bedrock, Vertex or Foundry. Team and Enterprise must enable channels. Telegram, Discord, iMessage and fakechat are included.
- A custom channel is an MCP server with `capabilities.experimental['claude/channel']`, emitting `notifications/claude/channel`. Two-way channels add tools. Permission relay uses `claude/channel/permission`.
- Custom channels need `--dangerously-load-development-channels` during the preview, because they are not on the allowlist.
- Sources: https://code.claude.com/docs/en/channels.md ; https://code.claude.com/docs/en/channels-reference.md

### Cross-session messaging [doc]

- Needs v2.1.224 or later. Local delivery uses a per-session socket, not Anthropic servers. Cross-machine delivery goes through Remote Control.
- `crossSessionInbound` set to `refuse` turns off inbound. `isolatePeerMachines` requires approval for cross-machine messages.
- Messages are plain text, and `@` mentions do not attach files. A message never counts as consent for a permission prompt.
- Sources: https://code.claude.com/docs/en/cross-session-messaging.md

### Worktrees, config dir, accounts [doc] [run]

- Worktree commands are above. `claude rm` refuses to delete a worktree with unpushed commits unless `--discard-unpushed` is given.
- `CLAUDE_CONFIG_DIR` changes the root for transcripts, jobs, supervisor and login. Authentication says to use one directory per account for work and personal accounts, and that Console keyless sign-ins are stored outside the directory.
- Sources: https://code.claude.com/docs/en/worktrees.md ; https://code.claude.com/docs/en/authentication.md ; https://code.claude.com/docs/en/env-vars.md

### Cloud sessions [doc]

- Available on Pro, Max, Ultra and Team, and Enterprise with a Claude Code seat. Driven by `--cloud` (formerly `--remote`) and `--teleport`. Teleport is one-way from the CLI (cloud to terminal). Self-hosted environments are documented.
- Sources: https://code.claude.com/docs/en/claude-code-on-the-web.md ; https://code.claude.com/docs/en/self-hosted-environments.md

### Multi-agent [doc]

- Subagents: https://code.claude.com/docs/en/sub-agents.md. Teams: https://code.claude.com/docs/en/agent-teams.md. Workflows: https://code.claude.com/docs/en/workflows.md. The docs suggest picking by who holds the plan (Claude, or a script).

### ACP [doc] [unverified]

- No native ACP in `claude --help` or in the docs index. The GitHub feature request (anthropics/claude-code#6686) is closed, `not_planned`, on 2026-02-09 (GitHub API).
- The official adapter is `@agentclientprotocol/claude-agent-acp` (0.41.0 README on jsdelivr). It is an ACP agent built on the Claude Agent SDK, Apache-2.0. Its README lists tool calls with permission requests, terminals, and MCP servers.
- Sources: https://github.com/anthropics/claude-code/issues/6686 ; https://cdn.jsdelivr.net/npm/@agentclientprotocol/claude-agent-acp@0.41.0/README.md

### Plugins [doc] [unverified]

- Plugins bundle skills, hooks, MCP servers and other components. Marketplace install is `/plugin install <name>@<marketplace>`. Mods (`docs/en/plugins/mods/*`) are a separate surface for panels and events. Details not read in depth. See https://code.claude.com/docs/en/plugins/overview.md (not fetched in full).

### Policy on subscription OAuth [doc]

From https://code.claude.com/docs/en/legal-and-compliance.md (Authentication and credential use), quoted in substance:

- OAuth is for Free, Pro, Max, Ultra, Team and Enterprise purchasers, for ordinary use of Claude Code and native Anthropic apps.
- Developers building products that use Claude, including on the Agent SDK, should use API keys (Console) or a cloud provider.
- Third-party developers may not offer claude.ai login in their own apps. They may not route requests through Free, Pro, Max or Ultra credentials on users' behalf. They may not collect, store or intermediate claude.ai credentials or session tokens.
- Customers may still sign in to the unmodified Claude Code binary with their own subscription, including where a platform hosts Claude Code.
- The SDK page repeats that third parties may not offer claude.ai login or rate limits.

Implication for ccs: any other harness (pi, opencode, Codex) driving Claude must use an API key. Reusing a Claude Pro or Max OAuth login there is not permitted. Whether ccs itself, running the unmodified `claude` binary with the owner's own login under per-account `CLAUDE_CONFIG_DIR`, is covered by the "customers may sign in to the unmodified binary" carve-out is an interpretive question for the owner (open question 6).

## What ccs would need to build

Not part of this stream. Mapped to the other rows:

- Use `claude agents --json --all` as the state source, not `jobs/*/state.json`.
- Use `claude --bg`, `attach`, `logs`, `stop`, `rm` for lifecycle.
- Use `claude -p --output-format stream-json` or the SDK for anything programmatic.
- For messages into a running session: peek-reply is UI-only. Either accept `--resume --bg` copies, or use cross-session messaging (SendMessage, needs the socket protocol, undocumented), or channels.

## (a) Claude Code capabilities with no lowest-common-denominator equivalent

Abstracting these away would be lossy:

1. **Remote Control and phone access.** Outbound relay to claude.ai and the mobile app, with Trusted Devices and push notifications on permission or action-required. Most other harnesses have no equivalent. Cloud sessions are a different thing.
2. **Native background supervisor and agent view.** Per-user daemon, state classification with `waitingFor`, keep-alive policy (about an hour idle), auto-update handoff, sleep and wake handling. Other harnesses are typically one process per run.
3. **Channels.** An MCP server pushes events into a live interactive session, with permission relay. No generic equivalent.
4. **Cross-session messaging with reply addresses and approval gating.** Including `notify_when_idle`, and the rule that peer messages never count as consent.
5. **Worktree lifecycle tied to session deletion**, with `rm` safety checks for unpushed commits.
6. **35 lifecycle hooks** with handler types (command, HTTP, prompt, agent), async execution, and a `PermissionRequest` decision point. Most harnesses expose 3 to 6 events.
7. **Dynamic workflows** (script-held orchestration) and agent teams (experimental).

## (b) Officially supported, stable surfaces to prefer over scraping

Preferred, in order:

1. `claude agents --json [--all] [--cwd]` for state, `status`, `waitingFor`. Documented as the supported way to read state from outside Claude Code. Caveat: agent view is a research preview.
2. `claude attach`, `logs`, `stop`, `rm`, `--bg`, `--resume`, `--fork-session`, `--session-id` for lifecycle.
3. `claude -p --output-format stream-json --input-format stream-json` and the Agent SDK for control. Use `session_id` from results, and `SessionStore` for durable transcripts.
4. Hooks: `Stop`, `Notification`, `PermissionRequest`, `SessionEnd`, `StopFailure` (rate limits, billing), written to ccs.
5. `claude daemon status` for supervisor health.
6. `claude mcp serve` and channels for push into a session (channels are research preview).

Avoid unless the owner accepts breakage:

- `~/.claude/jobs/<id>/state.json` and `~/.claude/daemon/roster.json`. The docs say not a stable interface.
- The supervisor socket and the `daemon.json` config.
- The inbox socket wire format (documented location, no protocol spec).
- `claude logs` text and any pty screen parsing.
- Raw JSONL under `~/.claude/projects/` as an API. The location is documented, the schema is not.
- Debug logs (`--debug-file`).

## Open questions

1. Is there any documented way to inject a message into a running background process from a script, other than the peek panel and the inbox socket? If not, is `--resume --bg` (which may start a copy) acceptable as a fallback?
2. What is the wire protocol of the per-session inbox socket? It is documented for scripts and hooks, but no message format appeared in what I read.
3. Is `claude agents --json` stable across versions, given agent view is a research preview? Should ccs pin a minimum version?
4. The daemon help says it exits when the last client disconnects, but agent view says sessions keep running after the terminal closes. Which holds for a machine with only background sessions?
5. Is there a machine-readable plan-usage or rate-limit surface? Only `/usage` (interactive) was found.
6. Policy: does running the unmodified `claude` binary under the owner's own subscription login, one `CLAUDE_CONFIG_DIR` per account, count as the permitted case? Or is it "intermediating" if ccs manages the login? Needs an owner decision, and possibly Anthropic clarification.
7. ACP: should ccs expose ACP through the official `@agentclientprotocol/claude-agent-acp` adapter, or stay on SDK and CLI?
8. Release cadence and changelog contents were not verified (the changelog fetch failed). Source repo and licence of the CLI itself were not verified.
9. Channels and agent view are research previews. Do the other harnesses' equivalents have the same stability risk?
## Addendum: Claude Code's RPC-equivalent versus a tmux-hosted TUI

Checked 2026-12-13 against code.claude.com docs (fetched as markdown) and `claude --help` / subcommand `--help` on 2.1.311. No sessions were started.

### 1. Bidirectional surface (`-p` stream-json and ClaudeSDKClient)

- **What the SDK does.** The Python and TypeScript SDKs run the bundled Claude Code binary as a subprocess and talk to it over its stdin/stdout. The docs say "A library that runs the Claude Code binary" and "run the CLI as a subprocess with `-p` and `--output-format json`" for other languages [doc: https://code.claude.com/docs/en/agent-sdk/overview.md]. The Python client has `cli_path` and a custom `Transport` [doc: https://code.claude.com/docs/en/agent-sdk/python.md]. The exact flags the SDK passes are not listed [unverified].
- **Client methods (Python `ClaudeSDKClient`).** `connect`, `query`, `receive_messages`, `receive_response`, `interrupt`, `set_permission_mode`, `set_model`, `rewind_files`, `get_mcp_status`, `get_context_usage`, `reconnect_mcp_server`, `toggle_mcp_server`, `stop_task`, `get_server_info`, `disconnect` [doc: https://code.claude.com/docs/en/agent-sdk/python.md, "ClaudeSDKClient" section]. These are the control verbs. The wire JSON for them (for example `control_request` subtypes) is not documented [unverified].
- **Inbound messages.** User messages (`SDKUserMessage`, with `client_composed` / `verbatimPrompts`), and images via async generators [doc: https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode.md].
- **Outbound messages.** `system` (init, status, compact_boundary, hook_started/progress/response, task_started/progress/notification, session_state_changed, and others), `assistant`, `user`, `result` (`success`, `error_during_execution`, and others), plus `stream_event` with `--include-partial-messages` [doc: https://code.claude.com/docs/en/agent-sdk/typescript.md, message types; https://code.claude.com/docs/en/headless.md].
- **Permission requests.** In the SDK, `canUseTool` is called when no earlier step decides the call [doc: https://code.claude.com/docs/en/agent-sdk/permissions.md; https://code.claude.com/docs/en/agent-sdk/user-input.md]. On the CLI, `--permission-prompt-tool mcp__<server>__<tool>` routes prompts to an MCP tool, and `--permission-prompts host|none` chooses who answers in `-p` [doc: https://code.claude.com/docs/en/cli-reference.md]. A `-p` run in manual mode denies unanswered prompts [doc: https://code.claude.com/docs/en/headless.md, "Auto-approve tools"].
- **Queue or steer.** Messages sent while a turn runs are queued, not injected mid-turn. Messages not yet read when `interrupt()` fires still reach Claude after the interrupted response ends [doc: https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode.md]. In agent view, a reply to a working session joins the message queue, while `/model`, `/effort`, `/rename`, `/usage` run at once [doc: https://code.claude.com/docs/en/agent-view.md, "Peek and reply"]. The only documented immediate steer is `interrupt()` (and the `/stop` reply).
- **Verdict on the mechanism.** Yes, the SDK spawns `claude` with stream-json. The control verbs are SDK methods, not a documented public wire protocol. Treat the wire as SDK-internal [unverified on wire details].

### 2. Remote Control, agent view, and attach for headless or SDK sessions

- **Remote Control.** The RC docs cover `claude remote-control` (server mode) and `/remote-control` or `--remote-control` in interactive sessions. They do not say that a `-p` or SDK process can be connected from claude.ai or the phone [doc: https://code.claude.com/docs/en/remote-control.md]. Only a note says a session hosted by an SDK-based app cannot be forked from the browser [doc, same page]. Verdict: not documented as drivable from the phone [unverified; doc is silent].
- **Agent view.** `claude agents --json` reports `kind` as `interactive` or `background`. Interactive sessions do not appear until backgrounded [doc: https://code.claude.com/docs/en/agent-view.md]. Whether an SDK or `-p` process appears in agent view is not documented [unverified]. Cross-session messaging says a `-p` session binds an inbox socket and appears in the listing [doc: https://code.claude.com/docs/en/cross-session-messaging.md, "Non-interactive sessions"]. Bare mode does not bind it.
- **Attach and resume while headless runs.** Single-writer applies. "Can't open — this session is running in another terminal: another process has the conversation open, such as a `claude -p` run" [doc: https://code.claude.com/docs/en/agent-view.md, "Opening a session says the conversation is already open"]. So a headless process blocks `claude attach` and `--resume` of the same conversation until it exits. The same message appears when another background session holds it. This is documented behaviour; the locking mechanism is not [unverified].

### 3. Headless auth: OAuth versus API key

- `--bare` reads only `ANTHROPIC_API_KEY` or `apiKeyHelper` from `--settings`. OAuth and keychain are never read [doc: https://code.claude.com/docs/en/cli-reference.md, `--bare`; https://code.claude.com/docs/en/headless.md, "Start faster with bare mode"].
- Plain `-p` and the SDK use the same stored credentials as interactive sessions. The supervisor and its sessions do the same [doc: https://code.claude.com/docs/en/agent-view.md, "The supervisor process"]. The authentication page says `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `apiKeyHelper` apply to "the CLI and the surfaces that wrap it ... the Agent SDK" [doc: https://code.claude.com/docs/en/authentication.md]. So with a claude.ai login, `-p` and the SDK use the subscription OAuth [doc, inferred from those lines].
- Policy. Third parties may not offer claude.ai login or route through Pro/Max/Ultra credentials for their users. Developers building products that use Claude "should use API key authentication", including on the Agent SDK [doc: https://code.claude.com/docs/en/legal-and-compliance.md; https://code.claude.com/docs/en/agent-sdk/overview.md]. The docs do not address a single user running their own SDK automation on their own machine with their own Pro or Max login. The nearest text is "Advertised usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of Claude Code and the Agent SDK" [doc, legal page]. Verdict for ccs: personal automation is not explicitly permitted or forbidden; a multi-harness manager that drives Claude for other tools should use API keys [unverified interpretation, owner decision].

### 4. Other daemon-level control APIs

- **Subcommands.** `claude agents` (with `--json`, `--all`, `--cwd`), `attach`, `logs`, `stop|kill`, `rm`, `respawn`, `daemon status|logs|run|stop|uninstall`. No `send` or `message` subcommand in help [run: `claude --help`, `claude agents --help`, `claude daemon --help`, `claude respawn --help`].
- **Prompt to a `--bg` session.** `claude --resume <id> --bg "<prompt>"` continues the same ID in place on v2.1.257 or later, or starts a copy with a `note:` line [doc: https://code.claude.com/docs/en/agent-view.md, "Dispatch an agent from your shell"]. The peek-panel reply is UI-only [doc].
- **Per-session socket.** Background sessions are local sessions that bind an inbox socket (Unix domain socket on macOS and Linux). `/status` shows its path as `uds:<path>`. Its message format is not documented [doc: cross-session-messaging.md, "The session's inbox socket"; unverified protocol]. Using it means depending on an undocumented wire format.
- **Supervisor socket.** `claude daemon status` reports a "socket directory" [run]. No documented client protocol [unverified].
- **Remote Control driven locally.** No local control API for RC is documented. `claude remote-control --session-id <id>` reattaches a session, but the control surface is claude.ai or the Claude app [doc: https://code.claude.com/docs/en/remote-control.md; run: `claude remote-control --help`]. Absence not fully proven; the search covered the RC page and CLI help only [unverified].

### 5. Verdict table

| Capability | tmux-hosted TUI | `--bg` native background | stream-json / SDK headless |
| --- | --- | --- | --- |
| Attachable native TUI | Yes, via tmux (outside Claude's contract) [unverified] | Yes: `claude attach <id>`, `←` detaches [doc] | No while the process runs: resume is blocked "running in another terminal" [doc]. After exit, `--resume` opens it [doc] |
| Phone via Remote Control | Only if RC is turned on in that session with `/remote-control` [doc] | Not documented for bg sessions [unverified] | Not documented [unverified] |
| Reliable state | Screen scraping only. No structured state [doc-based judgment] | `claude agents --json`: state, status, waitingFor. Research preview [doc] | `result`, `system`, stream events. Per-turn, not a live state query [doc] |
| Reliable send and steer | Typing into the pty. No protocol [judgment] | Peek reply (UI) or `--resume --bg` (copy or continue). Replies queue, not steer [doc] | Streaming input, `interrupt()`, `set_model`, `set_permission_mode` [doc] |
| Permission relay | Only what the TUI shows, or RC on the phone [doc] | Needs-input state, peek answer; phone unverified [doc] | `canUseTool`, `--permission-prompt-tool`, `--permission-prompts` [doc] |
| Survives controller restart | Yes if tmux survives. Not a Claude feature [judgment] | Yes: supervisor keeps working or blocked processes [doc] | No: the SDK child is the controller's subprocess. Resume by `session_id` afterwards [doc; closed-stdout behaviour in headless.md] |
| Documented and stable | TUI and pty layout are not an interface. Low | `agents --json` documented; agent view and daemon are research preview. Medium | SDK and stream-json documented. Medium-high. SDK versions track the bundled binary [doc] |

Open items for this addendum: the wire format of control requests (open question 2 in the main report applies); whether bg and SDK sessions can be driven from the phone; whether a personal SDK login is in-policy (owner decision, possibly Anthropic clarification).
