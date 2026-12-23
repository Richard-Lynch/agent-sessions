"""The zsh init file: static completion for ccs, `cc` and every alias, cached on disk.

`~/.cache/ccs/init.zsh` (under `$XDG_CACHE_HOME` when that is set) is written by every ccs run that
also syncs the alias shims, and only when its text would change, so `.zshrc` can source it
without starting Python. The completion is generated from the Typer command tree: commands,
options and their arguments are spelled out in zsh, and only an argument with a dynamic value (a
session, an account, a keepalive entry, a directory under `[new] code_dir`) asks ccs, through
Typer's own completion protocol. `ccs shell-init` prints the same text.
"""

import os
import re
import shlex
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from typer.core import TyperArgument, TyperCommand, TyperGroup, TyperOption

# The command's name: the cache directory, the zsh function prefix and the stamp line all come
# from it, so the rename to `agents` (#25) moves them together.
NAME = "ccs"
FILE = "init.zsh"
# The interactive name dotfiles gives ccs (a zsh function); completed like ccs itself.
INTERACTIVE = "cc"
# `ccs claude ARGS…` passes its arguments to claude: they complete as `claude`'s do (whatever
# completion the shell has for it).
PASSTHROUGH = "claude"
MODE = 0o644

_ROOT = f"_{NAME}_cmd"
_DYNAMIC = f"_{NAME}_dynamic"
# The file as `.zshrc` names it: the place `cache_path` picks, spelled in zsh.
_SOURCED = f"${{XDG_CACHE_HOME:-$HOME/.cache}}/{NAME}/{FILE}"
# Typer's own completion installers set up the slow completion this file replaces: not offered.
_SKIPPED_OPTIONS = frozenset({"--install-completion", "--show-completion"})


def cache_path(home: Path) -> Path:
    """Where the init file goes: `$XDG_CACHE_HOME/ccs/init.zsh`, else `~/.cache/ccs/init.zsh`.

    A relative `XDG_CACHE_HOME` is ignored, as the XDG spec says.
    """
    base = os.environ.get("XDG_CACHE_HOME", "")
    root = Path(base) if base and Path(base).is_absolute() else home / ".cache"
    return root / NAME / FILE


def stamp(version: str) -> str:
    """The init file's first line: which ccs wrote it."""
    return f"# {NAME} {version}"


def render(
    root: TyperGroup, executable: str, aliases: Mapping[str, Sequence[str]], version: str
) -> str:
    """The init file's text: completion for ccs, its interactive name and each alias.

    `aliases` is each alias and the arguments it puts in front.
    """
    parts = [
        stamp(version),
        f"# Written by {NAME} on every run that changes it; edit nothing here. In ~/.zshrc, after",
        f"# compinit: [[ -r {_SOURCED} ]] && source {_SOURCED}",
        "",
        _dynamic_function(executable),
        _entry_function(),
        _alias_function(aliases),
        *_command_functions(root, (), top=True),
        "if (( $+functions[compdef] )); then",
        f"  compdef _{NAME} {_q(NAME)} {_q(INTERACTIVE)}",
    ]
    if aliases:
        parts.append(f"  compdef _{NAME}_alias {' '.join(_q(a) for a in sorted(aliases))}")
    parts.append("fi")
    return "\n".join(parts) + "\n"


def write(path: Path, text: str) -> bool:
    """Write `text` to `path` unless it already holds exactly that; whether it wrote.

    Atomic (a temp file beside it, renamed over it), so a shell sourcing it never reads half.
    """
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass  # missing or unreadable: write it (a real problem shows up there)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        Path(tmp).chmod(MODE)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


# --- the zsh --------------------------------------------------------------------------------------


def _dynamic_function(executable: str) -> str:
    """The one place a TAB runs ccs: Typer's zsh protocol, over the words typed so far."""
    var = re.sub(r"\W", "_", f"_{Path(executable).name}_COMPLETE").upper()
    return (
        f"{_DYNAMIC}() {{\n"
        f'  eval $(env _TYPER_COMPLETE_ARGS="${{_{NAME}_words[1,$_{NAME}_current]}}" '
        f"{var}=complete_zsh {_q(executable)} 2>/dev/null)\n"
        "}\n"
    )


def _entry_function() -> str:
    """`_ccs`: keep the words as typed (Typer's protocol needs them all), then the root command."""
    return (
        f"_{NAME}() {{\n"
        f'  local -a _{NAME}_words=("${{words[@]}}")\n'
        f"  local _{NAME}_current=$CURRENT\n"
        f"  {_ROOT}\n"
        "}\n"
    )


def _alias_function(aliases: Mapping[str, Sequence[str]]) -> str:
    """An alias is `ccs ARGUMENTS… TYPED…`: complete exactly that.

    Its arguments go into the words (quoted, as if typed), so a subcommand among them completes as
    that subcommand, and what ccs itself looks up (a session) is asked for on the alias's account.
    """
    cases = "".join(
        f"    ({_case_word(alias)}) preset=({' '.join(_q(shlex.quote(a)) for a in aliases[alias])})"
        " ;;\n"
        for alias in sorted(aliases)
    )
    return (
        f"_{NAME}_alias() {{\n"
        "  local -a preset\n"
        "  case $service in\n"
        f"{cases}"
        "    (*) return 1 ;;\n"
        "  esac\n"
        '  words=("$words[1]" "${(@)preset}" "${(@)words[2,-1]}")\n'
        "  (( CURRENT += $#preset ))\n"
        f"  _{NAME}\n"
        "}\n"
    )


def _command_functions(
    command: TyperGroup | TyperCommand, path: tuple[str, ...], *, top: bool = False
) -> list[str]:
    """One zsh function per command, the groups dispatching to their subcommands' functions."""
    if isinstance(command, TyperGroup):
        subcommands = [
            (name, sub)
            for name, sub in command.commands.items()
            if isinstance(sub, TyperGroup | TyperCommand)
        ]
        functions = [_group_function(command, path, subcommands, top=top)]
        for name, sub in subcommands:
            functions.extend(_command_functions(sub, (*path, name)))
        return functions
    if path == (PASSTHROUGH,):
        return [f"{_function_name(path)}() {{\n  _normal\n}}\n"]
    return [_leaf_function(command, path)]


def _function_name(path: Sequence[str]) -> str:
    return _ROOT + "".join(f"__{word}" for word in path)


def _group_function(
    group: TyperGroup,
    path: tuple[str, ...],
    subcommands: list[tuple[str, TyperGroup | TyperCommand]],
    *,
    top: bool,
) -> str:
    listed = [
        _q(f"{_escape_colons(name)}:{_summary(sub.short_help or sub.help)}")
        for name, sub in subcommands
        if not sub.hidden
    ]
    dispatch = [
        f"        ({_case_word(name)}) {_function_name((*path, name))} && ret=0 ;;"
        for name, _ in subcommands
    ]
    # `ccs DIR` is `ccs new DIR`: the first word may be a directory as well as a command.
    dirs = "      _path_files -/ && ret=0\n" if top else ""
    # `(-)`: once there is a command, an option is the command's, though the group has one so named.
    specs = [*_option_specs(group), "'(-)1: :->command'", "'(-)*:: :->args'"]
    return (
        f"{_function_name(path)}() {{\n"
        '  local curcontext="$curcontext" state state_descr line ret=1\n'
        "  typeset -A opt_args\n"
        f"  _arguments -C -s -S {_continued(specs)} && ret=0\n"
        "  case $state in\n"
        "    (command)\n"
        f"      local -a commands=({' '.join(listed)})\n"
        f"      _describe -t commands {_q(' '.join((NAME, *path, 'command')))} commands && ret=0\n"
        f"{dirs}"
        "      ;;\n"
        "    (args)\n"
        '      curcontext="${curcontext%:*:*}:' + "-".join((NAME, *path)) + '-$words[1]:"\n'
        "      case $words[1] in\n"
        f"{chr(10).join(dispatch)}\n"
        "        (*) _default && ret=0 ;;\n"
        "      esac\n"
        "      ;;\n"
        "    (dynamic)\n"
        f"      {_DYNAMIC} && ret=0\n"
        "      ;;\n"
        "  esac\n"
        "  return ret\n"
        "}\n"
    )


def _leaf_function(command: TyperCommand, path: tuple[str, ...]) -> str:
    specs = [*_option_specs(command), *_argument_specs(command)]
    return (
        f"{_function_name(path)}() {{\n"
        '  local curcontext="$curcontext" state state_descr line ret=1\n'
        "  typeset -A opt_args\n"
        f"  _arguments -C -s -S {_continued(specs)} && ret=0\n"
        f"  [[ $state == dynamic ]] && {_DYNAMIC} && ret=0\n"
        "  return ret\n"
        "}\n"
    )


def _continued(specs: list[str]) -> str:
    return " \\\n    ".join(specs)


def _option_specs(command: TyperGroup | TyperCommand) -> list[str]:
    specs: list[str] = []
    for param in command.params:
        if not isinstance(param, TyperOption) or param.hidden:
            continue
        if _SKIPPED_OPTIONS.intersection(param.opts):
            continue
        names = [*param.opts, *param.secondary_opts]
        exclusive = "*" if param.multiple else f"({' '.join(names)})"
        summary = _summary(param.help)
        described = f"[{_bracketed(summary)}]" if summary else ""
        for name in names:
            if param.is_flag or param.count:
                specs.append(_q(f"{exclusive}{name}{described}"))
            else:
                joiner = "=" if name.startswith("--") else "+"
                message = _escape_colons(_metavar(param))
                specs.append(_q(f"{exclusive}{name}{joiner}{described}:{message}:{_action(param)}"))
    if command.add_help_option:
        specs.append(_q("--help[Show this message and exit.]"))
    return specs


def _argument_specs(command: TyperCommand) -> list[str]:
    specs: list[str] = []
    position = 0
    for param in command.params:
        if not isinstance(param, TyperArgument) or param.hidden:
            continue
        message = _escape_colons(_metavar(param))
        if param.nargs == -1:
            specs.append(_q(f"*:{message}:{_action(param)}"))
            break
        position += 1
        optional = "" if param.required else ":"
        specs.append(_q(f"{position}:{optional}{message}:{_action(param)}"))
    return specs


def _metavar(param: TyperArgument | TyperOption) -> str:
    word = param.metavar or (param.name or "").upper().rstrip("_")  # `for_` is FOR
    return word.strip("[]") or "VALUE"


def _action(param: TyperArgument | TyperOption) -> str:
    """How zsh completes the value: ask ccs (dynamic), paths, a fixed choice, or nothing."""
    described = param.type_descriptor
    if described.parameter_info.autocompletion is not None:
        return "->dynamic"
    if described.choices:
        return "(" + " ".join(_escape_word(str(c)) for c in described.choices) + ")"
    if described.is_path:  # a directory-only path (`file_okay=False`) offers only directories
        return "_files" if described.parameter_info.file_okay else "_path_files -/"
    return " "


def _summary(text: str | None) -> str:
    """A help text's first line, as one line, with the escapes Rich needs (see cli.py) undone."""
    first = (text or "").strip().split("\n\n")[0]
    return re.sub(r"(\\+)\[", _unescaped, " ".join(first.split()))


def _unescaped(match: re.Match[str]) -> str:
    """Rich's rule: an odd run of backslashes before `[` is escape plus literal pairs."""
    run = match[1]
    return "\\" * (len(run) // 2) + "[" if len(run) % 2 else match[0]


def _bracketed(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _escape_colons(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", "\\:")


def _escape_word(text: str) -> str:
    return re.sub(r"([\\\s():'\"`$])", r"\\\1", text)


def _case_word(text: str) -> str:
    """A command name as a `case` pattern: every character literal."""
    return re.sub(r"([^A-Za-z0-9_.-])", r"\\\1", text)


def _q(text: str) -> str:
    """One shell word, single-quoted."""
    return "'" + text.replace("'", "'\\''") + "'"
