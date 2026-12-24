"""Claude's transcripts, read-only and cached: sessions cc did not start, and message times.

`~/.claude/projects/<encoded cwd>/<uuid>.jsonl` is large (gigabytes here), so only the head and the
tail of each file are read: the head carries the first user message, the cwd and any
`custom-title`; the tail carries the last timestamp, the agent's last reply and the user's last
message. When the tail has neither of those, earlier chunks are read: back to the bytes the cache
already covers when the file has grown since it was last read, or `BACK_BYTES` from the end on a
first read. Results are cached in `~/.cache/cc/transcripts.json` keyed on `(path, mtime, size)`,
so an unchanged file costs one `stat` and a grown one only its new bytes (spec §6, F11).
`list --all` and `resume` scan every transcript; `list` looks up those of the sessions it shows
(`lookup`); completion never reads them.
"""

import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import BinaryIO

from agent_sessions.claude.state import UUID
from agent_sessions.claude.terminal_text import printable
from agent_sessions.errors import SourceUnreadableError

HEAD_BYTES = 64 * 1024
TAIL_BYTES = 64 * 1024
# How far back from the end a first read looks for the agent's and the user's last messages.
BACK_BYTES = 1024 * 1024
CACHE_VERSION = 5
# A person's prompt: typed at the prompt, or queued while the agent worked. Text `ccs send` types
# into a session is one of these too.
USER_PROMPT_SOURCES = frozenset({"typed", "queued"})
# A record a person sent that has no `promptSource` (a typed slash command): its `origin.kind`.
HUMAN_ORIGIN = "human"
# The model Claude names on a reply it made up itself (an API error), not the agent's.
SYNTHETIC_MODEL = "<synthetic>"
# How long a conversation with no transcript anywhere is not searched for again (`lookup`).
MISSING_TTL = 300.0
_TIMESTAMP_RE = re.compile(r'"timestamp":\s*"([^"]+)"')
_NOT_ALNUM = re.compile(r"[^A-Za-z0-9]")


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
    last_agent_at: str = ""  # ISO timestamp of the agent's last reply with text, or ""
    last_user_at: str = ""  # ISO timestamp of the user's last prompt, or ""
    inode: int = 0  # the file's inode: a file replaced under the same path is read afresh
    # Just past the last newline the read saw: a later read of the grown file starts here, so a
    # line Claude was half-way through writing is read whole next time. None: not known (no
    # newline was seen), so a later read starts afresh.
    covered: int | None = None


@dataclass(frozen=True)
class Cache:
    """The cache file: a summary per transcript path, and conversations with no transcript."""

    entries: dict[str, dict[str, object]]
    missing: dict[str, float]  # session id → when no transcript was found for it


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


def _message(record: dict[str, object]) -> dict[str, object]:
    message = record.get("message")
    return message if isinstance(message, dict) else {}


def _has_block(content: object, kind: str) -> bool:
    return isinstance(content, list) and any(
        isinstance(item, dict) and item.get("type") == kind for item in content
    )


def is_agent_message(record: dict[str, object]) -> bool:
    """An `assistant` record with some text: thinking and tool calls alone are not a reply.

    Nor is a reply Claude made up for an API error (`isApiErrorMessage`, model `<synthetic>`).
    """
    if record.get("type") != "assistant" or record.get("isApiErrorMessage"):
        return False
    message = _message(record)
    if message.get("model") == SYNTHETIC_MODEL:
        return False
    content = message.get("content")
    return bool(content) if isinstance(content, str) else _has_block(content, "text")


def is_user_message(record: dict[str, object]) -> bool:
    """A `user` record a person (or `ccs send`) typed or queued: not meta, not a tool's result.

    Typed with a `promptSource` of `typed` or `queued`, or a slash command (no `promptSource`,
    `origin.kind` human). Transcripts older than `promptSource` have neither, so no user message.
    """
    if record.get("type") != "user" or record.get("isMeta"):
        return False
    origin = record.get("origin")
    human = isinstance(origin, dict) and origin.get("kind") == HUMAN_ORIGIN
    if record.get("promptSource") not in USER_PROMPT_SOURCES and not human:
        return False
    return not _has_block(_message(record).get("content"), "tool_result")


def message_times(chunk: bytes) -> tuple[str, str]:
    """(the agent's last message, the user's last message) timestamps in the chunk, or ""."""
    agent = user = ""
    for record in reversed(_records(chunk)):
        stamp = record.get("timestamp")
        if not isinstance(stamp, str):
            continue
        if not agent and is_agent_message(record):
            agent = stamp
        if not user and is_user_message(record):
            user = stamp
        if agent and user:
            break
    return agent, user


def latest_title(path: Path) -> str:
    """The conversation's newest name (`/rename` appends a `custom-title`), or "" for none.

    Read backwards a chunk at a time, so an early title never stands in for a later one that is
    far from both ends of the file.

    Raises:
        SourceUnreadableError: the file could not be read, so "none" would be a guess.
    """
    try:
        with path.open("rb") as handle:
            pos = handle.seek(0, os.SEEK_END)
            carry = b""  # the start of a line the chunk before it holds the rest of
            while pos:
                start = max(0, pos - BACK_BYTES)
                handle.seek(start)
                data = handle.read(pos - start) + carry
                pos = start
                carry, whole = _split_first_line(data) if start else (b"", data)
                title = _last_title(whole)
                if title:
                    return title
    except OSError as error:
        raise _unreadable(error) from error
    return ""


def _last_title(chunk: bytes) -> str:
    lines = [line for line in chunk.split(b"\n") if b"custom-title" in line]
    for record in reversed(_records(b"\n".join(lines))):
        if record.get("type") == "custom-title":
            title = " ".join(printable(_text(record.get("customTitle"))).split())
            if title:
                return title
    return ""


def _split_first_line(data: bytes) -> tuple[bytes, bytes]:
    """A chunk that starts mid-file: (its first, possibly cut, line; the whole lines after it)."""
    first, _, rest = data.partition(b"\n")
    return first, rest


def _after_newline(data: bytes, start: int) -> int | None:
    """The file offset just past the last newline in `data` (read from `start`), else None."""
    last = data.rfind(b"\n")
    return None if last < 0 else start + last + 1


def _times_back(
    handle: BinaryIO, tail: bytes, tail_start: int, floor: int
) -> tuple[str, str, int | None]:
    """`message_times` of the tail, then of earlier chunks, back to `floor`, while one is missing.

    Also returns the offset just past the newest newline read (None if none was), which is where
    a later read of the grown file starts. Reads backwards `TAIL_BYTES` at a time; the line a
    chunk's start cuts is carried into the chunk before it, so every record is read whole. A
    chunk starting where a line starts (the file's start, or the end of the bytes an earlier read
    covered) has no cut line.
    """
    handle.seek(max(0, tail_start - 1))
    whole = handle.read(1) == b"\n" if tail_start else True
    newest = _after_newline(tail, tail_start)
    carry, rest = (b"", tail) if whole else _split_first_line(tail)
    agent, user = message_times(rest)
    pos = tail_start
    while not (agent and user) and pos > floor:
        start = max(floor, pos - TAIL_BYTES)
        handle.seek(max(0, start - 1))
        before = handle.read(1) if start else b"\n"
        data = handle.read(pos - start) + carry
        pos = start
        if newest is None:  # the carry holds no newline: one in `data` is the chunk's own
            newest = _after_newline(data, start)
        carry, rest = (b"", data) if before == b"\n" else _split_first_line(data)
        earlier_agent, earlier_user = message_times(rest)
        agent, user = agent or earlier_agent, user or earlier_user
    return agent, user, newest


def parse_transcript(
    path: Path, head: bytes, tail: bytes, times: tuple[str, str] | None = None
) -> Transcript:
    """The summary from the two chunks read; `times` are the message times, else the tail's."""
    cwd = name = first = ""
    for record in _records(head):
        kind = record.get("type")
        if kind == "custom-title":
            name = _text(record.get("customTitle"))  # the latest rename wins
        if not cwd and isinstance(record.get("cwd"), str):
            cwd = record["cwd"]
        if kind == "user" and not first:
            first = _text(_message(record).get("content"))
    for record in _records(tail):
        if record.get("type") == "custom-title":
            name = _text(record.get("customTitle"))  # a rename after the head: the newest one
    timestamps = _TIMESTAMP_RE.findall(tail.decode("utf-8", errors="replace"))
    last_agent_at, last_user_at = message_times(tail) if times is None else times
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
        last_agent_at=last_agent_at,
        last_user_at=last_user_at,
        inode=stat.st_ino,
    )


def read_transcript(path: Path, before: Transcript | None = None) -> Transcript:
    """The head and the tail, and further back for the message times; never the whole file.

    `before` is what an earlier read of the same, since grown, file found: only the bytes after
    the last whole line it saw (`covered`) are searched for the message times, and a time not
    among them is kept from it. Otherwise the search goes back `BACK_BYTES` from the end.
    """
    with path.open("rb") as handle:
        head = handle.read(HEAD_BYTES)
        size = path.stat().st_size
        if size > HEAD_BYTES + TAIL_BYTES:
            tail_start = size - TAIL_BYTES
            handle.seek(tail_start)
            tail = handle.read(TAIL_BYTES)
        else:
            tail_start = 0
            tail = head + handle.read()
        inode = os.fstat(handle.fileno()).st_ino
        grown = _grown_from(before, inode, size)
        floor = max(0, size - BACK_BYTES)
        if grown is not None and grown.covered is not None:
            floor = grown.covered
        agent, user, covered = _times_back(handle, tail, tail_start, min(floor, size))
    if grown:
        agent, user = agent or grown.last_agent_at, user or grown.last_user_at
        if covered is None:  # one line, still being written, since the earlier read
            covered = grown.covered
    return replace(parse_transcript(path, head, tail, (agent, user)), covered=covered)


def _grown_from(before: Transcript | None, inode: int, size: int) -> Transcript | None:
    """`before`, when the file now is the same one, grown (or as it was); else None."""
    if before is None or before.covered is None or before.inode != inode or before.size > size:
        return None
    return before


def _load_cache(cache: Path) -> Cache:
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return Cache({}, {})
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return Cache({}, {})
    entries = data.get("entries")
    missing = data.get("missing")
    return Cache(
        entries if isinstance(entries, dict) else {},
        {
            str(k): float(v)
            for k, v in (missing.items() if isinstance(missing, dict) else ())
            if isinstance(v, int | float)
        },
    )


def _entry(transcript: Transcript) -> dict[str, object]:
    return {**asdict(transcript)}


def _recent(missing: dict[str, float], now: float | None = None) -> dict[str, float]:
    """The `missing` entries still within `MISSING_TTL` (the others would be searched anyway)."""
    now = time.time() if now is None else now
    return {sid: at for sid, at in missing.items() if now - at < MISSING_TTL}


def _save_cache(cache: Path, content: Cache) -> None:
    """Write the cache whole, through a temporary file: a concurrent reader never sees half."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"version": CACHE_VERSION, "entries": content.entries, "missing": content.missing},
        indent=1,
    )
    fd, tmp = tempfile.mkstemp(dir=cache.parent, prefix=f".{cache.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(payload)
        Path(tmp).replace(cache)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _transcript_of(entry: dict[str, object]) -> Transcript | None:
    try:
        return Transcript(**entry)  # pyrefly: ignore[bad-argument-type] our own JSON, re-validated by the key check
    except TypeError:
        return None


def _cached_or_read(path: Path, cached: Cache) -> tuple[Transcript | None, bool]:
    """(the transcript, whether it was read rather than cached); None when it cannot be read.

    An unchanged file is the cached summary; a grown one is read from where the cache left off.
    """
    try:
        stat = path.stat()
    except OSError:
        return None, False
    entry = cached.entries.get(str(path))
    before = _transcript_of(entry) if entry else None
    if (
        before is not None
        and before.mtime == stat.st_mtime
        and before.size == stat.st_size
        and before.inode == stat.st_ino
    ):
        return before, False
    try:
        return read_transcript(path, before), True
    except OSError:
        return None, True


def _unreadable(error: OSError) -> SourceUnreadableError:
    msg = f"cannot read transcripts: {error}; repair permissions"
    return SourceUnreadableError(msg)


def _project_dirs(projects_dir: Path) -> list[Path]:
    """Every folder under `projects_dir`, sorted; only a missing `projects_dir` counts as empty.

    Any other failure to read it raises `SourceUnreadableError`, so a folder ccs may not read is
    never mistaken for one with no transcripts.
    """
    try:
        with os.scandir(projects_dir) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise _unreadable(error) from error


def _jsonl_files(folder: Path) -> list[Path]:
    """The `*.jsonl` files in one project folder (one that vanished since it was listed: none)."""
    try:
        with os.scandir(folder) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.name.endswith(".jsonl"))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise _unreadable(error) from error


def find(projects_dir: Path, session_id: str) -> Path | None:
    """The transcript of `session_id` in any project folder, or None when there is none.

    A folder that cannot be read does not hide one in a readable folder.

    Raises:
        SourceUnreadableError: nothing was found and a folder could not be read, so "none" would
            be a guess.
    """
    unreadable: SourceUnreadableError | None = None
    for folder in _project_dirs(projects_dir):
        path = folder / f"{session_id}.jsonl"
        try:
            path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            unreadable = unreadable or _unreadable(error)
            continue
        return path
    if unreadable is not None:
        raise unreadable
    return None


def scan(projects_dir: Path, cache: Path) -> tuple[list[Transcript], int, list[str]]:
    """Every transcript under `projects_dir`, mostly from the cache.

    Returns (transcripts, re-read, what could not be read). A transcript that cannot be read is
    skipped, and counted among the re-reads. A missing `projects_dir` holds none. A folder that
    cannot be listed is reported in the third item and the others are still scanned: one
    unreadable folder never hides the history in the rest.
    """
    cached = _load_cache(cache)
    found: list[Transcript] = []
    reread = 0
    problems: list[str] = []
    try:
        folders = _project_dirs(projects_dir)
    except SourceUnreadableError as error:
        return found, reread, [str(error)]
    paths: list[Path] = []
    for folder in folders:
        try:
            paths.extend(_jsonl_files(folder))
        except SourceUnreadableError as error:
            problems.append(str(error))
    if not paths and not problems and not projects_dir.is_dir():
        return found, reread, problems
    for path in sorted(paths):
        if not UUID.match(path.stem):
            continue
        transcript, was_read = _cached_or_read(path, cached)
        reread += was_read
        if transcript is not None:
            found.append(transcript)
    _save_cache(cache, Cache({t.path: _entry(t) for t in found}, _recent(cached.missing)))
    return found, reread, problems


def transcript_path(
    projects_dir: Path, session_id: str, cwd: str, *, search: bool = True
) -> Path | None:
    """Where Claude keeps a conversation's transcript: under its encoded cwd, else wherever it is.

    Claude names the project folder after the cwd with every character but a letter or a digit
    turned into `-`; a cwd too long for that gets another name, so any folder is searched next
    (unless `search` is False).

    Raises:
        SourceUnreadableError: a folder could not be read, so "no transcript" would be a guess.
    """
    if not UUID.match(session_id):
        return None
    if cwd:
        guess = projects_dir / _NOT_ALNUM.sub("-", cwd) / f"{session_id}.jsonl"
        try:
            guess.stat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as error:
            raise _unreadable(error) from error
        else:
            return guess
    return find(projects_dir, session_id) if search else None


def _locate(
    projects_dir: Path,
    session_id: str,
    cwd: str,
    known: Path | None,
    missing: dict[str, float],
    now: float,
) -> tuple[Path | None, bool, bool]:
    """(where the transcript is, whether every folder was searched, whether one could not be read).

    The place the cache knows is tried first; a conversation found nowhere is not searched for
    again for `MISSING_TTL` (its encoded-cwd folder is still checked).
    """
    try:
        if known is not None and known.is_file():
            return known, False, False
    except OSError:  # Python 3.13: a folder that cannot be entered raises here, not False
        return None, False, True
    missed_at = missing.get(session_id)
    searched = missed_at is None or now - missed_at >= MISSING_TTL
    try:
        return transcript_path(projects_dir, session_id, cwd, search=searched), searched, False
    except SourceUnreadableError:
        return None, searched, True


def lookup(
    projects_dir: Path, cache: Path, wanted: dict[str, str], now: float | None = None
) -> dict[str, Transcript]:
    """The transcripts of the conversations in `wanted` (session id → cwd), mostly from the cache.

    A conversation with no transcript, or one that cannot be read (its folder or its file), is left
    out, and only that one. A transcript the cache already knows is looked for where it was; one
    found nowhere is not searched for again for `MISSING_TTL` (its encoded-cwd folder is still
    checked). The cache keeps its other entries.
    """
    if not wanted or not projects_dir.is_dir():
        return {}
    now = time.time() if now is None else now
    cached = _load_cache(cache)
    known = {
        str(entry.get("session_id")): Path(path)
        for path, entry in cached.entries.items()
        if isinstance(entry, dict)
    }
    found: dict[str, Transcript] = {}
    changed = False
    for session_id, cwd in wanted.items():
        path, searched, unreadable = _locate(
            projects_dir, session_id, cwd, known.get(session_id), cached.missing, now
        )
        if unreadable:
            continue  # this one is left out (not marked missing); the others keep theirs
        if path is None:
            if searched and UUID.match(session_id):
                cached.missing[session_id] = now  # searched everywhere: not again for a while
                changed = True
            continue
        if cached.missing.pop(session_id, None) is not None:
            changed = True
        transcript, was_read = _cached_or_read(path, cached)
        if transcript is None:
            continue
        found[session_id] = transcript
        if was_read:
            cached.entries[transcript.path] = _entry(transcript)
            changed = True
    if changed:
        _save_cache(cache, Cache(cached.entries, _recent(cached.missing, now)))
    return found


# --- the conversation, for the picker's preview ---------------------------------------------------

# The first read of a conversation's tail; it doubles (up to the most) while too few prompts show.
CONVERSATION_BYTES = 256 * 1024
CONVERSATION_MAX_BYTES = 4 * 1024 * 1024
# Enough people's prompts to fill a preview pane: reading further back stops once this many show.
CONVERSATION_PROMPTS = 4
# A tool call's argument, as the preview shows it, is cut to this many characters.
TOOL_ARG_CHARS = 60
USER = "user"
ASSISTANT = "assistant"
# Only these lines are parsed: a record's own `"type"` is written unescaped, while the same text
# inside a string (an API request blob, a tool's result) is escaped, so this skips the bulk cheaply.
_TURN_MARKERS = (b'"type":"user"', b'"type":"assistant"', b'"type": "user"', b'"type": "assistant"')


@dataclass(frozen=True)
class Turn:
    """One step of a conversation: a person's prompt, or the agent's reply and its tool calls.

    An agent's reply is cut at each new piece of text, so each turn is some text and then the
    tools it called before saying anything else (`Bash(git status)`).
    """

    role: str  # USER or ASSISTANT
    text: str
    tools: tuple[str, ...] = ()


def _joined_text(content: object, kind: str = "text") -> str:
    """Every `text` item of a message's content (or the content itself, a string), joined."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        text = item.get("text") if isinstance(item, dict) and item.get("type") == kind else None
        if isinstance(text, str):
            parts.append(text)
    return "\n\n".join(parts)


def _prompt(record: dict[str, object]) -> str:
    """A person's prompt in a `user` record, else "" (meta, a side chain, a tool's result…).

    A record with an `origin` is a person's only when its kind is human; one without (older
    transcripts, `-p` and SDK prompts) is when its text does not start with `<`, which is how
    Claude wraps what it injects (`<task-notification>`, `<command-name>`).
    """
    if record.get("type") != USER or record.get("isMeta") or record.get("isSidechain"):
        return ""
    content = _message(record).get("content")
    if record.get("isCompactSummary") or _has_block(content, "tool_result"):
        return ""
    text = printable(_joined_text(content)).strip()
    origin = record.get("origin")
    if isinstance(origin, dict):
        return text if origin.get("kind") == HUMAN_ORIGIN else ""
    return "" if text.startswith("<") else text


def _tool_call(item: dict[str, object]) -> str:
    """`Bash(git status)`: a tool's name and its first string argument, cut short."""
    name = item.get("name")
    if not isinstance(name, str):
        return ""
    arguments = item.get("input")
    first = ""
    if isinstance(arguments, dict):
        first = next((v for v in arguments.values() if isinstance(v, str)), "")
    first = " ".join(printable(first).split())
    if len(first) > TOOL_ARG_CHARS:
        first = first[: TOOL_ARG_CHARS - 1] + "…"
    return f"{' '.join(printable(name).split())}({first})"


def _agent_turns(turns: list[Turn], record: dict[str, object]) -> None:
    """Add an `assistant` record's text and tool calls to `turns`; thinking is left out."""
    content = _message(record).get("content")
    items: list[object] = [{"type": "text", "text": content}] if isinstance(content, str) else []
    if isinstance(content, list):
        items = list(content)
    for item in items:
        if not isinstance(item, dict):
            continue
        last = turns[-1] if turns and turns[-1].role == ASSISTANT else None
        raw = item.get("text")
        if item.get("type") == "text" and isinstance(raw, str):
            text = printable(raw).strip()
            if not text:
                continue
            if last is not None and not last.tools:
                turns[-1] = replace(last, text=f"{last.text}\n\n{text}".strip())
            else:
                turns.append(Turn(ASSISTANT, text))
        elif item.get("type") == "tool_use":
            call = _tool_call(item)
            if not call:
                continue
            if last is None:
                turns.append(Turn(ASSISTANT, "", (call,)))
            else:
                turns[-1] = replace(last, tools=(*last.tools, call))


def conversation_turns(chunk: bytes) -> list[Turn]:
    """The people's prompts and the agent's replies in `chunk` (whole JSONL lines), in order."""
    turns: list[Turn] = []
    for line in chunk.split(b"\n"):
        if not any(marker in line for marker in _TURN_MARKERS):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") == ASSISTANT:
            if record.get("isSidechain") or record.get("isApiErrorMessage"):
                continue
            _agent_turns(turns, record)
        elif prompt := _prompt(record):
            turns.append(Turn(USER, prompt))
    return turns


def conversation(path: Path, *, max_turns: int = 40) -> list[Turn]:
    """The last turns of the conversation in the transcript at `path`, oldest first.

    Reads the file's tail, `CONVERSATION_BYTES` at first and twice as much each time while fewer
    than `CONVERSATION_PROMPTS` prompts show, up to `CONVERSATION_MAX_BYTES`; a read that starts
    mid-file drops its first, cut, line. An unreadable file has no turns.
    """
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            want = CONVERSATION_BYTES
            while True:
                start = max(0, size - want)
                handle.seek(max(0, start - 1))
                # A read that starts just past a newline starts on a whole line: keep it.
                whole = handle.read(1) == b"\n" if start else True
                data = handle.read(size - start)
                if not whole:
                    data = _split_first_line(data)[1]
                turns = conversation_turns(data)
                prompts = sum(turn.role == USER for turn in turns)
                if not start or prompts >= CONVERSATION_PROMPTS or want >= CONVERSATION_MAX_BYTES:
                    return turns[-max_turns:]
                want *= 2
    except OSError:
        return []
