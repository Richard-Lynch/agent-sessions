"""`peek`, `send` (the gate, the pty, the confirmation) and `rename`, over the fake claude."""

from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import core, keepalive
from agent_sessions.claude import attach_pty, process_tree, view
from agent_sessions.config import config_path
from agent_sessions.errors import (
    AttachUnknownError,
    CcError,
    ClaudeFailedError,
    NotConfirmedError,
    NotTypedError,
    SourceUnreadableError,
)
from tests.conftest import FakeClaude, fixture_json, screen_fixture
from tests.test_core_new import ID, SID, record

LIVE = fixture_json("agents_live.json")
FAST = core.Pacing(poll=0.01, sleep=lambda _: None, attach_wait=5.0, confirm_wait=3.0)
# A slow process start must not read as "no prompt": the attach waits long for a prompt that does
# appear, and only the waits on something that never happens (confirmation) are short.
QUICK = core.Pacing(poll=0.01, sleep=lambda _: None, attach_wait=30.0, confirm_wait=0.5)
# For a client that never draws a prompt: waiting for it is the whole test.
NO_PROMPT = core.Pacing(poll=0.01, sleep=lambda _: None, attach_wait=0.5, confirm_wait=0.5)


def idle_then_busy(fake: FakeClaude, name: str = "demo") -> None:
    """`agents --json` answers idle on the first read and busy from then on."""
    fake.agents([record(name)], call=1)
    fake.agents([record(name, status="busy", state="working")])


# --- peek -----------------------------------------------------------------------------------------


def test_peek_renders_the_logs_and_parses_the_view(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(LIVE)
    recording = screen_fixture("real_idle").read_bytes().decode()
    fake_claude.logs(ID, "line one\r\n" + recording)
    result = core.peek(ctx, "demo", lines=4)
    assert len(result.rows) == 4
    assert result.rows[-2].startswith("\u2500")  # the separator under the prompt line
    assert result.view.kind == view.IDLE
    assert result.raw.startswith("line one")
    data = result.result(*core.session_row(ctx, result.session))
    assert data["id"] == ID == result.as_dict()["id"]
    assert data["session"]["ref"] == ID  # pyrefly: ignore[bad-index] a dict in our own output
    assert data["phone_link"] is None
    assert data["view"]["kind"] == view.IDLE  # pyrefly: ignore[bad-index] a dict in our own output


def test_peek_of_an_unreadable_session_is_loud(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(LIVE)
    fake_claude.logs(
        ID, f"Couldn't read logs for {ID} — connect ENOENT /tmp/cc-daemon/x/control.sock\n"
    )
    with pytest.raises(ClaudeFailedError, match="Couldn't read logs"):
        core.peek(ctx, "demo")
    with pytest.raises(CcError, match="no session named 'nothing'"):
        core.peek(ctx, "nothing")


# --- send: the happy paths ------------------------------------------------------------------------


def test_send_to_an_idle_session_is_confirmed_by_the_busy_turn(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    result = core.send_message(ctx, "demo", core.SendRequest(text="run the tests"), FAST)
    assert result.confirmed_by == "input empty + busy"
    assert result.before.kind == view.IDLE
    assert result.after.kind == view.BUSY
    typed = fake_claude.typed()
    assert typed.startswith(b"\x1b[200~run the tests\x1b[201~\r")
    assert typed.endswith(b"\x1a")  # detached with Ctrl+Z
    assert ["stop", ID] not in fake_claude.argvs()


def test_attach_error_during_paste_is_unconfirmed(ctx, fake_claude, monkeypatch):
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle")

    def broken_paste(self, text):
        msg = "client went away while typing"
        raise CcError(msg)

    monkeypatch.setattr(core.attach_pty.Attachment, "paste", broken_paste)
    with pytest.raises(NotConfirmedError, match="typing may have started"):
        core.send_message(ctx, "demo", core.SendRequest(text="hello"), FAST)


def test_an_unexpected_error_after_typing_is_unconfirmed(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text may have landed, so a caller must not read a crash as "not sent"."""
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")

    def broken_enter(_self: core.attach_pty.Attachment) -> None:
        msg = "parser bug"
        raise TypeError(msg)

    monkeypatch.setattr(core.attach_pty.Attachment, "enter", broken_enter)
    with pytest.raises(NotConfirmedError, match=r"typing may have started.*parser bug"):
        core.send_message(ctx, "demo", core.SendRequest(text="hello"), FAST)


def test_a_private_status_query_does_not_stop_a_send(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    drawn = fake_claude.root / "screens" / f"{ID}.bin"
    drawn.write_bytes(b"\x1b[?6n" + drawn.read_bytes() + b"\x1b[?6n")
    result = core.send_message(ctx, "demo", core.SendRequest(text="run the tests"), FAST)
    assert result.confirmed_by == "input empty + busy"


def test_send_to_a_busy_session_is_queued(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("busy-one", id="0b0b0b0b", status="busy", state="working")])
    fake_claude.screen("0b0b0b0b", "real_midturn_bash", after="queued")
    result = core.send_message(
        ctx, "busy-one", core.SendRequest(text="then deploy", label="ops"), FAST
    )
    assert result.confirmed_by == "queued"
    assert result.text == "[ops] then deploy"
    assert b"[ops] then deploy" in fake_claude.typed()


def test_text_already_queued_before_the_send_is_not_evidence(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("busy-one", id="0b0b0b0b", status="busy", state="working")])
    fake_claude.screen("0b0b0b0b", "queued")  # the same text sits in the queue already; no redraw
    (fake_claude.root / "screens" / "0b0b0b0b.txt").write_bytes(
        (fake_claude.root / "screens" / "0b0b0b0b.txt")
        .read_bytes()
        .replace(b"{text}", b"then deploy")
    )
    with pytest.raises(NotConfirmedError, match="could not confirm"):
        core.send_message(ctx, "busy-one", core.SendRequest(text="then deploy"), QUICK)


def test_rename_without_the_new_name_appearing_is_not_confirmed(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("demo")], call=1)
    fake_claude.agents([record("demo", status="busy", state="working")])  # a turn, but no rename
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    with pytest.raises(NotConfirmedError, match="could not confirm"):
        core.rename_session(ctx, "demo", "other", QUICK)


def test_a_busy_session_that_merely_stays_busy_is_not_confirmed(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("busy-one", id="0b0b0b0b", status="busy", state="working")])
    fake_claude.screen("0b0b0b0b", "real_midturn_bash")  # no after-screen: nothing changes
    with pytest.raises(NotConfirmedError, match="could not confirm"):
        core.send_message(ctx, "busy-one", core.SendRequest(text="then deploy"), QUICK)


def test_no_enter_is_judged_on_the_input_box_not_the_transcript(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_midturn_bash")  # the echoed prompt is on screen already
    echoed = "Use the Bash tool to run exactly this command and nothing else: echo view-spike"
    with pytest.raises(NotConfirmedError, match="input box does not show the text"):
        core.send_message(ctx, "demo", core.SendRequest(text=echoed, enter=False), QUICK)


def test_send_without_enter_only_types(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle")
    # The fake only redraws on Enter, so the typed text never shows: not confirmed.
    with pytest.raises(NotConfirmedError, match="input box does not show the text"):
        core.send_message(ctx, "demo", core.SendRequest(text="draft", enter=False), QUICK)
    assert b"\r" not in fake_claude.typed().replace(b"\x1a", b"")


def test_send_confirms_busy_from_agents_when_the_screen_only_shows_an_empty_box(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_done")  # an idle screen again, nothing else
    result = core.send_message(ctx, "demo", core.SendRequest(text="go"), FAST)
    assert result.confirmed_by == "input empty + busy"


def test_wait_idle_waits_for_the_turn_to_end(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("demo", status="busy", state="working")], call=1)
    fake_claude.agents([record("demo", status="busy", state="working")], call=2)
    fake_claude.agents([record("demo")], call=3)
    fake_claude.agents([record("demo", status="busy", state="working")])
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    result = core.send_message(ctx, "demo", core.SendRequest(text="next", wait_idle=5), FAST)
    assert result.before.kind == view.IDLE
    assert result.confirmed_by == "input empty + busy"


# --- send: the gate -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("waiting-one", "it is waiting on a permission prompt"),
        ("shell-one", "it is in shell \\(!\\) mode"),
        ("odd-one", "its state is unknown"),
    ],
)
def test_state_gate_refuses_with_the_reason(
    ctx: core.Context, fake_claude: FakeClaude, name: str, reason: str
) -> None:
    fake_claude.agents(LIVE)
    with pytest.raises(CcError, match=f"not sending to {name}: {reason}"):
        core.send_message(ctx, name, core.SendRequest(text="x"), FAST)
    assert fake_claude.typed() == b""


def test_stopped_session_is_refused(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1", state="stopped", pid=None, status=None)])
    with pytest.raises(CcError, match="its state is stopped; resume it first"):
        core.send_message(ctx, "t1", core.SendRequest(text="x"), FAST)


def test_keepalive_is_refused_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, home: Path
) -> None:
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    ctx = core.Context.load(home, tmux_dir=ctx.tmux_dir)
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    # The entry protects nothing until its key is BOUND to a session id (names do not count).
    core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    assert fake_claude.typed().startswith(b"\x1b[200~x")
    keepalive.bind(ctx.paths, "k", core.resolve("demo", core.read_sessions(ctx, include_all=False)))
    (fake_claude.root / "attach_input.bin").unlink()
    with pytest.raises(CcError, match="demo is the keepalive session 'k'; --force sends anyway"):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    assert fake_claude.typed() == b""
    fake_claude.agents([record("demo", status="busy", state="working")], call=4)
    result = core.send_message(ctx, "demo", core.SendRequest(text="x", force=True), FAST)
    assert result.confirmed_by == "input empty + busy"


def test_another_attached_terminal_is_refused_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.tools.ps_args(
        f"  1 /sbin/launchd\n 9001 claude attach {ID}\n"
        " 9002 claude attach 'demo'\n 9003 claude --bg\n"
    )
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    session = core.resolve("demo", core.read_sessions(ctx, include_all=False))
    assert core.attached_clients(session) == [9001, 9002]
    with pytest.raises(
        CcError,
        match=r"another terminal is attached to demo \(Unknown, pid 9001; Unknown, pid 9002\)",
    ):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    fake_claude.agents([record("demo")], call=2)  # the resolve inside --force runs again
    result = core.send_message(ctx, "demo", core.SendRequest(text="x", force=True), FAST)
    assert result.confirmed_by == "input empty + busy"


def test_a_terminal_attached_by_uuid_is_refused(ctx: core.Context, fake_claude: FakeClaude) -> None:
    """Issue #78: `claude attach <session uuid>` is a terminal watching the session too."""
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {SID}\n")
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    session = core.resolve("demo", core.read_sessions(ctx, include_all=False))
    assert core.attached_clients(session) == [9001]
    with pytest.raises(
        CcError, match=r"another terminal is attached to demo \(Unknown, pid 9001\)"
    ):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    assert fake_claude.typed() == b""


def test_attached_clients_with_no_ps(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(LIVE)
    session = core.resolve("demo", core.read_sessions(ctx, include_all=False))
    fake_claude.tools.remove("ps")
    with pytest.raises(AttachUnknownError, match="cannot tell whether a terminal is attached"):
        core.attached_clients(session)


def ps_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> dict[int, str]:
        msg = "cannot read: ps hung"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "command_lines", fail)


def test_send_refuses_when_ps_cannot_tell_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #78: "cannot tell" is never "nobody attached"."""
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    ps_fails(monkeypatch)
    with pytest.raises(
        AttachUnknownError,
        match=r"cannot tell whether a terminal is attached \(cannot read: ps hung\); "
        r"--force overrides",
    ):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    assert fake_claude.typed() == b""
    fake_claude.agents([record("demo")], call=2)  # the resolve inside --force runs again
    result = core.send_message(ctx, "demo", core.SendRequest(text="x", force=True), FAST)
    assert result.confirmed_by == "input empty + busy"


@pytest.mark.parametrize(
    ("screen", "match"),
    [
        ("real_permission", "shows a permission prompt"),
        ("real_permission_moved", "shows a permission prompt"),
        ("real_shell", "shows a shell mode"),
        ("real_typed", "input box holds text \\('Use the Write tool"),
    ],
)
def test_the_view_gate_never_types_into_the_wrong_screen(
    ctx: core.Context, fake_claude: FakeClaude, screen: str, match: str
) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, screen, after="real_midturn_bash")
    with pytest.raises(CcError, match=match):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), FAST)
    assert fake_claude.typed() == b"\x1a"  # only the detach


def test_an_unrecognised_view_is_refused(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "garbage")
    with pytest.raises(CcError, match=r"no prompt the parser recognises within 0\.5 s"):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), NO_PROMPT)


def test_not_confirmed_when_nothing_changes_after_enter(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle")  # no after-screen: Enter changes nothing, status stays idle
    with pytest.raises(NotConfirmedError, match="could not confirm it was accepted"):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), QUICK)
    assert fake_claude.typed().endswith(b"\x1a")


def test_client_that_exits_at_once_is_an_error(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.set("attach", sleep=0)
    (fake_claude.root / "screens").mkdir(exist_ok=True)
    original = (fake_claude.bin_dir / "claude").read_text()
    (fake_claude.bin_dir / "claude").write_text(
        original.replace(
            '    if argv[:1] == ["attach"] and len(argv) > 1:',
            '    if argv[:1] == ["attach"] and False:',
        )
    )
    with pytest.raises(CcError, match="no prompt the parser recognises"):
        core.send_message(ctx, "demo", core.SendRequest(text="x"), NO_PROMPT)


# --- rename ---------------------------------------------------------------------------------------


def test_rename_is_confirmed_by_the_new_name_not_a_turn(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("demo")], call=1)
    fake_claude.agents([record("demo")], call=2)
    fake_claude.agents([record("widgets-fix")])  # the record carries the new name afterwards
    fake_claude.screen(ID, "real_idle", after="real_done")  # idle before and after: a local command
    patient = replace(FAST, confirm_wait=30.0)  # a loaded machine reads the screen slowly
    result = core.rename_session(ctx, "demo", " widgets-fix ", patient)
    assert b"\x1b[200~/rename widgets-fix\x1b[201~\r" in fake_claude.typed()
    assert result.confirmed_by == "effect observed"


@pytest.mark.parametrize("detaches", [True, False])
def test_a_send_that_typed_nothing_is_a_plain_refusal(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, *, detaches: bool
) -> None:
    fake_claude.agents([record("demo")])
    fake_claude.screen(ID, "real_idle")
    detach = attach_pty.Attachment.detach

    def stalled(*_args: object) -> None:
        msg = "the attach client did not accept 17 bytes within 5 s"
        raise NotTypedError(msg)

    def leave(self: attach_pty.Attachment) -> int | None:
        code = detach(self)
        if not detaches:
            msg = "the client would not go"
            raise CcError(msg)
        return code

    monkeypatch.setattr(attach_pty.Attachment, "write", stalled)
    monkeypatch.setattr(attach_pty.Attachment, "detach", leave)
    with pytest.raises(CcError) as caught:
        core.send_message(ctx, "demo", core.SendRequest(text="hello"), FAST)
    assert not isinstance(caught.value, NotConfirmedError)


def test_a_confirmed_send_survives_a_detach_that_fails(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    detach = attach_pty.Attachment.detach

    def leave(self: attach_pty.Attachment) -> None:
        detach(self)
        msg = "the client would not go"
        raise CcError(msg)

    monkeypatch.setattr(attach_pty.Attachment, "detach", leave)
    result = core.send_message(ctx, "demo", core.SendRequest(text="hello"), FAST)
    assert result.confirmed_by


def test_a_draft_is_recognised_however_the_box_wraps_it() -> None:
    rows = ["\u2500" * 20, "\u276f see https://example", "  .com/a/long/path", "\u2500" * 20]
    seen = view.parse_view(rows)
    assert core._shows_draft(seen, "see https://example.com/a/long/path")
    assert not core._shows_draft(seen, "see https://example.com/another")


def test_a_rename_that_took_is_returned_when_the_record_cannot_be_written(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("demo")], call=1)
    fake_claude.agents([record("demo")], call=2)
    fake_claude.agents([record("widgets-fix")])
    fake_claude.screen(ID, "real_idle", after="real_done")

    def unwritable(*_args: object) -> None:
        msg = "sessions.json is locked"
        raise CcError(msg)

    monkeypatch.setattr(core.sessions, "update", unwritable)
    result = core.rename_session(ctx, "demo", "widgets-fix", replace(FAST, confirm_wait=30.0))
    assert result.confirmed_by.startswith("effect observed; ")
    assert "sessions.json is locked" in result.confirmed_by


def test_rename_refusals(ctx: core.Context, fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents([record("demo")])
    with pytest.raises(CcError, match="must not be empty"):
        core.rename_session(ctx, "demo", "   ", FAST)
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    ctx = core.Context.load(home, tmux_dir=ctx.tmux_dir)
    keepalive.bind(ctx.paths, "k", core.resolve("demo", core.read_sessions(ctx, include_all=False)))
    with pytest.raises(CcError, match="demo is the keepalive session 'k'; not renaming"):
        core.rename_session(ctx, "demo", "other", FAST)
    assert fake_claude.typed() == b""
