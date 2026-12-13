"""Issue #13 PR 3: `move` between backends: stop on one, start it on the other."""

import io
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, mcp_server, picker_keys, sessions
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, ID, record
from tests.test_tmux_backend import PACE, UUID, agents, capture_of, claude_call, start

__all__ = ["agents"]  # the fixture, from test_tmux_backend
pytestmark = pytest.mark.usefixtures("trusted_tmp")

OPTIONS = ("--permission-mode", "plan", "--add-dir", "/x")


def live_bg(fake: FakeClaude, work: Path) -> None:
    """A managed bg session `t1` (uuid UUID, job ID) running in `work`, with recorded options."""
    fake.tools.lstart(1001)  # the fake ps vouches for the job's pid
    rec = record("t1", sessionId=UUID, cwd=str(work))
    fake.agents([rec])
    fake.agents([rec], include_all=True)
    (fake.root / "screens" / f"{UUID}.txt").write_text(capture_of("real_idle"))


def managed(ctx: core.Context, work: Path, backend: str = "bg") -> None:
    sessions.commit(ctx.paths, UUID, sessions.Record(backend, str(work), "t1", argv=OPTIONS))


def test_bg_to_tmux_keeps_the_conversation_name_folder_and_options(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    result = core.move_session(ctx, "t1", "tmux", pacing=PACE)
    assert ["stop", ID] in fake_claude.argvs()
    assert result.session.session_id == UUID
    assert result.session.kind == "interactive"
    argv, _ = claude_call(fake_claude, "--resume")
    assert argv[:2] == ["--resume", UUID]
    assert argv[argv.index("--name") + 1] == "t1"
    assert list(OPTIONS) == argv[-4:]
    moved = sessions.read(ctx.paths)[UUID]
    assert (moved.backend, moved.dir, moved.argv) == ("tmux", str(agents), OPTIONS)
    assert core.observe(ctx, UUID).where is core.Where.TMUX


def test_tmux_to_bg_resumes_with_the_recorded_options(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    sessions.update(ctx.paths, UUID, lambda r: None if r is None else core.replace(r, argv=OPTIONS))
    fake_claude.agents([], include_all=True, before_start=True)
    fake_claude.agents([record("t1", sessionId=UUID, cwd=str(agents))], include_all=True)
    fake_claude.tools.lstart(1001)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.move_session(ctx, "t1", "bg", pacing=PACE)
    assert result.session.id == ID
    assert result.session.session_id == UUID
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[:3] == ["--bg", "--resume", UUID]  # no job yet: the flags, never bare
    assert bg[-4:] == list(OPTIONS)
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_session_already_there_is_left_alone(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    result = core.move_session(ctx, "t1", "bg", pacing=PACE)
    assert result.outcome == "already running"
    assert not any(a[0] == "stop" for a in fake_claude.argvs())


def test_refusals_leave_it_running_where_it_was(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    with pytest.raises(CcError, match="not a session cc manages"):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    managed(ctx, agents)
    with pytest.raises(CcError, match="--to must be one of"):
        core.move_session(ctx, "t1", "screen", pacing=PACE)
    busy = record("t1", sessionId=UUID, cwd=str(agents), status="busy", state="working")
    fake_claude.agents([busy], include_all=True)
    with pytest.raises(CcError, match="mid-turn"):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    live_bg(fake_claude, agents)
    fake_claude.tools.remove("tmux")
    with pytest.raises(CcError, match="no tmux on PATH"):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    keepalive.bind(ctx.paths, "k1", core.read_sessions(ctx, include_all=False)[0])
    with pytest.raises(CcError, match="keepalive session: it always runs on bg"):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_stop_that_fails_puts_the_backend_back(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)

    def refused(*_a: object, **_k: object) -> str:
        msg = "cannot verify it stopped"
        raise core.NotConfirmedError(msg)

    monkeypatch.setattr(core, "stop_held", refused)
    with pytest.raises(core.NotConfirmedError):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_an_interrupted_move_converges_with_a_plain_resume(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    real = core._resume_held

    def killed(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt  # ccs dies between the stop and the start

    monkeypatch.setattr(core, "_resume_held", killed)
    with pytest.raises(KeyboardInterrupt):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    # The honest state: stopped, and it resumes on tmux.
    assert core.observe(ctx, UUID).where is core.Where.STOPPED
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"
    monkeypatch.setattr(core, "_resume_held", real)
    result = core.resume_session(ctx, "t1", detach=True, pacing=PACE)
    assert result.session.session_id == UUID
    assert core.observe(ctx, UUID).where is core.Where.TMUX


def test_a_move_waits_for_the_conversations_lock(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    lock = vars(keepalive.session_lock)["__wrapped__"]
    monkeypatch.setattr(lock, "__kwdefaults__", {"wait": 0.1})
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with keepalive.session_lock(ctx.paths, UUID):
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    try:
        with pytest.raises(CcError, match="is locked"):
            core.move_session(ctx, "t1", "tmux", pacing=PACE)
    finally:
        release.set()
        holder.join()
    assert not any(a[0] == "stop" for a in fake_claude.argvs())


def test_resume_onto_the_other_backend_repoints_a_stopped_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    with pytest.raises(CcError, match=r"is running .bg.; `ccs move t1 --to tmux`"):
        core.resume_session(ctx, "t1", detach=True, pacing=PACE, backend="tmux")
    core.stop_session(ctx, "t1", pacing=PACE)
    result = core.resume_session(ctx, "t1", detach=True, pacing=PACE, backend="tmux")
    assert result.session.kind == "interactive"
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_failed_tmux_resume_preserves_stop_evidence(ctx, fake_claude, agents, monkeypatch):
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    core.stop_session(ctx, "t1", pacing=PACE)
    (fake_claude.root / "stopped.json").unlink()
    fake_claude.agents(
        [record("t1", sessionId=UUID, cwd=str(agents), state="blocked", pid=None, status=None)],
        include_all=True,
    )

    def fail(*args, **kwargs):
        msg = "pane start failed"
        raise CcError(msg)

    monkeypatch.setattr(core.tmux.Server, "start", fail)
    with pytest.raises(CcError, match="pane start failed"):
        core.resume_session(ctx, "t1", detach=True, pacing=PACE, backend="tmux")
    assert sessions.read(ctx.paths)[UUID].stopped_job == ID
    assert core.crew_tree(ctx, UUID)[0]["state"] == "stopped"


def test_mcp_cli_and_the_picker_key_move_it(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    data = mcp_server.move_session("t1", "tmux")
    assert (data["backend"], data["session_id"]) == ("tmux", UUID)
    out = CliRunner().invoke(cli.app, ["tmux", "t1"])
    assert out.exit_code == 0, out.output
    assert "already running" in out.output

    asked: list[str] = []

    def no(question: str) -> bool:
        asked.append(question)
        return False

    monkeypatch.setattr(picker_keys.Terminal, "confirm", lambda _self, q: no(q))
    term = picker_keys.Terminal(read=io.StringIO(), write=io.StringIO())
    session = core.read_sessions(ctx, include_all=False)[-1]
    assert picker_keys._move(ctx, session, term) is False
    assert asked == [f"move t1 ({UUID}) to bg?"]


def test_a_tmux_launch_writes_the_folders_trust_so_a_resume_still_finds_it(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    projects = core.json.loads((ctx.paths.home / ".claude.json").read_text())["projects"]
    assert projects[str(agents.resolve())]["hasTrustDialogAccepted"] is True
    del fake_claude


def test_a_fork_never_goes_to_tmux_and_an_unsure_state_never_repoints(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    with pytest.raises(CcError, match="cannot be combined"):
        core.resume_session(
            ctx, "t1", detach=True, fork=core.NewRequest(), pacing=PACE, backend="tmux"
        )

    def unsure(*_a: object, **_k: object) -> core.Observed:
        return core.Observed(UUID, core.Where.UNKNOWN, why="sub1 did not answer")

    monkeypatch.setattr(core, "observe", unsure)
    with pytest.raises(core.SourceUnreadableError, match="cannot tell"):
        core.resume_session(ctx, "t1", detach=True, pacing=PACE, backend="tmux")
    assert sessions.read(ctx.paths)[UUID].backend == "bg"
