"""Webhooks: `ccs supervise` posts the session listing to every `[[webhook]]` target (https://github.com/Richard-Lynch/agent-sessions/issues/278).

Off unless the config has a `[[webhook]]` entry: with none, no `Hub` exists, nothing is collected
and no socket is opened. A target is only ever one the config names; a redirect is never followed
and no proxy from the environment is used, so a document goes to that URL or nowhere.

**The document** is this tool's own, versioned (`SCHEMA`, `VERSION`; `PAYLOAD_SCHEMA` is its JSON
Schema): the rows of `ccs list --json`, cut down to a fixed list of fields (`session_view`). What a
session said or was asked never leaves: the row's `last` (a transcript's first message) and
`escalation` (a prompt's text) are not in the list, and neither is anything of the environment.
A field added to the listing later is not sent until it is added to the list here.

**Delivery** never runs on the supervisor's thread. Each target has one worker thread and one
slot: a newer document replaces an undelivered older one (their `changes` are folded together), so
a slow or dead target holds one document, not a queue. An attempt is bounded by the target's
`timeout`, and a document by `BACKOFF`'s retries; then it is dropped and the next one is tried
afresh. A receiver may rely on: the newest state arrives at least once while the target answers,
documents arrive in the order they were made, a retry repeats its `delivery` id, and intermediate
states may be skipped. A response is read only as far as its status.

**Secrets**: the bearer token comes from an environment variable or a command at delivery time
(`read_secret`). It is never logged; a failure's reason is built here from a status or an error's
kind, never from a response, the document or a command's output.
"""

import contextlib
import http.client
import json
import socket
import ssl
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from agent_sessions import __version__, core
from agent_sessions.claude.process import ambient_env, clean_env
from agent_sessions.claude.state import Session, State
from agent_sessions.config import Webhook, default_port, is_loopback
from agent_sessions.errors import CcError

SCHEMA = "agent-sessions.webhook"
VERSION = 1
LISTING = "listing"  # the listing, on the target's interval
CHANGE = "change"  # the listing, sent early because a session's state changed
TEST = "test"  # the listing, sent by `ccs webhook test`
EVENT_OF = {"listing": LISTING, "changes": CHANGE}  # a `[[webhook]] events` word -> its event

# The fields of a `ccs list --json` row a document carries. Nothing else of a row is ever sent.
PLAIN_FIELDS = (
    "kind",
    "id",
    "session_id",
    "ref",
    "pid",
    "state",
    "agents",
    "rc",
    "backend",
    "managed",
    "bg_id",
    "worktree",
    "started_at_ms",
    "started_at",
    "age_s",
    "last_agent_at",
    "last_agent_s",
    "last_user_at",
    "last_user_s",
    "updated_at",
    "updated_s",
)
# The ones that name something of the owner's: left out when the target has `include_names = false`.
NAME_FIELDS = ("name", "cwd", "repo", "account", "chosen_by", "where")
CREW_FIELDS = ("parent", "depth", "independent", "children")
CREW_NAME_FIELDS = ("parent_name",)
SOURCES_FINE = frozenset({"ok", "not present"})

BACKOFF = (1.0, 4.0, 15.0)  # seconds before each retry of one document; then it is dropped
AUTH_TIMEOUT = 10.0  # seconds an `auth_command` may take
ONCE_GRACE = 15.0  # seconds `ccs supervise --once` waits for its deliveries before it exits
RETRY_STATUSES = frozenset({408, 425, 429})
SERVER_ERROR = 500
OK_STATUSES = range(200, 300)
REDIRECT_STATUSES = range(300, 400)
AUTH_STATUSES = frozenset({401, 403})
TOKEN_MAX = 4096
# What one bad delivery may raise that is not its own failure: the worker and the tick survive it.
SURVIVED = (CcError, OSError, ValueError, TypeError, LookupError, ArithmeticError, RuntimeError)

_STATES = [state.value for state in State]
_NULLABLE_TEXT = {"type": ["string", "null"]}
_NULLABLE_COUNT = {"type": ["integer", "null"], "minimum": 0}
_SESSION_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": list(PLAIN_FIELDS),
    "properties": {
        "kind": {"type": "string"},
        "id": {"type": "string"},
        "session_id": {"type": "string"},
        "ref": {"type": "string"},
        "pid": {"type": ["integer", "null"]},
        "state": {"type": "string"},
        "agents": {"type": "integer", "minimum": 0},
        "rc": {"type": "string"},
        "backend": _NULLABLE_TEXT,
        "managed": {"type": "boolean"},
        "bg_id": _NULLABLE_TEXT,
        "worktree": {"type": "boolean"},
        "started_at_ms": {"type": ["integer", "null"]},
        "started_at": _NULLABLE_TEXT,
        "age_s": _NULLABLE_COUNT,
        "last_agent_at": _NULLABLE_TEXT,
        "last_agent_s": _NULLABLE_COUNT,
        "last_user_at": _NULLABLE_TEXT,
        "last_user_s": _NULLABLE_COUNT,
        "updated_at": _NULLABLE_TEXT,
        "updated_s": _NULLABLE_COUNT,
        "name": {"type": "string"},
        "cwd": {"type": "string"},
        "repo": {"type": "string"},
        "account": {"type": "string"},
        "chosen_by": _NULLABLE_TEXT,
        "where": {"type": "string"},
        "crew": {
            "type": "object",
            "required": list(CREW_FIELDS),
            "properties": {
                "parent": {"type": "string"},
                "parent_name": _NULLABLE_TEXT,
                "depth": {"type": "integer"},
                "independent": {"type": "boolean"},
                "children": {"type": "integer", "minimum": 0},
            },
        },
        "attached": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "required": ["pid"],
                "properties": {"pid": {"type": "integer"}, "where": {"type": "string"}},
            },
        },
    },
}
# The document's JSON Schema (`ccs webhook schema` prints it; the docs carry the same text).
# Within one `version` fields are only ever added: a receiver ignores what it does not know.
PAYLOAD_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "agent-sessions webhook document",
    "type": "object",
    "required": [
        "schema",
        "version",
        "event",
        "delivery",
        "target",
        "generated_at",
        "tool_version",
        "complete",
        "names",
        "changes",
        "sessions",
    ],
    "properties": {
        "schema": {"const": SCHEMA},
        "version": {"const": VERSION},
        "event": {"enum": [LISTING, CHANGE, TEST]},
        "delivery": {"type": "string", "minLength": 1},
        "target": {"type": "string"},
        "generated_at": {"type": "string", "format": "date-time"},
        "tool_version": {"type": "string"},
        "complete": {"type": "boolean"},
        "names": {"type": "boolean"},
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["session_id", "ref", "from", "to"],
                "properties": {
                    "session_id": {"type": "string"},
                    "ref": {"type": "string"},
                    "from": {"enum": [*_STATES, None]},
                    "to": {"enum": [*_STATES, None]},
                },
            },
        },
        "sessions": {"type": "array", "items": _SESSION_SCHEMA},
        "sources": {"type": "object", "additionalProperties": {"type": "string"}},
    },
}


# --- the document ---------------------------------------------------------------------------------


def _iso(seconds: float) -> str:
    return f"{datetime.fromtimestamp(seconds, tz=UTC):%Y-%m-%dT%H:%M:%SZ}"


def _picked(source: Mapping[str, object], keys: tuple[str, ...]) -> dict[str, object]:
    return {key: source[key] for key in keys if key in source}


def session_view(row: Mapping[str, object], *, names: bool) -> dict[str, object]:
    """One `ccs list --json` row as a document carries it: only the listed fields.

    Without `names`: no name, folder, repo, account or place, of the session or of its crew parent
    or attached terminals. The ids stay, so a receiver can still tell sessions apart.
    """
    view = _picked(row, PLAIN_FIELDS + (NAME_FIELDS if names else ()))
    crew = row.get("crew")
    if isinstance(crew, dict):
        view["crew"] = _picked(crew, CREW_FIELDS + (CREW_NAME_FIELDS if names else ()))
    attached = row.get("attached")
    if isinstance(attached, list):
        keys = ("pid", "where") if names else ("pid",)
        view["attached"] = [_picked(c, keys) for c in attached if isinstance(c, dict)]
    elif "attached" in row:
        view["attached"] = None
    return view


@dataclass(frozen=True)
class Change:
    """A session's STATE in the last document and in this one (None: not listed)."""

    session_id: str
    ref: str
    before: str | None
    after: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "ref": self.ref,
            "from": self.before,
            "to": self.after,
        }


@dataclass(frozen=True)
class Snapshot:
    """One reading of the listing, the same for every target; `render` cuts it to a target."""

    at: float
    rows: tuple[dict[str, object], ...]
    sources: dict[str, str]

    @classmethod
    def of(cls, listing: core.Listing, at: float) -> "Snapshot":
        data = listing.as_dict(raw=False)
        rows = data["sessions"]
        return cls(
            at=at,
            rows=tuple(rows) if isinstance(rows, list) else (),
            sources=dict(listing.sources),
        )

    @property
    def complete(self) -> bool:
        """Every source answered: `sessions` is the whole listing, not what could be read."""
        return all(status in SOURCES_FINE for status in self.sources.values())

    def states(self) -> dict[str, tuple[str, str]]:
        """Each listed session's (ref, STATE), by conversation id (else its short id)."""
        found: dict[str, tuple[str, str]] = {}
        for row in self.rows:
            ref, state = str(row.get("ref") or ""), str(row.get("state") or "")
            found[str(row.get("session_id") or ref)] = (ref, state)
        return found


def diff(before: dict[str, tuple[str, str]], after: dict[str, tuple[str, str]]) -> list[Change]:
    """What changed between two readings: a new STATE, a session newly listed, one gone."""
    changes: list[Change] = []
    for key, (ref, state) in after.items():
        old = before.get(key)
        if old is None or old[1] != state:
            changes.append(Change(key, ref, old[1] if old else None, state))
    changes.extend(
        Change(key, ref, state, None) for key, (ref, state) in before.items() if key not in after
    )
    return changes


def fold(older: tuple[Change, ...], newer: tuple[Change, ...]) -> tuple[Change, ...]:
    """Two documents' changes as one: each session from its first state to its last.

    A session back where it started is left out: the receiver never saw it move.
    """
    folded: dict[str, Change] = {}
    for change in (*older, *newer):
        first = folded.get(change.session_id)
        before = first.before if first else change.before
        folded[change.session_id] = Change(change.session_id, change.ref, before, change.after)
    return tuple(c for c in folded.values() if c.before != c.after)


@dataclass(frozen=True)
class Item:
    """One document for one target, not yet cut to it. A retry sends the same `delivery`."""

    event: str
    snapshot: Snapshot
    changes: tuple[Change, ...] = ()
    delivery: str = field(default_factory=lambda: uuid.uuid4().hex)

    def over(self, older: "Item") -> "Item":
        """This document in place of an undelivered `older` one: the newest listing wins."""
        event = LISTING if LISTING in {self.event, older.event} else self.event
        return Item(event, self.snapshot, fold(older.changes, self.changes), self.delivery)


def render(target: Webhook, item: Item) -> dict[str, object]:
    """The document `target` is sent: the whole of what leaves the machine for it."""
    names = target.include_names
    document: dict[str, object] = {
        "schema": SCHEMA,
        "version": VERSION,
        "event": item.event,
        "delivery": item.delivery,
        "target": target.name,
        "generated_at": _iso(item.snapshot.at),
        "tool_version": __version__,
        "complete": item.snapshot.complete,
        "names": names,
        "changes": [change.as_dict() for change in item.changes],
        "sessions": [session_view(row, names=names) for row in item.snapshot.rows],
    }
    if names:  # a source's name carries its account, and its status may carry a path
        document["sources"] = dict(item.snapshot.sources)
    return document


# --- one HTTP request -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """How one attempt went. `reason` is written here, never copied from the other side."""

    ok: bool
    status: int | None = None
    reason: str = ""
    retry: bool = False


class AuthError(CcError):
    """The target's secret could not be read; the message never holds it."""


def read_secret(target: Webhook, env: Mapping[str, str]) -> str:
    """The bearer token for `target` ("" when it has none), read now and kept nowhere on disk.

    Raises:
        AuthError: the variable is unset, the command failed, or the value cannot be a header.
    """
    if target.auth_env:
        value = env.get(target.auth_env, "").strip()
        if not value:
            msg = f"environment variable {target.auth_env} is not set"
            raise AuthError(msg)
    elif target.auth_command:
        value = _command_secret(target.auth_command)
    else:
        return ""
    if len(value) > TOKEN_MAX or not value.isascii() or not value.isprintable() or " " in value:
        msg = "the secret is not one word of printable ASCII"
        raise AuthError(msg)
    return value


def _command_secret(argv: tuple[str, ...]) -> str:
    """What `auth_command` prints. Its output and its error text are never repeated."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=AUTH_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
            env=clean_env(),
        )
    except subprocess.TimeoutExpired as error:
        msg = f"auth_command did not answer within {AUTH_TIMEOUT:g}s"
        raise AuthError(msg) from error
    except (OSError, ValueError) as error:
        msg = f"auth_command could not run ({type(error).__name__})"
        raise AuthError(msg) from error
    if done.returncode != 0:
        msg = f"auth_command exited {done.returncode}"
        raise AuthError(msg)
    value = done.stdout.strip()
    if not value:
        msg = "auth_command printed nothing"
        raise AuthError(msg)
    return value


def headers_for(item: Item, token: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"agent-sessions-webhook/{__version__}",
        "X-Agent-Sessions-Event": item.event,
        "X-Agent-Sessions-Delivery": item.delivery,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def judge(status: int) -> Outcome:
    """A response's status as an outcome; nothing else of the response is ever read."""
    if status in OK_STATUSES:
        return Outcome(ok=True, status=status)
    reason = f"HTTP {status}"
    if status in REDIRECT_STATUSES:
        reason += " (a redirect is never followed)"
    return Outcome(
        ok=False,
        status=status,
        reason=reason,
        retry=status in RETRY_STATUSES or status >= SERVER_ERROR,
    )


def _addresses(target: Webhook, host: str, port: int) -> list[str]:
    """Where to connect, in order; none when `localhost` is not this machine after all."""
    if host.lower() != "localhost" and is_loopback(host):
        return [host]
    found = [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if target.loopback and not all(is_loopback(address) for address in found):
        return []
    return list(dict.fromkeys(found))


def _connect(addresses: list[str], port: int, timeout: float) -> socket.socket:
    """A connection to the first address that takes one, all within `timeout`.

    Raises:
        OSError: none did; the last address's error (a `TimeoutError` when the time ran out).
    """
    deadline = time.monotonic() + timeout
    failure: OSError = TimeoutError()
    for address in addresses:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            return socket.create_connection((address, port), timeout=left)
        except OSError as error:
            failure = error
    raise failure


def _cut(live: list[socket.socket], fired: threading.Event) -> None:
    """The attempt's deadline: end the connection under whatever is waiting on it."""
    fired.set()
    with contextlib.suppress(OSError):  # already closed: the attempt ended by itself
        live[0].shutdown(socket.SHUT_RDWR)


def post(target: Webhook, body: bytes, headers: Mapping[str, str]) -> Outcome:
    """POST `body` to `target` once: no redirect, no proxy, no retry, the response's status only.

    Bounded: `timeout` to connect, then `timeout` again for everything up to the status line.
    """
    parts = urlsplit(target.url)
    host, port = parts.hostname or "", parts.port or default_port(parts.scheme)
    timeout = float(target.timeout)
    try:
        addresses = _addresses(target, host, port)
    except OSError:
        return Outcome(ok=False, reason="the host name does not resolve", retry=True)
    if not addresses:
        why = "localhost does not resolve to a loopback address" if target.loopback else ""
        return Outcome(ok=False, reason=why or "the host name has no address", retry=not why)
    try:
        sock = _connect(addresses, port, timeout)
    except TimeoutError:
        return Outcome(ok=False, reason=f"no connection within {timeout:g}s", retry=True)
    except ConnectionRefusedError:
        return Outcome(ok=False, reason="connection refused", retry=True)
    except OSError as error:
        return Outcome(ok=False, reason=f"cannot connect ({type(error).__name__})", retry=True)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return _exchange(sock, (parts.scheme, host, port, path), body, headers, timeout)


def _exchange(
    sock: socket.socket,
    where: tuple[str, str, int, str],
    body: bytes,
    headers: Mapping[str, str],
    timeout: float,
) -> Outcome:
    scheme, host, port, path = where
    live, fired = [sock], threading.Event()
    deadline = threading.Timer(timeout, _cut, [live, fired])
    deadline.daemon = True
    deadline.start()
    try:
        if scheme == "https":
            live[0] = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        connection = http.client.HTTPConnection(host, port, timeout=timeout)
        connection.sock = live[0]
        connection.request("POST", path, body=body, headers=dict(headers))
        return judge(connection.getresponse().status)
    except ssl.SSLError as error:
        reason = "no answer" if fired.is_set() else f"TLS failed ({error.reason or 'error'})"
        return Outcome(ok=False, reason=reason, retry=True)
    except (OSError, http.client.HTTPException) as error:
        slow = fired.is_set() or isinstance(error, TimeoutError)
        reason = f"no answer within {timeout:g}s" if slow else "the connection broke"
        return Outcome(ok=False, reason=reason, retry=True)
    finally:
        deadline.cancel()
        live[0].close()


# --- each target's record -------------------------------------------------------------------------


def state_file(state_dir: Path) -> Path:
    """Where the supervisor keeps each target's last success and failure."""
    return state_dir / "webhooks.json"


@dataclass
class Health:
    """One target's deliveries as the supervisor saw them. Times are ISO 8601, "" for never."""

    last_success: str = ""
    last_failure: str = ""
    last_error: str = ""
    failures: int = 0  # failed attempts since the last success
    delivered: int = 0  # documents delivered since the record began

    def as_dict(self) -> dict[str, object]:
        return {
            "last_success": self.last_success or None,
            "last_failure": self.last_failure or None,
            "last_error": self.last_error or None,
            "failures": self.failures,
            "delivered": self.delivered,
        }


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def read_health(path: Path) -> dict[str, Health]:
    """The record a supervisor wrote; anything unreadable or misshapen in it counts as no record."""
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        name: Health(
            last_success=_text(item.get("last_success")),
            last_failure=_text(item.get("last_failure")),
            last_error=_text(item.get("last_error")),
            failures=_count(item.get("failures")),
            delivered=_count(item.get("delivered")),
        )
        for name, item in data.items()
        if isinstance(name, str) and isinstance(item, dict)
    }


def write_health(path: Path, health: Mapping[str, Health]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    text = json.dumps({name: item.as_dict() for name, item in health.items()}, indent=1)
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(path)


# --- delivery -------------------------------------------------------------------------------------

type Sender = Callable[[Webhook, bytes, Mapping[str, str]], Outcome]
type Collector = Callable[[core.Context, float], core.Listing]


def collect(ctx: core.Context, now: float) -> core.Listing:
    """The listing a document is made from: what `ccs list --json` shows."""
    return core.list_sessions(ctx, now=now)


def attempt(
    target: Webhook, item: Item, send: Sender, token: Callable[[], str]
) -> tuple[Outcome, bool]:
    """One attempt at one document; never raises. The bool: the secret was refused (401, 403)."""
    try:
        body = json.dumps(render(target, item)).encode("utf-8")
        outcome = send(target, body, headers_for(item, token()))
    except AuthError as error:
        return Outcome(ok=False, reason=f"authentication: {error}"), False
    except SURVIVED as error:  # a bug here must cost one document, never the supervisor
        return Outcome(ok=False, reason=f"internal error ({type(error).__name__})"), False
    return outcome, outcome.status in AUTH_STATUSES


@dataclass
class Worker:
    """One target's thread and its one slot: the newest undelivered document."""

    target: Webhook
    hub: "Hub"
    pending: Item | None = None
    busy: bool = False
    closed: bool = False
    failing: str = ""  # the reason last logged, while the target keeps failing
    _token: str | None = None  # the secret, kept in memory until the target refuses it
    _cond: threading.Condition = field(default_factory=threading.Condition)
    _thread: threading.Thread | None = None

    def offer(self, item: Item) -> None:
        """Put `item` in the slot, over whatever was waiting there; never blocks on the network."""
        with self._cond:
            self.pending = item if self.pending is None else item.over(self.pending)
            if self._thread is None:
                name = f"webhook-{self.target.name}"
                self._thread = threading.Thread(target=self._run, name=name, daemon=True)
                self._thread.start()
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def wait_idle(self, deadline: float) -> bool:
        """Wait until the slot is empty and nothing is being sent; False at `deadline`."""
        with self._cond:
            while self.pending is not None or self.busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def _take(self) -> Item | None:
        with self._cond:
            while self.pending is None and not self.closed:
                self._cond.wait()
            if self.closed:
                return None
            item, self.pending = self.pending, None
            self.busy = True
            return item

    def _run(self) -> None:
        while True:
            item = self._take()
            if item is None:
                return
            try:
                self._deliver(item)
            except SURVIVED as error:  # the thread outlives anything one document does
                self.hub.say(f"webhook {self.target.name}: internal error ({type(error).__name__})")
            with self._cond:
                self.busy = False
                self._cond.notify_all()

    def _deliver(self, item: Item) -> None:
        """Send `item`, retrying on the hub's backoff; a newer document takes over a retry."""
        waits = self.hub.backoff
        for tries in range(len(waits) + 1):
            outcome, refused = attempt(self.target, item, self.hub.send, self._secret)
            if refused:
                self._token = None  # read it again next time: it may have been rotated
            self._note(outcome)
            if outcome.ok or not outcome.retry or tries == len(waits):
                return
            with self._cond:
                self._cond.wait_for(lambda: self.closed, timeout=waits[tries])
                if self.closed:
                    return
                if self.pending is not None:
                    item, self.pending = self.pending.over(item), None

    def _secret(self) -> str:
        if self._token is None:
            self._token = read_secret(self.target, self.hub.env())
        return self._token

    def _note(self, outcome: Outcome) -> None:
        """Record the attempt; log it when the target starts failing, changes why, or recovers."""
        failures = self.hub.record(self.target.name, outcome)
        head = f"webhook {self.target.name} ({self.target.origin})"
        if outcome.ok:
            if self.failing:
                self.hub.say(f"{head}: delivering again")
            self.failing = ""
        elif outcome.reason != self.failing:
            self.failing = outcome.reason
            self.hub.say(f"{head}: not delivered: {outcome.reason} ({failures} in a row)")


@dataclass
class Hub:
    """Every target's worker, and the supervisor's side of them: what to send and when."""

    ctx: core.Context
    log: Callable[[str], None]
    send: Sender = post
    backoff: tuple[float, ...] = BACKOFF
    env: Callable[[], Mapping[str, str]] = ambient_env
    collect: Collector = collect
    clock: Callable[[], float] = time.time
    _workers: dict[str, Worker] = field(default_factory=dict)
    _due: dict[str, float] = field(default_factory=dict)  # when each target's next listing is
    _seen: dict[str, str] | None = None  # the last tick's states: the cheap sign of a change
    _states: dict[str, tuple[str, str]] | None = None  # the last complete listing's
    _health: dict[str, Health] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        targets = self.ctx.config.webhooks
        self._workers = {target.name: Worker(target, self) for target in targets}
        known = read_health(state_file(self.ctx.paths.state_dir))
        self._health = {target.name: known.get(target.name, Health()) for target in targets}

    @property
    def targets(self) -> tuple[Webhook, ...]:
        return self.ctx.config.webhooks

    def tick(self, sessions: list[Session], now: float) -> None:
        """The supervisor's pass: read the listing when a target is due one, and hand it over.

        Returns as soon as the documents are in their slots; no delivery happens here. The listing
        is only read when a listing is due or `sessions` (which the tick already had) changed.

        Raises:
            CcError: the listing could not be read; nothing was sent and the next pass tries again.
        """
        seen = {s.session_id or s.id: s.state.value for s in sessions}
        moved = self._seen is not None and seen != self._seen
        self._seen = seen
        for target in self.targets:  # a clock set back must not postpone a listing for ever
            self._due[target.name] = min(self._due.get(target.name, now), now + target.interval)
        due = {t.name for t in self.targets if "listing" in t.events and now >= self._due[t.name]}
        wants_changes = any("changes" in t.events for t in self.targets)
        # A change is told against the last listing: with none yet, read one to compare with.
        if not due and not (wants_changes and (moved or self._states is None)):
            return
        snapshot = Snapshot.of(self.collect(self.ctx, now), now)
        changes = self._changes(snapshot) if wants_changes else ()
        for target in self.targets:
            mine = changes if "changes" in target.events else ()
            if target.name in due:
                self._due[target.name] = now + target.interval
                self._workers[target.name].offer(Item(LISTING, snapshot, mine))
            elif mine:
                self._workers[target.name].offer(Item(CHANGE, snapshot, mine))

    def _changes(self, snapshot: Snapshot) -> tuple[Change, ...]:
        """What changed since the last complete listing; none while a source cannot be read.

        An unreadable source lists no sessions, which is not every session stopping.
        """
        if not snapshot.complete:
            return ()
        states = snapshot.states()
        before, self._states = self._states, states
        return () if before is None else tuple(diff(before, states))

    def record(self, name: str, outcome: Outcome) -> int:
        """Note one attempt in the target's record (and on disk); returns its failures in a row."""
        stamp = _iso(self.clock())
        with self._lock:
            health = self._health.setdefault(name, Health())
            if outcome.ok:
                health.last_success, health.failures = stamp, 0
                health.delivered += 1
            else:
                health.last_failure, health.last_error = stamp, outcome.reason
                health.failures += 1
            # The record is a convenience: a full disk must not stop a delivery.
            with contextlib.suppress(OSError):
                write_health(state_file(self.ctx.paths.state_dir), self._health)
            return health.failures

    def say(self, line: str) -> None:
        """One line in the supervisor's log, from any worker."""
        with self._lock:
            self.log(line)

    def wait_idle(self, timeout: float) -> bool:
        """Wait for every slot to empty: how a test, and `--once`, see the deliveries."""
        deadline = time.monotonic() + timeout
        return all(worker.wait_idle(deadline) for worker in self._workers.values())

    def close(self) -> None:
        for worker in self._workers.values():
            worker.close()


# --- the commands ---------------------------------------------------------------------------------


def find(ctx: core.Context, name: str) -> Webhook:
    """The `[[webhook]]` entry called `name`.

    Raises:
        CcError: no entry has that name.
    """
    for target in ctx.config.webhooks:
        if target.name == name:
            return target
    known = ", ".join(t.name for t in ctx.config.webhooks) or "none configured"
    msg = f"no webhook named {name!r} (known: {known})"
    raise CcError(msg)


def listing_item(ctx: core.Context) -> Item:
    """A `test` document of the listing as it is now."""
    now = time.time()
    return Item(TEST, Snapshot.of(collect(ctx, now), now))


def deliver_test(
    ctx: core.Context,
    name: str,
    *,
    send: Sender = post,
    env: Callable[[], Mapping[str, str]] = ambient_env,
) -> Outcome:
    """Send one `test` document to the target called `name`, once, and say how it went."""
    target = find(ctx, name)
    outcome, _ = attempt(target, listing_item(ctx), send, lambda: read_secret(target, env()))
    return outcome


def status(ctx: core.Context) -> list[dict[str, object]]:
    """Each configured target with the supervisor's record of it."""
    known = read_health(state_file(ctx.paths.state_dir))
    return [
        {
            "name": target.name,
            "target": target.origin,
            "events": list(target.events),
            "interval": target.interval,
            "include_names": target.include_names,
            **known.get(target.name, Health()).as_dict(),
        }
        for target in ctx.config.webhooks
    ]


def format_status(rows: list[dict[str, object]]) -> str:
    """`status` as lines: one per target, then why it last failed."""
    if not rows:
        return "no webhooks configured ([[webhook]] in the config file)"
    lines: list[str] = []
    for row in rows:
        lines.append(
            f"{row['name']}  {row['target']}  last success: {row['last_success'] or 'never'}  "
            f"last failure: {row['last_failure'] or 'never'}  "
            f"delivered: {row['delivered']}  failing: {row['failures']}"
        )
        if row["last_error"]:
            lines.append(f"  last error: {row['last_error']}")
    return "\n".join(lines)
