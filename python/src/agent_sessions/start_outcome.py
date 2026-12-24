"""Whether a start worked: the one place that decides, from facts gathered elsewhere.

`decide` reads and writes nothing. Callers collect what they know (what claude printed, what each
look at claude's session list showed, whether this is a resume, whether an earlier attempt is
recorded) and show the answer; none of them reaches a verdict of its own. A start that cannot be
confirmed is `UNKNOWN`, never `FAILED`: a caller told it failed starts the session a second time
(https://github.com/Richard-Lynch/agent-sessions/issues/204).
"""

from collections.abc import Sequence
from enum import Enum


class Look(Enum):
    """What one look at claude's session list showed of the session being started."""

    LIVE = "listed and running"
    NO_PROCESS = "listed, with no process yet"
    ENDED = "listed as failed or ended"
    UNCHANGED = "the old stopped job, listed unchanged"  # a resume only
    ABSENT = "not listed"
    UNREADABLE = "the list could not be read"


class Outcome(Enum):
    STARTED = "started"
    STARTED_NOTED = "started, with a note"  # listed, but no process yet
    FAILED = "failed"
    UNKNOWN = "cannot tell"


def decide(
    *,
    printed_id: bool,
    looks: Sequence[Look],
    resume: bool = False,
    earlier_attempt: bool = False,
) -> Outcome:
    """The outcome of a start, from what is known.

    `looks` are every look so far, in order. `earlier_attempt` is a recorded attempt, inside the
    grace, that was never confirmed (it counts for a resume only: a new conversation has no id to
    record it under).

    A session seen running is started, whatever was seen before or printed (so rows 3 and 7 of
    the table apply only when none was seen running); after that a look that showed it failed or
    ended is failed for good; a start that was never confirmed, or whose list could not be read,
    is unknown.
    """
    if Look.LIVE in looks:  # a session seen running is started, whatever was seen or printed before
        return Outcome.STARTED
    if Look.ENDED in looks:  # seen at any look, the last included: a later gap never undoes it
        return Outcome.FAILED
    readable = [look for look in looks if look is not Look.UNREADABLE]
    if readable and readable[-1] is Look.NO_PROCESS:  # a record that went away again is not listed
        return Outcome.STARTED_NOTED
    if resume and earlier_attempt:  # nothing new is listed: a second start could be a second one
        return Outcome.UNKNOWN
    if not printed_id:
        return Outcome.FAILED
    return Outcome.UNKNOWN
