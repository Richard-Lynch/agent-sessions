"""Run, list, attach to and supervise Claude Code sessions."""


def __getattr__(name: str) -> str:
    """`__version__`, read from the installed metadata when first asked (a Tab never asks)."""
    if name == "__version__":
        from importlib.metadata import version  # ruff: ignore[import-outside-top-level] a Tab press must not pay for it

        return version("code-is-magic-agent-sessions")
    raise AttributeError(name)
