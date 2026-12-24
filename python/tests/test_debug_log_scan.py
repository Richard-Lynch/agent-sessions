"""`read_bridge` reads a log's bridge lines only, and answers as reading the whole file would.

The oracle is the whole file decoded the way `read_text` did and parsed line by line
(`parse_bridge`). Generated logs cover odd line breaks and bytes, then the ways a log changes.
"""

import random
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions.claude.debug_log import (
    bridge_segments,
    follow_rotation,
    parse_bridge,
    read_bridge,
)

T0 = datetime(2026, 1, 2, 10, 0, tzinfo=UTC).timestamp()
BREAKS = [b"\n", b"\n", b"\n", b"\r\n", b"\r", b"\x0b", b"\x0c", "\u2028".encode(), b"\x85"]
NOISE = [
    b"plain line of no interest",
    b"[DEBUG] Heartbeat sent without a timestamp",
    b"2026-01-02T10:00:01.000Z [DEBUG] handleStateChange state=connected but not the bridge",
    "cr\u00e8me \u2603 \U0001f600 snowman".encode(),
    b"\xff\xfe broken \xc3 bytes \xe2\x82",
    b"",
]


def stamp(rng: random.Random) -> str:
    seconds = rng.choice([0, 5, 20, 40, 60, 600]) + rng.random()
    return datetime.fromtimestamp(T0 + seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def line(rng: random.Random) -> bytes:
    kind = rng.randrange(7)
    if kind == 0:
        return f"{stamp(rng)} [DEBUG] CCRClient: Heartbeat sent".encode()
    if kind == 1:
        state = rng.choice(["ready", "connected", "reconnecting", "failed"])
        return f"{stamp(rng)} [DEBUG] [bridge:repl] handleStateChange state={state}".encode()
    if kind == 2:
        what = rng.choice(["[remote-bridge] Torn down", "[bridge:repl] Hook cleanup"])
        return f"{stamp(rng)} [DEBUG] {what}".encode()
    return rng.choice(NOISE) + rng.choice([b"", b" ", b"\t"]) * rng.randrange(3)


def log(rng: random.Random) -> bytes:
    out = bytearray()
    for _ in range(rng.randrange(0, 60)):
        out += line(rng) + rng.choice(BREAKS)
    if rng.random() < 0.5:  # the last line is still being written: no break at the end
        out += line(rng)
    return bytes(out)


def whole_file(path: Path, since: float) -> object:
    """What reading the whole file gave before: decode as `read_text`, then every line."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    return parse_bridge(text, since)


def changes(rng: random.Random, data: bytes) -> list[bytes]:
    """The ways a log changes: appended anywhere, cut anywhere, emptied, replaced, rewritten."""
    cut = rng.randrange(len(data) + 1)
    flipped = bytearray(data)
    for _ in range(3):
        if flipped:
            flipped[rng.randrange(len(flipped))] = rng.randrange(256)
    return [
        data + log(rng),  # appended whole
        data + line(rng)[: rng.randrange(1, 30)],  # appended mid-line
        data + "\u2603".encode()[:2],  # appended mid-character
        data[:cut],  # truncated (maybe mid-line, mid-character)
        b"",  # emptied
        log(rng),  # replaced by another file
        log(rng) + b"x" * len(data),  # replaced by a larger one
        bytes(flipped),  # rewritten in place, same size
        data[cut:],  # the front gone
    ]


@pytest.mark.parametrize("seed", range(150))
def test_the_answer_is_the_whole_files_through_every_kind_of_change(
    tmp_path: Path, seed: int
) -> None:
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] seeded test data
    path = tmp_path / "log.debug.log"
    since = T0 + rng.choice([0, 10, 30, 100])
    data = log(rng)
    path.write_bytes(data)
    assert read_bridge(path, since) == whole_file(path, since)
    for changed in changes(rng, data):
        path.write_bytes(changed)
        assert read_bridge(path, since) == whole_file(path, since)
        data = changed
    path.unlink()  # removed
    assert read_bridge(path, since) is None
    assert whole_file(path, since) is None


def test_a_rotated_log_answers_as_the_file_at_the_id_does(tmp_path: Path) -> None:
    rng = random.Random(7)  # ruff: ignore[suspicious-non-cryptographic-random-usage] seeded test data
    old, live = log(rng), log(rng) + b"2026-01-02T10:00:01.000Z x handleStateChange state=ready\n"
    (tmp_path / "abcd1234.debug.log").write_bytes(old)
    (tmp_path / "pending-1.debug.log.1").symlink_to("abcd1234.debug.log")
    (tmp_path / "pending-1.debug.log").write_bytes(live)
    assert follow_rotation(tmp_path) == ["abcd1234.debug.log"]
    final = tmp_path / "abcd1234.debug.log"
    assert read_bridge(final) == whole_file(final, 0.0)
    assert read_bridge(final) == parse_bridge(live.decode("utf-8", errors="replace"))
    assert read_bridge(tmp_path / "pending-1.debug.log") == whole_file(final, 0.0)  # the symlink


def test_only_lines_with_a_marker_are_looked_at(tmp_path: Path) -> None:
    """Bytes looked at, not seconds: 5 MB of other lines and a few bridge lines."""
    filler = b"2026-01-02T10:00:00.000Z [DEBUG] something else entirely happened here\n" * 70_000
    mark = b"2026-01-02T10:00:20.000Z [DEBUG] CCRClient: Heartbeat sent\n"
    data = filler + mark + filler + mark
    assert len(data) > 5_000_000
    seen = sum(len(piece) for piece in bridge_segments(data))
    assert seen <= 2 * len(mark)
    path = tmp_path / "big.debug.log"
    path.write_bytes(data)
    bridge = read_bridge(path)
    assert bridge is not None
    assert bridge.lines == 2
    assert bridge.heartbeat == T0 + 20
    assert bridge == whole_file(path, 0.0)


def test_a_log_with_no_line_breaks_is_still_read_whole_and_right() -> None:
    data = b"2026-01-02T10:00:01.000Z x handleStateChange state=connected" + b"\r" * 3
    data += b"2026-01-02T10:00:40.000Z CCRClient: Heartbeat sent"
    assert len(bridge_segments(data)) == 1  # one piece: the work is the whole, the answer the same
    text = data.decode()
    assert parse_bridge(text).heartbeat == T0 + 40
