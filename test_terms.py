"""ccwho_terms: the terminal apps ccwho talks to, one backend each, and the one
gate every background Apple Event goes through.

These tests never reach a real app: every ask is faked at ccwho_terms.ask, or
at the osascript the gate would start.
"""
from __future__ import annotations

import ast
import contextlib
import ctypes
import fcntl
import functools
import itertools
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from unittest import mock

import ccwho_engine as engine
import testkit


def _unguarded(*a, **k):
    raise AssertionError("a test reached a real terminal app through ccwho_terms.ask")


class _Live:
    """The terminal module the engine uses NOW: a hot reload swaps it in
    sys.modules, and a guard put on the old one guards nothing."""

    def __getattr__(self, name):
        return getattr(engine.terms, name)

    def __setattr__(self, name, value):
        setattr(engine.terms, name, value)


terms = _Live()
REAL_ASK = None       # the live module's own gate, taken in setUpModule


def setUpModule():
    global REAL_ASK
    REAL_ASK = testkit.fresh_terms(engine).ask
    terms.ask = _unguarded


def tearDownModule():
    testkit.fresh_terms(engine)                 # no guard or fake of ours stays on it


class TestTheTerminalModuleStandsAlone(unittest.TestCase):
    """ccwho_terms is a rule module: the engine imports it, never the other
    way round, and a hot reload re-reads it before the engine."""

    def test_it_imports_only_rule_modules_re_read_before_it(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ccwho_terms.py")
        with open(path) as fh:
            tree = ast.parse(fh.read())
        names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        self.assertTrue(names, "the scan found no import at all")          # control
        order = list(engine.RELOAD_FIRST)
        before = order[:order.index("ccwho_terms")]
        self.assertEqual([n for n in names if n.startswith("ccwho") and n not in before], [])

    def test_a_reload_rereads_it_before_the_engine(self):
        self.assertIn("ccwho_terms", engine.RELOAD_FIRST)


class TestITerm2KeepsItsGateFiles(unittest.TestCase):
    """The lock is what keeps one background ask in flight across processes. A
    ccwho still running the code from before this move uses iterm-ae.lock: a
    new name would let both send at once."""

    def test_the_lock_and_state_keep_their_names(self):
        for part in ("lock", "json", "out", "err", "status"):
            self.assertEqual(terms._gate_path(terms.ITERM2, part),
                             os.path.join(terms.STATE_DIR, "iterm-ae." + part))

    def test_the_state_dir_is_ccwho_s_cache(self):
        self.assertEqual(terms.STATE_DIR, os.path.expanduser("~/.cache/ccwho"))


class TestEveryBackgroundAskGoesThroughTheGate(unittest.TestCase):
    """terms.ask is the one place a background Apple Event starts. Tab names and
    panes reach an app only through it - so a guard there covers them all."""

    def setUp(self):
        self.seen = []
        testkit.patch(self, engine.terms, "ask", lambda args, **k: self.seen.append((args, k)) or None)

    def test_tab_names_are_asked_through_it(self):
        self.assertIsNone(terms.ITERM2.titles())
        self.assertEqual(len(self.seen), 1)
        self.assertIs(self.seen[0][1]["app"], terms.ITERM2)

    def test_panes_are_asked_through_it(self):
        self.assertIsNone(terms.ITERM2.panes())
        self.assertEqual(len(self.seen), 1)
        self.assertIs(self.seen[0][1]["app"], terms.ITERM2)

    def test_the_guard_is_what_stops_it(self):                          # control
        # without the fake, the real ask would start osascript: here a fake
        # Popen records it instead, so the fake above is what kept it out
        started = []
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        live = engine.terms
        testkit.patch(self, live, "ask", REAL_ASK)
        testkit.patch(self, live, "app_snapshot",
                      lambda: "  PID   UID UCOMM\n  100   %d iTerm2\n" % os.getuid())
        testkit.patch(self, live, "STATE_DIR", tmp)

        def popen(*a, **k):
            started.append(a[0])
            raise OSError("not starting anything in a test")
        testkit.patch(self, subprocess, "Popen", popen)
        terms.ITERM2.titles()
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][3], terms.OSASCRIPT)
        # and the gate it went through kept its state where the test put it:
        # a misnamed STATE_DIR would have used the real ~/.cache/ccwho
        self.assertTrue(os.path.exists(os.path.join(tmp, "iterm-ae.json")), os.listdir(tmp))


class TestWhoShowsATty(unittest.TestCase):
    """A tty belongs to an app when its first process was started by that app
    of ours, or by its daemon - read from ps alone, no Apple Event."""

    ME = os.getuid()

    def procs(self, *rows):
        return "  PID TT       UID UCOMM\n" + "".join(
            "%5d %-8s %5d %s\n" % (pid, tty, uid, name) for pid, tty, uid, name in rows)

    def ps(self, *rows):
        return "  PID  PPID COMMAND\n" + "".join("%5d %5d %s\n" % r for r in rows)

    def test_a_pane_of_the_iterm2_daemon_is_iterm2_s(self):
        p = self.procs((100, "??", self.ME, "iTerm2"), (200, "??", self.ME, "iTermServer-3.7."),
                       (300, "ttys024", 0, "login"))
        out = self.ps((100, 1, "/Applications/iTerm.app/Contents/MacOS/iTerm2"),
                      (200, 1, "iTermServer-3.7.3 /sock"), (300, 200, "/usr/bin/login -fpl me"))
        self.assertEqual(terms.owners(out, p), {"ttys024": 300})
        self.assertEqual(terms.ITERM2.ttys(out, p), {"ttys024"})

    def test_another_user_s_iterm2_owns_nothing(self):                  # control
        p = self.procs((100, "??", self.ME + 1, "iTerm2"), (300, "ttys024", 0, "login"))
        out = self.ps((100, 1, "iTerm2"), (300, 100, "login"))
        self.assertEqual(terms.owners(out, p), {})
        self.assertIsNone(terms.ITERM2.ttys(out, p))


    def test_a_pid_listed_twice_counts_by_either_row(self):
        # the engine's own ps rows (the parser both share): a second row for one
        # pid is not a second parent
        p = self.procs((100, "??", self.ME, "iTerm2"), (200, "??", self.ME, "iTermServer-3.7."),
                       (300, "ttys001", 0, "login"))
        for rows in (((300, 200, "login"), (300, 999, "login")),
                     ((300, 999, "login"), (300, 200, "login"))):     # a later row counts too
            out = self.ps((100, 1, "iTerm2"), (200, 1, "iTermServer-3.7.3"), *rows)
            self.assertEqual(terms.owners(out, p), {"ttys001": 300}, rows)



class TestAPatchPutsBackWhatItsObjectHeld(unittest.TestCase):
    """testkit.patch: a fake for one test, undone on the object it was put on -
    not on whatever the name leads to when the cleanup runs (a hot reload swaps
    ccwho_terms) - and to exactly what that object held (review 3 of slice 1:
    a restore that put back an app's method left a bound copy on the app)."""

    class App:
        def ask(self):
            return "the class's"

    def test_a_method_from_the_class_is_popped(self):
        app = self.App()
        undo = testkit.patch(self, app, "ask", lambda: "fake")
        self.assertEqual(app.ask(), "fake")
        undo()
        self.assertEqual(vars(app), {})
        self.assertEqual(app.ask(), "the class's")

    def test_a_guard_on_the_object_is_put_back(self):                  # control
        app = self.App()
        guard = app.ask = lambda: "guard"
        testkit.patch(self, app, "ask", lambda: "fake")()
        self.assertIs(vars(app)["ask"], guard)

    def test_a_module_attribute_is_put_back(self):
        import types
        mod = types.ModuleType("m")
        mod.STATE_DIR = "real"
        testkit.patch(self, mod, "STATE_DIR", "tmp")()
        self.assertEqual(mod.STATE_DIR, "real")

    def test_it_is_undone_on_its_own_object(self):
        import types
        holder, old, new = types.SimpleNamespace(), self.App(), self.App()
        holder.app = old
        undo = testkit.patch(self, holder.app, "ask", lambda: "fake")
        holder.app = new                                # what a reload does to the name
        undo()
        self.assertEqual((vars(old), vars(new)), ({}, {}))

    def test_a_name_the_object_does_not_have_is_refused(self):
        # a typo would put a fake nothing reads, and leave the real one on
        # (review 4 of slice 1): refused before anything is set
        app = self.App()
        with self.assertRaises(AttributeError):
            testkit.patch(self, app, "asks", lambda: "fake")
        self.assertEqual(vars(app), {})
        testkit.patch(self, app, "ask", lambda: "fake")                 # control

    def test_a_value_that_does_not_land_on_the_object_is_refused(self):
        # a proxy passes it on, a property keeps it elsewhere: the undo
        # could not find it - refused, and what was there is put back
        import types
        mod = types.ModuleType("m")
        mod.STATE_DIR = "real"

        class Proxy:
            def __getattr__(self, name):
                return getattr(mod, name)

            def __setattr__(self, name, value):
                setattr(mod, name, value)

        class Held:
            _v = "real"
            v = property(lambda self: self._v, lambda self, x: setattr(self, "_v", x))
        held = Held()
        for obj, name, before in ((Proxy(), "STATE_DIR", lambda: mod.STATE_DIR),
                                  (held, "v", lambda: held.v)):
            with self.assertRaises(TypeError):
                testkit.patch(self, obj, name, "tmp")
            self.assertEqual(before(), "real", name)

    def test_a_method_a_class_inherits_is_popped_from_it(self):
        class Sub(self.App):
            pass
        testkit.patch(self, Sub, "ask", lambda self: "fake")()
        self.assertNotIn("ask", vars(Sub))
        self.assertEqual(Sub().ask(), "the class's")

    def test_an_undo_after_a_later_patch_changes_nothing(self):
        app = self.App()
        guard = app.ask = lambda: "guard"
        first = testkit.patch(self, app, "ask", lambda: "fake1")
        testkit.patch(self, app, "ask", lambda: "fake2")
        with self.assertRaises(AssertionError):
            first()                                  # out of order: it would put back the guard
        self.doCleanups()                            # the later one, then the first (a no-op)
        self.assertIs(vars(app)["ask"], guard)

    def test_none_is_a_value_like_any_other(self):
        # None must not read as "not on the object" (review 5 of slice 1)
        import types
        mod = types.ModuleType("m")
        mod.STATE_DIR = "real"

        class Proxy:
            def __getattr__(self, name):
                return getattr(mod, name)

            def __setattr__(self, name, value):
                setattr(mod, name, value)
        with self.assertRaises(TypeError):
            testkit.patch(self, Proxy(), "STATE_DIR", None)
        self.assertEqual(mod.STATE_DIR, "real")
        testkit.patch(self, mod, "STATE_DIR", None)()                    # control
        self.assertEqual(mod.STATE_DIR, "real")

    def test_a_refused_patch_leaves_nothing_on_the_object(self):
        # refused before anything is set: no bound copy put back (review 5)
        app = self.App()

        class Proxy:
            def __getattr__(self, name):
                return getattr(app, name)

            def __setattr__(self, name, value):
                setattr(app, name, value)
        with self.assertRaises(TypeError):
            testkit.patch(self, Proxy(), "ask", lambda: "fake")
        self.assertEqual(vars(app), {})

    def test_an_undo_after_the_code_rebound_it_puts_the_original_back(self):
        # not a later patch: the code under test set it, or a tearDown
        # popped it - the original comes back all the same (review 5)
        app = self.App()
        guard = app.ask = lambda: "guard"
        undo = testkit.patch(self, app, "ask", lambda: "fake")
        app.ask = lambda: "set by the code"
        undo()
        self.assertIs(vars(app)["ask"], guard)
        undo = testkit.patch(self, app, "ask", lambda: "fake")
        del app.ask
        undo()
        self.assertIs(vars(app)["ask"], guard)

    def test_undo_twice_and_the_cleanup_do_nothing_more(self):
        app = self.App()
        undo = testkit.patch(self, app, "ask", lambda: "fake")
        undo()
        app.ask = later = lambda: "set after"
        undo()
        self.doCleanups()
        self.assertIs(vars(app)["ask"], later)


TERMINAL_APP = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"


class TestTerminalAppIsABackend(unittest.TestCase):
    """Terminal.app, read from ps like iTerm2: its tabs' first process is the
    `login` it starts. It has no daemon - its shells end with it."""

    ME = os.getuid()
    procs = TestWhoShowsATty.procs
    ps = TestWhoShowsATty.ps

    def tables(self, uid=None):
        uid = self.ME if uid is None else uid
        p = self.procs((400, "??", uid, "Terminal"), (401, "ttys050", 0, "login"),
                       (402, "ttys050", uid, "zsh"))
        out = self.ps((400, 1, TERMINAL_APP), (401, 400, "login -pf me"), (402, 401, "-zsh"))
        return out, p

    def test_its_tabs_are_its(self):
        out, p = self.tables()
        self.assertEqual(terms.TERMINAL.pids(p), [400])
        self.assertEqual(terms.TERMINAL.owners(out, p), {"ttys050": 401})
        self.assertEqual(terms.TERMINAL.ttys(out, p), {"ttys050"})
        self.assertEqual(terms.owners(out, p), {"ttys050": 401})

    def test_another_user_s_terminal_app_is_not_ours(self):              # control
        out, p = self.tables(uid=self.ME + 1)
        self.assertEqual(terms.TERMINAL.pids(p), [])
        self.assertIsNone(terms.TERMINAL.ttys(out, p))

    def test_each_app_s_panes_are_its_own(self):
        p = self.procs((100, "??", self.ME, "iTerm2"), (300, "ttys024", 0, "login"),
                       (400, "??", self.ME, "Terminal"), (401, "ttys050", 0, "login"))
        out = self.ps((100, 1, "iTerm2"), (300, 100, "login"), (400, 1, TERMINAL_APP),
                      (401, 400, "login"))
        self.assertEqual(terms.survey(out, p), {"iterm2": ({"ttys024": 300}, True),
                                                "terminal": ({"ttys050": 401}, True),
                                                "rex": ({}, False)})
        self.assertEqual(terms.owners(out, p), {"ttys024": 300, "ttys050": 401})

    def test_it_has_its_own_gate_files(self):
        self.assertEqual(terms._gate_path(terms.TERMINAL, "lock"),
                         os.path.join(terms.STATE_DIR, "terminal-ae.lock"))
        self.assertNotEqual(terms.TERMINAL.gate, terms.ITERM2.gate)

    def test_its_tab_names_come_from_the_custom_title_never_the_screen(self):
        script = terms.TERMINAL.titles_script()
        self.assertIn("custom title", script)
        self.assertNotIn("contents", script)        # a tab's contents is its screen text
        self.assertIn('tell application "Terminal"', script)
        self.assertEqual(terms.parse_titles("/dev/ttys050\t\u2733 fixing it\n\n"),
                         {"ttys050": "\u2733 fixing it"})


class TestRexIsABackend(unittest.TestCase):
    """Rex, read from ps. Measured 2026-12-26: its server (ucomm `rex`, no tty)
    starts each pane's first process - a `login`, or the command itself - and
    lives on when the app (ucomm `Rex`) quits. Its command line tool has the
    server's ucomm."""

    ME = os.getuid()
    procs = TestWhoShowsATty.procs
    ps = TestWhoShowsATty.ps

    def tables(self, uid=None, app=True):
        uid = self.ME if uid is None else uid
        rows = [(500, "??", uid, "rex"), (501, "ttys057", uid, "claude"),
                (502, "ttys058", 0, "login"), (503, "ttys058", uid, "zsh")]
        out = [(500, 1, "rex server run"), (501, 500, "claude"), (502, 500, "login"), (503, 502, "-zsh")]
        if app:
            rows.append((510, "??", uid, "Rex"))
            out.append((510, 1, "/Applications/Rex.app/Contents/MacOS/Rex"))
        return self.ps(*out), self.procs(*rows)

    def test_its_panes_are_what_its_server_started(self):
        out, p = self.tables()
        self.assertEqual(terms.REX.pids(p), [510])
        self.assertEqual(terms.REX.owners(out, p), {"ttys057": 501, "ttys058": 502})
        self.assertEqual(terms.owners(out, p), {"ttys057": 501, "ttys058": 502})

    def test_what_its_command_line_tool_starts_is_not_its(self):        # control
        # `rex` typed in an iTerm2 pane: same ucomm as the server, but on a tty
        p = self.procs((100, "??", self.ME, "iTerm2"), (300, "ttys024", 0, "login"),
                       (301, "ttys024", self.ME, "rex"), (302, "ttys024", self.ME, "ssh"))
        out = self.ps((100, 1, "iTerm2"), (300, 100, "login"), (301, 300, "rex hosts"), (302, 301, "ssh"))
        self.assertEqual(terms.REX.owners(out, p), {})
        self.assertEqual(terms.owners(out, p), {"ttys024": 300})

    def test_another_user_s_rex_is_not_ours(self):                      # control
        out, p = self.tables(uid=self.ME + 1)
        self.assertEqual(terms.REX.pids(p), [])
        self.assertEqual(terms.REX.owners(out, p), {})

    def test_with_the_app_shut_its_panes_are_known_and_it_does_not_run(self):
        # the engine reads this as "could not tell", never "no window" (blind)
        out, p = self.tables(app=False)
        self.assertEqual(terms.survey(out, p)["rex"], ({"ttys057": 501, "ttys058": 502}, False))
        self.assertTrue(terms.REX.shells_outlive_it)

    def test_a_row_names_it(self):
        self.assertIs(terms.app_of({"terminal": "rex"}), terms.REX)

    def test_it_is_sent_no_apple_event_for_tab_names(self):
        testkit.patch(self, engine.terms, "ask", lambda *a, **k: self.fail("asked Rex by Apple Event"))
        self.assertEqual(terms.titles_cached({}, procs=self.tables()[1], apps=[terms.REX]), {})

    def test_a_new_window_opens_in_it_only_for_a_caller_that_can(self):
        # a list opened before keeps its old ccwho.py, which sends every app an
        # osascript: it never says `by_tool`, and is never given Rex
        p = self.tables()[1]
        here = {"TERM_PROGRAM": "rex"}
        self.assertIs(terms.default_app(here, lambda: p, lambda app: True, by_tool=True), terms.REX)
        self.assertIs(terms.default_app({}, lambda: p, lambda app: False, by_tool=True), terms.REX)   # it runs
        self.assertIs(terms.default_app(here, lambda: p, lambda app: True), terms.ITERM2)
        self.assertIs(terms.default_app({}, lambda: p, lambda app: False), terms.TERMINAL)
        self.assertIs(terms.REX.installed(), False)
        self.assertEqual(terms.REX.open_script([(None, "claude")]), "")

    def test_an_app_that_runs_before_it_in_the_order_is_first(self):     # control
        p = self.tables()[1] + self.procs((100, "??", self.ME, "iTerm2"))
        self.assertIs(terms.default_app({}, lambda: p, lambda app: True, by_tool=True), terms.ITERM2)

    def test_it_is_on_this_mac_when_the_app_is(self):
        # the app: its tool may be missing while it is replaced by a newer one,
        # and then a session of its is not to go elsewhere (review of phase 3)
        testkit.patch(self, engine.terms, "REX_CLI", "/nowhere/rex")
        with tempfile.TemporaryDirectory() as there:
            testkit.patch(self, engine.terms, "APP_PATHS", {"rex": [there]})
            self.assertIs(terms.REX.present(), True)
        for rc, out, says in ((0, "", False), (0, "/x/Rex.app\n", True), (1, "", None)):
            testkit.patch(self, subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, rc, out, ""))
            self.assertIs(terms.REX.present(), says)
        testkit.patch(self, terms.ITERM2, "installed", lambda: None)
        self.assertIsNone(terms.ITERM2.present())               # the others: as installed() says


class TestANewTabInRex(unittest.TestCase):
    """Rex makes the tab (its own New Tab: in the session it shows), and the line
    is typed into that tab's shell. Measured 2026-12-27 (app 1.0.2): New Tab
    while another app is in front opens a new window, with a new session; with
    the quick terminal in front it is `not_supported`, and nothing changes."""

    REFUSED = (1, "", "Turn on Remote Control in its Settings. (status=403 code=refused)")
    NOT_HERE = (1, "", "\"New Tab\" isn't available here right now. (status=400 code=not_supported)")

    def rex(self, new_tab=None, fail=None, opens=0, app=True, late=0, lost=None, comes=2):
        """A Rex behind another app, with one tab open: in front `comes` looks
        after `open`; its New Tab adds a tab after `late` looks."""
        fail = fail or {}
        world = self.world = {"blocks": {"session:s1": ["block:old"]}, "calls": [], "typed": [],
                              "due": None, "opened": False, "looks": 0}
        serial = iter(range(1, 99))

        def add(session):
            block = f"block:n{next(serial)}"
            world["blocks"].setdefault(session, []).append(block)
            return block

        def answer(method, args):
            if method == "session.list":
                if world["due"] is not None:
                    world["due"] -= 1
                    if world["due"] < 0:
                        world["due"] = None
                        add(world["where"])
                return {"sessions": [{"session_id": sid, "label": sid} for sid in world["blocks"]]
                        + ([{"session_id": lost}] if lost else [])}
            if method == "session.list_blocks":
                return {"blocks": [{"block_id": b, "window_id": "window:" + b,
                                    "creator_name": "com.superlogical.terminal"}
                                   for b in world["blocks"].get(args["session_id"], [])]}
            if method == "client.list":
                return {"clients": [TestAJumpToARexPane.PHONE] + ([TestAJumpToARexPane.MAC] if app else [])}
            if method == "client.perform" and args["action"] == "client.tab.new":
                world["due"] = late
                world["where"] = ("session:s1" if world["opened"] and world["looks"] >= comes
                                  else "session:in-a-new-window")
            if method == "session.create":
                block = add("session:new")
                return {"session_id": "session:new", "initial_windows": [
                    {"window_id": "window:" + block, "block_ids": [block]}]}
            if method == "session.new_window":
                block = add(args["session_id"])
                return {"window_id": "window:" + block, "block_ids": [block]}
            if method == "block.method":
                world["typed"].append((args["session_id"], args["block_id"], args["args"]["data"]))
            return {}

        def run(argv, **kw):
            self.assertIsNotNone(kw.get("timeout"), argv)
            if argv[0] == "ps":
                return ps_says(argv, 0, TestAJumpToARexPane.PS)
            if argv[0] == "open":
                world["calls"].append(("open", argv[1:]))
                world["opened"] = not opens
                return subprocess.CompletedProcess(argv, opens, "", "")
            if argv[:2] == ["lsappinfo", "front"]:
                world["looks"] += world["opened"]
                return subprocess.CompletedProcess(argv, 0, "ASN:0x0-0x1:\n", "")
            if argv[0] == "lsappinfo":
                pid = 510 if world["opened"] and world["looks"] >= comes else 77
                return subprocess.CompletedProcess(argv, 0, f"\n    bundleID=[ NULL ]\n    pid = {pid} type=1\n", "")
            at = argv.index("call")
            method, args = argv[at + 1], json.loads(argv[at + 2])
            world["calls"].append((method, args))
            key = args.get("action", method)
            bad = new_tab if key == "client.tab.new" and new_tab else fail.get(key) or fail.get(
                (method, args.get("session_id")))
            if isinstance(bad, BaseException):
                raise bad
            if bad:
                return subprocess.CompletedProcess(argv, *bad)
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer(method, args)), "")
        testkit.patch(self, subprocess, "run", run)
        testkit.patch(self, engine.terms, "REX_CLI", "/fake/rex")
        testkit.patch(self, engine.terms, "tty_names", lambda: {f"16/{n}": f"ttys{n:03d}" for n in range(100)})
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.3)
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        testkit.patch(self, engine.terms, "STATE_DIR", state.name)

    def did(self, *names):
        return [c for c in self.world["calls"] if c[0] in names]

    def test_the_line_goes_into_the_new_tab(self):
        for late in (0, 2):                                     # the app adds it a moment later
            with self.subTest(late=late):
                self.rex(late=late)
                self.assertEqual(terms.open_window(terms.REX, "claude attach 'x y'; id", 5.0), "")
                self.assertEqual(self.world["typed"],
                                 [("session:s1", "block:n1", "claude attach 'x y'; id\n")])
                self.assertEqual(self.did("open"), [("open", ["-b", "com.superlogical.rex"])])
                self.assertEqual(self.did("session.create"), [])

    def test_with_the_quick_terminal_in_front_it_is_a_new_session_shown(self):
        self.rex(new_tab=self.NOT_HERE)
        self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), "")
        self.assertEqual(self.world["typed"], [("session:new", "block:n1", "claude\n")])
        shown = [a["args"] for m, a in self.did("client.perform") if a["action"] == "session.select"]
        self.assertEqual(shown, [{"session_id": "session:new", "window_id": "window:block:n1"}])

    def test_what_it_refuses_types_nothing(self):
        for name, kw, says in (
                ("the setting", {"new_tab": self.REFUSED},
                 "Rex refused - turn on Remote Control in Rex: Settings > General"),
                ("no answer", {"new_tab": subprocess.TimeoutExpired("rex", 1)}, "Rex did not answer in 5s"),
                ("the app is shut", {"app": False}, "Rex is not open - open it, then try again"),
                ("no server", {"fail": {"client.list": (4, "", "")}}, "Rex's server did not answer (exit 4)"),
                ("no tab came", {"late": 10 ** 6}, "Rex opened no new tab"),
                # a tab in a session that was not read before is not known to be new
                ("one session not read", {"lost": "session:x", "fail": {
                    ("session.list_blocks", "session:x"): (1, "", "")}}, "Rex could not do it (exit 1)")):
            with self.subTest(name):
                self.rex(**kw)
                self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), says)
                self.assertEqual((self.world["typed"], self.did("session.create")), ([], []))

    def test_what_can_be_refused_is_asked_before_the_screen_moves(self):
        for kw in ({"fail": {"session.refresh": self.REFUSED}, "new_tab": self.REFUSED}, {"app": False}):
            self.rex(**kw)
            self.assertNotEqual(terms.open_window(terms.REX, "claude", 5.0), "")
            self.assertEqual((self.did("open"), self.world["typed"]), ([], []))
        # control: what it only has no place for says nothing of a tab
        self.rex(fail={"session.refresh": self.NOT_HERE})
        self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), "")

    def test_a_session_closed_meanwhile_does_not_stop_it(self):         # control
        self.rex(lost="session:x", fail={("session.list_blocks", "session:x"): (3, "", "")})
        self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), "")

    def test_many_tabs_share_one_session(self):
        self.rex()
        tabs, trouble = terms.REX.tabs(3, 5.0)
        self.assertEqual((tabs, trouble), ([("session:s1", f"block:n{i}") for i in (1, 2, 3)], ""))
        self.assertEqual([a["focus"] for _m, a in self.did("session.new_window")], [False, False])

    def test_the_tabs_it_made_count_when_one_more_fails(self):
        self.rex(fail={"session.new_window": (1, "", "x")})
        self.assertEqual(terms.REX.tabs(3, 5.0), ([("session:s1", "block:n1")], "Rex could not do it (exit 1)"))

    def test_two_opens_at_once_type_into_a_tab_each(self):
        # one took the other's tab for its own: a resume line typed into a
        # running claude, and both said they had opened (review of phase 3)
        for gap in (0.0, 0.05, 0.15, 0.25):
            with self.subTest(gap=gap):
                self.rex()
                blocks, due, lock = {"block:old"}, [], threading.Lock()
                typed = []

                def call(end, method, args=None):
                    time.sleep(0.01)
                    with lock:
                        for when, block in [d for d in due if d[0] <= time.monotonic()]:
                            blocks.add(block)
                        if method == "client.perform" and args["action"] == "client.tab.new":
                            due.append((time.monotonic() + 0.2, f"block:n{len(due)}"))
                        if method == "block.method":
                            typed.append((args["block_id"], args["args"]["data"]))
                        return {"sessions": [{"session_id": "session:s1"}],
                                "blocks": [{"block_id": b, "window_id": "w", "creator_name":
                                            "com.superlogical.terminal"} for b in sorted(blocks)],
                                "clients": [TestAJumpToARexPane.MAC]}
                testkit.patch(self, terms.REX, "_call", call)
                testkit.patch(self, engine.terms, "REX_TAB_WAIT", 2.0)
                said = {}

                def go(name):
                    said[name] = terms.open_window(terms.REX, name, 10.0)
                threads = [threading.Thread(target=go, args=(n,)) for n in ("a", "b")]
                threads[0].start()
                time.sleep(gap)
                threads[1].start()
                for t in threads:
                    t.join(12)
                self.assertEqual(said, {"a": "", "b": ""})
                self.assertEqual(sorted(line for _b, line in typed), ["a\n", "b\n"])
                self.assertEqual(len({b for b, _line in typed}), 2, typed)

    def test_an_open_during_a_restore_gets_a_tab_of_its_own(self):
        # a restore's later tabs are made one by one, with the lock let go: an
        # open that waited took one of them for its own (review 2 of phase 3)
        for count in (6, 10):
            with self.subTest(count=count):
                self.rex()
                blocks, due, lock, serial = {"block:old"}, [], threading.Lock(), iter(range(99))

                def call(end, method, args=None):
                    time.sleep(0.01)
                    with lock:
                        for _when, block in [d for d in due if d[0] <= time.monotonic()]:
                            blocks.add(block)
                        if method == "client.perform" and args["action"] == "client.tab.new":
                            due.append((time.monotonic() + 0.1, f"block:t{next(serial)}"))
                        if method == "session.new_window":
                            blocks.add(f"block:w{next(serial)}")
                            return {"block_ids": [f"block:w{max(int(b[7:]) for b in blocks if b[6] == 'w')}"]}
                        return {"sessions": [{"session_id": "session:s1"}],
                                "blocks": [{"block_id": b, "window_id": "w", "creator_name":
                                            "com.superlogical.terminal"} for b in sorted(blocks)],
                                "clients": [TestAJumpToARexPane.MAC]}
                testkit.patch(self, terms.REX, "_call", call)
                testkit.patch(self, engine.terms, "REX_TAB_WAIT", 2.0)
                got = {}
                threads = [threading.Thread(target=lambda n=n: got.update({n: terms.REX.tabs(n, 10.0)}))
                           for n in (count, 1)]
                threads[0].start()
                time.sleep(0.05)
                threads[1].start()
                for t in threads:
                    t.join(12)
                self.assertEqual([trouble for _tabs, trouble in got.values()], ["", ""])
                every = [b for tabs, _t in got.values() for _s, b in tabs]
                self.assertEqual((len(every), len(set(every))), (count + 1, count + 1))

    def test_a_new_session_too_slow_to_show_is_closed(self):
        self.rex(new_tab=self.NOT_HERE)
        real, asked = terms.REX._call, []

        def call(end, method, args=None):
            if method == "client.perform" and args["action"] == "session.select":
                time.sleep(max(0.0, end - time.monotonic()))                # it uses up all of it
                raise subprocess.TimeoutExpired("rex", 1)
            asked.append(method)
            return real(end, method, args)
        testkit.patch(self, terms.REX, "_call", call)
        self.assertEqual(terms.open_window(terms.REX, "claude", 0.5), "Rex did not answer in 0.5s")
        self.assertEqual(self.did("session.destroy"), [("session.destroy", {"session_id": "session:new"})])

    def test_another_open_that_never_ends_does_not_hang_it(self):
        self.rex()
        with terms.REX._one_tab_at_a_time(time.monotonic() + 1):
            began = time.monotonic()
            self.assertEqual(terms.open_window(terms.REX, "claude", 0.3),
                             "another ccwho is opening a tab in Rex - try again")
            self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(self.world["typed"], [])

    def test_a_tab_you_opened_too_is_not_guessed_at(self):
        self.rex()
        both = iter([{}, {"block:x": "s", "block:y": "s"}])
        testkit.patch(self, terms.REX, "_terminals", lambda end: next(both))
        self.assertEqual(terms.open_window(terms.REX, "claude", 5.0),
                         "two tabs opened in Rex at once - try again")
        self.assertEqual(self.world["typed"], [])

    def test_a_new_session_it_cannot_show_is_closed(self):
        self.rex(new_tab=self.NOT_HERE, fail={"session.select": (1, "", "x")})
        self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), "Rex could not do it (exit 1)")
        self.assertEqual(self.did("session.destroy"), [("session.destroy", {"session_id": "session:new"})])
        self.assertEqual(self.world["typed"], [])

    def test_no_tab_is_asked_for_until_rex_is_in_front(self):
        # it would be a new window
        for kw, says in (({"opens": 1}, "macOS did not bring Rex to the front (open exit 1)"),
                         ({"comes": 10 ** 6}, "macOS did not bring Rex to the front")):
            with self.subTest(says):
                self.rex(**kw)
                self.assertEqual(terms.open_window(terms.REX, "claude", 5.0), says)
                self.assertNotIn("client.tab.new", [a["action"] for _m, a in self.did("client.perform")])
                self.assertEqual(self.world["typed"], [])


class TestRexResumesItsOwn(unittest.TestCase):
    """After a start Rex resumes the Claude Code sessions its panes ran. Measured
    2026-12-27 (server 1.0.1) after a stop and after a kill: 4 s until `claude`
    runs, and until then nothing Rex or ps says shows that it will."""

    def said(self, rc=0, out="", now=1_800_000_000.0, saved=True, tool=__file__, seen_at=None):
        testkit.patch(self, engine.terms, "REX_CLI", tool)
        testkit.patch(self, engine.terms, "time", mock.Mock(wraps=time, monotonic=lambda: 0.0,
                                                              time=lambda: now))
        if isinstance(rc, BaseException):
            testkit.patch(self, subprocess, "run", mock.Mock(side_effect=rc))
        else:
            testkit.patch(self, subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, rc, out, ""))
        return terms.REX.resuming(saved, seen_at)

    def test_not_while_it_starts(self):
        # 1800000000 is 2027-01-15T08:00:00Z
        for started, says in (("2027-01-15T07:59:48.288896Z", "Rex started 12 s ago and may resume it itself"
                                                              " - try again in 48 s"),
                              ("2027-01-15T08:00:05Z", "Rex started 0 s ago and may resume it itself"
                                                       " - try again in 60 s"),        # a clock set back
                              ("2027-01-15T07:59:00Z", ""), ("2027-01-14T07:59:00.1Z", "")):
            with self.subTest(started):
                self.assertEqual(self.said(out=json.dumps({"started_at": started})), says)

    def test_not_before_it_runs(self):
        self.assertEqual(self.said(rc=4), "Rex does not run, and may resume it itself when it starts"
                                          " - open Rex, then try again in 60 s")

    def test_not_when_it_cannot_be_told(self):
        for rc, out, why in ((1, "", "Rex could not do it (exit 1)"), (0, "{}", "Rex said something ccwho cannot read"),
                             (0, '{"started_at": "soon"}', "Rex said something ccwho cannot read"),
                             (0, '{"started_at": 7}', "Rex said something ccwho cannot read"),
                             (subprocess.TimeoutExpired("rex", 5), "", "Rex did not answer in 5s")):
            with self.subTest(rc=rc, out=out):
                self.assertEqual(self.said(rc=rc, out=out), "could not tell whether Rex resumes it itself (" + why + ")")

    def test_one_not_known_to_be_its_own_waits_only_while_it_starts(self):
        # saved elsewhere, and moved to Rex since: Rex resumes that one too. But
        # a Rex that is shut, or stuck, does not stop who never uses it
        young = json.dumps({"started_at": "2027-01-15T07:59:48Z"})
        self.assertIn("try again in 48 s", self.said(out=young, saved=False))
        self.assertIn("try again in 48 s", terms.resuming(terms.ITERM2))
        for kw in ({"rc": 4}, {"rc": 1}, {"out": "{}"}, {"rc": subprocess.TimeoutExpired("rex", 5)},
                   {"out": json.dumps({"started_at": "2027-01-15T07:00:00Z"})}):
            self.assertEqual(self.said(saved=False, **kw), "", kw)
            self.assertEqual(terms.resuming(terms.TERMINAL), "", kw)
        self.said(rc=4)
        self.assertIn("open Rex", terms.resuming(terms.REX))

    def test_the_time_counts_to_when_the_list_was_read(self):
        # read 26 s after the start, resumed at 30 s, asked at 61 s: the list
        # does not have the session, and it runs (review 2 of phase 3)
        up_61 = json.dumps({"started_at": "2027-01-15T07:58:59Z"})
        for saved in (True, False):
            self.assertEqual(self.said(out=up_61, saved=saved, seen_at=1_800_000_000.0 - 35),
                             "Rex was starting when ccwho read which sessions run, and may resume it itself"
                             " - run it again")
            self.assertEqual(self.said(out=up_61, saved=saved, seen_at=1_800_000_000.0 - 1), "")
        self.assertIn("run it again", terms.resuming(terms.ITERM2, 1_800_000_000.0 - 35))

    def test_a_mac_with_no_rex_asks_nothing(self):                      # control
        testkit.patch(self, engine.terms, "REX_CLI", "/nowhere/rex")
        testkit.patch(self, subprocess, "run", lambda *a, **k: self.fail(f"ran {a}"))
        self.assertEqual(terms.resuming(terms.ITERM2), "")

    def test_its_tool_missing_is_not_told(self):
        self.assertEqual(self.said(rc=FileNotFoundError()), "could not tell whether Rex resumes it itself"
                                                            " (Rex's command line tool was not found)")

    def test_its_start_is_read_as_utc(self):
        old = os.environ.get("TZ")

        def back():
            os.environ.pop("TZ") if old is None else os.environ.update(TZ=old)
            time.tzset()
        self.addCleanup(back)
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        self.assertEqual(self.said(out=json.dumps({"started_at": "2027-01-15T07:59:00Z"})), "")
        self.assertIn("in 48 s", self.said(out=json.dumps({"started_at": "2027-01-15T07:59:48Z"})))

    def test_the_other_apps_resume_nothing(self):                       # control
        self.assertEqual((terms.ITERM2.resuming(True, 1.0), terms.TERMINAL.resuming(True, 1.0)), ("", ""))


class TestAnAppsWindowsAreCounted(unittest.TestCase):
    """By the window server, which needs no permission for it."""

    def test_only_the_app_s_own_and_only_its_ordinary_windows(self):
        testkit.patch(self, engine.terms, "_all_windows", lambda: [
            (510, 0, 1178, 818), (510, 0, 940, 1340), (77, 0, 800, 600),
            (510, 3, 500, 442),                                     # the quick terminal
            (510, 0, 1512, 33), (510, 0, 64, 64)])                  # helpers it never shows
        self.assertEqual(terms.windows_of({510}), 2)
        self.assertEqual(terms.windows_of({510, 77}), 3)
        self.assertEqual(terms.windows_of({1}), 0)

    def test_the_window_server_answers_in_pids_layers_and_sizes(self):
        there = terms._all_windows()
        if not there:
            self.skipTest("no screen here")
        for pid, layer, width, height in there:
            self.assertGreater(pid, 0)
            self.assertIsInstance(layer, int)
            self.assertGreaterEqual(min(width, height), 0)
        self.assertTrue([1 for w in there if w[1]])                     # the menu bar: not in layer 0
        self.assertTrue([1 for w in there if min(w[2:]) > 100])

    def test_a_window_not_on_the_screen_now_is_there_too(self):
        # minimized, on another desktop, of an app that was hidden: the option
        # that leaves those out is not asked for (review of this fix)
        asked = []

        class Lib:
            def __getattr__(self, name):
                fn = mock.Mock(return_value=0)
                if name == "CGWindowListCopyWindowInfo":
                    fn.side_effect = lambda option, window: asked.append(option) or 0
                setattr(self, name, fn)
                return fn
        lib = Lib()
        real = engine.terms.ctypes
        testkit.patch(self, engine.terms, "ctypes", mock.Mock(wraps=real, CDLL=lambda path: lib,
                      c_void_p=mock.Mock(in_dll=lambda lib, name: name)))
        self.assertIsNone(terms._all_windows())
        self.assertEqual([option & 1 for option in asked], [0])         # kCGWindowListOptionOnScreenOnly

    def test_what_cannot_be_asked_is_none(self):
        testkit.patch(self, engine.terms, "_CORE_GRAPHICS", "/nowhere/CoreGraphics")
        self.assertIsNone(terms._all_windows())
        self.assertIsNone(terms.windows_of({510}))


APP_SNAPSHOT = terms.app_snapshot


class SeenWindows:
    """An app's windows as Accessibility gives them: name -> [title, has a terminal].
    Those in `away` are on another desktop: it lists them not, and to look for
    them takes `slow` seconds. macOS goes there `goes` seconds after a raise.
    Rex shows a tab it is asked for in the window that is in front (measured
    2026-12-30): `shows` is what that one has then, and the first is in front."""

    def __init__(self, on_select=None, stays=False, away=None, slow=0, goes=0.0, shows=None, **windows):
        self.shows = shows
        self.goes, self.raised = goes, None
        self.windows, self.on_select, self.stays = windows, on_select, stays
        self.away, self.slow, self.looked = away or {}, slow, 0
        self.calls, self.front = [], None
        self.leads = lambda: True                               # the app is in front of the others
        self.sleep = time.sleep
        self.end, self.clock = float("inf"), time.monotonic     # past it macOS is asked nothing

    @staticmethod
    def shown(call):
        return call[0] == "client.perform" and call[1:] != () and call[1]["action"] == "session.select"

    def elsewhere(self, end, aside):
        assert aside == "quick-terminal", aside
        self.looked += 1
        if self.looked == 1:                # what it found is kept
            self.sleep(max(0, min(self.slow, end - 0.5 - self.clock())))
        return [(name, title) for name, (title, _t) in self.away.items()]

    def titles(self):
        asked = next((i for i, c in enumerate(self.calls) if self.shown(c)), None)
        if self.shows and asked is not None:
            front = [c[1] for c in self.calls[:asked] if c[0] == "raise"] or list(self.windows)[:1]
            (self.away if front[-1] in self.away else self.windows)[front[-1]] = self.shows
            self.shows = None
        if self.on_select and any(self.shown(c) for c in self.calls):
            name, what = self.on_select
            self.windows[name] = what
        return [(name, title) for name, (title, _t) in self.windows.items()]

    def shows_a_terminal(self, name):
        return {**self.away, **self.windows}[name][1]

    def bring_up(self, name):
        self.calls.append(("raise", name))
        self.front = None if self.stays else name
        self.raised = self.clock()

    @staticmethod
    def number(name):
        return name

    def here(self, name):
        return name in self.windows or bool(self.raised) and self.clock() >= self.raised + self.goes

    def in_front(self, name):
        return self.clock() < self.end and self.front == name and self.here(name)


def ps_says(argv, code, table):
    """What ps prints of a table written with terminal names. Asked for the
    `tty` column it is too late: ps looks each process's terminal up in /dev,
    7 to 11 s on a busy Mac with 1,500 processes (measured 2026-12-28), and a
    jump has 5. `tdev`, the number of the same terminal, took 0.4 s."""
    columns = argv[argv.index("-Ao") + 1]
    if re.search(r"\btty\b", columns):
        raise subprocess.TimeoutExpired(argv, 5)
    assert columns == "pid=,ppid=,tdev=,uid=,ucomm=", columns
    return subprocess.CompletedProcess(argv, code, re.sub(
        r"\bttys0*(\d+)\b", r"16/\1", table.format(me=os.getuid())), "")


class TestRexPanesByTerminal(unittest.TestCase):
    """A save names the Rex pane of each session, and a restore types into it.
    Rex keeps a pane's id over a restart of its server (measured 2027-01-02: panes
    made on 26 December, a server started on the 31st). Which terminal a pane has,
    its first process says: Rex's own word, joined with ps."""

    def rex(self, front=None, fail=None, records=None):
        self.calls, fail = [], fail or {}
        self.front = {"block:a": 601, "block:b": 503, "block:q": 504} if front is None else front
        first = {"block:a": 501, "block:b": 502, "block:q": 504}
        blocks = {"session:s1": ["block:a", "block:b", "block:web"], "session:q": ["block:q"]}

        def run(argv, **kw):
            self.assertGreater(kw["timeout"], 0)
            if argv[0] == "ps":
                return ps_says(argv, 0, TestAJumpToARexPane.PS)
            at = argv.index("call")
            method, args = argv[at + 1], json.loads(argv[at + 2])
            self.calls.append((method, args))
            bad = fail.get(method) or fail.get((args.get("method"), args.get("block_id")))
            if isinstance(bad, BaseException):
                raise bad
            if bad:
                return subprocess.CompletedProcess(argv, *bad)
            block = args.get("block_id")
            says = {"session.list": lambda: {"sessions": [{"session_id": s} for s in blocks]},
                    "session.list_blocks": lambda: {"blocks": [
                        {"block_id": b, "window_id": "window:" + b, "creator_name":
                         "com.example.web" if "web" in b else "com.superlogical.terminal"}
                        for b in blocks[args["session_id"]]]},
                    "block.method": lambda: (
                        {"records": (records or {}).get(block, [])} if args["method"] == "program_resume_records"
                        else {"child": {"pid": first[block]}, "foreground": {"pid": self.front[block]}})}[method]()
            return subprocess.CompletedProcess(argv, 0, json.dumps(says), "")
        testkit.patch(self, subprocess, "run", run)
        testkit.patch(self, engine.terms, "REX_CLI", "/fake/rex")
        testkit.patch(self, engine.terms, "tty_names", lambda: {f"16/{n}": f"ttys{n:03d}" for n in range(100)})

    A = {"pane": "block:a", "tab": ("session:s1", "block:a"), "front": 601}
    B = {"pane": "block:b", "tab": ("session:s1", "block:b"), "front": 503}
    Q = {"pane": "block:q", "tab": ("session:q", "block:q"), "front": 504}

    def test_each_terminal_has_its_pane(self):
        self.rex()
        self.assertEqual(terms.REX.panes_by_tty(), {"ttys057": self.A, "ttys058": self.B, "ttys059": self.Q})

    def test_one_that_does_not_answer_hides_only_itself(self):
        for bad in ((1, "", "x"), (3, "", "gone"), subprocess.TimeoutExpired("rex", 1)):
            self.rex(fail={("process", "block:a"): bad})
            self.assertEqual(terms.REX.panes_by_tty(), {"ttys058": self.B, "ttys059": self.Q})

    def test_not_told_is_not_none_there(self):
        for bad in ((4, "", ""), (1, "", ""), subprocess.TimeoutExpired("rex", 1)):
            self.rex(fail={"session.list": bad})
            self.assertIsNone(terms.REX.panes_by_tty())

    def test_still_at_the_same_shell(self):
        self.rex()
        self.assertEqual(terms.REX.still_at(self.B, 5.0), "")
        self.front["block:b"] = 777                             # a program since
        self.assertIn("in use", terms.REX.still_at(self.B, 5.0))
        for bad in ((3, "", "gone"), (1, "", ""), subprocess.TimeoutExpired("rex", 1)):
            self.rex(fail={("process", "block:b"): bad})
            self.assertTrue(terms.REX.still_at(self.B, 5.0), bad)

    def test_a_line_half_typed_is_cleared_first(self):
        self.rex()
        self.assertEqual(terms.REX.type_over(self.B, "cd /p && claude", 5.0), "")
        self.assertEqual(self.calls, [("block.method", {
            "session_id": "session:s1", "block_id": "block:b", "method": "write",
            "args": {"data": "\x05\x15cd /p && claude\n"}})])

    def test_whether_it_resumes_claude_itself(self):
        on = {"program": "claude", "trusted": True, "rule": "claude", "chosen": True}
        off = {"program": "claude", "untrusted_reason": "no_rule"}
        flag = {"program": "claude", "untrusted_reason": "flag_not_listed"}
        other = {"program": "pi", "trusted": True, "rule": "pi"}
        for records, says in (({"block:b": [on]}, True), ({"block:b": [off]}, False), ({}, None),
                              ({"block:b": [other]}, None), ({"block:a": [off], "block:b": [on]}, True),
                              ({"block:b": [flag]}, False), ({"block:b": [other, off]}, False)):
            with self.subTest(records):
                self.rex(records=records)
                self.assertIs(terms.REX.resumes_claude(), says)
        self.rex(fail={"session.list": (4, "", "")})
        self.assertIsNone(terms.REX.resumes_claude())


class TestARexWindowIsRaised(unittest.TestCase):
    """Rex raises no window for another program: a tab in another window stayed
    behind, or took the place of the one you were looking at. Through
    Accessibility ccwho raises it, where macOS lets the terminal it runs in."""

    def rex(self, **kw):
        return TestAJumpToARexPane.rex(self, **kw)

    PS, PHONE, CLI, MAC = (property(lambda self, name=name: getattr(TestAJumpToARexPane, name))
                           for name in ("PS", "PHONE", "CLI", "MAC"))
    MOVES = ("client.perform", "session.focus_block", "raise", "open")
    B = "pane b - work"             # the tab of ttys058: its focused pane's title, its session's name

    def none_after(self, moved):
        """The window of its session comes up before Rex is asked, and none
        that nothing proves after it."""
        did = [m[0] for m in moved if m[0] in ("raise", "client.perform")]
        self.assertEqual(did[-1:], ["client.perform"], did)

    def went(self, seen, **kw):
        return self.went_in(5.0, seen, **kw)

    def went_in(self, deadline, seen, tty="ttys058", **kw):
        calls = self.rex(windows=3, seen=seen, **kw)
        return terms.focus(terms.REX, tty, deadline), [
            c[:2] for c in calls if c[0] in self.MOVES and not self.only_asks(c)]

    @staticmethod
    def only_asks(call):            # nothing moves: it is asked for what Rex would refuse
        return call[0] == "client.perform" and call[1]["action"] == "session.refresh"

    def test_the_window_that_shows_it_and_no_other_changes(self):
        said, moved = self.went(SeenWindows(main=["x - other", True], out=[self.B, True]))
        self.assertEqual(said, "focused /dev/ttys058")
        self.assertEqual(moved, [("session.focus_block", {"session_id": "session:s1", "block_id": "block:b"}),
                                 ("raise", "out"), ("open", ["-b", "com.superlogical.rex"])])

    def test_not_the_one_that_says_it_is_in_another_window(self):
        said, moved = self.went(SeenWindows(main=[self.B, False], out=[self.B, True]))
        self.assertEqual((said, moved[1]), ("focused /dev/ttys058", ("raise", "out")))

    def test_found_by_the_pane_its_tab_has_in_front_now(self):
        # seven panes in one tab: the window is named after the one you were in
        said, moved = self.went(SeenWindows(out=["pane c - work", True]), lands="block:c")
        self.assertEqual(moved[:2], [("session.focus_block", {"session_id": "session:s1", "block_id": "block:b"}),
                                     ("raise", "out")])

    def test_one_no_window_shows_is_shown_and_that_window_raised(self):
        # the window Rex shows it in is not the one it brings to the front
        seen = SeenWindows(on_select=("main", [self.B, True]), main=["x - other", True], out=["y - other", True])
        said, moved = self.went(seen)
        self.assertEqual(said, "focused /dev/ttys058")
        self.assertEqual([m[0] for m in moved], ["client.perform", "session.focus_block", "raise", "open"])
        self.assertEqual(moved[2], ("raise", "main"))

    ASKED = ["raise", "client.perform", "session.focus_block"]

    def test_a_tab_is_shown_in_the_window_of_its_session(self):
        # that window had another of its tabs in front: Rex was asked first, and it
        # stayed behind with the tab it had (2026-12-30)
        for where in ("windows", "away"):
            with self.subTest(where):
                work = {"work": ["pane a - work", True]}
                seen = SeenWindows(shows=[self.B, True], main=["x - other", True],
                                   **(work if where == "windows" else {"away": work}))
                said, moved = self.went(seen)
                self.assertEqual((said, [m[0] for m in moved]),
                                 ("focused /dev/ttys058", self.ASKED + ["raise", "open"]))
                self.assertEqual({m[1] for m in moved if m[0] == "raise"}, {"work"})
                self.assertEqual(seen.windows["main"], ["x - other", True])         # what you looked at stays
                self.assertEqual(getattr(seen, where)["work"], [self.B, True])

    def test_rex_is_asked_when_that_window_is_in_front(self):
        # macOS takes 1.8 s to go to another desktop: Rex would use the window before it
        seen = SeenWindows(shows=[self.B, True], away={"work": ["pane a - work", True]}, goes=0.4)
        there, calls = [], self.rex(windows=3, seen=seen)
        real = terms.REX._show
        testkit.patch(self, terms.REX, "_show", lambda *a: there.append(seen.in_front("work")) or real(*a))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        self.assertEqual((there, calls[-1][0]), ([True], "session.view"))

    def test_one_that_does_not_come_up_stops_no_jump(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(work=["pane a - work", True], stays=True))
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertEqual([m[0] for m in moved], self.ASKED + ["open"])

    def test_a_notice_is_no_window_of_its_session(self):                   # control
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for name in ("pane a - work", "pane a - homework", "pane q - quick-terminal"):
            _said, moved = self.went(SeenWindows(main=[name, name != "pane a - work"]))
            self.assertEqual([m[0] for m in moved], ["client.perform", "session.focus_block", "open"], name)

    def test_a_title_a_shell_set_is_not_waited_for(self):
        # a shell function that runs claude: the title is the shell's, and Rex
        # names the window "Claude Code ~/folder" (2026-12-30). 3 s went by
        for owner, waits in (("zsh", False), ("-bash", False), ("claude", True), (None, True)):
            with self.subTest(owner):
                testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.3)
                seen = SeenWindows(shows=["Claude Code ~/x - work", True], work=["pane a - work", True])
                said, moved = self.went(seen, owners={"block:b": owner})
                self.assertEqual((moved[0], seen.front), (("raise", "work"), "work"))
                self.assertTrue(said.startswith(terms.WENT[1]), said)
                asked = [c for c in seen.calls if c[0] == "block.method" and c[1]["method"] == "title"
                         and c[1]["block_id"] == "block:b"]
                self.assertEqual(len(asked) > 3, waits, len(asked))

    def test_a_title_a_shell_set_is_proof_where_rex_shows_it(self):        # control
        said, moved = self.went(SeenWindows(out=[self.B, True]), owners={"block:b": "zsh"})
        self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.RAISED))

    def test_one_that_shows_only_the_notice_is_not_focused(self):
        # its own window was not found on another desktop either
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(on_select=("main", [self.B, False]), main=["x - other", True]))
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertNotIn("raise", [m[0] for m in moved])

    def test_a_window_on_another_desktop_is_raised_and_none_changes(self):
        # Rex put the session in the window used last, in place of what was there:
        # it looked as if that window had closed
        for name, here in (("no window here", {}), ("another tab here", {"main": ["x - other", True]}),
                           ("a tab of its session here", {"main": ["pane a - work", True]}),
                           ("the notice here", {"main": [self.B, False]})):
            with self.subTest(name):
                said, moved = self.went(SeenWindows(away={"far": [self.B, True]}, **here))
                self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.RAISED))
                self.assertEqual(moved[1], ("raise", "far"))    # it and then Rex: both switch a desktop

    def slow(self, each, deadline, seen, **kw):
        """A jump where ps, open and each call of Rex's tool take `each` seconds,
        and one that has less is cut off: (what it says, what moved, seconds)."""
        now, lock = [100.0], threading.Lock()

        def clock(timeout):
            with lock:
                now[0] += min(each, timeout)
            if each > timeout:
                raise subprocess.TimeoutExpired("rex", timeout)

        def sleep(seconds):
            now[0] += seconds
        if not kw.pop("keep", False):
            self.notes()                    # its own, that it can write: more is asked then
        testkit.patch(self, engine.terms, "time", mock.Mock(monotonic=lambda: now[0], sleep=sleep))
        if seen is not None:
            seen.end, seen.clock, seen.sleep = 100.0 + deadline, lambda: now[0], sleep
        calls = self.rex(seen=seen, names={503: "block:b"}, clock=clock, **kw)
        said = terms.focus(terms.REX, "ttys058", deadline)
        return said, [c[0] for c in calls if c[0] in TestAJumpToARexPane.MOVES
                      and not self.only_asks(c)], now[0] - 100

    def test_a_window_comes_to_the_front_when_each_call_is_slow(self):
        # a load of 300: ps and each call of Rex's tool took 0.3 to 0.9 s, and the
        # jump ended when Rex was asked, before it was brought to the front
        # (2026-12-29). 5 s is what a list opened before that gives a jump
        for each, deadline in ((0.75, terms.JUMP_DEADLINE), (0.5, 5.0)):
            with self.subTest(each):
                seen = SeenWindows(out=[self.B, True])
                said, moved, _took = self.slow(each, deadline, seen, one_tab=True)
                self.assertEqual((said, moved, seen.front),
                                 ("focused /dev/ttys058", ["session.focus_block", "open"], "out"))

    def test_without_accessibility_rex_is_looked_at_when_each_call_is_slow(self):
        # the time for it was used up before the first look (review 3)
        for each in (0.1, 0.6, 0.9):
            with self.subTest(each):
                said, moved, took = self.slow(each, terms.JUMP_DEADLINE, None, windows=1)
                self.assertEqual((said, moved), ("focused /dev/ttys058", list(TestAJumpToARexPane.MOVES)))
                self.assertLessEqual(took, 15)

    def test_so_does_the_window_of_its_session(self):
        for each, deadline in ((0.9, terms.JUMP_DEADLINE), (0.75, terms.JUMP_DEADLINE), (0.6, 5.0)):
            with self.subTest(each):
                seen = SeenWindows(shows=[self.B, True], main=["x - other", True], work=["pane a - work", True])
                _said, moved, _took = self.slow(each, deadline, seen, windows=2)
                self.assertEqual((moved, seen.front, seen.titles()[1]),
                                 (list(TestAJumpToARexPane.MOVES), "work", ("work", self.B)))

    def test_a_window_that_comes_up_late_or_never_leaves_time_for_the_rest(self):
        # to go to another desktop takes 1.8 s
        for name in ("never", "late"):
            for each in (0.1, 0.4, 0.6, 0.75, 0.9):
                for deadline in (5.0, terms.JUMP_DEADLINE):
                    with self.subTest(name, each=each, deadline=deadline):
                        work = {"work": ["pane a - work", True]}
                        seen = SeenWindows(shows=[self.B, True], **(
                            dict(work, stays=True) if name == "never" else {"away": work, "goes": 1.8}))
                        said, moved, took = self.slow(each, deadline, seen, windows=2)
                        self.assertEqual(moved, list(TestAJumpToARexPane.MOVES))
                        self.assertLessEqual(took, 15)
                        if name == "late" and each < 0.4:
                            self.assertEqual(said, "focused /dev/ttys058")

    def test_rex_waits_for_a_window_on_another_desktop_on_a_slow_mac_too(self):
        real, there = terms.REX._show, []
        for each in (0.1, 0.9):
            seen = SeenWindows(shows=[self.B, True], away={"work": ["pane a - work", True]}, goes=1.8)
            testkit.patch(self, terms.REX, "_show", lambda *a: there.append(seen.in_front("work")) or real(*a))
            self.slow(each, terms.JUMP_DEADLINE, seen, windows=2)
        self.assertEqual(there, [True, True])

    def test_no_answer_to_what_rex_would_refuse_stops_no_jump(self):
        self.rex(windows=3)
        real = terms.REX._refused

        def hangs(client, end):
            real(client, end)
            raise subprocess.TimeoutExpired("rex", 1)
        testkit.patch(self, terms.REX, "_refused", hangs)
        said, moved = self.went(SeenWindows(shows=[self.B, True], work=["pane a - work", True]))
        self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.ASKED + ["raise", "open"]))

    def test_of_two_windows_of_its_session_the_one_in_front_is_used(self):
        seen = SeenWindows(shows=[self.B, True], one=["pane a - work", True], two=["pane c - work", True])
        self.assertEqual((self.went(seen)[0], seen.front), ("focused /dev/ttys058", "one"))

    def test_rex_once_asked_is_brought_to_the_front(self):
        # the look for its window used the time up: Rex is asked, and no longer
        # left behind another app
        for name, seen in (("no window is it", SeenWindows(out=["x - other", True])), ("no permission", None)):
            for each, deadline in ((0.9, terms.JUMP_DEADLINE), (0.75, terms.JUMP_DEADLINE), (0.6, 5.0)):
                with self.subTest(name, each=each):
                    self.assertEqual(self.slow(each, deadline, seen, windows=2)[1], list(TestAJumpToARexPane.MOVES))

    def test_a_rex_that_answers_nothing_more_is_said_in_time(self):
        for method in ("session.view", "session.focus_block", "client.perform"):
            with self.subTest(method):
                said, _moved, took = self.slow(0.1, terms.JUMP_DEADLINE, SeenWindows(out=["x - other", True]),
                                               fail={method: subprocess.TimeoutExpired("rex", 1)}, windows=2)
                self.assertFalse(said.startswith("focused"), said)
                self.assertLessEqual(took, 13)
        self.assertLessEqual(self.slow(20, terms.JUMP_DEADLINE, None)[2], terms.JUMP_DEADLINE)
        self.assertLessEqual(terms.JUMP_DEADLINE, 10)

    def test_the_only_tab_is_found_on_another_desktop_without_a_name(self):
        said, moved = self.went(SeenWindows(away={"far": ["Node ~ - work", True]}), titles={"block:b": ""},
                                one_tab=True)
        self.assertEqual((said, moved[1]), ("focused /dev/ttys058", ("raise", "far")))

    def test_a_window_here_is_raised_without_looking_elsewhere(self):      # control: that takes time
        for kw in ({}, {"one_tab": True, "titles": {"block:b": "an older name"}}):
            seen = SeenWindows(out=[self.B, True], away={"far": [self.B, True]})
            said, moved = self.went(seen, **kw)
            self.assertEqual((moved[1], seen.looked), (("raise", "out"), 0))

    def test_on_another_desktop_too_only_a_window_that_is_proven(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for away in ({"far": [self.B, False]}, {"far": ["pane c - work", True]}):
            said, moved = self.went(SeenWindows(away=away))
            self.assertTrue(said.startswith(terms.WENT[1]), said)
            self.none_after(moved)

    def test_a_slow_look_elsewhere_leaves_rex_its_time_to_answer(self):
        testkit.patch(self, engine.terms, "REX_PANE_WAIT", 0.3)
        for here in ({}, {"main": ["pane a - work", True]}):
            said, moved = self.went(SeenWindows(away={"far": [self.B, True]}, slow=0.4, **here))
            self.assertEqual((said, moved[1]), ("focused /dev/ttys058", ("raise", "far")))

    def test_it_says_so_when_macos_does_not_go_to_that_desktop(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.3)
        said, moved = self.went(SeenWindows(away={"far": [self.B, True]}, goes=60))
        self.assertEqual(said, "asked Rex for /dev/ttys058 - not in front? Its window is on another desktop")
        self.assertTrue(said.startswith(terms.WENT[1]))
        # and the window used last keeps what it shows
        self.assertEqual([m[0] for m in moved], self.RAISED)

    def test_it_waits_while_macos_goes_to_that_desktop(self):               # control: 1.8 s, measured
        said, _moved = self.went(SeenWindows(away={"far": [self.B, True]}, goes=1.8))
        self.assertEqual(said, "focused /dev/ttys058")

    def slow_rex(self, seconds, hangs=()):
        real = terms.REX._call

        def call(end, method, args=None):
            for_ever = method == "block.method" and args["method"] == "title" and args["block_id"] in hangs
            time.sleep(max(0, min(60 if for_ever else seconds, end - time.monotonic())))
            if for_ever or time.monotonic() >= end:
                raise subprocess.TimeoutExpired("rex", 1)
            return real(end, method, args)
        testkit.patch(self, terms.REX, "_call", call)

    def test_on_a_slow_mac_the_look_leaves_time_for_all_that_follows(self):
        self.slow_rex(0.14)
        said, moved = self.went(SeenWindows(on_select=("main", [self.B, True]), slow=1.5,
                                            main=["x - other", True]))
        self.assertEqual([m[0] for m in moved], ["client.perform", "session.focus_block", "raise", "open"])
        self.assertEqual(said, "focused /dev/ttys058")

    def test_a_tab_that_hangs_leaves_time_too(self):
        self.slow_rex(0.05, hangs=["block:a"])
        said, moved = self.went(SeenWindows(away={"far": [self.B, True]}, slow=1.5))
        self.assertEqual([m[0] for m in moved], self.ASKED + ["open"])
        self.assertTrue(said.startswith(terms.WENT[1]), said)

    def test_a_look_that_gets_no_answer_does_not_end_the_jump(self):
        self.rex(windows=3)
        real, views = terms.REX._call, []

        def call(end, method, args=None):
            if method == "session.view" and not views:
                views.append(end - time.monotonic())
                raise subprocess.TimeoutExpired("rex", 1)
            return real(end, method, args)
        testkit.patch(self, terms.REX, "_call", call)
        seen = SeenWindows(on_select=("main", [self.B, True]), main=["x - other", True])
        testkit.patch(self, engine.terms, "app_windows", lambda pid, end: contextlib.nullcontext(seen))
        seen.calls = [("client.perform", {"action": "session.select"})]                      # shown as soon as it is asked for
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        self.assertLessEqual(views[0], 5.0)                     # what comes after has its own time

    def test_a_late_look_leaves_time_to_go_to_that_desktop(self):
        said, _moved = self.went_in(3.5, SeenWindows(away={"far": [self.B, True]}, slow=9, goes=1.5))
        self.assertEqual(said, "focused /dev/ttys058")

    def test_the_one_in_front_is_one_on_this_desktop(self):
        for listed, front in (([], False), ([52], False), ([45, 52], True)):
            windows, _ = self.numbered({}, listed=listed)
            testkit.patch(self, terms._AppWindows, "_get", lambda _self, _e, name: 45)
            self.assertEqual(windows.in_front(45), front, listed)

    def numbered(self, texts, listed=(), end=5.0, cost=0, count=None, **ax):
        """An app whose windows have numbers: number -> (subrole, title), and
        `count` of them by the window server's word, with Rex's others."""
        others = [(510, 0, 330, 200), (510, 0, 3200, 30), (510, 3, 1600, 885), (77, 0, 900, 900)]
        testkit.patch(self, engine.terms, "_all_windows",
                      lambda: None if count is None else [(510, 0, 1200, 800)] * count + others)
        asked = []

        def text(_self, element, name):
            time.sleep(cost)
            asked.append(element)
            return texts.get(element, ("", ""))[("AXSubrole", "AXTitle").index(name)]
        testkit.patch(self, terms._AppWindows, "_text", text)
        testkit.patch(self, terms._AppWindows, "_list", lambda _self, _e, _n: list(listed))
        cf = mock.Mock(CFDataCreate=lambda _a, data, size: data[:size], CFEqual=lambda a, b: a == b)
        token = {"_AXUIElementCreateWithRemoteToken": lambda data: struct.unpack("<iiIQ", data)[3]
                 if struct.unpack("<iiIQ", data)[:3] == (510, 0, 0x636f636f) else None, **ax}
        api = mock.Mock(spec=["AXUIElementCreateApplication", *(k for k, v in token.items() if v)],
                        **{k: v for k, v in token.items() if v})
        return terms._AppWindows(api, cf, 510, time.monotonic() + end), asked

    def away(self, windows, end=5.0):
        return windows.elsewhere(time.monotonic() + end, "quick-terminal")

    def test_the_look_ends_with_the_last_window_there_is(self):
        # not at a number: they grow as long as Rex runs, 408 after 19 hours
        texts = {45: ("AXStandardWindow", "a - work"), 2600: ("AXStandardWindow", "b - work"),
                 9: ("AXStandardWindow", "ccwho - quick-terminal"), 2700: ("AXStandardWindow", "c - work")}
        windows, asked = self.numbered(texts, count=2)
        self.assertEqual(self.away(windows), [(45, "a - work"), (2600, "b - work")])
        self.assertNotIn(2601, asked)
        for count in (3, None):                                             # control
            windows, asked = self.numbered(texts, count=count)
            self.assertEqual([w for w, _ in self.away(windows)], [45, 2600, 2700])

    def test_windows_macos_does_not_list_are_found_by_number(self):
        texts = {45: ("AXStandardWindow", "far - work"), 52: ("AXStandardWindow", "here - work"),
                 60: ("AXDialog", "Settings"), 408: ("AXStandardWindow", "late - work")}
        windows, asked = self.numbered(texts, listed=[52])
        self.assertEqual(self.away(windows), [(45, "far - work"), (408, "late - work")])
        # looked for once in a jump, and the titles read each time
        count, texts[45] = len(asked), ("AXStandardWindow", "new - work")
        self.assertEqual(self.away(windows), [(45, "new - work"), (408, "late - work")])
        self.assertLess(len(asked) - count, 5)

    def test_the_look_elsewhere_ends_in_time_and_leaves_some(self):
        testkit.patch(self, engine.terms, "REX_AWAY_WAIT", 0.2)
        for end, most in ((60.0, 0.4), (0.6, 0.2), (0.4, 0.1)):
            windows, asked = self.numbered({1: ("AXStandardWindow", "x - work")}, end=end, cost=0.01)
            began = time.monotonic()
            self.away(windows, end)
            self.assertLess(time.monotonic() - began, most)

    def test_a_macos_that_finds_none_by_number_is_as_before(self):
        windows, _ = self.numbered({45: ("AXStandardWindow", "x")}, _AXUIElementCreateWithRemoteToken=None)
        self.assertEqual(self.away(windows), [])
        windows, _ = self.numbered({45: ("AXStandardWindow", "x")},
                                   _AXUIElementCreateWithRemoteToken=lambda data: None)
        self.assertEqual(self.away(windows), [])

    def test_one_that_did_not_come_up_is_not_focused(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(out=[self.B, True], stays=True))
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        # Rex shows its notice in the main window: what the hint says to look for
        self.assertIn("client.perform", [m[0] for m in moved])

    def test_two_tabs_of_one_name_prove_no_window(self):
        # two new sessions, each "Claude Code": the one found may show the other
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        same = {"block:a": "Claude Code", "block:b": "Claude Code"}
        for windows in ({"main": ["Claude Code - work", True], "out": ["Claude Code - work", True]},
                        {"main": ["Claude Code - work", True]}):
            with self.subTest(windows=len(windows)):
                said, moved = self.went(SeenWindows(**windows), titles=dict(same))
                self.assertTrue(said.startswith(terms.WENT[1]), said)
                self.assertEqual([m[0] for m in moved], self.ASKED + ["open"])

    def test_two_tabs_of_one_name_are_not_looked_for_again(self):
        # nothing changes by waiting: the answer came 3 s later
        calls = self.rex(windows=3, seen=SeenWindows(main=["Claude Code - work", True]),
                         titles={"block:a": "Claude Code", "block:b": "Claude Code"})
        self.assertTrue(terms.focus(terms.REX, "ttys058", 5.0).startswith(terms.WENT[1]))
        self.assertEqual([c[1]["block_id"] for c in calls if c[0] == "block.method" and c[1]["method"] == "title"],
                         ["block:b", "block:a"])

    def test_two_tabs_that_differ_in_the_mark_alone_have_one_name(self):
        # the mark moves between the two reads: a window can carry the other's
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        here = SeenWindows(main=["* Claude Code - work", True])
        said, moved = self.went(here, titles={"block:a": "\u2733 Claude Code", "block:b": "* Claude Code"})
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertEqual([m[0] for m in moved], self.ASKED + ["open"])
        for other in ("* Claude Codes", "+", ""):                                       # control
            said, moved = self.went(here, titles={"block:a": other, "block:b": "* Claude Code"})
            self.assertEqual((said, moved[1]), ("focused /dev/ttys058", ("raise", "main")), other)

    @property
    def TROUBLE(self):              # made when asked: the module is reloaded by other tests
        return subprocess.TimeoutExpired("rex", 1), engine.terms._RexSaid("Rex could not do it (exit 1)")

    def test_a_pane_that_does_not_say_its_name_proves_none_and_stops_no_jump(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        shown = ({"out": [self.B, True]}, {"on_select": ("out", [self.B, True])})
        for pane in ("block:a", "block:b"):                 # another tab's, and its own
            for trouble in self.TROUBLE:
                for windows in shown:
                    with self.subTest(pane=pane, trouble=type(trouble).__name__, windows=list(windows)):
                        said, moved = self.went(SeenWindows(**windows), titles={pane: trouble})
                        self.assertTrue(said.startswith(terms.WENT[1]), said)
                        self.assertEqual([m[0] for m in moved],
                                         (self.ASKED if "out" in windows else self.ASKED[1:]) + ["open"])

    def test_nor_does_a_session_that_went_away(self):
        seen = SeenWindows(out=["pane q - quick-terminal", True])
        testkit.patch(self, terms.REX, "quick_session", "none")
        for trouble in ((1, ""), subprocess.TimeoutExpired("rex", 1)):
            calls = self.rex(windows=3, seen=seen, other="quick-terminal",
                             fail={("session.view", "session:s2"): trouble})
            said = terms.focus(terms.REX, "ttys059", 5.0)
            self.assertNotIn("Rex could not", said)
            self.assertNotIn("did not answer", said)
            self.none_after(calls)
            self.assertIn("client.perform", [c[0] for c in calls])

    def test_a_refusal_is_still_said_when_no_name_is_proven(self):
        said, moved = self.went(SeenWindows(out=[self.B, True]), titles={"block:a": self.TROUBLE[0]},
                                fail={"client.perform": (1, "", "code=refused")})
        self.assertTrue(said.startswith("Rex refused"), said)
        self.assertEqual(moved, [])

    def test_names_are_waited_for_together_and_once(self):
        # with a tab that hangs there is still time to show the session
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        calls = self.rex(windows=3, seen=SeenWindows(out=[self.B, True]), clock=lambda _t: time.sleep(0.02),
                         titles={"block:a": self.TROUBLE[0]})
        terms.focus(terms.REX, "ttys058", 5.0)
        asked = [(c[1]["block_id"], c[2]["timeout"]) for c in calls
                 if c[0] == "block.method" and c[1]["method"] == "title"]
        self.assertEqual([b for b, _t in asked], ["block:b", "block:a"])        # not again after it is shown
        self.assertLessEqual(asked[0][1], terms.REX_WINDOW_WAIT)
        self.assertLess(asked[1][1], terms.REX_WINDOW_WAIT - 0.05)

    def test_of_two_windows_that_show_it_the_one_used_last_is_raised(self):
        # both have it, and nothing changes in either: Rex is not asked
        for windows in ({"one": [self.B, True], "two": [self.B, True]},
                        {"away": {"one": [self.B, True], "two": [self.B, True]}}):
            said, moved = self.went(SeenWindows(**windows))
            self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.RAISED))
            self.assertEqual(moved[1], ("raise", "one"))

    TWO = {"big": ["pane c - work", True], "small": ["pane a - work", True]}

    def notes(self, *seen):
        """What the list saw, one look after the other, in a folder of its own."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.noted = os.path.join(home, "rex-tabs.json")
        testkit.patch(self, engine.terms, "tabs_path", lambda: self.noted)
        testkit.patch(self, engine.terms, "app_snapshot", lambda timeout=20: "PID UID UCOMM\n510 %d Rex\n" % os.getuid())
        for windows in seen:
            self.rex(seen=windows)
            terms.REX.note_tabs(1.0)

    def test_a_tab_comes_back_in_the_window_it_was_last_open_in(self):
        # it came up in whichever window of its session was in front: a small one
        # on another screen, and it stayed there (2026-12-31)
        for last, other in (("small", "big"), ("big", "small")):
            with self.subTest(last):
                self.notes(SeenWindows(**{**self.TWO, last: [self.B, True]}))
                seen = SeenWindows(shows=[self.B, True], main=["x - other", True], **self.TWO)
                said, moved = self.went(seen)
                self.assertEqual((said, [m[0] for m in moved]),
                                 ("focused /dev/ttys058", self.ASKED + ["raise", "open"]))
                self.assertEqual({m[1] for m in moved if m[0] == "raise"}, {last})
                self.assertEqual((seen.windows[last], seen.windows[other], seen.windows["main"]),
                                 ([self.B, True], self.TWO[other], ["x - other", True]))

    def test_another_pane_of_that_tab_goes_there_too(self):
        # its window was named after the pane you were in, not the one you click
        self.notes(SeenWindows(small=["pane x - work", True], big=["pane c - work", True]))
        seen = SeenWindows(shows=["pane x - work", True], **self.TWO)
        said, _moved = self.went(seen, lands="block:x")
        self.assertEqual((seen.front, seen.windows["small"]), ("small", ["pane x - work", True]))

    def test_the_window_that_has_it_now_comes_up_whatever_was_noted(self):    # control
        self.notes(SeenWindows(big=[self.B, True], small=["pane a - work", True]))
        said, moved = self.went(SeenWindows(big=["pane a - work", True], small=[self.B, True]))
        self.assertEqual((said, [m[0] for m in moved], moved[1][1]), ("focused /dev/ttys058", self.RAISED, "small"))

    def test_the_last_look_counts_and_one_without_the_tab_does_not(self):
        self.notes(SeenWindows(big=[self.B, True], small=["pane a - work", True]),
                   SeenWindows(big=["pane a - work", True], small=[self.B, True]),
                   SeenWindows(**self.TWO), SeenWindows())
        seen = SeenWindows(shows=[self.B, True], **self.TWO)
        self.went(seen)
        self.assertEqual(seen.front, "small")

    def test_of_two_that_showed_it_the_one_in_front_counts(self):
        self.notes(SeenWindows(small=[self.B, True], big=[self.B, True]))
        seen = SeenWindows(shows=[self.B, True], **self.TWO)
        self.went(seen)
        self.assertEqual(seen.front, "small")

    def test_the_mark_that_moves_before_a_title_is_no_part_of_it(self):
        self.notes(SeenWindows(small=["\u2733 pane b - work", True], big=["pane c - work", True]))
        seen = SeenWindows(shows=["* pane b - work", True], **self.TWO)
        self.went(seen, titles={"block:b": "* pane b"})
        self.assertEqual(seen.front, "small")

    def test_a_jump_notes_what_it_changes(self):
        # no list was open to see it: the tab that made place, and the one that came.
        # One with a title of a shell has no name to find it by, only its own id
        for owner, title in (("claude", self.B), ("zsh", "Claude Code ~/x - work")):
            with self.subTest(owner), mock.patch.object(self, "rex", functools.partial(self.rex, other_tab=True)):
                testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.3)
                self.notes()
                self.went(SeenWindows(shows=[title, True], small=["pane a - work", True], big=["pane c - work", True]),
                          owners={"block:b": owner})
                seen = SeenWindows(shows=[title, True], **self.TWO)
                self.went(seen, owners={"block:b": owner})
                self.assertEqual(seen.front, "small")

    def test_a_tab_a_jump_went_to_is_known_under_a_newer_title_too(self):
        # Claude Code gives a session a new title as it goes on
        self.notes()
        self.went(SeenWindows(shows=[self.B, True], small=["pane a - work", True], big=["pane c - work", True]))
        seen = SeenWindows(shows=["a new title - work", True], **self.TWO)
        said, _moved = self.went(seen, titles={"block:b": "a new title"})
        self.assertEqual((said, seen.front), ("focused /dev/ttys058", "small"))

    def test_a_tab_you_opened_elsewhere_since_stays_there(self):
        # Rex names its window, so no look can tell; but it is the tab you used last
        # in its session, and so the one its window in front has
        self.notes()
        self.went(SeenWindows(shows=["Claude Code ~/x - work", True], small=["pane a - work", True]),
                  owners={"block:b": "zsh"}, other_tab=True)
        windows = {"big": ["Claude Code ~/x - work", True], "small": ["pane a - work", True]}
        seen = SeenWindows(**windows)
        self.went(seen, owners={"block:b": "zsh"})
        self.assertEqual((seen.front, {c[1] for c in seen.calls if c[0] == "raise"}), ("big", {"big"}))

    def test_the_window_of_another_session_is_never_the_one_it_was_in(self):
        # both names end like its own: "x - my - work", and a second "work"
        for other, name in (("my - work", "x - my - work"), ("work", "pane twin - work")):
            for front in ("big", "small"):
                if (other, front) == ("work", "small"):
                    continue                # nothing tells those two apart: as before
                with self.subTest(other, front=front):
                    self.notes(SeenWindows(small=[self.B, True], big=["pane c - work", True]))
                    two = {"big": ["pane c - work", True], "small": [name, True]}
                    seen = SeenWindows(shows=[self.B, True], **{front: two[front], **two})
                    self.went(seen, other=other)
                    self.assertEqual((seen.front, seen.windows["small"]), ("big", [name, True]))

    def test_a_noted_window_on_another_desktop_is_in_front_before_rex_is_asked(self):
        # to look for it takes 1.5 s and to go there 1.8: Rex would use the window here
        real, there = terms.REX._show, []
        for each in (0.1, 0.6, 0.9):
            with self.subTest(each):
                self.notes()
                terms._note_tabs(510, {"window:w2": "far"})
                seen = SeenWindows(shows=["Node ~ - work", True], here_=["pane c - work", True],
                                   away={"far": ["pane a - work", True]}, slow=1.5, goes=1.8)
                testkit.patch(self, terms.REX, "_show", lambda *a: there.append(seen.in_front("far")) or real(*a))
                _said, _moved, took = self.slow(each, terms.JUMP_DEADLINE, seen, windows=2, keep=True,
                                                other_tab=True, titles={"block:b": ""})
                self.assertLessEqual(took, 15 + engine.terms.REX_AWAY_WAIT)      # the look there is one more step
        self.assertEqual(there, [True] * 3)

    def test_a_noted_window_is_used_when_each_call_is_slow(self):
        # the look for the tab ran out of time, and what it had learned was lost: the
        # window in front took the tab, and kept it
        for each, deadline in ([(e, terms.JUMP_DEADLINE) for e in (0.6, 0.75, 0.85, 0.9, 1.05)]
                               + [(e, 5.0) for e in (0.55, 0.65, 0.75, 0.9)]):
            with self.subTest(each=each, deadline=deadline):
                self.notes(SeenWindows(small=[self.B, True], big=["pane c - work", True]))
                seen = SeenWindows(shows=[self.B, True], **self.TWO)
                _said, moved, took = self.slow(each, deadline, seen, windows=2, keep=True, other_tab=True)
                self.assertEqual((seen.front, moved), ("small", list(TestAJumpToARexPane.MOVES)))
                self.assertLessEqual(took, 15)

    def test_two_tabs_with_one_title_a_shell_set_keep_a_window_each(self):
        # Rex names their windows itself: the title is no name to note one by
        kw = {"titles": {"block:a": "claude", "block:b": "claude"},
              "owners": {"block:a": "zsh", "block:b": "zsh"}}
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        self.notes()

        def goes(tty, front):
            its = {"big": ["pane c - work", True], "small": ["pane d - work", True]}
            seen = SeenWindows(shows=["Claude Code ~/x - work", True], **{front: its[front], **its})
            self.went(seen, tty=tty, other_tab=tty == "ttys058", **kw)     # the other one was in front before
            return seen.front
        self.assertEqual([goes("ttys057", "big"), goes("ttys058", "small"), goes("ttys057", "small"),
                          goes("ttys058", "big")], ["big", "small", "big", "small"])
        with open(engine.terms.tabs_path()) as f:
            self.assertNotIn("claude - work", json.load(f)["tabs"])

    def test_a_jump_counts_more_than_an_older_look(self):
        # seen in one window, and a jump put it in the other since: no list was open
        self.notes(SeenWindows(small=[self.B, True], big=["pane c - work", True]))
        self.went(SeenWindows(shows=[self.B, True], big=["pane c - work", True], small=["x - other", True]))
        seen = SeenWindows(shows=[self.B, True], small=["pane a - work", True], big=["pane c - work", True])
        self.went(seen)
        self.assertEqual(seen.front, "big")

    def test_to_know_the_window_rex_is_asked_nothing_more(self):
        # on a slow Mac each call takes 0.9 s
        self.notes(SeenWindows(small=[self.B, True], big=["pane c - work", True]))
        seen = SeenWindows(shows=[self.B, True], **self.TWO)
        self.went(seen)
        first = next(i for i, c in enumerate(seen.calls) if c[0] == "raise")
        asked = [(c[0], c[1].get("block_id")) for c in seen.calls[:first]]
        self.assertEqual((asked.count(("block.method", "block:b")), asked.count(("session.list", None))),
                         (3, 3))                    # its process and twice its title, as the look for it did before

    def test_a_window_that_did_not_come_up_is_not_noted_for_the_tab(self):
        # Rex may have shown the tab in another one
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for stays in (True, False):                                         # False: control
            self.notes()
            self.went(SeenWindows(shows=["Claude Code ~/x - work", True], small=["pane a - work", True], stays=stays),
                      owners={"block:b": "zsh"})
            with open(engine.terms.tabs_path()) as f:
                self.assertEqual("window:w2" in json.load(f)["tabs"], not stays)

    def test_a_newer_look_counts_more_than_the_last_jump(self):
        self.notes()
        self.went(SeenWindows(shows=[self.B, True], small=["pane a - work", True], big=["pane c - work", True]))
        self.rex(seen=SeenWindows(big=[self.B, True], small=["pane a - work", True]))   # you moved it since
        terms.REX.note_tabs(1.0)
        seen = SeenWindows(shows=[self.B, True], small=["pane a - work", True], big=["pane c - work", True])
        self.went(seen)
        self.assertEqual(seen.front, "big")

    def test_the_tab_that_made_place_comes_back_there_too(self):
        self.notes()
        self.went(SeenWindows(shows=["pane a - work", True], small=[self.B, True], big=["pane c - work", True]),
                  tty="ttys057")
        seen = SeenWindows(shows=[self.B, True], big=["pane c - work", True], small=["pane a - work", True])
        self.went(seen)
        self.assertEqual(seen.front, "small")

    def test_a_window_that_went_or_has_another_session_now_is_not_used(self):
        for name, small in (("closed", {}), ("another session", {"small": ["x - other", True]}),
                            ("the notice", {"small": ["pane a - work", False]})):
            with self.subTest(name):
                self.notes(SeenWindows(small=[self.B, True], big=["pane c - work", True]))
                seen = SeenWindows(shows=[self.B, True], big=["pane c - work", True], **small)
                said, _moved = self.went(seen)
                self.assertEqual((said, seen.front), ("focused /dev/ttys058", "big"))
                self.assertEqual(seen.windows.get("small"), small.get("small"))

    def test_it_may_be_on_another_desktop(self):
        self.notes(SeenWindows(far=[self.B, True]))
        seen = SeenWindows(shows=[self.B, True], big=["pane c - work", True], away={"far": ["pane a - work", True]})
        said, _moved = self.went(seen)
        self.assertEqual((said, seen.front, seen.away["far"]), ("focused /dev/ttys058", "far", [self.B, True]))

    def test_what_another_run_of_rex_had_is_not_used(self):
        # its windows have new numbers: an old one may be any window now
        self.notes(SeenWindows(small=[self.B, True]))
        with open(engine.terms.tabs_path()) as f:
            book = json.load(f)
        self.assertEqual(book["app"], 510)
        with open(engine.terms.tabs_path(), "w") as f:
            json.dump(dict(book, app=511), f)
        seen = SeenWindows(shows=[self.B, True], **self.TWO)
        self.went(seen)
        self.assertEqual(seen.front, "big")

    def test_a_damaged_note_stops_no_jump(self):
        for text in ("", "{", "[]", '{"app": 510}', '{"app": 510, "tabs": [1]}', '{"app": 510, "tabs": {"pane b - work": "x"}}'):
            with self.subTest(text):
                self.notes()
                with open(engine.terms.tabs_path(), "w") as f:
                    f.write(text)
                seen = SeenWindows(shows=[self.B, True], **self.TWO)
                self.assertEqual((self.went(seen)[0], seen.front), ("focused /dev/ttys058", "big"))
        testkit.patch(self, engine.terms, "tabs_path", lambda: "/nowhere/at/all/rex-tabs.json")     # nor one it cannot write
        self.assertEqual(self.went(SeenWindows(shows=[self.B, True], **self.TWO))[0], "focused /dev/ttys058")

    def test_a_look_writes_only_what_is_new_and_keeps_a_few_hundred(self):
        windows = SeenWindows(small=[self.B, True], main=["pane q - quick-terminal", True])
        self.notes(windows)
        with open(engine.terms.tabs_path()) as f:
            self.assertEqual(json.load(f), {"app": 510, "tabs": {"pane b - work": "small"}})
        with mock.patch.object(SeenWindows, "number", lambda _self, _name: None):       # macOS says none: the old one stays
            terms.REX.note_tabs(1.0)
        with open(engine.terms.tabs_path()) as f:
            self.assertEqual(json.load(f)["tabs"], {"pane b - work": "small"})
        terms._note_tabs(510, {"y - work": 1})
        terms._note_tabs(510, {"pane b - work": "other"})
        with open(engine.terms.tabs_path()) as f:
            self.assertEqual(list(json.load(f)["tabs"].items()), [("y - work", 1), ("pane b - work", "other")])
        terms.REX.note_tabs(1.0)
        self.assertEqual(os.stat(engine.terms.tabs_path()).st_mode & 0o777, 0o600)
        before = os.stat(engine.terms.tabs_path()).st_ino
        terms.REX.note_tabs(1.0)
        self.assertEqual(os.stat(engine.terms.tabs_path()).st_ino, before)
        for n in range(terms.TABS_KEPT + 5):
            windows.windows = {"small": [f"t{n} - work", True]}
            terms.REX.note_tabs(1.0)
        with open(engine.terms.tabs_path()) as f:
            tabs = json.load(f)["tabs"]
        self.assertEqual((len(tabs), list(tabs)[-1]), (terms.TABS_KEPT, f"t{terms.TABS_KEPT + 4} - work"))

    def test_a_ps_that_hangs_holds_no_scan(self):
        self.notes()
        testkit.patch(self, engine.terms, "app_snapshot", mock.Mock(return_value=""))
        terms.REX.note_tabs(1.0)
        engine.terms.app_snapshot.assert_called_once_with(1.0)
        ran = []
        testkit.patch(self, subprocess, "run", lambda *a, **kw: ran.append(kw["timeout"]) or mock.Mock(returncode=0, stdout="x"))
        self.assertEqual((APP_SNAPSHOT(1.0), APP_SNAPSHOT(), ran), ("x", "x", [1.0, 20]))

    def test_the_look_fails_no_scan(self):
        self.notes(SeenWindows(small=[self.B, True]))
        for windows in (None, mock.Mock(titles=mock.Mock(side_effect=OSError("x")))):
            testkit.patch(self, engine.terms, "app_windows", lambda pid, end, w=windows: contextlib.nullcontext(w))
            terms.REX.note_tabs(1.0)
        testkit.patch(self, engine.terms, "app_snapshot", lambda timeout=20: "")           # Rex does not run
        terms.REX.note_tabs(1.0)
        with open(engine.terms.tabs_path()) as f:
            self.assertEqual(json.load(f)["tabs"], {"pane b - work": "small"})

    def test_a_window_is_known_by_its_number(self):
        def number(window, out):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_uint32))[0] = 22566
            return 0 if window == 7 else -25201
        ax = mock.Mock(_AXUIElementGetWindow=number)
        windows = terms._AppWindows(ax, mock.Mock(), 510, time.monotonic() + 5)
        self.assertEqual((windows.number(7), windows.number(8)), (22566, None))
        without = terms._AppWindows(mock.Mock(spec=["AXUIElementCreateApplication"]), mock.Mock(), 510, 1)
        self.assertIsNone(without.number(7))                    # not a public call


    def test_two_sessions_of_one_name_prove_none(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        testkit.patch(self, terms.REX, "quick_session", "none")
        seen = SeenWindows(out=["pane q - quick-terminal", True])
        calls = self.rex(windows=3, seen=seen, other="quick-terminal", titles={"block:twin": "pane q"})
        said = terms.focus(terms.REX, "ttys059", 5.0)
        self.none_after(calls)
        self.assertFalse(said.startswith("focused"), said)
        calls = self.rex(windows=3, seen=seen, other="quick-terminal", titles={"block:twin": "else"})
        self.assertEqual(terms.focus(terms.REX, "ttys059", 5.0), "focused /dev/ttys059")     # control

    def test_a_title_that_changes_as_it_is_read_is_read_again(self):
        # Claude Code changes the mark before its title as it works: a miss
        # made Rex show its notice in the main window for nothing
        said, moved = self.went(SeenWindows(out=[self.B, True]),
                                titles={"block:b": ["* pane b"] + ["pane b"] * 9})
        self.assertEqual(said, "focused /dev/ttys058")
        self.assertNotIn("client.perform", [m[0] for m in moved])

    def test_time_used_up_after_rex_took_the_request_is_no_failure(self):
        seen = SeenWindows(out=["x - other", True])
        self.rex(windows=3, seen=seen)
        real = terms.REX._call

        def call(end, method, args=None):
            if method == "session.focus_block":
                raise subprocess.TimeoutExpired("rex", 1)
            return real(end, method, args)
        testkit.patch(self, terms.REX, "_call", call)
        self.assertTrue(terms.focus(terms.REX, "ttys058", 5.0).startswith(terms.WENT[1]))

    def test_the_wait_leaves_time_to_bring_rex_to_the_front(self):
        began = time.monotonic()
        said, moved = self.went_in(1.6, SeenWindows(out=["x - other", True]))
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertIn("open", [m[0] for m in moved])
        self.assertLess(time.monotonic() - began, terms.REX_FINISH)

    def test_a_minimized_window_is_taken_out_of_the_dock_first(self):
        did = []
        cf = mock.Mock(CFStringCreateWithCString=lambda _a, text, _e: text)
        ax = mock.Mock(AXUIElementCreateApplication=lambda pid: 1,
                       AXUIElementSetAttributeValue=lambda w, name, value: did.append((name, value)),
                       AXUIElementPerformAction=lambda w, name: did.append(name))
        testkit.patch(self, terms._AppWindows, "_constant", lambda self, name: name)
        terms._AppWindows(ax, cf, 510, time.monotonic() + 5).bring_up(7)
        self.assertEqual(did, [(b"AXMinimized", "kCFBooleanFalse"), b"AXRaise", (b"AXMain", "kCFBooleanTrue")])

    def test_the_app_is_in_front_only_when_macos_says_yes(self):
        cf = mock.Mock(CFEqual=lambda a, b: a == b)
        ax = mock.Mock(AXUIElementCreateApplication=lambda pid: 1)
        testkit.patch(self, terms._AppWindows, "_constant", lambda self, name: name)
        for says, leads in (("kCFBooleanTrue", True), ("kCFBooleanFalse", False), (None, False)):
            testkit.patch(self, terms._AppWindows, "_get", lambda self, element, name, says=says:
                          says if (element, name) == (1, "AXFrontmost") else None)
            self.assertIs(terms._AppWindows(ax, cf, 510, time.monotonic() + 5).leads(), leads, says)

    def test_a_name_that_only_begins_or_ends_like_it_is_another(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(a=["pane b - work 2", True], b=["a pane b - work", True]))
        self.none_after(moved)
        self.assertTrue(said.startswith(terms.WENT[1]), said)

    def test_nothing_moves_when_rex_refuses(self):
        no = {"client.perform": (1, "", "Turn on Remote Control in its Settings. (status=403 code=refused)")}
        for where in ({"work": ["pane a - work", True]}, {"away": {"work": ["pane a - work", True]}}):
            said, moved = self.went(SeenWindows(**where), fail=no)
            self.assertIn("Remote Control", said)
            self.assertNotIn("raise", [m[0] for m in moved])

    def test_no_remote_control_is_needed_for_a_window_that_shows_it(self):
        no = {"client.perform": (1, "", "Turn on Remote Control in its Settings. (status=403 code=refused)")}
        said, _moved = self.went(SeenWindows(out=[self.B, True]), fail=no)
        self.assertEqual(said, "focused /dev/ttys058")
        said, moved = self.went(SeenWindows(out=["x - other", True]), fail=no)      # control
        self.assertIn("Remote Control", said)
        self.assertEqual([m[0] for m in moved], ["client.perform"])

    RAISED = ["session.focus_block", "raise", "open"]

    def test_the_only_tab_of_a_session_is_its_window_whatever_the_name(self):
        # a shell or top names no pane, and Rex writes a name of its own there:
        # the session took the place of the one in the window you used last
        for title in ("", "pane b", "an older name"):
            with self.subTest(title=title):
                said, moved = self.went(SeenWindows(main=["x - other", True], out=["Node ~ - work", True]),
                                        titles={"block:b": title}, one_tab=True)
                self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.RAISED))
                self.assertEqual(moved[1], ("raise", "out"))

    def test_the_only_tab_shown_in_two_windows_comes_up_in_the_one_used_last(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(one=["Node ~ - work", True], two=["Node ~ - work", True]),
                                titles={"block:b": ""}, one_tab=True)
        self.assertEqual((said, {m[1] for m in moved if m[0] == "raise"}), ("focused /dev/ttys058", {"one"}))

    def test_the_only_tab_of_each_of_two_sessions_of_one_name_proves_none(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(out=["Node ~ - work", True]), other="work", one_tab=True,
                                titles={"block:b": "", "block:twin": ""})
        self.none_after(moved)

    def test_a_session_whose_name_ends_like_it_is_another(self):
        # "x - my - work" is the tab x of "my - work", or "x - my" of "work"
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(out=["Node ~ - my - work", True]), other="my - work",
                                titles={"block:b": ""}, one_tab=True)
        self.none_after(moved)

    def test_a_tab_without_a_name_among_others_is_not_proven(self):
        # the window that is left over may be the other tab's, under a newer title
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for windows in ({"main": ["pane a - work", True], "out": ["Node ~ - work", True]},
                        {"main": ["npm test - work", True]}):
            seen = SeenWindows(**windows)
            said, moved = self.went(seen, titles={"block:b": ""})
            self.assertTrue(said.startswith(terms.WENT[1]), said)
            self.assertEqual([m[0] for m in moved], self.ASKED + ["open"])
            # nothing changes by waiting: it is asked once
            self.assertEqual([c[1].get("method") for c in seen.calls if c[0] == "block.method"].count("title"), 1)

    def test_a_title_is_proof_also_next_to_a_session_whose_name_ends_like_it(self):
        for one_tab in (False, True):
            said, moved = self.went(SeenWindows(out=[self.B, True]), other="my - work", one_tab=one_tab)
            self.assertEqual((said, [m[0] for m in moved]), ("focused /dev/ttys058", self.RAISED))

    def test_nor_is_the_only_tab_of_the_session_with_the_longer_name(self):
        # "x - my - terminal" may be the tab "x - my" of "terminal"
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        testkit.patch(self, terms.REX, "quick_session", "none")
        for other, raised in (("terminal", False), ("else", True)):
            seen = SeenWindows(out=["x - my - terminal", True])
            calls = self.rex(windows=3, seen=seen, other=other, titles={"block:q": ""}, quick="my - terminal")
            terms.focus(terms.REX, "ttys059", 5.0)
            self.assertEqual("client.perform" not in [c[0] for c in calls], raised, other)

    def test_an_app_that_names_no_pane_is_not_matched(self):
        # a shell names nothing: " - work" is no name to look for
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        said, moved = self.went(SeenWindows(out=[" - work", True]), titles={"block:b": ""})
        self.none_after(moved)
        self.assertTrue(said.startswith(terms.WENT[1]), said)

    def test_what_macos_hands_over_is_given_back(self):
        freed, made = [], iter(range(1, 99))
        cf = mock.Mock(CFRelease=freed.append, CFStringCreateWithCString=lambda *a: next(made))
        ax = mock.Mock(AXUIElementCreateApplication=lambda pid: next(made),
                       AXUIElementCopyAttributeValue=lambda *a: 1)
        windows = terms._AppWindows(ax, cf, 510, time.monotonic() + 5)
        self.assertEqual(windows.titles(), [])
        windows.close()
        self.assertEqual(sorted(freed), [1, 2])                         # the app and a name, once each
        windows.close()
        self.assertEqual(len(freed), 2)

    def test_macos_is_not_asked_after_the_deadline(self):
        ax = mock.Mock(AXUIElementCreateApplication=lambda pid: 1)
        windows = terms._AppWindows(ax, mock.Mock(), 510, time.monotonic() - 1)
        self.assertEqual(windows.titles(), [])
        self.assertFalse(ax.AXUIElementCopyAttributeValue.called)

    def test_without_the_permission_it_is_as_before(self):                 # control
        said, moved = self.went(None)
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertEqual([m[0] for m in moved], ["client.perform", "session.focus_block", "open"])

    def test_no_permission_no_windows(self):
        # the real one: asked whether it is allowed, and nothing asks you for it
        with terms.app_windows(os.getpid(), time.monotonic() + 1) as seen:
            self.assertIn(None if seen is None else seen.titles(), (None, []))
        testkit.patch(self, engine.terms, "_APPLICATION_SERVICES", "/nowhere/ApplicationServices")
        with terms.app_windows(os.getpid(), time.monotonic() + 1) as seen:
            self.assertIsNone(seen)


class TestAJumpToARexPane(unittest.TestCase):
    """Rex is told by its command line tool, never by Apple Event. The pane is
    the one whose first process is the tty's: Rex's own word, checked with ps."""

    PS = ("500 1 ?? {me} rex\n510 1 ?? {me} Rex\n501 500 ttys057 {me} claude\n"
          "502 500 ttys058 0 login\n503 502 ttys058 {me} zsh\n504 500 ttys059 {me} zsh\n")
    PHONE = {"client_id": "client:phone", "info": {"kind": "app", "platform": "ios"},
             "principal": {"transport": "pairing"}}
    CLI = {"client_id": "client:cli", "principal": {"transport": "unix", "pid": 510}}
    MAC = {"client_id": "client:mac", "info": {"kind": "app", "platform": "macos"},
           "principal": {"transport": "unix", "pid": 510}}

    def rex(self, clients=None, fail=None, lands="block:b", pids=None, ps=None, binary=True,
            opens=0, nowhere=(), clock=None, others=(), windows=1, seen=None, titles=None, other=None,
            one_tab=False, quick="quick-terminal", names=None, owners=None, gives_back=None, settles=99, other_tab=False,
            fronts=0.0, select_too=False):
        """A Rex with sessions s1 (panes a, b in windows w1, w2) and the quick
        terminal's; `fail` maps a method - or (method, id) for one session or pane -
        to (exit code, stdout, stderr) or an exception. `names` maps a process to
        the pane its environment names; `owners` a pane to the program that set its title.
        `gives_back` is (pane, seconds, times): the app gives the focus back to the
        pane its window had, so long after it comes to the front (2026-12-30), and
        for `settles` seconds at most. `other_tab`: pane a's is in front before.
        Rex is the front app `fronts` seconds after `open`. `select_too`: it gives
        the focus back when it is asked for the tab after the pane, too."""
        calls, fail = [], fail or {}
        self.focused, due = [lands], []
        self.leads_at = float("inf")
        self.leads = lambda: time.monotonic() >= self.leads_at
        pids = pids or {"block:a": 501, "block:b": 502, "block:q": 504}
        blocks = {"session:s1": [("block:a", "window:w1"), ("block:b", "window:w2")],
                  "session:q": [("block:q", "window:wq")] + [(b, "window:wq") for b in others]}

        def answer(method, args):
            if method == "target.resolve":
                self.assertEqual(args["kinds"], ["session"])
                held = {b: sid for sid, its in blocks.items() for b, _w in its}
                label = {"session:s1": "work", "session:q": quick}
                return {"results": [
                    {"query": q, "status": "resolved", "target": {
                        "kind": "session", "session_id": held[q], "label": label[held[q]]}}
                    if q in held else {"query": q, "status": "not_found"} for q in args["queries"]]}
            if method == "session.list":
                return {"sessions": [{"session_id": "session:s1", "label": "work"},
                                     {"session_id": "session:q", "label": quick}]
                        + ([{"session_id": "session:s2", "label": other}] if other else [])}
            if method == "session.list_blocks":
                return {"blocks": [dict({"block_id": b, "creator_name": "com.example.web" if "web" in b
                                          else "com.superlogical.terminal"},
                                         **({} if b in nowhere else {"window_id": w}))
                                    for b, w in blocks.get(args["session_id"], [])]}
            if method == "block.method" and args["method"] == "title":
                its = (titles or {}).get(args["block_id"], args["block_id"].replace("block:", "pane "))
                if isinstance(its, BaseException):
                    raise its
                owner = (owners or {}).get(args["block_id"], "claude")
                return dict({"title": its.pop(0) if isinstance(its, list) else its},
                            **({"owner": {"pid": 9, "name": owner}} if owner else {}))
            if method == "block.method":
                pid = pids.get(args["block_id"])
                return {"child": {"pid": pid} if pid else None}
            if method == "client.list":
                return {"clients": [self.PHONE, self.CLI, self.MAC] if clients is None else clients}
            if method == "session.view" and args["session_id"] == "session:q":
                return {"active_window_id": "window:wq",
                        "windows": [{"window_id": "window:wq", "focused_block_id": "block:q"}]}
            if method == "session.view" and args["session_id"] == "session:s2":
                return {"active_window_id": "window:w9",
                        "windows": [{"window_id": "window:w9", "focused_block_id": "block:twin"}]}
            if method == "session.view":
                return {"active_window_id": "window:w1" if other_tab and not any(
                            c[0] == "session.focus_block" for c in calls) else "window:w2",
                        "windows": [{"window_id": "window:w1", "focused_block_id": "block:a"}][one_tab:]
                        + [{"window_id": "window:w2", "focused_block_id": now_focused()}]}
            if method == "session.focus_block" and gives_back:
                self.focused[0] = args["block_id"]
            return {}

        def now_focused():
            if due and 0 <= time.monotonic() - due[0] < settles and self.focused[0] != gives_back[0]:
                due.pop(0)
                self.focused[0] = gives_back[0]
            return self.focused[0]
        self.now_focused = now_focused

        def run(argv, **kw):
            self.assertIsNotNone(kw.get("timeout"), argv)       # never without a deadline
            if clock is not None:
                clock(kw["timeout"])
            if argv[0] == "ps":
                return ps_says(argv, *(ps or (0, self.PS)))
            if argv[0] == "open":
                calls.append(("open", argv[1:], kw))
                self.leads_at = time.monotonic() + fronts
                if gives_back and not opens:
                    due[:] = [self.leads_at + gives_back[1]] * gives_back[2]
                return subprocess.CompletedProcess(argv, opens, "", "/Users/me/secret")
            if argv[:2] == ["lsappinfo", "front"]:
                return subprocess.CompletedProcess(argv, 0, "ASN:0x0-0x1:\n", "")
            if argv[0] == "lsappinfo":
                return subprocess.CompletedProcess(argv, 0, f'"pid"={510 if self.leads() else 77}\n', "")
            self.assertEqual(argv[0], "/fake/rex")
            if not binary:
                raise FileNotFoundError(argv[0])
            self.assertIn("--autostart=false", argv)
            at = argv.index("call")
            method, args = argv[at + 1], json.loads(argv[at + 2])
            if select_too and args.get("action") == "session.select" and TestAJumpToARexPane.asked_for(calls):
                due.append(time.monotonic())
            calls.append((method, args, kw))
            bad = fail.get(method) or fail.get((method, args.get("block_id") or args.get("session_id")))
            if isinstance(bad, BaseException):
                raise bad
            if bad:
                return subprocess.CompletedProcess(argv, bad[0], bad[1], bad[2] if len(bad) > 2 else "")
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer(method, args)), "")
        testkit.patch(self, subprocess, "run", run)
        testkit.patch(self, engine.terms, "REX_CLI", "/fake/rex")
        testkit.patch(self, engine.terms, "tty_names", lambda: {f"16/{n}": f"ttys{n:03d}" for n in range(100)})
        testkit.patch(self, engine.terms, "REX_STAYS", 0.5 if gives_back else 0.0)
        if not getattr(self, "noted", None):            # never what your own list noted
            testkit.patch(self, engine.terms, "tabs_path", lambda: "/nowhere/rex-tabs.json")
        self.read = []

        def buffer(pid):
            self.read.append(int(pid))
            its = (names or {}).get(int(pid))
            return struct.pack("i", 1) + b"/bin/claude\0\0claude\0HOME=/x\0" + (
                f"REX_BLOCK={its}\0".encode() if its else b"") + b"\0"
        testkit.patch(self, engine.terms, "procargs_buffer", buffer)
        self.counted = []
        testkit.patch(self, engine.terms, "windows_of", lambda pids: self.counted.append(set(pids)) or windows)
        if seen is not None:
            seen.calls, seen.leads = calls, self.leads
        testkit.patch(self, engine.terms, "app_windows",
                      lambda pid, end: contextlib.nullcontext(self.assertEqual(pid, 510) or seen))
        return calls

    MOVES = ("client.perform", "session.focus_block", "open")

    def moved(self, calls):
        return [c[:2] for c in calls if c[0] in self.MOVES]

    def test_it_shows_the_tab_then_the_pane_then_the_app(self):
        calls = self.rex()
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        (a, perform), (b, focus), (c, opened) = self.moved(calls)
        self.assertEqual((a, b, c), self.MOVES)
        self.assertEqual((perform["client_id"], perform["action"], perform["args"]),
                         ("client:mac", "session.select",         # the Mac's app: no phone, no tool
                          {"session_id": "session:s1", "window_id": "window:w2"}))
        self.assertEqual(focus, {"session_id": "session:s1", "block_id": "block:b"})
        self.assertEqual(opened, ["-b", "com.superlogical.rex"])

    def test_the_process_table_names_a_real_terminal(self):
        # the real ps and /dev, no fake: the names a session's row has
        main, side = os.openpty()
        self.addCleanup(os.close, main)
        name = os.ttyname(side)
        child = subprocess.Popen(["sleep", "30"], stdin=side, stdout=side, stderr=side, close_fds=True,
                                 start_new_session=True,
                                 preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        os.close(side)
        table, rows = terms.REX._processes(time.monotonic() + 60)
        self.assertEqual(table[child.pid], (os.path.basename(name), os.getuid(), "sleep"))
        self.assertIn((str(child.pid), os.getpid(), ""), rows)
        self.assertEqual(table[1][0], "")                       # launchd has no terminal

    def test_with_several_windows_it_does_not_say_focused(self):
        # a tab pulled out into a window of its own: Rex takes the request, and
        # brings another window to the front - and no answer of its says so
        calls = self.rex(windows=2)
        said = terms.focus(terms.REX, "ttys058", 5.0)
        self.assertEqual(said, "asked Rex for /dev/ttys058 - not in front? Look in Rex's main window, and click"
                               " Go to Window if you see it there")
        self.assertTrue(said.startswith(terms.WENT))
        self.assertEqual([c[0] for c in self.moved(calls)], list(self.MOVES))
        self.assertEqual(self.counted, [{510}])                 # the app's windows, not the server's

    def test_with_one_window_or_none_told_it_says_focused(self):            # control
        for windows in (1, 0, None):
            self.rex(windows=windows)
            self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058", windows)

    def test_another_pane_is_said_with_several_windows_too(self):
        self.rex(windows=3, lands="block:x")
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "asked for /dev/ttys058 but landed on another pane")

    @staticmethod
    def asked_for(calls):
        return [c[1]["block_id"] for c in calls if c[0] == "session.focus_block"]

    def ends_on(self):
        time.sleep(0.25)                    # what Rex does late is done by now
        return self.now_focused()

    def test_a_pane_rex_takes_the_focus_from_is_asked_for_again(self):
        # a tab of seven panes came to the front, and Rex gave the focus back to
        # the pane it had there before (2026-12-30): at once, or a moment later
        for windows, title in ((1, None), (3, "pane c - work")):
            for after in (0.0, 0.2):
                with self.subTest(windows=windows, after=after):
                    calls = self.rex(windows=windows, lands="block:c", gives_back=("block:c", after, 1),
                                     seen=title and SeenWindows(out=[title, True]))
                    said = terms.focus(terms.REX, "ttys058", 5.0)
                    self.assertEqual((said, self.ends_on()), ("focused /dev/ttys058", "block:b"))
                    self.assertEqual(self.asked_for(calls), ["block:b"] * 2)

    def test_it_is_watched_once_its_window_is_there(self):
        # macOS goes to another desktop first: Rex gives the focus back after that
        calls = self.rex(windows=3, lands="block:c", gives_back=("block:c", 0.8, 1),
                         seen=SeenWindows(away={"far": ["pane c - work", True]}, goes=0.7))
        said = terms.focus(terms.REX, "ttys058", 5.0)
        self.assertEqual((said, self.ends_on()), ("focused /dev/ttys058", "block:b"))
        self.assertEqual(len(self.asked_for(calls)), 2)

    TOGGLED = {"client_id": "client:mac", "action": "client.quick_terminal.toggle"}

    def quick(self, **kw):
        """rex(), with the quick terminal on the screen until Rex is told to hide it."""
        calls = self.rex(**kw)
        testkit.patch(self, engine.terms, "_all_windows", lambda on_screen_only=False:
                      [] if self.moved(calls) else [(510, 3, 1600.0, 885.0)])
        return calls

    def test_q_hides_the_quick_terminal_it_is_the_one_pane_of(self):
        calls = self.quick()
        self.assertIs(terms.REX.hide_quick("block:q", 5.0), True)
        self.assertEqual(self.moved(calls), [("client.perform", self.TOGGLED)])

    def test_it_hides_nothing_else(self):
        for block, others, why in (("block:b", (), "a pane of another session"),
                                   ("block:gone", (), "no pane"),
                                   ("block:q", ("block:q2",), "a second pane is in use there")):
            with self.subTest(why):
                calls = self.quick(others=others)
                self.assertIs(terms.REX.hide_quick(block, 5.0), False)
                self.assertEqual(self.moved(calls), [])

    def test_a_session_of_one_pane_is_no_quick_terminal(self):
        calls = self.quick(quick="notes")
        self.assertIs(terms.REX.hide_quick("block:q", 5.0), False)
        self.assertEqual(self.moved(calls), [])

    def test_it_is_hidden_only_when_macos_shows_it_and_only_once(self):
        # (on the screen when you press q, after the look-ups, after the toggle)
        app, small, panel, other = (510, 0, 1446.0, 851.0), (510, 3, 84.0, 77.0), (510, 3, 1600.0, 885.0), (77, 3, 900.0, 900.0)
        gone, shown = [app, small, other], [app, small, panel, other]
        testkit.patch(self, engine.terms, "REX_HIDES", 0.1)
        for name, looks, said, toggled in (
                ("it goes", [shown, shown, gone], True, True),
                # Rex may move it away over some frames, and a look at it then would
                # say that you had shown it again (review)
                ("it goes after a moment", [shown, shown, shown, gone], True, True),
                # Rex has one action for both: on a hidden one it shows it (review)
                ("you hid it since", [shown, gone], True, False),
                # its session can be open in the app's own window (review)
                ("it was not there", [gone], False, False),
                # q must end in the shell then, or no q ends the list (review)
                ("it stays", [shown], False, True),
                ("macOS does not say", [None], True, True)):
            with self.subTest(name):
                calls, left = self.rex(), list(looks)
                testkit.patch(self, engine.terms, "_all_windows", lambda on_screen_only=False, left=left:
                              self.assertTrue(on_screen_only) or (left.pop(0) if len(left) > 1 else left[0]))
                self.assertIs(terms.REX.hide_quick("block:q", 5.0), said)
                self.assertEqual(self.moved(calls), [("client.perform", self.TOGGLED)] if toggled else [])

    def slow_quick(self, each, toggle=None, goes=True, late=0.0):
        """hide_quick, with the time q gives it, where ps and each call of Rex's
        tool take `each` seconds, the one that hides it `toggle`; the window is off
        the screen `late` seconds after that ask if it `goes`: (its answer, the
        toggles, seconds)."""
        now, asked, over = [100.0], [], []

        def clock(timeout):
            takes = toggle if toggle is not None and len(self.calls) and self.calls[-1][0] == "client.list" else each
            if takes is toggle:
                asked.append(1)
            now[0] += min(takes, timeout)
            if takes > timeout:
                raise subprocess.TimeoutExpired("rex", timeout)
        self.calls = self.rex(clock=clock)
        testkit.patch(self, engine.terms, "time", mock.Mock(
            monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
        panel = [(510, 3, 1600.0, 885.0)]

        def windows(on_screen_only=False):
            if (asked or self.moved(self.calls)) and not over:
                over.append(now[0])             # the first look after the ask
            return [] if goes and over and now[0] >= over[0] + late else panel
        testkit.patch(self, engine.terms, "_all_windows", windows)
        said = terms.REX.hide_quick("block:q", terms.HIDE_QUICK)
        return said, len(asked) or len(self.moved(self.calls)), now[0] - 100

    def test_a_busy_mac_hides_it_too(self):
        # each call of Rex's tool took up to 0.9 s, and there are five steps (review)
        for each in (0.1, 0.9, 1.2):
            said, toggles, took = self.slow_quick(each)
            self.assertEqual((said, toggles), (True, 1), each)
        said, toggles, took = self.slow_quick(60)
        self.assertEqual((said, toggles), (False, 0))
        self.assertLessEqual(took, 8)

    def test_a_toggle_with_no_answer_is_judged_by_the_screen(self):
        for goes in (True, False):
            said, toggles, took = self.slow_quick(0.1, toggle=60, goes=goes)
            self.assertEqual((said, toggles), (goes, 1))
            self.assertLessEqual(took, 8)

    def test_an_error_from_the_toggle_is_judged_by_the_screen_too(self):
        for goes in (True, False):
            testkit.patch(self, engine.terms, "REX_HIDES", 0.1)
            calls = self.rex(fail={"client.perform": (1, "", "no")})
            testkit.patch(self, engine.terms, "_all_windows", lambda on_screen_only=False:
                          [] if goes and self.moved(calls) else [(510, 3, 1600.0, 885.0)])
            self.assertIs(terms.REX.hide_quick("block:q", 5.0), goes)

    def test_a_window_that_goes_two_seconds_late_is_hidden(self):
        said, toggles, took = self.slow_quick(0.1, toggle=60, late=2.0)
        self.assertEqual((said, toggles), (True, 1))
        said, toggles, took = self.slow_quick(0.1, late=2.0)
        self.assertEqual((said, toggles), (True, 1))

    def test_ctrl_q_before_the_toggle_leaves_it_where_it_is(self):
        for wanted, moved in ((False, []), (True, [("client.perform", self.TOGGLED)])):
            calls = self.quick()
            self.assertIs(terms.REX.hide_quick("block:q", 5.0, lambda: wanted), wanted)
            self.assertEqual(self.moved(calls), moved)

    def test_whether_it_is_on_the_screen(self):
        panel, app = (510, 3, 1600.0, 885.0), (510, 0, 1446.0, 851.0)
        for on_screen, shown in (([panel, app], True), ([app], False), (None, False)):
            self.rex()
            testkit.patch(self, engine.terms, "_all_windows", lambda on_screen_only=False, on_screen=on_screen:
                          on_screen if on_screen_only else [panel, app])
            self.assertIs(terms.REX.quick_is_shown(5.0), shown)
        self.rex(ps=(1, ""))
        self.assertIs(terms.REX.quick_is_shown(5.0), False)

    def test_a_rex_that_does_not_hide_it_is_a_no(self):
        for bad in ((1, "", "code=refused Remote Control"), subprocess.TimeoutExpired("rex", 1)):
            for method in ("client.perform", "target.resolve"):
                with self.subTest(method, bad=bad):
                    self.rex(fail={method: bad})
                    testkit.patch(self, engine.terms, "_all_windows", lambda on_screen_only=False: None)
                    self.assertIs(terms.REX.hide_quick("block:q", 5.0), False)

    def test_it_is_watched_once_rex_is_the_front_app(self):
        # the window is Rex's own main one at once, and Rex comes in front of the
        # app you are in later: it gives the focus back then (review)
        for title in (None, "pane c - work"):
            with self.subTest(title=title):
                calls = self.rex(windows=1 if title is None else 3, lands="block:c", fronts=0.7,
                                 gives_back=("block:c", 0.05, 1), seen=title and SeenWindows(out=[title, True]))
                said = terms.focus(terms.REX, "ttys058", 5.0)
                self.assertEqual((said, self.ends_on()), ("focused /dev/ttys058", "block:b"))
                self.assertEqual(self.asked_for(calls), ["block:b"] * 2)

    def test_rex_that_stays_behind_another_app_is_not_said_focused(self):
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for title in (None, "pane c - work"):
            with self.subTest(title=title):
                self.rex(windows=1 if title is None else 3, lands="block:c", fronts=99,
                         gives_back=("block:c", 0.0, 0), seen=title and SeenWindows(out=[title, True]))
                self.assertFalse(terms.focus(terms.REX, "ttys058", 5.0).startswith("focused"))

    def test_the_pane_is_looked_at_after_the_last_ask_for_its_tab(self):
        # a known window that does not come up: Rex is asked for the tab, and
        # gave the focus back after the last look (review)
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        calls = self.rex(windows=3, lands="block:c", gives_back=("block:c", 0.0, 0), select_too=True,
                         seen=SeenWindows(out=["pane c - work", True], stays=True))
        said = terms.focus(terms.REX, "ttys058", 5.0)
        self.assertTrue(said.startswith(terms.WENT[1]), said)
        self.assertEqual((self.ends_on(), len(self.asked_for(calls))), ("block:b", 2))

    def test_a_tab_rex_does_not_show_again_leaves_the_pane_watched(self):
        # that ask is for a notice only (review 3)
        testkit.patch(self, engine.terms, "REX_TAB_WAIT", 0.2)
        for bad in ((1, "", "no"), subprocess.TimeoutExpired("rex", 1)):
            with self.subTest(bad):
                calls = self.rex(windows=3, lands="block:c", gives_back=("block:c", 0.0, 1),
                                 fail={"client.perform": bad},
                                 seen=SeenWindows(out=["pane c - work", True], stays=True))
                said = terms.focus(terms.REX, "ttys058", 5.0)
                self.assertTrue(said.startswith(terms.WENT[1]), said)
                self.assertEqual((self.ends_on(), len(self.asked_for(calls))), ("block:b", 2))

    def test_a_pane_rex_keeps_taking_the_focus_from_is_said(self):
        calls = self.rex(lands="block:c", gives_back=("block:c", 0.0, 99))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "asked for /dev/ttys058 but landed on another pane")
        self.assertEqual(len(self.asked_for(calls)), 3)

    def test_a_window_that_takes_a_moment_to_settle(self):
        # both asks were used up in a few ms (review)
        calls = self.rex(lands="block:c", gives_back=("block:c", 0.0, 99), settles=0.15)
        said = terms.focus(terms.REX, "ttys058", 5.0)
        self.assertEqual((said, self.ends_on()), ("focused /dev/ttys058", "block:b"))
        self.assertEqual(len(self.asked_for(calls)), 3)

    def test_a_pane_you_go_to_meanwhile_keeps_the_focus(self):
        # not one that had it before: you chose it (review)
        calls = self.rex(lands="block:c", gives_back=("block:x", 0.0, 1))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "asked for /dev/ttys058 but landed on another pane")
        self.assertEqual((self.ends_on(), self.asked_for(calls)), ("block:x", ["block:b"]))

    def test_the_pane_of_its_tab_and_the_one_in_front_had_it_before(self):
        for pane, title in itertools.product(("block:a", "block:c"), (None, "pane c - work")):
            with self.subTest(pane, title=title):
                calls = self.rex(lands="block:c", gives_back=(pane, 0.0, 1), other_tab=True,
                                 seen=title and SeenWindows(out=[title, True]))
                said = terms.focus(terms.REX, "ttys058", 5.0)
                self.assertEqual((said, self.ends_on()), ("focused /dev/ttys058", "block:b"))
                self.assertEqual(len(self.asked_for(calls)), 2)

    def test_a_pane_that_stays_is_asked_for_once(self):                   # control
        calls = self.rex(lands="block:c", gives_back=("block:c", 0.0, 0))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        self.assertEqual(self.asked_for(calls), ["block:b"])

    def test_time_used_up_while_it_is_watched(self):
        # what was seen last is said; when nothing was, that Rex gave no answer
        # (the first look is the one before the jump)
        for looks, times, said in ((2, 0, "focused /dev/ttys058"),
                                   (2, 1, "asked for /dev/ttys058 but landed on another pane"),
                                   (1, 0, "Rex did not answer in 5s")):
            with self.subTest(looks=looks, times=times):
                self.rex(gives_back=("block:c", 0.0, times), lands="block:c")
                real, seen = terms.REX._call, []

                def call(end, method, args=None, real=real, seen=seen, looks=looks):
                    if method == "session.view":
                        seen.append(method)
                        if len(seen) > looks:
                            raise subprocess.TimeoutExpired("rex", 1)
                    return real(end, method, args)
                with mock.patch.object(terms.REX, "_call", call):
                    self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), said)
                self.assertEqual(len(seen), looks + 1)

    def test_the_pane_is_looked_up_before_the_app(self):
        # with the app closed, a tty of no pane is still "not found"
        self.rex(clients=[], pids={"block:a": 501, "block:b": 999, "block:q": 504})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "not found: /dev/ttys058")
        self.assertIn("quick terminal", terms.focus(terms.REX, "ttys059", 5.0))

    def named(self, **kw):
        """A busy Rex of 40 other panes, where claude (503, in the shell 502)
        has the pane it runs in in its environment."""
        return self.rex(names={503: "block:b"}, others=[f"block:x{i}" for i in range(40)], **kw)

    def test_the_pane_its_process_names_is_asked_for_alone(self):
        # 33 calls, 8 at a time, took 3 s on a busy Mac, and the jump ended
        # before Rex was brought to the front (2026-12-29)
        calls = self.named()
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        before = [(m, a) for m, a, _kw in calls][:[m for m, _a, _kw in calls].index("client.list")]
        self.assertEqual(before, [
            ("target.resolve", {"kinds": ["session"], "queries": ["block:b"]}),
            ("session.list_blocks", {"session_id": "session:s1"}),
            ("block.method", {"session_id": "session:s1", "block_id": "block:b", "method": "process"})])

    def test_a_jump_ends_in_time_on_a_busy_mac(self):
        for name, start, says in (("named", self.named, "focused /dev/ttys058"),
                                  ("control: every pane is asked", lambda **kw: self.rex(
                                      others=[f"block:x{i}" for i in range(40)], **kw), None)):
            with self.subTest(name):
                now, lock = [100.0], threading.Lock()

                def clock(_timeout, now=now, lock=lock):
                    with lock:
                        now[0] += 0.25
                testkit.patch(self, engine.terms, "time", mock.Mock(monotonic=lambda now=now: now[0]))
                calls = start(clock=clock)
                said = terms.focus(terms.REX, "ttys058", 5.0)
                if says:
                    self.assertEqual(said, says)
                    self.assertEqual([m for m, _a in self.moved(calls)], list(self.MOVES))
                else:
                    self.assertFalse(said.startswith("focused"), said)

    def test_the_pane_a_process_names_is_only_where_to_look_first(self):
        # started from pane a, claude in pane b still names a: b is shown
        for name in ("block:a", "block:q", "block:gone"):
            with self.subTest(name):
                calls = self.rex(names={502: name, 503: name})
                self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
                self.assertEqual([a["block_id"] for m, a, _kw in calls if m == "session.focus_block"], ["block:b"])

    def test_one_of_two_names_on_its_terminal_is_enough(self):
        self.rex(names={502: "block:a", 503: "block:b"}, others=["block:x"], fail={("block.method", "block:x"): (1, "", "")})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")

    def test_a_first_look_that_fails_leaves_the_whole_search(self):
        for bad in ((1, "", "no such method"), (3, "", ""), (0, "not json"), (0, "{}"), (0, '{"results": null}'),
                    (0, '{"results": [{"query": "block:b", "status": "ambiguous", "target": null}]}'),
                    (0, '{"results": [{"query": "block:b", "target": {"kind": "session", "label": ""}}]}'),
                    subprocess.TimeoutExpired("rex", 1)):
            with self.subTest(bad):
                calls = self.rex(names={503: "block:b"}, fail={"target.resolve": bad})
                self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
                self.assertIn("target.resolve", [m for m, _a, _kw in calls])

    def test_a_first_look_that_failed_is_not_why_there_is_no_pane(self):
        self.rex(names={503: "block:b"}, fail={"target.resolve": (1, "", "")},
                 pids={"block:a": 501, "block:b": 999, "block:q": 504})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "not found: /dev/ttys058")

    def test_a_named_pane_in_the_quick_terminal_is_not_pulled_out(self):
        calls = self.rex(names={504: "block:q"})
        self.assertEqual(terms.focus(terms.REX, "ttys059", 5.0), "it is in Rex's quick terminal - open that")
        self.assertEqual(self.moved(calls), [])
        self.assertNotIn("session.list", [m for m, _a, _kw in calls])

    def test_a_named_pane_in_no_tab_moves_nothing(self):
        calls = self.rex(names={503: "block:b"}, nowhere=("block:b",))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "not found: /dev/ttys058")
        self.assertEqual(self.moved(calls), [])

    def test_only_its_own_terminal_s_processes_are_read(self):
        # an environment holds secrets: no other process's is touched, nor
        # root's (502, login), which macOS does not give
        self.rex(names={503: "block:b"})
        terms.focus(terms.REX, "ttys058", 5.0)
        self.assertEqual(self.read, [503])

    def test_no_pane_of_that_process_moves_nothing(self):
        calls = self.rex(pids={"block:a": 501, "block:b": 999, "block:q": 504})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "not found: /dev/ttys058")
        self.assertEqual(self.moved(calls), [])

    def test_the_quick_terminal_is_not_pulled_into_a_window(self):
        calls = self.rex()
        self.assertEqual(terms.focus(terms.REX, "ttys059", 5.0), "it is in Rex's quick terminal - open that")
        self.assertEqual(self.moved(calls), [])

    def test_it_says_where_to_allow_it(self):
        calls = self.rex(fail={"client.perform": (
            1, "", "Rex.app is not accepting actions. Turn on Remote Control in its Settings."
                   " (status=403 code=refused)")})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "Rex refused - turn on Remote Control in Rex: Settings > General")
        self.assertEqual([m for m, _a in self.moved(calls)], ["client.perform"])     # nothing after it

    def test_another_refusal_is_not_about_that_setting(self):           # control
        self.rex(fail={"client.perform": (1, "", "Rex.app has no window to act in. (code=refused)")})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "Rex refused to show it - open a Rex window, then try again")

    def test_one_other_session_or_pane_does_not_stop_it(self):
        for name, bad in (("closed since", (3, "", "gone")), ("broken", (1, "", "x")),
                          ("never answers", subprocess.TimeoutExpired("rex", 1))):
            for at in (("session.list_blocks", "session:q"), ("block.method", "block:a")):
                with self.subTest(name, at=at):
                    self.rex(fail={at: bad})
                    self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")

    def test_not_found_is_said_only_when_every_pane_answered(self):
        stuck = subprocess.TimeoutExpired("rex", 1)
        for at, bad, says in (("block.method", (4, "", ""), "Rex's server did not answer (exit 4)"),
                              ("session.list_blocks", (4, "", ""), "Rex's server did not answer (exit 4)"),
                              (("block.method", "block:b"), stuck, "one of Rex's panes did not answer"),
                              (("block.method", "block:b"), (3, "", ""), "not found: /dev/ttys058")):   # it closed
            with self.subTest(at, bad=bad):
                calls = self.rex(fail={at: bad})
                self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), says)
                self.assertEqual(self.moved(calls), [])

    def test_no_process_list_is_not_not_found(self):
        for ps in ((1, ""), (0, ""), (1, self.PS.splitlines()[0] + "\n")):
            with self.subTest(ps):
                calls = self.rex(ps=ps)
                self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                                 "could not read the process list (ps)")
                self.assertEqual(self.moved(calls), [])

    def test_a_pane_in_no_tab_moves_nothing(self):
        calls = self.rex(nowhere=("block:b",))
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "not found: /dev/ttys058")
        self.assertEqual(self.moved(calls), [])

    def test_rex_not_brought_to_the_front_is_not_focused(self):
        # "focused" also marks a finished turn as looked at
        self.rex(opens=1)
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "Rex has it, but macOS did not bring Rex to the front (open exit 1)")

    def test_every_call_shares_one_deadline(self):
        now, left, lock = [100.0], [], threading.Lock()

        def clock(timeout):
            with lock:
                left.append((timeout, 105.0 - now[0]))
                now[0] += 0.3
        testkit.patch(self, engine.terms, "time", mock.Mock(monotonic=lambda: now[0]))
        self.rex(clock=clock)
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        self.assertGreater(len(left), 8)
        for timeout, was_left in left:
            self.assertLessEqual(timeout, was_left + 0.3 * 8 + 0.001)       # eight at a time
        self.assertLess(left[-1][0], terms.REX_FINISH)

    def test_nothing_starts_after_the_deadline(self):
        now, starts, lock = [100.0], [], threading.Lock()

        def clock(_timeout):
            with lock:
                starts.append(now[0])
                now[0] += 0.3
        testkit.patch(self, engine.terms, "time", mock.Mock(monotonic=lambda: now[0]))
        calls = self.rex(clock=clock, others=[f"block:x{i}" for i in range(60)],
                         fail={"block.method": subprocess.TimeoutExpired("rex", 1)})
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "one of Rex's panes did not answer")
        self.assertEqual(self.moved(calls), [])
        # eight at a time: one may start just as the others use up the rest
        self.assertLess(max(starts), 105.0 + 0.3 * 8)
        self.assertLess(len(starts), 30)

    def test_only_a_terminal_is_asked_for_its_process(self):
        calls = self.rex(others=["block:web"])
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "focused /dev/ttys058")
        asked = {a["block_id"] for m, a, _kw in calls if m == "block.method"}
        self.assertEqual(asked, {"block:a", "block:b", "block:q"})

    def test_one_pane_may_not_use_up_the_deadline(self):
        calls = self.rex()
        terms.focus(terms.REX, "ttys058", 5.0)
        waits = [kw["timeout"] for m, _a, kw in calls if m in ("session.list_blocks", "block.method")]
        self.assertEqual(len(waits), 5)
        self.assertLessEqual(max(waits), terms.REX_PANE_WAIT)

    def test_the_app_is_not_open(self):
        calls = self.rex(clients=[self.PHONE, self.CLI])
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "Rex is not open - open it, then try again")
        self.assertEqual(self.moved(calls), [])

    def test_another_pane_in_front_is_not_focused(self):
        self.rex(lands="block:z")
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0),
                         "asked for /dev/ttys058 but landed on another pane")

    def test_what_went_wrong_is_a_code_never_rex_s_text(self):
        secret = "no open block /Users/me/secret"
        for bad, says in (((3, "", secret), "Rex could not do it (exit 3)"),
                          ((4, "", secret), "Rex's server did not answer (exit 4)"),
                          ((0, "not json"), "Rex said something ccwho cannot read"),
                          (subprocess.TimeoutExpired("rex", 1), "Rex did not answer in 5s"),
                          (PermissionError("/x"), "could not run Rex's command line tool (PermissionError)")):
            with self.subTest(says):
                calls = self.rex(fail={"session.list": bad})
                self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), says)
                self.assertEqual(self.moved(calls), [])

    def test_no_command_line_tool(self):
        self.rex(binary=False)
        self.assertEqual(terms.focus(terms.REX, "ttys058", 5.0), "Rex's command line tool was not found")

    def test_its_calls_do_not_inherit_the_pane_ccwho_runs_in(self):
        for name in ("REX_BLOCK", "REX_SERVER", "REX_SESSION", "REX_CLIENT"):
            old = os.environ.get(name)
            os.environ[name] = "other"
            self.addCleanup(lambda n=name, o=old: os.environ.pop(n, None) if o is None
                            else os.environ.__setitem__(n, o))
        calls = self.rex()
        terms.focus(terms.REX, "ttys058", 5.0)
        for method, _args, kw in calls:
            if method != "open":
                self.assertEqual([k for k in kw["env"] if k.startswith("REX_")], [], method)
                self.assertIn("HOME", kw["env"])


class TestABackgroundAskChecksTheAppInsideTheScript(unittest.TestCase):
    """ps says the app runs; quit in the moment after, and `tell application`
    would start it again - osascript starts an app when it compiles a tell,
    before any `is running` check in the same script runs (probe 2026-09-29:
    TextEdit started). So the gate sends the tell inside `run script`, behind
    the check, and "not running" comes back as a refusal (D13)."""

    INNER = 'tell application "iTerm2"\n  return "a \\"quote\\" and a \\\\"\nend tell\n'

    def test_the_tell_is_inside_run_script_behind_the_check(self):
        script = terms.guarded(terms.TERMINAL, self.INNER)
        self.assertTrue(script.startswith('if application "Terminal" is running then\n'))
        self.assertIn("run script ", script)
        self.assertNotIn("\ntell application", script, "a tell outside run script")

    def test_the_inner_script_survives_the_quoting(self):
        script = terms.guarded(terms.ITERM2, self.INNER)
        lit = script[script.index("run script ") + len("run script "):script.index("\nend if")]
        self.assertTrue(lit.startswith('"') and lit.endswith('"'), lit)
        unescaped = re.sub(r'\\(.)', lambda m: {"n": "\n"}.get(m.group(1), m.group(1)), lit[1:-1])
        self.assertEqual(unescaped, self.INNER)

    def stub(self, text):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "osascript")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\nprintf "%%s" "$2" > "%s/sent"\n%s\n' % (tmp, text))
        os.chmod(path, 0o755)
        saved = (terms.STATE_DIR, terms.OSASCRIPT, terms.app_snapshot)
        self.addCleanup(lambda: [setattr(terms, n, v) for n, v in
                                 zip(("STATE_DIR", "OSASCRIPT", "app_snapshot"), saved)])
        terms.STATE_DIR, terms.OSASCRIPT = os.path.join(tmp, "state"), path
        terms.app_snapshot = lambda: ("  PID   UID UCOMM\n  100 %d iTerm2\n  400 %d Terminal\n"
                                      % (self.ME, self.ME))
        return tmp

    ME = os.getuid()

    def test_the_gate_sends_the_guarded_script(self):
        tmp = self.stub('echo "ttys050\tname"')
        why = {}
        self.assertEqual(REAL_ASK(["-e", self.INNER], app=terms.TERMINAL, why=why), "ttys050\tname\n")
        with open(os.path.join(tmp, "sent")) as fh:
            self.assertEqual(fh.read(), terms.guarded(terms.TERMINAL, self.INNER))

    def test_an_app_gone_before_the_script_ran_is_a_refusal(self):
        self.stub('echo "%s"' % terms.NOT_RUNNING)
        why = {}
        self.assertIsNone(REAL_ASK(["-e", self.INNER], app=terms.TERMINAL, why=why))
        self.assertEqual(why.get("refused"), "not-running")
        self.assertIs(why.get("asked"), False, "no event reached the app")

    def test_a_quarantine_is_one_app_s(self):
        # one state dir for both apps: Terminal.app stuck (-1712) stops asks to
        # it, never to iTerm2 - and iTerm2 answering does not free Terminal.app
        self.stub('case "$2" in *\'"Terminal"\'*) echo "execution error: AppleEvent timed out.'
                  ' (-1712)" >&2; exit 1;; *) echo ok;; esac')
        self.assertIsNone(REAL_ASK(["-e", "x"], app=terms.TERMINAL))
        why = {}
        self.assertIsNone(REAL_ASK(["-e", "x"], app=terms.TERMINAL, why=why))
        self.assertEqual(why.get("refused"), "stuck")
        self.assertEqual(REAL_ASK(["-e", "x"], app=terms.ITERM2), "ok\n")
        why = {}
        self.assertIsNone(REAL_ASK(["-e", "x"], app=terms.TERMINAL, why=why))
        self.assertEqual(why.get("refused"), "stuck", "iTerm2's answer freed Terminal.app")

    def test_a_malformed_ask_raises_before_the_gate_changes(self):
        tmp = self.stub("echo ok")
        with self.assertRaises(ValueError):
            REAL_ASK(["-e", "a", "-e", "b"], app=terms.ITERM2)
        state = os.path.join(tmp, "state")
        self.assertEqual([n for n in os.listdir(state) if not n.endswith(".lock")]
                         if os.path.isdir(state) else [], [])

    def test_the_guarded_scripts_compile(self):
        # compiling starts no app in this form (the tell is a string): osacompile
        # proves the quoting keeps every background script valid AppleScript
        import tempfile
        for app, script in ((terms.ITERM2, terms.ITERM2.titles_script()),
                            (terms.ITERM2, terms.ITERM2.panes_script()),
                            (terms.TERMINAL, terms.TERMINAL.titles_script())):
            with self.subTest(app=app.key), tempfile.NamedTemporaryFile(suffix=".scpt") as out:
                done = subprocess.run(["osacompile", "-o", out.name, "-e", terms.guarded(app, script)],
                                      capture_output=True, text=True, timeout=20)
                self.assertEqual(done.returncode, 0, done.stderr)



class TestWhatTheLastAskCameTo(unittest.TestCase):
    """doctor reads what an app's gate recorded of the list's own asks
    (gate_says) - it asks nothing itself: the first Apple Event to an app
    shows macOS's prompt (D7). Read from the files only (review of slices
    4-5: doctor used to ask Terminal.app, and so did setup)."""

    ME = os.getuid()
    stub = TestABackgroundAskChecksTheAppInsideTheScript.stub
    RUNS = "  PID   UID UCOMM\n  400 %d Terminal\n" % os.getuid()

    def says(self, procs=None):
        def nothing(*a, **k):
            raise AssertionError("gate_says started a process")
        undo = [testkit.patch(self, subprocess, "Popen", nothing),
                testkit.patch(self, subprocess, "run", nothing)]
        try:
            return terms.gate_says(terms.TERMINAL, procs=self.RUNS if procs is None else procs)
        finally:
            for u in reversed(undo):            # the test's own asks start processes
                u()

    def ask(self, text):
        self.stub(text)
        REAL_ASK(["-e", "x"], app=terms.TERMINAL)

    def stub_again(self, text):
        """A new osascript stub in the same state dir."""
        with open(terms.OSASCRIPT, "w") as fh:
            fh.write('#!/bin/sh\n%s\n' % text)

    def test_never_asked(self):
        self.stub("echo 1")
        self.assertIsNone(self.says())

    def test_answered(self):
        self.ask("echo 1")
        self.assertEqual(self.says(), "answered")

    def test_refused(self):
        self.ask('echo "execution error: Not authorized. (-1743)" >&2; exit 1')
        self.assertEqual(self.says(), "refused")

    def test_refused_and_settled_by_a_later_ask(self):
        self.ask('echo "execution error: Not authorized. (-1743)" >&2; exit 1')
        REAL_ASK(["-e", "x"], app=terms.TERMINAL)     # settles the first, then waits: not sent
        self.assertEqual(self.says(), "refused")

    def test_a_timeout_records_when_it_asks_again(self):
        # doctor says when (terms.STUCK_RETRY), not "has stopped asking"
        self.ask('echo "execution error: AppleEvent timed out. (-1712)" >&2; exit 1')
        got = terms.gate_retry_at(terms.TERMINAL)
        self.assertTrue(time.time() + terms.STUCK_RETRY - 30 < got <= time.time() + terms.STUCK_RETRY, got)

    def test_an_unsettled_timeout_has_no_retry_time_yet(self):
        # its -1712 came back and no ask has settled it: the next ask starts
        # a wait, so there is no time to tell yet (review 3 of env-panes)
        self.stub("echo 1")
        os.makedirs(terms.STATE_DIR, exist_ok=True)
        first = {"pending": True, "asked_pid": 400, "boot": terms.boot_id()}
        # the try after a wait that is over, timed out again
        again = dict(first, quarantine=400, last_error="-1712", strikes=1,
                     retry_at=time.time() - 5, slow=True)
        for state in (first, again):
            for name, text in (("json", json.dumps(state)), ("status", "1\n"),
                               ("err", "AppleEvent timed out. (-1712)"), ("out", "")):
                with open(terms._gate_path(terms.TERMINAL, name), "w") as fh:
                    fh.write(text)
            self.assertEqual(self.says(), "stuck", state)
            self.assertIsNone(terms.gate_retry_at(terms.TERMINAL), state)

    def gate_files(self, state, **files):
        """The Terminal.app gate as an ask left it: its state and its files."""
        self.stub("echo 1")
        os.makedirs(terms.STATE_DIR, exist_ok=True)
        with open(terms._gate_path(terms.TERMINAL, "json"), "w") as fh:
            json.dump(dict(state, boot=terms.boot_id()), fh)
        for name, text in files.items():
            with open(terms._gate_path(terms.TERMINAL, name), "w") as fh:
                fh.write(text)

    SHUT = {"quarantine": 400, "asked_pid": 400, "last_error": "-1712", "strikes": 1,
            "pending": True}

    def test_a_try_that_ended_with_no_code_reads_as_stuck_before_and_after(self):
        # _settle keeps such a gate shut, as stuck: gate_says must say so
        # before the next ask settles it too (review 4 of env-panes)
        for files in ({"status": "1\n", "err": ""}, {"err": ""}):          # killed; wrapper died
            self.gate_files(dict(self.SHUT, retry_at=time.time() - 5), **files)
            self.assertEqual(self.says(), "stuck", files)
            REAL_ASK(["-e", "x"], app=terms.TERMINAL)
            self.assertEqual(self.says(), "stuck", files)

    def test_a_try_with_no_code_names_the_quarantined_copies(self):
        # the try may reach two copies; the quarantine names the one that shut
        # it - with that one gone, ask asks at once, so it is not stuck (review 5)
        self.gate_files(dict(self.SHUT, asked_pid=[400, 500], retry_at=time.time() - 5),
                        status="1\n", err="")
        only_500 = "  PID   UID UCOMM\n  500 %d Terminal\n" % self.ME
        self.assertIsNone(self.says(procs=only_500))
        self.assertEqual(self.says(procs=only_500 + "  400 %d Terminal\n" % self.ME), "stuck")

    def test_a_status_left_after_its_settle_has_no_retry_time(self):
        # settled, but its status file not removed: the next ask settles it
        # again and the wait doubles - the time on record is not the one
        self.gate_files({"quarantine": 400, "asked_pid": 400, "last_error": "-1712", "strikes": 1,
                         "retry_at": time.time() + 600},
                        status="1\n", err="AppleEvent timed out. (-1712)")
        self.assertIsNone(terms.gate_retry_at(terms.TERMINAL))

    def test_with_no_quarantine_it_reads_as_failed(self):                     # control
        self.gate_files({"asked_pid": 400, "pending": True}, status="1\n", err="")
        self.assertEqual(self.says(), "failed")
        REAL_ASK(["-e", "x"], app=terms.TERMINAL)
        self.assertEqual(self.says(), "failed")

    def test_a_try_in_flight_or_whose_wrapper_died_has_no_retry_time(self):
        # pending, no status file: the next ask decides (review 4)
        self.gate_files(dict(self.SHUT, retry_at=time.time() - 5), err="AppleEvent timed out. (-1712)")
        self.assertIsNone(terms.gate_retry_at(terms.TERMINAL))

    def test_a_settled_wait_that_is_over_keeps_its_time(self):              # control
        self.ask('echo "execution error: AppleEvent timed out. (-1712)" >&2; exit 1')
        state = json.loads(open(terms._gate_path(terms.TERMINAL, "json")).read())
        state["retry_at"] = time.time() - 5
        with open(terms._gate_path(terms.TERMINAL, "json"), "w") as fh:
            json.dump(state, fh)
        self.assertLess(terms.gate_retry_at(terms.TERMINAL), time.time())

    def test_no_retry_time_without_a_quarantine(self):                     # control
        self.ask("echo 1")
        self.assertIsNone(terms.gate_retry_at(terms.TERMINAL))
        self.ask('echo "execution error: Not authorized. (-1743)" >&2; exit 1')
        self.assertIsNone(terms.gate_retry_at(terms.TERMINAL))

    def test_stuck_while_that_copy_runs(self):
        self.ask('echo "execution error: AppleEvent timed out. (-1712)" >&2; exit 1')
        self.assertEqual(self.says(), "stuck")
        restarted = "  PID   UID UCOMM\n  401 %d Terminal\n" % self.ME
        self.assertIsNone(self.says(restarted), "a new copy has not been asked")

    def test_the_app_quit_before_the_script_ran(self):
        self.ask('echo "%s"' % terms.NOT_RUNNING)
        self.assertIsNone(self.says())

    def test_another_error(self):
        self.ask('echo "execution error: odd. (-1728)" >&2; exit 1')
        self.assertEqual(self.says(), "failed")

    def state(self, **fields):
        """A gate state as an ask leaves it, in the stub's state dir."""
        import json
        tmp = self.stub("echo 1")
        d = os.path.join(tmp, "state")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, terms.TERMINAL.gate + ".json"), "w") as fh:
            json.dump(fields, fh)
        return d

    def hold_the_lock(self, d):
        import fcntl
        fd = os.open(os.path.join(d, terms.TERMINAL.gate + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    # review 2 of slices 4-5: an ask in flight, an ask whose wrapper died, and
    # what another boot left
    def age(self, d, seconds):
        """The gate's record made `seconds` ago."""
        path = os.path.join(d, terms.TERMINAL.gate + ".json")
        t = time.time() - seconds
        os.utime(path, (t, t))

    def test_an_ask_timed_out_whose_osascript_runs_is_slow(self):
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        d = self.state(asked_pid=400, pending=True, slow=True, boot="NOW")
        self.hold_the_lock(d)
        self.assertEqual(self.says(), "slow")

    def test_an_ask_in_flight_longer_than_any_may_take_is_slow(self):
        # its list was killed while it waited: no one marked it slow
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        d = self.state(asked_pid=400, pending=True, boot="NOW")
        self.hold_the_lock(d)
        self.age(d, terms.ASK_LONGEST + 5)
        self.assertEqual(self.says(), "slow")

    def test_a_healthy_ask_in_flight_is_not_slow(self):
        # review 3 of slices 4-5: every ask is pending while it runs - one
        # inside its time reads as what was recorded before it
        import threading
        self.ask("echo 1")                                  # answered before
        self.stub_again("sleep 0.6; echo 1")
        seen, done, raised = [], threading.Event(), []

        def work():
            try:
                REAL_ASK(["-e", "x"], app=terms.TERMINAL, timeout=5)
            except BaseException as ex:             # said below, never a hang
                raised.append(ex)
            finally:
                done.set()
        worker = threading.Thread(target=work)
        worker.start()
        deadline = time.time() + 10
        while not done.is_set() and time.time() < deadline:
            held = terms._lock_held(terms.TERMINAL)
            seen.append((held, terms.gate_says(terms.TERMINAL, procs=self.RUNS)))
            time.sleep(0.05)
        worker.join(10)
        self.assertEqual(raised, [])
        self.assertTrue(done.is_set(), "the ask did not end")
        self.assertNotIn("slow", [says for _held, says in seen])
        # the in-flight reading ran: while the ask held the lock, nothing
        # was known yet of this app but an answer from before - None
        self.assertIn((True, None), seen)

    def in_flight(self, **fields):
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        d = self.state(asked_pid=400, pending=True, boot="NOW", **fields)
        self.hold_the_lock(d)
        return self.says()

    def test_an_ask_in_flight_after_a_refusal_is_refused(self):
        self.assertEqual(self.in_flight(last_error="-1743"), "refused")

    def test_a_first_ask_in_flight_is_not_known(self):
        # never answered: not "answered", not "slow" (review 4 of slices 4-5)
        self.assertIsNone(self.in_flight())

    def test_a_dead_wrapper_is_read_by_what_its_osascript_wrote(self):
        # review 3 of slices 4-5: as the next ask settles it - the err file
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        for err, want in (("execution error: No. (-1743)", "refused"),
                          ("execution error: timed out. (-1712)", "stuck"),
                          ("", "failed")):
            d = self.state(asked_pid=400, pending=True, slow=True, boot="NOW")
            with open(os.path.join(d, terms.TERMINAL.gate + ".err"), "w") as fh:
                fh.write(err)
            self.assertEqual(self.says(), want, err)

    def test_no_boot_to_compare_keeps_stuck(self):
        # boot_id() unreadable: as ask does, the quarantine holds
        testkit.patch(self, engine.terms, "boot_id", lambda: None)
        self.state(asked_pid=400, quarantine=400, last_error="-1712", boot="OLD")
        self.assertEqual(self.says(), "stuck")

    def test_a_reader_is_not_a_holder(self):
        # two doctors reading at once: a shared look sees the lock free
        import fcntl
        d = self.state(asked_pid=400, pending=True, slow=True)
        fd = os.open(os.path.join(d, terms.TERMINAL.gate + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)
        self.assertIs(terms._lock_held(terms.TERMINAL), False)

    def test_a_late_answer_dates_the_record(self):
        d = self.state(asked_pid=400)
        self.age(d, 600)
        with open(os.path.join(d, terms.TERMINAL.gate + ".status"), "w") as fh:
            fh.write("0\n")
        self.assertLess(time.time() - terms.gate_when(terms.TERMINAL), 30)

    def test_one_whose_osascript_is_gone_failed(self):
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        self.state(asked_pid=400, pending=True, boot="NOW")
        self.assertEqual(self.says(), "failed")                   # the lock is free
        self.state(asked_pid=400, pending=True, slow=True, boot="NOW")
        self.assertEqual(self.says(), "failed")

    def test_stuck_in_another_boot_is_not(self):
        testkit.patch(self, engine.terms, "boot_id", lambda: "NOW")
        self.state(asked_pid=400, quarantine=400, last_error="-1712", boot="OLD")
        self.assertIsNone(self.says())
        self.state(asked_pid=400, quarantine=400, last_error="-1712", boot="NOW")
        self.assertEqual(self.says(), "stuck")                                  # control

    def test_stuck_when_ps_could_not_be_read(self):
        self.ask('echo "execution error: AppleEvent timed out. (-1712)" >&2; exit 1')
        self.assertEqual(self.says(procs=""), "stuck")

    def test_a_real_answer_after_the_app_quit_first(self):
        # one state dir for both asks: the sentinel first, an answer after
        self.ask('d=$(dirname "$0"); if [ -f "$d/once" ]; then echo 1;'
                 ' else touch "$d/once"; echo "%s"; fi' % terms.NOT_RUNNING)
        self.assertIsNone(self.says())
        REAL_ASK(["-e", "x"], app=terms.TERMINAL)
        self.assertEqual(self.says(), "answered")

    def test_a_list_killed_while_its_ask_waits(self):
        # the osascript lives on in a session of its own: slow while it
        # runs, what it ends with after
        import sys
        tmp = self.stub('sleep 1; echo "execution error: No. (-1743)" >&2; exit 1')
        code = ("import os, sys, ccwho_terms as t\n"
                "t.STATE_DIR, t.OSASCRIPT = sys.argv[1], sys.argv[2]\n"
                "t.app_snapshot = lambda: '  PID   UID UCOMM\\n  400 %d Terminal\\n' % os.getuid()\n"
                "t.ask(['-e', 'x'], app=t.TERMINAL, timeout=10)\n")
        state = os.path.join(tmp, "state")
        child = subprocess.Popen([sys.executable, "-c", code, state, os.path.join(tmp, "osascript")],
                                 cwd=REPO, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.addCleanup(lambda: (child.poll() is None and child.kill(), child.wait(timeout=10)))
        deadline = time.time() + 5
        while not os.path.exists(os.path.join(tmp, "sent")) and time.time() < deadline:
            time.sleep(0.02)
        child.kill()
        child.wait(timeout=10)
        self.age(state, terms.ASK_LONGEST + 5)       # no one marked it slow: its age does
        self.assertEqual(self.says(), "slow")
        status = os.path.join(state, terms.TERMINAL.gate + ".status")
        while not os.path.exists(status) and time.time() < deadline + 5:
            time.sleep(0.05)
        self.assertEqual(self.says(), "refused")

    def test_how_old_the_record_is(self):
        self.ask("echo 1")
        age = time.time() - terms.gate_when(terms.TERMINAL)
        self.assertTrue(0 <= age < 30, age)
        self.stub("echo 1")
        self.assertIsNone(terms.gate_when(terms.TERMINAL))                 # never asked

    def late(self, text):
        """An ask not answered in time, and what it says once its osascript
        ends - before any later ask settles it."""
        tmp = self.stub("sleep 0.5; " + text)
        self.assertIsNone(REAL_ASK(["-e", "x"], app=terms.TERMINAL, timeout=0.1))
        self.assertEqual(self.says(), "slow")
        status = os.path.join(tmp, "state", terms.TERMINAL.gate + ".status")
        deadline = time.time() + 5
        while not os.path.exists(status) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(status))
        return self.says()

    def test_an_ask_answered_late(self):
        self.assertEqual(self.late("echo 1"), "answered")

    def test_a_late_answer_that_the_app_quit_first(self):
        self.assertIsNone(self.late('echo "%s"' % terms.NOT_RUNNING))

    def test_a_late_refusal(self):
        self.assertEqual(self.late('echo "execution error: No. (-1743)" >&2; exit 1'), "refused")

    def test_a_late_timeout_error_on_a_copy_that_runs(self):
        self.assertEqual(self.late('echo "execution error: timed out. (-1712)" >&2; exit 1'), "stuck")


class TestAJumpGoesToTheAppThatShowsTheTty(unittest.TestCase):
    """Jump asks the app whose tab shows the tty. The tty goes in as an argument
    of its own - never into the script text - and the script says where focus
    landed (D9). Terminal.app's script lives in this module: the brew formula
    ships *.py by pattern, AppleScript files only by name."""

    def test_terminal_app_s_script_takes_the_tty_as_an_argument(self):
        args = terms.TERMINAL.jump_args("/dev/ttys050")
        self.assertEqual(args[0], "-e")
        self.assertEqual(args[-1], "/dev/ttys050")
        self.assertTrue(args[1].startswith("on run argv"))
        self.assertNotIn("ttys050", args[1])

    def test_a_tty_with_a_quote_stays_an_argument(self):
        odd = '/dev/ttys050"; do shell script "echo no'
        args = terms.TERMINAL.jump_args(odd)
        self.assertEqual(args[-1], odd)
        self.assertEqual(args[1], terms.TERMINAL.jump_args("/dev/ttys050")[1])   # the same script

    def test_iterm2_keeps_its_script_file(self):
        args = terms.ITERM2.jump_args("/dev/ttys024")
        self.assertEqual(args, [os.path.join(REPO, "jump.applescript"), "/dev/ttys024"])
        self.assertTrue(os.path.isfile(args[0]))

    def test_terminal_app_s_jump_script_compiles(self):
        done = testkit.compiles(self, terms.TERMINAL, terms.TERMINAL.jump_args("/dev/x")[1])
        self.assertEqual(done.returncode, 0, done.stderr)

    def fake_run(self, answer=None, raises=None):
        calls = []
        real = subprocess.run

        def run(argv, **kw):
            calls.append((argv, kw))
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, 0, stdout=answer or "", stderr="")
        subprocess.run = run
        self.addCleanup(setattr, subprocess, "run", real)
        return calls

    def test_focus_runs_the_app_s_jump_with_a_deadline(self):
        calls = self.fake_run("focused /dev/ttys050\n")
        self.assertEqual(terms.focus(terms.TERMINAL, "ttys050", 5.0), "focused /dev/ttys050")
        argv, kw = calls[0]
        self.assertEqual(argv, ["osascript", *terms.TERMINAL.jump_args("/dev/ttys050")])
        self.assertEqual(kw.get("timeout"), 5.0)

    def test_focus_says_which_app_did_not_answer(self):
        self.fake_run(raises=subprocess.TimeoutExpired("osascript", 5.0))
        self.assertEqual(terms.focus(terms.TERMINAL, "ttys050", 5.0), "Terminal.app did not answer in 5s")
        self.assertEqual(terms.focus(terms.ITERM2, "ttys024", 5.0), "iTerm2 did not answer in 5s")

    def test_a_row_names_its_app(self):
        self.assertIs(terms.app_of({"terminal": "terminal"}), terms.TERMINAL)
        self.assertIs(terms.app_of({"terminal": "iterm2"}), terms.ITERM2)
        self.assertIsNone(terms.app_of({"terminal": ""}))          # no app we know shows it
        self.assertIsNone(terms.app_of({"terminal": "ghostty"}))   # one this ccwho does not know
        # a row from an engine before the app was recorded: everything was iTerm2
        self.assertIs(terms.app_of({"tty": "ttys022"}), terms.ITERM2)


class TestTerminalAppOpensNewWindows(unittest.TestCase):
    """A session opened or restored in Terminal.app gets a new window, running
    its command (`do script`); a restore does not fill the windows Terminal.app
    reopens (D8, issue #30). Each script's first event writes nothing, so a
    refusal there means nothing was sent (AE_PROBE)."""

    def test_one_window_one_command(self):
        script = terms.TERMINAL.run_script('cd "/x y" && claude --resume abc')
        self.assertTrue(script.startswith(terms.TERMINAL.head))
        self.assertIn(terms.AE_PROBE, terms.TERMINAL.head)
        self.assertIn('do script %s' % terms.applescript_str('cd "/x y" && claude --resume abc'), script)

    def test_a_restore_opens_a_window_each_and_fills_none(self):
        script = terms.TERMINAL.open_script([("PANE-1", "one"), (None, "two")])
        self.assertEqual(script.count("do script "), 2)
        self.assertNotIn("PANE-1", script)
        self.assertEqual(terms.TERMINAL.open_script([]), "")

    def test_its_scripts_compile(self):
        for script in (terms.TERMINAL.run_script("claude --resume abc"),
                       terms.TERMINAL.open_script([(None, "one"), (None, "two")])):
            done = testkit.compiles(self, terms.TERMINAL, script)
            self.assertEqual(done.returncode, 0, done.stderr)


class TestANewWindowOpensWhereYouAre(unittest.TestCase):
    """With no record of a session's app (D6): the terminal ccwho runs in; with
    none (a link click), an app of ours that runs, iTerm2 first; with none
    running, iTerm2 when it is installed, else Terminal.app. Finding out never
    asks an app (no AppleScript)."""

    ME = os.getuid()

    def table(self, *names):
        return "  PID   UID UCOMM\n" + "".join("%5d %5d %s\n" % (100 + i, self.ME, n)
                                             for i, n in enumerate(names))

    def installed(self, yes):
        real = terms.ITERM2.installed
        terms.ITERM2.installed = lambda: yes
        self.addCleanup(terms.ITERM2.__dict__.pop, "installed", None)
        return real

    def test_the_terminal_ccwho_runs_in(self):
        def untouched():
            raise AssertionError("TERM_PROGRAM decides: no process table is taken")
        self.assertIs(terms.default_app({"TERM_PROGRAM": "Apple_Terminal"}, untouched), terms.TERMINAL)
        self.assertIs(terms.default_app({"TERM_PROGRAM": "iTerm.app"}, untouched), terms.ITERM2)

    def test_else_an_app_that_runs_iterm2_first(self):
        self.assertIs(terms.default_app({}, lambda: self.table("Terminal")), terms.TERMINAL)
        self.assertIs(terms.default_app({"TERM_PROGRAM": "vscode"},
                                        lambda: self.table("Terminal", "iTerm2")), terms.ITERM2)

    def test_else_iterm2_when_installed(self):
        self.installed(True)
        self.assertIs(terms.default_app({}, lambda: self.table("zsh")), terms.ITERM2)

    def test_else_terminal_app(self):                                           # control
        self.installed(False)
        self.assertIs(terms.default_app({}, lambda: self.table("zsh")), terms.TERMINAL)

    def test_not_knowing_picks_the_app_that_is_always_there(self):
        # None (Spotlight could not answer) is not a reason to pick iTerm2 for a
        # window nothing else chose: Terminal.app always is (a record that
        # names iTerm2 keeps it - it was there)
        none = "  PID UID UCOMM\n1 0 launchd\n"
        self.assertIs(terms.default_app({}, lambda: none, installed=lambda app: None), terms.TERMINAL)
        self.assertIs(terms.default_app({}, lambda: none, installed=lambda app: True), terms.ITERM2)

    def test_a_search_that_failed_is_not_knowing(self):
        # Spotlight that could not answer is not "not installed" (review 2
        # of slices 2-3): None
        testkit.patch(self, engine.terms, "APP_PATHS", {"iterm2": ["/nowhere/iTerm.app"]})
        for outcome in (OSError("gone"), subprocess.TimeoutExpired("mdfind", 5),
                        subprocess.CompletedProcess(["mdfind"], 1, stdout="", stderr="odd")):
            def run(cmd, *a, _o=outcome, **k):
                if isinstance(_o, BaseException):
                    raise _o
                return _o
            undo = testkit.patch(self, subprocess, "run", run)
            self.assertIsNone(terms.ITERM2.installed(), outcome)
            undo()
        undo = testkit.patch(self, subprocess, "run",
                             lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))
        self.assertIs(terms.ITERM2.installed(), False)                          # control: none found
        undo()

    def test_installed_is_read_from_the_disk_never_asked(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        real_paths, real_run = terms.APP_PATHS, subprocess.run
        self.addCleanup(setattr, terms, "APP_PATHS", real_paths)
        self.addCleanup(setattr, subprocess, "run", real_run)
        ran = []
        subprocess.run = lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(
            argv, 0, stdout="", stderr="")
        terms.APP_PATHS = {"iterm2": [os.path.join(tmp, "iTerm.app")]}
        self.assertFalse(terms.ITERM2.installed())
        self.assertEqual([a[0] for a in ran], ["mdfind"])             # not osascript
        os.makedirs(os.path.join(tmp, "iTerm.app"))
        ran.clear()
        self.assertTrue(terms.ITERM2.installed())
        self.assertEqual(ran, [])                                    # found on disk: nothing run


class TestANewWindowIsOpenedWithADeadline(unittest.TestCase):
    """open_window: something you do, asked directly, never without a deadline."""

    def test_it_says_which_app_did_not_answer(self):
        real = subprocess.run
        self.addCleanup(setattr, subprocess, "run", real)
        seen = []

        def stuck(argv, **k):
            seen.append((argv, k))
            raise subprocess.TimeoutExpired(argv, k.get("timeout"))
        subprocess.run = stuck
        self.assertEqual(terms.open_window(terms.TERMINAL, "claude attach x", 5.0),
                         "Terminal.app did not answer in 5s")
        self.assertEqual(seen[0][0], ["osascript", "-e", terms.TERMINAL.run_script("claude attach x")])
        self.assertEqual(seen[0][1].get("timeout"), 5.0)


class TestAScanReadsTheTablesOnce(unittest.TestCase):
    """What every app shows is worked out from one reading of each table, however
    many apps there are (review of slice 2: each app parsed both again)."""

    def test_one_parse_of_each_table_for_all_apps(self):
        counts = {"procs": 0, "rows": 0}
        real_procs, real_rows = terms.parse_procs, terms.procs.ps_rows

        def parse_procs(text):
            counts["procs"] += 1
            return real_procs(text)

        def ps_rows(text):
            counts["rows"] += 1
            return real_rows(text)

        class Ghost(terms.App):
            key, label, script_name, gate = "ghost", "Ghost", "Ghost", "ghost-ae"

            def is_app(self, name):
                return name == "Ghost"
        apps = terms.APPS
        terms.APPS = apps + (Ghost(),)
        terms.parse_procs, terms.procs.ps_rows = parse_procs, ps_rows
        try:
            got = terms.survey(TestWhoShowsATty.ps(None, (400, 1, TERMINAL_APP), (401, 400, "login")),
                               TestWhoShowsATty.procs(None, (400, "??", os.getuid(), "Terminal"),
                                                      (401, "ttys050", 0, "login")))
        finally:
            terms.APPS, terms.parse_procs, terms.procs.ps_rows = apps, real_procs, real_rows
        self.assertEqual(counts, {"procs": 1, "rows": 1})
        self.assertEqual(got["terminal"], ({"ttys050": 401}, True))
        self.assertEqual(got["iterm2"], ({}, False))
        self.assertEqual(got["ghost"], ({}, False))


class TestTabNamesAskOnlyWhatTheCallerNames(unittest.TestCase):
    """titles_cached asks Terminal.app only when the caller says so (D7):
    called with no list of apps, it asks the apps that are asked whenever they
    run - iTerm2 - and never Terminal.app."""

    def test_no_list_never_asks_terminal_app(self):
        asked = []
        for app in terms.APPS:
            setattr(app, "titles", lambda timeout=5.0, _k=app.key, **k: asked.append(_k) or {})
            self.addCleanup(app.__dict__.pop, "titles", None)
        terms.titles_cached({})
        self.assertEqual(asked, ["iterm2"])


class TestARestoreAsksForPanesWithoutStartingITerm2(unittest.TestCase):
    """A restore asks iTerm2 for its panes directly - something you do - but
    never so that the ask itself starts iTerm2 (D13's form); not running is no
    panes (review of slices 2-3)."""

    def test_one_that_may_start_it_is_not_guarded(self):
        # a restore's --open: a window of iTerm2's follows anyway, and its
        # panes are worth finding as main did (review 2 of slices 2-3)
        sent = []

        class Done:
            returncode, stdout, stderr = 0, "", ""
        testkit.patch(self, subprocess, "run", lambda cmd, *a, **k: sent.append(cmd) or Done())
        terms.ITERM2.panes(direct=True, may_start=True)
        self.assertEqual(sent[0][-1], terms.ITERM2.panes_script())

    def test_the_direct_ask_is_guarded(self):
        sent = []

        class Done:
            returncode, stdout, stderr = 0, terms.NOT_RUNNING + "\n", ""
        testkit.patch(self, subprocess, "run", lambda cmd, *a, **k: sent.append(cmd) or Done())
        self.assertEqual(terms.ITERM2.panes(direct=True), {})
        self.assertIn('if application "iTerm2" is running then', sent[0][-1])
        self.assertIn("run script", sent[0][-1])


class TestACompileTestStartsNoApp(unittest.TestCase):
    """Compiling a tell to an app can start it (probe 2026-09-29), so a test
    compiles one only while a copy of ours already runs (testkit.compiles):
    else it skips, and osacompile never runs (review of slices 2-3)."""

    def setUp(self):
        self.ran = []
        real_run = subprocess.run
        self.addCleanup(setattr, subprocess, "run", real_run)
        subprocess.run = lambda cmd, *a, **k: self.ran.append(cmd) or real_run(["/usr/bin/true"])

    def test_not_running_it_skips_and_compiles_nothing(self):
        testkit.patch(self, engine.terms, "app_snapshot", lambda: "  PID UID UCOMM\n1 0 launchd\n")
        with self.assertRaises(unittest.SkipTest):
            testkit.compiles(self, terms.TERMINAL, 'tell application "Terminal" to count windows')
        self.assertEqual(self.ran, [])

    def test_running_it_compiles(self):                                       # control
        testkit.patch(self, engine.terms, "app_snapshot",
                      lambda: "  PID UID UCOMM\n555 %d Terminal\n" % os.getuid())
        testkit.compiles(self, terms.TERMINAL, 'tell application "Terminal" to count windows')
        self.assertEqual([c[0] for c in self.ran], ["osacompile"])

REPO = os.path.dirname(os.path.abspath(__file__))



def sandbox(test, prefix):
    """(dir, env, tripwire file, HOME) for a child test run: HOME a temp dir,
    and an osascript and osacompile first on PATH that note their call in the
    tripwire file and fail. Removed when `test` ends."""
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix=prefix)
    test.addCleanup(shutil.rmtree, tmp, True)
    home, bin_ = os.path.join(tmp, "home"), os.path.join(tmp, "bin")
    os.makedirs(home)
    os.makedirs(bin_)
    trip = os.path.join(tmp, "osascript-called")
    for tool in ("osascript", "osacompile"):
        with open(os.path.join(bin_, tool), "w") as fh:
            fh.write('#!/bin/sh\necho "%s $@" >> "%s"\nexit 1\n' % (tool, trip))
        os.chmod(os.path.join(bin_, tool), 0o755)
    env = dict(os.environ, HOME=home, PATH=bin_ + os.pathsep + os.environ.get("PATH", ""),
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("CCWHO_DIR", None)
    return tmp, env, trip, home


class TestGuardsHoldWhenModulesShareAProcess(unittest.TestCase):
    """./test runs every CORE module in ONE process, and a hot-reload test there
    swaps ccwho_terms. A guard, a fake or a real function kept from the old
    module then reaches the real ~/.cache/ccwho, or a real osascript (review of
    slice 1). Each order below runs in a child of its own: in a copy of the
    repo (a reload test rewrites module files), with HOME a temp dir and a
    tripwire osascript first on PATH."""

    def run_in_order(self, *ids):
        import shutil
        import sys
        tmp, env, trip, home = sandbox(self, "ccwho-order-")
        repo = os.path.join(tmp, "repo")
        shutil.copytree(REPO, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        # the timeout kills the python child itself (no coreutils needed)
        done = subprocess.run([sys.executable, "-m", "unittest", *ids], cwd=repo, env=env,
                              capture_output=True, text=True, timeout=25)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertFalse(os.path.exists(trip), "a test ran the osascript on PATH")
        # every gate makes its state dir before anything else
        self.assertFalse(os.path.exists(os.path.join(home, ".cache", "ccwho")),
                         "a test used the real gate state under HOME")

    RELOAD = "test_ccwho.TestReloadPutsEarlierModulesBackWhenALaterOneFails"

    def test_a_reload_then_this_module(self):
        self.run_in_order(self.RELOAD, "test_terms.TestEveryBackgroundAskGoesThroughTheGate")

    def test_a_reload_then_this_module_then_the_real_gate(self):
        self.run_in_order(self.RELOAD, "test_terms.TestTheTerminalModuleStandsAlone",
                          "test_ccwho.TestBackgroundAsksNeverPileUpInITerm2.test_an_answer_comes_back")

    def test_a_lock_that_cannot_work_is_put_back(self):
        self.run_in_order("test_ccwho.TestTheGateSaysAnUnreadableTableAsOne.test_a_lock_that_cannot_work",
                          "test_ccwho.TestTheGateWritesOneIterm2AsOnePid.test_one")

    def test_the_runner_s_guards_come_off(self):
        self.run_in_order("test_runner.TestRestoreDir",
                          "test_ccwho.TestBackgroundAsksNeverPileUpInITerm2.test_an_answer_comes_back")

    def test_a_brief_reload_then_a_scan(self):
        self.run_in_order(
            "test_ccwho.TestTheListsReloadCoversEveryRuleModule"
            ".test_an_edit_that_blows_up_at_import_leaves_the_old_rules_working",
            "test_ccwho.TestCollectTakesWindowsFromPsNotFromTabNames"
            ".test_a_scan_runs_ps_once_even_when_iterm2_is_not_asked")

    def test_one_module_alone(self):                                    # control
        self.run_in_order("test_terms.TestITerm2KeepsItsGateFiles")

    def test_the_setup_tests_reach_no_app(self):
        # doctor's facts reach the machine; its tests reach no app: not even
        # the Accessibility probe's System Events (review of slices 4-5)
        self.run_in_order("test_setup")


# Run in a child after a test module has ended: is the terminal module the
# engine uses untouched - no guard, no fake, its own functions?
PRISTINE = """
import sys, unittest
suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
ran = unittest.TextTestRunner(stream=sys.stderr).run(suite)
import ccwho_engine as engine
t, bad = engine.terms, []
for app in ("ITERM2", "TERMINAL"):
    if vars(getattr(t, app)):
        bad.append(app + " keeps " + ",".join(sorted(vars(getattr(t, app)))))
own = engine._load_beside(t)            # what its file makes, beside it
for name in ("APP_PATHS", "STATE_DIR", "OSASCRIPT", "TITLES_TTL", "PANES_WAIT"):
    if getattr(t, name) != getattr(own, name):
        bad.append(name + " is not the file's")
if [type(a).__name__ for a in t.APPS] != [type(a).__name__ for a in own.APPS]:
    bad.append("APPS is not the file's")
for name in ("ask", "app_snapshot"):
    f = getattr(t, name)
    code = getattr(f, "__code__", None)
    if (getattr(f, "__qualname__", "") != name or code is None
            or not code.co_filename.endswith("ccwho_terms.py") or f.__globals__ is not vars(t)):
        bad.append(name + " is not the module's own")
failed = [t.id() for t, _ in ran.failures + ran.errors]
print("RESULT", ran.wasSuccessful(), bad, failed)
"""


class TestAModuleLeavesTheTerminalModuleUntouched(unittest.TestCase):
    """A test module that put guards and fakes on ccwho_terms takes them off
    when it ends (testkit.fresh_terms): the next module - one that does not
    freshen it itself - must find the real functions (review 2 of slice 1)."""

    def after(self, *ids, path=None):
        # under its own HOME and a tripwire osascript: a guard that leaked
        # must not reach the machine where it is found (review 4 of slice 1)
        import sys
        _tmp, env, trip, home = sandbox(self, "ccwho-pristine-")
        if path:
            env["PYTHONPATH"] = path
        done = subprocess.run([sys.executable, "-c", PRISTINE, *ids], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=25)
        line = [x for x in done.stdout.splitlines() if x.startswith("RESULT")]
        self.assertFalse(os.path.exists(trip), "a test ran the osascript on PATH (the tripwire)")
        self.assertFalse(os.path.exists(os.path.join(home, ".cache", "ccwho")),
                         "a test used the gate's state under HOME")
        self.assertEqual(line, ["RESULT True [] []"], done.stdout[-1000:] + done.stderr[-2000:])

    def test_a_fake_on_any_app_or_a_changed_constant_is_found(self):
        # every app and the module's constants, not only ITERM2 (review of
        # slices 4-5)
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "a_leaky_module.py"), "w") as fh:
            fh.write("import unittest\nimport ccwho_engine as engine\n\nclass T(unittest.TestCase):\n"
                     "    def test_it_leaves_things(self):\n"
                     "        engine.terms.TERMINAL.titles = lambda **k: {}\n"
                     "        engine.terms.APP_PATHS = {}\n")
        with self.assertRaises(AssertionError) as caught:
            self.after("a_leaky_module", path=tmp)
        self.assertIn("TERMINAL keeps titles", str(caught.exception))
        self.assertIn("APP_PATHS is not the file's", str(caught.exception))

    def test_a_child_test_that_fails_is_named(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "a_failing_module.py"), "w") as fh:
            fh.write("import unittest\n\nclass T(unittest.TestCase):\n"
                     "    def test_it_fails_here(self):\n        self.fail('x' * 5000)\n")
        with self.assertRaises(AssertionError) as caught:
            self.after("a_failing_module", path=tmp)
        # named on the RESULT line: a long message does not push it out
        self.assertIn("test_it_fails_here", str(caught.exception))

    def test_a_child_test_that_fails_says_why(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "a_failing_module.py"), "w") as fh:
            fh.write("import unittest\n\nclass T(unittest.TestCase):\n"
                     "    def test_it_fails_here(self):\n        self.fail('on purpose')\n")
        with self.assertRaises(AssertionError) as caught:
            self.after("a_failing_module", path=tmp)
        self.assertIn("on purpose", str(caught.exception))

    def test_a_child_that_makes_the_gate_state_is_caught_there(self):
        # no osascript started: the gate made its state dir, then refused
        # (no app of ours) - the HOME check alone finds it (review 5)
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "a_state_module.py"), "w") as fh:
            fh.write("import unittest\nimport ccwho_engine as engine\n\n"
                     "class T(unittest.TestCase):\n    def test_it_asks(self):\n"
                     "        t = engine.terms\n"
                     "        t.app_snapshot = lambda: '  PID UID UCOMM\\n1 0 launchd\\n'\n"
                     "        t.ITERM2.ask(['-e', 'return 1'])\n")
        with self.assertRaises(AssertionError) as caught:
            self.after("a_state_module", path=tmp)
        self.assertIn("HOME", str(caught.exception))
        self.assertNotIn("tripwire", str(caught.exception))

    def test_a_child_that_reaches_the_machine_is_caught_there(self):
        # it runs where a leaked guard would matter: under its own HOME and a
        # tripwire osascript - never the real ones (review 4 of slice 1)
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "a_reaching_module.py"), "w") as fh:
            fh.write("import os, unittest\nimport ccwho_engine as engine\n\n"
                     "class T(unittest.TestCase):\n    def test_it_asks(self):\n"
                     "        t = engine.terms\n"
                     "        t.app_snapshot = lambda: '  PID UID UCOMM\\n%d %d iTerm2\\n'"
                     " % (os.getpid(), os.getuid())\n"
                     "        t.ITERM2.ask(['-e', 'return 1'])\n")
        with self.assertRaises(AssertionError) as caught:
            self.after("a_reaching_module", path=tmp)
        self.assertIn("tripwire", str(caught.exception))

    def test_after_the_setup_tests(self):
        self.after("test_setup.TestFactGatherersSurviveTheMachine.test_the_iterm_probe_asks_iterm_not_the_process_list",
                   "test_setup.TestFactGatherersSurviveTheMachine.test_a_refused_automation_prompt_is_not_scriptable",
                   "test_setup.TheIterm2CheckTellsBusyFromBroken.test_a_busy_gate_is_not_knowing")

    def test_after_the_panel_tests(self):
        self.after("test_panel.ThePanelWindowIsABackgroundAsk")

    def test_after_the_runner_s_tests(self):
        self.after("test_runner.TestRestoreDir")

    def test_after_the_engine_s_tests(self):
        self.after("test_ccwho.TestParseSessions")

    def test_after_this_module(self):
        self.after("test_terms.TestITerm2KeepsItsGateFiles")


# Run in a child, where every ccwho module is as its file makes it: the live
# modules of this process may carry an attribute an earlier test left behind,
# which would hide the very mistake the scan looks for (review 2 of slice 1).
SCAN = """
import ast, builtins, json, sys, threading, types

# a name that stands for an object: a module alias, a proxy of the live module
# (a class whose __getattr__ is getattr(X, name)), or a local or self. name set
# once from one - each is looked through to the module it starts at. A name
# bound any other way in a scope (a parameter, twice, by a loop) stands for
# something the scan cannot know: patches through it are not checked
SHADOW = object()
FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)

def key(node):
    if isinstance(node, ast.Name):
        return node.id
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "self"):
        return "self." + node.attr
    return None

def expand(node, env, aliases, depth=0):
    names = []
    while depth < 8:
        k = key(node)
        if k in env:
            if env[k] is SHADOW:
                return None
            if isinstance(env[k], tuple):           # ("import", module) in a function
                return env[k][1], names[::-1]
            base = expand(env[k], env, aliases, depth + 1)
            return None if base is None else (base[0], base[1] + names[::-1])
        if not isinstance(node, ast.Attribute):
            break
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in aliases:
        return aliases[node.id], names[::-1]
    return None

def resolve(node, env, aliases):
    got = expand(node, env, aliases)
    if got is None:
        return None, ""
    module, names = got
    if module == "ccwho_ui" and MODE == "no-ui":
        return None, ""
    try:
        obj = __import__(module)
    except ImportError:
        if MODE == "ui":
            raise
        return None, ""                 # ccwho_ui without Textual: not checked here
    for n in names:
        if not hasattr(obj, n):
            return False, n             # a name on the way that is not there
        obj = getattr(obj, n)
    return obj, ""

def own_nodes(body):
    # every node of a scope's body, not of the functions and classes in it
    # (a lambda is read in the scope it is written in)
    stack = list(body)
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, FUNCS + (ast.ClassDef,)):
            stack.extend(ast.iter_child_nodes(n))

def binds(t):
    # the keys a target binds: its names and self. names - not the names
    # inside an attribute it sets (ccwho in ccwho.x = 1 is only read)
    if isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            yield from binds(e)
    elif isinstance(t, ast.Starred):
        yield from binds(t.value)
    elif key(t) is not None:
        yield key(t)

def bound(body, want):
    # key -> the value it is set to once, or SHADOW
    seen = {}
    for n in own_nodes(body):
        found = []
        if isinstance(n, ast.Assign):
            t, v = n.targets[0], n.value
            if len(n.targets) == 1 and key(t) is not None:
                found = [(key(t), v)]
            elif (len(n.targets) == 1 and isinstance(t, (ast.Tuple, ast.List))
                    and isinstance(v, (ast.Tuple, ast.List)) and len(t.elts) == len(v.elts)
                    and not any(isinstance(e, ast.Starred) for e in t.elts + v.elts)):
                # a, b = x, y: each its own
                found = [(k, ve if key(te) is not None else SHADOW)
                         for te, ve in zip(t.elts, v.elts) for k in binds(te)]
            else:
                found = [(k, SHADOW) for t in n.targets for k in binds(t)]
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                name = a.asname or a.name.split(".")[0]
                ours = isinstance(n, ast.Import) and a.name.startswith("ccwho") and (a.asname or "." not in a.name)
                found.append((name, ("import", a.name) if ours else SHADOW))
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            found = [(k, SHADOW) for k in binds(n.target)]
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            found = [(k, SHADOW) for k in binds(n.target)]
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            found = [(k, SHADOW) for k in binds(n.optional_vars)]
        for k, v in found:
            if want(k):
                seen.setdefault(k, []).append(v)
    return {k: (vs[0] if len(vs) == 1 else SHADOW) for k, vs in seen.items()}

def proxies(tree):
    # module-level names bound to a proxy class of this file
    through = {}
    for c in tree.body:
        if not isinstance(c, ast.ClassDef):
            continue
        for f in c.body:
            if (isinstance(f, FUNCS) and f.name == "__getattr__" and f.body
                    and isinstance(f.body[-1], ast.Return)):
                r = f.body[-1].value
                if (isinstance(r, ast.Call) and isinstance(r.func, ast.Name)
                        and r.func.id == "getattr" and len(r.args) == 2):
                    through[c.name] = r.args[0]
    return {t.id: through[n.value.func.id] for n in tree.body if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Name) and isinstance(n.value, ast.Call)
            and isinstance(n.value.func, ast.Name) and n.value.func.id in through}

def scopes(body, env, env_of, in_class=False):
    # each node read in the scope it is in: a function's locals and
    # parameters, its class's self. names, what the scopes around it bind. A
    # class's self. names are its methods' own: not a nested class's, nor a
    # nested function's that takes a self of its own
    for inner in list(own_nodes(body)):
        env_of[id(inner)] = env
        if isinstance(inner, FUNCS):
            a = inner.args
            names = [p.arg for p in a.posonlyargs + a.args + a.kwonlyargs
                     + [x for x in (a.vararg, a.kwarg) if x]]
            outer = env if in_class or "self" not in names else {
                k: v for k, v in env.items() if not k.startswith("self.")}
            params = {n: SHADOW for n in names if n != "self"}
            scopes(inner.body, {**outer, **params, **bound(inner.body, lambda k: "." not in k)},
                   env_of)
        elif isinstance(inner, ast.ClassDef):
            selfs = {}
            for f in inner.body:
                if isinstance(f, FUNCS):
                    for k, v in bound(f.body, lambda k: k.startswith("self.")).items():
                        selfs[k] = v if k not in selfs else SHADOW
            outer = {k: v for k, v in env.items() if not k.startswith("self.")}
            scopes(inner.body, {**outer, **selfs}, env_of, in_class=True)

def targets(t):
    if isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            yield from targets(e)
    elif isinstance(t, ast.Starred):
        yield from targets(t.value)
    elif isinstance(t, ast.Attribute):
        yield t

def popped(call):
    # X.__dict__.pop("n", ...): the undo of an attribute put on X
    f = call if isinstance(call, ast.Attribute) else None
    if (f is not None and f.attr == "pop" and isinstance(f.value, ast.Attribute)
            and f.value.attr == "__dict__"):
        return f.value.value
    return None

args = sys.argv[1:]
MODE = "auto"
if args and args[0] in ("--ui", "--no-ui"):
    MODE, args = args[0][2:], args[1:]
checked, missing = 0, []
for path in args:
    with open(path) as fh:
        tree = ast.parse(fh.read())
    aliases = {a.asname or a.name: a.name for n in tree.body if isinstance(n, ast.Import)
               for a in n.names if a.name.startswith("ccwho")}
    top = proxies(tree)
    env_of = {}
    scopes(tree.body, top, env_of)
    for node in ast.walk(tree):
        pairs = []
        if isinstance(node, ast.Call):
            a, fn = node.args, node.func
            if isinstance(fn, ast.Name) and fn.id == "setattr" and len(a) >= 2:
                pairs.append((a[0], a[1]))
            elif len(a) >= 3 and isinstance(a[0], ast.Name) and a[0].id == "setattr":
                pairs.append((a[1], a[2]))             # addCleanup(setattr, X, "n", v)
            elif isinstance(fn, ast.Attribute) and fn.attr == "patch" and len(a) >= 3 and (
                    isinstance(fn.value, ast.Name) and fn.value.id == "testkit"):
                pairs.append((a[1], a[2]))             # testkit.patch(test, X, "n", v)
            elif popped(fn) is not None and a:
                pairs.append((popped(fn), a[0]))       # X.__dict__.pop("n", None)
            elif len(a) >= 2 and popped(a[0]) is not None:
                pairs.append((popped(a[0]), a[1]))     # addCleanup(X.__dict__.pop, "n", None)
        elif isinstance(node, ast.Assign):
            pairs += [(t.value, ast.Constant(t.attr)) for tt in node.targets
                      for t in targets(tt)]             # X.n = fake, (X.n, Y.m) = saved
        for target, name in pairs:
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                continue
            obj, gone = resolve(target, env_of.get(id(node), top), aliases)
            if obj is None or isinstance(obj, threading.local):
                continue                    # a thread's own store: its names are made by use
            checked += 1
            if (obj is not False and isinstance(obj, types.ModuleType)
                    and hasattr(builtins, name.value)):
                continue                    # a module global that shadows a builtin for it
            if obj is False or not hasattr(obj, name.value):
                missing.append(f"{path.rsplit('/', 1)[-1]}:{node.lineno} {gone or name.value}")
print(json.dumps({"checked": checked, "missing": missing}))
"""


class TestTheTestsPatchNamesThatExist(unittest.TestCase):
    """A fake put on a name the code no longer reads does nothing, and a real
    function put back on the wrong object leaves the fake in place (review of
    slice 1: `addCleanup(setattr, ccwho, "fcntl", real)` after the gate moved
    left the gate's fcntl a fake for every later test). Every setattr in the
    tests on a ccwho module - called, or passed to addCleanup - and every
    `X.name = ...` on one names an attribute that is there. Checked in a
    child, against modules as their files make them; ccwho_ui only where
    Textual can be imported (the venv the UI tests use)."""

    def scan(self, paths):
        import json
        import sys
        done = subprocess.run([sys.executable, "-c", SCAN, *paths], cwd=REPO,
                              env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                              capture_output=True, text=True, timeout=25)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return json.loads(done.stdout)

    def test_every_patch_names_an_attribute_that_exists(self):
        import glob
        got = self.scan(sorted(glob.glob(os.path.join(REPO, "test_*.py"))))
        self.assertGreater(got["checked"], 500, "the scan resolved almost nothing")   # control
        self.assertEqual(got["missing"], [])

    def test_the_ui_s_patches_are_checked_where_textual_is(self):
        # ./test runs this class again in its Textual stage: there ccwho_ui must
        # import - an error, not a skip, if it cannot - and the patches on it
        # are checked too (review 3 of slice 1: the stdlib stage skips them)
        import glob
        import importlib.util
        if importlib.util.find_spec("textual") is None:
            self.skipTest("no Textual here: ./test's UI stage runs this")
        paths = sorted(glob.glob(os.path.join(REPO, "test_*.py")))
        got, bare = self.scan(["--ui", *paths]), self.scan(["--no-ui", *paths])
        self.assertEqual(got["missing"], [])
        self.assertGreater(got["checked"], bare["checked"], "no patch on the UI was checked")

    def test_the_ui_stage_of_the_test_command_runs_this(self):
        with open(os.path.join(REPO, "test")) as fh:
            stage = fh.read().split("uv run", 1)[-1]
        self.assertIn("test_terms.TestTheTestsPatchNamesThatExist", stage)

    def test_a_ui_that_will_not_import_is_an_error_where_it_must(self):
        import shutil
        import sys
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "textual.py"), "w") as fh:
            fh.write("raise ImportError('no Textual in this test')\n")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=tmp)

        def scan(*mode):
            return subprocess.run([sys.executable, "-c", SCAN, *mode, os.path.join(REPO, "test_ui.py")],
                                  cwd=REPO, env=env, capture_output=True, text=True, timeout=25)
        done = scan("--ui")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("no Textual in this test", done.stderr)
        self.assertEqual(scan().returncode, 0)                          # control: skipped

    def test_an_attribute_left_on_a_live_module_does_not_hide_one(self):
        import tempfile
        stray = "_stray_from_an_earlier_test"
        setattr(engine, stray, 1)                       # what a wrong cleanup leaves behind
        self.addCleanup(delattr, engine, stray)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write("import ccwho_engine as ccwho\n"
                     "setattr(ccwho, '_stray_from_an_earlier_test', 1)\n"
                     "ccwho.collect = 1\n")                 # a name that is there: control
        self.addCleanup(os.remove, fh.name)
        got = self.scan([fh.name])
        self.assertEqual(got["checked"], 2)
        self.assertEqual(got["missing"], [os.path.basename(fh.name) + ":2 _stray_from_an_earlier_test"])

    FORMS = """import ccwho_engine as engine
import ccwho_engine as ccwho


class _Live:
    def __getattr__(self, name):
        return getattr(engine.terms, name)


terms = _Live()
(ccwho.collect, ccwho.no_such_name) = (1, 2)
terms.STATE_DIR = 1
terms.STATE_DIRS = 1


def f():
    iterm = ccwho.terms.ITERM2
    iterm.titles = 1
    iterm.titlez = 1


class T:
    def setUp(self):
        self.app = ccwho.terms.ITERM2

    def test(self):
        self.app.ask = 1
        self.app.asks = 1


# review 4 of slice 1: every other form a patch or its undo takes
import testkit
testkit.patch(None, ccwho.terms.ITERM2, "titles", 1)
testkit.patch(None, ccwho.terms.ITERM2, "titlez", 1)
ccwho.terms.ITERM2.__dict__.pop("panes", None)
ccwho.terms.ITERM2.__dict__.pop("panez", None)
T().addCleanup(ccwho.terms.ITERM2.__dict__.pop, "askz", None)
[ccwho.collect, ccwho.nope] = (1, 2)
(ccwho.collect, *ccwho.nope2) = (1, 2)


class U:
    async def test_async(self):
        iterm = ccwho.terms.ITERM2
        iterm.panez2 = 1

    def test_closure(self):
        iterm = ccwho.terms.ITERM2

        def inner():
            iterm.titlez2 = 1
        inner()

    def test_rebound(self):
        app = ccwho.terms.ITERM2
        app = ccwho
        app.nothing_to_check = 1

    def test_shadow(self, ccwho):
        ccwho.anything = 1


def f2():
    iterm = ccwho.terms.ITERM2

    class Inner:
        def test(self):
            iterm.titlez3 = 1
    return Inner


# review 5 of slice 1: read - a tuple unpacked element by element, an import
# inside a function; not read - every other way a name is bound again
def f3():
    calls, it = [], ccwho.terms.ITERM2
    it.ownerz = 1
    T().addCleanup(it.__dict__.pop, "ownerz2", None)


def f4():
    import ccwho_engine as e2
    e2.nope3 = 1


def f5():
    import json as ccwho
    ccwho.anything2 = 1


def shadows():
    # each: bound once to an object the scan can read, and once more by the
    # form - so a scan that missed the form would report the name
    first, *rest = ccwho.terms.ITERM2, 1
    first.no1 = 1
    loop = ccwho.terms.ITERM2
    for loop in (1,):
        pass
    loop.no2 = 1
    w = ccwho.terms.ITERM2
    with open("x") as w:
        w.no4 = 1
    aug = ccwho.terms.ITERM2
    aug += 1
    aug.no5 = 1
    ann = ccwho.terms.ITERM2
    ann: int = 2
    ann.no6 = 1
    walrus = ccwho.terms.ITERM2
    if (walrus := 3):
        walrus.no7 = 1


def loop_over_the_alias():
    for ccwho in (1,):
        ccwho.no3 = 1


def star(*ccwho):
    ccwho.no8 = 1


def stars(**ccwho):
    ccwho.no9 = 1


def keyword(*, ccwho=None):
    ccwho.no10 = 1


class V:
    def setUp(self):
        self.app = ccwho.terms.ITERM2

    def other(self):
        self.app = ccwho

    def test(self):
        self.app.no11 = 1


class W:
    def setUp(self):
        self.app = ccwho.terms.ITERM2

    def test(self):
        class Fake:
            app = object()

            def run(self):
                self.app.no12 = 1

        def helper(self):
            self.app.no13 = 1
        return Fake, helper
"""

    def test_every_form_of_patch_is_checked(self):
        # a tuple target (the usual tearDown restore), a proxy for the live
        # module (this module's _Live), and a local or self. name for an object
        # (review 3 of slice 1): each checked, and each wrong name found
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write(self.FORMS)
        self.addCleanup(os.remove, fh.name)
        got = self.scan([fh.name])
        self.assertEqual(sorted(m.split(" ", 1)[1] for m in got["missing"]),
                         sorted(["STATE_DIRS", "asks", "no_such_name", "titlez",
                                 "titlez", "panez", "askz", "nope", "nope2",
                                 "panez2", "titlez2", "titlez3",
                                 "ownerz", "ownerz2", "nope3"]))
        self.assertEqual(got["checked"], 8 + 5 + 4 + 3 + 3)


# The bottom of a Claude Code screen in iTerm2, as `contents of` a session
# gave it (2.1.307, measured 2026-10-22): the prompt box is a rule, the
# prompt line - "❯" and a no-break space - and a rule; under it, the status
# bar and the mode line. The text is made up; the shapes are measured.
RULE = "─" * 80
MODE = "  ⏵⏵ auto mode on (shift+tab to cycle)"


def screen(*box, under=("", MODE)):
    return "\n".join(["⏺ All 234 tests pass.", "", "✻ Worked for 3m 12s", "", *box, *under,
                      "", ""])


EMPTY = screen(RULE, "❯\u00a0", RULE)
EMPTY_BOX = [RULE, "❯\u00a0", RULE]


class TestAnEmptyPromptIsWhatCanBeTypedInto(unittest.TestCase):
    """Compact at limit types into a prompt only when nothing is in it: a line
    typed and not sent would get "/compact" at its end, and go to Claude."""

    def test_an_empty_prompt(self):
        self.assertEqual(terms.empty_prompt(EMPTY), EMPTY_BOX)
        # a status bar under it, and the rule with the session's name in it
        top = "─" * 60 + " fix-the-gate ─"
        bar = "  work 5h 42%↓/60% ↻15:30 · 7d 12%↓/30% ↻Thu21:00 "
        self.assertEqual(terms.empty_prompt(screen(top, "❯\u00a0", RULE, under=(bar, MODE))),
                         [top, "❯\u00a0", RULE])
        self.assertEqual(terms.empty_prompt(EMPTY.replace("\n", "\r")), EMPTY_BOX)

    def test_text_in_the_prompt(self):
        # a draft, the hint of a new session, a draft that starts on its second
        # line: plain text cannot tell a draft from a grey hint - neither is typed into
        for box in ([RULE, "❯\u00a0hello there", RULE],
                    [RULE, '❯\u00a0Try "how do I log an error?"', RULE],
                    [RULE, "❯\u00a0", "  and then the gate", RULE],
                    [RULE, "❯\u00a0/", RULE]):
            with self.subTest(box=box):
                self.assertIsNone(terms.empty_prompt(screen(*box)))

    def test_a_menu_is_no_prompt(self):
        # the trust question and a permission prompt: their "❯" is an option
        trust = "\n".join([" Quick safety check: Is this a project you created or one you trust?",
                           "", " ❯ No, exit", "   Yes, I trust this folder", "",
                           " Enter to confirm · Esc to cancel"])
        menu = screen(RULE, " Do you want to proceed?", " ❯ 1. Yes", "   2. No", "",
                      under=("Enter to select · ↑/↓ to navigate · Esc to cancel",))
        for text in (trust, menu, screen(RULE, " ❯\u00a0", RULE)):
            with self.subTest(text=text[-60:]):
                self.assertIsNone(terms.empty_prompt(text))

    def test_the_box_is_at_the_bottom(self):
        # an empty box further up is an old screen: more under it than a
        # status bar and the mode line
        lines = ("", "  work 5h 42%", MODE, "⏺ more output")
        self.assertIsNone(terms.empty_prompt(screen(RULE, "❯\u00a0", RULE, under=lines)))
        self.assertEqual(terms.empty_prompt(screen(RULE, "❯\u00a0", RULE, under=lines[:3])),
                         EMPTY_BOX)                                     # control
        # a rule of a reply (a markdown line) is no box
        self.assertIsNone(terms.empty_prompt(screen("❯\u00a0", RULE)))
        self.assertIsNone(terms.empty_prompt(screen("─" * 9, "❯\u00a0", "─" * 9)))

    def test_no_screen(self):
        for text in ("", None, 7, "\n\n", RULE):
            with self.subTest(text=text):
                self.assertIsNone(terms.empty_prompt(text))


class TestCompactIsTypedOnlyIntoTheScreenItSaw(unittest.TestCase):
    """type_compact: one ask reads the pane's screen; a second types /compact,
    only while the box at its bottom is still the one the first saw. Both
    through the gate: ccwho types on its own, with nobody waiting on it."""

    def setUp(self):
        self.asked, self.answers = [], []

        def ask(args, **k):
            self.asked.append((args, k))
            answer, why = self.answers.pop(0)
            if "why" in k and why:
                k["why"].update(why)
            return answer
        testkit.patch(self, engine.terms, "ask", ask)

    def typed(self, *answers, tty="/dev/ttys071"):
        self.answers = list(answers)
        return terms.type_compact(tty, timeout=5.0, wait=10.0)

    def test_an_empty_prompt_is_typed_into(self):
        self.assertEqual(self.typed(("pane:" + EMPTY + "\n", None), ("typed\n", None)), "typed")
        (look, k1), (act, k2) = self.asked
        for k in (k1, k2):
            self.assertIs(k["app"], terms.ITERM2)
            self.assertEqual((k["timeout"], k["wait"]), (5.0, 10.0))
        self.assertIn("contents of s", look[1])
        self.assertNotIn("write text", look[1])
        self.assertIn('write text "/compact"', act[1])
        for line in EMPTY_BOX:
            self.assertIn(terms.applescript_str(line), act[1])
        for script in (look[1], act[1]):
            self.assertIn('"/dev/ttys071"', script)

    def test_a_prompt_with_text_is_not(self):
        for box in ([RULE, "❯\u00a0hello there", RULE],
                    [RULE, '❯\u00a0Try "how do I log an error?"', RULE],
                    [RULE, "❯\u00a0", "  and then the gate", RULE],
                    ["─" * 60 + " fix-the-gate ─", "❯\u00a0one", "  two", RULE]):
            with self.subTest(box=box):
                self.asked = []
                self.assertEqual(self.typed(("pane:" + screen(*box), None)), "draft")
                self.assertEqual(len(self.asked), 1)        # nothing typed

    def test_a_screen_with_no_prompt_box(self):
        # a menu, a dialog, a box further up: no prompt to type into - said so
        trust = "\n".join([" Quick safety check: Is this a project you created or one you trust?",
                           "", " ❯ No, exit", "   Yes, I trust this folder", "",
                           " Enter to confirm · Esc to cancel"])
        menu = screen(RULE, " Do you want to proceed?", " ❯ 1. Yes", "   2. No", "",
                      under=("Enter to select · ↑/↓ to navigate · Esc to cancel",))
        old = screen(RULE, "❯\u00a0", RULE, under=("", "  work 5h", MODE, "⏺ more output"))
        for text in (trust, menu, old, screen(RULE, " ❯\u00a0", RULE), ""):
            with self.subTest(text=text[-50:]):
                self.asked = []
                self.assertEqual(self.typed(("pane:" + text, None)), "no prompt")
                self.assertEqual(len(self.asked), 1)

    def test_turned_off_after_the_look_nothing_is_typed(self):
        self.answers = [("pane:" + EMPTY, None), ("typed", None)]
        self.assertEqual(terms.type_compact("/dev/ttys071", timeout=5.0, wait=10.0,
                                            go=lambda: False), "off")
        self.assertEqual(len(self.asked), 1)
        self.asked, self.answers = [], [("pane:" + EMPTY, None), ("typed", None)]
        self.assertEqual(terms.type_compact("/dev/ttys071", timeout=5.0, wait=10.0,
                                            go=lambda: True), "typed")     # control
        self.assertEqual(len(self.asked), 2)

    def test_a_screen_that_changed_or_a_pane_that_went(self):
        self.assertEqual(self.typed(("pane:" + EMPTY, None), ("changed", None)), "changed")
        self.assertEqual(self.typed(("none\n", None)), "gone")
        self.assertEqual(self.typed(("pane:" + EMPTY, None), ("none", None)), "gone")

    def test_a_tty_that_is_no_pane_s_is_never_asked(self):
        for tty in ("", "/dev/ttys071\" & do shell script \"id", "/dev/console", "ttys", None):
            with self.subTest(tty=tty):
                self.asked = []
                self.assertEqual(self.typed(tty=tty), "gone")
                self.assertEqual(self.asked, [])
        # a row's tty as ps gives it: the device it names           (control)
        self.assertEqual(self.typed(("none", None), tty="ttys071"), "gone")
        self.assertEqual(len(self.asked), 1)
        self.assertIn('"/dev/ttys071"', self.asked[0][0][1])

    def test_what_the_gate_says_when_it_did_not_ask(self):
        # no event sent (the gate's "asked"): said so first - nothing was typed
        cases = ((None, {"asked": False, "refused": "not-running"},
                  "not sent: iTerm2 is not running"),
                 (None, {"asked": False, "refused": "busy"},
                  "not sent: iTerm2 is busy with another question"),
                 (None, {"asked": False, "refused": "waiting", "error": "-1700"},
                  "not sent: iTerm2 does not answer"),
                 (None, {"asked": False, "refused": "stuck"}, "not sent: iTerm2 does not answer"),
                 (None, {"asked": False, "refused": "io"}, "not sent: could not ask iTerm2"),
                 (None, {"asked": True, "error": "timeout"}, "iTerm2 did not answer in 5s"),
                 # the gate's codes are text, as osascript ended its message
                 (None, {"error": terms.AE_NOT_PERMITTED}, "iTerm2 refused (-1743)"),
                 (None, {"error": "-1700"}, "iTerm2 refused (-1700)"),
                 (None, {"error": terms.AE_TIMED_OUT}, "iTerm2 did not answer (-1712)"),
                 (None, {"error": "failed"}, "could not ask iTerm2"),
                 (None, {"refused": "io"}, "could not ask iTerm2"))
        for answer, why, said in cases:
            with self.subTest(why=why):
                self.assertEqual(self.typed((answer, why)), said)
        # the second ask: a timeout may come after the typing went in
        self.assertEqual(self.typed(("pane:" + EMPTY, None), (None, {"error": "timeout"})),
                         "iTerm2 did not answer in 5s - it may have typed it")
        self.assertEqual(self.typed(("pane:" + EMPTY, None), (None, {"error": terms.AE_TIMED_OUT})),
                         "iTerm2 did not answer (-1712) - it may have typed it")
        self.assertEqual(self.typed(("pane:" + EMPTY, None),
                                    (None, {"asked": False, "refused": "busy"})),
                         "not sent: iTerm2 is busy with another question")
        self.assertEqual(self.typed(("pane:" + EMPTY, None), ("odd\n", None)),
                         "iTerm2 said something else")

    def test_the_pane_is_found_by_its_tty_and_kept_by_its_id(self):
        # a loop item is a reference by index (measured, 2026-10-22: "item 1 of
        # every session of item 1 of every tab of item 1 of every window"): a
        # jump that reorders the windows between two events points it at another
        # pane. `whose tty is` answers by id ("session id ... of tab 1 of window
        # id ...", measured): moved, it fails - it never finds another pane
        for script in (terms.ITERM2.screen_script("/dev/ttys071"),
                       terms.ITERM2.compact_script("/dev/ttys071", EMPTY_BOX)):
            self.assertIn('(sessions of t whose tty is "/dev/ttys071")', script)
            self.assertIn("set s to item 1 of found\n", script)
            self.assertNotIn("repeat with s in", script)
            told = script[script.index("set s to item 1 of"):script.index("end tell")]
            self.assertIn("contents of s", told)

    def test_the_box_it_saw_cannot_steer_the_script(self):
        # the top rule holds the session's name: a quote in it stays text
        top = "─" * 60 + ' x" & (do shell script "id") & " ─'
        box = screen(top, "❯\u00a0", RULE)
        self.typed(("pane:" + box, None), ("typed", None))
        act = self.asked[1][0][1]
        self.assertIn(terms.applescript_str(top), act)
        self.assertNotIn('(do shell script "id")', act)


@unittest.skipUnless(__import__("shutil").which("osascript"), "macOS only")
class TestTheBoxIsComparedByCodePoint(unittest.TestCase):
    """compact_script's own check, run by osascript on screens: its handlers
    alone - no tell, so no app is reached."""

    def at_bottom(self, lines, box=EMPTY_BOX):
        # the screen as one text, its lines joined as iTerm2 joins them
        text = " & linefeed & ".join(terms.applescript_str(line) for line in lines) or '""'
        script = terms.ITERM2.BOX_HANDLERS + "return boxAtBottom(%s, {%s})" % (
            text, ", ".join(terms.applescript_str(line) for line in box))
        done = subprocess.run(["osascript", "-e", script], capture_output=True, text=True,
                              timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip() == "true"

    def test_the_box_it_saw_is_still_there(self):
        self.assertTrue(self.at_bottom(EMPTY.splitlines()))
        # under it blank lines, also of spaces: what a screen has
        self.assertTrue(self.at_bottom(EMPTY.splitlines() + ["   ", "\u00a0", ""]))

    def test_a_key_pressed_since(self):
        for prompt in ("❯\u00a0h", "❯ ", "❯\u00a0\u00a0", "❯"):
            with self.subTest(prompt=prompt):
                self.assertFalse(self.at_bottom(screen(RULE, prompt, RULE).splitlines()))

    def test_a_rule_that_changed(self):
        # the pane got narrower, or the session another name: not the box it saw
        top = "─" * 60 + " fix-the-gate ─"
        box = [top, "❯\u00a0", RULE]
        self.assertTrue(self.at_bottom(screen(*box).splitlines(), box))
        self.assertFalse(self.at_bottom(screen(top.upper(), "❯\u00a0", RULE).splitlines(), box))
        self.assertFalse(self.at_bottom(screen(RULE[1:], "❯\u00a0", RULE[1:]).splitlines()))

    def test_only_at_the_bottom(self):
        under = ("", "  work 5h 42%", MODE, "⏺ more output")
        self.assertFalse(self.at_bottom(screen(RULE, "❯\u00a0", RULE, under=under).splitlines()))
        self.assertTrue(self.at_bottom(screen(RULE, "❯\u00a0", RULE,
                                              under=under[:3]).splitlines()))   # control
        self.assertFalse(self.at_bottom([]))
        self.assertFalse(self.at_bottom(["❯\u00a0", RULE]))

    def test_iterm2_is_asked_only_for_the_screen_and_the_typing(self):
        # measured (2026-10-22, the end-to-end check): "paragraphs of
        # (contents of s)" inside the tell is one event to iTerm2 - "every
        # paragraph of contents of ..." - and it fails (-1700). Inside the tell:
        # the pane's text and the typing, and nothing done to the text
        script = terms.ITERM2.compact_script("/dev/ttys071", EMPTY_BOX)
        told = script[script.index('tell application "iTerm2"'):script.index("end tell")]
        for words in ("paragraphs of", "characters of", "count of", " id of "):
            self.assertNotIn(words, told)
        self.assertIn("contents of s", told)
        handlers = script[script.index("end tell"):]
        self.assertIn("paragraphs of", handlers)                            # control

    def test_the_scripts_compile(self):
        for script in (terms.ITERM2.screen_script("/dev/ttys071"),
                       terms.ITERM2.compact_script("/dev/ttys071", EMPTY_BOX)):
            done = testkit.compiles(self, terms.ITERM2, script)
            self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
