"""Live (https://github.com/Richard-Lynch/agent-sessions/issues/14 §10): two real accounts.

Opt in with `make test-live ARGS="tests/test_live_accounts.py"`, with these set, on a machine with
claude on PATH and both accounts in the real `~/.config/cc/config.toml`, logged in and pinned:

- `CCS_LIVE_ACCOUNT_A`, `CCS_LIVE_ACCOUNT_B`: two different account names;
- `CCS_LIVE_DIR`: a scratch folder claude already trusts (nothing here grants trust).

`make check` and CI never run it (`pytest.toml` deselects `live`), and it skips, naming what is
unset, without all three. It starts exactly one background session, on account B, in
`CCS_LIVE_DIR`, named `ccs-live-accounts-<time>-<pid>`, and sends it two short messages (a marker
and "Reply OK"). The teardown stops that session by its own id and only when its record still
names this test's name and account B; it never stops, resumes, renames or sends to any other
session. Nothing is deleted: the session's transcript stays in B's own `projects/` folder, and
the folder `CCS_LIVE_DIR` keeps what claude wrote there. `account rm` is only asked what it would
refuse (`refusals`), never run, so no account, link or config line changes.

What it records is which assumptions in issue 14 hold, one line per fact on the terminal summary:
fact 11 (each account lists only its own sessions), fact 12 (a repo's `apiKeyHelper` shows in
`auth status`), fact 13 (the job's bridge owner is B's login, not A's), and the lifecycle rules
(`resume --account A` is refused; the session stays on B with its uuid and both markers). Facts 14
and 15 (a shared file replaced by rename, the statusline) are not covered here.
"""

import contextlib
import json
import os
import shutil
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from agent_sessions import account_remove, accounts, core, sessions
from agent_sessions.claude import jobs
from agent_sessions.errors import CcError
from tests.live import require_env

pytestmark = pytest.mark.live
PACE = core.Pacing(rc_wait=60.0, find_wait=60.0)
MARKER_ONE, MARKER_TWO = "LIVE-ACCOUNTS-ONE", "LIVE-ACCOUNTS-TWO"


class Findings:
    """What each assumption turned out to be, printed once at the end of the module."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def record(self, fact: str, holds: bool, detail: str) -> None:
        self.rows.append((fact, holds, detail))


@pytest.fixture(scope="module")
def findings(request: pytest.FixtureRequest) -> Generator[Findings]:
    found = Findings()
    yield found
    writer = request.config.pluginmanager.get_plugin("terminalreporter")
    lines = [
        f"issue 14 {fact}: {'HOLDS' if holds else 'DOES NOT HOLD'}: {detail}"
        for fact, holds, detail in found.rows
    ]
    for line in lines:
        if writer is not None:
            writer.write_line(line)


def _login_uuid(global_config: Path) -> str:
    """`oauthAccount.accountUuid`, one field; "" when unreadable. Never printed."""
    try:
        data = json.loads(global_config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    oauth = data.get("oauthAccount") if isinstance(data, dict) else None
    value = oauth.get("accountUuid") if isinstance(oauth, dict) else None
    return value if isinstance(value, str) else ""


def _setup() -> tuple[dict[str, str], core.Context]:
    env = require_env("CCS_LIVE_ACCOUNT_A", "CCS_LIVE_ACCOUNT_B", "CCS_LIVE_DIR")
    if shutil.which("claude") is None:
        pytest.skip("live: needs claude on PATH")
    if env["CCS_LIVE_ACCOUNT_A"] == env["CCS_LIVE_ACCOUNT_B"]:
        pytest.skip("live: CCS_LIVE_ACCOUNT_A and CCS_LIVE_ACCOUNT_B must differ")
    ctx = core.Context.load()
    for key in ("CCS_LIVE_ACCOUNT_A", "CCS_LIVE_ACCOUNT_B"):
        accounts.get(ctx.config, env[key])
    return env, ctx


def test_effective_auth_sees_a_repos_api_key_helper(findings: Findings, tmp_path: Path) -> None:
    """Fact 12. Starts no session: `claude auth status` in a throwaway repo only."""
    env, ctx = _setup()
    account = accounts.get(ctx.config, env["CCS_LIVE_ACCOUNT_B"])
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "settings.local.json").write_text(
        json.dumps({"apiKeyHelper": "echo not-a-real-key"}), encoding="utf-8"
    )
    status = accounts.auth_status(ctx.claude_for(account), repo)
    seen = bool(status.api_key_source) or status.auth_method != accounts.CLAUDE_AI
    findings.record("fact 12", seen, f"authMethod={status.auth_method!r}, key source shown={seen}")
    assert seen


def test_two_accounts_one_session_end_to_end(findings: Findings) -> None:
    """Facts 11 and 13, `chosen_by`, `account rm`'s refusal, and the lifecycle rules."""
    env, ctx = _setup()
    first, second = env["CCS_LIVE_ACCOUNT_A"], env["CCS_LIVE_ACCOUNT_B"]
    name = f"ccs-live-accounts-{int(time.time())}-{os.getpid()}"
    started = core.new_session(
        ctx,
        core.NewRequest(
            dir=env["CCS_LIVE_DIR"],
            name=name,
            detach=True,
            account=second,
            worktree="never",
            trust=False,
        ),
        PACE,
    )
    uuid, job = started.session.session_id, started.session.id
    try:
        assert sessions.read(ctx.paths)[uuid].name == name
        core.send_message(
            ctx, name, core.SendRequest(text=f"Remember {MARKER_ONE}. Reply OK."), PACE
        )

        # fact 11: each account lists only its own sessions
        on_a = {
            s.session_id
            for s in core.read_account_sessions(
                ctx, accounts.get(ctx.config, first), include_all=True
            )
        }
        on_b = {
            s.session_id
            for s in core.read_account_sessions(
                ctx, accounts.get(ctx.config, second), include_all=True
            )
        }
        isolated = uuid in on_b and uuid not in on_a
        findings.record("fact 11", isolated, "the session is listed on its own account only")
        assert isolated

        # chosen_by is the stored value, and `account rm` refuses while it runs
        row = next(r for r in core.list_sessions(ctx).rows if r.session.session_id == uuid)
        assert row.chosen_by == "cli"
        assert any(
            name in line for line in account_remove.refusals(ctx, accounts.get(ctx.config, second))
        )

        # fact 13: the job's bridge owner is B's login, not A's
        paths = {
            n: accounts.claude_paths(ctx.config, accounts.get(ctx.config, n), ctx.paths.home)
            for n in (first, second)
        }
        owner = jobs.read_jobs_dir(paths[second].jobs).jobs.get(job)
        mine, other = (
            _login_uuid(paths[second].global_config),
            _login_uuid(paths[first].global_config),
        )
        found = owner.bridge_owner if owner else ""
        matches = bool(found) and found == mine != other
        findings.record("fact 13", matches, "bridge owner equals B's login and not A's")
        assert matches
        assert core.bridge_problem(ctx, accounts.get(ctx.config, second)) == ""

        # the account never changes: A is refused, B resumes the same uuid with both markers
        core.stop_session(ctx, job, pacing=PACE)
        with pytest.raises(CcError, match="lives on"):
            core.resume_session(ctx, name, detach=True, account=first, pacing=PACE)
        resumed = core.resume_session(ctx, name, detach=True, pacing=PACE)
        assert resumed.session.session_id == uuid
        assert sessions.read(ctx.paths)[uuid].account == second
        job = resumed.session.id
        core.send_message(
            ctx, name, core.SendRequest(text=f"Remember {MARKER_TWO}. Reply OK."), PACE
        )
        transcripts = list(paths[second].projects.glob(f"*/{uuid}.jsonl"))
        text = "".join(p.read_text(encoding="utf-8", errors="replace") for p in transcripts)
        stayed = MARKER_ONE in text and MARKER_TWO in text
        elsewhere = list(paths[first].projects.glob(f"*/{uuid}.jsonl"))
        findings.record("lifecycle", stayed and not elsewhere, "same uuid, B only, both markers")
        assert stayed
        assert not elsewhere
    finally:
        _stop_own(ctx, uuid, name, second, job)


def _stop_own(ctx: core.Context, uuid: str, name: str, account: str, job: str) -> None:
    """Stop the session this test started: by its id, and only while its record is still ours."""
    record = sessions.read(ctx.paths).get(uuid)
    if record is None or record.name != name or record.account != account:
        return
    with contextlib.suppress(CcError):  # already stopped by the test itself
        core.stop_session(ctx, job, pacing=PACE)
