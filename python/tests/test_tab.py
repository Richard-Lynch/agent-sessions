"""https://github.com/Richard-Lynch/agent-sessions/issues/279: a Tab can use a list saved just now.

Only completion reads the saved file; a wrong, damaged, foreign, linked, unwritable or old file
means listing as always; nothing that shows or acts on state ever consults it.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import typer
import typer.main
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, sessions, tab
from tests.conftest import FakeClaude
from tests.test_accounts_core import SUB2_DIR, agents_on, write_config
from tests.test_core_new import SID, record

LIVE = core.CompletionKind.LIVE
RESUMABLE = core.CompletionKind.RESUMABLE
ADOPTABLE = core.CompletionKind.ADOPTABLE
pytestmark = pytest.mark.usefixtures("trusted_tmp")


def complete(ctx: core.Context, kind: core.CompletionKind = LIVE, incomplete: str = "") -> dict:
    return dict(core.completion_candidates(kind, incomplete, load=lambda: ctx))


def listings(fake: FakeClaude) -> int:
    return sum(1 for argv in fake.argvs() if argv[:2] == ["agents", "--json"])


def staged(fake: FakeClaude, *names: str) -> None:
    fake.agents([record(name, id=f"{n:08d}") for n, name in enumerate(names, 1)])


# --- the saved list answers a Tab ---------------------------------------------------------------


def test_the_second_tab_answers_from_the_saved_list_with_the_same_answer(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha", "beta")
    first = complete(ctx)
    assert listings(fake_claude) == 1
    assert complete(ctx) == first
    assert complete(ctx, incomplete="al") == {k: v for k, v in first.items() if k == "alpha"}
    assert listings(fake_claude) == 1  # not listed again


def test_a_list_older_than_the_fresh_window_is_listed_again(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    path = tab.cache_file(ctx.paths.home)
    old = time.time() - tab.FRESH - 5
    body = json.loads(path.read_text())
    body["written"] = old
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    staged(fake_claude, "alpha", "gamma")
    assert set(complete(ctx)) == {"alpha", "gamma"}
    assert listings(fake_claude) == 2


def test_a_live_list_cannot_answer_for_stopped_sessions(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    fake_claude.agents([record("gone", state="stopped", pid=None, status=None)], include_all=True)
    assert "gone" in complete(ctx, RESUMABLE)  # asked: the live file had no stopped ones
    assert tab.load(ctx.paths.home, scope="live") is not None  # an all-scope file answers both
    assert "alpha" not in complete(ctx, LIVE) or listings(fake_claude) == 2


def test_the_file_holds_only_what_completion_shows_and_is_private(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    path = tab.cache_file(ctx.paths.home)
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text()
    assert "alpha" in text
    assert SID not in text  # the conversation id is not shown by completion
    assert "/home/user/project" not in text  # nor the full folder: its name only
    assert "project" in text
    assert not list(path.parent.glob(".completion-*.tmp"))  # written atomically, nothing left


# --- a file that cannot be trusted is not used ---------------------------------------------------


def damaged(path: Path, kind: str) -> None:
    good = path.read_text()
    path.unlink()
    if kind == "garbage":
        path.write_text("{not json")
    elif kind == "version":
        path.write_text(json.dumps({**json.loads(good), "v": 99}))
    elif kind == "row":
        body = json.loads(good)
        body["entries"][0][2] = "no-such-state"
        path.write_text(json.dumps(body))
    elif kind == "types":
        body = json.loads(good)
        body["entries"][0][3] = 7
        path.write_text(json.dumps(body))
    elif kind == "huge":
        path.write_text(good + " " * (tab.MAX_BYTES + 10))
    elif kind == "group-readable":
        path.write_text(good)
        path.chmod(0o640)
        return
    elif kind == "symlink":
        real = path.with_name("elsewhere.json")
        real.write_text(good)
        real.chmod(0o600)
        path.symlink_to(real)
        return
    elif kind == "directory":
        path.mkdir()
        return
    path.chmod(0o600)


@pytest.mark.parametrize(
    "kind",
    ["garbage", "version", "row", "types", "huge", "group-readable", "symlink", "directory"],
)
def test_a_damaged_or_unsafe_file_means_listing_as_before(
    ctx: core.Context, fake_claude: FakeClaude, kind: str
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    damaged(tab.cache_file(ctx.paths.home), kind)
    staged(fake_claude, "alpha", "gamma")
    assert set(complete(ctx)) == {"alpha", "gamma"}  # listed, no error


def test_a_file_owned_by_someone_else_is_not_used(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    monkeypatch.setattr(os, "geteuid", lambda: tab.cache_file(ctx.paths.home).stat().st_uid + 1)
    staged(fake_claude, "alpha", "gamma")
    assert set(complete(ctx)) == {"alpha", "gamma"}


def test_an_unwritable_cache_folder_still_completes(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    (ctx.paths.home / ".cache").write_text("a file where the folder should be")
    staged(fake_claude, "alpha")
    assert set(complete(ctx)) == {"alpha"}
    assert set(complete(ctx)) == {"alpha"}
    assert listings(fake_claude) == 2  # nothing was saved: listed each time, never an error


def test_an_account_that_could_not_be_read_is_never_saved_as_having_no_sessions(
    fake_claude: FakeClaude, home: Path
) -> None:
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)
    write_config(home)
    multi = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    fake_claude.agents([record("home-one", id="11111111")])
    agents_on(fake_claude, [record("sub-one", id="22222222")], include_all=False)
    (fake_claude.root / "accounts" / SUB2_DIR / "agents.json").write_text("not json")
    assert set(complete(multi)) == {"home-one"}
    assert not tab.cache_file(home).exists()  # not saved: sub2 would read as empty


# --- what ccs itself changes shows on the next Tab ----------------------------------------------


def test_a_session_started_by_ccs_shows_on_the_next_tab(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    assert tab.cache_file(ctx.paths.home).exists()
    with keepalive.creation_lock(ctx.paths):
        pass  # `new` holds it from naming to start
    assert not tab.cache_file(ctx.paths.home).exists()
    staged(fake_claude, "alpha", "fresh")
    assert set(complete(ctx)) == {"alpha", "fresh"}


def test_stop_resume_and_rename_hold_the_session_lock_and_drop_the_file(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    with keepalive.session_lock(ctx.paths, SID):
        pass
    assert not tab.cache_file(ctx.paths.home).exists()
    staged(fake_claude, "renamed")
    assert set(complete(ctx)) == {"renamed"}


def test_a_stop_through_ccs_shows_the_session_stopped_on_the_next_tab(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    assert "alpha" in complete(ctx)
    fake_claude.agents([record("alpha")], include_all=True)
    core.stop_session(ctx, "alpha", pacing=core.Pacing(poll=0.01, sleep=lambda _: None))
    fake_claude.agents([], include_all=False)
    assert "alpha" not in complete(ctx)


def test_a_record_changed_after_the_file_was_saved_makes_it_stale(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    assert tab.load(ctx.paths.home, scope="live") is not None
    sessions.commit(ctx.paths, SID, sessions.Record("bg", "/w", "renamed"))
    later = tab.cache_file(ctx.paths.home).stat().st_mtime_ns + 1_000_000
    os.utime(ctx.paths.sessions_file, ns=(later, later))
    assert tab.load(ctx.paths.home, scope="live") is None


# --- only completion reads the file ---------------------------------------------------------------


def test_nothing_but_completion_reads_the_saved_list() -> None:
    root = Path(core.__file__).parent
    readers: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            readers.extend(
                f"{path.name}:{function.name}"
                for node in ast.walk(function)
                if isinstance(node, ast.Attribute)
                and node.attr in {"load", "_read", "cache_file"}
                and isinstance(node.value, ast.Name)
                and node.value.id == "tab"
            )
    assert sorted(set(readers)) == ["core.py:completion_candidates"]


def test_commands_that_show_state_or_act_never_touch_it(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)  # a file exists, and it says alpha

    def forbidden(*_a: object, **_k: object) -> None:
        msg = "read the completion file"
        raise AssertionError(msg)

    monkeypatch.setattr(tab, "load", forbidden)
    monkeypatch.setattr(tab, "_read", forbidden)
    fake_claude.agents([record("beta", id="99999999")])
    fake_claude.agents([record("beta", id="99999999")], include_all=True)
    listing = core.list_sessions(ctx)
    assert [row.session.name for row in listing.rows] == ["beta"]  # the real state, not the file
    assert (
        core.resolve_session(ctx, "beta", core.read_sessions(ctx, include_all=False)).name == "beta"
    )
    assert core.observe(ctx, SID).where is not None
    result = CliRunner().invoke(cli.app, ["ls", "--json"])
    assert result.exit_code == 0, result.output
    assert "beta" in result.output


# --- the Tab that never imports the CLI ---------------------------------------------------------


def typer_answer(
    words: str, monkeypatch: pytest.MonkeyPatch, ctx: core.Context | None = None
) -> str:
    monkeypatch.setenv("_CCS_COMPLETE", "complete_zsh")
    monkeypatch.setenv("_TYPER_COMPLETE_ARGS", words)
    monkeypatch.setattr(sys, "argv", ["ccs"])
    if ctx is not None:  # the Context a Tab loads is this test's
        monkeypatch.setattr(core.Context, "load", classmethod(lambda _cls, *_a, **_k: ctx))
    command = typer.main.get_command(cli.app)
    from typer._completion_classes import ZshComplete  # ruff: ignore[import-outside-top-level] Typer's own renderer

    return ZshComplete(command, {}, "ccs", "_CCS_COMPLETE").complete()


@pytest.mark.parametrize(
    "words",
    [
        "ccs attach ",
        "ccs attach al",
        "ccs a ",
        "ccs stop b",
        "ccs peek ",
        "ccs resume ",
        "ccs adopt ",
    ],
)
def test_the_fast_answer_is_the_one_typer_gives(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    fake_claude.agents(
        [record("alpha", id="11111111"), record("beta", id="22222222"), record("alpha", id="3")]
    )
    fake_claude.agents([record("old", state="stopped", pid=None, status=None)], include_all=True)
    core.completion_candidates(RESUMABLE, "", load=lambda: ctx)  # saves a list with every scope
    environ = {"_CCS_COMPLETE": "complete_zsh", "_TYPER_COMPLETE_ARGS": words}
    fast = tab.answer(environ, ctx.paths.home)
    monkeypatch.setattr(core, "Context", core.Context)
    slow = typer_answer(words, monkeypatch)
    assert fast is not None
    # the age in a description ticks over: compare without it
    assert [line.rsplit(" · ", 1)[0] for line in fast.splitlines()] == [
        line.rsplit(" · ", 1)[0] for line in slow.splitlines()
    ]


def test_the_fast_path_steps_aside_when_it_cannot_be_sure(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    home = ctx.paths.home
    ask = {"_CCS_COMPLETE": "complete_zsh", "_TYPER_COMPLETE_ARGS": "ccs attach "}
    assert tab.answer(ask, home) is None  # nothing saved yet
    complete(ctx)
    assert tab.answer(ask, home) is not None
    assert tab.answer({**ask, "_CCS_COMPLETE": "complete_bash"}, home) is None
    for words in ("ccs attach foo ", "ccs --account x attach ", "ccs attach -", "ccs list ", "ccs"):
        assert tab.answer({**ask, "_TYPER_COMPLETE_ARGS": words}, home) is None, words
    assert tab.answer({**ask, "_TYPER_COMPLETE_ARGS": "ccs attach 'x"}, home) is None
    assert tab.answer({**ask, "_TYPER_COMPLETE_ARGS": "ccs attach zzz"}, home) == "_files"


def test_the_verbs_the_fast_path_answers_take_that_kind_of_session_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def record_kind(kind: core.CompletionKind, *_a: object, **_k: object) -> list[tuple[str, str]]:
        asked.append(str(kind))
        return []

    monkeypatch.setattr(core, "completion_candidates", record_kind)
    command = typer.main.get_group(cli.app)
    root = typer.Context(command)
    for verb, kind in tab._VERBS.items():
        found = command.commands[verb]
        first = next(p for p in found.params if p.param_type_name == "argument")
        asked.clear()
        first.shell_complete(typer.Context(found, parent=root), "")
        assert asked == [kind], verb


def test_a_tab_the_file_answers_does_not_import_the_cli(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    staged(fake_claude, "alpha")
    complete(ctx)
    code = (
        "import sys\nfrom agent_sessions import tab\ntab.entry()\n"
        "assert not {'agent_sessions.cli', 'agent_sessions.core'} & set(sys.modules)\n"
    )
    env = {
        "HOME": str(ctx.paths.home),
        "PATH": "/usr/bin:/bin",
        "_CCS_COMPLETE": "complete_zsh",
        "_TYPER_COMPLETE_ARGS": "ccs attach ",
    }
    done = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert '"alpha"' in done.stdout


# --- what reaches the shell is plain text: zsh evaluates it twice ---------------------------

ZSH = shutil.which("zsh")
ORDINARY = ["alpha", "my-session_2", "résumé 日本語", "fix:thing", "v1.2 (b)", "a b+c@d/e", "why?"]
# `{m}` is a harmless marker file in a temporary folder.
HOSTILE = [
    r"a\$(touch {m})",
    r"a\`touch {m}`",
    r"a\"$(touch {m})",
    r"a'$(touch {m})'",
    r"a';touch {m};'",
    r"$(touch {m})",
    r"a`touch {m}`",
    "a\n$(touch {m})",
    "a\ttouch {m}",
    "abc\\",
    r"a]b[c{{d}}e",
    "a:b:c",
    r'a"b"c',
    r"a;touch {m}; b",
    r"a&touch {m}&",
]
# The steps the installed completion function takes: `eval $(ccs ...)` (unquoted, so the text is
# split into words and rejoined), then `_arguments` evaluating the `((...))` list it is given
# (the line `eval ws\=\( "${action[3,-3]}" \)` of zsh's own `_arguments`).
ZSH_SCRIPT = r"""
_arguments() {
  local spec=$1 action
  action=${spec#\*: :}
  eval ws\=\( "${action[3,-3]}" \)
  print -rl -- "${ws[@]}"
}
eval $(cat "$1")
"""


def zsh_offers(output: str, folder: Path) -> list[str]:
    """What zsh ends up holding after the two evaluations of `output`."""
    assert ZSH is not None
    text = folder / "out.txt"
    text.write_text(output, encoding="utf-8")
    done = subprocess.run(
        [ZSH, "-f", "-c", ZSH_SCRIPT, "ccs", str(text)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(folder)},
        cwd=folder,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.splitlines()


def entry_for(name: str, label: str = "project", account: str = "sub1", n: int = 1) -> tab.Entry:
    return tab.Entry(
        "background", True, "idle", name, f"1000000{n}", 40000 + n, account, label, None, False
    )


def both_paths(
    ctx: core.Context, entries: list[tab.Entry], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """What the shell is handed for a Tab, by the fast path and by Typer."""
    tab.save(ctx.paths.home, entries, multi=True, scope="live")
    words = "ccs attach "
    environ = {"_CCS_COMPLETE": "complete_zsh", "_TYPER_COMPLETE_ARGS": words}
    fast = tab.answer(environ, ctx.paths.home)
    assert fast is not None
    return {"fast": fast, "typer": typer_answer(words, monkeypatch, ctx)}


@pytest.mark.skipif(ZSH is None, reason="needs zsh")
@pytest.mark.parametrize("where", ["name", "label", "account"])
@pytest.mark.parametrize("text", HOSTILE)
def test_a_hostile_text_never_runs_a_command_in_zsh_and_ordinary_names_still_complete(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, where: str, text: str
) -> None:
    folder = tmp_path / "zsh"
    folder.mkdir()
    marker = folder / "PWNED"
    hostile = text.format(m=marker)
    entries = [entry_for(name, n=i) for i, name in enumerate(ORDINARY, 1)]
    entries.append(
        entry_for(
            hostile if where == "name" else "host",
            label=hostile if where == "label" else "project",
            account=hostile if where == "account" else "sub1",
            n=50,
        )
    )
    for path, output in both_paths(ctx, entries, monkeypatch).items():
        offered = zsh_offers(output, folder)
        assert not marker.exists(), path
        for name in ORDINARY:
            assert any(line.startswith(name.replace(":", r"\:") + ":") for line in offered), (
                path,
                name,
            )


@pytest.mark.skipif(ZSH is None, reason="needs zsh")
def test_the_zsh_check_can_see_a_command_run_when_nothing_is_cleaned(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The control: with the cleaning off (as before the fix) the same check finds the marker."""
    folder = tmp_path / "zsh"
    folder.mkdir()
    marker = folder / "PWNED"
    entries = [entry_for(rf"a\$(touch {marker})")]
    monkeypatch.setattr(tab, "is_plain", lambda _text: True)
    monkeypatch.setattr(tab, "plain", lambda text: text)
    for path, output in both_paths(ctx, entries, monkeypatch).items():
        zsh_offers(output, folder)
        assert marker.exists(), path
        marker.unlink()


def test_only_plain_text_reaches_a_completion() -> None:
    entries = [
        entry_for(name.format(m="M"), label=name, account=name, n=i)
        for i, name in enumerate(HOSTILE, 1)
    ]
    entries += [entry_for(name, n=60 + i) for i, name in enumerate(ORDINARY)]
    found = tab.candidates("live", "", entries, multi=True, now=time.time())
    values = [value for value, _ in found]
    assert all(tab.is_plain(value) for value in values)
    assert all(tab.is_plain(text) for _, text in found)
    for name in ORDINARY:
        assert name in values  # ordinary names, in any language, are kept
    for hostile in HOSTILE:
        if not tab.is_plain(hostile.format(m="M")):
            assert hostile.format(m="M") not in values  # offered by id, never by that name
    for i, hostile in enumerate(HOSTILE, 1):  # each odd-named session is offered by its id
        if not tab.is_plain(hostile.format(m="M")):
            assert f"1000000{i}" in values
