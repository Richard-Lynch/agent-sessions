# G4: Claude Code headless checks

Labels: `multi-harness`, `experiment`. Size: S (two hours). Needs permission to run live Claude
sessions. Changes no product code. Low priority: it only sizes a later "headless Claude worker"
mode and does not affect the choice between designs.

## Why

Claude Code's structured interface is `claude -p --input-format stream-json --output-format
stream-json` and the Agent SDK on top of it. The docs do not say whether such a session appears in
`claude agents` or in the Claude app, and say the TUI cannot open it while the headless process
holds it. A support article (October 2026) says the Agent SDK and `claude -p` on a plan login draw
from plan limits.

Background: `docs/research/multi-harness/findings/06-claude-code-baseline.md`, addendum.

## Checks

| #   | Check                                                                                                                        |
| --- | ---------------------------------------------------------------------------------------------------------------------------- |
| 1   | Start a stream-json session. Does it appear in `claude agents --json --all`? In the Claude app?                              |
| 2   | Send a second user message mid-turn: queued or rejected? Send an interrupt control request                                   |
| 3   | With `--permission-prompt-tool` or the SDK callback: does a permission request arrive as data, and can it be answered?       |
| 4   | While it runs, try `claude --resume <id>` in a terminal: record the refusal. After it exits, resume in the TUI, then go back |
| 5   | Which hooks fire for a headless session (`Stop`, `Notification`, `SessionEnd`, `StopFailure`)?                               |
| 6   | Does `/usage` on the account move after headless work (plan quota is being used)?                                            |
| 7   | Separately: do `Stop` and `Notification` hooks from a normal `--bg` session give ccs a push signal better than polling?      |

## Output

`docs/research/multi-harness/gates/G4.md`, with the Claude Code version.
