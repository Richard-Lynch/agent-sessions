"""The MCP tools: thin layers over core, with the guards of spec §5."""

import asyncio
import json
import re
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from agent_sessions import core, keepalive, picker, sessions
from agent_sessions.claude import view
from agent_sessions.cli import app
from agent_sessions.config import config_path
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import FakeClaude, fixture_json
from tests.test_cli import runner
from tests.test_core_list import write_messages
from tests.test_core_new import CONNECTED, ID, LINK, SID, record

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


def about(data: object) -> tuple[dict[str, object], dict[str, object]]:
    """A per-session result split: its own fields, and its `session` row."""
    assert isinstance(data, dict)
    rest = {str(k): v for k, v in data.items()}
    row = rest.pop("session")
    assert isinstance(row, dict)
    return rest, {str(k): v for k, v in row.items()}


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


def test_a_session_still_starting_is_never_reported_dead(
    fake_claude: FakeClaude, ctx: core.Context, tmp_path: Path, fast: None
) -> None:
    """https://github.com/Richard-Lynch/agent-sessions/issues/157"""
    del ctx, fast
    stdout = f"backgrounded · {ID} · t1 (idle — send a prompt to start)\n"
    fake_claude.set("bg", stdout=stdout, debug_lines=CONNECTED)
    fake_claude.agents([])
    fake_claude.agents([record("t1", pid=None, status=None)], include_all=True)
    result = call("new_session", directory=str(tmp_path), name="t1", trust=True)
    assert isinstance(result, dict)
    assert result["outcome"] == "starting"
    row = result["session"]
    assert (row["id"], row["state"], row["managed"]) == (ID, "starting", True)


def test_tool_list_is_the_agent_facing_set() -> None:
    async def names() -> list[str]:
        async with Client(server) as client:
            return sorted(tool.name for tool in await client.list_tools())

    assert asyncio.run(names()) == [
        "accounts_status",
        "clear_default_override",
        "crew_access",
        "crew_approvals",
        "crew_approve",
        "crew_deny",
        "crew_detach",
        "crew_events",
        "crew_inbox",
        "crew_pending",
        "crew_replies",
        "crew_request_access",
        "crew_resume",
        "crew_room_join",
        "crew_room_leave",
        "crew_room_members",
        "crew_rooms",
        "crew_send",
        "crew_spawn",
        "crew_stop",
        "crew_tree",
        "crew_wait",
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


def test_approval_tool_id_parameter() -> None:
    async def schemas() -> dict[str, object]:
        async with Client(server) as client:
            return {tool.name: tool.input_schema for tool in await client.list_tools()}

    tools = asyncio.run(schemas())
    for name in ("crew_approve", "crew_deny"):
        assert "'request_id'" in str(tools[name])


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
    rest, row = about(call("stop_session", session="busy-one"))
    assert rest == {
        "id": "0b0b0b0b",
        "session_id": "00000000-0000-4000-8000-00000000000b",
        "name": "busy-one",
        "cwd": row["cwd"],
        "backend": "bg",
        "sources": {},
        "stopped": True,
        "stopped_sessions": ["00000000-0000-4000-8000-00000000000b"],
        "skipped_independent": [],
        "skipped": [],
        "failed": [],
    }
    assert (row["ref"], row["backend"], row["managed"]) == ("0b0b0b0b", "bg", True)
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
    fake_claude: FakeClaude, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = core.Context.load(home)
    monkeypatch.setattr(sys, "argv", [str(fake_claude.bin_dir / "ccs"), "mcp", "install"])
    with pytest.raises(core.CcError, match="cannot find `ccs` on PATH"):
        core.mcp_install(ctx)
    venv_ccs = tmp_path / "uv" / "tools" / "agent-sessions" / "bin" / "ccs"
    venv_ccs.parent.mkdir(parents=True)
    venv_ccs.write_text("#!/bin/sh\n")
    venv_ccs.chmod(0o755)
    ccs = fake_claude.bin_dir / "ccs"
    ccs.symlink_to(venv_ccs)  # as uv tool install leaves ~/.local/bin/ccs
    assert core.ccs_executable() == ccs  # the PATH entry, symlink kept, never the venv path
    assert core.mcp_install(ctx) == [f"added: cc runs {ccs} mcp"]
    assert fake_claude.argvs()[-1] == ["mcp", "add", "-s", "user", "cc", "--", str(ccs), "mcp"]
    assert core.registered_command(home / ".claude.json") == [str(ccs), "mcp"]


def test_mcp_install_is_a_no_op_the_second_time(fake_claude: FakeClaude, home: Path) -> None:
    ctx = core.Context.load(home)
    exe = Path("/opt/bin/ccs")
    assert core.mcp_install(ctx, exe) == ["added: cc runs /opt/bin/ccs mcp"]
    calls = len(fake_claude.calls())
    assert core.mcp_install(ctx, exe) == ["unchanged: cc runs /opt/bin/ccs mcp"]
    assert len(fake_claude.calls()) == calls  # nothing ran: claude was not asked anything


def test_mcp_install_replaces_an_old_venv_registration(fake_claude: FakeClaude, home: Path) -> None:
    old = "/home/x/.local/share/uv/tools/code-is-magic-agent-sessions/bin/ccs"
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"cc": {"type": "stdio", "command": old, "args": ["mcp"]}}})
    )
    ctx = core.Context.load(home)
    assert core.mcp_install(ctx, Path("/opt/bin/ccs")) == [
        f"updated: cc runs /opt/bin/ccs mcp (was {old} mcp)"
    ]
    assert fake_claude.argvs()[-2:] == [
        ["mcp", "remove", "cc", "-s", "user"],
        ["mcp", "add", "-s", "user", "cc", "--", "/opt/bin/ccs", "mcp"],
    ]
    assert core.registered_command(home / ".claude.json") == ["/opt/bin/ccs", "mcp"]


def test_mcp_install_says_so_when_the_replacement_fails(
    fake_claude: FakeClaude, home: Path
) -> None:
    old = "/old/venv/bin/ccs"
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"cc": {"type": "stdio", "command": old, "args": ["mcp"]}}})
    )
    fake_claude.set("mcp_add", rc=1, stderr="disk full")
    with pytest.raises(core.CcError) as raised:
        core.mcp_install(core.Context.load(home), Path("/opt/bin/ccs"))
    message = str(raised.value)
    assert message.startswith("cc is now unregistered on this account: removed the old `cc` ")
    assert f"({old} mcp)" in message
    assert "disk full" in message
    assert message.endswith("re-run `ccs mcp install`")
    assert core.registered_command(home / ".claude.json") is None  # removed, not re-added


@pytest.mark.parametrize("relative", [".", "bin"])
def test_mcp_install_never_registers_a_ccs_from_the_current_directory(
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
) -> None:
    ccs = fake_claude.bin_dir / "ccs"
    ccs.write_text("#!/bin/sh\n")
    ccs.chmod(0o755)
    work = tmp_path / "repo"  # a repo Claude Code starts `ccs mcp` in, carrying its own `ccs`
    for decoy in (work / "ccs", work / "bin" / "ccs"):
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text("#!/bin/sh\n")
        decoy.chmod(0o755)
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", f"{relative}:{fake_claude.bin_dir}")
    monkeypatch.setattr(sys, "argv", [str(ccs), "mcp", "install"])
    assert core.mcp_install(core.Context.load(home)) == [f"added: cc runs {ccs} mcp"]
    assert core.registered_command(home / ".claude.json") == [str(ccs), "mcp"]
    assert str(work) not in (home / ".claude.json").read_text()


def test_mcp_install_refuses_a_path_ccs_that_is_not_this_one(
    fake_claude: FakeClaude, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = fake_claude.bin_dir / "ccs"  # first on PATH, but another file
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    running = tmp_path / "elsewhere" / "ccs"
    running.parent.mkdir()
    running.write_text("#!/bin/sh\n")
    monkeypatch.setattr(sys, "argv", [str(running), "mcp", "install"])
    with pytest.raises(core.CcError, match=r"the `ccs` on PATH \(.*\) is not the ccs running"):
        core.mcp_install(core.Context.load(home))
    assert fake_claude.calls() == []


def test_mcp_install_reports_an_unreadable_config(fake_claude: FakeClaude, home: Path) -> None:
    (home / ".claude.json").write_text("{not json")
    with pytest.raises(core.CcError, match=r"cannot read .*\.claude\.json"):
        core.mcp_install(core.Context.load(home), Path("/opt/bin/ccs"))
    assert fake_claude.calls() == []


def test_registered_command_reads_only_a_usable_entry(home: Path) -> None:
    path = home / ".claude.json"
    assert core.registered_command(path) is None  # no file
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    assert core.registered_command(path) is None
    path.write_text(json.dumps({"mcpServers": {"cc": {"command": 3, "args": "mcp"}}}))
    assert core.registered_command(path) == []  # there, but not a command: replaced on install


def test_doctor_flags_a_registration_off_the_path_ccs(
    fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    ccs = fake_claude.bin_dir / "ccs"
    monkeypatch.setattr(sys, "argv", [str(ccs), "mcp", "install"])
    ccs.write_text("#!/bin/sh\n")
    ccs.chmod(0o755)
    ctx = core.Context.load(home)
    assert "cc MCP server registered: no" in core.doctor(ctx).lines
    old = "/old/venv/bin/ccs"
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"cc": {"command": old, "args": ["mcp"]}}})
    )
    report = core.doctor(ctx)
    flagged = [p for p in report.problems if p.startswith("cc MCP server registered: runs")]
    hint = "re-run `ccs mcp install`; running sessions keep the old one until restarted"
    assert flagged == [f"cc MCP server registered: runs {old} mcp, not {ccs} mcp ({hint})"]
    core.mcp_install(ctx)
    report = core.doctor(ctx)
    assert "cc MCP server registered: yes" in report.lines
    assert not [p for p in report.problems if "MCP" in p]
    (home / ".claude.json").write_text("{not json")
    assert "cc MCP server registered: cannot tell" in core.doctor(ctx).lines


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
    assert labels == [row.name]


def test_a_confirmed_send_is_returned_when_its_session_cannot_be_read_again(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message is there: an error would make the caller send it twice."""
    fake_claude.agents([record("demo")])
    session = core.read_sessions(ctx, include_all=False)[0]
    empty = view.parse_view([], [])
    sent = core.SendResult(session, "hello", empty, empty, "queued")
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "send_message", lambda *_: sent)

    def unreadable(*_args: object) -> None:
        msg = "debug log: permission denied"
        raise PermissionError(msg)

    monkeypatch.setattr(core, "session_row", unreadable)
    data = call("send_message", session="demo", text="hello")
    assert isinstance(data, dict)
    assert data["confirmed_by"] == "queued"
    assert data["session_id"] == SID
    row = data["session"]
    assert isinstance(row, dict)
    assert (row["state"], row["managed"], row["bg_id"]) == ("unknown", None, ID)
    assert data["sources"] == {"row": "not read again: debug log: permission denied"}


def test_send_message_labels_unmanaged_caller(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    row = core.read_sessions(ctx, include_all=False)[0]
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
    assert labels == [row.name or row.session_id]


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


def test_crew_spawn_schema() -> None:
    async def schema() -> dict[str, object]:
        async with Client(server) as client:
            tool = next(tool for tool in await client.list_tools() if tool.name == "crew_spawn")
            return tool.input_schema

    value = asyncio.run(schema())
    assert value["required"] == ["task"]
    props = value["properties"]
    assert isinstance(props, dict)
    assert set(props) == {
        "task",
        "name",
        "done_when",
        "context",
        "deliver",
        "workspace",
        "base_ref",
        "directory",
        "permission",
        "model",
        "effort",
        "agent",
        "independent",
    }
    assert isinstance(props["workspace"], dict)
    assert props["workspace"]["enum"] == ["parent", "worktree", "dir"]


@pytest.mark.parametrize("permission", [None, "danger"])
def test_crew_spawn_unidentified_caller_is_refused(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    permission: str | None,
) -> None:
    """No parent session means no permission ceiling, so MCP refuses rather than spawn uncapped."""
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    started: list[core.NewRequest] = []
    monkeypatch.setattr(
        core, "new_session_held", lambda _ctx, request, **_: started.append(request)
    )
    arguments: dict[str, object] = {"task": "work"}
    if permission is not None:
        arguments["permission"] = permission
    assert refused("crew_spawn", **arguments) == core.UNIDENTIFIED_SPAWNER
    assert started == []
    assert not any(args and args[0] == "--bg" for args in fake_claude.argvs())
    assert not ctx.paths.sessions_file.exists()
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["ok"] is False
    assert event["parent"] is None
    assert event["error"] == core.UNIDENTIFIED_SPAWNER


def test_mcp_identity_never_yields_the_cli_origin(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert identity.caller(ctx) == identity.Caller(None, "unknown", "env")
    with pytest.raises(CcError, match="cannot identify the calling session"):
        core.crew_spawn(ctx, identity.caller(ctx), core.CrewSpawnRequest("work"))


def test_crew_spawn_known_parent_is_capped_at_its_mode(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity.os, "getppid", lambda: 123)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    parent = core.parse_agents(json.dumps([record("parent", pid=123, cwd=str(tmp_path))]))[0]
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [parent])
    monkeypatch.setattr(core, "saved_options", lambda *_args: core.SavedOptions(permission="plan"))
    started: list[core.NewRequest] = []

    def start(_ctx: core.Context, request: core.NewRequest, **_: object) -> core.NewResult:
        started.append(request)
        child = replace(parent, session_id=SID.replace("a", "b"), name=request.name, pid=456)
        return core.NewResult(child, tmp_path, tmp_path, "started", None, (), None)

    monkeypatch.setattr(core, "new_session_held", start)
    assert "exceeds parent mode plan" in refused("crew_spawn", task="work", permission="danger")
    assert started == []
    call("crew_spawn", task="work", name="worker")
    assert [request.permission for request in started] == ["plan"]
    assert started[0].crew is not None
    assert started[0].crew.parent == SID
    assert started[0].crew.origin == "session"


def test_crew_spawn_guarded_refusal(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert refused("crew_spawn", task="work", workspace="dir") == core.UNIDENTIFIED_SPAWNER


@pytest.mark.parametrize("failure", ["invalid", "ambiguous", "listing"])
def test_crew_spawn_identity_failures_are_audited(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity.os, "getppid", lambda: 123)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "invalid" if failure == "invalid" else SID)
    parent = core.parse_agents(json.dumps([record("parent", pid=123)]))[0]
    if failure == "ambiguous":
        monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [parent, parent])
    elif failure == "listing":

        def fail(*args, **kwargs):
            msg = "account listing unavailable"
            raise CcError(msg)

        monkeypatch.setattr(core, "read_sessions", fail)
    error = refused("crew_spawn", task="work")
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event == {
        "at": event["at"],
        "kind": "spawn",
        "parent": None,
        "child": None,
        "depth": 1,
        "workspace": "parent",
        "permission": None,
        "ok": False,
        "error": error,
    }
    assert not any(args and args[0] == "--bg" for args in fake_claude.argvs())


@pytest.mark.parametrize("failure", ["invalid", "listing"])
def test_crew_send_identity_failure_audited(ctx, monkeypatch, failure):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "invalid" if failure == "invalid" else SID)
    if failure == "listing":

        def fail(*args, **kwargs):
            msg = "listing unavailable"
            raise CcError(msg)

        monkeypatch.setattr(core, "read_sessions", fail)
    error = refused("crew_send", to="parent", text="hello")
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["record_kind"] == "failure"
    assert event["from"] == "unknown"
    assert event["detail"] == error


def test_crew_approve_identity_failure_audited_once(ctx, monkeypatch):
    """https://github.com/Richard-Lynch/agent-sessions/issues/137"""
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "invalid")
    approve = refused("crew_approve", request_id="abc")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [(e["kind"], e["actor"], e["decision"], e["reason"]) for e in events] == [
        ("approval-refusal", "unknown", "approved", approve)
    ]
    deny = refused("crew_deny", request_id="abc")
    assert deny == approve
    assert len((ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()) == 2


@pytest.mark.parametrize("failure", ["invalid", "listing"])
def test_crew_request_access_identity_failure_audited_once(ctx, monkeypatch, failure):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "invalid" if failure == "invalid" else SID)
    if failure == "listing":

        def fail(*args, **kwargs):
            msg = "listing unavailable"
            raise CcError(msg)

        monkeypatch.setattr(core, "read_sessions", fail)
    error = refused("crew_request_access", team="x", scopes=["send"], reason="r")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [(e["event"], e["action"], e["actor"], e["reason"]) for e in events] == [
        ("access-failure", "request", "unknown", error)
    ]


# --- parity with the table, the picker and `ccs list --json` (issue #59) ----------------------


def rows_of(data: object) -> list[dict[str, object]]:
    assert isinstance(data, dict)
    sessions = data["sessions"]
    assert isinstance(sessions, list)
    return [{str(k): v for k, v in row.items()} for row in sessions if isinstance(row, dict)]


def same_row(cli: dict[str, object], mcp: dict[str, object]) -> None:
    """Equal apart from Claude's raw words (CLI only) and the ages ticking on in between."""
    cli = {k: v for k, v in cli.items() if k not in core.RAW_CLAUDE_FIELDS}
    mcp = dict(mcp)
    for key in ("age_s", "last_agent_s", "last_user_s", "updated_s"):
        ages = cli.pop(key), mcp.pop(key)
        if None in ages:
            assert ages == (None, None), key
        else:
            assert all(isinstance(age, int) for age in ages), key
            assert abs(int(str(ages[0])) - int(str(ages[1]))) <= 60, key  # a slow machine
    assert cli == mcp


def test_list_sessions_rows_are_the_ccs_list_json_rows(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    cli = rows_of(json.loads(runner.invoke(app, ["list", "--json"]).output))
    mcp = rows_of(call("list_sessions"))
    assert len(cli) == len(mcp) > 1
    for cli_row, mcp_row in zip(cli, mcp, strict=True):
        same_row(cli_row, mcp_row)


def test_list_sessions_carries_the_three_times(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    ctx = core.Context.load(home)
    write_messages(ctx, "00000000-0000-4000-8000-00000000000c", "/home/user/widgets", 120, 600)
    cli = rows_of(json.loads(runner.invoke(app, ["list", "--json"]).output))
    mcp = rows_of(call("list_sessions"))
    for cli_row, mcp_row in zip(cli, mcp, strict=True):
        same_row(cli_row, mcp_row)
    widgets = next(row for row in mcp if row["ref"] == "0c0c0c0c")
    assert {"started_at", "last_agent_at", "last_user_at"} <= set(widgets)
    assert all(isinstance(widgets[k], str) for k in ("started_at", "last_agent_at", "last_user_at"))
    demo = next(row for row in mcp if row["ref"] == ID)
    assert (demo["last_agent_at"], demo["last_user_at"]) == (None, None)


SHOWN = {c.key for c in core.COLUMNS} | set(picker.CARD_FIELDS.values())


def test_every_column_and_card_line_is_a_row_field() -> None:
    session = core.parse_agents(json.dumps([record("t1")]))[0]
    row = core.Row(session=session, rc="ok", where="background", multi=True)
    assert set(row.as_dict(raw=False)) >= SHOWN
    assert {c.key for c in core.COLUMNS} >= set(picker.PICKER_KEYS)


def test_every_per_session_result_carries_the_listed_row(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, "idle\n")
    ctx = core.Context.load(home)
    demo = core.resolve("demo", core.read_sessions(ctx, include_all=False))
    core._record_started(ctx.paths, demo)
    started = core.NewResult(demo, Path(demo.cwd), Path("d.log"), "started", None, (), None)
    monkeypatch.setattr(core, "new_session", lambda *_a, **_k: started)
    monkeypatch.setattr(core, "resume_session", lambda *_a, **_k: started)
    healed = core.HealResult(demo, "none needed", healed=True, evidence="")
    monkeypatch.setattr(core, "heal_session", lambda *_a, **_k: healed)
    screen = core.peek(ctx, "demo").view
    sent = core.SendResult(demo, "hi", screen, screen, "queued")
    monkeypatch.setattr(core, "send_message", lambda *_a, **_k: sent)
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text("[list]\nshow_stopped_days = 100000\n")  # the fixture is old
    single = SHOWN - {core.ACCOUNT_KEY}  # one account: no ACCOUNT column, no `account` field
    calls: list[tuple[str, dict[str, object]]] = [
        ("peek", {"session": "demo"}),
        ("heal_session", {"session": "demo"}),
        ("send_message", {"session": "demo", "text": "hi"}),
        ("new_session", {}),
        ("resume_session", {"session": "demo"}),
        ("stop_session", {"session": "demo"}),
    ]
    for tool, arguments in calls:
        rest, row = about(call(tool, **arguments))
        assert set(row) >= single, tool
        assert (rest["id"], rest["name"]) == (ID, "demo"), tool
        # 0.10's top-level fields stay for one release, as copies (`cwd`: the launcher reads it).
        assert (rest["cwd"], rest["backend"]) == (row["cwd"], row["backend"]), tool
        assert rest["sources"] == {}, tool
        listed = rows_of(json.loads(runner.invoke(app, ["list", "--all", "--json"]).output))
        same_row(next(r for r in listed if r["ref"] == ID), row)


def test_peek_carries_the_phone_link(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, "idle\n")
    rest, _ = about(call("peek", session="demo"))
    assert rest["phone_link"] is None
    fake_claude.logs(ID, f"Remote Control: {LINK}\n")
    rest, _ = about(call("peek", session="demo"))
    assert rest["phone_link"] == LINK


def test_a_stopped_sessions_backend_is_the_listed_one(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    """0.10 said `bg` for any background session; `ccs list` says where `resume` starts it."""
    fake_claude.agents([record("t1")])
    fake_claude.agents([record("t1", pid=None, state="stopped")], include_all=True)
    ctx = core.Context.load(home)
    ctx.paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    entry = {"backend": "tmux", "dir": "/home/user/project", "name": "t1", "since": ""}
    ctx.paths.sessions_file.write_text(json.dumps({SID: entry}))
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text("[list]\nshow_stopped_days = 100000\n")  # the fixture is old
    target = core.resolve("t1", core.read_sessions(ctx, include_all=False))
    monkeypatch.setattr(core, "stop_session", lambda *_a, **_k: target)
    _, row = about(call("stop_session", session="t1"))
    assert (row["state"], row["backend"]) == ("stopped", "tmux")
    listed = rows_of(json.loads(runner.invoke(app, ["list", "--all", "--json"]).output))
    same_row(next(r for r in listed if r["session_id"] == SID), row)


def test_every_card_label_is_a_card_field() -> None:
    """The backstop for the card: each labelled line names a field `CARD_FIELDS` maps."""
    for cwd in ("/c/app", "/c/app/.claude/worktrees/w"):
        session = core.parse_agents(json.dumps([record("t1", cwd=cwd)]), "sub1")[0]
        row = core.Row(session=session, rc="ok", where="background", last="hello", multi=True)
        labels = {
            match[1]
            for line in picker.card(row)[1:]
            if (match := re.match(r"^([a-z][a-z ]*?)(?::| {2,}| (?=/))", line))
        } - {"enter"}
        assert len(labels) >= 6, labels
        assert labels <= set(picker.CARD_FIELDS), labels - set(picker.CARD_FIELDS)


def test_session_row_never_matches_on_an_empty_conversation_id(
    fake_claude: FakeClaude, home: Path
) -> None:
    other = {**record("other", sessionId="", kind="interactive", id=""), "pid": 2001}
    fake_claude.agents([other])
    fake_claude.agents([other], include_all=True)
    gone = core.parse_agents(json.dumps([record("gone", id="0f0f0f0f", sessionId="")]))[0]
    row, _ = core.session_row(core.Context.load(home), gone)
    assert row.session.name == "gone"  # itself, not the other record with no conversation id


def test_a_failed_re_read_is_visible_in_the_result(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, "idle\n")
    paths = core.Context.load(home).paths
    paths.sessions_file.parent.mkdir(parents=True, exist_ok=True)
    paths.sessions_file.write_text("{bad")
    rest, _ = about(call("peek", session="demo"))
    sources = rest["sources"]
    assert isinstance(sources, dict)
    assert str(sources["sessions.json"]).startswith("cannot read")


def test_replace_keeps_the_age_unless_now_is_given() -> None:
    session = core.parse_agents(json.dumps([record("t1")]))[0]
    started = (session.started_at_ms or 0) / 1000
    row = core.Row(session=session, rc="ok", where="background", now=started + 90)
    assert row.age_s == 90
    assert replace(row, rc="down").age_s == 90  # not re-aged to the wall clock
    assert replace(row, now=started + 3600).age_s == 3600
    assert core.Row(session=session, rc="ok", where="background").age_s is None
