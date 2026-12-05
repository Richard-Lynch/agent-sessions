#!/usr/bin/env python3
"""A fake `fzf`: records stdin and argv, prints `$CCS_FAKE_TOOLS_DIR/fzf_out.txt` (or cancels)."""

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] this is the fake
    (root / "fzf_in.txt").write_text(sys.stdin.read(), encoding="utf-8")
    (root / "fzf_argv.txt").write_text("\n".join(argv), encoding="utf-8")
    out = root / "fzf_out.txt"
    if not out.exists():
        sys.exit(130)  # cancelled
    sys.stdout.write(out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main(sys.argv[1:])
