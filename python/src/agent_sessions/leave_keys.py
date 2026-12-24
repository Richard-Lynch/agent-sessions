"""Recognise leave gestures without buffering terminal input."""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal

WINDOW = 3.0
PAIR = 2  # Ctrl+C presses that make a double press
CTRL_C_BYTE = 3
CTRL_Z_BYTE = 26
CTRL_BACKSLASH_BYTE = 28
SHIFT_BIT = 1
CTRL_BIT = 4
LOCK_BITS = 192
KEY_C = 99
KEY_C_UPPER = 67
KEY_Z = 122
KEY_Z_UPPER = 90
KEY_BACKSLASH = 92
PRIVATE_USE_FIRST = 57344
PRIVATE_USE_LAST = 63743
PRESS = 1
RELEASE = 3
NUMBER_DIGIT_LIMIT = 10
OSC_BYTE = 93
KEY_CODES = (KEY_C_UPPER, KEY_C, KEY_Z_UPPER, KEY_Z, KEY_BACKSLASH)
VIEW_CODES = (KEY_Z_UPPER, KEY_Z, KEY_BACKSLASH)
Z_CODES = (KEY_Z_UPPER, KEY_Z)


class Leave(Enum):
    """Where to land after the attach client exits."""

    SHELL = auto()
    VIEW = auto()


_CSI = re.compile(rb"\x1b\[([0-9;:]*)([\x40-\x7e])")
_KITTY = re.compile(rb"(\d+)(?::\d+)?;(\d+)(?::(\d+))?u\Z")
_XTERM = re.compile(rb"27;(\d+);(\d+)~\Z")
_NEUTRAL = re.compile(rb"\x1b\[(?:[IO]|<[^\x40-\x7e]*[Mm]|[?>=][^\x40-\x7e]*[\x40-\x7e])")


def _number(value: bytes) -> int:
    # Avoid Python's integer digit limit on arbitrary terminal input.
    return int(value) if len(value) < NUMBER_DIGIT_LIMIT else -1


@dataclass(frozen=True)
class Key:
    """A recognised key and the spans of its code and modifiers in the input."""

    kind: Literal["legacy", "kitty", "xterm"]
    code: int
    mods: int
    event: int
    spans: tuple[tuple[int, int], tuple[int, int]] | None


def _parse(sequence: bytes) -> Key | None:
    legacy = {CTRL_C_BYTE: KEY_C, CTRL_Z_BYTE: KEY_Z, CTRL_BACKSLASH_BYTE: KEY_BACKSLASH}
    if len(sequence) == 1 and sequence[0] in legacy:
        return Key("legacy", legacy[sequence[0]], CTRL_BIT + 1, PRESS, None)
    body = sequence[2:]
    match = _KITTY.fullmatch(body)
    if match:
        return Key(
            "kitty",
            _number(match[1]),
            _number(match[2]),
            _number(match[3]) if match[3] else PRESS,
            (match.span(1), match.span(2)),
        )
    match = _XTERM.fullmatch(body)
    if match:
        return Key(
            "xterm", _number(match[2]), _number(match[1]), PRESS, (match.span(2), match.span(1))
        )
    return None


def _replace_span(sequence: bytes, span: tuple[int, int], replacement: bytes) -> bytes:
    start, end = span
    return sequence[: 2 + start] + replacement + sequence[2 + end :]


def _rewrite_fallback(sequence: bytes, key: Key) -> bytes:
    if key.kind == "legacy":
        return bytes([CTRL_Z_BYTE])
    if key.spans is None:
        return sequence
    return _replace_span(sequence, key.spans[0], str(KEY_Z).encode())


def _rewrite_shift(sequence: bytes, key: Key) -> bytes:
    if key.kind == "legacy":
        return bytes([CTRL_Z_BYTE])
    if key.spans is None:
        return sequence
    return _replace_span(sequence, key.spans[1], str(key.mods - SHIFT_BIT).encode())


class KeyScanner:
    """Track recent gestures while returning each input chunk immediately."""

    def __init__(self) -> None:
        self._paste = False
        self._view: float | None = None
        self._presses: list[tuple[float, bool]] = []

    def _clear(self) -> None:
        self._view = None
        self._presses.clear()

    def _record(self, key: Key, now: float) -> None:
        if key.event == RELEASE:
            return
        if key.code in VIEW_CODES:
            self._view = now
        else:
            effective = (key.mods - 1) & ~LOCK_BITS
            self._presses = [*self._presses[-1:], (now, effective == (CTRL_BIT | SHIFT_BIT))]

    def _valid(self, key: Key, effective: int) -> bool:
        if effective not in (CTRL_BIT, CTRL_BIT | SHIFT_BIT) or key.code not in KEY_CODES:
            self._clear()
            return False
        shift = effective == (CTRL_BIT | SHIFT_BIT)
        if key.code == KEY_BACKSLASH and shift:
            self._clear()
            return False
        if key.code in Z_CODES and not shift:
            if key.event != RELEASE:
                self._clear()
            return False
        return True

    def _key(self, sequence: bytes, now: float) -> bytes:
        key = _parse(sequence)
        if key is None:
            self._clear()
            return sequence
        if PRIVATE_USE_FIRST <= key.code <= PRIVATE_USE_LAST or (
            key.event == RELEASE and key.code not in KEY_CODES
        ):
            return sequence  # a modifier or a release alone in "report all keys" mode
        effective = (key.mods - 1) & ~LOCK_BITS
        if not self._valid(key, effective):
            return sequence
        shift = effective == (CTRL_BIT | SHIFT_BIT)
        result = sequence
        if key.code == KEY_BACKSLASH:
            result = _rewrite_fallback(sequence, key)
        elif shift:
            result = _rewrite_shift(sequence, key)
        self._record(key, now)
        return result

    def feed(self, data: bytes, now: float) -> bytes:
        """Return this chunk, rewriting complete leave keys without holding any bytes."""
        out = bytearray()
        i = 0
        while i < len(data):
            if self._paste:
                end = data.find(b"\x1b[201~", i)
                self._clear()
                if end < 0:
                    out.extend(data[i:])
                    break
                out.extend(data[i : end + 6])
                i = end + 6
                self._paste = False
                continue
            if data.startswith(b"\x1b[200~", i):
                self._clear()
                self._paste = True
                out.extend(data[i : i + 6])
                i += 6
                continue
            neutral = _NEUTRAL.match(data, i)
            if neutral:
                out.extend(neutral[0])
                i = neutral.end()
                continue
            if data[i : i + 2] in (b"\x1b]", b"\x1bP"):
                bell = data.find(b"\x07", i + 2) if data[i + 1] == OSC_BYTE else -1
                st = data.find(b"\x1b\\", i + 2)
                candidates = (bell + 1 if bell >= 0 else -1, st + 2 if st >= 0 else -1)
                ends = [end for end in candidates if end >= 0]
                if ends:
                    end = min(ends)
                    out.extend(data[i:end])
                    i = end
                    continue
            match = _CSI.match(data, i)
            if match:
                out.extend(self._key(match[0], now))
                i = match.end()
            else:
                out.extend(self._key(data[i : i + 1], now))
                i += 1
        return bytes(out)

    def leave(self, now: float) -> Leave:
        """Choose the landing point from recent gestures."""
        if self._view is not None and now - self._view <= WINDOW:
            return Leave.VIEW
        if len(self._presses) == PAIR:
            first, last = self._presses
            if last[1] and last[0] - first[0] <= WINDOW and now - last[0] <= WINDOW:
                return Leave.VIEW
        return Leave.SHELL
