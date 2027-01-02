# ccwho

Which Claude Code session needs you, and what is it about.

```
16 sessions: 2 blocked · 12 stopped · 2 busy
usage  ant:work 5h 42%↓/60% ↻15:30 · 7d 12%↓/30% ↻Thu21:00

webshop-7a       s071  NEEDS YOU   ✳ Fix the gate       Bash: run the gate        4d
webshop-18       s012  busy        ◐ Landing page       Edit: index.html         23h
acme-desktop-08  s040  STOPPED     ✳ Commit and push    Bash: git push           10d
```

No daemon, no hooks, no tmux, no config. Reads only what Claude Code already writes
to disk. The engine is stdlib Python; only the live list needs a library (Textual),
and `uv` fetches that for you.

On a terminal, `ccwho` opens the **live list**: every session, what needs you at the
top, the harness's own recap under each row, and Enter to go to its window. Piped,
or with options, it prints the table above.

## Install

macOS, Claude Code, and iTerm2 or Terminal.app (see [Terminal.app](#terminalapp)).
ccwho also goes to sessions in [Rex](#rex).

```sh
brew install lukaso/ccwho/ccwho
ccwho setup
```

`brew upgrade ccwho` takes you to the newest release. Brew brings `uv`, which the
live list runs under.

To work on ccwho itself, run it from a clone instead - the engine hot-reloads, so
edits show up in a running list:

```sh
git clone https://github.com/lukaso/ccwho ~/projects/ccwho
ln -s ~/projects/ccwho/ccwho.py  ~/.local/bin/ccwho
ccwho setup
```

`ccwho setup` does the rest once, and says what it did: the `ccwho://` link
handler, the autosave job, the usage statusLine and the [directory's two skills](#sessions-that-ask-each-other)
in each config dir where you run claude (it shows the change and asks first), the iTerm2 hotkey window, and the Accessibility
permission the hotkey needs to reach you from another app (asked for when setup runs
directly in an iTerm2 window, not in tmux: macOS gives it to the app setup runs in). It writes nothing on a
machine that cannot work, and a second run changes nothing that is already right.
At the end it opens the live list: add `--no-list` to stop that. Add
`--no-hotkey` to add no hotkey window (it does not remove one), and `--yes` to skip
its questions.
`ccwho doctor` checks the same things later, read-only. The iTerm2 steps apply only
while you use iTerm2 - it runs, or ccwho's hotkey is installed; otherwise setup and
doctor say "not used" and what to do to add it ([Adding iTerm2 later](#adding-iterm2-later)).

## Terminal.app

ccwho runs in Terminal.app as it does in iTerm2 - the table, the live list, `setup`
and `doctor` - and knows the sessions in Terminal.app's tabs:

- a row in a Terminal.app tab has a window to go to, and Enter (or `ccwho open`)
  brings that tab to the front;
- a new window - to attach a background session, or to reopen one - opens in the
  app the session was last in; with nothing to say which, in the app ccwho runs in,
  else in one that runs (iTerm2 first, [Rex](#rex) last), else in iTerm2 if it is
  installed, else in Terminal.app;
- `ccwho save` records which app each session was in, and `restore --open` reopens
  each in that app.

A tab's first process is the `login` Terminal.app starts on its tty, so which tabs
it shows is read from `ps`, like iTerm2's panes - no Apple Event.

**The Automation prompt.** The first time an app asks Terminal.app something, macOS
asks you whether that app may control Terminal. Allow it. Which app that is: the
terminal ccwho runs in, or ccwho-jump.app for a click on a link.

- In the background, the list and its commands ask Terminal.app only for its tab
  names (the title Claude Code gives a tab, never the text on its screen), and only
  while a Claude Code session runs in one of its tabs. The autosave job never asks
  it.
- To bring a window to the front, to open a new one and to restore, ccwho asks it
  because you asked for that.

If you did not allow it, the rows show no tab names and ccwho cannot bring a tab to the front:
System Settings > Privacy & Security > Automation, then the app that asked, then
Terminal. `ccwho doctor` says so, and how long ago, from what the list's last ask
found - doctor asks Terminal.app nothing itself, so after you allow it, it reads
the same until the list asks again.

ccwho never starts an app by asking it something: a background ask first checks,
inside the same script, that the app runs.

**Known limits.**

- `restore --open` opens each Terminal.app session in a new window. After a restart
  Terminal.app also reopens its old windows at a bare prompt, so you get both
  ([#30](https://github.com/lukaso/ccwho/issues/30)).
- Each ccwho process asks each app for its tab names at most once a minute while it
  answers, again 30 s after an ask that failed, and 10 minutes after an ask it did
  not answer in 2 minutes (doubling to 2 hours while it stays stuck; `ccwho doctor`
  says when). Several open lists and commands ask more often
  ([#31](https://github.com/lukaso/ccwho/issues/31)).
- The hotkey window is an iTerm2 feature.

### Adding iTerm2 later

Install iTerm2, start it, then run `ccwho setup` again directly in an iTerm2 window
(not in tmux): it adds the hotkey window and asks for the permissions it needs - macOS
gives Accessibility to the app setup runs in, and it is iTerm2 that needs it. There is nothing to undo
first. From then on `ccwho doctor` checks the iTerm2 steps too.

## Rex

ccwho runs in a Rex pane, and a session in a Rex pane has a window to go to: Enter
(or `ccwho open`) shows its Rex session, tab and pane, and brings Rex to the front.
In a tab of several panes Rex can give the focus back to the pane it was on before: ccwho
watches for half a second once the window is there, and asks for the pane again.

**Turn on Remote Control in Rex: Settings > General.** Rex refuses to show a pane or
open a tab for another program without it, and only you can turn it on. While it is off,
ccwho says so and nothing moves. ccwho asks Rex with Rex's own command line tool, not by
Apple Event, so macOS shows no Automation prompt.

A new window - to attach a background session, or to reopen one - is a new tab in the
session Rex shows. ccwho opens it in Rex when the session was last saved there, or when
nothing says where it was and you run ccwho in Rex.

**After a restart, each session goes back into its own pane.** Rex brings back your tabs
and panes, each with the id it had, and a save records the pane of each session. So
`ccwho restore --open` (`o` in the list) types each session's own start line into the pane
it was in, in the same tab and split. Only into a pane with a shell at its prompt, and
only when one saved session names it. Any other session gets a new tab. ccwho never types
a line a second time: when Rex does not answer, the line may have been typed, and it says so.

**If you use account tokens, let ccwho start the sessions.** Rex resumes Claude Code by
itself, with plain `claude`. (For Codex it has a rule too, which acts once Codex reports its
threads to Rex: in Rex 1.0.1 most do not.) It keeps the session's `CLAUDE_CONFIG_DIR`, but not a
`CLAUDE_CODE_OAUTH_TOKEN`: a session on a token's account then runs on the wrong one
("On the account it was on", below). `ccwho setup` offers to stop that when you use Rex and
a session ran on a token. It says when it does not know how some were started: ccwho will hold
those. It shows the change, asks, and adds two lines at the end of Rex's
config file (`~/.config/rex/init.lua`, or where your `REX_CONFIG` or `XDG_CONFIG_HOME` says):

```lua
rex.set("resume.trust.claude", false)
rex.set("resume.trust.codex", false)
```

They are for Claude Code and Codex only. Rex still starts the other programs it can resume (Pi,
a program with a rule of yours). Each pane of those two comes back as a shell in its folder,
and `ccwho restore --open` starts the sessions, each with its own command. Rex checks the new
file before it replaces the old one, and the old one is kept beside it. ccwho leaves a config
with an error, or with a rule for Claude Code that you made or changed, as it is, and a Codex
rule of yours too. With `CODEX_HOME` set it leaves the second line out: the autosave job reads
`~/.codex` only. To undo it,
remove the lines and run `rex config reload`. Where plain `claude` is right for every session,
nothing is changed. When that is so no more, the list and `ccwho doctor` say it. With Rex's
resume on, `restore --open` opens what Rex did not bring back.

Until Rex resumes a session, nothing shows that it will, and a session resumed twice has
two processes on it. So ccwho reopens no session for 60 seconds after Rex's server starts,
and leaves one it last saved in Rex alone while Rex does not run. It says what to do, and
how long to wait. It waits with Rex's resume off too: it cannot see that from outside.

**Rex brings back your tabs and panes, but opens one window.** So the list notes each
Rex window as you work: which tab it shows, and where it is. After a restart it says how
many are missing, and `ccwho restore --windows` opens those again, each with its tab, in
its place. The list says it once a session runs in Rex again. `ccwho restore --open` does it after the sessions. It closes and moves no
window that is there. Rex decides the width in the end. Both need Remote Control and
Accessibility, as below. The notes are in `~/.ccwho/rex-windows.json`.

**Known limits.**

- After a restart, open Rex before you restore. A session you moved into Rex after the
  last save (one is made every 15 minutes) is still saved under the app it was in before:
  while Rex does not run, ccwho cannot know that Rex will resume it.
- **With several Rex windows, the right one comes to the front only with Accessibility.**
  Rex raises none of its windows for another program. ccwho does it through macOS, if you
  turn on the app ccwho runs in under System Settings > Privacy & Security >
  Accessibility: Rex Server for a list in Rex, iTerm for one in iTerm2, ccwho-jump for links.
  That lets every program run in that app control your Mac, so ccwho never asks for it.
  A window on another desktop is found too, and macOS goes to that desktop.
  A tab that no window shows comes back in the window it was last open in, and that
  window changes to it. Rex does not say which that was, so the list notes it
  (`rex-tabs.json` in `~/.ccwho`, or `$CCWHO_DIR`), and a jump does too. When that
  window is closed, or has another session now, or nothing was noted (you changed the
  tab while no list was open, or its title has changed since), it is the window of
  its session that is in front.
  Without it, Rex shows the session in the window you used last, and ccwho says to look
  in Rex's main window - and, for a tab pulled out of it, to click Go to Window there.
  One Rex window with tabs needs none of this.
- A session in Rex's quick terminal is not brought to the front. ccwho says where it
  is, and you open the quick terminal.
- The rows show Claude Code's own title, not the name of the Rex tab.
- The hotkey window that `ccwho setup` adds is an iTerm2 feature. In Rex, run `ccwho`
  in the quick terminal, and give that a shortcut in Settings > Interface. `q` hides the
  quick terminal, and the list starts again, from the code on disk, when the shortcut
  shows it. `Ctrl+Q` ends in the shell. So does `q` when Remote Control is off, or when
  the quick terminal has a second pane or tab: Rex hides all of it or nothing.

## Why

Agent view and every third-party fleet tool show you a session **name**. When your
sessions are auto-named `webshop-7a`, `webshop-d6`, `webshop-be` — two of them
sometimes identical — the name tells you nothing, and switching tools does not fix
it because it is a data problem, not a display problem.

`ccwho` shows what each session is about: its title and Claude Code's own recap -
and, with → or `ccwho show`, the **last thing you actually said** to it, pulled from
its transcript.

## ccwho and herdr

[herdr](https://github.com/herdrdev/herdr) is for the same problem: many agent
sessions, and which one needs you. It is a terminal multiplexer, like tmux: your
agents run in herdr panes, and herdr owns their terminals. ccwho does not run your
agents: they stay in your usual terminal windows. To know their state, ccwho only
reads - what Claude Code writes, `claude agents --json`, `ps` and `lsof` - and, for a
process that may be stuck reading its input, takes a one-second `sample` of it.
It acts only when you ask: it brings a window to the front, kills processes after it
shows you the list, and reopens sessions after a reboot.

Compared with herdr v0.9.3 and [its docs](https://herdr.dev/docs/), on 2026-10-02.

| Area | herdr | ccwho |
|---|---|---|
| Sessions it sees | Only agents in its panes | Claude Code sessions in any terminal and from every config dir, [`claude --bg` sessions](#background-sessions) and [SDK sessions](#started-by-a-program). Open Codex threads, in the live list |
| Agents | Claude Code, Codex, Cursor, OpenCode, Grok, Copilot CLI and more | Claude Code. Codex: its open threads, their processes and its usage |
| How it gets state | It reads the bottom of the pane screen and the terminal title, and compares them with rules. It shows `blocked` only when a known approval, question or permission prompt is on screen. The Claude hook tells herdr which session runs in the pane, for resume; it does not report state | It starts from Claude Code's own status (`claude agents --json`) and corrects it from the transcript: a tool call with no answer, the last line of a finished turn, turn-end records. It also reads the process tree ([what actually needs you](#what-actually-needs-you), [busy, but the turn is over](#busy-but-the-turn-is-over)) |
| States | blocked, working, done (not seen yet), idle, unknown | NEEDS YOU, ASKED YOU, FINISHED, STUCK, STOPPED, busy, running, program. FINISHED: a turn ended, nothing runs under it, and you have not gone to the session from the list since. The live list puts it in NEEDS YOU |
| What a row tells you | The state, the agent, and the workspace and tab names. A config line adds the agent's terminal title. Scripts and plugins can add fields | Live list: state, name, title, age, ports, account (with two or more Claude accounts), and Claude's recap with its age (with no recap, the last tool call; under MORE RESULTS, the message that matched). → adds the last thing you said and what Claude said last. `ccwho ls` shows the last tool call, or the question it asks |
| Go to a session | Click an agent in the sidebar, or use the Goto picker (`prefix+g`), which filters agents by state | ⌥/ opens the list from any app (an iTerm2 hotkey window). Enter brings the session's window to the front, or opens a window that attaches a background session. A Codex thread too, when a terminal shows it ([finding the window](#finding-the-window)) |
| Client closes or SSH drops | Processes keep running in the herdr server | Closing ccwho does not touch the sessions. If the terminal app quits or SSH drops, the sessions in it end, as without ccwho. `claude --bg` sessions keep running |
| Reboot | Saves the layout and the directories a few seconds after each change, and restores them. With the herdr integration installed, resumes Claude (`claude --resume <id>`), Codex and other supported agents. Also keeps up to 48 older layouts (at most one per 15 min) to restore by hand | A launchd job saves every 15 min and keeps 20 saves. `restore --open` types the resume line into the panes that iTerm2 restored; other sessions open in a new window, and sessions that Claude Desktop or a program ran stay where they ran. `restore --check` says whether each saved session that `--open` would reopen can be reopened ([save / restore](#ccwho-save--restore---a-reboot-stops-being-a-one-way-door)) |
| Processes and ports | Not built in | `ps`, `ps --port`, `kill`, `clean`. It shows which session started each process ([processes and ports](#processes-and-ports)) |
| Stuck work | Not built in | Finds a wait loop on a task that has ended (`until grep …; do sleep …; done`) and stdin readers that can never end, and gives you a box to kill them ([busy, but the turn is over](#busy-but-the-turn-is-over)) |
| Old sessions | Not built in (the `memex` plugin searches transcripts) | `ls`, `show` and the live list's `/` search an index of every transcript in `~/.claude`, in the `CLAUDE_CONFIG_DIR` ccwho runs with, and in the dirs you list in `~/.ccwho/roots` (Claude Code keeps 30 days by default); `/` also greps what was said ([finding an old session](#finding-an-old-session)) |
| Usage limits | Plugins (`herdr-agent-usage`) | 5h and 7d use for each account used in the last two weeks, with pace and age, after `ccwho setup` adds its statusLine. Also Codex's ([subscription usage](#subscription-usage)) |
| Agents control agents | Yes. With the socket API and CLI, an agent can open panes, send prompts, read output, wait until another agent is blocked, and show notifications | No. An agent cannot send a prompt to a session or read its screen. It can read the state of every Claude Code session with `ccwho ls --json`. When an agent runs `kill` or `clean`, they take only what its own session started. An agent stops no session |
| Remote machines | Yes: several SSH hosts in one window. A phone works through any SSH client | No. Local Mac only |
| Platforms | macOS, Linux, Windows; any terminal | macOS. It lists sessions in any terminal; only iTerm2, Terminal.app and Rex windows can be brought to the front |
| Extensions | Plugin marketplace, more than 1,400 plugins | None |

## The live list

```
ccwho                         # on a terminal
⌥/                            # from any app, after `ccwho setup`
```

| key | does |
|---|---|
| ↑ ↓ / `j` `k` | move |
| Enter | go to the session's window - or give it one (see below). On a Codex row too, when a terminal shows the thread; for one in VS Code or the ChatGPT app it says where the thread runs, and a parked one stays parked. On a row that says `· no window` and has a tty that no terminal app shows, Enter says it has no window and nothing comes forward: a finished turn (△) still drops to STOPPED, because you have seen it; a question (▲) stays in NEEDS YOU and a parked row stays parked, as after a jump that failed. A `· no window` row with no tty gets a window (`claude attach`), as a background session does. When the session you went to in NEEDS YOU (with Enter or a click) stops needing you - a finished turn (△) you looked at drops to STOPPED (a Codex row or one with no window too), a question (▲) you answered turns busy, or you ended it - the highlight stays in NEEDS YOU, on the session that was under it (the one above when it was the last; in a search, the next one the search shows), so the next Enter goes on to the next session that needs you; with no other session there to see, it goes with the session. Once, and only while the highlight stays on it: after an arrow key (also while its window opens) or a jump that failed, and for a session you go to under PARKED, STOPPED or a search's MORE RESULTS, the highlight goes with the row as with any row, so Enter goes where you look |
| click | a click on a row goes to the session; a click on the `\ /` at the row's right edge opens its brief |
| → | the brief: what it was working on, and the processes it started - ↑ ↓ still move between sessions under it |
| → again | into the brief, as in Finder's column view: ↑ ↓ move between its values, Enter copies one, ← back to the list. In a window too narrow for both, the brief covers the list: there → goes straight in, and one ← closes it |
| ← / Esc | back |
| `/` | search every name a session has, plus what it is about - and `:3000` finds the session holding that port. Ended sessions it finds show after the running ones, under ENDED (not those a program started), found as `ccwho ls` finds them: type any part of the id a `claude --resume <id>` line printed. Enter on one reopens it in a new window, in its own folder. Half a second after the last key it also greps what was said in each session - your prompts and Claude's replies, not what tools printed or what Claude Code stores there (any case; every word in the same session; a word finds its forms too, `wake` finds woke, woken and waking) - and lists the sessions only that finds under MORE RESULTS, last: the closest first, each row showing the message that matched. The frame of the search box says whether that grep still runs (a spinner) or is done (✓ and how many more it found) |
| `p` | every process agents started, grouped: each session and open Codex thread, left behind, Codex, not sure. The keys go to the first process: ↑ ↓ move, Esc or ← goes back |
| `a` | every account on the usage line, to name one: who each is - its whole hash, email or Codex limit - and which open sessions spend it now. ↑ ↓ move; Enter, or a click, opens the name box for it. There Enter names the account, an empty name removes its name, Esc closes; then you are back in the accounts, on the one you named. With two or more Claude accounts, `c` or a click on its line turns [Compact at limit](#compact-at-limit) on or off. A click on an account in the usage line opens its name box at once |
| `x` | on a process (after `p`, or in a Codex thread's brief): kill it and what runs under it. On the left-behind heading, or a click on the left-behind line: clean what ended sessions left. A box lists everything the kill takes first - see [ccwho kill](#ccwho-kill-and-ccwho-clean---you-see-the-list-then-you-decide). The footer says what `x` does on the current line |
| `x` | on a session row: a box of what fits it - its stuck loop or reader first, with why, then all its processes, then a stop for a background session. In the box: `l` the stuck items, `p` its processes, `s` stop. On a row with a stuck loop or reader (a STUCK row, or one that also needs you), a click on `[kill stuck process…]` opens the kill box about the stuck items alone: what each is, why it can never end, that the session keeps running - `y` kills them, and what the kill did stays in the box |
| `z` | park the session: you keep it, but not now. A box asks why (Enter parks, Esc parks nothing; the note may stay empty), and the row moves to a quiet PARKED group with your note as its second line. A click on `[park]` on a row with a question for you (▲) opens the same box; a finished turn (△) does not show it, as Enter or a click on it moves it to STOPPED; `z` still parks it. The highlight stays in the group the row left, on the next row (the one above when it was the last), so Enter goes on to the next session that needs you; with no other row there, or when the row stays where it is (under MORE RESULTS in a search), it stays on the parked row. The park ends when the session writes a new turn (on a question for you, when it asks you something new: a turn that a peer, a finished task or a subagent started does not end it), when you go to it (Enter or a click that brings its window forward or gives it one, or Enter on an ended one, which reopens it), or with `z` on the parked row - then the row is as if it was never parked. Notes are kept in `parked.json` in `~/.ccwho` (or `$CCWHO_DIR`), so they outlive a restart, which text left unsent in a prompt box does not. A Codex thread parks too, once its turn has ended - a question, a finished turn or a stopped one; not while it says "waiting?", as its turn is still open. Enter on one that a terminal shows goes there and ends the park; on another it says where it runs, brings nothing forward, and it stays parked. Not on a busy row (its next turn would end the park), a program's (a `codex exec` thread too) or an ended one |
| `o` | a menu of every save, newest first, with how many of its sessions run now and how many it would reopen; the last save before the restart is marked. Running sessions, and those Claude Desktop or a program ran, are left alone |
| `r` | restart the list |
| `q` | quit. In Rex's quick terminal: hide it - the hotkey opens a new list ([Rex](#rex)) |
| `Ctrl+Q` | quit to the shell, there too |

The second line of every row is the **recap** Claude Code writes into the
transcript itself (`away_summary`), always with its age: one session's newest recap
was 2 days and 23 turns old, and a recap without its age reads as the current state.

The first line names the session: its short id, then its **name** (`webshop-72`),
whole wherever the line can hold it - it is the address another session sends a
message to, and a cut name is no address. The title says what it is about, and it
is what gives way, down to nothing, before the name or the age does. A session with
no name shows its project there. A renamed session's name no longer starts with
its project, so the project follows in the dim part of the line, where there is
room for it. A session of 200k or more says its size there too, and while it
waits, the minutes its prompt cache has left (`640k ⧗19m`, amber when it runs out
soon - see [a large session's cache](#a-large-sessions-cache)); the title gives way
for it, and where even that is not enough, it goes whole.

**Copying.** The list takes the mouse, so dragging over it selects nothing for
iTerm2 (hold ⌥ while you drag for iTerm2's own selection). Instead, each value in
the detail - the id, project, title, recap, what it opened with, what you said,
what it said, the tty, pid, name, cwd, session id and the `claude --resume` line -
lights up under the mouse, as what you can click on the list does: a left click
copies it, whole even where the pane shows it cut, and the status line says what
it copied, and leaves the keys where they were. The keys do the same: → a second
time, ↑ ↓ to the value, Enter; while the keys are in the brief, the one light is
theirs and the mouse moves nothing. What you paste is what the pane shows,
without the terminal codes a session printed. Labels and progress steps copy
nothing.

It notices a session start needing you within a second, by stat-ing transcript
files - no program is started for that - and does a full scan every 20 seconds.
While sessions write, a change waits until 5 seconds after the last scan ended:
on a busy fleet the writes come every second or two, and a scan for each kept
most of a core busy.
When no scan has read the fleet for a minute and a half, an amber line at the top
says since when: `not updated since 14:02 (3 min)`.
Collection runs in a worker thread, because `claude agents --json` can take 30
seconds when it is unhappy and a list that freezes when you reach for it is the
problem this exists to solve.

**The hotkey.** `ccwho setup` adds an iTerm2 hotkey window running the list, on ⌥/
by default (`ccwho setup --hotkey option-w` to change it: `option-slash`, `option-space` or `option-w`). A hotkey is only global if
iTerm2 had Accessibility when it registered the key; setup asks for it, and says
when iTerm2 must be restarted for it to take. `q` closes the window, and the key
opens the next one at the size it had: `q` writes its columns and rows into the
hotkey profile, and setup keeps them. If the list stops on an error, the window
stays open until you press Return, and the error is also kept at the end of
`crash.log` in `~/.ccwho` (or `$CCWHO_DIR`), readable only by you; the newest 20
are kept.

If the hotkey stops working after a crash, an app has probably left macOS Secure
Input on, and then no global hotkey works. The live list (click iTerm2, or run
`ccwho`) and `ccwho doctor` both name the app. The fix is always the same: lock
the screen (Ctrl+Cmd+Q) and log back in. iTerm2's own Secure Keyboard Entry is
not reported: iTerm2 holds Secure Input only while it is in front.

### Background sessions

A session started with `claude --bg`, or sent to the background from agent view,
runs under the Claude Code daemon with no window at all. Enter on one opens a new
window running `claude attach <short id>` - in the app the session was last in -
and the row blinks while it opens. When a pane already runs `claude attach` for it -
by its id, its name in any case, or a part of its name that no other background
session has - that pane is its window, and Enter goes there.
It is never resumed: `claude --resume` on a running session starts a second process
on one transcript.

`claude attach` takes the **short** id - the 8 hex that `claude agents` lists - not
the session UUID. Given the UUID it says `No job matching`, about a session that is
running fine, while `--resume` correctly refuses it: every way in fails and the
session looks lost.

To end one: `claude stop <short id>` (the conversation is kept, and `--resume` works
after), or `claude rm <short id>` to delete it. `ccwho stop <id>`, or `x` then `s` in
the list, does the same stop, and asks first. The session keeps the directory it
was started in wherever you attach from; `--resume` uses the directory you are in.

To take one out of the background - an ordinary session in a pane, not under the
daemon: stop it, then `claude --resume <session id>` in that pane, in its directory.
In an attached pane, ← goes back to agent view and Ctrl+Z to the shell; the session
keeps running either way.

### Codex threads

An open Codex thread is a row in the live list: `Title (codex) · 3m · VS Code` - its
name, its age, where it runs (its terminal, as `s030`, or VS Code, the ChatGPT app), its
folder and its ports. A thread is open while a Codex process holds its lock file;
for its row ccwho reads only `session_index.jsonl`, the first line of its transcript
and its last turn. Its state: ASKED YOU, FINISHED or "waiting? (maybe an approval)"
(a turn quiet for 2 minutes on a tool call - Codex writes no approval request, so
ccwho cannot tell which) - all in the NEEDS YOU group - busy, STOPPED, PARKED (`z`
once its turn has ended - a question, a finished turn or a stopped one - until its
next turn or `z` again), or, for a `codex exec` thread, program under PROGRAMS.
Enter goes to the terminal that shows the thread, as for a Claude Code session: the one
where codex was started as `codex resume <thread id>`, or the only codex in the thread's
folder, when it began before the thread and nothing else open can be the one: no other
thread typed in a terminal there, and no codex anywhere that can show a thread of another
folder (`-C`, `resume` with no open thread's id, `fork`, `agents`). When that is not sure, and
for a thread in VS Code or the ChatGPT app, Enter says where it runs: ccwho cannot bring
those windows forward. `x` kills its processes, after the usual box; end the thread where
it runs. `ccwho ls` and `--json` list Claude
Code sessions only.

`ccwho save` also keeps each thread that a terminal shows, and `ccwho restore --open` starts it
again as it does a Claude Code session: in the pane it was in, with `codex resume <thread id>` and
the model, profile, sandbox and approval options it was started with.
`--dangerously-bypass-approvals-and-sandbox` is not kept: give it again yourself. After the
terminal is gone Codex's own server can still hold the thread; ccwho then starts it. It does not
when another app has the thread, or when the open threads could not be read. Nor while another
codex runs in a terminal: `/new` and `/resume` change the thread a codex shows, and nothing tells
ccwho. So restore before you start a new codex; for one it leaves, ccwho prints the line to type.
After `/new` in a pane that was started as `codex resume <thread id>`, the save keeps the first
thread. A thread whose terminal is not known is not saved, and the save and the restore say how many.

## Sessions that ask each other

One session can find another by its role and ask it, with no help from you. ccwho
only says who is there. Claude Code's own `SendMessage` carries the message, to the
session's name.

```
$ ccwho ls --named
NAMED
  coo  idle  532k cold  suppliers, staff, costs
    now: Company details for the bank
  crm  not running      customers, deals
OTHER SESSIONS
  app-1a  busy  640k ⧗19m  Root certificate check (12m)

To ask one, use SendMessage with its name.
```

`ccwho ls --named <words>` narrows it: every word in a line's name, purpose, now line or
title. `ccwho ls --json` has the same data in each record: `purpose`, `now` (the session's
now line), `you` (true on the caller's own session) and `running`. A role with a purpose
and no session is a record of its own: `sessionId` null, `kind` `role`, `running` false,
`ended` null, and `errors` code `not-running` (`running` null and `not-read-whole` when a
source of sessions could not be read). A role whose terminal parked a job (ctrl+b) runs:
its record has its own `sessionId` and `running` true, and `--named` shows it as
`running (its terminal shows a job)`. `--named` takes no `--needs-you` or `--all`. `ccwho directory` is gone: it says to use these, and
exits 2.

To make a role: type `/name coo` in that session, and then `/purpose suppliers, staff,
costs`. After `/name`, the session's next reply suggests a purpose line. `/purpose` with
no text prints the line, and suggests one if there is none.

| Line | Who writes it | Kept by | When it goes |
|---|---|---|---|
| purpose | You, with `/purpose`, or `ccwho purpose --session coo "..."` from a terminal | The exact name | When you remove it with `""`. It stays over a resume, another account and `/clear` |
| now | The session itself, with `ccwho now`, when a problem starts or changes | The session id | At `/clear`, which gives a new id. Files older than 30 days are removed |

A session with no name of yours has a now line only, and its title shows until it
writes one. `/purpose` there answers "Name it first".

The purpose line also shows in the brief of a running role: `ccwho show`, and the
list's detail pane, where a click copies it. `ccwho ls` shows it in the role's title
column, and `ccwho ps` after the role's name (`coo · Runs the company`). `ccwho show coo` goes straight to the
running session with that exact name, as `open`, `kill`, `stop` and `ls` do (see
`ccwho open`). Any other word is a search.

`ccwho setup` offers two skills, `directory` and `purpose`, for each config dir where
you run claude. It shows them and asks. A no is not remembered, and `ccwho doctor` does not call it
a fault. A skill of that name that ccwho did not write is left alone. The skills' descriptions
are what make a session use all this: each session reads them in its skill list.
A change of the wording changes how sessions behave, so measure it again, with
`--disallowedTools=SendMessage,ListAgents`: a throwaway session sees your real sessions
and will message them.

What it costs:

- Each record is one tool call in that session, and that call reads the session's whole
  context from its cache.
- A message starts a turn in the session that receives it, and that session's account pays.
  So a row shows the size and cache state of a large session. Waking a large cold
  session costs much more, and the skill tells sessions so.
- `ccwho ls --named` is `ccwho ls`: the same scan, so the state and the titles are what
  the list shows.

What it does not do:

- `not running` shows only when both sources of sessions were read whole. If not, the row
  says `unknown (session list incomplete)`, the top of the list says that it is
  incomplete, and it exits 4. ccwho starts nothing. `ccwho open <name>` does not
  find an ended session by its name ([#51](https://github.com/lukaso/ccwho/issues/51)).
- A session whose account is at its limit may not answer, and nothing says so yet
  ([#52](https://github.com/lukaso/ccwho/issues/52)).
- `SendMessage` reaches the sessions of one config dir. A session in another one is listed,
  and a send to it may fail. A session in another permission mode holds a message for your
  approval. In default mode, Claude Code also asks you before a session first uses the skill.
- A rename leaves the old purpose behind, as `not running`. `ccwho purpose --session old ""`
  removes it.
- A line is one printable line of 120 characters at most, and an agent can set only
  its own. Other sessions read it as data, but a page that misled one session can
  still put 120 characters in front of the others.

## Subscription usage

```
usage  ant:work 5h 42%↓/60% ↻15:30 · 7d 2%↓/30% ↻Thu21:00  │  ant:1a2b 5h expired ↻Wed09:10 · 7d 67%↑/40% ↻Mon17:00 (2d ago)
```

One dim line under the header, one entry per account read in the last two weeks: the
machine login by the name in its email (`ant:work` for work@…; more of it when two
names clash), a `CLAUDE_CODE_OAUTH_TOKEN` by the first 4 hex of its fingerprint. An account stays when no session spends it any more - switch accounts and
the one you left is still there, with its age - and leaves two weeks after its last
reading. `5h 42%↓/60%` is 42% of the 5-hour budget used with 60% of the 5 hours
gone: `↓` (green) is on pace, `↑` (red) is faster than time passes. `↻15:30` is when
the window resets; a reset more than a day away says its day too (`↻Thu21:00`), and
its day alone when the line is short of room - a window at 100% last. The used number
turns yellow at 80% and bold at 95%. A window past its reset says `expired`; a window
whose newest reading is older than 15 minutes says how old, and an entry whose windows
have all expired ends with the age of its newest reading. With two or more Claude accounts on
the line, each row ends with the account it spends, in the line's own words (`· ant:work`; `?`:
no reading yet), and the entry of the selected row's account is bright. The same line
and tags are in the live list and `ccwho ls`, and each session's own status bar
shows its entry. In the live list, while a token account has no name, the line says
`· a to name` after the first one, where it has the room: `a`, or a click on those words,
opens the accounts to name one.

Where it comes from: Claude Code hands a statusLine command the rate limits of the
account the session spends. `ccwho setup` offers to add `ccwho statusline` in each
config dir where you run claude yourself - it shows the change and asks - and
`ccwho statusline` records one small file per session in `~/.ccwho/usage/`. ccwho
never logs in. A token account is named by a hash of the token: Claude Code does not
pass the token to the statusLine, so `ccwho statusline` reads it from its claude
process's environment and keeps only the hash. A session reports after its next
reply - including sessions that were already running when setup added the line
(measured: they reload the settings). `ccwho usage` lists every account seen in the last
two weeks, by the name the usage line gives it (`ant:work`, `oai:codex`), and
`ccwho usage name` takes that name too; `ccwho usage name <id> <label>` gives one a name. A name is at most 16 characters
wide and holds no `:`. A name that another account on the line has is refused, and so is
another account's hash or email name; `ccwho usage name <id> ""` removes it. `ccwho ls`
says the name at once, the live list at its next scan (at once when you named it there,
with `a`), and a session's status bar after that session's next reply, when Claude Code
draws the bar again. A
`~/.ccwho/accounts.json` that is not valid JSON is refused, not written over.
`ccwho setup --no-usage` turns it off again: the line goes, Codex's entry with it, once no
running session spends an account on it.

For a script or an agent, `ccwho ls --json` and `ccwho show --json` give each session's
account: `account` (the name the usage line gives it), `accountId` (`login:<uuid>` or
`token:<hash>`, the id `ccwho usage name` takes) and `provider` (`anthropic`, or
`openai` for a Codex thread). `ccwho show` prints it as `account   ant:work`,
the words the table's tag and the usage line use. When `account` is `null`, `errors.account`
says why and what to do: see [For scripts and agents](#for-scripts-and-agents).

Codex has an entry too, after the Claude accounts, named by its limit:
`oai:codex 7d 69%↑/60% ↻Sun08:00 (42m ago)`. It is kept two weeks after its last reading, the same
as an account, a Codex thread open or not. ccwho reads it from Codex's own transcripts - the
`rate_limits` of their `token_count` events - with no app-server and no credential, and it
never parses what was said. A selected Codex row makes the entry of its limit bright: the
limit of the last 5-hour or 7-day reading in its transcript. `ccwho usage` lists it, and
`ccwho usage name oai:codex <label>` names it.

`ccwho usage --json` names each account as the session records do: `account`,
`accountId` and `provider`, with `id` (what `ccwho usage name` takes), `kind`, `email`,
`age`, `five_hour` and `seven_day`. `sessions` lists the running sessions that spend it
now, each as `{"sessionId": ..., "name": ...}` - the same map `ls --json` reads; `null`
when that is not known (usage is off or could not be read, or for Codex the open threads) - and
`seen` counts the sessions it was seen in over the last two weeks. A Codex limit is no
account: its `accountId` is `null`, and its `sessions` are the open threads whose
transcript names the limit. When the running sessions or the open Codex threads could
not all be read, it says so on stderr and exits 4.

## Finding an old session

```sh
ccwho ls                   # the table
ccwho ls hotkey            # every session matching - running or ended
ccwho ls hotkey --all      # ...including sessions a program started
ccwho show hotkey          # what that session was working on
```

The live fleet is fifteen sessions; the disk holds a month of them (1,480
transcripts, 1 GB, measured 2026-09-19). `ls` and `show` search a small index in
`~/.ccwho/` that reads only what was **appended** since last time - transcripts only
grow at the end, so (inode, size, offset) is enough to resume. The first build
stored pasted logs whole and came to 177 MB; entries are now capped, since you
recognise a line by its front.

In the live list, `/` searches the same index: the ended sessions it finds show
under the running ones, under ENDED (ten at most, the heading says how many). Half a
second after the last key it also greps what was said - your prompts and Claude's
replies. The first search after the list starts reads every transcript once and keeps
what was said in memory; a later search reads only what was appended. Until the grep
is back, the bottom edge of the search box turns a spinner and counts the sessions it
has read (`searching the conversations ⠹ 40 of 125`). Then it says what it found
(`✓ searched the conversations: 3 more`, or `nothing more`), that it could not search
them, or that they did not answer in a minute. A narrow box shows a shorter form
(`searching ⠹ 40 of 125`, `✓ 3 more`). Sessions only that finds show last, under
MORE RESULTS (ten at most), the closest first: most of your words in one message, then
a message of yours before one of Claude's, then the words as you typed them, then
running before ended, then the newest. Each of them shows that message, its age and
who said it, in place of the recap.

A word also finds its forms, from the word to its forms: `wake` finds wakes, waking,
woke and woken; `merge` finds merging. Not the other way: `woken` finds only "woken",
and `coding` does not find every "Claude Code" - type the word itself. This holds in
`ls` and `show` too.

## ccwho doctor

```sh
ccwho doctor          # ok / BAD per dependency, and the line to run when BAD
ccwho doctor --json
```

It exists because iTerm2's own Claude Code integration stopped working and nothing
said so: its hook had been dropped from `~/.claude/settings.json` by another tool's
rewrite. Every dependency ccwho has can fail that quietly - an autosave job loaded
but not run since Tuesday, a link handler calling a copy of ccwho that was deleted -
so each gets a check. Read-only by design: a tool that rewrites another tool's
config without asking is how that happened in the first place. The live list
shows the first fault on its warning line, and looks every 5 minutes. It leaves
out three checks that `ccwho doctor` makes: the start words (a history without times), Accessibility (that check is also
macOS's request for it, and the list does not ask for a permission unasked) and
iTerm2's own status hook (ccwho does not need it).

After the Mac wakes or starts, doctor gives the autosave job 17 minutes to run -
one 15-minute timer window, and 2 minutes more - before it says that the job is
not running. launchd does not run a job for the time that the Mac slept.

Doctor has a Terminal.app line once the list has asked that app. After an ask of iTerm2
or Terminal.app timed out, its line says when ccwho asks again (`asks it again in 7m`).

## Sources

| What | Where |
|---|---|
| session list, status | `claude agents --json`, plus `sessions/<pid>.json` in every config dir |
| the topic | `~/.claude/projects/*/<sessionId>.jsonl` (head + tail read only) |
| the recap | the same transcript, `system` / `away_summary` records |
| old sessions | the index, `~/.ccwho/` |
| the word that started a session | your shell history (zsh with times, fish), read only; kept in `~/.ccwho/starts.json` |
| processes an agent started | the session id in each process's environment (`sysctl`) |
| ports | `lsof -iTCP -sTCP:LISTEN` |
| open Codex threads | the lock files in `~/.codex/thread-writer-locks` (`lsof`), `session_index.jsonl`, each transcript's first line and last turn |
| usage | `~/.ccwho/usage/` (from `ccwho statusline`); Codex's from its transcripts |
| a session's iTerm2 pane (save) | iTerm2, by Apple Event; while iTerm2 is not asked, `ITERM_SESSION_ID` in its process's environment, else the last save of this boot |
| Terminal.app tabs | `ps` (the `login` on each tty); their names by Apple Event |
| stuck work | each task's output file, its wait loop's own `grep`; for a reader: `lsof -U` (its stdin), `lsof` (its other fds), `sample` (its stack), `ps -o time=` (its CPU), for a `codex exec` the end of its stderr file; verdicts kept in `~/.cache/ccwho/readers.json` |

`sessionId` from the agents feed **is** the transcript filename, which is what makes
the topic column possible.

`claude agents --json` only lists the sessions of the config dir it runs under, so a
session started with its own `CLAUDE_CONFIG_DIR` never showed up - measured, 2 of 17
running sessions were missing. Each running `claude` names its config dir in its
environment, and each config dir keeps a small file per live session, so ccwho reads
those as well (read-only: pointed at another dir, `claude agents` writes into it). A
file counts only while its process is alive and is still the same process - its start
time, as `ps` prints it in UTC, must match the one the file recorded. From the
environment ccwho keeps five named variables, the iTerm2 pane id and a hash of an
OAuth token, and drops the rest: it holds tokens, and ccwho's output is read by agents. `ccwho doctor` says if those files stop parsing.

## Processes and ports

Agents start dev servers and leave them running. The port you want is taken, and
the session that did it may not even know. Every process Claude Code starts carries
its session id in its environment (`CLAUDE_CODE_SESSION_ID`; Codex sets
`CODEX_THREAD_ID`), and the mark survives the process being orphaned. macOS hides the environment of its own programs (`/bin/zsh`,
`/bin/bash`, `/bin/cat`, Apple's `python3`), and a Bash tool shell is the user's
shell, one of them: so what runs under a listed live `claude` is that session's
work, mark or not. Once it has left that tree, a process with a hidden environment
is usually not known (unless its command line names the session) - `ccwho ps
--port` names the holder and exits 4 (`:5000 is held by ControlCenter (pid 1190)`).
So ccwho can say who started what:

```sh
ccwho ps                    # every process an agent started, its session, its ports
ccwho ps --port 3000        # who holds :3000 - exit 1 if no agent does, 4 if that is not known
ccwho ps --helpers          # ...including helpers (MCP servers and the like)
ccwho ps --json             # for scripts, and for agents told to clean up
ccwho ps --full             # the whole command line, not the short form
```

`ccwho ps` names a process's session by its name, then its purpose, or its title when
it has none (`coo · Runs the company`). In `ps --json` each process keeps its
own keys - its `pid` is the process's, not the
session's - and names its session as a reference, `"session": {"sessionId": ...,
"name": ...}`, or `null` when no session is known.

The live list and the table (`ccwho ls`) say it in one dim line
each, never louder than what needs you: `agents hold :3000 left behind · :5173 coo` at the top (a session by its name), the
ports on each row, and at the bottom `left behind: N processes` (sessions that have
ended) and `codex: N processes` (processes of a Codex thread that is not open: whether
it still runs cannot be told cheaply, so they are never called left behind). An open
Codex thread is a row, and its processes and ports are its own: `:5173 app (codex)`. A
row's `+N detached` counts its processes that were orphaned (`&`, `nohup`) - the
ones the session reports `idle` over while they run on. In the live list, the bottom
line says `· p to see`, and `p` shows the same list `ccwho ps` prints.

`left behind` is the group a clean-up would kill, so nothing in doubt goes in it.
A process whose session is gone is `not sure` instead when the session list could
not be read in full (the agents list, a session file, a claude's environment, or a
running `claude` that no source lists), when the claude that started it still runs
(`CLAUDE_PID` - after `/clear` a claude keeps running under a new session id), when
it is a `claude` itself or runs under one, or when it runs inside an app or tmux
that an agent opened - the mark is inherited, and the user may work on in there. An app (`….app/Contents/…`) is `not sure` whoever started it: an agent that
opens Docker Desktop has not made Docker its work. Exit 4 means "could not tell": ps
or lsof failed, no environment could be read, or the port's holder could not be read.

What ccwho can and cannot see: the environment is read with `sysctl` and only five
named variables are kept, with the iTerm2 pane id and a hash of an OAuth token - it
holds tokens, and ccwho's output is read by agents.
A command line is printed short: the program, and only the arguments whose place
says they are harmless - flags, file names with a code or config extension, short
words of letters and small numbers before the first flag (`npm run dev`), the value
of `--port`/`--host`/`-m` and the like, `PORT=3000`, a package at `@latest`, a URL's
host; the rest is `…`. A number after any other flag is `…`: after `-P` it is a PIN
as often as a port, and the ports column already shows the ports. It fails closed:
after the first sign of a secret - a password flag (`-a`, `-k`, `--password`, …), a
secret-named word or key (`token`, `DB_PW=`), a header name (`Cookie:`), a program
like `sshpass`, `echo` (its arguments are data), a flag ccwho cannot parse - nothing
more of the line is shown. A command that reads a password
from stdin (`--password-stdin`, `sudo -S`) shows only its program. The same short
form is used for what a session is doing (its command, description or search). One
shape it cannot tell from a word: a password of plain letters placed before any flag
(`mytool hunter`) is printed. `--full` prints the whole line with secret-looking values masked - a best
effort, so it is never the default. macOS hides the
environment of its own system binaries, so a `/bin/sleep` an agent starts carries
no mark ccwho can read; claude, node and Python dev servers do. A server inside a
Docker container is not a host process, and its port belongs to Docker.

## Finding the window

Sessions get lost, not ended. A session can look gone while its process is alive,
attached to a terminal you cannot find among thirty windows - and the title is no
help, because Claude Code renames sessions as the work moves on (one here went
`Rebuild the index` -> `rewrite-the-shipping-rates-table`). Only `sessionId` is
stable.

So every row carries its **tty**, and:

```sh
ccwho open s032           # focus that window
ccwho open 19576          # ...by pid
ccwho open webshop-c5     # ...by name, or a short id
ccwho open vitest         # ...by words of its title
```

One word names a session by one of its own names: its full id, its exact name, the
start of its id (four characters or more), its tty or its pid (not in `kill`, where a
number is a process, nor in `stop`, which takes none). That word is then that
session in `show`, `open`, `kill`, `stop` and `ls` alike: `ccwho kill coo` takes what `coo`
started, also when another session's title says "coordinate". A word that names two sessions
this way (a session named `dead`, and another whose id starts `dead`) is refused with
exit 2. Each one is listed with how the word names it, and the last line gives the id
to type (`name one by its id: ccwho open dead2`; an ended session's whole id); `ls`
lists both. In `ls --json`, a word that names a role or an open Codex thread this way
lists that record only. Only a word that
names no session this way is a search: words of a title or a project, and in `ls` a
role's purpose too (`kill` and `open` never act on what a session wrote about
itself). An ambiguous search lists the candidates rather than guessing, with the same
last line. It goes to the app
whose tab shows that tty: iTerm2 (`tty of session` over its windows) or Terminal.app
(`tty` of each tab), or Rex (the pane whose first process is on that tty). A background session gets a window (`claude attach`). Words
that match no running session are looked for among the ended ones, as `ccwho ls`
finds them, and the one they find is reopened in a new window. A running session
is matched by what the list shows of it; one found only by what was said in it is
listed with the ended ones, never picked over them. Run by an agent, words of a title never
name the agent's own session (its title comes from its own conversation); its name,
id or tty does. A tty
names a running session only, and an id is matched by its start, as a short id is.

### Clickable, without a new UI

The tty column is emitted as an **OSC 8 hyperlink** when stdout is a terminal, so in
iTerm2 (3.x) it is genuinely clickable. Clicking hands `ccwho://jump/s032` to
LaunchServices. A small applet gives the whole URL to `ccwho url`, which finds the
running session on that tty or pid and goes to it as `ccwho open` does. This link
never reopens a session.

```sh
ccwho setup                  # once; builds ~/Applications/ccwho-jump.app
```

The applet is a short AppleScript. It has no Dock icon (`LSUIElement`) and runs no
daemon. To print no links, add `--no-links` to `ccwho ls` or `ccwho restore`. A
terminal that cannot render OSC 8 shows the plain label, so links do no harm.

**On trusting the URL.** A `ccwho://` URL can be handed to the applet by anything on
the machine, so the target is validated against `^[A-Za-z]?[0-9]{1,8}$` before use -
a tty or a pid, nothing else. The applet also swallows failures, because a non-zero
`do shell script` raises a modal dialog. The scheme prefix is checked as well as the
target shape: `https://evil/s032` is exactly as long as `ccwho://jump/`, so without
that check it would slice to a valid-looking target.

## ccwho kill and ccwho clean - you see the list, then you decide

```sh
ccwho kill :3000            # what holds the port, and what runs under it
ccwho kill 4412             # that process and its whole tree
ccwho clean                 # every process tree a session that ended left behind
ccwho kill :3000 --dry-run  # the list only
ccwho kill :3000 --yes      # no question (a script)
ccwho kill 4412 --force     # SIGKILL what SIGTERM did not end
ccwho kill webshop-7a       # what that live session started (its id, name or tty)
ccwho kill 4412 --pid       # 4412 as a pid, not the start of a session id
ccwho stop webshop-7a              # stop a background session; its conversation is kept
ccwho stop webshop-7a --and-procs  # ...and kill what it started
```

Every kill lists each process it takes - who started it and what ccwho doubts
about it ("a claude runs under it", "Chrome is connected to :3000") - and asks.
With no terminal and no `--yes` it prints the list and exits 3. Some things are
never killed, for anyone: a live Claude session, an agent or what runs one,
ccwho itself and the shell that runs it, a process piped to an agent, and a pid
that is now a different process.

Right before each signal ccwho reads the machine again: it signals only what you
confirmed that is still the same process (start time, command, session), one pid
at a time, children first. SIGTERM first; what survives 3 s is named, and
`--force` sends it SIGKILL after the same check. Then it says whether the port
came free.

**Run by an agent** (a Claude Code or Codex session id in ccwho's environment),
ccwho never asks and takes only what that agent's own session started, and
nothing that carries a doubt: `ccwho clean --mine` cleans up after itself.

Exit codes:

- 0: all killed.
- 1: not all killed, or nothing to kill.
- 2: a usage error; several matches; a number that is a pid and also the start of
  a session id; or (with `--yes`, or from an agent) a word that is not its id,
  name or tty.
- 3: needs `--yes`.
- 4: the machine or the session list could not be read. Nothing was killed.
- 130: interrupted before any signal. Nothing was killed.

A `--dry-run` exits as the kill would: 1 when part of the target would be refused.

`ccwho stop` stops only a background session, with `claude stop`; `claude attach`
brings it back. A session started in a window is never stopped: end it there
(`/exit`). A background session attached in a window is stopped, and the question
says it is open there. An agent stops no session. Exit codes:

- 0: stopped.
- 1: not stopped, or not all.
- 2: a usage error; several matches; or (with `--yes`) a word that is not its id,
  name or tty.
- 3: needs `--yes`.
- 4: the session list (or, with `--and-procs`, the machine) could not be read; or
  ccwho could not confirm that the stopped session ended.
- 130: interrupted. If `claude stop` began, the session may be stopped: run
  `ccwho ls`.

A `--dry-run` exits as the stop would.

## ccwho save / restore - a reboot stops being a one-way door

The sessions always survived a reboot. `~/.claude/projects/<slug>/<sessionId>.jsonl`
is still there and `claude --resume <id>` reopens it. What did not survive was
knowing **which** sessions were open, so a fleet of seventeen was unrecoverable in
practice - and the machine therefore never got rebooted. That is how swap reached
**32.4 GB of 33.8 GB used**, which is what suspends every app, and what makes the
timing suites of a project fail their bounds and report a red gate that is really a
red machine.

```sh
ccwho save                 # capture the live fleet
ccwho restore              # ...what was open, about what, how to reopen it
ccwho restore --open       # ...actually reopen them, in their old panes where iTerm2 or Rex restored them
ccwho restore --open --plain  # ...and what is held too, with plain `claude`
ccwho restore --check      # would it restore? run this BEFORE you reboot
ccwho restore --list       # every saved manifest and what it holds
ccwho restore --windows    # open Rex's windows again, each with its tab
ccwho restore --from PATH  # an older manifest
ccwho open <session>       # focus that session, or reopen it if its window is gone
ccwho keep <session>       # the account it runs on now is the right one (--all: for every mark)
```

```
17 sessions to restore (saved Mon 31 Aug 22:28)
 1. webshop  was ttys071
      opened: The nightly build is slow since Monday. Find out why...
      latest: is the new test in the suite? If yes, merge it.
      ASKED YOU: Tell me which and I'll finish it. Or say merge as-is...
      claude --resume a1b2c3d4-1111-...
```

A session that still runs - you ran `ccwho restore` before the reboot - shows
`running now - ccwho open <id>` in place of its resume line: `claude --resume` on a
running session starts a second process on one transcript. One a program runs, with
no window to go to, says `running now - a program runs it`. When ccwho cannot read
all of what runs, it marks the ones it saw, keeps the other lines and says so.

**Both halves, because neither identifies a session alone.** Measured on the real
fleet: `latest` read `/compact`, `go ahead` and `let's try 2-4` for three of the
seventeen, while `opened` read `rebuild the index` for another. Rows are in
dashboard order, so what was waiting on you is at the top and still carries its ask.

**On the account it was on, by your own word.** If you have two subscriptions, you
start some sessions with a word of your own - a shell function, an alias, a script,
`workclaude` say. Resumed with `claude --resume`, such a session spends the other
account. So ccwho remembers the account each session ran on, and the word that started
it, and resumes it with that word: `workclaude --resume <id>`. It does not know what the
word does, and never prints or keeps what it sets.

- **It reads your shell history** to learn the word: zsh's with times, or fish's. A line
  counts only when it was typed just before that very claude started, or names that
  session's id. It keeps the word, and the value of `--model`, `--permission-mode` and
  `--effort`, in `~/.ccwho/starts.json` and in each save - no other part of the line.
  The account is kept as the hash of a token or the path of a config dir.
  `ccwho setup --no-history` stops it and removes the words; `--history` starts it again.
- zsh keeps the times with `setopt EXTENDED_HISTORY INC_APPEND_HISTORY` in `~/.zshrc`.
  bash keeps none that ccwho can use. `ccwho doctor` says what it reads, and how many
  words it has, when you have two accounts or more.
- **Held.** When a session ran on a token account and ccwho does not know the word, or
  the word starts a session by itself, ccwho does not open it. `restore` names it and
  says why; you start it. `restore --open --plain` opens those too, with plain `claude`.
  If your shell's start file exports the only account you have, a token, nothing is held
  once you ran ccwho in a second terminal: plain `claude` reaches it.
- **On another account than before.** A session that something else resumed on the wrong
  account says so in the list, in amber: `home, was work`. Its detail (→) gives the line
  that puts it back, and `keep`: a click, or `ccwho keep <session>`, when the move was
  yours. You moved several? `keep all` beside it, or `ccwho keep --all`, takes every
  mark away at once. Resume it with another word yourself, and ccwho takes that as your
  choice. A mark stays until one of these: it does not go with time.

With one login and no token, nothing is held or marked. ccwho tells accounts apart by
token and by config dir, not by API key. A token you made new counts as another account:
`ccwho keep` removes the mark. If plain `claude` is what reaches it, restores hold those
sessions for 90 days, and `restore --open --plain` opens them. ccwho remembers that you
have two accounts in `~/.ccwho/several-accounts`; if you have only one now, remove that file.

**Back where it was.** A save records the iTerm2 pane each session is in, and that
tab's title. When iTerm2 restores its windows after a restart, it gives each pane
the id it had before - `PTYSession.m` adopts the saved "Session GUID" on window
restoration - so `restore --open` (and `o` in the list) writes each session's resume
line into its own pane, in the same window, tab and split. A pane that came back
with a new id is found by its title instead, but only when exactly one saved session
and exactly one pane have it; the status mark Claude Code puts in front (`✳`, `◐`)
does not count. It writes only into a pane where nothing runs but a shell at its
prompt, and clears a half-typed line there first. Every other terminal session - and
one whose pane closed before the write - opens in a new window, as before. `restore --check`
says how many of the saved panes are open now. A session saved from a Terminal.app
tab reopens in a new Terminal.app window ([#30](https://github.com/lukaso/ccwho/issues/30)),
and one saved from a Rex pane in a new Rex tab ([Rex](#rex)).

The pane comes from iTerm2 when it answers, and from the session's own process when
it does not: iTerm2 puts `ITERM_SESSION_ID=w0t1p2:<pane id>` in every pane it starts,
so the save reads it there - no Apple Event. On 2026-10-03 iTerm2 left one ask
unanswered for 2 minutes and ccwho asked it nothing more for two days; the save
before the next reboot knew the pane of 3 of 12 sessions, and 9 opened in new windows.
Now a save finds the pane of each session whose own process runs in an iTerm2 pane.
One the Claude Code daemon runs (`claude --bg`, shown by `claude attach`) keeps the
pane the last save knew, and one in tmux has none. A stuck iTerm2 is asked again
after 10 minutes (doubling to 2 hours while it stays stuck; `ccwho doctor` says when).

**Not what Claude Desktop or a program ran.** Such a session is not reopened in a
terminal window. `restore --open` names it, with the `ccwho open <id>` that opens it
if you want it; `o` leaves it out of the sessions it would reopen and counts it in
what it says after; `ccwho restore` marks it "--open leaves it"; `restore --check`
names it as `--open` does and does not count it as restorable. On 2026-10-05 a
restore put two Claude Desktop sessions, idle for days, in new iTerm2 windows. A save
made before this version does not record what started a session, and reopens them
all, as before.

**It saves itself.** The reboot this exists for is usually the one you did not plan:
on 2026-09-05 a crash found a manifest five days old. So `ccwho setup` puts
`ccwho save` on a 15-minute launchd timer. The job is rendered from
`com.lukaso.ccwho.save.plist.template` for this machine - its home, its ccwho, the
directory its `claude` is in, because launchd's `PATH` has none of them - and
`ccwho doctor` says when the installed job no longer matches what setup would write.

`StartInterval` fires only while the Mac is awake and never wakes it; a firing
that falls in a sleep is missed, so after a wake the next run can be up to one
interval away (doctor allows for that). Manifests live in
`~/.ccwho/restore/` - under `$HOME`, never a temp dir, since outliving the reboot is
the entire point - and the newest 20 are kept, because a tool built for a full disk
does not get to fill one.

The job's own log, `~/.ccwho/autosave.log`, is bounded the same way: newest
`CCWHO_KEEP_LOG_LINES` lines (default 1000), `keep<=0` meaning no bound rather than
"empty it", rewritten through a temp + `os.replace`. Checked once a day, not once a
run - 96 runs a day need not each rewrite the file to decide it is already short
enough - and always AFTER the save, because `os.replace` leaves the caller's open
stdout pointing at the replaced inode and anything still to print would go nowhere.

**A save that cannot ask must not answer.** Scheduling the save is what exposed
this. `agents_json()` used to return `"[]"` both when claude reported no sessions
and when it could not be reached at all - and launchd's minimal `PATH` has no
`~/.local/bin`, so every timed run found no binary, captured nothing, wrote a
0-session manifest and printed success. At 20 kept, twenty ticks is five hours to
evict every manifest that had anything in it: the tool would have deleted the exact
record it exists to keep. Now an unreachable source is `None`, distinct from a
genuine `[]`; `save` exits 4 and writes nothing, and it names `PATH` as the thing to
check. A working source with nothing open writes nothing either - an empty manifest
has no restore value and can only push out one that has.

### The links resolve when you click them, not when the list was printed

Each project name in `ccwho restore` is an OSC 8 link to `ccwho://open/<sessionId>`,
and the verb is decided against the world at click time:

- running, with a window -> **focus it** (reopening a live session would fork the
  conversation into two processes)
- running, with no window -> **attach it** in a new window, with
  `claude attach` - the same guard, never a second process
- not running -> **reopen it** in a new window
- the live list could not be read -> **do nothing**: an empty list from a failed
  read looks exactly like "nothing is running"
- in neither the live fleet nor any manifest -> say so, do nothing

A new window opens in the app the session was last in (see
[Terminal.app](#terminalapp)).

So after a reboot every link in the list reopens, and ten minutes later the same
link focuses the window it just made. The lookup spans **every** saved manifest,
newest record of each session winning, because a link is clicked from whatever list
is on screen - with 20 kept, often not the newest one.

`ccwho://jump/<tty>` (the tty column) answers "where is this window", which is a
different question the moment the window is gone - and after a reboot every window
is gone, which is exactly when the restore list is what you are reading.

The registered handler forwards the **whole** URL to `ccwho url`, so adding a verb
never means rebuilding the applet. Both targets are pattern validated on the far
side - a session id must be a UUID, a `ccwho://jump` target a tty or pid - because the URL
arrives from LaunchServices and anything on the machine can hand you one. Nothing
unrecognised reaches a verb.

### What it is careful about

The write goes through `os.replace`. A half-written manifest read after a reboot is
worse than none, and a reboot is exactly when a partial write happens; a failed save
leaves the last good manifest intact.

`cwd` arrives from `claude agents --json`, off the machine rather than from us, and
both consumers build a command from it. The shell line quotes it; the reopen path
escapes it into an AppleScript literal, where an unescaped `"` **ends the string and
the rest is parsed as code**, and where backslash must be escaped first or it eats
the quote escape. Both are asserted by checking the payload survives as ONE argument
- a substring check would pass vacuously.

Two of these assertions only exist because the mutation battery caught them passing
for the wrong reason: an empty-topic case that no test covered, and a `keep=0` guard
that was invisible because `found[:-0]` is `found[:0]`. The battery carries a control
cell that must stay green - a run where every cell agrees is a broken harness, not a
result.

## Use

```sh
ccwho                   # the live list (on a terminal)
ccwho ls [words] [--all]  # the table, or every session matching (with options, or piped, `ccwho` is this)
ccwho ls --needs-you    # only the Claude Code sessions the live list puts on top: NEEDS YOU and STUCK
ccwho ls --json         # the rows, for a script, a status line or an agent
ccwho show [<session>]  # what that session was working on; no word, from inside a session: its own
ccwho ls --named [words]  # who is there to ask, and what each session is for
ccwho purpose [--session NAME] [TEXT]  # what a named session is for
ccwho now [TEXT]        # from inside a session: what it works on
ccwho ps [--port N] [--helpers] [--full]  # what agents started, and their ports
ccwho open <session>    # go to it: its window, a window for a background one, or reopen an ended one
ccwho save              # record the live fleet (before a reboot)
ccwho restore [--open]  # list it back, or reopen the windows
ccwho restore --check   # would it restore? before a reboot
ccwho keep <session> | --all  # it runs on another account than before, and that is right
ccwho usage [name <id> <label>]  # usage per account, Codex too
ccwho kill <pid>|:<port>|<session> [--pid]  # a process tree, a port's holder, or what a session started - lists, then asks
ccwho clean [--mine]    # kill what ended sessions left behind - lists, then asks
ccwho stop <session> [--and-procs]  # stop a background session, keep its conversation - asks
ccwho doctor            # is everything ccwho needs in place?
ccwho setup             # install what it needs, once
```

Every command takes `--help` (or `-h`): it prints that command's usage and runs
nothing. An option or word a command does not take is refused (exit 2), never
ignored. So are an option given twice with two values, two modes of `restore` at
once, and any other option with `restore --list`. `--flag=value` is `--flag value`,
and `-y` is `--yes`. Every error line starts with `ccwho <command>:` (`ccwho url`
hands a link it understands to `open`; the lines that follow start `ccwho open:`). Four commands print
colour - `ls`, `show`, `restore` and `doctor` - and each takes `--no-color`; colour
is also off when `NO_COLOR` is set, or when the output is not a terminal.
`ccwho statusline` always prints colour: Claude Code shows its line in its status
bar. Every `--json` names a session by `sessionId` (`ps --json` and `usage --json` in
a `{"sessionId", "name"}` reference).

| Exit | Means |
|---|---|
| 0 | done |
| 1 | not done, or not found |
| 2 | a usage error, or several matches |
| 3 | needs `--yes` (kill, clean, stop) |
| 4 | could not tell: a source could not be read (`claude agents`, ps, lsof, a manifest) |
| 130 | interrupted |

## For scripts and agents

Every command that lists sessions takes `--json`, and each session in it is one record
with the same keys. A key is never renamed or removed; a new one can be added.

Start with your own session: an agent runs `ccwho show --json` with no word. ccwho finds
the session from `CLAUDE_CODE_SESSION_ID`, also when it runs as the job its terminal
parked. Outside a session, `show` with no word exits 2 and says to name one. To read
another session, give one word that names it: its id, its name, the start of its id, its
tty or its pid ([Finding the window](#finding-the-window)). `ccwho ls --json` lists every
session; `ccwho ls --named` lists the named roles to ask.

This is `ccwho show --json` from inside a session (a real run; the conversation, the ids
and the folder are replaced):

```json
{
  "title": "fix the parser's dates",
  "goal": "Dates in the import parse as US dates. Make them ISO 8601.",
  "you_said": "run the tests",
  "recap": "The parser now reads ISO dates; two tests still fail on time zones.",
  "recap_ts": "2026-11-21T13:10:38.603Z",
  "recap_age": "10m",
  "turns_since_recap": 1,
  "progress": ["Edit: parser.py", "Bash: Run the parser tests"],
  "closing": "Two tests fail on time zones. Next I fix the offset.",
  "sessionId": "8e7b30bc-1111-4222-8333-444455556666",
  "name": "parser",
  "project": "parser",
  "cwd": "/Users/you/projects/parser",
  "attention": "busy",
  "status": "busy",
  "purpose": "",
  "tty": "ttys012",
  "since": "6s",
  "kind": "interactive",
  "configDir": "",
  "account": "work",
  "accountId": "login:7e1c9407-0000-4000-8000-000000000000",
  "provider": "anthropic",
  "pid": 5285,
  "ended": false,
  "errors": {},
  "now": "the date parser",
  "you": true,
  "running": true
}
```

The keys of every record:

- `sessionId`: the session's id; `null` for a named role that no session runs under.
- `name`: its name (`/name`), `""` when it has none. `project` and `cwd`: the folder it
  runs in. `title`: its title.
- `attention`: the state the live list gives it ([Columns](#columns)). `status`: Claude
  Code's own status.
- `purpose`: what a named role is for (`ccwho purpose`), `""` for any other session.
  `now`: its `ccwho now` line, `""` when it has none.
- `kind`: `interactive`, `background` for a background session, `codex` for an open Codex
  thread, `role` for a named role with no session, or `null` for an ended session.
- `configDir`: its `CLAUDE_CONFIG_DIR`, `""` for the default config dir; `null` for an
  ended session, a named role with no session, or a Codex thread.
- `account`, `accountId` and `provider`: the account it spends, as the usage line names
  it; its id (`login:<uuid>` or `token:<hash>`, what `ccwho usage name` takes); and who
  sells it (`anthropic`, `openai`).
- `tty` and `pid`: its terminal and its claude process (for a Codex thread, the process
  that holds the thread). `pid` is `null` for an ended session or a named role with no
  session.
- `since`: how long it has been in its state.
- `ended`: `false` for a running session, `true` for one the index found that no longer
  runs, `null` for a named role with no session, or when ccwho could not read every
  source of sessions and so cannot say.
- `you`: `true` on the caller's own session. `running`: `true` for a running session or an
  open Codex thread, `false` for an ended session or a named role that no session runs
  under, `null` when ccwho cannot say.
- `errors`: why `sessionId`, `account` or `ended` is `null`, as
  `{"account": {"code": "...", "fix": "..."}}`; `{}` when none of them is. The codes are
  below.

A running Claude Code session in `ls --json` also has `start_word`, the word that
started it (`""`: not known), and `account_was` and `account_now`, both `""` unless it
runs on another account than it did
([restore](#ccwho-save--restore---a-reboot-stops-being-a-one-way-door)).

`show` adds the brief: `recap` (with `recap_ts`, `recap_age` and `turns_since_recap`),
`goal`, `you_said`, `progress` and `closing`. `ls --json` adds the table's own fields
(`waitingFor`, `doing`, `procs`, `ports`, `ctx` and more), and an open Codex thread adds
`where` (where it runs: VS Code, the codex CLI, the ChatGPT app) and `pids` (its
processes). `ps --json` and `usage --json` name a session by reference,
`{"sessionId": ..., "name": ...}`: a process's `session`, and an account's `sessions`.

An open Codex thread is a record in `ls --json` too, after the running Claude Code
sessions and before the ended ones: `kind` is `codex`, `provider` is `openai`, and `pid`
is the process that holds the thread. `ls --needs-you`, the table and `show` list Claude Code sessions
only. A thread is never a session to `open`, `stop`, `kill` or `save`: they find no
session by its id or its title, and a save never holds it.

The `errors` codes:

- `no-reading-yet`: the session has not replied since it started. It replies once; then ask again.
- `stale-process`: the reading is from an earlier claude of this session, as after a
  `--resume`, maybe on another account (the table shows no tag for it then either). It
  replies once; then ask again.
- `unsure`: the login changed under the session, or its claude could not be read. Ask
  the person which account it spends.
- `unreadable`: its usage reading could not be read. Report it, then rerun.
- `usage-off`: ccwho reads no usage on this machine. Ask the person (`ccwho setup --usage`).
- `codex-unknown`: a Codex thread. Codex's usage names a limit, not an account, so ccwho
  cannot tell which ChatGPT login the thread spends. Ask the person.
- `ended`: the session does not run, so it spends no account.
- `not-running` (also under `errors.sessionId`): a named role that no session runs under
  now. ccwho starts nothing; tell the person.
- `not-read-whole`: a source of sessions could not be read, so a session that is not
  seen may still be running (also under `errors.ended`). Rerun.

When `claude agents --json`, a session file or (for `ls --json`) the open Codex threads
could not be read, `ls` still prints the
sessions it has, writes one line that names what it could not read to stderr, and exits
4 ("could not tell"). `ls <word>` and `show` exit 4, not 1, when they find nothing then.

Do not use
`configDir` to find the account: `""` means only that the session runs in the default
config dir (`CLAUDE_CONFIG_DIR` is not set). A session started with a token
(`claude setup-token`, `CLAUDE_CODE_OAUTH_TOKEN`) also runs there, and spends the token's
account, not the login's.

A listing exits 0 when done, 1 when it finds nothing, 2 on a usage error or when a word
names several sessions (the last line gives the id to type), and 4 when it could not tell
([all the exit codes](#use)).

## Columns

| Column | Where it comes from |
|---|---|
| name | the address you message the session by; its project when it has none |
| tty | where it runs; a link that brings its window to the front |
| status | derived, see below - NEEDS YOU sorts to the top |
| title | the tab's name (iTerm2 or Terminal.app); `~` + Claude Code's own `ai-title` when no tab gives one. A renamed session's project comes first |
| doing | the last tool call, using Bash's human `description` when present |
| since | time since the last real **turn**, from its `timestamp` - see below |
| cache | a large session's context, and while it waits, the minutes its prompt cache has left: `640k ⧗19m` - see below |
| account | the account it spends, with two or more of one brand on the usage line |

### A large session's cache

Each turn sends the whole context, and reads most of it from the prompt cache.
The cache lives an hour after the main thread's last request - or after the recap
Claude Code writes while you are away, which reads it too. While extra usage
pays, Claude Code asks for the five-minute cache instead, but measured, those
sessions too read their context back after pauses of up to an hour and lost it
after more than an hour: so the mark counts an hour for every session. Once the
cache has expired, the next turn writes the whole context again: for a large
session, that one turn costs as much as many.
The mark says which sessions that is, and how long until it happens:

- **Only a session of 200k or more** gets a mark. A smaller one is not worth the room.
- **`640k ⧗19m`**: its size, and the minutes its cache has left. In the live list it
  is after the age and the tty, before the account; in `ccwho ls`, the column after
  `since`.
- **Amber** at 400k or more with less than 15 minutes left: answer it now, or
  `/compact` it before it goes cold.
- **`640k cold`**: the cache has expired. The next turn writes it all again, so a
  `/compact` as the first thing costs about the same, and makes every turn after it
  cheaper.
- **The size alone** while it is busy: each request renews the cache. Also after a
  compaction that kept 200k or more, until its next request: no cache holds what it
  kept yet.
- **After a compaction** (yours, or Claude Code's own) the size is what it kept, so
  the mark goes smaller, or away.

**A tool call that waits on you.** A session in the state NEEDS YOU (a question or a
permission prompt waits on your answer) keeps its turn open, and Claude Code
compacts no open turn. So when its mark turns amber, the live list also tells you
outside the list: "NEEDS YOU: Fix the gate. Its 640k cache expires in 14m." An ASKED
YOU or FINISHED row gets the amber only: its turn has ended. The list says it one
time for each wait; a second list, or a list started again, says it again. When the
list runs in iTerm2, it is iTerm2's notification: the profile must send
notifications (Settings > Profiles > Terminal). In other terminals, it is a macOS
notification from osascript, with the Script Editor icon; the first time, macOS can
ask you to allow it. A warning that could not be sent is said in the list, and sent
again a minute later. ccwho only tells you: it does not answer, cancel or compact
the session. When no list runs, no warning comes.

The size is the context of the main thread's last request - fresh input, plus what
it wrote to the cache, plus what it read from it - from the usage Claude Code
writes into the transcript. A subagent's requests are its own cache, and are not
counted.

### Compact at limit

For two or more accounts. When one account comes near its limit, you move its
sessions to another, and the cache does not move with a session: its first turn
there writes the whole context again. A compaction first makes that turn small.
Claude Code's own idle compaction skips every session near the limit, so with this
setting on, the live list types `/compact` for you.

- **The setting:** `a` opens the accounts. Under them and their key, a section
  `settings` holds `compact at limit: off`; `c`, or a click on that line, turns it
  on. It is one setting for all accounts. It is off at first, and
  offered only while the usage line has two or more Claude accounts: with one, a
  session near the limit waits for the reset, and its cache expires in that time.
  It is saved with the names, in `~/.ccwho/accounts.json` (`"compact_at_limit": true`).
- **Near the limit:** the account the session spends is at 90% or more of its 5
  hours, or 80% or more of its week.
- **Which sessions:** 400k or more, at the prompt - FINISHED, STOPPED or ASKED YOU,
  or PARKED from one of them - with the cache still warm. Never NEEDS YOU, also
  parked: a menu waits there, and `/compact` typed into it would answer it.
- **When:** at the end of a turn the list saw. A turn that ended before that -
  before the list started, or before the account came near its limit - 50 minutes
  after its last request, 10 minutes before the cache expires. One try for each,
  for each request.
- **Only into an empty prompt.** The list reads the pane's screen first, and types
  only when the prompt line is empty. With text there - a line you typed and did not
  send, or a new session's grey hint - it types nothing, and says so: `did not
  compact Fix the gate: its prompt is not empty`. With no prompt at the bottom of its
  screen - a menu, a dialog - it says `no prompt on its screen`. A key you press
  between the look and the typing stops it too.
- **When iTerm2 was not asked:** ccwho asks iTerm2 one thing at a time, and pauses
  30 seconds after an error. Then nothing was typed, and it tries again after the
  pause.
- **Not with Claude Code's vim mode:** its NORMAL mode shows the same empty prompt,
  and there the letters typed are keys. With vim mode, leave Compact at limit off.
- **Only in iTerm2:** it types with iTerm2's `write text`. A session in another
  terminal is not compacted, and the list says so.
- **What you see:** `compacting Fix the gate (640k): ant:work is at 92% of 5h`. The
  transcript then has the `/compact`: no second one for that request, also from a
  list started again.

A compacted session keeps a summary, not every detail: in its first turns after it,
it reads files again. Until you move it, or the window resets, a large session on
that account works in a 400k window: each time it grows back to 400k, the end of its
next turn compacts it again. When no list runs, nothing is compacted.

### What actually needs you

The harness status field cannot answer this on its own, in either direction.

**It over-reports.** `claude agents --json` has one status, `waiting`, with
`waitingFor: "input needed"`. That covers a session blocked on an outstanding tool
call *and* one that simply finished its turn. Only the first needs you.

**It under-reports, which is worse.** A session that ends its turn with a direct
question is reported `idle`, indistinguishable from one that finished and went
quiet. Measured on a live fleet of 15: six sessions were parked awaiting a decision
and *every one of them* was reported `idle`.

So `ccwho` derives the state instead:

| state | how it is decided | label |
|---|---|---|
| blocked | an unanswered `tool_use` in the transcript, or a turn that ended on a call auto mode blocked (see below) | NEEDS YOU |
| asks | an **ended** turn asked you, and you have not spoken since - even while the harness says busy. See [an ask stands until you speak](#an-ask-stands-until-you-speak) | ASKED YOU |
| stuck | not asking you, not mid-turn, and a wait loop or stdin reader under it can never end | STUCK |
| review | stopped, its turn ended, and you have not gone to it from the list since | FINISHED |
| stopped | not busy, and **nothing running under it**; or it stopped on an API error (see below) | STOPPED |
| busy | harness says busy, mid-turn | busy |
| running | background work is in flight: not busy, or busy with the turn over | running |
| program | a program started it (see [Started by a program](#started-by-a-program)), and it is not stuck | program |
| parked | you parked it at its last turn (`z` in the live list), and it has had no turn since (a compaction or a local command is none). On a question for you: parked after that question was asked, and it has asked you nothing new since. `--json` gives your note as `park_note`, and the state it has when not parked as `park_was` | PARKED |

`waiting` with nothing pending is not a state of its own - it is decided the same
way as any other non-busy session, by what is in flight.

**A call auto mode blocked.** When a turn ends on a call that auto mode blocked, Claude
Code shows "Run anyway? Auto mode blocked it" above the prompt (ctrl+x y, o or d). The
harness status does not show it: it says busy while a background command runs. ccwho
reads it from the transcript, and the row is in NEEDS YOU with the blocked call as its
line. A prompt you type ends it, and so does "o" (run it once), which Claude Code
records. What "y" and "d" record is not measured: after a "d", the row can stay in
NEEDS YOU until your next prompt. A turn that a task or another session starts does not
end the box, also when such turns fill more of the transcript than a scan reads: what
an earlier scan found is kept in `~/.cache/ccwho/boxes.json`. A turn that makes another
call after the blocked one has no box.

**An API error.** Claude Code tries a few times, then writes the error in the model's
place (`API Error: Can't reach the API server`, `Request timed out`, `Prompt is too
long`) and stops the turn; only a new turn goes on, yours or a task notification's. Newer
versions write no turn end after it. When that error is the last message of a turn, the
turn has ended and the session has stopped, also while the harness says busy or a
background command runs: it is in NEEDS YOU until you go to it, its second line is the
error, and `--json` gives it as `api_error`. A question that still waits for you keeps
it in ASKED YOU, and a loop that cannot end in STUCK. A usage limit line keeps its own
rules ([an ask stands until you speak](#an-ask-stands-until-you-speak)).

### An ask stands until you speak

**A message asks you** when its last line is a question or a request, or says it
waits for you ("still waiting for your choice", "until you answer", "your question
is still open"), or when a line above it holds a question. A session often ends on a
pointer, so the question is above it: `Plan: <path>`, `Commit: 5e1f0a2`. Not counted:
text in quotation marks, a blockquote, a table, code, and a "no" or an "if" before a
wait ("Nothing needs your input yet"). Only a turn's last message counts: a question
inside a turn is one the session goes on to answer.

**Questions with no question mark** ask you too. A session can list its questions as
recommendations ("1. Skip the table. 2. Print it.") and end on a step it takes later.
Such a list sat in RUNNING while it waited for your reply (2026-11-23). So a line that
says how to answer them all ("one reply answers all", "You can answer them all in one
line") asks you. So does a sentence that starts "After your reply", "After you
answer", "When you reply" or "Once you reply" and says what the session then does:
"I will", "I'll" or a verb now ("After your reply I will:", "After you answer, I start
both ovens"). The row shows the line that says how to answer, else the "after your
reply" line. A question mark above them goes first. Measured over 14 days: this found
9 asks that were missed before, all 9 real, and changed no other ask. Not counted: a
verb in the past or after "have" ("After your answer, I wrote the plan", "I have
updated it", "I re-ran the gate"), and "after your answer on 03-04" in the middle of a
sentence.

A line that tells you to paste something here ("Then paste the whole output here.",
"Paste it to me when it ends") asks you too, unless one of the lines above does. Such a
request, after a command to run, sat in RUNNING (2026-12-30). Not counted: "do not
paste it here", a paste into some other place ("paste it back into the terminal"), one
that someone else makes ("users copy and paste their key here"), and "paste" as a thing
("paste support here is done").

**A request for later stays an ask.** "When a reply comes in, tell me" waits for
someone else, but ccwho shows it as ASKED YOU: park it with `z`. A rule for it was
measured over 14 days and not used: of 17 such lines, 11 waited for you to do a step
("When the rebuild ends, tell me", "After step 6, tell me"), and those would have left
ASKED YOU.

**The ask stays open until you type in the session**, also while a turn runs, or
answer its question box. A turn that a peer, a finished task or a subagent started
does not answer it, and neither do `/compact`, an interrupt or a `!` command at the
empty prompt (one typed while a turn runs is saved as your message). Measured over 21 days, these machines start 78% of ended
turns, and 179 asks were replaced by one. You then replied after 353 minutes (median),
against 103 when the ask stayed on the last machine turn. So the row stays ASKED YOU
and shows the newest ask, also while background work runs. A usage-limit line is an
exception: it does not stay open after a later turn, as the session recovers by itself.

The row's age is the ask's: an ask from 3 days ago stays `3d` after a peer's turn 5
minutes ago. Sessions say an open question again, often after a sentence of news
("Main is green. 1042 still waits for your choice."). Two lines that end in the same
whole sentences, when those ask and are 25 characters or more, are the same ask: the
row shows the newest words, with the time the ask was first made. "Is it A or B?"
after "A or B?" is a new ask, and so is "Should I land B? I recommend yes." after
"Should I land A? I recommend yes.". So is a short question in a new message ("Should
I merge?"): in 21 days, 2 of 133 asks said again shared less, and one was new. A line
that only says an earlier ask still waits ("We are still waiting for your answer to
the note above", "The choice is still open"), with no question mark, keeps that ask:
the row shows its words and its time. "Still" must be in a sentence that waits for
you or says it is your call. So these are new asks: "Main is still red. Should I
revert?", "Main is still red; let me know if I should revert.", and "That step
waits for your new scan. Proof number 2 is still printing." A question above such a line is
the ask: "New question for you: Is X new?" then "The questions above are still open."

So a false ask can stay: a session asks, then writes that nothing is needed after all.
Type in the session, or `z` parks it. The park holds until the session asks you
something new: a peer's, a task's or a subagent's turn does not end it.

A busy session's last 1 MiB holds about 7 ended turns. So what each scan finds is kept
in `~/.cache/ccwho/asks.json`, with the time of the ask and the size of the transcript
at that look. The file
is a cache: at a first look, or after a gap longer than the last 1 MiB can show, one
read of the last 16 MiB gets the answer again. An ask older than that is not found.
The file keeps only the ask of an ended turn: not a line of a turn that still runs.

### Busy, but the turn is over

The harness says `busy` while any background task runs - even after the turn has
ended. Two sessions ended their turns with a question and sat in BUSY, one for 26
hours, behind a wait loop like `until grep -q "Test Files" <task>.output; do sleep
5; done` on a test run that had ended without printing that line. So a turn is
over when `turn_duration` or `stop_hook_summary` follows the last message
(measured over 300 transcripts: 2235 of 2251 ended turns carry one, and 0 of 44860
steps inside a turn do). Then a question is ASKED YOU, whatever is running; a
finished turn without one stays in BUSY as running - the task will wake it, so it
is not news. An earlier ask you have not answered counts as that question. The summary a compaction writes is no message of a turn: an idle
compaction writes one about 55 minutes after the turn ended, and a row sat in BUSY
behind it over a stuck reader. Nor is a local command you run at the prompt
(`/compact`, `/model`, `/cost`, `/clear`): Claude Code writes its caveat, its name and
its output (as a message, or as a system record: a failed `/compact`'s error), and no
turn follows (123 of 123 in 542 transcripts). It is known by its output; until that is
written it may be a skill, typed the same way, and that is a turn. A `/compact` writes
its own line first; a prompt that only starts like one (`/tmp is full`) is a turn.

Unless the task cannot end. Only one loop shape is judged: `until grep ...
<task>.output; do sleep N; done` (or `while ! grep`), where the grep is the whole
condition, its files are all task outputs, the sleep is the whole body, and
nothing but that sleep or grep runs under it. When every file it polls ends in
Claude Code's `[exited with code N]` or `[killed]`, has not changed for two
minutes - or the loop's own sleep plus one, if that is longer - and the loop's
own grep, asked again, still does not find its line, it can never stop: the line
it waits for can no longer arrive. (If grep does find it, the loop has ended and
its shell has moved on.) Only grep's `-q -E -F -i -s -e` are allowed, and a
pattern the shell would expand (`$X`, `$(..)`, backticks), or that uses an escape
only some greps know (`\d`, `\s`, `\w`, `\|`), is not judged - so the question
asked again, by `/usr/bin/grep` in both the C and UTF-8 locales (found in either
is found), is the same question. The answer
is kept: a finished file does not change. Any other shape is unknown,
because the process a loop runs in is the Bash tool's shell, and it runs the rest
of the command too. That session is
**STUCK**, its own group after NEEDS YOU, and the row names the loop. A click on
`[kill stuck process…]`, or `x` then `l`, opens a box that lists it with why it can
never end; `y` there kills it and Esc kills nothing. The kill looks again first and
signals only a pid that is still that session's dead loop; what was not killed is
named with why - it still runs but did not look stuck, the signal was not
permitted, or the processes could not be read - never called "not stuck". Killing it reports the task
as failed to the session, which wakes the agent. A file that cannot be read, or
has no end line, is never called dead.

**A reader that waits for input no one sends** is stuck too. Claude Code runs a
Bash tool command with `< /dev/null` - except a command with a heredoc: then the
tool shell's stdin is a socket that the session's claude holds and never writes to.
A `cat $l` with `$l` empty, in such a command moved to the background, waited 20
hours while the row said `running`; a `python3` script reading its stdin waited 5.5
hours. So a process in a Bash tool task, older than two minutes, whose fd 0 lsof
shows is the claude's socket, and which reads it, makes the row STUCK: `cat N waits
for input Claude Code never sends`. A stdin reader by its command (`cat`, `tr`,
`cut`, `head`, `tail`, `wc`, `sort`, `uniq` with no file) reads it. So does
`codex exec` with no subcommand, which reads its stdin to the end before it starts -
as its prompt when it has none, and since codex 0.118 next to one; one waited hours.
Its log is the proof: codex writes `Reading prompt from stdin...` or `Reading
additional input from stdin...` to stderr right before it reads, so the end of its
stderr file (the Bash tool command's output file, or the file it was sent to) must
be that line. A line after it says codex got past it, and an older codex given a
prompt writes none. The end is read again after five minutes. Not judged: a
subcommand (`resume`, `fork`, `review`), a flag ccwho does not know, a prompt whose
first word is a subcommand's name (ps shows no quotes), a codex that has started
anything, or one whose stderr is no file (`2>/dev/null`, a pipe). `codex exec -`
writes no such line, so it is not found. Any other
program with no live children (a shell or wrapper waits on its child; one that ended
unreaped, `<defunct>`, does not count) needs
two more facts. Its read can wait on no other fd: fd 0 is still that socket, fds 1
and 2 are taken as output, and any other fd is one a read never waits on for data -
open for writing only, a file, a folder or a device that always answers (zsh holds
`/dev/null` on fd 10, bash its script on fd 255); a pipe, a socket, a tty or a FIFO
it holds could be the read. And a one-second `sample` of it (Apple's
`/usr/bin/sample`) puts every sample of every thread in the kernel's `read`, while
the process uses no CPU: a read that loops on a file or `/dev/null` uses CPU, a read
that waits does not. So the tool shell's own `read`, and a bash script's, are found
too. Not told apart: a read that waits on slow storage - a network volume, an
external or SD disk, a FUSE mount, a cloud file (iCloud, a File Provider) still
being downloaded - uses little CPU either. Not found: a program with more than one
thread (node, Go, Java, a python that started a thread), as every thread must be in
that `read`. A sample takes about 1.5 s and stops the process for about a
millisecond at each look. A scan takes at most two, all sessions together; the rest
wait for the next scan. Only the live list samples; `ccwho ls` and `show` show the
verdicts it saved, and `ps`, `save`, `open` and `restore` take none either. So without
the list running, `ccwho ls` does not find a new stuck reader. A sample's verdict
is asked again after five minutes (some reads do return: `read -t`, an alarm), and a
sample or an lsof that fails keeps the last one. That fd 0 is the claude's socket is
kept for the life of the process, and proven again before each new sample. A kill samples again each process
it was asked about, and what it sees becomes the list's newest verdict. The
verdicts are kept in `~/.cache/ccwho/readers.json`, under a hash of each process
(its claude, pid, start and command - no command text), so `ccwho ls`, a new
process every time, shows what the list already found. A program whose
name is not a short plain word is called `a program`. Never one under an MCP server (Claude Code
does write to that socket) or under an agent - but for a stuck codex under codex's
own processes (its npm wrapper). Its kill box stops the reader's whole
task, parents first, so the tool shell cannot go on to its next command (a script
that traps TERM is not reached); ccwho and any agent in the task are spared - not the
stuck codex, nor its wrapper.

A dead loop or reader makes the row STUCK whenever the session is not asking you
and not mid-turn - idle or waiting too, not only busy with the turn over.

### Stopped, or waiting on a machine

The signal that matters most is not what the last message said - it is whether
anything is still in flight. A session that is not busy and has no work under it has
**stopped**: it will not progress without you. One with background work is waiting
on a machine, not on a human, so it sorts last and shows its count as `[3 bg]`.

`work_descendants()` walks the process tree from the session pid and excludes
infrastructure. Measured on a live fleet: every non-busy session had exactly three
descendants and all three were `chrome-devtools-mcp`; every busy session had 4-21
real ones. Counting MCP servers would make every session look busy forever.
An MCP server is known by its name, or as a stdio server in the files its claude reads:
its `--mcp-config` files, the project's `.mcp.json` and `.claude.json`. What a server
starts is part of it: the Chrome that `chrome-devtools-mcp` runs is not work. A plugin's
server is known by its name only. The `caffeinate -i -t N` that a claude runs as its own
child to keep the Mac awake is not work either: it can outlive the turn.
Nor is the file watcher a claude runs as its own child (`git fsmonitor--daemon run`, in a
shell that stops it): it lives as long as the claude. The same command under a Bash
command is work.

STOPPED outranks busy, because a stopped session is the one that needs a human.

An ASKED YOU row shows **the question itself** in place of its last tool call, so
the list answers "what does it want" without opening the session.

In the live list's NEEDS YOU group the kinds keep their order - a tool call waiting on you, then a
question, then a finished turn you have not looked at - and inside each kind the
**oldest** is first: you take the top one, so newest-first let each
fresh ask go above the one that had waited longest. An ask with no known time
comes after the ones that have one. The other groups, and the table (`ccwho ls`,
`--json`), sort each state most recent first.

### Started by a program

A session that a program started with the SDK (entrypoint `sdk-cli`, `sdk-py`,
`sdk-ts`, `sdk`) never needs you: mid tool call, its unanswered `tool_use` reads
like a permission prompt, but the program answers its own prompts, and it has no
window because it never had one. Such a session has its own state, `program`, in a
last, quiet PROGRAMS group. It is never in NEEDS YOU; `ccwho ls --needs-you` shows it
only when it is STUCK. Its row says
`· program` where a row would say `· no window`. Enter, `ccwho open` and the link handler do not attach it. A loop
that can never end still makes it STUCK. Every row in `--json` carries its
`entrypoint`. A Codex thread that `codex exec` started is a program's too: it shows
under PROGRAMS.

### Why `since` does not use file mtime

Idle transcripts keep receiving metadata writes - `atis-latch`, `bridge-session`,
`mode` - roughly every four minutes. File mtime therefore reports "4m" for a session
whose last actual turn was six days ago, and it is wrong on exactly the parked
sessions where recency matters. Measured skew on a live fleet:

    status   mtime   last turn
    idle     4m      6d          Add a second price list
    idle     12h     2d          Search page is too slow
    busy     7s      7s          (accurate only while active)

`since` reads the `timestamp` of the last `assistant`/`user` entry instead (not a
compaction's summary, nor a local command), falling back to mtime only when no turn
carries one.

### Cost

A tick costs **~0.05s warm, ~0.26s cold** over 15 sessions. Two things make that so,
and both were regressions I had to fix after the old `--watch` loop burned half a core:

- **One parse per tick, not per extractor.** The extractors took 5.2 full JSON
  passes over every tail line. They now accept pre-parsed records.
- **A window cache keyed on (mtime, size).** An unchanged transcript is not re-read
  or re-parsed. The cache lives in the *runner's* state, not the engine, because the
  engine is reloaded every tick and module globals would be discarded.

Before: 48 MB parsed per tick, 5.09s of work on a 5s interval - a full core.

### Known gap: announced-then-stopped

A session can need you without asking anything. One closed with "Tests next,
then send." and simply stopped - no question, no request phrase, reported `idle`. That
pattern is **not** detected. It is a third shape after the question and the
request, and no rule for it has been validated yet.

Only the closing line is considered - a question earlier in a long report is
usually one the message goes on to answer. The phrase list ("tell me", "your call",
"say the word", ...) is deliberately short and every entry was validated against a
live fleet: 6 flagged, 6 genuine, 9 correctly quiet.

A phrase counts only as whole words: "should I" is not in "should ignore", "your
call" is not in "your calls". And "tell me", "let me know" and "want me to" ask you
only when you are the one to act: "you" is in their clause ("if you can tell me",
"you'll need to tell me"), or nothing but a few small words stands between them and
the start of the clause ("tell me which", "please also tell me", "feel free to let
me know", "otherwise just tell me"), or a word that joins them to the clause before
("press ⌥/ and tell me"). A quoted text counts as one word, and ends its sentence
when it ends in . ! ? or … and a capital letter follows. Any other word before
them is taken as their subject, so some requests are not found - among them a
request with no comma before it ("If the build fails let me know", "Restart ccwho
then tell me"), and one after a word that is not one of those small words ("Kindly
let me know", "Be sure to tell me which"). With another subject the line reports:
a session whose closing line was "The date labels tell me which jars come from
last year..." sat 17 hours in ASKED YOU (2026-10-08). Measured that day over
7380 ended turns, the two rules took 6 lines out of ASKED YOU and put none in. One
of the 6 did wait for you - "118 still waits for your answer on whether labels
should ignore spaces and dots" - and was found only because "should i" was in
"should ignore". A line that says it waits for your answer or your go ("Phase 1 waits
for your go") is found when it is the last line, and not when it is above it. A line
that says how to answer, or what comes after your reply, is found anywhere in the
message (see [questions with no question mark](#an-ask-stands-until-you-speak)).

### The older NEEDS YOU vs ready split

`claude agents --json` reports one status, `waiting`, with `waitingFor: "input
needed"`. That covers two very different states, and conflating them cries wolf:

- **blocked** - a tool call is outstanding with no result. It genuinely needs you.
- **ready** - the last turn ended normally and it is sitting at the prompt.

`ccwho` splits them by looking for an unanswered `tool_use` in the transcript. Only
blocked sessions get NEEDS YOU; ready sorts below busy.

Measured on a live fleet: the one session Claude Code called `waiting` had nothing
pending and `stop_reason: end_turn` - the same shape as every `idle` session. It did
not need anything. The blocked case is covered by constructed tests, since a live
fleet may go days without producing one.

## Hot reload

`ccwho.py` is the runner and the commands. The rules are in `ccwho_engine.py` and
the modules it imports (text, processes, terminal apps, brief, index, usage); all of
them are re-read on every tick of the live list. Edit the engine while the list is
open and the next tick picks it up - no restart. Same model as
`watch_loop`: thin loop, hot-reloaded engine, state carried between ticks
rather than held inside the engine.

A broken edit does not kill the loop: the reload error is caught, the last good
module keeps rendering, and the error shows as a banner until you fix it.

Implication: keep the engine free of long-lived objects.
Pure functions and plain dicts only.

The runner itself is not reloaded: after an update that changes `ccwho.py`, restart
every open live list. One left running reads what the new code writes,
such as a launch claim naming Terminal.app, by its old rules.

## Design notes

- **Transcripts reach hundreds of MB.** Never read one whole: head for the first
  prompt, tail for the last.
- **Harness-injected "user" turns are not topics.** Skill preambles, compaction
  notices, `<task-notification>` blocks and the local-command caveat are filtered.
  In strict mode the search window widens rather than printing noise.
- **macOS has hundreds of system daemons on PID 1.** A process is a session's work
  only by the session id in its environment, or by running under that session's
  claude - never because it sits on PID 1: counting PID 1's children reported 582
  and meant nothing.
- **`age()` guards epoch 0**, because `if not started_ms` swallows a valid timestamp.

## Tests

```sh
./test
```

The engine's tests use the standard library only; `uv` runs the live list's tests
with Textual. If uv cannot fetch Textual the UI tests FAIL rather than skip -
"OK (skipped=N)" while the screen is broken is a green light for nothing. Every guard has been mutation-checked: reverting the fix it
defends turns its test red. An assertion that cannot fail is not an assertion.

## License

MIT.
