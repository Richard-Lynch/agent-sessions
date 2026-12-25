"""`[aliases]` and `cli_alias`: the config, the shims and their sync, and `ccs account aliases`."""

import errno
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

import pytest
from typer.testing import CliRunner

from agent_sessions import account_ops, aliases, cli
from agent_sessions.config import ALIAS_MAX, Config, parse_config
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
ON = {"sub1": ("--account", "sub1"), "sub2": ("--account", "sub2")}
# Words a shell would change if they were not quoted, and an empty one.
ODD = (
    "two words",
    "it's",
    'say "hi"',
    "$HOME `id` \\",
    "*.py ?[a]",
    "",
    "~",
    "#x",
    "a;b|c&",
    "\té\u2028!",
)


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
        ("[aliases]\n'c c' = []\n", "'c c' is not a usable command name"),
        ("[aliases]\nccs = []\n", "not ccs"),
        ("[aliases]\n'' = []\n", "not a usable command name"),
        ("[aliases]\na = '--account sub1'\n", "aliases.a must be a list of arguments"),
        ("[aliases]\na = ['new', 2]\n", r"aliases.a\[1\] must be str"),
        ('[aliases]\na = ["two\\nlines"]\n', "does not fit on one line"),
        ('[aliases]\na = ["\\r"]\n', "does not fit on one line"),
        ('[aliases]\na = ["\\u0000"]\n', "does not fit on one line"),
        (f"[aliases]\na = ['{'x' * 20_000}']\n", "too long"),
        ("aliases = 'a'\n", "aliases must be a table"),
        (ALIASED + "[aliases]\ncc2 = []\n", "both \\[aliases\\] and accounts.sub2.cli_alias"),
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


def test_aliases_are_names_and_arguments() -> None:
    both = config(ALIASED + '[aliases]\nagents = []\nraw1 = ["claude", "--account", "sub1"]\n')
    assert aliases.configured(both) == {
        "cc1": ("--account", "sub1"),
        "cc2": ("--account", "sub2"),
        "agents": (),
        "raw1": ("claude", "--account", "sub1"),
    }
    alone = config("[aliases]\nagents = []\n")  # needs no [accounts]
    assert alone.accounts is None
    assert aliases.configured(alone) == {"agents": ()}
    assert aliases.configured(config("")) == {}


# --- the shim -------------------------------------------------------------------------------------


def test_shim_text_execs_ccs_with_the_arguments_first(home: Path) -> None:
    text = aliases.shim_text(ON["sub2"], Path("/opt/my bin/ccs"), home)
    shebang, comment, run = text.splitlines()
    assert shebang == "#!/bin/sh"
    source = f"{aliases.MARKER} (from {home}/.config/cc/config.toml); {EDIT_NOTE} ["
    assert comment.startswith(source)
    assert run == """exec '/opt/my bin/ccs' --account sub2 "$@\""""
    plain = aliases.shim_text((), Path("/opt/ccs"), home)
    assert plain.splitlines()[2] == 'exec /opt/ccs "$@"'


def test_a_shim_is_read_back_and_only_a_shim(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    shim = ccs.parent / "cc2"
    written = aliases.read_shim(shim)
    assert written == aliases.Written(ON["sub2"], ccs, str(home / ".config/cc/config.toml"))
    spaced = home / "my bin" / "ccs"
    other = home / "other"
    other.write_text(aliases.shim_text(ON["sub1"], spaced, home), encoding="utf-8")
    assert aliases.read_shim(other) == aliases.Written(
        ON["sub1"], spaced, str(home / ".config/cc/config.toml")
    )
    text = shim.read_text(encoding="utf-8")
    lines = text.splitlines()
    not_shims = {
        "marker on another line": "#!/bin/sh\necho hi\n" + "\n".join(lines[1:]) + "\n",
        "edited copy": text + "echo debug\n",
        "edited exec": text.replace('"$@"', '--debug "$@"'),
        "an option added": text.replace(' "$@"', ' --no-worktree "$@"'),
        "the options dropped": text.replace(" --account sub2", ""),
        "another account": text.replace("sub2", "sub1"),
        "a command added": text.replace(" --account", " list --account"),
        "half old, half new": text.replace(" --account", " claude --account"),
        "another ccs": text.replace(str(ccs), "/opt/ccs"),
        "another config": text.replace("config.toml", "config2.toml"),
        "no digest": re.sub(r" \[[0-9a-f]+\]", "", text),
        "quoted another way": text.replace("--account", "'--account'"),
        "a comment after it": text.replace('"$@"', '"$@" # mine'),
        "greps for it": f"#!/bin/sh\ngrep -l '{aliases.MARKER}' ~/.local/bin/*\n",
        "no last newline": text.rstrip("\n"),
        "too big": text + "#" * 70_000 + "\n",
        "badly quoted": text.replace(str(ccs), "'/a b"),
    }
    for name, body in not_shims.items():
        assert body != text, name
        other.write_text(body, encoding="utf-8")
        assert aliases.read_shim(other) is None, name
    link = home / "link"
    link.symlink_to(shim)
    assert aliases.read_shim(link) is None
    assert aliases.read_shim(home / "missing") is None


def test_the_config_path_in_a_shim_is_one_line(tmp_path: Path, ccs: Path) -> None:
    odd = tmp_path / "a\nb"
    odd.mkdir()
    text = aliases.shim_text(ON["sub2"], ccs, odd)
    assert len(text.splitlines()) == 3
    assert "a?b" in text.splitlines()[1]
    (ccs.parent / "cc2").write_text(text, encoding="utf-8")
    assert aliases.read_shim(ccs.parent / "cc2") is not None


def test_the_shim_passes_its_arguments_through(home: Path, ccs: Path, tmp_path: Path) -> None:
    [shim] = [s for s in aliases.sync(config(), home, ccs) if s.alias == "cc2"]
    subprocess.run([shim.path, "-p", "two words", ""], check=True)
    argv = (tmp_path / "argv").read_text(encoding="utf-8").split("\n")[:-1]
    assert argv == ["--account", "sub2", "-p", "two words", ""]


def test_odd_arguments_reach_ccs_unchanged(home: Path, ccs: Path, tmp_path: Path) -> None:
    table = ", ".join(json.dumps(word) for word in ODD)
    odd = config(f"[aliases]\nodd = [{table}]\nagents = []\n")
    assert [s.status for s in aliases.sync(odd, home, ccs)] == ["written"] * 2
    for alias, presets in (("odd", list(ODD)), ("agents", [])):
        subprocess.run([ccs.parent / alias, "a b", "$HOME"], check=True, cwd=tmp_path)
        argv = (tmp_path / "argv").read_text(encoding="utf-8").split("\n")[:-1]
        assert argv == [*presets, "a b", "$HOME"]
    written = aliases.read_shim(ccs.parent / "odd")
    assert written is not None
    assert written.arguments == ODD
    assert {s.status for s in aliases.sync(odd, home, ccs)} == {"ok"}
    assert [s.status for s in aliases.sync(config(""), home, ccs)] == ["removed"] * 2


def test_the_longest_arguments_the_config_takes_are_still_a_shim(home: Path, ccs: Path) -> None:
    word = "'" * ((ALIAS_MAX - 2) // 5)  # a quote is the character that grows most when quoted
    assert ALIAS_MAX - 5 <= len(shlex.quote(word)) <= ALIAS_MAX
    long = config(f'[aliases]\nlong = ["{word}"]\n')
    assert [s.status for s in aliases.sync(long, home, ccs)] == ["written"]
    assert [s.status for s in aliases.sync(long, home, ccs)] == ["ok"]
    assert [s.status for s in aliases.sync(config(""), home, ccs)] == ["removed"]


def test_an_edited_shim_is_never_rewritten_or_removed(home: Path, ccs: Path) -> None:
    """Any arguments may be configured, so an edited line looks like one: the digest tells."""
    aliases.sync(config(), home, ccs)
    shim = ccs.parent / "cc2"
    edited = shim.read_text(encoding="utf-8").replace("--account sub2", "--account sub2 new --bg")
    shim.write_text(edited, encoding="utf-8")
    assert aliases.sync(config(), home, ccs)[1].status == "collision"
    assert [s.alias for s in aliases.sync(config(""), home, ccs)] == ["cc1"]
    assert shim.read_text(encoding="utf-8") == edited


def test_replacing_cli_alias_by_aliases_renames_the_command(home: Path, ccs: Path) -> None:
    old = ccs.parent / "cc1"
    old.write_text(old_shim("sub1", ccs, home), encoding="utf-8")
    accounts = ALIASED.replace('cli_alias = "cc1"\n', "").replace('cli_alias = "cc2"\n', "")
    renamed = config(accounts + '[aliases]\nagents1 = ["--account", "sub1"]\n')
    assert [(s.alias, s.status) for s in aliases.sync(renamed, home, ccs)] == [
        ("agents1", "written"),
        ("cc1", "removed"),
    ]
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["agents1", "ccs"]


# --- the shape before an alias meant ccs ---------------------------------------------------------


def test_an_old_shim_is_ours_and_is_rewritten(home: Path, ccs: Path) -> None:
    for alias, account in (("cc1", "sub1"), ("cc2", "sub2")):
        shim = ccs.parent / alias
        shim.write_text(old_shim(account, ccs, home), encoding="utf-8")
        shim.chmod(0o755)
        assert aliases.read_shim(shim) == aliases.Written(
            ("claude", "--account", account), ccs, str(home / ".config/cc/config.toml")
        )
    assert [s.status for s in aliases.sync(config(), home, ccs, write=False)] == ["outdated"] * 2
    assert [s.status for s in aliases.sync(config(), home, ccs)] == ["written"] * 2
    for alias, account in (("cc1", "sub1"), ("cc2", "sub2")):
        text = (ccs.parent / alias).read_text(encoding="utf-8")
        assert text == aliases.shim_text(ON[account], ccs, home)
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
        # A shape no released ccs wrote.
        "root options": text.replace(" claude --account sub2", " --account sub2 --no-worktree"),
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
    assert [(s.alias, s.arguments, s.status) for s in shims] == [
        ("cc1", ON["sub1"], "written"),
        ("cc2", ON["sub2"], "written"),
    ]
    path = ccs.parent / "cc2"
    assert path.stat().st_mode & 0o777 == 0o755
    assert path.read_text(encoding="utf-8") == aliases.shim_text(ON["sub2"], ccs, home)
    before = path.stat().st_mtime_ns
    assert {s.status for s in aliases.sync(config(), home, ccs)} == {"ok"}
    assert path.stat().st_mtime_ns == before
    assert not [p for p in ccs.parent.iterdir() if p.name.startswith(".")]  # no temp files left


def test_sync_rewrites_a_changed_shim(home: Path, ccs: Path) -> None:
    aliases.sync(config(), home, ccs)
    moved = config(ALIASED.replace('cli_alias = "cc2"', 'cli_alias = "cc3"').replace("cc1", "cc2"))
    shims = aliases.sync(moved, home, ccs)
    assert [(s.alias, s.arguments, s.status) for s in shims] == [
        ("cc2", ON["sub1"], "written"),
        ("cc3", ON["sub2"], "written"),
        ("cc1", (), "removed"),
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
        f"alias cc2: {mine} exists and is not a ccs shim; left alone"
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
    (ccs.parent / "theirs").write_text(aliases.shim_text(ON["sub2"], other_ccs, home), "utf-8")
    elsewhere = tmp_path / "elsewhere"
    (ccs.parent / "other-home").write_text(aliases.shim_text(ON["sub2"], ccs, elsewhere), "utf-8")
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


SEEN = aliases.Written(("x",), Path("/x/ccs"), "/x/config.toml")


def put_text(path: Path) -> None:
    path.write_text("mine\n", encoding="utf-8")


def put_link(path: Path) -> None:
    path.symlink_to("/somewhere/else")


def put_folder(path: Path) -> None:
    path.mkdir()


def put_edited_shim(path: Path) -> None:
    path.write_text(f"#!/bin/sh\n{aliases.MARKER} (mine now)\nexec something\n", encoding="utf-8")


Put = Callable[[Path], None]
by_kind = pytest.mark.parametrize(
    "put", [put_text, put_link, put_folder, put_edited_shim], ids=lambda put: put.__name__
)


class Swap:
    """Puts another program's file at `path`, once: between ccs's check and its change."""

    def __init__(self, path: Path, put: Put) -> None:
        self.path, self.put = path, put
        self.inode = 0

    def __call__(self) -> None:
        if self.inode:
            return
        self.path.unlink(missing_ok=True)
        self.put(self.path)
        self.inode = self.path.lstat().st_ino

    def assert_untouched(self) -> None:
        assert self.path.lstat().st_ino == self.inode  # the very file, not a copy
        assert not [p.name for p in self.path.parent.iterdir() if p.name.startswith(".")]


def swap_before_the_write(monkeypatch: pytest.MonkeyPatch, swap: Swap) -> None:
    """The temp file is made after the check and before the change."""
    original = tempfile.mkstemp

    def mkstemp(**kwargs: object) -> tuple[int, str]:
        swap()
        return original(**kwargs)  # pyrefly: ignore[no-matching-overload] passed through

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)


@by_kind
@pytest.mark.parametrize("there", [True, False], ids=["outdated", "missing"])
def test_a_file_swapped_in_before_the_write_is_left_alone(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, put: Put, there: bool
) -> None:
    """https://github.com/code-is-magic/agent-sessions/issues/175"""
    path = ccs.parent / "cc1"
    if there:
        path.write_text(old_shim("sub1", ccs, home), encoding="utf-8")
    swap = Swap(path, put)
    swap_before_the_write(monkeypatch, swap)
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision"), ("cc2", "written")]
    swap.assert_untouched()


@by_kind
def test_a_file_swapped_in_before_the_removal_is_left_alone(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, put: Put
) -> None:
    aliases.sync(config(), home, ccs)
    swap = Swap(ccs.parent / "cc1", put)
    read = aliases.read_shim

    def read_then_swap(path: Path) -> aliases.Written | None:
        found = read(path)
        if path == swap.path:
            swap()
        return found

    monkeypatch.setattr(aliases, "read_shim", read_then_swap)
    shims = aliases.sync(parse_config(""), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision"), ("cc2", "removed")]
    swap.assert_untouched()


def test_a_file_that_cannot_be_hard_linked_goes_back_too(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ccs.parent / "cc1"
    put_text(path)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", refuse)
    assert not aliases._remove(path, SEEN)
    assert path.read_text(encoding="utf-8") == "mine\n"
    assert sorted(p.name for p in path.parent.iterdir()) == ["cc1", "ccs"]


def test_two_files_for_one_name_are_both_kept(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Yet another file takes the name before the first is back: ccs says where that one is."""
    path = ccs.parent / "cc1"
    put_text(path)
    read = aliases.read_shim

    def read_then_put(asked: Path) -> aliases.Written | None:
        path.write_text("theirs\n", encoding="utf-8")
        return read(asked)

    monkeypatch.setattr(aliases, "read_shim", read_then_put)
    with pytest.raises(OSError, match="another file took its place") as caught:
        aliases._remove(path, SEEN)
    assert path.read_text(encoding="utf-8") == "theirs\n"
    assert Path(str(caught.value.strerror).rsplit(" ", 1)[1]).read_text() == "mine\n"


def test_of_two_shims_for_one_name_the_later_stands(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two other ccs runs wrote one each meanwhile: nothing to keep or to report."""
    path = ccs.parent / "cc1"
    earlier, later = (aliases.shim_text([word], ccs, home) for word in ("earlier", "later"))
    path.write_text(earlier, encoding="utf-8")
    read = aliases.read_shim

    def read_then_put(asked: Path) -> aliases.Written | None:
        path.write_text(later, encoding="utf-8")
        return read(asked)

    monkeypatch.setattr(aliases, "read_shim", read_then_put)
    assert not aliases._remove(path, SEEN)
    assert path.read_text(encoding="utf-8") == later
    assert sorted(p.name for p in path.parent.iterdir()) == ["cc1", "ccs"]


class Beside:
    """A second ccs run that is halfway through `_remove` just as the first run reads the shim.

    The first run's read of `path` starts it, and it is held between setting the file aside and
    putting it back (the real `_remove` and `_put_back`; the shim it was after is an older one, so
    the file goes back). The first run reads while nothing is at `path`, then the other puts the
    same file back. That order made `test_concurrent_syncs_leave_every_shim_right` fail now and
    then, with a collision.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        self.path = path
        self.looks = 0
        self.aside = threading.Event()
        self.go = threading.Event()
        self.thread = threading.Thread(target=self._remove_it)
        put_back, look = aliases._put_back, aliases._look

        def parked(aside: Path, to: Path) -> None:
            if threading.current_thread() is self.thread:
                self.aside.set()
                assert self.go.wait(10)
            put_back(aside, to)

        def read_in_the_gap(asked: Path) -> tuple[aliases.Written | None, bool]:
            if asked != self.path:
                return look(asked)
            self.looks += 1
            if self.looks > 1:
                return look(asked)
            self.thread.start()
            assert self.aside.wait(10)
            found = look(asked)  # the file is at the other run's side, not at its name
            self.go.set()
            self.thread.join(10)
            return found

        monkeypatch.setattr(aliases, "_put_back", parked)
        monkeypatch.setattr(aliases, "_look", read_in_the_gap)

    def _remove_it(self) -> None:
        elsewhere = aliases.Written(("older",), Path("/x/ccs"), "/x/config.toml")
        assert not aliases._remove(self.path, elsewhere)


def test_a_shim_another_run_has_set_aside_for_a_moment_is_not_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """https://github.com/code-is-magic/agent-sessions/issues/249"""
    aliases.sync(config(), home, ccs)
    path = ccs.parent / "cc1"
    before = path.stat().st_ino
    Beside(monkeypatch, path)
    shims = aliases.sync(config(), home, ccs, write=False)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "ok"), ("cc2", "ok")]
    assert path.stat().st_ino == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["cc1", "cc2", "ccs"]


def test_a_stale_shim_another_run_has_set_aside_is_not_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aliases.sync(config(), home, ccs)
    path = ccs.parent / "cc1"
    # This run saw an older shim there, so its removal puts the newer one back: and by then the
    # other run has it set aside again.
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [(path, SEEN)])
    Beside(monkeypatch, path)
    shims = aliases.sync(parse_config(""), home, ccs)
    assert [s.status for s in shims] == []
    assert aliases.read_shim(path) is not None


def stale_foreign(
    home: Path,
    ccs: Path,
    monkeypatch: pytest.MonkeyPatch,
    before_read: Callable[[int, Path], None],
    *,
    put: bool = True,
) -> tuple[Path, list[aliases.Shim], list[Path]]:
    """Stale clean-up of `cc1`, where a file that is not a shim is (unless `put` is false).

    `before_read(n, path)` runs before the n-th read of that file (from 1), after the look took
    its file id, so what happens inside one look is forced. The reads are returned.
    """
    path = ccs.parent / "cc1"
    if put:
        put_text(path)
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [(path, SEEN)])
    if not put:  # a removal that finds nothing to take, as when another run has it set aside
        monkeypatch.setattr(aliases, "_remove", lambda *_args: False)
    read = aliases._small_text
    reads: list[Path] = []

    def change_then_read(asked: Path) -> str | None:
        if asked == path:
            reads.append(asked)
            before_read(len(reads), asked)
        return read(asked)

    monkeypatch.setattr(aliases, "_small_text", change_then_read)
    return path, aliases.sync(parse_config(""), home, ccs), reads


def swap_for_another_foreign_file(home: Path, path: Path) -> None:
    """Another file that is not a shim takes the name. The old one is kept (linked) so that the
    new one cannot be given its file id again, as a file system does with a freed one."""
    kept = len(list(home.glob("kept*")))
    os.link(path, home / f"kept{kept}")
    (home / "other").write_text("theirs\n", encoding="utf-8")
    (home / "other").replace(path)


def test_a_foreign_file_replaced_by_another_foreign_file_is_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace_during_the_first_look(n: int, path: Path) -> None:
        if n == 1:
            swap_for_another_foreign_file(home, path)

    path, shims, _ = stale_foreign(home, ccs, monkeypatch, replace_during_the_first_look)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision")]
    assert path.read_text(encoding="utf-8") in {"mine\n", "theirs\n"}  # left as it was found


def test_a_foreign_file_put_back_between_the_id_and_the_read_is_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first look takes the id while another run has the file set aside, then reads it back."""
    path = ccs.parent / "cc1"
    held = home / "held"
    put_text(path)
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [(path, SEEN)])
    file_id, small_text = aliases._file_id, aliases._small_text
    asides: list[Path] = []

    def id_while_set_aside(asked: Path) -> tuple[int, int] | None:
        if asked == path and not asides:
            asides.append(held)
            path.rename(held)
        return file_id(asked)

    def read_after_put_back(asked: Path) -> str | None:
        if asked == path and held.exists():
            held.rename(path)
        return small_text(asked)

    monkeypatch.setattr(aliases, "_file_id", id_while_set_aside)
    monkeypatch.setattr(aliases, "_small_text", read_after_put_back)
    shims = aliases.sync(parse_config(""), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision")]
    assert path.read_text(encoding="utf-8") == "mine\n"


def swap_after_the_first_read(monkeypatch: pytest.MonkeyPatch, home: Path, path: Path) -> None:
    """A file that is not a shim takes the name once `path` has first been read, before the look
    takes the file id again."""
    read = aliases._small_text
    reads: list[Path] = []

    def read_then_swap(asked: Path) -> str | None:
        text = read(asked)
        if asked == path:
            reads.append(asked)
            if len(reads) == 1:
                swap_for_another_foreign_file(home, path)
        return text

    monkeypatch.setattr(aliases, "_small_text", read_then_swap)


def test_a_stale_shim_replaced_by_a_foreign_file_after_the_read_is_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ccs.parent / "cc1"
    path.write_text(aliases.shim_text(["newer"], ccs, home), encoding="utf-8")
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [(path, SEEN)])  # an older one was seen
    swap_after_the_first_read(monkeypatch, home, path)
    shims = aliases.sync(parse_config(""), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision")]
    assert path.read_text(encoding="utf-8") == "theirs\n"


def test_a_wanted_shim_replaced_by_a_foreign_file_after_the_read_is_a_collision(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ccs.parent / "cc1"
    path.write_text(aliases.shim_text(["older"], ccs, home), encoding="utf-8")
    path.chmod(aliases.SHIM_MODE)
    swap_after_the_first_read(monkeypatch, home, path)
    shims = aliases.sync(config(), home, ccs, write=False)
    assert next((s.alias, s.status) for s in shims) == ("cc1", "collision")
    assert path.read_text(encoding="utf-8") == "theirs\n"


def test_a_file_that_keeps_changing_is_reported_after_the_same_number_of_looks(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace_every_time(_n: int, path: Path) -> None:
        swap_for_another_foreign_file(home, path)

    _, shims, reads = stale_foreign(home, ccs, monkeypatch, replace_every_time)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "error: it keeps changing")]
    assert len(reads) == aliases._TRIES


def test_a_stale_file_that_is_gone_for_good_ends_the_clean_up_quietly(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, shims, reads = stale_foreign(home, ccs, monkeypatch, lambda _n, _path: None, put=False)
    assert shims == []
    assert not path.exists()
    assert len(reads) == aliases._TRIES  # ten looks at nothing, no waiting between them


# What one look can see: the file id before, the read, the file id after. Each has one meaning.
A, B = (1, 10), (1, 11)
LOOKS = [
    # each row: the id before, the read, the id after, the answer, whether it found nothing
    (None, "gone", None, "unknown", True),
    (None, "gone", A, "unknown", False),
    (None, "shim", None, "unknown", False),
    (None, "shim", A, "unknown", False),
    (None, "other", None, "unknown", False),
    (None, "other", A, "unknown", False),
    (A, "gone", None, "unknown", False),
    (A, "gone", A, "unknown", False),  # set aside by another run, put back as the same file
    (A, "gone", B, "unknown", False),
    (A, "shim", None, "unknown", False),
    (A, "shim", A, "shim", False),
    (A, "shim", B, "unknown", False),
    (A, "other", None, "unknown", False),
    (A, "other", A, "foreign", False),
    (A, "other", B, "unknown", False),
]


@pytest.mark.parametrize(("before", "read", "after", "answer", "empty"), LOOKS)
def test_one_look_gives_one_answer_for_what_it_saw(
    monkeypatch: pytest.MonkeyPatch,
    before: tuple[int, int] | None,
    read: str,
    after: tuple[int, int] | None,
    answer: str,
    empty: bool,
) -> None:
    ids = iter([before, after])
    written = aliases.Written(("x",), Path("/x/ccs"), "/x/config.toml")
    result = {"gone": (None, True), "shim": (written, False), "other": (None, False)}[read]
    monkeypatch.setattr(aliases, "_file_id", lambda _path: next(ids))
    monkeypatch.setattr(aliases, "_look", lambda _path: result)
    shim = result[0] if answer == "shim" else None
    assert aliases._judge(Path("/x/cc1")) == aliases.Look(answer, shim, empty)


def test_a_file_that_is_not_a_shim_is_still_a_collision_when_read_twice(
    home: Path, ccs: Path
) -> None:
    path = ccs.parent / "cc1"
    put_text(path)
    shims = aliases.sync(config(), home, ccs)
    assert [(s.alias, s.status) for s in shims] == [("cc1", "collision"), ("cc2", "written")]
    assert path.read_text(encoding="utf-8") == "mine\n"


def test_a_temp_file_is_left_to_its_run_and_an_old_one_is_removed(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = ccs.parent / ".cc1.abcd"
    temp.write_text(aliases.shim_text(ON["sub1"], ccs, home), encoding="utf-8")
    aliases.sync(config(), home, ccs)
    assert temp.exists()
    monkeypatch.setattr(aliases, "_TEMP_AGE", 0.0)
    aliases.sync(config(), home, ccs)
    assert not temp.exists()


SYNCING = """
import sys
from pathlib import Path
from agent_sessions import aliases
from agent_sessions.config import load_config

home, ccs = Path(sys.argv[1]), Path(sys.argv[2])
config = load_config(home)
bad = set()
sys.stdin.readline()  # both start together
for n in range(300):
    if n % 3 == 0:  # something to do: one shim goes, one is outdated, one is stale
        (ccs.parent / "cc1").unlink(missing_ok=True)
        for name in ("cc2", "cc9"):
            new = home / f"{name}.{sys.argv[3]}"
            new.write_text(aliases.shim_text([name], ccs, home), encoding="utf-8")
            new.replace(ccs.parent / name)
    shims = aliases.sync(config, home, ccs)
    bad |= {s.status for s in shims if not s.in_sync}
print(sorted(bad))
"""


def test_concurrent_syncs_leave_every_shim_right(home: Path, ccs: Path) -> None:
    write_config(home)
    argv = [sys.executable, "-c", SYNCING, str(home), str(ccs)]
    runs = [
        subprocess.Popen(
            [*argv, str(n)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        for n in range(2)
    ]
    try:
        for run in runs:
            assert run.stdin is not None
            run.stdin.write("go\n")
            run.stdin.flush()
        said = [run.communicate(timeout=60)[0].strip() for run in runs]
    finally:
        for run in runs:
            if run.poll() is None:
                os.killpg(run.pid, signal.SIGKILL)
            run.wait(10)
    assert said == ["[]", "[]"]
    assert sorted(p.name for p in ccs.parent.iterdir()) == ["cc1", "cc2", "ccs"]
    assert [s.status for s in aliases.sync(config(), home, ccs, write=False)] == ["ok", "ok"]


def test_sync_survives_a_shim_removed_under_it(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = ccs.parent / "cc9"
    monkeypatch.setattr(aliases, "_stale", lambda *_args: [(gone, SEEN)])  # another run was first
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
        f"ccs: alias cc2: {ccs.parent / 'cc2'} exists and is not a ccs shim; left alone "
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
    assert [re.split("  +", line)[:3] for line in result.output.splitlines()] == [
        ["ALIAS", "ARGUMENTS", "STATUS"],
        ["cc1", "--account sub1", "missing"],
        ["cc2", "--account sub2", "missing"],
    ]
    assert not (ccs.parent / "cc1").exists()
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == 0, result.output
    assert "written" in result.output
    assert "!!" not in result.output
    result = runner.invoke(cli.app, ["account", "aliases", "--check"])
    assert result.exit_code == 0, result.output
    assert [re.split("  +", line)[2] for line in result.output.splitlines()[1:]] == ["ok", "ok"]


def test_account_aliases_lists_every_alias_without_accounts(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home, "[aliases]\nagents = []\nhere = ['new', '-n', 'a b']\n")
    monkeypatch.setattr(sys, "argv", [str(ccs)])
    result = runner.invoke(cli.app, ["account", "aliases"])
    assert result.exit_code == 0, result.output
    assert [re.split("  +", line) for line in result.output.splitlines()[1:]] == [
        ["agents", "-", "written", str(ccs.parent / "agents")],
        ["here", "new -n 'a b'", "written", str(ccs.parent / "here")],
    ]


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
    assert result.output.startswith("no aliases configured")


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


# --- no hard links, and what a killed run leaves (https://github.com/code-is-magic/agent-sessions/issues/204)
#
# Each row is a step of a write, a rewrite or a removal where ccs is killed (a process of its own,
# ended with `os._exit`, so no clean-up runs) or another program acts; what is on disk then and what
# the next run does. The pull request has the same table.

ONE = '[aliases]\ncc1 = ["--account", "sub1"]\n'
KILLED = 77
NO_LINK_ERRNOS = sorted({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})

DIES = """
import os, sys
from pathlib import Path
from agent_sessions import aliases
from agent_sessions.config import load_config

home, ccs = Path(sys.argv[1]), Path(sys.argv[2])
owner = {"os": os, "aliases": aliases}[sys.argv[3]]
name, when, only, nth, nolinks, dirswap = sys.argv[4:10]


def refuse(*args, **kwargs):
    raise PermissionError(1, "Operation not permitted")


if nolinks == "1":
    os.link = refuse
real, calls = getattr(owner, name), 0


def wrapper(*args, **kwargs):
    global calls
    if only and Path(str(args[0])).name != only:
        return real(*args, **kwargs)
    calls += 1
    if calls < int(nth):
        return real(*args, **kwargs)
    if when == "after":
        try:
            real(*args, **kwargs)
        except OSError:
            pass  # a step that fails is still a step ccs was killed straight after
    os._exit(77)


if dirswap == "1":  # a folder takes the name after ccs read the shim, before it moves it aside
    take = aliases._take

    def swapped(path, seen):
        path.unlink()
        path.mkdir()
        (path / "x").write_text("x")
        return take(path, seen)

    aliases._take = swapped
setattr(owner, name, wrapper)
aliases.sync(load_config(home), home, ccs)
os._exit(5)  # the step was never reached
"""


def die_at(
    home: Path, ccs: Path, where: str, *, nolinks: bool = False, dirswap: bool = False
) -> None:
    """Sync in a process killed at `where`: `owner.name[:only[:nth]] before|after`."""
    call, when = where.split(" ")
    owner, rest = call.split(".", 1)
    name, _, tail = rest.partition(":")
    only, _, nth = tail.partition(":")
    args = [owner, name, when, only, nth or "1", "1" if nolinks else "0", "1" if dirswap else "0"]
    done = subprocess.run(
        [sys.executable, "-c", DIES, str(home), str(ccs), *args], check=False, timeout=60
    )
    assert done.returncode == KILLED, where


def no_links(monkeypatch: pytest.MonkeyPatch, code: int = errno.EPERM) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", refuse)


def listing(path: Path) -> list[str]:
    """The names beside ccs (not ccs itself), a dotted temp or set-aside name as `.cc1.*`."""
    return sorted(
        re.sub(r"^(\.cc1)\.[0-9a-z_]+$", r"\1.*", p.name) for p in path.iterdir() if p.name != "ccs"
    )


def prepare(home: Path, ccs: Path, text: str, *, old: bool) -> None:
    write_config(home, text)
    if old:  # a shim for other arguments
        shim = ccs.parent / "cc1"
        shim.write_text(aliases.shim_text(["--account", "old"], ccs, home), encoding="utf-8")
        shim.chmod(aliases.SHIM_MODE)


@pytest.mark.parametrize("code", NO_LINK_ERRNOS, ids=errno.errorcode.get)
def test_without_hard_links_shims_are_created_updated_and_removed(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    no_links(monkeypatch, code)
    path = ccs.parent / "cc1"
    assert [s.status for s in aliases.sync(config(ONE), home, ccs)] == ["written"]
    assert path.read_text(encoding="utf-8") == aliases.shim_text(ON["sub1"], ccs, home)
    assert path.stat().st_mode & 0o777 == 0o755
    changed = parse_config('[aliases]\ncc1 = ["--account", "sub2"]\n')
    assert [s.status for s in aliases.sync(changed, home, ccs)] == ["written"]
    assert path.read_text(encoding="utf-8") == aliases.shim_text(ON["sub2"], ccs, home)
    assert [s.status for s in aliases.sync(changed, home, ccs)] == ["ok"]
    assert [s.status for s in aliases.sync(parse_config(""), home, ccs)] == ["removed"]
    assert listing(ccs.parent) == []


@pytest.mark.parametrize(
    "code", [errno.EIO, errno.ENOSPC, errno.EACCES, errno.EMLINK], ids=errno.errorcode.get
)
@pytest.mark.parametrize("old", [False, True], ids=["new", "rewrite"])
def test_an_error_that_is_not_about_links_touches_nothing(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, code: int, old: bool
) -> None:
    prepare(home, ccs, ONE, old=old)
    path = ccs.parent / "cc1"
    before = path.read_text() if old else None
    inode = path.stat().st_ino if old else None
    no_links(monkeypatch, code)
    [shim] = aliases.sync(config(ONE), home, ccs)
    assert shim.status.startswith("error:")
    assert (path.read_text() if old else None) == before
    assert (path.stat().st_ino if old else None) == inode  # the very file, never moved
    assert listing(ccs.parent) == (["cc1"] if old else [])


@pytest.mark.parametrize("old", [False, True], ids=["new", "rewrite"])
@by_kind
def test_without_hard_links_a_file_that_appears_at_the_worst_moment_is_left_alone(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, put: Put, old: bool
) -> None:
    prepare(home, ccs, ONE, old=old)
    swap = Swap(ccs.parent / "cc1", put)
    real = os.link

    def probe_then_swap(src: object, dst: object, **kwargs: object) -> None:
        if swap.inode == 0 and Path(str(dst)).name == "cc1":
            return
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", probe_then_swap)
    original = aliases._create

    def create_after_swap(path: Path, text: str) -> bool:
        swap()  # between the old shim moving aside and the exclusive create
        return original(path, text)

    monkeypatch.setattr(aliases, "_create", create_after_swap)
    del real
    assert [s.status for s in aliases.sync(config(ONE), home, ccs)] == ["collision"]
    assert swap.path.lstat().st_ino == swap.inode  # theirs, untouched


def full_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writing the text of the shim being created fails, as on a full disk (the write itself)."""
    real = os.fdopen

    class Failing:
        def __init__(self, fd: int) -> None:
            self.fd = fd

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            os.close(self.fd)

        def write(self, _text: str) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

    def fdopen(fd: int, *args: object, **kwargs: object) -> object:
        if os.fstat(fd).st_mode & 0o777 == aliases.SHIM_MODE:  # only the shim at its name
            return Failing(fd)
        return real(fd, *args, **kwargs)  # pyrefly: ignore[no-matching-overload] passed through

    monkeypatch.setattr(os, "fdopen", fdopen)


@pytest.mark.parametrize("old", [False, True], ids=["new", "rewrite"])
def test_without_hard_links_a_failed_write_leaves_the_file_and_says_so(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, old: bool
) -> None:
    """Nothing is removed or restored: another program may have the name by then."""
    prepare(home, ccs, ONE, old=old)
    path = ccs.parent / "cc1"
    before = path.read_text() if old else ""
    no_links(monkeypatch)
    full_disk(monkeypatch)
    [shim] = aliases.sync(config(ONE), home, ccs)
    assert shim.status.startswith("error:")
    assert f"could not finish writing {path}" in shim.status
    assert "look at that file, and if it is an unfinished ccs alias, delete it" in shim.status
    assert path.exists()  # left, for the owner to look at
    if old:  # the old shim is beside, whole, for `_stale`
        [aside] = [p for p in ccs.parent.iterdir() if p.name.startswith(".cc1.")]
        assert aside.read_text() == before
    monkeypatch.undo()
    path.unlink()
    assert [s.status for s in aliases.sync(config(ONE), home, ccs)] == ["written"]  # run again


@pytest.mark.parametrize("kind", ["new", "old"])
def test_the_set_aside_copy_is_a_whole_shim_that_reads_back_as_the_one_seen(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """In the new format and the old: so `_stale` takes it if ccs is killed there."""
    path = ccs.parent / "cc1"
    text = (
        aliases.shim_text(ON["sub1"], ccs, home) if kind == "new" else old_shim("sub1", ccs, home)
    )
    path.write_text(text, encoding="utf-8")
    seen = aliases.read_shim(path)
    assert seen is not None
    before: list[aliases.Written | None] = []
    original = Path.replace

    def watch(self: Path, target: Path) -> Path:
        before.append(aliases.read_shim(Path(target)))  # the placeholder, before the rename
        return original(self, target)

    monkeypatch.setattr(Path, "replace", watch)
    taken, aside = aliases._take(path, seen)
    assert taken
    assert before == [seen]
    assert aside is not None
    assert aliases.read_shim(aside) == seen


def test_a_folder_is_never_moved_even_if_ccs_is_killed_there(home: Path, ccs: Path) -> None:
    prepare(home, ccs, ONE, old=True)
    die_at(home, ccs, "os.replace:cc1 after", dirswap=True)
    path = ccs.parent / "cc1"
    assert path.is_dir()  # at its own name, not hidden
    assert (path / "x").read_text() == "x"
    leftover = [p for p in ccs.parent.iterdir() if p.name.startswith(".cc1.")]
    assert leftover
    assert all(aliases.read_shim(p) is not None for p in leftover)  # whole shims, never empty


@dataclass(frozen=True)
class Kill:
    name: str
    links: bool
    old: bool  # a shim for other arguments was there before
    where: str
    left: tuple[str, ...]  # the names beside ccs after the kill
    status: str  # what the next run says once the leftovers are old enough


KILL_ROWS = [
    Kill(
        "L1 temp created, empty", True, False, "aliases._temp_beside after", (".cc1.*",), "written"
    ),
    Kill("L3 probe linked", True, False, "os.link::1 after", (".cc1.*", ".cc1.*"), "written"),
    Kill("L4 probe removed, not placed", True, False, "os.link::2 before", (".cc1.*",), "written"),
    Kill("L5 placed", True, False, "os.link::2 after", ("cc1", ".cc1.*"), "ok"),
    Kill(
        "L6 rewrite, old aside", True, True, "aliases._take after", (".cc1.*", ".cc1.*"), "written"
    ),
    Kill(
        "N1 no links, temp written", False, False, "aliases._create before", (".cc1.*",), "written"
    ),
    Kill(
        "N2 no links, created, empty",
        False,
        False,
        "os.open:cc1 after",
        ("cc1", ".cc1.*"),
        "collision",
    ),
    Kill(
        "N3 no links, rewrite, old aside",
        False,
        True,
        "aliases._create before",
        (".cc1.*", ".cc1.*"),
        "written",
    ),
    Kill(
        "N4 no links, rewrite, created, empty",
        False,
        True,
        "os.open:cc1 after",
        ("cc1", ".cc1.*", ".cc1.*"),
        "collision",
    ),
]


@pytest.mark.parametrize("row", KILL_ROWS, ids=[row.name.split(" ", 1)[0] for row in KILL_ROWS])
def test_a_killed_run_leaves_what_the_table_says_and_the_next_run_copes(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch, row: Kill
) -> None:
    prepare(home, ccs, ONE, old=row.old)
    path = ccs.parent / "cc1"
    die_at(home, ccs, row.where, nolinks=not row.links)
    assert listing(ccs.parent) == sorted(row.left), row.name
    if not row.links:
        no_links(monkeypatch)
    monkeypatch.setattr(aliases, "_TEMP_AGE", 0.0)  # the dead run's files are old enough
    shim = next(s for s in aliases.sync(config(ONE), home, ccs) if s.alias == "cc1")
    assert shim.status == row.status, row.name
    if row.status == "collision":  # an empty file at the name: not shown to be ccs's, untouched
        assert path.read_text() == ""
    else:
        assert path.read_text() == aliases.shim_text(ON["sub1"], ccs, home), row.name
        assert path.stat().st_mode & 0o777 == 0o755
    # Whole leftovers (valid shims) go; the empty one a kill leaves between creating a temp file
    # and writing it is never deleted: ccs cannot show it made it.
    assert [n for n in listing(ccs.parent) if n.startswith(".")] == (
        [".cc1.*"] if row.name.startswith("L1") else []
    ), row.name


CALLS = ("link", "unlink", "rename", "replace", "open", "fchmod", "symlink", "mkdir", "rmdir")


def count_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    for name in CALLS:
        real = getattr(os, name)

        def counted(
            *args: object, _real: Callable[..., object] = real, _name: str = name, **kw: object
        ) -> object:
            seen.append(_name)
            return _real(*args, **kw)

        monkeypatch.setattr(os, name, counted)
    return seen


def test_a_run_with_nothing_to_change_makes_no_extra_calls(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aliases.sync(config(ONE), home, ccs)
    seen = count_calls(monkeypatch)
    assert [s.status for s in aliases.sync(config(ONE), home, ccs)] == ["ok"]
    assert seen == []


def test_writing_with_links_adds_only_the_probe(
    home: Path, ccs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On main a write links once; now it links the probe, removes it, then does the same."""
    seen = count_calls(monkeypatch)
    assert [s.status for s in aliases.sync(config(ONE), home, ccs)] == ["written"]
    # main: open (the temp file), link, unlink (the temp file). Now also the probe's link, unlink.
    assert seen == ["open", "link", "unlink", "link", "unlink"]
    seen.clear()
    changed = parse_config('[aliases]\ncc1 = ["--account", "sub2"]\n')
    assert [s.status for s in aliases.sync(changed, home, ccs)] == ["written"]
    # main: open, open (the placeholder), replace, unlink, link, unlink. Now also the probe.
    assert seen == ["open", "link", "unlink", "open", "replace", "unlink", "link", "unlink"]


def test_create_closes_the_file_when_setting_its_mode_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    real_open = os.open

    def remember(path: Path, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        opened.append(fd)
        return fd

    def refuse(_fd: int, _mode: int) -> None:
        raise OSError(errno.EPERM, "no")

    monkeypatch.setattr(os, "open", remember)
    monkeypatch.setattr(os, "fchmod", refuse)
    with pytest.raises(OSError, match="could not finish writing"):
        aliases._create(tmp_path / "shim", "text")
    (fd,) = opened
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(fd)
