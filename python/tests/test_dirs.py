"""`cc new DIR` resolution: paths, names under code_dir, clones, and the refusals."""

import stat
from pathlib import Path

import pytest

from agent_sessions import dirs
from agent_sessions.errors import CcError

FAKE_CLONER = """#!/bin/sh
# A fake `git` / `gh`: records argv, creates the destination (the last argument), exits as told.
printf '%s\\n' "$*" >> "$CCS_FAKE_CLONE_LOG"
if [ -n "$CCS_FAKE_CLONE_SLEEP" ]; then sleep "$CCS_FAKE_CLONE_SLEEP"; fi
if [ -n "$CCS_FAKE_CLONE_RC" ]; then echo "fatal: nope" >&2; exit "$CCS_FAKE_CLONE_RC"; fi
for last; do :; done
mkdir -p "$last"
"""


@pytest.fixture
def cloners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake `git` and `gh` first on PATH; their log is returned."""
    bin_dir = tmp_path / "clone-bin"
    bin_dir.mkdir()
    for tool in ("git", "gh"):
        exe = bin_dir / tool
        exe.write_text(FAKE_CLONER)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "clone.log"
    monkeypatch.setenv("CCS_FAKE_CLONE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return log


def test_existing_path_as_given(tmp_path: Path) -> None:
    assert dirs.resolve_dir(str(tmp_path), tmp_path / "code", create=False) == (
        tmp_path.resolve(),
        [],
    )


def test_bare_name_under_code_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code = tmp_path / "code"
    (code / "demo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    assert dirs.resolve_dir("demo", code, create=False)[0] == (code / "demo").resolve()
    (tmp_path / "demo").mkdir()  # a `demo` here wins over the one under code_dir
    assert dirs.resolve_dir("demo", code, create=False)[0] == (tmp_path / "demo").resolve()


def test_missing_dir_needs_create(tmp_path: Path) -> None:
    target = tmp_path / "new" / "deep"
    with pytest.raises(CcError, match="does not exist"):
        dirs.resolve_dir(str(target), tmp_path, create=False)
    assert not target.exists()
    path, notes = dirs.resolve_dir(str(target), tmp_path, create=True)
    assert path == target.resolve()
    assert notes == [f"created directory: {target.resolve()}"]


def test_dash_first_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CcError, match="starts with '-'"):
        dirs.resolve_dir("--help", tmp_path, create=False)


def test_owner_repo_clones_with_gh(tmp_path: Path, cloners: Path) -> None:
    code = tmp_path / "code"
    code.mkdir()
    path, notes = dirs.resolve_dir("owner/repo", code, create=False)
    assert path == code / "repo"
    assert notes == [f"cloned owner/repo -> {code / 'repo'}"]
    assert cloners.read_text().splitlines() == [f"repo clone owner/repo {code / 'repo'}"]


def test_url_clones_with_git_and_existing_clone_is_reused(tmp_path: Path, cloners: Path) -> None:
    code = tmp_path / "code"
    code.mkdir()
    url = "https://example.invalid/owner/repo.git"
    path, notes = dirs.resolve_dir(url, code, create=False)
    assert path == code / "repo"
    assert notes[0].startswith("cloned")
    assert cloners.read_text().splitlines() == [f"clone -- {url} {code / 'repo'}"]
    assert dirs.resolve_dir(url, code, create=False) == (
        code / "repo",
        [f"using existing clone: {code / 'repo'}"],
    )
    assert (
        dirs.resolve_dir("ssh://example.invalid/owner/repo", code, create=False)[0] == code / "repo"
    )


def test_clone_failure_is_reported(
    tmp_path: Path, cloners: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del cloners
    monkeypatch.setenv("CCS_FAKE_CLONE_RC", "128")
    with pytest.raises(CcError, match=r"(?s)clone failed \(128\).*nope"):
        dirs.resolve_dir("owner/repo", tmp_path, create=False)


def test_clone_timeout_is_reported(
    tmp_path: Path, cloners: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del cloners
    monkeypatch.setenv("CCS_FAKE_CLONE_SLEEP", "5")
    monkeypatch.setattr(dirs, "CLONE_TIMEOUT", 0.2)
    with pytest.raises(CcError, match=r"did not finish in 0\.2 s"):
        dirs.resolve_dir("owner/repo", tmp_path, create=False)


def test_missing_clone_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(CcError, match="needs `gh`"):
        dirs.resolve_dir("owner/repo", tmp_path, create=False)


def test_unusable_repo_name(tmp_path: Path) -> None:
    with pytest.raises(CcError, match="can't derive a repo name"):
        dirs.resolve_dir("https://example.invalid/.git", tmp_path, create=False)
