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
DETACH = "detach-client -E 'test -n \"$CCS_LEAVE_VIEW\" && exit 211; exit 0'"


def test_the_exact_binding_of_each_key() -> None:
    assert tmux.leave_binding("C-S-z") == (
        *("bind-key", "-n", "C-S-z", "if-shell", "-F", "#{@agents_uuid}"),
        *(DETACH, "send-keys C-S-z"),
    )
    assert tmux.leave_binding("C-\\")[2:] == (
        *("C-\\", "if-shell", "-F", "#{@agents_uuid}", DETACH, "send-keys C-\\\\"),
    )


def test_both_keys_are_set_by_one_tmux_command() -> None:
    command = tmux.leave_bindings()
    assert command.count(";") == 1  # two bind-keys joined: one call, never one without the other
    assert command[: len(tmux.leave_binding("C-S-z"))] == tmux.leave_binding("C-S-z")
    assert command[-len(tmux.leave_binding("C-\\")) :] == tmux.leave_binding("C-\\")


def test_the_binding_does_not_depend_on_the_config() -> None:
    assert "view" not in DETACH.lower().replace("ccs_leave_view", "")


OWN = 'bind-key  -T root {key} if-shell -F "#{{@agents_uuid}}" {command} "send-keys {key}"\n'
CURRENT = tmux.leave_binding("C-S-z")[6]
OLD_VIEW = "detach-client -E 'exit 211'"


@pytest.mark.parametrize(
    ("listing", "wanted"),
    [
        ("", ("C-S-z", "C-\\")),
        ("bind-key  -T root C-z if-shell -F x detach-client y\n", ("C-S-z", "C-\\")),
        (
            OWN.format(key="C-S-z", command=f"'{CURRENT}'")
            + OWN.format(key="C-\\\\", command=f"'{CURRENT}'"),
            (),
        ),
        (
            OWN.format(key="C-S-z", command=OLD_VIEW)
            + OWN.format(key="C-\\\\", command="detach-client"),
            ("C-S-z", "C-\\"),
        ),
        ("bind-key  -T root C-\\\\ next-window\n", ("C-S-z",)),
        ("bind-key  -T root C-S-z display-popup\nbind-key  -T root C-\\\\ next-window\n", ()),
        ("bind-key  -T prefix C-\\\\ next-window\n", ("C-S-z", "C-\\")),
    ],
)
def test_only_keys_that_are_unbound_or_ccs_own_are_bound(
    listing: str, wanted: tuple[str, ...]
) -> None:
    assert tmux.leave_keys_to_bind(listing) == wanted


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


READ = ("list-keys", "-T", "root")


def test_every_tmux_attach_reads_the_server_then_sets_both_keys_in_one_call(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    attach(TMUX_ATTACH)
    assert ran == [READ, tmux.leave_bindings()]


def test_the_same_bindings_are_set_whatever_the_config(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    attach(TMUX_ATTACH)
    fake_claude.tools.remove("fzf")
    attach(TMUX_ATTACH)
    assert ran == [READ, tmux.leave_bindings()] * 2


def test_a_key_the_owner_bound_is_not_taken(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(_self: tmux.Server, *args: str, **_kw: str) -> str:
        commands.append(args)
        return "bind-key  -T root C-\\\\ next-window\n" if args == READ else ""

    monkeypatch.setattr(tmux.Server, "run", run)
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: 0)
    attach(TMUX_ATTACH)
    assert commands == [READ, tmux.leave_bindings(("C-S-z",))]


def test_nothing_is_set_when_the_keys_are_already_ccs_own(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []
    own = "".join(OWN.format(key=k, command=f"'{CURRENT}'") for k in ("C-S-z", "C-\\\\"))
    monkeypatch.setattr(
        tmux.Server,
        "run",
        lambda _s, *args, **_k: commands.append(args) or (own if args == READ else ""),
    )
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: 0)
    attach(TMUX_ATTACH)
    assert commands == [READ]


def test_the_client_with_the_view_carries_the_variable_and_no_other_does(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, str] | None] = []
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *_a, **_k: "")
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, env: seen.append(env) or 0)
    attach(TMUX_ATTACH)
    assert seen[0] is not None
    assert seen[0][tmux.LEAVE_VIEW_ENV] == "1"
    fake_claude.agents(fixture_json("agents_live.json"))
    attach(["/usr/bin/claude", "attach", "0a0a0a0a"])  # a bg client
    assert seen[1] is None


def test_with_the_view_off_the_client_does_not_carry_it(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    seen: list[dict[str, str] | None] = []
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *_a, **_k: "")
    monkeypatch.setattr(cli, "_exec_in", lambda _argv, env: seen.append(env))
    attach(TMUX_ATTACH)
    assert seen == [None]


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
