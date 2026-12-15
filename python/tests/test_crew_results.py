"""Crew result reads and cursor visibility."""

import asyncio
import json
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
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(ids[0], "session", "env"))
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
    monkeypatch.setattr(identity, "caller", lambda *args: who)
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
    """https://github.com/Richard-Lynch/agent-sessions/issues/112"""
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


class Workers:
    """Every read thread a test starts, so cleanup can release and join them all."""

    def __init__(self) -> None:
        self.releases: list[threading.Event] = []
        self.finished: list[threading.Event] = []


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

    monkeypatch.setattr(results, "_spawn", recording)
    yield tracked
    # Runs before monkeypatch is undone: no worker outlives its test.
    for release in tracked.releases:
        release.set()
    for done in tracked.finished:
        assert done.wait(30)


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


def test_wait_refusal_validates_scope_first_then_audits(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, request = _blocked_wait(ctx, fake_claude, monkeypatch, "busy")
    monkeypatch.setattr(results, "MAX_PER_KEY", 0)
    with pytest.raises(CcError, match="too many crew reads in flight"):
        asyncio.run(results.wait(ctx, who, request, _no_progress))
    audit = (ctx.paths.state_dir / "crew" / "events.jsonl").read_text(encoding="utf-8")
    assert "too many crew reads in flight" in audit
    ids = request.ref
    sessions.update(ctx.paths, ids, lambda _: replace(record(), name="other", crew=None))
    with pytest.raises(CcError, match="lineage"):
        asyncio.run(results.wait(ctx, who, request, _no_progress))
