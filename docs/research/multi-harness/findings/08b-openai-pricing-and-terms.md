# 08b — OpenAI prices, plans and "Sign in with ChatGPT" in third-party tools

Fetched 2026-12-13 from OpenAI's own pages by a doc-fetch subagent of stream 8; saved by the
coordinator because the hand-back reached it instead of the scout. The fetch tool limits verbatim
quotes to about 125 characters and restated tables, so table figures are as read, not
character-exact. `developers.openai.com/codex/*` redirects to `learn.chatgpt.com/docs/*`.

## 1. Plan prices and Codex allowances

Source: https://learn.chatgpt.com/docs/pricing

| Plan             | Monthly price                           | Codex notes                                                     |
| ---------------- | --------------------------------------- | --------------------------------------------------------------- |
| Free             | $0                                      | GPT-6 Luna only                                                 |
| Go               | $8                                      | Lightweight tasks; GPT-6 Luna                                   |
| Plus             | $20                                     | GPT-6.3 Astra, GPT-6.2 Sol, GPT-6 Luna; can extend with credits |
| Pro              | $100, $200 or $500                      | "Pro plans currently have no five-hour limit."                  |
| Business         | $20/user annual, $25 monthly (2+ users) | Credit top-ups                                                  |
| Enterprise / Edu | Contact sales                           | No fixed rate limits on flexible pricing                        |

No Pro-versus-Plus multiplier is published. Estimated local messages per five-hour period for Plus:

| Model         | Messages per 5 hours |
| ------------- | -------------------- |
| GPT-6.3 Astra | 18–150               |
| GPT-6.2 Astra | 6–50                 |
| GPT-6.2 Sol   | 17–180               |
| GPT-6.1 Sol   | 15–160               |
| GPT-6.1 Terra | 35–285               |
| GPT-6 Luna    | 350–3,000            |

- Weekly limits: "Weekly limits may also apply." No numbers.
- Fast mode consumes included usage at 2x to 2.5x.
- Credit rates (credits per 1M tokens, input / cached / output): Astra 200 / 10 / 1,000; Sol
  50 / 2.5 / 250; GPT-6.1 Terra 25 / 1.25 / 125; GPT-6 Luna 2.5 / 0.25 / 12.5. No dollar price per
  credit is published (derived: about $0.04 per credit at API parity).

## 2. API list prices (USD per 1M tokens)

Source: https://developers.openai.com/api/docs/pricing

| Model         | Input | Cached input | Output |
| ------------- | ----- | ------------ | ------ |
| gpt-6.3-astra | 8.00  | 0.40         | 40.00  |
| gpt-6.2-astra | 8.00  | 0.40         | 40.00  |
| gpt-6.2-sol   | 2.00  | 0.10         | 10.00  |
| gpt-6.1-sol   | 2.00  | 0.10         | 10.00  |
| gpt-6.1-terra | 1.00  | 0.05         | 5.00   |
| gpt-6-luna    | 0.10  | 0.01         | 0.50   |
| gpt-5.5       | 5.00  | 0.50         | 30.00  |
| gpt-5.3-codex | 1.75  | 0.175        | 14.00  |

## 3. Is third-party "Sign in with ChatGPT" permitted? Yes: an official programme, and pi is named

- Partner directory: https://learn.chatgpt.com/docs/sign-in-with-chatgpt . Open-source integrations
  listed: **Pi** (linking to github.com/earendil-works/pi), OpenClaw, OpenCode, T3. Commercial apps
  with plan usage: Amp Code, Conductor, Devin, Hermes Agent, Kilo Code, Notion, Vercel, Warp and
  others. "eligible ChatGPT Go, Plus, Pro, and Business subscribers can also choose to use their
  ChatGPT plan for AI requests."
- https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites :
  "Supported open-source tools remain available to all ChatGPT users." "Only sign in to apps and
  sites you trust."
- https://developers.openai.com/siwc/quickstart : "ChatGPT plan usage is available to all
  open-source partners and selected private clients." (It says "Eligible ChatGPT Plus and Pro users",
  which conflicts with the Go/Plus/Pro/Business wording elsewhere.)
- https://developers.openai.com/siwc/token-sharing-open-source : covers "open-source and locally
  hosted apps"; paid or remotely hosted apps must "complete the interest form." Inference goes to
  `POST https://api.openai.com/v1/responses` with the OAuth token; "do not point it at ChatGPT's
  `backend-api` endpoints."
- The older Codex-OAuth route (https://learn.chatgpt.com/docs/app-server, auth section):
  "App-server authentication has never been permitted for commercial or hosted services." Local or
  open-source apps built on it can continue, with migration recommended (paraphrased by the tool).
- Terms of Use (https://openai.com/policies/terms-of-use/, updated 2026-01-16): no clause specific
  to third-party harnesses; general bans on "circumventing any rate limits or restrictions" and on
  sharing account credentials.
- Staff forum post (2026-11-09, https://community.openai.com/t/codex-login-on-3rd-party-apps/1404507):
  OpenAI "provides a supported integration path that can allow eligible users to use their ChatGPT
  plan".

## 4. Shared limits and overage

- Same pool: plan usage "uses your Codex / ChatGPT work usage included in your plan." "App usage
  counts toward your existing plan limits." "An app's limit is a cap, not a separate allowance or a
  reserved portion of your plan."
- Per-app cap: the user sets a weekly limit of 10–100% of overall weekly plan usage.
- At the limit, "the app stops using plan usage unless you've allowed apps to use credits"; credit
  use by apps "is off by default."
- Not stated: whether the five-hour window applies to third-party app usage.
- Codex's app-server exposes `account/rateLimits/read` to "fetch ChatGPT rate limits".

## 5. API key, app-server and SDK

- "API-key sessions use separate API pricing, not your ChatGPT allowance."
- App-server auth modes: `apiKey`, `chatgpt`, experimental `chatgptAuthTokens`.
- App-server for Sign in with ChatGPT clients:
  https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server

## 6. Pi's own statement

Source: https://docs.pi.dev/latest/subscriptions . Two routes: (1) `/login openai`, "Sign in with
ChatGPT": "Pi uses the OpenAI API models on your ChatGPT plan." (Go, Plus, Pro, Business.)
(2) `/login openai-codex`: "Pi uses the Codex models through ChatGPT, the same service the Codex app
uses, with your plan's Codex limits." It adds "Check the provider's own terms."

## Could not verify

1. Weekly limit figures and a dollar price per credit: not published.
2. Pro $100/$200/$500 multipliers versus Plus: not on the pricing page.
3. Which models the Sign in with ChatGPT route exposes ("a model available to the signed-in account").
4. The Plus/Pro versus Go/Plus/Pro/Business eligibility conflict between OpenAI's own pages.
5. The business Services Agreement: not fetched.
