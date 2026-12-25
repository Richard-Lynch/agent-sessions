"""Crew result reads and cursor visibility."""

import asyncio
import json
import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, Self
from unittest.mock import AsyncMock

import pytest
from fastmcp import Context as MCPContext
from typer.testing import CliRunner

from agent_sessions import cli, core, mcp_server, sessions
from agent_sessions.crew import identity, mailbox, results
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_crew import record
from tests.test_crew_access import _granted_with_missing_mirror, _mirrors
from tests.test_crew_mailbox import setup_mail
from tests.test_mcp import call, refused


def test_replies_turns_and_scope(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)

    def row(kind: str, content: object) -> str:
        return (
            json.dumps({"type": kind, "timestamp": "now", "message": {"content": content}}) + "\n"
        )

    path.write_text(
        row("assistant", [{"type": "text", "text": "old"}])
        + row("user", "next")
        + row(
            "assistant",
            [
                {"type": "text", "text": "STATUS: "},
                {"type": "text", "text": "done\n"},
                {"type": "tool_use", "id": "tool", "name": "example", "input": {}},
            ],
        )
        + row("user", [{"type": "tool_result", "content": "ok"}])
        + row("assistant", [{"type": "text", "text": "result"}])
        + '{"type":',
        encoding="utf-8",
    )
    who = identity.Caller(ids[0], "session", "env")
    answer = results.replies(ctx, who, ids[1], 2)["replies"]
    assert isinstance(answer, list)
    assert [r["text"] for r in answer] == ["old", "STATUS: done\nresult"]
    assert answer[-1]["status"] == "done"
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="other", crew=None))
    with pytest.raises(CcError, match="lineage"):
        results.replies(ctx, who, ids[2])


def test_events_cursor_partial_and_scope(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="other", crew=None))
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True)
    first = json.dumps({"kind": "mail", "from": ids[0], "to": ids[1]}) + "\n"
    second = json.dumps({"kind": "stop", "session": ids[2]}) + "\n"
    path.write_text(first + second + '{"kind":', encoding="utf-8")
    who = identity.Caller(ids[0], "session", "env")
    page = results.events(ctx, who)
    assert len(page["events"]) == 1
    assert page["cursor"] == str(len((first + second).encode()))
    with path.open("a", encoding="utf-8") as stream:
        stream.write(' "stop", "session": "' + ids[1] + '"}\n')
    assert len(results.events(ctx, who, str(page["cursor"]))["events"]) == 1
    assert len(results.events(ctx, who, kinds=["stop"])["events"]) == 1


def test_wait_idle_and_timeout(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="idle")
    who = identity.Caller(ids[0], "session", "env")

    async def progress(current: float, total: float) -> None:
        pass

    request = results.WaitRequest("session", ids[1], "idle", "any", 1)
    assert asyncio.run(results.wait(ctx, who, request, progress))["outcome"] == "satisfied"
    request = results.WaitRequest("session", ids[1], "reply", "any", 1)
    assert asyncio.run(results.wait(ctx, who, request, progress))["outcome"] == "timeout"


def test_wait_progress_messages_and_all(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    live[2] = replace(live[2], kind="interactive", status="busy")
    who = identity.Caller(ids[0], "session", "env")
    elapsed = [0.0]
    notices: list[tuple[float, float]] = []
    messages: list[dict[str, object]] = []
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(mailbox, "read_messages", lambda *_: list(messages))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        if elapsed[0] == 2:
            messages.append({"id": "one", "from": ids[1]})
        if elapsed[0] == 22:
            messages.append({"id": "two", "from": ids[2]})

    async def progress(current: float, total: float) -> None:
        notices.append((current, total))

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    request = results.WaitRequest("team", "", "message", "all", 30)
    response = asyncio.run(results.wait(ctx, who, request, progress))
    assert response["outcome"] == "satisfied"
    assert notices == [(20, 30)]
    rows = response["results"]
    assert isinstance(rows, list)
    assert [row["new_messages"] for row in rows] == [["one"], ["two"]]


def test_replies_chunk_cap_and_validation(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)
    text = "STATUS: blocked\n" + "x" * (results.CHUNK + 1)
    path.write_text(
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
        + "\n",
        encoding="utf-8",
    )
    who = identity.Caller(ids[0], "session", "env")
    reply = results.replies(ctx, who, ids[1])["replies"][0]
    assert reply["status"] == "blocked"
    assert reply["truncated"] is True
    assert len(str(reply["text"]).encode()) == 16 * 1024
    with pytest.raises(CcError, match="between"):
        results.replies(ctx, who, ids[1], 21)
    old = (
        json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "outside"}]}}
        ).encode()
        + b"\n"
    )
    path.write_bytes(old + b"x" * (results.MAX_READ - 1) + b"\n")
    reads: list[int] = []
    original_open = Path.open

    class CountingReader:
        def __init__(self, stream: BinaryIO) -> None:
            self.stream = stream

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.stream.close()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self.stream.seek(offset, whence)

        def tell(self) -> int:
            return self.stream.tell()

        def read(self, size: int) -> bytes:
            reads.append(size)
            return self.stream.read(size)

    def open_counted(
        file: Path,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> object:
        if file == path:
            return CountingReader(original_open(file, "rb"))
        return original_open(file, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", open_counted)
    assert not results.replies(ctx, who, ids[1])["replies"]
    assert max(reads) == results.CHUNK
    assert sum(reads) == results.MAX_READ


def test_events_errors_and_filters(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    owner = identity.Caller(None, "cli", "env")
    assert results.events(ctx, owner)["cursor"] == "0"
    with pytest.raises(CcError, match="cursor"):
        results.events(ctx, owner, "not a cursor")
    with pytest.raises(CcError, match="cursor"):
        results.events(ctx, owner, "9" * 10000)
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"kind": "mail", "to": ids[0]}) + "\ninvalid\n", encoding="utf-8")
    first = results.events(ctx, owner, limit=1)
    assert len(first["events"]) == 1
    with pytest.raises(CcError, match="unreadable"):
        results.events(ctx, owner, first["cursor"])
    with pytest.raises(CcError, match="boundary"):
        results.events(ctx, owner, "1")
    with pytest.raises(CcError, match="beyond"):
        results.events(ctx, owner, "9999")


def test_cli_replies_and_follow(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    transcript = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}
        )
        + "\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    assert "hello" in runner.invoke(cli.app, ["crew", "replies", ids[1]]).stdout
    assert json.loads(runner.invoke(cli.app, ["crew", "replies", ids[1], "--json"]).stdout)[
        "replies"
    ]
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"kind": "mail", "to": ids[1]}) + "\n", encoding="utf-8")
    assert "mail" in runner.invoke(cli.app, ["crew", "log", "--kind", "mail"]).stdout
    sleeps = [0]

    def append_then_stop(_: float) -> None:
        sleeps[0] += 1
        if sleeps[0] == 1:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"kind": "stop", "session": ids[1]}) + "\n")
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", append_then_stop)
    output = runner.invoke(cli.app, ["crew", "log", "--follow"]).stdout
    assert "mail" in output
    assert "stop" in output


def test_mcp_results_and_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="idle")
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: who)
    monkeypatch.setattr(identity, "observe", lambda *args: (who, None))
    assert call("crew_replies", session=ids[1]) == {"replies": []}
    assert call("crew_events") == {"events": [], "cursor": "0"}
    result = call("crew_wait", kind="session", id=ids[1], until="idle", timeout_s=1)
    assert isinstance(result, dict)
    assert result["outcome"] == "satisfied"
    assert "join the room" in refused("crew_wait", kind="room", id="x")


def test_mcp_wait_reports_verified_stopped_job(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="background", pid=None, status=None, raw_state="blocked")
    assert str(live[1].state) == "dead"
    sessions.update(ctx.paths, ids[1], lambda r: replace(r, stopped_job=live[1].id) if r else None)
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    caller = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(identity, "observe", lambda *args: (caller, None))
    result = call("crew_wait", kind="session", id=ids[1], until="idle", timeout_s=1)
    assert isinstance(result, dict)
    rows = result["results"]
    assert isinstance(rows, list)
    assert rows[0]["state"] == "stopped"


@pytest.mark.parametrize("kind", ["session", "team"])
def test_wait_refreshes_stop_evidence_during_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        live[1] = replace(live[1], kind="background", pid=None, status=None, raw_state="blocked")
        sessions.update(
            ctx.paths, ids[1], lambda r: replace(r, stopped_job=live[1].id) if r else None
        )

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    who = identity.Caller(ids[0], "session", "env")
    ref = ids[1] if kind == "session" else ""
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest(kind, ref, "idle", "any", 5), progress)
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2
    rows = response["results"]
    assert isinstance(rows, list)
    assert next(row for row in rows if row["session"] == ids[1])["state"] == "stopped"


def test_mcp_wait_reports_progress(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    monkeypatch.setattr(identity, "observe", lambda *args: (who, None))
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    mcp_context = AsyncMock(spec=MCPContext)
    response = asyncio.run(
        mcp_server.crew_wait(
            kind="session", id=ids[1], ctx=mcp_context, until="reply", timeout_s=22
        )
    )
    assert isinstance(response, dict)
    assert response["outcome"] == "timeout"
    mcp_context.report_progress.assert_awaited_once_with(20, 22)


@pytest.mark.parametrize("until", ["idle", "reply", "message", "any"])
@pytest.mark.parametrize("mode", ["any", "all"])
def test_wait_each_condition_and_mode(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    until: str,
    mode: str,
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    live[2] = replace(live[2], kind="interactive", status="busy")
    who = identity.Caller(ids[0], "session", "env")
    elapsed = [0.0]
    messages: list[dict[str, object]] = []
    transcripts = ctx.paths.projects_dir / "project"
    transcripts.mkdir(parents=True)
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(mailbox, "read_messages", lambda *_: list(messages))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        index = 1 if elapsed[0] == 2 else 2
        if until in ("idle", "any"):
            live[index] = replace(live[index], status="idle")
        elif until == "message":
            messages.append({"id": str(index), "from": ids[index]})
        else:
            live[index] = replace(live[index], status="idle")
            (transcripts / f"{ids[index]}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "STATUS: done\nresult"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("team", "", until, mode, 10), progress)
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == (2 if mode == "any" else 4)
    if until == "reply":
        rows = response["results"]
        assert isinstance(rows, list)
        assert rows[0]["state"] == "idle"
        assert rows[0]["last_reply"]["status"] == "done"


def test_wait_identical_new_reply(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)
    line = (
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "STATUS: done\nresult"}]},
            }
        )
        + "\n"
    )
    user = json.dumps({"type": "user", "message": {"content": "again"}}) + "\n"
    path.write_text(line + user + line + user + line, encoding="utf-8")
    who = identity.Caller(ids[0], "session", "env")
    assert len(results.replies(ctx, who, ids[1], 3)["replies"]) == 3
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        live[1] = replace(live[1], status="idle")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(user + line)

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("session", ids[1], "reply", "any", 5), progress)
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2


def test_team_timeout_keeps_partial_results(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="idle")
    live[2] = replace(live[2], kind="interactive", status="busy")
    who = identity.Caller(ids[0], "session", "env")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("team", "", "idle", "all", 2), progress)
    )
    assert response["outcome"] == "timeout"
    rows = response["results"]
    assert isinstance(rows, list)
    assert [row["state"] for row in rows] == ["idle", "busy"]


def test_wait_for_completed_turn(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)
    who = identity.Caller(ids[0], "session", "env")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        content: object
        if elapsed[0] == 2:
            kind = "assistant"
            content = [{"type": "text", "text": "Thinking. "}, {"type": "tool_use", "id": "x"}]
        elif elapsed[0] == 4:
            kind = "user"
            content = [{"type": "tool_result", "tool_use_id": "x"}]
        else:
            kind = "assistant"
            content = [{"type": "text", "text": "STATUS: done\nFinal"}]
            live[1] = replace(live[1], status="idle")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": kind, "message": {"content": content}}) + "\n")

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("session", ids[1], "reply", "any", 10), progress)
    )
    assert response["waited_s"] == 6
    rows = response["results"]
    assert isinstance(rows, list)
    assert rows[0]["last_reply"]["text"] == "Thinking. STATUS: done\nFinal"


@pytest.mark.parametrize("live_first", [True, False])
def test_wait_prefers_live_row(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, live_first: bool
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    old = replace(live[1], kind="transcript", pid=None, status=None)
    live.insert(2 if live_first else 1, old)
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    who = identity.Caller(ids[0], "session", "env")
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("session", ids[1], "idle", "any", 2), progress)
    )
    assert response["outcome"] == "timeout"
    rows = response["results"]
    assert isinstance(rows, list)
    assert rows[0]["state"] == "busy"


def test_wait_two_turns_complete_between_polls(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        rows = [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}},
            {"type": "user", "message": {"content": "again"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "latest"}]}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        live[1] = replace(live[1], status="idle")

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    who = identity.Caller(ids[0], "session", "env")
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("session", ids[1], "reply", "any", 5), progress)
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2
    rows = response["results"]
    assert isinstance(rows, list)
    assert rows[0]["last_reply"]["text"] == "latest"


def test_wait_reply_completed_before_next_busy_turn(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="busy")
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True)
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        rows = [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "finished"}]}},
            {"type": "user", "message": {"content": "again"}},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "working"},
                        {"type": "tool_use", "id": "x"},
                    ]
                },
            },
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    who = identity.Caller(ids[0], "session", "env")
    response = asyncio.run(
        results.wait(ctx, who, results.WaitRequest("session", ids[1], "reply", "any", 5), progress)
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2
    rows = response["results"]
    assert isinstance(rows, list)
    assert rows[0]["last_reply"]["text"] == "finished"


def test_mail_events_include_statuses_in_scope(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sender = identity.Caller(ids[1], "session", "env")
    mailbox.send(ctx, sender, ids[0], "hello")
    mailbox.inbox(ctx, ids[0])
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, sender, ids[0], "hello")
    page = results.events(ctx, sender, kinds=["mail"])
    statuses = [
        event.get("status") for event in page["events"] if event.get("record_kind") == "status"
    ]
    assert statuses == ["stored", "pending", "delivered", "read", "failed"]
    assert all(
        event.get("session") == ids[0]
        for event in page["events"]
        if event.get("record_kind") == "status"
    )


def test_wait_reads_partial_mail_tail(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    path = mailbox._path(ctx, ids[0])
    path.parent.mkdir(parents=True)
    message = (
        json.dumps(
            {
                "kind": "message",
                "id": "new",
                "at": "now",
                "from": ids[1],
                "from_name": "child",
                "to": ids[0],
                "body": "hello",
            }
        )
        + "\n"
    )
    path.write_text(message[:20], encoding="utf-8")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        with path.open("a", encoding="utf-8") as stream:
            stream.write(message[20:])

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(
            ctx, who, results.WaitRequest("session", ids[1], "message", "any", 5), progress
        )
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2
    path.write_text(message + message[:20], encoding="utf-8")
    assert [item["id"] for item in mailbox.read_messages(ctx, ids[0])] == ["new"]
    path.write_text("invalid\npartial", encoding="utf-8")
    with pytest.raises(CcError, match="mailbox"):
        mailbox.read_messages(ctx, ids[0])


@pytest.mark.parametrize("until", ["reply", "message"])
@pytest.mark.parametrize(
    "baseline", ["spawn", "send", "time", "cursor", "duplicate", "throttled", "broadcast"]
)
def test_wait_activity_before_call(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    until: str,
    baseline: str,
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="idle")
    who = identity.Caller(ids[0], "session", "env")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = "2026-01-01T00:00:00+00:00"
    event = (
        {"kind": "spawn", "parent": ids[0], "child": ids[1], "ok": True, "at": at}
        if baseline != "send"
        else {"kind": "mail", "record_kind": "message", "from": ids[0], "to": ids[1], "at": at}
    )
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    if baseline in ("duplicate", "throttled", "broadcast"):
        retry = {
            "kind": "mail",
            "record_kind": "message",
            "from": ids[0],
            "to": ids[1],
            "at": "2026-01-01T00:00:02Z",
        }
        if baseline == "broadcast":
            retry["room"] = "review"
        else:
            retry["rejection"] = baseline
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(retry) + "\n")
    since = at if baseline == "time" else str(path.stat().st_size) if baseline == "cursor" else ""
    transcript = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"content": [{"type": "text", "text": "done"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        mailbox,
        "read_messages",
        lambda *_: [{"id": "pong", "from": ids[1], "at": "2026-01-01T00:00:01Z"}],
    )

    async def progress(current: float, total: float) -> None:
        pass

    response = asyncio.run(
        results.wait(
            ctx, who, results.WaitRequest("session", ids[1], until, "any", 1, since), progress
        )
    )
    assert response["outcome"] == "satisfied"
    if until == "message":
        rows = response["results"]
        assert isinstance(rows, list)
        assert rows[0]["new_messages"] == ["pong"]


def test_wait_baselines_are_scoped_and_latest(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "kind": "mail",
            "record_kind": "message",
            "from": ids[0],
            "to": ids[1],
            "at": "2026-01-02T00:00:00Z",
        },
        {
            "kind": "spawn",
            "parent": ids[0],
            "child": ids[1],
            "ok": True,
            "at": "2026-01-01T00:00:00Z",
        },
        {
            "kind": "mail",
            "record_kind": "message",
            "from": ids[2],
            "to": ids[1],
            "at": "2026-01-03T00:00:00Z",
        },
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    baseline = results._wait_times(ctx, who, [ids[1], ids[2]], "")
    assert baseline == {ids[1]: results._timestamp("2026-01-02T00:00:00Z")}
    for invalid in ("1", "999999", "not-a-time", "2026-01-01T00:00:00"):
        with pytest.raises(CcError):
            results._wait_times(ctx, who, [ids[1]], invalid)


@pytest.mark.parametrize("until", ["reply", "message"])
def test_wait_respects_since_for_activity_arriving_during_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, until: str
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="idle")
    who = identity.Caller(ids[0], "session", "env")
    path = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    messages: list[dict[str, object]] = []
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(mailbox, "read_messages", lambda *_: list(messages))

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        at = "2026-01-01T00:00:00Z" if elapsed[0] == 2 else "2026-01-03T00:00:00Z"
        messages.append({"id": str(elapsed[0]), "from": ids[1], "at": at})
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": at,
                        "message": {"content": [{"type": "text", "text": "reply"}]},
                    }
                )
                + "\n"
            )

    async def progress(current: float, total: float) -> None:
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    request = results.WaitRequest("session", ids[1], until, "any", 5, "2026-01-02T00:00:00Z")
    response = asyncio.run(results.wait(ctx, who, request, progress))
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 4


def test_refused_send_to_a_stopped_child_does_not_move_the_wait_baseline(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """https://github.com/code-is-magic/agent-sessions/issues/112"""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    parent = identity.Caller(ids[0], "session", "env")
    child = identity.Caller(ids[2], "session", "env")
    running = replace(live[2], kind="interactive", pid=1, status="idle")
    stopped = replace(live[2], kind="transcript", pid=None)
    live[2] = running
    mailbox.send(ctx, parent, ids[2], "do it")
    mailbox.send(ctx, child, ids[0], "done")
    live[2] = stopped
    with pytest.raises(CcError, match="is stopped"):
        mailbox.send(ctx, parent, ids[2], "are you there")
    baseline = results._wait_times(ctx, parent, [ids[2]], "")[ids[2]]
    reply = next(m for m in mailbox._messages(ctx, ids[0]) if m["body"] == "done")
    assert results._after(reply["at"], baseline)


def test_a_historical_refusal_with_only_prose_still_keeps_the_wait_baseline(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records written before the structured reason carry only `recipient stopped`."""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    parent = identity.Caller(ids[0], "session", "env")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    base = {"kind": "mail", "from": ids[0], "to": ids[2], "room": None}
    events = [
        {**base, "record_kind": "message", "id": "a", "at": "2026-01-01T00:00:00+00:00"},
        {**base, "record_kind": "message", "id": "b", "at": "2026-01-01T00:00:05+00:00"},
        {**base, "record_kind": "message", "id": "c", "at": "2026-01-01T00:00:09+00:00"},
        {
            **base,
            "record_kind": "status",
            "id": "b",
            "status": "failed",
            "detail": "recipient stopped",
            "at": "2026-01-01T00:00:05+00:00",
        },
        {
            **base,
            "record_kind": "status",
            "id": "c",
            "status": "failed",
            "detail": "refused",
            "reason": "recipient_stopped",
            "at": "2026-01-01T00:00:09+00:00",
        },
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    baseline = results._wait_times(ctx, parent, [ids[2]], "")[ids[2]]
    assert baseline == datetime.fromisoformat("2026-01-01T00:00:00+00:00")


def test_transcript_discovery_surfaces_unreadable_projects(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    assert not ctx.paths.projects_dir.exists()
    assert results.replies(ctx, who, ids[1])["replies"] == []

    def denied(*_: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(identity.os, "scandir", denied)
    with pytest.raises(SourceUnreadableError, match="cannot read transcripts"):
        results.replies(ctx, who, ids[1])


JOIN_LIMIT = 30  # only guards against a hung test
LISTINGS_PER_ONE_POLL_WAIT = 4


class Workers:
    """Every read thread a test starts, so cleanup can release and join them all."""

    def __init__(self) -> None:
        self.releases: list[threading.Event] = []
        self.finished: list[threading.Event] = []
        self.threads: list[threading.Thread] = []


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> Iterator[Workers]:
    tracked = Workers()
    spawn = results._spawn

    def recording[T](read: Callable[[], T], key: str) -> Future[T]:
        pending = spawn(read, key)
        done = threading.Event()
        pending.add_done_callback(lambda _: done.set())
        tracked.finished.append(done)
        return pending

    new_thread = results._new_thread

    def recording_thread(run: Callable[[], None]) -> threading.Thread:
        thread = new_thread(run)
        tracked.threads.append(thread)
        return thread

    monkeypatch.setattr(results, "_spawn", recording)
    monkeypatch.setattr(results, "_new_thread", recording_thread)
    yield tracked
    # Runs before monkeypatch is undone: no worker outlives its test.
    for release in tracked.releases:
        release.set()
    for thread in tracked.threads:
        thread.join(JOIN_LIMIT)
        assert not thread.is_alive()


class BlockedRead:
    """Stub `_read_reply` whose call number `block_on` blocks until released."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, workers: Workers, *, block_on: int = 2
    ) -> None:
        self.block_on = block_on
        self.entered = threading.Event()
        self.release = threading.Event()
        workers.releases.append(self.release)
        self.calls = 0
        self.fail = False
        self.original = results._read_reply
        monkeypatch.setattr(results, "_read_reply", self)

    def __call__(
        self, ctx: core.Context, records: dict[str, sessions.Record], uuid: str, n: int
    ) -> tuple[results.ReplyPage, int | None, bool, int | None, dict[str, object] | None]:
        self.calls += 1
        if self.calls == self.block_on:  # the setup read is the first
            self.entered.set()
            # The generous cap only guards against a hung test.
            assert self.release.wait(30)
            if self.fail:
                msg = "boom"
                raise RuntimeError(msg)
        return self.original(ctx, records, uuid, n)


def _blocked_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, status: str
) -> tuple[identity.Caller, results.WaitRequest]:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status=status)
    # A zero interval makes every loop turn due: no real timer decides when a notice fires.
    monkeypatch.setattr(results, "PROGRESS_INTERVAL", 0.0)
    request = results.WaitRequest("session", ids[1], "idle", "any", 5)
    return identity.Caller(ids[0], "session", "env"), request


def _clock(monkeypatch: pytest.MonkeyPatch, jumped: threading.Event) -> None:
    """An injected clock: 0 until `jumped` is set, then far past any deadline."""
    monkeypatch.setattr(
        results, "time", SimpleNamespace(monotonic=lambda: 1000.0 if jumped.is_set() else 0.0)
    )


async def _no_progress(current: float, total: float) -> None:
    pass


async def _tick() -> float:
    return 0.0


def test_wait_progress_not_delayed_by_slow_read(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "idle")
    blocked = BlockedRead(monkeypatch, workers)
    _clock(monkeypatch, threading.Event())
    notices: list[float] = []

    async def progress(current: float, total: float) -> None:
        # Only a notice sent while the worker is inside the blocked read counts.
        if blocked.entered.is_set():
            notices.append(current)
            blocked.release.set()

    response = asyncio.run(results.wait(ctx, who, request, progress))
    assert notices
    assert response["outcome"] == "satisfied"


def test_wait_deadline_fires_during_slow_read_without_stale_rows(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    # The first poll completes with a row; the second stalls. Its scope recheck never finished,
    # so the first poll's rows must not come back with the timeout.
    blocked = BlockedRead(monkeypatch, workers, block_on=3)
    sleep = asyncio.sleep

    async def quick(seconds: float) -> None:
        await sleep(0)

    monkeypatch.setattr(results.asyncio, "sleep", quick)
    _clock(monkeypatch, blocked.entered)
    response = asyncio.run(results.wait(ctx, who, request, _no_progress))
    assert blocked.calls == 3
    assert response["outcome"] == "timeout"
    assert response["results"] == []


def test_off_thread_error_finished_while_deadline_is_detected(workers: Workers) -> None:
    go = threading.Event()
    calls = [0]

    def read() -> None:
        assert go.wait(30)
        msg = "outside your lineage"
        raise CcError(msg)

    def left() -> float:
        calls[0] += 1
        if calls[0] == 1:  # the grace probe, before the read starts
            return 100.0
        # The read is not done at the first check; it finishes before expiry is reported.
        go.set()
        assert workers.finished[-1].wait(30)
        return -1000.0

    with pytest.raises(CcError, match="outside your lineage"):
        asyncio.run(results._off_thread(read, _tick, left, "k"))


def test_off_thread_cancel_after_failure_still_logs(
    workers: Workers, caplog: pytest.LogCaptureFixture
) -> None:
    def read() -> None:
        msg = "late failure"
        raise RuntimeError(msg)

    async def tick() -> float:
        assert await asyncio.to_thread(workers.finished[-1].wait, 30)
        raise asyncio.CancelledError

    with caplog.at_level("WARNING"), pytest.raises(asyncio.CancelledError):
        asyncio.run(results._off_thread(read, tick, lambda: 100.0, "k"))
    assert "abandoned crew_wait read failed: late failure" in caplog.text


def test_wait_cancel_abandons_worker_cleanly(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    workers: Workers,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    blocked = BlockedRead(monkeypatch, workers)
    blocked.fail = True
    _clock(monkeypatch, threading.Event())
    monkeypatch.setattr(results, "_in_flight", {})
    logged = threading.Event()
    log_failure = results._log_failure

    def noting[T](done: Future[T]) -> None:
        log_failure(done)
        logged.set()

    monkeypatch.setattr(results, "_log_failure", noting)

    async def scenario() -> None:
        task = asyncio.ensure_future(results.wait(ctx, who, request, _no_progress))
        assert await asyncio.to_thread(blocked.entered.wait, 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert results._in_flight  # the stuck worker still holds its slot
        blocked.release.set()
        assert await asyncio.to_thread(logged.wait, 30)

    with caplog.at_level("WARNING"):
        asyncio.run(scenario())
    assert "abandoned crew_wait read failed: boom" in caplog.text
    assert not results._in_flight  # freed when the worker really returned
    assert blocked.calls == 2  # no further read started after the cancel


def test_stuck_target_does_not_block_a_healthy_one(
    monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> None:
    monkeypatch.setattr(results, "_in_flight", {})
    monkeypatch.setattr(results, "MAX_PER_KEY", 1)
    entered = threading.Event()
    release = threading.Event()
    workers.releases.append(release)

    def stuck() -> None:
        entered.set()
        assert release.wait(30)

    async def cancel() -> float:
        assert await asyncio.to_thread(entered.wait, 30)
        raise asyncio.CancelledError

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await results._off_thread(stuck, cancel, lambda: 100.0, "session:a")
        # The stuck target is full, but another target is unaffected.
        assert await results._off_thread(lambda: 5, _tick, lambda: 100.0, "session:b") == 5
        with pytest.raises(results._BusyError):
            await results._off_thread(lambda: 6, _tick, lambda: 100.0, "session:a")
        monkeypatch.setattr(results, "MAX_READS", 1)  # the global backstop
        with pytest.raises(results._BusyError):
            await results._off_thread(lambda: 7, _tick, lambda: 100.0, "session:b")

    asyncio.run(scenario())


def _only_writes_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read slot is taken, but the short writes (an audit record) still fit."""
    reserve = results._reserve
    monkeypatch.setattr(results, "_reserve", lambda key: key == results.WRITES_KEY and reserve(key))


def _other_team(ctx: core.Context, name: str) -> None:
    """Make the third session a team of its own: outside the caller's lineage."""
    third = next(k for k, r in sessions.read(ctx.paths).items() if r.name == name)
    sessions.update(ctx.paths, third, lambda _: replace(record(), name=name, crew=None))


@pytest.mark.parametrize("ref", ["nobody", "node2", "node1"])
def test_wait_refusal_says_nothing_about_the_session_it_names(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    # node1 may be waited on, node2 may not (another team), nobody does not exist: one refusal.
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    _other_team(ctx, "node2")
    _only_writes_fit(monkeypatch)
    named = replace(request, ref=ref)
    with pytest.raises(CcError, match="too many crew reads in flight") as raised:
        asyncio.run(results.wait(ctx, who, named, _no_progress))
    assert str(raised.value) == "too many crew reads in flight for this target; retry shortly"
    audit = (ctx.paths.state_dir / "crew" / "events.jsonl").read_text(encoding="utf-8")
    assert f'"to": "session:{ref}"' in audit


def test_a_busy_refusal_whose_audit_cannot_be_written_in_time_is_an_error(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    monkeypatch.setattr(results, "_in_flight", {})
    _only_writes_fit(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    workers.releases.append(release)

    def stalled_audit(*_: object) -> None:
        entered.set()
        release.wait(JOIN_LIMIT)

    monkeypatch.setattr(mailbox, "audit_refusal", stalled_audit)
    _clock(monkeypatch, entered)
    notices: list[float] = []

    async def progress(current: float, total: float) -> None:
        notices.append(current)

    async def scenario() -> None:
        try:
            await asyncio.wait_for(results.wait(ctx, who, request, progress), JOIN_LIMIT)
        finally:
            release.set()

    # The wait answers at its deadline, with an error: it never answers without the record.
    with pytest.raises(CcError, match="crew audit could not be written"):
        asyncio.run(scenario())
    assert entered.is_set()
    assert notices  # progress kept coming while the write was stalled
    assert all(thread.daemon for thread in workers.threads)


def test_exit_waits_for_a_started_write_but_not_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "_in_flight", {})
    assert results.drain_writes(0.0)  # nothing started
    assert results._reserve(results.WRITES_KEY)
    assert not results.drain_writes(0.05)  # a stuck write: the exit gives up after the limit
    threading.Timer(0.05, results._release, (results.WRITES_KEY,)).start()
    assert results.drain_writes(JOIN_LIMIT)  # a write that finishes lets the exit go at once


def test_uuid_and_name_share_one_read_allowance(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    monkeypatch.setattr(results, "_in_flight", {})
    monkeypatch.setattr(results, "MAX_PER_KEY", 1)
    blocked = BlockedRead(monkeypatch, workers, block_on=1)
    _clock(monkeypatch, threading.Event())

    async def scenario() -> None:
        by_name = asyncio.ensure_future(
            results.wait(ctx, who, replace(request, ref="node1"), _no_progress)
        )
        assert await asyncio.to_thread(blocked.entered.wait, JOIN_LIMIT)
        by_name.cancel()  # abandoned: its worker still holds the target's one slot
        with pytest.raises(asyncio.CancelledError):
            await by_name
        with pytest.raises(results._BusyError):
            await results.wait(ctx, who, request, _no_progress)  # by uuid
        blocked.release.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("ref", ["nobody", "node2"])
def test_a_ref_that_names_nothing_readable_uses_no_target_allowance(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    ref: str,
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    _other_team(ctx, "node2")
    keys: list[str] = []
    reserve = results._reserve

    def spy(key: str) -> bool:
        keys.append(key)
        return reserve(key)

    monkeypatch.setattr(results, "_reserve", spy)
    with pytest.raises(CcError):
        asyncio.run(results.wait(ctx, who, replace(request, ref=ref), _no_progress))
    reads = {key for key in keys if key not in (results.WRITES_KEY, results.CALLER_KEY)}
    assert reads == {f"{results.CALLER_KEY}:{who.uuid}"}
    assert not results._in_flight


def test_an_authorized_wait_reads_under_its_target_not_the_ref(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "idle")
    keys: set[str] = set()
    reserve = results._reserve

    def spy(key: str) -> bool:
        keys.add(key)
        return reserve(key)

    monkeypatch.setattr(results, "_reserve", spy)
    for ref in ("node1", request.ref):
        asyncio.run(results.wait(ctx, who, replace(request, ref=ref), _no_progress))
    assert keys - {results.WRITES_KEY, results.CALLER_KEY} == {
        f"{results.CALLER_KEY}:{who.uuid}",
        request.ref,
    }


def _caller_listing_is_slow(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> tuple[list[str], threading.Event, threading.Event]:
    """The caller's own listing (the one a wait starts with) blocks until released."""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive", status="idle", pid=os.getppid())
    live[1] = replace(live[1], kind="interactive", status="idle")
    monkeypatch.setattr(core.Context, "load", lambda *args: ctx)
    entered, release = threading.Event(), threading.Event()
    workers.releases.append(release)

    def listing(_: core.Context, *, include_all: bool) -> list[core.Session]:
        if not include_all:  # `identity.caller` lists without `--all`; nothing else does
            entered.set()
            # The loop cannot release it if it is the loop that is blocked: the cap guards that.
            assert release.wait(JOIN_LIMIT)
        return live

    monkeypatch.setattr(core, "read_sessions", listing)
    return ids, entered, release


def test_a_slow_caller_listing_keeps_progress_and_the_timeout(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    ids, entered, _ = _caller_listing_is_slow(ctx, fake_claude, monkeypatch, workers)
    monkeypatch.setattr(results, "PROGRESS_INTERVAL", 0.0)
    _clock(monkeypatch, entered)  # the deadline passes once the listing is stuck
    mcp_context = AsyncMock(spec=MCPContext)
    response = asyncio.run(
        asyncio.wait_for(
            mcp_server.crew_wait(
                kind="session", id=ids[1], ctx=mcp_context, until="idle", timeout_s=5
            ),
            JOIN_LIMIT,
        )
    )
    assert isinstance(response, dict)
    assert response["outcome"] == "timeout"
    assert response["results"] == []
    assert mcp_context.report_progress.await_count


def test_a_slow_caller_listing_does_not_hold_up_other_calls(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    ids, entered, release = _caller_listing_is_slow(ctx, fake_claude, monkeypatch, workers)
    ticks = 0
    others_ran = asyncio.Event()

    async def other_calls() -> None:
        nonlocal ticks
        while not others_ran.is_set():
            ticks += 1
            if ticks >= 20:
                others_ran.set()
            await asyncio.sleep(0)

    async def scenario() -> dict[str, object]:
        mcp_context = AsyncMock(spec=MCPContext)
        waiting = asyncio.ensure_future(
            mcp_server.crew_wait(
                kind="session", id=ids[1], ctx=mcp_context, until="idle", timeout_s=60
            )
        )
        assert await asyncio.to_thread(entered.wait, JOIN_LIMIT)
        helper = asyncio.ensure_future(other_calls())
        await asyncio.wait_for(others_ran.wait(), JOIN_LIMIT)  # the loop is free while it is stuck
        release.set()
        await helper
        answer = await asyncio.wait_for(waiting, JOIN_LIMIT)
        assert isinstance(answer, dict)
        return answer

    response = asyncio.run(scenario())
    assert response["outcome"] == "satisfied"


def test_an_identity_mismatch_is_audited_by_the_wait_and_not_by_the_read(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive", status="idle", pid=os.getppid())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ids[2])
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    before = audit.read_bytes() if audit.exists() else b""
    found, mismatch = identity.observe(ctx)
    assert found.uuid == ids[0]
    assert mismatch is not None
    assert (audit.read_bytes() if audit.exists() else b"") == before  # observing writes nothing
    request = results.WaitRequest("session", ids[1], "idle", "any", 1)
    asyncio.run(results.wait_as_caller(ctx, request, _no_progress))
    events = [json.loads(line) for line in audit.read_text().splitlines()]
    assert [e["event"] for e in events if e.get("event") == "identity-mismatch"] == [
        "identity-mismatch"
    ]


def _writes_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writes lane has no room: a record that must be written cannot be."""
    reserve = results._reserve
    monkeypatch.setattr(results, "_reserve", lambda key: key != results.WRITES_KEY and reserve(key))


def _mismatch(caller_uuid: str) -> dict[str, object]:
    return {
        "event": "identity-mismatch",
        "ppid": caller_uuid,
        "env": "other",
        "at": "2026-01-01T00:00:00+00:00",
    }


def _spy_writes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the wait asked the write lane for (its keys), so a test shows it got that far."""
    asked: list[str] = []
    reserve = results._reserve

    def spy(key: str) -> bool:
        asked.append(key)
        return reserve(key)

    monkeypatch.setattr(results, "_reserve", spy)
    return asked


def test_a_mismatch_that_cannot_be_written_fails_the_wait_at_that_write(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(identity, "observe", lambda *args: (who, _mismatch(ids[0])))
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)

    def refuse(*_: object) -> None:
        msg = "the mismatch write failed"
        raise CcError(msg)

    monkeypatch.setattr(identity, "write_audit", refuse)
    with pytest.raises(CcError, match="the mismatch write failed"):
        asyncio.run(results.wait_as_caller(ctx, request, _no_progress))


def test_a_mismatch_with_no_room_to_write_it_fails_the_wait_without_data(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(identity, "observe", lambda *args: (who, _mismatch(ids[0])))
    written: list[object] = []
    monkeypatch.setattr(identity, "write_audit", lambda *args: written.append(args))
    _writes_refused(monkeypatch)
    asked = _spy_writes(monkeypatch)
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)
    with pytest.raises(CcError, match="crew audit could not be written"):
        asyncio.run(results.wait_as_caller(ctx, request, _no_progress))
    assert asked == [results.CALLER_KEY, results.CALLER_KEY, results.WRITES_KEY]  # the lane: once
    assert not written


def test_a_busy_refusal_whose_audit_write_fails_is_that_error(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    reserve = results._reserve
    # The migration check fits; the reads of the wait itself do not: its refusal is what is audited.
    monkeypatch.setattr(
        results,
        "_reserve",
        lambda key: key in (results.CALLER_KEY, results.WRITES_KEY) and reserve(key),
    )

    def refuse(*_: object) -> None:
        msg = "the refusal audit failed"
        raise CcError(msg)

    monkeypatch.setattr(mailbox, "audit_refusal", refuse)
    with pytest.raises(CcError, match="the refusal audit failed"):
        asyncio.run(results.wait(ctx, who, request, _no_progress))


def test_a_busy_refusal_with_no_room_to_audit_it_is_an_error_not_a_log_line(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    reserve = results._reserve
    monkeypatch.setattr(results, "_reserve", lambda key: key == results.CALLER_KEY and reserve(key))
    audited: list[object] = []
    monkeypatch.setattr(mailbox, "audit_refusal", lambda *args: audited.append(args))
    with pytest.raises(CcError, match="crew audit could not be written"):
        asyncio.run(results.wait(ctx, who, request, _no_progress))
    assert not audited


def test_an_abandoned_caller_read_still_records_the_mismatch_it_found(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    entered, release = threading.Event(), threading.Event()
    workers.releases.append(release)

    def slow(*_: object) -> tuple[identity.Caller, dict[str, object]]:
        entered.set()
        assert release.wait(JOIN_LIMIT)
        return who, _mismatch(ids[0])

    monkeypatch.setattr(identity, "observe", slow)
    _clock(monkeypatch, entered)
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)
    answer = asyncio.run(results.wait_as_caller(ctx, request, _no_progress))
    assert answer["outcome"] == "timeout"  # the wait gave up on the listing ...
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    assert not audit.exists() or b"identity-mismatch" not in audit.read_bytes()
    release.set()  # ... which finished after all: its record is still written
    for thread in list(workers.threads):
        thread.join(JOIN_LIMIT)
    assert results.drain_writes(JOIN_LIMIT)
    assert b"identity-mismatch" in audit.read_bytes()


def test_a_busy_refusal_after_the_caller_is_found_names_the_caller(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(identity, "observe", lambda *args: (who, None))
    reserve = results._reserve
    # The caller's own reads fit; the target's do not: the refusal comes after the caller is known.
    monkeypatch.setattr(
        results,
        "_reserve",
        lambda key: (
            (key == results.WRITES_KEY or key.startswith(results.CALLER_KEY)) and reserve(key)
        ),
    )
    request = results.WaitRequest("session", "", "idle", "any", 2)  # "" waits on the caller itself
    with pytest.raises(CcError, match="too many crew reads"):
        asyncio.run(results.wait_as_caller(ctx, request, _no_progress))
    rows = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines()
    ]
    (refusal,) = [r for r in rows if r.get("record_kind") == "failure"]
    assert ids[0] in str(refusal["from"])
    assert refusal["to"] == f"session:{ids[0]}"


def test_an_abandoned_access_check_still_mirrors_what_it_found(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _granted_with_missing_mirror(ctx, ids, ["wait"], monkeypatch)
    entered, release = threading.Event(), threading.Event()
    workers.releases.append(release)
    recheck = results._recheck_wait_scope

    def blocked_after_finding(
        ctx: core.Context,
        records: dict[str, sessions.Record],
        who: identity.Caller,
        targets: list[str],
        pending: list[dict[str, object]] | None = None,
    ) -> None:
        entered.set()  # the grant was found without its mirror; validation stalls after that
        assert release.wait(JOIN_LIMIT)
        recheck(ctx, records, who, targets, pending)

    monkeypatch.setattr(results, "_recheck_wait_scope", blocked_after_finding)
    _clock(monkeypatch, entered)
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)
    answer = asyncio.run(results.wait(ctx, who, request, _no_progress))
    assert answer["outcome"] == "timeout"
    assert not _mirrors(ctx, "grant")
    release.set()  # the check finishes after the wait gave up: its mirror is still written
    for thread in list(workers.threads):
        thread.join(JOIN_LIMIT)
    assert results.drain_writes(JOIN_LIMIT)
    assert len(_mirrors(ctx, "grant")) == 1


def test_a_wait_adds_no_listing_and_takes_no_write_slot_for_reads(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "idle")
    listed: list[bool] = []
    listing = core.read_sessions

    def counting(c: core.Context, *, include_all: bool) -> list[core.Session]:
        listed.append(include_all)
        return listing(c, include_all=include_all)

    monkeypatch.setattr(core, "read_sessions", counting)
    asked: list[str] = []
    reserve = results._reserve if hasattr(results, "_reserve") else None

    def spy(key: str) -> bool:
        asked.append(key)
        return bool(reserve and reserve(key))

    monkeypatch.setattr(results, "_reserve", spy)
    assert asyncio.run(results.wait(ctx, who, request, _no_progress))["outcome"] == "satisfied"
    assert len(listed) == LISTINGS_PER_ONE_POLL_WAIT  # what origin/main does for the same wait
    assert "writes" not in asked  # nothing here writes: listings and reads take no write slot


def _stalled_follow(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> tuple[list[str], threading.Event, Path]:
    """The caller's listing found a mismatch and a session to follow; the follow then stalls."""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")

    def observe(
        _: object = None, seen: list[core.Session] | None = None
    ) -> tuple[identity.Caller, dict[str, object]]:
        if seen is not None:
            seen.extend(live)
        return who, _mismatch(ids[0])

    entered, release = threading.Event(), threading.Event()
    workers.releases.append(release)

    def stalled(self: core.Context, found: list[core.Session]) -> None:
        entered.set()
        release.wait(JOIN_LIMIT)

    monkeypatch.setattr(identity, "observe", observe)
    monkeypatch.setattr(core.Context, "follow", stalled)
    return ids, entered, ctx.paths.state_dir / "crew" / "events.jsonl"


def test_a_mismatch_is_written_before_a_follow_that_outlives_the_deadline(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    ids, entered, audit = _stalled_follow(ctx, fake_claude, monkeypatch, workers)
    _clock(monkeypatch, entered)
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)
    answer = asyncio.run(results.wait_as_caller(ctx, request, _no_progress))
    assert entered.is_set()
    assert answer["outcome"] == "timeout"
    assert b"identity-mismatch" in audit.read_bytes()


def test_a_mismatch_is_written_when_the_wait_is_cancelled_during_the_follow(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    ids, entered, audit = _stalled_follow(ctx, fake_claude, monkeypatch, workers)
    _clock(monkeypatch, threading.Event())
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)

    async def scenario() -> None:
        task = asyncio.ensure_future(results.wait_as_caller(ctx, request, _no_progress))
        assert await asyncio.to_thread(entered.wait, JOIN_LIMIT)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert b"identity-mismatch" in audit.read_bytes()


def test_a_cancel_after_the_read_finished_and_before_its_write_still_writes_once(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    workers: Workers,
) -> None:
    """https://github.com/code-is-magic/agent-sessions/issues/249

    Each step waits for the one before it, so the cancel is always made in this order: the wait is
    parked on the read, the read finishes, and the cancel comes before the wait has seen that
    (the loop is held while the read finishes), so before it could start the write itself.
    """
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    entered, release = threading.Event(), threading.Event()

    def observe(*_: object) -> tuple[identity.Caller, dict[str, object]]:
        entered.set()
        assert release.wait(JOIN_LIMIT)
        return who, _mismatch(ids[0])

    monkeypatch.setattr(identity, "observe", observe)
    asked = _spy_writes(monkeypatch)
    request = results.WaitRequest("session", ids[1], "idle", "any", 2)
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"

    async def scenario() -> None:
        parked = asyncio.Event()

        async def tick() -> float:
            parked.set()  # nothing is awaited before the wait for the read: the task is parked
            return 60.0

        run = results._Run(ctx, None, request, tick, lambda: 100.0)
        task = asyncio.ensure_future(results._prepare(run))
        await parked.wait()
        assert await asyncio.to_thread(entered.wait, JOIN_LIMIT)
        release.set()
        # Blocking here keeps the loop from waking the wait: the read finishes, and that is all.
        assert workers.finished[-1].wait(JOIN_LIMIT)
        assert results.WRITES_KEY not in asked
        assert results.WRITES_KEY not in results._in_flight
        assert not audit.exists() or b"identity-mismatch" not in audit.read_bytes()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    for thread in list(workers.threads):
        thread.join(JOIN_LIMIT)
    assert results.drain_writes(JOIN_LIMIT)
    assert audit.read_bytes().count(b"identity-mismatch") == 1
    assert results.WRITES_KEY not in asked  # the abandoned read's write, not one the wait made
