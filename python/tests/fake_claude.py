#!/usr/bin/env python3
"""A fake `claude` executable for the tests: answers from files in `$CCS_FAKE_CLAUDE_DIR`.

No test may call the real `claude`; the `fake_claude` fixture copies this file onto PATH. Each call
appends a line to `calls.jsonl` (argv, cwd, the CLAUDE* variables it saw). An optional
`<command>.json` sets `stdout`, `stderr`, `rc` and `sleep` for a command; the data files are
`agents.json` / `agents_all.json` (printed by `agents --json [--all]`; `agents_all.<n>.json`
answers the n-th call instead, when present) and `logs/<id>.txt`.
`--bg` also writes `bg.json`'s `debug_lines` into the `--debug-file` it was given, as claude would
(`{ts}` in a line becomes the current timestamp, so the lines belong to this generation).
Every file it writes goes through `publish` (replace) or `append` (add): a reader, or a second
writer, never sees one half written.
A start that connects (`state=connected`) also gives each process its `sessions/<pid>.json` with the
Remote Control session `BRIDGE`, or the spec's `bridge` (null: turned off); `stop` removes it.
`mcp add` / `mcp remove` keep `mcpServers` in the global config file, as claude does (`_mcp`).

Accounts: each call also logs `config_dir`, the `CLAUDE_CONFIG_DIR` it saw (`null` when unset).
With the variable set, `agents --json` answers from `accounts/<basename of the dir>/` instead of
the root when a test created that folder, and `auth status --json` prints `auth/<basename>.json`
(`auth/home.json` when unset), else a logged-out answer.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


def publish(path: Path, content: str | bytes) -> None:
    """Write `path` so that a reader sees the old file or the whole new one, never half of it.

    `Path.write_text` truncates the file first and writes after, so a `claude agents --json` that
    reads in between finds it empty or cut off, and crashes. The content goes to a sibling that
    no `*.json` glob matches and is renamed over the target, which is atomic on one filesystem.
    A symlink is written through, as `write_text` does: ccs links the debug file claude saved to
    the one it keeps, and the rename must not replace that link.
    The flake: https://github.com/Richard-Lynch/agent-sessions/issues/161
    """
    target = Path(os.path.realpath(path))
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    if isinstance(content, str):
        temp.write_text(content, encoding="utf-8")
    else:
        temp.write_bytes(content)
    temp.replace(target)


def append(path: Path, text: str) -> None:
    """Add `text` to `path` in one `write(2)` on an append-mode descriptor.

    Concurrent appenders cannot interleave, and a reader sees whole lines only: a buffered
    `open("a")` splits a write above its buffer size (8 KiB) into several calls.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def _spec(root: Path, name: str) -> dict[str, object]:
    path = root / f"{name}.json"
    if not path.exists():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _answer(spec: dict[str, object], default_stdout: str = "") -> None:
    delay = spec.get("sleep", 0)
    if isinstance(delay, int | float) and delay:
        time.sleep(delay)
    stdout = spec.get("stdout", default_stdout)
    stderr = spec.get("stderr", "")
    sys.stdout.write(stdout if isinstance(stdout, str) else default_stdout)
    sys.stderr.write(stderr if isinstance(stderr, str) else "")
    rc = spec.get("rc", 0)
    sys.exit(rc if isinstance(rc, int) else 0)


BRIDGE = "session_0000000000000000"

# The prompts typed while recording `fixtures/screens/real_*.bin`; an after-screen shows the
# text the test typed in their place.
RECORDED_PROMPTS = (
    (
        b"Use the Write tool to create the file /tmp/demo-recording/hello.txt containing the single"
        b" word hi. Do nothing else."
    ),
    b"Use the Bash tool to run exactly this command and nothing else: echo view-spike",
)


def _screen_file(screens: Path, stem: str) -> Path | None:
    for suffix in (".bin", ".txt"):
        path = screens / f"{stem}{suffix}"
        if path.exists():
            return path
    return None


def _show(data: bytes) -> None:
    sys.stdout.buffer.write(b"\x1b[2J\x1b[H" + data)
    sys.stdout.flush()


def _attach(root: Path, session_id: str) -> None:
    """A TUI on the pty: shows `screens/<id>.txt`, records what is typed, swaps screens on Enter.

    Screens are `.bin` recordings or `.txt`; `screens/<id>.after.*` is shown after Enter, with
    `{text}` or a recorded prompt replaced by the typed text. Ctrl+Z exits 0. A missing screen file
    means the client shows nothing (a hung attach). `attach.json` may set `sleep` first.
    """
    import termios  # ruff: ignore[import-outside-top-level] only the fake TUI needs it
    import tty  # ruff: ignore[import-outside-top-level] same

    spec = _spec(root, "attach")
    delay = spec.get("sleep", 0)
    if isinstance(delay, int | float) and delay:
        time.sleep(delay)
    screens = root / "screens"
    first = _screen_file(screens, session_id)
    after = _screen_file(screens, f"{session_id}.after")
    typing = _screen_file(screens, f"{session_id}.typing")  # shown once a paste has landed
    stashed = _screen_file(screens, f"{session_id}.stashed")  # shown after Ctrl+S
    if first is not None:
        _show(first.read_bytes())
    typed = bytearray()
    attrs = termios.tcgetattr(0)
    tty.setraw(0)
    try:
        while True:
            chunk = os.read(0, 4096)
            if not chunk:
                break
            typed.extend(chunk)
            publish(root / "attach_input.bin", bytes(typed))
            if b"\x1a" in chunk:
                break
            if chunk == b"\x13" and stashed is not None:
                _show(stashed.read_bytes())
            if b"\x1b[201~" in chunk and typing is not None:
                pasted = bytes(typed).split(b"\x1b[200~")[-1].split(b"\x1b[201~")[0]
                _show(typing.read_bytes().replace(b"{text}", pasted))
            if b"\r" in chunk and after is not None:
                text = bytes(typed).replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b"")
                text = text.replace(b"\r", b"").strip()
                shown = text[
                    :60
                ]  # a long paste is recorded in full but shown short, as a TUI would
                data = after.read_bytes().replace(b"{text}", shown)
                for recorded in RECORDED_PROMPTS:
                    data = data.replace(recorded, shown)
                _show(data)
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, attrs)
    sys.exit(0)


def _agents(root: Path, data_root: Path, argv: list[str]) -> None:
    base = "agents_all" if "--all" in argv else "agents"
    counter = data_root / f"{base}.calls"
    fd = os.open(counter, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # held until the fd closes, after the write below
        n = int(os.pread(fd, 32, 0).strip() or b"0") + 1
        os.ftruncate(fd, 0)
        os.pwrite(fd, str(n).encode(), 0)
    finally:
        os.close(fd)
    # The n-th call answers from `<base>.<n>.json` when a test staged one (state changes
    # between reads, as after `--bg --resume`), else from `<base>.json`.
    data = data_root / f"{base}.{n}.json"
    # `<base>.before.json` answers every call until the first `--bg` (the state a resume or an
    # adopt starts from), however many reads cc makes first.
    before = data_root / f"{base}.before.json"
    if not data.exists() and before.exists() and not (root / "bg.started").exists():
        data = before
    if not data.exists():
        data = data_root / f"{base}.json"
    if not data.exists():  # `--all` lists the live sessions too: none staged, the live ones
        data = data_root / "agents.json"
    text = data.read_text(encoding="utf-8") if data.exists() else "[]"
    # A call's own spec (`agents_all_cmd.3`) wins, then the base's (`agents_all_cmd`: every `--all`
    # call), then `agents_cmd`: every listing.
    _answer(
        _spec(root, f"{base}_cmd.{n}") or _spec(root, f"{base}_cmd") or _spec(root, "agents_cmd"),
        _with_interactive(data_root, _after_rm(root, _after_stops(root, data_root, text))),
    )


def _account_dir() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")  # ruff: ignore[banned-api] this is the fake
    return Path(config_dir) if config_dir else Path.home() / ".claude"


def _process_file(pid: int) -> Path:
    """`<account dir>/sessions/<pid>.json`, as every real claude process keeps one."""
    return _account_dir() / "sessions" / f"{pid}.json"


def _write_process(spec: dict[str, object], pid: int, session_id: object) -> None:
    lines = spec.get("debug_lines")
    if not isinstance(lines, list) or not any("state=connected" in str(x) for x in lines):
        return
    path = _process_file(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    bridge = spec.get("bridge", BRIDGE)
    record = {"pid": pid, "sessionId": session_id, "bridgeSessionId": bridge}
    publish(path, json.dumps(record))


def _running(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return ") Z " not in stat.read_text()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _with_interactive(data_root: Path, text: str) -> str:
    """The listing plus every interactive fake claude (a tmux pane's) still running."""
    folder = data_root / "interactive"
    if not folder.is_dir():
        return text
    try:
        records = json.loads(text)
    except ValueError:
        return text
    for path in sorted(folder.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:  # the pane's claude exited (SIGTERM) after the glob listed it
            continue
        if _running(int(record["pid"])):
            records.append(record)
    return json.dumps(records)


def _worktree(argv: list[str], spec: dict[str, object]) -> None:
    """`--worktree NAME`: claude makes `.claude/worktrees/NAME` (branch `worktree-NAME`) in the cwd.

    An existing folder is left alone (claude reuses it). `worktree_file` in the spec names a file
    written into a new one, as a hook or claude itself might leave one.
    """
    if "--worktree" not in argv:
        return
    name = argv[argv.index("--worktree") + 1]
    path = Path.cwd() / ".claude" / "worktrees" / name
    if path.exists():
        return
    git = ["git", "worktree", "add", "-q", "-b", f"worktree-{name}", str(path)]
    subprocess.run(git, check=True, capture_output=True, cwd=Path.cwd())
    extra = spec.get("worktree_file")
    if isinstance(extra, str):
        (path / extra).write_text("left by claude\n")


def _interactive(root: Path, data_root: Path, argv: list[str]) -> None:
    """An interactive claude, as a tmux pane runs it: listed while it runs, 143 on SIGTERM.

    `interactive.json` may set `debug_lines` (written to `--debug-file`), `rc` (exit at once, a
    crash), `status`, or `session_id` (the conversation it says it is: a copy).
    """
    uuid = argv[1]
    spec = _spec(root, "interactive")
    _worktree(argv, spec)
    lines = spec.get("debug_lines")
    if "--debug-file" in argv and isinstance(lines, list):
        now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        debug = Path(argv[argv.index("--debug-file") + 1])
        debug.parent.mkdir(parents=True, exist_ok=True)
        append(debug, "".join(f"{str(line).replace('{ts}', now)}\n" for line in lines))
    tools = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] the fake's seam
    rc = spec.get("rc")
    if isinstance(rc, int):
        publish(tools / f"exit-{os.getpid()}", str(rc))
        sys.exit(rc)
    folder = data_root / "interactive"
    folder.mkdir(parents=True, exist_ok=True)
    listed = folder / f"{os.getpid()}.json"
    record = {
        "kind": "interactive",
        "sessionId": spec.get("session_id", uuid),
        "name": argv[argv.index("--name") + 1] if "--name" in argv else "",
        "cwd": str(Path.cwd()),
        "pid": os.getpid(),
        "status": spec.get("status", "idle"),
        "startedAt": int(time.time() * 1000),
    }
    _write_process(spec, os.getpid(), record["sessionId"])
    publish(listed, json.dumps(record))

    def on_term(signum: int, frame: object) -> None:
        del signum, frame
        _process_file(os.getpid()).unlink(missing_ok=True)
        listed.unlink(missing_ok=True)
        publish(tools / f"exit-{os.getpid()}", "143")
        sys.exit(143)

    signal.signal(signal.SIGTERM, on_term)
    time.sleep(600)
    listed.unlink(missing_ok=True)
    sys.exit(0)


def _after_stops(root: Path, data_root: Path, text: str) -> str:
    """The listing with every session `stop` stopped since the last start: no pid, stopped.

    Stops are kept per account (its listing folder): another account's job can share the id.
    """
    stopped = root / "stopped.json"
    if not stopped.exists():
        return text
    ids = {
        key.removeprefix(f"{data_root}|")
        for key in json.loads(stopped.read_text(encoding="utf-8"))
        if key.startswith(f"{data_root}|")
    }
    try:
        records = json.loads(text)
    except ValueError:
        return text
    if not isinstance(records, list):
        return text
    for record in records:
        if isinstance(record, dict) and record.get("id") in ids:
            record.pop("pid", None)
            record.pop("status", None)
            record["state"] = "stopped"
    return json.dumps(records)


def _stop(root: Path, data_root: Path, job_id: str) -> None:
    """`stop <id>` as claude does it: the process exits, and the listing shows it stopped.

    The pid becomes gone for the fake `ps`; the next `--bg` or `respawn` undoes it all.
    """
    spec = _spec(root, "stop")
    if spec.get("rc", 0) == 0:
        stopped = root / "stopped.json"
        ids = json.loads(stopped.read_text(encoding="utf-8")) if stopped.exists() else []
        publish(stopped, json.dumps([*ids, f"{data_root}|{job_id}"]))
        tools = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] the fake's seam
        gone = root / "fake_gone.json"
        pids = json.loads(gone.read_text(encoding="utf-8")) if gone.exists() else []
        for data in sorted(data_root.glob("agents*.json")):
            try:
                records = json.loads(data.read_text(encoding="utf-8"))
            except ValueError:
                continue
            for record in records if isinstance(records, list) else []:
                pid = record.get("pid") if isinstance(record, dict) else None
                if record.get("id") == job_id and isinstance(pid, int):
                    (tools / f"gone-{pid}").touch()
                    _process_file(pid).unlink(missing_ok=True)
                    pids.append(pid)
        publish(gone, json.dumps(pids))
    _answer(spec, f"stopped {job_id}\n")


def _end(root: Path, data_root: Path, argv: list[str]) -> None:
    """`stop <id>` or `rm <id>`."""
    if argv[0] == "stop":
        _stop(root, data_root, argv[1])
    _rm(root, argv[1])


def _rm(root: Path, job_id: str) -> None:
    """`rm <id>` as claude does it: the job and its saved flags go; the transcript stays.

    It is listed again after the next `--bg` that starts. `rm.json` may set `ignored` (says it did,
    and did not) or `dropped` (did, whatever its `rc` says).
    """
    spec = _spec(root, "rm")
    if spec.get("dropped") or (spec.get("rc", 0) == 0 and not spec.get("ignored")):
        publish(root / "removed.json", json.dumps([job_id]))
        shutil.rmtree(_account_dir() / "jobs" / job_id, ignore_errors=True)
    _answer(spec, f"removed {job_id}\n")


def _after_rm(root: Path, text: str) -> str:
    """The listing without a session `rm` removed since the last start."""
    removed = root / "removed.json"
    if not removed.exists():
        return text
    ids = set(json.loads(removed.read_text(encoding="utf-8")))
    return json.dumps([r for r in json.loads(text) if r.get("id") not in ids])


def _revive(root: Path) -> None:
    """A start or a respawn: what `stop` made gone runs again (the tests reuse pids)."""
    (root / "stopped.json").unlink(missing_ok=True)
    (root / "removed.json").unlink(missing_ok=True)
    gone = root / "fake_gone.json"
    if gone.exists():
        tools = Path(os.environ["CCS_FAKE_TOOLS_DIR"])  # ruff: ignore[banned-api] the fake's seam
        for pid in json.loads(gone.read_text(encoding="utf-8")):
            (tools / f"gone-{pid}").unlink(missing_ok=True)
        gone.unlink()


def _auth_status(root: Path, config_dir: str | None) -> None:
    answer = root / "auth" / f"{Path(config_dir).name if config_dir else 'home'}.json"
    text = answer.read_text(encoding="utf-8") if answer.exists() else '{"loggedIn": false}'
    _answer({}, text)


def _mcp(root: Path, argv: list[str], config_dir: str | None) -> None:
    """`mcp add -s user <name> -- <cmd…>` / `mcp remove <name> -s user`, on the global config.

    As claude does: the user-scope servers live in `mcpServers` of `$CLAUDE_CONFIG_DIR/.claude.json`
    (`~/.claude.json` when unset); add refuses a name that exists, remove one that does not. An
    `mcp_add.json` / `mcp_remove.json` answers instead and leaves the file alone.
    """
    adding = argv[1] == "add"
    spec = _spec(root, "mcp_add" if adding else "mcp_remove")
    if spec:
        _answer(spec)
    path = (Path(config_dir) if config_dir else Path.home()) / ".claude.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    servers = data.setdefault("mcpServers", {})
    name = argv[4] if adding else argv[2]
    if adding and name in servers:
        _answer({"rc": 1, "stderr": f"MCP server {name} already exists in user config\n"})
    if not adding and name not in servers:
        _answer({"rc": 1, "stderr": f"No user-scoped MCP server found with name: {name}\n"})
    if adding:
        servers[name] = {"type": "stdio", "command": argv[6], "args": argv[7:], "env": {}}
    else:
        del servers[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    publish(path, json.dumps(data, indent=2))
    verb = f"Added stdio MCP server {name} to" if adding else f"Removed MCP server {name} from"
    _answer({}, f"{verb} user config\n")


def _background(root: Path, data_root: Path, argv: list[str]) -> None:
    """`--bg`: what `stop` made gone comes back; `bg.json`'s debug lines go to the debug file."""
    spec = _spec(root, "bg")
    _worktree(argv, spec)
    if spec.get("rc", 0) == 0:
        _revive(root)
    (root / "bg.started").touch()
    lines = spec.get("debug_lines")
    # A bare `--resume` passes no --debug-file: claude writes to the path it saved, which the
    # test names in CCS_FAKE_RESUME_DEBUG_FILE.
    saved = os.environ.get("CCS_FAKE_RESUME_DEBUG_FILE")  # ruff: ignore[banned-api] the fake's seam
    target = argv[argv.index("--debug-file") + 1] if "--debug-file" in argv else saved
    if target and isinstance(lines, list):
        debug = Path(target)
        debug.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        text = "".join(f"{str(line).replace('{ts}', now)}\n" for line in lines)
        publish(debug, text)
    listing = data_root / "agents_all.json"
    if not listing.exists():
        listing = data_root / "agents.json"
    for record in json.loads(listing.read_text(encoding="utf-8")) if listing.exists() else []:
        if isinstance(record.get("pid"), int):
            _write_process(spec, record["pid"], record["sessionId"])
    _answer(spec)


ENV = os.environ  # ruff: ignore[banned-api] this is the fake: its env is its input


def main(argv: list[str]) -> None:
    root = Path(os.environ["CCS_FAKE_CLAUDE_DIR"])  # ruff: ignore[banned-api] this is the fake, not the app
    seen = sorted(k for k in os.environ if k.startswith("CLAUDE"))  # ruff: ignore[banned-api] same
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")  # ruff: ignore[banned-api] same
    marker = "CCS_LEAVE_VIEW" in ENV  # whether the name is set: never its value
    call = {
        "argv": argv,
        "cwd": str(Path.cwd()),
        "claude_env": seen,
        "config_dir": config_dir,
        "leave_marker": marker,
    }
    append(root / "calls.jsonl", json.dumps(call) + "\n")
    if argv[:3] == ["auth", "status", "--json"]:
        _auth_status(root, config_dir)
    per_account = root / "accounts" / Path(config_dir).name if config_dir else root
    data_root = per_account if per_account.is_dir() else root
    if argv[:1] in (["--session-id"], ["--resume"]):  # interactive, as a tmux pane runs it
        _interactive(root, data_root, argv)
    if argv[:1] == ["--bg"]:
        _background(root, data_root, argv)
    if argv[:2] == ["agents", "--json"]:
        _agents(root, data_root, argv)
    if argv[:1] == ["logs"] and len(argv) > 1:
        text = root / "logs" / f"{argv[1]}.txt"
        # Bytes, not read_text(): universal newlines would turn a recording's "\r" into "\n".
        recorded = text.read_bytes().decode("utf-8") if text.exists() else ""
        _answer(_spec(root, "logs_cmd"), recorded)
    if argv[:1] == ["attach"] and len(argv) > 1:
        _attach(root, argv[1])
    if argv[:1] in (["stop"], ["rm"]) and len(argv) > 1:
        _end(root, data_root, argv)
    if argv[:2] in (["mcp", "add"], ["mcp", "remove"]):
        _mcp(root, argv, config_dir)
    if argv[:1] == ["respawn"] and len(argv) > 1:
        _revive(root)
        _answer(_spec(root, "respawn"), f"respawned {argv[1]}\n")
    _answer(_spec(root, "other"), f"fake claude: {' '.join(argv)}\n")


if __name__ == "__main__":
    main(sys.argv[1:])
