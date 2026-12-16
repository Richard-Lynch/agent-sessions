#!/usr/bin/env python3
"""A fake `fzf` that presses keys: it does to a row what the real one would with cc's `--bind`s.

`$CCS_FAKE_TOOLS_DIR/fzf_press.json` says which: `reload` (a key whose reload runs first, or ""),
the row (`name` and `account`) and `press` (`enter`, or a key). A `become` runs and its output is
printed, as fzf's exit does; an `execute` needs the terminal, so its command is written to
`fzf_executed.txt` for the test to run. The preview command of the row goes to `fzf_preview.txt`.
One answer per pick: without the file it cancels.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path


def _inside(action: str, name: str) -> str:
    """The command in `action`'s `name(…)`, up to the next action or the end."""
    found = re.search(rf"(?:^|\+){name}\((.*?)\)(?:\+reload\(|$)", action)
    return found[1] if found else ""


def _shell(command: str) -> str:
    return subprocess.run(
        ["/bin/sh", "-c", command], capture_output=True, text=True, check=True
    ).stdout


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] this is the fake
    if argv == ["--version"]:
        sys.stdout.write("0.76.0\n")
        return
    lines = sys.stdin.read().splitlines()
    plan = root / "fzf_press.json"
    if not plan.exists():
        sys.exit(130)
    want = json.loads(plan.read_text(encoding="utf-8"))
    plan.unlink()
    binds = dict(a.removeprefix("--bind=").split(":", 1) for a in argv if a.startswith("--bind="))
    if want["reload"]:
        action = binds[want["reload"]].removeprefix("track-current+")
        lines = _shell(_inside(action, "reload")).splitlines()
    plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines[1:]]
    (row,) = [
        line
        for line in plain
        if line.startswith(want["name"] + " ") and f"account  {want['account']}" in line
    ]

    def filled(command: str) -> str:
        fields = [*row.split("\t"), *[""] * 9]
        return re.sub(r"\{(\d)\}", lambda m: shlex.quote(fields[int(m[1]) - 1]), command)

    preview = next(a.removeprefix("--preview=") for a in argv if a.startswith("--preview="))
    (root / "fzf_preview.txt").write_text(filled(preview), encoding="utf-8")
    if want["press"] == "enter":
        sys.stdout.write(f"{row}\n")
        return
    action = binds[want["press"]].removeprefix("track-current+")
    if action.startswith("become("):
        sys.stdout.write(_shell(filled(_inside(action, "become"))))
        return
    (root / "fzf_executed.txt").write_text(filled(_inside(action, "execute")), encoding="utf-8")
    sys.exit(130)


if __name__ == "__main__":
    main(sys.argv[1:])
