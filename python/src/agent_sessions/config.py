"""Preferences: `~/.config/cc/config.toml`, and the paths cc derives from them.

The package's own defaults are generic (the cwd, `~`, claude's own permission mode); anything
personal (`~/code`, `danger`, a launcher entry) is written into the file by whoever installs cc.
Flags override the file; the file overrides these defaults. A key the loader does not know is an
error rather than a silent no-op, and a `[[keepalive]]` entry must carry `key` and `permission`.

`[accounts]`, `[pools]` and `[repos]` (several Claude subscriptions, issue #14) are optional; with
no `[accounts]` table cc behaves exactly as it did before they existed, and the other two are
refused. Only their structure is checked here; `agent_sessions.accounts` does everything else.

`[aliases]` (commands that are ccs with arguments put in front) needs no accounts.
"""

import ipaddress
import math
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path
from typing import get_origin, get_type_hints
from urllib.parse import SplitResult, urlsplit

from agent_sessions.claude import folder
from agent_sessions.claude.process import ambient_env
from agent_sessions.errors import ConfigError

# `claude --permission-mode` accepts these. cc adds two words of its own: `danger`
# (`--dangerously-skip-permissions`) and `settings` (pass no flag; claude's settings decide), and
# the empty string means the same as `settings`.
CLAUDE_PERMISSION_MODES = frozenset(
    {"acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"}
)
PERMISSION_WORDS = CLAUDE_PERMISSION_MODES | {"danger", "settings", ""}
RESTART_MODES = frozenset({"resume", "fresh"})
BACKENDS = frozenset({"bg", "tmux"})
TMUX_SOCKET = re.compile(r"\A[A-Za-z0-9_-]+\Z")
# What an account may link from the home account's `~/.claude`: configuration only, never
# transcripts, history, credentials or runtime state (issue #14 §3). The default shares all of it.
SHAREABLE = (
    "settings.json",
    "CLAUDE.md",
    "keybindings.json",
    "agents",
    "skills",
    "commands",
    "plugins",
)
MAX_PERCENT = 100
# `[[webhook]]`: what a target may ask for, and the bounds that keep a delivery small and short.
WEBHOOK_EVENTS = ("listing", "changes")
WEBHOOK_NAME = re.compile(r"\A[a-z0-9][a-z0-9_-]*\Z")
WEBHOOK_INTERVAL = (5, 86400)  # seconds between listings
WEBHOOK_TIMEOUT = (1, 30)  # seconds one attempt may take to connect, and again to be answered
WEBHOOK_SCHEMES = frozenset({"http", "https"})
ENV_NAME = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
MAX_WEIGHT = 1000
CHOOSE_MODES = ("order", "quota")
ACCOUNT_NAME = re.compile(r"\A[a-z0-9][a-z0-9_-]*\Z")
RESERVED_NAMES = frozenset(
    {"default", "share", "shim_dir", "limit_percent"}
)  # keys of [accounts] itself
# An alias: a command name safe to write as a file and to type, never `ccs` itself.
CLI_ALIAS = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
# An alias's arguments are written into one line of a small script (`aliases.shim_text`): no line
# break or other control character but a tab, and not more than this many bytes once quoted.
ALIAS_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
ALIAS_MAX = 16 * 1024
# The picker's verbs and their keys (`[picker] keys` rebinds them; "" unbinds one). The picker is
# modal, like vim: typing searches until esc, then a single character runs its verb. A key of one
# character works only in that keys mode; any other (ctrl-x, f5…) works in both modes. Single
# characters need no Option-as-Meta or other terminal setting, so every default works anywhere.
PICKER_KEYS = {
    "stop": "x",
    "restart": "r",
    "heal": "h",
    "peek": "p",
    "send": "s",
    "rename": "e",
    "fork": "f",
    "adopt": "A",
    "new": "n",
    "copy": "y",
    "open": "o",
    "all": "a",
    "reload": "R",
    "keep": "K",
    "move": "m",
    "help": "?",
    "preview": "v",
}
# Keys mode's own keys: j and k move, i and / go back to searching, q leaves, 0…9 pick an account.
MODE_KEYS = frozenset({"j", "k", "i", "/", "q", *(str(n) for n in range(10))})
# Keys the picker keeps for itself: enter picks and esc switches modes, then keys mode's own.
RESERVED_KEYS = frozenset({"enter", "esc", *MODE_KEYS})


def key_id(key: str) -> str:
    """What makes two keys one: `A` and `a` are two keys, `CTRL-X` and `ctrl-x` one."""
    return key if len(key) == 1 else key.lower()


# A key fzf can bind, and nothing that would break `--bind=KEY:ACTION`.
PICKER_KEY = re.compile(r"\A[^\s,:()+]+\Z")
# `[picker.account_colors]`: an ANSI colour name (its SGR foreground code), `bright-` one, or
# `#rrggbb` (24-bit). Each account's ACCOUNT cell and card line are drawn in its colour.
COLOUR_NAMES = {
    name: code
    for base, (dark, bright) in {
        "black": (30, 90),
        "red": (31, 91),
        "green": (32, 92),
        "yellow": (33, 93),
        "blue": (34, 94),
        "magenta": (35, 95),
        "cyan": (36, 96),
        "white": (37, 97),
    }.items()
    for name, code in ((base, dark), (f"bright-{base}", bright))
}
HEX_COLOUR = re.compile(r"\A#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})\Z")
# An account without a colour of its own takes the one at its place in `[accounts]` (cycling).
# None is a STATE colour (busy yellow, idle green, dead red, stopped grey).
ACCOUNT_PALETTE = ("cyan", "magenta", "blue", "bright-cyan", "bright-magenta", "bright-blue")


def colour_sgr(colour: str) -> str:
    """The SGR foreground for a colour name or `#rrggbb` (`36`, `38;2;255;0;0`); "" if neither."""
    if colour in COLOUR_NAMES:
        return str(COLOUR_NAMES[colour])
    found = HEX_COLOUR.match(colour)
    if found is None:
        return ""
    return "38;2;" + ";".join(str(int(part, 16)) for part in found.groups())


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
    worktree: str = "auto"  # "auto": a git worktree per session in a repo (issue #30); or "never"
    # Where `new` starts a session (issue #13): "tmux" (cc's agents tmux server; bg when tmux is
    # not on PATH) or "bg" (Claude Code's background daemon). MCP and keepalive always use bg.
    backend: str = "tmux"


@dataclass(frozen=True)
class ListDefaults:
    """`[list]`."""

    show_stopped_days: int = 14


@dataclass(frozen=True)
class PickerConfig:
    """`[picker]`: how the fzf picker looks. Only this applies, never `FZF_DEFAULT_OPTS`."""

    height: str = "90%"  # fzf --height
    preview: bool = True
    # fzf --preview-window: about 2/3 list, 1/3 preview; below the list when a side preview would
    # be under 40 columns (a terminal narrower than about 125).
    preview_window: str = "right,33%,border-left,<40(down,50%,border-top)"
    options: str = ""  # more fzf options, shell-quoted, after cc's own (so they win)
    keys: tuple[tuple[str, str], ...] = ()  # (verb, key) rebindings over PICKER_KEYS
    # (account, colour) for every account in `[accounts]`: its `[picker.account_colors]` entry,
    # else `ACCOUNT_PALETTE`'s colour at its place. Empty without `[accounts]`.
    account_colors: tuple[tuple[str, str], ...] = ()

    def key_map(self) -> dict[str, str]:
        """Every verb's key, `keys` over the defaults; an unbound verb maps to ""."""
        return {**PICKER_KEYS, **dict(self.keys)}

    def account_sgr(self) -> dict[str, str]:
        """Each account's SGR foreground (`36`, `38;2;r;g;b`), for its ACCOUNT cell."""
        return {name: colour_sgr(colour) for name, colour in self.account_colors}


@dataclass(frozen=True)
class AttachConfig:
    """`[attach]`: whether Shift+Ctrl+Z (or Ctrl+Backslash) from a tmux session opens the view."""

    view: bool = (
        True  # the agents view those keys open (needs fzf); false: they detach to the shell
    )


@dataclass(frozen=True)
class TrustConfig:
    """`[trust]`: whether cc may trust any folder for Claude Code without a trusted-dirs entry."""

    auto: bool = (
        False  # true: every folder counts as approved (its hooks and settings load unasked)
    )


@dataclass(frozen=True)
class SendConfig:
    """`[send]`: what a send does when it does not say."""

    while_attached: bool = False  # true: also into a session someone has open in a terminal


@dataclass(frozen=True)
class TmuxConfig:
    """`[tmux]`: the one tmux server tmux-backed sessions run in, for every account."""

    socket: str = "agents"  # `tmux -L <socket>`


@dataclass(frozen=True)
class LogsConfig:
    """`[logs]`: where each session's debug file goes, and for how long."""

    dir: str = "~/.local/state/cc/logs"
    keep_days: int = 14


@dataclass(frozen=True)
class SuperviseConfig:
    """`[supervise]`."""

    tick: int = 15
    waiting_alert: int = 5  # minutes a session may sit at a prompt before a notification; 0 = off
    # Minutes between the repeats of an unanswered alert; the last gap repeats until the session
    # moves on. Empty: no repeats. Inert while waiting_alert is 0.
    waiting_repeat: list[int] = field(default_factory=lambda: [5, 30, 60])


@dataclass(frozen=True)
class HeavyConfig:
    """`[heavy]`: the machine-wide limit `ccs heavy -- COMMAND` keeps."""

    slots: int = 1  # how many wrapped commands run at once, across accounts, repos and terminals


@dataclass(frozen=True)
class CrewConfig:
    """Limits for crew mail and delegated worker sessions."""

    max_sends_per_minute: int = 30
    max_depth: int = 5
    max_children: int = 50
    max_room_members: int = 50
    base_ref: str = "upstream-default"
    approval_hook: bool = True
    approval_timeout_s: int = 300


def _check_crew_timeout(crew: CrewConfig) -> None:
    max_timeout = 540
    if not 1 <= crew.approval_timeout_s <= max_timeout:
        msg = "config: crew.approval_timeout_s must be between 1 and 540"
        raise ConfigError(msg)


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
    account: str = ""  # "" = the home account (only with [accounts])


@dataclass(frozen=True)
class Webhook:
    """One `[[webhook]]` entry: an HTTP target `ccs supervise` posts the session listing to.

    The secret a target is sent is never here: `auth_env` names an environment variable and
    `auth_command` a command that prints it, both read when a delivery is made.
    """

    name: str
    url: str
    events: tuple[str, ...] = ("listing",)
    interval: int = 60
    timeout: int = 5
    include_names: bool = True  # false: no session names, folders, repos, accounts or places
    auth_env: str = ""
    auth_command: tuple[str, ...] = ()
    allow_remote: bool = False  # true: the target may be another machine (https and auth needed)

    @property
    def loopback(self) -> bool:
        """Whether the URL's host is this machine by its spelling (no name is looked up)."""
        return is_loopback(urlsplit(self.url).hostname or "")

    @property
    def authenticated(self) -> bool:
        return bool(self.auth_env or self.auth_command)

    @property
    def origin(self) -> str:
        """`scheme://host:port`: all a log line may say of the URL (never its path or query)."""
        parts = urlsplit(self.url)
        host = parts.hostname or ""
        shown = f"[{host}]" if ":" in host else host
        return f"{parts.scheme}://{shown}:{parts.port or default_port(parts.scheme)}"


def default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def is_loopback(host: str) -> bool:
    """`localhost`, or an address in 127.0.0.0/8 or ::1; no other name, whatever it means."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Account:
    """One `[accounts.NAME]` table: a Claude Code config directory someone logged in to."""

    name: str
    config_dir: str  # as written; "" is the home account (CLAUDE_CONFIG_DIR unset)
    label: str = ""
    repo_selectable: bool = True
    cli_alias: str = ""  # short for `[aliases] X = ["--account", NAME]` (new fields last)
    weight: float = 1.0  # how big this plan is, for a pool that chooses by quota (issue #287)

    @property
    def home(self) -> bool:
        return self.config_dir == ""


@dataclass(frozen=True)
class Accounts:
    """`[accounts]`, `[pools]` and `[repos]` together, validated as one namespace."""

    accounts: tuple[Account, ...]
    default: str  # an account or pool name
    share: tuple[str, ...] = SHAREABLE
    pools: tuple[tuple[str, tuple[str, ...]], ...] = ()
    repos: tuple[tuple[str, str], ...] = ()  # (glob, account or pool), in file order
    shim_dir: str = ""  # where the alias shims go; "" = beside the running ccs
    limit_percent: float = 100.0  # a usage window at or above this is "cooling" (`ccs usage`)
    quota_pools: tuple[str, ...] = ()  # pools with `choose = "quota"`; any other is `"order"`

    @property
    def home(self) -> Account:
        return next(a for a in self.accounts if a.home)

    def account(self, name: str) -> Account | None:
        return next((a for a in self.accounts if a.name == name), None)

    def pool(self, name: str) -> tuple[str, ...] | None:
        return next((members for pool, members in self.pools if pool == name), None)

    def chooses_by_quota(self, pool: str) -> bool:
        return pool in self.quota_pools

    def names(self) -> tuple[str, ...]:
        return (*(a.name for a in self.accounts), *(p for p, _ in self.pools))


@dataclass(frozen=True)
class Config:
    """The whole file, with defaults filled in."""

    new: NewDefaults = field(default_factory=NewDefaults)
    list: ListDefaults = field(default_factory=ListDefaults)
    logs: LogsConfig = field(default_factory=LogsConfig)
    supervise: SuperviseConfig = field(default_factory=SuperviseConfig)
    keepalive: tuple[Keepalive, ...] = ()
    path: Path | None = None
    accounts: Accounts | None = None  # None: single-account mode, exactly as before accounts
    picker: PickerConfig = field(default_factory=PickerConfig)  # new fields last: positional order
    attach: AttachConfig = field(default_factory=AttachConfig)
    trust: TrustConfig = field(default_factory=TrustConfig)
    send: SendConfig = field(default_factory=SendConfig)
    tmux: TmuxConfig = field(default_factory=TmuxConfig)
    crew: CrewConfig = field(default_factory=CrewConfig)
    # `[aliases]` as written, in file order; `aliases.configured` adds each account's `cli_alias`.
    aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()
    heavy: HeavyConfig = field(default_factory=HeavyConfig)
    webhooks: tuple[Webhook, ...] = ()  # `[[webhook]]`; none: nothing is ever sent anywhere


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


def _fill[
    T: (
        NewDefaults,
        ListDefaults,
        PickerConfig,
        AttachConfig,
        TrustConfig,
        SendConfig,
        TmuxConfig,
        LogsConfig,
        SuperviseConfig,
        CrewConfig,
        HeavyConfig,
        Keepalive,
    )
](cls: type[T], raw: dict[str, object], where: str) -> T:
    """Build `cls` from a TOML table: every key known, every value of the field's type."""
    known = {f.name: f for f in fields(cls)}
    hints: dict[str, type[object]] = get_type_hints(cls)
    values: dict[str, object] = {}
    for key, value in raw.items():
        if key not in known:
            msg = f"config: unknown key {where}.{key} (known: {', '.join(sorted(known))})"
            raise ConfigError(msg)
        expected = hints[key]
        if get_origin(expected) is list:
            ok = isinstance(value, list) and all(
                isinstance(v, int) and not isinstance(v, bool) for v in value
            )
        elif expected is float:
            ok = isinstance(value, int | float)
        else:
            ok = isinstance(value, expected)
        if not ok or (expected is int and isinstance(value, bool)):
            kind = "a list of int" if get_origin(expected) is list else expected.__name__
            msg = f"config: {where}.{key} must be {kind}, got {type(value).__name__}"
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


def _str_value(raw: object, where: str) -> str:
    if not isinstance(raw, str):
        msg = f"config: {where} must be str, got {type(raw).__name__}"
        raise ConfigError(msg)
    return raw


def _check_name(name: str, where: str) -> None:
    if not ACCOUNT_NAME.match(name) or name in RESERVED_NAMES:
        msg = (
            f"config: {where} {name!r} is not a usable name (lowercase letters, digits, '-' and "
            f"'_', starting with a letter or digit; not {' or '.join(sorted(RESERVED_NAMES))})"
        )
        raise ConfigError(msg)


def _check_config_dir(value: str, where: str) -> None:
    """A non-home directory: absolute or `~/…`, written once, with no aliasing in the string.

    Claude keys the login on the exact string (issue #14 fact 2), so `~/.claude-x/` and
    `~/.claude-x` would be two logins: anything that could spell one directory two ways is refused.
    """
    if not (value.startswith(("/", "~/"))):
        msg = f"config: {where} must be absolute or start with ~/ (got {value!r})"
        raise ConfigError(msg)
    parts = value.split("/")[1:]
    if value.endswith("/") or any(part in {"", ".", ".."} for part in parts):
        msg = f"config: {where} = {value!r} must not end in '/' or contain '//', '.' or '..'"
        raise ConfigError(msg)


def _account(name: str, raw: object) -> Account:
    where = f"accounts.{name}"
    _check_name(name, "account")
    table = _table(raw, where)
    known = {"config_dir", "label", "repo_selectable", "cli_alias", "weight"}
    unknown = sorted(set(table) - known)
    if unknown:
        msg = f"config: unknown key {where}.{unknown[0]} (known: {', '.join(sorted(known))})"
        raise ConfigError(msg)
    if "config_dir" not in table:
        msg = f'config: {where} needs config_dir ("" for the home account, ~/.claude)'
        raise ConfigError(msg)
    config_dir = _str_value(table["config_dir"], f"{where}.config_dir")
    if config_dir:
        _check_config_dir(config_dir, f"{where}.config_dir")
    selectable = table.get("repo_selectable", True)
    if not isinstance(selectable, bool):
        msg = f"config: {where}.repo_selectable must be bool, got {type(selectable).__name__}"
        raise ConfigError(msg)
    return Account(
        name=name,
        config_dir=config_dir,
        label=_str_value(table.get("label", ""), f"{where}.label"),
        repo_selectable=selectable,
        cli_alias=_cli_alias(table.get("cli_alias", ""), f"{where}.cli_alias"),
        weight=_weight(table.get("weight", 1), f"{where}.weight"),
    )


def _weight(raw: object, where: str) -> float:
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or not math.isfinite(raw)
        or not 0 < raw <= MAX_WEIGHT
    ):
        msg = f"config: {where} must be a number above 0 and at most {MAX_WEIGHT} (got {raw!r})"
        raise ConfigError(msg)
    return float(raw)


def _cli_alias(raw: object, where: str) -> str:
    alias = _str_value(raw, where)
    if alias:
        _check_command_name(alias, f"{where} =")
    return alias


def _check_command_name(name: str, where: str) -> None:
    if not CLI_ALIAS.match(name) or name == "ccs":
        msg = (
            f"config: {where} {name!r} is not a usable command name (letters, digits, '.', "
            "'-' and '_', starting with a letter or digit; not ccs)"
        )
        raise ConfigError(msg)


def _aliases(raw: object, accounts: Accounts | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """`[aliases]`: command names, each with the arguments put before the typed ones."""
    owners = {a.cli_alias: a.name for a in accounts.accounts} if accounts else {}
    found: list[tuple[str, tuple[str, ...]]] = []
    for name, value in _table(raw, "aliases").items():
        _check_command_name(name, "aliases:")
        if name in owners:
            msg = f"config: {name!r} is set in both [aliases] and accounts.{owners[name]}.cli_alias"
            raise ConfigError(msg)
        found.append((name, _alias_arguments(value, f"aliases.{name}")))
    return tuple(found)


def _alias_arguments(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        msg = f'config: {where} must be a list of arguments, such as ["--account", "sub1"]'
        raise ConfigError(msg)
    words = tuple(_str_value(word, f"{where}[{i}]") for i, word in enumerate(raw))
    for word in words:
        if ALIAS_CONTROL.search(word):
            msg = f"config: {where}: {word!r} does not fit on one line (a control character)"
            raise ConfigError(msg)
    if len(shlex.join(words).encode()) > ALIAS_MAX:
        msg = f"config: {where} is too long (over {ALIAS_MAX} bytes)"
        raise ConfigError(msg)
    return words


def _check_aliases(accounts: list[Account]) -> None:
    seen: dict[str, str] = {}
    for account in accounts:
        alias = account.cli_alias
        if alias in seen:
            msg = f"config: cli_alias {alias!r} is set on both {seen[alias]} and {account.name}"
            raise ConfigError(msg)
        if alias:
            seen[alias] = account.name


def _shim_dir(raw: object) -> str:
    value = _str_value(raw, "accounts.shim_dir")
    if value and not value.startswith(("/", "~/")):
        msg = f"config: accounts.shim_dir must be absolute or start with ~/ (got {value!r})"
        raise ConfigError(msg)
    return value


def _share(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        msg = "config: accounts.share must be a list of names"
        raise ConfigError(msg)
    for item in raw:
        if item not in SHAREABLE:
            msg = (
                f"config: accounts.share cannot list {item!r}; only configuration may be shared "
                f"({', '.join(SHAREABLE)})"
            )
            raise ConfigError(msg)
    if len(set(raw)) != len(raw):
        msg = "config: accounts.share lists a name twice"
        raise ConfigError(msg)
    return tuple(raw)


def _limit_percent(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not 0 < raw <= MAX_PERCENT:
        msg = (
            f"config: accounts.limit_percent must be a number above 0 and at most 100 (got {raw!r})"
        )
        raise ConfigError(msg)
    return float(raw)


def _choose(raw: object, where: str) -> str:
    if not isinstance(raw, str) or raw not in CHOOSE_MODES:
        msg = f'config: {where}.choose must be "order" or "quota" (got {raw!r})'
        raise ConfigError(msg)
    return raw


def _pools(
    raw: object, accounts: tuple[Account, ...]
) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], tuple[str, ...]]:
    """The pools with their members, and the names of those that choose by quota."""
    names = {a.name for a in accounts}
    pools: list[tuple[str, tuple[str, ...]]] = []
    by_quota: list[str] = []
    for name, table in _table(raw, "pools").items():
        where = f"pools.{name}"
        _check_name(name, "pool")
        if name in names:
            msg = f"config: {where}: accounts and pools share one namespace; {name!r} is an account"
            raise ConfigError(msg)
        body = _table(table, where)
        if "accounts" not in body or set(body) - {"accounts", "choose"}:
            msg = f"config: {where} takes the keys accounts and choose (accounts is required)"
            raise ConfigError(msg)
        if _choose(body.get("choose", "order"), where) == "quota":
            by_quota.append(name)
        members = body["accounts"]
        if not isinstance(members, list) or not members:
            msg = f"config: {where}.accounts must be a non-empty list of account names"
            raise ConfigError(msg)
        for member in members:
            if member not in names:
                msg = f"config: {where} names {member!r}, which is not an account"
                raise ConfigError(msg)
        if len(set(members)) != len(members):
            msg = f"config: {where} lists an account twice"
            raise ConfigError(msg)
        pools.append((name, tuple(members)))
    return tuple(pools), tuple(by_quota)


def _accounts(data: dict[str, object]) -> Accounts | None:
    if "accounts" not in data:
        for section in ("pools", "repos"):
            if section in data:
                msg = f"config: [{section}] needs [accounts]"
                raise ConfigError(msg)
        return None
    raw = _table(data["accounts"], "accounts")
    accounts: list[Account] = []
    for key, value in raw.items():
        if key in RESERVED_NAMES:
            if isinstance(value, dict):
                msg = f"config: [accounts.{key}]: {key!r} is reserved, not an account name"
                raise ConfigError(msg)
            continue
        if not isinstance(value, dict):
            msg = (
                f"config: unknown key accounts.{key} "
                "(known: default, share, shim_dir, limit_percent, [accounts.NAME])"
            )
            raise ConfigError(msg)
        accounts.append(_account(key, value))
    homes = [a.name for a in accounts if a.home]
    if len(homes) != 1:
        msg = (
            'config: exactly one account must have config_dir = "" (the home account, ~/.claude); '
            f"found {len(homes)}{': ' + ', '.join(homes) if homes else ''}"
        )
        raise ConfigError(msg)
    _check_aliases(accounts)
    pools, quota_pools = _pools(data.get("pools", {}), tuple(accounts))
    names = {a.name for a in accounts} | {p for p, _ in pools}
    default = _str_value(raw.get("default", homes[0]), "accounts.default")
    if default not in names:
        msg = f"config: accounts.default = {default!r} is not an account or pool"
        raise ConfigError(msg)
    return Accounts(
        accounts=tuple(accounts),
        default=default,
        share=_share(raw["share"]) if "share" in raw else SHAREABLE,
        pools=pools,
        repos=_repos(data.get("repos", {}), names),
        shim_dir=_shim_dir(raw.get("shim_dir", "")),
        limit_percent=_limit_percent(raw.get("limit_percent", 100)),
        quota_pools=quota_pools,
    )


def _repos(raw: object, names: set[str]) -> tuple[tuple[str, str], ...]:
    repos: list[tuple[str, str]] = []
    for glob, target in _table(raw, "repos").items():
        name = _str_value(target, f"repos.{glob!r}")
        if name not in names:
            msg = f"config: repos.{glob!r} = {name!r} is not an account or pool"
            raise ConfigError(msg)
        repos.append((glob, name))
    return tuple(repos)


def _check_keepalive_accounts(entries: tuple[Keepalive, ...], accounts: Accounts | None) -> None:
    for index, entry in enumerate(entries):
        if not entry.account:
            continue
        where = f"keepalive[{index}].account"
        if accounts is None:
            msg = f"config: {where} needs [accounts]"
            raise ConfigError(msg)
        if accounts.account(entry.account) is None:
            kind = "a pool" if accounts.pool(entry.account) else "not an account"
            msg = f"config: {where} = {entry.account!r} is {kind}; a keepalive names one account"
            raise ConfigError(msg)


def _picker_keys(raw: object) -> tuple[tuple[str, str], ...]:
    """`[picker] keys`: known verbs, usable keys, and no key bound twice."""
    keys: list[tuple[str, str]] = []
    for verb, value in _table(raw, "picker.keys").items():
        if verb not in PICKER_KEYS:
            known = ", ".join(sorted(PICKER_KEYS))
            msg = f"config: unknown verb picker.keys.{verb} (known: {known})"
            raise ConfigError(msg)
        key = _str_value(value, f"picker.keys.{verb}")
        if key and not PICKER_KEY.match(key):
            msg = f"config: picker.keys.{verb} = {key!r} is not an fzf key (e.g. x, ctrl-x, f5)"
            raise ConfigError(msg)
        if key_id(key) in RESERVED_KEYS:
            msg = f"config: picker.keys.{verb} = {key!r} is the picker's own key"
            raise ConfigError(msg)
        keys.append((verb, key))
    bound: dict[str, str] = {}
    for verb, key in {**PICKER_KEYS, **dict(keys)}.items():
        if key_id(key) in bound:  # `CTRL-X` and `ctrl-x` are one key; `A` and `a` are two
            msg = f"config: picker.keys: {key!r} is bound to both {bound[key_id(key)]} and {verb}"
            raise ConfigError(msg)
        if key:
            bound[key_id(key)] = verb
    return tuple(keys)


def _account_colors(raw: object, accounts: Accounts | None) -> tuple[tuple[str, str], ...]:
    """`[picker.account_colors]` checked, then every account's colour (`PickerConfig`'s field).

    A key must be an account and a value a colour; an account left out takes the palette's
    colour at its place in `[accounts]`.
    """
    chosen: dict[str, str] = {}
    for name, value in _table(raw, "picker.account_colors").items():
        where = f"picker.account_colors.{name}"
        if accounts is None:
            msg = f"config: {where} needs [accounts]"
            raise ConfigError(msg)
        if accounts.account(name) is None:
            known = ", ".join(a.name for a in accounts.accounts)
            msg = f"config: {where}: {name!r} is not an account (accounts: {known})"
            raise ConfigError(msg)
        colour = _str_value(value, where)
        if not colour_sgr(colour):
            names = ", ".join(n for n in COLOUR_NAMES if not n.startswith("bright-"))
            msg = (
                f"config: {where} = {colour!r} is not a colour "
                f"(one of: {names}; bright-<name>, e.g. bright-cyan; or #rrggbb)"
            )
            raise ConfigError(msg)
        chosen[name] = colour
    if accounts is None:
        return ()
    return tuple(
        (a.name, chosen.get(a.name, ACCOUNT_PALETTE[i % len(ACCOUNT_PALETTE)]))
        for i, a in enumerate(accounts.accounts)
    )


def _check_supervise(supervise: SuperviseConfig) -> None:
    if supervise.waiting_alert < 0:
        msg = "config: supervise.waiting_alert must be 0 (off) or a number of minutes"
        raise ConfigError(msg)
    if any(gap < 1 for gap in supervise.waiting_repeat):
        msg = "config: supervise.waiting_repeat must be a list of minutes, each 1 or more"
        raise ConfigError(msg)


def _str_list(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        msg = f"config: {where} must be a list of strings"
        raise ConfigError(msg)
    return tuple(raw)


def _bounded(raw: object, where: str, bounds: tuple[int, int]) -> int:
    low, high = bounds
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        msg = f"config: {where} must be a whole number of seconds from {low} to {high}"
        raise ConfigError(msg)
    return raw


def _flag(raw: object, where: str) -> bool:
    if not isinstance(raw, bool):
        msg = f"config: {where} must be bool, got {type(raw).__name__}"
        raise ConfigError(msg)
    return raw


def _webhook_url(raw: object, where: str) -> SplitResult:
    """The target's URL, split: http or https, a host, and nothing that could hold a secret.

    The messages never repeat the URL: one written with a password in it must not reach a log.
    """
    url = _str_value(raw, where)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        msg = f"config: {where} is not a URL ccs can read"
        raise ConfigError(msg) from error
    if parts.scheme not in WEBHOOK_SCHEMES or not parts.hostname or port == 0:
        msg = f"config: {where} must be an http:// or https:// URL with a host"
        raise ConfigError(msg)
    if parts.username is not None or parts.password is not None:
        msg = (
            f"config: {where} must not carry a user name or a password; "
            "use auth_env or auth_command"
        )
        raise ConfigError(msg)
    if parts.fragment or ALIAS_CONTROL.search(url) or " " in url:
        msg = f"config: {where} must not have a #fragment, a space or a control character"
        raise ConfigError(msg)
    return parts


def _webhook_events(raw: object, where: str) -> tuple[str, ...]:
    events = _str_list(raw, where)
    known = ", ".join(WEBHOOK_EVENTS)
    if not events or len(set(events)) != len(events) or set(events) - set(WEBHOOK_EVENTS):
        msg = f"config: {where} must list one or more of {known}, each once"
        raise ConfigError(msg)
    return events


def _webhook_auth(table: dict[str, object], where: str) -> tuple[str, tuple[str, ...]]:
    """`auth_env` and `auth_command`: where the secret comes from, never the secret."""
    env = _str_value(table.get("auth_env", ""), f"{where}.auth_env")
    command = _str_list(table.get("auth_command", []), f"{where}.auth_command")
    if env and command:
        msg = f"config: {where} takes auth_env or auth_command, not both"
        raise ConfigError(msg)
    if env and not ENV_NAME.match(env):
        msg = (
            f"config: {where}.auth_env must be the NAME of an environment variable "
            "(letters, digits and _), never the secret itself"
        )
        raise ConfigError(msg)
    if "auth_command" in table and (not command or not command[0]):
        msg = f'config: {where}.auth_command must be a command and its arguments, ["cmd", "arg"]'
        raise ConfigError(msg)
    return env, command


def _check_webhook_reach(hook: Webhook, parts: SplitResult, where: str) -> None:
    """Safe by default: this machine only, unless the entry says otherwise and protects itself."""
    if hook.loopback:
        return
    if not hook.allow_remote:
        msg = (
            f"config: {where}.url is not a loopback address (localhost, 127.0.0.1, ::1); "
            "a target on another machine needs allow_remote = true, https and authentication"
        )
        raise ConfigError(msg)
    if parts.scheme != "https":
        msg = f"config: {where}.url must be https:// for a target that is not loopback"
        raise ConfigError(msg)
    if not hook.authenticated:
        msg = f"config: {where} is not loopback, so it needs auth_env or auth_command"
        raise ConfigError(msg)


def _webhook(raw: object, where: str) -> Webhook:
    table = _table(raw, where)
    known = {f.name for f in fields(Webhook)}
    unknown = sorted(set(table) - known)
    if unknown:
        msg = f"config: unknown key {where}.{unknown[0]} (known: {', '.join(sorted(known))})"
        raise ConfigError(msg)
    missing = [key for key in ("name", "url") if key not in table]
    if missing:
        msg = f"config: {where} needs {', '.join(missing)}"
        raise ConfigError(msg)
    name = _str_value(table["name"], f"{where}.name")
    if not WEBHOOK_NAME.match(name):
        msg = (
            f"config: {where}.name = {name!r} is not a usable name (lowercase letters, digits, "
            "'-' and '_', starting with a letter or digit)"
        )
        raise ConfigError(msg)
    parts = _webhook_url(table["url"], f"{where}.url")
    env, command = _webhook_auth(table, where)
    hook = Webhook(
        name=name,
        url=parts.geturl(),
        events=_webhook_events(table.get("events", ["listing"]), f"{where}.events"),
        interval=_bounded(table.get("interval", 60), f"{where}.interval", WEBHOOK_INTERVAL),
        timeout=_bounded(table.get("timeout", 5), f"{where}.timeout", WEBHOOK_TIMEOUT),
        include_names=_flag(table.get("include_names", True), f"{where}.include_names"),
        auth_env=env,
        auth_command=command,
        allow_remote=_flag(table.get("allow_remote", False), f"{where}.allow_remote"),
    )
    _check_webhook_reach(hook, parts, where)
    return hook


def _webhooks(raw: object) -> tuple[Webhook, ...]:
    if not isinstance(raw, list):
        msg = "config: webhook must be an array of tables ([[webhook]])"
        raise ConfigError(msg)
    hooks: list[Webhook] = []
    for index, item in enumerate(raw):
        hook = _webhook(item, f"webhook[{index}]")
        if hook.name in {h.name for h in hooks}:
            msg = f"config: webhook name {hook.name!r} appears twice; names are identities"
            raise ConfigError(msg)
        hooks.append(hook)
    return tuple(hooks)


def parse_config(text: str, path: Path | None = None) -> Config:
    """Parse the file's text; `path` is only for messages."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        msg = f"config: {path or '<text>'}: {error}"
        raise ConfigError(msg) from error
    sections = {
        "new",
        "list",
        "picker",
        "attach",
        "trust",
        "send",
        "tmux",
        "logs",
        "supervise",
        "crew",
        "keepalive",
        "accounts",
        "pools",
        "repos",
        "aliases",
        "heavy",
        "webhook",
    }
    unknown = sorted(set(data) - sections)
    if unknown:
        known = ", ".join(sorted(sections))
        msg = f"config: unknown section(s) {', '.join(unknown)} (known: {known})"
        raise ConfigError(msg)
    new = _fill(NewDefaults, _table(data.get("new", {}), "new"), "new")
    check_permission(new.permission, "new.permission")
    if new.worktree not in {"auto", "never"}:
        msg = f'config: new.worktree = {new.worktree!r} must be "auto" or "never"'
        raise ConfigError(msg)
    if new.backend not in BACKENDS:
        msg = f'config: new.backend = {new.backend!r} must be "bg" or "tmux"'
        raise ConfigError(msg)
    tmux = _fill(TmuxConfig, _table(data.get("tmux", {}), "tmux"), "tmux")
    if not TMUX_SOCKET.match(tmux.socket):
        msg = f"config: tmux.socket = {tmux.socket!r} must be a plain name (letters, digits, - _)"
        raise ConfigError(msg)
    accounts = _accounts(data)
    keepalives = _keepalives(data.get("keepalive", []))
    _check_keepalive_accounts(keepalives, accounts)
    picker_table = dict(_table(data.get("picker", {}), "picker"))
    keys = _picker_keys(picker_table.pop("keys", {}))
    colors = _account_colors(picker_table.pop("account_colors", {}), accounts)
    picker = replace(_fill(PickerConfig, picker_table, "picker"), keys=keys, account_colors=colors)
    crew = _fill(CrewConfig, _table(data.get("crew", {}), "crew"), "crew")
    _check_crew_timeout(crew)
    if crew.max_sends_per_minute < 1:
        msg = "config: crew.max_sends_per_minute must be positive"
        raise ConfigError(msg)
    try:
        shlex.split(picker.options)
    except ValueError as error:
        msg = f"config: picker.options must be shell-quoted fzf options: {error}"
        raise ConfigError(msg) from error
    if crew.max_depth < 1 or crew.max_children < 1 or crew.max_room_members < 1:
        msg = "config: crew limits must be positive"
        raise ConfigError(msg)
    supervise = _fill(SuperviseConfig, _table(data.get("supervise", {}), "supervise"), "supervise")
    _check_supervise(supervise)
    heavy = _fill(HeavyConfig, _table(data.get("heavy", {}), "heavy"), "heavy")
    if heavy.slots < 1:
        msg = "config: heavy.slots must be at least 1"
        raise ConfigError(msg)
    return Config(
        new=new,
        list=_fill(ListDefaults, _table(data.get("list", {}), "list"), "list"),
        picker=picker,
        attach=_fill(AttachConfig, _table(data.get("attach", {}), "attach"), "attach"),
        trust=_fill(TrustConfig, _table(data.get("trust", {}), "trust"), "trust"),
        send=_fill(SendConfig, _table(data.get("send", {}), "send"), "send"),
        tmux=tmux,
        logs=_fill(LogsConfig, _table(data.get("logs", {}), "logs"), "logs"),
        supervise=supervise,
        keepalive=keepalives,
        accounts=accounts,
        crew=crew,
        aliases=_aliases(data.get("aliases", {}), accounts),
        heavy=heavy,
        webhooks=_webhooks(data.get("webhook", [])),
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
    # Claude's own folder, and why it is that one (`claude.folder`); None: `~/.claude`.
    claude_dir: Path | None = None
    claude_dir_why: str = ""
    # True when the caller's CLAUDE_CONFIG_DIR chose the folder: never "own" for a security check.
    claude_from_env: bool = False

    @classmethod
    def build(cls, home: Path, config: Config, environ: Mapping[str, str] | None = None) -> "Paths":
        """Paths under `home`. With no `[accounts]` Claude's folder follows `CLAUDE_CONFIG_DIR`.

        `environ` is the caller's environment (default: this process's). With `[accounts]` it is
        ignored: the home account's paths are the fixed ones.
        """
        env = ambient_env() if environ is None else environ
        found = folder.resolve(home, env)
        if config.accounts is not None:
            found = folder.Folder(home / ".claude", "the home account")
        return cls(
            home=home,
            config_file=config_path(home),
            trusted_dirs=home / ".config" / "cc" / "trusted-dirs",
            claude_json=folder.global_config(home, found, env),
            claude_dir=found.path,
            claude_dir_why=found.why,
            claude_from_env=found.from_env,
            log_dir=expand(config.logs.dir, home),
            state_dir=home / ".local" / "state" / "cc",
        )

    @property
    def started_file(self) -> Path:
        """0.7's list of the sessions cc started: read once, to migrate into `sessions_file`."""
        return self.state_dir / "started.json"

    @property
    def sessions_file(self) -> Path:
        """One record per conversation cc manages (issue #13 §1; `agent_sessions.sessions`)."""
        return self.state_dir / "sessions.json"

    @property
    def projects_dir(self) -> Path:
        """Claude's transcripts: `<folder>/projects/<encoded cwd>/<uuid>.jsonl` (read-only)."""
        return self.claude_folder / "projects"

    @property
    def claude_folder(self) -> Path:
        """Claude's folder: `~/.claude`, or what `CLAUDE_CONFIG_DIR` names with no `[accounts]`."""
        return self.claude_dir or self.home / ".claude"

    @property
    def transcript_cache(self) -> Path:
        return self.home / ".cache" / "cc" / "transcripts.json"

    def debug_log(self, session_id: str) -> Path:
        """A session's debug file: `<logdir>/<id>.debug.log`."""
        return self.log_dir / f"{session_id}.debug.log"
