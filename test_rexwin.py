"""Rex's windows are open again after a restart: what the list notes of them, and
what `ccwho restore --windows` opens. Rex's server brings back its sessions, tabs and
panes; its app opens one window (measured 2026-12-31, app 1.0.2)."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import ccwho as runner
import ccwho_engine as engine
import testkit

terms = engine.terms


_UNDO = []


def setUpModule():
    _UNDO.append(testkit.pin_ccwho_dir(runner))


def tearDownModule():
    _UNDO.pop()()


class Rex:
    """Rex as a person sees it. sessions: id -> (label, {tab id: its title}); the
    app's windows: [number, session id, tab id, frame], the one in front first."""

    def __init__(self, case, sessions, app=510, boot="boot-1"):
        self.sessions, self.app, self.boot = sessions, app, boot
        self.windows, self.next, self.asked, self.refuses = [], 100, [], {}
        self.stays_behind = self.no_window = self.late = False
        self.notices, self.away, self.now, self.permitted = set(), set(), 1000.0, True
        self.least_width, self.screens = 0, [(0, 0, 3000, 1800)]
        self.looked, self.silent, self.surprise, self.by_shell = 0, set(), False, set()
        self.front, self.hangs, self.windows_left = {}, set(), 99
        T, me = terms, self
        testkit.patch(case, T, "boot_id", lambda: me.boot)
        testkit.patch(case, T, "_frames", lambda pid: {w[0]: tuple(w[3]) for w in me.windows} if pid == me.app else {})
        testkit.patch(case, T, "_screens", lambda: me.screens)
        testkit.patch(case, T, "app_windows", lambda pid, end: contextlib.nullcontext(me if me.permitted else None))
        testkit.patch(case, T, "REX_TAB_WAIT", 0.15)
        testkit.patch(case, T, "STATE_DIR", tempfile.mkdtemp())
        testkit.patch(case, T.time, "time", lambda: me.now)
        for name, does in (("_call", self.call), ("_processes", lambda end: ({me.app: ("", os.getuid(), "Rex")}, [])),
                           ("_front", lambda end: ""), ("_not_in_front", lambda pids, end: "")):
            testkit.patch(case, T.REX, name, does)

    def opens(self, session, tab, frame=(10, 20, 900, 700)):
        self.next += 1
        self.windows.insert(0, [self.next, session, tab, list(frame)])
        return self.next

    def shown(self):
        """What is on the screen, back to front."""
        return [(w[1], w[2], tuple(w[3])) for w in reversed(self.windows)]

    def restarts(self, app=None, boot="boot-2"):
        self.app, self.boot, self.windows, self.next = app or self.app, boot, [], 100     # its numbers begin again

    # its server
    def call(self, end, method, args=None):
        args = args or {}
        self.asked.append((method, args.get("action")))
        if args.get("session_id", next(iter(self.sessions))) not in self.sessions:
            raise terms._RexSaid("Rex could not do it (exit 3)", gone=True)
        bad = self.refuses.get(args.get("action") or method)
        if bad:
            raise terms._RexSaid(bad)
        if method == "session.list":
            return {"sessions": [{"session_id": s, "label": label} for s, (label, _t) in self.sessions.items()]}
        if method == "session.view":
            tabs = self.sessions[args["session_id"]][1]
            return {"active_window_id": self.front.get(args["session_id"], list(tabs)[-1]),
                    "windows": [{"window_id": t, "focused_block_id": "pane of " + t} for t in tabs]}
        if method == "block.method" and args["block_id"].removeprefix("pane of ") in self.hangs:
            time.sleep(max(0, end - time.monotonic()))
            raise subprocess.TimeoutExpired("rex", 0)
        if method == "block.method" and args["block_id"].removeprefix("pane of ") in self.silent:
            raise terms._RexSaid("Rex could not do it (exit 1)")
        if method == "block.method":
            tab = args["block_id"].removeprefix("pane of ")
            return {"title": self.sessions[args["session_id"]][1][tab],
                    "owner": {"pid": 9, "name": "zsh" if tab in self.by_shell else "claude"}}
        if method == "client.list":
            return {"clients": [{"client_id": "mac", "info": {"kind": "app"}, "principal": {"pid": self.app}}]}
        if self.surprise and args.get("action") == "client.window.new":
            self.away.clear()                   # macOS changed the desktop only now
            self.bring_up(self.surprise)
        if args.get("action") == "client.window.new" and not self.no_window and self.windows_left:
            self.windows_left -= 1
            front = self.windows[0] if self.windows else [0, *self.first(), None]
            self.opens(front[1], front[2], (30, 30, 1000, 800))
            if self.stays_behind:
                self.windows.append(self.windows.pop(0))
        if args.get("action") == "session.select":
            sid, tab = args["args"]["session_id"], args["args"].get("window_id")
            self.windows[0][1:3] = [sid, tab or list(self.sessions[sid][1])[-1]]
            self.front[sid] = self.windows[0][2]
        return {}

    def first(self):
        sid = next(iter(self.sessions))
        return sid, next(iter(self.sessions[sid][1]))

    # macOS, as _AppWindows gives it
    def titles(self):
        return [(w[0], self.name(w)) for w in self.windows if w[0] not in self.away]

    def name(self, w):          # with no title: the program and its folder
        its = "" if w[2] in self.by_shell else self.sessions[w[1]][1][w[2]]
        return f"{its or 'Zsh ~/folder'} - {self.sessions[w[1]][0]}"

    def elsewhere(self, end, aside):
        self.looked += 1
        return [(w[0], self.name(w)) for w in self.windows if w[0] in self.away]

    def number(self, window):
        return window

    def shows_a_terminal(self, window):
        return window not in self.notices

    def in_front(self, window):
        return bool(self.windows) and self.windows[0][0] == window

    def bring_up(self, window):
        self.windows.sort(key=lambda w: w[0] != window)

    def place(self, window, frame):
        for w in self.windows:
            if w[0] == window:
                w[3] = [*frame[:2], max(frame[2], self.least_width), frame[3]]


class RexCase(unittest.TestCase):
    SESSIONS = {"s:work": ("work", {"t:1": "alpha", "t:2": "beta"}), "s:home": ("home", {"t:3": "gamma"})}

    def setUp(self):
        global terms
        terms = engine.terms            # another test may have loaded it again
        self.home = tempfile.mkdtemp()
        testkit.patch(self, terms, "tabs_path", lambda: os.path.join(self.home, "rex-tabs.json"))
        self.rex = Rex(self, json.loads(json.dumps(self.SESSIONS)))
        testkit.patch(self, runner, "rex_windows_back", runner.rex_windows_back.real)

    @property
    def file(self):
        return os.path.join(self.home, "rex-windows.json")

    def note(self, after=30.0):
        self.rex.now += after
        terms.REX.note_windows(5.0)

    def book(self):
        with open(self.file) as f:
            return json.load(f)

    def noted(self):
        return [(w["session"], w["tab"], tuple(w["frame"])) for w in self.book()["windows"]]

    def back(self):
        return terms.REX.windows_back(5.0)


class TestTheListNotesRexsWindows(RexCase):
    def test_each_window_by_session_tab_and_place_the_front_one_first(self):
        self.rex.opens("s:home", "t:3", (1, 2, 300, 400))
        self.rex.opens("s:work", "t:2", (5, 6, 700, 800))
        self.note()
        self.assertEqual(self.noted(), [("s:work", "t:2", (5, 6, 700, 800)), ("s:home", "t:3", (1, 2, 300, 400))])

    def test_not_the_quick_terminal_nor_a_notice(self):
        self.rex.sessions["s:q"] = (terms.REX.quick_session, {"t:q": "list"})
        self.rex.opens("s:q", "t:q")
        self.rex.notices.add(self.rex.opens("s:work", "t:1"))
        self.rex.opens("s:home", "t:3")
        self.note()
        self.assertEqual([w[0] for w in self.noted()], ["s:home"])

    def test_an_open_quick_terminal_costs_no_ask_of_rex(self):
        self.rex.sessions["s:q"] = (terms.REX.quick_session, {"t:q": "list"})
        self.rex.opens("s:work", "t:1")
        self.rex.opens("s:q", "t:q")
        self.note()
        self.rex.asked.clear()
        self.note()
        self.assertEqual(self.rex.asked, [])

    def test_of_two_tabs_with_the_title_it_is_one_of_those(self):
        self.rex.sessions["s:work"][1].update({"t:1": "Claude Code", "t:2": "Claude Code", "t:4": ""})
        self.rex.opens("s:work", "t:1")
        self.note()
        self.assertIn(self.noted()[0][1], ("t:1", "t:2"))

    def test_two_windows_of_one_name_are_two_tabs(self):
        for title in ("Claude Code", ""):
            with self.subTest(title):
                self.rex.sessions["s:work"][1].update({"t:1": title, "t:2": title})
                self.rex.windows.clear()
                self.rex.opens("s:work", "t:1", (1, 2, 300, 400))
                self.rex.opens("s:work", "t:2", (5, 6, 300, 400))
                self.note()
                self.assertEqual({w[1] for w in self.noted()}, {"t:1", "t:2"})
                os.unlink(self.file)

    def test_a_pane_that_does_not_answer_hides_no_other(self):
        self.rex.silent.add("t:1")
        self.rex.opens("s:work", "t:2")
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:2")])

    def test_a_book_that_cannot_be_read_now_is_not_written_over(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        with open(self.file, "rb") as f:
            was = f.read()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3")
        os.chmod(self.file, 0)
        try:
            self.note()
            self.assertIn("could not", self.back()[1])
        finally:
            os.chmod(self.file, 0o600)
        with open(self.file, "rb") as f:
            self.assertEqual(f.read(), was)

    def test_a_pane_that_hangs_hides_no_other_and_not_for_long(self):
        self.rex.hangs.add("t:1")
        self.rex.opens("s:work", "t:2")
        self.rex.opens("s:home", "t:3")
        began = time.monotonic()
        terms.REX.note_windows(1.0)
        self.assertLess(time.monotonic() - began, 0.9)
        self.assertEqual([w[:2] for w in self.noted()], [("s:home", "t:3"), ("s:work", "t:2")])

    def shells(self):
        """Tabs t:1 to t:5 of one session, none with a title - as after a restart -
        and windows on t:4 and t:5, noted as such."""
        self.rex.sessions["s:work"] = ("work", {f"t:{n}": f"name {n}" for n in (1, 2, 4, 5)})
        self.rex.opens("s:work", "t:4", (1, 2, 300, 400))
        self.rex.opens("s:work", "t:5", (5, 6, 300, 400))
        self.rex.front["s:work"] = "t:5"
        self.note()
        for tab in self.rex.sessions["s:work"][1]:
            self.rex.sessions["s:work"][1][tab] = ""

    def test_a_noted_tab_whose_title_goes_stays_noted(self):
        self.shells()
        self.note()
        self.assertEqual({w[1] for w in self.noted()}, {"t:4", "t:5"})

    def test_another_with_no_title_that_you_go_to_is_noted(self):
        self.shells()
        self.rex.windows[0][2] = self.rex.front["s:work"] = "t:2"
        self.note()
        self.assertEqual({w[1] for w in self.noted()}, {"t:4", "t:2"})

    def test_a_tab_of_the_same_name_that_you_go_to_is_noted(self):
        self.rex.sessions["s:work"][1].update({"t:1": "", "t:2": ""})
        self.rex.front["s:work"] = "t:1"
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.windows[0][2] = self.rex.front["s:work"] = "t:2"
        self.note()
        self.assertEqual([w[1] for w in self.noted()], ["t:2"])

    def test_two_sessions_a_name_fits_are_told_apart_by_the_tab_s_title(self):
        self.rex.sessions["s:mine"] = ("my - work", {"t:9": "delta"})
        self.rex.opens("s:mine", "t:9")
        self.rex.opens("s:work", "t:1")
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:1"), ("s:mine", "t:9")])

    def test_one_that_may_be_either_s_is_not_noted(self):
        self.rex.sessions["s:mine"] = ("my - work", {"t:9": "x"})
        self.rex.sessions["s:work"][1]["t:1"] = "x - my"
        self.rex.opens("s:mine", "t:9")
        self.note()
        self.assertFalse(os.path.exists(self.file) and self.noted())

    def test_a_title_that_a_shell_set_names_no_window(self):
        self.rex.by_shell.add("t:1")
        self.rex.opens("s:work", "t:1")
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:1")])

    def test_a_name_that_fits_no_tab_gives_the_one_its_session_has_in_front(self):
        self.rex.opens("s:work", "t:1")
        testkit.patch(self, self.rex, "titles", lambda: [(101, "Program ~/folder - work")])
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:2")])

    def test_a_tab_with_no_title_is_the_one_rex_names_by_itself(self):
        # "Node ~/folder": its tab is not the one its session has in front (2026-12-31)
        self.rex.sessions["s:work"][1]["t:1"] = ""
        self.rex.opens("s:work", "t:1")
        testkit.patch(self, self.rex, "titles", lambda: [(101, "Node ~/folder - work")])
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:1")])

    def test_two_with_no_title_leave_the_one_in_front(self):
        self.rex.sessions["s:work"][1].update({"t:0": "", "t:1": "", "t:2": "beta"})
        self.rex.opens("s:work", "t:1")
        testkit.patch(self, self.rex, "titles", lambda: [(101, "Node ~/folder - work")])
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", list(self.rex.sessions["s:work"][1])[-1])])

    def test_nothing_new_asks_rex_nothing_and_writes_nothing(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.asked.clear()
        before = os.stat(self.file).st_mtime_ns, os.stat(self.file).st_ino
        self.note()
        self.assertEqual((self.rex.asked, (os.stat(self.file).st_mtime_ns, os.stat(self.file).st_ino)), ([], before))
        self.rex.windows[0][2] = "t:2"                                  # control
        self.note()
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:2")])

    def test_rex_is_asked_for_names_now_and_then_only(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.windows[0][2], self.rex.asked[:] = "t:2", []
        self.note(after=1.0)
        self.assertEqual((self.rex.asked, self.noted()[0][1]), ([], "t:1"))
        self.note(after=terms.REX_NAMES_EVERY)
        self.assertEqual(self.noted()[0][1], "t:2")

    def test_the_mark_that_moves_as_claude_works_is_no_new_name(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.asked.clear()
        self.rex.sessions["s:work"][1]["t:1"] = "\u2733 alpha"
        self.note()
        self.assertEqual(self.rex.asked, [])

    def test_one_that_was_moved_is_noted_there_at_no_ask(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.asked.clear()
        self.rex.windows[0][3] = [50, 60, 900, 700]
        self.note(after=1.0)
        self.assertEqual((self.noted()[0][2], self.rex.asked), ((50, 60, 900, 700), []))

    def test_one_on_another_desktop_stays_noted(self):
        # Accessibility lists only this desktop's; the window server knows them all
        far = self.rex.opens("s:home", "t:3")
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.away.add(far)
        self.note()
        self.note(after=terms.REX_WINDOW_GONE * 2)
        self.assertEqual([w[0] for w in self.noted()], ["s:work", "s:home"])

    def test_one_you_close_is_forgotten_after_a_while_not_at_once(self):
        self.rex.opens("s:home", "t:3")
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.windows.pop()
        self.note(after=5.0)
        self.assertEqual(len(self.noted()), 2)                          # Rex may be quitting
        self.note(after=terms.REX_WINDOW_GONE + 1)
        self.assertEqual([w[0] for w in self.noted()], ["s:work"])

    def test_a_locked_screen_changes_nothing(self):
        # each window is "Rex" then, and has no number (2026-12-31)
        self.rex.opens("s:home", "t:3")
        self.rex.opens("s:work", "t:1")
        self.note()
        was = self.noted()
        with mock.patch.multiple(self.rex, titles=lambda: [(1, "Rex"), (2, "Rex")], number=lambda _w: None):
            self.note()
            self.note(after=terms.REX_WINDOW_GONE * 2)
        self.assertEqual(self.noted(), was)

    def test_what_cannot_be_read_changes_nothing(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        was = self.noted()
        self.rex.windows[0][2] = "t:2"
        for name, breaks in (("no permission", {"permitted": False}), ("Rex refuses", {"refuses": {"session.list": "no"}})):
            with self.subTest(name), mock.patch.multiple(self.rex, **breaks):
                self.note()
                self.assertEqual(self.noted(), was)
        with self.subTest("the window server does not answer"), mock.patch.object(terms, "_frames", lambda pid: None):
            self.note()
            self.assertEqual(self.noted(), was)

    def test_a_damaged_file_is_started_again(self):
        self.rex.opens("s:work", "t:1")
        for text in ("", "{", "[]", '{"run": 3, "windows": 7}', '{"windows": [1, {"session": []}]}'):
            with self.subTest(text):
                with open(self.file, "w") as f:
                    f.write(text)
                self.note()
                self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:1")])

    def test_only_you_can_read_it(self):
        self.rex.opens("s:work", "t:1")
        self.note()
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o600)


class TestRexsWindowsAreOpenAgain(RexCase):
    A, B, C = (10, 20, 900, 700), (50, 60, 800, 600), (90, 95, 1000, 900)

    def three(self):
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:work", "t:1", self.B)
        self.rex.opens("s:work", "t:2", self.C)
        self.note()
        return [("s:home", "t:3", self.A), ("s:work", "t:1", self.B), ("s:work", "t:2", self.C)]

    def test_after_a_restart_the_missing_ones_are_opened_in_their_order(self):
        before = self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", (0, 0, 640, 480))
        self.note()                                             # 1 window does not replace the 3
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(self.rex.shown(), [("s:home", "t:3", (0, 0, 640, 480))] + before[1:])

    def test_the_same_pid_after_a_restart_is_another_run(self):
        self.three()
        self.rex.restarts(app=self.rex.app, boot="boot-2")
        self.rex.opens("s:home", "t:3")
        self.assertEqual(self.back(), (2, ""))                  # and nothing was noted of this run yet

    def test_rex_alone_was_quit_and_opened(self):
        self.three()
        self.rex.restarts(app=777, boot="boot-1")
        self.assertEqual(self.back(), (3, ""))

    def test_windows_that_closed_as_rex_quit_come_back(self):
        before = self.three()
        self.rex.windows = self.rex.windows[:1]
        self.note(after=2.0)
        self.rex.restarts()
        self.assertEqual(self.back(), (3, ""))
        self.assertEqual(self.rex.shown(), before)

    def test_all_there_opens_nothing_and_a_second_time_too(self):
        self.three()
        self.rex.restarts()
        self.assertEqual(self.back(), (3, ""))
        self.rex.asked.clear()
        self.assertEqual(self.back(), (0, ""))
        self.assertNotIn(("client.perform", "client.window.new"), self.rex.asked)

    def test_one_you_closed_after_they_were_back_stays_closed(self):
        self.three()
        self.rex.restarts()
        self.back()
        self.rex.windows.pop()
        self.note()
        self.assertEqual(self.back(), (0, ""))

    def test_a_second_restart_before_they_are_back_loses_none(self):
        before = self.three()
        for n in (2, 3):
            self.rex.restarts(app=500 + n, boot=f"boot-{n}")
            self.rex.opens("s:home", "t:3", self.A)
            self.note()
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(self.rex.shown(), before)

    def test_ones_you_worked_without_for_long_are_not_brought_up_later(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.note()
        self.rex.now += terms.REX_STILL_WANTED + 1
        self.rex.restarts(boot="boot-3")
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(self.rex.shown(), [("s:home", "t:3", self.A)])

    def test_a_new_window_that_stays_behind_gets_no_tab(self):
        # the tab would replace what the window in front shows
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3")
        self.rex.stays_behind = True
        opened, why = self.back()
        self.assertEqual(opened, 0)
        self.assertIn("front", why)
        self.assertNotIn(("client.perform", "session.select"), self.rex.asked)

    def test_no_new_window_ends_it_and_says_so(self):
        self.three()
        self.rex.restarts()
        self.rex.no_window = True
        self.assertEqual(self.back(), (0, "Rex opened no new window"))
        self.rex.no_window = False                              # and they are still wanted
        self.assertEqual(self.back(), (3, ""))

    def test_a_session_that_is_gone_is_named_and_the_others_open(self):
        self.three()
        self.rex.restarts()
        del self.rex.sessions["s:home"]
        opened, why = self.back()
        self.assertEqual((opened, why), (2, "not in Rex any more: home"))
        self.assertEqual(self.back(), (0, ""))                  # said once

    def test_a_tab_that_is_gone_leaves_its_session(self):
        self.three()
        self.rex.restarts()
        del self.rex.sessions["s:work"][1]["t:2"]
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual([w[:2] for w in self.rex.shown()], [("s:home", "t:3"), ("s:work", "t:1")])

    def test_two_windows_on_one_tab_come_back_as_one(self):
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:home", "t:3", self.B)
        self.note()
        self.rex.restarts()
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(self.rex.shown(), [("s:home", "t:3", self.B)])

    def test_why_not_in_words(self):
        self.three()
        self.rex.restarts()
        with mock.patch.object(self.rex, "permitted", False):
            self.assertIn("Accessibility", self.back()[1])
        with mock.patch.object(self.rex, "refuses", {"session.refresh": "Rex refused - turn on Remote Control"}):
            self.assertEqual(self.back(), (0, "Rex refused - turn on Remote Control"))
        self.assertEqual(self.rex.shown(), [])

    def test_a_place_on_no_screen_now_goes_to_the_nearest(self):
        self.rex.opens("s:home", "t:3", (4000, 100, 2000, 1900))
        self.note()
        self.rex.restarts()
        self.rex.screens = [(0, 0, 1500, 1000), (0, 1000, 800, 600)]
        self.back()
        self.assertEqual(self.rex.shown()[0][2], (0, 0, 1500, 1000))

    def test_a_width_rex_does_not_take_is_no_failure(self):
        self.three()
        self.rex.restarts()
        self.rex.least_width = 1178
        self.assertEqual(self.back(), (3, ""))
        self.assertEqual({w[2][2] for w in self.rex.shown()}, {1178})

    def test_nothing_was_noted(self):
        self.assertEqual(self.back(), (0, ""))
        self.assertEqual([a for a in self.rex.asked if a[0] == "client.perform"], [])

    def test_how_many_are_missing_for_the_list(self):
        self.three()
        self.assertEqual(terms.REX.windows_missing(), 0)
        self.rex.restarts()
        self.rex.opens("s:home", "t:3")
        self.note()
        self.assertEqual(terms.REX.windows_missing(), 2)
        self.back()
        self.assertEqual(terms.REX.windows_missing(), 0)


    def bare(self):
        """Three windows on tabs that have no title once Rex is back, and it opened none."""
        self.rex.sessions["s:work"] = ("work", {f"t:{n}": f"name {n}" for n in range(1, 7)})
        for n in (3, 4, 5):
            self.rex.opens("s:work", f"t:{n}", (n, n, 300, 400))
        self.note()
        for tab in self.rex.sessions["s:work"][1]:
            self.rex.sessions["s:work"][1][tab] = ""
        self.rex.restarts()
        return ["t:3", "t:4", "t:5"]

    def test_what_was_opened_is_noted_as_that_with_no_title_too(self):
        tabs = self.bare()
        for n in (3, 4):
            self.assertEqual(self.back(), (3, ""))
            self.assertEqual([w[1] for w in self.rex.shown()], tabs)
            self.note()
            self.rex.restarts(boot=f"boot-{n}")

    def test_after_a_stop_half_way_only_the_rest_is_opened(self):
        tabs = self.bare()
        self.rex.windows_left = 2
        self.assertEqual(self.back(), (2, "Rex opened no new window"))
        self.rex.windows_left = 9
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), tabs)

    def test_a_restart_each_day_does_not_keep_them_for_ever(self):
        self.three()
        for day in range(6):
            self.rex.restarts(boot=f"day {day}")
            self.rex.opens("s:home", "t:3", self.A)
            self.note()
            self.rex.now += 86400.0
        self.assertEqual((terms.REX.windows_missing(), self.back()), (0, (0, "")))

    def test_one_that_was_back_and_you_closed_stays_closed_while_another_is_missing(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:work", "t:1", self.B)
        self.note()
        self.rex.windows.pop(0)
        self.note()
        self.note(after=terms.REX_WINDOW_GONE + 1)
        self.assertEqual(terms.REX.windows_missing(), 1)
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:2", "t:3"])

    def test_going_through_the_tabs_in_one_window_brings_no_other_back(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        for session, tab in (("s:work", "t:1"), ("s:work", "t:2")):
            self.note()
            self.rex.windows[0][1:3] = [session, tab]
        self.note()
        self.assertEqual(terms.REX.windows_missing(), 2)
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:1", "t:2", "t:3"])

    def test_once_all_were_back_another_tab_in_one_is_no_miss(self):
        for session, tab, _frame in self.three() and (self.rex.restarts() or self.three()):
            self.assertIn((session, tab), [w[:2] for w in self.noted()])
        self.rex.sessions["s:work"][1]["t:9"] = "new"
        self.rex.windows[1][2] = "t:9"
        self.note()
        self.assertEqual((terms.REX.windows_missing(), self.back()), (0, (0, "")))

    def test_the_window_rex_opens_is_one_of_them_whatever_you_go_to_in_it(self):
        self.rex.sessions["s:work"][1]["t:9"] = "new"
        for before, noted in ((1, False), (1, True), (2, False), (2, True), (3, True)):
            with self.subTest(before=before, noted=noted):
                self.rex.restarts(boot=f"of {before} {noted}")
                with contextlib.suppress(OSError):
                    os.unlink(self.file)
                self.three()
                del self.rex.windows[before:]
                self.note()
                self.note(after=terms.REX_WINDOW_GONE + 1)
                was = {w[1] for w in self.noted()}
                self.rex.restarts(boot=f"after {before} {noted}")
                self.rex.opens("s:work", "t:2", self.C)
                if noted:
                    self.note()
                self.rex.windows[0][1:3] = ["s:work", "t:9"]
                self.note()
                self.assertEqual(terms.REX.windows_missing(), before - 1)
                self.assertEqual(self.back(), (before - 1, ""))
                self.assertEqual(len(self.rex.windows), before)
                if noted:                       # else nobody knows which of them it was
                    self.assertEqual({w[1] for w in self.rex.shown()}, was - {"t:2"} | {"t:9"})

    def test_a_second_window_on_the_same_tab_costs_none_of_them(self):
        for noted in (True, False):
            for front in (0, 1):
                with self.subTest(noted=noted, front=front):
                    self.rex.restarts(boot=f"of {noted} {front}")
                    with contextlib.suppress(OSError):
                        os.unlink(self.file)
                    self.three()
                    self.rex.restarts(boot=f"after {noted} {front}")
                    self.rex.opens("s:home", "t:3", self.A)
                    if noted:
                        self.note()
                    self.rex.opens("s:home", "t:3", self.B)
                    self.rex.bring_up(101 + front)
                    if noted:
                        self.note()
                    self.assertEqual(self.back(), (2, ""))
                    self.assertEqual({w[1] for w in self.rex.shown()}, {"t:1", "t:2", "t:3"})

    def test_another_window_that_you_open_costs_none_of_them(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.sessions["s:home"][1]["t:9"] = "new"
        self.rex.opens("s:home", "t:9")
        self.note()
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:1", "t:2", "t:3", "t:9"])

    def test_tabs_of_one_name_are_told_apart_when_the_command_runs(self):
        self.bare()
        self.rex.opens("s:work", "t:3")
        self.rex.front["s:work"] = "t:3"
        self.note()
        self.rex.windows[0][2] = self.rex.front["s:work"] = "t:4"
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:3", "t:4", "t:5"])

    def test_one_you_closed_stays_closed_after_the_next_restart_too(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:work", "t:1", self.B)         # and t:2 is still missing
        self.note()
        self.rex.windows.pop(0)
        self.note()
        self.note(after=terms.REX_WINDOW_GONE + 1)
        self.rex.restarts(boot="boot-3")
        self.rex.sessions["s:home"][1]["t:9"] = "new"
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:home", "t:9", self.B)         # it has the number of the one you closed
        self.note()
        self.assertEqual(terms.REX.windows_missing(), 1)
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:2", "t:3", "t:9"])

    def test_it_stands_for_one_of_its_own_session(self):
        self.rex.sessions["s:work"][1]["t:9"] = "new"
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.opens("s:work", "t:1", self.B)
        self.note()
        self.rex.restarts()
        self.rex.opens("s:work", "t:9")
        self.assertEqual(self.back(), (1, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:3", "t:9"])

    def test_with_that_window_closed_no_other_stands_for_one(self):
        self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.rex.sessions["s:home"][1]["t:9"] = "new"
        self.rex.opens("s:home", "t:9")
        self.note()
        self.rex.windows.pop()
        self.note()
        self.note(after=terms.REX_WINDOW_GONE + 1)
        self.assertEqual(terms.REX.windows_missing(), 2)

    def test_a_book_that_cannot_be_written_stops_no_window(self):
        self.three()
        self.rex.restarts()
        with mock.patch.object(terms.os, "replace", side_effect=OSError(28, "full")):
            self.assertEqual(self.back(), (3, ""))

    def test_with_none_missing_the_app_is_not_asked(self):
        self.three()
        self.rex.refuses["client.list"] = "Rex could not do it (exit 1)"
        self.assertEqual(self.back(), (0, ""))
        self.rex.restarts()                                     # control
        self.assertEqual(self.back(), (0, "Rex could not do it (exit 1)"))

    def far(self):
        """After the restart Rex's one window is on another desktop, unnoted."""
        self.three()
        self.rex.restarts()
        number = self.rex.opens("s:home", "t:3", self.A)
        self.rex.away.add(number)
        return number

    def test_one_open_on_another_desktop_is_not_opened_twice(self):
        self.far()
        self.assertEqual(self.back(), (2, ""))
        self.assertEqual(sorted(w[1] for w in self.rex.shown()), ["t:1", "t:2", "t:3"])

    def test_the_list_does_not_count_that_one_and_looks_for_it_once(self):
        self.far()
        self.note()
        self.assertEqual((terms.REX.windows_missing(), self.rex.looked), (2, 1))
        self.note()
        self.assertEqual(self.rex.looked, 1)

    def test_with_all_there_no_other_desktop_is_looked_at(self):
        self.rex.away.add(self.rex.opens("s:home", "t:3"))
        self.note()
        self.assertEqual(self.rex.looked, 0)

    def test_a_window_that_was_there_never_gets_another_tab(self):
        # it comes into view as the desktop changes, just when a new one is due
        self.rex.surprise, self.rex.no_window = self.far(), True
        self.assertEqual(self.back(), (0, "Rex opened no new window"))
        self.assertEqual(self.rex.shown(), [("s:home", "t:3", self.A)])

    def test_the_window_server_that_does_not_answer_stops_it(self):
        self.three()
        self.rex.restarts()
        testkit.patch(self, terms, "_frames", lambda pid: None)
        opened, why = self.back()
        self.assertEqual((opened, self.rex.windows), (0, []))
        self.assertIn("macOS", why)

    def test_a_second_restart_the_day_after_loses_none(self):
        before = self.three()
        self.rex.restarts()
        self.rex.opens("s:home", "t:3", self.A)
        self.note()
        self.rex.now += 20 * 3600.0             # it was night
        self.rex.restarts(boot="boot-3")
        self.assertEqual(self.back(), (3, ""))
        self.assertEqual(self.rex.shown(), before)

    def test_the_list_says_it_for_days_and_the_command_still_works_after(self):
        self.three()
        self.rex.restarts()
        self.note()
        self.assertEqual(terms.REX.windows_missing(), 3)
        self.rex.now += terms.REX_STILL_WANTED + 1
        self.assertEqual(terms.REX.windows_missing(), 0)
        self.assertEqual(self.back(), (3, ""))

    def test_once_they_were_all_there_closing_one_is_your_choice(self):
        # you opened them again yourself, or a later Rex does
        self.three()
        self.rex.restarts()
        for session, tab in (("s:home", "t:3"), ("s:work", "t:1"), ("s:work", "t:2")):
            self.rex.opens(session, tab)
        self.note()
        self.rex.windows.pop()
        self.note()
        self.note(after=terms.REX_WINDOW_GONE + 1)
        self.assertEqual((terms.REX.windows_missing(), self.back()), (0, (0, "")))

    def test_the_scan_s_note_of_the_tabs_notes_the_windows_too(self):
        self.rex.opens("s:work", "t:1")
        testkit.patch(self, terms, "app_snapshot", lambda *a, **k: "")
        testkit.patch(self, terms, "parse_procs", lambda _text: {self.rex.app: ("", os.getuid(), "Rex")})
        terms.REX.note_tabs(5.0)
        self.assertEqual([w[:2] for w in self.noted()], [("s:work", "t:1")])


class TestRestoreOpenBringsTheWindowsToo(RexCase):
    def restore(self, *argv, rc=0):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(runner, "restore", lambda argv: print("sessions") or rc), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.restore_all(list(argv))
        return code, out.getvalue(), err.getvalue()

    def before_a_restart(self):
        self.rex.opens("s:home", "t:3")
        self.rex.opens("s:work", "t:1")
        self.note()
        self.rex.restarts()

    def test_with_open_they_are_back_after_the_sessions(self):
        self.before_a_restart()                 # and no list ran since
        self.assertEqual(self.restore("--open"), (0, "sessions\nopened 2 Rex window(s) again\n", ""))
        self.assertEqual(len(self.rex.windows), 2)

    def test_the_sessions_code_stands_and_a_miss_is_said(self):
        self.before_a_restart()
        self.rex.no_window = True
        self.assertEqual(self.restore("--open", rc=2)[2], "")   # wrong words: nothing is done
        code, out, err = self.restore("--open", rc=4)
        self.assertEqual((code, out, err), (4, "sessions\n", "ccwho restore: Rex opened no new window\n"))
        self.assertEqual(self.restore("--open")[0], 1)

    def test_why_not_is_said_with_no_permission_too(self):
        self.before_a_restart()
        self.rex.permitted = False
        code, out, err = self.restore("--open")
        self.assertEqual((code, out), (1, "sessions\n"))
        self.assertIn("Accessibility", err)

    def test_however_late_you_ask(self):
        self.before_a_restart()
        self.note()
        self.rex.now += terms.REX_STILL_WANTED + 1
        self.assertEqual(self.restore("--open")[1], "sessions\nopened 2 Rex window(s) again\n")

    def test_no_other_mode_moves_a_window(self):
        self.before_a_restart()
        for argv in ((), ("--check",), ("--list",), ("--from", "--open")):        # that one is a path
            self.assertEqual(self.restore(*argv), (0, "sessions\n", ""))
        self.assertEqual(self.rex.windows, [])

    def test_with_none_missing_or_none_noted_or_no_rex_it_says_nothing(self):
        self.assertEqual(self.restore("--open"), (0, "sessions\n", ""))
        self.assertEqual(self.rex.asked, [])                    # who has no Rex pays nothing
        self.rex.opens("s:home", "t:3")
        self.note()
        self.assertEqual(self.restore("--open"), (0, "sessions\n", ""))
        testkit.patch(self, terms.REX, "_processes", lambda end: ({}, []))
        self.assertEqual(self.restore("--open"), (0, "sessions\n", ""))


class TestTheCommand(unittest.TestCase):
    def test_no_other_test_opens_a_window_of_the_real_rex(self):
        with mock.patch.object(engine.terms.REX, "windows_back", side_effect=AssertionError("the real one")):
            self.assertEqual(runner.rex_windows_back(), (0, ""))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.restore(["--windows"]), 0)

    def run_it(self, says, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(runner, "rex_windows_back", lambda *a: says), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = runner.restore(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_what_it_did_in_words_and_its_exit_code(self):
        self.assertEqual(self.run_it((3, ""), "--windows"), (0, "opened 3 Rex window(s) again\n", ""))
        self.assertEqual(self.run_it((0, ""), "--windows"), (0, "no Rex window to open again\n", ""))
        self.assertEqual(self.run_it((0, "Rex is not open"), "--windows"), (1, "", "ccwho restore: Rex is not open\n"))
        rc, out, err = self.run_it((2, "Rex opened no new window"), "--windows")
        self.assertEqual((rc, out, err), (1, "opened 2 Rex window(s) again\n", "ccwho restore: Rex opened no new window\n"))

    def test_one_mode_at_a_time(self):
        for other in ("--open", "--check", "--list"):
            self.assertEqual(self.run_it((1, ""), "--windows", other)[0], 2)
        self.assertEqual(self.run_it((1, ""), "--windows", "--from", "x")[0], 2)

    def test_the_command_line_runs_the_one_with_the_windows(self):
        # what it runs is only looked at: a wrong one would open real windows
        ran = []
        with mock.patch.object(runner, "_interruptible", lambda *a: ran.append(a) or 0):
            runner.main(["restore", "--open"])
        self.assertEqual(ran, [(runner.restore_all, ["--open"], "restore")])

    def test_the_dispatcher_knows_it(self):
        self.assertIn("--windows", runner.COMMAND_TAKES["restore"][0])
        self.assertIn("ccwho restore --windows", runner.COMMAND_TAKES["restore"][3])


if __name__ == "__main__":
    unittest.main()
