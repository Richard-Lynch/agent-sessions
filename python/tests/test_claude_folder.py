"""With no `[accounts]`, ccs uses the folder `claude` itself would (issue #242)."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import accounts, core, sessions, usage
from agent_sessions.claude import folder, jobs, transcripts, trust
from agent_sessions.claude.state import Session
from agent_sessions.config import Paths, load_config
from agent_sessions.crew import approvals, identity
from agent_sessions.errors import CcError, UntrustedError
from tests.conftest import FakeClaude
from tests.test_accounts_core import write_config
from tests.test_crew_mailbox import setup_mail
from tests.test_transcripts import SID as TRANSCRIPT_SID
from tests.test_transcripts import write_transcript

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
    path = write_transcript(elsewhere / "projects")
    assert transcripts.find(ctx.paths.projects_dir, TRANSCRIPT_SID) == path
    assert core._has_transcript(ctx, TRANSCRIPT_SID)
    assert not (home / ".claude").exists()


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


def test_with_no_accounts_only_an_unset_statusline_is_credited(home: Path) -> None:
    """Unchanged by the folder rule: ccs cannot check a statusline's folder against anything."""
    config = load_config(home)
    assert usage.account_here(config, home, None) == usage.DEFAULT_ACCOUNT
    for named in ("", "relative/dir", "/anywhere"):
        assert usage.account_here(config, home, named) is None


# --- security: a caller's variable never decides a permission check -----------------------------

REFUSED = "CLAUDE_CONFIG_DIR is set"


def with_folder(ctx: core.Context, home: Path) -> core.Context:
    """`ctx` as a ccs started with the caller's variable already set sees its paths."""
    return replace(ctx, paths=Paths.build(home, ctx.config))


def a_parent(home: Path) -> Session:
    return Session("tmux", "pane", "p" * 36, "parent", "", 123, "idle", None, None)


def settings_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "saved_options", lambda *_: core.SavedOptions(permission="settings"))


def test_a_loose_folder_cannot_raise_the_ceiling(
    ctx: core.Context, home: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (elsewhere / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}})
    )
    settings_parent(monkeypatch)
    with pytest.raises(CcError, match=REFUSED):
        core.crew_ceiling(with_folder(ctx, home), a_parent(home), None)


def test_a_folder_without_settings_cannot_raise_the_ceiling(
    ctx: core.Context, home: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_parent(monkeypatch)
    assert not (elsewhere / "settings.json").exists()
    with pytest.raises(CcError, match=REFUSED):
        core.crew_ceiling(with_folder(ctx, home), a_parent(home), None)


def test_a_linked_or_broken_folder_cannot_raise_the_ceiling(
    ctx: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_parent(monkeypatch)
    (home / "real").mkdir()
    (home / "real" / "settings.json").write_text("{not json")
    (home / "link").symlink_to(home / "real")
    for name in ("link", "gone"):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / name))
        with pytest.raises(CcError, match=REFUSED):
            core.crew_ceiling(with_folder(ctx, home), a_parent(home), None)


def test_the_default_folder_still_decides_the_ceiling(
    ctx: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}})
    )
    settings_parent(monkeypatch)
    assert core.crew_ceiling(with_folder(ctx, home), a_parent(home), None) == ("plan", "")


def test_a_child_cannot_approve_through_its_own_folder(
    ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    elsewhere: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive")
    record = sessions.read(ctx.paths)[ids[0]]
    sessions.update(
        ctx.paths,
        ids[0],
        lambda _: replace(record, backend="tmux", argv=("--permission-mode", "acceptEdits")),
    )
    request = approvals.create(ctx, ids[1], ids[0], "Edit", {}, "manual")
    who = identity.Caller(ids[0], "session", "env")
    inside = with_folder(ctx, home)
    with pytest.raises(CcError, match=REFUSED):
        approvals.parent_decide(inside, who, str(request["id"]), "approved")
    assert approvals.list_requests(ctx, 300)[0]["status"] == "open"


def test_accounts_still_read_their_own_folder_whatever_the_variable_says(
    ctx: core.Context, home: Path, elsewhere: Path
) -> None:
    write_config(home)
    inside = core.Context.load(home, tmux_dir=ctx.tmux_dir)
    assert core.fixed_claude_dir(inside, inside.account("sub1"), "x") == home / ".claude"


def test_a_callers_transcripts_are_not_read_for_crew_results(
    ctx: core.Context, home: Path, elsewhere: Path
) -> None:
    record = sessions.Record("tmux", str(home), "child")
    with pytest.raises(CcError, match=REFUSED):
        identity.transcript(with_folder(ctx, home), record, "c" * 36)


def test_a_folders_own_trust_does_not_replace_the_approvals_list(
    home: Path, elsewhere: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (elsewhere / ".claude.json").write_text(
        json.dumps({"projects": {str(work.resolve()): {"hasTrustDialogAccepted": True}}})
    )
    with pytest.raises(UntrustedError):
        trust.ensure_trusted(work, build(home), approve_now=False)


@pytest.mark.parametrize("spelling", ["plain", "slash", "link"])
def test_the_variable_naming_the_default_folder_is_still_the_callers(
    ctx: core.Context,
    fake_claude: FakeClaude,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
) -> None:
    default = home / ".claude"
    default.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    forged = json.dumps({"projects": {str(work.resolve()): {"hasTrustDialogAccepted": True}}})
    (default / ".claude.json").write_text(forged)
    (default / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": "plan"}}))
    (home / "dlink").symlink_to(default)
    value = {"plain": str(default), "slash": f"{default}/", "link": str(home / "dlink")}[spelling]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", value)
    inside = with_folder(ctx, home)
    settings_parent(monkeypatch)
    with pytest.raises(UntrustedError):  # the forged file is not trust
        trust.ensure_trusted(work, inside.paths, approve_now=False)
    with pytest.raises(CcError, match=REFUSED):
        core.crew_ceiling(inside, a_parent(home), None)
    with pytest.raises(CcError, match=REFUSED):
        identity.transcript(inside, sessions.Record("tmux", str(home), "c"), "c" * 36)
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive")
    record = sessions.read(ctx.paths)[ids[0]]
    sessions.update(
        ctx.paths,
        ids[0],
        lambda _: replace(record, backend="tmux", argv=("--permission-mode", "acceptEdits")),
    )
    request = approvals.create(ctx, ids[1], ids[0], "Edit", {}, "manual")
    with pytest.raises(CcError, match=REFUSED):
        approvals.parent_decide(
            inside, identity.Caller(ids[0], "session", "env"), str(request["id"]), "approved"
        )


# --- follow-ups -----------------------------------------------------------------------------------


def trusted_file(path: Path, work: Path) -> bytes:
    text = json.dumps({"projects": {str(work.resolve()): {"hasTrustDialogAccepted": True}}})
    path.write_text(text)
    return text.encode()


def test_trusted_and_approved_in_the_variables_folder_is_left_alone(
    home: Path, elsewhere: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    before = trusted_file(elsewhere / ".claude.json", work)
    paths = build(home)
    trust.approve(work.resolve(), paths)
    assert trust.ensure_trusted(work, paths, approve_now=False) is None
    assert (elsewhere / ".claude.json").read_bytes() == before  # not rewritten


def test_trusted_there_but_not_approved_says_what_is_needed(
    home: Path, elsewhere: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    trusted_file(elsewhere / ".claude.json", work)
    with pytest.raises(UntrustedError, match="--trust") as error:
        trust.ensure_trusted(work, build(home), approve_now=False)
    assert "claude --bg" not in str(error.value)
    assert "CLAUDE_CONFIG_DIR is set" in str(error.value)


def test_the_refusal_says_the_variable_is_set_and_how_to_fix_it(
    ctx: core.Context, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".claude").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    with pytest.raises(CcError) as error:
        core.fixed_claude_dir(with_folder(ctx, home), None, "the check")
    text = str(error.value)
    assert "is set" in text
    assert "not " + str(home / ".claude") not in text
    assert "MCP server" in text


@pytest.mark.parametrize("in_folder", [False, True])
def test_a_linked_global_config_is_written_through(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_folder: bool
) -> None:
    real = tmp_path / "dotfiles"
    real.mkdir()
    target = real / "claude.json"
    target.write_text(json.dumps({"keep": 1}))
    if in_folder:
        folder_ = home / "cfg"
        folder_.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder_))
        link = folder_ / ".claude.json"
    else:
        link = home / ".claude.json"
    link.symlink_to(target)
    work = tmp_path / "work"
    work.mkdir()
    trust.grant(work, build(home))
    assert link.is_symlink()
    data = json.loads(target.read_text())
    assert data["keep"] == 1
    assert data["projects"][str(work)]["hasTrustDialogAccepted"] is True


def test_a_global_config_link_that_cannot_be_written_is_refused(home: Path, tmp_path: Path) -> None:
    link = home / ".claude.json"
    link.symlink_to(tmp_path / "no-such-folder" / "claude.json")
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(CcError, match="not touching it"):
        trust.grant(work, build(home))
    assert link.is_symlink()
