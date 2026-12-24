"""The supervisor's waiting alert (#72, #228): a notification per stall at a prompt, repeated."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, sessions, supervise
from agent_sessions.claude import view
from agent_sessions.config import config_path, load_config
from agent_sessions.errors import ConfigError
from tests.conftest import FakeClaude
from tests.test_core_new import FAST, ID, SID
from tests.test_core_new import record as bg_record
from tests.test_crew import record as crew_record
from tests.test_supervise import K1, configured

NOW = 1_800_000_000.0
MINUTE = 60.0
PERMISSION = (
    "Bash command\r\n  rm -rf build\r\nDo you want to proceed?\r\n"
    f"{view.PROMPT_MARK} 1. Yes\r\n  2. No\r\nEsc to cancel"
)
OTHER_ID = "0c0c0c0c"
OTHER_SID = "00000000-0000-4000-8000-00000000000c"


class Notes:
    """A fake notifier: every (title, message) it was asked to show."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, title: str, message: str) -> None:
        self.sent.append((title, message))


def listing(fake: FakeClaude, *records: dict[str, object]) -> None:
    fake.agents(list(records))
    fake.agents(list(records), include_all=True)


def waiting(name: str = "worker", **extra: object) -> dict[str, object]:
    return bg_record(name, status="waiting", **extra)


def watcher(ctx: core.Context, notes: Notes) -> supervise.Supervisor:
    return supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=notes)


def alert_config(minutes: int) -> str:
    return f"[supervise]\nwaiting_alert = {minutes}\n"


def test_a_session_waiting_past_the_threshold_is_told_then_repeated_on_a_backoff(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.logs(ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 4 * MINUTE)
    assert notes.sent == []
    sup.tick(NOW + 5 * MINUTE)
    assert notes.sent == [("worker is waiting", "Bash command: rm -rf build (5 min)")]
    sup.tick(NOW + 9 * MINUTE)
    assert len(notes.sent) == 1
    sup.tick(NOW + 10 * MINUTE)  # 5 min after the first
    assert notes.sent[-1][1].endswith("(10 min)")
    sup.tick(NOW + 39 * MINUTE)
    assert len(notes.sent) == 2
    sup.tick(NOW + 40 * MINUTE)  # then 30 min
    assert notes.sent[-1][1].endswith("(40 min)")
    sup.tick(NOW + 99 * MINUTE)
    assert len(notes.sent) == 3
    sup.tick(NOW + 100 * MINUTE)  # then hourly, and again
    sup.tick(NOW + 160 * MINUTE)
    assert [m.rsplit("(", 1)[1] for _, m in notes.sent] == [
        "5 min)",
        "10 min)",
        "40 min)",
        "1 h 40 min)",
        "2 h 40 min)",
    ]
    assert "waiting alert: worker" in (ctx.paths.log_dir / "supervise.log").read_text()


def test_repeats_can_be_turned_off(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, "[supervise]\nwaiting_repeat = []\n")
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    for minutes in (0, 5, 10, 60, 600):
        sup.tick(NOW + minutes * MINUTE)
    assert len(notes.sent) == 1


def test_the_repeat_gaps_are_configurable(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, "[supervise]\nwaiting_repeat = [2]\n")
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    for minutes in (0, 5, 6, 7, 8, 9):
        sup.tick(NOW + minutes * MINUTE)
    assert len(notes.sent) == 3  # at 5, 7 and 9


def test_a_sleep_over_several_repeats_gives_one_alert_not_a_burst(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    sup.tick(NOW + 8 * 60 * MINUTE)  # the Mac slept eight hours
    assert len(notes.sent) == 2
    assert notes.sent[-1][1].endswith("(8 h 00 min)")
    sup.tick(NOW + 8 * 60 * MINUTE + 15)
    assert len(notes.sent) == 2
    sup.tick(NOW + 8 * 60 * MINUTE + 29 * MINUTE)
    assert len(notes.sent) == 2
    sup.tick(NOW + 8 * 60 * MINUTE + 30 * MINUTE)  # the next gap counts from the wake-up
    assert len(notes.sent) == 3


def test_several_waiting_sessions_keep_separate_schedules(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    other = waiting("other", id=OTHER_ID, sessionId=OTHER_SID)
    fake_claude.logs(ID, PERMISSION)
    fake_claude.logs(OTHER_ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    listing(fake_claude, waiting())
    sup.tick(NOW)
    listing(fake_claude, waiting(), other)
    sup.tick(NOW + 3 * MINUTE)
    sup.tick(NOW + 5 * MINUTE)  # worker's first alert
    sup.tick(NOW + 8 * MINUTE)  # other's first alert
    sup.tick(NOW + 10 * MINUTE)  # worker's first repeat
    sup.tick(NOW + 13 * MINUTE)  # other's first repeat
    assert [title for title, _ in notes.sent] == [
        "worker is waiting",
        "other is waiting",
        "worker is waiting",
        "other is waiting",
    ]


def test_a_new_stall_after_the_session_moves_on_is_told_again(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.logs(ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    listing(fake_claude, waiting())
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    listing(fake_claude, bg_record("worker", status="busy"))
    sup.tick(NOW + 6 * MINUTE)
    listing(fake_claude, waiting())
    sup.tick(NOW + 7 * MINUTE)
    sup.tick(NOW + 11 * MINUTE)
    assert len(notes.sent) == 1  # the new stall started at +7: not yet 5 minutes
    sup.tick(NOW + 12 * MINUTE)
    assert len(notes.sent) == 2  # no repeat of the first stall: it ended at +6
    assert notes.sent[-1][1].endswith("(5 min)")  # counted from the new stall, not the old one
    sup.tick(NOW + 17 * MINUTE)  # the new series repeats 5 min after its first alert
    assert len(notes.sent) == 3


def test_alerts_stop_when_the_session_moves_on(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    listing(fake_claude, bg_record("worker", status="idle"))
    for minutes in (9, 10, 40, 600):
        sup.tick(NOW + minutes * MINUTE)
    assert len(notes.sent) == 1
    assert sup.stalls == {}


@pytest.mark.parametrize("status", ["idle", "busy"])
def test_idle_and_busy_never_notify(home: Path, fake_claude: FakeClaude, status: str) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, bg_record("worker", status=status))
    notes = Notes()
    sup = watcher(ctx, notes)
    for minutes in (0, 5, 30, 120):
        sup.tick(NOW + minutes * MINUTE)
    assert notes.sent == []


def test_keepalive_sessions_never_notify(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, K1)  # k1 is the session named "demo"
    other = waiting("other", id=OTHER_ID, sessionId=OTHER_SID)
    listing(fake_claude, waiting("demo"), other)
    fake_claude.logs(OTHER_ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.watch_waiting(core.read_sessions(ctx, include_all=True), NOW)  # unbound: by its name
    keepalive.bind(ctx.paths, "k1", core.read_sessions(ctx, include_all=True)[0])
    sup.watch_waiting(core.read_sessions(ctx, include_all=True), NOW + 30 * MINUTE)  # by its id
    assert [title for title, _ in notes.sent] == ["other is waiting"]
    assert SID not in sup.stalls


def test_threshold_zero_turns_it_off(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, alert_config(0))
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    for minutes in (0, 5, 30, 120):
        sup.tick(NOW + minutes * MINUTE)
    assert notes.sent == []
    assert sup.stalls == {}


def test_the_threshold_is_configurable(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, alert_config(1))
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + MINUTE)
    assert len(notes.sent) == 1


def test_a_restarted_supervisor_does_not_tell_the_same_stall_again(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    notes = Notes()
    first = watcher(ctx, notes)
    first.tick(NOW)
    first.tick(NOW + 5 * MINUTE)
    state = ctx.paths.log_dir / "supervise-state.json"
    second = watcher(ctx, notes)
    second.stalls = supervise.read_stalls(state)
    assert second.stalls[SID].alerts == 1
    second.tick(NOW + 9 * MINUTE)
    assert len(notes.sent) == 1
    second.tick(NOW + 10 * MINUTE)  # the series carries on where the first supervisor left it
    assert len(notes.sent) == 2
    assert notes.sent[-1][1].endswith("(10 min)")


def test_a_state_file_from_before_repeats_neither_repeats_at_once_nor_loses_the_stall(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    state = ctx.paths.log_dir / "supervise-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    old = {"waiting": {SID: {"since": NOW, "account": "", "alerted": True}}}
    state.write_text(json.dumps(old))
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.stalls = supervise.read_stalls(state)
    assert sup.stalls[SID].alerts == 1
    sup.tick(NOW + 7 * MINUTE)  # long past the first alert: the repeat clock starts here
    assert notes.sent == []
    sup.tick(NOW + 12 * MINUTE)
    assert len(notes.sent) == 1


def test_a_waiting_session_picks_up_the_default_repeats_from_an_old_config(home: Path) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text("[supervise]\nwaiting_alert = 7\n")
    assert load_config(home).supervise.waiting_repeat == [5, 30, 60]
    config_path(home).write_text("[supervise]\nwaiting_alert = 0\n")
    assert load_config(home).supervise.waiting_alert == 0  # alerts stay off


def test_an_unreadable_state_file_has_no_stalls(tmp_path: Path) -> None:
    path = tmp_path / "supervise-state.json"
    assert supervise.read_stalls(path) == {}
    path.write_text("not json")
    assert supervise.read_stalls(path) == {}
    path.write_text('{"waiting": {"a": {"since": "x", "alerted": true}, "b": 3}}')
    assert supervise.read_stalls(path) == {}
    path.write_text('{"waiting": {"a": {"since": 5, "alerts": -1}, "b": {"since": 5}}}')
    assert supervise.read_stalls(path) == {}
    path.write_text('{"waiting": {"a": {"since": 5, "alerts": 2, "last_alert": "x"}}}')
    assert supervise.read_stalls(path) == {}
    path.write_text('{"waiting": {"a": {"since": 5, "alerts": 2, "last_alert": 9.5}}}')
    assert supervise.read_stalls(path) == {"a": supervise.Stall(5.0, "", 2, 9.5)}


def test_a_peek_failure_still_notifies(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.set("logs", rc=1, stderr="no such session")
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    assert notes.sent == [("worker is waiting", "waiting at a prompt (5 min)")]


def test_a_failed_notification_is_retried_in_a_minute_and_costs_no_backoff_step(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    attempts: list[float] = []
    now = {"t": NOW}
    shown: list[str] = []

    def notify(title: str, message: str) -> None:
        attempts.append(now["t"])
        if now["t"] < NOW + 12 * MINUTE:
            missing = "osascript"
            raise FileNotFoundError(missing)
        shown.append(message)

    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=notify)
    sup.tick(NOW)
    for seconds in range(5 * 60, 12 * 60, 15):  # a pass every 15 s from the first alert
        now["t"] = NOW + seconds
        sup.tick(now["t"])
    assert attempts[:3] == [NOW + 300, NOW + 360, NOW + 420]  # about a minute apart, not 15 s
    assert sup.stalls[SID].alerts == 0  # nothing was shown yet: no backoff step used
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert log.count("could not notify") == 1  # one line for the whole run of failures
    now["t"] = NOW + 12 * MINUTE
    sup.tick(now["t"])
    assert len(shown) == 1
    assert sup.stalls[SID].alerts == 1
    now["t"] = NOW + 17 * MINUTE  # the first repeat is the normal gap after the shown alert
    sup.tick(now["t"])
    assert len(shown) == 2


def test_a_failed_repeat_is_retried_without_moving_to_the_next_gap(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    now = {"t": NOW}
    fail = {"on": False}
    shown: list[float] = []

    def notify(title: str, message: str) -> None:
        if fail["on"]:
            missing = "osascript"
            raise FileNotFoundError(missing)
        shown.append(now["t"])

    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=notify)
    sup.tick(NOW)
    now["t"] = NOW + 5 * MINUTE
    sup.tick(now["t"])
    fail["on"] = True
    now["t"] = NOW + 10 * MINUTE
    sup.tick(now["t"])  # the repeat fails
    assert sup.stalls[SID].alerts == 1
    fail["on"] = False
    now["t"] = NOW + 10 * MINUTE + 59
    sup.tick(now["t"])
    assert len(shown) == 1
    now["t"] = NOW + 11 * MINUTE
    sup.tick(now["t"])
    assert len(shown) == 2
    now["t"] = NOW + 12 * MINUTE + 59
    sup.tick(now["t"])
    assert len(shown) == 2  # the next gap is 30 min, counted from the shown alert
    assert sup.stalls[SID].alerts == 2


def test_the_notification_text_is_passed_as_data_cleaned_and_truncated() -> None:
    title = 'evil" & do shell script "touch /tmp/x'
    message = "line one\nline\ttwo\x07 " + "x" * 300
    argv = supervise.notify_argv(title, message)
    assert argv[:8] == [*SCRIPT, "--"]
    shown_title, shown = argv[8:]
    assert shown_title == title  # an argument, never AppleScript source: no quoting to break
    assert "\n" not in shown
    assert "\x07" not in shown
    assert shown.startswith("line one line two x")
    assert len(shown) == supervise.NOTIFY_TEXT_MAX
    assert shown.endswith("…")
    assert len(supervise.notify_argv("t" * 500, "m")[8]) == supervise.NOTIFY_TITLE_MAX


def test_text_that_looks_like_an_option_stays_data() -> None:
    evil = '-e do shell script "touch /tmp/x"'
    argv = supervise.notify_argv(evil, f"\x1b--{evil}")
    assert argv == [
        *SCRIPT,
        "--",
        'e do shell script "touch /tmp/x"',
        'e do shell script "touch /tmp/x"',
    ]
    assert argv.count("-e") == 3  # only the script's own lines


SCRIPT = [
    "osascript",
    "-e",
    "on run argv",
    "-e",
    "display notification (item 2 of argv) with title (item 1 of argv)",
    "-e",
    "end run",
]


def test_waiting_alert_is_validated(home: Path) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text(alert_config(-1))
    with pytest.raises(ConfigError, match="waiting_alert"):
        load_config(home)
    config_path(home).write_text('[supervise]\nwaiting_alert = "5"\n')
    with pytest.raises(ConfigError, match="waiting_alert must be int"):
        load_config(home)
    config_path(home).write_text("")
    assert load_config(home).supervise.waiting_alert == 5
    for bad in ("[0]", "[5, -1]", '["5"]', "5", "[true]"):
        config_path(home).write_text(f"[supervise]\nwaiting_repeat = {bad}\n")
        with pytest.raises(ConfigError, match="waiting_repeat"):
            load_config(home)


def test_a_crew_child_is_not_told_but_a_top_level_session_is(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    other = waiting("other", id=OTHER_ID, sessionId=OTHER_SID)
    listing(fake_claude, waiting(), other)
    fake_claude.logs(ID, PERMISSION)
    fake_claude.logs(OTHER_ID, PERMISSION)
    sessions.update(ctx.paths, SID, lambda _: replace(crew_record(OTHER_SID), name="worker"))
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    sup.tick(NOW + 30 * MINUTE)
    assert {title for title, _ in notes.sent} == {"other is waiting"}  # never "worker"
    assert len(notes.sent) == 2  # at 5 minutes, and the repeat seen at 30
    assert SID not in sup.stalls


def test_a_stall_recorded_for_a_session_that_became_a_crew_child_is_dropped(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.logs(ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    assert SID in sup.stalls
    sessions.update(ctx.paths, SID, lambda _: replace(crew_record(OTHER_SID), name="worker"))
    sup.tick(NOW + 10 * MINUTE)
    assert notes.sent == []
    assert SID not in sup.stalls


def test_a_detached_former_child_is_told_like_a_top_level_session(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.logs(ID, PERMISSION)
    sessions.update(ctx.paths, SID, lambda _: replace(crew_record(None), name="worker"))
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    assert len(notes.sent) == 1


def test_a_long_prompt_is_shortened_but_the_wait_is_always_in_the_final_text(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    long_prompt = "Bash command\r\n  " + "x" * 400 + "\r\nDo you want to proceed?\r\n"
    fake_claude.logs(ID, long_prompt + f"{view.PROMPT_MARK} 1. Yes\r\n  2. No\r\nEsc to cancel")
    final: list[list[str]] = []

    def notify(title: str, message: str) -> None:
        final.append(supervise.notify_argv(title, message))

    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=notify)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    sup.tick(NOW + 125 * MINUTE)
    shown = [argv[-1] for argv in final]
    assert len(shown) == 2
    assert shown[0].endswith("… (5 min)")
    assert shown[1].endswith("… (2 h 05 min)")
    assert all(len(text) <= supervise.NOTIFY_TEXT_MAX for text in shown)


def test_a_non_finite_time_in_the_state_file_is_dropped_and_cannot_stop_a_pass(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    state = ctx.paths.log_dir / "supervise-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        '{"waiting": {"a": {"since": 1e400, "alerts": 1, "last_alert": 5},'
        ' "b": {"since": 5, "alerts": 1, "last_alert": -1e400},'
        ' "c": {"since": NaN, "alerts": 0}}}'
    )
    assert supervise.read_stalls(state) == {}
    listing(fake_claude, waiting())
    sup = watcher(ctx, Notes())
    sup.stalls = {SID: supervise.Stall(float("inf"), "", 1, 1.0)}  # even one that got in
    sup.tick(NOW)  # does not raise


def test_a_fault_with_one_session_does_not_stop_the_others(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    other = waiting("other", id=OTHER_ID, sessionId=OTHER_SID)
    listing(fake_claude, waiting(), other)
    fake_claude.logs(ID, PERMISSION)
    fake_claude.logs(OTHER_ID, PERMISSION)
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.stalls[SID].since = float("nan")
    sup.stalls[SID].alerts = 1
    sup.stalls[SID].last_alert = NOW
    sup.tick(NOW + 5 * MINUTE)
    assert [title for title, _ in notes.sent] == ["other is waiting"]


def test_the_state_file_keeps_alerted_for_an_older_supervisor(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    sup = watcher(ctx, Notes())
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    state = json.loads((ctx.paths.log_dir / "supervise-state.json").read_text())
    item = state["waiting"][SID]
    # The older reader's rule: a numeric since, a str account and a bool alerted, or it drops it.
    assert isinstance(item["since"], int | float)
    assert isinstance(item["account"], str)
    assert item["alerted"] is True
    assert item["alerts"] == 1


def test_a_clock_moved_back_never_shows_a_negative_wait(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    sup.tick(NOW - 55 * MINUTE)  # the clock went back an hour
    assert sup.stalls[SID].since <= NOW - 55 * MINUTE  # the stall starts again from here
    sup.tick(NOW - 50 * MINUTE)
    sup.tick(NOW - 45 * MINUTE)
    texts = [message.rsplit("(", 1)[1] for _, message in notes.sent]
    assert all(not text.startswith("-") for text in texts)
    assert texts[-1] == "5 min)"  # counted from the moved-back clock, never negative


HUGE_INT = "1" + "0" * 400
BAD_ENTRIES = {
    "huge-int-since": f'{{"since": {HUGE_INT}, "alerts": 1, "last_alert": 5}}',
    "huge-int-last": f'{{"since": 5, "alerts": 1, "last_alert": {HUGE_INT}}}',
    "huge-int-retry": f'{{"since": 5, "alerts": 1, "retry_at": {HUGE_INT}}}',
    "huge-int-alerts": f'{{"since": 5, "alerts": {HUGE_INT}}}',
    "huge-float": '{"since": 1e308, "alerts": 1, "last_alert": 5}',
    "infinite": '{"since": 1e400, "alerts": 1, "last_alert": 5}',
    "nan": '{"since": NaN, "alerts": 1}',
    "negative-since": '{"since": -5, "alerts": 0}',
    "zero-since": '{"since": 0, "alerts": 0}',
    "negative-last": '{"since": 5, "alerts": 1, "last_alert": -3}',
    "negative-retry": '{"since": 5, "alerts": 0, "retry_at": -3}',
    "far-future-since": '{"since": 1e300, "alerts": 0}',
    "huge-alerts": '{"since": 5, "alerts": 4000000000000}',
    "negative-alerts": '{"since": 5, "alerts": -1}',
    "bool-time": '{"since": true, "alerts": 0}',
    "string-time": '{"since": "5", "alerts": 0}',
    "not-an-object": "[1, 2]",
}


@pytest.mark.parametrize("bad", BAD_ENTRIES.values(), ids=BAD_ENTRIES.keys())
def test_a_bad_entry_in_the_state_file_is_dropped_alone_and_never_stops_the_supervisor(
    home: Path, fake_claude: FakeClaude, bad: str
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.logs(ID, PERMISSION)
    state = ctx.paths.log_dir / "supervise-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    good = f'{{"since": {NOW}, "alerts": 1, "last_alert": {NOW}}}'
    state.write_text(f'{{"waiting": {{"bad": {bad}, "{SID}": {good}}}}}')
    loaded = supervise.read_stalls(state)
    assert set(loaded) == {SID}  # the good entry survives, the bad one does not
    sup = watcher(ctx, Notes())
    sup.stalls = loaded
    sup.tick(NOW + 5 * MINUTE)  # a full pass, then the state is written and loaded again
    sup.write_state(NOW + 5 * MINUTE, {})
    assert set(supervise.read_stalls(state)) == {SID}


@pytest.mark.parametrize(
    "text",
    ['{"waiting": ' + "[" * 100_000, '{"waiting": {"a": ' + "9" * 5000 + "}}"],
    ids=["deep", "digits"],
)
def test_state_json_that_the_parser_refuses_means_no_stalls_not_a_crash(
    home: Path, fake_claude: FakeClaude, text: str
) -> None:
    ctx = configured(home, fake_claude)
    state = ctx.paths.log_dir / "supervise-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(text)
    assert supervise.read_stalls(state) == {}


def test_a_failed_sends_retry_time_survives_a_restart(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    attempts: list[float] = []
    clock = {"t": NOW}

    def broken(title: str, message: str) -> None:
        attempts.append(clock["t"])
        missing = "osascript"
        raise FileNotFoundError(missing)

    first = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=broken)
    first.tick(NOW)
    clock["t"] = NOW + 5 * MINUTE
    first.tick(clock["t"])
    first.write_state(clock["t"], {})
    state = ctx.paths.log_dir / "supervise-state.json"
    second = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=broken)
    second.stalls = supervise.read_stalls(state)
    assert second.stalls[SID].retry_at == NOW + 5 * MINUTE + supervise.NOTIFY_RETRY
    clock["t"] = NOW + 5 * MINUTE + 10  # ten seconds later: too soon, and no second "first" log
    second.tick(clock["t"])
    assert attempts == [NOW + 5 * MINUTE]
    assert (ctx.paths.log_dir / "supervise.log").read_text().count("could not notify") == 1


def test_a_state_file_without_retry_at_means_no_hold(tmp_path: Path) -> None:
    path = tmp_path / "supervise-state.json"
    path.write_text('{"waiting": {"a": {"since": 5, "alerts": 1, "last_alert": 6}}}')
    assert supervise.read_stalls(path)["a"].retry_at == 0


def test_the_retry_hold_is_never_more_than_a_retry_ahead_of_the_clock(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    stall = sup.stalls[SID]
    stall.retry_at = NOW + 5 * MINUTE + 3600  # a failed send, then the clock went back an hour
    sup.tick(NOW + 5 * MINUTE)
    assert stall.retry_at == NOW + 5 * MINUTE + supervise.NOTIFY_RETRY
    sup.tick(NOW + 5 * MINUTE + supervise.NOTIFY_RETRY)  # the retry happens a minute on
    assert len(notes.sent) == 1
