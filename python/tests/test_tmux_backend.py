"""Issue #13 PR 2: the tmux backend, end to end over the fake tmux (which really runs the pane).

The fake `tmux` runs each pane's command for real, so `ccs _exec` execs the fake `claude`, which
registers itself as an interactive session for as long as it runs (`tests/fake_claude.py`).
"""

import contextlib
import dataclasses
import json
import os
import signal
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, mcp_server, picker, registry, sessions
from agent_sessions.claude import process_tree, screen, tmux, view
from agent_sessions.config import NewDefaults, config_path
from agent_sessions.errors import AttachUnknownError, CcError, SourceUnreadableError
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture
from tests.test_cli import runner
from tests.test_core_new import CONNECTED, LINK, OTHER_LINK
from tests.test_mcp import about, call, rows_of, same_row

UUID = "00000000-0000-4000-8000-0000000000e1"
NAME = tmux.session_name(UUID)
PACE = core.Pacing(rc_wait=3.0, find_wait=20.0, poll=0.05, confirm_wait=3.0, stop_wait=10.0)


def capture_of(fixture: str, extra: str = "") -> str:
    """A recording as `capture-pane -e` prints it: rows, faint cells in SGR 2."""
    rendered = screen.render(screen_fixture(fixture).read_bytes())
    out = []
    for row, dim in zip(rendered.rows(), rendered.faint(), strict=True):
        out.append("".join(f"\x1b[2m{c}\x1b[0m" if i in dim else c for i, c in enumerate(row)))
    return extra + "\n".join(out) + "\n"


@pytest.fixture
def agents(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Path]:
    """The agents server's socket directory (0700), a fixed uuid, a claude that connects RC."""
    yield from agents_server(fake_claude, monkeypatch, tmp_path)


def agents_server(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Path]:
    """The body of the `agents` fixture, for another test module's own fixture."""
    monkeypatch.setenv("CCS_FAKE_PS_REAL", "1")
    monkeypatch.setattr(tmux, "TIMEOUT", 20.0)  # the fake tmux is a python script: slow under load
    fake_claude.tools.tmux_dir.mkdir(parents=True, exist_ok=True)
    fake_claude.tools.tmux_dir.chmod(0o700)
    monkeypatch.setattr(core, "mint_uuid", lambda: UUID)
    fake_claude.set("interactive", debug_lines=CONNECTED)
    screens = fake_claude.root / "screens"
    screens.mkdir()
    (screens / f"{UUID}.txt").write_text(capture_of("real_idle", f"{OTHER_LINK}\n"))
    (screens / f"{UUID}.after.txt").write_text(capture_of("real_midturn_bash"))
    work = tmp_path / "work"
    work.mkdir()
    yield work
    spawned = fake_claude.tools.root / "tmux_spawned.txt"
    for line in spawned.read_text().split() if spawned.exists() else []:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(line), signal.SIGKILL)


def start(ctx: core.Context, work: Path, **extra: object) -> core.NewResult:
    request = core.NewRequest(dir=str(work), name="t1", detach=True, backend="tmux")
    for key, value in extra.items():
        request = core.replace(request, **{key: value})  # pyrefly: ignore[bad-argument-type] shorthand
    return core.new_session(ctx, request, PACE)


def claude_call(
    fake: FakeClaude, flag: str = "--session-id"
) -> tuple[list[str], dict[str, object]]:
    """The last interactive claude the fake ran with `flag` first: its argv and the call."""
    found = [
        ([str(word) for word in call["argv"]], call)
        for call in fake.calls()
        if isinstance(call["argv"], list) and call["argv"][:1] == [flag]
    ]
    assert found, f"no claude {flag} call"
    return found[-1]


def state(fake: FakeClaude) -> dict[str, object]:
    loaded: dict[str, object] = json.loads((fake.tools.root / "tmuxstate.json").read_text())
    return loaded


def pane_pid(fake: FakeClaude) -> int:
    panes = state(fake)["panes"]
    assert isinstance(panes, list)
    return int(panes[0]["pid"])


# --- new, observe, list ---------------------------------------------------------------------------


def test_a_session_cannot_restart_itself(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """Even with --force: closing its pane would kill the ccs that has yet to start it again."""
    start(ctx, agents)
    pid = pane_pid(fake_claude)
    fake_claude.tools.ps_table(
        f"    1     0 launchd\n {pid}     1 claude\n {os.getpid()}  {pid} sh\n"
    )
    with pytest.raises(CcError, match="this ccs runs inside t1"):
        core.restart_session(ctx, "t1", force=True, pacing=PACE)
    assert pane_pid(fake_claude) == pid


def test_new_tmux_runs_claude_in_a_pane_as_its_own_process(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    result = start(ctx, agents)
    assert result.session.session_id == UUID
    assert result.session.kind == "interactive"
    assert result.session.pid == pane_pid(fake_claude)  # `_exec` exec'd claude: the pane's pid
    assert result.outcome == "RC connected"
    assert result.link == LINK
    assert result.attach is None  # detached
    record = sessions.read(ctx.paths)[UUID]
    assert (record.backend, record.name, record.dir) == ("tmux", "t1", str(agents.resolve()))
    argv, _ = claude_call(fake_claude)
    assert argv[:2] == ["--session-id", UUID]
    assert "--remote-control=t1" in argv
    assert argv[argv.index("--debug-file") + 1] == str(ctx.paths.debug_log(UUID))
    calls = (fake_claude.tools.root / "tmux_calls.txt").read_text()
    assert f"new-session -d -s {NAME}" in calls
    assert "remain-on-exit failed" in calls
    assert f"@agents_uuid {UUID}" in calls
    assert "bind-key -n C-z if-shell -F #{@agents_uuid} detach-client send-keys C-z" in calls


def test_the_pane_never_inherits_the_servers_claude_identity(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_JOB_DIR"):
        monkeypatch.setenv(name, "the-caller")
    start(ctx, agents)
    _, call = claude_call(fake_claude)
    assert call["claude_env"] == []  # nothing that names a Claude session reached claude
    assert call["config_dir"] is None  # no [accounts]: the caller's dir is never passed on


def test_observe_and_list_see_it_on_tmux(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    seen = core.observe(ctx, UUID)
    assert seen.where is core.Where.TMUX
    assert seen.pane is not None
    listing = core.list_sessions(ctx)
    row = next(r for r in listing.rows if r.session.session_id == UUID)
    assert (row.backend, row.where, row.managed) == ("tmux", "tmux", True)
    assert listing.sources["tmux:agents"] == "ok"
    assert picker.live_here(row)
    lines = picker.lines(listing)
    shown = next(line for line in lines if f"\t{UUID}\t" in line)
    assert shown.split("\t")[3] == picker.SCREEN
    assert "backend  tmux" in shown
    assert "enter: attach (Ctrl+Z or prefix+d leaves; Shift+Ctrl+Z or Ctrl+\\ opens view)" in shown
    live = core.completion_candidates(core.CompletionKind.LIVE, "t", load=lambda: ctx)
    assert [value for value, _ in live] == ["t1"]
    del fake_claude


def test_a_live_pane_with_no_claude_record_is_cannot_tell(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    for path in (fake_claude.root / "interactive").glob("*.json"):
        path.unlink()  # claude has not registered (yet): the pane still runs
    seen = core.observe(ctx, UUID)
    assert seen.where is core.Where.UNKNOWN
    assert "claude lists no record" in seen.why
    with pytest.raises(SourceUnreadableError, match="cannot tell"):
        core.resume_session(ctx, UUID, detach=True, pacing=PACE)


def test_a_claude_that_dies_at_once_fails_the_start_with_its_screen(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    fake_claude.set("interactive", rc=3)
    with pytest.raises(CcError, match="exited 3 right after starting"):
        start(ctx, agents)
    assert UUID not in sessions.read(ctx.paths)


# --- stop, resume, restart ------------------------------------------------------------------------


@pytest.mark.parametrize("chosen", [False, True], ids=["by-ref", "chosen-row"])
def test_stopping_a_tmux_session_with_a_child_stops_the_child_then_the_pane(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, chosen: bool
) -> None:
    """The root's own lock is held through the cascade: the ordinary stop still goes through."""
    start(ctx, agents)
    # A different pane name than the root's (the first 12 hex digits name it), spelled in two parts
    # so the synthetic-fixture scan, which only knows the 00000000 block, does not take it for real.
    child = "11111111-1111-4000-8000-" + "0000000000c1"
    crew = sessions.Crew(UUID, "session", 1, False, "now", "task")
    sessions.update(ctx.paths, child, lambda _: sessions.Record("bg", "/", "kid", crew=crew))
    jobs: list[dict[str, object]] = [
        {
            "kind": "background",
            "id": "0c0c0c0c",
            "sessionId": child,
            "name": "kid",
            "cwd": "/",
            "pid": os.getpid(),  # a process that runs: only the fake `claude stop` ends it for `ps`
            "status": "idle",
            "state": "blocked",
            "startedAt": 1_700_000_000_000,
        }
    ]
    fake_claude.agents(jobs)
    fake_claude.agents(jobs, include_all=True)
    row = next(r for r in core.read_sessions(ctx, include_all=False) if r.session_id == UUID)
    result = core.StopResult()
    found = core.Chosen(row) if chosen else None
    stopped = core.stop_session(ctx, "t1", pacing=PACE, result=result, found=found)
    assert stopped.session_id == UUID
    assert (result.stopped, result.skipped, result.failed) == ([child, UUID], [], []), result.failed
    assert state(fake_claude)["panes"] == []
    stops = [a for a in fake_claude.argvs() if a[0] == "stop"]
    assert [a[1] for a in stops] == ["0c0c0c0c"]  # the child, through claude, before the pane went


def test_a_chosen_tmux_row_whose_pane_is_gone_is_refused(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    row = next(r for r in core.read_sessions(ctx, include_all=False) if r.session_id == UUID)
    core.stop_session(ctx, "t1", pacing=PACE)  # the pane is closed meanwhile
    with pytest.raises(CcError, match="has ended since it was chosen"):
        core.stop_session(ctx, UUID, pacing=PACE, found=core.Chosen(row))


def test_a_chosen_tmux_row_restarted_since_is_refused_and_nothing_is_stopped(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """The pane was stopped and resumed (a new process, same conversation) after it was chosen."""
    start(ctx, agents)
    child = "11111111-1111-4000-8000-" + "0000000000c1"
    crew = sessions.Crew(UUID, "session", 1, False, "now", "task")
    sessions.update(ctx.paths, child, lambda _: sessions.Record("bg", "/", "kid", crew=crew))
    row = next(r for r in core.read_sessions(ctx, include_all=False) if r.session_id == UUID)
    core.stop_session(ctx, "t1", pacing=PACE)
    core.resume_session(ctx, "t1", detach=True, pacing=PACE)
    new_pid = pane_pid(fake_claude)
    assert new_pid != row.pid
    jobs: list[dict[str, object]] = [
        {
            "kind": "background",
            "id": "0c0c0c0c",
            "sessionId": child,
            "name": "kid",
            "cwd": "/",
            "pid": os.getpid(),
            "status": "idle",
            "state": "blocked",
            "startedAt": 1_700_000_000_000,
        }
    ]
    fake_claude.agents(jobs)
    fake_claude.agents(jobs, include_all=True)
    before = [a for a in fake_claude.argvs() if a[0] == "stop"]
    with pytest.raises(CcError, match="replaced since it was chosen"):
        core.stop_session(ctx, UUID, pacing=PACE, found=core.Chosen(row))
    assert [a for a in fake_claude.argvs() if a[0] == "stop"] == before  # the child is left alone
    assert pane_pid(fake_claude) == new_pid  # and so is the new process


def test_a_chosen_bg_root_that_is_a_tmux_pane_now_is_refused_before_its_children(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """The chat was moved to tmux after the caller chose its bg job: nothing is stopped.

    By name there is nothing to refuse: the name now resolves to the pane, an ordinary stop.
    """
    start(ctx, agents)
    child = "11111111-1111-4000-8000-" + "0000000000c1"
    crew = sessions.Crew(UUID, "session", 1, False, "now", "task")
    sessions.update(ctx.paths, child, lambda _: sessions.Record("bg", "/", "kid", crew=crew))
    jobs: list[dict[str, object]] = [
        {
            "kind": "background",
            "id": "0c0c0c0c",
            "sessionId": child,
            "name": "kid",
            "cwd": "/",
            "pid": os.getpid(),
            "status": "idle",
            "state": "blocked",
            "startedAt": 1_700_000_000_000,
        }
    ]
    fake_claude.agents(jobs)
    fake_claude.agents(jobs, include_all=True)
    old_bg_job = core.Session("background", "0a0a0a0a", UUID, "t1", "/", 1001, "idle", None, 1, "")
    with pytest.raises(CcError, match="also runs as"):
        core.stop_session(ctx, UUID, pacing=PACE, found=core.Chosen(old_bg_job))
    assert not [a for a in fake_claude.argvs() if a[0] == "stop"]  # the child was left alone
    assert pane_pid(fake_claude)  # and the pane is still there


def test_stop_then_resume_in_a_new_pane_with_the_same_conversation(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    first = pane_pid(fake_claude)
    stopped = core.stop_session(ctx, "t1", pacing=PACE)
    assert stopped.session_id == UUID
    assert state(fake_claude)["panes"] == []  # the dead pane (exit 143) was removed
    assert core.observe(ctx, UUID).where is core.Where.STOPPED
    listing = core.list_sessions(ctx, include_all=True)
    row = next(r for r in listing.rows if r.session.session_id == UUID)
    assert (row.session.state.value, row.backend, row.managed) == ("stopped", "tmux", True)
    assert "stopped·tmux" in next(line for line in picker.lines(listing) if f"\t{UUID}\t" in line)
    resumable = core.completion_candidates(core.CompletionKind.RESUMABLE, "", load=lambda: ctx)
    assert any(value == "t1" for value, _ in resumable)
    result = core.resume_session(ctx, "t1", detach=True, pacing=PACE)
    assert result.session.session_id == UUID
    assert pane_pid(fake_claude) != first
    resumed, _ = claude_call(fake_claude, "--resume")
    assert resumed[:2] == ["--resume", UUID]


def test_restart_on_tmux_is_a_stop_and_a_start(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    first = pane_pid(fake_claude)
    result = core.restart_session(ctx, "t1", pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert result.session.session_id == UUID
    assert pane_pid(fake_claude) != first
    with pytest.raises(CcError, match="heal is bg-only; `ccs restart t1`"):
        core.heal_session(ctx, "t1", pacing=PACE)


# --- attach, peek, send ---------------------------------------------------------------------------


def test_attach_from_a_terminal_from_inside_and_from_another_tmux(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    monkeypatch.delenv("TMUX", raising=False)
    plain = core.attach_target(ctx, "t1")
    assert plain.argv[-3:] == ["attach-session", "-t", f"={NAME}"]
    assert not plain.switch
    server = core.agents_server(ctx)
    monkeypatch.setenv("TMUX", f"{server.socket},1,0")
    inside = core.attach_target(ctx, NAME)
    assert inside.switch
    assert inside.argv[-3:] == ["switch-client", "-t", f"={NAME}"]
    other = fake_claude.tools.tmux_server("work")
    monkeypatch.setenv("TMUX", f"{other},1,0")
    with pytest.raises(CcError, match="inside another tmux server"):
        core.attach_target(ctx, "t1")
    nested = core.attach_target(ctx, "t1", nest=True)
    assert nested.env is not None
    assert "TMUX" not in nested.env
    monkeypatch.setenv("TMUX", f"{agents}/gone,1,0")  # a dead socket counts as no tmux
    assert not core.attach_target(ctx, UUID).switch


def test_peek_and_send_go_through_the_pane(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    peeked = core.peek(ctx, "t1")
    assert peeked.view.kind == view.IDLE
    result = core.send_message(ctx, "t1", core.SendRequest(text="line one\nline two"), PACE)
    assert result.confirmed_by == "input empty + busy"
    panes = state(fake_claude)["panes"]
    assert isinstance(panes, list)
    typed = (fake_claude.tools.root / f"tmux_typed_{panes[0]['id']}.txt").read_bytes()
    assert typed == b"\x1b[200~line one\nline two\x1b[201~\r"


def test_send_refuses_while_a_client_is_attached_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """Issue #79: the gate reads the tmux clients the listing reads, and says where they run."""
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_one.txt")
    with pytest.raises(CcError, match=r"a terminal is attached to t1 in tmux \(iTerm, pid 4001\)"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    calls = (fake_claude.tools.root / "tmux_calls.txt").read_text()
    assert calls.count("list-clients") == 1
    with_tmux_clients(fake_claude, "tmux_clients_none.txt")
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    assert sent.text == "hi"


def test_send_refuses_when_the_tmux_clients_cannot_be_read_unless_forced(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    (fake_claude.tools.root / "tmux_clients_fail.txt").write_text("server exited unexpectedly\n")
    with pytest.raises(AttachUnknownError, match="cannot tell whether a terminal is attached"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hi", force=True), PACE)
    assert sent.text == "hi"


# --- ATTACHED for a tmux-backed session (issue #79) -----------------------------------------------

# The recorded clients' parents: 4001 under iTerm's zsh, 4002 under VS Code's, 4100 anywhere.
CLIENT_PARENTS = " 4001   301 tmux\n 4002   401 tmux\n 4100   301 tmux\n"


def with_tmux_clients(fake: FakeClaude, fixture: str) -> None:
    """The agents server's `list-clients` answers with a recorded output; its clients placed."""
    fake.tools.ps_table((FIXTURES / "ps_table.txt").read_text() + CLIENT_PARENTS)
    (fake.tools.root / "tmux_clients.txt").write_text((FIXTURES / fixture).read_text())


def tmux_row(ctx: core.Context) -> core.Row:
    return next(r for r in core.list_sessions(ctx).rows if r.session.session_id == UUID)


CASES = [
    ("tmux_clients_one.txt", [{"pid": 4001, "where": "iTerm"}], "iterm"),
    (
        "tmux_clients_two.txt",
        [{"pid": 4001, "where": "iTerm"}, {"pid": 4002, "where": "VS Code"}],
        "iterm+vscode",
    ),
    ("tmux_clients_none.txt", [], "-"),
]


@pytest.mark.parametrize("case", CASES, ids=["one", "two", "none"])
def test_a_tmux_session_lists_its_tmux_clients_the_same_everywhere(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    case: tuple[str, list[dict[str, object]], str],
) -> None:
    fixture, attached, cell = case
    start(ctx, agents)
    with_tmux_clients(fake_claude, fixture)
    row = tmux_row(ctx)
    assert (row.where, core.attached_cell(row.attached)) == ("tmux", cell)
    listed = rows_of(json.loads(runner.invoke(cli.app, ["list", "--json"]).output))
    cli_row = next(r for r in listed if r["session_id"] == UUID)
    mcp_row = next(r for r in rows_of(call("list_sessions")) if r["session_id"] == UUID)
    same_row(cli_row, mcp_row)
    assert cli_row["attached"] == attached
    table = runner.invoke(cli.app, ["list", "--plain"]).output
    line = next(x for x in table.splitlines() if " t1 " in f" {x} ")
    assert f" {cell} " in f" {line} "
    shown = ", ".join(f"{c['where']} (pid {c['pid']})" for c in attached) or "nobody"
    assert f"attached {shown}" in picker.card(row)


def test_one_list_clients_per_listing(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_two.txt")
    calls = fake_claude.tools.root / "tmux_calls.txt"
    before = calls.read_text().count("list-clients")
    core.list_sessions(ctx)
    assert calls.read_text().count("list-clients") == before + 1


def test_unreadable_tmux_clients_are_never_nobody(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_one.txt")
    (fake_claude.tools.root / "tmux_clients_fail.txt").write_text("server exited unexpectedly\n")
    listing = core.list_sessions(ctx)
    row = next(r for r in listing.rows if r.session.session_id == UUID)
    assert (row.attached, core.attached_cell(row.attached)) == (None, "?")
    assert row.as_dict()["attached"] is None
    status = listing.sources[registry.TMUX_CLIENTS_SOURCE]
    assert status.startswith("cannot read: tmux list-clients on agents exited 1")
    result = runner.invoke(cli.app, ["list", "--plain"])
    assert result.exit_code == 2
    assert "(tmux clients) cannot read" in result.output


def test_no_process_table_is_never_nobody_attached_in_tmux(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    with_tmux_clients(fake_claude, "tmux_clients_one.txt")
    calls = fake_claude.tools.root / "tmux_calls.txt"
    before = calls.read_text().count("list-clients")

    def fail() -> process_tree.ProcessTable:
        msg = "cannot read: ps hung"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(process_tree, "read_process_table", fail)
    row = tmux_row(ctx)
    assert (row.attached, core.attached_cell(row.attached)) == (None, "?")
    assert calls.read_text().count("list-clients") == before


def test_only_background_sessions_never_read_tmux_clients(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("agents")
    assert core.list_sessions(ctx).rows
    calls = fake_claude.tools.root / "tmux_calls.txt"
    assert "list-clients" not in (calls.read_text() if calls.exists() else "")


def test_list_exits_zero_with_no_tmux_session_and_failing_list_clients(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("agents")
    (fake_claude.tools.root / "tmux_clients_fail.txt").write_text("server exited unexpectedly\n")
    result = runner.invoke(cli.app, ["list", "--plain"])
    assert result.exit_code == 0, result.output


def test_no_agents_server_is_no_clients(fake_claude: FakeClaude) -> None:
    assert tmux.Server.named("absent", fake_claude.tools.tmux_dir).clients() == {}
    fake_claude.tools.tmux_server("dead")  # a socket with no server behind it
    fake_claude.tools.tmux_dir.chmod(0o700)
    assert tmux.Server.named("dead", fake_claude.tools.tmux_dir).clients() == {}


def test_list_clients_is_parsed_by_session() -> None:
    two = tmux.parse_clients((FIXTURES / "tmux_clients_two.txt").read_text())
    assert two == {
        "main": (tmux.Client(4100, "/dev/ttys009"),),
        NAME: (tmux.Client(4001, "/dev/ttys004"), tmux.Client(4002, "/dev/ttys007")),
    }
    assert tmux.parse_clients("my work 12 /dev/ttys001\nnot a client\n") == {
        "my work": (tmux.Client(12, "/dev/ttys001"),)
    }
    assert tmux.parse_clients("") == {}


def test_a_client_with_no_tty_has_an_empty_one() -> None:
    assert tmux.parse_clients("name 123 \n") == {"name": (tmux.Client(123, ""),)}


# --- the CLI, MCP, doctor -------------------------------------------------------------------------


def test_claude_starts_in_the_launch_folder_when_tmux_ignores_c(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("CCS_FAKE_TMUX_PANE_DIR", str(elsewhere))
    start(ctx, agents)
    _, call = claude_call(fake_claude)
    assert call["cwd"] == str(agents.resolve())


def test_exec_moves_into_its_folder_and_sets_pwd(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # restored after the test: `_exec --cwd` changes this process's
    work = (tmp_path / "work").resolve()
    work.mkdir()
    monkeypatch.setenv("PWD", "/gone")
    ran: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, env: ran.append((argv, env)))
    out = CliRunner().invoke(cli.app, ["_exec", "--cwd", str(work), "--", "/bin/claude"])
    assert out.exit_code == 0, out.output
    assert Path.cwd() == work
    assert ran[0][1]["PWD"] == str(work)
    del fake_claude


def test_exec_refuses_a_folder_that_is_gone(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    ran: list[list[str]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, _env: ran.append(argv))
    gone = tmp_path / "gone"
    out = CliRunner().invoke(cli.app, ["_exec", "--cwd", str(gone), "--", "/bin/claude"])
    assert out.exit_code != 0
    assert f"cannot start claude in {gone}" in out.output
    assert not ran
    del fake_claude


def test_tmux_runs_from_its_socket_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    folder = tmp_path / "sockets"
    folder.mkdir(mode=0o700)
    seen: list[object] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs["cwd"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    tmux.Server(folder / "agents").run("list-panes")
    assert seen == [folder]


def test_exec_rebuilds_the_environment_then_becomes_claude(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_JOB_DIR", "/x")
    ran: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, env: ran.append((argv, env)))
    out = CliRunner().invoke(cli.app, ["_exec", "--", "/bin/claude", "--session-id", UUID])
    assert out.exit_code == 0, out.output
    argv, env = ran[0]
    assert argv == ["/bin/claude", "--session-id", UUID]
    assert "CLAUDECODE" not in env
    assert "CLAUDE_JOB_DIR" not in env
    del fake_claude


def test_mcp_starts_bg_by_default_and_tmux_when_asked(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del ctx
    new_session = core.new_session
    monkeypatch.setattr(core, "new_session", lambda ctx, request: new_session(ctx, request, PACE))
    data = mcp_server.new_session(str(agents), name="t1", backend="tmux", trust=True)
    assert data["backend"] == "tmux"
    assert data["session_id"] == UUID
    assert data["id"] is None
    del fake_claude


def test_doctor_reports_the_agents_server(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    report = core.doctor(ctx)
    assert "tmux -L agents: not running" in report.lines
    start(ctx, agents)
    lines = core.doctor(ctx).lines
    assert any(
        line.startswith("tmux -L agents: ") and "1 managed session(s)" in line for line in lines
    )
    # The fake server answers pid 4242.
    assert any("tmux -L agents: " in line and "pid 4242, up " in line for line in lines)
    del fake_claude


def test_new_backend_comes_from_the_config_and_falls_back_without_tmux(
    home: Path, fake_claude: FakeClaude, agents: Path
) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text('[new]\nbackend = "tmux"\n')
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    fake_claude.tools.remove("tmux")
    notes: list[str] = []
    assert core._backend_for(ctx, core.NewRequest(), notes) == "bg"
    assert notes == ["no tmux on PATH: starting it in the background (bg) instead"]
    with pytest.raises(CcError, match="--tmux needs tmux on PATH"):
        core._backend_for(ctx, core.NewRequest(backend="tmux"), [])
    del agents


def test_config_refuses_an_unknown_backend_or_socket(home: Path) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True)
    path.write_text('[new]\nbackend = "screen"\n')
    with pytest.raises(CcError, match=r'new\.backend = .screen. must be "bg" or "tmux"'):
        core.load_config(home)
    path.write_text('[tmux]\nsocket = "a/b"\n')
    with pytest.raises(CcError, match=r"tmux\.socket"):
        core.load_config(home)


def test_a_socket_directory_that_is_not_yours_alone_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "tmux-0"
    folder.mkdir()
    folder.chmod(0o755)
    server = tmux.Server(folder / "agents")
    with pytest.raises(SourceUnreadableError, match="must be yours alone"):
        server.check_owner()
    folder.chmod(0o700)
    server.check_owner()
    link = tmp_path / "link"
    link.symlink_to(folder)
    with pytest.raises(SourceUnreadableError, match="not a plain directory"):
        tmux.Server(link / "agents").check_owner()


def test_the_package_default_is_tmux() -> None:
    field = next(f for f in dataclasses.fields(NewDefaults) if f.name == "backend")
    assert field.default == "tmux"


def test_keepalive_and_a_bg_restart_stay_on_bg_whatever_the_default(
    home: Path, fake_claude: FakeClaude, agents: Path
) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text('[new]\nbackend = "tmux"\n')
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    session = core.parse_agents(json.dumps([{"kind": "background", "id": "0a0a0a0a",
        "sessionId": UUID, "name": "t1", "cwd": str(agents)}]))[0]  # fmt: skip
    assert core._replacement(ctx, session, None).backend == "bg"
    notes: list[str] = []
    assert core._backend_for(ctx, core.NewRequest(), notes) == "tmux"
    assert core._backend_for(ctx, core.NewRequest(backend="bg"), notes) == "bg"


def test_a_tmux_row_is_the_same_in_list_json_mcp_and_per_session_results(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """Parity (issue #59) for a session on tmux: its BACKEND comes from the row everywhere."""
    start(ctx, agents)
    listed = rows_of(json.loads(runner.invoke(cli.app, ["list", "--json"]).output))
    cli_row = next(r for r in listed if r["session_id"] == UUID)
    mcp_row = next(r for r in rows_of(call("list_sessions")) if r["session_id"] == UUID)
    same_row(cli_row, mcp_row)
    assert (mcp_row["backend"], mcp_row["where"]) == ("tmux", "tmux")
    rest, row = about(call("peek", session="t1"))
    same_row(cli_row, row)
    assert rest["backend"] == "tmux"
    del fake_claude


# --- a client running inside the agents server's own pane (issue #88) ---------------------------

PANE_READS_PER_LISTING = 2  # what a listing reads today (measured before the fix)


def attach_from_pane(fake: FakeClaude, pane: int) -> None:
    """A live background session `0a0a0a0a` with a `claude attach` client (3010) under `pane`."""
    fake.agents(fixture_json("agents_live.json"))
    fake.tools.ps_table(
        (FIXTURES / "ps_table.txt").read_text() + f" {pane} 1 claude\n 3010 {pane} claude\n"
    )
    fake.tools.ps_args(
        (FIXTURES / "ps_args.txt").read_text() + " 3010 /opt/homebrew/bin/claude attach 0a0a0a0a\n"
    )


def test_a_client_in_a_pane_of_the_agents_server_is_placed_there(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """Placed as that server, with the same tmux calls as before: the pane read is reused."""
    start(ctx, agents)
    attach_from_pane(fake_claude, pane_pid(fake_claude))
    calls = fake_claude.tools.root / "tmux_calls.txt"
    before = calls.read_text()
    listed = {row.session.ref: row for row in core.list_sessions(ctx).rows}
    assert listed["0a0a0a0a"].as_dict()["attached"] == [{"pid": 3010, "where": "tmux:agents"}]
    assert calls.read_text()[len(before) :].count("list-panes") == PANE_READS_PER_LISTING


def test_the_placement_uses_the_configured_server_name(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text('[tmux]\nsocket = "custom"\n')
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    fake_claude.tools.tmux_server("custom")
    pane = tmux.Pane("%1", 3999, False, None, 0, "", 80, 24, "somewhere")
    monkeypatch.setattr(tmux.Server, "panes", lambda _server: (pane,))
    attach_from_pane(fake_claude, 3999)
    listed = {row.session.ref: row for row in core.list_sessions(ctx).rows}
    assert listed["0a0a0a0a"].as_dict()["attached"] == [{"pid": 3010, "where": "tmux:custom"}]


def test_an_unreadable_agents_server_still_lists_and_says_so(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(ctx, agents)
    attach_from_pane(fake_claude, pane_pid(fake_claude))

    def fail(_server: tmux.Server) -> list[tmux.Pane]:
        msg = "cannot read: tmux went away"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(tmux.Server, "panes", fail)
    listing = core.list_sessions(ctx)
    assert listing.sources["tmux:agents"] == "cannot read: tmux went away"
    demo = next(r for r in listing.rows if r.session.ref == "0a0a0a0a")
    assert demo.as_dict()["attached"] == [{"pid": 3010, "where": "Unknown"}]
