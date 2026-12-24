"""The supervisor: the ported decision table, then whole ticks over the fake claude."""

import json
import os
import threading
import unittest.mock
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, sessions, supervise
from agent_sessions.claude.debug_log import HEARTBEAT_STALE, TORN_DOWN, Bridge
from agent_sessions.config import config_path
from agent_sessions.crew import identity, mailbox
from tests.conftest import FakeClaude, fixture_json, landing
from tests.test_core_new import CONNECTED, FAST, ID, SID
from tests.test_core_new import record as bg_record
from tests.test_core_send import ps_fails

# Resume and adopt refuse an untrusted folder; trust itself is tested in test_core_trust_gate.py.
pytestmark = pytest.mark.usefixtures("trusted_tmp")

NOW = 1_800_000_000.0
HEALTHY = Bridge(state="connected", heartbeat=NOW - 20, connected=True, lines=3)
STALE = Bridge(state="connected", heartbeat=NOW - HEARTBEAT_STALE - 1, connected=True, lines=3)
DOWN = Bridge(state=TORN_DOWN, heartbeat=NOW - 20, connected=True, lines=3)
EMPTY = Bridge(state=None, heartbeat=None, connected=False, lines=0)


def obs(
    bridge: Bridge | None = HEALTHY,
    *,
    alive: bool = True,
    online: bool = True,
    busy: bool = False,
    attached: bool = False,
) -> supervise.Observation:
    return supervise.Observation(
        NOW, alive=alive, online=online, busy=busy, attached=attached, bridge=bridge
    )


def old_mem(
    *,
    healed_at: float = 0.0,
    woke_at: float = 0.0,
    unhealthy_since: float = 0.0,
    respawns: int = 0,
    next_restart_at: float = 0.0,
) -> supervise.Memory:
    return supervise.Memory(
        started_at=NOW - 3600,
        healed_at=healed_at,
        woke_at=woke_at,
        unhealthy_since=unhealthy_since,
        respawns=respawns,
        next_restart_at=next_restart_at,
    )


# --- decide: the ported table ---------------------------------------------------------------------


def test_healthy_is_ok() -> None:
    assert supervise.decide(obs(), old_mem()) == ("ok", "connected")


def test_dead_resumes_and_respects_backoff() -> None:
    assert supervise.decide(obs(alive=False), old_mem()) == ("resume", "not running")
    assert supervise.decide(obs(alive=False), old_mem(next_restart_at=NOW + 60))[0] == "wait"


@pytest.mark.parametrize("bridge", [STALE, DOWN, EMPTY, None])
def test_unhealthy_bridge_respawns_first(bridge: Bridge | None) -> None:
    assert supervise.decide(obs(bridge), old_mem())[0] == "respawn"


def test_attached_types_remote_control_instead_of_respawning() -> None:
    assert supervise.decide(obs(DOWN, attached=True), old_mem())[0] == "type_rc"


def test_a_step_gets_grace_then_escalates_to_a_second_respawn_then_restart() -> None:
    assert (
        supervise.decide(obs(DOWN), old_mem(healed_at=NOW - supervise.HEAL_GRACE + 5))[0] == "wait"
    )
    one = old_mem(healed_at=NOW - supervise.HEAL_GRACE - 5, respawns=1)
    assert supervise.decide(obs(DOWN), one)[0] == "respawn"
    two = old_mem(healed_at=NOW - supervise.HEAL_GRACE - 5, respawns=2)
    assert supervise.decide(obs(DOWN), two) == (
        "restart",
        "bridge torn down; 2 respawns did not fix it",
    )
    assert supervise.decide(obs(DOWN), old_mem(respawns=2, next_restart_at=NOW + 60))[0] == "wait"


def test_offline_never_acts() -> None:
    assert supervise.decide(obs(DOWN, online=False), old_mem(healed_at=NOW - 999)) == (
        "wait",
        "bridge torn down; the network is down",
    )


def test_startup_and_wake_grace() -> None:
    assert (
        supervise.decide(
            obs(EMPTY), supervise.Memory(started_at=NOW - supervise.STARTUP_GRACE + 5)
        )[0]
        == "wait"
    )
    assert (
        supervise.decide(obs(STALE), old_mem(woke_at=NOW - supervise.WAKE_GRACE + 5))[0] == "wait"
    )
    assert (
        supervise.decide(obs(STALE), old_mem(woke_at=NOW - supervise.WAKE_GRACE - 5))[0]
        == "respawn"
    )


def test_busy_waits_up_to_cap() -> None:
    assert supervise.decide(obs(DOWN, busy=True), old_mem(unhealthy_since=NOW - 30))[0] == "wait"
    late = old_mem(unhealthy_since=NOW - supervise.BUSY_CAP - 1)
    assert supervise.decide(obs(DOWN, busy=True), late)[0] == "respawn"


def test_attached_wins_over_a_restart_escalation() -> None:
    two = old_mem(healed_at=NOW - supervise.HEAL_GRACE - 5, respawns=2)
    assert supervise.decide(obs(DOWN, attached=True), two)[0] == "type_rc"


def test_bridge_problem_wording() -> None:
    assert supervise.bridge_problem(obs(None)) == "no debug log for this generation"
    assert supervise.bridge_problem(obs(EMPTY)) == "bridge state is unknown"
    assert supervise.bridge_problem(obs(STALE)) == "last bridge heartbeat 181s ago"
    assert supervise.bridge_problem(obs(Bridge("connected", None, connected=True, lines=1))) == (
        "last bridge heartbeat never"
    )


def test_backoff_doubles_to_the_cap() -> None:
    assert [supervise.backoff(n) for n in (1, 2, 3, 6, 9)] == [30, 60, 120, 900, 900]


def test_is_online_handles_a_refused_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervise, "ONLINE_HOST", ("127.0.0.1", 9))
    assert supervise.is_online(timeout=0.5) is False


# --- ticks over the fake claude -------------------------------------------------------------------


def stamp(seconds_ago: float) -> str:
    at = datetime.now(tz=UTC).timestamp() - seconds_ago
    return datetime.fromtimestamp(at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def debug_log(
    ctx: core.Context, session_id: str, *, heartbeat_age: float, torn_down: bool = False
) -> None:
    path = ctx.paths.debug_log(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"{stamp(heartbeat_age + 5)} [DEBUG] [bridge:repl] handleStateChange state=connected",
        f"{stamp(heartbeat_age)} [DEBUG] CCRClient: Heartbeat sent",
    ]
    if torn_down:
        lines.append(f"{stamp(heartbeat_age - 1)} [DEBUG] [remote-bridge] Torn down")
    path.write_text("".join(f"{line}\n" for line in lines))


def configured(home: Path, fake: FakeClaude, *entries: str) -> core.Context:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text("".join(entries))
    return core.Context.load(home, tmux_dir=fake.tools.tmux_dir)


K1 = '[[keepalive]]\nkey = "k1"\nname = "demo"\npermission = "plan"\n'
K2 = '[[keepalive]]\nkey = "k2"\nname = "busy-one"\npermission = "settings"\n'
LIVE_TWO = [
    bg_record("demo"),
    bg_record("busy-one", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b"),
]


def supervisor(ctx: core.Context) -> supervise.Supervisor:
    return supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)


def test_a_starting_supervisor_refreshes_the_saved_names(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([], include_all=True)
    seen: list[core.Context] = []
    monkeypatch.setattr(core, "refresh_names", seen.append)
    assert supervise.run(ctx, once=True, online=lambda: False) == 0
    assert seen == [ctx]


def test_crew_lock_permission_does_not_stop_tick(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([], include_all=True)
    sessions.update(
        ctx.paths, SID, lambda _: sessions.Record(backend="bg", dir="/work", name="demo")
    )
    original = Path.chmod

    def chmod(path: Path, mode: int, **kwargs: bool) -> None:
        if path == ctx.paths.state_dir / "crew":
            msg = "permission denied"
            raise PermissionError(msg)
        original(path, mode, **kwargs)

    monkeypatch.setattr(Path, "chmod", chmod)
    assert supervisor(ctx).tick() == {}


def test_two_entries_with_opposite_health_only_the_bad_one_acts(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1, K2)
    fake_claude.agents(LIVE_TWO)
    fake_claude.agents(LIVE_TWO, include_all=True)
    debug_log(ctx, ID, heartbeat_age=10)  # k1 healthy
    debug_log(ctx, "0b0b0b0b", heartbeat_age=HEARTBEAT_STALE + 60)  # k2 stale
    sup = supervisor(ctx)
    decisions = sup.tick()
    assert decisions["k1"] == ("ok", "connected")
    assert decisions["k2"][0] == "respawn"
    assert decisions["k2"][1].endswith("-> respawned 0b0b0b0b")
    assert [a for a in fake_claude.argvs() if a[0] == "respawn"] == [["respawn", "0b0b0b0b"]]
    # The first tick bound both entries by name; from now on only the ids count.
    bindings = keepalive.read_bindings(ctx.paths)
    assert bindings["k1"].id == ID
    assert bindings["k2"].id == "0b0b0b0b"
    state = json.loads((ctx.paths.log_dir / "supervise-state.json").read_text())
    assert state["decisions"]["k2"]["action"] == "respawn"
    assert state["memory"]["k2"]["respawns"] == 1
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert "k1: bound to 0a0a0a0a" in log
    assert "k2: respawn:" in log
    # Within HEAL_GRACE the next tick waits; a healthy k1 is not logged again.
    lines_before = log.count("\n")
    second = sup.tick()
    assert second["k2"][0] == "wait"
    assert "heal in progress" in second["k2"][1]
    assert (ctx.paths.log_dir / "supervise.log").read_text().count("\n") == lines_before + 1


def test_the_first_unhealthy_tick_of_a_busy_session_waits(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    busy = bg_record("demo", status="busy", state="working")
    fake_claude.agents([busy])
    fake_claude.agents([busy], include_all=True)
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    action, reason = supervisor(ctx).tick()["k1"]
    assert action == "wait"
    assert reason.endswith("; mid-turn")
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())


def test_one_entry_failing_does_not_end_the_tick(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1, K2)
    fake_claude.agents(LIVE_TWO)
    fake_claude.agents(LIVE_TWO, include_all=True)
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    debug_log(ctx, "0b0b0b0b", heartbeat_age=HEARTBEAT_STALE + 60)
    fake_claude.set("respawn", rc=1, stderr="daemon refused")
    decisions = supervisor(ctx).tick()
    assert decisions["k1"][0] == "respawn"
    assert "FAILED: `claude respawn 0a0a0a0a` exited 1: daemon refused" in decisions["k1"][1]
    assert decisions["k2"][0] == "respawn"  # the second entry was still handled


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")
def test_an_unreadable_transcript_folder_does_not_stop_the_tick(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1, K2)
    fake_claude.agents(LIVE_TWO)
    fake_claude.agents(LIVE_TWO, include_all=True)
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    debug_log(ctx, "0b0b0b0b", heartbeat_age=HEARTBEAT_STALE + 60)
    projects = ctx.paths.projects_dir
    projects.mkdir(parents=True)
    projects.chmod(0)
    try:
        decisions = supervisor(ctx).tick()
    finally:
        projects.chmod(0o700)
    assert decisions["k1"][0] == "respawn"
    assert decisions["k2"][0] == "respawn"


def test_a_renamed_keepalive_session_is_still_supervised_by_id(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("something-else")])
    fake_claude.agents([bg_record("something-else")], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    debug_log(ctx, ID, heartbeat_age=10)
    assert supervisor(ctx).tick()["k1"] == ("ok", "connected")


def test_stop_force_pauses_then_the_tick_leaves_it_stopped(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    keepalive.bind(
        ctx.paths, "k1", core.resolve("demo", core.read_sessions(ctx, include_all=False))
    )
    with pytest.raises(core.CcError, match="keepalive session 'k1'"):
        core.stop_session(ctx, "demo")
    stopped = core.stop_session(ctx, "demo", force=True)
    assert stopped.id == ID
    assert keepalive.is_paused(ctx.paths, "k1")
    assert ["stop", ID] in fake_claude.argvs()
    fake_claude.agents([])
    fake_claude.agents(
        [bg_record("demo", state="stopped", pid=None, status=None)], include_all=True
    )
    assert supervisor(ctx).tick()["k1"] == ("wait", "paused (cc keep off)")
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())
    core.keep(ctx, "k1", on=True)
    assert not keepalive.is_paused(ctx.paths, "k1")


def test_a_dead_entry_is_resumed_with_backoff(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(home, fake_claude, K1)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    dead = bg_record("demo", state="done", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([dead], include_all=True, before_start=True)
    fake_claude.agents([bg_record("demo", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    sup = supervisor(ctx)
    action, reason = sup.tick()["k1"]
    assert action == "resume"
    assert reason.startswith("not running -> resumed 0a0a0a0a")
    assert ["--bg", "--resume", SID] in fake_claude.argvs()
    assert sup.memories["k1"].restarts == 1
    assert sup.memories["k1"].next_restart_at > 0
    # Dead again at once: the backoff holds.
    fake_claude.agents([dead], include_all=True)
    action, reason = sup.tick()["k1"]
    assert action == "wait"
    assert "backing off" in reason


def test_an_unbound_entry_with_no_live_namesake_starts_fresh(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(
        home,
        fake_claude,
        f'[[keepalive]]\nkey = "k1"\nname = "demo"\ndir = "{tmp_path}"\npermission = "plan"\n',
    )
    fake_claude.agents([])
    fake_claude.agents([], include_all=True, before_start=True)
    fake_claude.agents([bg_record("demo", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    action, reason = supervisor(ctx).tick()["k1"]
    assert action == "resume"
    assert "-> started 0a0a0a0a" in reason
    bg = next(a for a in fake_claude.argvs() if a[0] == "--bg")
    assert "--permission-mode" in bg
    assert bg[bg.index("--permission-mode") + 1] == "plan"
    assert keepalive.read_bindings(ctx.paths)["k1"].id == ID


def test_a_fresh_session_still_starting_is_not_resumed_at_the_next_tick(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    """A slow start outlasts the first backoff; a resume then could start it twice."""
    ctx = configured(
        home,
        fake_claude,
        f'[[keepalive]]\nkey = "k1"\nname = "demo"\ndir = "{tmp_path}"\npermission = "plan"\n',
    )
    fake_claude.agents([])
    fake_claude.agents([], include_all=True, before_start=True)
    starting = bg_record("demo", cwd=str(tmp_path), pid=None, status=None)
    fake_claude.agents([starting], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    sup = supervisor(ctx)
    began = datetime.now(tz=UTC).timestamp()
    assert "(starting)" in sup.tick(began)["k1"][1]
    action, reason = sup.tick(began + supervise.STARTUP_GRACE - 1)["k1"]
    assert (action, "backing off" in reason) == ("wait", True)
    assert len([a for a in fake_claude.argvs() if a[0] == "--bg"]) == 1


def test_a_bound_session_still_starting_is_left_to_come_up(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(home, fake_claude, K1)
    began = datetime.now(tz=UTC).timestamp()
    starting = bg_record(
        "demo", cwd=str(tmp_path), pid=None, status=None, startedAt=int(began * 1000)
    )
    fake_claude.agents([])
    fake_claude.agents([starting], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.read_sessions(ctx, include_all=True)[0])
    sup = supervisor(ctx)
    assert "is still starting; waiting for it" in sup.tick(began)["k1"][1]
    action, _ = sup.tick(began + supervise.STARTUP_GRACE - 1)["k1"]
    assert action == "wait"
    assert not [a for a in fake_claude.argvs() if a[0] == "--bg"]


def test_respawn_never_happens_while_attached(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    action, reason = supervisor(ctx).tick()["k1"]
    assert action == "type_rc"
    assert reason.endswith("-> typed /remote-control")
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())
    assert b"/remote-control" in fake_claude.typed()


def test_respawn_never_happens_when_ps_cannot_tell(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #78: unknown is the safe side, so the supervisor treats it as attached."""
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    ps_fails(monkeypatch)
    sup = supervisor(ctx)
    action, reason = sup.tick()["k1"]
    assert action == "type_rc"
    assert "a terminal is attached, so no respawn" in reason
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())
    assert any("cannot read: ps hung; treated as attached" in line for line in sup.log_lines)


def test_type_rc_refused_by_the_send_gate_is_reported_not_forced(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    fake_claude.screen(ID, "real_typed")  # half-typed input: never cleared, never typed over
    action, reason = supervisor(ctx).tick()["k1"]
    assert action == "type_rc"
    assert "could not type /remote-control: not sending: the input box holds text" in reason
    assert fake_claude.typed() == b"\x1a"


def test_two_failed_respawns_restart_per_the_entry_mode(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(
        home,
        fake_claude,
        K1.replace('permission = "plan"\n', 'permission = "plan"\nrestart = "resume"\n'),
    )
    live = bg_record("demo", cwd=str(tmp_path))
    stopped = bg_record("demo", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([live])
    fake_claude.agents([live], include_all=True, before_start=True)  # the tick's own read
    del stopped  # after the stop the fake lists it stopped, until `--bg` brings it back
    fake_claude.agents([live], include_all=True)  # woken again
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60, torn_down=True)
    sup = supervisor(ctx)
    sup.memories["k1"] = supervise.Memory(started_at=1.0, respawns=2, healed_at=1.0)
    action, reason = sup.tick()["k1"]
    assert action == "restart"
    assert "2 respawns did not fix it -> resumed" in reason
    argvs = fake_claude.argvs()
    assert ["stop", ID] in argvs
    assert ["--bg", "--resume", SID] in argvs
    assert sup.memories["k1"].respawns == 0


def test_fresh_restart_mode_starts_a_new_session_on_bg_even_with_tmux_the_default(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(
        home,
        fake_claude,
        '[new]\nbackend = "tmux"\n',
        f'[[keepalive]]\nkey = "k1"\nname = "demo"\ndir = "{tmp_path}"\n'
        'permission = "plan"\nrestart = "fresh"\n',
    )
    live = bg_record("demo", cwd=str(tmp_path))
    fake_claude.agents([live], call=1)
    fake_claude.agents([live], call=2)
    fake_claude.agents([])
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    sup = supervisor(ctx)
    sup.memories["k1"] = supervise.Memory(started_at=1.0, respawns=2, healed_at=1.0)
    action, reason = sup.tick()["k1"]
    assert action == "restart"
    assert "-> started 0a0a0a0a" in reason
    bg = next(a for a in fake_claude.argvs() if a[0] == "--bg")
    assert "--resume" not in bg
    assert "--name" in bg


def test_a_paused_entry_is_skipped_even_after_the_lock(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    sup = supervisor(ctx)
    session = core.resolve("demo", core.read_sessions(ctx, include_all=False))
    keepalive.bind(ctx.paths, "k1", session)
    keepalive.set_paused(ctx.paths, "k1", paused=True)
    assert sup.act(ctx.config.keepalive[0], session, supervise.RESPAWN, NOW) == (
        "paused while waiting for the lock; nothing done"
    )
    assert sup.act(ctx.config.keepalive[0], None, supervise.RESPAWN, NOW) == "no session to act on"


def test_a_pause_set_meanwhile_stops_a_resume(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    fake_claude.agents([])
    fake_claude.agents(
        [bg_record("demo", state="stopped", pid=None, status=None)], include_all=True
    )
    sup = supervisor(ctx)
    original = keepalive.read_bindings

    def pause_then_read(paths: core.Paths) -> dict[str, keepalive.Binding]:
        keepalive.set_paused(paths, "k1", paused=True)  # `cc keep off` lands between the checks
        return original(paths)

    sup.memories["k1"] = supervise.Memory()
    with unittest.mock.patch.object(keepalive, "read_bindings", pause_then_read):
        note = sup.act(ctx.config.keepalive[0], None, supervise.RESUME, NOW)
    assert note == "paused while waiting for the lock; nothing done"
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())


def test_wake_detection_and_unreadable_sessions(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    sup = supervisor(ctx)
    sup.memories["k1"] = supervise.Memory()
    sup._wall -= 10 * supervise.TICK  # the wall clock jumped: the Mac slept
    fake_claude.set("agents_cmd", rc=1, stderr="no daemon")
    assert sup.tick() == {}
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert "woke from" in log
    assert "cannot read sessions" in log
    assert sup.memories["k1"].woke_at > 0


def test_run_is_single_instance_and_once(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    debug_log(ctx, ID, heartbeat_age=10)
    lock = keepalive.try_supervisor_lock(ctx.paths)
    assert lock is not None
    assert supervise.run(ctx, once=True, online=lambda: True) == 0
    assert "another supervisor holds the lock" in (ctx.paths.log_dir / "supervise.log").read_text()
    lock.release()
    slept: list[float] = []
    assert supervise.run(ctx, once=True, sleep=slept.append, online=lambda: True) == 0
    assert slept == []
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert "supervising 1 keepalive" in log
    assert "k1: ok: connected" in log
    # The loop form: tick, sleep, tick… stop it from the sleep.
    calls: list[float] = []

    def stop(seconds: float) -> None:
        calls.append(seconds)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        supervise.run(ctx, sleep=stop, tick=1.5, online=lambda: True)
    assert calls == [1.5]
    again = keepalive.try_supervisor_lock(ctx.paths)
    assert again is not None  # released in finally
    again.release()


def test_concurrent_resumes_make_one_session(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    fake_claude.agents([bg_record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    outcomes: list[str] = []

    def resume() -> None:
        outcomes.append(core.resume_session(ctx, SID, detach=True, pacing=FAST).outcome)

    threads = [threading.Thread(target=resume) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["RC pending", "already running"]
    assert [a for a in fake_claude.argvs() if a[0] == "--bg"] == [["--bg", "--resume", SID]]


COPY_ID = "0c0c0c0c"
COPY_SID = "00000000-0000-4000-8000-00000000000c"


def test_a_resume_that_comes_back_as_a_copy_is_stopped_not_bound(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(home, fake_claude, K1)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    dead = bg_record("demo", state="done", pid=None, status=None, cwd=str(tmp_path))
    copy = bg_record(
        "demo",
        id=COPY_ID,
        sessionId=COPY_SID,
        cwd=str(tmp_path),
        startedAt=int(datetime.now(tz=UTC).timestamp() * 1000) + 600_000,  # after any launch
    )
    fake_claude.agents([])
    fake_claude.agents([dead], include_all=True, before_start=True)
    fake_claude.agents([dead, copy], include_all=True)
    fake_claude.set("bg", stdout="", debug_lines=CONNECTED)  # no `backgrounded · <id>` line
    fake_claude.logs(COPY_ID, "")
    debug_log(ctx, ID, heartbeat_age=10)
    action, reason = supervisor(ctx).tick()["k1"]
    # Never a second writer (issue #13 §4): the copy is found, stopped by its own id, and not
    # bound; the binding stays on the conversation, which the next resume brings back.
    assert action == "resume"
    assert "claude started a COPY of demo" in reason
    assert ["stop", COPY_ID] in fake_claude.argvs()
    assert keepalive.read_bindings(ctx.paths)["k1"].id == ID


def test_an_unbound_copy_of_a_keepalive_session_is_stopped(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    twin = bg_record("demo", id=COPY_ID, sessionId=COPY_SID)
    other = bg_record("demo", id="0d0d0d0d", sessionId=SID[:-1] + "d", cwd="/elsewhere")
    fake_claude.agents([bg_record("demo"), twin, other])
    fake_claude.agents([bg_record("demo"), twin, other], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    debug_log(ctx, ID, heartbeat_age=10)
    assert supervisor(ctx).tick()["k1"] == ("ok", "connected")
    stops = [a for a in fake_claude.argvs() if a[0] == "stop"]
    assert stops == [["stop", COPY_ID]]  # not the bound one, not the one in another folder
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert f"k1: stopped {COPY_ID}, an unbound copy of {ID}" in log


def test_the_tick_follows_claudes_debug_log_rotation(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)  # the frozen pre-rotation file
    live = ctx.paths.log_dir / "pending-1.debug.log"
    (ctx.paths.log_dir / "pending-1.debug.log.1").symlink_to(f"{ID}.debug.log")
    fresh = f"{stamp(10)} [DEBUG] CCRClient: Heartbeat sent\n"
    live.write_text(f"{stamp(15)} [DEBUG] [bridge:repl] handleStateChange state=connected\n{fresh}")
    assert supervisor(ctx).tick()["k1"] == ("ok", "connected")
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert f"k1: re-linked {ID}.debug.log after claude rotated it" in log


def test_a_same_named_session_in_another_folder_is_not_taken_as_the_copy(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(home, fake_claude, K1)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bg_record("demo")]))[0])
    dead = bg_record("demo", state="done", pid=None, status=None, cwd=str(tmp_path))
    stranger = bg_record(
        "demo",
        id=COPY_ID,
        sessionId=COPY_SID,
        cwd="/elsewhere",
        startedAt=int(datetime.now(tz=UTC).timestamp() * 1000) + 600_000,  # after any launch
    )
    fake_claude.agents([])
    fake_claude.agents([dead], include_all=True, call=1)
    fake_claude.agents([dead], include_all=True, call=2)
    fake_claude.agents([dead, stranger], include_all=True)
    fake_claude.set("bg", stdout="")
    fake_claude.logs(ID, "")
    action, reason = supervisor(ctx).tick()["k1"]
    assert action == "resume"
    assert "is dead right after starting" in reason  # the stranger was not taken
    assert keepalive.read_bindings(ctx.paths)["k1"].id == ID


def test_unnamed_sessions_are_never_stopped_as_copies(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)
    bound = bg_record("")
    other = bg_record("", id=COPY_ID, sessionId=COPY_SID)
    fake_claude.agents([bound, other])
    fake_claude.agents([bound, other], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([bound]))[0])
    debug_log(ctx, ID, heartbeat_age=10)
    supervisor(ctx).tick()
    assert not [a for a in fake_claude.argvs() if a[0] == "stop"]


def test_crew_pass_delivers_pending(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    rows = core.read_sessions(ctx, include_all=True)
    target = rows[0]
    sessions.update(
        ctx.paths,
        target.session_id,
        lambda _: sessions.Record(backend="bg", dir="/work", name="name"),
    )
    stopped = replace(target, kind="transcript", pid=None)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [stopped])
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), target.session_id, "queued", "queue")
    monkeypatch.setattr(
        core,
        "read_sessions",
        lambda *args, **kwargs: [replace(target, kind="interactive", status="idle")],
    )
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    supervisor(ctx).tick()
    assert sent
    assert "queued" in sent[0]
    assert mailbox._read(ctx, target.session_id)[-1]["status"] == "delivered"
