"""Create a crew worktree at a specified base without Claude choosing the base."""

from dataclasses import dataclass
from pathlib import Path

from agent_sessions import worktrees
from agent_sessions.errors import CcError


@dataclass(frozen=True)
class Workspace:
    path: Path
    branch: str
    notes: tuple[str, ...] = ()


def create(parent: Path, name: str, base_ref: str) -> Workspace:
    """Create a linked worktree; a failed fetch is reported as a note."""
    root = worktrees.main_root(parent)
    if root is None:
        msg = f"{parent} is not in a git repository; choose a repository or another workspace"
        raise CcError(msg)
    safe = worktrees.safe_name(name)
    branch = f"crew/{safe}"
    path = root / ".claude" / "worktrees" / f"crew-{safe}"
    notes: list[str] = []
    if worktrees.git(root, "fetch", "--quiet", "origin") is None:
        notes.append("fetch origin failed or timed out; using local refs")
    base = base_ref
    if base == "upstream-default":
        base = next(
            (
                ref
                for ref in ("origin/HEAD", "origin/main", "HEAD")
                if worktrees.git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
                is not None
            ),
            "HEAD",
        )
    if (
        base.startswith("-")
        or worktrees.git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") is None
    ):
        msg = f"base ref {base!r} is not a commit; choose a valid branch or commit"
        raise CcError(msg)
    if worktrees.git(root, "worktree", "add", "-b", branch, str(path), base) is None:
        msg = f"cannot create {path} on {branch}; choose another name and valid base"
        raise CcError(msg)
    return Workspace(path, branch, tuple(notes))
