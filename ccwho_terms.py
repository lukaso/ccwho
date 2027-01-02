"""The terminal apps ccwho shows and drives - one backend each - and the one gate
every background Apple Event goes through.

A rule module: imported by the engine and never the other way round, and
re-read before the engine on a hot reload (ccwho_engine.RELOAD_FIRST) - after
ccwho_procs, whose ps rows it reads. Nothing long-lived: an App is a table of facts
about one app, and a save or a claim records its `key`, never the object.

What a terminal app IS - whether it runs, which tty it shows - comes from ps
(App.pids, App.ttys, owners). Asking the app costs an Apple Event, and those
froze iTerm2 on 2026-09-29: see the gate below.
"""
from __future__ import annotations

import calendar
import concurrent.futures
import contextlib
import ctypes
import ctypes.util
import fcntl
import functools
import itertools
import json
import os
import re
import stat
import struct
import subprocess
import threading
import time

import ccwho_procs as procs


# ------------------------------------------------------------------ osascript

OSASCRIPT = "osascript"
AE_TIMED_OUT = "-1712"          # errAETimeout: the app did not answer
AE_NOT_PERMITTED = "-1743"      # errAEEventNotPermitted: Automation refused
# the code that ENDS osascript's message: the message itself can quote data - a
# -1728 lists session names, and any program in a pane sets its own name
_AE_ERROR = re.compile(r"\((-\d+)\)\s*\Z")
# where in the script osascript's error came from: "<start>:<end>: execution error"
_AE_ERROR_AT = re.compile(r"(\d+):(\d+): execution error")
# Each launch script's first event: it writes nothing, so a -1743 that comes
# from it - Automation refused, or a consent prompt answered "Don't Allow" -
# means nothing of the script was sent (ae_error_at).
AE_PROBE = "count windows"

# Claude Code's prompt box, as a pane's text shows it (empty_prompt)
PROMPT_MARK, RULE_MARK = "\u276f", "\u2500"
BOX_UNDER = 3                   # lines under the box: a blank or the status bar, the mode line
BOX_LINES = 40                  # a draft this high is still seen as one
_DEVICE = re.compile(r"/dev/ttys\d+")


# ------------------------------------------------------------------ the apps

class App:
    """A terminal app. `key` is what saves and claims record; `label` what a
    message says; `script_name` the name AppleScript tells; `gate` the prefix
    of this app's gate files in STATE_DIR."""

    key = label = script_name = gate = term_program = ""
    # asked for tab names only while a session sits in one of its tabs: the
    # first Apple Event to an app makes macOS ask whether ccwho may control it
    ask_only_for_sessions = False
    # the shells in its tabs live on when it quits (iTerm2's session daemon):
    # a launch cut off by its quit may still start what it opened
    shells_outlive_it = False
    # told by its own command line tool, not by an osascript: a caller that
    # starts sessions in it must know tabs() and type_line()
    by_tool = False

    def is_app(self, name):
        """Is a process of this name (ucomm: the kernel's name for the
        program, which argv[0] cannot fake) this app?"""
        return False

    def is_host(self, name):
        """Does a process of this name start the panes this app shows?"""
        return self.is_app(name)

    def pids(self, procs_output):
        """This app's processes of ours, lowest pid first. Another user's copy
        is not ours to ask."""
        return self.pids_in(parse_procs(procs_output))

    def pids_in(self, table):
        """pids(), from a parse_procs() table the caller already has."""
        me = os.getuid()
        return [pid for pid, (_tty, uid, name) in sorted(table.items())
                if uid == me and self.is_app(name)]

    def pid(self, procs_output):
        """Our running copy of this app, or None."""
        pids = self.pids(procs_output)
        return pids[0] if pids else None

    def owners(self, ps_output, procs_output):
        """tty -> the pane's own process: the one this app of ours (or its
        daemon) started on it. A tab's identity - not the lowest pid on the
        tty: pids wrap at 99999, and a command started after the wrap would
        have a lower one."""
        return self.owners_in(parse_procs(procs_output), procs.ps_rows(ps_output))

    def owners_in(self, table, rows):
        """owners(), from a parse_procs() table and a list of procs.ps_rows()
        the caller already has: survey() reads each once for every app."""
        me = os.getuid()
        hosts = {pid for pid, (_tty, uid, name) in table.items()
                 if uid == me and self.is_host(name)}
        out = {}
        for pid, ppid, _cmd in rows:
            tty = table.get(int(pid), ("",))[0] if pid.isdigit() else ""
            if tty and ppid in hosts:
                out[short_tty_full(tty)] = int(pid)
        return out

    def ttys(self, ps_output, procs_output):
        """The terminals this app shows, from ps alone - or None when no copy
        of ours runs. A scan has survey(), which says the same for every app."""
        if self.pid(procs_output) is None:
            return None
        return set(self.owners(ps_output, procs_output))

    def ask(self, args, **kw):
        """A background Apple Event to this app: through the gate (ask)."""
        return ask(args, app=self, **kw)

    def installed(self):
        """Is the app on this Mac? Read from the disk, never by asking it:
        True, False, or None when that could not be told."""
        return True

    def on_disk(self):
        """installed(), looked up: where it is put, then Spotlight by its bundle
        id - never AppleScript, which would start it. None when Spotlight could not answer: that is not
        "not installed" (review 2 of slices 2-3)."""
        if any(os.path.isdir(os.path.expanduser(p)) for p in APP_PATHS.get(self.key, ())):
            return True
        try:
            found = subprocess.run(["mdfind", "kMDItemCFBundleIdentifier == '%s'" % self.bundle_id],
                                   capture_output=True, text=True, errors="replace", timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return bool(found.stdout.strip()) if found.returncode == 0 else None

    def present(self):
        """installed(), for a caller that also knows an app told by_tool."""
        return self.installed()

    def resuming(self, saved, seen_at):
        """Why a session is not to be reopened now: this app may still resume it
        itself, and then two run on one transcript. "" when it will not.
        `saved`: this app is the one it is known to have been in. `seen_at`:
        when the list that does not show it running began to be read (None:
        now)."""
        return ""

    def open_window(self, cmd, deadline):
        """open_window() for this app: "" or what went wrong."""
        try:
            done = subprocess.run(["osascript", "-e", self.run_script(cmd)], capture_output=True,
                                  text=True, errors="replace", timeout=deadline)
        except subprocess.TimeoutExpired:
            return f"{self.label} did not answer in {deadline:g}s"
        except OSError as ex:
            return f"could not reach {self.label} ({type(ex).__name__})"
        return f"could not open a window - {self.trouble(done.returncode, done.stderr)}" if done.returncode else ""

    def jump_args(self, device):
        """osascript's arguments that bring the tab showing `device` (/dev/ttysNNN)
        to the front: a script that takes the device as its argument - never
        in its text - and says where focus landed."""
        raise NotImplementedError

    def jump(self, device, deadline):
        """focus() for this app: what its jump script says, or what went wrong."""
        try:
            done = subprocess.run(["osascript", *self.jump_args(device)], capture_output=True,
                                  text=True, errors="replace", timeout=deadline)
        except subprocess.TimeoutExpired:
            return f"{self.label} did not answer in {deadline:g}s"
        except OSError as ex:
            return f"could not reach {self.label} ({type(ex).__name__})"
        return (done.stdout or "").strip() or (
            self.trouble(done.returncode, done.stderr) if done.returncode else "done")

    def trouble(self, returncode, stderr):
        """What went wrong with an osascript to this app, in words a screen can
        show: its Apple Event code, never its message - which quotes paths and
        tab names. -1712 is the app not answering, not a refusal; a negative
        status is a signal, not a number to show."""
        code = ae_error_code(stderr)
        if code == AE_TIMED_OUT:
            return f"{self.label} did not answer ({code})"
        if code:
            return f"{self.label} refused ({code})"
        return "osascript was stopped by a signal" if returncode < 0 else f"osascript failed (exit {returncode})"

    def titles(self, timeout=5.0, procs=None):
        """Ask the app once: tty -> the name its tab shows, {} when it answered
        with no tabs, None when it was not asked or did not answer - the list is
        still worth showing without the names on the tabs. A scan never waits
        for the gate."""
        out = self.ask(["-e", self.titles_script()], timeout=timeout, procs=procs)
        return parse_titles(out) if out is not None else None


class ITerm2(App):
    key, label, script_name, gate = "iterm2", "iTerm2", "iTerm2", "iterm-ae"
    shells_outlive_it = True
    term_program, bundle_id = "iTerm.app", "com.googlecode.iterm2"

    def installed(self):
        return self.on_disk()

    def is_app(self, name):
        return name == "iTerm2"                   # whatever the bundle is called

    def is_host(self, name):
        # its session daemon keeps every shell alive after iTerm2 quits, with the
        # same parent - and not one of them has a window then (ttys: None).
        # ucomm keeps 16 characters
        return self.is_app(name) or name.startswith("iTermServer-")

    def ttys(self, ps_output, procs_output):
        """The terminals iTerm2 shows, from ps alone: a pane's first process is
        started by iTerm2's session daemon (iTermServer-*), or by iTerm2 itself
        when it runs without one. Measured 2026-09-29: 28 of 28 panes, the same
        set the AppleScript answer gave. Parents are known by the kernel's name
        for their program, from `procs_output` (`ps -eo pid,tty,uid,ucomm`),
        never by a command line or argv[0].

        This used to come from asking iTerm2. Those asks, each leaving a handler
        thread stuck inside a wedged iTerm2, used up its 512 worker threads and
        froze it - so what a window IS no longer costs an Apple Event.

        None when no iTerm2 app of ours is running: the daemon keeps every shell
        alive after iTerm2 quits, with the same parent, and not one has a window.
        """
        return super().ttys(ps_output, procs_output)

    # every launch script starts with AE_PROBE, which writes nothing
    head = 'tell application "iTerm2"\n  %s\n  activate\n' % AE_PROBE

    @staticmethod
    def _on_pane(device, body):
        """A script that runs `body` (its own lines, on `s`) on the pane whose
        tty is `device`, and answers "none" when no pane has it. `s` is
        iTerm2's own answer to `whose tty is`, which names the pane by its id
        ("session id ... of tab 1 of window id ...", measured 2026-10-22): a
        loop item is a reference by index ("item 1 of every session of item 1
        of every tab of ..."), and a jump that reorders the windows between two
        events points it at another pane. By id, a pane that moved is an error,
        never another pane. A tab it cannot even read is passed over."""
        return ('tell application "iTerm2"\n'
                '  repeat with w in windows\n'
                '    repeat with t in tabs of w\n'
                '      set found to {}\n'
                '      try\n'
                '        set found to (sessions of t whose tty is %s)\n'
                '      end try\n'
                '      if found is not {} then\n'
                '        set s to item 1 of found\n%s'
                '      end if\n'
                '    end repeat\n'
                '  end repeat\n'
                'end tell\n'
                'return "none"\n' % (applescript_str(device), body))

    def screen_script(self, device):
        """AppleScript for what the pane on `device` shows: "pane:" and its text."""
        return self._on_pane(device, '          return "pane:" & (contents of s)\n')

    # the box at the bottom of a screen, compared by code point (same): measured,
    # AppleScript's own `is` takes a no-break space for a space, also when it
    # considers white space. Handlers of their own: outside the tell, so what
    # they do to the text is done here - inside it, "paragraphs of (contents of
    # s)" was one event to iTerm2, and it failed (-1700, measured) - and a test
    # runs them on a screen with no app to reach
    BOX_HANDLERS = ('on boxAtBottom(screen, want)\n'
                    '  set ps to paragraphs of screen\n'
                    '  set n to count of ps\n'
                    '  repeat while n > 0\n'
                    '    if not blank(item n of ps) then exit repeat\n'
                    '    set n to n - 1\n'
                    '  end repeat\n'
                    '  repeat with b from n to (n - %d) by -1\n'
                    '    if b > 2 then\n'
                    '      if same(item (b - 2) of ps, item 1 of want) and '
                    'same(item (b - 1) of ps, item 2 of want) and '
                    'same(item b of ps, item 3 of want) then return true\n'
                    '    end if\n'
                    '  end repeat\n'
                    '  return false\n'
                    'end boxAtBottom\n'
                    'on same(a, b)\n'
                    '  if (count of a) is not (count of b) then return false\n'
                    '  if a is "" then return true\n'
                    '  return (id of a) is (id of b)\n'
                    'end same\n'
                    'on blank(p)\n'
                    '  repeat with c in (characters of p)\n'
                    '    if (id of (contents of c)) is not in {32, 9, 160} then return false\n'
                    '  end repeat\n'
                    '  return true\n'
                    'end blank\n' % BOX_UNDER)

    def compact_script(self, device, box):
        """AppleScript that types /compact into the pane on `device` while the
        box at the bottom of its screen is still `box` (empty_prompt's three
        lines): "typed" or "changed". The box is the screen's: each line a literal."""
        want = "{%s}" % ", ".join(applescript_str(line) for line in box)
        body = ('          if my boxAtBottom(contents of s, %s) then\n'
                '            tell s to write text "/compact"\n'
                '            return "typed"\n'
                '          end if\n'
                '          return "changed"\n' % want)
        return self._on_pane(device, body) + self.BOX_HANDLERS

    def jump_args(self, device):
        return [os.path.join(HERE, "jump.applescript"), device]

    def titles_script(self):
        """AppleScript for "what does each tab SAY", in one round trip.

        Bulk on purpose. Asking each session for its `tab.title` variable costs
        a round trip apiece - 1.6s for 25 sessions against 0.18s for this - and
        it does not even answer the question: measured 2026-09-21, both
        `tab.title` and `current session of tab` resolve to the WINDOW's current
        tab, so ten sessions in ten different tabs all reported one title.

        A session's own `name` is what the tab displays whenever that session is
        the tab's active pane, which is every tab that was never split. In a
        split tab the inactive pane reports its own name rather than the tab's -
        still the truth about that session, just not the string painted on the
        tab.
        """
        return (
            'tell application "iTerm2"\n'
            '  set d to (ASCII character 9)\n'
            '  set out to ""\n'
            '  repeat with w in windows\n'
            '    set ttyGroups to tty of sessions of every tab of w\n'
            '    set nameGroups to name of sessions of every tab of w\n'
            '    repeat with i from 1 to count of ttyGroups\n'
            '      set ts to item i of ttyGroups\n'
            '      set ns to item i of nameGroups\n'
            '      repeat with j from 1 to count of ts\n'
            '        set out to out & (item j of ts) & d & (item j of ns) & linefeed\n'
            '      end repeat\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return out\n'
            'end tell\n'
        )

    def panes_script(self):
        """AppleScript listing every pane as tty<TAB>unique id<TAB>name, one a
        line.

        The unique id is what a restore needs: iTerm2 gives a restored pane the
        id it had before the restart (PTYSession.m adopts the saved "Session
        GUID" on system window restoration and on the startup arrangement), so a
        save can name the pane a session was in and a restore can put it back
        there.
        """
        return (
            'tell application "iTerm2"\n'
            '  set d to (ASCII character 9)\n'
            '  set out to ""\n'
            '  repeat with w in windows\n'
            '    set ttyGroups to tty of sessions of every tab of w\n'
            '    set idGroups to unique id of sessions of every tab of w\n'
            '    set nameGroups to name of sessions of every tab of w\n'
            '    repeat with i from 1 to count of ttyGroups\n'
            '      set ts to item i of ttyGroups\n'
            '      set us to item i of idGroups\n'
            '      set ns to item i of nameGroups\n'
            '      repeat with j from 1 to count of ts\n'
            '        set out to out & (item j of ts) & d & (item j of us) & d & (item j of ns) & linefeed\n'
            '      end repeat\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return out\n'
            'end tell\n'
        )

    def panes(self, timeout=5.0, direct=False, may_start=False):
        """Ask iTerm2 for its panes (parse_panes). In the background (a save)
        through the gate: None when it was not asked, and the save keeps the
        panes it knew. `direct` is for a restore - something you do, which asks
        iTerm2 itself and gets {} when it cannot, and then opens windows, as it
        always did. Guarded (D13) unless `may_start`: a check opens nothing, so
        its ask must not start iTerm2; --open sends it a window anyway, and its
        restored panes are worth finding as they always were."""
        if direct:
            script = self.panes_script() if may_start else guarded(self, self.panes_script())
            try:
                done = subprocess.run(["osascript", "-e", script],
                                      capture_output=True, text=True, errors="replace", timeout=timeout)
            except (OSError, subprocess.SubprocessError):
                return {}
            return parse_panes(done.stdout) if done.returncode == 0 else {}
        out = self.ask(["-e", self.panes_script()], timeout=timeout, wait=PANES_WAIT)
        return parse_panes(out) if out is not None else None

    def run_script(self, cmd):
        """One iTerm2 window running one command. The single-session case of the
        restore script, used when a click lands on a session that is no longer
        up."""
        if not cmd:
            return ""
        return (self.head +
                '  set w to (create window with default profile)\n'
                '  tell current session of w\n'
                '    write text %s\n  end tell\nend tell\n' % applescript_str(cmd))

    def open_script(self, items):
        """AppleScript that reopens sessions: `items` is [(pane unique id or
        None, command)] - into that pane when an id is given, else in a new
        window.

        The script returns the ids of the panes it wrote into, one a line, so
        the caller can tell a pane that closed in the meantime from one that was
        filled. A pane is idle by `ps`, which cannot see a line typed and not
        sent: ^E ^U clears it first (^E because ^U clears only left of the
        cursor in bash, fish and zsh's vi-insert), so the resume line is never
        appended to "rm -rf ". A shell in vi command mode reads the line as
        commands; that is not handled.

        Each pane is tried on its own and written at most once: a pane closing
        in the middle must not stop the script before it returns what it wrote.
        """
        lines, fills = [], []
        for uid, cmd in items or []:
            if uid:
                fills.append((uid, cmd))
                continue
            # the window by name: `current window` is asked for as an event of
            # its own, and a click on another window in between - seconds, when
            # iTerm2 is slow - would put the resume line into that window's pane
            lines.append("  set w to (create window with default profile)")
            lines.append("  tell current session of w")
            lines.append("    write text %s" % applescript_str(cmd))
            lines.append("  end tell")
        if not lines and not fills:
            return ""
        head = ['  set done to ""']
        if fills:
            head += ["  repeat with w in windows", "    repeat with t in tabs of w",
                     "      repeat with s in sessions of t",
                     # a pane it cannot even read had nothing written to it:
                     # passed over, whatever the error
                     "        set u to \"\"",
                     "        try",
                     "          set u to unique id of s",
                     "        end try",
                     "        try",
                     "          if done does not contain u then"]
            for i, (uid, cmd) in enumerate(fills):
                head.append("            %s u is %s then" % ("if" if i == 0 else "else if",
                                                            applescript_str(uid)))
                head.append("              tell s to write text"
                            " ((ASCII character 5) & (ASCII character 21)) newline no")
                head.append("              tell s to write text %s" % applescript_str(cmd))
                head.append("              set done to done & u & linefeed")
            # only a pane that is gone (-1728, -1719) is passed over: anything
            # else - a write that timed out (-1712), iTerm2 dying under it (-609,
            # -600) - may come after the resume line went in. Raised, or it reads
            # as a closed pane and the session is launched a second time
            head += ["            end if", "          end if",
                     "        on error errMsg number errNum",
                     "          if errNum is not in {-1728, -1719} then error errMsg number errNum",
                     "        end try",
                     "      end repeat", "    end repeat", "  end repeat"]
        body = "\n".join(head + lines + ["  return done"])
        return self.head + '%s\nend tell\n' % body


class TerminalApp(App):
    """Terminal.app. Measured 2026-09-29: a tab's first process is the `login`
    Terminal.app starts on its tty; there is no daemon, so its shells end with
    it. A tab has no lasting id and no split panes; its `custom title` is the
    title a program sets (Claude Code's "✳ topic"). A tab's `contents` is its
    screen text, and is never read."""

    key, label, script_name, gate = "terminal", "Terminal.app", "Terminal", "terminal-ae"
    term_program = "Apple_Terminal"
    ask_only_for_sessions = True
    # every launch script starts with AE_PROBE, which writes nothing
    head = 'tell application "Terminal"\n  %s\n  activate\n' % AE_PROBE

    def run_script(self, cmd):
        """One Terminal.app window running one command: `do script` with no tab
        to run in opens a window of its own."""
        if not cmd:
            return ""
        return self.head + '  do script %s\nend tell\n' % applescript_str(cmd)

    def open_script(self, items):
        """A new window for each (pane id, command) in `items`, the ids ignored:
        a restore does not fill the windows Terminal.app reopens (D8, #30). It
        answers nothing - no pane was written into."""
        # A chosen limit: a restore
        # opens each Terminal.app session in a new window and never fills the
        # tabs Terminal.app reopened itself - they stay beside it (#30). Upgrade
        # when the #30 probe shows a relaunched Terminal.app keeps a tab's tty
        # or custom title.
        cmds = [cmd for _uid, cmd in items or [] if cmd]
        if not cmds:
            return ""
        body = "".join('  do script %s\n' % applescript_str(cmd) for cmd in cmds)
        return self.head + body + '  return ""\nend tell\n'

    def is_app(self, name):
        return name == "Terminal"

    def jump_args(self, device):
        # a constant here, not a file: the brew formula ships *.py by pattern and
        # AppleScript files by name (D9)
        return ["-e", _TERMINAL_JUMP, device]

    def titles_script(self):
        """tty<TAB>custom title, one tab a line - two events a window."""
        return (
            'tell application "Terminal"\n'
            '  set d to (ASCII character 9)\n'
            '  set out to ""\n'
            '  repeat with w in windows\n'
            '    set ts to tty of every tab of w\n'
            '    set ns to custom title of every tab of w\n'
            '    repeat with j from 1 to count of ts\n'
            '      set out to out & (item j of ts) & d & (item j of ns) & linefeed\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return out\n'
            'end tell\n'
        )


# Terminal.app's jump (TerminalApp.jump_args). The window by id, as in
# jump.applescript: `repeat with w in windows` hands back an index-based
# reference, and raising a window reorders them - the jump would then raise the
# window next to the one asked for. Then it says where focus landed.
_TERMINAL_JUMP = """on run argv
  set target to item 1 of argv
  tell application "Terminal"
    set winId to missing value
    set tabNo to 0
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        try
          if (tty of t) is target then
            set winId to id of w
            set tabNo to i
          end if
        end try
      end repeat
    end repeat
    if winId is missing value then return "not found: " & target
    set selected of tab tabNo of window id winId to true
    set index of window id winId to 1
    activate
    try
      set landed to tty of selected tab of front window
    on error
      set landed to "unknown"
    end try
  end tell
  if landed is target then return "focused " & target
  return "asked for " & target & " but landed on " & landed
end run
"""

# Rex's command line tool, inside the server it installs: on PATH only in a pane
# how focus() says that it went there: it is in front, or - when nothing says
# which window is (Rex, with several) - it was asked for
WENT = ("focused ", "asked Rex for ")
WINDOW_SIZE = 100       # points: Rex's helper windows are 30 to 64 high (1.0.2)
_CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_UTF8 = 0x08000100              # kCFStringEncodingUTF8
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"


def _all_windows(on_screen_only=False):
    """(pid, layer, width, height) of each window, or None (_window_server)."""
    there = _window_server(on_screen_only)
    return None if there is None else [(pid, layer, *frame[2:]) for pid, layer, frame, _number in there]


def _frames(pid):
    """{number: (x, y, width, height)} of the app's ordinary windows, on every
    desktop - or None when the window server cannot be asked."""
    there = _window_server()
    return None if there is None else {number: frame for owner, layer, frame, number in there
                                       if owner == pid and layer == 0 and min(frame[2:]) > WINDOW_SIZE}


def _window_server(on_screen_only=False):
    """(pid, layer, (x, y, width, height), number) of each window, by the window
    server's word - no permission is needed for that much - or None when it cannot
    be asked. Not only those on the screen, unless asked: one that is minimized, or
    on another desktop, is a window its app may have to show."""
    ref, number = ctypes.c_void_p, 4                    # kCFNumberSInt64Type
    try:
        cg, cf = ctypes.CDLL(_CORE_GRAPHICS), ctypes.CDLL(_CORE_FOUNDATION)
        for fn, gives, takes in (
                (cg.CGWindowListCopyWindowInfo, ref, [ctypes.c_uint32, ctypes.c_uint32]),
                (cf.CFArrayGetCount, ctypes.c_long, [ref]),
                (cf.CFArrayGetValueAtIndex, ref, [ref, ctypes.c_long]),
                (cf.CFDictionaryGetValue, ref, [ref, ref]),
                (cf.CFNumberGetValue, ctypes.c_bool, [ref, ctypes.c_long, ref]),
                (cg.CGRectMakeWithDictionaryRepresentation, ctypes.c_bool, [ref, ref]),
                (cf.CFRelease, None, [ref])):
            fn.restype, fn.argtypes = gives, takes
        owner, layer, bounds, its_number = (ref.in_dll(cg, "kCGWindow" + name)
                                            for name in ("OwnerPID", "Layer", "Bounds", "Number"))
    except (OSError, AttributeError, ValueError):
        return None
    listed = cg.CGWindowListCopyWindowInfo(16 | bool(on_screen_only), 0)    # 16: without the desktop
    if not listed:
        return None

    def value(window, key):
        held, out = cf.CFDictionaryGetValue(window, key), ctypes.c_int64(-1)
        if held:
            cf.CFNumberGetValue(held, number, ctypes.byref(out))
        return out.value

    def frame(window):
        held, rect = cf.CFDictionaryGetValue(window, bounds), (ctypes.c_double * 4)()   # a CGRect
        if held:
            cg.CGRectMakeWithDictionaryRepresentation(held, rect)
        return tuple(rect)
    try:
        return [(value(w, owner), value(w, layer), frame(w), value(w, its_number)) for w in
                (cf.CFArrayGetValueAtIndex(listed, i) for i in range(cf.CFArrayGetCount(listed)))]
    finally:
        cf.CFRelease(listed)


def _screens():
    """(x, y, width, height) of each screen, or [] when macOS does not say."""
    class Rect(ctypes.Structure):
        _fields_ = [(name, ctypes.c_double) for name in ("x", "y", "width", "height")]
    try:
        cg = ctypes.CDLL(_CORE_GRAPHICS)
        cg.CGDisplayBounds.restype, cg.CGDisplayBounds.argtypes = Rect, [ctypes.c_uint32]
        ids, count = (ctypes.c_uint32 * 32)(), ctypes.c_uint32()
        if cg.CGGetActiveDisplayList(32, ids, ctypes.byref(count)):
            return []
        return [(b.x, b.y, b.width, b.height) for b in map(cg.CGDisplayBounds, ids[:count.value])]
    except (OSError, AttributeError):
        return []


def _on_a_screen(frame, screens):
    """The frame, or - when its middle is on no screen now - the same on the nearest
    one, no larger than that."""
    x, y, width, height = frame
    middle = x + width / 2, y + height / 2

    def off(screen):
        return sum(max(low - at, 0, at - low - size) ** 2 for low, size, at in zip(screen[:2], screen[2:], middle))
    if not screens or not min(map(off, screens)):
        return tuple(frame)
    left, top, wide, high = min(screens, key=off)
    width, height = min(width, wide), min(height, high)
    return (min(max(x, left), left + wide - width), min(max(y, top), top + high - height), width, height)


_APPLICATION_SERVICES = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"


class _AppWindows:
    """A running app's windows through Accessibility: their titles, whether one
    shows a terminal, and one brought up. Each answer is waited for until `end`
    at most. What macOS hands over is held until close()."""

    def __init__(self, ax, cf, pid, end):
        self.ax, self.cf, self.pid, self.end, self.held, self.away = ax, cf, pid, end, [], None
        self.app = self._hold(ax.AXUIElementCreateApplication(pid))

    def _hold(self, ref):
        if ref:
            self.held.append(ref)
        return ref

    def close(self):
        while self.held:
            self.cf.CFRelease(self.held.pop())

    def _name(self, text):
        return self._hold(self.cf.CFStringCreateWithCString(None, text.encode(), _UTF8))

    def _get(self, element, name):
        left = self.end - time.monotonic()
        if left <= 0:
            return None
        self.ax.AXUIElementSetMessagingTimeout(element, min(left, 1.0))
        out = ctypes.c_void_p()
        failed = self.ax.AXUIElementCopyAttributeValue(element, self._name(name), ctypes.byref(out))
        return None if failed else self._hold(out.value)

    def _text(self, element, name):
        ref = self._get(element, name)
        if not ref or self.cf.CFGetTypeID(ref) != self.cf.CFStringGetTypeID():
            return ""
        room = ctypes.create_string_buffer(4096)
        return (room.value.decode("utf-8", "replace")
                if self.cf.CFStringGetCString(ref, room, len(room), _UTF8) else "")

    def _list(self, element, name):
        ref = self._get(element, name)
        if not ref or self.cf.CFGetTypeID(ref) != self.cf.CFArrayGetTypeID():
            return []
        return [self.cf.CFArrayGetValueAtIndex(ref, i) for i in range(self.cf.CFArrayGetCount(ref))]

    def titles(self):
        return [(w, self._text(w, "AXTitle")) for w in self._list(self.app, "AXWindows")]

    def number(self, window):
        """The window server's number for it, the same as long as it is open - or
        None. The call is not a public one."""
        ask, out = getattr(self.ax, "_AXUIElementGetWindow", None), ctypes.c_uint32()
        return out.value if ask and ask(window, ctypes.byref(out)) == 0 and out.value else None

    def here(self, window):
        """Is it on this desktop? AXWindows leaves out the others (macOS 27.2)."""
        return any(self.cf.CFEqual(window, w) for w in self._list(self.app, "AXWindows"))

    def elsewhere(self, end, aside):
        """titles() of the windows on other desktops. They are looked for once:
        it takes time. A window named after the session `aside` is left out."""
        if self.away is None:
            self.away = self._by_number(end, f" - {aside}")
        listed = self._list(self.app, "AXWindows")
        return [(w, self._text(w, "AXTitle")) for w in self.away
                if not any(self.cf.CFEqual(w, other) for other in listed)]

    def _by_number(self, end, aside):
        """The app's windows, each asked for by its number, as macOS has no list
        of them - until there are as many as the window server counts. The call
        is not a public one: without it there are none."""
        make = getattr(self.ax, "_AXUIElementCreateWithRemoteToken", None)
        until, found = min(end - 0.5, time.monotonic() + REX_AWAY_WAIT), []
        there = _all_windows()
        # Rex has a hidden one of 330 x 200 too
        count = None if there is None else sum(
            1 for pid, layer, width, height in there
            if pid == self.pid and layer == 0 and min(width, height) > 2 * WINDOW_SIZE)
        numbers = itertools.count()
        while make and len(found) != count and time.monotonic() < until:
            token = struct.pack("<iiIQ", self.pid, 0, 0x636f636f, next(numbers))        # "coco"
            element = self._hold(make(self._hold(self.cf.CFDataCreate(None, token, len(token)))))
            if (element and self._text(element, "AXSubrole") == "AXStandardWindow"
                    and not self._text(element, "AXTitle").endswith(aside)):
                found.append(element)
        return found

    def shows_a_terminal(self, window):
        look = [window]
        for element in look:                    # grows as it goes: nearest first
            if self._text(element, "AXRole") == "AXTextArea":
                return True
            if len(look) < 1000:
                look += self._list(element, "AXChildren")
        return False

    def _constant(self, name):
        return ctypes.c_void_p.in_dll(self.cf, name)

    def bring_up(self, window):
        """Out of the Dock when it is there, and before the app's other windows."""
        self.ax.AXUIElementSetAttributeValue(window, self._name("AXMinimized"), self._constant("kCFBooleanFalse"))
        self.ax.AXUIElementPerformAction(window, self._name("AXRaise"))
        self.ax.AXUIElementSetAttributeValue(window, self._name("AXMain"), self._constant("kCFBooleanTrue"))

    def place(self, window, frame):
        """Put it there. The app has the last word on its size."""
        for name, kind, pair in (("AXPosition", 1, frame[:2]), ("AXSize", 2, frame[2:])):     # kAXValueCGPointType, …CGSizeType
            value = self._hold(self.ax.AXValueCreate(kind, (ctypes.c_double * 2)(*pair)))
            if value:
                self.ax.AXUIElementSetAttributeValue(window, self._name(name), value)

    def in_front(self, window):
        """Is it the one the app has in front of its others, and on this
        desktop? A window becomes the main one where it is."""
        main = self._get(self.app, "AXMainWindow")
        return bool(main) and self.cf.CFEqual(main, window) and self.here(window)

    def leads(self):
        """Is the app itself in front of the others? Its main window is that at
        once, also while another app has the keys."""
        front = self._get(self.app, "AXFrontmost")
        return bool(front) and bool(self.cf.CFEqual(front, self._constant("kCFBooleanTrue")))


@contextlib.contextmanager
def app_windows(pid, end):
    """The app's _AppWindows, or None: macOS gives them only to a program run in
    an app it lets control the Mac (Accessibility). It is not asked for that
    here - it is a lot to give for one window, and yours to choose."""
    ref, whole = ctypes.c_void_p, ctypes.c_long
    try:
        ax, cf = ctypes.CDLL(_APPLICATION_SERVICES), ctypes.CDLL(_CORE_FOUNDATION)
        for fn, gives, takes in (
                (ax.AXIsProcessTrusted, ctypes.c_bool, []),
                (ax.AXUIElementCreateApplication, ref, [ctypes.c_int]),
                (ax.AXUIElementSetMessagingTimeout, ctypes.c_int32, [ref, ctypes.c_float]),
                (ax.AXUIElementCopyAttributeValue, ctypes.c_int32, [ref, ref, ref]),
                (ax.AXUIElementSetAttributeValue, ctypes.c_int32, [ref, ref, ref]),
                (ax.AXUIElementPerformAction, ctypes.c_int32, [ref, ref]),
                (ax.AXValueCreate, ref, [ctypes.c_uint32, ref]),
                (cf.CFStringCreateWithCString, ref, [ref, ctypes.c_char_p, ctypes.c_uint32]),
                (cf.CFStringGetCString, ctypes.c_bool, [ref, ctypes.c_char_p, whole, ctypes.c_uint32]),
                (cf.CFGetTypeID, ctypes.c_ulong, [ref]),
                (cf.CFStringGetTypeID, ctypes.c_ulong, []),
                (cf.CFArrayGetTypeID, ctypes.c_ulong, []),
                (cf.CFArrayGetCount, whole, [ref]),
                (cf.CFArrayGetValueAtIndex, ref, [ref, whole]),
                (cf.CFEqual, ctypes.c_bool, [ref, ref]),
                (cf.CFDataCreate, ref, [ref, ctypes.c_char_p, whole]),
                (cf.CFRelease, None, [ref])):
            fn.restype, fn.argtypes = gives, takes
        allowed = ax.AXIsProcessTrusted()
        by_number = getattr(ax, "_AXUIElementCreateWithRemoteToken", None)
        if by_number:
            by_number.restype, by_number.argtypes = ref, [ref]
        its_number = getattr(ax, "_AXUIElementGetWindow", None)
        if its_number:
            its_number.restype, its_number.argtypes = ctypes.c_int32, [ref, ref]
    except (OSError, AttributeError):
        allowed = False
    if not allowed:
        yield None
        return
    windows = _AppWindows(ax, cf, pid, end)
    try:
        yield windows
    finally:
        windows.close()


def windows_of(pids):
    """How many ordinary windows these processes have, or None when nothing
    says. An app also has some it never shows, as thin as a menu bar."""
    there = _all_windows()
    return None if there is None else sum(
        1 for pid, layer, width, height in there
        if pid in pids and layer == 0 and min(width, height) > WINDOW_SIZE)


# Which window of Rex a tab was last open in. Rex does not say, and it shows a tab in
# the window that is in front. {"app": Rex's pid, "tabs": {a window's name, or a tab's
# id: the window's number}}, the last one noted at the end. A number is good for one
# run of Rex: what another run had is thrown away.
TABS_KEPT = 500


def tabs_path():
    """Beside ccwho's other files: CCWHO_DIR, or ~/.ccwho."""
    return os.path.join(os.environ.get("CCWHO_DIR") or os.path.expanduser("~/.ccwho"), "rex-tabs.json")


def _tabs_noted(app):
    """What is noted of this run of Rex; {} when nothing readable is."""
    try:
        with open(tabs_path(), encoding="utf-8") as f:
            book = json.load(f)
        return dict(book["tabs"]) if book["app"] == app else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _note_tabs(app, seen):
    """Add {name or id: window number}. Never a reason a jump or a scan fails: with no
    note, a tab comes up in the window of its session that is in front."""
    tabs = _tabs_noted(app)
    new = {key: number for key, number in seen.items() if number is not None and tabs.get(key) != number}
    if not new:
        return
    tabs = {**{key: number for key, number in tabs.items() if key not in new}, **new}
    with contextlib.suppress(OSError, ValueError):
        _write_beside(tabs_path(), {"app": app, "tabs": dict(list(tabs.items())[-TABS_KEPT:])})


# Rex's windows as they were, to open them again: its server brings back sessions, tabs
# and panes, and its app opens one window (2026-12-31). {"run": the app's run, "asked":
# when Rex was last asked for names, "looked": were the other desktops looked at,
# "first": the number of the first window of this run,
# "windows": [the front one first], "before": those of the run before, until they are
# back}. A window is {"number", "name", "session", "label", "tab": "" when nothing says
# which, "frame"}, with "guess" when its name does not say the tab (it is asked for again:
# tabs with no title have one name), and "gone": since when it is closed; one of before has "missing": since
# when, and "back": the number of the window of this run that has it.
REX_WINDOW_GONE = 120.0         # Rex closes them one by one as it quits: until then a closed one counts
REX_NAMES_EVERY = 15.0          # a name that changed costs some calls of Rex's tool
REX_STILL_WANTED = 3 * 86400.0  # after so long in a run without them, you did without them: a weekend counts
REX_WINDOWS_BACK = 30.0


def windows_path():
    return os.path.join(os.path.dirname(tabs_path()), "rex-windows.json")


def _windows_noted():
    """The book, with what is not readable in it left out. OSError when the file is
    there and cannot be read: that is no empty book, to write over it."""
    def window(its):
        try:
            return (all(isinstance(its[key], str) for key in ("name", "session", "label", "tab"))
                    and isinstance(its["number"], int) and len(its["frame"]) == 4
                    and all(isinstance(n, (int, float)) for n in [*its["frame"], *(its.get(key, 0) for key in ("gone", "missing", "back"))]))
        except (KeyError, TypeError, AttributeError):
            return False
    try:
        with open(windows_path(), encoding="utf-8") as f:
            book = json.load(f)
    except (FileNotFoundError, ValueError, RecursionError):
        book = None
    book = book if isinstance(book, dict) else {}
    return {"run": book.get("run") if isinstance(book.get("run"), str) else "", "looked": book.get("looked") is True,
            **{key: book.get(key) if isinstance(book.get(key), (int, float)) else 0 for key in ("asked", "first")},
            **{key: [w for w in book.get(key) if window(w)] if isinstance(book.get(key), list) else []
               for key in ("windows", "before")}}


def _book_of(run, book, now):
    """The book for this run of the app: at its first note, what the run before had
    open is what was open before - with what that one still missed, if it was short."""
    if book["run"] == run:
        return book
    had = [{**{key: value for key, value in w.items() if key != "gone"}, "missing": now} for w in book["windows"]]
    newer, older, before = {_shows(w): w for w in had}, set(), []
    for w in book["before"]:            # in their order; not one that was back, and that you closed
        older.add(_shows(w))
        if _shows(w) in newer:
            before.append(newer[_shows(w)])
        elif "back" not in w and _wanted(w, now):
            before.append(w)
    return {"run": run, "asked": 0, "looked": False, "first": 0, "windows": [],
            "before": [w for w in had if _shows(w) not in older] + before}


def _wanted(window, now):
    return now - window.get("missing", now) < REX_STILL_WANTED


def _shows(window):
    return window["session"], window["tab"]


def _missing(book):
    """Those of before that no window has had since, once each."""
    seen, found = {w["session"] for w in book["windows"] if "gone" not in w}, []
    seen |= {w["session"] for w in book["before"] if w["tab"]}      # one of no known tab adds nothing to those
    tabs = {_shows(w) for w in book["before"] if "back" in w}
    for w in book["before"]:
        if _shows(w) not in tabs and (w["tab"] or w["session"] not in seen):
            found.append(w)
            tabs.add(_shows(w))
    return found


def _back(book):
    """Note which of before are back. A window has the one whose tab it shows, and the
    window Rex opened by itself ("first") has one whatever you went to in it: else there
    would be one more than before. One that you close keeps the one it had: closed."""
    shows = {w["number"]: _shows(w) for w in book["windows"]}
    book["first"] = first = book["first"] or min(shows, default=0)
    had = next((_shows(w) for w in book["before"] if w.get("back") == first), None)
    before = [{key: value for key, value in w.items() if key != "back" or value not in shows}
              for w in book["before"]]
    for w in before:
        number = next((n for n in sorted(shows, key=lambda n: n != first) if shows[n] == _shows(w)), None)
        if number is not None:
            w["back"] = number
    if first in shows and not any(w.get("back") == first for w in before):
        left = [w for w in before if "back" not in w]
        if left:
            min(reversed(left), key=lambda w: (_shows(w) != had, w["session"] != shows[first][0]))["back"] = first
    book["before"] = before
    if not _missing(book):
        book["before"] = []         # all back


def _write_beside(path, what):
    """Whole or not at all. OSError when it cannot be."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(what, f)
        os.replace(tmp, path)
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _unmarked(title):
    """A title without the mark Claude Code moves before it as it works."""
    return re.sub(r"^\W+", "", title) or title


REX_CLI = os.path.expanduser("~/Library/Application Support/com.superlogical.rex/RexServer/"
                             "Versions/Current/Rex Server.app/Contents/MacOS/rex")


REX_PANE_WAIT = 1.5             # one pane that never answers does not use up a jump
# which window it is takes three calls or more, one after the other: they had 1.5 s
# together, and on a busy Mac the first took it (2026-12-29)
REX_WINDOW_WAIT = 3.0
# its New Tab says yes before the tab is there, and `open` before Rex is in
# front (0.3 s each, measured)
REX_TAB_WAIT = 3.0
# to look for its windows on other desktops: 1,500 numbers in 0.4 s, on a busy
# Mac in 2.4 (2026-12-28). After 19 hours the newest had the number 408
REX_AWAY_WAIT = 1.5
# to show the session, the pane, bring the app and look which pane is in front:
# their own time, however long the pane was looked for. On a busy Mac each took up
# to 0.9 s, and Rex was asked and then left behind another app (2026-12-29)
REX_FINISH = 4.0
# once its window is in front, Rex can give the focus back to the pane that had it
# there: the pane asked for is watched this long, and asked for again
REX_STAYS = 0.5
REX_HIDES = 3.0                 # its quick terminal is off the screen by then, on a busy Mac too
HIDE_QUICK = 5.0                # to find out that a pane is the quick terminal's: four steps
REX_ASK_AGAIN = 0.2             # between two asks: its window takes a moment to settle
# of that, what a second look for the window leaves: to bring the app, and look
REX_AFTER_A_LOOK = 2.0
# before that, for the window of the session to come up: Rex is asked if it would do
# it (0.9 s on a busy Mac), and macOS goes to another desktop in 1.8 s
REX_COMES_UP = 3.0
_FRONT_PID = re.compile(r'\bpid"?\s*=\s*(\d+)')
# Rex resumes what its panes ran: 4 s after its server's start, measured on an
# idle Mac; a Mac that has just started is slower
REX_RESUMES = 60.0


class _RexSaid(Exception):
    """A call to Rex that gave no answer; its text is what a screen can show.
    `gone`: what was asked about is not there (any more). `down`: its server
    was not reached. `here`: False when the app has no place for it now."""

    def __init__(self, text, gone=False, down=False, here=True):
        super().__init__(text)
        self.gone, self.down, self.here = gone, down, here


class Rex(App):
    """Rex. Measured 2026-12-26 (app 1.0.2): a server (ucomm `rex`, no tty)
    starts each pane's first process and lives on when the app (ucomm `Rex`)
    quits. Told by its command line tool, never by Apple Event. Showing a pane
    needs Remote Control on in its settings, which only the user turns on.

    A Rex "window" is a tab, and a "block" a pane; the app's window shows one
    session, a named group of tabs. The quick terminal is a session too, and
    asked for by id it opens in the app's window: a jump leaves it alone."""

    key, label, term_program, bundle_id = "rex", "Rex", "rex", "com.superlogical.rex"
    ask_only_for_sessions = True
    shells_outlive_it = True
    by_tool = True
    quick_session = "quick-terminal"
    terminal_block = "com.superlogical.terminal"
    shell = {"block": {"flavor": "com.superlogical.terminal.shell"}}

    def is_app(self, name):
        return name == "Rex"

    def is_host(self, name):
        return name == "rex"

    def owners_in(self, table, rows):
        # the tool has the server's ucomm: one on a tty is somebody's command
        return super().owners_in({pid: row for pid, row in table.items()
                                  if not (row[0] and self.is_host(row[2]))}, rows)

    def installed(self):
        """False, for a list opened before by_tool: it keeps its old ccwho.py,
        which would send an osascript to whatever this says is here."""
        return False

    def present(self):
        """The app, not its tool: that may be missing while a new version of it
        is put there - and a session it had must not open elsewhere then."""
        return self.on_disk()

    def titles(self, timeout=5.0, procs=None):
        """None of its own: a row shows Claude Code's title."""
        return {}

    def open_script(self, items):
        """Nothing: no osascript opens a tab in it (by_tool)."""
        return ""

    def _run(self, argv, end, **kw):
        left = end - time.monotonic()
        if left <= 0:                   # nothing starts once the time is up
            raise subprocess.TimeoutExpired(argv, 0)
        return subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=left, **kw)

    def _call(self, end, method, args=None):
        """One call of its server's API: the answer, or _RexSaid - an exit code,
        never Rex's text, which quotes names and paths."""
        # a pane's REX_* would name that pane, its session or another server
        env = {k: v for k, v in os.environ.items() if not k.startswith("REX_")}
        try:
            done = self._run([REX_CLI, "--autostart=false", "api", "call", method,
                              json.dumps(args or {})],
                             end, env=env)
        except FileNotFoundError:
            raise _RexSaid("Rex's command line tool was not found") from None
        except OSError as ex:
            raise _RexSaid(f"could not run Rex's command line tool ({type(ex).__name__})") from None
        if done.returncode == 4:
            raise _RexSaid("Rex's server did not answer (exit 4)", down=True)
        if done.returncode and "code=refused" in (done.stderr or ""):
            raise _RexSaid("Rex refused - turn on Remote Control in Rex: Settings > General"
                           if "Remote Control" in done.stderr else
                           "Rex refused to show it - open a Rex window, then try again")
        if done.returncode:
            raise _RexSaid(f"Rex could not do it (exit {done.returncode})", gone=done.returncode == 3,
                           here="code=not_supported" not in (done.stderr or ""))
        try:
            said = json.loads(done.stdout)
        except ValueError:
            said = None
        if not isinstance(said, dict):
            raise _RexSaid("Rex said something ccwho cannot read")
        return said

    def _processes(self, end):
        """The process table, as owners_in() takes it. The terminal by its
        number: for the `tty` column ps looks each process's up in /dev - 7 to
        11 s on a busy Mac (2026-12-28), and a jump, which has 5, never got to
        ask Rex. /dev is read after ps, as a scan does."""
        done = self._run(["ps", "-Ao", "pid=,ppid=,tdev=,uid=,ucomm="], end)
        names, table, rows = tty_names(), {}, []
        for line in done.stdout.splitlines():
            f = line.split(None, 4)
            if len(f) == 5 and f[0].isdigit() and f[3].isdigit():
                table[int(f[0])] = (names.get(f[2], ""), int(f[3]), f[4].strip())
                rows.append((f[0], int(f[1]) if f[1].isdigit() else -1, ""))
        if done.returncode or not table:
            raise _RexSaid("could not read the process list (ps)")
        return table, rows

    def _app_client(self, table, end):
        """The app on this Mac, as Rex's server names it."""
        apps = self.pids_in(table)
        client = next((c["client_id"] for c in self._call(end, "client.list").get("clients") or []
                       if (c.get("info") or {}).get("kind") == "app"
                       and (c.get("principal") or {}).get("pid") in apps), None)
        if client is None:
            raise _RexSaid("Rex is not open - open it, then try again")
        return client

    def _show(self, client, session, window, end):
        self._call(end, "client.perform", {
            "client_id": client, "action": "session.select",
            "args": {"session_id": session, "window_id": window}})

    def _within(self, deadline, do):
        """(do(end), "") - or (None, why not): every way Rex fails, in words."""
        try:
            return do(time.monotonic() + deadline), ""
        except subprocess.TimeoutExpired:
            return None, f"{self.label} did not answer in {deadline:g}s"
        except _RexSaid as ex:
            return None, str(ex)
        except OSError as ex:
            return None, f"could not reach {self.label} ({type(ex).__name__})"
        except (LookupError, TypeError, AttributeError, ValueError):
            return None, "Rex said something ccwho cannot read"

    def resuming(self, saved, seen_at, deadline=5.0):
        """After its server starts, Rex resumes the Claude Code sessions its
        panes ran - and until each runs, neither Rex nor ps says that it will.
        So nothing is reopened for REX_RESUMES from that start: a session moved
        to Rex since the last save is known by another app's name. One known to
        be Rex's (`saved`) also waits while Rex does not run, or cannot be
        asked; that stops no one who has Rex and does not use it. The time
        counts to `seen_at`: a list read before Rex resumed one does not show
        it, however long ago that is by now."""
        if not saved and not os.path.isfile(REX_CLI):
            return ""
        wait = int(REX_RESUMES)

        def ask(end):
            try:
                started = self._call(end, "server.status")["started_at"]
            except _RexSaid as ex:
                if ex.down and saved:
                    return ("Rex does not run, and may resume it itself when it starts"
                            f" - open Rex, then try again in {wait} s")
                raise
            began = calendar.timegm(time.strptime(started[:19], "%Y-%m-%dT%H:%M:%S"))
            up = max(0, int(time.time() - began))
            if up < wait:
                return f"Rex started {up} s ago and may resume it itself - try again in {wait - up} s"
            return ("Rex was starting when ccwho read which sessions run, and may resume it itself"
                    " - run it again" if seen_at is not None and seen_at - began < wait else "")
        said, trouble = self._within(deadline, ask)
        if trouble:
            return f"could not tell whether Rex resumes it itself ({trouble})" if saved else ""
        return said

    def _terminals(self, end):
        """Every terminal in a tab: its block -> its session. All or an error: a
        tab in a session that could not be read would look new later."""
        def blocks(sid):
            try:
                return sid, self._call(end, "session.list_blocks", {"session_id": sid}).get("blocks") or []
            except _RexSaid as ex:
                if ex.gone:                     # closed since it was listed
                    return sid, []
                raise
        sids = [s["session_id"] for s in self._call(end, "session.list").get("sessions") or []]
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return {b["block_id"]: sid for sid, found in pool.map(blocks, sids) for b in found
                    if b.get("window_id") and b.get("creator_name") == self.terminal_block}

    @contextlib.contextmanager
    def _one_tab_at_a_time(self, end):
        """One ccwho at a time makes tabs, all of its own: of two, one would take
        a tab of the other's for its own, and type into it."""
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(STATE_DIR, "rex-tab.lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise _RexSaid("another ccwho is opening a tab in Rex - try again") from None
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)

    def _new_tab(self, end):
        """(session, block) of a new tab with a shell in it: in the session the
        app shows - only the app knows which, so its own New Tab makes it, and
        what is there after it and was not before is the tab. Behind another
        app it opens a new window instead: it is brought to the front first.
        Where it has no place for a tab, in a new session."""
        table = self._processes(end)[0]
        client, before = self._app_client(table, end), self._terminals(end)
        self._refused(client, end)
        behind = self._front(end) or self._not_in_front(self.pids_in(table), end)
        if behind:
            raise _RexSaid(behind)
        try:
            self._call(end, "client.perform", {"client_id": client, "action": "client.tab.new"})
        except _RexSaid as ex:
            if ex.here:
                raise
            made = self._call(end, "session.create", {"initial_windows": [{"layout": self.shell}]})
            tab = made["initial_windows"][0]
            try:
                self._show(client, made["session_id"], tab["window_id"], end)
            except (_RexSaid, subprocess.TimeoutExpired):
                # nobody would see it, or end it. On a time of its own: `end` may be past
                with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                    self._call(time.monotonic() + REX_PANE_WAIT, "session.destroy", {"session_id": made["session_id"]})
                raise
            return made["session_id"], tab["block_ids"][0]
        until = min(end, time.monotonic() + REX_TAB_WAIT)
        while time.monotonic() < until:
            new = [(sid, b) for b, sid in self._terminals(end).items() if b not in before]
            if len(new) == 1:
                return new[0]
            if new:
                raise _RexSaid("two tabs opened in Rex at once - try again")
            time.sleep(0.05)
        raise _RexSaid("Rex opened no new tab")

    def tabs(self, count, deadline):
        """`count` new tabs, each with a shell in it, all in one session:
        ([(session, block)], why there are fewer, or ""). Nothing runs in them
        yet: type_line()."""
        made = []

        def make(end):
            with self._one_tab_at_a_time(end):
                made.append(self._new_tab(end))
                while len(made) < count:
                    tab = self._call(end, "session.new_window", {
                        "session_id": made[0][0], "layout": self.shell, "focus": False})
                    made.append((made[0][0], tab["block_ids"][0]))
        return made, self._within(deadline, make)[1]

    def _type(self, tab, line, end):
        self._call(end, "block.method", {"session_id": tab[0], "block_id": tab[1], "method": "write",
                                         "args": {"data": line + "\n"}})

    def type_line(self, tab, line, deadline):
        """Type a line into a new tab's shell, which reads it once it is up: ""
        or what went wrong - and then it may have been typed all the same."""
        return self._within(deadline, lambda end: self._type(tab, line, end))[1]

    def _of_each(self, method, tabs, end):
        """What each of these (session, block) says to `method`, None for one that
        does not answer: that hides only itself."""
        def ask(tab):
            with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                return self._call(min(end, time.monotonic() + REX_PANE_WAIT), "block.method",
                                  {"session_id": tab[0], "block_id": tab[1], "method": method})
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return list(pool.map(ask, tabs))

    def panes_by_tty(self, deadline=5.0):
        """tty -> {"pane": its id, "tab": (session, block), "front": the pid in
        front}, or None when Rex could not say. The id is the same after a restart
        of its server (measured 2027-01-02), so a save names the pane by it."""
        def look(end):
            table = self._processes(end)[0]
            tabs = [(sid, block) for block, sid in self._terminals(end).items()]
            out = {}
            for tab, said in zip(tabs, self._of_each("process", tabs, end)):
                tty = table.get(((said or {}).get("child") or {}).get("pid"), ("",))[0]
                if tty:
                    out[short_tty_full(tty)] = {"pane": tab[1], "tab": tab,
                                                "front": (said.get("foreground") or {}).get("pid")}
            return out
        return self._within(deadline, look)[0]

    def still_at(self, pane, deadline):
        """Just before a line is typed into a pane that ps found at a bare shell:
        "" while what is in front there is still that shell, else why not."""
        def look(end):
            said = self._call(end, "block.method", {
                "session_id": pane["tab"][0], "block_id": pane["tab"][1], "method": "process"})
            return "" if (said.get("foreground") or {}).get("pid") == pane["front"] else "its pane is in use now"
        said, trouble = self._within(deadline, look)
        return trouble or said

    def type_over(self, pane, line, deadline):
        """type_line, into a shell somebody may have half a line in: ^E ^U clear
        that first, as in iTerm2 (ITerm2.open_script)."""
        return self.type_line(pane["tab"], "\x05\x15" + line, deadline)

    def resumes_claude(self, deadline=5.0):
        """Will Rex start Claude Code again itself, after a restart? What its server
        says of the sessions that run in it: True, False, or None - none there, or
        not told."""
        def look(end):
            tabs = [(sid, block) for block, sid in self._terminals(end).items()]
            said = [rec for each in self._of_each("program_resume_records", tabs, end)
                    for rec in (each or {}).get("records") or [] if rec.get("program") == "claude"]
            return any(rec.get("trusted") is True for rec in said) if said else None
        return self._within(deadline, look)[0]

    def config_says(self, path=None, deadline=5.0):
        """What Rex makes of its config file - or of `path`, read in its place: its
        own `config check`, which changes nothing and needs no server. None: not told."""
        # REX_CONFIG names that file; the rest would name a pane or a server
        env = {k: v for k, v in os.environ.items() if not k.startswith("REX_") or k == "REX_CONFIG"}

        def ask(end):       # exit 1 is an error in the file, told all the same
            said = json.loads(self._run([REX_CLI, "--autostart=false", "config", "check", "--json",
                                         *([path] if path else [])], end, env=env).stdout)
            return said if isinstance(said["path"], str) else None
        return self._within(deadline, ask)[0]

    def reload_config(self, deadline=10.0):
        """Its server reads its config file again: "", "down" when none runs - it reads
        the file when it starts - or what went wrong."""
        def ask(end):
            try:
                said = self._call(end, "server.config_reload")
            except _RexSaid as ex:
                if ex.down:
                    return "down"
                raise
            # it did what it was asked, and says here that the file was no good
            return ("the file it reads has an error" if any(
                d.get("severity") == "error" for d in said.get("diagnostics") or []) else "")
        said, trouble = self._within(deadline, ask)
        return trouble or said

    def _front(self, end):
        opened = self._run(["open", "-b", self.bundle_id], end)
        return (f"macOS did not bring Rex to the front (open exit {opened.returncode})"
                if opened.returncode else "")

    def _not_in_front(self, pids, end):
        """Wait until macOS says the app is in front: "", or that it is not."""
        until = min(end, time.monotonic() + REX_TAB_WAIT)
        while time.monotonic() < until:
            asn = self._run(["lsappinfo", "front"], end).stdout.strip()
            said = _FRONT_PID.search(self._run(["lsappinfo", "info", "-only", "pid", asn], end).stdout)
            if said and int(said.group(1)) in pids:
                return ""
            time.sleep(0.05)
        return "macOS did not bring Rex to the front"

    def open_window(self, cmd, deadline):
        def go(end):
            with self._one_tab_at_a_time(end):
                tab = self._new_tab(end)
            self._type(tab, cmd, end)
        return self._within(deadline, go)[1]

    def _pane(self, pid, near, end):
        """(session, its pane) whose first process is `pid`, by Rex's own word -
        or None. A pane's REX_BLOCK is no proof: a process started from it
        elsewhere inherits it. So the panes that the processes on its terminal
        (`near`) name are only asked first: to ask all 24 took 1.5 to 3 s on a
        busy Mac, these 0.2 (2026-12-29). One session or pane that does not answer
        hides nothing but itself: what it said is raised only when no pane has
        the process, as it may be that one - unless it is gone."""
        trouble = []

        def ask(method, args):
            try:
                return self._call(min(end, time.monotonic() + REX_PANE_WAIT), method, args)
            except _RexSaid as ex:
                if not ex.gone:
                    trouble.append(ex)
            except subprocess.TimeoutExpired:
                trouble.append(_RexSaid("one of Rex's panes did not answer"))
            return {}

        def first(pane):
            said = ask("block.method", {"session_id": pane[0]["session_id"],
                                        "block_id": pane[1]["block_id"], "method": "process"})
            return (said.get("child") or {}).get("pid")

        def look(sessions, named=None):
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                listed = pool.map(lambda s: ask("session.list_blocks", {"session_id": s["session_id"]}),
                                  sessions)
                # a pane in no tab (no window_id) cannot be shown; only a terminal has a process
                panes = [(s, b) for s, said in zip(sessions, listed) for b in said.get("blocks") or []
                         if b.get("window_id") and b.get("creator_name") == self.terminal_block
                         and (named is None or b["block_id"] in named)]
                return [pane for pane, child in zip(panes, pool.map(first, panes)) if child == pid]

        named = {block for block in map(procs.parse_rex_block, map(procargs_buffer, near)) if block}
        if named:
            said = ask("target.resolve", {"kinds": ["session"], "queries": sorted(named)})
            held = [r.get("target") or {} for r in said.get("results") or []]
            found = look(list({s["session_id"]: s for s in held if s.get("session_id")}.values()), named)
            if found:
                return found[0]
            trouble.clear()             # it is only a first look: all of them are asked now
        found = look(self._call(end, "session.list").get("sessions") or [])
        if not found and trouble:
            raise trouble[0]
        return found[0] if found else None

    @staticmethod
    def _of_session(windows, session, there):
        """[(window, its pane's name)] of those in `there` that show a tab of
        the session. The notice that it is open elsewhere has no terminal."""
        ending = f" - {session.get('label')}"
        return [(w, name[:-len(ending)]) for w, name in there
                if name.endswith(ending) and windows.shows_a_terminal(w)]

    def hide_quick(self, block, deadline, wanted=lambda: True):
        """Hide the quick terminal, if this pane is the only one in it: True once it
        is hidden. The one action Rex has for it shows it when it is hidden. So it
        must be on the screen when you ask - its session can be open in the app's own
        window - and still just before: you may have hidden it since, or `wanted()`
        says no. The action has its own time, and what came of it macOS says, not
        Rex. Where macOS says nothing at all, Rex's answer has to do."""
        at_first = _all_windows(on_screen_only=True)

        def go(end):
            said = self._call(end, "target.resolve", {"kinds": ["session"], "queries": [block]})
            its = next((r["target"] for r in said.get("results") or [] if r.get("target")), {})
            if its.get("label") != self.quick_session:
                return False
            said = self._call(end, "session.list_blocks", {"session_id": its["session_id"]})
            if [b["block_id"] for b in said.get("blocks") or [] if b.get("window_id")] != [block]:
                return False
            table, _rows = self._processes(end)
            client = self._app_client(table, end)
            apps = self.pids_in(table)
            known = at_first is not None
            if known and not self._quick_in(at_first, apps) or not wanted():
                return False
            if known and not self._quick_in(_all_windows(on_screen_only=True), apps):
                return True
            answered = False
            with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                self._call(time.monotonic() + REX_AFTER_A_LOOK, "client.perform",
                           {"client_id": client, "action": "client.quick_terminal.toggle"})
                answered = True
            until = time.monotonic() + REX_HIDES        # it may take some frames
            while (shown := self._quick_in(_all_windows(on_screen_only=True), apps)) and time.monotonic() < until:
                time.sleep(0.05)
            return not shown if known else answered
        return bool(self._within(deadline, go)[0])

    def quick_is_shown(self, deadline):
        """Is the quick terminal on the screen now? False when nothing says so."""
        return bool(self._within(deadline, lambda end: self._quick_in(
            _all_windows(on_screen_only=True), self.pids_in(self._processes(end)[0])))[0])

    @staticmethod
    def _quick_in(windows, apps):
        """It is the app's one large window above the others (layer 3; measured
        2026-12-31, app 1.0.2)."""
        return any(pid in apps and layer > 0 and min(wide, high) >= WINDOW_SIZE
                   for pid, layer, wide, high in windows or [])

    def _refused(self, client, end):
        """Raises what Rex refuses with, before the screen moves."""
        try:
            self._call(end, "client.perform", {"client_id": client, "action": "session.refresh"})
        except _RexSaid as ex:
            if ex.here:
                raise

    def _names(self, windows):
        """{a window's name: its number} of those here; of two with one name, the one
        in front. The quick terminal is no window a tab comes back to."""
        return {_unmarked(name): windows.number(w) for w, name in reversed(windows.titles())
                if name and not name.endswith(f" - {self.quick_session}")}

    def note_tabs(self, deadline):
        """Note which tab each of Rex's windows shows now. The list does it with each
        scan: you change tabs in Rex too. Rex is not asked; macOS is, for the names."""
        with contextlib.suppress(Exception):
            app = min(self.pids_in(parse_procs(app_snapshot(deadline))), default=None)
            if app is not None:
                end = time.monotonic() + deadline
                with app_windows(app, end) as windows:
                    if windows is not None:
                        _note_tabs(app, self._names(windows))
                        self._note_windows(app, windows, end)

    def note_windows(self, deadline):
        """Note Rex's windows, to open them again after a restart (windows_back)."""
        with contextlib.suppress(Exception):
            end = time.monotonic() + deadline
            app = min(self.pids_in(self._processes(end)[0]))
            with app_windows(app, end) as windows:
                if windows is not None:
                    self._note_windows(app, windows, end)

    def _note_windows(self, app, windows, end, ask=False):
        """The book as it is now, and written when that is new. Rex says what a window
        shows only by its name, and is asked which tab that is when it changed: now
        and then, or at once (`ask`)."""
        now, was = time.time(), _windows_noted()
        book = dict(_book_of(f"{boot_id()}:{app}", was, now))
        there = _frames(app)
        if there is None:
            return book
        known, seen, tabs = {w["number"]: w for w in book["windows"]}, [], {}
        listed = windows.titles()
        if _missing(book) and (ask or not book["looked"]):
            # one of them may be open on another desktop. It takes time: once, in a scan
            listed += windows.elsewhere(end, self.quick_session)
            ask = book["looked"] = True
        ask = ask or not 0 <= now - book["asked"] < REX_NAMES_EVERY
        for window, name in listed:
            number, name = windows.number(window), _unmarked(name)
            if number not in there or name.endswith(f" - {self.quick_session}"):
                continue
            its = known.get(number)
            if ask and (its is None or its["name"] != name or its.get("guess")) and windows.shows_a_terminal(window):
                with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                    book["asked"] = now
                    taken = {_shows(w) for w in [*seen, *(w for w in book["windows"] if w["number"] in there)]
                             if w["number"] != number}
                    its = self._tab_named(name, tabs, taken, (its or {}).get("tab"), end) or its
            if its is not None:
                seen.append({**{key: value for key, value in its.items() if key != "gone"},
                             "number": number, "frame": list(there[number])})
        # Accessibility lists this desktop's: one on another is where it was, as long
        # as the window server has it
        noted = {w["number"] for w in seen}
        for w in book["windows"]:
            if w["number"] not in noted:
                if w["number"] in there:
                    seen.append({**w, "frame": list(there[w["number"]])})
                elif now - w.get("gone", now) <= REX_WINDOW_GONE:
                    seen.append({"gone": now, **w})
        book["windows"] = seen
        _back(book)
        if book != was:
            with contextlib.suppress(OSError, ValueError):
                _write_beside(windows_path(), book)
        return book

    def _tabs_of(self, sid, end):
        """(the tab it has in front, {its tabs: the title of the pane in front, "" when Rex
        names a window by something else, None when nothing says}). All at once, and one
        that hangs does not use up the time."""
        view = self._call(end, "session.view", {"session_id": sid})
        tabs = {tab["window_id"]: tab.get("focused_block_id") for tab in view.get("windows") or []}
        now = time.monotonic()
        end = min(now + REX_PANE_WAIT, now + (end - now) / 2)

        def title(block):
            with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                if block:
                    return self._names_a_window(self._call(end, "block.method", {
                        "session_id": sid, "block_id": block, "method": "title"}))
            return None
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return view.get("active_window_id") or "", dict(zip(tabs, pool.map(title, tabs.values())))

    def _tab_named(self, name, known, taken, was, end):
        """The window with this name, as the book has it: its session and tab. None
        when nothing proves the session. The tab is the one whose pane in front has
        that title. Rex names a window by its program and folder when its pane has no
        title, or one that a shell set: a tab with none, or else the one its session has
        in front. Of several: the one its session has in front, when no other window
        shows it (`taken`), or else the one it had (`was`), or one that none shows.
        `known` keeps what Rex said, for the next window."""
        if "sessions" not in known:
            known["sessions"] = self._call(end, "session.list").get("sessions") or []
        fits = [s for s in known["sessions"]
                if name.endswith(f" - {s.get('label')}") and s.get("label") != self.quick_session]
        for sid in {s["session_id"] for s in fits} - set(known):
            known[sid] = self._tabs_of(sid, end)
        found = [(s, tab) for s in fits for tab, title in known[s["session_id"]][1].items()
                 if title and _unmarked(f"{title} - {s['label']}") == name]
        if len({s["session_id"] for s, _tab in found or [(s, "") for s in fits]}) != 1:
            return None
        session = found[0][0] if found else fits[0]
        sid = session["session_id"]
        front, titles = known[sid]
        tab = min([tab for _s, tab in found] or [tab for tab, title in titles.items() if title == ""]
                  or [front, *(tab for tab in titles if tab == was)],
                  key=lambda tab: (tab != front or (sid, tab) in taken, tab != was, (sid, tab) in taken))
        return {"name": name, "session": sid, "label": session["label"], "tab": tab,
                **({} if len(found) == 1 else {"guess": True})}

    def windows_to_mind(self, deadline=5.0):
        """Is Rex open, and were windows of it noted? Else there is nothing to open again."""
        try:
            book = _windows_noted()
            if not (book["windows"] or book["before"]):
                return False
        except OSError:
            pass                        # windows_back says so
        return bool(self._within(deadline, lambda end: self.pids_in(self._processes(end)[0]))[0])

    def windows_missing(self):
        """How many windows were open before the restart and are not now, as noted -
        none once you have worked long enough without them."""
        now = time.time()
        return sum(_wanted(w, now) for w in _missing(_windows_noted()))

    def windows_back(self, deadline=REX_WINDOWS_BACK):
        """Open the windows that Rex had before the restart and that are missing: (how
        many, why not all - or ""). None is closed, none that is there is moved, and no
        session is made. A new window comes up with the tab of the one in front: only
        when it is itself in front is Rex asked for its own tab."""
        opened = []

        def go(end):
            table = self._processes(end)[0]
            app = min(self.pids_in(table), default=None)
            if app is None:
                raise _RexSaid("Rex is not open - open it, then try again")
            with self._one_tab_at_a_time(end), app_windows(app, end) as windows:
                if windows is None:
                    if not _missing(_book_of(f"{boot_id()}:{app}", _windows_noted(), time.time())):
                        return ""
                    raise _RexSaid("macOS does not let ccwho place Rex's windows here - Accessibility, in"
                                   " System Settings > Privacy & Security, is off for this terminal")
                book = self._note_windows(app, windows, end, ask=True)
                tabs, left, gone = {}, [], []
                for w in _missing(book):
                    if w["session"] not in tabs:
                        try:
                            view = self._call(end, "session.view", {"session_id": w["session"]})
                            tabs[w["session"]] = {tab.get("window_id") for tab in view.get("windows") or []}
                        except _RexSaid as ex:
                            if not ex.gone:
                                raise
                            tabs[w["session"]] = None
                    if tabs[w["session"]] is None:
                        gone += [w["label"]] * (w["label"] not in gone)
                    else:
                        left.append(w if w["tab"] in tabs[w["session"]] else {**w, "tab": ""})
                left = _missing({**book, "before": left})
                if left:
                    client = self._app_client(table, end)
                    self._refused(client, end)
                    behind = self._front(end) or self._not_in_front(self.pids_in(table), end)
                    if behind:
                        raise _RexSaid(behind)
                for w in reversed(left):
                    number = self._open_again(client, app, windows, w, end)
                    opened.append(w)
                    # what it has is known now, and no name may say it later
                    book["windows"].insert(0, {**{key: w[key] for key in ("session", "label", "tab", "frame")},
                                               "number": number, "name": ""})
                    _back(book)
                    with contextlib.suppress(OSError, ValueError):
                        _write_beside(windows_path(), book)
                book = self._note_windows(app, windows, end, ask=True)
                if book["before"]:
                    with contextlib.suppress(OSError, ValueError):
                        _write_beside(windows_path(), {**book, "before": []})
                return f"not in Rex any more: {', '.join(gone)}" if gone else ""
        said, trouble = self._within(deadline, go)
        return len(opened), said or trouble

    def _open_again(self, client, app, windows, its, end):
        # by the window server: one on another desktop, which may come into view now, is not new
        there = _frames(app)
        if there is None:
            raise _RexSaid("macOS does not say which windows Rex has - try again")
        self._call(end, "client.perform", {"client_id": client, "action": "client.window.new"})
        window = self._soon(end, lambda: next((w for w, _name in windows.titles()
                                               if windows.number(w) not in {None, *there}), None))
        if window is None:
            raise _RexSaid("Rex opened no new window")
        if not self._soon(end, lambda: windows.in_front(window) or None):
            raise _RexSaid("a new Rex window did not come to the front - it keeps the tab it has")
        self._call(end, "client.perform", {
            "client_id": client, "action": "session.select",
            "args": {"session_id": its["session"], **({"window_id": its["tab"]} if its["tab"] else {})}})
        place, number = _on_a_screen(its["frame"], _screens()), windows.number(window)
        for _again in range(2):                 # it took a height and no width (2026-12-31)
            windows.place(window, place)
            if (_frames(app) or {}).get(number) == tuple(place):
                break
        return number

    def _where(self, windows, session, last, sessions, end):
        """The window a tab of the session that none shows is to be shown in: the one
        with the number `last`, where it was last open, while that has the session; else
        the one of the session in front, whichever of its tabs it shows. None: it has
        none. One that may be another session's is never taken for `last`, and else only
        when there is no other: "x - my - work" is a tab of "work", or of "my - work"."""
        its = session.get("label")
        labels = [s.get("label") for s in sessions or []]

        def surely(name):
            whole = f"{name} - {its}"
            return labels.count(its) == 1 and not any(whole.endswith(f" - {of}") for of in labels if of != its)

        def was_there(shown):
            return [w for w, name in shown if last is not None and surely(name) and windows.number(w) == last]
        shown = self._of_session(windows, session, windows.titles())
        if not shown or last is not None and not was_there(shown):
            shown += self._of_session(windows, session, windows.elsewhere(end, self.quick_session))
        return next(iter(was_there(shown) + [w for w, name in shown if surely(name)] + [w for w, _name in shown]), None)

    def _come_up(self, client, windows, window, end):
        """Bring up the window a tab is to be shown in: Rex shows it in the one that
        is in front, in place of what is there, and from its quick terminal it
        showed none (2026-12-30)."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._refused(client, end)
        windows.bring_up(window)
        self._soon(end, lambda: windows.in_front(window) or None)

    def _window(self, windows, session, tab, block_id, end, told=None):
        """The window that shows `tab`, whose focused pane is `block_id`: None when
        there is none (yet), False when nothing proves which it is. Of two that show
        it, the one used last. `told` is given what Rex says on the way: the pane's
        title, when a window is named after it, and the sessions.

        Rex names a window after that pane and the session. One that only says
        that the tab is open in another window has the same name, and no
        terminal. Two tabs can have one name too: two new sessions. A pane that
        does not say its name proves nothing, and stops no jump.

        A shell or top gives its pane no title, and Rex writes a name of its own
        there: such a tab is found only as the one tab of its session. It does
        that too for a title set by a shell - a shell function that runs claude.

        One on another desktop is looked for when none here is it."""
        whole, end = end, min(end, time.monotonic() + REX_WINDOW_WAIT)  # for all of them together

        def titled(block, of=session["session_id"]):
            try:
                return self._call(end, "block.method", {"session_id": of, "block_id": block, "method": "title"})
            except _RexSaid as ex:
                if ex.gone:
                    return {}
                raise

        def title(*pane):
            return titled(*pane).get("title") or ""

        def of_session(there):
            return self._of_session(windows, session, there)
        try:
            said, ending = titled(block_id), f" - {session.get('label')}"
            its, setter = said.get("title") or "", (said.get("owner") or {}).get("name") or ""
            told = {} if told is None else told
            told["title"] = self._names_a_window(said)
            shown = of_session(windows.titles())
            if not shown:
                shown = of_session(windows.elsewhere(whole, self.quick_session))
                end = min(whole, time.monotonic() + REX_WINDOW_WAIT)
            if not shown:
                return None
            sessions = told["sessions"] = self._call(end, "session.list").get("sessions") or []
            others = [(w.get("focused_block_id"), s["session_id"]) for s in sessions
                      if s.get("label") == session.get("label")
                      for w in self._call(end, "session.view", {"session_id": s["session_id"]}).get("windows") or []
                      if w.get("window_id") != tab]
            named = [w for w, name in shown if its and name == its]
            if its and others and not named:
                named = [w for w, name in of_session(windows.elsewhere(whole, self.quick_session)) if name == its]
                end = min(whole, time.monotonic() + REX_WINDOW_WAIT)
            if named:
                with concurrent.futures.ThreadPoolExecutor(8) as pool:
                    taken = pool.map(lambda other: _unmarked(title(*other)), [o for o in others if o[0]])
                    return False if _unmarked(its) in taken else named[0]
            if others:
                return None if its and not procs.is_shell(setter) else False
            # "x - my - work": a tab of "work", or of "my - work"
            if any(ending.endswith(f" - {s.get('label')}") != (s.get("label") == session.get("label"))
                   or str(s.get("label")).endswith(ending) for s in sessions):
                return False
            return shown[0][0]                  # its one tab: each of them shows it
        except (_RexSaid, subprocess.TimeoutExpired):
            return False

    @staticmethod
    def _soon(end, ask):
        """What ask() answers once that is not None, within REX_TAB_WAIT."""
        until = min(end, time.monotonic() + REX_TAB_WAIT)
        while True:
            said = ask()
            if said is not None or time.monotonic() >= until:
                return said
            time.sleep(0.05)

    @staticmethod
    def _focused(view, tab=None):
        """The focused pane of the tab in front, and of `tab`."""
        tabs = (view.get("active_window_id"), tab)
        return {w.get("focused_block_id") for w in view.get("windows") or [] if w.get("window_id") in tabs}

    def _stays(self, sid, block_id, before, end):
        """Is the pane the one in front, for REX_STAYS? When its window comes to
        the front, Rex can give the focus back to a pane that had it `before`: in
        a tab of seven panes the wrong one was in front (2026-12-30). So it is
        asked for again, twice at most - not when another pane has the focus:
        you went there."""
        front, again, asked, until = None, 0, float("-inf"), time.monotonic() + REX_STAYS
        try:
            while True:
                front = self._focused(self._call(end, "session.view", {"session_id": sid}))
                now = time.monotonic()
                if front == {block_id}:
                    if now >= until:
                        return True
                elif not front <= before:
                    return False
                elif now >= asked + REX_ASK_AGAIN:
                    if again == 2:
                        return False
                    self._call(end, "session.focus_block", {"session_id": sid, "block_id": block_id})
                    again, asked = again + 1, time.monotonic()
                    until = asked + REX_STAYS
                time.sleep(0.05)
        except subprocess.TimeoutExpired:
            if front is None:
                raise
            return front == {block_id}

    @staticmethod
    def _names_a_window(said):
        """A pane's title, or "" when a shell set it: Rex names that window itself, so
        two tabs can have that title, and no window says which it is."""
        return "" if procs.is_shell((said.get("owner") or {}).get("name") or "") else said.get("title") or ""

    def _learn(self, session, told, end):
        """What `told` still lacks: a slow Mac ended the look before Rex said it, and
        without it the window noted for the tab is not known, or not used."""
        def ask(method, args=None):
            return self._call(min(end, time.monotonic() + REX_PANE_WAIT), method, args)
        with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
            if "title" not in told and told.get("pane"):
                told["title"] = self._names_a_window(ask("block.method", {
                    "session_id": session["session_id"], "block_id": told["pane"], "method": "title"}))
        with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
            if "sessions" not in told:
                told["sessions"] = ask("session.list").get("sessions") or []

    def _look(self, session, tab, told, end):
        """The panes that have the focus. `told` is given the tab that is in front in
        the session, and the pane that is in front in `tab`."""
        view = self._call(end, "session.view", {"session_id": session["session_id"]})
        told["active"] = view.get("active_window_id")
        told["pane"] = next((w.get("focused_block_id") for w in view.get("windows") or []
                             if w.get("window_id") == tab), None)
        return self._focused(view, tab)

    def _shown_in(self, windows, session, tab, end, told):
        """(the window that shows the tab now, by the pane it has in front; the
        panes that have the focus). Read twice: Claude Code changes the mark before
        its title as it works. `told` keeps what Rex said also when time runs out."""
        window = None
        for _again in range(2):
            before = self._look(session, tab, told, end)
            now = told["pane"]
            window = self._window(windows, session, tab, now, end, told) if now else None
            if window is not None:
                break
        return window, before

    def jump(self, device, deadline):
        hint = (f"{WENT[1]}{device} - not in front? Look in Rex's main window, and click"
                " Go to Window if you see it there")

        def go(end):
            table, rows = self._processes(end)
            tty = short_tty_full(device)
            pid = self.owners_in(table, rows).get(tty)
            near = [p for p, (its, uid, _name) in table.items()
                    if uid == os.getuid() and its and short_tty_full(its) == tty]
            pane = self._pane(pid, near, end) if pid else None
            if pane is None:
                return f"not found: {device}"
            session, block = pane
            if session.get("label") == self.quick_session:
                return "it is in Rex's quick terminal - open that"
            client, apps = self._app_client(table, end), self.pids_in(table)
            with app_windows(min(apps), end) as windows:
                return there(client, apps, session, block["window_id"], block["block_id"], windows, end)

        def there(client, apps, session, tab, block_id, windows, end):
            sid, app = session["session_id"], min(apps)
            window = before = changes = None            # `changes`: the one that is to show it
            told, name = {}, ""
            if windows is not None:
                _note_tabs(app, self._names(windows))       # one of them may change now
                with contextlib.suppress(subprocess.TimeoutExpired):
                    window, before = self._shown_in(windows, session, tab, end, told)
            end = max(end, time.monotonic() + REX_FINISH)
            if windows is not None:
                windows.end = end
            if before is None:
                before = self._look(session, tab, told, end)
            asked = not window
            away = bool(window) and not windows.here(window)
            if asked:
                if windows is not None:
                    noted, last = _tabs_noted(app), None
                    if noted:
                        self._learn(session, told, end)
                    # the window was named after the pane you were in, not the one you go to
                    if told.get("title"):
                        name = _unmarked(f"{told['title']} - {session.get('label')}")
                    # nothing proves that no window has it (False), and it is the tab you used
                    # last in its session: then the window in front has it, not an older one
                    if not (window is False and told.get("active") == tab):
                        last = noted.get(name, noted.get(tab))
                    changes = self._where(windows, session, last, told.get("sessions"), end)
                    if changes:
                        self._come_up(client, windows, changes, time.monotonic() + REX_COMES_UP)
                    windows.end = end = max(end, time.monotonic() + REX_FINISH)
                # first what can be refused: then nothing has moved but that window
                self._show(client, sid, tab, end)
            try:
                self._call(end, "session.focus_block", {"session_id": sid, "block_id": block_id})
                if window is None and windows is not None:      # it leaves time for what comes after
                    until = end - REX_AFTER_A_LOOK
                    window = self._soon(until, lambda: self._window(windows, session, tab, block_id, until))
                if window or changes and windows.in_front(changes):
                    _note_tabs(app, dict.fromkeys(filter(None, (name, tab)), windows.number(window or changes)))
                if window:
                    windows.bring_up(window)
                behind = self._front(end)
                if behind:
                    return f"Rex has it, but {behind}"
                # to go to another desktop takes 1.8 s, and Rex comes in front of the app
                # you are in after `open` returns: the pane is watched after that
                came = False
                until = max(end - (0.2 if away else 1.0), time.monotonic() + REX_AFTER_A_LOOK)
                if windows is not None:
                    windows.end = max(end, until)
                    came = bool(self._soon(until, lambda: (
                        (not window or windows.in_front(window)) and windows.leads()) or None))
                else:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        came = not self._not_in_front(apps, until)
                if window and not (came or away or asked):      # for its notice, which the hint is about
                    with contextlib.suppress(_RexSaid, subprocess.TimeoutExpired):
                        self._show(client, sid, tab, time.monotonic() + REX_AFTER_A_LOOK)
                end = max(end, time.monotonic() + REX_AFTER_A_LOOK)
                if not self._stays(sid, block_id, before, end):
                    return f"asked for {device} but landed on another pane"
                if window:
                    if came:
                        return f"focused {device}"
                    if away:
                        return f"{WENT[1]}{device} - not in front? Its window is on another desktop"
                    return hint
            except subprocess.TimeoutExpired:
                if windows is None or not asked:
                    raise
                return hint                             # Rex took the request
            # a tab pulled out into a window of its own is not brought to the front,
            # nor is the main window over that one - and Rex does not say so
            return hint if not came or (windows_of(apps) or 0) > 1 else f"focused {device}"
        said, trouble = self._within(deadline, go)
        return trouble or said


HERE = os.path.dirname(os.path.realpath(__file__))
ITERM2 = ITerm2()
TERMINAL = TerminalApp()
REX = Rex()
APPS = (ITERM2, TERMINAL, REX)


# where an app is installed, looked at before Spotlight (App.installed)
APP_PATHS = {"iterm2": ["/Applications/iTerm.app", "~/Applications/iTerm.app"],
             "rex": ["/Applications/Rex.app", "~/Applications/Rex.app"]}


def resuming(app, seen_at=None):
    """Why a session about to be opened in `app` - the one it was saved in, or
    where you are - is not to be opened now, or "": an app may still resume it
    itself (App.resuming, which says what `seen_at` is), and not only this one."""
    return next((why for a in APPS for why in [a.resuming(a.key == app.key, seen_at)] if why), "")


def default_app(env, snapshot=None, installed=None, by_tool=False):
    """The app a new window opens in when nothing says which (D6): the terminal
    ccwho runs in (TERM_PROGRAM); with none - a link click - an app of ours
    that runs, iTerm2 first; with none running, iTerm2 when it is installed,
    else Terminal.app. `snapshot()` gives the process table, and is called
    only when TERM_PROGRAM does not decide (a restore passes its batch's one
    table); default app_snapshot. `installed(app)` is App.installed, or a
    caller's memo of it for a batch. `by_tool`: the caller can open one in an
    app told by its own tool; one that does not say so is never given it."""
    apps = [app for app in APPS if by_tool or not app.by_tool]
    by_name = {app.term_program: app for app in apps if app.term_program}
    here = by_name.get((env or {}).get("TERM_PROGRAM", ""))
    if here is not None:
        return here
    table = (snapshot or app_snapshot)()
    for app in apps:
        if app.pid(table) is not None:
            return app
    return ITERM2 if (installed or (lambda app: app.installed()))(ITERM2) else TERMINAL


def open_window(app, cmd, deadline):
    """A new window of `app` running `cmd` - something you do: asked directly,
    with a deadline. "" when it opened, else what went wrong (osascript's code,
    never its text)."""
    return app.open_window(cmd, deadline)


# ------------------------------------------------- typing into a prompt
#
# Claude Code's prompt box in iTerm2, as `contents of` a session gives it
# (2.1.307, measured 2026-10-22): a rule - with the session's name in it once
# it has one -, the prompt line, a rule; under it a blank line or the status
# bar, and the mode line. An empty prompt line is "❯" and a no-break space. A
# draft, a new session's grey hint and a draft's second line all show as text
# in the box: plain text cannot tell a hint from a draft, and neither is typed
# into. A menu's "❯" is an option, one column in. A busy session's box is
# empty too: that its turn has ended is the transcript's to say.

def _is_rule(line, named=False):
    """A rule of the box: the top one may hold the session's name."""
    text = line.rstrip()
    if named:
        return text.startswith(RULE_MARK * 10) and text.endswith(RULE_MARK)
    return len(text) >= 10 and set(text) == {RULE_MARK}


def prompt_box(screen):
    """The prompt box at the bottom of a Claude Code screen, rule to rule, its
    prompt line first - or None when the bottom has none: a menu, a dialog, a
    box further up."""
    if not isinstance(screen, str):
        return None
    lines = screen.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    for end in range(len(lines) - 1, max(1, len(lines) - 2 - BOX_UNDER), -1):
        if _is_rule(lines[end]):
            for top in range(end - 2, max(-1, end - 2 - BOX_LINES), -1):
                if _is_rule(lines[top], named=True):
                    return lines[top:end + 1] if lines[top + 1][:1] == PROMPT_MARK else None
            return None
    return None


def empty_prompt(screen):
    """The box at the bottom of a Claude Code screen whose prompt line is
    empty, as its three lines - what must still be there when /compact is
    typed - or None."""
    box = prompt_box(screen)
    return box if box is not None and len(box) == 3 and not box[1][1:].strip() else None


# a try that typed nothing because no event went: it may be made again
NOT_SENT = "not sent: "


def _ask_trouble(app, why, timeout, typing=False):
    """What a background ask that came back with no answer says: the gate's
    words for it, never osascript's text - after NOT_SENT when the gate sent
    no event at all."""
    if why.get("asked") is False:
        return NOT_SENT + _ask_trouble(app, dict(why, asked=None), timeout)
    refused, error = why.get("refused"), why.get("error")
    if refused == "not-running":
        return f"{app.label} is not running"
    if refused == "busy":
        return f"{app.label} is busy with another question"
    if refused in ("stuck", "waiting"):
        return f"{app.label} does not answer"
    # the second ask: a write that went in can come back after its deadline
    may = " - it may have typed it" if typing else ""
    if error == "timeout":
        return f"{app.label} did not answer in {timeout:g}s{may}"
    # the gate's codes are text, as osascript ended its message (ae_error_code)
    if error == AE_TIMED_OUT:
        return f"{app.label} did not answer ({error}){may}"
    if isinstance(error, str) and re.fullmatch(r"-\d{1,6}", error):
        return f"{app.label} refused ({error})"
    return f"could not ask {app.label}"


def type_compact(tty, timeout=5.0, wait=10.0, go=None):
    """Type /compact into the prompt of the Claude Code session in the iTerm2
    pane on `tty` - only into an empty one. One ask reads the pane's screen; a
    second types, while the box at its bottom is still the one the first saw:
    a key you press in between, and nothing is typed. Both through the gate:
    ccwho types on its own, and nobody waits on it.

    Says "typed", "draft" (text in its prompt), "no prompt" (no prompt box at
    the bottom of its screen), "changed" (its screen changed between the two),
    "gone" (no pane on that tty), "off" (`go()`, asked between the two, said
    no: the setting was turned off), or what went wrong, in words a screen can
    show."""
    tty = tty if isinstance(tty, str) else ""
    device = tty if tty.startswith("/dev/") else f"/dev/{tty}"
    if not _DEVICE.fullmatch(device):
        return "gone"
    why = {}
    seen = ITERM2.ask(["-e", ITERM2.screen_script(device)], timeout=timeout, wait=wait, why=why)
    if seen is None:
        return _ask_trouble(ITERM2, why, timeout)
    if not seen.startswith("pane:"):
        return "gone"
    text = seen[len("pane:"):]
    if prompt_box(text) is None:
        return "no prompt"
    box = empty_prompt(text)
    if box is None:
        return "draft"
    if go is not None and not go():
        return "off"
    why = {}
    done = ITERM2.ask(["-e", ITERM2.compact_script(device, box)], timeout=timeout, wait=wait,
                      why=why)
    if done is None:
        return _ask_trouble(ITERM2, why, timeout, typing=True)
    said = done.strip()
    return {"typed": "typed", "changed": "changed", "none": "gone"}.get(
        said, f"{ITERM2.label} said something else")


def app_of(row):
    """The App whose tab shows a row (its "terminal"), or None: no app ccwho
    knows shows it. A row with no "terminal" at all comes from an engine
    before apps were recorded (a hot reload): everything then was iTerm2."""
    key = row.get("terminal", ITERM2.key)
    return next((app for app in APPS if app.key == key), None) if key else None


def no_app(tty):
    """What a jump says about a tty no app ccwho knows shows."""
    return f"no terminal app ccwho knows shows {short_tty_full(tty)}"


# What a jump from the list may take: an app is another program, and can hang.
# On a busy Mac (a load of 300) each call of Rex's tool took up to 0.9 s, and 5 s
# ended between asking Rex and bringing it to the front (2026-12-29)
JUMP_DEADLINE = 8.0


def focus(app, tty, deadline):
    """Bring the tab showing `tty` to the front - something you do: asked
    directly, not through the gate, and never without a deadline (an osascript
    with none waits as long as a stuck app does). What the app's jump script
    says, or what went wrong - osascript's code, never its text, which quotes
    paths and tab names."""
    return app.jump(tty if tty.startswith("/dev/") else f"/dev/{tty}", deadline)


def survey(ps_output, procs_output):
    """app key -> (App.owners, whether a copy of ours runs): which tty each app
    has a pane on, and whether it can tell. Each table is read once for every
    app - a scan's cost does not grow with the number of apps."""
    table, rows = parse_procs(procs_output), list(procs.ps_rows(ps_output))
    return {app.key: (app.owners_in(table, rows), bool(app.pids_in(table))) for app in APPS}


def owners(ps_output, procs_output):
    """tty -> the pane's own process, for every app: survey()'s, joined. A tty
    is one app's at a time."""
    out = {}
    for app_panes, _running in survey(ps_output, procs_output).values():
        out.update(app_panes)
    return out


# ------------------------------------------------------------ process tables

def parse_procs(procs_output):
    """pid -> (tty, uid, executable name) from `ps -eo pid,tty,uid,ucomm`, or
    from the cheap `ps -eo pid,uid,ucomm` (tty ""). ucomm is the kernel's name
    for the program that runs: argv[0] - and so `comm` - a process sets itself
    (`exec -a iTerm2 sleep 9` is sleep)."""
    lines = (procs_output or "").splitlines()
    header = lines[0].split() if lines else []
    has_tty = len(header) > 1 and header[1].startswith("TT")
    out = {}
    for line in lines:
        f = line.split(None, 3 if has_tty else 2)
        if len(f) < (4 if has_tty else 3) or not f[0].isdigit():
            continue
        tty, uid, name = (f[1], f[2], f[3]) if has_tty else ("", f[1], f[2])
        if not uid.isdigit():
            continue
        out[int(f[0])] = ("" if tty in ("??", "?", "-") else tty, int(uid), name.strip())
    return out


def short_tty_full(tty):
    """`/dev/ttys022` -> `ttys022`. The form `ps` reports, so the two maps join."""
    return (tty or "").rsplit("/", 1)[-1]


_LIBC = []


def _sysctl_libc():
    """libc with sysctl declared, found once: find_library walks the dyld
    cache, and a scan reads 933 environments (0.1 s, 2026-11-25). A reload
    finds it again, once."""
    if not _LIBC:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        # declared, not guessed: newlen is a size_t, and an undeclared 0 goes
        # over as a 32-bit int with whatever sits in the register's upper half
        libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
                                ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                ctypes.c_void_p, ctypes.c_size_t]
        libc.sysctl.restype = ctypes.c_int
        _LIBC.append(libc)
    return _LIBC[0]


def procargs_buffer(pid):
    """The raw KERN_PROCARGS2 answer for a pid, or None. It holds every secret in
    that environment: only procs.parse_procargs, procs.parse_auth,
    procs.parse_iterm_pane and procs.parse_rex_block read it."""
    try:
        libc = _sysctl_libc()
        mib = (ctypes.c_int * 3)(1, 49, int(pid))          # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return None
        # sized by the kernel's own answer; one too big for ARG_MAX fails with
        # EINVAL above rather than coming back cut short
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        return buf.raw[:size.value]
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def tty_names(dev="/dev"):
    """A terminal's device number as ps prints it ("16/5") -> its name
    ("ttys005"). 194 stats, 1 ms."""
    out = {}
    try:
        entries = os.listdir(dev)
    except OSError:
        return out
    for name in entries:
        if not (name.startswith("tty") or name == "console"):
            continue
        try:
            st = os.stat(os.path.join(dev, name))
        except OSError:
            continue
        if stat.S_ISCHR(st.st_mode):
            out[f"{os.major(st.st_rdev)}/{os.minor(st.st_rdev)}"] = name
    return out


def app_snapshot(timeout=20):
    """The cheap process table: no tty column (0.03 s of ps, where the tty
    column costs 0.2 s) - enough to find an app outside a scan. "" when ps
    could not be run, or did not exit cleanly: one killed part way may have
    printed part of the table."""
    try:
        r = subprocess.run(["ps", "-eo", "pid,uid,ucomm"], capture_output=True, text=True,
                           errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


@functools.cache
def boot_id():
    """This boot's id (kern.bootsessionuuid), or None. An id, not a time: a
    wall clock stepped after the boot moves every time compared with it."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"))
        buf, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
        ok = libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) == 0
    except (ImportError, OSError, AttributeError, ValueError):
        return None
    return buf.value.decode() if ok and buf.value else None


def above_std(fd):
    """fd as a descriptor above stdin, stdout and stderr (the original
    closed): a ccwho started with one of them closed gets that number from
    os.open, and a child it passes a lock to (pass_fds) has those replaced -
    its pipes, its DEVNULL - before it runs: that child would hold no lock."""
    if fd > 2:
        return fd
    try:
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    finally:
        os.close(fd)


def ae_error_code(err):
    """The Apple Event error code osascript ended its message with, or None."""
    m = _AE_ERROR.search(err or "")
    return m.group(1) if m else None


def ae_error_start(err):
    """Where in the script osascript's last error came from, or None."""
    found = _AE_ERROR_AT.findall(err or "")
    return int(found[-1][0]) if found else None


def ae_error_at(err, script, statement):
    """Did osascript's last error come from `statement` - the first line of
    `script` that is it? By the source range osascript puts before its
    message (it may be a part of the statement; it starts at the tell target
    when the statement is the last of its block); False when there is none."""
    start, at = ae_error_start(err), script.find(statement)
    return start is not None and at >= 0 and at <= start < at + len(statement)


# what a guarded script answers when its app is not running (guarded)
NOT_RUNNING = "ccwho:not-running"


def guarded(app, script):
    """`script`, sent so that it cannot start `app`: inside `run script`,
    behind an `is running` check. osascript starts an app when it COMPILES a
    tell to it - before any check in the same script runs - so a tell in the
    open would start an app that quit after ps said it ran (probe 2026-09-29:
    `if application "TextEdit" is running then tell ...` started TextEdit; this
    form did not, and still read a running Terminal.app). Answers NOT_RUNNING
    when the app is not running. Only its name is left for the moment between
    the check and the inner compile."""
    return ('if application %s is running then\n'
            '  return run script %s\n'
            'end if\n'
            'return %s\n' % (applescript_str(app.script_name), _script_literal(script),
                              applescript_str(NOT_RUNNING)))


def _script_literal(script):
    """A whole script as one AppleScript string: backslash and quote escaped,
    each line break a \\n - unlike applescript_str, which drops them, as data
    must never break a line. This is ccwho's own script, never data."""
    return '"%s"' % script.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def applescript_str(text):
    """Quote a Python string as an AppleScript literal.

    AppleScript has no alternative quoting: an unescaped `"` ends the literal and
    everything after it is parsed as CODE. Backslash is escaped FIRST, or the
    backslash we add for the quote could itself be eaten by a trailing backslash
    in the input. Newlines are dropped - a literal cannot span lines, and a
    newline is how a second statement would be smuggled in.
    """
    t = str(text).replace("\\", "\\\\").replace('"', '\\"')
    t = t.replace("\n", " ").replace("\r", " ")
    return '"%s"' % t


# ------------------------------------------------------------------ the gate
#
# Every BACKGROUND Apple Event goes through ask(), one gate per app. Measured
# 2026-09-29: a killed osascript does not cancel its event - iTerm2 keeps a
# handler thread stuck on it - and 509 such threads filled iTerm2's 512-thread
# pool and froze it, main thread and all. So, for each app:
#   - one event in flight, across every ccwho process: a lock file, held by the
#     osascript child itself until it exits. It is never killed.
#   - an event that timed out INSIDE the app (-1712) means that app may be
#     stuck: no background ask reaches it for STUCK_RETRY, then one does, alone
#     in flight like every ask. Each one that times out again doubles the wait,
#     up to STUCK_RETRY_LONGEST; an answer, a restart or a reboot ends it.
#     2026-10-03: one unanswered ask, and the old rule - not until it is a
#     different process - asked an iTerm2 that worked fine nothing for 2 days.
#   - a caller that gave up waiting, or any other failure, waits
#     ASK_WAIT_AFTER_ERROR: a slow app must not always have an event in flight.
# Things you do (jump, open, restore) are not background asks and do not come
# here: they are one at a time by nature.

STATE_DIR = os.path.expanduser("~/.cache/ccwho")
ASK_WAIT_AFTER_ERROR = 30.0
# a stuck app gets one more event after each wait: at the longest, 12 a day -
# against the 509 that froze iTerm2
STUCK_RETRY = 600.0
STUCK_RETRY_LONGEST = 7200.0
STRIKES_KEPT = 64


def _stuck_wait(strikes):
    """How long a quarantine holds after its `strikes`-th unanswered ask."""
    return min(STUCK_RETRY * 2 ** (max(strikes, 1) - 1), STUCK_RETRY_LONGEST)


def _unquarantine(state):
    """Drop a quarantine and everything that times it."""
    for key in ("quarantine", "last_error", "retry_at", "strikes"):
        state.pop(key, None)


def _ask_sh(app):
    """$0 is osascript, $1 the state dir. Output goes to files: a pipe nobody
    reads any more fills at 64 KB, and the child - holding the lock - never
    exits. The status is written last, so it exists only for an ask that ran
    to its end. The answers hold tab names - paths, commands, hosts - so they
    are ours alone."""
    g = app.gate
    return (f'umask 077; d="$1"; shift; "$0" "$@" >"$d/{g}.out" 2>"$d/{g}.err"; '
            f'echo $? >"$d/{g}.status"')


def _gate_lock(app):
    """The app's gate lock file, opened above stdin, stdout and stderr: the
    ask's wrapper - which holds it for the ask - gets DEVNULL for those."""
    return above_std(os.open(_gate_path(app, "lock"), os.O_RDWR | os.O_CREAT, 0o600))


def _gate_path(app, name):
    return os.path.join(STATE_DIR, app.gate + "." + name)


def _gate_text(app, name):
    try:
        with open(_gate_path(app, name), errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _read_gate(app, now):
    """A damaged or missing state file is a closed gate: asking once is cheap,
    never asking again is not. So is any field of the wrong type, and a wait
    longer than any this code sets."""
    try:
        state = json.loads(_gate_text(app, "json") or "{}")
    except ValueError:
        return {}
    if not isinstance(state, dict):
        return {}
    clean = {}
    for key in ("quarantine", "asked_pid"):
        v = state.get(key)
        if type(v) is int or (type(v) is list and 0 < len(v) <= 64
                              and all(type(p) is int and p > 0 for p in v)):
            clean[key] = v
    for key in ("pending", "slow", "unasked"):
        if state.get(key) is True:
            clean[key] = True
    wait = state.get("wait_until")
    if type(wait) in (int, float) and wait <= now + ASK_WAIT_AFTER_ERROR:
        clean["wait_until"] = wait
    # a retry further off than the longest wait is from a clock set back: the
    # wait starts again (ask), it does not hold the gate shut that much longer
    retry = state.get("retry_at")
    if type(retry) in (int, float) and retry <= now + STUCK_RETRY_LONGEST:
        clean["retry_at"] = retry
    if type(state.get("strikes")) is int and 0 < state["strikes"] <= STRIKES_KEPT:
        clean["strikes"] = state["strikes"]
    if isinstance(state.get("last_error"), str) and re.fullmatch(r"-?\w{1,12}", state["last_error"]):
        clean["last_error"] = state["last_error"]
    if isinstance(state.get("boot"), str) and len(state["boot"]) <= 64:
        clean["boot"] = state["boot"]
    return clean


def _write_gate(app, state):
    """True when the state is on disk."""
    tmp = _gate_path(app, "json.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, _gate_path(app, "json"))
    except OSError:
        return False
    return True


def _settle(app, state, now):
    """Fold in how the last ask ended, and save it. Returns (state, its output
    if it answered, ok). The evidence is removed only once the state that
    records it is saved: a quarantine that cannot be written must not vanish.

    An ask marked pending with no status had its wrapper killed: its osascript
    may still have written why it failed, and that counts."""
    status = _gate_text(app, "status")
    pending = state.pop("pending", False)
    if status is None and not pending:
        return state, None, True
    out, err = _gate_text(app, "out") or "", _gate_text(app, "err") or ""
    answered = status is not None and status.strip() == "0"
    slow = state.pop("slow", False)
    if answered:
        _unquarantine(state)
        state.pop("unasked", None)          # set again if this answer is the sentinel (ask)
        if slow:        # a late answer: the pause runs from when it was seen
            state["wait_until"] = now + ASK_WAIT_AFTER_ERROR
    else:
        code = ae_error_code(err) or "failed"
        if code == AE_TIMED_OUT:
            # of the boot the ask was sent in: settled after a reboot, the
            # quarantine is dropped by ask - its pid is nobody's now. One that
            # was already quarantined was its retry: the wait doubles
            # (counted only as far as the gate file keeps: _read_gate)
            strikes = (min(state.get("strikes", 1) + 1, STRIKES_KEPT)
                       if state.get("quarantine") is not None else 1)
            state.update(quarantine=state.get("asked_pid"), boot=state.get("boot") or boot_id(),
                         strikes=strikes, retry_at=now + _stuck_wait(strikes))
        elif code == "failed" and state.get("quarantine") is not None:
            # killed, or no error code: no proof it answers - its wait starts
            # again, and what shut it stays on record (gate_says: stuck)
            state["retry_at"] = now + _stuck_wait(state.get("strikes", 1))
            state["wait_until"] = now + ASK_WAIT_AFTER_ERROR
            code = state.get("last_error") or AE_TIMED_OUT
        else:
            # an error came back - the app, or macOS for it, answered - or,
            # with no quarantine to keep, it failed: pause as after any error
            _unquarantine(state)
            state["wait_until"] = now + ASK_WAIT_AFTER_ERROR
        state["last_error"] = code
    if not _write_gate(app, state):
        return state, None, False
    for name in ("status", "out", "err"):
        try:
            os.remove(_gate_path(app, name))
        except OSError:
            pass
    return state, (out if answered else None), True


def _take_lock(fd, wait, give_up=lambda: False):
    """True with the lock; False after `wait` seconds, or as soon as
    `give_up()` says the wait is for nothing. Only another holder is waited
    for: any other flock error - a file system without it - is raised."""
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end or give_up():
                return False
            time.sleep(0.05)


def ask(args, *, app, timeout=5.0, procs=None, now=None, wait=0.0, why=None):
    """Run `osascript *args` against `app` as a background ask. Its output, or
    None when it was not asked or did not answer in `timeout` - the list is
    still worth showing without what the app would have said.

    `procs` is a process table the caller already has (collect()'s); without
    one, the cheap one is taken - after the lock, like the clock: a wait set
    while this caller queued for the lock is a wait for it too. `wait` is how
    long to queue behind an ask in flight; a scan queues for nothing.

    `why`, a dict, is told what happened: "asked" (an event was sent),
    "refused" (not-running - no copy of the app of ours runs, by ps or by the
    check inside the script (guarded) -, no-table - the process list could not
    be read -, io - its state, lock or spawn failed -, busy, stuck, waiting)
    and "error" (the Apple Event error code that ended osascript's message,
    "timeout", or "failed" when it ended with none - while quarantined, an end
    with none keeps the code that shut it once settled (_settle); "failed" while
    its wrapper has died and no ask has settled it yet); refused as stuck, also
    "retry_at" - when the next ask goes out to see whether it answers again.

    `args` is ["-e", script]: the script is sent guarded. Anything else is a
    ValueError, raised before the gate is touched.
    """
    sent = _guarded_args(app, args)
    if why is None:
        why = {}
    why.update({"asked": False, "refused": None, "error": None})
    fixed_now = now
    try:
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        os.chmod(STATE_DIR, 0o700)
        fd = _gate_lock(app)
    except OSError:
        why["refused"] = "io"
        return None
    try:
        try:
            free = _take_lock(fd, 0)
        except OSError:
            why["refused"] = "io"           # no lock can be had: not "busy"
            return None
        if not free:
            # an ask in flight, maybe in another process. Queue behind it only
            # while it is a healthy one: behind one that already timed out, or
            # into a pause, the answer is a refusal anyway - waiting only
            # freezes us. Looked at on every try: it can time out while we wait
            ahead = {}

            def hopeless():
                early = time.time() if fixed_now is None else fixed_now
                ahead.clear()
                ahead.update(_read_gate(app, early))
                ahead["hopeless"] = bool(ahead.get("slow") or early < ahead.get("wait_until", 0))
                return ahead["hopeless"]
            try:
                queued = not hopeless() and wait and _take_lock(fd, wait, give_up=hopeless)
            except OSError:
                why["refused"] = "io"
                return None
            if not queued:
                why.update(refused="waiting" if wait and ahead["hopeless"] else "busy",
                           error=ahead.get("last_error"))
                return None
        now = time.time() if fixed_now is None else fixed_now
        table = app_snapshot() if procs is None else procs
        parsed = parse_procs(table)
        if not parsed:
            why["refused"] = "no-table"     # ps failed: not "no app", nor a stuck one
            return None
        pids = app.pids_in(parsed)
        if not pids:
            why["refused"] = "not-running"  # `tell application` would launch it
            return None
        state, _, saved = _settle(app, _read_gate(app, now), now)
        if not saved:
            why["refused"] = "io"           # cannot record what happens next: do not send
            return None
        if (state.get("quarantine") is not None and state.get("boot") is not None
                and boot_id() is not None and state["boot"] != boot_id()):
            _unquarantine(state)            # of a copy before a reboot: its pid is nobody's now
                                            # (a boot not recorded, or not readable: it holds)
        stuck = state.get("quarantine")
        stuck = [] if stuck is None else ([stuck] if type(stuck) is int else stuck)
        if stuck and not set(stuck) & set(pids):
            _unquarantine(state)            # restarted: none that may be stuck runs
        elif stuck:
            # one of them still runs - beside another too: `tell application`
            # may reach it yet. Until its wait is over: then this ask goes out,
            # alone in flight, to see whether it answers again
            if "retry_at" not in state:
                # from before retries, or a clock set back: the wait starts now
                state["retry_at"] = now + _stuck_wait(state.get("strikes", 1))
                _write_gate(app, state)
            if now < state["retry_at"]:
                why.update(refused="stuck", error=state.get("last_error"),
                           retry_at=state["retry_at"])
                return None
        elif now < state.get("wait_until", 0):
            why.update(refused="waiting", error=state.get("last_error"))
            return None
        # every copy of ours it may reach: `tell application` picks one. One is
        # written as its pid: a reader from before lists (a hotkey panel keeps
        # its engine) keeps that quarantine
        state.update(asked_pid=pids[0] if len(pids) == 1 else pids, pending=True, boot=boot_id())
        if not _write_gate(app, state):
            why["refused"] = "io"
            return None
        try:
            child = subprocess.Popen(
                ["/bin/sh", "-c", _ask_sh(app), OSASCRIPT, STATE_DIR, *sent],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(fd,), start_new_session=True)
        except OSError:
            state.pop("pending", None)
            _write_gate(app, state)
            why["refused"] = "io"
            return None
        why["asked"] = True
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # it keeps the lock until it exits; the next ask reads how. Until
            # then and a while after, leave a slow app alone
            state.update(wait_until=now + ASK_WAIT_AFTER_ERROR, slow=True)
            _write_gate(app, state)
            why["error"] = "timeout"
            return None
        # it came back now: a pause after an error runs from here, not from
        # before the ask
        done = time.time() if fixed_now is None else fixed_now
        if _gate_text(app, "status") is None:
            # its wrapper died, and its osascript may not have: that one still
            # holds the lock and may yet write why it failed (-1712). Whoever
            # takes the lock after it ends settles it - as a slow one till then
            state.update(wait_until=done + ASK_WAIT_AFTER_ERROR, slow=True)
            _write_gate(app, state)
            why["error"] = "failed"
            return None
        state, out, _saved = _settle(app, state, done)
        if out is None:
            why["error"] = state.get("last_error")
        elif out.strip() == NOT_RUNNING:
            # quit after ps said it ran: `is running` sends the app no event -
            # the state must not say it answered (gate_says)
            state["unasked"] = True
            _write_gate(app, state)
            why.update(asked=False, refused="not-running")
            return None
        return out
    finally:
        os.close(fd)


def gate_says(app, procs=None):
    """What the last background ask to `app` came to, read from its gate's
    files - never by asking (the first Apple Event to an app shows macOS's
    prompt). None: never asked, or what was recorded no longer holds (the
    app quit first; the copy that stopped answering is gone, or was of
    another boot). Else "answered", "refused" (-1743: Automation), "stuck"
    (-1712, on a copy that still runs - `procs`, default app_snapshot()),
    "slow" (an ask whose osascript still runs: a prompt may be waiting), or
    "failed" - as the next ask will record it: one with no error code while
    quarantined keeps what shut it (_settle), and reads "stuck"."""
    state = _read_gate(app, time.time())
    asked = state.get("asked_pid")
    now_boot = boot_id()
    elsewhen = state.get("boot") is not None and now_boot is not None and state["boot"] != now_boot
    status = _gate_text(app, "status")
    if status is not None:                  # it ended; the next ask settles it
        if status.strip() == "0":
            return None if (_gate_text(app, "out") or "").strip() == NOT_RUNNING else "answered"
        code, stuck = _as_settled(state, ae_error_code(_gate_text(app, "err") or ""), asked)
    elif state.get("pending") or state.get("slow"):
        if _lock_held(app):
            # its osascript still runs. Every ask does, for a moment: only
            # one that timed out, or has run longer than any may (its list
            # was killed), is slow - one inside its time reads as what was
            # recorded before it (review 3 of slices 4-5)
            try:
                age = time.time() - os.stat(_gate_path(app, "json")).st_mtime
            except OSError:
                age = 0.0
            if state.get("slow") or age > ASK_LONGEST:
                return "slow"
            code, stuck = state.get("last_error"), state.get("quarantine")
            if code is None:
                return None                 # not known before it answers
        else:
            # its wrapper died with no word: what its osascript wrote, as
            # the next ask settles it
            code, stuck = _as_settled(state, ae_error_code(_gate_text(app, "err") or ""), asked)
    else:
        code, stuck = state.get("last_error"), state.get("quarantine")
        if code is None:
            return "answered" if asked is not None and not state.get("unasked") else None
    if code == AE_TIMED_OUT:
        if elsewhen:
            return None                     # its copy went with that boot (as ask drops it)
        stuck = [] if stuck is None else ([stuck] if type(stuck) is int else stuck)
        table = app_snapshot() if procs is None else procs
        if not parse_procs(table):
            return "stuck"                  # no process list: as it was recorded
        return "stuck" if set(stuck) & set(app.pids(table)) else None
    return "refused" if code == AE_NOT_PERMITTED else "failed"


def _as_settled(state, code, asked):
    """(code, the pids it names) for an ask's end not yet settled, as _settle
    will record it: no error code while quarantined keeps what shut it."""
    if code is None and state.get("quarantine") is not None:
        return state.get("last_error") or AE_TIMED_OUT, state.get("quarantine")
    return code or "failed", asked


# longer than any background ask may take to answer (they wait at most 5 s):
# one still in flight after this is waiting on something - a prompt, a hang
ASK_LONGEST = 30.0


def gate_retry_at(app):
    """When `app`'s gate asks it again after an ask that timed out inside it
    (STUCK_RETRY), on the wall clock. None when no quarantine is recorded (a
    retry time goes with one: _unquarantine); when none has its time yet - an
    ask's end not settled, or one in flight: its settle decides it; and when
    the time recorded is past the longest wait (a clock set back: _read_gate).
    Read from its files, never asked."""
    state = _read_gate(app, time.time())
    if state.get("pending") or _gate_text(app, "status") is not None:
        return None
    return state.get("retry_at")


def gate_when(app):
    """When `app`'s gate last recorded an ask (its state, or an ask's end),
    on the wall clock - None when it never did."""
    times = []
    for name in ("json", "status"):
        try:
            times.append(os.stat(_gate_path(app, name)).st_mtime)
        except OSError:
            pass
    return max(times) if times else None


def _lock_held(app):
    """Does an ask hold `app`'s gate lock now - its osascript still running?
    Looked at, never waited for: a shared lock taken and let go at once."""
    try:
        fd = os.open(_gate_path(app, "lock"), os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)                        # closing lets go of it
    return False


def _guarded_args(app, args):
    """osascript's arguments with the script guarded: ["-e", script] only - a
    background ask sends nothing else."""
    if len(args) != 2 or args[0] != "-e":
        raise ValueError("a background ask is one script: [\"-e\", script]")
    return ["-e", guarded(app, args[1])]


# ------------------------------------------------------ tab names and panes

def parse_titles(dump):
    """tty -> the name the app shows for it. Junk lines are skipped, never
    fatal: this is another application's output, and a list must still
    render."""
    out = {}
    for line in (dump or "").splitlines():
        tty, sep, name = line.partition("\t")
        if not sep or not name.strip():
            continue
        out[short_tty_full(tty.strip())] = name.strip()
    return out


def parse_panes(dump):
    """tty -> {"pane": unique id, "name": name}. A line with no id is skipped:
    a pane that cannot be found again is no use to a restore."""
    out = {}
    for line in (dump or "").splitlines():
        f = line.split("\t")
        if len(f) < 3 or not f[0].strip() or not f[1].strip():
            continue
        out[short_tty_full(f[0].strip())] = {"pane": f[1].strip(), "name": f[2].strip()}
    return out


PANES_WAIT = 10.0      # a save every 15 minutes may wait out the list's ask


# Tab names change when you rename a tab or a session's title updates - minutes,
# not seconds. They are only a label: which terminals have a window comes from
# ps (App.ttys). So once a minute, whatever the tabs do - each ask is an Apple
# Event, and those froze iTerm2 on 2026-09-29. A new tab shows its "~" fallback
# until the next ask.
TITLES_TTL = 60.0


def titles_cached(cache, now=None, procs=None, owners=None, apps=None):
    """The tab names of `apps`, each at most once per TITLES_TTL: tty -> name.
    `cache` is the runner's dict, the same idiom as the transcript window cache;
    None means always ask. Without `apps`, the apps asked whenever they run:
    one asked only for its sessions (D7) is asked only when the caller says so.

    An answer - even "no tabs" - is kept for the minute. No answer is not: the
    names it had stay up and the next tick asks again, which costs nothing
    while the app is not answering - ask() refuses without sending anything.

    A tty whose pane changed since the ask (`owners`, owners(): tty -> the
    pane's process) loses its name - it shows its "~" fallback, never the old
    session's - with no new ask.
    """
    now = time.time() if now is None else now
    if apps is None:
        apps = [app for app in APPS if not app.ask_only_for_sessions]
    if cache is None:
        out = {}
        for app in apps:
            out.update(app.titles(procs=procs) or {})
        return out
    owners = owners or {}
    entry = cache.get("_titles")
    # any other shape was written by the engine before a hot reload: a miss
    per_app = entry if isinstance(entry, dict) else {}
    out = {}
    for app in apps:
        got = per_app.get(app.key)
        ts, titles, seen = (got if isinstance(got, tuple) and len(got) == 3
                            and isinstance(got[2], dict) else (None, {}, {}))
        kept = {t: name for t, name in titles.items() if seen.get(t) == owners.get(t)}
        if ts is not None and now - ts < TITLES_TTL:
            out.update(kept)
            continue
        fresh = app.titles(procs=procs)
        if fresh is None:
            out.update(kept)    # not asked: the names it had, and ask again next tick
            continue
        per_app[app.key] = (now, fresh, owners)
        out.update(fresh)
    cache["_titles"] = per_app
    return out
