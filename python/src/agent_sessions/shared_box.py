"""Sending into a session someone has open: their draft is put aside, and comes back.

Every terminal attached to a session shares its one input box. What claude does with it, measured
with claude 2.1.345 (https://github.com/Richard-Lynch/agent-sessions/issues/179):

- Ctrl+S puts the box's text in a stash and empties the box; on an empty box it brings it back.
  There is ONE stash: a second one replaces the first, so a draft is never stashed over another.
- Submitting a message brings the stash back into the box by itself, a queued one too.
- A paste lands whole in vim's normal mode too, and leaves the mode as it was.
- A long paste shows as `[Pasted text #1 +11 lines]`.

Someone typing at the very moment of the paste can still mix with it. So ccs waits for the box to
be quiet, and reads it back twice before it presses Enter. What is typed between the last look and
Enter (milliseconds) goes with the message: that cannot be ruled out, so the sender is told so.
"""

import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from agent_sessions.claude import view
from agent_sessions.errors import CcError, NotConfirmedError, NotTypedError

_PLACEHOLDER = re.compile(r"\[Pasted text #\d+(?: \+\d+ lines?)?\]")

HOLD = 0.3  # seconds the message must stand in the box alone before Enter

STASHED = " Their draft is stashed: Ctrl+S in an empty box brings it back."
COLLAPSES = 200  # characters: no shorter one-line message shows as a placeholder

NONE = ""
RESTORED = "restored"
MISSING = "missing"  # not seen to come back as it was


class Box(Protocol):
    """A session's input box, through a private attach or a tmux pane."""

    def look(self) -> view.View:
        """The screen as it is now."""

    def paste(self, text: str) -> None:
        """Type `text` whole, without submitting; `NotTypedError` when none of it was typed."""

    def enter(self) -> None:
        """Submit."""

    def stash(self) -> None:
        """Ctrl+S: put the draft aside, or bring it back into an empty box."""


@dataclass(frozen=True)
class Timing:
    """How long each step may take."""

    quiet: float  # the box must not change for this long first
    quiet_wait: float  # give up when it keeps changing
    step: float  # for a key to show its effect
    confirm: float  # for the message to be taken
    poll: float
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Taken:
    """The box once it is ccs's to type in: empty, with the draft it held put aside."""

    before: view.View
    draft: str
    had_stash: bool  # the person had stashed something themselves


@dataclass(frozen=True)
class Sent:
    after: view.View
    how: str
    draft: str  # NONE, RESTORED or MISSING


def _same(one: str, other: str) -> bool:
    """Equal but for spaces: the box wraps a word anywhere."""
    return "".join(one.split()) == "".join(other.split())


def _typeable(seen: view.View) -> bool:
    """A prompt to type at: never a permission prompt (Enter would answer it) or shell mode."""
    return seen.kind in {view.IDLE, view.BUSY}


def _wait(box: Box, done: Callable[[view.View], bool], wait: float, timing: Timing) -> view.View:
    """The first view that is `done`, else the last one read."""
    deadline = time.monotonic() + wait
    while True:
        seen = box.look()
        if done(seen) or time.monotonic() >= deadline:
            return seen
        timing.sleep(timing.poll)


def _quiet(box: Box, timing: Timing) -> view.View:
    """The view once the box has stayed the same for a while.

    Raises:
        CcError: it kept changing (someone is typing), or it is not a prompt to type at.
    """
    deadline = time.monotonic() + timing.quiet_wait
    last, since = box.look(), time.monotonic()
    while True:
        if last.recognised and not _typeable(last):
            msg = f"not sending: the session shows a {last.kind}"
            raise CcError(msg)
        now = time.monotonic()
        if last.recognised and now - since >= timing.quiet:
            return last
        if now >= deadline:
            why = "someone is typing in it" if last.recognised else "it shows no prompt ccs knows"
            msg = f"not sending: {why}; try again shortly"
            raise CcError(msg)
        timing.sleep(timing.poll)
        seen = box.look()
        if (seen.recognised, seen.input_text) != (last.recognised, last.input_text):
            since = time.monotonic()
        last = seen


def take(box: Box, timing: Timing) -> Taken:
    """Make the box empty without losing what is in it. Nothing of the message is typed yet.

    Raises:
        CcError: the box cannot be taken safely.
    """
    before = _quiet(box, timing)
    if before.input_empty:
        return Taken(before, "", before.stashed)
    if before.stashed:
        msg = (
            "not sending: the input box holds a draft, and another one is stashed already; claude "
            "keeps only one, so stashing this draft would lose the other"
        )
        raise CcError(msg)
    box.stash()

    def put_aside(seen: view.View) -> bool:
        return _typeable(seen) and seen.input_empty and seen.stashed

    emptied = _wait(box, put_aside, timing.step, timing)
    if not put_aside(emptied):
        msg = (
            "not sending: the draft in the input box could not be stashed (Ctrl+S), or someone "
            "typed meanwhile; if the box looks empty, Ctrl+S in it brings the draft back"
        )
        raise CcError(msg)
    return Taken(emptied, before.input_text, had_stash=False)


def _give_back(box: Box, taken: Taken, timing: Timing) -> bool:
    """Bring the draft back when nothing was typed: only into a box that is still empty."""
    if not taken.draft:
        return True
    with contextlib.suppress(CcError):  # the client may be what went away
        seen = box.look()
        if _typeable(seen) and seen.input_empty and seen.stashed:
            box.stash()
            return _wait(box, lambda v: not v.stashed, timing.step, timing).input_text != ""
    return False


def submit(
    box: Box,
    text: str,
    taken: Taken,
    accepted: Callable[[view.View, view.View], str],
    timing: Timing,
) -> Sent:
    """Type `text` into the taken box, submit it only if it stands there alone, and confirm it.

    `accepted` says how a view proves that the message was taken, given the last one before Enter
    (a turn may have ended since the box was taken), or "".

    Raises:
        NotTypedError: nothing was typed; the draft was brought back, or the error says where it is.
        NotConfirmedError: the message may be in the box or submitted.
    """
    try:
        box.paste(text)
    except NotTypedError as error:
        if _give_back(box, taken, timing):
            raise
        msg = f"{error}.{STASHED}"
        raise NotTypedError(msg) from error

    long = "\n" in text or len(text) > COLLAPSES

    def alone(seen: view.View) -> bool:
        shown = seen.input_text
        collapsed = long and _PLACEHOLDER.fullmatch(shown.strip()) is not None
        mine = _same(shown, text) or collapsed
        return _typeable(seen) and mine

    aside = STASHED if taken.draft else ""
    shown = alone(_wait(box, alone, timing.step, timing))
    timing.sleep(HOLD)
    last = box.look()
    if not (shown and alone(last)):
        msg = (
            "typed, but NOT submitted: the input box does not show the message alone, so someone "
            "may have typed at the same moment, or a prompt came up. The message may still be in "
            f"their box.{aside}"
        )
        raise NotConfirmedError(msg)
    box.enter()

    def back(seen: view.View) -> bool:
        return bool(taken.draft) and _same(seen.input_text, taken.draft)

    def proof(seen: view.View) -> str:
        # Not an empty box: the draft comes back into it, or the person types on.
        mine = alone(seen) and not back(seen)
        unclear = not seen.recognised or seen.kind == view.SCROLLED  # it may have eaten Enter
        return "" if unclear or mine else accepted(last, seen)

    after = _wait(box, lambda v: bool(proof(v)), timing.confirm, timing)
    how = proof(after)
    if not how:
        msg = f"submitted, but could not confirm that it was accepted (view: {after.kind}).{aside}"
        raise NotConfirmedError(msg)
    if not taken.draft:
        return Sent(after, how, NONE)

    after = _wait(box, back, timing.step, timing)
    return Sent(after, how, RESTORED if back(after) else MISSING)
