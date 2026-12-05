"""Spec §3: fixtures are synthetic. The repo is public, so a test fails on anything that looks real.

Forbidden anywhere under tests/: a Remote Control session token other than the one synthetic
placeholder, a `cse_` id, a macOS home path, an email address, or a UUID outside the synthetic
`00000000-0000-4000-8000-…` block.
"""

import re
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
SYNTHETIC_LINK_TOKEN = "session_0000000000000000"  # ruff: ignore[hardcoded-password-string] a placeholder, not a secret
SYNTHETIC_UUID = re.compile(r"\A00000000-0000-4000-8000-[0-9a-f]{12}\Z")
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
SESSION_TOKEN = re.compile(r"session_[A-Za-z0-9]{10,}")  # a token, not `session_id`
CSE = re.compile(r"\bcse_\w+")
MAC_HOME = "/Us" + "ers/"  # spelled apart so this file passes its own scan


def files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


@pytest.mark.parametrize("path", files(), ids=lambda p: str(p.relative_to(TESTS)))
def test_fixture_holds_nothing_real(path: Path) -> None:
    text = path.read_text(encoding="utf-8", errors="replace")
    real_tokens = {t for t in SESSION_TOKEN.findall(text) if t != SYNTHETIC_LINK_TOKEN}
    assert not real_tokens, f"{path}: Remote Control tokens {sorted(real_tokens)}"
    assert not CSE.findall(text), f"{path}: cse_ ids"
    assert MAC_HOME not in text, f"{path}: a macOS home path"
    assert not EMAIL.findall(text), f"{path}: an email address"
    odd_uuids = {u for u in UUID.findall(text) if not SYNTHETIC_UUID.match(u)}
    assert not odd_uuids, f"{path}: UUIDs outside the synthetic block {sorted(odd_uuids)}"
