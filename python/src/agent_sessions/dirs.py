"""Resolving `cc new DIR`: a path, a name under `[new] code_dir`, or something to clone.

Ported from `new_session.py`. A bare name is looked up under `code_dir` only when it is not a path
that exists from here; `owner/repo` is cloned with `gh`, a git URL with `git`, both into `code_dir`.
"""

import re
import shlex
import shutil
import subprocess
from pathlib import Path

from agent_sessions.errors import CcError

CLONE_TIMEOUT = 600.0
_GH_SLUG = re.compile(r"[\w.-]+/[\w.-]+")
_URL_PREFIXES = ("git@", "ssh://", "https://", "http://", "file://")


def _repo_name(target: str) -> str:
    tail = target.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail.removesuffix(".git")


def _clone(target: str, dest: Path, *, is_url: bool) -> list[str]:
    tool = "git" if is_url else "gh"
    exe = shutil.which(tool)
    if exe is None:
        msg = f"cloning {target} needs `{tool}`, which is not on PATH"
        raise CcError(msg)
    cmd = (
        [exe, "clone", "--", target, str(dest)]
        if is_url
        else [exe, "repo", "clone", target, str(dest)]
    )
    try:
        done = subprocess.run(
            cmd, check=False, timeout=CLONE_TIMEOUT, capture_output=True, text=True
        )
    except subprocess.TimeoutExpired as error:
        msg = f"clone did not finish in {CLONE_TIMEOUT:g} s: {shlex.join(cmd)}"
        raise CcError(msg) from error
    if done.returncode != 0:
        msg = f"clone failed ({done.returncode}): {shlex.join(cmd)}\n{done.stderr.strip()}"
        raise CcError(msg)
    return [f"cloned {target} -> {dest}"]


def resolve_dir(
    target: str, code_dir: Path, *, create: bool, clone: bool = True
) -> tuple[Path, list[str]]:
    """The directory a session will run in, and notes about anything done to get it.

    `clone=False` is for a check made before something is stopped: a URL or `owner/repo` that is
    not cloned yet is refused (nothing is fetched or created) instead of cloned.

    Raises:
        CcError: the target is unsafe, missing (without `create`) or cannot be cloned.
    """
    if target.startswith("-"):
        # git / gh would read it as an option (gh takes no `--` before the repo).
        msg = f"refusing a DIR that starts with '-': {target}"
        raise CcError(msg)
    is_url = target.startswith(_URL_PREFIXES)
    candidate = Path(target).expanduser()
    is_slug = (
        _GH_SLUG.fullmatch(target) is not None
        and not candidate.exists()
        and not (code_dir / target).exists()
    )
    if is_url or is_slug:
        repo = _repo_name(target)
        if repo in {"", ".", ".."}:
            msg = f"can't derive a repo name to clone into from: {target}"
            raise CcError(msg)
        dest = code_dir / repo
        if dest.exists():
            return dest, [f"using existing clone: {dest}"]
        if not clone:
            msg = (
                f"{target} is not cloned yet ({dest} does not exist): clone it first, "
                f"for example with `ccs new {target}`, then restart"
            )
            raise CcError(msg)
        return dest, _clone(target, dest, is_url=is_url)

    path = candidate
    if not path.is_absolute() and not path.exists() and (code_dir / target).exists():
        path = code_dir / target
    path = path.resolve()
    if path.exists():
        return path, []
    if not create:
        msg = f"directory does not exist: {path} (--create-dir creates it; owner/repo clones)"
        raise CcError(msg)
    path.mkdir(parents=True)
    return path, [f"created directory: {path}"]
