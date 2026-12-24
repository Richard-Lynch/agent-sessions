"""The `agents` tmux server (issue #13 §3): the one tmux server cc runs tmux-backed sessions in.

One server for every account (`[tmux] socket`, default `agents`), with the user's own tmux.conf. A
session is `agents-<first 12 hex of its uuid>`; cc targets it as `=agents-<hex>` (exact) or by a
pane id it read moments before, never by a bare name. cc owns one pane per session: the one whose
process is claude (`ccs _exec` execs it, so the pane's pid IS claude's) and tagged `@agents_uuid`.
The user's other panes and windows are never touched.

Every command has a timeout: a server that does not answer is unreadable ("cannot tell"), never
"not running". A missing socket is "not running". Nothing here decides anything about a session:
`agent_sessions.core.observe` does, from claude's listing, `ps` and these panes together.
"""

import contextlib
import os
import re
import secrets
import stat
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from agent_sessions.claude import legacy_tmux
from agent_sessions.errors import CcError, NotTypedError, SourceUnreadableError

TIMEOUT = 3.0
LABEL_TIMEOUT = 1.0  # seconds one label may take: it is never worth a slow listing
LABEL_BUDGET = 1.0  # seconds all the labels of one listing may take, in all
PREFIX = "agents-"
UUID_OPTION = "@agents_uuid"
ACCOUNT_OPTION = "@agents_account"
BUFFER_PREFIX = "agents-send-"
# What each pane line holds, tab-separated (`list-panes -a -F`).
PANE_FIELDS = (
    "#{pane_id}",
    "#{pane_pid}",
    "#{pane_dead}",
    "#{pane_dead_status}",
    "#{session_attached}",
    "#{@agents_uuid}",
    "#{pane_width}",
    "#{pane_height}",
    "#{session_name}",
    "#{@agents_labelled}",
)
PANE_FORMAT = "\t".join(PANE_FIELDS)
# In a cc pane, Ctrl+Z detaches the client (a ccs-run `tmux attach` then lands on the agents view)
# instead of suspending claude, which would freeze the pane (spike Z, issue #13 §6B). In any other
# pane on the server it is passed through unchanged.
CTRL_Z_BINDING = (
    "bind-key",
    "-n",
    "C-z",
    "if-shell",
    "-F",
    f"#{{{UUID_OPTION}}}",
    "detach-client",
    "send-keys C-z",
)
# Leaving a cc session for the agents view (issue #210). Shift+Ctrl+Z and Ctrl+\ (for a terminal
# that cannot report Shift) detach like Ctrl+Z, and the tmux client that pressed the key ends with
# status 211 when ccs asked for it. `detach-client -E` execs a shell command in the client's own
# process (so with the client's own environment), and the command is `exit 211` only when the client
# has LEAVE_VIEW_ENV set: ccs sets it on the client it runs with the view on, and on no other. The
# bindings are therefore the same whatever the config, each client decides for itself, and a plain
# `tmux attach`, a client of an older ccs, a client with the view off all end with status 0 like
# Ctrl+Z. The variable is the client's own: it is not in a session, a pane or the global
# environment (update-environment never lists it). Nothing is written anywhere: another client,
# another session, an earlier press or a reused pid cannot be taken for it, and a crash, a lost
# connection, `ccs stop` or a session ending by itself ends with some other status. The command
# runs in tmux's `default-shell` (sh, bash, zsh and fish read it alike); a startup file that stops
# `exit` from running makes the client end with that failure's status: the shell, never the view.
# In any pane that is not cc's the key is passed on unchanged (`send-keys` of the same key: checked
# byte for byte against the unbound key, with and without extended keys asked for by the pane).
# ccs binds a key only when it is unbound or already cc's own (it mentions `@agents_uuid`): a key
# the owner bound is left alone, and the leave key then does what the owner bound.
LEAVE_VIEW_STATUS = 211
LEAVE_VIEW_ENV = "CCS_LEAVE_VIEW"
LEAVE_KEYS = ("C-S-z", "C-\\")
_LEAVE_COMMAND = (
    f"detach-client -E 'test -n \"${LEAVE_VIEW_ENV}\" && exit {LEAVE_VIEW_STATUS}; exit 0'"
)
_ROOT_BINDING = re.compile(r"^bind-key\s+(?:-\S+\s+)*?-T\s+root\s+(\S+)\s*(.*)$")


def leave_binding(key: str) -> tuple[str, ...]:
    """The `bind-key` command for one leave key (the same whatever the config)."""
    return (
        "bind-key",
        "-n",
        key,
        "if-shell",
        "-F",
        f"#{{{UUID_OPTION}}}",
        _LEAVE_COMMAND,
        f"send-keys {key.replace(chr(92), chr(92) * 2)}",
    )


def leave_keys_to_bind(root_listing: str) -> tuple[str, ...]:
    """The leave keys to bind given `list-keys -T root`: those unbound or already cc's own.

    A key cc already bound in this form is left as it is (nothing to do); in an earlier form it is
    bound again; one the owner bound (no `@agents_uuid` in it) is never touched.
    """
    found = {}
    for line in root_listing.splitlines():
        match = _ROOT_BINDING.match(line)
        if match:
            found[match[1].replace("\\\\", "\\")] = match[2]
    wanted = []
    for key in LEAVE_KEYS:
        command = found.get(key)
        if command is None or (UUID_OPTION in command and LEAVE_VIEW_ENV not in command):
            wanted.append(key)
    return tuple(wanted)


def leave_bindings(keys: tuple[str, ...] = LEAVE_KEYS) -> tuple[str, ...]:
    """One tmux command line binding all of `keys`: a single call, so not one without the rest."""
    words: list[str] = []
    for key in keys:
        words += [*leave_binding(key), ";"]
    return tuple(words[:-1])


# The label (issue #236): a cc window shows its session's name, and so does the terminal tab while
# attached. Claude sets the pane title to `<status glyph> <session name>` itself (and again at
# every `/rename`, from any route), so the window's automatic name is the title less that leading
# glyph; before Claude has set one the title is still the host name, and the folder stands in.
#
# GLYPHS are the status glyphs removed, and only those: a name that starts with an emoji or CJK
# word of its own keeps it. Seen live: only `✳`, in 1,800 samples of the titles of running
# sessions, busy ones included. The rest are precautionary, not seen: `✢ ✶ ✻ ✽` (with `✳`, the
# activity glyphs in the recorded screens under tests/fixtures/screens) and the braille frames
# `⠂ ⠐` (what a busy title spinner would show). An unknown glyph is left showing rather than risk
# cutting part of a name. The match is by bytes, so it behaves the same in a C and a UTF-8 locale.
#
# Formats are expanded once and `pane_title` is only ever a value in them, never re-read as a
# format. The name is stored with every `#` doubled, because the status bar's `#W` would otherwise
# take `#[fg=red]` in a name as styling (checked with a client attached to a status bar like the
# owner's): `#W` renders it literally. The terminal title undoes the doubling. tmux itself turns
# `#(` in a title into `_(` before cc sees it (a safety measure; the command never runs). Needs
# tmux 3.0 (regex `s`).
LABEL_OPTION = "@agents_labelled"
GLYPHS = ("✳", "✢", "✶", "✻", "✽", "⠂", "⠐")
LABEL_NAME = (  # the name as it is, before its `#` are doubled
    "#{?#{==:#{pane_title},#{host}},#{b:pane_current_path},"
    f"#{{s/^({'|'.join(GLYPHS)}) //:pane_title}}}}"
)
LABEL_FORMAT = "#{s/([#])/\\1\\1/:" + LABEL_NAME + "}"
LABEL_TITLES = "#{s/([#])[#]/\\1/:window_name}"  # the terminal tab: the name, undoubled
NO_SERVER = ("no server running", "No such file or directory", "error connecting")
# What each client line holds (`list-clients -F`): a session name may hold spaces, the rest not.
CLIENT_FORMAT = "#{session_name} #{client_pid} #{client_tty}"


# The server's own identity (`display-message -p`): its pid and start time (epoch seconds).
SERVER_FORMAT = "#{pid} #{start_time}"


class TmuxFailedError(SourceUnreadableError):
    """tmux ran and exited non-zero: its own words are in the message (never a timeout)."""


def window_of(name: str) -> str:
    """The exact target for a command that takes a window or pane (`set-option`, `new-window`).

    tmux 3.7b matches `=name` exactly only where a session is expected (`has-session`, `attach`);
    where a window or pane is, it needs the trailing colon: `=name:` (found on the real server).
    """
    return f"={name}:"


def session_name(uuid: str) -> str:
    """`agents-<first 12 hex of the uuid>`: no `.`, `:` or glob characters; unique."""
    return PREFIX + uuid.replace("-", "")[:12]


@dataclass(frozen=True)
class Pane:
    """One pane of the agents server, as `list-panes` printed it."""

    id: str  # `%N`
    pid: int
    dead: bool  # its program exited and `remain-on-exit` kept it
    dead_status: int | None
    attached: int  # clients attached to its session
    uuid: str  # its `@agents_uuid` tag ("" for a pane cc did not start)
    width: int
    height: int
    session: str
    labelled: bool = False  # cc has set this pane's window to show the session's name


def _int(text: str) -> int | None:
    return int(text) if text.lstrip("-").isdigit() else None


def parse_panes(text: str) -> tuple[Pane, ...]:
    panes: list[Pane] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == len(PANE_FIELDS) - 1:  # a recording from before the label field
            parts.append("")
        if len(parts) != len(PANE_FIELDS):
            continue
        dead = parts[2] == "1"
        if not parts[1].isdigit() and not (dead and not parts[1]):  # tmux 3.8: a dead one has none
            continue
        panes.append(
            Pane(
                id=parts[0],
                pid=int(parts[1] or 0),
                dead=dead,
                dead_status=_int(parts[3]),
                attached=_int(parts[4]) or 0,
                uuid=parts[5],
                width=_int(parts[6]) or 80,
                height=_int(parts[7]) or 24,
                session=parts[8],
                labelled=parts[9] == "1",
            )
        )
    return tuple(panes)


@dataclass(frozen=True)
class ServerInfo:
    """Which server process this is: a changed `pid` or `started` is a different server."""

    pid: int
    started: int  # epoch seconds
    sessions: tuple[str, ...]  # tmux session names


def parse_server_info(ident: str, names: str) -> ServerInfo:
    """`display-message -p SERVER_FORMAT` and `list-sessions -F #{session_name}` output.

    Output that does not hold a pid and a start time is unreadable, never "no server": a live
    server must not read as gone.
    """
    parts = ident.split()
    if len(parts) != len(SERVER_FORMAT.split()) or not all(p.isdigit() for p in parts):
        msg = f"cannot read: tmux server answered {ident.strip()[:80]!r}, not a pid and start time"
        raise SourceUnreadableError(msg)
    sessions = tuple(line for line in names.splitlines() if line)
    return ServerInfo(int(parts[0]), int(parts[1]), sessions)


@dataclass(frozen=True)
class Client:
    """A terminal attached to a session of the agents server, as `list-clients` printed it."""

    pid: int
    tty: str


def parse_clients(text: str) -> dict[str, tuple[Client, ...]]:
    """`list-clients -F CLIENT_FORMAT` output, by session name (a session with none: absent)."""
    found: dict[str, list[Client]] = {}
    for line in text.splitlines():
        parts = line.rsplit(" ", 2)
        if len(parts) != len(CLIENT_FORMAT.split()) or not parts[1].isdigit():
            continue
        found.setdefault(parts[0], []).append(Client(pid=int(parts[1]), tty=parts[2]))
    return {name: tuple(clients) for name, clients in found.items()}


@dataclass(frozen=True)
class Server:
    """The agents server at `socket`: every command `tmux -S <socket> …`, with a timeout."""

    socket: Path
    exe: str = "tmux"
    timeout: float = TIMEOUT

    @classmethod
    def named(cls, name: str, directory: Path | None = None, exe: str = "tmux") -> "Server":
        """The server `tmux -L <name>` talks to: `<name>` in tmux's socket directory."""
        return cls((directory or legacy_tmux.socket_dir()) / name, exe, TIMEOUT)

    @property
    def name(self) -> str:
        return self.socket.name

    @property
    def present(self) -> bool:
        """A socket exists (the server may still not answer: `panes` says)."""
        return self.socket.is_socket()

    def check_owner(self) -> None:
        """Refuse a socket directory or socket that is not this user's own (fails closed).

        `-S <path>` skips the checks tmux makes on the directory `-L` resolves: a folder owned by
        someone else, open to others, or a symlink could hand cc another user's server, which
        would then run claude with this user's credentials.
        """
        directory = self.socket.parent
        uid = os.getuid()
        try:
            folder = directory.lstat()
            sock = self.socket.lstat() if self.socket.exists() else None
        except OSError as error:
            msg = f"cannot read: {directory}: {error}"
            raise SourceUnreadableError(msg) from error
        problem = ""
        if stat.S_ISLNK(folder.st_mode) or not stat.S_ISDIR(folder.st_mode):
            problem = "is not a plain directory"
        elif folder.st_uid != uid or folder.st_mode & 0o077:
            problem = "must be yours alone (mode 0700)"
        elif sock is not None and sock.st_uid != uid:
            problem = f"holds a socket {self.name} that is not yours"
        if problem:
            msg = f"cannot use tmux socket directory {directory}: it {problem}"
            raise SourceUnreadableError(msg)

    def make_dir(self) -> None:
        """The socket directory, made private (0700) when missing: `-S` never creates it.

        On a fresh login no tmux server has made `tmux-<uid>` yet; tmux's own `-L` would.
        """
        try:
            self.socket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            msg = f"cannot read: cannot make {self.socket.parent}: {error}"
            raise SourceUnreadableError(msg) from error
        self.check_owner()

    def run(self, *args: str, stdin: str | None = None) -> str:
        """`tmux -S <socket> ARGS…`; a timeout or a failure is unreadable, with tmux's words."""
        if self.socket.parent.exists():
            self.check_owner()
        argv = [self.exe, "-S", str(self.socket), *args]
        # A server this command starts keeps its folder for life: the socket's own folder, never
        # the caller's (a repo deleted under a server makes tmux start every new pane there).
        folder = self.socket.parent if self.socket.parent.is_dir() else None
        try:
            done = subprocess.run(
                argv,
                cwd=folder,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            msg = f"cannot read: tmux server {self.name} did not answer in {self.timeout:g} s"
            raise SourceUnreadableError(msg) from error
        except OSError as error:
            msg = f"cannot read: `{self.exe}` could not be run: {error}"
            raise SourceUnreadableError(msg) from error
        if done.returncode != 0:
            detail = (done.stderr.strip() or done.stdout.strip())[-500:]
            msg = f"tmux {args[0]} on {self.name} exited {done.returncode}: {detail or 'no output'}"
            raise TmuxFailedError(msg)
        return done.stdout

    def panes(self) -> tuple[Pane, ...] | None:
        """Every pane on the server; None when no server runs (no socket, or a dead one)."""
        if not self.present:
            return None
        try:
            return parse_panes(self.run("list-panes", "-a", "-F", PANE_FORMAT))
        except TmuxFailedError as error:  # tmux's own answer: a socket with no server behind it
            if any(words in str(error) for words in NO_SERVER):
                return None
            raise

    def info(self) -> "ServerInfo | None":
        """The running server's pid, start time and session names; None when no server runs.

        The identity comes from `display-message`, which answers on any live server (even one with
        no sessions); the names from `list-sessions`. Unreadable (a timeout, an odd failure, an
        unparsable answer) raises: that is not "the server is gone".
        """
        if not self.present:
            return None
        try:
            ident = self.run("display-message", "-p", SERVER_FORMAT)
            names = self.run("list-sessions", "-F", "#{session_name}")
            return parse_server_info(ident, names)
        except TmuxFailedError as error:
            if any(words in str(error) for words in NO_SERVER):
                return None
            raise

    def clients(self) -> dict[str, tuple[Client, ...]]:
        """Every client of the server by session name (issue #79): one call for all sessions.

        No server running is no clients; any other failure raises (unreadable, never "nobody").
        """
        if not self.present:
            return {}
        try:
            return parse_clients(self.run("list-clients", "-F", CLIENT_FORMAT))
        except TmuxFailedError as error:
            if any(words in str(error) for words in NO_SERVER):
                return {}
            raise

    def session_panes(self, name: str) -> tuple[Pane, ...]:
        """The panes of session `name` (none when it, or the server, does not exist)."""
        return tuple(p for p in self.panes() or () if p.session == name)

    def has_session(self, name: str) -> bool:
        return bool(self.session_panes(name))

    def start(
        self, name: str, directory: Path, argv: list[str], *, uuid: str, account: str = ""
    ) -> str:
        """Run `argv` in a new pane of session `name` (made when missing); its pane id.

        Raises only when no pane was made.

        argv is executed directly, without `sh -c`. The pane keeps a failed program's last screen
        (`remain-on-exit failed`), carries `@agents_uuid` and, with accounts, its session carries
        `@agents_account` (hints for people; cc never reads them to decide anything).
        """
        self.make_dir()
        # The pane's options go in the same command sequence as the start: a claude that exits at
        # once would otherwise close its pane before they arrive, losing the screen that says why.
        # They name the new pane's session (its current window's active pane: the one just made)
        # rather than tmux's "current pane": run from inside a pane of this server (`ccs new` in
        # a cc session), that is the CALLER's pane, which then took the new uuid (issue #117).
        target = window_of(name)
        where = (
            *("-c", str(directory), "-P", "-F", "#{pane_id}", "--", *argv),
            *(";", "set-option", "-p", "-t", target, "remain-on-exit", "failed"),
            *(";", "set-option", "-p", "-t", target, UUID_OPTION, uuid),
        )
        if self.has_session(name):
            pane = self.run("new-window", "-t", window_of(name), *where).strip()
        else:
            pane = self.run("new-session", "-d", "-s", name, *where).strip()
        # Once the pane exists, nothing may fail the start: claude is running in it. The account
        # hint and the Ctrl+Z binding are best effort (the binding is set again at every start).
        with contextlib.suppress(SourceUnreadableError):
            if account:
                self.run("set-option", "-t", window_of(name), ACCOUNT_OPTION, account)
            self.run(*CTRL_Z_BINDING)
        self.label(pane)
        return pane

    def _label(self, pane: str, timeout: float) -> Literal["ok", "failed", "timeout"]:
        """Set the label options on `pane`'s window and session, waiting `timeout` at most."""
        window = ("set-option", "-w", "-t", pane)
        session = ("set-option", "-t", pane)
        steps = (
            (*window, "automatic-rename", "on"),
            (*window, "automatic-rename-format", LABEL_FORMAT),
            (*session, "set-titles", "on"),
            (*session, "set-titles-string", LABEL_TITLES),
            (*window, LABEL_OPTION, "1"),  # last: a half-done label is done again
        )
        args = [word for step in steps for word in (*step, ";")][:-1]
        try:
            replace(self, timeout=timeout).run(*args)
        except TmuxFailedError:  # tmux answered, with an error: this pane, not the server
            return "failed"
        except SourceUnreadableError:  # no answer in time, or tmux could not be run
            return "timeout"
        return "ok"

    def label(self, pane: str) -> bool:
        """Make `pane`'s window and terminal tab show its session's name; True when it took.

        Best effort, never raises. Only that window's options and its session's two title options
        are set: never `-g`, and never the status bar's styling. It waits `LABEL_TIMEOUT` at most.
        """
        return self._label(pane, min(self.timeout, LABEL_TIMEOUT)) == "ok"

    def label_all(self, panes: tuple[Pane, ...], start: int | None = None) -> None:
        """Label the live cc panes that are not yet: sessions started before a ccs upgrade.

        The wait is bounded: all the labels of one call take `LABEL_BUDGET` seconds at most (each
        waits no longer than what is left of it, so a slow server costs about a second per
        listing, however many panes there are). A pane tmux refuses is skipped and the next one
        tried; a pane tmux does not answer for ends the pass. Each pass begins at a random pane
        (`start`, by default `secrets.randbelow`, so it does not depend on when listings run: a
        fixed interval cannot keep choosing the same one). A pane that always times out ends the
        pass that reaches it, but only the passes that begin at it make no progress, about one in
        the number of pending eligible panes: the others label the panes before it, so every
        pane is labelled with probability one over enough listings. There is no fixed number of
        listings after which every pane is certain to be labelled.
        """
        todo = [p for p in panes if p.uuid and not p.dead and not p.labelled]
        if not todo:
            return
        first = secrets.randbelow(len(todo)) if start is None else start
        deadline = time.monotonic() + LABEL_BUDGET
        for step in range(len(todo)):
            left = deadline - time.monotonic()
            if left <= 0:
                return
            pane = todo[(first + step) % len(todo)]
            if self._label(pane.id, min(self.timeout, LABEL_TIMEOUT, left)) == "timeout":
                return

    def rename(self, pane: str, old: str, uuid: str) -> None:
        """Name `pane`'s session, now `old`, for the conversation its claude runs now.

        Attached terminals stay attached. Fails when a session has that name already.
        """
        tag = (";", "set-option", "-p", "-t", pane, UUID_OPTION, uuid)
        self.run("rename-session", "-t", f"={old}", session_name(uuid), *tag)

    def kill_if_dead(self, pane: str) -> None:
        """Remove `pane` only if it is still dead when tmux evaluates it (never a live pane)."""
        self.run("if-shell", "-F", "-t", pane, "#{pane_dead}", f"kill-pane -t {pane}")

    def capture(self, pane: str, *, start: str = "-", escapes: bool = False) -> str:
        """The pane's screen from line `start` (`-`: the whole scrollback), wrapped lines joined."""
        flags = ["-p", "-J", "-t", pane, "-S", start]
        if escapes:
            flags.insert(1, "-e")
        return self.run("capture-pane", *flags)

    def paste(self, pane: str, text: str, *, enter: bool) -> None:
        """Bracketed paste through a uniquely named buffer, then Enter unless `enter` is False.

        tmux sanitises control characters in a paste by default, and the brackets keep an
        embedded newline from submitting early (issue #13 §3 Send). `NotTypedError` when the
        buffer could not be filled: the pane was not touched yet.
        """
        buffer = f"{BUFFER_PREFIX}{secrets.token_hex(4)}"
        try:
            self.run("load-buffer", "-b", buffer, "-", stdin=text)
        except CcError as error:
            raise NotTypedError(str(error)) from error
        self.run("paste-buffer", "-p", "-r", "-d", "-b", buffer, "-t", pane)
        if enter:
            self.keys(pane, "Enter")

    def keys(self, pane: str, *names: str) -> None:
        """Press keys by tmux's names (`Enter`, `C-s`)."""
        self.run("send-keys", "-t", pane, *names)

    def in_mode(self, pane: str) -> bool:
        """Whether someone is in copy mode there (scrolled back): it takes the keys pressed."""
        return self.run("display-message", "-p", "-t", pane, "#{pane_in_mode}").strip() == "1"

    def select(self, pane: str) -> None:
        self.run("select-window", "-t", pane)
        self.run("select-pane", "-t", pane)

    def set_leave_bindings(self) -> None:
        """Bind the leave keys that are unbound or cc's own (best effort, one tmux call to set).

        A failure to read the bindings sets nothing; a key the owner bound is left alone.
        """
        with contextlib.suppress(SourceUnreadableError):
            wanted = leave_keys_to_bind(self.run("list-keys", "-T", "root"))
            if wanted:
                self.run(*leave_bindings(wanted))

    def attach_argv(self, name: str) -> list[str]:
        return [self.exe, "-S", str(self.socket), "attach-session", "-t", f"={name}"]

    def switch_argv(self, name: str) -> list[str]:
        return [self.exe, "-S", str(self.socket), "switch-client", "-t", f"={name}"]


def inside(tmux_env: str | None, server: Server) -> bool | None:
    """Is this terminal a client of `server`? None when it is in no (live) tmux at all.

    `$TMUX` is `<socket path>,<pid>,<session>`; a socket that no longer exists counts as unset.
    A client can only be switched by the server that owns it (`man tmux`, switch-client).
    """
    if not tmux_env:
        return None
    path = Path(tmux_env.split(",", 1)[0])
    if not path.is_socket():
        return None
    try:
        return path.resolve() == server.socket.resolve()
    except OSError:
        return False
