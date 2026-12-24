"""Pools choose by quota (issue #287): the rule, the config, the allocation and what is shown.

The rule is `quota.rank`, a pure function; its rows are tested with plain numbers. The rest go
through `allocate`, `ccs new --explain`, `ccs usage` and the lifecycle commands that must never
choose again.
"""

import ast
import itertools
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import accounts, cli, core, quota, supervise, usage
from agent_sessions.config import Account, parse_config
from agent_sessions.errors import CcError, ConfigError, NotConfirmedError
from agent_sessions.usage import Window
from tests.conftest import FakeClaude
from tests.test_accounts_core import (
    BG_LINE,
    CONFIG,
    SUB2_DIR,
    agents_on,
    calls_of,
    explain,
    multi,
    reload,
    stopped,
    work,
    write_config,
)
from tests.test_core_new import CONNECTED, FAST, ID, record

__all__ = ["multi", "work"]  # fixtures, from test_accounts_core
runner = CliRunner()
NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 86400.0
QUOTA_CONFIG = CONFIG.replace(
    'accounts = ["sub1", "sub2"]', 'accounts = ["sub1", "sub2"]\nchoose = "quota"'
)


def week(used: float, days: float) -> Window:
    """A weekly window `used` percent used that resets `days` days after NOW."""
    return Window(used, NOW + days * DAY)


def five(used: float, hours: float) -> Window:
    return Window(used, NOW + hours * HOUR)


def order(*candidates: quota.Candidate) -> list[str]:
    return list(quota.rank(candidates, NOW).order)


def cand(
    name: str, seven: Window | None = None, five_hour: Window | None = None, weight: float = 1.0
) -> quota.Candidate:
    return quota.Candidate(name, weight, five_hour, seven)


# --- the rule ---------------------------------------------------------------------------------

# (row, candidates in pool order, expected order). The issue's table: sub2 loses most tomorrow.
RULE = [
    (
        "R1 the one that resets soon, with allowance left, goes before one with more left",
        [cand("sub1", week(40, 6)), cand("sub2", week(70, 1))],
        ["sub2", "sub1"],
    ),
    (
        "R2 pool order does not matter to a clear difference",
        [cand("sub2", week(70, 1)), cand("sub1", week(40, 6))],
        ["sub2", "sub1"],
    ),
    (
        "R3 weekly window only (five-hour unknown for all): the normal case",
        [cand("a", week(10, 6.5)), cand("b", week(10, 3))],
        ["b", "a"],
    ),
    (
        "R4 a passed weekly reset counts as unused: 100% over a fresh week beats 60% in 6 days",
        [cand("a", week(40, 6)), cand("b", Window(99, NOW - 5))],
        ["b", "a"],
    ),
    (
        "R5 ... and loses to 30% left resetting tomorrow",
        [cand("a", week(70, 1)), cand("b", Window(99, NOW - 5))],
        ["a", "b"],
    ),
    (
        "R6 no weekly numbers: after every account that has them, however poor",
        [cand("a"), cand("b", week(95, 6))],
        ["b", "a"],
    ),
    (
        "R7 two unknown accounts keep the pool's order",
        [cand("a"), cand("b"), cand("c", week(50, 3))],
        ["c", "a", "b"],
    ),
    (
        "R8 a reset minutes away is floored: 120 per day, not a blow-up, and still first",
        [cand("a", week(50, 1)), cand("b", week(70, 2 / 1440))],
        ["b", "a"],
    ),
    (
        "R9 a reset one second away gives no division blow-up",
        [cand("a", week(50, 1)), cand("b", week(99.9, 1 / DAY))],
        ["a", "b"],
    ),
    (
        "R10 a weekly window at its reset second is unused",
        [cand("a", week(40, 6)), cand("b", Window(100, NOW))],
        ["b", "a"],
    ),
    (
        "R11 weight: the same 30% left of a plan twice the size is worth double",
        [cand("a", week(40, 6)), cand("b", week(70, 6), weight=2.0)],
        ["a", "b"],  # 10 per day each: close, pool order
    ),
    (
        "R12 weight breaks the tie",
        [cand("a", week(40, 6)), cand("b", week(70, 6), weight=3.0)],
        ["b", "a"],
    ),
    (
        "R13 a tied pair keeps pool order whichever way round",
        [cand("b", week(50, 5)), cand("a", week(50, 5))],
        ["b", "a"],
    ),
    (
        "R14 weekly 100% used and not reset (limit below 100): all zero, pool order",
        [cand("a", week(100, 3)), cand("b", week(100, 2))],
        ["a", "b"],
    ),
]


@pytest.mark.parametrize("case", RULE, ids=[c[0] for c in RULE])
def test_the_rule(case: tuple[str, list[quota.Candidate], list[str]]) -> None:
    row, candidates, expected = case
    assert order(*candidates) == expected, row


def test_the_issue_table_reads_the_way_the_issue_does() -> None:
    ranking = quota.rank([cand("sub1", week(40, 6)), cand("sub2", week(70, 1))], NOW)
    assert ranking.reason_of("sub2").startswith("30% left, resets in 1 day")
    assert ranking.reason_of("sub1").startswith("60% left, resets in 6 days")
    first, second = ranking.reasons
    assert first.per_day == pytest.approx(30.0)
    assert second.per_day == pytest.approx(10.0)


def test_a_missing_five_hour_neither_rules_out_nor_counts_as_free_and_is_said() -> None:
    ranking = quota.rank([cand("a", week(10, 3))], NOW)
    assert ranking.order == ("a",)
    assert "5-hour not known" in ranking.reason_of("a")
    known = quota.rank([cand("a", week(10, 3), five(50, 2))], NOW)
    assert "5-hour not known" not in known.reason_of("a")


def test_five_hour_edges() -> None:
    plenty = cand("a", week(70, 1))  # the best weekly figure by far
    for used, hours, passed_over in [
        (84.9, 2, False),  # 15.1% left
        (85.0, 2, False),  # exactly 15% left is not under 15
        (85.1, 2, True),
        (99, 0.5, False),  # resets in exactly 30 minutes: soon enough
        (99, 0.5 + 1 / HOUR, True),  # a second more
        (99, 0.2, False),
        (100, 4, True),
    ]:
        both = [cand("b", week(10, 6)), cand("a", plenty.seven_day, five(used, hours))]
        got = order(*both)
        assert (got == ["b", "a"]) is passed_over, (used, hours, got)


def test_a_five_hour_window_that_has_reset_counts_for_nothing() -> None:
    old = Window(99, NOW - 60)
    assert order(cand("a", week(70, 1), old), cand("b", week(40, 6))) == ["a", "b"]


def test_when_the_five_hour_rule_leaves_nobody_the_most_left_goes_first_and_it_is_said() -> None:
    ranking = quota.rank(
        [
            cand("a", week(10, 1), five(95, 3)),
            cand("b", week(10, 6), five(90, 3)),
            cand("c", week(10, 2), five(97, 3)),
        ],
        NOW,
    )
    assert ranking.order == ("b", "a", "c")
    assert "every account is nearly at a 5-hour or weekly limit" in ranking.note
    assert "passed over" in ranking.reason_of("a")


def test_an_account_passed_over_for_five_hours_comes_after_one_with_no_numbers() -> None:
    ranking = quota.rank([cand("a", week(10, 1), five(99, 3)), cand("b")], NOW)
    assert ranking.order == ("b", "a")
    assert ranking.note == ""


def test_no_numbers_at_all_is_the_pools_order_with_a_note() -> None:
    ranking = quota.rank([cand("a"), cand("b")], NOW)
    assert (ranking.order, ranking.decided) == (("a", "b"), False)
    assert "pool's order" in ranking.note


def test_a_floor_under_the_days_left_is_named() -> None:
    ranking = quota.rank([cand("a", week(70, 2 / 1440))], NOW)
    assert "counted as 6 h" in ranking.reason_of("a")
    assert ranking.reasons[0].per_day == pytest.approx(30 / quota.MIN_DAYS)


@pytest.mark.parametrize("close", [28.0, 27.0001, 30.0])
def test_close_accounts_keep_pool_order_every_time(close: float) -> None:
    # `top` has 30 per day; `near` is within 10% of it, so the pool's order decides.
    top, near = cand("top", week(70, 1)), cand("near", week(100 - close, 1))
    for _ in range(3):
        assert order(top, near) == ["top", "near"]
        assert order(near, top) == ["near", "top"]


def test_not_close_enough_is_not_pool_order() -> None:
    top, far = cand("top", week(70, 1)), cand("far", week(100 - 26.9, 1))
    assert order(far, top) == ["top", "far"]


def reference(per_day: dict[str, float], pool: list[str]) -> list[str]:
    """The rule written out plainly: repeatedly, the earliest in pool order of those within 10%
    of the best of what is left."""
    left, placed = list(pool), []
    while left:
        best = max(per_day[n] for n in left)
        pick = next(n for n in left if per_day[n] >= best * 0.9)
        placed.append(pick)
        left.remove(pick)
    return placed


def test_close_is_against_the_best_and_not_the_order_of_comparison() -> None:
    # 100, 91 and 82 per day: b is close to a, c is close to b, c is NOT close to a.
    left = {"a": 100.0, "b": 91.0, "c": 82.0}
    for perm in itertools.permutations(left):
        got = order(*(cand(n, week(100 - left[n], 1)) for n in perm))
        first = next(n for n in perm if n in {"a", "b"})  # earliest of those close to the best
        assert got[0] == first, (perm, got)
        assert got == reference(left, list(perm)), (perm, got)
    assert order(cand("c", week(18, 1)), cand("b", week(9, 1)), cand("a", week(0, 1)))[0] == "b"


def test_the_rule_does_not_change_with_the_candidates_other_inputs_repeated() -> None:
    candidates = [
        cand("a", week(30, 4)),
        cand("b", week(55, 2)),
        cand("c", week(80, 1), five(90, 1)),
    ]
    first = quota.rank(candidates, NOW)
    assert all(quota.rank(candidates, NOW) == first for _ in range(5))


# --- the config -------------------------------------------------------------------------------

BASE = "[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = '~/.claude-b'\n"


def test_choose_defaults_to_order_and_quota_is_read() -> None:
    plain = parse_config(BASE + "[pools.p]\naccounts = ['a', 'b']\n").accounts
    assert plain is not None
    assert not plain.chooses_by_quota("p")
    named = parse_config(BASE + "[pools.p]\naccounts = ['a', 'b']\nchoose = 'order'\n").accounts
    assert named is not None
    assert not named.chooses_by_quota("p")
    by_quota = parse_config(
        BASE + "[pools.p]\naccounts = ['a', 'b']\nchoose = 'quota'\n[pools.q]\naccounts = ['a']\n"
    ).accounts
    assert by_quota is not None
    assert by_quota.chooses_by_quota("p")
    assert not by_quota.chooses_by_quota("q")


@pytest.mark.parametrize("value", ["'Quota'", "'weekly'", "''", "1", "true", "['quota']"])
def test_a_wrong_choose_is_a_config_error(value: str) -> None:
    with pytest.raises(ConfigError, match=r'pools\.p\.choose must be "order" or "quota"'):
        parse_config(BASE + f"[pools.p]\naccounts = ['a']\nchoose = {value}\n")


def test_a_pool_still_needs_accounts_and_takes_no_other_key() -> None:
    with pytest.raises(ConfigError, match="takes the keys accounts and choose"):
        parse_config(BASE + "[pools.p]\nchoose = 'quota'\n")
    with pytest.raises(ConfigError, match="takes the keys accounts and choose"):
        parse_config(BASE + "[pools.p]\naccounts = ['a']\nweight = 2\n")


def test_weight_is_one_by_default_and_a_positive_number() -> None:
    found = parse_config(BASE + "[accounts.c]\nconfig_dir = '~/.claude-c'\nweight = 2.5\n").accounts
    assert found is not None
    assert [a.weight for a in found.accounts] == [1.0, 1.0, 2.5]
    assert [type(a.weight) for a in found.accounts] == [float] * 3


@pytest.mark.parametrize("value", ["0", "-1", "'2'", "true", "1001", "nan", "inf"])
def test_a_wrong_weight_is_a_config_error(value: str) -> None:
    with pytest.raises(ConfigError, match=r"accounts\.b\.weight must be a number above 0"):
        parse_config(BASE.replace("'~/.claude-b'\n", f"'~/.claude-b'\nweight = {value}\n"))


# --- allocation: left out exactly as now ------------------------------------------------------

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
choose = "quota"
[pools.o]
accounts = ["a", "b", "c"]
"""
SOON = datetime.fromtimestamp(NOW + HOUR, UTC)
NOW_DT = datetime.fromtimestamp(NOW, UTC)
AVAILABLE = usage.Status(usage.Kind.AVAILABLE)
COOLING = usage.Status(usage.Kind.COOLING, SOON, "5-hour 100%")
CANNOT = usage.Status(usage.Kind.CANNOT_TELL, why="unreadable")


def allocate(
    pool: str,
    statuses: dict[str, usage.Status],
    numbers: Mapping[str, usage.Evidence | None],
    broken: str = "",
) -> tuple[str, list[str]]:
    config = parse_config(THREE)

    def check(account: Account) -> accounts.AuthStatus:
        if account.name in broken:
            msg = f"{account.name}: not logged in"
            raise CcError(msg)
        return accounts.AuthStatus(True, "claude.ai", "", "", "max", "x")

    def status(name: str) -> usage.Status:
        return statuses.get(name, AVAILABLE)

    ranking = accounts.quota_ranking(config, pool, status, numbers.get, NOW_DT)
    got, notes = accounts.allocate(config, pool, check, status, ranking)
    return got.name, notes


def ev(**windows: Window) -> usage.Evidence:
    return usage.Evidence(dict(windows))


NUMBERS = {
    "a": ev(seven_day=week(40, 6)),
    "b": ev(seven_day=week(70, 1)),
    "c": ev(seven_day=week(20, 3)),
}


def test_a_quota_pool_takes_the_best_ranked_usable_account() -> None:
    # per day: a 10, b 30, c 26.7: b is first; c is within 10% of it, but b is earlier in the pool.
    assert allocate("p", {}, NUMBERS)[0] == "b"


def test_the_same_numbers_in_an_order_pool_give_the_first_account_as_now() -> None:
    name, notes = allocate("o", {}, NUMBERS)
    assert (name, notes) == ("a", [])


def test_cooling_and_unreadable_accounts_are_left_out_and_listed_as_before() -> None:
    name, notes = allocate("p", {"b": COOLING}, NUMBERS)
    assert name == "c"
    assert any(n.startswith("pool p: skipped b (cooling until") for n in notes)
    name, notes = allocate("p", {"b": CANNOT}, NUMBERS)
    assert name == "c"
    assert "pool p: skipped b: usage cannot tell (unreadable)" in notes


def test_a_failed_identity_check_goes_on_down_the_ranking() -> None:
    name, notes = allocate("p", {}, NUMBERS, broken="b")
    assert name == "c"
    assert "pool p: skipped b: not logged in" in notes


def test_when_every_usable_account_is_cooling_the_rule_is_as_now() -> None:
    name, notes = allocate("p", {"a": COOLING, "b": COOLING, "c": COOLING}, NUMBERS)
    assert name == "a"
    assert any("every usable account is cooling" in n for n in notes)


def test_numbers_missing_for_all_use_the_pools_order() -> None:
    config = parse_config(THREE)
    ranking = accounts.quota_ranking(config, "p", lambda n: AVAILABLE, lambda n: None, NOW_DT)
    assert ranking is not None
    assert (ranking.order, ranking.decided) == (("a", "b", "c"), False)
    assert allocate("p", {}, {})[0] == "a"


def test_numbers_missing_for_one_rank_it_after_the_others() -> None:
    assert allocate("p", {}, {**NUMBERS, "b": None})[0] == "c"
    assert allocate("p", {}, {"a": None, "b": None, "c": NUMBERS["c"]})[0] == "c"


def test_a_failure_in_the_rule_falls_back_to_the_pools_order_with_a_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: object) -> quota.Ranking:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(quota, "rank", broken)
    config = parse_config(THREE)
    ranking = accounts.quota_ranking(config, "p", lambda n: AVAILABLE, NUMBERS.get, NOW_DT)
    assert ranking is not None
    assert ranking.order == ("a", "b", "c")
    assert "could not rank by quota (RuntimeError)" in ranking.note
    assert allocate("p", {}, NUMBERS)[0] == "a"  # the start still works


def test_a_failure_reading_numbers_falls_back_the_same_way() -> None:
    config = parse_config(THREE)

    def unreadable(_name: str) -> usage.Evidence | None:
        msg = "disk"
        raise OSError(msg)

    ranking = accounts.quota_ranking(config, "p", lambda n: AVAILABLE, unreadable, NOW_DT)
    assert ranking is not None
    assert (ranking.order, ranking.decided) == (("a", "b", "c"), False)


def test_an_account_named_directly_is_never_ranked() -> None:
    config = parse_config(THREE)
    assert accounts.quota_ranking(config, "a", lambda n: AVAILABLE, NUMBERS.get, NOW_DT) is None


# --- through the commands ---------------------------------------------------------------------


def write_week(ctx: core.Context, name: str, used: float, resets_in_days: float) -> None:
    path = usage.evidence_path(ctx.paths.state_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    resets = int((datetime.now(UTC) + timedelta(days=resets_in_days, minutes=5)).timestamp())
    body = {"v": 1, "seven_day": {"used_percentage": used, "resets_at": resets}}
    path.write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture
def quota_ctx(multi: core.Context, home: Path) -> core.Context:
    write_config(home, QUOTA_CONFIG)
    ctx = reload(multi)
    write_week(ctx, "sub1", 40, 6)  # 60% left, resets in 6 days
    write_week(ctx, "sub2", 70, 1)  # 30% left, resets in 1 day
    return ctx


def launches(lines: list[str]) -> str:
    return next(line for line in lines if line.startswith("launches on:"))


def test_explain_says_who_was_chosen_and_why_in_one_line(
    quota_ctx: core.Context, work: Path
) -> None:
    lines = explain(quota_ctx, work, pool="subs")
    assert lines[0].startswith("chosen: subs")
    assert launches(lines) == "launches on: sub2 (30% left, resets in 1 day; 5-hour not known)"
    order = next(line for line in lines if line.startswith("quota order: "))
    assert order.index("sub2 (30% left") < order.index("sub1 (60% left, resets in 6 days")


def test_the_starts_notes_carry_the_reason(quota_ctx: core.Context, work: Path) -> None:
    chosen = core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work)
    assert chosen.account is not None
    assert chosen.account.name == "sub2"
    assert chosen.chosen_by == "pool:subs+cli"  # unchanged form
    assert (
        "pool subs: chose sub2 by quota (30% left, resets in 1 day; 5-hour not known)"
        in chosen.notes
    )


def test_a_default_that_is_the_pool_chooses_by_quota_too(
    quota_ctx: core.Context, work: Path, home: Path
) -> None:
    write_config(home, QUOTA_CONFIG.replace("[accounts]\n", '[accounts]\ndefault = "subs"\n'))
    assert launches(explain(reload(quota_ctx), work)).startswith("launches on: sub2 (")


def test_account_naming_wins_over_the_rule(quota_ctx: core.Context, work: Path) -> None:
    chosen = core.choose_account(quota_ctx, core.NewRequest(account="sub1"), work)
    assert chosen.account is not None
    assert chosen.account.name == "sub1"
    assert not any("by quota" in n for n in chosen.notes)


def test_an_order_pool_is_untouched_by_numbers(
    quota_ctx: core.Context, work: Path, home: Path
) -> None:
    write_config(home, CONFIG)
    lines = explain(reload(quota_ctx), work, pool="subs")
    assert launches(lines) == "launches on: sub1"
    assert not any("quota" in line for line in lines)


def test_ccs_claude_keeps_the_pools_first_account(quota_ctx: core.Context, work: Path) -> None:
    chosen = core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work, by_usage=False)
    assert chosen.account is not None
    assert chosen.account.name == "sub1"
    assert not any("quota" in n for n in chosen.notes)


def test_several_starts_in_a_row_go_to_the_same_account_until_the_numbers_change(
    quota_ctx: core.Context, work: Path
) -> None:
    names = [
        core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work).account for _ in range(3)
    ]
    assert [a.name for a in names if a] == ["sub2"] * 3
    write_week(quota_ctx, "sub2", 99, 1)  # now 1% left: 1 per day against sub1's 10
    changed = core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work).account
    assert changed is not None
    assert changed.name == "sub1"


def test_usage_shows_the_order_and_a_reason_for_a_quota_pool(
    quota_ctx: core.Context, work: Path
) -> None:
    result = runner.invoke(cli.app, ["usage"])
    assert result.exit_code == 0, result.output
    assert "pool subs chooses by quota; a new session tries, in this order:" in result.stdout
    assert "  1. sub2: 30% left, resets in 1 day; 5-hour not known" in result.stdout
    assert "  2. sub1: 60% left, resets in 6 days; 5-hour not known" in result.stdout


def test_usage_json_only_gains_fields(quota_ctx: core.Context, home: Path) -> None:
    now = datetime.now(UTC)
    before = [row.as_dict() for row in usage.report(*usage.load(home), now)]
    result = runner.invoke(cli.app, ["usage", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    for old, new in zip(before, rows, strict=True):
        extra = new.pop("quota")
        assert {k: v for k, v in new.items() if k != "updated"} == {
            k: v for k, v in old.items() if k != "updated"
        }
        assert extra[0]["pool"] == "subs"
    by_name = {row["account"]: row for row in json.loads(result.stdout)}
    assert [(q["rank"], round(q["per_day"])) for q in by_name["sub2"]["quota"]] == [(1, 30)]
    assert [(q["rank"], round(q["per_day"])) for q in by_name["sub1"]["quota"]] == [(2, 10)]


def test_usage_says_nothing_extra_without_a_quota_pool(multi: core.Context, home: Path) -> None:
    result = runner.invoke(cli.app, ["usage"])
    assert "chooses by quota" not in result.stdout
    rows = json.loads(runner.invoke(cli.app, ["usage", "--json"]).stdout)
    assert all(row["quota"] == [] for row in rows)


def test_usage_lists_an_account_a_start_would_skip(quota_ctx: core.Context) -> None:
    path = usage.evidence_path(quota_ctx.paths.state_dir, "sub1")
    path.write_text("{broken", encoding="utf-8")
    out = runner.invoke(cli.app, ["usage"]).stdout
    assert "  1. sub2: 30% left" in out
    assert "  -  sub1: left out, cannot tell" in out


# --- only new conversations choose ------------------------------------------------------------


def forbid_choosing(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> object:
        msg = "an existing session must never choose an account"
        raise AssertionError(msg)

    monkeypatch.setattr(core, "choose_account", refuse)
    monkeypatch.setattr(accounts, "quota_ranking", refuse)
    monkeypatch.setattr(quota, "rank", refuse)


def test_resume_keeps_the_sessions_account(
    quota_ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    write_week(quota_ctx, "sub2", 99, 6)  # sub1 is now the better account; the session is on sub2
    (home / SUB2_DIR / ".claude.json").write_text(
        json.dumps({"projects": {str(tmp_path.resolve()): {"hasTrustDialogAccepted": True}}})
    )
    agents_on(fake_claude, [record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake_claude.logs(ID, "idle\n")
    folder = fake_claude.root / "accounts" / SUB2_DIR
    (folder / "agents_all.before.json").write_text(json.dumps([stopped(tmp_path)]))
    forbid_choosing(monkeypatch)
    result = core.resume_session(quota_ctx, "t1", detach=True, pacing=FAST)
    assert result.account == "sub2"
    assert fake_claude.bg_call()["config_dir"] == str(home / SUB2_DIR)


def test_restart_and_heal_keep_the_sessions_account(
    quota_ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_week(quota_ctx, "sub2", 99, 6)
    agents_on(fake_claude, [record("t1")], include_all=False)
    monkeypatch.setattr(core, "attached_clients", lambda _s: [])
    forbid_choosing(monkeypatch)
    core.restart_session(quota_ctx, "t1", force=True)
    with pytest.raises(NotConfirmedError):  # the fake gives no heartbeat; the respawn was done
        core.heal_session(quota_ctx, "t1", wait=0.0, pacing=FAST)
    configs = {c["config_dir"] for c in calls_of(fake_claude, ["respawn"])}
    assert configs == {str(home / SUB2_DIR)}


def test_the_supervisor_keeps_the_entry_account(
    quota_ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config(
        home,
        QUOTA_CONFIG + f"[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'sub2'\n"
        f"restart = 'fresh'\ndir = '{tmp_path}'\n",
    )
    ctx = reload(quota_ctx)
    write_week(ctx, "sub2", 99, 6)
    agents_on(fake_claude, [record("t1")], include_all=False)
    session = core.read_sessions(ctx, include_all=False)[0]
    forbid_choosing(monkeypatch)
    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST)
    sup._respawn(sup.memory("k"), session, 0.0)
    assert {c["config_dir"] for c in calls_of(fake_claude, ["respawn"])} == {str(home / SUB2_DIR)}


def callers_of(*targets: str) -> set[str]:
    """`file:function` of every function in the package that calls one of `targets` by name."""
    found: set[str] = set()
    for path in Path(cli.__file__).parent.rglob("*.py"):
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                    if name in targets:
                        found.add(f"{path.name}:{fn.name}")
    return found


def test_only_new_and_explain_and_ccs_claude_ever_choose() -> None:
    """Move, resume, restart, heal and the supervisor have no path to choosing an account.

    Each step down the chain is listed with its allowed callers, so a new caller fails here.
    """
    assert callers_of("choose_account", "quota_ranking") == {
        "core.py:_plan_new",  # `ccs new` and the crew's spawn: new conversations
        "core.py:explain_new",
        "core.py:passthrough_command",  # `ccs claude`, with no usage (by_usage=False)
        "core.py:choose_account",
        "accounts.py:quota_orders",  # `ccs usage`, which only reads
    }
    assert callers_of("_plan_new") == {"core.py:new_session", "core.py:new_session_held"}
    assert callers_of("new_session") == {  # a new conversation only
        "cli.py:_start_picked",
        "cli.py:new",
        "mcp_server.py:new_session",
    }
    assert callers_of("new_session_held") == {  # held starts: the crew's spawn, and the
        "core.py:_crew_spawn",  # restart paths, which name the account they already have
        "core.py:_restart_pane",
        "core.py:restart_session",
        "supervise.py:_fresh",
    }
    assert callers_of("allocate") == {"core.py:choose_account"}


# --- review follow-ups --------------------------------------------------------------------------


def test_every_account_cooling_is_not_called_no_numbers() -> None:
    ranking = quota.rank([], NOW)
    assert "no usage numbers" not in ranking.note
    config = parse_config(THREE)
    ranked = accounts.quota_ranking(config, "p", lambda n: COOLING, NUMBERS.get, NOW_DT)
    assert ranked is not None
    assert ranked.order == ()
    assert (
        ranked.note
        == "every usable account is cooling: a start takes the one whose cooling ends first"
    )


@pytest.mark.parametrize(
    ("used", "hours", "passed_over"),
    [
        (94.9, 1, False),  # 5.1% left
        (95.0, 1, False),  # exactly 5% left is not under 5
        (95.1, 1, True),
        (99, 0.5, False),  # resets in exactly 30 minutes
        (99, 0.5 + 1 / HOUR, True),
        (99.9, 24 * 3, True),
    ],
)
def test_weekly_floor_edges(used: float, hours: float, passed_over: bool) -> None:
    low = cand("a", Window(used, NOW + hours * HOUR))
    assert quota.rank([low], NOW).reasons[0].tight is passed_over
    if passed_over:  # to the back, whatever it would score per day
        assert order(low, cand("b", week(50, 6))) == ["b", "a"]


def test_three_percent_left_resetting_in_an_hour_does_not_beat_sixty_percent_in_six_days() -> None:
    ranking = quota.rank([cand("a", week(97, 1 / 24)), cand("b", week(40, 6))], NOW)
    assert ranking.order == ("b", "a")
    assert (
        ranking.reason_of("a") == "weekly window nearly used (3% left, resets in 1 h), passed over"
    )


def test_both_accounts_under_five_percent_the_most_left_goes_first_and_it_is_said() -> None:
    ranking = quota.rank([cand("a", week(97, 2)), cand("b", week(96, 2))], NOW)
    assert ranking.order == ("b", "a")
    assert "every account is nearly at a 5-hour or weekly limit" in ranking.note


def test_a_nearly_used_weekly_window_and_five_hour_window_are_both_said() -> None:
    ranking = quota.rank([cand("a", week(97, 2), five(90, 3))], NOW)
    assert "5-hour window nearly used (10% left" in ranking.reason_of("a")
    assert "weekly window nearly used (3% left" in ranking.reason_of("a")


def test_all_cooling_through_the_commands(quota_ctx: core.Context, work: Path) -> None:
    write_week(quota_ctx, "sub1", 100, 2)
    write_week(quota_ctx, "sub2", 100, 1)
    out = runner.invoke(cli.app, ["usage"]).stdout
    assert "no usage numbers" not in out
    assert "a start would use sub2 (cooling until" in out
    chosen = core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work)
    assert any("every usable account is cooling; using sub2" in n for n in chosen.notes)
    assert not any("no usage numbers" in n for n in chosen.notes)


def test_a_note_for_an_account_that_was_passed_over_says_what_happened(
    quota_ctx: core.Context, work: Path
) -> None:
    write_week(quota_ctx, "sub1", 97, 2)  # 3% left
    write_week(quota_ctx, "sub2", 96, 2)  # 4% left
    chosen = core.choose_account(quota_ctx, core.NewRequest(pool="subs"), work)
    assert chosen.account is not None
    assert chosen.account.name == "sub2"
    assert (
        "pool subs: chose sub2: no better account could be used; "
        "its weekly window nearly used (4% left, resets in 2 days)"
    ) in chosen.notes
    assert not any("by quota" in n and "passed over" in n for n in chosen.notes)


def test_explain_for_a_passed_over_account_says_what_the_start_says(
    quota_ctx: core.Context, work: Path
) -> None:
    write_week(quota_ctx, "sub1", 97, 2)  # 3% left
    write_week(quota_ctx, "sub2", 96, 2)  # 4% left
    lines = explain(quota_ctx, work, pool="subs")
    assert launches(lines) == (
        "launches on: sub2 (no better account could be used; "
        "its weekly window nearly used (4% left, resets in 2 days))"
    )
