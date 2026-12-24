"""Running the `claude` CLI: one place for the executable, the environment and the timeouts.

Every call has a timeout (spec §3 rule 4): a `claude` that does not answer is reported as
unreadable, never waited on forever and never shown as "no sessions". Nothing here parses output;
that is `state.py` and `debug_log.py`.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

from agent_sessions.errors import ClaudeFailedError, SourceUnreadableError

# Timeouts in seconds. `--bg` returns in under a second once the daemon is up; starting the daemon
# itself is what the margin is for.
AGENTS_TIMEOUT = 10.0
LOGS_TIMEOUT = 10.0
STOP_TIMEOUT = 30.0
START_TIMEOUT = 60.0
AUTH_TIMEOUT = 20.0

# Variables that identify the *calling* Claude Code session. A child that inherits them believes it
# is nested inside the parent and can attach to the wrong Remote Control bridge or messaging socket
# (ported from new_session.py). `CLAUDE_JOB_DIR` names the calling background job: an interactive
# claude that inherits it takes that job's name (spike S, issue #13).
# Set by ccs on the one tmux client it runs with the agents view on (the leave keys read it). Only
# the ccs that starts that client may set it: `forget_leave_marker` drops an inherited one when ccs
# starts, so nothing ccs launches afterwards (a tmux server, a session, a pane, a client) has it.
LEAVE_VIEW_ENV = "CCS_LEAVE_VIEW"

_SESSION_ENV = re.compile(
    r"^(CLAUDECODE|CCS_ACCOUNT|CLAUDE_PID|CLAUDE_EFFORT|CLAUDE_JOB_DIR"
    r"|CLAUDE_CODE_(ENTRYPOINT|EXECPATH|SESSION_\w+|SESSION|BRIDGE_\w+|MESSAGING_\w+|CHILD_SESSION))$"
)

# The launching command's choice of colour for its own output. A session outlives that command and
# is opened later in other terminals: one started from Codex, whose shell sets `NO_COLOR=1`, would
# stay colourless everywhere.
COLOUR_ENV = frozenset({"NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE"})


def _environ() -> MutableMapping[str, str]:
    return os.environ  # ruff: ignore[banned-api] the child's environment is this one, filtered


def ambient_env() -> dict[str, str]:
    """This process's environment."""
    return dict(_environ())


def forget_leave_marker() -> None:
    """Drop an inherited `LEAVE_VIEW_ENV` from this process: ccs's own start-up, once."""
    _environ().pop(LEAVE_VIEW_ENV, None)


def clean_env() -> dict[str, str]:
    """This process's environment without the variables that name a Claude session."""
    return {key: value for key, value in ambient_env().items() if not _SESSION_ENV.match(key)}


def without_colour_choice(env: Mapping[str, str]) -> dict[str, str]:
    """`env` without `COLOUR_ENV`, so claude picks its colours from the terminal it draws on."""
    return {key: value for key, value in env.items() if key not in COLOUR_ENV}


@dataclass(frozen=True)
class Output:
    """What a finished `claude` call left behind."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    def detail(self) -> str:
        """stderr, else stdout, trimmed, for an error message."""
        return (self.stderr.strip() or self.stdout.strip())[-2000:]


def find_claude() -> Path:
    """The `claude` executable on PATH."""
    found = shutil.which("claude")
    if found is None:
        msg = "cannot read: no `claude` executable on PATH"
        raise SourceUnreadableError(msg)
    return Path(found)


@dataclass(frozen=True)
class Claude:
    """The `claude` CLI at one path. Methods map one-to-one onto its subcommands.

    `env` is the whole environment of every child (an account's launch context, see
    `agent_sessions.accounts.account_env`); `None` means `clean_env()`, as before accounts existed.
    """

    exe: Path
    env: Mapping[str, str] | None = field(default=None, compare=False)

    def child_env(self) -> dict[str, str]:
        """The environment a child of this `claude` gets, never the caller's colour choice."""
        return without_colour_choice(clean_env() if self.env is None else self.env)

    @classmethod
    def on_path(cls) -> "Claude":
        return cls(find_claude())

    def run(self, *args: str, timeout: float, cwd: Path | None = None) -> Output:
        """Run `claude <args>` to completion; a timeout or an unrunnable binary is unreadable."""
        argv = (str(self.exe), *args)
        try:
            # Bytes, decoded by hand: text mode would turn every "\r" of a terminal recording
            # (`claude logs`) into "\n" and shift the whole screen.
            done = subprocess.run(
                argv,
                capture_output=True,
                timeout=timeout,
                cwd=cwd,
                env=self.child_env(),
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as error:
            msg = f"cannot read: `claude {' '.join(args[:2])}` did not answer in {timeout:g} s"
            raise SourceUnreadableError(msg) from error
        except OSError as error:
            msg = f"cannot read: `{self.exe}` could not be run: {error}"
            raise SourceUnreadableError(msg) from error
        return Output(
            argv,
            done.returncode,
            done.stdout.decode("utf-8", errors="replace"),
            done.stderr.decode("utf-8", errors="replace"),
        )

    def checked(self, *args: str, timeout: float, cwd: Path | None = None) -> Output:
        """`run`, and a non-zero exit is `ClaudeFailed` with claude's own words."""
        output = self.run(*args, timeout=timeout, cwd=cwd)
        if output.returncode != 0:
            msg = (
                f"`claude {' '.join(args)}` exited {output.returncode}: "
                f"{output.detail() or '(no output)'}"
            )
            raise ClaudeFailedError(msg)
        return output

    def agents_json(self, *, include_all: bool) -> str:
        """The raw text of `claude agents --json [--all]`."""
        args = ("agents", "--json", "--all") if include_all else ("agents", "--json")
        return self.checked(*args, timeout=AGENTS_TIMEOUT).stdout

    def logs(self, session_id: str) -> str:
        """A background session's recent terminal output (`claude logs <id>`).

        claude prints `Couldn't read logs for <id> — <why>` on stdout and exits 0 when the daemon's
        control socket is gone (seen 2026-12-04); that is a failure here, never a blank screen.
        """
        output = self.checked("logs", session_id, timeout=LOGS_TIMEOUT).stdout
        if output.lstrip().startswith("Couldn't read logs"):
            msg = f"`claude logs {session_id}`: {output.strip()}"
            raise ClaudeFailedError(msg)
        return output

    def stop(self, session_id: str) -> Output:
        """`claude stop <id>`: the conversation is kept."""
        return self.checked("stop", session_id, timeout=STOP_TIMEOUT)

    def respawn(self, session_id: str) -> Output:
        """`claude respawn <id>`: same conversation, new process, Remote Control reconnects."""
        return self.checked("respawn", session_id, timeout=STOP_TIMEOUT)

    def remove(self, session_id: str) -> Output:
        """`claude rm <id>`: forget a stopped job and its saved flags; the conversation is kept.

        It also deletes the job's own folder, with the session's `tmp` in it, and a worktree claude
        made for the job: never call it for a job with a worktree.
        """
        return self.checked("rm", session_id, timeout=STOP_TIMEOUT)

    def mcp_add(self, name: str, command: list[str]) -> Output:
        """`claude mcp add -s user <name> -- <command…>`: an MCP server for every project."""
        return self.checked("mcp", "add", "-s", "user", name, "--", *command, timeout=STOP_TIMEOUT)

    def mcp_remove(self, name: str) -> Output:
        """`claude mcp remove <name> -s user`: drop the user-scope server of that name."""
        return self.checked("mcp", "remove", name, "-s", "user", timeout=STOP_TIMEOUT)

    def start_background(self, args: tuple[str, ...], cwd: Path) -> Output:
        """`claude --bg <args>` in `cwd`; claude prints the new session's id."""
        return self.checked("--bg", *args, timeout=START_TIMEOUT, cwd=cwd)

    def auth_status(self, cwd: Path) -> Output:
        """`claude auth status --json` in `cwd` (settings there can change the answer)."""
        return self.run("auth", "status", "--json", timeout=AUTH_TIMEOUT, cwd=cwd)

    def attach_argv(self, session_id: str) -> list[str]:
        """What to exec for `claude attach <id>` (interactive: the caller execs it)."""
        return [str(self.exe), "attach", session_id]

    def passthrough_argv(self, args: tuple[str, ...]) -> list[str]:
        """What to exec for `cc claude ARGS…`."""
        return [str(self.exe), *args]
