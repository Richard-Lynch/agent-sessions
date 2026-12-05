#!/usr/bin/env python3
"""A fake `ps`, answering from `$CCS_FAKE_TOOLS_DIR`: `ps_table.txt` (pid ppid comm), `ps_args.txt`.

`-o lstart= -p PID` prints `lstart-<pid>.txt` when present, else a fixed time; a `gone-<pid>` file
makes it exit 1 (no such process). With `CCS_FAKE_PS_REAL=1` an unlisted pid is looked up in
`/proc` (a zombie counts as gone), so a test can watch a process it really spawned.
"""

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] this is the fake
    joined = " ".join(argv)
    if "lstart=" in joined:
        pid = argv[argv.index("-p") + 1]
        if (root / f"gone-{pid}").exists():
            sys.exit(1)
        override = root / f"lstart-{pid}.txt"
        if override.exists():
            sys.stdout.write(override.read_text())
            return
        if os.environ.get("CCS_FAKE_PS_REAL") == "1":  # ruff: ignore[banned-api] the fake's own switch
            # A process the test really spawned: alive unless gone or a zombie (Linux /proc).
            stat = Path(f"/proc/{pid}/stat")
            if not stat.exists() or ") Z " in stat.read_text():
                sys.exit(1)
        sys.stdout.write("Thu  1 Jan 10:00:00 2026\n")
        return
    name = "ps_args.txt" if "args=" in joined else "ps_table.txt"
    path = root / name
    sys.stdout.write(path.read_text() if path.exists() else "")


if __name__ == "__main__":
    main(sys.argv[1:])
