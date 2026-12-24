"""The `ccs account …` commands and their MCP twins, over `agent_sessions.accounts`.

`add` makes an account's directory and its configuration links; it never edits config.toml (the
owner's file, often managed elsewhere) and prints the table to add when it is missing. `login`
runs Claude's own `claude auth login --claudeai` in the account's environment, then pins the login.
`status` checks one account and pins it the first time. `use` sets the temporary default for new
conversations. Nothing here reads or prints a credential, an email or an org.
"""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from agent_sessions import accounts
from agent_sessions.config import SHAREABLE, Account, Accounts, expand
from agent_sessions.core import (
    Context,
    bridge_problem,
    read_account_sessions,
    read_sessions_tolerant,
)
from agent_sessions.errors import CcError, ClaudeFailedError, SourceUnreadableError
from agent_sessions.registry import running_jobs

LOGIN_TIMEOUT = 1800.0  # an interactive browser login
HOME_SNIPPET = (
    "\n# and your existing ~/.claude login, as the home account:\n"
    '[accounts.home]\nconfig_dir = ""\n'
)


@dataclass(frozen=True)
class AccountRow:
    """One account as `ccs account ls` shows it."""

    name: str
    label: str
    directory: str
    home: bool
    login: str  # "claude.ai, max" | "not logged in" | "cannot read: …"
    fingerprint: str  # matches | not pinned | differs | ""
    live: int | None  # live sessions; None when its listing could not be read
    problems: tuple[str, ...] = ()
    override: bool = False  # the active override names it (or a pool holding it)
    status: dict[str, object] = field(default_factory=dict)
    cli_alias: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "label": self.label,
            "config_dir": self.directory,
            "home": self.home,
            "login": self.status or None,
            "fingerprint": self.fingerprint,
            "live_sessions": self.live,
            "override": self.override,
            "problems": list(self.problems),
            "cli_alias": self.cli_alias or None,
        }


@dataclass(frozen=True)
class AccountsReport:
    rows: tuple[AccountRow, ...]
    override: accounts.Override | None
    notices: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "accounts": [row.as_dict() for row in self.rows],
            "override": self.override.as_dict() if self.override else None,
            "notices": list(self.notices),
        }


def _row(
    ctx: Context,
    account: Account,
    live: int | None,
    override_members: tuple[str, ...],
    found: dict[str, frozenset[str]],
) -> AccountRow:
    home = ctx.paths.home
    pins = accounts.read_pins(ctx.paths)
    base = {
        "name": account.name,
        "label": account.label,
        "directory": str(accounts.account_dir(account, home)),
        "home": account.home,
        "live": live,
        "override": account.name in override_members,
        "cli_alias": account.cli_alias,
    }
    problems = accounts.entry_problems(account, home)
    try:
        status = accounts.auth_status(ctx.claude_for(account), home)
    except CcError as error:
        return AccountRow(
            **base, login=f"cannot read: {error}", fingerprint="", problems=tuple(problems)
        )
    login = (
        f"{status.auth_method or '?'}, {status.subscription_type or '?'}"
        if status.logged_in
        else "not logged in"
    )
    problems += accounts.identity_problems(account, home, status, pins.get(account.name))
    bridge = bridge_problem(ctx, account, found)
    problems += [bridge] if bridge else []
    return AccountRow(
        **base,
        login=login,
        fingerprint=accounts.fingerprint_state(status, pins.get(account.name)),
        problems=tuple(problems),
        status=status.as_dict(),
    )


def account_list(ctx: Context) -> AccountsReport:
    """Every account: its login, fingerprint, live sessions and whether the override names it."""
    table = accounts.table(ctx.config)
    notices: list[str] = []
    try:
        override = accounts.active_override(ctx.config, ctx.paths)
    except accounts.OverrideError as error:
        override, notices = None, [f"default override: {error}"]
    notices += accounts.usage_notices(ctx.config, ctx.paths)
    override_members = accounts.members(ctx.config, override.target) if override else ()
    sessions, unreadable = read_sessions_tolerant(ctx, include_all=False)
    counts = {
        a.name: None
        if a.name in unreadable
        else sum(1 for s in sessions if s.account == a.name and s.live)
        for a in table.accounts
    }
    with ThreadPoolExecutor(max_workers=len(table.accounts)) as pool:
        rows = tuple(
            pool.map(
                lambda a: _row(ctx, a, counts[a.name], override_members, running_jobs(sessions)),
                table.accounts,
            )
        )
    return AccountsReport(rows=rows, override=override, notices=tuple(notices))


def format_accounts(report: AccountsReport) -> str:
    header = ("ACCOUNT", "LOGIN", "FINGERPRINT", "LIVE", "DIR", "LABEL")
    table = [
        (
            f"{row.name}{' *' if row.override else ''}{' (home)' if row.home else ''}",
            row.login,
            row.fingerprint or "?",
            "?" if row.live is None else str(row.live),
            row.directory,
            row.label,
        )
        for row in report.rows
    ]
    widths = [max(len(cells[i]) for cells in (header, *table)) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()
        for cells in (header, *table)
    ]
    if report.override:
        lines.append(f"default override (*): {report.override.describe()}")
    lines.extend(report.notices)
    lines.extend(problem for row in report.rows for problem in row.problems)
    return "\n".join(lines)


def account_add(ctx: Context, name: str, config_dir: str) -> list[str]:
    """Create the account's directory (0700) and its configuration links; returns what it did.

    An existing directory must be empty, or already an account directory with no plain file where
    a link belongs. config.toml is never edited: when the account is not in it, the table to add
    is part of the output.
    """
    home = ctx.paths.home
    if config_dir.endswith("/") or not config_dir.startswith(("/", "~/")):
        msg = "--config-dir must be absolute (or ~/…) and must not end in '/'"
        raise CcError(msg)
    target = Path(str(expand(config_dir, home)))
    configured = ctx.config.accounts.account(name) if ctx.config.accounts else None
    if configured is not None and accounts.config_dir(configured, home) != str(target):
        msg = (
            f"{name} is configured with config_dir = {configured.config_dir!r}, not {config_dir!r}"
        )
        raise CcError(msg)
    if target.resolve() == (home / ".claude").resolve():
        msg = "--config-dir is ~/.claude, the home account's directory"
        raise CcError(msg)
    share = ctx.config.accounts.share if ctx.config.accounts else SHAREABLE
    account = Account(name=name, config_dir=config_dir)
    plan = Accounts(accounts=(account,), default=name, share=share)
    out: list[str] = []
    if target.is_symlink():
        msg = f"{target} is a link; an account directory must be real"
        raise CcError(msg)
    if target.exists():
        offending = [
            p.name
            for p in target.iterdir()
            if (p.name in share and not p.is_symlink())
            or (p.name in accounts.PER_ACCOUNT_ENTRIES and p.is_symlink())
        ]
        if offending:
            msg = f"{target} exists and holds {', '.join(sorted(offending))}; not adopting it"
            raise CcError(msg)
    else:
        target.mkdir(mode=0o700, parents=True)
        out.append(f"created {target} (0700)")
    made = accounts.link_shared(account, plan, home)
    if made:
        out.append(f"linked from ~/.claude: {', '.join(made)}")
    if configured is None:
        out.append(
            f"add this to ~/.config/cc/config.toml (or the file that manages it):\n\n"
            f'[accounts.{name}]\nconfig_dir = "{config_dir}"\n'
            + ("" if ctx.config.accounts else HOME_SNIPPET)
        )
    out.append(f"then: ccs account login {name}")
    return out


def account_relink(ctx: Context, name: str) -> list[str]:
    """Recreate the missing configuration links; a plain file in the way is refused, by name."""
    account = accounts.get(ctx.config, name)
    if account.home:
        return ["the home account links nothing"]
    made = accounts.link_shared(account, accounts.table(ctx.config), ctx.paths.home)
    return [f"linked {', '.join(made)}" if made else "every link is in place"]


@dataclass(frozen=True)
class StatusReport:
    name: str
    lines: tuple[str, ...]
    problems: tuple[str, ...]


def _why_unlisted(error: CcError) -> str:
    """What kind of failure a listing was, never claude's own text (it may name a login)."""
    if isinstance(error, ClaudeFailedError):
        return "claude exited with an error"
    if isinstance(error, SourceUnreadableError):
        return "claude did not answer, or its answer could not be read"
    return "it could not be read"


def account_status(ctx: Context, name: str, *, repin: bool = False) -> StatusReport:
    """Check one account; pin its login the first time (or again with `repin`)."""
    account = accounts.get(ctx.config, name)
    home = ctx.paths.home
    status = accounts.auth_status(ctx.claude_for(account), home)
    pins = accounts.read_pins(ctx.paths)
    lines = [f"directory: {accounts.account_dir(account, home)}"]
    if not status.logged_in:
        return StatusReport(
            name, (*lines, "login: not logged in"), (f"`ccs account login {name}`",)
        )
    lines.append(f"login: {status.auth_method}, {status.subscription_type or '?'}")
    lines.append(f"configDirectory: {status.config_directory}")
    pinned = pins.get(name)
    if (
        (pinned is None or repin)
        and status.fingerprint
        and status.auth_method == accounts.CLAUDE_AI
    ):
        accounts.pin(ctx.paths, name, status)
        lines.append("fingerprint: pinned now" if pinned is None else "fingerprint: re-pinned")
        pinned = accounts.read_pins(ctx.paths).get(name)
    else:
        lines.append(f"fingerprint: {accounts.fingerprint_state(status, pinned)}")
    others = [
        other
        for other, record in pins.items()
        if other != name and record.get("fingerprint") == status.fingerprint
    ]
    problems = accounts.identity_problems(account, home, status, pinned)
    problems += accounts.physical_problems(accounts.table(ctx.config), home)
    problems += accounts.entry_problems(account, home)
    try:
        listed = read_account_sessions(ctx, account, include_all=False)
    except CcError as error:
        lines.append(
            f"bridge owner: not checked (the account's session list: {_why_unlisted(error)})"
        )
    else:
        bridge = bridge_problem(ctx, account, running_jobs(listed))
        problems += [bridge] if bridge else []
    if others:
        problems.append(f"{name}: the same login as {', '.join(others)}")
    return StatusReport(name, tuple(lines), tuple(problems))


def account_login(ctx: Context, name: str) -> StatusReport:
    """`claude auth login --claudeai` as `name`, on this terminal; then pin the new login.

    Claude's own flow handles every credential; cc only sets the environment and waits.
    """
    account = accounts.get(ctx.config, name)
    claude = ctx.claude_for(account)
    try:
        done = subprocess.run(
            [str(claude.exe), "auth", "login", "--claudeai"],
            env=claude.child_env(),
            check=False,
            timeout=LOGIN_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        msg = f"`claude auth login` did not finish in {LOGIN_TIMEOUT:g} s"
        raise CcError(msg) from error
    if done.returncode != 0:
        msg = f"`claude auth login` exited {done.returncode}"
        raise CcError(msg)
    return account_status(ctx, name, repin=True)


def account_use(  # ruff: ignore[too-many-arguments] one keyword per `account use` flag
    ctx: Context,
    target: str | None,
    *,
    for_: str | None = None,
    until: str | None = None,
    clear: bool = False,
    set_by: str = "cli",
    now: datetime | None = None,
) -> tuple[accounts.Override | None, str]:
    """Set, show or clear the default override; returns it and a line to print."""
    accounts.table(ctx.config)
    now = now or datetime.now().astimezone()
    if clear:
        if target or for_ or until:
            msg = "--clear takes no target, --for or --until"
            raise CcError(msg)
        removed = accounts.clear_override(ctx.paths)
        return None, "default override cleared" if removed else "no default override was set"
    if target is None:
        if for_ or until:
            msg = "name an account or pool to use"
            raise CcError(msg)
        found = accounts.active_override(ctx.config, ctx.paths, now)
        return found, (
            f"default override: {found.describe()}" if found else "no default override is active"
        )
    if for_ and until:
        msg = "pass --for or --until, not both"
        raise CcError(msg)
    end: datetime | None = None
    if for_:
        end = now + accounts.parse_duration(for_)
    elif until:
        end = accounts.parse_until(until, now)
    accounts.drop_expired(ctx.paths, now)
    override = accounts.set_override(
        ctx.config, ctx.paths, target, until=end, set_by=set_by, now=now
    )
    return override, f"new sessions now go to {override.describe()}"


def override_for_minutes(minutes: float | None) -> str | None:
    """MCP's `for_minutes` as an `account use --for` duration."""
    if minutes is None:
        return None
    if minutes <= 0:
        msg = "for_minutes must be positive"
        raise CcError(msg)
    span = timedelta(minutes=minutes)
    return f"{int(span.total_seconds() // 60)}m"
