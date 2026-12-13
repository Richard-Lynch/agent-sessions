#!/usr/bin/env python3
"""A fake `fzf`: records stdin and argv, prints `$CCS_FAKE_TOOLS_DIR/fzf_out.txt` (or cancels)."""

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    environ = os.environ  # ruff: ignore[banned-api] this is the fake
    root = Path(environ["CCS_FAKE_TOOLS_DIR"])
    if argv == ["--version"]:  # `$CCS_FAKE_TOOLS_DIR/fzf_version.txt`, else one too old to track
        version = root / "fzf_version.txt"
        sys.stdout.write(version.read_text(encoding="utf-8") if version.exists() else "0.70.0\n")
        return
    (root / "fzf_in.txt").write_text(sys.stdin.read(), encoding="utf-8")
    (root / "fzf_argv.txt").write_text("\n".join(argv), encoding="utf-8")
    # What the shell's fzf defaults reached it as (cc must strip them).
    ambient = environ.get("FZF_DEFAULT_OPTS", "<unset>")
    (root / "fzf_env.txt").write_text(ambient, encoding="utf-8")
    failure = root / "fzf_fail.txt"
    if failure.exists():  # fzf refusing its options, as an old fzf does
        sys.stderr.write(failure.read_text(encoding="utf-8"))
        sys.exit(2)
    out = root / "fzf_out.txt"
    if not out.exists():
        sys.exit(130)  # cancelled
    sys.stdout.write(out.read_text(encoding="utf-8"))
    out.unlink()  # one answer per pick: a second fzf (the agents view) cancels


if __name__ == "__main__":
    main(sys.argv[1:])
