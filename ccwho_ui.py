#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=8.0,<9"]
# ///
"""The list, live, with the brief one keypress away.

Run it as `ccwho` in a terminal, or from the iTerm2 hotkey window. The shebang is
a uv script header: uv fetches Textual on the first run and caches it, so there is
no virtualenv to make and nothing to pip install. Everything it shows comes from
ccwho_engine, which is hot-reloaded, so the rules can be edited while it runs.

What it does that the one-shot table cannot:

  - the second line of every row is the RECAP, with its age
  - -> opens the full brief; at narrow widths it takes the whole screen
  - Enter goes to the window, and nothing here waits for iTerm2 to answer
  - / searches every name a session has, plus what it is about - and the
    ended sessions too, from the index `ccwho ls` searches; Enter reopens one.
    Half a second after the last key it also greps what was said in each -
    your prompts and Claude's replies, any case, a word's forms too (woke,
    woken for wake) - and lists what only that finds under MORE RESULTS, last: the
    closest first, each row showing the message that matched

Collection runs in a worker thread. `claude agents --json` can take 30 seconds
when it is unhappy, and a list that freezes at the moment you reach for it is the
problem this tool exists to solve.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import os
import subprocess
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from textual import events, on, work                                       # noqa: E402
from textual.app import App, ComposeResult                         # noqa: E402
from textual.screen import ModalScreen                             # noqa: E402
from textual.binding import Binding                                # noqa: E402
from textual.containers import Horizontal, Vertical, VerticalScroll  # noqa: E402
from textual.geometry import Region                                # noqa: E402
from textual.widgets import Footer, Input, OptionList, Static      # noqa: E402
from textual.widgets.option_list import Option                     # noqa: E402
from rich.style import Style                                       # noqa: E402
from rich.cells import cell_len                                    # noqa: E402
from rich.text import Text                                         # noqa: E402

import ccwho_engine as engine                                      # noqa: E402
import ccwho_panel as panel                                        # noqa: E402

# What each part of a row is drawn as. The engine says what a part IS; only this
# table says what that looks like, and it is deliberately short: the first screen
# painted whole rows by state, three states shared one colour, and the result was
# a wall of orange that was harder to read than plain text and told you nothing.
ROLE_STYLE = {"mark": "",              # the state's own colour, from STATE_STYLE
              "id": "dim",
              "project": "bold",
              "name": "",              # plain: this is the thing you are reading
              "meta": "dim",
              "action": "bold",        # the one part of a row you click on its own: no underline
              "park": "bold",          # [park]: a part you click on its own too
              "detail": "bold",        # the › that opens the detail, not the jump
              "age": "bold",           # inside a dim line, the age stands out
              "recap": "dim",
              "account": "dim",        # which account the row spends (usage)
              "cache": "dim",          # a large session's size, its cache's minutes
              "cache_warn": "bold #e5a50a",    # amber: its cache expires soon
              "account_was": "bold #e5a50a",   # amber: on another account than it should be
              "pad": ""}

# The usage line's styles (ccwho_usage.STYLES), as ANSI colour names so the
# iTerm2 theme applies (D7). The arrows are bold and never dim (owner, the
# mockup's faint green): a dim line must not fade them.
USAGE_STYLE = {"dim": "dim", "plain": "", "green": "bold green", "red": "bold red",
               "yellow": "yellow", "byellow": "bold yellow"}

# Each state's colour, used on one glyph per row. A heading is not drawn from
# this table: it is amber when its group needs you and green when it does not
# (.heading in CcwhoUi.CSS).
STATE_STYLE = {"needs": "bold #e5a50a",    # amber: it is waiting on you
               "review": "#e5a50a",        # the same amber, unbold: it finished
               "busy": "#33d17a",          # green: it is working
               "quiet": "dim"}             # grey: nothing is happening

# A warm refresh costs about half a second (measured: 0.50s wall, 0.48s of child
# CPU over 16 sessions - ps, iTerm2 and the transcripts). At three seconds that
# is a fifth of a core, all day, for a panel that sits open. So the list
# refreshes every five, and the moments that MATTER get their own look: when you
# come back to it, and right after you answer a session.
# What the terminal calls this window. Without telling it, iTerm2 names the
# window after the running command - "python3", the interpreter uv happened to
# run - in its window list, in Mission Control and in the window menu.
WINDOW_NAME = "ccwho"

# The cheap check runs often; the full scan is the floor under it. Seeing a
# session start needing you is the whole point of the list, so that is the one
# that gets the short interval - and it is file stats only, starting no program
# at all, or it would cost more than the scans it saves.
WATCH_EVERY = 1.0              # "has anything changed?" - 0.5ms to answer
REFRESH_EVERY = 20.0           # a full scan even when nothing moved
# A change seen this soon after a scan ended waits for the rest of it. On 35
# sessions a write came every 2 s, and each started a scan of 3-4 s of CPU, back
# to back: 35% of a core in the list, as much again in the programs it starts
# (2026-11-25). In a list that sat still, a change is still seen within 1 s.
SCAN_GAP = 5.0
# no scan has landed for this long: the list says since when (stale_line). Scans
# on time can be 70 s apart: a tick a little early is skipped (Collector.due),
# so two periods pass, and `claude agents` may take all of its 30 s timeout
STALE_AFTER = 90.0
AFTER_A_JUMP = 2.0             # long enough for the session to notice you
PULSE_EVERY = 0.45             # the blink on a row that is being opened

# There is no second cadence for "the window is hidden". Knowing that a session
# needs you is this tool's job whether or not you are looking at it - one day it
# will say so out loud - and a list that watches less while you are elsewhere is
# a list that tells you late. Measured: the check is 0.5ms, a live fleet of
# fifteen changed four times a minute, and acting on every change is ~4% of a
# core.
FOCUS_DEADLINE = engine.terms.JUMP_DEADLINE
NOTE_TABS_FOR = 2.0     # what macOS may take to say what Rex's windows show, in a scan
ALERT_DEADLINE = 5.0           # osascript's notification: never without one
ALERT_RETRY = 60.0             # a warning not sent: again, but not on every scan
COMPACT_DEADLINE = 5.0         # each of the two asks that type /compact (terms.type_compact)
COMPACT_WAIT = 10.0            # behind an ask in flight: ccwho types, nobody waits on it
COMPACT_RETRY = 30.0           # a try that sent nothing: again after the gate's own pause
# The session index's first build reads every transcript: ~11 s. A read that has
# not come back by this is asked again at the next `/` - a thread worker cannot
# be stopped, and one that never returns must not stop every search after it.
INDEX_PATIENCE = 60.0
# The search also greps what was said in every session (ccwho_index.grep: the
# first one reads every transcript, ~5-9 s; then 0.04-0.3 s, measured 2026-10-07
# over the owner's 125 sessions): once, this long after the last key - not on
# every key.
CONTENT_PAUSE = 0.5
# A grep not back by this is not said to be searching any more: one that hangs
# (a root on a volume that is gone) said so for good (review 2).
CONTENT_PATIENCE = 60.0
# The search box's frame turns this while the grep is to come back: a frame
# that moves is a list that has not hung (the owner, 2026-10-18).
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPIN = 0.1                     # seconds a turn
# A rebuilt list is held off the screen until its rows have mounted
# (paint_when_mounted) - never longer than this: a mount that does not finish
# costs one empty frame, never a list that stops painting.
MOUNT_PATIENCE = 0.5
KEEP_RETRY = 0.02              # seconds: a scroll back that met an unsettled list tries again
NOTHING_SAID = types.MappingProxyType({})   # one object: the cache compares by identity


def awake_clock():
    """Seconds that go on while the Mac sleeps and never go back - what a list's
    age is read on. time.monotonic stops while it sleeps: woken two hours on, the
    list said nothing until its next scan. The wall clock can be set back: an
    hour back, it said nothing for an hour (man 3 clock_gettime). ccwho._mono
    reads the same clock; this module imports ccwho only inside a scan."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


class Fleet:
    """One snapshot of the world, and the questions the screen asks of it."""

    def __init__(self, rows=(), source_ok=True, at="", error="", procs=None,
                 secure="", usage=None, doctor="", compact=False):
        self.source_ok, self.at, self.error = source_ok, at, error
        # Compact at limit, as the scan read accounts.json (ccwho.compact_at_limit)
        self.compact = compact is True
        # doctor's first fault, or "": the list is where a drift shows without
        # `ccwho doctor` (it was the watch's header, and the watch is gone)
        self.doctor = doctor
        # subscription usage, as ccwho_usage.snapshot built it; None = not read
        self.usage = usage
        self.procs = procs if isinstance(procs, dict) else {"collected": False}
        # the open Codex threads are rows too (D16) - the list's own: collect()'s
        # rows stay Claude sessions for everything else that reads them
        try:
            codex = engine.codex_rows(self.procs)
        except Exception:           # an engine from before, or an odd shape
            codex = []
        self.rows = [self.tagged(r) for r in rows] + codex
        # an app holding macOS Secure Input: no hotkey works until it lets go.
        # The list can still come forward (click iTerm2, run ccwho), so it is
        # where a dead hotkey gets explained
        self.secure = secure
        # collect()'s second answer: what agents started, the ports they hold,
        # what was left behind. None is "not collected": the list stays quiet
        # (a false alarm on every start is still an alarm) and `p` says unknown
        # - set at the top, since the Codex rows are built from it

    def tagged(self, row):
        """The row, with the account it spends when 2+ accounts are seen. A copy:
        the collected row is not ours to change. Usage never costs a row."""
        try:
            tag = engine.ccwho_usage.row_tag(self.usage, row.get("sessionId", ""))
        except Exception:
            tag = ""
        return dict(row, usage_tag=tag) if tag else row

    def with_usage(self, usage):
        """A fleet as this one with another usage snapshot - one with a name
        saved here (ccwho_usage.with_labels) - as a scan makes it: the row of
        a Claude session says its account by it, a Codex row is as it was. A
        new fleet, and this one stays as it is: what the list keeps by the
        fleet it came from (the rows a search found) is made again."""
        new = copy.copy(self)
        new.usage = usage
        new.rows = [r if r.get("kind") == "codex"
                    else new.tagged({k: v for k, v in r.items() if k != "usage_tag"})
                    for r in self.rows]
        return new

    def visible(self, query):
        return engine.ui_filter(self.rows, query)

    def groups(self, query, also=()):
        """The rows the search finds, in their groups - and `also`, the running
        rows the session index finds by what they were about."""
        shown = self.visible(query)
        seen = {id(r) for r in shown}
        return engine.ui_groups(shown + [r for r in also if id(r) not in seen])


def brief_parts(b, row):
    """The brief's parts with their fields - from an engine reloaded from before
    fields too, which gives three per part and knows no fields."""
    try:
        return engine.brief_parts(b, row, fields=True)
    except TypeError:
        return [[(t, s, v, None) for t, s, v in line] for line in engine.brief_parts(b, row)]


class Brief(Static):
    """The detail's text. A value you can click lights up under the mouse, as a
    row's arrow does: Textual 8 marks it as a link but no longer draws the hover,
    and iTerm2 keeps every click but the left one - what a click does must show."""

    # not drawn as links: no underline, and not the theme's link colour - what a
    # click copies looks like the text around it until the mouse is on it, as
    # the row's arrow does
    auto_links = False

    # The keys, once → takes them in here (Finder's column view: → into the
    # column, ← back out). Bound on the widget with focus, so the footer says
    # what they do here, and Enter is a copy, not the list's jump.
    can_focus = True
    BINDINGS = [
        Binding("down,j", "step(1)", "down", show=False),
        Binding("up,k", "step(-1)", "up", show=False),
        Binding("enter", "copy", "copy"),
        # the footer says what `x` does on the line the keys are on (check_action)
        Binding("x", "kill", "kill"),
        Binding("x", "clean", "clean all"),
        # neither (the session brief, or no line): `x` goes on to the list's -
        # the session's box, which asks before it does anything
        Binding("left,escape", "leave", "back"),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.base = Text()
        self.lit = None         # the part under the mouse or the keys, or None
        self.values = {}        # part -> what a click on it copies
        self.fields = {}        # part -> which value it is ("closing", "tty")

    def show(self, text):
        # with the keys in here, a refresh keeps them where they were: on the
        # same field, whatever it says now (a recap and a new closing arrive in
        # one refresh); else on the same value, the nearest if it shows twice;
        # else at the same place
        at = self.lit
        was, field = self.values.get(at), self.fields.get(at)
        self.base = text
        self.values, self.fields = {}, {}
        for span in text.spans:
            meta = getattr(span.style, "meta", None) or {}
            if "part" in meta:
                self.values[meta["part"]] = meta.get("value")
                self.fields[meta["part"]] = meta.get("field")
        self.lit = None
        if self.has_focus and not self.values:
            # nothing to be on here: the keys go back - and only the keys. This
            # runs inside a paint; closing the pane here left it half closed
            self.app.leave_detail(close=False)
        elif self.has_focus and field in KILL_FIELDS:
            # a process the keys were on: the same one, or none - never the one
            # that moved into its place, which `x` would then ask to kill
            same = [p for p, v in self.values.items() if v == was and self.fields.get(p) == field]
            self.lit = same[0] if same else None
            if self.lit is not None:
                self.call_after_refresh(self.follow)
        elif self.has_focus:
            near = (lambda ps: min(ps, key=lambda p: abs(p - (at or 0))))
            same_field = [p for p, f in self.fields.items() if f == field]
            same = [p for p, v in self.values.items() if v == was]
            # the field known and gone: the next one - not the same text in
            # another field, up the pane or past the ones between
            self.lit = (near(same_field) if same_field else self.after(field, at) if field
                        else near(same) if same else max(0, min(len(self.values) - 1, at or 0)))
            self.call_after_refresh(self.follow)
        self.paint()

    def after(self, field, at):
        """The field under the keys is gone: the next one still here, in the
        brief's order - never up to one that arrived above - else the last."""
        order = engine.BRIEF_FIELDS     # a field known: an engine that knows them
        if field in order:
            k = order.index(field)
            rank = {p: order.index(f) for p, f in self.fields.items() if f in order}
            later = [p for p, r in rank.items() if r > k]
            if later:
                return min(later, key=lambda p: rank[p])
            if rank:
                return max(rank, key=lambda p: rank[p])
        return max(0, min(len(self.values) - 1, at or 0))

    def focus_on_click(self):
        # a click copies; it does not take the keys in here - that is a second →
        return False

    def paint(self):
        # what `x` does follows the line the keys are on: the footer is rebuilt
        # when that changes, not on every paint (a hover paints too)
        field = self.fields.get(self.lit)
        if field != getattr(self, "_x_for", None):
            self._x_for = field
            self.refresh_bindings()
        text = self.base.copy()
        if self.lit is not None:        # part 0 is a part: the id
            for span in self.base.spans:
                meta = getattr(span.style, "meta", None) or {}
                if meta.get("part") == self.lit:
                    text.stylize("reverse", span.start, span.end)
        self.update(text)

    def on_focus(self, event):
        if self.lit is None and self.values:
            self.lit = 0
            self.paint()
            self.call_after_refresh(self.follow)

    def on_blur(self, event):
        if self.lit is not None:
            self.lit = None
            self.paint()

    def action_step(self, step):
        if not self.values:
            return
        at = self.lit if self.lit is not None else -1
        self.lit = max(0, min(len(self.values) - 1, at + step))
        self.paint()
        self.call_after_refresh(self.follow)

    def follow(self):
        """Scroll the detail so the value the keys are on can be seen."""
        detail = self.parent
        for y in range(self.size.height):
            if any(seg.style and seg.style.reverse and seg.text.strip()
                   for seg in self.render_line(y)):
                detail.scroll_to_region(Region(0, self.virtual_region.y + y, 1, 1),
                                        animate=False)
                return

    def action_copy(self):
        value = self.values.get(self.lit)
        if value and self.fields.get(self.lit) == "keep":
            self.app.action_keep_account()
        elif value and self.fields.get(self.lit) == "keepall":
            self.app.action_keep_all()
        elif value:
            self.app.action_copy_value(value)

    def action_leave(self):
        self.app.leave_detail()

    def check_action(self, action, parameters):
        """`x` shows - and works - only where it does something: "kill" on a
        process, "clean all" on the left-behind heading."""
        field = self.fields.get(self.lit)
        if action == "kill":
            return field == "proc"
        if action == "clean":
            return field == "clean"
        return True

    def action_kill(self):
        """`x` on a process of the process screen kills it and what runs under
        it - after the box lists what that takes."""
        if self.fields.get(self.lit) == "proc":
            self.app.ask_kill("proc", self.values.get(self.lit))

    def action_clean(self):
        """`x` on the left-behind heading cleans it all - after the box."""
        if self.fields.get(self.lit) == "clean":
            self.app.ask_kill("clean", None)

    def on_mouse_move(self, event):
        if self.has_focus:
            return              # the keys are in here: the one light is theirs
        lit = (event.style.meta or {}).get("part")
        if lit is not None and lit != self.lit:
            self.lit = lit
            self.paint()
        elif lit is None and self.lit is not None and not self.has_focus:
            self.lit = None
            self.paint()

    def on_leave(self, event):
        # with the keys in here, the value they are on stays lit
        if self.lit is not None and not self.has_focus:
            self.lit = None
            self.paint()


class Row(Static):
    """One session: what it is, and what it is about.

    The text is built from the parts the engine names, each drawn by its role.
    No markup is parsed: a session title containing [brackets] is a title, not
    a style, and the only way to be sure of that is never to parse it.
    """

    # The keys are bound HERE, on the thing that has focus. On the App they
    # were reached only after the scrolling container had already taken up and
    # down for itself, so with more sessions than the window could hold the
    # list scrolled and the selection never moved.
    BINDINGS = [
        Binding("down,j", "app.next", "down", show=False),
        Binding("up,k", "app.prev", "up", show=False),
    ]

    def __init__(self, row, width):
        self.row = row
        self.width = width
        self.lit = None         # the action under the mouse: "detail", "kill" or None
        self.mouse_at = None    # (x, y) in the text, while the mouse is on the row
        # NOT _render: Widget._render is Textual's own, and overriding it with a
        # different signature breaks every paint. Same trap as self.query.
        super().__init__(self._as_text(width), markup=False)
        self.can_focus = True
        self.add_class("row")

    def text_width(self):
        """The cells the text is drawn in. Once laid out that is the row's own
        content width - which the list's scrollbar makes narrower: laid out any
        wider, a full line lost its end, a [kill stuck process…] button included."""
        try:
            drawn = self.content_region.width
        except Exception:       # the text is first built before the widget exists
            drawn = 0
        return drawn if drawn > 0 else max(40, self.width - 4)

    def spans_lines(self):
        """The two lines, each as (text, role) parts, at the width laid out."""
        return engine.ui_row_cells(self.row, width=self.text_width(),
                                   tag=self.row.get("usage_tag", ""))

    def on_resize(self, event):
        # the scrollbar came or went: lay the text out at the width it now has
        if self.words(self.width) != self.painted:
            self.refresh_text(self.width)

    def spans(self):
        """(text, role) for every part on both lines - what the tests read."""
        first, second = self.spans_lines()
        return list(first) + [("\n", "pad")] + list(second)

    def words(self, width):
        """Exactly what would be on screen at this width, as one string."""
        was, self.width = self.width, width
        try:
            return "".join(text for text, _ in self.spans())
        finally:
            self.width = was

    def _as_text(self, width):
        self.width = width
        self.painted = self.words(width)
        state = STATE_STYLE.get(engine.ui_state_style(self.row), "")
        text = Text(no_wrap=True, overflow="crop")
        # read again for this text: a row rewritten under a still mouse has moved
        # its parts, and the light follows what is under the mouse now
        self.lit = self.action_at(*self.mouse_at) if self.mouse_at else None
        lit = {"detail": "detail", "kill": "action", "park": "park"}.get(self.lit)
        for part, role in self.spans():
            style = state if role == "mark" else ROLE_STYLE.get(role, "")
            # under the mouse, the part a click on it acts on lights up
            text.append(part, style=f"{style} reverse".strip() if role == lit else style)
        return text

    def action_at(self, x, y):
        """What a click at (x, y) of the text does on its own, or None."""
        return engine.ui_action_at(self.row, self.text_width(), y, x,
                                   tag=self.row.get("usage_tag", ""))

    def on_mouse_move(self, event):
        at = event.get_content_offset(self)
        self.mouse_at = (at.x, at.y) if at is not None else None
        if (self.action_at(*self.mouse_at) if self.mouse_at else None) != self.lit:
            self.refresh_text(self.width)

    def on_leave(self, event):
        self.mouse_at = None
        if self.lit:
            self.refresh_text(self.width)

    def refresh_text(self, width):
        self.update(self._as_text(width))


# the parts of the process screen `x` acts on: a process (its pid), and the
# left-behind heading (clean it all)
KILL_FIELDS = ("proc", "clean")


class AnswersOnce:
    """A box that answers one time. A key or a click that was on its way when
    the box closed (Enter held down, a click made two times) reaches the box
    after that: it closed again, Textual raised, and the list went down
    (review of name-accounts slice 2, 2026-10-12). Every box of the list
    answers through here: none calls dismiss itself."""

    answered = False

    def answer(self, value):
        # not under another box - one that a worker put over this one while
        # a key was on its way (`o` reads the saves off the UI thread):
        # dismiss takes the top screen off, whichever it is, and this box
        # then could not be closed (review of slice 3)
        if not self.answered and self.app.screen is self:
            self.answered = True
            self.dismiss(value)


class KillBox(AnswersOnce, ModalScreen):
    """What a kill takes, before it does: every process with what ccwho doubts
    about it, and what it spares and why - the list `ccwho kill` prints. Enter,
    `y` or a click on [kill] kills; Esc, `n` or ✕ closes. The result then
    replaces the list; Enter or Esc closes it. `on_kill` is set by the list."""

    DEFAULT_CSS = """
    KillBox { align: center middle; }
    #killbox { width: 90%; max-width: 110; height: auto;
               border: round $error; background: $surface; padding: 0 1; }
    #killtop { height: auto; }
    #killhead { width: 1fr; text-style: bold; }
    #killclose { width: 3; color: $text-muted; }
    #killclose:hover { background: $accent; color: $text; }
    #killscroll { height: auto; }
    #killbody { height: auto; }
    #killbar { height: auto; margin-top: 1; }
    #killgo { width: auto; background: $error; color: $text; padding: 0 1; }
    #killgo:hover { text-style: bold reverse; }
    #killhint { width: 1fr; color: $text-muted; padding: 0 1; }
    """

    BINDINGS = [
        Binding("y,enter", "go", "kill"),
        Binding("n,escape", "close", "close"),
    ]

    CHROME = 5      # the box's rows besides the list: border 2, title 1, bar and its margin 2

    def __init__(self, title, lines, can_kill, verb="kill"):
        super().__init__()
        self.title_text, self.lines, self.verb = title, list(lines), verb
        self.state = "ask" if can_kill else "done"
        self.on_kill = None
        self.seen = set()       # the list's rows that have been on screen

    def compose(self) -> ComposeResult:
        with Vertical(id="killbox"):
            with Horizontal(id="killtop"):
                yield Static(self.title_text, id="killhead", markup=False)
                yield Static(" ✕ ", id="killclose", markup=False)
            yield VerticalScroll(Static("\n".join(self.lines), id="killbody", markup=False),
                                 id="killscroll")
            with Horizontal(id="killbar"):
                yield Static(f" {self.verb} ", id="killgo", markup=False)
                yield Static(self.hint(), id="killhint", markup=False)

    def on_mount(self):
        scroll = self.query_one("#killscroll")
        scroll.focus()                  # ↓ and PgDn scroll the list
        self.watch(scroll, "scroll_y", lambda _y: self.moved(), init=False)
        self.fit()
        self.call_after_refresh(self.looked)

    def on_resize(self, event):
        # another size wraps the lines anew: what was seen is counted again
        self.fit()
        self.seen = set()
        self.call_after_refresh(self.looked)

    def fit(self):
        """The list gets what 85% of the window leaves after the box's border,
        title and [kill] line - the box is its list plus those, so they always
        show."""
        found = self.query("#killscroll")
        if found:
            box = max(self.CHROME + 3, int(self.size.height * 0.85))
            found.first().styles.max_height = box - self.CHROME

    REST = 0.25     # seconds the view must stay put for its rows to count as seen

    def moved(self):
        """The list scrolled: its rows count once the view rests - a scroll that
        flies past the middle (End, a drag) shows it to nobody."""
        timer = getattr(self, "_rest", None)
        if timer is not None:
            timer.stop()
        self._rest = self.set_timer(self.REST, self.looked)
        self.paint()

    def looked(self):
        """The rows on screen now count as seen; the hint says what is left."""
        found = self.query("#killscroll")
        if found:
            scroll = found.first()
            y, h = int(scroll.scroll_y), scroll.size.height
            if h > 0:
                self.seen.update(range(y, y + h))
        self.paint()

    def unseen(self):
        """How many of the list's rows were never on screen - a kill waits for
        them. Not laid out yet is not seen: 1."""
        found = self.query("#killscroll")
        if not found:
            return 1
        scroll = found.first()
        rows = scroll.virtual_size.height
        if scroll.size.height <= 0 or rows <= 0:
            return 1
        return len(set(range(rows)) - self.seen)

    def hint(self):
        if self.state == "ask" and self.unseen():
            return (f"not all of the list was on screen yet - scroll through it (↓ PgDn)"
                    f" to {self.verb}")
        return {"ask": f"y or Enter {self.verb}s · n or Esc closes",
                "killing": self.doing(), "done": "Enter or Esc closes"}[self.state]

    def doing(self):
        return "stopping..." if self.verb == "stop" else "killing..."

    def paint(self, lines=None):
        if not self.query("#killbody"):
            return                          # not composed yet
        if lines is not None:
            self.query_one("#killbody").update("\n".join(lines))
        self.query_one("#killgo").display = self.state == "ask"
        self.query_one("#killhint").update(self.hint())

    def action_go(self):
        if self.answered:               # closed: a click on [kill] was on its way
            return
        if self.state == "ask" and self.unseen():
            self.paint()                    # nothing is killed that was not seen
            return
        if self.state == "ask":
            self.state = "killing"
            self.paint([self.doing()])
            if self.on_kill:
                self.on_kill()
        elif self.state == "done":
            self.answer(None)

    def action_close(self):
        if self.state != "killing":     # a kill under way reports here when it ends
            self.answer(None)

    def show_result(self, lines):
        self.state = "done"
        self.paint(lines)

    def on_click(self, event):
        widget = getattr(event, "widget", None)
        if widget is not None and widget.id == "killgo":
            self.action_go()
        elif widget is not None and widget.id == "killclose":
            self.action_close()


class ChoiceBox(AnswersOnce, ModalScreen):
    """What `x` can do to one session (the owner's D10, 2026-09-27): only the
    choices that fit it, each a key and a line to click. Every choice asks again
    on its own before it acts - the stuck items' `l` in the kill dialog about
    them alone. Esc or ✕ closes; a key it does not offer does nothing."""

    DEFAULT_CSS = """
    ChoiceBox { align: center middle; }
    #choicebox { width: auto; min-width: 50; max-width: 100; height: auto;
                 border: round $warning; background: $surface; padding: 0 1; }
    #choicetop { height: auto; }
    #choicehead { width: 1fr; text-style: bold; }
    #choiceclose { width: 3; color: $text-muted; }
    #choiceclose:hover { background: $accent; color: $text; }
    .choice { width: 100%; height: auto; }
    .choice:hover { background: $accent; }
    .choicenote { color: $text-muted; height: auto; }
    """

    BINDINGS = [Binding("escape", "close", "close")]

    def __init__(self, title, choices, notes=()):
        super().__init__()
        self.title_text, self.choices, self.notes = title, list(choices), list(notes)

    def compose(self) -> ComposeResult:
        with Vertical(id="choicebox"):
            with Horizontal(id="choicetop"):
                yield Static(self.title_text, id="choicehead", markup=False)
                yield Static(" ✕ ", id="choiceclose", markup=False)
            for key, label in self.choices:
                yield Static(f"{key}  {label}", id=f"choice-{key}", classes="choice",
                             markup=False)
            for note in self.notes:
                yield Static(note, classes="choicenote", markup=False)
            yield Static("Esc closes", classes="choicenote", markup=False)

    def on_key(self, event):
        if event.key in {k for k, _ in self.choices}:
            event.stop()
            self.answer(event.key)

    def on_click(self, event):
        widget = getattr(event, "widget", None)
        wid = getattr(widget, "id", None) or ""
        if wid == "choiceclose":
            self.answer(None)
        elif wid.startswith("choice-"):
            self.answer(wid[len("choice-"):])

    def action_close(self):
        self.answer(None)


class ParkBox(AnswersOnce, ModalScreen):
    """Park one session: a line for why you keep it, which may stay empty.
    Enter parks, Esc or ✕ parks nothing. The answer is the note ("" for none),
    or None. Used now and then, so it says what it does (and when the park
    ends) where you type."""

    DEFAULT_CSS = """
    ParkBox { align: center middle; }
    #parkbox { width: 72; max-width: 100%; height: auto;
               border: round $accent; background: $surface; padding: 0 1; }
    #parktop { height: auto; }
    #parkhead { width: 1fr; text-style: bold; }
    #parkclose { width: 3; color: $text-muted; }
    #parkclose:hover { background: $accent; color: $text; }
    .parknote { color: $text-muted; height: auto; }
    """

    BINDINGS = [Binding("escape", "close", "close")]

    def __init__(self, title, until="it writes a new turn or you go to it"):
        super().__init__()
        self.title_text, self.until = title, until

    def compose(self) -> ComposeResult:
        with Vertical(id="parkbox"):
            with Horizontal(id="parktop"):
                yield Static(f"park {self.title_text}", id="parkhead", markup=False)
                yield Static(" ✕ ", id="parkclose", markup=False)
            yield Static(f"why do you keep it? (optional) - it moves to PARKED until"
                         f" {self.until}; z on it there unparks it",
                         classes="parknote", markup=False)
            yield Input(placeholder="a note for yourself", id="parknote")
            yield Static("Enter parks · Esc closes", classes="parknote", markup=False)

    def on_mount(self):
        self.query_one("#parknote", Input).focus()

    @on(Input.Submitted, "#parknote")
    def submitted(self, event):
        self.answer(event.value)

    def on_click(self, event):
        if getattr(getattr(event, "widget", None), "id", None) == "parkclose":
            self.answer(None)

    def action_close(self):
        self.answer(None)


class SavesMenu(AnswersOnce, ModalScreen):
    """Which save to reopen: every one, newest first and highlighted.

    Enter or a click on a line reopens that save; Esc closes. The answer is the
    save's path, or None. The newest save is not always the one you want: the
    autosave keeps writing after a restart, so it can hold only what you
    started since - the loops, first - and the line marked "last save before
    the restart" is the fleet the restart took away.
    """

    DEFAULT_CSS = """
    SavesMenu { align: center middle; }
    #savesbox { width: 90%; max-width: 100; height: auto; max-height: 80%;
                border: round $accent; background: $surface; padding: 0 1; }
    #savestop { height: auto; }
    #saveshead { color: $text-muted; width: 1fr; }
    #savesclose { width: 3; color: $text-muted; }
    #savesclose:hover { background: $accent; color: $text; }
    #saves { height: auto; max-height: 20; border: none; }
    """

    BINDINGS = [
        Binding("escape", "close", "close"),
        Binding("j", "down", "down", show=False),
        Binding("k", "up", "up", show=False),
    ]

    def __init__(self, points):
        super().__init__()
        self.points = points

    def compose(self) -> ComposeResult:
        with Vertical(id="savesbox"):
            with Horizontal(id="savestop"):
                yield Static("reopen a save - enter or click a line, esc to close."
                             " Sessions still running, and those Claude Desktop or a"
                             " program ran, are left alone.",
                             id="saveshead", markup=False)
                # the owner's iTerm2 passes only a plain left click: Esc is
                # not the only way out
                yield Static(" ✕ ", id="savesclose", markup=False)
            yield OptionList(*[Option(Text(engine.save_point_line(
                                   p, booted=p.get("booted")), no_wrap=True,
                                   overflow="ellipsis"), id=p["path"])
                               for p in self.points], id="saves")

    def on_mount(self):
        # OptionList starts on its first line, the newest save. Behind this
        # screen the list's own keys are off (Textual's modal), so j moves here
        self.query_one("#saves").focus()

    @on(OptionList.OptionSelected, "#saves")
    def chosen(self, event):
        self.answer(event.option.id)

    def action_close(self):
        self.answer(None)

    @on(events.Click)
    def clicked(self, event):
        """The ✕, or anywhere outside the box, closes it."""
        widget = getattr(event, "widget", None)
        if widget is not None and widget.id == "savesclose":
            self.answer(None)
            return
        while widget is not None and widget.id != "savesbox":
            widget = widget.parent
        if widget is None:
            self.answer(None)

    def action_down(self):
        self.query_one("#saves").action_cursor_down()

    def action_up(self):
        self.query_one("#saves").action_cursor_up()


# an account in the accounts list has this many cells of text: with the box's
# frame, its padding and the list's own (BOX_FRAME: the 70 of the CSS) it fits
# an 80-column terminal; in a narrower window the box takes the whole width
BOX_CELLS, BOX_FRAME = 64, 6
# `a` with no account on the line: one line that says why, and no box
NO_ACCOUNTS = {"not_set_up": "no account to name - ccwho setup adds the usage line",
               "waiting": "no account to name yet - sessions report after their next reply",
               "off": "usage is off - ccwho setup --usage turns it on"}


NAME_NOTE = "Enter or click to name the account"


class AccountsBox(AnswersOnce, ModalScreen):
    """Every account on the usage line, to name one (a user, 2026-10-11: a
    fingerprint is hard to remember). Each has who it is - its name on the
    line, its kind, its whole hash, email or limit - and under that who spends
    it now: a hash does not say which account it is, its sessions do. A first
    line too long for the box wraps; nothing of it is cut.

    Enter or a click on an account answers its id; Esc, ✕ or a click outside
    answers None. The entries are its own: a scan changes nothing in here."""

    DEFAULT_CSS = """
    AccountsBox { align: center middle; }
    #accountsbox { width: 70; max-width: 100%; height: auto;
                   border: round $accent; background: $surface; padding: 0 1; }
    #accountstop { height: auto; }
    #accountshead { width: 1fr; text-style: bold; }
    #accountsclose { width: 3; color: $text-muted; }
    #accountsclose:hover { background: $accent; color: $text; }
    #accounts { height: auto; border: none; }
    .accountsnote { color: $text-muted; height: auto; }
    #settings { height: auto; border-top: solid $accent 50%; border-title-align: left;
                border-title-color: $text-muted; }
    #compactline { height: auto; }
    #compactline:hover { background: $accent; }
    #compactkeys { color: $text-muted; height: auto; }
    """

    # before the list's own keys (priority): its up and down go round from
    # the last account to the first, and here the highlight stops at the ends
    BINDINGS = [
        Binding("escape", "close", "close"),
        Binding("down,j", "down", "down", show=False, priority=True),
        Binding("up,k", "up", "up", show=False, priority=True),
        Binding("c", "compact", "compact at limit", show=False),
    ]

    def __init__(self, entries, start=None, compact=None, set_compact=None):
        """`compact`: Compact at limit's setting, None when it is not offered;
        `set_compact(on)` saves it and answers the setting after it."""
        super().__init__()
        self.entries, self.start = list(entries), start
        self.compact, self.set_compact = compact, set_compact

    def compose(self) -> ComposeResult:
        with Vertical(id="accountsbox"):
            with Horizontal(id="accountstop"):
                yield Static("accounts", id="accountshead", markup=False)
                # iTerm2 passes only a plain left click: Esc is not the only way out
                yield Static(" ✕ ", id="accountsclose", markup=False)
            yield OptionList(*[Option(self.lines(e), id=e["id"]) for e in self.entries],
                             id="accounts")
            # the key of an account, under the accounts; what is no account's,
            # in a section of its own (a user, 2026-10-22: under the accounts, the
            # setting read as the highlighted account's). Esc, on the last line
            if self.compact is None:
                yield Static(NAME_NOTE + " · Esc closes", id="namenote", classes="accountsnote",
                             markup=False)
                return
            yield Static(NAME_NOTE, id="namenote", classes="accountsnote", markup=False)
            settings = Vertical(id="settings")
            settings.border_title = " settings "    # drawn as it is: no room of its own
            with settings:
                yield Static(self.compact_text(), id="compactline", markup=False)
                yield Static(self.compact_keys(), id="compactkeys", markup=False)

    def compact_text(self):
        text = Text(f"compact at limit: {'on' if self.compact else 'off'}")
        text.append("\n  /compact a session of 400k+ near its account's limit", style="dim")
        return text

    def compact_keys(self):
        return f"c or click to turn it {'off' if self.compact else 'on'} · Esc closes"

    def action_compact(self):
        """c, or a click on its line: Compact at limit the other way - the
        list stays open, and its line says what was saved."""
        if self.compact is None or self.set_compact is None:
            return
        self.compact = self.set_compact(not self.compact) is True
        self.query_one("#compactline", Static).update(self.compact_text())
        self.query_one("#compactkeys", Static).update(self.compact_keys())

    @staticmethod
    def lines(entry):
        text = Text(f"{entry['shown']} · {entry['who']}")
        text.append(f"\n  {entry['now']}", style="dim")
        return text

    def on_mount(self):
        box = self.query_one("#accounts")
        self.fit()
        self.call_after_refresh(self.fit)
        box.focus()
        ids = [e["id"] for e in self.entries]
        box.highlighted = ids.index(self.start) if self.start in ids else 0

    def on_resize(self, event):
        self.fit()
        self.call_after_refresh(self.fit)

    def fit(self):
        """More accounts than fit: the list scrolls, and the top line and the
        key lines stay (the frame, the top line and a row of the screen, and
        the name key's rows) - and the settings, when they are there (their
        rule, the line and its keys). A line wraps in a narrow box: its rows
        as laid out, and before that as its text needs them."""
        room = max(1, min(BOX_CELLS + BOX_FRAME, self.app.size.width) - 4)

        def need(text):
            return sum(max(1, -(-cell_len(line) // room)) for line in text.split("\n"))
        note = self.query_one("#namenote")
        under = note.outer_size.height or need(str(note.content))
        if self.compact is not None:
            under += self.query_one("#settings").outer_size.height or (
                1 + need(self.compact_text().plain) + need(self.compact_keys()))
        self.query_one("#accounts").styles.max_height = max(2, self.app.size.height - 5 - under)

    @on(OptionList.OptionSelected, "#accounts")
    def chosen(self, event):
        self.answer(event.option.id)

    def action_close(self):
        self.answer(None)

    @on(events.Click)
    def clicked(self, event):
        """The ✕, or anywhere outside the box, closes it."""
        widget = getattr(event, "widget", None)
        if widget is not None and widget.id == "accountsclose":
            self.answer(None)
            return
        if widget is not None and widget.id == "compactline":
            self.action_compact()
            return
        while widget is not None and widget.id != "accountsbox":
            widget = widget.parent
        if widget is None:
            self.answer(None)

    def action_down(self):
        self.move(1)

    def action_up(self):
        self.move(-1)

    def move(self, step):
        box = self.query_one("#accounts")
        box.highlighted = max(0, min(box.option_count - 1, (box.highlighted or 0) + step))


class NameBox(AnswersOnce, ModalScreen):
    """Name one account: who it is, who spends it now, one line to type. Enter
    hands the text to `save` (the list's: ccwho.name_account). A name it
    refuses, or a save that fails, stays in the box with the reason, and the
    text stays. Esc or ✕ closes with no change; a click outside does nothing:
    a stray click must not lose what was typed. The answer is what the save
    said, or None. The field starts with the stored name, selected, so typing
    takes its place; an empty field removes the name. Nothing here is about
    the status bars (a user, 2026-10-12: no qualifier)."""

    DEFAULT_CSS = """
    NameBox { align: center middle; }
    #namebox { width: 70; max-width: 100%; height: auto;
               border: round $accent; background: $surface; padding: 0 1; }
    #nametop { height: auto; }
    #namehead { width: 1fr; text-style: bold; }
    #nameclose { width: 3; color: $text-muted; }
    #nameclose:hover { background: $accent; color: $text; }
    .namenote { color: $text-muted; height: auto; }
    #namewhy { color: $warning; height: auto; }
    """

    BINDINGS = [Binding("escape", "close", "close")]

    def __init__(self, entry, stored, save):
        super().__init__()
        self.entry, self.stored, self.save = entry, stored or "", save

    def compose(self) -> ComposeResult:
        e = self.entry
        with Vertical(id="namebox"):
            with Horizontal(id="nametop"):
                yield Static(f"name the account {e['shown']}", id="namehead", markup=False)
                yield Static(" ✕ ", id="nameclose", markup=False)
            yield Static(e["who"], classes="namenote", markup=False)
            yield Static(e["now"], classes="namenote", markup=False)
            yield Input(value=self.stored, placeholder="a name, for example work",
                        id="namefield")
            yield Static("", id="namewhy", markup=False)
            again = f"empty: {e['own']} again · " if self.stored else ""
            yield Static(f"Enter names it · {again}Esc closes", classes="namenote", markup=False)

    def on_mount(self):
        self.query_one("#namewhy").display = False
        self.query_one("#namefield", Input).focus()

    @on(Input.Submitted, "#namefield")
    def submitted(self, event):
        event.stop()
        if self.answered:               # a second Enter: the first saved it
            return
        try:
            done = self.save(event.value)
            result, why = done.get("result"), done.get("why")
        except Exception as ex:         # never the reason the list goes down
            result, why = "failed", f"could not save ({type(ex).__name__}) - nothing changed"
        if result in ("set", "removed", "same"):
            self.answer(done)
            return
        if not (isinstance(why, str) and why):      # an engine that changed under the list
            why = "could not save - nothing changed"
        if result == "busy":
            why += " - press Enter again"
        box = self.query_one("#namewhy")
        box.update(why)
        box.display = True

    def on_click(self, event):
        if getattr(getattr(event, "widget", None), "id", None) == "nameclose":
            self.answer(None)

    def action_close(self):
        self.answer(None)


class SearchBox(Input):
    """The search box. Its frame says how the grep of what was said goes, in
    the form that fits its width - known here first: the list's own width check
    could paint before the box had its new width (review2 R2-1)."""

    def on_resize(self, event):
        self.app.paint_frame()


class CcwhoUi(App):
    """The screen. Everything it knows comes from a Fleet snapshot."""

    # Textual focuses the first focusable widget on mount, which is the search
    # Input - a box that is not on screen. The list decides its own focus.
    AUTO_FOCUS = None

    TITLE = WINDOW_NAME

    CSS = """
    Screen { layout: vertical; }
    #header { height: 1; }
    #usage, #ports, #procline { height: auto; padding: 0 1; }
    #banner { height: auto; color: $warning; }
    #body { height: 1fr; }
    #list { width: 1fr; }
    #detail { width: 38%; border-left: solid $panel; padding: 0 1; }
    #detail.full { width: 1fr; border-left: none; }
    /* While it is open, the search box has an accent frame, whether or not
       you type in it: an input's own frame - grey, blue while you type - was
       missed, and a list the search cuts looked like the whole fleet. */
    #search { height: 3; border: round $accent; }
    .row { height: 2; padding: 0 1; border-left: blank; }
    /* The selected row is a block of colour with a bar down its left edge, not
       a shade of the background: on a dark terminal $boost was invisible. */
    .row.selected { background: $primary 60%; border-left: thick $accent; }
    /* Being opened: a slow blink between two shades, so a row that is waiting
       on iTerm2 is obvious from across the room. */
    .row.acting { background: $warning 30%; border-left: thick $warning; }
    .row.acting.pulse { background: $warning 70%; }
    .heading { color: $accent; text-style: bold; padding: 1 1 0 1; }
    /* A group that does not need you: the green of a busy mark. In the amber
       of NEEDS YOU, STOPPED was read at a glance as a question waiting. */
    .heading.calm { color: #33d17a; }
    #closebar { dock: top; height: 1; align: right top; }
    #close { width: 3; height: 1; color: $text-muted; }
    #close:hover { background: $accent; color: $text; }
    """

    BINDINGS = [
        Binding("enter", "go", "go to"),
        # an ended row (a search found it): Enter reopens it - check_action
        # picks which of the two the footer shows
        Binding("enter", "reopen_ended", "resume"),
        Binding("right", "detail", "detail"),
        Binding("left,escape", "back", "back"),
        Binding("slash", "search", "search"),
        Binding("p", "procs", "processes"),
        # every account on the usage line, to name one. Used a few times a
        # year, and in the footer all the time (a user, 2026-10-12): the place
        # to find it again when a new hash appears
        Binding("a", "accounts", "accounts"),
        Binding("j,down", "next", "down", show=False),
        Binding("k,up", "prev", "up", show=False),
        Binding("o", "reopen", "reopen"),
        # the footer names it only on a row it can act on (check_action)
        Binding("x", "row_x", "kill or stop"),
        # no choice on this row: `x` says why, and the footer shows no `x`
        Binding("x", "row_nothing", "", show=False),
        # park a session you keep but will not work on now; on a parked row,
        # unpark it - check_action picks which of the two the footer shows
        Binding("z", "park", "park"),
        Binding("z", "unpark", "unpark"),
        Binding("r", "restart", "restart", show=False),
        Binding("q", "quit", "quit"),
        # to the shell: in Rex's quick terminal q hides the window (action_quit)
        Binding("ctrl+q", "quit_to_shell", "", show=False, priority=True),
    ]

    def __init__(self, adapter=None, collector=None):
        super().__init__()
        # Injected so the tests never touch iTerm2 or this machine's sessions.
        self.adapter = adapter or Adapter()
        self.collector = collector or Collector()
        self.fleet = Fleet(at="")
        self.filter_text = ""   # not `query`: App.query() is Textual's own
        self.detail_open = False
        self.detail_mode = "brief"      # or "procs": what the detail pane shows
        self.status = "collecting..."
        self.started = self.shown = 0
        # the sessions whose wait on you was said, its cache near its end
        # (engine.cache_alerts): id -> when it may be said again, on
        # self.clock. Kept here: a reload makes new engines
        self.cache_warned = {}
        # Compact at limit (engine.compact_due): what the rule keeps between
        # scans, kept here for the same reason; the setting as saved here, and
        # the scan it holds for (keep_compact); and the clock of the cache's
        # hour - the transcript's, so the wall's
        self.compact_seen = None
        self.compact_here = None
        self.wall = time.time
        # the sessions with a try under way; those whose try sent nothing, and
        # when (on self.clock) the next may go
        self.compact_flying, self.compact_held = set(), {}
        self.collecting = threading.Lock()     # one collect at a time: collect()
        self.again = False
        self.painted_width = 0
        self.painted_shape = None
        self.hint_widget = None         # the Codex-only list's hint (place_hint)
        self.selected = ""      # by session id: widgets come and go, this does not
        self.keep_asked = 0     # scans since the highlight was last kept in view
        self.keep_waiting = False   # a keep_in_view retry waits: keep_again
        self.went_to = ""       # the session you went to in NEEDS YOU: going_to
        self.needs_order = []   # NEEDS YOU around it, the rows a search hides too
        self.acting = ""        # the session a window is being opened for
        self.kill_busy = False  # a kill is being read, asked or carried out
        self.clock = awake_clock
        # (the time of the last scan that landed, when on self.clock) - or None
        # before the first: what stale_line reads; stale_shown is its line on screen
        self.fresh = None
        self.opened = None      # when the list opened, on self.clock: on_mount
        self.stale_shown = ""
        self.pulsing = False
        # While a window is being opened nothing on the list moves - you are
        # watching one row blink - so a scan waits here, and so does the row you
        # looked at leaving NEEDS YOU. Both land when the jump does.
        self.held = None
        self.reviewing = {}     # session id -> row, looked at by a jump that landed
        self.jumps = 0          # which jump is the latest: only its answer ends it
        self.seen = {}          # session id -> the turn (ts) you looked at
        # session id -> (ts, note) parked here, or (ts, None) unparked here:
        # until a scan agrees, one that read the parks before is not shown
        self.parks_here = {}
        # the stored names after a save made here, and the number of the newest
        # scan started then - or None: kept over a scan that read the names
        # before the save (keep_names)
        self.names_here = None
        self.usage_lit = None       # the account of the usage line under the mouse
        self.hiding = False         # q is hiding Rex's quick terminal
        self.to_shell = False       # ... and ctrl+q came since
        # the last press of the mouse: where, when, and the screen that the
        # first press at that place was made on (second_press)
        self.press_last = None
        self.loading = False    # the saves are being read for the o menu
        self.note = ""          # an `o` that missed iTerm2's panes: shown until a key
        self.note_at = 0.0      # when it came: time.monotonic, the clock of a key's .time
        # the session index the search finds ended sessions in: read when a
        # search opens, off the UI thread; None until then
        self.ended_index = None
        self.ended_cache = None  # (query, index, fleet) -> the ENDED group they make
        self.index_reading = False  # a read asked for and not back yet
        self.index_asked = 0.0      # when it was asked: time.monotonic
        self.index_reads = 0        # which read is the latest: only it lands
        self.index_out = 0          # reads started and not back: each holds a thread
        self.index_landed = 0       # the newest read that has landed
        # the grep of what was said, on a thread of its own after a pause:
        # (search text, the ids it found) for the latest that came back
        self.content_found = None
        self.content_n = 0          # which grep is the latest: an older one stops
        self.content_out = 0        # greps started and not back: each holds a thread
        self.content_running = None     # the latest grep's number, while it runs
        self.content_dropped = False    # two were out: the latest waits for one back
        self.content_since = 0.0        # when the latest grep started: time.monotonic
        self.content_timer = None   # the pause after the last key
        self.content_waiting = False    # the pause is over, the index not read yet
        self.content_failed = None      # the text the latest grep failed for
        # (grep number, sessions read, of how many): set by the grep's thread
        self.content_progress = None
        self.spinner = None         # repaints the search box's frame while it greps
        # the ended session being reopened, or "" - not `reopening`: that is
        # the worker `o` starts, and an attribute of its name hid it
        self.reopening_sid = ""

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        yield Static("", id="header", markup=False)
        # subscription usage, one line per account read in the last two weeks:
        # dim, the selected row's account bright
        yield Static("", id="usage", markup=False)
        # what agents hold: one dim line, never louder than what needs you
        yield Static("", id="ports", markup=False)
        yield Static("", id="banner", markup=False)
        with Horizontal(id="body"):
            yield VerticalScroll(id="list")
            # the close sits on its own line, docked: it stays at the top while
            # a long detail scrolls under it
            yield VerticalScroll(Horizontal(Static(" ✕ ", id="close", markup=False),
                                            id="closebar"),
                                 Brief("", id="brief", markup=False), id="detail")
        # what was left behind, and Codex's: one collapsed line each
        yield Static("", id="procline", markup=False)
        yield SearchBox(placeholder="search", id="search")
        yield Footer()

    def on_mount(self):
        self.name_the_window()
        self.adapter.keep_in_front()
        self.hide_search()
        self.query_one("#detail").display = False
        self.set_interval(REFRESH_EVERY, self.tick)
        self.set_interval(WATCH_EVERY, self.watch_tick)
        self.set_interval(PULSE_EVERY, self.pulse)
        self.set_interval(0.2, self.check_width)      # no subprocess, just a number
        self.opened = self.clock()
        self.collect()

    def name_the_window(self, write=None):
        """Tell the terminal what this window is, in OSC 0.

        Textual's own title never leaves the process. A window in a list of
        windows needs a name a person recognises.
        """
        write = write or self._to_terminal
        write(f"\x1b]0;{WINDOW_NAME}\x07")

    @staticmethod
    def _to_terminal(text):
        try:
            sys.__stdout__.write(text)
            sys.__stdout__.flush()
        except Exception:
            pass          # a title is never worth taking the screen down for

    # ------------------------------------------------------------- collecting

    # its own group: `exclusive` cancels every worker in the group, and in the
    # default one that included a kill worker asking for the list after it
    @work(exclusive=True, thread=True, group="collect")
    def collect(self):
        """Off the UI thread: `claude agents` can take 30s, and a list that
        freezes at the moment you reach for it is the problem this tool is about.

        Only one runs at a time (self.collecting). 2026-09-29: collections stuck
        on a slow iTerm2 piled up, a new one every tick, each asking it again. A
        look asked for while one runs sets `again`; the running one goes round
        once more, so nothing asked for is lost. The numbers show() compares are
        kept as a guard: they no longer race.
        """
        self.again = True           # set first: a runner finishing now sees it
        while self.again:
            if not self.collecting.acquire(blocking=False):
                return
            try:
                self.again = False
                # numbered on the UI thread, where show() reads them
                mine = self.call_from_thread(self.next_seq)
                try:
                    fleet = self.collector.fleet()
                except Exception:
                    continue    # a read that fails leaves the last list up
                fleet.seq = mine
                self.call_from_thread(self.show, fleet)
            finally:
                self.collecting.release()

    def next_seq(self):
        self.started += 1
        return self.started

    def tick(self):
        if not self.collector.due():
            return
        self.collect()

    def watch_tick(self):
        """The cheap question, always.

        This used to be gated on the terminal reporting focus. Focus reporting
        is a MESSAGE: when the "you have it back" message never arrived, the
        list sat on the sixty-second cadence while it was being watched -
        reported as a header going 12:07, 12:09:16, 12:10:16.

        There is nothing here worth gating. The check is 0.5ms, and a live
        fleet of fifteen changed four times a minute, so acting on every change
        costs about 4% of a core.
        """
        self.sniff()
        self.check_stale()

    @work(exclusive=True, thread=True, group="sniff")
    def sniff(self):
        """Off the UI thread like every other call out of this process.

        It only stats files - 0.3ms, no program started - and only then does
        the expensive thing, and only if the answer moved.
        """
        if self.collector.changed():
            self.call_from_thread(self.look_again)

    def wake(self):
        """Bring the next look forward. Any deliberate action means the list in
        front of you should be current, not up to a cadence old."""
        if self.collector.due():
            self.collect()

    def show(self, fleet):
        seq = getattr(fleet, "seq", 0)
        if seq and seq < self.shown:
            return                      # a slower collection, finishing late
        self.shown = max(self.shown, seq)
        if fleet.at:
            self.fresh = (fleet.at, self.clock())     # held or shown: it is a look
        if self.acting:
            self.held = fleet           # shown when the jump is done: landed()
            return
        self.fleet = self.keep_seen(fleet)
        self.status = ""
        self.rebuild()

    def keep_seen(self, fleet):
        """A scan that read the marks before you looked, arriving after: the
        turn you saw stays seen. Every fleet that reaches the screen comes
        through here - the held one included."""
        fleet = self.keep_names(fleet)
        self.keep_compact(fleet)
        for row in fleet.rows:
            self.keep_park(row)
            if row.get("attention") == "review" and row.get("ts") \
                    and self.seen.get(row.get("sessionId")) == row.get("ts"):
                row["attention"] = "stopped"
        self.warn_caches(fleet.rows)
        self.compact_sessions(fleet)
        return fleet

    def keep_compact(self, fleet):
        """Compact at limit as set here, on a scan that read accounts.json
        before the save: turned off, a scan already under way must not type."""
        if self.compact_here:
            on, upto = self.compact_here
            if 0 < getattr(fleet, "seq", 0) <= upto:
                fleet.compact = on

    def compact_sessions(self, fleet):
        """Near its account's limit, /compact into a large session at its
        prompt (engine.compact_due) - typed only into iTerm2's panes."""
        now = self.clock()
        self.compact_held = {sid: until for sid, until in self.compact_held.items() if until > now}
        try:
            due, self.compact_seen = engine.compact_due(
                fleet.rows, fleet.usage, fleet.compact, self.compact_seen, now=self.wall(),
                flying=self.compact_flying | set(self.compact_held))
            due = [(row, why, engine.said_name(row)) for row, why in due]
            iterm2 = engine.terms.ITERM2
            due = [(row, why, name, engine.terms.app_of(row) is iterm2) for row, why, name in due]
        except Exception:
            return                  # a compaction is never worth the list
        for row, why, name, typed_into in due:
            if typed_into:
                self.compact_flying.add(row.get("sessionId"))
                self.send_compact(row, why, name)
            else:
                # after show() is done: it clears the status line it said this in
                self.call_later(self.said,
                                f"did not compact {name}: only a session in iTerm2 is typed into")

    @work(thread=True, group="compact")
    def send_compact(self, row, why, name):
        """Off the UI thread: two asks of iTerm2."""
        try:
            # asked again before the typing: turned off since, nothing is typed
            said = self.adapter.compact(row, go=lambda: self.fleet.compact is True)
        except Exception as ex:
            said = type(ex).__name__
        self.call_from_thread(self.compacted, row, why, name, said)

    def compacted(self, row, why, name, said):
        said, sid = str(said), row.get("sessionId")
        self.compact_flying.discard(sid)
        try:
            unsent = engine.terms.NOT_SENT
            if said.startswith(unsent):
                # nothing was typed: tried again once the gate's pause is over
                said = said[len(unsent):]
                self.compact_seen = engine.compact_unsent(self.compact_seen, sid)
                self.compact_held[sid] = self.clock() + COMPACT_RETRY
        except Exception:
            pass                # an engine of before: the next try is the one before the expiry
        size = str(row.get("cache") or "").partition(" ")[0]
        self.said({"typed": f"compacting {name} ({size}): {why}",
                   "draft": f"did not compact {name}: its prompt is not empty",
                   "changed": f"did not compact {name}: its screen changed",
                   "gone": f"did not compact {name}: its pane is gone",
                   "no prompt": f"did not compact {name}: no prompt on its screen",
                   "off": f"did not compact {name}: compact at limit was turned off"}.get(
                       said, f"could not compact {name}: {said}"))

    def set_compact(self, on):
        """Compact at limit on or off, from the accounts list: saved
        (ccwho.set_compact_at_limit), and what the list does from now on - also
        on a scan already under way (keep_compact). Answers the setting after it."""
        import ccwho as runner
        try:
            done = runner.set_compact_at_limit(on)
        except Exception as ex:          # a click must never end the list
            done = {"result": "failed", "why": type(ex).__name__}
        if done.get("result") in ("set", "same"):
            now = done.get("on") is True
            self.compact_here = (now, self.started)
            self.fleet.compact = now
            self.said(f"compact at limit: {'on' if now else 'off'}")
        else:
            self.said(f"compact at limit: {done.get('why') or 'not saved'}")
        return self.fleet.compact

    def warn_caches(self, rows):
        """A question that waits while its large cache runs out: said outside
        the list, one time for each wait (engine.cache_alerts)."""
        try:
            alerts, self.cache_warned = engine.cache_alerts(rows, self.cache_warned,
                                                            now=self.clock())
        except Exception:
            return                  # a warning is never worth the list
        for sid, text in alerts:
            self.send_alert(sid, text)

    @work(thread=True, group="alert")
    def send_alert(self, sid, text):
        """Off the UI thread: osascript is another program."""
        try:
            trouble = self.adapter.alert(text, write=self.to_screen)
        except Exception as ex:
            trouble = type(ex).__name__
        if trouble:
            self.call_from_thread(self.alert_failed, sid, trouble)

    def alert_failed(self, sid, trouble):
        """Said, and sent again in a minute: one osascript that did not answer
        is not the whole wait. Not sooner: one that always fails would run on
        every scan."""
        self.cache_warned[sid] = self.clock() + ALERT_RETRY
        self.said(f"could not send the cache warning: {trouble}")

    def to_screen(self, text):
        """Raw text for the terminal, from a worker thread: in the queue
        Textual writes its frames from, as its own bell and clipboard do -
        between two frames, never inside one."""
        self.call_from_thread(self._driven, text)

    def _driven(self, text):
        if self._driver is not None:
            self._driver.write(text)

    def keep_names(self, fleet):
        """A name saved here, on a scan that read the stored names before the
        save: shown as saved - the usage line said the hash again until the
        next scan. Scans are numbered when they start (next_seq): one numbered
        after the save read the file with the name in it, and is shown as it
        is - the file is the truth. Answers the fleet to show."""
        if self.names_here:
            labels, upto = self.names_here
            if 0 < getattr(fleet, "seq", 0) <= upto:
                try:
                    return fleet.with_usage(
                        engine.ccwho_usage.with_labels(fleet.usage, labels))
                except Exception:       # a usage problem never costs the list
                    pass
        return fleet

    def keep_park(self, row):
        """A park or unpark made here, on a row a scan read before it: shown as
        made. A new turn ends it, and a scan that shows it the same way is the
        parks on disk saying so: from then on they are the truth."""
        sid = row.get("sessionId")
        if sid in self.parks_here and not self.apply_park(row, *self.parks_here[sid]):
            del self.parks_here[sid]

    @staticmethod
    def apply_park(row, ts, note):
        """The row parked with `note`, or unparked (None) - when it is still on
        turn `ts` and shown the other way. True when it changed the row."""
        if row.get("ts") != ts or (row.get("attention") == "parked") == (note is not None):
            return False
        if note is None:
            row["attention"] = row.get("park_was")
            row["park_note"] = row["park_was"] = ""
        else:
            row["park_was"], row["park_note"] = row.get("attention", ""), note
            row["attention"] = "parked"
        return True

    # ---------------------------------------------------------------- painting

    def list_width(self):
        return self.size.width - (int(self.size.width * 0.38) if self.detail_open
                                  and self.size.width >= engine.UI_WIDE else 0)

    @staticmethod
    def shape_of(groups, width):
        """Which rows are on screen, in which order, under which headings.

        Everything else - a new recap, a changed age - is text inside a row that
        is already there. Tearing the list down for THAT is what made the window
        flicker three times a second all day.
        """
        return (width, tuple((g["heading"],
                              tuple(r.get("sessionId") for r in g["rows"]))
                             for g in groups))

    @staticmethod
    def heading(group):
        """A group's heading: amber when it needs you, green when it does not.

        An engine older than the screen (it is read from disk on each refresh)
        does not say: its headings are drawn as they were, all amber.
        """
        return Static(group["heading"], markup=False,
                      classes="heading" if group.get("needs_you", True)
                      else "heading calm")

    def hide_search(self):
        """Out of sight AND out of the focus chain.

        display=False is not enough: with no rows to focus, focus fell into the
        box anyway and every key went into a filter nobody could see.
        """
        box = self.part("#search")
        if box is None:
            return
        box.display = False
        box.can_focus = False
        if self.focused is box:
            # it kept focus after being hidden, and every key went into it
            self.set_focus(None)

    def show_search(self):
        box = self.part("#search")
        if box is None:
            return
        box.display = True
        box.can_focus = True
        return box

    def part(self, selector):
        """A widget, or None when the screen is going away.

        On the way out the widgets go before the timers stop, and a paint into
        one that has gone raises out of a callback nobody is waiting on. Asking
        for what this paint actually touches is the check; asking about some
        OTHER widget is how a teardown crash came back on #header after #list
        was already covered.
        """
        try:
            return self.query_one(selector)
        except Exception:
            return None

    def groups(self):
        """What the list shows: the running sessions the search finds - by
        their rows, and by what the index says they were about, as `ccwho ls`
        finds them - and, while you search, the ended ones under ENDED, then
        under MORE RESULTS those only the grep of what was said found."""
        running, ended, said = self.index_found()
        return self.fleet.groups(self.filter_text, also=running) + ended + said

    def index_found(self):
        """(the running rows the index finds, the ENDED group, the MORE RESULTS group),
        from the index as read when the search opened and the grep's answer for
        this text. Asked for on every paint and every move: made once per search
        text, index, scan and answer - a scan brings new ages, and which
        sessions run."""
        if not self.filter_text or not self.ended_index:
            return [], [], []
        if not (self.fleet.source_ok and self.fleet.at):
            # not read yet, or not readable: a session that runs would show as
            # ended - nothing says it does not run
            return [], [], []
        said = (self.content_found[1] if self.content_found
                and self.content_found[0] == self.filter_text else NOTHING_SAID)
        key = (self.filter_text, self.ended_index, self.fleet, said)
        got = self.ended_cache
        if (got and got[0][0] == key[0] and got[0][1] is key[1] and got[0][2] is key[2]
                and got[0][3] is key[3]):
            return got[1][:2] + (self.as_running_now(got[1][2]),)
        now = engine.now_iso()
        try:
            found = (engine.ui_found_running(self.ended_index, self.filter_text,
                                             self.fleet.rows),
                     engine.ui_ended_groups(self.ended_index, self.filter_text,
                                            self.fleet.rows, now))
        except Exception:               # an odd index never costs the running ones
            found = ([], [])
        try:
            # its own: an odd answer never costs ENDED or the running ones (review-plan1 F3)
            said_groups = engine.ui_said_group(self.ended_index, self.filter_text,
                                               self.fleet.rows, said, now)
        except Exception:
            said_groups = []
        found = found + (said_groups,)
        self.ended_cache = (key, found)
        return found[:2] + (self.as_running_now(found[2]),)

    def as_running_now(self, groups):
        """The MORE RESULTS group with each running row as it is NOW: its row is a
        copy of the live row, and a row changed in place - you went to it, and it
        left review - must not wait for the next scan to say so (review-plan1 F13)."""
        live = {r.get("sessionId"): r for r in self.fleet.rows}
        out = []
        for g in groups:
            rows = [dict(live[r.get("sessionId")], **({"said": r["said"]} if r.get("said") else {}))
                    if r.get("attention") != "ended" and r.get("sessionId") in live else r
                    for r in g["rows"]]
            out.append(dict(g, rows=rows))
        return out

    def read_index(self, n=0):
        """The session index, brought up to date: 0.03 s warm - and the first
        build ever reads every transcript, ~11 s. Never on the UI thread, and
        never the reason the list goes down: unread, the search finds the
        running sessions only.

        On a daemon thread of its own, not a worker: workers run in the pool
        `q` and restart wait for - a cold build held the exit 11 s, and a read
        that never comes back held it for good (review 6). Nor was a worker
        sure to run: one dropped before its thread started never came back."""
        threading.Thread(target=self._read_index, args=(n,), daemon=True,
                         name="ccwho-index").start()

    def _read_index(self, n):
        try:
            idx = self.collector.index()
        except Exception:
            idx = None
        try:
            self.call_from_thread(self.index_read, idx, n)
        except Exception:
            pass                # the list has gone: there is no one to tell

    def reading(self):
        """Is a read of the index under way - one asked for within its patience?"""
        return self.index_reading and time.monotonic() - self.index_asked <= INDEX_PATIENCE

    def index_read(self, idx, n=0):
        """The read is back: the ENDED group it finds, or - unread - the one
        from the last read, if any. Never an older read than one that has
        landed: it would put an older index back (review 3). An older one back
        while nothing newer has landed is the best there is (review 6) - and
        only the latest says the reading is over."""
        self.index_out -= 1
        if n == self.index_reads:
            self.index_reading = False
        if idx is not None and n > self.index_landed:
            self.ended_index, self.index_landed = idx, n
        if self.filter_text:
            self.rebuild()
        if self.content_waiting and self.ended_index is not None:
            self.grep_now()         # the pause ended while the index was read

    # ------------------------------------------------------------- the grep

    def grep_soon(self):
        """The search text changed: an older grep stops, and a new one starts
        once you have not typed for CONTENT_PAUSE - not on every key."""
        self.content_n += 1
        self.content_waiting = self.content_dropped = False
        # an earlier grep's failure is not the next one's: that one may hang (review2 R2-3)
        self.content_failed = None
        if self.content_timer is not None:
            self.content_timer.stop()
            self.content_timer = None
        if self.filter_text:
            self.content_timer = self.set_timer(CONTENT_PAUSE, self.grep_now)

    def grep_now(self):
        """Grep what every session the index knows said, for the search text -
        on a daemon thread of its own (q and restart do not wait for it), two
        out at most (one that hangs holds its thread)."""
        self.content_timer = None
        self.content_waiting = False
        if not self.filter_text:
            return
        if self.ended_index is None:
            # it starts when an index lands (index_read) - from this read or a
            # later one; the list says what it knows meanwhile
            self.content_waiting = True
            self.rebuild()
            return
        if self.content_out >= 2:
            # one that hangs holds its thread: this one starts when one is back
            self.content_dropped = True
            self.rebuild()              # an empty search says it searches
            return
        self.content_dropped = False
        n, query, entries = self.content_n, self.filter_text, self.ended_index
        self.content_out += 1
        self.content_running, self.content_since = n, time.monotonic()
        self.set_timer(CONTENT_PATIENCE + 0.05, self.rebuild)   # it may hang: say so then
        self.rebuild()                  # the header, and an empty search, say it searches
        threading.Thread(target=self._grep, args=(n, query, entries), daemon=True,
                         name="ccwho-grep").start()

    def _grep(self, n, query, entries):
        def told(done, of):         # on this thread: the spinner reads it
            self.content_progress = (n, done, of)
        try:
            ids = self.collector.grep(entries, query, lambda: n != self.content_n,
                                      progress=told)
        except Exception:
            ids = None              # the search still finds by names
        try:
            self.call_from_thread(self.grep_back, n, query, ids)
        except Exception:
            pass                    # the list has gone: there is no one to tell

    def grepping(self):
        """Is the grep for the search text under way - or waiting for one of
        two that are out to come back?"""
        return (bool(self.filter_text)
                and (self.content_running == self.content_n or self.content_dropped)
                and time.monotonic() - self.content_since <= CONTENT_PATIENCE)

    def grep_back(self, n, query, ids):
        """A grep is back: the sessions it found join the search - the latest
        one's, for the text it was asked; an older one's are dropped."""
        self.content_out -= 1
        if self.content_running == n:
            self.content_running = None
        if n == self.content_n and query == self.filter_text:
            if ids is None:
                self.content_failed = query
            else:
                self.content_found = (query, dict(ids))    # {id: Said}
        if self.filter_text:
            self.rebuild()
        else:
            self.paint_header(self.groups())
        if self.content_dropped and self.filter_text:
            self.grep_now()             # the one that waited for a thread

    def rebuild(self):
        listing = self.part("#list")
        if listing is None or self.part("#header") is None:
            return
        width = self.list_width()
        groups = self.groups()
        self.stay_in_needs_you(groups)
        hint = self.codex_only_hint(groups)
        # an empty search is its words: what you typed, and whether the ended
        # sessions are still being read - a new word is a new list. Not an
        # empty fleet's: those read the newest save
        shape = (self.shape_of(groups, width) if groups or not self.filter_text
                 else (width, self.empty_text()))
        if shape == self.painted_shape and listing.children:
            self.repaint_rows(groups, width)
            self.place_hint(listing, hint)
            self.paint_header(groups)
            self.repaint_detail()
            return
        self.ask_to_keep()                  # before the rows move
        if self.reordered(listing, groups, width):
            self.painted_shape = shape
            self.paint_header(groups)
            self.repaint_detail()
            # after the paint that lays the rows out where they now are
            self.call_after_refresh(self.keep_in_view)
            return
        self.painted_shape = shape
        keep = self.selected_id()
        # One paint: mounting row by row shows the list half built, which is the
        # flicker you see on a window that refreshes all day. And one paint
        # AFTER the mount: see paint_when_mounted.
        with self.batch_update():
            listing.remove_children()
            fresh = []
            for group in groups:
                fresh.append(self.heading(group))
                fresh.extend(Row(row, width) for row in group["rows"])
            # the hint is the list's own widget: one being removed with the
            # rest is not it (Textual keeps it among the children until it goes)
            self.hint_widget = (Static(hint, markup=False, classes="claude-hint")
                                if hint and fresh else None)
            if not fresh:
                fresh.append(Static(self.empty_text(), markup=False))
            elif self.hint_widget is not None:
                fresh.append(self.hint_widget)
            mounted = listing.mount_all(fresh)
            self.paint_header(groups)
            # Mounting is asynchronous: focusing a widget in the same breath as
            # mounting it silently does nothing, and the cursor lands nowhere.
            # The highlight goes back once the rows are there, before the paint
            self.paint_when_mounted(mounted, lambda: self.built(keep))

    def built(self, keep):
        """The rebuilt rows are mounted: the highlight where it was, and an open
        detail says what is under it. In view, if it was: once the paint has
        laid the rows out (focus scrolls only to a row that has a place)."""
        self.restore_selection(keep)
        if self.detail_open:
            self.paint_detail()
        self.call_after_refresh(self.keep_in_view)

    def highlighted_widget(self):
        return next((w for w in self.rows_on_screen()
                     if w.display and w.row.get("sessionId") == self.selected), None)

    def highlight_in_view(self):
        """Is the whole row you are on inside the list's window?"""
        listing, widget = self.part("#list"), self.highlighted_widget()
        try:
            return bool(listing is not None and widget is not None
                        and listing.can_view_entire(widget))
        except Exception:           # not laid out yet: not seen
            return False

    def ask_to_keep(self):
        """Before a scan moves the rows: was the row you are on in view? Read
        off the screen only when it has settled. While a scroll back is still
        to come (keep_asked), the rows on screen are not where they will be -
        two scans closer together than a mount read "not in view" off rows
        with no place yet (review 2) - and the answer is the one already given.
        """
        if self.keep_asked or self.highlight_in_view():
            self.keep_asked += 1

    def list_settled(self):
        """Are the rows where the screen will draw them, so that a scroll can
        be worked out from their places? Textual runs a call queued for after
        the next refresh on the screen on top, and at once when that one has
        nothing to paint - not after the list's layout. So not while:
          - a batch_update holds the screen (review 2) - Textual's own count,
            pinned by textual<9;
          - a box is on top of the list (review 3): its screen is not the
            one the call runs after, and the scroll waits for the box to
            close - the wheel cannot move the list under a box;
          - the row you are on still mounts, past MOUNT_PATIENCE (review 3);
          - it is mounted and has no place yet: a scroll to it goes nowhere, and
            it stayed out of view (2026-12-29). A list that is not shown (the
            detail alone, in a narrow window) gives no row a place: no wait.
        """
        if getattr(self, "_batch_count", 0):
            return False
        listing, widget = self.part("#list"), self.highlighted_widget()
        if listing is None or listing.screen is not self.screen:
            return False
        return widget is None or widget.is_mounted and bool(widget.virtual_region.size or not listing.display)

    def keep_again(self):
        """The one retry that waits: each scan under a box asks again, and a
        chain of retries each was 5 chains after 5 scans."""
        self.keep_waiting = False
        self.call_after_refresh(self.keep_in_view)

    def keep_in_view(self):
        """Sessions that came in or moved above the row you are on pushed it
        below the window, and it stayed there: Enter went to a row you could
        not see (review 1, 2026-11-12). The list scrolls the least that shows
        it again - only when it was in view before the scan (ask_to_keep): a
        list you scrolled away from with the wheel stays where you put it.

        Called after a paint: before one, the rows' places are the old ones.
        So the row can be drawn out of view for a frame, then scrolled back -
        where without this it stayed out of view.
        """
        if not self.keep_asked or self.keep_waiting:
            return              # nothing asked, or one try already waits
        if not self.list_settled():
            self.keep_waiting = True
            self.set_timer(KEEP_RETRY, self.keep_again)
            return
        listing, widget = self.part("#list"), self.highlighted_widget()
        if listing is not None and widget is not None:
            listing.scroll_to_widget(widget, animate=False, immediate=True)
        self.call_after_refresh(self.kept, self.keep_asked)

    def kept(self, asked):
        """The scroll back is laid out: the screen can be read again - unless
        a scan has asked since."""
        if self.keep_asked == asked:
            self.keep_asked = 0

    def paint_when_mounted(self, mounted, then):
        """Hold the screen until `mounted` - what a mount gave back - is done;
        then call `then`, and paint once.

        Textual draws a new widget only when its own task has mounted it, which
        is after the batch_update around the mount has ended. Until then its
        space is painted empty: for a rebuilt list, one frame of the header over
        no rows. That was the flash each time a session started or ended, and
        on each search key (2026-11-12). Called inside that batch_update, so no
        frame gets between the two holds.

        Never longer than MOUNT_PATIENCE: a mount that does not finish costs
        that one frame, never a list that stops painting.
        """
        hold = self.batch_update()
        hold.__enter__()

        async def release():
            try:
                try:
                    async with asyncio.timeout(MOUNT_PATIENCE):
                        await mounted
                except Exception:
                    pass            # late, or it failed: paint what there is
                then()              # not on a cancel: the list is closing
            finally:
                hold.__exit__(None, None, None)

        self.run_worker(release(), group="paint")

    def going_to(self, row):
        """Enter or a click on a session in NEEDS YOU on screen: when it stops
        needing you, the highlight stays in NEEDS YOU (stay_in_needs_you). One
        you go to under PARKED, STOPPED or a search's MORE RESULTS is a row like any
        other."""
        sid = row.get("sessionId", "")
        heading = engine.UI_GROUPS[0][0]
        shown = any(r.get("sessionId") == sid for g in self.groups()
                    if g["heading"] == heading for r in g["rows"])
        self.went_to, self.needs_order = (sid, self.needs_ids()) if shown else ("", [])

    def needs_ids(self):
        """NEEDS YOU in its order, the rows a search hides too."""
        heading = engine.UI_GROUPS[0][0]
        return [r.get("sessionId") for g in self.fleet.groups("") if g["heading"] == heading
                for r in g["rows"]]

    def stay_in_needs_you(self, groups):
        """The session you went to has stopped needing you - it had finished
        and you looked, you answered it, or it ended: the highlight stays in
        NEEDS YOU, on the session that was under it (above it, when it was the
        last), so Enter goes on to the next one (owner, 2026-10-08) - one you
        can see: a search hides some. Once, and only while the highlight is on
        it (mark_selected): a row you moved to takes the highlight along, so
        Enter goes where you look."""
        sid = self.went_to
        if not sid:
            return
        now = self.needs_ids()
        if sid in now:
            self.needs_order = now      # the rows around it now
            return
        self.went_to = ""
        heading = engine.UI_GROUPS[0][0]
        seen = {r.get("sessionId") for g in groups if g["heading"] == heading for r in g["rows"]}
        at = self.needs_order.index(sid)
        below = (next((n for n in self.needs_order[at + 1:] if n in seen), "")
                 or next((n for n in reversed(self.needs_order[:at]) if n in seen), ""))
        if below:
            self.selected = below
            detail = self.part("#detail")
            if detail is not None:
                detail.scroll_home(animate=False)   # another session's brief starts at its top
            # rows that only move keep their focus: the one left on this row
            # would take the highlight back with it
            self.call_after_refresh(self.restore_selection)

    def reordered(self, listing, groups, width):
        """Move the rows that are already there, when that is all it takes.

        Rows sort newest-first inside their group, so every session that writes
        jumps up, and a session that finishes changes group - measured at nine
        times a minute on a live fleet. Tearing the list down for that is the
        flashing that came back. The ROWS have not changed; where they sit has.

        False when a session has arrived or left, or runs twice, which is a real build.
        """
        rows = list(self.query(Row))
        on_screen = {w.row.get("sessionId"): w for w in rows}
        want_ids = [r.get("sessionId") for g in groups for r in g["rows"]]
        # one that runs twice is two rows with one id: which is which, a build says
        if not rows or set(want_ids) != set(on_screen) or not len(want_ids) == len(on_screen) == len(rows):
            return False
        # the Codex-only hint is no heading: it stays, last - the rows move
        # before it, and a move never changes whether it is wanted (the rows'
        # kinds and the search do: a build, or the same shape's place_hint)
        spare = {str(getattr(w, "content", "")): w for w in listing.children
                 if not isinstance(w, Row) and not w.has_class("claude-hint")}
        with self.batch_update():
            wanted = []
            for group in groups:
                head = spare.pop(group["heading"], None)
                if head is None:
                    # a group that was empty a moment ago: the heading is a
                    # one-line Static, the rows are what must not be remade
                    head = self.heading(group)
                    listing.mount(head)
                wanted.append(head)
                wanted += [on_screen[r.get("sessionId")] for r in group["rows"]]
            for leftover in spare.values():
                leftover.remove()
            for index, want in enumerate(wanted):
                if index >= len(listing.children) or \
                        list(listing.children)[index] is not want:
                    listing.move_child(want, before=index)
            self.repaint_rows(groups, width)
        return True

    def repaint_rows(self, groups, width):
        """Same rows, newer words: write them into the widgets that are there."""
        fresh = {r.get("sessionId"): r for g in groups for r in g["rows"]}
        for widget in self.query(Row):
            row = fresh.get(widget.row.get("sessionId"))
            if row is None:
                continue
            # Compare the WORDS, not the dict: a collection re-reads every
            # field, and most of them - a pid, a timestamp, a byte offset -
            # never reach the screen. Comparing dicts rewrote every row three
            # times a second for nothing.
            widget.row = row
            if widget.words(width) != widget.painted or width != widget.width:
                widget.refresh_text(width)
        self.mark_selected()
        self.mark_acting()

    def codex_only_hint(self, groups):
        """The empty list's words, under a list of Codex threads only: no Claude
        session runs, and `o` reopens a save - after a reboot with only the
        Codex app open, the one pointer you need (item 2, 2026-10-01)."""
        rows = [r for g in groups for r in g["rows"]]
        if self.filter_text or not rows or any(r.get("kind") != "codex" for r in rows):
            return ""
        return self.empty_text()

    def place_hint(self, listing, hint):
        """The Codex-only list's hint: one, last - or none. The list's own
        widget (hint_widget), never one found among the children: a hint being
        removed is still there until it goes, and was taken for this one."""
        have = self.hint_widget
        if not hint:
            if have is not None:
                have.remove()
                self.hint_widget = None
            return
        if have is None:
            self.hint_widget = Static(hint, markup=False, classes="claude-hint")
            listing.mount(self.hint_widget)
            return
        have.update(hint)
        if list(listing.children)[-1] is not have:
            listing.move_child(have, after=list(listing.children)[-1])

    def empty_text(self):
        if self.filter_text and not (self.fleet.source_ok and self.fleet.at):
            # the ended sessions wait for it (index_found): "no session matches"
            # would be wrong about the one you are looking for - and so would
            # "no running session matches", while the index reads
            return (f"  {self.filter_text!r}: the running sessions are not read yet"
                    f" - until they are, no ended one shows")
        if self.filter_text and self.reading():
            # the first read of the index takes ~11 s: "no session matches" is
            # not known yet about the ended ones - nor about what was said: the
            # grep reads the transcripts the index names
            return (f"  no running session matches {self.filter_text!r}"
                    f" - reading the ended sessions...")
        if self.filter_text and (self.grepping() or self.content_timer is not None):
            # nor while the grep waits for you to stop typing: "no session
            # matches" is not known yet about what was said
            return (f"  nothing matches {self.filter_text!r} by name yet"
                    f" - searching the conversations...")
        if self.filter_text:
            return f"  no session matches {self.filter_text!r} - esc to clear"
        if not self.fleet.source_ok:
            return "  cannot read the session list - run `ccwho doctor`"
        saved = self.collector.saved_count()
        if saved:
            return (f"  No Claude Code sessions running."
                    f"   o = choose a save to reopen (the newest holds {saved})")
        return "  No Claude Code sessions running, and nothing saved to reopen."

    def paint_header(self, groups):
        header = self.part("#header")
        if header is None:
            return
        # the ended sessions are not counted with the ones that run: "1 ended"
        # among them reads as a running session that ended. The search says them
        ended = sum(g.get("total", len(g["rows"])) for g in groups if g.get("ended"))
        said = sum(g.get("total", len(g["rows"])) for g in groups if g.get("said"))
        groups = [g for g in groups if not (g.get("ended") or g.get("said"))]
        # each group counted, a Codex thread in its state's: not the whole too
        # ("14 sessions + 1 codex" was one more number to read), nor the time
        # of the scan - the list says that only once it is old (stale_line)
        counts = " · ".join(f"{len(g['rows'])} {g['heading'].split()[0].lower()}"
                            for g in groups)
        # A list hiding most of itself has to SAY so, where you are already
        # looking. The box at the bottom is easy to forget, and a filtered list
        # you have forgotten about looks like a broken one.
        shown = sum(len(g["rows"]) for g in groups)
        searching = (f"search {self.filter_text!r}: {shown} of {len(self.fleet.rows)}"
                     + (f" + {ended} ended" if ended else "")
                     + (f" + {said} more" if said else "")
                     + (" · searching the conversations..." if self.grepping() else "")
                     + " · esc to clear"
                     if self.filter_text else "")
        header.update("   ".join(part for part in (counts, searching, self.status) if part))
        self.paint_frame()
        self.paint_banner()
        self.paint_procs_lines()
        self.paint_usage()

    def grep_pending(self):
        """Is the grep for the search text still to come back: in the pause
        after the last key, waiting for the index it greps, or under way?"""
        return bool(self.filter_text) and (self.content_timer is not None or self.grepping()
                                           or (self.content_waiting and self.reading()))

    def search_frame(self):
        """What the search box's frame says of the grep of what was said: that
        it is still to come back - a spinner that turns, and how many sessions
        it has read - then what it found (how many sessions under MORE RESULTS,
        as the header counts them), or that there is no answer: without
        it, nothing told a search that goes on from one that is done
        (2026-10-18).

        In forms, the one to show first: the frame shows the first that fits,
        so a narrow box cuts no number and keeps the spinner (review1 F3)."""
        if not self.filter_text:
            return [""]
        if self.grep_pending():
            told = self.content_progress
            count = (f" {told[1]} of {told[2]}"
                     if told and told[0] == self.content_n and told[2] else "")
            turn = SPINNER[int(time.monotonic() / SPIN) % len(SPINNER)]
            return [f"searching the conversations {turn}{count}", f"searching {turn}{count}",
                    f"searching {turn}", turn]
        if self.content_found and self.content_found[0] == self.filter_text:
            if not (self.fleet.source_ok and self.fleet.at):
                # what it found shows once the running sessions are read (review1 F2)
                return ["✓ searched the conversations", "✓"]
            more = sum(g.get("total", len(g["rows"])) for g in self.index_found()[2])
            found = f"{more} more" if more else "nothing more"
            return [f"✓ searched the conversations: {found}", f"✓ {found}", "✓"]
        if self.content_failed == self.filter_text or self.content_waiting:
            # nor read the index it greps
            return ["could not search the conversations", "could not search", "search failed"]
        if self.content_running == self.content_n or self.content_dropped:
            return [f"the conversations did not answer in {CONTENT_PATIENCE:g}s", "no answer"]
        return [""]

    def paint_frame(self):
        """The search box's frame, and its spinner: a timer while the grep is
        still to come back, and none after - it would paint nothing new."""
        box = self.part("#search")
        if box is None:
            return
        pending = self.grep_pending()
        forms = self.search_frame()
        # the frame holds as many cells as the box's text: one more is cut, with …
        text = next((t for t in forms if len(t) <= box.size.width), forms[-1])
        if box.border_subtitle != text:
            box.border_subtitle = text
        if pending and self.spinner is None:
            self.spinner = self.set_interval(SPIN, self.paint_frame)
        elif not pending and self.spinner is not None:
            self.spinner.stop()
            self.spinner = None

    def stale_line(self):
        """"not updated since 14:02 (3 min)" once no scan has landed for
        STALE_AFTER - "no scan has read the fleet yet (2 min)" when none has since
        the list opened - else "". A list that has stopped and a fleet where nothing
        happens look the same: the header showed the time of every scan for
        that (2026-09-21), a clock read all day for the one moment it mattered.
        A scan that could not read the fleet lands with no time: no update."""
        since = self.fresh[1] if self.fresh else self.opened
        if since is None:
            return ""
        old = self.clock() - since
        if old < STALE_AFTER:
            return ""
        if self.fresh is None:
            return f"no scan has read the fleet yet ({int(old // 60)} min)"
        return f"not updated since {self.fresh[0][:5]} ({int(old // 60)} min)"

    def paint_banner(self):
        """The amber lines under the header: what went wrong, how old the list
        is, and what stops a hotkey or a check. Hidden when there are none."""
        banner = self.part("#banner")
        if banner is None:
            return
        # while a row blinks the line stays as it is: it coming or going moved
        # every row under it, and nothing on the list moves until the jump lands
        if not self.acting:
            self.stale_shown = self.stale_line()
        doctor = f"⚠ {self.fleet.doctor}" if self.fleet.doctor else ""
        trouble = "\n".join(line for line in (self.fleet.error, self.stale_shown,
                                              self.fleet.secure, doctor, self.note) if line)
        banner.update(trouble)
        banner.display = bool(trouble)

    def check_stale(self):
        """On the one-second timer: no scan is what the line is about, so no
        scan can be what paints it. Painted only when its text changes."""
        # not while a row blinks: paint_banner keeps the line as it is then,
        # and this would only write it again every second
        if not self.acting and self.stale_line() != self.stale_shown:
            self.paint_banner()

    def paint_usage(self):
        """From the snapshot in hand: moving the cursor reads no file."""
        box = self.part("#usage")
        if box is None:
            return
        snap = self.fleet.usage
        if snap is None:
            # nothing to show: leave a hidden box alone - every mark_selected
            # comes here, and a display write asks for a layout pass
            if box.display:
                box.display = False
            return
        selected = None
        try:
            row = self.selected_row()
            selected = (snap.get("sessions", {}).get(row.get("sessionId"))
                        if row and isinstance(snap, dict) else None)
            # each piece of an account's entry carries the account: a click
            # and the mouse read it from the event (clicked_usage)
            lines = engine.ccwho_usage.usage_marked(snap, max(10, self.size.width - 2),
                                                    selected=selected, hint=True)
        except Exception:               # a usage problem never costs the list
            lines = [[("usage  unknown", "dim", None)]]
        # the cursor moves far more often than anything here changes: the same
        # snapshot, account, width and account under the mouse is the same
        # line, so the box is left alone
        painted = (snap, selected, self.size.width, self.usage_lit)
        last = getattr(self, "usage_painted", None)
        if last and last[0] is painted[0] and last[1:] == painted[1:]:
            return
        self.usage_painted = painted
        text = Text(no_wrap=True, overflow="crop")
        for i, line in enumerate(lines):
            if i:
                text.append("\n")
            for part, style, who in line:
                look = Style.parse(USAGE_STYLE.get(style, ""))
                if who:
                    # what a click here names; under the mouse it is lit, as a
                    # row's own targets are
                    look += Style(meta={"account": who},
                                  reverse=True if who == self.usage_lit else None)
                text.append(part, style=look)
        box.update(text)
        if box.display != bool(lines):
            box.display = bool(lines)

    def paint_procs_lines(self):
        ports, bottom = self.part("#ports"), self.part("#procline")
        if ports is None or bottom is None:
            return
        width = max(10, self.size.width - 2)
        try:
            held = engine.ports_line(self.fleet.procs, width)
            lines = "\n".join(engine.bottom_lines(self.fleet.procs, hint="p", width=width))
        except Exception:               # an odd shape is "unknown", never a crash
            held, lines = "processes unknown", ""
        ports.update(Text(held, style="dim", no_wrap=True, overflow="crop"))
        ports.display = bool(held)
        bottom.update(Text(lines, style="dim", no_wrap=True, overflow="crop"))
        bottom.display = bool(lines)

    def repaint_detail(self):
        """A refresh that kept the rows still changes what they started: an open
        pane that is not repainted contradicts the lines around it."""
        if self.detail_open:
            self.paint_detail()

    def paint_detail(self):
        if not self.detail_open:
            return      # a paint scheduled before a ← closed it must not re-open it
        row = self.selected_row()
        detail, brief_box = self.part("#detail"), self.part("#brief")
        if detail is None or brief_box is None or self.part("#list") is None:
            return
        codex = self.detail_mode != "procs" and (row or {}).get("kind") == "codex"
        if self.detail_mode == "procs" or codex:
            procs = self.fleet.procs
            # the pane's own width - wide, it is 38% of the screen - less its
            # border, padding and the scrollbar a long list brings
            wide = self.size.width >= engine.UI_WIDE
            width = (int(self.size.width * 0.38) - 5 if wide else self.size.width - 4)
            try:
                # a Codex thread's detail: what it is and its processes - it has
                # no transcript ccwho reads, so no brief
                parts = (engine.codex_detail_parts(row, procs, width=max(20, width)) if codex
                         else engine.ps_screen_parts(engine.ps_listing(self.fleet.rows, procs),
                                                     procs, width=max(20, width)))
            except Exception:           # an odd shape is "unknown", never a crash
                parts = [("processes unknown", None, None)]
            # a process is a part the keys can be on (`x` kills it, Enter copies
            # its pid), and so is the left-behind heading (`x` cleans it all)
            text, n = Text(no_wrap=True, overflow="crop"), 0
            for i, (line, value, field) in enumerate(parts):
                if i:
                    text.append("\n")
                piece = Text(line)
                if value:
                    piece.stylize(Style(meta={"@click": f"app.copy_value({value!r})",
                                              "part": n, "value": value, "field": field}))
                    n += 1
                text.append_text(piece)
            brief_box.show(text)
        else:
            if not row:
                return
            # from_ansi, part by part: the brief already knows which words are
            # labels and which are the answer. Asking for plain text and drawing
            # it all the same way made the pane a wall of white.
            text, n = Text(no_wrap=False), 0
            # how many are on another account than before: one answer for all
            moved = sum(1 for r in self.fleet.rows if r.get("account_was"))
            for i, parts in enumerate(brief_parts(self.collector.brief(row), dict(row, moved=moved))):
                if i:
                    text.append("\n")
                for part, style, value, field in parts:
                    # every part through from_ansi, the plain ones too: codes a
                    # session printed are decoded here, never drawn as text
                    piece = Text.from_ansi(engine.brief_ansi(part, style))
                    if value:
                        # a click copies the value itself, not a place in a list
                        # a refresh may have rebuilt; the part's number is what
                        # lights up, so one value in two places lights once
                        does = ("app.keep_account" if field == "keep"
                                else "app.keep_all" if field == "keepall"
                                else f"app.copy_value({value!r})")
                        piece.stylize(Style(meta={"@click": does,
                                                  "part": n, "value": value,
                                                  "field": field}))
                        n += 1
                    text.append_text(piece)
            try:
                mine = engine.session_procs_lines(self.fleet.procs, row.get("sessionId"))
            except Exception:
                mine = []
            if mine:
                text.append("\n\nprocesses\n", style="bold")
                text.append("\n".join(mine), style="dim")
            brief_box.show(text)
        detail.display = True
        detail.set_class(self.size.width < engine.UI_WIDE, "full")
        self.part("#list").display = self.size.width >= engine.UI_WIDE
        # covering the window, the detail has the keys: a list you cannot see
        # is nothing to browse. Only from a row: never out of the search box
        if (self.size.width < engine.UI_WIDE and self.detail_mode == "brief"
                and brief_box.values and (self.focused is None
                                          or isinstance(self.focused, Row))):
            brief_box.focus()

    # --------------------------------------------------------------- selection

    def rows_on_screen(self):
        return list(self.query(Row))

    def selected_row(self):
        """The session the keys act on.

        Focus is not enough on its own: at narrow widths the detail hides the
        list, and a refresh then replaces every Row with one that cannot take
        focus - so Enter would have nothing to act on. The id is remembered here
        and the widgets follow it, not the other way round.
        """
        # A pure read. It used to record whatever had focus, which meant focus
        # WANDERING - and it wanders the moment the list is hidden behind a
        # narrow detail - silently moved the selection to another session.
        #
        # In SCREEN order, and only rows that are on screen. The snapshot is not
        # in screen order - the screen groups by what each session needs - so
        # falling back to the snapshot's first row sent Enter to a session
        # further down the list than the one under the highlight. A session the
        # search has hidden cannot be the target either.
        rows = self.visible_rows()
        for row in rows:
            if row.get("sessionId") == self.selected:
                return row
        return rows[0] if rows else None

    def visible_rows(self):
        """Every row on screen, in the order the screen puts them."""
        return [row for group in self.groups()
                for row in group["rows"]]

    def selected_id(self):
        row = self.selected_row()
        return row.get("sessionId") if row else ""

    def restore_selection(self, session_id=None):
        session_id = session_id or self.selected
        """Keyed by session, not by position: the list re-sorts under you, and
        Enter must go where you were looking."""
        rows = self.rows_on_screen()
        if not rows:
            return
        box = self.part("#search")
        if box is not None and box.display and self.focused is box:
            return        # you are typing: every keystroke rebuilds the list, and
                          # taking focus back would eat the rest of the word
        # the keys in the brief stay there: only ← gives them back. A session
        # arriving rebuilt the list, took them back, and the next Enter jumped
        # where it should have copied
        brief = self.part("#brief")
        keep = brief is not None and self.focused is brief
        for widget in rows:
            if widget.row.get("sessionId") == session_id:
                if not keep:
                    widget.focus()
                self.selected = session_id
                self.mark_selected()
                return
        if not keep:
            rows[0].focus()
        self.selected = rows[0].row.get("sessionId", "")
        self.mark_selected()
        self.mark_acting()

    def pulse(self):
        """Blink whatever is being opened. Nothing to blink costs nothing."""
        if not self.acting:
            return
        self.pulsing = not self.pulsing
        for widget in self.rows_on_screen():
            if widget.row.get("sessionId") == self.acting:
                widget.set_class(self.pulsing, "pulse")

    def mark_acting(self, session_id=None):
        """One row carries the "being opened" mark. Like the selection, it is
        held by session id, so a scan that rebuilds the list cannot lose it."""
        if session_id is not None:
            self.acting = session_id
            self.pulsing = False
        for widget in self.rows_on_screen():
            here = widget.row.get("sessionId") == self.acting
            widget.set_class(bool(self.acting) and here, "acting")
            if not here:
                widget.set_class(False, "pulse")

    def mark_selected(self):
        """One row carries the class the stylesheet paints. Focus alone is not
        enough: the list can be hidden behind a narrow detail, and focus then
        belongs to something else entirely."""
        if self.went_to != self.selected:
            self.went_to = ""           # the highlight left it: where you look now
        for widget in self.rows_on_screen():
            widget.set_class(widget.row.get("sessionId") == self.selected,
                             "selected")
        self.paint_usage()          # the selected row's account is the bright one
        # what Enter and z do follow the row: the footer is rebuilt when that
        # changes - a reopened session keeps its widget as it moves out of
        # ENDED, a parked one as it moves in or out of PARKED
        row = self.selected_row() or {}
        keys = (self.on_ended(), row.get("attention") == "parked", engine.parkable(row))
        if keys != getattr(self, "_keys_for", None):
            self._keys_for = keys
            self.refresh_bindings()

    # ----------------------------------------------------------------- actions

    def check_width(self):
        """The window changes shape - a drag, a split, the hotkey window - and
        both the layout and the text have to follow: row text is cut for the
        width it was mounted at.

        Polled, not handled: Textual delivers Resize to the screen, and an App
        `on_resize` is never called (measured - the handler fired zero times
        across two resizes). A width comparison costs nothing and cannot be
        missed.
        """
        if self.size.width == self.painted_width:
            return
        self.painted_width = self.size.width
        self.rebuild()
        if self.detail_open:
            self.paint_detail()

    @on(events.Click, "#close")
    def close_clicked(self, event):
        event.stop()
        if self.detail_open:
            self.action_back()

    @on(events.Click, "#usage")
    def clicked_usage(self, event):
        """A click on an account of the usage line names it; a click on the
        hint opens the accounts list. The lead and what stands between two
        accounts are no target. The account is the mark of the text under the
        mouse, not a place worked out a second time: a scan may put the line
        in a new order between the paint and the click."""
        if isinstance(self.screen, ModalScreen):
            return                      # the second click of two: a box is open
        who = (event.style.meta or {}).get("account")
        if who == "hint":
            self.action_accounts()
        elif who:
            self.name_box(who)

    def on_mouse_move(self, event):
        """What a click on the usage line would act on is lit: the account, or
        the hint, under the mouse. Every move over the list is read, not only
        those over the line: a box that opens takes the mouse, and Textual
        does not tell the line that the mouse left it - an account stayed lit
        with the mouse on the rows (review 2 of slice 2). A move in an open
        box is read too: the mouse is not on the line then. An extra sign:
        iTerm2 can hold mouse motion back until the first click (#19)."""
        who = (event.style.meta or {}).get("account")
        if who != self.usage_lit:
            self.usage_lit = who
            self.paint_usage()

    @on(events.Leave, "#usage")
    def left_usage(self, event):
        """From the line straight to a scrollbar: a scrollbar keeps the moves
        of the mouse to itself, and on_mouse_move sees none."""
        if self.usage_lit is not None:
            self.usage_lit = None
            self.paint_usage()

    def account_entries(self):
        """Every account on the usage line as the accounts list shows it; []
        when there is none. A session is named by its title, as its row is."""
        titles = {}
        for row in self.fleet.rows:
            title = " ".join(engine.procs.printable(str(row.get("title") or "")).split())
            if row.get("sessionId"):
                titles[row["sessionId"]] = title or engine.session_handle(row)
        try:
            # the cells the box has in this window; two less for the line that
            # says who spends the account: it is set in
            cells = min(BOX_CELLS, max(20, self.size.width - BOX_FRAME))
            return engine.ccwho_usage.account_entries(self.fleet.usage, titles, cells - 2)
        except Exception:               # an engine from before, or an odd snapshot
            return []

    def action_accounts(self, start=None):
        """`a`, or a click on the usage line's hint: every account, to name
        one. The highlight starts on `start`, else on the account the selected
        row spends. With no account: one line that says why, and no box."""
        entries = self.account_entries()
        if not entries:
            snap = self.fleet.usage
            state = snap.get("state") if isinstance(snap, dict) else None
            # a state that is no text is no key of the table: it raised
            self.said(NO_ACCOUNTS.get(state if isinstance(state, str) else None,
                                      "cannot read the accounts now"))
            return
        if start is None:
            row = self.selected_row() or {}
            start = (self.fleet.usage.get("sessions") or {}).get(row.get("sessionId"))
        self.push_screen(AccountsBox(entries, start, self.compact_offer(), self.set_compact),
                         callback=lambda aid: aid and self.name_box(aid, back=True))

    def compact_offer(self):
        """Compact at limit as the accounts list offers it: the setting, or None
        - not offered - with fewer than two Claude accounts on the line. With
        one, a session near the limit waits for the reset, and its cache
        expires in that time: a compaction does not help."""
        snap = self.fleet.usage if isinstance(self.fleet.usage, dict) else {}
        accounts = snap.get("accounts") if snap.get("state") == "ok" else None
        claude = [a for a in accounts or () if isinstance(a, dict)
                  and a.get("brand", "ant") == "ant"]
        return self.fleet.compact if len(claude) >= 2 else None

    def name_box(self, aid, back=False):
        """The name box for one account. `back`: it was chosen in the accounts
        list, and that list comes back when the box closes - saved or not."""
        entry = next((e for e in self.account_entries() if e["id"] == aid), None)
        if entry is None:               # a scan took it off the line
            self.said("that account is no longer on the usage line")
            return
        # the stored name as the file has it now, not as the last scan read
        # it; and not the name the line shows, which can have the account's
        # own after it
        import ccwho as runner
        stored = runner.read_labels().get(aid, "")
        self.push_screen(NameBox(entry, stored, lambda text: self.save_name(aid, text)),
                         callback=lambda done: self.named(aid, entry, done, back))

    def save_name(self, aid, text):
        """What the save says (ccwho.name_account): the accounts on the line
        are the ones the list shows - the save reads no account itself."""
        import ccwho as runner
        snap = self.fleet.usage
        rows = (snap.get("accounts") if isinstance(snap, dict) else None) or []
        return runner.name_account(aid, text, rows)

    def named(self, aid, entry, done, back):
        """The name box closed: `done` is what the save said, None with no
        save. A new name is on the usage line and the rows' tags now, not at
        the next scan."""
        result = (done or {}).get("result")
        if result in ("set", "removed"):
            labels = done.get("labels")
            # an engine that changed under the list: never the reason it goes down
            labels = labels if isinstance(labels, dict) else {}
            self.names_here = (labels, self.started)
            try:
                self.fleet = self.fleet.with_usage(
                    engine.ccwho_usage.with_labels(self.fleet.usage, labels))
                names = self.fleet.usage.get("names") or {}
            except Exception:           # a usage problem never costs the list
                names = {}
            # the account under the mouse has another place on the line now:
            # none is lit until the mouse moves
            self.usage_lit = None
            self.rebuild()
            self.paint_usage()
            brand = entry["shown"].split(":", 1)[0]
            # an account that a scan took off the line has no name there: the
            # name that was saved
            now = f"{brand}:{names.get(aid) or labels.get(aid) or entry['own']}"
            self.said("named - status bars follow at the list's next scan"
                      if not done.get("names_saved", True)
                      else f"{entry['shown']} is {now} again" if result == "removed"
                      else f"{entry['shown']} is now {now}")
        if back:
            self.action_accounts(start=aid)

    @on(events.Click)
    def clicked(self, event):
        """One click picks the session AND goes to it. Reaching for the mouse to
        highlight a row and then for the keyboard to act on it is two gestures
        for one decision."""
        widget = getattr(event, "widget", None)
        while widget is not None and not isinstance(widget, Row):
            widget = widget.parent
        if widget is None:
            return
        self.selected = widget.row.get("sessionId", "")
        self.mark_selected()
        widget.focus()
        # a right click - or ctrl-click, the Mac's own - asks about the row
        if getattr(event, "button", 1) == 3 or getattr(event, "ctrl", False):
            self.open_detail("brief")
            return
        at = event.get_content_offset(widget)
        action = widget.action_at(at.x, at.y) if at is not None else None
        if action == "kill":
            self.ask_loop_kill(self.selected_row())     # the dialog about it alone
            return
        if action == "detail":
            self.open_detail("brief")
            return
        if action == "park":
            self.action_park()          # the box: a click on [park] is not a jump
            return
        self._go()          # a click names its row, whatever the pane shows

    def row_choices(self, row):
        """(choices, notes) for `x` on this row, narrow to broad: its stuck
        items first, with why (design review 2026-09-29), then its processes,
        then a stop when it runs in the background."""
        row = row or {}
        choices, notes = [], []
        stuck = engine.loop_kill_offered(row)
        if stuck:
            why = "".join(f"\n   {engine.dead_words(d)}" for d in row.get("dead_loops") or [])
            choices.append(("l", f"{self.stuck_title(row)} - the session keeps running{why}"))
        if row.get("procs"):
            ports = " ".join(f":{p}" for p in row.get("ports") or [])
            held = f"  {ports}" if ports else f" ({row['procs']})"
            if stuck:       # beside the stuck item: all, and not all of it is stuck
                choices.append(("p", f"kill all its processes{held} - some may not be stuck"))
            else:
                choices.append(("p", f"kill its processes{held}"))
        if row.get("kind") == "codex":
            # no stop: it lives in its app (D16)
            notes.append(engine.codex_there(row, "end"))
        elif row.get("kind") == "background":
            choices.append(("s", "stop the session - its conversation is kept"))
        else:
            notes.append("it runs in a window: to end it, end it there (/exit)")
        return choices, notes

    def check_action(self, action, parameters):
        if action == "row_x":
            # only where it does something: the footer then says so. Not on the
            # process screen - it is not about the selected row
            return (not (self.detail_open and self.detail_mode == "procs")
                    and bool(self.row_choices(self.selected_row())[0]))
        if action in ("go", "reopen_ended"):
            return self.on_ended() == (action == "reopen_ended")
        if action in ("park", "unpark"):
            # not on the process screen: it is not about the selected row
            row = self.selected_row() or {}
            if self.detail_open and self.detail_mode == "procs":
                return False
            return (row.get("attention") == "parked" if action == "unpark"
                    else engine.parkable(row))
        return True

    def action_park(self):
        """`z`: the box that parks the selected row, with a note of why."""
        row = self.selected_row()
        if not row:
            return
        # a Codex row's own short id (its random end); a Claude session's prefix
        short = row.get("short") or engine.brief.short_id(row.get("sessionId", ""))
        title = "  ".join(t for t in (short, engine.session_handle(row)) if t)
        # Enter on a Codex row in an app goes nowhere: only a new turn ends its
        # park, and one in a terminal a new turn or going to it. A session's ask stands over a peer's or a task's turn, and so does its
        # park (issue #54)
        codex = row.get("kind") == "codex"
        until = ("it writes a new turn" if codex and not engine.codex_goes(row)
                 else "it asks you something new or you go to it"
                 if row.get("attention") == "asks" and not codex
                 else "it writes a new turn or you go to it")
        self.push_screen(ParkBox(title, until),
                         callback=lambda note, row=row: self.parked_with(row, note))

    def parked_with(self, row, note):
        """The box's answer: park at the turn the box was opened on - a turn
        that came since is news, and is not parked."""
        if note is None:
            return
        sid, ts = row.get("sessionId", ""), row.get("ts")
        now = next((r for r in self.fleet.rows if r.get("sessionId") == sid), {})
        if now.get("ts") != ts:
            # a park of the old turn would end at once: say so, park nothing
            self.said("it changed while the box was open - nothing parked; z again")
            return
        if not engine.park(sid, ts, note):
            self.said("could not save the park - nothing parked")
            return
        note = " ".join(engine.procs.printable(note).split())[:engine.PARK_NOTE_MAX]
        self.park_here(sid, ts, note)

    def action_unpark(self):
        """`z` on a parked row: as if it was never parked."""
        row = self.selected_row()
        if row and row.get("attention") == "parked":
            self.unpark_row(row)

    def unpark_row(self, row):
        sid = row.get("sessionId", "")
        if not engine.unpark(sid):
            # on the warning line until a key, not the status line a scan
            # clears: going to it brings another window to the front
            short = row.get("short") or engine.brief.short_id(sid)
            self.note, self.note_at = (f"{short} stays parked"
                                       " - could not save the unpark", time.monotonic())
            self.status = ""
            self.paint_header(self.groups())
            return
        self.park_here(sid, row.get("ts"), None)

    def park_here(self, sid, ts, note):
        """A park (`note` a text) or an unpark (None) made here: on the screen
        now, rather than on the next scan, and kept over a scan that read the
        parks before it (keep_park)."""
        self.parks_here[sid] = (ts, note)
        heading, below = self.place(sid)
        for row in self.fleet.rows:
            if row.get("sessionId") == sid:
                self.apply_park(row, ts, note)
        if note is not None and below and self.place(sid)[0] != heading:
            # the highlight stays where you were working, so Enter goes on to
            # the next session that needs you - not to this one, which a go
            # would unpark. An unpark brings back the one you want: it follows;
            # and a row that stays in its group - a search's MORE RESULTS - keeps it
            self.selected = below
            detail = self.part("#detail")
            if detail is not None:
                detail.scroll_home(animate=False)   # another session's brief starts at its top
        self.painted_shape = None       # it moves group, so the list is rebuilt
        self.rebuild()
        # the rows only moved, so nothing gave focus to the new one: the focus
        # left on the parked row would take the highlight back with it
        self.call_after_refresh(self.restore_selection)

    def place(self, sid):
        """(the heading over `sid`, the row under it in that group - or the one
        above when it is the last, "" when it is alone there)."""
        for group in self.groups():
            ids = [r.get("sessionId") for r in group["rows"]]
            if sid in ids:
                at = ids.index(sid)
                return group["heading"], (ids[at + 1:] or ids[at - 1:at] or [""])[0]
        return None, ""

    def on_ended(self):
        """Is the selected row an ended session - one Enter reopens?"""
        row = self.selected_row()
        return bool(row) and row.get("attention") == "ended"

    def action_row_x(self):
        """`x` on a session: the box of what fits it. The process screen's `x`
        is its own - that screen is not about the selected row."""
        if self.detail_open and self.detail_mode == "procs":
            self.action_row_nothing()
            return
        row = self.selected_row()
        if not row:
            return
        if self.kill_busy:
            self.said("a kill is under way - finish that one first")
            return
        choices, notes = self.row_choices(row)
        if not choices:
            self.action_row_nothing()
            return
        # a Codex row's own short id (its random end); a Claude session's prefix
        short = row.get("short") or engine.brief.short_id(row.get("sessionId", ""))
        # its id, handle and title, as the row shows them
        title = "  ".join(t for t in (short, engine.session_handle(row), row.get("title")) if t)
        self.push_screen(ChoiceBox(title, choices, notes),
                         callback=lambda key, row=row: self.row_chosen(row, key))

    def action_row_nothing(self):
        if self.detail_open and self.detail_mode == "procs":
            self.said("the process screen is open - Esc for the list, then x on the session")
            return
        row = self.selected_row()
        if row and row.get("kind") == "codex":
            self.said(f"nothing to kill here: {engine.codex_there(row, 'end')}")
        elif row and row.get("attention") == "ended":
            self.said("nothing to kill or stop here - it has ended. Enter reopens it")
        elif row:
            self.said("nothing to kill or stop here - an interactive session: end it in its"
                      " window (/exit)")

    def row_chosen(self, row, key):
        if key == "p":
            self.ask_kill("session", row.get("sessionId"))
        elif key == "s":
            self.ask_stop(row)
        elif key == "l":
            now = self.still_stuck(row)
            if now is None:
                self.said("the session changed since the box opened - nothing killed; x again")
                return
            self.ask_loop_kill(now)

    @staticmethod
    def stuck_title(row):
        """What a kill of the row's stuck items is called: one by its name,
        more by their count."""
        dead = row.get("dead_loops") or []
        if len(dead) != 1:
            return f"kill {len(dead)} stuck processes"
        d = dead[0]
        what = d.get("program") if d.get("kind") == "reader" else "loop"
        return f"kill stuck {what} {d.get('pid')}"

    def ask_loop_kill(self, row):
        """The kill dialog about the row's stuck items alone: each with why it
        can never end, and that the session keeps running - nothing else is
        offered there (the owner, 2026-09-29). `y` kills them all."""
        if self.detail_open and self.detail_mode == "procs":
            self.action_row_nothing()   # that screen is not about the selected row
            return
        if not row or not engine.loop_kill_offered(row):
            return
        if self.kill_busy:
            self.said("a kill is under way - finish that one first")
            return
        lines = []
        for d in row.get("dead_loops") or []:
            lines.append(f"{engine.dead_words(d)} - it will never end")
            if d.get("kind") == "reader":
                lines.append("  its whole task stops: the tool shell and what runs under it")
        lines += ["", "the session keeps running"]
        self.kill_busy = True
        box = KillBox(self.stuck_title(row), lines, True)
        box.on_kill = lambda: self.loop_kill_go(box, row)
        self.push_screen(box, callback=self.kill_box_closed)

    def still_stuck(self, row):
        """The row as the list has it now, if it is the same - the same session,
        the same stuck items (pid and start), still the list's to kill; else None."""
        now = next((r for r in self.fleet.rows if r.get("sessionId") == row.get("sessionId")),
                   None)
        if (now is None or self._stuck_items(now) != self._stuck_items(row)
                or not engine.loop_kill_offered(now)):
            return None
        return now

    def loop_kill_go(self, box, row):
        """`y` in the stuck dialog: its items go only while the row is the same."""
        now = self.still_stuck(row)
        if now is None:
            box.show_result(["the session changed since the box opened - nothing killed;"
                             " x again"])
            return
        if self.acting:
            # a kill moves rows, and nothing moves while a window opens
            box.show_result(["a window is being opened - nothing killed; kill it after that"])
            return
        self.loop_killing(box, now)

    @work(thread=True)
    def loop_killing(self, box, row):
        try:
            lines = self.collector.kill_loops(row)
        except Exception as ex:         # its text may hold a path: the type only
            lines = [f"could not kill ({type(ex).__name__}) - run ccwho ps"]
        self.call_from_thread(box.show_result, lines)
        # the list after the kill: what it took is gone from it. A read that
        # fails leaves the last list up - the next tick tries again
        # through collect(): one at a time, never beside a tick's
        self.call_from_thread(self.collect)

    def ask_stop(self, row):
        """A background session: `ccwho stop`, after a box that says what it does."""
        if self.kill_busy:
            self.said("a kill is under way - finish that one first")
            return
        self.kill_busy = True
        sid = row.get("sessionId") or ""
        lines = [f"stop the session: claude stop {engine.daemon_short(sid)}"
                 f" - its conversation is kept",
                 f"to get it back: {engine.attach_command(sid, row.get('configDir') or None)}"]
        if row.get("windowed") and row.get("tty"):
            lines.append(f"it is open in a window ({engine.short_tty(row['tty'])})")
        box = KillBox(f"stop session {engine.brief.short_id(sid)}", lines, True, verb="stop")
        box.on_kill = lambda: self.stopping(box, row)
        self.push_screen(box, callback=self.kill_box_closed)

    @work(thread=True)
    def stopping(self, box, row):
        lines = self.collector.stop_session(row)
        self.call_from_thread(box.show_result, lines)
        # through collect(): one at a time, never beside a tick's
        self.call_from_thread(self.collect)

    @staticmethod
    def _stuck_items(row):
        """Each stuck item as the one you saw: its pid, and a reader's start - a
        new reader on the same pid is not it."""
        return tuple((d["pid"], d.get("start")) for d in (row or {}).get("dead_loops") or [])

    @on(events.DescendantFocus)
    def followed_focus(self, event):
        """Clicking or tabbing to a row selects it - but only while the list is
        the thing on screen. Focus moved by hiding a container is not a choice,
        nor is one that comes as the app is torn down, the list already gone."""
        widget = getattr(event, "widget", None)
        lists = self.query("#list")
        if isinstance(widget, Row) and lists and lists.first().display:
            self.selected = widget.row.get("sessionId", "")
            self.mark_selected()
            if self.detail_open:
                self.paint_detail()      # the brief always shows what Enter acts on

    def action_next(self):
        self.move(1)

    def action_prev(self):
        self.move(-1)

    def move(self, step):
        if self.detail_open and self.detail_mode == "procs":
            # the process screen is not about the selected session: these keys
            # scroll it, and never move a selection you cannot see
            detail = self.part("#detail")
            if detail is not None:
                detail.scroll_relative(y=step, animate=False)
            return
        rows = self.rows_on_screen()
        if not rows:
            return
        here = next((i for i, w in enumerate(rows)
                     if w.row.get("sessionId") == self.selected), -1)
        widget = rows[max(0, min(len(rows) - 1, here + step))]
        widget.focus()
        if self.detail_open and widget.row.get("sessionId", "") != self.selected:
            # another session's brief starts at its top
            detail = self.part("#detail")
            if detail is not None:
                detail.scroll_home(animate=False)
        self.selected = widget.row.get("sessionId", "")
        self.mark_selected()
        # or the selection walks off the bottom of a list too long to show
        # No scroll_visible: focus() scrolls the widget into view by itself,
        # and a line that cannot fail is a line nobody can test.
        if self.detail_open:
            self.paint_detail()

    def action_detail(self):
        # a second → takes the keys into the brief it opened (Finder's columns)
        box = self.part("#brief")
        if self.detail_open and box is not None and box.values:
            box.focus()                 # the brief's values, or the process screen's
            return
        self.open_detail("brief")

    def leave_detail(self, close=True):
        """← from inside the brief: the keys go back to the list, the brief stays -
        unless it covers the window: then there is no list to go back to beside
        it, and one ← closes it."""
        self.set_focus(None)            # so restore_selection gives them to the row
        if close and (self.size.width < engine.UI_WIDE or self.detail_mode == "procs"):
            # the process screen took the keys when `p` opened it: back is closed
            self.action_back()
            return
        self.call_after_refresh(self.restore_selection)

    # ------------------------------------------------------------------ kill

    def ask_kill(self, field, value):
        """Read the machine, plan the kill, and show the box that asks. One at a
        time: a second `x` while one is read, asked or carried out waits."""
        if self.kill_busy:
            self.said("a kill is under way - finish that one first")
            return
        if field == "proc":
            try:
                mode, target = "pid", int(value)
            except (TypeError, ValueError):
                return
        elif field == "session":
            mode, target = "session", value
        else:
            mode, target = "clean", None
        self.kill_busy = True
        self.said("reading the machine...")
        self.preparing(mode, target)

    @work(thread=True)
    def preparing(self, mode, target):
        try:
            prepared = self.collector.kill_prepare(mode, target)
        except Exception as ex:         # its text may hold a command line: the type only
            prepared = {"mode": mode, "target": target, "mine": None, "refused": False,
                        "plan": {"kill": [], "spare": []},
                        "why": f"failed ({type(ex).__name__}) - nothing killed"}
        self.call_from_thread(self.show_kill_box, prepared)

    def show_kill_box(self, prepared):
        """The box - or, when it cannot be shown, why: the lock never stays."""
        try:
            self._show_kill_box(prepared)
        except Exception as ex:         # its text may hold a command line: the type only
            self.kill_busy = False
            self.said(f"could not show the kill ({type(ex).__name__}) - nothing killed")

    def _show_kill_box(self, prepared):
        if self.status == "reading the machine...":
            self.said("")
        plan = prepared["plan"]
        lines = engine.kill_list_lines(plan)
        if prepared.get("why"):
            lines.append(f"ccwho: {prepared['why']}")
        can = bool(plan.get("kill")) and not prepared.get("why")
        target = prepared["target"]
        pid = target.get("pid") if isinstance(target, dict) else target
        thread = next((r for r in self.fleet.rows if r.get("kind") == "codex"
                       and r.get("sessionId") == target), None)
        title = ("clean what ended sessions left behind" if prepared["mode"] == "clean"
                 # which thread: its short id and its name - the one you confirm
                 else f"kill what Codex thread {thread.get('short')} ({thread.get('title')})"
                      f" started" if prepared["mode"] == "session" and thread
                 else f"kill what session {engine.brief.short_id(str(target))} started"
                 if prepared["mode"] == "session" else f"kill {pid} and what runs under it")
        box = KillBox(title, lines or ["nothing to kill"], can)
        box.on_kill = lambda: self.carrying(box, prepared)
        self.push_screen(box, callback=self.kill_box_closed)

    def kill_box_closed(self, _answer=None):
        self.kill_busy = False

    @work(thread=True)
    def carrying(self, box, prepared):
        try:
            report = self.collector.kill_carry(prepared)
            lines, _rc = engine.kill_report_lines(report, prepared.get("refused"))
        except Exception as ex:         # the type only; and what got a signal is not known
            what = ("nothing killed" if getattr(ex, "ccwho_nothing_signalled", False)
                    else "some of these may have been signalled; run ccwho ps")
            lines = [f"ccwho: failed ({type(ex).__name__}) - {what}"]
        self.call_from_thread(box.show_result, lines)
        # the list after the kill: what it took is gone from it. A read that
        # fails leaves the last list up - the next tick tries again
        # through collect(): one at a time, never beside a tick's
        self.call_from_thread(self.collect)

    @on(events.Click, "#procline")
    def clicked_left_behind(self, event):
        """The left-behind line - the first of the bottom lines when there is
        one - cleans it all, after the box lists it; the codex line does not."""
        if (self.fleet.procs or {}).get("left_behind") and getattr(event, "y", 0) == 0:
            self.ask_kill("clean", None)

    def action_procs(self):
        """Every process agents started, in the detail pane - `ccwho ps`, here -
        with the keys in it: ↑↓ to a process, `x` to kill it."""
        self.open_detail("procs")
        box = self.part("#brief")
        if box is not None and box.values:
            # the first process, whichever line the keys were on in the brief
            procs_ = [p for p, f in box.fields.items() if f == "proc"]
            box.lit = min(procs_) if procs_ else 0
            box.paint()
            box.focus()

    def open_detail(self, mode):
        # another screen starts at its top, not where the last one was scrolled
        if mode != self.detail_mode or not self.detail_open:
            detail = self.part("#detail")
            if detail is not None:
                detail.scroll_home(animate=False)
        self.detail_open = True
        self.detail_mode = mode
        self.paint_detail()
        self.refresh_bindings()         # what x and z do there is not what they do on a row

    def action_back(self):
        # The detail goes first. Coming back from a brief you opened FROM a
        # search must land you in that search, not in the whole fleet again.
        if self.detail_open:
            self.detail_open = False
            self.query_one("#detail").display = False
            self.query_one("#list").display = True
            self.refresh_bindings()
            self.call_after_refresh(self.restore_selection)
            return
        box = self.query_one("#search")
        if box.display:
            # an open search box keeps focus and eats j, k and q as text, so
            # escape closes it whether or not you typed anything
            self.hide_search()
            if self.filter_text:
                self.filter_text = ""
                box.value = ""
                self.rebuild()
            self.call_after_refresh(self.restore_selection)
            return
        # `self.query` is Textual's own method and is always truthy: naming an
        # attribute over it made this branch always taken, so the detail never
        # closed. The search text is `filter_text` everywhere for that reason.
        if self.filter_text:
            self.filter_text = ""
            self.query_one("#search").value = ""
            self.hide_search()
            self.rebuild()

    def action_search(self):
        # the ended sessions are searched too: their index, read again now -
        # unless a read is under way (the first build takes ~11 s, and a
        # thread worker cannot be stopped: a second would run beside it)
        # never more than two out: one that hangs (a root on a volume that is
        # gone) holds a thread of the pool every worker shares - one each `/`
        # filled it, and the list stopped (review 4)
        if not self.reading() and self.index_out < 2:
            self.index_reading, self.index_asked = True, time.monotonic()
            self.index_reads += 1
            self.index_out += 1
            self.read_index(self.index_reads)
            # its patience out: the list says so then, not at the next scan
            self.set_timer(INDEX_PATIENCE + 0.05, self.rebuild)
        box = self.show_search()
        # after the refresh, for the same reason the selection is: a widget that
        # was hidden a moment ago cannot take focus yet, and the keys you type
        # next go to the app's own bindings instead of into the box
        self.call_after_refresh(box.focus)

    def action_go(self):
        if self.detail_open and self.detail_mode == "procs" \
                and self.size.width < engine.UI_WIDE:
            # narrow, the process screen hides the list: Enter would go to a
            # session you cannot see. Not said(): a jump under way stays marked
            self.status = "Esc for the list, then Enter on a session"
            self.paint_header(self.groups())
            return
        self._go()

    def action_reopen_ended(self):
        self.action_go()        # the same Enter: _go knows an ended row

    def _go(self):
        row = self.selected_row()
        if not row:
            return
        if row.get("kind") == "codex" and engine.codex_goes(row):
            self.going(row)         # a terminal shows it: a jump as any other
            return
        if row.get("kind") == "codex":
            # it lives in its app: nothing here can bring that forward - but
            # you have seen its finished turn
            # named as a jump names a Claude row: "went to aaaa  ✳ Title (claude)"
            self.said(f"{row.get('short')}"
                      f"  {engine.cut_codex_title(row.get('tab_title'), 40)}:"
                      f" {engine.codex_there(row, 'open')}")
            if row.get("attention") == "parked":
                return      # you went nowhere, as on a row with no window: it stays parked
            self.going_to(row)
            self.looked_at(row, row.get("ts"))
            return
        if row.get("attention") == "ended" and self.reopening_sid:
            # one at a time, as `ccwho open` has it: a second Enter's "already
            # running" would end the first one's blink while it still opens
            self.said(f"reopening {engine.brief.short_id(self.reopening_sid)} - wait for it")
            return
        if row.get("attention") == "ended":
            # nothing to go to: it is reopened, in a new window, by `ccwho
            # open`'s own rules - blinking while that is under way, as a jump does
            self.reopening_sid = row.get("sessionId", "")
            self.status = (f"reopening {engine.brief.short_id(row.get('sessionId', ''))}"
                           f" {engine.truncate(row.get('title') or '', 40)}...")
            self.mark_acting(row.get("sessionId", ""))
            self.paint_header(self.groups())
            self.jumps += 1
            self.reopening_ended(row, self.jumps)
            self.set_timer(AFTER_A_JUMP, self.look_again)
            return
        self.say_going(row)
        action, value = engine.resolve_open(row.get("sessionId", ""),
                                            self.fleet.rows, [],
                                            source_ok=self.fleet.source_ok)
        if action == "program":
            self.said(value)
            return
        if action == "attach":
            # running, with no window: give it one. The same guard the command
            # line uses decides this, so neither can resume a live session.
            self.status = "opening a window for it..."
            self.mark_acting(row.get("sessionId", ""))
            self.paint_header(self.groups())
            self.going_to(row)
            self.jumps += 1         # only where a jump starts: a number with no
            self.attaching(value, row, self.jumps)      # answer would never end
            return
        if row.get("windowed") is False:
            # No terminal app shows this tty: the session is alive with
            # nowhere to go to - `claude bg-spare` does this. Asking an app
            # anyway answers "not found: /dev/ttys042", which is not an
            # answer anyone can act on.
            self.said(engine.no_window_note(row))
            # but you have seen its finished turn, as on a Codex row: a △ left
            # in NEEDS YOU, with no [park], only `z` moved (owner: a bug). Else
            # you went nowhere, as after a failed jump: a question still needs
            # you, a parked one stays parked
            if row.get("attention") == "review":
                self.going_to(row)
                self.looked_at(row, row.get("ts"))
            return
        self.going(row)

    def say_going(self, row):
        """Name it the way you picked it. "going to cda2..." is not something
        you can check against the window that comes forward; the title is."""
        self.status = f"going to {self.called(row, ' ')}..."

    def called(self, row, sep="  "):
        """A row in a jump's words: its short id - a Codex row's own, its random
        end - and its title, cut."""
        short = row.get("short") or engine.brief.short_id(row.get("sessionId", ""))
        name = row.get("tab_title") or row.get("title") or row.get("name") or ""
        cut = engine.cut_codex_title if row.get("kind") == "codex" else engine.truncate
        return f"{short}{sep}{cut(name, 40)}"

    def going(self, row):
        """The jump itself, to a row a window shows."""
        self.say_going(row)
        self.mark_acting(row.get("sessionId", ""))
        self.paint_header(self.groups())
        self.going_to(row)
        self.jumps += 1
        self.go_to(row, self.jumps)
        # The session you just opened is about to stop needing you. Look again
        # shortly, rather than scanning everything more often for the sake of
        # the one row that is about to change.
        self.set_timer(AFTER_A_JUMP, self.look_again)

    def looked_at(self, row, ts):
        """You are going to this session, so you have reviewed what it did.

        It leaves NEEDS YOU here and now rather than on the next scan, and the
        row is rewritten in place - anything else is a list that argues with
        you for two seconds after you act on it. A session that is genuinely
        waiting on you cannot be dismissed this way: looking at a question does
        not answer it.

        `ts` is the turn you were shown. A newer turn - one that came while the
        window was opening - is one you have not seen.
        """
        sid = row.get("sessionId", "")
        if sid and (row.get("attention") == "parked" or (
                row.get("attention") != "ended" and sid in engine.load_parks())):
            # going to it ends the park: as if it was never parked (owner,
            # 2026-10-08) - and then the look counts as for any row. Whatever
            # turn it is on now: a park on a question holds over a peer's turn
            # (issue #54), and a busy row's time moves with each record (review).
            # An ended one's park ends when it is reopened (reopen_landed)
            self.unpark_row(row)
        if not (sid and ts) or row.get("ts", "") != ts:
            return
        if row.get("attention") != "review":
            return
        engine.mark_reviewed(sid, ts)
        self.seen[sid] = ts
        row["attention"] = "stopped"
        self.painted_shape = None       # it moves group, so the list is rebuilt
        self.rebuild()

    def look_again(self):
        """A fresh look that the usual wait cannot hold up.

        It counts as the last look, rather than resetting the clock to zero: a
        zero clock made the very next tick collect all over again, so every jump
        cost two full scans a second apart.
        """
        self.collector.mark()
        self.collect()

    @work(thread=True)
    def attaching(self, cmd, row, jump):
        said = self.adapter.attach(cmd, deadline=FOCUS_DEADLINE, row=row)
        self.call_from_thread(self.landed, said, row, jump)

    @work(thread=True)
    def reopening_ended(self, row, jump):
        said = self.collector.reopen_ended(row)
        self.call_from_thread(self.reopen_landed, said, row, jump)

    def reopen_landed(self, text, row, jump):
        """A reopen's answer lands as a jump's does. One that reopened nothing
        says why on the warning line too, until a key, as `o`'s miss does: the
        header is one line, and a narrow window cut the reason off (review 2)."""
        self.reopening_sid = ""
        self.landed(text, row, jump)
        if not text.startswith(("reopened", "attached", *engine.terms.WENT)):
            self.note, self.note_at, self.status = self.status, time.monotonic(), ""
            self.paint_header(self.groups())
            return
        park = engine.load_parks().get(row.get("sessionId", ""))
        if park:
            # going to it ends a park, and a reopen is going to it - at the
            # park's own turn: the ENDED row has the index's, never a live row's
            self.unpark_row(dict(row, attention="parked", ts=park["ts"]))

    @work(thread=True)
    def go_to(self, row, jump):
        """Also off the UI thread: osascript is another program, and a hung
        iTerm2 must not take the list with it."""
        result = self.adapter.focus(row, deadline=FOCUS_DEADLINE)
        self.call_from_thread(self.landed, result, row, jump)

    def landed(self, text, row, jump):
        """A jump's answer. Rows move here and nowhere else during a jump: the
        scans that waited, and the row you looked at leaving NEEDS YOU.

        Only the LATEST jump's answer ends it. An older one landing while a
        newer row blinks keeps its review for later; a failed jump is not a
        look - "iTerm2 did not answer" showed you nothing."""
        worked = text.startswith(("attached", *engine.terms.WENT))
        if worked and row.get("sessionId"):
            self.reviewing[row["sessionId"]] = row
        latest = jump == self.jumps
        if latest and not worked and self.went_to == row.get("sessionId"):
            self.went_to = ""           # a jump that failed is not going there
        if latest or not worked:
            # an older jump that worked is not the window in front: say nothing
            self.said(text, row)
            if text.startswith(engine.terms.WENT[1]):
                # what to do when it is not in front: read after you looked there
                self.note, self.note_at, self.status = self.status, time.monotonic(), ""
            elif self.note.startswith(engine.terms.WENT[1]):
                self.note = ""          # that was about the jump before
        if latest:
            self.mark_acting("")        # it is open: stop saying it is opening
            held, self.held = self.held, None
            if held is not None:
                self.fleet = self.keep_seen(held)   # the scans that waited on it
                self.rebuild()
        elif self.acting:
            return                      # a newer row still blinks: later
        reviewing, self.reviewing = self.reviewing, {}
        for sid, looked in reviewing.items():
            self.looked_at(next((r for r in self.fleet.rows
                                 if r.get("sessionId") == sid), looked),
                           looked.get("ts", ""))
        self.paint_header(self.groups())

    def action_copy_value(self, value):
        """A click on a value in the detail: onto the clipboard, and said."""
        try:
            answer = self.adapter.copy(value)
        except Exception as ex:         # a click must never end the list
            # its text can hold a path: the type only
            self.said(f"could not copy ({type(ex).__name__})")
            return
        shown = engine.truncate(" ".join(value.split()), 40)
        self.said(f"could not copy: {answer}" if answer else f"copied {shown}")

    def action_keep_account(self, sid=None):
        """`keep` in the detail: the account this session runs on is the right
        one. Off the UI thread: it reads the process and waits for a lock."""
        row = self.selected_row() if sid is None else next(
            (r for r in self.fleet.rows if r.get("sessionId") == sid), None)
        if row and row.get("account_was"):
            self.keeping_account(row)

    @work(thread=True)
    def keeping_account(self, row):
        try:
            why = self.collector.keep_account(row)
        except Exception as ex:         # a click must never end the list
            why = f"could not save ({type(ex).__name__})"
        self.call_from_thread(self.account_kept, row.get("sessionId"), why)

    def account_kept(self, sid, why):
        if why:
            self.said(why)
            return
        self.unmark({sid})
        self.said(f"{engine.brief.short_id(sid)} stays on this account")

    def unmark(self, sids):
        for r in self.fleet.rows:       # the next scan reads the same from disk
            if r.get("sessionId") in sids:
                r["account_was"] = r["account_now"] = ""
        self.rebuild()
        self.repaint_detail()

    def action_keep_all(self):
        """`keep all` in the detail: every mark in the list, in one write."""
        rows = [r for r in self.fleet.rows if r.get("account_was")]
        if rows:
            self.keeping_all(rows)

    @work(thread=True)
    def keeping_all(self, rows):
        sids = {r.get("sessionId") for r in rows}
        try:
            why = self.collector.keep_accounts(rows)
        except Exception as ex:         # a click must never end the list
            why = dict.fromkeys(sids, f"could not save ({type(ex).__name__})")
        self.call_from_thread(self.all_kept, sids, why)

    def all_kept(self, sids, why):
        self.unmark(sids - set(why))
        if why:
            self.said(f"{len(why)} of {len(sids)} not kept: {next(iter(why.values()))}")
        else:
            self.said(f"{len(sids)} sessions stay on the accounts they run on")

    def said(self, text, row=None):
        """What happened, in the words you chose the session by.

        "focused s022" cannot be checked against the window that came forward.
        Anything the jump did NOT expect - not found, or landed somewhere else -
        passes through as it is, because that is the part worth reading.
        """
        if row is not None and text.startswith("focused"):
            text = f"went to {self.called(row)}"
        elif row is not None and text.startswith(engine.terms.WENT[1]):
            text = f"{engine.terms.WENT[1]}{self.called(row)}{text[text.find(' - '):]}"
        elif row is not None and text == f"reopened {row.get('sessionId', '')}":
            # what `ccwho open` says, with the whole id: the row's short id and title
            text = (f"reopened {engine.brief.short_id(row.get('sessionId', ''))}"
                    f"  {engine.truncate(row.get('title') or '', 40)} in a new window")
        elif row is not None and row.get("sessionId") and row["sessionId"] in text:
            # why it did not: its short id, so the reason fits - the first one
            # only, the subject: a path later on is a file to act on, whole
            text = text.replace(row["sessionId"], engine.brief.short_id(row["sessionId"]), 1)
        self.status = text
        self.paint_header(self.groups())

    def action_reopen(self):
        """Offer every save, whatever is running.

        It used to work only on an empty list, for fear of a second copy of
        every running session. restore() already leaves each running session
        alone, one by one - and "only when empty" meant that after a restart,
        with the loops started first, o did nothing.
        """
        if self.loading:
            return          # one menu: a second o while the first is read is the same ask
        self.loading = True
        self.status = "reading the saves..."
        self.paint_header(self.groups())
        self.loading_saves(engine.running_ids(self.fleet.rows, self.fleet.procs))

    @work(thread=True, exclusive=True, group="saves")
    def loading_saves(self, live_ids):
        """Off the UI thread: it reads every save and asks sysctl for the boot.
        A failure is said, never raised: a worker that raises takes the whole
        list down, and one that never answers leaves o dead."""
        try:
            points = self.collector.save_points(live_ids)
        except Exception as ex:
            points = f"could not read the saves ({type(ex).__name__})"
        self.call_from_thread(self.offer_saves, points)

    def offer_saves(self, points):
        self.loading = False
        if isinstance(points, str):
            self.said(points)
            return
        if not points:
            self.said("nothing saved yet - `ccwho save` keeps the list for a restart")
            return
        self.status = ""
        self.paint_header(self.groups())
        self.push_screen(SavesMenu(points), callback=self.chose_save)

    def chose_save(self, path):
        if not path:
            return
        self.status = "reopening that save..."
        self.paint_header(self.groups())
        self.reopening(path)

    @work(thread=True)
    def reopening(self, path):
        report = {}
        said = self.collector.restore(path, report=report)
        self.call_from_thread(self.reopened, said, report.get("iterm_windows", 0))

    def reopened(self, text, iterm_windows=0):
        """What `o` did. When an iTerm2 session went to a new window - it did not
        go back into the pane iTerm2 restored - it stays on the warning line until
        a key is pressed: the header's status is gone at the next refresh, seconds
        after the reopened sessions start, and a narrow window cuts it
        (2026-09-30). Terminal.app's sessions always get a new window: no miss."""
        if not iterm_windows:
            self.said(text)
            return
        self.note, self.note_at, self.status = text, time.monotonic(), ""
        self.paint_header(self.groups())

    async def on_event(self, event):
        # a key pressed on the list after the note came: the note has been seen.
        # Not a key pressed before it came - nor that key's second pass, when
        # Textual forwards it back up to the App: the note may land between the
        # two (Textual stamps a key with time.monotonic on macOS). Not a key for
        # a menu or a box over the list: the note is under it (reviews 1-3)
        if (isinstance(event, events.Key) and self.note and event.time > self.note_at
                and not isinstance(self.screen, ModalScreen)):
            self.note = ""
            self.paint_header(self.groups())
        if (isinstance(event, events.MouseDown) and not event.is_forwarded
                and self.second_press(event)):
            return
        if (isinstance(event, events.MouseDown) and not event.is_forwarded
                and self.on_a_gone_row(event)):
            self.screen.suppress_click()    # nor is its release a click on the row pressed before
            return
        await super().on_event(event)

    def on_a_gone_row(self, event):
        """Whether this press is on a row that a scan took away and the screen
        still shows: it goes at the next paint. Textual asks the parent of what
        is under a press for its place, and that row has none: the error ended
        the list (Textual 8.2.8, 2026-12-30)."""
        under, _at = self.screen.get_widget_and_offset_at(event.x, event.y)
        return under is not None and under is not self.screen and under.parent is None

    def second_press(self, event):
        """Whether this press of the mouse is the second of two at one place -
        or the third - and the screen is not the one the first was made on: a
        box that the first click opened, or what a box that it closed was
        over. That press is not for what is there now, and is not passed on:
        the second click on an account of the accounts list landed in the name
        field - the stored name was not selected any more, and "home" was
        saved as "resthome"; the second on a ✕ chose what was under it; the
        second outside the accounts list went to a session (reviews 2 and 3 of
        slice 2). What counts as two clicks of one is Textual's own time. With
        no press passed on, Textual makes no click of its release."""
        at, last = event.screen_offset, self.press_last
        again = (last is not None and last[0] == at
                 and event.time - last[1] <= self.CLICK_CHAIN_TIME_THRESHOLD)
        first = last[2] if again else self.screen
        self.press_last = (at, event.time, first)
        return first is not self.screen

    def action_restart(self):
        # result, not message: run() returns the result, and `message` is only
        # printed. With message= the runner saw None and never re-executed.
        self.exit(result="restart")

    async def action_quit(self):
        """q. In the pane the runner named, Rex's quick terminal is hidden first,
        with the list still running: run() comes back only when every scan has, and
        that held the window for up to 11 s (measured 2026-12-31)."""
        pane = os.environ.get("CCWHO_HIDE_PANE")
        if not pane:
            self.exit()
        elif not self.hiding:
            self.hiding = True

            def hide():
                hidden = False
                try:
                    hidden = engine.terms.REX.hide_quick(
                        pane, engine.terms.HIDE_QUICK, lambda: not self.to_shell)
                finally:
                    self.call_from_thread(self.exit, "hidden" if hidden else None)
            # not a worker: the end of the list would wait for it
            threading.Thread(target=hide, name="ccwho-hide", daemon=True).start()

    def action_quit_to_shell(self):
        # after q its thread ends the list: the shell in a hidden window is no use
        self.to_shell = True
        if not self.hiding:
            self.exit(result="shell")

    @on(Input.Changed, "#search")
    def searched(self, event):
        self.filter_text = event.value
        self.grep_soon()        # first: the list it builds says a grep is to come
        self.rebuild()

    @on(Input.Submitted, "#search")
    def search_done(self):
        rows = self.rows_on_screen()
        if rows:
            rows[0].focus()
            # a detail covering the window takes the keys back from the row -
            # once the row has them: focus moves after this message
            self.call_after_refresh(self.repaint_detail)


class Collector:
    """Everything that reaches the world, in one place the tests can replace."""

    def __init__(self):
        self.cache = {}
        # what a kill learned, for the scan thread to adopt (engine.adopt_verdicts)
        self.learned, self.learned_lock = [], threading.Lock()
        self.last = 0.0
        self.reload_error = ""
        self.digest = None      # what the files said at the last look
        self.clock = time.monotonic
        # no change is acted on before this, on self.clock: while a scan runs,
        # and for SCAN_GAP after it ends
        self.hold_until = float("-inf")
        self.rows = []          # the ids the check watches, from the last scan
        self.doctor_state = {}  # doctor's answer and when (ccwho.doctor_banner_cached)
        self.doctor_line = ""   # its last answer in
        self.doctor_thread = None
        self.said_store = None  # what was said, for the grep (ccwho_index.SaidStore)
        self.said_lock = threading.Lock()   # two greps may start at once

    def changed(self):
        """Has anything happened that could change the list?

        False when we could not ask: "the source is unreachable" is not "a
        session started needing you", and firing a full scan on every failed
        call is how a broken `claude` turns into a busy loop.

        False, too, while a scan runs and until SCAN_GAP after it ends: the
        digest is not taken, so the change is seen at the first check after it.
        From the end, not the start: a scan slower than the gap started the
        next the moment it was done (review 1).
        """
        if self.clock() < self.hold_until:
            return False
        ids = [row.get("sessionId", "") for row in self.rows]
        now = engine.watch_digest(ids, cache=self.cache)
        if now == self.digest:
            return False
        self.digest = now
        return True

    def mark(self, now=None):
        """This moment counts as the last look."""
        import time
        self.last = time.time() if now is None else now

    def due(self, visible=None, now=None):
        import time
        now = time.time() if now is None else now
        wait = REFRESH_EVERY
        if now - self.last < wait:
            return False
        self.last = now
        return True

    def reload(self):
        """Re-read the engine and the modules it imports (engine.reload_all).
        This window stays open for days; a fix on disk that it cannot
        see is a fix that did not happen.

        A failed reload keeps the working modules: the candidate is built beside
        them and only swapped when it imports cleanly.
        """
        try:
            engine.reload_all(engine)
            self.reload_error = ""
        except Exception as ex:
            self.reload_error = f"engine reload failed ({type(ex).__name__})"

    def fleet(self):
        self.hold_until = float("inf")
        try:
            return self._fleet()
        finally:
            self.hold_until = self.clock() + SCAN_GAP

    def _fleet(self):
        import time
        self.reload()
        try:            # the clock release_claims reads the scan's start by
            import ccwho as runner
            seen_mono = runner._mono()
        except Exception:                            # never the reason it goes down
            seen_mono = None
        status, seen_at = {}, time.time()
        with self.learned_lock:
            learned, self.learned = self.learned, []
        for each in learned:
            try:
                engine.adopt_verdicts(self.cache, each)
            except Exception:            # an engine of before: what it learned is lost
                pass
        try:
            rows, procs = engine.collect(cache=self.cache, status=status)
        except Exception as ex:                      # never kill the screen
            return Fleet([], False, "", f"could not read the fleet ({type(ex).__name__})",
                         secure=self.secure_input(), doctor=self.doctor())
        self.release(rows, seen_at, seen_mono, procs)
        missing = self.note_tabs(rows)
        # The scan's own answer to the cheap question, so the next cheap check
        # does not see a changed world and scan all over again.
        if status.get("watch") is not None:
            self.digest = status["watch"]
        trouble = self.reload_error or ("" if status.get("source_ok") else
                                        "cannot read the session list - run `ccwho doctor`")
        self.rows = rows
        return Fleet(rows, status.get("source_ok", False),
                     time.strftime("%H:%M:%S"), trouble, procs=procs,
                     secure=self.secure_input(), usage=self.usage(rows, procs),
                     doctor="\n⚠ ".join(filter(None, (self.doctor(), missing))),
                     compact=self.compact_at_limit())

    def release(self, rows, seen_at, seen_mono=None, procs=None):
        """The sessions on the list let go of their launch claims (ccwho's
        release_claims): the list sees a launch that timed out and then ran
        all day, long before an `open` would. Never the reason it goes down."""
        try:
            import ccwho as runner
            runner.release_claims(engine.running_ids(rows, procs), seen_at, seen_mono)
        except Exception:
            pass

    def note_tabs(self, rows):
        """Which of Rex's windows shows which tab, for the next jump and the next
        restart (ccwho_terms._note_tabs, _note_windows): what to say of those that the
        last one closed, or "". Never the reason the list goes down."""
        try:
            if any(row.get("terminal") == engine.terms.REX.key for row in rows):
                engine.terms.REX.note_tabs(NOTE_TABS_FOR)
                missing = engine.terms.REX.windows_missing()
                if missing:
                    return (f"{missing} Rex window{'s are' if missing > 1 else ' is'} not open again"
                            " - ccwho restore --windows")
        except Exception:                            # an engine of before has none
            pass
        return ""

    def usage(self, rows, procs=None):
        """The usage snapshot, on this collecting thread; "unknown" when it
        cannot be read. Never the reason the list goes down. The open Codex
        threads go along: a resumed one's rollout is found by its id."""
        try:
            import ccwho as runner
            return runner.usage_snapshot(rows, codex_threads=runner.open_codex_threads(procs))
        except Exception:
            return {"state": "unknown"}

    def compact_at_limit(self):
        """Is Compact at limit on, read on this collecting thread as the names
        are; off when it cannot be read. Never the reason the list goes down."""
        try:
            import ccwho as runner
            return runner.compact_at_limit() is True
        except Exception:
            return False

    def doctor(self):
        """Doctor's first fault, or "" - its last answer in. Its checks are
        subprocesses and an ask of iTerm2, seconds when one is slow: they run
        on a thread of their own, one at a time, so a scan never waits for
        them. At most every DOCTOR_TTL (ccwho.doctor_banner_cached, in this
        collector's own state), and never the reason the list goes down."""
        if self.doctor_thread is None or not self.doctor_thread.is_alive():
            self.doctor_thread = threading.Thread(target=self._doctor, name="ccwho-doctor",
                                                  daemon=True)
            try:
                self.doctor_thread.start()
            except RuntimeError:                # can't start new thread: the next scan tries
                self.doctor_thread = None
        return self.doctor_line

    def _doctor(self):
        try:
            import ccwho as runner
            self.doctor_line = runner.doctor_banner_cached(self.doctor_state) or ""
        except Exception:
            pass                                    # the last answer stands

    def secure_input(self):
        """The Secure Input line, or "". 18ms, on the collecting thread, and
        never the reason the list goes down."""
        try:
            import ccwho_setup as setup
            line = setup.secure_input_problem(setup.secure_input_holder())
        except Exception:
            return ""
        return f"hotkey: {line}" if line else ""

    def saved_count(self):
        """How many sessions the newest manifest holds, or 0."""
        try:
            import ccwho as runner
            return len(runner.newest_manifest().get("sessions", []))
        except Exception:
            return 0

    def save_points(self, live_ids=()):
        """Every save for the `o` menu, newest first. It raises when it cannot
        read them: [] would say "nothing saved", which is not what happened."""
        import ccwho as runner
        return runner.save_points(live_ids)

    def restore(self, path=None, report=None):
        """Reopen a save, by running ccwho's own restore. `report` is filled
        as reopen_saved fills it."""
        try:
            import ccwho as runner
            return runner.reopen_saved(path, report=report)
        except Exception as ex:
            return f"could not reopen ({type(ex).__name__})"

    def grep(self, entries, query, stop=None, progress=None):
        """Grep what the sessions the index knows said (ccwho_index.grep), as
        the engine's index module has it now - it is reloaded beside the engine -
        from one store of what was said, kept for the life of the list: the
        first search reads every transcript, the next only what was appended.

        Every scan reloads the engine, and its index module with it: a new
        class each time. The store is kept while it was made by the code that
        runs now (ccwho_index.SOURCE - review-build1 F1); after an edit to that
        code, the next search reads into a new store, so old and new code never
        share one (review-build2 F1, review-build5)."""
        index = engine.ccwho_index
        with self.said_lock:
            if getattr(self.said_store, "source", None) != index.SOURCE:
                self.said_store = index.SaidStore()
            store = self.said_store
        # a hot reload onto an older checkout: its grep takes no count, and
        # every search said it could not search (review1 F1)
        try:
            takes = "progress" in inspect.signature(index.grep).parameters
        except (TypeError, ValueError):
            takes = False
        return index.grep(entries, query, stop=stop, store=store,
                          **({"progress": progress} if takes else {}))

    def index(self):
        """The session index `ccwho ls` searches, brought up to date. It raises
        when it cannot be read: the list then searches the running sessions."""
        import ccwho as runner
        return runner.fresh_index(quiet=True)

    def reopen_ended(self, row):
        """Reopen an ended session the search found, by ccwho's own `open`."""
        try:
            import ccwho as runner
            return runner.reopen_ended(row.get("sessionId", ""))
        except Exception as ex:
            return f"could not reopen ({type(ex).__name__})"

    def keep_account(self, row):
        """The account it runs on is the right one (engine.keep_account)."""
        return engine.keep_account(row)

    def keep_accounts(self, rows):
        return engine.keep_accounts(rows)

    def kill_prepare(self, mode, target):
        return engine.kill_prepare(mode, target)

    def kill_carry(self, prepared):
        return engine.carry_out(prepared["mode"], prepared["target"], prepared["plan"]["kill"],
                                mine=prepared["mine"])

    def stop_session(self, row):
        """`ccwho stop <id> --yes`, run as its own process: the CLI's every rule
        (the job, the wait for the session to go, what it left) - its lines."""
        runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ccwho.py")
        try:
            done = subprocess.run([sys.executable, runner, "stop", row.get("sessionId") or "",
                                   "--yes"], capture_output=True, text=True, timeout=90,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as ex:
            # claude stop may have run by now: its answer was not heard
            return [f"ccwho: the stop did not answer ({type(ex).__name__}) - the session may"
                    f" have been stopped; run ccwho ls"]
        except Exception as ex:         # its text is not shown: the type only
            return [f"ccwho: could not run the stop ({type(ex).__name__}) - run ccwho ls"]
        return [engine.procs.printable(line) for line in
                (done.stdout + done.stderr).splitlines() if line.strip()]

    def kill_loops(self, row):
        """What the kill did, one line per outcome, every outcome that applies."""
        pids = [d["pid"] for d in row.get("dead_loops") or []]
        readers = {d["pid"]: d for d in row.get("dead_loops") or []
                   if d.get("kind") == "reader"}
        report = {}
        try:
            # a reader is killed only while it has the start it was listed with
            # what its new look sees, the list's next scan adopts (fleet) - if
            # the engine takes it: one of before does not (a hot reload onto an
            # older checkout, review 4), and a kill must not be run twice
            learned = {}
            try:
                takes = "cache" in inspect.signature(engine.kill_dead_loops).parameters
            except (TypeError, ValueError):
                takes = False
            killed = engine.kill_dead_loops(
                row.get("pid"), pids, started={p: d.get("start") for p, d in readers.items()},
                report=report, **({"cache": learned} if takes else {}))
            if takes:
                with self.learned_lock:
                    self.learned.append(learned)
        except Exception as ex:         # its text may hold a path: the type only
            return [f"could not kill ({type(ex).__name__}) - run ccwho ps"]
        said = []
        loops = [str(p) for p in killed if p not in readers]
        if loops:
            said.append("killed loop " + ", ".join(loops))
        said += [f"stopped the task of {readers[p].get('program')} {p}"
                 for p in killed if p in readers]
        said += [f"spared the agent {p}" for p in report.get("spared") or []]

        def named(key):
            return ", ".join(str(p) for p in report.get(key) or [])
        if report.get("failed"):
            said.append(f"could not signal {named('failed')} - not permitted")
        if report.get("unconfirmed"):
            said.append(f"{named('unconfirmed')} still runs, but did not look stuck"
                        " just now - try again")
        if report.get("unread"):
            said.append("could not read the processes - try again")
        if not killed:
            said.insert(0, "nothing killed" if said else
                        "nothing killed: no loop there is stuck any more")
        return said

    def brief(self, row):
        head, tail, _ = engine.read_windows(row.get("sessionId", ""), cache=self.cache)
        return engine.brief.build(head, tail, session=row, now=engine.now_iso(),
                                  as_records=engine.as_records)


class Adapter:
    """The terminal apps, behind a door the tests can close."""

    def compact(self, row, deadline=COMPACT_DEADLINE, go=None):
        """/compact into the row's prompt, only when it is empty - and when
        go(), asked before the typing, still says so (terms.type_compact):
        what it says."""
        return engine.terms.type_compact(row.get("tty"), timeout=deadline, wait=COMPACT_WAIT,
                                         go=go)

    def attach(self, cmd, deadline=FOCUS_DEADLINE, row=None):
        """One new window running `claude attach <id>`, in the app the session
        was last seen in, else where you are (ccwho.window_app, D6)."""
        import ccwho as runner                  # the runner is never reloaded: this is it
        try:
            app = runner.window_app((row or {}).get("sessionId", ""))
        except Exception as ex:                 # a click must never end the list
            return f"could not pick a terminal app ({type(ex).__name__})"
        trouble = engine.terms.open_window(app, cmd, deadline)
        return trouble or "attached it in a new window"

    def copy(self, text, deadline=2.0):
        """Onto the clipboard, or what went wrong. pbcopy reads the locale's
        encoding, and Python writes its own: UTF-8 on both ends."""
        try:
            # errors="replace": half an emoji (a lone surrogate) is a ?, not a crash
            done = subprocess.run(["pbcopy"], input=text, text=True, encoding="utf-8",
                                  errors="replace",
                                  capture_output=True, timeout=deadline,
                                  env=dict(os.environ, LC_CTYPE="UTF-8"))
        except subprocess.TimeoutExpired:
            return f"pbcopy did not answer in {deadline:g}s"
        except OSError as ex:
            return f"could not run pbcopy ({type(ex).__name__})"
        if done.returncode:
            return (done.stderr or "").strip() or f"pbcopy failed ({done.returncode})"
        return ""

    def alert(self, text, write, env=None, deadline=ALERT_DEADLINE):
        """A notification outside the list: "" when sent, else what went wrong.
        In iTerm2 its own (OSC 9), written to the list's terminal; anywhere else
        macOS's, from osascript - the text an argument, never in the script.
        Only printable text: it goes into an escape sequence."""
        text = "".join(c for c in text if c.isprintable())
        env = os.environ if env is None else env
        if env.get("TERM_PROGRAM") == engine.terms.ITERM2.term_program:
            # "4;1;50" would be a progress report to iTerm2, not a notification
            write(f"\x1b]9;{'ccwho: ' if text[:1].isdigit() else ''}{text}\x07")
            return ""
        try:
            # --: a text that starts with - is no option - measured, "-ex"
            # after the script is one more line of it
            done = subprocess.run(["osascript", "-e", "on run argv",
                                   "-e", 'display notification (item 1 of argv) with title "ccwho"',
                                   "-e", "end run", "--", text],
                                  # errors="replace": decoded after it ran
                                  capture_output=True, text=True, errors="replace",
                                  timeout=deadline)
        except subprocess.TimeoutExpired:
            return f"osascript did not answer in {deadline:g}s"
        except OSError as ex:
            return f"could not run osascript ({type(ex).__name__})"
        # its code, never its text: osascript's message can quote paths
        return f"osascript failed (exit {done.returncode})" if done.returncode else ""

    def keep_in_front(self):
        """The hotkey panel only: take back the focus iTerm2 gives it and then
        loses, when the key is pressed from another app. See ccwho_panel."""
        panel.keep_in_front(os.environ)

    def focus(self, row, deadline=FOCUS_DEADLINE):
        # The DEVICE path, not the short form the list shows: AppleScript matches
        # on /dev/ttys022, and /dev/s022 is not a terminal that exists.
        tty = (row.get("tty") or "").strip()
        if not tty:
            # never its resume line: it runs, and a resume is a second process
            return f"pid {row.get('pid')} has no window"
        app = engine.terms.app_of(row)          # the app whose tab shows it (D9)
        if app is None:
            return engine.terms.no_app(tty)
        return engine.terms.focus(app, tty, deadline)


CRASH_KEEP = 20     # crashes kept in crash.log: one on every start must not fill the disk


def crash_log_path():
    """Beside ccwho's other files: CCWHO_DIR, or ~/.ccwho."""
    return os.path.join(os.environ.get("CCWHO_DIR") or os.path.expanduser("~/.ccwho"),
                        "crash.log")


def note_crash(error, code, now=None):
    """The error the list stopped on, at the end of crash.log - the newest
    CRASH_KEEP are kept. Textual prints its traceback as the list ends, and
    the hotkey window can close over it. Answers the path, or "" when it
    could not be written: a note about a crash must never raise over it."""
    import traceback
    from textual.worker import WorkerFailed
    # a worker's error reaches Textual wrapped in a WorkerFailed that is never
    # raised: the frames are the error's own
    if isinstance(error, WorkerFailed) and error.error is not None:
        error = error.error
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    entry = [f"=== {when}  the list stopped (exit {code})\n"]
    entry += (traceback.format_exception(error) if error is not None
              else ["Textual kept no error\n"])
    path = crash_log_path()
    try:
        import ccwho as runner
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                old = fh.read()
        except FileNotFoundError:
            old = ""
        entries = []
        for line in old.splitlines(keepends=True):
            if line.startswith("=== ") or not entries:
                entries.append([])
            entries[-1].append(line)
        entries = (entries + [entry])[-CRASH_KEEP:]
        text = "".join("".join(e) for e in entries)
        # half an emoji (a lone surrogate) is written as \ud83d, not lost with
        # the rest: strict UTF-8 cannot write it
        text = text.encode("utf-8", "backslashreplace").decode("utf-8")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # private: a traceback can quote what a session said
        runner.write_atomic(path, text, mode=0o600)
    except Exception:
        return ""
    return path


def tell_crash(error, code):
    path = note_crash(error, code)
    if path:
        print(f"ccwho: the list stopped on an error - it is kept in {path}", file=sys.stderr)


def main(app=None, headless=False):
    app = CcwhoUi() if app is None else app
    try:
        result = app.run(headless=headless)
    except Exception as ex:
        tell_crash(ex, 1)           # and Python prints it, and exits 1
        raise
    if result == "restart":
        return 42                   # the runner re-execs on 42
    code = app.return_code
    if code:
        # Textual printed its traceback and ended. Not 0: the hotkey window
        # takes 0 for q, and closes over the traceback. Textual keeps the
        # first error for run_test to raise again
        tell_crash(getattr(app, "_exception", None), code)
        return code
    return 44 if result == "hidden" else 0      # the runner waits until it is shown (ccwho.live_list)


if __name__ == "__main__":
    sys.exit(main())
