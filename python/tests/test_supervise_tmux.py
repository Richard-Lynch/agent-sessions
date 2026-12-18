"""The supervisor logs the agents tmux server going away or being replaced (#214)."""

import json
from pathlib import Path

import pytest

from agent_sessions import core, supervise
from agent_sessions.claude import tmux
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_core_new import FAST, ID, SID
from tests.test_core_new import record as bg_record
from tests.test_supervise import configured

NOW = 1_800_000_000.0
UP = 1_799_990_000  # 2027-01-15 in UTC


class FakeServer:
    """What `Server.info` answers; a test changes it between ticks. None: no server."""

    def __init__(self, info: tmux.ServerInfo | None) -> None:
        self.info = info
        self.error: SourceUnreadableError | None = None

    def __call__(self) -> tmux.ServerInfo | None:
        if self.error:
            raise self.error
        return self.info


def watcher(ctx: core.Context, server: FakeServer) -> supervise.Supervisor:
    return supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, tmux_info=server)


def log_of(ctx: core.Context) -> list[str]:
    path = ctx.paths.log_dir / "supervise.log"
    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines() if "tmux server" in line]


def test_a_replaced_server_is_logged_with_the_sessions_lost_and_no_keepalive(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)  # no [[keepalive]] at all
    fake_claude.agents([bg_record("alerting")])
    fake_claude.agents([bg_record("alerting")], include_all=True)
    name = tmux.session_name(SID)
    server = FakeServer(tmux.ServerInfo(1234, UP, (name, "agents-ffffffffffff")))
    sup = watcher(ctx, server)
    sup.tick(NOW)
    sup.tick(NOW + 15)
    assert log_of(ctx) == []  # same server: silent
    server.info = tmux.ServerInfo(5678, UP + 9000, ())
    sup.tick(NOW + 30)
    (line,) = log_of(ctx)
    assert "tmux server agents: pid 1234 (up since 2027-" in line
    assert "replaced by pid 5678" in line
    assert f"lost: alerting ({ID}), agents-ffffffffffff" in line
    sup.tick(NOW + 45)
    assert len(log_of(ctx)) == 1  # told once


def test_a_gone_server_is_logged_once_and_its_return_too(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    server = FakeServer(tmux.ServerInfo(1234, UP, ("agents-aaaaaaaaaaaa",)))
    sup = watcher(ctx, server)
    sup.tick(NOW)
    server.info = None
    sup.tick(NOW + 15)
    sup.tick(NOW + 30)
    (line,) = log_of(ctx)
    assert line.endswith("gone; lost: agents-aaaaaaaaaaaa")
    assert "tmux server agents: pid 1234 (up since " in line
    server.info = tmux.ServerInfo(99, UP + 5000, ("agents-bbbbbbbbbbbb",))
    sup.tick(NOW + 45)
    assert "pid 99 (up since" in log_of(ctx)[1]
    assert "started; it was gone since pid 1234" in log_of(ctx)[1]


def test_an_unreadable_server_is_not_a_gone_one(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    server = FakeServer(tmux.ServerInfo(1234, UP, ("agents-aaaaaaaaaaaa",)))
    sup = watcher(ctx, server)
    sup.tick(NOW)
    server.error = SourceUnreadableError("cannot read: tmux server agents did not answer")
    sup.tick(NOW + 15)
    sup.tick(NOW + 30)
    assert len(log_of(ctx)) == 1  # the failure, once
    assert "gone" not in log_of(ctx)[0]
    server.error = None
    sup.tick(NOW + 45)
    assert len(log_of(ctx)) == 1  # the same server is back: nothing to say


def test_a_restarted_supervisor_remembers_the_server_it_saw(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    server = FakeServer(tmux.ServerInfo(1234, UP, ("agents-aaaaaaaaaaaa",)))
    watcher(ctx, server).tick(NOW)
    state = ctx.paths.log_dir / "supervise-state.json"
    reborn = watcher(ctx, FakeServer(tmux.ServerInfo(777, UP + 1, ())))
    reborn.tmux_seen = supervise.read_tmux_seen(state)
    reborn.tick(NOW + 15)
    (line,) = log_of(ctx)
    assert "pid 1234" in line
    assert "replaced by pid 777" in line
    assert "lost: agents-aaaaaaaaaaaa" in line


def test_a_session_resumed_into_the_new_server_still_counts_as_lost(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([bg_record("alerting")])
    fake_claude.agents([bg_record("alerting")], include_all=True)
    name = tmux.session_name(SID)
    server = FakeServer(tmux.ServerInfo(1234, UP, (name,)))
    sup = watcher(ctx, server)
    sup.tick(NOW)
    server.info = tmux.ServerInfo(5678, UP + 9000, (name,))
    sup.tick(NOW + 15)
    (line,) = log_of(ctx)
    assert f"lost: alerting ({ID}, back)" in line


def test_a_keepalive_keyed_tmux_does_not_collide_with_the_watch(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(
        home, fake_claude, '[[keepalive]]\nkey = "tmux"\nname = "demo"\npermission = "plan"\n'
    )
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    server = FakeServer(None)
    server.error = SourceUnreadableError("cannot read: tmux server agents did not answer")
    sup = watcher(ctx, server)
    sup.tick(NOW)
    sup.tick(NOW + 15)
    assert len(log_of(ctx)) == 1  # the watch, once
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert "tmux: " in log  # the keepalive's own lines still reach the log


def test_gone_is_saved_even_when_the_tick_cannot_read_sessions(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    server = FakeServer(tmux.ServerInfo(1234, UP, ("agents-aaaaaaaaaaaa",)))
    sup = watcher(ctx, server)
    sup.tick(NOW)
    server.info = None
    fake_claude.set("agents_cmd", rc=1, stderr="no daemon")
    sup.tick(NOW + 15)
    seen = supervise.read_tmux_seen(ctx.paths.log_dir / "supervise-state.json")
    assert seen is not None
    assert seen.gone


def test_run_loads_the_server_a_previous_supervisor_saw(
    home: Path, fake_claude: FakeClaude
) -> None:
    """Through `run`, against the fake tmux: deleting the state load in `run` fails this."""
    ctx = configured(home, fake_claude)
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    fake_claude.tools.tmux_server("agents")  # the fake answers pid 4242
    fake_claude.tools.tmux_dir.chmod(0o700)
    state = ctx.paths.log_dir / "supervise-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    seen = {"pid": 1234, "started": UP, "sessions": {"agents-aaaaaaaaaaaa": "alerting (x)"}}
    state.write_text(json.dumps({"tmux": seen}), encoding="utf-8")
    assert supervise.run(ctx, once=True, online=lambda: True) == 0
    (line,) = log_of(ctx)
    assert "pid 1234" in line
    assert "replaced by pid 4242" in line
    assert "lost: alerting (x)" in line


def test_server_info_answers_none_for_a_dead_socket_and_raises_for_the_rest(
    home: Path, fake_claude: FakeClaude
) -> None:
    tools, folder = fake_claude.tools, fake_claude.tools.tmux_dir
    tools.tmux_server("dead")
    folder.chmod(0o700)
    assert tmux.Server.named("dead", folder).info() is None
    assert tmux.Server.named("absent", folder).info() is None  # no socket at all
    tools.tmux_server("hung")
    hung = tmux.Server(folder / "hung", timeout=0.3)
    with pytest.raises(SourceUnreadableError, match="did not answer"):
        hung.info()
    tools.tmux_server("other", "garbage\n")
    with pytest.raises(SourceUnreadableError, match="not a pid and start time"):
        tmux.Server.named("other", folder).info()
    tools.tmux_server("blank", "")  # a live server answering nothing is not a gone one
    with pytest.raises(SourceUnreadableError):
        tmux.Server.named("blank", folder).info()
    del home


def test_parse_server_info_reads_pid_start_and_sessions() -> None:
    assert tmux.parse_server_info("12 1800000000\n", "agents-aaaa\na b\n") == tmux.ServerInfo(
        12, 1_800_000_000, ("agents-aaaa", "a b")
    )
    assert tmux.parse_server_info("12 1800000000", "").sessions == ()  # live, no sessions
    with pytest.raises(SourceUnreadableError):
        tmux.parse_server_info("", "")
