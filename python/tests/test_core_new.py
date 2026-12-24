"""`cc new`: the `claude --bg` call, the debug file, and started / RC pending / RC connected."""

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions import core
from agent_sessions.claude import process
from agent_sessions.config import config_path
from agent_sessions.errors import CcError, ClaudeFailedError, StartUnknownError
from tests.conftest import FakeClaude

ID = "0a0a0a0a"
SID = "00000000-0000-4000-8000-00000000000a"
LINK = "https://claude.ai/code/session_0000000000000000"
OTHER_LINK = "https://claude.ai/code/session_000000000000"  # another session's, on the screen
CONNECTED = [
    "{ts} [DEBUG] [bridge:repl] handleStateChange state=ready",
    "{ts} [DEBUG] [bridge:repl] handleStateChange state=connected",
    "{ts} [DEBUG] CCRClient: Heartbeat sent",
]
FAST = core.Pacing(rc_wait=0.3, find_wait=0.3, poll=0.01, sleep=lambda _: None)


def record(name: str, **extra: object) -> dict[str, object]:
    base: dict[str, object] = {
        "kind": "background",
        "id": ID,
        "sessionId": SID,
        "name": name,
        "cwd": "/home/user/project",
        "pid": 1001,
        "status": "idle",
        "state": "blocked",
        "startedAt": 1_700_000_000_000,
    }
    return {**base, **extra}


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def arm(fake: FakeClaude, name: str = "t1", *, link: bool = True, connected: bool = True) -> None:
    """A fake whose `--bg` starts `name` (in `--all` afterwards); RC connected with a link."""
    fake.set(
        "bg",
        stdout=f"backgrounded · {ID} · t1 (idle — send a prompt to start)\nclaude attach {ID}\n",
        debug_lines=CONNECTED if connected else CONNECTED[:1],
        **({} if link else {"bridge": None}),
    )
    fake.agents([])
    fake.agents([record(name)], include_all=True)
    fake.logs(ID, f"The launcher is at {OTHER_LINK}\nThis session is at {LINK}\n")


def test_detached_session_rc_connected(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.outcome == "RC connected"
    assert result.link == LINK
    assert result.session.id == ID
    assert result.attach is None
    assert result.work_dir == work.resolve()
    key = work.resolve()
    assert result.notes == (
        f"approved {key} in {ctx.paths.trusted_dirs}; trusted {key} for Claude Code",
    )
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    pending = Path(bg[bg.index("--debug-file") + 1])
    assert bg[:4] == ["--bg", "--remote-control=t1", "--name", "t1"]
    assert pending.parent == ctx.paths.log_dir
    assert pending.name.startswith("pending-")
    # The debug file is renamed to <uuid>.debug.log and the saved path keeps pointing at it.
    assert result.debug_log == ctx.paths.debug_log(SID)
    assert result.debug_log.is_file()
    assert pending.is_symlink()
    assert pending.resolve() == result.debug_log
    # The conversation is managed: one record, with its launch options and no identity flags.
    record_ = core.sessions.read(ctx.paths)[SID]
    assert (record_.backend, record_.name, record_.dir) == ("bg", "t1", "/home/user/project")
    assert record_.since
    assert "--name" not in record_.argv
    assert not record_.account  # no [accounts]: no account field
    bg_call = fake_claude.bg_call()
    assert bg_call["cwd"] == str(work.resolve())


def test_child_environment_drops_the_callers_session_identity(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work / ".claude"))  # not an identity: kept
    arm(fake_claude)
    core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    bg_call = fake_claude.bg_call()
    assert bg_call["claude_env"] == ["CLAUDE_CONFIG_DIR"]


def test_new_records_crew_in_initial_session_record(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    crew = core.sessions.Crew("parent", "session", 1, False, "2026-12-13", "task")
    core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True, crew=crew), FAST)
    assert core.sessions.read(ctx.paths)[SID].crew == crew


def test_attached_session_returns_the_attach_argv(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1"), FAST)
    assert result.attach == [str(ctx.claude.exe), "attach", ID]


def test_rc_pending_without_a_connected_line(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude, connected=False)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.outcome == "RC pending"
    assert result.link is None  # the links on its screen say nothing about its own
    assert result.notes[-1] == "no `state=connected` in the debug log yet"


def test_rc_pending_without_a_link(ctx: core.Context, fake_claude: FakeClaude, work: Path) -> None:
    arm(fake_claude, link=False)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.outcome == "RC pending"
    assert result.link is None
    assert "claude has not recorded the session's phone link" in result.notes[-1]


def test_rc_connects_when_logs_cannot_be_read(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    fake_claude.set("logs_cmd", rc=1, stderr="gone")
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert (result.outcome, result.link) == ("RC connected", LINK)


def test_claude_refusing_to_start_is_loud(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", rc=1, stderr="Workspace not trusted. Run `claude` in it once.")
    with pytest.raises(ClaudeFailedError, match="exited 1: Workspace not trusted"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert not ctx.paths.started_file.exists()


def test_no_id_printed_and_no_record_by_name(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", stdout="ok\n")
    fake_claude.agents([], include_all=True)
    with pytest.raises(CcError, match="no session 't1' appeared; it printed: ok"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)


def test_a_printed_id_is_never_overridden_by_a_namesake(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    # A concurrent launch picked the same name and shows up live first; ours is the printed id.
    other = record("t1", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b")
    fake_claude.agents([other, record("t1")], include_all=True)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.session.id == ID


def test_connected_then_torn_down_is_pending(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    fake_claude.set(
        "bg",
        stdout=f"backgrounded · {ID} · t1 (idle)\n",
        debug_lines=[*CONNECTED, "{ts} [DEBUG] [remote-bridge] Torn down"],
    )
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.outcome == "RC pending"
    assert result.notes[-1] == "bridge connected then went torn_down; not reporting connected"


def test_sessions_file_survives_concurrent_writes(ctx: core.Context) -> None:
    sessions = [
        core.parse_agents(json.dumps([record("t1", sessionId=f"{SID[:-1]}{n}")]))[0]
        for n in range(8)
    ]
    threads = [
        threading.Thread(target=core._record_started, args=(ctx.paths, session))
        for session in sessions
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(json.loads(ctx.paths.sessions_file.read_text())) == 8
    assert not ctx.paths.sessions_file.with_suffix(".tmp").exists()


def test_record_found_by_name_when_no_id_is_printed(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    fake_claude.set("bg", stdout=f"started {ID}\n", debug_lines=CONNECTED)  # no backgrounded line
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.session.id == ID


def test_a_session_that_dies_at_once_is_an_error_with_its_output(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set(
        "bg",
        stdout="Starting background service\u2026\n"
        f"backgrounded · {ID} · t1 (idle — send a prompt to start)\nclaude attach {ID}\n",
    )
    fake_claude.agents([record("t1", state="failed", pid=None, status=None)], include_all=True)
    fake_claude.logs(ID, "Error: no API key\n")
    with pytest.raises(CcError, match=r"is failed right after starting\nError: no API key"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)


def slow_start(fake: FakeClaude, calls: int | None) -> None:
    """`--bg` prints the id, but `--all` lists no process for it (until the n-th call)."""
    arm(fake)
    starting = [record("t1", pid=None, status=None)]
    if calls is None:
        fake.agents(starting, include_all=True)
        return
    for n in range(1, calls + 1):
        fake.agents(starting, include_all=True, call=n)


def test_a_slow_start_is_waited_for(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """https://github.com/Richard-Lynch/agent-sessions/issues/157"""
    slow_start(fake_claude, 3)
    monkeypatch.setattr(core, "SLOW_START", 60_000)  # a minute, where a plain find has 1 ms
    request = core.NewRequest(dir=str(work), name="t1", detach=True)
    result = core.new_session(ctx, request, replace(FAST, find_wait=0.001))
    assert result.outcome == "RC connected"
    assert result.session.live


def test_a_session_with_no_process_yet_is_starting_not_dead(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    slow_start(fake_claude, None)
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1"), FAST)
    assert result.outcome == core.STARTING
    assert result.session.id == ID
    assert result.attach is None  # nothing to attach to yet
    assert "do not start it again" in result.notes[-1]
    assert core.started_by_cc(ctx.paths, result.session)  # so `stop_session` takes it
    assert ctx.paths.debug_log(SID).exists()


def test_a_slow_start_that_fails_during_the_rc_wait_is_an_error(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_start(fake_claude, None)
    fake_claude.logs(ID, "Error: no API key\n")

    def fail_meanwhile(*_args: object) -> tuple[str, str | None, list[str]]:
        failed = [record("t1", state="failed", pid=None, status=None)]
        fake_claude.agents(failed, include_all=True)
        return "RC pending", None, []

    monkeypatch.setattr(core, "_wait_for_rc", fail_meanwhile)
    with pytest.raises(CcError, match=r"is failed right after starting\nError: no API key"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)


def test_a_new_session_whose_record_goes_away_is_not_starting(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    slow_start(fake_claude, 2)
    fake_claude.agents([], include_all=True)
    with pytest.raises(StartUnknownError, match=f"no session {ID} is listed"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)


def test_a_session_that_never_appears_may_still_be_starting(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    fake_claude.agents([], include_all=True)
    with pytest.raises(StartUnknownError, match=f"look for {ID} in `ccs ls`"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)


def test_untrusted_dir_without_trust_is_refused_before_claude_runs(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    with pytest.raises(CcError, match="isn't a trusted folder"):
        core.new_session(ctx, core.NewRequest(dir=str(work), detach=True, trust=False), FAST)
    assert fake_claude.argvs() == []


def test_reserved_passthrough_is_refused_before_claude_runs(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    request = core.NewRequest(dir=str(work), detach=True, extra=("--resume", "x"))
    with pytest.raises(CcError, match="--resume is set by cc itself"):
        core.new_session(ctx, request, FAST)
    assert [argv[0] for argv in fake_claude.argvs()] == ["agents"]  # only the name check ran


def test_name_collides_with_a_live_session(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude, "t1-2")
    fake_claude.agents([record("t1", id="0b0b0b0b")])
    result = core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert result.session.name == "t1-2"
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert bg[1:4] == ["--remote-control=t1-2", "--name", "t1-2"]


def test_config_defaults_apply_and_flags_override(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, home: Path
) -> None:
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[new]\npermission = "danger"\nmodel = "opus"\neffort = "high"\n')
    ctx = core.Context.load(home)
    arm(fake_claude)
    request = core.NewRequest(dir=str(work), name="t1", detach=True, model="sonnet", prompt="hi")
    core.new_session(ctx, request, FAST)
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert "--dangerously-skip-permissions" in bg
    assert bg[bg.index("--model") + 1] == "sonnet"
    assert bg[bg.index("--effort") + 1] == "high"
    assert bg[-2:] == ["--", "hi"]


def test_detached_default_dir_and_default_name(
    ctx: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude, home.name + "-0000")
    monkeypatch.setattr(core, "default_name", lambda work_dir: f"{work_dir.name}-0000")
    result = core.new_session(ctx, core.NewRequest(detach=True), FAST)
    assert result.work_dir == home.resolve()
    assert result.session.name == f"{home.name}-0000"


def test_default_name_and_unique_name() -> None:
    at = datetime(2026, 1, 2, 9, 7, tzinfo=UTC)
    assert core.default_name(Path("/home/user/widgets"), at) == "widgets-0907"
    assert core.default_name(Path("/"), at) == "session-0907"
    assert core.unique_name("t1", set()) == "t1"
    assert core.unique_name("t1", {"t1", "t1-2"}) == "t1-3"


def test_settle_debug_log_when_claude_has_not_written_yet(tmp_path: Path) -> None:
    pending, final = tmp_path / "pending-x.debug.log", tmp_path / "0a0a0a0a.debug.log"
    core._settle_debug_log(pending, final)
    assert final.is_file()
    assert pending.is_symlink()
    assert pending.resolve() == final
    # Running it again (a retry) leaves the same shape.
    core._settle_debug_log(pending, final)
    assert pending.resolve() == final


def test_a_malformed_started_json_or_store_refuses_before_anything_starts(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    ctx.paths.started_file.parent.mkdir(parents=True)
    ctx.paths.started_file.write_text("{}")
    arm(fake_claude)
    with pytest.raises(CcError, match="is not a list"):  # never migrated as "no sessions"
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert not ctx.paths.sessions_file.exists()
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())
    ctx.paths.started_file.write_text("[]")
    core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
    assert list(json.loads(ctx.paths.sessions_file.read_text())) == [SID]
    ctx.paths.sessions_file.write_text("{broken")
    starts = len([a for a in fake_claude.argvs() if a[0] == "--bg"])
    with pytest.raises(CcError, match="is not JSON"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t2", detach=True), FAST)
    assert len([a for a in fake_claude.argvs() if a[0] == "--bg"]) == starts  # nothing started


def test_start_timeout_is_unreadable(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.set("bg", sleep=5)
    monkeypatch.setattr(process, "START_TIMEOUT", 0.2)
    with pytest.raises(CcError, match=r"did not answer in 0\.2 s"):
        core.new_session(ctx, core.NewRequest(dir=str(work), name="t1", detach=True), FAST)
