# Draft issues: multi-harness

Drafts only: nothing here has been filed on GitHub. They are filed when the owner says so.

The research did not end with a clear winner (see `../REPORT.md` sections 1 and 8), so these drafts
cover the decision gates and the work needed under both surviving designs. The build issues for
option B (ccs control plane) or option D (Agent of Empires plus a ccs companion) are written after
the gates decide.

| #   | Draft                            | Kind       | Needs the owner?                          | Depends on | Size |
| --- | -------------------------------- | ---------- | ----------------------------------------- | ---------- | ---- |
| 1   | `EPIC-multi-harness.md`          | Epic       | Decision 1 and 2 in the report            | —          | —    |
| 2   | `N1-mcp-unidentified-caller.md`  | Spec fix   | No                                        | —          | S    |
| 3   | `N3-codex-read-and-quota.md`     | Feature    | No                                        | G1 (connection); #59 helps | M    |
| 4   | `N4-quota-model.md`              | Spec       | Review of the model                       | N3         | M    |
| 5   | `G1-codex-daemon-live-checks.md` | Experiment | Permission to run live Codex sessions     | —          | S    |
| 6   | `G2-pi-live-checks.md`           | Experiment | Permission to install pi and run it       | —          | S    |
| 7   | `G3-aoe-trial.md`                | Experiment | Yes: installs AoE, touches agent settings | G1, G2     | S    |
| 8   | `G4-claude-headless-checks.md`   | Experiment | Permission to run live Claude sessions    | —          | S    |
| 9   | `G5-pi-chatgpt-plan-week.md`     | Experiment | Yes: a week of real use                   | G2         | M    |
| 10  | `G6-paseo-trial.md`              | Experiment | Optional                                  | —          | S    |

Rules every implementer must follow (from `AGENTS.md`): `make <target>` is the only entrypoint and
`make check` is the gate; work on a branch and open a PR; never edit template-owned files; no new
`# ruff: ignore`; scratch output goes in `logs/`. Experiments write their results to
`docs/research/multi-harness/gates/<id>.md` and change no product code.
