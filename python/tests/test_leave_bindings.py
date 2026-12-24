"""The tmux bindings ccs sets for the leave keys, and when it sets them (issue 210)."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core
from agent_sessions.claude import process, tmux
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


# What tmux 3.8a printed for `list-keys -T root KEY` (a real server, the owner's own bindings).
BOUND = {
    "plain": "bind-key  -T root C-\\\\ next-window\n",
    "repeat": 'bind-key -r -T root C-\\\\ display-message "#{@agents_uuid}"\n',
    "conditional": 'bind-key  -T root C-S-z if-shell -F "#{@agents_uuid}" detach-client\n',
}
UNBOUND = "tmux list-keys on agents exited 1: unknown key: {key}"
UNREADABLE = ["no server running on /x/s", "table root doesn't exist", "unknown key: C-x"]


class Root:
    """A server's root table for `Server.run`: what each leave key has, and what was run."""

    def __init__(self, bound: dict[str, str], failure: str = "") -> None:
        self.bound = bound
        self.failure = failure
        self.ran: list[tuple[str, ...]] = []

    def run(self, *args: str) -> str:
        self.ran.append(args)
        if args[:3] != ("list-keys", "-T", "root"):
            return ""
        if self.failure:
            raise tmux.TmuxFailedError(self.failure)
        key = args[3]
        if key in self.bound:
            return self.bound[key]
        msg = UNBOUND.format(key=key)
        raise tmux.TmuxFailedError(msg)


def test_ctrl_z_keeps_its_binding_unchanged() -> None:
    assert tmux.CTRL_Z_BINDING[2:] == (
        "C-z",
        "if-shell",
        "-F",
        "#{@agents_uuid}",
        "detach-client",
        "send-keys C-z",
    )


READ = ("list-keys", "-T", "root")


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    root = Root({})  # a server with neither key bound
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *args, **_kw: root.run(*args))
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: 0)
    monkeypatch.setattr(cli, "_exec_in", lambda _argv, _env: None)
    return root.ran


def attach(
    target_argv: list[str], env: dict[str, str] | None = None, *, switch: bool = False
) -> None:
    cli._attach_here(core.AttachTarget(target_argv, env, "t", switch=switch))


def set_on(monkeypatch: pytest.MonkeyPatch, root: Root) -> None:
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *args, **_kw: root.run(*args))
    tmux.Server(Path("/x/s")).set_leave_bindings()


def test_a_server_with_neither_key_gets_both_in_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root({})
    set_on(monkeypatch, root)
    assert root.ran == [(*READ, "C-S-z"), (*READ, "C-\\"), tmux.leave_bindings()]


@pytest.mark.parametrize("name", list(BOUND))
@pytest.mark.parametrize("key", ["C-S-z", "C-\\"])
def test_a_key_with_any_binding_is_left_alone_and_the_other_is_set(
    monkeypatch: pytest.MonkeyPatch, name: str, key: str
) -> None:
    root = Root({key: BOUND[name]})
    set_on(monkeypatch, root)
    other = "C-\\" if key == "C-S-z" else "C-S-z"
    assert root.ran[-1] == tmux.leave_bindings((other,))


def test_nothing_is_set_when_both_keys_have_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root({"C-S-z": BOUND["conditional"], "C-\\": BOUND["plain"]})
    set_on(monkeypatch, root)
    assert root.ran == [(*READ, "C-S-z"), (*READ, "C-\\")]


@pytest.mark.parametrize("failure", UNREADABLE)
def test_a_key_that_cannot_be_read_is_not_set(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = Root({}, failure)
    set_on(monkeypatch, root)
    assert all(args[:2] != ("bind-key", "-n") for args in root.ran)
    assert len(root.ran) == 2  # both only read


def test_the_unbound_answer_is_the_one_tmux_gives() -> None:
    assert tmux.is_unbound("tmux list-keys on a exited 1: unknown key: C-S-z", "C-S-z")
    assert not tmux.is_unbound("tmux list-keys on a exited 1: unknown key: C-S-z", "C-\\")
    assert not tmux.is_unbound("tmux list-keys on a exited 1: no server running", "C-S-z")


def test_every_tmux_attach_reads_both_keys_then_sets_them(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    attach(TMUX_ATTACH)
    assert ran == [(*READ, "C-S-z"), (*READ, "C-\\"), tmux.leave_bindings()]


def test_the_same_bindings_are_set_whatever_the_config(
    fake_claude: FakeClaude, ran: list[tuple[str, ...]]
) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    attach(TMUX_ATTACH)
    fake_claude.tools.remove("fzf")
    attach(TMUX_ATTACH)
    assert ran.count(tmux.leave_bindings()) == 2


MARK = tmux.LEAVE_VIEW_ENV
OUTER = {"PATH": "/usr/bin", "HOME": "/h", MARK: "1"}  # a marker inherited from an outer client


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """What the client is started with, on either path (the view's `run`, or the exec)."""
    seen: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(tmux.Server, "run", lambda _self, *_a, **_k: "")
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, env: seen.append(("run", env)) or 0)
    monkeypatch.setattr(cli, "_exec_in", lambda _argv, env: seen.append(("exec", env)))
    return seen


def test_the_client_with_the_view_gets_the_marker_and_the_rest_of_its_environment(
    fake_claude: FakeClaude, started: list[tuple[str, dict[str, str] | None]]
) -> None:
    attach(TMUX_ATTACH, {"PATH": "/usr/bin", "HOME": "/h"})  # --nest or an account: explicit
    assert started == [("run", {"PATH": "/usr/bin", "HOME": "/h", MARK: "1"})]


def test_an_inherited_marker_is_removed_on_every_path_a_client_starts(
    fake_claude: FakeClaude,
    started: list[tuple[str, dict[str, str] | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean = {"PATH": "/usr/bin", "HOME": "/h"}
    monkeypatch.setenv(MARK, "1")  # ccs's own environment carries it (a pane of an outer ccs)
    attach(TMUX_ATTACH, OUTER)  # --nest / an account, view on: set by this ccs, once
    switch = ["/usr/bin/tmux", "-S", "/x/s", "switch-client", "-t", "=x"]
    attach(switch, OUTER, switch=True)  # a client in a pane
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    attach(TMUX_ATTACH, OUTER)  # view off, explicit environment
    nested = started[-1][1]
    assert nested == clean
    attach(TMUX_ATTACH, None)  # view off, inheriting: the environment is made explicit, minus it
    inheriting = started[-1][1]
    assert inheriting is not None
    assert MARK not in inheriting
    assert set(inheriting) == {k for k in process.ambient_env() if k != MARK}  # names only
    assert started[0] == ("run", {**clean, MARK: "1"})
    assert started[1] == ("exec", clean)  # a switch


def test_without_fzf_the_marker_is_removed_too(
    fake_claude: FakeClaude, started: list[tuple[str, dict[str, str] | None]]
) -> None:
    fake_claude.tools.remove("fzf")
    attach(TMUX_ATTACH, OUTER)
    assert started == [("exec", {"PATH": "/usr/bin", "HOME": "/h"})]


def test_a_bg_client_never_carries_the_marker(
    fake_claude: FakeClaude,
    started: list[tuple[str, dict[str, str] | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    monkeypatch.setenv(MARK, "1")
    attach(["/usr/bin/claude", "attach", "0a0a0a0a"], OUTER)
    attach(["/usr/bin/claude", "attach", "0a0a0a0a"], None)
    assert [env and MARK in env for _how, env in started] == [False, False]
    assert started[1][1] is not None  # the inherited one is made explicit, without it


def test_nothing_is_changed_when_there_is_no_marker_to_remove(
    fake_claude: FakeClaude,
    started: list[tuple[str, dict[str, str] | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MARK, raising=False)
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text("[attach]\nview = false\n")
    attach(TMUX_ATTACH, None)
    assert started == [("exec", None)]  # inherit, as before


def test_the_launch_environment_never_carries_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MARK, "1")
    # every session, pane and background client is launched from this environment
    assert (MARK in process.clean_env()) is False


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
