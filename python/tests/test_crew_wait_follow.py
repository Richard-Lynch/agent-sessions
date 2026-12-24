"""A `crew_wait` after the caller used `/clear`: the same answers as before reads were write-free.

The fake claude lists a background job under a new conversation while its id stays, as Claude Code
does: https://github.com/Richard-Lynch/agent-sessions/issues/195. The caller is that job, so the
wait's one listing (the one that finds the caller) is what follows the move. A target that moves
to another conversation during a wait is not followed, as before.
"""

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from fastmcp import Context as MCPContext
from fastmcp.exceptions import ToolError

from agent_sessions import core, mcp_server, sessions
from agent_sessions.crew import results
from tests.conftest import FakeClaude
from tests.test_follow import CLEARED, JOB, JOB_UUID, job, keep, record


def _cleared_caller(ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch):
    keep(ctx, JOB_UUID, record())
    listing = [{**job(CLEARED), "pid": os.getppid(), "status": "idle"}]
    fake_claude.agents(listing)
    fake_claude.agents(listing, include_all=True)
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)


def _wait(ref: str) -> dict[str, object]:
    answer = asyncio.run(
        mcp_server.crew_wait(
            kind="session", id=ref, ctx=AsyncMock(spec=MCPContext), until="idle", timeout_s=2
        )
    )
    assert isinstance(answer, dict)
    return answer


@pytest.mark.parametrize("ref", ["", JOB])
def test_a_caller_that_used_clear_waits_on_itself_by_default_and_by_job_alias(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    _cleared_caller(ctx, fake_claude, monkeypatch)
    answer = _wait(ref)
    assert answer["outcome"] == "satisfied"
    (row,) = answer["results"]  # type: ignore[misc] # a list of one row
    assert (row["session"], row["state"]) == (CLEARED, "idle")
    assert CLEARED in sessions.read(ctx.paths)  # the record followed the move


def test_the_old_id_of_a_moved_caller_no_longer_names_it(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As before: after `/clear` the old conversation's uuid is not the caller's.
    _cleared_caller(ctx, fake_claude, monkeypatch)
    with pytest.raises(ToolError, match="outside your lineage"):
        _wait(JOB_UUID)


def test_a_name_both_records_carry_is_refused_as_ambiguous_and_says_what_to_do(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cleared_caller(ctx, fake_claude, monkeypatch)
    with pytest.raises(ToolError, match="does not identify one managed session; use its uuid"):
        _wait("b1")


def test_an_id_a_name_and_a_job_alias_share_one_read_allowance(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep(ctx, JOB_UUID, record())
    listing = [job(JOB_UUID)]
    fake_claude.agents(listing)
    fake_claude.agents(listing, include_all=True)
    keys: set[str] = set()
    reserve = results._reserve

    def spy(key: str) -> bool:
        keys.add(key)
        return reserve(key)

    monkeypatch.setattr(results, "_reserve", spy)
    who = results.identity.Caller(None, "cli", "env")
    for ref in (JOB_UUID, "b1", JOB):
        request = results.WaitRequest("session", ref, "idle", "any", 2)
        assert asyncio.run(results.wait(ctx, who, request, _no_progress))["outcome"] == "satisfied"
    assert keys - {results.WRITES_KEY, results.CALLER_KEY, f"{results.CALLER_KEY}:cli"} == {
        JOB_UUID
    }


async def _no_progress(current: float, total: float) -> None:
    pass
