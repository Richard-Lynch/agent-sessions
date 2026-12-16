"""Text from transcripts and cards is printed without any control sequence of its own."""

import json

import pytest

from agent_sessions.claude import display, transcripts
from agent_sessions.claude.terminal_text import pasteable, printable

ESC = "\x1b"
OSC8 = f"{ESC}]8;;https://evil.example{ESC}\\click{ESC}]8;;{ESC}\\"
OSC52 = f"{ESC}]52;c;cm0gLXJmIH4K\x07"
DCS = f"{ESC}P1$qm{ESC}\\"
C1_CSI = "\x9b31m"
C1_OSC = "\x9d0;title\x9c"
RLO = chr(0x202E)
ISOLATE = chr(0x2066)
BEL = "bell\x07"
PAYLOADS = [OSC8, OSC52, DCS, C1_CSI, C1_OSC, BEL, f"{RLO}txt.exe", f"{ISOLATE}x", "\x00\x7f"]


def is_safe(text: str) -> bool:
    return not any(
        (ord(ch) < 0x20 and ch != "\n") or 0x7F <= ord(ch) <= 0x9F or ch in {RLO, ISOLATE}
        for ch in text
    )


@pytest.mark.parametrize("payload", PAYLOADS)
def test_printable_removes_every_control_character(payload: str) -> None:
    assert is_safe(printable(f"before {payload} after"))


def test_printable_keeps_text_newlines_and_expands_tabs() -> None:
    assert printable("a\tb\nc 漢字 ⏺") == "a       b\nc 漢字 ⏺"
    assert printable(OSC8) == "]8;;https://evil.example\\click]8;;\\"


def test_transcript_turns_carry_no_escapes() -> None:
    records = [
        {"type": "user", "message": {"content": f"prompt {OSC52}"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": f"reply {OSC8} {DCS} {C1_CSI}"},
                    {"type": "tool_use", "name": f"Bash{C1_OSC}", "input": {"c": f"ls {OSC52}"}},
                ]
            },
        },
    ]
    chunk = "\n".join(json.dumps(r) for r in records).encode()
    turns = transcripts.conversation_turns(chunk)
    assert len(turns) == 2
    for turn in turns:
        assert is_safe(turn.text)
        assert all(is_safe(tool) for tool in turn.tools)
    rows = display.conversation(turns, columns=60, lines=40, colour=True)
    # The only escapes left are the preview's own SGR styling.
    assert all(is_safe(display.strip_ansi(row)) for row in rows)
    assert all(display.strip_ansi(row).count(ESC) == 0 for row in rows)


def test_a_card_and_a_hand_made_turn_are_printable_too() -> None:
    card = display.wrap_card([f"name{OSC8}", f"folder   /tmp/{OSC52}"], 40)
    assert all(is_safe(row) for row in card)
    rows = display.conversation(
        [transcripts.Turn("assistant", f"x{DCS}", (f"T({C1_CSI})",))], columns=40, lines=9
    )
    assert all(is_safe(display.strip_ansi(row)) for row in rows)


def test_pasteable_removes_only_what_a_terminal_takes_for_keys() -> None:
    assert pasteable(f"a{ESC}[201~\rb\x03\x13\x9b") == "a[201~\nb"
    assert pasteable("one\r\ntwo\tthree \u200f\u05d0") == "one\ntwo\tthree \u200f\u05d0"
