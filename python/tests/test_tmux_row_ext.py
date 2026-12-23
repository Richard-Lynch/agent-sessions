"""Issue #117: a tmux session `ccs new` started from inside another cc pane listed as external.

Real tmux resolves an untargeted `set-option -p` to the CALLER's pane when the client runs in a
pane of the same server, so the new pane kept no `@agents_uuid` and the caller's took its uuid.
The listing trusted that tag alone. Recorded live: `tmux_panes_issue117.txt` (`list-panes -a -F
PANE_FORMAT` on the agents server) and `agents_issue117.json` (`claude agents --json`). Scrubbed:
each uuid mapped into the synthetic block and each `agents-<hex>` session renamed to match it, so
the live sessions all share `agents-000000000000`; the caller's pane, in its own tmux session
(`agents-cd93805c0e15`, whose uuid the recording does not hold), carries the a5 tag.
"""

import dataclasses
import json
from pathlib import Path

import pytest

from agent_sessions import core, registry
from agent_sessions.claude import process_tree, tmux
from agent_sessions.claude.state import Session, parse_agents
from tests.conftest import FIXTURES, FakeClaude
from tests.test_tmux_backend import PACE, UUID, agents, start, state

__all__ = ["agents"]  # the fixture, shared with test_tmux_backend

CALLER = "00000000-0000-4000-8000-0000000000c1"
AIS5 = "00000000-0000-4000-8000-0000000000a5"
LEAD = "00000000-0000-4000-8000-0000000000a2"


def recorded() -> tuple[dict[str, Session], dict[int, tmux.Pane]]:
    sessions = parse_agents((FIXTURES / "agents_issue117.json").read_text(), "sub2")
    panes = tmux.parse_panes((FIXTURES / "tmux_panes_issue117.txt").read_text())
    return {s.session_id: s for s in sessions}, {p.pid: p for p in panes if not p.dead}


def test_the_recorded_untagged_pane_is_its_sessions_and_the_mistagged_one_is_not() -> None:
    sessions, by_pid = recorded()
    ais5, lead = sessions[AIS5], sessions[LEAD]
    assert ais5.pid is not None
    assert lead.pid is not None
    assert by_pid[ais5.pid].uuid == ""  # the live case: its pane has no tag
    assert registry.on_agents(ais5, by_pid.get(ais5.pid))
    assert registry.on_agents(lead, by_pid.get(lead.pid))
    # The caller's pane took AIS5's tag, but sits in another tmux session: it is not AIS5's.
    recorded_panes = tmux.parse_panes((FIXTURES / "tmux_panes_issue117.txt").read_text())
    mistagged = next(p for p in recorded_panes if p.uuid == AIS5)
    assert not registry.on_agents(ais5, mistagged)


def panes_of(fake: FakeClaude) -> list[dict[str, object]]:
    panes = state(fake)["panes"]
    assert isinstance(panes, list)
    return panes


def write_panes(fake: FakeClaude, panes: list[dict[str, object]]) -> None:
    path = fake.tools.root / "tmuxstate.json"
    data = json.loads(path.read_text())
    data["panes"] = panes
    path.write_text(json.dumps(data))


def tmux_row(ctx: core.Context) -> core.Row:
    return next(r for r in core.list_sessions(ctx).rows if r.session.session_id == UUID)


def test_ccs_new_from_inside_a_cc_pane_tags_the_new_pane_and_lists_it_on_tmux(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    screens = fake_claude.root / "screens"
    (screens / f"{CALLER}.txt").write_text((screens / f"{UUID}.txt").read_text())
    monkeypatch.setattr(core, "mint_uuid", lambda: CALLER)
    start(ctx, agents, name="caller")
    caller_pane = str(panes_of(fake_claude)[0]["id"])
    monkeypatch.setenv("TMUX_PANE", caller_pane)  # `ccs new` typed in the caller's pane
    monkeypatch.setattr(core, "mint_uuid", lambda: UUID)
    start(ctx, agents)
    options: dict[str, dict[str, str]] = {}
    for found in panes_of(fake_claude):
        raw = found["options"]
        assert isinstance(raw, dict)
        options[str(found["id"])] = {str(k): str(v) for k, v in raw.items()}
    new_pane = next(pane for pane in options if pane != caller_pane)
    # each pane keeps its own tag (the label is set by pane id, never on the caller's)
    assert options[caller_pane]["@agents_uuid"] == CALLER
    assert options[new_pane]["@agents_uuid"] == UUID
    assert options[caller_pane]["remain-on-exit"] == options[new_pane]["remain-on-exit"] == "failed"
    row = tmux_row(ctx)
    assert (row.backend, row.where) == ("tmux", "tmux")
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    assert sent.text == "hi"


def test_an_untagged_pane_still_lists_on_tmux_and_send_reaches_it(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    panes = panes_of(fake_claude)
    write_panes(fake_claude, [{**pane, "options": {}} for pane in panes])  # the live ais5 state
    row = tmux_row(ctx)
    assert (row.backend, row.where) == ("tmux", "tmux")
    seen = core.observe(ctx, UUID)
    assert seen.where is core.Where.TMUX
    assert seen.pane is not None
    assert seen.pane.id == panes[0]["id"]
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hi"), PACE)
    assert sent.text == "hi"
    typed = (fake_claude.tools.root / f"tmux_typed_{panes[0]['id']}.txt").read_bytes()
    assert typed == b"\x1b[200~hi\x1b[201~\r"


def test_a_managed_session_whose_pane_is_gone_says_so_and_is_not_external(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    write_panes(fake_claude, [])  # claude still runs; no pane of the agents server is its
    row = tmux_row(ctx)
    assert (row.backend, row.where) == ("tmux", registry.PANE_GONE)


def test_send_wait_idle_by_name_keeps_the_name(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    """`--wait-idle` re-read the row by its `id`, empty for a tmux row: `no session named ''`."""
    start(ctx, agents)
    (listed,) = (fake_claude.root / "interactive").glob("*.json")
    record = json.loads(listed.read_text())
    listed.write_text(json.dumps({**record, "status": "busy"}))

    def turn_ends(seconds: float) -> None:
        del seconds
        listed.write_text(json.dumps({**record, "status": "idle"}))

    pacing = dataclasses.replace(PACE, sleep=turn_ends)
    sent = core.send_message(ctx, "t1", core.SendRequest(text="hi", wait_idle=5), pacing)
    assert sent.text == "hi"


def test_a_tmux_record_resumed_by_hand_in_iterm_says_iterm_not_pane_gone() -> None:
    """Stopped, then `claude --resume` in iTerm: its pane is gone, but it runs in iTerm."""
    sessions, _ = recorded()
    session = dataclasses.replace(sessions[AIS5], pid=300)

    def table(terminal: str) -> process_tree.ProcessTable:
        return process_tree.ProcessTable(
            {
                1: process_tree.Process(1, 0, terminal),
                300: process_tree.Process(300, 1, "claude"),
            }
        )

    assert registry._place(session, table("iTerm2"), {}, {}, ours=True) == "iTerm (external)"
    assert registry._place(session, table("zsh"), {}, {}, ours=True) == registry.PANE_GONE
    assert registry._place(session, None, {}, {}, ours=True) == registry.PANE_GONE


def test_a_live_untagged_pane_beats_an_old_tagged_dead_one(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    (live,) = panes_of(fake_claude)
    old = {**live, "id": "%99", "dead": True, "status": 1, "options": {"@agents_uuid": UUID}}
    write_panes(fake_claude, [old, {**live, "options": {}}])
    seen = core.observe(ctx, UUID)
    assert seen.pane is not None
    assert seen.pane.id == live["id"]


def test_doctor_counts_untagged_and_mistagged_cc_panes_as_managed(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    (live,) = panes_of(fake_claude)
    for options in ({}, {"@agents_uuid": CALLER}):
        write_panes(fake_claude, [{**live, "options": options}])
        text = "\n".join(core.doctor(ctx).lines)
        assert "1 managed session(s), 0 external claude pane(s)" in text
