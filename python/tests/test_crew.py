"""Crew records, walks, identity and display."""

import json
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from agent_sessions import cli, core, picker, sessions
from agent_sessions.crew import identity, lineage
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude, fixture_json
from tests.test_mcp import call


def record(parent: str | None = None) -> sessions.Record:
    return sessions.Record(
        backend="bg",
        dir="/work",
        name="name",
        crew=sessions.Crew(parent, "session", 1, False, "2026-01-01", "work"),
    )


@given(st.lists(st.integers(min_value=0, max_value=20), max_size=20))
def test_forest_walks(parents: list[int]) -> None:
    records = {str(i): record(str(parent % i) if i else None) for i, parent in enumerate(parents)}
    for key in records:
        descendants = lineage.descendants_of(records, key)
        assert len(descendants) == len(set(descendants))
        for child in descendants:
            assert key in lineage.ancestors_of(records, child)
            assert lineage.in_lineage(records, key, child)
        for sibling in lineage.siblings_of(records, key):
            assert lineage.in_lineage(records, key, sibling)
        assert lineage.team_of(records, key) == [key, *descendants]


def test_cycles_and_orphans() -> None:
    records = {"a": record("b"), "b": record("a"), "c": record("missing")}
    assert lineage.problems(records) == (["a", "b"], ["c"])
    assert lineage.descendants_of(records, "a") == ["b"]
    assert lineage.ancestors_of(records, "a") == ["b"]
    assert lineage.parent_of(records, "c") is None


def test_records_tree_listing_and_doctor(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    listing = core.list_sessions(ctx)
    parent, child = listing.rows[:2]
    p, c = parent.session.session_id, child.session.session_id
    sessions.update(ctx.paths, p, lambda _: replace(record(), name="parent", crew=None))
    sessions.update(ctx.paths, c, lambda _: replace(record(p), name="child"))
    listing = core.list_sessions(ctx)
    child_row = next(row for row in listing.rows if row.session.session_id == c)
    assert child_row.as_dict()["crew"] == {
        "parent": p,
        "parent_name": "parent",
        "depth": 1,
        "independent": False,
        "children": 0,
    }
    assert "crew" not in next(row for row in listing.rows if row.session.session_id == p).as_dict()
    trees = core.crew_tree(ctx)
    assert len(trees) == 1
    assert trees[0]["children"]
    assert "└─" in core.format_crew_tree(trees)
    lines = picker.lines(listing)
    assert next(i for i, line in enumerate(lines) if parent.session.ref in line) < next(
        i for i, line in enumerate(lines) if c in line
    )
    sessions.update(ctx.paths, p, lambda _: record(c))
    assert any("crew lineage cycle" in line for line in core.doctor(ctx).lines)
    sessions.update(ctx.paths, c, lambda _: record("missing"))
    assert any("crew orphan" in line for line in core.doctor(ctx).lines)
    assert json.loads(ctx.paths.sessions_file.read_text())[c]["crew"]["parent"] == "missing"


def test_caller(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    rows = core.read_sessions(ctx, include_all=False)
    target = rows[0]
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(identity.os, "getppid", lambda: target.pid)
    assert identity.caller(ctx).uuid == target.session_id
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", target.session_id)
    assert identity.caller(ctx).via == "ppid"
    other = "00000000-0000-4000-8000-000000000999"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", other)
    assert identity.caller(ctx).uuid == target.session_id
    assert "identity-mismatch" in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text()
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    assert identity.caller(ctx).uuid == other
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert identity.caller(ctx).origin == "cli"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "bad")
    with pytest.raises(CcError, match="not a uuid"):
        identity.caller(ctx)


def test_cli_and_mcp_tree(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = fixture_json("agents_live.json")
    fake_claude.agents(live)
    fake_claude.agents(live, include_all=True)
    rows = core.list_sessions(ctx).rows
    parent, child = rows[0].session, rows[1].session
    sessions.update(ctx.paths, parent.session_id, lambda _: replace(record(), crew=None))
    sessions.update(ctx.paths, child.session_id, lambda _: record(parent.session_id))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    runner = CliRunner()
    plain = runner.invoke(cli.app, ["crew", "tree"])
    assert plain.exit_code == 0
    assert "└─" in plain.stdout
    result = runner.invoke(cli.app, ["crew", "tree", child.session_id, "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)[0]["session_id"] == child.session_id
    owner_tree = call("crew_tree")
    assert isinstance(owner_tree, list)
    assert len(owner_tree) == 1
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", child.session_id)
    caller_tree = call("crew_tree")
    assert isinstance(caller_tree, list)
    assert len(caller_tree) == 1
    listed = call("list_sessions")
    assert isinstance(listed, dict)
    assert any("crew" in row for row in listed["sessions"])
