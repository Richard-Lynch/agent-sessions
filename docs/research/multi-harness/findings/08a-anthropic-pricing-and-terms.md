# 08a — Anthropic prices, plans and subscription-login terms

Fetched 2026-12-13 from Anthropic pages by a doc-fetch subagent of stream 8; saved by the
coordinator because the subagent's hand-back to its scout failed. Quotes are verbatim unless marked
as summarised. The plan lineup has changed: "Max 5x" is now "Max" ($100) and "Max 20x" is now
"Ultra" ($200).

## 1. API list prices (USD per million tokens)

Source: https://platform.claude.com/docs/en/about-claude/pricing ; model ids from
https://platform.claude.com/docs/en/about-claude/models/overview

| Model (API id)                          | Input | 5m cache write | 1h cache write | Cache hit | Output |
| --------------------------------------- | ----- | -------------- | -------------- | --------- | ------ |
| Claude Fable 5.2 (`claude-fable-5-2`)   | $8    | $10            | $16            | $0.20     | $40    |
| Claude Opus 5.5 (`claude-opus-5-5`)     | $4    | $5             | $8             | $0.20     | $20    |
| Claude Sonnet 5.5 (`claude-sonnet-5-5`) | $2    | $2.50          | $4             | $0.10     | $10    |
| Claude Haiku 5.5, prompts up to 100k    | $0.10 | $0.125         | $0.20          | $0.01     | $0.50  |
| Claude Haiku 5.5, prompts over 100k     | $0.50 | $0.625         | $1             | $0.05     | $2.50  |
| Claude Fable 5.1                        | $10   | $12.50         | $20            | $0.25     | $50    |
| Claude Fable 5                          | $10   | $12.50         | $20            | $1        | $50    |
| Claude Opus 5 / 4.8 / 4.7 / 4.6 / 4.5   | $5    | $6.25          | $10            | $0.50     | $25    |
| Claude Sonnet 5                         | $2    | $2.50          | $4             | $0.20     | $10    |
| Claude Sonnet 4.6                       | $3    | $3.75          | $6             | $0.30     | $15    |
| Claude Haiku 4.5                        | $1    | $1.25          | $2             | $0.10     | $5     |

- Cache hits: "Cache hits and refreshes on Claude Fable 5.2, Claude Mythos 5.2, Claude Fable 5.1,
  and Claude Mythos 5.1 are priced at 0.025x the base input price." "Cache hits and refreshes on
  Claude Opus 5.5 and Claude Sonnet 5.5 are priced at 0.05x the base input price." "All other models
  use the standard 0.1x multiplier."
- Long context: no premium except Haiku 5.5. "Claude 4.6 and later models (except Claude Haiku 5.5)
  ... include the full 1M token context window at standard pricing."
- Batch: "50 percent discount on both input and output tokens"; stacks with caching.
- Fast mode input/output: Fable 5.2 $16/$80, Opus 5.5 $8/$40.
- US-only inference: 1.1x. Web search tool: $10 per 1,000 searches.
- Tokenizer: "Claude 4.7 and later models ... use a newer tokenizer ... approximately 30% more
  tokens for the same text."

## 2. Plans

Source: https://claude.com/pricing (through a summariser), cross-checked against support articles.

| Plan                | Price                            | Published allowance                                                   |
| ------------------- | -------------------------------- | --------------------------------------------------------------------- |
| Pro                 | $20/mo ($17/mo annual)           | Five-hour and weekly limits; Claude Code included                     |
| Max                 | $100/mo                          | 5x Pro every five hours and every week; $100/mo API credits           |
| Ultra (was Max 20x) | $200/mo                          | 10x Pro weekly, no five-hour limit when verified; $200/mo API credits |
| Team Standard seat  | $25/mo ($20 annual)              | "more usage than Pro"                                                 |
| Team Premium seat   | $125/mo ($100 annual)            | "5x more usage than standard seats"                                   |
| Enterprise          | $20/seat plus usage at API rates | Usage billed at API rates                                             |

- "Get five times the Pro plan's usage every five hours and every week."
  [https://support.claude.com/en/articles/11049741-what-is-the-max-plan]
- "Get 10 times the Pro plan's usage every week." "Verified Ultra accounts don't have a five-hour
  limit." "The Max 20x plan is now called the Ultra plan."
  [https://support.claude.com/en/articles/17728952-what-is-the-ultra-plan]
- "These limits are shared across Claude and Claude Code". "Max and Ultra plans also have a
  separate weekly limit for Fable."
  [https://support.claude.com/en/articles/11145838-use-claude-code-with-your-pro-max-or-ultra-plan]
- Fable: on Max, Ultra and Team Premium, "You can use up to 50% of your weekly usage limits on Fable
  models at no extra cost." On Pro and Team Standard, Fable models "run on pay-as-you-go usage
  credits". [https://support.claude.com/en/articles/15424964-claude-fable-models-on-your-plan]
- No page publishes message, hour or token figures for any plan.

## 3. "Extra usage" is now "usage credits"

Source: https://support.claude.com/en/articles/12429409-manage-usage-credits-for-paid-claude-plans

- "Usage credits allow individuals subscribed to paid Claude plans (Pro, Max, and Ultra) to continue
  using Claude after reaching their included usage limits." "Usage credits are billed at standard API
  rates".
- Enabled in Settings > Usage; prepaid, optional auto-reload; a monthly spending cap or unlimited.
- Bundles "save up to 30% compared to standard usage credit rates": $50 for $45, $250 for $200,
  $1,000 for $700; up to $2,000 of discounted bundles a month. The balance applies to "third-party
  products that use your Claude account".
  [https://support.claude.com/en/articles/14246112-buy-usage-bundles]
- **Monthly API credits are separate**: Max $100, Ultra $200. They cover "Claude API, Claude Managed
  Agents, the Claude Agent SDK, and playground" with an API key from a linked Console organisation;
  they do not cover Claude Code; no rollover. These are usable in pi through an API key.
  [https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers]

## 4. Subscription login in third-party tools

**a. Claude Code legal page** [https://code.claude.com/docs/en/legal-and-compliance]:

> OAuth authentication is intended exclusively for purchasers of Claude Free, Pro, Max, Ultra, Team,
> and Enterprise subscription plans and is designed to support ordinary use of Claude Code and other
> native Anthropic applications.
>
> Developers building products or services that interact with Claude's capabilities, including those
> using the Agent SDK, should use API key authentication through Claude Console or a supported cloud
> provider. Anthropic does not permit third-party developers to offer Claude.ai login into their own
> applications, or to route requests through Free, Pro, Max, or Ultra plan credentials on behalf of
> their users. Moreover, developers may not collect, store, or intermediate Claude.ai credentials or
> session tokens — sign-in to a Claude account must complete through Anthropic's own flow.
>
> ... Nor does it prevent an end user from signing in to the unmodified Claude Code binary with their
> own Claude subscription ...
>
> Anthropic reserves the right to take measures to enforce these restrictions and may do so without
> prior notice.

Also: "Advertised usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of
Claude Code and the Agent SDK."

**b. Login support article**
[https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account]:

> Subscription plans can only be used by subscribers, and the usage included in these plans is
> designed to support ordinary use of native Anthropic applications, including the Claude web,
> desktop, and mobile applications and Claude Code.
> The preferred way to access Anthropic services using third-party software, tools, or services
> ("third-party tools"), including open-source projects, is through API key authentication through
> Claude Console or a supported cloud provider, or through linked billing in apps that offer it.
> Anthropic may at its discretion allow paid subscribers who have enabled usage credits to use
> certain third-party tools to access Anthropic services included in paid subscription plans, but
> reserves the right to draw use of such third-party tools from usage credits rather than
> subscription limits. Users are responsible for any usage credit charges incurred this way. Use of
> third-party tools that misrepresent their identity to Anthropic's servers, attempt to route
> third-party traffic against subscription limits, or otherwise violate applicable terms or policies
> is prohibited and such use may be enforced against.

**c. Agent SDK on a plan**
[https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan]:
"Update October 7, 2026: ... when you're signed in with your Claude plan, the Claude Agent SDK and
`claude -p` still draw from your subscription limits." (The June update also named "third-party app
usage"; the October one drops it.)

Reading (b) and (c) together: the Agent SDK and `claude -p` on a plan login draw from plan limits. A
non-Anthropic harness on subscription login is discretionary, may be charged to usage credits at API
rates, and is prohibited if it misrepresents its identity. No official page names pi.

**d. Consumer Terms** [https://www.anthropic.com/legal/consumer-terms] (returned in fragments; check
before citing): no access "through automated or non-human means, whether through a bot, script, or
otherwise" except via an API key "or where we otherwise explicitly permit it"; no sharing of account
credentials.

**e. Agent SDK overview**: "Unless previously approved, Anthropic does not allow third party
developers to offer claude.ai login or rate limits for their products, including agents built on the
Claude Agent SDK."

**f. Linked billing** (beta) is the sanctioned route for third-party coding agents; API-billed.
[https://claude.com/resources/articles/linked-billing-on-claude-platform]

**g. Secondary, unverified**: press reports that from April 2026 third-party harnesses needed extra
usage instead of plan limits; a third-party bug report of an HTTP 400 saying so.

## 5. Prompt caching

Source: https://platform.claude.com/docs/en/build-with-claude/prompt-caching (first two thirds read).
Default TTL 5 minutes, refreshed free on each use; 5-minute write 1.25x input, 1-hour write 2x; up to
4 breakpoints; minimum cacheable length 512 tokens on the current models.

## 6. Could not verify

1. The price table on claude.com/pricing (truncated); prices are from platform.claude.com.
2. Whether pi specifically is allowed, blocked or charged to usage credits: no official page names it.
3. The April 2026 third-party-harness announcement: press only.
4. Team/Enterprise usage-credits article and Commercial Terms: not fetched.
5. The last third of the prompt-caching page.
