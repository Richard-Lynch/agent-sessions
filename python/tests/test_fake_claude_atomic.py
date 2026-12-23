"""The fakes never show a reader (or a second writer) a half-written file.

The flake: https://github.com/Richard-Lynch/agent-sessions/issues/161

A tmux pane's fake claude writes `interactive/<pid>.json` as it starts, while ccs polls
`claude agents --json`. A write that truncates first leaves a window in which the fake's listing
reads the record empty or cut off, crashes with a `JSONDecodeError`, and ccs raises
`ClaudeFailedError` with that traceback. These tests hold a write open in that window, on demand.
"""

import ast
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_sessions import core
from tests import fake_claude as fake_module
from tests.conftest import FakeClaude

FAKE = Path(fake_module.__file__)
FAKES = FAKE.parent / "fakes"
READERS = 4
WAIT = 20.0  # a hung test, not a slow one: nothing here takes a second
FIRST = {"kind": "interactive", "sessionId": "a", "pid": os.getpid(), "name": "t1"}
SECOND = {**FIRST, "sessionId": "b" * 3000, "name": "t2" * 500}


def hold_the_next_write(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """`Path.write_text` writes half, says so, and waits: the window a reader could fall into."""
    half_written, release = threading.Event(), threading.Event()
    original = Path.write_text

    def held(self: Path, data: str, encoding: str | None = None, **kwargs: object) -> int:
        del kwargs
        if self.parent.name != "interactive":
            return original(self, data, encoding=encoding)
        with self.open("w", encoding=encoding) as out:
            out.write(data[: len(data) // 2])
            out.flush()
            half_written.set()
            assert release.wait(WAIT)
            out.write(data[len(data) // 2 :])
        return len(data)

    monkeypatch.setattr(Path, "write_text", held)
    return half_written, release


def test_ccs_reads_the_listing_while_a_pane_record_is_being_written(
    fake_claude: FakeClaude, ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real caller, `Claude.agents_json`, with several readers at the same moment."""
    listed = fake_claude.root / "interactive" / f"{os.getpid()}.json"
    listed.parent.mkdir()
    fake_module.publish(listed, json.dumps(FIRST))
    half_written, release = hold_the_next_write(monkeypatch)
    writer = threading.Thread(target=fake_module.publish, args=(listed, json.dumps(SECOND)))
    writer.start()
    try:
        assert half_written.wait(WAIT)
        with ThreadPoolExecutor(max_workers=READERS) as pool:
            during = list(pool.map(lambda _: ctx.claude.agents_json(include_all=False), range(8)))
    finally:
        release.set()
        writer.join()
    assert [json.loads(text) for text in during] == [[FIRST]] * 8  # the old record, whole
    assert json.loads(ctx.claude.agents_json(include_all=False)) == [SECOND]


def test_append_is_one_write_however_long_the_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`calls.jsonl` and the debug log are added to by several processes: one `write(2)` each."""
    writes: list[int] = []
    real = os.write

    def counting(fd: int, data: bytes) -> int:
        writes.append(len(data))
        return real(fd, data)

    monkeypatch.setattr(fake_module.os, "write", counting)
    target = tmp_path / "calls.jsonl"
    fake_module.append(target, "short\n")
    fake_module.append(target, "x" * 100_000 + "\n")  # above any buffer a text file has
    assert writes == [6, 100_001]
    assert target.read_text().splitlines() == ["short", "x" * 100_000]


def test_publish_writes_through_a_symlink(tmp_path: Path) -> None:
    """ccs links the debug file claude saved to the one it keeps: replacing it breaks the link."""
    final = tmp_path / "id.debug.log"
    final.write_text("old\n")
    link = tmp_path / "pending.debug.log"
    link.symlink_to(final.name)
    fake_module.publish(link, "new\n")
    assert link.is_symlink()
    assert final.read_text() == "new\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["id.debug.log", "pending.debug.log"]


def test_a_started_fake_resume_writes_its_debug_lines_through_the_saved_link(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    """The real `--bg --debug-file <link>` of the fake, as ccs leaves the saved path."""
    final = tmp_path / "id.debug.log"
    final.write_text("")
    link = tmp_path / "pending.debug.log"
    link.symlink_to(final.name)
    fake_claude.set("bg", stdout="x\n", debug_lines=["one", "two"])
    ctx.claude.run("--bg", "--debug-file", str(link), "prompt", timeout=WAIT)
    assert link.is_symlink()
    assert final.read_text() == "one\ntwo\n"


def test_publish_leaves_no_temporary_file_and_replaces_whole(tmp_path: Path) -> None:
    target = tmp_path / "x.json"
    fake_module.publish(target, "one")
    fake_module.publish(target, b"two")
    assert target.read_bytes() == b"two"
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


WRITE_MODES = set("wxa+")


def bare_writes(path: Path, helpers: set[str], *, appends_ok: bool) -> list[str]:
    """Where `path` writes a file outside the functions named in `helpers`: `write_text`,
    `write_bytes`, or `open` for writing (for appending too, unless `appends_ok`)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    inside = {
        id(n)
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef) and f.name in helpers
        for n in ast.walk(f)
    }
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in inside:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        args = [*node.args, *(k.value for k in node.keywords)]
        modes = [a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        modes = [m for m in modes if m and len(m) <= 3 and set(m) <= set("rwxabt+")]
        writing = [m for m in modes if set(m) & WRITE_MODES]
        only_appends = all("a" in m and not set(m) & set("wx+") for m in writing)
        if name in {"write_text", "write_bytes"} or (writing and not (only_appends and appends_ok)):
            found.append(f"{path.name} line {node.lineno}")
    return found


def test_the_fakes_write_nothing_except_through_their_helpers() -> None:
    """The fake claude replaces through `publish` and adds through `append`, nothing else. The fake
    tmux replaces its state file whole in `_save`; its logs are one short line added at a time."""
    assert bare_writes(FAKE, {"publish", "append"}, appends_ok=False) == []
    assert bare_writes(FAKES / "tmux.py", {"_save"}, appends_ok=True) == []
