"""Issue 236: a cc window and terminal tab show the session's name, and never run it as a format.

The fake server records what cc sets; the real-tmux test (skipped where tmux is absent, as in the
devcontainer) drives a throwaway server with panes that set their title as Claude does.
"""

import contextlib
import json
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_sessions import core
from agent_sessions.claude import tmux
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


def test_a_failure_to_label_never_fails_the_launch(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    server = core.agents_server(ctx)
    server.label("%99")  # no such pane: tmux fails, nothing raises
    assert start(ctx, agents).session.session_id == UUID


def test_sessions_running_before_an_upgrade_are_labelled_once(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    server = core.agents_server(ctx)
    state_file = fake_claude.tools.root / "tmuxstate.json"
    loaded = json.loads(state_file.read_text())
    for pane in loaded["panes"]:
        del pane["options"][tmux.LABEL_OPTION]  # as a pane started by an older ccs has it
    state_file.write_text(json.dumps(loaded))
    unlabelled = server.panes() or ()
    assert [p.labelled for p in unlabelled] == [False]
    before = calls(fake_claude).count("automatic-rename-format")
    server.label_all(unlabelled)
    assert calls(fake_claude).count("automatic-rename-format") == before + 1
    server.label_all(server.panes() or ())  # labelled now: nothing more is run
    assert calls(fake_claude).count("automatic-rename-format") == before + 1


# --- real tmux ------------------------------------------------------------------------------------

TITLER = (
    "import sys\n"
    "for line in sys.stdin:\n"
    "    sys.stdout.write('\\033]0;' + line.rstrip('\\n') + '\\007'); sys.stdout.flush()\n"
)


@pytest.fixture
def real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tmux.Server]:
    if shutil.which("tmux") is None:
        pytest.skip("needs a real tmux on PATH")
    monkeypatch.setenv("HOME", str(tmp_path))  # not the owner's tmux.conf
    monkeypatch.delenv("TMUX", raising=False)
    # a unix socket's path is short (104 bytes on macOS): not under pytest's long tmp_path
    with tempfile.TemporaryDirectory(prefix="t236") as folder:
        server = tmux.Server(Path(folder) / "s")
        yield server
        with contextlib.suppress(tmux.SourceUnreadableError):
            server.run("kill-server")


def window_name(server: tmux.Server, want: str) -> str:
    seen = ""
    for _ in range(40):
        seen = server.run("list-windows", "-a", "-F", "#{window_name}").strip()
        if seen == want:
            break
        time.sleep(0.1)
    return seen


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        ("✳ banana", "banana"),
        ("⠂ my:na.me #1 😀 日本", "my:na.me #1 😀 日本"),
        ("plain words", "plain words"),
    ],
)
def test_real_tmux_shows_the_name_without_its_glyph(
    real: tmux.Server, tmp_path: Path, title: str, shown: str
) -> None:
    pane = real.start("agents-x", tmp_path, [sys.executable, "-c", TITLER], uuid="u")
    real.keys(pane, title, "Enter")
    assert window_name(real, shown) == shown
    assert [p.session for p in real.panes() or ()] == ["agents-x"]  # not renamed
    assert (real.panes() or ())[0].labelled


def test_real_tmux_never_runs_a_name_as_a_format(real: tmux.Server, tmp_path: Path) -> None:
    mark = tmp_path / "ran"
    evil = f"#(touch {mark}) #{{session_name}} #[fg=red] #{{pane_id}}"
    pane = real.start("agents-x", tmp_path, [sys.executable, "-c", TITLER], uuid="u")
    real.keys(pane, f"✳ {evil}", "Enter")
    for _ in range(40):
        name = real.run("display-message", "-p", "-t", pane, "#{window_name}").strip()
        if "session_name" in name:
            break
        time.sleep(0.1)
    # tmux turns `#(` into `_(` in a title; the rest stays text in the name, the status line's
    # `#W` and the tab's title string alike: never expanded
    assert "#{session_name} #[fg=red] #{pane_id}" in name
    assert not mark.exists()
    assert real.run("display-message", "-p", "-t", pane, "#W").strip() == name
    assert real.run("display-message", "-p", "-t", pane, "#{T:set-titles-string}").strip() == name
    assert (
        real.run("show-options", "-g", "-v", "set-titles").strip() == "off"
    )  # the global is untouched
