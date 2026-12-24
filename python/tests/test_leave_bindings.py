"""The tmux bindings ccs sets for the leave keys, and when it sets them (issue 210)."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core
from agent_sessions.claude import tmux
from agent_sessions.config import config_path
from tests.conftest import FakeClaude, fixture_json

runner = CliRunner()
TMUX_ATTACH = ["/usr/bin/tmux", "-S", "/x/s", "attach-session", "-t", "=agents-aaaaaaaaaaaa"]
EXIT = f"detach-client -E 'exit {tmux.LEAVE_VIEW_STATUS}'"


def test_the_exact_bindings_with_the_view_on() -> None:
    assert tmux.leave_bindings(view=True) == (
        ("bind-key", "-n", "C-S-z", "if-shell", "-F", "#{@agents_uuid}", EXIT, "send-keys C-S-z"),
        ("bind-key", "-n", "C-\\", "if-shell", "-F", "#{@agents_uuid}", EXIT, "send-keys C-\\\\"),
    )


def test_with_the_view_off_the_keys_are_a_plain_detach() -> None:
    commands = tmux.leave_bindings(view=False)
    assert [c[6] for c in commands] == ["detach-client", "detach-client"]
    assert [c[7] for c in commands] == ["send-keys C-S-z", "send-keys C-\\\\"]


def test_ctrl_z_keeps_its_binding_unchanged() -> None:
    assert tmux.CTRL_Z_BINDING[2:] == (
        "C-z",
        "if-shell",
        "-F",
        "#{@agents_uuid}",
        "detach-client",
        "send-keys C-z",
    )


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *args, **_kw: commands.append(args) or "")
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: 0)
    monkeypatch.setattr(cli, "_exec_in", lambda _argv, _env: None)
    return commands


def attach(target_argv: list[str]) -> None:
    cli._attach_here(core.AttachTarget(target_argv, None, "t"))


def test_every_tmux_attach_sets_them_for_the_view(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    attach(TMUX_ATTACH)
    assert tuple(ran) == tmux.leave_bindings(view=True)


def test_with_the_view_off_the_keys_are_bound_as_a_plain_detach(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    attach(TMUX_ATTACH)
    assert tuple(ran) == tmux.leave_bindings(view=False)


def test_without_fzf_the_keys_are_bound_as_a_plain_detach(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    fake_claude.tools.remove("fzf")
    attach(TMUX_ATTACH)
    assert tuple(ran) == tmux.leave_bindings(view=False)


def test_a_bg_attach_sets_no_binding(fake_claude: FakeClaude, ran: list[tuple[str, ...]]) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    attach(["/usr/bin/claude", "attach", "0a0a0a0a"])
    assert ran == []


def test_a_server_that_cannot_be_reached_does_not_stop_the_attach(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: str, **_kw: str) -> str:
        msg = "no answer"
        raise tmux.SourceUnreadableError(msg)

    monkeypatch.setattr(tmux.Server, "run", lambda _self, *args, **kw: refuse(*args, **kw))
    attached: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_attached", lambda argv, _env: attached.append(argv) or 0)
    attach(TMUX_ATTACH)
    assert attached == [TMUX_ATTACH]
