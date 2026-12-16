"""Spawn orchestration and its audit trail."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, sessions
from agent_sessions.claude import jobs
from agent_sessions.claude.state import Session
from agent_sessions.config import Account, Accounts
from agent_sessions.crew import brief, identity, permissions
from agent_sessions.errors import CcError
from tests.test_core_new import SID, arm
from tests.test_worktrees import GIT, make_repo


def test_spawn_waits_for_remote_control_without_the_crew_locks(
    ctx, fake_claude, tmp_path: Path, monkeypatch
):
    """https://github.com/Richard-Lynch/agent-sessions/issues/182"""
    arm(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    free: list[bool] = []

    def wait_for_rc(*_args):
        with (
            keepalive.crew_lifecycle_lock(ctx.paths, wait=0),
            keepalive.creation_lock(ctx.paths, wait=0),
        ):
            free.append(SID in sessions.read(ctx.paths))
        return "RC pending", None, []

    monkeypatch.setattr(core, "_wait_for_rc", wait_for_rc)
    core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest(
            "do work", name="t1", workspace="dir", directory=str(tmp_path), permission="plan"
        ),
    )
    assert free == [True]  # and the child is already recorded


def test_owner_spawn_starts_and_records_brief(ctx, fake_claude, tmp_path: Path, monkeypatch):
    ctx = replace(ctx, config=replace(ctx.config, new=replace(ctx.config.new, permission="plan")))
    arm(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    result = core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest("do work", name="t1", workspace="dir", directory=str(tmp_path)),
    )
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event == {
        "at": event["at"],
        "kind": "spawn",
        "parent": None,
        "child": SID,
        "depth": 1,
        "workspace": "dir",
        "permission": ctx.config.new.permission,
        "ok": True,
    }
    assert result.started.attach is None
    crew = sessions.read(ctx.paths)[SID].crew
    assert crew is not None
    assert crew.origin == "cli"
    assert "GOAL: do work" in Path(str(result.crew["brief_path"])).read_text()
    assert json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())["ok"] is True
    assert "GOAL: do work" in " ".join(fake_claude.argvs()[-1]) or any(
        "GOAL: do work" in " ".join(a) for a in fake_claude.argvs()
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_spawn_settings_layer(ctx, fake_claude, tmp_path, monkeypatch, enabled):
    ctx = replace(
        ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, approval_hook=enabled))
    )
    arm(fake_claude)
    user_settings = ctx.paths.home / ".claude" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    original_settings = {"permissions": {"deny": ["Bash"]}, "env": {"EXAMPLE": "kept"}}
    user_settings.write_text(json.dumps(original_settings))
    monkeypatch.setattr(core, "mint_uuid", lambda: SID)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest("work", workspace="dir", directory=str(tmp_path)),
    )
    args = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    path = ctx.paths.state_dir / "crew" / "settings" / f"{SID}.json"
    assert path.exists() is enabled
    assert ("--settings" in args) is enabled
    if enabled:
        assert path.stat().st_mode & 0o777 == 0o600
        assert args[args.index("--session-id") + 1] == SID
        hook = json.loads(path.read_text())["hooks"]["PermissionRequest"][0]
        merged = {**json.loads(user_settings.read_text()), **json.loads(path.read_text())}
        assert merged["permissions"] == original_settings["permissions"]
        assert merged["env"] == original_settings["env"]
        assert merged["hooks"]["PermissionRequest"] == [hook]
        assert hook["matcher"] == "*"
        assert hook["hooks"][0]["timeout"] == 600


def test_refusal_is_audited(ctx):
    with pytest.raises(CcError, match="requires"):
        core.crew_spawn(
            ctx, identity.Caller(None, "cli", "env"), core.CrewSpawnRequest("task", workspace="dir")
        )
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["kind"] == "spawn"
    assert event["ok"] is False
    assert "requires" in event["error"]


def test_depth_refusal_at_limit(ctx):
    parent = "00000000-0000-4000-8000-000000000001"
    record = sessions.Record(
        "bg",
        "/work",
        "parent",
        crew=sessions.Crew(None, "session", ctx.config.crew.max_depth, False, "now", "task"),
    )
    sessions.update(ctx.paths, parent, lambda _: record)
    with pytest.raises(CcError, match="depth"):
        core.crew_spawn(
            ctx, identity.Caller(parent, "session", "env"), core.CrewSpawnRequest("work")
        )
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event == {
        "at": event["at"],
        "kind": "spawn",
        "parent": parent,
        "child": None,
        "depth": 6,
        "workspace": "parent",
        "permission": None,
        "ok": False,
        "error": "crew depth 6 exceeds max_depth 5; choose a shallower parent",
    }


def test_cli_owner(ctx, fake_claude, tmp_path: Path, monkeypatch):
    arm(fake_claude)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    result = CliRunner().invoke(
        cli.app,
        [
            "crew",
            "spawn",
            "work",
            "--name",
            "t1",
            "--workspace",
            "dir",
            "--dir",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["crew"]["parent"] is None


def test_cli_spawn_session_cannot_escalate(ctx, monkeypatch, tmp_path):
    parent = Session("tmux", "pane", SID, "parent", str(tmp_path), 123, "idle", None, None)
    sessions.update(
        ctx.paths,
        SID,
        lambda _: sessions.Record("tmux", str(tmp_path), "parent", ("--permission-mode", "plan")),
    )
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [parent])
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    result = CliRunner().invoke(cli.app, ["crew", "spawn", "work", "--perm", "danger"])
    assert result.exit_code != 0
    assert "exceeds parent mode plan" in result.output


@pytest.mark.parametrize("flag", ["--settings", "--setting-sources"])
def test_spawn_refuses_alternate_settings(ctx, monkeypatch, tmp_path, flag):
    parent = Session("tmux", "pane", SID, "parent", str(tmp_path), 123, "idle", None, None)
    override = tmp_path / "override.json"
    override.write_text('{"permissions":{"defaultMode":"plan"}}')
    settings = ctx.paths.home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"permissions":{"defaultMode":"bypassPermissions"}}')
    sessions.update(
        ctx.paths,
        SID,
        lambda _: sessions.Record("tmux", str(tmp_path), "parent", (flag, str(override))),
    )
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [parent])
    with pytest.raises(CcError, match="alternate settings"):
        core.crew_spawn(
            ctx,
            identity.Caller(SID, "session", "ppid", parent),
            core.CrewSpawnRequest("work", permission="danger"),
        )


def test_flagless_saved_permission_uses_settings(ctx, monkeypatch, tmp_path):
    session = Session("background", "job", "uuid", "parent", str(tmp_path), 1, None, None, None)

    class Job:
        respawn_flags = ()
        respawn_flags_valid = True

    class Jobs:
        def __init__(self):
            self.jobs = {"job": Job()}

    monkeypatch.setattr(core, "_jobs_of", lambda *_: Jobs())
    settings = tmp_path / "settings.json"
    settings.write_text('{"permissions":{"defaultMode":"plan"}}')
    saved = core.saved_options(ctx, session)
    assert saved.permission == ""
    with pytest.raises(CcError, match="parent mode plan"):
        permissions.ceiling(saved.permission, "manual", settings)


def test_missing_directory_refused_without_launch(ctx, fake_claude, tmp_path):
    with pytest.raises(CcError, match="existing directory"):
        core.crew_spawn(
            ctx,
            identity.Caller(None, "cli", "env"),
            core.CrewSpawnRequest("task", workspace="dir", directory=str(tmp_path / "missing")),
        )
    assert all("--bg" not in args for args in fake_claude.argvs())


def test_corrupt_audit_refused_before_launch(ctx, fake_claude, tmp_path):
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    audit.parent.mkdir(parents=True)
    audit.write_text("broken\n")
    with pytest.raises(CcError, match="audit"):
        core.crew_spawn(
            ctx,
            identity.Caller(None, "cli", "env"),
            core.CrewSpawnRequest("task", workspace="dir", directory=str(tmp_path)),
        )
    assert all("--bg" not in args for args in fake_claude.argvs())


def test_parent_selection_uses_process_and_rejects_ambiguity(ctx, monkeypatch, tmp_path):
    parent = Session("background", "current", SID, "parent", str(tmp_path), 123, None, None, None)
    old = replace(parent, id="old", pid=None)
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: [old, parent])
    caller = identity.Caller(SID, "session", "ppid", parent)
    assert core._crew_parent(ctx, caller)[2] == parent
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: [parent, parent])
    with pytest.raises(CcError, match="uniquely"):
        core._crew_parent(ctx, caller)


def test_parent_conflicting_record_refused(ctx, tmp_path):
    record = sessions.Record("bg", str(tmp_path), "parent", conflict=("a", "b"))
    sessions.update(ctx.paths, SID, lambda _: record)
    with pytest.raises(CcError, match="recorded on"):
        core._crew_parent(ctx, identity.Caller(SID, "session", "env"))


def test_brief_uses_final_allocated_name(ctx, fake_claude, tmp_path, monkeypatch):
    arm(fake_claude, name="worker-2")
    monkeypatch.setattr(core, "_live_names", lambda _: {"worker"})
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    result = core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest("work", name="worker", workspace="dir", directory=str(tmp_path)),
    )
    assert result.started.session.name == "worker-2"
    assert "you are: worker-2" in Path(str(result.crew["brief_path"])).read_text()


def test_brief_failure_after_launch_returns_partial_success(
    ctx, fake_claude, tmp_path, monkeypatch
):
    arm(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )

    def fail(*_args):
        msg = "disk full"
        raise CcError(msg)

    monkeypatch.setattr(brief, "write", fail)
    result = core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest("work", name="t1", workspace="dir", directory=str(tmp_path)),
    )
    assert result.started.session.session_id == SID
    assert "disk full" in str(result.crew["partial_success"])
    assert result.crew["brief_path"] is None


def test_concurrent_spawns_respect_last_child_slot(ctx, tmp_path, monkeypatch):
    parent_id = "00000000-0000-4000-8000-000000000001"
    child_id = "00000000-0000-4000-8000-000000000002"
    parent = Session(
        "background", "parent-job", parent_id, "parent", str(tmp_path), 100, None, None, None
    )
    child = Session(
        "background", "child-job", child_id, "child", str(tmp_path), 101, None, None, None
    )
    listed = [parent]
    ctx = replace(ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, max_children=1)))
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: list(listed))
    monkeypatch.setattr(core, "saved_options", lambda *_args: core.SavedOptions(permission="plan"))

    def start(_ctx, request, **_):
        time.sleep(0.1)
        sessions.update(
            ctx.paths,
            child_id,
            lambda _: sessions.Record("bg", str(tmp_path), "child", crew=request.crew),
        )
        listed.append(child)
        return core.NewResult(child, tmp_path, tmp_path, "started", None, (), None)

    monkeypatch.setattr(core, "new_session_held", start)
    caller = identity.Caller(parent_id, "session", "ppid", parent)

    def spawn():
        try:
            return core.crew_spawn(
                ctx, caller, core.CrewSpawnRequest("work", workspace="dir", directory=str(tmp_path))
            )
        except CcError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(spawn) for _ in range(2)]
        outcomes = [future.result() for future in futures]
    assert sum(isinstance(outcome, core.CrewSpawnResult) for outcome in outcomes) == 1
    assert any(isinstance(outcome, str) and "max_children 1" in outcome for outcome in outcomes)


@pytest.mark.parametrize("listed", [True, False])
def test_a_child_still_starting_takes_a_child_slot(ctx, tmp_path, monkeypatch, listed):
    parent_id = "00000000-0000-4000-8000-000000000001"
    parent = Session("background", "p", parent_id, "p", str(tmp_path), 100, None, None, None)
    now_ms = int(time.time() * 1000)
    child = Session("background", "c", SID, "c", str(tmp_path), None, None, "blocked", now_ms)
    crew = sessions.Crew(parent_id, "session", 1, False, "now", "task")
    since = "" if listed else sessions.now_iso()
    record = sessions.Record("bg", str(tmp_path), "c", crew=crew, starting_since=since)
    sessions.update(ctx.paths, SID, lambda _: record)
    ctx = replace(ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, max_children=1)))
    rows = [parent, child] if listed else [parent]
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: rows)
    caller = identity.Caller(parent_id, "session", "ppid", parent)
    with pytest.raises(CcError, match="max_children 1"):
        core.crew_spawn(ctx, caller, core.CrewSpawnRequest("work"))


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("workspace_kind", ["parent", "worktree"])
def test_session_caller_inherits_account_directory_and_permission(
    ctx, fake_claude, tmp_path, monkeypatch, managed, workspace_kind
):
    (fake_claude.bin_dir / "git").symlink_to(GIT)
    repo = make_repo(tmp_path / "repo")
    account = Account("parent-account", "")
    ctx = replace(ctx, config=replace(ctx.config, accounts=Accounts((account,), account.name)))
    parent_id = "00000000-0000-4000-8000-000000000001"
    parent = Session(
        "background",
        "parent-job",
        parent_id,
        "parent",
        str(repo),
        100,
        None,
        None,
        None,
        account=account.name,
    )
    if managed:
        crew = sessions.Crew(None, "session", ctx.config.crew.max_depth - 1, False, "now", "task")
        sessions.update(
            ctx.paths, parent_id, lambda _: sessions.Record("bg", str(repo), "parent", crew=crew)
        )
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: [parent])
    monkeypatch.setattr(core, "saved_options", lambda *_args: core.SavedOptions(permission="plan"))
    requests = []

    def start(_ctx, request, **_):
        requests.append(request)
        child = replace(parent, session_id=SID, name=request.name)
        return core.NewResult(
            child, Path(request.dir), Path(request.dir), "started", None, (), None
        )

    monkeypatch.setattr(core, "new_session_held", start)
    result = core.crew_spawn(
        ctx,
        identity.Caller(parent_id, "session", "ppid", parent),
        core.CrewSpawnRequest("work", name="worker", workspace=workspace_kind),
    )
    request = requests[0]
    assert request.account == account.name
    assert request.permission == "plan"
    assert request.crew.parent == parent_id
    assert result.crew["depth"] == (ctx.config.crew.max_depth if managed else 1)
    if workspace_kind == "parent":
        assert (
            f"WORKSPACE: {repo} ({core.worktrees.git(repo, 'branch', '--show-current')})"
            in request.prompt
        )
        assert Path(request.dir) == repo
    else:
        assert Path(request.dir) == repo / ".claude/worktrees/crew-worker"
        assert Path(request.dir, ".git").exists()
    with pytest.raises(CcError, match="exceeds parent mode plan"):
        core.crew_spawn(
            ctx,
            identity.Caller(parent_id, "session", "ppid", parent),
            core.CrewSpawnRequest("work", permission="manual"),
        )


def test_tmux_record_permission_ceiling(ctx, tmp_path, monkeypatch):
    parent = Session("tmux", "pane", SID, "parent", str(tmp_path), 123, None, None, None)
    sessions.update(
        ctx.paths,
        SID,
        lambda _: sessions.Record("tmux", str(tmp_path), "parent", ("--permission-mode", "plan")),
    )
    monkeypatch.setattr(core, "read_sessions", lambda *_args, **_kwargs: [parent])
    with pytest.raises(CcError, match="exceeds parent mode plan"):
        core.crew_spawn(
            ctx,
            identity.Caller(SID, "session", "ppid", parent),
            core.CrewSpawnRequest("work", permission="manual"),
        )


@pytest.mark.parametrize(
    ("flags", "expected", "note"),
    [
        (["--permission-mode=plan"], "plan", False),
        ([], "bypassPermissions", False),
        (None, "manual", True),
        (["--permission-mode"], "manual", True),
        (["--permission-mode=plan", 4], "manual", True),
    ],
)
def test_saved_job_flags_fail_closed(ctx, tmp_path, flags, expected, note):
    folder = jobs.jobs_dir(ctx.paths.home) / "job"
    folder.mkdir(parents=True)
    payload = {} if flags is None else {"respawnFlags": flags}
    (folder / "state.json").write_text(json.dumps(payload))
    settings = tmp_path / "settings.json"
    settings.write_text('{"permissions":{"defaultMode":"bypassPermissions"}}')
    parent = Session("background", "job", SID, "parent", str(tmp_path), 1, None, None, None)
    saved = core.saved_options(ctx, parent).permission
    if note:
        with pytest.raises(CcError, match="could not be determined"):
            permissions.ceiling(saved, None, settings)
        return
    mode, message = permissions.ceiling(saved, None, settings)
    assert mode == expected
    assert bool(message) == note


def test_dir_brief_contains_branch(ctx, fake_claude, tmp_path, monkeypatch):
    (fake_claude.bin_dir / "git").symlink_to(GIT)
    repo = make_repo(tmp_path / "repo")
    arm(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **_: original(
            ctx, req, core.Pacing(rc_wait=0, find_wait=0.3, poll=0.01, sleep=lambda _: None)
        ),
    )
    result = core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest("work", workspace="dir", directory=str(repo)),
    )
    branch = core.worktrees.git(repo, "branch", "--show-current")
    assert f"WORKSPACE: {repo} ({branch})" in Path(str(result.crew["brief_path"])).read_text()
