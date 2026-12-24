"""Keepalive identity, pause flags and locks (spec §5).

A `[[keepalive]]` entry is bound by its `key` to a Claude session id in
`~/.local/state/cc/keepalive.json`; every decision checks the live session's id against that
binding, never its name, so a rename cannot break supervision and MCP cannot rename a keepalive
session. Supervision of an entry is paused by a flag file (`paused/<key>`), written BEFORE a
`stop --force` so the supervisor cannot resume what is being stopped.

Locks: one supervisor (`supervise.lock`); one lifecycle lock per conversation (`locks/<uuid>.lock`,
held by every stop, start, restart, respawn, resume, heal, adopt and send, from the CLI, MCP or the
supervisor); one creation lock, held while a new session's name is picked; and `sessions.lock` for
`sessions.json`. They are taken in that order (creation, then uuid, then sessions), never another.
"""

import fcntl
import json
import os
import time
from collections.abc import Generator, Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions import tab
from agent_sessions.claude.state import Session
from agent_sessions.config import Keepalive, Paths
from agent_sessions.errors import CcError

LOCK_WAIT = 30.0  # seconds a lifecycle action waits for another holder before giving up
# A slow background start holds the creation and crew locks for half a minute: room for a few.
CREATION_WAIT = 120.0


@dataclass(frozen=True)
class Binding:
    """A keepalive key bound to a session."""

    key: str
    id: str
    session_id: str
    name: str
    bound_at: str


def bindings_file(paths: Paths) -> Path:
    return paths.state_dir / "keepalive.json"


def read_bindings(paths: Paths) -> dict[str, Binding]:
    """Every binding, by key. An unreadable file is an error, not an empty set."""
    path = bindings_file(paths)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as error:
        msg = f"cannot read: {path} ({error}); repair it and retry"
        raise CcError(msg) from error
    except ValueError as error:
        msg = f"cannot read: {path} is not JSON ({error})"
        raise CcError(msg) from error
    if not isinstance(data, dict):
        msg = f"cannot read: {path} is not an object"
        raise CcError(msg)
    out: dict[str, Binding] = {}
    for key, raw in data.items():
        # A malformed record is unreadable, never dropped: dropping it would make the guard that
        # keeps a cascade or an MCP stop off a keepalive session fail open.
        if not (
            isinstance(raw, dict) and all(isinstance(raw.get(f), str) for f in ("id", "session_id"))
        ):
            msg = f"cannot read: {path} has a malformed binding for {key!r}"
            raise CcError(msg)
        out[key] = Binding(
            key=key,
            id=str(raw["id"]),
            session_id=str(raw["session_id"]),
            name=str(raw.get("name", "")),
            bound_at=str(raw.get("bound_at", "")),
        )
    return out


def write_bindings(paths: Paths, bindings: dict[str, Binding]) -> None:
    path = bindings_file(paths)
    payload = {
        key: {k: v for k, v in asdict(b).items() if k != "key"} for key, b in bindings.items()
    }
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as error:
        msg = f"cannot write: {path} ({error}); repair it and retry"
        raise CcError(msg) from error


@contextmanager
def bindings_lock(paths: Paths) -> Generator[None]:
    """The bindings file is shared by every supervisor, restart and resume: one writer at a time."""
    with _flock(
        bindings_file(paths).with_suffix(".lock"), wait=LOCK_WAIT, what="the bindings file"
    ):
        yield


def bind(paths: Paths, key: str, session: Session) -> Binding:
    """Bind `key` to `session` (replacing any earlier binding of the key)."""
    binding = Binding(
        key=key,
        id=session.id,
        session_id=session.session_id,
        name=session.name,
        bound_at=datetime.now(tz=UTC).isoformat(timespec="seconds"),
    )
    with bindings_lock(paths):
        bindings = read_bindings(paths)
        bindings[key] = binding
        write_bindings(paths, bindings)
    return binding


def rebind(paths: Paths, old: str, new: str) -> None:
    """Every key bound to the conversation `old` is bound to `new`: the same job runs it now."""
    with bindings_lock(paths):
        bindings = read_bindings(paths)
        moved = {k: replace(b, session_id=new) for k, b in bindings.items() if b.session_id == old}
        if moved:
            write_bindings(paths, {**bindings, **moved})


def check_writable(paths: Paths) -> None:
    """Raise `CcError` unless the bindings can be read and look writable. It changes nothing.

    A write replaces the file through a temporary one beside it, so the file (when it exists) and
    the nearest existing folder above it must both accept a write.
    """
    read_bindings(paths)
    path = bindings_file(paths)
    folder = path.parent
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    if not os.access(folder, os.W_OK) or (path.exists() and not os.access(path, os.W_OK)):
        msg = f"cannot write: {path} (not writable); repair it and retry"
        raise CcError(msg)


def unbind(paths: Paths, key: str) -> bool:
    with bindings_lock(paths):
        bindings = read_bindings(paths)
        if key not in bindings:
            return False
        del bindings[key]
        write_bindings(paths, bindings)
    return True


def entry_for(
    entries: tuple[Keepalive, ...],
    bindings: dict[str, Binding],
    session: Session,
    *,
    home: str = "",
) -> Keepalive | None:
    """The keepalive entry this session is bound to, by id, never by name.

    Its short id only counts on the entry's own account (its `account`, else `home`): another
    account can have given the same one to another session.
    """
    for entry in entries:
        binding = bindings.get(entry.key)
        if binding and session.session_id and binding.session_id == session.session_id:
            return entry
        mine = session.account in {"", entry.account or home}
        if binding and mine and session.id and binding.id == session.id:
            return entry
    return None


def find_entry(entries: tuple[Keepalive, ...], ref: str) -> Keepalive | None:
    """An entry by key, else by configured name."""
    for entry in entries:
        if entry.key == ref:
            return entry
    for entry in entries:
        if entry.name and entry.name == ref:
            return entry
    return None


# --- pause flags ----------------------------------------------------------------------------------


def pause_flag(paths: Paths, key: str) -> Path:
    return paths.state_dir / "paused" / key


def is_paused(paths: Paths, key: str) -> bool:
    return pause_flag(paths, key).exists()


def set_paused(paths: Paths, key: str, *, paused: bool) -> None:
    flag = pause_flag(paths, key)
    if paused:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(datetime.now(tz=UTC).isoformat(timespec="seconds") + "\n", encoding="utf-8")
    else:
        flag.unlink(missing_ok=True)


# --- locks ----------------------------------------------------------------------------------------


@contextmanager
def _flock(path: Path, *, wait: float, what: str) -> Generator[None]:
    handle = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR, 0o600)
        handle = os.fdopen(fd, "a+")
        os.fchmod(handle.fileno(), 0o600)
    except OSError as error:
        if handle is not None:
            handle.close()
        msg = f"cannot access {what} lock {path}: {error}; repair permissions and retry"
        raise CcError(msg) from error
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    msg = f"{what} is locked by another cc process ({path}); try again shortly"
                    raise CcError(msg) from error
                time.sleep(0.05)
            except OSError as error:
                msg = f"cannot acquire {what} lock {path}: {error}; repair permissions and retry"
                raise CcError(msg) from error
        yield
    finally:
        handle.close()  # closing releases the flock


@contextmanager
def session_lock(paths: Paths, session_id: str, *, wait: float = LOCK_WAIT) -> Generator[None]:
    """The lifecycle lock of one conversation, by its uuid (issue #13 §4). Not re-entrant."""
    name = session_id or "unknown"
    try:
        with _flock(paths.state_dir / "locks" / f"{name}.lock", wait=wait, what=f"session {name}"):
            yield
    finally:
        tab.invalidate(paths.home)  # whatever it did (stop, resume, send...), the next Tab lists


@contextmanager
def crew_lifecycle_lock(paths: Paths, *, wait: float = CREATION_WAIT) -> Generator[None]:
    """Serialize crew topology changes and cascades before creation and session locks."""
    with _flock(
        paths.state_dir / "locks" / "crew-lifecycle.lock", wait=wait, what="crew lifecycle"
    ):
        yield


@contextmanager
def creation_lock(paths: Paths, *, wait: float = CREATION_WAIT) -> Generator[None]:
    """Held while a new session's name is picked and it starts, so two get different names."""
    try:
        with _flock(paths.state_dir / "locks" / "create.lock", wait=wait, what="session creation"):
            yield
    finally:
        tab.invalidate(paths.home)  # a new session: the next Tab lists


@contextmanager
def sessions_lock(paths: Paths, *, wait: float = LOCK_WAIT) -> Generator[None]:
    """`sessions.json`'s writer lock: the innermost lock, never held while waiting for another."""
    with _flock(paths.state_dir / "sessions.lock", wait=wait, what="sessions.json"):
        yield


@contextmanager
def recovery_lock(paths: Paths, *, wait: float = LOCK_WAIT) -> Generator[None]:
    """`running.json`'s writer lock (`recovery`); never held while waiting for another."""
    with _flock(paths.state_dir / "running.lock", wait=wait, what="running.json"):
        yield


def owned_ids(entries: Iterable[Keepalive], paths: Paths, found: Iterable[Session]) -> set[str]:
    """Every id (short and conversation) of a session a `[[keepalive]]` entry owns."""
    entries = tuple(entries)
    if not entries:
        return set()
    bindings = read_bindings(paths)
    ids = {i for b in bindings.values() for i in (b.id, b.session_id) if i}
    unbound = {e.name for e in entries if e.name and e.key not in bindings}
    ids.update(s.session_id or s.id for s in found if s.name and s.name in unbound)
    return ids


@contextmanager
def crew_delivery_lock(paths: Paths, session_id: str, *, wait: float = 130) -> Generator[None]:
    """Serialize delivery attempts for one recipient across processes."""
    crew = paths.state_dir / "crew"
    delivery = crew / "delivery"
    try:
        crew.mkdir(mode=0o700, parents=True, exist_ok=True)
        crew.chmod(0o700)
        delivery.mkdir(mode=0o700, exist_ok=True)
        delivery.chmod(0o700)
    except OSError as error:
        msg = (
            f"cannot access crew delivery directory {delivery}: {error}; "
            "repair permissions and retry"
        )
        raise CcError(msg) from error
    with _flock(
        delivery / f"{session_id}.lock",
        wait=wait,
        what=f"crew delivery {session_id}",
    ):
        yield


@contextmanager
def crew_events_lock(paths: Paths) -> Generator[None]:
    directory = paths.state_dir / "crew"
    path = directory / "events.lock"
    with ExitStack() as stack:
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)
            stack.enter_context(_flock(path, wait=LOCK_WAIT, what="crew events"))
            path.chmod(0o600)
        except OSError as error:
            msg = f"cannot access crew lock {path}: {error}; repair permissions and retry"
            raise CcError(msg) from error
        yield


def try_supervisor_lock(paths: Paths) -> "SupervisorLock | None":
    """The single-instance lock, or None when another supervisor holds it."""
    path = paths.state_dir / "supervise.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return SupervisorLock(handle)


class SupervisorLock:
    """Held for the supervisor's lifetime; `release()` lets the next instance in."""

    def __init__(self, handle: object) -> None:
        self._handle = handle

    def release(self) -> None:
        close = getattr(self._handle, "close", None)
        if callable(close):
            close()
