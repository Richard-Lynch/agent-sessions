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


def as_unknown(error: BaseException) -> StartUnknownError | None:
    """`error` as the unknown outcome it carries, or None: whatever wrapped or replaced it.

    The start was unknown if it is anywhere in the chain of what was raised from it or while it was
    handled, so no caller can lose that by catching it and raising its own error. The result is
    the unknown message first (it starts with `START UNKNOWN:`), then what the outer error added.
    """
    seen: set[int] = set()
    found: BaseException | None = error
    while found is not None and id(found) not in seen and not isinstance(found, StartUnknownError):
        seen.add(id(found))
        found = found.__cause__ or found.__context__
    if not isinstance(found, StartUnknownError):
        return None
    if found is error:
        return found
    outer = str(error).replace(str(found), "(the above)")
    return StartUnknownError(f"{found}\nThen: {outer}")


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
