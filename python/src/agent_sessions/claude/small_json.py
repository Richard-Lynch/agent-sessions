"""Read one JSON file of Claude's that must never hang or crash the reader.

Claude's files (a job's `state.json`, an account's login file) are read to compare one field. They
are Claude's, so a pipe, a link to one, a huge file or hostile nesting must cost nothing worse than
"no answer". The file is opened without blocking, so a pipe cannot hold the open; what was opened
is checked with `fstat` (not the path, which could change meanwhile); at most `limit` bytes are
read; and anything wrong, a `RecursionError` included, gives `None`. Links are followed: the check
is on what was opened.
"""

import json
import os
import stat
from pathlib import Path

JOB_LIMIT = 1 << 20  # a job's state.json is about 12 KB on a busy machine
LOGIN_LIMIT = 16 << 20  # an account's login file is about 0.5 MB (it keeps every project)


def read_small_json(path: Path, limit: int) -> object | None:
    """The parsed JSON in `path`; `None` for anything wrong with it.

    Missing, not a regular file, over `limit` bytes, not JSON, nested too deeply, unreadable.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError):  # ValueError: a NUL in the path (an odd job id)
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        data = os.read(fd, limit + 1)
        while len(data) <= limit:
            more = os.read(fd, limit + 1 - len(data))
            if not more:
                break
            data += more
        if len(data) > limit:
            return None
        return json.loads(data)
    except Exception:  # ruff: ignore[blind-except] a hostile file is "no answer", whatever it raises
        return None
    finally:
        os.close(fd)
