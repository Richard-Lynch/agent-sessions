"""The `claude --bg` command line, and the raw flags cc refuses to forward (spec §4.3)."""

from pathlib import Path

import pytest

from agent_sessions.claude.argv import RESERVED_FLAGS, NewArgv, check_passthrough, permission_args
from agent_sessions.errors import CcError

LOG = Path("/home/user/.local/state/cc/logs/pending-abc.debug.log")


@pytest.mark.parametrize(
    "extra",
    [
        ("--resume", "x"),
        ("--resume=x",),
        ("-r",),
        ("-c",),
        ("--continue",),
        ("--session-id", "00000000-0000-4000-8000-000000000001"),
        ("--fork-session",),
        ("--bg",),
        ("-p",),
        ("--remote-control",),
        ("--name=other",),
        ("--debug-file", "/home/user/x"),
        ("--permission-mode", "plan"),
        ("--model=opus",),
        ("--verbose", "--worktree", "w"),
    ],
)
def test_reserved_flags_are_refused_by_name(extra: tuple[str, ...]) -> None:
    with pytest.raises(CcError, match="set by cc itself"):
        check_passthrough(extra)


def test_everything_else_passes_through() -> None:
    check_passthrough(("--verbose", "--add-dir", "/home/user/other", "--chrome"))
    assert "--add-dir" not in RESERVED_FLAGS


def test_permission_words() -> None:
    assert permission_args("") == ()
    assert permission_args("settings") == ()
    assert permission_args("danger") == ("--dangerously-skip-permissions",)
    assert permission_args("plan") == ("--permission-mode", "plan")
    with pytest.raises(CcError, match="not a permission mode"):
        permission_args("yolo")


def test_full_argv_in_claude_order() -> None:
    argv = NewArgv(
        name="demo",
        permission="danger",
        debug_file=LOG,
        model="opus",
        agent="example:agent",
        effort="high",
        worktree="feature",
        prompt="hello there",
        extra=("--verbose",),
    ).build()
    assert argv == (
        "--remote-control=demo",
        "--name",
        "demo",
        "--dangerously-skip-permissions",
        "--debug-file",
        str(LOG),
        "--model",
        "opus",
        "--agent",
        "example:agent",
        "--effort",
        "high",
        "--worktree",
        "feature",
        "--verbose",
        "--",
        "hello there",
    )


def test_minimal_argv_has_only_what_cc_always_sets() -> None:
    assert NewArgv(name="demo", permission="", debug_file=LOG).build() == (
        "--remote-control=demo",
        "--name",
        "demo",
        "--debug-file",
        str(LOG),
    )


def test_build_refuses_reserved_extra_before_anything_runs() -> None:
    with pytest.raises(CcError, match="--resume"):
        NewArgv(name="demo", permission="", debug_file=LOG, extra=("--resume", "x")).build()
