"""`adopt`, the drain and `resume` check workspace trust BEFORE they stop or start anything.

Found live on the legacy drain: `adopt` stopped a session, then `claude --bg --resume` refused the
folder ("Workspace not trusted") and the conversation was left stopped. Now an unapproved folder is
refused with the process still running, and an approved folder Claude has not trusted yet is
granted first, then adopted or resumed.
"""

import json
import signal
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from agent_sessions import core
from agent_sessions.config import TrustConfig, parse_config
from agent_sessions.errors import UntrustedError
from tests.conftest import FIXTURES, FakeClaude
from tests.test_core_new import CONNECTED, FAST, ID, SID
from tests.test_core_new import record as bg_record
from tests.test_core_resume_adopt import BG_LINE, arm_adopt, victim

__all__ = ["victim"]  # the fixture, re-exported so pytest finds it here


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


def approve_in_file(ctx: core.Context, folder: Path) -> None:
    """List `folder` in trusted-dirs (approved), without telling Claude (not granted)."""
    ctx.paths.trusted_dirs.parent.mkdir(parents=True, exist_ok=True)
    ctx.paths.trusted_dirs.write_text(f"{folder.resolve()}\n", encoding="utf-8")


def granted(ctx: core.Context, folder: Path) -> bool:
    if not ctx.paths.claude_json.exists():
        return False
    projects = json.loads(ctx.paths.claude_json.read_text()).get("projects", {})
    return bool(projects.get(str(folder.resolve()), {}).get("hasTrustDialogAccepted"))


def bg_calls(fake: FakeClaude) -> list[list[str]]:
    return [argv for argv in fake.argvs() if argv[0] == "--bg"]


# --- adopt ----------------------------------------------------------------------------------------


def test_adopt_of_an_untrusted_folder_leaves_the_process_running(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    target = core.resolve_adoptable("ext", ctx.read())
    with pytest.raises(UntrustedError, match="isn't a trusted folder"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    assert victim.poll() is None  # never signalled
    assert bg_calls(fake_claude) == []
    assert not granted(ctx, work)


def test_adopt_ignores_request_trust_which_defaults_on_for_new(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    target = core.resolve_adoptable("ext", ctx.read())
    with pytest.raises(UntrustedError):
        core.adopt_session(ctx, target, core.NewRequest(detach=True, trust=True), pacing=FAST)
    assert victim.poll() is None


def test_adopt_of_an_approved_folder_grants_trust_then_stops_and_resumes(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    approve_in_file(ctx, work)
    assert not granted(ctx, work)
    target = core.resolve_adoptable("ext", ctx.read())
    result = core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)
    assert granted(ctx, work)
    assert victim.wait(timeout=5) == -signal.SIGTERM
    assert result.notes[0] == f"trusted {work.resolve()} for Claude Code"
    assert result.notes[1].startswith(f"stopped pid {victim.pid}")
    assert bg_calls(fake_claude)[0][:3] == [
        "--bg",
        "--resume",
        "00000000-0000-4000-8000-000000000201",
    ]


def test_adopt_with_trust_approves_grants_and_adopts(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    target = core.resolve_adoptable("ext", ctx.read())
    result = core.adopt_session(ctx, target, core.NewRequest(detach=True), trust=True, pacing=FAST)
    assert str(work.resolve()) in ctx.paths.trusted_dirs.read_text()
    assert granted(ctx, work)
    assert victim.wait(timeout=5) == -signal.SIGTERM
    assert result.notes[0].startswith(f"approved {work.resolve()} in ")


# --- the drain ------------------------------------------------------------------------------------


def test_drain_records_an_untrusted_folder_as_pending_and_retry_takes_it(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    manifest = work.parent / "drain.json"
    [entry] = core.drain_legacy(ctx, manifest, pacing=FAST)
    assert str(entry["result"]).startswith("pending: ")
    assert "isn't a trusted folder" in str(entry["result"])
    assert json.loads(manifest.read_text())[0]["result"] == entry["result"]
    assert victim.poll() is None
    assert bg_calls(fake_claude) == []
    # Approved since: --retry grants it and adopts.
    approve_in_file(ctx, work)
    [again] = core.drain_legacy(ctx, manifest, retry=True, pacing=FAST)
    assert str(again["result"]).startswith(f"adopted {ID}")
    assert granted(ctx, work)
    assert victim.wait(timeout=5) == -signal.SIGTERM


def test_drain_with_trust_approves_and_adopts(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, victim: subprocess.Popen[bytes]
) -> None:
    arm_adopt(fake_claude, victim.pid, work)
    [entry] = core.drain_legacy(ctx, work.parent / "drain.json", trust=True, pacing=FAST)
    assert str(entry["result"]).startswith(f"adopted {ID}")
    assert victim.wait(timeout=5) == -signal.SIGTERM


# --- resume ---------------------------------------------------------------------------------------


def arm_resume(fake: FakeClaude, work: Path) -> None:
    stopped = bg_record("t1", state="stopped", pid=None, status=None, cwd=str(work))
    fake.agents([])
    fake.agents([stopped], include_all=True, before_start=True)
    fake.agents([bg_record("t1", cwd=str(work))], include_all=True)
    fake.set("bg", stdout=BG_LINE, debug_lines=CONNECTED)
    fake.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())


def test_resume_of_an_untrusted_folder_is_refused_before_claude_runs(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm_resume(fake_claude, work)
    with pytest.raises(UntrustedError, match="isn't a trusted folder"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert bg_calls(fake_claude) == []


def test_resume_of_an_approved_folder_grants_trust_then_resumes(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm_resume(fake_claude, work)
    approve_in_file(ctx, work)
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert granted(ctx, work)
    assert result.notes[0] == f"trusted {work.resolve()} for Claude Code"
    assert bg_calls(fake_claude) == [["--bg", "--resume", SID]]


def test_resume_with_trust_approves_and_resumes(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm_resume(fake_claude, work)
    core.resume_session(ctx, "t1", detach=True, trust=True, pacing=FAST)
    assert str(work.resolve()) in ctx.paths.trusted_dirs.read_text()
    assert granted(ctx, work)


def test_resume_with_trust_auto_grants_an_unlisted_folder(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm_resume(fake_claude, work)
    auto = replace(ctx, config=replace(ctx.config, trust=TrustConfig(auto=True)))
    result = core.resume_session(auto, "t1", detach=True, pacing=FAST)
    assert result.notes[0] == f"trusted {work.resolve()} for Claude Code (auto)"
    assert granted(ctx, work)
    assert not ctx.paths.trusted_dirs.exists()
    assert bg_calls(fake_claude) == [["--bg", "--resume", SID]]


def test_trust_config_parses_and_defaults_off() -> None:
    assert parse_config("").trust == TrustConfig(auto=False)
    assert parse_config("[trust]\nauto = true\n").trust == TrustConfig(auto=True)
