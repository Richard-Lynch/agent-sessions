# Usage

Everything `ccs` does, grouped by task. `ccs --help` and `ccs COMMAND --help` are the reference;
this page explains how the pieces fit. A SESSION argument is a session's name or id. Shell
completion offers the ones the command can act on (live ones for `attach`, stopped ones for
`resume`), each with its state, account, repo and age; account, pool and keepalive arguments
complete too, and `ccs new DIR` completes the folders under `[new] code_dir`. Leave SESSION out on a terminal with fzf and a picker opens for it: `ccs peek`,
`ccs attach`, `ccs stop`, `ccs send`, `ccs heal`, `ccs restart` and `ccs resume` all do this.

## How it works

A Claude Code background session (`claude --bg`) is held by Claude's own daemon. `claude attach`
opens it in a terminal and Ctrl+Z detaches (to the shell); `claude agents` lists them; `claude logs` prints the
screen. `ccs` drives exactly those commands, and adds:

- names, defaults from a config file, and Remote Control on for every session it starts;
- one list of every Claude Code session on the Mac, including interactive ones it did not start;
- safe message delivery into a session (`send`), with a gate that refuses when typing would be
  wrong;
- **keepalive** sessions that a supervisor keeps running and reachable from your phone;
- an MCP server so a Claude session can do the same through typed tools.

A session runs on one of two **backends**. **tmux** (the default since 0.16) is cc's own tmux
server (`tmux -L agents`), with one tmux
session per conversation (`agents-<first 12 hex of its id>`) whose pane runs claude itself; you get
your own tmux.conf, scrollback and splits there. **bg** is Claude Code's own background
daemon, as above (MCP and keepalive sessions always use it). Both have Remote Control on, both are listed,
attached, peeked, messaged, stopped and resumed the same way. See [Backends](#backends-bg-and-tmux).

Sessions left in other tmux servers' panes are listed as `tmux:<server> (legacy)` and can be moved
into background sessions with `ccs adopt`.

## Backends: bg and tmux

```bash
ccs new --tmux ~/code/my-repo   # in cc's tmux server, then `tmux attach` to it
ccs new --bg ~/code/my-repo     # in Claude Code's background daemon, then `claude attach`
```

`[new] backend` (`"tmux"`, the default, or `"bg"`) picks where `ccs`/`ccs new` start a session;
`--tmux`/`--bg` pick for one session. Without tmux on PATH the default falls back to bg with a note (an explicit `--tmux` is
refused). MCP `new_session` always defaults to bg (a session started from the phone is driven from
the phone); its `backend` argument takes `"tmux"`. Keepalive sessions always run on bg.

What differs on tmux:

- **Attach** runs `tmux attach` to the session (`tmux switch-client` when you are already inside
  cc's tmux server). Inside another tmux server it refuses rather than nest; `ccs attach --nest`
  nests anyway. **prefix+d detaches** and lands on the shell. In a
  cc pane **Ctrl+Z detaches too** (cc binds it on its own server, for cc's panes only), because
  in a pane Ctrl+Z would otherwise freeze claude until it got SIGCONT.
- **The pane is claude.** cc runs `ccs _exec`, which rebuilds the environment (the account's,
  never the tmux server's) and becomes claude. If claude exits with an error the pane stays, showing
  its last screen (`remain-on-exit failed`); `ccs peek` shows it, and `ccs stop` or a resume clears
  it. A clean `/exit` closes the pane. Panes and windows you add are yours: cc never touches them.
- **The tab shows the session's name.** cc's window is named from the pane title Claude keeps
  (its name, less Claude's own status glyph: `✳ ✢ ✶ ✻ ✽ ⠂ ⠐`; any other leading word is left, as
  part of the name), so it follows `/rename` from any route, and the terminal tab shows it while
  attached (`set-titles` on that session only). A session with no name yet shows its folder. The
  tmux session (`agents-<id>`) is never renamed; it is the key. A name is never run as a tmux
  format. tmux itself shows `#(` in a title as `_(`, as a safety measure; the rest, such as
  `#[fg=red]` or `#{...}`, shows as typed in the status bar and the tab (the window's stored name
  has each `#` doubled so that `#W` in your status format cannot take it as styling). cc sets
  these on its own windows and sessions only, never globally; your tmux.conf's styling is
  untouched, and tmux 3.0 or later is needed. Sessions already running are labelled by the next
  `ccs` read, without a restart.
- **Leaving a session gives the tab its title back.** tmux writes the name to the tab but never
  puts the old title back. When ccs runs the attach (the default, with the agents view) it saves
  the title first and restores it afterwards (xterm's push and pop, which iTerm2 supports; a
  terminal without them ignores both), whatever way the client ended, and only on a terminal.
  Known limit: where ccs *becomes* the attach command (`[attach] view = false`, or no fzf) it is
  gone when you leave, so the title is not restored there and your shell's next prompt title
  replaces the name. Known limit: a raw `tmux attach` that ccs did not run is not restored either.
- **A window's stored name has each `#` doubled.** Known limit: `tmux list-windows -F
  '#{window_name}'` (and any format of yours that reads `window_name`) shows `##` for each `#` of
  a name, because that is what keeps `#W` in your status bar from taking `#[...]` as styling; the
  status bar and the tab show the name as typed.
- **peek** reads the pane's screen (`tmux capture-pane`); **send** pastes into it (bracketed, so a
  newline never submits early) and refuses while a client is attached unless `--force`.
- **heal** is bg-only: `ccs restart SESSION` restarts a tmux session (a stop, then a resume in a
  new pane), and Remote Control reconnects.
- `ccs list` shows BACKEND `tmux` and WHERE `tmux`. A stopped tmux session stays listed (from
  `~/.local/state/cc/sessions.json`), resumable; its WHERE in the picker is `stopped·tmux`.

**Move a session between them** without losing anything:

```bash
ccs move SESSION --to tmux      # or `ccs tmux SESSION`; `ccs bg SESSION` goes back
ccs resume SESSION --tmux       # a stopped session: resume it there, and from now on
```

A move stops the session where it runs and resumes the same conversation on the other backend:
same id, name, folder, launch options and account, and Remote Control comes back. It is refused
for a keepalive session (always bg), for a session cc does not manage (`ccs adopt` it first), and
mid-turn or with a terminal attached unless `--force`, and, even with `--force`, when run from
inside the session being moved (the stop would kill `ccs` before the start; `move` by another
session or from your own terminal is fine). What the start needs (the account's login,
the folder's trust, tmux answering) is checked before anything stops, so a refusal leaves the
session running where it was. If ccs is interrupted mid-move the session is either still where it
was, or stopped and recorded to resume on the new backend: `ccs resume SESSION` finishes it.
Settings changed inside the session (`/model`, `/effort`) do not carry across a move; the launch
options do. In the picker, **m** (normal mode) moves the selected session to the other backend (it asks
first); MCP has `move_session`.

`[tmux] socket` (default `"agents"`) names the server; one server holds every account's sessions,
each claude running as its own account.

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

`-n`, `-d`, `-w`, `--no-worktree` and `--account` also work before the command, so a bare `ccs` (or
`ccs DIR`) takes them: `ccs -n t1 -w t1`. One given on `new` itself wins over those
before it (`-w` and `--no-worktree` count as one choice); `-w` and `--no-worktree` given together, in
either place, are an error. `--account` there works with every command: see
[One account for any command](#one-account-for-any-command-ccs-account-name).

| Option                                 | Meaning                                                                                                                            |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `-n`, `--name`                         | Session name. Default `<dir>-<HHMM>`.                                                                                              |
| `-d`, `--detach`                       | Start it and do not attach. With no DIR, a detached session goes to `[new] detached_default_dir`.                                  |
| `--create-dir`                         | Create DIR if it is missing.                                                                                                       |
| `-w`, `--worktree NAME`                | Name the session's git worktree (`claude --worktree NAME`). See [Worktrees](#a-git-worktree-per-session).                          |
| `--no-worktree`                        | Run in DIR itself, not in a new git worktree, for this launch.                                                                     |
| `-m`, `--model`, `--agent`, `--effort` | Passed to claude; defaults from `[new]`.                                                                                           |
| `--perm MODE`                          | `claude --permission-mode MODE`, or `danger` (`--dangerously-skip-permissions`) or `settings` (no flag: claude's settings decide). |
| `--danger`                             | Shorthand for `--perm danger`.                                                                                                     |
| `--trust` / `--no-trust`               | Pre-accept workspace trust for DIR. On by default for `new`.                                                                       |
| `--account NAME`, `--pool NAME`        | With `[accounts]`: the account (or pool) it runs on. See [Accounts](#accounts).                                                    |
| `--explain`                            | Print which rule picks the account (with `[accounts]`) and whether a worktree is used, and its name; start nothing.                |
| `--force-settings`                     | With `[accounts]`: allow `--settings`/`--setting-sources` in the raw arguments.                                                    |
| `--tmux`, `--bg`                       | Run it in cc's tmux server, or in Claude Code's background daemon (default: `[new] backend`).                                      |

The flags cc sets itself (`--bg`, `--resume`, `--continue`, `--session-id`, `--print`,
`--remote-control`, `--name`, `--debug-file`, `--permission-mode`,
`--dangerously-skip-permissions`, `--model`, `--agent`, `--effort`, `--worktree` and their short
forms) are refused after `--`; use cc's own options for those.

`new` reports an honest outcome: **started**, **RC pending**, or **RC connected** with the phone
link once Remote Control's bridge reports connected. It waits up to `[new] rc_wait` seconds for
that. On a slow machine a background session can also be **starting**: Claude has it, but lists no
process for it after 30 seconds. ccs manages it already, so do not start it again; `ccs ls` shows
when it runs. `resume` and `adopt` report the same, and `stop` works on it too.

If Claude stops recording a phone link (`bridgeSessionId` in a session's process file), every start
would end as RC pending. `ccs doctor` says so, as a problem, when every running background session
started with Remote Control that it can judge has no such field at all. A field that is there but
null means Remote Control was turned off, and that session is not counted. It says nothing when any
session has a link, or when any cannot be judged: an unreadable session list, saved flags or process
file, no start time in it, or a process under two minutes old. Age counts only if both the process
file's `procStart` (a local-time string, so a change of time zone moves it) and its own `startedAt`
(milliseconds since the epoch) are older than that; a missing or future one means it says nothing.
The job's `startedAt`, which a resumed job keeps, is not used. A clock corrected within two minutes
of a start is an accepted limit.

Once a session has started, a step that fails after it (reading claude's session list, the debug
file or the phone link, recording the session, writing the audit event, binding a keepalive entry)
never turns starting it into a failure: the start succeeds (exit 0, apart from attaching to it
afterwards, which has its own result as before) and prints a note saying what failed and what to
do next, and the MCP result says `started: true` with the same note under `notes`. A
failure ccs saw (claude refused, or the session is listed as ended with no process) stays an error, exit 1, and
is never undone by a later listing that cannot be read. So:

| Outcome | CLI | MCP |
| --- | --- | --- |
| started (a note says what went wrong after) | exit 0 | `started: true`, `notes` |
| did not start | exit 1 (or 3 as before) | a tool error |
| cannot tell | exit 4, headed `START UNKNOWN` | a result: `started: null`, `start_unknown: true`, `do_not_start_again: true`, `message`, `next` |

**Cannot tell** is when claude printed the session's id but ccs cannot confirm it: `claude agents`
fails, never lists it, or (for a resume) still lists the old stopped job unchanged. It is not a
failure, and the session may be running, so never start it again: the message says what is known,
to look for the id in `ccs ls`, and not to start it again yet. It is exit 4, not 2, because exit 2
already means a source could not be read or a usage error, and `new` and `resume` use it when
nothing was started; an agent told "cannot tell" over MCP gets a result, not a tool error, so it
does not retry. A `resume` of the same session inside two minutes of an unconfirmed attempt starts
nothing and says the same; after the two minutes it starts a new one. Where ccs's own supervisor
meets it, it waits out the two minutes and binds nothing (the supervisor's wider handling is in
https://github.com/code-is-magic/agent-sessions/issues/264). If the record of the attempt cannot be
saved, the message gains one line saying so and the outcome is unchanged.
A job first seen listed as ended with no process at the
very last look is a failure that says what was seen. Nothing is promised for a job listed as ended
that still has a process: as before, a listed process counts as started. One exception to "a later step is a note": a keepalive
restart that could not apply the entry's flags (claude would not drop the saved job) stays an
error, because the change asked for did not happen; its message says the session is running and
not to start it again.

The wait for Remote Control takes `[new] rc_wait` seconds plus, at most, one `claude agents`
listing's own timeout (no listing starts after the deadline); a listing that fails is retried
until then. The finish then lists once more to settle a session that has no process yet.

### A git worktree per session

In a git repository, `new` starts each session **in its own git worktree**, so parallel sessions
in one repo never edit the same checkout. ccs passes Claude's own `--worktree NAME`: Claude
creates `<repo>/.claude/worktrees/NAME` on a fresh branch `worktree-NAME` and owns it from then on.
NAME is the session's name (`-n`, or the default `<dir>-<HHMM>`) made safe for a branch name; if
that worktree or branch already exists, `-2`, `-3`… is appended. `new` prints the path.

- **Not in a repo, a repo with no commit yet (git cannot branch it), or already in a worktree**
  under `.claude/worktrees/`: the session runs in the folder itself, as before.
- **`-w NAME`** names the worktree (any name but `auto` and `never`); **`--no-worktree`** turns it off for one launch;
  **`[new] worktree = "never"`** turns it off everywhere (the default is `"auto"`).
- **Never for** keepalive sessions (the supervisor's fresh starts), `adopt` and `resume`. A resumed
  session keeps the folder it ran in.
- **The MCP `new_session`** follows the same rules; its `worktree` argument takes `"auto"`,
  `"never"` or a name.
- **Trust** is the repo's: Claude opens a worktree of a repo it trusts, so approving the repo
  (what `new --trust` does) covers every worktree in it.
- **Listing:** REPO shows the repo's name (`agent-sessions`, not the worktree folder's), and the
  picker card shows the worktree's path.
- **Cleanup is manual.** When the session ends the worktree stays. `ccs doctor` lists the
  worktrees under `.claude/worktrees/` that no live session runs in, clean or dirty and how far
  ahead of `main`; remove one with `git worktree remove PATH` (and its branch with
  `git branch -D worktree-NAME`).
- **Devcontainer repos** (template-core) need nothing special: a worktree builds its own
  devcontainer on its first `make`.

**Workspace trust.** A background session cannot show Claude's "do you trust this folder" prompt,
so it refuses an untrusted folder. cc keeps one approvals file, `~/.config/cc/trusted-dirs` (one
absolute path or glob per line, `~` expanded, `#` comments, for example `~/code/*`). `*` matches
within one folder name; a whole `**` segment matches any depth, so `~/code/**` approves `~/code`
and every folder and worktree below it, and `/**` approves every folder. For an approved folder cc
sets Claude's documented `hasTrustDialogAccepted` in `~/.claude.json` before it starts anything.
`new --trust` (the default) appends the folder to trusted-dirs.

`[trust] auto = true` approves every folder without an entry, for `new`, `resume`, `adopt`,
keepalive restarts and the MCP tools alike; each grant is noted as `(auto)`. It is off by default
for a reason: trusting a folder lets Claude load that repo's hooks, MCP servers, settings and
`CLAUDE.md` without asking, so with auto on, `ccs new owner/repo` on a hostile repo runs its hooks
straight away. The supervisor reads the config when it starts: restart it after changing `auto`
so keepalive restarts follow.

## Find sessions

```bash
ccs list            # picker on a terminal with fzf; the table otherwise
ccs list --plain    # the table, never the picker
ccs list --json     # sessions plus each source's read status
ccs list --all      # include stopped sessions
```

The table shows NAME, STATE, RC, BACKEND, WHERE, ATTACHED, REPO, STARTED, AGENT,
USER, UPDATED, ID and LAST.
**STARTED** is how long ago the session started, **AGENT** how long ago the agent last replied
with text (thinking and tool calls alone don't count), and **USER** how long ago a person last
sent it a message: typed, queued while it worked, or sent with `ccs send`. Each is an age (`40s`,
`12m`, `3h`, `2d`), or `-` when it is not known. AGENT and USER come from the session's transcript:
on first sight its last 1 MiB, then whatever it adds. A transcript written before Claude Code
recorded where a prompt came from (`promptSource`) shows USER `-`. **UPDATED** is the newest
of the three: how long ago anything cc can date happened to it. `ccs list --json` and the MCP
`list_sessions` tool carry the exact times as `started_at`, `last_agent_at`, `last_user_at` and
`updated_at` (ISO 8601, or null). **STATE** is cc's normalised state:

| STATE     | Means                                                                   |
| --------- | ----------------------------------------------------------------------- |
| `idle`    | Healthy and waiting for its next message.                               |
| `busy`    | Working on a turn, or idle while its background subagents run (below). |
| `waiting` | Stopped at a permission prompt or a question.                           |
| `shell`   | In `!` shell mode.                                                      |
| `starting` | Started in the last two minutes, and claude lists no process for it yet.  |
| `stopped` | Not running; the conversation is kept.                                  |
| `dead`    | Its process went away (a reboot, a crash).                              |
| `failed`  | It exited with an error.                                                |
| `unknown` | claude reported something cc does not recognise; `ccs doctor` lists it. |

A session whose main thread is idle while background subagents it started (the Agent tool) still
run shows as `busy`, so a coordinator waiting on its streams never reads as "nothing happening".
How many run is the `agents` field of `ccs list --json` and MCP, and an `agents   N running` line
on the picker's card. cc counts them from Claude's transcript folder
(`<projects>/<folder>/<uuid>/subagents/*.meta.json`): a background subagent without `finished`,
whose transcript was written since the session's process started; a teammate counts only while
its transcript moved in the last 5 minutes. `send` still goes by Claude's own state, so such a
session takes a message straight away (it starts a turn), like any idle one.

**RC** is Remote Control's health from the session's debug file (`ok` means the phone can reach
it). **BACKEND** is where a live session runs (`bg` for Claude Code's background daemon, `ext` for
one running outside cc), and where `resume` starts a stopped one cc manages (`bg`). **WHERE** is `background` for a background session, or where an interactive one runs, found
by process ancestry: `VS Code (external)`, `iTerm (external)`, `tmux:<server> (legacy)` or
`Unknown (external)`; `tmux` for a session on cc's agents tmux server. A session cc started on
tmux is never external: its BACKEND is `tmux` from cc's record, and WHERE is `tmux` when its pane
(found by claude's pid) is live, `tmux pane gone` when no pane of the agents server runs it, or
`tmux (cannot tell)` when the server did not answer. **ATTACHED** says where each terminal attached to a background session
(each `claude attach` client, by short id, full session uuid or name, including a claude run by
node or bun) runs, placed the same way: `iterm`, `vscode`, `terminal`,
`ghostty`, `wezterm`, `tmux:<server>`, or `?` when no rule places it, joined with `+` and each
place once (`iterm+tmux:cc`). For a session on cc's tmux backend (`ccs new --tmux`) it says
the same of each terminal attached to its tmux session on the agents server (`tmux attach`, or
the picker's enter). It is `-` when nobody is attached (always, for other interactive sessions
and stopped ones), and `?` when the clients cannot be read: that is reported as the
`attach clients` (or `tmux clients`) source and `ccs list` exits 2. Finding them costs one `ps`
per listing (none when no background session is live) and one `tmux list-clients` for the whole
agents server (none when no tmux-backed session is live; no server running is nobody attached).
`ccs send` to a tmux-backed session uses the same read: it refuses while a terminal is attached,
or when the clients cannot be read, unless `--force`. Stopped sessions started more than
`[list] show_stopped_days` days ago are left out.

`ccs list --json` gives each session as one row with a field for every column the table and the
picker show: `name`, `state`, `rc`, `backend`, `where`, `repo` (the REPO column), `worktree`
(true in a claude worktree), `age_s`, `last_agent_s`, `last_user_s` and `updated_s` (STARTED,
AGENT, USER and UPDATED in seconds; `null` when unknown), `started_at`, `last_agent_at`,
`last_user_at` and `updated_at`, `ref` (the ID
column), `attached` (`[{"pid": 64658, "where": "iTerm"}]`, sorted by pid; `[]` for nobody,
`null` when unreadable), `last`, `cwd`, `managed`, `bg_id`, `agents` (background subagents
running now; 0 for none) (and `account` with `[accounts]`), plus Claude's own `status` and
`raw_state` words. MCP's `list_sessions` gives exactly the same rows without those two raw words,
and every per-session MCP tool returns its session's row as `session`.


The picker shows NAME, STATE, ACCOUNT (with two or more accounts), REPO, WHERE, UPDATED and
USER. The list takes about two thirds of the width and the preview a third (below the list when
a side preview would be under 40 columns). NAME and REPO show their whole text while the row
fits; on a narrower list REPO and NAME are cut together (the one furthest over first) down to 22
and 28 characters, then USER goes, and only then are REPO, WHERE and NAME cut further. UPDATED always stays. STARTED and AGENT are on the card,
which gives every time as a local time with the age after it (`started  2026-12-13 09:30 (3h)`).

The picker's **WHERE** reads "where it runs → where it is open", one column for the table's
WHERE and ATTACHED:

| WHERE            | Means                                                                    |
| ---------------- | ------------------------------------------------------------------------ |
| `bg`             | a cc background job, no terminal attached                                |
| `bg → iterm`     | the same, attached from iTerm (`+` joins several: `bg → iterm+tmux:cc`)  |
| `tmux`           | cc's agents tmux server (`tmux → iterm` when a terminal is attached)     |
| `iterm (ext)`    | running in that app, outside cc (`? (ext)`: an app cc does not know)    |
| `stopped·bg`     | stopped; `resume` starts it in `bg` (or `stopped·tmux`)                  |
| `⊘` before it    | Remote Control is down: the phone cannot reach it (heal reconnects it)   |
| `→ ?`            | who is attached could not be read                                        |

`?` in the picker lists the same legend under the keys, and the card says it in words
(`runs as a cc background job; open in iterm`).

The picker's keys work like vim's modes, so every key is a plain character that reaches it in any
terminal (no Option-as-Meta, no terminal settings). It opens in **insert mode**: typing searches,
the arrows move and **enter** attaches (or resumes a stopped session). **Esc** switches to
**normal mode** (the prompt turns to `[N] >`): typing no longer searches, and single keys act on
the selected session. **i** or **/** goes back to insert mode; **q**, or esc again, leaves. **?**
shows every key in the preview pane (press it again for the session); the header shows the
current mode's main keys (`enter attach · x stop · ? keys · / search · q quit`). The agents view
(below) opens in normal mode instead.

| Normal mode | Does                                                                                     | Then               |
| ----------- | ---------------------------------------------------------------------------------------- | ------------------ |
| j / k       | down / up (the arrows work in both modes)                                                |                    |
| enter       | attach (a stopped session: resume it, then attach)                                       | attached           |
| x           | stop, after a y/N (a keepalive session is refused, as `ccs stop` refuses it)             | the list, reloaded |
| r           | restart (`claude respawn`), after a y/N                                                  | the list, reloaded |
| h           | heal: reconnect Remote Control                                                           | the list, reloaded |
| s           | send a message (asked for in the terminal)                                               | the list, reloaded |
| e           | rename (the new name is asked for)                                                       | the list, reloaded |
| K           | keepalive on or off, for a keepalive session                                             | the list, reloaded |
| m           | move to the other backend (tmux ↔ bg), after a y/N                                       | the list, reloaded |
| p           | peek: the whole screen in `less`                                                         | back in the picker |
| y           | copy the phone link (else the id) with pbcopy, wl-copy or xclip, and say what was copied | back in the picker |
| o           | open the folder (`open`, or `xdg-open`), and say which                                   | back in the picker |
| f           | fork: a copy (`resume --fork`)                                                           | attached to it     |
| A           | adopt a session running outside cc, after a y/N                                          | attached to it     |
| n           | a new session in the same folder, on the account the list shows (if it shows one)        | attached to it     |
| a           | show or hide stopped sessions (`--all`)                                                  | the list, reloaded |
| 1, 2…       | only the first, second… account's sessions; 0 every account (with two or more accounts)  | the list, reloaded |
| R           | reload (the list goes stale in a picker left open)                                       | the list, reloaded |
| v           | hide or show the preview                                                                 |                    |
| ?           | these keys, in the preview                                                               |                    |
| i or /      | back to insert mode, to search                                                           |                    |
| q or esc    | leave (the agents view: back to the shell)                                               |                    |

Other letters do nothing in normal mode. Esc leaving normal mode needs fzf 0.46+; with an older
fzf, q leaves and esc stays in normal mode.

A key acts on exactly the row's session, on its own account: two accounts can have sessions with
the same short id.

After a reload the cursor stays on the session it was on, even when rows above it came or went
(fzf 0.71+, which can track a row by its session; an older fzf keeps the row number instead).

Rebind any verb in `[picker] keys` (below), or unbind it with `""`. A key of one character (`S`,
`!`) acts in normal mode only; any other key (`ctrl-x`, `f5`) acts in both modes, so a verb you
use while searching can have one. When a SESSION is left out of a command, its picker binds only
p, y, R, v and ? (plus j, k, i, / and q): enter does that command.

The rows are abbreviated (`● idle`, `◐ busy`,
`○ stop`; WHERE as above). With several accounts, each account's name is drawn in its own colour
(`[picker.account_colors]`, below), in the picker, on the preview's account line and in
`ccs list --plain` on a terminal (not when piped, nor with `NO_COLOR` set). The preview shows a live
background session's conversation from its screen, in its own colours, with Claude Code's
boilerplate left out (the welcome banner, notices, hints and an empty input box; the status line is
one dimmed row), long tool output folded, and a waiting permission prompt pinned on top under a red
`▲ waiting for permission`; any other session with a transcript shows
its last turns as Claude Code draws them (your prompts after `❯`, the agent's replies after `⏺`,
its tool calls dimmed after `⎿`), read from the transcript without asking claude; a session with
neither shows what it is and what enter would do. Everything is wrapped to the pane's width. fzf
runs with cc's own options and `[picker]` only: `FZF_DEFAULT_OPTS` and
the other `FZF_*` defaults in your shell are ignored.

If a source cannot be read (for example a tmux server that does not answer), `list` says so under
the table and exits 2, rather than showing a silently short list.

## Attach, peek and message

```bash
ccs attach SESSION                  # Ctrl+Z detaches to the shell; see "Ways out" below
ccs peek SESSION                    # the screen, rendered, without attaching
ccs peek SESSION -n 80 --json       # more rows, plus what the parser recognised
ccs send SESSION "message"          # or pipe the text on stdin
ccs rename SESSION NEW
```

**The agents view and the ways out of an attached session.** Where you land depends on the key
you leave with (issue #210). The agents view is ccs's own list of every session, with the cursor
on the one you just left: **enter** attaches the selected session (resuming a stopped one), every
picker key above works, it opens in normal mode (prompt `[N] >`), and one **q** or **esc** goes
back to the shell (q only, with an fzf older than 0.46). `ccs` opens it any time.

| Key | tmux session | bg session (`claude attach`) |
| --- | --- | --- |
| Ctrl+Z | detaches; keeps running; **shell** | Claude detaches; keeps running; **shell**, then a line saying `ccs` opens the agents view |
| prefix+d | detaches; keeps running; **shell** | no tmux: n/a |
| Shift+Ctrl+Z, or Ctrl+Backslash | detaches; keeps running; **agents view** | nothing special: Claude gets the key, and every way out lands on the shell |
| Ctrl+C once | Claude's own: clears typed text, or interrupts a reply | the same |
| Ctrl+C twice, empty prompt | Claude quits and the session **closes**; **shell** | Claude detaches into its own agents view and the session **keeps running**; a further Ctrl+C twice there detaches: **shell**. A bg session is never closed by a key (`/stop`, `ccs stop`) |
| Shift+Ctrl+C | not bound: reaches Claude exactly as without ccs (copy included); no leaving | the same |
| connection lost, crash, `ccs stop`, the session ending by itself | **shell**, nothing closed by ccs | **shell** |

How it works. For tmux, ccs binds the two keys on the `agents` server at every attach, for cc's
panes only (the same way as Ctrl+Z), and the two in one tmux command, so never one without the
other. The binding is the same whatever your config and whichever client attached last: it
detaches with `detach-client -E`, a command tmux runs in that client's own process, which exits
211 only if the client has `CCS_LEAVE_VIEW` set. ccs sets it on the clients it runs with the agents
view on, and on no other: a client with `[attach] view = false` (or no fzf), a plain `tmux attach`
and a client of an older ccs all detach with status 0, like Ctrl+Z. The variable belongs to the
client alone: it is not in the session, a pane or the server's environment. Nothing is written
anywhere, so another client or session, an earlier press or a reused pid cannot be mistaken for
the key, and a crash or a lost connection ends with some other status. In any other pane on that
server the keys reach the program byte for byte as before. ccs never closes a session and never
reads a screen: Ctrl+C twice closes a tmux session because Claude quits, by its own rule (the
first press clears typed text or interrupts a reply). A background session has no tmux: ccs runs
`claude attach` as it always did and cannot see which key left, so Shift+Ctrl+Z and
Ctrl+Backslash do nothing special there.

Your own keys come first: ccs binds a key only if the server's root table has no binding for it at
all, and sets nothing for a key it cannot read. A key that already has a binding, whoever made it
(say Ctrl+Backslash to `next-window`), is never replaced; that key then does what that binding
does, and the other still works. Limits: the command runs in tmux's `default-shell` (sh, bash and
zsh are tested), so a shell startup file that stops `exit` from running (BASH_ENV or `.zshenv`
that exits 1) breaks the status for every shell, and ccs then lands on the shell, never on the
view and never closing anything. A read-only tmux client (`attach -r`) cannot use the keys, as
with Ctrl+Z; prefix+d is the way out there.

Shift needs the terminal to report it: tmux asks for that (`CSI > 4;2 m`) when the server's
`extended-keys` is `on` or `always`; ccs changes no tmux or iTerm setting. Where Shift is not
reported Shift+Ctrl+Z arrives as plain Ctrl+Z (shell); Ctrl+Backslash always works. Ctrl+Backslash
is unbound in Claude Code, tmux and iTerm. Sessions already running, and clients started by an
older ccs, get the bindings the next time a newer ccs attaches to the server; an older ccs only
sets Ctrl+Z again, which leaves the two keys alone. An older ccs's client and a plain `tmux attach`
have no `CCS_LEAVE_VIEW`, so on either key they detach with status 0 (the shell, as Ctrl+Z does).
Only the ccs that starts a client sets that variable: ccs drops an inherited one from its own
environment as the first thing it does, so nothing it starts (a tmux server, a session, a pane, a
client, `ccs claude`) ever carries one from an outer session.

ccs runs the client as a foreground job of its own, as a shell does, so Ctrl+C and Ctrl+Z reach
only the client: ccs is never killed or suspended with it. However the client ends, ccs then
reads and drops what is typed (Ctrl+C included, as a plain key) until the keyboard has been quiet
for 0.3 s, 3 s at most, so a held Ctrl+C or a late tap never kills ccs. With `[attach] view = false`
or without fzf, ccs hands the terminal to the client and every way out lands on the shell: a
Ctrl+Z in Claude's own agents view there leaves a suspended `claude` job (`fg` resumes it).

`peek` options: `-n`, `--lines` (rows from the bottom, default 40), `--raw` (the bytes
`claude logs` printed, or the pane's captured screen on tmux), `--json`, `--color`/`--no-color`
(the screen's own colours; by default on when stdout is a terminal and `NO_COLOR` is unset; `--raw`
and `--json` are always plain). A background session's screen is rendered at the size its terminal
really has (read from Claude Code's own cursor moves), so its status and rule rows come out whole.
`attach` takes `--nest`
for a tmux session from inside another tmux server. Given a stopped session, `attach` asks whether
to resume it (enter means yes) and then attaches; answering no starts nothing and prints its
`ccs resume` command. `new`, `resume` and `adopt` print that command too, under `attach:`, by id:
it is the one to use from a terminal's restored scrollback after a restart.

`send` attaches privately, waits for a prompt it recognises, requires the input box to be
**empty** (it never clears what someone else typed), types the text as a bracketed paste, presses
Enter, confirms that the box emptied and the session went busy (or the text shows as queued), and
detaches. It takes idle and busy sessions; waiting, shell-mode, stopped and unknown ones are
refused with the reason, and so are keepalive sessions and sessions with another terminal attached
(see [Sending while a terminal is attached](#sending-while-a-terminal-is-attached)).
When `ps` cannot be read, ccs cannot tell whether a terminal is attached, and `send`, `restart`,
`heal` and `move` refuse ("cannot tell whether a terminal is attached (…); --force overrides")
rather than assume nobody is (exit 2).

| Option             | Meaning                                                                                  |
| ------------------ | ---------------------------------------------------------------------------------------- |
| `--wait-idle SECS` | Wait up to SECS (max 600) for the session to go idle first.                              |
| `--as LABEL`       | Prefix the text with `[LABEL]`.                                                          |
| `--no-enter`       | Type it, do not submit.                                                                  |
| `--while-attached` | Also when a terminal is attached, with care (below). `--no-while-attached`: refuse, whatever the config says. |
| `--force`          | Also a keepalive session, or one with a terminal attached (or when that cannot be told). |

Exit status 3 means the text was typed but delivery could not be confirmed.

#### Sending while a terminal is attached

Every terminal attached to a session shares its one input box, so a send would land in the middle of
what someone is typing. It is therefore refused, unless you opt in: per send with `--while-attached`
(MCP: `while_attached`), or for every send that does not say, crew mail included, with
`[send] while_attached = true`. ccs then:

1. Claims the session, so that its status line can say so (below).
2. Waits until the input box has not changed for 2 seconds, and gives up after 10.
3. Stashes a draft with Claude's own Ctrl+S. If another draft is stashed already it refuses: Claude
   keeps only one.
4. Types the message and reads the box back, twice. It presses Enter only if the message stands there
   alone; otherwise nothing is submitted, and the error says what is left in the box.
5. Confirms the message, and that the draft is back: Claude restores it when a message is submitted.

It also refuses at a permission prompt, in shell mode, while someone is scrolled back in tmux, and
with `--no-enter`. A draft that was stashed before, with the box empty, lands in the box: Claude does
that on every submit.

Vim's mode stays as it was. The sender is told that a terminal was attached and to check the result,
because one gap cannot be closed: a key pressed, or a prompt that comes up, in the instant between
the last look and Enter. `--force` alone does none of this: it just types.

The claim is the file `~/.local/state/cc/claims/<session id>`: its first line is when it expires (Unix
seconds), its second what to show (`UNDER AGENT CONTROL`). A status line command can show it, with
the `session_id` that Claude passes on stdin. Claude redraws an idle session's status line only with
[`refreshInterval`](https://code.claude.com/docs/en/statusline) set, so use `"refreshInterval": 1`:

```bash
claim=~/.local/state/cc/claims/$(jq -r .session_id <<<"$input")
if { read -r until && read -r what; } 2>/dev/null <"$claim" && ((until > $(date +%s))); then
  printf '\e[1;97;41m %s \e[0m' "$what"
fi
```

`rename` types `/rename NEW` through the same gate and is refused for keepalive sessions.
A session keeps its latest name when it stops and is resumed, however it was renamed: ccs saves a
`/rename` typed in Claude or on the phone the next time it reads the sessions (the supervisor does
every 15 s), and reads it from the conversation file if it stopped before that.

## Stop, resume and adopt

```bash
ccs stop SESSION                    # claude stop, then waits until it is gone; conversation kept
ccs stop SESSION --force            # a keepalive session too: pauses its supervision first
ccs resume SESSION                  # same id, the options claude saved; attaches
ccs resume SESSION -d               # do not attach
ccs resume SESSION --fork -n copy   # a COPY with new options and a new id
```

`resume` options: `-d`, `--detach`; `--fork`; `-n`, `--name` and `--perm` (with `--fork`);
`--trust`. Several stopped sessions sharing a name are listed with their ids; resume one by id.
A resumed session keeps the folder it ran in (a worktree too); `resume` never makes a new one.

One process per conversation, always:

- `stop` returns only once the session's process is gone and claude lists none for it; when it
  cannot tell, it says so and exits 3 rather than guessing.
- `resume` (and every other start) first checks that the conversation is not running anywhere:
  in the background, in a terminal, on any account. A running one is attached to, or refused.
- If claude starts a **copy** under a new id instead of resuming, cc stops the copy, keeps both
  transcripts, and reports both ids; `ccs resume` again tries again.
- Each conversation has one lifecycle lock (`~/.local/state/cc/locks/<uuid>.lock`), held by
  `new`, `resume`, `stop`, `restart`, `adopt`, `send`, `rename`, `heal` and the supervisor.

### After a restart or a crash: `ccs restore`

```bash
ccs restore                         # list what was lost, then ask which to resume
ccs restore --all                   # every one except crew workers (--crew: those too)
ccs restore SESSION...              # just these, by name or id
ccs restore --json                  # list them as JSON
ccs restore --forget                # stop offering them (or just the ones named)
```

The supervisor writes down what is running every 15 s. When the Mac restarts, or cc's tmux server
or an account's background daemon goes down, the sessions that ran in it are **lost**: a Mac
notification says how many, once (after 30 s), and `ccs restore` lists them with their folder, account, backend,
last activity and whether each was busy or waiting. At the prompt, enter takes all but the crew
workers (their parent decides about those); `1,3-5`, `all` and `none` work too.

Each comes back as `ccs resume` would bring it: the same id, account, backend and folder, with the
same checks. It sits idle: nothing is sent to it. They start one after another, so they don't
overload the Mac. One that fails doesn't stop the rest: it is reported with the reason and the
command to run next, stays on the list, and the exit status is 1. A session where Claude asks
whether to resume from a summary is named at the end; ccs never answers for you.

Not listed: a session you quit or stopped, one retired for being idle, a keepalive session (the
supervisor brings those back), and a claude you run in a terminal of your own. A lost session is
offered for 7 days, or until it runs again. Known limits: the supervisor must have been running
before the crash; when you quit sessions within seconds of a crash, or quit the last few in the
tmux server within seconds of each other, ccs can tell only if Claude has a `SessionEnd` hook to
log, and otherwise lists them as lost (`tmux kill-server` always does); and the last session left in the tmux server is not counted as lost
when only that server goes, because the server also ends when you close its last session.

`adopt` moves an interactive session (VS Code, a plain terminal tab, a legacy tmux pane) into a
background session. It takes only sessions cc does not manage; a conversation cc started is
refused, even when someone opened it in a terminal by hand. It stops exactly that process (SIGTERM, then SIGKILL after 10 s, checking the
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
ccs claude --resume         # Claude's own options go here: ccs never passes one on by guessing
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
worktree = "auto"             # "auto": each session in a repo gets its own git worktree; "never"
backend = "tmux"              # where `new` starts a session: "tmux" or "bg" (MCP and keepalive: bg)

[tmux]
socket = "agents"             # cc's tmux server (`tmux -L agents`), shared by every account

[list]
show_stopped_days = 14        # hide stopped sessions started more than this many days ago

[picker]                      # the fzf picker (`ccs list`, or a SESSION left out)
height = "90%"                # fzf --height
preview = true                # the preview pane
preview_window = "right,33%,border-left,<40(down,50%,border-top)"   # fzf --preview-window
options = ""                  # more fzf options, shell-quoted; they come last, so they win
keys = {}                     # rebind a verb, e.g. { stop = "S", open = "" } ("" unbinds it);
                              # one character: normal mode only; ctrl-x, f5…: both modes.
                              # verbs: stop restart heal peek send rename fork adopt new copy open
                              # all reload keep move help preview. An unknown verb, a key bound
                              # twice, or enter, esc, j, k, i, /, q or 0…9 (the picker's own) is a
                              # config error

[picker.account_colors]       # with [accounts]: each account's colour in the ACCOUNT column (the
sub1 = "cyan"                 # picker and `ccs list --plain`) and on the preview's account line.
sub2 = "#ff8700"              # A name (black red green yellow blue magenta cyan white, or
                              # bright-<name>) or #rrggbb. An account left out takes cyan, magenta,
                              # blue, bright-cyan, bright-magenta, bright-blue by its place in
                              # [accounts]. An unknown colour or account is a config error

[attach]
view = true                   # Shift+Ctrl+Z / Ctrl+\\ from a tmux session open the agents view
                              # (needs fzf); false: back to the shell, as before 0.4

[trust]
auto = false                  # true: trust every folder without a trusted-dirs entry (see
                              # "Workspace trust": a cloned repo's hooks then run unasked)

[send]
while_attached = false        # true: a send that does not say goes ahead while a terminal is
                              # attached (see "Sending while a terminal is attached")

[logs]
dir = "~/.local/state/cc/logs"   # per-session debug files and the supervisor's log
keep_days = 14                   # read and validated; nothing prunes the logs yet

[supervise]
tick = 15                     # seconds between supervisor passes
waiting_alert = 5             # minutes a non-keepalive session may wait at a prompt before one
                              # macOS notification (see "Waiting alert"); 0 turns it off
waiting_repeat = [5, 30, 60]  # minutes between repeats of an unanswered alert; the last gap
                              # repeats until the session moves on; [] turns repeats off

[heavy]
slots = 1                     # how many `ccs heavy` commands run at once on this Mac (see "Heavy jobs")

# [[webhook]]                 # one table per HTTP target the supervisor posts the session listing
# name = "board"              # to (see "Webhooks"); none by default, and then nothing is sent
# url = "http://127.0.0.1:8787/hooks/sessions"

# One table per always-on session (see "Keepalive sessions"). `key` and `permission` are required.
[aliases]                     # commands of your own: ccs with arguments in front (see Aliases)
agents = []                   # `agents ARGS` is `ccs ARGS`
here = ["--no-worktree"]      # `here ARGS` is `ccs --no-worktree ARGS`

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
3. A terminal is attached, or `ps` cannot say whether one is: type `/remote-control` through the
   send gate rather than respawn under someone's terminal.
4. Two failed respawns: restart according to the entry's `restart` mode.
5. Stopped, retired or dead: resume it, backing off from 30 s to 15 min. The first pass after a
   boot resumes every entry.

**Waiting alert.** Each pass also looks at every other session: one that has sat at a prompt
(state `waiting`, such as a permission prompt in `auto` mode) for longer than `[supervise]
waiting_alert` minutes (default 5; 0 turns it off) gets a macOS notification, naming the session,
the prompt's first line from `peek` and how long it has waited (`Bash command: rm -rf build (5
min)`). While nobody answers it repeats: `[supervise] waiting_repeat` lists the minutes between
alerts, 5, then 30, then every 60 by default (the last gap repeats); `waiting_repeat = []` turns
repeats off, and `waiting_alert = 0` still turns every alert off. A stall is the session plus the
pass that first saw it waiting; its alert count and the time of the last one are recorded in
`supervise-state.json`, so a supervisor restart carries on the series instead of starting it
again. A pass sends at most one alert per session, so a Mac that slept through several repeats
gets one on waking, and the next comes a full gap later. An alert that could not be shown (`osascript` missing or failing) uses up no step: it is retried
about a minute later, with one log line for the run of failures. macOS itself can still drop a
shown one (notifications off for `osascript`, a Focus mode), and ccs cannot tell. A long prompt is
shortened, never the wait. Once the session moves on the series
stops, and its next stall starts a new one. Keepalive sessions, `idle` or `busy` ones, and crew
children (their parent gets the escalation) are never told; a child detached from its crew is told
like any top-level session. There is no phone push.

**tmux server watch.** Every pass also records the agents tmux server's pid and start time (and
its sessions) under the `tmux` key of `supervise-state.json`. When the server is gone or replaced
by another process, `supervise.log` gets one line, even with no `[[keepalive]]` entry:
`tmux server agents: pid 1234 (up since 2026-12-17T08:00:00Z) replaced by pid 5678 (up since
2026-12-18T22:03:55Z); lost: alerting (a1b2c3d4), ...` (`replaced by` becomes `gone` when no server
answers; a server that merely does not answer in time is told once and not counted as gone).
`ccs doctor` shows the server's pid and uptime.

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

**Changing an entry's `permission` or `agent`.** Claude Code keeps the flags a background session was
started with, and a respawn reuses them, so an entry changed later does not reach a session that
already runs. `ccs doctor` then says which flags differ and names the command: `ccs restart SESSION`.
For such a session it stops it, has claude drop the saved job (`claude rm`, which keeps the
conversation) and resumes the same conversation with the entry's flags; the other saved flags, the
pin and the phone's Remote Control link stay. Dropping the job also deletes the job's own folder,
`~/.claude/jobs/<id>`, with the session's `tmp` folder in it: move files you want to keep out of
there first. The supervisor never does this by itself. A session in
a git worktree under `.claude/worktrees`, or one with no transcript yet, is only respawned, and
doctor names `--fresh` instead: dropping its job could delete the worktree.

`heal` respawns when the session is idle and unattached, otherwise types `/remote-control`. It
reports healed only on a fresh heartbeat; otherwise it says "cannot verify" and exits 3. When `ps`
cannot say whether a terminal is attached, `heal` refuses unless `--force`, which types
`/remote-control` (it disconnects no one). `restart`
refuses a session mid-turn or attached unless `--force`. A restart that stops the session and starts
it again (new flags, `--fresh`, or on tmux) is also refused when it is run from inside that session,
even with `--force`: the stop would kill `ccs` before the start. `ccs stop --force` writes the pause flag
before it stops a keepalive session, so the supervisor does not bring it straight back; `ccs keep
NAME on` hands it back to the supervisor.

**After upgrading `ccs`**, a supervisor or MCP server that is already running keeps the old code
until it restarts: restart the LaunchAgent (`launchctl kickstart -k gui/$(id -u)/<label>`) and any
keepalive session whose MCP server you want on the new version (`ccs restart SESSION`).

## Webhooks: push the session listing to other tools

The supervisor can POST the session listing to any HTTP target you configure: a dashboard, a
notifier, an automation of your own. The target needs no collector of its own and no knowledge of
how the supervisor works; it receives one documented JSON document. **Off by default**: without a
`[[webhook]]` entry nothing is collected for it and no connection is ever opened.

One `[[webhook]]` table per target, as many as you like:

<!-- webhook-config -->

```toml
[[webhook]]
name = "board"                              # the target's identity: unique, used in logs and commands
url = "http://127.0.0.1:8787/hooks/sessions"
events = ["listing", "changes"]             # default ["listing"]
interval = 60                               # seconds between listings (default 60; 5 to 86400)
timeout = 5                                 # seconds an attempt may take (default 5; 1 to 30)
auth_env = "BOARD_HOOK_TOKEN"               # optional: the NAME of an environment variable

[[webhook]]
name = "notifier"
url = "https://hooks.example.test/in/sessions"
events = ["changes"]
include_names = false                       # no session names, folders, repos, accounts or places
auth_command = ["print-secret", "notifier-hook"]   # a command that prints the secret
allow_remote = true                         # required for a target that is not this machine
```

| Key             | Default       | What                                                                                                                                                             |
| --------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`          | required      | Lowercase letters, digits, `-` and `_`. Unique.                                                                                                                  |
| `url`           | required      | `http://` or `https://`. No user name or password in it, and no `#fragment`. Logs and command output show only its scheme, host and port.                        |
| `events`        | `["listing"]` | `listing`: the listing every `interval` seconds, the first one when the supervisor starts. `changes`: the listing again, early, when a session's STATE changes.  |
| `interval`      | `60`          | Seconds between listings.                                                                                                                                        |
| `timeout`       | `5`           | Seconds to connect, and the same again to be answered.                                                                                                           |
| `include_names` | `true`        | `false` leaves out every field that names something of yours (see the table below).                                                                              |
| `auth_env`      | none          | The name of an environment variable holding the secret.                                                                                                          |
| `auth_command`  | none          | A command and its arguments (no shell) that prints the secret. One of the two at most.                                                                           |
| `allow_remote`  | `false`       | `true` allows a target that is not a loopback address.                                                                                                           |

A key ccs does not know is a config error, so there is no way to write a secret into the file: no
`token`, `secret` or `headers` key exists. The supervisor reads the config when it starts: restart
it after changing a `[[webhook]]` entry (see "After upgrading" above for the command).

**Safe by default.** A target on this machine needs nothing more: `localhost`, `127.0.0.1` (any
address in `127.0.0.0/8`) or `[::1]`, decided by how the URL is written, and `localhost` is checked
again when it is resolved. Any other host is refused when the config is read unless the entry has
all three of `allow_remote = true`, an `https://` URL and `auth_env` or `auth_command`. Plain
`http://` to another machine is always refused. A redirect is never followed and a proxy from the
environment is never used, so a document goes to the URL in the config or nowhere. An `https://`
target's certificate is always verified.

**Authentication.** With `auth_env` or `auth_command` every request carries `Authorization: Bearer
<secret>`. The secret is read when a delivery is made, kept in memory only, and read again after
the target answers 401 or 403. Under launchd, `auth_env` means an `EnvironmentVariables` entry in
the supervisor's LaunchAgent; `auth_command` runs each time the secret is needed, with ten seconds
to answer, so it can read a keychain or a secret manager. If the secret cannot be read (the variable
is unset, the command fails) nothing is sent: a target that asks for a secret never gets a request
without one. The secret, the command's output and its error text never reach a log, an error
message or the document.

### What a target receives

One `POST` with `Content-Type: application/json`, a `User-Agent` of `agent-sessions-webhook/<version>`,
and two headers that repeat fields of the body: `X-Agent-Sessions-Event` and
`X-Agent-Sessions-Delivery`. The body is the same listing `ccs list --json` prints, cut down to the
fields below. **This table is the whole of what leaves the machine**: a field ccs adds to its
listing later is not sent until it is added here.

| Field          | What                                                                                                                                   |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `schema`       | Always `agent-sessions.webhook`.                                                                                                       |
| `version`      | `1`. It goes up when a field is removed or changes meaning; fields may be added within a version, so ignore the ones you do not know.  |
| `event`        | `listing` (the interval's), `change` (sent early because a STATE changed) or `test` (`ccs webhook test`). All three carry the listing. |
| `delivery`     | An id for this document. A retry repeats it, so a receiver can drop a duplicate.                                                       |
| `target`       | The entry's `name`.                                                                                                                    |
| `generated_at` | When the listing was read, UTC.                                                                                                        |
| `tool_version` | The ccs version that sent it.                                                                                                          |
| `complete`     | `false` when a source could not be read: `sessions` is then what could be read, often nothing. Never treat that as "all stopped".      |
| `names`        | The entry's `include_names`.                                                                                                           |
| `changes`      | For a target that takes `changes`: each session whose STATE differs from the last listing, as `session_id`, `ref`, `from`, `to`. `from` is null for a session newly listed, `to` is null for one no longer listed. Empty otherwise. |
| `sessions`     | One object per session, with the fields of the next table.                                                                             |
| `sources`      | Each source ccs read and how it went (`ok`, or why not). Left out with `include_names = false`: a source's name carries its account.   |

Each session:

<!-- webhook-fields -->

| Field           | With `include_names = false` | What                                                                                           |
| --------------- | ---------------------------- | ---------------------------------------------------------------------------------------------- |
| `kind`          | yes                          | `background`, `interactive`, or a stopped one's kind.                                          |
| `id`            | yes                          | The short id.                                                                                  |
| `session_id`    | yes                          | The conversation's id (a UUID).                                                                |
| `ref`           | yes                          | What you type to mean this session: the short id, else the conversation id.                    |
| `pid`           | yes                          | Its process id, null when none runs.                                                           |
| `state`         | yes                          | ccs's STATE: `waiting`, `busy`, `idle`, `shell`, `starting`, `failed`, `dead`, `stopped`, `unknown`. |
| `agents`        | yes                          | Background subagents running now.                                                              |
| `rc`            | yes                          | The Remote Control column.                                                                     |
| `backend`       | yes                          | Where it runs (`bg`, `tmux`, `ext`), or null.                                                                |
| `managed`       | yes                          | Whether ccs has a record of it.                                                                |
| `bg_id`         | yes                          | Its background job's short id, or null.                                                        |
| `worktree`      | yes                          | Whether it runs in a Claude worktree (a boolean, not the path).                                |
| `started_at_ms` | yes                          | When it started, epoch milliseconds, or null.                                                  |
| `started_at`    | yes                          | The same as ISO 8601, or null.                                                                 |
| `age_s`         | yes                          | Seconds since it started.                                                                      |
| `last_agent_at` | yes                          | When the agent last replied (a time, never the reply), or null.                                |
| `last_agent_s`  | yes                          | Seconds since then.                                                                            |
| `last_user_at`  | yes                          | When a person last sent it a message (a time, never the message), or null.                     |
| `last_user_s`   | yes                          | Seconds since then.                                                                            |
| `updated_at`    | yes                          | The newest of the three times above.                                                           |
| `updated_s`     | yes                          | Seconds since then.                                                                            |
| `crew`          | yes, without `parent_name`   | For a crew worker: `parent` (a conversation id), `parent_name`, `depth`, `independent`, `children` (a count). |
| `attached`      | yes, without `where`         | The terminals attached to it: each `pid` and `where` (`iTerm`, `tmux:main`); null when unknown. |
| `name`          | no                           | The session's name.                                                                            |
| `cwd`           | no                           | Its folder: a full path, which usually shows the repo and, for a worktree, its branch's name.  |
| `repo`          | no                           | The repo's name.                                                                               |
| `account`       | no                           | Its account's name (only with `[accounts]`).                                                   |
| `chosen_by`     | no                           | Why that account was chosen (only with `[accounts]`); it can name a pool.                      |
| `where`         | no                           | Where it runs: a terminal's or a tmux session's name.                                          |

<!-- /webhook-fields -->

**Never sent**, whatever the options: anything a session said or was asked (the listing's `last`
column, a transcript's first message, and a waiting prompt's text are both left out; the times of
the last messages are sent, never the messages), transcripts, the environment, tokens and
credentials, the config file, Claude's own `status` and `state` words, the default override and
the account notices. `ccs webhook test NAME --print` prints the exact document a target would get
and sends nothing.

An example, with invented values:

<!-- webhook-example -->

```json
{
  "schema": "agent-sessions.webhook",
  "version": 1,
  "event": "change",
  "delivery": "3f6c1d0e9a4b4c2f8e7d6a5b4c3d2e1f",
  "target": "board",
  "generated_at": "2026-03-02T09:15:30Z",
  "tool_version": "1.2.3",
  "complete": true,
  "names": true,
  "changes": [
    {
      "session_id": "11111111-2222-4333-8444-555555555555",
      "ref": "1a2b3c4d",
      "from": "busy",
      "to": "waiting"
    }
  ],
  "sessions": [
    {
      "kind": "background",
      "id": "1a2b3c4d",
      "session_id": "11111111-2222-4333-8444-555555555555",
      "ref": "1a2b3c4d",
      "pid": 4321,
      "state": "waiting",
      "agents": 0,
      "rc": "connected",
      "backend": "tmux",
      "managed": true,
      "bg_id": "1a2b3c4d",
      "worktree": true,
      "started_at_ms": 1772442000000,
      "started_at": "2026-03-02T09:00:00.000Z",
      "age_s": 930,
      "last_agent_at": "2026-03-02T09:15:20.000Z",
      "last_agent_s": 10,
      "last_user_at": "2026-03-02T09:05:00.000Z",
      "last_user_s": 630,
      "updated_at": "2026-03-02T09:15:20.000Z",
      "updated_s": 10,
      "name": "tidy-imports",
      "cwd": "/home/sam/code/example-app/.claude/worktrees/tidy-imports",
      "repo": "example-app",
      "where": "tmux:agents",
      "attached": []
    }
  ],
  "sources": {
    "claude agents --json": "ok",
    "process table": "ok",
    "sessions.json": "ok"
  }
}
```

### What a receiver may rely on

- **The newest state, at least once.** While the target answers, the newest listing reaches it. A
  delivery that fails is retried three times, 1, 4 and 15 seconds apart, on a network error, a
  timeout, or a 408, 425, 429 or 5xx answer; any other answer is not retried. Then that document
  is dropped, and the next listing (at most `interval` seconds later) is tried afresh.
- **Latest wins.** Each target has one slot. A document made while an older one is still
  undelivered replaces it, and their `changes` are folded into one (each session from its first
  state to its last; one that came back to where it started is left out). So a slow or dead target
  holds one document, never a queue, and a receiver may miss intermediate states: every document
  is the whole listing, so the newest one is always enough.
- **In order, with duplicates possible.** One target's documents are sent one at a time, in the
  order they were made. A retry whose first attempt did arrive is a duplicate with the same
  `delivery`.
- **Changes are seen once per supervisor pass** (`[supervise] tick`, 15 seconds by default), so a
  state that comes and goes between two passes is not reported.
- **Only the status of your answer is read.** Any 2xx is success. The body and the headers are
  ignored, and nothing a target answers changes what the supervisor does.
- **Silence is not "no sessions".** While the supervisor cannot read the sessions at all (or is
  not running), nothing is sent: treat a listing several intervals old as stale.
- **Nothing after the supervisor stops.** Documents are not kept on disk: a supervisor that
  restarts sends a fresh listing and starts `changes` from there.

**A target never holds the supervisor up.** Deliveries run on one thread per target, off the
supervisor's own loop; a slow, failing or refusing target delays neither the keepalive checks nor
the other targets. The supervisor's pass only reads the listing (the work of one `ccs list`) when
a listing is due or a state changed. A target that starts failing gets one line in `supervise.log`
(`webhook board (http://127.0.0.1:8787): not delivered: connection refused (1 in a row)`), another
when the reason changes, and one when it is `delivering again`: never the document, the secret, or
the URL beyond its host and port.

### Check a target

```bash
ccs webhook test board            # send one `test` document now and say how it went (exit 1 if not)
ccs webhook test board --print    # print the document it would send; send nothing
ccs webhook status                # each target's last success and last failure (--json)
ccs webhook schema                # the document's JSON Schema
```

`test` sends once, with no retry, from the command itself, so it works without a supervisor.
`status` shows what the running supervisor recorded in `~/.local/state/cc/webhooks.json`: the
times of the last success and the last failure, why it failed, how many attempts have failed in a
row and how many documents were delivered.

### A worked example

A receiver on this machine, in a file of its own, that keeps the newest listing and prints each
change:

```python
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = open("/home/sam/.config/board/hook-token").read().strip()
latest = {}


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_response(401)
        else:
            document = json.loads(body)
            if document["schema"] == "agent-sessions.webhook" and document["complete"]:
                latest.update(document)
                for change in document["changes"]:
                    print(change["ref"], change["from"], "->", change["to"])
            self.send_response(204)
        self.end_headers()


HTTPServer(("127.0.0.1", 8787), Hook).serve_forever()
```

Its entry is the first one above. The supervisor's LaunchAgent gets the same secret as
`BOARD_HOOK_TOKEN` in its `EnvironmentVariables` (or use `auth_command` to read it from where you
keep it). Then restart the supervisor and run `ccs webhook test board`: it prints `board
(http://127.0.0.1:8787): delivered (HTTP 204) in 0.01s`, and from then on the receiver has the
listing within a minute of any change and within 15 seconds of a STATE changing.

### The document's JSON Schema

`ccs webhook schema` prints this:

<!-- webhook-schema -->

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "agent-sessions webhook document",
  "type": "object",
  "required": [
    "schema",
    "version",
    "event",
    "delivery",
    "target",
    "generated_at",
    "tool_version",
    "complete",
    "names",
    "changes",
    "sessions"
  ],
  "properties": {
    "schema": {"const": "agent-sessions.webhook"},
    "version": {"const": 1},
    "event": {"enum": ["listing", "change", "test"]},
    "delivery": {"type": "string", "minLength": 1},
    "target": {"type": "string"},
    "generated_at": {"type": "string", "format": "date-time"},
    "tool_version": {"type": "string"},
    "complete": {"type": "boolean"},
    "names": {"type": "boolean"},
    "changes": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["session_id", "ref", "from", "to"],
        "properties": {
          "session_id": {"type": "string"},
          "ref": {"type": "string"},
          "from": {
            "enum": [
              "waiting",
              "busy",
              "idle",
              "shell",
              "starting",
              "failed",
              "dead",
              "stopped",
              "unknown",
              null
            ]
          },
          "to": {
            "enum": [
              "waiting",
              "busy",
              "idle",
              "shell",
              "starting",
              "failed",
              "dead",
              "stopped",
              "unknown",
              null
            ]
          }
        }
      }
    },
    "sessions": {
      "type": "array",
      "items": {
        "type": "object",
        "required": [
          "kind",
          "id",
          "session_id",
          "ref",
          "pid",
          "state",
          "agents",
          "rc",
          "backend",
          "managed",
          "bg_id",
          "worktree",
          "started_at_ms",
          "started_at",
          "age_s",
          "last_agent_at",
          "last_agent_s",
          "last_user_at",
          "last_user_s",
          "updated_at",
          "updated_s"
        ],
        "properties": {
          "kind": {"type": "string"},
          "id": {"type": "string"},
          "session_id": {"type": "string"},
          "ref": {"type": "string"},
          "pid": {
            "type": [
              "integer",
              "null"
            ]
          },
          "state": {"type": "string"},
          "agents": {
            "type": "integer",
            "minimum": 0
          },
          "rc": {"type": "string"},
          "backend": {
            "type": [
              "string",
              "null"
            ]
          },
          "managed": {"type": "boolean"},
          "bg_id": {
            "type": [
              "string",
              "null"
            ]
          },
          "worktree": {"type": "boolean"},
          "started_at_ms": {
            "type": [
              "integer",
              "null"
            ]
          },
          "started_at": {
            "type": [
              "string",
              "null"
            ]
          },
          "age_s": {
            "type": [
              "integer",
              "null"
            ],
            "minimum": 0
          },
          "last_agent_at": {
            "type": [
              "string",
              "null"
            ]
          },
          "last_agent_s": {
            "type": [
              "integer",
              "null"
            ],
            "minimum": 0
          },
          "last_user_at": {
            "type": [
              "string",
              "null"
            ]
          },
          "last_user_s": {
            "type": [
              "integer",
              "null"
            ],
            "minimum": 0
          },
          "updated_at": {
            "type": [
              "string",
              "null"
            ]
          },
          "updated_s": {
            "type": [
              "integer",
              "null"
            ],
            "minimum": 0
          },
          "name": {"type": "string"},
          "cwd": {"type": "string"},
          "repo": {"type": "string"},
          "account": {"type": "string"},
          "chosen_by": {
            "type": [
              "string",
              "null"
            ]
          },
          "where": {"type": "string"},
          "crew": {
            "type": "object",
            "required": [
              "parent",
              "depth",
              "independent",
              "children"
            ],
            "properties": {
              "parent": {
                "type": "string"
              },
              "parent_name": {
                "type": [
                  "string",
                  "null"
                ]
              },
              "depth": {
                "type": "integer"
              },
              "independent": {
                "type": "boolean"
              },
              "children": {
                "type": "integer",
                "minimum": 0
              }
            }
          },
          "attached": {
            "type": [
              "array",
              "null"
            ],
            "items": {
              "type": "object",
              "required": [
                "pid"
              ],
              "properties": {
                "pid": {
                  "type": "integer"
                },
                "where": {
                  "type": "string"
                }
              }
            }
          }
        }
      }
    },
    "sources": {"type": "object", "additionalProperties": {"type": "string"}}
  }
}
```

## Heavy jobs: `ccs heavy`

Test matrices, devcontainer builds and `make check` from many sessions at once can saturate the
Docker VM. `ccs heavy -- COMMAND` runs COMMAND once one of the machine's slots is free, across
accounts, repos and terminals. Nothing calls it for you: a hook, a wrapper or a line in a Makefile
does, and a command nobody wraps is never limited.

```bash
ccs heavy -- make check               # waits its turn, then runs make check
ccs heavy --max-wait 120 -- make e2e  # gives up after 2 minutes: exit 75, make not started
ccs heavy                             # who holds the slots and who waits (add --json for scripts)
```

COMMAND is a program and its arguments, not a shell line (`ccs heavy -- sh -c '…'` for one).
`[heavy] slots` in the config file is how many run at once (default 1); changing it applies to jobs
already waiting, and lowering it never stops a running job: new jobs wait until fewer than the new
number run.

**It behaves as if ccs were not there.** Once a slot is free ccs *becomes* COMMAND: the same
process, so the same exit status, signals, Ctrl+C, terminal, input, output, working directory and
signal mask, and nothing of ccs left running. It leaves no environment variable and no open file
behind. One limit: Python starts with SIGPIPE and SIGXFSZ ignored, so ccs puts those two back to
the default before it runs COMMAND; a caller that had deliberately ignored them loses that. ccs's
own lines go to stderr only, and never delay COMMAND (a closed or full stderr is skipped): while a
job waits it says once, then every two minutes, who holds the slot (session, repo, command, since
when) and how many are ahead; a job that starts at once prints nothing.

**What it stores and shows.** Only the program's name and, for `make`, its target names, and only
when every option on the line is one ccs can read exactly (`-j 4`, `-C dir`, `--no-print-directory`
and the like; `NAME=value` words are skipped); any other `make` line shows just `make`. A first word
holding `=` shows as `command`. Arguments can hold secrets, so the command line never reaches a
file or a message, and a record read back is cleaned (control characters, line breaks, length)
before it is shown. State is under `~/.local/state/cc/heavy/`, files 0600 in a folder 0700 that
must belong to you and not be a link; otherwise it is a queue fault.

**The slot is a process.** A slot is a small record: the process id of the job and that process's
start time, as text exactly as the system reports it (never converted, so a different `TZ` does not
matter). The slot is taken while that exact process lives and free otherwise, so it is freed the
moment COMMAND ends however it ends (`kill -9`, the terminal closing, a crash), with no daemon,
timeout or clean-up run, and a recycled process id is not mistaken for the job. A start time that
cannot be read is a queue fault. What this gives up, stated plainly:

- Children that outlive COMMAND (a server it started, the children of a `make` that was killed) do
  not hold the slot: they may still be using the machine while the next job starts.
- The limit is not exact if someone deletes or edits the state files: a missing or damaged record
  counts as a free slot, so new jobs may start while the old ones run.

**Order.** Waiting jobs are let in by arrival order, and nobody is passed: a job takes a slot only
when fewer live jobs are ahead of it than there are free slots. With several free slots two waiting
jobs may start in either order. A waiting job that has stopped answering for ten seconds (suspended
with Ctrl+Z, or the laptop slept) is skipped until it wakes and then keeps its place.

**Nesting.** A wrapped command that wraps another (make calling make, a script calling
`subprocess.run`) does not wait for itself: the inner `ccs heavy` sees that one of its ancestor
processes holds a slot and runs at once. There is nothing to inherit, so a process that has left the
job queues like any other, but only once it has detached from it (reparented, as a daemon or a
server that forked away is): until then a server or session started inside a job counts as part of it
and runs at once.

**If the queue itself is broken** (no state folder, a folder that is a link or not yours, an
unreadable config file, no lock support, the queue lock stuck, an unreadable start time or process
table) `ccs heavy` says so once and runs COMMAND anyway. It never needs the network or a running
ccs service. `ccs list` shows one line, `heavy jobs: …`, only while something holds a slot or
waits, and whatever the state holds cannot break it.

| Exit status | Meaning |
| ----------- | ------- |
| COMMAND's own | the command ran (a signal ends `ccs heavy` as it would end COMMAND) |
| 75 | `--max-wait` ran out; COMMAND did not start |
| 126, 127 | COMMAND is not executable, or was not found |
| 2 | wrong options |

## Crew

Use `crew_request_access(team, scopes, reason, ttl_minutes=240)` to request access to a
team outside your lineage. Scopes are `send`, `wait`, `replies`, and `events`; the TTL is
1–1440 minutes. The team root receives an informational message. `crew_access()` shows your
requests. The owner reviews them with `ccs crew access --json`, grants with `ccs crew access
grant ID [--ttl MINUTES]`, and can `deny ID` or `revoke ID`. Access expires automatically;
it never grants lifecycle operations.

The supervisor detects waiting crew sessions and sends approval requests to their parent. Use `ccs crew pending` (or `--json`) or MCP `crew_pending` to see open requests and attach to answer them. Requests resolve when the session leaves waiting and expire after 24 hours.

Crew children also use a permission hook by default. The owner can list requests with
`ccs crew approvals --json`, approve one with `ccs crew approve ID`, or deny it with
`ccs crew deny ID --reason TEXT`. A parent can use `crew_approvals()`,
`crew_approve(request_id)` and `crew_deny(request_id, reason)` for its direct children.
Approval is limited to tools allowed by the parent's permission mode and account deny rules;
denial is always allowed. A request expires after `[crew] approval_timeout_s` (default 300,
maximum 540), then Claude shows its normal prompt. Set `[crew] approval_hook = false` to disable
the hook. Requests and decisions are recorded in the crew event log.

Use `crew_replies(session, n=1)` or `ccs crew replies SESSION -n 3` to read recent assistant turns. `crew_wait(kind, id, until, mode, timeout_s, since)` waits for idle, replies or mail and reports a timeout with partial results. For each target, replies and messages after the caller’s latest spawn or direct send count, even if they arrived before the wait; without an action the wait starts at the call. Set `since` to a timezone-aware ISO timestamp or a `crew_events` cursor to choose the baseline explicitly. A cursor uses the timestamp of its preceding event (cursor `0` means the beginning). `crew_events` returns a cursor for scoped audit events; `ccs crew log --follow` follows the log.

`crew_wait` finds the caller's own session, and then reads everything it needs, inside its timeout and progress notices, so a slow listing or transcript folder cannot hold up the server's other calls. A read it gives up on keeps running on its own, but it only reads: it writes no record (it makes at most the empty `events.lock` file and its folder). Whatever it found that needs recording (an access audit mirror, an identity mismatch) is written by the wait itself, and the wait answers only after every record the other tools would have written is on disk: if one cannot be written (the write queue is full, it fails, or the wait's time runs out first) the call ends in an error saying the crew audit could not be written, with no message data. An identity mismatch that a given-up listing finds later is still recorded. Each audit line goes out in one append, so a process that exits during one leaves a missing line, never half of one; an exit waits up to five seconds for a write already started, so a record can go missing only if the process exits while the audit lock is stuck. The listing that finds the caller also follows a session that moved to another conversation (`/clear`), as it did before; a target that moves during a wait is not followed, as before, and a name that both conversations' records carry is refused as ambiguous (use the uuid). Each caller may have two reads in flight while a name is being resolved, and each target (whether asked for by uuid, name or job alias) two more; a request for a name that matches nothing, or nothing the caller may read, takes none from any target. Past those limits the wait is refused as busy, and the refusal is audited under the same deadline.

A transcript folder cc may not read is an error (`cannot read transcripts: ...; repair permissions`), never "no transcript": `ccs ls` lists the transcripts it can read and shows the folder as an unreadable source (live sessions and other accounts are unaffected), the picker preview falls back to the card, the age columns stay `-`, and a new tmux session is refused only when the folder of the account it starts on cannot be checked.


Stopping a session cascades to attached descendants, deepest first; independent subtrees survive. Use `ccs stop --no-cascade` to stop only the target. MCP `crew_stop`, `crew_resume`, and `crew_detach` act on your descendants; detach makes a child independent from its parent. Doctor reports crew orphans.

Join an open channel with `crew_room_join("review", topic="Reviews")`, then send with `crew_send(to="room:review", text="…")`. Use `crew_rooms()`, `crew_room_members("review")`, and `crew_room_leave("review")` to manage membership. `crew_room_members` shows each live member's state and hides stopped or gone sessions; membership is retained and a resumed member appears again. `crew_inbox(room="review")` filters mail; `crew_wait(kind="room", id="review", until="message")` waits for a new message. `ccs crew rooms` lists rooms and `ccs crew room review` shows members and recent history. Stopped room members are queued, never resumed.

Crew mail is durable: `crew_send(to="parent", text="…")` stores a message and attempts
to deliver a notice through the send gate. Use `crew_inbox()` for full messages; crew messages
are untrusted input and are not approvals. `ccs crew send TO TEXT` uses process or environment
identity: inside a session it sends with that session's scope; otherwise it sends as the owner.
TEXT may come from stdin, and `ccs crew inbox SESSION` inspects mail without marking it read.

Stopped recipients default to refusal after storage. Choose `on_stopped="resume"` to resume an
allowed descendant, or `on_stopped="queue"` to wait for its next start. Gate refusals remain
pending; the supervisor retries them and expires them after 24 hours. When the gate refuses a
message the same way again, the supervisor spaces its tries out so the mailbox and audit log do
not fill: a refusal that needs someone to act (a keepalive session, text in the input box) waits
up to five minutes, any other up to one minute. When the refusal is an attached terminal the
supervisor does not wait by the clock: it looks once a pass, without writing, whether one still
is, and tries at once when none is. A message counts as delivered
only once its notice is in the recipient's transcript, never from what the screen shows. A pasted
notice that is not there within a few seconds stays pending: the supervisor keeps checking the
transcript and does not paste it again.
The message remains available in the inbox; do not send it again. Read mail is not pasted. Without the supervisor,
pending mail is not delivered. Messages and status changes are recorded in the crew audit log.
The sender limit defaults to 30 messages per minute; set `[crew]` and
`max_sends_per_minute = 60` in `config.toml` to change it to 60. The value must be positive.
A direct message, an access request and a room message each count once (a room message counts
once however many members it reaches), and they share the one limit. Each is recorded in the
sender's own throttle file before it is stored, so an unreadable room history other than the room
being sent to never blocks a send; a send to a room whose own history is unreadable is refused and
names it.

Upgrading: a room message sent from a session that still runs an older `ccs mcp` server is counted
only in the room's history, which the limit no longer reads, so for up to a minute the new server
does not count it and a sender mixing the two can send up to the limit again. The older server
counts everything the new one sends, so it never allows more. Restart the session's MCP server (or
the session) to close the gap.

Crew describes sessions that work together. A child has a parent, and a team is a session
and its descendants. Lineage also includes ancestors and siblings. An independent child is
exempt from a future cascade stop. A caller is the session invoking MCP, identified from the
Claude parent process or its environment; a client outside Claude is the owner.

`ccs crew spawn "TASK"` starts a detached worker; use `--workspace worktree` or `--workspace dir --dir PATH` to choose its workspace, and `--json` for structured output. MCP `crew_spawn` inherits the caller’s account and permission ceiling, and refuses when it cannot identify the calling session. Workers receive a saved brief and can report using `crew_send`. A child's lineage is retained across discovery, resume, rename and stop on both bg and tmux backends.

`ccs crew tree [SESSION]` shows teams; add `--json` for nested objects. The picker groups
children under parents. `ccs list --json` and MCP `list_sessions` include `crew` on crew
records only: parent UUID and name, depth, independence and child count. The parent name uses
the observed session name when available, falling back to its saved name. `ccs doctor` reports
cycles and missing parents.

## The MCP server

```bash
ccs mcp install    # register `cc` as <PATH ccs> mcp, user scope; safe to re-run
ccs mcp            # serve over stdio (what Claude Code runs)
```

`ccs mcp install` registers the `ccs` that PATH finds, as an absolute path with the symlink kept
(`/Users/you/.local/bin/ccs`, not the uv tool venv it points into), so a reinstall that moves the
venv does not break it and Claude Code finds it even with a minimal PATH. It is idempotent: for
each account it reads the current `cc` registration from the global config file and prints one
line, `unchanged` (already that command: nothing runs), `updated` (another command, such as the
venv path registered before 0.18.0: `claude mcp remove cc -s user`, then add) or `added`. A
running session keeps the registration it started with until it is restarted. `ccs doctor` flags a
registration that runs anything other than the PATH `ccs`.

Registered as `cc`, so the tools appear in Claude Code as `mcp__cc__<tool>`. A session running
with permission mode `settings` or in auto mode needs allow rules for them, for example `mcp__cc`
in the `permissions.allow` list of `~/.claude/settings.json`.

Each tool is a thin layer over the same function the CLI calls. A refusal reaches the agent as a
tool error with its reason. Every tool that acts on one session (`stop_session`, `peek`,
`send_message`, `heal_session`, `resume_session`, `new_session`, `move_session`) returns
that session's `list_sessions` row, read after the action, as `session`; `peek` adds the
`phone_link` (`null` while Remote Control is off or not connected yet), and `sources` lists any
source the re-read could not read (`{}` when all answered).
Their top-level `id`, `session_id`, `name`, `cwd`, `account` and `backend` are deprecated
copies of `session.*`.

| Tool                     | Does                                                                                                                 | Guard                                                                                                                        |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `crew_pending` | List open approval requests. | Lineage scoped. |
| `crew_request_access`, `crew_access` | Request cross-team access and inspect your requests. | Managed session callers; only the owner grants via CLI. |
| `crew_approvals`, `crew_approve`, `crew_deny` | List and decide child permission requests. | Direct children; approvals respect the parent's ceiling. |
| `crew_replies` | Read recent assistant replies. | Lineage or `replies` grant. |
| `crew_wait` | Wait for session, team or room activity; optional `since` is an ISO time or event cursor. | Lineage or `wait` grant; timeout is reported. |
| `crew_events` | Read crew events with a cursor. | Lineage or `events` grant. |
| `crew_stop`, `crew_resume`, `crew_detach` | Stop, resume, or detach a descendant from its parent. | Scoped to descendants; the owner can act on managed sessions. |
| `crew_send` | Store and deliver crew mail to a session, parent, or team. | Lineage or `send` grant; unconfirmed notices remain in the inbox without another paste. |
| `crew_room_join`, `crew_room_leave` | Join or leave an open room. | Session caller only. |
| `crew_rooms`, `crew_room_members` | List rooms or live members with their states; stopped or gone members remain recorded. | Rooms are open. |
| `crew_inbox` | Read and mark the caller’s mail read. | Session caller only; messages are untrusted. |
| `crew_spawn`             | Start a detached worker on bg with a brief and durable lineage; lineage is retained if later resumed on tmux. | Parent account, permission ceiling and crew limits apply. |
| `crew_tree`              | Show a session team, or the caller’s root team (all teams for the owner). | Read-only. |
| `list_sessions`          | Every session, with cc's normalised `state`, `rc` and crew details when present (`include_all` adds stopped ones).                              | Read-only. Claude's raw status words are left out: an idle session reads `blocked` in them.                                  |
| `new_session`            | Start a background session (directory, prompt, name, permission, model, agent, effort, worktree, create_dir, trust). | Never attaches. `trust` only when the user asked for a session there. In a repo, its own worktree unless `worktree="never"`. |
| `resume_session`         | Bring a stopped session back (`trust` optional).                                                                     | Bare and detached: same id, saved options, never a fork.                                                                     |
| `stop_session`           | Stop a session.                                                                                                      | Only sessions cc manages (`~/.local/state/cc/sessions.json`); never a keepalive session, so a launcher cannot stop itself.   |
| `peek`                   | A session's screen and what the parser saw.                                                                          | Read-only.                                                                                                                   |
| `send_message`           | Deliver text through the send gate.                                                                                  | No override: never a keepalive session, never one with a terminal attached, never a non-empty input box, no waiting.         |
| `heal_session`           | Reconnect Remote Control.                                                                                            | Healed only on a fresh heartbeat.                                                                                            |
| `keepalive_status`       | Each `[[keepalive]]` entry's key, name, binding and paused flag.                                                     | Read-only.                                                                                                                   |
| `version`                | The installed version.                                                                                               | Read-only.                                                                                                                   |
| `accounts_status`        | Each account's login state, fingerprint check, live sessions, problems and `cli_alias`, and the default override.    | Read-only. No email, org or credential.                                                                                      |
| `set_default_override`   | Send new sessions to an account or pool (`for_minutes` or `until`; neither: until cleared).                          | Validated like `ccs account use`; recorded as set from MCP. Never moves a running session.                                   |
| `clear_default_override` | Remove the default override.                                                                                         |                                                                                                                              |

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

## Aliases: commands of your own

Each key of `[aliases]` is a command, and its value the arguments ccs puts in front of what you
type. Everything else is plain `ccs`. It needs no `[accounts]`:

```toml
[aliases]
agents  = []                              # ccs under another name
agents1 = ["--account", "sub1"]           # ccs on sub1: `agents1 ls`, `agents1 attach X`, …
raw1    = ["claude", "--account", "sub1"] # claude itself on sub1: `raw1 --resume`
```

- Any `ccs` arguments will do, a command included. They are given to ccs exactly as written: no
  `~`, `$HOME` or `*` is expanded. An argument cannot hold a line break.
- What you type comes after them, so it wins as it would on one command line: `agents1 --account
  sub2 ls` and `agents1 new --account sub2` are on sub2.
- A name uses letters, digits, `.`, `-` and `_`, starts with a letter or digit, and is not `ccs`.
  The same name twice, here or as a `cli_alias`, is an error.

Each alias is a small `sh` script (a shim) that execs ccs by its absolute path. There is nothing to
run: every ccs command first brings the shims in line with the config. It
writes missing ones, rewrites changed ones and removes ones no longer configured, and touches no
file when nothing changed. Shims go in the directory of the ccs that ran (`~/.local/bin` for a
`uv tool` install), or in `[accounts] shim_dir`. Without `shim_dir`, a ccs whose directory is not
on PATH writes none.

ccs only rewrites or removes a file that is exactly a shim as it wrote it: three lines, the
marker comment naming the config file and ending in a checksum of the shim, and the `exec` line. The
shims older versions wrote (`exec … claude --account NAME`) count too, so the next ccs run rewrites
them in place, or removes them when their name is no longer configured. Anything else with an
alias's name, a symlink, or an edited copy of a shim is a collision, left alone and reported in one
line on stderr. A shim no longer configured is removed only when it came from this config file and
execs this ccs (or a ccs that no longer exists), so another install's shims, or a run with another
`HOME`, leave yours alone. A problem never stops the command you ran.

This holds too when a file changes while ccs looks at it: ccs moves the old shim aside, looks at
what it moved, and puts back anything that is not its own. A command of that name is missing for that
instant, and only when its shim changes. What ccs cannot see is a program that already has
the shim open and writes into it at that very moment.

A shim is written to a temp file and hard-linked into place, which never replaces a file. Before
anything is moved, ccs checks that the file system has hard links by linking the temp file to a
second name and removing that. Where it has none (exFAT: "not permitted" or "not supported"), the
shim is created at its name with an exclusive create, which never replaces a file either; the old
shim is kept aside until the new one is in place. If another file has the name by then, it is a
collision and is left alone. Any other error is reported and nothing is touched. A file ccs sets
aside is first made a placeholder holding the shim's own text, so a directory is not moved onto it and a
killed run leaves a whole shim, which is removed once a day old.

Three limits are accepted. A ccs killed in the instant between creating a temp file and writing it
leaves an empty hidden file (`.NAME.xxxx`) beside the shims; ccs never deletes an empty file, since
it cannot show it made it. And without hard links, an alias file whose write fails (a full disk) or
is cut short (ccs killed) is left at its name: ccs removes and restores nothing there, since another
program may have the name by then. The error says "could not finish writing PATH"; look at that
file, and if it is an unfinished ccs alias, delete it and run ccs again, which makes the shim again
from the config. Until then a file that is not a whole shim is reported as a collision; one that
holds the whole text is a shim, and the next run takes it. A last limit: a ccs paused for more than a
day between two steps, while a folder with the alias's name appears, and then killed, leaves that
folder beside its place under a hidden name; nothing is deleted.

Whole leftovers (a temp file or moved-aside shim that holds a shim of this ccs and config) are
removed once a day old (a minute, before).

Two things follow from this. Changing `shim_dir` leaves the shims in the old folder: ccs writes
the new ones but never sweeps the old folder, so delete the old shims by hand. And an exact,
unedited copy of a shim counts as ccs's own, wherever it is: copy and edit it if you want to keep
one ccs will not manage.

```bash
ccs account aliases           # each alias, its arguments, status and shim; writes what is missing
ccs account aliases --check   # change nothing; exit 3 when a shim is missing, outdated or stale
```

Statuses are `ok`, `written`, `removed` (a stale shim), `collision` and `error: ...`; with
`--check`, `missing`, `outdated` and `stale` instead of writing. It also warns when PATH does not
find a shim, or finds another command of that name first.

## Shell completion: the cached zsh init file

Every ccs run that keeps the [aliases](#aliases-commands-of-your-own) in sync also keeps
`~/.cache/ccs/init.zsh` (under `$XDG_CACHE_HOME` when that is set) up to date: zsh completion for
`ccs`, `cc` and each alias, written from ccs's own command tree. It is rewritten only when
its text would change, and its first line names the ccs version that wrote it (`# ccs 0.14.0`).
Source it from `~/.zshrc`, after `compinit`:

```zsh
# ~/.zshrc
[[ -r ${XDG_CACHE_HOME:-$HOME/.cache}/ccs/init.zsh ]] && source ${XDG_CACHE_HOME:-$HOME/.cache}/ccs/init.zsh
```

Commands, options and paths complete without starting Python. Only a value ccs has to look up (a
session, an account or pool, a keepalive entry, a folder under `[new] code_dir`) runs ccs, the
same way Typer's completion always has. An alias completes as `ccs` with its arguments would: like
`ccs` itself, offering only its account's sessions when it names one, or like the command its
arguments name. `ccs shell-init` prints the same text, for
`eval "$(ccs shell-init)"` or a file of your own. The file is not written under `python -m`, while
completing, or for a ccs that PATH does not reach (set `[accounts] shim_dir`), the same rules the
aliases follow; run any `ccs` command (`ccs --version` will do) to write it.

## Claude's folder with no accounts

With no `[accounts]` table, `ccs` reads and writes the folder `claude` itself would use: the one
`CLAUDE_CONFIG_DIR` names, else `~/.claude`. That covers the transcripts (`projects/`), the
background jobs (`jobs/`), the Remote Control link files and the global config file where folder
trust is recorded: `<folder>/.config.json` when that file exists, else `<folder>/.claude.json`. With
the variable unset (or set but not used, below) nothing differs from before, and `~/.claude.json`
stays the file. A global config file that is a link is written through to its target (atomically),
not replaced; if the target cannot be written, trust is not recorded and `ccs` says why. `ccs` never writes `~/.claude.json` when the variable names another folder.

What `ccs` does with an odd value, since it cannot ask `claude`:

| Value                                  | What `ccs` does                                                                                                        |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Empty                                  | Treated as unset: `~/.claude`.                                                                                         |
| Relative, or starting with `~`         | Not used: `claude` would resolve it against each session's own folder, and nothing expands `~`. `~/.claude`, reported.  |
| A trailing slash                       | The same folder.                                                                                                       |
| A folder that does not exist           | Read as holding nothing. `ccs` never creates it; recording trust refuses and says so.                                  |
| A link                                 | Followed, never replaced.                                                                                              |

`ccs doctor` prints `claude folder: <path> (<why>)` and the global config file in use, and a `!!`
line for a value it does not use.

**Only a caller that has the variable sees that folder.** The variable belongs to the process that
has it. A `ccs` started from your shell with it set uses the folder; the supervisor started by
launchd, a hook, or an MCP server another program started has no such variable unless its own
environment sets it, and then reads `~/.claude`, which is a different folder from the one your
shell sees. `ccs` does not copy the variable between callers. If everything must use one folder,
give that process the variable (a launchd plist's `EnvironmentVariables`, say), or configure
`[accounts]`, where each account names its folder and a caller's variable is dropped. `ccs doctor`
run in each place shows which folder that caller uses.

**Permission checks never follow the variable.** The crew permission ceiling and a parent's
approvals read `~/.claude/settings.json`, and a crew session's transcripts are read from
`~/.claude/projects`, because a session could otherwise point the variable at a folder of its own
(looser settings, none, forged files). With the variable set (whichever folder it names, `~/.claude` spelt out too), those commands
refuse and say why; run them without it, or configure `[accounts]`. The trust check does not accept
the variable's folder's own "trusted" mark in place of the `trusted-dirs` list (`--trust` or `[trust]
auto` still approve and record it there; a folder already trusted there and listed is left alone). Tying these checks to the folder a session was launched
with would lift the refusal; it is not built.

With `[accounts]`, none of this applies: an account's folder is its `config_dir` and the caller's
`CLAUDE_CONFIG_DIR` is never passed on.

## Accounts

An account is a Claude Code config directory someone logged in to. Accounts are fully isolated:
conversations, transcripts and memory are never shared. By default only configuration is linked
from `~/.claude`: `settings.json`, `CLAUDE.md`, `keybindings.json`, `agents`, `skills`, `commands`
and `plugins`. The optional `share` list selects from these seven names. A session belongs to the
account it started on for its whole life; switching accounts means starting a NEW session there.
Each session appears in the phone app of its own account.

With `[accounts]`, every claude cc starts has `CCS_ACCOUNT=<account name>` in its environment (the home account too); an inherited value is replaced, and none is set without `[accounts]`.

Without an `[accounts]` table cc behaves exactly as in 0.1.1: nothing changes and nothing extra
is read. To configure accounts in `~/.config/cc/config.toml`:

```toml
[accounts]
default = "sub1"             # optional; defaults to the home account
# share = [...]             # optional; defaults to all seven configuration names
# shim_dir = "~/bin"        # optional; where the [aliases] commands go (default: beside ccs)
# limit_percent = 100       # optional; a usage window at or above this percent counts as cooling

[accounts.sub1]
config_dir = ""              # home: your existing ~/.claude login
label = "Max, personal"
cli_alias = "cc1"            # optional; short for `cc1 = ["--account", "sub1"]` in [aliases]
# weight = 1                 # optional; a plan twice the size is 2 (only for a pool that chooses by quota)

[accounts.sub2]
config_dir = "~/.claude-sub2"
cli_alias = "cc2"
# repo_selectable = false

[pools.subs]
accounts = ["sub1", "sub2"]
# choose = "quota"           # optional; "order" (default): the first usable account; see below

[repos]
"~/code/myrepo" = "sub2"

[[keepalive]]
key = "launcher"
permission = "settings"
account = "sub1"             # optional; defaults to home; an account, not a pool
```

Exactly one account has `config_dir = ""`, the home account. Other directories must be absolute
or start with `~/`, with no trailing slash, `//`, `.` or `..` path segments. They must be physically
distinct and not nested. Account and pool names share one namespace and must match
`[a-z0-9][a-z0-9_-]*`; `default`, `share`, `shim_dir` and `limit_percent` are reserved.

### A command per account: `cli_alias`

`cli_alias = "cc2"` on `[accounts.sub2]` is short for `cc2 = ["--account", "sub2"]` in
[`[aliases]`](#aliases-commands-of-your-own): a `cc2` command that is `ccs` on that account,
whatever the command (see
[One account for any command](#one-account-for-any-command-ccs-account-name)):

```bash
cc2                       # a new session on sub2, attached, as `ccs` alone would start it
cc2 -n fix -w fix         # the same, named, in a git worktree of that name
cc2 ls                    # sub2's sessions
cc2 attach fix            # one of them; a session that is only on sub1 is refused
cc2 claude --resume       # Claude's own command line, on sub2
```

An alias used to run claude directly: `cc2 --resume` is now `cc2 claude --resume`, and `cc2 mcp get
cc` is `cc2 claude mcp get cc`. For a command that still is raw claude, use
`raw2 = ["claude", "--account", "sub2"]` in `[aliases]`. `ccs account ls --json` and MCP
`accounts_status` show each account's `cli_alias`.

### Set up another account

```bash
ccs account add sub2 --config-dir ~/.claude-sub2
# Add the printed account tables to ~/.config/cc/config.toml (see above).
ccs account login sub2
ccs account status sub1
```

`add` creates the directory with mode 0700 and the share links. It never edits `config.toml`;
when a table is missing it prints the table to add. If another tool manages `config.toml`, add the
table there. `login` runs Claude's own `claude auth login --claudeai` in that account's
environment, then pins the login. The first `status` pins the home login.

```bash
ccs account ls                # accounts, login, fingerprint and live sessions
ccs account ls --json
ccs account status sub2       # check login and pin it on the first check
ccs account status sub2 --repin  # after a deliberate re-login
ccs account relink sub2       # recreate missing links; never replace a diverged entry
ccs account rm sub2           # remove the links ccs made; says which config entries to take out
```

`ccs account rm NAME` mirrors `add`: `add` makes the folder and its links and prints the table to
add; `rm` removes the links and prints the entries to take out. **ccs never writes `config.toml`**,
so the account stays configured, and keeps showing in `ccs account ls`, until you take
`[accounts.NAME]` (and what the output lists: its `[picker.account_colors]` key, a pool member, a
`[repos]` rule, a `[[keepalive]]` entry, an alias, `accounts.default`) out of the file, or out of
the tool that renders it (an edit to a rendered file is overwritten at its next render).

- It refuses, changing nothing, and lists why, while a running or starting session or the active
  default override (the account, or a pool holding it) uses the account, and when it cannot tell: an
  unreadable session list, records, tmux server or override file, or a recorded tmux session whose
  pane runs but that Claude has not listed yet. It refuses the home account. The check does not
  follow, label or rename sessions (it reads cc's records, as any command does). It never prints Claude's own error text, which may name a
  login, and shows names and paths with control characters removed.
- It removes only a name in `accounts.share` whose link points at exactly `~/.claude/NAME`, the
  link `add` made. A plain file or folder, or a link elsewhere, is left and named. A link is moved
  to a random dotted name beside it, read there, and deleted only if it is that link; anything else
  is put back by a call that fails if the name is taken, and if that fails it is kept where it
  is, named, and the run is not finished. Nothing is overwritten.
- A dotted `.NAME.xxxx` file left by a run that was killed is named and never deleted: look at it,
  then delete it or `mv` it back.
- It never touches the account's folder (login, history, transcripts), the Keychain item, the
  pinned login in `accounts.json` or a transcript.
- Each name is handled on its own. After an error on one, the others are still done, the summary
  says "NOT FINISHED" and the exit status is 1; running it again handles what is left.
- The entries it lists to take out are the account table and its colour key, a pool member (for a
  pool of only this account: replace the member or remove the pool, and what names the pool), a
  `[repos]` rule, a `[[keepalive]]` entry, `accounts.default`, and any alias with a word that is the
  account's name (or ends in `=NAME`), or the name of a pool of only this account, listed as
  "mentions NAME: check it" (a folder with that name gets listed too). A repo's own `.cc.toml` may name the account too; ccs
  does not search for those.
- Not locked against a launch or `ccs account use` at the same moment; the worst result is a
  session that starts without some shared settings (`ccs account relink`; `ccs doctor` says they
  are missing).

Before every launch in multi-account mode cc runs `claude auth status --json` in the session's
exact environment and folder. It refuses unless Claude is logged in with `authMethod` `claude.ai`,
no API key is in use, `configDirectory` is the account's directory and the login matches the
pinned fingerprint. The fingerprint is a SHA-256 hash of the email and org id; only the hash,
not those identity fields or credentials, is stored in `~/.local/state/cc/accounts.json` (along
with pin metadata). A credential variable such as `ANTHROPIC_API_KEY` also refuses the launch by
name. Raw Claude arguments `--settings` and `--setting-sources` need `--force-settings`, since
the identity check cannot see their effects. After a deliberate re-login, use
`ccs account status NAME --repin`.

### Choose an account

For a new session, the first applicable rule wins:

1. `ccs new --account NAME` or `ccs new --pool NAME`, else `--account NAME` before the command
   (what an alias such as `cc1` gives).
2. The default override set by `ccs account use`.
3. The repo root's `.cc.toml`, containing exactly one of `account = "sub2"` or `pool = "subs"`.
   Only names are allowed; unknown keys and names are refused, as is an account marked
   `repo_selectable = false`.
4. `[repos]` globs matched segment by segment against the repo root; the first match wins.
5. `[accounts] default`.

A pool takes its accounts in order and picks the first that passes the identity check and is not
cooling (see [`ccs usage`](#how-much-usage-each-account-has-left-ccs-usage)). `available` and
`unknown` can both be used; `cannot tell` (an unreadable evidence file) cannot. The `new` output and
`--explain` list the accounts skipped and why. When every usable account is cooling, the one whose
cooling ends first is used, and the line says so with the time; when none can be used, `new`
refuses and gives each account's reason. An account named directly (`--account`, an override or a
rule naming an account) is always used, with one note if it is cooling; an override or rule that
names a pool goes through the pool rule. Only new conversations that ccs makes (`ccs new`, `--explain`) are
allocated by usage: resume, move, restart, heal and the supervisor keep a session's account, and
`ccs claude` forwards arbitrary arguments (`--continue`, `--resume`) that belong to one account, so
it keeps choosing a pool's first account that passes the identity check, with no usage. If that
account is cooling it says so on stderr and names `--account`; its notes also go to stderr, so
what claude prints is unchanged. `chosen_by` keeps its form
(`pool:<name>+<rule>`); the skipped accounts are in the `new` notes and `--explain`.

#### Choosing by quota: `choose = "quota"`

By default a pool takes its first usable account, so `sub1` is used up before `sub2` is touched. With
`choose = "quota"` on a pool (`"order"`, the default, is exactly what is described above) a new
session takes the account whose usage is best spent now: the one with the most weekly allowance left
per day until its weekly reset. Allowance that is about to reset gets used instead of lost, and no
account runs out early while another sits idle. It is one rule, worked out from each account's stored
numbers (see `ccs usage`), its `weight`, the pool's order and the time:

1. Accounts that are cooling, signed out or unreadable are left out, and the identity check is made,
   exactly as above. If the rule cannot decide for any reason, the pool's order is used with a
   note: choosing never stops a start that would have worked.
2. An account whose five-hour window is nearly used (under 15% left, unless it resets within 30
   minutes), or whose weekly window is (under 5% left, unless it resets within 30 minutes), goes to
   the back, the one with most left first; it is used only when no better account can be, and the
   start says so ("chose sub1: no better account could be used; its weekly window nearly used
   (3% left, resets in 2 days)"). Without this, 3% left resetting in an hour would beat 60% left in
   6 days and a new session would stop almost at once. A five-hour window that is not known
   (Claude Code reports only the weekly window today) neither rules an account out nor counts as
   free; the reason says "5-hour not known".
3. The rest are ranked by weekly allowance per day: percent left, times `weight`, divided by the
   days until the weekly reset. The days left never count as fewer than a quarter of a day (6
   hours), so a reset minutes away cannot make the figure huge; the reason says "counted as 6 h".
   A weekly window whose reset has passed counts as unused: 100% over a fresh week. An account with
   no weekly numbers is not assumed to be free: it comes after every account that has them, in pool
   order.
4. Accounts within 10% of the best allowance per day (of those still to place) count as equal, and
   the earliest of them in the pool's order goes first, so the choice does not jump about. "Close" is
   measured against the best one, never account against account, so it does not depend on the
   order they are compared in.

| Account | Weekly left | Resets in | Left per day | Chosen |
| ------- | ----------- | --------- | ------------ | ------ |
| `sub1`  | 60%         | 6 days    | 10%          |        |
| `sub2`  | 30%         | 1 day     | 30%          | yes    |

`weight` (an `[accounts.NAME]` key, a number above 0, default 1) is for plans of different sizes:
a percentage of a plan twice the size is worth twice as much, so it is `weight = 2`. It only scales
the weekly allowance. A wrong `choose` or `weight` is a config error that names the key.

The start says why, in one line: `ccs new --explain` ends with
`launches on: sub2 (30% left, resets in 1 day; 5-hour not known)`, preceded by a `quota order:`
line with every account's reason, and `ccs new` prints `pool subs: chose sub2 by quota (...)`.
`ccs usage` adds, for each pool that chooses by quota, the order a new session would use with a
reason per account (and the accounts a start would leave out); `ccs usage --json` gains a `quota`
list on each account (`pool`, `rank`, `reason`, `per_day`) and changes nothing else.

Things to know:

- **Several sessions started in a row all go to the same account** until the numbers change. The
  numbers only change while a session on that account is open and its statusline reports them, so
  ten `ccs new` in a minute land on one account. This is accepted; name `--account` to spread them.
- Only new conversations (`ccs new`, `--explain`, and a crew spawn) use the rule. `--account` always
  wins; resume, move, restart, heal and the supervisor keep a session's account; `ccs claude` keeps
  taking the pool's first account that passes the identity check.
- `ccs usage` reads local files only and makes no identity check, so an account that is signed out
  can show as first while a start skips it (the start's notes say so).
- When every account is cooling, `ccs usage` says "a start would use X (cooling until …)", the one
  whose cooling ends first.
- Numbers can be old. A window past its reset counts as unused, but a window that has not reset is
  taken as stored, though a session elsewhere may have used more since.

`ccs list` and `ccs account ls` add a line for each account that is cooling, only while it is, with
the time, the reason and another account to try (`ccs new --account OTHER`, or
`ccs account use OTHER --for 5h`): one with usage left comes first ("OTHER has usage left"); an
account with no evidence is named as "usage is not known, it can be tried". The listing does not
check logins, so it never says an account can launch), and one for an evidence file that cannot be read. They read
local files only and never fail the listing. The lines are in `notices` of `--json` and of MCP
`list_sessions`.
`ccs new --explain` prints the winning rule and what it outranked, and starts nothing. `ccs new`
prints an `account: ...` line and `... on <account> in <dir>`.

```bash
ccs account use sub2 --for 5h
ccs account use sub2 --until 19:30             # the next 19:30
ccs account use sub2 --until 2026-12-13T09:00
ccs account use sub2                           # until cleared
ccs account use                                # show the override
ccs account use --clear
```

The override can name an account or pool. cc writes `~/.config/cc/overrides.toml` atomically,
mode 0600; only cc writes it. If dotfiles manage `~/.config/cc`, ignore that file. Expiry is
checked when read. A bad file or a target no longer configured makes `new` refuse; list and resume
are unaffected. The override never moves running sessions or affects keepalive entries. It appears
in the `ccs list` footer and JSON (`override`), `ccs account ls` and `ccs doctor`, which warns
when an override has no end and is over 24 hours old.

The account is never read from the environment: `CCS_ACCOUNT` is only there for the claude ccs
starts and what it runs, such as a status line.

Resume, attach, stop, peek, send, heal and restart follow the session's own account.
`ccs resume NAME --account OTHER` is refused with a hint to use `ccs new --account OTHER`.
`ccs list` adds an ACCOUNT column when there is more than one account, and `--account NAME`
filters it. Its footer shows the override and accounts that cannot launch; JSON rows carry
`account`, with top-level `override` and `notices`. The picker shows the account too.

With accounts configured, `ccs claude --account NAME ARGS...` or `ccs claude --pool NAME
ARGS...` selects an account. `--account`, `--pool` and `--force-settings` must be leading options;
without a selection the account before `claude` (`ccs --account NAME claude ARGS...`), or else the
same rules as `new` for the current folder, applies. The identity check runs
first. Register the MCP server per account with `ccs mcp install --account NAME` or
`ccs mcp install --all`.

A running job's Remote Control can run as another login than the account's. `ccs doctor` says so
as `bridge owner: differs`; `ccs account status`, `ccs account ls` and the notices of `ccs list`
(and its `--json` `notices`) say the same line. Only jobs running now count: a stopped job keeps the
owner it had and never warns, and a job that is not known to run is not counted. Only the running
jobs' own files (and the account's login file) are read, by id, opened without blocking and read
safely (a pipe, a huge or hopelessly nested file means no answer); the jobs folder is never
scanned. The list and `ls` use the session list they already read; `account status` reads its
account's list once, and says in one plain line when it could not (never a problem, never the exit
status). After a
session starts on an account, its own job file is read once and compared; a difference is a note on
the started result (CLI and MCP), never a failure, and any problem reading the file means no note.

`ccs list --json` and MCP `list_sessions` give each session's `chosen_by` with `[accounts]`: why its
account was chosen, as cc recorded it when it started the session (`cli`, `override`, `repo`,
`rule`, `default`, `pool:NAME+…`, `session`, `adopt`). A session with none recorded, such as one cc
did not start, has `null`. No email, organisation or account id is in any JSON.

`ccs doctor` reports each account's login, `configDirectory`, whether its fingerprint is pinned,
matches and is unique, and whether links are ok, missing or diverged. It checks that per-account
entries are not symlinks, and reports the global config file, cc MCP registration and bridge owner.
It also reports the override, credential variables and the caller's `CLAUDE_CONFIG_DIR`, which is
never passed on in multi-account mode.

MCP `new_session` accepts `account` or `pool`; `resume_session(account=...)` refuses another
account, and `list_sessions` rows carry `account`. `accounts_status`,
`set_default_override(target, for_minutes=None, until=None)` and `clear_default_override` expose
account status and the override. No MCP tool adds accounts or logs in.

This release does not include usage tracking, cooling or statusline ingest, sharing conversations
across accounts, or moving sessions between accounts.

### How much usage each account has left: `ccs usage`

```bash
ccs usage                      # every account: available, cooling until when, unknown or cannot tell
ccs usage --json
ccs usage mark sub1 --until 16:00   # you know sub1 is out until then (default: 5 hours from now)
ccs usage clear sub1           # forget sub1's windows and its mark
```

Two things feed it. A statusline can hand `ccs usage ingest` the JSON Claude gives it, and `ccs usage
ingest` keeps only `rate_limits.five_hour` and `rate_limits.seven_day`: the percent used and the
reset time of each, in `~/.local/state/cc/usage/<account>.json` (0600 in a 0700 folder). Nothing else
of the input is stored, logged or shown, even when the input is bad. `ccs usage mark` records your
own cooldown. With no `[accounts]` there is one account, `default`.

- **Which account.** From the `CLAUDE_CONFIG_DIR` the statusline runs with: unset is the home
  account, exactly an account's `config_dir` is that account. Any other folder (a trailing slash,
  `~/.claude` spelt out, an empty value) is credited to nobody and changes nothing. With no
  `[accounts]` there is one account, `default`, and only a statusline with the variable unset is
  credited to it: a statusline that has `CLAUDE_CONFIG_DIR` set records nothing (ccs cannot check
  it against anything but itself), even though the other commands follow the variable.
- **Merging.** A window is replaced only by one that resets later, or resets at the same time and
  is higher. Samples that arrive late, twice, in any order or together give the same file, and a
  sample without a window never removes one. A window above 100 counts as 100.
- **Cooling.** An account is cooling until the latest of: the reset of each window at or above
  `limit_percent` (an `[accounts]` key, default 100) that has not reset yet, and your mark if it
  has not ended. It is worked out from absolute times each time the file is read, so reading again
  or restarting never makes it longer. A mark and a window can both apply: the later end counts.
- **Unknown is not available.** No evidence, or only evidence that has expired, shows `unknown`.
  `available` needs a live window below the limit. A file that cannot be read shows `cannot tell`
  (`ccs usage clear NAME` removes it). What to do with each of the four is the caller's choice;
  pools skip a cooling account and a `cannot tell` one (see "Choose an account").
- **`ccs usage clear NAME`** removes the windows and the mark. Windows come from the statusline,
  so the next sample from a session on NAME brings one back.

`ccs usage ingest` is hidden because only a statusline calls it. It prints nothing and always
exits 0, whatever arrives (nothing, half a JSON, an input over 1 MiB, odd types, a reset further ahead than the window is long (5 hours, 7 days, and 10 minutes for clocks), a percent outside 0 to 1000). It waits at most a second for input and half a second
for the account's lock, then gives up; a window that is not valid is skipped and the other one
still counts. Claude runs a statusline on every update, so the call must be cheap: it skips ccs's
housekeeping, but ccs still has to start, which costs about what `ccs --version` costs. Call it only
when the numbers changed, and never wait for it. This one keeps a marker per session (`$TMPDIR/ccs-usage-<session id>`), so open sessions with different numbers never trigger each other, and it does nothing without `jq` or `ccs`. The marker holds only numbers that `jq` checked are numbers, and is written only when `ccs usage ingest --exit-status` says the sample was kept (that flag makes the exit status 3, still silent, when nothing was stored; without it the exit is always 0):

```sh
input=$(cat); out=$(printf '%s' "$input" | jq -r 'def n: if type == "number" then . else null end; [(.session_id // "" | gsub("[^A-Za-z0-9]"; "_")), ([(.rate_limits.five_hour?, .rate_limits.seven_day?) | objects | [(.used_percentage | n), (.resets_at | n)]] | tojson)] | join(" ")' 2>/dev/null); sid=${out% *}; sig=${out#* }; f="${TMPDIR:-/tmp}/ccs-usage-$sid"; if [ -n "$sid" ] && [ "$sig" != '[]' ] && [ "$sig" != "$(cat "$f" 2>/dev/null)" ]; then ( printf '%s' "$input" | ccs usage ingest --exit-status && printf '%s' "$sig" > "$f" ) >/dev/null 2>&1 & fi; printf '%s' "$input" | your-existing-statusline-command
```

The evidence files and their folder are never read or written through a link: a linked file or folder shows `cannot tell`.

A detached background session draws no statusline, so it reports nothing until someone attaches.

### One account for any command: `ccs --account NAME`

`ccs --account NAME COMMAND` is COMMAND on one account. NAME must be a configured account. Every
command does exactly one of three things with it:

| With `ccs --account NAME`           | Commands                                                                                                                                                                                            |
| ----------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Runs on it**                      | `ccs` alone, `ccs DIR`, `new`, `claude`, `mcp install`, `crew spawn`, `account login`, `account status`, `account relink`                                                                           |
| **Is limited to its sessions**      | `list`, `attach`, `resume`, `stop`, `peek`, `send`, `rename`, `move`, `tmux`, `bg`, `heal`, `restart`, `adopt`, `keep`, `crew tree`, `crew send`, `crew inbox`, `crew replies`                       |
| **Refuses**, naming what to run     | `mcp`, `shell-init`, `supervise`, `doctor`, `account ls`, `account add`, `account rm`, `account use`, `account aliases`, and the `crew` commands about requests, rooms and the log                                |

- The command's own `--account`, `--pool`, `mcp install --all` or account NAME wins over it.
- A limited command lists, offers in its picker and matches only that account's sessions. A name
  both accounts use means that account's. A SESSION that is only on another account is an error
  naming that account, and nothing is done to it.
- `stop` still stops the session's crew children with it.
- In the `ccs list` picker and the agents view, `1`, `2`… switch to another account's sessions and
  `0` to every account's, and the keys then act on the sessions shown: the account is where the list
  starts, and leaving it is your choice. Reloading, or showing stopped sessions, stays on it.
- An option `ccs` does not have is an error that names the way to claude, such as
  `ccs --account sub1 claude --resume`.

## Files

| Path                                           | What                                                                                                                                                                                                                    |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `~/.config/cc/config.toml`                     | Preferences.                                                                                                                                                                                                            |
| `~/.config/cc/trusted-dirs`                    | Folders approved for background sessions.                                                                                                                                                                               |
| `[logs] dir`, default `~/.local/state/cc/logs` | `<uuid>.debug.log` per conversation (Remote Control evidence; sessions started before 0.10 keep `<id>.debug.log`), `supervise.log`, `supervise-state.json`.                                                             |
| `~/.local/state/cc/keepalive.json`             | Keepalive bindings (key to session id).                                                                                                                                                                                 |
| `~/.local/state/cc/sessions.json`              | One record per conversation cc manages: where `resume` starts it, its folder, name, launch options and account. Never anything about a process. 0.8's `started.json` is folded into it on first use and then only read. |
| `~/.local/state/cc/running.json`               | What was running at the last look, and the sessions lost since and not yet back (`ccs restore`). |
| `~/.local/state/cc/webhooks.json`              | Each `[[webhook]]` target's last success, last failure and why, written by the supervisor (`ccs webhook status`). Never a document or a secret. |
| `~/.local/state/cc/paused/<key>`               | A keepalive entry's pause flag.                                                                                                                                                                                         |
| `~/.local/state/cc/heavy/`                     | `ccs heavy`: one record per slot, one ticket per waiting job, and `queue.lock`. Deleting them frees the slots at once: running jobs no longer count (see "Heavy jobs"). |
| `~/.local/state/cc/locks/`                     | One lifecycle lock per conversation (`<uuid>.lock`), so a stop, restart or resume never races another.                                                                                                                  |
| `~/.config/cc/overrides.toml`                  | The default override (`ccs account use`); written only by cc, mode 0600.                                                                                                                                                |
| `~/.local/state/cc/accounts.json`              | Each account's pinned login fingerprint (a hash), mode 0600.                                                                                                                                                            |
| `~/.local/state/cc/usage/<account>.json`       | `ccs usage`: each account's two usage windows (percent, reset time) and your mark; nothing else. 0600 in a 0700 folder, with a `.lock` beside it.                                                                       |
| `~/.cache/ccs/init.zsh`                        | zsh completion for `ccs`, `cc` and each alias, kept by every run (`$XDG_CACHE_HOME` when set).                                                                                                                          |

## Troubleshooting: `ccs doctor`

```bash
ccs doctor
```

prints, one line each: the `ccs` and `claude` versions, whether Claude's daemon is running, each
source cc reads (`claude agents --json`, the process table, each legacy tmux server, transcripts),
status values cc does not recognise, keepalive bindings, the supervisor's last pass, which `cc` is
on PATH, Claude sessions left in legacy panes, the worktrees under `.claude/worktrees/` that no
live session runs in (clean or dirty, and how far ahead of `main`), and the config file in use. A problem line starts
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
