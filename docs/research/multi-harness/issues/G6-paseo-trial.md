# G6: Paseo trial (optional)

Labels: `multi-harness`, `experiment`. Size: S (about 45 minutes). Optional: run it only if G1 or G2
goes badly, or if the owner wants a third data point.

## Why

Paseo (Apache-2.0, TypeScript) drives Codex through its app-server and pi through RPC natively,
which is the depth option B would build, and exposes account usage as JSON. It drives Claude only
through the Agent SDK, so the native Claude TUI is not its managed session; whether one person using
such a product with their own Claude login is within Anthropic's terms is unresolved. That makes it
a candidate for a **mixed** design (option H): ccs keeps its Claude path, Paseo runs Codex and pi.
It has effectively one author.

Background: `docs/research/multi-harness/findings/07-aoe-adopt-vs-build.md`, section 11. Read at
commit `381fb41`; record the version installed.

## Steps

| #   | Step                                                                                                            |
| --- | --------------------------------------------------------------------------------------------------------------- |
| 1   | `npm install -g @getpaseo/cli`; `paseo daemon start`. Leave the relay off                                       |
| 2   | `paseo run --provider codex "…"`; `paseo ls`; `paseo send`; `paseo logs`; `paseo agent wait`; `paseo permit ls` |
| 3   | The same with pi                                                                                                |
| 4   | `paseo usage ls --json`: is it enough to feed the ccs allocator?                                                |
| 5   | A profile with its own config directory per account: does it work?                                              |
| 6   | Pair a phone directly over the tailnet with a daemon password. Note what push would require                     |
| 7   | Do not sign Claude in through Paseo for this trial                                                              |

## Output

`docs/research/multi-harness/gates/G6.md`: results, and one paragraph on whether a mixed design
(two engines, one list and allocator in ccs) looks workable or just doubles the moving parts.
