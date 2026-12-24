"""A `crew_wait` follows a session that moved to another conversation (`/clear`, a move).

The fake claude lists a background job under a new conversation while its id stays, as Claude Code
does: https://github.com/Richard-Lynch/agent-sessions/issues/195. These behaviours are what the
wait did before its reads were made write-free, so each is compared with that.
"""

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from fastmcp import Context as MCPContext

from agent_sessions import core, mcp_server, sessions
from agent_sessions.crew import identity, results
from tests.conftest import FakeClaude
from tests.test_follow import CLEARED, JOB, JOB_UUID, job, keep, record


async def _no_progress(current: float, total: float) -> None:
    pass


def _moved(fake_claude: FakeClaude, uuid: str, **fields: object) -> None:
    listing = [{**job(uuid), **fields}]
    fake_claude.agents(listing)
    fake_claude.agents(listing, include_all=True)


def _wait(ctx: core.Context, ref: str, timeout: int = 2) -> dict[str, object]:
    who = identity.Caller(None, "cli", "env")
    request = results.WaitRequest("session", ref, "idle", "any", timeout)
    return asyncio.run(results.wait(ctx, who, request, _no_progress))


@pytest.mark.parametrize("ref", ["b1", JOB])
def test_a_target_that_moved_is_reached_by_name_and_job_alias(
    ctx: core.Context, fake_claude: FakeClaude, ref: str
) -> None:
    keep(ctx, JOB_UUID, record())
    _moved(fake_claude, CLEARED)
    answer = _wait(ctx, ref)
    assert answer["outcome"] == "satisfied"
    (row,) = answer["results"]  # type: ignore[misc] # a list of one row
    assert (row["session"], row["state"]) == (CLEARED, "idle")


def test_the_old_id_of_a_moved_target_is_no_worse_than_before(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    # As before: the old conversation's id names the old conversation, which is not running.
    keep(ctx, JOB_UUID, record())
    _moved(fake_claude, CLEARED)
    answer = _wait(ctx, JOB_UUID)
    (row,) = answer["results"]  # type: ignore[misc] # a list of one row
    assert (row["session"], row["state"]) == (JOB_UUID, "stopped")


def test_an_id_a_name_and_a_job_alias_share_one_read_allowance(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep(ctx, JOB_UUID, record())
    _moved(fake_claude, JOB_UUID)
    keys: set[str] = set()
    reserve = results._reserve

    def spy(key: str) -> bool:
        keys.add(key)
        return reserve(key)

    monkeypatch.setattr(results, "_reserve", spy)
    for ref in (JOB_UUID, "b1", JOB):
        assert _wait(ctx, ref)["outcome"] == "satisfied"
    assert keys - {results.WRITES_KEY, f"{results.CALLER_KEY}:cli"} == {JOB_UUID}


def test_a_target_that_moves_during_the_wait_is_followed(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep(ctx, JOB_UUID, record())
    _moved(fake_claude, JOB_UUID, status="busy")
    real_sleep = asyncio.sleep
    slept = []

    async def sleep(seconds: float) -> None:
        if not slept:  # the job's conversation changes and it goes idle, between two polls
            _moved(fake_claude, CLEARED, status="idle")
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    answer = _wait(ctx, "b1", timeout=30)
    assert answer["outcome"] == "satisfied"
    assert CLEARED in sessions.read(ctx.paths)  # the record followed, as it does for any command


def test_a_caller_that_used_clear_can_still_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep(ctx, JOB_UUID, record())
    _moved(fake_claude, CLEARED, pid=os.getppid(), status="idle")
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    mcp_context = AsyncMock(spec=MCPContext)
    answer = asyncio.run(
        mcp_server.crew_wait(kind="session", id="", ctx=mcp_context, until="idle", timeout_s=2)
    )
    assert isinstance(answer, dict)
    assert answer["outcome"] == "satisfied"
