"""One read-only command reads `claude agents` and `ps` once per source; nothing else is shared.

The calls are counted at the fake `claude` and at `process_tree._ps`, not timed.
"""

import inspect
import json
from collections.abc import Callable

import pytest

from agent_sessions import core, registry
from agent_sessions.claude import process_tree
from agent_sessions.crew import identity
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FakeClaude, fixture_json
from tests.test_accounts_core import agents_on, calls_of, multi

__all__ = ["multi"]  # a fixture from test_accounts_core

AGENTS = ["agents", "--json"]


@pytest.fixture
def ps_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    seen: list[tuple[str, ...]] = []
    real = process_tree._ps

    def counting(*args: str) -> str:
        seen.append(args)
        return real(*args)

    monkeypatch.setattr(process_tree, "_ps", counting)
    return seen


def _no_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def test_one_reading_gives_one_agents_call_and_one_ps_per_format(
    ctx: core.Context,
    fake_claude: FakeClaude,
    ps_calls: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_session_env(monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading()
    who = identity.caller(ctx, reads)
    listing = core.list_sessions(ctx, caller=who, reads=reads)
    assert listing.rows
    assert len(calls_of(fake_claude, AGENTS)) == 1
    assert sorted(ps_calls) == sorted(
        [("-ax", "-o", "pid=,ppid=,comm="), ("-ax", "-o", "pid=,args=")]
    )


def test_without_a_shared_reading_every_part_reads_for_itself(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_session_env(monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    who = identity.caller(ctx)
    core.list_sessions(ctx, caller=who)
    assert len(calls_of(fake_claude, AGENTS)) == 2  # the caller's read, then the listing's own


def test_a_change_between_two_unshared_reads_is_seen(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    before = {s.ref for s in core.read_sessions(ctx, include_all=False)}
    fake_claude.agents([])
    assert core.read_sessions(ctx, include_all=False) == []
    assert before  # the first reading was not empty
    fake_claude.agents(fixture_json("agents_live.json"))
    assert {s.ref for s in core.read_sessions(ctx, include_all=False)} == before


def test_each_listing_reads_the_real_state(ctx: core.Context, fake_claude: FakeClaude) -> None:
    """A listing made after a change (a stop, a start) never answers from an earlier one."""
    fake_claude.agents(fixture_json("agents_live.json"))
    first = core.list_sessions(ctx)
    fake_claude.agents([])
    assert core.list_sessions(ctx).rows == ()
    assert first.rows
    assert len(calls_of(fake_claude, AGENTS)) == 2


def test_a_reading_is_stale_by_design_and_so_is_never_a_default(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading()
    first = core.read_sessions(ctx, include_all=False, reads=reads)
    fake_claude.agents([])
    assert core.read_sessions(ctx, include_all=False, reads=reads) == first
    assert core.read_sessions(ctx, include_all=False) == []  # no reading passed: the real state


def test_a_reading_returns_copies(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading()
    first = core.read_sessions(ctx, include_all=False, reads=reads)
    first.clear()
    assert core.read_sessions(ctx, include_all=False, reads=reads)


def test_include_all_is_a_separate_reading(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    reads = registry.Reading()
    live = core.read_sessions(ctx, include_all=False, reads=reads)
    every = core.read_sessions(ctx, include_all=True, reads=reads)
    assert len(every) != len(live)
    assert len(calls_of(fake_claude, ["agents", "--json", "--all"])) == 1


def test_a_failed_read_is_shared_as_the_failure_not_as_empty(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents("this is not json")
    reads = registry.Reading()
    for _ in range(2):
        with pytest.raises(SourceUnreadableError, match="did not print JSON"):
            core.read_sessions(ctx, include_all=False, reads=reads)
    assert len(calls_of(fake_claude, AGENTS)) == 1
    listing = core.list_sessions(ctx, reads=reads)
    assert listing.sources[core.AGENTS_SOURCE].startswith("cannot read")
    assert len(calls_of(fake_claude, AGENTS)) == 1


def test_an_unreadable_process_table_is_reported_for_every_use(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    asked: list[str] = []

    def broken() -> process_tree.ProcessTable:
        asked.append("table")
        msg = "cannot read: no `ps` on PATH"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "read_process_table", broken)
    reads = registry.Reading()
    for _ in range(2):
        with pytest.raises(SourceUnreadableError):
            reads.process_table()
    assert asked == ["table"]


def test_each_account_is_read_once_with_two_accounts(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_session_env(monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    agents_on(fake_claude, [], include_all=False)
    already = len(calls_of(fake_claude, AGENTS))  # the fixture's own account checks
    reads = registry.Reading()
    who = identity.caller(multi, reads)
    core.list_sessions(multi, caller=who, reads=reads)
    mine = calls_of(fake_claude, AGENTS)[already:]
    assert sorted(str(call["config_dir"]) for call in mine) == sorted(
        {str(call["config_dir"]) for call in mine}
    )  # no account twice
    assert len(mine) == 2  # one per account, not one per part


def test_the_parts_that_change_state_take_no_reading() -> None:
    """A start, stop, resume, send, move, heal or remove has no way to be handed a stale one."""
    for name in (
        "new_session",
        "stop_session",
        "resume_session",
        "send_message",
        "move_session",
        "heal_session",
        "remove_session",
    ):
        function: Callable[..., object] | None = getattr(core, name, None)
        if function is not None:
            assert "reads" not in inspect.signature(function).parameters, name


def test_json_shape_of_a_listing_does_not_change(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    plain = core.list_sessions(ctx, now=1_700_000_000.0).as_dict()
    shared = core.list_sessions(ctx, now=1_700_000_000.0, reads=registry.Reading()).as_dict()
    assert json.dumps(plain, sort_keys=True) == json.dumps(shared, sort_keys=True)
