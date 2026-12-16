"""`cli_alias`: the config key, the shims and their sync, and `ccs account aliases`."""

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, aliases, cli
from agent_sessions.config import Config, parse_config
from agent_sessions.errors import ConfigError

runner = CliRunner()

ALIASED = """
[accounts]
[accounts.sub1]
config_dir = ""
cli_alias = "cc1"
[accounts.sub2]
config_dir = "~/.claude-sub2"
cli_alias = "cc2"
"""

TWICE = """
[accounts.a]
config_dir = ""
cli_alias = "cc"
[accounts.b]
config_dir = "~/.b"
cli_alias = "cc"
"""
EDIT_NOTE = "edit the config, not this file"


def old_shim(account: str, executable: Path, home: Path) -> str:
    """The shim ccs wrote while an alias ran raw claude, byte for byte."""
    return (
        "#!/bin/sh\n"
        f"{aliases.MARKER} for account {account} (from {home}/.config/cc/config.toml); "
        f"{EDIT_NOTE}\n"
        f'exec {executable} claude --account {account} "$@"\n'
    )


@pytest.fixture
def ccs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for the installed ccs, on PATH: records its arguments, one per line."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    exe = bin_dir / "ccs"
    exe.write_text(
        f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > {tmp_path / "argv"}\n',
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return exe


def config(text: str = ALIASED) -> Config:
    return parse_config(text)


# --- the config key -------------------------------------------------------------------------------


def test_cli_alias_is_read_per_account() -> None:
    table = config().accounts
    assert table is not None
    assert [(a.name, a.cli_alias) for a in table.accounts] == [("sub1", "cc1"), ("sub2", "cc2")]
    assert table.shim_dir == ""
    plain = parse_config("[accounts.a]\nconfig_dir = ''\n").accounts
    assert plain is not None
    assert plain.accounts[0].cli_alias == ""


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[accounts.a]\nconfig_dir = ''\ncli_alias = 'c c'\n", "not a usable command name"),
        ("[accounts.a]\nconfig_dir = ''\ncli_alias = '../x'\n", "not a usable command name"),
        ("[accounts.a]\nconfig_dir = ''\ncli_alias = '-x'\n", "not a usable command name"),
        ("[accounts.a]\nconfig_dir = ''\ncli_alias = 'ccs'\n", "not ccs"),
        ("[accounts.a]\nconfig_dir = ''\ncli_alias = 2\n", "must be str"),
        (TWICE, "set on both a and b"),
        ("[accounts]\nshim_dir = 'bin'\n[accounts.a]\nconfig_dir = ''\n", "absolute"),
        ("[accounts.shim_dir]\nconfig_dir = ''\n", "reserved"),
    ],
)
def test_bad_cli_alias_is_refused(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(text)


def test_a_good_alias_may_use_dots_and_dashes() -> None:
    table = parse_config("[accounts.a]\nconfig_dir = ''\ncli_alias = 'Cc-1.x_y'\n").accounts
    assert table is not None
    assert table.accounts[0].cli_alias == "Cc-1.x_y"


# --- the shim -------------------------------------------------------------------------------------


def test_shim_text_execs_ccs_on_the_account(home: Path) -> None:
    text = aliases.shim_text("sub2", Path("/opt/my bin/ccs"), home)
    assert text.splitlines() == [
        "#!/bin/sh",
        f"{aliases.MARKER} for account sub2 (from {home}/.config/cc/config.toml); {EDIT_NOTE}",
        """exec '/opt/my bin/ccs' --account sub2 --no-worktree "$@\"""",
    ]


def test_a_shim_is_read_back_and_only_a_shim(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    shim = ccs.parent / "cc2"
    written = aliases.read_shim(shim)
    assert written == aliases.Written("sub2", ccs, str(home / ".config/cc/config.toml"))
    spaced = home / "my bin" / "ccs"
    other = home / "other"
    other.write_text(aliases.shim_text("sub1", spaced, home), encoding="utf-8")
    assert aliases.read_shim(other) == aliases.Written(
        "sub1", spaced, str(home / ".config/cc/config.toml")
    )
    text = shim.read_text(encoding="utf-8")
    lines = text.splitlines()
    not_shims = {
        "marker on another line": "#!/bin/sh\necho hi\n" + "\n".join(lines[1:]) + "\n",
        "edited copy": text + "echo debug\n",
        "edited exec": text.replace('"$@"', '--debug "$@"'),
        "an option dropped": text.replace(" --no-worktree", ""),
        "a command added": text.replace(" --account", " list --account"),
        "half old, half new": text.replace(" --account", " claude --account"),
        "accounts differ": text.replace("account sub2 (", "account sub1 ("),
        "greps for it": f"#!/bin/sh\ngrep -l '{aliases.MARKER}' ~/.local/bin/*\n",
        "no last newline": text.rstrip("\n"),
        "too big": text + "#" * 2000 + "\n",
        "badly quoted": text.replace(str(ccs), "'/a b"),
    }
    for name, body in not_shims.items():
        other.write_text(body, encoding="utf-8")
        assert aliases.read_shim(other) is None, name
    link = home / "link"
    link.symlink_to(shim)
    assert aliases.read_shim(link) is None
    assert aliases.read_shim(home / "missing") is None


def test_the_config_path_in_a_shim_is_one_line(tmp_path: Path, ccs: Path) -> None:
    odd = tmp_path / "a\nb"
    odd.mkdir()
    text = aliases.shim_text("sub2", ccs, odd)
    assert len(text.splitlines()) == 3
    assert "a?b" in text.splitlines()[1]
    (ccs.parent / "cc2").write_text(text, encoding="utf-8")
    assert aliases.read_shim(ccs.parent / "cc2") is not None


def test_the_shim_passes_its_arguments_through(home: Path, ccs: Path, tmp_path: Path) -> None:
    [shim] = [s for s in aliases.sync(config(), home, ccs) if s.alias == "cc2"]
    subprocess.run([shim.path, "-p", "two words", ""], check=True)
    argv = (tmp_path / "argv").read_text(encoding="utf-8").split("\n")[:-1]
    assert argv == ["--account", "sub2", "--no-worktree", "-p", "two words", ""]


# --- the shape before an alias meant ccs ---------------------------------------------------------


def test_an_old_shim_is_ours_and_is_rewritten(home: Path, ccs: Path) -> None:
    for alias, account in (("cc1", "sub1"), ("cc2", "sub2")):
        shim = ccs.parent / alias
        shim.write_text(old_shim(account, ccs, home), encoding="utf-8")
        shim.chmod(0o755)
        assert aliases.read_shim(shim) == aliases.Written(
            account, ccs, str(home / ".config/cc/config.toml")
        )
    assert [s.status for s in aliases.sync(config(), home, ccs, write=False)] == ["outdated"] * 2
    assert [s.status for s in aliases.sync(config(), home, ccs)] == ["written"] * 2
    for alias, account in (("cc1", "sub1"), ("cc2", "sub2")):
        text = (ccs.parent / alias).read_text(encoding="utf-8")
        assert text == aliases.shim_text(account, ccs, home)
    assert [s.status for s in aliases.sync(config(), home, ccs, write=False)] == ["ok"] * 2


def test_an_old_shim_no_longer_configured_is_removed(home: Path, ccs: Path) -> None:
    stale = ccs.parent / "cc9"
    stale.write_text(old_shim("sub2", ccs, home), encoding="utf-8")
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.status) for s in shims][2:] == [("cc9", "removed")]
    assert not stale.exists()


def test_an_edited_old_shim_is_a_collision(home: Path, ccs: Path) -> None:
    text = old_shim("sub2", ccs, home)
    shim = ccs.parent / "cc2"
    edits = {
        "edited exec": text.replace('"$@"', '--debug "$@"'),
        "a line added": text + "echo debug\n",
        "another command": text.replace(" claude ", " new "),
        "account dropped": text.replace(" --account sub2", ""),
        "accounts differ": text.replace("--account sub2", "--account sub1"),
        "a command before ccs": text.replace("exec ", "exec env "),
    }
    for name, body in edits.items():
        assert body != text, name
        shim.write_text(body, encoding="utf-8")
        assert aliases.sync(config(), home, ccs)[1].status == "collision", name
        assert shim.read_text(encoding="utf-8") == body, name
        aliases.sync(parse_config(""), home, ccs)  # nor is it stale, so never removed
        assert shim.read_text(encoding="utf-8") == body, name


# --- sync -----------------------------------------------------------------------------------------


def test_sync_writes_then_leaves_alone(home: Path, ccs: Path) -> None:
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.account, s.status) for s in shims] == [
        ("cc1", "sub1", "written"),
        ("cc2", "sub2", "written"),
    ]
    path = ccs.parent / "cc2"
    assert path.stat().st_mode & 0o777 == 0o755
    assert path.read_text(encoding="utf-8") == aliases.shim_text("sub2", ccs, home)
    before = path.stat().st_mtime_ns
    assert {s.status for s in aliases.sync(config(), home, ccs)} == {"ok"}
    assert path.stat().st_mtime_ns == before
    assert not [p for p in ccs.parent.iterdir() if p.name.startswith(".")]  # no temp files left


def test_sync_rewrites_a_changed_shim(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    moved = config(ALIASED.replace('cli_alias = "cc2"', 'cli_alias = "cc3"').replace("cc1", "cc2"))
    shims = aliases.sync(moved, home, ccs)
    assert [(s.alias, s.account, s.status) for s in shims] == [
        ("cc2", "sub1", "written"),
        ("cc3", "sub2", "written"),
        ("cc1", "", "removed"),
    ]
    assert "--account sub1" in (ccs.parent / "cc2").read_text(encoding="utf-8")
    assert not (ccs.parent / "cc1").exists()


def test_sync_fixes_a_shim_that_lost_its_mode(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    (ccs.parent / "cc1").chmod(0o644)
    assert aliases.sync(config(), home, ccs, write=False)[0].status == "outdated"
    assert aliases.sync(config(), home, ccs)[0].status == "written"
    assert (ccs.parent / "cc1").stat().st_mode & 0o777 == 0o755


def test_sync_removes_a_shim_no_longer_configured(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    fewer = config(ALIASED.replace('cli_alias = "cc2"\n', ""))
    assert [(s.alias, s.status) for s in aliases.sync(fewer, home, ccs, write=False)] == [
        ("cc1", "ok"),
        ("cc2", "stale"),
    ]
    assert (ccs.parent / "cc2").exists()  # a check changes nothing
    assert [(s.alias, s.status) for s in aliases.sync(fewer, home, ccs)] == [
        ("cc1", "ok"),
        ("cc2", "removed"),
    ]
    assert not (ccs.parent / "cc2").exists()
    # With no [accounts] at all, the last shim goes too.
    assert [s.status for s in aliases.sync(parse_config(""), home, ccs)] == ["removed"]
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["ccs"]


def test_sync_never_touches_a_file_it_did_not_write(home: Path, ccs: Path) -> None:
    mine = ccs.parent / "cc2"
    mine.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    link = ccs.parent / "cc1"
    link.symlink_to(ccs)
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision"), ("cc2", "collision")]
    assert mine.read_text(encoding="utf-8") == "#!/bin/sh\necho mine\n"
    assert link.is_symlink()
    assert aliases.problems(shims)[1] == (
        f"cli_alias cc2: {mine} exists and is not a ccs shim; left alone"
    )
    # Not configured and not a shim: never stale either.
    assert aliases.sync(parse_config(""), home, ccs) == []
    assert mine.exists()


def test_sync_never_removes_a_look_alike(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    text = (ccs.parent / "cc2").read_text(encoding="utf-8")
    keep = {
        "cc2-debug": text + "echo debug\n",
        "find-shims": f"#!/bin/sh\ngrep -l '{aliases.MARKER}' ~/.local/bin/*\n",
        "moved": "#!/bin/sh\necho\n" + "\n".join(text.splitlines()[1:]) + "\n",
    }
    for name, body in keep.items():
        (ccs.parent / name).write_text(body, encoding="utf-8")
    shims = aliases.sync(parse_config(""), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "removed"), ("cc2", "removed")]
    assert sorted(p.name for p in ccs.parent.iterdir()) == sorted(["ccs", *keep])


def test_sync_leaves_another_installs_and_another_homes_shims(
    home: Path, ccs: Path, tmp_path: Path
) -> None:
    other_ccs = tmp_path / "other-ccs"
    other_ccs.write_text("", encoding="utf-8")
    (ccs.parent / "theirs").write_text(aliases.shim_text("sub2", other_ccs, home), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    (ccs.parent / "other-home").write_text(aliases.shim_text("sub2", ccs, elsewhere), "utf-8")
    assert aliases.sync(parse_config(""), home, ccs) == []
    # `HOME=/tmp/x ccs …` reads another (empty) config: only that config's shims go.
    aliases.sync(config(), home, ccs)
    shims = aliases.sync(parse_config(""), elsewhere, ccs)
    assert [(s.alias, s.status) for s in shims] == [("other-home", "removed")]
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["cc1", "cc2", "ccs", "theirs"]
    # A shim whose ccs is gone is broken: it goes, whoever wrote it.
    other_ccs.unlink()
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.status) for s in shims][2:] == [("theirs", "removed")]


def test_sync_survives_a_shim_removed_under_it(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = ccs.parent / "cc9"
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [gone])  # another run removed it first
    assert [(s.alias, s.status) for s in aliases.sync(parse_config(""), home, ccs)] == [
        ("cc9", "removed")
    ]


def test_sync_goes_to_shim_dir_when_set(home: Path, ccs: Path) -> None:
    (home / "bin").mkdir()
    text = ALIASED.replace("[accounts]\n", '[accounts]\nshim_dir = "~/bin"\n')
    shims = aliases.sync(config(text), home, ccs)
    assert {s.path.parent for s in shims} == {home / "bin"}
    assert str(ccs) in (home / "bin" / "cc1").read_text(encoding="utf-8")


def test_sync_reports_a_directory_it_cannot_write(home: Path, ccs: Path) -> None:
    text = ALIASED.replace("[accounts]\n", '[accounts]\nshim_dir = "~/missing"\n')
    shims = aliases.sync(config(text), home, ccs)
    assert all(s.status.startswith("error: ") for s in shims)
    assert len(aliases.problems(shims)) == 2


# --- autosync, at every ccs run -------------------------------------------------------------------


def write_config(home: Path, text: str = ALIASED) -> None:
    path = home / ".config" / "cc" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    (home / ".claude-sub2").mkdir(exist_ok=True)


def test_running_executable_needs_a_command_path(ccs: Path) -> None:
    assert aliases.running_executable(str(ccs)) == ccs
    assert aliases.running_executable("ccs") is None  # a bare name: nothing to point at
    assert aliases.running_executable("/x/agent_sessions/__main__.py") is None  # python -m
    assert aliases.running_executable(str(ccs.parent / "gone")) is None


def test_autosync_writes_shims_beside_ccs(home: Path, ccs: Path) -> None:
    write_config(home)
    assert aliases.autosync(home, str(ccs)) == []
    assert (ccs.parent / "cc1").exists()
    assert (ccs.parent / "cc2").exists()


def test_autosync_skips_a_ccs_off_path(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # e.g. the uv tool's own venv, as `ccs mcp` runs
    assert aliases.autosync(home, str(ccs)) == []
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["ccs"]
    (home / "bin").mkdir()
    write_config(home, ALIASED.replace("[accounts]\n", '[accounts]\nshim_dir = "~/bin"\n'))
    assert aliases.autosync(home, str(ccs)) == []  # shim_dir set: it says where, so sync
    assert sorted(p.name for p in (home / "bin").iterdir()) == ["cc1", "cc2"]


def test_path_entries_with_a_tilde_count(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / "ccs"
    exe.write_bytes(ccs.read_bytes())
    exe.chmod(0o755)
    write_config(home)
    monkeypatch.setenv("PATH", "~/.local/bin:/usr/bin:/bin")  # as zsh leaves a quoted ~
    assert aliases.autosync(home, str(exe)) == []
    assert (bin_dir / "cc1").exists()
    monkeypatch.setattr(sys, "argv", [str(exe)])
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == 0, result.output
    assert "!!" not in result.output


def test_autosync_is_quiet_about_a_bad_config(home: Path, ccs: Path) -> None:
    write_config(home, "[nope]\n")
    assert aliases.autosync(home, str(ccs)) == []
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["ccs"]


def test_autosync_does_nothing_under_python_m(home: Path, ccs: Path) -> None:
    write_config(home)
    assert aliases.autosync(home, "/x/agent_sessions/__main__.py") == []
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["ccs"]


def test_entry_warns_on_stderr_and_still_runs(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(home)
    (ccs.parent / "cc2").write_text("not mine\n", encoding="utf-8")
    seen: list[list[str]] = []
    tree = cli._command_tree()  # the zsh init is written from the real tree, `app` stubbed below
    monkeypatch.setattr(cli, "_command_tree", lambda: tree)
    monkeypatch.setattr(cli, "app", seen.append)
    monkeypatch.setattr(sys, "argv", [str(ccs), "list"])
    cli.entry()
    assert seen == [["list"]]
    assert (ccs.parent / "cc1").exists()
    err = capsys.readouterr().err
    assert err == (
        f"ccs: cli_alias cc2: {ccs.parent / 'cc2'} exists and is not a ccs shim; left alone "
        "(see `ccs account aliases`)\n"
    )


def test_entry_syncs_for_mcp_through_the_path_symlink(
    home: Path, ccs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    venv = tmp_path / "uv" / "tools" / "agent-sessions" / "bin"
    venv.mkdir(parents=True)
    ccs.rename(venv / "ccs")
    ccs.symlink_to(venv / "ccs")  # ~/.local/bin/ccs -> the uv tool venv, as uv leaves it
    tree = cli._command_tree()  # the zsh init is written from the real tree, `app` stubbed below
    monkeypatch.setattr(cli, "_command_tree", lambda: tree)
    monkeypatch.setattr(cli, "app", lambda _argv: None)
    monkeypatch.setattr(sys, "argv", [str(ccs), "mcp"])  # as Claude Code starts the server now
    cli.entry()
    assert (ccs.parent / "cc1").exists()
    assert str(ccs) in (ccs.parent / "cc1").read_text(encoding="utf-8")


def test_entry_for_mcp_through_the_old_venv_path_names_the_path_ccs(
    home: Path, ccs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    venv = tmp_path / "uv" / "tools" / "agent-sessions" / "bin"
    venv.mkdir(parents=True)
    ccs.rename(venv / "ccs")
    ccs.symlink_to(venv / "ccs")
    tree = cli._command_tree()  # the zsh init is written from the real tree, `app` stubbed below
    monkeypatch.setattr(cli, "_command_tree", lambda: tree)
    monkeypatch.setattr(cli, "app", lambda _argv: None)
    monkeypatch.setattr(sys, "argv", [str(venv / "ccs"), "mcp"])  # a pre-0.18.0 registration
    cli.entry()
    shim = (ccs.parent / "cc1").read_text(encoding="utf-8")
    assert str(ccs) in shim
    assert str(venv) not in shim
    assert sorted(p.name for p in venv.iterdir()) == ["ccs"]


def test_entry_for_mcp_with_a_minimal_path_skips_cleanly(
    home: Path,
    ccs: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(home)
    seen: list[list[str]] = []
    monkeypatch.setattr(cli, "app", seen.append)
    monkeypatch.setattr(sys, "argv", [str(ccs), "mcp"])
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # e.g. a launchd-started claude's environment
    cli.entry()
    assert seen == [["mcp"]]
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["ccs"]
    assert capsys.readouterr().err == ""


def test_entry_skips_the_sync_while_completing(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    tree = cli._command_tree()  # the zsh init is written from the real tree, `app` stubbed below
    monkeypatch.setattr(cli, "_command_tree", lambda: tree)
    monkeypatch.setattr(cli, "app", lambda _argv: None)
    monkeypatch.setattr(sys, "argv", [str(ccs), "new"])
    monkeypatch.setenv("_CCS_COMPLETE", "complete_zsh")
    cli.entry()
    assert not (ccs.parent / "cc1").exists()


# --- ccs account aliases --------------------------------------------------------------------------


def test_account_aliases_and_check(home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(home)
    monkeypatch.setattr(sys, "argv", [str(ccs)])
    monkeypatch.setenv("PATH", str(ccs.parent))
    result = runner.invoke(cli.app, ["account", "aliases", "--check"])
    assert result.exit_code == cli.EXIT_PROBLEMS, result.output
    assert [line.split()[:3] for line in result.output.splitlines()] == [
        ["ALIAS", "ACCOUNT", "STATUS"],
        ["cc1", "sub1", "missing"],
        ["cc2", "sub2", "missing"],
    ]
    assert not (ccs.parent / "cc1").exists()
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == 0, result.output
    assert "written" in result.output
    assert "!!" not in result.output
    result = runner.invoke(cli.app, ["account", "aliases", "--check"])
    assert result.exit_code == 0, result.output
    assert [line.split()[2] for line in result.output.splitlines()[1:]] == ["ok", "ok"]


def test_account_aliases_notes_a_directory_off_path(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    monkeypatch.setattr(sys, "argv", [str(ccs)])
    monkeypatch.setenv("PATH", "/usr/bin")
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == 0, result.output
    assert f"!! cc1: {ccs.parent} is not on PATH" in result.output
    shadow = home / "first"
    shadow.mkdir()
    (shadow / "cc2").write_text("", encoding="utf-8")
    (shadow / "cc2").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shadow}:{ccs.parent}")
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert f"!! cc2: PATH finds {shadow / 'cc2'} first" in result.output
    assert "cc1: " not in result.output


def test_account_aliases_with_none_configured(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(
        home, ALIASED.replace('cli_alias = "cc1"\n', "").replace('cli_alias = "cc2"\n', "")
    )
    monkeypatch.setattr(sys, "argv", [str(ccs)])
    result = runner.invoke(cli.app, ["account", "aliases", "--check"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("no cli_alias configured")


def test_account_aliases_needs_the_installed_command(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del home
    monkeypatch.setattr(sys, "argv", ["/x/agent_sessions/__main__.py"])
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == cli.EXIT_ERROR


def test_account_rows_carry_the_alias() -> None:
    row = account_ops.AccountRow(
        name="sub2",
        label="",
        directory="/d",
        home=False,
        login="",
        fingerprint="",
        live=0,
        cli_alias="cc2",
    )
    assert row.as_dict()["cli_alias"] == "cc2"
    assert replace(row, cli_alias="").as_dict()["cli_alias"] is None
