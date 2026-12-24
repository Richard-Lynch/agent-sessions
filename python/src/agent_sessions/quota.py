"""Which account of a pool `choose = "quota"` takes next (issue #287).

One pure function, `rank`: each account's numbers, weight, pool order and the time in; the order a
new session would try them, with a short reason each, out. No files, no clock, no config.

The rule, for the accounts a pool has already left out nothing from (cooling, signed-out and
unreadable ones never get here):

1. An account whose five-hour window is nearly used (under `FIVE_HOUR_MIN_LEFT` percent left, and
   not resetting within `FIVE_HOUR_SOON`), or whose weekly window is (under `WEEKLY_MIN_LEFT`,
   not resetting within `WEEKLY_SOON`), goes to the back, the one with most left first. An
   unknown or expired window neither counts against an account nor for it.
2. The rest are ranked by weekly allowance per day until the weekly reset: percent left times the
   account's weight, over the days left, never fewer than `MIN_DAYS` (so a reset minutes away
   cannot blow the figure up). A weekly window whose reset has passed counts as unused: 100% left
   over a fresh `WEEK_DAYS`. An account with no weekly numbers comes after all that have them.
3. "Close" is measured against the best of those still to be placed: an account within `CLOSE` of
   the best allowance per day is as good as the best, and the earliest of those in pool order goes
   first. The best is a maximum, so the result does not depend on the order accounts are compared.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from agent_sessions.usage import Window

FIVE_HOUR_MIN_LEFT = 15.0  # percent left under which a session would soon stop
FIVE_HOUR_SOON = 30 * 60.0  # unless the window resets within this many seconds
WEEKLY_MIN_LEFT = 5.0  # percent of the week left under which a session would stop almost at once
WEEKLY_SOON = 30 * 60.0  # unless the weekly window resets within this many seconds
CLOSE = 0.10  # within this share of the best allowance per day counts as the same
MIN_DAYS = 0.25  # the floor under the days left: 6 hours
WEEK_DAYS = 7.0
DAY = 86400.0
HOUR = 3600.0


@dataclass(frozen=True)
class Candidate:
    name: str
    weight: float = 1.0
    five_hour: Window | None = None
    seven_day: Window | None = None


@dataclass(frozen=True)
class Reason:
    account: str
    text: str  # one line a person understands
    per_day: float | None  # weighted weekly percent left per day; None when not known
    tight: bool = False  # a window (five-hour or weekly) is nearly used: passed over


@dataclass(frozen=True)
class Ranking:
    order: tuple[str, ...]  # the order a new session tries the accounts
    reasons: tuple[Reason, ...]  # in `order`
    decided: bool  # False: no numbers to go by, `order` is the pool's
    note: str = ""  # said once for the whole pool, "" when there is nothing to add

    def reason_of(self, name: str) -> str:
        return next((r.text for r in self.reasons if r.account == name), "")

    def is_passed_over(self, name: str) -> bool:
        return any(r.account == name and r.tight for r in self.reasons)


def _span(seconds: float) -> str:
    if seconds < HOUR:
        return f"{max(1, round(seconds / 60))} min"
    if seconds < DAY:
        return f"{round(seconds / HOUR)} h"
    days = round(seconds / DAY)
    return f"{days} day" if days == 1 else f"{days} days"


def _pct(value: float) -> str:
    return f"{round(value, 1):g}%"


@dataclass(frozen=True)
class _Weekly:
    per_day: float
    text: str


def _weekly(candidate: Candidate, now: float) -> _Weekly | None:
    window = candidate.seven_day
    if window is None:
        return None
    weight = f" (weight {candidate.weight:g})" if candidate.weight != 1 else ""
    if window.resets_at <= now:
        left, days = 100.0, WEEK_DAYS
        text = f"weekly window has reset, counts as unused{weight}"
    else:
        left = max(0.0, 100.0 - window.percent)
        remaining = (window.resets_at - now) / DAY
        days = max(remaining, MIN_DAYS)
        floor = f", counted as {_span(MIN_DAYS * DAY)}" if remaining < MIN_DAYS else ""
        text = f"{_pct(left)} left{weight}, resets in {_span(window.resets_at - now)}{floor}"
    return _Weekly(left * candidate.weight / days, text)


def _five_hour_left(candidate: Candidate, now: float) -> float | None:
    """Percent left of a five-hour window still running; None when unknown or already reset."""
    window = candidate.five_hour
    if window is None or window.resets_at <= now:
        return None
    return max(0.0, 100.0 - window.percent)


def _weekly_left(candidate: Candidate, now: float) -> float | None:
    window = candidate.seven_day
    if window is None or window.resets_at <= now:
        return None
    return max(0.0, 100.0 - window.percent)


def _why_tight(candidate: Candidate, now: float) -> list[tuple[float, str]]:
    """(percent left, wording) for each window of `candidate` that is nearly used."""
    found: list[tuple[float, str]] = []
    for label, window, left, minimum, soon in (
        (
            "5-hour",
            candidate.five_hour,
            _five_hour_left(candidate, now),
            FIVE_HOUR_MIN_LEFT,
            FIVE_HOUR_SOON,
        ),
        ("weekly", candidate.seven_day, _weekly_left(candidate, now), WEEKLY_MIN_LEFT, WEEKLY_SOON),
    ):
        if (
            window is not None
            and left is not None
            and left < minimum
            and window.resets_at - now > soon
        ):
            found.append(
                (
                    left,
                    (
                        f"{label} window nearly used ({_pct(left)} left, "
                        f"resets in {_span(window.resets_at - now)})"
                    ),
                )
            )
    return found


def _tight(candidate: Candidate, now: float) -> bool:
    return bool(_why_tight(candidate, now))


def _unknown_five_hour(candidate: Candidate) -> str:
    return "; 5-hour not known" if candidate.five_hour is None else ""


def rank(candidates: Sequence[Candidate], now: float) -> Ranking:
    """The order a new session would try `candidates` (given in pool order), and why.

    `now` is epoch seconds. Never raises for valid numbers; an empty `candidates` gives an empty
    ranking.
    """
    pool_order = tuple(c.name for c in candidates)
    if not candidates:
        return Ranking((), (), decided=False, note="no account can be ranked")
    if not any(c.five_hour or c.seven_day for c in candidates):
        reasons = tuple(Reason(c.name, "no usage numbers yet", None) for c in candidates)
        return Ranking(
            pool_order, reasons, decided=False, note="no usage numbers yet: using the pool's order"
        )
    tight = [c for c in candidates if _tight(c, now)]
    open_ = [c for c in candidates if not _tight(c, now)]
    figures = {c.name: f for c in open_ if (f := _weekly(c, now)) is not None}
    unknown = [c for c in open_ if c.name not in figures]

    placed: list[Reason] = []
    left = [c.name for c in open_ if c.name in figures]
    five = {c.name: c for c in candidates}
    while left:
        best = max(figures[n].per_day for n in left)
        best_name = next(n for n in left if figures[n].per_day == best)
        pick = next(n for n in left if figures[n].per_day >= best * (1 - CLOSE))
        text = figures[pick].text + _unknown_five_hour(five[pick])
        if figures[pick].per_day < best:
            text += f"; within {CLOSE:.0%} of {best_name}, so pool order decides"
        placed.append(Reason(pick, text, figures[pick].per_day))
        left.remove(pick)
    for c in unknown:
        left_now = _five_hour_left(c, now)
        text = "no weekly numbers, ranked after those with numbers"
        if left_now is not None:
            text += f" ({_pct(left_now)} of the 5-hour window left)"
        placed.append(Reason(c.name, text, None))

    def least_left(c: Candidate) -> float:
        return min(left for left, _ in _why_tight(c, now))

    for c in sorted(tight, key=lambda c: -least_left(c)):  # stable: pool order on ties
        wording = " and ".join(text for _, text in _why_tight(c, now))
        placed.append(Reason(c.name, f"{wording}, passed over", None, tight=True))
    note = (
        ""
        if open_
        else "every account is nearly at a 5-hour or weekly limit: taking the one with most left"
    )
    return Ranking(tuple(r.account for r in placed), tuple(placed), decided=True, note=note)
