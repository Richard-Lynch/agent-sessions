"""Issue #30: `new` starts each session in its own git worktree (a fake repo, a fake claude)."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, picker, worktrees
from agent_sessions.claude import trust
from agent_sessions.config import ConfigError, config_path, parse_config
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import FakeClaude
from tests.live import require_env

GIT = shutil.which("git") or "git"  # found before the fixtures narrow PATH to the fakes
ID = "0a0a0a0a"
CONNECTED = ["{ts} [DEBUG] [bridge:repl] handleStateChange state=connected"]
FAST = core.Pacing(rc_wait=0.05, find_wait=0.3, poll=0.01, sleep=lambda _: None)


def run_git(*args: str) -> None:
    subprocess.run([GIT, *args], check=True, timeout=30, capture_output=True)


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run_git("init", "-q", "-b", "main", str(path))
    run_git(
        "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "init",
    )  # fmt: skip
    return path.resolve()


def add_worktree(repo: Path, name: str) -> Path:
    path = repo / ".claude" / "worktrees" / name
    run_git("-C", str(repo), "worktree", "add", "-q", "-b", f"worktree-{name}", str(path))
    return path


@pytest.fixture
def git_on_path(fake_claude: FakeClaude) -> None:
    """The real git next to the fakes: the worktree rule asks git about the folder."""
    (fake_claude.bin_dir / "git").symlink_to(GIT)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "proj")


def arm(fake: FakeClaude, cwd: Path) -> None:
    fake.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake.agents([])
    record: dict[str, object] = {
        "kind": "background",
        "id": ID,
        "sessionId": "00000000-0000-4000-8000-00000000000a",
        "name": "t1",
        "cwd": str(cwd),
        "pid": 1001,
        "status": "idle",
        "state": "blocked",
        "startedAt": 1_700_000_000_000,
    }
    fake.agents([record], include_all=True)
    fake.logs(ID, "idle\n")


def bg_argv(fake: FakeClaude) -> list[str]:
    return [argv for argv in fake.argvs() if argv[0] == "--bg"][-1]  # the latest start


def worktree_arg(fake: FakeClaude) -> str | None:
    argv = bg_argv(fake)
    return argv[argv.index("--worktree") + 1] if "--worktree" in argv else None


def write_config(home: Path, text: str) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def start(ctx: core.Context, work: Path, **request: object) -> core.NewResult:
    full: dict[str, object] = {"dir": str(work), "name": "t1", "detach": True, **request}
    return core.new_session(ctx, core.NewRequest(**full), FAST)  # pyrefly: ignore[bad-argument-type] test kwargs


# --- the rule, without claude ---------------------------------------------------------------------


def test_plan_in_a_repo_names_the_worktree_after_the_session(repo: Path) -> None:
    plan = worktrees.plan(repo, worktrees.AUTO, "proj-1432")
    assert (plan.name, plan.path) == ("proj-1432", repo / ".claude" / "worktrees" / "proj-1432")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    assert worktrees.plan(sub, worktrees.AUTO, "x").path == repo / ".claude" / "worktrees" / "x"


def test_plan_outside_a_repo_never_and_inside_a_worktree_are_none(
    tmp_path: Path, repo: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert worktrees.plan(plain, worktrees.AUTO, "x").name == ""
    assert worktrees.plan(repo, worktrees.NEVER, "x").name == ""
    inside = add_worktree(repo, "busy")
    plan = worktrees.plan(inside, worktrees.AUTO, "x")
    assert plan.name == ""
    assert "already in a worktree" in plan.reason


def test_a_named_worktree_is_kept_as_given(repo: Path) -> None:
    add_worktree(repo, "mine")
    assert worktrees.plan(repo, "mine", "x").name == "mine"


def test_a_taken_name_gets_a_suffix(repo: Path) -> None:
    add_worktree(repo, "t1")
    assert worktrees.auto_name(repo, "t1") == "t1-2"
    # A branch left behind by a removed worktree counts too.
    run_git("-C", str(repo), "branch", "worktree-t1-2")
    assert worktrees.auto_name(repo, "t1") == "t1-3"


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("proj-1432", "proj-1432"),
        ("fix the bug!", "fix-the-bug"),
        ("../evil", "evil"),
        ("a..b", "a.b"),
        ("x.lock", "x"),
        ("--", "session"),
        ("ü" * 3, "session"),
        ("n" * 80, "n" * worktrees.NAME_MAX),
    ],
)
def test_safe_name(name: str, safe: str) -> None:
    assert worktrees.safe_name(name) == safe


def test_repo_label_is_the_repo_for_a_claude_worktree() -> None:
    assert worktrees.repo_label("/c/agent-sessions/.claude/worktrees/picker") == "agent-sessions"
    assert worktrees.repo_label("/c/agent-sessions") == "agent-sessions"
    assert worktrees.repo_label("/c/x/.claude/worktrees") == "worktrees"
    assert worktrees.repo_label("") == "?"


def test_a_separate_git_dir_still_finds_the_checkout(tmp_path: Path) -> None:
    work = tmp_path / "sep"
    work.mkdir()
    run_git("init", "-q", "--separate-git-dir", str(tmp_path / "sep.git"), str(work))
    run_git(
        "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "init",
    )  # fmt: skip
    linked = tmp_path / "sep-linked"
    run_git("-C", str(work), "worktree", "add", "-q", "-b", "l", str(linked))
    assert worktrees.main_root(work) == work.resolve()
    # From the linked one nothing records where the main checkout is: its own top, not the git dir.
    assert worktrees.main_root(linked) == linked.resolve()
    assert trust.trust_key(linked) == linked.resolve()


def test_from_a_linked_checkout_the_worktree_goes_there_past_the_main_ones(
    repo: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    run_git("-C", str(repo), "worktree", "add", "-q", "-b", "side", str(linked))
    (repo / ".claude" / "worktrees" / "t1").mkdir(parents=True)  # taken in the main checkout
    plan = worktrees.plan(linked, worktrees.AUTO, "t1")
    assert (plan.name, plan.path) == ("t1-2", linked.resolve() / ".claude" / "worktrees" / "t1-2")


def test_no_worktree_before_the_first_commit(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    run_git("init", "-q", str(empty))
    plan = worktrees.plan(empty, worktrees.AUTO, "x")
    assert (plan.name, plan.reason) == ("", "none: the repository has no commit yet")


def test_leftovers_under_a_linked_checkout(repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    run_git("-C", str(repo), "worktree", "add", "-q", "-b", "side", str(linked))
    left = add_worktree(linked.resolve(), "old")
    assert [f.path for f in worktrees.leftovers({str(linked)}, {str(linked)})] == [left]


def test_a_linked_worktree_is_trusted_through_its_main_checkout(repo: Path) -> None:
    inside = add_worktree(repo, "w")
    assert trust.trust_key(inside) == repo


def test_config_takes_auto_or_never_only() -> None:
    assert parse_config("").new.worktree == "auto"
    assert parse_config('[new]\nworktree = "never"\n').new.worktree == "never"
    with pytest.raises(ConfigError, match=r"new\.worktree"):
        parse_config('[new]\nworktree = "sometimes"\n')


# --- `new` with the fake claude -------------------------------------------------------------------


@pytest.mark.usefixtures("git_on_path")
def test_new_in_a_repo_starts_in_its_own_worktree(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path
) -> None:
    arm(fake_claude, repo / ".claude" / "worktrees" / "t1")
    result = start(ctx, repo, worktree=None)
    assert worktree_arg(fake_claude) == "t1"
    assert f"worktree: {repo / '.claude' / 'worktrees' / 't1'} (auto: " in "\n".join(result.notes)
    # Trust went on the repo, which covers the worktree claude creates in it.
    assert trust.is_trusted(repo, ctx.paths)


@pytest.mark.usefixtures("git_on_path")
def test_never_no_worktree_and_the_keepalive_default_run_in_the_folder(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, home: Path
) -> None:
    arm(fake_claude, repo)
    start(ctx, repo, worktree="never")  # --no-worktree
    assert worktree_arg(fake_claude) is None
    assert core.NewRequest().worktree == ""  # keepalive, resume --fork and adopt
    start(ctx, repo)
    assert worktree_arg(fake_claude) is None
    write_config(home, '[new]\nworktree = "never"\n')
    start(core.Context.load(home, tmux_dir=ctx.tmux_dir), repo, worktree=None)
    assert worktree_arg(fake_claude) is None


@pytest.mark.usefixtures("git_on_path")
def test_a_named_worktree_and_a_plain_folder(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path, tmp_path: Path
) -> None:
    arm(fake_claude, repo)
    start(ctx, repo, worktree="mine")
    assert worktree_arg(fake_claude) == "mine"
    plain = tmp_path / "plain"
    plain.mkdir()
    start(ctx, plain, worktree=None)
    assert worktree_arg(fake_claude) is None


@pytest.mark.usefixtures("git_on_path")
def test_explain_says_whether_a_worktree_is_used(
    ctx: core.Context, fake_claude: FakeClaude, repo: Path
) -> None:
    fake_claude.agents([])
    lines = core.explain_new(ctx, core.NewRequest(dir=str(repo), name="t1", worktree=None))
    path = repo / ".claude" / "worktrees" / "t1"
    assert lines[-1] == f"worktree: t1 at {path} (auto: the folder is in a git repository)"
    result = CliRunner().invoke(
        cli.app, ["new", str(repo), "-n", "t1", "--no-worktree", "--explain"]
    )
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1].startswith("worktree: off")


def test_the_cli_and_mcp_pass_the_worktree_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []

    def fake_new(ctx: object, request: core.NewRequest, *args: object) -> None:
        del ctx, args
        seen.append(request.worktree)
        msg = "stop here"
        raise CcError(msg)

    monkeypatch.setattr(core, "new_session", fake_new)
    monkeypatch.setattr("agent_sessions.crew.identity.caller", lambda: None)
    monkeypatch.setattr(core.Context, "load", staticmethod(lambda *a, **k: None))
    runner = CliRunner()
    for flags in ([], ["-w", "mine"], ["--no-worktree"]):
        runner.invoke(cli.app, ["new", "-d", ".", *flags])
    assert seen == [None, "mine", "never"]
    both = runner.invoke(cli.app, ["new", "-d", ".", "-w", "x", "--no-worktree"])
    assert "cannot be combined" in both.output
    for reserved in ("auto", "never"):
        refused = runner.invoke(cli.app, ["new", "-d", ".", "-w", reserved])
        assert "reserved" in refused.output
    assert seen == [None, "mine", "never"]  # neither reached new_session

    async def mcp(arguments: dict[str, object]) -> None:
        async with Client(server) as client:
            await client.call_tool("new_session", {"directory": ".", **arguments})

    choices: list[dict[str, object]] = [{}, {"worktree": "auto"}, {"worktree": "never"}]
    for arguments in choices:
        with pytest.raises(ToolError, match="stop here"):
            asyncio.run(mcp(arguments))
    assert seen[3:] == [None, "auto", "never"]


# --- listing and doctor ---------------------------------------------------------------------------


def test_leftover_worktrees_say_clean_or_dirty_and_ahead(repo: Path) -> None:
    clean = add_worktree(repo, "clean")
    dirty = add_worktree(repo, "dirty")
    (dirty / "new.txt").write_text("x")
    run_git(
        "-C", str(dirty), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "ahead",
    )  # fmt: skip
    live = add_worktree(repo, "live")
    found = worktrees.leftovers({str(repo), str(live)}, {str(live)})
    assert [f.path for f in found] == [clean, dirty]
    assert found[0].describe().endswith("(clean, not ahead of main)")
    assert found[1].describe().endswith("(dirty, 1 commit(s) ahead of main)")


def test_leftovers_from_subfolders_and_live_sessions_in_them(repo: Path) -> None:
    sub = repo / "pkg"
    sub.mkdir()
    gone = add_worktree(repo, "gone")
    busy = add_worktree(repo, "busy")
    (busy / "deep").mkdir()
    # Only a session in a subfolder of the repo, and a live one below a worktree's root.
    found = worktrees.leftovers({str(sub), str(busy / "deep")}, {str(busy / "deep")})
    assert [f.path for f in found] == [gone]


def test_a_stray_repo_under_worktrees_is_never_run(repo: Path) -> None:
    stray = repo / ".claude" / "worktrees" / "stray"
    stray.mkdir(parents=True)
    run_git("init", "-q", str(stray))  # not a worktree of repo: its config is not trusted
    assert worktrees.leftovers({str(repo)}, set()) == []


def test_picker_card_shows_the_worktree_and_the_row_the_repo() -> None:
    cwd = "/c/agent-sessions/.claude/worktrees/picker"
    session = core.parse_agents(
        json.dumps([{"kind": "background", "id": ID, "name": "p", "cwd": cwd, "status": "idle"}])
    )[0]
    row = core.Row(session=session, rc="ok", where="background", now=0)
    assert (row.repo, row.worktree) == ("agent-sessions", True)
    table = core.format_plain(core.Listing(rows=(row,))).splitlines()
    assert table[1].split()[5] == "agent-sessions"
    assert f"worktree {cwd}" in picker.card(row)


# --- the real binary ------------------------------------------------------------------------------


@pytest.mark.live
def test_real_claude_opens_a_worktree_of_a_trusted_repo(tmp_path: Path) -> None:
    """`ccs new` in a repo trusted only at its root starts, on the real claude, inside a worktree.

    Needs the installed `ccs` and a logged-in account: CCS_LIVE_CCS (the `ccs` to run) and
    CCS_LIVE_ACCOUNT (an `[accounts]` name in the real config). The launch goes through ccs, never
    a hand-set CLAUDE_CONFIG_DIR. Trust for the scratch repo is recorded in that account's
    `.claude.json` (not in trusted-dirs) and removed afterwards.
    """
    env = require_env("CCS_LIVE_CCS", "CCS_LIVE_ACCOUNT")
    ccs, name = env["CCS_LIVE_CCS"], env["CCS_LIVE_ACCOUNT"]
    ctx = core.Context.load()
    paths = ctx.paths_for(ctx.account(name))
    repo = make_repo(tmp_path / "live-repo")
    trust.grant(trust.trust_key(repo), paths)  # the repo only: claude must accept the worktree
    session = "ccs-live-wt"
    try:
        done = subprocess.run(
            [ccs, "new", str(repo), "-d", "--no-trust", "--account", name, "-n", session,
             "-w", session],  # named: whatever the real `[new] worktree` says
            capture_output=True, text=True, timeout=180, check=False,
        )  # fmt: skip
        assert done.returncode == 0, done.stdout + done.stderr
        assert (repo / ".claude" / "worktrees" / session).is_dir()
    finally:
        subprocess.run([ccs, "stop", session], capture_output=True, timeout=60, check=False)
        data = json.loads(paths.claude_json.read_text(encoding="utf-8"))
        for key in [k for k in data.get("projects", {}) if k.startswith(str(repo))]:
            del data["projects"][key]
        paths.claude_json.write_text(json.dumps(data, indent=2), encoding="utf-8")
