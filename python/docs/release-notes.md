# Release notes

The plain-language version. The [CHANGELOG](https://github.com/Richard-Lynch/agent-sessions/blob/main/python/CHANGELOG.md)
has every detail and is what each GitHub release is built from.

## 0.38.0 (2026-12-16)

**`cc1` is now ccs on that account.** `cc1` starts a session you can detach from and come back to, just as `ccs` does, on that account; `cc1 ls`, `cc1 attach`, `cc1 new` and every other ccs command work the same way. To reach Claude's own command line, put `claude` in between: what was `cc1 --resume` is now `cc1 claude --resume`. Nothing to set up: the first ccs run after the upgrade rewrites the commands; open a new shell for the new completion. You can also name commands yourself, with any arguments built in, under `[aliases]` in the config.

## 0.37.0 (2026-12-15)

**A roomier picker.** `cc ls` now gives the session list two thirds of the screen, so long names and repos are no longer cut to ten characters. One UPDATED column says how long ago anything happened to a session, and WHERE now reads as "where it runs → where it is open" (`bg → iterm`), with a legend under `?`. A `[picker] preview_window` you set yourself is kept.

## 0.36.0 (2026-12-14)

Crew approvals: Owners can answer child permission requests from the CLI. A parent can approve a direct child's request within its own permission ceiling, or deny it over MCP.

**Crew access.** Sessions can request limited access to another team; the owner grants, denies, or revokes it from the CLI.

## 0.34.0 (2026-12-14)

**Crew lineage.** Children keep their parent relationship when session discovery races with
spawn, including on tmux, so they remain visible in the crew tree and eligible for crew stops.

## 0.33.0 (2026-12-13)

**Leaving a session never strands you.** In an attached session, Ctrl+C twice or `/exit` opens
Claude's own agents view, where Ctrl+Z suspended Claude and ccs with it, dropping you at the shell
with a stopped job. Now Ctrl+Z there, Ctrl+C twice there, or a burst of Ctrl+C anywhere all land on
ccs's agents view, with no "exited -2" message. The session keeps running every time.

## 0.32.0 (2026-12-13)

**Crew stops and rooms.** An explicitly stopped idle child now shows as stopped. Room member
listings show each live member's state and hide stopped or gone members until they return.

## 0.31.0 (2026-12-13)

**Crew mail delivery.** Unconfirmed notices are checked against the recipient transcript and
are not pasted again. The full message remains available in the inbox.

## 0.30.0 (2026-12-13)

**Crew waits.** A fast reply or message received after a spawn or send now satisfies a subsequent wait. Use `since` to choose an ISO time or event cursor.

## 0.29.0 (2026-12-13)

**ATTACHED for tmux sessions.** A session started with `ccs new --tmux` used to show ATTACHED `-`
even while you were looking at it. Now it shows where each terminal attached to its tmux session
runs (`iterm`, `vscode`…), in the table, the picker, `--json` and MCP. `ccs send` uses the same
check, so it won't type into a session someone is watching unless you pass `--force`.

## 0.28.0 (2026-12-13)

**Crew rooms.** Join named open channels, send room mail, and wait for activity.

## 0.27.0 (2026-12-13)

**Every attached terminal counts.** A terminal attached by the session's full id
(`claude attach <uuid>`), or running Claude Code through node, was invisible: ATTACHED showed
`-` and `ccs send` would type into a session someone was watching. Both are found now. And when
ccs cannot read the process list, `send`, `restart`, `heal` and `move` stop and say so instead of
assuming nobody is looking; `--force` goes ahead. The supervisor plays it safe and types
`/remote-control` rather than respawn.

## 0.26.0 (2026-12-13)

**Crew follow-ups.** Listings show observed parent names after a rename, and doctor checks deep lineage efficiently.

## 0.25.0 (2026-12-13)

**Crew approvals.** Waiting crew sessions notify their parent; use `ccs crew pending` or MCP `crew_pending` to find requests and attach to answer.

## 0.24.0 (2026-12-13)

**Which account am I on?** With `[accounts]`, every claude cc starts now has `CCS_ACCOUNT` set to its account's name (the home account too), so hooks, scripts and statuslines can tell. Without `[accounts]` it is never set.

## 0.23.0 (2026-12-13)

**Crew results and waiting.** Read replies, wait for sessions or teams, and follow the crew event log.

## 0.22.0 (2026-12-13)

**Crew lifecycle.** Stopping a session stops attached descendants first. Detach a child from its parent to keep it running; doctor reports orphans.

## 0.21.0 (2026-12-13)

**When did it last talk, and when did you?** `ccs list` and the picker now show three times for
every session in place of AGE: STARTED, AGENT (the agent's last reply) and USER (the last message
you typed, queued or sent with `ccs send`). The picker's card gives the exact local times.
`ccs list --json` and the MCP `list_sessions` tool carry them as `started_at`, `last_agent_at`
and `last_user_at`. On a narrow terminal the picker cuts REPO, ATTACHED and NAME before
it drops USER, then AGENT.

## 0.20.0 (2026-12-13)

**Crew mailbox.** Send durable messages with `crew_send` or `ccs crew send`, and read them with `crew_inbox` or `ccs crew inbox`. The supervisor retries queued delivery.

## 0.19.0 (2026-12-13)

**Busy means busy, subagents included.** A session that handed its work to background subagents
and is waiting on them could read `idle`, which looked like nothing was happening. It now shows
as `busy` in `ccs list`, the picker, `ccs list --json` and MCP, and the new `agents` field (and an
`agents   N running` line on the picker's card) says how many are running. You can still send it
a message straight away, as before.

## 0.18.1 (2026-12-13)

**Security fix for crew spawning.** MCP `crew_spawn` now refuses when it cannot tell which session
is calling, instead of starting a worker with no permission limit. A session that can be
identified still gets workers capped at its own permission mode, and `ccs crew spawn` from your
terminal works as before.

## 0.18.0 (2026-12-13)

**See which terminal is looking at a session.** `ccs list` and the picker gain an ATTACHED column
next to WHERE. For a background session it shows where each attached terminal runs (`iterm`,
`vscode`, `tmux:cc`…), or `-` when none is. WHERE still says where the session itself runs. The
same information (with each terminal's pid) is in `ccs list --json` and every MCP result, and
`ccs send` now says which terminal is in the way when it refuses.

## 0.17.0 (2026-12-13)

**Delegate work to crew sessions.** Use `ccs crew spawn` or MCP `crew_spawn` to start a detached worker with a brief and lineage.

## 0.16.0 (2026-12-13)

**tmux is now the default.** `ccs` and `ccs new` start your sessions in ccs's own tmux server:
your tmux.conf and scrollback, prefix+d or Ctrl+Z back to the agents view, and Remote Control on
your phone as before. Want the old way? `ccs new --bg`, or `[new] backend = "bg"` in
`config.toml`. Sessions you start from the phone and the launcher stay in the background, and
`ccs bg NAME` / `ccs tmux NAME` move any session between the two. Also fixed: resuming a session
in a folder trusted through its parent no longer says the folder isn't trusted.

## 0.15.0 (2026-12-13)

**Agents see what you see.** Everything the `ccs list` table and the picker show is now available
over MCP, and stays that way: the table, the picker, `ccs list --json` and every MCP tool read one
shared row per session. `ccs list --json` and `list_sessions` gain the repo, whether the session
runs in a worktree, its age in seconds and its id as you type it. Tools that act on one session
(stop, send, heal, resume, new, peek) now return that session's full row, and `peek` also returns
the phone link. A stopped session's backend in those results now matches `ccs list`. The table
and the picker look exactly as before.

## 0.14.0 (2026-12-13)

**ccs starts much faster.** Every command used to load the MCP server first, even though only
`ccs mcp` needs it; now it loads only there, and `ccs --version`, `ccs list` and the rest start
several times faster.

**Tab completion without the wait.** ccs now keeps a zsh completion file at
`~/.cache/ccs/init.zsh` (under `$XDG_CACHE_HOME` when that is set) for `ccs`, `cc` and your
`cli_alias` commands. Add this to `~/.zshrc` (after `compinit`):

```zsh
[[ -r ${XDG_CACHE_HOME:-$HOME/.cache}/ccs/init.zsh ]] && source ${XDG_CACHE_HOME:-$HOME/.cache}/ccs/init.zsh
```

and commands and options complete instantly; only session and account names still ask ccs.
`ccs shell-init` prints the same file if you would rather `eval` it.

## 0.13.0 (2026-12-13)

**Crew lineage.** Inspect managed session teams with `ccs crew tree` or MCP `crew_tree`.
The picker groups children with their parents, and doctor reports broken lineage.

## 0.12.0 (2026-12-13)

**Move a session between tmux and the background.** `ccs tmux NAME` moves a running session into
ccs's tmux server and `ccs bg NAME` moves it back: the same conversation, name, folder and
account, with Remote Control reconnecting. alt-m does it from the picker. A stopped tmux session
in a folder trusted through its parent now resumes too.

## 0.11.0 (2026-12-13)

**Sessions in tmux, if you want them.** `ccs new --tmux` starts a session in ccs's own tmux
server instead of Claude Code's background daemon: your tmux.conf, scrollback and splits, with
Remote Control on as always. prefix+d (or Ctrl+Z) takes you back to the agents view; `ccs list`,
peek, send, stop and resume work the same on both. Set `[new] backend = "tmux"` to make it your
default. Sessions started from your phone and the launcher stay in the background.

## 0.10.0 (2026-12-13)

**One process per conversation, checked every time.** `ccs stop` now waits until the session has
really exited, and every start first checks that the conversation is not already running
anywhere. That closes the gap that let a quick stop-then-resume start a second copy of the same
conversation. If claude starts a copy anyway, ccs stops it and tells you both ids.

**`ccs list` gains a BACKEND column** (`bg` for every session today), ready for tmux-backed
sessions in a later release. `ccs list --json` also says whether ccs manages each session and
its background job id.

**`adopt` only takes sessions started outside ccs**, and ccs now keeps one record per
conversation in `~/.local/state/cc/sessions.json` (your old `started.json` is folded in
automatically). `restart --fresh` carries over every launch option, not just four of them.

## 0.9.0 (2026-12-13)

**A command per account.** Add `cli_alias = "cc2"` to an account in `config.toml` and a `cc2`
command appears next to `ccs`: `cc2` starts Claude Code on that account, with any arguments you
give it. There is nothing to install or rerun; ccs keeps these commands in line with the config
every time it runs, and never touches a file it did not create. `ccs account aliases` shows them.

## 0.8.1 (2026-12-13)

**The picker keeps your place.** Stopping, restarting or renaming a session in the picker no
longer leaves the cursor on a different session when the list reloads; it stays on the one you
were on (with fzf 0.71 or newer). Copy and open now say what they did, so you can see the phone
link really was copied.

## 0.8.0 (2026-12-13)

**Every session gets its own worktree.** `ccs new` (and `ccs`, `ccs DIR`) in a git repository now
starts the session in its own git worktree, `.claude/worktrees/<name>` on a fresh branch, so
parallel sessions in one repo never trip over each other's edits. Sessions you start from your
phone do the same. `ccs list` still shows the repo's name. Use `--no-worktree` for one launch, or
`[new] worktree = "never"` to keep the old behaviour. Keepalive sessions, `resume` and `adopt` are
unchanged. Worktrees are left in place when a session ends; `ccs doctor` lists them so they are
easy to tidy up.

## 0.7.1 (2026-12-13)

**No more pile of launchers.** After Claude rotated the launcher's debug file, ccs lost sight of
its Remote Control connection and kept restarting it, and every restart left another copy
running (18 by the time it was noticed). ccs now follows the rotation, treats a resume that comes
back under a new id as the same session, and stops any leftover copy.

## 0.7.0 (2026-12-13)

**Trust every folder, if you want to.** Set `[trust] auto = true` in `config.toml` and ccs no
longer refuses folders you have not approved: new, resumed and adopted sessions, keepalive
restarts and sessions started from your phone all just start. It is off by default, because a
trusted repo's hooks and settings run without asking.

**Trust a whole tree.** A `**` line in `~/.config/cc/trusted-dirs`, such as `~/code/**`, approves
every folder and worktree below it.

## 0.6.0 (2026-12-13)

**A key for everything in the picker.** Restart, heal, send, rename, peek, fork, adopt, start a
new session in the same folder, copy the phone link, open the folder, keepalive on/off, show
stopped sessions or one account's: each has a key in `ccs list` and the agents view, so you rarely
need to leave it. Press **?** to see them all. Stop and restart ask first, and ctrl-x now keeps
you in the picker. Change any key in `[picker] keys`.

## 0.5.0 (2026-12-13)

**`ccs new <TAB>` offers your repos.** From any folder, `ccs new my<TAB>` completes the folders
under `[new] code_dir`. Type a `/`, `~` or `.` and you get ordinary path completion as before.

## 0.4.0 (2026-12-12)

**Ctrl+Z goes to the agents view.** Detaching from a session ccs attached now lands on ccs's own
view of all your sessions, with the cursor on the one you left. Press enter to jump into another
one, or esc to get back to the shell. `[attach] view = false` keeps the old behaviour.

**A clearer picker.** The current row is marked with `▶`, which newer fzf versions no longer
confuse with their gutter, and the key help fits beside the preview.

## 0.3.0 (2026-12-12)

**A tidier picker.** `ccs list`'s picker has aligned columns under a header, short state and
place words (`● idle`, `bg`, `vscode`) and a preview that shows a live session's screen properly,
or a short card for any other session instead of an error. It no longer follows your shell's
`FZF_DEFAULT_OPTS`; change its look in the new `[picker]` section of `config.toml`.

**Pick instead of typing.** Leave the session out of `peek`, `attach`, `stop`, `send`, `heal`,
`restart` or `resume` and the picker opens for it. Completion now offers only the sessions a
command can act on (stopped ones for `resume`), with their state, account and repo, and completes
account, pool and keepalive names too.

## 0.2.0 (2026-12-12)

**Several subscriptions.** Configure isolated Claude accounts, select one for a new session or
use a pool, repo rule or temporary default. Configuration can be linked from `~/.claude`, while
conversations stay on their own account. cc checks the pinned login before launching. Existing
single-account setups behave as before. See [Accounts](usage.md#accounts) for setup and details.

**Account-aware tools.** List and manage sessions on their original account, inspect accounts and
set the temporary default from MCP, and register MCP per account. Usage-based cooling and moving
sessions between accounts are not in this release.

## 0.1.1 (2026-12-05)

**Safer adopt and resume.** `ccs adopt` (including the `--all-legacy` drain) could stop a session
and only then find that Claude refused to resume it in an untrusted folder, leaving the
conversation stopped. `adopt` and `resume` now check workspace trust before they stop or start
anything. A folder listed in `~/.config/cc/trusted-dirs` is granted first; any other is refused
while the session is still running. The drain records the refusal as pending in its manifest, so
`--retry` picks it up once the folder is approved.

**`--trust` on `adopt` and `resume`** (and `trust` on the MCP `resume_session` tool) approves the
folder in one step, as `ccs new` does. It is off by default, because these commands act on a
session someone already started.

**Clearer session state for agents.** The MCP tools now return only cc's own `state` (`idle`,
`busy`, `waiting`, ...). Claude's raw status words are gone from them: Claude reports an idle
session waiting for its next message as `blocked`, and an agent told its user that a healthy
session was stuck. `list_sessions` now explains each state. `ccs list --json` keeps the raw fields
for debugging.

**An opt-in end-to-end test.** `CC_E2E=1` runs a real `claude --bg` session through `ccs new` in a
scratch repo, checks that `ccs list` shows it with Remote Control `ok`, then stops and deletes it.
It never runs in the normal gate.

## 0.1.0 (2026-12-04)

The first release: one command line and an MCP server for Claude Code background sessions.

- **Start and attach.** `ccs new` (or just `ccs DIR`) starts a background session with Remote
  Control on, pre-accepts workspace trust for the folder you name, and attaches; `-d` leaves it
  detached. It reports whether Remote Control actually connected, with the phone link.
  `ccs attach`, `ccs stop`, `ccs resume` (same id; `--fork` for a copy) and `ccs claude …`
  (passthrough) round it out.
- **One list of every session.** `ccs list` shows background sessions and interactive ones running
  in VS Code, a terminal tab or a legacy tmux pane, with a normalised state and Remote Control
  health. On a terminal with fzf it is a picker. Stopped transcripts join in with `--all`.
- **Move sessions in.** `ccs adopt` moves an interactive session into a background session, one
  process at a time; `--all-legacy --manifest` drains every session left in legacy tmux panes.
- **Look and talk without attaching.** `ccs peek` renders a session's screen. `ccs send` types a
  message into an empty input box and confirms it arrived, and refuses whenever typing would be
  wrong. `ccs rename` goes through the same gate.
- **Keepalive sessions.** `[[keepalive]]` entries in `~/.config/cc/config.toml` are kept running
  and reachable by `ccs supervise`, run under launchd. `ccs heal`, `ccs restart` and `ccs keep`
  manage them by hand.
- **The MCP server.** `ccs mcp` exposes the same operations to agents as typed tools, with guards:
  it never stops a session cc did not start or a keepalive session, and never overrides the send
  gate. `ccs mcp install` registers it with Claude Code.
- **`ccs doctor`** reports versions, the daemon, every source cc reads, keepalive bindings, the
  supervisor's last pass and legacy sessions.
