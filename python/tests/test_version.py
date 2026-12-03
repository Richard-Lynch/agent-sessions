"""The version is the distribution's.

Seeded by template-core: yours.
"""

from importlib.metadata import version

import agent_sessions


def test_version_matches_the_distribution() -> None:
    assert agent_sessions.__version__ == version("code-is-magic-agent-sessions")
