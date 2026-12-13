# G2: pi live checks

Labels: `multi-harness`, `experiment`. Size: S (half a day to a day). Needs the owner's permission
to install pi and to sign it in (ChatGPT plan through pi's `openai` route, or an API key). Changes
no product code.

## Why

pi is not installed here; everything known about it was read from source
(`earendil-works/pi` 1.10.0). Option B's pi design rests on two unrun things: RPC mode, and an
extension that lets ccs observe and steer a TUI session. The review also found that the extension
needs a real protocol and that a session can be replaced under a running process.

Background: `docs/research/multi-harness/findings/02-pi.md`; `REVIEW-codex.md` finding 6.

## Setup

1. Install pi the way its README says, in a way that is easy to remove; record the version. Node
   22.19 or later is required.
2. A dedicated agent directory (`PI_CODING_AGENT_DIR=<scratch dir>`), so nothing touches a real
   setup. A throwaway git repo to work in.
3. Sign in with the `openai` route (Sign in with ChatGPT) or an API key. **Do not use the Anthropic
   subscription login**: it identifies itself as Claude Code, which Anthropic's terms prohibit.
4. Never run `pi auth print-api-key`, `print-bearer-token` or `auth check --credentials`; they
   print secrets.

## Checks

| #   | Check                                                                                                                                                                                                                                   | Decides                                           |
| --- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| 1   | `pi --mode rpc --session-id <id>`: `prompt`, then `steer` and `follow_up` while it runs; watch for `agent_settled`; `get_state`, `get_entries {since}`; `clear_queue` then `abort`                                                      | The headless host                                 |
| 2   | Close the RPC child's stdin; send SIGTERM; kill the parent abruptly. What happens to the child and the session file?                                                                                                                    | Child ownership when `ccsd` dies                  |
| 3   | A prototype extension (one TypeScript file, kept in `logs/`): on `session_start` connect to a local socket and register (session id, file, cwd, pid); report `agent_start`, `agent_settled`, `ui_prompt_start`, `ui_prompt_end`, errors | Whether the extension route works at all          |
| 4   | Through that extension, from outside: send a user message as steer and as follow-up into a TUI running in tmux; interrupt; shut down                                                                                                    | Send without typing                               |
| 5   | In the TUI, run `/new`, `/resume`, `/fork` and reload extensions. What events fire? Does the extension still know which session it is in?                                                                                               | Session-generation handling in the protocol       |
| 6   | Kill and restart the listening side while pi runs. Can the extension reconnect and send a state snapshot?                                                                                                                               | Reconnect design                                  |
| 7   | Start a second pi process on the same session file while the first runs                                                                                                                                                                 | What ccs must guard itself (pi has no lock)       |
| 8   | A prototype permission gate extension: block a tool call, raise a request with its own id to the socket, accept allow or deny from outside. Compare with what `ui_prompt_start` exposes (kind and title only)                           | Whether remote approvals are possible in TUI mode |
| 9   | Fallback without the extension: `tmux send-keys` Enter-to-steer, `capture-pane`; note the extended-keys setting pi's tmux doc requires                                                                                                  | The terminal fallback                             |
| 10  | `pi mcp add` a tiny logging MCP server. What identifies the calling session to the server (environment, arguments, nothing)? Is it still right after `/new`?                                                                            | Caller identity for pi                            |
| 11  | `pi auth check --provider <p> --json` as a health probe; `--approve` versus `--no-approve` in a repo with a `.pi/` directory                                                                                                            | Launch flags ccs must pass                        |
| 12  | Is busy or idle inferable from the session JSONL alone?                                                                                                                                                                                 | Listing sessions ccs did not start                |

## Output

`docs/research/multi-harness/gates/G2.md`: version, results with evidence, the prototype files in
`logs/`, and a proposed outline of the extension protocol (registration, snapshot, heartbeat,
acknowledged commands, reconnect, session replacement) based on what was seen.

## Done when

All rows have a result, and there is a one-line answer each for: can ccs steer a pi TUI session
without typing; can approvals be answered remotely in TUI mode; how is a pi MCP caller identified.

## Afterwards

Leave pi installed only if the owner wants it for G5; otherwise remove it and the scratch agent
directory.
