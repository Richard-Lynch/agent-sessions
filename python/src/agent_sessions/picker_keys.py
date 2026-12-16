"""The picker's keys that keep it open: `ccs _key VERB REF ACCOUNT`, which fzf runs (`execute`).

fzf's own output is captured (it says what was picked), so these talk to the terminal itself
(`/dev/tty`), never to stdout. A verb that only shows something returns without waiting: peek
when its pager closes, copy and open after saying what they did for a moment. Any other prints
what it did and waits for enter, so you can read it before the list comes back. Stop and restart
ask first (default no). An error is printed, never raised: fzf would only show an exit status.
"""

import shutil
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO

from agent_sessions import core
from agent_sessions.claude.debug_log import phone_link
from agent_sessions.claude.state import Session

# Tried in order; the first one installed takes the text on stdin.
CLIPBOARDS = (("pbcopy",), ("wl-copy",), ("xclip", "-selection", "clipboard"))
OPENERS = ("open", "xdg-open")
PEEK_ROWS = 1000
# How long copy and open show what they did before the list comes back (tests set 0).
FLASH_SECONDS = 1.0


@dataclass(frozen=True)
class Terminal:
    """Where a key's prompts and messages go, and its answers come from."""

    read: TextIO
    write: TextIO

    def say(self, text: str) -> None:
        self.write.write(text + "\n")
        self.write.flush()

    def ask(self, question: str) -> str:
        self.write.write(question)
        self.write.flush()
        return self.read.readline().rstrip("\n")

    def confirm(self, question: str) -> bool:
        return self.ask(f"{question} [y/N] ").strip().lower() in {"y", "yes"}

    def pause(self) -> None:
        self.ask("(enter to go back) ")

    def flash(self, text: str) -> None:
        """Say `text` and leave it up for a moment, without waiting for enter."""
        self.say(text)
        time.sleep(FLASH_SECONDS)


@contextmanager
def open_terminal() -> Generator[Terminal]:
    """The controlling terminal (tests swap this out).

    Two handles: a tty cannot seek, so Linux refuses one opened "r+" in text mode.
    """
    tty = Path("/dev/tty")
    with tty.open(encoding="utf-8") as read, tty.open("w", encoding="utf-8") as write:
        yield Terminal(read=read, write=write)


def _who(session: Session) -> str:
    return f"{session.name or '(unnamed)'} ({session.id or session.session_id})"


def _stop(ctx: core.Context, session: Session, term: Terminal) -> bool:
    if not term.confirm(f"stop {_who(session)}?"):
        return False
    result = core.StopResult()
    stopped = core.stop_session(ctx, session.ref, result=result)
    for uuid in result.stopped[:-1]:
        term.say(f"stopped {uuid}")
    term.say(f"stopped {_who(stopped)}")
    for uuid in result.skipped_independent:
        term.say(f"skipped {uuid}: independent")
    for item in result.skipped + result.failed:
        term.say(f"{item['session']}: {item['reason']}")
    return True


def _restart(ctx: core.Context, session: Session, term: Terminal) -> bool:
    if not term.confirm(f"restart {_who(session)}?"):
        return False
    result = core.restart_session(ctx, session.ref)
    term.say(f"respawned {_who(result if isinstance(result, Session) else result.session)}")
    return True


def _move(ctx: core.Context, session: Session, term: Terminal) -> bool:
    if session.live:
        to = "bg" if session.kind == "interactive" else "tmux"
    else:  # a stopped session: away from where it would resume
        record = core.sessions.get(ctx.paths, session.session_id)
        to = "bg" if record is not None and record.backend == "tmux" else "tmux"
    if not term.confirm(f"move {_who(session)} to {to}?"):
        return False
    result = core.move_session(ctx, session.session_id or session.ref, to)
    term.say(f"{result.outcome}: {_who(result.session)} on {to}")
    return True


def _heal(ctx: core.Context, session: Session, term: Terminal) -> bool:
    term.say(f"healing {_who(session)}…")
    result = core.heal_session(ctx, session.ref)
    term.say(f"healed {_who(result.session)}: {result.step}, {result.evidence}")
    return True


def _send(ctx: core.Context, session: Session, term: Terminal) -> bool:
    text = term.ask(f"message to {_who(session)} (empty: cancel): ")
    if not text.strip():
        return False
    result = core.send_message(ctx, session.ref, core.SendRequest(text=text))
    term.say(f"delivered to {_who(result.session)}: {result.confirmed_by}")
    if result.notice:
        term.say(f"note: {result.notice}")
    return True


def _rename(ctx: core.Context, session: Session, term: Terminal) -> bool:
    new_name = term.ask(f"new name for {_who(session)} (empty: cancel): ").strip()
    if not new_name:
        return False
    result = core.rename_session(ctx, session.ref, new_name)
    term.say(f"renamed {_who(result.session)} -> {new_name}: {result.confirmed_by}")
    return True


def _keep(ctx: core.Context, session: Session, term: Terminal) -> bool:
    entry = core.keepalive_entry(ctx, session)
    if entry is None:
        msg = f"{_who(session)} is not a keepalive session"
        raise core.CcError(msg)
    now = core.keep(ctx, entry.key)
    status = core.keep(ctx, entry.key, on=not now.supervised)
    mode = "supervised" if status.supervised else "paused"
    term.say(f"keepalive {status.key} ({status.name or 'unnamed'}): {mode}")
    return True


def _peek(ctx: core.Context, session: Session, term: Terminal) -> bool:
    rows = core.peek(ctx, session.ref, lines=PEEK_ROWS).rows
    text = "\n".join(row.rstrip() for row in rows).strip("\n") + "\n"
    pager = shutil.which("less")
    if pager is None:
        term.say(text)
        return True  # printed: wait, so it can be read
    # +G opens at the bottom, where the prompt is; -R keeps the colours.
    subprocess.run([pager, "-R", "+G"], input=text, text=True, stdout=term.write, check=False)
    return False


def _copy(ctx: core.Context, session: Session, term: Terminal) -> bool:
    link = None
    if session.live:  # a bg session's `claude logs`, or a tmux pane's screen
        try:
            link = phone_link(core.peek(ctx, session.ref, lines=PEEK_ROWS).raw)
        except core.CcError:
            link = None
    text = link or session.id or session.session_id
    for tool in CLIPBOARDS:
        found = shutil.which(tool[0])
        if found is not None:
            subprocess.run([found, *tool[1:]], input=text, text=True, check=True, timeout=10)
            term.flash(f"copied {'the phone link' if link else 'the id'}: {text}")
            return False
    term.say(f"no clipboard tool (pbcopy, wl-copy, xclip); here it is:\n{text}")
    return True


def _open(_ctx: core.Context, session: Session, term: Terminal) -> bool:
    if not session.cwd:
        msg = f"{_who(session)} has no folder recorded"
        raise core.CcError(msg)
    for opener in OPENERS:
        found = shutil.which(opener)
        if found is not None:
            subprocess.run([found, session.cwd], check=True, timeout=30)
            term.flash(f"opened {session.cwd}")
            return False
    term.say(f"nothing to open folders with (open, xdg-open); the folder is:\n{session.cwd}")
    return True


# Each verb returns whether it printed something worth pausing on.
VERBS: dict[str, Callable[[core.Context, Session, Terminal], bool]] = {
    "stop": _stop,
    "restart": _restart,
    "heal": _heal,
    "send": _send,
    "rename": _rename,
    "keep": _keep,
    "move": _move,
    "peek": _peek,
    "copy": _copy,
    "open": _open,
}


def run(
    verb: str, ref: str, term: Terminal, load: Callable[[], core.Context], *, account: str = ""
) -> None:
    """Do `verb` to the session `ref` names, talking on `term`; errors are said, not raised.

    With `account` (the row's), only that account's sessions are looked at, here and by the
    verb: another account can have the same short id.
    """
    if not ref:  # the list is empty: nothing is selected
        return
    try:
        ctx = replace(load(), only=account)
        session = core.resolve_session(ctx, ref, core.read_sessions(ctx, include_all=True))
        shown = VERBS[verb](ctx, session, term)
    except (core.CcError, OSError, subprocess.SubprocessError) as error:
        term.say(f"error: {error}")
        shown = True
    if shown:
        term.pause()
