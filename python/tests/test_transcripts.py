"""Transcripts: head and tail bytes only, cached on (path, mtime, size)."""

import json
from pathlib import Path

import pytest

from agent_sessions.claude import transcripts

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
    found, reread = transcripts.scan(projects, cache)
    assert [t.session_id for t in found] == [SID]
    assert reread == 1
    assert cache.exists()
    found, reread = transcripts.scan(projects, cache)
    assert reread == 0
    assert found[0].name == "fix the gallery grid"
    path = write_transcript(projects, filler=3)  # size changes
    found, reread = transcripts.scan(projects, cache)
    assert reread == 1
    assert found[0].size == path.stat().st_size


def test_scan_tolerates_a_bad_cache_and_a_missing_directory(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    cache = tmp_path / "transcripts.json"
    assert transcripts.scan(projects, cache) == ([], 0)
    write_transcript(projects)
    cache.write_text("not json")
    assert transcripts.scan(projects, cache)[1] == 1
    cache.write_text(json.dumps({"version": 99, "entries": {}}))
    assert transcripts.scan(projects, cache)[1] == 1
    data = json.loads(cache.read_text())
    data["entries"][next(iter(data["entries"]))]["bogus"] = 1  # a stale shape: re-read, not crash
    cache.write_text(json.dumps(data))
    assert transcripts.scan(projects, cache)[1] == 1
