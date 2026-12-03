"""Live tests: the ones that call a real external service, with real credentials.

managed by template-core. Mark them ``live`` (pytest.toml deselects them; ``make test-live`` runs
only them) and start each with ``require_env``, which skips it, naming what is missing, when its
credentials are not set. Fakes belong in tests only: the app itself fails at startup on a missing
credential (its Settings field has no default).
"""

import os

import pytest


def require_env(*names: str) -> dict[str, str]:
    """The named environment variables, or skip the calling test, naming the unset ones.

    Returns:
        Each name's value.
    """
    environ = os.environ  # ruff: ignore[banned-api] a live test reads the credentials the runner exports, not app config
    missing = [name for name in names if not environ.get(name)]
    if missing:
        pytest.skip(f"live: set {', '.join(missing)} to run this test")
    return {name: environ[name] for name in names}
