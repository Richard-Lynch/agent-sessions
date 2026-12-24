"""Every key x state of issue 210 against a real tmux client (skipped where tmux is missing).

The CI devcontainer has no tmux, so these run on the Mac: `make python-test` there. The scenarios
live in `leave_keys_harness` (standard library only, so they also run without pytest).
"""

import shutil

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
