"""The `claude --bg …` command line `cc new` builds, and the raw flags it refuses to forward.

cc sets the session id's owner (`--bg`), the name, Remote Control, the permission mode, the model,
the agent, the effort, the worktree and the debug file itself. A raw `-- ARGS…` that repeats one of
them would either be overridden silently or break the id join (spec §4.3, Codex 9), so it is
refused by name, in both `--flag value` and `--flag=value` forms.
"""

from dataclasses import dataclass
from pathlib import Path

from agent_sessions.config import CLAUDE_PERMISSION_MODES
from agent_sessions.errors import CcError

RESERVED_FLAGS: frozenset[str] = frozenset(
    {
        "--bg",
        "--background",
        "--resume",
        "-r",
        "--continue",
        "-c",
        "--session-id",
        "--fork-session",
        "--print",
        "-p",
        "--remote-control",
        "--name",
        "-n",
        "--debug-file",
        "--permission-mode",
        "--dangerously-skip-permissions",
        "--model",
        "-m",
        "--agent",
        "--effort",
        "--worktree",
        "-w",
    }
)


def check_passthrough(args: tuple[str, ...]) -> None:
    """Refuse raw claude arguments cc reserves for itself."""
    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag in RESERVED_FLAGS:
            msg = f"{flag} is set by cc itself and cannot be passed through (spec §4.3)"
            raise CcError(msg)


def permission_args(permission: str) -> tuple[str, ...]:
    """The flag(s) for a permission word from config or `--perm`/`--danger`."""
    if permission in {"", "settings"}:
        return ()
    if permission == "danger":
        return ("--dangerously-skip-permissions",)
    if permission in CLAUDE_PERMISSION_MODES:
        return ("--permission-mode", permission)
    modes = ", ".join(sorted(CLAUDE_PERMISSION_MODES))
    msg = f"{permission!r} is not a permission mode (one of: {modes}, danger, settings)"
    raise CcError(msg)


@dataclass(frozen=True)
class NewArgv:
    """Everything that decides the `claude --bg` command line, resolved."""

    name: str
    permission: str
    debug_file: Path
    model: str = ""
    agent: str = ""
    effort: str = ""
    worktree: str = ""
    prompt: str = ""
    extra: tuple[str, ...] = ()

    def build(self) -> tuple[str, ...]:
        """The arguments after `claude --bg` (`Claude.start_background` adds `--bg`)."""
        check_passthrough(self.extra)
        args: list[str] = [
            # `=` form so the optional value cannot swallow the next argument.
            f"--remote-control={self.name}",
            "--name",
            self.name,
            *permission_args(self.permission),
            "--debug-file",
            str(self.debug_file),
        ]
        for flag, value in (
            ("--model", self.model),
            ("--agent", self.agent),
            ("--effort", self.effort),
            ("--worktree", self.worktree),
        ):
            if value:
                args.extend((flag, value))
        args.extend(self.extra)
        if self.prompt:
            args.extend(("--", self.prompt))
        return tuple(args)
