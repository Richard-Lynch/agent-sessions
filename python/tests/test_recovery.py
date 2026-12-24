"""Issue 234: which sessions a restart or a crash took, and `ccs restore`."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_sessions import cli, core, keepalive, recovery, sessions, supervise
from agent_sessions.claude.state import Session
from agent_sessions.errors import CcError, StartUnknownError
from tests.conftest import FakeClaude
from tests.test_accounts_core import SUB2_DIR, write_config
from tests.test_cli import runner
from tests.test_supervise import K1, configured
from tests.test_tmux_backend import PACE, UUID, agents, start

__all__ = ["agents"]  # the fixture

NOW = 2_000_000_000.0
QUIT = "2026-12-24T13:49:03.923Z [DEBUG] SessionEnd:prompt_input_exit [hook] completed\n"
TMUX_1, TMUX_2, BG_1, BG_2 = (f"{n:08}-0000-4000-8000-0000000000f{n}" for n in range(1, 5))
HOSTS = recovery.Hosts("boot-1", "10@1", {"": "20@1"})
REBOOTED = recovery.Hosts("boot-2", "", {"": ""})


def live(uuid: str, *, pid: int = 100, name: str = "", status: str = "idle") -> Session:
    bg = uuid in {BG_1, BG_2}
    return Session(
        kind="background" if bg else "interactive",
        id=uuid[:8] if bg else "",
        session_id=uuid,
        name=name or f"s{uuid[7]}",
        cwd="/w",
        pid=pid,
        status=status,
        raw_state=None,
        started_at_ms=1,
    )


ALL = [live(u, pid=100 + n) for n, u in enumerate((TMUX_1, TMUX_2, BG_1, BG_2))]


@pytest.fixture(autouse=True)
def alive(monkeypatch: pytest.MonkeyPatch) -> set[int]:
    """The pids that run: every one of `ALL`, until a test takes some away."""
    pids = {s.pid for s in ALL if s.pid is not None}
    only_here = SimpleNamespace(running=lambda pid: pid in pids)
    monkeypatch.setattr(recovery, "process_tree", only_here)
    return pids


@pytest.fixture
def known(ctx: core.Context, fake_claude: FakeClaude) -> core.Context:
    """cc's records of two sessions on tmux and two in the background, all of them seen running."""
    del fake_claude
    for session in ALL:
        backend = sessions.BG if session.background else sessions.TMUX
        made = sessions.Record(backend=backend, dir="/w", name=session.name)
        sessions.update(ctx.paths, session.session_id, lambda _, made=made: made)
    return ctx


def advanced(
    ctx: core.Context, hosts: recovery.Hosts, *, found: list[Session] | None = None, **more: object
) -> recovery.Book:
    before = recovery.advance(ctx, recovery.Book(), ALL, HOSTS, now=NOW)
    return recovery.advance(ctx, before, found or [], hosts, now=NOW + 60, **more)  # pyrefly: ignore[bad-argument-type] shorthand


def debug_log(ctx: core.Context, uuid: str, text: str) -> None:
    path = ctx.paths.debug_log(uuid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# --- what counts as lost --------------------------------------------------------------------------


def test_a_restart_of_the_mac_loses_every_session_that_ran(known: core.Context) -> None:
    book = advanced(known, REBOOTED)
    assert set(book.lost) == {TMUX_1, TMUX_2, BG_1, BG_2}
    assert book.lost[TMUX_1].seen.backend == sessions.TMUX
    assert book.lost[BG_1].last_seen == NOW
    assert book.live == {}


def test_losing_the_tmux_server_loses_only_what_ran_in_it(known: core.Context) -> None:
    for server in ("", "11@2"):
        book = advanced(known, replace(HOSTS, tmux=server), found=ALL[2:])
        assert set(book.lost) == {TMUX_1, TMUX_2}
        assert set(book.live) == {BG_1, BG_2}


def test_losing_the_daemon_loses_only_the_jobs_that_did_not_survive_it(known: core.Context) -> None:
    book = advanced(known, replace(HOSTS, daemons={"": "21@2"}), found=ALL[:3])
    assert set(book.lost) == {BG_2}  # the new daemon adopted BG_1: the same process


def test_one_accounts_daemon_takes_only_its_own_jobs(home: Path, fake_claude: FakeClaude) -> None:
    write_config(home)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    both = [replace(live(BG_1), account="sub1"), replace(live(BG_2), account="sub2")]
    hosts = recovery.Hosts("b", "", {"sub1": "1@1", "sub2": "2@2"})
    before = recovery.advance(ctx, recovery.Book(), both, hosts, now=NOW)
    one = replace(hosts, daemons={"sub1": "1@1", "sub2": ""})
    assert set(recovery.advance(ctx, before, both[:1], one, now=NOW + 15).lost) == {BG_2}
    rebooted = recovery.advance(ctx, before, [], replace(hosts, boot="c"), now=NOW + 15)
    assert {u: x.seen.account for u, x in rebooted.lost.items()} == {BG_1: "sub1", BG_2: "sub2"}


def test_a_job_adopted_late_by_a_new_daemon_is_not_lost_after_all(known: core.Context) -> None:
    down = advanced(known, replace(HOSTS, daemons={"": ""}), found=ALL[:2])
    assert set(down.lost) == {BG_1, BG_2}
    new = replace(HOSTS, daemons={"": "21@2"})
    assert set(recovery.advance(known, down, ALL[:3], new, now=NOW + 75).lost) == {BG_2}


def test_a_job_claude_still_lists_under_a_dead_pid_stays_lost(
    known: core.Context, alive: set[int]
) -> None:
    rebooted = advanced(known, REBOOTED, found=ALL[2:])  # even if another process has the pid
    assert {BG_1, BG_2} <= set(rebooted.lost)
    again = recovery.advance(known, rebooted, ALL[2:], REBOOTED, now=NOW + 75)
    assert {BG_1, BG_2} <= set(again.lost)
    alive.clear()
    crashed = advanced(known, replace(HOSTS, daemons={"": ""}), found=ALL)
    assert set(crashed.lost) == {BG_1, BG_2}


def test_closing_the_only_tmux_session_and_starting_another_loses_nothing(
    known: core.Context,
) -> None:
    before = recovery.advance(known, recovery.Book(), ALL[:1], HOSTS, now=NOW)
    new = "00000000-0000-4000-8000-0000000000f9"
    made = sessions.Record(sessions.TMUX, "/w", "new", since="2033-05-18T03:33:25+00:00")
    sessions.update(known.paths, new, lambda _: made)
    after = recovery.advance(known, before, [], replace(HOSTS, tmux="11@2"), now=NOW + 60)
    assert after.lost == {}


def test_a_session_started_since_the_last_look_is_lost_with_its_server(known: core.Context) -> None:
    before = recovery.advance(known, recovery.Book(), ALL[:1], HOSTS, now=NOW)
    new = "00000000-0000-4000-8000-0000000000f9"
    made = sessions.Record(sessions.TMUX, "/w", "new", since="2033-05-18T03:33:25+00:00")
    sessions.update(known.paths, new, lambda _: made)
    after = recovery.advance(known, before, [], replace(HOSTS, tmux=""), now=NOW + 60)
    assert set(after.lost) == {TMUX_1, new}


def test_an_unreadable_account_is_judged_when_it_can_be_read_again(known: core.Context) -> None:
    new = replace(HOSTS, daemons={"": "21@2"})
    unsure = advanced(known, new, unreadable=[""])
    assert unsure.lost == {}
    after = recovery.advance(known, unsure, ALL[:3], new, now=NOW + 75)
    assert set(after.lost) == {BG_2}


def test_a_session_that_ends_while_its_host_stays_up_is_not_lost(known: core.Context) -> None:
    assert advanced(known, HOSTS).lost == {}  # stopped, quit, or retired for being idle


def test_the_last_tmux_session_closed_takes_the_server_with_it_and_is_not_lost(
    known: core.Context,
) -> None:
    before = recovery.advance(known, recovery.Book(), ALL[:1], HOSTS, now=NOW)
    after = recovery.advance(known, before, [], replace(HOSTS, tmux=""), now=NOW + 15)
    assert after.lost == {}


def test_sessions_closed_on_purpose_just_before_a_crash_are_not_lost(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_log(known, TMUX_1, QUIT)
    debug_log(known, TMUX_2, f"x [DEBUG] it said {QUIT}2026 later\n")  # only quoted: it was running
    monkeypatch.setattr(sessions, "now_iso", lambda: "2033-05-18T03:33:30+00:00")  # NOW + 10
    core.lifecycle_event(known, "stop", BG_1, "cli", BG_1)
    assert set(advanced(known, REBOOTED).lost) == {TMUX_2, BG_2}


def test_a_stop_before_the_last_look_says_nothing_about_a_later_run(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "now_iso", lambda: "2033-05-18T03:00:00+00:00")
    core.lifecycle_event(known, "stop", BG_1, "cli", BG_1)
    assert BG_1 in advanced(known, REBOOTED).lost


def test_sessions_started_after_the_last_look_are_lost_too(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = recovery.advance(known, recovery.Book(), ALL[:1], HOSTS, now=NOW)
    new = "00000000-0000-4000-8000-0000000000f9"
    made = sessions.Record(sessions.TMUX, "/w", "new", since="2033-05-18T03:33:25+00:00")
    sessions.update(known.paths, new, lambda _: made)
    monkeypatch.setattr(sessions, "now_iso", lambda: "2033-05-18T03:33:30+00:00")
    core.lifecycle_event(known, "resume", BG_2, "cli", BG_2)
    after = recovery.advance(known, before, [], REBOOTED, now=NOW + 900)
    assert set(after.lost) == {TMUX_1, new, BG_2}


def test_a_cleared_session_is_lost_as_the_conversation_it_moved_to(known: core.Context) -> None:
    before = recovery.advance(known, recovery.Book(), ALL[:1], HOSTS, now=NOW)
    sessions.update(known.paths, TMUX_1, lambda r: r and replace(r, continued=TMUX_2))
    after = recovery.advance(known, before, [], REBOOTED, now=NOW + 60)
    assert set(after.lost) == {TMUX_2}


def test_a_lost_session_that_runs_again_is_no_longer_lost(known: core.Context) -> None:
    dying = advanced(known, replace(HOSTS, tmux=""), found=ALL)
    assert set(dying.lost) == {TMUX_1, TMUX_2}  # its process is still being taken down
    back = live(TMUX_1, pid=999)
    after = recovery.advance(known, dying, [back], replace(HOSTS, tmux="11@2"), now=NOW + 90)
    assert set(after.lost) == {TMUX_2}
    closed = recovery.advance(known, after, [], replace(HOSTS, tmux="11@2"), now=NOW + 120)
    assert set(closed.lost) == {TMUX_2}  # closing it later does not bring it back to the list


def test_what_cannot_be_read_is_kept_and_old_losses_expire(known: core.Context) -> None:
    same = advanced(known, HOSTS, unreadable=[""])
    assert set(same.live) == {TMUX_1, TMUX_2, BG_1, BG_2}
    lost = advanced(known, REBOOTED)
    later = recovery.advance(known, lost, [], REBOOTED, now=NOW + 60 + recovery.KEEP_LOST)
    assert later.lost == {}


def test_keepalive_and_other_peoples_sessions_are_left_out(
    home: Path, fake_claude: FakeClaude
) -> None:
    ctx = configured(home, fake_claude, K1)
    keepalive.bind(ctx.paths, "k1", live(BG_1))
    book = recovery.advance(ctx, recovery.Book(), ALL, HOSTS, now=NOW)
    assert set(book.live) == {BG_2}  # no record for the tmux ones: someone's own claude


# --- the file and the hosts -----------------------------------------------------------------------


def test_the_book_survives_a_round_trip_and_a_broken_file_is_an_empty_one(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: HOSTS)
    recovery.look(known, ALL, now=NOW)
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: REBOOTED)
    book = recovery.look(known, [live(BG_1, pid=5)], now=NOW + 60)
    assert recovery.read(known) == book
    recovery.told(known, [TMUX_1])
    assert [u for u, x in recovery.read(known).lost.items() if x.told] == [TMUX_1]
    recovery.forget(known, [TMUX_1])
    assert set(recovery.read(known).lost) == {TMUX_2, BG_2}
    path = known.paths.state_dir / recovery.FILE
    huge = f'{{"at": {"9" * 400}, "live": [{{"uuid": "a\\u0000b", "pid": 1}}]}}'
    for text in (huge, "no json", "[]", '{"live": [1, {"uuid": 3}], "lost": [{}], "hosts": 4}'):
        path.write_text(text)
        assert recovery.read(known) == recovery.Book()


def test_hosts_are_read_and_an_unreadable_server_is_not_gone(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = known.paths.home / ".claude" / "daemon.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "startedAt": 8}))
    assert recovery.boot_id()
    assert recovery.look_at_hosts(known, HOSTS).daemons == {"": f"{os.getpid()}@8"}
    for half in ("", "{}", "[]"):
        lock.write_text(half)
        assert recovery.look_at_hosts(known, HOSTS).daemons == HOSTS.daemons
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    lock.write_text(json.dumps({"pid": gone.pid, "startedAt": 8}))  # left behind by a crash
    assert recovery.look_at_hosts(known, HOSTS).daemons == {"": ""}
    lock.unlink()
    assert recovery.look_at_hosts(known, HOSTS).daemons == {"": ""}

    def hung(_self: object) -> None:
        msg = "did not answer"
        raise CcError(msg)

    monkeypatch.setattr(core.tmux.Server, "info", hung)
    monkeypatch.setattr(recovery, "boot_id", lambda: "")
    seen = recovery.look_at_hosts(known, HOSTS)
    assert (seen.boot, seen.tmux) == (HOSTS.boot, HOSTS.tmux)


# --- the notification -----------------------------------------------------------------------------


def test_the_supervisor_notifies_once_per_loss_and_retries_a_failure(
    known: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[tuple[str, str]] = []
    broken = [True]

    def notify(title: str, message: str) -> None:
        if broken[0]:
            raise OSError
        shown.append((title, message))

    sup = supervise.Supervisor(known, online=lambda: True, notifier=notify)
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: HOSTS)
    sup.watch_running(ALL, {}, NOW)
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: REBOOTED)
    sup.watch_running([], {}, NOW + 15)
    assert sup._lost_retry == 0  # too early to tell anyone
    sup.watch_running([], {}, NOW + 45)
    broken[0] = False
    sup.watch_running([], {}, NOW + 60)
    assert shown == []  # not yet: a while after the failure
    later = NOW + 45 + supervise.NOTIFY_RETRY
    for wait in (0, 15, 30):
        sup.watch_running([], {}, later + wait)
    assert shown == [("4 sessions lost in a restart or a crash", "`ccs restore` brings them back")]


def test_every_tick_writes_down_what_runs(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    del fake_claude
    start(ctx, agents)
    supervise.Supervisor(ctx, online=lambda: True, notifier=lambda *_: None).tick()
    assert set(recovery.read(ctx).live) == {UUID}


# --- the command ----------------------------------------------------------------------------------


@pytest.fixture
def lost(known: core.Context, monkeypatch: pytest.MonkeyPatch) -> core.Context:
    """All four lost in a restart; TMUX_2 is a crew worker of TMUX_1's."""
    crew = sessions.Crew(TMUX_1, "session", 1, independent=False, spawned_at="", task="")
    sessions.update(known.paths, TMUX_2, lambda r: r and replace(r, crew=crew))
    recovery._write(known, advanced(known, REBOOTED))
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: REBOOTED)
    monkeypatch.setattr(core.Context, "load", lambda: known)
    monkeypatch.setattr(core, "read_sessions_tolerant", lambda *_a, **_k: ([], {}))
    monkeypatch.setattr(cli.time, "time", lambda: NOW + 120)
    monkeypatch.setattr(recovery, "GAP", 0)
    return known


@pytest.fixture
def resumed(lost: core.Context, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ids `ccs restore` resumes; the failures a test sets by id in `fails`."""
    del lost
    ids: list[str] = []

    def resume(
        _ctx: core.Context, ref: str, *, detach: bool, pacing: core.Pacing
    ) -> core.NewResult:
        assert detach
        del pacing
        ids.append(ref)
        if ref == BG_1:
            msg = "cannot resume s3: its directory /w is gone"
            raise CcError(msg)
        if ref == BG_2:
            msg = "START UNKNOWN"
            raise StartUnknownError(msg)
        return core.NewResult(live(ref), Path("/w"), Path("/l"), "RC connected", None, (), None)

    monkeypatch.setattr(core, "resume_session", resume)
    return ids


def test_the_list_shows_children_under_their_parent_and_starts_nothing_without_a_terminal(
    resumed: list[str],
) -> None:
    result = runner.invoke(cli.app, ["restore"])
    assert result.exit_code == 0, result.output
    names = [line.split()[1:3] for line in result.output.splitlines()[1:5]]
    at = names.index(["s1", "idle"])
    assert names[at + 1] == ["└", "s2"]
    assert "ccs restore --all" in result.output
    assert resumed == []


@pytest.mark.parametrize(
    ("argv", "typed", "wanted"),
    [
        (["--all"], "", {TMUX_1, BG_1, BG_2}),
        (["--all", "--crew"], "", {TMUX_1, TMUX_2, BG_1, BG_2}),
        (["s1", BG_1], "", {TMUX_1, BG_1}),
        ([], "\n", {TMUX_1, BG_1, BG_2}),
        ([], "all\n", {TMUX_1, TMUX_2, BG_1, BG_2}),
        ([], "1-2 4\n", None),
        ([], "none\n", set()),
    ],
)
def test_what_is_chosen_is_resumed(
    resumed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    typed: str,
    wanted: set[str] | None,
) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    runner.invoke(cli.app, ["restore", *argv], input=typed)
    if wanted is None:
        assert len(resumed) == 3
    else:
        assert set(resumed) == wanted
        assert len(resumed) == len(wanted)


def test_a_failure_stops_no_other_and_says_what_to_do_next(
    resumed: list[str], lost: core.Context
) -> None:
    result = runner.invoke(cli.app, ["restore", "--all", "--crew"])
    assert result.exit_code == 1, result.output
    assert len(resumed) == 4
    assert f"its directory /w is gone; next: `ccs resume {BG_1}`" in result.output
    assert "cannot tell whether it started; next: `ccs list`" in result.output
    assert "2 of 4 running" in result.output
    assert set(recovery.read(lost).lost) == {BG_1, BG_2}  # still offered
    resumed.clear()
    runner.invoke(cli.app, ["restore", "--all", "--crew"])
    assert set(resumed) == {BG_1, BG_2}  # a second run starts nothing twice


def test_forget_json_and_wrong_arguments(lost: core.Context, resumed: list[str]) -> None:
    listed = json.loads(runner.invoke(cli.app, ["restore", "--json"]).output)
    assert {row["session_id"] for row in listed} == {TMUX_1, TMUX_2, BG_1, BG_2}
    assert next(r for r in listed if r["session_id"] == TMUX_2)["parent"] == TMUX_1
    assert not any(x.told for x in recovery.read(lost).lost.values())  # a script's look
    runner.invoke(cli.app, ["restore"])
    assert all(x.told for x in recovery.read(lost).lost.values())  # seen: no notification
    assert "no lost session 'zzz'" in runner.invoke(cli.app, ["restore", "zzz"]).output
    assert runner.invoke(cli.app, ["restore", "s1", "--all"]).exit_code == 2
    assert runner.invoke(cli.app, ["restore", "--crew"]).exit_code == 2
    assert runner.invoke(cli.app, ["restore", "--json", "--forget"]).exit_code == 2
    assert "forgot 1" in runner.invoke(cli.app, ["restore", "--forget", "s1"]).output
    recovery.forget(lost, [BG_1, BG_2])
    assert "only crew workers were lost (1)" in runner.invoke(cli.app, ["restore", "--all"]).output
    assert "forgot 1" in runner.invoke(cli.app, ["restore", "--forget"]).output
    assert "no lost sessions" in runner.invoke(cli.app, ["restore"]).output
    assert resumed == []


@pytest.mark.parametrize("text", ["0", "5", "3-2", "x", "1,,x"])
def test_a_choice_that_is_not_on_the_list_is_refused(lost: core.Context, text: str) -> None:
    with pytest.raises(CcError, match="is not one of 1 to 4"):
        recovery.choose(text, recovery.items(lost, recovery.read(lost)))


def test_two_lost_sessions_with_one_name_need_an_id(lost: core.Context) -> None:
    sessions.update(lost.paths, BG_1, lambda r: r and replace(r, name="s1"))
    shown = recovery.items(lost, recovery.read(lost))
    with pytest.raises(CcError, match="names 2 lost sessions"):
        recovery.find(lost, recovery.read(lost), ["s1"], shown)
    assert [i.seen.uuid for i in recovery.find(lost, recovery.read(lost), [BG_1[:8]], shown)] == [
        BG_1
    ]


def test_a_signed_out_account_is_reported_and_the_others_are_restored(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(home)
    (home / SUB2_DIR).mkdir(exist_ok=True)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    monkeypatch.setattr(recovery, "_signed_out", lambda _ctx, account: account == "sub2")
    used: list[tuple[str, str]] = []

    def resume(ctx: core.Context, ref: str, **_: object) -> core.NewResult:
        used.append((ctx.only, ref))
        return core.NewResult(live(ref), Path("/w"), Path("/l"), "RC connected", None, (), None)

    monkeypatch.setattr(core, "resume_session", resume)
    items = [
        recovery.Item(recovery.Seen(u, "n", "/w", a, "tmux", 1, "idle"), NOW, "", child=False)
        for u, a in ((TMUX_1, "sub2"), (TMUX_2, "sub1"))
    ]
    book = recovery.Book(lost={i.seen.uuid: recovery.Lost(i.seen, NOW, NOW) for i in items})
    limited = replace(ctx, only="sub1")
    shown = recovery.items(limited, book)
    assert [i.seen.uuid for i in shown] == [TMUX_2]
    with pytest.raises(CcError, match="is on sub2, not sub1"):
        recovery.find(limited, book, [TMUX_1], shown)
    results = recovery.restore(ctx, items, lambda _: None, gap=0)
    assert [(r.ok, r.next_step) for r in results] == [(False, "ccs account login sub2"), (True, "")]
    assert used == [("sub1", TMUX_2)]


def test_a_lost_tmux_session_comes_back_as_it_was(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    found = core.read_sessions(ctx, include_all=True)
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: HOSTS)
    recovery.look(ctx, found)
    pid = found[0].pid
    core.stop_session(ctx, "t1", pacing=PACE)
    (ctx.paths.state_dir / "crew" / "events.jsonl").unlink()  # as if it had died, not been stopped
    monkeypatch.setattr(recovery, "look_at_hosts", lambda _ctx, _before: REBOOTED)
    (item,) = recovery.items(ctx, recovery.look(ctx, core.read_sessions(ctx, include_all=True)))
    assert (item.seen.uuid, item.seen.pid) == (UUID, pid)
    (result,) = recovery.restore(ctx, [item], lambda _: None, gap=0, pacing=PACE)
    assert result.ok, result.text
    (back,) = core.read_sessions(ctx, include_all=False)
    assert (back.session_id, back.name, back.cwd) == (UUID, "t1", item.seen.cwd)
    assert sessions.read(ctx.paths)[UUID].backend == sessions.TMUX
    assert recovery.read(ctx).lost == {}
    calls = fake_claude.tools.root / "tmux_calls.txt"
    assert "new-session" in calls.read_text()
    typed = [c for c in calls.read_text().splitlines() if "send-keys -" in c or "paste-buffer" in c]
    assert typed == []  # nothing is sent to it
    (again,) = recovery.restore(ctx, [item], lambda _: None, gap=0, pacing=PACE)
    assert (again.ok, again.text) == (True, "already running")
