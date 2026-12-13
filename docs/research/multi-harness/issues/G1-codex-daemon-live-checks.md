# G1: Codex daemon live checks

Labels: `multi-harness`, `experiment`. Size: S (half a day). Needs the owner's permission to run
live Codex sessions on a ChatGPT login. Changes no product code.

## Why

Everything option B assumes about Codex was read from source (`openai/codex` main, 2026-12-13) and
published docs, never run. The installed CLI is 0.163.0; the source read was newer. This gate turns
those readings into observations, and decides three design points: whether a controller and a
person's TUI can share a live thread, what `stop` can promise, and how a Codex session calling the
ccs MCP server is identified.

Background: `docs/research/multi-harness/findings/01-codex.md`, `01a-codex-published-docs.md`,
and `REVIEW-codex.md` findings 1 and 2.

## Setup

1. A throwaway git repo under `~/code/scratch/`. Never a real project.
2. Record `codex --version` and whether the daemon is running
   (`codex app-server daemon version`). Upgrade Codex only if the owner agrees; record both versions
   if so.
3. A minimal JSON-RPC client script (Python, stdlib plus a WebSocket library added the repo's way,
   or through `codex app-server proxy` over stdio) kept in `logs/`.
4. Never print or copy `auth.json` or any token.

## Checks (each gets pass, fail or "differs", with the exact messages seen)

| #   | Check                                                                                                                                                                                         | Decides                                                     |
| --- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| 1   | Connect to `$CODEX_HOME/app-server-control/app-server-control.sock`, `initialize`, list the methods that work without `experimentalApi`                                                       | Direct socket or `proxy`; the stable subset on this version |
| 2   | Start `codex` in a terminal. Does the thread appear in `thread/loaded/list`? Repeat with the launch variants the source says fall back to an embedded server (`--no-daemon`, a `-c` override) | How ccs must launch so a session is never invisible         |
| 3   | From the script, `thread/resume` that TUI-owned thread while a turn runs. Are deltas and in-flight items received?                                                                            | Co-attach                                                   |
| 4   | From the script, `turn/steer` and then `turn/interrupt` on the TUI's running turn. What does the TUI show?                                                                                    | Send and interrupt from a controller                        |
| 5   | Trigger a command approval. Which connections receive the request? Answer from the script; does the TUI update (`serverRequest/resolved`)? Then answer from both at nearly the same time      | Approvals as data; races                                    |
| 6   | Trigger a request the source treats as human-only. Does a connection that did not declare the human-approval capability receive it? Can it answer?                                            | What a controller may never answer                          |
| 7   | `thread/unsubscribe` from the script while the TUI stays attached, and again with no TUI. Does the turn continue? When does the thread unload? Can another client still start a turn?         | What `detach` and `stop` can promise                        |
| 8   | Start a thread from the script (`thread/start`, `turn/start`), then open it with `codex resume <id>` in a terminal mid-turn                                                                   | Headless start with a person joining later                  |
| 9   | Restart the daemon mid-turn (`codex app-server daemon restart`). What survives, what does a client see?                                                                                       | Recovery. Self-update mid-turn is deferred: it would upgrade the real daemon and needs the owner |
| 10  | Two `CODEX_HOME` directories side by side (the second may be API-key or logged out): two daemons, two sockets, no cross-talk                                                                  | Accounts                                                    |
| 11  | Register a tiny logging MCP server with `codex mcp add`; call one tool from two different threads. Does the request metadata carry a distinct `threadId` and `sessionId` for each?            | Caller identity                                             |
| 12  | Can a thread be started with per-thread configuration that reaches an MCP server (for example a per-thread credential in the server's environment or arguments)?                              | Whether a per-session credential is possible                |
| 13  | `account/rateLimits/read`: record the shape (redact identifiers)                                                                                                                              | Feeds N3 and N4                                             |
| 14  | `codex queue --thread <id> --message "…"` on an idle and on a busy thread                                                                                                                     | A zero-code send path                                       |

## Output

`docs/research/multi-harness/gates/G1.md`: versions, the table above with results and evidence, and
a short "what this changes in the design" list against `REPORT.md` sections 10.3, 10.5 and 10.8.
The client script stays in `logs/`.

## Done when

All fourteen rows have a result, and the three decisions (co-attach, what `stop` promises, caller
identity) each have a one-line answer.
