"""Pools choose by usage (issue #240, second part).

The case table is in the pull request; each id below is a row. These rows give `allocate` a pool
and, for each account, a usage state and whether its identity check passes. The integration rows
(I1..I9: `ccs new --explain`, `ccs list`, `ccs account ls`) are at the end of test_accounts_core.py.
"""

from datetime import UTC, datetime, timedelta

import pytest

from agent_sessions import accounts, usage
from agent_sessions.config import Account, parse_config
from agent_sessions.errors import CcError

NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
SOON = NOW + timedelta(hours=1)
LATER = NOW + timedelta(hours=3)
THREE = """
[accounts]
[accounts.a]
config_dir = ""
[accounts.b]
config_dir = "~/.claude-b"
[accounts.c]
config_dir = "~/.claude-c"
[pools.p]
accounts = ["a", "b", "c"]
[pools.q]
accounts = ["c", "b", "a"]
"""
STATES = {
    "A": usage.Status(usage.Kind.AVAILABLE, why="5-hour 10%"),
    "U": usage.Status(usage.Kind.UNKNOWN),
    "T": usage.Status(usage.Kind.CANNOT_TELL, why="unreadable; `ccs usage clear x` removes it"),
    "S": usage.Status(usage.Kind.COOLING, SOON, "5-hour 100%"),  # cooling, ends soon
    "L": usage.Status(usage.Kind.COOLING, LATER, "7-day 100%"),  # cooling, ends later
}


def run(
    pool: str, states: str, broken: str = "", target: str | None = None
) -> tuple[str, list[str]]:
    """`allocate` on pool `pool` with account a, b, c in the states of the letters of `states`."""
    config = parse_config(THREE)
    by_name: dict[str, str] = dict(zip("abc", states, strict=False))

    def check(account: Account) -> accounts.AuthStatus:
        if account.name in broken:
            msg = f"{account.name}: not logged in"
            raise CcError(msg)
        return accounts.AuthStatus(True, "claude.ai", "", "", "max", "x")

    account, notes = accounts.allocate(
        config, target or pool, check, lambda name: STATES[by_name[name]]
    )
    return account.name, notes


# (row, pool, states of a b c, identity failures, expected account, a note that must appear)
PICKS = [
    ("P1 available first", "p", "AAA", "", "a", None),
    ("P2 unknown first", "p", "UAA", "", "a", None),
    ("P3 cooling then available", "p", "SAA", "", "b", "skipped a (cooling until"),
    ("P4 cooling then unknown", "p", "SUA", "", "b", "skipped a (cooling until"),
    ("P5 cannot tell then available", "p", "TAA", "", "b", "skipped a: usage cannot tell"),
    ("P6 cannot tell, cooling, unknown", "p", "TSU", "", "c", "skipped b (cooling until"),
    (
        "P7 all cooling: the earlier end wins",
        "p",
        "LSL",
        "",
        "b",
        "every usable account is cooling",
    ),
    ("P8 all cooling, first ends first", "p", "SLL", "", "a", "every usable account is cooling"),
    ("P9 all cooling, a tie: pool order", "p", "SSS", "", "a", "using a, cooling until"),
    (
        "P10 cooling and cannot tell: the cooling one",
        "p",
        "TST",
        "",
        "b",
        "skipped a: usage cannot tell",
    ),
    ("P11 identity fails first", "p", "AAA", "a", "b", "a: not logged in"),
    (
        "P12 identity fails, the rest cooling",
        "p",
        "ASL",
        "a",
        "b",
        "every usable account is cooling",
    ),
    ("P13 cooling account fails identity, next used", "p", "LSL", "b", "a", "a, cooling until"),
    ("P14 the pool's order counts", "q", "AAA", "", "c", None),
    ("P15 the pool's order counts when cooling", "q", "UUS", "", "b", "skipped c (cooling until"),
]


@pytest.mark.parametrize("case", PICKS, ids=[c[0] for c in PICKS])
def test_a_pool_picks(case: tuple[str, str, str, str, str, str | None]) -> None:
    row, pool, states, broken, expected, note = case
    name, notes = run(pool, states, broken)
    assert name == expected, row
    if note is None:
        assert notes == [], row
    else:
        assert any(note in line for line in notes), (row, notes)


ORDERS = ["SUA", "SAU", "USA", "UAS", "ASU", "AUS"]


@pytest.mark.parametrize("pool", ["p", "q"])
@pytest.mark.parametrize("states", ORDERS)
def test_one_cooling_one_unknown_one_available_in_every_order(pool: str, states: str) -> None:
    """The first usable account in the pool's order wins; cooling ones before it are named."""
    order = "abc" if pool == "p" else "cba"
    by_name = dict(zip("abc", states, strict=True))
    first = next(name for name in order if by_name[name] != "S")
    name, notes = run(pool, states)
    assert name == first
    cooling_before = [n for n in order[: order.index(first)] if by_name[n] == "S"]
    assert len(notes) == len(cooling_before)
    assert all(any(f"skipped {n} (cooling until" in line for line in notes) for n in cooling_before)


REFUSALS = [
    ("R1 nothing can be told", "p", "TTT", "", ["a: usage cannot tell", "b: usage cannot tell"]),
    ("R2 identity fails everywhere", "p", "AAA", "abc", ["a: not logged in", "c: not logged in"]),
    ("R3 cooling accounts all fail identity", "p", "SLS", "abc", ["a: not logged in"]),
    ("R4 cannot tell and a failed identity", "p", "TAT", "b", ["a: usage cannot tell", "b: not"]),
]


@pytest.mark.parametrize("case", REFUSALS, ids=[c[0] for c in REFUSALS])
def test_a_pool_that_cannot_be_used_refuses_and_gives_every_reason(
    case: tuple[str, str, str, str, list[str]],
) -> None:
    row, pool, states, broken, reasons = case
    with pytest.raises(CcError, match="no account of pool p can launch") as error:
        run(pool, states, broken)
    assert all(reason in str(error.value) for reason in reasons), row


def test_p16_the_cooling_note_says_the_time_and_why() -> None:
    _, notes = run("p", "LSL")
    assert any(f"{usage.Status(usage.Kind.COOLING, SOON, '5-hour 100%')}" in line for line in notes)


NAMED = [
    ("N1 available", "AAA", "", None),
    ("N2 unknown", "UAA", "", None),
    ("N3 cooling: used, one note", "SAA", "", "a is cooling until"),
    ("N4 cannot tell: used, no cooling note", "TAA", "", None),
]


@pytest.mark.parametrize("case", NAMED, ids=[c[0] for c in NAMED])
def test_an_account_named_directly_is_always_used(case: tuple[str, str, str, str | None]) -> None:
    row, states, broken, note = case
    name, notes = run("p", states, broken, target="a")
    assert name == "a", row
    assert len(notes) == (note is not None), (row, notes)
    assert note is None or note in notes[0]


def test_n5_a_named_account_that_fails_its_identity_check_is_refused() -> None:
    with pytest.raises(CcError, match="a: not logged in"):
        run("p", "AAA", "a", target="a")
