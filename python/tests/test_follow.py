"""Issue 195: a session that moves to another conversation (`/clear`, `/resume`) stays the same one.

The fake claude keeps running under its pid (tmux) or job id (bg) while its listed conversation
changes, as Claude Code 2.1 does.
"""

import json
import time
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, sessions
from agent_sessions.claude import tmux
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude
from tests.test_tmux_backend import PACE, UUID, agents, claude_call, pane_pid, start, state

__all__ = ["agents"]  # the fixture

CLEARED = f"{2:08}-0000-4000-8000-0000000000e2"  # its start differs: it names the tmux session
AGAIN = f"{3:08}-0000-4000-8000-0000000000e3"
JOB = "11111111"
JOB_UUID = f"{JOB}-0000-4000-8000-0000000000b1"
CHILD = "00000000-0000-4000-8000-0000000000c1"


def becomes(fake: FakeClaude, uuid: str) -> None:
    """The running tmux claude now works on `uuid`: the same process, as `/clear` leaves it."""
    (path,) = (fake.root / "interactive").glob("*.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), "sessionId": uuid}))


def job(uuid: str, pid: int | None = 4242, name: str = "b1") -> dict[str, object]:
    live = {} if pid is None else {"pid": pid, "status": "idle"}
    return {"kind": "background", "id": JOB, "sessionId": uuid, "name": name, "cwd": "/w", **live}


def record(backend: str = sessions.BG, **extra: object) -> sessions.Record:
    made = sessions.Record(backend=backend, dir="/w", name="b1", argv=("--model", "haiku"))
    return core.replace(made, **extra)  # pyrefly: ignore[bad-argument-type] shorthand


def keep(ctx: core.Context, uuid: str, made: sessions.Record) -> None:
    sessions.update(ctx.paths, uuid, lambda _: made)


def renamed(fake: FakeClaude, name: str) -> None:
    """`/rename` typed in the running tmux claude: only claude's own record changes."""
    (path,) = (fake.root / "interactive").glob("*.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), "name": name}))


def titled(ctx: core.Context, uuid: str, *titles: str) -> Path:
    folder = ctx.paths.projects_dir / "-w"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid}.jsonl"
    lines = [json.dumps({"type": "custom-title", "customTitle": t}) for t in titles]
    path.write_text("\n".join(lines) + "\n")
    return path


# --- names (issue 283) ----------------------------------------------------------------------------


def test_a_session_renamed_in_claude_keeps_the_name_when_it_is_resumed(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    renamed(fake_claude, "better")
    core.read_sessions(ctx, include_all=False)
    assert sessions.read(ctx.paths)[UUID].name == "better"
    core.stop_session(ctx, "better", pacing=PACE)
    (row,) = core.list_sessions(ctx, include_all=True).rows
    assert row.session.name == "better"
    result = core.resume_session(ctx, "better", detach=True, pacing=PACE)
    assert result.session.session_id == UUID
    argv, _ = claude_call(fake_claude, "--resume")
    assert argv[argv.index("--name") + 1] == "better"


def test_a_rename_ccs_never_saw_is_read_from_the_conversation_on_resume(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    core.stop_session(ctx, "t1", pacing=PACE)
    titled(ctx, UUID, "t1", "better")
    core.resume_session(ctx, UUID, detach=True, pacing=PACE)
    argv, _ = claude_call(fake_claude, "--resume")
    assert argv[argv.index("--name") + 1] == "better"
    assert sessions.read(ctx.paths)[UUID].name == "better"


def test_a_background_sessions_new_name_is_saved_and_an_empty_one_is_not(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    keep(ctx, JOB_UUID, record())
    fake_claude.agents([job(JOB_UUID, name="")])
    core.read_sessions(ctx, include_all=False)
    assert sessions.read(ctx.paths)[JOB_UUID].name == "b1"
    fake_claude.agents([job(JOB_UUID, name="better")])
    core.read_sessions(ctx, include_all=False)
    assert sessions.read(ctx.paths)[JOB_UUID] == record(name="better")


def test_a_listing_older_than_a_rename_does_not_bring_the_old_name_back(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    keep(ctx, JOB_UUID, record(name="better"))
    titled(ctx, JOB_UUID, "b1", "better")
    fake_claude.agents([job(JOB_UUID, name="b1")])  # read just before the rename
    core.read_sessions(ctx, include_all=False)
    assert sessions.read(ctx.paths)[JOB_UUID].name == "better"


def test_a_name_is_not_waited_for_while_the_records_are_being_written(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    keep(ctx, JOB_UUID, record())
    fake_claude.agents([job(JOB_UUID, name="better")])
    with keepalive.sessions_lock(ctx.paths):
        began = time.monotonic()
        core.read_sessions(ctx, include_all=False)
        assert time.monotonic() - began < keepalive.LOCK_WAIT / 2
    assert sessions.read(ctx.paths)[JOB_UUID].name == "b1"


def test_a_name_is_left_for_later_while_a_command_holds_the_session(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    keep(ctx, JOB_UUID, record())
    fake_claude.agents([job(JOB_UUID, name="better")])
    with keepalive.session_lock(ctx.paths, JOB_UUID):
        (listed,) = core.read_sessions(ctx, include_all=False)
    assert listed.name == "better"
    assert sessions.read(ctx.paths)[JOB_UUID].name == "b1"


def test_refresh_names_saves_what_stopped_tmux_sessions_were_last_called(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    del fake_claude
    keep(ctx, UUID, record(sessions.TMUX))
    keep(ctx, CLEARED, record(sessions.TMUX))  # no conversation file: its name stays
    keep(ctx, AGAIN, record(sessions.TMUX, conflict=("a", "b")))
    titled(ctx, UUID, "b1", "better")
    titled(ctx, AGAIN, "nobody's")
    core.refresh_names(ctx)
    names = {uuid: r.name for uuid, r in sessions.read(ctx.paths).items()}
    assert names == {UUID: "better", CLEARED: "b1", AGAIN: "b1"}


def test_refresh_names_survives_records_that_cannot_be_read(ctx: core.Context) -> None:
    ctx.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    ctx.paths.sessions_file.write_text("not json")
    core.refresh_names(ctx)
    assert ctx.paths.sessions_file.read_text() == "not json"


# --- tmux -----------------------------------------------------------------------------------------


def test_after_clear_every_action_reaches_the_same_tmux_session_by_name(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    pid = pane_pid(fake_claude)
    becomes(fake_claude, CLEARED)

    assert core.peek(ctx, "t1").rows
    target = core.attach_target(ctx, "t1")
    assert f"={tmux.session_name(CLEARED)}" in target.argv
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hello"), PACE)
    assert sent.session.session_id == CLEARED
    stopped = core.stop_session(ctx, "t1", pacing=PACE)
    assert stopped.pid == pid
    assert state(fake_claude)["panes"] == []


def test_after_clear_the_list_shows_the_session_once_as_ccs_own(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    becomes(fake_claude, CLEARED)
    (row,) = [r for r in core.list_sessions(ctx, include_all=True).rows if r.session.name == "t1"]
    assert row.session.session_id == CLEARED
    assert (row.backend, row.where, row.managed) == ("tmux", "tmux", True)


def test_after_clear_a_stopped_session_resumes_where_it_was(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    becomes(fake_claude, CLEARED)
    core.stop_session(ctx, "t1", pacing=PACE)
    assert [r.session.session_id for r in core.list_sessions(ctx, include_all=True).rows] == [
        CLEARED
    ]
    found = sessions.read(ctx.paths)
    assert found[UUID].continued == CLEARED
    assert found[CLEARED].argv == found[UUID].argv
    # Claude keeps both conversations, under the same name: the name means the later one.
    known = [core.parse_agents(json.dumps([job(u, pid=None, name="t1")]))[0] for u in found]
    reg = core.replace(ctx.read(), sessions=known)
    assert core.resolve_resumable("t1", reg).session_id == CLEARED
    assert core.resolve_resumable(UUID, reg).session_id == UUID


def test_a_second_clear_and_a_resume_of_the_first_are_followed_too(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    for uuid in (CLEARED, AGAIN, UUID):
        becomes(fake_claude, uuid)
        assert core.peek(ctx, "t1").session.session_id == uuid
        assert core.observe(ctx, uuid).where is core.Where.TMUX
    assert sessions.read(ctx.paths)[UUID].continued == ""


def test_a_rename_tmux_refuses_is_tried_again(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    becomes(fake_claude, CLEARED)
    refuse = fake_claude.tools.root / "tmux_rename_fails"
    refuse.touch()
    core.read_sessions(ctx, include_all=False)
    refuse.unlink()
    assert core.peek(ctx, "t1").session.session_id == CLEARED
    assert sessions.read(ctx.paths)[UUID].continued == CLEARED  # still history, not a second row


def test_a_session_another_command_holds_is_left_for_later(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    becomes(fake_claude, CLEARED)
    with keepalive.session_lock(ctx.paths, UUID):
        core.read_sessions(ctx, include_all=False)
        assert CLEARED not in sessions.read(ctx.paths)
    core.read_sessions(ctx, include_all=False)
    assert CLEARED in sessions.read(ctx.paths)


def test_the_debug_log_keeps_its_place_so_remote_control_still_reads(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    before = ctx.paths.debug_log(UUID).read_text()
    becomes(fake_claude, CLEARED)
    (row,) = core.list_sessions(ctx).rows
    assert before
    assert ctx.paths.debug_log(CLEARED).read_text() == before
    assert row.rc != core.NOT_APPLICABLE


def test_a_claude_someone_started_elsewhere_is_never_taken_over(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    folder = fake_claude.root / "interactive"
    other = {"kind": "interactive", "sessionId": CLEARED, "name": "mine", "cwd": "/w", "pid": 1}
    (folder / "1.json").write_text(json.dumps(other))
    core.read_sessions(ctx, include_all=False)
    assert list(sessions.read(ctx.paths)) == [UUID]


# --- bg -------------------------------------------------------------------------------------------


def test_a_cleared_job_takes_its_record_options_binding_and_children_along(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    lead = sessions.Crew(None, "cli", 0, independent=False, spawned_at="", task="lead")
    child = sessions.Crew(JOB_UUID, "session", 1, independent=False, spawned_at="", task="child")
    keep(ctx, JOB_UUID, record(crew=lead))
    keep(ctx, CHILD, record(crew=child))
    (first,) = core.parse_agents(json.dumps([job(JOB_UUID)]))
    keepalive.bind(ctx.paths, "lead", first)
    for uuid in (CLEARED, AGAIN):  # the job id stays that of the first conversation
        fake_claude.agents([job(uuid)])
        core.read_sessions(ctx, include_all=False)
        found = sessions.read(ctx.paths)
        assert found[uuid].argv == ("--model", "haiku")
        assert found[uuid].crew == lead
        assert found[CHILD].crew is not None
        assert found[CHILD].crew.parent == uuid
        assert keepalive.read_bindings(ctx.paths)["lead"].session_id == uuid
        assert keepalive.read_bindings(ctx.paths)["lead"].id == JOB
    assert found[JOB_UUID].crew is None
    assert [found[JOB_UUID].continued, found[CLEARED].continued] == [CLEARED, AGAIN]


def test_resuming_the_first_conversation_is_a_start_not_a_move(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """Its new job has the first job's id again; a read before its record is written moves nothing.

    The resume holds its lock until then."""
    lead = sessions.Crew(None, "cli", 0, independent=False, spawned_at="", task="lead")
    keep(ctx, JOB_UUID, record(continued=CLEARED))
    keep(ctx, CLEARED, record(crew=lead))
    fake_claude.agents([job(JOB_UUID)])
    before = sessions.read(ctx.paths)
    with keepalive.session_lock(ctx.paths, JOB_UUID):
        core.read_sessions(ctx, include_all=False)
        assert sessions.read(ctx.paths) == before
        sessions.commit(ctx.paths, JOB_UUID, record())
    core.read_sessions(ctx, include_all=False)
    assert sessions.read(ctx.paths)[CLEARED].crew == lead
    assert sessions.read(ctx.paths)[JOB_UUID].crew is None


def test_a_visit_to_another_sessions_conversation_moves_nothing(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """A child that opens its parent's conversation, or a sibling's, takes nothing from it."""
    lead = sessions.Crew(None, "cli", 0, independent=False, spawned_at="", task="lead")
    child = sessions.Crew(CHILD, "session", 1, independent=False, spawned_at="", task="child")
    for uuid, crew in {CHILD: lead, JOB_UUID: child, AGAIN: child}.items():  # CHILD leads here
        keep(ctx, uuid, record(crew=crew, argv=(uuid,)))
    before = sessions.read(ctx.paths)
    for uuid in (CHILD, JOB_UUID, AGAIN, CHILD, JOB_UUID):
        fake_claude.agents([job(uuid)])
        core.read_sessions(ctx, include_all=False)
        assert sessions.read(ctx.paths) == before
    fake_claude.agents([job(CLEARED)])  # its own `/clear` after the visits is still followed
    core.read_sessions(ctx, include_all=False)
    found = sessions.read(ctx.paths)
    assert (found[CLEARED].crew, found[CLEARED].argv) == (child, (JOB_UUID,))
    assert {u: found[u] for u in (CHILD, AGAIN)} == {u: before[u] for u in (CHILD, AGAIN)}


def test_a_job_whose_first_conversation_was_visited_keeps_its_own_record(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """Y clears, X opens Y's first conversation and goes back, Y clears again."""
    lead = sessions.Crew(None, "cli", 0, independent=False, spawned_at="", task="lead")
    visitor = "22222222"
    x0 = f"{visitor}-0000-4000-8000-0000000000b2"
    keep(ctx, JOB_UUID, record())
    keep(ctx, x0, record(crew=lead))
    y, x = job(CLEARED), {**job(x0, pid=4343), "id": visitor}
    for listed in ([y, x], [y, {**x, "sessionId": JOB_UUID}], [y, x], [job(AGAIN)]):
        fake_claude.agents(listed)
        core.read_sessions(ctx, include_all=False)
    found = sessions.read(ctx.paths)
    assert found[AGAIN].crew is None
    assert (found[x0].crew, found[x0].continued) == (lead, "")
    assert [found[JOB_UUID].continued, found[CLEARED].continued] == [CLEARED, AGAIN]


def test_a_session_keeps_its_crew_place_back_and_forth_between_its_own_conversations(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    lead = sessions.Crew(None, "cli", 0, independent=False, spawned_at="", task="lead")
    made = sessions.read(ctx.paths)[UUID]
    keep(ctx, UUID, core.replace(made, crew=lead))
    for uuid in (CLEARED, UUID, CLEARED, AGAIN, UUID):
        becomes(fake_claude, uuid)
        core.read_sessions(ctx, include_all=False)
        held = {u: r.crew for u, r in sessions.read(ctx.paths).items() if r.crew is not None}
        assert held == {uuid: lead}


def test_a_conversation_another_process_runs_is_not_taken(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    keep(ctx, JOB_UUID, record())
    fake_claude.agents([job(CLEARED), {**job(CLEARED, pid=4343), "id": "00000002"}])
    core.read_sessions(ctx, include_all=False)
    assert list(sessions.read(ctx.paths)) == [JOB_UUID]


def test_a_dead_pane_of_the_earlier_conversation_does_not_keep_its_name(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    becomes(fake_claude, CLEARED)
    core.read_sessions(ctx, include_all=False)
    path = fake_claude.tools.root / "tmuxstate.json"
    now = json.loads(path.read_text())
    name = tmux.session_name(UUID)
    dead = {"id": "%9", "pid": 1, "session": name, "argv": [], "dead": True, "status": 1}
    now["panes"].append({**dead, "options": {}})
    now["sessions"][name] = {"attached": 0, "options": {}}
    path.write_text(json.dumps(now))
    becomes(fake_claude, UUID)
    assert core.peek(ctx, "t1").session.session_id == UUID
    assert core.observe(ctx, UUID).where is core.Where.TMUX


def test_a_claude_of_the_users_in_ccs_tmux_session_is_not_taken(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    path = fake_claude.tools.root / "tmuxstate.json"
    now = json.loads(path.read_text())
    now["panes"][0]["options"].pop("@agents_uuid")  # a window the user opened has no tag
    path.write_text(json.dumps(now))
    becomes(fake_claude, CLEARED)
    core.read_sessions(ctx, include_all=False)
    assert list(sessions.read(ctx.paths)) == [UUID]


def test_the_old_conversation_started_again_is_a_session_of_its_own(ctx: core.Context) -> None:
    keep(ctx, JOB_UUID, record(continued=CLEARED))
    assert sessions.commit(ctx.paths, JOB_UUID, record()).continued == ""


@pytest.mark.parametrize("known", [record(), record(conflict=("a", "b"))])
def test_an_ended_job_or_a_disputed_record_is_left_alone(
    ctx: core.Context, fake_claude: FakeClaude, known: sessions.Record
) -> None:
    keep(ctx, JOB_UUID, known)
    fake_claude.agents([job(CLEARED, pid=4242 if known.conflict else None)])
    core.read_sessions(ctx, include_all=False)
    assert list(sessions.read(ctx.paths)) == [JOB_UUID]


def test_records_that_cannot_be_read_never_fail_the_listing(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    ctx.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    ctx.paths.sessions_file.write_text("not json")
    fake_claude.agents([job(CLEARED)])
    assert [s.session_id for s in core.read_sessions(ctx, include_all=False)] == [CLEARED]
    with pytest.raises(CcError):
        sessions.read(ctx.paths)
