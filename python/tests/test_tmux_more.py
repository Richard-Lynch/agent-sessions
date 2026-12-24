"""Issue #13 PR 2: the tmux backend's refusals, accounts, doctor findings and the rest."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, picker_keys, sessions
from agent_sessions.claude import tmux
from agent_sessions.errors import CcError, NotTypedError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_accounts_core import SUB2_DIR, write_config
from tests.test_tmux_backend import NAME, PACE, UUID, agents, capture_of, start

__all__ = ["agents"]  # the fixture, shared with test_tmux_backend


def test_a_new_conversation_never_reuses_an_id_with_a_transcript(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    folder = ctx.paths.projects_dir / "-x"
    folder.mkdir(parents=True)
    (folder / f"{UUID}.jsonl").write_text("{}\n")
    with pytest.raises(CcError, match="already has a transcript"):
        start(ctx, agents)
    assert not (fake_claude.tools.root / "tmuxstate.json").exists()


def test_tmux_on_an_account_runs_claude_as_that_account(
    home: Path, fake_claude: FakeClaude, agents: Path
) -> None:
    write_config(home)
    (home / SUB2_DIR).mkdir(exist_ok=True)
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)
    (fake_claude.root / "auth").mkdir(exist_ok=True)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    account = core.accounts.get(ctx.config, "sub2")
    launch = core.Launch(
        work_dir=agents,
        name="t1",
        args=(),
        options=(),
        pending=None,
        account=account,
        checked=True,
        backend=sessions.TMUX,
    )
    started = core._launch(ctx, launch, [], PACE)
    assert started.session.account == "sub2"  # listed by sub2's claude, and only there
    call = next(c for c in fake_claude.calls() if c["argv"][:1] == ["--session-id"])  # pyrefly: ignore[bad-index] JSON-shaped
    assert call["config_dir"] == str(home / SUB2_DIR)
    assert sessions.read(ctx.paths)[UUID].account == "sub2"
    calls = (fake_claude.tools.root / "tmux_calls.txt").read_text()
    assert "_exec --env-file" in calls  # the account lives in the launch environment
    assert "@agents_account sub2" in calls


def test_tmux_spawn_records_crew_before_and_after_registration(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = sessions.Crew("parent", "session", 1, False, "now", "task")
    original = core._registered

    def registered(
        context: core.Context,
        server: core.tmux.Server,
        pane: str,
        uuid: str,
        account: core.Account | None,
        pacing: core.Pacing,
    ) -> core.Session:
        assert sessions.read(ctx.paths)[UUID].crew == crew
        return original(context, server, pane, uuid, account, pacing)

    monkeypatch.setattr(core, "_registered", registered)
    launch = core.Launch(
        work_dir=agents,
        name="t1",
        args=(),
        options=(),
        pending=None,
        backend=sessions.TMUX,
        crew=crew,
    )
    core._launch(ctx, launch, [], PACE)
    assert sessions.read(ctx.paths)[UUID].crew == crew
    del fake_claude


def test_doctor_names_a_dead_pane_and_a_suspended_claude(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    banner = "Claude Code has been suspended. Run `fg` to bring Claude Code back.\n"
    (fake_claude.root / "screens" / f"{UUID}.txt").write_text(capture_of("real_idle", banner))
    lines = core.doctor(ctx).lines
    assert f"tmux -L agents: {NAME} is suspended (Ctrl+Z); `ccs restart t1` (warning)" in lines
    assert any(line.startswith("running sessions: ") for line in lines)
    path = fake_claude.tools.root / "tmuxstate.json"
    data = json.loads(path.read_text())
    data["panes"][0].update(dead=True, status=1)
    path.write_text(json.dumps(data))
    lines = core.doctor(ctx).lines
    assert any(line.endswith("died, exit 1") for line in lines)


def test_tmux_error_during_paste_is_unconfirmed(ctx, fake_claude, agents, monkeypatch):
    start(ctx, agents)
    (fake_claude.root / "screens" / f"{UUID}.txt").write_text(capture_of("real_idle"))

    def broken_paste(self, pane, text, *, enter):
        msg = "send-keys failed after paste"
        raise CcError(msg)

    monkeypatch.setattr(core.tmux.Server, "paste", broken_paste)
    with pytest.raises(core.NotConfirmedError, match="typing may have started"):
        core.send_message(ctx, "t1", core.SendRequest(text="hello"), PACE)


def test_send_refuses_a_screen_it_cannot_read_or_a_box_with_text(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    screens = fake_claude.root / "screens"
    (screens / f"{UUID}.txt").write_text("nothing a parser knows\n")
    with pytest.raises(CcError, match="no prompt the parser recognises"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    (screens / f"{UUID}.txt").write_text(capture_of("real_typed"))
    with pytest.raises(CcError, match="the input box holds text"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    (screens / f"{UUID}.txt").write_text(capture_of("real_permission"))
    with pytest.raises(CcError, match="the session shows a"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    (screens / f"{UUID}.txt").write_text(capture_of("real_idle"))
    (screens / f"{UUID}.after.txt").write_text(capture_of("real_idle"))  # nothing happens
    with pytest.raises(core.NotConfirmedError, match="could not confirm"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)


def test_send_without_enter_is_confirmed_by_the_input_box(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    screens = fake_claude.root / "screens"
    draft = core.SendRequest(text="draft only", enter=False)
    (screens / f"{UUID}.txt").write_text(capture_of("real_idle"))
    with pytest.raises(core.NotConfirmedError, match="input box does not show the text"):
        core.send_message(ctx, "t1", draft, replace(PACE, confirm_wait=0.2))
    typing = Path(__file__).parent / "fixtures" / "screens" / "typing.txt"
    (screens / f"{UUID}.typing.txt").write_text(typing.read_text())
    state = fake_claude.tools.root / "tmuxstate.json"  # an empty box again
    state.write_text(state.read_text().replace('"pasted": "draft only"', '"pasted": ""'))
    typed = core.send_message(ctx, "t1", draft, PACE)
    assert typed.confirmed_by == "typed, not submitted"
    assert typed.after.input_text == "draft only"


def test_a_buffer_tmux_cannot_fill_is_a_plain_refusal(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing was pasted, so nothing says "do not resend"."""
    start(ctx, agents)
    (fake_claude.root / "screens" / f"{UUID}.txt").write_text(capture_of("real_idle"))
    run = tmux.Server.run

    def fail(command: str) -> None:
        def broken(self: tmux.Server, *args: str, stdin: str | None = None) -> str:
            if args[0] == command:
                msg = f"tmux {command} exited 1"
                raise CcError(msg)
            return run(self, *args, stdin=stdin)

        monkeypatch.setattr(tmux.Server, "run", broken)

    fail("load-buffer")
    with pytest.raises(NotTypedError, match="load-buffer exited 1"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    fail("paste-buffer")
    with pytest.raises(core.NotConfirmedError, match="typing may have started"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)


def test_attach_and_peek_refuse_a_session_that_is_not_in_tmux(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    core.stop_session(ctx, "t1", pacing=PACE)
    with pytest.raises(CcError, match="no session named 't1'"):
        core.attach_target(ctx, "t1")
    del fake_claude


@pytest.mark.parametrize("nest", [False, True])
def test_attach_resumes_a_stopped_tmux_session_in_tmux(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    nest: bool,
) -> None:
    start(ctx, agents)
    core.stop_session(ctx, "t1", pacing=PACE)
    resume = core.resume_session
    targets: list[core.AttachTarget] = []
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    monkeypatch.setattr(cli, "_attach_here", targets.append)
    monkeypatch.setattr(
        core,
        "resume_session",
        lambda ctx, ref, *, detach: resume(ctx, ref, detach=detach, pacing=PACE),
    )
    argv = ["attach", "t1", *(["--nest"] if nest else [])]
    result = CliRunner().invoke(cli.app, argv, input="y\n")
    assert result.exit_code == 0, result.output
    assert f"t1 ({UUID}) is stopped. Resume it? [Y/n]" in result.output
    assert f"  resume: ccs resume {UUID}\n" in result.output
    assert "attach-session" in targets[0].argv
    assert sessions.read(ctx.paths)[UUID].backend == sessions.TMUX
    del fake_claude


def test_a_tmux_session_still_starting_is_not_offered_a_resume(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    core.stop_session(ctx, "t1", pacing=PACE)
    stopped = core.stopped_instead(ctx, "t1")
    assert stopped is not None
    assert stopped.session_id == UUID
    began = datetime.now(tz=UTC).isoformat()
    sessions.update(
        ctx.paths,
        UUID,
        lambda r: None if r is None else replace(r, starting_since=began, stopped_job=""),
    )
    with pytest.raises(CcError, match="t1 is still starting"):
        core.stopped_instead(ctx, "t1")
    del fake_claude


def test_restart_fresh_on_tmux_starts_a_new_conversation_there(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    fresh = "00000000-0000-4000-8000-0000000000e2"
    monkeypatch.setattr(core, "mint_uuid", lambda: fresh)
    (fake_claude.root / "screens" / f"{fresh}.txt").write_text(capture_of("real_idle"))
    result = core.restart_session(ctx, "t1", fresh=True, pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert result.session.session_id == fresh
    assert sessions.read(ctx.paths)[fresh].backend == "tmux"
    del fake_claude


def test_an_unreadable_agents_server_is_cannot_tell(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)

    def hung(self: object) -> None:
        del self
        msg = "cannot read: tmux server agents did not answer in 3 s"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core.tmux.Server, "panes", hung)
    assert core.observe(ctx, UUID).where is core.Where.UNKNOWN
    listing = core.list_sessions(ctx)
    assert listing.sources["tmux:agents"].startswith("cannot read")
    assert any(line.startswith("tmux -L agents: cannot read") for line in core.doctor(ctx).lines)
    del fake_claude


def test_the_picker_keys_reach_a_tmux_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    copied = fake_claude.tools.root / "copied.txt"
    pbcopy = fake_claude.bin_dir / "pbcopy"
    pbcopy.write_text(f"#!/bin/sh\n/bin/cat > {copied}\n")
    pbcopy.chmod(0o755)

    class Term:
        def say(self, text: str) -> None:
            del text

        def pause(self) -> None:
            pass

        def flash(self, text: str) -> None:
            del text

    picker_keys.run("copy", UUID, Term(), lambda: ctx)  # pyrefly: ignore[bad-argument-type] a stand-in
    assert copied.read_text() == "https://claude.ai/code/session_0000000000000000"
    del fake_claude


def test_new_inside_tmux_switches_or_says_why_it_does_not_attach(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = core.agents_server(ctx)
    other = fake_claude.tools.tmux_server("work")
    monkeypatch.setenv("TMUX", f"{other},1,0")
    nested = start(ctx, agents, detach=False)
    assert nested.attach is None
    assert any(
        note.startswith("not attaching: this terminal is inside another") for note in nested.notes
    )
    monkeypatch.setenv("TMUX", f"{server.socket},1,0")
    again = core.resume_session(ctx, "t1", detach=False, pacing=PACE)
    assert again.outcome == "already running"
    assert again.attach_switch
    assert again.attach is not None
    assert again.attach[-3:] == ["switch-client", "-t", f"={NAME}"]


def test_a_claude_that_registers_late_stays_managed(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = core.read_account_sessions
    hidden = [True]

    def late(*args: object, **kwargs: object) -> list[core.Session]:
        return [] if hidden[0] else real(*args, **kwargs)  # pyrefly: ignore[bad-argument-type] a pass-through

    real_records = core._account_records

    def late_records(
        ctx: core.Context, uuid: str, account: core.Account | None
    ) -> tuple[list[core.Session], list[str]] | str:
        return ([], []) if hidden[0] else real_records(ctx, uuid, account)

    monkeypatch.setattr(core, "read_account_sessions", late)
    # observe's own read too: a fast runner registers within the wait, which is then a success
    monkeypatch.setattr(core, "_account_records", late_records)
    quick = core.Pacing(rc_wait=0.1, find_wait=0.5, poll=0.05)
    request = core.NewRequest(dir=str(agents), name="t1", detach=True, backend="tmux")
    with pytest.raises(CcError, match=f"recorded as {UUID}"):
        core.new_session(ctx, request, quick)
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"
    hidden[0] = False
    deadline = time.monotonic() + 20
    while core.observe(ctx, UUID).where is not core.Where.TMUX and time.monotonic() < deadline:
        time.sleep(0.1)  # the pane's python is still starting claude
    assert core.observe(ctx, UUID).where is core.Where.TMUX
    del fake_claude


def test_a_crashed_pane_keeps_its_last_screen_for_peek(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    path = fake_claude.tools.root / "tmuxstate.json"
    data = json.loads(path.read_text())
    for pane in data["panes"]:
        core.os.kill(pane["pid"], 9)
        pane.update(dead=True, status=1)
    path.write_text(json.dumps(data))
    for listed in (fake_claude.root / "interactive").glob("*.json"):
        listed.unlink()
    peeked = core.peek(ctx, "t1")
    assert peeked.session.session_id == UUID
    assert peeked.view.kind == "idle prompt"


def test_a_pane_that_cannot_be_made_leaves_no_record(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_a: object, **_k: object) -> str:
        msg = "tmux new-session on agents exited 1: refused"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core.tmux.Server, "start", refused)
    with pytest.raises(SourceUnreadableError, match="refused"):
        start(ctx, agents)
    assert UUID not in sessions.read(ctx.paths)
    del fake_claude


def test_stop_clears_a_crashed_pane_and_a_late_hint_never_fails_the_start(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = core.tmux.Server.run

    def no_binding(self: core.tmux.Server, *args: str, stdin: str | None = None) -> str:
        if args[:1] == ("bind-key",):
            msg = "tmux bind-key on agents exited 1: refused"
            raise SourceUnreadableError(msg)
        return real(self, *args, stdin=stdin)

    monkeypatch.setattr(core.tmux.Server, "run", no_binding)
    start(ctx, agents)  # the binding failed after the pane existed: the start still counts
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"
    path = fake_claude.tools.root / "tmuxstate.json"
    data = json.loads(path.read_text())
    for pane in data["panes"]:
        core.os.kill(pane["pid"], 9)
        pane.update(dead=True, status=1)
    path.write_text(json.dumps(data))
    for listed in (fake_claude.root / "interactive").glob("*.json"):
        listed.unlink()
    evidence = core.stop_held(ctx, UUID, None, PACE)
    assert evidence.endswith("was not running; removed its dead pane %1")
    assert json.loads(path.read_text())["panes"] == []


def test_the_pane_gets_the_launch_environment_not_the_servers(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCS_PROBE", "this launch")
    start(ctx, agents)
    assert not list((ctx.paths.state_dir / "launch").glob("*.env.json"))  # read once, removed
    env_file = ctx.paths.state_dir / "launch" / "x.env.json"
    env_file.write_text(json.dumps({"TERM": "caller-term", "TMUX": "/caller,1,0", "KEEP": "1"}))
    pane = {"TERM": "tmux-256color", "TMUX": "/agents,9,0", "TMUX_PANE": "%3", "OTHER": "x"}
    assert core.read_launch_env(env_file, pane) == {
        "KEEP": "1",
        "TERM": "tmux-256color",
        "TMUX": "/agents,9,0",
        "TMUX_PANE": "%3",
    }
    env_file.write_text("[]")
    with pytest.raises(CcError, match="is not an object"):
        core.read_launch_env(env_file)
    assert not env_file.exists()
    with pytest.raises(CcError, match="cannot read the launch environment"):
        core.read_launch_env(env_file)


@pytest.mark.parametrize("name", ["NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE"])
def test_a_session_never_inherits_the_launching_commands_colour_choice(
    ctx: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "1")  # Codex runs its commands with NO_COLOR=1
    monkeypatch.setenv("CCS_PROBE", "kept")
    env = core.read_launch_env(core._launch_env_file(ctx, UUID, None), {name: "1", "TERM": "tmux"})
    assert name not in env
    assert env["CCS_PROBE"] == "kept"
    assert name not in ctx.claude.child_env()  # `claude --bg` too
    assert name not in core.exec_environment(None, home)
    write_config(home)
    assert name not in core.exec_environment("sub2", home)


def test_stop_by_name_clears_a_crashed_pane(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    path = fake_claude.tools.root / "tmuxstate.json"
    data = json.loads(path.read_text())
    for pane in data["panes"]:
        core.os.kill(pane["pid"], 9)
        pane.update(dead=True, status=1)
    path.write_text(json.dumps(data))
    for listed in (fake_claude.root / "interactive").glob("*.json"):
        listed.unlink()
    core.stop_session(ctx, "t1", pacing=PACE)
    assert json.loads(path.read_text())["panes"] == []


def test_an_argument_ending_in_a_semicolon_does_not_end_the_tmux_command(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[tuple[str, ...]] = []
    server = core.agents_server(ctx)
    monkeypatch.setattr(tmux.Server, "make_dir", lambda _self: None)
    monkeypatch.setattr(tmux.Server, "has_session", lambda _self, _name: False)
    monkeypatch.setattr(tmux.Server, "label", lambda _self, _pane: None)
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *args, **_: ran.append(args) or "%1")
    server.start("agents-x", tmp_path, ["claude", "--name", "a;b;"], uuid=UUID)
    at = ran[0].index("--")
    assert ran[0][at + 1 : at + 5] == ("claude", "--name", "a;b\\;", ";")
