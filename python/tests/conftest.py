"""Shared fixtures, test doubles, hypothesis profiles and this project's pytest settings.

Seeded by template-core: yours. pytest's base config is the template's pytest.toml; add markers and
warning filters in ``pytest_configure`` below.

The doubles here: a scratch HOME (so `~/.config/cc`, `~/.claude.json` and the state dir are the
test's), and a fake `claude` on PATH (`tests/fake_claude.py`) driven by files the test writes. No
test calls the real `claude`.
"""

import json
import os
import socket
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import settings

from agent_sessions import config, core, supervise
from agent_sessions.claude import attach_pty, trust, view
from agent_sessions.claude.process import ambient_env
from agent_sessions.crew import mailbox

# Profiles: `standard` by default. Pick another on the command line: `make test
# ARGS="--hypothesis-profile=thorough"` (more examples, before a release, say) or `quick` (a fast
# local loop).
# No deadline in any: CI runners are slow and noisy. Tests can't read os.environ (banned), so the
# profile is chosen on the command line, never from an environment variable.
settings.register_profile("standard", max_examples=100, deadline=None)
settings.register_profile("quick", max_examples=10, deadline=None)
settings.register_profile("thorough", max_examples=1000, deadline=None)
settings.load_profile("standard")

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
FAKES = Path(__file__).parent / "fakes"


def pytest_configure(config: pytest.Config) -> None:
    """This project's markers and warning filters, added to the template's pytest.toml.

    pytest.toml registers `slow` and `integration`. Add a marker with
    ``config.addinivalue_line("markers", "name: what it means")``, and a dependency's warning you
    accept as a "filterwarnings" line naming its module.
    """


@pytest.fixture(autouse=True)
def outside_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite may run from inside a Claude session; no test sees that session's variables."""
    for name in ambient_env():
        if name.startswith("CLAUDE") or name == "CCS_ACCOUNT":
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def no_real_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test shows a real macOS notification: a supervisor without a fake notifier fails."""

    def refuse(title: str, message: str) -> None:
        pytest.fail(f"a test tried a real notification: {title}: {message}")

    monkeypatch.setattr(supervise, "notify_macos", refuse)


@pytest.fixture(autouse=True)
def no_landing_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fake send lands its notice at once or never: no test waits for the transcript."""
    monkeypatch.setattr(mailbox, "LANDING_WAIT", 0.0)


def land(ctx: core.Context, uuid: str, text: str, kind: str = "user") -> None:
    """Write `text` to the session's transcript, as Claude Code does with a prompt it took."""
    path = ctx.paths.projects_dir / "project" / f"{uuid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, object] = {"type": kind, "timestamp": datetime.now(tz=UTC).isoformat()}
    row |= {"message": {"content": text}} if kind == "user" else {"content": text}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")


Send = Callable[[core.Context, str, core.SendRequest], core.SendResult]


def pasted(note: Callable[[str, str], object], notice: str = "") -> Send:
    """A `core.send_message` that only calls `note(uuid, text)`."""

    def send(_ctx: core.Context, uuid: str, request: core.SendRequest) -> core.SendResult:
        note(uuid, request.text)
        seen = view.parse_view([], [])
        session = core.Session("background", uuid[:8], uuid, "", "", 1, "idle", None, None)
        return core.SendResult(session, request.text, seen, seen, "queued", notice, notice)

    return send


def landing(sent: list[str] | None = None, notice: str = "") -> Send:
    """A `core.send_message` whose text reaches the recipient's transcript; noted in `sent`."""

    def send(ctx: core.Context, uuid: str, request: core.SendRequest) -> core.SendResult:
        if sent is not None:
            sent.append(request.text)
        return pasted(lambda uuid, text: land(ctx, uuid, text), notice)(ctx, uuid, request)

    return send


@pytest.fixture(autouse=True)
def bg_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The package default is tmux (issue #13); a test starts on bg unless it asks for tmux."""
    init = config.NewDefaults.__init__
    names = init.__code__.co_varnames[1 : init.__code__.co_argcount]
    defaults = list(init.__defaults__ or ())
    defaults[names.index("backend") - (len(names) - len(defaults))] = "bg"
    monkeypatch.setattr(init, "__defaults__", tuple(defaults))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch HOME: `Path.home()` and every `~` cc expands point here."""
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)  # the zsh init file goes under HOME too
    monkeypatch.setattr(trust, "GRANT_SETTLE", 0.0)
    # ccs's own attach clients are noted per test, never in the machine-wide temp folder.
    monkeypatch.setattr(attach_pty, "helpers_dir", lambda: tmp_path / "ccs-attach")
    return path


def install_fake(source: Path, bin_dir: Path, name: str) -> Path:
    """Copy a fake onto `bin_dir` with a shebang naming this interpreter (PATH has no python3)."""
    exe = bin_dir / name
    body = source.read_text(encoding="utf-8").split("\n", 1)[1]
    exe.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe


@dataclass
class FakeTools:
    """Drives the fake `ps`, `tmux` and `fzf` (`tests/fakes/`), all reading `root`."""

    root: Path
    bin_dir: Path
    tmux_dir: Path

    def ps_table(self, text: str) -> None:
        (self.root / "ps_table.txt").write_text(text, encoding="utf-8")

    def ps_args(self, text: str) -> None:
        (self.root / "ps_args.txt").write_text(text, encoding="utf-8")

    def lstart(self, pid: int, text: str = "Mon  5 Jan 09:00:00 2026\n") -> None:
        """A fixed start time for a pid (also when CCS_FAKE_PS_REAL=1)."""
        (self.root / f"lstart-{pid}.txt").write_text(text, encoding="utf-8")

    def gone(self, pid: int) -> None:
        """`ps -o lstart= -p pid` now says there is no such process."""
        (self.root / f"gone-{pid}").touch()

    def tmux_server(self, name: str, panes: str = "") -> Path:
        """A socket named `name` in the tmux directory, answering with `panes`."""
        self.tmux_dir.mkdir(parents=True, exist_ok=True)
        path = self.tmux_dir / name
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
        if panes:
            (self.root / f"tmux_{name}.txt").write_text(panes, encoding="utf-8")
        return path

    def fzf_picks(self, key: str, line: str) -> None:
        (self.root / "fzf_out.txt").write_text(f"{key}\n{line}\n", encoding="utf-8")

    def fzf_input(self) -> str:
        return (self.root / "fzf_in.txt").read_text(encoding="utf-8")

    def fzf_version(self, text: str) -> None:
        """What `fzf --version` prints (without this, 0.70.0: too old to track a reload)."""
        (self.root / "fzf_version.txt").write_text(text, encoding="utf-8")

    def remove(self, name: str) -> None:
        (self.bin_dir / name).unlink()


@dataclass
class FakeClaude:
    """Drives `tests/fake_claude.py`: what it prints, and what it was asked."""

    root: Path
    bin_dir: Path
    tools: FakeTools
    home: Path

    def set(self, command: str, **spec: object) -> None:
        """`stdout`, `stderr`, `rc`, `sleep` (and `debug_lines` for `bg`) for one command."""
        (self.root / f"{command}.json").write_text(json.dumps(spec), encoding="utf-8")

    def agents(
        self,
        records: list[dict[str, object]] | str,
        *,
        include_all: bool = False,
        call: int | None = None,
        before_start: bool = False,
    ) -> None:
        """What `agents --json` (or `--all`) prints: records, or raw text.

        With `call=n` only the n-th call answers this way. With `before_start` every call answers
        this way until the first `--bg` (the state a resume starts from); then the plain one does.
        """
        base = "agents_all" if include_all else "agents"
        name = f"{base}.{call}.json" if call else f"{base}.json"
        if before_start:
            name = f"{base}.before.json"
        text = records if isinstance(records, str) else json.dumps(records)
        (self.root / name).write_text(text, encoding="utf-8")

    def screen(self, session_id: str, name: str, after: str | None = None) -> None:
        """What the fake's `attach <id>` draws: `fixtures/screens/<name>.*`, then `after`."""
        screens = self.root / "screens"
        screens.mkdir(exist_ok=True)
        for stem, fixture in ((session_id, name), (f"{session_id}.after", after)):
            if fixture is None:
                continue
            source = screen_fixture(fixture)
            (screens / f"{stem}{source.suffix}").write_bytes(source.read_bytes())

    def typed(self) -> bytes:
        """Everything the fake attach client received on its pty."""
        path = self.root / "attach_input.bin"
        return path.read_bytes() if path.exists() else b""

    def logs(self, session_id: str, text: str) -> None:
        (self.root / "logs").mkdir(exist_ok=True)
        (self.root / "logs" / f"{session_id}.txt").write_bytes(text.encode("utf-8"))

    def process(
        self, session_id: str, bridge: object, *, pid: int = 1001, folder: str = ".claude"
    ) -> None:
        """What the running process says about itself (`~/<folder>/sessions/<pid>.json`)."""
        path = self.home / folder / "sessions" / f"{pid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"pid": pid, "sessionId": session_id, "bridgeSessionId": bridge}
        path.write_text(json.dumps(record), encoding="utf-8")

    def calls(self) -> list[dict[str, object]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def bg_call(self) -> dict[str, object]:
        """The one `--bg` call: its argv, cwd and the CLAUDE* variables the child saw."""
        for call in self.calls():
            argv = call["argv"]
            if isinstance(argv, list) and argv[:1] == ["--bg"]:
                return call
        msg = "the fake claude was never asked to start a session"
        raise AssertionError(msg)

    def argvs(self) -> list[list[str]]:
        return [
            [str(word) for word in call["argv"]]
            for call in self.calls()
            if isinstance(call["argv"], list)
        ]


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path) -> FakeClaude:
    """The fake `claude` first on PATH, answering from `tmp_path/fake-claude`."""
    root = tmp_path / "fake-claude"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_fake(FAKE_CLAUDE, bin_dir, "claude")
    tools_dir = tmp_path / "fake-tools"
    tools_dir.mkdir()
    for tool in ("ps", "tmux", "fzf"):
        install_fake(FAKES / f"{tool}.py", bin_dir, tool)
    (tools_dir / "ps_table.txt").write_text((FIXTURES / "ps_table.txt").read_text())
    (tools_dir / "ps_args.txt").write_text((FIXTURES / "ps_args.txt").read_text())
    monkeypatch.setenv("CCS_FAKE_CLAUDE_DIR", str(root))
    monkeypatch.setenv("CCS_FAKE_TOOLS_DIR", str(tools_dir))
    # tmux (and cc) resolve the socket directory under TMUX_TMPDIR: the fake servers live there.
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmux-tmp"))
    # Not inside any pane: a test that runs `ccs` from a pane of the fake server says which one.
    monkeypatch.delenv("TMUX_PANE", raising=False)
    # Only the fakes: the real ps/tmux/fzf must never answer, whatever the host has.
    monkeypatch.setenv("PATH", str(bin_dir))
    tools = FakeTools(
        root=tools_dir, bin_dir=bin_dir, tmux_dir=tmp_path / "tmux-tmp" / f"tmux-{os.getuid()}"
    )
    return FakeClaude(root=root, bin_dir=bin_dir, tools=tools, home=home)


@pytest.fixture
def ctx(fake_claude: FakeClaude, home: Path) -> core.Context:
    """A core Context over the fake claude and the scratch home."""
    return core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)


@pytest.fixture
def trusted_tmp(tmp_path: Path, home: Path) -> Path:
    """Claude trusts `tmp_path`, and every folder under it (not a git repo, so trust inherits).

    For tests about something other than trust that resume or adopt a session living there:
    `resume` and `adopt` refuse an untrusted folder before claude runs.
    """
    (home / ".claude.json").write_text(
        json.dumps({"projects": {str(tmp_path.resolve()): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    return tmp_path


def screen_fixture(name: str) -> Path:
    """`fixtures/screens/<name>.bin` (a recording) or `.txt` (synthetic)."""
    for suffix in (".bin", ".txt"):
        path = FIXTURES / "screens" / f"{name}{suffix}"
        if path.exists():
            return path
    msg = f"no screen fixture named {name!r}"
    raise FileNotFoundError(msg)


def fixture_json(name: str) -> list[dict[str, object]]:
    """A synthetic `agents --json` fixture by file name."""
    loaded = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, list)
    return loaded
