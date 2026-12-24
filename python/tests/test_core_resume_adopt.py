"""`resume` (bare, fork, transcript), `adopt` (one pid, start time checked), the drain, `doctor`."""

import json
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, registry, sessions
from agent_sessions.claude.process import Claude
from agent_sessions.config import config_path
from agent_sessions.errors import CcError, NotConfirmedError
from tests.conftest import FIXTURES, FakeClaude, fixture_json
from tests.test_core_new import CONNECTED, FAST, ID, SID
from tests.test_core_new import record as bg_record
from tests.test_transcripts import SID as TRANSCRIPT_SID
from tests.test_transcripts import write_transcript

# Resume and adopt refuse an untrusted folder; trust itself is tested in test_core_trust_gate.py.
pytestmark = pytest.mark.usefixtures("trusted_tmp")

LIVE = fixture_json("agents_live.json")
ALL = fixture_json("agents_all.json")
BG_LINE = f"backgrounded · {ID} · t1 (idle — send a prompt to start)\n"


def woke(
    fake: FakeClaude, name: str = "t1", *, live_before: list[dict[str, object]] | None = None
) -> None:
    """After `--bg --resume`, the session is live again under its id."""
    fake.set("bg", stdout="Starting background service…\n" + BG_LINE, debug_lines=CONNECTED)
    fake.agents(live_before or [])
    fake.agents([bg_record(name)], include_all=True)
    fake.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())


# --- starting (no process yet) --------------------------------------------------------------------


def test_starting_stopped_and_dead_are_told_apart_in_one_place() -> None:
    def state(record: sessions.Record | None = None, **extra: object) -> core.State:
        raw = bg_record("t1", pid=None, status=None, **extra)
        return core.effective_state(core.parse_agents(json.dumps([raw]))[0], record).state

    now = time.time()
    just_now = int(now * 1000)
    note = sessions.Record(
        backend="bg", dir="/w", name="t1", starting_since=datetime.now(tz=UTC).isoformat()
    )
    assert state() is core.State.DEAD
    assert state(startedAt=just_now) is core.State.STARTING
    assert state(startedAt=just_now - int(core.START_GRACE * 1000) - 1000) is core.State.DEAD
    assert state(startedAt=just_now, state="done") is core.State.DEAD  # it finished a turn
    assert state(note, state="done") is core.State.STARTING  # cc has just resumed it
    assert state(replace(note, stopped_job=ID), startedAt=just_now) is core.State.STOPPED
    assert state(note, state="failed") is core.State.FAILED
    assert state(replace(note, starting_since="?")) is core.State.DEAD


def starting(fake: FakeClaude, *, calls: int | None = None) -> None:
    """A managed session with no process (for the first `calls` full listings), then live."""
    raw = bg_record("t1", pid=None, status=None, startedAt=int(time.time() * 1000))
    fake.agents([])
    if calls is None:
        fake.agents([raw], include_all=True)
        return
    for n in range(1, calls + 1):
        fake.agents([raw], include_all=True, call=n)
    fake.agents([bg_record("t1")], include_all=True)


def managed(ctx: core.Context, *, starting_since: str = "") -> None:
    record = sessions.Record(backend="bg", dir="/work", name="t1", starting_since=starting_since)
    sessions.update(ctx.paths, SID, lambda _: record)


def test_stop_of_a_starting_session_that_got_its_process_stops_that(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting(fake_claude, calls=3)
    managed(ctx)
    asked: list[str] = []
    stop = type(ctx.claude).stop

    def too_early(claude: Claude, job: str) -> None:  # the first one comes before the process
        asked.append(job)
        if len(asked) > 1:
            stop(claude, job)

    monkeypatch.setattr(Claude, "stop", too_early)
    core.stop_session(ctx, "t1", pacing=FAST)
    assert asked == [ID, ID]
    assert sessions.read(ctx.paths)[SID].stopped_job == ID


def test_stop_of_a_starting_session_is_proven_by_claudes_own_record(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    raw = bg_record("t1", pid=None, status=None, startedAt=int(time.time() * 1000))
    fake_claude.agents([])
    for n in (1, 2):
        fake_claude.agents([raw], include_all=True, call=n)
    fake_claude.agents([{**raw, "state": "stopped"}], include_all=True)
    managed(ctx)
    core.stop_session(ctx, "t1", pacing=FAST)
    assert ["stop", ID] in fake_claude.argvs()
    assert sessions.read(ctx.paths)[SID].stopped_job == ID


def test_stop_of_a_session_that_stays_starting_is_not_confirmed(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting(fake_claude)
    managed(ctx)
    monkeypatch.setattr(Claude, "stop", lambda *_: None)
    with pytest.raises(NotConfirmedError, match="does not list it as stopped"):
        core.stop_session(ctx, "t1", pacing=replace(FAST, stop_wait=0.2))
    assert not sessions.read(ctx.paths)[SID].stopped_job


def test_stop_never_acts_on_a_starting_session_without_a_conversation_id(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    raw = bg_record("t1", sessionId="", pid=None, status=None, startedAt=int(time.time() * 1000))
    fake_claude.agents([])
    fake_claude.agents([raw], include_all=True)
    with pytest.raises(CcError, match="no conversation id yet"):
        core.stop_session(ctx, "t1", pacing=FAST)
    assert ["stop", ID] not in fake_claude.argvs()


def test_stop_refuses_a_name_a_live_and_a_starting_session_share(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    live = bg_record("t1", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-0000000000b1")
    raw = bg_record("t1", pid=None, status=None, startedAt=int(time.time() * 1000))
    fake_claude.agents([live])
    fake_claude.agents([live, raw], include_all=True)
    with pytest.raises(CcError, match="names 2 sessions"):
        core.stop_session(ctx, "t1", pacing=FAST)
    assert not [a for a in fake_claude.argvs() if a[0] == "stop"]


def test_a_launch_cc_noted_is_not_resumed_whatever_claude_lists(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True)
    managed(ctx, starting_since=datetime.now(tz=UTC).isoformat())
    assert core.resume_session(ctx, SID, detach=True, pacing=FAST).outcome == "starting"
    assert not [a for a in fake_claude.argvs() if a[0] == "--bg"]


def test_a_copy_with_no_process_yet_is_never_called_stopped(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    other = "00000000-0000-4000-8000-0000000000c1"
    copy = bg_record("t1", sessionId=other, pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    fake_claude.agents([copy], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE)
    with pytest.raises(NotConfirmedError, match="starting a COPY"):
        core.resume_session(ctx, SID, detach=True, pacing=FAST)
    assert ["stop", ID] in fake_claude.argvs()


# --- resume ---------------------------------------------------------------------------------------


def test_bare_resume_keeps_the_id_and_passes_no_flags(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # claude writes to the debug file it saved for this session (the one `new` renamed to <id>).
    monkeypatch.setenv("CCS_FAKE_RESUME_DEBUG_FILE", str(ctx.paths.debug_log(ID)))
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    # The resumed record shows up live in --all once it started.
    fake_claude.agents([bg_record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert result.session.id == ID
    assert result.session.live
    assert result.outcome == "RC connected"
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert (event["kind"], event["session"], event["by"], event["cascade_root"]) == (
        "resume",
        SID,
        "cli",
        SID,
    )
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert bg == ["--bg", "--resume", SID]  # bare: the saved options do the rest
    assert fake_claude.bg_call()["cwd"] == str(tmp_path.resolve())
    assert result.debug_log == ctx.paths.debug_log(ID)
    assert not list(ctx.paths.log_dir.glob("pending-*"))


def test_a_slow_resume_is_starting_and_is_not_resumed_twice(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    """https://github.com/Richard-Lynch/agent-sessions/issues/182"""
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    # It keeps its first `startedAt`, so only cc's own note says that it started just now.
    coming = bg_record("t1", state="done", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([coming], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.resume_session(ctx, "t1", detach=False, pacing=FAST)
    assert (result.outcome, result.attach) == ("starting", None)
    assert core.session_row(ctx, result.session)[0].state is core.State.STARTING
    again = core.resume_session(ctx, "t1", detach=False, pacing=FAST)
    assert again.outcome == "starting"
    assert "not started a second time" in again.notes[0]
    assert len([a for a in fake_claude.argvs() if a[0] == "--bg"]) == 1


def test_a_resumed_job_still_listed_as_stopped_may_be_starting(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    """Its record from before the resume says nothing about the resume."""
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE)
    with pytest.raises(CcError, match="may still be starting"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert sessions.read(ctx.paths)[SID].starting_since


def test_resume_by_id_after_stop_continues_the_same_id(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents([bg_record("t1", cwd=str(tmp_path))])
    fake_claude.agents([bg_record("t1", cwd=str(tmp_path))], include_all=True)
    core.stop_session(ctx, "t1", pacing=FAST)
    assert ["stop", ID] in fake_claude.argvs()
    # The fake now lists it stopped, until `--bg` brings it back.
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.resume_session(ctx, ID, detach=False, pacing=FAST)
    assert result.session.session_id == SID
    assert result.attach == [str(ctx.claude.exe), "attach", ID]
    assert result.outcome == "RC pending"


def test_resume_of_a_running_session_attaches_instead(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(LIVE)
    fake_claude.agents(LIVE, include_all=True)
    result = core.resume_session(ctx, "busy-one", detach=False, pacing=FAST)
    assert result.outcome == "already running"
    assert result.attach == [str(ctx.claude.exe), "attach", "0b0b0b0b"]
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())


def test_resume_refuses_when_the_directory_is_gone(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    gone = tmp_path / "removed-worktree"
    fake_claude.agents([])
    fake_claude.agents(
        [bg_record("t1", state="stopped", pid=None, status=None, cwd=str(gone))], include_all=True
    )
    with pytest.raises(CcError, match=f"its directory {gone} is gone"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)


def test_resume_refuses_a_transcript_without_a_recorded_directory(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    folder = ctx.paths.projects_dir / "-home-user-x"
    folder.mkdir(parents=True)
    (folder / f"{TRANSCRIPT_SID}.jsonl").write_text(
        '{"type": "user", "message": {"content": "hi"}}\n'
    )
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    with pytest.raises(CcError, match="its directory is not recorded"):
        core.resume_session(ctx, TRANSCRIPT_SID, detach=True, pacing=FAST)
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())


def test_adopt_rechecks_busy_right_before_stopping(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    arm_adopt(fake_claude, 2002, tmp_path)
    target = core.resolve_adoptable("ext", ctx.read())  # idle when read
    fake_claude.agents(
        [interactive(2002, cwd=str(tmp_path), status="busy")]
    )  # busy by the time we act
    with pytest.raises(CcError, match="went mid-turn"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())


def test_resume_lists_stopped_sessions_sharing_a_name(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents([])
    twins = [
        bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path)),
        bg_record(
            "t1",
            id="0b0b0b0b",
            sessionId="00000000-0000-4000-8000-00000000000b",
            state="stopped",
            pid=None,
            status=None,
            cwd="/home/user/x",
        ),
    ]
    fake_claude.agents(twins, include_all=True)
    with pytest.raises(
        CcError, match=r"(?s)'t1' names 2 sessions; resume one by id:.*0b0b0b0b.*stopped"
    ):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    with pytest.raises(CcError, match="no session named 'zzz'"):
        core.resume_session(ctx, "zzz", detach=True, pacing=FAST)
    with pytest.raises(CcError, match="no session 1f1f1f1f"):
        core.resume_session(ctx, "1f1f1f1f", detach=True, pacing=FAST)


def test_a_live_namesake_wins_over_stopped_ones(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(LIVE)
    fake_claude.agents(
        [*ALL, bg_record("demo", id="1a1a1a1b", state="stopped", pid=None, status=None)],
        include_all=True,
    )
    assert core.resolve_resumable("demo", ctx.read(include_all=True)).id == "0a0a0a0a"


def test_fork_passes_new_options_and_names_the_copy(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    original = bg_record(
        "t1", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b", cwd=str(tmp_path)
    )
    woke(fake_claude, "t1-fork", live_before=[original])
    fake_claude.agents([original, bg_record("t1-fork", cwd=str(tmp_path))], include_all=True)
    fork = core.NewRequest(detach=True, permission="plan")
    result = core.resume_session(ctx, "0b0b0b0b", detach=True, fork=fork, pacing=FAST)
    assert result.session.name == "t1-fork"
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[:4] == ["--bg", "--resume", "00000000-0000-4000-8000-00000000000b", "--fork-session"]
    assert "--remote-control=t1-fork" in bg
    assert bg[bg.index("--permission-mode") + 1] == "plan"
    assert "copy" in result.notes


def test_resume_of_a_transcript_passes_the_full_flags(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    (tmp_path / "project").mkdir()
    path = write_transcript(ctx.paths.projects_dir)
    path.write_text(path.read_text().replace("/home/user/project", str(tmp_path / "project")))
    fake_claude.agents([])
    fake_claude.agents([], include_all=True, before_start=True)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())
    woken = bg_record(
        "fix the gallery grid", sessionId=TRANSCRIPT_SID, cwd=str(tmp_path / "project")
    )
    fake_claude.agents([woken], include_all=True)
    result = core.resume_session(ctx, TRANSCRIPT_SID, detach=True, pacing=FAST)
    assert result.session.session_id == TRANSCRIPT_SID
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[:3] == ["--bg", "--resume", TRANSCRIPT_SID]
    assert "--remote-control=fix the gallery grid" in bg
    assert "--debug-file" in bg
    assert result.notes[0].startswith("resuming a transcript")


def test_a_copy_started_by_claude_is_stopped_and_refused(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents([])
    original = bg_record(
        "t1",
        id="0b0b0b0b",
        sessionId="00000000-0000-4000-8000-00000000000b",
        state="stopped",
        pid=None,
        status=None,
        cwd=str(tmp_path),
    )
    fake_claude.agents([original], include_all=True, before_start=True)
    fake_claude.agents([original, bg_record("t1", cwd=str(tmp_path))], include_all=True)
    copy_line = (
        f"0b0b0b0b keeps its own saved options, so the flags you passed started a copy as {ID}"
    )
    fake_claude.set("bg", stdout=f"{copy_line}\n{BG_LINE}", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    with pytest.raises(CcError, match=r"claude started a COPY of t1 .*cc stopped the copy"):
        core.resume_session(ctx, "0b0b0b0b", detach=True, pacing=FAST)
    assert ["stop", ID] in fake_claude.argvs()  # the copy, by its own id: never the original
    assert SID not in core.sessions.read(ctx.paths)  # nothing recorded for the copy


# --- adopt ----------------------------------------------------------------------------------------


@pytest.fixture
def victim(monkeypatch: pytest.MonkeyPatch) -> Iterator[subprocess.Popen[bytes]]:
    """A real process to stop, with the fake ps reporting its real start time."""
    monkeypatch.setenv("CCS_FAKE_PS_REAL", "1")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(0.2)
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def interactive(
    pid: int, *, name: str = "ext", status: str = "idle", cwd: str
) -> dict[str, object]:
    return {
        "kind": "interactive",
        "sessionId": "00000000-0000-4000-8000-000000000201",
        "name": name,
        "cwd": cwd,
        "pid": pid,
        "status": status,
        "startedAt": 1_700_000_000_000,
    }


def arm_adopt(fake: FakeClaude, pid: int, work: Path, *, status: str = "idle") -> None:
    fake.tools.ps_table(f"    1     0 /sbin/launchd\n  501     1 -zsh\n {pid}   501 claude\n")
    fake.tools.tmux_server("default", f"501\tdeck\t0.0\t{work}\n")
    fake.agents([interactive(pid, cwd=str(work), status=status)])
    fake.agents(
        [interactive(pid, cwd=str(work), status=status)], include_all=True, before_start=True
    )
    fake.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())
    fake.agents(
        [bg_record("ext", sessionId="00000000-0000-4000-8000-000000000201", cwd=str(work))],
        include_all=True,
    )


def test_adopt_stops_exactly_that_pid_and_resumes_its_uuid(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, tmp_path)
    target = core.resolve_adoptable("ext", ctx.read())
    assert target.legacy
    assert target.where == "tmux:default (legacy)"
    result = core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    assert victim.wait(timeout=5) == -signal.SIGTERM
    assert (
        result.notes[0] == f"stopped pid {victim.pid} (tmux:default (legacy)): exited after SIGTERM"
    )
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[:3] == ["--bg", "--resume", "00000000-0000-4000-8000-000000000201"]
    assert "--remote-control=ext" in bg
    assert result.outcome == "RC connected"
    # tmux was only ever asked to list panes: never a kill.
    calls = (fake_claude.tools.root / "tmux_calls.txt").read_text()
    assert "kill" not in calls
    assert all("list-panes" in line for line in calls.splitlines())


@pytest.mark.parametrize("listed", [True, False])
def test_an_adopted_session_that_is_slow_to_start_is_never_lost(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    victim: subprocess.Popen[bytes],
    *,
    listed: bool,
) -> None:
    """Its original process is gone by then: https://github.com/Richard-Lynch/agent-sessions/issues/182"""
    arm_adopt(fake_claude, victim.pid, tmp_path)
    uuid = "00000000-0000-4000-8000-000000000201"
    coming = bg_record("ext", sessionId=uuid, cwd=str(tmp_path), pid=None, status=None)
    fake_claude.agents([coming] if listed else [], include_all=True)
    target = core.resolve_adoptable("ext", ctx.read())
    if listed:
        result = core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
        assert result.outcome == "starting"
    else:
        with pytest.raises(CcError, match="may still be starting"):
            core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    record = sessions.read(ctx.paths)[uuid]
    assert (record.name, record.dir) == ("ext", str(tmp_path))
    assert record.starting_since


def test_adopt_refuses_mid_turn_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, tmp_path, status="busy")
    target = core.resolve_adoptable(str(victim.pid), ctx.read())
    with pytest.raises(CcError, match="mid-turn"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    assert victim.poll() is None
    core.adopt_session(ctx, target, core.NewRequest(detach=True), force=True, pacing=FAST)
    assert victim.wait(timeout=5) == -signal.SIGTERM


def test_adopt_kills_after_the_grace_when_sigterm_is_ignored(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCS_FAKE_PS_REAL", "1")
    stubborn = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ]
    )
    time.sleep(0.3)
    try:
        arm_adopt(fake_claude, stubborn.pid, tmp_path)
        target = core.resolve_adoptable("ext", ctx.read())
        result = core.adopt_session(
            ctx,
            target,
            core.NewRequest(detach=True),
            grace=0.5,
            pacing=core.Pacing(rc_wait=0.2, find_wait=0.2, poll=0.01),
        )
        assert stubborn.wait(timeout=5) == -signal.SIGKILL
        assert result.notes[0].endswith("killed after 0.5 s")
    finally:
        if stubborn.poll() is None:
            stubborn.kill()
            stubborn.wait()


def test_adopt_refuses_a_reused_pid(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    arm_adopt(fake_claude, 2002, tmp_path)
    target = core.resolve_adoptable("ext", ctx.read())
    fake_claude.tools.gone(2002)
    with pytest.raises(CcError, match="not the process read earlier"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)


def test_adopt_refusals(ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    arm_adopt(fake_claude, 2002, gone)
    reg = ctx.read()
    target = core.resolve_adoptable("ext", reg)
    with pytest.raises(CcError, match=f"its directory {gone} is gone"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    with pytest.raises(CcError, match="no interactive session 'nobody'"):
        core.resolve_adoptable("nobody", reg)
    fake_claude.agents([*LIVE, interactive(2002, name="demo", cwd=str(tmp_path))])
    reg = ctx.read()
    with pytest.raises(CcError, match="already a background session"):
        core.resolve_adoptable("0a0a0a0a", reg)
    with pytest.raises(CcError, match=r"'demo' names 2 interactive sessions"):
        core.resolve_adoptable("demo", reg)
    fake_claude.agents([{**interactive(2002, cwd=str(tmp_path)), "sessionId": ""}])
    with pytest.raises(CcError, match="has no session id"):
        core.adopt_session(
            ctx, core.resolve_adoptable("ext", ctx.read()), core.NewRequest(), pacing=FAST
        )


def test_adopt_targets_skip_pids_that_are_gone(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(LIVE)
    fake_claude.tools.gone(2003)
    pids = {t.session.pid for t in core.adopt_targets(ctx.read())}
    assert pids == {2001, 2002}


def test_drain_writes_the_manifest_first_then_adopts_and_retries(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, victim: subprocess.Popen[bytes]
) -> None:
    busy_pid = 2003
    fake_claude.tools.ps_table(
        f"    1     0 /sbin/launchd\n  501     1 -zsh\n {victim.pid}   501 claude\n"
        f"  502     1 -zsh\n {busy_pid}   502 claude\n 2001     1 claude\n"
    )
    fake_claude.tools.tmux_server(
        "default", f"501\tdeck\t0.0\t{tmp_path}\n502\tother\t0.0\t{tmp_path}\n"
    )
    busy = {
        **interactive(busy_pid, name="busy-ext", status="busy", cwd=str(tmp_path)),
        "sessionId": "00000000-0000-4000-8000-000000000202",
    }
    outside = {
        **interactive(2001, name="vscode-one", cwd=str(tmp_path)),
        "sessionId": "00000000-0000-4000-8000-000000000203",
    }
    fake_claude.agents([interactive(victim.pid, cwd=str(tmp_path)), busy, outside])
    fake_claude.agents(
        [interactive(victim.pid, cwd=str(tmp_path)), busy, outside],
        include_all=True,
        before_start=True,
    )
    fake_claude.tools.lstart(busy_pid)
    fake_claude.tools.lstart(2001)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    fake_claude.agents(
        [bg_record("ext", sessionId="00000000-0000-4000-8000-000000000201", cwd=str(tmp_path))],
        include_all=True,
    )
    manifest = tmp_path / "state" / "drain.json"
    entries = core.drain_legacy(ctx, manifest, pacing=FAST)
    assert [e["name"] for e in entries] == ["ext", "busy-ext"]  # vscode-one is not in a pane
    assert entries[0]["result"] == f"adopted {ID} (RC connected)"
    assert entries[1]["result"] == "skipped: busy"
    assert json.loads(manifest.read_text()) == entries
    assert victim.wait(timeout=5) == -signal.SIGTERM
    # Retry: the busy one is gone from the panes now; nothing else is touched.
    fake_claude.agents([outside])
    again = core.drain_legacy(ctx, manifest, retry=True, pacing=FAST)
    assert str(again[0]["result"]).startswith("adopted")
    assert again[1]["result"] == "skipped: no longer in a legacy pane"


def test_drain_records_an_adopt_error(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    gone = tmp_path / "gone"
    arm_adopt(fake_claude, 2002, gone)
    manifest = tmp_path / "drain.json"
    [entry] = core.drain_legacy(ctx, manifest, pacing=FAST)
    assert str(entry["result"]).startswith("error: cannot adopt ext")
    assert json.loads(manifest.read_text())[0]["result"] == entry["result"]


# --- doctor ---------------------------------------------------------------------------------------


def test_doctor_reports_each_check(ctx: core.Context, fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(LIVE)
    fake_claude.agents(ALL, include_all=True)
    fake_claude.set("other", stdout="0.0.0-fake (Claude Code)\n")
    fake_claude.tools.tmux_server("default", (FIXTURES / "tmux_default.txt").read_text())
    fake_claude.tools.tmux_server("hung")
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text(
        '[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n'
        '[[keepalive]]\nkey = "x"\nname = "nobody"\npermission = "settings"\n'
    )
    bound = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    keepalive.bind(
        bound.paths, "k", core.resolve("demo", core.read_sessions(bound, include_all=False))
    )
    report = core.doctor(bound)
    text = "\n".join(report.lines)
    assert "ccs: " in text
    assert "claude: 0.0.0-fake (Claude Code)" in text
    assert "daemon: running (pid 310)" in text
    assert "source tmux:hung: cannot read" in text
    assert "unknown status values seen: dreaming, kind=cloud, no status" in text
    assert (
        "keepalive k: 0a0a0a0a idle, pinned=NO, saved flags lack --remote-control --permission-mode"
        in text
    )
    assert "keepalive x: not bound to a session yet" in text
    assert "supervisor: never ran (no state file)" in text
    assert "legacy tmux: 1 Claude session(s) left in panes" in text
    assert "claude jobs: not present" in text
    assert any(line.startswith("cc on PATH: ") for line in report.lines)
    problems = "\n".join(report.problems)
    assert "tmux:hung" in problems
    assert "keepalive k" in problems
    assert "legacy tmux" in problems


def test_doctor_clean(
    ctx: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    fake_claude.tools.ps_args("  1 /sbin/launchd\n")
    fake_claude.tools.remove("ps")
    monkeypatch.setattr(
        registry.process_tree, "read_process_table", lambda: registry.process_tree.parse_ps("")
    )
    (fake_claude.bin_dir / "ps").write_text("#!/bin/sh\necho '  1 /sbin/launchd'\n")
    (fake_claude.bin_dir / "ps").chmod(0o755)
    jobs_dir = home / ".claude" / "jobs" / ID
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "state.json").write_text(
        json.dumps({"respawnFlags": ["--remote-control", "demo", "--permission-mode", "plan"]})
    )
    (home / ".claude" / "jobs" / "pins.json").write_text(json.dumps([ID]))
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    bound = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    keepalive.bind(
        bound.paths, "k", core.resolve("demo", core.read_sessions(bound, include_all=False))
    )
    bound.paths.log_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    (bound.paths.log_dir / "supervise-state.json").write_text(
        json.dumps({"at": time.time(), "decisions": {"k": {"action": "ok", "reason": "connected"}}})
    )
    report = core.doctor(bound)
    assert report.problems == (), report.lines
    assert any(
        line.startswith("supervisor: last tick ") and line.endswith("s ago (k=ok)")
        for line in report.lines
    )
    assert "daemon: not running" in "\n".join(report.lines)
    assert "keepalive k: 0a0a0a0a idle, pinned=yes" in "\n".join(report.lines)


def test_doctor_without_claude_or_ps(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.set("other", rc=0, sleep=0)
    fake_claude.tools.remove("ps")
    report = core.doctor(core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir))
    text = "\n".join(report.lines)
    assert "daemon: cannot read: no `ps` on PATH" in text
    assert "source process table: cannot read" in text
    assert len(report.problems) >= 2


# --- doctor: phone links (https://github.com/Richard-Lynch/agent-sessions/issues/204) -------------

RC = ("--remote-control", "demo")
ABSENT = object()  # no `bridgeSessionId` field in the process file


def _stamp(seconds_ago: float) -> str:
    return time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(time.time() - seconds_ago))


def _process(
    bridge: object = ABSENT,
    *,
    age: float | None = 3600,
    sid: str | None = None,
    millis: float | str | None = "same",
) -> dict[str, object]:
    """A process file: `age` seconds since it started (None: no `procStart`), `millis` its own
    `startedAt` in ms (default: the same moment; None: missing).
    """
    data: dict[str, object] = {"pid": 0, "sessionId": sid or ""}
    if age is not None:
        data["procStart"] = _stamp(age)
    if millis == "same":
        millis = (time.time() - (age or 0)) * 1000
    if isinstance(millis, float):
        data["startedAt"] = int(millis)
    if bridge is not ABSENT:
        data["bridgeSessionId"] = bridge
    return data


def _old_millis() -> float:
    """A `startedAt` an hour old, so a row's only reason for silence is the one it names."""
    return (time.time() - 3600) * 1000


class Running:
    """Running background sessions, each with saved flags and a process file."""

    def __init__(self, fake: FakeClaude, home: Path) -> None:
        self.fake, self.home = fake, home
        self.records: list[dict[str, object]] = []

    def add(
        self,
        n: int,
        process: Callable[[], dict[str, object] | str | None] | dict[str, object] | str | None,
        *,
        flags: tuple[str, ...] | str = RC,
    ) -> None:
        """Session `n`: `process` its file (str: damaged; None: none), `flags` its saved ones."""
        sid, job = f"sid-{n}", f"{n:08x}"
        self.records.append(bg_record(f"s{n}", id=job, sessionId=sid, pid=2000 + n))
        folder = self.home / ".claude" / "jobs" / job
        folder.mkdir(parents=True, exist_ok=True)
        text = flags if isinstance(flags, str) else json.dumps({"respawnFlags": list(flags)})
        (folder / "state.json").write_text(text)
        if callable(process):
            process = process()  # made now: its start is measured from the test, not collection
        if process is not None:
            path = self.home / ".claude" / "sessions" / f"{2000 + n}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(process, dict):
                process = json.dumps(
                    {**process, "pid": 2000 + n, "sessionId": process["sessionId"] or sid}
                )
            path.write_text(process)

    def lines(self, *, list_ok: bool = True) -> list[str]:
        listing: list[dict[str, object]] | str = self.records if list_ok else "not json"
        self.fake.agents(listing)
        self.fake.agents(listing, include_all=True)
        ctx = core.Context.load(self.home, tmux_dir=self.fake.tools.tmux_dir)
        report = core.doctor(ctx)
        found = [line for line in report.lines if line.startswith("phone links")]
        assert all(line in report.problems for line in found)
        return found


@pytest.fixture
def running(fake_claude: FakeClaude, home: Path) -> Running:
    return Running(fake_claude, home)


def test_doctor_says_when_no_session_records_a_phone_link(running: Running) -> None:
    running.add(1, _process())
    running.add(2, _process(None))  # Remote Control turned off: not counted
    running.add(3, _process(), flags=("--permission-mode", "plan"))  # never had it: not counted
    [line] = running.lines()
    assert line.startswith("phone links: Remote Control is on for 1 running session(s) but")


def test_doctor_says_nothing_when_one_session_has_a_link(running: Running) -> None:
    running.add(1, _process())
    running.add(2, _process("session_abc"))
    assert running.lines() == []


def test_doctor_says_nothing_when_every_field_is_null(running: Running) -> None:
    running.add(1, _process(None))
    running.add(2, _process(None))
    assert running.lines() == []


def test_doctor_says_nothing_when_there_are_no_remote_control_sessions(running: Running) -> None:
    running.add(1, _process(), flags=("--permission-mode", "plan"))
    assert running.lines() == []


@pytest.mark.parametrize(
    ("what", "process", "flags"),
    [
        ("damaged process file", "{not json", RC),
        ("no process file", None, RC),
        ("no start time", lambda: _process(age=None, millis=_old_millis()), RC),
        ("no startedAt in the file", lambda: _process(millis=None), RC),
        (
            "startedAt in the future",
            lambda: _process(millis=(time.time() + 3600) * 1000),
            RC,
        ),
        (
            "procStart in the future",
            lambda: _process(age=-3600, millis=_old_millis()),
            RC,
        ),
        ("a link that is not one", lambda: _process("nonsense"), RC),
        ("another session's file (a reused pid)", lambda: _process(sid="other"), RC),
        ("too young, though its job started long ago", lambda: _process(age=5), RC),
        ("unreadable saved flags", _process, "{not json"),
    ],
)
def test_doctor_says_nothing_when_a_session_cannot_be_judged(
    running: Running,
    what: str,
    process: dict[str, object] | str | None,
    flags: tuple[str, ...] | str,
) -> None:
    """Session 1 would be reported; session 2 cannot be judged, so nothing is claimed."""
    running.add(1, _process())
    running.add(2, process, flags=flags)
    assert running.lines() == [], what


def test_doctor_says_nothing_when_the_session_list_cannot_be_read(running: Running) -> None:
    running.add(1, _process())
    assert running.lines(list_ok=False) == []


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> Generator[Callable[[str], None]]:
    def switch(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield switch
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("later", ["Etc/GMT-1", "Etc/GMT+1"], ids=["east", "west"])
def test_doctor_is_not_fooled_by_a_change_of_time_zone(
    running: Running, zone: Callable[[str], None], later: str
) -> None:
    """A process started 5 seconds ago, then the zone changes by an hour either way: still young.

    `procStart` has no zone, so the new zone puts it an hour back or forward; the file's own
    `startedAt` does not move, and a process counts as old only if both say so.
    """
    zone("UTC")
    running.add(1, _process())  # old in either zone
    running.add(2, _process(age=5))  # young: only its `startedAt` still says so after the change
    zone(later)
    assert running.lines() == []


@pytest.mark.parametrize("later", ["Etc/GMT-1", "Etc/GMT+1"], ids=["east", "west"])
def test_doctor_still_reports_an_old_process_after_a_change_of_zone(
    running: Running, zone: Callable[[str], None], later: str
) -> None:
    zone("UTC")
    running.add(1, _process(age=7 * 3600))
    zone(later)
    assert len(running.lines()) == 1
