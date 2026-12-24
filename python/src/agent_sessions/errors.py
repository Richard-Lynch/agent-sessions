"""The errors cc reports to its caller."""


class CcError(Exception):
    """A user-facing failure: the CLI prints it as `error: <message>` and exits 1."""


class ConfigError(CcError):
    """`~/.config/cc/config.toml` cannot be used as written."""


class SourceUnreadableError(CcError):
    """A source cc reads (claude's CLI, a file) did not answer: reported, never an empty set."""


class StartUnknownError(SourceUnreadableError):
    """`claude --bg` printed a session id, but ccs cannot confirm the session started.

    Neither started nor failed: the CLI exits 2, like any source that could not be read, and the
    message begins `START UNKNOWN:` so that a script or an agent can tell it from a failure.
    """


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
