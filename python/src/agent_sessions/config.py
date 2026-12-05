"""Preferences: `~/.config/cc/config.toml`, and the paths cc derives from them.

The package's own defaults are generic (the cwd, `~`, claude's own permission mode); anything
personal (`~/code`, `danger`, a launcher entry) is written into the file by whoever installs cc.
Flags override the file; the file overrides these defaults. A key the loader does not know is an
error rather than a silent no-op, and a `[[keepalive]]` entry must carry `key` and `permission`.
"""

import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import get_type_hints

from agent_sessions.errors import ConfigError

# `claude --permission-mode` accepts these. cc adds two words of its own: `danger`
# (`--dangerously-skip-permissions`) and `settings` (pass no flag; claude's settings decide), and
# the empty string means the same as `settings`.
CLAUDE_PERMISSION_MODES = frozenset(
    {"acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"}
)
PERMISSION_WORDS = CLAUDE_PERMISSION_MODES | {"danger", "settings", ""}
RESTART_MODES = frozenset({"resume", "fresh"})


@dataclass(frozen=True)
class NewDefaults:
    """`[new]`: what `cc new` passes when a flag is not given."""

    permission: str = ""
    model: str = ""
    agent: str = ""
    effort: str = ""
    detached_default_dir: str = "~"
    code_dir: str = "~"
    rc_wait: float = 30.0


@dataclass(frozen=True)
class ListDefaults:
    """`[list]`."""

    show_stopped_days: int = 14


@dataclass(frozen=True)
class LogsConfig:
    """`[logs]`: where each session's debug file goes, and for how long."""

    dir: str = "~/.local/state/cc/logs"
    keep_days: int = 14


@dataclass(frozen=True)
class SuperviseConfig:
    """`[supervise]`."""

    tick: int = 15


@dataclass(frozen=True)
class Keepalive:
    """One `[[keepalive]]` entry: a session `ccs supervise` keeps alive."""

    key: str
    permission: str
    name: str = ""
    dir: str = "~"
    agent: str = ""
    restart: str = "resume"
    debug_file: str = ""


@dataclass(frozen=True)
class Config:
    """The whole file, with defaults filled in."""

    new: NewDefaults = field(default_factory=NewDefaults)
    list: ListDefaults = field(default_factory=ListDefaults)
    logs: LogsConfig = field(default_factory=LogsConfig)
    supervise: SuperviseConfig = field(default_factory=SuperviseConfig)
    keepalive: tuple[Keepalive, ...] = ()
    path: Path | None = None


def config_path(home: Path) -> Path:
    """Where the preferences file lives for `home`."""
    return home / ".config" / "cc" / "config.toml"


def expand(value: str, home: Path) -> Path:
    """`~`/`~/x` relative to `home` (never the process's own HOME); a relative path made absolute.

    Absolute, because the result is handed to `claude`, which runs in the session's directory:
    `[logs] dir = "logs"` must not mean one directory for cc and another for the child.
    """
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value).absolute()


def _table(raw: object, where: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        msg = f"config: {where} must be a table"
        raise ConfigError(msg)
    return raw


def _fill[T: (NewDefaults, ListDefaults, LogsConfig, SuperviseConfig, Keepalive)](
    cls: type[T], raw: dict[str, object], where: str
) -> T:
    """Build `cls` from a TOML table: every key known, every value of the field's type."""
    known = {f.name: f for f in fields(cls)}
    hints: dict[str, type[object]] = get_type_hints(cls)
    values: dict[str, object] = {}
    for key, value in raw.items():
        if key not in known:
            msg = f"config: unknown key {where}.{key} (known: {', '.join(sorted(known))})"
            raise ConfigError(msg)
        expected = hints[key]
        ok = isinstance(value, int | float) if expected is float else isinstance(value, expected)
        if not ok or (expected is int and isinstance(value, bool)):
            msg = f"config: {where}.{key} must be {expected.__name__}, got {type(value).__name__}"
            raise ConfigError(msg)
        values[key] = value
    missing = [
        f.name
        for f in known.values()
        if f.default is MISSING and f.default_factory is MISSING and f.name not in values
    ]
    if missing:
        msg = f"config: {where} needs {', '.join(missing)}"
        raise ConfigError(msg)
    return cls(**values)  # pyrefly: ignore[bad-argument-type] keys and types were checked above


def check_permission(value: str, where: str) -> None:
    """Refuse a permission word claude (or cc) does not know."""
    if value not in PERMISSION_WORDS:
        msg = (
            f"config: {where} = {value!r} is not a permission mode "
            f"(one of: {', '.join(sorted(PERMISSION_WORDS - {''}))})"
        )
        raise ConfigError(msg)


def _keepalives(raw: object) -> tuple[Keepalive, ...]:
    if not isinstance(raw, list):
        msg = "config: keepalive must be an array of tables ([[keepalive]])"
        raise ConfigError(msg)
    entries: list[Keepalive] = []
    for index, item in enumerate(raw):
        where = f"keepalive[{index}]"
        entry = _fill(Keepalive, _table(item, where), where)
        check_permission(entry.permission, f"{where}.permission")
        if entry.restart not in RESTART_MODES:
            msg = f"config: {where}.restart must be one of {', '.join(sorted(RESTART_MODES))}"
            raise ConfigError(msg)
        if entry.key in {e.key for e in entries}:
            msg = f"config: keepalive key {entry.key!r} appears twice; keys are identities"
            raise ConfigError(msg)
        entries.append(entry)
    return tuple(entries)


def parse_config(text: str, path: Path | None = None) -> Config:
    """Parse the file's text; `path` is only for messages."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        msg = f"config: {path or '<text>'}: {error}"
        raise ConfigError(msg) from error
    sections = {"new", "list", "logs", "supervise", "keepalive"}
    unknown = sorted(set(data) - sections)
    if unknown:
        known = ", ".join(sorted(sections))
        msg = f"config: unknown section(s) {', '.join(unknown)} (known: {known})"
        raise ConfigError(msg)
    new = _fill(NewDefaults, _table(data.get("new", {}), "new"), "new")
    check_permission(new.permission, "new.permission")
    return Config(
        new=new,
        list=_fill(ListDefaults, _table(data.get("list", {}), "list"), "list"),
        logs=_fill(LogsConfig, _table(data.get("logs", {}), "logs"), "logs"),
        supervise=_fill(
            SuperviseConfig, _table(data.get("supervise", {}), "supervise"), "supervise"
        ),
        keepalive=_keepalives(data.get("keepalive", [])),
        path=path,
    )


def load_config(home: Path) -> Config:
    """The preferences for `home`: defaults when there is no file, an error when it is unusable."""
    path = config_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Config(path=None)
    except OSError as error:
        msg = f"config: cannot read {path}: {error}"
        raise ConfigError(msg) from error
    return parse_config(text, path)


@dataclass(frozen=True)
class Paths:
    """Every path cc reads or writes outside the repo it works in, derived once."""

    home: Path
    config_file: Path
    trusted_dirs: Path
    claude_json: Path
    log_dir: Path
    state_dir: Path

    @classmethod
    def build(cls, home: Path, config: Config) -> "Paths":
        return cls(
            home=home,
            config_file=config_path(home),
            trusted_dirs=home / ".config" / "cc" / "trusted-dirs",
            claude_json=home / ".claude.json",
            log_dir=expand(config.logs.dir, home),
            state_dir=home / ".local" / "state" / "cc",
        )

    @property
    def started_file(self) -> Path:
        """The ids of sessions cc started (what MCP `stop_session` may act on, spec §5)."""
        return self.state_dir / "started.json"

    @property
    def projects_dir(self) -> Path:
        """Claude's transcripts: `~/.claude/projects/<encoded cwd>/<uuid>.jsonl` (read-only)."""
        return self.home / ".claude" / "projects"

    @property
    def transcript_cache(self) -> Path:
        return self.home / ".cache" / "cc" / "transcripts.json"

    def debug_log(self, session_id: str) -> Path:
        """A session's debug file: `<logdir>/<id>.debug.log`."""
        return self.log_dir / f"{session_id}.debug.log"
