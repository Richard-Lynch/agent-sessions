# N3: Codex threads and quota in `ccs list` and `ccs account status` (read only)

Labels: `enhancement`, `multi-harness`. Size: M. G1's connection findings are in
(`../gates/G1.md`), so this no longer waits on G1 (see "Order").

## Why

The owner's first goal is quota spillover: see where there is headroom before choosing where to
launch. ccs already chooses among Claude accounts; it knows nothing about Codex. Codex exposes both
its sessions and its rate limits through a documented local API. Reading them is useful on its own,
is needed whether the engine ends up being ccs or Agent of Empires, and needs no daemon in ccs and
no driver abstraction.

## Context

From `docs/research/multi-harness/findings/01-codex.md` (source at `openai/codex`, 2026-12-13):

1. Codex is an app-server (JSON-RPC 2.0) with thin clients. A shared daemon per `CODEX_HOME` listens
   on `$CODEX_HOME/app-server-control/app-server-control.sock` (WebSocket over a 0600 Unix socket).
   `codex app-server daemon start` ensures it and prints JSON.
2. Methods: `initialize`; `thread/list` (filters: `cwd`, archived, cursor paging);
   `thread/loaded/list`; `thread/read`; thread `status` is
   `notLoaded | idle | systemError | active{activeFlags: waitingOnApproval, waitingOnUserInput}`;
   `account/read`; `account/rateLimits/read` (primary and secondary windows with `usedPercent`,
   `resetsAt`, credits, plan).
3. Methods marked experimental are refused unless the client declares `experimentalApi`. This issue
   uses none of them.
4. `codex app-server proxy` relays stdio to the control socket, as an alternative to opening the
   socket directly.
5. `codex exec` runs are stored and appear in `thread/list` as history; they are not live in the
   daemon.
6. The installed CLI here is 0.163.0; the latest is 0.177.x. Releases are frequent and the
   app-server is labelled experimental.

Observed in gate G1 (`../gates/G1.md`, Codex CLI 0.163.0), which replaces the source reading where
they differ:

1. **Connection: open the socket directly.** A plain stdlib WebSocket client over `AF_UNIX` works.
   The socket path is a symlink into a per-user temp directory; connecting through the symlink
   works. There is no token on the socket. `proxy` was not needed.
2. **Daemon absent:** the socket path does not exist and the connection fails at once. That is the
   "Codex daemon not running" status.
3. **Every method this issue uses is in the stable set** (`initialize`, `thread/list`,
   `thread/loaded/list`, `thread/read`, `account/read`, `account/rateLimits/read`). The
   experimental gate is real, and params are validated before it.
4. **Rate-limit shape:** `rateLimits` holds `primary` and `secondary`, each
   `{usedPercent, windowDurationMins, resetsAt}` or `null`. On the plan tested there was one weekly
   window and `secondary` was `null`. Beside them: `credits`, `planType`, `rateLimitReachedType`,
   `spendControlReached`, a `rateLimitsByLimitId` map with the same object per limit, and
   `rateLimitResetCredits`.
5. **A stable method spends a real reset credit** (`account/rateLimitResetCredit/consume`). The
   client must never call it.
6. **Thread lists contain threads to filter.** The TUI creates a hidden, ephemeral title-generation
   thread per conversation (`threadSource: "thread_title"`). `thread.source` and `originator` do
   not say who started a thread.
7. **Three Codex versions can be in play** on one machine: the CLI, the managed daemon package and
   the updater's target. The daemon may be newer than the CLI, so probe methods; do not infer them
   from `codex --version`.
8. **Not observed in G1:** a connection to the real managed daemon in a logged-in home. G1 used a
   private app-server on the same binary and protocol, and throwaway logged-out daemons.

## Requirements

1. A small Codex client module (new, outside `claude/`), stdlib where possible, that connects to one
   `CODEX_HOME`'s daemon, runs `initialize`, and calls the read methods above. It must:
   1. Never start, steer, interrupt or modify a thread. Read only.
   2. Never start the daemon on its own. If the daemon is not running, that is a read status
      ("Codex daemon not running"), following the registry's existing rule that every source has a
      status and an unreadable source is never an empty list (`registry.py`).
   3. Probe before use: a missing method or an incompatible version is a status, not a crash.
   4. Time out quickly; `ccs list` must not get slower when Codex is absent or stuck.
2. `ccs list --all` shows Codex threads as rows, with a `HARNESS` column (`claude` / `codex`),
   state mapped onto ccs's existing vocabulary (`idle`, `busy`, `waiting` for the two waiting flags,
   `unknown` for `notLoaded`), name, cwd and last activity. Rows are read-only: `attach`, `send`,
   `stop` and `peek` refuse on a Codex row with a message that says so and gives the Codex command
   that does work (`codex resume <id>`).
3. `ccs account status` shows, per configured Codex home, the login (plan or API key, without
   printing any credential) and the rate-limit windows: percent used and reset time. Show however
   many windows the daemon reports; do not assume two.
4. Configuration: a way to name one or more Codex homes (default `~/.codex`). Follow the existing
   config patterns; the file is ansible-rendered on the owner's machine, so document the keys rather
   than editing the live file.
5. MCP: `list_sessions` and `accounts_status` carry the same new fields (`harness`, and the usage
   block), through the single serialiser if #59 has landed.
6. Tests: a fake Codex app-server in `python/tests/` that replays recorded exchanges for the methods
   used, validated against the JSON schema Codex generates
   (`codex app-server generate-json-schema`), plus tests for "daemon absent", "method missing" and
   "timeout".

## Acceptance

1. With a Codex daemon running: `ccs list --all` shows its threads; `ccs account status` shows its
   limits; both match `codex agents` and `/status` in Codex by eye.
2. With no daemon, no Codex installed, or a hung socket: `ccs list` is as fast as today and reports
   the Codex source's status.
3. No Codex thread is changed by any ccs command.
4. `make check` passes.

## Out of scope

Starting or controlling Codex sessions; choosing a launch target by usage (that follows N4);
Codex's on-disk files (do not parse the rollout files or SQLite: the store is mid-migration).

## Order

G1 has run and settled how to connect (direct socket) and what a connection does when the daemon is
missing (see "Context"). Nothing here waits on a gate now. #59 first is preferred, not required.

## Open questions

1. Settled by G1: a direct WebSocket-over-Unix-socket client, not `codex app-server proxy`.
2. Should threads from `codex exec` (most of the history on this machine) be shown by default or
   only with a flag?
3. New from G1: the first integration test should run against a real managed daemon, since G1 did
   not connect to one in a logged-in home.
