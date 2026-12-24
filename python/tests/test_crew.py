"""Crew records, walks, identity and display."""

import json
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st
from inline_snapshot import snapshot
from typer.testing import CliRunner

from agent_sessions import cli, core, picker, sessions
from agent_sessions.crew import identity, lineage
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude, fixture_json
from tests.test_mcp import call


def record(parent: str | None = None) -> sessions.Record:
    return sessions.Record(
        backend="bg",
        dir="/work",
        name="name",
        crew=sessions.Crew(parent, "session", 1, False, "2026-01-01", "work"),
    )


@given(st.lists(st.integers(min_value=0, max_value=30), max_size=25))
def test_forest_walks(parents: list[int]) -> None:
    records = {
        str(i): record(str(value % i) if i and value % 3 else None)
        for i, value in enumerate(parents)
    }
    links = {key: value.crew.parent if value.crew else None for key, value in records.items()}
    for key in records:
        expected: list[str] = []
        pending = [key]
        while pending:
            current = pending.pop()
            if current != key:
                expected.append(current)
            pending.extend(reversed([k for k in records if links[k] == current]))
        ancestors = []
        current = links[key]
        while current is not None:
            ancestors.append(current)
            current = links[current]
        parent = links[key]
        siblings = [k for k in records if parent is not None and links[k] == parent and k != key]
        assert lineage.descendants_of(records, key) == expected
        assert lineage.ancestors_of(records, key) == ancestors
        assert lineage.siblings_of(records, key) == siblings
        assert lineage.team_of(records, key) == [key, *expected]
        for target in records:
            assert lineage.in_lineage(records, key, target) == (
                target in [key, *expected, *ancestors, *siblings]
            )


def test_cycles_and_orphans() -> None:
    records = {"a": record("b"), "b": record("a"), "c": record("missing")}
    assert lineage.problems(records) == (["a", "b"], ["c"])
    extended = {"tail": record("a"), **records, "join": record("tail"), "self": record("self")}
    assert lineage.problems(extended) == (["a", "b", "self"], ["c"])
    assert lineage.descendants_of(records, "a") == ["b"]
    assert lineage.ancestors_of(records, "a") == ["b"]
    assert lineage.parent_of(records, "c") is None
    assert lineage.children_of(records, "missing") == []
    assert lineage.descendants_of(records, "missing") == []
    assert not lineage.in_lineage(records, "missing", "c")
    assert not lineage.in_lineage(records, "c", "missing")
    assert not lineage.in_lineage(records, "missing", "missing")


def test_conflicted_records_are_not_managed(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = {
        "grandparent": record(),
        "parent": replace(record("grandparent"), conflict=("one", "two")),
        "child": record("parent"),
        "sibling": record("parent"),
    }
    assert lineage.parent_of(records, "parent") is None
    assert lineage.parent_of(records, "child") is None
    assert lineage.children_of(records, "parent") == []
    assert lineage.children_of(records, "grandparent") == []
    assert lineage.ancestors_of(records, "child") == []
    assert lineage.siblings_of(records, "child") == []
    assert lineage.team_of(records, "parent") == []
    assert not lineage.in_lineage(records, "parent", "parent")
    assert not lineage.in_lineage(records, "parent", "child")
    assert not lineage.in_lineage(records, "child", "parent")
    assert lineage.problems(records) == ([], ["child", "sibling"])
    monkeypatch.setattr(sessions, "read", lambda _: records)
    diagnostics = core.doctor(ctx).lines
    assert "crew orphans: 2" in diagnostics
    assert any("child" in line and "sibling" in line for line in diagnostics)
    monkeypatch.setattr(core, "list_sessions", lambda *args, **kwargs: core.Listing(rows=()))
    assert {tree["session_id"] for tree in core.crew_tree(ctx)} == {
        "grandparent",
        "child",
        "sibling",
    }
    with pytest.raises(CcError, match="does not identify"):
        core.crew_tree(ctx, "parent")


def test_tree_rejects_session_created_between_record_reads(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = fixture_json("agents_live.json")
    fake_claude.agents(live, include_all=True)
    new = core.list_sessions(ctx, include_all=True).rows[0].session
    list_sessions = core.list_sessions

    def insert_then_list(*args: object, **kwargs: object) -> core.Listing:
        sessions.update(ctx.paths, new.session_id, lambda _: record())
        return list_sessions(ctx, include_all=True, every_age=True)

    monkeypatch.setattr(core, "list_sessions", insert_then_list)
    with pytest.raises(CcError, match="does not identify"):
        core.crew_tree(ctx, new.id)


def test_tree_resolves_ids_before_names_and_uses_live_names(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    live = fixture_json("agents_live.json")
    fake_claude.agents(live)
    fake_claude.agents(live, include_all=True)
    first, second = [row.session for row in core.list_sessions(ctx).rows[:2]]
    sessions.update(ctx.paths, first.session_id, lambda _: replace(record(), name="old-name"))
    sessions.update(
        ctx.paths, second.session_id, lambda _: replace(record(), name=first.session_id)
    )
    assert core.crew_tree(ctx, first.session_id)[0]["session_id"] == first.session_id
    assert core.crew_tree(ctx, first.id)[0]["session_id"] == first.session_id
    assert core.crew_tree(ctx, first.name)[0]["session_id"] == first.session_id
    with pytest.raises(CcError, match="does not identify"):
        core.crew_tree(ctx, "old-name")


@pytest.mark.parametrize("backend", [sessions.BG, sessions.TMUX])
def test_records_tree_listing_and_doctor(
    ctx: core.Context, fake_claude: FakeClaude, backend: str
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    listing = core.list_sessions(ctx)
    parent, child = listing.rows[:2]
    p, c = parent.session.session_id, child.session.session_id
    sessions.update(ctx.paths, p, lambda _: replace(record(), name="parent", crew=None))
    sessions.update(ctx.paths, c, lambda _: replace(record(p), name="child", backend=backend))
    listing = core.list_sessions(ctx)
    child_row = next(row for row in listing.rows if row.session.session_id == c)
    assert child_row.as_dict()["crew"] == {
        "parent": p,
        "parent_name": parent.session.name,
        "depth": 1,
        "independent": False,
        "children": 0,
    }
    assert "crew" not in next(row for row in listing.rows if row.session.session_id == p).as_dict()
    reg = ctx.read()
    without_parent = replace(reg, sessions=[s for s in reg.sessions if s.session_id != p])
    assert core._row(ctx, without_parent, child.session, sessions.read(ctx.paths), 0).crew == {
        "parent": p,
        "parent_name": parent.session.name,  # the record's: the listings above saved it there
        "depth": 1,
        "independent": False,
        "children": 0,
    }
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
    diagnostics = core.doctor(ctx).lines
    assert "crew orphans: 1" in diagnostics
    assert f"crew orphan parents: {c} (see `ccs crew tree`)" in diagnostics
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
    assert identity.caller(ctx).origin == "unknown"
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
    other = rows[2].session
    sessions.update(ctx.paths, other.session_id, lambda _: replace(record(), crew=None))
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
    assert {tree["session_id"] for tree in owner_tree} == {parent.session_id, other.session_id}
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", child.session_id)
    caller_tree = call("crew_tree")
    assert isinstance(caller_tree, list)
    assert len(caller_tree) == 1
    assert caller_tree[0]["session_id"] == parent.session_id
    assert [item["session_id"] for item in caller_tree[0]["children"]] == [child.session_id]
    listed = call("list_sessions")
    assert isinstance(listed, dict)
    child_mcp = next(row for row in listed["sessions"] if row["session_id"] == child.session_id)
    parent_mcp = next(row for row in listed["sessions"] if row["session_id"] == parent.session_id)
    assert child_mcp["crew"] == {
        "parent": parent.session_id,
        "parent_name": parent.name,
        "depth": 1,
        "independent": False,
        "children": 0,
    }
    assert {key: child_mcp[key] for key in ("crew",)} == snapshot(
        {
            "crew": {
                "parent": "00000000-0000-4000-8000-00000000000c",
                "parent_name": "waiting-one",
                "depth": 1,
                "independent": False,
                "children": 0,
            }
        }
    )
    assert {key: value for key, value in parent_mcp.items() if key == "crew"} == snapshot({})
    action_row = core.session_result(*core.session_row(ctx, child))["session"]
    assert isinstance(action_row, dict)
    assert action_row["crew"] == child_mcp["crew"]
    cli_list = runner.invoke(cli.app, ["list", "--json"])
    assert cli_list.exit_code == 0
    cli_rows = json.loads(cli_list.stdout)["sessions"]
    child_cli = next(row for row in cli_rows if row["session_id"] == child.session_id)
    parent_cli = next(row for row in cli_rows if row["session_id"] == parent.session_id)
    assert {key: child_cli[key] for key in ("crew",)} == snapshot(
        {
            "crew": {
                "parent": "00000000-0000-4000-8000-00000000000c",
                "parent_name": "waiting-one",
                "depth": 1,
                "independent": False,
                "children": 0,
            }
        }
    )
    assert {key: value for key, value in parent_cli.items() if key == "crew"} == snapshot({})


def test_identity_listing_failure_refuses_all_fallbacks(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> list[core.Session]:
        msg = "account two: unreadable"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core, "read_sessions", fail)
    for env in (None, "00000000-0000-4000-8000-000000000999"):
        if env is None:
            monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        else:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env)
        with pytest.raises(CcError, match=r"account two.*repair"):
            identity.caller(ctx)


def test_identity_audit_permissions_and_failure(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    target = core.read_sessions(ctx, include_all=False)[0]
    monkeypatch.setattr(identity.os, "getppid", lambda: target.pid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000999")
    directory = ctx.paths.state_dir / "crew"
    directory.mkdir(mode=0o777, parents=True)
    directory.chmod(0o777)
    path = directory / "events.jsonl"
    path.write_text("")
    path.chmod(0o666)
    identity.caller(ctx)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600

    original_open = identity.os.open

    def fail(file: str | bytes, flags: int, mode: int = 0o777) -> int:
        if identity.os.fsdecode(file) == str(path):
            msg = "denied"
            raise OSError(msg)
        return original_open(file, flags, mode)

    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [target])
    monkeypatch.setattr(identity.os, "open", fail)
    with pytest.raises(CcError, match=r"events.jsonl.*denied.*repair"):
        identity.caller(ctx)


@pytest.mark.parametrize("content", [b'{"event": invalid}\n', b'{"event": "partial"}'])
def test_identity_refuses_corrupt_audit(
    content: bytes, ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    target = core.read_sessions(ctx, include_all=False)[0]
    monkeypatch.setattr(identity.os, "getppid", lambda: target.pid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000999")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    with pytest.raises(CcError, match=r"unreadable.*repair"):
        identity.caller(ctx)
    assert path.read_bytes() == content


def test_missing_parent_and_task_round_trip(ctx: core.Context) -> None:
    path = ctx.paths.sessions_file
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = record().as_json()
    crew_raw = raw["crew"]
    assert isinstance(crew_raw, dict)
    del crew_raw["parent"]
    path.write_text(json.dumps({"id": raw}))
    with pytest.raises(SourceUnreadableError, match="invalid crew"):
        sessions.read(ctx.paths)
    path.unlink()
    crew = record().crew
    assert crew is not None
    long = replace(record(), crew=replace(crew, task="x" * 201))
    sessions.update(ctx.paths, "id", lambda _: long)
    sessions.update(ctx.paths, "id", lambda old: replace(old or long, name="updated"))
    assert json.loads(path.read_text())["id"]["crew"]["task"] == "x" * 200
    loaded = sessions.read(ctx.paths)["id"].crew
    assert loaded is not None
    assert loaded.task == "x" * 200


def test_deep_lineage_and_serialization(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    records = {str(i): record(str(i - 1) if i else None) for i in range(1200)}
    assert lineage.descendants_of(records, "0") == [str(i) for i in range(1, 1200)]
    monkeypatch.setattr(sessions, "read", lambda _: records)
    listing = core.Listing(rows=(), sources={})
    monkeypatch.setattr(core, "list_sessions", lambda *args, **kwargs: listing)
    diagnostics = core.doctor(ctx).lines
    assert not any("crew lineage cycle:" in line for line in diagnostics)
    trees = core.crew_tree(ctx)
    assert len(core.format_crew_tree(trees).splitlines()) == 1200

    def too_deep(*args: object, **kwargs: object) -> str:
        msg = "maximum recursion depth"
        raise RecursionError(msg)

    monkeypatch.setattr(core.json, "dumps", too_deep)
    with pytest.raises(CcError, match="too deep to serialize"):
        core.serialize_crew_tree(trees)


def test_picker_account_rows_order_indent_and_position(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    base = core.list_sessions(ctx)
    template = base.rows[0]
    rows = []
    for i in range(8):
        session = replace(template.session, session_id=str(i), name=f"node{i}", account="a")
        rows.append(
            replace(
                template, session=session, managed=True, crew={"parent": str(i - 1)} if i else None
            )
        )
    duplicate = replace(rows[0], session=replace(rows[0].session, account="b"), managed=False)
    listing = replace(base, rows=(rows[1], duplicate, *rows[2:], rows[0]))
    ordered, cells = picker._crew_cells(listing, account=True)
    assert len(ordered) == 9
    assert ordered[:2] == rows[:2]
    assert duplicate in ordered
    assert cells[1][0][0].startswith("  node1")
    assert cells[7][0][0].startswith("          node7")
    assert not cells[7][0][0].startswith("            ")
    assert picker._position(listing, "node1") == 2


def test_cli_tree_snapshots(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    trees: list[dict[str, object]] = [
        {
            "session_id": "root",
            "name": "root",
            "state": "idle",
            "account": "work",
            "age": "1m",
            "independent": False,
            "children": [
                {
                    "session_id": "child",
                    "name": "child",
                    "state": "working",
                    "account": "work",
                    "age": "2m",
                    "independent": True,
                    "children": [],
                }
            ],
        }
    ]
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "crew_tree", lambda *args, **kwargs: trees)
    runner = CliRunner()
    plain = runner.invoke(cli.app, ["crew", "tree"])
    assert plain.exit_code == 0
    assert plain.stdout == snapshot(
        "root  idle  work  1m\n└─ child  working  work  2m  independent\n"
    )
    result = runner.invoke(cli.app, ["crew", "tree", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == snapshot(
        [
            {
                "session_id": "root",
                "name": "root",
                "state": "idle",
                "account": "work",
                "age": "1m",
                "independent": False,
                "children": [
                    {
                        "session_id": "child",
                        "name": "child",
                        "state": "working",
                        "account": "work",
                        "age": "2m",
                        "independent": True,
                        "children": [],
                    }
                ],
            }
        ]
    )


def test_caller_with_missing_process_uuid_refuses_env(ctx, monkeypatch):
    session = core.Session("interactive", "", "", "parent", "/work", 123, None, None, None)
    monkeypatch.setattr(identity.os, "getppid", lambda: 123)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000999")
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: [session])
    with pytest.raises(CcError, match="no session UUID"):
        identity.caller(ctx)
