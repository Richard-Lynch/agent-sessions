"""The MCP tools: thin layers over core, with the guards of spec §5."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from agent_sessions import core, keepalive, sessions
from agent_sessions.config import config_path
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import FakeClaude, fixture_json
from tests.test_core_new import CONNECTED, ID, SID, record

RAW_CLAUDE_KEYS = {"raw_state", "status"}


def raw_keys(value: object) -> set[str]:
    """Every key in `value` (nested) that carries Claude's own status words."""
    if isinstance(value, dict):
        found = {k for k in value if k in RAW_CLAUDE_KEYS}
        return found.union(*(raw_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(raw_keys(v) for v in value))
    return set()


def call(tool: str, **arguments: object) -> object:
    """Call a tool; every output is also checked for Claude's raw status words."""

    async def run() -> object:
        async with Client(server) as client:
            return (await client.call_tool(tool, arguments)).data

    data = asyncio.run(run())
    assert raw_keys(data) == set(), f"{tool} exposes {raw_keys(data)}"
    return data


def refused(tool: str, **arguments: object) -> str:
    with pytest.raises(ToolError) as caught:
        call(tool, **arguments)
    return str(caught.value)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    pacing = core.Pacing(rc_wait=0.3, find_wait=0.3, poll=0.01, sleep=lambda _: None)
    for name in ("new_session", "resume_session"):
        original = getattr(core, name)

        def wrapped(
            ctx: core.Context, *args: object, _o: Callable[..., object] = original, **kwargs: object
        ) -> object:
            kwargs["pacing"] = pacing
            return _o(ctx, *args, **kwargs)

        monkeypatch.setattr(core, name, wrapped)


def test_tool_list_is_the_agent_facing_set() -> None:
    async def names() -> list[str]:
        async with Client(server) as client:
            return sorted(tool.name for tool in await client.list_tools())

    assert asyncio.run(names()) == [
        "accounts_status",
        "clear_default_override",
        "crew_inbox",
        "crew_send",
        "crew_tree",
        "heal_session",
        "keepalive_status",
        "list_sessions",
        "move_session",
        "new_session",
        "peek",
        "resume_session",
        "send_message",
        "set_default_override",
        "stop_session",
        "version",
    ]


def test_no_tool_exposes_claudes_raw_state(fake_claude: FakeClaude, home: Path) -> None:
    """`blocked` is Claude's word for an idle session waiting for a message; agents read it as
    stuck. They get cc's normalised `state` only (the raw words stay in `ccs list --json`)."""
    live = fixture_json("agents_live.json")
    assert live[0]["state"] == "blocked"  # the record the launcher misread
    fake_claude.agents(live)
    fake_claude.agents(live, include_all=True)
    fake_claude.logs(ID, "idle\n")
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    for include_all in (False, True):
        listing = call("list_sessions", include_all=include_all)
        assert isinstance(listing, dict)
        sessions = listing["sessions"]
        assert isinstance(sessions, list)
        assert sessions, "the fixture lists sessions"
        demo = next(s for s in sessions if isinstance(s, dict) and s.get("id") == ID)
        assert demo["state"] == "idle"
    call("peek", session="demo")
    call("keepalive_status")
    # And the CLI's JSON keeps them, for debugging.
    full = core.list_sessions(core.Context.load(home)).as_dict()
    rows = full["sessions"]
    assert isinstance(rows, list)
    assert {"raw_state", "status"} <= set(rows[0])


def test_list_sessions_docstring_explains_each_state() -> None:
    async def doc() -> str:
        async with Client(server) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            return tools["list_sessions"].description or ""

    text = asyncio.run(doc())
    for state in core.State:
        assert f"`{state.value}`" in text, state
    assert "waiting for its next message" in text


def test_new_session_returns_the_link_and_never_attaches(
    fake_claude: FakeClaude, tmp_path: Path, fast: None, home: Path
) -> None:
    del fast
    work = tmp_path / "work"
    work.mkdir()
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.agents([])
    fake_claude.agents([record("t1", cwd=str(work))], include_all=True)
    fake_claude.logs(
        ID, "/remote-control is active https://claude.ai/code/session_0000000000000000\n"
    )
    # An untrusted directory without trust=true is refused before claude runs.
    assert "isn't a trusted folder" in refused("new_session", directory=str(work), name="t1")
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())
    data = call("new_session", directory=str(work), name="t1", trust=True, permission="plan")
    assert isinstance(data, dict)
    assert data["outcome"] == "RC connected"
    assert data["phone_link"] == "https://claude.ai/code/session_0000000000000000"
    assert data["id"] == ID
    bg = next(a for a in fake_claude.argvs() if a[0] == "--bg")
    assert bg[bg.index("--permission-mode") + 1] == "plan"
    assert core.started_by_cc(
        core.Context.load(home).paths, core.parse_agents(json.dumps([record("t1")]))[0]
    )


def test_stop_session_guards(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text(
        '[[keepalive]]\nkey = "launcher"\nname = "demo"\npermission = "settings"\n'
    )
    ctx = core.Context.load(home)
    sessions = core.read_sessions(ctx, include_all=False)
    keepalive.bind(ctx.paths, "launcher", core.resolve("demo", sessions))
    assert "is the keepalive session 'launcher'; MCP never stops it" in refused(
        "stop_session", session="demo"
    )
    assert "busy-one was not started by cc; MCP only stops sessions cc started" in refused(
        "stop_session", session="busy-one"
    )
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    core._record_started(ctx.paths, core.resolve("busy-one", sessions))
    data = call("stop_session", session="busy-one")
    assert data == {
        "id": "0b0b0b0b",
        "session_id": "00000000-0000-4000-8000-00000000000b",
        "name": "busy-one",
        "backend": "bg",
        "stopped": True,
    }
    assert ["stop", "0b0b0b0b"] in fake_claude.argvs()
    assert "no session named 'nothing'" in refused("stop_session", session="nothing")


def test_managed_reads_sessions_json_migrating_started_json(home: Path) -> None:
    ctx_paths = core.Paths.build(home, core.Config())
    session = core.parse_agents(json.dumps([record("t1")]))[0]
    assert not core.started_by_cc(ctx_paths, session)
    ctx_paths.started_file.parent.mkdir(parents=True)
    ctx_paths.started_file.write_text("{bad")
    assert not core.started_by_cc(ctx_paths, session)  # unreadable: counts nothing
    assert not ctx_paths.sessions_file.exists()
    ctx_paths.started_file.write_text(json.dumps([3, {"id": "zzzzzzzz"}, {"session_id": SID}]))
    assert core.started_by_cc(ctx_paths, session)
    assert core.sessions.read(ctx_paths)[SID].backend == "bg"  # migrated once, then read
    ctx_paths.sessions_file.write_text("[]")
    assert not core.started_by_cc(ctx_paths, session)


@pytest.mark.usefixtures("trusted_tmp")
def test_resume_session_is_bare_and_detached(
    fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    stopped = record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    fake_claude.agents([record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    data = call("resume_session", session="t1")
    assert isinstance(data, dict)
    assert data["outcome"] == "RC pending"
    assert [a for a in fake_claude.argvs() if a[0] == "--bg"] == [["--bg", "--resume", SID]]


def test_heal_session_and_keepalive_status(
    fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = core.heal_session
    quick = core.Pacing(poll=0.01, sleep=lambda _: None)
    monkeypatch.setattr(
        core,
        "heal_session",
        lambda ctx, ref, *, wait=0.2, pacing=quick: original(ctx, ref, wait=0.2, pacing=quick),
    )
    fake_claude.agents(fixture_json("agents_live.json"))
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text(
        '[[keepalive]]\nkey = "launcher"\nname = "demo"\npermission = "settings"\n'
    )
    ctx = core.Context.load(home)
    assert call("keepalive_status") == {
        "entries": [{"key": "launcher", "name": "demo", "bound_to": None, "paused": False}]
    }
    keepalive.bind(
        ctx.paths, "launcher", core.resolve("demo", core.read_sessions(ctx, include_all=False))
    )
    keepalive.set_paused(ctx.paths, "launcher", paused=True)
    status = call("keepalive_status")
    assert isinstance(status, dict)
    assert status["entries"][0]["bound_to"] == ID  # pyrefly: ignore[index-error] our own dict
    assert status["entries"][0]["paused"] is True  # pyrefly: ignore[index-error] our own dict
    assert "no heartbeat followed" in refused(
        "heal_session", session="demo"
    ) or "cannot verify" in refused("heal_session", session="demo")


def test_core_errors_reach_the_agent_with_their_reason(fake_claude: FakeClaude) -> None:
    fake_claude.set("agents_cmd", rc=1, stderr="daemon says no")
    assert "daemon says no" in refused("list_sessions")
    assert "exited 1" in refused("peek", session="demo")


def test_mcp_install_registers_the_absolute_ccs_path(
    fake_claude: FakeClaude, home: Path, tmp_path: Path
) -> None:
    ctx = core.Context.load(home)
    with pytest.raises(core.CcError, match="cannot find `ccs` on PATH"):
        core.mcp_install(ctx)
    ccs = fake_claude.bin_dir / "ccs"
    ccs.write_text("#!/bin/sh\n")
    ccs.chmod(0o755)
    command = core.mcp_install(ctx)
    assert command == ["claude", "mcp", "add", "-s", "user", "cc", "--", str(ccs.resolve()), "mcp"]
    assert fake_claude.argvs()[-1] == [
        "mcp",
        "add",
        "-s",
        "user",
        "cc",
        "--",
        str(ccs.resolve()),
        "mcp",
    ]
    del tmp_path


def test_send_message_labels_session_caller(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    row = core.read_sessions(ctx, include_all=False)[0]
    sessions.update(
        ctx.paths, row.session_id, lambda _: sessions.Record(backend="bg", dir="/work", name="name")
    )
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(
        identity, "caller", lambda: identity.Caller(row.session_id, "session", "env")
    )
    labels: list[str] = []

    def capture(ctx: core.Context, session: str, request: core.SendRequest) -> core.SendResult:
        labels.append(request.label)
        msg = "captured"
        raise CcError(msg)

    monkeypatch.setattr(core, "send_message", capture)
    assert "captured" in refused("send_message", session="target", text="hello")
    assert labels == ["name"]


def test_crew_inbox_id_parameter(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    row = core.read_sessions(ctx, include_all=False)[0]
    sessions.update(
        ctx.paths, row.session_id, lambda _: sessions.Record(backend="bg", dir="/work", name="name")
    )
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(
        identity, "caller", lambda: identity.Caller(row.session_id, "session", "env")
    )
    with keepalive.crew_events_lock(ctx.paths):
        for key in ("12345678-aaaa", "87654321-bbbb"):
            mailbox._write(
                ctx,
                row.session_id,
                {
                    "kind": "message",
                    "id": key,
                    "at": "2026-01-01T00:00:00+00:00",
                    "from": "cli",
                    "from_name": "cli",
                    "to": row.session_id,
                    "body": key,
                },
            )
    messages = mailbox._messages(ctx, row.session_id)
    result = call("crew_inbox", id="12345678")
    assert result == {"messages": [messages[0]]}
    remaining = call("crew_inbox")
    assert remaining == {"messages": [messages[1]]}
