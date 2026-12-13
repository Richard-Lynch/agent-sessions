# G5: pi on the ChatGPT plan for a week

Labels: `multi-harness`, `experiment`. Size: M (a week elapsed; little effort per day). **Needs the
owner**: it is their real work and their plan.

## Why

The owner asked whether pi could replace everything if the token costs work out. What is known:

1. Reproducing the last 30 days of Claude Code traffic on this machine at API list prices costs
   more than ten times the price of the plans (figures withheld from the public copy). So Claude models
   through pi on API billing are not viable for this workload.
2. The ChatGPT plan is officially usable in pi (OpenAI's "Sign in with ChatGPT" programme names Pi)
   and draws on the same limits as Codex, with a per-app weekly cap the user sets.
3. **Unknown**: how much real work a ChatGPT plan absorbs in pi, how the results compare, and what
   replaces sub-agents (most of the Claude cost was sub-agent transcripts; pi has none built in).

Only use can answer the unknowns. Background: `docs/research/multi-harness/findings/08-pi-as-only-harness.md`,
`08b-openai-pricing-and-terms.md`.

## Method

1. **Commit the cost script.** The 30-day aggregation was run from a scratch script. Re-create it
   as a kept script under `tools/` or `python/` (stdlib; reads only token-usage fields, never
   message content; prices in a small table with their source and date) and re-run it. The figure must be reproducible by anyone.
2. Set up pi (from G2) on the ChatGPT plan through the `openai` route, with a per-app cap the owner
   chooses. Do not use the Anthropic subscription login.
3. For a week, do a representative share of real tasks in pi: at least one of each kind the owner
   normally gives Claude Code (a coordinated multi-step change, a review, a research task, a
   quick fix).
4. Each day record: tasks done, the plan's usage reading before and after (Codex's `/status` or
   `account/rateLimits/read`), whether a limit was hit, and a one-line quality note.
5. Try one sub-agent replacement (the shipped example extension, or a popular one) on one task.

## Output

`docs/research/multi-harness/gates/G5.md`: the daily table; percent of the weekly limit consumed
per task type; a projection of what share of the owner's work one ChatGPT plan tier could carry; a
quality comparison in the owner's words; what was missing in pi.

## Decides

Whether pi can be the primary harness for a class of work (and which), and whether option F
(pi as the only harness) is worth reopening.
