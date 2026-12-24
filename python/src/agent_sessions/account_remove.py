"""`ccs account rm NAME`: the mirror of `ccs account add`. It never writes `config.toml`.

`add` makes the account's folder and its links, and prints the table to add. `rm` checks that
nothing uses the account, removes the links ccs made in its folder, and prints which config entries
to take out and where. The account stays configured until that is done by hand (or at the source,
when another tool renders the file).

It never touches the folder itself, a transcript, the Keychain or the login.

Links: only a name in `accounts.share` whose link points at exactly what `link_shared` makes
(`~/.claude/NAME`). A link is first renamed onto a placeholder file this run made at a random
dotted name (a folder that took the link's place cannot be renamed onto a file, so it never moves),
then read there: ours is deleted, anything else is put back by an operation that fails if the name
is taken (a new symlink, `os.link`), and if that fails it is kept where it is and the name is
counted as not finished. Nothing is ever overwritten, and the only thing deleted is a link this
run moved and read. Leftovers of a killed run are never deleted, only named. A program that writes
to this run's own random name on purpose is out of scope. Each name is handled on its own: an
error on one is reported, the others are still done, and the run says it is not finished.

The check for use does not follow, label or rename sessions: it uses a context that does not
follow (it does not claim to write nothing: reading cc's records may do the one-time move of
`started.json` to `sessions.json`, as any command that reads them).

Not locked against a launch or `ccs account use` at the same moment: nothing but links goes, and
the account stays configured, so the worst result is a session that starts without some shared
settings (`ccs account relink` makes the links again, `ccs doctor` says they are missing).
"""

import dataclasses
import errno
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions import accounts, core, sessions
from agent_sessions.claude import terminal_text, tmux
from agent_sessions.config import Account
from agent_sessions.core import Context, Where
from agent_sessions.errors import CcError, SourceUnreadableError


def safe(text: object) -> str:
    """`text` for one line of output: no control character (a name or an error may hold any)."""
    return terminal_text.printable(str(text)).replace("\n", " ")


@dataclass(frozen=True)
class Removal:
    """What `account_rm` did, as lines to print; `done` is False if a link could not be handled."""

    lines: list[str]
    done: bool


def in_use(ctx: Context, account: Account) -> list[str]:
    """What uses `account` now, or keeps ccs from telling: one plain line each (none: unused).

    Listed sessions that run (or are being started), recorded launches not listed yet, and every
    recorded session whose pane is on the tmux server, as `core.observe` reads it: a pane that runs
    with no Claude record is "cannot tell", never "stopped".
    """
    ctx = dataclasses.replace(ctx, following=False)  # does not follow, label or rename sessions
    try:
        records = sessions.read(ctx.paths)
        panes = core.agents_server(ctx).panes() or ()
    except SourceUnreadableError:
        return ["cannot tell whether a session uses it (cc's records or tmux could not be read)"]
    found, unreadable = core.read_sessions_tolerant(ctx, include_all=True)
    if account.name in unreadable:  # claude's own text may name a login: never printed
        return ["cannot tell whether a session uses it (its session list could not be read)"]
    out: list[str] = []
    used: set[str] = set()
    for session in found:
        starting = core.settled_state(ctx, session, records) is core.State.STARTING
        if session.account == account.name and (session.live or starting):
            used.add(session.session_id)
            out.append(f"session {session.name or session.ref} is running or starting on it")
    shown = {p.session for p in panes if not p.dead}
    home = accounts.table(ctx.config).home.name
    for uuid, record in records.items():
        if record.owner(home) == account.name and uuid not in used:
            out += _recorded(ctx, account, uuid, record, shown)
    return out + _override(ctx, account.name)


def _recorded(
    ctx: Context, account: Account, uuid: str, record: sessions.Record, shown: set[str]
) -> list[str]:
    """Whether a recorded session that is not running by the list is in use, or cannot be told."""
    who = record.name or uuid[:8]
    if core.launch_noted(record):
        return [f"session {who} was started moments ago and is not listed yet"]
    if tmux.session_name(uuid) not in shown:
        return []
    seen = core.observe(ctx, uuid, account)
    if seen.where in core.RUNNING:
        return [f"session {who} is running on it"]
    if seen.where is Where.UNKNOWN:
        return [f"cannot tell whether session {who} runs on it (a pane runs, claude lists none)"]
    return []


def _override(ctx: Context, name: str) -> list[str]:
    """The active default override naming the account (itself or in a pool), or why not read."""
    try:
        override = accounts.read_override(ctx.paths)
    except accounts.OverrideError as error:
        return [f"cannot tell whether the default override names it ({error})"]
    if (
        override is not None
        and override.active(datetime.now(tz=UTC))
        and name in accounts.members(ctx.config, override.target)
    ):
        return [f"the default override names {override.target} (`ccs account use --clear`)"]
    return []


def take_link(path: Path, target: Path) -> str:
    """Remove the link `path` if it is exactly a link to `target`: removed | gone | left (why).

    Raises:
        OSError: what was moved could not be put back; it is kept, and the error says where.
    """
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    os.close(fd)
    aside = Path(name)
    try:
        path.replace(aside)
    except FileNotFoundError:
        aside.unlink()
        return "gone"
    except (NotADirectoryError, IsADirectoryError):  # a folder took its place: it did not move
        aside.unlink()
        return "left (a folder of its own now)"
    try:
        moved = _target(aside)
    except OSError as error:
        msg = f"it could not be read ({error.strerror}); what was moved is {aside}"
        raise OSError(error.errno, msg) from error
    if moved == target:
        aside.unlink()
        return "removed"
    try:  # not ours: back, by an operation that fails if the name is taken
        if moved is None:
            os.link(aside, path, follow_symlinks=False)
        else:
            Path(path).symlink_to(moved)
    except OSError as error:
        msg = f"it changed and could not be put back ({error.strerror}); what was there is {aside}"
        raise OSError(error.errno, msg) from error
    aside.unlink()
    return "left (it changed while being read; put back)"


def _target(path: Path) -> Path | None:
    """Where the link `path` points; None if it is not a link or is gone; other errors raise."""
    try:
        return path.readlink()
    except OSError as error:
        if error.errno in {errno.EINVAL, errno.ENOENT}:
            return None
        raise


def _name_leftovers(base: Path, name: str) -> list[str]:
    """Name what a killed run left (`.NAME.xxxx`); never delete it."""
    return [
        f"{p.name} (set aside by an interrupted run; ccs does not delete it: look at it, "
        "and delete it or `mv` it back)"
        for p in sorted(base.glob(f".{name}.*"))
    ]


def _one(base: Path, name: str, target: Path) -> tuple[bool, list[str]]:
    """One shared name: (whether its link was removed, what is left to say about it)."""
    path = base / name
    left = _name_leftovers(base, name)
    found = _target(path)
    if found is None:
        if path.exists() or path.is_symlink():
            left.append(f"{name} (a file or folder of its own, not ccs's)")
        return False, left
    if found != target:
        left.append(f"{name} (a link to {found}, not ccs's)")
        return False, left
    result = take_link(path, target)
    if result not in {"removed", "gone"}:
        left.append(f"{name} ({result})")
    return result == "removed", left


def _links(
    account: Account, share: tuple[str, ...], home: Path
) -> tuple[list[str], list[str], bool]:
    """Remove ccs's links from the account's folder: (removed names, what is left, all handled)."""
    base = accounts.account_dir(account, home)
    if base.is_symlink():
        return [], [f"{base} is itself a link: nothing inside it was touched"], True
    removed: list[str] = []
    left: list[str] = []
    done = True
    for name in share:
        try:
            gone, notes = _one(base, name, home / ".claude" / name)
        except OSError as error:
            left.append(f"{name} (not finished: {error.strerror or error}; run it again)")
            done = False
            continue
        left += notes
        if gone:
            removed.append(name)
    return removed, left, done


def entries_to_remove(ctx: Context, account: Account) -> list[str]:
    """The config entries that name the account, each as a line to take out or change."""
    table, name = accounts.table(ctx.config), account.name
    lines = [
        f"[accounts.{name}] and everything under it",
        f"[picker.account_colors] {name}, if set",
    ]
    for pool, members in table.pools:
        if members == (name,):
            refs = [f'[repos] "{g}"' for g, t in table.repos if t == pool]
            if table.default == pool:
                refs.append("[accounts] default")
            lines.append(
                f"[pools.{pool}] has only {name}: replace the member, or remove the pool"
                + (f" (it is named by {', '.join(refs)})" if refs else "")
            )
        elif name in members:
            lines.append(f"[pools.{pool}]: take {name} out of its accounts")
    lines += [
        f'[repos] "{g}" = "{t}": remove it or name another' for g, t in table.repos if t == name
    ]
    lines += [
        f"[[keepalive]] key {e.key!r} runs on it" for e in ctx.config.keepalive if e.account == name
    ]
    named = {name, *(p for p, members in table.pools if members == (name,))}
    lines += [
        f"[aliases] {alias} mentions {name} or a pool of only it: check it"
        for alias, args in ctx.config.aliases
        if any(w in named or (w.rpartition("=")[2] in named and "=" in w) for w in args)
    ]
    if table.default == name:
        lines.append(f'[accounts] default = "{name}": name another account or pool')
    if account.cli_alias:
        lines.append(
            f"its cli_alias {account.cli_alias} goes with the table; the shim, at the next run"
        )
    lines.append("a repo's own .cc.toml may name it too; ccs does not search for those")
    return lines


def account_rm(ctx: Context, name: str) -> Removal:
    """Remove ccs's links for account `name` and say which config entries to take out.

    Raises:
        CcError: the account is unknown or is the home account, or something uses it, or ccs
            cannot tell: then nothing was changed.
    """
    account = accounts.get(ctx.config, name)
    if account.home:
        msg = f"{name} is the home account (~/.claude); the config needs exactly one"
        raise CcError(msg)
    using = in_use(ctx, account)
    if using:
        lines = [f"cannot remove {name}, nothing was changed:", *(f"  - {u}" for u in using)]
        raise CcError("\n".join(safe(line) for line in lines))
    table, home = accounts.table(ctx.config), ctx.paths.home
    removed, left, done = _links(account, table.share, home)
    folder = accounts.account_dir(account, home)
    path = ctx.paths.config_file
    lines = [f"account {name}: links removed: {', '.join(removed) if removed else 'none'}"]
    lines += [f"   link left: {item}" for item in left]
    lines += [
        f"   kept: {folder} (its login, history and transcripts) and its Keychain item",
        "",
        f"{name} is STILL CONFIGURED: ccs never writes the config. Take these out of {path}",
        "(or of the file that renders it, such as ansible-mac's; an edit to a rendered file is",
        "overwritten at its next render), then run `ccs account ls` to see it gone:",
        *(f"   - {entry}" for entry in entries_to_remove(ctx, account)),
    ]
    if not done:
        lines.insert(1, "   NOT FINISHED: a link could not be handled (see below); run it again")
    return Removal([safe(line) for line in lines], done)
