---
# managed by template-core
name: logs
purpose: Agent session output, run logs and scratch files for this checkout.
owner: project
committed: false
contents: [session logs, scratch output]
---

# logs

Local only: everything here except this file is gitignored. Point agents and tools here for their
output instead of the repo root or `/tmp`.
