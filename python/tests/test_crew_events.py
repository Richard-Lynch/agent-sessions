"""Crew audit events are private, durable lines and failures are reported."""

import json
import stat

import pytest

from agent_sessions import core
from agent_sessions.crew import events
from agent_sessions.errors import CcError


def test_append_private_json_lines(ctx: core.Context) -> None:
    events.append(ctx.paths, {"kind": "spawn", "ok": True})
    events.append(ctx.paths, {"kind": "spawn", "ok": False, "error": "refused"})
    directory = ctx.paths.state_dir / "crew"
    path = directory / "events.jsonl"
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        {"kind": "spawn", "ok": True},
        {"kind": "spawn", "ok": False, "error": "refused"},
    ]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / "events.lock").stat().st_mode) == 0o600


def test_append_refuses_unwritable_path(ctx: core.Context) -> None:
    directory = ctx.paths.state_dir / "crew"
    directory.mkdir(parents=True)
    (directory / "events.jsonl").mkdir()
    with pytest.raises(CcError, match="cannot write crew audit"):
        events.append(ctx.paths, {"kind": "spawn", "ok": False})


@pytest.mark.parametrize("contents", [b"{broken}\n", b"[]\n", b"{}", b"\xff\n"])
def test_append_refuses_corrupt_history(ctx: core.Context, contents: bytes) -> None:
    directory = ctx.paths.state_dir / "crew"
    directory.mkdir(parents=True)
    path = directory / "events.jsonl"
    path.write_bytes(contents)
    with pytest.raises(CcError, match="cannot read crew audit"):
        events.append(ctx.paths, {"kind": "spawn", "ok": False})
    assert path.read_bytes() == contents
