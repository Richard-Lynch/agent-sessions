"""Exercise heavy-job execution, queue state, configuration and presentation."""

import contextlib
import errno
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from agent_sessions import cli, config, heavy
from agent_sessions.claude.process import ambient_env


# Process helpers: all children have their own process group for reliable cleanup.
@pytest.fixture
def processes(home: Path) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """Start commands with a scratch HOME and reap their process groups."""
    children: list[subprocess.Popen[str]] = []

    def start(
        args: list[str], *, cwd: Path | None = None, extra: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home), **(extra or {})}
        child = subprocess.Popen(
            [sys.executable, "-m", "agent_sessions", "heavy", *args],
            env=env,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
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


def hold(start: Callable[..., subprocess.Popen[str]], path: Path) -> subprocess.Popen[str]:
    child = start(shell(f"echo started > {shlex.quote(str(path))}; exec sleep 3"))
    wait_for(path.exists)
    return child


def seen(home: Path) -> heavy.Snapshot:
    snapshot = heavy.snapshot(home, slots=config.load_config(home).heavy.slots, exact=False)
    assert snapshot is not None
    return snapshot


def set_slots(home: Path, count: int) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[heavy]\nslots = {count}\n", encoding="utf-8")


# Execution preserves the calling process's normal interface.
def test_alone(processes: Callable[..., subprocess.Popen[str]], tmp_path: Path) -> None:
    """Exit status, streams, working directory and stdin pass through."""
    assert finish(processes(shell("echo out; echo err >&2; exit 7"))) == (7, "out\n", "err\n")
    code, out, err = finish(processes(shell("pwd; cat"), cwd=tmp_path), "hello\n")
    assert (code, out, err) == (0, f"{tmp_path.resolve()}\nhello\n", "")


def test_signals_and_exec_errors(
    processes: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    """Signals and exec errors have shell-compatible statuses."""
    assert finish(processes(shell("kill -TERM $$")))[0] == -signal.SIGTERM
    code, out, _ = finish(processes(shell("kill -PIPE $$; echo alive")))
    assert code == -signal.SIGPIPE
    assert "alive" not in out
    code, _, err = finish(processes(["--", "ccs-command-that-does-not-exist"]))
    assert code == 127
    assert "ccs heavy:" in err
    path = tmp_path / "not-executable"
    path.write_text("no\n", encoding="utf-8")
    assert finish(processes(["--", str(path)]))[0] == 126


def test_one_slot_and_secrets(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """A second job waits without disclosing the first job's arguments."""
    a_started, b_started = tmp_path / "a", tmp_path / "b"
    a = processes(
        [*shell(f"echo > {shlex.quote(str(a_started))}; exec sleep 3"), "SECRET_TOKEN_123"]
    )
    wait_for(a_started.exists)
    b = processes(shell(f"echo > {shlex.quote(str(b_started))}"))
    wait_for(lambda: bool(seen(home).waiters))
    assert a.poll() is None
    assert not b_started.exists()
    snapshot = seen(home)
    assert "SECRET_TOKEN_123" not in json.dumps(snapshot.as_json())
    assert "SECRET_TOKEN_123" not in heavy.render(snapshot, time.time())
    for path in heavy.state_dir(home).rglob("*"):
        if path.is_file():
            assert "SECRET_TOKEN_123" not in path.read_text(encoding="utf-8")
    assert finish(a)[0] == 0
    code, _, err = finish(b)
    assert code == 0
    assert b_started.exists()
    assert "waiting" in err
    assert "sh" in err
    assert "SECRET_TOKEN_123" not in err


def test_killed_holder_with_inherited_lock(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """A dead holder's surviving child cannot retain its slot."""
    pidfile = tmp_path / "leftover.pid"
    a = processes(shell(f"sleep 8 & echo $! > {shlex.quote(str(pidfile))}; wait"))
    wait_for(pidfile.exists)
    leftover = int(pidfile.read_text(encoding="utf-8"))
    try:
        snapshot = seen(home)
        job = snapshot.holders[0][1]
        assert job is not None
        assert job.pid == a.pid
        os.kill(job.pid, signal.SIGKILL)
        a.wait(timeout=20)
        started = time.monotonic()
        assert finish(processes(["--max-wait", "10", "--", "true"]))[0] == 0
        assert time.monotonic() - started < 4  # the leftover sleep still runs for seconds
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(leftover, signal.SIGKILL)


def test_dead_waiter_is_pruned(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """A killed waiter does not prevent the next job from taking a slot."""
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: any(p.job.pid == b.pid for p in seen(home).waiters))
    b.kill()
    b.wait(timeout=20)
    wait_for(lambda: all(p.job.pid != b.pid for p in seen(home).waiters))
    c_path = tmp_path / "c"
    c = processes(shell(f"echo > {shlex.quote(str(c_path))}"))
    assert finish(a)[0] == 0
    assert finish(c)[0] == 0
    assert c_path.exists()
    assert all(p.job.pid != b.pid for p in seen(home).waiters)


def test_fifo(home: Path) -> None:
    """Live tickets are ordered and an earlier ticket blocks later ones."""
    directory = heavy.state_dir(home)
    directory.mkdir(parents=True)
    jobs = [heavy.this_job([name], home, {}) for name in ("B", "C", "D")]
    waiters: list[heavy._Waiter] = []
    try:
        waiters.extend(heavy._register(directory, job) for job in jobs)
        places = heavy.line_up(directory, mine=None, prune=True, now=time.time())
        assert [p.job.program for p in places] == ["B", "C", "D"]
        cfg = heavy._Config.load(home)
        reuse = heavy._Reuse(exact=False)
        _, blocked = heavy._try_take(directory, cfg, waiters[1], jobs[1], reuse)
        assert isinstance(blocked, heavy.Waiting)
        assert blocked.ahead == 1
        _, first = heavy._try_take(directory, cfg, waiters[0], jobs[0], reuse)
        assert isinstance(first, heavy.Slot)
        os.close(first.fd)
        waiters.pop(0)
        _, second = heavy._try_take(directory, cfg, waiters[0], jobs[1], reuse)
        assert isinstance(second, heavy.Slot)
        os.close(second.fd)
        waiters.pop(0)
        _, third = heavy._try_take(directory, cfg, waiters[0], jobs[2], reuse)
        assert isinstance(third, heavy.Slot)
        os.close(third.fd)
        waiters.pop(0)
    finally:
        for waiter in waiters:
            waiter.leave()


def test_fifo_in_order_of_arrival(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """Jobs that queue behind a holder run in the order they arrived."""
    log = tmp_path / "log"
    a = hold(processes, tmp_path / "a")
    waiting = []
    for number, letter in enumerate("BCD", 1):
        waiting.append(processes(shell(f"printf {letter} >> {shlex.quote(str(log))}")))
        wait_for(lambda number=number: len(seen(home).waiters) == number)
    assert finish(a)[0] == 0
    assert all(finish(child)[0] == 0 for child in waiting)
    assert log.read_text(encoding="utf-8") == "BCD"


def test_terminal_closed_frees_slots_and_places(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """A hangup (the terminal closed) ends a waiter and a holder alike, and the line moves on."""
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: bool(seen(home).waiters))
    b.send_signal(signal.SIGHUP)
    assert finish(b)[0] == -signal.SIGHUP
    a.send_signal(signal.SIGHUP)
    assert finish(a)[0] == -signal.SIGHUP
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 0
    assert not seen(home).waiters


def test_killed_between_taking_a_slot_and_starting(home: Path, tmp_path: Path) -> None:
    """A process that dies holding a slot it has not used yet frees it at once."""
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from agent_sessions import heavy\n"
        "home = Path.home()\n"
        "cfg, job = heavy._Config.load(home), heavy.this_job(['x'], home, {})\n"
        "_, found = heavy._try_take(heavy.state_dir(home), cfg, None, job, heavy._Reuse())\n"
        "assert isinstance(found, heavy.Slot)\n"
        "Path(sys.argv[1]).write_text('taken')\n"
        "time.sleep(30)\n"
    )
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    flag = tmp_path / "taken"
    child = subprocess.Popen([sys.executable, "-c", code, str(flag)], env=env)
    try:
        wait_for(flag.exists)
        directory = heavy.state_dir(home)
        busy = heavy.slot_states(directory, 1, heavy._Reuse(), time.time())
        assert [s.state for s in busy] == ["busy"]
        child.kill()
        child.wait(timeout=20)
        freed = heavy.slot_states(directory, 1, heavy._Reuse(), time.time())
        assert [s.state for s in freed] == ["free"]
    finally:
        child.kill()
        child.wait(timeout=20)


def test_a_waiter_that_stopped_answering_is_skipped_until_it_wakes(home: Path) -> None:
    """A suspended waiter (Ctrl+Z, a closed laptop) at the head does not hold up the others."""
    directory = heavy.state_dir(home)
    directory.mkdir(parents=True)
    first = heavy._register(directory, heavy.this_job(["B"], home, {}))
    second = heavy._register(directory, heavy.this_job(["C"], home, {}))
    cfg, reuse = heavy._Config.load(home), heavy._Reuse(exact=False)
    try:
        old = time.time() - heavy.WAITER_STALE - 5
        os.utime(first.path, (old, old))
        taken, found = heavy._try_take(
            directory, cfg, second, heavy.this_job(["C"], home, {}), reuse
        )
        assert isinstance(found, heavy.Slot)
        assert taken is None
        os.close(found.fd)
        first.beat(time.monotonic() + 10)  # it wakes: its place is still the oldest
        places = heavy.line_up(directory, mine=None, prune=False, now=time.time())
        assert [p.job.program for p in places] == ["B"]
        assert not places[0].stalled
    finally:
        first.leave()
        second.leave()


def test_locks_that_do_not_work_are_a_queue_fault_not_a_blocked_command(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file system without `flock` makes `acquire` fail, which `launch` turns into running."""

    def refuse(_fd: int, _operation: int) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(heavy.fcntl, "flock", refuse)
    with pytest.raises(heavy.QueueFaultError):
        heavy.acquire(["true"], None, home, {})


def test_timeout(processes: Callable[..., subprocess.Popen[str]], tmp_path: Path) -> None:
    """Timeouts do not launch the command and zero permits an immediately free slot."""
    a = hold(processes, tmp_path / "a")
    target = tmp_path / "should-not-exist"
    started = time.monotonic()
    assert finish(processes(["--max-wait", "1", "--", "touch", str(target)]))[0] == 75
    assert time.monotonic() - started < 5
    assert not target.exists()
    started = time.monotonic()
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 75
    assert time.monotonic() - started < 3
    assert finish(a)[0] == 0
    assert finish(processes(["--max-wait", "0", "--", "true"]))[0] == 0
    assert finish(processes(["--max-wait", "x", "--", "true"]))[0] == 2


def test_nesting_and_stale_markers(
    processes: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    """A genuine inherited slot permits nesting; stale marker strings do not."""
    nested = tmp_path / "nested"
    started = time.monotonic()
    inner = shlex.join(
        [sys.executable, "-m", "agent_sessions", "heavy", "--", "touch", str(nested)]
    )
    assert finish(processes(shell(f"exec {inner}")))[0] == 0
    assert nested.exists()
    assert time.monotonic() - started < 15
    marker = tmp_path / "marker"
    assert finish(processes(shell(f'echo "$CCS_HEAVY_SLOT" > {shlex.quote(str(marker))}')))[0] == 0
    old_marker = marker.read_text(encoding="utf-8").strip()
    assert old_marker
    a = hold(processes, tmp_path / "a")
    for value in ("5:1:1:slot-0.lock", old_marker):
        assert (
            finish(processes(["--max-wait", "1", "--", "true"], extra={"CCS_HEAVY_SLOT": value}))[0]
            == 75
        )
    assert finish(a)[0] == 0


def test_fail_open(processes: Callable[..., subprocess.Popen[str]], home: Path) -> None:
    """A broken state directory or config warns and runs the command."""
    cc = home / ".local/state/cc"
    cc.parent.mkdir(parents=True)
    cc.write_text("file", encoding="utf-8")
    code, out, err = finish(processes(shell("echo ran; exit 7")))
    assert (code, out) == (7, "ran\n")
    assert err.count("ccs heavy:") == 1
    assert "queue" in err
    cc.unlink()
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    for text in ("not valid toml [", "[heavy]\nslots = 0\n"):
        path.write_text(text, encoding="utf-8")
        code, out, err = finish(processes(shell("echo ran; exit 7")))
        assert (code, out) == (7, "ran\n")
        assert err.count("ccs heavy:") == 1
        assert "queue" in err


def test_slots_and_reduction(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """Two holders fill two slots, and reducing the limit accounts for both."""
    set_slots(home, 2)
    a = hold(processes, tmp_path / "a")
    b = hold(processes, tmp_path / "b")
    assert a.poll() is None
    assert b.poll() is None
    directory = heavy.state_dir(home)
    job = heavy.this_job(["true"], home, {})
    cfg = heavy._Config.load(home)
    reuse = heavy._Reuse(exact=False)
    waiter: heavy._Waiter | None = None
    try:
        waiter, found = heavy._try_take(directory, cfg, waiter, job, reuse)
        assert isinstance(found, heavy.Waiting)
        assert found.busy == 2
        set_slots(home, 1)
        waiter, found = heavy._try_take(directory, cfg, waiter, job, reuse)
        assert isinstance(found, heavy.Waiting)
        assert found.busy == 2
        assert finish(a)[0] == 0
        assert b.poll() is None
        waiter, found = heavy._try_take(directory, cfg, waiter, job, reuse)
        assert isinstance(found, heavy.Waiting)
        assert found.busy == 1
        assert finish(b)[0] == 0
        waiter, found = heavy._try_take(directory, cfg, waiter, job, reuse)
        assert isinstance(found, heavy.Slot)
        os.close(found.fd)
    finally:
        if waiter is not None:
            waiter.leave()


def test_listing(
    processes: Callable[..., subprocess.Popen[str]],
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Plain, JSON and dashboard views reflect holders and waiters."""
    assert heavy.dashboard_line(home) == ""
    heavy.state_dir(home).mkdir(parents=True)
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
    assert "sh" in plain
    assert "waiting" in plain
    heavy.show(as_json=True)
    listing = json.loads(capsys.readouterr().out)
    assert listing["slots"] == 1
    assert listing["holders"][0]["command"] == "sh"
    assert listing["waiters"][0]["position"] == 1
    assert finish(a)[0] == 0
    assert finish(b)[0] == 0


def test_state_deleted_while_waiting(
    processes: Callable[..., subprocess.Popen[str]], home: Path, tmp_path: Path
) -> None:
    """Deleting the queue while waiting does not prevent the waiter from running."""
    a = hold(processes, tmp_path / "a")
    b = processes(["--", "true"])
    wait_for(lambda: bool(seen(home).waiters))
    shutil.rmtree(heavy.state_dir(home))
    assert finish(b)[0] == 0
    assert finish(a)[0] == 0


# Pure parsing and registration need no queue processes.
def test_labels_and_repositories(tmp_path: Path) -> None:
    """Only safe make targets and repository names appear in labels."""
    assert heavy.command_label(
        ["make", "-j", "4", "check", "TOKEN=abc", "--no-print-directory", "e2e"]
    ) == ("make", ("check", "e2e"))
    assert heavy.command_label(["/usr/bin/pytest", "-k", "secret"]) == ("pytest", ())
    assert heavy.command_label(["make", "-C", "dir", "test"]) == ("make", ("test",))
    assert heavy.command_label(["make", "a b", "$(x)", "a", "b", "c", "d"]) == (
        "make",
        ("a", "b", "c"),
    )
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    assert heavy.repo_of(main) == ("main", "")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main}/.git/worktrees/wt\n", encoding="utf-8")
    assert heavy.repo_of(worktree) == ("main", "wt")


def test_config() -> None:
    """Heavy slots default to one and reject invalid or unknown settings."""
    assert config.parse_config("[heavy]\nslots = 3").heavy.slots == 3
    assert config.parse_config("").heavy.slots == 1
    for text in ("[heavy]\nslots = 0", '[heavy]\nslots = "x"', "[heavy]\nfoo = 1"):
        with pytest.raises(config.ConfigError):
            config.parse_config(text)


def test_help_and_registration(processes: Callable[..., subprocess.Popen[str]]) -> None:
    """The CLI registers heavy and provides its usage."""
    assert "heavy" in cli.COMMANDS
    code, out, _ = finish(processes(["--help"]))
    assert code == 0
    assert "usage: ccs heavy" in out


def _record(home: Path, **fields: object) -> None:
    """Write a slot record by hand, as an old or altered one would be, and mark the slot held."""
    directory = heavy.state_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    job = {"pid": os.getpid(), "since": time.time(), "targets": [], **fields}
    (directory / "slot-0.json").write_text(json.dumps(job), encoding="utf-8")


def test_a_stored_record_cannot_reach_a_terminal_raw(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control characters, line breaks and a huge name in a record are cleaned when it is read."""
    evil = "x\x1b]0;owned\x07\nfake line\r\x00" + "A" * 5000
    _record(
        home, session=evil, repo=evil, worktree=evil, program="pro\x1b[2Jg", targets=[evil, "ok"]
    )
    fd = os.open(heavy.state_dir(home) / "slot-0.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)  # a live holder: this process, so its pid exists
    try:
        heavy.show(as_json=False)
        plain = capsys.readouterr().out
        heavy.show(as_json=True)
        as_json = capsys.readouterr().out
        line = heavy.dashboard_line(home)
    finally:
        os.close(fd)
    for text in (plain, line):
        assert "\x1b" not in text
        assert "\x07" not in text
        assert "\r" not in text
        assert "\x00" not in text
        assert "A" * 100 not in text
    assert "AAAA" in plain
    assert plain.count("\n") == 2  # the slots line and one holder line: no injected line
    assert "\x1b" not in json.loads(as_json)["holders"][0]["session"]
    assert "\\u001b" not in as_json
    assert "A" * 100 not in as_json


def test_a_secret_looking_first_word_is_never_stored_or_shown(
    processes: Callable[..., subprocess.Popen[str]], home: Path
) -> None:
    """`NAME=value` is not found as a program, as without ccs, and no record or output names it."""
    secret = "TOKEN=hunter2" + "-secret"  # a made-up value: not a password
    assert heavy.command_label([secret, "make"]) == ("command", ())
    assert heavy.command_label(["/x/" + secret, "check"]) == ("command", ())
    assert finish(processes(["--", secret, "true"]))[0] == 127
    for path in heavy.state_dir(home).rglob("*"):
        if path.is_file():  # the run took a slot and wrote its record before the exec failed
            assert "hunter2" not in path.read_text(encoding="utf-8")
    _record(home, program=secret)  # an old or altered record is cleaned when read
    fd = os.open(heavy.state_dir(home) / "slot-0.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        shown = json.dumps(seen(home).as_json()) + heavy.render(seen(home), time.time())
        assert "hunter2" not in shown
        assert heavy.dashboard_line(home).count("hunter2") == 0
    finally:
        os.close(fd)


def test_state_files_are_private(
    processes: Callable[..., subprocess.Popen[str]], home: Path
) -> None:
    """The folder is 0700 and every file in it 0600."""
    assert finish(processes(["--", "true"]))[0] == 0
    directory = heavy.state_dir(home)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir())


HOSTILE = [
    "TOKEN=a/hunter2",
    "TOKEN=hunter2 x",
    "TOKEN=hun\nter2",
    "TOK\x1bEN=hunter2",
    "/dir=hunter2/make",
]


@pytest.mark.parametrize("word", HOSTILE)
def test_no_part_of_a_hostile_word_is_kept(
    processes: Callable[..., subprocess.Popen[str]], home: Path, word: str
) -> None:
    """As the program or as a make argument, in any position: nothing of it is stored or shown."""
    assert heavy.command_label([word, "x"]) == ("command", ())
    for argv in (
        ["make", word, "check"],
        ["make", "-C", word, "check"],
        ["make", "-f", word, "check"],
        ["make", f"-C{word}", "check"],
        ["make", f"--directory={word}", "check"],
        ["make", "-I", word, "check"],
    ):
        assert heavy.command_label(argv) == ("make", ("check",)), argv
    assert finish(processes(["--", word, "true"]))[0] == 127
    assert finish(processes(["--", "make", "-n", "-f", "/dev/null", word]))[0] != 0  # runs, fails
    on_disk = [
        p.read_text(encoding="utf-8") for p in heavy.state_dir(home).rglob("*") if p.is_file()
    ]
    _record(home, program=word, targets=[word, "ok"], session="s")  # an altered record, read back
    fd = os.open(heavy.state_dir(home) / "slot-0.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        shown = json.dumps(seen(home).as_json()) + heavy.render(seen(home), time.time())
        shown += heavy.dashboard_line(home)
    finally:
        os.close(fd)
    for text in (shown, *on_disk):
        assert "ter2" not in text
        assert "TOK" not in text
        assert "dir" not in text
