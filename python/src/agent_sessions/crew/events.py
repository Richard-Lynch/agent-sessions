"""Append crew audit events under the shared crew lock."""

import json
import os

from agent_sessions import keepalive
from agent_sessions.config import Paths
from agent_sessions.errors import CcError


def validate(paths: Paths) -> None:
    """Check that the audit is readable and writable before launching."""
    _access(paths, None)


def append(paths: Paths, event: dict[str, object]) -> None:
    """Append one complete JSON line, refusing an unwritable audit trail."""
    _access(paths, event)


def _access(paths: Paths, event: dict[str, object] | None) -> None:
    directory = paths.state_dir / "crew"
    path = directory / "events.jsonl"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        with keepalive.crew_events_lock(paths):
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(os.dup(fd), encoding="utf-8") as existing:
                    try:
                        for entry in existing:
                            if not entry.endswith("\n") or not isinstance(json.loads(entry), dict):
                                msg = f"cannot read crew audit at {path}: unreadable; repair it"
                                raise CcError(msg)
                    except (UnicodeError, ValueError) as error:
                        msg = f"cannot read crew audit at {path}: unreadable ({error}); repair it"
                        raise CcError(msg) from error
                if event is not None:
                    line = (json.dumps(event) + "\n").encode()
                    if os.write(fd, line) != len(line):
                        msg = f"short write to crew audit at {path}; repair it before retrying"
                        raise CcError(msg)
            finally:
                os.close(fd)
    except OSError as error:
        msg = f"cannot write crew audit at {path}: {error}; repair its permissions and retry"
        raise CcError(msg) from error
