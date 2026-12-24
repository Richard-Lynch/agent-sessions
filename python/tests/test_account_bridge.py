"""`chosen_by` in the list, and the Remote Control account warning.

The warning is doctor's own check (`core._bridge_line`), counting only jobs running now: a stopped
job keeps the owner it had and must not warn. After a launch only the new session's own job file is
read, once, and any failure there gives no note.
"""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, cli, core, sessions
from agent_sessions.claude import jobs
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


def warned(ctx: core.Context) -> dict[str, bool]:
    """Where the warning shows: doctor, `account status`, `account ls`, the list notices."""
    sub2 = next(r for r in account_ops.account_list(ctx).rows if r.name == "sub2")
    return {
        "doctor": WARNING in core.doctor(ctx).problems,
        "status": WARNING in account_ops.account_status(ctx, "sub2").problems,
        "ls": WARNING in sub2.problems,
        "list": WARNING in core.list_sessions(ctx).notices,
    }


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


def test_the_list_makes_no_new_claude_call_for_the_warning(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, {ID: "uuid-other"})
    running_on_sub2(fake_claude)
    before = len(fake_claude.calls())
    assert WARNING in core.list_sessions(multi).notices
    plain = len(fake_claude.calls()) - before
    bridge(home, {ID: "uuid-mine"})
    before = len(fake_claude.calls())
    core.list_sessions(multi)
    assert len(fake_claude.calls()) - before == plain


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
    original = core._read_job_file

    def counting(path: Path) -> object:
        read.append(path)
        return original(path)

    def no_scan(*_: object) -> object:
        pytest.fail("the account's other jobs were scanned")

    monkeypatch.setattr(core, "_read_job_file", counting)
    monkeypatch.setattr(jobs, "read_jobs_dir", no_scan)
    start(multi, fake_claude, tmp_path)
    assert read == [home / SUB2_DIR / "jobs" / ID / "state.json"]


def corrupt(home: Path, how: str) -> None:
    folder = home / SUB2_DIR / "jobs" / ID
    path = folder / "state.json"
    if how == "missing":
        return
    folder.mkdir(parents=True, exist_ok=True)
    if how == "unreadable":
        path.mkdir()  # a folder where the file belongs: reading it raises
    elif how == "malformed":
        path.write_text("{not json", encoding="utf-8")
    elif how == "deep":
        path.write_text("[" * 200_000, encoding="utf-8")
    elif how == "huge":
        path.write_text('{"x": "' + "a" * (2 << 20) + '"}', encoding="utf-8")
    elif how == "not-object":
        path.write_text("[1, 2]", encoding="utf-8")


@pytest.mark.parametrize(
    "how", ["missing", "unreadable", "malformed", "deep", "huge", "not-object"]
)
def test_a_job_file_that_cannot_be_used_gives_a_plain_started_result(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path, how: str
) -> None:
    corrupt(home, how)
    (home / SUB2_DIR / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": "uuid-mine"}}), encoding="utf-8"
    )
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

    monkeypatch.setattr(core, "_read_job_file", fails)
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
