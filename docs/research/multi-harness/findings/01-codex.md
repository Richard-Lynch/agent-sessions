# 01: OpenAI Codex CLI

Researched 2026-12-13. Evidence tags: **[src]** = `openai/codex` at commit
`a7bb0088b71ee078364f8c5a94bfb3596878019d` (`main`, 2026-12-13; paths relative to `codex-rs/`
unless they start with `sdk/` or `docs/`), **[run]** = the installed `codex-cli 0.163.0`
(`--help` only) or a read-only look at `~/.codex`, **[doc]** = official docs, **[gh]** = GitHub API
via `gh`, **[unverified]** = not confirmed.

Two caveats that apply to the whole file:

- **Version skew.** The installed binary is 0.163.0; the latest stable release is 0.177.4 and the
  source I read is `main` (0.178 alphas). Where they differ I say so. Nothing here was exercised
  against a live session (the brief forbids starting one), so behaviour is read from source.
- **Official website docs are not covered.** A fetch of developers.openai.com/codex was delegated
  but its report never reached this stream. Every claim below rests on source or `--help`; anything
  that only the website could settle (terms of use, published stability promises) is marked
  [unverified]. The in-repo `docs/*.md` are three-line stubs that link to the website
  (`docs/exec.md`, `docs/authentication.md`) [src].

## Summary

1. Codex is no longer "a TUI plus `codex exec`". It is an **app-server** (JSON-RPC 2.0) with thin
   clients: the TUI, `codex exec`, the IDE extension, the desktop app, the Python SDK and remote
   (phone) clients all speak the same protocol [src `app-server-protocol/src/protocol/common.rs`].
2. By default the TUI **attaches to a shared, detached per-`CODEX_HOME` daemon** (feature
   `daemon_auto_start`, stable, on) listening on
   `$CODEX_HOME/app-server-control/app-server-control.sock` (WebSocket over a 0600 Unix socket)
   [src `tui/src/startup_orchestration.rs:666-670`, `app-server-transport/src/transport/mod.rs:56-73`].
3. That daemon already does most of what ccs does for Claude Code: list threads (`thread/list`,
   filter by cwd), list live ones (`thread/loaded/list`), live status including
   `waitingOnApproval` (`thread/status/changed`), rejoin a running thread (`thread/resume`),
   steer mid-turn (`turn/steer`), queue a message (`thread/queue/add`, `codex queue`), interrupt
   (`turn/interrupt`), answer approvals (server-to-client requests) [src, lines below].
4. Several clients can subscribe to one running thread; approval requests go to every subscribed
   connection and `serverRequest/resolved` tells the rest when one answers
   [src `app-server/src/thread_state.rs:582-586,783-790`, `app-server/src/outgoing_message.rs:241-252,299-308`].
5. So for Codex, ccs needs **no tmux/pty layer** for list, peek, send, stop or permission state:
   it needs a small JSON-RPC client. A pty is needed only to show a human the TUI
   (`codex resume <id>`, or `codex --remote unix://`).
6. Native remote/phone access exists: `codex remote-control start|stop|pair` relays the daemon
   through chatgpt.com; it requires ChatGPT login (not API key) and is labelled experimental
   [run; src `app-server-transport/src/transport/remote_control/auth.rs:166,187,413`].
7. Accounts isolate cleanly with `CODEX_HOME` (one daemon, socket, auth, sqlite and session tree
   per home). Rate limits are readable (`account/rateLimits/read`) and pushed
   (`account/rateLimits/updated`) [src `utils/home-dir/src/lib.rs:6-40`, `common.rs:1541,2237`].
8. `codex mcp-server` (Codex as an MCP server) **is gone**: no subcommand at HEAD and none in
   0.163 `--help`. Codex is still an MCP client (`[mcp_servers.<name>]` in `config.toml`), so the
   ccs MCP server can be registered in it [src `cli/src/main.rs:145-235`; run].
9. ACP is not native. The maintained adapter is `agentclientprotocol/codex-acp` (TypeScript,
   v2.14.1, 2026-12-12), itself built on app-server; `zed-industries/codex-acp` is archived [gh].
10. Main risk is churn: 12 releases in three days, the app-server and daemon are both labelled
    experimental, and CLI surface moves between minors (`codex cloud` subcommand in 0.163 is a
    `--cloud` flag at HEAD). The JSON-RPC protocol has an explicit stable/experimental split with
    generated schemas, which is the least-bad thing to depend on.

## Capability checklist

| #   | Capability                       | What is actually going on                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Evidence                                                                                                                                                                                        | Suggestion for ccs                                                                                               |
| --- | -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| 1   | Install and versions             | Rust, Apache-2.0, `github.com/openai/codex`. macOS: `brew install --cask codex`, `npm i -g @openai/codex`, or `curl https://chatgpt.com/codex/install.sh`. Installed 0.163.0; brew cask at 0.175.0; latest stable 0.177.4. Cadence: several stable releases a week plus daily alphas.                                                                                                                                                                                                                                                                  | [src `README.md:16-47`, `Cargo.toml:189`]; [gh releases]; [run `brew info`]                                                                                                                     | Pin a minimum version and probe capabilities at connect time rather than by version string.                      |
| 2   | Launch modes                     | TUI `codex [PROMPT]`; one-shot `codex exec [--json]`; shared detached daemon `codex app-server daemon start`; server `codex app-server --listen stdio://\|unix://\|ws://IP:PORT`; remote TUI `codex --remote <addr>`.                                                                                                                                                                                                                                                                                                                                  | [run]; [src `app-server-transport/src/transport/mod.rs:84-89,103`]                                                                                                                              | Start work with `thread/start` + `turn/start` on the daemon; no pty needed.                                      |
| 3   | Session identity and storage     | Thread id = UUIDv7. Rollout JSONL at `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl`; metadata in `state_5.sqlite` (`threads` table has `cwd`, `title`, `name`, `source`, `archived`, git fields); newer "paginated" history in `thread_history_1.sqlite`; names also in `session_index.jsonl`. Not directory-keyed on disk; cwd is a column.                                                                                                                                                                                              | [src `protocol/src/thread_id.rs:30`, `rollout/src/lib.rs:95-96`, `state/src/sqlite.rs:50-55`]; [run: `~/.codex`, schema]                                                                        | Do not parse files. Use `thread/list` / `thread/read`.                                                           |
| 4   | Listing and live state           | `thread/list` (filters: `cwd`, `sourceKinds`, `archived`, ids; cursor paging), `thread/loaded/list` (ids in memory), `Thread.status` = `notLoaded \| idle \| systemError \| active{activeFlags:[waitingOnApproval, waitingOnUserInput]}`, pushed as `thread/status/changed`. Human view: `codex agents` (TUI only, no JSON). On disk: `app-server-daemon/daemon.pid`, `loaded-threads.json`, `thread-writer-locks/<id>.lock`.                                                                                                                          | [src `protocol/v2/thread.rs:1522-1597,1845-1850,1857-1874`, `common.rs:851,955,2164`, `rollout/src/writer_lock.rs:20`]; [run]                                                                   | Map directly onto ccs list/observe. This is better live state than ccs gets from Claude Code.                    |
| 5   | Resume, continue, fork           | `codex resume [ID\|name] [--last] [--all]`, `codex fork`, `codex exec resume <id> <prompt>`, `codex exec fork` ; RPC `thread/resume`, `thread/fork` (by id or rollout `path`). Pickers filter by cwd unless `--all`. Cross-machine: only via `--remote` to that machine's server or by copying `CODEX_HOME`.                                                                                                                                                                                                                                           | [run]; [src `common.rs:610-621`]                                                                                                                                                                | Use RPC.                                                                                                         |
| 6   | Attach/detach and remote         | Daemon owns the thread; TUI clients come and go. Rejoin replays unfinished items. `thread/unsubscribe` detaches; thread unloads after a delay with no subscribers. Remote: `--remote ws://\|wss://\|unix://` with bearer token env; `codex remote-control` for phone via chatgpt.com. No tmux needed.                                                                                                                                                                                                                                                  | [src `app-server/README.md:57-65`, `request_processors/thread_lifecycle.rs:523`]; [run]                                                                                                         | ccs "attach" for Codex = open a terminal running `codex resume <id>` (it joins the daemon).                      |
| 7   | Peek                             | `thread/read` (metadata), `thread/turns/list`, `thread/items/list` (paged, concurrent reads); subscribing via `thread/resume` replays in-flight items including streamed assistant text and the last 20,000 chars of command output. No screen scrape exists or is needed.                                                                                                                                                                                                                                                                             | [src `common.rs:960-994`, `app-server/README.md:57-65`]                                                                                                                                         | Implement peek as "last N items" from `thread/items/list`.                                                       |
| 8   | Send a message                   | `turn/start` (new turn), `turn/steer` (inject into the running turn, stable), `thread/queue/add` (experimental; durable queue in `queue_1.sqlite`), CLI `codex queue --thread <id\|name> --message <text>`. Also `thread/inject_items` (raw history items) and `thread/shellCommand` (unsandboxed).                                                                                                                                                                                                                                                    | [src `common.rs:697,1018,1198,1211`, `cli/src/queue_cmd.rs:19-39`]; [run `codex queue --help`]                                                                                                  | `codex queue` is a zero-code fallback; RPC for the real thing.                                                   |
| 9   | Stop and interrupt               | `turn/interrupt {threadId, turnId}`; `thread/unsubscribe`; `thread/archive`, `thread/delete`; `thread/backgroundTerminals/terminate`; daemon `stop` with a 0-300 s grace (default 60).                                                                                                                                                                                                                                                                                                                                                                 | [src `common.rs:646,1217,841`, `protocol/v2/turn.rs:376-378`, `app-server-daemon/README.md`]                                                                                                    | Map ccs stop to interrupt + unsubscribe; never kill the shared daemon to stop one session.                       |
| 10  | Programmatic control surface     | app-server JSON-RPC (see detail). `codex exec --json` JSONL (`thread.started`, `turn.started/completed/failed`, `item.started/updated/completed`, `error`). SDKs: `@openai/codex-sdk` (TS, spawns `codex exec --experimental-json`), `openai-codex` (Python, spawns `codex app-server --listen stdio://`). ACP via third-party adapter only. Stability: CLI labels app-server "[experimental]"; protocol splits stable from `experimentalApi`-gated methods and ships JSON Schema/TS generators.                                                       | [src `exec/src/exec_events.rs:14-36`, `sdk/typescript/src/exec.ts:95,203`, `sdk/python/src/openai_codex/client.py:215,256`, `cli/src/main.rs:174,644-647`]                                      | Target the stable subset of app-server; gate experimental methods behind a capability check.                     |
| 11  | Hooks, notifications, events     | Hooks (feature `hooks`, stable): `PreToolUse, PermissionRequest, PostToolUse, PreCompact, PostCompact, SessionStart, SessionEnd, UserPromptSubmit, SubagentStart, SubagentStop, Stop, Interrupt, PreModelRequest, PostModelRequest`; from `hooks.json` in config folders, `config.toml`, or plugins; hooks need persisted trust. Legacy `notify = [argv]` fires `agent-turn-complete` JSON only. Plugins and marketplaces exist.                                                                                                                       | [src `protocol/src/protocol.rs:1811-1825`, `hooks/src/engine/discovery.rs:393-397`, `hooks/src/legacy_notify.rs:17-31`, `config/src/config_toml.rs:258`]                                        | Not needed for state (the event stream covers it); useful only as a fallback when the daemon is bypassed.        |
| 12  | MCP                              | Client: `[mcp_servers.<name>]` in `$CODEX_HOME/config.toml` with `command/args/env/cwd` (stdio) or `url/bearer_token_env_var/http_headers` (streamable HTTP); `codex mcp add\|list\|get\|remove\|login\|logout`. Server: **none** (`mcp-server` subcommand removed).                                                                                                                                                                                                                                                                                   | [src `config/src/mcp_types.rs:689-722`, `cli/src/main.rs:145-235`]; [run]                                                                                                                       | Register ccs with `codex mcp add ccs -- <cmd>`. Do not plan on driving Codex over MCP.                           |
| 13  | Accounts, auth, config isolation | ChatGPT sign-in (browser or `--device-auth`), API key (`codex login --with-api-key`, `CODEX_API_KEY`/`OPENAI_API_KEY`), access token (`CODEX_ACCESS_TOKEN`). Credentials in `$CODEX_HOME/auth.json` or keyring. `CODEX_HOME` isolates everything (must already exist). Profiles: `-p <name>` layers `$CODEX_HOME/<name>.config.toml`. Usage: `account/rateLimits/read`, `account/rateLimits/updated` (primary/secondary windows with `usedPercent`, `resetsAt`, credits, plan). Experimental in-home second login: `accountSession/add\|list\|switch`. | [src `login/src/auth/manager.rs:1070-1072`, `config/src/types.rs:154-164`, `utils/home-dir/src/lib.rs:6-40`, `protocol/v2/account.rs:863-874,951-955`, `app-server/README.md:1177-1227`]; [run] | One `CODEX_HOME` per account, exactly like the per-account Claude config dirs; ccs can show quota natively.      |
| 14  | Worktrees and cwd                | `--worktree` on `codex`, `exec`, `resume`, `fork` creates a managed git worktree under `$CODEX_HOME/worktrees/<4hex>/<repo>` (shared with the desktop app; root configurable via `[desktop] git-worktree-root`), bound to the thread id. Directory trust: `[projects."<path>"] trust_level` in `config.toml`.                                                                                                                                                                                                                                          | [run]; [src `worktree/src/settings.rs:26-44`, `worktree/src/paths.rs:13-40`, `worktree/src/lib.rs:62,168,274,285`, `config/src/config_toml.rs:637`]                                             | Could delegate worktree creation to Codex, but ccs's own worktree layout is harness-neutral; pass `cwd` instead. |
| 15  | Permissions and sandbox          | Sandbox: `read-only \| workspace-write \| danger-full-access` (Seatbelt on macOS). Approval: `on-request \| never` (plus internal `untrusted`, `granular`). `--approve-for-me` routes approvals to an automatic reviewer ("guardian"). Prompts reach a controller as JSON-RPC **requests**: `item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, `item/permissions/requestApproval`, `item/tool/requestUserInput`, `mcpServer/elicitation/request`. `codex exec` rejects all of them.                                           | [run]; [src `protocol/src/protocol.rs:1166-1187`, `common.rs:2012-2044`, `exec/src/lib.rs:2713-2780`]                                                                                           | ccs can surface and answer prompts properly; this is a real capability gain.                                     |
| 16  | Native multi-agent               | Subagents as child threads: v1 tools (spawn, send_input, wait, close_agent, resume_agent; feature `multi_agent`, deprecated, on) and v2 (spawn, send_message, followup_task, list_agents, interrupt_agent, wait; feature `multi_agent_v2`, stable, off). Roles in `[agents.<role>]`, `max_threads`, `max_depth`. A cross-agent **message board** exists but is under development and off.                                                                                                                                                              | [src `core/src/tools/handlers/multi_agents/`, `.../multi_agents_v2/`, `features/src/lib.rs:1876-1886,1936-1939`, `config/src/config_toml.rs:815-837`]                                           | Overlaps "crew" only inside one Codex home. Record as "could delegate to", not a replacement.                    |
| 17  | Models/providers                 | Wire API is OpenAI Responses only. Built-in providers: `openai`, `amazon-bedrock`, `gcp`, `ollama`, `lmstudio`; custom providers via config. No Anthropic Messages support; "claude" appears only in hook compatibility and Claude-Code config import.                                                                                                                                                                                                                                                                                                 | [src `model-provider-info/src/lib.rs:88-95,122-126,771-772`]                                                                                                                                    | Claude models: not natively. Whether Bedrock/GCP routes expose them is [unverified].                             |
| 18  | Risks                            | Very fast churn; app-server and daemon both "experimental"; the daemon auto-updates and restarts itself; one daemon per home shares its launch environment across clients; third-party use of ChatGPT-subscription auth [unverified].                                                                                                                                                                                                                                                                                                                  | [gh]; [src `app-server-daemon/README.md:3-4,20-27`]                                                                                                                                             | See Risks section.                                                                                               |

## Detail and evidence

### A. Architecture: everything is an app-server client

- `codex app-server` help: "[experimental] Run the app server or related tooling"; `--listen`
  accepts `stdio://` (default), `unix://`, `unix://PATH`, `ws://IP:PORT`, `off`; WebSocket auth
  modes `capability-token` and `signed-bearer-token` [run; src
  `app-server-transport/src/transport/mod.rs:84-89,101-104`].
- Subcommands: `daemon` (`bootstrap|start|restart|update|enable-remote-control|
disable-remote-control|stop|version`, each prints one JSON object), `proxy` (relay stdio bytes
  to the control socket), `generate-ts`, `generate-json-schema` [run; src
  `app-server-daemon/README.md:29-44`, `cli/src/app_server_proxy.rs:1-14`].
- Control socket path: `$CODEX_HOME/app-server-control/app-server-control.sock`, mode 0600. It
  speaks **WebSocket over the Unix socket** (HTTP upgrade, optional zstd), not newline JSON; a
  special `/daemon/shutdown` path stops a managed daemon [src `transport/mod.rs:56-73`,
  `transport/unix_socket.rs:33-34,193-245`]. No token on the socket: file permissions are the
  only gate.
- TUI default: auto-start and attach to that daemon when `daemon_auto_start` is on, the
  connection is implicit, and `--no-daemon` is not given; it falls back to an embedded server for
  some launches (certain `-c` overrides, provider sign-in wizards, `CODEX_EXEC_SERVER_URL`,
  WSL drvfs homes) [src `tui/src/startup_orchestration.rs:131-156,666-719`,
  `features/src/lib.rs:1276-1281`, `app-server-daemon/README.md:20-27`]. 0.163 already lists
  `daemon_auto_start stable true` and has `--no-daemon` [run].
- `codex exec` uses an **in-process** app-server, so exec threads are persisted to the same
  store but are not live in the daemon [src `exec/src/lib.rs:27-28`]. At HEAD exec can also target
  an external server [src `exec/src/remote.rs:1-34`]; 0.163 `exec --help` shows no `--remote` [run].
- On this machine: no control socket and `loaded-threads.json` is `[]`, i.e. no daemon running
  now; the large majority of stored threads have `source = exec` [run]. Today's Codex use here is
  almost all `codex exec`, which the daemon would not show as live.

### B. The protocol (the most important row)

JSON-RPC 2.0. Client sends `initialize` with `capabilities` (`experimentalApi`,
`optOutNotificationMethods`, `requiredHumanApproval`, ...); response gives `userAgent`,
`codexHome`, platform [src `app-server-protocol/src/protocol/v1.rs:46-86`]. Methods marked
`#[experimental(...)]` are refused unless `experimentalApi: true`
[src `app-server-protocol/src/experimental_api.rs:1-33`].

Client requests, quoted from `app-server-protocol/src/protocol/common.rs` (line in brackets;
E = experimental):

- Thread lifecycle: `thread/start` [604], `thread/resume` [610], `thread/fork` [616],
  `thread/archive` [635], `thread/delete` [640], `thread/unsubscribe` [646], `thread/name/set`
  [670], `thread/unarchive` [808], `thread/compact/start` [813], `thread/revert` [846].
- Discovery and reading: `thread/list` [851], `thread/loaded/list` [955], `thread/read` [960],
  `thread/turns/list` [971], `thread/items/list` [986], `thread/search` [920],
  `thread/items/read` [996, E], `thread/metadata/list` [981, E].
- Turns: `turn/start` [1198], `turn/steer` [1211], `turn/interrupt` [1217],
  `turn/settings/update` [1205, E], `review/start` [1270].
- Queue (all E): `thread/queue/add` [697], `/list` [703], `/update` [709], `/delete` [715],
  `/reorder` [721], `/start` [727].
- Goals: `thread/goal/set|get|clear` [681-691].
- Side channels: `thread/shellCommand` [818] ("runs unsandboxed with full access",
  `protocol/v2/thread.rs:1304-1310`), `thread/inject_items` [1018],
  `thread/backgroundTerminals/list|terminate|clean` [829-841], `command/exec` [1597],
  `process/spawn` [1623].
- Account: `account/read` [1694], `account/login/start` [1465], `account/logout` [1529],
  `account/rateLimits/read` [1541], `account/usage/read` [1553],
  `accountSession/add|list|switch` [1507-1522, E].
- Remote control: `remoteControl/enable|disable` [1333-1339], `remoteControl/status/read` [1345],
  `remoteControl/pairing/start|status` [1351-1357], `remoteControl/client/list|revoke` [1363-1369].
- Config, MCP, hooks, plugins: `config/read` [1650], `config/value/write` [1675],
  `mcpServerStatus/list` [1422], `mcpServer/tool/call` [1448], `hooks/list` [1039],
  `plugin/list|install|uninstall` [1059,1188,1193], `skills/list` [1029], `model/list` [1276].

Server-to-client **requests** (the controller must answer) [common.rs:2012-2060]:
`item/commandExecution/requestApproval`, `item/fileChange/requestApproval`,
`item/tool/requestUserInput`, `mcpServer/elicitation/request`,
`item/permissions/requestApproval`, `item/tool/call`, `account/chatgptAuthTokens/refresh`,
`attestation/generate`.

Notifications [common.rs:2162-2286], the ones ccs would use: `thread/started`,
`thread/status/changed`, `thread/closed`, `thread/name/updated`, `thread/queue/changed`,
`thread/tokenUsage/updated`, `turn/started`, `turn/completed`, `turn/plan/updated`,
`turn/diff/updated`, `item/started`, `item/completed`, `item/agentMessage/delta`,
`item/commandExecution/outputDelta`, `serverRequest/resolved`, `hook/started`, `hook/completed`,
`account/updated`, `account/rateLimits/updated`, `remoteControl/status/changed`, `error`,
`warning`.

Multi-client:

- A thread entry holds `subscriptions: HashMap<ConnectionId, ThreadSubscription>` with states
  `Owned | Observed | Unsubscribed` [src `app-server/src/thread_state.rs:574-586`].
- Thread-scoped requests and notifications are sent to all subscribed connection ids; resolution
  is broadcast as `serverRequest/resolved {threadId, requestId}`
  [src `app-server/src/outgoing_message.rs:241-252,274-308`, `protocol/v2/notification.rs:74-77`].
- "After a successful `thread/resume`, app-server sends the reconnecting client an `item/started`
  for each unfinished item in the current turn ... include streamed assistant text and the latest
  20,000 characters of command output. Replay is best effort."
  [src `app-server/README.md:57-65`].
- Across processes (daemon vs a separate `codex exec resume` on the same thread), a per-thread
  file lock in `$CODEX_HOME/thread-writer-locks/` enforces one writer; a second writer gets
  `WouldBlock` [src `rollout/src/writer_lock.rs:1-3,20,45-46`].

Stability: the CLI help marks `app-server` and `remote-control` "[experimental]"
[src `cli/src/main.rs:174,177`; run]; the daemon README says its "lifecycle contract may change"
[src `app-server-daemon/README.md:3-4`]. Against that, the protocol crate keeps separate stable
and experimental schemas per method (`stable_schema` / `experimental_schema`,
`common.rs:976-978`) with generated JSON Schema and TypeScript checked in under
`app-server-protocol/schema/` [src]. Any published compatibility promise is [unverified].

### C. `codex exec`

- Flags (0.163): `--json`, `-o/--output-last-message`, `--output-schema`, `--ephemeral`,
  `--skip-git-repo-check`, `--ignore-user-config`, `--ignore-rules`, `-C`, `--worktree`,
  `--add-dir`, `-s`, `--approve-for-me`, `-m`, `-p`; subcommands `resume`, `fork`, `review` [run].
- `codex exec resume [SESSION_ID|name] [PROMPT] [--last] [--all]`; prompt `-` reads stdin [run].
- JSONL events: `thread.started` (carries the thread id), `turn.started`, `turn.completed`,
  `turn.failed`, `item.started`, `item.updated`, `item.completed`, `error`; item kinds
  `AgentMessage, Reasoning, CommandExecution, FileChange, McpToolCall, CollabToolCall, WebSearch,
TodoList, Error` [src `exec/src/exec_events.rs:14-36,120-154`].
- No interactivity: approval and user-input requests are rejected
  [src `exec/src/lib.rs:2658-2780`]. No way to steer or message a running exec from outside.

### D. SDKs, desktop app, cloud

- TypeScript `@openai/codex-sdk`: "wraps the `codex` CLI ... spawns the CLI and exchanges JSONL
  events over stdin/stdout"; runs `exec --experimental-json` [src `sdk/typescript/README.md:5`,
  `sdk/typescript/src/exec.ts:95,203`].
- Python `openai-codex` (plus `openai-codex-cli-bin`, a pinned CLI wheel): "Synchronous typed
  JSON-RPC client for `codex app-server` over stdio"; exposes `thread_start/resume/list/read/fork`,
  `turn_start/steer/interrupt`, sync and async [src `sdk/python/src/openai_codex/client.py:215,256,
478-708`, `sdk/python/pyproject.toml:6`]. It spawns its **own** stdio server; I found no option
  to attach to the shared daemon socket, so it cannot see TUI-owned live threads.
- Desktop app: `codex app [PATH]` launches or installs it [run]. It shares `CODEX_HOME` state
  (worktree root, `.codex-global-state.json`, `ipc/ipc.sock` on this machine) and the daemon
  README names "the desktop and mobile apps" as daemon clients [run; src
  `app-server-daemon/README.md:6-9`, `worktree/src/settings.rs:26-27`].
- Cloud: 0.163 has `codex cloud exec|status|list|apply|diff` [run]; HEAD drops the subcommand for
  a `--cloud` / `--env <ENV_ID>` flag on interactive, agents, resume and exec
  [src `utils/cli/src/cloud_options.rs:7-14`, `cli/src/main.rs:1081-1090`].

### E. Storage (for reference; not for parsing)

`~/.codex` on this machine [run]: `sessions/2026/MM/DD/rollout-<ts>-<uuid>.jsonl`,
`state_5.sqlite`, `thread_history_1.sqlite`, `queue_1.sqlite`, `goals_1.sqlite`,
`memories_1.sqlite`, `logs_2.sqlite`, `session_index.jsonl` (`{id, thread_name, updated_at}`),
`history.jsonl`, `config.toml`, `app-server-daemon/`, `app-server-control/`,
`thread-writer-locks/`, `shell_snapshots/`, `plugins/`, `skills/`. SQLite can be moved with
`sqlite_home` / `CODEX_SQLITE_HOME` [src `config/src/config_toml.rs:392-393`]. The store is
mid-migration from JSONL ("legacy") to "paginated" history (`codex migrate-rollouts`,
`ThreadHistoryMode`) [run; src `app-server-protocol/src/protocol/v2/thread_data.rs:79-83`], which is
the reason not to read files directly.

### F. Other tools checked

- `codex agents`: "Browse all agent sessions on the shared local app-server daemon"; a TUI, no
  JSON output [run; src `cli/src/main.rs:1160-1190`].
- `codex queue --thread <uuid|name> --message <text>` (+ `--remote`); HEAD adds `--resume` to wake
  the thread after queueing [run; src `cli/src/queue_cmd.rs:19-39`].
- `codex archive|unarchive|delete <session>` [run].
- External-agent import: `externalAgentConfig/detect|import` can import Claude Code config and
  sessions into Codex [src `common.rs:1655-1670`, `external-agent-migration/src/`]. Not relevant to
  control, but shows the vendor expects users to run both.

## What ccs would need to build

1. **A Codex driver that is a JSON-RPC client**, not a pty wrapper: WebSocket-over-Unix-socket to
   `$CODEX_HOME/app-server-control/app-server-control.sock`, `initialize`, then the calls below.
   Ensure the daemon is up with `codex app-server daemon start` (JSON on stdout).
2. **Operation mapping** (ccs verb to Codex):
   1. list = `thread/list` (+ `cwd` filter) joined with `thread/loaded/list` and `status`.
   2. new = `thread/start {cwd, ...}` then `turn/start`.
   3. resume = `thread/resume`.
   4. peek = `thread/items/list` / `thread/turns/list` (no subscription needed).
   5. send = `turn/steer` if a turn is active, else `turn/start`; `thread/queue/add` when queueing
      is wanted and `experimentalApi` is acceptable.
   6. stop = `turn/interrupt`, then `thread/unsubscribe`.
   7. blocked-on-permission = `status.activeFlags` contains `waitingOnApproval`; answer by replying
      to the pending `item/*/requestApproval` request.
   8. attach (human) = open a terminal on `codex resume <id>`; tmux only if ccs wants to own that
      terminal.
   9. accounts/quota = one driver instance per `CODEX_HOME`; `account/read`,
      `account/rateLimits/read`.
3. **A harness abstraction in ccs** whose Codex implementation is event-driven (subscribe and
   cache `thread/status/changed`) while the Claude Code one stays process/pty based. The registry
   (`sessions.json`) needs a harness field and, for Codex, stores `(codex_home, thread_id)` rather
   than a pid.
4. **Decide what to do about `codex exec`** runs: they are not in the daemon. Either start
   headless work through the daemon instead (then it is listable, steerable and stoppable), or
   treat exec runs as opaque one-shots found only in `thread/list` history.
5. **Capability probing and version floor**: call `initialize`, try the stable subset, and degrade
   when a method is missing; the daemon may be a different version from the CLI on `PATH`
   (it auto-updates from its own package dir [src `app-server-daemon/README.md:46-57,96-104`]).
6. **Register the ccs MCP server in Codex** (`codex mcp add`) per `CODEX_HOME` so Codex sessions
   can call ccs tools.
7. A **live spike** before design is fixed (see open questions 1-3).

## What this could replace or own in ccs

| #   | ccs concern                                           | Could delegate to Codex                                                           | Keep in ccs because                                                                                                                             |
| --- | ----------------------------------------------------- | --------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Process-per-conversation supervision, keepalive, heal | Yes: the daemon owns threads, recovery (`loaded-threads.json`) and shutdown grace | Other harnesses have no daemon; ccs still supervises the daemon itself per account                                                              |
| 2   | Session registry and listing                          | Yes: `thread/list`, names, cwd index, archive                                     | ccs needs one cross-harness, cross-account list                                                                                                 |
| 3   | Live state (idle/busy/blocked)                        | Yes, natively and more precisely than screen heuristics                           | Normalise into ccs's state model                                                                                                                |
| 4   | Peek                                                  | Yes: structured items instead of a screen                                         | Rendering stays in ccs                                                                                                                          |
| 5   | Send message / steer / queue                          | Yes: `turn/steer`, `thread/queue/*`, `codex queue`                                | Same verb must work for other harnesses                                                                                                         |
| 6   | Permission prompts to a controller                    | Yes: real request/response                                                        | New capability for ccs; other harnesses may not have it                                                                                         |
| 7   | Phone/remote access                                   | Partly: `codex remote-control` (ChatGPT login only, relayed by OpenAI)            | ccs's own launcher path is harness-neutral and works for API-key homes                                                                          |
| 8   | Worktree per session                                  | Partly: `--worktree`                                                              | ccs layout should be the same for every harness                                                                                                 |
| 9   | Multi-agent "crew"                                    | Partly: subagent threads inside one home; message board not ready                 | Cross-harness and cross-account messaging is ccs's value                                                                                        |
| 10  | Account switching                                     | Partly: `CODEX_HOME` per account; experimental `accountSession/*`                 | ccs already models per-account shims                                                                                                            |
| 11  | A cross-harness protocol                              | ACP via `agentclientprotocol/codex-acp`                                           | Compare in the ACP stream: the adapter starts its own app-server, so like the Python SDK it likely cannot see daemon-owned threads [unverified] |

Not a replacement for ccs as a whole: everything above stops at one harness and one `CODEX_HOME`.

## Risks

1. **Churn.** 0.176.1, 0.177.0, 0.177.1, 0.177.3, 0.177.4 shipped between 2026-12-11 and
   2026-12-12, with 0.178 alphas alongside [gh]. `codex mcp-server` is already absent in
   0.163, and the `codex cloud` subcommand that 0.163 has is gone at HEAD.
2. **Experimental labels** on exactly the pieces ccs would depend on (app-server, daemon,
   remote-control, queue methods).
3. **Daemon behaviour that surprises a supervisor**: it auto-updates and restarts, interrupting
   work; it serves every client with the environment it was started in ("per-client environment
   isolation is not provided") [src `app-server-daemon/README.md:20-23,46-75`]. A ccs-launched
   session cannot have per-session env vars through the shared daemon.
4. **Socket trust.** Anything running as the user can drive every thread, run
   `thread/shellCommand` unsandboxed and read history through the control socket. Fine for a
   local tool, but ccs must not proxy that socket to anything remote without its own auth.
5. **Subscription auth through a third-party controller**: ccs would drive the official binary
   and daemon, not call the backend itself, but whether OpenAI's terms restrict automating a
   ChatGPT-plan login this way is [unverified].
6. **Two live states for Codex**: daemon threads (fully controllable) versus `codex exec` and
   `--no-daemon` runs (opaque). ccs must present that honestly.

## Open questions

1. Live check: does a second connection that calls `thread/resume` on a TUI-owned running thread
   receive deltas and approval requests, and can it `turn/steer` / `turn/interrupt`? Source says
   yes; nobody has run it here.
2. Does `turn/steer` require the caller to be subscribed, and does `thread/items/list` on a
   running thread include the in-flight turn?
3. Which TUI launches silently fall back to an embedded server (and so vanish from the daemon)?
   The exclusion list in `tui/src/startup_orchestration.rs` is long; ccs would want to launch in a
   way that never hits it.
4. Official docs: published stability/compatibility statement for app-server, and terms on
   subscription use by third-party tools. Needs a website pass (not done in this stream).
5. Should ccs talk to the socket directly (WebSocket client in Python) or shell out to
   `codex app-server proxy` and speak WebSocket over its stdio? Direct is simpler; proxy avoids
   re-implementing socket discovery.
6. Is the brew cask (0.175.0) or the standalone installer the supported install for the daemon's
   self-update path? The daemon README assumes the standalone layout under
   `$CODEX_HOME/packages/`.
7. Do Bedrock/GCP providers expose Claude models through the Responses wire API?
