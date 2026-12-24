"""The leave marker (issue 210) never reaches what ccs starts: the real entry point, as a process.

`CCS_LEAVE_VIEW` is set in ccs's own environment, as an outer pane or session could leave it, and
the fakes record whether the name is set (never its value) in everything ccs launches.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from agent_sessions import account_ops, cli, core
from agent_sessions.claude import process, tmux
from tests.conftest import FIXTURES, FakeClaude, fixture_json
from tests.test_accounts_core import SUB2_DIR, auth, write_config

MARK = tmux.LEAVE_VIEW_ENV
SID = "0a0a0a0a"


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """ccs's own environment already holds the marker."""
    monkeypatch.setenv(MARK, "1")


def ccs(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """The entry point (`python -m agent_sessions`), inheriting this test's environment."""
    return subprocess.run(
        [sys.executable, "-m", "agent_sessions", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def tmux_saw(fake: FakeClaude) -> list[str]:
    path = fake.tools.root / "tmux_marker.txt"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


@pytest.mark.usefixtures("marked")
def test_a_tmux_server_ccs_starts_does_not_get_the_marker(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_dir.mkdir(parents=True, exist_ok=True)
    fake_claude.tools.tmux_dir.chmod(0o700)
    fake_claude.tools.tmux_server("agents")  # the agents server is running: ccs asks it
    done = ccs("ls", cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    seen = tmux_saw(fake_claude)
    assert seen, "ccs never ran tmux: the check proves nothing"
    assert set(seen) == {"False"}


@pytest.mark.usefixtures("marked")
def test_claude_with_an_account_does_not_get_the_marker(
    fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)
    write_config(home)
    auth(fake_claude, home, "home")
    auth(fake_claude, home, SUB2_DIR)
    pinned = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    for name in ("sub1", "sub2"):
        account_ops.account_status(pinned, name)  # pins each login, as `ccs account status` does
    done = ccs("claude", "--account", "sub2", "--version", cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    last = fake_claude.calls()[-1]
    assert last["config_dir"] == str(home / SUB2_DIR)  # the account's environment was used
    assert last["leave_marker"] is False


@pytest.mark.usefixtures("marked")
def test_a_background_launch_does_not_get_the_marker(
    fake_claude: FakeClaude, trusted_tmp: Path
) -> None:
    work = trusted_tmp / "work"
    work.mkdir()
    fake_claude.set(
        "bg",
        stdout=f"backgrounded · {SID} · t1 (idle — send a prompt to start)\nclaude attach {SID}\n",
        debug_lines=["{ts} [DEBUG] [bridge:repl] handleStateChange state=connected"],
    )
    record = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(work)}
    fake_claude.agents([])
    fake_claude.agents([record], include_all=True)
    fake_claude.logs(SID, (FIXTURES / "logs_with_link.txt").read_text())
    done = ccs("new", "--bg", "-d", str(work), "-n", "t1", "--perm", "plan", "--trust", cwd=work)
    assert done.returncode == 0, done.stdout + done.stderr
    assert fake_claude.bg_call()["leave_marker"] is False


def test_forgetting_the_marker_leaves_the_rest_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MARK, "1")
    monkeypatch.setenv("CCS_TEST_OTHER", "x")
    process.forget_leave_marker()
    ambient = process.ambient_env()
    assert MARK not in ambient
    assert ambient["CCS_TEST_OTHER"] == "x"
    process.forget_leave_marker()  # and nothing to forget is not an error


def test_an_explicit_environment_is_built_from_the_cleaned_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--nest` and accounts copy ccs's own environment (`clean_env`, as `attach_target` does)."""
    monkeypatch.setenv(MARK, "1")
    process.forget_leave_marker()
    nested = {k: v for k, v in process.clean_env().items() if k != "TMUX"}  # core's `--nest` env
    assert MARK not in nested
    argv = ["/usr/bin/tmux", "-S", "/x/s", "attach-session", "-t", "=x"]
    with_view = cli._with_view(core.AttachTarget(argv, nested, "x"))
    assert with_view is not None
    assert with_view[MARK] == "1"  # set by this ccs, on this client only
    assert set(with_view) - set(nested) == {MARK}
    off = cli._with_view(core.AttachTarget(["/usr/bin/claude", "attach", "x"], nested, "x"))
    assert off == nested  # a bg client: exactly what it would inherit
