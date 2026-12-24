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
    assert "a pane runs, claude lists none" in message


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
    assert "cannot tell whether a session uses it (its session list could not be read)" in refusal(
        multi
    )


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
    assert "cc's records or tmux could not be read" in refusal(multi)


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
        "[aliases] agents2 mentions sub2 or a pool of only it: check it",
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


@pytest.mark.parametrize(("how", "call"), [("foreign-link", "symlink"), ("file", "link")])
def test_a_name_taken_while_putting_back_keeps_both_and_says_so(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch, how: str, call: str
) -> None:
    """F21: put back only by a call that fails if the name is taken; never rename over it."""
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    swap_in(monkeypatch, folder / "skills", how)

    real = getattr(os, call)

    def taken(*args: Path, **kwargs: bool) -> None:
        if not isinstance(args[0], Path):  # pathlib's own call makes the test's foreign link
            return real(*args, **kwargs)
        Path(args[1]).write_text("newer still", encoding="utf-8")
        raise FileExistsError(17, "File exists")

    monkeypatch.setattr(os, call, taken)
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert not result.done
    assert "NOT FINISHED" in out
    assert "could not be put back (File exists); what was there is " in out
    assert (folder / "skills").read_text(encoding="utf-8") == "newer still"
    (aside,) = [p for p in folder.iterdir() if p.name.startswith(".skills.")]
    assert aside.is_symlink() or aside.read_text(encoding="utf-8") == "the owner's settings"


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


def stop_at(monkeypatch: pytest.MonkeyPatch, owner: object, name: str, *, when: str) -> None:
    """Raise KeyboardInterrupt at one step: after the move or the read, or putting back."""
    real = getattr(owner, name)

    def stops(*args: object, **kwargs: object) -> object:
        first = str(args[0])
        if when == "after-move" and name == "_target" and Path(first).name.startswith(".skills."):
            raise KeyboardInterrupt
        if when == "after-read" and name == "unlink" and Path(first).name.startswith(".skills."):
            raise KeyboardInterrupt
        if when == "putting-back" and isinstance(args[0], Path):  # the test's own link is a str
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, stops)


def aside_of(folder: Path) -> Path:
    (aside,) = [p for p in folder.iterdir() if p.name.startswith(".skills.")]
    return aside


@pytest.mark.parametrize("when", ["before", "after-move", "after-read", "putting-back"])
def test_a_run_stopped_inside_the_link_step_loses_nothing_and_the_next_run_says_so(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    with monkeypatch.context() as patched:
        if when == "before":
            real = account_remove.take_link

            def stops(path: Path, target: Path) -> str:
                raise KeyboardInterrupt

            patched.setattr(account_remove, "take_link", stops)
            del real
        elif when == "after-read":
            stop_at(patched, Path, "unlink", when=when)
        elif when == "after-move":
            stop_at(patched, account_remove, "_target", when=when)
        else:
            swap_in(patched, folder / "skills", "foreign-link")
            stop_at(patched, os, "symlink", when=when)
        with pytest.raises(KeyboardInterrupt):
            account_remove.account_rm(solo, "sub2")
    again = account_remove.account_rm(solo, "sub2")
    out = "\n".join(again.lines)
    assert again.done
    if when == "before":
        assert not (folder / "skills").is_symlink()  # the second run finished it
        return
    assert not (folder / "skills").exists()  # moved aside; the next run never deletes the leftover
    aside = aside_of(folder)
    assert aside.is_symlink()
    assert f"{aside.name} (set aside by an interrupted run; ccs does not delete it" in out
    assert aside.readlink() == (
        Path("/somewhere/else") if when == "putting-back" else home / ".claude" / "skills"
    )


def test_a_leftover_of_a_killed_run_is_named_and_never_deleted(
    solo: core.Context, home: Path
) -> None:
    folder = folder_of(home)
    (folder / ".skills.abc123").symlink_to(home / ".claude" / "skills")
    (folder / ".settings.json.x1").write_text("someone's", encoding="utf-8")
    out = "\n".join(account_remove.account_rm(solo, "sub2").lines)
    assert (folder / ".skills.abc123").is_symlink()
    assert (folder / ".settings.json.x1").read_text(encoding="utf-8") == "someone's"
    assert ".skills.abc123 (set aside by an interrupted run" in out
    assert ".settings.json.x1 (set aside by an interrupted run" in out


def test_a_name_that_cannot_be_looked_at_does_not_stop_the_others(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22: the first look and the leftovers search are inside the name's own handling."""
    folder = folder_of(home)
    real = account_remove.Path.glob

    def glob(self: Path, pattern: str) -> object:
        if pattern.startswith(".settings.json."):
            raise PermissionError(13, "Permission denied")
        return real(self, pattern)

    monkeypatch.setattr(account_remove.Path, "glob", glob)
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert not result.done
    assert "settings.json (not finished: Permission denied; run it again)" in out
    assert "NOT FINISHED" in out
    assert "links removed: skills" in out
    assert "STILL CONFIGURED" in out
    assert (folder / "settings.json").is_symlink()


def test_a_link_gone_between_two_looks_is_gone_not_an_error(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    real = account_remove.take_link

    def vanishes(path: Path, target: Path) -> str:
        path.unlink()
        return real(path, target)

    monkeypatch.setattr(account_remove, "take_link", vanishes)
    result = account_remove.account_rm(solo, "sub2")
    assert result.done
    assert not (folder / "skills").exists()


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


# --- the instructions, the output, and a check that only reads ------------------------------------


def with_config(multi: core.Context, home: Path, text: str) -> core.Context:
    write_config(home, text)
    return core.Context.load(home, tmux_dir=multi.tmux_dir)


def test_an_alias_is_listed_when_any_word_mentions_the_account_or_its_only_pool(
    multi: core.Context, home: Path
) -> None:
    text = (
        CLEAN
        + '[pools.solo]\naccounts = ["sub2"]\n'
        + '[aliases]\ncc1 = ["new", "--account", "sub2"]\ncc2 = ["--account=sub2"]\n'
        + 'cc3 = ["new", "--pool", "solo"]\ncc4 = ["--account", "sub1"]\ncc5 = ["new", "sub20"]\n'
    )
    out = "\n".join(account_remove.account_rm(with_config(multi, home, text), "sub2").lines)
    for alias in ("cc1", "cc2", "cc3"):
        assert f"[aliases] {alias} mentions sub2 or a pool of only it: check it" in out
    assert "cc4" not in out
    assert "cc5" not in out
    assert "a repo's own .cc.toml may name it too; ccs does not search for those" in out


def test_a_repo_rule_with_an_escape_and_a_line_break_cannot_forge_output(
    multi: core.Context, home: Path
) -> None:
    text = CLEAN + '[repos]\n"~/x\\u001b[31m\\nforged" = "sub2"\n'
    lines = account_remove.account_rm(with_config(multi, home, text), "sub2").lines
    assert not any("\x1b" in line or "\n" in line for line in lines)
    assert any("~/x[31m forged" in line for line in lines)


def readlink_fails_for(monkeypatch: pytest.MonkeyPatch, *, only_aside: bool) -> None:
    real = Path.readlink

    def readlink(self: Path) -> Path:
        if self.name.startswith(".skills.") or not only_aside:
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "readlink", readlink)


def test_a_failing_first_look_is_not_finished_not_a_normal_answer(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    readlink_fails_for(monkeypatch, only_aside=False)
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert not result.done
    assert "NOT FINISHED" in out
    assert "settings.json (not finished: Permission denied; run it again)" in out
    assert (folder / "skills").is_symlink()


def test_a_failing_read_after_the_move_keeps_what_was_moved_and_says_where(
    solo: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    readlink_fails_for(monkeypatch, only_aside=True)
    result = account_remove.account_rm(solo, "sub2")
    out = "\n".join(result.lines)
    assert not result.done
    assert "NOT FINISHED" in out
    assert "it could not be read (Permission denied); what was moved is " in out
    (aside,) = [p for p in folder.iterdir() if p.name.startswith(".skills.")]
    assert aside.name in out
    assert not (folder / "skills").exists()


def test_a_pool_of_only_this_account_says_replace_the_member_or_remove_the_pool(
    multi: core.Context, home: Path
) -> None:
    text = (
        CLEAN.replace("[accounts]\n", '[accounts]\ndefault = "solo"\n', 1)
        + '[pools.solo]\naccounts = ["sub2"]\n[repos]\n"~/x/*" = "solo"\n'
    )
    out = "\n".join(account_remove.account_rm(with_config(multi, home, text), "sub2").lines)
    assert "[pools.solo] has only sub2: replace the member, or remove the pool" in out
    assert '(it is named by [repos] "~/x/*", [accounts] default)' in out
    assert "take sub2 out of its accounts" not in out


def test_listing_errors_and_hostile_names_never_reach_the_output(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F24: a login in claude's error text, controls in a name and in a link target."""
    login = "alice" + chr(64) + "example.com"  # built, so no address sits in the source
    message = f"authentication failed for {login}, organisation org-123"

    def fails(*_: object, **__: object) -> tuple[list[object], dict[str, str]]:
        return [], {"sub2": message}

    with monkeypatch.context() as patched:
        patched.setattr(core, "read_sessions_tolerant", fails)
        text = refusal(multi)
    assert "its session list could not be read" in text
    assert "alice" not in text
    assert "org-123" not in text
    folder = folder_of(home)
    (folder / "settings.json").unlink()
    (folder / "settings.json").symlink_to("/x\x1b[31m\nforged line")
    write_config(home, CLEAN)
    ctx = core.Context.load(home, tmux_dir=multi.tmux_dir)
    agents_on(fake_claude, [record("na\x1bme\nforged")], include_all=True)
    agents_on(fake_claude, [record("na\x1bme\nforged")], include_all=False)
    assert "session name forged is running" in refusal(ctx)
    agents_on(fake_claude, [], include_all=True)
    out = "\n".join(account_remove.account_rm(ctx, "sub2").lines)
    assert "\x1b" not in out
    assert "a link to /x[31m forged line, not ccs's" in out


def state_of(ctx: core.Context, home: Path) -> bytes:
    """Everything cc keeps about sessions: records, bindings and the like."""
    root = ctx.paths.sessions_file.parent
    return b"".join(p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file())


@pytest.mark.parametrize("outcome", ["refused", "removed"])
def test_the_check_only_reads(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """F25: no following, so no pane label, record rewrite, binding or tmux rename."""
    followed: list[bool] = []
    real = core.Context.follow

    def watching(self: core.Context, found: list[core.Session]) -> object:
        followed.append(self.following)
        return real(self, found)

    monkeypatch.setattr(core.Context, "follow", watching)
    sent: list[tuple[str, ...]] = []
    original = tmux.Server.run

    def spy(self: tmux.Server, *args: str, **kwargs: object) -> str:
        sent.append(args)
        return original(self, *args, **kwargs)  # pyrefly: ignore[bad-argument-type] passed through

    monkeypatch.setattr(tmux.Server, "run", spy)
    if outcome == "refused":
        account_ops.account_use(multi, "sub2", for_="2h")
    else:
        write_config(home, CLEAN)
        multi = core.Context.load(home, tmux_dir=multi.tmux_dir)
        folder_of(home)
    agents_on(fake_claude, [record("other")], include_all=True, key="")
    noted(multi, account="sub1")
    before = state_of(multi, home)
    sent.clear()
    followed.clear()
    try:
        account_remove.account_rm(multi, "sub2")
    except CcError:
        assert outcome == "refused"
    assert state_of(multi, home) == before
    assert not any(followed)
    assert not [
        a for a in sent if a and a[0] not in {"list-panes", "display-message", "list-sessions"}
    ]
