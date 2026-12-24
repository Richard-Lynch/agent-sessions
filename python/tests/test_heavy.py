"""Exercise heavy-job execution, queue state, configuration and presentation."""

import contextlib
import errno
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, config, heavy
from agent_sessions.claude.process import ambient_env
from tests.conftest import FakeClaude, fixture_json


# Process helpers: all children have their own process group for reliable cleanup.
@pytest.fixture
def processes(home: Path) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """Start commands with a scratch HOME and reap their process groups."""
    children: list[subprocess.Popen[str]] = []

    def start(
        args: list[str],
        *,
        cwd: Path | None = None,
        extra: dict[str, str] | None = None,
        stderr: int = subprocess.PIPE,
    ) -> subprocess.Popen[str]:
        env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home), **(extra or {})}
        child = subprocess.Popen(
            [sys.executable, "-m", "agent_sessions", "heavy", *args],
            env=env,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
        children.append(child)
        return child

    yield start
    for child in children:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.communicate(timeout=20)


def finish(child: subprocess.Popen[str], data: str | None = None) -> tuple[int, str, str]:
    """Collect a child, with a bounded wait."""
    out, err = child.communicate(input=data, timeout=20)
    err = err or ""
    assert child.returncode is not None
    return child.returncode, out, err


def wait_for(predicate: Callable[[], bool]) -> None:
    """Poll a state change without assuming a scheduling delay."""
    deadline = time.monotonic() + 20
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for state"
        time.sleep(0.05)


def shell(script: str) -> list[str]:
    return ["--", "sh", "-c", script]


def release_path(path: Path) -> Path:
    return path.with_name(path.name + ".release")


def holding(path: Path) -> str:
    """A shell script that says it started, then holds its slot until `release(path)`."""
    gate = release_path(path)
    if not gate.exists():
        os.mkfifo(gate)
    return f"echo started > {shlex.quote(str(path))}; read gate < {shlex.quote(str(gate))} || :"


def release(path: Path) -> None:
    """Let the job held by `holding(path)` end, however slowly it got as far as waiting."""
    gate = release_path(path)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            os.close(os.open(gate, os.O_WRONLY | os.O_NONBLOCK))
        except OSError as error:
            if error.errno != errno.ENXIO:  # ENXIO: the job has not opened its end yet
                raise
            time.sleep(0.05)
        else:
            return
    pytest.fail("the held job never waited for its release")


def hold(start: Callable[..., subprocess.Popen[str]], path: Path) -> subprocess.Popen[str]:
    """Start a job that holds its slot until the test releases it (or the fixture reaps it)."""
    child = start(shell(holding(path)))
    wait_for(path.exists)
    return child


def seen(home: Path) -> heavy.Snapshot:
    return heavy.snapshot(home, slots=config.load_config(home).heavy.slots, exact=False)


def set_slots(home: Path, count: int) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[heavy]\nslots = {count}\n", encoding="utf-8")


CCS = [sys.executable, "-m", "agent_sessions", "heavy"]
Start = Callable[..., subprocess.Popen[str]]
runner = CliRunner()


def quoted(*words: str | Path) -> str:
    return " ".join(shlex.quote(str(w)) for w in words)


def slot_file(home: Path) -> Path:
    return heavy.state_dir(home) / "slot-0.json"


def test_alone(processes: Start, tmp_path: Path) -> None:
    """Exit status, streams, working directory and stdin pass through; no ccs line."""
    assert finish(processes(shell("echo out; echo err >&2; exit 7"))) == (7, "out\n", "err\n")
    code, out, err = finish(processes(shell("pwd; cat"), cwd=tmp_path), "hello\n")
    assert (code, out, err) == (0, f"{tmp_path.resolve()}\nhello\n", "")


def test_signals_and_exec_errors(processes: Start, tmp_path: Path) -> None:
    """The process is the command: its signals, 126 and 127, and no raw word in the message."""
    assert finish(processes(shell("kill -TERM $$")))[0] == -signal.SIGTERM
    code, out, _ = finish(processes(shell("kill -PIPE $$; echo alive")))
    assert code == -signal.SIGPIPE
    assert "alive" not in out
    code, _, err = finish(processes(["--", "ccs-no-such-command"]))
    assert (code, err) == (127, "ccs heavy: ccs-no-such-command: command not found\n")
    path = tmp_path / "not-executable"
    path.write_text("no\n", encoding="utf-8")
    assert finish(processes(["--", str(path)]))[0] == 126


def test_a_blocked_signal_stays_blocked(home: Path) -> None:
    """The signal mask is left alone: what the caller blocked, the command finds blocked."""
    inner = (
        "import signal; print(int(signal.SIGUSR1 in signal.pthread_sigmask(signal.SIG_BLOCK, [])))"
    )
    outer = (
        "import os, signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])\n"
        f"os.execv(sys.executable, [sys.executable, '-m', 'agent_sessions', 'heavy', '--',"
        f" sys.executable, '-c', {inner!r}])\n"
    )
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    done = subprocess.run(
        [sys.executable, "-c", outer],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "1\n")


def test_one_slot_and_secrets(processes: Start, home: Path, tmp_path: Path) -> None:
    """A second job waits and says who holds the slot, never the holder's arguments."""
    a_started, b_started = tmp_path / "a", tmp_path / "b"
    a = processes([*shell(holding(a_started)), "SECRET_TOKEN_123"])
    wait_for(a_started.exists)
    b = processes(shell(f"echo > {quoted(b_started)}"))
    wait_for(lambda: bool(seen(home).waiters))
    assert a.poll() is None
    assert not b_started.exists()
    shown = json.dumps(seen(home).as_json()) + heavy.render(seen(home), time.time())
    on_disk = [
        p.read_text(encoding="utf-8") for p in heavy.state_dir(home).iterdir() if p.is_file()
    ]
    assert all("SECRET_TOKEN_123" not in text for text in (shown, *on_disk))
    release(a_started)
    assert finish(a)[0] == 0
    code, _, err = finish(b)
    assert code == 0
    assert b_started.exists()
    assert "waiting" in err
    assert "sh" in err
    assert "SECRET_TOKEN_123" not in err


def test_a_killed_holder_frees_its_slot_even_with_a_child_left_behind(
    processes: Start, home: Path, tmp_path: Path
) -> None:
    """`kill -9` of the job: its leftover child does not keep the slot."""
    pidfile = tmp_path / "leftover.pid"
    a = processes(shell(f"sleep 600 & echo $! > {quoted(pidfile)}; wait"))
    wait_for(pidfile.exists)
    leftover = int(pidfile.read_text(encoding="utf-8"))
    try:
        assert seen(home).holders[0][1].pid == a.pid
        os.kill(a.pid, signal.SIGKILL)
        a.wait(timeout=20)
        assert finish(processes(["--max-wait", "10", "--", "true"]))[0] == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(leftover, signal.SIGKILL)


def test_a_killed_waiter_does_not_block_the_line(
    processes: Start, home: Path, tmp_path: Path
) -> None:
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: any(p.job.pid == b.pid for p in seen(home).waiters))
    b.kill()
    b.wait(timeout=20)
    c_path = tmp_path / "c"
    c = processes(shell(f"echo > {quoted(c_path)}"))
    release(tmp_path / "a")
    assert finish(a)[0] == 0
    assert finish(c)[0] == 0
    assert c_path.exists()
    assert all(p.job.pid != b.pid for p in seen(home).waiters)


def test_arrival_order(processes: Start, home: Path, tmp_path: Path) -> None:
    """Jobs that queue behind a holder run in the order they arrived (one slot)."""
    log = tmp_path / "log"
    a = hold(processes, tmp_path / "a")
    waiting = []
    for number, letter in enumerate("BCD", 1):
        waiting.append(processes(shell(f"printf {letter} >> {quoted(log)}")))
        wait_for(lambda number=number: len(seen(home).waiters) == number)
    release(tmp_path / "a")
    assert finish(a)[0] == 0
    assert all(finish(child)[0] == 0 for child in waiting)
    assert log.read_text(encoding="utf-8") == "BCD"


def test_terminal_closed(processes: Start, home: Path, tmp_path: Path) -> None:
    """A hangup ends a waiter and a holder alike, and the slot is free."""
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: bool(seen(home).waiters))
    b.send_signal(signal.SIGHUP)
    assert finish(b)[0] == -signal.SIGHUP
    a.send_signal(signal.SIGHUP)
    assert finish(a)[0] == -signal.SIGHUP
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 0


def test_killed_between_taking_a_slot_and_starting(home: Path, tmp_path: Path) -> None:
    """A process that dies holding a slot it has not used yet frees it at once."""
    code = (
        "import sys, time\nfrom pathlib import Path\nfrom agent_sessions import heavy\n"
        "home = Path.home()\njob = heavy.this_job(['x'], home, {})\n"
        "turn = heavy.Turn(heavy.state_dir(home), heavy.Config.load(home), job, heavy.Liveness())\n"
        "assert turn.look() is None\nPath(sys.argv[1]).write_text('taken')\ntime.sleep(30)\n"
    )
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    flag = tmp_path / "taken"
    child = subprocess.Popen([sys.executable, "-c", code, str(flag)], env=env)
    try:
        wait_for(flag.exists)
        assert len(seen(home).holders) == 1
        child.kill()
        child.wait(timeout=20)
        assert not heavy.snapshot(home, exact=True).holders
    finally:
        child.kill()
        child.wait(timeout=20)


def test_a_waiter_that_stopped_answering_is_skipped_until_it_wakes(home: Path) -> None:
    """A suspended waiter at the head does not hold up the others, and keeps its place."""
    directory, live = heavy.state_dir(home), heavy.Liveness()
    cfg = heavy.Config.load(home)
    first = heavy.Turn(directory, cfg, heavy.this_job(["B"], home, {}), live)
    second = heavy.Turn(directory, cfg, heavy.this_job(["C"], home, {}), live)
    third = heavy.Turn(directory, cfg, heavy.this_job(["D"], home, {}), live)
    hold_slot = heavy.Turn(directory, cfg, heavy.this_job(["A"], home, {}), live)
    assert hold_slot.look() is None  # the one slot is taken
    assert first.look() is not None
    assert second.look() is not None
    old = time.time() - heavy.WAITER_STALE - 5
    os.utime(first.path, (old, old))
    waiting = third.look()
    assert waiting is not None
    assert waiting.ahead == 1  # only the answering one counts
    os.utime(first.path)  # it wakes
    assert [p.job.program for p in heavy.line_up(directory, live, prune=False)] == ["B", "C", "D"]
    assert not any(p.stalled for p in heavy.line_up(directory, live, prune=False))
    for turn in (first, second, third):
        turn.leave()


def test_timeout(processes: Start, tmp_path: Path) -> None:
    a = hold(processes, tmp_path / "a")
    target = tmp_path / "should-not-exist"
    assert finish(processes(["--max-wait", "1", "--", "touch", str(target)]))[0] == 75
    assert not target.exists()
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 75
    release(tmp_path / "a")
    assert finish(a)[0] == 0
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 0
    assert finish(processes(["--max-wait", "x", "--", "true"]))[0] == 2


def test_nesting_with_python_subprocess(processes: Start, tmp_path: Path) -> None:
    """A job that runs `ccs heavy` through `subprocess.run` (descriptors closed) cannot deadlock."""
    done = tmp_path / "done"
    inner = f"import subprocess; subprocess.run({[*CCS, '--', 'touch', str(done)]!r}, check=True)"
    code = finish(processes(["--", sys.executable, "-c", inner]))[0]
    assert code == 0
    assert done.exists()


def test_nesting_make_in_make(processes: Start, tmp_path: Path) -> None:
    """`make` calling `make`, each through `ccs heavy`, with one slot."""
    ccs = quoted(*CCS)
    (tmp_path / "Makefile").write_text(
        f"outer:\n\t{ccs} -- $(MAKE) inner\ninner:\n\ttouch done\n", encoding="utf-8"
    )
    assert finish(processes(["--", "make", "-C", str(tmp_path), "outer"]))[0] == 0
    assert (tmp_path / "done").exists()


def test_a_detached_child_queues(processes: Start, tmp_path: Path) -> None:
    """A process that has left the job (reparented) is not nested: it waits like any other."""
    out = tmp_path / "out"
    later = quoted(*CCS, "--max-wait", "1", "--", "true")
    script = f"(sh -c 'sleep 0.5; {later}; echo $? > {out}' &); exec sleep 600"
    holder = processes(shell(script))
    wait_for(out.exists)
    assert out.read_text(encoding="utf-8").strip() == "75"
    holder.kill()


@pytest.mark.parametrize("damage", ["missing", "damaged", "huge-pid", "wrong-types"])
def test_a_missing_or_damaged_record_counts_as_free(
    processes: Start, home: Path, tmp_path: Path, damage: str
) -> None:
    """The limit is not exact if the state is deleted or altered; nothing gets stuck or crashes."""
    a = hold(processes, tmp_path / "a")
    path = slot_file(home)
    if damage == "missing":
        path.unlink()
    else:
        text = {
            "damaged": "{not json",
            "huge-pid": json.dumps({"pid": 10**40, "started": "x", "since": 1, "targets": []}),
            "wrong-types": json.dumps({"pid": True, "started": 5, "since": "x", "targets": 3}),
        }[damage]
        path.write_text(text, encoding="utf-8")
    assert finish(processes(["--max-wait", "5", "--", "true"]))[0] == 0
    release(tmp_path / "a")
    assert finish(a)[0] == 0


def test_the_start_time_does_not_depend_on_tz(processes: Start, tmp_path: Path) -> None:
    """A holder and a waiter under different `TZ` agree it is the same process: no takeover."""
    a_started = tmp_path / "a"
    a = processes(shell(holding(a_started)), extra={"TZ": "Pacific/Auckland"})
    wait_for(a_started.exists)
    waiter = processes(["--max-wait", "1.5", "--", "true"], extra={"TZ": "America/New_York"})
    assert finish(waiter)[0] == 75
    release(a_started)
    assert finish(a)[0] == 0


def test_closed_and_full_stderr_never_stop_the_command(processes: Start, home: Path) -> None:
    """A warning that cannot be written is dropped: the command still runs, at once."""
    (home / ".config/cc").mkdir(parents=True)
    (home / ".config/cc/config.toml").write_text("not valid toml [", encoding="utf-8")
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    closed = subprocess.run(
        [
            "/bin/sh",
            "-c",
            'exec 2>&-; exec "$0" -m agent_sessions heavy -- echo ran',
            sys.executable,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert (closed.returncode, closed.stdout) == (0, "ran\n")
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    with contextlib.suppress(BlockingIOError):
        while True:
            os.write(writer, b"x" * 4096)
    os.set_blocking(writer, True)  # a full pipe that would block a write
    try:
        child = processes(["--", "echo", "ran"], stderr=writer)
        assert finish(child)[:2] == (0, "ran\n")
    finally:
        os.close(reader)
        os.close(writer)


def test_fail_open(processes: Start, home: Path) -> None:
    """A broken state folder or config warns once and runs the command."""
    cc = home / ".local/state/cc"
    cc.parent.mkdir(parents=True)
    cc.write_text("file", encoding="utf-8")
    code, out, err = finish(processes(shell("echo ran; exit 7")))
    assert (code, out) == (7, "ran\n")
    assert err.count("ccs heavy:") == 1
    cc.unlink()
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    for text in ("not valid toml [", "[heavy]\nslots = 0\n"):
        path.write_text(text, encoding="utf-8")
        code, out, err = finish(processes(shell("echo ran; exit 7")))
        assert (code, out) == (7, "ran\n")
        assert err.count("ccs heavy:") == 1


def test_a_state_folder_that_is_a_link_is_not_used(
    processes: Start, home: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    heavy.state_dir(home).parent.mkdir(parents=True)
    heavy.state_dir(home).symlink_to(elsewhere)
    code, out, err = finish(processes(shell("echo ran")))
    assert (code, out) == (0, "ran\n")
    assert err.count("ccs heavy:") == 1
    assert not list(elsewhere.iterdir())


def test_flock_refused_is_a_queue_fault(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_fd: int, _operation: int) -> None:
        raise OSError(38, "no locks available")

    monkeypatch.setattr(heavy.fcntl, "flock", refuse)
    with pytest.raises(heavy.QueueFaultError):
        heavy.acquire(["true"], None, home, {})


def test_slots_and_reduction(processes: Start, home: Path, tmp_path: Path) -> None:
    """Two slots run two jobs; lowering the number waits for the running ones."""
    set_slots(home, 2)
    a, b = hold(processes, tmp_path / "a"), hold(processes, tmp_path / "b")
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 75
    set_slots(home, 1)
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 75
    release(tmp_path / "a")
    assert finish(a)[0] == 0
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 75  # one still runs
    b.kill()
    b.wait(timeout=20)
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 0


def test_listing(
    processes: Start, home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert heavy.dashboard_line(home) == ""
    heavy.show(as_json=False)
    assert "nothing is running" in capsys.readouterr().out
    a = hold(processes, tmp_path / "a")
    assert "heavy jobs: 1 running" in heavy.dashboard_line(home)
    b = processes(["--", "true"])
    wait_for(lambda: bool(seen(home).waiters))
    heavy.show(as_json=False)
    plain = capsys.readouterr().out
    assert "running" in plain
    assert "waiting" in plain
    heavy.show(as_json=True)
    listing = json.loads(capsys.readouterr().out)
    assert listing["slots"] == 1
    assert listing["holders"][0]["command"] == "sh"
    assert listing["waiters"][0]["position"] == 1
    release(tmp_path / "a")
    assert finish(a)[0] == 0
    assert finish(b)[0] == 0


def test_ccs_list_survives_a_bad_record(fake_claude: FakeClaude, home: Path) -> None:
    """The dashboard call can never break `ccs list`, whatever the state holds."""
    fake_claude.agents(fixture_json("agents_live.json"))
    heavy.state_dir(home).mkdir(parents=True)
    slot_file(home).write_text(json.dumps({"pid": 10**40, "started": "x", "since": 1}))
    (heavy.state_dir(home) / "wait-00000000000000000001.json").write_text(
        "\x00\xff", errors="ignore"
    )
    result = runner.invoke(cli.app, ["list", "--plain"])
    assert result.exit_code == 0, result.output
    assert "heavy jobs" not in result.output


def test_ccs_list_shows_the_line_for_a_live_holder(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    _record(home, program="sh")  # this very process holds the slot
    result = runner.invoke(cli.app, ["list", "--plain"])
    assert "heavy jobs: 1 running (sh)" in result.output


def test_state_deleted_while_waiting(processes: Start, home: Path, tmp_path: Path) -> None:
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: bool(seen(home).waiters))
    shutil.rmtree(heavy.state_dir(home))
    assert finish(b)[0] == 0
    release(tmp_path / "a")
    assert finish(a)[0] == 0


def test_labels() -> None:
    """Only a program's name and, with every make option readable, its plain targets."""
    label = heavy.command_label
    assert label(["make", "-j", "4", "check", "TOKEN=abc", "--no-print-directory", "e2e"]) == (
        "make",
        ("check", "e2e"),
    )
    assert label(["/usr/bin/pytest", "-k", "secret"]) == ("pytest", ())
    assert label(["make", "-C", "dir", "test"]) == ("make", ("test",))
    assert label(["make", "--directory=dir", "-s", "test", "-j8"]) == ("make", ("test",))
    for unreadable in (["-sf", "confidential", "check"], ["-Cdir", "check"], ["--eval=x", "check"]):
        assert label(["make", *unreadable]) == ("make", ())
    assert label(["make", "a b", "check"]) == ("make", ())
    assert label(["make", "a", "b", "c", "d"]) == ("make", ("a", "b", "c"))


def test_repo_names(tmp_path: Path) -> None:
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    assert heavy.repo_of(main) == ("main", "")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main}/.git/worktrees/wt\n", encoding="utf-8")
    assert heavy.repo_of(worktree) == ("main", "wt")


def test_config() -> None:
    assert config.parse_config("[heavy]\nslots = 3").heavy.slots == 3
    assert config.parse_config("").heavy.slots == 1
    for text in ("[heavy]\nslots = 0", '[heavy]\nslots = "x"', "[heavy]\nfoo = 1"):
        with pytest.raises(config.ConfigError):
            config.parse_config(text)


def test_help_and_registration(processes: Start) -> None:
    assert "heavy" in cli.COMMANDS
    code, out, _ = finish(processes(["--help"]))
    assert code == 0
    assert "usage: ccs heavy" in out


def _record(home: Path, **fields: object) -> None:
    """Write a slot record by hand, for this very process: as an old or altered one would be."""
    directory = heavy.state_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    me = os.getpid()
    job = {"pid": me, "started": heavy.started_text(me), "since": time.time(), "targets": []}
    slot_file(home).write_text(json.dumps({**job, **fields}), encoding="utf-8")


def test_a_stored_record_cannot_reach_a_terminal_raw(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control characters, line breaks and a huge name in a record are cleaned when it is read."""
    evil = "x\x1b]0;owned\x07\nfake line\r\x00" + "A" * 5000
    _record(
        home, session=evil, repo=evil, worktree=evil, program="pro\x1b[2Jg", targets=[evil, "ok"]
    )
    heavy.show(as_json=False)
    plain = capsys.readouterr().out
    heavy.show(as_json=True)
    as_json = capsys.readouterr().out
    line = heavy.dashboard_line(home)
    for text in (plain, line, as_json):
        assert not any(c in text for c in ("\x1b", "\x07", "\r", "\x00", "\\u001b"))
        assert "A" * 100 not in text
    assert "AAAA" in plain
    assert plain.count("\n") == 2


HOSTILE = [
    "TOKEN=a/hunter2",
    "TOKEN=hunter2 x",
    "TOKEN=hun\nter2",
    "TOK\x1bEN=hunter2",
    "/d=hunter2/make",
]


@pytest.mark.parametrize("word", HOSTILE)
def test_no_part_of_a_hostile_word_is_kept(processes: Start, home: Path, word: str) -> None:
    """As the program or as a make argument: not on disk, in any output, in stderr or in JSON."""
    assert heavy.command_label([word, "x"]) == ("command", ())
    for argv in (
        ["make", word, "check"],
        ["make", "-C", word, "check"],
        ["make", "-f", word, "check"],
    ):
        assert heavy.command_label(argv) == ("make", ("check",)), argv
    for argv in (["make", f"-C{word}", "check"], ["make", f"--directory={word}x", "check"]):
        assert heavy.command_label(argv)[1] in {(), ("check",)}
    code, out, err = finish(processes(["--", word, "true"]))
    assert code == 127
    assert "ter2" not in out + err
    assert "TOK" not in out + err
    on_disk = [
        p.read_text(encoding="utf-8") for p in heavy.state_dir(home).iterdir() if p.is_file()
    ]
    _record(home, program=word, targets=[word, "ok"], session="s")  # an altered record, read back
    shown = json.dumps(seen(home).as_json()) + heavy.render(seen(home), time.time())
    shown += heavy.dashboard_line(home)
    for text in (shown, *on_disk):
        assert "ter2" not in text
        assert "TOK" not in text


def test_state_files_are_private(processes: Start, home: Path) -> None:
    assert finish(processes(["--", "true"]))[0] == 0
    directory = heavy.state_dir(home)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir())


# --- in this process (no exec): the paths the real-process tests above cannot be measured on ------


@pytest.fixture
def inline(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[str]]]:
    """`heavy.main` here: `exec` is recorded instead of done, and waiting is quick."""
    ran: list[list[str]] = []
    monkeypatch.setattr(heavy.os, "execvpe", lambda _file, argv, _env: ran.append(list(argv)))
    monkeypatch.setattr(heavy, "POLL", 0.01)
    saved = [signal.getsignal(n) for n in (signal.SIGPIPE, signal.SIGXFSZ)]
    yield ran
    for number, handler in zip((signal.SIGPIPE, signal.SIGXFSZ), saved, strict=True):
        signal.signal(number, handler)


def test_main_takes_a_slot_then_runs_and_waits_for_the_next(
    inline: list[list[str]], home: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    heavy.main(["--", "make", "check"])
    assert inline == [["make", "check"]]
    assert heavy.snapshot(home).holders[0][1].command == "make check"  # this process holds it
    with pytest.raises(SystemExit) as stopped:
        heavy.main(["--max-wait", "0.05", "--", "true"])
    assert stopped.value.code == heavy.EXIT_TIMEOUT
    assert "waiting for a free slot" in capfd.readouterr().err
    assert inline == [["make", "check"]]


def test_main_runs_at_once_inside_a_holder(
    inline: list[list[str]], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(home, program="make")
    monkeypatch.setattr(heavy, "_ancestors", lambda: {os.getpid()})
    heavy.main(["--", "true"])
    assert inline == [["true"]]


def test_a_slot_that_frees_while_waiting_starts_the_job(
    inline: list[list[str]],
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _record(home)
    calls: list[float] = []

    def free_after_two(seconds: float) -> None:
        calls.append(seconds)
        if len(calls) == 2:  # the third look finds it free
            slot_file(home).unlink()

    monkeypatch.setattr(heavy.time, "sleep", free_after_two)
    heavy.main(["--", "true"])
    assert inline == [["true"]]
    assert "a slot is free after" in capfd.readouterr().err


def test_usage_errors_and_help(home: Path, capfd: pytest.CaptureFixture[str]) -> None:
    for args in (["--nope"], ["--max-wait"], ["--max-wait", "x"], ["--max-wait=-1", "true"]):
        with pytest.raises(SystemExit) as stopped:
            heavy.main(args)
        assert stopped.value.code == heavy.EXIT_USAGE
    capfd.readouterr()
    with pytest.raises(SystemExit) as helped:
        heavy.main(["-h"])
    assert helped.value.code == 0
    assert heavy.parse(["--max-wait=2", "--json", "--", "a"]) == heavy.Parsed(
        ["a"], 2.0, as_json=True
    )


def test_exec_errors_never_name_the_raw_word(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(heavy, "acquire", lambda *_args: None)  # as if a slot were free
    for word, code in (("TOKEN=hunter2", 127), (str(tmp_path), 126)):
        with pytest.raises(SystemExit) as stopped:
            heavy.launch([word])
        assert stopped.value.code == code
    assert "hunter2" not in capfd.readouterr().err


def test_a_fault_is_a_warning_and_the_command_runs(
    inline: list[list[str]], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object) -> None:
        msg = "boom"
        raise heavy.QueueFaultError(msg)

    monkeypatch.setattr(heavy, "acquire", broken)
    heavy.launch(["true"])
    assert inline == [["true"]]
    assert capfd.readouterr().err.count("not working") == 1


def test_an_interrupt_while_waiting_ends_as_a_signal(
    home: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*_args: object) -> None:
        raise KeyboardInterrupt

    killed: list[int] = []
    monkeypatch.setattr(heavy, "acquire", interrupted)
    monkeypatch.setattr(heavy.os, "kill", lambda _pid, number: killed.append(number))
    monkeypatch.setattr(heavy.signal, "signal", lambda *_args: None)
    with pytest.raises(SystemExit):
        heavy.launch(["true"])
    assert killed == [signal.SIGINT]
    assert "interrupted" in capfd.readouterr().err


def test_say_never_raises(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heavy.sys, "stderr", None)
    heavy.say("no stderr")

    def closed(*_args: object) -> None:
        raise OSError(errno.EBADF, "closed")

    monkeypatch.setattr(heavy, "select", SimpleNamespace(select=closed))
    heavy.say("a closed descriptor")


def test_the_listing_survives_a_bad_config_and_a_linked_folder(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".config/cc").mkdir(parents=True)
    (home / ".config/cc/config.toml").write_text("not valid [", encoding="utf-8")
    heavy.state_dir(home).parent.mkdir(parents=True)
    heavy.state_dir(home).symlink_to(tmp_path)
    heavy.show(as_json=True)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["holders"] == []
    assert heavy.dashboard_line(home) == ""


def test_start_times_fall_back_to_ps_with_a_fixed_environment(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_env: list[dict[str, str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        assert isinstance(env, dict)
        seen_env.append(env)
        pid = command[-1]
        if pid == "1":
            return subprocess.CompletedProcess(command, 0, "Thu Dec 24 10:33:41 2026 Ss+\n", "")
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(heavy, "_proc_available", lambda: False)
    monkeypatch.setattr(heavy.subprocess, "run", fake_run)
    monkeypatch.setattr(heavy.shutil, "which", lambda _name: "/bin/ps")
    assert heavy.started_text(1) == "ps:Thu Dec 24 10:33:41 2026"
    monkeypatch.setattr(
        heavy, "_pid_exists", lambda _pid: False
    )  # not the real pid 2 (Linux has it)
    assert heavy.started_text(2) is None  # `ps` found nothing and there is no such process
    monkeypatch.setattr(heavy, "_pid_exists", lambda _pid: True)
    with pytest.raises(heavy.QueueFaultError):  # nothing from `ps` for a process that exists
        heavy.started_text(2)
    assert seen_env[0]["TZ"] == "UTC"
    assert seen_env[0]["LC_ALL"] == "C"
    monkeypatch.setattr(heavy.shutil, "which", lambda _name: None)
    with pytest.raises(heavy.QueueFaultError):
        heavy.started_text(1)


def test_an_unreaped_child_is_gone(home: Path) -> None:
    """A killed job whose parent has not reaped it (a zombie) no longer holds its slot."""
    child = subprocess.Popen(["/bin/sleep", "30"])
    try:
        job = heavy.this_job(["x"], home, {})
        job = replace(job, pid=child.pid, started=heavy.started_text(child.pid) or "")
        assert heavy.Liveness().alive(job)
        child.kill()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # dead, still not reaped
        assert heavy._pid_exists(child.pid)
        assert heavy.started_text(child.pid) is None
        assert not heavy.Liveness().alive(job)
    finally:
        child.kill()
        child.wait(timeout=20)


def plant_hostile_records(home: Path, tmp_path: Path) -> list[Path]:
    """A pipe and a link to a file, each named like a slot's record, made afresh."""
    directory = heavy.state_dir(home)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    for name in ("slot-0.json", "slot-1.json"):
        (directory / name).unlink(missing_ok=True)
    os.mkfifo(directory / "slot-0.json")
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    (directory / "slot-1.json").symlink_to(real)
    return [directory / "slot-0.json", directory / "slot-1.json"]


def run_python(code: str, home: Path) -> subprocess.CompletedProcess[str]:
    """`code` in its own process under a time limit: a hang fails the test, it does not stop it."""
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_a_pipe_or_a_link_named_like_a_record_cannot_hang_anything(
    processes: Start, home: Path, tmp_path: Path
) -> None:
    """The reader, `ccs heavy` and the `ccs list` line, each in a process under a time limit."""
    pipe, link = plant_hostile_records(home, tmp_path)
    read = run_python(
        "from pathlib import Path; from agent_sessions import heavy; "
        f"print([heavy._read(Path(p)) for p in {[str(pipe), str(link)]!r}])",
        home,
    )
    assert (read.returncode, read.stdout) == (0, "[None, None]\n")
    assert finish(processes(["--max-wait", "5", "--", "true"]))[0] == 0
    plant_hostile_records(home, tmp_path)  # the run above replaced the pipe with its own record
    code = (
        "from pathlib import Path; from agent_sessions import heavy; "
        "print(repr(heavy.dashboard_line(Path.home())))"
    )
    done = run_python(code, home)
    assert (done.returncode, done.stdout) == (0, "''\n")


def test_a_config_edit_during_the_read_is_seen_next_time(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text("[heavy]\nslots = 1\n", encoding="utf-8")
    real = heavy.load_config

    def edit_while_reading(where: Path) -> config.Config:
        loaded = real(where)
        path.write_text("[heavy]\nslots = 3\n", encoding="utf-8")
        os.utime(path, ns=(1, 1))  # a time stamp unlike any before
        return loaded

    monkeypatch.setattr(heavy, "load_config", edit_while_reading)
    cfg = heavy.Config.load(home)
    assert cfg.slots == 1
    cfg.refresh()
    assert cfg.slots == 3
