"""Issue #185: a keepalive session whose saved flags differ from its entry is put right."""

import json
import os
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import account_ops, core, keepalive, sessions
from agent_sessions.claude import trust
from agent_sessions.claude.process import Claude, Output
from agent_sessions.config import Keepalive
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_accounts_core import CONFIG, SUB2_DIR, agents_on, auth
from tests.test_core_new import CONNECTED, FAST, ID, LINK, SID, record
from tests.test_supervise import configured, supervisor

pytestmark = pytest.mark.usefixtures("trusted_tmp")

PACE = replace(FAST, stop_wait=0.05)
MISSING = ["--remote-control", "--name", "demo", "--debug-file", "/x", "--agent", "a:b"]
MISSING += ["--model", "opus[1m]"]
DIFFERENT = [*MISSING, "--permission-mode", "plan"]
RIGHT = [*MISSING, "--permission-mode", "auto"]

Setup = Callable[..., core.Context]


def job_file(home: Path) -> Path:
    return home / ".claude" / "jobs" / ID / "state.json"


@pytest.fixture
def keepalive_session(home: Path, fake_claude: FakeClaude, tmp_path: Path) -> Setup:
    """A live, pinned, bound session `demo` with these saved flags, and its entry's settings."""

    def setup(
        flags: list[str], *, entry: str = 'agent = "a:b"\n', transcript: bool = True, **job: object
    ) -> core.Context:
        ctx = configured(
            home,
            fake_claude,
            f'[[keepalive]]\nkey = "k"\nname = "demo"\ndir = "{tmp_path}"\npermission = "auto"\n'
            + entry,
        )
        live = record("demo", cwd=str(tmp_path))
        fake_claude.agents([live])
        job_file(home).parent.mkdir(parents=True)
        saved = {"sessionId": SID, "cwd": str(tmp_path), "respawnFlags": flags} | job
        job_file(home).write_text(json.dumps(saved))
        (job_file(home).parents[1] / "pins.json").write_text(json.dumps([ID]))
        if transcript:
            path = ctx.paths.projects_dir / "p" / f"{SID}.jsonl"
            path.parent.mkdir(parents=True)
            row = {"type": "user", "cwd": str(tmp_path), "message": {"content": "hi"}}
            path.write_text(json.dumps(row) + "\n")
        keepalive.bind(ctx.paths, "k", core.read_sessions(ctx, include_all=False)[0])
        fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
        fake_claude.logs(ID, "")
        return ctx

    return setup


def doctor_line(ctx: core.Context) -> tuple[str, bool]:
    """Doctor's line for the entry, and whether it is a problem."""
    report = core.doctor(ctx)
    [line] = [line for line in report.lines if line.startswith("keepalive k:")]
    return line, line in report.problems


def lifecycle(fake: FakeClaude) -> list[list[str]]:
    return [a for a in fake.argvs() if a[0] in {"stop", "rm", "--bg", "respawn"}]


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (MISSING, "saved flags lack --permission-mode auto"),
        (DIFFERENT, "saved flags have --permission-mode plan (its entry: --permission-mode auto)"),
    ],
)
def test_restart_gives_a_keepalive_the_permission_of_its_entry_in_the_same_conversation(
    keepalive_session: Setup, fake_claude: FakeClaude, home: Path, flags: list[str], said: str
) -> None:
    ctx = keepalive_session(flags)
    line, problem = doctor_line(ctx)
    assert problem
    assert said in line
    assert line.endswith("; `ccs restart demo` applies the entry and keeps the conversation")

    result = core.restart_session(ctx, "demo", pacing=PACE)

    assert isinstance(result, core.NewResult)
    assert result.session.session_id == SID
    stop, rm, start = lifecycle(fake_claude)
    assert (stop, rm) == (["stop", ID], ["rm", ID])
    assert start[:3] == ["--bg", "--resume", SID]
    assert "--remote-control=demo" in start
    assert start[start.index("--name") + 1] == "demo"
    own = ["--permission-mode", "auto", "--agent", "a:b"]
    assert start[-6:] == ["--model", "opus[1m]", *own]
    assert start.count("--permission-mode") == start.count("--agent") == 1
    stored = sessions.get(ctx.paths, SID)
    assert stored is not None
    assert stored.argv == ("--model", "opus[1m]", *own)
    assert keepalive.read_bindings(ctx.paths)["k"].session_id == SID

    job_file(home).parent.mkdir()  # as claude saves the flags it was started with
    job_file(home).write_text(json.dumps({"sessionId": SID, "respawnFlags": start[3:]}))
    assert doctor_line(ctx) == (f"keepalive k: {ID} idle, pinned=yes", False)


def test_restart_only_respawns_when_the_flags_agree(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(RIGHT)
    assert not doctor_line(ctx)[1]
    core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude) == [["respawn", ID]]


def test_a_busy_or_attached_session_is_left_alone(
    keepalive_session: Setup, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    with pytest.raises(CcError, match="a terminal is attached"):
        core.restart_session(ctx, "demo", pacing=PACE)
    fake_claude.agents([record("demo", cwd=str(tmp_path), status="busy", state="working")])
    with pytest.raises(CcError, match="mid-turn"):
        core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude) == []


@pytest.mark.parametrize(
    "setup",
    [{"transcript": False}, {"worktreePath": "/w"}, {"cwd": "/r/.claude/worktrees/w"}],
    ids=["no transcript", "its own worktree", "in a worktree"],
)
def test_a_job_that_cannot_be_dropped_safely_is_only_respawned(
    keepalive_session: Setup, fake_claude: FakeClaude, setup: dict[str, object]
) -> None:
    ctx = keepalive_session(MISSING, **setup)
    assert doctor_line(ctx)[0].endswith(
        "; `ccs restart demo --fresh` applies the entry in a NEW conversation"
    )
    core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude) == [["respawn", ID]]


@pytest.mark.parametrize(
    ("rm", "why"),
    [
        ({"rc": 1, "stderr": "no"}, "claude did not drop its saved job"),
        ({"ignored": True}, "claude still lists its saved job"),
    ],
)
def test_a_job_claude_keeps_runs_again_as_it_was(
    keepalive_session: Setup, fake_claude: FakeClaude, rm: dict[str, object], why: str
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.set("rm", **rm)
    with pytest.raises(CcError, match=f"demo runs again, but with its old flags: {why}"):
        core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude)[-1] == ["--bg", "--resume", SID]


def test_an_rm_that_fails_but_drops_the_job_is_a_success(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.set("rm", rc=1, stderr="lost the daemon", dropped=True)
    result = core.restart_session(ctx, "demo", pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert_new_flags(lifecycle(fake_claude)[-1])


def test_an_rm_that_times_out_but_drops_the_job_is_a_success(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    remove = Claude.remove

    def slow(claude: Claude, job_id: str) -> Output:
        remove(claude, job_id)
        msg = "cannot read: `claude rm` did not answer"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(Claude, "remove", slow)
    core.restart_session(ctx, "demo", pacing=PACE)
    assert_new_flags(lifecycle(fake_claude)[-1])


def assert_new_flags(start: list[str]) -> None:
    assert start[:3] == ["--bg", "--resume", SID]
    assert start[-4:] == ["--permission-mode", "auto", "--agent", "a:b"]


def test_a_failed_stop_leaves_it_running_and_drops_nothing(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.set("stop", rc=1, stderr="no daemon")
    with pytest.raises(CcError, match="no daemon"):
        core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude) == [["stop", ID]]
    assert supervisor(ctx).tick()["k"][0] != "resume"
    fake_claude.set("stop")
    core.restart_session(ctx, "demo", pacing=PACE)  # running the command again finishes it
    assert_new_flags(lifecycle(fake_claude)[-1])


@pytest.mark.parametrize("step", ["stop", "remove", "start_background"])
def test_ctrl_c_says_how_to_recover_and_the_supervisor_does(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    ctx = keepalive_session(MISSING)
    original = getattr(Claude, step)

    def interrupted(claude: Claude, *args: object) -> None:
        if step != "start_background":
            original(claude, *args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Claude, step, interrupted)
        with pytest.raises(CcError, match="interrupted while restarting demo") as caught:
            core.restart_session(ctx, "demo", pacing=PACE)
    assert f"`ccs resume {SID}`" in str(caught.value)
    assert "run `ccs restart demo` again" in str(caught.value)

    action, reason = supervisor(ctx).tick()["k"]
    assert (action, "resumed" in reason) == ("resume", True), reason
    start = lifecycle(fake_claude)[-1]
    if step == "stop":  # the job is still there: it runs as it was, and doctor still says so
        assert start == ["--bg", "--resume", SID]
        assert doctor_line(ctx)[1]
    else:
        assert_new_flags(start)
    assert keepalive.read_bindings(ctx.paths)["k"].session_id == SID


def test_a_supervisor_tick_during_the_restart_starts_nothing(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It sees the conversation gone, waits for its lock, and then finds it running."""
    ctx = keepalive_session(MISSING)
    remove = Claude.remove
    decided = threading.Event()
    ticks: list[dict[str, tuple[str, str]]] = []
    sup = supervisor(ctx)
    act = sup.act

    def acting(*args: object) -> str:
        decided.set()
        return act(*args)  # pyrefly: ignore[bad-argument-type] passed through

    monkeypatch.setattr(sup, "act", acting)
    tick = threading.Thread(target=lambda: ticks.append(sup.tick()), daemon=True)

    def remove_then_tick(claude: Claude, job_id: str) -> Output:
        done = remove(claude, job_id)
        tick.start()
        assert decided.wait(20)
        return done

    monkeypatch.setattr(Claude, "remove", remove_then_tick)
    core.restart_session(ctx, "demo", pacing=PACE)
    tick.join(20)
    [decisions] = ticks
    assert decisions["k"][0] == "resume"
    assert "already running" in decisions["k"][1]
    assert [a[0] for a in lifecycle(fake_claude)] == ["stop", "rm", "--bg"]


def test_restart_applies_the_entry_on_its_own_account(
    fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    (home / SUB2_DIR).mkdir()
    auth(fake_claude, home, "home")
    auth(fake_claude, home, SUB2_DIR)
    entry_text = (
        f'[[keepalive]]\nkey = "k"\nname = "demo"\ndir = "{tmp_path}"\npermission = "auto"\n'
        'account = "sub2"\n'
    )
    ctx = configured(home, fake_claude, CONFIG + entry_text)
    for name in ("sub1", "sub2"):
        account_ops.account_status(ctx, name)
    trust.grant(tmp_path.resolve(), ctx.paths_for(ctx.account("sub2")))
    for every in (False, True):
        agents_on(fake_claude, [record("demo", cwd=str(tmp_path))], include_all=every)
    folder = home / SUB2_DIR
    (folder / "jobs" / ID).mkdir(parents=True)
    saved = {"sessionId": SID, "cwd": str(tmp_path), "respawnFlags": MISSING}
    (folder / "jobs" / ID / "state.json").write_text(json.dumps(saved))
    (folder / "projects" / "p").mkdir(parents=True)
    (folder / "projects" / "p" / f"{SID}.jsonl").write_text('{"type": "user"}\n')
    keepalive.bind(ctx.paths, "k", core.read_sessions(ctx, include_all=False)[0])
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)

    result = core.restart_session(ctx, "demo", pacing=PACE)

    assert isinstance(result, core.NewResult)
    assert (result.account, result.link) == ("sub2", LINK)
    assert [a[0] for a in lifecycle(fake_claude)] == ["stop", "rm", "--bg"]
    used = {
        str(call["config_dir"])
        for call in fake_claude.calls()
        if isinstance(call["argv"], list) and call["argv"][0] in {"stop", "rm", "--bg"}
    }
    assert used == {str(folder)}


@pytest.mark.parametrize("fresh", [False, True])
def test_a_session_cannot_restart_itself(
    keepalive_session: Setup, fake_claude: FakeClaude, fresh: bool
) -> None:
    """The stop would kill the ccs that has yet to start it again."""
    ctx = keepalive_session(MISSING)
    fake_claude.tools.ps_table(
        f"    1     0 launchd\n 1001     1 claude\n {os.getpid()}  1001 zsh\n"
    )
    with pytest.raises(CcError, match="this ccs runs inside demo"):
        core.restart_session(ctx, "demo", force=True, fresh=fresh, pacing=PACE)
    assert lifecycle(fake_claude) == []


def test_a_session_can_still_respawn_itself(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(RIGHT)
    fake_claude.tools.ps_table(
        f"    1     0 launchd\n 1001     1 claude\n {os.getpid()}  1001 zsh\n"
    )
    core.restart_session(ctx, "demo", force=True, pacing=PACE)
    assert lifecycle(fake_claude) == [["respawn", ID]]


def test_a_refusal_comes_before_the_stop(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    monkeypatch.setattr(core, "ensure_trusted", refuse)
    with pytest.raises(trust.UntrustedError):
        core.restart_session(ctx, "demo", pacing=PACE)
    assert lifecycle(fake_claude) == []


def refuse(*args: object, **kwargs: object) -> None:
    del args, kwargs
    msg = "not trusted"
    raise trust.UntrustedError(msg)


def test_a_start_that_fails_is_finished_by_the_next_resume(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    """Failed after the job is gone, the resume it names uses the entry's flags."""
    ctx = keepalive_session(MISSING)
    fake_claude.set("bg", rc=1, stderr="daemon gone")
    with pytest.raises(CcError, match=rf"its conversation is kept, and `ccs resume {SID}`"):
        core.restart_session(ctx, "demo", pacing=PACE)
    stored = sessions.get(ctx.paths, SID)
    assert stored is not None
    assert stored.argv[-4:] == ("--permission-mode", "auto", "--agent", "a:b")
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    done = core.resume_session(ctx, SID, detach=True, pacing=PACE)
    assert (done.outcome, done.session.session_id) == ("RC connected", SID)
    assert_new_flags(lifecycle(fake_claude)[-1])


def test_a_keepalive_with_no_job_and_no_recorded_options_resumes_as_its_entry_says(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.agents([], include_all=True, before_start=True)
    core.resume_held(ctx, SID, pacing=PACE)
    start = lifecycle(fake_claude)[-1]
    assert start[start.index("--permission-mode") + 1] == "auto"
    assert start[start.index("--agent") + 1] == "a:b"


def entry(permission: str, agent: str = "") -> Keepalive:
    return Keepalive(key="k", name="demo", dir="~", agent=agent, permission=permission)


@pytest.mark.parametrize(
    ("wanted", "flags", "said"),
    [
        (entry("auto"), ("--remote-control=x", "--permission-mode=auto"), ""),
        (entry("danger"), ("--remote-control", "--permission-mode", "bypassPermissions"), ""),
        (entry("auto"), ("--remote-control", "--permission-mode", "auto", "--agent", "z"), ""),
        (entry("settings"), ("--remote-control", "--model", "auto"), ""),
        (
            entry("settings", "a"),
            ("--remote-control", "--dangerously-skip-permissions", "--agent", "z"),
            (
                "saved flags have --dangerously-skip-permissions (its entry: none), "
                "--agent z (its entry: --agent a)"
            ),
        ),
        (entry("auto"), (), "saved flags lack --remote-control --permission-mode auto"),
    ],
)
def test_entry_drift(wanted: Keepalive, flags: tuple[str, ...], said: str) -> None:
    assert core.entry_drift(wanted, flags) == said


def test_an_entry_without_an_agent_keeps_the_sessions(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(MISSING, entry="")
    core.restart_session(ctx, "demo", pacing=PACE)
    start = lifecycle(fake_claude)[-1]
    assert start[start.index("--agent") + 1] == "a:b"
