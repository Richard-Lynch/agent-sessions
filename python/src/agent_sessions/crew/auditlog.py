"""An incremental view of the crew audit log, so one supervisor pass reads it once.

`events.jsonl` only ever grows. A view remembers how far it has read and decoded, and each
refresh, made while the crew events lock is held, reads and decodes only what was appended since
(by this process or any other). It checks the new bytes the way `identity.validate_audit` checks a
whole log, so a damaged log is refused exactly as before and is looked at again on the next call.
If the file was replaced or shortened, the view starts again from the top (one cut short by hand
and grown past its old end again within one pass goes unnoticed until the next replacement; the
log is never rewritten by cc).

Outside a `scope` every caller gets a fresh view, which is a full read: that is what the code did
before, and what a send or an inbox call still does. Inside one (the supervisor's pass) the views
are shared, and so are the appends: they go through the view, which has just validated the log.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agent_sessions import core
from agent_sessions.crew import identity
from agent_sessions.errors import CcError, SourceUnreadableError


def canonical(event: object) -> str:
    """The form in which a mail audit line is compared with the mail it mirrors."""
    return json.dumps(event, sort_keys=True)


class AuditLog:
    """What the audit log held when it was last refreshed."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.events: list[dict[str, object]] = []
        self.mail: Counter[str] = Counter()
        self.offset = 0
        self.inode = 0
        self.reads = 0  # statistics: bytes read and lines decoded since creation
        self.decoded = 0

    def _reset(self) -> None:
        self.events = []
        self.mail = Counter()
        self.offset = 0

    def refresh(self, *, create: bool = True) -> None:
        """Bring the view up to the end of the file; `create` makes it, as a mailbox check did.

        Raises CcError when the log is unreadable; the view then keeps what it had.
        """
        try:
            if create:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.path.parent.chmod(0o700)
            try:
                flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if create else os.O_RDONLY
                fd = os.open(self.path, flags, 0o600)
            except FileNotFoundError:
                self._reset()
                self.inode = 0
                return
            try:
                if create:
                    os.fchmod(fd, 0o600)
                info = os.fstat(fd)
                if info.st_ino != self.inode or info.st_size < self.offset:
                    self._reset()
                    self.inode = info.st_ino
                if info.st_size > self.offset:
                    tail = os.pread(fd, info.st_size - self.offset, self.offset)
                    self.reads += len(tail)
                    self._take(tail)
            finally:
                os.close(fd)
        except OSError as error:
            verb = "write" if create else "read"
            msg = f"cannot {verb} crew audit at {self.path}: {error}; repair its permissions"
            raise (CcError if create else SourceUnreadableError)(msg) from error

    def _take(self, tail: bytes) -> None:
        """Decode the new lines once, with `identity.validate_audit`'s checks and message."""
        msg = f"crew audit at {self.path} is unreadable; repair it and retry"
        if tail and not tail.endswith(b"\n"):
            raise CcError(msg)
        decoded: list[dict[str, object]] = []
        for line in tail.splitlines():
            try:
                event = json.loads(line)
            except ValueError as error:
                raise CcError(msg) from error
            if not isinstance(event, dict):
                raise CcError(msg)
            decoded.append(event)
        self.decoded += len(decoded)
        for event in decoded:
            if event.get("kind") == "mail":
                self.mail[canonical(event)] += 1
        self.events.extend(decoded)
        self.offset += len(tail)

    def append(self, event: dict[str, object]) -> None:
        """Append one line after validating the whole log (the new bytes, in this view)."""
        self.refresh()
        try:
            fd = os.open(self.path, os.O_APPEND | os.O_WRONLY)
            try:
                data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
                if os.write(fd, data) != len(data):
                    msg = "short write"
                    raise OSError(msg)
            finally:
                os.close(fd)
        except OSError as error:
            msg = (
                f"cannot write crew audit at {self.path}: {error}; repair its permissions and retry"
            )
            raise CcError(msg) from error
        self.refresh()  # the next reader sees it; the line is decoded once, here


_ACTIVE: ContextVar[AuditLog | None] = ContextVar("audit_log", default=None)


@contextmanager
def scope(ctx: core.Context) -> Generator[AuditLog]:
    """Share one view of the audit log with everything called inside; an open scope is reused."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    active = _ACTIVE.get()
    if active is not None and active.path == path:
        yield active
        return
    log = AuditLog(path)
    token = _ACTIVE.set(log)
    try:
        yield log
    finally:
        _ACTIVE.reset(token)


def view(ctx: core.Context, *, create: bool = True) -> AuditLog:
    """The log as it is now: the scope's view brought up to date, else a new full read.

    Call it with the crew events lock held.
    """
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    active = _ACTIVE.get()
    log = active if active is not None and active.path == path else AuditLog(path)
    log.refresh(create=create)
    return log


def append(ctx: core.Context, event: dict[str, object]) -> None:
    """Append an audit record while holding the events lock (through the scope's view if any)."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    active = _ACTIVE.get()
    if active is not None and active.path == path:
        active.append(event)
    else:
        identity.append_audit_locked(ctx, event)
