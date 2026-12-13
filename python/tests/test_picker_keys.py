"""The picker's keys: one per session verb, what fzf is told for each, and what each one does."""

import io
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, picker, picker_keys
from agent_sessions.config import PICKER_KEYS, PickerConfig, config_path, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FakeClaude, fixture_json

runner = CliRunner()
ID = "0a0a0a0a"
EDITOR_UUID = "00000000-0000-4000-8000-000000000101"


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_exec", calls.append)
    monkeypatch.setattr(cli, "_run_attached", lambda argv, _env: calls.append(argv) or 0)
    return calls


class Screen:
    """The terminal a `_key` talks on: `answers` are typed, `shown` is what it printed.

    A real file, not a StringIO: the pager is handed it as its stdout.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        self.answers = ""
        self.path = path

        @contextmanager
        def opened() -> Generator[picker_keys.Terminal]:
            with path.open("w", encoding="utf-8") as out:
                yield picker_keys.Terminal(read=io.StringIO(self.answers), write=out)

        monkeypatch.setattr(picker_keys, "open_terminal", opened)
        monkeypatch.setattr(picker_keys, "FLASH_SECONDS", 0)

    @property
    def shown(self) -> str:
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Screen:
    return Screen(monkeypatch, tmp_path / "tty.txt")


def key(verb: str, ref: str = ID, answers: str = "", *, screen: Screen) -> str:
    screen.answers = answers
    result = runner.invoke(cli.app, ["_key", verb, "--", ref])
    assert result.exit_code == 0, result.output
    assert result.output == ""  # fzf captures stdout: nothing may go there
    return screen.shown


def live(fake_claude: FakeClaude) -> None:
    """The usual sessions, for `agents --json` and `--all` (a key looks among stopped ones too)."""
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)


def write_config(text: str) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text(text)


def binds(argv: list[str]) -> dict[str, str]:
    """Each `--bind=KEY:ACTION` fzf was given, by key."""
    pairs = (a.removeprefix("--bind=").partition(":") for a in argv if a.startswith("--bind="))
    return {k: action for k, _, action in pairs}


def fzf_argv(fake_claude: FakeClaude) -> list[str]:
    return (fake_claude.tools.root / "fzf_argv.txt").read_text().splitlines()


def tool(bin_dir: Path, name: str, record: Path) -> None:
    """A stand-in for `pbcopy`, `open`…: it writes its arguments and stdin to `record`."""
    exe = bin_dir / name
    exe.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"open({str(record)!r}, 'w').write(' '.join(sys.argv[1:]) + '|' + "
        "(sys.stdin.read() if not sys.stdin.isatty() else ''))\n"
    )
    exe.chmod(0o755)


# --- what fzf is told -----------------------------------------------------------------------------


def test_ccs_list_binds_every_verb(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    argv = fzf_argv(fake_claude)
    bound = binds(argv)
    for verb in ("stop", "restart", "heal", "send", "rename", "keep"):
        action = bound[PICKER_KEYS[verb]]
        assert re.fullmatch(
            rf"execute\(.* _key {verb} -- \{{2\}}\)\+reload\(.* _lines .*\)", action
        )
    for verb in ("peek", "copy", "open"):
        assert re.fullmatch(rf"execute\(.* _key {verb} -- \{{2\}}\)", bound[PICKER_KEYS[verb]])
    assert re.fullmatch(r"reload\(.* _lines \S+\)", bound["f5"])
    assert re.fullmatch(r"reload\(.* _lines \S+ --all\)", bound["alt-a"])
    assert re.fullmatch(r"execute-silent\(.* _help \S+\)\+refresh-preview", bound["?"])
    assert bound["ctrl-/"] == "toggle-preview"
    assert "--expect=ctrl-alt-f,ctrl-alt-a,alt-n" in argv
    assert "--header=enter attach · ^X stop · ? keys" in argv
    assert "alt-1" not in bound  # one account: nothing to choose between


def test_on_fzf_071_a_reload_keeps_the_cursor_on_its_session(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    fake_claude.tools.fzf_version("0.74.2 (Homebrew)\n")
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    argv = fzf_argv(fake_claude)
    assert "--id-nth=2" in argv  # a row is its ref, the hidden field 2
    bound = binds(argv)
    # Every reload first tracks the session under the cursor; fzf finds it again by its ref.
    for verb in ("stop", "restart", "heal", "send", "rename", "keep"):
        assert bound[PICKER_KEYS[verb]].startswith("track-current+execute("), verb
        assert f"_key {verb} -- {{2}})+reload(" in bound[PICKER_KEYS[verb]]
    for reloading in ("f5", "alt-a"):
        assert bound[reloading].startswith("track-current+reload("), reloading
    for verb in ("peek", "copy", "open"):  # nothing is reloaded: nothing to track
        assert bound[PICKER_KEYS[verb]].startswith("execute(")
    assert bound["?"].startswith("execute-silent(")
    assert bound["ctrl-/"] == "toggle-preview"


def test_an_older_or_unreadable_fzf_reloads_untracked(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    fake_claude.agents(fixture_json("agents_live.json"))
    for version in ("0.70.0\n", "0.9 (devel)\n", "not a version\n", ""):
        fake_claude.tools.fzf_version(version)
        runner.invoke(cli.app, ["list"])
        argv = fzf_argv(fake_claude)
        assert "--id-nth=2" not in argv, version
        assert not any("track-current" in action for action in binds(argv).values()), version


def test_choosing_an_account_tracks_too(tmp_path: Path) -> None:
    bindings = picker.keys(
        PickerConfig(), "ccs", tmp_path / "s.json", action=None, view=False, accounts=2
    )
    bound = {
        k: action for k, _, action in (b.partition(":") for b in picker.tracked(bindings.binds))
    }
    assert all(bound[f"alt-{n}"].startswith("track-current+reload(") for n in range(10))


def test_a_left_out_session_binds_only_what_acts_on_no_session(
    fake_claude: FakeClaude, tty: None
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["stop"])
    argv = fzf_argv(fake_claude)
    assert set(binds(argv)) == {"alt-p", "alt-y", "f5", "?", "ctrl-/"}
    assert not any(a.startswith("--expect") for a in argv)
    assert "--header=enter stop it · ? keys" in argv


def test_the_help_lists_every_key(tmp_path: Path) -> None:
    bindings = picker.keys(
        PickerConfig(), "ccs", tmp_path / "s.json", action=None, view=True, accounts=2
    )
    shown = "\n".join(bindings.help)
    for verb, bound in PICKER_KEYS.items():
        assert f"{picker.show_key(bound):<11} {picker.DESCRIPTIONS[verb]}" in shown
    assert "alt-1…" in shown
    assert bindings.help[-1] == f"{'esc':<11} back to the shell"
    assert {f"alt-{n}" for n in range(10)} <= {b.partition(":")[0] for b in bindings.binds}


def test_without_a_preview_the_header_lists_every_key(tmp_path: Path) -> None:
    settings = PickerConfig(preview=False)
    header = picker.keys(settings, "ccs", tmp_path / "s", action=None, view=False, accounts=0)
    assert header.header.startswith("enter attach · ^X stop · ^R restart · alt-h heal")
    assert "? help" in header.header


def test_keys_can_be_rebound_or_unbound(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    write_config('[picker]\nkeys = { stop = "alt-s", open = "", new = "ctrl-t" }\n')
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    argv = fzf_argv(fake_claude)
    bound = binds(argv)
    assert "_key stop" in bound["alt-s"]
    assert "ctrl-x" not in bound
    assert not any("_key open" in action for action in bound.values())
    assert "--expect=ctrl-alt-f,ctrl-alt-a,ctrl-t" in argv
    assert "--header=enter attach · alt-s stop · ? keys" in argv


def test_picker_keys_are_checked() -> None:
    assert parse_config('[picker]\nkeys = { stop = "alt-s" }\n').picker.key_map()["stop"] == "alt-s"
    with pytest.raises(ConfigError, match=r"unknown verb picker\.keys\.explode"):
        parse_config('[picker]\nkeys = { explode = "alt-x" }\n')
    with pytest.raises(ConfigError, match="'ctrl-r' is bound to both stop and restart"):
        parse_config('[picker]\nkeys = { stop = "ctrl-r" }\n')
    with pytest.raises(ConfigError, match="is the picker's own key"):
        parse_config('[picker]\nkeys = { stop = "enter" }\n')
    with pytest.raises(ConfigError, match="is the picker's own key"):
        parse_config('[picker]\nkeys = { stop = "ESC" }\n')
    with pytest.raises(ConfigError, match="'ctrl-r' is bound to both stop and restart"):
        parse_config('[picker]\nkeys = { stop = "CTRL-R" }\n')
    with pytest.raises(ConfigError, match="is not an fzf key"):
        parse_config('[picker]\nkeys = { stop = "ctrl-x:abort" }\n')
    with pytest.raises(ConfigError, match=r"picker\.keys\.stop must be str"):
        parse_config("[picker]\nkeys = { stop = 1 }\n")
    # Swapping two keys is fine: neither is bound twice.
    swapped = parse_config('[picker]\nkeys = { stop = "ctrl-r", restart = "ctrl-x" }\n').picker
    assert swapped.key_map()["restart"] == "ctrl-x"


# --- the keys that keep the picker open (`ccs _key`) ----------------------------------------------


def test_stop_asks_first(fake_claude: FakeClaude, screen: Screen) -> None:
    live(fake_claude)
    shown = key("stop", answers="n\n", screen=screen)
    assert "stop demo (0a0a0a0a)? [y/N]" in shown
    assert ["stop", ID] not in fake_claude.argvs()
    shown = key("stop", answers="y\n\n", screen=screen)
    assert f"stopped demo ({ID})" in shown
    assert ["stop", ID] in fake_claude.argvs()


def test_stop_refuses_a_keepalive_session_as_the_cli_does(
    fake_claude: FakeClaude, screen: Screen, ctx: core.Context
) -> None:
    write_config('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    live(fake_claude)
    keepalive.bind(ctx.paths, "k", core.read_sessions(ctx, include_all=False)[0])
    shown = key("stop", answers="y\n\n", screen=screen)
    assert "error: demo is the keepalive session 'k'; `cc stop --force`" in shown
    assert ["stop", ID] not in fake_claude.argvs()


def test_restart_asks_first(fake_claude: FakeClaude, screen: Screen) -> None:
    live(fake_claude)
    assert ["respawn", ID] not in fake_claude.argvs()
    shown = key("restart", answers="y\n\n", screen=screen)
    assert f"respawned demo ({ID})" in shown
    assert ["respawn", ID] in fake_claude.argvs()


def test_heal(fake_claude: FakeClaude, screen: Screen, monkeypatch: pytest.MonkeyPatch) -> None:
    live(fake_claude)
    healed: list[str] = []

    def heal(_ctx: core.Context, ref: str) -> core.HealResult:
        healed.append(ref)
        msg = "cannot verify"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "heal_session", heal)
    shown = key("heal", answers="\n", screen=screen)
    assert healed == [ID]
    assert "error: cannot verify" in shown
    assert shown.rstrip().endswith("(enter to go back)")


def test_send_asks_for_the_message(
    fake_claude: FakeClaude, screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(fake_claude)
    sent: list[tuple[str, str]] = []

    def send(_ctx: core.Context, ref: str, request: core.SendRequest) -> core.SendResult:
        sent.append((ref, request.text))
        msg = "stop here"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "send_message", send)
    key("send", answers="\n", screen=screen)
    assert sent == []  # empty: cancelled
    shown = key("send", answers="run the tests\n\n", screen=screen)
    assert "message to demo (0a0a0a0a)" in shown
    assert sent == [(ID, "run the tests")]


def test_rename_asks_for_the_name(
    fake_claude: FakeClaude, screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(fake_claude)
    renamed: list[tuple[str, str]] = []

    def rename(_ctx: core.Context, ref: str, new_name: str) -> core.SendResult:
        renamed.append((ref, new_name))
        msg = "stop here"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "rename_session", rename)
    shown = key("rename", answers="better\n\n", screen=screen)
    assert "new name for demo" in shown
    assert renamed == [(ID, "better")]


def test_keep_toggles_a_keepalive_session(
    fake_claude: FakeClaude, screen: Screen, ctx: core.Context
) -> None:
    write_config('[[keepalive]]\nkey = "k"\nname = "demo"\npermission = "plan"\n')
    live(fake_claude)
    keepalive.bind(ctx.paths, "k", core.read_sessions(ctx, include_all=False)[0])
    assert "keepalive k (demo): paused" in key("keep", answers="\n", screen=screen)
    assert keepalive.is_paused(ctx.paths, "k")
    assert "keepalive k (demo): supervised" in key("keep", answers="\n", screen=screen)
    assert not keepalive.is_paused(ctx.paths, "k")
    shown = key("keep", "0b0b0b0b", answers="\n", screen=screen)
    assert "busy-one (0b0b0b0b) is not a keepalive session" in shown


def test_peek_pages_the_whole_screen(
    fake_claude: FakeClaude, screen: Screen, tmp_path: Path
) -> None:
    live(fake_claude)
    fake_claude.logs(ID, "hello from the session\n")
    shown = key("peek", answers="\n", screen=screen)  # no pager: printed, then a pause
    assert "hello from the session" in shown
    record = tmp_path / "paged.txt"
    tool(fake_claude.bin_dir, "less", record)
    shown = key("peek", screen=screen)
    assert record.read_text().startswith("-R +G|")
    assert "hello from the session" in record.read_text()


def test_copy_puts_the_id_or_phone_link_on_the_clipboard(
    fake_claude: FakeClaude, screen: Screen, tmp_path: Path
) -> None:
    live(fake_claude)
    fake_claude.logs(ID, "")
    shown = key("copy", answers="\n", screen=screen)
    assert "no clipboard tool" in shown
    assert shown.rstrip().endswith(ID) or ID in shown
    record = tmp_path / "copied.txt"
    tool(fake_claude.bin_dir, "pbcopy", record)
    # It says what it copied, and returns without waiting for enter (no answers are typed).
    assert key("copy", screen=screen) == f"copied the id: {ID}\n"
    assert record.read_text() == f"|{ID}"
    link = "https://claude.ai/code/session_0000000000000000"
    fake_claude.logs(ID, f"Remote Control: {link}\n")
    assert key("copy", screen=screen) == f"copied the phone link: {link}\n"
    assert record.read_text() == f"|{link}"


def test_open_opens_the_folder(fake_claude: FakeClaude, screen: Screen, tmp_path: Path) -> None:
    live(fake_claude)
    assert "/home/user/project" in key("open", answers="\n", screen=screen)
    record = tmp_path / "opened.txt"
    tool(fake_claude.bin_dir, "open", record)
    assert key("open", screen=screen) == "opened /home/user/project\n"
    assert record.read_text().startswith("/home/user/project|")


def test_no_selection_does_nothing_and_an_unknown_verb_is_refused(
    fake_claude: FakeClaude, screen: Screen
) -> None:
    live(fake_claude)
    assert key("stop", "", screen=screen) == ""
    assert runner.invoke(cli.app, ["_key", "explode", ID]).exit_code == 2


# --- reloads, scope and help ----------------------------------------------------------------------


def test_lines_reload_the_same_scope_and_alt_a_shows_stopped_ones(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    stopped = {
        **fixture_json("agents_live.json")[0],
        "id": "0f0f0f0f",
        "sessionId": "00000000-0000-4000-8000-00000000000f",
        "name": "old",
    }
    stopped.update(pid=None, status=None, state="stopped", startedAt=None)
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents([*fixture_json("agents_live.json"), stopped], include_all=True)
    state = tmp_path / "scope.json"
    picker.Scope().save(state)

    def refs(*args: str) -> list[str]:
        result = runner.invoke(cli.app, ["_lines", str(state), *args])
        assert result.exit_code == 0, result.output
        header, *rows = result.output.splitlines()
        assert "NAME" in header
        return [row.split("\t")[1] for row in rows]

    assert "0f0f0f0f" not in refs()
    assert "0f0f0f0f" in refs("--all")
    assert "0f0f0f0f" in refs()  # the scope stays as alt-a left it
    assert "0f0f0f0f" not in refs("--all")


def test_lines_for_a_left_out_session_keep_its_filter(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    state = tmp_path / "scope.json"
    picker.Scope(pick="live", action="stop it").save(state)
    result = runner.invoke(cli.app, ["_lines", str(state)])
    rows = result.output.splitlines()[1:]
    assert {row.split("\t")[1] for row in rows} == {
        "0a0a0a0a",
        "0b0b0b0b",
        "0c0c0c0c",
        "0d0d0d0d",
        "0e0e0e0e",
    }
    assert all("enter: stop it" in row for row in rows)


def test_alt_digits_choose_an_account(tmp_path: Path) -> None:
    state = tmp_path / "scope.json"
    picker.Scope(accounts=("home", "work")).save(state)
    assert picker.rescope(state, account=2).account == "work"
    assert picker.rescope(state, account=7).account == "work"  # no seventh: unchanged
    assert picker.rescope(state, account=0).account == ""


def test_the_help_key_switches_the_preview_to_the_keys(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents([])
    state = tmp_path / "scope.json"
    picker.Scope(help_lines=("enter       attach", "^X          stop")).save(state)
    args = ["_preview", "--state", str(state), "--", ID, "demo", "card"]
    assert runner.invoke(cli.app, args).output == "demo\n"
    assert runner.invoke(cli.app, ["_help", str(state)]).exit_code == 0
    assert runner.invoke(cli.app, args).output == "enter       attach\n^X          stop\n"
    runner.invoke(cli.app, ["_help", str(state)])
    assert runner.invoke(cli.app, args).output == "demo\n"
    # A state file that cannot be read is the default scope, never a crash.
    state.write_text("{not json")
    assert picker.Scope.load(state) == picker.Scope()


# --- the keys that end the picker: fork, adopt, new -----------------------------------------------


def test_fork_new_and_adopt_end_the_picker_and_start_a_session(
    fake_claude: FakeClaude, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tty
    calls: list[tuple[str, object]] = []

    def stop_here(name: str, value: object) -> core.NewResult:
        calls.append((name, value))
        msg = "stop here"
        raise core.CcError(msg)

    monkeypatch.setattr(
        core,
        "resume_session",
        lambda _ctx, ref, *, detach, fork=None: stop_here("resume", (ref, detach, fork)),
    )
    monkeypatch.setattr(core, "new_session", lambda _ctx, request: stop_here("new", request.dir))
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.fzf_picks("ctrl-alt-f", f"demo  idle\t{ID}\tdemo")
    assert runner.invoke(cli.app, ["list"]).exit_code == 1
    assert calls == [("resume", (ID, False, core.NewRequest()))]
    fake_claude.tools.fzf_picks("alt-n", f"demo  idle\t{ID}\tdemo")
    runner.invoke(cli.app, ["list"])
    assert calls[-1] == ("new", "/home/user/project")
    # adopt asks first; no is no.
    fake_claude.tools.fzf_picks("ctrl-alt-a", f"editor-one  idle\t{EDITOR_UUID}\teditor-one")
    adopted = runner.invoke(cli.app, ["list"], input="n\n")
    assert "it will be STOPPED (SIGTERM)" in adopted.output, adopted.output
    assert len(calls) == 2
