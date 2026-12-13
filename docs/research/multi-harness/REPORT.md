# Multi-harness support for agent-sessions: research report and design

Date: 2026-12-13. Status: **reviewed by Codex; recommendation provisional** (section 14 records the review and what changed). Scope: research and design only. No code was changed, nothing was installed, no session of any harness was started. Evidence is in `findings/` (index in section 15); every claim there carries a source mark.

**Update after the first gates: G1 (Codex daemon), G2 (pi) and G4 (Claude headless) have run; G3, G5 and G6 have not.** Results are in `gates/` (index: `gates/README.md`). No blocker for option B was found in what was tested; a Codex TUI joining a turn already running is unresolved. The choice between B and D is still not made. Sections 8 and 9 record the results; `gates/README.md` lists what they change in section 10. The rest of this report is as written before any gate ran, so where sections 1 to 7 and 10 say "not run" or "by source reading" about Codex, pi or Claude headless, read the gate files for what was since observed.

## 1. Bottom line

**Status**

1. **There is no clear winner yet.** Two designs survive: build a ccs control plane with native drivers (option B, preferred), or adopt Agent of Empires as the engine with ccs as a companion (option D). The choice rests on things nobody has run. Section 9 lists the checks that decide it.
2. **Because there is no clear winner, the full design-and-issues package was not written for either.** What is drafted instead (`issues/`): the decision gates, and the pieces of work that are needed whichever way it goes.
3. **Decisions needed from the owner** are in section 13 (three, numbered).

**What the research established**

4. The three harnesses that matter each already have a control plane, in different shapes: Claude Code has a background daemon and a headless stream; Codex has a per-account JSON-RPC daemon that several clients can share; pi has a per-process RPC mode and in-process extensions. opencode is a session server for itself. Nothing common covers all of them without losing something: terminal hosting loses state, steering and approvals as data; the common protocol (ACP) loses the native TUI, steering, quota and second-client attach.
5. **Claude plan quota is reachable only through Claude Code or the Agent SDK on the owner's own login.** In pi, the Claude subscription login identifies itself as Claude Code (which Anthropic's terms prohibit) and pi's own warning says it bills per token. The ChatGPT plan is officially usable in pi and shares one pool with Codex. So for this owner, more than one harness is how the quota works, not a preference.
6. Reproducing the last 30 days of Claude Code traffic at API list prices would cost many times the price of the plans (the measured figures are withheld from this public copy). That is the cost of moving _this Claude workload_ to API billing. It is not a measured pi bill, and it says nothing about what a ChatGPT plan would absorb in pi; that needs a measured week.
7. No existing tool should simply replace ccs today, but Agent of Empires comes close enough that adopting it is a real option, and Paseo is a candidate for Codex and pi beside ccs's own Claude path.

**What to do first, whichever design wins**

8. Run the decision gates (section 9).
9. Fix the planned crew rule that would treat any MCP caller that is not Claude Code as the owner, before any second harness can register the ccs MCP server.
10. Read Codex's quota and threads into ccs's list and account views. Usage-aware choice across harnesses is the owner's first goal and is ccs's job under both surviving designs.

## 2. What was asked and how it was researched

The request: what it takes to support several harnesses (Codex, pi, opencode and others) in this
repo; how they fit the design; whether any of them, or an existing tool, already does all of this;
possible designs with a comparison, a recommendation and a design spec that can become a feature.

| #   | Stream                               | Method                                                                                 | File                                             |
| --- | ------------------------------------ | -------------------------------------------------------------------------------------- | ------------------------------------------------ |
| 0   | ccs today and its Claude coupling    | Read all 10.5k lines and the open specs (#13, #14, #25, #26, #46-#55, #57-#59)         | `findings/00-current-architecture.md`            |
| 1   | Codex CLI                            | Source at `openai/codex` main, installed 0.163.0 `--help`, published docs              | `findings/01-codex.md`, `01a-…`                  |
| 2   | pi                                   | Source at `earendil-works/pi` 1.10.0 and its docs                                      | `findings/02-pi.md`                              |
| 3   | opencode                             | Source at `anomalyco/opencode` 2.5.1                                                   | `findings/03-opencode.md`                        |
| 4   | Other harnesses, ACP, front-ends     | Registry, specs, 22 clones, docs                                                       | `findings/04-other-harnesses-and-protocols.md`   |
| 5   | Existing managers                    | 45 tools surveyed, 8 read in source                                                    | `findings/05-existing-managers.md`               |
| 6   | Claude Code baseline                 | Current docs and `--help` of 2.1.311                                                   | `findings/06-claude-code-baseline.md`            |
| 7   | Adopt versus build                   | AoE, T3 Code, Paseo in source and docs                                                 | `findings/07-aoe-adopt-vs-build.md`              |
| 8   | pi as the only harness; money, terms | Vendor pricing and policy pages; token totals from local transcripts (no content read) | `findings/08-pi-as-only-harness.md`, `08a`-`08c` |

Owner answers that steered the work are in `DECISIONS.md`. The ones that matter most: the goals are
quota spillover, a vendor hedge and a harness set up the owner's way; first targets are Codex and
pi; both native TUI and headless modes are wanted per harness; the Claude app is **not** required as
the phone surface; a long-lived ccs daemon is acceptable; re-architect if it is the better
foundation; a ccs-owned conversation view comes later, if at all.

**Limits of this research.** Nothing was run live. Every multi-client, hand-off and resume claim is
read from source or docs. Section 9 lists the live checks that decide the design.

## 3. The harnesses: what each one is

| #   | Harness     | What is actually going on                                                                                                                                                                                                                                                                                                                                                                                                    | Best control surface                                                                             | What ccs should do                                                                                                               |
| --- | ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Claude Code | A native background daemon (`claude --bg`, `agents --json`, `attach`, `logs`, `stop`) plus Remote Control to the Claude app. Headless is `claude -p` stream-json or the Agent SDK: one process, one parent, no TUI on that session while it runs, phone visibility undocumented. No scripted way to send into a running background session. No native ACP (closed as not planned).                                           | `claude agents --json` for state; the daemon for lifecycle; stream-json/SDK for headless workers | Keep today's driver. Stop reading files the docs call unstable where a documented surface exists. Add headless mode later.       |
| 2   | Codex CLI   | No longer "a TUI plus `codex exec`". Everything is a client of `codex app-server` (JSON-RPC). By default the TUI attaches to a shared daemon per `CODEX_HOME` (some launches fall back to an embedded server). The daemon lists threads, reports `idle / active / waitingOnApproval`, accepts `turn/steer` and `turn/interrupt`, sends approval prompts as requests (some are human-only), reports rate limits, and lets several clients subscribe to one live thread (read from source, not run).                                   | The daemon's control socket (WebSocket over a 0600 Unix socket)                                  | A JSON-RPC client. No terminal layer needed for list, peek, send, stop or approvals. A person attaches with `codex resume <id>`. |
| 3   | pi          | A minimal agent, MIT, weekly releases. `pi --mode rpc` is a JSONL protocol on the child's own stdio with `prompt`, `steer`, `follow_up`, `abort` and an `agent_settled` idle signal. No daemon, socket or registry; no second client. Extensions are in-process TypeScript that can observe every event, inject messages and hold a socket. MCP is now built in. No permissions, no sub-agents, no worktrees, no quota view. | RPC child for headless; a small ccs extension for TUI sessions                                   | Two modes: TUI in tmux with a ccs extension (attachable), or an RPC child owned by `ccsd` (headless).                            |
| 4   | opencode    | Already a session manager for itself: one background server per user owns every session; TUI, web and desktop are HTTP clients (push endpoints exist; a shipped first-party phone app is unverified). Every ccs verb is one API call; permission prompts are events with a reply call; native web, pairing and push. V2 deliberately broke the V1 API; near-daily releases; API labelled experimental.                                                                                      | HTTP plus one event stream                                                                       | A thin HTTP client, later. Do not wrap it in tmux. Not a first target.                                                           |
| 5   | Long tail   | Gemini, Qwen, Copilot, Kiro, Goose, Grok Build (which absorbed Cursor's CLI), Cline, Droid, Amp and others. All but Aider and Crush speak ACP natively or through a maintained adapter (48 agents in the ACP registry).                                                                                                                                                                                                      | ACP over stdio, or a terminal profile                                                            | One generic ACP driver and a data-only terminal profile cover them when wanted. Not now.                                         |

Three facts cut across the table.

1. **Three of the four named harnesses have their own multi-session control plane.** A design that
   hosts everything in tmux re-implements, badly, what Codex and opencode already give as an API.
2. **Session stores are shared between a harness's headless and TUI modes** (Claude, Codex,
   opencode, Gemini; pi partly). A session can be handed between "driven by ccs" and "open in the
   native TUI" through the store, one writer at a time. Codex and opencode go further and allow both
   at once, by source reading.
3. **Every one of these surfaces is moving fast.** Codex shipped 12 releases in three days and labels
   app-server experimental; pi changed repo, owner and npm scope within a year; opencode broke its
   API between majors. Drivers must probe capabilities and be pinned and contract-tested.

## 4. What ccs is today

From `findings/00-current-architecture.md`:

1. ccs is a careful controller over Claude Code's own daemon. The `claude/` package is a namespace,
   not a seam: `core.py` reaches through it in eight ways, Claude knowledge also lives in
   `accounts.py`, `config.py`, `worktrees.py` and `supervise.py`, and generic code (the pty client,
   the screen renderer, process placement) sits inside `claude/`.
2. Fifty Claude dependencies were inventoried: about 30 need an interface, about 15 are inherently
   Claude-only (Remote Control, `respawn`, daemon jobs, the subscription fingerprint gate), the rest
   are already generic.
3. Already neutral and worth keeping: `sessions.json` keyed by conversation, the lock order,
   observe/start/stop, the registry's "every source has a read status" rule, the send gate policy,
   the supervisor's decision function, account selection, pools and overrides, the picker.
4. Decisions in open specs that a second harness breaks: "identity is the conversation uuid"
   (#13), "Remote Control is on for 100% of sessions" (#13), keepalive health defined as Remote
   Control health, MCP `new_session` defaulting to the Claude background backend, the permission
   ceiling ranked on Claude's modes (#48), and the **owner-by-default MCP caller rule** in crew.
5. The tmux backend (#13, in progress in another session) is the generic way to host a native TUI
   and needs no cooperation from the harness. It is one of three hosts under option B and is moot
   under option D (section 11).

## 5. Who should own what

"Delegate" means ccs calls the harness's own feature; "ccs" means ccs implements it. A feature one
harness offers natively is still needed in ccs for the others, so the last column is what ccs keeps
regardless.

| #   | ccs concern              | Claude Code                               | Codex                                       | pi                                              | opencode                          | ccs keeps                                                     |
| --- | ------------------------ | ----------------------------------------- | ------------------------------------------- | ----------------------------------------------- | --------------------------------- | ------------------------------------------------------------- |
| 1   | Keeping a session alive  | Delegate (daemon)                         | Delegate (daemon)                           | ccs (tmux or `ccsd` child)                      | Delegate (server)                 | Supervising each harness daemon; hosting where there is none  |
| 2   | List and live state      | Delegate (`agents --json`)                | Delegate (`thread/list`, status events)     | ccs (extension or RPC events; file scan)        | Delegate (API, events)            | One cross-harness, cross-account list with a normalised state |
| 3   | Peek                     | Delegate (`logs`), screen parse           | Delegate (items API)                        | Delegate (RPC `get_entries`) or tmux capture    | Delegate (messages API)           | One peek verb; transcript text where structured, screen else  |
| 4   | Send, steer, queue       | ccs (typing behind the gate)              | Delegate (`turn/steer`, `turn/start`)       | Delegate (`steer`, `follow_up`)                 | Delegate (`prompt` with delivery) | One send verb with explicit delivery and a truthful result    |
| 5   | Stop and interrupt       | Delegate (`stop`)                         | Interrupt: delegate. Verified stop: open                 | Delegate (`abort`, signal)                      | Delegate (`interrupt`)            | Stop that never kills a shared daemon                         |
| 6   | Approval prompts         | ccs sees "blocked"; cannot answer as data | Delegate (requests a controller answers)    | Only if a gate extension is installed           | Delegate (events and reply)       | One approvals inbox; never typing into an unrecognised dialog |
| 7   | Attach for a person      | Delegate (`claude attach`)                | Delegate (`codex resume <id>` joins)        | ccs (tmux attach), or stop RPC and open the TUI | Delegate (`opencode -s <id>`)     | One attach verb; hand-off rules where one writer is the limit |
| 8   | Phone                    | Delegate (Remote Control)                 | Partly (experimental; docs say desktop app) | None                                            | Delegate (web, pairing, push)     | Reach every session through a launcher session and MCP today  |
| 9   | Accounts and isolation   | `CLAUDE_CONFIG_DIR`                       | `CODEX_HOME`                                | `PI_CODING_AGENT_DIR`                           | XDG directories                   | The account table, per-repo rules, overrides, shims           |
| 10  | Quota and usage          | Statusline `rate_limits` (planned, #14)   | Delegate (`account/rateLimits/read`)        | None                                            | Not checked                       | Usage-aware choice at launch across harnesses                 |
| 11  | Worktrees                | Native flag                               | Native flag (source), desktop only (docs)   | None                                            | Native                            | One layout and naming for every harness                       |
| 12  | Sub-agents and messaging | Native (sub-agents, teams, peer messages) | Native inside one home                      | None built in                                   | Child sessions                    | Crew: cross-harness, cross-account spawn, mailbox, escalation |

## 6. Money and terms (the pi-for-everything question)

From `findings/08-pi-as-only-harness.md` and `08a`-`08c`; prices fetched 2026-12-13. Vendor policy text was read from the vendors' pages; how it applies to one person's own use is interpretation, and is marked as such.

| # | Login | What the vendor's pages say | Billing |
| --- | --- | --- | --- |
| 1 | ChatGPT plan (pi's `openai` route) | Permitted. OpenAI's "Sign in with ChatGPT" programme names Pi as an open-source partner. | Counts against the plan; same pool as Codex; a per-app weekly cap the user sets |
| 2 | ChatGPT plan (pi's `openai-codex` route) | Policy status unverified for pi's direct route; OpenAI recommends migrating to route 1. | Plan's Codex limits |
| 3 | Claude plan (pi's Anthropic login) | pi sends a Claude Code user agent, system line and tool names (confirmed in pi source). Anthropic prohibits tools that "misrepresent their identity"; pi's own warning says it bills per token. | API rates through usage credits, if it works at all |
| 4 | Anthropic API key in pi | Permitted. Max and Ultra plans include $100 and $200 of monthly API credits usable this way. | API rates |
| 5 | Google AI Ultra | Permitted in a pilot to 2027-01-09 that names Pi. Prompts may be logged and human-reviewed. | Separate added allowance |
| 6 | Copilot, xAI, Kimi, Z.AI | pi is not named; Z.AI restricts plans to supported tools. | Varies |
| 7 | Claude plan through Claude Code, `claude -p` or the Agent SDK on the owner's own login | "Still draw from your subscription limits" (support article, October 2026). Third-party _developers_ may not offer Claude login in their products; whether one person using such a product with their own login is covered is **unresolved**. | Plan quota |

**The cost model.** Token totals from the owner's local transcripts for the last 30 days were priced at API list rates with caching. The dollar figures and volumes are withheld from this public copy. What they showed: the API-equivalent cost was more than ten times the price of the plans; most of it was the mid-tier model; cache reads and cache writes dominated; and sub-agent transcripts were roughly three quarters of the total. Repricing the same tokens on cheaper models did not close the gap. The script that produced it is not yet a committed artifact; re-running it as a kept script is part of gate G5.

**What this does and does not show.**

1. It shows that this Claude workload, priced at API list rates, costs more than ten times two top-tier plans (the assumed benchmark; the owner's actual tiers are unverified). Keeping Claude Code for Claude models is well supported.
2. It does not show what pi would cost. pi's prompts, caching and sub-agent pattern differ, and a pi workflow on the ChatGPT plan is billed against that plan, not per token.
3. It does not show whether a ChatGPT Pro plan could absorb the owner's volume on OpenAI models. No vendor publishes plan capacity in tokens. Only a measured period can answer (gate G5).

**Position.** Keep Claude Code as the way to spend Claude quota. Treat pi as the harness to shape, on the ChatGPT plan and API keys. Whether pi could carry most of the work is open until G5.

**The owner asked for "Claude plan in pi" to be designed around.** ccs should not block it (nothing is disabled without discussion), but the evidence says it gives no plan quota and puts the account at risk. Proposed default: _warn, do not manage_: `doctor` and `account status` flag a pi account whose Anthropic provider uses the subscription login, and ccs never picks it automatically. Question 3 in section 13.

## 7. The design options

| # | Option | What it is |
| --- | --- | --- |
| A | Terminal profiles | Every harness is a native TUI in tmux (or herdr); ccs keeps a data profile per harness, installs hooks for state, types behind a send gate. |
| B | Control plane with native drivers | A ccs daemon and one driver per harness on its own control surface; tmux only where a harness has no daemon; ACP for the long tail later. |
| C | ACP everywhere | One generic ACP client; every harness runs headless under it; ccs (or a third-party client) renders the conversation. |
| D | Adopt Agent of Empires | AoE is the engine (daemon, tmux, ACP workers, web app); ccs shrinks to a companion: allocator hook, keepalive job, shims, mailbox. |
| E | Adopt Paseo or T3 Code | Same idea with an engine that uses native protocols for Codex and pi but drives Claude only through the Agent SDK. |
| F | pi as the only harness | Every session is pi; ccs manages pi sessions and builds the missing pieces as extensions. |
| G | ccs-owned TUI as the primary interface | Any of B or C plus a full conversation UI in ccs; native TUIs become the fallback. |
| H | Mixed | ccs keeps its own Claude path; an adopted engine (Paseo, or AoE) runs Codex and pi; ccs presents one list and one allocator over both. |

### 7.1 Pros and cons

| # | Option | For | Against | Still standing? |
| --- | --- | --- | --- | --- |
| A | Terminal | Works for anything with a TUI. It is what ccs and most managers do. The tmux backend is already being built. | Send is typing; state is hooks plus screen rules that rot each release. Every tool that does this documents the same failure: an unrecognised dialog reads as idle and automation types into an approval. The one project that made the terminal the structured interface (agentapi) is archived. | As a fallback inside B, not as the design |
| B | Drivers | Uses what each harness exposes: state and approvals as data on Codex and pi, quota read natively on Codex, co-attach on Codex (by source reading). No screen parsing for the new harnesses. Claude stays as today. Small, owned, Python. | The most to build and to keep correct: a daemon with real recovery semantics, two drivers, a pi extension with its own protocol, a permission gate. Depends on surfaces labelled experimental. Effort is not yet priced (section 8). | **Yes (preferred)** |
| C | ACP | One client reaches 48 agents; official Python SDK; approvals as data; sessions land in the native store. | No native TUI while under ACP; no second-client attach; stdio only, so ccs owns a process per session anyway; steering, quota and fork are adapter-private or unstable; for Claude and Codex it is an extra adapter on top of the native layer. | Later, for the long tail only |
| D | AoE | Exists today, MIT, six maintainers. Daemon with recovery, complete CLI with JSON, MCP with scoped child credentials, worktrees, config-directory accounts, web app with push over a tailnet. A documented launch hook takes the ccs allocator. One research stream recommends adopting it. | Shallow where the first targets need depth: Codex managed resume on a macOS host with ChatGPT login is "not currently proven"; pi always unrestricted; structured mode only through adapters pinned behind upstream; limits handled after the fact. Writes hooks into each agent's settings. Downgrades unsupported; very high churn. No durable mailbox, no keepalive. | **Yes** |
| E | Paseo / T3 | Best protocol depth (Codex app-server, pi RPC); strong CLIs; usage as JSON (Paseo); phone apps. | Claude only through the Agent SDK, so the native Claude TUI stops being the managed session; the terms question in section 6 row 7 is unresolved. Paseo is one author; T3 Code needs its vendor relay for push and has telemetry on by default. | Not as the whole engine; see H |
| F | pi only | One adapter instead of three; the most customisable harness. | Gives up Claude plan quota for Claude models; loses permissions, sandbox, sub-agents, background sessions and phone unless rebuilt; depends on one small, fast-moving project. Capacity on the ChatGPT plan unmeasured. | Not now; G5 could reopen it |
| G | Own TUI | One uniform interface; feasible. | Loses harness-local commands and UI; a large build in a crowded field; not needed for any stated goal. The owner chose "structured view, later". | Deferred by the owner |
| H | Mixed | Keeps the Claude path that works; gets native-protocol Codex and pi without building drivers. | Two daemons, two session stores, two send paths, and ccs joining them; the research stream that looked at fronting AoE this way advised against it. Not evaluated in depth for Paseo. | Possible; needs the Paseo trial to judge |

### 7.2 The two finalists, compared at the same end state

Both columns assume the work is done: for D, the companion (allocator hook, keepalive job, mailbox) is built; for B, the daemon and drivers are built. "Confidence" is how well the cell is evidenced.

| # | What the owner asked for (most important first) | B: ccs control plane | D: AoE plus ccs companion | Confidence |
| --- | --- | --- | --- | --- |
| 1 | Quota spillover: choose by usage before launch | ccs allocator, with Codex usage read natively | Same ccs allocator, called from AoE's launch hook; Codex usage still read by ccs | High for both: the allocator is ccs's either way |
| 2 | Move work when a limit hits | Explicit hand-off to another lane | AoE parks and auto-resumes; its failover moves a conversation between accounts (Claude only, off by default) | Medium |
| 3 | Vendor hedge across model providers | Equal | Equal | High |
| 4 | Harness set up the owner's way | pi extensions and Codex hooks stay the owner's; ccs adds one pi extension | Same, but AoE also writes its own hooks and a pi extension into each agent's config | Medium (hook collision untested) |
| 5 | Native TUI and headless, per harness | Yes for all three, by design; co-attach on Codex if the live check passes | Yes: terminal view or structured view per session; no co-attach | Medium (B's is unbuilt and untested) |
| 6 | Depth on Codex and pi (steer, approvals, quota) | Native protocols | Adapters pinned behind upstream; terminal typing otherwise | High from source |
| 7 | Safe send | Structured on Codex and pi; gate on Claude | Structured in structured view; gate in terminal view, "only as good as the rules" by its own docs | High |
| 8 | Phone for non-Claude sessions | Not until a later, optional page | Exists (web app with push, tailnet-only recommended) | High |
| 9 | Time to a working multi-harness setup | Long; unpriced until the gates run | Short: estimated three to five weeks of companion work | Low for both estimates |
| 10 | Ongoing maintenance | ccs tracks three fast-moving harness APIs itself | AoE's maintainers track them; ccs tracks AoE, which itself moves fast and does not support downgrades | Medium |
| 11 | Who can fix a problem | The owner, in a small Python codebase | Upstream; patching a large Rust project is possible but is not how the owner works today (an assumption) | Medium |
| 12 | Recovery after crashes and restarts | To be designed and built (section 10.3) | Exists | High |

Read plainly: D wins on time and on what already exists (rows 8, 9, 12). B wins on depth and control for the two first targets (rows 5, 6, 7, 11). Rows 1 to 4 do not separate them.

## 8. Recommendation (provisional)

**Preferred: option B, if the Codex and pi live checks pass and the owner decides the control is worth the build. Otherwise option D. Do not start either's main build until the gates in section 9 have run.**

**Where this stands after G1, G2 and G4** (details in section 9 and `gates/README.md`):

1. The Codex and pi live checks ran and passed on the points this recommendation depends on. A script and a Codex TUI shared one live thread, with steer, interrupt and approvals from the script (`gates/G1.md`). A ccs extension drove a pi TUI in tmux with no typing, and answered approvals remotely (`gates/G2.md`).
2. **No blocker for option B was found in what was tested.** The results add work ccs must do itself: a launch rule and a verified stop sequence for Codex, a lock and a gate extension for pi. They do not remove B's depth advantage. One thing is unresolved: on Codex, a TUI that joins a turn a script already started shows a frozen view, and recovery was not tested (`gates/G1.md` row 8).
3. **Proposal, not yet confirmed by the owner: build B unless the Codex or pi gate fails.** Neither failed. Under that rule the next step would be the real spec (section 12.2, step 1).
4. **B is not decided.** G3 has not run, so there is no like-for-like evidence on D. The preference between owning the engine and a working setup in weeks is the owner's (section 13, question 2). B's cost is still unpriced.

Why B is preferred, given the owner's answers:

1. The first targets are Codex and pi, and that is where AoE is thinnest and the native surfaces are strongest. Codex's daemon gives state, steering, approvals, quota and (by source reading) a second client on a live thread; pi's RPC and extension API give steering and an exact idle signal.
2. With those surfaces the new drivers need no screen parsing, which removes the failure every terminal-based manager documents.
3. The owner said "re-architect if better" and wants a harness set up their own way; a small codebase they control fits that better than a large one they follow.
4. Claude stays exactly as it is, on the real binary and the owner's own login.

Why this is not a clear win:

1. **Cost is unpriced.** An earlier draft said "two to three times the companion estimate". The review was right that this is not defensible: daemon recovery, caller identity, typed approvals, data migration and a pi permission gate are each substantial and were not sized. B will be estimated slice by slice after the gates, not before.
2. **AoE already has** the daemon, recovery, worktrees, a complete CLI and MCP surface, and a phone page. One research stream recommended adopting it.
3. **Everything B relies on for Codex and pi was read from source, not run**, when this was written. G1 and G2 have since run the core of it. What is still unobserved: the real managed Codex daemon in a logged-in home, a Codex daemon newer than the installed CLI, a daemon self-update mid-turn, and most of the pi rows with a real model instead of a scripted one.

What is safe to start now is in section 12: the gates, and three pieces of work both designs need.

## 9. Decision gates

Each gate is a short, written-up experiment with a pass or fail per line. G1, G2 and G4 can be run by an agent once the owner allows live sessions; G3 and G5 need the owner. Draft issues for each are in `issues/`. **G1, G2 and G4 have run; section 9.1 has the results.**

| # | Gate | What is checked | Decides |
| --- | --- | --- | --- |
| G1 | Codex daemon, live | A second connection resumes a TUI-owned running thread and sees deltas; it can steer and interrupt; ordinary and human-only approvals (who receives them, who may answer); two clients answering at once; what unsubscribe does and does not stop; daemon restart and self-update mid-turn; two `CODEX_HOME`s side by side; launching so the TUI never falls back to an embedded server; whether an MCP server sees `threadId` in tool-call metadata from two threads; whether per-thread configuration can carry a per-thread credential | Whether B's Codex driver is as outlined; what `stop` can promise; how a Codex caller is identified |
| G2 | pi, live | RPC steer, follow-up, `agent_settled`; an extension that registers, reports state and accepts a send from a tmux-hosted TUI; what happens on `/new`, `/resume`, `/fork` and reload (the session behind the process changes); extension reconnect after `ccsd` restarts; two processes on one session file; a permission gate extension with its own request and response protocol | Whether B's pi driver is as outlined; the shape of the extension protocol |
| G3 | AoE trial, on the same tasks | The 11 steps in `findings/07` (hook writes into agent settings, send gate, Codex and pi resume on macOS with ChatGPT login, account by launch hook, structured view, MCP from a session, phone page over the tailnet, restart survival), run against the same tasks as G1 and G2 so the results compare | D versus B, by the cost of fixing whatever fails, not by pass or fail alone |
| G4 | Claude headless | Whether a stream-json or SDK session appears in `claude agents` and the Claude app; hand-off to the TUI and back; which hooks fire | Only the later "headless Claude worker" mode |
| G5 | pi on the ChatGPT plan, a week | Representative tasks in pi on the ChatGPT plan: how much of the weekly limit they consume, quality against the same tasks in Claude Code, what replaces sub-agents; the cost script committed and re-run | Whether pi can carry more of the work; reopens option F if it can |
| G6 | Paseo trial (optional) | 45 minutes: Codex and pi under Paseo, usage as JSON, a phone paired over the tailnet | Whether option H is worth evaluating |

How the gates decide:

1. G1 and G2 pass, G3 shows the expected thinness on Codex and pi: **B**.
2. G1 or G2 fails in a way that removes B's depth advantage (no reliable co-attach or steer on Codex; no workable pi extension), and G3 passes: **D**.
3. G3 passes cleanly and the owner would rather have a working setup in weeks than own the engine: **D**, whatever G1 and G2 show. This is a preference, and it is the owner's.
4. Vendor policy changes are watched, not gated.

### 9.1 Results so far

| # | Gate | Status | Result | File |
| --- | --- | --- | --- | --- |
| G1 | Codex daemon, live | **Run** | 14 of 14 rows have a result: 9 pass, 3 differ from what was assumed, 1 partly observed, 1 could not be triggered (human-only approvals). Co-attach, steer, interrupt and approvals from a second connection all work. `stop` can promise only what ccs enforces itself. An MCP caller is identified per thread | `gates/G1.md` |
| G2 | pi, live | **Run** | 12 of 12 rows have a result on a scripted model; 5 confirmed with a real model. The extension route works for observe, send, steer, interrupt, stop and remote approvals. RPC children die with their parent. pi has no lock. State cannot be read from the session file | `gates/G2.md` |
| G3 | AoE trial | **Not run** | n/a | n/a |
| G4 | Claude headless | **Run** | 7 of 7 rows observed; phone-app visibility not tested. A headless session is listed while it lives, hooks fire, permissions arrive as data, plan quota is spent and reported. No single-writer refusal exists between headless and the TUI | `gates/G4.md` |
| G5 | pi on the ChatGPT plan, a week | **Not run** | n/a | n/a |
| G6 | Paseo trial (optional) | **Not run** | n/a | n/a |

How the rules above read now:

1. **Rule 2 does not apply, in the direction tested.** Neither G1 nor G2 failed in the way it names. Co-attach and steer on Codex were observed where the TUI owns the thread and a controller joins it (G1 rows 3, 4, 5). A workable pi extension was built and exercised (G2 rows 3, 4, 6, 8). The other Codex direction is unresolved: a TUI that joins a turn a script already started shows a frozen view, and whether it recovers on the next turn or on a newer version was not tested (G1 row 8).
2. **Rule 1 is half met.** G1 and G2 passed. G3 has not run, so "the expected thinness" of AoE on Codex and pi is still a source reading.
3. **Rule 3 is open.** It is the owner's preference, and it needs G3.
4. **Limits of the evidence.** G1 used a private, unmanaged app-server on the installed CLI and throwaway logged-out daemons, not the real managed daemon. Most of G2 used a scripted model. Both are stated in the gate files. They are reasons to pin versions and repeat the checks as integration tests, not reasons against B.
5. **G4 decides only the later headless Claude mode**, as planned. It also found two things that matter sooner: hooks as a push signal for today's `--bg` sessions, and an undocumented socket that takes a message into a running session.

The design changes these results force on section 10 are listed in `gates/README.md` section 3. Section 10 below is left as written.

## 10. Design outline for option B

This is an outline, **not yet an implementation spec**. The review found it short of that in nine places; each is listed under "to be specified" where it applies, and 10.9 collects them. The full spec is written only if the gates choose B.

Working names: the command is `ccs` until #25 lands; the daemon is `ccsd` here. No release numbers are planned in this document.

### 10.1 Shape

```
            ccs CLI        ccs MCP server        (later) structured view, web
                \               |                    /
                  +---- local socket (JSON-RPC, peer-credential checked) ----+
                  |                         ccsd                              |
                  |  registry · observations · approvals inbox · supervisor   |
                  |  accounts and usage · locks · worktrees · mailbox (crew)  |
                  +----+--------------+----------------+--------------+-------+
                       |              |                |              |
                 Claude driver   Codex driver      pi driver     (later) opencode,
                       |              |                |          generic ACP,
        claude daemon, tmux    codex app-server   tmux + extension   terminal profile
        (later) stream-json    daemon socket      or RPC child
```

`ccsd` is one per-user process, started on demand and kept by launchd, with no network listener. The CLI and MCP server are its clients. It absorbs today's hidden `supervise` loop. Drivers are Python modules behind one interface with capability flags.

### 10.2 Conversation, execution and surface are three things

The first draft folded these into one `host` field. They are separate:

| Thing | What it is | Where it lives |
| --- | --- | --- |
| **Conversation** | The durable thing: a ccs id, the harness, the account or store, the harness's own id | `sessions.json` |
| **Execution** | One run of that conversation: which process or daemon thread, started when, a generation number | Observed each time from the authoritative source |
| **Surface** | Who is attached right now: a person's TUI, `ccsd`, a phone client | Observed |

A conversation also records a _preferred_ execution host, used when ccs starts or resumes it:

| Host | Who holds the process | Used by |
| --- | --- | --- |
| `native` | The harness's own daemon or server | Claude (`--bg`, today's default), Codex, opencode later |
| `tmux` | A tmux pane started by ccs, running the native TUI | Claude (#13), pi (default interactive), any harness as a fallback |
| `owned` | `ccsd` holds the child's pipes | pi RPC (headless); later Claude stream-json and generic ACP |

Which hosts a harness may use is configuration (`[harness.<name>] modes = [...]`, `default_mode`), matching the owner's "both, enabled per harness".

**Co-control is per execution, not per harness.** A Codex thread on the shared daemon may have several clients (to be confirmed by G1); a Codex TUI that fell back to an embedded server may not. Where there is one writer, moving between hosts is a hand-off through the harness's store. **ccs cannot enforce single-writer against a process it did not start** (pi has no lock on session files); it can only detect and refuse on its own side.

_To be specified:_ uniqueness as at least (harness, account or store, native id); adoption of sessions ccs did not start without minting a new identity on every scan; a versioned, idempotent migration of `sessions.json`, locks, keepalive bindings and debug-file names, with the old ids kept as aliases so existing references and MCP results still resolve.

### 10.3 Lifecycle promises and daemon reliability

`stop` meant one thing when every session was a Claude process. It now splits:

| Verb | Promise | Claude | Codex | pi |
| --- | --- | --- | --- | --- |
| `interrupt` | The current turn ends | Esc through the pty | `turn/interrupt` | `abort` (after `clear_queue`) |
| `detach` | ccs stops controlling; the session may continue | n/a | `thread/unsubscribe` (others stay subscribed; the thread may live on) | close the extension channel |
| `stop` | No process is running this conversation, verified | `claude stop`, pid gone | **Open**: nothing found that unloads a thread other clients hold. G1 decides what can be promised | signal, pid gone |
| `resume` | An execution exists again for the same conversation | `--bg --resume` | `thread/resume` | `pi --session <id>` |
| `handoff` | A new conversation elsewhere, seeded by a written handover (#26) | as #26 | same | same |

The first draft mapped Codex `stop` to interrupt plus unsubscribe. That does not stop the thread, and the same error is in `findings/01`; both are corrected here.

_To be specified (the daemon is where most of B's hidden cost is):_ durable operation ids so a retried `send` cannot deliver twice; what `ccsd` does on its own crash, a clean restart, a host reboot and a driver disconnect, each separately; ownership of `owned` children across a `ccsd` restart (orphan detection, or a small detached holder per child, as AoE and acpx do); start-up reconciliation of records against what is really running; what happens when Codex's daemon updates itself mid-turn; a compatibility policy between the CLI, `ccsd` and the stored schema; bounded waits and shutdown budgets.

### 10.4 State and observations

Today's vocabulary is `waiting, busy, idle, shell, failed, dead, stopped, unknown` (`claude/state.py`). The outline keeps it and adds what each observation must carry: its **source** (`event`: the harness said so; `poll`: ccs asked a documented API; `screen`: parsed from a terminal), its **time**, and the execution generation it belongs to. Automation acts on fresh `event` and `poll` observations, re-checks stale ones, and on `screen` observations uses the existing send gate and refuses when unsure.

Two different things were merged in the first draft and are separated here:

1. **Observations and notifications** (state changed, approval requested, usage updated, ended): what `wait_for`, the approvals inbox and notifications need. For Claude these come from polling `claude agents --json`, honestly labelled as polled.
2. **Conversation history**: owned by each harness. ccs reads it through the driver (`peek` with a cursor) and does not promise a complete, ordered, replayable message stream of its own.

_To be specified:_ observation ids, ordering, gaps and resynchronisation after a reconnect (Codex replays in-flight items "best effort"; opencode has no replay); cursors that survive branching (pi sessions are trees); retention. A conversation view (section 10.8) is conditional on these.

### 10.5 Approvals and permission ceilings

Approvals are not one shape:

| Harness | What arrives | What may answer |
| --- | --- | --- |
| Codex | Typed requests (command, file change, permissions, user input, MCP elicitation), each with its own decisions | A subscribed client; some requests are human-only and filtered by a declared capability |
| pi, RPC | `extension_ui_request` of kind confirm, select, input or editor, with an id | The RPC parent |
| pi, TUI | `ui_prompt_start` with a kind and title only: **no id, no options, no way to answer** | Only the person at the TUI, unless the dialog came from ccs's own gate extension |
| Claude | A screen state (`waiting`) and the prompt text | The person, or Remote Control |

So the inbox holds **typed requests** carrying the native id, the decisions that request supports, its scope and expiry, and whether a human must answer. `ccs approve` offers only those decisions. ccs never answers a terminal dialog by typing keys. For pi TUI sessions, only prompts raised by the ccs gate extension are answerable remotely, through that extension's own protocol.

A single ranked "permission level" (as #48 uses for Claude's modes) cannot order filesystem access, network access, sandboxing, tool grants and unattended approval across harnesses. A worker's ceiling becomes a small **policy vector** (filesystem, network, sandbox, approval requirement, tool grants) that each driver maps or refuses.

_To be specified:_ races between a person and ccs answering the same request; replay of pending requests after a reconnect; already-resolved requests; how human-only requirements propagate through crew.

### 10.6 The driver interface

The method list derived from today's code is in `findings/00` section 7 (20 required methods, 11 optional capabilities). On top of it the new harnesses need: `interrupt`, `detach`, typed `list_approvals` and `answer_approval`, `usage`, `subscribe` for observations, `peek` with a cursor, `fork`, `rename`, a policy mapping, and `caller_identity`. Capabilities are conditional on the harness version, the execution host and whether the ccs extension is loaded, not fixed per harness.

_To be specified before any issue is written:_ a contract per operation: inputs, who may call it, preconditions, side effects, what counts as completed, failures, idempotency, cancellation; and how an approval answer is delivered while another operation on the same conversation is in flight.

### 10.7 Per-harness outline

| # | Verb | Claude (today's code) | Codex (app-server daemon) | pi, tmux with the ccs extension | pi, RPC child |
| --- | --- | --- | --- | --- | --- |
| 1 | new | `claude --bg …` or a tmux pane | `thread/start` then `turn/start` | `pi --session-id <id> …` in a pane | `pi --mode rpc --session-id <id>` |
| 2 | list | `claude agents --json` | `thread/list`, `thread/loaded/list`, status | registry, extension reports, file scan for stored | registry, `get_state` |
| 3 | state | agents JSON (polled); screen for gate | `thread/status/changed` | extension events, including `ui_prompt_start` and `_end` | RPC events |
| 4 | peek | `claude logs` rendered | `thread/items/list` | session file tail or pane capture | `get_entries {since}` |
| 5 | send | typing behind the gate | `turn/steer` if active, else `turn/start`; queue where enabled | extension `sendUserMessage`; typing as fallback | `steer`, `follow_up`, `prompt` |
| 6 | attach | `claude attach` / `tmux attach` | `codex resume <id>` in the user's terminal | `tmux attach` | hand off, then `pi --session <id>` |
| 7 | accounts | `CLAUDE_CONFIG_DIR` | `CODEX_HOME`, one daemon per home | `PI_CODING_AGENT_DIR` | same |
| 8 | usage | statusline `rate_limits` (planned) | `account/rateLimits/read` and update events | none | none |
| 9 | MCP | `claude mcp add` | `codex mcp add` | `pi mcp add` (detect a replaced built-in) | same |

**Claude.** Today's behaviour becomes the first driver with no functional change, the existing test double as its contract. Remote Control stays on where the driver supports it.

**Codex.** One driver instance per `CODEX_HOME`, on the daemon's control socket, probing methods and gating experimental ones. The TUI attaches to the shared daemon only when certain conditions hold (some launches fall back to an embedded server); ccs must launch and connect explicitly so a fallback fails visibly instead of silently creating an unlisted runtime. Headless work can start on the daemon instead of `codex exec` so it is live-controllable (today's exec runs are listable as history, but not steerable or stoppable). Constraints: one environment per daemon; it updates itself; the socket gives unsandboxed shell to its holder and must never be proxied.

**pi.** A launch profile plus **the ccs pi extension**, which is a real component with its own versioned protocol, not a three-event reporter: authenticated registration, a state snapshot on connect, heartbeat, acknowledged commands, reconnect, and **session-generation changes** (`/new`, `/resume`, `/fork` and reload replace the session behind the same process). A separate ccs **permission gate** extension raises approvals with ids ccs can answer; it is an approval policy, not a sandbox. Headless pi is an RPC child.

### 10.8 Accounts, quota, MCP identity, phone

**Accounts and quota.** The first draft's `{harness, home, billing, pool}` is too simple for pi: one agent directory can hold several providers and login routes, and a session can change model and provider while running. The model needs, separately: the **store** (harness and home directory), the **provider identity and auth route** a launch is bound to, the **billing relationship** (plan, API, credits), and the **quota constraints** that apply, of which there may be several at once (a shared plan limit, a per-app weekly cap, a per-model limit). Two things follow. First, ChatGPT-in-pi and Codex share the plan limit, so switching between them cannot refill it, though it can step around a per-app cap. Second, today's allocation "pools" (#14) and billing pools are different things and need different names. Usage comes from the driver where the harness reports it (Codex natively; Claude from the statusline data planned in #14; pi not at all).

_To be specified:_ stale and unknown readings; two launches allocating at once; which models a route may use; an explicit budget for falling back to paid API use; what ccs does when a pi session switches provider after launch.

**Spillover** is a choice at launch plus an explicit `handoff` when a limit hits (#26, with "account" widened). A conversation never silently changes account.

**MCP caller identity.**

1. Today's MCP tools are deliberately guarded (`mcp_server.py`). The problem is the _planned_ crew rule that an unidentified MCP caller is "the owner". Under that rule a second harness registering the server would get authority over every managed session. The rule should become: **an unidentified caller gets no session access at all**.
2. Identity is two things: an **authenticated transport or credential** (which ccs issues per launched session, or per account registration) and **caller metadata** (which thread or session is calling). Metadata alone is never authorisation.
3. Codex: the source adds `threadId` and `sessionId` to MCP tool-call metadata, so a per-thread identity is likely available; G1 confirms it with two threads on one server. The first draft wrongly treated this as unsolved.
4. pi: `PI_SESSION_ID` is injected into shell tools, not into MCP server processes, so pi needs an explicit scoped registration, and the identity must follow session replacement.
5. Session credentials are secrets ccs creates. They are short-lived and scoped; where they are kept is to be specified (the owner's rule is 1Password first for any credential that persists).

**Phone.** Now: each harness's own remote where the owner enables it, and every session reachable through a launcher session and MCP. Later and optional: a `ccsd` page (list, read, send, approve) published only over the tailnet with authentication in front. A terminal conversation view is the same kind of consumer and is last.

### 10.9 What a real spec still has to define

1. Operation contracts for every driver method (10.6).
2. Identity, uniqueness and data migration (10.2).
3. Lifecycle verbs per driver, and what Codex `stop` can promise (10.3).
4. Daemon crash, restart, reboot and disconnect behaviour; operation ids; child ownership (10.3).
5. Observation ids, ordering, replay gaps and cursors (10.4).
6. Typed approvals, human-only handling and the policy vector (10.5).
7. The pi extension protocol and the gate extension (10.7).
8. The quota-constraint model and allocation under stale data (10.8).
9. Caller authentication and scopes per harness (10.8).

### 10.10 Testing and drift

Fakes are necessary and not sufficient. Each driver needs: a fake as the fast contract test (the existing fake Claude; a fake Codex app-server validated against the schema Codex generates; a fake pi speaking the RPC types); **pinned real integration tests** against an installed version of each harness; fault tests for the daemon (kill it mid-send, restart mid-turn, disconnect a driver); and a scheduled run against the latest release of each harness that opens an issue on failure.

## 11. How this lands against the open specs

| # | Spec | Effect | Suggestion |
| --- | --- | --- | --- |
| 1 | #59 MCP parity | One row type and one serialiser is where `harness` and the state's source are added | Do it now; it is needed under B and D |
| 2 | #46-#55 crew | Mailbox, lineage and rooms are neutral. The owner-by-default caller rule is unsafe with a second harness. The permission ceiling assumes Claude's modes | Change the caller rule before T1; hold the ceiling design until 10.5 is specified |
| 3 | #13 tmux backend | Under B it is the `tmux` host. Under D it is moot (AoE is the tmux backend) | Continue only as far as is useful for Claude today; do not extend it for other harnesses until the gates decide |
| 4 | #14 accounts | The shape holds; it gains a harness and the quota model in 10.8 | Extend, after the Codex quota read shows what real data looks like |
| 5 | #25 rename | Should eventually carry harness-facing names. It is not on the technical critical path | Keep it independent; add the names when it is done, not before |
| 6 | #26 handoff and recovery | Its cross-account handover is the spillover mechanism under B; AoE has its own agent-switch with a recap under D | Hold until the gates decide |
| 7 | #62 (Ctrl+Z clash) | Live evidence that a harness-owned detach key is fragile | Independent of this work |

## 12. Roadmap

### 12.1 Start now (needed under both designs)

| # | Work | Size | Draft issue |
| --- | --- | --- | --- |
| N1 | Change the planned crew rule for unidentified MCP callers to "no session access"; update #46-#55 | S | `issues/N1-mcp-unidentified-caller.md` |
| N2 | #59, with `harness` and state source in the one row type | M | (existing issue #59; note in N1's epic) |
| N3 | Codex, read only: threads and quota in `ccs list` and `ccs account status`, through the daemon where it is running and without requiring it. G1 has settled the connection part (direct socket), so all of it can start now | M | `issues/N3-codex-read-and-quota.md` |
| N4 | Quota model for accounts across harnesses (10.8), as a spec extension to #14, written against N3's real data | M | `issues/N4-quota-model.md` |
| G1-G6 | The decision gates in section 9 | S each | `issues/G1-…` to `issues/G6-…` |

N3 and N4 deliver the first slice of the owner's first goal (see Codex and Claude headroom in one place before choosing where to launch) without a daemon, without drivers and without deciding B or D.

### 12.2 If the gates choose B

In order, each slice with its own acceptance tests, estimated only once the slice before it is done:

1. Write the real spec (the nine items in 10.9).
2. Driver interface with Claude as the only implementation: a pure refactor.
3. Codex write path on the daemon (new, send, steer, interrupt, attach command, approvals).
4. Launch allocation across Claude and Codex (lanes), then `handoff`.
5. pi in tmux with the ccs extension; the permission gate.
6. `ccsd`, when the first thing that needs it arrives (push observations, `wait_for`, `owned` children). It is deliberately not first: slices 2 to 5 are useful without it.
7. pi RPC host; agent-facing tools (`wait_for`, cursor reads, approvals); crew on top.
8. Optional, later: Claude headless host, opencode, a generic ACP driver, the tailnet page, a conversation view.

### 12.3 If the gates choose D

1. Install and pin AoE; decide the hook-collision handling for shared settings.
2. ccs allocator as AoE's launch hook, fed by N3 and N4.
3. Keepalive job; account shims.
4. Crew's durable mailbox as a small MCP server over AoE's API, if still wanted.
5. Retire the parts of ccs that AoE replaces; keep `ccs` as the owner-facing name.

## 13. Decisions needed from the owner

1. **May the live gates run?** G1, G2 and G4 start real Codex, pi and Claude sessions in a throwaway repo and install pi. G3 installs AoE and lets it write hook entries into agent settings (backed up first); it needs about two hours of the owner's time, or an agent can run most of it if allowed. Recommendation: yes to all four; G3 on a copy of the settings.
2. **Which matters more if the gates leave it close: owning a small engine (B) or a working setup in weeks (D)?** This is the one thing the evidence cannot decide.
3. **Claude plan login inside pi**: warn and never pick it automatically (proposed), refuse to register such an account, or leave it unmanaged and silent?

Smaller questions (daemon naming, pi's permission default, whether Codex review delegation moves onto the daemon, when a phone page is wanted) are parked in the draft issues that raise them.

## 14. Review record

Codex (`gpt-6.1-sol`, high effort, read-only) reviewed the first draft against the original request. Its full output is `REVIEW-codex.md`. Verdict: strong research; the request is substantially covered; section 10 was not ready to be an implementation spec; **no clear winner yet** between B and AoE plus a companion. It spot-checked 25 claims: 15 confirmed, 6 inexact, 4 wrong.

| # | Finding (all P1 unless marked) | What changed |
| --- | --- | --- |
| 1 | Codex already puts `threadId` in MCP tool-call metadata; pi's `PI_SESSION_ID` does not reach MCP servers | Confirmed in source. 10.8 rewritten; added to G1; "least privilege" became "no session access" |
| 2 | Codex interrupt plus unsubscribe is not a stop | 10.3 splits interrupt, detach, stop; Codex `stop` is marked open; section 5 corrected |
| 3 | The comparison scored B's planned future against competitors' present | Scores removed; 7.2 compares B and D at the same end state with confidence; option H added |
| 4 | Approvals and the permission ordinal were too simple | 10.5: typed requests, human-only handling, a policy vector |
| 5 | One billing pool per pi account is not enough | 10.8: store, auth route, billing and several quota constraints, separately |
| 6 | The pi TUI approval relay does not exist as described; the extension needs a real protocol | 10.5 and 10.7 corrected; added to G2 |
| 7 | Daemon reliability left to the implementer | 10.3 lists what must be specified; the daemon moved later in 12.2 |
| 8 | An event bus is not a conversation model; the state vocabulary was misquoted | 10.4 separates observations from history; vocabulary corrected from `claude/state.py` |
| 9 | Identity migration unspecified; `host` conflated preference and observation | 10.2: conversation, execution, surface |
| 10 | Policy interpretation turned into a categorical exclusion of Paseo and T3 Code | Section 6 row 7 and 7.1 now say unresolved; option H keeps Paseo in view; G6 added |
| 11 | The cost study supports keeping Claude quota, not rejecting pi outright | Section 6 narrowed; G5 added |
| 12 | The interface sketch omitted methods the spec relied on | 10.6 lists them and defers signatures to the real spec |
| 13 | Roadmap postponed the owner's first goal; rename was on the critical path; #59 missing; "M0 settles everything" false | Section 12 rewritten: quota read first, daemon later, #59 in, rename out, real integration and fault tests |
| 14 | (P2) The decision was buried; too many owner questions | Section 1 leads with status; section 13 cut to three questions |

Not changed: the reviewer suggested weights for the owner's goals. Section 7.2 orders the rows by the owner's stated priorities instead of inventing numeric weights the owner has not given.

Also inherited from a findings file and corrected only here: `findings/01-codex.md` maps `stop` to interrupt plus unsubscribe, and says approval requests go to every subscribed connection without the human-only qualification. The findings files are left as written, as the record of what each stream reported.

## 15. Artifacts

| File | What it is |
| --- | --- |
| `BRIEF.md` | The shared brief and capability checklist every stream answered |
| `DECISIONS.md` | The owner's answers and added directions, in order |
| `REVIEW-codex.md` | The Codex review, verbatim |
| `issues/` | Draft issues: the gates and the work needed under both designs |
| `gates/README.md`, `gates/G1.md`, `G2.md`, `G4.md` | Gate results, and what they change in section 10 |
| `findings/00-current-architecture.md` | ccs today, the 50-row coupling inventory, the interface derived from it |
| `findings/01-codex.md`, `01a-codex-published-docs.md` | Codex from source; what the published docs add |
| `findings/02-pi.md` | pi from source |
| `findings/03-opencode.md` | opencode 2 from source |
| `findings/04-other-harnesses-and-protocols.md` | Fourteen other harnesses, ACP in depth, libraries, universal front-ends |
| `findings/05-existing-managers.md` | 45 managers surveyed; adapter layers of eight read in source |
| `findings/06-claude-code-baseline.md` | Claude Code's documented surfaces; headless versus tmux addendum |
| `findings/07-aoe-adopt-vs-build.md` | AoE in depth, T3 Code and Paseo compared, trial scripts |
| `findings/08-pi-as-only-harness.md`, `08a`-`08c` | Cost model, parity table, vendor prices and terms |

Clones made for inspection are under `~/code/open-source/` (Codex, pi, opencode, AoE, Paseo, T3 Code, the ACP repositories and others). Nothing from them was run.
