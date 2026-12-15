"""The ATTACHED column (issue #58): where each `claude attach` client of a session runs."""

import json
import os
import re
import time
from pathlib import Path

import pytest

from agent_sessions import core, picker, registry
from agent_sessions.claude import attach_pty, process_tree
from agent_sessions.cli import app
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FIXTURES, FakeClaude, fixture_json
from tests.test_cli import runner
from tests.test_core_new import record
from tests.test_mcp import call, rows_of

ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Attach clients: 3001 and 3004 under iTerm's zsh, 3002 in tmux pane 501, 3003 under a program no
# rule places.
CLIENTS_TABLE = """\
 3001   301 /opt/homebrew/bin/claude
 3002   501 /opt/homebrew/bin/claude
 3003   600 /opt/homebrew/bin/claude
 3004   301 /opt/homebrew/bin/claude
"""


def with_clients(fake_claude: FakeClaude, args: str) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("default", (FIXTURES / "tmux_default.txt").read_text())
    fake_claude.tools.ps_table((FIXTURES / "ps_table.txt").read_text() + CLIENTS_TABLE)
    fake_claude.tools.ps_args((FIXTURES / "ps_args.txt").read_text() + args)


def rows(ctx: core.Context) -> dict[str, core.Row]:
    return {row.session.ref: row for row in core.list_sessions(ctx).rows}


def cell(row: core.Row) -> str:
    return core.attached_cell(row.attached)


def where_unchanged(listed: dict[str, core.Row]) -> None:
    """WHERE keeps its meaning: a live background session is `background`, attached or not."""
    assert {r.where for r in listed.values() if r.session.background} == {"background"}


def test_a_detached_background_session_is_nobody(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    with_clients(fake_claude, " 3004 /opt/homebrew/bin/claude attach 0f0f0f0f\n")  # not listed
    listed = rows(ctx)
    assert listed["0a0a0a0a"].attached == ()
    assert cell(listed["0a0a0a0a"]) == "-"
    assert listed["0a0a0a0a"].as_dict()["attached"] == []
    interactive = next(r for r in listed.values() if not r.session.background)
    assert (interactive.attached, cell(interactive)) == ((), "-")
    where_unchanged(listed)


def test_a_client_in_a_tmux_pane(ctx: core.Context, fake_claude: FakeClaude) -> None:
    with_clients(fake_claude, " 3002 /opt/homebrew/bin/claude attach 0a0a0a0a\n")
    listed = rows(ctx)
    assert listed["0a0a0a0a"].as_dict()["attached"] == [{"pid": 3002, "where": "tmux:default"}]
    assert cell(listed["0a0a0a0a"]) == "tmux:default"
    assert cell(listed["0b0b0b0b"]) == "-"
    where_unchanged(listed)


def test_clients_by_id_and_by_name_each_place_once(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    with_clients(
        fake_claude,
        " 3001 /opt/homebrew/bin/claude attach 0a0a0a0a\n"
        " 3002 claude attach 'demo'\n"
        " 3004 /opt/homebrew/bin/claude attach 0a0a0a0a\n",
    )
    demo = rows(ctx)["0a0a0a0a"]
    assert demo.as_dict()["attached"] == [
        {"pid": 3001, "where": "iTerm"},
        {"pid": 3002, "where": "tmux:default"},
        {"pid": 3004, "where": "iTerm"},
    ]
    assert cell(demo) == "iterm+tmux:default"
    card = picker.card(demo)
    assert "attached iTerm (pid 3001), tmux:default (pid 3002), iTerm (pid 3004)" in card


def test_clients_by_uuid_and_through_node_are_listed(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """Issue #78: a uuid target, and a claude that node runs as a script, are clients too."""
    with_clients(
        fake_claude,
        " 3001 claude attach 00000000-0000-4000-8000-00000000000a\n"
        " 3002 node /usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js attach 0a0a0a0a\n"
        " 3004 bun /opt/claude/bin/claude --debug attach demo\n",
    )
    demo = rows(ctx)["0a0a0a0a"]
    assert demo.as_dict()["attached"] == [
        {"pid": 3001, "where": "iTerm"},
        {"pid": 3002, "where": "tmux:default"},
        {"pid": 3004, "where": "iTerm"},
    ]


@pytest.mark.parametrize(
    ("args", "target"),
    [
        ("/opt/homebrew/bin/claude attach 0a0a0a0a", "0a0a0a0a"),
        ("claude attach 'my demo'", "my demo"),
        ("node /usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js attach x", "x"),
        ("/usr/bin/node /opt/wrap/bin/claude attach x", "x"),
        ("tmux attach -t claude", None),
        ("vim claude attach.md", None),
        ("claude -p attach-the-thing", None),
        ("grep attach /opt/wrap/bin/claude", None),
        ("node /srv/app/cli.js attach x", None),
    ],
)
def test_only_a_claude_attach_is_a_client(args: str, target: str | None) -> None:
    assert process_tree.attach_target(args) == target


def test_an_unplaceable_client_is_unknown(ctx: core.Context, fake_claude: FakeClaude) -> None:
    with_clients(fake_claude, " 3003 /opt/homebrew/bin/claude attach busy-one\n")
    busy = rows(ctx)["0b0b0b0b"]
    assert busy.as_dict()["attached"] == [{"pid": 3003, "where": "Unknown"}]
    assert cell(busy) == "?"


def test_unreadable_clients_are_never_nobody(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_clients(fake_claude, " 3001 /opt/homebrew/bin/claude attach 0a0a0a0a\n")

    def fail() -> dict[int, str]:
        msg = "cannot read: ps hung"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "command_lines", fail)
    listing = core.list_sessions(ctx)
    demo = next(r for r in listing.rows if r.session.ref == "0a0a0a0a")
    assert demo.attached is None
    assert cell(demo) == "?"
    assert demo.as_dict()["attached"] is None
    assert "attached ? (cannot read the attach clients)" in picker.card(demo)
    interactive = next(r for r in listing.rows if not r.session.background)
    assert interactive.attached == ()  # only a live background session can have clients
    assert listing.sources[registry.CLIENTS_SOURCE] == "cannot read: ps hung"
    result = runner.invoke(app, ["list", "--plain"])
    assert result.exit_code == 2
    assert "(attach clients) cannot read: ps hung" in result.output


def test_one_ps_per_listing_and_none_without_a_live_background_session(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_clients(fake_claude, " 3001 /opt/homebrew/bin/claude attach 0a0a0a0a\n")
    reads: list[int] = []
    original = process_tree.command_lines

    def counted() -> dict[int, str]:
        reads.append(1)
        return original()

    monkeypatch.setattr(process_tree, "command_lines", counted)
    listing = core.list_sessions(ctx)
    assert sum(r.session.background and r.session.live for r in listing.rows) > 1
    assert len(reads) == 1
    now_ms = int(time.time() * 1000)
    fake_claude.agents([record("t1", pid=None, state="stopped", startedAt=now_ms)])
    stopped = core.list_sessions(ctx)
    assert len(reads) == 1
    assert registry.CLIENTS_SOURCE not in stopped.sources
    assert stopped.rows[0].attached == ()


def test_the_picker_shows_attached_after_where(ctx: core.Context, fake_claude: FakeClaude) -> None:
    """One WHERE column: where it runs, then `→` the terminals it is open in (#144)."""
    with_clients(fake_claude, " 3002 /opt/homebrew/bin/claude attach 0a0a0a0a\n")
    header, *lines = picker.lines(core.list_sessions(ctx))
    titles = ANSI.sub("", header.split("\t")[0]).split()
    assert "ATTACHED" not in titles
    demo = next(line for line in lines if line.split("\t")[1] == "0a0a0a0a")
    assert "  bg → tmux:default  " in ANSI.sub("", demo.split("\t")[0])
    busy = next(line for line in lines if line.split("\t")[1] == "0b0b0b0b")
    assert " → " not in ANSI.sub("", busy.split("\t")[0])  # nobody attached: no arrow
    long = core.Row(
        session=core.parse_agents(json.dumps([record("t1")]))[0],
        rc="ok",
        where="background",
        attached=(registry.Client(1, "tmux:a-very-long-server-name"),),
    )
    _, drawn = picker.lines(core.Listing(rows=(long,)))
    assert "  bg → tmux:a-very-long-server-name" in ANSI.sub("", drawn.split("\t")[0])


def test_list_json_and_mcp_carry_the_same_attached(fake_claude: FakeClaude) -> None:
    with_clients(fake_claude, " 3001 /opt/homebrew/bin/claude attach 0a0a0a0a\n")
    cli = rows_of(json.loads(runner.invoke(app, ["list", "--json"]).output))
    mcp = rows_of(call("list_sessions"))
    assert [r["attached"] for r in cli] == [r["attached"] for r in mcp]
    demo = next(r for r in mcp if r["ref"] == "0a0a0a0a")
    assert demo["attached"] == [{"pid": 3001, "where": "iTerm"}]
    peeked = call("peek", session="demo")
    assert isinstance(peeked, dict)
    assert peeked["session"]["attached"] == demo["attached"]  # pyrefly: ignore[bad-index] a dict in our own output


def test_the_attached_gate_names_places(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_clients(fake_claude, "")
    assert core.describe_clients(ctx, [3001, 3002]) == "iTerm, pid 3001; tmux:default, pid 3002"

    def fail() -> process_tree.ProcessTable:
        msg = "cannot read: ps hung"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "read_process_table", fail)
    assert core.describe_clients(ctx, [3001, 3002]) == "pid 3001, 3002"


def test_ccs_own_clients_are_not_attached_terminals(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent send's own `claude attach` is neither listed nor a reason to refuse."""
    with_clients(
        fake_claude,
        " 3001 /opt/homebrew/bin/claude attach 0a0a0a0a\n"
        " 3002 /opt/homebrew/bin/claude attach 0a0a0a0a\n",
    )
    monkeypatch.setattr(attach_pty, "helper_pids", lambda _table: frozenset({3001}))
    demo = rows(ctx)["0a0a0a0a"]
    assert demo.as_dict()["attached"] == [{"pid": 3002, "where": "tmux:default"}]
    assert core.attached_clients(demo.session) == [3002]
    monkeypatch.setattr(attach_pty, "helper_pids", lambda _table: frozenset({3001, 3002}))
    assert core.attached_clients(demo.session) == []


def test_a_helper_entry_counts_only_while_its_ccs_is_the_clients_parent(home: Path) -> None:
    """Stale files and reused pids never hide a real terminal; a dead ccs's entry is deleted."""
    del home  # its HOME holds the helpers folder
    me, other = os.getpid(), os.getppid()
    folder = attach_pty.helpers_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "3001").write_text(str(me))  # ours: honoured
    (folder / "3002").write_text(str(other))  # a live process that is not its parent
    (folder / "3003").write_text("999999")  # its ccs is gone (no such pid)
    (folder / "junk").write_text("x")
    table = process_tree.ProcessTable(
        {
            3001: process_tree.Process(3001, me, "claude"),
            3002: process_tree.Process(3002, 301, "claude"),
            3003: process_tree.Process(3003, 999999, "claude"),
        }
    )
    assert attach_pty.helper_pids(table) == frozenset({3001})
    assert not (folder / "3003").exists()  # deleted
    assert (folder / "3002").exists()  # kept: its owner lives, it is just not honoured
    assert attach_pty.helper_pids(None) == frozenset()  # cannot check: every client counts


def test_helpers_live_in_ccs_state_folder(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # the real location, under this test's HOME
    monkeypatch.setenv("HOME", str(home))
    assert attach_pty.helpers_dir() == home / ".local" / "state" / "cc" / "attach"
