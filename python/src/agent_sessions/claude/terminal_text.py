"""Text from elsewhere made safe to print on a terminal: no control sequences of its own.

A transcript holds what tools printed and what the web returned, and a session's name or cwd is
anyone's to choose: any of them can carry ESC (CSI, OSC 8 links, OSC 52 clipboard writes), DCS,
C1 controls, BEL or bidi overrides that the terminal would act on. `printable` keeps only text,
so the preview adds the only escape sequences it shows (its own SGR styling).
"""

import re

TAB_WIDTH = 8
NEWLINE = 0x0A
TAB = 0x09
# Code point ranges removed: C0 controls (but tab and newline), DEL and C1, and the bidi marks,
# embeddings, overrides and isolates (ALM; LRM, RLM; LRE…RLO; LRI…PDI).
_UNSAFE = (
    (0x00, 0x1F),
    (0x7F, 0x9F),
    (0x061C, 0x061C),
    (0x200E, 0x200F),
    (0x202A, 0x202E),
    (0x2066, 0x2069),
)
_UNSAFE_RE = re.compile(
    "["
    + "".join(
        re.escape(chr(low)) if low == high else f"{re.escape(chr(low))}-{re.escape(chr(high))}"
        for low, high in _UNSAFE
    )
    + "]"
)
_KEPT = {chr(NEWLINE), chr(TAB)}


def printable(text: str) -> str:
    """`text` with tabs expanded and every control character removed (newlines are kept)."""
    return _UNSAFE_RE.sub(lambda m: m[0] if m[0] in _KEPT else "", text.expandtabs(TAB_WIDTH))


_KEYS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def pasteable(text: str) -> str:
    """`text` without the characters a terminal takes for keys; tabs and all else are kept.

    Any kind of line ending becomes a newline.
    """
    return _KEYS_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
