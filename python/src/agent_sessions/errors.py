"""The errors cc reports to its caller."""


class CcError(Exception):
    """A user-facing failure: the CLI prints it as `error: <message>` and exits 1."""


class ConfigError(CcError):
    """`~/.config/cc/config.toml` cannot be used as written."""


class SourceUnreadableError(CcError):
    """A source cc reads (claude's CLI, a file) did not answer: reported, never an empty set."""


class AttachUnknownError(SourceUnreadableError):
    """`ps` could not be read, so whether a terminal is attached is unknown: never "nobody"."""


class UntrustedError(CcError):
    """A folder is not approved in trusted-dirs: refused before anything is stopped or started."""


class ClaudeFailedError(CcError):
    """A `claude` call exited non-zero; its output is in the message."""


class NotConfirmedError(CcError):
    """An action was taken but its effect could not be verified (the CLI exits 3)."""


class NotTypedError(CcError):
    """Typing failed before its first byte: nothing arrived, so sending again is safe."""


class StartUnknownError(CcError):
    """A start that ccs cannot confirm: not a failure, so never a reason to start it again.

    The CLI exits 4 for it, and MCP returns it as a result, not an error.
    """
