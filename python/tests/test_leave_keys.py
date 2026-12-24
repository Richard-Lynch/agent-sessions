"""Leave gestures are detected without buffering or interpreting pasted input."""

import random

import pytest

from agent_sessions.leave_keys import KeyScanner, Leave


@pytest.mark.parametrize(
    ("key", "forwarded", "leave"),
    [
        (b"\x1a", b"\x1a", Leave.SHELL),
        (b"\x1c", b"\x1a", Leave.VIEW),
        (b"\x1b[122;6u", b"\x1b[122;5u", Leave.VIEW),
        (b"\x1b[90:122;198:2u", b"\x1b[90:122;197:2u", Leave.VIEW),
        (b"\x1b[27;6;122~", b"\x1b[27;5;122~", Leave.VIEW),
        (b"\x1b[92;5u", b"\x1b[122;5u", Leave.VIEW),
        (b"\x1b[27;5;92~", b"\x1b[27;5;122~", Leave.VIEW),
        (b"\x1b[122;6:3u", b"\x1b[122;5:3u", Leave.SHELL),
        (b"\x1b[122;8u", b"\x1b[122;8u", Leave.SHELL),
    ],
)
def test_keys(key: bytes, forwarded: bytes, leave: Leave) -> None:
    scanner = KeyScanner()
    assert scanner.feed(key, 1) == forwarded
    assert scanner.leave(1) is leave


def test_control_c_pair_and_window() -> None:
    scanner = KeyScanner()
    assert scanner.feed(b"\x03", 0) == b"\x03"
    assert scanner.feed(b"\x1b[99;6u", 3) == b"\x1b[99;5u"
    assert scanner.leave(6) is Leave.VIEW
    assert scanner.leave(6.01) is Leave.SHELL
    scanner.feed(b"x", 6)
    assert scanner.leave(6) is Leave.SHELL


def test_release_does_not_count_and_plain_z_clears() -> None:
    scanner = KeyScanner()
    scanner.feed(b"\x03\x1b[99;6:3u", 0)
    assert scanner.leave(0) is Leave.SHELL
    scanner.feed(b"\x1c\x1a", 0)
    assert scanner.leave(0) is Leave.SHELL


@pytest.mark.parametrize(
    "neutral",
    [
        b"\x1b[I",
        b"\x1b[O",
        b"\x1b[<0;2;3M",
        b"\x1b[?1;2c",
        b"\x1b[>4;2m",
        b"\x1b[=1u",
        b"\x1b]title\x07",
        b"\x1bPanswer\x1b\\",
    ],
)
def test_neutral_sequences(neutral: bytes) -> None:
    scanner = KeyScanner()
    scanner.feed(b"\x1c", 0)
    assert scanner.feed(neutral, 1) == neutral
    assert scanner.leave(1) is Leave.VIEW


def test_paste_and_split_key_are_forwarded() -> None:
    scanner = KeyScanner()
    scanner.feed(b"\x1c", 0)
    assert scanner.feed(b"\x1b[200~\x1c", 0) == b"\x1b[200~\x1c"
    assert scanner.feed(b"\x03\x1b[201~", 0) == b"\x03\x1b[201~"
    assert scanner.leave(0) is Leave.SHELL
    assert scanner.feed(b"\x1b[122;", 0) == b"\x1b[122;"
    assert scanner.feed(b"6u", 0) == b"6u"
    assert scanner.leave(0) is Leave.SHELL


def test_random_bytes_never_raise() -> None:
    rng = random.Random(210)  # ruff: ignore[suspicious-non-cryptographic-random-usage] test data
    scanner = KeyScanner()
    for _ in range(1000):
        data = rng.randbytes(rng.randrange(256))
        result = scanner.feed(data, 0)
        # Random data may contain the legacy fallback, the only single-byte rewrite.
        assert len(result) <= len(data)
