"""Give the terminal tab its title back after a tmux client ccs ran (issue 236).

cc's tmux sessions have `set-titles on`, so an attached tmux writes the session's name to the
tab (`ESC ] 0 ; name BEL`). tmux does not save the title it replaces and does not restore one when
the client ends (checked on tmux 3.8a with xterm-256color, screen-256color and tmux-256color
terminals: it only ever writes the title). So ccs saves the title with the xterm window-ops
"push" (`CSI 22 ; 0 t`) before running the client and "pop"s it (`CSI 23 ; 0 t`) afterwards, however
the client ended. iTerm2 and xterm implement the stack; a terminal that does not simply ignores
both. Nothing is written when `stream` is not a terminal, and a write that fails is ignored: this
never changes the attach's exit status.

Out of reach: a client ccs does not run as a child, such as a raw `tmux attach`, or the path that
makes ccs *become* the attach command (`[attach] view = false`, or no fzf): ccs is gone by then and
cannot pop. There the shell's own next prompt title is what replaces the name.
"""

import contextlib
from collections.abc import Generator
from typing import TextIO

PUSH = "\x1b[22;0t"
POP = "\x1b[23;0t"


def _write(stream: TextIO, text: str) -> None:
    with contextlib.suppress(
        OSError, ValueError
    ):  # a closed or broken terminal: nothing to restore
        stream.write(text)
        stream.flush()


@contextlib.contextmanager
def kept(stream: TextIO) -> Generator[None]:
    """Save the terminal's title on entry and restore it on exit, whatever ends the block."""
    try:
        live = stream.isatty()
    except ValueError:  # a closed stream
        live = False
    if live:
        _write(stream, PUSH)
    try:
        yield
    finally:
        if live:
            _write(stream, POP)
