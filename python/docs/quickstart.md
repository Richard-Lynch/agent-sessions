# Quick start

`ccs` runs Claude Code sessions that outlive your terminal. By default each runs in ccs's own
**tmux** server (`tmux -L agents`), with your tmux.conf, scrollback and splits; with `--bg` (or
`[new] backend = "bg"`) it is one of Claude's own **background sessions** (`claude --bg`), held by
Claude's daemon. Either way you attach to it, detach (**Ctrl+Z**, or prefix+d in tmux), close the
tab, and it keeps running; `ccs tmux NAME` / `ccs bg NAME` move a session between the two. Every
session `ccs` starts has Remote Control on, so it also appears in the Claude app on your phone.
Without tmux installed, sessions start in the background.

## Requirements

- macOS. It is the only platform `ccs` is tested on.
- Claude Code **2.1.311** or later (`claude --version`), signed in.
- Python 3.13+ and [uv](https://docs.astral.sh/uv/).
- Optional: [fzf](https://github.com/junegunn/fzf) 0.42 or newer, which makes `ccs list` an interactive picker.

## Install

```bash
uv tool install code-is-magic-agent-sessions
ccs --version
ccs doctor          # versions, the daemon, every source cc reads; problems are marked `!!`
```

Optional extras:

```bash
ccs --install-completion   # shell completion: session, account and pool names
ccs mcp install            # let Claude sessions use cc's MCP tools (see Usage)
```

## Five commands

```bash
ccs ~/code/my-repo
```

Starts a background session in that folder and attaches to it. Its name defaults to
`<folder>-<HHMM>`, for example `my-repo-0930`; `-n NAME` picks one. The folder must be one Claude
trusts: `ccs new` pre-accepts the trust prompt for the folder you name, since asking for a session
there is the approval. `ccs` with no arguments starts one in the current directory. `ccs -d DIR`
starts one without attaching.

In a git repository each session gets **its own git worktree**, `.claude/worktrees/<name>` on a
fresh branch, so two sessions in one repo never edit the same files. `ccs list` still shows the
repo's name. `--no-worktree` runs in the folder itself; `[new] worktree = "never"` in the config
makes that the default. Worktrees stay when their session ends: `ccs doctor` lists them.

Press **Ctrl+Z** to detach: the session keeps working and you land on the shell (a tmux session also takes **prefix+d**). **Shift+Ctrl+Z**, or **Ctrl+\\** if your terminal cannot report Shift, detaches to ccs's agents view from a tmux session; from a background session run `ccs` to open it:
pick another session with **enter**, or press **q** or **esc** to get back to the shell.

```bash
ccs list
```

Lists every Claude Code session cc can see: its own background sessions, and also interactive ones
running in VS Code, a plain terminal or an old tmux pane. On a terminal with fzf it is a picker:
typing searches and **enter** attaches (or resumes a stopped session). **Esc** switches to normal
mode, where single keys act, as in vim: **x** stops, **?** lists the keys for everything else (restart, heal, send, rename, fork, new, copy the phone link…), and the preview
shows the session's screen. `ccs list --plain` prints the table instead. Commands that take a session open
the same picker when you leave the session out: `ccs peek` on its own lets you choose one.

```bash
ccs attach my-repo-0930
```

Opens a running session in this terminal (`claude attach`). Ctrl+Z leaves it running and returns to the shell.

```bash
ccs peek my-repo-0930
ccs send my-repo-0930 "run the tests and tell me what fails"
```

`peek` shows the session's screen without attaching. `send` types a message into it and confirms
that it arrived. It only types into an empty input box, and it refuses a session that is waiting
on a permission prompt.

```bash
ccs stop my-repo-0930
ccs resume my-repo-0930
```

`stop` ends the process and keeps the conversation. `resume` brings it back under the same id with
the options it was started with.

## A second subscription

```bash
ccs account add sub2 --config-dir ~/.claude-sub2
# add the [accounts] tables it prints to ~/.config/cc/config.toml (your current login is the
# home account, config_dir = ""), then:
ccs account login sub2      # Claude's own login, as sub2
ccs account status home     # pins your existing login (use the name you gave it)
ccs new --account sub2      # or `ccs account use sub2 --for 5h` for every new session
```

Each account keeps its own conversations, and its sessions appear in that account's phone app. See
[Accounts](usage.md#accounts) for the config, the identity check and how an account is chosen.

## Next

- [Usage](usage.md): every command, the config file, keepalive sessions and the supervisor, the MCP
  server, and troubleshooting.
- [Release notes](release-notes.md).
