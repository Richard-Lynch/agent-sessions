"""A transcript folder ccs may not read is an error, never "no transcript".

Callers of `transcripts.scan`, `transcripts.transcript_path` and `core._has_transcript`: one
unreadable folder is reported where it matters and leaves every other session alone.
"""

import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import core, picker, registry
from agent_sessions.claude import transcripts
from agent_sessions.claude.jobs import JobState
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude, fixture_json
from tests.test_accounts_core import multi
from tests.test_picker import SID as PICKER_SID
from tests.test_picker import conversation_card, put_transcript
from tests.test_tmux_backend import agents, start
from tests.test_transcripts import SID, write_transcript

OTHER = "00000000-0000-4000-8000-0000000000bb"

__all__ = ["agents", "multi"]  # fixtures shared with test_tmux_backend and test_accounts_core

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")


@contextmanager
def unreadable(*folders: Path) -> Generator[None]:
    for folder in folders:
        folder.chmod(0)
    try:
        yield
    finally:
        for folder in folders:
            folder.chmod(0o700)


def test_a_missing_projects_folder_is_empty(tmp_path: Path) -> None:
    projects = tmp_path / "nowhere"
    assert transcripts.scan(projects, tmp_path / "cache.json") == ([], 0, [])
    assert transcripts.find(projects, SID) is None
    assert transcripts.transcript_path(projects, SID, "/x") is None
    assert transcripts.transcript_path(projects, SID, "") is None


def test_an_empty_projects_folder_is_empty(tmp_path: Path) -> None:
    (tmp_path / "projects").mkdir()
    assert transcripts.scan(tmp_path / "projects", tmp_path / "cache.json") == ([], 0, [])
    assert transcripts.find(tmp_path / "projects", SID) is None


def test_scan_reports_a_folder_it_may_not_read_and_still_lists_the_rest(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    healthy = write_transcript(projects)
    sibling = projects / "-aaa-broken"
    sibling.mkdir()
    (sibling / f"{OTHER}.jsonl").write_text("{}\n")
    cache = tmp_path / "cache.json"
    with unreadable(sibling):
        found, _, problems = transcripts.scan(projects, cache)
    assert [t.path for t in found] == [str(healthy)]  # the healthy sibling's history stays
    assert len(problems) == 1
    assert "cannot read transcripts" in problems[0]
    assert transcripts.scan(projects, cache)[2] == []


def test_scan_of_an_unreadable_projects_folder_is_an_error_not_an_empty_list(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    write_transcript(projects)
    with unreadable(projects):
        found, _, problems = transcripts.scan(projects, tmp_path / "cache.json")
    assert found == []
    assert len(problems) == 1


@pytest.mark.parametrize("which", ["projects", "project", "other"])
@pytest.mark.parametrize("cwd", ["/home/user/project", ""])
def test_transcript_path_reports_a_folder_it_may_not_read(
    tmp_path: Path, which: str, cwd: str
) -> None:
    projects = tmp_path / "projects"
    path = write_transcript(projects)
    other = projects / "-aaa-other"  # listed before the project, so searched first
    other.mkdir()
    broken = {"projects": projects, "project": path.parent, "other": other}[which]
    # A folder that holds the transcript is found even if a different one cannot be read.
    findable = which == "other"
    with unreadable(broken):
        if findable:
            assert transcripts.transcript_path(projects, SID, cwd) == path
        else:
            with pytest.raises(SourceUnreadableError, match="cannot read transcripts"):
                transcripts.transcript_path(projects, SID, cwd)
    assert transcripts.transcript_path(projects, SID, cwd) == path


def test_has_transcript_reports_what_it_cannot_read(ctx: core.Context) -> None:
    write_transcript(ctx.paths.projects_dir)
    assert core._has_transcript(ctx, SID)
    assert not core._has_transcript(ctx, "00000000-0000-4000-8000-0000000000bb")
    with (
        unreadable(ctx.paths.projects_dir),
        pytest.raises(SourceUnreadableError, match="cannot read transcripts"),
    ):
        core._has_transcript(ctx, SID)


def test_has_transcript_finds_it_in_a_readable_account_whatever_another_holds(
    ctx: core.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, bad = tmp_path / "good", tmp_path / "bad"
    write_transcript(good)
    (bad / "-x").mkdir(parents=True)
    listers = tuple(
        registry.Lister(name, ctx.claude, folder, tmp_path / f"{name}.json")
        for name, folder in (("bad", bad), ("good", good))
    )
    monkeypatch.setattr(core.Context, "listers", lambda self: listers)
    with unreadable(bad / "-x"):
        assert core._has_transcript(ctx, SID)  # found where it can be read
        with pytest.raises(SourceUnreadableError):
            core._has_transcript(ctx, "00000000-0000-4000-8000-0000000000bb")  # a guess: refused


def test_ls_reports_the_folder_and_still_lists_the_sessions(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    write_transcript(ctx.paths.projects_dir)
    healthy = ctx.read(include_all=True)
    with unreadable(ctx.paths.projects_dir):
        reg = ctx.read(include_all=True)
    assert reg.sources["transcripts"].startswith("cannot read: cannot read transcripts")
    assert reg.unreadable["transcripts"] == reg.sources["transcripts"]  # `ccs ls` exits 2 on it
    assert [s.session_id for s in reg.sessions if s.kind != "transcript"] == [
        s.session_id for s in healthy.sessions if s.kind != "transcript"
    ]  # every live session is still there
    assert core.read_sessions(ctx, include_all=True)  # what the supervisor and crew read


def test_one_unreadable_account_leaves_the_others_transcripts_listed(
    ctx: core.Context, tmp_path: Path
) -> None:
    good, bad = tmp_path / "good", tmp_path / "bad"
    write_transcript(good)
    write_transcript(bad)
    listers = [
        registry.Lister(name, ctx.claude, folder, tmp_path / f"{name}.json")
        for name, folder in (("bad", bad), ("good", good))
    ]
    sources: dict[str, str] = {}
    with unreadable(bad):
        found = [registry._transcripts(lister, set(), sources) for lister in listers]
    assert found[0] == []
    assert [t.session_id for t in found[1]] == [SID]
    assert sources["transcripts [bad]"].startswith("cannot read:")
    assert sources["transcripts [good]"] == "ok"


def test_the_message_times_are_left_out_not_failed(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    write_transcript(ctx.paths.projects_dir, "00000000-0000-4000-8000-00000000000a")
    listers = (registry.Lister("", ctx.claude, ctx.paths.projects_dir, ctx.paths.transcript_cache),)
    sessions = ctx.read().sessions
    with unreadable(ctx.paths.projects_dir):
        assert registry.message_times(listers, sessions) == {}


def test_the_preview_falls_back_to_the_card(ctx: core.Context) -> None:
    put_transcript(ctx.paths.projects_dir)
    shows = picker.CARD_SEP.join([picker.CONVERSATION, "", PICKER_SID])
    card = conversation_card()
    fallback = picker.card_preview(card, PICKER_SID, 50, None)
    with unreadable(ctx.paths.projects_dir):
        assert picker.conversation_preview(ctx, card, shows, rows=30, columns=50) == fallback


def test_a_new_tmux_session_is_not_started_on_a_guess(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:  # `agents` is the fixture from test_tmux_backend
    ctx.paths.projects_dir.mkdir(parents=True)
    with unreadable(ctx.paths.projects_dir), pytest.raises(SourceUnreadableError, match="cannot"):
        start(ctx, agents)
    assert not (fake_claude.tools.root / "tmuxstate.json").exists()


def test_the_drift_health_line_says_what_it_could_not_check(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    session = ctx.read().sessions[0]
    session = replace(session, session_id=SID, name="keep")
    job = JobState(job_id=session.id, state="idle", detail="", session_id=SID, cwd="/x")
    write_transcript(ctx.paths.projects_dir)
    assert "keeps the conversation" in core._drift_fix(ctx, session, job)
    with unreadable(ctx.paths.projects_dir):
        line = core._drift_fix(ctx, session, job)
        with pytest.raises(CcError, match="cannot read transcripts"):
            core._flags_replaceable(ctx, session, job)  # `ccs restart` refuses, naming the folder
    assert line.startswith("cannot tell whether `ccs restart keep`")


def test_a_healthy_sibling_project_is_still_listed_and_resumable(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    write_transcript(ctx.paths.projects_dir)
    broken = ctx.paths.projects_dir / "-aaa-broken"
    broken.mkdir()
    with unreadable(broken):
        reg = ctx.read(include_all=True)
        found = core.resolve_resumable(SID, reg)  # what `ccs resume` does with the listing
    assert found.session_id == SID
    assert [s.session_id for s in reg.sessions if s.kind == "transcript"] == [SID]
    assert reg.sources["transcripts"].startswith("cannot read: cannot read transcripts")


def test_another_accounts_unreadable_folder_does_not_matter_to_this_one(
    multi: core.Context,
) -> None:
    sub1 = core.accounts.get(multi.config, "sub1")
    sub2 = core.accounts.get(multi.config, "sub2")
    broken = multi.lister(sub2).projects_dir / "-x"
    broken.mkdir(parents=True)
    multi.lister(sub1).projects_dir.mkdir(parents=True, exist_ok=True)
    with unreadable(broken):
        assert not core._has_transcript(multi, OTHER, sub1)  # a fresh launch on sub1
        with pytest.raises(SourceUnreadableError):
            core._has_transcript(multi, OTHER, sub2)  # its own folder: refused
        session = multi.read(include_all=True).sessions
        assert session is not None  # listing every account still works


def test_one_sessions_unreadable_lookup_leaves_the_others_their_times(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    healthy = write_transcript(projects)  # SID, in a folder named for its cwd
    broken = projects / "-aaa-broken"
    broken.mkdir()
    lost = "00000000-0000-4000-8000-0000000000cc"  # in no readable folder: its search must read it
    with unreadable(broken):
        found = transcripts.lookup(
            projects, tmp_path / "cache.json", {lost: "", SID: "/home/user/project"}
        )
    assert list(found) == [SID]
    assert found[SID].path == str(healthy)


def test_a_cached_transcript_in_a_folder_made_unreadable_leaves_the_others_their_times(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "cache.json"
    second = "00000000-0000-4000-8000-0000000000dd"
    first_path = write_transcript(projects, SID)
    other = projects / "-other"
    other.mkdir()
    (other / f"{second}.jsonl").write_bytes(first_path.read_bytes())
    wanted = {SID: "/home/user/project", second: "/other"}
    assert set(transcripts.lookup(projects, cache, wanted)) == {SID, second}  # the cache is full
    with unreadable(first_path.parent):  # the first one's folder can no longer be entered
        found = transcripts.lookup(projects, cache, wanted)
    assert list(found) == [second]
