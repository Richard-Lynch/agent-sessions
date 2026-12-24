"""`[aliases]`: commands on PATH that are ccs with arguments put in front.

`agents1 = ["--account", "sub1"]` makes `agents1 ARGS` mean `ccs --account sub1 ARGS`;
`[accounts.sub1] cli_alias = "agents1"` is short for the same thing.

Each alias is a shim, a three-line sh script written beside the running ccs (or in
`[accounts] shim_dir`) that execs this ccs by its absolute path. Every ccs run reconciles them
(`autosync`): missing shims are written, changed ones rewritten, and shims no longer configured
removed. Only a file that is exactly a shim ccs wrote (`read_shim`) is ever rewritten or removed,
and a stale one only when it came from this ccs and this config file; anything else with an alias's
name is a collision, reported and left alone.
"""

import errno
import hashlib
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.config import Config, config_path, expand, load_config
from agent_sessions.errors import CcError

# Kept the same however the command is named: it is how a shim is told from anything else.
MARKER = "# managed by ccs: cli_alias"
SHIM_MODE = 0o755
_HEAD = f"#!/bin/sh\n{MARKER} "  # how every shim starts: anything else is not read further
# What link(2) says where the file system has no hard links (exFAT: EPERM; others ENOTSUP,
# EOPNOTSUPP or ENOSYS). Any other error is not about links and ends the write as an error.
_NO_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})
_OPEN_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
# Seconds before a dotted file is taken for a dead run's. A day, so a run that is only paused (a
# laptop asleep) is never mistaken for one. Accepted limit: a run paused for more than that between
# two steps, while a folder with the alias's name appears, and then killed leaves that folder beside
# its place under a hidden name; nothing is deleted.
_TEMP_AGE = 24 * 3600.0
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


def _temp_beside(path: Path) -> tuple[int, Path]:
    """A new file in the same folder, open; its name starts with a dot, as no alias's can."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    return fd, Path(name)


def _write(path: Path, text: str, seen: Written | None) -> bool:
    """Put a shim at `path` in place of the one `seen` there, or where nothing was (None).

    False when something else is there by now: it is left alone. The text goes to a temp file first
    and is hard-linked into place, which never replaces a file and never shows half a one. Whether
    links work is found out first (`_links`), before anything is moved; where they do not, the shim
    is created at its name instead (`_write_without_links`).
    """
    fd, temp = _temp_beside(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        temp.chmod(SHIM_MODE)
        if not _links(path, temp):
            return _write_without_links(path, text, seen)
        if seen is not None and not _remove(path, seen):
            return False
        try:
            path.hardlink_to(temp)
        except FileExistsError:
            return False
        return True
    finally:
        temp.unlink(missing_ok=True)


def _links(path: Path, temp: Path) -> bool:
    """Whether the file system has hard links: link `temp` to a second name, and remove that.

    Only the errors a file system without links gives mean no; any other is raised, with nothing
    yet touched.
    """
    probe = _unused_beside(path)
    try:
        os.link(temp, probe)
    except OSError as error:
        if error.errno in _NO_LINKS:
            return False
        raise
    probe.unlink(missing_ok=True)
    return True


def _unused_beside(path: Path) -> Path:
    """A name only this run knows, dotted like every temp name (`_in_use` and `_stale` know it)."""
    return path.with_name(f".{path.name}.{secrets.token_hex(8)}")


def _write_without_links(path: Path, text: str, seen: Written | None) -> bool:
    """`_write` where there are no hard links: an exclusive create, which never replaces a file.

    The old shim stays aside (`_take`) until the new one is in place, and if it never is, `_stale`
    removes it once it is old. False when another file has the name: it is left alone.
    """
    old: Path | None = None
    if seen is not None:
        taken, old = _take(path, seen)
        if not taken:
            return False
    placed = _create(path, text)
    if placed and old is not None:
        old.unlink(missing_ok=True)  # the new shim is in place
    return placed


def _create(path: Path, text: str) -> bool:
    """Create `path` with `text` and the shim's mode, exclusively; False if anything is there.

    Nothing is removed or restored if the write fails: another program may have the name by then.
    The file is left, and the error says to look at it first: it may be another program's by then.
    """
    try:
        fd = os.open(path, _OPEN_NEW, 0o700)
    except FileExistsError:
        return False
    try:
        try:
            os.fchmod(fd, SHIM_MODE)  # before the text, so nothing is left to fail once written
        except OSError:
            os.close(fd)  # not yet in the closing context below
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
    except OSError as error:
        msg = (
            f"could not finish writing {path} ({error.strerror or error}); look at that file, "
            "and if it is an unfinished ccs alias, delete it and run ccs again"
        )
        raise OSError(error.errno, msg) from error
    return True


def _remove(path: Path, seen: Written) -> bool:
    """Remove the shim `seen` at `path`; False when something else is there by now."""
    taken, aside = _take(path, seen)
    if aside is not None:
        aside.unlink(missing_ok=True)
    return taken


def _take(path: Path, seen: Written) -> tuple[bool, Path | None]:
    """Move the shim `seen` at `path` aside: (True, where it is), (True, None) if it is gone.

    No system call removes a file only if it is still the one that was read. So whatever is there
    is first renamed to a name only this run knows, then read: the shim stays aside, anything else
    goes back and the answer is (False, None). The name is a file already, so a directory is not
    moved onto it, and it holds the shim's own text, so that a run killed here leaves a whole shim
    (which `_stale` removes), never an empty file.
    """
    fd, aside = _temp_beside(path)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(_text(seen.arguments, seen.executable, seen.config))
    try:
        path.replace(aside)
    except OSError as error:
        aside.unlink()
        if isinstance(error, FileNotFoundError):  # another ccs run was first
            return True, None
        if isinstance(error, NotADirectoryError):  # a directory is there now: it did not move
            return False, None
        raise
    if read_shim(aside) == seen:
        return True, aside
    _put_back(aside, path)
    return False, None


def _put_back(aside: Path, path: Path) -> None:
    """Return what is not the shim `_remove` was after, unless another file has the name by now."""
    try:
        os.link(aside, path, follow_symlinks=False)
    except OSError as error:
        if _file_id(path) is not None:
            if read_shim(aside) is not None:  # two other ccs runs: the later one's shim stands
                aside.unlink(missing_ok=True)
                return
            msg = f"another file took its place; the one found there is kept as {aside}"
            raise OSError(error.errno, msg) from error
        aside.rename(path)  # it cannot be hard-linked (another user's file, say)
    else:
        aside.unlink()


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
        if shim is None or shim.config != source or _in_use(path):
            continue
        if shim.executable == executable or not shim.executable.exists():
            found.append((path, shim))
    return found


def _in_use(path: Path) -> bool:
    """Whether this is a temp file so new that a ccs run may be working with it."""
    try:
        return path.name.startswith(".") and time.time() - path.lstat().st_ctime < _TEMP_AGE
    except OSError:
        return True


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
