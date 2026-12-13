"""Crew worktrees use the requested base and tolerate a failed fetch."""

from pathlib import Path

import pytest

from agent_sessions import worktrees
from agent_sessions.crew.workspace import create
from agent_sessions.errors import CcError
from tests.test_worktrees import make_repo, run_git


def test_worktree_default_and_refs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    first = worktrees.git(repo, "rev-parse", "HEAD")
    run_git("-C", str(repo), "branch", "old")
    run_git(
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "second",
    )
    second = worktrees.git(repo, "rev-parse", "HEAD")
    default = create(repo, "default", "upstream-default")
    assert default.notes
    assert worktrees.git(default.path, "rev-parse", "HEAD") == second
    assert worktrees.git(default.path, "branch", "--show-current") == "crew/default"
    assert default.path == repo / ".claude/worktrees/crew-default"
    assert worktrees.git(create(repo, "branch", "old").path, "rev-parse", "HEAD") == first
    assert first is not None
    assert worktrees.git(create(repo, "commit", first).path, "rev-parse", "HEAD") == first
    with pytest.raises(CcError, match="base ref"):
        create(repo, "bad", "missing")


def test_worktree_default_prefers_upstream_over_local_head(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    upstream = worktrees.git(repo, "rev-parse", "HEAD")
    assert upstream is not None
    run_git("-C", str(repo), "update-ref", "refs/remotes/origin/main", upstream)
    run_git("-C", str(repo), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    run_git(
        "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
        "commit", "-q", "--allow-empty", "-m", "local only",
    )  # fmt: skip

    result = create(repo, "upstream", "upstream-default")
    assert result.notes  # No remote exists, so fetch fails without preventing creation.
    assert worktrees.git(result.path, "rev-parse", "HEAD") == upstream

    run_git("-C", str(repo), "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    fallback = create(repo, "origin-main", "upstream-default")
    assert worktrees.git(fallback.path, "rev-parse", "HEAD") == upstream
