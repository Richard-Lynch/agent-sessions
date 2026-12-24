"""`chosen_by` in the list, and the Remote Control account warning.

The warning is doctor's own check (`core._bridge_line`), counting only jobs running now: a stopped
job keeps the owner it had and must not warn. After a launch only the new session's own job file is
read, once, and any failure there gives no note.
"""

import contextlib
import json
import os
import signal
import time
from collections.abc import Generator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, cli, core, sessions
from agent_sessions.claude import small_json
from agent_sessions.errors import ClaudeFailedError
from tests.conftest import FakeClaude
from tests.test_accounts_core import SUB2_DIR, agents_on, arm_sub2, multi
from tests.test_core_new import FAST, ID, SID, record
from tests.test_mcp import call, fast

__all__ = ["fast", "multi"]  # fixtures from test_accounts_core and test_mcp

runner = CliRunner()
WARNING = "account sub2: bridge owner: differs (a job's Remote Control runs as another login)"
OTHER_JOB = "0c0c0c0c"


# --- chosen_by in `ccs list --json` ---------------------------------------------------------------


def test_list_json_has_the_stored_chosen_by_and_null_without_one(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    other = "00000000-0000-4000-8000-00000000000b"
    fake_claude.agents([record("recorded"), record("bare", id="0b0b0b0b", sessionId=other)])
    sessions.update(
        multi.paths,
        SID,
        lambda _: sessions.Record(
            backend="bg", dir="/x", name="recorded", account="sub1", chosen_by="pool:subs+rule"
        ),
    )
    result = runner.invoke(cli.app, ["list", "--json"])
    assert result.exit_code == 0, result.output
    rows = {row["name"]: row for row in json.loads(result.output)["sessions"]}
    assert rows["recorded"]["chosen_by"] == "pool:subs+rule"
    assert rows["bare"]["chosen_by"] is None
    assert "chosen_by" in rows["bare"]
    for word in ("login-", "org-", "email", "orgId", "accountUuid"):
        assert word not in result.output
    del home


def test_a_record_with_an_empty_chosen_by_is_null_too(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("t1")])
    sessions.update(
        multi.paths,
        SID,
        lambda _: sessions.Record(backend="bg", dir="/x", name="t1", account="sub1", chosen_by=""),
    )
    (row,) = core.list_sessions(multi).as_dict()["sessions"]  # pyrefly: ignore[not-iterable] JSON-shaped
    assert row["chosen_by"] is None  # pyrefly: ignore[bad-index] JSON-shaped


def test_single_account_rows_have_no_chosen_by(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1")])
    (row,) = core.list_sessions(ctx).as_dict()["sessions"]  # pyrefly: ignore[not-iterable] JSON-shaped
    assert "chosen_by" not in row  # pyrefly: ignore[unsupported-operation] JSON-shaped


def bridge(home: Path, owners: dict[str, str], mine: str = "uuid-mine") -> None:
    """Jobs of the sub2 account by id with the owner each one's Remote Control runs as."""
    base = home / SUB2_DIR
    for job, owner in owners.items():
        (base / "jobs" / job).mkdir(parents=True, exist_ok=True)
        (base / "jobs" / job / "state.json").write_text(
            json.dumps({"state": "idle", "bridgeOwnerAccountUuid": owner}), encoding="utf-8"
        )
    (base / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": mine}}), encoding="utf-8"
    )


def running_on_sub2(fake: FakeClaude) -> None:
    """Job ID runs on sub2 (and is listed with `--all` too, as doctor reads it)."""
    for include_all in (False, True):
        agents_on(fake, [record("t1")], include_all=include_all)


def warned(ctx: core.Context, *, skip: tuple[str, ...] = ()) -> dict[str, bool]:
    """Where the warning shows: doctor, `account status`, `account ls`, the list notices."""
    sub2 = next(r for r in account_ops.account_list(ctx).rows if r.name == "sub2")
    shown = {
        "doctor": lambda: WARNING in core.doctor(ctx).problems,
        "status": lambda: WARNING in account_ops.account_status(ctx, "sub2").problems,
        "ls": lambda: WARNING in sub2.problems,
        "list": lambda: WARNING in core.list_sessions(ctx).notices,
    }
    return {name: check() for name, check in shown.items() if name not in skip}


def test_a_running_job_on_another_login_warns_everywhere(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-other"})
    running_on_sub2(fake_claude)
    assert warned(multi) == {"doctor": True, "status": True, "ls": True, "list": True}
    result = runner.invoke(cli.app, ["account", "status", "sub2"])
    assert result.exit_code == cli.EXIT_PROBLEMS
    assert f"!! {WARNING}" in result.output
    listing = json.loads(runner.invoke(cli.app, ["list", "--json"]).output)
    assert WARNING in listing["notices"]
    assert "uuid-" not in json.dumps(listing)


def test_a_stopped_job_with_another_owner_does_not_warn(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-mine", OTHER_JOB: "uuid-before-relogin"})
    running_on_sub2(fake_claude)
    assert warned(multi) == {"doctor": False, "status": False, "ls": False, "list": False}


def test_a_job_not_known_to_run_is_not_counted(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-other"})  # no session listed: cannot tell whether it runs
    agents_on(fake_claude, [], include_all=False)
    agents_on(fake_claude, [], include_all=True)
    assert warned(multi) == {"doctor": False, "status": False, "ls": False, "list": False}


@pytest.mark.parametrize("owner", ["uuid-mine", ""])
def test_a_matching_or_unknown_owner_says_nothing(
    multi: core.Context, fake_claude: FakeClaude, home: Path, owner: str
) -> None:
    bridge(home, {ID: owner})
    running_on_sub2(fake_claude)
    assert not any(warned(multi).values())


def test_nothing_readable_says_nothing(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-other"})
    running_on_sub2(fake_claude)
    (home / SUB2_DIR / ".claude.json").write_text("not json", encoding="utf-8")
    assert not any(warned(multi).values())


def test_the_list_makes_no_claude_call_for_the_warning(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    """A fixed count: the listing's own calls (one `agents --json` and one `auth status` each)."""
    bridge(home, {ID: "uuid-other"})
    running_on_sub2(fake_claude)
    before = len(fake_claude.calls())
    assert WARNING in core.list_sessions(multi).notices
    argv = [c["argv"] for c in fake_claude.calls()[before:]]
    assert all(isinstance(a, list) for a in argv)
    assert sorted(" ".join(str(w) for w in a[:2]) for a in argv if isinstance(a, list)) == [
        "agents --json",
        "agents --json",
        "auth status",
        "auth status",
    ]


def test_two_jobs_on_one_conversation_are_both_judged(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    """The registry keeps one row for the conversation; the other job runs too."""
    second = "0b0b0b0b"
    bridge(home, {ID: "uuid-mine", second: "uuid-other"})
    for include_all in (False, True):
        both = [record("a", id=ID, sessionId=SID), record("b", id=second, sessionId=SID)]
        agents_on(fake_claude, both, include_all=include_all)
    assert warned(multi) == {"doctor": True, "status": True, "ls": True, "list": True}


def test_an_odd_job_id_does_not_stop_the_check_of_the_others(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-other"})
    for include_all in (False, True):
        odd = [record("odd", id="0a\x00", sessionId=SID), record("t1")]
        agents_on(fake_claude, odd, include_all=include_all)
    # Not the list: its own rows read the odd id's debug log (a separate fault, reported on the PR).
    assert warned(multi, skip=("list",)) == {"doctor": True, "status": True, "ls": True}


def test_only_running_jobs_files_are_read(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge(home, {ID: "uuid-mine", OTHER_JOB: "uuid-old", "0d0d0d0d": "uuid-old"})
    running_on_sub2(fake_claude)
    read: list[Path] = []
    original = core.read_small_json

    def counting(path: Path, limit: int) -> object:
        read.append(path)
        return original(path, limit)

    monkeypatch.setattr(core, "read_small_json", counting)
    core.list_sessions(multi)
    jobs_read = [p for p in read if p.name == "state.json"]
    assert jobs_read == [home / SUB2_DIR / "jobs" / ID / "state.json"]


def test_a_failing_listing_in_status_is_one_plain_line(
    multi: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*_: object, **__: object) -> list[object]:
        message = "authentication failed for the-login-name, organisation org-123"
        raise ClaudeFailedError(message)

    monkeypatch.setattr(account_ops, "read_account_sessions", fails)
    result = runner.invoke(cli.app, ["account", "status", "sub2"])
    assert result.exit_code == 0, result.output
    assert "bridge owner: not checked (the account's session list: claude exited" in result.output
    assert "the-login-name" not in result.output
    assert "org-123" not in result.output
    assert "!!" not in result.output


# --- hostile files: nothing hangs, crashes or warns ---------------------------------------------


class TooSlowError(Exception):
    """The body outran its time limit."""


@contextlib.contextmanager
def within(seconds: int) -> Generator[None]:
    """Fail, rather than hang the run, when the body takes longer.

    The alarm only notes that it went off: the code under test may swallow the exception it raises
    (a catch-all), so the failure is raised here, outside the body, once the body has returned.
    """
    expired: list[bool] = []

    def alarm(*_: object) -> None:
        expired.append(True)
        raise TooSlowError

    old = signal.signal(signal.SIGALRM, alarm)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert not expired, f"the body outran its {seconds} s limit"


def test_the_time_limit_fails_even_when_the_body_swallows_the_alarm() -> None:
    with (
        pytest.raises(AssertionError, match="outran its 1 s limit"),
        within(1),
        contextlib.suppress(Exception),
    ):
        time.sleep(3)


def hostile(path: Path, how: str, limit: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    if how == "pipe":
        os.mkfifo(path)
    elif how == "link-to-pipe":
        target = path.with_name(path.name + ".pipe")
        os.mkfifo(target)
        path.symlink_to(target)
    elif how == "huge":
        with path.open("wb") as handle:
            handle.truncate(limit + 1)
    elif how == "deep":
        path.write_text("[" * 300_000, encoding="utf-8")


FILES = {
    "running-job": lambda home: home / SUB2_DIR / "jobs" / ID / "state.json",
    "stopped-job": lambda home: home / SUB2_DIR / "jobs" / OTHER_JOB / "state.json",
    "login": lambda home: home / SUB2_DIR / ".claude.json",
}
LIMITS = {
    "running-job": small_json.JOB_LIMIT,
    "stopped-job": small_json.JOB_LIMIT,
    "login": small_json.LOGIN_LIMIT,
}


@pytest.mark.parametrize("which", list(FILES))
@pytest.mark.parametrize("how", ["pipe", "link-to-pipe", "huge", "deep"])
def test_a_hostile_file_never_hangs_or_warns(
    multi: core.Context, fake_claude: FakeClaude, home: Path, which: str, how: str
) -> None:
    bridge(home, {ID: "uuid-mine", OTHER_JOB: "uuid-old"})
    running_on_sub2(fake_claude)
    hostile(FILES[which](home), how, LIMITS[which])
    # Doctor's own, older read of the login file (`registered_command`) is not guarded: skipped.
    skip = ("doctor",) if which == "login" else ()
    with within(20):
        assert not any(warned(multi, skip=skip).values())


@pytest.mark.parametrize("which", ["running-job", "stopped-job"])
@pytest.mark.parametrize("how", ["pipe", "link-to-pipe", "huge", "deep"])
def test_a_hostile_job_after_a_launch_is_a_plain_started_result(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path, which: str, how: str
) -> None:
    # The login file is not tried: a launch's trust write reads it with its own, older code.
    bridge(home, {ID: "uuid-other", OTHER_JOB: "uuid-old"})
    hostile(FILES[which](home), how, small_json.JOB_LIMIT)
    with within(20):
        result = start(multi, fake_claude, tmp_path)
    assert result.outcome == "RC connected"
    assert any("bridge owner" in note for note in result.notes) == (which == "stopped-job")


# --- after a launch: the new session's own job file, once -----------------------------------------


def start(ctx: core.Context, fake: FakeClaude, tmp_path: Path) -> core.NewResult:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    arm_sub2(fake, work)
    request = core.NewRequest(dir=str(work), name="t1", detach=True, account="sub2")
    return core.new_session(ctx, request, FAST)


def test_a_started_result_gets_a_note_and_stays_started(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    bridge(home, {ID: "uuid-other", OTHER_JOB: "uuid-other"})
    result = start(multi, fake_claude, tmp_path)
    assert result.outcome == "RC connected"
    assert WARNING in result.notes


def test_a_matching_job_and_stopped_jobs_give_no_note(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    bridge(home, {ID: "uuid-mine", OTHER_JOB: "uuid-before-relogin"})
    assert not any("bridge owner" in n for n in start(multi, fake_claude, tmp_path).notes)


def test_one_job_file_is_read_after_a_launch(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge(home, {ID: "uuid-other", OTHER_JOB: "uuid-other", "0d0d0d0d": "uuid-other"})
    read: list[Path] = []
    original = core.read_small_json

    def counting(path: Path, limit: int) -> object:
        read.append(path)
        return original(path, limit)

    monkeypatch.setattr(core, "read_small_json", counting)
    start(multi, fake_claude, tmp_path)
    assert [p for p in read if p.name == "state.json"] == [
        home / SUB2_DIR / "jobs" / ID / "state.json"
    ]


@pytest.mark.parametrize("how", ["missing", "malformed", "not-object"])
def test_a_job_file_that_cannot_be_used_gives_a_plain_started_result(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path, how: str
) -> None:
    bridge(home, {})
    folder = home / SUB2_DIR / "jobs" / ID
    if how != "missing":
        folder.mkdir(parents=True)
        text = {"malformed": "{not json", "not-object": "[1, 2]"}[how]
        (folder / "state.json").write_text(text, encoding="utf-8")
    result = start(multi, fake_claude, tmp_path)
    assert result.outcome == "RC connected"
    assert not any("bridge owner" in note for note in result.notes)


def test_any_failure_in_the_check_is_no_note(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge(home, {ID: "uuid-other"})

    def fails(*_: object) -> object:
        message = "boom"
        raise RuntimeError(message)

    monkeypatch.setattr(core, "read_small_json", fails)
    result = start(multi, fake_claude, tmp_path)
    assert result.outcome == "RC connected"
    assert not any("bridge owner" in note for note in result.notes)


def test_the_note_reaches_mcp_clients(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path, fast: None
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    arm_sub2(fake_claude, work)
    bridge(home, {ID: "uuid-other"})
    result = call("new_session", directory=str(work), name="t1", account="sub2", trust=True)
    assert isinstance(result, dict)
    assert WARNING in result["notes"]
    assert result["outcome"] == "RC connected"
    del multi, fast
