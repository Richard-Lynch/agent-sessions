"""One supervisor pass reads the crew audit log once, and repairs exactly what it used to.

https://github.com/code-is-magic/agent-sessions/issues/293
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
from agent_sessions.errors import CcError, SourceUnreadableError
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
    reads: list[int] = []  # every way the file could be read whole, and the bytes of each
    target = crew / "events.jsonl"
    real_pread, real_read_bytes, real_read_text = os.pread, Path.read_bytes, Path.read_text
    real_path_open = Path.open

    def pread(fd: int, length: int, offset: int) -> bytes:
        reads.append(length)
        return real_pread(fd, length, offset)

    def read_bytes(self: Path) -> bytes:
        reads.append(-1 if self == target else 0)
        return real_read_bytes(self)

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        reads.append(-1 if self == target else 0)
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type] forwarded

    def path_open(self: Path, *args: object, **kwargs: object) -> object:
        reads.append(-1 if self == target else 0)
        return real_path_open(self, *args, **kwargs)  # type: ignore[arg-type] forwarded

    monkeypatch.setattr(os, "pread", pread)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "open", path_open)
    mailbox.retry(ctx, time.time())
    final_size = target.stat().st_size
    assert -1 not in reads  # never read whole by another way
    assert sum(r for r in reads if r > 0) == final_size  # each byte once: the log, then the tails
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
    """Between two conversations the locks are free: a send lands whole, another is torn.

    The other process writes behind the view's back, with its own appends. The torn line is
    refused until it is completed; then it is matched, not written again.
    """
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for uuid in ids:
        mailbox._append(mailbox._path(ctx, uuid), message(uuid, 0))  # an interrupted send each
    others = [str(UUID(int=900 + i)) for i in range(2)]
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    steps = iter(range(2))
    torn: list[bytes] = []
    real = mailbox._retry_recipient

    def meanwhile(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)  # type: ignore[arg-type] the spy forwards what it was given
        step = next(steps, None)
        if step is None:
            return
        with keepalive.crew_events_lock(ctx.paths):
            mail = message(others[step], 1)
            mailbox._append(mailbox._path(ctx, others[step]), mail)  # the mail line first
            event = mailbox._audit_record({**mail, "session": others[step]})
            if step == 0:  # the whole send
                identity.append_audit_locked(ctx, event)
            else:  # the other one is mid-write: half of its audit line is there
                line = json.dumps(event).encode() + b"\n"
                torn.append(line[len(line) // 2 :])
                with audit.open("ab") as stream:
                    stream.write(line[: len(line) // 2])

    monkeypatch.setattr(mailbox, "_retry_recipient", meanwhile)
    monkeypatch.setattr(mailbox.sessions, "read", lambda _p: {k: record() for k in [*ids, *others]})
    with pytest.raises(CcError, match="unreadable"):  # the torn line, until it is completed
        mailbox.retry(ctx, time.time())
    with audit.open("ab") as stream:
        stream.write(torn[0])
    mailbox.retry(ctx, time.time())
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


ATTACHED_TEXT = f"a {core.GATE_ATTACHED} node1 in tmux (iTerm, pid 7); the text would land"


def refusing(text: str, tries: list[int]) -> Callable[..., object]:
    def send(_ctx: core.Context, _uuid: str, _request: core.SendRequest) -> core.SendResult:
        tries.append(1)
        raise CcError(text)

    return send


class Hour:
    """An hour of passes 15 seconds apart over one stuck message, on a clock the test sets."""

    def __init__(
        self, ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, self.ids = setup_mail(ctx, fake_claude, monkeypatch)
        live[1] = replace(live[1], status="idle")
        self.ctx = ctx
        self.tries: list[int] = []
        self.start = time.time()
        self.clock = self.start
        monkeypatch.setattr(
            mailbox, "_now", lambda: datetime.fromtimestamp(self.clock, tz=UTC).isoformat()
        )
        self.monkeypatch = monkeypatch

    def refuse(self, text: str) -> None:
        self.monkeypatch.setattr(core, "send_message", refusing(text, self.tries))

    def send(self) -> None:
        mailbox.send(self.ctx, identity.Caller(None, "cli", "env"), self.ids[1], "hi", "queue")

    def passes(self, count: int) -> None:
        for _ in range(count):
            mailbox.retry(self.ctx, self.clock)
            self.clock += 15

    def lines(self) -> int:
        return len((self.ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines())


def attached_reading(monkeypatch: pytest.MonkeyPatch, answer: bool | None) -> list[int]:
    """What the shared reading says about every recipient; the calls it was asked."""
    asked: list[int] = []

    def attached(_self: mailbox.Attachments, _session: core.Session) -> bool | None:
        asked.append(1)
        return answer

    monkeypatch.setattr(mailbox.Attachments, "attached", attached)
    return asked


@pytest.mark.parametrize(
    ("text", "most_tries"),
    [
        ("not sending: the session shows a prompt", 65),  # clears by itself: at most a minute
        (
            f"not sending: the {core.GATE_INPUT_TEXT} ('x'); never cleared",
            20,
        ),  # needs someone: five
    ],
)
def test_a_message_the_gate_keeps_refusing_waits_as_long_as_its_refusal_needs(
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    most_tries: int,
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    hour.refuse(text)
    hour.send()
    hour.passes(240)
    assert len(hour.tries) <= most_tries  # it was 240
    assert hour.lines() <= 2 * most_tries + 5


def test_attached_for_an_hour_adds_no_line_after_the_first_few(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    asked = attached_reading(monkeypatch, True)
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(4)
    lines = hour.lines()
    hour.passes(236)
    assert hour.lines() == lines  # nothing written while it stays attached
    assert len(hour.tries) == 2  # the first refusal at send, the second at the next pass
    assert len(asked) == 239  # one question each pass once it was refused twice


def test_a_detached_terminal_is_tried_on_the_next_pass(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    attached_reading(monkeypatch, True)
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(100)
    before = len(hour.tries)
    attached_reading(monkeypatch, False)
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    hour.passes(1)  # the very next pass: no wait
    assert (before, len(sent)) == (2, 1)


def test_a_reading_that_fails_falls_back_to_the_wait(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    attached_reading(monkeypatch, None)
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(240)
    assert len(hour.tries) < 25
    assert hour.lines() < 60


def test_attached_again_between_the_check_and_the_gate_pastes_nothing(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    attached_reading(monkeypatch, False)  # the reading is out of date: the gate still refuses
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(1)
    lines = hour.lines()
    hour.passes(1)
    assert hour.lines() - lines == 2  # one try: its intent line and its refusal line, as ever
    assert len(hour.tries) == 3
    assert fake_claude.typed() == b""


def test_the_reading_is_made_once_a_pass_and_only_when_a_message_waits_for_it(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    reads: list[int] = []
    monkeypatch.setattr(mailbox.Attachments, "_tmux", lambda self: reads.append(1) or {})
    monkeypatch.setattr(mailbox.Attachments, "_ps", lambda self: reads.append(1) or {})
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(1)  # the second refusal: nothing waits yet
    assert reads == []
    hour.passes(3)  # waits: one reading a pass, however many recipients ask
    assert len(reads) == 3


def test_what_each_refusal_waits() -> None:
    wait = mailbox._refusal_wait
    assert [
        wait("gate refused: not sending: the session shows a prompt", n) for n in (2, 3, 9)
    ] == [
        30,
        60,
        60,
    ]
    assert wait(f"gate refused: x {core.GATE_KEEPALIVE} 'k'; --force sends anyway", 9) == 300
    assert wait(f"gate refused: not sending: the {core.GATE_INPUT_TEXT} ('x')", 9) == 300
    assert wait(f"gate refused: x (a transcript {core.GATE_COPIED}?)", 9) == 300
    assert wait("gate refused: cannot tell whether a terminal is attached (ps)", 9) == 60
    assert wait(f"gate refused: a {core.GATE_ATTACHED} x in tmux", 9) == 300  # no reading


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


def test_the_gate_sentences_are_built_from_the_phrases_the_wait_is_chosen_by() -> None:
    """Rewording a send refusal in core.py moves the phrase with it; the wait follows."""
    source = Path(core.__file__).read_text()
    for name, uses in (
        ("GATE_ATTACHED", 2),
        ("GATE_KEEPALIVE", 1),
        ("GATE_INPUT_TEXT", 2),
        ("GATE_COPIED", 2),
    ):
        assert source.count("{" + name + "}") == uses, name


def test_turning_while_attached_on_ends_the_wait_for_a_terminal(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `[send] while_attached` the gate sends into the attached terminal's view."""
    hour = Hour(ctx, fake_claude, monkeypatch)
    attached_reading(monkeypatch, True)
    hour.refuse(ATTACHED_TEXT)
    hour.send()
    hour.passes(10)
    assert len(hour.tries) == 2  # waiting for the terminal to leave
    send = replace(ctx.config.send, while_attached=True)
    hour.ctx = replace(ctx, config=replace(ctx.config, send=send))
    hour.passes(1)
    assert len(hour.tries) == 3  # the next pass asks the gate, which now decides


def test_a_clock_set_back_does_not_hold_a_message(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = Hour(ctx, fake_claude, monkeypatch)
    hour.refuse("not sending: the session shows a prompt")
    hour.send()
    hour.passes(40)  # refused at later and later times, waiting a minute between tries
    tries = len(hour.tries)
    hour.clock -= 3600  # the clock is set back an hour
    hour.passes(1)
    assert len(hour.tries) == tries + 1  # not held until the clock catches up


def test_an_audit_log_that_cannot_be_opened_is_unreadable_to_a_reader(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    real = os.open

    def opening(candidate: object, *args: object, **kwargs: object) -> int:
        if Path(str(candidate)) == path:
            raise PermissionError
        return real(candidate, *args, **kwargs)  # type: ignore[arg-type] forwarded

    monkeypatch.setattr(os, "open", opening)
    with pytest.raises(SourceUnreadableError):
        auditlog.view(ctx, create=False)
