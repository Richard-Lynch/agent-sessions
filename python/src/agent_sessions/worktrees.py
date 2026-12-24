"""Git worktrees for new sessions (issue #30): when `new` asks claude for one, and its name.

ccs creates no worktree itself: it passes claude's own `--worktree NAME`, and claude creates
`<repo>/.claude/worktrees/NAME` on a fresh branch `worktree-NAME` and owns its lifecycle. A linked
worktree shares the main checkout's trust, so trust and the REPO column use the main repo.
"""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

GIT_TIMEOUT = 10.0
AUTO = "auto"
NEVER = "never"
MODES = (AUTO, NEVER)
WORKTREES = (".claude", "worktrees")
BRANCH_PREFIX = "worktree-"  # the branch claude makes for `--worktree NAME`
NAME_MAX = 60  # claude allows 64; room for a `-N` suffix
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def git(path: Path, *args: str) -> str | None:
    """Stdout of `git -C path args`, `None` when git says no (or is absent)."""
    try:
        done = subprocess.run(
            ["git", "-C", str(path), *args],  # ruff: ignore[start-process-with-partial-path] git's own PATH lookup is what we want
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def main_root(path: Path) -> Path | None:
    """The main checkout of the repo `path` is in (from a linked worktree too); None outside.

    Git lists the main worktree first, whatever the layout (a submodule too). A bare repo has no
    main checkout, and a `--separate-git-dir` one seen from a linked worktree lists the git dir
    (nothing records the checkout): then it is the checkout `path` is in.
    """
    listing = git(path, "worktree", "list", "--porcelain")
    if listing is None:
        return None
    main = listing.split("\n\n", 1)[0].splitlines()
    if main and main[0].startswith("worktree ") and "bare" not in main:
        found = Path(main[0].removeprefix("worktree ")).resolve()
        common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common or found != Path(common).resolve():
            return found
    return checkout_root(path)


def checkout_root(path: Path) -> Path | None:
    """The top of the checkout `path` is in (a linked worktree's own); None outside a repo."""
    top = git(path, "rev-parse", "--show-toplevel")
    return Path(top).resolve() if top else None


def claude_worktree_root(path: Path) -> Path | None:
    """The repo whose `.claude/worktrees/<name>` holds `path`, or None when it is not in one."""
    parts = path.parts
    for i in range(len(parts) - len(WORKTREES) - 1):
        if parts[i + 1 : i + 1 + len(WORKTREES)] == WORKTREES:
            return Path(*parts[: i + 1])
    return None


def repo_label(cwd: str) -> str:
    """The REPO column: the folder's name, or the repo's for a session in a claude worktree."""
    if not cwd:
        return "?"
    path = Path(cwd)
    root = claude_worktree_root(path)
    return (root or path).name or cwd


def safe_name(name: str) -> str:
    """`name` as a worktree and branch name claude accepts: letters, digits, `.`, `_`, `-`."""
    safe = _UNSAFE.sub("-", name)
    while ".." in safe:
        safe = safe.replace("..", ".")
    safe = safe[:NAME_MAX].strip("-.").removesuffix(".lock").strip("-.")
    return safe or "session"


def _taken(roots: tuple[Path, ...], name: str) -> bool:
    if any((root.joinpath(*WORKTREES) / name).exists() for root in roots):
        return True
    branch = f"refs/heads/{BRANCH_PREFIX}{name}"  # branches are shared by every checkout
    return git(roots[0], "rev-parse", "--verify", "--quiet", branch) is not None


def auto_name(root: Path, session_name: str, *others: Path) -> str:
    """The session's name made safe, with `-2`, `-3`… past a worktree or branch already there.

    `root` is the checkout claude creates the worktree in; `others` are also checked (the main
    checkout, when launching from a linked one).
    """
    base = safe_name(session_name)
    name, n = base, 2
    while _taken((root, *others), name):
        name, n = f"{base}-{n}", n + 1
    return name


@dataclass(frozen=True)
class Plan:
    """What `new` does about a worktree: `name` "" for none, and why (for notes and --explain)."""

    name: str
    path: Path | None
    reason: str


def plan(work_dir: Path, wanted: str, session_name: str) -> Plan:
    """Issue #30's rule. `wanted` is a name (`-w`), `auto` or `never`.

    Auto: a worktree when `work_dir` is in a git repo and not already in a claude worktree.
    """
    if wanted == NEVER:
        return Plan("", None, 'off (--no-worktree or [new] worktree = "never")')
    # Claude creates the worktree in the checkout it is launched from (a linked one's own top).
    top = checkout_root(work_dir)
    if wanted != AUTO:
        path = top.joinpath(*WORKTREES, wanted) if top else None
        return Plan(wanted, path, "named with -w")
    if top is None:
        return Plan("", None, "none: not in a git repository")
    if claude_worktree_root(work_dir.resolve()) is not None:
        return Plan("", None, "none: already in a worktree under .claude/worktrees/")
    if git(top, "rev-parse", "--verify", "--quiet", "HEAD") is None:
        return Plan("", None, "none: the repository has no commit yet")
    main = main_root(work_dir)
    name = auto_name(top, session_name, *((main,) if main and main != top else ()))
    return Plan(name, top.joinpath(*WORKTREES, name), "auto: the folder is in a git repository")


@dataclass(frozen=True)
class Leftover:
    """A worktree under `.claude/worktrees/` no live session runs in (`ccs doctor`)."""

    path: Path
    dirty: bool | None  # None: git could not tell
    ahead: int | None  # commits not on the main branch; None: no main branch found

    def describe(self) -> str:
        dirty = {True: "dirty", False: "clean", None: "status unknown"}[self.dirty]
        if self.ahead is None:
            ahead = "ahead unknown"
        elif self.ahead:
            ahead = f"{self.ahead} commit(s) ahead of main"
        else:
            ahead = "not ahead of main"
        return f"{self.path} ({dirty}, {ahead})"


def _ahead(path: Path) -> int | None:
    for base in ("main", "master"):
        if git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}") is not None:
            count = git(path, "rev-list", "--count", f"{base}..HEAD")
            return int(count) if count and count.isdigit() else None
    return None


def _registered(root: Path) -> set[Path]:
    """The worktrees the repo at `root` itself lists (`git worktree list`)."""
    listing = git(root, "worktree", "list", "--porcelain") or ""
    prefix = "worktree "
    return {
        Path(line.removeprefix(prefix)).resolve()
        for line in listing.splitlines()
        if line.startswith(prefix)
    }


registered = _registered  # the public name, for `start_undo`


def leftovers(cwds: set[str], live: set[str]) -> list[Leftover]:
    """Worktrees under `.claude/worktrees/` of the repos `cwds` touch, with no live session in them.

    `cwds` are the folders every known session ran in; `live` those of the live ones. Only those
    repos are looked at, so nothing is scanned that no session ever used.
    """
    roots: set[Path] = set()
    for cwd in cwds:
        if not cwd:
            continue
        path = Path(cwd)
        root = claude_worktree_root(path)
        if root is None and path.is_dir():
            # A session in a subfolder or a linked checkout: that checkout's top and the main one.
            roots.update(r for r in (checkout_root(path), main_root(path)) if r)
        roots.add(root or path)
    live_paths = [Path(c).resolve() for c in live if c]
    found: list[Leftover] = []
    for root in sorted(roots):
        folder = root.joinpath(*WORKTREES)
        if not folder.is_dir():
            continue
        registered = _registered(root)
        for path in sorted(p for p in folder.iterdir() if p.is_dir()):
            here = path.resolve()
            if here not in registered:  # only git's own worktrees: never run git in a stray repo
                continue
            if any(cwd == here or here in cwd.parents for cwd in live_paths):
                continue
            status = git(path, "-c", "core.fsmonitor=false", "status", "--porcelain")
            found.append(Leftover(path, None if status is None else bool(status), _ahead(path)))
    return found
