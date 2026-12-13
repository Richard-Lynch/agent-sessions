"""Workspace trust: the approvals file, `~/.claude.json`, and the check `cc new` runs first."""

import json
import subprocess
from pathlib import Path

import pytest

from agent_sessions import worktrees
from agent_sessions.claude import trust
from agent_sessions.config import Config, Paths
from agent_sessions.errors import CcError


@pytest.fixture
def paths(home: Path) -> Paths:
    return Paths.build(home, Config())


def git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, timeout=30)  # ruff: ignore[start-process-with-partial-path] the test's own git
    return path


def test_trust_key_is_the_repo_root_or_the_folder(tmp_path: Path) -> None:
    repo = git_init(tmp_path / "repo")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    assert trust.trust_key(sub) == repo.resolve()
    assert trust.is_repo(sub)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert trust.trust_key(plain) == plain.resolve()
    assert not trust.is_repo(plain)


def test_git_absent_means_not_a_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise OSError

    monkeypatch.setattr(worktrees.subprocess, "run", boom)
    assert trust.trust_key(tmp_path) == tmp_path.resolve()
    assert not trust.is_repo(tmp_path)


def test_approved_patterns_expand_and_skip_comments(paths: Paths) -> None:
    paths.trusted_dirs.parent.mkdir(parents=True)
    paths.trusted_dirs.write_text("# header\n~/code/*   # every repo\n\n/srv/x/\n~\n")
    assert trust.approved_patterns(paths) == [
        str(paths.home / "code" / "*"),
        "/srv/x",
        str(paths.home),
    ]
    assert trust.is_approved(paths.home / "code" / "demo", paths)
    assert not trust.is_approved(paths.home / "code" / "demo" / "vendor", paths)
    assert trust.is_approved(Path("/srv/x"), paths)
    assert not trust.is_approved(Path("/srv/y"), paths)


def test_approve_writes_a_header_once_and_is_idempotent(paths: Paths) -> None:
    key = paths.home / "code" / "demo"
    assert trust.approve(key, paths)
    assert not trust.approve(key, paths)
    assert trust.approve(paths.home / "code" / "other", paths)
    lines = paths.trusted_dirs.read_text().splitlines()
    assert lines[0].startswith("# Folders cc may trust")
    assert len(lines) == 3
    assert lines[1].startswith(str(key))


def test_is_trusted_reads_claude_json(paths: Paths) -> None:
    repo = paths.home / "code" / "demo"
    paths.claude_json.write_text(
        json.dumps(
            {
                "projects": {
                    str(repo): {"hasTrustDialogAccepted": True},
                    str(repo / "no"): {"hasTrustDialogAccepted": False},
                    str(paths.home / "plain"): {"hasTrustDialogAccepted": True},
                }
            }
        )
    )
    assert trust.is_trusted(repo, paths)
    # claude writes `false` for a folder it opened through a trusted parent: the parent decides.
    assert trust.is_trusted(repo / "no", paths, in_repo=False)
    assert not trust.is_trusted(repo / "no", paths)  # a repo needs its own true
    assert trust.is_trusted(paths.home / "plain" / "deep", paths, in_repo=False)  # inherits
    assert not trust.is_trusted(
        paths.home / "plain" / "deep", paths, in_repo=True
    )  # a repo needs its own
    assert not trust.is_trusted(paths.home / "elsewhere", paths, in_repo=False)


def test_is_trusted_with_no_or_odd_file(paths: Paths) -> None:
    assert not trust.is_trusted(paths.home, paths)
    paths.claude_json.write_text("[]")
    assert not trust.is_trusted(paths.home, paths)
    paths.claude_json.write_text('{"projects": 3}')
    assert not trust.is_trusted(paths.home, paths)


def test_grant_preserves_everything_else(paths: Paths) -> None:
    paths.claude_json.write_text(
        json.dumps({"theme": "dark", "projects": {"/x": {"allowedTools": []}}})
    )
    paths.claude_json.chmod(0o600)
    trust.grant(Path("/x"), paths)
    data = json.loads(paths.claude_json.read_text())
    assert data["theme"] == "dark"
    assert data["projects"]["/x"] == {"allowedTools": [], "hasTrustDialogAccepted": True}
    assert paths.claude_json.stat().st_mode & 0o777 == 0o600


def test_grant_creates_the_file_when_missing(paths: Paths) -> None:
    trust.grant(Path("/y"), paths)
    assert trust.is_trusted(Path("/y"), paths)


@pytest.mark.parametrize(
    "text",
    ["[]", '{"projects": []}', '{"projects": {"/z": 4}}'],
)
def test_grant_refuses_to_rewrite_a_file_it_does_not_understand(paths: Paths, text: str) -> None:
    paths.claude_json.write_text(text)
    with pytest.raises(CcError, match="not touching it"):
        trust.grant(Path("/z"), paths)
    assert paths.claude_json.read_text() == text


def test_grant_gives_up_after_its_attempts(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trust, "is_trusted", lambda *a, **k: False)
    with pytest.raises(CcError, match="concurrent writes"):
        trust.grant(Path("/w"), paths, attempts=2)


def test_ensure_trusted_paths(paths: Paths, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    key = work.resolve()
    with pytest.raises(CcError, match="isn't a trusted folder"):
        trust.ensure_trusted(work, paths, approve_now=False)
    assert not paths.claude_json.exists()
    note = trust.ensure_trusted(work, paths, approve_now=True)
    assert note is not None
    assert f"approved {key}" in note
    assert f"trusted {key}" in note
    assert trust.is_trusted(key, paths)
    assert trust.ensure_trusted(work, paths, approve_now=False) is None  # already trusted


def test_ensure_trusted_when_approved_but_not_yet_granted(paths: Paths, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    trust.approve(work.resolve(), paths)
    note = trust.ensure_trusted(work, paths, approve_now=False)
    assert note == f"trusted {work.resolve()} for Claude Code"


def test_double_star_approves_any_depth(paths: Paths) -> None:
    paths.trusted_dirs.parent.mkdir(parents=True)
    paths.trusted_dirs.write_text("~/code/**\n/srv/**/app\n")
    code = paths.home / "code"
    assert trust.is_approved(code, paths)
    assert trust.is_approved(code / "x", paths)
    assert trust.is_approved(code / "x" / ".claude" / "worktrees" / "y", paths)
    assert not trust.is_approved(paths.home / "codex", paths)
    assert trust.is_approved(Path("/srv/app"), paths)
    assert trust.is_approved(Path("/srv/a/b/app"), paths)
    assert not trust.is_approved(Path("/srv/a/b/app/c"), paths)
    paths.trusted_dirs.write_text("/**\n")
    assert trust.is_approved(Path("/anything/at/all"), paths)


def test_ensure_trusted_auto_grants_without_approving(paths: Paths, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    key = work.resolve()
    note = trust.ensure_trusted(work, paths, approve_now=False, auto=True)
    assert note == f"trusted {key} for Claude Code (auto)"
    assert trust.is_trusted(key, paths)
    assert not paths.trusted_dirs.exists()  # auto needs no entry
    assert trust.ensure_trusted(work, paths, approve_now=False, auto=True) is None


def test_repeated_double_star_stays_fast(paths: Paths) -> None:
    paths.trusted_dirs.parent.mkdir(parents=True)
    paths.trusted_dirs.write_text("/**/**/**/**/**/**/**/**/**/**/**/**/zz\n")
    deep = Path("/", *(f"d{i}" for i in range(40)))
    assert not trust.is_approved(deep, paths)  # exponential without collapsing the run
    assert trust.is_approved(deep / "zz", paths)
