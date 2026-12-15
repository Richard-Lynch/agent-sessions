"""`cc list`, naming a session, `stop`, `attach` and completion, over the fake claude."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import core
from agent_sessions.claude import process
from agent_sessions.claude.state import State
from agent_sessions.errors import CcError, ClaudeFailedError, SourceUnreadableError
from tests.conftest import FIXTURES, FakeClaude, fixture_json

NOW = 1_700_000_000.0  # the fixtures' startedAt values are relative to this


def test_list_normalises_sorts_and_places(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    listing = core.list_sessions(ctx, now=NOW)
    assert listing.sources[core.AGENTS_SOURCE] == "ok"
    assert not [s for s in listing.sources.values() if s.startswith("cannot")]
    refs = [row.session.ref for row in listing.rows]
    assert refs[0] == "0c0c0c0c"  # waiting-one
    assert refs.index("0b0b0b0b") < refs.index("0a0a0a0a")  # busy before idle
    assert [row.session.state.value for row in listing.rows[:2]] == ["waiting", "busy"]
    where = {row.session.ref: row.where for row in listing.rows}
    assert where["0a0a0a0a"] == "background"
    assert where["00000000-0000-4000-8000-000000000101"] == "VS Code (external)"
    assert fake_claude.argvs() == [["agents", "--json"]]


def test_rc_column_comes_from_the_debug_log(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    ctx.paths.log_dir.mkdir(parents=True)
    ctx.paths.debug_log("0a0a0a0a").write_text((FIXTURES / "debug_connected.log").read_text())
    ctx.paths.debug_log("0b0b0b0b").write_text((FIXTURES / "debug_torn_down.log").read_text())
    # The heartbeat fixtures are stamped 2026-01-02T10:00Z; ask for RC relative to that.
    rc = {row.session.name: row.rc for row in core.list_sessions(ctx, now=1_767_348_041.0).rows}
    assert rc["demo"] == "ok"
    assert rc["busy-one"] == "down"
    assert rc["waiting-one"] == "?"  # no file yet
    assert rc["editor-one"] == core.NOT_APPLICABLE


def test_list_all_hides_ended_sessions_past_show_stopped_days(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    listing = core.list_sessions(ctx, include_all=True, now=NOW)
    names = {row.session.name for row in listing.rows}
    assert {"sofa", "t1", "dead-one", "resumed-one"} <= names
    assert "ancient" not in names  # stopped 40 days ago; the default window is 14
    assert fake_claude.argvs() == [["agents", "--json", "--all"]]
    rows = {row.session.name: row for row in listing.rows}
    assert rows["dead-one"].rc == core.NOT_APPLICABLE
    assert rows["dead-one"].session.state is State.DEAD


def test_unreadable_source_is_reported_never_an_empty_list(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.set("agents_cmd", rc=1, stderr="daemon says no")
    listing = core.list_sessions(ctx, now=NOW)
    assert listing.rows == ()
    assert listing.sources[core.AGENTS_SOURCE].startswith(
        "cannot read: `claude agents --json` exited 1"
    )
    assert "daemon says no" in listing.sources[core.AGENTS_SOURCE]


def test_a_claude_that_hangs_is_unreadable_within_the_timeout(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.set("agents_cmd", sleep=5)
    monkeypatch.setattr(process, "AGENTS_TIMEOUT", 0.2)
    listing = core.list_sessions(ctx, now=NOW)
    assert listing.sources[core.AGENTS_SOURCE] == (
        "cannot read: cannot read: `claude agents --json` did not answer in 0.2 s"
    )


def test_bad_json_is_unreadable(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents("{not json")
    assert "did not print JSON" in core.list_sessions(ctx, now=NOW).sources[core.AGENTS_SOURCE]


def test_no_claude_on_path(home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(SourceUnreadableError, match="no `claude` executable"):
        core.Context.load(home)


def test_unrunnable_claude(ctx: core.Context, fake_claude: FakeClaude) -> None:
    (fake_claude.bin_dir / "claude").write_text("")  # not a script any more
    with pytest.raises(SourceUnreadableError, match="could not be run"):
        ctx.claude.agents_json(include_all=False)


def write_messages(ctx: core.Context, sid: str, cwd: str, agent_s: int, user_s: int) -> None:
    """A transcript whose agent last replied `agent_s` and user last typed `user_s` before NOW."""

    def at(seconds: int) -> str:
        return core.iso_from_ms(int((NOW - seconds) * 1000))

    folder = ctx.paths.projects_dir / cwd.replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "user", "promptSource": "typed", "timestamp": at(user_s), "message": {}},
        {
            "type": "assistant",
            "timestamp": at(agent_s),
            "message": {"content": [{"type": "text", "text": "done"}]},
        },
    ]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def test_format_plain(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    write_messages(ctx, "00000000-0000-4000-8000-00000000000c", "/home/user/widgets", 120, 600)
    text = core.format_plain(core.list_sessions(ctx, now=NOW))
    lines = text.splitlines()
    assert lines[0].split() == [
        "NAME",
        "STATE",
        "RC",
        "BACKEND",
        "WHERE",
        "ATTACHED",
        "REPO",
        "STARTED",
        "AGENT",
        "USER",
        "UPDATED",
        "ID",
        "LAST",
    ]
    assert lines[1].split() == [
        "waiting-one",
        "waiting",
        "?",
        "bg",
        "background",
        "-",
        "widgets",
        "5h",
        "2m",
        "10m",
        "2m",  # UPDATED: the newest of the three
        "0c0c0c0c",
    ]
    demo = next(line for line in lines if line.endswith("0a0a0a0a"))
    assert demo.split()[:2] == ["demo", "idle"]
    assert demo.split()[-4:-2] == ["-", "-"]  # no transcript: unknown
    assert demo.split()[-2] == demo.split()[-5]  # UPDATED: its start, the only time known
    assert len(lines) == 1 + 8


def test_format_plain_empty_and_unreadable() -> None:
    assert core.format_plain(core.Listing(rows=(), sources={"x": "ok"})) == "no sessions"
    text = core.format_plain(
        core.Listing(rows=(), sources={"claude agents --json": "cannot read: gone"})
    )
    assert text == "(claude agents --json) cannot read: gone"


def test_the_times_in_json(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    write_messages(ctx, "00000000-0000-4000-8000-00000000000c", "/home/user/widgets", 120, 600)
    rows = {r.session.ref: r.as_dict() for r in core.list_sessions(ctx, now=NOW).rows}
    widgets = rows["0c0c0c0c"]
    assert widgets["started_at"] == core.iso_from_ms(int((NOW - 5 * 3600) * 1000))
    assert widgets["last_agent_at"] == core.iso_from_ms(int((NOW - 120) * 1000))
    assert widgets["last_user_at"] == core.iso_from_ms(int((NOW - 600) * 1000))
    assert (widgets["last_agent_s"], widgets["last_user_s"]) == (120, 600)
    demo = rows["0a0a0a0a"]
    assert (demo["last_agent_at"], demo["last_user_at"]) == (None, None)
    assert (demo["last_agent_s"], demo["last_user_s"]) == (None, None)


def test_time_helpers() -> None:
    assert core.iso_from_ms(1_700_000_000_123) == "2023-11-14T22:13:20.123Z"
    assert core.seconds_since("2023-11-14T22:13:20Z", NOW + 5) == 5
    assert core.seconds_since("2023-11-14T22:13:20", NOW + 5) == 5  # no zone: UTC
    assert core.seconds_since("2023-11-14T22:13:20Z", NOW - 5) == 0  # never negative
    assert core.seconds_since("", NOW) is None
    assert core.seconds_since("yesterday", NOW) is None
    assert (core.ago(None), core.ago(59), core.ago(3600)) == ("-", "59s", "1h")


def test_age() -> None:
    now = 1_000_000.0
    assert core.age(None, now) == "?"
    assert core.age(int((now - 5) * 1000), now) == "5s"
    assert core.age(int((now - 300) * 1000), now) == "5m"
    assert core.age(int((now - 7200) * 1000), now) == "2h"
    assert core.age(int((now - 9 * 86400) * 1000), now) == "9d"
    assert core.age(int((now + 60) * 1000), now) == "0s"


def test_listing_as_dict_round_trips_through_json(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    data = json.loads(json.dumps(core.list_sessions(ctx, now=NOW).as_dict()))
    first = data["sessions"][0]
    assert first["name"] == "waiting-one"
    assert first["state"] == "waiting"
    assert first["raw_state"] == "working"
    assert first["where"] == "background"
    assert first["last"] == ""
    assert data["sources"][core.AGENTS_SOURCE] == "ok"


# --- naming a session -----------------------------------------------------------------------------


def live_sessions(ctx: core.Context, fake_claude: FakeClaude) -> list[core.Session]:
    fake_claude.agents(fixture_json("agents_live.json"))
    return core.read_sessions(ctx, include_all=False)


def test_resolve_by_id_session_id_and_name(ctx: core.Context, fake_claude: FakeClaude) -> None:
    sessions = live_sessions(ctx, fake_claude)
    assert core.resolve("0b0b0b0b", sessions).name == "busy-one"
    assert core.resolve("00000000-0000-4000-8000-00000000000b", sessions).name == "busy-one"
    assert core.resolve("busy-one", sessions).id == "0b0b0b0b"
    # `demo` is both a background and an interactive session: the background one wins.
    assert core.resolve("demo", sessions).id == "0a0a0a0a"


def test_resolve_refusals(ctx: core.Context, fake_claude: FakeClaude) -> None:
    sessions = live_sessions(ctx, fake_claude)
    with pytest.raises(CcError, match="interactive session outside cc"):
        core.resolve("editor-one", sessions)
    with pytest.raises(CcError, match="no session 0f0f0f0f"):
        core.resolve("0f0f0f0f", sessions)
    with pytest.raises(CcError, match="no session named 'nothing'"):
        core.resolve("nothing", sessions)
    twin = next(s for s in sessions if s.id == "0a0a0a0a")
    doubled = [*sessions, replace(twin, id="0a0a0a0b")]
    with pytest.raises(CcError, match=r"names 2 sessions \(0a0a0a0a, 0a0a0a0b\)"):
        core.resolve("demo", doubled)


def test_attach_argv_and_stop(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    assert core.attach_argv(ctx, "busy-one") == [str(ctx.claude.exe), "attach", "0b0b0b0b"]
    stopped = core.stop_session(ctx, "demo")
    assert stopped.id == "0a0a0a0a"
    assert ["stop", "0a0a0a0a"] in fake_claude.argvs()


def test_stop_failure_surfaces_claudes_words(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.set("stop", rc=1, stderr="No such session")
    with pytest.raises(ClaudeFailedError, match="exited 1: No such session"):
        core.stop_session(ctx, "demo")


def test_completion_is_live_background_names_and_ids(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    words = core.completion_names("", load=lambda: ctx)
    assert "demo" in words
    assert "0a0a0a0a" in words
    assert "editor-one" not in words  # interactive: nothing to attach to
    assert words.count("demo") == 1
    assert core.completion_names("bu", load=lambda: ctx) == ["busy-one"]
    assert fake_claude.argvs() == [["agents", "--json"]] * 2  # live state only, no --all


def test_completion_swallows_unreadable_sources(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.set("agents_cmd", rc=2)
    assert core.completion_names("", load=lambda: ctx) == []
