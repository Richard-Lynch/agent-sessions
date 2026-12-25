# managed by template-core: `make` lists targets; `make check` is the gate (D63).
# The core's targets are here; each stack adds its own in <stack>/stack.mk and feeds the aggregates
# through STACK_SETUP, STACK_LINT, STACK_CHECK, STACK_FIX, STACK_TEST, STACK_AUDIT and STACK_UPGRADE
# (not LINT etc.: make predefines some of those). A stack's STACK_CHECK entry is its whole gate,
# `<stack>-check`, which its CI caller runs (.github/workflows/<stack>.yml); a check that needs the
# full history (the python library's changelog fragments) goes in STACK_CHECK_CORE, which the core's
# job runs with every commit fetched. A stack with its own prek project adds it to STACK_PREK
# (`python/`), and the core's hooks skip it. This project's own targets go in project.mk (seeded;
# yours), never here. The stacks' files and project.mk come before
# the bridge, so a `HOST_TARGETS += x` in them reaches it; each keeps its devcontainer targets inside
# `ifeq ($(IN_DEVCONTAINER),1)`.
include $(sort $(wildcard */stack.mk))
-include project.mk
include make/bridge.mk

ifeq ($(IN_DEVCONTAINER),1)
.PHONY: setup setup-core check check-core lint lint-core fix test audit upgrade drift update docs-index
.PHONY: add-stack remove-stack template-why regenerate

setup: setup-core $(STACK_SETUP) ## install every stack's dependencies and the git hooks (postCreate)

setup-core:
	git config core.hooksPath .githooks

check: check-core $(STACK_CHECK) ## the gate: everything CI checks (the core's and each stack's)

check-core: lint-core $(STACK_CHECK_CORE) ## the core's gate (CI's core job, full history): its lint, the stacks' history checks, then gitleaks over every commit
	gitleaks git --redact --no-banner

lint: lint-core $(STACK_LINT) ## every prek hook over every file (each stack's too), then each stack's lint

# The core's prek hooks over every file (each stack's prek project runs in its own lint).
lint-core:
	prek run --all-files $(addprefix --skip ,$(STACK_PREK))
	dk docs check

docs-index: ## rewrite REPO.md's index and required-checks table from every PURPOSE.md, MODULE.md and ruleset (`make lint` fails if stale)
	dk docs index

fix: $(STACK_FIX) ## format + autofix every stack
	@:

test: $(STACK_TEST) ## every stack's tests; extra arguments: ARGS="-k hello -x"
	@:

audit: $(STACK_AUDIT) ## known vulnerabilities in every stack's locked dependencies
	@:

# A recipe that runs the gate (or setup) clears ARGS: a command-line variable reaches every sub-make,
# so `make update ARGS="-d reseed=[python]"`'s copier arguments would become pytest's
# (https://github.com/Richard-Lynch/template-core/issues/189).
upgrade: $(STACK_UPGRADE) ## upgrade every stack's dependencies inside the cooldown, then run the gate
	$(MAKE) check ARGS=

drift: ## fail if a newer template-core version exists (`make update` takes it)
	@copier check-update --quiet || { status=$$?; copier check-update; \
		echo "take it with \`make update\` (Renovate also opens it as a PR)"; exit $$status; }

update: ## take a template-core version, refresh REPO.md's index, then the gate: [VERSION=v2.0.0] [ARGS="-d reseed=[python]"]
	copier update --defaults $(if $(VERSION),--vcs-ref $(VERSION)) $(ARGS)
	$(MAKE) setup ARGS=
	dk docs index
	$(MAKE) check ARGS=

regenerate: ## re-apply the template with the stored answers: owned files are the template's again, seeds and your code stay (clean tree only): [VERSION=v2.0.0]
	@git diff --quiet HEAD || { echo "regenerate: commit or stash your changes first" >&2; exit 1; }
	copier recopy --defaults --overwrite $(if $(VERSION),--vcs-ref $(VERSION))
	$(MAKE) setup ARGS=
	dk docs index
	$(MAKE) check ARGS=

template-why: ## is this path the template's? its owner (owned, seeded, example, project), layer, template version, local edits: FILE=Makefile
	$(if $(FILE),,$(error FILE is required, e.g. make template-why FILE=Makefile))
	dk template-why $(FILE)

add-stack: ## add a stack and its seeds (clean tree only); the next host `make` rebuilds: STACK=python
	dk stack add $(STACK)

remove-stack: ## remove a stack's directory and wiring (clean tree only): STACK=python
	dk stack remove $(STACK)

endif
