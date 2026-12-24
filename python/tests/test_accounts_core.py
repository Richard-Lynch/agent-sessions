"""Accounts (issue #14) end to end over the fake claude: new, resume, list, doctor, keepalive, MCP.

Two accounts: `sub1` (the home account, `~/.claude`, CLAUDE_CONFIG_DIR unset) and `sub2`
(`~/.claude-sub2`). The fake answers `auth status --json` and `agents --json` per directory.
"""

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Callable, Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import (
    account_ops,
    accounts,
    cli,
    core,
    keepalive,
    picker,
    sessions,
    supervise,
    usage,
)
from agent_sessions.claude.state import State
from agent_sessions.config import Paths, PickerConfig, config_path
from agent_sessions.crew import identity
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import FIXTURES, FakeClaude, fixture_json
from tests.test_core_new import CONNECTED, FAST, ID, SID, arm, record
from tests.test_mcp import about
from tests.test_transcripts import SID as TRANSCRIPT_SID
from tests.test_transcripts import write_transcript

runner = CliRunner()
SUB2_DIR = ".claude-sub2"
CONFIG = """
[accounts]
[accounts.sub1]
config_dir = ""
[accounts.sub2]
config_dir = "~/.claude-sub2"
[pools.subs]
accounts = ["sub1", "sub2"]
"""
BG_LINE = f"backgrounded · {ID} · t1 (idle — send a prompt to start)\n"


def auth(fake: FakeClaude, home: Path, key: str, **fields: object) -> None:
    """What `auth status --json` says for one account (`home` or the sub2 directory name)."""
    directory = home / ".claude" if key == "home" else home / key
    base: dict[str, object] = {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "configDirectory": str(directory),
        "email": f"login-{key}",
        "orgId": f"org-{key}",
        "subscriptionType": "max",
    }
    base.update(fields)
    (fake.root / "auth").mkdir(exist_ok=True)
    (fake.root / "auth" / f"{key}.json").write_text(json.dumps(base), encoding="utf-8")


def agents_on(
    fake: FakeClaude, records: list[dict[str, object]], *, include_all: bool, key: str = SUB2_DIR
) -> None:
    """What `agents --json [--all]` prints for the account whose directory is `~/<key>`."""
    folder = fake.root / "accounts" / key
    folder.mkdir(parents=True, exist_ok=True)
    name = "agents_all.json" if include_all else "agents.json"
    (folder / name).write_text(json.dumps(records), encoding="utf-8")


def write_config(home: Path, text: str = CONFIG) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def multi(fake_claude: FakeClaude, home: Path) -> core.Context:
    """Two accounts, both logged in and pinned."""
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)  # sub2's own listings
    write_config(home)
    auth(fake_claude, home, "home")
    auth(fake_claude, home, SUB2_DIR)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    for name in ("sub1", "sub2"):
        account_ops.account_status(ctx, name)
    return ctx


def test_identity_refuses_partial_account_listing_even_with_pid_match(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    found = core.parse_agents(json.dumps(fixture_json("agents_live.json")))
    monkeypatch.setattr(identity.os, "getppid", lambda: found[0].pid)
    monkeypatch.setattr(
        core, "read_sessions_tolerant", lambda *args, **kwargs: (found, {"sub2": "unreadable"})
    )
    for env in (None, "00000000-0000-4000-8000-000000000999"):
        if env is None:
            monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        else:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env)
        with pytest.raises(CcError, match=r"sub2.*repair"):
            identity.caller(multi)


def reload(ctx: core.Context) -> core.Context:
    return core.Context.load(ctx.paths.home, tmux_dir=ctx.tmux_dir)


def calls_of(fake: FakeClaude, prefix: list[str]) -> list[dict[str, object]]:
    return [
        c
        for c in fake.calls()
        if isinstance(c["argv"], list) and c["argv"][: len(prefix)] == prefix
    ]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def arm_sub2(fake: FakeClaude, cwd: Path) -> None:
    fake.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    agents_on(fake, [record("t1", cwd=str(cwd))], include_all=True)
    fake.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())


# --- new ------------------------------------------------------------------------------------------


def test_new_on_an_account_runs_there_and_records_it(
    multi: core.Context, fake_claude: FakeClaude, work: Path, home: Path
) -> None:
    arm_sub2(fake_claude, work)
    request = core.NewRequest(dir=str(work), name="t1", detach=True, account="sub2")
    result = core.new_session(multi, request, FAST)
    assert result.account == "sub2"
    assert result.session.account == "sub2"
    assert result.outcome == "RC connected"
    assert "account: sub2 (--account sub2)" in result.notes
    bg = fake_claude.bg_call()
    assert bg["config_dir"] == str(home / SUB2_DIR)
    # The identity check ran in the session's folder, as sub2.
    checks = calls_of(fake_claude, ["auth", "status"])
    assert {"cwd": str(work.resolve()), "config_dir": str(home / SUB2_DIR)} in [
        {"cwd": c["cwd"], "config_dir": c["config_dir"]} for c in checks
    ]
    (recorded,) = core.sessions.read(multi.paths).values()
    assert (recorded.account, recorded.chosen_by) == ("sub2", "cli")
    # Trust went to sub2's own global config file, never the home one.
    sub2_json = json.loads((home / SUB2_DIR / ".claude.json").read_text())
    assert sub2_json["projects"][str(work.resolve())]["hasTrustDialogAccepted"] is True
    assert not (home / ".claude.json").exists()


def test_home_account_unsets_the_callers_dir(
    multi: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # cc itself runs under sub2 (an MCP server in a sub2 session); sub1 must still be sub1.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / SUB2_DIR))
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.agents([record("t1", cwd=str(work))], include_all=True)
    fake_claude.logs(ID, "idle\n")
    result = core.new_session(
        reload(multi), core.NewRequest(dir=str(work), name="t1", detach=True), FAST
    )
    assert result.account == "sub1"
    assert fake_claude.bg_call()["config_dir"] is None


def test_a_credential_variable_refuses_the_launch_by_name(
    multi: core.Context, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-do-not-print")
    with pytest.raises(CcError, match="ANTHROPIC_API_KEY is set") as raised:
        core.new_session(reload(multi), core.NewRequest(dir=str(work), detach=True), FAST)
    assert "sk-do-not-print" not in str(raised.value)


def test_identity_mismatch_refuses_before_starting(
    multi: core.Context, fake_claude: FakeClaude, work: Path, home: Path
) -> None:
    auth(fake_claude, home, SUB2_DIR, email="login-someone-else")
    request = core.NewRequest(dir=str(work), detach=True, account="sub2")
    with pytest.raises(CcError, match="differs from the one pinned"):
        core.new_session(multi, request, FAST)
    assert not any(argv[:1] == ["--bg"] for argv in fake_claude.argvs())


def test_settings_flag_needs_force(multi: core.Context, work: Path) -> None:
    request = core.NewRequest(dir=str(work), detach=True, extra=("--settings", "x.json"))
    with pytest.raises(CcError, match="--force-settings"):
        core.new_session(multi, request, FAST)


def test_account_flag_without_accounts_is_refused(ctx: core.Context, work: Path) -> None:
    with pytest.raises(CcError, match="need \\[accounts\\]"):
        core.new_session(ctx, core.NewRequest(dir=str(work), detach=True, account="x"), FAST)
    assert core.explain_new(ctx, core.NewRequest(dir=str(work))) == [
        "no [accounts] configured: every session runs on the one Claude login",
        'worktree: off (--no-worktree or [new] worktree = "never")',
    ]


# --- precedence -----------------------------------------------------------------------------------


def explain(ctx: core.Context, work: Path, **request: object) -> list[str]:
    return core.explain_new(ctx, core.NewRequest(dir=str(work), **request))  # pyrefly: ignore[bad-argument-type] test kwargs


def test_precedence_default_then_repos_then_cc_toml(
    multi: core.Context, work: Path, home: Path
) -> None:
    assert explain(multi, work)[0] == "chosen: sub1 by [accounts] default=sub1"
    write_config(home, CONFIG + f'[repos]\n"{work.resolve()}" = "sub2"\n')
    lines = explain(reload(multi), work)
    assert lines[0].startswith("chosen: sub2 by [repos]")
    assert "outranked: [accounts] default=sub1" in lines
    (work / ".cc.toml").write_text('account = "sub1"\n')
    lines = explain(reload(multi), work)
    assert lines[0] == "chosen: sub1 by .cc.toml account=sub1"
    assert any(line.startswith("outranked: [repos]") for line in lines)


def test_override_beats_cc_toml_and_account_beats_override(multi: core.Context, work: Path) -> None:
    (work / ".cc.toml").write_text('pool = "subs"\n')
    account_ops.account_use(multi, "sub2", for_="5h")
    lines = explain(multi, work)
    assert lines[0].startswith("chosen: sub2 by override sub2 (until ")
    assert "outranked: .cc.toml pool=subs" in lines
    lines = explain(multi, work, account="sub1")
    assert lines[0] == "chosen: sub1 by --account sub1"
    assert any(line.startswith("outranked: override sub2") for line in lines)


def test_an_expired_override_is_skipped(multi: core.Context, work: Path) -> None:
    file = accounts.override_file(multi.paths)
    file.write_text(
        "[default]\ntarget = 'sub2'\nset_at = '2020-01-01T00:00:00Z'\n"
        "until = '2020-01-01T05:00:00Z'\n"
    )
    assert explain(multi, work)[0] == "chosen: sub1 by [accounts] default=sub1"


def test_a_pool_takes_its_first_account_that_passes(
    multi: core.Context, fake_claude: FakeClaude, work: Path, home: Path
) -> None:
    auth(fake_claude, home, "home", loggedIn=False)
    lines = explain(multi, work, pool="subs")
    assert "launches on: sub2" in lines
    auth(fake_claude, home, SUB2_DIR, authMethod="api_key")
    with pytest.raises(CcError, match="no account of pool subs can launch"):
        explain(multi, work, pool="subs")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('account = "sub1"\npool = "subs"\n', "exactly one"),
        ('colour = "red"\n', "exactly one"),
        ('account = "nobody"\n', "not one of your accounts"),
        ('account = "subs"\n', "not one of your accounts"),
        ('pool = "sub1"\n', "not one of your pools"),
        ("account = 3\n", "must be a name"),
        ("account = [\n", "--account overrides it"),
    ],
)
def test_bad_cc_toml_is_refused(multi: core.Context, work: Path, text: str, message: str) -> None:
    (work / ".cc.toml").write_text(text)
    with pytest.raises(CcError, match=None) as raised:
        explain(multi, work)
    assert message in str(raised.value)


def test_repo_selectable_false_cannot_be_named(multi: core.Context, work: Path, home: Path) -> None:
    write_config(
        home, CONFIG.replace('"~/.claude-sub2"', '"~/.claude-sub2"\nrepo_selectable = false')
    )
    ctx = reload(multi)
    for text in ('account = "sub2"\n', 'pool = "subs"\n'):
        (work / ".cc.toml").write_text(text)
        with pytest.raises(CcError, match="repo_selectable = false"):
            explain(ctx, work)
    assert explain(ctx, work, account="sub2")[0] == "chosen: sub2 by --account sub2"


def test_account_and_pool_together_are_refused(multi: core.Context, work: Path) -> None:
    with pytest.raises(CcError, match="cannot be combined"):
        explain(multi, work, account="sub1", pool="subs")
    with pytest.raises(CcError, match="not a configured pool"):
        explain(multi, work, pool="sub1")
    with pytest.raises(CcError, match="a pool, not an account"):
        explain(multi, work, account="subs")


def test_a_broken_override_refuses_new_but_not_list(
    multi: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    accounts.override_file(multi.paths).write_text("broken [")
    with pytest.raises(accounts.OverrideError):
        core.new_session(multi, core.NewRequest(dir=str(work), detach=True), FAST)
    assert explain(multi, work, account="sub2")[0] == "chosen: sub2 by --account sub2"
    listing = core.list_sessions(multi)
    assert any("default override:" in notice for notice in listing.notices)
    del fake_claude


# --- resume follows the session's account ---------------------------------------------------------


def stopped(cwd: Path) -> dict[str, object]:
    return record("t1", state="stopped", pid=None, status=None, cwd=str(cwd))


def test_resume_runs_on_the_sessions_account(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path, home: Path
) -> None:
    (home / SUB2_DIR / ".claude.json").write_text(
        json.dumps({"projects": {str(tmp_path.resolve()): {"hasTrustDialogAccepted": True}}})
    )
    agents_on(fake_claude, [record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, "idle\n")
    folder = fake_claude.root / "accounts" / SUB2_DIR
    (folder / "agents_all.before.json").write_text(json.dumps([stopped(tmp_path)]))
    result = core.resume_session(multi, "t1", detach=True, pacing=FAST)
    assert result.account == "sub2"
    assert fake_claude.bg_call()["config_dir"] == str(home / SUB2_DIR)
    assert fake_claude.bg_call()["argv"] == ["--bg", "--resume", SID]


def test_resume_on_another_account_is_refused(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    agents_on(fake_claude, [stopped(tmp_path)], include_all=True)
    with pytest.raises(CcError, match=r"lives on sub2.*`ccs new --account sub1`"):
        core.resume_session(multi, "t1", detach=True, pacing=FAST, account="sub1")


def test_resume_account_without_accounts_is_refused(
    ctx: core.Context, fake_claude: FakeClaude, trusted_tmp: Path
) -> None:
    fake_claude.agents([stopped(trusted_tmp)], include_all=True)
    with pytest.raises(CcError, match="needs \\[accounts\\]"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST, account="x")


def test_a_transcript_in_two_accounts_is_refused(multi: core.Context, home: Path) -> None:
    write_transcript(home / ".claude" / "projects")
    write_transcript(home / SUB2_DIR / "projects")

    with pytest.raises(CcError, match=r"more than one account \(sub1, sub2\)"):
        core.resume_session(multi, TRANSCRIPT_SID, detach=True, pacing=FAST)


def test_a_transcript_resumes_on_the_account_that_has_it(multi: core.Context, home: Path) -> None:
    write_transcript(home / SUB2_DIR / "projects")
    reg = multi.read(include_all=True, with_transcripts=True)
    transcript = next(s for s in reg.sessions if s.kind == "transcript")
    assert transcript.account == "sub2"
    assert core.session_account(multi, transcript) == multi.account("sub2")


def test_a_session_seen_on_another_account_than_recorded_is_refused(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    agents_on(fake_claude, [stopped(tmp_path)], include_all=True)
    session = core.read_sessions(multi, include_all=True)[0]
    core._record_started(multi.paths, session, "sub1", "cli")
    with pytest.raises(CcError, match="started on sub1 but is seen on sub2"):
        core.resume_session(multi, "t1", detach=True, pacing=FAST)


def test_lifecycle_commands_use_the_sessions_account(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    agents_on(fake_claude, [record("t1")], include_all=False)
    fake_claude.logs(ID, "hello\n")
    core.stop_session(multi, "t1")
    assert calls_of(fake_claude, ["stop"])[0]["config_dir"] == str(home / SUB2_DIR)
    core.peek(multi, "t1")
    assert calls_of(fake_claude, ["logs"])[-1]["config_dir"] == str(home / SUB2_DIR)
    core.restart_session(multi, "t1", force=True)
    assert calls_of(fake_claude, ["respawn"])[0]["config_dir"] == str(home / SUB2_DIR)
    argv, env = core.attach_command(multi, "t1")
    assert argv[-2:] == ["attach", ID]
    assert env is not None
    assert env["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)


def test_an_unreadable_account_makes_lookups_unreadable(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    folder = fake_claude.root / "accounts" / SUB2_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agents.json").write_text("not json")
    with pytest.raises(CcError, match="cannot read every account's sessions \\(sub2:"):
        core.read_sessions(multi, include_all=False)
    listing = core.list_sessions(multi)
    assert listing.sources["claude agents --json [sub2]"].startswith("cannot read")


# --- list, account ls, doctor ---------------------------------------------------------------------


def test_list_shows_the_account(multi: core.Context, fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents([record("home-one", id="0b0b0b0b", sessionId=SID.replace("a", "b"))])
    agents_on(fake_claude, [record("t1")], include_all=False)
    account_ops.account_use(multi, "sub2")
    listing = core.list_sessions(multi)
    assert {row.session.name: row.session.account for row in listing.rows} == {
        "home-one": "sub1",
        "t1": "sub2",
    }
    text = core.format_plain(listing)
    assert text.splitlines()[0].split()[:7] == [
        "NAME",
        "STATE",
        "RC",
        "BACKEND",
        "WHERE",
        "ATTACHED",
        "ACCOUNT",
    ]
    assert "default override: sub2 until cleared" in text
    data = listing.as_dict()
    assert data["override"]["target"] == "sub2"  # pyrefly: ignore[bad-index] JSON-shaped
    assert {row["account"] for row in data["sessions"]} == {"sub1", "sub2"}  # pyrefly: ignore[bad-index, not-iterable] JSON-shaped
    only = core.list_sessions(multi, account="sub2")
    assert [row.session.name for row in only.rows] == ["t1"]
    del home


def test_list_reports_an_account_that_cannot_launch(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    auth(fake_claude, home, SUB2_DIR, loggedIn=False)
    listing = core.list_sessions(multi)
    assert "sub2: not logged in; `ccs account login sub2`" in listing.notices


def test_single_account_listing_is_unchanged(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1")])
    data = core.list_sessions(ctx).as_dict()
    assert set(data) == {"sessions", "sources"}
    assert "account" not in data["sessions"][0]  # pyrefly: ignore[bad-index] JSON-shaped
    assert "ACCOUNT" not in core.format_plain(core.list_sessions(ctx))


def test_account_ls_has_no_identity_fields(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [record("t1")], include_all=False)
    report = account_ops.account_list(multi)
    text = json.dumps(report.as_dict())
    assert "login-" not in text
    assert "org-" not in text
    rows = {row.name: row for row in report.rows}
    assert rows["sub2"].live == 1
    assert rows["sub1"].fingerprint == "matches"
    assert "sub1 (home)" in account_ops.format_accounts(report)


def test_doctor_reports_each_account(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth(fake_claude, home, SUB2_DIR, configDirectory=str(home / "typo"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / SUB2_DIR))
    (home / SUB2_DIR / "projects").symlink_to(home / ".claude")
    accounts.override_file(multi.paths).write_text("broken [")
    report = core.doctor(reload(multi))
    problems = "\n".join(report.problems)
    assert "configDirectory is" in problems
    assert "is a link; per-account files must be real" in problems
    assert "ANTHROPIC_API_KEY is set" in problems
    assert "default override:" in problems
    assert "shared settings.json: missing" in "\n".join(report.lines)
    assert any("called from sub2" in line for line in report.lines)


def test_doctor_flags_a_duplicate_login(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    auth(fake_claude, home, SUB2_DIR, email="login-home", orgId="org-home")
    account_ops.account_status(multi, "sub2", repin=True)
    report = core.doctor(multi)
    assert "accounts: two accounts are pinned to the same login" in report.problems


def test_single_account_doctor_has_no_account_lines(ctx: core.Context) -> None:
    assert not any(line.startswith("account") for line in core.doctor(ctx).lines)


# --- account commands -----------------------------------------------------------------------------


def test_account_add_makes_the_directory_and_links(ctx: core.Context, home: Path) -> None:
    (home / ".claude").mkdir()
    lines = account_ops.account_add(ctx, "sub2", "~/.claude-sub2")
    target = home / SUB2_DIR
    assert target.stat().st_mode & 0o777 == 0o700
    assert (target / "skills").is_symlink()
    assert "[accounts.sub2]" in "\n".join(lines)
    assert "[accounts.home]" in "\n".join(lines)  # no [accounts] yet: the home account too
    assert lines[-1] == "then: ccs account login sub2"
    # Idempotent over its own links; a plain file where a link belongs is refused by name.
    account_ops.account_add(ctx, "sub2", "~/.claude-sub2")
    (target / "skills").unlink()
    (target / "skills").mkdir()
    with pytest.raises(CcError, match="holds skills"):
        account_ops.account_add(ctx, "sub2", "~/.claude-sub2")


def test_account_add_refusals(multi: core.Context, home: Path) -> None:
    with pytest.raises(CcError, match="must be absolute"):
        account_ops.account_add(multi, "sub3", "rel")
    with pytest.raises(CcError, match="is configured with"):
        account_ops.account_add(multi, "sub2", "~/.claude-other")
    with pytest.raises(CcError, match="home account's directory"):
        account_ops.account_add(multi, "sub3", "~/.claude")
    out = account_ops.account_add(multi, "sub2", "~/.claude-sub2")
    assert not any("[accounts.sub2]" in line for line in out)  # already configured
    assert account_ops.account_relink(multi, "sub2") == ["every link is in place"]
    assert account_ops.account_relink(multi, "sub1") == ["the home account links nothing"]
    del home


def test_account_status_pins_once_and_repins(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    auth(fake_claude, home, SUB2_DIR, email="login-new")
    report = account_ops.account_status(multi, "sub2")
    assert any("differs from the one pinned" in p for p in report.problems)
    report = account_ops.account_status(multi, "sub2", repin=True)
    assert report.problems == ()
    assert "fingerprint: re-pinned" in report.lines
    auth(fake_claude, home, SUB2_DIR, loggedIn=False)
    assert account_ops.account_status(multi, "sub2").problems == ("`ccs account login sub2`",)


def test_account_login_runs_claudes_own_login(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    report = account_ops.account_login(multi, "sub2")
    login = calls_of(fake_claude, ["auth", "login"])[0]
    assert login["argv"] == ["auth", "login", "--claudeai"]
    assert login["config_dir"] == str(home / SUB2_DIR)
    assert report.problems == ()
    fake_claude.set("other", rc=1)
    with pytest.raises(CcError, match="exited 1"):
        account_ops.account_login(multi, "sub2")


def test_account_use_show_and_clear(multi: core.Context) -> None:
    assert account_ops.account_use(multi, None)[1] == "no default override is active"
    override, line = account_ops.account_use(multi, "subs", until="23:59")
    assert override is not None
    assert line.startswith("new sessions now go to subs until ")
    assert account_ops.account_use(multi, None)[0] == override
    assert account_ops.account_use(multi, None, clear=True)[1] == "default override cleared"
    assert account_ops.account_use(multi, None, clear=True)[1] == "no default override was set"
    with pytest.raises(CcError, match="not both"):
        account_ops.account_use(multi, "sub2", for_="1h", until="23:59")
    with pytest.raises(CcError, match="takes no target"):
        account_ops.account_use(multi, "sub2", clear=True)
    with pytest.raises(CcError, match="name an account"):
        account_ops.account_use(multi, None, for_="1h")
    assert account_ops.override_for_minutes(90) == "90m"
    with pytest.raises(CcError, match="positive"):
        account_ops.override_for_minutes(0)


def test_account_commands_need_accounts(ctx: core.Context) -> None:
    with pytest.raises(CcError, match="accounts are not configured"):
        account_ops.account_use(ctx, "sub2")


def test_mcp_install_per_account(multi: core.Context, fake_claude: FakeClaude, home: Path) -> None:
    old = "/old/uv/tools/agent-sessions/bin/ccs"
    (home / SUB2_DIR).mkdir(exist_ok=True)
    (home / SUB2_DIR / ".claude.json").write_text(
        json.dumps({"mcpServers": {"cc": {"command": old, "args": ["mcp"]}}})
    )
    exe = Path("/opt/ccs")
    assert core.mcp_install(multi, exe, all_accounts=True) == [
        "sub1: added: cc runs /opt/ccs mcp",
        f"sub2: updated: cc runs /opt/ccs mcp (was {old} mcp)",
    ]
    dirs = [c["config_dir"] for c in calls_of(fake_claude, ["mcp", "add"])]
    assert dirs == [None, str(home / SUB2_DIR)]
    removed = [c["config_dir"] for c in calls_of(fake_claude, ["mcp", "remove"])]
    assert removed == [str(home / SUB2_DIR)]
    calls = len(fake_claude.calls())
    assert core.mcp_install(multi, exe, all_accounts=True) == [
        "sub1: unchanged: cc runs /opt/ccs mcp",
        "sub2: unchanged: cc runs /opt/ccs mcp",
    ]
    assert len(fake_claude.calls()) == calls
    assert core.mcp_install(multi, exe, account="sub2") == ["sub2: unchanged: cc runs /opt/ccs mcp"]
    assert core.mcp_install(multi, exe) == ["sub1: unchanged: cc runs /opt/ccs mcp"]


def test_mcp_install_all_reports_the_accounts_done_before_a_failure(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    (home / SUB2_DIR).mkdir(exist_ok=True)
    (home / SUB2_DIR / ".claude.json").write_text("{not json")
    with pytest.raises(CcError) as raised:
        core.mcp_install(multi, Path("/opt/ccs"), all_accounts=True)
    lines = str(raised.value).splitlines()
    assert lines[0].startswith("stopped at sub2: cannot read ")
    assert lines[1:] == ["accounts done before it:", "  sub1: added: cc runs /opt/ccs mcp"]
    assert len(calls_of(fake_claude, ["mcp", "add"])) == 1  # sub1 was changed, and says so


def test_mcp_install_account_needs_accounts(ctx: core.Context) -> None:
    with pytest.raises(CcError, match="need \\[accounts\\]"):
        core.mcp_install(ctx, Path("/opt/ccs"), account="sub2")


# --- keepalive ------------------------------------------------------------------------------------


def test_supervise_binds_only_on_the_entry_account(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    write_config(home, CONFIG + "[[keepalive]]\nkey = 'k'\nname = 't1'\npermission = 'plan'\n")
    ctx = reload(multi)
    agents_on(fake_claude, [record("t1")], include_all=True)  # the name, but on sub2
    sup = supervise.Supervisor(ctx, online=lambda: True)
    entry = ctx.config.keepalive[0]
    sessions = core.read_sessions(ctx, include_all=True)
    assert sup.session_of(entry, sessions) is None
    keepalive.bind(ctx.paths, "k", sessions[0])
    decisions = sup.tick()
    assert decisions["k"][0] == supervise.WAIT
    assert "is on sub2, not sub1" in decisions["k"][1]


def test_supervise_skips_an_entry_whose_account_cannot_be_read(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    write_config(home, CONFIG + "[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'sub2'\n")
    folder = fake_claude.root / "accounts" / SUB2_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agents_all.json").write_text("nope")
    decisions = supervise.Supervisor(reload(multi), online=lambda: True).tick()
    assert decisions["k"][0] == supervise.WAIT
    assert "cannot read sub2's sessions" in decisions["k"][1]


def test_keepalive_fresh_start_pins_its_account(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    write_config(
        home,
        CONFIG + f"[[keepalive]]\nkey = 'k'\nname = 't1'\npermission = 'plan'\naccount = 'sub2'\n"
        f"dir = '{tmp_path}'\n",
    )
    ctx = reload(multi)
    account_ops.account_use(ctx, "sub1")  # the override never steers a keepalive entry
    arm_sub2(fake_claude, tmp_path)
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)
    note = sup._fresh(ctx.config.keepalive[0], None)
    assert note.startswith(f"started {ID}")
    assert fake_claude.bg_call()["config_dir"] == str(home / SUB2_DIR)


# --- CLI ------------------------------------------------------------------------------------------


@pytest.fixture
def execve(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, env: calls.append((argv, env)))
    # An attach runs as a child (the agents view follows a detach): record it, with its env.
    monkeypatch.setattr(
        cli, "_run_attached", lambda argv, env: calls.append((argv, env or {})) or 0
    )
    return calls


def test_cli_claude_passthrough_picks_the_account(
    multi: core.Context,
    execve: list[tuple[list[str], dict[str, str]]],
    home: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(work)
    result = runner.invoke(cli.app, ["claude", "--account", "sub2", "-p", "hi"])
    assert result.exit_code == 0, result.output
    argv, env = execve[0]
    assert argv[1:] == ["-p", "hi"]
    assert env["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    result = runner.invoke(cli.app, ["claude", "--pool=subs", "--version"])
    assert result.exit_code == 0, result.output
    assert "CLAUDE_CONFIG_DIR" not in execve[1][1]
    result = runner.invoke(cli.app, ["claude", "--account"])
    assert result.exit_code == 1
    assert "needs a name" in result.output
    del multi


def test_cli_claude_passthrough_names_the_account_and_drops_a_stale_one(
    multi: core.Context,
    execve: list[tuple[list[str], dict[str, str]]],
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(work)
    monkeypatch.setenv("CCS_ACCOUNT", "stale")
    for chosen in ("sub1", "sub2"):
        result = runner.invoke(cli.app, ["claude", "--account", chosen, "--version"])
        assert result.exit_code == 0, result.output
        assert execve[-1][1]["CCS_ACCOUNT"] == chosen
    del multi


def test_the_tmux_launch_environment_carries_the_account(multi: core.Context) -> None:
    sub2 = core.accounts.get(multi.config, "sub2")
    path = core._launch_env_file(multi, "u1", sub2)
    assert core.read_launch_env(path)["CCS_ACCOUNT"] == "sub2"


def test_cli_account_commands(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    del multi
    result = runner.invoke(cli.app, ["account", "ls", "--json"])
    assert result.exit_code == 0, result.output
    assert [a["name"] for a in json.loads(result.output)["accounts"]] == ["sub1", "sub2"]
    assert runner.invoke(cli.app, ["account", "ls"]).exit_code == 0
    result = runner.invoke(cli.app, ["account", "use", "sub2", "--for", "2h"])
    assert result.exit_code == 0, result.output
    assert "new sessions now go to sub2" in result.output
    assert runner.invoke(cli.app, ["account", "use"]).output.startswith("default override: sub2")
    assert runner.invoke(cli.app, ["account", "use", "--clear"]).exit_code == 0
    result = runner.invoke(cli.app, ["account", "status", "sub2"])
    assert result.exit_code == 0, result.output
    assert runner.invoke(cli.app, ["account", "relink", "sub2"]).exit_code == 0
    assert runner.invoke(cli.app, ["account", "login", "sub2"]).exit_code != 0  # no terminal
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    assert runner.invoke(cli.app, ["account", "login", "sub2"]).exit_code == 0
    result = runner.invoke(cli.app, ["account", "add", "sub3", "--config-dir", "~/.claude-sub3"])
    assert result.exit_code == 0, result.output
    fake_claude.set("other", rc=0)


def test_cli_status_with_problems_exits_3(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    auth(fake_claude, home, SUB2_DIR, loggedIn=False)
    result = runner.invoke(cli.app, ["account", "status", "sub2"])
    assert result.exit_code == cli.EXIT_PROBLEMS
    assert "!! `ccs account login sub2`" in result.output
    del multi


def test_cli_new_explain_and_attach_env(
    multi: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    home: Path,
    execve: list[tuple[list[str], dict[str, str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = runner.invoke(cli.app, ["new", str(work), "--explain", "--account", "sub2"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "chosen: sub2 by --account sub2"
    assert not any(argv[:1] == ["--bg"] for argv in fake_claude.argvs())
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    original = core.new_session
    monkeypatch.setattr(core, "new_session", lambda c, r, _p=None: original(c, r, FAST))
    arm_sub2(fake_claude, work)
    result = runner.invoke(cli.app, ["new", str(work), "-n", "t1", "--account", "sub2"])
    assert result.exit_code == 0, result.output
    assert f"t1 ({ID}) on sub2 in" in result.output
    argv, env = execve[0]
    assert argv[-2:] == ["attach", ID]
    assert env["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    agents_on(fake_claude, [record("t1", cwd=str(work))], include_all=False)
    assert runner.invoke(cli.app, ["attach", "t1"]).exit_code == 0
    assert execve[1][1]["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    result = runner.invoke(cli.app, ["list", "--plain", "--account", "sub2"])
    assert "ACCOUNT" in result.output


def test_cli_resume_account_is_checked(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    agents_on(fake_claude, [stopped(tmp_path)], include_all=True)
    result = runner.invoke(cli.app, ["resume", "t1", "-d", "--account", "sub1"])
    assert result.exit_code == 1
    assert "lives on sub2" in result.output
    del multi


def test_picker_lines_carry_the_account(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [record("t1")], include_all=False)
    listing = core.list_sessions(multi)
    header, line = picker.lines(listing)[:2]
    assert "ACCOUNT" in header
    drawn, ref, card, shows, owner = line.split("\t")
    assert owner == "sub2"
    assert shows == picker.SCREEN
    assert "sub2" in drawn
    assert ref == ID
    assert "account  sub2" in card.split(picker.CARD_SEP)
    fake_claude.tools.fzf_picks("", line)
    picked = picker.run(listing, str(fake_claude.bin_dir / "fzf"), PickerConfig(), ccs="ccs")
    assert picked == picker.Pick("enter", ID, owner="sub2")


# --- MCP ------------------------------------------------------------------------------------------


def call(tool: str, **arguments: object) -> object:
    async def run() -> object:
        async with Client(server) as client:
            return (await client.call_tool(tool, arguments)).data

    return asyncio.run(run())


def refused(tool: str, **arguments: object) -> str:
    with pytest.raises(ToolError) as raised:
        call(tool, **arguments)
    return str(raised.value)


def test_mcp_account_tools(multi: core.Context, fake_claude: FakeClaude, tmp_path: Path) -> None:
    status = call("accounts_status")
    assert isinstance(status, dict)
    assert [a["name"] for a in status["accounts"]] == ["sub1", "sub2"]
    assert "login-" not in json.dumps(status)
    data = call("set_default_override", target="sub2", for_minutes=30)
    assert isinstance(data, dict)
    assert data["override"]["set_by"] == "mcp"
    assert "not an account or pool" in refused("set_default_override", target="unknown")
    assert call("clear_default_override") == {
        "override": None,
        "message": "default override cleared",
    }
    agents_on(fake_claude, [stopped(tmp_path)], include_all=True)
    assert "lives on sub2" in refused("resume_session", session="t1", account="sub1")
    del multi


def test_mcp_new_session_on_an_account(
    multi: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = core.new_session
    monkeypatch.setattr(core, "new_session", lambda c, r, _p=None: original(c, r, FAST))
    arm_sub2(fake_claude, work)
    rest, row = about(
        call("new_session", directory=str(work), name="t1", account="sub2", trust=True)
    )
    assert rest["name"] == "t1"
    assert row["account"] == "sub2"
    listed = call("list_sessions")
    assert isinstance(listed, dict)
    del multi


def test_mcp_accounts_status_without_accounts(ctx: core.Context) -> None:
    assert call("accounts_status") == {"accounts": [], "override": None, "notices": []}
    del ctx


# --- review fixes (0.2.1) -------------------------------------------------------------------------


def test_restart_runs_the_identity_check_before_respawning(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    agents_on(fake_claude, [record("t1")], include_all=False)
    auth(fake_claude, home, SUB2_DIR, email="login-other")
    with pytest.raises(CcError, match="differs from the one pinned"):
        core.restart_session(multi, "t1", force=True)
    assert calls_of(fake_claude, ["respawn"]) == []


def test_restart_fresh_checks_the_replacement_before_stopping(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    agents_on(fake_claude, [record("t1", cwd=str(tmp_path))], include_all=False)
    auth(fake_claude, home, SUB2_DIR, loggedIn=False)
    with pytest.raises(CcError, match="not logged in"):
        core.restart_session(multi, "t1", force=True, fresh=True)
    assert calls_of(fake_claude, ["stop"]) == []  # still running


def test_heal_respawn_is_gated(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "attached_clients", lambda _s: [])
    agents_on(fake_claude, [record("t1")], include_all=False)
    auth(fake_claude, home, SUB2_DIR, authMethod="api_key")
    with pytest.raises(CcError, match="authMethod is api_key"):
        core.heal_session(multi, "t1", wait=0.0, pacing=FAST)
    assert calls_of(fake_claude, ["respawn"]) == []


def test_supervisor_steps_are_gated(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    write_config(
        home,
        CONFIG + f"[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'sub2'\n"
        f"restart = 'fresh'\ndir = '{tmp_path}'\n",
    )
    ctx = reload(multi)
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    auth(fake_claude, home, SUB2_DIR, loggedIn=False)
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)
    entry = ctx.config.keepalive[0]
    with pytest.raises(CcError, match="not logged in"):
        sup._respawn(sup.memory("k"), session, 0.0)
    with pytest.raises(CcError, match="not logged in"):
        sup._restart(entry, session, sup.memory("k"), 0.0)
    assert calls_of(fake_claude, ["respawn"]) == []
    assert calls_of(fake_claude, ["stop"]) == []


def test_mcp_stop_needs_the_recorded_account(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(multi, include_all=False)[0]
    core._record_started(multi.paths, session, "sub1", "cli")
    assert not core.started_by_cc(multi.paths, session, "sub1")
    assert "was not started by cc" in refused("stop_session", session="t1")
    # A record's account is written once: a second start never moves it to another account.
    core._record_started(multi.paths, session, "sub2", "cli")
    assert not core.started_by_cc(multi.paths, session, "sub1")
    core.sessions.update(multi.paths, SID, lambda _: None)
    core._record_started(multi.paths, session, "sub2", "cli")
    assert core.started_by_cc(multi.paths, session, "sub1")
    rest, row = about(call("stop_session", session="t1"))
    assert rest == {
        "id": ID,
        "session_id": SID,
        "name": "t1",
        "cwd": row["cwd"],
        "account": "sub2",
        "backend": "bg",
        "sources": {},
        "stopped": True,
        "stopped_sessions": [SID],
        "skipped_independent": [],
        "skipped": [],
        "failed": [],
    }
    assert (row["backend"], row["account"]) == ("bg", "sub2")


def test_legacy_records_count_as_the_home_account(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("t1")])
    session = core.read_sessions(multi, include_all=False)[0]
    core._record_started(multi.paths, session)  # written before accounts existed
    assert core.started_by_cc(multi.paths, session, "sub1")


def test_an_id_on_two_accounts_is_ambiguous(multi: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1")])
    agents_on(fake_claude, [record("t1")], include_all=False)
    with pytest.raises(CcError, match="matches sessions on sub1, sub2"):
        core.attach_command(multi, ID)


def test_adopt_reserves_names_across_accounts(
    multi: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (home / SUB2_DIR / ".claude.json").write_text(
        json.dumps({"projects": {str(tmp_path.resolve()): {"hasTrustDialogAccepted": True}}})
    )
    fake_claude.agents([record("t1", id="0b0b0b0b", sessionId=SID.replace("a", "b"))])

    def stop_process(*_a: object, **_k: object) -> str:
        fake_claude.tools.gone(4242)
        return "exited after SIGTERM"

    monkeypatch.setattr(core, "stop_process", stop_process)
    arm_sub2(fake_claude, tmp_path)
    interactive = core.Session(
        kind="interactive",
        id="",
        session_id=SID,
        name="t1",
        cwd=str(tmp_path),
        pid=4242,
        status="idle",
        raw_state=None,
        started_at_ms=None,
        account="sub2",
    )
    target = core.AdoptTarget(interactive, "iTerm (external)", "Mon  5 Jan 09:00:00 2026")
    listed = {**record("t1", cwd=str(tmp_path)), "kind": "interactive", "id": "", "pid": 4242}
    folder = fake_claude.root / "accounts" / SUB2_DIR
    (folder / "agents_all.before.json").write_text(json.dumps([listed]))
    core.adopt_session(multi, target, core.NewRequest(detach=True), pacing=FAST)
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[bg.index("--name") + 1] == "t1-2"


def test_mcp_crew_spawn_inherits_real_account_and_lineage(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_id = "00000000-0000-4000-8000-000000000001"
    parent = record("parent", id="parent-job", sessionId=parent_id, cwd=str(tmp_path), pid=4321)
    child = record("worker", cwd=str(tmp_path))
    arm(fake_claude, "worker")
    fake_claude.agents([], include_all=True)
    agents_on(fake_claude, [parent], include_all=False)
    agents_on(fake_claude, [parent, child], include_all=True)
    job = multi.paths.home / SUB2_DIR / "jobs" / "parent-job"
    job.mkdir(parents=True)
    (job / "state.json").write_text(json.dumps({"respawnFlags": ["--permission-mode=plan"]}))
    sessions.update(
        multi.paths,
        parent_id,
        lambda _: sessions.Record("bg", str(tmp_path), "parent", account="sub2"),
    )
    monkeypatch.setattr(identity.os, "getppid", lambda: 4321)
    monkeypatch.setattr(core.Context, "load", lambda: multi)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    result = call("crew_spawn", task="delegate", name="worker")
    assert isinstance(result, dict)
    assert result["account"] == "sub2"
    _, row = about(result)
    assert row["account"] == "sub2"
    assert row["session_id"] == SID
    assert row["crew"] == {
        "parent": parent_id,
        "parent_name": "parent",
        "depth": 1,
        "independent": False,
        "children": 0,
    }
    bg = fake_claude.bg_call()
    assert bg["config_dir"] == str(multi.paths.home / SUB2_DIR)
    argv = bg["argv"]
    assert isinstance(argv, list)
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    child_record = sessions.read(multi.paths)[SID]
    assert child_record.account == "sub2"
    assert child_record.crew is not None
    assert child_record.crew.parent == parent_id
    tree = call("crew_tree")
    assert isinstance(tree, list)
    assert tree[0]["session_id"] == parent_id
    assert tree[0]["children"][0]["session_id"] == SID


# --- the same session id on two accounts (issue #18) ----------------------------------------------


OTHER_SID = SID.replace("a", "b")


def twin_sessions(
    ctx: core.Context, fake: FakeClaude, *, shared_conversation: bool = False
) -> core.Session:
    """The same short id on both accounts: `t1` on sub2 (managed by cc) and `t2` on sub1.

    The two are different conversations unless `shared_conversation`. Returns sub2's.
    """
    twin = record("t2", pid=1002)  # a process of its own: stopping one must not end the other
    if not shared_conversation:
        twin["sessionId"] = OTHER_SID
    fake.agents([twin])
    agents_on(fake, [record("t1", status="busy", state="working")], include_all=False)
    mine = next(s for s in core.read_sessions(ctx, include_all=False) if s.account == "sub2")
    core._record_started(ctx.paths, mine, "sub2")
    return mine


def stops_on(fake: FakeClaude) -> list[object]:
    return [c["config_dir"] for c in calls_of(fake, ["stop"])]


def test_stopping_a_session_already_found_never_looks_it_up_again(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    mine = twin_sessions(multi, fake_claude)
    with pytest.raises(CcError, match=r"sub1, sub2.*will not guess"):
        core.stop_session(multi, ID)  # as typed, the id is ambiguous: still refused
    assert not stops_on(fake_claude)
    stopped = core.stop_session(multi, ID, found=core.Chosen(mine), pacing=FAST)
    assert (stopped.account, stopped.session_id) == ("sub2", SID)
    assert stops_on(fake_claude) == [str(home / SUB2_DIR)]  # the other account is left alone


def test_mcp_stop_by_name_with_the_same_short_id_on_two_accounts(  # a guard: passes before too
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    twin_sessions(multi, fake_claude)
    stopped = call("stop_session", session="t1")
    assert isinstance(stopped, dict)
    assert stopped["stopped"] is True
    assert stops_on(fake_claude) == [str(home / SUB2_DIR)]
    live = {(s.account, s.name): s.live for s in core.read_sessions(multi, include_all=False)}
    assert live == {("sub1", "t2"): True, ("sub2", "t1"): False}  # the other one still runs
    assert "sub1, sub2" in refused("stop_session", session=ID)  # typed: still ambiguous


def test_a_conversation_two_accounts_run_is_refused_for_that_reason(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    twin_sessions(multi, fake_claude, shared_conversation=True)
    assert "its conversation now also runs as sub1" in refused("stop_session", session="t1")
    assert "will not guess" in refused("stop_session", session=ID)
    assert not stops_on(fake_claude)


def test_wait_idle_follows_the_session_on_its_own_account(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    mine = twin_sessions(multi, fake_claude)
    assert mine.state is not State.IDLE  # so the wait polls: the ref is the id both hold
    again = core._wait_idle(multi, mine, 0.2, FAST)
    assert (again.account, again.name) == ("sub2", "t1")


def test_rename_does_not_take_the_other_accounts_name_as_proof(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    twin_sessions(multi, fake_claude, shared_conversation=True)
    seen: list[bool] = []

    def held(
        ctx: core.Context,
        session: core.Session,
        request: core.SendRequest,
        pacing: core.Pacing = FAST,
        expect: Callable[[], bool] | None = None,
    ) -> core.SendResult:
        assert expect is not None
        fake_claude.agents([record("wanted")])  # only the OTHER account's twin carries the name
        seen.append(expect())
        view = core.view.parse_view([], None)
        return core.SendResult(session, request.text, view, view, "effect observed")

    monkeypatch.setattr(core, "send_message_held", held)
    core.rename_session(multi, "t1", "wanted", FAST)
    assert seen == [False]


# --- restart --fresh checks the folder the launch uses (issue #18) --------------------------------


def fresh_entry(home: Path, directory: str) -> core.Context:
    write_config(
        home,
        CONFIG
        + "[new]\ncode_dir = '~/code'\n"
        + "[[keepalive]]\nkey = 'k'\nname = 't1'\npermission = 'plan'\naccount = 'sub2'\n"
        f"dir = '{directory}'\nrestart = 'fresh'\n",
    )
    return core.Context.load(home, tmux_dir=None)


def auth_cwds(fake: FakeClaude) -> list[str]:
    return [str(c["cwd"]) for c in calls_of(fake, ["auth", "status"])]


@pytest.mark.parametrize("spelling", ["~/proj", "proj-in-code"])
def test_restart_fresh_checks_the_folder_the_launch_uses(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    spelling: str,
) -> None:
    """`~/x` is under the config's home, a bare name under `[new] code_dir`: as `new` reads them."""
    target = home / "proj" if spelling.startswith("~") else home / "code" / spelling
    target.mkdir(parents=True)
    ctx = fresh_entry(home, spelling)
    agents_on(fake_claude, [record("t1", cwd=str(target))], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    core.check_replacement_account(ctx, session, core.NewRequest(dir=spelling, detach=True))
    assert auth_cwds(fake_claude)[-1] == str(target.resolve())


def test_restart_fresh_refuses_a_missing_folder_before_stopping(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    ctx = fresh_entry(home, "gone")
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    core._record_started(ctx.paths, session, "sub2")
    keepalive.bind(ctx.paths, "k", session)
    with pytest.raises(CcError, match="directory does not exist"):
        core.restart_session(ctx, "t1", fresh=True, force=True, pacing=FAST)
    assert not calls_of(fake_claude, ["stop"])  # the session is left running


def test_the_supervisor_checks_the_launch_folder_too(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = home / "code" / "proj"
    target.mkdir(parents=True)
    ctx = fresh_entry(home, "proj")
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)

    def halt(*_args: object, **_kwargs: object) -> str:
        msg = "past the check"
        raise CcError(msg)

    monkeypatch.setattr(core, "stop_held", halt)  # nothing is stopped: only the check is wanted
    with pytest.raises(CcError, match="past the check"):
        sup._restart(ctx.config.keepalive[0], session, sup.memory("k"), 0.0)
    assert auth_cwds(fake_claude)[-1] == str(target.resolve())


def test_without_accounts_a_missing_folder_is_not_looked_up_early(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    session = core.parse_agents(json.dumps([record("t1")]))[0]
    core.check_replacement_account(ctx, session, core.NewRequest(dir="/nowhere/at/all"))


def test_the_restart_command_refuses_a_missing_folder_before_stopping(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    ctx = fresh_entry(home, "gone")
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    core._record_started(ctx.paths, session, "sub2")
    keepalive.bind(ctx.paths, "k", session)
    result = runner.invoke(cli.app, ["restart", "t1", "--fresh", "--force"])
    assert result.exit_code == 1
    assert f"directory does not exist: {Path('gone').resolve()}" in result.output  # as `new` says
    assert not calls_of(fake_claude, ["stop"])


def test_the_restart_command_refuses_a_repo_not_cloned_yet_before_stopping(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    ctx = fresh_entry(home, "owner/repo")
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    core._record_started(ctx.paths, session, "sub2")
    keepalive.bind(ctx.paths, "k", session)
    result = runner.invoke(cli.app, ["restart", "t1", "--fresh", "--force"])
    assert result.exit_code == 1
    assert "is not cloned yet" in result.output
    assert "clone it first" in result.output
    assert not calls_of(fake_claude, ["stop"])
    assert not (home / "code" / "repo").exists()  # nothing cloned or created


def test_a_refused_supervisor_restart_keeps_the_ladder_and_backs_off(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    ctx = fresh_entry(home, "gone")
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)
    entry = ctx.config.keepalive[0]
    mem = sup.memory("k")
    mem.respawns, mem.healed_at, mem.restarts = supervise.RESPAWN_ATTEMPTS, 50.0, 1
    now = 1000.0
    for _ in range(3):  # several passes: the first is refused, the rest wait out the back-off
        obs = supervise.Observation(
            now, alive=True, online=True, busy=False, attached=False, bridge=None
        )
        action, why = supervise._decide_unhealthy(obs, mem, "problem")
        if action == supervise.RESTART:
            with pytest.raises(CcError, match="directory does not exist"):
                sup.act(entry, session, action, now)
        else:
            assert action == supervise.WAIT
            assert "backing off" in why
        assert (mem.respawns, mem.healed_at, mem.restarts) == (
            supervise.RESPAWN_ATTEMPTS,
            50.0,
            1,
        )
        now += 1.0
    assert mem.next_restart_at > now
    assert not calls_of(fake_claude, ["respawn", "stop"])
    obs = supervise.Observation(
        mem.next_restart_at + 1, alive=True, online=True, busy=False, attached=False, bridge=None
    )
    assert supervise._decide_unhealthy(obs, mem, "problem")[0] == supervise.RESTART  # not RESPAWN


# --- a stop acts on the job that was chosen, through the real stop path (issue #18) ---------------

CHILD_SID = SID.replace("a", "c")
CHILD_ID = "0c0c0c0c"


def root_job(**extra: object) -> dict[str, object]:
    return record("t1", **extra)


def child_job() -> dict[str, object]:
    return record("kid", id=CHILD_ID, sessionId=CHILD_SID, pid=1003)


def crew_pair(ctx: core.Context, fake: FakeClaude) -> core.Session:
    """Root `t1` and its child `kid`, both live on sub2 and both started by cc there."""
    agents_on(fake, [root_job(), child_job()], include_all=False)
    for uuid, parent, name in ((SID, None, "t1"), (CHILD_SID, SID, "kid")):
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(
            ctx.paths,
            uuid,
            lambda _, c=crew, n=name: sessions.Record("bg", "/", n, account="sub2", crew=c),
        )
    return next(s for s in core.read_sessions(ctx, include_all=False) if s.name == "t1")


def swap_when_root_is_locked(
    monkeypatch: pytest.MonkeyPatch, swap: Callable[[], None], *, in_cascade: bool = False
) -> None:
    """Run `swap` (a job change made outside ccs) as the stop reaches the root's lock or cascade."""
    done: list[bool] = []
    real_lock = keepalive.session_lock
    real_cascade = core._cascade

    @contextlib.contextmanager
    def lock(paths: Paths, session_id: str, *, wait: float = 30.0) -> Generator[None]:
        if session_id == SID and not done and not in_cascade:
            done.append(True)  # it waited for the lock, and the job changed meanwhile
            swap()
        with real_lock(paths, session_id, wait=wait):
            yield

    def cascade(
        ctx: core.Context,
        target: core.Session,
        found: list[core.Session],
        outcome: core.StopResult,
        pacing: core.Pacing | None,
    ) -> None:
        if in_cascade and not done:
            done.append(True)
            swap()
        real_cascade(ctx, target, found, outcome, pacing)

    monkeypatch.setattr(keepalive, "session_lock", lock)
    monkeypatch.setattr(core, "_cascade", cascade)


def stopped_jobs(fake: FakeClaude) -> list[str]:
    return [str(c["argv"][1]) for c in calls_of(fake, ["stop"]) if isinstance(c["argv"], list)]


def renamed_extra(session: core.Session) -> bool:
    return session.name == "t1"


@pytest.mark.parametrize("scenario", ["replaced", "renamed", "two-accounts", "ended"])
def test_a_stop_refuses_the_job_that_changed_before_its_lock(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    chosen = crew_pair(multi, fake_claude)
    changes: dict[str, Callable[[], None]] = {
        "replaced": lambda: agents_on(
            fake_claude,
            [root_job(id="0b0b0b0b", pid=1004, startedAt=1_800_000_000_000), child_job()],
            include_all=False,
        ),
        "renamed": lambda: agents_on(
            fake_claude, [record("elsewhere"), child_job()], include_all=False
        ),
        "two-accounts": lambda: fake_claude.agents([record("t1", id="0f0f0f0f", pid=1005)]),
        "ended": lambda: agents_on(fake_claude, [child_job()], include_all=False),
    }
    swap_when_root_is_locked(monkeypatch, changes[scenario])
    with pytest.raises(CcError):
        core.stop_session(multi, SID, found=core.Chosen(chosen, renamed_extra), pacing=FAST)
    assert stopped_jobs(fake_claude) == []  # nothing: not the child, not whatever runs now


def test_a_job_swapped_after_the_last_check_is_refused_by_the_stop_itself(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude can change jobs outside ccs's locks: the window is the cascade, and `stop_held`
    refuses the new job (the child is already stopped by then, which is the window left open)."""
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(
        monkeypatch,
        lambda: agents_on(
            fake_claude,
            [root_job(id="0b0b0b0b", pid=1004), child_job()],
            include_all=False,
        ),
        in_cascade=True,
    )
    with pytest.raises(CcError, match="now runs as job 0b0b0b0b"):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert "0b0b0b0b" not in stopped_jobs(fake_claude)


def test_an_ordinary_stop_with_children_still_stops_them_first(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    chosen = crew_pair(multi, fake_claude)
    result = core.StopResult()
    stopped = core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST, result=result)
    assert stopped.session_id == SID
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]
    assert result.stopped == [CHILD_SID, SID]


def test_a_stop_by_ref_with_children_still_works(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    crew_pair(multi, fake_claude)
    core.stop_session(multi, "t1", pacing=FAST)
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]


# --- the same, for a stop asked by name (`ccs stop NAME`) -----------------------------------------


def moved_to_tmux(fake: FakeClaude, home: Path) -> None:
    """`ccs move t1 --to tmux` while the stop waits: the bg job is gone, a pane runs the chat."""
    agents_on(fake, [child_job()], include_all=False)
    pane = home / "pane-root.json"
    pane.write_text(
        json.dumps(
            {
                "kind": "interactive",
                "sessionId": SID,
                "name": "t1",
                "cwd": "/",
                "pid": os.getpid(),  # a process that runs
                "status": "idle",
                "startedAt": 1_800_000_000_000,
            }
        )
    )
    folder = fake.root / "accounts" / SUB2_DIR / "interactive"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pane-root.json").write_text(pane.read_text())


def test_a_forced_stop_of_a_keepalive_session_still_stops_its_children_first(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    write_config(home, CONFIG + "[[keepalive]]\nkey = 'k'\nname = 't1'\npermission = 'plan'\n")
    ctx = reload(multi)
    mine = crew_pair(ctx, fake_claude)
    keepalive.bind(ctx.paths, "k", mine)
    with pytest.raises(CcError, match="keepalive session"):
        core.stop_session(ctx, "t1", pacing=FAST)
    assert stopped_jobs(fake_claude) == []
    core.stop_session(ctx, "t1", force=True, pacing=FAST)
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]


# --- the root differs between being resolved and being checked: one table, both ways of asking ----
#
# Each row swaps what claude lists while the stop waits for the root's lock, then stops "t1" (which
# has a child) as a chosen job, through the real path, and asserts which `claude stop` calls were
# made. A stop by name is not part of this: it is unchanged (see the pull request).

NEW_SID = SID.replace("a", "d")


def full_listing_only(fake: FakeClaude) -> None:
    """The root's replacement is live but only the full listing (`--all`) shows it."""
    agents_on(fake, [child_job()], include_all=False)
    agents_on(fake, [record("t1", id="0b0b0b0b", pid=1004), child_job()], include_all=True)


def ended_everywhere(fake: FakeClaude) -> None:
    agents_on(fake, [child_job()], include_all=False)
    agents_on(fake, [child_job()], include_all=True)


def other_account_unreadable(fake: FakeClaude) -> None:
    for name in ("agents.json", "agents_all.json"):
        (fake.root / name).write_text("not json")


REFUSED_ROWS: dict[str, Callable[[FakeClaude], None]] = {
    "same job, new conversation (/clear)": lambda f: agents_on(
        f, [root_job(sessionId=NEW_SID), child_job()], include_all=False
    ),
    "same conversation, another job": lambda f: agents_on(
        f, [root_job(id="0b0b0b0b", pid=1004), child_job()], include_all=False
    ),
    "same conversation, another account": lambda f: f.agents(
        [record("t1", id="0f0f0f0f", pid=1005)]
    ),
    "same conversation, live outside ccs": lambda f: moved_to_tmux(f, f.root.parent),
    "replacement only in the full listing": full_listing_only,
    "another account unreadable": other_account_unreadable,
}


@pytest.mark.parametrize("row", list(REFUSED_ROWS))
def test_the_root_that_differs_is_refused_before_any_child_is_stopped(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(monkeypatch, lambda: REFUSED_ROWS[row](fake_claude))
    with pytest.raises(CcError):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == []


def test_a_chosen_root_that_really_ended_is_refused(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(monkeypatch, lambda: ended_everywhere(fake_claude))
    with pytest.raises(CcError, match="has ended"):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == []


def test_a_root_that_gets_its_conversation_id_is_stopped_under_that_conversations_lock(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = crew_pair(multi, fake_claude)
    starting_root = root_job(sessionId="", pid=None, status=None, startedAt=int(time.time() * 1000))
    agents_on(fake_claude, [starting_root, child_job()], include_all=True)
    agents_on(fake_claude, [child_job()], include_all=False)
    sessions.update(
        multi.paths,
        SID,
        lambda r: replace(r, starting_since=datetime.now(tz=UTC).isoformat()) if r else r,
    )
    keys: list[str] = []
    real_lock = keepalive.session_lock
    real_cascade = core._cascade
    during: list[bool] = []

    @contextlib.contextmanager
    def lock(paths: Paths, session_id: str, *, wait: float = 30.0) -> Generator[None]:
        keys.append(session_id)
        if session_id == ID and len(keys) == 1:  # it got its conversation id while stop waited
            agents_on(fake_claude, [root_job(), child_job()], include_all=False)
            agents_on(fake_claude, [root_job(), child_job()], include_all=True)
        with real_lock(paths, session_id, wait=wait):
            yield

    def cascade(
        ctx: core.Context,
        target: core.Session,
        found: list[core.Session],
        outcome: core.StopResult,
        pacing: core.Pacing | None,
    ) -> None:
        for key, free in ((SID, False), (ID, True)):  # held: the conversation's, not the job's
            try:
                with real_lock(ctx.paths, key, wait=0.0):
                    during.append(free)
            except CcError:
                during.append(not free)
        real_cascade(ctx, target, found, outcome, pacing)

    monkeypatch.setattr(keepalive, "session_lock", lock)
    monkeypatch.setattr(core, "_cascade", cascade)
    row = replace(mine, session_id="", pid=None)
    core.stop_session(multi, ID, found=core.Chosen(row), pacing=FAST)
    assert keys[:2] == [ID, SID]
    assert during == [True, True]
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]


# --- a row in the full listing is not proof that the job runs -------------------------------------


def stopped_but_listed(fake: FakeClaude) -> None:
    gone = root_job(pid=None, status=None, state="stopped")
    for full in (False, True):
        agents_on(fake, [gone, child_job()], include_all=full)


@pytest.mark.parametrize("still", [None, renamed_extra], ids=["caller", "supervisor"])
def test_a_chosen_job_that_is_listed_as_stopped_is_refused_before_its_children(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    still: Callable[[core.Session], bool] | None,
) -> None:
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(monkeypatch, lambda: stopped_but_listed(fake_claude))
    with pytest.raises(CcError, match="has ended"):
        core.stop_session(multi, SID, found=core.Chosen(chosen, still), pacing=FAST)
    assert stopped_jobs(fake_claude) == []  # no `claude stop` call at all


def test_a_job_that_is_still_starting_is_not_taken_for_a_stopped_one(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    mine = crew_pair(multi, fake_claude)
    now = int(time.time() * 1000)
    starting_root = root_job(pid=None, status=None, startedAt=now)
    for full in (False, True):
        agents_on(fake_claude, [starting_root, child_job()], include_all=full)
    sessions.update(
        multi.paths,
        SID,
        lambda r: replace(r, starting_since=datetime.now(tz=UTC).isoformat()) if r else r,
    )
    core.stop_session(
        multi, SID, found=core.Chosen(replace(mine, pid=None, started_at_ms=now)), pacing=FAST
    )
    assert ID in stopped_jobs(fake_claude)  # asked to stop, as for any starting job


def test_a_replacement_that_is_still_starting_counts_as_running_elsewhere(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = crew_pair(multi, fake_claude)
    now = int(time.time() * 1000)
    sessions.update(
        multi.paths,
        SID,
        lambda r: replace(r, starting_since=datetime.now(tz=UTC).isoformat()) if r else r,
    )

    def swap() -> None:  # the chosen job runs, and another job for the chat has no pid yet
        starting = root_job(id="0b0b0b0b", pid=None, status=None, startedAt=now)
        for full in (False, True):
            agents_on(fake_claude, [root_job(), starting, child_job()], include_all=full)

    swap_when_root_is_locked(monkeypatch, swap)
    with pytest.raises(CcError):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == []


def test_a_chosen_job_missing_from_the_listing_is_refused_not_stopped_by_its_saved_pid(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(monkeypatch, lambda: ended_everywhere(fake_claude))
    with pytest.raises(CcError, match="has ended since it was chosen"):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == []


def test_a_job_that_replaces_the_starting_one_while_it_is_stopped_is_not_stopped(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time() * 1000)
    starting = root_job(pid=None, status=None, startedAt=now)
    for full in (False, True):
        agents_on(fake_claude, [starting], include_all=full)
    sessions.update(
        multi.paths,
        SID,
        lambda r: (
            replace(r, starting_since=datetime.now(tz=UTC).isoformat())
            if r
            else sessions.Record("bg", "/", "t1", account="sub2")
        ),
    )
    mine = next(s for s in core.read_sessions(multi, include_all=True) if s.name == "t1")

    def replaced(
        ctx: core.Context,
        seen: core.Observed,
        account: core.Account | None,
        who: str,
        pacing: core.Pacing,
    ) -> core.Observed:
        for full in (False, True):  # the starting job went away; a new one runs the chat
            agents_on(fake_claude, [root_job(id="0b0b0b0b", pid=1004)], include_all=full)
        return core.observe(ctx, SID, account)

    monkeypatch.setattr(core, "_stop_starting", replaced)
    with pytest.raises(CcError, match="now runs as job 0b0b0b0b"):
        core.stop_session(multi, SID, found=core.Chosen(mine), pacing=FAST)
    assert "0b0b0b0b" not in stopped_jobs(fake_claude)


def test_a_chosen_row_that_was_renamed_since_but_still_matches_is_stopped(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    chosen = crew_pair(multi, fake_claude)
    stale = replace(chosen, name="before-the-rename")  # the row the caller holds is out of date
    core.stop_session(multi, SID, found=core.Chosen(stale, renamed_extra), pacing=FAST)
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]


def test_a_chosen_job_listed_with_a_pid_that_is_gone_is_refused_before_its_children(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = crew_pair(multi, fake_claude)
    swap_when_root_is_locked(monkeypatch, lambda: fake_claude.tools.gone(chosen.pid or 0))
    with pytest.raises(CcError, match="has ended since it was chosen"):
        core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == []  # the row stays listed; ps says nothing runs


def test_a_chosen_bg_job_with_a_new_pid_under_the_same_job_id_is_still_the_job(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    chosen = crew_pair(multi, fake_claude)
    agents_on(fake_claude, [root_job(pid=1099), child_job()], include_all=False)
    agents_on(fake_claude, [root_job(pid=1099), child_job()], include_all=True)
    core.stop_session(multi, SID, found=core.Chosen(chosen), pacing=FAST)
    assert stopped_jobs(fake_claude) == [CHILD_ID, ID]


# --- pools by usage, through the commands (issue 240) ----------------------------------------


NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)


def evidence(
    ctx: core.Context, name: str, percent: float, ends: datetime, mark: bool = False
) -> None:
    path = usage.evidence_path(ctx.paths.state_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body: dict[str, object] = {"v": 1}
    if mark:
        body["mark"] = {"marked_at": int(NOW.timestamp()), "until": int(ends.timestamp())}
    else:
        body["five_hour"] = {"used_percentage": percent, "resets_at": int(ends.timestamp())}
    path.write_text(json.dumps(body), encoding="utf-8")


FUTURE = datetime.now(UTC) + timedelta(hours=2)


def test_i1_a_pool_skips_a_cooling_account_and_explain_says_so(
    multi: core.Context, work: Path
) -> None:
    evidence(multi, "sub1", 100.0, FUTURE)
    lines = explain(multi, work, pool="subs")
    assert "launches on: sub2" in lines
    assert any("pool subs: skipped sub1 (cooling until" in line for line in lines)
    chosen = core.choose_account(multi, core.NewRequest(pool="subs"), work)
    assert chosen.account is not None
    assert (chosen.account.name, chosen.chosen_by) == ("sub2", "pool:subs+cli")  # unchanged form


def test_i2_an_override_or_repo_rule_naming_a_pool_goes_through_the_pool_rule(
    multi: core.Context, work: Path
) -> None:
    evidence(multi, "sub1", 100.0, FUTURE)
    account_ops.account_use(multi, "subs", for_="5h")
    assert "launches on: sub2" in explain(multi, work)
    account_ops.account_use(multi, None, clear=True)
    (work / ".cc.toml").write_text('pool = "subs"\n')
    assert "launches on: sub2" in explain(multi, work)


def test_i3_an_account_named_directly_is_used_while_cooling_with_one_note(
    multi: core.Context, work: Path
) -> None:
    evidence(multi, "sub1", 100.0, FUTURE, mark=True)
    chosen = core.choose_account(multi, core.NewRequest(account="sub1"), work)
    assert chosen.account is not None
    assert chosen.account.name == "sub1"
    assert [n for n in chosen.notes if "cooling" in n] == [chosen.notes[0]]
    assert chosen.notes[0].startswith("sub1 is cooling until")


def test_i4_unreadable_evidence_makes_a_pool_skip_the_account(
    multi: core.Context, work: Path
) -> None:
    path = usage.evidence_path(multi.paths.state_dir, "sub1")
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    lines = explain(multi, work, pool="subs")
    assert "launches on: sub2" in lines
    assert any("sub1: usage cannot tell" in line and "usage clear sub1" in line for line in lines)


def test_i5_ls_names_the_cooling_account_the_time_and_where_else_to_go(
    multi: core.Context,
) -> None:
    assert not any("cooling" in n for n in core.list_sessions(multi).notices)  # only while cooling
    evidence(multi, "sub1", 100.0, FUTURE)
    notices = core.list_sessions(multi).notices
    line = next(n for n in notices if n.startswith("sub1: cooling until"))
    assert "(5-hour 100%)" in line
    assert "sub2's usage is not known, it can be tried: `ccs new --account sub2`" in line
    assert "has usage left" not in line  # unknown is not available; no login check either
    assert "ccs account use sub2 --for 5h" in line
    assert line in core.format_plain(core.list_sessions(multi))
    assert line in list(core.list_sessions(multi).notices)
    assert line in json.loads(json.dumps(core.list_sessions(multi).as_dict()))["notices"]
    evidence(multi, "sub2", 10.0, FUTURE + timedelta(hours=1))
    line = next(n for n in core.list_sessions(multi).notices if n.startswith("sub1: cooling"))
    assert "sub2 has usage left: `ccs new --account sub2`" in line
    evidence(multi, "sub2", 100.0, FUTURE + timedelta(hours=1))
    assert "no other account is free" in next(
        n for n in core.list_sessions(multi).notices if n.startswith("sub1: cooling")
    )


def test_i6_ls_says_when_an_evidence_file_cannot_be_read(multi: core.Context) -> None:
    path = usage.evidence_path(multi.paths.state_dir, "sub2")
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    assert any(
        n.startswith("sub2: usage evidence unreadable") and "usage clear sub2" in n
        for n in core.list_sessions(multi).notices
    )


def test_i7_a_failing_usage_read_never_fails_or_changes_the_listing(
    multi: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = core.list_sessions(multi).notices

    def boom(*_args: object, **_kwargs: object) -> usage.Status:
        msg = "disk"
        raise OSError(msg)

    monkeypatch.setattr(usage, "status", boom)
    assert core.list_sessions(multi).notices == before
    assert accounts.usage_notices(multi.config, multi.paths) == []


def test_i8_account_ls_says_it_too(multi: core.Context) -> None:
    evidence(multi, "sub1", 100.0, FUTURE)
    report = account_ops.account_list(multi)
    assert any(n.startswith("sub1: cooling until") for n in report.notices)
    assert any(n.startswith("sub1: cooling until") for n in report.as_dict()["notices"])  # type: ignore[union-attr]  # ty: ignore[unresolved-attribute]


def test_i9_rv1_ccs_claude_never_allocates_by_usage(
    multi: core.Context,
    execve: list[tuple[list[str], dict[str, str]]],
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--continue` and `--resume` belong to one account: the pool's first, cooling or not."""
    evidence(multi, "sub1", 100.0, FUTURE)
    monkeypatch.chdir(work)
    for args in (["--continue"], ["--resume", "00000000-0000-4000-8000-000000000001"]):
        result = runner.invoke(cli.app, ["claude", "--pool=subs", *args])
        assert result.exit_code == 0, result.output
        argv, env = execve[-1]
        assert "CLAUDE_CONFIG_DIR" not in env  # sub1, the pool's first, though it is cooling
        assert argv[1:] == args
        assert "sub1 is cooling until" in result.stderr  # RV1: one line, naming --account
        assert "--account" in result.stderr
        assert result.stdout == ""  # RV2: stdout is exactly what it was


def test_rv2_ccs_claude_says_what_the_pool_skipped_on_stderr(
    multi: core.Context,
    execve: list[tuple[list[str], dict[str, str]]],
    fake_claude: FakeClaude,
    home: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth(fake_claude, home, "home", loggedIn=False)
    monkeypatch.chdir(work)
    result = runner.invoke(cli.app, ["claude", "--pool=subs", "-p", "hi"])
    assert result.exit_code == 0, result.output
    assert execve[-1][1]["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    assert "pool subs: skipped" in result.stderr
    assert result.stdout == ""


def test_rv3_a_time_beyond_datetime_is_cannot_tell_and_allocation_goes_on(
    multi: core.Context, work: Path
) -> None:
    path = usage.evidence_path(multi.paths.state_dir, "sub1")
    path.parent.mkdir(parents=True)
    for body in (
        '{"v": 1, "five_hour": {"used_percentage": 100, "resets_at": 1e20}}',
        '{"v": 1, "mark": {"marked_at": 1, "until": 1e20}}',
    ):
        path.write_text(body, encoding="utf-8")
        assert usage.status(multi.paths.state_dir, "sub1").kind is usage.Kind.CANNOT_TELL
        assert "launches on: sub2" in explain(multi, work, pool="subs")
        assert any("sub1" in n for n in core.list_sessions(multi).notices)


def test_rv5_a_linked_usage_folder_is_named_not_followed_and_not_removed(
    multi: core.Context, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "sub1.json").write_text("{}", encoding="utf-8")
    folder = multi.paths.state_dir / "usage"
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(target)
    status = usage.status(multi.paths.state_dir, "sub1")
    assert status.kind is usage.Kind.CANNOT_TELL
    assert "link" in status.why
    assert "usage clear" not in status.why  # the command it names must work
    for command in (["usage", "clear", "sub1"], ["usage", "mark", "sub1"]):
        result = runner.invoke(cli.app, command)
        assert result.exit_code == 1
        assert str(folder) in result.output
        assert "remove the link" in result.output
    assert folder.is_symlink()
    assert [p.name for p in target.iterdir()] == ["sub1.json"]
