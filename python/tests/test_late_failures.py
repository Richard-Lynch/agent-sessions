"""https://github.com/Richard-Lynch/agent-sessions/issues/204: a failure after the start is a note.

Once ccs knows a session started, a step that fails afterwards (reading claude's list, the debug
file or the phone link, recording it, the audit event, the keepalive binding) never turns the
result into a failure: a caller told "failed" starts the same work a second time. A session that
did not start is still an error, and a move run by a session on itself is refused before it stops.
"""

import os
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, sessions
from agent_sessions.claude.debug_log import Bridge
from agent_sessions.config import Account
from agent_sessions.errors import CcError, ClaudeFailedError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, FAST, ID, arm, record, slow_start
from tests.test_keepalive_flags import MISSING, PACE, Setup, keepalive_session
from tests.test_mcp import call, fast
from tests.test_move import live_bg, managed
from tests.test_tmux_backend import PACE as TMUX_PACE
from tests.test_tmux_backend import UUID, agents, pane_pid, start

__all__ = ["agents", "fast", "keepalive_session"]
pytestmark = pytest.mark.usefixtures("trusted_tmp")

NEW = ["new", "-d", "--name", "t1"]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def unreadable(*_args: object, **_kwargs: object) -> object:
    msg = "claude agents --json exited 1: daemon says no"
    raise SourceUnreadableError(msg)


def request(work: Path) -> core.NewRequest:
    return core.NewRequest(dir=str(work), name="t1", detach=True)


# --- item 3: new --------------------------------------------------------------------------------


def test_new_listing_that_fails_during_the_finish_is_a_started_session(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_start(fake_claude, None)  # started, with no process yet: the finish lists it again
    monkeypatch.setattr(core, "_listed_again", unreadable)
    result = core.new_session(ctx, request(work), FAST)
    assert result.outcome == core.STARTING
    assert (result.session.id, result.attach) == (ID, None)
    assert any("could not check Remote Control: claude agents" in n for n in result.notes)
    assert any("do not start it again" in n for n in result.notes)
    assert core.started_by_cc(ctx.paths, result.session)


@pytest.mark.parametrize("failing", ["read_bridge", "phone_link"])
@pytest.mark.parametrize("error", [SourceUnreadableError("cannot read: x"), OSError("disk")])
def test_new_remote_control_that_cannot_be_read_is_a_note(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    error: Exception,
) -> None:
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(core, failing, fail)
    result = core.new_session(ctx, request(work), FAST)
    assert result.outcome == "RC pending"
    assert (result.session.id, result.link) == (ID, None)
    assert f"could not check Remote Control: {error}" in result.notes[-1]
    assert "HAS started, so do not start it again" in result.notes[-1]


def test_new_remote_control_read_that_comes_back_is_connected(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)
    real = core.read_bridge
    calls: list[int] = []

    def flaky(path: Path, since: float = 0.0) -> Bridge | None:
        calls.append(1)
        if len(calls) == 1:
            msg = "cannot read: once"
            raise SourceUnreadableError(msg)
        return real(path, since)

    monkeypatch.setattr(core, "read_bridge", flaky)
    assert core.new_session(ctx, request(work), FAST).outcome == "RC connected"


def test_new_that_cannot_record_the_session_says_it_runs(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "sessions.json is locked"
        raise CcError(msg)

    monkeypatch.setattr(core, "_record_launch", fail)
    result = core.new_session(ctx, request(work), FAST)
    assert result.session.id == ID
    (note,) = [n for n in result.notes if "could not record it" in n]
    assert "sessions.json is locked" in note
    assert f"`claude stop {ID}` stops it" in note


def test_new_that_cannot_list_after_claude_printed_its_id_says_exactly_that(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)
    real = core.read_account_sessions

    def after_start(
        ctx: core.Context, account: Account | None, *, include_all: bool
    ) -> list[core.Session]:
        if (fake_claude.root / "bg.started").exists():
            msg = "claude agents --json exited 1: daemon says no"
            raise SourceUnreadableError(msg)
        return real(ctx, account, include_all=include_all)

    monkeypatch.setattr(core, "read_account_sessions", after_start)
    with pytest.raises(CcError, match=rf"started session {ID}, but cc cannot read") as seen:
        core.new_session(ctx, request(work), FAST)
    assert f"look for {ID} in `ccs ls`" in str(seen.value)
    assert "do not start it again" in str(seen.value)
    assert "failed" not in str(seen.value)


def test_a_session_that_never_started_is_still_a_failure_over_the_cli(
    fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", rc=1, stderr="Workspace not trusted. Run `claude` in it once.")
    result = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert result.exit_code == 1
    assert "error: " in result.output


def test_a_session_that_never_started_is_still_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", rc=1, stderr="no")
    with pytest.raises(ClaudeFailedError):
        core.new_session(ctx, request(work), FAST)


def test_a_session_that_ended_as_it_started_is_still_a_failure_after_the_wait(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n")
    fake_claude.agents([record("t1", state="failed", pid=None, status=None)], include_all=True)
    fake_claude.logs(ID, "Error: no API key\n")
    with pytest.raises(CcError, match="failed right after starting"):
        core.new_session(ctx, request(work), FAST)


def test_new_note_over_the_cli_and_mcp_is_a_success_that_says_started(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del ctx, fast
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> object:
        msg = "cannot read: the debug file"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core, "read_bridge", fail)
    cli_result = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert cli_result.exit_code == 0, cli_result.output
    assert "could not check Remote Control: cannot read: the debug file" in cli_result.output
    assert f"RC pending: t1 ({ID})" in cli_result.output

    arm(fake_claude)
    data = call("new_session", directory=str(work), name="t1", trust=True)
    assert isinstance(data, dict)
    assert data["started"] is True
    assert data["outcome"] == "RC pending"
    notes = data["notes"]
    assert isinstance(notes, list)
    assert any("do not start it again" in n for n in notes)


# --- item 3: resume, restart, move --------------------------------------------------------------


def test_resume_whose_audit_event_cannot_be_written_is_a_started_session(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    fake_claude.agents([record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "events file is locked"
        raise CcError(msg)

    monkeypatch.setattr(core, "lifecycle_event", fail)
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert result.session.id == ID
    assert any("events file is locked" in n and "do not resume it again" in n for n in result.notes)


def test_restart_fresh_whose_keepalive_binding_fails_is_a_started_session(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "cannot read: keepalive.json is not JSON"
        raise CcError(msg)

    monkeypatch.setattr(core.keepalive, "bind", fail)
    result = core.restart_session(ctx, "demo", fresh=True, pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert result.session.id == ID
    (note,) = [n for n in result.notes if "could not bind it" in n]
    assert "keepalive.json is not JSON" in note
    assert "Do not restart it again" in note


def test_restart_applying_an_entry_with_a_binding_that_fails_is_a_started_session(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    monkeypatch.setattr(core.keepalive, "bind", lambda *_a, **_k: unreadable())
    result = core.restart_session(ctx, "demo", pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert any("could not bind it to keepalive entry 'k'" in n for n in result.notes)


def test_move_whose_phone_link_cannot_be_read_is_a_started_session(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    monkeypatch.setattr(core, "phone_link", unreadable)
    result = core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE)
    assert result.session.session_id == UUID
    assert result.outcome == "RC pending"
    assert "could not check Remote Control" in result.notes[-1]
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_crew_spawn_note_is_carried_with_the_child(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finish of a launch that holds a lifecycle lock is the same `_finish`."""
    arm(fake_claude)
    monkeypatch.setattr(core, "phone_link", unreadable)
    result = core.new_session_held(ctx, replace(request(work), name="t1"), FAST)
    assert result.session.id == ID
    assert "HAS started" in result.notes[-1]


# --- item 4: move from inside the session -------------------------------------------------------


def inside(fake: FakeClaude, pid: int, *, other: int | None = None) -> None:
    """A process table where this ccs descends from the claude `pid`."""
    parent = other if other is not None else pid
    extra = f" {other}     1 claude\n" if other is not None else ""
    fake.tools.ps_table(
        f"    1     0 launchd\n {pid}     1 claude\n{extra} {os.getpid()}  {parent} zsh\n"
    )


def test_a_bg_session_cannot_move_itself(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001)
    with pytest.raises(CcError, match="this ccs runs inside t1"):
        core.move_session(ctx, "t1", "tmux", force=True, pacing=TMUX_PACE)
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_tmux_session_cannot_move_itself(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    pid = pane_pid(fake_claude)
    inside(fake_claude, pid)
    with pytest.raises(CcError, match="this ccs runs inside t1"):
        core.move_session(ctx, "t1", "bg", force=True, pacing=TMUX_PACE)
    assert pane_pid(fake_claude) == pid
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_mcp_move_of_the_callers_own_session_is_refused(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001)
    with pytest.raises(ToolError, match="this ccs runs inside t1"):
        call("move_session", session="t1", to="tmux")
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_session_can_move_a_different_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001, other=2002)  # this ccs runs in 2002, not in t1
    result = core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE)
    assert result.session.session_id == UUID
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_the_owners_own_terminal_can_move_a_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    fake_claude.tools.ps_table(
        f"    1     0 launchd\n 1001     1 claude\n 500     1 Terminal\n {os.getpid()}   500 zsh\n"
    )
    assert core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE).session.session_id == UUID
