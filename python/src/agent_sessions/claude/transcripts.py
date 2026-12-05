"""Resumable interactive sessions cc did not start, from Claude's transcripts, read-only and cached.

`~/.claude/projects/<encoded cwd>/<uuid>.jsonl` is large (gigabytes here), so only the head and the
tail of each file are read: the head carries the first user message, the cwd and any
`custom-title`; the tail carries the last timestamp. Results are cached in `~/.cache/cc/
transcripts.json` keyed on `(path, mtime, size)`, so an unchanged file costs one `stat` (spec §6,
F11). Only `list --all` and `resume` read them; completion never does.
"""

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_sessions.claude.state import UUID

HEAD_BYTES = 64 * 1024
TAIL_BYTES = 64 * 1024
CACHE_VERSION = 1
_TIMESTAMP_RE = re.compile(r'"timestamp":\s*"([^"]+)"')


@dataclass(frozen=True)
class Transcript:
    """What cc knows about one transcript without reading the middle of it."""

    session_id: str
    path: str
    project: str  # the encoded project directory name
    cwd: str
    name: str  # a `custom-title`, else ""
    first_message: str
    last_activity: str  # ISO timestamp from the tail, or ""
    mtime: float
    size: int


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                return item["text"]
    return ""


def _records(chunk: bytes) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for raw in chunk.split(b"\n"):
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def parse_transcript(path: Path, head: bytes, tail: bytes) -> Transcript:
    """Build the summary from the two chunks read."""
    cwd = name = first = ""
    for record in _records(head):
        kind = record.get("type")
        if kind == "custom-title":
            name = _text(record.get("customTitle"))  # the latest rename wins
        if not cwd and isinstance(record.get("cwd"), str):
            cwd = record["cwd"]
        if kind == "user" and not first:
            message = record.get("message")
            first = _text(message.get("content")) if isinstance(message, dict) else ""
    for record in _records(tail):
        if record.get("type") == "custom-title":
            name = _text(record.get("customTitle"))  # a rename after the head: the newest one
    timestamps = _TIMESTAMP_RE.findall(tail.decode("utf-8", errors="replace"))
    stat = path.stat()
    return Transcript(
        session_id=path.stem,
        path=str(path),
        project=path.parent.name,
        cwd=cwd,
        name=name.strip(),
        first_message=" ".join(first.split())[:200],
        last_activity=timestamps[-1] if timestamps else "",
        mtime=stat.st_mtime,
        size=stat.st_size,
    )


def read_transcript(path: Path) -> Transcript:
    """Head and tail bytes only, never the whole file."""
    with path.open("rb") as handle:
        head = handle.read(HEAD_BYTES)
        size = path.stat().st_size
        if size > HEAD_BYTES + TAIL_BYTES:
            handle.seek(size - TAIL_BYTES)
            tail = handle.read(TAIL_BYTES)
        else:
            tail = head + handle.read()
    return parse_transcript(path, head, tail)


def _load_cache(cache: Path) -> dict[str, dict[str, object]]:
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def _from_cache(entry: dict[str, object], mtime: float, size: int) -> Transcript | None:
    if entry.get("mtime") != mtime or entry.get("size") != size:
        return None
    try:
        return Transcript(**entry)  # pyrefly: ignore[bad-argument-type] our own JSON, re-validated by the key check
    except TypeError:
        return None


def scan(projects_dir: Path, cache: Path) -> tuple[list[Transcript], int]:
    """Every transcript under `projects_dir`, mostly from the cache. Returns (transcripts, re-read).

    A transcript that cannot be read is skipped, and counted among the re-reads.
    """
    cached = _load_cache(cache)
    found: list[Transcript] = []
    reread = 0
    if not projects_dir.is_dir():
        return found, reread
    for path in sorted(projects_dir.glob("*/*.jsonl")):
        if not UUID.match(path.stem):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entry = cached.get(str(path))
        transcript = _from_cache(entry, stat.st_mtime, stat.st_size) if entry else None
        if transcript is None:
            reread += 1
            try:
                transcript = read_transcript(path)
            except OSError:
                continue
        found.append(transcript)
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": CACHE_VERSION, "entries": {t.path: asdict(t) for t in found}}
    cache.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return found, reread
