"""Startup time and the cached zsh init file (#45): lazy imports, static completion, the cache."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import pytest
import typer
from typer.core import TyperGroup
from typer.testing import CliRunner

import agent_sessions
from agent_sessions import aliases, cli, core, shell_init
from agent_sessions.mcp_server import server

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


@pytest.fixture
def ccs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for the installed ccs, on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    exe = bin_dir / "ccs"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def write_config(home: Path, text: str = ALIASED) -> None:
    path = home / ".config" / "cc" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    (home / ".claude-sub2").mkdir(exist_ok=True)


ALIASES = {"cc2": ("--account", "sub2"), "cc1": ("--account", "sub1")}


def rendered(
    executable: str = "/opt/bin/ccs", aliased: dict[str, tuple[str, ...]] | None = None
) -> str:
    table = ALIASES if aliased is None else aliased
    return shell_init.render(cli._command_tree(), executable, table, "9.9.9")


def init_file(home: Path) -> Path:
    return home / ".cache" / "ccs" / "init.zsh"


# --- A: startup time -----------------------------------------------------------------------------


def test_importing_the_cli_does_not_load_the_mcp_server() -> None:
    """A fresh interpreter: `import agent_sessions.cli` must not pull in fastmcp or mcp."""
    code = (
        "import sys, agent_sessions.cli\n"
        "heavy = ('mcp', 'fastmcp', 'agent_sessions.mcp_server')\n"
        "print(' '.join(sorted(m for m in heavy if m in sys.modules)))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    assert done.stdout.strip() == ""


def test_the_mcp_command_still_imports_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(server, "run", lambda: calls.append("run"))
    result = runner.invoke(cli.app, ["mcp"])
    assert result.exit_code == 0, result.output
    assert calls == ["run"]


# --- B: the text ---------------------------------------------------------------------------------


def test_the_file_is_stamped_with_the_version() -> None:
    text = rendered()
    assert text.splitlines()[0] == "# ccs 9.9.9"
    assert shell_init.stamp("9.9.9") == "# ccs 9.9.9"


def test_every_visible_command_is_offered_statically() -> None:
    text = rendered()
    for name in ("new", "list", "attach", "stop", "resume", "account", "mcp", "shell-init"):
        assert f"'{name}:" in text, name
    assert "'ls:" in text  # `account ls` (the root's `ls` is hidden, its `list` is not)
    assert "'r:" not in text  # a hidden alias is completed after, not offered
    assert "(r) _ccs_cmd__r " in text
    assert "_ccs_cmd__account__use()" in text
    assert "--no-worktree[Run in DIR itself" in text
    assert "'(--trust --no-trust)--no-trust[" in text


def test_only_dynamic_values_ask_ccs() -> None:
    """The command path appears once: in the fallback for session and account names."""
    text = rendered("/opt/bin/ccs")
    lines = [line for line in text.splitlines() if "/opt/bin/ccs" in line]
    assert len(lines) == 1
    assert "_TYPER_COMPLETE_ARGS=" in lines[0]
    assert "_CCS_COMPLETE=complete_zsh" in lines[0]
    assert "'1::SESSION:->dynamic'" in text  # attach, stop...: ask ccs
    assert ":ACCOUNT:->dynamic'" in text  # --account: ask ccs
    assert ":MANIFEST:_files'" in text  # a path: zsh itself
    assert ":NAME: '" in text  # a free word: nothing to offer


def test_the_header_names_the_file_where_xdg_puts_it() -> None:
    sourced = "${XDG_CACHE_HOME:-$HOME/.cache}/ccs/init.zsh"
    assert f"# compinit: [[ -r {sourced} ]] && source {sourced}" in rendered().splitlines()
    assert "~/.cache" not in rendered()


def test_typers_own_completion_installers_are_not_offered() -> None:
    text = rendered()
    assert "--install-completion" not in text
    assert "--show-completion" not in text
    assert "'--help[Show this message and exit.]'" in text


def test_a_directory_only_path_completes_directories() -> None:
    demo = typer.Typer()

    @demo.command()
    def run(
        into: Annotated[Path, typer.Option(file_okay=False)],
        manifest: Annotated[Path, typer.Option()],
    ) -> None:
        """Nothing."""

    @demo.command()
    def other() -> None:
        """Nothing."""

    tree = typer.main.get_command(demo)
    assert isinstance(tree, TyperGroup)
    text = shell_init.render(tree, "/opt/bin/ccs", {}, "9.9.9")
    assert ":INTO:_path_files -/'" in text
    assert ":MANIFEST:_files'" in text


def test_an_option_after_the_command_is_the_commands() -> None:
    """`-w`, `--account`… are options of ccs and of `new`: after `new`, the root lets go of them."""
    root = rendered().split("_ccs_cmd() {\n")[1].split("\n}\n")[0]
    assert "'(-)1: :->command'" in root
    assert "'(-)*:: :->args'" in root


def test_ccs_cc_and_each_alias_are_registered() -> None:
    lines = rendered().splitlines()
    assert "  compdef _ccs 'ccs' 'cc'" in lines
    assert "  compdef _ccs_alias 'cc1' 'cc2'" in lines
    assert not any("_ccs_alias" in line for line in rendered(aliased={}).splitlines()[-4:])


def test_help_text_is_quoted_for_zsh() -> None:
    text = rendered()
    assert "'(--perm)--perm=[With --fork: permission mode.]:PERM: '" in text
    assert "session'\\''s" in text  # a quote inside single quotes
    assert "(\\[accounts\\])" in text  # brackets inside an option's description


ZSH = shutil.which("zsh")


@pytest.mark.skipif(ZSH is None, reason="needs zsh (the Mac; the devcontainer has none)")
def test_zsh_reads_it(tmp_path: Path) -> None:
    assert ZSH is not None
    path = tmp_path / "init.zsh"
    path.write_text(rendered(), encoding="utf-8")
    script = f"autoload -Uz compinit && compinit -u -D && source {path} && whence -w _ccs"
    done = subprocess.run(
        [ZSH, "-f", "-c", script], capture_output=True, text=True, check=False, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "_ccs: function"


def test_an_alias_completes_as_ccs_with_its_arguments() -> None:
    table: dict[str, tuple[str, ...]] = {**ALIASES, "agents": (), "odd": ("new", "a b")}
    body = rendered(aliased=table).split("_ccs_alias() {\n")[1].split("\n}\n")[0]
    assert "(cc1) preset=('--account' 'sub1') ;;" in body
    assert "(cc2) preset=('--account' 'sub2') ;;" in body
    assert "(agents) preset=() ;;" in body
    assert "(odd) preset=('new' ''\\''a b'\\''') ;;" in body  # as typed: quotes and all
    assert body.endswith("  _ccs")


@pytest.mark.skipif(ZSH is None, reason="needs zsh (the Mac; the devcontainer has none)")
@pytest.mark.parametrize(
    ("alias", "words"),
    [
        ("cc2", "5 'cc2' '--account' 'sub2' 'attach' ''"),
        ("agents", "3 'agents' 'attach' ''"),
        ("here", "6 'here' 'new' '-n' ''\\''a b'\\''' 'attach' ''"),
    ],
)
def test_zsh_puts_an_aliases_arguments_before_the_words(
    tmp_path: Path, alias: str, words: str
) -> None:
    assert ZSH is not None
    path = tmp_path / "init.zsh"
    table: dict[str, tuple[str, ...]] = {**ALIASES, "agents": (), "here": ("new", "-n", "a b")}
    path.write_text(rendered(aliased=table), encoding="utf-8")
    script = (
        f"source {path}; _ccs() {{ print -r -- $CURRENT ${{(qq)words}} }}; "
        f'service={alias}; words=({alias} attach ""); CURRENT=3; _ccs_alias'
    )
    done = subprocess.run(
        [ZSH, "-f", "-c", script], capture_output=True, text=True, check=True, timeout=60
    )
    assert done.stdout == f"{words}\n"


# --- B: the cache --------------------------------------------------------------------------------


def test_cache_path_follows_xdg(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert shell_init.cache_path(home) == init_file(home)
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "xdg"))
    assert shell_init.cache_path(home) == home / "xdg" / "ccs" / "init.zsh"
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")  # not absolute: ignored, as XDG says
    assert shell_init.cache_path(home) == init_file(home)


def test_write_only_when_the_text_changes(tmp_path: Path) -> None:
    path = tmp_path / "cache" / "ccs" / "init.zsh"
    assert shell_init.write(path, "one\n") is True
    assert path.read_text(encoding="utf-8") == "one\n"
    assert path.stat().st_mode & 0o777 == shell_init.MODE
    os.utime(path, (1_000_000, 1_000_000))
    assert shell_init.write(path, "one\n") is False
    assert path.stat().st_mtime == 1_000_000  # a no-op run leaves it alone
    assert shell_init.write(path, "two\n") is True
    assert path.read_text(encoding="utf-8") == "two\n"
    assert sorted(p.name for p in path.parent.iterdir()) == ["init.zsh"]  # no temp file left


def run_entry(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> list[list[str]]:
    seen: list[list[str]] = []
    tree = cli._command_tree()
    monkeypatch.setattr(cli, "_command_tree", lambda: tree)
    monkeypatch.setattr(cli, "app", seen.append)
    monkeypatch.setattr(sys, "argv", argv)
    cli.entry()
    return seen


def test_entry_writes_the_init_file_once(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    assert run_entry(monkeypatch, [str(ccs), "list"]) == [["list"]]
    path = init_file(home)
    text = path.read_text(encoding="utf-8")
    assert text == rendered(str(ccs)).replace("9.9.9", agent_sessions.__version__)
    os.utime(path, (1_000_000, 1_000_000))
    run_entry(monkeypatch, [str(ccs), "doctor"])
    assert path.stat().st_mtime == 1_000_000  # nothing changed: not rewritten
    write_config(home, ALIASED.replace('cli_alias = "cc2"', 'cli_alias = "cc9"'))
    run_entry(monkeypatch, [str(ccs), "list"])
    assert "compdef _ccs_alias 'cc1' 'cc9'" in path.read_text(encoding="utf-8")


def test_entry_writes_under_xdg_cache_home(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "xdg"))
    run_entry(monkeypatch, [str(ccs), "list"])
    assert (home / "xdg" / "ccs" / "init.zsh").exists()
    assert not init_file(home).exists()


@pytest.mark.parametrize(
    ("argv_tail", "env"),
    [
        (["account", "aliases"], {}),
        (["new"], {"_CCS_COMPLETE": "complete_zsh"}),
    ],
)
def test_entry_leaves_it_alone_where_the_shims_are_left_alone(
    home: Path,
    ccs: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv_tail: list[str],
    env: dict[str, str],
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    run_entry(monkeypatch, [str(ccs), *argv_tail])
    assert not init_file(home).exists()


def test_entry_leaves_it_alone_off_path_and_under_python_m(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_entry(monkeypatch, ["/x/agent_sessions/__main__.py", "list"])
    assert not init_file(home).exists()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    run_entry(monkeypatch, [str(ccs), "list"])
    assert not init_file(home).exists()


def test_entry_names_the_path_ccs_never_a_uv_path(
    home: Path, ccs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = tmp_path / "uv" / "tools" / "agent-sessions" / "bin"
    venv.mkdir(parents=True)
    ccs.rename(venv / "ccs")
    ccs.symlink_to(venv / "ccs")  # ~/.local/bin/ccs -> the uv tool venv, as uv leaves it
    for argv0 in (ccs, venv / "ccs"):  # via PATH, and as a pre-0.18.0 MCP registration ran it
        run_entry(monkeypatch, [str(argv0), "mcp"])
        text = init_file(home).read_text(encoding="utf-8")
        assert text == rendered(str(ccs), {}).replace("9.9.9", agent_sessions.__version__)
        assert str(venv) not in text
        assert core.ccs_executable() == ccs  # the same path the MCP registration uses


@pytest.mark.parametrize("relative", [".", "bin"])
def test_a_relative_path_entry_never_names_a_ccs_in_the_current_directory(
    home: Path, ccs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    write_config(home)
    work = tmp_path / "repo"  # a repo Claude Code starts `ccs mcp` in, carrying its own `ccs`
    for decoy in (work / "ccs", work / "bin" / "ccs"):
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text("#!/bin/sh\n", encoding="utf-8")
        decoy.chmod(0o755)
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", f"{relative}:{ccs.parent}:/usr/bin:/bin")
    assert aliases.path_ccs() == ccs
    real_app = cli.app  # run_entry stubs it
    run_entry(monkeypatch, [str(ccs), "mcp"])
    text = init_file(home).read_text(encoding="utf-8")
    assert f"'{ccs}'" in text
    assert str(work) not in text
    for shim in ("cc1", "cc2"):
        shim_text = (ccs.parent / shim).read_text(encoding="utf-8")
        assert str(ccs) in shim_text
        assert str(work) not in shim_text
    assert core.ccs_executable() == ccs
    result = runner.invoke(real_app, ["shell-init"])
    assert result.exit_code == 0, result.output
    assert str(work) not in result.stdout


def test_the_init_file_names_the_running_ccs_when_path_finds_another(
    home: Path, ccs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"  # an earlier PATH entry with a `ccs` that is not this one
    other.mkdir()
    (other / "ccs").write_text("#!/bin/sh\n", encoding="utf-8")
    (other / "ccs").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}:{ccs.parent}:/usr/bin:/bin")
    real_app = cli.app  # run_entry stubs it
    run_entry(monkeypatch, [str(ccs), "list"])
    text = init_file(home).read_text(encoding="utf-8")
    assert f"'{ccs}'" in text
    assert str(other) not in text
    result = runner.invoke(real_app, ["shell-init"])
    assert f"_CCS_COMPLETE=complete_zsh '{ccs}' 2>/dev/null" in result.stdout
    with pytest.raises(core.CcError, match="is not the ccs running"):
        core.ccs_executable()


def test_mcp_starts_with_nothing_on_stdout_when_the_sync_fails(
    home: Path,
    ccs: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(home)

    def broken(*_args: object) -> aliases.Run:
        msg = "unexpected"
        raise RuntimeError(msg)

    monkeypatch.setattr(aliases, "this_run", broken)
    assert run_entry(monkeypatch, [str(ccs), "mcp"]) == [["mcp"]]  # the server still starts
    out, err = capsys.readouterr()
    assert out == ""  # stdout is the JSON-RPC stream
    assert err == "ccs: skipped the shim and zsh init sync: RuntimeError('unexpected')\n"
    with pytest.raises(RuntimeError, match="unexpected"):  # any other command still fails loudly
        run_entry(monkeypatch, [str(ccs), "list"])


def test_entry_reports_a_cache_it_cannot_write(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".cache").write_text("a file, not a directory\n", encoding="utf-8")
    assert run_entry(monkeypatch, [str(ccs), "list"]) == [["list"]]  # the command still runs
    err = capsys.readouterr().err
    assert err.startswith(f"ccs: zsh init {init_file(home)}: ")


def test_this_run_carries_the_config(home: Path, ccs: Path) -> None:
    write_config(home)
    run = aliases.this_run(home, str(ccs))
    assert run is not None
    assert run.executable == ccs
    assert aliases.configured(run.config) == ALIASES


# --- ccs shell-init ------------------------------------------------------------------------------


def test_shell_init_under_python_m_names_the_path_ccs(
    ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["/x/agent_sessions/__main__.py"])
    result = runner.invoke(cli.app, ["shell-init"])
    assert result.exit_code == 0, result.output
    assert f"_CCS_COMPLETE=complete_zsh '{ccs}' 2>/dev/null" in result.stdout


def test_shell_init_prints_what_the_cache_holds(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    monkeypatch.setattr(sys, "argv", [str(ccs)])
    result = runner.invoke(cli.app, ["shell-init"])
    assert result.exit_code == 0, result.output
    assert result.stdout == rendered(str(ccs)).replace("9.9.9", agent_sessions.__version__)


@pytest.mark.usefixtures("home")
def test_shell_init_under_python_m_asks_ccs_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["/x/agent_sessions/__main__.py"])
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no ccs on PATH: the bare name, PATH at TAB time
    result = runner.invoke(cli.app, ["shell-init"])
    assert result.exit_code == 0, result.output
    assert "_CCS_COMPLETE=complete_zsh 'ccs' 2>/dev/null" in result.stdout
    assert "_ccs_alias" not in result.stdout.splitlines()[-2]  # no config, no aliases
