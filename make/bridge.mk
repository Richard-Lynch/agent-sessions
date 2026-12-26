# managed by template-core: the one entrypoint's plumbing (D63). Every repo includes this file
# unchanged. `make <target>` is the only command people, Claude Code, CI, hooks and docs use:
# - host-only targets (HOST_TARGETS) run here: they act on this checkout's containers or on GitHub
#   as you; a stack adds its own with `HOST_TARGETS += ...` in its stack.mk;
# - every other target, run on the host, re-runs itself in this checkout's devcontainer
#   (tools/dev.py starts it if needed, and rebuilds it first if its config changed); inside the
#   devcontainer (IN_DEVCONTAINER=1) it runs directly.
# Every goal is .PHONY, so a file named like a target can never shadow it (TRAP-0017); recipes are
# single tool or script invocations, the logic in devkit-core's `dk` (pinned in the dev image).
SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
MAKEFLAGS += --no-builtin-rules --no-print-directory
.DEFAULT_GOAL := help
HOST_TARGETS += bootstrap up down clean urls repo-check repo-apply friction
# What a host recipe takes from the command line. It reads them from the environment, never as $(ARGS):
# nothing in a value is run, by make ($(value)) or by the recipe's shell. A stack adds its own.
HOST_VARS += ARGS FILE
ifneq ($(IN_DEVCONTAINER),1)
$(foreach v,$(HOST_VARS),$(eval override $(v) := $$(value $(v))))
export $(HOST_VARS)
endif

.PHONY: $(HOST_TARGETS)
bootstrap: ## host: a fresh copy to a GitHub repo with green CI (resumable): [ARGS=--local|--public]
	@python3 tools/dev.py --with-args bootstrap
up: ## host: build/start this checkout's devcontainer
	@python3 tools/dev.py up
down: ## host: stop this checkout's containers (volumes are kept)
	@python3 tools/dev.py down
clean: ## host: remove all this checkout made in Docker (containers, volumes, images)
	@python3 tools/dev.py clean
urls: ## host: where the dev servers' Docker-assigned ports are
	@python3 tools/dev.py urls
repo-check: ## host: compare GitHub settings with .github/ (needs admin gh)
	@python3 tools/dev.py dk repo check
repo-apply: ## host: apply .github/ rulesets, settings, environments, Pages; it stops at a ruleset no file declares (ARGS="--delete-ruleset <name>" deletes it) (needs admin gh)
	@python3 tools/dev.py --with-args dk repo apply
friction: ## host: report a template problem on template-core from a draft (deduped): FILE=logs/friction-x.md [ARGS=--dry-run]
	$(if $(FILE),,$(error FILE is required: a draft, e.g. make friction FILE=logs/friction-x.md))
	@python3 tools/dev.py --with-args dk friction "$$FILE"

ifneq ($(IN_DEVCONTAINER),1)
# On the host: anything else (and `make` alone) runs in the devcontainer, variables passed along
# verbatim: unexpanded ($(value)), single-quoted for the shell, any ' inside it escaped.
FORWARD := $(or $(filter-out $(HOST_TARGETS),$(MAKECMDGOALS)),help)
FORWARD_VARS := ARGS PYTHON VERSION ALIAS NAME DESCRIPTION MODULE STACK MSG REV DB KIND WORKER FILE TYPE TEXT
Q := '
shell-quote = $(Q)$(subst $(Q),$(Q)\$(Q)$(Q),$(value $(1)))$(Q)
.PHONY: $(FORWARD)
$(FORWARD):
	@python3 tools/dev.py run make $@ $(foreach v,$(FORWARD_VARS),$(if $(value $(v)),$(v)=$(call shell-quote,$(v))))
else
.PHONY: help
help: ## list targets (`make` alone)
	@dk help $(MAKEFILE_LIST)
endif
