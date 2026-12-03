# Python patterns (template-core)

<!-- managed by template-core: updated with the template; put your own notes elsewhere in docs/. -->

Patterns the python stack's strict config (Ruff `ALL`, Pyrefly, pytest `filterwarnings = error`)
leads to, with the fix that passes the gate. Each comes from a real project's friction log.

## Tuning the tool config

Every tool has a template-owned base and a project-owned overlay in `python/`:

| Tool          | Base (template)          | Yours                                                                                      |
| ------------- | ------------------------ | ------------------------------------------------------------------------------------------ |
| Ruff          | `ruff.base.toml`         | `ruff.toml` (`extend`): `[lint] extend-select`, `ignore`, `[lint.extend-per-file-ignores]` |
| Pyrefly       | `pyrefly.base.toml`      | `pyrefly.toml` (`extends`): `[errors]` merges key by key, `[[sub-config]]` per path        |
| pytest        | `pytest.toml`            | `tests/conftest.py` `pytest_configure`: markers and warning filters                        |
| coverage      | `.coveragerc.toml`       | none: the floor is the template's                                                          |
| deptry        | none                     | `[tool.deptry]` in `pyproject.toml`                                                        |
| typos         | `typos.base.toml` (root) | `_typos.toml` (root)                                                                       |
| import-linter | `importlinter.base.ini`  | `.importlinter`                                                                            |

Never put `select`, `per-file-ignores` or `banned-api` in `ruff.toml`: they replace the base's lists
instead of adding to them (template-core's tests keep the seeded file free of them).

## Runtime imports and `TYPE_CHECKING` (D25)

Ruff's `TC` rules are off. FastAPI, FastMCP and pydantic read annotations at runtime, and on Python
3.14 (lazy annotations) `TC` would move their imports under `if TYPE_CHECKING:` and break them. Use
`TYPE_CHECKING` only for an import that is truly annotation-only _and_ never read at runtime (a
type used only in a plain function's signature), and only to break an import cycle:

```python
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mypackage.modules.notes.domain.models import Note  # cycle: models imports this module


def title(note: "Note") -> str:
    return note.title
```

Never for a pydantic field type, a FastAPI parameter or a FastMCP tool argument.

## Mutable defaults on pydantic models (RUF012)

RUF012 flags a mutable class attribute without `ClassVar`. A _direct_ `BaseModel` subclass is exempt,
but a model that inherits through your own base class is not, and the rule fires on its list or
dict defaults. Use `Field(default_factory=...)` (or `Field(default=...)` for an immutable tuple):

```python
class Tagged(MyBase):
    tags: list[str] = Field(default_factory=list)
    roles: tuple[str, ...] = Field(default=())
```

`ClassVar` would be wrong here: it removes the field from the model.

## Generic pydantic models: keep them static

Parametrize generic models with concrete types at module level (`Page[Note]`), not inside
functions or from runtime values. Pyrefly checks the static form, pydantic caches one class per
parametrization, and the OpenAPI schema names stay stable. A dynamic `Page[type(x)]` defeats all
three.

## Pyrefly and pydantic: the known limits

- Pyrefly understands `BaseModel` fields, `Field(...)`, validators and `model_validate`.
- It cannot see fields a `model_validator(mode="before")` invents: validate the input type instead.
- `Annotated` constraints (`Field(min_length=1)`) are runtime-only: tests prove them (hypothesis).
- A false positive is suppressed with the rule name and a reason, never blanket:
  `# pyrefly: ignore[bad-argument-type] pydantic coerces str to datetime here`.

Track upstream before suppressing: `make upgrade` often fixes it. ty replaces Pyrefly when it is
stable (D8).

## Validators: `field_validator` is a classmethod, `model_validator` may not be

Ruff's `classmethod-decorators` lists only `pydantic.field_validator` (#7): a
`model_validator(mode="after")` takes `self`, so naming its first argument `cls` would be wrong.

## Hypothesis profiles

`tests/conftest.py` registers three: `standard` (the default, 100 examples), `quick` (10) and
`thorough` (1000), all without a deadline. Choose one on the command line, never from the
environment (tests can't read `os.environ`):

```bash
make test ARGS="--hypothesis-profile=thorough"
```

## When `make test` fails

pytest prints its short summary (`-ra`, short tracebacks) last, after a coverage table that lists
only the files missing lines. Under xdist with pytest-randomly, a test that depends on another's
side effect (a registry filled at import, structlog configured by an earlier test) fails only in
some orders: rerun serially with the seed it printed (`ARGS="-n0 --randomly-seed=<n>"`) and
reset the shared state in a fixture, as `fresh_structlog` does.

## Module boundaries

Each module is `domain/` (the models), `ports/` (`inbound.py`, the async use cases;
`outbound.py`, the driven ports), `application/` (the service: it implements `inbound.py` over
`outbound.py`) and `adapters/` (the interfaces over the inbound port, and the real driven ports).
import-linter enforces domain < ports < application < adapters and a framework-free domain and
application; `make deps` enforces `depends_on` and "through ports". Adapters take the inbound
port, never the service: `module.py` wires the service to them.

A feature module has an adapter per interface the app serves: `rest.py` (routes under
`/api/<module>`), `mcp.py` (tools `<module>_<tool>`) and, with `cli`, `cli.py`: a Typer sub-app
(D18 style: `Annotated` options, keyword-only flags) whose commands the app's command line mounts
as `<app> <module> <command>`, found by `cli.py` through `registry.build_modules()` (no markers).
A command runs the async use case with `run_command` (the owned `module.py`: a new event loop,
with the job queue open in a worker app) and prints its result as JSON, alone on
stdout (module commands log to stderr, so `<app> <module> <command> | jq` works); its tests use
Typer's `CliRunner` against the module's fakes (`tests/modules/<module>/test_cli.py`).

A command-only module (admin, ops, a backfill) is its own kind, `python/scaffold/cli/` (`make
module KIND=cli NAME=ops`, apps with `cli` only): `domain/`, `ports/inbound.py`, `application/` and
`adapters/cli.py`, and no REST or MCP adapter. Its `module.py` builds a `Module` with `cli` alone
(`router` and `mcp` stay `None`, and `main.py` skips them), so `registry.py` lists it and `cli.py`
mounts it like any other: `<app> ops <command>`. A command that drives another module takes that
module's ports; `make deps-sync` then records it in `depends_on`.

## Integrations (talking to another system)

An integration is a module of its own kind, `python/scaffold/integration/` (`make module
KIND=integration NAME=weather`): the port to one other system, and no interface (no `module.py`).

- `ports/outbound.py`: the async port, its types (from `domain/models.py`) and its errors, one per
  kind of failure (not found, unavailable, rejected) over the template's taxonomy in
  `src/<package>/outbound/errors.py`. Features import only this, so `depends_on` lists it.
- `adapters/http.py`: the port over httpx2, through the template's `outbound/http.py`
  (`make_client`: a timeout on every client; `translate`: httpx2's failures and unreadable
  answers as the port's errors). `settings.py` reads its base URL and credential from
  `<PACKAGE>_<NAME>_*`.
- `registry.py` builds the adapter at startup and passes it to the features that use it: a missing
  credential fails startup. There is no fallback to a fake, in any environment.
- Tests: `fakes.py` (tests only), `contract.py` (what every implementation must do, a subclass of
  the template's `tests/outbound.py` `ContractSuite`), `test_contract.py` (runs it against the fake
  and each adapter, each class naming its `implementation`), `test_http.py` (httpx2's
  MockTransport: requests, error statuses, timeouts) and `test_live.py`.
- `test_live.py` is marked `live` (below) and starts with `require_env` on its credential.

`src/<package>/outbound/` and `tests/outbound.py` are the template's (owned): `make update` improves
every integration through them. An integration's own files are yours once rendered.

## Test markers: `slow`, `integration`, `live`

`pytest.toml` registers three markers. `slow` marks a test that takes seconds; `integration` one
that needs this checkout's services (the db stack's Postgres). Both run in `make check`. `live`
marks a test of a real external service with real credentials: the gate never runs it (pytest.toml
deselects it), `make test-live` runs only those. Start each with `require_env("SERVICE_TOKEN")`
from `tests/live.py`: without the variable the test is skipped, and the summary names what to set.
Fakes are for tests only. In the app a credential is a `Settings` field with no default, so a
missing one fails at startup, never by quietly using a fake.

## Background jobs (the `worker` interface)

`worker` needs the db stack: the queue is procrastinate's, in Postgres (its tables are an Alembic
branch of their own, applied by `make db-migrate`). `src/<package>/worker.py` (template-owned) is
the procrastinate app: it adds every module's `adapters/tasks.py` `blueprint`, namespaced by the
module (`hello:archive`), and a `ping` task. The compose `worker` service runs it from dev's
venv, restarting until `make setup` has installed it and reloading on every change under `src/`.

- A task is thin: it builds the real adapters and calls a plain function over ports, which the
  tests run with fakes. Its arguments are JSON (pass ids and ISO strings, not models).
- The service never sees procrastinate: it hands work to a queue port (`ports/outbound.py`),
  implemented by deferring the task (`adapters/tasks.py`).
- The app opens the procrastinate app in its lifespan, so routes can defer jobs.
- Tests never reach the real queue: `python/conftest.py` puts the worker on an in-memory
  connector for every test; the `jobs` fixture is it (what was deferred, and a worker to run it).
- `make worker-ping` defers `ping` and waits for this checkout's worker to finish it.
