---
# managed by template-core
name: make
purpose: The make bridge every repo includes, so `make <target>` works the same on the host and in the devcontainer.
owner: template
committed: true
contents: [bridge.mk]
---

# make

`bridge.mk` runs host-only targets on the host and every other target in this checkout's
devcontainer. The targets themselves are in the root `Makefile`, each stack's `stack.mk` and the
project's `project.mk`.
