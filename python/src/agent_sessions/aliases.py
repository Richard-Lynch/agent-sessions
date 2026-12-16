"""`cli_alias`: a command on PATH per account (`cc2` = `ccs --account sub2 --no-worktree`).

Each alias is a shim, a three-line sh script written beside the running ccs (or in
`[accounts] shim_dir`) that execs this ccs by its absolute path. Every ccs run reconciles them
(`autosync`): missing shims are written, changed ones rewritten, and shims no longer configured
removed. Only a file of exactly a shim's shape (`read_shim`) is ever rewritten or removed, and a
stale one only when it came from this ccs and this config file; anything else with an alias's name
is a collision, reported and left alone.
"""

import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.config import Config, config_path, expand, load_config
from agent_sessions.errors import CcError

# Kept the same however the command is named: it is how a shim is told from anything else.
MARKER = "# managed by ccs: cli_alias"
SHIM_MODE = 0o755
_MAX_SIZE = 1024  # a shim is far shorter; anything bigger is not one
_COMMENT = re.compile(
    rf"\A{re.escape(MARKER)} for account ([a-z0-9][a-z0-9_-]*) \(from (.+)\); "
    r"edit the config, not this file\Z"
)
_EXEC = re.compile(r'\Aexec (.+) --account ([a-z0-9][a-z0-9_-]*) --no-worktree "\$@"\Z')
# What a shim ran before an alias meant `ccs`: still ccs's own, so it is rewritten or removed.
_OLD_EXEC = re.compile(r'\Aexec (.+) claude --account ([a-z0-9][a-z0-9_-]*) "\$@"\Z')


@dataclass(frozen=True)
class Written:
    """What a shim on disk says: its account, the ccs it execs and the config it came from."""

    account: str
    executable: Path
    config: str


@dataclass(frozen=True)
class Shim:
    """One alias as it is, or as it should be."""

    alias: str
    account: str  # "" for a stale shim no account names any more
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


def shim_text(account: str, executable: Path, home: Path) -> str:
    """A shim's text: exec this ccs on `account`, in the current checkout, with the arguments.

    `--no-worktree` is only the default (`-w NAME` after it wins), so a bare `cc1` starts where
    you are instead of in a new git worktree.
    """
    return (
        "#!/bin/sh\n"
        f"{MARKER} for account {account} (from {_source(home)}); edit the config, not this file\n"
        f'exec {shlex.quote(str(executable))} --account {account} --no-worktree "$@"\n'
    )


def read_shim(path: Path) -> Written | None:
    """What the shim at `path` says, or `None` when it is not exactly a shim `shim_text` writes.

    A regular file (never followed through a link), at most 1 KB, of exactly three lines: so a
    script that mentions the marker, or an edited copy of a shim, is never taken for one. The text
    an older ccs wrote (`_OLD_EXEC`) counts too.
    """
    lines = _small_text(path).split("\n")
    if lines[:1] != ["#!/bin/sh"] or lines[3:] != [""]:  # three lines, each ending in \n
        return None
    comment = _COMMENT.match(lines[1])
    command = _EXEC.match(lines[2]) or _OLD_EXEC.match(lines[2])
    if comment is None or command is None or comment.group(1) != command.group(2):
        return None
    executable = _one_word(command.group(1))
    if executable is None:
        return None
    return Written(account=comment.group(1), executable=Path(executable), config=comment.group(2))


def _small_text(path: Path) -> str:
    """A regular file's text (links not followed) when it is small enough to be a shim, else ""."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SIZE:
            return ""
        return path.read_text(encoding="utf-8")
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


def _write(path: Path, text: str) -> None:
    """Mode 0755, written to a temp file beside it and renamed: never torn."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        Path(tmp).chmod(SHIM_MODE)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _stale(directory: Path, wanted: set[str], executable: Path, home: Path) -> Iterable[Path]:
    """Shims in `directory` no alias names any more, written by this ccs from this config.

    Another install's shims, or ones from another HOME's config (`HOME=/tmp/x ccs …`), are
    theirs to remove. A shim whose ccs is gone is broken anyway, so it goes whoever wrote it.
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    source = _source(home)
    found: list[Path] = []
    for path in entries:
        shim = read_shim(path) if path.name not in wanted else None
        if shim is None or shim.config != source:
            continue
        if shim.executable == executable or not shim.executable.exists():
            found.append(path)
    return found


def sync(config: Config, home: Path, executable: Path, *, write: bool = True) -> list[Shim]:
    """Reconcile the shims with the config; with `write=False`, only say what would change."""
    directory = shim_dir(config, home, executable)
    table = config.accounts.accounts if config.accounts else ()
    configured = [(a.cli_alias, a.name) for a in table if a.cli_alias]
    shims: list[Shim] = []
    for alias, account in configured:
        path = directory / alias
        text = shim_text(account, executable, home)
        exists = path.exists() or path.is_symlink()
        if exists and read_shim(path) is None:
            status = "collision"
        elif _current(path, text):
            status = "ok"
        elif not write:
            status = "outdated" if exists else "missing"
        else:
            try:
                _write(path, text)
                status = "written"
            except OSError as error:
                status = f"error: {error.strerror or error}"
        shims.append(Shim(alias, account, path, status))
    for path in _stale(directory, {alias for alias, _ in configured}, executable, home):
        status = "stale"
        if write:
            try:
                path.unlink(missing_ok=True)  # another ccs run may have removed it first
                status = "removed"
            except OSError as error:
                status = f"error: {error.strerror or error}"
        shims.append(Shim(path.name, "", path, status))
    return shims


def problems(shims: Iterable[Shim]) -> list[str]:
    """One line per shim that is not in sync, for stderr."""
    lines: list[str] = []
    for shim in shims:
        if shim.status == "collision":
            lines.append(
                f"cli_alias {shim.alias}: {shim.path} exists and is not a ccs shim; left alone"
            )
        elif not shim.in_sync:
            lines.append(f"cli_alias {shim.alias}: {shim.path}: {shim.status}")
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
        return [f"cli_alias: {error}"]


def autosync(home: Path | None = None, argv0: str | None = None) -> list[str]:
    """What every ccs run does first: reconcile the shims (when `this_run` says so).

    `ccs mcp` included: it runs as the PATH `ccs` it is registered with, so it needs no exception;
    a run whose PATH does not reach ccs (a minimal launchd PATH) is skipped by `this_run` as any
    other.
    """
    run = this_run(home, argv0)
    return [] if run is None else sync_run(run)


def alias_accounts(config: Config) -> dict[str, str]:
    """Every configured `cli_alias` and the account it runs on, in config order."""
    table = config.accounts.accounts if config.accounts else ()
    return {a.cli_alias: a.name for a in table if a.cli_alias}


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
        return 'no cli_alias configured ([accounts.NAME] cli_alias = "cc2")'
    header = ("ALIAS", "ACCOUNT", "STATUS", "PATH")
    rows = [(s.alias, s.account or "-", s.status, str(s.path)) for s in shims]
    widths = [max(len(cells[i]) for cells in (header, *rows)) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()
        for cells in (header, *rows)
    ]
    for shim in shims:
        if shim.account and shim.status in {"ok", "written"}:
            found = _which(shim.alias)
            if found is None:
                lines.append(f"!! {shim.alias}: {shim.path.parent} is not on PATH")
            elif found != shim.path:
                lines.append(f"!! {shim.alias}: PATH finds {found} first")
    return "\n".join(lines)
