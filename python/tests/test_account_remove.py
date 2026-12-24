"""`ccs account rm`, `chosen_by` in the list, and the Remote Control account warning.

Every row of the case table in the pull request is a test here: what uses the account (a running
or starting session, the default override, a pool, a repo rule, a keepalive entry, an alias,
`accounts.default`) against what cc can read (a list or the records unreadable refuses).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, account_remove, accounts, cli, core, sessions
from agent_sessions.config import config_path
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude
from tests.test_accounts_core import (
    CONFIG,
    SUB2_DIR,
    agents_on,
    arm_sub2,
    multi,
    write_config,
)
from tests.test_core_new import FAST, SID, record
from tests.test_mcp import call, fast

__all__ = ["fast", "multi"]  # fixtures from test_accounts_core and test_mcp

runner = CliRunner()
COMMENTED = """\
# the owner's own file
[new]
backend = "bg"  # keep

[accounts]
default = "sub1"  # the usual

# the home account
[accounts.sub1]
config_dir = ""

# the second subscription
[accounts.sub2]
config_dir = "~/.claude-sub2"
label = "second"

[accounts.sub3]
config_dir = "~/.claude-sub3"

# colours
[picker.account_colors]
sub2 = "red"
sub3 = "green"

[supervise]
# poll slowly
tick = 30
"""


CLEAN = CONFIG.split("[pools.subs]")[0]  # two accounts, no pool: sub2 is used by nothing


@pytest.fixture
def solo(multi: core.Context, home: Path) -> core.Context:
    """`multi` with no pool naming sub2."""
    write_config(home, CLEAN)
    return core.Context.load(home, tmux_dir=multi.tmux_dir)


def mark_keys(home: Path) -> Path:
    """The account folder with everything an `rm` must never touch, beside ccs's links."""
    folder = home / SUB2_DIR
    (home / ".claude").mkdir(exist_ok=True)
    for name in ("skills", "settings.json"):
        (home / ".claude" / name).mkdir(exist_ok=True)
        (folder / name).symlink_to(home / ".claude" / name)
    (folder / ".credentials.json").write_text("secret", encoding="utf-8")
    (folder / "projects" / "p").mkdir(parents=True)
    (folder / "projects" / "p" / f"{SID}.jsonl").write_text("{}\n", encoding="utf-8")
    return folder


def snapshot(folder: Path) -> dict[str, str]:
    """Every file and link under `folder`, with its content or target."""
    seen: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        rel = str(path.relative_to(folder))
        if path.is_symlink():
            seen[rel] = f"-> {path.readlink()}"
        elif path.is_file():
            seen[rel] = path.read_text(encoding="utf-8")
    return seen


def refusal(ctx: core.Context, name: str = "sub2") -> str:
    with pytest.raises(CcError) as error:
        account_remove.account_rm(ctx, name)
    return str(error.value)


def reload(ctx: core.Context, home: Path) -> core.Context:
    return core.Context.load(home, tmux_dir=ctx.tmux_dir)


# --- what uses it (the first column of the case table) --------------------------------------------


def test_a_running_session_refuses_and_changes_nothing(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    folder = mark_keys(home)
    before, text = snapshot(folder), config_path(home).read_text(encoding="utf-8")
    agents_on(fake_claude, [record("busy-one")], include_all=True)
    agents_on(fake_claude, [record("busy-one")], include_all=False)
    message = refusal(multi)
    assert "session busy-one is running or starting on it" in message
    assert snapshot(folder) == before
    assert config_path(home).read_text(encoding="utf-8") == text


def test_a_starting_session_refuses(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [], include_all=True)
    started = datetime.now(tz=UTC).isoformat(timespec="seconds")
    sessions.update(
        multi.paths,
        SID,
        lambda _: sessions.Record(
            backend="bg",
            dir="/x",
            name="launching",
            account="sub2",
            chosen_by="cli",
            starting_since=started,
        ),
    )
    assert "session launching is running or starting on it" in refusal(multi)


def test_a_stopped_session_does_not_refuse_and_is_said(
    solo: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    mark_keys(home)
    agents_on(fake_claude, [], include_all=False)
    stopped = record("old", pid=None, status="stopped", state="stopped")
    agents_on(fake_claude, [stopped], include_all=True)
    sessions.update(
        solo.paths,
        SID,
        lambda _: sessions.Record(
            backend="bg", dir="/x", name="old", account="sub2", chosen_by="cli"
        ),
    )
    out = "\n".join(account_remove.account_rm(solo, "sub2"))
    assert "1 recorded session(s) on it stay recorded" in out


def test_an_unreadable_session_list_refuses(multi: core.Context, fake_claude: FakeClaude) -> None:
    folder = fake_claude.root / "accounts" / SUB2_DIR
    (folder / "agents_all.json").write_text("not json", encoding="utf-8")
    message = refusal(multi)
    assert "cannot tell whether a session uses it: its session list cannot be read" in message


def test_unreadable_records_refuse(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [], include_all=True)
    multi.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    multi.paths.sessions_file.write_text("not json", encoding="utf-8")
    assert "cc's session records cannot be read" in refusal(multi)


@pytest.mark.parametrize("target", ["sub2", "subs"])
def test_the_active_override_refuses_by_account_or_pool(multi: core.Context, target: str) -> None:
    account_ops.account_use(multi, target, for_="2h")
    assert f"the default override names {target}" in refusal(multi)


def test_an_expired_override_does_not_refuse(solo: core.Context, home: Path) -> None:
    mark_keys(home)
    now = datetime.now(tz=UTC)
    then = now - timedelta(hours=3)  # set three hours ago, for two: over an hour ago
    accounts.set_override(
        solo.config, solo.paths, "sub2", until=then + timedelta(hours=2), set_by="cli", now=then
    )
    assert account_remove.account_rm(solo, "sub2")[0] == "account sub2:"


def test_a_broken_override_file_refuses(multi: core.Context) -> None:
    accounts.override_file(multi.paths).write_text("junk = [", encoding="utf-8")
    assert "cannot tell whether the default override names it" in refusal(multi)


def test_config_references_each_refuse(multi: core.Context, home: Path) -> None:
    text = (
        CONFIG
        + '[repos]\n"~/code/*" = "sub2"\n'
        + '[[keepalive]]\nkey = "k"\npermission = "plan"\naccount = "sub2"\n'
        + '[aliases]\nagents2 = ["--account", "sub2"]\n'
    ).replace("[accounts]\n", '[accounts]\ndefault = "sub2"\n', 1)
    write_config(home, text)
    message = refusal(reload(multi, home))
    for line in (
        "accounts.default is sub2",
        "pool subs lists it",
        '[repos] "~/code/*" names it',
        "[[keepalive]] entry 'k' runs on it",
        "[aliases] agents2 passes it",
    ):
        assert f"  - {line}" in message


def test_the_home_account_and_unknown_names_refuse(multi: core.Context) -> None:
    assert "home account" in refusal(multi, "sub1")
    with pytest.raises(CcError, match="is a pool, not an account"):
        account_remove.account_rm(multi, "subs")
    with pytest.raises(CcError, match="not a configured account"):
        account_remove.account_rm(multi, "nope")


def test_without_accounts_it_is_refused(ctx: core.Context) -> None:
    with pytest.raises(CcError, match="accounts are not configured"):
        account_remove.account_rm(ctx, "sub2")


# --- what it removes (the second column) ----------------------------------------------------------


def test_removes_the_entry_and_its_links_and_nothing_else(multi: core.Context, home: Path) -> None:
    folder = mark_keys(home)
    write_config(home, COMMENTED)
    ctx = reload(multi, home)
    out = account_remove.account_rm(ctx, "sub2")
    assert "links removed: settings.json, skills" in "\n".join(out)
    text = config_path(home).read_text(encoding="utf-8")
    assert text == COMMENTED.replace(
        '[accounts.sub2]\nconfig_dir = "~/.claude-sub2"\nlabel = "second"\n', ""
    ).replace('sub2 = "red"\n', "")
    # every comment and other setting stays, including the comment above the removed table
    for kept in ("# the owner's own file", "# the usual", "# the second subscription", "# poll"):
        assert kept in text
    assert reload(ctx, home).config.accounts.account("sub2") is None  # pyrefly: ignore[missing-attribute] set
    # the folder, its login, its transcript and the other account's links are all still there
    assert (folder / ".credentials.json").read_text(encoding="utf-8") == "secret"
    assert (folder / "projects" / "p" / f"{SID}.jsonl").is_file()
    assert not (folder / "skills").exists()
    assert (home / ".claude" / "skills").is_dir()
    assert "kept:" in "\n".join(out)
    assert "state.json" not in "\n".join(out)


def test_only_links_ccs_can_prove_are_removed_and_the_rest_is_named(
    solo: core.Context, home: Path
) -> None:
    folder = mark_keys(home)
    (folder / "settings.json").unlink()
    (folder / "settings.json").symlink_to(home / "somewhere-else")  # a link, but not ccs's
    (folder / "agents").mkdir()  # in the share list, not a link
    (folder / "plugins").symlink_to(home / ".claude" / "skills")  # right folder, wrong name
    out = "\n".join(account_remove.account_rm(solo, "sub2"))
    assert not (folder / "skills").is_symlink()
    assert (folder / "settings.json").is_symlink()
    assert (folder / "agents").is_dir()
    assert (folder / "plugins").is_symlink()
    assert "links removed: skills" in out
    assert "link left: settings.json (a link to" in out
    assert "link left: agents (a file or folder of its own" in out
    assert "plugins (a link to" in out


def test_a_colour_that_moves_is_said(multi: core.Context, home: Path) -> None:
    write_config(home, CLEAN + '[picker.account_colors]\nsub2 = "red"\n')
    ctx = reload(multi, home)
    out = account_remove.account_rm(ctx, "sub2")
    assert not any("colour changed" in line for line in out)
    write_config(home, COMMENTED.replace('sub2 = "red"\n', "").replace('sub3 = "green"\n', ""))
    out = account_remove.account_rm(reload(multi, home), "sub2")
    assert any("colour changed (default palette order): sub3" in line for line in out)


def test_an_entry_it_cannot_remove_by_line_leaves_the_file_byte_for_byte(
    multi: core.Context, home: Path
) -> None:
    inline = (
        '[accounts]\nsub1 = { config_dir = "" }\n'
        'sub2 = { config_dir = "~/.claude-sub2" }\n'
        '[pools.subs]\naccounts = ["sub1"]\n'
    )
    write_config(home, inline)
    path = config_path(home)
    before = path.read_bytes()
    message = refusal(reload(multi, home))
    assert "not written as a plain table" in message
    assert path.read_bytes() == before


def test_a_file_changed_meanwhile_is_not_overwritten(multi: core.Context, home: Path) -> None:
    path = config_path(home)
    raw = path.read_bytes()
    path.write_text(path.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    with pytest.raises(CcError, match="changed while it was being read"):
        account_remove.write_config(path, raw, "")
    assert path.read_text(encoding="utf-8").endswith("# edited\n")


def test_the_mode_of_the_file_is_kept(solo: core.Context, home: Path) -> None:
    path = config_path(home)
    path.chmod(0o640)
    account_remove.account_rm(solo, "sub2")
    assert path.stat().st_mode & 0o777 == 0o640
    assert not [p for p in path.parent.iterdir() if p.name.startswith(f".{path.name}.")]


# --- a file another tool writes -------------------------------------------------------------------


MANAGED = "# Managed by ansible-mac (agent_sessions role). Do not edit this file.\n"


def test_a_managed_file_is_refused_and_untouched(multi: core.Context, home: Path) -> None:
    folder = mark_keys(home)
    write_config(home, MANAGED + CLEAN)
    path = config_path(home)
    before, links = path.read_bytes(), snapshot(folder)
    message = refusal(reload(multi, home))
    assert "its header says: Managed by ansible-mac" in message
    assert "comes back at the next render" in message
    assert "--links-only" in message
    assert path.read_bytes() == before
    assert snapshot(folder) == links


def test_links_only_removes_links_and_says_the_entry_stays(multi: core.Context, home: Path) -> None:
    folder = mark_keys(home)
    write_config(home, MANAGED + CLEAN)
    path = config_path(home)
    before = path.read_bytes()
    out = account_remove.account_rm(reload(multi, home), "sub2", links_only=True)
    assert "sub2 is still configured" in "\n".join(out)
    assert path.read_bytes() == before
    assert not (folder / "skills").exists()
    assert (folder / ".credentials.json").is_file()


def test_a_config_that_is_a_link_is_treated_as_managed(multi: core.Context, home: Path) -> None:
    write_config(home, CLEAN)
    path = config_path(home)
    real = home / "dotfiles-config.toml"
    real.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.unlink()
    path.symlink_to(real)
    message = refusal(reload(multi, home))
    assert "a link, so the file it points to is written elsewhere" in message
    assert path.is_symlink()


def test_links_only_still_refuses_what_uses_the_account(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    agents_on(fake_claude, [record("busy")], include_all=True)
    agents_on(fake_claude, [record("busy")], include_all=False)
    with pytest.raises(CcError, match="busy is running"):
        account_remove.account_rm(multi, "sub2", links_only=True)


# --- the command ----------------------------------------------------------------------------------


def test_cli_rm(solo: core.Context, home: Path) -> None:
    mark_keys(home)
    result = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert result.exit_code == 0, result.output
    assert "removed [accounts.sub2]" in result.output
    assert "sub2" not in config_path(home).read_text(encoding="utf-8").replace("subs", "")
    again = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert again.exit_code == cli.EXIT_ERROR
    del solo


def test_cli_rm_refusal_lists_what_uses_it(multi: core.Context) -> None:
    account_ops.account_use(multi, "sub2")
    result = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert result.exit_code == cli.EXIT_ERROR
    assert "cannot remove sub2:" in result.output
    assert "  - the default override names sub2" in result.output


def test_rm_is_in_the_command_help() -> None:
    assert "rm" in runner.invoke(cli.app, ["account", "--help"]).output
    assert "--links-only" in runner.invoke(cli.app, ["account", "rm", "--help"]).output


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


# --- Remote Control running as another account ----------------------------------------------------


def bridge(home: Path, owner: str, mine: str = "uuid-mine", folder: str = SUB2_DIR) -> None:
    """A job on `folder`'s account whose Remote Control runs as `owner`; the login is `mine`."""
    base = home / folder
    (base / "jobs" / "j1").mkdir(parents=True, exist_ok=True)
    (base / "jobs" / "j1" / "state.json").write_text(
        json.dumps({"state": "idle", "bridgeOwnerAccountUuid": owner}), encoding="utf-8"
    )
    (base / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": mine}}), encoding="utf-8"
    )


WARNING = "account sub2: bridge owner: differs (a job's Remote Control runs as another login)"


def test_the_warning_is_doctors_own_check(multi: core.Context, home: Path) -> None:
    bridge(home, "uuid-other")
    report = core.doctor(multi)
    assert WARNING in report.problems
    account = multi.account("sub2")
    assert account is not None
    assert core.bridge_problem(multi, account) == WARNING


def test_account_status_and_ls_and_the_list_warn(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    bridge(home, "uuid-other")
    status = account_ops.account_status(multi, "sub2")
    assert WARNING in status.problems
    assert (
        WARNING
        in next(r for r in account_ops.account_list(multi).rows if r.name == "sub2").problems
    )
    assert WARNING in core.list_sessions(multi).notices
    result = runner.invoke(cli.app, ["account", "status", "sub2"])
    assert result.exit_code == cli.EXIT_PROBLEMS
    assert f"!! {WARNING}" in result.output
    listing = json.loads(runner.invoke(cli.app, ["list", "--json"]).output)
    assert WARNING in listing["notices"]
    assert "uuid-" not in json.dumps(listing)
    del fake_claude


@pytest.mark.parametrize("owner", ["uuid-mine", ""])
def test_a_matching_or_unknown_owner_says_nothing(
    multi: core.Context, home: Path, owner: str
) -> None:
    bridge(home, owner)
    assert WARNING not in account_ops.account_status(multi, "sub2").problems
    assert WARNING not in core.list_sessions(multi).notices


def test_nothing_readable_says_nothing(multi: core.Context, home: Path) -> None:
    bridge(home, "uuid-other")
    (home / SUB2_DIR / ".claude.json").write_text("not json", encoding="utf-8")
    account = multi.account("sub2")
    assert account is not None
    assert core.bridge_problem(multi, account) == ""
    (home / SUB2_DIR / "jobs" / "j1" / "state.json").write_text("not json", encoding="utf-8")
    assert WARNING not in core.list_sessions(multi).notices


def test_a_started_result_gets_a_note_and_stays_started(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    arm_sub2(fake_claude, work)
    bridge(home, "uuid-other")
    result = core.new_session(
        multi, core.NewRequest(dir=str(work), name="t1", detach=True, account="sub2"), FAST
    )
    assert result.outcome == "RC connected"
    assert WARNING in result.notes


def test_a_check_that_fails_never_turns_a_start_into_a_failure(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    arm_sub2(fake_claude, work)

    def fails(*_: object) -> object:
        message = "disk gone"
        raise OSError(message)

    monkeypatch.setattr(core, "_jobs_of", fails)
    result = core.new_session(
        multi, core.NewRequest(dir=str(work), name="t1", detach=True, account="sub2"), FAST
    )
    assert result.outcome == "RC connected"
    assert not any("bridge owner" in note for note in result.notes)
    del home


def test_the_note_reaches_mcp_clients(
    multi: core.Context, fake_claude: FakeClaude, home: Path, tmp_path: Path, fast: None
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    arm_sub2(fake_claude, work)
    bridge(home, "uuid-other")
    result = call("new_session", directory=str(work), name="t1", account="sub2", trust=True)
    assert isinstance(result, dict)
    assert WARNING in result["notes"]
    assert result["outcome"] == "RC connected"
    del multi, fast
