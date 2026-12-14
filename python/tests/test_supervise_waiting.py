"""The supervisor's waiting alert (#72): one notification per stall at a prompt."""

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


def test_a_session_waiting_past_the_threshold_is_told_once(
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
    sup.tick(NOW + 6 * MINUTE)
    sup.tick(NOW + 60 * MINUTE)
    assert len(notes.sent) == 1
    assert "waiting alert: worker" in (ctx.paths.log_dir / "supervise.log").read_text()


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
    assert len(notes.sent) == 2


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
    assert second.stalls[SID].alerted
    second.tick(NOW + 10 * MINUTE)
    assert len(notes.sent) == 1


def test_an_unreadable_state_file_has_no_stalls(tmp_path: Path) -> None:
    path = tmp_path / "supervise-state.json"
    assert supervise.read_stalls(path) == {}
    path.write_text("not json")
    assert supervise.read_stalls(path) == {}
    path.write_text('{"waiting": {"a": {"since": "x", "alerted": true}, "b": 3}}')
    assert supervise.read_stalls(path) == {}


def test_a_peek_failure_still_notifies(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    fake_claude.set("logs", rc=1, stderr="no such session")
    notes = Notes()
    sup = watcher(ctx, notes)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    assert notes.sent == [("worker is waiting", "waiting at a prompt (5 min)")]


def test_a_failed_notification_is_logged_and_not_retried(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude)
    listing(fake_claude, waiting())
    calls: list[str] = []

    def broken(title: str, message: str) -> None:
        calls.append(title + message)
        missing = "osascript"
        raise FileNotFoundError(missing)

    sup = supervise.Supervisor(ctx, online=lambda: True, pacing=FAST, notifier=broken)
    sup.tick(NOW)
    sup.tick(NOW + 5 * MINUTE)
    sup.tick(NOW + 6 * MINUTE)
    assert len(calls) == 1
    assert "could not notify" in (ctx.paths.log_dir / "supervise.log").read_text()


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
    assert [title for title, _ in notes.sent] == ["other is waiting"]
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
