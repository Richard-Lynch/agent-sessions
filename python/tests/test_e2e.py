"""The opt-in end-to-end test (spec §12 "Tests"): a REAL `claude --bg` through `ccs new`.

Marked `live`, so the gate deselects it, and skipped unless `CC_E2E=1`:

    CC_E2E=1 uv run pytest -m live --no-cov -p no:xdist tests/test_e2e.py

It runs on the machine's real HOME and claude (logged in, daemon available): it makes a scratch git
repo, starts a detached session there with `--trust`, waits for `ccs list --json` to show it with
Remote Control `ok`, and in teardown stops and deletes the session (`claude rm`) and takes back the
trusted-dirs line `--trust` appended. The scratch repo's entry in `~/.claude.json` stays: Claude
writes one for every folder it opens anyway.
"""

import json
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import core
from agent_sessions.cli import app
from tests.live import require_env

pytestmark = pytest.mark.live

RC_TIMEOUT = 120.0  # seconds for Remote Control to connect
POLL = 3.0
runner = CliRunner()


@pytest.fixture
def scratch_repo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    require_env("CC_E2E")
    repo = tmp_path_factory.mktemp("cc-e2e") / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)  # ruff: ignore[start-process-with-partial-path] git from PATH
    trusted = core.Context.load().paths.trusted_dirs
    before = trusted.read_text(encoding="utf-8") if trusted.exists() else None
    yield repo
    after = trusted.read_text(encoding="utf-8") if trusted.exists() else ""
    key = str(repo.resolve())
    if before is None:
        kept = [line for line in after.splitlines(keepends=True) if key not in line]
        if all(line.startswith("#") or not line.strip() for line in kept):
            trusted.unlink(missing_ok=True)
        else:
            trusted.write_text("".join(kept), encoding="utf-8")
    else:
        lines = after.splitlines(keepends=True)
        trusted.write_text(
            "".join(line for line in lines if key not in line or line in before), encoding="utf-8"
        )


def _row(name: str) -> dict[str, object] | None:
    listed = runner.invoke(app, ["list", "--json"])
    assert listed.exit_code in {0, 2}, listed.output  # 2: some other source is unreadable
    rows = json.loads(listed.output)["sessions"]
    return next((r for r in rows if r.get("name") == name), None)


def test_new_session_is_listed_and_remote_control_connects(scratch_repo: Path) -> None:
    name = f"cc-e2e-{datetime.now(tz=UTC):%H%M%S}"
    started = runner.invoke(app, ["new", "-d", "--trust", "-n", name, str(scratch_repo)])
    session_id = ""
    try:
        assert started.exit_code == 0, started.output
        deadline = time.monotonic() + RC_TIMEOUT
        row = _row(name)
        while time.monotonic() < deadline and not (row and row.get("rc") == "ok"):
            time.sleep(POLL)
            row = _row(name)
        assert row is not None, f"{name} is not in `ccs list`:\n{started.output}"
        session_id = str(row["id"])
        assert row["state"] in {"idle", "busy"}, row
        assert row["rc"] == "ok", f"RC did not connect within {RC_TIMEOUT:g} s: {row}"
    finally:
        row = _row(name)
        session_id = session_id or (str(row["id"]) if row else "")
        if session_id:
            runner.invoke(app, ["stop", session_id])
            subprocess.run(["claude", "rm", session_id], check=False, capture_output=True)  # ruff: ignore[start-process-with-partial-path] claude from PATH
