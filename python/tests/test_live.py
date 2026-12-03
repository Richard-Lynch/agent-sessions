"""The live-test helper (managed by template-core): skip visibly, or hand over the credentials."""

import pytest

from tests.live import require_env


def test_skips_naming_the_unset_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIVE_PROBE_TOKEN", raising=False)
    monkeypatch.setenv("LIVE_PROBE_URL", "https://example.invalid")
    with pytest.raises(pytest.skip.Exception, match="set LIVE_PROBE_TOKEN to run"):
        require_env("LIVE_PROBE_URL", "LIVE_PROBE_TOKEN")


def test_returns_the_values_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVE_PROBE_TOKEN", "t")
    assert require_env("LIVE_PROBE_TOKEN") == {"LIVE_PROBE_TOKEN": "t"}
