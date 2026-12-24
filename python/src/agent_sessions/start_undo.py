"""Undo a cancelled start (issue 316): stop what it started, then remove what it made.

`cancellable` wraps the CLI's `new`, `resume` and bare `ccs` up to the moment the attach client
runs. An interrupt (Ctrl+C, or SIGTERM or SIGHUP when the terminal is closed) unwinds to it, and
`undo` goes by the `start_guard.Ledger`: only what this very command made, looked up again and
proven its own (the conversation id it minted, the pane it started with that tag, the process id
with its start time, the job id claude printed, the worktree and branch that did not exist before).
Where that cannot be proven, the thing is kept and the report says where it is and how to stop it.

The order is fixed: stop the process first and wait until it is gone, then the record, the launch
files and last the worktree, which claude itself may be making until its process is gone. The whole
undo has a budget of seconds, and a second Ctrl+C ends ccs at once (`start_guard`).
"""

import contextlib
import time
from collections.abc import Generator
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_sessions import core, sessions, start_guard, worktrees
from agent_sessions.claude import process_tree, tmux
from agent_sessions.claude.state import Session
from agent_sessions.errors import CcError
from agent_sessions.errors import SourceUnreadableError as Unreadable

UNDO_BUDGET = 8.0  # seconds, then what is left is said
STOP_GRACE = 2.0  # seconds a SIGTERMed claude gets before SIGKILL
FIND_FOR = 2.5  # seconds a `--bg` start's session is looked for after the interrupt
LOOK = 0.25


@dataclass
class Report:
    """What the undo did and what it left."""

    done: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        if self.done:
            head = "cancelled: " + "; ".join(self.done)
        else:
            head = (
                "cancelled, but it was not all undone:"
                if self.kept
                else "cancelled: nothing had been started"
            )
        return [head, *(f"  kept: {item}" for item in self.kept)]


@contextlib.contextmanager
def cancellable(ctx: core.Context, *, attach: bool) -> Generator[start_guard.Ledger]:
    """Run a start so that a cancel before the client is attached undoes it; exits 130 or so."""
    ledger = start_guard.Ledger(attach)
    ledger.cleared = lambda: _clear_mark(ctx, ledger)
    handlers, token = start_guard.install(ledger)
    try:
        yield ledger
    except BaseException:
        if ledger.signum == 0:  # a failure, not a cancel: nothing is undone, the mark goes
            start_guard.release()
            raise
        _undo_and_say(ctx, ledger)
        raise SystemExit(128 + ledger.signum) from None
    else:
        start_guard.release()
    finally:
        start_guard.uninstall(handlers, token)


def _clear_mark(ctx: core.Context, ledger: start_guard.Ledger) -> None:
    """The person is attached (or never will be): the record no longer says it waits for them."""
    if not ledger.uuid or not ledger.record_touched:
        return
    with contextlib.suppress(CcError, OSError):
        sessions.update(
            ctx.paths,
            ledger.uuid,
            lambda r: replace(r, unattached="") if r is not None and r.unattached else r,
            wait=1.0,
        )


def _undo_and_say(ctx: core.Context, ledger: start_guard.Ledger) -> None:
    # SIGPIPE-free writes, a second Ctrl+C handled by the ledger's handler: nothing here may end it
    deadline = time.monotonic() + UNDO_BUDGET
    try:
        report = undo(ctx, ledger, deadline)
    except Exception as error:  # ruff: ignore[blind-except] the undo is the last resort
        report = Report(kept=[f"the undo failed ({error}); stop it with: {ledger.stop_hint()}"])
    for line in report.lines():
        start_guard.say(line)


def undo(ctx: core.Context, ledger: start_guard.Ledger, deadline: float) -> Report:
    """Undo what `ledger` names; what could not be proven this start's own is kept and said."""
    report = Report()
    if not ledger.started_anything():
        return report
    stopped = _stop(ctx, ledger, deadline, report)
    if not stopped.gone:
        report.kept.append(f"it may still be running; stop it with: {ledger.stop_hint()}")
        return report
    _forget_record(ctx, ledger, stopped.job, report)
    _remove_files(ctx, ledger)
    _remove_worktree(ctx, ledger, deadline, report)
    return report


@dataclass
class Stopped:
    gone: bool  # nothing of this start runs any more, proven
    job: Session | None = None  # a `--bg` job that was stopped


def _left(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _stop(ctx: core.Context, ledger: start_guard.Ledger, deadline: float, r: Report) -> Stopped:
    try:
        if ledger.backend == sessions.TMUX:
            return Stopped(_stop_tmux(ctx, ledger, deadline, r))
        return _stop_bg(ctx, ledger, deadline, r)
    except (CcError, OSError) as error:
        r.kept.append(f"could not tell what runs ({error})")
        return Stopped(gone=False)


def _same_process(pid: int, started: str) -> bool:
    return process_tree.running(pid, started)


def _stop_tmux(ctx: core.Context, ledger: start_guard.Ledger, deadline: float, r: Report) -> bool:
    """Signal exactly the pane this start made (its tag, not one that was there) and its pid."""
    if not ledger.pane_tried:
        return True  # no pane was ever asked for
    server = core.agents_server(ctx)
    session = tmux.session_name(ledger.uuid)
    panes = [p for p in server.session_panes(session) if p.id not in ledger.panes_before]
    mine = [p for p in panes if p.uuid == ledger.uuid]
    if len(mine) != len(panes):
        r.kept.append(f"a pane of {session} that this start cannot show it made")
        return False
    for pane in mine:
        started = None if pane.dead else process_tree.started_at(pane.pid)
        if started is None:
            continue
        grace = max(0.3, min(STOP_GRACE, _left(deadline) / 3))
        try:
            core.stop_process(pane.pid, started, grace=grace)
        except CcError:
            if _same_process(pane.pid, started):
                raise
    for pane in mine:
        with contextlib.suppress(Unreadable):  # the pane closed by itself since it was listed
            server.kill_if_dead(pane.id)
    left = [p for p in server.session_panes(session) if p.id in {m.id for m in mine}]
    if any(not p.dead for p in left):
        r.kept.append(f"pane {left[0].id} still runs")
        return False
    r.done.append(f"stopped {ledger.name or ledger.uuid} ({ledger.uuid})")
    return True


def _listing(ctx: core.Context, ledger: start_guard.Ledger) -> list[Session]:
    found = core.read_account_sessions(ctx, ctx.account(ledger.account), include_all=True)
    return [s for s in found if s.background]


def _same_place(session: Session, ledger: start_guard.Ledger) -> bool:
    places = [ledger.work_dir, ledger.worktree.path if ledger.worktree else None]
    wanted = {str(p.resolve()) for p in places if p is not None}
    return bool(session.cwd) and str(Path(session.cwd).resolve()) in wanted


def _candidates(ledger: start_guard.Ledger, found: list[Session]) -> list[Session]:
    """Listed jobs only this start can have made: its printed id, else name, time and place."""
    if ledger.job_id:
        return [s for s in found if s.id == ledger.job_id]
    since = ledger.began * 1000 - 1000
    return [
        s
        for s in found
        if s.name == ledger.name
        and (s.started_at_ms or 0) >= since
        and s.id not in ledger.jobs_before
        and (not ledger.resuming or s.session_id == ledger.uuid)
        and _same_place(s, ledger)
    ]


def _stop_bg(ctx: core.Context, ledger: start_guard.Ledger, deadline: float, r: Report) -> Stopped:
    """Ask claude to stop the job this start made, and wait until its process is gone."""
    if not (ledger.bg_tried or ledger.job_id):
        return Stopped(gone=True)
    find_until = min(deadline, time.monotonic() + FIND_FOR)
    found: list[Session] = []
    while True:
        found = _candidates(ledger, _listing(ctx, ledger))
        if found or time.monotonic() >= find_until:
            break
        time.sleep(LOOK)
    who = ledger.job_id or repr(ledger.name)
    if len(found) > 1:
        r.kept.append(f"{len(found)} sessions fit {who}: none was stopped, so none was wrong")
        return Stopped(gone=False)
    if not found:
        r.kept.append(f"claude lists no session {who} yet: if one appears, it is not stopped")
        return Stopped(gone=False)
    job = found[0]
    claude = ctx.claude_for(ctx.account(ledger.account))
    if job.live or job.pid is not None:
        started = process_tree.started_at(job.pid) if job.pid is not None else None
        claude.run("stop", job.id, timeout=max(1.0, _left(deadline) / 2))
        if job.pid is not None and not process_tree.wait_gone(
            job.pid, started, wait=_left(deadline) / 2
        ):
            r.kept.append(f"claude was asked to stop {job.id}, but pid {job.pid} still runs")
            return Stopped(gone=False)
    else:
        claude.run("stop", job.id, timeout=max(1.0, _left(deadline) / 2))
    if _still_listed_with_process(ctx, ledger, job, deadline):
        r.kept.append(f"claude still lists a process for {job.id}")
        return Stopped(gone=False)
    r.done.append(f"stopped {job.name or ledger.name} ({job.id})")
    return Stopped(gone=True, job=job)


def _still_listed_with_process(
    ctx: core.Context, ledger: start_guard.Ledger, job: Session, deadline: float
) -> bool:
    while True:
        listed = _listing(ctx, ledger)
        if not any(s.pid is not None for s in listed if s.id == job.id):
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(LOOK)


def _forget_record(
    ctx: core.Context, ledger: start_guard.Ledger, job: Session | None, r: Report
) -> None:
    """A new conversation's record goes; a resumed one goes back to what it was (stopped)."""
    uuid = ledger.uuid or (job.session_id if job else "")
    if not uuid or not ledger.record_touched:
        return
    if not ledger.resuming:
        sessions.update(ctx.paths, uuid, lambda _: None)
        r.done.append("removed its record")
        return
    if not ledger.prior_known:
        r.kept.append(f"the record of {uuid} (it could not be read before the start)")
        return
    prior = ledger.prior
    if prior is not None and job is not None:
        prior = replace(prior, stopped_job=job.id)
    sessions.update(ctx.paths, uuid, lambda _: prior)
    r.done.append("it is stopped again, its record as it was")


def _remove_files(ctx: core.Context, ledger: start_guard.Ledger) -> None:
    """The launch files this start named, inside cc's own folders only."""
    files = list(ledger.files)
    if ledger.uuid and not ledger.resuming:
        files.append(ctx.paths.debug_log(ledger.uuid))
    for path in files:
        inside = any(path.is_relative_to(base) for base in (ctx.paths.state_dir, ctx.paths.log_dir))
        if inside:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def _git(path: Path, *args: str) -> str | None:
    return worktrees.git(path, "-c", "core.fsmonitor=false", *args)


def _other_use(ctx: core.Context, ledger: start_guard.Ledger, path: Path) -> str:
    """Why another session uses `path`, or ""."""
    here = path.resolve()

    def inside(folder: str) -> bool:
        return bool(folder) and (
            Path(folder).resolve() == here or here in Path(folder).resolve().parents
        )

    for uuid, record in sessions.read(ctx.paths).items():
        if uuid != ledger.uuid and inside(record.dir):
            return f"the record of {uuid} points into it"
    for session in core.read_sessions(ctx, include_all=True):
        if session.live and session.session_id != ledger.uuid and inside(session.cwd):
            return f"{session.name or session.ref} runs in it"
    return ""


def _remove_worktree(
    ctx: core.Context, ledger: start_guard.Ledger, deadline: float, r: Report
) -> None:
    """Remove the worktree and branch this start made, if untouched; else keep them and say so."""
    made = ledger.worktree
    if made is None:
        return
    refs = f"refs/heads/{made.branch}"
    tip = _git(made.root, "rev-parse", "--verify", "--quiet", refs)
    if not made.path.exists() and tip is None:
        return  # claude had not made them

    def keep(why: str) -> None:
        r.kept.append(f"worktree {made.path}: {why}")

    if _left(deadline) <= 0:
        keep("ran out of time before it could be checked")
        return
    try:
        problem = _worktree_problem(ctx, ledger, made, tip)
    except (CcError, OSError) as error:
        problem = f"it could not be checked ({error})"
    if problem:
        keep(f"{problem}; branch {made.branch}")
        return
    if _git(made.root, "worktree", "remove", str(made.path)) is None:
        keep(f"git would not remove it; branch {made.branch}")
        return
    if tip is not None and _git(made.root, "update-ref", "-d", refs, tip) is None:
        r.kept.append(f"branch {made.branch} (could not be deleted)")
    r.done.append(f"removed worktree {made.path} and branch {made.branch}")


def _worktree_problem(
    ctx: core.Context, ledger: start_guard.Ledger, made: start_guard.Made, tip: str | None
) -> str:
    """Why the worktree cannot be proven untouched, or ""."""
    if made.path not in worktrees.registered(made.root):
        return "git does not list it as a worktree of the repository"
    if tip is None or _git(made.path, "symbolic-ref", "-q", "HEAD") != f"refs/heads/{made.branch}":
        return "it is not on the branch it was made with"
    log = _git(made.root, "reflog", "show", "--format=%H", f"refs/heads/{made.branch}")
    if not log or log.splitlines() != [tip]:
        return "its branch has more than its first commit, or its history cannot be read"
    status = _git(made.path, "status", "--porcelain", "--ignored", "-uall")
    if status is None or status:
        return "it has changes, untracked or ignored files, or git could not tell"
    other = _other_use(ctx, ledger, made.path)
    return f"{other}" if other else ""
