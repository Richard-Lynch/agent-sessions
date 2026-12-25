"""https://github.com/code-is-magic/agent-sessions/issues/204: "cannot tell" is not a failure.

When claude printed a job id but ccs cannot confirm the session, the outcome is its own: exit 4
with `START UNKNOWN`, a result over MCP, no retry from ccs's own callers, and no second start
inside the grace. `start_outcome.decide` rules on every row of the table (the first half of this
file); the rest shows each surface (the second half).
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, sessions
from agent_sessions.claude import tmux
from agent_sessions.crew import identity
from agent_sessions.errors import CcError, StartUnknownError
from agent_sessions.start_outcome import Look, Outcome, decide
from tests.conftest import FakeClaude
from tests.test_core_new import FAST, ID, SID, arm, record
from tests.test_keepalive_flags import MISSING, PACE, Setup, keepalive_session
from tests.test_late_failures import bg_starts, daemon_down, transcript_only, work
from tests.test_mcp import call, fast
from tests.test_supervise import supervisor
from tests.test_tmux_backend import PACE as TMUX_PACE
from tests.test_tmux_backend import UUID, agents, start

__all__ = ["agents", "fast", "keepalive_session", "work"]
pytestmark = pytest.mark.usefixtures("trusted_tmp")

L = Look


# --- the table: one function decides ------------------------------------------------------------


ABSENT, ENDED = [L.ABSENT], [L.ENDED]


@dataclass(frozen=True)
class Case:
    """The facts of one row of the table (https://github.com/code-is-magic/agent-sessions/issues/204)."""

    row: int
    looks: list[Look]
    outcome: Outcome
    printed_id: bool = True
    resume: bool = False
    earlier_attempt: bool = False


CASES = [
    Case(1, [L.LIVE], Outcome.STARTED),
    Case(2, [L.ABSENT, L.NO_PROCESS], Outcome.STARTED_NOTED),
    Case(3, ENDED, Outcome.FAILED),
    Case(3, [L.ENDED, L.UNREADABLE], Outcome.FAILED),  # the last look
    Case(3, [L.ABSENT, L.ENDED], Outcome.FAILED),
    Case(3, [L.ENDED, L.ABSENT], Outcome.FAILED),  # at any look
    Case(3, [L.ENDED, L.LIVE], Outcome.STARTED),  # seen running beats an earlier failure
    Case(7, [L.LIVE], Outcome.STARTED, printed_id=False),  # found running by name or uuid
    Case(4, [L.ABSENT, L.ABSENT], Outcome.UNKNOWN),
    Case(4, [L.NO_PROCESS, L.ABSENT], Outcome.UNKNOWN),
    Case(5, [L.UNREADABLE, L.UNREADABLE], Outcome.UNKNOWN),
    Case(5, [L.ABSENT, L.UNREADABLE], Outcome.UNKNOWN),
    Case(6, [L.UNCHANGED], Outcome.UNKNOWN, resume=True),
    Case(7, ABSENT, Outcome.FAILED, printed_id=False),
    Case(7, [L.UNREADABLE], Outcome.FAILED, printed_id=False),
    Case(9, ABSENT, Outcome.UNKNOWN, printed_id=False, resume=True, earlier_attempt=True),
    Case(10, ABSENT, Outcome.FAILED, printed_id=False, resume=True),  # nothing to honour: it goes
]


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"row{c.row}-{c.looks}")
def test_decide(case: Case) -> None:
    got = decide(
        printed_id=case.printed_id,
        looks=case.looks,
        resume=case.resume,
        earlier_attempt=case.earlier_attempt,
    )
    assert got is case.outcome


def test_an_earlier_attempt_never_blocks_a_new_conversation() -> None:
    assert decide(printed_id=False, looks=ABSENT, resume=False, earlier_attempt=True) is (
        Outcome.FAILED
    )


def test_a_start_that_is_live_or_ended_beats_an_earlier_attempt() -> None:
    assert decide(printed_id=True, looks=[L.LIVE], resume=True, earlier_attempt=True) is (
        Outcome.STARTED
    )
    assert decide(printed_id=True, looks=ENDED, resume=True, earlier_attempt=True) is (
        Outcome.FAILED
    )


# --- row 4 and 5: new ---------------------------------------------------------------------------

NEW = ["new", "-d", "--name", "t1"]


def test_row_4_nothing_listed_is_exit_4_over_the_cli_and_a_result_over_mcp(
    fake_claude: FakeClaude, work: Path, fast: None
) -> None:
    del fast
    arm(fake_claude)
    fake_claude.agents([], include_all=True)
    out = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert out.exit_code == cli.EXIT_START_UNKNOWN == 4, out.output
    assert out.output.startswith("START UNKNOWN:")
    assert f"no session {ID} is listed" in out.output
    assert f"look for {ID} in `ccs ls`" in out.output
    assert "do not start it again yet" in out.output
    data = call("new_session", directory=str(work), name="t1", trust=True)
    assert isinstance(data, dict)
    assert data["start_unknown"] is True
    assert data["started"] is None
    assert data["do_not_start_again"] is True
    assert "list_sessions" in str(data["next"])


def test_row_7_no_id_printed_is_a_failure_with_exit_1(
    fake_claude: FakeClaude, work: Path, fast: None
) -> None:
    del fast
    arm(fake_claude)
    fake_claude.set("bg", stdout="hello\n")
    fake_claude.agents([], include_all=True)
    out = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert out.exit_code == 1, out.output
    assert "START UNKNOWN" not in out.output
    with pytest.raises(ToolError, match="no session"):
        call("new_session", directory=str(work), name="t1", trust=True)


# --- rows 6, 8, 9, 10: resume -------------------------------------------------------------------


def resume(*, detach: bool = True) -> object:
    return CliRunner().invoke(cli.app, ["resume", *(["-d"] if detach else []), SID])


def test_row_6_the_old_stopped_job_still_listed_unchanged_is_exit_4(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    old = record("t1", sessionId=SID, cwd=str(tmp_path), state="stopped", pid=None, status=None)
    fake_claude.agents([old], include_all=True, before_start=True)
    fake_claude.agents([old], include_all=True)
    out = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert out.exit_code == 4, out.output
    assert "claude still lists the old job as it was" in out.output
    with pytest.raises(StartUnknownError, match="earlier start"):  # row 9, the old job listed
        core.resume_session(ctx, SID, detach=True, pacing=FAST)
    assert len(bg_starts(fake_claude)) == 1


def test_rows_9_and_10_a_retry_inside_the_grace_starts_nothing_and_after_it_starts(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    first = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert first.exit_code == 4, first.output
    assert len(bg_starts(fake_claude)) == 1
    record_now = sessions.read(ctx.paths)[SID]
    assert record_now.starting_since  # the attempt is recorded, for the retry to find

    again = CliRunner().invoke(cli.app, ["resume", "-d", SID])  # row 9
    assert again.exit_code == 4, again.output
    assert again.output.startswith("START UNKNOWN:")
    assert "earlier start" in again.output
    assert len(bg_starts(fake_claude)) == 1  # no second session
    data = call("resume_session", session=SID, trust=True)
    assert isinstance(data, dict)
    assert data["start_unknown"] is True
    assert len(bg_starts(fake_claude)) == 1

    past = time.time() - core.START_GRACE - 30  # row 10: the grace has passed
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(past))
    sessions.update(
        ctx.paths,
        SID,
        lambda r: None if r is None else sessions.replace(r, starting_since=stamp),
    )
    later = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert later.exit_code == 4, later.output  # still unconfirmed, but it did start a new one
    assert len(bg_starts(fake_claude)) == 2


def test_row_8_a_record_that_cannot_be_saved_leaves_the_outcome_and_adds_a_line(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript_only(ctx, fake_claude, tmp_path)

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "sessions.json is locked"
        raise CcError(msg)

    monkeypatch.setattr(core, "_record_launch", fail)
    with pytest.raises(StartUnknownError) as seen:
        core.resume_session(ctx, SID, detach=True, pacing=FAST)
    message = str(seen.value)
    assert message.startswith("START UNKNOWN:")
    assert "Also: cc could not record this attempt (sessions.json is locked)." in message


def test_an_unrelated_error_keeps_its_own_type_and_exit_code(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    """A list that cannot be read before anything starts is refused (exit 2): nothing started."""
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    daemon_down(fake_claude)
    out = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert out.exit_code == cli.EXIT_UNREADABLE == 2, out.output
    assert "START UNKNOWN" not in out.output
    assert bg_starts(fake_claude) == []


# --- the callers inside ccs ---------------------------------------------------------------------


def unknown(*_args: object, **_kwargs: object) -> object:
    msg = "START UNKNOWN: test"
    raise StartUnknownError(msg)


def test_the_supervisor_waits_out_the_grace_and_binds_nothing_on_cannot_tell(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    (entry,) = ctx.config.keepalive
    before = keepalive.read_bindings(ctx.paths)
    monkeypatch.setattr(core, "resume_held", unknown)
    sup = supervisor(ctx)
    now = time.time()
    line = sup._resume(entry, None, now)
    assert "could not be confirmed" in line
    assert "failed" not in line
    assert sup.memory("k").next_restart_at >= now + core.START_GRACE
    assert keepalive.read_bindings(ctx.paths) == before


def test_a_fresh_start_the_supervisor_cannot_confirm_is_not_retried_inside_the_grace(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    (entry,) = ctx.config.keepalive
    monkeypatch.setattr(core, "new_session_held", unknown)
    sup = supervisor(ctx)
    line = sup._fresh(entry, None)
    assert "could not be confirmed" in line
    assert sup.memory("k").next_restart_at >= time.time() + core.START_GRACE - 5


def test_restart_keeps_cannot_tell_as_cannot_tell(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    monkeypatch.setattr(core, "_resume_held", unknown)
    with pytest.raises(StartUnknownError, match="START UNKNOWN"):
        core.restart_session(ctx, "demo", pacing=PACE)


def raises_unknown(fn: Callable[[], object]) -> None:
    with pytest.raises(StartUnknownError):
        fn()


def test_crew_spawn_keeps_cannot_tell_when_the_audit_cannot_be_written(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, work: Path
) -> None:
    """The audit failing too adds a line; it never turns "cannot tell" into a failure."""
    monkeypatch.setattr(core, "_crew_spawn", unknown)

    def failing(*_args: object, **_kwargs: object) -> None:
        msg = "events locked"
        raise CcError(msg)

    monkeypatch.setattr(core.events, "append", failing)
    who = identity.Caller(None, "cli", "env")
    raises_unknown(lambda: core.crew_spawn(ctx, who, core.CrewSpawnRequest("task", name="n")))


def test_move_keeps_cannot_tell_as_cannot_tell(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript_only(ctx, fake_claude, tmp_path)
    sessions.update(
        ctx.paths, SID, lambda _: sessions.Record(backend="tmux", dir=str(tmp_path), name="t1")
    )
    monkeypatch.setattr(core, "_resume_held", unknown)
    with pytest.raises(StartUnknownError, match="START UNKNOWN"):
        core.move_session(ctx, SID, "bg", pacing=FAST)


# --- F1: every state of the old job, inside the grace -------------------------------------------


@pytest.mark.parametrize("old", ["absent", "stopped", "failed", "dead", "no-process"])
@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_inside_the_grace_a_job_that_is_not_running_never_lets_a_second_start_through(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    fast: None,
    old: str,
    surface: str,
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    assert CliRunner().invoke(cli.app, ["resume", "-d", SID]).exit_code == 4
    assert len(bg_starts(fake_claude)) == 1
    states = {"stopped": "stopped", "failed": "failed", "dead": "dead", "no-process": "starting"}
    rows = (
        []
        if old == "absent"
        else [
            record("t1", sessionId=SID, cwd=str(tmp_path), state=states[old], pid=None, status=None)
        ]
    )
    fake_claude.agents(rows, include_all=True)
    if surface == "cli":
        out = CliRunner().invoke(cli.app, ["resume", "-d", SID])
        assert out.exit_code == 4, out.output
        assert out.output.startswith("START UNKNOWN:")
    else:
        data = call("resume_session", session=SID, trust=True)
        assert isinstance(data, dict)
        assert data["start_unknown"] is True
    assert len(bg_starts(fake_claude)) == 1


def test_a_running_session_inside_the_grace_is_already_running_not_unknown(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    assert CliRunner().invoke(cli.app, ["resume", "-d", SID]).exit_code == 4
    fake_claude.agents([record("t1", sessionId=SID, cwd=str(tmp_path))])
    fake_claude.agents([record("t1", sessionId=SID, cwd=str(tmp_path))], include_all=True)
    assert core.resume_session(ctx, SID, detach=True, pacing=FAST).outcome == "already running"
    assert len(bg_starts(fake_claude)) == 1


# --- F3: a failed audit write never changes the type --------------------------------------------


def audit_down(*_args: object, **_kwargs: object) -> object:
    msg = "events.jsonl is locked"
    raise CcError(msg)


def test_a_failed_audit_write_keeps_the_type_for_resume_crew_resume_and_crew_send(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript_only(ctx, fake_claude, tmp_path)
    monkeypatch.setattr(core, "lifecycle_event", audit_down)
    monkeypatch.setattr(core, "_resume_held", unknown)
    cli_caller = identity.Caller(None, "cli", "env")
    monkeypatch.setattr(core, "crew_target", lambda *_a: SID)
    for call_it in (
        lambda: core.resume_session(ctx, SID, detach=True, audit_by="x", pacing=FAST),
        lambda: core.crew_resume(ctx, cli_caller, SID),
        lambda: core.crew_send_resume(ctx, SID, "x", lambda: None),
    ):
        with pytest.raises(StartUnknownError, match="additionally, audit persistence failed"):
            call_it()


def test_a_failed_audit_write_keeps_the_type_in_the_finish_step_too(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript_only(ctx, fake_claude, tmp_path)
    monkeypatch.setattr(core, "lifecycle_event", audit_down)
    monkeypatch.setattr(core, "_resume_finish", unknown)
    with pytest.raises(StartUnknownError, match="additionally, audit persistence failed"):
        core.crew_send_resume(ctx, SID, "x", lambda: None)


# --- mailbox retries ----------------------------------------------------------------------------


def test_a_mailbox_resume_that_cannot_tell_stays_pending_and_starts_nothing_twice(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    """`crew_send_resume` is what the mailbox calls, now and on every retry."""
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    with pytest.raises(StartUnknownError):
        core.crew_send_resume(ctx, SID, "x", lambda: None)
    assert len(bg_starts(fake_claude)) == 1
    with pytest.raises(StartUnknownError, match="earlier start"):  # the retry, inside the grace
        core.crew_send_resume(ctx, SID, "x", lambda: None)
    assert len(bg_starts(fake_claude)) == 1


def test_the_mailbox_keeps_a_message_pending_on_cannot_tell(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_sessions.crew import mailbox  # ruff: ignore[import-outside-top-level] only this test needs it

    monkeypatch.setattr(mailbox, "_resume", unknown)
    monkeypatch.setattr(mailbox, "_stopped", lambda *_a: True)
    monkeypatch.setattr(mailbox, "_status", lambda *_a: None)
    status, detail = mailbox._finish_delivery(ctx, SID, {"id": "m1"}, "resume", stopped=True)
    assert status == "pending"
    assert detail.startswith("resume refused: could not be confirmed: START UNKNOWN")


# --- F2: tmux, once the pane exists ---------------------------------------------------------------


def list_fails_after_the_pane_starts(
    fake: FakeClaude, monkeypatch: pytest.MonkeyPatch, *, once: bool
) -> Callable[..., str]:
    """From the moment the pane exists, `claude agents` exits 1: for one call, or throughout."""
    real = tmux.Server.start

    def start_then_down(self: tmux.Server, *args: object, **kwargs: object) -> str:
        pane = real(self, *args, **kwargs)  # pyrefly: ignore[bad-argument-type] passes through
        spec = {"rc": 1, "stderr": "daemon says no"}
        if once:
            counter = next(fake.root.rglob("agents.calls"), None)
            n = int(counter.read_text().strip() or "0") if counter else 0
            fake.set(f"agents_cmd.{n + 1}", **spec)
        else:
            fake.set("agents_cmd", **spec)
            fake.set("agents_all_cmd", **spec)
        return pane

    monkeypatch.setattr(tmux.Server, "start", start_then_down)
    return real


def test_new_on_tmux_whose_list_fails_once_is_started(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=True)
    assert start(ctx, agents).session.session_id == UUID


def test_new_on_tmux_whose_list_fails_throughout_is_cannot_tell(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    with pytest.raises(StartUnknownError, match="START UNKNOWN") as seen:
        start(ctx, agents)
    assert "daemon says no" in str(seen.value)
    assert UUID in sessions.read(ctx.paths)  # recorded before the start: `ccs ls` shows it


def stopped_tmux_session(ctx: core.Context, agents: Path) -> None:
    start(ctx, agents)
    core.stop_session(ctx, "t1", pacing=TMUX_PACE)


def test_resume_on_tmux_whose_list_fails_once_is_started(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_tmux_session(ctx, agents)
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=True)
    result = core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert result.session.session_id == UUID


def test_resume_on_tmux_whose_list_fails_throughout_is_cannot_tell(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_tmux_session(ctx, agents)
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    with pytest.raises(StartUnknownError, match="START UNKNOWN"):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)


def test_tmux_cannot_tell_is_exit_4_over_the_cli_and_a_result_over_mcp(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del fast, ctx
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    monkeypatch.setattr(core, "Pacing", lambda *a, **k: TMUX_PACE)  # keep the wait short
    out = CliRunner().invoke(cli.app, ["new", "-d", "--tmux", "--name", "t1", str(agents)])
    assert out.exit_code == 4, out.output
    assert out.output.startswith("START UNKNOWN:")
    pane_and_record_gone(fake_claude)  # the list works again until the next pane starts
    data = call("new_session", directory=str(agents), name="t2", backend="tmux", trust=True)
    assert isinstance(data, dict)
    assert (data["started"], data["start_unknown"], data["do_not_start_again"]) == (
        None,
        True,
        True,
    )


def claude_resumes(fake: FakeClaude) -> int:
    return len(
        [c for c in fake.calls() if isinstance(c["argv"], list) and c["argv"][:1] == ["--resume"]]
    )


def pane_and_record_gone(fake: FakeClaude) -> None:
    """The unregistered pane has since gone, and claude's list works again."""
    path = fake.tools.root / "tmuxstate.json"
    state = json.loads(path.read_text())
    state["panes"] = []
    path.write_text(json.dumps(state))
    for registered in (fake.root / "interactive").glob("*.json"):
        registered.unlink()
    fake.set("agents_cmd")
    fake.set("agents_all_cmd")


def test_n2_a_tmux_cannot_tell_is_recorded_and_a_resume_inside_the_grace_starts_nothing(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_tmux_session(ctx, agents)
    real_start = list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    with pytest.raises(StartUnknownError):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    noted = sessions.read(ctx.paths)[UUID]
    assert noted.starting_since
    assert noted.unconfirmed == noted.starting_since
    assert claude_resumes(fake_claude) == 1
    pane_and_record_gone(fake_claude)
    monkeypatch.setattr(tmux.Server, "start", real_start)
    with pytest.raises(StartUnknownError, match="earlier start"):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert claude_resumes(fake_claude) == 1
    past = time.strftime(
        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - core.START_GRACE - 30)
    )
    sessions.update(
        ctx.paths, UUID, lambda r: None if r is None else sessions.replace(r, starting_since=past)
    )
    assert core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE).session.session_id == UUID
    assert claude_resumes(fake_claude) == 2


def test_n2_a_new_tmux_session_that_cannot_tell_is_recorded_with_its_id(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    with pytest.raises(StartUnknownError):
        start(ctx, agents)
    noted = sessions.read(ctx.paths)[UUID]
    assert noted.unconfirmed
    assert noted.unconfirmed == noted.starting_since


@pytest.mark.parametrize("resuming", [False, True])
def test_n3_a_pane_seen_dead_at_the_last_observation_is_a_failure_with_its_screen(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    resuming: bool,
) -> None:
    if resuming:
        stopped_tmux_session(ctx, agents)
    fake_claude.set("interactive", rc=3)  # claude dies at once
    monkeypatch.setattr(
        core, "_tmux_look", lambda *_a, **_k: (Look.ABSENT, None, "")
    )  # the polls miss it

    def launch() -> object:
        if resuming:
            return core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
        return start(ctx, agents)

    with pytest.raises(CcError, match="exited 3 right after starting") as seen:
        launch()
    assert not isinstance(seen.value, StartUnknownError)


def unknown_tmux_resume(
    ctx: core.Context, fake: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., str]:
    stopped_tmux_session(ctx, agents)
    real_start = list_fails_after_the_pane_starts(fake, monkeypatch, once=False)
    with pytest.raises(StartUnknownError):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    return real_start


def test_n4_a_note_ends_when_ccs_stops_the_session_it_saw_running(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cannot tell, then it runs (the list works again), then stop and resume at once: it starts."""
    real_start = unknown_tmux_resume(ctx, fake_claude, agents, monkeypatch)
    monkeypatch.setattr(tmux.Server, "start", real_start)
    fake_claude.set("agents_cmd")
    fake_claude.set("agents_all_cmd")
    core.stop_session(ctx, "t1", pacing=TMUX_PACE)
    assert not sessions.read(ctx.paths)[UUID].unconfirmed
    core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert claude_resumes(fake_claude) == 2


def test_n4_a_dead_but_kept_pane_is_a_failure_not_still_starting(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_start = unknown_tmux_resume(ctx, fake_claude, agents, monkeypatch)
    monkeypatch.setattr(tmux.Server, "start", real_start)
    path = fake_claude.tools.root / "tmuxstate.json"
    state = json.loads(path.read_text())
    state["panes"][0].update({"dead": True, "status": 1})
    path.write_text(json.dumps(state))
    for registered in (fake_claude.root / "interactive").glob("*.json"):
        registered.unlink()
    fake_claude.set("agents_cmd")
    fake_claude.set("agents_all_cmd")
    result = core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert result.outcome != core.STARTING
    assert claude_resumes(fake_claude) == 2


def test_n5_a_note_written_after_a_stop_counts_beside_the_old_stop_marker(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background job stopped, then moved to tmux: the marker stays, the new note still holds."""
    stopped_tmux_session(ctx, agents)
    sessions.update(
        ctx.paths,
        UUID,
        lambda r: None if r is None else sessions.replace(r, stopped_job="deadbeef"),
    )
    real_start = list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    with pytest.raises(StartUnknownError):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert sessions.read(ctx.paths)[UUID].stopped_job == "deadbeef"
    pane_and_record_gone(fake_claude)
    monkeypatch.setattr(tmux.Server, "start", real_start)
    with pytest.raises(StartUnknownError, match="earlier start"):
        core.resume_session(ctx, "t1", detach=True, pacing=TMUX_PACE)
    assert claude_resumes(fake_claude) == 1


def test_a_tmux_note_that_cannot_be_saved_adds_one_line_and_keeps_the_outcome(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_fails_after_the_pane_starts(fake_claude, monkeypatch, once=False)
    real = sessions.update

    def update(paths: object, uuid: str, fn: Callable[..., object]) -> object:
        probe = fn(sessions.Record(backend="tmux", dir="", name=""))
        if getattr(probe, "unconfirmed", ""):
            msg = "sessions.json is locked"
            raise CcError(msg)
        return real(paths, uuid, fn)  # pyrefly: ignore[bad-argument-type] passes through

    monkeypatch.setattr(core.sessions, "update", update)
    with pytest.raises(StartUnknownError) as seen:
        start(ctx, agents)
    assert (
        str(seen.value).count("Also: cc could not record this attempt (sessions.json is locked)")
        == 1
    )
