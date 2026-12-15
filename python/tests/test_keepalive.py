"""Keepalive bindings (key -> session id), pause flags and the locks (spec §5)."""

import os
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import keepalive
from agent_sessions.claude.state import Session
from agent_sessions.config import Config, Keepalive, Paths
from agent_sessions.errors import CcError

SESSION = Session(
    kind="background",
    id="0a0a0a0a",
    session_id="00000000-0000-4000-8000-00000000000a",
    name="demo",
    cwd="/home/user/project",
    pid=1001,
    status="idle",
    raw_state="blocked",
    started_at_ms=1_700_000_000_000,
)
ENTRIES = (
    Keepalive(key="launcher", permission="settings", name="cc-launcher"),
    Keepalive(key="k", permission="plan", name="demo"),
)


@pytest.fixture
def paths(home: Path) -> Paths:
    return Paths.build(home, Config())


def test_bind_read_unbind(paths: Paths) -> None:
    assert keepalive.read_bindings(paths) == {}
    binding = keepalive.bind(paths, "k", SESSION)
    assert binding.id == "0a0a0a0a"
    assert binding.session_id == SESSION.session_id
    read = keepalive.read_bindings(paths)
    assert read["k"].name == "demo"
    assert read["k"].bound_at
    renamed = replace(SESSION, name="something-else")
    assert keepalive.entry_for(ENTRIES, read, renamed) == ENTRIES[1]  # by id, never by name
    other = replace(SESSION, id="0b0b0b0b", session_id="x")
    assert keepalive.entry_for(ENTRIES, read, other) is None
    assert keepalive.unbind(paths, "k")
    assert not keepalive.unbind(paths, "k")
    assert keepalive.read_bindings(paths) == {}


def test_bindings_file_that_cannot_be_read_is_loud(paths: Paths) -> None:
    keepalive.bindings_file(paths).parent.mkdir(parents=True)
    keepalive.bindings_file(paths).write_text("{bad")
    with pytest.raises(CcError, match="is not JSON"):
        keepalive.read_bindings(paths)
    keepalive.bindings_file(paths).write_text("[]")
    with pytest.raises(CcError, match="is not an object"):
        keepalive.read_bindings(paths)
    malformed = '{"k": {"id": 3}, "ok": {"id": "0a0a0a0a", "session_id": "s"}}'
    keepalive.bindings_file(paths).write_text(malformed)
    with pytest.raises(CcError, match="malformed binding for 'k'"):
        keepalive.read_bindings(paths)
    for bad in ('{"k": "x"}', '{"k": null}', '{"k": {"id": "a"}}'):
        keepalive.bindings_file(paths).write_text(bad)
        with pytest.raises(CcError, match="malformed binding"):
            keepalive.read_bindings(paths)


def test_bindings_io_errors_are_cc_errors(paths: Paths) -> None:
    """A directory where the file should be (or any non-missing OSError) is a CcError."""
    keepalive.bindings_file(paths).mkdir(parents=True)
    with pytest.raises(CcError, match="cannot read"):
        keepalive.read_bindings(paths)
    keepalive.bindings_file(paths).rmdir()
    keepalive.bindings_file(paths).with_suffix(".tmp").mkdir()
    with pytest.raises(CcError, match="cannot write"):
        keepalive.write_bindings(paths, {})


def test_find_entry_by_key_then_name() -> None:
    assert keepalive.find_entry(ENTRIES, "launcher") == ENTRIES[0]
    assert keepalive.find_entry(ENTRIES, "demo") == ENTRIES[1]
    assert keepalive.find_entry(ENTRIES, "nothing") is None


def test_pause_flags(paths: Paths) -> None:
    assert not keepalive.is_paused(paths, "k")
    keepalive.set_paused(paths, "k", paused=True)
    assert keepalive.is_paused(paths, "k")
    assert keepalive.pause_flag(paths, "k").read_text().strip()
    keepalive.set_paused(paths, "k", paused=False)
    assert not keepalive.is_paused(paths, "k")
    keepalive.set_paused(paths, "k", paused=False)  # idempotent


@pytest.mark.parametrize("existing", [False, True])
def test_crew_lock_private_modes(paths: Paths, existing: bool) -> None:
    directory = paths.state_dir / "locks"
    lock = directory / "crew-lifecycle.lock"
    if existing:
        directory.mkdir(parents=True)
        lock.touch()
        directory.chmod(0o777)
        lock.chmod(0o666)
    old_umask = os.umask(0)
    try:
        with keepalive.crew_lifecycle_lock(paths):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_session_lock_is_exclusive_and_times_out(paths: Paths) -> None:
    with keepalive.session_lock(paths, "0a0a0a0a"):
        with keepalive.session_lock(paths, "0b0b0b0b", wait=0.1):
            pass  # another session's lock is independent
        with (
            pytest.raises(CcError, match="session 0a0a0a0a is locked by another cc process"),
            keepalive.session_lock(paths, "0a0a0a0a", wait=0.2),
        ):
            pass
    with keepalive.session_lock(paths, "0a0a0a0a", wait=0.1):
        pass  # released on exit


def test_creation_lock_serialises(paths: Paths) -> None:
    order: list[str] = []

    def worker(name: str) -> None:
        with keepalive.creation_lock(paths, wait=5.0):
            order.append(f"{name}:in")
            time.sleep(0.2)
            order.append(f"{name}:out")

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert order[0].endswith(":in")
    assert order[1].endswith(":out")  # the second never entered before the first left
    assert order[0][0] == order[1][0]


def test_concurrent_bindings_of_different_keys_are_all_kept(paths: Paths) -> None:
    def worker(key: str) -> None:
        keepalive.bind(paths, key, replace(SESSION, id=key * 2, session_id=key))

    threads = [threading.Thread(target=worker, args=(f"k{n}",)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(keepalive.read_bindings(paths)) == 8


def test_supervisor_lock_is_single_instance(paths: Paths) -> None:
    first = keepalive.try_supervisor_lock(paths)
    assert first is not None
    assert keepalive.try_supervisor_lock(paths) is None
    first.release()
    second = keepalive.try_supervisor_lock(paths)
    assert second is not None
    second.release()
