"""`ccs --account NAME COMMAND` (what a `cli_alias` such as `cc1` runs), over two accounts.

`sub1` is the home account and `sub2` another directory, as in the accounts tests.
"""

import json
import re
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import typer
from typer.core import TyperGroup, TyperOption
from typer.testing import CliRunner

from agent_sessions import account_ops, aliases, cli, core, picker, root_options, sessions
from agent_sessions.claude import tmux
from agent_sessions.crew import mailbox
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from agent_sessions.root_options import USES, Use
from tests.conftest import FakeClaude
from tests.test_accounts_core import CONFIG, SUB2_DIR, agents_on, arm_sub2, auth, write_config
from tests.test_core_new import FAST, arm, record

runner = CliRunner()
CC1 = ["--account", "sub1"]  # what the cc1 shim puts first
ONE = "00000000-0000-4000-8000-000000000901"
TWO = "00000000-0000-4000-8000-000000000902"
KEEPALIVE = """
[[keepalive]]
key = "watch"
name = "watcher"
dir = "~"
permission = "settings"
account = "sub2"
"""


@pytest.fixture(autouse=True)
def _outside_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


@pytest.fixture
def multi(fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch) -> core.Context:
    """Both accounts logged in and pinned; no terminal unless a test says so."""
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)
    write_config(home, CONFIG + KEEPALIVE)
    auth(fake_claude, home, "home")
    auth(fake_claude, home, SUB2_DIR)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    for name in ("sub1", "sub2"):
        account_ops.account_status(ctx, name)
    monkeypatch.chdir(home)
    return ctx


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)


def on_both(fake: FakeClaude, **extra: object) -> None:
    """A session on each account, `one` on sub1 and `two` on sub2, and a `both` on each."""
    sub1 = [
        record("one", **{"id": "11111111", "sessionId": ONE, "pid": 901, **extra}),
        record(
            "both",
            **{"id": "33333333", "sessionId": ONE.replace("901", "903"), "pid": 903, **extra},
        ),
    ]
    sub2 = [
        record("two", **{"id": "22222222", "sessionId": TWO, "pid": 902, **extra}),
        record(
            "both",
            **{"id": "44444444", "sessionId": TWO.replace("902", "904"), "pid": 904, **extra},
        ),
    ]
    for every in (False, True):
        fake.agents(sub1, include_all=every)
        agents_on(fake, sub2, include_all=every)


def manage(ctx: core.Context, uuid: str, name: str, account: str, backend: str = "bg") -> None:
    crew = sessions.Crew(None, "cli", 0, False, "now", "task")
    kept = sessions.Record(backend, "/", name, account=account, chosen_by="--account", crew=crew)
    sessions.update(ctx.paths, uuid, lambda _: kept)


# --- every command is classified, and none ignores the option ------------------------------------


def runnable(group: TyperGroup, path: tuple[str, ...] = ()) -> Iterator[str]:
    """Every command of the tree that can run: the leaves, and a group that runs on its own."""
    if group.invoke_without_command:
        yield " ".join(path)
    for name, command in group.commands.items():
        if isinstance(command, TyperGroup):
            yield from runnable(command, (*path, name))
        else:
            yield " ".join((*path, name))


def test_every_command_is_classified() -> None:
    assert sorted(runnable(cli._command_tree())) == sorted(USES)


def test_a_command_nobody_classified_is_refused() -> None:
    demo = typer.Typer()
    ran: list[str] = []

    @demo.callback()
    def root(ctx: typer.Context) -> None:
        ctx.with_resource(root_options.using(root_options.RootOptions(account="sub1")))

    @demo.command("brand-new")
    def brand_new() -> None:
        ran.append("ran")

    root_options.enforce(demo)
    result = runner.invoke(demo, ["brand-new"])
    assert result.exit_code == 2
    assert "ccs brand-new" in result.stderr
    assert ran == []


# The words after each refused command that let it parse (a missing argument is refused first).
REFUSED_ARGS = {
    "account add": ["x", "--config-dir", "~/.x"],
    "account rm": ["x"],
    "account use": ["sub2"],
    "usage mark": ["x"],
    "usage clear": ["x"],
    "webhook test": ["x"],
    "crew room": ["r"],
    "crew approve": ["x"],
    "crew deny": ["x"],
    "crew repair": ["x"],
    "crew access grant": ["x"],
    "crew access deny": ["x"],
    "crew access revoke": ["x"],
    "_exec": ["x"],
    "_preview": ["x"],
    "_key": ["stop", "x"],
    "_lines": ["/nowhere"],
    "_help": ["/nowhere"],
}


@pytest.mark.parametrize("command", [c for c, use in USES.items() if use is Use.REFUSED])
def test_a_refused_command_says_what_to_run(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(server, "run", lambda: pytest.fail("the server started"))
    before = fake_claude.argvs()
    result = runner.invoke(cli.app, [*CC1, *command.split(), *REFUSED_ARGS.get(command, [])])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""  # for `mcp`, the JSON-RPC stream
    assert result.stderr == (
        f"error: `ccs {command}` is not about one account; "
        f"run it without --account sub1: ccs {command}\n"
    )
    assert fake_claude.argvs() == before
    del multi


def test_a_refused_command_still_shows_its_help(multi: core.Context) -> None:
    result = runner.invoke(cli.app, [*CC1, "doctor", "--help"])
    assert result.exit_code == 0, result.output
    assert "Versions, the daemon" in result.stdout
    del multi


# Each limited command, aimed at `two`, which only sub2 has.
LIMITED_ARGS = {
    "attach": ["two"],
    "a": ["two"],
    "resume": ["two", "-d"],
    "r": ["two", "-d"],
    "stop": ["two"],
    "peek": ["two"],
    "send": ["two", "hello"],
    "rename": ["two", "three"],
    "move": ["two", "--to", "tmux"],
    "tmux": ["two"],
    "bg": ["two"],
    "heal": ["two"],
    "restart": ["two"],
    "adopt": ["two", "-d", "--yes"],
    "keep": ["watch", "off"],
    "crew tree": ["two"],
    "crew send": ["two", "hello"],
    "crew inbox": ["two"],
    "crew replies": ["two"],
}
LISTS = {"list", "ls"}
ELSEWHERE = {"restore"}  # reaches lost sessions, not running ones: tests/test_recovery.py


def test_every_limited_command_is_tried_below() -> None:
    assert {c for c, use in USES.items() if use is Use.LIMITED} == {
        *LIMITED_ARGS,
        *LISTS,
        *ELSEWHERE,
    }


def wrote(fake: FakeClaude) -> list[list[str]]:
    """What claude was asked beyond reading its state."""
    return [argv for argv in fake.argvs() if argv[:1] not in (["agents"], ["auth"], ["--version"])]


@pytest.mark.usefixtures("tty")
@pytest.mark.parametrize("command", LIMITED_ARGS)
def test_a_session_on_another_account_is_refused_by_that_accounts_name(
    multi: core.Context, fake_claude: FakeClaude, command: str
) -> None:
    on_both(fake_claude, **({"kind": "interactive"} if command == "adopt" else {}))
    manage(multi, TWO, "two", "sub2")
    args = LIMITED_ARGS[command]
    result = runner.invoke(cli.app, [*CC1, *command.split(), *args])
    assert result.exit_code == 1, result.output
    assert f"{args[0]} is on sub2, not sub1" in result.stderr
    assert wrote(fake_claude) == []


@pytest.mark.parametrize("command", sorted(LISTS))
def test_list_shows_only_the_accounts_sessions(
    multi: core.Context, fake_claude: FakeClaude, command: str
) -> None:
    on_both(fake_claude)
    result = runner.invoke(cli.app, [*CC1, command, "--json"])
    assert result.exit_code == 0, result.output
    assert [s["name"] for s in json.loads(result.stdout)["sessions"]] == ["one", "both"]
    # The command's own --account wins.
    result = runner.invoke(cli.app, [*CC1, command, "--json", "--account", "sub2"])
    assert [s["name"] for s in json.loads(result.stdout)["sessions"]] == ["two", "both"]
    result = runner.invoke(cli.app, [command, "--json"])
    assert len(json.loads(result.stdout)["sessions"]) == 4
    del multi


# --- what a limited command can reach ------------------------------------------------------------


def test_a_name_both_accounts_have_is_the_limited_ones(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    on_both(fake_claude)
    fake_claude.logs("33333333", "screen of sub1\n")
    result = runner.invoke(cli.app, ["peek", "both"])
    assert result.exit_code == 1  # without a root account the name is ambiguous, as ever
    result = runner.invoke(cli.app, [*CC1, "peek", "both"])
    assert result.exit_code == 0, result.output
    assert "screen of sub1" in result.stdout
    del multi


def test_a_session_nobody_has_is_not_blamed_on_an_account(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    on_both(fake_claude)
    limited = runner.invoke(cli.app, [*CC1, "peek", "nobody"])
    assert limited.exit_code == 1
    assert limited.stderr == runner.invoke(cli.app, ["peek", "nobody"]).stderr
    del multi


def test_a_stopped_tmux_session_on_another_account_is_named_too(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([])
    manage(multi, TWO, "two", "sub2", backend=sessions.TMUX)
    for command in (["stop", "two"], ["peek", "two"], ["resume", "two", "-d"]):
        result = runner.invoke(cli.app, [*CC1, *command])
        assert result.exit_code == 1, result.output
        assert "two is on sub2, not sub1" in result.stderr


def test_resumes_own_account_wins(multi: core.Context, fake_claude: FakeClaude) -> None:
    on_both(fake_claude, state="stopped", status=None, pid=None)
    result = runner.invoke(cli.app, [*CC1, "resume", "one", "-d", "--account", "sub2"])
    assert result.exit_code == 1
    assert "one is on sub1, not sub2" in result.stderr
    del multi


def test_the_drain_leaves_another_accounts_sessions_alone(
    multi: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Claude of each account in a pane of the owner's own tmux: only sub1's is taken."""
    panes = {"one": (901, 501, ONE), "two": (902, 502, TWO)}
    rows = "".join(
        f"  {shell} 1 -zsh\n  {pid} {shell} claude\n" for pid, shell, _ in panes.values()
    )
    fake_claude.tools.ps_table(f"    1     0 /sbin/launchd\n{rows}")
    fake_claude.tools.tmux_server(
        "default", "".join(f"{shell}\tdeck\t0.0\t/\n" for _, shell, _ in panes.values())
    )
    both: dict[str, list[dict[str, object]]] = {
        name: [
            {
                "kind": "interactive",
                "sessionId": uuid,
                "name": name,
                "cwd": "/",
                "pid": pid,
                "status": "idle",
                "startedAt": 1_700_000_000_000,
            }
        ]
        for name, (pid, _, uuid) in panes.items()
    }
    for pid, _, _ in panes.values():
        fake_claude.tools.lstart(pid)
    for every in (False, True):
        fake_claude.agents(both["one"], include_all=every)
        agents_on(fake_claude, both["two"], include_all=every)
    taken: list[str] = []

    def not_adopted(
        _ctx: core.Context, target: core.AdoptTarget, *_a: object, **_k: object
    ) -> None:
        taken.append(target.session.name)
        msg = "a test"
        raise CcError(msg)

    monkeypatch.setattr(core, "adopt_session", not_adopted)
    manifest = tmp_path / "m.json"

    def drain(*argv: str) -> dict[str, str]:
        taken.clear()
        result = runner.invoke(cli.app, [*argv, "--manifest", str(manifest)])
        assert result.exit_code == 0, result.output
        return {e["name"]: e["result"] for e in json.loads(manifest.read_text(encoding="utf-8"))}

    assert drain(*CC1, "adopt", "--all-legacy") == {"one": "error: a test"}
    assert taken == ["one"]
    assert drain("adopt", "--all-legacy") == {"one": "error: a test", "two": "error: a test"}
    assert taken == ["one", "two"]
    # A retry of that manifest, on one account: the other's entry stays as it was.
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(
        json.dumps([{**e, "result": "pending: approve it"} for e in entries]), encoding="utf-8"
    )
    assert drain(*CC1, "adopt", "--retry") == {"one": "error: a test", "two": "pending: approve it"}
    assert taken == ["one"]
    del multi


def test_another_accounts_old_short_id_does_not_redirect(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    """Short ids are unique within an account only: sub2's ended job had the id of sub1's `one`."""
    other = ONE.replace("901", "905")
    ended = {"state": "stopped", "status": None, "pid": None, "startedAt": 1}
    sub1 = [
        record("one", id="11111111", sessionId=ONE, pid=901),
        record("other", id="22222222", sessionId=other, pid=905),
    ]
    sub2 = [
        record("two", **{"id": "11111111", "sessionId": TWO, **ended}),
        record("two", **{"id": "55555555", "sessionId": TWO, **ended}),
        record("two", id="22222222", sessionId=TWO, pid=902),
    ]
    for every in (False, True):
        fake_claude.agents(sub1, include_all=every)
        agents_on(fake_claude, sub2, include_all=every)
    reg = multi.read(include_all=True)
    assert core.resolve_resumable("11111111", reg, "sub1").session_id == ONE
    assert core.resolve_resumable("22222222", reg, "sub1").session_id == other
    for job in ("11111111", "55555555", "22222222"):
        assert core.resolve_resumable(job, reg, "sub2").session_id == TWO
    with pytest.raises(CcError, match="55555555 is on sub2, not sub1"):
        core.resolve_resumable("55555555", reg, "sub1")


def test_another_accounts_name_does_not_hide_a_crew_session(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    """sub2 has a session NAMED as sub1's short id: on sub1 the id means sub1's."""
    on_both(fake_claude)
    manage(multi, ONE, "one", "sub1")
    manage(multi, TWO, "11111111", "sub2")
    records = sessions.read(multi.paths)
    assert mailbox.resolve(replace(multi, only="sub1"), records, "11111111") == ONE
    assert mailbox.resolve(replace(multi, only="sub2"), records, "11111111") == TWO
    with pytest.raises(CcError, match="one is on sub1, not sub2"):
        mailbox.resolve(replace(multi, only="sub2"), records, "one")
    result = runner.invoke(cli.app, [*CC1, "crew", "replies", "11111111"])
    assert result.exit_code == 0, result.output


def test_crew_tree_holds_only_the_accounts_teams(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    on_both(fake_claude)
    manage(multi, ONE, "one", "")  # recorded before accounts were configured: the home account
    manage(multi, TWO, "two", "sub2")
    every = runner.invoke(cli.app, ["crew", "tree", "--json"])
    assert ONE in every.stdout
    assert TWO in every.stdout
    limited = runner.invoke(cli.app, [*CC1, "crew", "tree", "--json"])
    assert limited.exit_code == 0, limited.output
    assert ONE in limited.stdout
    assert TWO not in limited.stdout


@pytest.mark.parametrize("to", ["parent", "team", "room:r"])
def test_crew_send_refuses_what_is_not_one_session(
    multi: core.Context, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    monkeypatch.setattr(mailbox, "send", lambda *_args: pytest.fail("sent"))
    result = runner.invoke(cli.app, [*CC1, "crew", "send", to, "hello"])
    assert result.exit_code == 1
    assert f"{to} is not a session on sub1" in result.stderr
    del multi


def test_the_picker_offers_the_account_and_keeps_to_it(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tty: None,
) -> None:
    on_both(fake_claude)
    scopes: list[picker.Scope] = []
    shown: list[list[str]] = []

    def cancelled(
        listing: core.Listing, *_args: object, scope: picker.Scope, **_kw: object
    ) -> None:
        scopes.append(scope)
        shown.append([row.session.name for row in listing.rows])

    monkeypatch.setattr(picker, "pick", cancelled)
    assert runner.invoke(cli.app, [*CC1, "stop"]).exit_code == 1  # cancelled
    assert runner.invoke(cli.app, [*CC1, "ls"]).exit_code == 0
    assert shown == [["one", "both"]] * 2
    assert [scope.account for scope in scopes] == ["sub1", "sub1"]
    assert wrote(fake_claude) == []
    # A reload reads the scope back from the picker's file: still sub1's, with no root option.
    state = tmp_path / "scope.json"
    for scope in scopes:
        scope.save(state)
        reloaded = runner.invoke(cli.app, ["_lines", str(state)])
        assert "one" in reloaded.stdout
        assert "two" not in reloaded.stdout
    # `a` (stopped ones too) keeps to it; only a digit, the person's own choice, leaves it.
    assert "two" not in runner.invoke(cli.app, ["_lines", str(state), "--all"]).stdout
    switched = runner.invoke(cli.app, ["_lines", str(state), "--account", "2"]).stdout
    assert "two" in switched
    assert "one" not in switched
    del multi, tty


def test_the_agents_view_after_an_attach_stays_on_the_sessions_account(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tty: None,
) -> None:
    on_both(fake_claude)
    seen: list[str] = []
    monkeypatch.setattr(cli, "_tmux_attach", lambda _argv: True)
    monkeypatch.setattr(cli, "_run_attached", lambda *_args: tmux.LEAVE_VIEW_STATUS)
    monkeypatch.setattr(
        picker, "pick", lambda *_args, scope, **_kw: seen.append(scope.account) or None
    )
    assert runner.invoke(cli.app, [*CC1, "attach", "one"]).exit_code == 0
    assert runner.invoke(cli.app, ["attach", "one"]).exit_code == 0
    assert seen == ["sub1", ""]  # without a root account: every account's, as before
    del multi, tty


# --- what a command runs on ----------------------------------------------------------------------


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[core.NewRequest]:
    """The sessions `new` was asked for; none is started."""
    asked: list[core.NewRequest] = []

    def refuse(_ctx: core.Context, request: core.NewRequest) -> core.NewResult:
        asked.append(request)
        msg = "not started: a test"
        raise CcError(msg)

    monkeypatch.setattr(core, "new_session", refuse)
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    return asked


@pytest.mark.parametrize(
    ("argv", "account", "worktree", "name"),
    [
        (CC1, "sub1", None, ""),  # `[new] worktree` decides, as for ccs
        ([*CC1, "new"], "sub1", None, ""),
        ([*CC1, "--no-worktree"], "sub1", "never", ""),
        (["--no-worktree", "new", "-n", "a"], None, "never", "a"),
        ([*CC1, "-w", "b", "new", "--no-worktree"], "sub1", "never", ""),  # new's own wins
        ([*CC1, "--no-worktree", "new", "-w", "b"], "sub1", "b", ""),
        ([*CC1, "-n", "a", "-w", "b"], "sub1", "b", "a"),
        ([*CC1, "-n", "a", "new", "-w", "b"], "sub1", "b", "a"),
        ([*CC1, "new", "-n", "a", "-w", "b"], "sub1", "b", "a"),
        (["--account", "sub1", "-w", "b", "new", "-w", "c"], "sub1", "c", ""),
        ([*CC1, "new", "--account", "sub2"], "sub2", None, ""),
        ([*CC1, "--account", "sub2"], "sub2", None, ""),
        (["--account=sub1", "--account=sub2"], "sub2", None, ""),
        # Without a root --account, as ever.
        ([], None, None, ""),
        (["-n", "a", "new", "--account", "sub2"], "sub2", None, "a"),
        (["new", "-w", "b"], None, "b", ""),
    ],
)
def test_what_new_is_asked_for(
    multi: core.Context,
    requests: list[core.NewRequest],
    argv: list[str],
    account: str | None,
    worktree: str | None,
    name: str,
) -> None:
    runner.invoke(cli.app, argv)
    [request] = requests
    assert (request.account, request.pool) == (account, None)
    assert (request.worktree, request.name) == (worktree, name)
    del multi


@pytest.mark.parametrize(
    ("argv", "digit", "account"),
    [
        (["ls"], None, None),  # every account is shown: the usual rules
        (["ls", "--account", "sub2"], None, "sub2"),
        ([*CC1, "ls"], None, "sub1"),
        ([*CC1, "ls", "--account", "sub2"], None, "sub2"),
        ([*CC1, "ls"], 2, "sub2"),
        ([*CC1, "ls", "--account", "sub2"], 1, "sub1"),
        ([*CC1, "ls"], 0, "sub1"),  # every account is shown: the root one
        (["ls"], 2, "sub2"),
    ],
)
def test_the_pickers_new_runs_on_the_account_shown(
    multi: core.Context,
    fake_claude: FakeClaude,
    requests: list[core.NewRequest],
    argv: list[str],
    digit: int | None,
    account: str | None,
) -> None:
    on_both(fake_claude)
    fzf = fake_claude.bin_dir / "fzf"
    if digit is not None:  # fzf runs `_lines --account N` when the digit is typed
        real = fzf.rename(fzf.with_name("fzf-real"))
        fzf.write_text(
            f"#!{sys.executable}\n"
            "import os, re, sys\n"
            "from pathlib import Path\n"
            "from agent_sessions import picker\n"
            "state = re.search(r\"/[^ ']*/scope\\.json\", ' '.join(sys.argv))\n"
            f"state and picker.rescope(Path(state[0]), account={digit})\n"
            f"os.execv({str(real)!r}, [{str(real)!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        fzf.chmod(0o755)
    fake_claude.tools.fzf_picks("n", "both  idle\t33333333\tboth\tscreen\tsub1")
    result = runner.invoke(cli.app, argv)
    assert [request.account for request in requests] == [account], result.output
    del multi


def test_news_own_pool_wins(multi: core.Context, requests: list[core.NewRequest]) -> None:
    runner.invoke(cli.app, [*CC1, "new", "--pool", "subs"])
    assert (requests[0].account, requests[0].pool) == (None, "subs")
    del multi


def test_worktree_rules_hold_before_the_command_too(
    multi: core.Context, requests: list[core.NewRequest]
) -> None:
    for argv in (
        ["new", "-w", "x", "--no-worktree"],
        ["-w", "x", "--no-worktree"],
        ["-w", "x", "--no-worktree", "list"],
    ):
        both = runner.invoke(cli.app, [*CC1, *argv])
        assert both.exit_code == 2, argv
        assert "cannot be combined" in both.output, argv
    reserved = runner.invoke(cli.app, [*CC1, "-w", "auto"])
    assert reserved.exit_code == 2
    assert "reserved" in reserved.output
    assert requests == []
    del multi


def test_the_root_account_ranks_as_an_explicit_choice(
    multi: core.Context, home: Path, fake_claude: FakeClaude
) -> None:
    del fake_claude
    account_ops.account_use(multi, "sub2", for_=None, until=None, clear=False)
    result = runner.invoke(cli.app, [*CC1, "new", str(home), "--explain"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == "chosen: sub1 by --account sub1"


def test_a_bare_run_starts_there_and_attaches(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tty: None,
) -> None:
    original = core.new_session
    monkeypatch.setattr(core, "new_session", lambda c, r: original(c, r, FAST))
    attached: list[dict[str, str] | None] = []
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, env: attached.append(env) or 0)
    arm_sub2(fake_claude, home)
    argv = ["--account", "sub2", "--no-worktree", "new", "-n", "t1", "--bg"]
    result = runner.invoke(cli.app, argv)
    assert result.exit_code == 0, result.output
    assert " on sub2 in " in result.stdout
    assert attached[0] is not None
    assert attached[0]["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    started = fake_claude.bg_call()["argv"]
    assert isinstance(started, list)
    assert "--worktree" not in started
    del multi, tty


def test_claude_runs_on_it_with_its_arguments_unchanged(
    multi: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, env: ran.append((argv, env)))
    sub2 = ["--account", "sub2", "claude"]
    for args in (["--resume"], ["-p", "a b", "--account-like", ""], ["--help"]):
        result = runner.invoke(cli.app, [*sub2, *args])
        assert result.exit_code == 0, result.output
        argv, env = ran[-1]
        assert argv[1:] == args
        assert env["CLAUDE_CONFIG_DIR"] == str(home / SUB2_DIR)
    for own in (["--account", "sub1"], ["--pool=subs"]):  # its own leading choice wins
        runner.invoke(cli.app, [*sub2, *own, "-p", "hi"])
        argv, env = ran[-1]
        assert argv[1:] == ["-p", "hi"]
        assert env["CCS_ACCOUNT"] == "sub1"
    del multi


def test_mcp_install_registers_on_it(multi: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, bool]] = []

    def install(_ctx: core.Context, *, account: str, all_accounts: bool) -> list[str]:
        asked.append((account, all_accounts))
        return ["done"]

    monkeypatch.setattr(core, "mcp_install", install)
    for args in ([], ["--account", "sub2"], ["--all"]):
        assert runner.invoke(cli.app, [*CC1, "mcp", "install", *args]).exit_code == 0
    assert runner.invoke(cli.app, ["mcp", "install"]).exit_code == 0
    assert asked == [("sub1", False), ("sub2", False), ("", True), ("", False)]
    del multi


def test_crew_spawn_runs_on_it(multi: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def spawn(_ctx: object, _caller: object, request: core.CrewSpawnRequest) -> None:
        asked.append(request.account)
        msg = "not started: a test"
        raise CcError(msg)

    monkeypatch.setattr(core, "crew_spawn", spawn)
    runner.invoke(cli.app, [*CC1, "crew", "spawn", "a task"])
    runner.invoke(cli.app, ["crew", "spawn", "a task"])
    assert asked == ["sub1", ""]
    del multi


def test_a_crew_child_stays_on_its_parents_account() -> None:
    parent = core.Session("background", "i", TWO, "two", "/", 1, None, None, None, account="sub2")
    assert core._crew_account(parent, core.CrewSpawnRequest("t")) == "sub2"
    assert core._crew_account(parent, core.CrewSpawnRequest("t", account="sub2")) == "sub2"
    assert core._crew_account(None, core.CrewSpawnRequest("t", account="sub1")) == "sub1"
    with pytest.raises(CcError, match=r"parent's account \(sub2\), not sub1"):
        core._crew_account(parent, core.CrewSpawnRequest("t", account="sub1"))


@pytest.mark.parametrize("command", ["login", "status", "relink"])
def test_account_commands_default_to_it(
    multi: core.Context, monkeypatch: pytest.MonkeyPatch, command: str, tty: None
) -> None:
    asked: list[str] = []

    def record_name(_ctx: object, name: str, **_more: object) -> None:
        asked.append(name)
        msg = "a test"
        raise CcError(msg)

    monkeypatch.setattr(account_ops, f"account_{command}", record_name)
    assert run_entry(monkeypatch, [*CC1, "account", command]) == 1
    assert run_entry(monkeypatch, [*CC1, "account", command, "sub2"]) == 1
    assert asked == ["sub1", "sub2"]
    assert run_entry(monkeypatch, ["account", command]) == 2  # still a missing argument
    assert asked == ["sub1", "sub2"]
    del multi, tty


# --- the option itself ---------------------------------------------------------------------------


def test_a_name_that_is_not_an_account_is_refused_as_new_refuses_it(multi: core.Context) -> None:
    for name in ("subs", "nope"):
        with pytest.raises(CcError) as refused:
            core.new_session(multi, core.NewRequest(account=name, detach=True))
        result = runner.invoke(cli.app, ["--account", name, "list"])
        assert (result.exit_code, result.stderr) == (1, f"error: {refused.value}\n")
    result = runner.invoke(cli.app, ["--account", "", "list"])  # not the same as leaving it out
    assert (result.exit_code, result.stdout) == (1, "")
    assert "'' is not a configured account" in result.stderr


def test_without_accounts_it_is_refused_and_nothing_else_changes(
    ctx: core.Context, fake_claude: FakeClaude, requests: list[core.NewRequest]
) -> None:
    result = runner.invoke(cli.app, ["--account", "sub1", "list"])
    assert result.exit_code == 1
    assert result.stderr == f"error: {core.NO_ACCOUNTS}\n"
    assert fake_claude.argvs() == []
    runner.invoke(cli.app, [])
    assert (requests[0].account, requests[0].worktree) == (None, None)
    del ctx


def test_an_inherited_ccs_account_changes_nothing(
    multi: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every claude ccs starts has CCS_ACCOUNT: a `ccs` run inside one must not read it."""
    on_both(fake_claude)
    runs = (
        ["new", str(home), "--explain"],
        [*CC1, "new", str(home), "--explain"],
        ["list", "--json"],
        [*CC1, "list", "--json"],
        ["peek", "two"],
        [*CC1, "peek", "two"],
    )

    def outputs() -> list[tuple[int, str, str]]:
        results = [runner.invoke(cli.app, argv) for argv in runs]
        # An age in seconds may tick between two runs.
        return [(r.exit_code, re.sub(r'_s": \d+', "", r.stdout), r.stderr) for r in results]

    monkeypatch.delenv("CCS_ACCOUNT", raising=False)
    plain = outputs()
    assert [code for code, _, _ in plain] == [0, 0, 0, 0, 0, 1]
    for inherited in ("sub2", "nope"):
        monkeypatch.setenv("CCS_ACCOUNT", inherited)
        assert outputs() == plain
    del multi


def test_the_options_end_with_the_run(multi: core.Context, fake_claude: FakeClaude) -> None:
    on_both(fake_claude)
    assert runner.invoke(cli.app, [*CC1, "list", "--plain"]).exit_code == 0
    assert root_options.current() == root_options.RootOptions()
    del multi


# --- argv: the command no longer comes first ------------------------------------------------------


def test_the_scanned_options_are_the_callbacks() -> None:
    values: set[str] = set()
    flags = {"--help"}
    for param in cli._command_tree().params:
        assert isinstance(param, TyperOption)
        (flags if param.is_flag else values).update(param.opts)
    assert values == root_options.VALUE_OPTIONS
    assert flags == root_options.FLAGS


@pytest.mark.parametrize(
    ("argv", "command", "account"),
    [
        ([], 0, ""),
        (["list"], 0, ""),
        ([*CC1, "list"], 2, "sub1"),
        (CC1, 2, "sub1"),
        (["--account=sub1", "-nx", "-dw", "y", "list"], 4, "sub1"),
        (["-dn", "list", "ls"], 2, ""),
        (["-n", "--account", "ls"], 2, ""),  # the name is "--account"
        ([*CC1, "--", "list"], 3, "sub1"),
        ([*CC1, "--account", "sub2", "ls"], 4, "sub2"),
        (["--account"], 1, ""),
        (["list", "--account", "sub1"], 0, ""),
    ],
)
def test_scan_finds_the_command_and_the_account(
    argv: list[str], command: int, account: str
) -> None:
    found = root_options.scan(argv)
    assert (found.command, found.account, found.unknown) == (command, account, "")


def test_a_directory_after_the_shims_options_is_new_there() -> None:
    for before in (CC1, [*CC1, "-w", "tree"], ["-wtree"], ["--worktree=tree"]):
        assert cli.rewrite_argv([*before, "~/x"], cli.COMMANDS) == [*before, "new", "~/x"]
        assert cli.rewrite_argv([*before, "ls"], cli.COMMANDS) == [*before, "ls"]


def test_an_alias_that_names_a_command_is_that_command() -> None:
    """`raw1 = ["claude", …]`: what is typed goes to the command, never read as ccs's own."""
    for argv in (
        ["claude", "--account", "sub1", "--resume"],
        ["claude", "--account", "sub1", "~/x"],
        ["new", "--bg", "~/x"],
        [*CC1, "new", "-n", "a", "--bg", "~/x"],
        ["account", "aliases"],
    ):
        assert cli.rewrite_argv(argv, cli.COMMANDS) == argv
        assert root_options.unknown_option(argv) == ""


def run_entry(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    """`ccs ARGV` as the console script runs it: its exit status."""
    monkeypatch.setattr(sys, "argv", ["ccs", *argv])
    with pytest.raises(SystemExit) as left:
        cli.entry()
    return left.value.code if isinstance(left.value.code, int) else 0


@pytest.mark.parametrize("before", [CC1, ["--account=sub1"], ["-n", "a", *CC1]])
def test_mcp_behind_an_aliases_options_keeps_stdout_clean(
    multi: core.Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before: list[str],
) -> None:
    def broken() -> None:
        msg = "unexpected"
        raise RuntimeError(msg)

    monkeypatch.setattr(aliases, "this_run", broken)
    monkeypatch.setattr(server, "run", lambda: pytest.fail("the server started"))
    assert run_entry(monkeypatch, [*before, "mcp"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "skipped the shim and zsh init sync" in err
    assert "run it without --account sub1: ccs mcp" in err
    del multi


def test_account_aliases_behind_the_shims_options_shows_its_own_sync(
    multi: core.Context, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(aliases, "this_run", lambda: pytest.fail("synced first"))
    for before in (CC1, ["--account=sub1"]):
        assert run_entry(monkeypatch, [*before, "account", "aliases"]) == 2
        assert "ccs account aliases" in capsys.readouterr().err
    del multi


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            [*CC1, "--resume"],
            "--resume. For Claude's own options: ccs --account sub1 claude --resume",
        ),
        (
            [*CC1, "-n", "a", "-p", "two words"],
            "-p. For Claude's own options: ccs --account sub1 claude -p 'two words'",
        ),
        (
            ["--model=opus"],
            "--model. For Claude's own options: ccs claude --model=opus",
        ),
        (
            ["-dx"],
            "-x. For Claude's own options: ccs claude -dx",
        ),
        (
            ["--detac"],
            "--detac (Possible options: --detach). For Claude's own options: ccs claude --detac",
        ),
    ],
)
def test_an_unknown_option_names_the_way_through(
    multi: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    message: str,
) -> None:
    before = fake_claude.argvs()
    assert run_entry(monkeypatch, argv) == 2
    assert capsys.readouterr() == ("", f"error: No such option: {message}\n")
    assert fake_claude.argvs() == before  # never passed on by guessing
    del multi


# --- completion -----------------------------------------------------------------------------------


def offered(monkeypatch: pytest.MonkeyPatch, line: str) -> str:
    """What Typer's zsh protocol answers for `line`, as the cached init file asks it."""
    monkeypatch.setenv("_CCS_COMPLETE", "complete_zsh")
    monkeypatch.setenv("_TYPER_COMPLETE_ARGS", line)
    return runner.invoke(cli.app, [], prog_name="ccs").output


def test_completion_behind_the_shims_options_offers_the_accounts_sessions(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_both(fake_claude)
    for before in ("--account sub1", "--account=sub1", "-n a --account sub1 -w b"):
        limited = offered(monkeypatch, f"cc1 {before} attach ")
        assert "one" in limited, before
        assert "two" not in limited, before
    assert "sub2" in offered(monkeypatch, "here new -n 'a b' --account ")  # a command preset
    every = offered(monkeypatch, "ccs attach ")
    assert "one" in every
    assert "two" in every
    assert "watch" in offered(monkeypatch, "ccs keep ")
    assert "watch" not in offered(monkeypatch, "cc1 --account sub1 keep ")
    assert "watch" in offered(monkeypatch, "cc2 --account sub2 keep ")
    assert "sub2" in offered(monkeypatch, "ccs --account ")
    del multi


def test_a_session_started_on_the_home_account_is_on_it(
    multi: core.Context, fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = core.new_session
    monkeypatch.setattr(core, "new_session", lambda c, r: original(c, r, FAST))
    arm(fake_claude)
    result = runner.invoke(cli.app, [*CC1, "-d", "new", str(home), "-n", "t1", "--bg"])
    assert result.exit_code == 0, result.output
    assert " on sub1 in " in result.stdout
    env = fake_claude.bg_call()["claude_env"]
    assert isinstance(env, list)
    assert "CLAUDE_CONFIG_DIR" not in env
    del multi
