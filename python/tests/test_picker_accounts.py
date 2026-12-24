"""A picker key acts on exactly the row's session, whatever ids the other account's hold.

A short id is unique within one account only. Here both accounts have a live `11111111`, and
sub2's ended job `33333333` (its conversation goes on as `44444444`) has the id of sub1's stopped
session. The keys are pressed on what fzf is really told (`fakes/fzf_press.py`).
"""

import json
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from agent_sessions import account_ops, cli, core, keepalive, picker, picker_keys
from agent_sessions.claude import tmux
from agent_sessions.config import PICKER_KEYS, PickerConfig
from tests.conftest import FAKES, FakeClaude, install_fake
from tests.test_accounts_core import CONFIG, SUB2_DIR, agents_on, auth, write_config
from tests.test_core_new import record
from tests.test_picker_keys import Screen
from tests.test_transcripts import write_transcript

runner = CliRunner()
CC1 = ("--account", "sub1")
LIVE, OLD, LATER = "11111111", "33333333", "44444444"
UUID = "00000000-0000-4000-8000-000000000{}".format
EXTRA = """
[[keepalive]]
key = "watch"
name = "watcher"
dir = "~"
permission = "settings"
account = "sub2"
[list]
show_stopped_days = 100000
"""
ENDED: dict[str, object] = {"state": "stopped", "status": None, "pid": None}
Attached = list[tuple[list[str], str]]  # (argv, the account's directory)


@pytest.fixture(autouse=True)
def multi(fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch) -> core.Context:
    """Both accounts, with colliding short ids, and the fzf that presses keys."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(cli, "_has_tty", lambda: True)
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    write_config(home, CONFIG + EXTRA)
    live1 = record("one", id=LIVE, sessionId=UUID(901), pid=901, cwd="/work/one")
    live2 = record("two", id=LIVE, sessionId=UUID(902), pid=902, cwd="/work/two")
    old = record("old", **{"id": OLD, "sessionId": UUID(903), "cwd": "/work/old", **ENDED})
    late: list[dict[str, object]] = [
        record(
            "late",
            **{"id": job, "sessionId": UUID(904), "cwd": "/work/late", "startedAt": at, **ENDED},
        )
        for job, at in ((OLD, 1), (LATER, 2))
    ]
    fake_claude.agents([live1])
    fake_claude.agents([live1, old], include_all=True)
    agents_on(fake_claude, [live2], include_all=False)
    agents_on(fake_claude, [live2, *late], include_all=True)
    auth(fake_claude, home, "home")
    auth(fake_claude, home, SUB2_DIR)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    for name in ("sub1", "sub2"):
        account_ops.account_status(ctx, name)
    install_fake(FAKES / "fzf_press.py", fake_claude.bin_dir, "fzf")
    monkeypatch.chdir(home)
    return ctx


@pytest.fixture
def attached(monkeypatch: pytest.MonkeyPatch) -> Attached:
    calls: Attached = []

    def attach(argv: list[str], env: dict[str, str] | None) -> int:
        calls.append((argv[1:], Path((env or {}).get("CLAUDE_CONFIG_DIR", "")).name))
        return tmux.LEAVE_VIEW_STATUS

    monkeypatch.setattr(cli, "_tmux_attach", lambda _argv: True)
    monkeypatch.setattr(cli, "_run_attached", attach)
    return calls


@pytest.fixture
def acted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """(what was done, the session's name) of every action; none is carried out."""
    done: list[tuple[str, str]] = []

    def stop_here(verb: str, name: str) -> None:
        done.append((verb, name))
        msg = "stop here"
        raise core.CcError(msg)

    def live(verb: str) -> Callable[..., None]:
        def act(ctx: core.Context, ref: str, *_args: object, **_options: object) -> None:
            found = core.read_sessions(ctx, include_all=False)
            stop_here(verb, core.resolve_session(ctx, ref, found).name)

        return act

    for verb in ("stop", "restart", "heal", "rename"):
        monkeypatch.setattr(core, f"{verb}_session", live(verb))
    monkeypatch.setattr(core, "send_message", live("send"))
    monkeypatch.setattr(
        core,
        "move_session",
        lambda ctx, ref, _to: stop_here(
            "move", core.resolve_resumable(ref, ctx.read(include_all=True), ctx.only).name
        ),
    )
    # The last steps of a resume and a fork, after they resolved and locked their session.
    monkeypatch.setattr(
        core, "_resume_held", lambda _ctx, target, _owner, **_: stop_here("resume", target.name)
    )
    monkeypatch.setattr(core, "_fork", lambda _ctx, target, *_: stop_here("fork", target.name))
    monkeypatch.setattr(core, "new_session", lambda _ctx, request: stop_here("new", request.dir))
    return done


def press(fake: FakeClaude, key: str, name: str, account: str, reload: str = "") -> None:
    """The next fzf: `reload`'s key, then `key` on the row of `name` on `account`."""
    plan = {"press": key, "name": name, "account": account, "reload": reload}
    (fake.tools.root / "fzf_press.json").write_text(json.dumps(plan), encoding="utf-8")


def run_bound(fake: FakeClaude, file: str) -> str:
    """Run the ccs command fzf was told to run for the row, and what it printed."""
    words = shlex.split((fake.tools.root / file).read_text(encoding="utf-8"))
    result = runner.invoke(cli.app, words[words.index("agent_sessions") + 1 :])
    assert result.exit_code == 0, result.output
    return result.output


def logs_read(fake: FakeClaude) -> list[str]:
    """The account directory of each `claude logs 11111111`."""
    return [
        Path(str(call["config_dir"] or "")).name
        for call in fake.calls()
        if call["argv"] == ["logs", LIVE]
    ]


@dataclass(frozen=True)
class Reach:
    """A row, and how it is reached: the options around `list`, and a key that reloads first."""

    name: str
    account: str
    reload: str = ""
    root: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()

    @property
    def directory(self) -> str:
        return SUB2_DIR if self.account == "sub2" else ""

    def press(self, fake: FakeClaude, key: str) -> Result:
        """`ccs list`, then `key` on the row."""
        press(fake, key, self.name, self.account, self.reload)
        return runner.invoke(cli.app, [*self.root, "list", *self.flags])


def case(reach: Reach) -> object:
    words = [*reach.root, *reach.flags, reach.reload, reach.name]
    return pytest.param(reach, id=" ".join(word for word in words if word))


on_a_live_row = pytest.mark.parametrize(
    "row",
    [
        case(Reach("one", "sub1")),
        case(Reach("two", "sub2")),
        case(Reach("two", "sub2", reload="2")),
        case(Reach("one", "sub1", root=CC1)),
        case(Reach("two", "sub2", reload="2", root=CC1)),
        case(Reach("two", "sub2", reload="0", root=CC1)),
    ],
)
on_a_stopped_row = pytest.mark.parametrize(
    "row",
    [
        case(Reach("old", "sub1", flags=("--all",))),
        case(Reach("late", "sub2", flags=("--all",))),
        case(Reach("old", "sub1", root=CC1, flags=("--all",))),
        case(Reach("late", "sub2", reload="2", root=CC1, flags=("--all",))),
        case(Reach("old", "sub1", reload="a")),  # the rows a reload added
        case(Reach("old", "sub1", reload="a", root=CC1)),
    ],
)


@on_a_live_row
def test_enter_attaches_the_rows_session(
    fake_claude: FakeClaude,
    attached: Attached,
    row: Reach,
) -> None:
    result = row.press(fake_claude, "enter")
    assert result.exit_code == 0, result.output
    assert attached == [(["attach", LIVE], row.directory)]


@on_a_stopped_row
@pytest.mark.parametrize(("key", "verb"), [("enter", "resume"), (PICKER_KEYS["fork"], "fork")])
def test_resume_and_fork_take_the_rows_session(
    fake_claude: FakeClaude,
    acted: list[tuple[str, str]],
    key: str,
    verb: str,
    row: Reach,
) -> None:
    result = row.press(fake_claude, key)
    assert acted == [(verb, row.name)], result.output


def test_a_transcript_a_reload_added_is_resumed(
    fake_claude: FakeClaude, home: Path, acted: list[tuple[str, str]]
) -> None:
    """`a` shows what only a transcript is left of; here one copied by hand to both accounts."""
    for directory, title in ((".claude", "mine"), (SUB2_DIR, "theirs")):
        path = write_transcript(home / directory / "projects")
        path.write_text(path.read_text().replace("fix the gallery grid", title))
    for account, name in (("sub1", "mine"), ("sub2", "theirs")):
        for key in ("enter", PICKER_KEYS["fork"]):
            press(fake_claude, key, name, account, "a")
            runner.invoke(cli.app, ["list"])
    assert acted == [(v, name) for name in ("mine", "theirs") for v in ("resume", "fork")]


@on_a_live_row
def test_new_starts_in_the_rows_folder(
    fake_claude: FakeClaude,
    acted: list[tuple[str, str]],
    row: Reach,
) -> None:
    result = row.press(fake_claude, PICKER_KEYS["new"])
    assert acted == [("new", f"/work/{row.name}")], result.output


@pytest.mark.parametrize(
    ("name", "account", "pid"), [("ed1", "sub1", "911"), ("ed2", "sub2", "912")]
)
def test_adopt_takes_the_rows_session(
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    account: str,
    pid: str,
) -> None:
    """A conversation copied by hand runs on both accounts: the rows have the same uuid."""
    same = {"kind": "interactive", "id": None, "sessionId": UUID(910)}
    fake_claude.agents([record("ed1", **{**same, "pid": 911})])
    agents_on(fake_claude, [record("ed2", **{**same, "pid": 912})], include_all=False)
    asked: list[tuple[str, str]] = []

    def adoptable(ref: str, _reg: object, only: str = "") -> None:
        asked.append((ref, only))
        msg = "stop here"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "resolve_adoptable", adoptable)
    press(fake_claude, PICKER_KEYS["adopt"], name, account)
    result = runner.invoke(cli.app, ["list"])
    assert asked == [(pid, account)], result.output


@on_a_live_row
@pytest.mark.parametrize("verb", ["stop", "restart", "heal", "send", "rename", "move"])
def test_a_key_that_changes_a_session_changes_the_rows(
    fake_claude: FakeClaude,
    acted: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    verb: str,
    row: Reach,
) -> None:
    screen = Screen(monkeypatch, tmp_path / "tty.txt")
    screen.answers = "y\n\n"  # yes, or the message, or the new name
    row.press(fake_claude, PICKER_KEYS[verb])
    run_bound(fake_claude, "fzf_executed.txt")
    assert acted == [(verb, row.name)], screen.shown


def test_a_tab_or_a_line_break_in_a_row_adds_no_field(
    fake_claude: FakeClaude,
    attached: Attached,
    acted: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    odd = record("a\tb\nc\rd", id=LIVE, sessionId=UUID(902), cwd="/work/a\tb\nc\rd/repo")
    for every in (False, True):
        agents_on(fake_claude, [odd], include_all=every)
    row = Reach("a b c d", "sub2")
    row.press(fake_claude, "enter")
    assert attached == [(["attach", LIVE], SUB2_DIR)]
    screen = Screen(monkeypatch, tmp_path / "tty.txt")
    screen.answers = "y\n\n"
    row.press(fake_claude, PICKER_KEYS["stop"])
    run_bound(fake_claude, "fzf_executed.txt")
    assert acted == [("stop", odd["name"])], screen.shown


@on_a_live_row
def test_a_key_that_shows_a_session_shows_the_rows(
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    row: Reach,
) -> None:
    """Peek, copy (the phone link), open, and the preview."""
    fake_claude.logs(LIVE, "hello\n")
    fake_claude.process(UUID(901), "session_0000", pid=901)
    fake_claude.process(UUID(902), "session_00000000", pid=902, folder=SUB2_DIR)
    screen = Screen(monkeypatch, tmp_path / "tty.txt")
    row.press(fake_claude, PICKER_KEYS["peek"])
    run_bound(fake_claude, "fzf_executed.txt")
    assert logs_read(fake_claude) == [row.directory], screen.shown
    row.press(fake_claude, PICKER_KEYS["copy"])
    run_bound(fake_claude, "fzf_executed.txt")
    token = "session_00000000" if row.directory else "session_0000"
    assert f"https://claude.ai/code/{token}\n" in screen.shown
    row.press(fake_claude, PICKER_KEYS["open"])
    run_bound(fake_claude, "fzf_executed.txt")
    assert f"/work/{row.name}" in screen.shown
    assert "hello" in run_bound(fake_claude, "fzf_preview.txt")
    assert logs_read(fake_claude) == [row.directory] * 2


def test_keep_is_for_the_rows_session(
    multi: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The entry is bound to sub2's `11111111`; sub1's is no keepalive session."""
    (two,) = [s for s in core.read_sessions(multi, include_all=False) if s.name == "two"]
    keepalive.bind(multi.paths, "watch", two)
    screen = Screen(monkeypatch, tmp_path / "tty.txt")
    for name, account, paused in (("one", "sub1", False), ("two", "sub2", True)):
        press(fake_claude, PICKER_KEYS["keep"], name, account)
        runner.invoke(cli.app, ["list"])
        run_bound(fake_claude, "fzf_executed.txt")
        assert ("is not a keepalive session" in screen.shown) is not paused, screen.shown
        assert keepalive.is_paused(multi.paths, "watch") is paused


@pytest.mark.parametrize(("name", "account"), [("one", "sub1"), ("two", "sub2")])
def test_the_agents_view_attaches_the_rows_session(
    fake_claude: FakeClaude, attached: Attached, name: str, account: str
) -> None:
    press(fake_claude, "enter", name, account)
    result = runner.invoke(cli.app, ["attach", "one"])
    assert result.exit_code == 0, result.output
    directory = SUB2_DIR if account == "sub2" else ""
    assert attached == [(["attach", LIVE], ""), (["attach", LIVE], directory)]


def test_the_agents_view_resumes_and_forks_the_rows_session(
    fake_claude: FakeClaude, attached: Attached, acted: list[tuple[str, str]]
) -> None:
    for key in ("enter", PICKER_KEYS["fork"]):
        press(fake_claude, key, "old", "sub1", "a")
        runner.invoke(cli.app, [*CC1, "attach", "one"])
    assert acted == [("resume", "old"), ("fork", "old")]
    del attached


@pytest.mark.parametrize(("root", "shown"), [(CC1, ["sub1", "sub2"]), ((), ["", ""])])
def test_the_agents_view_opens_on_the_account_of_the_session_just_left(
    fake_claude: FakeClaude,
    attached: Attached,
    monkeypatch: pytest.MonkeyPatch,
    root: tuple[str, ...],
    shown: list[str],
) -> None:
    """A digit in the view switched to sub2: the next view is sub2's too, not the root's."""
    opened: list[str] = []
    pick = picker.pick

    def recorded(
        listing: core.Listing,
        fzf: str,
        settings: PickerConfig,
        *,
        ccs: str,
        scope: picker.Scope,
        view: core.AttachTarget | None = None,
    ) -> picker.Pick | None:
        opened.append(scope.account)
        return pick(listing, fzf, settings, ccs=ccs, scope=scope, view=view)

    monkeypatch.setattr(picker, "pick", recorded)
    press(fake_claude, "enter", "two", "sub2", "2")
    assert runner.invoke(cli.app, [*root, "attach", "one"]).exit_code == 0
    assert [directory for _, directory in attached] == ["", SUB2_DIR]
    assert opened == shown


@pytest.mark.parametrize("name", ["one", "two"])
def test_the_agents_view_starts_on_the_session_just_left(
    fake_claude: FakeClaude, attached: Attached, name: str
) -> None:
    install_fake(FAKES / "fzf.py", fake_claude.bin_dir, "fzf")
    assert runner.invoke(cli.app, ["attach", name]).exit_code == 0
    rows = fake_claude.tools.fzf_input().splitlines()[1:]
    (at,) = [n for n, row in enumerate(rows, start=1) if f"/work/{name}" in row]
    argv = (fake_claude.tools.root / "fzf_argv.txt").read_text().splitlines()
    assert f"--bind=load:pos({at})+unbind(load)" in argv
    del attached


@pytest.mark.parametrize(("name", "account"), [("one", "sub1"), ("two", "sub2")])
def test_a_left_out_session_is_the_one_picked(
    fake_claude: FakeClaude,
    acted: list[tuple[str, str]],
    name: str,
    account: str,
) -> None:
    for command in (["stop"], ["restart"], ["heal"], ["send"]):
        press(fake_claude, "enter", name, account)
        runner.invoke(cli.app, command, input="hello\n")
    assert acted == [(verb, name) for verb in ("stop", "restart", "heal", "send")]


def test_a_left_out_stopped_session_is_the_one_picked(
    fake_claude: FakeClaude, acted: list[tuple[str, str]]
) -> None:
    for name, account in (("old", "sub1"), ("late", "sub2")):
        press(fake_claude, "enter", name, account)
        runner.invoke(cli.app, ["resume"])
    assert acted == [("resume", "old"), ("resume", "late")]


def test_every_verb_on_a_session_is_covered_here() -> None:
    """A new key needs a test above."""
    change = {"stop", "restart", "heal", "send", "rename", "move"}
    assert set(picker_keys.VERBS) == change | {"keep", "peek", "copy", "open"}
