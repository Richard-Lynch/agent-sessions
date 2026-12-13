# Decision gates: results

The gates are the live experiments listed in [`../REPORT.md`](../REPORT.md) section 9. They decide
between option B (a ccs control plane with a driver per harness) and option D (adopt Agent of
Empires). This page is the index of what has run, and the list of changes the results force on the
design outline in `REPORT.md` section 10.

**Status: G1, G2 and G4 have run. G3, G5 and G6 have not.** Nothing in the three results blocks
option B, in the co-attach direction that was tested. One direction is unresolved: a Codex TUI
that joins a turn already running shows a frozen view (section 2). The choice between B and D is
still open: it is the owner's, and G3 has not run.

These are public copies. Account names, home paths, pids, thread, session and request ids, and
personal usage readings are replaced with placeholders. No token or auth file was read or included.

## 1. The gates

| #   | Gate                                 | Status                                                                                                                                         | Questions it answered                                                                                                                                                                                                                                                                                                                                                              | What differed from what `REPORT.md` assumed                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Not tested                                                                                                                                                                                                                                                                                                                                                                                             |
| --- | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| G1   | Codex daemon, live ([`G1.md`](G1.md)) | **Run.** 14 of 14 rows have a result: 9 pass, 3 differ, 1 partly observed, 1 could not be triggered. Codex CLI 0.163.0.                        | (1) Can a controller and a person's TUI share one live thread? **Yes**: both see every delta, either can steer, interrupt and answer approvals. (2) What can `stop` promise? **Only what ccs enforces itself.** (3) How is an MCP caller identified? **Per thread**: `_meta.threadId` on every call, one MCP server process per thread, and a per-thread credential at `thread/start`. | (1) A TUI started with `-c`, `--enable`, `--search` or `--no-daemon` silently uses an embedded server (inferred from socket counts). (2) Any connection can answer a pending approval by guessing its id, subscribed or not. (3) `turn/interrupt` leaves the turn's command running. (4) `thread/unsubscribe` stops nothing, and no idle unload was seen. (5) A late subscriber gets no replayed `item/started`. (6) A TUI that joins a turn already running shows a frozen view. (7) Three Codex versions are in play on one machine (CLI, managed daemon package, updater target). (8) `thread.source` and `originator` do not say who started a thread. | (1) A logged-in TUI attaching by itself to the real managed daemon. (2) Anything on a daemon newer than the CLI, beyond a handshake. (3) The daemon updating itself mid-turn. (4) Human-only approvals (cannot occur without a system-managed policy). (5) `thread/backgroundTerminals/terminate`. (6) `daemon restart` against a real model turn. (7) Two logged-in homes side by side (both were logged out). |
| G2   | pi, live ([`G2.md`](G2.md))           | **Run.** 12 of 12 rows have a result on a scripted local model; rows 1, 4, 9, 11 and 12 confirmed with a real model. pi 1.10.0.                | (1) Can ccs steer a pi TUI without typing? **Yes**, through an extension. (2) Can approvals be answered remotely in TUI mode? **Yes**, if ccs ships the gate extension. (3) How is a pi MCP caller identified? **Not by pi**: the ccs extension must register the MCP server with the session id. (4) Can state be read from the session file alone? **No**.                          | (1) An RPC child does not wait for its run on shutdown: it dies with its parent within 0.1 s and aborts the tool call. (2) pi has no lock and no warning for two writers, and two launches with the same new `--session-id` make two files with one id. (3) `abort` without `clear_queue` does not continue queued messages. (4) A steer does not interrupt a streaming reply. (5) A headless launch without a trust flag skips project config silently; a TUI launch stops on a dialog. `/reload` saves folder trust without asking. (6) `auth check` saying "ready" does not mean the chosen model works.                        | (1) Rows 2, 3, 5, 6, 7, 8 and 10 with a real model (scripted results stand). (2) The gate in remote-only mode with no listener (written to fail closed). (3) MCP registration from the extension across `/resume` and `/fork` (inferred from `/new`).                                                                                                                                                    |
| G3   | Agent of Empires trial               | **Not run.** Needs the owner.                                                                                                                  | None yet.                                                                                                                                                                                                                                                                                                                                                                          | n/a                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | All of it. Without G3 there is no like-for-like comparison of D against B.                                                                                                                                                                                                                                                                                                                              |
| G4   | Claude headless ([`G4.md`](G4.md))    | **Run.** 7 of 7 rows have an observed result; one half-row (phone app) not tested. Claude Code 2.1.311.                                        | (1) Is a headless session listed in `claude agents`? **Yes**, while the process lives. (2) Hand-off to the TUI and back? **Works**, under one session id. (3) Which hooks fire? **All the useful ones**, headless and `--bg`. (4) Does headless spend plan quota? **Yes**. (5) Can permissions be answered as data? **Yes**, over stdio.                                              | (1) There is no single-writer refusal between a headless process and the TUI, in either direction. (2) A second message mid-turn is delivered at the next tool boundary, not queued to the end of the turn. (3) `Interrupt` is not a hook event. (4) Unplanned: one JSON line on an undocumented local socket started a turn in a running `--bg` session, with no auth line. (5) Each headless turn reports plan utilisation as data.                                                                                                                                                                                         | (1) Visibility in the Claude phone app (inferred absent). (2) Typing into a TUI while a headless process holds the session. (3) Hooks at user level or from a plugin. (4) The inbox socket against a headless process, with the auth line, or across accounts. (5) The Agent SDK itself.                                                                                                                |
| G5   | pi on the ChatGPT plan, a week       | **Not run.** Needs a week of the owner's real use.                                                                                             | None yet.                                                                                                                                                                                                                                                                                                                                                                          | n/a                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | All of it.                                                                                                                                                                                                                                                                                                                                                                                             |
| G6   | Paseo trial (optional)               | **Not run.**                                                                                                                                   | None yet.                                                                                                                                                                                                                                                                                                                                                                          | n/a                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | All of it.                                                                                                                                                                                                                                                                                                                                                                                             |

## 2. Does anything block option B?

**No blocker was found, in what was tested.** `REPORT.md` section 9 says B falls only if G1 or G2 fails in a way that removes its depth
advantage: no reliable co-attach or steer on Codex, or no workable pi extension. Neither happened.

1. **Codex co-attach and steer work.** A script and a TUI shared one live thread; both saw every
   delta; steer, interrupt and approval answers from the script took effect and showed in the TUI
   (G1 rows 3, 4, 5). This is the direction tested: the TUI owns the thread and the controller
   joins it.
2. **The pi extension works.** One TypeScript file gave observe, send, steer, follow-up, interrupt,
   stop and remote approvals on a hand-usable TUI in tmux, and reconnected in under a second after
   its listener was killed (G2 rows 3, 4, 6, 8).
3. **What the gates add is cost, not a blocker.** Every difference in the table above is something
   ccs has to do itself (launch flags, a stop sequence, a lock, a gate extension). Section 3 lists
   them.

Four limits on that answer:

1. G1 ran against a private, unmanaged app-server on the installed CLI, plus throwaway logged-out
   managed daemons. The real managed daemon in the owner's logged-in home was not started, and the
   daemon package there is newer than the CLI.
2. Most of G2 ran on a scripted model. The rows that decide the driver's shape (extension, session
   replacement, two writers, gate, MCP identity) were not repeated with a real model.
3. **Late TUI attach on Codex is unresolved.** When a script starts the thread and a person joins
   mid-turn, the join works and typed text is accepted, but the TUI never shows the output or the
   end of the turn (G1 row 8, run twice). Whether the view recovers on the next turn, and whether
   newer TUIs behave better, was not tested. "Start headless, attach later" is part of what B
   promises for Codex, so this needs a result before that promise is made.
4. G3 has not run, so the gates say B is workable. They do not say B is better than D.

## 3. What this changes in the design

Each item is a change to `REPORT.md` section 10 that a gate result forces. Section 10 itself is not
rewritten here; the full spec is written only if B is chosen. The source row is in brackets.

### 3.1 Conversation, execution and surface (10.2)

1. **Codex co-control is confirmed, with a condition.** Several clients can share a thread on one
   server. It holds only if the TUI is on that server at all (item 3.2.1). [G1 rows 2, 3]
2. **pi needs a ccs-side single-writer lock and id reservation.** pi neither locks nor warns. A
   second process on a live session forks the conversation silently. Two launches with the same new
   `--session-id` create two files with one id. ccs must reserve the id in its own record before
   launch and refuse a second launch on a live session. [G2 row 7]
3. **Claude has no single-writer lock between headless and the TUI either.** If ccs hosts a session
   headless and offers "open in the TUI", ccs does the hand-over: stop the headless process, then
   resume. Otherwise the person gets a stale screen. [G4 row 4]
4. **A pi process changes session under a live pid.** `/new`, `/resume` and `/fork` replace the
   session; `/reload` rebuilds the extension and its new connection opens before the old one
   closes. The registry key is the extension instance, never the pid. The execution record needs a
   "this process moved to another session" transition. [G2 row 5]
5. **pi must be hosted as a TUI in tmux plus the ccs extension.** An RPC child dies with its
   parent's pipes within 0.1 s and aborts the tool call in flight. The `owned` host is wrong for pi
   wherever `ccsd` must be restartable. [G2 row 2]
6. **ccs keeps its own record of the Codex threads it started.** `thread.source` and `originator`
   are misleading. The TUI also creates a hidden title-generation thread per conversation, which
   every list must filter. [G1 row 1]

### 3.2 Lifecycle and daemon reliability (10.3)

1. **Codex TUIs must be launched with `--remote unix://<socket>`.** A TUI started with `-c`,
   `--enable`, `--search` or `--no-daemon` silently falls back to an embedded server and is
   invisible to the daemon. `--remote` attaches even with `-c`. With `--remote`, the thread's cwd is
   the server's unless `-C` is given, and `-c` overrides do not reach the server. So per-session
   settings go in `thread/start` params, not in flags. A TUI a person starts by hand with `-c` is
   `observed` at best. [G1 row 2; the fallback list is inferred from socket counts]
2. **Codex `stop` is a sequence ccs runs and verifies.** Replace the "Open" cell with: interrupt
   the turn, terminate its background terminals, confirm `idle` with no terminals, then archive or
   leave loaded by choice. `turn/interrupt` alone leaves the turn's command running. The terminate
   call is experimental and was not exercised, so this sequence still has one untested step.
   [G1 rows 4, 7, 9]
3. **Codex `detach` is confirmed and weaker than assumed.** `thread/unsubscribe` stops the caller's
   event stream and nothing else. The turn runs on, the thread stayed loaded for 15 minutes with no
   subscriber, and any connection can start a new turn on it. ccs must not rely on Codex to unload
   anything. Only `thread/archive` and server exit were seen to unload. [G1 row 7]
4. **The compatibility policy covers three Codex versions:** the CLI, the managed daemon package,
   and the updater's target. The driver reads `codex app-server daemon version` and probes methods.
   Starting the daemon also starts its updater unless a settings file turns it off; whether ccs may
   write that file is the owner's call. [G1 "Versions"]
5. **A Codex daemon restart was only partly observed.** Two different things were seen.
   1. On a throwaway, logged-out managed daemon, with a thread busy on a shell command (no model
      turn): `daemon restart` waited for a short command to finish; for a long one it forced a
      shutdown after a 60 s grace. Clients got a dropped socket with no notification. The daemon
      reloaded its threads, the killed turn read `interrupted` with no items, and its command kept
      running unsupervised.
   2. On the private, unmanaged server, with a real model turn: a `SIGTERM` mid-turn let the turn
      finish (the subscriber got every remaining event), then the server exited. After a restart
      it had reloaded nothing.
   3. Not tested: `daemon restart` against a real model turn, and the updater-triggered restart.
   4. So the driver should be built to reconnect on a silently dropped socket, re-subscribe, treat
      an `interrupted` turn it did not interrupt as "daemon restarted", and look for orphaned
      children. How a managed daemon treats a real model turn on restart is still to be run.
      [G1 row 9]
6. **Durable operation ids have a hook on Codex.** `turn/start` and the queue take a
   `clientUserMessageId` that comes back on the user message. Whether the server de-duplicates on
   it was not tested. [G1 row 14]
7. **Sending to a Codex thread nobody has loaded is "queue, then `thread/resume`".** A queued
   message is stored and does not run until some client loads the thread. [G1 row 14]
8. **pi `interrupt` is `clear_queue` then `abort`, always.** `abort` alone leaves a queued steer
   unanswered and a queued follow-up stuck. In a TUI an abort hands queued text back to the
   person's editor as a draft. A steer does not cut a streaming reply short. A queued message is
   not delivered until its run starts. [G2 rows 1, 4, real-model pass]
9. **Always pass pi an explicit trust flag** (`--approve` or `--no-approve`; `--no-approve`
   recommended). Without one a headless launch skips project config silently and a TUI launch
   stops on a dialog before the ccs extension has registered. Separately, `/reload` in a running
   TUI saves folder trust without asking; that is a security posture question for the owner.
   [G2 row 11]
10. **A killed pi leaves its tool's child process running.** Stop for pi needs the same orphan
    check as Codex. [G2 rows 2, 12]

### 3.3 State and observations (10.4)

1. **Claude hooks give a push signal ahead of polling.** In a `--bg` session three hooks arrived
   before a back-to-back poll of `claude agents --json` saw the change: `SessionStart` by 0.2 s,
   `PermissionRequest` by 1.0 s, `Stop` by 0.7 s and 2.6 s in two runs. `SessionEnd` arrived 1.5 s
   after the poll. `StopFailure` fires, but no lead over polling was recorded for it. One poll took
   0.8 to 4.0 s. Claude observations can be `event`, not only `poll`.
   Polling stays as the source of the state word and as a slow reconciliation, because hooks say
   nothing when a process is killed. `Notification` lags by 6 s and should not be the trigger. The
   owner must decide where the hook is installed (user settings or a plugin). [G4 rows 5, 7]
2. **pi state must come from the extension** (or the RPC stream). From the session file a dead
   process looks busy forever, a permission dialog is invisible, a long stream writes nothing, and
   a new session has no file. The file is for listing and transcripts only. `agent_settled` is the
   only idle signal, and the driver must read `stopReason` on settle because a provider error looks
   like a normal settle. The extension needs a heartbeat. [G2 rows 3, 12, real-model pass]
3. **Codex status is broadcast; items are not.** `thread/status/changed`, including
   `waitingOnApproval`, reaches every connection. Per-item events and approval requests reach only
   subscribers. ccs can show "blocked" without subscribing. A subscription is needed to receive
   the request; it is not needed to answer one (item 3.4.1). ccs's own policy is to require the
   full request payload before answering. [G1 rows 1, 5]
4. **Codex resynchronisation is narrower than read from source.** On the tested version a late
   subscriber gets no replayed `item/started`. The in-flight item is in the `thread/resume`
   response, and only without `excludeTurns`. `thread/items/list` does not show a running command,
   so a peek without subscribing cannot see what is running now. [G1 row 3]
5. **A headless Claude session is listed while it lives** (`kind: "interactive"`, with live
   `status` and `waitingFor`) and is gone on exit. ccs would have to remember headless sessions
   itself. [G4 row 1]

### 3.4 Approvals (10.5)

1. **Any Codex connection can answer an approval by guessing its id.** The Codex row's "what may
   answer: a subscribed client" is false. Ids are small integers counted per server process and are
   not bound to the connection that received them. ccs must answer only requests it holds the full
   typed body for, and must enforce that itself. [G1 row 5]
2. **Codex races can now be specified.** One answer takes effect; every subscriber gets one
   `serverRequest/resolved`; nobody is told which decision won; a late answer is dropped without an
   error. `ccs approve` reports "sent" and derives "applied" from the item that follows. [G1 row 5]
3. **Offer only `availableDecisions`.** `cancel` also interrupts the turn. The request carries a
   ready-made "always allow" amendment; accepting it is a permission grant and belongs with the
   owner. [G1 row 5]
4. **The inbox needs two Codex shapes from the start.** MCP tool approvals are a separate request
   type with `action` instead of `decision`. [G1 rows 5, 11]
5. **Human-only stays "to be specified".** It does not exist in the installed CLI and can only be
   switched on by system-managed requirements. Keep the field; do not build the handling until it
   can be run. [G1 row 6]
6. **The pi gate is confirmed as ccs's own extension.** pi's own TUI prompt has a kind and a title
   only. A gate inside the ccs extension raised its own request id, showed the local dialog as
   well, and took the first answer from either side. The prototype kept the gate in the same
   extension as the bridge, not a separate one. [G2 row 8]
7. **Claude approvals can be data in a structured host.** With `--permission-prompt-tool stdio`
   each prompt is a `can_use_tool` request with the tool input, answered allow or deny on stdin.
   For `--bg` sessions the `PermissionRequest` hook is the push signal, but the answer still comes
   from the person. [G4 rows 3, 7]

### 3.5 Per-harness outline (10.7)

1. **Codex attach is `codex --remote unix://<socket> -C <repo> resume <id>`**, not a bare
   `codex resume <id>`. On the tested version a TUI that joins a turn already running shows a
   frozen view until (untested) the next turn. [G1 rows 2, 8]
2. **Codex send works without subscribing.** `turn/steer` and `turn/start` both ran from a
   connection that never subscribed. Steered text appears in the TUI as an ordinary user message.
   [G1 row 4]
3. **pi MCP registration moves into the extension.** `pi mcp add` leaves the server blind to the
   session. `pi.registerMcpServer` from the extension passes the session id and pi restarts the
   server on session replacement. [G2 row 10]
4. **The pi tmux typing fallback is good enough to ship first.** Enter, Alt+Enter, Escape and
   bracketed paste work on tmux defaults. Its cost: it types into the person's draft. [G2 row 9]
5. **An undocumented local socket can inject a message into a running Claude `--bg` session.** No
   auth line was needed. The text arrives labelled as from another session, so it cannot answer a
   permission prompt, and it cannot interrupt. This changes the comparison for Claude "send":
   `--bg` plus hooks plus the socket (keeps the native TUI and phone; send is unofficial) against a
   stream-json host (official send, interrupt and permission relay; loses attach and, by inference,
   the phone). The design should make that comparison before building a stream-json host.
   [G4 unplanned result]
6. **A stream-json host cannot count one `result` per message.** A mid-turn message steers at the
   next tool boundary inside the same turn. A queue-until-idle mode would have to be built in ccs.
   [G4 row 2]

### 3.6 Accounts, quota and MCP identity (10.8)

1. **Codex caller identity is confirmed and stronger than assumed.** `_meta.threadId` is on every
   tool call. Each thread gets its own MCP server process, and `thread/start` can hand that process
   a per-thread credential in its env or arguments. This covers threads ccs starts; a thread a
   person starts in a TUI gets only the globally registered server, so "an unidentified caller gets
   no session access" still has to hold. A globally registered ccs server is started once per
   thread and must not assume it is a singleton. [G1 rows 11, 12]
2. **pi caller identity comes from the ccs extension**, as above. [G2 row 10]
3. **Codex quota: do not assume two windows.** A single weekly window was reported, with
   `secondary: null`. Updates are pushed after each model call. A stable method spends a real reset
   credit and must be on the driver's deny list. [G1 row 13]
4. **Headless Claude reports plan utilisation as data.** Every stream-json turn carries a
   `rate_limit_event` with the five-hour and seven-day windows and reset times. That is a second
   source beside the statusline data planned in #14. A plan limit shows as `is_error: true` under
   `subtype: "success"`, and as a `StopFailure` hook. [G4 row 6]
5. **pi needs a one-turn model probe per account.** `auth check` said ready and the model list was
   long, but the provider refused several listed models on the plan login. [G2 real-model pass]
6. **One Codex daemon, socket and store per `CODEX_HOME` is confirmed**, and the daemon's lifecycle
   commands respect it. [G1 row 10]

## 4. What the results do not change

1. The recommendation is still provisional. G3 decides how D compares; the owner decides the
   preference in `REPORT.md` section 13, question 2.
2. G5 still decides whether pi can carry more of the work.
3. The nine "to be specified" items in `REPORT.md` section 10.9 all still stand. The gates supply
   evidence for items 3, 6, 7 and 9; they do not replace the spec.
