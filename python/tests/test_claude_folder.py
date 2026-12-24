"""With no `[accounts]`, ccs uses the folder `claude` itself would (issue #242)."""

import json
from pathlib import Path

import pytest

from agent_sessions import accounts, core, usage
from agent_sessions.claude import folder, jobs, trust
from agent_sessions.config import Paths, load_config
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude
from tests.test_accounts_core import write_config

ELSEWHERE = "elsewhere"
JOB = "0a0a0a0a"


@pytest.fixture
def elsewhere(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Claude folder that is not `~/.claude`, named by the caller's environment."""
    path = home / ELSEWHERE
    path.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(path))
    return path


def build(home: Path) -> Paths:
    return Paths.build(home, load_config(home))


def test_resolve_cases(home: Path) -> None:
    default = home / ".claude"
    assert folder.resolve(home, {}).path == default
    assert not folder.resolve(home, {}).from_env
    found = folder.resolve(home, {"CLAUDE_CONFIG_DIR": f"{home}/x/"})
    assert (found.path, found.from_env) == (home / "x", True)  # a trailing slash is the same folder
    for odd in ("", "  ", "relative/dir", "~/x", "."):
        found = folder.resolve(home, {"CLAUDE_CONFIG_DIR": odd})
        assert (found.path, found.from_env, found.ignored) == (default, False, True), odd


def test_paths_follow_the_variable_with_no_accounts(home: Path, elsewhere: Path) -> None:
    paths = build(home)
    assert paths.projects_dir == elsewhere / "projects"
    assert paths.claude_folder == elsewhere
    assert paths.claude_json == elsewhere / ".claude.json"


def test_global_config_prefers_dot_config_json(home: Path, elsewhere: Path) -> None:
    (elsewhere / ".config.json").write_text("{}")
    assert build(home).claude_json == elsewhere / ".config.json"


def test_unset_is_unchanged(home: Path) -> None:
    paths = build(home)
    assert paths.projects_dir == home / ".claude" / "projects"
    assert paths.claude_json == home / ".claude.json"
    found = accounts.claude_paths(load_config(home), None, home)
    assert (found.dir, found.global_config) == (home / ".claude", home / ".claude.json")


def test_accounts_ignore_the_callers_variable(
    home: Path, elsewhere: Path, fake_claude: FakeClaude
) -> None:
    write_config(home)
    config = load_config(home)
    paths = Paths.build(home, config)
    assert (paths.projects_dir, paths.claude_json) == (
        home / ".claude" / "projects",
        home / ".claude.json",
    )
    for account in config.accounts.accounts if config.accounts else ():
        found = accounts.claude_paths(config, account, home)
        assert found.dir != elsewhere
        assert elsewhere not in found.projects.parents
        env = accounts.account_env(config, account, home)
        assert env.get("CLAUDE_CONFIG_DIR") != str(elsewhere)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    assert ctx.paths.claude_folder == home / ".claude"
    assert core._account_dir(ctx, ctx.account("sub1")) == home / ".claude"


def test_jobs_and_phone_link_folder_follow_the_variable(
    home: Path, elsewhere: Path, fake_claude: FakeClaude
) -> None:
    folder_ = elsewhere / "jobs" / JOB
    folder_.mkdir(parents=True)
    (folder_ / "state.json").write_text(json.dumps({"state": "idle"}))
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    read = core._jobs_of(ctx, None)
    assert JOB in read.jobs
    assert jobs.read_jobs(home).status == "not present"  # ~/.claude has none
    assert core._account_dir(ctx, None) == elsewhere


def test_transcripts_are_read_from_the_folder(
    home: Path, elsewhere: Path, fake_claude: FakeClaude
) -> None:
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    assert ctx.paths.projects_dir == elsewhere / "projects"
    assert accounts.claude_paths(ctx.config, None, home).projects == elsewhere / "projects"


def test_trust_is_written_to_the_folders_config_only(home: Path, elsewhere: Path) -> None:
    paths = build(home)
    work = home / "work"
    work.mkdir()
    trust.grant(work, paths)
    data = json.loads((elsewhere / ".claude.json").read_text())
    assert data["projects"][str(work)]["hasTrustDialogAccepted"] is True
    assert not (home / ".claude.json").exists()  # never the home folder's file


def test_trust_goes_to_dot_config_json_where_claude_uses_it(home: Path, elsewhere: Path) -> None:
    (elsewhere / ".config.json").write_text("{}")
    work = home / "work"
    work.mkdir()
    trust.grant(work, build(home))
    assert "hasTrustDialogAccepted" in (elsewhere / ".config.json").read_text()
    assert not (elsewhere / ".claude.json").exists()
    assert not (home / ".claude.json").exists()


def test_a_missing_folder_is_read_as_empty_and_never_created(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = home / "not-there"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(missing))
    paths = build(home)
    work = home / "work"
    work.mkdir()
    with pytest.raises(CcError, match="not creating it"):
        trust.grant(work, paths)
    assert not missing.exists()
    assert not (home / ".claude.json").exists()


def test_a_link_is_followed_not_replaced(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = home / "real"
    real.mkdir()
    link = home / "link"
    link.symlink_to(real)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(link))
    work = home / "work"
    work.mkdir()
    trust.grant(work, build(home))
    assert link.is_symlink()
    assert (real / ".claude.json").is_file()


def test_a_relative_value_is_not_used(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "rel/dir")
    assert build(home).claude_folder == home / ".claude"
    assert build(home).claude_json == home / ".claude.json"


def test_doctor_says_which_folder_and_why(
    home: Path, elsewhere: Path, fake_claude: FakeClaude
) -> None:
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    report = core.doctor(ctx)
    text = "\n".join(report.lines)
    assert f"claude folder: {elsewhere} (CLAUDE_CONFIG_DIR is set)" in text
    assert f"claude global config: {elsewhere / '.claude.json'}" in text
    assert "supervisor, hooks and the MCP server read ~/.claude" in text


def test_doctor_with_no_variable_names_the_default(home: Path, fake_claude: FakeClaude) -> None:
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    text = "\n".join(core.doctor(ctx).lines)
    assert f"claude folder: {home / '.claude'} (default; CLAUDE_CONFIG_DIR is not set)" in text
    assert "read ~/.claude when started" not in text


def test_doctor_flags_an_ignored_value(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "rel")
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    report = core.doctor(ctx)
    assert any("is not an absolute path" in problem for problem in report.problems)


def test_a_statusline_under_the_same_folder_is_credited(home: Path, elsewhere: Path) -> None:
    config = load_config(home)
    assert usage.account_here(config, home, str(elsewhere)) == usage.DEFAULT_ACCOUNT
    assert usage.account_here(config, home, None) is None  # another folder: another login
