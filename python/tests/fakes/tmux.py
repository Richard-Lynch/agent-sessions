#!/usr/bin/env python3
"""A fake `tmux -S <socket> list-panes …`: the socket's base name decides the answer.

`hung` sleeps past cc's timeout; `dead` says "no server running"; `broken` exits 2; any other name
prints `$CCS_FAKE_TOOLS_DIR/tmux_<name>.txt` (tab-separated panes), or nothing.
"""

import os
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] this is the fake
    socket = Path(argv[argv.index("-S") + 1])
    (root / "tmux_calls.txt").open("a", encoding="utf-8").write(
        f"{socket.name}: {' '.join(argv)}\n"
    )
    if socket.name == "hung":
        time.sleep(10)
    if socket.name == "dead":
        sys.stderr.write(f"no server running on {socket}\n")
        sys.exit(1)
    if socket.name == "broken":
        sys.stderr.write("error connecting\n")
        sys.exit(2)
    data = root / f"tmux_{socket.name}.txt"
    sys.stdout.write(data.read_text() if data.exists() else "")


if __name__ == "__main__":
    main(sys.argv[1:])
