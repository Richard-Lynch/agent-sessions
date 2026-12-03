---
# managed by template-core: updated with the template (lifecycle L9d). Your own skills go beside it.
name: template-clean
description: Stop or remove everything this checkout made in Docker (containers, volumes, images). Use when the user wants to clean up, free disk space, reset the devcontainer, or is done with a checkout or worktree.
user-invocable: true
disable-model-invocation: false
allowed-tools:
  - Bash(make clean:*)
  - Bash(make down:*)
  - Bash(make up:*)
---

# Clean up a checkout (L9d)

Each checkout and git worktree is its own compose project, so cleaning one never touches another.

- `make down`: stop this checkout's containers; the volumes (the venv, any database) are kept.
- `make clean`: remove its containers, volumes and images (shared caches such as `uv-cache`
  stay). Any data in its database volume is gone. Run it before deleting a worktree.
- `make up` starts it again from scratch (`make setup` runs in postCreate).

These are host targets: run them from the host, not inside the devcontainer.
