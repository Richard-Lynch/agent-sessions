"""Which folder Claude Code keeps its files in, for a ccs with no `[accounts]` (issue #242).

One rule, used by every place that reads or writes Claude's own files. `claude` uses
`$CLAUDE_CONFIG_DIR` when it is set (documented behaviour), else `~/.claude`; its global config
file is `<folder>/.config.json` when that exists, else `<folder>/.claude.json` (the home folder's
`~/.claude.json` only for the default folder).

Where this repo cannot tell what `claude` does, it takes the safe reading, and says so in
`ccs doctor`:

- empty value: treated as unset (`claude` joins its paths onto "" and, for the global config file,
  falls back to the home folder; neither is a folder anyone means);
- relative value (`~` included: nothing expands it): not used, because `claude` would resolve it
  against each session's own folder, which differs from ccs's; the default folder is used and
  doctor reports the value as ignored;
- trailing slash: the same folder (the path is normalised);
- a folder that does not exist: read as empty; nothing here creates it. Recording trust refuses;
- a link: followed, never resolved or replaced.

With `[accounts]` configured none of this applies: each account names its folder and a caller's
variable is dropped (`accounts.adjust_env`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ENV = "CLAUDE_CONFIG_DIR"
_OAUTH_URL = "CLAUDE_CODE_CUSTOM_OAUTH_URL"


@dataclass(frozen=True)
class Folder:
    """The folder and why it is that one."""

    path: Path
    why: str
    from_env: bool = False
    ignored: bool = False  # the variable is set to something that is not used


def resolve(home: Path, environ: Mapping[str, str]) -> Folder:
    """The folder `claude` would use for a caller with this environment."""
    default = home / ".claude"
    value = environ.get(ENV)
    if value is None:
        return Folder(default, f"default; {ENV} is not set")
    if not value.strip():
        return Folder(default, f"default; {ENV} is empty, treated as unset", ignored=True)
    path = Path(value)
    if not path.is_absolute():
        return Folder(
            default,
            f"default; {ENV}={value} is not an absolute path, so it is not used",
            ignored=True,
        )
    return Folder(path, f"{ENV} is set", from_env=True)


def global_config_in(folder: Path, environ: Mapping[str, str]) -> Path:
    """The global config file `claude` reads for a non-default folder."""
    named = folder / ".config.json"
    if named.is_file():
        return named
    suffix = "-custom-oauth" if environ.get(_OAUTH_URL) else ""
    return folder / f".claude{suffix}.json"


def global_config(home: Path, found: Folder, environ: Mapping[str, str]) -> Path:
    """`~/.claude.json` for the default folder, else the folder's own file."""
    return global_config_in(found.path, environ) if found.from_env else home / ".claude.json"
