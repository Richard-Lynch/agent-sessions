# Owner answers that steer this research

## Round 1 (before scouting, 2026-12-13)

| #   | Question                                            | Answer                                                                                                                                                    |
| --- | --------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | What is multi-harness mainly for?                   | Quota spillover; vendor hedge; and custom features/behaviours — a harness set up the way the owner likes. (Not picked: best model per task, mixed crews.) |
| 2   | Which harnesses must the first version handle well? | Codex CLI and pi. This work is planning only.                                                                                                             |
| 3   | Phone/remote bar for non-Claude harnesses           | Whatever the harness offers natively is fine for now; different or better support comes later.                                                            |
| 4   | Native TUI or headless via protocol?                | Support both in the CLI, enabled/allowed per harness.                                                                                                     |
| 5   | Appetite for change                                 | Re-architect if the research says it is the better foundation.                                                                                            |

## Round 2 (after scouting)

| #   | Question                                                                                        | Answer                                                                                                                                                                                                                                                          |
| --- | ----------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Is the Claude app (Remote Control) a hard requirement as the phone surface for Claude sessions? | **Not required.** Open to one ccs-owned or third-party web/phone surface for every harness, with auth in front. (This puts adopting Agent of Empires, and headless Claude, back on the table.)                                                                  |
| 2   | Is a long-lived ccs daemon acceptable?                                                          | **Yes, one daemon**: owns headless children, subscribes to harness events, relays approvals, feeds notifications; CLI and MCP become its clients.                                                                                                               |
| 3   | Which logins to design spillover and pi around?                                                 | ChatGPT plan in Codex; ChatGPT plan in pi; API keys in pi; Claude plan in pi. Plus: "we may want to split out the pi adoption/setup and consider if we can/should just replace everything with it if that's possible and we can make the token costs work out". |
| 4   | How far should a ccs-owned front-end go?                                                        | Structured view, later: harness-neutral event model first; chat-style view an optional later phase.                                                                                                                                                             |
| 5   | How should draft issues land?                                                                   | As files under `docs/research/multi-harness/issues/` plus a PR with the report and spec; file on GitHub only on the owner's go.                                                                                                                                 |

Consequences for the research: (a) "adopt Agent of Empires" gets a deeper adopt-versus-build evaluation
(stream 7); (b) "pi as the only harness" gets its own feasibility and cost analysis (stream 8); (c) the
Claude-plan-in-pi answer is recorded as wanted by the owner, and the report states the policy and
billing facts found rather than dropping it.

## Added instruction (2026-12-13, during scouting)

If a clear winning design emerges after the Codex review: fully spec that design, write the plan and roadmap to get there, and draft issues with full requirements and context so they are ready to be picked up.

## Added direction (2026-12-13, during scouting)

- Unsure whether Claude has an RPC-style interface that should replace the tmux setup being adopted in another session: verify and compare (addendum in findings/06).
- A fully custom TUI is on the table if every expected harness can be driven through a structured stream (stream-json / RPC / app-server / ACP); any other ideas are on the table too.
- Overall bar: make this the best multi-harness setup possible for the owner's workflow and goals. The recommendation is judged against that, not against the smallest change to ccs.
