<!-- Seeded by template-core: yours. -->

# Changelog

Sections here are written by the release PR (`make release-pr`) from the fragments in
`changelog.d/`; don't edit them in a feature PR. Merging the release PR publishes to PyPI and uses
the section as the GitHub release notes.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions: [SemVer](https://semver.org).

## [0.45.1] - 2026-12-24

### Changed

- With no `[accounts]` set up, ccs now reads and writes the Claude folder that `claude` itself uses when `CLAUDE_CONFIG_DIR` is set: its transcripts, background jobs and Remote Control files come from that folder, and folder trust is recorded in that folder's own config file (`.claude.json`, or `.config.json` where Claude uses that) instead of `~/.claude.json`. With the variable unset, or with accounts configured, nothing changes. A value that is empty or a relative path is not used, and `ccs doctor` now says which Claude folder is in use and why. A ccs started without the variable (the launchd supervisor, a hook) still uses `~/.claude`. (#309)

### Fixed

- The picker's session preview no longer joins code lines that end at the screen's edge (a row stays apart when it, or a row next to it, has strong signs of code such as a call, a statement, flags or a line ending in `{`; technical prose with `;`, `name()`, `[1]`, `$5` or `=` still joins as before), and it hides the hints on a narrow pane (a right-aligned `new task? /clear …` or `◐ medium · /effort` row is recognised by its words as well as its position, while a reply line that only resembles one stays). (#307)
- When `CLAUDE_CONFIG_DIR` is set, a folder that is already trusted there and listed in `trusted-dirs` is no longer rewritten (and slept on) at every launch, and a folder trusted only there now gets an error that says to approve it with `--trust`. Trust is recorded through a symlinked global config file instead of replacing the link, and refuses clearly when the target can't be written. The message for refused permission checks now says the variable is set and how to fix that, including for an MCP server. (#310)
- A sentence naming a call with spaces between its arguments, such as `fetch_all(client, urls)`, is no longer taken for code by the preview's soft-wrap rule. (#311)

## [0.45.0] - 2026-12-24

### Added

- A pool can choose its account by remaining quota: set `choose = "quota"` on `[pools.NAME]` (default `"order"`, as before) and a new session takes the account with the most weekly allowance left per day until its reset, so allowance about to reset gets used. An optional `weight` per `[accounts.NAME]` counts a bigger plan for more. `ccs new --explain`, the start's notes and `ccs usage` (text and `--json`, which only gains a `quota` field) say which account and why. (#300)

### Fixed

- Tab completion is sturdier: a saved list with an absurd number or nesting is treated as damaged (the next Tab lists as usual), a session whose name has doubled, leading or trailing spaces is offered by its id because zsh would fold them into another name, and a Tab whose listing began before a `ccs stop`, `new` or `resume` finished no longer saves its out-of-date list. (#301)

## [0.44.2] - 2026-12-24

### Fixed

- Crew mail: with [send] while_attached on, a message refused because a terminal was attached is tried on the next pass instead of waiting; a message is no longer held after the clock is set back; the send gate's wait phrases are shared with the retry. (#297)
- The Remote Control patterns and the words used to find their lines in a debug log now come from one table, so a pattern added without its words can no longer go unread; and a bridge line with a time that is not a real one (such as month 99) is skipped as an unreadable line instead of stopping `ccs list`, start or resume with an error. (#298)
- Start, resume and stop wait with less work. While a started session has no process yet, the wait asks claude for its session list on the first two passes and then every few passes, and at once when the account's process folder or the job's own file changes, instead of on every pass (about 60 listings on a loaded Mac before); the last pass still looks, and what a start was is still decided from the listing alone. The finish step does not list again right after the wait did. A stop reads the process's start time once, and looks at a process that is going away at growing gaps (0.2 s up to 0.5 s) instead of every 0.2 s. (#298)
- Tab completion of session names answers from a small list saved by the previous Tab a few seconds ago (`~/.cache/cc/completion.json`, mode 0600, written atomically), so a Tab no longer starts a full listing of every account each time; `ccs attach`, `stop`, `peek`, `resume` and the like answer without loading the rest of ccs when that list is fresh. Only completion reads the list. It is dropped whenever ccs starts, stops, resumes or renames a session, and a missing, old, damaged, linked or foreign file just means listing as before. An account that could not be read is never saved as empty. (#299)

### Security

- Tab completion no longer hands the shell a session name, folder, account label or saved entry that could be read as a command. Only letters and digits of any language, spaces and ordinary punctuation reach a completion; a session whose name has anything else is offered by its id instead, and in descriptions such characters show as `?`. This applies to every list ccs completes (sessions, accounts, pools, keepalive entries, folders). (#299)

## [0.44.1] - 2026-12-24

### Fixed

- `ccs ls` (and the sessions view) reads each account's `claude agents` list once for the whole command, not once for the listing and again for the caller's identity and the crew approvals, so it is faster and the listing and the caller see the same reading. Commands that change a session still read the real state. (#290)
- `ccs list`, start, resume, heal and the supervisor read only the Remote Control lines of a session's debug log instead of decoding and matching every line (about four times less processor time on logs near the 10 MB rotation size), with the same answer. A torn-down line with a state line run onto it no longer stops the listing with an error. (#294)
- A supervisor pass reads the crew audit log once instead of once per managed conversation and skips conversations with no mail. A message the send gate keeps refusing no longer adds two lines on every pass: one that clears by itself waits at most a minute, one that needs someone to act at most five, and one refused because a terminal is attached is tried on the first pass after the terminal leaves. (#295)

## [0.44.0] - 2026-12-24

### Added

- A pool now takes the first account that passes the identity check and is not cooling (usage unknown counts as usable, unreadable evidence does not), says which accounts it skipped and why, uses the one that stops cooling first when all are cooling, and `ccs list` / `ccs account ls` name a cooling account, until when, and a command to use another. (#280)
- `ccs restore` lists the sessions a restart or a crash took and resumes the ones you pick (`--all`, by name, or at a prompt), and a Mac notification says when some were lost. (#288)

### Fixed

- `ccs usage ingest` keeps resets that differ by less than a second in order, refuses a reset further ahead than its window is long, and never reads or writes evidence through a link; `--exit-status` lets a statusline learn, silently, whether a sample was kept. (#280)
- The listing hint for a cooling account says "has usage left" only for an account whose usage is known; one with no evidence is named as "usage is not known, it can be tried", after any known one. (#289)

## [0.43.0] - 2026-12-24

### Added

- `ccs usage` shows what each Claude account has left (available, cooling until when, unknown, or cannot tell) from the usage windows a statusline passes to `ccs usage ingest` and from `ccs usage mark` / `ccs usage clear`; `[accounts] limit_percent` sets the percent at which a window counts as cooling. Nothing chooses an account by it yet. (#277)
- `ccs attach` on a stopped session offers to resume it, and `new`, `resume` and `adopt` print the `ccs resume` command under `attach:`. (#284)

### Fixed

- `ccs heavy`: a killed job its parent has not reaped no longer keeps its slot, a pipe or link named like a state file cannot hang `ccs heavy` or `ccs list`, a warning is never longer than one atomic write, and a config edit made while it was being read is seen on the next look. (#275)
- A start that ccs cannot confirm (claude printed a job id, but the session is not listed or the list cannot be read) is now its own result, `START UNKNOWN`: exit 4 on the command line, and a result with `start_unknown: true` over MCP, never an error to retry. A second start of the same session inside two minutes starts nothing; after that a new start works. The supervisor waits out the two minutes instead of treating it as a failure. (#276)
- A start that ccs could not confirm no longer blocks a restart after the session is stopped, no longer says "still starting" for a pane seen dead, and keeps blocking a second start when the session was stopped earlier on another backend. (#281)
- A session renamed in Claude (`/rename`) keeps its new name when it stops and is resumed, and is listed and found by it. (#285)

## [0.42.0] - 2026-12-24

### Added

- `ccs list --json` and `list_sessions` give each session's stored `chosen_by`; `account status`, `account ls`, the list notices and a started result warn when a running job's Remote Control runs as another login, and `ccs doctor` no longer counts stopped jobs. (#270)
- `ccs heavy -- COMMAND` runs a heavy command (`make check`, a test matrix) once a machine-wide slot is free, so jobs from many sessions no longer pile up: `[heavy] slots` (default 1) run at once across accounts, repos and terminals, and a waiting job says who holds the slot. It becomes the command (same exit status, signals and terminal, nothing inherited), and a slot is just the job's process id and start time, so it frees however the job dies with no daemon. Arguments are never stored or shown, and the command runs anyway if the queue is broken. `ccs heavy` lists holders and waiters, and `ccs list` shows one line while any exist. Nothing calls it yet. (#272)
- `ccs account rm NAME` removes the links ccs made in an account's folder (never the folder, login or transcripts) after checking that nothing uses it, and prints which config entries to take out: ccs never writes `config.toml`, so the account stays configured until you do. (#273)

### Fixed

- Alias shims are still created and updated where the file system has no hard links (exFAT): ccs checks for links before moving anything, and without them creates the shim exclusively, keeping the old one aside and making it again if the new one cannot be written. Setting a file aside no longer leaves an empty placeholder when ccs is killed. `ccs doctor` now says when every running session started with Remote Control that it can judge has no phone link field in Claude's process file; it stays silent when any session has a link, was turned off, or cannot be judged. (#267)
- A job id with a NUL in Claude's list no longer stops the Remote Control account check for the account's other jobs. (#273)

## [0.41.1] - 2026-12-24

### Changed

- Where you land after leaving an attached session now depends on the key. Ctrl+Z and prefix+d detach to the shell (they used to open the agents view). In a tmux session Shift+Ctrl+Z, or Ctrl+Backslash for a terminal that cannot report Shift, detach and open the agents view: ccs binds both on its tmux server for its own panes (a key you bound yourself is left alone) and reads the client's exit status, which only a client ccs ran with the view on can end with, so a crash, a lost connection or a session ending by itself is never taken for the key. A background session cannot show which key left, so it lands on the shell with a line saying `ccs` opens the agents view. Ctrl+C twice on an empty prompt closes a tmux session because Claude quits; a background session is never closed by a key. `ccs attach --help` and the usage guide describe each case. (#265)

### Fixed

- `crew_wait` keeps its progress notices, timeout and the server's other calls moving while the caller's own session listing is slow, and a read it gives up on writes no record: the audit records it finds are written by the wait itself before it answers, and a record that cannot be written ends the call in an error instead of an answer. A session's uuid, name and job alias share one read allowance (a name that matches nothing, or nothing the caller may read, takes none), a busy refusal is audited under the wait's deadline, and a wait started by a caller that used `/clear` follows it to its new conversation (by its job alias; a name both conversations carry is refused as ambiguous, as before). (#261)
- A transcript folder cc may not read is now an error instead of "no transcript": `ccs ls` lists the transcripts it can read and shows the folder as an unreadable source (live sessions and other accounts are unaffected), the picker preview falls back to the card, the doctor's keepalive line says what it could not check, and a new tmux session is refused only when the folder of the account it starts on cannot be checked. A missing folder still counts as empty. (#261)
- a step that fails after a session has started (reading claude's list, the debug file or the phone link, recording it, the audit event, the keepalive binding) is now a note on a started result, with what to do next, over the CLI and MCP, instead of a failed launch that invites starting it twice; the MCP result says `started: true`; a failure ccs saw (claude refused, or the session listed as ended with no process) is never undone by a later unreadable listing, and one first seen at the last look says what was seen; `claude agents` exiting non-zero is waited on like an unreadable one; a fresh keepalive restart checks it can save the new binding before the old session stops; the Remote Control wait stays within `rc_wait` plus one listing; `ccs move` run by a session on itself is refused before anything stops, like `restart` (#263)
- Two `ccs` runs that sync the alias shims at the same moment no longer print a false "exists and is not a ccs shim; left alone" for a shim that is one. One run sets a shim aside for a moment to check it (and puts it back as it was) when the other has just rewritten it; a run that looked in that moment took the empty place for a foreign file. A look now counts only when the same file was there before and after it was read; a look at a missing or changing file is made again, up to ten times, and a file that keeps changing is reported as such. Nothing is ever replaced or removed that ccs cannot show it wrote. (#266)

## [0.41.0] - 2026-12-24

### Added

- A tmux session's window and your terminal tab show the session's name and follow a rename; sessions already running get it on the next read (#246)

### Fixed

- Two multi-account edge cases: a stop that MCP or the supervisor asks for on a job it already chose now confirms that same job (its account and job id, not a lookup by conversation id) under the conversation's lock before any child is stopped, and refuses it if it was replaced, moved, changed conversation, runs elsewhere or has ended; and `restart --fresh` and the supervisor check the folder the launch will use, so a missing or relative keepalive `dir` is refused before the old session is stopped (#257)
- One unreadable room history no longer blocks a direct send, an access request or a send to another room: the send limit counts room messages in the sender's own throttle file instead of reading every room history (a room message sent by a session still on an older ccs is not counted by the new limit for its first minute). (#258)
- A damaged send limit file no longer blocks its sender until someone repairs it by hand: the refusal names the file and `ccs crew repair SENDER` (owner only) keeps a copy of it and makes the sender wait a full minute, whatever limit is configured (a ccs that predates this only counts the rows left, so it waits a full minute only if its limit is no higher than the one in force at the repair), and `ccs doctor` reports damaged files without changing them. A time without a timezone, or a deeply nested line, now counts as damage. (#259)

## [0.40.2] - 2026-12-24

### Changed

- ccs supervise repeats the waiting alert while a session stays at a prompt nobody answers: after the first, again 5 minutes later, then 30 minutes, then hourly, each saying how long the session has waited. `[supervise] waiting_repeat` sets the gaps (`[]` turns repeats off; `waiting_alert = 0` still turns every alert off) (https://github.com/Richard-Lynch/agent-sessions/issues/228) (#253)

### Fixed

- A terminal attached from a pane of ccs's own tmux server is now shown as that server, not as unknown. (#245)
- `--help` and Typer's own shell completion no longer drop bracketed config names such as `[new]` and `[accounts]`, and keep the help panels; `ccs new --help` names tmux as the default backend (#248)

## [0.40.1] - 2026-12-23

### Fixed

- A session started from a command that turns colour off (Codex runs its commands with `NO_COLOR=1`) has colours when you attach to it: ccs no longer passes `NO_COLOR`, `FORCE_COLOR`, `CLICOLOR` or `CLICOLOR_FORCE` to the sessions it starts. (#231)

## [0.40.0] - 2026-12-18

### Added

- supervise logs when the ccs tmux server dies or is replaced (when, old and new pid and start time, the sessions lost), even with no keepalive entry; ccs doctor shows the server's pid and uptime (#215)

## [0.39.2] - 2026-12-18

### Fixed

- A tmux session starts again after the tmux server's own folder is deleted (a repo re-cloned under it): `ccs _exec` moves into the launch folder itself instead of trusting tmux's `-c`, and ccs now starts the tmux server from its socket folder. (#207)

## [0.39.1] - 2026-12-17

### Fixed

- A session stays reachable by name after `/clear` inside it: `send`, `peek`, `attach`, `stop`, `resume` and `restart` follow it to its new conversation, with its options, keepalive entry and crew. (#199)
- With tmux 3.8, `ccs stop` removes the stopped session's pane again, so `ccs resume` no longer fails with "duplicate session". (#199)
- `ccs restart` on a keepalive session whose flags differ from its entry no longer says "its old flags" when `claude rm` reported an error but had dropped the job; Ctrl-C during it says how to recover; and a restart that stops the session and starts it again is refused from inside that session, where it would kill `ccs` half way. (#200)
- `new`, `resume`, `adopt`, `restart`, `peek`, the picker's copy key and the MCP tools give the session's own phone link. They used to take the first link on its screen, which could be another session's. While Remote Control is off or not connected yet, they give none. (#200)
- An alias's command file is never overwritten or removed when another program puts its own file there at the very moment ccs updates it: that file is left alone and reported as a collision. Two ccs runs updating the same commands at once no longer trip over each other's temporary files. (#201)

## [0.39.0] - 2026-12-16

### Added

- `ccs send --while-attached` and `while_attached` on the MCP `send_message` send to a session that someone has open in a terminal; `[send] while_attached = true` makes it the default, crew mail included. A draft in the input box is put aside and comes back, vim's mode is kept, and the message is submitted only if it stands in the box alone. The sender is told that a terminal was attached and to check the result, and a status line can show `UNDER AGENT CONTROL` meanwhile. Without the option or the setting, such a send is still refused. (#193)

### Fixed

- A message holding terminal control characters (an escape sequence in a pasted log, say) can no longer press keys in the session it is sent to: they are removed, on the bg backend as tmux already did. (#193)

## [0.38.2] - 2026-12-16

### Fixed

- `ccs restart` gives a keepalive session the permission mode and agent its `[[keepalive]]` entry names, in the same conversation and with the same phone link, when the flags Claude saved for it differ. `ccs doctor` names that command, and also reports a different mode or agent, not just a missing one. A keepalive session resumed with no saved job now gets its entry's permission mode and agent too. (#188)

## [0.38.1] - 2026-12-16

### Fixed

- A send says what really happened. If typing fails before anything reaches the session, it is a plain error, not "not confirmed", so it is safe to send again. On tmux, `send --no-enter` succeeds only when the input box shows the text. Once an action is confirmed, MCP tools and `ccs rename` report it even when the session's details cannot be read, or cc's own record cannot be updated, afterwards. (#184)
- A session that is still starting is no longer taken for dead. `ccs ls`, the picker and the MCP tools show it as `starting` for up to two minutes after its start. `resume` and `adopt` wait for a slow start as `new` does, an adopted session is always recorded, and a starting session is not resumed a second time. `stop` works on it, or says that it cannot verify the stop, and it counts towards the crew's `max_children`. Crew mail to it waits instead of being refused or resuming it, and `crew spawn` no longer holds up other crew commands while it waits for Remote Control. (#187)

## [0.38.0] - 2026-12-16

### Breaking

- A `cli_alias` command is now ccs on that account: `cc1 ARGS…` runs `ccs --account sub1 ARGS…`, so `cc1` alone starts and attaches a session as `ccs` does (in tmux by default, with the same `[new] worktree` setting), and `cc1 ls` and `cc1 attach X` are about that account's sessions. It used to run claude directly: type `cc1 claude ARGS…` for that (`cc1 claude --resume`, `cc1 claude mcp get cc`). The next ccs run rewrites the existing commands in place, and zsh completes an alias as ccs, with its own account's sessions. (#174)

### Added

- `[aliases]` in the config gives ccs commands of your own: a name and the arguments put in front of what you type, such as `agents = []` (ccs under another name) or `agents1 = ["--account", "sub1"]`. It needs no `[accounts]`, and zsh completes each one as ccs with those arguments. `[accounts.NAME] cli_alias = "x"` is short for `x = ["--account", "NAME"]`, and `ccs account aliases` lists every alias with its arguments. (#174)
- `ccs --account NAME COMMAND` works with every command: it runs on that account (`new`, `claude`, `mcp install`, `crew spawn`...), lists, picks and matches only its sessions (a SESSION on another account is refused, naming that account), or is refused by commands that are not about one account. `-w/--worktree NAME` and `--no-worktree` work before the command too, like `-n` and `-d`, and an option ccs does not have names the `ccs claude` command to use instead. (#174)

### Fixed

- A picker or agents-view key acts on exactly the row's session when two accounts have sessions with the same short id: resume and fork could take the other account's, and most other keys refused. A stopped conversation shown with `a` can be resumed or forked when only its transcript is left. (#174)
- zsh completes the other options of `ccs new` after `-n NAME` or `-d`; it used to offer nothing more. (#174)
- `ccs send`, `ccs peek` and the MCP `send_message` no longer crash on terminal sequences the renderer cannot handle (such as a private status query), an unexpected error after typing is reported as not confirmed instead of a crash, and a failed detach no longer leaves its client attached. A draft after a wide character or a terminal reset is no longer taken for an empty input box, and a half-overwritten wide character no longer crashes the rendering. (#177)
- Crew mail is marked delivered only when its notice is in the recipient's transcript: output on the recipient's screen that looked like a queued notice could count as a delivery. A pasted notice not seen there stays pending, is never pasted twice, and is marked delivered once it shows up. (#180)
- `ccs new` and the MCP `new_session` no longer report a slow background session as "dead right after starting": they wait longer for its process, then report `starting` with its id. ccs manages the session from then on, so `stop_session` works once it runs, and the message says not to start it again. (#181)

## [0.37.0] - 2026-12-15

### Added

- The picker's preview shows a stopped, transcript or external session's last turns from its transcript (prompts, replies and tool calls, as Claude Code draws them), and wraps every preview, the card included, to the pane's width instead of running off its edge. (#146)
- The picker's keys are modal, like vim: typing searches, esc switches to normal mode where single letters act (x stop, r restart, p peek, f fork, ? keys, q quit…), so every key works in any terminal without Option-as-Meta (https://github.com/Richard-Lynch/agent-sessions/issues/143). The old ctrl-/alt- defaults are gone; rebind any verb in [picker] keys (a non-single-character key works in both modes). A `[picker] keys` entry that binds a plain letter now clashes with a default or with the picker's own j, k, i, /, q and 0-9, and is a config error until changed. (#147)
- The picker gives the list about two thirds of the width (the preview a third, below the list on a narrow terminal), shows NAME and REPO in full while they fit, replaces STARTED and AGENT with one UPDATED column (the newest start, reply or message; also `updated_at`/`updated_s` in `--json`, MCP and `--plain`), and merges WHERE and ATTACHED into one WHERE that reads "where it runs → where it is open" (`bg → iterm`, `iterm (ext)`, `stopped·bg`, `⊘` for Remote Control down), explained under `?` and on the card. (#148)
- Each account has its own colour in the picker's ACCOUNT column, on the preview's account line and in `ccs list --plain` on a terminal (not when piped or with `NO_COLOR`), so sessions on different accounts stand apart (https://github.com/Richard-Lynch/agent-sessions/issues/145). Set them in `[picker.account_colors]` (`sub1 = "cyan"`, `sub2 = "#ff8700"`: a colour name, `bright-<name>` or `#rrggbb`); an account left out takes cyan, magenta, blue, then their bright forms, by its place in `[accounts]`. An unknown colour or account there is a config error. (#159)
- `ccs peek` shows the session's own colours on a terminal (`--color`/`--no-color`, off when piped or with `NO_COLOR`), and renders a background session at its terminal's real size, so its status and rule rows no longer come out garbled; the picker's preview of a live session benefits too. (#163)
- The picker's preview of a live session shows its conversation in Claude Code's own colours, without the boilerplate around it (banner, notices, hints, an empty input box; the status line as one dimmed row), with long tool output folded and a waiting permission prompt pinned on top in red. (#167)

### Changed

- The agents view (where a detach lands) opens the picker in normal mode, so single keys act at once and one q or esc goes back to the shell (q only, with an fzf older than 0.46); i or / searches. `ccs list` and `ccs` still open in insert mode (https://github.com/Richard-Lynch/agent-sessions/issues/149). (#158)

### Fixed

- A keepalive binding file that cannot be read or written (a permission or I/O error, not just a missing file) is now a `CcError` and goes through lifecycle auditing, and a malformed binding record makes the file unreadable instead of being silently dropped, so the guard that keeps a cascade or MCP stop off a keepalive session fails closed (https://github.com/Richard-Lynch/agent-sessions/issues/90). The test helper's call counter is now updated atomically under its lock. (#152)
- `crew_request_access` now resolves any named team member to the team root, so the request records the root and the `[access requested]` notice goes to it (https://github.com/Richard-Lynch/agent-sessions/issues/141). A caller-resolution failure on `crew_approve`/`crew_deny` is now audited as an approval refusal (https://github.com/Richard-Lynch/agent-sessions/issues/137). (#153)
- A corrupt or unreadable crew mailbox no longer blocks sends between unrelated sessions: the send throttle now keeps a private, owner-only record per sender instead of reading every mailbox. (#154)
- A crew_send refused because the recipient is stopped no longer moves crew_wait's baseline past an earlier reply. (#154)
- Crew mail typed into a busy recipient is marked delivered, not pending, once the whole notice shows up in the recipient's transcript, including after the busy turn ends. A notice seen only on the screen stays pending, and it is never pasted twice. (#154)
- The picker keeps its colours after a reload (any key that changes the list) and in the preview: `ccs _lines` and `ccs _preview` write to fzf through a pipe, and their colour codes were stripped there, so STATE lost its colour after the first reload and the preview's bold and dim never showed. (#159)
- An unreadable transcripts directory (permission denied and the like) is now reported as an unreadable source instead of looking like no transcripts; only a missing directory counts as empty (https://github.com/Richard-Lynch/agent-sessions/issues/105). `crew_wait` runs its blocking reads in a thread, so a slow read no longer delays its progress notifications (https://github.com/Richard-Lynch/agent-sessions/issues/96). (#160)
- The picker keeps a cell's colours when a narrow terminal cuts it: a cut WHERE keeps its red `⊘` and dim `bg`, and a cut crew member's NAME stays bold. In normal mode `,`, `:`, `(`, `)` and `+` now do nothing, like every other printable key, rather than type into the hidden search. (#165)

## [0.36.0] - 2026-12-14

### Added

- Crew permission requests can be listed, approved or denied by the owner, or decided by their parent within its permission ceiling; requests and decisions are audited. (#138)
- Managed sessions can request owner-approved, expiring access to message and read another team. (#139)

## [0.35.3] - 2026-12-14

### Security

- crew_send with on_stopped=resume re-checks that the caller may resume the target under the crew lifecycle lock, in the same hold as the resume launch, so a session that left the caller's crew is not woken; the supervisor's retry of such a message is checked the same way (#134)

## [0.35.2] - 2026-12-14

### Changed

- The supervisor's waiting alert no longer fires for crew children, whose parent already gets the escalation; only top-level sessions, and children detached from their crew, are told (#129). (#131)

### Security

- The MCP crew_stop and crew_resume tools check that the target is in the caller's crew under the same lock that stops or resumes it, so the crew cannot change between the check and the action; crew_stop, crew_resume, crew_detach and crew_send refuse a caller whose session cannot be identified, and an MCP caller is never recorded as "cli" in the audit. (#130)

## [0.35.1] - 2026-12-14

### Changed

- ccs mcp install registers the ccs on PATH (~/.local/bin/ccs, absolute, symlink kept) rather than the uv venv path, and can be re-run safely: per account it prints unchanged, updated (replacing an old registration) or added. ccs doctor flags a registration that is not the PATH ccs, and ccs mcp now syncs shims like any other command. Running sessions keep their old registration until restarted. (#82)

### Security

- A relative PATH entry (such as . or bin) can no longer make ccs pick up a ccs from the current directory and write it into the cli_alias shims, the cached zsh init file or the cc MCP registration: only absolute PATH entries count, and the PATH ccs is used only when it is the running file. (#82)

## [0.35.0] - 2026-12-14

### Added

- ccs supervise sends one macOS notification when a non-keepalive session has waited at a prompt longer than [supervise] waiting_alert minutes (default 5; 0 turns it off), naming the session and the prompt's first line (#126)

## [0.34.1] - 2026-12-14

### Fixed

- A tmux session started with ccs new from inside another ccs tmux pane no longer lists as Unknown (external): ccs now tags the new pane (not the caller's), places a session by its claude process's pane, and never shows a session it manages as external (tmux pane gone or tmux (cannot tell) instead). ccs send and attach reach it again, and send --wait-idle keeps the session name. (#119)

## [0.34.0] - 2026-12-14

### Fixed

- Preserve crew lineage when session discovery races with spawn, and record it on tmux starts
  (#118). Later lifecycle writes retain the existing lineage and detach state.

## [0.33.0] - 2026-12-13

Every way out of an attached bg session lands on the agents view, and none of them stops ccs or
the session (#62).

### Fixed

- Ctrl+Z in Claude's own agents view (which Ctrl+C twice and `/exit` open inside `claude attach`)
  suspended Claude, and with it the whole ccs job: you landed at the shell with a stopped job. ccs
  now runs `claude attach` (and `tmux attach`) as a foreground job of its own, in its own process
  group with the terminal handed over, waits for it with `WUNTRACED`, and ends a client that
  suspended itself (SIGTERM + SIGCONT to its process group, SIGKILL after 3 s), then shows the
  agents view. Only that client ends; the session keeps running.
- A Ctrl+C typed while the client is leaving kills it by SIGINT (`-2`): ccs printed
  "`claude attach` exited -2", and a further Ctrl+C killed ccs (a `KeyboardInterrupt`) or closed
  the agents view. A SIGINT death or exit 130 is now a way out, with no message. After the
  client ends (any status, a clean detach too) ccs, with SIGINT still ignored, reads the terminal
  with `-ISIG -ICANON` so a Ctrl+C arrives as a byte, and drops what is typed until the keyboard
  has been quiet for 0.3 s (3 s at most): a held Ctrl+C or a late tap never reaches ccs or fzf.
- ccs gets the terminal and its modes back after the client, whatever it left behind, and also
  when ccs itself is sent SIGTERM or SIGHUP while the client runs.

### Added

- `foreground.run`, `foreground.left_by_ctrl_c` and `foreground.SUSPENDED`. Without a terminal
  ccs owns, `run` runs the client as a plain child, as before.
- `usage.md` lists the ways out of an attached session, measured on Claude Code 2.1.332.

## [0.32.0] - 2026-12-13

### Fixed

- A verified stop of an idle background session now reports stopped rather than dead (#111).
- Room member listings show live members' states and hide stopped or gone sessions without
  deleting their membership; resumed members appear again.

## [0.31.0] - 2026-12-13

### Fixed

- Crew mail never repeats an uncertain paste. The supervisor checks the recipient transcript
  for the notice and leaves unconfirmed messages in the inbox; read mail is not pasted.

## [0.30.0] - 2026-12-13

### Fixed

- Crew waits include replies and messages received after the caller’s latest spawn or send, including before the wait starts. An optional `since` accepts an ISO timestamp or crew event cursor.

## [0.29.0] - 2026-12-13

ATTACHED covers sessions on cc's tmux backend (#79).

### Added

- ATTACHED, `--json` `attached` and the MCP `list_sessions` rows now list the terminals attached
  to a live tmux-backed session's tmux session, each placed by process ancestry like a
  `claude attach` client (`iterm`, `vscode`, `tmux:<server>`…). They come from one
  `tmux list-clients` per listing for the whole agents server, and none when no tmux-backed
  session is live. No server running is nobody attached.
- A failed read is `?` / `null` and reported as the `tmux clients` source (`ccs list` exits 2).
- `tmux.Server.clients()` and `tmux.parse_clients()`: the agents server's clients by session
  name; `registry.Registry.tmux_attached`; `core.tmux_clients(ctx, session)`.

### Changed

- `ccs send` to a tmux-backed session gates on the same `list-clients` read instead of tmux's
  `session_attached` count. Its refusal names where each terminal runs, and when the clients
  cannot be read it refuses with "cannot tell whether a terminal is attached (…); --force
  overrides".

## [0.28.0] - 2026-12-13

### Added

- Named open crew rooms with membership, fan-out, history and waiting.

## [0.27.0] - 2026-12-13

Attached terminals are found however they attached, and "cannot tell" never reads as "nobody"
(#78).

### Fixed

- A terminal attached with `claude attach <session uuid>` now counts: a client's target is
  matched against the session's short id, its full session id and its name. It shows in
  ATTACHED, and `send`, `restart`, `heal`, `move` and the supervisor see it.
- A claude run through node or bun (`node …/@anthropic-ai/claude-code/cli.js attach <id>`, or a
  wrapper whose script is `…/claude`) is found: `attach` is looked for after any word that is
  claude (its base name is `claude`, or it is an npm install's `cli.js`), past any flags, not
  only after `argv[0]`. Other commands that merely contain the word `attach` are not clients.
- When `ps` cannot be read, `send`, `restart`, `heal` and `move` refuse with "cannot tell whether
  a terminal is attached (…); --force overrides" (exit 2) instead of going ahead, and the
  supervisor treats the session as attached (it types `/remote-control` rather than respawn).
  The listing still shows `?` / `null`.

### Added

- `ccs heal --force`: heal even when `ps` cannot tell whether a terminal is attached; it takes
  the attached rung and types `/remote-control`, which disconnects no one.
- `process_tree.attach_target(args)`: the target of one `claude attach` command line, or None.
- `errors.AttachUnknownError` (a `SourceUnreadableError`), raised by `core.attached_clients`
  when the command lines cannot be read.

## [0.26.0] - 2026-12-13

### Changed

- Crew listing parent names follow observed session names, with the saved name as a fallback.
- Doctor checks crew lineage cycles in linear time.

## [0.25.0] - 2026-12-13

### Added

- Crew approval escalations, parent notifications, and pending listings.

## [0.24.0] - 2026-12-13

### Added

- With `[accounts]`, every claude cc starts (new, resume, attach, `ccs claude`, keepalive) has
  `CCS_ACCOUNT=<account name>` in its environment, the home account included (#67). An inherited
  `CCS_ACCOUNT` is replaced, and removed when `[accounts]` is absent.

## [0.23.0] - 2026-12-13

### Added

- Scoped crew replies, waiting with progress, and cursor-based event logs.

## [0.22.0] - 2026-12-13

### Added

- Cascade stops through attached crew, with scoped stop, resume and detach tools and orphan reporting.

## [0.21.0] - 2026-12-13

Three times for every session (#57): when it started, when the agent last replied and when a
person last sent it a message.

### Added

- `ccs list` and the picker show STARTED, AGENT and USER in place of AGE, as ages (`40s`, `12m`,
  `3h`, `2d`), `-` when unknown. AGENT is the agent's last reply with text (thinking or tool
  calls alone don't count, nor do replies Claude makes up for API errors); USER is the last
  prompt typed or queued, which includes text sent with `ccs send` and typed slash commands (not
  meta prompts, tool results or task notifications). On a narrow terminal the picker cuts REPO
  (then NAME) first, and only then leaves out USER, then AGENT.
- The picker's card shows all three as local times with their ages
  (`started  2026-12-13 09:30 (3h)`).
- `ccs list --json` and MCP `list_sessions` rows (and the `session` row of every per-session MCP
  result) gain `started_at`, `last_agent_at` and `last_user_at` (ISO 8601, or null), and
  `last_agent_s` and `last_user_s` (seconds, like `age_s`).
- `transcripts.Transcript` gains `last_agent_at` and `last_user_at`, read from the tail of the
  transcript and, when the tail has neither, further back: up to 1 MiB on a first read, and only
  the bytes added since on later ones (a time not among them is kept). `transcripts.lookup` finds
  and caches the transcripts of given sessions (and which have none, for 5 minutes); `list` uses it
  for the sessions it shows.

### Changed

- The transcript cache (`~/.cache/cc/transcripts.json`) moves to version 3: each transcript is
  read once more. It is now written through a temporary file, so a concurrent `list` never reads
  half of it.
- The table's and the picker's AGE column is now STARTED, and shows `-` rather than `?` when the
  start time is unknown.

## [0.20.0] - 2026-12-13

### Added

- Durable crew mail, delivery through the send gate, supervisor retries and audit records.

## [0.19.0] - 2026-12-13

A session idle while its background subagents run shows as busy (#65).

### Added

- `ccs list --json`, MCP `list_sessions` and every per-session MCP result's `session` row gain
  `agents`: how many background subagents the session runs now (0 for none). The picker's card
  shows `agents   N running` when there are any.
- The `subagents` source (`subagents [<account>]` with `[accounts]`) in a listing's `sources`:
  Claude's per-subagent meta files under its transcripts folder, read for live sessions only.
  A background subagent counts while it has no `finished` mark, its transcript was written since
  the session's process started and within the last 30 minutes (a subagent stopped inside a live
  process may never be marked finished); a session whose start is unknown counts none. One
  unreadable session folder is reported and counts 0 without hiding the others' counts.

### Changed

- STATE (the table, the picker, `--json` and MCP alike, from the shared row) is `busy` for a
  session whose own status is `idle` while background subagents it started still run, and such a
  session sorts among the busy ones. No new state word. `Row.state` is that state;
  `Row.session.state` stays Claude's own.
- The send gate, `--wait-idle`, heal and restart keep reading Claude's own state, so a session
  busy with subagents still takes a message as an idle one does.

## [0.18.1] - 2026-12-13

### Security

- MCP `crew_spawn` fails closed when it cannot identify the calling session (#85). The child's
  permission ceiling comes from its parent session, so a caller with no session (no
  `CLAUDE_CODE_SESSION_ID` and no live session behind the MCP server's parent process) used to
  spawn uncapped, `danger` included; it is now refused with `cannot identify the calling session;
  refusing to spawn`, the refusal is audited and nothing starts. An identified caller stays capped
  at its own mode. `ccs crew spawn` from a terminal (the owner) is unchanged. Caller identity over
  MCP never reports the `cli` origin any more: an unidentified caller is `unknown`.

## [0.18.0] - 2026-12-13

An ATTACHED column (#58): where each terminal attached to a background session runs.

### Added

- ATTACHED, right after WHERE in `ccs list` and the picker: where each `claude attach` client of
  a live background session runs, placed by process ancestry like an interactive session
  (`iterm`, `vscode`, `tmux:<server>`, `?` when no rule matches), each place once and joined
  with `+`; `-` for nobody. The picker cuts it to 12 characters and dims `-`; the card says
  `attached iTerm (pid 64658), tmux:cc (pid 1234)` or `attached nobody`, and the preview title
  shows it.
- `attached: [{"pid", "where"}]` on every session row, in the shared model only: `ccs list
--json`, MCP `list_sessions` and every per-session MCP result's `session` carry the same
  content. `[]` for nobody, `null` when the clients cannot be read.
- One `ps -o args=` per listing finds the clients (none when no background session is live). An
  unreadable read gives `?`/`null`, reports the `attach clients` source and makes `list` exit 2.

### Changed

- WHERE is unchanged. `send`'s and `restart`'s "attached elsewhere" refusals name where each
  client runs (`another terminal is attached to demo (iTerm, pid 64658)`); the gate still reads
  the clients afresh at action time, with the same matcher as the listing
  (`process_tree.attach_clients`).
- The clients ccs itself runs to type into a session (`send`, `heal`) are never counted as
  attached: each is noted in `~/.local/state/cc/attach/` (client pid → the ccs pid running it)
  while it runs, so a concurrent `send` is not refused because of another one. An entry counts
  only while that ccs is alive and is the client's parent in `ps`; a dead one's entry is deleted.

## [0.17.0] - 2026-12-13

### Added

- Delegate work with `ccs crew spawn` and MCP `crew_spawn`, with limits, permission ceilings, workspaces, briefs and audit events.

## [0.16.0] - 2026-12-13

tmux by default (#13, PR 4 of 4).

### Changed

- **`[new] backend` defaults to `"tmux"`**: `ccs` and `ccs new` start sessions in ccs's tmux
  server. Without tmux on PATH they start on bg, with a note. `--bg` or `[new] backend = "bg"`
  keeps the old behaviour. MCP `new_session` still defaults to bg, and keepalive always runs on
  bg: the supervisor's fresh start and a bg session's `restart --fresh` now ask for bg explicitly,
  whatever the default.

### Fixed

- Trust outside a git repo: claude records `hasTrustDialogAccepted: false` for a folder it opened
  through a trusted parent, and opens it again without asking. ccs read that `false` as
  "untrusted" and refused the next `resume` or `move` there (on either backend). The nearest
  ancestor's entry now decides unless the folder's own entry is `true`; a git repo still needs
  its own.

### Added

- `tests/test_live_tmux.py`: tmux → bg → tmux → bg round trips with the real claude and tmux
  (`make test-live` with `CCS_LIVE_ACCOUNT` and `CCS_LIVE_DIR`; it skips where they are missing).

## [0.15.0] - 2026-12-13

MCP parity by construction (#59): one row model and one serializer feed the `ccs list` table, the
picker, `ccs list --json`, MCP `list_sessions` and every per-session MCP result.

### Added

- `ccs list --json` and MCP `list_sessions` rows gain `ref` (the ID column), `repo` (the REPO
  column, worktree-aware), `worktree` (the card's worktree/folder line) and `age_s` (AGE, in
  seconds). Every column and card line is now a field.
- `stop_session`, `send_message`, `heal_session`, `resume_session`, `new_session` and `peek`
  return the session's `list_sessions` row, read after the action, as `session`, and that
  re-read's unreadable `sources` (`{}` when every source answered). `peek` adds `phone_link` (or
  null). `ccs peek --json` gives the same shape.

### Changed

- `core.COLUMNS` is the one column spec: the table's and the picker's headers and cells come from
  it, reading `Row` fields only. The table and the picker look the same as in 0.14.

### Fixed

- A per-session MCP result's `backend` no longer disagrees with `ccs list`: it was guessed from
  the session's kind (`bg` for any background session), where `ccs list` shows where `resume`
  starts a stopped managed one (`tmux`, say).

### Deprecated

- The top-level `id`, `session_id`, `name`, `cwd`, `account` (with `[accounts]`) and `backend`
  of the per-session MCP results (and `peek`'s `state`) are now copies of `session.*`, kept for
  one release; read `session.*`. The top-level `backend` is now the listed one too.
- `core.Peek.as_dict()` (0.10's peek shape, without the session row) is kept one release for
  API compatibility; use `Peek.result(row, sources)`.

## [0.14.0] - 2026-12-13

Faster startup and completion without Python on every TAB (#45).

### Added

- `~/.cache/ccs/init.zsh` (`$XDG_CACHE_HOME/ccs/init.zsh` when set): static zsh completion for
  `ccs`, `cc` and each `cli_alias`, generated from the Typer command tree. Commands, options and
  paths complete in zsh alone; only session, account, pool, keepalive and `code_dir` values call
  ccs (Typer's protocol). A `cli_alias` completes as `claude`. Every run that syncs the
  `cli_alias` shims writes it, by the same rules, atomically and only when its text changes; its
  first line is `# ccs <version>`. `.zshrc` sources it: see the usage page.
- `ccs shell-init` prints the same text to stdout.

### Changed

- `import agent_sessions.cli` no longer imports the MCP server (fastmcp, mcp): `ccs mcp` imports
  it when it runs, so every other command starts several times faster (`ccs --version`: about
  1.4 s to 0.2 s measured on the Mac). A test keeps `mcp`/`fastmcp` out of the CLI's imports.

## [0.13.0] - 2026-12-13

### Added

- Crew lineage in managed session records, listings, the picker, `ccs crew tree`, and MCP `crew_tree`.
- Caller identity detection and doctor checks for lineage cycles and orphan parents.

## [0.12.0] - 2026-12-13

`move` between backends (#13, PR 3 of 4). The default stays bg.

### Added

- `ccs move SESSION --to tmux|bg` (and `ccs tmux SESSION`, `ccs bg SESSION`): stop a session cc
  manages where it runs and resume the same conversation on the other backend, keeping its id,
  name, folder, launch options and account. Under the conversation's lock; refused for keepalive
  and unmanaged sessions, and mid-turn or attached unless `--force`. The start's checks (identity,
  trust, tmux answering) run before the stop, so a refusal leaves it running; a stop that fails
  puts the recorded backend back; an interrupted move leaves it stopped and resuming on the new
  backend, which `ccs resume` finishes.
- `ccs resume --tmux|--bg`: start a stopped managed session on that backend from now on.
- MCP `move_session(session, to)`, and the picker's **alt-m** (asks first).

### Fixed

- A tmux launch writes the folder's trust explicitly before claude starts: an interactive claude
  recorded its own untrusted entry for a folder trusted through its parent, and the next resume
  was refused (found validating 0.11.0).
- `new`, `resume`, `stop` and `send` print a tmux session's conversation id instead of an empty
  `()`.

## [0.11.0] - 2026-12-13

The tmux backend, opt in (#13, PR 2 of 4). The default stays bg.

### Added

- `ccs new --tmux` (or `[new] backend = "tmux"`): the session runs in cc's own tmux server
  (`[tmux] socket`, default `agents`, one server for every account), in session
  `agents-<first 12 hex of its uuid>`, whose pane runs claude itself through the hidden
  `ccs _exec [--account NAME]`, which rebuilds the account's environment inside the pane. cc mints
  the conversation id (`--session-id`), the pane keeps a failed claude's last screen
  (`remain-on-exit failed`), and the start counts once claude lists that pane's pid under the id.
  RC evidence is the one link on the pane's screen and a `state=connected` line newer than the
  launch. `--bg` keeps today's behaviour; without tmux on PATH a configured tmux falls back to bg.
- On tmux: `attach` (`tmux attach`, `switch-client` inside the server, a refusal inside another
  server unless `--nest`), `stop` (SIGCONT, SIGTERM, the wait, then the dead pane), `peek`
  (`capture-pane`), `send` and `rename` (bracketed paste, refused while a client is attached),
  `restart` (a stop and a resume in a new pane) and `resume`. `heal` is bg-only and says so.
- In cc's panes Ctrl+Z detaches the client (to the agents view under a ccs attach) instead of
  suspending claude; other panes on the server keep Ctrl+Z.
- `ccs list` shows tmux sessions with BACKEND and WHERE `tmux`, and keeps a stopped one listed
  from sessions.json (the picker's WHERE says `→tmux`); completion, the picker preview and its
  keys, the agents view and MCP all reach them. MCP `new_session` takes `backend` (default bg).
- `ccs doctor`: the agents server (answers, managed sessions per account, external claude panes),
  a cc pane that died, one on the wrong account, one suspended by Ctrl+Z, and which claude
  version the running sessions run.

### Changed

- Every launch drops `CLAUDE_JOB_DIR` with the other variables that name the calling session: an
  interactive claude that inherited it took the calling session's name.
- The legacy tmux reader skips cc's own server.

## [0.10.0] - 2026-12-13

Foundations for a tmux backend (#13, PR 1 of 4). The default and every session stay on bg.

### Added

- `~/.local/state/cc/sessions.json`: one record per conversation uuid cc manages (backend, folder,
  name, full launch options, `since`, and `account`/`chosen_by` with `[accounts]`, written once).
  It replaces `started.json`, which is folded in on first use (entries for one uuid naming two
  accounts become a `conflict` record every lifecycle command refuses) and then only read. An
  unreadable file is reported, never read as "no sessions", and refuses every lifecycle command.
- `core.observe(uuid)`: where a conversation runs (bg, outside cc, stopped, or cannot tell), read
  fresh from its account's `claude agents --json --all` and `ps`, never from a file.
- A BACKEND column in `ccs list` (`bg`, `ext`; for a stopped managed session, where `resume`
  starts it). `ccs list --json` adds `backend`, `managed` and `bg_id`; MCP results add
  `session_id` and `backend` (and `account` with `[accounts]`).
- `ccs doctor` reports sessions.json: readable, conflict records, records with no job or
  transcript left, accounts no longer configured (replacing the `started.json` line), and a
  keepalive record that would not resume on bg.

### Changed

- `stop` (CLI, MCP, the picker, `restart --fresh`, the supervisor) waits until the process is
  gone from `ps` and claude lists no pid for it, and fails closed ("cannot verify", exit 3) when
  it cannot tell. `adopt`'s SIGKILL is followed by the same wait.
- Every start (`new`, `resume`, `adopt`, `restart --fresh`, the supervisor) first checks that the
  conversation is not running anywhere and refuses when it cannot tell. A resume of a
  conversation with a background job is always bare (`--resume <uuid>`).
- A resume that comes back as a **copy** under a new id is stopped by its own id and reported with
  both ids; nothing is recorded or bound for it (0.7.1 bound it instead). The supervisor's next
  resume brings the original back.
- One lifecycle lock per conversation uuid (`locks/<uuid>.lock`), held by `new`, `resume`, `stop`,
  `restart`, `adopt`, `send`, `rename`, `heal` and the supervisor, from the check that it is not
  running until its record is written. The creation lock is held only while `new` picks a name
  (and a fork's or a transcript's); never inside a uuid lock.
- `adopt` takes only sessions cc does not manage.
- `restart --fresh` passes the session's full launch options (its record's, else the job's saved
  flags minus identity flags), not only permission, model, agent and effort.
- The debug file is `<uuid>.debug.log`; a job started before 0.10 keeps its `<id>.debug.log`.
- `ccs list` and resolution show one row per conversation: an ended job and a live process of
  the same conversation are one row, the live one, and the job's short id still names it.
- Claude's `--tmux` is refused in `-- ARGS` like the other flags cc sets itself.

## [0.9.0] - 2026-12-13

### Added

- `cli_alias` on `[accounts.NAME]`: a command on PATH per account. `cli_alias = "cc2"` makes
  `cc2 ARGS` run `ccs claude --account sub2 ARGS` (identity check and account environment as
  always), through a two-line `sh` shim that execs ccs by its absolute path. An alias is a safe
  command name, unique across accounts, and not `ccs`.
- Every ccs run keeps the shims in sync with the config: missing ones written, changed ones
  rewritten (atomically, mode 0755), ones no longer configured removed, nothing written when
  nothing changed. They go beside the running ccs, or in the new `[accounts] shim_dir`; without
  `shim_dir`, a ccs whose directory is off PATH (the uv tool venv `ccs mcp` runs from) writes
  none, and `ccs mcp` never syncs. Only a file of exactly a shim's three-line shape is rewritten
  or removed; anything else is a collision, reported in one line on stderr while the command runs
  on. A stale shim is removed only when it names this config file and execs this ccs (or a ccs
  that is gone), so another install or another `HOME` never sweeps it.
- `ccs account aliases` lists each alias, its account, status and shim, and warns when PATH does
  not find a shim or finds another command first; `--check` changes nothing and exits 3 when
  anything is out of sync.
- `ccs account ls --json` and MCP `accounts_status` carry each account's `cli_alias`.

### Changed

- `shim_dir` is reserved as an account name, like `default` and `share`.

## [0.8.1] - 2026-12-13

### Fixed

- The picker's cursor stays on the same session across a reload (#37). Every key that reloads the
  list (stop, restart, heal, send, rename, keep, f5, alt-a, alt-0…alt-9) first tracks the session
  under the cursor (`track-current`), and fzf runs with `--id-nth=2`, so it finds that session by
  its ref in the new list. Verified by hand against fzf 0.74.2: a plain reload keeps the cursor's
  row number, so a row coming or going above it (a stopped session hidden, a reordering) moved the
  cursor to another session. Needs fzf 0.71+ (`fzf --version` is checked once per picker); an
  older fzf keeps today's behaviour. The tracking is one-off, so typing a query still filters as
  before. A session that leaves the list (stopped, with stopped sessions hidden) puts the cursor on
  the row that took its place.
- Copy (alt-y) and open (ctrl-o) say what they did: `copied the phone link: …` (or `copied the
id: …`) and `opened <folder>`, shown for a second before the list comes back, without waiting for
  enter.

## [0.8.0] - 2026-12-13

### Added

- `new` starts each session in its own git worktree by default (#30). When DIR is in a git
  repository and not already under `.claude/worktrees/`, cc passes `claude --worktree NAME`, so
  Claude creates `<repo>/.claude/worktrees/NAME` on a fresh branch `worktree-NAME`. NAME is the
  session's name made safe for a branch, with `-2`, `-3`… when that worktree or branch exists.
  `new` notes the path, and `--explain` says whether a worktree is used and its name.
- `[new] worktree = "auto" | "never"` (default `"auto"`) and `ccs new --no-worktree`. `-w NAME`
  still names the worktree.
- MCP `new_session` follows the same rule; its `worktree` argument takes `"auto"`, `"never"` or a
  name.
- `ccs doctor` lists the worktrees under `.claude/worktrees/` (of repos sessions ran in) that no
  live session runs in, with clean or dirty and commits ahead of `main`. Removal stays manual.

### Changed

- REPO in `ccs list` and completion shows the repo's name for a session in a claude worktree, not
  the worktree folder's; the picker card labels the path `worktree`.
- Trust for a linked git worktree is checked and granted on its main checkout, as Claude itself
  does (verified against claude 2.1.311: a worktree of a trusted repo opens even with an explicit
  `false` for the worktree). `resume` of a worktree session no longer asks to approve the worktree.

### Unchanged

- Keepalive sessions (the supervisor's fresh starts), `adopt`, `resume` and `resume --fork` never
  get a worktree, and nothing outside a git repository changes.

## [0.7.1] - 2026-12-13

### Fixed

- The supervisor no longer leaks a keepalive session on every restart (#35):
  - **Debug-log rotation.** Claude rotates a session's `--debug-file` at 10 MB, which renamed
    cc's `pending-*.debug.log` symlink and left `<id>.debug.log` frozen, so the bridge read
    `unknown` (`rc ?`) and the supervisor kept respawning and restarting. `ccs list`, `heal` and
    every supervisor tick now put the live file back under `<id>.debug.log`, keeping the old one as
    `<id>.debug.log.1`.
  - **Resumes that come back as a copy.** A resume by uuid that claude brings back under a new id
    is now taken as the resumed session (and bound), instead of failing with "stopped right after
    starting" and leaving the copy running. The copy's `<id>.debug.log` links to the original's.
  - **Leftover copies.** Each tick, the supervisor stops any live background session with the
    bound session's account, name and folder that is not the bound one, and logs it.

## [0.7.0] - 2026-12-13

### Added

- `[trust] auto` (default `false`) (#33). With `true`, cc trusts every folder for Claude Code
  without a `~/.config/cc/trusted-dirs` entry, for `new`, `resume`, `adopt`, keepalive restarts
  and the MCP tools. Each grant is noted as `trusted <dir> for Claude Code (auto)`, and nothing is
  written to trusted-dirs. Trusting a folder lets that repo's hooks, MCP servers and settings load
  unasked, which is why it stays opt-in.
- `**` in trusted-dirs: a whole `**` segment matches any number of folders, zero included.
  `~/code/**` approves `~/code` and every folder and worktree below it; `/**` approves everything.
  `*` still matches within one folder name.

### Changed

- A `**` line already in trusted-dirs covers more than before: it used to match like `*` (one
  folder), and now matches any depth, so check existing `**` lines.

## [0.6.0] - 2026-12-13

### Added

- A picker key for every session verb (#24), so most session work happens without leaving it:
  ctrl-x stop and ctrl-r restart (each asks y/N first), alt-h heal, ctrl-s send, alt-e rename,
  alt-k keepalive on/off, alt-p peek in `less`, alt-y copy the phone link (else the id), ctrl-o
  open the folder, ctrl-alt-f fork, ctrl-alt-a adopt (asks first), alt-n new session in the same
  folder, alt-a show or hide stopped sessions, alt-1… one account's sessions (alt-0 all; with two
  or more accounts), and f5 reload. Fork, adopt and new end the picker and attach to the new
  session, as enter does; the others run inside fzf (`ccs _key`) and the list reloads after any
  that changes it (`ccs _lines`). The keys work in `ccs list` and in the agents view. A picker for
  a SESSION left out binds only peek, copy, reload, help and the preview toggle.
- `?` shows every key in the preview pane (again: the session). Without a preview, the header
  lists every key.
- `[picker] keys` rebinds a verb (`keys = { stop = "alt-s" }`) or unbinds it (`""`). An unknown
  verb, a key bound twice, or one of the picker's own keys (enter, esc, alt-0…alt-9) is a config
  error.

### Changed

- ctrl-x (stop) no longer ends the picker: it asks, stops, and reloads the list. Stopping a
  keepalive session from the picker is refused with `ccs stop`'s message.
- The issue's ctrl-h, ctrl-p, ctrl-e, ctrl-f, ctrl-a, ctrl-n, ctrl-y and ctrl-k are fzf's own
  (backspace, moving, editing the query), so heal, peek, rename, fork, adopt, new, copy and
  keepalive use the nearest free keys (alt-h, alt-p, alt-e, ctrl-alt-f, ctrl-alt-a, alt-n, alt-y,
  alt-k).
- The header reads `enter attach · ^X stop · ? keys` (ctrl-/ still toggles the preview).

## [0.5.0] - 2026-12-13

### Added

- `ccs new DIR` completes the folders directly under `[new] code_dir` whose names start with the
  word typed, the names a bare DIR resolves to (#12). A word with `/`, or starting with `~` or
  `.`, or matching nothing there, gets the shell's ordinary path completion. `code_dir` comes from
  the same config `new` reads; completion lists that one directory and runs no git. A name
  that also exists in the current directory is left out, since `new` would use the local one.

## [0.4.0] - 2026-12-12

### Added

- The agents view (#27). When ccs attached you (`attach`, `ccs`/`new`, `resume`, enter in the
  picker), it now runs `claude attach` as a child instead of exec'ing it. Claude's Ctrl+Z detach
  exits that child, and ccs shows its picker as an agents view: every session, with the cursor on
  the one just left. Enter attaches the selected session (resuming a stopped one), ctrl-x stops
  it and stays in the view, and esc returns to the shell. A failed action is printed and the view
  comes back. While `claude attach` runs, ccs ignores SIGINT and SIGQUIT.
- `[attach] view` (default `true`). With `false`, or without fzf, ccs exec's `claude attach` as
  before.

### Changed

- The picker's pointer is `▶`; fzf 0.5x+ draws its gutter with `▌`, so every row looked
  selected. The key help in the header is shorter (`enter attach · ^X stop · ^/ preview`), so it
  fits beside the preview.

## [0.3.0] - 2026-12-12

### Added

- A SESSION argument left out of `attach`, `stop`, `peek`, `send`, `heal`, `restart` or `resume`
  opens the picker for it on a terminal with fzf. `resume` offers every stopped session and
  transcript, however old; the others offer live background sessions. The header says what enter
  does. Without a terminal or fzf it is a usage error, as before. `ccs send` on a terminal with no
  MSG asks for the message instead of waiting on stdin.
- `[picker]` in `config.toml`: `height`, `preview`, `preview_window` and `options` (extra fzf
  options, shell-quoted, applied last).
- Completion per command, with descriptions: live sessions for `attach` and the like, stopped
  ones for `resume`, interactive ones for `adopt`, each shown with its state, account, repo and
  age. Ids are offered when a name is missing or shared, or when you start typing one. Account
  names complete for `--account` and the `account` commands, pools for `--pool` and
  `account use`, keepalive entries for `keep`.

### Changed

- The picker draws aligned columns under a header, with short state and place words (`● idle`,
  `bg`, `vscode`, `rc✗`), the ACCOUNT column with several accounts, and its key bindings in the
  header. Its preview is a hidden `ccs _preview` command: a live background session's screen as
  `ccs peek` renders it, or a card (state, place, account, folder, id, last prompt, and what enter
  does) for any other session. It used to run `claude logs`, whose raw terminal codes fzf cannot
  draw, and failed for sessions outside cc.
- fzf runs with cc's own options and `[picker]` only: `FZF_DEFAULT_OPTS`,
  `FZF_DEFAULT_OPTS_FILE` and `FZF_DEFAULT_COMMAND` are removed from its environment.
- The picker needs fzf 0.42 or newer. When fzf fails (an older fzf, a bad `[picker]` option) cc
  prints its error and exits 1, instead of quietly doing nothing. The preview runs the same ccs as
  the picker (`python -m agent_sessions`), never another `ccs` on PATH.

## [0.2.1] - 2026-12-12

### Fixed

Review findings on 0.2.0's accounts. Only multi-account mode changes; without `[accounts]` nothing
does.

- `restart`, `heal` and the supervisor respawned a session without the identity check, so after
  a re-login the new process could bill a login the check would refuse. Every respawn now runs
  the check first.
- `restart --fresh` and the supervisor's restart stopped the session before checking its
  replacement, leaving it stopped on a refusal. The check now comes before the stop.
- MCP `stop_session` accepted any `started.json` record of the conversation. The record must now
  name the account the session runs on (a record with no account means the home account).
- An id matching sessions on two accounts was resolved to the first one. It is now refused.
- `adopt` chose a name unique on its own account only. Names are now unique across accounts, as
  for `new`.

## [0.2.0] - 2026-12-12

### Added

- Several Claude subscription accounts (issue #14, first milestone). `[accounts]` in
  `config.toml` names Claude Code config directories; exactly one (`config_dir = ""`) is the home
  account, your existing `~/.claude` login. Accounts are isolated: conversations, transcripts and
  memory are never shared; only configuration (`settings.json`, `CLAUDE.md`, `keybindings.json`,
  `agents`, `skills`, `commands`, `plugins`, the `share` list) is linked from `~/.claude`. With no
  `[accounts]` table nothing changes.
- `ccs account add NAME --config-dir DIR` (the directory and its links; config.toml is never
  edited), `account login NAME` (Claude's own `claude auth login --claudeai` as that account),
  `account status NAME [--repin]`, `account ls [--json]`, `account relink NAME`.
- An identity check before every launch with accounts: `claude auth status --json`, in the
  launch's environment and folder, must report a claude.ai login in the account's directory whose
  fingerprint (a hash of email and org, the only thing stored) matches the pinned one. Credential
  variables such as `ANTHROPIC_API_KEY` refuse a launch by name; `--settings` needs
  `--force-settings`.
- Choosing the account of a new session: `--account`/`--pool` > `ccs account use` (the default
  override, `--for`/`--until`/`--clear`, in `~/.config/cc/overrides.toml`) > the repo's `.cc.toml`
  > `[repos]` > `[accounts] default`. `ccs new --explain` says which rule won. A pool takes its
  > first account that passes the identity check.
- A session keeps its account for life: resume, attach, stop, peek, send, heal and restart use the
  session's own account, `started.json` records it, and `resume --account OTHER` is refused.
- `ccs list` shows an ACCOUNT column, `--account` filters, and the footer names the override and
  any account that cannot launch; `--json` rows carry `account`. `ccs doctor` checks every
  account. `[[keepalive]] account` (default: the home account) pins an entry to one account.
- MCP: `account`/`pool` on `new_session`, `account` on `resume_session` (refused unless it is the
  session's own), and the tools `accounts_status`, `set_default_override` and
  `clear_default_override`.

### Changed

- `ccs mcp install` takes `--account NAME` or `--all`: the registration is per account.

## [0.1.1] - 2026-12-05

### Fixed

- `ccs adopt` (and the `--all-legacy` drain) stopped a session and only THEN found that `claude
--bg --resume` refused its folder ("Workspace not trusted"), leaving the conversation stopped.
  `adopt` and `resume` now check workspace trust before they stop or start anything: a folder
  listed in `~/.config/cc/trusted-dirs` is granted first, and an unapproved one is refused with the
  session still running. The drain records that refusal as `pending: …` in the manifest, so
  `--retry` takes it once the folder is approved.

### Added

- `--trust` on `ccs adopt` and `ccs resume` (and `trust` on the MCP `resume_session` tool): approve
  the folder in trusted-dirs and pre-accept workspace trust, as `ccs new --trust` does. Off by
  default: unlike `new`, these act on a session someone already started.
- An opt-in end-to-end test (`CC_E2E=1`, marked `live`, never in the gate): a real `claude --bg`
  through `ccs new` in a trusted scratch repo, listed by `ccs list` with Remote Control `ok`, then
  stopped and deleted.

### Changed

- The MCP tools no longer return Claude's raw `status` and `state` words, only cc's normalised
  `state`. Claude reports an idle session waiting for its next message as `state: blocked`, and an
  agent reading `list_sessions` told the user a healthy session was stuck. `list_sessions` now
  explains what each `state` means. `ccs list --json` keeps the raw fields for debugging.

## [0.1.0] - 2026-12-04

### Added

- First release of agent-sessions.
- `ccs new`: `claude --bg --remote-control --name …` in a directory (a path, a name under
  `[new] code_dir`, `owner/repo` or a git URL), workspace trust pre-accepted, a per-session debug
  file `<logdir>/<id>.debug.log`, and an honest outcome: started, RC pending or RC connected (the
  bridge's `state=connected` line plus the phone link from `claude logs`). Raw `claude` flags cc
  sets itself are refused.
- `ccs attach`, `ccs stop`, `ccs list --plain/--json [--all]` with the normalised STATE (idle,
  busy, waiting, shell, stopped, failed, dead, unknown) and an RC column from the debug file, and
  `ccs claude …` passthrough. Shell completion offers live session names and ids.
- `~/.config/cc/config.toml`: `[new]`, `[list]`, `[logs]`, `[supervise]` and `[[keepalive]]`
  entries, each of which must name `key` and `permission`.
- MCP: `list_sessions`, read-only.
- The registry (spec §6): interactive sessions placed by process ancestry only (`VS Code
(external)`, `iTerm (external)`, `tmux:<server> (legacy)`, `Unknown (external)`), never by
  environment variables; legacy tmux servers read from `$TMUX_TMPDIR`/`/private/tmp/tmux-<uid>`
  with a 2 s timeout each and `cannot read` as a state of its own; transcripts of sessions cc did
  not start (head and tail bytes only, cached on path/mtime/size) listed as `stopped` with
  `--all`; every source's read status in `list --json` and `doctor`.
- `ccs resume [NAME|ID]`: bare `claude --bg --resume <uuid>` keeps the id and the saved options;
  `--fork` starts a copy with new ones; a transcript gets cc's full flags. Several stopped
  sessions sharing a name are listed with their ids; a removed directory is refused.
- `ccs adopt NAME|PID`: warns, confirms (`--yes`), stops exactly that pid (its start time is
  checked before every signal: SIGCONT, SIGTERM, SIGKILL after 10 s) and resumes its uuid with
  Remote Control on. Refused mid-turn unless `--force`. `--all-legacy --manifest FILE` writes the
  manifest first, skips busy sessions, and `--retry` takes them later. tmux is never touched.
- `ccs list` on a terminal is an fzf picker (enter attaches or resumes, ctrl-x stops, preview =
  `claude logs`); `--plain` keeps the table.
- `ccs doctor`: versions, the daemon, each source's status, unknown status values, keepalive
  pins and saved flags, a `cc` shadowing `/usr/bin/cc`, Claude sessions left in legacy panes.
- `ccs peek NAME [-n 40] [--raw] [--json]`: the session's screen from `claude logs`, rendered
  through pyte, with the parsed view. A `Couldn't read logs …` answer (claude exits 0 for it) is
  an error, never a blank screen.
- The view parser v1 (`agent_sessions/claude/view.py`): the input box and whether it is empty,
  an idle prompt, a turn in progress, a permission prompt, shell mode; anything else is
  `unrecognised` and refuses every action that types.
- `ccs send NAME [MSG] [--wait-idle SECS] [--as LABEL] [--no-enter] [--force]`: the gate (idle or
  busy only; waiting, shell, stopped and unknown refused with the reason; keepalive sessions and
  sessions with another terminal attached refused unless `--force`), then a private `claude
attach` pty: wait for a recognised prompt, require an EMPTY input box (never cleared), type as
  a bracketed paste, Enter, confirm (input empty again and the status busy, or the text shown as
  queued), Ctrl+Z. Exit 3 when typed but not confirmed.
- `ccs rename NAME NEW`: `/rename NEW` through the send gate; refused for keepalive sessions.
- MCP: `peek` and `send_message` (no wait, no force).
- `ccs supervise` (hidden; launchd runs it): one instance (`supervise.lock`), a 15 s tick over every
  `[[keepalive]]` entry, each bound by `key` to a session id in `~/.local/state/cc/keepalive.json`
  (an unbound entry is bound once to the live session of its name; afterwards only the id counts).
  Health from the entry's own debug log, this generation only. The heal ladder: respawn when idle
  and unattached; wait while busy (up to 10 min); type `/remote-control` through the send gate
  when a terminal is attached; after two failed respawns, restart per the entry's mode. Stopped,
  retired or dead sessions are resumed with the ported backoff (30 s to 15 min); the first tick
  after a boot resumes every entry. Timings ported unchanged (60 s after a start, 90 s after
  wake, offline waits). `supervise.log`, `supervise-state.json`.
- Locks: a lifecycle lock per session (`locks/<id>.lock`) around every stop, restart, respawn,
  resume, heal and adopt; a creation lock so two resumes make one session; `stop --force` writes
  the pause flag before stopping a keepalive session, and the supervisor re-reads the flag after
  taking the lock.
- `ccs heal NAME` (healed only on a fresh heartbeat, else exit 3), `ccs restart NAME [--force]
[--fresh]`, `ccs keep NAME [on|off]`, `ccs stop --force`. `send`, `rename` and `doctor` now
  judge keepalive sessions by their binding, never their name; `doctor` reports the supervisor's
  last tick.
- `ccs mcp` serves the full agent-facing tool set over stdio, each a thin layer over the same core
  function the CLI calls: `list_sessions`, `new_session` (never attaches), `resume_session` (bare,
  detached, never a fork), `stop_session` (only sessions cc started, never a keepalive one, no
  `confirm` argument), `peek`, `send_message` (the send gate with no override), `heal_session`,
  `keepalive_status`, `version`. A refusal reaches the agent as a tool error with its reason.
  `ccs mcp install` registers it: `claude mcp add -s user cc -- <abs path>/ccs mcp`.
