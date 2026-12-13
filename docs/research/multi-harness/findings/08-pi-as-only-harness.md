# 08 — pi as the only harness: feasibility and cost

Researched 2026-12-13. pi source: `~/code/open-source/pi` (`earendil-works/pi`) at commit
`455dd489cd1cd8de06052c64d98243d5635de799`, read only, never run. Paths marked **[src]** are relative
to that clone. Prices, plans and vendor terms were fetched on this date by three doc-fetch subagents
and are saved next to this file; they are cited as **[08a]** (Anthropic), **[08b]** (OpenAI) and
**[08c]** (other vendors), each of which carries the page URLs and quotes. **[run]** marks numbers
from a read-only script over the owner's local transcripts (aggregates only, no content read out).
**[unverified]** marks anything not confirmed. This file does not repeat `02-pi.md` (control surface)
or `06-claude-code-baseline.md` (Claude Code features).

## Summary

1. **pi cannot be the only harness at today's volume on today's logins.** The last 30 days of Claude
   Code use on this machine would have cost **more than ten times the price of the plans** at API list prices with
   caching [run] (figures withheld from the public copy).
2. **The two vendors point opposite ways.** OpenAI runs an official "Sign in with ChatGPT" programme,
   names Pi as an open-source partner, and counts pi's usage against the normal plan limits [08b].
   Anthropic does not: third-party tools are "preferred" on API keys, subscription use in them is
   discretionary and may be drawn from usage credits at API rates, and tools that "misrepresent their
   identity" are prohibited [08a].
3. **pi's Claude-plan login is the prohibited shape.** Under OAuth it sends `user-agent: claude-cli/…`,
   `x-app: cli`, the "You are Claude Code" system line and Claude Code tool names, in a block the
   source labels "Stealth mode" [src]. pi itself warns the usage is billed per token, not to the plan.
4. So "Claude plan in pi" (one of the owner's four selected logins) buys no plan quota and puts the
   accounts the owner works on at enforcement risk. Claude in pi should be an API key; Max and Ultra
   include $100 / $200 of monthly API credit that works there [08a].
5. "ChatGPT plan in pi" is clean and is real spillover: same pool as Codex CLI, with a per-app weekly
   cap the owner sets [08b]. How much work a Pro plan absorbs is not published; it has to be measured.
6. About three quarters of the 30-day API-equivalent cost was sub-agent traffic and most of it was
   prompt-cache writes and reads [run]. Caching discipline and sub-agent model choice are the cost levers, not prompt size.
7. pi has good cost tooling: cache breakpoints, a 1-hour TTL option, cost-aware cache warming,
   per-request model routing, compaction, and every aggregator and local runtime [src]. None of it
   closes a gap of that size.
8. Feature parity is reachable but is work the owner would own: permissions, sub-agents, plan mode,
   worktrees, background sessions, web search and the phone surface are all extensions or ccs's job.
   Remote Control and agent teams have no pi equivalent.
9. A pi-only ccs would be simpler than a multi-harness one (one adapter, one event model, no
   capability matrix), but not by much: the daemon, registry, worktrees, crew and phone surface are
   needed either way, and pi-only makes ccs responsible for things Claude Code gives for free.
10. **Verdict: option 2.** pi as the customised primary for everything it can pay for (ChatGPT plan,
    API credit, cheap models), with Claude Code kept for Claude plan quota and Codex CLI kept as the
    reference client for the ChatGPT plan. The fact that would change it is in section D.

## A. Money and quota

### A1. Subscription logins pi supports

| #   | Login (pi provider id)                          | What is actually going on in pi                                                                                                                                                                                                                                                                                                                                                                              | Billing                                                                                                                                                                                                                                                                                  | Vendor's position on third-party use                                                                                                                                           | Suggestion                                                                                                           |
| --- | ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------- |
| 1   | ChatGPT plan, "Sign in with ChatGPT" (`openai`) | OAuth with a per-install dynamic client (`client_id=dynamic_agent_client`, `agent_name_hint=Pi`, scope `chatgpt.tokens.use.direct`); the token is sent to `api.openai.com/v1` as the API key [src `packages/ai/src/auth/oauth/openai-chatgpt.ts:1-27,250-263,305-307`]. Decision models are excluded [src `packages/coding-agent/docs/subscriptions.md:47`].                                                 | Counts against the plan: "App usage counts toward your existing plan limits"; per-app weekly cap of 10–100%; credits for apps off by default [08b §4].                                                                                                                                   | **Permitted and supported.** Pi is listed in OpenAI's partner directory; "ChatGPT plan usage is available to all open-source partners" [08b §3].                               | Use this one. It is the sanctioned route.                                                                            |
| 2   | ChatGPT plan, Codex route (`openai-codex`)      | OAuth with client id `app_EMoamEEZ73f0CkXaXp7hrann` and `originator=pi`; requests go to `chatgpt.com/backend-api` with `originator: pi` [src `packages/ai/src/auth/oauth/openai-codex.ts:22-34,290-305`, `packages/ai/src/api/openai-codex-responses.ts:45,292-293`]. Models: GPT-6.3/6.2/6 Astra, 6.2/6.1/6 Sol, 6.1 Terra, 6 Luna, 5.6 family [src `packages/ai/catalog/providers/openai-codex.ts:16-31`]. | Plan's Codex limits; the backend returns `usage_limit_reached` with `plan_type` and `resets_at` [src `openai-codex-responses.ts:1627-1635`].                                                                                                                                             | Older route. OpenAI's new guide says not to point clients at `backend-api`; local and open-source apps on the app-server route "can continue", migration recommended [08b §3]. | Prefer row 1; keep this only if a model is missing there. Whether that client id is Codex CLI's own is [unverified]. |
| 3   | Claude Pro/Max/Ultra (`anthropic` OAuth)        | Authorises at `claude.ai/oauth/authorize` with scopes including `user:sessions:claude_code` [src `packages/ai/src/auth/oauth/anthropic.ts:14-27`]. Requests carry `user-agent: claude-cli/2.1.322`, `x-app: cli`, system line "You are Claude Code, Anthropic's official CLI for Claude." and Claude Code tool names [src `packages/ai/src/api/anthropic-messages.ts:110-111,1206-1219,1347,1404-1412`].     | pi's own warning: "Third-party harness usage draws from extra usage and is billed per token, not your Claude plan limits" [src `packages/coding-agent/src/modes/interactive/interactive-mode.ts:349`; default on, `core/settings-defaults.ts:54`]. Not listed in pi's subscriptions doc. | **Not permitted as built.** See A2.                                                                                                                                            | Do not use on the owner's working accounts. API key instead.                                                         |
| 4   | GitHub Copilot (`github-copilot`)               | Device-code OAuth, then `copilot_internal/v2/token`; sends `User-Agent: GitHubCopilotChat/0.35.0` [src `packages/ai/src/auth/oauth/github-copilot.ts:12-15,59-61`].                                                                                                                                                                                                                                          | GitHub AI Credits, counted server-side [08c #1].                                                                                                                                                                                                                                         | OpenCode is the only officially partnered third-party client; pi is not named [08c #1]. pi presents as Copilot Chat.                                                           | Skip unless the owner already pays for Copilot; same identity concern as row 3, weaker terms text.                   |
| 5   | Google AI Ultra (`google-ai-ultra`)             | Google OAuth desktop client with DPoP, scope `generative-language.peruserquota`; Google approves each app's client separately [src `packages/ai/src/auth/oauth/google-ai-ultra.ts:1-27`]. Sign-in ends after 7 days [src `docs/subscriptions.md:66`].                                                                                                                                                        | A separate added allowance, no figure published [08c #2].                                                                                                                                                                                                                                | **Permitted: Pi is a named eligible app**, in a pilot that ends 2027-01-09. Unpaid Services terms: prompts may be logged and read by reviewers [08c #2].                       | Not for private code. Pilot may not continue.                                                                        |
| 6   | SuperGrok / X Premium (`xai`)                   | Device-code OAuth, scope includes `grok-cli:access` [src `packages/ai/src/auth/oauth/xai.ts:8-11`].                                                                                                                                                                                                                                                                                                          | No published allowance [08c #3].                                                                                                                                                                                                                                                         | Official for OpenCode only; "more open-source agents ... coming soon"; pi not named [08c #3].                                                                                  | Skip.                                                                                                                |
| 7   | Kimi Code (`kimi-coding`)                       | Device-code OAuth or the plan's API key [src `packages/ai/src/auth/oauth/kimi-coding.ts:1-16`].                                                                                                                                                                                                                                                                                                              | Counts against the membership quota [08c #4].                                                                                                                                                                                                                                            | Third-party tools allowed by API key; "tampering with the client identifier" is a violation; pi not named. What user agent pi sends is [unverified].                           | Possible cheap spillover; check the user agent first.                                                                |
| 8   | Meta Muse (`meta`)                              | Device-code OAuth that mints a key at `api.meta.ai/muse-code/key` [src `packages/ai/src/auth/oauth/meta.ts:4-25`].                                                                                                                                                                                                                                                                                           | [unverified]                                                                                                                                                                                                                                                                             | Not researched.                                                                                                                                                                | Skip.                                                                                                                |
| 9   | OpenCode Go, Z.AI GLM, Qwen, Xiaomi token plans | Plan API keys [src `docs/subscriptions.md:38-41`].                                                                                                                                                                                                                                                                                                                                                           | Plan quotas.                                                                                                                                                                                                                                                                             | OpenCode Go ($10/mo) names pi as a validated client; Z.AI restricts its plan to "officially supported tools" [08c #5, #6].                                                     | OpenCode Go is the one clean, cheap option here.                                                                     |

pi shows no plan quota for any of these (02-pi.md row 13). Third-party extensions fill this for
ChatGPT: `patlux/pi-chatgpt-limit` (24 stars, last push 2026-05-26), `mattleong/pi-better-openai` (68,
2026-07-11) [gh, 2026-12-13; code not audited].

### A2. Anthropic: what the terms say, and what "extra usage" is

- **Wording** [08a §4]: OAuth "is designed to support ordinary use of Claude Code and other native
  Anthropic applications"; "The preferred way to access Anthropic services using third-party software
  ... is through API key authentication"; Anthropic "may at its discretion allow paid subscribers who
  have enabled usage credits to use certain third-party tools ... but reserves the right to draw use of
  such third-party tools from usage credits rather than subscription limits"; "Use of third-party tools
  that misrepresent their identity to Anthropic's servers ... is prohibited and such use may be
  enforced against."
- **"Extra usage" is now called "usage credits"** [08a §3]: prepaid credit on Pro, Max and Ultra,
  enabled in Settings > Usage, "billed at standard API rates", with a monthly cap or unlimited and
  optional auto-reload. Bundles give up to 30% off ($1,000 for $700), limited to $2,000 of discounted
  bundles a month, so the most a month can save is about $600.
- **Monthly API credits are separate**: Max $100, Ultra $200, used with an API key from a linked
  Console organisation; they do not cover Claude Code and do not roll over [08a §3]. These are usable
  in pi within the terms.
- **What still draws from plan limits**: the Agent SDK and `claude -p` signed in with the plan [08a
  §4c]. A harness that wraps the unmodified `claude` binary keeps plan quota; pi does not do that.
- **Reading**: no Anthropic page names pi [08a §6]. Best case, pi on a Claude login is charged to
  usage credits at API rates (which is what pi's warning says). Worst case, it is enforced against as
  identity misrepresentation. Neither case gives plan quota.

### A3. Current prices

API list, USD per million tokens [08a §1, 08b §2]. pi's bundled catalog agrees for Fable 5.2 and the
GPT-6 family [src `packages/ai/catalog/providers/anthropic.ts:30`, `catalog/families/openai.ts:28-40`].

| #   | Model             | Input | Cache write (5 min / 1 h) | Cache read | Output |
| --- | ----------------- | ----- | ------------------------- | ---------- | ------ |
| 1   | Claude Fable 5.2  | 8     | 10 / 16                   | 0.20       | 40     |
| 2   | Claude Opus 5.5   | 4     | 5 / 8                     | 0.20       | 20     |
| 3   | Claude Sonnet 5.5 | 2     | 2.50 / 4                  | 0.10       | 10     |
| 4   | Claude Haiku 5.5  | 0.10  | 0.125 / 0.20              | 0.01       | 0.50   |
| 5   | GPT-6.3 Astra     | 8     | 10 [src, pi catalog]      | 0.40       | 40     |
| 6   | GPT-6.2 Sol       | 2     | 2.50 [src, pi catalog]    | 0.10       | 10     |
| 7   | GPT-6.1 Terra     | 1     | 1.25 [src, pi catalog]    | 0.05       | 5      |
| 8   | GPT-6 Luna        | 0.10  | 0.125 [src, pi catalog]   | 0.01       | 0.50   |

Haiku 5.5 is five times dearer above 100k prompt tokens. OpenAI doubles input and cache prices above
272k prompt tokens [src `catalog/families/openai.ts:7-23`].

Plans [08a §2, 08b §1]. No vendor publishes token or dollar allowances.

| #   | Plan         | Monthly            | Published allowance                                                                  |
| --- | ------------ | ------------------ | ------------------------------------------------------------------------------------ |
| 1   | Claude Pro   | $20                | Five-hour and weekly limits; Fable is pay-as-you-go                                  |
| 2   | Claude Max   | $100               | 5x Pro; Fable up to 50% of the weekly limit; $100 API credit                         |
| 3   | Claude Ultra | $200               | 10x Pro weekly, no five-hour limit when verified; $200 API credit (was "Max 20x")    |
| 4   | ChatGPT Plus | $20                | Estimated 17–180 GPT-6.2 Sol messages per five hours; weekly limits "may also apply" |
| 5   | ChatGPT Pro  | $100, $200 or $500 | "no five-hour limit"; no multiplier published                                        |

### A4. Worked cost model: the last 30 days

Method [run]: a stdlib script (`python3 -I`) walked the owner's Claude Code transcript
directories for both configured accounts, took every assistant record in the 30 days to
2026-12-13, kept one record per API response and summed the `usage` token fields per model. No
message content was read. Tokens were priced at the API list prices in `08a`, with caching.

**The per-model table, totals, per-account split and sensitivity table are withheld from this
public copy** (the owner keeps the unredacted file locally). What they showed:

1. The API-equivalent cost was more than ten times the price of two top-tier plans (the owner's
   actual plan tiers are [unverified]).
2. One mid-tier model accounted for most of it.
3. Cache reads were the largest component, then five-minute cache writes, then output. Uncached
   input was negligible.
4. Sub-agent and sidechain transcripts were about three quarters of the total.
5. Repricing the same tokens on the cheapest capable model, or on Sonnet-class models, still
   left every scenario several times the subscription price. A small share of cache misses
   raises the cost sharply.

Assumptions and limits: token counts are Claude Code's and would differ in pi (smaller base
prompt, different tools, different compaction); only this machine's config directories are
counted, so cloud sessions and any other machine are missing; transcript retention may have
removed some early-window sessions [unverified]; Codex CLI usage is not included.

### A5. pi-side levers on cost

| #   | Lever                       | What is actually going on                                                                                                                                                                                                                                                                                                                                                                     | Suggestion                                                                                                                                                                         |
| --- | --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Anthropic cache breakpoints | pi sets `cache_control` on the system block(s), the last tool definition and the last user message [src `packages/ai/src/api/anthropic-messages.ts:1404-1428,1714-1735,1857`]. Default TTL is 5 minutes; `PI_CACHE_RETENTION=long` or `cacheRetention: "long"` asks for 1 hour (2x write price) [src `anthropic-messages.ts:84-107`].                                                         | Equivalent to Claude Code's caching. Leave on "short" plus warming.                                                                                                                |
| 2   | Cache warming               | Setting `cacheWarming` (`off`/`streaming`/`idle`, default `idle`): pi re-reads the prompt just before the TTL lapses, during runs and for up to 30 idle minutes, only when the expected saving is at least $0.05 [src `packages/coding-agent/docs/settings.md:24-26`, `packages/ai/src/cache-warming.ts:31-43`]. `notices.cacheMisses` reports re-billed prompts [src `docs/settings.md:20`]. | Directly targets the 34% of cost that is cache writes. Turn the cache-miss notice on.                                                                                              |
| 3   | OpenAI caching              | `prompt_cache_key` is the session id [src `packages/ai/src/api/openai-codex-responses.ts:600`]. From GPT-5.6 OpenAI charges for cache writes and entries live 30 minutes; pi does not warm them [src `packages/ai/catalog/providers/openai.ts:119-127`].                                                                                                                                      | Nothing to tune.                                                                                                                                                                   |
| 4   | Compaction                  | Auto-compacts when context exceeds the window minus 16,384 tokens, keeps the last 20,000 tokens, summarises the rest; summary requests skip cache writes [src `packages/coding-agent/docs/compaction.md:22,28-34,44`, `src/core/settings-defaults.ts:11-12`].                                                                                                                                 | With 1M-token windows this fires late; a lower manual threshold (extension or `/compact`) cuts cache-read volume.                                                                  |
| 5   | Base prompt size            | pi's default system prompt is one identity sentence, a tool list for `read`, `bash`, `edit`, `write`, a few rules and a docs pointer [src `packages/coding-agent/src/core/system-prompt.ts:76,172-187`]. Claude Code's prompt and tool set are far larger; its exact size was not measured [unverified].                                                                                      | Real but small: at Opus 5.5 cache-read price, 20,000 fewer prefix tokens over 102,000 responses is about $400 a month.                                                             |
| 6   | Model switching             | `/model`, `--model provider/id:thinking`, RPC `set_model`; a switch re-bills the prompt on the new model (that is what the cache-miss notice is for).                                                                                                                                                                                                                                         | Switch at task boundaries, not mid-task.                                                                                                                                           |
| 7   | Routing                     | "Virtual models": an extension registers a model whose router picks a physical model per request [src `packages/coding-agent/docs/virtual-models.md:1-5,37-55`].                                                                                                                                                                                                                              | The place to encode "cheap model for sub-agents, strong model for the lead".                                                                                                       |
| 8   | Cheaper sub-agents          | Not built in. `nicobailon/pi-subagents` (4,348 stars, pushed 2026-12-12) and the shipped `examples/extensions/subagent/` spawn separate pi processes, each with its own model.                                                                                                                                                                                                                | The biggest lever: about three quarters of cost was sub-agent traffic, most of that on Opus 5.5. Moving that share to Sonnet 5.5 or GPT-6.2 Sol would cut it by roughly a quarter. |
| 9   | Aggregators                 | OpenRouter (OAuth or key), Vercel AI Gateway, Cloudflare AI Gateway, OpenCode Zen, Bedrock, Vertex, Azure [src `packages/ai/src/providers/`]. OpenRouter passes provider prices through with a 5.5% fee on card top-ups [08c #7].                                                                                                                                                             | No saving on Claude or GPT; useful for a single bill and for open-weight models.                                                                                                   |
| 10  | Local models                | llama.cpp is a built-in extension; Ollama and any OpenAI-compatible endpoint through `models.json` [src `packages/coding-agent/docs/llama-cpp.md`, `docs/models.md:65`].                                                                                                                                                                                                                      | Zero marginal cost for mechanical sub-agent work; quality is the owner's call.                                                                                                     |

## B. Capability parity

"Extension" columns give GitHub stars and last push on 2026-12-13 [gh]; extension code was not audited.

| #   | What the owner uses today                       | pi                                                                                                                                                                                                                 | Status                     | Suggestion                                                                                   |
| --- | ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------- | -------------------------------------------------------------------------------------------- |
| 1   | Background sessions (`claude --bg`, agent view) | No daemon or detached mode (02-pi.md row 2). `pi --mode rpc` under a supervisor, or the TUI in tmux.                                                                                                               | Must be built (ccs daemon) | Already the plan in DECISIONS round 2 #2.                                                    |
| 2   | Phone access (Claude Remote Control)            | None first-party. `agegr/pi-web` (8,685, 2026-12-13), `jacobaraujo7/remote_pi` (521), `BlackBeltTechnology/pi-agent-dashboard` (367).                                                                              | Third-party or build       | The owner already accepted a ccs-owned or third-party surface (round 2 #1).                  |
| 3   | Hooks (35 events, shell commands)               | No shell hooks. In-process TypeScript extensions with 30+ events, including a blocking `tool_call` (02-pi.md row 11).                                                                                              | Native, different shape    | Each existing hook is rewritten as an extension; more capable, more code.                    |
| 4   | Skills                                          | Agent Skills spec; loads `<agent-dir>/skills`, `.pi/skills`, `~/.agents/skills`, `.agents/skills`, and any path in the `skills` setting [src `packages/coding-agent/docs/skills.md:7,61`, `docs/settings.md:161`]. | Native                     | Reuse as-is by adding `~/.claude/skills` and `.claude/skills` to the `skills` setting.       |
| 5   | Plugins and marketplaces                        | "Pi packages" from npm or git (`pi install`), bundling extensions, skills, prompts, themes. No Claude plugin format.                                                                                               | Native, incompatible       | Claude plugins must be repackaged; their skills carry over, their hooks and agents do not.   |
| 6   | Subagents                                       | Not built in ("skips features like sub-agents and plan mode" [src `README.md:19`]). `nicobailon/pi-subagents` (4,348, 2026-12-12), `tintinweb/pi-subagents` (1,546, 2026-12-13), shipped example.                  | Popular extension          | Pick one and pin it.                                                                         |
| 7   | Agent teams, cross-session messaging            | `nicobailon/pi-intercom` (639, 2026-11-24).                                                                                                                                                                        | Extension, or ccs crew     | This is ccs's crew epic.                                                                     |
| 8   | Dynamic workflows                               | Nothing equivalent found.                                                                                                                                                                                          | Must be built              | Script orchestration over RPC or the SDK.                                                    |
| 9   | MCP servers                                     | Built-in client, `~/.pi/agent/mcp.json` in the standard `mcpServers` shape (02-pi.md row 12). Does not read `.mcp.json` or `~/.claude.json`.                                                                       | Native                     | Copy server entries across; same JSON shape.                                                 |
| 10  | Permission modes and auto mode                  | None: "Pi does not include a built-in permission system" [src `README.md:90`]. Examples `permission-gate.ts`, `confirm-destructive.ts`, `protected-paths.ts` [src `packages/coding-agent/examples/extensions/`].   | Must be built              | A real regression for phone-launched sessions. Nothing like the auto-mode classifier exists. |
| 11  | Sandbox (Codex's, Claude Code's)                | None built in. Container routes: Gondolin micro-VM example, Docker (02-pi.md row 15).                                                                                                                              | Must be assembled          | Run pi sessions in a container if permissions stay off.                                      |
| 12  | Worktrees                                       | None (02-pi.md row 14).                                                                                                                                                                                            | ccs owns                   | Already ccs's job.                                                                           |
| 13  | `CLAUDE.md` / `AGENTS.md` memory                | Loads `AGENTS.override.md`, `AGENTS.md`, `CLAUDE.md` from the directory chain [src `packages/coding-agent/src/core/resource-loader.ts:215`]. Whether `@file` imports inside them are expanded is [unverified].     | Native                     | This repo's `CLAUDE.md` is only `@AGENTS.md`; pi reads `AGENTS.md` directly, so it works.    |
| 14  | Auto-memory directory                           | Nothing equivalent found.                                                                                                                                                                                          | Must be built              | A skill or extension.                                                                        |
| 15  | Slash commands                                  | Prompt templates (`<agent-dir>/prompts`, `.pi/prompts`), `/skill:name`, extension commands. Does not read `.claude/commands` (no `.claude` path anywhere in pi's source or docs, searched).                        | Native, different location | Point the `prompts` setting at existing command files; frontmatter differences untested.     |
| 16  | Plan mode                                       | Shipped example `examples/extensions/plan-mode/`.                                                                                                                                                                  | First-party example        | Install the example.                                                                         |
| 17  | Web search and fetch                            | No built-in tool and no provider server-side search wired up (searched `packages/ai/src` and `packages/coding-agent/src` for `web_search`: no hits). `mavam/webfox` (94, 2026-12-04), or an MCP search server.     | Extension or MCP           | Use an MCP search server; costs are separate.                                                |
| 18  | Task list                                       | `tintinweb/pi-tasks` (253, 2026-10-13); shipped `todo.ts` example.                                                                                                                                                 | Extension                  |                                                                                              |
| 19  | IDE integration                                 | ACP adapter `svkozak/pi-acp` (820, 2026-12-09) for Zed.                                                                                                                                                            | Third-party                |                                                                                              |
| 20  | Codex review mode                               | Nothing equivalent; a prompt template would approximate it.                                                                                                                                                        | Must be built              | Keep Codex CLI for reviews.                                                                  |
| 21  | Usage and quota display                         | Per-session tokens and cost only (02-pi.md row 13).                                                                                                                                                                | Small extensions           | ccs's usage-aware allocation would need its own source for pi.                               |

Model-quality caveats, limited to what the evidence shows:

1. Some models are refused on plan logins: the Codex backend rejects GPT-5.5 and GPT-5.3 Codex Spark
   "when using Codex with a ChatGPT account" [src `packages/ai/catalog/providers/openai-codex.ts:12-15`].
2. Vendor server-side tools (web search and the like) are not available in pi (row 17).
3. Under Anthropic OAuth pi must rename its tools to Claude Code's names and prepend the Claude Code
   identity line [src `anthropic-messages.ts:1347,1404-1412`]: the model is told it is a product it is
   not running in.
4. No evidence was found, in pi's source or the fetched pages, that Claude or GPT models perform
   worse in pi than in their vendor harness. That question is open, not answered.

## C. What "pi only" would mean for agent-sessions

Module names and line counts are from `00-current-architecture.md` §2.1.

| #   | Part of ccs                                                                                              | pi-only outcome                                                                                                                                              |
| --- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | `claude/process.py`, `argv.py`, `state.py` parsing, `view.py`, `jobs.py`, `trust.py` (about 890 lines)   | Deleted, replaced by an RPC supervisor and an event mapper. No screen scraping: state comes from `agent_start` / `agent_settled` / `extension_ui_request`.   |
| 2   | `claude/debug_log.py`, the heal ladder in `supervise.py`, phone-link scraping (about 630 lines)          | Deleted with Remote Control. The supervisor's decision loop stays for process health.                                                                        |
| 3   | `accounts.py`, `account_ops.py` (about 1,180 lines)                                                      | Rewritten smaller: an account is an agent dir (`PI_CODING_AGENT_DIR`) plus a provider; selection and override logic stays; health is `pi auth check`.        |
| 4   | `claude/transcripts.py`                                                                                  | Replaced by a reader for pi's JSONL tree.                                                                                                                    |
| 5   | `sessions.py`, `keepalive.py`, `registry.py` shape, locks, picker, `worktrees.py`, `dirs.py`, MCP server | Stay. pi has no registry of live sessions and no worktrees, so ccs must own both.                                                                            |
| 6   | The planned daemon, crew, and phone surface                                                              | All still needed, and the phone surface becomes mandatory rather than optional because Remote Control is gone.                                               |
| 7   | New obligations                                                                                          | A permission gate and approval relay, a sub-agent choice, usage tracking with no vendor quota endpoint, and a version pin against a weekly-release upstream. |

Is pi-only materially simpler than multi-harness? Somewhat. It removes the harness interface, the
capability-flag matrix, two adapters (Claude, Codex) and the tmux fallback, and it gives one clean event
model. It does not remove the daemon, registry, worktrees, crew or phone surface, which are most of the
planned work. It adds the row-7 obligations. The honest size is "one adapter instead of three", traded
for owning features Claude Code ships.

Reverse risk, single-project dependence: pi is MIT, 126,977 stars and 16,472 forks, created 2025-08-09
[gh]. Within the last year the repo, npm scope and owner changed, it ships about weekly, and no
compatibility promise for RPC or the session format was found (02-pi.md risks 1 and 2). Two of its
subscription logins depend on presenting another client's identity (A1 rows 3 and 4), which a vendor
can end without notice. The licence and the fork count make abandonment survivable; churn is the real
cost. Against that, pi-only removes dependence on any one model vendor, which is the owner's stated
hedge.

## D. Verdict options

| #   | Option                                                                                | For                                                                                                                                                                                                                                                                                | Against                                                                                                                                                                                                                                                            |
| --- | ------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | pi as the only harness                                                                | One adapter and one event model; full customisation; no model-vendor lock-in; ChatGPT plan is usable within terms.                                                                                                                                                                 | Claude plan quota is lost: many times the plan price at current volume and model mix, or a forced move to GPT models on a plan whose capacity is unpublished. Loses Remote Control, auto mode, agent teams, Codex review and sandbox. Single fast-moving upstream. |
| 2   | pi as the primary custom harness; Claude Code and Codex CLI kept for their plan quota | Keeps the cheapest tokens the owner has (Claude plans in Claude Code). Adds real spillover (ChatGPT plan in pi and in Codex share one pool, with a cap per app) and a vendor hedge. The customisation goal is met where pi runs. ccs's multi-harness design is what makes it work. | Three adapters to maintain. Two sets of skills, hooks and settings to keep in step. Claude sessions and pi sessions behave differently (permissions, phone).                                                                                                       |
| 3   | pi as one harness among several, no special status                                    | Least commitment to pi's churn.                                                                                                                                                                                                                                                    | Does not deliver the "harness customised the way I like" goal: no investment in extensions, routing or a shared prompt set. Same adapter cost as option 2.                                                                                                         |

**The evidence supports option 2 for this owner.** Quota spillover and vendor hedge are both served by
pi on the ChatGPT plan and on API credit; the customisation goal is served by making pi the place where
extensions, routing and prompts are invested; and the Claude plans keep doing the bulk of the work in
Claude Code, where their quota is valid.

Suggested split of the pi work (the owner asked whether to split it out):

1. **pi adoption and setup**, independent of ccs: install and pin; agent dir per login; `openai` Sign in
   with ChatGPT with a per-app weekly cap; an Anthropic API key fed by the Max/Ultra monthly API credit;
   `skills` and `prompts` settings pointed at the existing Claude assets; `mcp.json`; a permission-gate
   extension; one sub-agent package; cache-miss notices on.
2. **pi in ccs**: the adapter in `02-pi.md`, unchanged by this file.
3. **A measured trial** before any "replace everything" decision: one week of real work in pi on the
   ChatGPT plan, recording plan usage consumed and API-equivalent cost per session.

**The single fact that would change the verdict**: whether subscription quota for the models the owner
relies on is usable in pi within the vendor's terms. Today it is for OpenAI and is not for Anthropic.
Option 1 becomes viable if either (a) Anthropic names pi as a permitted third-party tool drawing from
plan limits, or adds it to linked billing at plan rates, or (b) the trial in step 3 shows a ChatGPT Pro
plan absorbs the owner's volume on GPT models at acceptable quality. A lesser route to the same end is
(c) a pi that drives the unmodified `claude` binary (`claude -p` and the Agent SDK still draw from plan
limits [08a §4c]); pi does not do this today and it would be a ccs-side or extension-side build.

## What ccs would need to build

Nothing beyond `02-pi.md` for option 2, plus two items this file adds:

1. Account records need a billing kind (`plan`, `plan-shared-pool`, `api`, `credit`) so allocation can
   prefer plan quota and treat ChatGPT-in-pi and Codex CLI as one pool.
2. ccs should refuse, or at least warn on, a pi account whose provider is Anthropic OAuth. This is a
   security-and-money posture decision for the owner; it is drafted here, not decided.

## What this could replace or own in ccs

Under option 2, nothing new. Under option 1, see section C.

## Open questions

1. Which Claude plan tiers do the two accounts hold? It sets the exact ratio in A4, not the conclusion.
2. How much work does a ChatGPT Pro plan ($100, $200, $500) absorb in pi? Unpublished; needs the trial.
3. Does the five-hour window apply to Sign in with ChatGPT app usage on Plus? Not stated [08b §4].
4. Is `app_EMoamEEZ73f0CkXaXp7hrann` the Codex CLI's own client id, and will OpenAI keep the
   `backend-api` route open for pi? If not, `openai-codex` models that the `openai` route lacks go away.
5. Does pi expand `@file` imports in `CLAUDE.md` / `AGENTS.md`, and do Claude command files work as pi
   prompt templates unchanged? Needs a run with pi installed.
6. What user agent does pi send to Kimi and xAI? Kimi's terms make that matter.
7. Would Anthropic's linked billing (beta) accept pi, and at what rate? Not researched beyond [08a §4f].
8. Was the 30-day window complete? Transcript retention and other machines could hide usage; the
   figure is a lower bound.
