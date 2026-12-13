# 03: opencode

Checked 2026-12-13 against `github.com/anomalyco/opencode` (the former `sst/opencode`; the GitHub
API redirects the old name), branch `dev`, commit `5cdb2b72ee70469db8eeab216d174b0fb5ff99ff`,
`@opencode/cli` version 2.5.1. Clone: `~/code/open-source/opencode`. Nothing was installed or run:
every claim is from source or from the docs source in the same repo.

Evidence marks: **[src]** = `path:line` in that commit. **[doc]** = the opencode.ai docs page, read
from its source in the repo (`services/site/src/docs/content/<slug>.mdx` is published at
`opencode.ai/docs/<slug>`; I did not fetch the live site, so the URL mapping is by the repo's own
navigation file, `services/site/src/docs/lib/navigation.ts`). **[unverified]** = not confirmed.

## Summary

1. opencode is now **OpenCode 2**, a rewrite with a deliberately broken server API, plugin API and
   client config. Most of what is written about opencode (v1: `opencode web`, `opencode attach`,
   `/event` + `/global/event`, `prompt_async`, share links, `@opencode-ai/sdk`, the GitHub agent,
   JSON-file storage) is gone or renamed. V1 still gets releases (v1.19.6, 2026-11-17).
2. It is **client/server by default**: one shared background server per user ("the service") owns
   every session, in every directory and worktree, and all clients (TUI, `run`, web UI, desktop,
   phone) are HTTP clients of it. This is the closest thing to ccs's daemon in any harness.
3. The control surface is an **HTTP API with an OpenAPI spec (173 paths), one SSE event stream
   (`GET /api/event`, about 100 event types) and a generated TypeScript client** (`@opencode/client`).
   It covers every ccs verb: list, create, prompt (with `steer` or `queue` delivery), interrupt,
   fork, move, wait, read messages, list and answer permission prompts, read a terminal screen.
4. Live state is first-class: `GET /api/session/active`, `session.status` (`idle|busy|retry`),
   `session.execution.*`, `permission.asked` / `permission.replied`, pending `form`s.
5. Storage is **one SQLite database** (`~/.local/share/opencode/opencode.db`); sessions are rows
   keyed by a project id derived from the git remote, not by cwd.
6. Native remote access exists: web UI served by the same server, `opencode pair` (one-time link +
   QR), `opencode pair --remote` (OpenTunnel relay), a desktop app, phone push notifications.
7. Native worktrees (`run --worktree`, `/api/worktree`, `session.move`), background subagents as
   child sessions, automations and background jobs overlap ccs's worktree and "crew" work.
8. **Claude under a subscription works only through "Claude Agent"**: opencode drives the user's own
   installed `claude` through Anthropic's Claude Agent SDK, with `CLAUDE_CONFIG_DIR` per account and
   built-in rotation across several config dirs. There is no Anthropic OAuth in opencode itself.
9. Fit for ccs: do not wrap opencode in tmux. An adapter should be a thin HTTP client of the
   service; opencode could own most of the "session supervisor" role for its own sessions.
10. Main risks: very fast churn (near-daily releases, API titled "Experimental", much of the useful
    surface under `/api/experimental/`), no Python client, and one shared server means one set of
    credentials and one active account per provider unless ccs runs isolated servers.

## Checklist

| #   | Capability               | What is actually going on                                                                                                                                                                                                                                                                                                     | Suggestion for ccs                                                                                      |
| --- | ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| 1   | Install and versions     | `curl -fsSL https://opencode.ai/v2/install \| bash` (to `~/.opencode/bin`), `npm i -g @opencode/cli`, `brew install anomalyco/tap/opencode-v2`, `brew install opencode`. v2.5.1 (2026-12-09). MIT. TypeScript on Bun, plus Rust (desktop, a preview native CLI, a pty daemon). 14 v-tagged releases in the last 5 weeks.      | Pin a minimum version and read `GET /api/info` `version` at connect.                                    |
| 2   | Launch modes             | TUI `opencode [dir]`; minimal UI `opencode mini`; one-shot `opencode run`; background service (auto-started, `opencode service start/stop/status`); foreground server `opencode serve [--hostname --port --cors]`; `serve --stdio`; `opencode acp`.                                                                           | Use the service (default) or a ccs-owned `opencode serve`.                                              |
| 3   | Identity and storage     | `ses_` + 26 chars (time-ordered, descending). SQLite `opencode.db` under `$XDG_DATA_HOME/opencode`. Table `session_v2` with `project_id`, `directory`, `parent_id`, `title`. Project id = hash of the git remote URL, else root commit, else directory. Caller may choose the session id.                                     | Read through the API, not the DB. Map project by directory.                                             |
| 4   | Listing and live state   | `opencode session list --format json`; `GET /api/session` (filters: directory, project, parentID, archived, search); `GET /api/session/active`; events `session.status`, `session.execution.*`, `permission.asked`; `GET /api/permission/request`; registry file `~/.local/state/opencode/service.json` (url, pid, password). | Direct mapping to ccs's list and state columns. Best of any harness.                                    |
| 5   | Resume, continue, fork   | `-c/--continue`, `-s/--session <id>` (creates it if missing), `--fork` on `run` and `mini`; `POST /api/session/{id}/fork` (optional `before` message); `session export` / `session import` (JSON, file or URL) for other machines; `POST /api/session/{id}/move` to another directory.                                        | Delegate.                                                                                               |
| 6   | Attach/detach and remote | Sessions live in the server, so every client is an attach; quit the TUI and reopen with `opencode -s <id>`. `opencode --server <url>` attaches to any server. Web UI at the server URL, `opencode pair`, `pair --remote`, desktop app, phone push. No tmux needed.                                                            | Could delegate remote access for opencode sessions; ccs still needs its own for other harnesses.        |
| 7   | Peek                     | `GET /api/session/{id}/message?order=desc&limit=N`; `GET /api/experimental/session/{id}/log?follow=true` (durable SSE log with sequence numbers); `GET /api/experimental/session/{id}/terminal/read?lines=N` for a session's pty screen. No TUI screen scrape needed.                                                         | Peek = last N messages. Structured, better than a pty tail.                                             |
| 8   | Send a message           | `POST /api/session/{id}/prompt` `{text, delivery: "steer"\|"queue", resume}`; returns when queued. Inbox list/cancel/update. `POST .../synthetic` for non-user messages. `opencode run -s <id> "msg"` from a shell.                                                                                                           | Direct mapping, including mid-turn steering and queueing.                                               |
| 9   | Stop and interrupt       | `POST /api/session/{id}/interrupt[?resume=true]`; `DELETE /api/session/{id}`; `POST /api/experimental/job/{id}/cancel`; `opencode service stop`. There is no per-session process to kill (except Claude Agent's `claude` child).                                                                                              | "Stop" means interrupt; "kill" has no meaning per session.                                              |
| 10  | Programmatic control     | HTTP + OpenAPI (`packages/protocol/openapi.json`), SSE `GET /api/event`, `@opencode/client` (TS, Promise and Effect), `@opencode/sdk` (in-process host), `opencode api <operationId>` (CLI passthrough), ACP over stdio, `run --format json` (NDJSON). No stability promise.                                                  | Build the adapter on HTTP + SSE. See "Control surface" below.                                           |
| 11  | Hooks and events         | Server plugins (`Plugin.define`), hooks on session (`prompt`, `context`, `compaction`, `model.request`, `http.request`, `retry`, `fork`...), permission (`evaluate`), tool (`execute.before/after`), shell, push; plugin RPC; plugin event subscription. No shell-command "notify" hook.                                      | Prefer the SSE stream from outside; a plugin only if ccs must veto or rewrite.                          |
| 12  | MCP                      | Client: yes. `opencode.json(c)` `mcp.servers.<name>` (`type: local\|remote`), `opencode mcp add/list/auth/logout`, global or project. Server: **none**: opencode cannot be an MCP server.                                                                                                                                     | Register ccs's MCP server with `opencode mcp add ccs --global -- <cmd>`.                                |
| 13  | Accounts and isolation   | Credentials in the SQLite `credential` table (several per integration, one `active`); `opencode auth login/logout/switch/list/export/import`. Isolation by `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CONFIG_HOME`, `OPENCODE_CONFIG_DIR`, `OPENCODE_DB`. Quota visibility only for OpenCode Go / Console.                       | One isolated server per account profile if ccs needs side-by-side accounts.                             |
| 14  | Worktrees and cwd        | Native: `opencode run --worktree [name]`, `/api/worktree` (list, create, remove, refresh), `worktree.directory` config, agent tools `worktree_create/list/remove`, `session.move`. No directory-trust prompt found.                                                                                                           | Could delegate; ccs's own worktree-per-session is still needed for other harnesses.                     |
| 15  | Permissions and sandbox  | Ordered rules `{action, resource, effect: allow\|deny\|ask}`; default `ask`; `--auto` approves all not denied. **No OS sandbox.** Prompts are events + `GET /api/permission/request` + `POST .../permission/{id}/reply` `{decision: once\|always\|reject}`.                                                                   | ccs can show and answer prompts remotely. This is the row other harnesses lack.                         |
| 16  | Multi-agent              | `subagent` tool: child sessions (`parentID`), always background, parent gets a `<subagent>` message on idle; background jobs API; automations (scheduled runs); remote "machines". No peer-to-peer session messaging tool for agents.                                                                                         | Overlaps crew for parent/child only; cross-session messaging would be ccs calling `prompt`/`synthetic`. |
| 17  | Models and providers     | Around 40 provider plugins (OpenAI incl. ChatGPT plan sign-in, Bedrock, Vertex, Copilot, OpenRouter, Ollama, OpenCode Go...). Claude: `anthropic/*` with an API key, or `claude-agent/*` using the Claude Code login.                                                                                                         | Record provider/model per session from `Session.Info.model`.                                            |
| 18  | Risks                    | V2 broke the V1 API outright; OpenAPI title says "Experimental"; wait, log, terminal read, jobs, usage, push and machines are all under `/api/experimental/`. Claude Agent's ToS standing is an open question in opencode's own spec.                                                                                         | Version-gate; keep the adapter small; contract-test against a pinned release.                           |

## Detail

### 1. Install and versions

- Repo is `anomalyco/opencode`, default branch `dev`, MIT, not archived; `sst/opencode` resolves to
  it. [run: `gh api repos/sst/opencode`]
- Install commands. [src `README.md:47-60`]: `curl -fsSL https://opencode.ai/v2/install | bash`,
  `npm i -g @opencode/cli@latest`, `brew install anomalyco/tap/opencode-v2` ("recommended, always up
  to date"), `brew install opencode` ("updated less"), `mise use -g opencode`,
  `nix run github:anomalyco/opencode`. Install script target is `$HOME/.opencode/bin`.
- Package name changed from `opencode-ai` to `@opencode/cli`; bin names `opencode` and `opencode2`.
  [src `packages/cli/package.json:3-9`]
- V1 and V2 share the `opencode` command and the same config locations and are not installed side by
  side by default. [doc `migrate-v1`]
- Cadence: v2.2.7 (2026-11-10) to v2.5.1 (2026-12-09) is 13 releases in 30 days; v1.19.6 shipped
  2026-11-17. A Rust CLI (`cli-rs-v0.1.0-preview.6`, 2026-12-11, binary `opencode-native`, "does not
  ship yet") and `process-daemon` are released separately. [run: `gh api .../releases`;
  src `packages/cli-rs/README.md:3-4`]
- Languages: Rust 50 MB, TypeScript 41 MB (the Rust is mostly the desktop app and the preview CLI;
  the server is TypeScript). [run: `gh api .../languages`]
- **crush**: the old Go project `opencode-ai/opencode` is archived (last push 2025-09-18) and
  continues as `charmbracelet/crush` ("Glamourous agentic coding for all"), which tagged v1.0.0 on
  2026-12-10 and is active. It is a separate TUI agent with no relation to this codebase; its
  licence shows as "Other" on GitHub. It was not inspected further. [run: `gh api`]

### 2. Launch modes

All from the CLI spec, `packages/cli/src/commands/commands.ts`:

- `opencode [directory] [-c] [-s <id>] [-p <prompt>] [--auto]`: TUI. [src `:73-96`]
- `opencode mini`: minimal interactive UI, with `--fork`, `--model`, `--agent`, `--replay`.
  [src `:373-409`]
- `opencode run [message..]`: one-shot. Flags `-c`, `-s`, `--fork`, `-w/--worktree [name]`,
  `-m provider/model#variant`, `--agent`, `--format default|json`, `-f/--file`, `--title`,
  `--archived`, `--thinking`, `--auto`. Reads piped stdin. [src `:410-462`;
  `packages/cli/src/run/run.ts:59-78`]
- `opencode serve [--hostname] [--port] [--cors] [--service] [--stdio]`: "Start the v2 API and web
  server". `--stdio` prints `{"url": ...}` as JSON and exits when stdin closes, which suits a parent
  process that owns the server. [src `:635-650`; `packages/cli/src/server-process.ts:226-233`]
- `opencode service start|restart|status|stop|get|set|unset`: the background server. [src `:517-556`]
- Global flags on server-backed commands: `--standalone` ("Run with a private server instead of the
  background service") and `--server <url>` ("Connect to a server URL instead of the background
  service"). [src `:15-29`]
- `opencode acp`, `opencode api`, `opencode pair`, `opencode machine`, `opencode auth`,
  `opencode mcp`, `opencode plugin`, `opencode models`, `opencode stats`, `opencode reload`,
  `opencode debug`, `opencode upgrade`, `opencode uninstall`. [src `:97-634`]
- **Removed since V1** (searched the spec for each): `web`, `attach`, `agent`, `github`, top-level
  `export`/`import` (now `session export|import`), `run --attach` (now the global `--server`).
  `rg 'Spec.make\("(github|attach|web|agent)"'` finds nothing.

### 3. Session identity and storage

- Session id: `"ses_" + descending()`, 26 chars after the prefix: 12 hex of inverted
  timestamp+counter, then 14 random base62. [src `packages/schema/src/session-id.ts:5-10`,
  `packages/schema/src/identifier.ts:3-31`]
- `POST /api/session` accepts an optional `id`, `parentID`, `title`, `agent`, `model`, `location`,
  `metadata`, `permissions`. `-s <id>` on the CLI is "Session ID to continue, or to create if it
  does not exist". So ccs can mint the id before launch. [src `packages/protocol/openapi.json`
  `session.create`; `commands.ts:86-90`]
- Storage is SQLite via drizzle. File name `opencode.db` on the release channels, else
  `opencode-<channel>.db`; `OPENCODE_DB` overrides (`:memory:` allowed). Directory is
  `$XDG_DATA_HOME/opencode` or `~/.local/share/opencode`. [src `packages/cli/src/database-path.ts:4-13`,
  `packages/util/src/global-roots.ts:5-18`]
- Table `session_v2`: `id`, `project_id`, `workspace_id`, `parent_id`, `fork_session_id`,
  `directory`, `path`, `title`, `cost`, token counters, `agent`, `model`, `time_busy`, `time_idle`,
  `time_viewed`, `idle_outcome`, `time_archived`. A `share_url` column survives but nothing in V2
  writes it. [src `packages/core/src/session/sql.ts:30-86`]
- `Session.Info` on the wire: `id, parentID, fork, projectID, agent, model, cost, tokens,
outcome (succeeded|failed|interrupted), time{created,updated,busy,idle,viewed,archived}, title,
location, subpath, metadata, permissions, revert`. [src `packages/schema/src/session.ts:33-63`]
- Project identity: hash of the normalized `origin` remote URL (`git-remote:<host>/<path>`), else an
  id cached in `<git common dir>/opencode`, else the first root commit, else a directory id. All
  worktrees of one repo are one project. Project id `global` exists for non-project state.
  [src `packages/core/src/project.ts:326-398`, `packages/core/src/git.ts:286-298`,
  `packages/schema/src/project-id.ts:4-8`]
- Titles are generated by a built-in `title` agent and can be set with `PATCH /api/session/{id}`
  or `run --title`. [doc `migrate-v1` ("`small_model` becomes ... the built-in `title` agent");
  src `openapi.json` `session.update`]
- V1 JSON-file sessions are migrated into the database. [src
  `packages/core/src/database/v1-migration.bun.ts`; `GET /api/experimental/migration/v1`]

### 4. Listing and live state

- CLI: `opencode session list [-n N] [--format table|json]` lists top-level sessions of the current
  project. JSON fields: `id, title, updated, created, projectId, directory`. No state column.
  [src `packages/cli/src/commands/handlers/session/list.ts:20-45`]
- API: `GET /api/session` with `limit, order, search, parentID (or "null" for roots), archived,
directory, project, subpath, cursor`. Not location-scoped: one call lists every project.
  [src `packages/schema/src/session.ts:76-108`]
- `GET /api/session/active`: "List the sessions whose agent is running right now in this server
  process. Sessions missing from the result are idle." Returns `{data: {<sessionID>: {type:
"running"}}}`. [src `packages/protocol/src/groups/session.ts:45-47,266-275`]
- Status event: `session.status` with `status` = `{type:"idle"}` | `{type:"busy"}` |
  `{type:"retry", attempt, message, next, action?}`. `session.idle` is marked deprecated.
  [src `packages/schema/src/session-status-event.ts:9-49`]
- Execution events (durable): `session.execution.started|succeeded|failed|interrupted`, the last
  with `reason: user|shutdown|superseded|inactivity`.
  [src `packages/schema/src/session-event.ts:245-263`]
- Blocked on a permission: event `permission.asked` (fields `id, sessionID, action, resources,
save, metadata, source, message`), cleared by `permission.replied`. Pull form:
  `GET /api/permission/request?location[directory]=...` and
  `GET /api/session/{id}/permission`. [src `packages/schema/src/permission.ts:25-54`,
  `packages/protocol/src/groups/permission.ts:29`]
- Blocked on a question: `form.created|replied|cancelled`, `GET /api/form`,
  `GET /api/session/{id}/form`. [src event list in `openapi.json` `event.subscribe`]
- "Needs attention" is modelled: `time.viewed` vs `time.idle`, `POST /api/session/{id}/view`,
  event `session.viewed`. [src `openapi.json` `session.view`]
- Live-process registry: the service writes `service.json` (or `service-<channel>.json`) under
  `$XDG_STATE_HOME/opencode` with `{id, version, url, pid, password}`, mode 0600. Clients discover
  the server from it. It contains the server password: list it, never print it.
  [src `packages/cli/src/services/service-config.ts:51-54,123`,
  `packages/client/src/effect/service.ts:142-148`]
- There is one server process for all sessions, so there is no per-session pid.

### 5. Resume, continue, fork

- Flags `-c`, `-s`, `--fork` as in section 2. `--fork requires --continue or --session`.
  [src `packages/cli/src/run/run.ts:60`]
- `POST /api/session/{id}/fork` `{before?: messageID}`: "Create a child session with this session's
  history before a message. Omit before to copy the full history." [src `openapi.json`]
- Other directory: `POST /api/session/{id}/move` `{directory, delivery}`; the agent also has
  `opencode_session_move`. ACP load/resume requires the session's own directory or another
  directory of the same project. [doc `tools` "Sessions"; doc `cli/acp` "Sessions"]
- Other machine: `opencode session export <id> [--sanitize]` then
  `opencode session import <file|url> [--directory]`. Or point a client at the other machine's
  server with `--server`. [src `commands.ts:497-515`]
- Undo: `revert/stage`, `revert/commit`, `DELETE revert`. [src `openapi.json`]

### 6. Attach/detach and remote access

- "By default, OpenCode discovers or starts one shared background server for your user account.
  Every local OpenCode client connects to that server, which owns sessions, configuration,
  integrations, permissions, and tool execution." [doc `cli` "Background service"]
- Therefore detach = close the client; re-attach = `opencode -s <id>` or pick it in the TUI session
  list (Ctrl+X L; Ctrl+A toggles all projects). Several clients can watch one session; the event
  stream is global across locations. [doc `cli/tui` "Sessions"; src
  `specs/v2/event-stream-architecture.md` "The global cross-location event stream is intentional"]
- That a turn keeps running after the TUI exits is **[unverified]** by experiment. It follows from
  the design (execution is in the server; `opencode run` has to interrupt explicitly on SIGINT,
  `packages/cli/src/run/noninteractive.ts:258-272`), but confirm on an installed copy.
- The service's default address is `127.0.0.1:49374` (`0xc0de`); the password is generated once and
  kept in `~/.config/opencode/service.json`. `opencode service set hostname|port|password|cors|env`.
  [src `service-config.ts:56-70,216-226`; doc `cli/web`]
- Web UI: "served from the same server that powers the TUI. It's available by default and
  password-protected." `opencode pair` prints one-time links (5 minutes, single use) and a QR code;
  a paired browser gets a cookie valid 400 days, revoked by changing the password.
  [doc `cli/web`; src `packages/server/src/auth.ts:16-59`]
- Remote: `opencode pair --remote` exposes the server through an OpenTunnel relay
  (`opentunnel.xyz`, or self-hosted via `OPENTUNNEL_API`), "end-to-end encrypted, and access
  requires your server password", with a consent prompt on first use. [doc `cli/web` "Remote access"]
- Desktop app: `brew install --cask opencode-desktop`; a Rust rewrite ("Rune") is in
  `packages/desktop`. [src `README.md:66-83`, `packages/desktop/README.md`]
- Phone: the docs say "Scanning the QR code from the OpenCode app ... connects the app", and the
  server has push endpoints ("Register a phone", per-session "bell") with a documented push
  message format for "anyone writing a phone client". Whether a first-party phone app is publicly
  shipped is **[unverified]**. [doc `cli/web`; src `specs/v2/push.md:1-12`,
  `openapi.json` `experimental.push.*`]
- Remote machines: `opencode machine add|list|remove|update` and `/api/experimental/machine/*`
  ("Add a machine and print a one-time join string", workers, port forwards). Not explored.
  [src `commands.ts:561-611`]
- Server auth: HTTP Basic, username fixed to `opencode`, password from `OPENCODE_PASSWORD`
  (`OPENCODE_SERVER_PASSWORD` still accepted; `OPENCODE_SERVER_USERNAME` dropped). `opencode serve`
  without the variable "generates a new password on every start" and prints it.
  [doc `migrate-v1` "Server authentication"; src `packages/cli/src/env.ts:10-11`,
  `packages/server/src/auth.ts:20-49`]
- mDNS: none in V2. `rg -i 'mdns|bonjour'` over `cli/src core/src server/src protocol/src
schema/src` returns nothing.
- Share links: none in V2. No `share` operation in the OpenAPI spec; `share` only appears in the
  V1 migration, keybind names and the dead `share_url` column. The V1 share service is listed as
  "Deprecated: opncd.ai and api.opencode.ai". [src `services/README.md:9`]

### 7. Peek

- `GET /api/session/{id}/message` with `limit`, `order`, `cursor`, `type` (one of
  `agent-switched, model-switched, location-switched, user, synthetic, system, skill, shell,
assistant, compaction, idle`). [src `openapi.json` `session.message.list`]
- `GET /api/experimental/session/{id}/log?after=<seq>&follow=true`: "Experimental durable session
  event log. Reads events after an exclusive aggregate sequence and continues with live events."
  This is the replayable stream; `/api/event` is live-only.
- `GET /api/experimental/session/{id}/terminal/read?lines=N`: "Read the last physical rows without
  changing selection or taking control", for a session's persistent pty (the agent's terminal, not
  the TUI). [src `openapi.json` `experimental.persistentPty.read`]
- `GET /api/session/{id}/context`, `/diff`, and `GET /api/shell/{id}/output` for the rest.
- From a shell: `opencode api session.message.list --param sessionID=ses_...` (the `api` command
  takes "OpenAPI operation ID, or an HTTP method followed by a path"). [src `commands.ts:106-121`]

### 8. Send a message into a running session

- `POST /api/session/{id}/prompt`, body `{id?, text, files?, agents?, skills?, metadata?,
delivery?, resume?}`. "Send a user message and start the agent unless resume is false. Returns
  once the message is queued, not when the agent finishes: wait with POST
  /api/experimental/session/:sessionID/wait or the session.execution.* events, then read the reply
  with GET /api/session/:sessionID/message." [src `openapi.json` `session.prompt`]
- Delivery: "steer delivers before the agent's next model call, even mid-work. queue waits until
  the agent finishes its current work, then delivers one queued item at a time. Sending defaults to
  steer." [src `packages/schema/src/session-inbox.ts:11-15`]
- Inbox: `GET /api/session/{id}/inbox` (pending user, synthetic, compaction and move items),
  `DELETE` and `PATCH /api/session/{id}/inbox/{inboxID}`; events
  `session.inbox.enqueued|delivered|cancelled|delivery.changed`.
- `POST /api/session/{id}/synthetic` `{text, description?, metadata?}`: a non-user message, the
  natural carrier for a ccs "message from session X".
- Also `POST .../command` (slash command), `.../shell`, `.../compact`, `.../agent`, `.../model`.
- The old `prompt_async` is gone: `prompt` is always asynchronous.

### 9. Stop and interrupt

- `POST /api/session/{id}/interrupt`: "Stop the session's agent if it is running in this server
  process; interrupted=false means nothing was running. With resume=true it continues with pending
  steer items, compaction and moves, while queued messages keep waiting." [src `openapi.json`]
- `POST /api/session/{id}/background`: push blocking foreground tools to the background.
- `DELETE /api/session/{id}` ("Delete a session and its child sessions" on the CLI).
- `opencode run` on SIGINT/SIGTERM interrupts its session, its child sessions and background jobs.
  [src `packages/cli/src/run/run.ts:54`, `noninteractive.ts:258-272`]
- `opencode service stop|restart` for the whole server; an execution cut by that is recorded as
  `interrupted` with reason `shutdown`.

### 10. Programmatic control surface

**Stability.** The OpenAPI `info` is `{"title": "opencode HttpApi", "version": "0.0.1",
"description": "Experimental HttpApi surface for selected instance routes."}`. Many operations say
"Experimental: may change without compatibility guarantees." The migration guide calls the V1 to
V2 server API change "an intentional breaking change". No written stability policy was found for
the non-experimental paths. [src `packages/protocol/openapi.json` `info`; doc `migrate-v1`]

**HTTP operations** (operationId = method on the generated client), all under `/api`, from
`packages/protocol/openapi.json` (173 paths) and `packages/protocol/src/groups/*.ts`:

| Area        | Operations                                                                                                                                                                                                                                                     |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Server      | `GET /info` (version, pid, urls), `POST /pair`, `GET /auth/connect/{code}`                                                                                                                                                                                     |
| Sessions    | `GET /session`, `POST /session`, `GET /session/active`, `GET/PATCH/DELETE /session/{id}`, `POST /session/{id}/fork`, `/move`, `/prompt`, `/command`, `/synthetic`, `/shell`, `/compact`, `/interrupt`, `/background`, `/agent`, `/model`, `/view`, `/generate` |
| Reading     | `GET /session/{id}/message`, `/message/{messageID}`, `/context`, `/diff`, `/inbox`; `GET /experimental/session/{id}/log`, `/export`, `/context/usage`; `POST /experimental/session/{id}/wait`                                                                  |
| Revert      | `POST /session/{id}/revert/stage`, `POST .../revert/commit`, `DELETE .../revert`                                                                                                                                                                               |
| Permissions | `GET /permission/request`, `GET /session/{id}/permission`, `GET .../permission/{requestID}`, `POST .../permission/{requestID}/reply`, `GET/PATCH/DELETE /permission/saved`                                                                                     |
| Forms       | `GET /form`, `GET/POST /session/{id}/form`, `POST .../form/{formID}/reply`, `DELETE .../form/{formID}`                                                                                                                                                         |
| Events      | `GET /event` (SSE)                                                                                                                                                                                                                                             |
| Worktrees   | `GET/POST/DELETE /worktree`, `POST /worktree/refresh`; `GET /vcs`, `/vcs/status`, `/vcs/diff`, `/vcs/branch`                                                                                                                                                   |
| Projects    | `GET /project`, `PATCH /project/{id}`, `GET /location`, `POST /location/reload`                                                                                                                                                                                |
| Accounts    | `GET/POST /credential`, `PATCH/DELETE /credential/{id}`, `POST /credential/{id}/activate`, `/integration/*` (key, oauth, command connect), `GET /provider`, `GET /model`                                                                                       |
| Terminals   | `/pty/*` (WebSocket connect), `/experimental/persistent-pty/*`, `/shell/*`                                                                                                                                                                                     |
| Other       | `/agent`, `/command`, `/skill`, `/mcp`, `/plugin`, `/config`, `/fs/*`, `/rpc/{rpcID}/{method}`, `/experimental/job`, `/experimental/automation`, `/experimental/machine`, `/experimental/push`, `/experimental/usage/limits`, `/experimental/artifacts`        |

Location-scoped calls take `location[directory]=<abs path>`; session calls resolve the location
from the session. This is how one server serves many directories: "Create a session at the
requested location." [src `openapi.json`; `packages/server/src/middleware/session-location.ts`]

**Event stream.** `GET /api/event`, `text/event-stream`, optional `types` filter. "Subscribe to
native events and plugin RPC events across all server locations. Volatile by contract: a slow
consumer overflows and fails the stream, and events during disconnection are missed." Each
connection has a 4,096-frame queue; overflow ends that connection only. There is no replay and no
auto-reconnect: on reconnect, the first event is `server.connected` and the client must resync by
listing. The V1 split into `/event` and `/global/event` is gone. [src `openapi.json`
`event.subscribe`; `specs/v2/event-stream-architecture.md`; doc `build/client` "Stream events"]

Event types, verbatim from the `types` enum of `event.subscribe`:

```text
location.shutdown models-dev.refreshed credential.updated credential.switched integration.updated
provider.updated model.updated agent.updated
session.created session.agent.selected session.model.selected session.moved session.renamed
session.metadata.updated session.permissions session.viewed session.archived session.unarchived
session.usage.updated session.deleted session.forked
session.inbox.delivered session.inbox.enqueued session.inbox.cancelled session.inbox.delivery.changed
session.execution.started session.execution.succeeded session.execution.failed session.execution.interrupted
session.instructions.updated session.synthetic session.skill.activated session.shell.started session.shell.ended
session.step.started session.step.first-token session.step.streamed session.step.ended session.step.failed
session.text.started session.text.delta session.text.ended
session.reasoning.started session.reasoning.delta session.reasoning.ended
session.tool.input.started session.tool.input.delta session.tool.input.ended session.tool.called
session.tool.durable session.tool.progress session.tool.success session.tool.failed
session.retry.scheduled session.compaction.started session.compaction.delta session.compaction.ended
session.compaction.failed session.revert.staged session.revert.cleared session.revert.committed
filesystem.changed reference.updated permission.asked permission.replied plugin.updated project.updated
worktree.updated worktree.resolved command.updated config.updated skill.updated
pty.created pty.updated pty.exited pty.deleted persistent-pty.added persistent-pty.removed persistent-pty.updated
shell.created shell.exited shell.deleted experimental.job.updated form.created form.replied form.cancelled
websearch.updated experimental.push.updated artifact.updated env_secret.updated
session.status session.idle tui.prompt.append tui.command.execute tui.toast.show tui.session.select
installation.updated installation.update-available vcs.branch.updated
mcp.status.changed mcp.resources.changed experimental.mcp.event
```

Plus `server.connected` (always first) and `global.disposed`.
[src `packages/schema/src/server-event.ts:5-6`]

The `tui.*` events let a controller drive a connected TUI (`tui.prompt.append`,
`tui.command.execute`, `tui.session.select`, `tui.toast.show`).

**Clients.**

- `@opencode/client` (TypeScript): `OpenCode.make({baseUrl, headers})`, `client.session.create`,
  `client.session.prompt`, `for await (const event of client.event.subscribe({types}))`.
  `@opencode/client/service` gives `Service.discover()`, `Service.ensure()`, `Service.stop()`,
  `Service.headers(endpoint)` for the local background service. [doc `build/client`]
- `@opencode/sdk` is now something else: it "hosts OpenCode directly inside your application ...
  opens no HTTP listener". The old `@opencode-ai/sdk` client role moved to `@opencode/client`.
  [doc `build/sdk`]
- A generated Rust client exists inside `packages/cli-rs`. No Python or Go client was found
  (`git ls-files '*.py'` shows only desktop and site scripts).
- `opencode api`: CLI passthrough to the running server, by operation id or method + path, with
  `-d`, `-H`, `--param`. Usable from Python via subprocess with no auth handling. [src
  `commands.ts:106-121`]

**`opencode run --format json`.** NDJSON on stdout. Record types seen in the emitter: `text`,
`reasoning`, `tool_use`, `step_start`, `step_finish`, `background_wait`, `retry`, `error`
(`{type:"error", timestamp, sessionID, error:{type, message}}`). In non-interactive mode a
permission request is auto-rejected with feedback to the model, or approved `once` under `--auto`
unless `metadata.required` is set. [src `packages/cli/src/run/noninteractive.ts:97-112,406,445,
461-491`; `run.ts:224-235`]

**ACP.** `opencode acp` speaks ACP protocol version 1 as newline-delimited JSON-RPC on stdio. It
"starts a private OpenCode server for its own use. It doesn't connect to the shared background
service", and one process serves many ACP sessions. Capabilities: `loadSession`, session `list`,
`resume`, `fork`, `close`, `delete`, `additionalDirectories`; `session/prompt`, `session/cancel`,
`session/set_config_option`, `session/set_mode`; permission requests with options
`once|always|reject`; elicitation forms; `_meta` keys `opencode/child-session`, `opencode/retry`,
`opencode/compaction`. "A session runs one prompt at a time. OpenCode returns an error for a second
`session/prompt` while the first is active", so ACP has no steering or queueing. It uses
`@agentclientprotocol/sdk` 1.6.0. [doc `cli/acp`; src `packages/cli/package.json:30`]

### 11. Hooks, notifications, events

- Plugins: `Plugin.define({id, setup(ctx)})`, loaded from `.opencode/plugins/` or config
  `plugins`. V1 plugins "do not run in V2". [doc `build/plugins/server`, `migrate-v1`]
- Hook names [doc `build/plugins/server` "Session reference", "Tools", "Permissions"]:
  session `prompt`, `context`, `compaction`, `generate`, `title`, `fork`,
  `experimental.model.resolve`, `model.request`, `http.request`, `http.response`,
  `experimental.ws.*`, `retry`; permission `evaluate` (can turn `ask` into `allow` or `deny`);
  tool `execute.before`, `execute.after`; shell; `experimental.push`.
- `ctx.event.subscribe({types})` gives a plugin the same event stream.
- Plugin RPC: `POST /api/rpc/{rpcID}/{method}` and `rpc.<id>.<event>` events.
- Push notifications to phones for `permission`, `form`, `turn` and `plugin` messages.
  [src `specs/v2/push.md`]
- No user-configured shell-command notify hook was found. TUI plugins and a separate script-plugin
  ABI exist for the Rust client. [src `packages/cli-rs/README.md`]

### 12. MCP

- Config, native V2 shape [doc `migrate-v1` "MCP servers", `mcp-servers`]:

  ```jsonc
  {
    "mcp": {
      "servers": {
        "ccs": {
          "type": "local",
          "command": ["ccs", "mcp"],
          "disabled": false,
        },
      },
    },
  }
  ```

  Remote servers use `type: "remote"` with `url`, headers and optional OAuth. The V1 shape (servers
  directly under `mcp`, `enabled`) is still read.

- Files: `~/.config/opencode/opencode.json(c)`, `<project>/opencode.json(c)`,
  `<project>/.opencode/opencode.json(c)`, plus system and managed locations. [doc `migrate-v1`]
- CLI: `opencode mcp add <name> [--url] [--header k=v] [--env k=v] [--global] -- <command...>`,
  `mcp list`, `mcp auth`, `mcp logout`. [src `commands.ts:258-300`]
- Runtime: `PUT/DELETE /api/experimental/mcp/{server}`, `connect`, `disconnect`; ACP clients can
  pass MCP servers per session.
- MCP tools are reached through "Code Mode" (`execute` tool) by default unless the server sets
  `codemode: false`. [doc `tools` "Execute"]
- Being an MCP server: none. No `mcp serve` command in the CLI spec. `/api/experimental/client-mcp`
  is the reverse direction (a client attaches its own MCP server to opencode).

### 13. Accounts, auth, config isolation

- Credentials moved from `auth.json` into the database: table `credential` with `integration_id`,
  `label`, `value` (JSON), `method_id`, `active`. A migration imports a legacy
  `$XDG_DATA_HOME/opencode/auth.json`. Not read. [src `packages/core/src/credential/sql.ts:5-14`,
  `packages/core/src/database/migration/20260805200742_import_legacy_credentials.ts:39`]
- Several accounts per provider are native: `/connect` again "to add another account";
  `opencode auth switch <integration> <label>`; `POST /api/credential/{id}/activate`; event
  `credential.switched`. Exactly one is active per integration per server, so two sessions on one
  server cannot use two accounts of the same provider at once, except Claude Agent (below).
  Per-session account pinning: none found. [doc `cli/providers`; src `commands.ts:236-249`]
- `opencode auth export` "print stored credentials, including secrets, as JSON" and `auth import`.
  [src `commands.ts:215-235`]
- Isolation variables: `XDG_DATA_HOME` (database, logs), `XDG_STATE_HOME` (service registration),
  `XDG_CONFIG_HOME` (global config, `service.json` with the password, `cli.json`), `XDG_CACHE_HOME`;
  `OPENCODE_CONFIG_DIR` (config directory), `OPENCODE_CONFIG` (extra config file),
  `OPENCODE_CONFIG_CONTENT` (inline config), `OPENCODE_DB` (database file),
  `OPENCODE_DISABLE_PROJECT_CONFIG`. There is no single `OPENCODE_HOME`. The service deliberately
  ignores a saved `XDG_STATE_HOME` so clients can still find it. [src
  `packages/util/src/global-roots.ts:5-8`, `packages/util/src/global.ts:79`,
  `packages/cli/src/server-process.ts:123-135`, `service-config.ts:136-143`]
- **Anthropic.** `anthropic/*` models take an API key (`opencode auth login anthropic --method
key`). No Anthropic OAuth client exists in the source: `rg -i 'claude\.ai/oauth|
console\.anthropic\.com/oauth|claude pro|claude max'` over `core/src`, `cli/src` and the docs
  finds nothing, and no provider plugin for Anthropic appears among the OAuth-bearing ones. The
  subscription route is the separate provider **Claude Agent** (`claude-agent/*`):
  - "opencode runs the user's installed `claude` program through Anthropic's Claude Agent SDK ...
    It never sits between Claude Code and Anthropic or changes Claude Code's requests ... opencode
    never reads Claude Code's saved login." [src `specs/v2/claude-agent-provider.md:5,17-19`]
  - Requires Claude Code 2.1.248 or later and `claude auth login`; binary from `PATH` or
    `OPENCODE_CLAUDE_PATH`. [doc `claude-agent`]
  - "Claude Code calls the model, and OpenCode does everything else": opencode's tools,
    permissions, compaction and subagents; Claude Code's own settings, `CLAUDE.md`, hooks, MCP
    servers, skills and memory are not loaded. [doc `claude-agent` "How it works"]
  - "Each session has one long-running `claude` process. It stops after 5 minutes idle."
    [src `specs/v2/claude-agent-provider.md:123`]
  - Accounts: `providers.claude-agent.settings.configDir` maps to `CLAUDE_CONFIG_DIR`, per provider,
    per project or per model; a list of dirs rotates on plan limits ("A chat stays on the account
    that last answered it"). [doc `claude-agent` "Use a second Claude account", "Rotate between
    accounts"]
  - Not available: `/usage`, `/loop`, auto mode, agent teams; no remote workspaces.
  - The docs page is `noindex: true`.
- **OpenAI.** "Use a ChatGPT Plus or Pro plan instead of an OpenAI API key. Connect OpenAI, then
  choose Sign in with ChatGPT"; implemented against `auth.openai.com` with scope
  `chatgpt.tokens.use.direct` and a dynamically registered client named "OpenCode". A "Codex device
  code (legacy)" method also exists. [doc `providers` "ChatGPT", `cli/providers`; src
  `packages/core/src/plugin/provider/chatgpt.ts:21-31`]
- **OpenCode's own plans.** "OpenCode Go, Go Plus, and Go Teams, $10, $40, and $20/member monthly
  subscriptions for open source model access", through the optional Console (workspaces, budgets,
  policies). "Zen" does not appear in the V2 docs (`rg -i '\bzen\b'` over the English pages: no
  hits). [doc `console`, `console/go`]
- Quota visibility: `GET /api/experimental/usage/limits` returns "the OpenCode Go allowance and
  Console budgets ... or null when it isn't signed in". Nothing equivalent for Claude or ChatGPT
  plans; rate-limit hits surface as `session.status` `retry` and `session.retry.scheduled`.
  `opencode stats [--days N] [--models] [--cost] [--json]` gives local cost and token history.

### 14. Worktrees and cwd

- `opencode run -w [name]`: "Start a new session in a new git worktree, optionally with this name".
  [src `commands.ts:428-431`]
- `POST /api/worktree` `{projectID, from?, branch?, directory?, name?}`: "create a local worktree
  using its selected strategy, then run the project's setup script". Also list, remove, refresh.
  Events `worktree.updated|resolved|ready|failed`. [src `openapi.json` `worktree.create`]
- Config `worktree.directory`: "Parent directory for new worktrees, relative to the project's
  primary checkout when not absolute". Strategies are pluggable. [src
  `packages/schema/src/config/worktree.ts:5-9`; doc `build/plugins/server` "Worktrees"]
- TUI: Ctrl+O lists projects and their worktrees, Ctrl+N creates one. Agent tools
  `worktree_create`, `worktree_list`, `worktree_remove`. [doc `cli/tui`, `tools`]
- Directory trust: no trust prompt found. V2 even relaxed V1: "`external_directory` is allowed by
  default". [doc `migrate-v1` warning]

### 15. Permissions and sandbox

- Config: `"permissions": [{ "action": "shell", "resource": "git push *", "effect": "deny" }]`,
  last match wins, "If no rule matches, OpenCode uses `ask`". Actions include `shell`, `edit`,
  `read`, `subagent`, `websearch`, `external_directory`. Session-level rules via
  `Session.Info.permissions`; admin-enforced `policies` outrank them. [doc `permissions`,
  `migrate-v1`]
- Flags: `--auto` ("Auto-approve permissions that are not explicitly denied"); hidden aliases
  `--yolo`, `--dangerously-skip-permissions`. [src `commands.ts:48-58`]
- Sandbox: none. `rg -i 'seatbelt|sandbox-exec|landlock|bubblewrap|bwrap'` over `core/src`,
  `cli/src`, `server/src` returns nothing, and the permissions page has no sandbox section. Only
  Code Mode's JavaScript runtime is confined ("no direct filesystem access, imports, or timers").
- Controller path: `permission.asked` event, then
  `POST /api/session/{sessionID}/permission/{requestID}/reply` with
  `{decision: "once"|"always"|"reject", message?}`. Child-session prompts carry their own
  `sessionID`. Saved "always" grants: `/api/permission/saved`.

### 16. Native multi-agent features

- `subagent` tool: "starts a child session with a configured subagent ... Subagents always run in
  the background. The call returns immediately with a `sessionID`, and the parent receives a
  `<subagent>` message when the child goes idle ... the default nesting depth is one."
  [doc `tools` "Subagent"]
- Child sessions are ordinary sessions with `parentID`; list with `GET /api/session?parentID=<id>`.
- Background jobs: `GET /api/experimental/job` with kinds `shell, subagent, image, video,
codemode` and status `running, completed, error, cancelled`; cancel endpoint.
- Automations: `/api/experimental/automation` (create, pause, resume, run now).
- Agents: built-in `build`, `plan`, subagent `general`; custom agents in `.opencode/agents/<name>.md`
  or config `agents`. [src `README.md:88-99`; doc `agents`]
- Inter-session messaging between peer agents: none found as an agent tool (the `opencode.session`
  tool namespace has only `rename` and `move`). A controller can do it with `prompt` or `synthetic`.

### 17. Models and providers

- Provider plugins in `packages/core/src/plugin/provider/`: amazon-bedrock, azure, chatgpt,
  claude-agent, cloudflare, databricks, github-copilot, gitlab, google-ai-plan, google-vertex,
  litellm, lmstudio, ollama, openai, opencode, openrouter, xai and others; more via models.dev and
  custom `providers` entries.
- Model reference format `provider/model#variant`, e.g. `anthropic/claude-sonnet-5-5#high`,
  `claude-agent/opus#high`. [doc `migrate-v1`, `claude-agent`]
- Models can be switched mid-session (`POST /api/session/{id}/model`), including between Claude
  Agent and other providers.

### 18. Risks

1. **Churn.** A full V1 to V2 break within the last months; 13 V2 releases in 30 days; a second,
   Rust CLI in preview; the API self-describes as experimental at version 0.0.1.
2. **Experimental paths we would want**: `session/{id}/wait`, `session/{id}/log`, `terminal/read`,
   `job`, `usage/limits`, `push`, `machine`, session export/import. The core session, permission
   and event paths are not under `/experimental/`.
3. **Volatile events.** No replay on `/api/event`; an adapter must resync on every reconnect.
4. **No Python client.** ccs would hand-write a small HTTP + SSE client or generate one from the
   OpenAPI file.
5. **Shared server, shared identity.** One service per user (per `XDG_STATE_HOME`), one active
   credential per provider, one password in a file. Side-by-side accounts need separate XDG roots
   and ports.
6. **Subscription ToS.** opencode no longer impersonates Claude Code; it uses the public Agent SDK
   with the user's own binary. Its own spec still lists as open: "Do we need to discuss anything
   here with anthropic or any kind of approval?", "Can we reuse cc credentials for usage endpoints?
   Also not allowed but everyone else does it", and "There are some reports online that claude -p
   and claude sdk users get less usage out of their claude subs than normal claude code. This is
   not documented or verified." [src `specs/v2/claude-agent-provider.md:186-194`]
7. **Remote exposure.** `pair --remote` puts the server, which can run shell commands, behind a
   third-party relay protected by one password.

## What ccs would need to build

1. **An opencode adapter that is an HTTP client, not a pty wrapper.** Discover the service from
   `$XDG_STATE_HOME/opencode/service.json` (or run `opencode service status`), authenticate with
   Basic `opencode:<password>`, check `GET /api/info`. Alternative with no file parsing: shell out
   to `opencode api <operationId>` and `opencode session list --format json`.
2. **Verb mapping.**

   | #   | ccs verb        | opencode call                                                                                            |
   | --- | --------------- | -------------------------------------------------------------------------------------------------------- |
   | 1   | list            | `GET /api/session?parentID=null` joined with `GET /api/session/active` and `GET /api/permission/request` |
   | 2   | new             | `POST /api/session {location:{directory}, title, id?}` then `POST .../prompt`; or `opencode run`         |
   | 3   | new in worktree | `POST /api/worktree` then create the session there; or `opencode run -w`                                 |
   | 4   | resume          | nothing to do: sessions are always resumable; prompt it                                                  |
   | 5   | fork            | `POST /api/session/{id}/fork`                                                                            |
   | 6   | send            | `POST /api/session/{id}/prompt {text, delivery}`                                                         |
   | 7   | peek            | `GET /api/session/{id}/message?order=desc&limit=N`                                                       |
   | 8   | stop            | `POST /api/session/{id}/interrupt`                                                                       |
   | 9   | attach          | exec `opencode -s <id>` (or `opencode mini -s <id>`) in the user's terminal                              |
   | 10  | observe         | one SSE connection to `GET /api/event?types=session.status,permission.asked,...`                         |
   | 11  | answer prompt   | `POST /api/session/{id}/permission/{requestID}/reply`                                                    |

3. **A state model that is not "one process per conversation".** ccs's `sessions.json`
   (observe/start/stop a process per session) does not fit: opencode has one server process and
   sessions are rows. The harness interface needs a notion of "externally supervised" sessions
   whose liveness comes from an API, with `start`/`stop` meaning prompt/interrupt.
4. **Event resync.** On `server.connected`, re-list active sessions and pending permissions.
5. **Account profiles**, if wanted: launch `opencode serve --port <p>` per profile with its own
   `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CONFIG_HOME` and `OPENCODE_PASSWORD`, and treat each
   server as one account. For Claude specifically, a profile is only a `configDir` in
   `opencode.json`, which lines up with ccs's existing per-account `CLAUDE_CONFIG_DIR` handling
   (rendered by ccs, not hand-set).
6. **MCP registration**: one `opencode mcp add ccs --global -- <command>` at setup.
7. **Version gate and contract tests** against a pinned opencode release, given the churn.

## What this could replace or own in ccs

Recorded as "could delegate to", since other harnesses still need ccs's own implementation.

| #   | ccs feature                 | opencode native equivalent                                   | Verdict                                                                                                                                                                                                     |
| --- | --------------------------- | ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Session supervisor / daemon | The background service owns every session                    | Delegate fully for opencode sessions. ccs should not run its own process per opencode session.                                                                                                              |
| 2   | Detach/attach via pty       | Client/server; any client attaches                           | Delegate.                                                                                                                                                                                                   |
| 3   | Peek and send               | Messages API, `prompt` with steer/queue                      | Delegate; richer than ccs's Claude Code path.                                                                                                                                                               |
| 4   | Permission prompt handling  | `permission.asked` + reply API                               | Delegate, and consider it the model for what ccs wants from other harnesses.                                                                                                                                |
| 5   | Phone/web access            | Web UI, `pair`, `pair --remote`, push                        | Could delegate for opencode only. A single ccs view across harnesses still needs ccs.                                                                                                                       |
| 6   | Worktree per session        | `run -w`, `/api/worktree`, `session.move`                    | Could delegate; decide who names and cleans worktrees to avoid two owners.                                                                                                                                  |
| 7   | Per-account launch shims    | `auth switch`; Claude Agent `configDir` list with rotation   | Partly. opencode's Claude rotation overlaps ccs's account handling and could conflict with it.                                                                                                              |
| 8   | Crew (multi-agent)          | Background subagents as child sessions, jobs, automations    | Partial: parent/child only. Peer messaging across sessions and across harnesses stays in ccs.                                                                                                               |
| 9   | Whole-of-ccs replacement?   | opencode as the only front end, with Claude via Claude Agent | Not equivalent: Claude Code's own settings, hooks, MCP servers, skills, memory, `/usage`, auto mode and agent teams are not loaded under Claude Agent. It replaces Claude Code's UX rather than hosting it. |

A broader option worth a decision: opencode's server is a ready-made multi-session, multi-directory
control plane with the event and permission model ccs is growing towards. ccs could treat its API
shape (sessions, inbox with steer/queue, permission requests, one global event stream) as the
reference for its own harness-neutral interface, whether or not opencode is ever a backend.

## Open questions

1. Does a turn really continue after every client disconnects, and does the service survive logout
   or reboot (is it registered with launchd)? Needs an installed copy. [unverified]
2. Is the non-experimental part of `/api` covered by any compatibility promise? None found in the
   docs.
3. Is there a shipped first-party phone app, or only the push contract for third parties?
   [unverified]
4. Under Claude Agent, how does subscription usage compare with running Claude Code directly, and
   is this use acceptable to Anthropic? opencode's own spec leaves both open.
5. If ccs and opencode both rotate Claude accounts through `CLAUDE_CONFIG_DIR`, which one owns the
   choice? Running opencode's `claude` children outside ccs's account shims may bypass ccs's
   keepalive and accounting.
6. Should ccs support V1 at all? V1 is still released (v1.19.6) and has the older API
   (`@opencode-ai/sdk`, `/event`, share links). This document covers V2 only.
7. How do "machines" and Console "workspaces" (remote execution) change session location and
   identity? Not explored.
8. Homebrew: which of `opencode` (core formula) and `anomalyco/tap/opencode-v2` matches the
   2.x line today was not checked with `brew info`.
