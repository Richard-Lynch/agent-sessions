"""https://github.com/Richard-Lynch/agent-sessions/issues/279: start, resume and stop wait cheaply.

The waits count calls and passes, never seconds: a wait asks claude for its session list on a
schedule (and when a cheap sign moves), not on every pass; a stop reads a process's start once and
looks at a process that is going away a handful of times. What each wait decides is unchanged.
"""

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_sessions import core
from agent_sessions.claude import process_file, process_tree
from agent_sessions.errors import StartUnknownError
from tests.conftest import FakeClaude
from tests.test_core_new import FAST, ID, SID, arm, record, slow_start

pytestmark = pytest.mark.usefixtures("trusted_tmp")

LISTING = ["agents", "--json", "--all"]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def listings(fake: FakeClaude) -> int:
    return sum(1 for argv in fake.argvs() if argv == LISTING)


class Clock:
    """A clock a wait's sleeps move: passes are counted, no second is waited."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now, sleep=self.sleep)
        monkeypatch.setattr(core, "time", fake)


# --- the gate and the wake ------------------------------------------------------------------------


def gate_in(tmp_path: Path) -> core._Gate:
    (tmp_path / "sessions").mkdir()
    return core._Gate(process_file.Wake(tmp_path))


def move(gate: core._Gate, to: int) -> None:
    """Change what the wake sees: the process folder's modified time."""
    os.utime(gate.wake.folder / "sessions", ns=(to, to))


def due_passes(gate: core._Gate, passes: int, moved: tuple[int, ...] = ()) -> list[int]:
    found: list[int] = []
    for n in range(passes):
        if n in moved:
            move(gate, 1000 + n)
        if gate.due():
            found.append(n)
    return found


def test_the_gate_asks_at_once_then_less_often(tmp_path: Path) -> None:
    assert due_passes(gate_in(tmp_path), 16) == [0, 1, 3, 7, 11, 15]


def test_a_moved_sign_makes_the_next_pass_ask_and_restarts_the_schedule(tmp_path: Path) -> None:
    assert due_passes(gate_in(tmp_path), 12, moved=(5,)) == [0, 1, 3, 5, 6, 8]


def test_a_failed_listing_is_asked_again_on_the_next_pass(tmp_path: Path) -> None:
    gate = gate_in(tmp_path)
    assert [gate.due() for _ in range(3)] == [True, True, False]
    gate.soon()
    assert [gate.due() for _ in range(2)] == [True, True]


def test_the_wake_sees_a_process_file_or_a_job_change_and_a_stat_that_fails(tmp_path: Path) -> None:
    (tmp_path / "sessions").mkdir()
    job = tmp_path / "jobs" / ID
    job.mkdir(parents=True)
    (job / "state.json").write_text("{}")
    wake = process_file.Wake(tmp_path, ID)
    first = wake.signature()
    assert wake.signature() == first  # nothing moved
    (tmp_path / "sessions" / "7.json").write_text("{}")
    second = wake.signature()
    assert second != first  # a process file appeared
    (job / "state.json").write_text('{"state": "idle"}')
    third = wake.signature()
    assert third != second
    assert wake.signature() == third
    (job / "state.json").write_text('{"state": "working"}')
    assert wake.signature() != third
    absent = process_file.Wake(tmp_path / "nowhere", ID)
    assert absent.signature() == absent.signature()  # not there yet: a state, not a change
    (tmp_path / "file").write_text("")
    unreadable = process_file.Wake(tmp_path / "file", ID)  # a folder that is a file: cannot stat
    assert unreadable.signature() != unreadable.signature()  # cannot tell: never "unchanged"


# --- start: claude's list is asked for by the schedule ------------------------------------------


def test_a_start_with_no_process_asks_claude_far_less_than_once_a_pass(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (home / ".claude" / "sessions").mkdir(parents=True, exist_ok=True)
    clock = Clock()
    clock.patch(monkeypatch)
    monkeypatch.setattr(core, "SLOW_START", 1)
    slow_start(fake_claude, None)  # listed for good, with no process
    pacing = core.Pacing(rc_wait=30.0, find_wait=30.0, poll=1.0, sleep=clock.sleep)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), pacing)
    assert result.outcome == core.STARTING  # nothing was claimed: the session never got a process
    passes = len(clock.sleeps)
    assert passes >= 55  # the waits still look every second
    assert listings(fake_claude) <= 24  # not once a pass (the waits made about 60 before)


def test_a_sign_that_the_process_started_asks_at_once(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = home / ".claude" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    clock.patch(monkeypatch)
    monkeypatch.setattr(core, "SLOW_START", 1)
    slow_start(fake_claude, 2)  # the first two listings show no process, the third one does

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 2:  # claude starts the process: its file appears
            (sessions_dir / "1001.json").write_text("{}")

    pacing = core.Pacing(rc_wait=30.0, find_wait=30.0, poll=1.0, sleep=sleep)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), pacing)
    assert result.session.live
    assert listings(fake_claude) == 3  # on the pass after the file appeared, not the one after


def test_a_session_that_ended_at_once_is_still_reported_as_ended(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_start(fake_claude, None)
    fake_claude.agents(
        [record("t1", state="failed", pid=None, status=None)], include_all=True, call=2
    )
    fake_claude.logs(ID, "Error: no API key\n")
    request = core.NewRequest(dir=str(work), name="t1", detach=True)
    with pytest.raises(core.CcError, match=r"is failed right after starting\nError: no API key"):
        core.new_session(ctx, request, FAST)


def test_an_unreadable_list_is_asked_again_on_the_next_pass_and_never_read_as_nothing(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (home / ".claude" / "sessions").mkdir(parents=True, exist_ok=True)
    clock = Clock()
    clock.patch(monkeypatch)
    arm(fake_claude)
    fake_claude.set("agents_all_cmd", rc=1, stderr="daemon gone")  # every listing fails
    pacing = core.Pacing(rc_wait=0, find_wait=10.0, poll=1.0, sleep=clock.sleep)
    request = core.NewRequest(dir=str(work), name="t1", detach=True)
    with pytest.raises(StartUnknownError, match="START UNKNOWN"):
        core.new_session(ctx, request, replace(pacing, find_wait=10.0))
    # every pass of the find wait asked again: 10 s at one pass a second, plus the final look
    assert listings(fake_claude) >= 10


# --- stop -----------------------------------------------------------------------------------------


def test_a_stop_reads_the_start_of_the_process_once_for_the_observation_and_the_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("t1")])
    reads: list[int] = []
    real = process_tree.started_at

    def counted(pid: int) -> str | None:
        reads.append(pid)
        return real(pid)

    monkeypatch.setattr(process_tree, "started_at", counted)
    core.stop_held(ctx, SID, None, FAST)
    assert reads == [1001, 1001]  # the observation (kept for the wait), then one look at the end


def test_a_process_that_is_going_away_is_looked_at_a_handful_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looks = iter([True] * 12 + [False])
    reads: list[int] = []

    def running(pid: int, started: str | None = None) -> bool:
        reads.append(pid)
        return next(looks)

    gaps: list[float] = []
    monkeypatch.setattr(process_tree, "running", running)
    assert process_tree.wait_gone(7, None, wait=60.0, sleep=gaps.append)
    assert len(reads) == 13
    assert gaps[:4] == pytest.approx([0.2, 0.3, 0.45, 0.5])
    assert max(gaps) == 0.5  # never a longer pause than this one: a stop is not slowed much


def test_a_process_that_does_not_go_is_still_reported_as_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_tree, "running", lambda *_a, **_k: True)
    assert not process_tree.wait_gone(7, None, wait=0.05, sleep=lambda _: None)
