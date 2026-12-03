---
# managed by template-core
name: tools
purpose: The host bootstrap (dev.py), the one piece of behaviour copied into every repo.
owner: template
committed: true
contents: [dev.py]
---

# tools

Stdlib Python the template owns; `make` runs it (never call it directly). `dev.py` bridges the host
to this checkout's devcontainer and runs `dk` on the host at the dev image's pin. Every other
behaviour is devkit-core's `dk`, installed in the dev image.
