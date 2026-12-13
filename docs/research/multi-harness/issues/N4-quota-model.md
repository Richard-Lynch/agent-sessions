# N4: Spec — accounts, billing and quota limits across harnesses

Labels: `enhancement`, `multi-harness`. Size: M. A spec (an extension of #14), not code.

## Why

#14 models an account as "a Claude Code config directory someone logged in to", with pools,
per-repo rules and overrides. Spillover across harnesses needs more than adding a `harness` field,
because what limits a launch is no longer one thing per account.

## What the research found

From `docs/research/multi-harness/REPORT.md` sections 6 and 10.8, and findings `08`, `08a`, `08b`:

1. **Claude**: plan quota through Claude Code (and `claude -p` / the Agent SDK on the owner's own
   login). Five-hour and weekly limits; a separate weekly limit for the top model tier on Max and
   Ultra. Usage is not available from a CLI command; #14 section 8 plans to read the statusline's
   `rate_limits` block.
2. **Codex**: one `CODEX_HOME` per account. `account/rateLimits/read` gives primary and secondary
   windows with percent used and reset times (N3 reads it).
3. **pi**: one agent directory (`PI_CODING_AGENT_DIR`) can hold **several providers and login
   routes**, and a running session can change model and provider. pi reports no quota.
4. **ChatGPT plan in pi** is officially supported and draws on the same plan limits as Codex, with a
   **per-app weekly cap** the user sets (10 to 100 percent of the weekly limit). So two limits apply
   to pi at once: the shared plan limit and pi's own cap.
5. **API keys** have no plan limit, only money. Max and Ultra plans include monthly API credits
   usable with a key.
6. **Claude plan login in pi** gives no plan quota and is the case Anthropic's terms prohibit
   (owner decision pending on whether ccs warns, refuses or ignores).
7. #14's "pools" are _allocation groups_ (which accounts may be chosen together). A _billing pool_
   (which logins draw on the same limit) is a different thing and needs a different name.

## What the spec must define

1. **The nouns**, each separately:
   1. Store: harness and home directory.
   2. Auth route: which provider and which login method a launch is bound to.
   3. Billing: plan, API key, or credits.
   4. Quota limits: zero or more per launch, each with a source, a window, a reading, a reading
      time and a reset time. Several can apply at once (shared plan limit, per-app cap, per-model
      limit).
2. **Shared limits**: how ccs knows two routes draw on one limit (configuration, since nothing
   reports it), and what that means for choice: moving between them cannot refill the shared limit
   but can step around a per-app cap.
3. **Readings**: per-harness source; freshness; what "unknown" and "stale" mean for allocation (the
   proposed rule: never treat unknown as headroom, say so in the output).
4. **Choice at launch**: an ordered preference ("lane") of harness, account and model; first lane
   with headroom wins; the reason is printed and returned over MCP; `--harness` and `--account`
   force a choice. How this composes with #14's allocation groups, per-repo rules and overrides.
5. **Concurrency**: two launches choosing at the same moment.
6. **Model eligibility**: which models a route can run; a lane that names a model the route lacks is
   skipped with a reason.
7. **Paid fallback**: an explicit budget before ccs chooses an API-billed lane; off by default.
8. **After launch**: a conversation never silently changes account (#14). When a limit hits, the
   session is shown as blocked with the reset time, and moving the work is an explicit hand-off
   (#26). What ccs does when a pi session switches provider by itself.
9. **Naming**: rename #14's "pools" or the new term so the two cannot be confused.
10. **Under option D** (Agent of Empires as the engine): the same model feeds AoE's
    `before_session` hook; note what changes.

## Acceptance

1. A spec document under `python/docs/` or as an update to #14, reviewed by the owner.
2. It is written against real readings from N3 (Codex) and the statusline data (#14 section 8), with
   examples from the owner's actual accounts, no credentials included.
3. Each numbered item above is answered or explicitly deferred with a reason.

## Out of scope

Implementation; pi quota (there is none to read); vendor policy.
