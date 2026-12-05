"""Shared fixtures, test doubles, hypothesis profiles and this project's pytest settings.

Seeded by template-core: yours. pytest's base config is the template's pytest.toml; add markers and
warning filters in ``pytest_configure`` below.

The doubles here: a scratch HOME (so `~/.config/cc`, `~/.claude.json` and the state dir are the
test's), and a fake `claude` on PATH (`tests/fake_claude.py`) driven by files the test writes. No
test calls the real `claude`.
"""

import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import settings

from agent_sessions import core
from agent_sessions.claude import trust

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


def pytest_configure(config: pytest.Config) -> None:
    """This project's markers and warning filters, added to the template's pytest.toml.

    pytest.toml registers `slow` and `integration`. Add a marker with
    ``config.addinivalue_line("markers", "name: what it means")``, and a dependency's warning you
    accept as a "filterwarnings" line naming its module.
    """


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch HOME: `Path.home()` and every `~` cc expands point here."""
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setattr(trust, "GRANT_SETTLE", 0.0)
    return path


@dataclass
class FakeClaude:
    """Drives `tests/fake_claude.py`: what it prints, and what it was asked."""

    root: Path
    bin_dir: Path

    def set(self, command: str, **spec: object) -> None:
        """`stdout`, `stderr`, `rc`, `sleep` (and `debug_lines` for `bg`) for one command."""
        (self.root / f"{command}.json").write_text(json.dumps(spec), encoding="utf-8")

    def agents(self, records: list[dict[str, object]] | str, *, include_all: bool = False) -> None:
        """What `agents --json` (or `--all`) prints: records, or raw text."""
        name = "agents_all.json" if include_all else "agents.json"
        text = records if isinstance(records, str) else json.dumps(records)
        (self.root / name).write_text(text, encoding="utf-8")

    def logs(self, session_id: str, text: str) -> None:
        (self.root / "logs").mkdir(exist_ok=True)
        (self.root / "logs" / f"{session_id}.txt").write_text(text, encoding="utf-8")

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
    del home
    root = tmp_path / "fake-claude"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    # The fake's shebang names this interpreter: the test's PATH has no python3 of its own.
    body = FAKE_CLAUDE.read_text(encoding="utf-8").split("\n", 1)[1]
    exe.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("CCS_FAKE_CLAUDE_DIR", str(root))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return FakeClaude(root=root, bin_dir=bin_dir)


@pytest.fixture
def ctx(fake_claude: FakeClaude, home: Path) -> core.Context:
    """A core Context over the fake claude and the scratch home."""
    del fake_claude
    return core.Context.load(home)


def fixture_json(name: str) -> list[dict[str, object]]:
    """A synthetic `agents --json` fixture by file name."""
    loaded = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, list)
    return loaded
