#!/usr/bin/env python3
"""A fake `tmux -S <socket> …`: the socket's base name decides how it answers.

Legacy servers (read-only `list-panes`): `hung` sleeps past cc's timeout; `dead` says "no server
running"; `broken` exits 2; any other name prints `$CCS_FAKE_TOOLS_DIR/tmux_<name>.txt`.

The agents server (socket `agents`, cc's default) is stateful, kept in
`$CCS_FAKE_TOOLS_DIR/tmuxstate.json`. `new-session`/`new-window` really run the pane's command (a
detached child, so its pid is the pane's pid, as `exec` makes it in tmux), and `list-panes` reports
a pane dead or gone from whether that process still runs and the `exit-<pid>` file it left.
`capture-pane` prints `$CCS_FAKE_CLAUDE_DIR/screens/<uuid>.txt` (`.after.txt` once Enter followed
a paste, `.typing.txt` before it, `.stashed.txt` after Ctrl+S, `{text}` replaced by what was
pasted); `paste-buffer` and `send-keys` append to `tmux_typed_<pane id>.txt`. `list-clients`
prints `tmux_clients.txt` (a recorded output; none when missing) and fails as tmux does when
`tmux_clients_fail.txt` holds an error.
"""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

STATEFUL = "agents"


class Pane(TypedDict, total=False):
    id: str
    pid: int
    session: str
    argv: list[str]
    options: dict[str, str]
    dead: bool
    status: int
    pasted: str
    entered: bool
    stashed: bool


class Session(TypedDict):
    attached: int
    options: dict[str, str]


class State(TypedDict):
    panes: list[Pane]
    sessions: dict[str, Session]
    n: int
    buffers: dict[str, str]


ENV = os.environ  # ruff: ignore[banned-api] this is the fake: its env is its input
FIELDS: dict[str, Callable[["State", "Pane"], str]] = {
    "pane_id": lambda s, p: p["id"],
    "pane_pid": lambda s, p: "" if p.get("dead") else str(p["pid"]),  # as tmux 3.8 prints it
    "pane_dead": lambda s, p: "1" if p.get("dead") else "0",
    "pane_dead_status": lambda s, p: str(p["status"]) if p.get("dead") else "",
    "session_attached": lambda s, p: str(s["sessions"][p["session"]].get("attached", 0)),
    "@agents_uuid": lambda s, p: p.get("options", {}).get("@agents_uuid", ""),
    "pane_width": lambda s, p: "120",
    "pane_height": lambda s, p: "40",
    "session_name": lambda s, p: p["session"],
    "@agents_labelled": lambda s, p: p.get("options", {}).get("@agents_labelled", ""),
}


def _render(fmt: str, state: State, pane: Pane) -> str:
    out = fmt
    for key, value in FIELDS.items():
        out = out.replace("#{" + key + "}", value(state, pane))  # pyrefly: ignore[bad-argument-type] the fake's own state
    return out


def _alive(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return ") Z " not in stat.read_text()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _load(root: Path) -> State:
    path = root / "tmuxstate.json"
    empty: State = {"panes": [], "sessions": {}, "n": 0, "buffers": {}}
    state: State = json.loads(path.read_text()) if path.exists() else empty
    # A pane whose process ended: gone, or kept dead when it failed and remain-on-exit says so.
    panes: list[Pane] = []
    for pane in state["panes"]:
        if not pane.get("dead") and not _alive(pane["pid"]):
            done = root / f"exit-{pane['pid']}"
            status = int(done.read_text()) if done.exists() else 0
            if status and pane.get("options", {}).get("remain-on-exit") == "failed":
                pane.update(dead=True, status=status)
            else:
                continue
        panes.append(pane)
    state["panes"] = panes
    live_sessions = {p["session"] for p in panes}
    state["sessions"] = {k: v for k, v in state["sessions"].items() if k in live_sessions}
    return state


def _save(root: Path, state: State) -> None:
    # Renamed over, never truncated: the next command, or a test, reads it at any moment.
    temp = root / f".tmuxstate.json.{os.getpid()}.tmp"
    temp.write_text(json.dumps(state))
    temp.replace(root / "tmuxstate.json")


def _pane(state: State, target: str) -> Pane:
    for pane in state["panes"]:
        if pane["id"] == target:
            return pane
    sys.stderr.write(f"can't find pane: {target}\n")
    sys.exit(1)


def _session_of(target: str) -> str:
    """`=name:` (a window target) as tmux 3.7b needs it; a bare `=name` there is refused."""
    if not target.endswith(":"):
        sys.stderr.write(f"no such session: {target}\n")
        sys.exit(1)
    return target.removeprefix("=").removesuffix(":")


def _option(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def _spawn(socket_path: Path, root: Path, state: State, args: list[str], session: str) -> None:
    command = args[args.index("--") + 1 :]
    # tmux 3.8 with its own folder deleted starts every pane there, whatever `-c` says.
    cwd = ENV.get("CCS_FAKE_TMUX_PANE_DIR") or _option(args, "-c")
    env = {**ENV, "TMUX": f"{socket_path},1,0"}
    child = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    state["n"] = int(state["n"]) + 1
    pane = {
        "id": f"%{state['n']}",
        "pid": child.pid,
        "session": session,
        "argv": command,
        "options": {},
    }
    state["panes"].append(pane)
    state["sessions"].setdefault(session, {"attached": 0, "options": {}})
    with (root / "tmux_spawned.txt").open("a") as spawned:
        spawned.write(f"{child.pid}\n")
    if not socket_path.exists():
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(socket_path))
    sys.stdout.write(f"{pane['id']}\n")


def _uuid_of(pane: Pane) -> str:
    argv = pane["argv"]
    for flag in ("--session-id", "--resume"):
        if flag in argv:
            return argv[argv.index(flag) + 1]
    return ""


def _list_panes(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    fmt = _option(rest, "-F")
    for pane in state["panes"]:
        sys.stdout.write(_render(fmt, state, pane) + "\n")


def _list_sessions(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    fmt = _option(rest, "-F")
    for name in state["sessions"]:
        sys.stdout.write(fmt.replace("#{session_name}", name) + "\n")


def _new_session(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    _spawn(socket_path, root, state, rest, _option(rest, "-s"))


def _new_window(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    _spawn(socket_path, root, state, rest, _session_of(_option(rest, "-t")))


def _set_option(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    target = _option(rest, "-t")
    name, value = rest[-2], rest[-1]
    if target.startswith("=") and "-p" in rest:  # the session's active pane: its newest here
        session = _session_of(target)
        mine = [pane for pane in state["panes"] if pane["session"] == session]
        mine[-1]["options"][name] = value
    elif target.startswith("="):
        state["sessions"][_session_of(target)]["options"][name] = value
    else:
        _pane(state, target)["options"][name] = value


def _rename(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path
    old, new = _option(rest, "-t").removeprefix("="), rest[-1]
    if new in state["sessions"] or (root / "tmux_rename_fails").exists():
        sys.stderr.write(f"duplicate session: {new}\n")
        sys.exit(1)
    state["sessions"][new] = state["sessions"].pop(old)
    for pane in state["panes"]:
        if pane["session"] == old:
            pane["session"] = new


def _if_shell(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    pane = _pane(state, _option(rest, "-t"))
    if pane.get("dead"):
        state["panes"].remove(pane)


def _capture(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    pane = _pane(state, _option(rest, "-t"))
    screens = Path(ENV["CCS_FAKE_CLAUDE_DIR"]) / "screens"
    shown = screens / f"{_uuid_of(pane)}.{'after.' if pane.get('entered') else ''}txt"
    typing = screens / f"{_uuid_of(pane)}.typing.txt"
    if pane.get("pasted") and not pane.get("entered") and typing.exists():
        shown = typing
    elif pane.get("stashed") and not pane.get("entered"):
        shown = screens / f"{_uuid_of(pane)}.stashed.txt"
    text = shown.read_text() if shown.exists() else ""
    sys.stdout.write(text.replace("{text}", str(pane.get("pasted", ""))))


def _load_buffer(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root
    state["buffers"][_option(rest, "-b")] = sys.stdin.read()


def _paste(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path
    pane = _pane(state, _option(rest, "-t"))
    text = state["buffers"].pop(_option(rest, "-b"))
    pane["pasted"] = text
    with (root / f"tmux_typed_{pane['id']}.txt").open("a") as typed:
        typed.write(f"\x1b[200~{text}\x1b[201~")


def _send_keys(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path
    pane = _pane(state, _option(rest, "-t"))
    with (root / f"tmux_typed_{pane['id']}.txt").open("a") as typed:
        typed.write("\r" if rest[-1] == "Enter" else rest[-1])
    pane["entered"] = rest[-1] == "Enter"
    if rest[-1] == "C-s":
        pane["stashed"] = True


def _list_clients(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, state, rest
    failure = root / "tmux_clients_fail.txt"
    if failure.exists():
        sys.stderr.write(failure.read_text())
        sys.exit(1)
    recorded = root / "tmux_clients.txt"
    sys.stdout.write(recorded.read_text() if recorded.exists() else "")


def _display(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, state
    if "#{pid}" in rest[-1]:  # the server's identity: `tmux_server.txt` is "pid start"
        recorded = root / "tmux_server.txt"
        pid, started = recorded.read_text().split() if recorded.exists() else ("4242", "1800000000")
        sys.stdout.write(rest[-1].replace("#{pid}", pid).replace("#{start_time}", started) + "\n")
        return
    sys.stdout.write("1\n" if (root / "tmux_scrolled").exists() else "0\n")


def _nothing(socket_path: Path, root: Path, state: State, rest: list[str]) -> None:
    del socket_path, root, state, rest


COMMANDS = {
    "list-panes": _list_panes,
    "list-sessions": _list_sessions,
    "list-clients": _list_clients,
    "new-session": _new_session,
    "new-window": _new_window,
    "set-option": _set_option,
    "rename-session": _rename,
    "if-shell": _if_shell,
    "capture-pane": _capture,
    "load-buffer": _load_buffer,
    "paste-buffer": _paste,
    "send-keys": _send_keys,
    "display-message": _display,
    "bind-key": _nothing,
    "select-window": _nothing,
    "select-pane": _nothing,
}


def _current(state: State) -> str:
    """tmux's current pane for a command with no `-t`: the caller's own pane when it runs in one
    of this server's panes (`$TMUX_PANE`, as real tmux does: issue #117), else the newest pane."""
    caller = ENV.get("TMUX_PANE", "")
    if any(pane["id"] == caller for pane in state["panes"]):
        return caller
    return state["panes"][-1]["id"]


def stateful(socket_path: Path, root: Path, args: list[str]) -> None:
    """One command, or a `;`-separated sequence: a command with no `-t` acts on `_current`."""
    if not socket_path.exists() and args[0] != "new-session":
        sys.stderr.write(f"no server running on {socket_path}\n")
        sys.exit(1)
    state = _load(root)
    sequence: list[list[str]] = [[]]
    for word in args:
        if word == ";":
            sequence.append([])
        else:
            sequence[-1].append(word)
    for command, *rest in sequence:
        if command not in COMMANDS:
            sys.stderr.write(f"fake tmux: unsupported {command}\n")
            sys.exit(2)
        here = ["-t", _current(state)] if command == "set-option" and "-t" not in rest else []
        COMMANDS[command](socket_path, root, state, [*here, *rest])
    _save(root, state)


def main(argv: list[str]) -> None:
    root = Path(ENV["CCS_FAKE_TOOLS_DIR"])
    socket_path = Path(argv[argv.index("-S") + 1])
    (root / "tmux_calls.txt").open("a", encoding="utf-8").write(
        f"{socket_path.name}: {' '.join(argv)}\n"
    )
    (root / "tmux_marker.txt").open("a", encoding="utf-8").write(
        f"{'CCS_LEAVE_VIEW' in ENV}\n"  # whether the name is set: never its value
    )
    if socket_path.name == STATEFUL:
        stateful(socket_path, root, argv[argv.index("-S") + 2 :])
        return
    if socket_path.name == "hung":
        time.sleep(10)
    if socket_path.name == "dead":
        sys.stderr.write(f"no server running on {socket_path}\n")
        sys.exit(1)
    if socket_path.name == "broken":
        sys.stderr.write("error connecting\n")
        sys.exit(2)
    data = root / f"tmux_{socket_path.name}.txt"
    sys.stdout.write(data.read_text() if data.exists() else "")


if __name__ == "__main__":
    main(sys.argv[1:])
