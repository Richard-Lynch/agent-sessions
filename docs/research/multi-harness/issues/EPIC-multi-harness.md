# Epic: multi-harness — Codex and pi alongside Claude Code

Labels: `enhancement`, `multi-harness`

## Why

The owner wants ccs to manage sessions on more than one harness, for three reasons: quota spillover
(keep working when one plan's limits run out), a vendor hedge, and a harness (pi) set up their own
way. Research (`docs/research/multi-harness/REPORT.md`) found that for this owner several harnesses
are how the quota works: Claude plan quota is reachable only through Claude Code or the Agent SDK on
the owner's own login, while the ChatGPT plan is usable from both Codex and pi.

## State of the decision

Two designs survive and the choice is **not made**:

- **B, a ccs control plane**: a ccs daemon and one driver per harness on that harness's own control
  surface (Claude's background daemon, Codex's app-server daemon, pi's RPC mode and extensions).
  Preferred if the live checks pass and the owner values owning a small engine.
- **D, adopt Agent of Empires** as the engine, with ccs as a companion (usage-aware allocator,
  keepalive, account shims, mailbox). Faster; shallower on Codex and pi; a large, fast-moving
  dependency.

The report's section 7.2 compares them at the same end state; section 9 defines the gates that
decide.

## What is in this epic now

| #   | Issue                                 | Purpose                                                           |
| --- | ------------------------------------- | ----------------------------------------------------------------- |
| 1   | N1 unidentified MCP caller            | Remove a planned rule that is unsafe once a second harness exists |
| 2   | #59 MCP parity (existing)             | One row type; add `harness` and the state's source to it          |
| 3   | N3 Codex threads and quota, read only | First slice of usage-aware choice across harnesses                |
| 4   | N4 quota model                        | How accounts, auth routes, billing and quota limits relate        |
| 5   | G1 Codex daemon live checks           | Confirms or corrects everything B assumes about Codex             |
| 6   | G2 pi live checks                     | Same for pi                                                       |
| 7   | G3 AoE trial                          | Measures option D on the same tasks                               |
| 8   | G4 Claude headless checks             | Sizes a later headless Claude mode                                |
| 9   | G5 pi on the ChatGPT plan for a week  | Measures how much work pi can carry                               |
| 10  | G6 Paseo trial (optional)             | Decides whether a mixed design is worth evaluating                |

## What is deliberately not in this epic yet

The build itself. After the gates: if B, the real spec (nine items listed in the report's section
10.9) and then slices in the order of section 12.2; if D, the companion work in section 12.3.

## Done when

1. Every mandatory gate (G1 to G5) has a written result in `docs/research/multi-harness/gates/`; G6 is optional and may be recorded as skipped.
2. The owner has chosen B or D with those results in hand.
3. N1, N3 and N4 are merged.
4. The follow-up epic for the chosen design is filed.

## Decisions for the owner

1. May the live gates run (they start real sessions; G3 installs a tool that edits agent settings)?
2. If the gates leave it close: owning a small engine, or a working setup in weeks?
3. A Claude plan login inside pi: warn and never pick it automatically, refuse it, or ignore it?
