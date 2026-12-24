"""One read-only command reads `claude agents` and `ps` once per source; nothing else is shared.

The calls are counted at the fake `claude` and at `process_tree._ps`, not timed.
"""

from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, mcp_server, registry, sessions
from agent_sessions.claude import process_tree
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude, fixture_json
from tests.test_accounts_core import agents_on, multi
from tests.test_core_new import FAST, record
from tests.test_crew import record as crew_record
from tests.test_move import agents, live_bg, managed
from tests.test_tmux_backend import PACE, UUID

pytestmark = pytest.mark.usefixtures("trusted_tmp")
__all__ = ["agents", "multi"]  # fixtures from test_accounts_core and test_tmux_backend


@pytest.fixture
def ps_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    seen: list[tuple[str, ...]] = []
    real = process_tree._ps

    def counting(*args: str) -> str:
        seen.append(args)
        return real(*args)

    monkeypatch.setattr(process_tree, "_ps", counting)
    return seen


def agents_reads(fake: FakeClaude) -> int:
    """The `claude agents` calls the fake saw, plain or `--all`."""
    return len([argv for argv in fake.argvs() if argv[:1] == ["agents"]])


def as_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def as_managed_session(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    """`ccs` run by a managed live session: its record, its uuid in the environment, its pid."""
    live = core.read_sessions(ctx, include_all=False)[0]
    sessions.update(ctx.paths, live.session_id, lambda _: crew_record(None))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", live.session_id)
    monkeypatch.setattr(identity.os, "getppid", lambda: live.pid)


def run_ls(ctx: core.Context, monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr(core.Context, "load", lambda *_, **__: ctx)
    result = CliRunner().invoke(cli.app, ["ls", "--json", *args])
    assert result.exit_code in (0, 2), result.output  # 2: a source is not ok, as ever


@pytest.mark.parametrize("managed", [False, True], ids=["terminal", "managed-session"])
@pytest.mark.parametrize("flag", [[], ["--all"]], ids=["plain", "all"])
def test_ls_runs_claude_agents_once_per_account(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    flag: list[str],
    *,
    managed: bool,
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    if managed:
        as_managed_session(ctx, monkeypatch)
    else:
        as_terminal(monkeypatch)
    before = agents_reads(fake_claude)
    run_ls(ctx, monkeypatch, *flag)
    assert agents_reads(fake_claude) - before == 1


def test_ls_with_two_accounts_runs_claude_agents_once_for_each(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    agents_on(fake_claude, [], include_all=False)
    as_terminal(monkeypatch)
    before = agents_reads(fake_claude)
    run_ls(multi, monkeypatch)
    assert agents_reads(fake_claude) - before == 2


def test_each_ps_format_is_read_once(
    ctx: core.Context,
    fake_claude: FakeClaude,
    ps_calls: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two formats cannot be one call (macOS cuts a middle `comm=` to 16 characters)."""
    as_terminal(monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    run_ls(ctx, monkeypatch)
    assert sorted(ps_calls) == [("-ax", "-o", "pid=,args="), ("-ax", "-o", "pid=,ppid=,comm=")]


def test_a_reading_is_for_one_mode(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading(include_all=False)
    with pytest.raises(ValueError, match="include_all"):
        core.read_sessions(ctx, include_all=True, reads=reads)
    assert agents_reads(fake_claude) == 0
    plain = core.read_sessions(ctx, include_all=False, reads=reads)
    assert core.read_sessions(ctx, include_all=True, reads=reads, live_only=True) == [
        s for s in plain if s.live
    ]
    assert agents_reads(fake_claude) == 1


def test_a_shared_reading_reconciles_moved_conversations_once(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's part follows with the list as read; the listing never follows it again."""
    as_terminal(monkeypatch)
    seen: list[list[str]] = []
    monkeypatch.setattr(
        core.Context, "follow", lambda _self, found: seen.append([s.ref for s in found])
    )
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading(include_all=False)
    who = identity.caller(ctx, reads)
    assert len(seen) == 1
    as_read = seen[0]
    assert as_read
    # The conversation moves on, and someone else follows it; this command must not follow it back.
    fake_claude.agents([])
    core.list_sessions(ctx, caller=who, reads=reads)
    assert seen == [as_read]
    assert agents_reads(fake_claude) == 1
    core.list_sessions(ctx, caller=who)  # a listing with no reading reads and follows for itself
    assert len(seen) == 2
    assert seen[1] == []


def test_a_failed_read_is_shared_as_the_failure_not_as_empty(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents("this is not json")
    reads = registry.Reading(include_all=False)
    for _ in range(2):
        with pytest.raises(SourceUnreadableError, match="did not print JSON"):
            core.read_sessions(ctx, include_all=False, reads=reads)
    assert agents_reads(fake_claude) == 1
    listing = core.list_sessions(ctx, reads=reads)
    assert listing.sources[core.AGENTS_SOURCE].startswith("cannot read")
    assert agents_reads(fake_claude) == 1


def test_an_unreadable_process_table_is_reported_for_every_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def broken() -> process_tree.ProcessTable:
        asked.append("table")
        msg = "cannot read: no `ps` on PATH"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "read_process_table", broken)
    reads = registry.Reading(include_all=False)
    for _ in range(2):
        with pytest.raises(SourceUnreadableError):
            reads.process_table()
    assert asked == ["table"]


def test_a_reading_returns_copies(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    reads = registry.Reading(include_all=False)
    first = core.read_sessions(ctx, include_all=False, reads=reads)
    first.clear()
    assert core.read_sessions(ctx, include_all=False, reads=reads)


# --- what the approvals check decides: showing a list only ---------------------------------------


def test_the_approvals_commands_never_receive_a_reading(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`crew_pending` (MCP and CLI), approving and denying read the real state themselves."""
    made: list[object] = []
    handed: list[object] = []
    real_init = registry.Reading.__init__
    real_validate = mailbox.validate_caller

    def counting_init(self: registry.Reading, *, include_all: bool) -> None:
        made.append(self)
        real_init(self, include_all=include_all)

    def watching(
        c: core.Context,
        records: dict[str, sessions.Record],
        who: identity.Caller,
        reads: registry.Reading | None = None,
    ) -> None:
        handed.append(reads)
        real_validate(c, records, who, reads)

    monkeypatch.setattr(registry.Reading, "__init__", counting_init)
    monkeypatch.setattr(mailbox, "validate_caller", watching)
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    as_managed_session(ctx, monkeypatch)
    who = identity.caller(ctx)
    monkeypatch.setattr(core.Context, "load", lambda *_, **__: ctx)
    monkeypatch.setattr(identity, "caller", lambda *_: who)
    assert mcp_server.crew_pending() == []
    result = CliRunner().invoke(cli.app, ["crew", "pending", "--json"])
    assert result.exit_code == 0, result.output
    for tool in (mcp_server.crew_approve, mcp_server.crew_deny):
        with pytest.raises(ToolError):
            tool("no-such-request")
    assert made == []
    assert handed
    assert all(item is None for item in handed)


def test_the_listing_hands_its_own_reading_to_the_approvals_check(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a listing (display) shares: that is the one place a reading reaches the check."""
    handed: list[object] = []
    real_validate = mailbox.validate_caller

    def watching(
        c: core.Context,
        records: dict[str, sessions.Record],
        who: identity.Caller,
        reads: registry.Reading | None = None,
    ) -> None:
        handed.append(reads)
        real_validate(c, records, who, reads)

    monkeypatch.setattr(mailbox, "validate_caller", watching)
    fake_claude.agents(fixture_json("agents_live.json"))
    as_managed_session(ctx, monkeypatch)
    core.list_sessions(ctx, caller=identity.caller(ctx))
    assert handed
    assert all(isinstance(item, registry.Reading) for item in handed)


# --- commands that change a session read the real state again, and act on it ---------------------


def changing_source(
    fake: FakeClaude, first: list[dict[str, object]], then: list[dict[str, object]]
) -> None:
    """`claude agents` answers `first` once, then `then`, plain or `--all`."""
    for include_all in (False, True):
        fake.agents(first, include_all=include_all, call=1)
        fake.agents(then, include_all=include_all)


def test_stop_reads_again_under_its_lock_and_stops_nothing_that_is_gone(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """A stop that reused its first reading would still see the session running and stop it."""
    live = fixture_json("agents_live.json")
    changing_source(fake_claude, live, [r for r in live if r.get("id") != "0a0a0a0a"])
    core.stop_session(ctx, "demo", pacing=FAST)
    assert agents_reads(fake_claude) >= 2
    assert ["stop", "0a0a0a0a"] not in fake_claude.argvs()


def test_resume_reads_again_and_attaches_to_a_session_that_is_running_now(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    live = fixture_json("agents_live.json")
    ended = [
        {k: v for k, v in r.items() if k not in ("pid", "status", "waitingFor")}
        if r.get("id") == "0b0b0b0b"
        else r
        for r in live
    ]
    changing_source(fake_claude, ended, live)
    result = core.resume_session(ctx, "busy-one", detach=False, pacing=FAST)
    assert agents_reads(fake_claude) >= 2
    assert result.outcome == "already running"
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())


def test_move_reads_again_and_refuses_a_session_that_is_mid_turn_now(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    idle = record("t1", sessionId=UUID, cwd=str(agents))
    busy = record("t1", sessionId=UUID, cwd=str(agents), status="busy", state="working")
    changing_source(fake_claude, [idle], [busy])
    with pytest.raises(CcError, match="mid-turn"):
        core.move_session(ctx, "t1", "tmux", pacing=PACE)
    assert agents_reads(fake_claude) >= 2
    assert not any(argv[0] == "stop" for argv in fake_claude.argvs())
