"""Issue #65: a session idle while its background subagents run shows busy, with `agents: N`.

The listing (table, picker, `--json`, MCP) shows it busy; the send gate keeps Claude's own idle.
"""

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from agent_sessions import core, picker, registry
from agent_sessions.claude import subagents, view
from agent_sessions.claude.state import State, shown_state
from agent_sessions.cli import app
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture
from tests.test_cli import runner
from tests.test_core_send import FAST
from tests.test_mcp import call

COORDINATOR = "4d4d4d4d"
COORDINATOR_SID = "00000000-0000-4000-8000-000000006501"
TEAM_SID = "00000000-0000-4000-8000-000000006505"
RUNNING = ("a1111111111111111", "a2222222222222222")  # the fixtures' running background subagents
ENDED = ("a3333333333333333", "a4444444444444444")
TEAMMATE = "ascout-one-5555555555"
HOUR = 3600.0


def plant(folder: Path, agents: tuple[str, ...], written: float) -> Path:
    """The fixtures' metas for `agents` in `folder`, each transcript last written at `written`."""
    folder.mkdir(parents=True, exist_ok=True)
    for agent in agents:
        name = f"agent-{agent}"
        shutil.copy(FIXTURES / "subagents" / f"{name}.meta.json", folder / f"{name}.meta.json")
        transcript = folder / f"{name}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        os.utime(transcript, (written, written))
    return folder


def listing_fixture(now: float) -> list[dict[str, object]]:
    """The recorded listing, every session started an hour before `now`."""
    started = int((now - HOUR) * 1000)
    return [{**r, "startedAt": started} for r in fixture_json("agents_subagents.json")]


def subagents_of(home: Path, record: dict[str, object]) -> Path:
    cwd, sid = str(record["cwd"]), str(record["sessionId"])
    return home / ".claude" / "projects" / subagents.project_dir_name(cwd) / sid / "subagents"


@pytest.fixture
def machine(fake_claude: FakeClaude, home: Path) -> FakeClaude:
    """The recorded listing; the coordinator runs two background subagents (and ended two), the
    teammate session's teammate went quiet ten minutes ago, the others have none."""
    now = time.time()
    records = listing_fixture(now)
    fake_claude.agents(records)
    fake_claude.agents(records, include_all=True)
    by_name = {r["name"]: r for r in records}
    plant(subagents_of(home, by_name["coordinator"]), RUNNING + ENDED, now - 30)
    plant(subagents_of(home, by_name["teammates-idle"]), (TEAMMATE,), now - 600)
    return fake_claude


def rows_by_name(data: object) -> dict[str, dict[str, object]]:
    assert isinstance(data, dict)
    sessions = data["sessions"]
    assert isinstance(sessions, list)
    return {str(r["name"]): r for r in sessions if isinstance(r, dict)}


# --- the rule -------------------------------------------------------------------------------------


def test_idle_with_agents_shows_busy_and_nothing_else_changes() -> None:
    assert shown_state(State.IDLE, 2) is State.BUSY
    assert shown_state(State.IDLE, 0) is State.IDLE
    for state in State:
        if state is not State.IDLE:
            assert shown_state(state, 3) is state  # waiting stays waiting: it needs you first


def test_only_running_background_subagents_count(tmp_path: Path) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING + ENDED, now - 30)
    assert subagents.count_running(folder, since=now - HOUR, now=now) == len(RUNNING)


def test_a_subagent_left_by_an_earlier_process_is_not_running(tmp_path: Path) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING, now - 2 * HOUR)
    assert subagents.count_running(folder, since=now - HOUR, now=now) == 0


def test_a_subagent_quiet_too_long_is_not_running(tmp_path: Path) -> None:
    """Never `finished` (stopped or crashed inside a live process): counted only while recent."""
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING, now - subagents.RECENT - 60)
    assert subagents.count_running(folder, since=now - 2 * subagents.RECENT, now=now) == 0
    recent = plant(tmp_path / "recent", RUNNING, now - subagents.RECENT + 60)
    assert subagents.count_running(recent, since=now - 2 * subagents.RECENT, now=now) == 2


def test_an_old_transcript_is_ruled_out_before_its_meta_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING, now - 2 * HOUR)

    def never(*_args: object, **_kwargs: object) -> object:
        msg = "a meta was parsed"
        raise AssertionError(msg)

    monkeypatch.setattr(subagents.json, "loads", never)
    assert subagents.count_running(folder, since=now - 3 * HOUR, now=now) == 0
    assert subagents.count_running(folder, since=now - HOUR, now=now) == 0


def test_an_unknown_start_counts_none(tmp_path: Path) -> None:
    """No startedAt: a meta an earlier process left cannot be told apart, so nothing counts."""
    projects = tmp_path / "projects"
    cwd = "/home/user/x"
    now = time.time()
    plant(projects / subagents.project_dir_name(cwd) / COORDINATOR_SID / "subagents", RUNNING, now)
    started = int((now - HOUR) * 1000)
    assert subagents.running_agents(projects, COORDINATOR_SID, cwd, started, now) == 2
    assert subagents.running_agents(projects, COORDINATOR_SID, cwd, None, now) == 0


def test_a_session_id_that_is_not_a_uuid_is_never_a_path(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cwd = "/home/user/x"
    now = time.time()
    plant(projects / subagents.project_dir_name(cwd) / "not-a-uuid" / "subagents", RUNNING, now)
    started = int((now - HOUR) * 1000)
    for bad in ("not-a-uuid", "*", "../x", ""):
        assert subagents.running_agents(projects, bad, cwd, started, now) == 0


def test_a_hostile_meta_is_not_running(tmp_path: Path) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING, now - 30)
    deep = "[" * 50_000  # under the size cap, deeper than the parser's recursion limit
    (folder / f"agent-{RUNNING[0]}.meta.json").write_text(deep, encoding="utf-8")
    huge = " " * (subagents.META_MAX_BYTES + 1) + '{"requestShape": "background"}'
    (folder / f"agent-{RUNNING[1]}.meta.json").write_text(huge, encoding="utf-8")
    assert subagents.count_running(folder, since=now - HOUR, now=now) == 0


def test_a_teammate_runs_only_while_its_transcript_moves(tmp_path: Path) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", (TEAMMATE,), now - 60)
    assert subagents.count_running(folder, since=now - HOUR, now=now) == 1
    quiet = now + subagents.TEAMMATE_IDLE + 1
    assert subagents.count_running(folder, since=now - HOUR, now=quiet) == 0


def test_a_broken_or_orphaned_meta_is_not_running(tmp_path: Path) -> None:
    now = time.time()
    folder = plant(tmp_path / "subagents", RUNNING, now - 30)
    (folder / f"agent-{RUNNING[0]}.meta.json").write_text("{half", encoding="utf-8")
    (folder / f"agent-{RUNNING[1]}.jsonl").unlink()
    (folder / "agent-a9999999999999999.meta.json").write_text("[]", encoding="utf-8")
    assert subagents.count_running(folder, since=now - HOUR, now=now) == 0


def test_the_folder_is_found_by_cwd_else_by_search(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    sid = COORDINATOR_SID
    assert subagents.running_agents(projects, sid, "/home/user/x", 0, time.time()) == 0
    assert subagents.project_dir_name("/home/user/a.b_c") == "-home-user-a-b-c"
    shortened = projects / "-home-user-very-long-1a2b3c" / sid / "subagents"
    shortened.mkdir(parents=True)
    assert subagents.subagents_dir(projects, sid, "/home/user/very/long") == shortened
    direct = projects / subagents.project_dir_name("/home/user/x")
    direct.mkdir()
    (direct / f"{sid}.jsonl").write_text("", encoding="utf-8")
    assert subagents.subagents_dir(projects, sid, "/home/user/x") is None  # no subagent yet
    assert subagents.running_agents(projects, "", "/home/user/x", 0, time.time()) == 0


# --- every surface --------------------------------------------------------------------------------


@pytest.mark.usefixtures("machine")
def test_every_surface_shows_the_coordinator_busy_with_its_agents(ctx: core.Context) -> None:
    listed = rows_by_name(json.loads(runner.invoke(app, ["list", "--json"]).output))
    mcp = rows_by_name(call("list_sessions"))
    for rows in (listed, mcp):
        assert (rows["coordinator"]["state"], rows["coordinator"]["agents"]) == ("busy", 2)
        assert (rows["truly-idle"]["state"], rows["truly-idle"]["agents"]) == ("idle", 0)
        assert (rows["teammates-idle"]["state"], rows["teammates-idle"]["agents"]) == ("idle", 0)
        assert (rows["mid-turn"]["state"], rows["asking"]["state"]) == ("busy", "waiting")
    assert listed["coordinator"]["status"] == "idle"  # Claude's own word, CLI only
    table = runner.invoke(app, ["list", "--plain"]).output.splitlines()
    coordinator = next(line for line in table if line.startswith("coordinator "))
    assert coordinator.split()[1] == "busy"
    listing = core.list_sessions(ctx)
    names = [row.session.name for row in listing.rows]
    assert names.index("coordinator") < names.index("truly-idle")  # sorted among the busy
    row = next(r for r in listing.rows if r.session.name == "coordinator")
    assert "agents   2 running" in picker.card(row)
    assert picker.card(row)[1] == "state    busy"
    drawn = next(line for line in picker.lines(listing) if f"\t{COORDINATOR}\t" in line)
    assert "◐ busy" in drawn
    idle = next(r for r in listing.rows if r.session.name == "truly-idle")
    assert not any(line.startswith("agents") for line in picker.card(idle))


@pytest.mark.usefixtures("machine")
def test_a_per_session_result_carries_the_count(ctx: core.Context) -> None:
    coordinator = core.resolve("coordinator", core.read_sessions(ctx, include_all=False))
    row, sources = core.session_row(ctx, coordinator)
    assert (row.state, row.agents, row.session.state) == (State.BUSY, 2, State.IDLE)
    assert sources[registry.SUBAGENTS_SOURCE] == "ok"


def test_an_unreadable_subagents_folder_is_reported(
    ctx: core.Context, machine: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    del machine

    def unreadable(*_args: object) -> int:
        msg = "permission denied"
        raise OSError(msg)

    monkeypatch.setattr(subagents, "running_agents", unreadable)
    listing = core.list_sessions(ctx)
    assert listing.sources[registry.SUBAGENTS_SOURCE].startswith("cannot read")
    assert all(row.agents == 0 for row in listing.rows)


# --- the send gate keeps Claude's own state -------------------------------------------------------


def test_the_coordinators_screen_is_an_idle_prompt() -> None:
    text = screen_fixture("idle_with_agents").read_text(encoding="utf-8")
    seen = view.parse_view(text.splitlines())
    assert (seen.kind, seen.input_empty) == (view.IDLE, True)


def test_a_session_busy_with_agents_still_takes_a_message(
    ctx: core.Context, machine: FakeClaude
) -> None:
    """Listed busy, but Claude says idle: the gate types the text, and the turn it starts is the
    proof, exactly as for any idle session."""
    now = time.time()
    records = listing_fixture(now)
    working = [
        {**r, "status": "busy", "state": "working"} if r["name"] == "coordinator" else r
        for r in records
    ]
    machine.agents(records, call=1)
    machine.agents(working)
    machine.screen(COORDINATOR, "idle_with_agents", after="real_midturn_bash")
    result = core.send_message(ctx, "coordinator", core.SendRequest(text="status?"), FAST)
    assert result.before.kind == view.IDLE
    assert result.confirmed_by == "input empty + busy"
    assert machine.typed().startswith(b"\x1b[200~status?\x1b[201~\r")


def test_one_unreadable_folder_does_not_zero_the_others(
    ctx: core.Context, machine: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    del machine
    real = subagents.running_agents

    def first_unreadable(
        projects_dir: Path, session_id: str, cwd: str, started: int | None, now: float
    ) -> int:
        if session_id != COORDINATOR_SID:
            msg = "permission denied"
            raise OSError(msg)
        return real(projects_dir, session_id, cwd, started, now)

    monkeypatch.setattr(subagents, "running_agents", first_unreadable)
    listing = core.list_sessions(ctx)
    assert listing.sources[registry.SUBAGENTS_SOURCE] == "cannot read: permission denied"
    assert {r.session.name: r.agents for r in listing.rows}["coordinator"] == 2


@pytest.mark.usefixtures("machine")
def test_an_action_read_skips_the_count(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resume, move, adopt and drain act on Claude's own state: no subagent folder is read."""

    def never(*_args: object) -> int:
        msg = "counted subagents"
        raise AssertionError(msg)

    monkeypatch.setattr(subagents, "running_agents", never)
    reg = ctx.read(include_all=True, with_transcripts=True, with_subagents=False)
    assert reg.agents == {}
    assert registry.SUBAGENTS_SOURCE not in reg.sources
