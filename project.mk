# This project's own make targets (seeded by template-core; yours to change). Document each with
# `## ` so `make help` lists it. Keep recipes to single tool or script invocations (logic goes in
# tools/ or a stack's code). The root Makefile includes this file on the host and in the
# devcontainer, before the bridge:
# - most targets go inside the `ifeq` below: on the host, the bridge re-runs them in the devcontainer;
# - a target that must run on the host (it needs your git or gh credentials, or Docker as you) goes
#   outside it, listed in HOST_TARGETS.
#
# HOST_TARGETS += release
# .PHONY: release
# release: ## host: tag and push a release: VERSION=v1.2.3
# 	python3 tools/dev.py dk release tag $(VERSION)

ifeq ($(IN_DEVCONTAINER),1)
# .PHONY: seed
# seed: ## load example data
# 	uv --directory python run python -m mypackage.seed

# This is an application: its API is the `ccs` CLI and the MCP tools, so api-check checks those
# modules, not every config dataclass (a deliberate default change cannot pass the whole-package
# check). Remove once template-core gives a project-owned scope:
# https://github.com/Richard-Lynch/template-core/issues/119
api-check:
	dk python api-check agent_sessions.cli agent_sessions.mcp_server
endif
