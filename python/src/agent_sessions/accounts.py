"""Several Claude subscription accounts (issue #14): every account concern cc has, in one place.

An account is a launch context: a Claude Code config directory someone logged in to, named in
`[accounts]`. With no `[accounts]` table nothing here changes anything: `account_env` is
`clean_env()` and `claude_paths` gives the fixed `~/.claude` paths cc always used.

- `account_env` / `adjust_env`: the environment of every claude cc starts. In multi-account mode
  the caller's own `CLAUDE_CONFIG_DIR` (and the other variables that name an identity) are dropped,
  and set again only for a non-home account, so the account never depends on who called cc.
  `CCS_ACCOUNT` names the chosen account (home included); it is never set without `[accounts]`.
- `claude_paths`: the account's directory, global config file (trust lives there), `projects/`
  and `jobs/`.
- The identity check: `claude auth status --json`, run in the launch's exact environment and
  folder, must report a claude.ai login in the account's directory whose fingerprint
  (sha256 of email and org id, the only thing stored) matches the one pinned in
  `~/.local/state/cc/accounts.json`. It inspects the result, so it covers every source of
  credentials (an API key in the environment, an `apiKeyHelper` in settings) without listing them.
- Selection for a NEW conversation: `--account`/`--pool` > the override (`ccs account use`) >
  the repo's `.cc.toml` > `[repos]` > `[accounts] default`. A pool is its first account that
  passes the identity check and is not cooling (`allocate`; evidence is `agent_sessions.usage`).
- The override file, `~/.config/cc/overrides.toml`, written only by cc, atomically.

cc never reads or stores a credential: logging in is Claude's own `/login`, run by the owner.
"""

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_sessions import quota, usage
from agent_sessions.claude import folder
from agent_sessions.claude.process import Claude, ambient_env, clean_env
from agent_sessions.claude.trust import trust_key
from agent_sessions.config import Account, Accounts, Config, Paths, expand
from agent_sessions.errors import CcError, ConfigError, SourceUnreadableError

# Variables that name the CALLER's identity: never passed on in multi-account mode.
_IDENTITY_ENV = re.compile(
    r"\A(CCS_ACCOUNT|CLAUDE_CONFIG_DIR|CLAUDE_SECURESTORAGE_CONFIG_DIR|CLAUDE_CODE_ACCOUNT_\w+)\Z"
)
# Credentials that would bill something other than the account's login. A launch with one set is
# refused early, by name (never its value); the identity check is the guarantee, this the message.
CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)
# Entries that belong to one account and must never be links (so conversations stay isolated).
PER_ACCOUNT_ENTRIES = (
    "projects",
    ".claude.json",
    ".config.json",
    ".credentials.json",
    "jobs",
    "daemon",
    "sessions",
)
CLAUDE_AI = "claude.ai"
SETTINGS_FLAGS = ("--settings", "--setting-sources")
REPO_FILE = ".cc.toml"
OVERRIDE_WARN_AGE = timedelta(hours=24)


def multi(config: Config) -> bool:
    """Multi-account mode: an `[accounts]` table exists."""
    return config.accounts is not None


def table(config: Config) -> Accounts:
    """The `[accounts]` table; only called in multi-account mode."""
    if config.accounts is None:
        msg = "no [accounts] in ~/.config/cc/config.toml; accounts are not configured"
        raise CcError(msg)
    return config.accounts


def get(config: Config, name: str) -> Account:
    """The account `name`, or a refusal naming the ones there are."""
    accounts = table(config)
    found = accounts.account(name)
    if found is None:
        known = ", ".join(a.name for a in accounts.accounts)
        kind = "a pool, not an account" if accounts.pool(name) else "not a configured account"
        msg = f"{name!r} is {kind} (accounts: {known})"
        raise CcError(msg)
    return found


def of_session(config: Config, name: str) -> Account | None:
    """The account a session's tag names: `None` in single-account mode (tag "")."""
    if config.accounts is None or not name:
        return None
    return get(config, name)


def config_dir(account: Account, home: Path) -> str:
    """`CLAUDE_CONFIG_DIR` for the account: "" (unset) for the home account, else the string."""
    return "" if account.home else str(expand(account.config_dir, home))


def account_dir(account: Account, home: Path) -> Path:
    """The account's directory on disk."""
    return home / ".claude" if account.home else Path(config_dir(account, home))


# --- the launch context ---------------------------------------------------------------------------


def adjust_env(
    base: Mapping[str, str], config: Config, account: Account | None, home: Path
) -> dict[str, str]:
    """`base` with only the account variables changed.

    With no `[accounts]`, or no account chosen, only a stale `CCS_ACCOUNT` is dropped.
    """
    if config.accounts is None or account is None:
        return {key: value for key, value in base.items() if key != "CCS_ACCOUNT"}
    env = {key: value for key, value in base.items() if not _IDENTITY_ENV.match(key)}
    env["CCS_ACCOUNT"] = account.name
    if not account.home:
        env["CLAUDE_CONFIG_DIR"] = config_dir(account, home)
    return env


def account_env(config: Config, account: Account | None, home: Path) -> dict[str, str]:
    """The environment of every claude cc runs for `account`: `clean_env()` with no accounts."""
    return adjust_env(clean_env(), config, account, home)


def inherited_env(config: Config, account: Account | None, home: Path) -> dict[str, str] | None:
    """For an exec (`attach`, `cc claude`): the inherited environment, account variables adjusted.

    `None` (exec unchanged) with no `[accounts]`, unless a stale `CCS_ACCOUNT` is inherited: that
    one is dropped, since nothing names an account.
    """
    environ = os.environ  # ruff: ignore[banned-api] an exec inherits this environment by design
    if config.accounts is None or account is None:
        if "CCS_ACCOUNT" not in environ:
            return None
        return {key: value for key, value in environ.items() if key != "CCS_ACCOUNT"}
    return adjust_env(environ, config, account, home)


def claude_for(claude: Claude, config: Config, account: Account | None, home: Path) -> Claude:
    """The `claude` whose children run as `account` (the same object with no `[accounts]`)."""
    if config.accounts is None or account is None:
        return claude
    return Claude(claude.exe, env=account_env(config, account, home))


def credential_vars(env: Mapping[str, str]) -> list[str]:
    """The credential variables present in `env`, by name only."""
    return [name for name in CREDENTIAL_ENV if name in env]


@dataclass(frozen=True)
class ClaudePaths:
    """Where one account's Claude Code keeps its files."""

    dir: Path
    global_config: Path  # login, trust, user-scope MCP servers
    projects: Path
    jobs: Path


def claude_paths(config: Config, account: Account | None, home: Path) -> ClaudePaths:
    """The account's paths; the fixed `~/.claude` ones for the home account.

    With no `[accounts]` it is the folder `CLAUDE_CONFIG_DIR` names (`claude.folder`). For another
    account Claude reads `<dir>/.config.json` when it exists, else `<dir>/.claude<suffix>.json`
    (the suffix is `-custom-oauth` when `CLAUDE_CODE_CUSTOM_OAUTH_URL` is set).
    """
    environ = ambient_env()
    if config.accounts is None:  # the one rule for a caller's `CLAUDE_CONFIG_DIR`
        found = folder.resolve(home, environ)
        base = found.path
        return ClaudePaths(
            base, folder.global_config(home, found, environ), base / "projects", base / "jobs"
        )
    if account is None or account.home:
        base = home / ".claude"
        return ClaudePaths(base, home / ".claude.json", base / "projects", base / "jobs")
    base = account_dir(account, home)
    return ClaudePaths(
        base, folder.global_config_in(base, environ), base / "projects", base / "jobs"
    )


def paths_for(paths: Paths, config: Config, account: Account | None) -> Paths:
    """`paths` with the account's global config file, so trust is granted where Claude reads it."""
    if config.accounts is None or account is None:
        return paths
    return replace(paths, claude_json=claude_paths(config, account, paths.home).global_config)


def transcript_cache(paths: Paths, account: Account | None) -> Path:
    """One transcript cache per account (each scan rewrites its whole cache)."""
    if account is None or account.home:
        return paths.transcript_cache
    return paths.transcript_cache.with_name(f"transcripts-{account.name}.json")


# --- physical checks ------------------------------------------------------------------------------


def physical_problems(accounts: Accounts, home: Path) -> list[str]:
    """Two accounts that are one directory on disk (an alias, nesting, `~/.claude` reused).

    Realpath is used only to reject aliases; the configured string is what Claude is given.
    """
    real = {a.name: account_dir(a, home).resolve() for a in accounts.accounts}
    home_real = (home / ".claude").resolve()
    problems = [
        f"{a.name}: {a.config_dir} is ~/.claude, the home account's directory"
        for a in accounts.accounts
        if not a.home and real[a.name] == home_real
    ]
    names = [a.name for a in accounts.accounts]
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            one, two = real[first], real[second]
            if one == two:
                problems.append(f"{first} and {second} are the same directory ({one})")
            elif one.is_relative_to(two) or two.is_relative_to(one):
                problems.append(f"{first} and {second} are nested ({one}, {two})")
    return problems


def entry_problems(account: Account, home: Path) -> list[str]:
    """Per-account entries that are links (or a linked account directory): names only."""
    base = account_dir(account, home)
    found: list[str] = []
    if not account.home and base.is_symlink():
        found.append(str(base))
    entries = [base / name for name in PER_ACCOUNT_ENTRIES if name != ".claude.json"]
    entries.append(home / ".claude.json" if account.home else base / ".claude.json")
    found.extend(str(path) for path in entries if path.is_symlink())
    return [f"{account.name}: {path} is a link; per-account files must be real" for path in found]


def share_state(account: Account, accounts: Accounts, home: Path) -> dict[str, str]:
    """Each shared name: `ok` (a link to ~/.claude/NAME), `missing`, or `diverged`."""
    if account.home:
        return {}
    base = account_dir(account, home)
    states: dict[str, str] = {}
    for name in accounts.share:
        link = base / name
        if link.is_symlink():
            ok = link.readlink() == home / ".claude" / name
            states[name] = "ok" if ok else "diverged"
        elif link.exists():
            states[name] = "diverged"
        else:
            states[name] = "missing"
    return states


def link_shared(account: Account, accounts: Accounts, home: Path) -> list[str]:
    """Create the missing share links; refuse (by name) a plain file or a foreign link."""
    base = account_dir(account, home)
    made: list[str] = []
    for name, state in share_state(account, accounts, home).items():
        if state == "diverged":
            msg = f"{base / name} exists and is not a link to ~/.claude/{name}; not replacing it"
            raise CcError(msg)
        if state == "missing":
            (base / name).symlink_to(home / ".claude" / name)
            made.append(name)
    return made


# --- identity -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthStatus:
    """What `claude auth status --json` said, minus anything identifying (only a hash is kept)."""

    logged_in: bool
    auth_method: str
    api_key_source: str
    config_directory: str
    subscription_type: str
    fingerprint: str  # "" when no email/orgId was reported

    def as_dict(self) -> dict[str, object]:
        return {
            "logged_in": self.logged_in,
            "auth_method": self.auth_method,
            "subscription_type": self.subscription_type,
        }


def fingerprint(email: str, org_id: str) -> str:
    return hashlib.sha256(f"{email}\0{org_id}".encode()).hexdigest()


def parse_auth_status(text: str) -> AuthStatus:
    """The fields cc checks; the email and org are hashed here and dropped."""
    try:
        data = json.loads(text)
    except ValueError as error:
        msg = "cannot read: `claude auth status --json` did not print JSON"
        raise SourceUnreadableError(msg) from error
    if not isinstance(data, dict):
        msg = "cannot read: `claude auth status --json` did not print an object"
        raise SourceUnreadableError(msg)

    def text_of(key: str) -> str:
        value = data.get(key)
        return value if isinstance(value, str) else ""

    email, org = text_of("email"), text_of("orgId")
    return AuthStatus(
        logged_in=data.get("loggedIn") is True,
        auth_method=text_of("authMethod"),
        api_key_source=text_of("apiKeySource"),
        config_directory=text_of("configDirectory"),
        subscription_type=text_of("subscriptionType"),
        fingerprint=fingerprint(email, org) if email and org else "",
    )


def auth_status(claude: Claude, cwd: Path) -> AuthStatus:
    """Ask the account's own `claude` (its environment already set) in `cwd`."""
    return parse_auth_status(claude.auth_status(cwd).stdout)


def pins_file(paths: Paths) -> Path:
    return paths.state_dir / "accounts.json"


def read_pins(paths: Paths) -> dict[str, dict[str, str]]:
    """Each account's pinned fingerprint record; an unreadable file is an error, not empty."""
    path = pins_file(paths)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as error:
        msg = f"cannot read: {path} is not JSON"
        raise CcError(msg) from error
    if not isinstance(data, dict):
        msg = f"cannot read: {path} is not an object"
        raise CcError(msg)
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def pin(paths: Paths, name: str, status: AuthStatus, now: datetime | None = None) -> None:
    """Record `name`'s fingerprint (a hash, the subscription type and the time; nothing else)."""
    if not status.fingerprint:
        msg = f"{name}: `claude auth status` reported no email/org to fingerprint"
        raise CcError(msg)
    path = pins_file(paths)
    with _locked(path.with_suffix(".lock")):
        pins = read_pins(paths)
        pins[name] = {
            "fingerprint": status.fingerprint,
            "subscription_type": status.subscription_type,
            "pinned_at": _iso(now or _now()),
        }
        _write_private(path, json.dumps(pins, indent=2) + "\n")


def expected_dir_matches(account: Account, home: Path, reported: str) -> bool:
    """Is `reported` (Claude's `configDirectory`) the account's directory?

    A non-home account must match its string exactly (Claude keys the login on it); the home
    account, run with the variable unset, reports its `~/.claude` however Claude spells it.
    """
    if not account.home:
        return reported == config_dir(account, home)
    return bool(reported) and Path(reported).resolve() == (home / ".claude").resolve()


def identity_problems(
    account: Account, home: Path, status: AuthStatus, pinned: dict[str, str] | None
) -> list[str]:
    """Why a launch under `account` would not bill that account's login (empty: it would)."""
    name = account.name
    if not status.logged_in:
        return [f"{name}: not logged in; `ccs account login {name}`"]
    problems: list[str] = []
    if status.auth_method != CLAUDE_AI:
        problems.append(f"{name}: authMethod is {status.auth_method or 'unknown'}, not claude.ai")
    if status.api_key_source:
        problems.append(f"{name}: an API key is in use (from {status.api_key_source})")
    if not expected_dir_matches(account, home, status.config_directory):
        problems.append(
            f"{name}: Claude's configDirectory is {status.config_directory or '(none)'}, "
            f"not {account_dir(account, home)}"
        )
    if pinned is None:
        problems.append(f"{name}: no login pinned yet; `ccs account status {name}` pins it")
    elif pinned.get("fingerprint") != status.fingerprint:
        problems.append(
            f"{name}: the login differs from the one pinned; after a deliberate re-login, "
            f"`ccs account status {name} --repin`"
        )
    return problems


def fingerprint_state(status: AuthStatus, pinned: dict[str, str] | None) -> str:
    if pinned is None:
        return "not pinned"
    return "matches" if pinned.get("fingerprint") == status.fingerprint else "differs"


def settings_problem(extra: tuple[str, ...], *, force: bool) -> str | None:
    """`auth status` cannot see `--settings`/`--setting-sources`: they need `--force-settings`."""
    if force:
        return None
    for word in extra:
        if word in SETTINGS_FLAGS or word.startswith(tuple(f"{f}=" for f in SETTINGS_FLAGS)):
            return (
                f"{word.split('=', 1)[0]} can change which login a session bills, and the "
                f"identity check cannot see it; pass --force-settings to launch anyway"
            )
    return None


@dataclass(frozen=True)
class Gate:
    """The launch gate's inputs for one account."""

    config: Config
    paths: Paths
    claude: Claude  # already bound to the account


def check_launch(gate: Gate, account: Account, cwd: Path) -> AuthStatus:
    """Refuse unless a launch of `account` in `cwd` would run as that account's pinned login."""
    home = gate.paths.home
    accounts = table(gate.config)
    problems = physical_problems(accounts, home) + entry_problems(account, home)
    env = gate.claude.child_env()
    problems.extend(
        f"{account.name}: {name} is set in the environment; it would bill something other than "
        f"the account's login (unset it)"
        for name in credential_vars(env)
    )
    if problems:
        raise CcError("; ".join(problems))
    status = auth_status(gate.claude, cwd)
    pinned = read_pins(gate.paths).get(account.name)
    problems = identity_problems(account, home, status, pinned)
    if problems:
        msg = f"not launching on {account.name}: " + "; ".join(problems)
        raise CcError(msg)
    return status


# --- the override (`ccs account use`) ------------------------------------------------------------


@dataclass(frozen=True)
class Override:
    """The temporary default for new conversations."""

    target: str
    set_at: datetime
    until: datetime | None
    set_by: str

    def active(self, now: datetime) -> bool:
        return self.until is None or self.until > now

    def describe(self) -> str:
        until = f"until {_local(self.until)}" if self.until else "until cleared"
        via = " from the phone" if self.set_by == "mcp" else ""
        return f"{self.target} {until} (set {_local(self.set_at)}{via})"

    def as_dict(self) -> dict[str, object]:
        return {
            "target": self.target,
            "until": _iso(self.until) if self.until else None,
            "set_at": _iso(self.set_at),
            "set_by": self.set_by,
        }


class OverrideError(CcError):
    """`overrides.toml` cannot be used; new sessions refuse until it is cleared."""


def override_file(paths: Paths) -> Path:
    return paths.config_file.parent / "overrides.toml"


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(when: datetime) -> str:
    local = when.astimezone()
    today = datetime.now(tz=local.tzinfo).date()
    return f"{local:%H:%M}" if local.date() == today else f"{local:%Y-%m-%d %H:%M}"


def _parse_time(value: object, where: str) -> datetime:
    if not isinstance(value, str):
        msg = f"{where} is not a time"
        raise OverrideError(msg)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        msg = f"{where} = {value!r} is not an ISO time"
        raise OverrideError(msg) from error
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def read_override(paths: Paths) -> Override | None:
    """The override as written (expired or not), `None` when there is none.

    Raises:
        OverrideError: the file is unreadable or malformed.
    """
    path = override_file(paths)
    fix = "`ccs account use --clear` removes it"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        msg = f"{path} is unreadable ({error}); {fix}"
        raise OverrideError(msg) from error
    body = data.get("default")
    if (
        set(data) != {"default"}
        or not isinstance(body, dict)
        or not isinstance(body.get("target"), str)
    ):
        msg = f"{path} is malformed (needs a [default] table with a target); {fix}"
        raise OverrideError(msg)
    until = body.get("until")
    return Override(
        target=body["target"],
        set_at=_parse_time(body.get("set_at"), f"{path}: set_at"),
        until=None if until is None else _parse_time(until, f"{path}: until"),
        set_by=str(body.get("set_by", "cli")),
    )


def active_override(config: Config, paths: Paths, now: datetime | None = None) -> Override | None:
    """The override that applies now, or `None`; fails closed on a bad file or unknown target."""
    found = read_override(paths)
    if found is None or not found.active(now or _now()):
        return None
    if found.target not in table(config).names():
        msg = (
            f"the default override names {found.target!r}, which config.toml no longer defines; "
            f"`ccs account use --clear` removes it"
        )
        raise OverrideError(msg)
    return found


def parse_duration(text: str) -> timedelta:
    """`5h`, `90m`, `1h30m`, `2d`."""
    parts = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?", text.strip())
    if not text.strip() or parts is None:
        msg = f"--for {text!r}: use a duration such as 5h, 90m, 1h30m or 2d"
        raise CcError(msg)
    days, hours, minutes = (int(g) if g else 0 for g in parts.groups())
    span = timedelta(days=days, hours=hours, minutes=minutes)
    if span <= timedelta(0):
        msg = f"--for {text!r} is not in the future"
        raise CcError(msg)
    return span


def parse_until(text: str, now: datetime) -> datetime:
    """`19:30` (today, or tomorrow once that time has passed) or an ISO date-time (local)."""
    local_now = now.astimezone()
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if clock:
        hour, minute = int(clock[1]), int(clock[2])
        if hour > 23 or minute > 59:  # ruff: ignore[magic-value-comparison] a clock's own limits
            msg = f"--until {text!r} is not a time of day"
            raise CcError(msg)
        when = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return when if when > local_now else when + timedelta(days=1)
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError as error:
        msg = f"--until {text!r}: use HH:MM or an ISO date-time such as 2026-12-13T09:00"
        raise CcError(msg) from error
    when = when if when.tzinfo else when.replace(tzinfo=local_now.tzinfo)
    if when <= now:
        msg = f"--until {text!r} is in the past"
        raise CcError(msg)
    return when


def set_override(
    config: Config,
    paths: Paths,
    target: str,
    *,
    until: datetime | None,
    set_by: str,
    now: datetime | None = None,
) -> Override:
    """Validate and write the override (replacing any earlier one)."""
    now = (now or _now()).replace(microsecond=0)  # what the file can hold
    accounts = table(config)
    if target not in accounts.names():
        msg = f"{target!r} is not an account or pool (known: {', '.join(accounts.names())})"
        raise CcError(msg)
    if until is not None and until <= now:
        msg = "the override's end is not in the future"
        raise CcError(msg)
    override = Override(target=target, set_at=now, until=until, set_by=set_by)
    lines = [
        "# Written by ccs (`ccs account use`). Do not edit; `ccs account use --clear` removes it.",
        "[default]",
        f'target = "{target}"',
        f'set_at = "{_iso(now)}"',
        *([f'until = "{_iso(until)}"'] if until else []),
        f'set_by = "{set_by}"',
    ]
    path = override_file(paths)
    with _locked(path.with_suffix(".lock")):
        _write_private(path, "\n".join(lines) + "\n")
    return override


def clear_override(paths: Paths) -> bool:
    """Remove the override; False when there was none."""
    path = override_file(paths)
    with _locked(path.with_suffix(".lock")):
        existed = path.exists()
        path.unlink(missing_ok=True)
    return existed


def drop_expired(paths: Paths, now: datetime | None = None) -> None:
    """Delete an override whose end has passed (expiry is derived when read; this only tidies)."""
    with contextlib.suppress(OverrideError):
        found = read_override(paths)
        if found is not None and not found.active(now or _now()):
            clear_override(paths)


# --- choosing the account for a new conversation -------------------------------------------------


@dataclass(frozen=True)
class Choice:
    """One rule that names an account or pool."""

    target: str
    chosen_by: str  # cli | override | repo | rule | default
    detail: str  # what the rule was, for --explain

    def describe(self) -> str:
        return self.detail


def repo_file(work_dir: Path) -> Path:
    """`.cc.toml` at the session folder's trust key (the repo root, else the folder)."""
    return trust_key(work_dir) / REPO_FILE


def _repo_choice(accounts: Accounts, work_dir: Path) -> Choice | None:
    path = repo_file(work_dir)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        msg = f"{path}: {error} (--account overrides it)"
        raise CcError(msg) from error
    keys = set(data)
    if len(keys) != 1 or not keys <= {"account", "pool"}:
        msg = f"{path} must hold exactly one of `account` or `pool`, nothing else ({sorted(keys)})"
        raise CcError(msg)
    key = keys.pop()
    name = data[key]
    if not isinstance(name, str):
        msg = f"{path}: {key} must be a name"
        raise CcError(msg)
    if key == "account":
        named: tuple[str, ...] | None = (name,) if accounts.account(name) else None
    else:
        named = accounts.pool(name)
    if named is None:
        msg = f"{path}: {key} = {name!r} is not one of your {key}s (--account overrides it)"
        raise CcError(msg)
    closed = [m for m in named if not (found := accounts.account(m)) or not found.repo_selectable]
    if closed:
        msg = (
            f"{path}: {key} = {name!r} includes {', '.join(closed)}, which a repo may not choose "
            f"(repo_selectable = false); --account overrides it"
        )
        raise CcError(msg)
    return Choice(name, "repo", f"{REPO_FILE} {key}={name}")


def _rule_choice(accounts: Accounts, work_dir: Path, home: Path) -> Choice | None:
    key = trust_key(work_dir)
    for glob, name in accounts.repos:
        pattern = Path(str(expand(glob, home)).rstrip("/") or "/")
        if _glob_match(key, pattern):
            return Choice(name, "rule", f"[repos] {glob!r}={name}")
    return None


def _glob_match(key: Path, pattern: Path) -> bool:
    # Segment by segment, as trusted-dirs does: "*" never crosses "/".
    k, p = key.parts, pattern.parts
    return len(k) == len(p) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(k, p, strict=True))


@dataclass(frozen=True)
class Selection:
    """The rule that decided, and the ones below it that it outranked."""

    choice: Choice
    outranked: tuple[Choice, ...]
    override: Override | None

    def explain(self) -> list[str]:
        lines = [f"chosen: {self.choice.target} by {self.choice.describe()}"]
        lines.extend(f"outranked: {c.describe()}" for c in self.outranked)
        return lines


def select(
    config: Config,
    paths: Paths,
    work_dir: Path,
    *,
    account: str | None = None,
    pool: str | None = None,
    now: datetime | None = None,
) -> Selection:
    """Precedence: `--account`/`--pool` > override > `.cc.toml` > `[repos]` > default."""
    accounts = table(config)
    found = _cli_choice(config, account, pool)
    try:
        override = active_override(config, paths, now)
    except OverrideError:
        if not found:
            raise  # fail closed: the owner asked for new sessions to go elsewhere
        override = None  # outranked by --account/--pool, which is the way past a bad file
    if override is not None:
        until = f"until {_local(override.until)}" if override.until else "until cleared"
        found.append(Choice(override.target, "override", f"override {override.target} ({until})"))
    try:
        repo = _repo_choice(accounts, work_dir)
    except CcError as error:
        if not found:
            raise
        # Outranked anyway (`--account` or the override is how a bad .cc.toml is overridden).
        repo = Choice("", "repo", f"{REPO_FILE} (unusable: {error})")
    rules = (repo, _rule_choice(accounts, work_dir, paths.home))
    found.extend(rule for rule in rules if rule is not None)
    found.append(Choice(accounts.default, "default", f"[accounts] default={accounts.default}"))
    return Selection(choice=found[0], outranked=tuple(found[1:]), override=override)


def _cli_choice(config: Config, account: str | None, pool: str | None) -> list[Choice]:
    if account and pool:
        msg = "--account and --pool cannot be combined; pass one"
        raise CcError(msg)
    if account:
        get(config, account)
        return [Choice(account, "cli", f"--account {account}")]
    if pool:
        if table(config).pool(pool) is None:
            msg = f"{pool!r} is not a configured pool"
            raise CcError(msg)
        return [Choice(pool, "cli", f"--pool {pool}")]
    return []


def members(config: Config, target: str) -> tuple[str, ...]:
    """The accounts a target names: itself, or a pool's members in order."""
    accounts = table(config)
    return (target,) if accounts.account(target) else accounts.pool(target) or ()


def quota_ranking(
    config: Config,
    target: str,
    usage_of: Callable[[str], usage.Status],
    numbers_of: Callable[[str], usage.Evidence | None],
    now: datetime,
) -> quota.Ranking | None:
    """How pool `target` ranks its usable accounts by quota; None unless it chooses by quota.

    Cooling and unreadable accounts are left out, as `allocate` leaves them out. Whatever goes
    wrong ranking, the answer is the pool's order with a note: choosing never stops a start.
    """
    table_ = table(config)
    if not table_.chooses_by_quota(target):
        return None
    usable = [
        n
        for n in members(config, target)
        if usage_of(n).kind in (usage.Kind.AVAILABLE, usage.Kind.UNKNOWN)
    ]
    if not usable:
        cooling = any(usage_of(n).kind is usage.Kind.COOLING for n in members(config, target))
        note = (
            "every usable account is cooling: a start takes the one whose cooling ends first"
            if cooling
            else "no account of the pool can be used"
        )
        return quota.Ranking((), (), decided=False, note=note)
    try:
        candidates = []
        for name in usable:
            windows = (numbers_of(name) or usage.Evidence()).windows
            candidates.append(
                quota.Candidate(
                    name,
                    get(config, name).weight,
                    windows.get("five_hour"),
                    windows.get("seven_day"),
                )
            )
        return quota.rank(candidates, now.timestamp())
    except Exception as error:  # ruff: ignore[blind-except] ranking must never stop a start
        note = f"could not rank by quota ({type(error).__name__}): using the pool's order"
        return quota.Ranking(tuple(usable), (), decided=False, note=note)


@dataclass(frozen=True)
class PoolOrder:
    """What `ccs usage` shows for a pool that chooses by quota."""

    pool: str
    ranking: quota.Ranking
    left_out: tuple[tuple[str, str], ...]  # (account, why) of those a start skips
    cooling_first: str = ""  # with nobody free: the account whose cooling ends first, and when


def quota_orders(config: Config, state_dir: Path, now: datetime) -> list[PoolOrder]:
    """The order a new session would use in each pool that chooses by quota (none otherwise)."""
    if config.accounts is None:
        return []
    limit = config.accounts.limit_percent
    found: list[PoolOrder] = []
    for pool, pool_members in config.accounts.pools:

        def usage_of(name: str) -> usage.Status:
            return usage.status(state_dir, name, limit=limit, now=now)

        ranking = quota_ranking(
            config, pool, usage_of, lambda name: usage.evidence_of(state_dir, name), now
        )
        if ranking is None:
            continue
        left_out = tuple((n, str(usage_of(n))) for n in pool_members if n not in ranking.order)
        first = ""
        if not ranking.order:
            ends = [
                (st.until, n)
                for n in pool_members
                if (st := usage_of(n)).kind is usage.Kind.COOLING and st.until is not None
            ]
            if ends:
                until, name = min(ends)
                first = f"{name} (cooling until {usage.when(until)})"
        found.append(PoolOrder(pool, ranking, left_out, first))
    return found


def format_orders(orders: list[PoolOrder]) -> str:
    """The lines `ccs usage` adds under its table, one block per pool that chooses by quota."""
    blocks: list[str] = []
    for order in orders:
        lines = [f"pool {order.pool} chooses by quota; a new session tries, in this order:"]
        if order.ranking.note:
            lines.append(f"  ({order.ranking.note})")
        reasons = {r.account: r.text for r in order.ranking.reasons}
        for rank, name in enumerate(order.ranking.order, 1):
            why = reasons.get(name)
            lines.append(f"  {rank}. {name}" + (f": {why}" if why else ""))
        if order.cooling_first:
            lines.append(f"  a start would use {order.cooling_first}")
        lines.extend(f"  -  {name}: left out, {why}" for name, why in order.left_out)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def quota_fields(orders: list[PoolOrder], name: str) -> list[dict[str, object]]:
    """For `ccs usage --json`: where account `name` stands in each pool that chooses by quota."""
    fields: list[dict[str, object]] = []
    for order in orders:
        reason = next((r for r in order.ranking.reasons if r.account == name), None)
        if name in order.ranking.order:
            fields.append(
                {
                    "pool": order.pool,
                    "rank": order.ranking.order.index(name) + 1,
                    "reason": reason.text if reason else "",
                    "per_day": reason.per_day if reason else None,
                }
            )
        elif any(n == name for n, _ in order.left_out):
            why = next(w for n, w in order.left_out if n == name)
            fields.append(
                {"pool": order.pool, "rank": None, "reason": f"left out, {why}", "per_day": None}
            )
    return fields


def allocate(
    config: Config,
    target: str,
    check: Callable[[Account], AuthStatus],
    usage_of: Callable[[str], usage.Status],
    ranking: quota.Ranking | None = None,
) -> tuple[Account, list[str]]:
    """The account a new conversation gets from `target`, with the notes that explain it.

    An account named directly is always used (after the launch check), with a note if it is
    cooling. A pool takes its accounts in order: the first that passes the launch check and is not
    cooling; "available" and "unknown" are both usable, "cannot tell" is not. When every usable
    account is cooling it takes the one whose cooling ends first, and says so. When none can be
    used it refuses, giving each account's reason.

    With a `ranking` (a pool that chooses by quota) the usable accounts are tried in its order,
    after the ones left out, which are listed as skipped as before.
    """
    names = members(config, target)
    if ranking is not None:
        usable = set(ranking.order)
        names = (*(n for n in names if n not in usable), *ranking.order)
    named = table(config).account(target)
    if named is not None:
        check(named)
        status = usage_of(target)
        return named, [f"{target} is {status}"] if status.kind is usage.Kind.COOLING else []
    passed_over: list[str] = []
    cooling: list[tuple[str, usage.Status]] = []
    for name in names:
        status = usage_of(name)
        if status.kind is usage.Kind.CANNOT_TELL:
            passed_over.append(f"{name}: usage {status}")
        elif status.kind is usage.Kind.COOLING:
            cooling.append((name, status))
        else:
            try:
                check(get(config, name))
            except CcError as error:
                passed_over.append(str(error))
            else:
                skipped = [f"{n} ({st})" for n, st in cooling] + passed_over
                return get(config, name), [f"pool {target}: skipped {s}" for s in skipped]
    for name, status in sorted(cooling, key=lambda c: c[1].until.timestamp() if c[1].until else 0):
        try:
            check(get(config, name))
        except CcError as error:
            passed_over.append(str(error))
            continue
        note = f"pool {target}: every usable account is cooling; using {name}, {status}"
        return get(config, name), [*(f"pool {target}: skipped {s}" for s in passed_over), note]
    reasons = passed_over or [f"no accounts in pool {target}"]
    msg = f"no account of pool {target} can launch: " + " | ".join(reasons)
    raise CcError(msg)


def usage_notices(config: Config, paths: Paths, now: datetime | None = None) -> list[str]:
    """Lines for `ccs list` and `account ls`: who is cooling until when, and where else to go.

    Local files only; whatever goes wrong gives no lines, never an error or a wait.
    """
    try:
        accounts = table(config)
        states = {
            a.name: usage.status(paths.state_dir, a.name, limit=accounts.limit_percent, now=now)
            for a in accounts.accounts
        }
    except Exception:  # ruff: ignore[blind-except] a listing never fails for a usage file
        return []
    kinds = (usage.Kind.AVAILABLE, usage.Kind.UNKNOWN)  # a known account first
    free = [n for k in kinds for n, s in states.items() if s.kind is k]
    lines: list[str] = []
    for name, status in states.items():
        if status.kind is usage.Kind.COOLING:
            other = next((n for n in free if n != name), None)
            how = (
                f"`ccs new --account {other}` or `ccs account use {other} --for 5h`"
                if other
                else ""
            )
            if other and states[other].kind is usage.Kind.AVAILABLE:
                hint = f"; {other} has usage left: {how}"
            elif other:
                hint = f"; {other}'s usage is not known, it can be tried: {how}"
            else:
                hint = "; no other account is free"
            lines.append(f"{name}: {status}{hint}")
        elif status.kind is usage.Kind.CANNOT_TELL:
            lines.append(f"{name}: usage evidence unreadable, pools skip it; {status.why}")
    return lines


# --- files cc owns --------------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(path: Path):  # ruff: ignore[missing-return-type-private-function] a generator context manager
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _write_private(path: Path, text: str) -> None:
    """Mode 0600, written to a temp file beside it and renamed: never torn."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        Path(tmp).chmod(0o600)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def check_config(config: Config, home: Path) -> None:
    """At load: the accounts' directories must be physically distinct."""
    if config.accounts is None:
        return
    problems = physical_problems(config.accounts, home)
    if problems:
        raise ConfigError("config: " + "; ".join(problems))
