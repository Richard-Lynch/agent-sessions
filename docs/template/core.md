# The core (template-core)

<!-- managed by template-core: updated with the template; put your own notes elsewhere in docs/. -->

What every repo from template-core has, whatever its stacks. [lifecycles.md](lifecycles.md) maps each
operation to its `make` target.

## Make targets Claude Code must ask about

`.claude/settings.json` lets Claude Code run every `make` target without asking. If some of yours
change things outside the repo (a deploy, an organisation's settings, secrets), name them:

```sh
make update ARGS="-d ask_targets=[deploy,org-apply]"
```

The answer is kept in `.copier-answers.yml`; to change it, give the whole list again (`[]` for none).
Each name becomes [`permissions.ask` rules](https://code.claude.com/docs/en/permissions), which win over
the `make:*` that allows the rest. They catch `make deploy`, `make deploy ARGS=...` and the name
anywhere after `make` (`make check deploy`, `make -C dir deploy`), after `&&` or an `A=b` in front too.
Claude Code then asks in every mode, auto mode included; where nobody can answer, the call is refused.

The rules read the command's text, so they are a prompt for the usual forms and no security boundary.
They don't catch:

- another target that runs the named one: name that one too;
- a name that isn't written out as it is: `make "deploy"`, `make $TARGET`;
- make started by something else: `sh -c "make deploy"`, `uv run make deploy`, `/usr/bin/make deploy`,
  a script;
- the command that the recipe runs.

They also ask when the name is only a word in an argument (`make test ARGS="-k deploy -x"`). What must
never happen by mistake needs a guard of its own: a credential that isn't there, or a CI environment.

## A second devcontainer

`make` and the git hooks use the devcontainer of `.devcontainer/devcontainer.json`, and take no other one
of the same folder for it. But don't put a second one in `.devcontainer/<name>/`: `.env` sets
`COMPOSE_PROJECT_NAME` for this checkout, and the devcontainer CLI prefers that to a compose file's own
`name:`. The second one joins this checkout's compose project, and `make down` or `make clean` removes it.

Give it a folder of its own, with a compose file there that has its own `name:`, and includes the root
one if it needs those services:

```text
<name>/.devcontainer/devcontainer.json   "dockerComposeFile": ["../compose.yaml"]
<name>/compose.yaml                      name: <repo>-<name>
                                         include: [../compose.yaml]
```

Start it with `devcontainer up --workspace-folder <name>`. Both then run side by side.

## The secret scan

gitleaks looks for secrets in what you commit (the hook) and in every commit (`make check-core`), with
its own rules. The template exempts nothing. Two files at the repo's root are yours to add, and the
template never writes them:

- **For a single finding that is no secret:** put its fingerprint in `.gitleaksignore`, one a line
  (`gitleaks git --redact --verbose` in the devcontainer prints it).
- **For a data file full of them:** exempt their shape, in that file only, in `.gitleaks.toml`. For
  example, gitleaks takes a citation id such as `author1995-some-measurement` for an API key when its
  field is called `key`:

```toml
[extend]
useDefault = true

[[allowlists]]
description = "Citation ids, such as author1995-some-measurement"
targetRules = ["generic-api-key"]
condition = "AND"
paths = ['''^path/to/citations\.json$''']
regexTarget = "secret"
regexes = ['''^[a-z]+(19|20)[0-9]{2}(-[a-z0-9]{1,12})+$''']
```

Change the path and the shape, and keep the rest. Without `useDefault` gitleaks has no rules. Without
`condition = "AND"` the path or the shape is enough by itself. Without `targetRules` it applies to every
rule. Anchor both patterns with `^` and `$`; the path is from the repo's root.

**What it misses:** a real secret in a listed file whose whole value has that shape, such as a passphrase
of a word with a year and more lowercase words. So list only files that hold no secrets, and keep the
shape narrow: the limit of 12 here is what still catches a long random token after a citation id.
