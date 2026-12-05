#!/usr/bin/env python3
"""A fake `claude` executable for the tests: answers from files in `$CCS_FAKE_CLAUDE_DIR`.

No test may call the real `claude`; the `fake_claude` fixture copies this file onto PATH. Each call
appends a line to `calls.jsonl` (argv, cwd, the CLAUDE* variables it saw). An optional
`<command>.json` sets `stdout`, `stderr`, `rc` and `sleep` for a command; the data files are
`agents.json` / `agents_all.json` (printed by `agents --json [--all]`; `agents_all.<n>.json`
answers the n-th call instead, when present) and `logs/<id>.txt`.
`--bg` also writes `bg.json`'s `debug_lines` into the `--debug-file` it was given, as claude would
(`{ts}` in a line becomes the current timestamp, so the lines belong to this generation).
"""

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


def _spec(root: Path, name: str) -> dict[str, object]:
    path = root / f"{name}.json"
    if not path.exists():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _answer(spec: dict[str, object], default_stdout: str = "") -> None:
    delay = spec.get("sleep", 0)
    if isinstance(delay, int | float) and delay:
        time.sleep(delay)
    stdout = spec.get("stdout", default_stdout)
    stderr = spec.get("stderr", "")
    sys.stdout.write(stdout if isinstance(stdout, str) else default_stdout)
    sys.stderr.write(stderr if isinstance(stderr, str) else "")
    rc = spec.get("rc", 0)
    sys.exit(rc if isinstance(rc, int) else 0)


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_CLAUDE_DIR"])  # ruff: ignore[banned-api] this is the fake, not the app
    seen = sorted(k for k in os.environ if k.startswith("CLAUDE"))  # ruff: ignore[banned-api] same
    with (root / "calls.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"argv": argv, "cwd": str(Path.cwd()), "claude_env": seen}) + "\n")
    if argv[:1] == ["--bg"]:
        spec = _spec(root, "bg")
        lines = spec.get("debug_lines")
        # A bare `--resume` passes no --debug-file: claude writes to the path it saved, which the
        # test names in CCS_FAKE_RESUME_DEBUG_FILE.
        saved = os.environ.get("CCS_FAKE_RESUME_DEBUG_FILE")  # ruff: ignore[banned-api] the fake's seam
        target = argv[argv.index("--debug-file") + 1] if "--debug-file" in argv else saved
        if target and isinstance(lines, list):
            debug = Path(target)
            debug.parent.mkdir(parents=True, exist_ok=True)
            now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            text = "".join(f"{str(line).replace('{ts}', now)}\n" for line in lines)
            debug.write_text(text, encoding="utf-8")
        _answer(spec)
    if argv[:2] == ["agents", "--json"]:
        base = "agents_all" if "--all" in argv else "agents"
        counter = root / f"{base}.calls"
        n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(n))
        # The n-th call answers from `<base>.<n>.json` when a test staged one (state changes
        # between reads, as after `--bg --resume`), else from `<base>.json`.
        data = root / f"{base}.{n}.json"
        if not data.exists():
            data = root / f"{base}.json"
        text = data.read_text(encoding="utf-8") if data.exists() else "[]"
        _answer(_spec(root, "agents_cmd"), text)
    if argv[:1] == ["logs"] and len(argv) > 1:
        text = root / "logs" / f"{argv[1]}.txt"
        _answer(_spec(root, "logs_cmd"), text.read_text(encoding="utf-8") if text.exists() else "")
    if argv[:1] == ["stop"] and len(argv) > 1:
        _answer(_spec(root, "stop"), f"stopped {argv[1]}\n")
    _answer(_spec(root, "other"), f"fake claude: {' '.join(argv)}\n")


if __name__ == "__main__":
    main(sys.argv[1:])
