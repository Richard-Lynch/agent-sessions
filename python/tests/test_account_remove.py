"""`ccs account rm`: every row of the case table in the pull request is a test here.

Table A, what uses the account against what ccs can read: a running, a starting, a recorded tmux
session whose pane runs and is not listed, the override; and each source unreadable. Table B, each
link state against each moment of being stopped or changed. ccs never writes `config.toml`, so
every test also checks that file is byte for byte as it was.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, account_remove, accounts, cli, core, sessions
from agent_sessions.claude import tmux
from agent_sessions.config import config_path
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_accounts_core import CONFIG, SUB2_DIR, agents_on, multi, write_config
from tests.test_core_new import SID, record

__all__ = ["multi"]  # a fixture from test_accounts_core

runner = CliRunner()
CLEAN = CONFIG.split("[pools.subs]")[0]  # two accounts, no pool: nothing else names sub2
NAMES = ("settings.json", "skills")


@pytest.fixture
def solo(multi: core.Context, home: Path) -> core.Context:
    write_config(home, CLEAN)
    return core.Context.load(home, tmux_dir=multi.tmux_dir)


def folder_of(home: Path) -> Path:
    """sub2's folder: two ccs links, its login, a transcript."""
    folder = home / SUB2_DIR
    for name in NAMES:
        (home / ".claude" / name).mkdir(exist_ok=True)
        (folder / name).symlink_to(home / ".claude" / name)
    (folder / ".credentials.json").write_text("secret", encoding="utf-8")
    (folder / "projects").mkdir()
    (folder / "projects" / f"{SID}.jsonl").write_text("{}\n", encoding="utf-8")
    return folder


def kept(folder: Path) -> bool:
    return (folder / ".credentials.json").read_text(encoding="utf-8") == "secret" and (
        folder / "projects" / f"{SID}.jsonl"
    ).is_file()


def refusal(ctx: core.Context) -> str:
    with pytest.raises(CcError) as error:
        account_remove.account_rm(ctx, "sub2")
    return str(error.value)


def noted(ctx: core.Context, **fields: object) -> None:
    """A record of session SID on sub2, as `ccs` wrote it when it launched it."""
    values = {"backend": "bg", "dir": "/x", "name": "noted", "account": "sub2", "chosen_by": "cli"}
    sessions.update(ctx.paths, SID, lambda _: sessions.Record(**{**values, **fields}))  # pyrefly: ignore[bad-argument-type] test fields


def pane(*, dead: bool) -> tmux.Pane:
    return tmux.Pane("%1", 4000, dead, 0 if dead else None, 0, SID, 80, 24, tmux.session_name(SID))


# --- Table A: what uses it x what ccs can read ----------------------------------------------------


def test_a_running_session_refuses_and_changes_nothing(
    multi: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    folder = folder_of(home)
    text = config_path(home).read_bytes()
    for include_all in (True, False):
        agents_on(fake_claude, [record("busy-one")], include_all=include_all)
    assert "session busy-one is running or starting on it" in refusal(multi)
    assert (folder / "skills").is_symlink()
    assert config_path(home).read_bytes() == text


def test_a_session_on_another_account_does_not_count(
    solo: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    folder_of(home)
    agents_on(fake_claude, [record("elsewhere")], include_all=True, key="")
    assert account_remove.account_rm(solo, "sub2").done


def test_a_launch_noted_moments_ago_but_not_listed_refuses(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    agents_on(fake_claude, [], include_all=True)
    noted(
        multi, name="launching", starting_since=datetime.now(tz=UTC).isoformat(timespec="seconds")
    )
    assert "session launching was started moments ago and is not listed yet" in refusal(multi)


def test_a_recorded_tmux_session_whose_pane_runs_but_is_not_listed_refuses(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F3: a tmux launch records its account before its pane starts, with no starting_since."""
    agents_on(fake_claude, [], include_all=True)
    noted(multi, backend="tmux", name="pane-one")
    monkeypatch.setattr(tmux.Server, "panes", lambda _s: (pane(dead=False),))
    message = refusal(multi)
    assert "cannot tell whether session pane-one runs on it" in message
    assert "runs but claude lists no record" in message


def test_a_dead_pane_or_a_stopped_recorded_session_does_not_refuse(
    solo: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder_of(home)
    agents_on(fake_claude, [], include_all=True)
    noted(solo, backend="tmux", name="pane-one")
    monkeypatch.setattr(tmux.Server, "panes", lambda _s: (pane(dead=True),))
    assert account_remove.account_rm(solo, "sub2").done


def test_an_unreadable_session_list_refuses(multi: core.Context, fake_claude: FakeClaude) -> None:
    (fake_claude.root / "accounts" / SUB2_DIR / "agents_all.json").write_text("not json")
    assert "cannot tell whether a session uses it (its list:" in refusal(multi)


def test_unreadable_records_refuse(multi: core.Context, fake_claude: FakeClaude) -> None:
    agents_on(fake_claude, [], include_all=True)
    multi.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    multi.paths.sessions_file.write_text("not json", encoding="utf-8")
    assert "cannot tell whether a session uses it (" in refusal(multi)


def test_an_unreadable_tmux_server_refuses(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_on(fake_claude, [], include_all=True)

    def fail(_s: tmux.Server) -> tuple[tmux.Pane, ...]:
        msg = "cannot read: tmux went away"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(tmux.Server, "panes", fail)
    assert "tmux went away" in refusal(multi)


@pytest.mark.parametrize("target", ["sub2", "subs"])
def test_the_active_override_refuses_by_account_or_pool(multi: core.Context, target: str) -> None:
    account_ops.account_use(multi, target, for_="2h")
    assert f"the default override names {target}" in refusal(multi)


def test_an_expired_override_does_not_refuse(solo: core.Context, home: Path) -> None:
    folder_of(home)
    then = datetime.now(tz=UTC) - timedelta(hours=3)
    accounts.set_override(
        solo.config, solo.paths, "sub2", until=then + timedelta(hours=2), set_by="cli", now=then
    )
    assert account_remove.account_rm(solo, "sub2").done


def test_a_broken_override_file_refuses(multi: core.Context) -> None:
    accounts.override_file(multi.paths).write_text("junk = [", encoding="utf-8")
    assert "cannot tell whether the default override names it" in refusal(multi)


def test_without_accounts_it_is_refused(ctx: core.Context) -> None:
    with pytest.raises(CcError, match="accounts are not configured"):
        account_remove.account_rm(ctx, "sub2")


def test_the_home_account_and_unknown_names_refuse(multi: core.Context) -> None:
    with pytest.raises(CcError, match="home account"):
        account_remove.account_rm(multi, "sub1")
    with pytest.raises(CcError, match="is a pool, not an account"):
        account_remove.account_rm(multi, "subs")
    with pytest.raises(CcError, match="not a configured account"):
        account_remove.account_rm(multi, "nope")


def test_config_entries_that_name_it_are_listed_not_refused(
    multi: core.Context, home: Path
) -> None:
    text = (
        CONFIG
        + '[repos]\n"~/code/*" = "sub2"\n'
        + '[[keepalive]]\nkey = "k"\npermission = "plan"\naccount = "sub2"\n'
        + '[aliases]\nagents2 = ["--account", "sub2"]\n'
    ).replace("[accounts]\n", '[accounts]\ndefault = "sub2"\n', 1)
    write_config(home, text)
    ctx = core.Context.load(home, tmux_dir=multi.tmux_dir)
    out = "\n".join(account_remove.account_rm(ctx, "sub2").lines)
    for line in (
        "[accounts.sub2] and everything under it",
        "[pools.subs]: take sub2 out of its accounts",
        '[repos] "~/code/*" = "sub2"',
        "[[keepalive]] key 'k' runs on it",
        "[aliases] agents2 passes it",
        '[accounts] default = "sub2"',
    ):
        assert line in out
    assert config_path(home).read_text(encoding="utf-8") == text


# --- Table B: each link state x each moment ------------------------------------------------------


def test_removes_only_its_links_and_says_the_account_is_still_configured(
    solo: core.Context, home: Path
) -> None:
    folder = folder_of(home)
    (folder / "CLAUDE.md").symlink_to(home / ".claude" / "CLAUDE.md")  # in share, a link ccs made
    text = config_path(home).read_bytes()
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert result.done
    assert "links removed: settings.json, CLAUDE.md, skills" in out
    assert not any((folder / n).is_symlink() for n in (*NAMES, "CLAUDE.md"))
    assert (home / ".claude" / "skills").is_dir()  # the target is never touched
    assert kept(folder)
    assert "sub2 is STILL CONFIGURED: ccs never writes the config" in out
    assert "overwritten at its next render" in out
    assert config_path(home).read_bytes() == text
    assert accounts.get(core.Context.load(home, tmux_dir=solo.tmux_dir).config, "sub2")


def test_a_link_not_in_share_is_left_even_when_it_matches(solo: core.Context, home: Path) -> None:
    """F5: `share = ["skills"]`; an owner's settings.json link to the same place is not ccs's."""
    write_config(home, CLEAN.replace("[accounts]\n", '[accounts]\nshare = ["skills"]\n', 1))
    ctx = core.Context.load(home, tmux_dir=solo.tmux_dir)
    folder = folder_of(home)
    out = account_remove.account_rm(ctx, "sub2").lines
    assert not (folder / "skills").is_symlink()
    assert (folder / "settings.json").is_symlink()
    assert "links removed: skills" in "\n".join(out)


def test_links_elsewhere_files_and_folders_are_left_and_named(
    solo: core.Context, home: Path
) -> None:
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    (folder / "settings.json").symlink_to(home / "somewhere-else")
    (folder / "agents").mkdir()
    (folder / "commands").write_text("mine", encoding="utf-8")
    out = "\n".join(account_remove.account_rm(solo, "sub2").lines)
    assert (folder / "settings.json").readlink() == home / "somewhere-else"
    assert (folder / "agents").is_dir()
    assert (folder / "commands").read_text(encoding="utf-8") == "mine"
    assert "link left: settings.json (a link to" in out
    assert "link left: agents (a file or folder of its own" in out
    assert "link left: commands (a file or folder of its own" in out
    assert "links removed: skills" in out


def test_a_linked_account_folder_is_not_entered(solo: core.Context, home: Path) -> None:
    real = home / "real"
    real.mkdir()
    (real / "skills").symlink_to(home / ".claude" / "skills")
    (home / SUB2_DIR).rmdir()
    (home / SUB2_DIR).symlink_to(real)
    out = "\n".join(account_remove.account_rm(solo, "sub2").lines)
    assert "is itself a link: nothing inside it was touched" in out
    assert (real / "skills").is_symlink()


def swap_in(monkeypatch: pytest.MonkeyPatch, path: Path, how: str) -> None:
    """At the worst moment (the placeholder exists, the link is not yet moved) replace `path`."""
    original = account_remove.tempfile.mkstemp

    def mkstemp(*, dir: Path, prefix: str) -> tuple[int, str]:  # ruff: ignore[builtin-argument-shadowing] mkstemp's own keyword
        made = original(dir=dir, prefix=prefix)
        path.unlink()
        if how == "file":
            path.write_text("the owner's settings", encoding="utf-8")
        elif how == "folder":
            (path / "inner").mkdir(parents=True)
        elif how == "foreign-link":
            path.symlink_to("/somewhere/else")
        return made

    monkeypatch.setattr(account_remove.tempfile, "mkstemp", mkstemp)


@pytest.mark.parametrize("how", ["file", "folder", "foreign-link"])
def test_what_replaces_a_link_at_the_worst_moment_is_never_deleted(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """F2: the link is read after it is moved aside, so a replacement is put back, not deleted."""
    folder = folder_of(home)
    (folder / "settings.json").unlink()  # one link only: the swap hits it
    swap_in(monkeypatch, folder / "skills", how)
    result = account_remove.account_rm(solo, "sub2")
    path = folder / "skills"
    assert result.done
    if how == "file":
        assert path.read_text(encoding="utf-8") == "the owner's settings"
    elif how == "folder":
        assert (path / "inner").is_dir()
    else:
        assert path.readlink() == Path("/somewhere/else")
    assert not [p for p in folder.iterdir() if p.name.startswith(".skills.")]
    assert "links removed: none" in "\n".join(result.lines)


def test_a_link_that_vanishes_at_the_worst_moment_is_fine(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    swap_in(monkeypatch, folder / "skills", "gone")
    assert account_remove.account_rm(solo, "sub2").done


def test_a_name_taken_after_the_move_keeps_what_was_moved_and_says_so(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    swap_in(monkeypatch, folder / "skills", "foreign-link")

    def taken(_old: Path, new: Path, **_: object) -> None:
        new.write_text("newer still", encoding="utf-8")
        raise FileExistsError

    monkeypatch.setattr(os, "link", taken)
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert not result.done
    assert "NOT FINISHED" in out
    assert "another file took its place; what was there is kept as" in out
    assert (folder / "skills").read_text(encoding="utf-8") == "newer still"


def test_an_error_on_one_link_is_reported_and_the_rest_are_handled(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6: a failing link does not stop the others; a second run finishes the job."""
    folder = folder_of(home)
    real = account_remove.take_link

    def fails_on_settings(path: Path, target: Path) -> str:
        if path.name == "settings.json":
            raise PermissionError(13, "Permission denied")
        return real(path, target)

    with monkeypatch.context() as patched:
        patched.setattr(account_remove, "take_link", fails_on_settings)
        first = account_remove.account_rm(solo, "sub2")
    assert not first.done
    assert "settings.json (not finished: Permission denied; run it again)" in "\n".join(first.lines)
    assert not (folder / "skills").is_symlink()
    assert (folder / "settings.json").is_symlink()
    second = account_remove.account_rm(solo, "sub2")
    assert second.done
    assert not (folder / "settings.json").is_symlink()
    assert kept(folder)


def test_a_run_stopped_halfway_is_finished_by_the_next(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    real = account_remove.take_link

    def stops_on_skills(path: Path, target: Path) -> str:
        if path.name == "skills":
            raise KeyboardInterrupt
        return real(path, target)

    with monkeypatch.context() as patched:
        patched.setattr(account_remove, "take_link", stops_on_skills)
        with pytest.raises(KeyboardInterrupt):
            account_remove.account_rm(solo, "sub2")
    assert (folder / "skills").is_symlink()
    assert account_remove.account_rm(solo, "sub2").done
    assert not (folder / "skills").is_symlink()


def test_a_link_left_aside_by_a_killed_run_is_cleared_and_another_file_is_named(
    solo: core.Context, home: Path
) -> None:
    folder = folder_of(home)
    (folder / "skills").rename(folder / ".skills.abc123")  # killed after the move
    (folder / ".settings.json.x1").write_text("someone's", encoding="utf-8")
    out = "\n".join(account_remove.account_rm(solo, "sub2").lines)
    assert not (folder / ".skills.abc123").exists()
    assert (folder / ".settings.json.x1").read_text(encoding="utf-8") == "someone's"
    assert "link left: .settings.json.x1 (from an interrupted run; look at it)" in out


def test_running_it_again_has_nothing_left_to_do(solo: core.Context, home: Path) -> None:
    folder_of(home)
    account_remove.account_rm(solo, "sub2")
    again = account_remove.account_rm(solo, "sub2")
    assert again.done
    assert "links removed: none" in "\n".join(again.lines)


# --- the command ----------------------------------------------------------------------------------


def test_the_command_prints_the_result_and_exits_0(solo: core.Context, home: Path) -> None:
    folder_of(home)
    result = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert result.exit_code == 0, result.output
    assert "sub2 is STILL CONFIGURED" in result.output
    for word in ("@", "org-", "accountUuid"):
        assert word not in result.output


def test_the_command_exits_1_when_a_link_could_not_be_handled(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder_of(home)

    def fails(_path: Path, _target: Path) -> str:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(account_remove, "take_link", fails)
    result = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert result.exit_code == cli.EXIT_ERROR
    assert "NOT FINISHED" in result.output


def test_the_command_refuses_with_a_plain_list(multi: core.Context) -> None:
    account_ops.account_use(multi, "sub2", for_="2h")
    result = runner.invoke(cli.app, ["account", "rm", "sub2"])
    assert result.exit_code == cli.EXIT_ERROR
    assert "cannot remove sub2, nothing was changed:" in result.output
    assert "  - the default override names sub2" in result.output


def test_the_help_says_the_config_is_not_written() -> None:
    result = runner.invoke(cli.app, ["account", "rm", "--help"])
    assert "never writes config.toml" in " ".join(result.output.split())
    assert "NAME stays configured" in " ".join(result.output.split())
