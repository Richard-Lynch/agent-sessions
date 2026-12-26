#!/usr/bin/env python3
"""A fake `ps`, answering from `$CCS_FAKE_TOOLS_DIR`: `ps_table.txt` (pid ppid comm), `ps_args.txt`.

`-o lstart= -p PID` prints `lstart-<pid>.txt` when present, else a fixed time; a `gone-<pid>` file
makes it exit 1 (no such process). With `CCS_FAKE_PS_REAL=1` an unlisted pid is looked up in
`/proc` (a zombie counts as gone), so a test can watch a process it really spawned.
"""

import os
import subprocess
import sys
from pathlib import Path


def gone_for_real(pid: str) -> bool:
    """Whether the process the test really spawned is gone or a zombie (`/proc`, else `ps`)."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return ") Z " in stat.read_text()
    if Path("/proc/self").exists():  # Linux: no such entry, no such process
        return True
    try:  # no /proc (macOS): the kernel's answer, and `ps`'s state for a zombie
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    argv = ["/bin/ps", "-o", "stat=", "-p", pid]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    return done.stdout.strip().startswith("Z")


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
        real = os.environ.get("CCS_FAKE_PS_REAL") == "1"  # ruff: ignore[banned-api] the fake's switch
        if real and gone_for_real(pid):  # a process the test really spawned: gone, or a zombie
            sys.exit(1)
        sys.stdout.write("Thu  1 Jan 10:00:00 2026\n")
        return
    name = "ps_args.txt" if "args=" in joined else "ps_table.txt"
    path = root / name
    sys.stdout.write(path.read_text() if path.exists() else "")


if __name__ == "__main__":
    main(sys.argv[1:])
