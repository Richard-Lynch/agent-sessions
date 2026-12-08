# Usage

Everything `ccs` does, grouped by task. `ccs --help` and `ccs COMMAND --help` are the reference;
this page explains how the pieces fit. A SESSION argument is a session's name or id; shell
completion offers the live ones.

## How it works

A Claude Code background session (`claude --bg`) is held by Claude's own daemon. `claude attach`
opens it in a terminal and Ctrl+Z detaches; `claude agents` lists them; `claude logs` prints the
screen. `ccs` drives exactly those commands, and adds:

- names, defaults from a config file, and Remote Control on for every session it starts;
- one list of every Claude Code session on the Mac, including interactive ones it did not start;
- safe message delivery into a session (`send`), with a gate that refuses when typing would be
  wrong;
- **keepalive** sessions that a supervisor keeps running and reachable from your phone;
- an MCP server so a Claude session can do the same through typed tools.

Nothing runs inside tmux. Sessions left in old tmux panes are listed as `tmux:<server> (legacy)`
and can be moved into background sessions with `ccs adopt`.

## Start sessions

```bash
ccs                         # new session in the current directory, attached
ccs ~/code/my-repo          # same as `ccs new ~/code/my-repo`
ccs -d ~/code/my-repo -n t1 # detached, named t1
ccs new my-repo "fix the failing test"     # a name under [new] code_dir, with a first message
ccs new owner/repo          # cloned into [new] code_dir with gh first (a git URL: with git)
ccs new ~/code/my-repo -- --add-dir ~/code/other   # raw claude arguments after --
```

`ccs new [DIR] [PROMPT]` runs `claude --bg --remote-control --name …` and then attaches.

| Option                                 | Meaning                                                                                                                            |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `-n`, `--name`                         | Session name. Default `<dir>-<HHMM>`.                                                                                              |
| `-d`, `--detach`                       | Start it and do not attach. With no DIR, a detached session goes to `[new] detached_default_dir`.                                  |
| `--create-dir`                         | Create DIR if it is missing.                                                                                                       |
| `-w`, `--worktree NAME`                | `claude --worktree NAME`.                                                                                                          |
| `-m`, `--model`, `--agent`, `--effort` | Passed to claude; defaults from `[new]`.                                                                                           |
| `--perm MODE`                          | `claude --permission-mode MODE`, or `danger` (`--dangerously-skip-permissions`) or `settings` (no flag: claude's settings decide). |
| `--danger`                             | Shorthand for `--perm danger`.                                                                                                     |
| `--trust` / `--no-trust`               | Pre-accept workspace trust for DIR. On by default for `new`.                                                                       |

The flags cc sets itself (`--bg`, `--resume`, `--continue`, `--session-id`, `--print`,
`--remote-control`, `--name`, `--debug-file`, `--permission-mode`,
`--dangerously-skip-permissions`, `--model`, `--agent`, `--effort`, `--worktree` and their short
forms) are refused after `--`; use cc's own options for those.

`new` reports an honest outcome: **started**, **RC pending**, or **RC connected** with the phone
link once Remote Control's bridge reports connected. It waits up to `[new] rc_wait` seconds for
that.

**Workspace trust.** A background session cannot show Claude's "do you trust this folder" prompt,
so it refuses an untrusted folder. cc keeps one approvals file, `~/.config/cc/trusted-dirs` (one
absolute path or glob per line, `~` expanded, `#` comments, for example `~/code/*`). For an approved
folder cc sets Claude's documented `hasTrustDialogAccepted` in `~/.claude.json` before it starts
anything. `new --trust` (the default) appends the folder to trusted-dirs.

## Find sessions

```bash
ccs list            # picker on a terminal with fzf; the table otherwise
ccs list --plain    # the table, never the picker
ccs list --json     # sessions plus each source's read status
ccs list --all      # include stopped sessions
```

The table shows NAME, STATE, RC, WHERE, REPO, AGE, ID and LAST. **STATE** is cc's normalised
state:

| STATE     | Means                                                                   |
| --------- | ----------------------------------------------------------------------- |
| `idle`    | Healthy and waiting for its next message.                               |
| `busy`    | Working on a turn. A message sent now is queued by claude.              |
| `waiting` | Stopped at a permission prompt or a question.                           |
| `shell`   | In `!` shell mode.                                                      |
| `stopped` | Not running; the conversation is kept.                                  |
| `dead`    | Its process went away (a reboot, a crash).                              |
| `failed`  | It exited with an error.                                                |
| `unknown` | claude reported something cc does not recognise; `ccs doctor` lists it. |

**RC** is Remote Control's health from the session's debug file (`ok` means the phone can reach
it). **WHERE** is `background` for a background session, or where an interactive one runs, found
by process ancestry: `VS Code (external)`, `iTerm (external)`, `tmux:<server> (legacy)` or
`Unknown (external)`. Stopped sessions started more than `[list] show_stopped_days` days ago are left out.

In the picker, **enter** attaches (or resumes a stopped session) and **ctrl-x** stops the selected
session; the preview pane is `claude logs`.

If a source cannot be read (for example a tmux server that does not answer), `list` says so under
the table and exits 2, rather than showing a silently short list.

## Attach, peek and message

```bash
ccs attach SESSION                  # claude attach; Ctrl+Z detaches, the session keeps running
ccs peek SESSION                    # the screen, rendered, without attaching
ccs peek SESSION -n 80 --json       # more rows, plus what the parser recognised
ccs send SESSION "message"          # or pipe the text on stdin
ccs rename SESSION NEW
```

`peek` options: `-n`, `--lines` (rows from the bottom, default 40), `--raw` (the bytes
`claude logs` printed), `--json`.

`send` attaches privately, waits for a prompt it recognises, requires the input box to be
**empty** (it never clears what someone else typed), types the text as a bracketed paste, presses
Enter, confirms that the box emptied and the session went busy (or the text shows as queued), and
detaches. It takes idle and busy sessions; waiting, shell-mode, stopped and unknown ones are
refused with the reason, and so are keepalive sessions and sessions with another terminal attached.

| Option             | Meaning                                                     |
| ------------------ | ----------------------------------------------------------- |
| `--wait-idle SECS` | Wait up to SECS (max 600) for the session to go idle first. |
| `--as LABEL`       | Prefix the text with `[LABEL]`.                             |
| `--no-enter`       | Type it, do not submit.                                     |
| `--force`          | Also a keepalive session, or one with a terminal attached.  |

Exit status 3 means the text was typed but delivery could not be confirmed.

`rename` types `/rename NEW` through the same gate and is refused for keepalive sessions.

## Stop, resume and adopt

```bash
ccs stop SESSION                    # claude stop; the conversation is kept
ccs stop SESSION --force            # a keepalive session too: pauses its supervision first
ccs resume SESSION                  # same id, the options claude saved; attaches
ccs resume SESSION -d               # do not attach
ccs resume SESSION --fork -n copy   # a COPY with new options and a new id
```

`resume` options: `-d`, `--detach`; `--fork`; `-n`, `--name` and `--perm` (with `--fork`);
`--trust`. Several stopped sessions sharing a name are listed with their ids; resume one by id.

`adopt` moves an interactive session (VS Code, a plain terminal tab, a legacy tmux pane) into a
background session. It stops exactly that process (SIGTERM, then SIGKILL after 10 s, checking the
process start time before every signal) and runs `claude --bg --resume` in its directory with
Remote Control on. A tmux pane, its shell and its session are left alone.

```bash
ccs adopt NAME_OR_PID               # asks first; -y skips the question
ccs adopt --all-legacy --manifest ~/drain.json      # every session left in a legacy tmux pane
ccs adopt --all-legacy --manifest ~/drain.json --retry   # take the ones still pending
```

| Option            | Meaning                                                            |
| ----------------- | ------------------------------------------------------------------ |
| `-y`, `--yes`     | Skip the confirmation.                                             |
| `--force`         | Even mid-turn (busy).                                              |
| `-d`, `--detach`  | Do not attach afterwards.                                          |
| `-n`, `--name`    | The background session's name.                                     |
| `--all-legacy`    | Every session left in a legacy tmux pane.                          |
| `--manifest PATH` | Where the drain records its plan and results (written first).      |
| `--retry`         | With `--manifest`: take the entries still pending.                 |
| `--trust`         | Approve the folder in trusted-dirs and pre-accept workspace trust. |

`adopt` and `resume` check workspace trust **before** they stop or start anything. A folder that is
neither trusted by Claude nor listed in trusted-dirs is refused with the session still running;
`--trust` approves it. Unlike `new`, trust is off by default here, because these commands act on a
session someone else started. The drain records a refused folder as `pending` in the manifest, so
`--retry` takes it once the folder is approved. Busy sessions are skipped by the drain and retried
the same way.

## Pass through to claude

```bash
ccs claude --version        # runs `claude ARGS…` unchanged
```

## Configuration: `~/.config/cc/config.toml`

Optional. Without it cc uses generic defaults: the current directory, `~`, and claude's own
permission mode. Command-line flags override the file and the file overrides the defaults. A key cc
does not know, or a value of the wrong type, is an error rather than silently ignored.

```toml
[new]
permission = ""               # "" or "settings": no flag; "danger"; or a claude --permission-mode:
                              # acceptEdits, auto, bypassPermissions, manual, dontAsk, plan
model = ""                    # "" = claude's default
agent = ""
effort = ""
detached_default_dir = "~"    # where `ccs -d` with no DIR starts a session
code_dir = "~/code"           # where a bare name or owner/repo resolves (default "~")
rc_wait = 30.0                # seconds `new` waits for Remote Control to connect

[list]
show_stopped_days = 14        # hide stopped sessions started more than this many days ago

[logs]
dir = "~/.local/state/cc/logs"   # per-session debug files and the supervisor's log
keep_days = 14                   # read and validated; nothing prunes the logs yet

[supervise]
tick = 15                     # seconds between supervisor passes

# One table per always-on session (see "Keepalive sessions"). `key` and `permission` are required.
[[keepalive]]
key = "launcher"              # the identity: unique, never reused for another session
name = "cc-launcher"          # the session's name
dir = "~/code"
agent = "session-launcher:session-launcher"   # optional: a Claude Code agent to run
permission = "settings"
restart = "resume"            # after repeated failed respawns: "resume" (same conversation) or "fresh"
debug_file = ""               # optional: an explicit debug file to read health from
```

## Keepalive sessions and the supervisor

A keepalive session is an ordinary background session that `ccs supervise` keeps running and
reachable from the phone. A typical use is an always-on "launcher" session you message from the
Claude app to start other sessions.

Each `[[keepalive]]` entry is bound by its `key` to a session id, recorded in
`~/.local/state/cc/keepalive.json`. The first time, an unbound entry binds to the live session of
its name; after that only the id counts, so a different session that happens to take the same name
is never mistaken for it.

**The supervisor** is a hidden command meant to run under launchd: `ccs supervise` (one instance
at a time; `--once` runs one pass and exits). Every `[supervise] tick` seconds it checks each entry's
health from the session's own debug log and climbs a ladder, one step per pass:

1. Remote Control lost while the session is idle and unattached: respawn it (`claude respawn`,
   same conversation).
2. Busy: wait, up to 10 minutes.
3. A terminal is attached: type `/remote-control` through the send gate rather than respawn under
   someone's terminal.
4. Two failed respawns: restart according to the entry's `restart` mode.
5. Stopped, retired or dead: resume it, backing off from 30 s to 15 min. The first pass after a
   boot resumes every entry.

A minimal LaunchAgent, `~/Library/LaunchAgents/<label>.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.example.cc-supervise</string>
    <key>ProgramArguments</key>
    <array><string>/Users/YOU/.local/bin/ccs</string><string>supervise</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>EnvironmentVariables</key>
    <dict><key>PATH</key><string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
</dict>
</plist>
```

Load it with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.cc-supervise.plist`.
launchd's minimal environment needs that PATH: the supervisor runs `claude`, `ps` and `tmux`.

Managing keepalive sessions by hand:

```bash
ccs heal SESSION        # reconnect Remote Control now
ccs restart SESSION     # claude respawn: same conversation, current Claude Code binary
ccs restart SESSION --fresh   # stop, then a NEW session with the same name and options
ccs keep launcher       # show whether the supervisor keeps it alive
ccs keep launcher off   # pause supervision (on to resume it)
```

`heal` respawns when the session is idle and unattached, otherwise types `/remote-control`. It
reports healed only on a fresh heartbeat; otherwise it says "cannot verify" and exits 3. `restart`
refuses a session mid-turn or attached unless `--force`. `ccs stop --force` writes the pause flag
before it stops a keepalive session, so the supervisor does not bring it straight back; `ccs keep
NAME on` hands it back to the supervisor.

**After upgrading `ccs`**, a supervisor or MCP server that is already running keeps the old code
until it restarts: restart the LaunchAgent (`launchctl kickstart -k gui/$(id -u)/<label>`) and any
keepalive session whose MCP server you want on the new version (`ccs restart SESSION`).

## The MCP server

```bash
ccs mcp install    # claude mcp add -s user cc -- <abs path>/ccs mcp
ccs mcp            # serve over stdio (what Claude Code runs)
```

Registered as `cc`, so the tools appear in Claude Code as `mcp__cc__<tool>`. A session running
with permission mode `settings` or in auto mode needs allow rules for them, for example `mcp__cc`
in the `permissions.allow` list of `~/.claude/settings.json`.

Each tool is a thin layer over the same function the CLI calls. A refusal reaches the agent as a
tool error with its reason.

| Tool               | Does                                                                                                                 | Guard                                                                                                                     |
| ------------------ | -------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `list_sessions`    | Every session, with cc's normalised `state` and `rc` (`include_all` adds stopped ones).                              | Read-only. Claude's raw status words are left out: an idle session reads `blocked` in them.                               |
| `new_session`      | Start a background session (directory, prompt, name, permission, model, agent, effort, worktree, create_dir, trust). | Never attaches. `trust` only when the user asked for a session there.                                                     |
| `resume_session`   | Bring a stopped session back (`trust` optional).                                                                     | Bare and detached: same id, saved options, never a fork.                                                                  |
| `stop_session`     | Stop a session.                                                                                                      | Only sessions cc started (`~/.local/state/cc/started.json`); never a keepalive session, so a launcher cannot stop itself. |
| `peek`             | A session's screen and what the parser saw.                                                                          | Read-only.                                                                                                                |
| `send_message`     | Deliver text through the send gate.                                                                                  | No override: never a keepalive session, never one with a terminal attached, never a non-empty input box, no waiting.      |
| `heal_session`     | Reconnect Remote Control.                                                                                            | Healed only on a fresh heartbeat.                                                                                         |
| `keepalive_status` | Each `[[keepalive]]` entry's key, name, binding and paused flag.                                                     | Read-only.                                                                                                                |
| `version`          | The installed version.                                                                                               | Read-only.                                                                                                                |

Attaching, the picker, `claude` passthrough, and the CLI-only overrides (`--force`, `--wait-idle`,
`--fork`, `rename`, `restart`, `keep`, `adopt`) are deliberately not tools.

## `cc` and `ccs`

The package installs the command as `ccs`, because `cc` is the C compiler (`/usr/bin/cc`) and
scripts and build tools expect it. If you want to type `cc`, define it as a function in your
**interactive** shell only, so scripts still get the compiler:

```zsh
# ~/.zshrc
if [[ -o interactive ]]; then
  function cc { "$HOME/.local/bin/ccs" "$@"; }
fi
```

`ccs doctor` reports which `cc` is on PATH. Anything non-interactive (launchd, hotkey tools, Claude's
Bash tool) should call `ccs` by absolute path. Hidden short forms exist for typing: `ccs a`
(attach), `ccs r` (resume) and `ccs ls` (list).

## Files

| Path                                           | What                                                                                             |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `~/.config/cc/config.toml`                     | Preferences.                                                                                     |
| `~/.config/cc/trusted-dirs`                    | Folders approved for background sessions.                                                        |
| `[logs] dir`, default `~/.local/state/cc/logs` | `<id>.debug.log` per session (Remote Control evidence), `supervise.log`, `supervise-state.json`. |
| `~/.local/state/cc/keepalive.json`             | Keepalive bindings (key to session id).                                                          |
| `~/.local/state/cc/started.json`               | Ids of sessions cc started (what MCP `stop_session` may stop).                                   |
| `~/.local/state/cc/paused/<key>`               | A keepalive entry's pause flag.                                                                  |
| `~/.local/state/cc/locks/`                     | Per-session lifecycle locks, so a stop, restart or resume never races another.                   |

## Troubleshooting: `ccs doctor`

```bash
ccs doctor
```

prints, one line each: the `ccs` and `claude` versions, whether Claude's daemon is running, each
source cc reads (`claude agents --json`, the process table, each legacy tmux server, transcripts),
status values cc does not recognise, keepalive bindings, the supervisor's last pass, which `cc` is
on PATH, Claude sessions left in legacy panes, and the config file in use. A problem line starts
with `!!` and the exit status is 3 when there is one.

| Symptom                                                    | Look at                                                                                                                                     |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `Workspace not trusted` from `new`, `resume` or `adopt`    | Add the folder to `~/.config/cc/trusted-dirs`, or pass `--trust`.                                                                           |
| `RC pending` after `new`                                   | `ccs heal SESSION`; the session's `<id>.debug.log` holds the bridge lines.                                                                  |
| A keepalive session keeps coming back after you stopped it | Use `ccs stop --force` or `ccs keep NAME off`.                                                                                              |
| `send` refused                                             | The reason says why: the session is waiting, in shell mode, attached elsewhere, or its input box is not empty. `ccs peek` shows the screen. |
| `source tmux:<server>: cannot read`                        | A legacy tmux server that does not answer; cc lists everything else and exits 2.                                                            |
| `config: unknown key …`                                    | A typo or a key from a newer version in `config.toml`.                                                                                      |

Exit statuses: 0 success; 1 an error with its reason on stderr; 2 a source could not be read;
3 something was done but could not be confirmed (`send`, `heal`), or `doctor` found problems.
