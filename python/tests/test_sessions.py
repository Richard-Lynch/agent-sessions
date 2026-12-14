"""`sessions.json` (issue #13 §1): one record per conversation, the migration, unreadable files."""

import json
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_sessions import core, sessions
from agent_sessions.claude.state import Session
from agent_sessions.config import Config, Paths
from agent_sessions.crew import lineage
from agent_sessions.errors import SourceUnreadableError

UUID = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
CREW = sessions.Crew(OTHER, "session", 1, False, "2026-12-14", "task")


def observed() -> Session:
    return Session("background", "12345678", UUID, "child", "/w", 1, "idle", None, None)


def test_discovery_before_spawn_commit_keeps_lineage(paths: Paths) -> None:
    sessions.commit(paths, OTHER, sessions.Record("bg", "/w", "parent"))
    core._record_started(paths, observed())
    assert sessions.read(paths)[UUID].crew is None
    sessions.commit(paths, UUID, sessions.Record("bg", "/w", "child", crew=CREW))
    records = sessions.read(paths)
    assert records[UUID].crew == CREW
    assert lineage.descendants_of(records, OTHER) == [UUID]


@given(st.permutations(("spawn", "discovery", "resume", "rename", "stop", "sync")))
def test_write_order_preserves_first_crew(order: list[str]) -> None:
    with tempfile.TemporaryDirectory() as directory:
        paths = Paths.build(Path(directory), Config())
        initial = sessions.Record("bg", "/w", "child")
        detached = replace(CREW, independent=True)
        for operation in order:
            if operation == "spawn":
                sessions.commit(paths, UUID, replace(initial, crew=CREW))
            elif operation in ("discovery", "sync"):
                core._record_started(paths, observed())
            elif operation == "resume":
                sessions.commit(paths, UUID, initial, keep_argv=True)
            elif operation == "rename":
                sessions.update(
                    paths, UUID, lambda record: replace(record or initial, name="renamed")
                )
            else:
                sessions.update(
                    paths, UUID, lambda record: replace(record or initial, stopped_job="12345678")
                )
            current = sessions.read(paths)[UUID]
            if "spawn" in order[: order.index(operation) + 1]:
                assert current.crew == CREW
        context = core.Context(core.Claude(Path("/fake/claude")), Config(), paths)
        core._detach_held(context, UUID)
        sessions.commit(paths, UUID, replace(initial, crew=CREW))
        assert sessions.read(paths)[UUID].crew == detached


@pytest.fixture
def paths(home: Path) -> Paths:
    return Paths.build(home, Config())


def write_started(paths: Paths, entries: object) -> None:
    paths.started_file.parent.mkdir(parents=True, exist_ok=True)
    paths.started_file.write_text(json.dumps(entries), encoding="utf-8")


def entry(uuid: str, started: str) -> dict[str, object]:
    return {"id": "0a0a0a0a", "session_id": uuid, "name": "t1", "cwd": "/w", "started": started}


def test_no_file_is_no_records(paths: Paths) -> None:
    assert sessions.read(paths) == {}
    assert sessions.get(paths, UUID) is None
    assert sessions.get(paths, "") is None
    assert not paths.sessions_file.exists()


def test_migration_folds_started_json_into_one_record_per_uuid(paths: Paths) -> None:
    write_started(
        paths,
        [
            {**entry(UUID, "2026-12-02T10:00:00+00:00"), "name": "renamed", "cwd": "/w2"},
            entry(UUID, "2026-12-01T10:00:00+00:00"),
            {**entry(OTHER, "2026-12-03T10:00:00+00:00"), "account": "sub2", "chosen_by": "cli"},
            {"id": "no-uuid"},
            "junk",
        ],
    )
    records = sessions.read(paths)
    assert set(records) == {UUID, OTHER}
    first = records[UUID]
    assert first.backend == sessions.BG
    assert first.since == "2026-12-01T10:00:00+00:00"  # the earliest start
    assert (first.name, first.dir) == ("renamed", "/w2")  # the latest entry's
    assert first.argv == ()  # a bg job keeps its own options
    assert (first.account, first.chosen_by) == ("", "")
    assert (records[OTHER].account, records[OTHER].chosen_by) == ("sub2", "cli")
    # Written once; started.json is never written again.
    assert json.loads(paths.sessions_file.read_text())[UUID]["backend"] == "bg"
    paths.started_file.write_text("[]")
    assert set(sessions.read(paths)) == {UUID, OTHER}


def test_entries_naming_two_accounts_migrate_as_a_conflict_nobody_manages(paths: Paths) -> None:
    write_started(
        paths,
        [
            {**entry(UUID, "2026-12-01T10:00:00+00:00"), "account": "sub1"},
            {**entry(UUID, "2026-12-02T10:00:00+00:00"), "account": "sub2"},
            entry(OTHER, "2026-12-02T10:00:00+00:00"),  # no account: the home one, no conflict
        ],
    )
    records = sessions.read(paths)
    assert records[UUID].conflict == ("sub1", "sub2")
    assert records[UUID].account == ""
    assert not sessions.managed(records, UUID, "sub1", "sub1")
    assert not sessions.managed(records, UUID, "sub2", "sub1")
    assert sessions.managed(records, OTHER, "sub1", "sub1")
    assert not sessions.managed(records, OTHER, "sub2", "sub1")
    assert sessions.managed(records, OTHER, "")  # no [accounts]: membership alone
    assert not sessions.managed(records, "", "")
    assert json.loads(paths.sessions_file.read_text())[UUID]["conflict"] == ["sub1", "sub2"]


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("{broken", "is not JSON"),
        ("[]", "is not an object"),
        (json.dumps({UUID: 3}), "not an object"),
        (json.dumps({UUID: {"backend": "cloud"}}), "backend 'cloud'"),
        (json.dumps({UUID: {"backend": "bg", "name": 3}}), "name is not a string"),
        (json.dumps({UUID: {"backend": "bg", "argv": "x"}}), "lists of strings"),
    ],
)
def test_an_unreadable_file_is_an_error_never_no_sessions(
    paths: Paths, text: str, why: str
) -> None:
    paths.sessions_file.parent.mkdir(parents=True)
    paths.sessions_file.write_text(text)
    with pytest.raises(SourceUnreadableError, match=why):
        sessions.read(paths)
    with pytest.raises(SourceUnreadableError):
        sessions.update(paths, UUID, lambda r: r)


def test_an_unreadable_started_json_fails_the_migration(paths: Paths) -> None:
    paths.started_file.parent.mkdir(parents=True)
    paths.started_file.write_text("{bad")
    with pytest.raises(SourceUnreadableError, match=r"migrating to sessions\.json"):
        sessions.read(paths)
    assert not paths.sessions_file.exists()


def test_commit_creates_once_then_updates_only_what_a_start_learns(paths: Paths) -> None:
    seen = sessions.Record(
        backend="bg", dir="/w", name="t1", argv=("--model", "opus"), account="sub2", chosen_by="cli"
    )
    created = sessions.commit(paths, UUID, seen)
    assert created.since
    assert (created.account, created.chosen_by, created.argv) == (
        "sub2",
        "cli",
        ("--model", "opus"),
    )
    later = sessions.Record(backend="bg", dir="", name="", account="sub1", chosen_by="session")
    kept = sessions.commit(paths, UUID, later, keep_argv=True)
    # A session never changes account; since and the options a bare resume did not pass stay.
    assert (kept.account, kept.chosen_by, kept.since) == ("sub2", "cli", created.since)
    assert (kept.dir, kept.name, kept.argv) == ("/w", "t1", ("--model", "opus"))
    replaced = sessions.commit(paths, UUID, sessions.Record(backend="bg", dir="/x", name="n"))
    assert (replaced.dir, replaced.name, replaced.argv) == ("/x", "n", ())
    assert sessions.update(paths, UUID, lambda _: None) is None
    assert sessions.read(paths) == {}


def test_a_record_without_accounts_has_no_account_field(paths: Paths) -> None:
    sessions.commit(paths, UUID, sessions.Record(backend="bg", dir="/w", name="t1"))
    raw = json.loads(paths.sessions_file.read_text())[UUID]
    assert "account" not in raw
    assert "chosen_by" not in raw
    assert sessions.read(paths)[UUID].owner("sub1") == "sub1"


def test_concurrent_writers_lose_nothing(paths: Paths) -> None:
    def write(n: int) -> None:
        sessions.commit(paths, f"{UUID[:-2]}{n:02d}", sessions.Record("bg", "/w", f"t{n}"))

    threads = [threading.Thread(target=write, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sessions.read(paths)) == 10
