"""Live (issue #13 §7): tmux ↔ bg round trips with the real claude and tmux on one account.

Opt in: `make test-live` with `CCS_LIVE_ACCOUNT` (an account name from your config) and
`CCS_LIVE_DIR` (a trusted scratch folder) set, on a machine with claude and tmux on PATH. The
devcontainer has neither, so there it skips. After every hop: the same uuid, the marker in the
transcript, the same options and account, and Remote Control connected.
"""

import shutil
import time

import pytest

from agent_sessions import core, sessions
from tests.live import require_env

pytestmark = pytest.mark.live
PACE = core.Pacing(rc_wait=60.0, find_wait=60.0)


def _transcript_has(ctx: core.Context, uuid: str, marker: str) -> bool:
    for lister in ctx.listers() or ():
        for path in lister.projects_dir.glob(f"*/{uuid}.jsonl"):
            if marker in path.read_text(encoding="utf-8", errors="replace"):
                return True
    return False


def test_round_trips_keep_the_conversation() -> None:
    env = require_env("CCS_LIVE_ACCOUNT", "CCS_LIVE_DIR")
    if shutil.which("tmux") is None or shutil.which("claude") is None:
        pytest.skip("live: needs claude and tmux on PATH")
    ctx = core.Context.load()
    request = core.NewRequest(
        dir=env["CCS_LIVE_DIR"],
        name=f"hv-tmux-live-{int(time.time())}",
        detach=True,
        backend="tmux",
        account=env["CCS_LIVE_ACCOUNT"],
        worktree="never",
    )
    first = core.new_session(ctx, request, PACE)
    uuid, name = first.session.session_id, first.session.name
    try:
        core.send_message(ctx, name, core.SendRequest(text="Remember MARKER-LIVE. Reply OK."), PACE)
        options = sessions.read(ctx.paths)[uuid].argv
        for to in ("bg", "tmux", "bg"):
            moved = core.move_session(ctx, name, to, pacing=PACE)
            record = sessions.read(ctx.paths)[uuid]
            assert moved.session.session_id == uuid
            assert record.backend == to
            assert record.account == env["CCS_LIVE_ACCOUNT"]
            assert record.argv == options
            assert moved.outcome == "RC connected", moved.notes
        assert _transcript_has(ctx, uuid, "MARKER-LIVE")
    finally:
        core.stop_session(ctx, name, pacing=PACE)
