"""Spec §6: each status-mapping row from a synthetic fixture, and unreadable input stays loud."""

import json

import pytest

from agent_sessions.claude.state import Session, State, parse_agents, sort_key
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import fixture_json


def by_name(sessions: list[Session], name: str, kind: str = "background") -> Session:
    matches = [s for s in sessions if s.name == name and s.kind == kind]
    assert len(matches) == 1, name
    return matches[0]


def test_live_background_statuses_map_one_to_one() -> None:
    sessions = parse_agents(json.dumps(fixture_json("agents_live.json")))
    assert by_name(sessions, "demo").state is State.IDLE
    assert by_name(sessions, "busy-one").state is State.BUSY
    assert by_name(sessions, "waiting-one").state is State.WAITING
    assert by_name(sessions, "shell-one").state is State.SHELL


def test_an_unknown_status_is_unknown_not_guessed() -> None:
    sessions = parse_agents(json.dumps(fixture_json("agents_live.json")))
    assert by_name(sessions, "odd-one").state is State.UNKNOWN
    assert by_name(sessions, "no-status", "interactive").state is State.UNKNOWN


def test_interactive_records_use_the_same_mapping() -> None:
    sessions = parse_agents(json.dumps(fixture_json("agents_live.json")))
    editor = by_name(sessions, "editor-one", "interactive")
    assert editor.state is State.IDLE
    assert not editor.background
    assert editor.id == ""
    assert editor.ref == editor.session_id


def test_ended_background_rows() -> None:
    sessions = parse_agents(json.dumps(fixture_json("agents_all.json")))
    assert by_name(sessions, "sofa").state is State.STOPPED
    assert by_name(sessions, "t1").state is State.FAILED
    assert by_name(sessions, "exited-one").state is State.FAILED
    dead = by_name(sessions, "dead-one")
    assert dead.state is State.DEAD
    assert dead.raw_state == "done"
    assert not dead.live


def test_state_done_with_a_pid_is_decided_by_status() -> None:
    # `state` does not mean what it seems: a session that finished a turn says `done` and is idle.
    sessions = parse_agents(json.dumps(fixture_json("agents_all.json")))
    assert by_name(sessions, "resumed-one").state is State.IDLE


def test_unknown_kind_is_unknown() -> None:
    sessions = parse_agents(json.dumps(fixture_json("agents_all.json")))
    assert by_name(sessions, "cloud-one", "cloud").state is State.UNKNOWN


def test_sort_order_puts_what_needs_you_first() -> None:
    sessions = sorted(parse_agents(json.dumps(fixture_json("agents_all.json"))), key=sort_key)
    states = [s.state for s in sessions]
    assert states[0] is State.WAITING
    assert states.index(State.BUSY) < states.index(State.IDLE)
    assert states.index(State.IDLE) < states.index(State.FAILED)
    assert states.index(State.FAILED) < states.index(State.DEAD) < states.index(State.STOPPED)
    assert states[-1] is State.UNKNOWN
    idle = [s for s in sessions if s.state is State.IDLE]
    assert [s.started_at_ms for s in idle] == sorted(
        (s.started_at_ms or 0 for s in idle), reverse=True
    )


def test_odd_field_types_are_dropped_not_crashed() -> None:
    [session] = parse_agents(
        json.dumps([{"kind": "background", "id": 7, "pid": "12", "status": 3, "startedAt": True}])
    )
    assert session.id == ""
    assert session.pid is None
    assert session.status is None
    assert session.started_at_ms is None
    assert session.state is State.DEAD


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("not json", "did not print JSON"),
        ('{"sessions": []}', "printed a dict, not a list"),
        ("[1]", "entry 0 is not an object"),
    ],
)
def test_unparsable_output_is_unreadable_never_empty(text: str, match: str) -> None:
    with pytest.raises(SourceUnreadableError, match=match):
        parse_agents(text)
