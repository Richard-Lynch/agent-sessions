"""`send` into a session someone has open in a terminal (issue #179), on both backends."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import claims, core, shared_box
from agent_sessions.cli import app
from agent_sessions.config import SendConfig
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import FakeClaude
from tests.test_core_new import ID, SID, record
from tests.test_core_send import FAST, idle_then_busy
from tests.test_tmux_backend import PACE, UUID, agents, start, state, with_tmux_clients

__all__ = ["agents"]  # the fixture

RULE = "\u2500" * 60
SOON = {"quiet": 0.05, "quiet_wait": 1.0, "key_wait": 1.0}
BG = replace(FAST, **SOON)
TMUX = replace(PACE, **SOON)
CAREFUL = core.SendRequest(text="run the tests", while_attached=True)


def screen(box: str, *, above: str = "", stashed: bool = False) -> str:
    hint = " " * 40 + "draft stashed" if stashed else ""
    return f"{above}\n{hint}\n{RULE}\n\u276f {box}\n{RULE}\n  -- INSERT --\n"


BUSY = "\u273d Cooking\u2026 (2s \u00b7 \u2193 4 tokens)"


def screens(fake: FakeClaude, session_id: str, draft: str = "") -> None:
    """What the box shows at each step, as recorded with real claude."""
    folder = fake.root / "screens"
    folder.mkdir(exist_ok=True)
    for stem, text in {
        "": screen(draft),
        ".stashed": screen("", stashed=True),
        ".typing": screen("{text}", stashed=bool(draft)),
        ".after": screen(draft, above=BUSY),
    }.items():
        (folder / f"{session_id}{stem}.txt").write_text(text)


@pytest.fixture
def watched(fake_claude: FakeClaude) -> FakeClaude:
    """A background session `demo` with a terminal attached and a draft in its box."""
    fake_claude.tools.ps_args(f"  1 /sbin/launchd\n 9001 claude attach {ID}\n")
    idle_then_busy(fake_claude)
    screens(fake_claude, ID, "my draft")
    return fake_claude


def test_a_draft_is_kept_and_the_sender_is_told(ctx: core.Context, watched: FakeClaude) -> None:
    result = core.send_message(ctx, "demo", CAREFUL, BG)
    assert result.confirmed_by == "input empty + busy"
    assert watched.typed() == b"\x13\x1b[200~run the tests\x1b[201~\r\x1a"
    assert "pid 9001" in result.attached
    assert "`peek`" in result.notice
    assert "is back" in result.notice


def test_the_session_is_claimed_while_ccs_types(
    ctx: core.Context, watched: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    take = shared_box.take

    def looking(box: shared_box.Box, timing: shared_box.Timing) -> shared_box.Taken:
        seen.append(claims.path(ctx.paths, SID).exists())
        return take(box, timing)

    monkeypatch.setattr(shared_box, "take", looking)
    core.send_message(ctx, "demo", CAREFUL, BG)
    assert seen == [True]
    assert not claims.path(ctx.paths, SID).exists()


@pytest.mark.parametrize(
    ("setting", "choice", "sends"),
    [(False, None, False), (False, True, True), (True, None, True), (True, False, False)],
)
def test_the_send_decides_before_the_setting(
    ctx: core.Context,
    watched: FakeClaude,
    setting: bool,
    choice: bool | None,
    sends: bool,
) -> None:
    ctx = replace(ctx, config=replace(ctx.config, send=SendConfig(while_attached=setting)))
    request = core.SendRequest(text="run the tests", while_attached=choice)
    if sends:
        assert core.send_message(ctx, "demo", request, BG).attached
        return
    with pytest.raises(CcError, match="--while-attached"):
        core.send_message(ctx, "demo", request, BG)
    assert watched.typed() == b""


@pytest.mark.parametrize("while_attached", [True, None])
def test_a_message_cannot_press_keys(
    ctx: core.Context,
    watched: FakeClaude,
    while_attached: bool | None,
) -> None:
    """The sequence that ends a bracketed paste is removed, with and without a terminal there."""
    if while_attached is None:
        watched.tools.ps_args("  1 /sbin/launchd\n")
        screens(watched, ID)
    text = "hi\x1b[201~\r!rm -rf x\r"
    core.send_message(ctx, "demo", core.SendRequest(text, while_attached=while_attached), BG)
    assert watched.typed().endswith(b"\x1b[200~hi[201~\n!rm -rf x\n\x1b[201~\r\x1a")


def test_only_control_characters_is_nothing_to_send(ctx: core.Context, watched: FakeClaude) -> None:
    with pytest.raises(CcError, match="nothing to send"):
        core.send_message(ctx, "demo", replace(CAREFUL, text="\x1b\x03"), BG)
    assert watched.typed() == b"\x1a"  # only the detach


def test_without_enter_it_is_refused(ctx: core.Context, watched: FakeClaude) -> None:
    with pytest.raises(CcError, match="without Enter"):
        core.send_message(ctx, "demo", replace(CAREFUL, enter=False), BG)
    assert watched.typed() == b""


def test_nobody_attached_is_an_ordinary_send(ctx: core.Context, fake_claude: FakeClaude) -> None:
    idle_then_busy(fake_claude)
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    result = core.send_message(ctx, "demo", CAREFUL, BG)
    assert (result.attached, result.notice) == ("", "")


def test_a_tmux_pane_takes_the_same_steps(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_one.txt")
    screens(fake_claude, UUID, "my draft")
    result = core.send_message(ctx, "t1", CAREFUL, TMUX)
    assert "iTerm" in result.attached
    assert "is back" in result.notice
    panes = state(fake_claude)["panes"]
    assert isinstance(panes, list)
    typed = (fake_claude.tools.root / f"tmux_typed_{panes[0]['id']}.txt").read_bytes()
    assert typed == b"C-s\x1b[200~run the tests\x1b[201~\r"


def test_someone_scrolled_back_in_tmux_is_left_alone(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """Copy mode takes Enter and Ctrl+S, while a paste reaches claude."""
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_one.txt")
    screens(fake_claude, UUID)
    (fake_claude.tools.root / "tmux_scrolled").touch()
    with pytest.raises(CcError, match="scrolling back"):
        core.send_message(ctx, "t1", CAREFUL, TMUX)
    assert not list(fake_claude.tools.root.glob("tmux_typed_*"))


def test_the_cli_passes_the_choice_and_prints_the_notice(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("demo")])
    session = core.read_sessions(ctx, include_all=False)[0]
    asked: list[bool | None] = []

    def sent(_ctx: core.Context, _ref: str, request: core.SendRequest) -> core.SendResult:
        asked.append(request.while_attached)
        seen = core.view.parse_view([], [])
        return core.SendResult(session, "x", seen, seen, "queued", "iTerm", "check it")

    monkeypatch.setattr(core, "send_message", sent)
    for flag in ([], ["--while-attached"], ["--no-while-attached"]):
        result = CliRunner().invoke(app, ["send", "demo", "hi", *flag])
        assert result.exit_code == 0, result.output
        assert "note: check it" in result.output
    assert asked == [None, True, False]


def test_the_mcp_tool_says_what_to_check() -> None:
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    described = tools["send_message"].description or ""
    assert "while_attached" in described
    assert "`peek`" in described
