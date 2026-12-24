"""Transcripts: head and tail bytes only, cached on (path, mtime, size)."""

import json
import time
from pathlib import Path

import pytest

from agent_sessions.claude import transcripts
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FIXTURES

SID = "00000000-0000-4000-8000-0000000000aa"


def record(**fields: object) -> str:
    return json.dumps({"sessionId": SID, **fields})


def write_transcript(
    projects: Path, sid: str = SID, *, title: bool = True, filler: int = 0
) -> Path:
    folder = projects / "-home-user-project"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        record(type="permission-mode", permissionMode="default"),
        record(type="custom-title", customTitle="  fix the gallery grid ") if title else "",
        record(
            type="user",
            cwd="/home/user/project",
            timestamp="2026-01-02T10:00:00.000Z",
            message={"role": "user", "content": "please   fix the\ngallery grid"},
        ),
        *(
            record(
                type="assistant",
                timestamp="2026-01-02T10:00:01.000Z",
                message={"content": "x" * 1000},
            )
            for _ in range(filler)
        ),
        "{not json",
        record(type="system", timestamp="2026-01-03T09:30:00.000Z", cwd="/home/user/project"),
    ]
    path = folder / f"{sid}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_parse_reads_title_cwd_first_message_and_last_timestamp(tmp_path: Path) -> None:
    path = write_transcript(tmp_path)
    transcript = transcripts.read_transcript(path)
    assert transcript.session_id == SID
    assert transcript.project == "-home-user-project"
    assert transcript.cwd == "/home/user/project"
    assert transcript.name == "fix the gallery grid"
    assert transcript.first_message == "please fix the gallery grid"
    assert transcript.last_activity == "2026-01-03T09:30:00.000Z"
    assert transcript.size == path.stat().st_size


def test_the_latest_title_wins_even_from_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcripts, "HEAD_BYTES", 2048)
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 512)
    path = write_transcript(tmp_path, filler=40)
    with path.open("a") as out:
        out.write(record(type="custom-title", customTitle="renamed later") + "\n")
    assert transcripts.read_transcript(path).name == "renamed later"


def test_a_large_file_is_read_at_both_ends_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcripts, "HEAD_BYTES", 2048)
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 512)
    path = write_transcript(tmp_path, filler=40)
    assert path.stat().st_size > 4096
    transcript = transcripts.read_transcript(path)
    assert transcript.name == "fix the gallery grid"
    assert transcript.last_activity == "2026-01-03T09:30:00.000Z"


def test_list_content_and_missing_title(tmp_path: Path) -> None:
    path = write_transcript(tmp_path, title=False)
    text = path.read_text().replace(
        '"content": "please   fix the\\ngallery grid"',
        '"content": [{"type": "text", "text": "hello"}]',
    )
    path.write_text(text)
    transcript = transcripts.read_transcript(path)
    assert transcript.name == ""
    assert transcript.first_message == "hello"


def test_scan_uses_the_cache_until_the_file_changes(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "cache" / "transcripts.json"
    write_transcript(projects)
    (projects / "-home-user-project" / "notes.jsonl").write_text("{}\n")  # not a uuid: ignored
    found, reread, _ = transcripts.scan(projects, cache)
    assert [t.session_id for t in found] == [SID]
    assert reread == 1
    assert cache.exists()
    found, reread, _ = transcripts.scan(projects, cache)
    assert reread == 0
    assert found[0].name == "fix the gallery grid"
    path = write_transcript(projects, filler=3)  # size changes
    found, reread, _ = transcripts.scan(projects, cache)
    assert reread == 1
    assert found[0].size == path.stat().st_size


def test_scan_tolerates_a_bad_cache_and_a_missing_directory(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    assert transcripts.scan(projects, cache) == ([], 0, [])
    write_transcript(projects)
    cache.write_text("not json")
    assert transcripts.scan(projects, cache)[1] == 1
    cache.write_text(json.dumps({"version": 99, "entries": {}}))
    assert transcripts.scan(projects, cache)[1] == 1
    data = json.loads(cache.read_text())
    data["entries"][next(iter(data["entries"]))]["bogus"] = 1  # a stale shape: re-read, not crash
    cache.write_text(json.dumps(data))
    assert transcripts.scan(projects, cache)[1] == 1


# --- the agent's and the user's last messages (issue #57) -----------------------------------------


def stamp(minute: int) -> str:
    return f"2026-01-04T10:{minute:02d}:00.000Z"


def agent(minute: int, *blocks: str) -> str:
    content = [{"type": kind, "text": "x"} for kind in blocks]
    return record(type="assistant", timestamp=stamp(minute), message={"content": content})


def user(minute: int, content: object = "hi", **fields: object) -> str:
    return record(type="user", timestamp=stamp(minute), message={"content": content}, **fields)


def write_lines(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_an_agent_message_needs_text_and_a_user_message_a_person(tmp_path: Path) -> None:
    path = write_lines(
        tmp_path,
        [
            user(1, promptSource="typed"),
            agent(2, "thinking", "text"),
            user(3, "queued while busy", promptSource="queued"),
            agent(4, "thinking"),  # thinking only: not a reply
            agent(5, "tool_use"),  # a tool call only: not a reply
            user(6, [{"type": "tool_result", "content": "ok"}], promptSource="typed"),
            user(7, "<command-name>", promptSource="typed", isMeta=True),
            user(8, "a task finished", promptSource="system"),
            user(9, "no source at all"),
            record(type="system", timestamp=stamp(10)),
        ],
    )
    transcript = transcripts.read_transcript(path)
    assert transcript.last_agent_at == stamp(2)
    assert transcript.last_user_at == stamp(3)
    assert transcript.last_activity == stamp(10)


def test_a_typed_prompt_after_the_reply_is_the_newest(tmp_path: Path) -> None:
    path = write_lines(tmp_path, [agent(1, "text"), user(2, promptSource="typed")])
    transcript = transcripts.read_transcript(path)
    assert (transcript.last_agent_at, transcript.last_user_at) == (stamp(1), stamp(2))


def test_a_string_reply_counts_and_an_empty_one_does_not(tmp_path: Path) -> None:
    lines = [
        record(type="assistant", timestamp=stamp(1), message={"content": "plain text"}),
        record(type="assistant", timestamp=stamp(2), message={"content": ""}),
        record(type="assistant", timestamp=stamp(3)),
    ]
    assert transcripts.read_transcript(write_lines(tmp_path, lines)).last_agent_at == stamp(1)


def test_none_found_leaves_both_empty(tmp_path: Path) -> None:
    path = write_lines(tmp_path, [agent(1, "tool_use"), user(2, promptSource="system")])
    transcript = transcripts.read_transcript(path)
    assert (transcript.last_agent_at, transcript.last_user_at) == ("", "")


def _padding(count: int) -> list[str]:
    return [agent(30, "tool_use") + " " * 900 for _ in range(count)]


def test_messages_before_the_tail_are_found_by_reading_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcripts, "HEAD_BYTES", 1024)
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 1000)  # chunks cut records mid-line
    monkeypatch.setattr(transcripts, "BACK_BYTES", 64 * 1024)
    path = write_lines(
        tmp_path,
        [*_padding(5), user(1, promptSource="typed"), agent(2, "text"), *_padding(20)],
    )
    assert path.stat().st_size > 20 * 1000
    transcript = transcripts.read_transcript(path)
    assert (transcript.last_agent_at, transcript.last_user_at) == (stamp(2), stamp(1))


def test_reading_back_stops_at_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transcripts, "HEAD_BYTES", 1024)
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 1000)
    monkeypatch.setattr(transcripts, "BACK_BYTES", 8 * 1000)
    path = write_lines(
        tmp_path, [*_padding(3), user(1, promptSource="typed"), agent(2, "text"), *_padding(12)]
    )
    reads: list[int] = []
    original = transcripts.message_times

    def counted(chunk: bytes) -> tuple[str, str]:
        reads.append(len(chunk))
        return original(chunk)

    monkeypatch.setattr(transcripts, "message_times", counted)
    transcript = transcripts.read_transcript(path)
    assert (transcript.last_agent_at, transcript.last_user_at) == ("", "")
    assert len(reads) == 8  # the tail, then seven earlier chunks: 8 x 1000 bytes in all
    assert sum(reads) <= 8 * 1000


def test_the_times_round_trip_through_the_cache(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    path = write_transcript(projects)
    with path.open("a") as out:
        out.write(agent(1, "text") + "\n" + user(2, promptSource="queued") + "\n")
    first, reread, _ = transcripts.scan(projects, cache)
    assert reread == 1
    again, reread, _ = transcripts.scan(projects, cache)
    assert reread == 0
    assert again == first
    assert (again[0].last_agent_at, again[0].last_user_at) == (stamp(1), stamp(2))


def test_an_old_cache_version_is_read_again(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    write_transcript(projects)
    transcripts.scan(projects, cache)
    data = json.loads(cache.read_text())
    data["version"] = 1
    cache.write_text(json.dumps(data))
    assert transcripts.scan(projects, cache)[1] == 1


def test_lookup_finds_a_session_by_its_cwd_or_anywhere(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    path = write_transcript(projects)  # under -home-user-project
    other = "00000000-0000-4000-8000-0000000000bb"
    moved = projects / "-elsewhere" / f"{other}.jsonl"
    moved.parent.mkdir()
    moved.write_text(agent(3, "text") + "\n")
    found = transcripts.lookup(
        projects,
        cache,
        {SID: "/home/user/project", other: "/a/cwd/renamed", "not-a-uuid": "/x"},
    )
    assert sorted(found) == sorted([SID, other])
    assert found[SID].path == str(path)
    assert found[other].last_agent_at == stamp(3)
    cached = json.loads(cache.read_text())["entries"]
    assert sorted(cached) == sorted([str(path), str(moved)])
    # A second lookup is served from the cache without writing it again.
    before = cache.stat().st_mtime_ns
    assert transcripts.lookup(projects, cache, {SID: "/home/user/project"}) == {SID: found[SID]}
    assert cache.stat().st_mtime_ns == before
    assert transcripts.lookup(projects, cache, {}) == {}
    assert transcripts.lookup(tmp_path / "missing", cache, {SID: ""}) == {}
    assert transcripts.lookup(projects, cache, {"00000000-0000-4000-8000-0000000000cc": ""}) == {}


def test_lookup_skips_an_unreadable_transcript(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    path = write_transcript(projects)
    path.chmod(0)
    try:
        assert transcripts.lookup(projects, cache, {SID: "/home/user/project"}) == {}
    finally:
        path.chmod(0o600)
    assert not cache.exists()


def test_a_failed_cache_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "cache" / "transcripts.json"
    write_transcript(projects)

    def refuse(self: Path, target: Path) -> Path:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(OSError, match="disk full"):
        transcripts.scan(projects, cache)
    assert list(cache.parent.iterdir()) == []


def test_api_errors_are_not_agent_replies(tmp_path: Path) -> None:
    error = {"content": [{"type": "text", "text": "API Error: 529"}]}
    lines = [
        agent(1, "text"),
        record(type="assistant", timestamp=stamp(2), isApiErrorMessage=True, message=error),
        record(type="assistant", timestamp=stamp(3), message={**error, "model": "<synthetic>"}),
    ]
    assert transcripts.read_transcript(write_lines(tmp_path, lines)).last_agent_at == stamp(1)


def test_a_typed_slash_command_is_a_user_message(tmp_path: Path) -> None:
    lines = [
        user(1, promptSource="typed"),
        user(2, "<command-name>/compact</command-name>", origin={"kind": "human"}),
        user(3, "a teammate wrote", origin={"kind": "agent"}),
    ]
    assert transcripts.read_transcript(write_lines(tmp_path, lines)).last_user_at == stamp(2)


def _grow(path: Path, lines: list[str]) -> None:
    with path.open("a") as out:
        out.write("".join(line + "\n" for line in lines))


def test_a_grown_file_is_searched_only_where_it_grew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt beyond the first read's reach stays found once seen; growth is all that is read."""
    monkeypatch.setattr(transcripts, "HEAD_BYTES", 1024)
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 1000)
    monkeypatch.setattr(transcripts, "BACK_BYTES", 64 * 1024)
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    folder = projects / "-p"
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    _grow(path, [*_padding(3), user(1, promptSource="typed"), agent(2, "text"), *_padding(20)])
    first = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (first.last_agent_at, first.last_user_at) == (stamp(2), stamp(1))
    # It grows far past BACK_BYTES with tool calls only: a fresh read would find nothing.
    _grow(path, _padding(100))
    assert path.stat().st_size - first.size > 64 * 1024
    fresh = transcripts.read_transcript(path)
    assert (fresh.last_agent_at, fresh.last_user_at) == ("", "")
    reads: list[int] = []
    original = transcripts.message_times

    def counted(chunk: bytes) -> tuple[str, str]:
        reads.append(len(chunk))
        return original(chunk)

    monkeypatch.setattr(transcripts, "message_times", counted)
    grown = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (grown.last_agent_at, grown.last_user_at) == (stamp(2), stamp(1))  # kept
    assert sum(reads) <= grown.size - first.size + 2 * 1000  # the new bytes, not the old
    assert grown.size == path.stat().st_size
    # A new reply in the growth is found, and the older prompt is kept.
    _grow(path, [agent(40, "text"), *_padding(2)])
    again = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (again.last_agent_at, again.last_user_at) == (stamp(40), stamp(1))
    # The first record of the growth, right where the cached bytes ended, is read whole.
    _grow(path, [user(41, promptSource="typed")])
    assert transcripts.lookup(projects, cache, {SID: "/p"})[SID].last_user_at == stamp(41)


def test_a_shrunk_file_is_read_afresh(tmp_path: Path) -> None:
    path = write_lines(tmp_path, [user(1, promptSource="typed"), agent(2, "text")])
    before = transcripts.read_transcript(path)
    write_lines(tmp_path, [agent(3, "tool_use")])
    after = transcripts.read_transcript(path, before)
    assert (after.last_agent_at, after.last_user_at) == ("", "")


def test_a_conversation_with_no_transcript_is_not_searched_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    (projects / "-somewhere").mkdir(parents=True)
    globs: list[Path] = []
    original = transcripts._project_dirs

    def counted(folder: Path) -> list[Path]:
        globs.append(folder)
        return original(folder)

    monkeypatch.setattr(transcripts, "_project_dirs", counted)
    gone = "00000000-0000-4000-8000-0000000000dd"
    assert transcripts.lookup(projects, cache, {gone: "/x"}, now=1000.0) == {}
    assert transcripts.lookup(projects, cache, {gone: "/x"}, now=1001.0) == {}
    assert len(globs) == 1  # the second list did not search every folder
    assert (
        transcripts.lookup(projects, cache, {gone: "/x"}, now=1000.0 + transcripts.MISSING_TTL)
        == {}
    )
    assert len(globs) == 2  # after MISSING_TTL it is searched again
    # Its transcript appears under the encoded cwd: found at once, and no longer missing.
    (projects / "-x").mkdir()
    (projects / "-x" / f"{gone}.jsonl").write_text(agent(5, "text") + "\n")
    assert transcripts.lookup(projects, cache, {gone: "/x"}, now=4602.0)[gone].last_agent_at
    assert json.loads(cache.read_text())["missing"] == {}
    # Moved elsewhere later: the cache knows where it was and looks there first.
    assert transcripts.lookup(projects, cache, {gone: "/elsewhere"}, now=4603.0)


def test_a_bad_or_stale_missing_table_is_pruned(tmp_path: Path) -> None:
    cache = tmp_path / "transcripts.json"
    fresh = time.time()
    missing = {"a": "x", "b": 1, "c": fresh}  # not a time; long expired; recent
    cache.write_text(json.dumps({"version": transcripts.CACHE_VERSION, "missing": missing}))
    projects = tmp_path / "projects"
    write_transcript(projects)
    transcripts.scan(projects, cache)
    assert json.loads(cache.read_text())["missing"] == {"c": fresh}


def test_a_line_cut_by_the_earlier_read_is_read_whole_later(tmp_path: Path) -> None:
    """The earlier read caught Claude half-way through writing the newest prompt."""
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    folder = projects / "-p"
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    prompt = user(7, "the newest prompt", promptSource="typed")
    _grow(path, [user(1, promptSource="typed"), agent(2, "text")])
    with path.open("a") as out:
        out.write(prompt[: len(prompt) // 2])  # cut inside the prompt's line
    first = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert first.last_user_at == stamp(1)
    assert first.covered is not None
    assert first.covered < first.size  # the cut line is not covered
    with path.open("a") as out:
        out.write(prompt[len(prompt) // 2 :] + "\n")
    _grow(path, _padding(80))  # more than a 64 KiB tail of tool calls after it
    assert path.stat().st_size - first.size > 64 * 1024
    later = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (later.last_agent_at, later.last_user_at) == (stamp(2), stamp(7))
    assert later.covered == later.size


def test_a_line_longer_than_the_tail_keeps_what_was_found(tmp_path: Path) -> None:
    """Claude is writing a line longer than the 64 KiB tail: the newest whole line still counts."""
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    folder = projects / "-p"
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    _grow(path, [user(1, promptSource="typed"), agent(2, "text")])
    whole = path.stat().st_size
    long = agent(3, "text").replace('"x"', '"' + "y" * (200 * 1024) + '"')
    with path.open("a") as out:
        out.write(long[: len(long) * 8 // 10])  # 80% of a 200 KiB line, no newline yet
    first = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (first.last_user_at, first.covered) == (stamp(1), whole)  # the newline before it
    with path.open("a") as out:
        out.write(long[len(long) * 8 // 10 : len(long) * 9 // 10])  # 90%: still no newline
    second = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (second.last_user_at, second.covered) == (stamp(1), whole)  # carried forward
    with path.open("a") as out:
        out.write(long[len(long) * 9 // 10 :] + "\n")
    done = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert (done.last_agent_at, done.last_user_at) == (stamp(3), stamp(1))
    assert done.covered == done.size


def test_no_newline_at_all_is_an_unknown_cover(tmp_path: Path) -> None:
    path = tmp_path / f"{SID}.jsonl"
    path.write_text(agent(1, "text"))  # one record, its newline not written yet
    assert transcripts.read_transcript(path).covered is None


def test_a_file_replaced_under_the_same_path_is_read_afresh(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    folder = projects / "-p"
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    _grow(path, [user(1, promptSource="typed"), agent(2, "text")])
    first = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert first.last_user_at == stamp(1)
    other = folder / "other.tmp"
    _grow(other, [agent(3, "text"), *_padding(2)])  # larger, and no prompt at all
    other.replace(path)
    again = transcripts.lookup(projects, cache, {SID: "/p"})[SID]
    assert again.inode != first.inode
    assert (again.last_agent_at, again.last_user_at) == (stamp(3), "")  # nothing kept


# --- the conversation, for the preview -----------------------------------------------------------

TAIL = FIXTURES / "transcript_tail.jsonl"


def test_the_conversation_is_the_peoples_prompts_and_the_agents_replies() -> None:
    turns = transcripts.conversation(TAIL)
    assert [t.role for t in turns] == ["user", "assistant", "user", "assistant"]
    assert turns[0].text == "check the **repo** status"
    # Thinking is left out; two text records of one reply merge; its tool call follows it.
    assert turns[1].text == "Looking at the repo.\n\nFirst the status."
    assert turns[1].tools == ("Bash(git status)",)
    assert turns[2] == transcripts.Turn("user", "and now?")
    assert turns[3].text.startswith("## Done")


def test_a_reply_after_a_tool_call_is_a_turn_of_its_own() -> None:
    def assistant(*content: dict[str, object]) -> bytes:
        return json.dumps({"type": "assistant", "message": {"content": list(content)}}).encode()

    long_arg = "x" * 100
    chunk = b"\n".join(
        [
            assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}),
            assistant({"type": "text", "text": "Read it."}),
            assistant({"type": "tool_use", "name": "Bash", "input": {"command": long_arg}}),
            assistant({"type": "tool_use", "name": "Glob", "input": {"limit": 3}}),
            assistant({"type": "text", "text": "Done."}),
        ]
    )
    turns = transcripts.conversation_turns(chunk)
    assert turns[0] == transcripts.Turn("assistant", "", ("Read(a.py)",))
    assert turns[1].text == "Read it."
    assert turns[1].tools[0] == f"Bash({'x' * 59}…)"
    assert turns[1].tools[1] == "Glob()"
    assert turns[2] == transcripts.Turn("assistant", "Done.")


def test_the_conversation_reads_the_tail_and_further_back_only_when_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcripts, "CONVERSATION_BYTES", 1024)
    monkeypatch.setattr(transcripts, "CONVERSATION_MAX_BYTES", 4096)
    prompt = record(type="user", promptSource="typed", message={"content": "an old prompt"})
    noise = record(type="system", content="y" * 900)
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join([prompt, *[noise] * 2, prompt, *[noise] * 20]) + "\n")
    # Its prompts are more than 4 KiB back: none are found, and the cut first line is dropped.
    assert transcripts.conversation(path) == []
    path.write_text("\n".join([prompt, noise, prompt, *[noise] * 2]) + "\n")
    assert [t.text for t in transcripts.conversation(path)] == ["an old prompt"] * 2
    assert transcripts.conversation(tmp_path / "missing.jsonl") == []


def test_latest_title_is_found_far_from_both_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "t.jsonl"
    filler = record(type="assistant", message={"content": "custom-title " + "x" * 500})
    old, new = (record(type="custom-title", customTitle=t) for t in ("old", " new\x1b  name "))
    path.write_text("\n".join([old, *[filler] * 20, new, *[filler] * 20, "{cut"]))
    for size in (7, 100, 4096, 1024 * 1024):
        monkeypatch.setattr(transcripts, "BACK_BYTES", size)
        assert transcripts.latest_title(path) == "new name"
    path.write_text(filler)
    assert transcripts.latest_title(path) == ""


def test_latest_title_of_a_file_that_cannot_be_read_is_not_none(tmp_path: Path) -> None:
    with pytest.raises(SourceUnreadableError):
        transcripts.latest_title(tmp_path / "missing.jsonl")
