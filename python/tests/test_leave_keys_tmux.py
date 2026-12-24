"""Every key x state of issue 210 against a real tmux client (skipped where tmux is missing).

The CI devcontainer has no tmux, so these run on the Mac: `make python-test` there. The scenarios
live in `leave_keys_harness` (standard library only, so they also run without pytest).
"""

import shutil
from pathlib import Path

import pytest

from tests import leave_keys_harness as h

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs a real tmux on PATH")


@pytest.mark.parametrize("name", list(h.SCENARIOS))
def test_scenario(name: str) -> None:
    run, status, alive = h.SCENARIOS[name]
    outcome = run()
    assert (outcome.status, outcome.alive) == (status, alive)


def test_the_two_keys_are_the_clients_own() -> None:
    a, b_before, b_alive, b_after = h.two_clients_on_one_session()
    assert (a, b_before, b_alive, b_after) == (h.VIEW, None, True, 0)  # B was not moved, nor marked


def test_an_earlier_leave_never_marks_the_next_client() -> None:
    assert h.an_old_leave_does_not_mark_the_next_client() == (h.VIEW, 0)


def test_a_client_that_dies_right_after_the_key_leaves_nothing_behind() -> None:
    first, second = h.a_client_that_dies_right_after_the_key()
    assert first in (h.VIEW, -9)
    assert second == 0


def test_a_lost_connection_is_not_the_key() -> None:
    assert h.a_lost_connection_is_not_the_key() not in (h.VIEW, 0, None)


def test_the_keys_pass_unchanged_in_a_pane_that_is_not_ccs() -> None:
    for bound, unbound in h.keys_pass_unchanged_in_a_pane_that_is_not_ccs().values():
        assert bound == unbound
        assert bound  # and the pane did get something


@pytest.mark.parametrize("first_view", [True, False])
@pytest.mark.parametrize("key", [h.SHIFT_CTRL_Z, h.CTRL_BACKSLASH])
def test_each_client_decides_for_itself_whichever_attached_first(
    first_view: bool, key: bytes
) -> None:
    first, second = h.two_clients(first_view, key)
    assert (first, second) == ((h.VIEW, 0) if first_view else (0, h.VIEW))


def test_the_variable_is_in_no_environment_but_the_clients() -> None:
    assert not any(h.the_variable_stays_in_the_client().values())


@pytest.mark.parametrize("shell", [s for s in ("/bin/sh", "/bin/bash", "zsh") if shutil.which(s)])
@pytest.mark.parametrize("key", [h.SHIFT_CTRL_Z, h.CTRL_BACKSLASH])
def test_the_same_command_works_in_each_default_shell(shell: str, key: bytes) -> None:
    path = shutil.which(shell) or shell
    assert h.a_shell(path, key, view=True) == (h.VIEW, True)
    assert h.a_shell(path, key, view=False) == (0, True)


def test_a_failing_startup_file_lands_on_the_shell_and_closes_nothing(tmp_path: Path) -> None:
    (tmp_path / "fail").write_text("exit 1\n")
    (tmp_path / ".zshenv").write_text("exit 1\n")
    cases = [("/bin/bash", {"BASH_ENV": str(tmp_path / "fail")})]
    if shutil.which("zsh"):
        cases.append((shutil.which("zsh") or "", {"ZDOTDIR": str(tmp_path)}))
    for shell, env in cases:
        status, alive = h.a_shell(shell, h.SHIFT_CTRL_Z, view=True, env=env)
        assert status == 1  # neither the view's status nor a clean detach: the shell
        assert alive  # and the session is still running


@pytest.mark.parametrize("owner", list(h.OWNERS))
@pytest.mark.parametrize("key", ["C-\\", "C-S-z"])
@pytest.mark.parametrize("ccs_pane", [True, False])
def test_a_key_the_owner_bound_is_left_alone(key: str, ccs_pane: bool, owner: str) -> None:
    left_alone, window, status = h.the_owners_binding(key, ccs_pane, owner)
    assert left_alone  # whatever the owner's command looks like
    assert window == "1"  # and it ran (next-window), in a ccs pane and in any other
    assert status is None  # the client was not detached


def test_a_reply_running_is_interrupted_by_the_first_ctrl_c_and_nothing_closes() -> None:
    outcome = h.press(h.CTRL_C, h.CTRL_C, busy=True)
    assert outcome.interrupted  # the stand-in saw the reply interrupted, so the case is real
    assert (outcome.status, outcome.alive) == (None, True)
