"""`attach_proxy.run` in front of a real tmux client: every key x state of issue 210.

Needs a real tmux on PATH (the CI devcontainer has none: these skip there; they run on the Mac).
The scenarios live in `attach_keys_harness` so they also run without pytest.
"""

import shutil
from collections.abc import Iterator

import pytest

from tests.attach_keys_harness import Result, Server, scenario

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs a real tmux on PATH")
SHIFT_Z = b"\x1b[27;6;122~"
SHIFT_C = b"\x1b[27;6;99~"
KITTY_SHIFT_Z = b"\x1b[122;6u"
CTRL_C = b"\x03"
CTRL_Z = b"\x1a"
FALLBACK = b"\x1c"


@pytest.fixture
def server() -> Iterator[Server]:
    made = Server()
    yield made
    made.close()


def _run(server: Server, *keys: bytes | float, other: str | None = None) -> Result:
    return scenario(list(keys), server=server, other=other)


def test_ctrl_z_detaches_to_the_shell_and_the_session_keeps_running(server: Server) -> None:
    result = _run(server, CTRL_Z)
    assert (result.leave, result.alive) == ("SHELL", True)


@pytest.mark.parametrize("key", [SHIFT_Z, KITTY_SHIFT_Z, FALLBACK])
def test_shift_ctrl_z_and_the_fallback_land_on_the_view_and_keep_running(
    server: Server, key: bytes
) -> None:
    result = _run(server, key)
    assert (result.leave, result.alive) == ("VIEW", True)


def test_ctrl_c_twice_on_an_empty_prompt_closes_it_and_lands_on_the_shell(server: Server) -> None:
    result = _run(server, CTRL_C, CTRL_C)
    assert (result.leave, result.alive) == ("SHELL", False)
    assert result.status == 0


def test_shift_ctrl_c_twice_closes_it_and_lands_on_the_view(server: Server) -> None:
    result = _run(server, SHIFT_C, SHIFT_C)
    assert (result.leave, result.alive) == ("VIEW", False)
    assert result.seen.split() == [b"03", b"03"]  # Claude got two plain Ctrl+C


def test_text_typed_the_first_ctrl_c_only_clears_it(server: Server) -> None:
    # "hi" then one press clears it; "x" then one press clears that; the next only arms: the
    # session is still there when Ctrl+Z leaves it.
    result = _run(server, b"hi", CTRL_C, 0.3, b"x", CTRL_C, CTRL_C, CTRL_Z)
    assert (result.leave, result.alive) == ("SHELL", True)


def test_one_ctrl_c_keeps_the_session_and_the_client(server: Server) -> None:
    result = _run(server, CTRL_C, CTRL_Z)  # one press, then leave
    assert (result.leave, result.alive) == ("SHELL", True)


def test_prefix_d_detaches_to_the_shell(server: Server) -> None:
    result = _run(server, b"\x02d")
    assert (result.leave, result.alive) == ("SHELL", True)


def test_a_session_killed_from_elsewhere_lands_on_the_shell(server: Server) -> None:
    result = _run(server, 0.3, other="kill-session -t =t")
    assert (result.leave, result.alive) == ("SHELL", False)


def test_a_shift_press_then_typing_then_the_session_ending_is_not_a_key(server: Server) -> None:
    result = _run(server, SHIFT_C, b"a", other="kill-session -t =t")
    assert (result.leave, result.alive) == ("SHELL", False)


def test_without_extended_keys_shift_is_not_reported_and_the_shell_it_is() -> None:
    made = Server(extended_keys="off")
    try:
        result = _run(made, CTRL_Z)  # what a terminal sends for Shift+Ctrl+Z when not reporting it
        assert (result.leave, result.alive) == ("SHELL", True)
    finally:
        made.close()
