Verdict: strong research; section 10 is not ready to become an implementation spec.
Coverage: the request is substantially covered, with useful intermediate findings.
Accuracy: core protocol claims hold; several lifecycle, identity and approval assumptions need correction.
Recommendation: B is plausible, but there is **no clear winner yet** over AoE plus a companion.
Next: fix the P1 findings and run balanced decision gates before committing to the daemon build.

## Findings

References below use `R` for [REPORT.md](~/code/agent-sessions/.claude/worktrees/research-other-harness/docs/research/multi-harness/REPORT.md), `Fxx` for its numbered findings files, `S/` for `python/src/agent_sessions/`, and clone paths relative to `~/code/open-source/`. Checked Codex, pi and AoE clone SHAs match the findings. Policy and pricing checks use the saved findings; I did not independently fetch their linked pages.

1. **P1 — §10.9: Codex caller identity was not researched far enough.**
   The inspected Codex source already adds `threadId` and `sessionId` to MCP tool-call `_meta`, including overwriting stale values. The report instead treats per-thread identity as undiscovered and proposes account-wide read access. That unnecessarily weakens the proposed default and creates a false blocker for crew. Conversely, pi’s documented `PI_SESSION_ID` injection applies to shell tools; it is not automatically available to an MCP subprocess.

   **Evidence:** R483–488; F01:111–115 does not pursue MCP caller metadata; `codex/codex-rs/core/src/mcp_tool_call.rs:705,1703`; `mcp_tool_call_tests.rs:2204`; `pi/packages/coding-agent/docs/environment-variables.md:20,49`; MCP spawning in `src/extensions/mcp/runtime.ts:128`.

   **Change:** investigate Codex request metadata before choosing the fallback. Authenticate the transport/account separately—metadata alone is not an authorization credential. Test two threads calling one MCP server. For pi, use explicit scoped registration or credentials. An unidentified caller cannot meaningfully receive “read its own session”: deny session access until identity is established. Distinguish the unsafe **planned crew rule** from today’s deliberately broad MCP tools.

2. **P1 — §§9, 10.2, 10.5–10.6: Codex “stop” does not satisfy the interface contract.**
   `turn/interrupt` followed by `thread/unsubscribe` interrupts work and removes this connection’s subscription. It does not guarantee that the thread is stopped, unloaded or prevented from accepting another turn from its TUI. Other subscribers remain. This contradicts `stop()` returning only when “verifiably stopped.” The fallback in §9—reverse which client creates the thread—also does not resolve an unproven second-client attach capability.

   **Evidence:** R249–250, 318–320, 373, 408; F01:246 repeats the same mistaken mapping; `codex/codex-rs/app-server/src/request_processors/thread_processor.rs:1301`; `thread_lifecycle.rs:75` delays eviction and preserves owned subscriptions.

   **Change:** separate **interrupt turn**, **detach controller**, **unload runtime**, and **prevent further managed execution**. Specify which meaning `ccs stop` promises per driver. Model co-attach per runtime/mode, not as a harness-wide boolean. A ccs conversation lock cannot enforce single-writer against an independently launched pi process.

3. **P1 — §§7.1, 8–9: the matrix compares B’s intended future against competitors’ present gaps.**
   Option D explicitly includes the ccs allocator companion, yet receives `0` for spillover because AoE lacks allocation internally. B receives `++` for allocation that is also unbuilt. AoE and pi-only are penalised for dependency on one manager, although provider hedge and manager ownership are separate concerns. Pi extensions remain available under AoE; pi-only is particularly customisable. Existing-spec compatibility rewards sunk work. “Rust project we could not patch” is an assumption, not an owner constraint.

   **Evidence:** R178, 189–200, 221–243; F07:18–20, 193–203, 269–293 explicitly recommends adoption; owner goals in `DECISIONS.md:7,36`.

   **Change:** score equal end states and show today versus after companion work. Give weights to owner goals, confidence to each score, and comparable implementation/maintenance ranges. Evaluate **AoE hosting plus selected ccs native controls** as a hybrid. Replace “any AoE gate fails → B confirmed” with a remediation-cost comparison.

4. **P1 — §§10.4, 10.9: approvals and permission ceilings are underspecified and partly incompatible with the sources.**
   A universal `--once|--always|--deny` does not describe all native decisions. Codex has human-only approvals requiring an experimental capability and one-time decisions. Pi UI requests include confirmation, selection, input and editor requests. These are not interchangeable approvals. A single permission ordinal also cannot faithfully order filesystem access, network access, OS sandboxing, tool permissions and unattended approval.

   **Evidence:** R350–353, 410, 494–495; F01:144–148; `codex/codex-rs/app-server-protocol/src/protocol/v1.rs:46`; `app-server/src/request_processors/initialize_processor.rs:146`; `pi/packages/coding-agent/src/modes/rpc/rpc-types.ts:252,293`.

   **Change:** use typed requests with native IDs, supported decisions, scope, expiry and responder requirements. Preserve human-only restrictions through crew. Define a capability/policy vector for worker ceilings; refuse incompatible combinations. Specify races between human and ccs responses, reconnect replay and already-resolved requests.

5. **P1 — §10.8: one billing pool per pi account is insufficient.**
   A pi agent directory can contain several providers and auth routes, and a running session can change model/provider. `{harness, home, billing, pool}` cannot describe that without imposing an unstated restriction. Global plan headroom also does not establish pi headroom when pi has its own weekly app cap. “Spillover between them buys nothing” is too absolute: changing clients cannot replenish a depleted shared pool, but can avoid a client-specific cap.

   **Evidence:** R162–164, 454–473; F08:49–61; F08b:82–89; `pi/packages/coding-agent/docs/environment-variables.md:28,32`.

   **Change:** distinguish provider identity, auth route, billing relationship, shared quota constraints and per-app constraints. Bind each launch to these explicitly and handle subsequent model changes. Rename existing allocation “pools” versus billing pools. Specify stale/unknown readings, concurrent allocation, model eligibility and explicit paid fallback budgets.

6. **P1 — §§10.6–10.7: the pi extension is feasible, but the proposed TUI approval relay does not exist as described.**
   `ui_prompt_start` exposes kind/title, without a request ID, options, message body or resolver. The RPC UI protocol provides IDs and responses; the TUI lifecycle event does not. Reporting three events also misses `ui_prompt_end`, errors, reconnect state and session replacement. `/new`, `/resume`, `/fork` and reload can change the session behind the same process.

   **Evidence:** R404, 410, 437–445; F02:123–131; `pi/packages/coding-agent/src/core/extensions/types.ts:1088`; `docs/extensions.md:393,512,529`; RPC types at `src/modes/rpc/rpc-types.ts:252`.

   **Change:** specify a versioned extension protocol with registration authentication, snapshots, heartbeat, acknowledgements, reconnect and session-generation changes. Give the ccs permission gate its own resolvable request protocol. Do not promise generic remote answers to arbitrary TUI dialogs. Treat the gate as approval policy, not an OS sandbox.

7. **P1 — §§10.1, 10.7, 10.12: daemon reliability is largely left to the implementer.**
   Launchd restarting `ccsd` does not recover owned pipes, identify orphaned children, reconcile an ambiguous launch or prevent duplicated sends. The report does not define the difference between daemon crash, clean restart, host reboot and driver disconnect. Codex can update independently of both ccs and the installed CLI.

   **Evidence:** R281–287, 427–435, 517–523; F01:292–295; `codex/codex-rs/app-server-daemon/README.md:48,75,108`. F07:54–57 describes detached workers and recovery machinery already present in AoE.

   **Change:** specify durable operation IDs, lifecycle reservations, recovery generations, child ownership, startup reconciliation, retry rules and shutdown budgets. Choose and enforce a CLI/server/schema compatibility policy. Explicit remote connections should fail visibly rather than silently create embedded Codex runtimes.

8. **P1 — §§10.4, 10.10: an event bus is not yet a durable conversation model.**
   `message(role,text,cursor)` omits item identity, partial versus completed output, tool activity, branches, retries, compaction and replay ordering. Claude polling can yield useful state transitions; it does not automatically yield a reliable event history. `event` versus `poll` also says nothing about freshness. The proposed vocabulary is not “already ccs’s”: today it includes `waiting`, `shell` and `dead`.

   **Evidence:** R340–348, 419–425, 505–506; F00:69–73; `S/claude/state.py:20`; F06:195,203; F02:31,35.

   **Change:** separate authoritative native history from ccs observations and notifications. Specify event IDs, source timestamps, generations, replay gaps, resynchronisation and branch-aware cursors. Preserve unknown/stale states and revalidate before acting. Define Claude’s minimum polling implementation now; keep rich conversation rendering conditional on adequate data.

9. **P1 — §§10.2–10.3, 10.11: the identity migration is not specified.**
   Adding `harness="claude"` and copying today’s key to `native_id` does not explain new ccs IDs, existing user references, locks, keepalive bindings, debug files, old MCP results, conflicts or untracked native sessions. `host` is also ambiguous: a saved resume preference belongs in the durable record; an observed current runtime belongs in discovery.

   **Evidence:** R291–320, 324–336, 510–513; `S/sessions.py:1,33,44,109`; `S/keepalive.py:3,31`; F00:79–81,323–330.

   **Change:** define versioned storage and an idempotent, recoverable migration with compatibility aliases. State uniqueness as at least `(harness, account/store, native_id)`. Specify adoption and deduplication without minting a new identity on each scan. Separate preferred execution host from observed runtime and attached UI surfaces.

10. **P1 — §§1, 6–8: the report turns policy interpretation into a categorical exclusion.**
    The saved evidence supports a strong warning about pi’s Anthropic OAuth identity. It does not independently settle the owner’s personal use of Paseo/T3 with their own installed Claude binary and login. F06 calls that interpretation unresolved; F07 still marks the adoption candidates’ SDK terms unresolved. R treats E as disqualified while allowing personal SDK use under B.

    **Evidence:** R24–25, 142–146, 210, 230–231; F06:209–210; F07:389–391; F08a:90–104,123–140,157.

    **Change:** distinguish technical authentication, billing evidence, developer distribution restrictions and personal-use interpretation. Mark the latter unresolved consistently. Do not dismiss E on that basis alone; also compare keeping ccs’s native Claude path beside an adopted engine for Codex/pi.

11. **P1 — §6: the cost study supports retaining Claude quota, not the universal rejection of pi-only.**
    The report's figure is an API-equivalent estimate for observed Claude traffic. It is not a measured pi bill or a demonstrated lower bound on pi’s cost. A ChatGPT-plan-backed pi workflow is a different scenario, and the report acknowledges that its capacity is unknown. The claimed failure applies to reproducing this workload at those API prices.

    **Evidence:** R148–160; F08:118–161 explicitly states token counts would differ in pi and plan tiers are unverified; F08b:105–110 leaves capacity unknown.

    **Change:** narrow the conclusion. Keep Claude Code by default while measuring representative tasks, quality, sub-agent replacement and ChatGPT-plan capacity in pi. Add that measurement to the decision gates. Preserve the aggregation/calculation script as an auditable artifact when the author resumes work.

12. **P1 — §10.5: the advertised interface omits capabilities the rest of the spec requires.**
    There is no approval-response method, usage method, fork/rename operation, permission mapping or explicit handoff operation, despite corresponding flags and roadmap promises. Subscription lifetime, callback concurrency, errors, cancellation and idempotency are unspecified. “Sketch, not final signatures” accurately describes its readiness.

    **Evidence:** R355–396 versus R350, 410–414, 463, 494 and section 11; F00:355–394 has a broader derived interface.

    **Change:** write operation contracts before issues: inputs, ownership, authorization, preconditions, side effects, completion evidence and failures. Make capabilities conditional on version, host and extension availability. Specify how approval callbacks can execute while another lifecycle operation is pending.

13. **P1 — §§9, 11–12: the roadmap postpones value and overstates what M0/tests establish.**
    Quota allocation—the first owner goal—arrives after the daemon and both full drivers. Renaming is placed on the critical path without a technical necessity. Section 11 requires #59 before column work, but M1 omits it. Recorded fakes cannot by themselves validate live behavior against future releases. “M0 settles every unverified claim” is false.

    **Evidence:** R247–256, 517–523, 540–566; F02:174 recommends useful pi integration before the RPC supervisor.

    **Change:** put supported-version and identity spikes first, then Codex read/quota allocation and a pi TUI extension slice. Decide on M2 after those and the AoE trial. Include #59 explicitly; keep cosmetic rename work off the architectural critical path. Add real pinned integration tests and crash/race tests, alongside schema/fake tests. Treat policy changes as monitoring, not a short pass/fail experiment.

14. **P2 — §§1, 7, 13: the owner-facing decision is buried in a reference manual.**
    The numbered opening helps, but enormous tables are difficult on a phone. “Build B” competes with “switch to D if the trial passes.” Seven owner questions mix strategic decisions with daemon naming and implementation scheduling. Some “security hole” wording makes a planned rule sound deployed.

    **Evidence:** R20–26, 187–212, 216–217, 568–586; current MCP guards documented in `S/mcp_server.py:7`.

    **Change:** lead with three numbered statuses: recommendation provisional, evidence gates outstanding, decisions needed. Present one strategic choice at a time. Move naming and internal scheduling into the eventual issues; keep wide technical matrices as reference material.

## Spec coverage

| Requested element | Assessment | Sections checked |
|---|---|---|
| What to build per harness | **Partly satisfies** | §§3,5,10.5–10.7: useful mappings; important driver and extension contracts remain undefined. |
| How each harness fits the design | **Satisfies** | §§3,5,10.2 clearly distinguish native services, TUIs and owned children. |
| What each replaces or owns | **Satisfies** | §5 is particularly useful; preserves cross-harness responsibilities. |
| Whether an existing product should be adopted | **Partly satisfies** | §§7–9 and F07 examine real alternatives, but scoring and policy exclusions favour B unfairly. |
| Designs, pros/cons and comparisons | **Partly satisfies** | §7 covers the main families; lacks comparable end states, weighted priorities and adoption hybrids. |
| Recommended option | **Satisfies** | §8 is explicit and explains its reasoning. Confidence exceeds the evidence. |
| Design convertible into a feature | **Partly satisfies** | §10 is a strong outline, not an issue-ready contract. |
| Intermediate artifacts/findings | **Satisfies** | §15, BRIEF, DECISIONS and findings provide substantial traceable research. |
| Quota spillover, vendor hedge, custom workflow | **Partly satisfies** | §§6–8,10.8 address all three; quota/account semantics and the economic decision remain incomplete. |
| Both native TUI and headless modes | **Partly satisfies** | §§10.2,10.6: sensible plan, but handoff/stop guarantees are unresolved and Claude headless is deferred. |
| Consider pi replacing everything | **Partly satisfies** | §6/F08 seriously investigate it; API-equivalent cost is overgeneralised to subscription-backed alternatives. |
| Consider a custom TUI | **Satisfies** | Option G and §10.10 reasonably defer it, consistent with DECISIONS. |
| Roadmap and draft issues after a clear winner | **Appropriately conditional** | §§11–12 supply sequencing. Full issue drafts are not yet due under the owner’s conditional instruction. |

## Accuracy checks

`C/` below means `codex/codex-rs/`; `P/` means `pi/packages/`. “Confirmed” means source inspection, not live verification.

| Report claim | Result | Findings and checked evidence |
|---|---|---|
| §3/§10.6: Codex lifecycle, read, steer, interrupt and quota methods exist | **Confirmed** | F01:120–137; `C/app-server-protocol/src/protocol/common.rs:604,610,955,986,1198,1211,1217,1541`. |
| §3: Codex control socket path, WebSocket transport and private access | **Confirmed** | F01:91–95; `C/app-server-transport/src/transport/mod.rs:56`; `transport/unix_socket.rs:69`; daemon README:22. |
| §3: TUI automatically shares a daemon per home | **Inexact** | F01:96–101 documents exclusions. `C/tui/src/startup_orchestration.rs:666` makes attachment conditional; daemon README:25–28 permits embedded fallback. |
| §§1,3: several clients can subscribe to one running Codex thread | **Confirmed** | F01:34–36; `C/app-server/src/thread_state.rs:582,783`. |
| §1: approvals go to subscribed clients | **Inexact** | F01:34–36 is also too broad. Human-only requests filter eligible connections: `C/app-server/src/outgoing_message.rs:535,821`; initialization capability at `request_processors/initialize_processor.rs:146`. |
| §§1,10.7: ordinary local `codex exec` runs in-process, outside the shared daemon | **Confirmed, qualified** | F01:102–104; `C/exec/src/lib.rs:1149`. HEAD also supports external servers: `lib.rs:295`; `exec/src/remote.rs:11`. |
| §1: nothing can list, steer or stop `codex exec` work | **Inexact** | F01:257–259 itself says stored exec history is listable. Lack of shared-daemon live control is the supported claim; HEAD’s remote-exec route is another exception. |
| §10.6: interrupt plus unsubscribe constitutes verified stop | **Wrong** | F01:246 repeats it. `C/app-server/src/request_processors/thread_processor.rs:1301` only removes this subscription; `thread_lifecycle.rs:75` controls later eviction. |
| §10.7: shared daemon inherits its startup environment | **Confirmed** | F01:292–295; `C/app-server-daemon/README.md:22–28`. |
| §§10.7,10.9: therefore per-thread environment/identity has no available route | **Inexact** | F01 does not substantiate this exclusion. Thread-specific config exists at `C/app-server-protocol/src/protocol/v2/thread.rs:112`; loaded at `request_processors/thread_processor.rs:1631`; MCP config supports explicit env at `C/config/src/mcp_types.rs:691`. Feasibility requires a targeted test. |
| §10.9: Codex per-thread MCP caller identity is undiscovered | **Wrong at inspected SHA** | F01 omits this surface. `C/core/src/mcp_tool_call.rs:705,1703` adds `threadId`/`sessionId`; tests at `mcp_tool_call_tests.rs:2204`. Authentication remains separate. |
| §3: pi RPC has prompt, steer, follow-up, abort and incremental entries | **Confirmed** | F02:15,18,35–38; `P/coding-agent/src/modes/rpc/rpc-types.ts:20,65`. |
| §3: pi `agent_settled` signals completed automatic continuation | **Confirmed** | F02:15,125; `P/coding-agent/src/core/extensions/types.ts:1081` explicitly excludes pending retry, compaction and queued continuation. |
| §§3,10.7: pi extensions can observe lifecycle and inject/control work | **Confirmed** | F02:123–129; `P/coding-agent/src/core/extensions/types.ts:385,389,1722,1818`. |
| §10.6: pi TUI prompt events suffice for remotely answering dialogs | **Wrong as mapped** | F02:125–131 establishes observation, not a generic response channel. `P/coding-agent/src/core/extensions/types.ts:1091` lacks IDs/resolvers; RPC types:252,293 provide a separate protocol. |
| §3: pi has built-in MCP | **Confirmed** | F02:133–139; `P/coding-agent/docs/mcp.md:3,32,289,295,301`, including replacement and SDK caveats. |
| §6: pi Anthropic OAuth sends Claude Code identity headers/system text | **Confirmed** | F02:145; F08:22–24; `P/ai/src/api/anthropic-messages.ts:110,1206,1218,1404`. Policy consequences are interpretation of saved vendor text. |
| §10.9: pi exposes `PI_SESSION_ID` to the MCP caller | **Inexact** | F02:35 identifies tool environment. `P/coding-agent/docs/environment-variables.md:22,49` limits automatic injection to shell tools; MCP transport setup is `src/extensions/mcp/runtime.ts:128`. |
| §4: `core.py` reaches deeply into `claude/`; it is not an adapter seam | **Confirmed** | F00:16–21,228–258; `S/core.py:24,55,65,96,115`; `S/accounts.py:39`; `S/claude/__init__.py:3`. |
| §10.4: proposed state vocabulary is already ccs’s | **Wrong** | F00:70; `S/claude/state.py:20` has `waiting`, `shell`, `dead`, and no `blocked` member. |
| §6: observed Claude traffic has the stated API-equivalent cost | **Confirmed against findings only** | F08:118–142 supplies method and totals. Actual pi cost, plan capacity and the original calculation were not independently reproduced. |
| §§1,7: Paseo/T3 subscription use is categorically ruled out by the evidence | **Inexact** | F08a:90–104 supports restrictions on developers; F06:210 and F07:391 leave personal SDK use unresolved. |
| §7: AoE structured control uses pinned ACP adapters rather than native Codex/pi drivers | **Confirmed** | F07:15–17,75,90; `agent-of-empires/acp-worker/adapters/{codex-acp,pi-acp}/package.json`. |
| §8: AoE lacks internal usage-aware allocation, but a companion seam exists | **Confirmed** | F07:18–22,197; `agent-of-empires/docs/guides/configuration.md:441,462,468`. This weakens the matrix’s advantage for B. |
| §3: opencode has a shared server, HTTP/events and an experimental API | **Confirmed against findings** | F03:19–25,39–41,48–64. Account isolation and experimental endpoints make “thin client” a transport description, not a complete effort estimate. |

The material report/findings discrepancies are the stronger exclusion of Paseo/T3, the blanket rejection of pi-only economics, and the reversal of F07’s adoption recommendation without a balanced comparison. Some errors—especially Codex stop semantics—are inherited from the findings rather than contradictions between files.

## On the recommendation

There is **no clear winner yet**. B is my preferred architecture **if native Codex co-control proves reliable and ownership is worth the build**.

Its strongest argument is precise native control of the owner’s first targets. Its weakest arguments are that allocation requires B, or that an open-source manager defeats vendor hedge.

The strongest adoption case is AoE plus ccs allocation, keepalive and mailbox policy: most hosting, recovery, worktree, CLI/MCP and phone machinery already exists. Its allocator hook is documented. Those savings deserve more weight.

AoE’s macOS Codex limitations, terminal send behavior and adapter depth are real concerns. They require measured comparison, not an automatic rejection after any trial failure.

Paseo also remains viable for Codex/pi, potentially beside ccs’s existing Claude path. The report excludes that combination too quickly.

The B estimate is not demonstrably false, but **6–15 weeks is not defensible as a reliable full-scope estimate yet**. Recovery, identity, approvals, migration and the permission gate are substantial unpriced work.

Approve the experiments and a narrow useful integration slice; do not yet approve the full daemon program.

## Recommended changes to the design

1. **Write the decision contract first.** Weight quota allocation, native TUI/headless support, custom behavior, safety and ownership cost. Compare B, AoE companion and a mixed adoption design against the same acceptance criteria.

2. **Expand M0 before M2.** Test Codex MCP metadata, explicit connection/no-fallback behavior, ordinary and human-only approvals, two-client races, unsubscribe semantics, daemon restart and two isolated homes. Test pi reload/session switching, duplicate writers, extension reconnect and gate behavior. Run AoE against equivalent tasks.

3. **Deliver allocation early.** Add Codex discovery/quota reads and launch selection before completing pi RPC hosting. Measure pi’s ChatGPT-plan capacity separately from Claude API-equivalent spend.

4. **Separate conversation, execution and surface.** Keep stable ccs identity, native identity/store, execution generation, preferred host and attached clients distinct. Declare co-control only for compatible runtimes.

5. **Define lifecycle promises.** Give interrupt, detach, stop, resume and handoff distinct semantics. Include cancellation, bounded waits, ambiguity and crash recovery.

6. **Finish authorization before cross-harness writes.** Bind caller metadata to an authenticated transport and scoped credential. Define identity changes on pi session replacement. Resolve the contradiction between minting credentials in §10.9 and “creates none” in §10.13.

7. **Replace the permission ordinal.** Model filesystem/network access, sandboxing, approval requirements and tool grants separately. Preserve human-only requirements.

8. **Specify the pi bridge and gate as real components.** Version their wire protocol; define registration, snapshots, heartbeat, acknowledgements, reload, timeouts and local/remote approval arbitration.

9. **Define quota constraints and billing routes.** Represent shared plan limits plus app/model-specific limits, freshness and unknown readings. Handle provider changes and explicit paid fallback.

10. **Specify persistence and migration.** Include schema versions, old-ID aliases, keepalive/lock migration, raw argv preservation, recovery and foreign-session adoption.

11. **Make events recoverable.** Define stable item IDs, epochs, ordering, cursors, resync and retention. Start Claude with honest polling observations; do not promise a complete conversation stream from them.

12. **Replan and re-estimate by acceptance-tested slices.** Put #59 explicitly into foundations; remove naming from the technical critical path. Split pi TUI integration from RPC ownership. Add daemon fault tests and pinned real integration tests before counting replay fixtures as drift protection.
