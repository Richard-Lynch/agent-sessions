"""The registry: every source read once, placed by ancestry, each source with its own status."""

import json

import pytest

from agent_sessions import core, registry
from agent_sessions.claude.state import State
from agent_sessions.config import parse_config
from tests.conftest import FIXTURES, FakeClaude, fixture_json
from tests.test_transcripts import SID, agent, stamp, user, write_transcript


def test_placement_and_statuses(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("default", (FIXTURES / "tmux_default.txt").read_text())
    fake_claude.tools.tmux_server("dead")
    reg = ctx.read()
    assert reg.sources["claude agents --json"] == "ok"
    assert reg.sources["process table"] == "ok"
    assert reg.sources["tmux:default"] == "ok"
    assert "tmux:dead" not in reg.sources  # a dead socket is not a problem
    by_ref = {s.ref: s for s in reg.sessions}
    editor = by_ref["00000000-0000-4000-8000-000000000101"]  # pid 2001 under Code Helper
    assert reg.placements[editor.ref] == "VS Code (external)"
    demo_interactive = by_ref["00000000-0000-4000-8000-000000000102"]  # pid 2002 under pane 501
    assert reg.placements[demo_interactive.ref] == "tmux:default (legacy)"
    assert reg.placements["00000000-0000-4000-8000-000000000103"] == "Unknown (external)"
    assert reg.placements["0a0a0a0a"] == "background"
    assert reg.unreadable == {}


def test_a_hung_tmux_server_is_reported_and_the_rest_still_listed(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: object
) -> None:
    del monkeypatch
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("hung")
    reg = ctx.read()
    assert reg.sources["tmux:hung"] == "cannot read: server did not answer in 2 s"
    assert reg.unreadable == {"tmux:hung": "cannot read: server did not answer in 2 s"}
    assert len(reg.sessions) == 8


def test_no_process_table_leaves_interactive_sessions_unplaced(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.remove("ps")
    reg = ctx.read()
    assert reg.sources["process table"] == "cannot read: no `ps` on PATH"
    assert reg.placements["00000000-0000-4000-8000-000000000101"] == registry.UNPLACED
    assert reg.placements["0a0a0a0a"] == "background"


def test_unreadable_agents_source_keeps_the_other_sources(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.set("agents_cmd", rc=1, stderr="no daemon")
    reg = ctx.read()
    assert reg.sessions == []
    assert reg.sources["claude agents --json"].startswith("cannot read:")
    assert reg.sources["process table"] == "ok"


def test_transcripts_join_only_with_all(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    write_transcript(ctx.paths.projects_dir)
    # A transcript of a session agents --json already lists is not duplicated.
    write_transcript(ctx.paths.projects_dir, "00000000-0000-4000-8000-00000000000a")
    plain = ctx.read()
    assert "transcripts" not in plain.sources
    assert all(s.kind != "transcript" for s in plain.sessions)
    reg = ctx.read(include_all=True)
    assert reg.sources["transcripts"] == "ok"
    assert "transcripts (re-read)" not in reg.sources  # a cost, never a status `list` exits on
    added = [s for s in reg.sessions if s.kind == "transcript"]
    assert [s.session_id for s in added] == [SID]
    assert added[0].state is State.STOPPED
    assert added[0].name == "fix the gallery grid"
    assert added[0].cwd == "/home/user/project"
    assert added[0].started_at_ms == 1_767_432_600_000  # 2026-01-03T09:30:00Z
    assert reg.placements[SID] == registry.NO_PLACEMENT
    assert reg.last[SID] == "please fix the gallery grid"
    assert ctx.paths.transcript_cache.exists()
    assert ctx.read(include_all=True).unreadable == {}


def _listers(ctx: core.Context) -> tuple[registry.Lister, ...]:
    return (registry.Lister("", ctx.claude, ctx.paths.projects_dir, ctx.paths.transcript_cache),)


def test_message_times_come_from_each_sessions_transcript(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    live = "00000000-0000-4000-8000-00000000000a"  # job 0a0a0a0a, in /home/user/project
    path = write_transcript(ctx.paths.projects_dir, live)
    with path.open("a") as out:
        out.write(agent(1, "text") + "\n" + user(2, promptSource="typed") + "\n")
    write_transcript(ctx.paths.projects_dir)  # a transcript cc never managed
    reg = ctx.read()
    assert reg.messages == {}  # no transcript read
    assert registry.message_times(_listers(ctx), reg.sessions) == {"0a0a0a0a": (stamp(1), stamp(2))}
    every = ctx.read(include_all=True)
    assert every.messages == {SID: ("", "")}  # a transcript read brings its own times
    assert every.unreadable == {}


def test_an_unreadable_transcript_folder_leaves_the_times_out(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))

    def boom(*_: object) -> object:
        msg = "disk went away"
        raise OSError(msg)

    monkeypatch.setattr(registry.transcripts, "lookup", boom)
    assert registry.message_times(_listers(ctx), ctx.read().sessions) == {}


def test_transcripts_not_present(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([], include_all=True)
    assert ctx.read(include_all=True).sources["transcripts"] == "not present"


def test_transcript_without_a_timestamp_uses_mtime(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([], include_all=True)
    folder = ctx.paths.projects_dir / "-home-user-x"
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    path.write_text(
        json.dumps({"type": "user", "cwd": "/home/user/x", "message": {"content": "hi"}}) + "\n"
    )
    [session] = ctx.read(include_all=True).sessions
    assert session.started_at_ms == int(path.stat().st_mtime * 1000)


def test_listing_shows_placement_and_last(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    write_transcript(ctx.paths.projects_dir)
    wide = core.Context(
        claude=ctx.claude,
        config=parse_config("[list]\nshow_stopped_days = 100000\n"),
        paths=ctx.paths,
        tmux_dir=ctx.tmux_dir,
    )
    listing = core.list_sessions(wide, include_all=True, now=1_767_432_700.0)
    rows = {row.session.ref: row for row in listing.rows}
    assert rows[SID].where == registry.NO_PLACEMENT
    assert rows[SID].last == "please fix the gallery grid"
    assert rows["0f0f0f0f"].where == registry.NO_PLACEMENT  # stopped background: nowhere
    text = core.format_plain(listing, now=1_767_432_700.0)
    assert "fix the gallery grid" in text
    assert "VS Code (external)" in text
