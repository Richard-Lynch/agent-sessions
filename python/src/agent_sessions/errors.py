"""The errors cc reports to its caller."""


class CcError(Exception):
    """A user-facing failure: the CLI prints it as `error: <message>` and exits 1."""


class ConfigError(CcError):
    """`~/.config/cc/config.toml` cannot be used as written."""


class SourceUnreadableError(CcError):
    """A source cc reads (claude's CLI, a file) did not answer: reported, never an empty set."""


class ClaudeFailedError(CcError):
    """A `claude` call exited non-zero; its output is in the message."""
