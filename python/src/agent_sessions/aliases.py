"""`cli_alias`: a command on PATH per account (`cc2` = `ccs claude --account sub2`).

Each alias is a shim, a two-line sh script written beside the running ccs (or in
`[accounts] shim_dir`) that execs this ccs by its absolute path. Every ccs run reconciles them
(`autosync`): missing shims are written, changed ones rewritten, and shims no longer configured
removed. Only a file carrying `MARKER` is ever rewritten or removed; anything else with an alias's
name is a collision, reported and left alone.
"""

import os
import shlex
import shutil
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
_HEAD = 512  # bytes read to look for the marker; a shim is far shorter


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


def shim_text(account: str, executable: Path, home: Path) -> str:
    """A shim's text: exec this ccs, on `account`, with the arguments passed through."""
    shown = config_path(home)
    where = f"~/{shown.relative_to(home)}" if shown.is_relative_to(home) else str(shown)
    return (
        "#!/bin/sh\n"
        f"{MARKER} for account {account} (from {where}); edit the config, not this file\n"
        f'exec {shlex.quote(str(executable))} claude --account {account} "$@"\n'
    )


def _is_shim(path: Path) -> bool:
    try:
        with path.open("rb") as file:
            return MARKER.encode() in file.read(_HEAD)
    except OSError:
        return False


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


def _stale(directory: Path, wanted: set[str]) -> Iterable[Path]:
    """Shims in `directory` (by their marker) that no alias names any more."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    return sorted(
        p
        for p in entries
        if p.name not in wanted and not p.is_symlink() and p.is_file() and _is_shim(p)
    )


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
        if exists and (path.is_symlink() or not _is_shim(path)):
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
    for path in _stale(directory, {alias for alias, _ in configured}):
        status = "stale"
        if write:
            try:
                path.unlink()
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


def autosync(home: Path | None = None, argv0: str | None = None) -> list[str]:
    """What every ccs run does first: reconcile the shims; problems back as lines, never raised.

    Nothing happens without a command path to point at (see `running_executable`), nor while the
    shell asks for completions (Typer's `_CCS_COMPLETE`); a config that does not load is left for
    the command itself to report.
    """
    executable = running_executable(argv0)
    if executable is None or any(k.startswith("_") and k.endswith("_COMPLETE") for k in os.environ):
        return []
    home = home or Path.home()
    try:
        config = load_config(home)
        return problems(sync(config, home, executable))
    except CcError:
        return []
    except OSError as error:
        return [f"cli_alias: {error}"]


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
            found = shutil.which(shim.alias)
            if found is None:
                lines.append(f"!! {shim.alias}: {shim.path.parent} is not on PATH")
            elif Path(found) != shim.path:
                lines.append(f"!! {shim.alias}: PATH finds {found} first")
    return "\n".join(lines)
