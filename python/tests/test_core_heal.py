"""`heal`, `restart` and `keep` (spec §4.2), over the fake claude."""

from pathlib import Path

import pytest

from agent_sessions import core, keepalive
from agent_sessions.claude.debug_log import HEARTBEAT_STALE
from agent_sessions.config import config_path
from agent_sessions.errors import AttachUnknownError, CcError, NotConfirmedError
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, FAST, ID
from tests.test_core_new import record as bg_record
from tests.test_core_send import ps_fails
from tests.test_supervise import K1, debug_log

QUICK = core.Pacing(poll=0.01, sleep=lambda _: None, attach_wait=3.0, confirm_wait=1.0)


def test_heal_is_not_needed_when_the_heartbeat_is_fresh(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([bg_record("demo")])
    debug_log(ctx, ID, heartbeat_age=10)
    result = core.heal_session(ctx, "demo", wait=0.2, pacing=QUICK)
    assert result.step == "none needed"
    assert result.healed
    assert result.evidence.startswith("heartbeat ")
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())


def test_heal_respawns_and_reports_healed_only_on_a_fresh_heartbeat(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([bg_record("demo")])
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    # The fake's `respawn` writes a fresh heartbeat into the debug log, as a reconnect would.
    original = (fake_claude.bin_dir / "claude").read_text()
    log_path = ctx.paths.debug_log(ID)
    (fake_claude.bin_dir / "claude").write_text(
        original.replace(
            '    if argv[:1] == ["respawn"] and len(argv) > 1:',
            '    if argv[:1] == ["respawn"] and len(argv) > 1:\n'
            f"        from datetime import UTC, datetime\n"
            f'        now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"\n'
            f'        with open({str(log_path)!r}, "a") as log:\n'
            f'            log.write(f"{{now}} [DEBUG] CCRClient: Heartbeat sent\\n")\n',
        )
    )
    result = core.heal_session(ctx, "demo", wait=5.0, pacing=QUICK)
    assert result.step == "respawn"
    assert result.healed
    assert result.evidence.startswith("heartbeat at")
    assert ["respawn", ID] in fake_claude.argvs()


def test_heal_without_evidence_cannot_verify(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([bg_record("demo")])
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    with pytest.raises(
        NotConfirmedError,
        match=r"respawn done, but no heartbeat followed within 0\.3s: cannot verify",
    ):
        core.heal_session(ctx, "demo", wait=0.3, pacing=QUICK)
    assert ["respawn", ID] in fake_claude.argvs()


def test_heal_types_remote_control_when_a_terminal_is_attached(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([bg_record("demo")], call=1)
    fake_claude.agents([bg_record("demo", status="busy", state="working")])
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    with pytest.raises(NotConfirmedError, match="type_rc done, but no heartbeat"):
        core.heal_session(ctx, "demo", wait=0.3, pacing=QUICK)
    assert b"/remote-control" in fake_claude.typed()
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())


def test_heal_by_remote_control_is_judged_on_the_heartbeat(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([bg_record("demo")])
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    typed: list[str] = []

    def typed_but_unconfirmed(*args: object, **kwargs: object) -> None:
        del kwargs
        typed.append(str(args[2]))
        debug_log(ctx, ID, heartbeat_age=-2)  # the bridge comes back right after the command
        msg = "no turn, nothing queued"
        raise NotConfirmedError(msg)

    monkeypatch.setattr(core, "send_message_held", typed_but_unconfirmed)
    result = core.heal_session(ctx, "demo", wait=2.0, pacing=QUICK)
    assert result.step == "type_rc"
    assert result.healed
    assert "/remote-control" in typed[0]


def test_heal_waits_out_a_turn(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([bg_record("demo", status="busy", state="working")])
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    with pytest.raises(CcError, match="mid-turn; a heal waits"):
        core.heal_session(ctx, "demo", wait=0.3, pacing=QUICK)


def test_restart_respawns_unless_busy_or_attached(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([bg_record("demo")])
    result = core.restart_session(ctx, "demo", pacing=FAST)
    assert isinstance(result, core.Session)
    assert fake_claude.argvs()[-1] == ["respawn", ID]
    fake_claude.agents([bg_record("demo", status="busy", state="working")])
    with pytest.raises(CcError, match="mid-turn; --force restarts it anyway"):
        core.restart_session(ctx, "demo", pacing=FAST)
    fake_claude.agents([bg_record("demo")])
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    with pytest.raises(
        CcError,
        match=r"a terminal is attached to demo \(Unknown, pid 9001\); a respawn disconnects it",
    ):
        core.restart_session(ctx, "demo", pacing=FAST)
    core.restart_session(ctx, "demo", force=True, pacing=FAST)
    assert fake_claude.argvs()[-1] == ["respawn", ID]


def test_heal_and_restart_refuse_when_ps_cannot_tell_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #78: no respawn when nobody can say whether a terminal is attached."""
    fake_claude.agents([bg_record("demo")])
    debug_log(ctx, ID, heartbeat_age=HEARTBEAT_STALE + 60)
    ps_fails(monkeypatch)
    unknown = r"cannot tell whether a terminal is attached \(cannot read: ps hung\); --force"
    with pytest.raises(AttachUnknownError, match=unknown):
        core.heal_session(ctx, "demo", wait=0.3, pacing=QUICK)
    with pytest.raises(AttachUnknownError, match=unknown):
        core.restart_session(ctx, "demo", pacing=FAST)
    assert not any(a[0] == "respawn" for a in fake_claude.argvs())
    typed: list[str] = []

    def type_rc(*args: object, **kwargs: object) -> None:
        del kwargs
        typed.append(str(args[2]))
        debug_log(ctx, ID, heartbeat_age=-2)

    monkeypatch.setattr(core, "send_message_held", type_rc)
    result = core.heal_session(ctx, "demo", force=True, wait=2.0, pacing=QUICK)
    assert result.step == "type_rc"  # forced, it takes the rung that disconnects no one
    assert "/remote-control" in typed[0]
    core.restart_session(ctx, "demo", force=True, pacing=FAST)
    assert fake_claude.argvs()[-1] == ["respawn", ID]


def test_restart_fresh_stops_and_starts_the_same_name(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, home: Path
) -> None:
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text(
        K1.replace('permission = "plan"\n', f'permission = "plan"\ndir = "{tmp_path}"\n')
    )
    ctx = core.Context.load(home, tmux_dir=ctx.tmux_dir)
    live = bg_record("demo", cwd=str(tmp_path))
    fake_claude.agents([live], call=1)
    fake_claude.agents([])
    fake_claude.agents([live], include_all=True)
    keepalive.bind(ctx.paths, "k1", core.parse_agents(f"[{__import__('json').dumps(live)}]")[0])
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.restart_session(ctx, "demo", fresh=True, pacing=FAST)
    assert isinstance(result, core.NewResult)
    argvs = fake_claude.argvs()
    assert ["stop", ID] in argvs
    bg = next(a for a in argvs if a[0] == "--bg")
    assert "--resume" not in bg
    assert bg[bg.index("--name") + 1] == "demo"
    assert bg[bg.index("--permission-mode") + 1] == "plan"
    assert keepalive.read_bindings(ctx.paths)["k1"].id == ID


def test_restart_fresh_keeps_the_saved_options_of_an_unsupervised_session(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, home: Path
) -> None:
    live = bg_record("demo", cwd=str(tmp_path))
    fake_claude.agents([live], call=1)
    fake_claude.agents([])
    fake_claude.agents([live], include_all=True)
    job = home / ".claude" / "jobs" / ID
    job.mkdir(parents=True)
    (job / "state.json").write_text(
        __import__("json").dumps(
            {"respawnFlags": ["--permission-mode", "plan", "--model", "opus", "--effort", "high"]}
        )
    )
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.restart_session(ctx, "demo", fresh=True, pacing=FAST)
    assert isinstance(result, core.NewResult)
    bg = next(a for a in fake_claude.argvs() if a[0] == "--bg")
    assert bg[bg.index("--permission-mode") + 1] == "plan"
    assert bg[bg.index("--model") + 1] == "opus"
    assert bg[bg.index("--effort") + 1] == "high"
    assert (
        core.saved_options(
            ctx, core.parse_agents(__import__("json").dumps([bg_record("x", id="zzzzzzzz")]))[0]
        )
        == core.SavedOptions()
    )


def test_keep_shows_and_changes_supervision(
    ctx: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    del fake_claude
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text(K1)
    ctx = core.Context.load(home, tmux_dir=ctx.tmux_dir)
    status = core.keep(ctx, "k1")
    assert status == core.KeepStatus(key="k1", name="demo", supervised=True, bound_to="")
    assert core.keep(ctx, "demo", on=False).supervised is False  # by name too
    assert keepalive.is_paused(ctx.paths, "k1")
    assert core.keep(ctx, "k1", on=True).supervised is True
    with pytest.raises(CcError, match=r"no keepalive entry 'zzz' \(keys: k1\)"):
        core.keep(ctx, "zzz")
