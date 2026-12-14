---
# managed by template-core
name: python
purpose: The python stack - the package, its tests, its tool config and its make targets.
owner: template
committed: true
contents: [src/, tests/, scaffold/, pyproject.toml, stack.mk, tool config]
---

# python

The python layer of template-core. Who owns what here:

- **template (owned, updated by `make update`):** `stack.mk`, `pyproject.toml` (3-way merged: its
  `[project]` and `[tool.deptry]` are yours), the `*.base.*` tool configs, `pytest.toml`,
  `.coveragerc.toml`, `.pre-commit-config.yaml`, `Dockerfile`, `scaffold/`,
  `src/<package>/module.py`, `observability.py` and `outbound/` (the integrations' shared
  machinery, with `tests/outbound.py` and `tests/test_outbound.py`), and the `hello` example while
  `python_example` is on.
- **seeded (yours from the first commit):** `CHANGELOG.md` and `changelog.d/README.md`
  (libraries: the fragments the release PR collects); the overlays `ruff.toml`, `pyrefly.toml`,
  `.importlinter`; `README.md`; `src/<package>/` (main.py, registry.py, settings.py, the `common`
  module); `tests/conftest.py` and the other seeded tests.
- **project:** every other module, its tests, and anything you add.

`make module NAME=x` adds a module (`KIND=integration`: the port to another system); `make deps` /
`make deps-sync` keep MODULE.md `depends_on` true.

The `worker` interface (background jobs) **requires the db stack** (OD-5): its queue is
procrastinate's, kept in Postgres, so copier refuses `worker` without `db`. It adds
`src/<package>/worker.py` (owned), a `worker` service in compose and `make worker-ping`.
