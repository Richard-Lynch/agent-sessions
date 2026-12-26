"""Issue 316: cancelling a start (Ctrl+C, or a closed terminal) undoes it.

Every test starts a session over the fake tmux (which really runs the pane) and the fake claude,
and sends a real signal to the test process at one step of the start: the signal handler of
`start_undo.cancellable` unwinds the start and undoes it, as it does for the CLI's `new`, `resume`
and bare `ccs`. Nothing here touches a real session or a real tmux server.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from agent_sessions import cli, core, foreground, sessions, start_guard, start_undo
from agent_sessions.claude import process, tmux
from tests import test_tmux_backend
from tests.conftest import FakeClaude, fixture_json
from tests.test_cli import ID, armed, runner
from tests.test_tmux_backend import (
    PACE,
    UUID,
    pane_pid,
    start,
    state,
)


@pytest.fixture
def agents(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Path]:
    """The tmux backend tests' fixture: the agents server's folder, a fixed uuid, a claude."""
    yield from test_tmux_backend.agents_server(fake_claude, monkeypatch, tmp_path)


GIT = shutil.which("git") or "git"
OTHER = "00000000-0000-4000-8000-0000000000e2"


def alive(pid: int) -> bool:
    """Whether `pid` still runs (a pane's process is no child of the test: no zombie)."""
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and ") Z " in stat.read_text():  # Linux: a zombie is gone
            return False
        time.sleep(0.05)
    return True


def signal_self(signum: int = signal.SIGINT) -> None:
    os.kill(os.getpid(), signum)
    time.sleep(1)  # the handler runs at once and raises; the test fails here if it did not


def interrupt(
    monkeypatch: pytest.MonkeyPatch,
    owner: object,
    name: str,
    *,
    after: bool = False,
    signum: int = signal.SIGINT,
) -> None:
    """Make `owner.name` send `signum` to this process just before (or after) it runs."""
    original = getattr(owner, name)

    def wrapper(*args: object, **kwargs: object) -> object:
        if not after:
            signal_self(signum)
        result = original(*args, **kwargs)
        if after:
            signal_self(signum)
        return result

    monkeypatch.setattr(owner, name, wrapper)


def cancelled(
    ctx: core.Context, work: Path, *, detach: bool = True, **extra: object
) -> int | str | None:
    """Run `new` (tmux) under `cancellable` until it is cancelled; the exit code it ends with."""
    request = core.NewRequest(dir=str(work), name="t1", detach=detach, backend="tmux")
    for key, value in extra.items():
        request = core.replace(request, **{key: value})  # pyrefly: ignore[bad-argument-type] shorthand
    with pytest.raises(SystemExit) as ended, start_undo.cancellable(ctx, attach=not detach):
        core.new_session(ctx, request, PACE)
    return ended.value.code


def launch_files(ctx: core.Context) -> list[Path]:
    folder = ctx.paths.state_dir / "launch"
    return sorted(folder.glob("*")) if folder.is_dir() else []


def nothing_left(ctx: core.Context, fake: FakeClaude) -> None:
    """No record, no launch file, no debug file, and no process of a pane this start made."""
    assert sessions.read(ctx.paths) == {}
    assert launch_files(ctx) == []
    assert not ctx.paths.debug_log(UUID).exists()
    panes = state(fake)["panes"] if (fake.tools.root / "tmuxstate.json").exists() else []
    assert isinstance(panes, list)
    for pane in panes:
        assert not alive(int(pane["pid"]))
    assert not [p for p in tmux.Server.named("agents", ctx.tmux_dir).panes() or () if not p.dead]


# Where a start can be interrupted: each is (the function, after it?) in the order a start runs.
STEPS = {
    "after the launch environment, before the record": (core, "_launch_env_file", True),
    "after the record, before the pane": (tmux.Server, "start", False),
    "after the pane exists, before its id is kept": (tmux.Server, "start", True),
    "before claude has registered": (core, "_registered", False),
    "while waiting for the phone link": (core, "_wait_for_rc", False),
    "just before attaching": (core, "_with_pane_attach", False),
}


@pytest.mark.parametrize("step", STEPS)
def test_a_cancel_at_each_step_of_a_tmux_start_leaves_nothing(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    owner, name, after = STEPS[step]
    interrupt(monkeypatch, owner, name, after=after)
    assert cancelled(ctx, agents, detach=step != "just before attaching") == 130
    nothing_left(ctx, fake_claude)
    assert "cancelled" in capsys.readouterr().err


def test_a_cancel_before_anything_was_started_says_nothing_and_exits_130(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupt(monkeypatch, core, "_pin_trust")
    assert cancelled(ctx, agents) == 130
    nothing_left(ctx, fake_claude)


def test_the_session_goes_on_without_the_guard(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug: a start interrupted outside `cancellable` leaves a running session behind."""
    interrupt(monkeypatch, core, "_wait_for_rc")
    request = core.NewRequest(dir=str(agents), name="t1", detach=True, backend="tmux")
    with pytest.raises(KeyboardInterrupt):
        core.new_session(ctx, request, PACE)
    assert alive(pane_pid(fake_claude))
    assert UUID in sessions.read(ctx.paths)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_terminate_or_a_closed_terminal_does_the_same(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
) -> None:
    interrupt(monkeypatch, core, "_wait_for_rc", signum=signum)
    assert cancelled(ctx, agents) == 128 + signum
    nothing_left(ctx, fake_claude)


def test_a_closed_terminal_cannot_stop_the_clean_up(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the terminal gone every write fails: the undo still finishes."""

    class Gone:
        def write(self, _text: str) -> int:
            raise OSError(5, "Input/output error")

        def flush(self) -> None:
            raise OSError(5, "Input/output error")

    interrupt(monkeypatch, core, "_wait_for_rc", signum=signal.SIGHUP)
    monkeypatch.setattr(sys, "stderr", Gone())
    assert cancelled(ctx, agents) == 129
    nothing_left(ctx, fake_claude)


class _Left(BaseException):
    """What `start_guard.leave` raises in a test, where ccs must not really exit."""


def test_a_second_ctrl_c_ends_at_once_and_prints_how_to_stop_it(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    interrupt(monkeypatch, core, "_wait_for_rc")
    left: list[int] = []

    def leave(code: int) -> None:
        left.append(code)
        raise _Left

    monkeypatch.setattr(start_guard, "leave", leave)
    interrupt(monkeypatch, start_undo, "_stop_tmux")  # the second Ctrl+C, during the undo
    with pytest.raises(_Left):
        cancelled(ctx, agents)
    assert left == [130]
    assert f"ccs stop {UUID}" in capsys.readouterr().err
    assert alive(pane_pid(fake_claude))  # ccs ended at once; the session is left, and named


def test_an_error_is_not_a_cancel(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a signal undoes a start: a failure keeps today's behaviour (the record stays)."""

    def refuse(*_args: object, **_kwargs: object) -> object:
        msg = "claude would not register"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "_registered", refuse)
    request = core.NewRequest(dir=str(agents), name="t1", detach=True, backend="tmux")
    with pytest.raises(core.CcError), start_undo.cancellable(ctx, attach=False):
        core.new_session(ctx, request, PACE)
    assert UUID in sessions.read(ctx.paths)


def test_it_never_stops_a_session_it_did_not_start(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session of the same name and folder runs: only the pane this start made goes."""
    other = start(ctx, agents)
    other_uuid = other.session.session_id
    assert other_uuid == UUID
    other_pid = pane_pid(fake_claude)
    monkeypatch.setattr(core, "mint_uuid", lambda: OTHER)
    interrupt(monkeypatch, core, "_wait_for_rc")
    assert cancelled(ctx, agents) == 130
    assert alive(other_pid)
    assert set(sessions.read(ctx.paths)) == {UUID}
    assert OTHER not in {p.uuid for p in tmux.Server.named("agents", ctx.tmux_dir).panes() or ()}


def test_a_pane_it_cannot_show_it_made_is_kept(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pane in the session without this start's tag is not proven its own: nothing is stopped."""
    interrupt(monkeypatch, core, "_wait_for_rc")
    original = tmux.Server.session_panes

    def untagged(self: tmux.Server, name: str) -> tuple[tmux.Pane, ...]:
        return tuple(core.replace(p, uuid="") for p in original(self, name))

    monkeypatch.setattr(tmux.Server, "session_panes", untagged)
    assert cancelled(ctx, agents) == 130
    assert alive(pane_pid(fake_claude))
    assert UUID in sessions.read(ctx.paths)
    err = capsys.readouterr().err
    assert f"ccs stop {UUID}" in err
    assert "kept" in err


def test_a_slow_phone_link_is_not_a_cancel(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    fake_claude.set("interactive", debug_lines=[])  # never connects
    result = start(ctx, agents)
    assert result.outcome != "RC connected"
    assert alive(pane_pid(fake_claude))


# --- a resume goes back to stopped -----------------------------------------------------


def stopped_session(ctx: core.Context, fake: FakeClaude, work: Path) -> sessions.Record:
    start(ctx, work)
    core.stop_session(ctx, "t1", pacing=PACE)
    record = sessions.read(ctx.paths)[UUID]
    transcript = ctx.paths.projects_dir / "-work" / f"{UUID}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type":"user"}\n')
    return record


@pytest.mark.parametrize(
    "step",
    ["after the pane exists, before its id is kept", "while waiting for the phone link"],
)
def test_a_cancelled_resume_goes_back_to_stopped_with_nothing_deleted(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    record = stopped_session(ctx, fake_claude, agents)
    transcript = ctx.paths.projects_dir / "-work" / f"{UUID}.jsonl"
    owner, name, after = STEPS[step]
    interrupt(monkeypatch, owner, name, after=after)
    with pytest.raises(SystemExit) as ended, start_undo.cancellable(ctx, attach=False):
        core.resume_session(ctx, "t1", detach=True, pacing=PACE)
    assert ended.value.code == 130
    assert sessions.read(ctx.paths) == {UUID: record}
    assert transcript.read_text() == '{"type":"user"}\n'
    assert core.observe(ctx, UUID).where is core.Where.STOPPED


def test_a_resume_that_is_not_cancelled_marks_nothing_once_it_is_over(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    stopped_session(ctx, fake_claude, agents)
    with start_undo.cancellable(ctx, attach=True):
        core.resume_session(ctx, "t1", detach=False, pacing=PACE)
        assert sessions.read(ctx.paths)[UUID].unattached  # waiting for the person
    assert not sessions.read(ctx.paths)[UUID].unattached  # the start is over: no mark
    assert alive(pane_pid(fake_claude))


# --- worktrees -------------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(repo.parent), "GIT_CONFIG_GLOBAL": os.devnull}  # ruff: ignore[banned-api] the test's own PATH
    done = subprocess.run(
        [GIT, "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repo(agents: Path, fake_claude: FakeClaude) -> Path:
    (fake_claude.bin_dir / "git").symlink_to(GIT)
    git(agents, "init", "-q", "-b", "main")
    git(agents, "commit", "-q", "--allow-empty", "-m", "first")
    return agents


def worktree_of(repo: Path) -> Path:
    return repo / ".claude" / "worktrees" / "wt1"


def cancel_in_worktree(
    ctx: core.Context,
    fake_claude: FakeClaude,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[], None] = lambda: None,
    pids: list[int] | None = None,
) -> list[int]:
    """Cancel a start with `--worktree wt1` once claude has made it; `before` runs first."""
    original = core._registered
    pids = [] if pids is None else pids

    def after_claude_made_it(*args: object, **kwargs: object) -> object:
        for _ in range(100):
            if worktree_of(repo).exists():
                break
            time.sleep(0.1)
        pids.append(pane_pid(fake_claude))
        before()
        return original(*args, **kwargs)  # type: ignore[arg-type] a pass-through wrapper

    monkeypatch.setattr(core, "_registered", after_claude_made_it)
    interrupt(monkeypatch, core, "_wait_for_rc")
    assert cancelled(ctx, repo, worktree="wt1") == 130
    return pids


def branches(repo: Path) -> list[str]:
    return git(repo, "branch", "--format=%(refname:short)").split()


def test_a_worktree_this_start_made_and_nobody_touched_is_removed(
    ctx: core.Context,
    fake_claude: FakeClaude,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cancel_in_worktree(ctx, fake_claude, repo, monkeypatch)
    assert not worktree_of(repo).exists()
    assert branches(repo) == ["main"]
    nothing_left(ctx, fake_claude)
    assert "removed worktree" in capsys.readouterr().err


@pytest.mark.parametrize(
    "spec",
    [{"worktree_file": "notes.txt"}, {"worktree_file": "ignored.log"}],
    ids=["an untracked file", "an ignored file"],
)
def test_a_worktree_with_a_file_claude_left_is_kept(
    ctx: core.Context,
    fake_claude: FakeClaude,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spec: dict[str, str],
) -> None:
    (repo / ".git" / "info" / "exclude").write_text("*.log\n")
    fake_claude.set("interactive", debug_lines=[], **spec)
    pids = cancel_in_worktree(ctx, fake_claude, repo, monkeypatch)
    assert worktree_of(repo).exists()
    assert "worktree-wt1" in branches(repo)
    err = capsys.readouterr().err
    assert str(worktree_of(repo)) in err
    assert "kept" in err
    assert not alive(pids[0])  # the session itself is stopped all the same
    assert UUID not in sessions.read(ctx.paths)


def test_a_worktree_with_a_commit_is_kept(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def commit() -> None:
        git(worktree_of(repo), "commit", "-q", "--allow-empty", "-m", "work")

    cancel_in_worktree(ctx, fake_claude, repo, monkeypatch, commit)
    assert worktree_of(repo).exists()
    assert "worktree-wt1" in branches(repo)


def test_a_worktree_another_session_has_a_record_in_is_kept(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def another() -> None:
        sessions.commit(
            ctx.paths,
            OTHER,
            sessions.Record(backend=sessions.TMUX, dir=str(worktree_of(repo)), name="other"),
        )

    cancel_in_worktree(ctx, fake_claude, repo, monkeypatch, another)
    assert worktree_of(repo).exists()
    assert "worktree-wt1" in branches(repo)
    assert OTHER in sessions.read(ctx.paths)


def test_a_worktree_and_branch_that_existed_are_never_removed(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(repo, "worktree", "add", "-q", "-b", "worktree-wt1", str(worktree_of(repo)))
    cancel_in_worktree(ctx, fake_claude, repo, monkeypatch)
    assert worktree_of(repo).exists()
    assert "worktree-wt1" in branches(repo)


def test_the_worktree_is_looked_at_only_after_the_process_is_gone(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    original = start_undo._remove_worktree

    pids: list[int] = []

    def check(*args: object, **kwargs: object) -> None:
        seen.append(alive(pids[0]))
        original(*args, **kwargs)  # type: ignore[arg-type] a pass-through wrapper

    monkeypatch.setattr(start_undo, "_remove_worktree", check)
    cancel_in_worktree(ctx, fake_claude, repo, monkeypatch, pids=pids)
    assert seen == [False]


# --- the hand-over to the attach client ---------------------------------------------------------


def test_after_the_client_runs_an_interrupt_is_today_behaviour(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """A Ctrl+C typed once attached is ignored by ccs, and never undoes the session."""
    child = [sys.executable, "-c", "import time; time.sleep(0.6)"]
    with start_undo.cancellable(ctx, attach=True):
        core.new_session(ctx, core.NewRequest(dir=str(agents), name="t1", backend="tmux"), PACE)
        threading_kill = subprocess.Popen(
            [sys.executable, "-c", f"import os,time; time.sleep(0.3); os.kill({os.getpid()}, 2)"]
        )
        assert foreground.run(child, None) == 0
        threading_kill.wait()
    assert alive(pane_pid(fake_claude))
    assert UUID in sessions.read(ctx.paths)
    assert not sessions.read(ctx.paths)[UUID].unattached


def test_a_signal_while_the_client_starts_waits_and_then_meets_todays_handlers(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = core.NewRequest(dir=str(agents), name="t1", backend="tmux")
    with start_undo.cancellable(ctx, attach=True):
        core.new_session(ctx, request, PACE)
        real = subprocess.Popen

        def popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            os.kill(os.getpid(), signal.SIGINT)  # arrives as the client is being started
            time.sleep(0.2)
            return real(*args, **kwargs)  # type: ignore[arg-type] a pass-through wrapper

        monkeypatch.setattr(foreground.subprocess, "Popen", popen)
        assert foreground.run([sys.executable, "-c", "pass"], None) == 0  # the SIGINT is ignored
    assert alive(pane_pid(fake_claude))
    assert not sessions.read(ctx.paths)[UUID].unattached


def test_a_signal_while_the_client_cannot_start_still_cancels(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids: list[int] = []
    request = core.NewRequest(dir=str(agents), name="t1", backend="tmux")

    real = subprocess.Popen

    def popen(argv: list[str], *args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        if argv != ["no-such-client"]:
            return real(argv, *args, **kwargs)  # type: ignore[arg-type] a pass-through wrapper
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.2)
        raise FileNotFoundError

    def attempt() -> None:
        with start_undo.cancellable(ctx, attach=True):
            core.new_session(ctx, request, PACE)
            pids.append(pane_pid(fake_claude))
            monkeypatch.setattr(foreground.subprocess, "Popen", popen)
            foreground.run(["no-such-client"], None)

    with pytest.raises(SystemExit) as ended:
        attempt()
    assert ended.value.code == 130
    assert not alive(pids[0])
    assert sessions.read(ctx.paths) == {}


# --- the background mode --------------------------------------------------------------------


def bg_cancelled(ctx: core.Context, work: Path) -> int | str | None:
    request = core.NewRequest(dir=str(work), name="t1", detach=True, backend="bg")
    with pytest.raises(SystemExit) as ended, start_undo.cancellable(ctx, attach=False):
        core.new_session(ctx, request, PACE)
    return ended.value.code


def stopped(fake: FakeClaude) -> list[str]:
    return [a[1] for a in fake.argvs() if a[0] == "stop"]


def listed(fake: FakeClaude, work: Path, *extra: dict[str, object]) -> None:
    """The jobs claude lists: this start's (just now), and `extra` ones."""
    armed(fake, work)
    mine = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(work.resolve())}
    mine["startedAt"] = int(time.time() * 1000) + 5000
    fake.agents([mine, *extra], include_all=True)


def test_a_cancel_after_claude_printed_the_id_stops_that_job(
    ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    listed(fake_claude, work)
    interrupt(monkeypatch, core, "_await_start")
    assert bg_cancelled(ctx, work) == 130
    assert stopped(fake_claude) == [ID]
    assert sessions.read(ctx.paths) == {}


def test_a_cancel_before_claude_printed_the_id_finds_the_job_by_name_and_time(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    listed(fake_claude, work)
    interrupt(monkeypatch, process.Claude, "start_background", after=True)
    assert bg_cancelled(ctx, work) == 130
    assert stopped(fake_claude) == [ID]
    assert sessions.read(ctx.paths) == {}


def test_when_two_jobs_fit_nothing_is_stopped(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    twin = {**fixture_json("agents_live.json")[0], "id": "0b0b0b0b", "name": "t1"}
    twin.update(cwd=str(work.resolve()), startedAt=int(time.time() * 1000) + 5000, pid=1002)
    listed(fake_claude, work, twin)
    interrupt(monkeypatch, process.Claude, "start_background", after=True)
    assert bg_cancelled(ctx, work) == 130
    assert stopped(fake_claude) == []
    assert "none was stopped" in capsys.readouterr().err


def test_an_older_job_of_the_same_name_is_never_stopped(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    listed(fake_claude, work)
    old = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(work.resolve())}
    fake_claude.agents([old], include_all=True)  # startedAt long ago: not this start's
    interrupt(monkeypatch, process.Claude, "start_background", after=True)
    assert bg_cancelled(ctx, work) == 130
    assert stopped(fake_claude) == []


# --- the CLI ------------------------------------------------------------------------------------


def test_the_cli_new_exits_130_and_says_so(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    interrupt(monkeypatch, core, "_wait_for_rc")
    result = runner.invoke(
        cli.app, ["new", "-d", str(agents), "-n", "t1", "--tmux"], catch_exceptions=False
    )
    assert result.exit_code == 130
    assert sessions.read(ctx.paths) == {}
    assert "cancelled" in result.output


# --- the callers that are not a person at a terminal ----------------------------------------------


def test_no_other_caller_installs_a_handler_or_keeps_a_ledger(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    before = {sig: signal.getsignal(sig) for sig in start_guard.SIGNALS}
    seen: list[start_guard.Ledger | None] = []
    original = core._registered

    def look(*args: object, **kwargs: object) -> object:
        seen.append(start_guard.current())
        assert {sig: signal.getsignal(sig) for sig in start_guard.SIGNALS} == before
        return original(*args, **kwargs)  # type: ignore[arg-type] a pass-through wrapper

    core._registered = look  # type: ignore[assignment] a test double
    try:
        start(ctx, agents)
        core.restart_session(ctx, "t1", pacing=PACE)
    finally:
        core._registered = original
    assert seen == [None, None]
    assert not sessions.read(ctx.paths)[UUID].unattached


def test_a_start_leaves_no_mark_when_it_is_detached(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    with start_undo.cancellable(ctx, attach=False):
        start(ctx, agents)
        assert not sessions.read(ctx.paths)[UUID].unattached


# --- ccs doctor ---------------------------------------------------------------------------------


def doctor_lines(ctx: core.Context) -> list[str]:
    return [line for line in core.doctor(ctx).lines if "never was" in line]


def test_doctor_lists_a_start_that_was_killed_outright(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    sessions.update(
        ctx.paths,
        UUID,
        lambda r: None if r is None else core.replace(r, unattached="2026-12-24T21:51:34+00:00"),
    )
    lines = doctor_lines(ctx)
    assert len(lines) == 1
    assert f"ccs stop {UUID}" in lines[0]
    assert "2026-12-24T21:51:34" in lines[0]
    assert alive(pane_pid(fake_claude))  # it lists, it never stops


def test_doctor_never_lists_a_record_without_the_mark(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    assert doctor_lines(ctx) == []


def test_old_records_without_the_field_still_read(ctx: core.Context) -> None:
    ctx.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    ctx.paths.sessions_file.write_text(
        json.dumps({UUID: {"backend": "tmux", "dir": "/", "name": "x", "argv": [], "since": ""}})
    )
    assert sessions.read(ctx.paths)[UUID].unattached == ""
