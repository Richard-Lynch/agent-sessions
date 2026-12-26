"""Run things in this checkout's devcontainer: the one bridge from the host.

managed by template-core.

    python3 tools/dev.py env               check the dk pin; write .env; recreate a stale container
    python3 tools/dev.py run <command...>  run a command in the devcontainer (started if needed)
    python3 tools/dev.py up                build/start this checkout's devcontainer
    python3 tools/dev.py down              stop and remove its containers (volumes are kept)
    python3 tools/dev.py clean             remove all it made in Docker: containers, volumes, images
    python3 tools/dev.py urls              host URLs of the dev servers' published ports
    python3 tools/dev.py mcp               MCP over stdio to this checkout's app (`.mcp.json`)
    python3 tools/dev.py dk <args...>      devkit-core's `dk` on the host, at the dev image's pin
    python3 tools/dev.py bootstrap [--local] [--public]
                                           a fresh copy to a green repo on GitHub (L1, resumable)
    python3 tools/dev.py --with-args <any of these>
                                           with the words of $ARGS after it, split as a shell splits
                                           them, run by none: a make target's ARGS

On the host, `make <target>` is `dev.py run make <target>` (make/bridge.mk), so a person, Claude
Code or a git hook runs exactly what CI runs. Inside the devcontainer (IN_DEVCONTAINER=1) `run`
runs the command directly.

Each checkout, git worktrees included, is its own compose project (compose.yaml), named
`<dir>-<hash of its path>` in .env. `env` also writes CONFIG_HASH, a hash of everything the dev
container is built from; the running container carries it as a label, and when it differs (a
template update, an added stack) `env` takes the project down so the next `devcontainer up`
rebuilds it. The devcontainer CLI runs `env` first (initializeCommand) from the CLI, the editor and
CI alike, so it is also where the image's devkit-core pin is proven before a build. Stdlib only;
needs docker (with compose), git and the devcontainer CLI (or npx) on the host.
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEVCONTAINER_CLI_VERSION = "0.91.0"
# What the dev container is built from: a change to any of these rebuilds it (S1).
HASHED = (".devcontainer/**/*", "compose.yaml", "*/services.yaml")
# Container ports the dev servers listen on, in any of this checkout's services; Docker assigns
# the host side (no fixed host ports).
DEV_PORTS = {
    "8000": "app (REST /api, /docs, MCP /mcp)",
    "8001": "docs",
    "5173": "web (Vite; /api and /mcp proxied to the app)",
}
# Images built for a checkout outside compose (the smoke test's) carry this label, valued with the
# checkout's path, so `clean` finds them.
CHECKOUT_LABEL = "template-core.checkout"
SHARED_VOLUMES = ("uv-cache", "pnpm-store")
# `dev.py mcp`: the app's dev server, started in the devcontainer if it is not answering.
APP_URL = "http://127.0.0.1:8000"
# `dk` on the host (`make repo-check|apply`: an admin gh token never enters the container, OD-9),
# at the commit the dev image installs: the pin has one home, .devcontainer/Dockerfile, with its
# release tag in the renovate comment on the line above.
DEVKIT_CORE = "https://github.com/Richard-Lynch/devkit-core"
DEVKIT_PIN = re.compile(
    r"^# +renovate: .*\bversion=(\S+)\nARG DEVKIT_CORE_REF=([0-9a-f]{40})$", re.MULTILINE
)
DEVKIT_INSTALL = "git+" + DEVKIT_CORE + "@${DEVKIT_CORE_REF}"
DEVKIT_USES = 2  # of that variable's name, the pin and the install: another could change either
# The pins proven so far, in the home directory: shared by every checkout and worktree, never part
# of a repo's content, and not mounted in the devcontainer (the git dir is).
DEVKIT_VERIFIED = Path(".cache", "template-core", "devkit-verified")
DEVKIT_TIMEOUT_S = 20
# `dk repo apply` deletes every ruleset that no file declares. These alone it may delete without
# being told: the template's own, of a stack that was removed.
OWN_RULESETS = {"ci-ansible", "ci-deploy", "ci-python", "ci-web"}
DELETE_RULESET = "--delete-ruleset"
# Git may ask nobody for a login: no terminal, no askpass program (an editor sets one), no ssh one.
GIT_NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS_REQUIRE": "never"}
# Claude Code waits 30 s for an MCP server (MCP_TIMEOUT); leave room for the bridge itself.
MCP_START_TIMEOUT_S = 25
# `bootstrap`: how long the first CI run may take to appear after the push.
CI_APPEAR_TIMEOUT_S = 120
# Git's per-invocation environment, set for hooks: `commit -a` / `commit <paths>` stage into
# index.lock or a temporary index (GIT_INDEX_FILE), and a worktree's GIT_DIR is in the main
# checkout. Forwarded so a hook run in the devcontainer sees the same repository state; the paths
# resolve there (the checkout and, for a worktree, the common .git are mounted at their host paths:
# compose.yaml's DEV_WORKSPACE and DEV_GIT_COMMON). An explicit list: the rest of the host's
# environment stays on the host.
GIT_ENV = (
    "GIT_INDEX_FILE",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_PREFIX",
)
# A bridged command runs under this wrapper, which writes its exit status to a file in the git dir
# (mounted at its host path; never tracked). Under docker-outside-of-docker's socat proxy the CLI's
# stream can be cut early and `devcontainer exec` still exits 0, with the command unfinished; a
# missing status is that, never a pass (a hook must not pass a check that never ran).
EXIT_STATUS = ["sh", "-c", '"$@"; echo "$?" > "$DEV_RUN_STATUS"', "sh"]


class DevError(Exception):
    """A host-side step failed."""


def in_devcontainer() -> bool:
    return os.environ.get("IN_DEVCONTAINER") == "1"


def cli() -> list[str]:
    """The devcontainer CLI: on PATH, else the pinned version through npx."""
    if shutil.which("devcontainer"):
        return ["devcontainer"]
    if shutil.which("npx"):
        return ["npx", "--yes", f"@devcontainers/cli@{DEVCONTAINER_CLI_VERSION}"]
    msg = "needs the devcontainer CLI or npx (node) on the host"
    raise DevError(msg)


def capture(*argv: str) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, check=False, cwd=ROOT)
    if result.returncode != 0:
        msg = f"{' '.join(argv)} failed ({result.returncode}): {result.stderr.strip()}"
        raise DevError(msg)
    return result.stdout.strip()


def project_name() -> str:
    """This checkout's compose project: its directory's name plus a hash of its path."""
    base = re.sub(r"[^a-z0-9_-]", "", ROOT.name.lower()).lstrip("-_") or "repo"
    return f"{base}-{hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]}"


def config_hash() -> str:
    """A hash of every file the dev container is built from."""
    digest = hashlib.sha256()
    for path in sorted({p for pattern in HASHED for p in ROOT.glob(pattern) if p.is_file()}):
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


def git_common_dir() -> Path:
    """The git directory, which for a worktree lives in its main checkout (outside ROOT)."""
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    return Path(result.stdout.strip()) if result.returncode == 0 else ROOT


def env_file() -> str:
    # DEV_WORKSPACE is the path exactly as the devcontainer CLI names it (no symlinks resolved).
    return (
        f"COMPOSE_PROJECT_NAME={project_name()}\n"
        f"CONFIG_HASH={config_hash()}\n"
        f"DEV_WORKSPACE={ROOT}\n"
        f"DEV_GIT_COMMON={git_common_dir()}\n"
    )


def compose(*argv: str) -> list[str]:
    return ["docker", "compose", "--project-directory", str(ROOT), *argv]


def dev_container() -> dict[str, str] | None:
    """The labels of this project's dev container, running or stopped, if there is one."""
    ids = capture(
        "docker",
        "ps",
        "--all",
        "--quiet",
        "--filter",
        f"label=com.docker.compose.project={project_name()}",
        "--filter",
        "label=com.docker.compose.service=dev",
    ).split()
    if not ids:
        return None
    labels = json.loads(capture("docker", "inspect", ids[0]))[0]["Config"]["Labels"]
    return labels or {}


def env() -> None:
    """Write .env, make the shared volumes, and drop a stale dev container so it is rebuilt."""
    path = ROOT / ".env"
    body = env_file()
    if not path.is_file() or path.read_text() != body:
        path.write_text(body)
    for volume in SHARED_VOLUMES:
        capture("docker", "volume", "create", volume)
    labels = dev_container()
    if labels is None:
        return
    stale = labels.get("config_hash") != config_hash()
    # Started by `docker compose up` rather than the devcontainer CLI: `exec` can't find it (S1).
    foreign = "devcontainer.local_folder" not in labels
    if stale or foreign:
        why = "its config changed" if stale else "it was not started by the devcontainer CLI"
        print(f"dev.py: recreating the dev container ({why})", file=sys.stderr)
        subprocess.run(compose("down", "--remove-orphans"), check=True, stdout=sys.stderr, cwd=ROOT)


def container_id() -> str | None:
    """This checkout's running devcontainer, if any.

    By both labels the devcontainer CLI looks it up by: a second devcontainer of this folder
    (`.devcontainer/<name>/`) has the same folder and another config file.
    """
    folder = f"label=devcontainer.local_folder={ROOT}"
    config = f"label=devcontainer.config_file={ROOT / '.devcontainer' / 'devcontainer.json'}"
    ids = capture("docker", "ps", "--quiet", "--filter", folder, "--filter", config)
    return ids.splitlines()[0] if ids else None


def up() -> None:
    """Start the devcontainer if it is not running. Progress goes to stderr: stdout stays clean."""
    devkit_ref()  # before any docker call
    env()
    if container_id():
        return
    argv = [*cli(), "up", "--workspace-folder", str(ROOT)]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=False)
    if result.returncode != 0:
        msg = f"devcontainer up failed ({result.returncode})"
        raise DevError(msg)


def run(command: list[str]) -> int:
    """Run ``command`` in the devcontainer and return its exit code."""
    if not command:
        msg = "nothing to run"
        raise DevError(msg)
    if in_devcontainer():
        return subprocess.run(command, check=False).returncode
    up()
    env = [f"--remote-env={name}={os.environ[name]}" for name in GIT_ENV if name in os.environ]
    with tempfile.TemporaryDirectory(prefix="dev-run-", dir=git_common_dir()) as scratch:
        status = Path(scratch) / "status"
        env.append(f"--remote-env=DEV_RUN_STATUS={status}")
        argv = [*cli(), "exec", "--workspace-folder", str(ROOT), *env, *EXIT_STATUS, *command]
        returncode = subprocess.run(argv, check=False).returncode
        if status.is_file():
            return int(status.read_text())
    if returncode != 0:
        return returncode  # the CLI's own failure: no container, no such command
    msg = f"{command[0]} never reported its exit status: the devcontainer's output was cut short"
    raise DevError(msg)


def down() -> None:
    env()
    subprocess.run(compose("down", "--remove-orphans"), check=True, cwd=ROOT)


def clean() -> None:
    """Remove everything this checkout made in Docker.

    Its compose project (containers, network, its volumes, the images it built) and the images
    the devcontainer CLI layered on them, plus images labelled for this checkout. Shared caches (the
    uv-cache and pnpm-store volumes, the build cache) stay.
    """
    env()
    images: set[str] = set()
    project = f"label=com.docker.compose.project={project_name()}"
    for cid in capture("docker", "ps", "--all", "--quiet", "--filter", project).split():
        image = json.loads(capture("docker", "inspect", cid))[0]["Config"]["Image"]
        images |= {image, image.removesuffix("-uid")}
    subprocess.run(
        compose("down", "--volumes", "--rmi", "local", "--remove-orphans"),
        check=True,
        stdout=sys.stderr,
        stderr=sys.stderr,
        cwd=ROOT,
    )
    images.add(f"{project_name()}-dev")
    checkout = f"label={CHECKOUT_LABEL}={ROOT}"
    images |= set(capture("docker", "images", "--quiet", "--filter", checkout).split())
    for name in sorted(images):
        exists = ["docker", "image", "inspect", name]
        if subprocess.run(exists, capture_output=True, check=False).returncode != 0:
            continue  # by name or by id: already gone (or never built)
        # Best effort: an image another container still uses stays, and says so.
        result = subprocess.run(
            ["docker", "image", "rm", name], capture_output=True, text=True, check=False
        )
        note = "removed" if result.returncode == 0 else f"kept ({result.stderr.strip()})"
        print(f"image {name}: {note}")


def urls() -> None:
    """Print where each published dev port of this checkout's services is reachable on the host."""
    project = os.environ.get("CHECKOUT_ID", "") if in_devcontainer() else project_name()
    label = f"label=com.docker.compose.project={project}"
    ids = capture("docker", "ps", "--quiet", "--filter", label).split()
    if not ids:
        msg = "the devcontainer is not running: `make up`"
        raise DevError(msg)
    services = json.loads(capture("docker", "inspect", *ids))
    for port, what in DEV_PORTS.items():
        for service in services:
            for binding in (service["NetworkSettings"]["Ports"] or {}).get(f"{port}/tcp") or []:
                print(f"{what}: http://{binding['HostIp'] or '127.0.0.1'}:{binding['HostPort']}")


def quietly(*command: str) -> bool:
    """Run in the devcontainer with all output on stderr; True on success.

    stdin is /dev/null: it belongs to the MCP client, and a `devcontainer exec` would read it.
    """
    argv = [sys.executable, str(Path(__file__).resolve()), "run", *command]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=False)
    return result.returncode == 0


def mcp() -> None:
    """Bridge stdio to this checkout's MCP server, starting the devcontainer and server if needed.

    The command in `.mcp.json` is the same in every checkout and worktree; no host port is
    involved, so parallel checkouts never reach each other. stdout carries the MCP protocol only.
    """

    def healthy() -> bool:
        return quietly("curl", "--silent", "--fail", "--output", "/dev/null", f"{APP_URL}/healthz")

    up()
    if not healthy():
        print("starting the dev server (`make serve`) in the devcontainer", file=sys.stderr)
        quietly("bash", "-c", "setsid nohup make serve > /tmp/serve.log 2>&1 < /dev/null &")
        deadline = time.monotonic() + MCP_START_TIMEOUT_S
        while not healthy():
            if time.monotonic() > deadline:
                msg = f"dev server not healthy after {MCP_START_TIMEOUT_S}s: see /tmp/serve.log"
                raise DevError(msg)
            time.sleep(1)
    bridge = ["uv", "--directory", "python", "run", "fastmcp", "run", f"{APP_URL}/mcp"]
    argv = [*cli(), "exec", "--workspace-folder", str(ROOT), *bridge, "--no-banner"]
    os.execvp(argv[0], argv)


def devkit_ref() -> str:
    """The devkit-core commit the dev image installs, proven to be its release tag's.

    GitHub serves a fork's commits through the upstream URL, so a commit alone proves nothing; a
    tag is devkit-core's own. Everything that runs devkit-core calls this first. It fails closed:
    a pin is trusted only once devkit-core has confirmed it, which is then remembered.
    """
    text = (ROOT / ".devcontainer" / "Dockerfile").read_text()
    found = DEVKIT_PIN.search(text)
    code = re.sub(r"^\s*#.*", "", text, flags=re.MULTILINE)
    # Counted in the letters alone, as Docker joins a name split by `\` or quotes.
    uses = re.sub(r"\W", "", code).count("DEVKIT_CORE_REF")
    if found is None or DEVKIT_INSTALL not in code or uses != DEVKIT_USES:
        msg = (
            ".devcontainer/Dockerfile must have DEVKIT_CORE_REF in two places only:"
            " `ARG DEVKIT_CORE_REF=<commit>`, right below its renovate comment with"
            f" `version=<tag>`, and the install line's `{DEVKIT_INSTALL}`: undo the change to it"
        )
        raise DevError(msg)
    tag, sha = found.groups()
    entry, cache = f"{DEVKIT_CORE} {tag} {sha}", devkit_cache()
    with contextlib.suppress(OSError):  # no cache yet, or unreadable: ask
        if cache and entry in cache.read_text(errors="replace").splitlines():
            return sha
    actual = devkit_tag(tag)
    if actual != sha:
        msg = (
            f".devcontainer/Dockerfile pins devkit-core {tag} at {sha}, but {DEVKIT_CORE} has"
            f" {f'that tag at {actual}' if actual else 'no such tag'}: undo the change to the pin"
        )
        raise DevError(msg)
    with contextlib.suppress(OSError):  # can't be remembered: asked again next time
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with cache.open("a") as file:
                file.write(f"{entry}\n")
    return sha


def devkit_cache() -> Path | None:
    """Where proven pins are remembered; None if that, or the home, is in the checkout."""
    with contextlib.suppress(RuntimeError):
        path = Path.home().absolute() / DEVKIT_VERIFIED
        inside = any(p.is_relative_to(ROOT.resolve()) for p in (path, path.resolve()))
        return None if inside else path
    return None


def devkit_tag(tag: str) -> str | None:
    """The commit ``tag`` points to in devkit-core itself, or None if it has no such tag.

    Run outside the checkout, whose own git config could send the URL elsewhere.
    """
    ref = f"refs/tags/{tag}"
    peeled = ref + "^{}"  # an annotated tag's commit; a lightweight tag is one itself
    print(f"dev.py: checking devkit-core {tag} at {DEVKIT_CORE} (once per pin)", file=sys.stderr)
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV} | GIT_NO_PROMPT
    if devkit_cache() is None:  # the home is the checkout's, and so is its .gitconfig
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        with subprocess.Popen(
            ["git", "-c", "credential.helper=", "ls-remote", DEVKIT_CORE, ref, peeled],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            cwd=ROOT.anchor,
            env=env,
            start_new_session=True,  # no terminal for ssh to ask on
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=DEVKIT_TIMEOUT_S)
            except BaseException:  # a timeout or Ctrl-C: git's http helper would outlive git
                os.killpg(process.pid, signal.SIGKILL)
                raise
        why = f"git exited {process.returncode}: {' '.join(stderr.split())}"
        if process.returncode == 0:
            answer = [re.fullmatch(r"([0-9a-f]{40})\t(\S+)", s) for s in stdout.splitlines()]
            commits = {found[2]: found[1] for found in answer if found}
            if len(commits) == len(answer):  # every line is a ref, each named once
                return commits.get(peeled) or commits.get(ref)
            why = "its answer is not a list of refs"
    except subprocess.TimeoutExpired:
        why = f"no answer in {DEVKIT_TIMEOUT_S}s"
    except OSError as error:
        why = str(error)
    msg = f"cannot verify devkit-core {tag} at {DEVKIT_CORE}: {why}; run once online"
    raise DevError(msg)


def undeclared_rulesets() -> dict[str, str]:
    """The repo's own live rulesets that no file in .github/rulesets/ declares: name -> API path."""
    folder = ROOT / ".github" / "rulesets"
    if not folder.is_dir():
        return {}  # `dk` deletes none then
    declared = {json.loads(path.read_text())["name"] for path in folder.glob("*.json")}
    repo = capture("gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
    path = f"repos/{repo}/rulesets"
    live = json.loads(capture("gh", "api", f"{path}?includes_parents=false&per_page=100"))
    return {one["name"]: f"{path}/{one['id']}" for one in live if one["name"] not in declared}


def keep_rulesets(args: list[str]) -> list[str]:
    """``args`` for `dk repo apply`, once each ruleset it would delete is one it was told to.

    A repo may have rules that the template knows nothing of, such as who creates its release tags,
    and GitHub keeps no copy of a deleted one. So an apply that would delete one stops before it
    changes anything, unless `--delete-ruleset <name>` names it; then its JSON is printed first.
    """
    told, options = args[3::2], args[2::2]
    if args[:2] != ["repo", "apply"] or any(option != DELETE_RULESET for option in options):
        msg = f"`dk repo apply` takes only {DELETE_RULESET} <name> here, not: {' '.join(args)}"
        raise DevError(msg)
    if len(told) != len(options):
        msg = f"{DELETE_RULESET} needs a name"
        raise DevError(msg)
    undeclared = undeclared_rulesets()
    if wrong := [name for name in told if name not in undeclared]:
        msg = f"{DELETE_RULESET}: no undeclared ruleset {', '.join(map(repr, wrong))} on GitHub"
        raise DevError(msg)
    if unasked := sorted(undeclared.keys() - OWN_RULESETS - set(told)):
        msg = (
            "nothing applied: GitHub has rulesets that no file in .github/rulesets/ declares, and"
            f" this would delete them: {', '.join(map(repr, unasked))}. Declare each in a file"
            " there, with its bypass_actors, or name it to delete it:"
            f" ARGS=\"{DELETE_RULESET} '<name>'\""
        )
        raise DevError(msg)
    for name in sorted(undeclared):
        was = capture("gh", "api", undeclared[name])
        print(f"deleting the ruleset {name!r}, which was: {was}", file=sys.stderr)
    return args[:2]


def host_dk(args: list[str]) -> None:
    """Run `dk` on the host through uvx, at the dev image's pin (cached after the first run)."""
    if not shutil.which("uvx"):
        msg = "needs uv (uvx) on the host"
        raise DevError(msg)
    source = f"git+{DEVKIT_CORE}@{devkit_ref()}#subdirectory=python"
    if {"repo", "apply"} <= set(args):
        args = keep_rulesets(args)
    os.execvp("uvx", ["uvx", "--from", source, "--python", "3.14", "dk", *args])


def step(what: str, *argv: str) -> None:
    """A bootstrap step on the host: say it, run it, stop on failure."""
    print(f"bootstrap: {what}", file=sys.stderr)
    if subprocess.run(argv, check=False, cwd=ROOT).returncode != 0:
        msg = f"{what} failed: fix it and run `make bootstrap` again (done steps are skipped)"
        raise DevError(msg)


def answer(name: str) -> str:
    """A top-level answer from .copier-answers.yml (a plain `key: value` line; stdlib only)."""
    text = (ROOT / ".copier-answers.yml").read_text()
    found = re.search(rf"^{re.escape(name)}: *(.+)$", text, re.MULTILINE)
    if found is None:
        msg = f".copier-answers.yml has no {name}"
        raise DevError(msg)
    return found.group(1).strip().strip("'\"")


def first_ci_run(sha: str) -> str:
    """The id of the first CI run on ``sha``, once GitHub has started one."""
    deadline = time.monotonic() + CI_APPEAR_TIMEOUT_S
    while True:
        runs = capture("gh", "run", "list", "--commit", sha, "--json", "databaseId")
        if found := json.loads(runs or "[]"):
            return str(found[-1]["databaseId"])
        if time.monotonic() > deadline:
            msg = f"no CI run started for {sha[:12]} within {CI_APPEAR_TIMEOUT_S}s"
            raise DevError(msg)
        time.sleep(5)


def succeeds(*argv: str) -> bool:
    """A quiet host query: did it exit 0?"""
    return subprocess.run(argv, check=False, capture_output=True, cwd=ROOT).returncode == 0


def bootstrap(args: list[str]) -> None:
    """Lifecycle L1 after `uvx copier copy`: from a fresh copy to a repo on GitHub with green CI.

    git init, `make up` (postCreate `make setup` installs the hooks and writes python/uv.lock), the
    first commit (the hooks run in the devcontainer), then unless --local: `gh repo create` (private
    unless --public) and push, `make repo-apply`, and wait for the first CI run. A step already done
    is skipped, so after a failure `make bootstrap` again resumes.
    """
    if unknown := set(args) - {"--local", "--public"}:
        msg = f"unknown option(s) {sorted(unknown)}: --local (no GitHub), --public"
        raise DevError(msg)
    if not (ROOT / ".git").exists():
        step("git init", "git", "init", "--quiet", "--initial-branch=main")
    up()
    if not succeeds("git", "rev-parse", "--verify", "--quiet", "HEAD"):
        step("stage the copy", "git", "add", "--all")
        message = "chore: generate from template-core"
        step("first commit (the hooks run)", "git", "commit", "--quiet", "--message", message)
    if "--local" in args:
        print("bootstrap: done; `make bootstrap` again publishes to GitHub", file=sys.stderr)
        return
    if succeeds("git", "remote", "get-url", "origin"):
        step("push", "git", "push", "--quiet", "--set-upstream", "origin", "HEAD")
    else:
        visibility = "--public" if "--public" in args else "--private"
        create = ("gh", "repo", "create", answer("project_name"), visibility, "--source", ".")
        step("create the GitHub repo and push", *create, "--push")
    myself = str(Path(__file__).resolve())
    step("apply the repo settings", sys.executable, myself, "dk", "repo", "apply")
    run_id = first_ci_run(capture("git", "rev-parse", "HEAD"))
    step("wait for the first CI run", "gh", "run", "watch", run_id, "--exit-status")
    print("bootstrap: done: CI is green", file=sys.stderr)


def with_args(argv: list[str]) -> list[str]:
    """``argv``, and after `--with-args` the words of $ARGS: nothing in them is expanded or run."""
    if argv[:1] != ["--with-args"]:
        return argv
    value = os.environ.get("ARGS", "")
    try:
        return [*argv[1:], *shlex.split(value)]
    except ValueError as error:
        msg = f"ARGS: {error}: {value!r}"
        raise DevError(msg) from None


def main(argv: list[str]) -> int:
    match with_args(argv):
        case ["env"]:
            devkit_ref()  # the devcontainer CLI, the editor and CI build the image next
            env()
        case ["run", *command]:
            return run(command)
        case ["up"]:
            up()
        case ["down"]:
            down()
        case ["clean"]:
            clean()
        case ["urls"]:
            urls()
        case ["mcp"]:
            mcp()
        case ["dk", *args]:
            host_dk(args)
        case ["bootstrap", *args]:
            bootstrap(args)
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except DevError as error:
        sys.exit(f"dev.py: {error}")
