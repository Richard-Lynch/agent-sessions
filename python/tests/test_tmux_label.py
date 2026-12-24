"""Issue 236: a cc window and terminal tab show the session's name, and never run it as a format.

The fake server records what cc sets; the real-tmux test (skipped where tmux is absent, as in the
devcontainer) drives a throwaway server with panes that set their title as Claude does.
"""

import contextlib
import io
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterator
from dataclasses import replace
from pathlib import Path
from typing import TextIO

import pytest

from agent_sessions import cli, core, title
from agent_sessions.claude import tmux
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_tmux_backend import UUID, agents, start, state

__all__ = ["agents"]  # the fixture


def calls(fake: FakeClaude) -> str:
    return (fake.tools.root / "tmux_calls.txt").read_text()


def test_a_new_session_labels_its_window_and_tab_and_keeps_its_name(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    log = calls(fake_claude)
    assert f"automatic-rename-format {tmux.LABEL_FORMAT}" in log
    assert f"set-titles-string {tmux.LABEL_TITLES}" in log
    assert "set-titles on" in log
    assert " -g " not in log  # nothing global: the user's other sessions and styling stay theirs
    (pane,) = state(fake_claude)["panes"]  # pyrefly: ignore[not-iterable] JSON-shaped
    assert pane["session"] == tmux.session_name(UUID)  # the key is not the label
    assert pane["options"]["@agents_uuid"] == UUID
    assert pane["options"][tmux.LABEL_OPTION] == "1"


def test_a_failure_to_label_never_fails_a_launch(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmux.Server.run

    def broken(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
        if "automatic-rename" in args:
            msg = "cannot read: tmux server did not answer"
            raise SourceUnreadableError(msg)
        return run(self, *args, stdin=stdin)

    monkeypatch.setattr(tmux.Server, "run", broken)
    assert start(ctx, agents).session.session_id == UUID
    assert "automatic-rename" not in calls(fake_claude)  # it was tried, and the launch went on
    server = core.agents_server(ctx)
    assert server.label("%99") is False  # and a pane that is not there is no error either


def unlabel(fake: FakeClaude) -> None:
    """The panes as an older ccs started them: no label marker."""
    state_file = fake.tools.root / "tmuxstate.json"
    loaded = json.loads(state_file.read_text())
    for pane in loaded["panes"]:
        pane["options"].pop(tmux.LABEL_OPTION, None)
    state_file.write_text(json.dumps(loaded))


def test_sessions_running_before_an_upgrade_are_labelled_once_by_the_next_read(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    unlabel(fake_claude)
    before = calls(fake_claude).count("automatic-rename-format")
    found = core.read_sessions(ctx, include_all=False)  # what every listing runs first
    assert found
    assert calls(fake_claude).count("automatic-rename-format") == before + 1
    assert [p.labelled for p in core.agents_server(ctx).panes() or ()] == [True]
    core.read_sessions(ctx, include_all=False)  # labelled now: nothing more is run
    assert calls(fake_claude).count("automatic-rename-format") == before + 1


def three_panes(ctx: core.Context) -> tuple[tmux.Pane, ...]:
    pane = replace((core.agents_server(ctx).panes() or ())[0], labelled=False)
    return (replace(pane, id="%7"), replace(pane, id="%8"), replace(pane, id="%9"))


def test_a_server_that_does_not_answer_costs_one_try_per_listing_not_one_per_pane(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    panes = three_panes(ctx)
    tried: list[float] = []

    def silent(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
        tried.append(self.timeout)
        msg = "cannot read: tmux server did not answer"
        raise SourceUnreadableError(msg)

    server = core.agents_server(ctx)
    monkeypatch.setattr(tmux.Server, "run", silent)
    server.label_all(panes, start=0)
    assert len(tried) == 1
    assert tried[0] <= tmux.LABEL_TIMEOUT  # one pane, for a second at most


def test_a_pane_tmux_refuses_does_not_stop_the_next_one(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    panes = three_panes(ctx)
    done: list[str] = []

    def refuses_first(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
        if "%7" in args:
            msg = "tmux set-option exited 1: a hook failed"
            raise tmux.TmuxFailedError(msg)
        done.append(next(a for a in args if a.startswith("%")))
        return ""

    monkeypatch.setattr(tmux.Server, "run", refuses_first)
    core.agents_server(ctx).label_all(panes, start=0)
    assert done == ["%8", "%9"]


@pytest.mark.parametrize("interval", [0.0, 3.0])  # a clock that stands still, or ticks regularly
def test_a_pane_that_always_times_out_cannot_keep_the_others_unlabelled(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    interval: float,
) -> None:
    start(ctx, agents)
    panes = three_panes(ctx)
    done: set[str] = set()

    def first_never_answers(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
        if "%7" in args:
            msg = "cannot read: tmux server did not answer"
            raise SourceUnreadableError(msg)
        done.add(next(a for a in args if a.startswith("%")))
        return ""

    now = [3000.0]

    def clock() -> float:
        now[0] += interval
        return now[0]

    picks = iter([0, 1])  # the starts a random choice made: the unlucky pane first, then another
    monkeypatch.setattr(tmux.Server, "run", first_never_answers)
    monkeypatch.setattr(tmux.time, "time", clock)
    monkeypatch.setattr(tmux.secrets, "randbelow", lambda _n: next(picks))
    server = core.agents_server(ctx)
    for _ in range(2):  # listings at a fixed interval: the default start, not `start=`
        server.label_all(tuple(p for p in panes if p.id not in done))
    assert done == {"%8", "%9"}


def test_the_labels_of_one_listing_wait_a_second_in_all(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    pane = three_panes(ctx)[0]
    panes = tuple(replace(pane, id=f"%{n}") for n in range(20, 30))
    tried: list[str] = []

    def slow(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
        tried.append(args[3])
        time.sleep(0.3)
        return ""

    monkeypatch.setattr(tmux.Server, "run", slow)
    began = time.monotonic()
    core.agents_server(ctx).label_all(panes, start=0)
    assert time.monotonic() - began < tmux.LABEL_BUDGET + 0.5  # not ten times 0.3 s
    assert 1 <= len(tried) <= 4


# --- the terminal title is given back -------------------------------------------------------------


@contextlib.contextmanager
def pty_stream() -> Generator[tuple[int, TextIO]]:
    """A terminal: the fd its output is read from, and the stream a program writes to."""
    master, slave = pty.openpty()
    stream = os.fdopen(slave, "w")
    try:
        yield master, stream
    finally:
        with contextlib.suppress(OSError, ValueError):
            stream.close()
        with contextlib.suppress(OSError):
            os.close(master)


def read_all(fd: int) -> str:
    out = b""
    while select.select([fd], [], [], 0.2)[0]:
        out += os.read(fd, 4096)
    return out.decode()


def test_the_title_is_saved_and_restored_on_a_terminal() -> None:
    with pty_stream() as (master, stream), title.kept(stream):
        assert read_all(master) == title.PUSH
    with pty_stream() as (master, stream):
        with title.kept(stream):
            pass
        assert read_all(master) == title.PUSH + title.POP


def test_the_title_is_restored_when_the_block_fails() -> None:
    with pty_stream() as (master, stream):
        with pytest.raises(RuntimeError), title.kept(stream):
            raise RuntimeError
        assert read_all(master) == title.PUSH + title.POP


def test_nothing_is_written_to_a_stream_that_is_not_a_terminal() -> None:
    out = io.StringIO()
    with title.kept(out):
        pass
    assert out.getvalue() == ""


def test_a_terminal_that_went_away_never_changes_the_outcome() -> None:
    with pty_stream() as (master, stream):
        os.close(master)  # the other end is gone: the writes fail
        with title.kept(stream):
            pass


def test_leaving_a_tmux_attach_gives_the_title_back_whatever_its_status() -> None:
    for status in (0, 3):
        with pty_stream() as (master, stream), pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli.sys, "stdout", stream)
            argv = [sys.executable, "-c", f"raise SystemExit({status})", "attach-session"]
            assert cli._run_attached(argv, None).status == status  # the exit status is the client's
            assert read_all(master) == title.PUSH + title.POP


def test_a_bg_attach_leaves_the_title_alone() -> None:
    with pty_stream() as (master, stream), pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli.sys, "stdout", stream)
        assert cli._run_attached([sys.executable, "-c", "pass", "x"], None).status == 0
        assert read_all(master) == ""


# --- real tmux ------------------------------------------------------------------------------------

TITLER = (
    "import sys\n"
    "for line in sys.stdin:\n"
    "    sys.stdout.write('\\033]0;' + line.rstrip('\\n') + '\\007'); sys.stdout.flush()\n"
)
UTF8 = "en_US.UTF-8"
OWNERS_STATUS = (  # the shape of a status bar that styles its window list with `#W`
    ("status-left", "#[bg=#fe8019,fg=#282828,bold] #S #[bg=#282828,fg=#fe8019] "),
    ("window-status-format", "#[bg=#3c3836,fg=#ebdbb2] #I:#W#F "),
    ("window-status-current-format", "#[bg=#fabd2f,fg=#282828,bold] #I:#W#F "),
    ("window-status-separator", ""),
    ("status-right", ""),
)


@pytest.fixture
def locale() -> str:
    return UTF8


@pytest.fixture
def real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str) -> Iterator[tmux.Server]:
    if shutil.which("tmux") is None:
        pytest.skip("needs a real tmux on PATH")
    monkeypatch.setenv("HOME", str(tmp_path))  # not the owner's tmux.conf
    monkeypatch.setenv("LC_ALL", locale)
    monkeypatch.setenv("LANG", locale)
    monkeypatch.delenv("TMUX", raising=False)
    # a unix socket's path is short (104 bytes on macOS): not under pytest's long tmp_path
    with tempfile.TemporaryDirectory(prefix="t236") as folder:
        server = tmux.Server(Path(folder) / "s")
        yield server
        with contextlib.suppress(tmux.SourceUnreadableError):
            server.run("kill-server")


def titled(server: tmux.Server, folder: Path) -> str:
    """A cc pane whose program sets its title from each line it is sent, as Claude does."""
    return server.start("agents-x", folder, [sys.executable, "-c", TITLER], uuid="u")


def window_name(server: tmux.Server, want: str) -> str:
    seen = ""
    for _ in range(40):
        seen = server.run("list-windows", "-a", "-F", "#{window_name}").strip()
        if seen == want:
            break
        time.sleep(0.1)
    return seen


@pytest.mark.parametrize(
    ("sent", "shown"),
    [
        ("✳ banana", "banana"),
        ("⠂ banana", "banana"),
        ("⠐ banana", "banana"),
        ("✢ banana", "banana"),
        ("✶ banana", "banana"),
        ("✻ banana", "banana"),
        ("✽ banana", "banana"),
        ("⠂ my:na.me #1", "my:na.me ##1"),  # stored with `#` doubled, see LABEL_FORMAT
        ("plain words", "plain words"),
        ("😀 banana", "😀 banana"),  # no status glyph: the name's own first word stays
        ("✳ 😀 banana", "😀 banana"),
        ("日本 調査", "日本 調査"),
        ("✳ 日本 調査", "日本 調査"),
        ("café noir", "café noir"),
        ("✳ café noir", "café noir"),
        ("★ unknown glyph", "★ unknown glyph"),  # not Claude's: left showing, never half cut
    ],
)
def test_real_tmux_removes_only_claudes_status_glyph(
    real: tmux.Server, tmp_path: Path, sent: str, shown: str
) -> None:
    pane = titled(real, tmp_path)
    real.keys(pane, sent, "Enter")
    assert window_name(real, shown) == shown


@pytest.mark.parametrize("locale", ["C"])
def test_the_match_is_the_same_in_a_c_locale(real: tmux.Server, tmp_path: Path) -> None:
    pane = titled(real, tmp_path)
    for sent in ("✳ banana", "⠂ banana", "⠐ banana"):
        real.keys(pane, sent, "Enter")
        assert window_name(real, "banana") == "banana"
    real.keys(pane, "😀 banana", "Enter")  # tmux itself turns non-ASCII into `_` in this locale
    time.sleep(0.5)
    shown = window_name(real, "x")
    assert shown.endswith(" banana")
    assert shown != "banana"  # the first word is not taken for a status glyph


def test_the_label_stays_while_the_glyph_changes_and_follows_a_rename(
    real: tmux.Server, tmp_path: Path
) -> None:
    pane = titled(real, tmp_path)
    for sent in ("✳ banana", "⠂ banana", "⠐ banana", "✳ banana"):
        real.keys(pane, sent, "Enter")
        assert window_name(real, "banana") == "banana"
    real.keys(pane, "✳ pear", "Enter")  # `/rename`, from any route: Claude rewrites its title
    assert window_name(real, "pear") == "pear"
    (found,) = real.panes() or ()
    assert (found.session, found.uuid) == ("agents-x", "u")  # the key and the tag do not move


def drain(fd: int) -> str:
    seen = b""
    while select.select([fd], [], [], 0.5)[0]:
        seen += os.read(fd, 65536)
    return seen.decode(errors="replace")


def attach(real: tmux.Server) -> tuple[subprocess.Popen[bytes], int]:
    """A real client attached in a pty: its process and the fd its terminal output is read from."""
    master, slave = pty.openpty()
    exe = shutil.which("tmux") or "tmux"
    env = {"TERM": "xterm-256color", "LC_ALL": UTF8, "LANG": UTF8}
    client = subprocess.Popen(
        [exe, "-S", str(real.socket), "attach-session", "-t", "=agents-x"],
        stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
    )  # fmt: skip
    os.close(slave)
    return client, master


def status_row(real: tmux.Server, tmp_path: Path, name: str) -> tuple[str, str]:
    """What the status bar of a client attached to the session draws, as text and with styling.

    The client runs in a second throwaway tmux whose screen is read back: the row is the status
    line alone, with no terminal title sequence and no input echo in it.
    """
    pane = titled(real, tmp_path)
    for option, value in OWNERS_STATUS:
        real.run("set-option", "-g", option, value)
    outer = tmux.Server(real.socket.with_name("o"))
    exe = shutil.which("tmux") or "tmux"
    script = real.socket.with_name("attach.sh")
    script.write_text(f"#!/bin/sh\n{exe} -S {real.socket} attach-session -t =agents-x\nsleep 30\n")
    outer.run("new-session", "-d", "-s", "o", "-x", "140", "-y", "20", f"sh {script}")
    try:
        real.keys(pane, f"✳ {name}", "Enter")
        for _ in range(50):  # the bar is drawn once tmux has renamed the window and redrawn
            rows = outer.run("capture-pane", "-p", "-t", "o").splitlines()
            plain = rows[-1] if rows else ""
            if "banana" in plain:
                break
            time.sleep(0.1)
        styled = outer.run("capture-pane", "-p", "-e", "-t", "o").rstrip("\n").splitlines()[-1]
    finally:
        with contextlib.suppress(tmux.SourceUnreadableError):
            outer.run("kill-server")
    return plain, styled


def check_status_shows_a_name_as_typed(real: tmux.Server, tmp_path: Path) -> None:
    plain, styled = status_row(real, tmp_path, "banana #[fg=red] x ##y #{pane_id}")
    assert "banana #[fg=red] x ##y #{pane_id}" in plain
    assert "\x1b[31m" not in styled  # `#[fg=red]` was not taken as styling


def test_the_status_bar_row_shows_a_name_as_typed(real: tmux.Server, tmp_path: Path) -> None:
    check_status_shows_a_name_as_typed(real, tmp_path)


def test_that_status_check_fails_without_the_doubling(
    real: tmux.Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tmux, "LABEL_FORMAT", tmux.LABEL_NAME)  # the name stored as it is
    with pytest.raises(AssertionError):
        check_status_shows_a_name_as_typed(real, tmp_path)


def test_real_tmux_never_runs_a_name_as_a_format_and_the_tab_shows_it_as_typed(
    real: tmux.Server, tmp_path: Path
) -> None:
    mark = tmp_path / "ran"
    pane = titled(real, tmp_path)
    client, fd = attach(real)
    try:
        real.keys(pane, "✳ banana #[fg=red] x ##y #{pane_id} #{session_name}", "Enter")
        want = "banana ##[fg=red] x ####y ##{pane_id} ##{session_name}"  # stored doubled
        assert window_name(real, want) == want
        time.sleep(1.0)
        # the tab's title is the name as typed, not doubled
        titles = re.findall(r"\x1b\]0;([^\x07]*)\x07", drain(fd))
        assert "banana #[fg=red] x ##y #{pane_id} #{session_name}" in titles
        real.keys(pane, f"✳ #(touch {mark}) #[fg=blue]", "Enter")
        time.sleep(1.0)
        # tmux itself rewrites `#(` in a title to `_(`: the command is never run
        assert "_(touch" in real.run("display-message", "-p", "-t", pane, "#W")
        assert not mark.exists()
    finally:
        client.kill()
        client.wait()
        os.close(fd)
    assert real.run("show-options", "-g", "-v", "set-titles").strip() == "off"  # the global is
