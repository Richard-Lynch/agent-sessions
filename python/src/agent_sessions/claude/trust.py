"""Workspace trust: a background session refuses an untrusted directory, so cc grants it first.

Ported from the session launcher's `trust.py`. Approval is a file outside every repo,
`~/.config/cc/trusted-dirs` (one absolute path or glob per line, `~` expanded, `#` comments): a
marker inside a repo would let any cloned repo approve itself. `cc new --trust` appends the folder
(asking for a session there is the approval). For an approved folder cc sets the documented
`projects["<path>"].hasTrustDialogAccepted = true` in `~/.claude.json`, where `<path>` is the repo
root, or the folder itself outside a repo. A linked git worktree (`.claude/worktrees/<name>`, say)
is trusted through its main checkout, as claude itself does.
"""

import fnmatch
import json
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions import worktrees
from agent_sessions.config import Paths, expand
from agent_sessions.errors import CcError, UntrustedError
from agent_sessions.worktrees import git, main_root

GIT_TIMEOUT = worktrees.GIT_TIMEOUT  # public since 0.1; the git helper moved to worktrees
GRANT_ATTEMPTS = 3
GRANT_SETTLE = 0.5  # seconds: a running session may rewrite ~/.claude.json concurrently


def trust_key(path: Path) -> Path:
    """The path Claude checks trust under: the main checkout of the repo, else the folder.

    A linked worktree counts as its main checkout: claude opens one the main checkout trusts, even
    with an explicit `false` recorded for the worktree itself (checked against claude 2.1.311).
    """
    root = main_root(path)
    return root or path.resolve()


def is_repo(path: Path) -> bool:
    return git(path, "rev-parse", "--git-dir") is not None


def approved_patterns(paths: Paths) -> list[str]:
    """The trusted-dirs file's patterns, `~` expanded against the same home."""
    try:
        lines = paths.trusted_dirs.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    patterns: list[str] = []
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if line:
            patterns.append(str(expand(line, paths.home)).rstrip("/") or "/")
    return patterns


def _matches_parts(k: tuple[str, ...], p: tuple[str, ...]) -> bool:
    if not p:
        return not k
    if p[0] == "**":
        return any(_matches_parts(k[i:], p[1:]) for i in range(len(k) + 1))
    return bool(k) and fnmatch.fnmatchcase(k[0], p[0]) and _matches_parts(k[1:], p[1:])


def _matches(key: Path, pattern: str) -> bool:
    # Segment by segment, like a shell glob: fnmatch alone lets "*" cross "/", so "~/code/*" would
    # also approve "~/code/a/vendor/b". A whole "**" segment matches any number of them (zero too):
    # "~/code/**" approves ~/code and everything below it, "/**" every folder.
    parts: list[str] = []
    for part in Path(pattern).parts:
        if not (part == "**" and parts and parts[-1] == "**"):  # "**/**" is "**", and stays fast
            parts.append(part)
    return _matches_parts(key.parts, tuple(parts))


def is_approved(key: Path, paths: Paths) -> bool:
    return any(_matches(key, pattern) for pattern in approved_patterns(paths))


def approve(key: Path, paths: Paths) -> bool:
    """Record `key` in the approvals file. False when it was already covered."""
    if is_approved(key, paths):
        return False
    file = paths.trusted_dirs
    file.parent.mkdir(parents=True, exist_ok=True)
    header = (
        ""
        if file.exists()
        else "# Folders cc may trust for Claude Code (one path or glob per line).\n"
    )
    today = datetime.now(tz=UTC).date()
    with file.open("a", encoding="utf-8") as out:
        out.write(f"{header}{key}  # approved {today} via cc new --trust\n")
    return True


def _projects(paths: Paths) -> dict[str, object]:
    try:
        data = json.loads(paths.claude_json.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    projects = data.get("projects", {}) if isinstance(data, dict) else {}
    return projects if isinstance(projects, dict) else {}


def _accepted(entry: object) -> bool:
    return isinstance(entry, dict) and bool(entry.get("hasTrustDialogAccepted"))


def is_trusted(key: Path, paths: Paths, *, in_repo: bool = True) -> bool:
    """Would Claude open `key` without the trust prompt?

    A git repo needs its own entry. Outside a repo, a folder's own `true` or the nearest
    ancestor's entry decides: claude records `false` for a folder it opened through a trusted
    parent, and opens it again without asking (seen on 2.1.311, issue #13), so that `false` does
    not override the parent.
    """
    projects = _projects(paths)
    own = projects.get(str(key))
    if own is not None and (_accepted(own) or in_repo):
        return _accepted(own)
    if in_repo:
        return False
    for parent in key.parents:
        if str(parent) in projects:
            return _accepted(projects[str(parent)])
    return False


def grant(key: Path, paths: Paths, *, attempts: int = GRANT_ATTEMPTS) -> None:
    """Set hasTrustDialogAccepted for `key`, preserving everything else in the global config file.

    Running sessions rewrite the file too, so write atomically from a fresh read and re-check
    afterwards; retry if a concurrent write dropped it.
    """
    path = paths.claude_json
    if not path.parent.is_dir():  # claude creates its own folder; cc never does
        msg = f"{path.parent} does not exist, so there is nowhere to record trust; not creating it"
        raise CcError(msg)
    # A global config file that is a link is written through to its target, never replaced.
    target = Path(os.path.realpath(path))
    if target != path and not target.parent.is_dir():
        msg = f"{path} is a link to {target}, whose folder does not exist; not touching it"
        raise CcError(msg)
    for _ in range(attempts):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            msg = f"{path} is not a JSON object; not touching it"
            raise CcError(msg)
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            msg = f"{path}: 'projects' is not an object; not touching it"
            raise CcError(msg)
        entry = projects.setdefault(str(key), {})
        if not isinstance(entry, dict):
            msg = f"{path}: projects[{str(key)!r}] is not an object; not touching it"
            raise CcError(msg)
        entry["hasTrustDialogAccepted"] = True
        mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
        try:
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".claude.json.")
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(data, out, indent=2)
            Path(tmp).chmod(mode)
            Path(tmp).replace(target)
        except OSError as error:
            msg = f"cannot write {target} (the global config file {path}): {error}; not touching it"
            raise CcError(msg) from error
        time.sleep(GRANT_SETTLE)
        if is_trusted(key, paths):
            return
    msg = f"couldn't record trust for {key} in {path} (concurrent writes?)"
    raise CcError(msg)


def ensure_trusted(
    work_dir: Path, paths: Paths, *, approve_now: bool, auto: bool = False
) -> str | None:
    """Make sure Claude will open `work_dir` without its trust prompt, or stop here.

    Returns a one-line note of what was done (approved and/or trusted), or None when nothing was
    needed. With `approve_now` (the user asked for this session, which is the approval) the folder
    is recorded in the trusted-dirs file first; otherwise it must already be listed there, unless
    `auto` (`[trust] auto`) approves every folder.
    """
    key = trust_key(work_dir)
    # A folder the caller's `CLAUDE_CONFIG_DIR` names (`~/.claude` itself too) is the caller's own
    # file: its "trusted" never stands in for the approvals list (issue #242).
    trusted = is_trusted(key, paths, in_repo=is_repo(work_dir))
    if trusted and not paths.claude_from_env:
        return None
    notes: list[str] = []
    if approve_now and approve(key, paths):
        notes.append(f"approved {key} in {paths.trusted_dirs}")
    if trusted and is_approved(key, paths):  # both: nothing to write (a write can drop Claude's)
        return "; ".join(notes) or None
    if auto and not is_approved(key, paths):
        grant(key, paths)
        notes.append(f"trusted {key} for Claude Code (auto)")
        return "; ".join(notes)
    if not is_approved(key, paths):
        if trusted:  # trusted in the variable's folder, which is not taken on its word
            msg = (
                f"{key} is trusted in {paths.claude_json}, but CLAUDE_CONFIG_DIR is set, so ccs "
                f"doesn't take that folder's word for it. Approve it with --trust, or add it to "
                f"{paths.trusted_dirs}"
            )
            raise UntrustedError(msg)
        msg = (
            f"{key} isn't a trusted folder, so `claude --bg` would refuse it (and an interactive "
            f"session would wait at the trust prompt). Re-run with --trust, or add it to "
            f"{paths.trusted_dirs}"
        )
        raise UntrustedError(msg)
    grant(key, paths)
    notes.append(f"trusted {key} for Claude Code")
    return "; ".join(notes)
