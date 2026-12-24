"""One supervisor pass reads the crew audit log once, and repairs exactly what it used to.

https://github.com/Richard-Lynch/agent-sessions/issues/293
"""

import itertools
import json
import os
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from agent_sessions import core, keepalive
from agent_sessions.crew import auditlog, identity, mailbox
from agent_sessions.errors import CcError
from tests.conftest import FakeClaude, landing
from tests.test_crew import record
from tests.test_crew_mailbox import setup_mail


def old_reconcile(ctx: core.Context, uuid: str) -> None:
    """`mailbox._reconcile` as it was before the audit view: the reference for the comparison."""
    records = mailbox._read(ctx, uuid)
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(os.dup(fd), "rb") as stream:
                content = stream.read()
            identity.validate_audit(content, str(path))
            events = Counter(
                json.dumps(json.loads(line), sort_keys=True) for line in content.splitlines()
            )
            missing = []
            for record in records:
                event = mailbox._audit_record({**record, "session": uuid})
                encoded = json.dumps(event, sort_keys=True)
                if events[encoded]:
                    events[encoded] -= 1
                else:
                    legacy = json.dumps(mailbox._audit_record(record), sort_keys=True)
                    if events[legacy]:
                        events[legacy] -= 1
                    else:
                        missing.append(event)
            mail = mailbox._path(ctx, uuid)
            mail.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            mail.parent.chmod(0o700)
            os.close(os.open(mail, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600))
            for event in missing:
                identity.append_audit_locked(ctx, event)
        finally:
            os.close(fd)
    except OSError as error:
        msg = f"cannot write crew mailbox or audit: {error}; repair permissions and retry"
        raise CcError(msg) from error


def uuids(n: int) -> list[str]:
    return [str(UUID(int=i + 1)) for i in range(n)]


def message(uuid: str, i: int) -> dict[str, object]:
    return {
        "kind": "message",
        "id": f"m{i}",
        "at": "2026-01-01T00:00:00+00:00",
        "from": "cli",
        "from_name": "cli",
        "to": uuid,
        "body": f"body {i}",
    }


def status(i: int, state: str = "stored", detail: str = "") -> dict[str, object]:
    return {
        "kind": "status",
        "id": f"m{i}",
        "at": "2026-01-01T00:00:01+00:00",
        "status": state,
        "detail": detail,
    }


Spec = tuple[int, int, bool, str]  # records, audit copies each, legacy form, mail damage
SPECS: list[Spec] = [
    (records, copies, legacy, damage)
    for records in (0, 1, 2)
    for copies in (0, 1, 2)
    for legacy in (False, True)
    for damage in ("none", "junk", "torn")
    if records or (copies, legacy, damage) == (0, False, "none")
]
AUDIT_DAMAGE = ("none", "junk", "torn", "list")


def write_mail(crew: Path, uuid: str, spec: Spec) -> list[bytes]:
    """The conversation's mail file; returns the audit lines its records should have."""
    records, copies, legacy, damage = spec
    lines: list[dict[str, object]] = []
    for i in range(records):
        lines += [message(uuid, i), status(i, "pending", "gate refused: x")]
    audit = []
    for line in lines:
        event = mailbox._audit_record(line if legacy else {**line, "session": uuid})
        audit += [json.dumps(event).encode()] * copies
    text = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    if damage == "junk":
        text += b"{broken\n"
    elif damage == "torn":
        text += b'{"kind": "mess'
    if text:
        (crew / "mail" / f"{uuid}.jsonl").write_bytes(text)
    return audit


def generate(ctx: core.Context, specs: tuple[Spec, ...], audit_damage: str) -> list[str]:
    """Write mail and audit files for one state: missing, duplicate, legacy, damaged, torn."""
    names = uuids(len(specs))
    crew = ctx.paths.state_dir / "crew"
    (crew / "mail").mkdir(parents=True, exist_ok=True)
    audit: list[bytes] = [b'{"event": "stop"}']
    for uuid, spec in zip(names, specs, strict=True):
        audit += write_mail(crew, uuid, spec)
    tail = {"none": b"", "junk": b"{broken\n", "torn": b'{"kind": "mail"', "list": b"[1]\n"}
    (crew / "events.jsonl").write_bytes(
        b"".join(line + b"\n" for line in audit) + tail[audit_damage]
    )
    return names


def snapshot_tree(ctx: core.Context) -> dict[str, bytes]:
    crew = ctx.paths.state_dir / "crew"
    return {
        str(p.relative_to(crew)): p.read_bytes()
        for p in sorted(crew.rglob("*"))
        if p.suffix == ".jsonl"
    }


def restore(ctx: core.Context, tree: dict[str, bytes]) -> None:
    crew = ctx.paths.state_dir / "crew"
    for path in sorted(crew.rglob("*"), reverse=True):
        if path.suffix == ".jsonl":
            path.unlink()
    for name, data in tree.items():
        (crew / name).write_bytes(data)


def run(
    ctx: core.Context,
    names: list[str],
    reconcile: Callable[[core.Context, str], None],
    *,
    skip: bool,
) -> dict[str, str]:
    errors = {}
    for uuid in names:
        if skip and not mailbox._has_mail(ctx, uuid):
            continue
        try:
            reconcile(ctx, uuid)
        except CcError as error:
            errors[uuid] = f"{type(error).__name__}: {error}"
    return errors


def states() -> Iterator[tuple[tuple[Spec, ...], str]]:
    for index, specs in enumerate(itertools.product(SPECS, repeat=2)):
        if index % 3:
            continue
        for damage in AUDIT_DAMAGE:
            if damage == "none" or index % 5 == 0:
                yield specs, damage
    for index, specs in enumerate(itertools.product(SPECS, repeat=3)):
        if index % 700 == 0:
            yield specs, "none"


@pytest.mark.parametrize(("specs", "damage"), list(states()))
def test_reconcile_repairs_and_errors_match_the_old_code(
    ctx: core.Context, specs: tuple[Spec, ...], damage: str
) -> None:
    names = generate(ctx, specs, damage)
    before = snapshot_tree(ctx)
    with keepalive.crew_events_lock(ctx.paths):
        old_errors = run(ctx, names, old_reconcile, skip=False)
        old_tree = snapshot_tree(ctx)
        restore(ctx, before)
        # Called alone (a send, an inbox): a full read each time, as before.
        assert run(ctx, names, mailbox._reconcile, skip=False) == old_errors
        assert snapshot_tree(ctx) == old_tree
        restore(ctx, before)
        # The pass: one shared view, and no look at a conversation without mail.
        with auditlog.scope(ctx):
            new_errors = run(ctx, names, mailbox._reconcile, skip=True)
        new_tree = snapshot_tree(ctx)
    skipped = [n for n in names if not mailbox._has_mail(ctx, n)]
    assert new_errors == {k: v for k, v in old_errors.items() if k not in skipped}
    # The same audit log; the old code also made an empty mailbox file where there was none.
    assert new_tree.get("events.jsonl") == old_tree.get("events.jsonl")
    assert new_tree == {
        k: v for k, v in old_tree.items() if k in before or not k.startswith("mail/") or v
    }


def test_a_pass_reads_and_decodes_the_log_once(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300 conversations and 10,000 events: the log is read once, whatever the conversations."""
    setup_mail(ctx, fake_claude, monkeypatch)
    names = uuids(300)
    crew = ctx.paths.state_dir / "crew"
    (crew / "mail").mkdir(parents=True, exist_ok=True)
    audit = [json.dumps({"event": "stop", "n": i}) for i in range(9_980)]
    for uuid in names[:20]:  # a few have mail, and its audit lines
        mail = message(uuid, 0)
        (crew / "mail" / f"{uuid}.jsonl").write_text(json.dumps(mail) + "\n")
        audit.append(json.dumps(mailbox._audit_record({**mail, "session": uuid})))
    (crew / "events.jsonl").write_text("".join(line + "\n" for line in audit))
    monkeypatch.setattr(mailbox.sessions, "read", lambda _paths: dict.fromkeys(names, record()))
    seen: list[auditlog.AuditLog] = []
    original = auditlog.scope

    @contextmanager
    def spy(spied: core.Context) -> Generator[auditlog.AuditLog]:
        with original(spied) as log:
            seen.append(log)
            yield log

    monkeypatch.setattr(auditlog, "scope", spy)
    size = (crew / "events.jsonl").stat().st_size
    mailbox.retry(ctx, time.time())
    # Each line was decoded once, and so were the 20 `stored` lines the pass itself wrote.
    final = (crew / "events.jsonl").stat().st_size
    assert (seen[0].decoded, seen[0].reads) == (10_020, final)
    assert final > size


def mail_lines(ctx: core.Context) -> Counter[str]:
    """How many audit lines each mail record has, by the record's id and session."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    return Counter(
        f"{e['session']}/{e['id']}/{e['record_kind']}" for e in events if e["kind"] == "mail"
    )


def test_mail_written_by_another_process_during_a_pass_is_neither_lost_nor_doubled(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between two conversations the locks are free: a send lands whole, another one is torn."""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for uuid in ids:
        mailbox._append(mailbox._path(ctx, uuid), message(uuid, 0))  # an interrupted send each
    others = [str(UUID(int=900 + i)) for i in range(2)]
    steps = iter(range(2))
    real = mailbox._retry_recipient

    def meanwhile(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)  # type: ignore[arg-type] the spy forwards what it was given
        step = next(steps, None)
        if step is None:
            return
        with keepalive.crew_events_lock(ctx.paths):
            mail = message(others[step], 1)
            mailbox._append(mailbox._path(ctx, others[step]), mail)  # the mail line first
            if step == 0:  # the whole send; the other one stops before its audit line
                mailbox._audit(ctx, {**mail, "session": others[step]})

    monkeypatch.setattr(mailbox, "_retry_recipient", meanwhile)
    monkeypatch.setattr(mailbox.sessions, "read", lambda _p: {k: record() for k in [*ids, *others]})
    mailbox.retry(ctx, time.time())
    mailbox.retry(ctx, time.time())  # the next pass completes the torn one
    counts = mail_lines(ctx)
    expected = {f"{u}/m0/message" for u in ids} | {f"{u}/m1/message" for u in others}
    assert set(counts) >= expected
    assert all(counts[key] == 1 for key in expected)


def test_one_unreadable_mailbox_does_not_stop_the_others(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for uuid in ids:
        mailbox._append(mailbox._path(ctx, uuid), message(uuid, 0))
    mailbox._path(ctx, ids[0]).write_bytes(b"{broken\n")
    with pytest.raises(CcError, match=ids[0]):
        mailbox.retry(ctx, time.time())
    counts = mail_lines(ctx)
    assert counts[f"{ids[1]}/m0/message"] == counts[f"{ids[2]}/m0/message"] == 1


def refused_text(sent: list[int]) -> Callable[..., object]:
    def send(_ctx: core.Context, _uuid: str, _request: core.SendRequest) -> core.SendResult:
        sent.append(1)
        msg = "a terminal is attached to this session"
        raise CcError(msg)

    return send


def test_a_message_the_gate_keeps_refusing_does_not_add_lines_on_every_try(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each try wrote an intent line and a refusal line, to the mailbox and the audit log."""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], status="idle")
    tries: list[int] = []
    monkeypatch.setattr(core, "send_message", refused_text(tries))
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[1], "hello", "queue")
    start = time.time()
    clock = [start]
    monkeypatch.setattr(
        mailbox, "_now", lambda: datetime.fromtimestamp(clock[0], tz=UTC).isoformat()
    )
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    for tick in range(240):  # an hour of passes, 15 seconds apart
        clock[0] = start + 15 * tick
        mailbox.retry(ctx, clock[0])
    assert len(tries) < 25  # it was 240
    assert len(audit.read_text().splitlines()) < 60
    # The terminal goes away: the next try after the wait pastes it.
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    clock[0] = start + 15 * 240 + 300
    mailbox.retry(ctx, clock[0])
    assert len(sent) == 1


def test_a_different_refusal_is_tried_at_once(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], status="idle")
    texts = iter(["first", "second", "second", "second"])

    def send(_ctx: core.Context, _uuid: str, _request: core.SendRequest) -> core.SendResult:
        raise CcError(next(texts))

    monkeypatch.setattr(core, "send_message", send)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[1], "hello", "queue")
    now = time.time()
    for tick in range(3):
        mailbox.retry(ctx, now + tick)
    details = [
        r["detail"] for r in mailbox._read(ctx, ids[1]) if str(r.get("detail")).startswith("gate")
    ]
    assert details == ["gate refused: first", "gate refused: second", "gate refused: second"]
