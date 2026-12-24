"""`[aliases]`: commands on PATH that are ccs with arguments put in front.

`agents1 = ["--account", "sub1"]` makes `agents1 ARGS` mean `ccs --account sub1 ARGS`;
`[accounts.sub1] cli_alias = "agents1"` is short for the same thing.

Each alias is a shim, a three-line sh script written beside the running ccs (or in
`[accounts] shim_dir`) that execs this ccs by its absolute path. Every ccs run reconciles them
(`autosync`): missing shims are written, changed ones rewritten, and shims no longer configured
removed. Only a file that is exactly a shim ccs wrote (`read_shim`) is ever rewritten or removed,
and a stale one only when it came from this ccs and this config file; anything else with an alias's
name is a collision, reported and left alone.

A shim is written to a temp file and hard-linked into place, which never replaces a file and never
shows half of one. Where the file system has no hard links (exFAT), the shim is created at its name
with an exclusive create instead, which never replaces a file either.

The files ccs makes beside the shims have names no other program picks, `.NAME.ccs-tmp-NONCE` (the
run's own temp file, locked while the run lives) and `.NAME.ccs-aside-NONCE` (a file moved aside for
a moment), with a random NONCE shared by one run's files. The name is how a leftover is shown to be
ccs's own, whatever it holds, and the lock how it is shown not to be in use: `_sweep`.
"""

import errno
import fcntl
import hashlib
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.config import Config, config_path, expand, load_config
from agent_sessions.errors import CcError

# Kept the same however the command is named: it is how a shim is told from anything else.
MARKER = "# managed by ccs: cli_alias"
SHIM_MODE = 0o755
_HEAD = f"#!/bin/sh\n{MARKER} "  # how every shim starts: anything else is not read further
_TEMP_AGE = 60.0  # seconds: a run is done with its temp files long before
_STALLED = 24 * 3600.0  # where locks cannot be tried: a run that stood still this long is dead
# What link(2) says where the file system has no hard links (exFAT: EPERM, others ENOTSUP or
# EOPNOTSUPP, ENOSYS on a few). Any other error is not about links and is never fallen back on.
_NO_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})
_OWNED = re.compile(
    r"\A\.(?P<alias>.+)\.ccs-(?P<kind>tmp|aside)-(?P<nonce>[0-9a-f]{32})(?:-[2-9])?\Z"
)
_OPEN_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_MAX_SIZE = 64 * 1024  # room for the longest arguments the config takes, and two long paths
_COMMENT = re.compile(
    rf"\A{re.escape(MARKER)} \(from (.+)\); edit the config, not this file \[[0-9a-f]+\]\Z"
)
_EXEC = re.compile(r'\Aexec (.+) "\$@"\Z')
# The shim of a ccs whose aliases ran claude directly. Still ccs's own, so it is rewritten when its
# alias is configured and removed when it is not.
_OLD_COMMENT = re.compile(
    rf"\A{re.escape(MARKER)} for account ([a-z0-9][a-z0-9_-]*) \(from (.+)\); "
    r"edit the config, not this file\Z"
)
_OLD_EXEC = re.compile(r'\Aexec (.+) claude --account ([a-z0-9][a-z0-9_-]*) "\$@"\Z')


@dataclass(frozen=True)
class Written:
    """What a shim on disk says: its arguments, the ccs it execs and the config it came from."""

    arguments: tuple[str, ...]
    executable: Path
    config: str


@dataclass(frozen=True)
class Shim:
    """One alias as it is, or as it should be."""

    alias: str
    arguments: tuple[str, ...]  # what it puts before the typed ones (none for a stale shim)
    path: Path
    status: str  # ok | written | removed | collision | missing | outdated | stale | error: …

    @property
    def in_sync(self) -> bool:
        return self.status in {"ok", "written", "removed"}


def running_executable(argv0: str | None = None) -> Path | None:
    """The ccs this process runs as (`sys.argv[0]`, absolute, symlinks kept), if it is a file.

    Symlinks are kept so a shim survives a reinstall (`~/.local/bin/ccs` stays put). `None` under
    `python -m` or a bare name, where there is no command path to point a shim at.
    """
    word = sys.argv[0] if argv0 is None else argv0
    if "/" not in word or Path(word).name == "__main__.py":
        return None
    path = Path(word).absolute()
    return path if path.is_file() else None


def shim_dir(config: Config, home: Path, executable: Path) -> Path:
    """`[accounts] shim_dir`, else the running ccs's own directory (on PATH, as it ran)."""
    configured = config.accounts.shim_dir if config.accounts else ""
    return expand(configured, home) if configured else executable.parent


def _source(home: Path) -> str:
    """The config file a shim came from, as its comment records it: one line, always."""
    return re.sub(r"[\x00-\x1f\x7f]", "?", str(config_path(home)))


def shim_text(arguments: Iterable[str], executable: Path, home: Path) -> str:
    """A shim's text: exec this ccs with `arguments`, then the typed ones."""
    return _text(arguments, executable, _source(home))


def _text(arguments: Iterable[str], executable: Path, source: str) -> str:
    """The text, sealed: its comment ends in a digest of everything else in it.

    The arguments may be anything, so a hand-edited `exec` line can look like one ccs writes; the
    digest is what tells them apart, and ccs never rewrites or deletes an edited copy.
    """
    command = shlex.join([str(executable), *arguments])
    comment = f"{_HEAD}(from {source}); edit the config, not this file"
    run = f'exec {command} "$@"\n'
    digest = hashlib.sha256(f"{comment}\n{run}".encode()).hexdigest()[:16]
    return f"{comment} [{digest}]\n{run}"


def read_shim(path: Path) -> Written | None:
    """What the shim at `path` says, or `None` when it is not exactly a shim ccs writes.

    A regular file (never followed through a link), not over-long, that is byte for byte what
    `shim_text` gives for what it says, so a script that mentions the marker, or an edited copy of
    a shim, is never taken for one. The text an older ccs wrote (`_read_old`) counts too.
    """
    return _look(path)[0]


def _look(path: Path) -> tuple[Written | None, bool]:
    """`read_shim`, and whether the file was gone when it was opened.

    A file that is gone says nothing about what it was: another ccs run may have it set aside for
    a moment (`_remove`) and be about to put it back. Only a file that was read and is not a shim
    is one that is not.
    """
    text = _small_text(path)
    if text is None:
        return None, True
    lines = text.split("\n")
    if lines[:1] != ["#!/bin/sh"] or lines[3:] != [""]:  # three lines, each ending in \n
        return None, False
    comment, command = _COMMENT.match(lines[1]), _EXEC.match(lines[2])
    if comment is None or command is None:
        return _read_old(lines[1], lines[2]), False
    try:
        executable, *arguments = shlex.split(command.group(1))
    except ValueError:
        return None, False
    if _text(arguments, Path(executable), comment.group(1)) != text:
        return None, False
    return Written(tuple(arguments), Path(executable), comment.group(1)), False


def _read_old(comment_line: str, exec_line: str) -> Written | None:
    """A shim from before an alias meant ccs: `exec CCS claude --account NAME "$@"`, exactly."""
    comment, command = _OLD_COMMENT.match(comment_line), _OLD_EXEC.match(exec_line)
    if comment is None or command is None or comment.group(1) != command.group(2):
        return None
    executable = _one_word(command.group(1))
    if executable is None:
        return None
    arguments = ("claude", "--account", command.group(2))
    return Written(arguments, Path(executable), comment.group(2))


def _small_text(path: Path) -> str | None:
    """The text of a regular file (links not followed) that starts as a shim does, else "".

    `None` when there is no file by then.
    """
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SIZE:
            return ""
        with path.open("rb") as file:  # every file beside ccs is asked: most are told by the head
            head = file.read(len(_HEAD))
            return (head + file.read()).decode("utf-8") if head == _HEAD.encode() else ""
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return ""


def _one_word(quoted: str) -> str | None:
    """The one word `quoted` is, when it is exactly how `shlex.quote` would write it."""
    try:
        words = shlex.split(quoted)
    except ValueError:
        return None
    return words[0] if len(words) == 1 and shlex.quote(words[0]) == quoted else None


def _current(path: Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") == text and path.stat().st_mode & 0o777 == SHIM_MODE
    except (OSError, UnicodeDecodeError):
        return False


def _file_id(path: Path) -> tuple[int, int] | None:
    """Which file is at `path` (a link itself, not what it points to); None when there is none."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _owned_name(path: Path, kind: str, nonce: str) -> Path:
    return path.with_name(f".{path.name}.ccs-{kind}-{nonce}")


def _temp_beside(path: Path) -> tuple[int, Path]:
    """This run's temp file beside `path`, open and locked; the name starts with a dot.

    The name is ccs's own (`_OWNED`), so a leftover is known by it. The lock lasts as long as the
    run does, so no other run takes it for a leftover. A file system that cannot lock is left to
    `_busy`'s age rule.
    """
    temp = _owned_name(path, "tmp", secrets.token_hex(16))
    fd = os.open(temp, _OPEN_NEW, 0o600)
    with suppress(OSError):  # no locks here: `_busy` goes by age
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd, temp


@contextmanager
def _claimed(path: Path) -> Generator[tuple[int, Path]]:
    """`_temp_beside`, removed and unlocked at the end: one run's claim on the files by `path`."""
    fd, temp = _temp_beside(path)
    try:
        yield fd, temp
    finally:
        temp.unlink(missing_ok=True)
        os.close(fd)


def _aside_of(temp: Path, number: int = 1) -> Path:
    """Where this run sets a file aside: the temp's name with `aside` for `tmp`, same NONCE.

    A run that needs a second place (`number` 2) takes `-2` after it, so its files are still told
    by the temp's lock.
    """
    head, _, nonce = temp.name.rpartition(".ccs-tmp-")
    return temp.with_name(f"{head}.ccs-aside-{nonce}" + (f"-{number}" if number > 1 else ""))


def _write(path: Path, text: str, seen: Written | None) -> bool:
    """Put a shim at `path` in place of the one `seen` there, or where nothing was (None).

    False when something else is there by now: it is left alone. The text goes to a temp file first
    and is hard-linked into place, which never replaces a file and never shows half a one (`_place`
    says what happens where it cannot). The shim that was there is kept aside until the new one is
    in place, and put back if it cannot be.
    """
    with _claimed(path) as (fd, temp):
        with os.fdopen(os.dup(fd), "w", encoding="utf-8") as out:
            out.write(text)
        os.fchmod(fd, SHIM_MODE)
        old: Path | None = None
        if seen is not None:
            taken, old = _take(path, seen, temp)
            if not taken:
                return False
        try:
            placed = _place(temp, path, text)
        except OSError:
            if old is not None:  # the link just failed, so no more is tried: a rename back
                with suppress(OSError):  # it stays beside as `old`, and `_sweep` clears it
                    _move_back(old, path)
            raise
        if old is not None:
            old.unlink(missing_ok=True)  # ccs's own, and replaced (or not wanted back)
        return placed


def _place(temp: Path, path: Path, text: str) -> bool:
    """Make `temp`'s file appear at `path` without replacing anything; False if one is there.

    A hard link does it whole and at once. Where the file system has none, an exclusive create
    does it without replacing, but it exists before it is full: `_create`.
    """
    try:
        os.link(temp, path, follow_symlinks=False)
    except FileExistsError:
        return False
    except OSError as error:
        if error.errno not in _NO_LINKS:
            raise
        return _create(path, text, temp)
    return True


def _create(path: Path, text: str, claim: Path) -> bool:
    """Create the shim at `path` with an exclusive create; False if something is there.

    A failure while writing (a full disk) removes the half file again, if it is still the one made
    here. A run killed in this step leaves it: that file is empty or short and is not told from
    another program's, so it is reported as a collision and left alone.
    """
    try:
        fd = os.open(path, _OPEN_NEW, 0o700)
    except FileExistsError:
        return False
    made = os.fstat(fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fchmod(out.fileno(), SHIM_MODE)
    except OSError:
        _discard(path, made, claim)
        raise
    return True


def _discard(path: Path, made: os.stat_result, claim: Path) -> None:
    """Remove what this run made at `path` (`made`), unless another file is there by now."""
    aside = _aside_of(claim, 2)
    try:
        path.replace(aside)
    except FileNotFoundError:
        return
    info = aside.lstat()
    if (info.st_dev, info.st_ino) == (made.st_dev, made.st_ino):
        aside.unlink()
    else:
        _try_put_back(aside, path)


def _take(path: Path, seen: Written, claim: Path) -> tuple[bool, Path | None]:
    """Move the shim `seen` at `path` aside: (True, where it is), or (True, None) if it is gone.

    No system call removes a file only if it is still the one that was read. So whatever is there
    is first renamed to a name only this run knows, then read: the shim stays there, anything else
    goes back and the answer is (False, None).
    """
    aside = _aside_of(claim)
    try:
        path.replace(aside)
    except FileNotFoundError:  # another ccs run was first
        return True, None
    if read_shim(aside) == seen:
        return True, aside
    _put_back(aside, path)
    return False, None


def _remove(path: Path, seen: Written) -> bool:
    """Remove the shim `seen` at `path`; False when something else is there by now."""
    with _claimed(path) as (_fd, temp):
        taken, aside = _take(path, seen, temp)
        if aside is not None:
            aside.unlink(missing_ok=True)
        return taken


def _try_put_back(aside: Path, path: Path) -> None:
    """`_put_back` for a file that is already ccs's to lose: if it cannot, `_sweep` does."""
    with suppress(OSError):  # it stays beside as `aside`
        _put_back(aside, path)


def _put_back(aside: Path, path: Path) -> None:
    """Return what is not the shim `_take` was after, unless another file has the name by now.

    A hard link puts it back without replacing anything. Where that is not possible (no hard links
    here, or the file is another user's) `_move_back` does, and only an error that is not about
    links ends it as it is: the file stays beside, as `aside`.
    """
    try:
        os.link(aside, path, follow_symlinks=False)
    except OSError as error:
        free = _file_id(path) is None
        if free and error.errno in _NO_LINKS:
            try:
                _move_back(aside, path)
            except FileExistsError:
                pass  # taken since: below
            else:
                return
        elif free:
            raise
        if read_shim(aside) is not None:  # two other ccs runs: the later one's shim stands
            aside.unlink(missing_ok=True)
            return
        msg = f"another file took its place; the one found there is kept as {aside}"
        raise OSError(error.errno, msg) from error
    else:
        aside.unlink()


def _move_back(aside: Path, path: Path) -> None:
    """Rename `aside` to `path` where nothing is, even where no link can be made.

    A rename replaces what is there, so a file is created at `path` first (an exclusive create,
    which fails if anything is there, `FileExistsError`) and renamed over. A directory cannot be
    renamed over a file; it is renamed, which only replaces an empty directory.
    """
    if stat.S_ISDIR(aside.lstat().st_mode):
        Path(aside).rename(path)
        return
    os.close(os.open(path, _OPEN_NEW, 0o600))
    made = _file_id(path)
    try:
        Path(aside).replace(path)
    except OSError:
        if _file_id(path) == made:
            path.unlink()
        raise


@dataclass(frozen=True)
class Look:
    """What one look at a path found: `shim`, `foreign`, or `unknown` (look again)."""

    answer: str
    shim: Written | None = None
    empty: bool = False  # nothing there before, during or after the look


def _judge(path: Path) -> Look:
    """One look at `path`: which file is there, what it says, and which file is there after.

    A read counts only when a file was there before and the same file is there after. Then it is
    `shim` (a valid shim) or `foreign` (anything else). Everything else is `unknown`, to be looked
    at again: a missing file (another ccs run may have it set aside for a moment, `_remove`, and
    puts back the same file), a file that became another one during the look, or none before and
    one after. `empty` marks the look that found nothing at all.

    The answer is true for the moment of the look. A file that changes after it is seen by the
    next run; writing and removing have their own checks (`_write`, `_remove`).
    """
    before = _file_id(path)
    shim, gone = _look(path)
    after = _file_id(path)
    if not gone and before is not None and before == after:
        return Look("shim", shim) if shim is not None else Look("foreign")
    return Look("unknown", empty=gone and before is None and after is None)


_TRIES = 10  # looks at one path that other programs keep changing, before saying so


def _reconcile(path: Path, text: str, *, write: bool) -> str:
    """Make `path` the shim `text`, if what is there is ccs's own or nothing; its status.

    Every change is made only to the file that was read (`_write`). When that is no longer there,
    such as while another ccs run does the same, it looks again.
    """
    for _ in range(_TRIES):
        found = _judge(path)
        if found.answer == "foreign":
            return "collision"
        if found.answer == "unknown" and not found.empty:
            continue  # set aside by another ccs run for a moment, or changed: look again
        shim = found.shim
        if shim is not None and _current(path, text):
            return "ok"
        if not write:
            return "outdated" if shim is not None else "missing"
        try:
            if _write(path, text, shim):
                return "written"
        except OSError as error:
            return f"error: {error.strerror or error}"
    return "error: it keeps changing"


def _stale(
    directory: Path, wanted: set[str], executable: Path, home: Path
) -> list[tuple[Path, Written]]:
    """Shims in `directory` no alias names any more, written by this ccs from this config.

    Another install's shims, or ones from another HOME's config (`HOME=/tmp/x ccs …`), are
    theirs to remove. A shim whose ccs is gone is broken anyway, so it goes whoever wrote it.
    A temp file (`_temp_beside`) is left to the run that is using it; an old one was left behind.
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    source = _source(home)
    found: list[tuple[Path, Written]] = []
    for path in entries:
        shim = read_shim(path) if path.name not in wanted else None
        if shim is None or shim.config != source or _busy(path):
            continue
        if _ours(shim, executable):
            found.append((path, shim))
    return found


def _ours(shim: Written, executable: Path) -> bool:
    """Whether a shim that came from this config is this ccs's to remove (or one that is broken)."""
    return shim.executable == executable or not shim.executable.exists()


def _busy(path: Path) -> bool:
    """Whether a ccs run may still be working with this dotted file, so it is left to that run.

    A new file always is. An old one with ccs's own name (`_OWNED`) is while its run's temp file is
    locked, and where locks cannot be tried, until it is a day old. Any other dotted file is a
    leftover of an older ccs, told by what it holds and old once it is not new.
    """
    try:
        age = time.time() - path.lstat().st_ctime
    except OSError:
        return True
    owned = _OWNED.match(path.name)
    if owned is None:
        return path.name.startswith(".") and age < _TEMP_AGE
    if age < _TEMP_AGE:
        return True
    return _locked(_owned_name(path.with_name(owned["alias"]), "tmp", owned["nonce"]), age)


def _locked(holder: Path, age: float) -> bool:
    """Whether some run holds `holder`'s lock (the run is alive); `age` is how old its files are."""
    try:
        fd = os.open(holder, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:  # this file system cannot lock: only a very old file is not in use
        return age < _STALLED
    finally:
        os.close(fd)
    return False


def _sweep(directory: Path, executable: Path, home: Path) -> None:
    """Clean up what killed ccs runs left beside the shims, none that a run is still using.

    ccs's own temp file goes, whatever it holds: its name shows ccs made it. A file set aside is
    what another file's place was taken by: a shim of this ccs goes, anything else is put back
    where it was if nothing is there now, and otherwise stays. Asides are looked at first: they are
    held by their run's temp file.
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return
    source = _source(home)
    for path in entries:
        owned = _OWNED.match(path.name)
        if owned is None or _busy(path):
            continue
        try:
            if owned["kind"] == "tmp":
                path.unlink(missing_ok=True)
                continue
            shim = read_shim(path)
            if shim is not None and shim.config == source and _ours(shim, executable):
                path.unlink(missing_ok=True)
            else:
                _put_back(path, directory / owned["alias"])
        except OSError:
            continue  # left for the next run: nothing is lost by leaving it


def _clear(path: Path, seen: Written) -> str | None:
    """Remove the stale shim `seen` at `path`: its status, or `None` for another run's doing.

    `removed`, `collision` (`_judge`: a file that is not a shim, the same before and after the
    read), or the error that it keeps changing, after as many looks as `_reconcile` takes. `None`
    when a shim is there that another run wrote, or every look found nothing. A look that cannot
    tell is never an answer: it is made again.
    """
    if _remove(path, seen):
        return "removed"
    nothing = True
    for _ in range(_TRIES):
        found = _judge(path)
        if found.answer == "shim":
            return None
        if found.answer == "foreign":
            return "collision"
        nothing = nothing and found.empty
    return None if nothing else "error: it keeps changing"


def sync(config: Config, home: Path, executable: Path, *, write: bool = True) -> list[Shim]:
    """Reconcile the shims with the config; with `write=False`, only say what would change."""
    directory = shim_dir(config, home, executable)
    wanted = configured(config)
    if write:
        _sweep(directory, executable, home)
    shims: list[Shim] = []
    for alias, arguments in wanted.items():
        path = directory / alias
        text = shim_text(arguments, executable, home)
        shims.append(Shim(alias, arguments, path, _reconcile(path, text, write=write)))
    for path, seen in _stale(directory, set(wanted), executable, home):
        status: str | None = "stale"
        if write:
            try:
                status = _clear(path, seen)
            except OSError as error:
                status = f"error: {error.strerror or error}"
        if status is not None:  # else another ccs run wrote a shim there just now, or it is gone
            shims.append(Shim(path.name, (), path, status))
    return shims


def problems(shims: Iterable[Shim]) -> list[str]:
    """One line per shim that is not in sync, for stderr."""
    lines: list[str] = []
    for shim in shims:
        if shim.status == "collision":
            lines.append(
                f"alias {shim.alias}: {shim.path} exists and is not a ccs shim; left alone"
            )
        elif not shim.in_sync:
            lines.append(f"alias {shim.alias}: {shim.path}: {shim.status}")
    return lines


@dataclass(frozen=True)
class Run:
    """A ccs run that keeps its own files (the shims, the zsh init): what they come from."""

    executable: Path
    home: Path
    config: Config


def completing() -> bool:
    """Whether the shell is asking for completions (Typer's `_CCS_COMPLETE`, however named)."""
    return any(k.startswith("_") and k.endswith("_COMPLETE") for k in os.environ)


def this_run(home: Path | None = None, argv0: str | None = None) -> Run | None:
    """This run, when it should bring ccs's own files up to date; else `None`.

    Nothing happens without a command path to point at (see `running_executable`), nor while the
    shell asks for completions, nor when the files would point at a ccs that PATH does not reach:
    set `shim_dir` for that. A run through the uv tool venv's own path (an MCP registration made
    before 0.18.0 starts `ccs mcp` that way) counts as the PATH `ccs` it is the same file as, so
    the files keep naming `path_ccs()`. A config that does not load is left for the command itself
    to report.
    """
    executable = running_executable(argv0)
    if executable is None or completing():
        return None
    if not _on_path(executable.parent):
        named = path_ccs()
        if named is not None and same_file(named, executable):
            executable = named
    home = home or Path.home()
    try:
        config = load_config(home)
    except CcError:
        return None
    if not (config.accounts and config.accounts.shim_dir) and not _on_path(executable.parent):
        return None
    return Run(executable=executable, home=home, config=config)


def sync_run(run: Run) -> list[str]:
    """Reconcile the shims for `run`; problems back as lines, never raised."""
    try:
        return problems(sync(run.config, run.home, run.executable))
    except OSError as error:
        return [f"aliases: {error}"]


def autosync(home: Path | None = None, argv0: str | None = None) -> list[str]:
    """What every ccs run does first: reconcile the shims (when `this_run` says so).

    `ccs mcp` included: it runs as the PATH `ccs` it is registered with, so it needs no exception;
    a run whose PATH does not reach ccs (a minimal launchd PATH) is skipped by `this_run` as any
    other.
    """
    run = this_run(home, argv0)
    return [] if run is None else sync_run(run)


def configured(config: Config) -> dict[str, tuple[str, ...]]:
    """Every alias and its arguments: each account's `cli_alias`, then `[aliases]`."""
    table = config.accounts.accounts if config.accounts else ()
    short = {a.cli_alias: ("--account", a.name) for a in table if a.cli_alias}
    return {**short, **dict(config.aliases)}


def _path_dirs() -> list[Path]:
    """PATH's absolute directories, `~` expanded as a shell would have (zsh leaves it as written).

    Relative entries (`.`, `bin`, `node_modules/.bin`) and empty ones (the current directory) are
    dropped: they name whatever directory ccs happens to start in, and a `ccs` found there must
    never be written into a file that outlives this run (the zsh init, a shim, a registration).
    """
    entries = (Path(entry).expanduser() for entry in os.environ.get("PATH", "").split(os.pathsep))
    return [entry for entry in entries if entry.is_absolute()]


def _on_path(directory: Path) -> bool:
    return directory in _path_dirs()


def _which(command: str) -> Path | None:
    """The file PATH runs for `command`: `shutil.which`, over `~`-expanded entries."""
    found = shutil.which(command, path=os.pathsep.join(str(d) for d in _path_dirs()))
    return None if found is None else Path(found)


def path_ccs() -> Path | None:
    """`ccs` as PATH names it: absolute, `~` expanded, symlinks kept (`~/.local/bin/ccs`).

    The one path ccs points anything long-lived at (the MCP registration, the shims, the zsh init
    file): uv repoints the PATH entry on a reinstall, where the tool venv's own path can move.
    """
    found = _which("ccs")
    return None if found is None else found.absolute()


def same_file(a: Path, b: Path) -> bool:
    """Whether two paths are the one file (`os.path.samefile`); `False` when either is missing."""
    try:
        return Path(a).samefile(b)
    except OSError:
        return False


def own_ccs(running: Path | None) -> Path | None:
    """The ccs to name in the zsh init file: `path_ccs()` only when it is this very program.

    `running` is the ccs this process runs as (`running_executable`). When PATH's `ccs` is another
    file, the running one is named instead; when the running one is unknown (`python -m`), PATH's
    is taken as found, which `_path_dirs` limits to absolute entries.
    """
    named = path_ccs()
    if running is None:
        return named
    return named if named is not None and same_file(named, running) else running


def format_shims(shims: list[Shim]) -> str:
    """`ccs account aliases`: one row per alias, and a note when PATH finds something else."""
    if not shims:
        return 'no aliases configured ([aliases] agents2 = ["--account", "sub2"])'
    header = ("ALIAS", "ARGUMENTS", "STATUS", "PATH")
    rows = [(s.alias, shlex.join(s.arguments) or "-", s.status, str(s.path)) for s in shims]
    widths = [max(len(cells[i]) for cells in (header, *rows)) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()
        for cells in (header, *rows)
    ]
    for shim in shims:
        if shim.status in {"ok", "written"}:
            found = _which(shim.alias)
            if found is None:
                lines.append(f"!! {shim.alias}: {shim.path.parent} is not on PATH")
            elif found != shim.path:
                lines.append(f"!! {shim.alias}: PATH finds {found} first")
    return "\n".join(lines)
