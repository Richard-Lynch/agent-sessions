# Screen fixtures

`real_*.bin` are raw pty recordings of Claude Code 2.1.311 (`claude attach` on a 120x40 pty, taken
2026-12-04 from throwaway background sessions that were stopped and removed afterwards), with the
session name, the project directory and the Remote Control link's token replaced
(`demo-recording`, `proj`, zeros). Play them through `agent_sessions.claude.screen` to get the rows
the view parser reads. Placeholder and suggestion text is drawn faint (SGR 2), which is what tells
it from typed text; a permission prompt replaces the prompt line entirely.

The `.txt` files are synthetic: `queued.txt` guesses the shape of a mid-turn screen with a queued
message (not recorded yet), `typing.txt` is the prompt line holding pasted text (the fake shows it
once a paste lands), `garbage.txt` is a screen with no prompt at all. `idle_with_agents.txt` is a
coordinator's screen as `ccs peek` showed it on 2026-12-13 (issue #65), its text replaced: an
idle prompt, no spinner, and the `← 2 agents · 1 shell` status line of a session whose
background subagents are still running.

`soft_wrapped_synthetic.bin` is **not a recording**. It is hand-built (invented text, no private
content) in the same form as the recordings: a 100-column pty stream holding a reply that Claude
Code soft-wrapped at the screen's width, a code line at the same indent that reaches the edge (99 of 100 columns), a right-aligned hint, the input box and the status line. A recording of a real soft-wrapped
reply is still missing: take one from a throwaway session and swap it in.
