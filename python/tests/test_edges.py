"""The remaining branches: error paths that no scenario above reaches on its own."""

import json
import socket
import time
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, picker, registry, supervise
from agent_sessions.claude import transcripts, view
from agent_sessions.claude.state import parse_agents
from agent_sessions.cli import app
from agent_sessions.config import Config, Paths, PickerConfig
from tests.conftest import FakeClaude
from tests.test_cli import runner
from tests.test_core_new import FAST, ID, record
from tests.test_mcp import about, call
from tests.test_supervise import K1, configured
from tests.test_transcripts import write_transcript


def session(**fields: object) -> core.Session:
    return parse_agents(json.dumps([record("demo", **fields)]))[0]


def test_started_by_cc_with_a_non_list_or_no_match(home: Path) -> None:
    paths = Paths.build(home, Config())
    paths.started_file.parent.mkdir(parents=True)
    paths.started_file.write_text("{}")
    assert not core.started_by_cc(paths, session())
    paths.started_file.write_text(json.dumps([{"id": "zzzzzzzz", "session_id": "other"}]))
    assert not core.started_by_cc(paths, session())
    assert not core.is_keepalive(core.Context(claude=None, config=Config(), paths=paths), session())  # pyrefly: ignore[bad-argument-type] claude is never touched here


def test_doctor_keepalive_bound_but_not_live_and_paused(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(
        home, fake_claude, K1, '[[keepalive]]\nkey = "k2"\nname = "busy-one"\npermission = "plan"\n'
    )
    fake_claude.agents(
        [record("busy-one", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b")]
    )
    fake_claude.agents(
        [record("busy-one", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b")],
        include_all=True,
    )
    keepalive.bind(ctx.paths, "k1", session())  # bound, but no live session with that id
    keepalive.bind(ctx.paths, "k2", core.read_sessions(ctx, include_all=False)[0])
    keepalive.set_paused(ctx.paths, "k2", paused=True)
    ctx.paths.log_dir.mkdir(parents=True, exist_ok=True)
    (ctx.paths.log_dir / "supervise-state.json").write_text("{nope")
    lines = "\n".join(core.doctor(ctx).lines)
    assert "keepalive k1: bound to 0a0a0a0a, no live session" in lines
    assert "keepalive k2: 0b0b0b0b idle, pinned=NO, PAUSED" in lines
    assert "is not JSON" in lines
    (ctx.paths.log_dir / "supervise-state.json").write_text(json.dumps({"decisions": {}}))
    assert "supervisor: state file has no timestamp" in "\n".join(core.doctor(ctx).lines)
    keepalive.set_paused(ctx.paths, "k1", paused=True)
    assert "keepalive k1: bound to 0a0a0a0a, paused" in "\n".join(core.doctor(ctx).lines)


def test_doctor_when_claude_cannot_run(home: Path, fake_claude: FakeClaude) -> None:
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    (fake_claude.bin_dir / "claude").write_text("")
    assert "claude: cannot read:" in "\n".join(core.doctor(ctx).lines)


def test_is_busy_of_a_vanished_session(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([])
    assert core._is_busy(ctx, session()) is False


def test_send_without_enter_succeeds_when_the_text_shows(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle")
    (fake_claude.root / "screens" / f"{ID}.typing.txt").write_bytes(
        (Path(__file__).parent / "fixtures" / "screens" / "typing.txt").read_bytes()
    )
    result = core.send_message(ctx, "demo", core.SendRequest(text="draft only", enter=False), FAST)
    assert result.confirmed_by == "typed, not submitted"
    assert result.after.input_text == "draft only"
    assert b"\r" not in fake_claude.typed().replace(b"\x1a", b"")


def test_transcript_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert transcripts._text([{"type": "image"}]) == ""
    projects = tmp_path / "projects"
    path = write_transcript(projects)
    path.chmod(0)
    found, reread, _ = transcripts.scan(projects, tmp_path / "cache.json")
    assert (found, reread) == ([], 1)  # unreadable: skipped and counted
    path.chmod(0o600)
    original = Path.stat

    def flaky(self: Path, *, follow_symlinks: bool = True) -> object:
        if self.suffix == ".jsonl":
            msg = "stat failed"
            raise OSError(msg)
        return original(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", flaky)
    assert transcripts.scan(projects, tmp_path / "cache.json") == ([], 0, [])


def test_registry_reports_a_transcript_scan_failure(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([], include_all=True)
    ctx.paths.projects_dir.mkdir(parents=True)

    def boom(*args: object, **kwargs: object) -> None:
        del args, kwargs
        msg = "disk went away"
        raise OSError(msg)

    monkeypatch.setattr(registry.transcripts, "scan", boom)
    reg = ctx.read(include_all=True)
    assert reg.sources["transcripts"] == "cannot read: disk went away"


def test_is_online_against_a_listening_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        monkeypatch.setattr(supervise, "ONLINE_HOST", listener.getsockname())
        assert supervise.is_online(timeout=1.0) is True


def test_supervisor_uses_a_legacy_debug_file_and_reports_failed_restarts(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    legacy = tmp_path / "legacy.log"
    legacy.write_text("")
    ctx = configured(
        home,
        fake_claude,
        f'[[keepalive]]\nkey = "k1"\nname = "demo"\npermission = "plan"\ndebug_file = "{legacy}"\n',
    )
    fake_claude.agents([record("demo")])
    fake_claude.agents([record("demo")], include_all=True)
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)
    obs = sup.observe(
        ctx.config.keepalive[0], core.read_sessions(ctx, include_all=False)[0], time.time()
    )
    assert obs.bridge is not None
    assert obs.bridge.lines == 0  # the legacy file was read (empty), not "no file"
    # A resume whose directory is gone, and a fresh start into a missing directory, both report.
    gone = tmp_path / "gone"
    keepalive.bind(ctx.paths, "k1", session(cwd=str(gone), state="stopped", pid=None, status=None))
    fake_claude.agents([])
    fake_claude.agents(
        [record("demo", cwd=str(gone), state="stopped", pid=None, status=None)], include_all=True
    )
    note = sup.act(ctx.config.keepalive[0], None, supervise.RESUME, time.time())
    assert note.startswith("resume of")
    assert "is gone" in note
    keepalive.unbind(ctx.paths, "k1")
    fresh = supervise.Supervisor(
        configured(
            home,
            fake_claude,
            f'[[keepalive]]\nkey = "k1"\nname = "demo"\ndir = "{gone}"\npermission = "plan"\n',
        ),
        online=lambda: True,
        pacing=FAST,
    )
    assert fresh.act(fresh.ctx.config.keepalive[0], None, supervise.RESUME, time.time()).startswith(
        "fresh start failed"
    )


def test_cli_drain_output_fresh_restart_and_empty_picker(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        core,
        "drain_legacy",
        lambda *a, **k: [{"name": "ext", "pid": 2002, "result": "skipped: busy"}],
    )
    result = runner.invoke(app, ["adopt", "--all-legacy", "--manifest", str(tmp_path / "m.json")])
    assert result.output.splitlines()[0] == "ext: skipped: busy"
    started = core.NewResult(
        session=session(),
        work_dir=tmp_path,
        debug_log=tmp_path / "x.log",
        outcome="RC pending",
        link=None,
        notes=(),
        attach=None,
    )
    monkeypatch.setattr(core, "restart_session", lambda *a, **k: started)
    fresh = runner.invoke(app, ["restart", "--fresh", "demo"])
    assert fresh.exit_code == 0, fresh.output
    assert "RC pending: demo (0a0a0a0a)" in fresh.output
    assert picker.run(core.Listing(rows=()), "fzf", PickerConfig(), ccs="ccs") is None
    del fake_claude


def test_mcp_heal_success_shape(monkeypatch: pytest.MonkeyPatch, fake_claude: FakeClaude) -> None:
    del fake_claude
    healed = core.HealResult(session(), "respawn", healed=True, evidence="heartbeat at 1")
    monkeypatch.setattr(core, "heal_session", lambda *a, **k: healed)
    rest, row = about(call("heal_session", session="demo"))
    assert rest == {
        "id": ID,
        "session_id": "00000000-0000-4000-8000-00000000000a",
        "name": "demo",
        "cwd": row["cwd"],
        "backend": "bg",
        "sources": {},
        "step": "respawn",
        "healed": True,
        "evidence": "heartbeat at 1",
    }
    assert row["backend"] == "bg"


def test_entry_for_matches_by_short_id_too(home: Path) -> None:
    paths = Paths.build(home, Config())
    entries = (core.Keepalive(key="k", permission="plan", name="demo"),)
    keepalive.bind(paths, "k", session(sessionId="00000000-0000-4000-8000-0000000000ff"))
    assert keepalive.entry_for(entries, keepalive.read_bindings(paths), session()) == entries[0]
    assert view._typed_text("no prompt here", None) == ""
