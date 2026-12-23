"""The fake claude never shows a reader a half-written file.

The flake: https://github.com/Richard-Lynch/agent-sessions/issues/161

`claude agents --json` of the fake reads files that other fake processes (a tmux pane's claude,
`stop`, `rm`) write at the same moment. A write that truncates first leaves a window in which the
reader finds the file empty or cut off, and it crashes: the flake seen in CI.
"""

import ast
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_sessions.claude.process import ambient_env
from tests import fake_claude as fake_module

FAKE = Path(fake_module.__file__)
ROUNDS = 50
READERS = 4
# Records of very different length, so a cut-off one cannot parse as the other.
RECORDS = (
    {"kind": "interactive", "sessionId": "a", "pid": os.getpid(), "name": "t1"},
    {
        "kind": "interactive",
        "sessionId": "b" * 4000,
        "pid": os.getpid(),
        "name": "t2" * 500,
        "status": "idle",
    },
)


def agents_output(root: Path) -> subprocess.CompletedProcess[str]:
    env = {**ambient_env(), "CCS_FAKE_CLAUDE_DIR": str(root), "CCS_FAKE_TOOLS_DIR": str(root)}
    return subprocess.run(
        [sys.executable, str(FAKE), "agents", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_agents_listing_parses_while_a_pane_rewrites_its_record(
    tmp_path: Path, round_: int
) -> None:
    """Concurrent readers of `agents --json` while the record they list is rewritten at once."""
    del round_
    (tmp_path / "agents.json").write_text("[]", encoding="utf-8")
    listed = tmp_path / "interactive" / f"{os.getpid()}.json"
    listed.parent.mkdir()
    fake_module._publish(listed, json.dumps(RECORDS[0]))
    done = threading.Event()

    def rewrite() -> None:
        flip = 0
        while not done.is_set():
            flip ^= 1
            fake_module._publish(listed, json.dumps(RECORDS[flip]))

    writer = threading.Thread(target=rewrite)
    writer.start()
    try:
        with ThreadPoolExecutor(max_workers=READERS) as pool:
            results = list(pool.map(lambda _: agents_output(tmp_path), range(READERS * 2)))
    finally:
        done.set()
        writer.join()
    for result in results:
        assert result.returncode == 0, result.stderr
        listing = json.loads(result.stdout)
        assert len(listing) == 1
        assert listing[0]["pid"] == os.getpid()


def test_publish_leaves_no_temporary_file_and_replaces_whole(tmp_path: Path) -> None:
    target = tmp_path / "x.json"
    fake_module._publish(target, "one")
    fake_module._publish(target, b"two")
    assert target.read_bytes() == b"two"
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


def test_the_fake_writes_nothing_except_through_publish() -> None:
    """Any `write_text` / `write_bytes` outside `_publish` is a half-written window."""
    tree = ast.parse(FAKE.read_text(encoding="utf-8"))
    helper = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_publish"
    )
    inside = {id(n) for n in ast.walk(helper)}
    writes = [
        f"line {n.lineno}"
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"write_text", "write_bytes"}
        and id(n) not in inside
    ]
    assert writes == []
