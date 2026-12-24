"""Usage evidence (issue #240, specification #14 section 8).

Every row of the case tables in the pull request has a test here, named by its row:
A1..A21 (what is stored x what arrives), M1..M6 and C1..C4 (the owner's commands), S1..S17 (what is
stored x what is shown), P1..P5 (privacy, files and cost). `NOW` is a fixed moment; nothing here
depends on the clock or on the order tests run in.
"""

import fcntl
import itertools
import json
import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from agent_sessions import cli, usage
from agent_sessions.claude.process import ambient_env
from agent_sessions.config import Config, load_config, parse_config
from agent_sessions.errors import CcError, ConfigError

NOW = 1_800_000_000
HOUR = 3600
at = datetime.fromtimestamp(NOW, UTC)
two = """
[accounts]
[accounts.sub1]
config_dir = ""
[accounts.sub2]
config_dir = "~/.claude-sub2"
"""
runner = CliRunner()
INPUTS = itertools.count()


def limits(
    five: tuple[object, object] | None = None,
    seven: tuple[object, object] | None = None,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    """A statusline JSON: each window is (used_percentage, resets_at); the rest is private.

    `extra` is put into `rate_limits` as it is (an odd window, a window of another kind).
    """
    body: dict[str, object] = {}
    for key, pair in (("five_hour", five), ("seven_day", seven)):
        if pair is not None:
            body[key] = {"used_percentage": pair[0], "resets_at": pair[1]}
    return {"cwd": "/private/place", "session_id": "SECRET-ID", "rate_limits": body | (extra or {})}


def state(home: Path) -> Path:
    return home / ".local/state/cc"


def stored(home: Path, name: str = "default") -> dict[str, object] | None:
    path = usage.evidence_path(state(home), name)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def feed(
    home: Path,
    payload: object,
    folder: str | None = None,
    tmp: Path | None = None,
    now: float = NOW,
) -> None:
    """One statusline call, in this process, on a file standing in for stdin."""
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    source = (tmp or home.parent) / f"stdin-{next(INPUTS)}"
    source.write_bytes(data)
    fd = os.open(source, os.O_RDONLY)
    try:
        usage.ingest_quietly(fd, home, folder, now)
    finally:
        os.close(fd)


def write(home: Path, name: str, body: object) -> Path:
    path = usage.evidence_path(state(home), name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return path


def doc(
    five: tuple[float, float] | None = None,
    seven: tuple[float, float] | None = None,
    mark: tuple[float, float] | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {"v": 1}
    for key, pair in (("five_hour", five), ("seven_day", seven)):
        if pair is not None:
            body[key] = {"used_percentage": pair[0], "resets_at": pair[1]}
    if mark is not None:
        body["mark"] = {"marked_at": mark[0], "until": mark[1]}
    return body


def shown(home: Path, name: str = "default", limit: float = 100.0, now: int = NOW) -> usage.Status:
    return usage.status(state(home), name, limit=limit, now=datetime.fromtimestamp(now, UTC))


# --- A: what is stored x what arrives -----------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "before", "arrives", "after"),
    [
        ("A1 nothing stored", None, (40.0, NOW + HOUR), (40.0, NOW + HOUR)),
        (
            "A2 later reset replaces, even lower",
            (90.0, NOW + HOUR),
            (3.0, NOW + 2 * HOUR),
            (3.0, NOW + 2 * HOUR),
        ),
        (
            "A3 earlier reset is late: ignored",
            (3.0, NOW + 2 * HOUR),
            (90.0, NOW + HOUR),
            (3.0, NOW + 2 * HOUR),
        ),
        (
            "A4 same reset, higher percent",
            (40.0, NOW + HOUR),
            (41.0, NOW + HOUR),
            (41.0, NOW + HOUR),
        ),
        (
            "A5 same reset, lower percent: late",
            (41.0, NOW + HOUR),
            (40.0, NOW + HOUR),
            (41.0, NOW + HOUR),
        ),
        ("A6 the same twice", (41.0, NOW + HOUR), (41.0, NOW + HOUR), (41.0, NOW + HOUR)),
        ("A9 above 100 counts as 100", None, (250.0, NOW + HOUR), (100.0, NOW + HOUR)),
    ],
)
def test_a_window_arriving_against_a_window_stored(
    home: Path,
    row: str,
    before: tuple[float, int] | None,
    arrives: tuple[float, int],
    after: tuple[float, int],
) -> None:
    if before:
        write(home, "default", doc(five=before))
    feed(home, limits(five=arrives))
    assert stored(home) == doc(five=after), row


def test_a7_a_missing_window_or_missing_rate_limits_never_clears(home: Path) -> None:
    write(
        home,
        "default",
        doc(five=(40.0, NOW + HOUR), seven=(7.0, NOW + 5 * HOUR), mark=(NOW, NOW + HOUR)),
    )
    before = (usage.evidence_path(state(home), "default")).read_text(encoding="utf-8")
    for payload in ({"rate_limits": {}}, {"cwd": "/x"}, {"rate_limits": {"five_hour": None}}, {}):
        feed(home, payload)
    assert usage.evidence_path(state(home), "default").read_text(encoding="utf-8") == before


BAD_WINDOWS = [
    None,
    "x",
    [],
    {},
    {"used_percentage": 5},
    {"resets_at": NOW + HOUR},
    {"used_percentage": "5", "resets_at": NOW + HOUR},
    {"used_percentage": 5, "resets_at": str(NOW + HOUR)},
    {"used_percentage": True, "resets_at": NOW + HOUR},
    {"used_percentage": 5, "resets_at": True},
    {"used_percentage": float("nan"), "resets_at": NOW + HOUR},
    {"used_percentage": float("inf"), "resets_at": NOW + HOUR},
    {"used_percentage": 5, "resets_at": float("inf")},
    {"used_percentage": -1, "resets_at": NOW + HOUR},
    {"used_percentage": 5000, "resets_at": NOW + HOUR},
    {"used_percentage": 5, "resets_at": 0},
    {"used_percentage": 5, "resets_at": -NOW},
    {"used_percentage": 5, "resets_at": NOW + 400 * 24 * HOUR},
    {"used_percentage": 5, "resets_at": 253_402_300_000},
    {"used_percentage": 10**30, "resets_at": NOW + HOUR},
    {"used_percentage": [5], "resets_at": {"a": 1}},
]


@pytest.mark.parametrize("bad", BAD_WINDOWS, ids=range(len(BAD_WINDOWS)))
def test_a8_an_odd_window_is_ignored_and_the_other_still_counts(home: Path, bad: object) -> None:
    feed(home, limits(seven=(12.5, NOW + 3 * HOUR), extra={"five_hour": bad}))
    assert stored(home) == doc(seven=(12.5, NOW + 3 * HOUR))  # A10: the windows are independent


def test_a8_only_odd_windows_store_nothing_at_all(home: Path) -> None:
    feed(home, {"rate_limits": {"five_hour": {"used_percentage": -3, "resets_at": 5}}})
    assert not state(home).exists()


BAD_INPUTS = [
    b"",
    b"   ",
    b"{",
    b'{"rate_limits": {"five_hour": {"used_percentage": 5, ',
    b"[]",
    b"null",
    b"123",
    b'"text"',
    b"\xff\xfe\x00not utf8",
    b"[" * 200_000,
    b'{"a":' * 200_000,
    b'{"rate_limits": {"five_hour": {"used_percentage": 1' + b"0" * 6000 + b', "resets_at": 1}}}',
]


@pytest.mark.parametrize("raw", BAD_INPUTS, ids=range(len(BAD_INPUTS)))
def test_a11_input_that_is_not_a_statusline_json_changes_nothing(home: Path, raw: bytes) -> None:
    feed(home, raw)
    assert not state(home).exists()


def test_a11_an_input_over_the_limit_changes_nothing_even_if_its_start_is_valid(home: Path) -> None:
    body = json.dumps(limits(five=(40.0, NOW + HOUR))).encode()
    feed(home, body + b" " * (usage.MAX_INPUT + 10))
    assert not state(home).exists()
    feed(home, body)
    assert stored(home) == doc(five=(40.0, NOW + HOUR))


def test_a11_an_input_that_never_ends_is_given_up_on(home: Path) -> None:
    read, write_end = os.pipe()
    try:
        os.write(write_end, b'{"rate_limits": ')
        started = time.monotonic()
        assert usage.read_input(read, wait=0.2) is None
        assert time.monotonic() - started < 2
    finally:
        os.close(read)
        os.close(write_end)


def test_a12_nothing_else_of_the_input_is_stored(home: Path, tmp_path: Path) -> None:
    spend = {"used_percentage": 99, "resets_at": NOW + HOUR, "used_usd": 1}
    five = {"used_percentage": 40.0, "resets_at": NOW + HOUR, "note": "SECRET-NOTE"}
    payload = limits(extra={"five_hour": five, "spend_limit": spend})
    feed(home, payload, tmp=tmp_path)
    path = usage.evidence_path(state(home), "default")
    text = path.read_text(encoding="utf-8")
    assert stored(home) == doc(five=(40.0, NOW + HOUR))
    assert not any(word in text for word in ("SECRET", "private", "spend", "cwd", "usd"))
    assert sorted(p.name for p in path.parent.iterdir()) == [".default.lock", "default.json"]


def test_a13_a_stored_file_that_cannot_be_read_is_left_alone(home: Path) -> None:
    for junk in ("{not json", json.dumps({"v": 2}), json.dumps({**doc(), "extra": 1}), "[]", ""):
        path = write(home, "default", junk)
        feed(home, limits(five=(40.0, NOW + HOUR)))
        assert path.read_text(encoding="utf-8") == junk


def test_a13_a_pipe_in_the_place_of_the_file_cannot_hang_anything(home: Path) -> None:
    path = usage.evidence_path(state(home), "default")
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert stat.S_ISFIFO(path.lstat().st_mode)
    assert shown(home).kind is usage.Kind.CANNOT_TELL


def test_a14_a_sample_leaves_the_owners_mark_alone(home: Path) -> None:
    write(home, "default", doc(mark=(NOW, NOW + 4 * HOUR)))
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert stored(home) == doc(five=(40.0, NOW + HOUR), mark=(NOW, NOW + 4 * HOUR))


def test_a15_a_lock_it_cannot_get_quickly_means_it_gives_up(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = usage.evidence_path(state(home), "default")
    path.parent.mkdir(parents=True)
    holder = os.open(path.parent / ".default.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        monkeypatch.setattr(usage, "LOCK_WAIT", 0.1)
        started = time.monotonic()
        feed(home, limits(five=(40.0, NOW + HOUR)))
        assert time.monotonic() - started < 2
        assert not path.exists()
        monkeypatch.setattr(usage, "MARK_WAIT", 0.1)
        with pytest.raises(CcError, match="busy"):
            usage.mark(Config(), state(home), "default", at + timedelta(hours=1), at)
        with pytest.raises(CcError, match="busy"):
            usage.clear(Config(), state(home), "default")
    finally:
        os.close(holder)
    feed(home, limits(five=(40.0, NOW + HOUR)))  # the lock is free again
    assert stored(home) == doc(five=(40.0, NOW + HOUR))


# --- A16..A19: which account a call belongs to --------------------------------------------------


@pytest.mark.parametrize(
    ("row", "folder", "credited"),
    [
        ("A16 unset is the home account", None, "sub1"),
        ("A17 exactly an account's folder", "{home}/.claude-sub2", "sub2"),
        ("A18 a trailing slash is another login", "{home}/.claude-sub2/", None),
        ("A18 empty is not unset", "", None),
        ("A18 an unknown folder", "/somewhere/else", None),
        ("A18 ~/.claude spelt out is not the home account", "{home}/.claude", None),
        ("A18 relative", ".claude-sub2", None),
    ],
)
def test_a16_a17_a18_the_account_comes_from_the_config_folder(
    home: Path, row: str, folder: str | None, credited: str | None
) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(two, encoding="utf-8")
    feed(home, limits(five=(40.0, NOW + HOUR)), folder and folder.format(home=home))
    if credited is None:
        assert not state(home).exists(), row
    else:
        assert stored(home, credited) == doc(five=(40.0, NOW + HOUR)), row
        assert [p.name for p in state(home).glob("usage/*.json")] == [f"{credited}.json"]


def test_a19_without_accounts_the_one_account_is_default_and_a_folder_is_unknown(
    home: Path,
) -> None:
    feed(home, limits(five=(40.0, NOW + HOUR)), "/some/folder")
    assert not state(home).exists()
    feed(home, limits(five=(40.0, NOW + HOUR)), None)
    assert stored(home) == doc(five=(40.0, NOW + HOUR))


def test_a20_a_config_that_cannot_be_read_credits_nobody(home: Path) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text("[accounts\nnope", encoding="utf-8")
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert not state(home).exists()


def test_a21_samples_in_any_order_twice_or_late_give_one_result(home: Path, tmp_path: Path) -> None:
    samples = [
        limits(five=(p, NOW + HOUR * r), seven=(p / 2, NOW + HOUR * 24 * r))
        for p, r in [(10.0, 1), (60.0, 1), (60.0, 1), (5.0, 2), (30.0, 2), (99.0, 1), (1.0, 0.5)]
    ]
    results = set()
    doubled = samples * 2  # each one twice
    for k in (1, 3, 5, 7, 11, 13):  # k coprime to 29: a different, fixed order each time
        root = tmp_path / f"run{k}"
        root.mkdir()
        for i in sorted(range(len(doubled)), key=lambda i: (i * k) % 29):
            feed(root, doubled[i])
        results.add(json.dumps(stored(root), sort_keys=True))
    assert results == {
        json.dumps(doc(five=(30.0, NOW + 2 * HOUR), seven=(15.0, NOW + 48 * HOUR)), sort_keys=True)
    }


@given(
    st.lists(st.tuples(st.integers(0, 100), st.integers(1, 4)), min_size=1, max_size=8).flatmap(
        lambda items: st.tuples(st.just(items), st.permutations(items))
    )
)
def test_a21_the_merge_is_a_maximum_in_any_order(
    pair: tuple[list[tuple[int, int]], list[tuple[int, int]]],
) -> None:
    items, shuffled = pair

    def fold(order: list[tuple[int, int]]) -> usage.Evidence:
        result = usage.Evidence()
        for percent, reset in order:
            result = usage.merged(
                result, {"five_hour": usage.Window(float(percent), NOW + reset * HOUR)}
            )
        return result

    assert fold(items) == fold(shuffled) == fold([*shuffled, *items])


def test_a21_real_processes_at_the_same_moment_give_one_result(home: Path) -> None:
    now = int(time.time())
    pairs = [(p, r) for p in (10, 55, 55, 80) for r in (2, 3)] + [(99, 1), (3, 4)]
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    children = [
        subprocess.Popen(
            [sys.executable, "-m", "agent_sessions", "usage", "ingest"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in pairs
    ]
    try:
        for child, (percent, reset) in zip(children, pairs, strict=True):
            body = limits(
                five=(percent, now + reset * HOUR), seven=(percent / 2, now + reset * 7 * HOUR)
            )
            assert child.stdin is not None
            child.stdin.write(json.dumps(body).encode())
            child.stdin.close()  # all of them are up and waiting: they now run together
        for child in children:
            out, err = child.communicate(timeout=60)
            assert (child.returncode, out, err) == (0, b"", b"")
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=20)
    assert stored(home) == doc(five=(3.0, now + 4 * HOUR), seven=(1.5, now + 4 * 7 * HOUR))


# --- P: privacy, files, cost --------------------------------------------------------------------


def test_p1_the_files_are_private(home: Path) -> None:
    folder = usage.evidence_path(state(home), "default").parent
    folder.mkdir(parents=True, mode=0o755)
    feed(home, limits(five=(40.0, NOW + HOUR)))
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in folder.iterdir()}
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert modes == {"default.json": 0o600, ".default.lock": 0o600}
    usage.mark(Config(), state(home), "default", at + timedelta(hours=1), at)
    assert stat.S_IMODE((folder / "default.json").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"[" * 100_000,
        b"x" * (usage.MAX_INPUT + 1),
        b'{"password": "TOPSECRET", "rate_limits": 7}',
    ],
    ids=["empty", "half", "deep", "huge", "secret"],
)
def test_p2_whatever_comes_in_it_prints_nothing_and_exits_zero(home: Path, raw: bytes) -> None:
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    done = subprocess.run(
        [sys.executable, "-m", "agent_sessions", "usage", "ingest"],
        input=raw,
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert not state(home).exists()


def test_p2_no_input_at_all_a_closed_stdin_and_a_terminal_still_exit_zero(home: Path) -> None:
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    done = subprocess.run(
        [sys.executable, "-m", "agent_sessions", "usage", "ingest"],
        stdin=subprocess.DEVNULL,
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    closed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; os.close(0); from agent_sessions import usage; usage.ingest_main()",
        ],
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert (closed.returncode, closed.stdout, closed.stderr) == (0, b"", b"")


def test_p3_the_ingest_route_skips_ccs_own_housekeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(sys, "argv", ["ccs", "usage", "ingest"])
    monkeypatch.setattr(usage, "ingest_main", lambda **_: calls.append("ingest"))
    monkeypatch.setattr(cli, "_sync_own_files", lambda: calls.append("sync"))
    monkeypatch.setattr(cli.process, "forget_leave_marker", lambda: calls.append("forget"))
    cli.entry()
    assert calls == ["ingest"]


# --- M and C: the owner's commands --------------------------------------------------------------


def test_m1_m2_m3_a_mark_is_stored_replaced_and_keeps_the_windows(home: Path) -> None:
    write(home, "default", doc(five=(40.0, NOW + HOUR)))
    usage.mark(Config(), state(home), "default", at + timedelta(hours=2), at)
    assert stored(home) == doc(five=(40.0, NOW + HOUR), mark=(NOW, NOW + 2 * HOUR))
    usage.mark(Config(), state(home), "default", at + timedelta(hours=9), at + timedelta(minutes=1))
    assert stored(home) == doc(five=(40.0, NOW + HOUR), mark=(NOW + 60, NOW + 9 * HOUR))


def test_m4_a_mark_on_a_file_that_cannot_be_read_refuses_and_says_how_to_go_on(home: Path) -> None:
    path = write(home, "default", "{broken")
    with pytest.raises(CcError, match="usage clear default"):
        usage.mark(Config(), state(home), "default", at + timedelta(hours=1), at)
    assert path.read_text(encoding="utf-8") == "{broken"


def test_m5_m6_a_mark_needs_an_account_and_a_future_end(home: Path) -> None:
    config = parse_config(two)
    with pytest.raises(CcError, match="not an account"):
        usage.mark(config, state(home), "nope", at + timedelta(hours=1), at)
    with pytest.raises(CcError, match="not in the future"):
        usage.mark(config, state(home), "sub1", at, at)
    assert not state(home).exists()


def test_c1_c2_c3_clear_removes_windows_and_mark_even_an_unreadable_file(home: Path) -> None:
    write(home, "default", doc(five=(40.0, NOW + HOUR), mark=(NOW, NOW + HOUR)))
    assert usage.clear(Config(), state(home), "default")
    assert shown(home).kind is usage.Kind.UNKNOWN
    assert not usage.clear(Config(), state(home), "default")  # C2: nothing there
    write(home, "default", "{broken")
    assert usage.clear(Config(), state(home), "default")  # C3
    assert not usage.clear(Config(), state(tmp_dir := home / "nowhere"), "default")
    assert not tmp_dir.exists()


def test_c4_clear_needs_an_account(home: Path) -> None:
    with pytest.raises(CcError, match="not an account"):
        usage.clear(parse_config(two), state(home), "nope")


def test_c5_after_a_clear_the_next_sample_brings_a_window_back(home: Path) -> None:
    write(home, "default", doc(five=(100.0, NOW + HOUR)))
    usage.clear(Config(), state(home), "default")
    feed(home, limits(five=(100.0, NOW + HOUR)))
    assert shown(home).kind is usage.Kind.COOLING


# --- S: what is stored x what is shown ----------------------------------------------------------

END = NOW + 3 * HOUR


CASES = [
    (
        "S2 all windows reset",
        doc(five=(100.0, NOW - 1), seven=(100.0, NOW)),
        100.0,
        NOW,
        "unknown",
        None,
        "",
    ),
    (
        "S3 live windows below the limit",
        doc(five=(40.0, END), seven=(12.5, END)),
        100.0,
        NOW,
        "available",
        None,
        "5-hour 40%, 7-day 12.5%",
    ),
    (
        "S4 five-hour at the limit",
        doc(five=(100.0, END), seven=(12.0, END + 9)),
        100.0,
        NOW,
        "cooling",
        END,
        "5-hour 100%",
    ),
    (
        "S5 both at the limit: the later reset",
        doc(five=(100.0, END), seven=(100.0, END + 9)),
        100.0,
        NOW,
        "cooling",
        END + 9,
        "7-day 100%",
    ),
    (
        "S6 both at the limit, same reset",
        doc(five=(100.0, END), seven=(100.0, END)),
        100.0,
        NOW,
        "cooling",
        END,
        "5-hour 100%, 7-day 100%",
    ),
    (
        "S7 a window at the limit that has reset, the other live below",
        doc(five=(100.0, NOW - 5), seven=(20.0, END)),
        100.0,
        NOW,
        "available",
        None,
        "7-day 20%",
    ),
    (
        "S8 exactly at the reset time it is over",
        doc(five=(100.0, END)),
        100.0,
        END,
        "unknown",
        None,
        "",
    ),
    (
        "S8 one second before it is not",
        doc(five=(100.0, END)),
        100.0,
        END - 1,
        "cooling",
        END,
        "5-hour 100%",
    ),
    ("S9 a mark alone", doc(mark=(NOW, END)), 100.0, NOW, "cooling", END, "marked"),
    (
        "S10 a mark and a window: the window ends later",
        doc(five=(100.0, END + 99), mark=(NOW, END)),
        100.0,
        NOW,
        "cooling",
        END + 99,
        "5-hour 100%",
    ),
    (
        "S10 a mark and a window: the mark ends later",
        doc(five=(100.0, END), mark=(NOW, END + 99)),
        100.0,
        NOW,
        "cooling",
        END + 99,
        "marked",
    ),
    (
        "S10 both end together",
        doc(five=(100.0, END), mark=(NOW, END)),
        100.0,
        NOW,
        "cooling",
        END,
        "5-hour 100%, marked",
    ),
    (
        "S11 a mark that has ended",
        doc(five=(10.0, END), mark=(NOW - 9, NOW)),
        100.0,
        NOW,
        "available",
        None,
        "5-hour 10%",
    ),
    ("S12 limit_percent lower", doc(five=(60.0, END)), 50.0, NOW, "cooling", END, "5-hour 60%"),
    (
        "S12 limit_percent higher",
        doc(five=(99.5, END)),
        100.0,
        NOW,
        "available",
        None,
        "5-hour 99.5%",
    ),
    (
        "S13 exactly the limit counts",
        doc(five=(50.0, END)),
        50.0,
        NOW,
        "cooling",
        END,
        "5-hour 50%",
    ),
    (
        "S14 only one window reported",
        doc(seven=(5.0, END)),
        100.0,
        NOW,
        "available",
        None,
        "7-day 5%",
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[case[0] for case in CASES])
def test_what_is_stored_and_what_is_shown(home: Path, case: tuple[object, ...]) -> None:
    row, body, limit, now, kind, until, why = case
    assert isinstance(limit, float)
    assert isinstance(now, int)
    write(home, "default", body)
    got = shown(home, limit=limit, now=now)
    assert (got.kind.value, got.until and int(got.until.timestamp()), got.why) == (
        kind,
        until,
        why,
    ), row


def test_s1_no_evidence_is_unknown_and_never_says_available(home: Path) -> None:
    got = shown(home)
    assert got.kind is usage.Kind.UNKNOWN
    assert str(got) == "unknown"
    write(home, "default", doc(five=(1.0, NOW - 100)))  # evidence that is all in the past
    assert str(shown(home)) == "unknown"


@pytest.mark.parametrize(
    "junk",
    [
        "{broken",
        "",
        "[]",
        '{"v": 9}',
        '{"v": 1, "five_hour": {"used_percentage": "x", "resets_at": 5}}',
        '{"v": 1, "mark": 3}',
    ],
)
def test_s15_a_file_that_cannot_be_read_is_cannot_tell(home: Path, junk: str) -> None:
    write(home, "default", junk)
    got = shown(home)
    assert got.kind is usage.Kind.CANNOT_TELL
    assert str(got).startswith("cannot tell")
    assert "usage clear default" in str(got)
    assert "available" not in str(got)


def test_s15_a_folder_where_the_file_should_be_is_cannot_tell(home: Path) -> None:
    usage.evidence_path(state(home), "default").mkdir(parents=True)
    assert shown(home).kind is usage.Kind.CANNOT_TELL


def test_s16_cooling_comes_from_absolute_times_so_reading_never_lengthens_it(home: Path) -> None:
    write(home, "default", doc(mark=(NOW, END)))
    first = shown(home, now=NOW)
    later = shown(home, now=NOW + HOUR)  # another read, or another process after a restart
    assert first.until == later.until == datetime.fromtimestamp(END, UTC)
    assert shown(home, now=END).kind is usage.Kind.UNKNOWN


def test_s17_the_text_says_when_and_why(home: Path) -> None:
    write(home, "default", doc(five=(100.0, END)))
    assert str(shown(home)).startswith("cooling until ")
    assert str(shown(home)).endswith("(5-hour 100%)")


# --- the commands, end to end -------------------------------------------------------------------


def test_usage_lists_every_account_and_says_unknown_for_no_data(home: Path) -> None:
    path = home / ".config/cc/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        two.replace("[accounts]\n", "[accounts]\nlimit_percent = 90\n"), encoding="utf-8"
    )
    feed(home, limits(five=(95.0, int(time.time()) + HOUR)), None, now=time.time())
    result = runner.invoke(cli.app, ["usage"])
    assert result.exit_code == 0, result.output
    rows = {line.split()[0]: line for line in result.output.splitlines()[1:]}
    assert "cooling until" in rows["sub1"]
    assert "5-hour 95%" in rows["sub1"]
    assert "unknown" in rows["sub2"]
    assert "available" not in rows["sub2"]
    as_json = json.loads(runner.invoke(cli.app, ["usage", "--json"]).output)
    assert [(r["account"], r["state"]) for r in as_json] == [
        ("sub1", "cooling"),
        ("sub2", "unknown"),
    ]
    assert set(as_json[0]) == {
        "account",
        "state",
        "until",
        "why",
        "windows",
        "mark",
        "updated",
        "quota",  # issue 287: gained; the rest are as they were
    }


def test_usage_mark_and_clear_commands(home: Path) -> None:
    ok = runner.invoke(cli.app, ["usage", "mark", "default", "--until", "2999-01-01T00:00"])
    assert ok.exit_code == 0, ok.output
    assert "2999-01-01 00:00" in ok.output
    assert "cooling until 2999" in runner.invoke(cli.app, ["usage"]).output
    assert runner.invoke(cli.app, ["usage", "mark", "default"]).exit_code == 0  # default: 5 hours
    mark = json.loads(runner.invoke(cli.app, ["usage", "--json"]).output)[0]["mark"]
    span = datetime.fromisoformat(mark["until"]) - datetime.fromisoformat(mark["marked_at"])
    assert abs(span - timedelta(hours=5)) < timedelta(seconds=2)
    assert "cleared" in runner.invoke(cli.app, ["usage", "clear", "default"]).output
    assert "no usage evidence" in runner.invoke(cli.app, ["usage", "clear", "default"]).output
    refused = runner.invoke(cli.app, ["usage", "mark", "nope"])
    assert refused.exit_code == 1
    assert "not an account" in refused.output
    assert (
        runner.invoke(
            cli.app, ["usage", "mark", "default", "--until", "2001-01-01T00:00"]
        ).exit_code
        == 1
    )


def test_the_help_says_what_clear_does_and_hides_ingest() -> None:
    clear_help = runner.invoke(cli.app, ["usage", "clear", "--help"]).output
    assert "next statusline sample" in " ".join(clear_help.split())
    assert "ingest" not in runner.invoke(cli.app, ["usage", "--help"]).output
    assert "usage" in cli.COMMANDS


# --- limit_percent ------------------------------------------------------------------------------


def limit_of(text: str) -> float:
    table = parse_config(text).accounts
    assert table is not None
    return table.limit_percent


def test_limit_percent_defaults_to_100_and_takes_a_number() -> None:
    assert limit_of(two) == 100.0
    assert limit_of(two.replace("[accounts]\n", "[accounts]\nlimit_percent = 85\n")) == 85.0


@pytest.mark.parametrize("value", ["0", "-5", "101", '"90"', "true", "[1]"])
def test_limit_percent_outside_0_to_100_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="limit_percent"):
        parse_config(two.replace("[accounts]\n", f"[accounts]\nlimit_percent = {value}\n"))


def test_the_commands_do_not_need_claude_or_a_config(home: Path) -> None:
    assert load_config(home).accounts is None
    assert runner.invoke(cli.app, ["usage"]).exit_code == 0


def test_the_listing_names_the_command_that_clears_an_unreadable_file(home: Path) -> None:
    write(home, "default", "{broken")
    out = runner.invoke(cli.app, ["usage"]).output
    assert "cannot tell" in out
    assert "ccs usage clear default" in out


# --- leftovers of the first review: F1, F2, D1, F5 -----------------------------------------


def test_f1_resets_less_than_a_second_apart_keep_their_order(home: Path) -> None:
    feed(home, limits(five=(100.0, NOW + HOUR + 0.1)))
    feed(home, limits(five=(1.0, NOW + HOUR + 0.9)))
    assert stored(home) == doc(five=(1.0, NOW + HOUR + 0.9))
    feed(home, limits(five=(50.0, NOW + HOUR + 0.2)))  # earlier than the stored one: late
    assert stored(home) == doc(five=(1.0, NOW + HOUR + 0.9))


def test_f2_a_linked_file_or_folder_is_never_read_or_written_through(home: Path) -> None:
    write(home, "sub2", doc(five=(100.0, NOW + HOUR)))
    folder = usage.evidence_path(state(home), "sub2").parent
    (folder / "default.json").symlink_to(folder / "sub2.json")
    before = (folder / "sub2.json").read_text(encoding="utf-8")
    assert shown(home).kind is usage.Kind.CANNOT_TELL  # not sub2's cooling, not unknown
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert (folder / "sub2.json").read_text(encoding="utf-8") == before
    assert (folder / "default.json").is_symlink()
    (folder / "default.json").unlink()
    (folder / "default.json").symlink_to(folder / "nowhere.json")  # dangling
    assert shown(home).kind is usage.Kind.CANNOT_TELL
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert not (folder / "nowhere.json").exists()


def test_f2_a_linked_usage_folder_is_not_followed_or_changed(home: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o755)
    folder = state(home) / "usage"
    folder.parent.mkdir(parents=True)
    folder.symlink_to(elsewhere)
    feed(home, limits(five=(40.0, NOW + HOUR)))
    assert list(elsewhere.iterdir()) == []
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o755
    assert shown(home).kind is usage.Kind.CANNOT_TELL
    with pytest.raises(CcError, match="is a link"):
        usage.mark(Config(), state(home), "default", at + timedelta(hours=1), at)


@pytest.mark.parametrize(
    ("window", "ahead", "kept"),
    [
        ("five", 5 * HOUR, True),
        ("five", 5 * HOUR + 599, True),
        ("five", 5 * HOUR + 700, False),
        ("five", 29 * 24 * HOUR, False),
        ("seven", 7 * 24 * HOUR + 599, True),
        ("seven", 7 * 24 * HOUR + 700, False),
        ("seven", 29 * 24 * HOUR, False),
    ],
)
def test_d1_a_window_cannot_reset_further_ahead_than_it_is_long(
    home: Path, window: str, ahead: int, kept: bool
) -> None:
    pair = (0.0, NOW + ahead)
    feed(home, limits(five=pair) if window == "five" else limits(seven=pair))
    assert (stored(home) is not None) == kept


def run_ingest(home: Path, body: bytes, *flags: str) -> subprocess.CompletedProcess[bytes]:
    env = {"PATH": ambient_env().get("PATH", ""), "HOME": str(home)}
    return subprocess.run(
        [sys.executable, "-m", "agent_sessions", "usage", "ingest", *flags],
        input=body,
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_f5_exit_status_says_whether_the_sample_was_kept_and_stays_silent(home: Path) -> None:
    good = json.dumps(limits(five=(40.0, int(time.time()) + HOUR))).encode()
    for body, flags, code in [
        (good, ("--exit-status",), 0),
        (good, ("--exit-status",), 0),  # already there: still kept
        (b"{", ("--exit-status",), 3),
        (b"", ("--exit-status",), 3),
        (json.dumps({"rate_limits": {}}).encode(), ("--exit-status",), 3),
        (b"{", (), 0),  # without the flag it is always 0
    ]:
        done = run_ingest(home, body, *flags)
        assert (done.returncode, done.stdout, done.stderr) == (code, b"", b""), (body, flags)
    ours = usage.evidence_path(state(home), "default").parent
    ours.joinpath("default.json").unlink()
    ours.joinpath(".default.lock").unlink()
    ours.rmdir()
    ours.symlink_to(home)  # a write that cannot happen is not "kept"
    assert run_ingest(home, good, "--exit-status").returncode == 3
