"""https://github.com/Richard-Lynch/agent-sessions/issues/204: "cannot tell" is not a failure.

When claude printed a job id but ccs cannot confirm the session, the outcome is its own: exit 4
with `START UNKNOWN`, a result over MCP, no retry from ccs's own callers, and no second start
inside the grace. `start_outcome.decide` rules on every row of the table (the first half of this
file); the rest shows each surface (the second half).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, sessions
from agent_sessions.crew import identity
from agent_sessions.errors import CcError, StartUnknownError
from agent_sessions.start_outcome import Look, Outcome, decide
from tests.conftest import FakeClaude
from tests.test_core_new import FAST, ID, SID, arm, record
from tests.test_keepalive_flags import MISSING, PACE, Setup, keepalive_session
from tests.test_late_failures import bg_starts, daemon_down, transcript_only, work
from tests.test_mcp import call, fast
from tests.test_supervise import supervisor

__all__ = ["fast", "keepalive_session", "work"]
pytestmark = pytest.mark.usefixtures("trusted_tmp")

L = Look


# --- the table: one function decides ------------------------------------------------------------


ABSENT, ENDED = [L.ABSENT], [L.ENDED]


@dataclass(frozen=True)
class Case:
    """The facts of one row of the table (https://github.com/Richard-Lynch/agent-sessions/issues/204)."""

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


def test_restart_and_move_keep_cannot_tell_as_cannot_tell(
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
