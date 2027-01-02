"""Tests for the TUI, driven through Textual's pilot.

These need Textual, which uv fetches: run them with `./test`. They FAIL rather
than skip when it is missing - a suite that reports "OK (skipped=12)" while the
screen is broken is a green light for nothing.

Everything that reaches the world (the session list, iTerm2) is injected, so no
test here depends on what is running on this machine.
"""
import asyncio
import subprocess
import threading
import time
import unittest
from unittest import mock

import ccwho_ui as ui


_UNPIN = []
# the collector asks doctor every 5 minutes: osascript, launchd, the disk - this
# machine's. Every test gets a doctor that says nothing; the tests of it call
# the real one by name, with what it reads stubbed
REAL_DOCTOR = getattr(ui.Collector, "doctor", None)


def setUpModule():
    import ccwho
    import testkit
    _UNPIN.append(testkit.pin_ccwho_dir(ccwho))
    # the quick check stats the Codex lock folder: never the user's own
    _UNPIN.append(testkit.pin_codex_home())
    ui.Collector.doctor = lambda self: ""
    _UNPIN.append(lambda: setattr(ui.Collector, "doctor", REAL_DOCTOR)
                  if REAL_DOCTOR is not None else delattr(ui.Collector, "doctor"))
    # a park is written to disk: never the user's own file. Through CCWHO_DIR,
    # which a hot reload keeps - a patched parks_path would be made anew
    import os
    import shutil
    import tempfile
    # where a new window opens is where you are (terms.default_app): not the
    # terminal these tests happen to run in
    here = mock.patch.dict(os.environ, {"TERM_PROGRAM": "iTerm.app"})
    here.start()
    _UNPIN.append(here.stop)
    parks = tempfile.mkdtemp(prefix="ccwho-test-parks-")
    os.environ["CCWHO_DIR"] = parks
    _UNPIN.append(lambda: (os.environ.pop("CCWHO_DIR", None), shutil.rmtree(parks, True)))


def tearDownModule():
    while _UNPIN:
        _UNPIN.pop()()
from textual.widgets import Input


def row(sid, attention="stopped", **kw):
    base = {"sessionId": sid, "project": "webshop", "attention": attention,
            "ts": "", "windowed": None,
            "title": "Issue 204", "tab_title": "✳ Issue 204 (claude)",
            "tty": "ttys022", "since": "5h", "doing": "Bash: read the verdict",
            "recap": "", "recap_age": "", "turns_since_recap": 0,
            "name": "webshop-e9", "pid": 2, "ask": "", "topic": "", "status": "idle",
            "cwd": "/Users/x/webshop", "first": "", "orphans": 0, "work": 0}
    base.update(kw)
    return base


LIVE = row("aaaa1111-0000-4000-8000-000000000001", "asks",
           recap="the gate flake, finally understood", recap_age="2d",
           turns_since_recap=23)
BUSY = row("bbbb2222-0000-4000-8000-000000000002", "busy", title="Release queue",
           tab_title="✳ Release queue (claude)", tty="ttys007", since="2m")


_NOW = __import__("time").time()
POINTS = [
    {"name": "2026-09-26T1310.json", "path": "/r/2026-09-26T1310.json", "at": _NOW - 300,
     "count": 1, "running": 1, "to_open": 0, "before_reboot": False, "booted": _NOW - 1800},
    {"name": "2026-09-26T1222.json", "path": "/r/2026-09-26T1222.json", "at": _NOW - 3000,
     "count": 12, "running": 1, "to_open": 11, "before_reboot": True, "booted": _NOW - 1800},
]


class FakeCollector:
    def __init__(self, fleet=None, brief=None):
        self.fleet_value = fleet or ui.Fleet([LIVE, BUSY], True, "12:00:00")
        self.brief_value = brief or {
            "title": "Issue 204", "goal": "fix the gate flake",
            "you_said": "rebase and land", "recap": "the gate flake, understood",
            "recap_ts": "2026-09-18T10:00:00.000Z", "recap_age": "2d",
            "turns_since_recap": 23, "progress": ["Bash: run the gate"],
            "closing": "Shall I land it?",
            "aka": {"short_id": "aaaa", "session_id": LIVE["sessionId"],
                    "name": "webshop-e9", "pid": 2, "cwd": "/Users/x/webshop",
                    "tty": "ttys022"}}
        self.calls = 0

    def due(self, visible=None, now=None):
        return True

    last = 0.0
    digest = None

    def mark(self, now=None):
        self.last = now or 1.0

    def changed(self):
        return False            # the world sits still unless a test says so

    saved = 14

    def saved_count(self):
        return self.saved

    def restore(self, path=None, report=None):
        return "reopened 14 session(s)"

    def save_points(self, live_ids=()):
        return [dict(p) for p in POINTS]

    reloads = 0

    def reload(self):
        type(self).reloads += 1

    def fleet(self):
        self.calls += 1
        return self.fleet_value

    def brief(self, row):
        return self.brief_value

    killed = None

    def kill_loops(self, row):
        self.killed = (self.killed or []) + [row.get("sessionId")]
        return ["killed loop 86246"]

    # the session index the search reads for ended sessions: none, unless a
    # test gives it some
    index_value = None
    index_calls = 0

    def index(self):
        self.index_calls += 1
        return dict(self.index_value or {})

    # the grep of what was said: {query: {session id: Said}} - or a set of ids,
    # each then found with no Said - and each call made
    grep_value = None
    grep_calls = None

    def grep(self, entries, query, stop=None, progress=None):
        self.grep_calls = (self.grep_calls or []) + [(query, stop)]
        found = (self.grep_value or {}).get(query, ())
        return dict(found) if isinstance(found, dict) else dict.fromkeys(found)

    reopened = None
    reopen_answer = "reopened 71be8658-abb5-45be-9749-81ff1126388e"

    def reopen_ended(self, row):
        self.reopened = (self.reopened or []) + [row.get("sessionId")]
        return self.reopen_answer


class FakeAdapter:
    def __init__(self, answer="focused s022", hang=False, copy_error=""):
        self.answer, self.hang, self.asked = answer, hang, []
        self.attached, self.attached_rows = [], []
        self.kept_in_front = 0
        self.copied, self.copy_error = [], copy_error
        self.alerted, self.alert_error = [], ""
        self.compacted, self.compact_answer, self.compact_hold = [], "typed", None

    def compact(self, row, deadline=5.0, go=None):
        """As terms.type_compact: the look, then go() before the typing."""
        self.compacted.append(row.get("sessionId"))
        if self.compact_hold is not None:
            self.compact_hold.wait(10)
        if isinstance(self.compact_answer, Exception):
            raise self.compact_answer
        if self.compact_answer == "typed" and go is not None and not go():
            return "off"
        return self.compact_answer

    def alert(self, text, write):
        self.alerted.append(text)
        if isinstance(self.alert_error, Exception):
            raise self.alert_error
        return self.alert_error

    def copy(self, text):
        self.copied.append(text)
        return self.copy_error

    def keep_in_front(self):
        self.kept_in_front += 1

    def attach(self, cmd, deadline=5.0, row=None):
        self.attached.append(cmd)
        self.attached_rows.append(row)
        if self.hang:
            import time
            time.sleep(deadline + 0.2)
        return "attached in a new window"

    def focus(self, row, deadline=5.0):
        self.asked.append(row.get("sessionId"))
        if self.hang:
            import time
            time.sleep(deadline + 0.2)
            return f"iTerm2 did not answer in {deadline:g}s"
        return self.answer


class UiTest(unittest.IsolatedAsyncioTestCase):
    def app(self, collector=None, adapter=None):
        return ui.CcwhoUi(adapter=adapter or FakeAdapter(),
                          collector=collector or FakeCollector())

    def screen_text(self, app):
        # Textual 8 keeps a Static's text in .content (older versions: .renderable)
        return "\n".join(str(getattr(w, "content", "")) for w in app.query("Static"))

    def stack(self, app):
        return [type(s).__name__ for s in app.screen_stack]

    def twice(self, app, key, char=None):
        """A key two times with no wait between: the second is on its way
        before the first is handled (a held key, a busy machine)."""
        for _ in range(2):
            app.post_message(ui.events.Key(key, char))

    def click_at(self, app, x, y):
        """A click as a terminal sends it: Textual makes the click of it, and
        counts it as the second of two or not."""
        for kind in (ui.events.MouseDown, ui.events.MouseUp):
            app.post_message(kind(None, x, y, 0, 0, 1, False, False, False,
                                  screen_x=x, screen_y=y))

    def click_twice_on(self, app, selector):
        """Two clicks on a part of the open box with no wait between."""
        at = app.screen.query_one(selector).region
        self.click_at(app, at.x + 1, at.y)
        self.click_at(app, at.x + 1, at.y)

    async def settled(self, pilot):
        await pilot.pause(0.3)
        await pilot.pause()


class TestAPressOnARowThatIsGone(UiTest):
    """A scan takes a row away, and until the screen is painted again its text is
    still where it was. A press there ended the list: Textual asked the parent of
    that text for its place, and it had none (Textual 8.2.8, 2026-12-30)."""

    def texts(self, app, count):
        """Where the text of `count` widgets is, as Textual finds it for a press."""
        found = {}
        for y in range(app.size.height):
            for x in range(app.size.width):
                widget, offset = app.screen.get_widget_and_offset_at(x, y)
                if offset is not None and isinstance(widget, ui.Row):
                    found.setdefault(widget, (x, y))
        self.assertGreaterEqual(len(found), count)
        return list(found.items())[:count]

    def take_away(self, widget):
        """As Textual does it: the parent goes first, the screen changes later."""
        parent = widget.parent
        widget._detach()
        return parent

    def mouse(self, app, kind, at, button=1):
        app.post_message(kind(None, *at, 0, 0, button, False, False, False,
                              screen_x=at[0], screen_y=at[1]))

    async def test_a_press_on_it_does_not_end_the_list(self):
        app = self.app()
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settled(pilot)
            [(widget, at)] = self.texts(app, 1)
            parent = self.take_away(widget)
            self.click_at(app, *at)
            await self.settled(pilot)
            widget._attach(parent)              # the app's own end asks for it
            self.assertIsNone(app._exception)
            self.assertTrue(app.is_running)

    async def test_its_release_is_no_click_on_the_row_you_clicked_before(self):
        # Textual keeps what the last press was on: the next row, moved up there
        # by the paint, was clicked by a release alone (review)
        app = self.app()
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settled(pilot)
            (gone, at), (row, there) = self.texts(app, 2)
            made, real = [], ui.events.Click.from_event
            with mock.patch.object(ui.events.Click, "from_event",
                                   lambda widget, *a, **kw: made.append(widget) or real(widget, *a, **kw)):
                self.click_at(app, *there)
                await pilot.pause()
                self.assertEqual(made, [row])                   # control: a click is one
                parent = self.take_away(gone)
                self.mouse(app, ui.events.MouseDown, at)
                self.mouse(app, ui.events.MouseUp, there)
                await self.settled(pilot)
                gone._attach(parent)
                self.assertEqual(made, [row])

    async def test_a_press_on_a_row_that_is_there_starts_a_selection(self):   # control
        app = self.app()
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settled(pilot)
            (_first, start), (_widget, at) = self.texts(app, 2)
            self.mouse(app, ui.events.MouseDown, start)
            await pilot.pause()
            self.mouse(app, ui.events.MouseMove, at)
            await self.settled(pilot)
            self.assertTrue(app.screen.selections)


class TestTheList(UiTest):
    async def test_the_panel_is_kept_in_front_from_the_start(self):
        # the hotkey panel loses the focus iTerm2 gives it - see ccwho_panel;
        # whether this window IS the panel is the adapter's question, not ours
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(adapter.kept_in_front, 1)

    async def test_it_groups_by_what_each_session_needs(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            text = self.screen_text(app)
            self.assertIn("NEEDS YOU", text)
            self.assertIn("BUSY", text)
            self.assertIn("Issue 204", text)

    async def test_the_second_line_is_the_recap_with_its_age(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            text = self.screen_text(app)
            self.assertIn("gate flake, finally understood", text)
            self.assertIn("2d", text)

    async def test_an_empty_fleet_says_what_to_do(self):
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIn("No Claude Code sessions running", self.screen_text(app))

    async def test_an_unreadable_source_says_so_rather_than_looking_empty(self):
        fleet = ui.Fleet([], False, "12:00:00",
                         "cannot read the session list - run `ccwho doctor`")
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIn("ccwho doctor", self.screen_text(app))


class TestSecureInputShowsInTheList(UiTest):
    """The list can come forward without the hotkey (click iTerm2, run
    `ccwho`), so it is where a dead hotkey gets explained."""

    LINE = ("hotkey: Discord (pid 7835) holds Secure Input, so no hotkey"
            " reaches any app - lock the screen (Ctrl+Cmd+Q) and log back in")

    async def test_it_is_shown_above_the_list(self):
        fleet = ui.Fleet([LIVE], True, "12:00:00", secure=self.LINE)
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            banner = app.query_one("#banner")
            self.assertTrue(banner.display)
            self.assertIn("Ctrl+Cmd+Q", str(banner.render()))

    async def test_nothing_held_means_no_banner(self):                # control
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#banner").display)

    async def test_it_does_not_hide_a_fleet_error(self):
        fleet = ui.Fleet([], False, "12:00:00", "could not read the fleet: boom",
                         secure=self.LINE)
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            text = str(app.query_one("#banner").render())
            self.assertIn("boom", text)
            self.assertIn("Ctrl+Cmd+Q", text)


class TestTheListShowsDoctorsFirstFault(UiTest):
    """`ccwho --watch` showed doctor's first fault in its header - the only
    place a fault showed without `ccwho doctor`. The watch is gone (the owner's
    CLI revamp, 2026-10-06); the list shows it on its warning line."""

    LINE = "autosave job: loaded but not running - run `ccwho doctor`"

    async def test_it_is_shown_above_the_list(self):
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE], True, "12:00:00",
                                                              doctor=self.LINE)))
        async with app.run_test() as pilot:
            await pilot.pause()
            banner = app.query_one("#banner")
            self.assertTrue(banner.display)
            self.assertIn("⚠ autosave job: loaded but not running", str(banner.render()))

    async def test_a_healthy_machine_shows_nothing(self):                 # control
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#banner").display)

    async def test_it_hides_neither_a_fleet_error_nor_secure_input(self):
        fleet = ui.Fleet([], False, "12:00:00", "could not read the fleet: boom",
                         secure=TestSecureInputShowsInTheList.LINE, doctor=self.LINE)
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            text = str(app.query_one("#banner").render())
            for part in ("boom", "Ctrl+Cmd+Q", "autosave job"):
                self.assertIn(part, text)


class TestTheCollectorAsksDoctor(unittest.TestCase):
    """At most every DOCTOR_TTL (ccwho.doctor_banner_cached), on a thread of its
    own - a scan never waits for its checks - and never the reason the list
    goes down."""

    def collector(self, answer):
        import ccwho as runner
        c = ui.Collector()
        c.reload = lambda: None
        c.doctor = lambda: REAL_DOCTOR(c)
        self.states = []
        real = runner.doctor_banner_cached
        self.addCleanup(setattr, runner, "doctor_banner_cached", real)
        runner.doctor_banner_cached = lambda state, now=None: self.states.append(state) or answer(state)
        real_collect = ui.engine.collect
        self.addCleanup(setattr, ui.engine, "collect", real_collect)
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or ([LIVE], {}))
        self.addCleanup(self.settle, c)
        return c

    def settle(self, c):
        """Doctor's answer is in once its thread has ended."""
        thread = getattr(c, "doctor_thread", None)
        if thread is not None:
            thread.join(5)
            self.assertFalse(thread.is_alive(), "doctor's thread did not end")

    def test_its_line_reaches_the_fleet(self):
        c = self.collector(lambda state: "autosave job: not loaded")
        c.fleet()
        self.settle(c)
        self.assertEqual(c.fleet().doctor, "autosave job: not loaded")

    def test_a_slow_doctor_does_not_hold_the_rows(self):
        # its checks are subprocesses and an ask of iTerm2: seconds when one
        # is slow. The rows come first, its line on a later scan (review 1 of
        # the CLI revamp, slice 1)
        import time
        go = threading.Event()
        self.addCleanup(go.set)
        c = self.collector(lambda state: go.wait(3) and "autosave job: not loaded")
        began = time.monotonic()
        first = c.fleet()
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertEqual((len(first.rows), first.doctor), (1, ""))
        go.set()
        self.settle(c)
        self.assertEqual(c.fleet().doctor, "autosave job: not loaded")

    def test_one_doctor_at_a_time(self):
        # a slow one is not joined by another on every scan
        go = threading.Event()
        self.addCleanup(go.set)
        c = self.collector(lambda state: go.wait(3) and "")
        for _ in range(3):
            c.fleet()
        go.set()
        self.settle(c)
        self.assertEqual(len(self.states), 1)

    def test_one_cache_across_scans(self):
        # the TTL lives in the state it is given: a new one each scan would
        # run doctor's checks every 20 seconds
        c = self.collector(lambda state: "")
        c.fleet()
        self.settle(c)
        c.fleet()
        self.settle(c)
        self.assertEqual(len(self.states), 2)
        self.assertIs(self.states[0], self.states[1])

    def test_a_failing_doctor_never_takes_the_fleet_down(self):
        # nor prints its traceback over the screen: an error a thread does not
        # catch goes to threading.excepthook, which writes it to stderr
        def boom(state):
            raise RuntimeError("launchctl moved")
        uncaught = []
        self.addCleanup(setattr, threading, "excepthook", threading.excepthook)
        threading.excepthook = uncaught.append
        c = self.collector(boom)
        c.fleet()
        self.settle(c)
        fleet = c.fleet()
        self.assertEqual((len(fleet.rows), fleet.doctor), (1, ""))
        self.assertEqual(uncaught, [])

    def test_a_doctor_thread_that_cannot_start_never_takes_the_fleet_down(self):
        # "can't start new thread": the scan keeps its rows (review 2 of the
        # CLI revamp, slice 1), and the next scan tries again
        c = self.collector(lambda state: "autosave job: not loaded")
        with mock.patch.object(threading.Thread, "start",
                               side_effect=RuntimeError("can't start new thread")):
            fleet = c.fleet()
        self.assertEqual((len(fleet.rows), fleet.doctor), (1, ""))
        c.fleet()
        self.settle(c)
        self.assertEqual(c.fleet().doctor, "autosave job: not loaded")

    def test_a_failing_doctor_keeps_its_last_answer(self):
        # "could not tell" is not "fixed"
        answers = iter(["autosave job: not loaded"])

        def first_then_failing(state):
            return next(answers)                     # StopIteration the second time
        c = self.collector(first_then_failing)
        c.fleet()
        self.settle(c)
        c.fleet()                                    # its checks fail this time
        self.settle(c)
        self.assertEqual(len(self.states), 2)
        self.assertEqual(c.fleet().doctor, "autosave job: not loaded")

    def test_a_failed_scan_says_why_after_doctor_s_first_look(self):
        # the real doctor line, not a stand-in: "claude: not found" explains
        # the error once doctor's first look is in, not 5 minutes later
        # (review 4 of the CLI revamp, slice 1)
        import ccwho as runner
        c = ui.Collector()
        c.reload = lambda: None
        c.doctor = lambda: REAL_DOCTOR(c)
        facts = {"claude": "", "iterm_ok": True, "handler_registered": True,
                 "launchd_loaded": True, "last_run_age": 10.0, "newest_manifest_age": 10.0,
                 "cc_status_hook": True, "settings_path": "/x", "iterm_use": "in use",
                 "iterm_host": True}
        for owner, name, value in (
                (runner.setup, "gather", lambda **kw: dict(facts)),
                (runner, "usage_facts", lambda now=None: {"usage_roots": [],
                                                          "usage_newest_age": None})):
            self.addCleanup(setattr, owner, name, getattr(owner, name))
            setattr(owner, name, value)
        self.addCleanup(setattr, ui.engine, "collect", ui.engine.collect)

        def failing(cache=None, status=None):
            raise OSError("no claude")
        ui.engine.collect = failing
        self.addCleanup(self.settle, c)
        c.fleet()
        self.settle(c)
        fleet = c.fleet()
        self.assertIn("could not read the fleet", fleet.error)
        self.assertIn("claude", fleet.doctor)

    def test_a_scan_that_failed_still_says_what_doctor_found(self):
        # doctor's line is what explains the error: "claude: not found"
        # (review 1 of the CLI revamp, slice 1)
        c = self.collector(lambda state: "claude: not found")

        def failing(cache=None, status=None):
            raise OSError("no claude")
        ui.engine.collect = failing
        c.fleet()
        self.settle(c)
        fleet = c.fleet()
        self.assertIn("could not read the fleet", fleet.error)
        self.assertEqual(fleet.doctor, "claude: not found")


class TestTheListsStopIsACommandCcwhoTakes(unittest.TestCase):
    """`x` then `s` runs `ccwho stop <id> --yes` as its own process: the rules
    of every command (COMMAND_TAKES) take that argv as it is (review 1 of the
    CLI revamp, slice 3a)."""

    def test_its_argv_passes_the_rules(self):
        import ccwho as runner
        ran = []

        def run(argv, **k):
            ran.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(ui.subprocess, "run", side_effect=run):
            ui.Collector().stop_session({"sessionId": "8e7b30bc-1111-4222-8333-abcdefabcdef"})
        argv = ran[0][2:]                         # past the python and ccwho.py
        self.assertEqual(argv[0], "stop")
        self.assertEqual(runner.command_args(argv[0], argv[1:]), argv[1:])


class TestTheCollectorLooksForSecureInput(unittest.TestCase):
    def fleet_with(self, holder):
        import ccwho_setup as setup
        collector = ui.Collector()
        collector.reload = lambda: None
        real = ui.engine.collect, setup.secure_input_holder
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or ([], {}))
        setup.secure_input_holder = lambda *a, **k: holder
        try:
            return collector.fleet()
        finally:
            ui.engine.collect, setup.secure_input_holder = real

    def test_a_holder_reaches_the_fleet(self):
        fleet = self.fleet_with({"pid": 7835, "app": "Discord"})
        self.assertIn("Discord", fleet.secure)
        self.assertIn("Ctrl+Cmd+Q", fleet.secure)

    def test_no_holder_is_quiet(self):                                # control
        self.assertEqual(self.fleet_with(None).secure, "")

    def test_a_failing_look_never_takes_the_fleet_down(self):
        import ccwho_setup as setup
        collector = ui.Collector()
        collector.reload = lambda: None
        real = ui.engine.collect, setup.secure_input_holder
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or ([LIVE], {}))
        def boom(*a, **k):
            raise RuntimeError("ioreg moved")
        setup.secure_input_holder = boom
        try:
            fleet = collector.fleet()
        finally:
            ui.engine.collect, setup.secure_input_holder = real
        self.assertEqual(len(fleet.rows), 1)
        self.assertEqual(fleet.secure, "")


class TestTheListLetsGoOfLaunchesItSeesRunning(unittest.TestCase):
    """The list scans all day: a launch that timed out and then ran is seen
    here first. Its claim must go, or a reopen after the session ends says
    "restart iTerm2" for a launch that worked."""

    SID = "8e7b30bc-1111-4222-8333-abcdefabcdef"

    def claim_after(self, rows):
        import os, shutil, tempfile, time
        import ccwho as runner
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        # put back as it was: setUpModule's CCWHO_DIR keeps every park away
        # from the user's own file
        env = mock.patch.dict(os.environ, {"CCWHO_DIR": tmp})
        env.start()
        self.addCleanup(env.stop)
        runner._write_claim(self.SID, {"pid": 4_000_000, "since": time.time() - 5,
                                       "sessionId": self.SID, "unresolved": True,
                                       "iterm_pid": 4_000_000})
        collector = ui.Collector()
        collector.reload = lambda: None
        collector.secure_input = lambda: ""
        asked = []
        collector.usage = lambda rows, procs=None: asked.append(procs) or {"state": "unknown"}
        self.addCleanup(lambda: self.assertEqual(asked, [{}]))   # collect's own procs
        real = ui.engine.collect
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or (list(rows), {}))
        try:
            collector.fleet()
        finally:
            ui.engine.collect = real
        return runner._reason(runner._read_claim(self.SID), time.time(), None)[0] == "unresolved"

    def test_a_ccwho_that_will_not_import_keeps_the_list_up(self):
        import sys
        collector = ui.Collector()
        collector.reload = lambda: None
        collector.secure_input = lambda: ""
        collector.usage = lambda rows, procs=None: {"state": "unknown"}
        real, saved = ui.engine.collect, sys.modules.get("ccwho")
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or ([row(self.SID)], {}))
        sys.modules["ccwho"] = None
        try:
            fleet = collector.fleet()
        finally:
            ui.engine.collect = real
            sys.modules["ccwho"] = saved
        self.assertEqual([r["sessionId"] for r in fleet.rows], [self.SID])

    def test_a_session_on_the_list_lets_go_of_its_claim(self):
        self.assertFalse(self.claim_after([row(self.SID)]))

    def test_one_not_on_it_keeps_it(self):                              # control
        self.assertTrue(self.claim_after([row("99999999-9999-4999-8999-999999999999")]))

    def test_a_claim_made_during_the_lists_scan_survives_it(self):
        # the list's `claude agents` read can take 30 s: a claim made while it
        # ran may be a new launch of a session that has ended since
        import os, shutil, tempfile, time
        import ccwho as runner
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        # put back as it was: setUpModule's CCWHO_DIR keeps every park away
        # from the user's own file
        env = mock.patch.dict(os.environ, {"CCWHO_DIR": tmp})
        env.start()
        self.addCleanup(env.stop)

        def collect(cache=None, status=None):
            time.sleep(0.02)
            runner._write_claim(self.SID, {"pid": 4_000_000, "since": time.time(), "sessionId": self.SID,
                                           "unresolved": True, "iterm_pid": 4_000_000})
            time.sleep(0.02)
            status.update(source_ok=True)
            return [row(self.SID)], {}
        collector = ui.Collector()
        collector.reload = lambda: None
        collector.secure_input = lambda: ""
        collector.usage = lambda rows, procs=None: {"state": "unknown"}
        real = ui.engine.collect
        ui.engine.collect = collect
        try:
            collector.fleet()
        finally:
            ui.engine.collect = real
        self.assertEqual(runner._reason(runner._read_claim(self.SID), time.time(), None)[0], "unresolved")


class TestOneSessionThatRunsTwice(UiTest):
    """One conversation resumed in two panes is two rows with one id. The list planned
    one more row than it had, and went down as it moved them (2026-12-31)."""

    async def lists(self, *scans):
        app = self.app(FakeCollector(ui.Fleet(scans[0], True, "10:00:00", "")))
        async with app.run_test(size=(120, 40)) as pilot:
            await self.settled(pilot)
            seen = []
            for rows in scans[1:]:
                app.show(ui.Fleet(rows, True, "10:00:05", ""))
                await self.settled(pilot)
                seen.append([w.row["pid"] for w in app.query(ui.Row)])
            return seen

    async def test_the_second_start_does_not_take_the_list_down(self):
        again = dict(BUSY, pid=3, tty="ttys008")
        self.assertEqual(await self.lists([LIVE, BUSY], [LIVE, BUSY, again]), [[2, 2, 3]])

    async def test_nor_a_move_while_both_run_nor_the_end_of_one(self):
        again = dict(BUSY, pid=3, tty="ttys008")
        seen = await self.lists([LIVE, BUSY], [LIVE, BUSY, again],
                                [dict(LIVE, attention="busy"), dict(again, attention="asks"), BUSY], [LIVE, BUSY])
        self.assertEqual([sorted(pids) for pids in seen], [[2, 2, 3], [2, 2, 3], [2, 2]])

    async def test_with_one_of_each_the_rows_are_moved_not_made_again(self):           # control
        app = self.app(FakeCollector(ui.Fleet([LIVE, BUSY], True, "10:00:00", "")))
        async with app.run_test(size=(120, 40)) as pilot:
            await self.settled(pilot)
            were = set(app.query(ui.Row))
            app.show(ui.Fleet([dict(LIVE, attention="busy"), dict(BUSY, attention="asks")], True, "10:00:05", ""))
            await self.settled(pilot)
            self.assertEqual(set(app.query(ui.Row)), were)


class TestTheListNotesRexsWindows(unittest.TestCase):
    """You change tabs in Rex itself too: the list notes which window shows which,
    so a jump brings a tab back in the window it was last open in."""

    def scan(self, *rows, note=None):
        noted = []
        collector = ui.Collector()
        collector.reload = lambda: None
        collector.secure_input = lambda: ""
        collector.usage = lambda rows, procs=None: {"state": "unknown"}

        def collect(cache=None, status=None):
            status.update(source_ok=True)
            return list(rows), {}
        with mock.patch.object(ui.engine, "collect", collect), mock.patch.object(
                ui.engine.terms.REX, "note_tabs", note or noted.append, create=True):
            return collector.fleet(), noted

    def test_each_scan_notes_them_with_a_deadline(self):
        _fleet, noted = self.scan(dict(row("11111111-1111-4111-8111-111111111111"), terminal="rex"), dict(row("22222222-2222-4222-8222-222222222222"), terminal="iterm2"))
        self.assertEqual(len(noted), 1)
        self.assertLessEqual(noted[0], 2.0)

    def test_windows_that_did_not_come_back_are_said_with_the_command(self):
        its = dict(row("11111111-1111-4111-8111-111111111111"), terminal="rex")
        for missing, says in ((3, "3 Rex windows are not open again - ccwho restore --windows"),
                              (1, "1 Rex window is not open again - ccwho restore --windows"), (0, "")):
            with mock.patch.object(ui.engine.terms.REX, "windows_missing", lambda: missing):
                self.assertEqual(self.scan(its)[0].doctor, says)

    def test_it_does_not_hide_what_doctor_says(self):
        its = dict(row("11111111-1111-4111-8111-111111111111"), terminal="rex")
        with mock.patch.object(ui.engine.terms.REX, "windows_missing", lambda: 2), \
                mock.patch.object(ui.Collector, "doctor", lambda self: "no save job"):
            self.assertEqual(self.scan(its)[0].doctor,
                             "no save job\n⚠ 2 Rex windows are not open again - ccwho restore --windows")

    def test_with_no_session_in_rex_nothing_is_asked(self):                 # control
        for rows in ((), (dict(row("11111111-1111-4111-8111-111111111111"), terminal="iterm2"), dict(row("22222222-2222-4222-8222-222222222222")))):
            self.assertEqual(self.scan(*rows)[1], [])

    def test_a_look_that_fails_leaves_the_list_as_it_is(self):
        def broken(_deadline):
            raise AttributeError("an engine of before")
        fleet, _ = self.scan(dict(row("11111111-1111-4111-8111-111111111111"), terminal="rex"), note=broken)
        self.assertEqual((len(fleet.rows), fleet.error), (1, ""))


class TestKeys(UiTest):
    async def test_enter_goes_to_the_selected_session(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])

    async def test_a_hung_iterm_does_not_freeze_the_keys(self):
        app = self.app(adapter=FakeAdapter(hang=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.press("j")              # while the focus call is stuck
            await pilot.pause()
            self.assertTrue(app.rows_on_screen(), "the list is still there")

    async def test_right_opens_the_brief_and_left_closes_it(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertTrue(app.query_one("#detail").display)
            self.assertIn("Shall I land it?", self.screen_text(app))
            await pilot.press("left")
            await pilot.pause()
            self.assertFalse(app.query_one("#detail").display)

    async def test_at_a_narrow_width_the_brief_takes_the_screen(self):
        app = self.app()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertTrue(app.query_one("#detail").has_class("full"))
            self.assertFalse(app.query_one("#list").display)

    async def test_search_narrows_the_list(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            for ch in "release":
                await pilot.press(ch)
            await pilot.pause()
            text = self.screen_text(app)
            self.assertIn("Release queue", text)
            self.assertNotIn("Issue 204", text)

    async def test_escape_clears_the_search(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            for ch in "release":
                await pilot.press(ch)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertIn("Issue 204", self.screen_text(app))

    async def test_a_search_matching_nothing_says_so(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            for ch in "zzzz":
                await pilot.press(ch)
            # once what was said is searched too: half a second after the last key
            for _ in range(60):
                if "no session matches" in self.screen_text(app):
                    break
                await pilot.pause(0.05)
            self.assertIn("no session matches", self.screen_text(app))


class TestTheAdapterTalksToIterm(unittest.TestCase):
    """The device path is what AppleScript matches on. `s022` is the short form
    the LIST shows; `/dev/s022` is not a terminal that exists."""

    def test_it_passes_the_real_device_path(self):
        seen = {}

        class Done:
            returncode, stdout, stderr = 0, "focused s022", ""

        def fake(cmd, **kw):
            seen["cmd"] = cmd
            return Done()

        real = ui.subprocess.run
        ui.subprocess.run = fake
        try:
            ui.Adapter().focus({"tty": "ttys022", "pid": 1})
        finally:
            ui.subprocess.run = real
        self.assertIn("/dev/ttys022", seen["cmd"])

    def test_a_jump_has_the_time_a_busy_mac_needs(self):
        import testkit
        given = []
        testkit.patch(self, ui.engine.terms, "focus", lambda app, tty, deadline: given.append(deadline) or "focused")
        ui.Adapter().focus({"tty": "ttys022", "pid": 1})
        self.assertEqual((given, ui.FOCUS_DEADLINE), ([ui.engine.terms.JUMP_DEADLINE], ui.engine.terms.JUMP_DEADLINE))

    def test_a_long_form_tty_is_not_doubled(self):
        seen = {}

        class Done:
            returncode, stdout, stderr = 0, "focused", ""

        def fake(cmd, **kw):
            seen["cmd"] = cmd
            return Done()

        real = ui.subprocess.run
        ui.subprocess.run = fake
        try:
            ui.Adapter().focus({"tty": "/dev/ttys022", "pid": 1})
        finally:
            ui.subprocess.run = real
        self.assertIn("/dev/ttys022", seen["cmd"])
        self.assertNotIn("/dev//dev", " ".join(seen["cmd"]))

    def said_after_a_refusal(self, act):
        class Refused:
            returncode, stdout = 1, ""
            stderr = "execution error: Can\u2019t get window of /Users/x/secret. (-1728)"
        real = ui.subprocess.run
        ui.subprocess.run = lambda *a, **k: Refused()
        try:
            return act(ui.Adapter())
        finally:
            ui.subprocess.run = real

    def test_a_refused_focus_is_said_by_its_code(self):
        # osascript's message quotes paths and tab names: its code, never its text
        said = self.said_after_a_refusal(lambda a: a.focus({"tty": "ttys022", "pid": 1}))
        self.assertIn("(-1728)", said)
        self.assertNotIn("/Users/x/secret", said)

    def test_a_focus_iterm2_did_not_answer_is_not_a_refusal(self):
        class Stuck:
            returncode, stdout, stderr = 1, "", "execution error: AppleEvent timed out. (-1712)"
        real = ui.subprocess.run
        ui.subprocess.run = lambda *a, **k: Stuck()
        try:
            said = ui.Adapter().focus({"tty": "ttys022", "pid": 1})
            attached = ui.Adapter().attach("claude attach x")
        finally:
            ui.subprocess.run = real
        for text in (said, attached):
            self.assertNotIn("refused", text)
            self.assertIn("did not answer", text)

    def test_a_refused_attach_is_said_by_its_code(self):
        said = self.said_after_a_refusal(lambda a: a.attach("claude attach x"))
        self.assertIn("(-1728)", said)
        self.assertNotIn("/Users/x/secret", said)

    def test_a_session_with_no_window_says_so_and_runs_nothing(self):
        ran = []
        real = ui.subprocess.run
        ui.subprocess.run = lambda *a, **k: ran.append(a) or None
        try:
            said = ui.Adapter().focus({"tty": "", "pid": 42})
        finally:
            ui.subprocess.run = real
        self.assertEqual(ran, [])
        self.assertIn("42", said)
        # it runs: a resume line would start a second process on it
        self.assertNotIn("resume", said)


class TestCtrlQIsTheWayToTheShell(UiTest):
    """q hides Rex's quick terminal, so there ctrl+q is what ends the list."""

    async def ends(self, key, search=False, box=False):
        app = self.app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            if search:
                await pilot.press("slash")
            if box:
                from textual.screen import ModalScreen
                await app.push_screen(ModalScreen())
            await pilot.press(key)
            await pilot.pause()
        return app.return_value

    async def test_ctrl_q_says_shell_and_q_does_not(self):
        self.assertEqual(await self.ends("ctrl+q"), "shell")
        self.assertEqual(await self.ends("ctrl+q", search=True), "shell")
        self.assertEqual(await self.ends("ctrl+q", box=True), "shell")
        self.assertIsNone(await self.ends("q"))

    def quits(self, pane, hides=True, scan=0.0, key="q", then="", after=0.0):
        """(exit code, the panes hidden, seconds from the key to that, and to the
        end) of a real list that gets `key` while a scan of `scan` seconds is out."""
        import os
        import testkit
        out, hid, at = threading.Event(), [], {}

        class Pressed(ui.CcwhoUi):
            def on_mount(self):
                super().on_mount()
                self.set_interval(0.05, self.press_once)

            def press_once(self):
                if out.is_set() and "key" not in at:
                    at["key"] = time.monotonic()
                    self.simulate_key(key)
                    if after:
                        self.set_timer(after, lambda: self.simulate_key(then))
                    else:
                        self.simulate_key(then or key)      # a second one changes nothing

        class Scans(FakeCollector):
            def fleet(self, *args, **kw):
                out.set()
                time.sleep(scan)
                return super().fleet(*args, **kw)

        def hide(block, deadline, wanted):
            if then:
                time.sleep(0.6)                 # Rex is slow: the second key comes first
                if hides == "asked":
                    return wanted()
            hid.append(block)
            at["hid"] = time.monotonic()
            return hides
        testkit.patch(self, ui.engine.terms.REX, "hide_quick", hide)
        with mock.patch.dict(os.environ, {"CCWHO_HIDE_PANE": pane}):
            code = ui.main(Pressed(adapter=FakeAdapter(), collector=Scans()), headless=True)
        return code, hid, at.get("hid", 0) - at["key"], time.monotonic() - at["key"]

    def test_q_hides_the_pane_the_runner_named_and_says_so(self):
        self.assertEqual(self.quits("block:q")[:2], (44, ["block:q"]))
        self.assertEqual(self.quits("block:q", hides=False)[:2], (0, ["block:q"]))
        self.assertEqual(self.quits("")[:2], (0, []))
        self.assertEqual(self.quits("block:q", key="ctrl+q")[:2], (0, []))

    def test_ctrl_q_after_q_never_leaves_the_shell_in_a_hidden_window(self):
        # it is asked for just before Rex hides it; once it is hidden, it is waited in
        self.assertEqual(self.quits("block:q", hides="asked", then="ctrl+q", after=0.1)[0], 0)
        self.assertEqual(self.quits("block:q", hides=True, then="ctrl+q", after=0.1)[0], 44)
        # with no time between them Textual takes ctrl+q first: q hides nothing then
        self.assertEqual(self.quits("block:q", hides=True, then="ctrl+q", scan=1.5)[:2], (0, []))

    def test_a_scan_that_is_out_does_not_hold_the_window(self):
        # it holds the end of this process: up to 11 s (measured 2026-12-31)
        code, hid, hidden, ended = self.quits("block:q", scan=6.0)
        self.assertEqual((code, hid), (44, ["block:q"]))
        self.assertGreater(ended, 4.0, "the scan was not out: this proves nothing")
        self.assertLess(hidden, ended - 2.0)


class TestRestart(UiTest):
    async def test_r_exits_with_the_code_the_runner_re_execs_on(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("r")
            await pilot.pause()
        self.assertEqual(app.return_value, "restart",
                         "exit(message=...) is printed, not returned")


class Stops(ui.CcwhoUi):
    """A scan's rows that the screen cannot show: an error on the UI thread,
    from the collect worker - as Textual reports it, a WorkerFailed."""
    def show(self, fleet):
        raise ValueError("a row of a shape nobody has seen")


class Quits(ui.CcwhoUi):
    def on_mount(self):
        super().on_mount()
        self.exit()


class Restarts(ui.CcwhoUi):
    def on_mount(self):
        super().on_mount()
        self.exit(result="restart")


class TestAListThatStopsOnAnErrorSaysSo(unittest.TestCase):
    """2026-10-22: the list stopped on an error in the hotkey window, and the
    window closed with Textual's traceback on screen for a moment. main()
    answered 0 for it, which `ccwho hotkey` takes for q: it held nothing
    open. A crash is now a non-zero exit, and its traceback is kept in
    crash.log beside ccwho's other files. Run for real, headless: the code
    and the error are what Textual itself makes of a crash."""

    def setUp(self):
        import os
        import shutil
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="ccwho-test-crash-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        env = mock.patch.dict(os.environ, {"CCWHO_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.log = os.path.join(self.dir, "crash.log")

    def run_main(self, app):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = ui.main(app=app, headless=True)
        return rc, err.getvalue()

    def logged(self):
        with open(self.log, encoding="utf-8") as fh:
            return fh.read()

    def test_an_error_in_a_scan_is_a_non_zero_exit_and_is_kept(self):
        rc, said = self.run_main(Stops(adapter=FakeAdapter(), collector=FakeCollector()))
        self.assertEqual(rc, 1, "0 is q: the hotkey window closes with the error unread")
        text = self.logged()
        self.assertIn("ValueError: a row of a shape nobody has seen", text)
        # the error's own traceback, not the WorkerFailed Textual wraps it in
        # and never raises: that one has no frames
        self.assertRegex(text, r'File ".*test_ui\.py", line \d+, in show')
        self.assertIn(self.log, said, "the window says where the error is kept")
        import os
        import stat
        self.assertEqual(stat.S_IMODE(os.stat(self.log).st_mode), 0o600,
                         "a traceback can quote what a session said")

    def test_q_is_still_0_and_keeps_nothing(self):      # control
        import os
        rc, said = self.run_main(Quits(adapter=FakeAdapter(), collector=FakeCollector()))
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(said, "")

    def test_r_is_still_the_code_the_runner_re_execs_on(self):      # control
        import os
        rc, _ = self.run_main(Restarts(adapter=FakeAdapter(), collector=FakeCollector()))
        self.assertEqual(rc, 42)
        self.assertFalse(os.path.exists(self.log))

    def test_an_error_out_of_run_itself_is_kept_and_raised(self):
        class NoTerminal:
            def run(self, headless=False):
                raise OSError(6, "Device not configured")
        with self.assertRaises(OSError):        # Python prints it, and exits 1
            self.run_main(NoTerminal())
        self.assertIn("OSError: [Errno 6] Device not configured", self.logged())

    def test_a_log_that_cannot_be_written_never_hides_the_crash(self):
        import os
        blocked = os.path.join(self.dir, "a-file")
        open(blocked, "w").close()
        with mock.patch.dict(os.environ, {"CCWHO_DIR": blocked}):
            rc, said = self.run_main(Stops(adapter=FakeAdapter(), collector=FakeCollector()))
        self.assertEqual(rc, 1)
        self.assertNotIn("crash.log", said, "no file to point at")

    def test_half_an_emoji_in_the_error_is_still_kept(self):
        # a lone surrogate - a transcript's JSON can hold one, and the error
        # that stops the list can quote it: strict UTF-8 cannot write it
        error = ValueError("no row for cut emoji \ud83d")
        self.assertEqual(ui.note_crash(error, 1), self.log)
        self.assertIn("ValueError: no row for cut emoji \\ud83d\n", self.logged())

    def test_the_log_keeps_only_the_newest(self):
        for i in range(ui.CRASH_KEEP + 3):
            ui.note_crash(ValueError(f"crash {i}"), code=1)
        text = self.logged()
        self.assertEqual(len([ln for ln in text.splitlines() if ln.startswith("=== ")]),
                         ui.CRASH_KEEP)
        self.assertIn(f"ValueError: crash {ui.CRASH_KEEP + 2}\n", text)
        self.assertNotIn("ValueError: crash 2\n", text)
        self.assertIn("ValueError: crash 3\n", text)


class TestOneCollectionAtATime(UiTest):
    async def test_an_older_snapshot_cannot_overwrite_a_newer_one(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            newer = ui.Fleet([BUSY], True, "12:00:10")
            newer.seq = 9                      # what the worker stamps on it
            older = ui.Fleet([LIVE, BUSY], True, "12:00:00")
            older.seq = 8
            app.show(newer)
            app.show(older)                    # a slow worker finishing late
            await pilot.pause()
            self.assertEqual(len(app.fleet.rows), 1,
                             "a stale collection must not repaint over a fresh one")


class TestSelectionIsNotJustFocus(UiTest):
    async def test_enter_still_targets_the_session_when_the_list_is_hidden(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(100, 40)) as pilot:   # narrow: detail covers it
            await pilot.pause()
            chosen = app.selected_id()
            await pilot.press("right")
            await pilot.pause()
            app.show(app.fleet)                # a refresh while the list is hidden
            await pilot.pause()
            # the full-window detail has the keys (Enter copies there): back to
            # the list, and Enter goes to the session you chose
            await pilot.press("left")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [chosen])

    async def test_back_from_a_narrow_detail_restores_the_selection(self):
        app = self.app()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            chosen = app.selected_id()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("left")
            await pilot.pause()
            self.assertEqual(app.selected_id(), chosen)


class TestTheBriefFollowsTheSelection(UiTest):
    async def test_moving_the_cursor_repaints_the_open_brief(self):
        # the pane showing session A while Enter would go to session B is worse
        # than no pane: you act on what you are reading
        briefs = {LIVE["sessionId"]: dict(FakeCollector().brief_value,
                                          title="Issue 204"),
                  BUSY["sessionId"]: dict(FakeCollector().brief_value,
                                          title="Release queue")}

        class PerSession(FakeCollector):
            def brief(self, row):
                return briefs[row["sessionId"]]

        app = self.app(collector=PerSession())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIn("Issue 204", str(app.query_one("#brief").content))
            await pilot.press("j")
            await pilot.pause()
            self.assertIn("Release queue", str(app.query_one("#brief").content),
                          "the brief has to follow the cursor")


class TestSelectionSurvivesARefresh(UiTest):
    async def test_the_same_session_stays_selected_when_the_list_re_sorts(self):
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("j")               # move to the second row
            await pilot.pause()
            chosen = app.selected_id()
            collector.fleet_value = ui.Fleet([BUSY, LIVE], True, "12:00:05")
            app.show(collector.fleet_value)      # the refresh re-sorts under you
            await pilot.pause()
            self.assertEqual(app.selected_id(), chosen,
                             "Enter must go where you were looking")


class TestResize(UiTest):
    async def test_crossing_the_width_moves_the_brief_in_or_out(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertFalse(app.query_one("#detail").has_class("full"))
            await pilot.resize_terminal(100, 40)
            await pilot.pause(0.3)
            self.assertTrue(app.query_one("#detail").has_class("full"),
                            "a narrow window cannot hold both")
            await pilot.resize_terminal(160, 40)
            await pilot.pause(0.3)
            self.assertFalse(app.query_one("#detail").has_class("full"))
            self.assertTrue(app.query_one("#list").display)

    async def test_rows_are_re_measured_for_the_new_width(self):
        long_recap = row("eeee5555-0000-4000-8000-000000000005", "asks",
                         recap="a recap long enough that it cannot fit twice over: "
                               + "and then some more of it " * 6,
                         recap_age="2d", turns_since_recap=4)
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([long_recap], True, "12:00:00")))
        async with app.run_test(size=(170, 40)) as pilot:
            await pilot.pause()
            wide = str(app.rows_on_screen()[0].content)
            await pilot.resize_terminal(70, 40)
            await pilot.pause(0.3)          # the width poll runs on a 0.2s timer
            narrow = str(app.rows_on_screen()[0].content)
            self.assertNotEqual(wide, narrow, "text cut for 170 columns at 70")
            for line in narrow.splitlines():
                self.assertLessEqual(len(line), 70)


class TestSearchKeys(UiTest):
    async def test_escape_closes_an_empty_search_box(self):
        # otherwise the box keeps focus and swallows j, k, q as text
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one("#search").display)
            self.assertTrue(isinstance(app.focused, ui.Row))


class TestTheSearchBoxStandsOut(UiTest):
    """Asked for: a search box that stands out, as it was easy to forget that a
    search was on. Drawn like any input, the box
    was a grey frame at the bottom - blue while you typed - and after Enter,
    with the keys back on the list, nothing down there said the list was cut.
    Open, it is framed in the accent, the colour of NEEDS YOU and of the
    selected row's bar: not the kill box's red, which on an input reads as an
    error."""

    def assert_lit(self, app):
        """What the screen draws, not what the stylesheet says: a frame of
        spaces, one a tint dims, or one an amber widget covers has the accent in
        the box's styles too."""
        from textual.color import Color
        from textual.geometry import Region
        box = app.query_one("#search")
        # the theme says #ffa62b; Textual's $accent is #fea62b
        accent = Color.parse(app.get_css_variables()["accent"]).rgb
        r = box.region
        lines = box.render_lines(Region(0, 0, r.width, r.height))
        for side, (x, y) in {"corner": (0, 0), "top": (r.width // 2, 0),
                             "bottom": (r.width // 2, r.height - 1),
                             "left": (0, r.height // 2),
                             "right": (r.width - 1, r.height // 2)}.items():
            self.assertIs(app.screen.get_widget_at(r.x + x, r.y + y)[0], box,
                          f"the {side} frame is covered")
            # by cell, not by character: a wide character takes two
            self.assertNotIn(lines[y].crop(x, x + 1).text, " ", f"no {side} frame is drawn")
            drawn = app.screen.get_style_at(r.x + x, r.y + y).color
            self.assertEqual(tuple(drawn.triplet), accent, f"the {side} frame is not lit")

    async def search(self, pilot, text):
        await pilot.press("slash")
        for ch in text:
            await pilot.press(ch)
        await pilot.pause()

    async def test_the_box_you_type_in_is_lit(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await self.search(pilot, "release")
            self.assertIs(app.focused, app.query_one("#search"))
            self.assert_lit(app)

    async def test_it_stays_lit_when_enter_gives_the_keys_to_the_list(self):
        # where it was missed: the list is cut, and the keys are on a row
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await self.search(pilot, "release")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.focused, ui.Row)
            self.assertNotIn("Issue 204", self.screen_text(app), "the list is cut")
            self.assert_lit(app)


class TestTheEngineIsHotReloaded(unittest.TestCase):
    """This window stays open for days. A fix on disk it cannot see is a fix that
    did not happen - so every collection re-reads the engine first."""

    def test_collecting_re_reads_the_engine(self):
        collector = ui.Collector()
        calls = []
        real_reload, real_collect = collector.reload, ui.engine.collect
        collector.reload = lambda: calls.append("reload")
        ui.engine.collect = lambda cache=None, status=None: ([], 0)
        try:
            collector.fleet()
        finally:
            collector.reload = real_reload
            ui.engine.collect = real_collect
        self.assertEqual(calls, ["reload"])

    def test_a_broken_edit_keeps_the_working_rules_and_says_so(self):
        collector = ui.Collector()
        path = ui.engine.brief.__file__
        original = open(path).read()
        real_collect = ui.engine.collect
        ui.engine.collect = lambda cache=None, status=None: ([], 0)
        try:
            with open(path, "w") as fh:
                fh.write(original + "\nthis is not python(")
            fleet = collector.fleet()
            self.assertIn("reload failed", fleet.error)
            self.assertTrue(ui.engine.brief.is_substantive("fix the gate"),
                            "the rules that worked a moment ago still work")
        finally:
            with open(path, "w") as fh:
                fh.write(original)
            ui.engine.collect = real_collect
            collector.reload()


class TestRefreshRate(unittest.TestCase):
    """One cadence. The cheap check between scans is what makes the list quick;
    the scan is the floor under it, for what a file stat cannot see."""

    def test_a_scan_waits_its_turn(self):
        c = ui.Collector()
        self.assertTrue(c.due(now=1000.0))
        self.assertFalse(c.due(now=1000.0 + 1))
        self.assertTrue(c.due(now=1000.0 + ui.REFRESH_EVERY + 0.1))

    def test_the_same_whether_or_not_the_window_is_in_front(self):
        # one cadence: the check between scans is what makes it quick, and it
        # runs whatever the terminal thinks about focus
        c = ui.Collector()
        self.assertTrue(c.due(now=1000.0))
        self.assertEqual(c.due(True, now=1000.0 + ui.REFRESH_EVERY + 0.1),
                         True)


class TestASessionOnAnotherAccount(UiTest):
    """The row says it in amber, and the detail's `keep` is a click that does it."""

    def setUp(self):
        self.row = dict(LIVE, account_was="work", account_now="home")
        self.collector = FakeCollector(ui.Fleet([self.row, BUSY], True, "12:00:00"))
        self.kept, self.answer = [], ""
        self.collector.keep_account = lambda row: self.kept.append(row["sessionId"]) or self.answer

    def part(self, app, field):
        box = app.query_one("#brief")
        return next((p for p, f in box.fields.items() if f == field), None)

    async def open_detail(self, app, pilot):
        await self.settled(pilot)
        app.action_detail()
        await self.settled(pilot)

    async def test_the_mark_is_amber(self):
        app = self.app(self.collector)
        async with app.run_test(size=(160, 40)) as pilot:
            await self.settled(pilot)
            row = app.query(ui.Row).first()
            spans = [(row._as_text(row.width).plain[s.start:s.end], str(s.style))
                     for s in row._as_text(row.width).spans]
            self.assertIn((" · home, was work", ui.ROLE_STYLE["cache_warn"]), spans)

    async def test_enter_on_keep_keeps_it(self):
        adapter = FakeAdapter()
        copied = []
        adapter.copy = lambda text: copied.append(text) or ""
        app = self.app(self.collector, adapter)
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_detail(app, pilot)
            box = app.query_one("#brief")
            box.focus()
            box.lit = self.part(app, "fix")
            box.action_copy()
            await self.settled(pilot)
            self.assertEqual((len(copied), self.kept), (1, []))             # control: a copy
            box.lit = self.part(app, "keep")
            box.action_copy()
            await self.settled(pilot)
            self.assertEqual(self.kept, [LIVE["sessionId"]])
            self.assertEqual(len(copied), 1)
            self.assertNotIn("was work", self.screen_text(app))

    async def test_a_click_on_keep_keeps_it(self):
        app = self.app(self.collector)
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_detail(app, pilot)
            lines = [str(line) for line in app.query_one("#brief").content.split()]
            box = app.query_one("#brief")
            for y in range(box.size.height):
                text = "".join(s.text for s in box.render_line(y))
                if "keep home" in text:
                    await pilot.click("#brief", offset=(text.index("keep home") + 2, y))
                    break
            else:
                self.fail("no keep on screen: " + " ".join(lines))
            await self.settled(pilot)
            self.assertEqual(self.kept, [LIVE["sessionId"]])

    async def test_keep_all(self):
        busy = dict(BUSY, account_was="work", account_now="home")
        still = dict(BUSY, sessionId=BUSY["sessionId"][:-1] + "9", title="Not moved")
        self.collector = FakeCollector(ui.Fleet([self.row, busy, still], True, "12:00:00"))
        self.collector.keep_account = lambda row: self.fail("one at a time")
        for why, left in (({}, 0), ({BUSY["sessionId"]: "could not read it"}, 1)):
            asked = []
            self.collector.keep_accounts = lambda rows: asked.append([r["sessionId"] for r in rows]) or why
            app = self.app(self.collector)
            async with app.run_test(size=(160, 40)) as pilot:
                await self.open_detail(app, pilot)
                self.assertIn("keep all 2", self.screen_text(app))
                box = app.query_one("#brief")
                box.focus()
                box.lit = self.part(app, "keepall")
                box.action_copy()
                await self.settled(pilot)
                self.assertEqual(asked, [[LIVE["sessionId"], BUSY["sessionId"]]])
                shown = self.screen_text(app)
                self.assertEqual(sum(bool(r.get("account_was")) for r in app.fleet.rows), left)
                self.assertIn("could not read it" if why else "2 sessions stay", shown)
                self.assertNotIn("keep all", shown)
            self.collector.fleet_value = ui.Fleet([dict(LIVE, account_was="work", account_now="home"),
                                                    dict(BUSY, account_was="work", account_now="home"), still], True, "12:00:00")

    async def test_one_mark_has_no_keep_all(self):                      # control
        app = self.app(self.collector)
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_detail(app, pilot)
            self.assertIsNone(self.part(app, "keepall"))

    async def test_one_that_could_not_be_saved_stays(self):
        self.answer = "could not save: no space"
        app = self.app(self.collector)
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_detail(app, pilot)
            app.action_keep_account(LIVE["sessionId"])
            await self.settled(pilot)
            self.assertIn("no space", self.screen_text(app))
            self.assertIn("was work", self.screen_text(app))


if __name__ == "__main__":
    unittest.main()


class TestComingBackFromTheDetailKeepsTheSearch(UiTest):
    """Reported from real use: search, open the detail, press left - and the
    search was gone, so you were back at the whole fleet instead of the three
    rows you had narrowed it to."""

    async def test_left_closes_the_detail_and_leaves_the_search_alone(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            app.query_one("#search").value = "queue"
            await pilot.pause()
            await pilot.press("enter")               # out of the box, into the list
            await pilot.pause()
            await pilot.press("right")               # the brief
            await pilot.pause()
            self.assertTrue(app.detail_open)
            await pilot.press("left")
            await pilot.pause()
            self.assertFalse(app.detail_open, "left closes the detail first")
            self.assertEqual(app.filter_text, "queue", "and the search survives it")

    async def test_a_second_left_then_clears_the_search(self):        # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            app.query_one("#search").value = "queue"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("left")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(app.filter_text, "")


class TestTheScreenDoesNotFlash(UiTest):
    """Every collection tore the list down and built it again - three times a
    second's worth of flicker on a window that sits open all day. A refresh that
    changes nothing must change nothing on screen."""

    async def test_an_unchanged_fleet_does_not_rebuild_the_list(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            before = list(app.query(ui.Row))
            app.collect()
            await pilot.pause()
            await pilot.pause()
            after = list(app.query(ui.Row))
            self.assertEqual([id(w) for w in before], [id(w) for w in after],
                             "the same rows, not new widgets in their place")

    async def test_a_changed_recap_is_written_into_the_row_that_is_there(self):
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = list(app.query(ui.Row))
            changed = dict(LIVE, recap="now it says something else")
            collector.fleet_value = ui.Fleet([changed, BUSY], True, "12:01:00")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            self.assertIn("something else", self.screen_text(app))
            self.assertEqual([id(w) for w in before],
                             [id(w) for w in app.query(ui.Row)])

    async def test_a_session_that_appears_does_rebuild(self):          # control
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = len(list(app.query(ui.Row)))
            collector.fleet_value = ui.Fleet(
                [LIVE, BUSY, row("cccc3333-0000-4000-8000-000000000003")],
                True, "12:01:00")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(len(list(app.query(ui.Row))), before + 1)


class TestYouCanSeeWhichRowYouAreOn(UiTest):
    async def test_the_selected_row_is_marked_in_the_text_not_only_by_colour(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            rows = list(app.query(ui.Row))
            self.assertTrue(rows)
            picked = [w for w in rows if w.has_class("selected")]
            self.assertEqual(len(picked), 1, "exactly one row is the selected one")
            self.assertIs(picked[0], app.focused)

    async def test_moving_moves_the_mark(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            first = [w for w in app.query(ui.Row) if w.has_class("selected")][0]
            await pilot.press("down")
            await pilot.pause()
            second = [w for w in app.query(ui.Row) if w.has_class("selected")][0]
            self.assertIsNot(first, second)
            self.assertFalse(first.has_class("selected"))


class TestColourCarriesOneMeaning(UiTest):
    async def test_a_row_is_drawn_from_the_parts_the_engine_named(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            widget = list(app.query(ui.Row))[0]
            styles = {style for _, style in widget.spans()}
            self.assertIn("recap", styles, "the recap is drawn as the recap")
            self.assertIn("mark", styles)

    async def test_the_state_is_in_the_mark_and_not_over_the_whole_row(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            for widget in app.query(ui.Row):
                painted = [role for _, role in widget.spans()
                           if role in ("mark",)]
                self.assertEqual(len(painted), 1, widget.row.get("sessionId"))

    def test_every_role_the_engine_names_has_a_style(self):
        import ccwho_engine as engine
        for role in engine.UI_ROLES:
            self.assertIn(role, ui.ROLE_STYLE, role)
        for name in set(engine.UI_STATE_STYLE.values()):
            self.assertIn(name, ui.STATE_STYLE, name)

    def headings(self, app):
        return {str(w.content): w.styles.color for w in app.query(".heading")}

    def assert_warm(self, colour, heading):
        self.assertGreater(colour.r, colour.g, f"{heading} is not amber: {colour}")

    def assert_green(self, colour, heading):
        self.assertGreater(colour.g, max(colour.r, colour.b),
                           f"{heading} is not green: {colour}")

    async def test_only_a_group_that_needs_you_has_its_colour(self):
        # reported: STOPPED in the colour of NEEDS YOU read, at a glance, as a
        # question waiting. What needs you keeps the colour; the rest are green.
        states = ("asks", "stuck", "stopped", "busy", "program")
        rows = [row(f"{i}{i}{i}{i}0000-0000-4000-8000-00000000000{i}", s)
                for i, s in enumerate(states, 1)]
        app = self.app(collector=FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00")))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            seen = self.headings(app)
            self.assertEqual(set(seen), {"NEEDS YOU", "STUCK", "STOPPED", "BUSY",
                                         "PROGRAMS"})
            for heading in ("NEEDS YOU", "STUCK"):
                self.assert_warm(seen[heading], heading)
            for heading in ("STOPPED", "BUSY", "PROGRAMS"):
                self.assert_green(seen[heading], heading)

    async def refresh(self, app, pilot, collector, rows):
        collector.fleet_value = ui.Fleet(rows, True, "12:01:00")
        app.collect()
        await pilot.pause()
        await pilot.pause()

    def row_ids(self, app):
        """The row widgets, in any order: moved rows are the same widgets."""
        return {id(w) for w in app.query(ui.Row)}

    async def test_a_group_that_appears_on_a_refresh_has_its_colour_too(self):
        # a session that changes group moves rows that are there and makes only
        # the new heading: that path builds a heading of its own
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = self.row_ids(app)
            await self.refresh(app, pilot, collector,
                               [LIVE, dict(BUSY, attention="stopped")])
            self.assertEqual(before, self.row_ids(app),
                             "the rows moved, not rebuilt: this is the other path")
            seen = self.headings(app)
            self.assertEqual(set(seen), {"NEEDS YOU", "STOPPED"})
            self.assert_warm(seen["NEEDS YOU"], "NEEDS YOU")
            self.assert_green(seen["STOPPED"], "STOPPED")

    async def test_needs_you_that_appears_on_a_refresh_has_its_colour(self):
        # the common case on that path: a stopped session asks you something
        collector = FakeCollector(fleet=ui.Fleet(
            [dict(LIVE, attention="stopped"), BUSY], True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = self.row_ids(app)
            await self.refresh(app, pilot, collector, [LIVE, BUSY])
            self.assertEqual(before, self.row_ids(app),
                             "the rows moved, not rebuilt: this is the other path")
            self.assert_warm(self.headings(app)["NEEDS YOU"], "NEEDS YOU")

    async def test_the_screen_draws_what_the_engine_decided(self):
        # not a list of its own of which headings need you
        real = ui.engine.ui_groups

        def inverted(rows):
            return [dict(g, needs_you=not g["needs_you"]) for g in real(rows)]
        with mock.patch.object(ui.engine, "ui_groups", inverted):
            app = self.app()
            async with app.run_test() as pilot:
                await pilot.pause()
                seen = self.headings(app)
                self.assert_green(seen["NEEDS YOU"], "NEEDS YOU")
                self.assert_warm(seen["BUSY"], "BUSY")

    async def test_an_older_engine_on_disk_leaves_the_headings_as_they_were(self):
        # the engine is read from disk again on each refresh, the screen only at
        # start: an older engine checked out under a running list must not
        # close it. Its headings are drawn as they were before: all amber.
        real = ui.engine.ui_groups

        def older(rows):
            return [{k: v for k, v in g.items() if k != "needs_you"}
                    for g in real(rows)]
        other = row("cccc3333-0000-4000-8000-000000000003", "program")
        collector = FakeCollector()
        with mock.patch.object(ui.engine, "ui_groups", older):
            app = self.app(collector=collector)
            async with app.run_test() as pilot:
                await pilot.pause()
                # a session arrives: a full build
                await self.refresh(app, pilot, collector, [LIVE, BUSY, other])
                self.assertNotIn("STOPPED", self.headings(app))
                before = self.row_ids(app)
                # one changes group: the rows move, and STOPPED is made there
                await self.refresh(app, pilot, collector,
                                   [LIVE, dict(BUSY, attention="stopped"), other])
                self.assertTrue(app.is_running)
                self.assertEqual(before, self.row_ids(app),
                                 "the rows moved: the other path was taken too")
                seen = self.headings(app)
                self.assertEqual(set(seen), {"NEEDS YOU", "STOPPED", "PROGRAMS"})
                for heading, colour in seen.items():
                    self.assert_warm(colour, heading)


class TestTheBriefIsNotAWallOfWhite(UiTest):
    """render_brief already marks its labels dim and its title bold. The screen
    was asking it for plain text and then drawing every word the same."""

    async def test_the_detail_is_drawn_with_the_structure_the_brief_has(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            content = app.query_one("#brief").content
            styles = {str(s.style) for s in getattr(content, "spans", [])}
            self.assertGreater(len(styles), 1,
                               "labels, values and the title cannot all look the same")
            self.assertNotIn("\x1b", str(content), "no escape codes as text")

    async def test_the_words_are_all_there(self):                     # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            shown = str(app.query_one("#brief").content)
            for word in ("Issue 204", "rebase and land", "claude --resume"):
                self.assertIn(word, shown)


class TestNothingPaintsIntoAScreenThatIsGone(UiTest):
    """The width poll runs on a timer. On the way out - q, or the hotkey window
    closing - the widgets go before the timer stops, and a paint then raises
    NoMatches out of a callback nobody is waiting on."""

    async def test_a_tick_after_the_widgets_are_gone_is_not_a_crash(self):
        for gone in ("#list", "#header", "#banner", "#detail"):
            app = self.app()
            async with app.run_test() as pilot:
                await pilot.pause()
                app.query_one(gone).remove()
                await pilot.pause()
                app.painted_width = 0      # force the poll to act
                app.painted_shape = None   # and the full rebuild path
                app.check_width()          # none of these may raise
                app.rebuild()
                app.paint_detail()
                app.mark_selected()
                app.restore_selection()


def many(n):
    return [row("%04d1111-0000-4000-8000-00000000%04d" % (i, i),
                "stopped" if i % 2 else "asks", title=f"session {i}",
                tab_title=f"session {i}") for i in range(n)]


class TestTheArrowsMoveTheSelectionNotTheScrollbar(UiTest):
    """With more sessions than the window can hold, the list container took the
    arrow keys for scrolling and the selection never moved. The keys belong to
    the row that has focus."""

    def long(self):
        return FakeCollector(fleet=ui.Fleet(many(40), True, "12:00:00"))

    async def test_down_moves_to_the_next_session(self):
        app = self.app(collector=self.long())
        async with app.run_test(size=(120, 12)) as pilot:
            await pilot.pause()
            first = app.selected
            await pilot.press("down")
            await pilot.pause()
            self.assertNotEqual(app.selected, first)
            self.assertEqual([w.row["sessionId"] for w in app.query(ui.Row)
                              if w.has_class("selected")], [app.selected])

    async def test_up_comes_back(self):
        app = self.app(collector=self.long())
        async with app.run_test(size=(120, 12)) as pilot:
            await pilot.pause()
            first = app.selected
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("up")
            await pilot.pause()
            self.assertEqual(app.selected, first)

    async def test_the_list_follows_the_selection_down_past_the_window(self):
        app = self.app(collector=self.long())
        async with app.run_test(size=(120, 12)) as pilot:
            await pilot.pause()
            for _ in range(12):
                await pilot.press("down")
            await pilot.pause()
            listing = app.query_one("#list")
            picked = [w for w in app.query(ui.Row) if w.has_class("selected")][0]
            self.assertGreater(listing.scroll_offset.y, 0,
                               "the list scrolled to keep up")
            self.assertIn(picked, listing.children,
                          "and the selected row is one of the rows on screen")

    async def test_a_short_list_still_moves(self):                    # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            first = app.selected
            await pilot.press("down")
            await pilot.pause()
            self.assertNotEqual(app.selected, first)


class TestOneClickGoesThere(UiTest):
    """Reported: picking a session with the mouse only highlighted it, and then
    you still had to reach for the keyboard."""

    async def test_clicking_a_row_selects_it_and_goes(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            rows = list(app.query(ui.Row))
            await pilot.click(rows[1])
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(app.selected, rows[1].row["sessionId"])
            self.assertEqual(adapter.asked, [rows[1].row["sessionId"]])


def many(n, start=0, attention="stopped"):
    """n sessions, each with a name that is on its line once."""
    return [row(f"{i:04x}{i:04x}-0000-4000-8000-{i:012x}", attention, name=f"sess-{i:04x}",
                title=f"Title {i:04x}", tab_title=f"✳ Title {i:04x} (claude)")
            for i in range(start, start + n)]


class TestARebuildIsOnePaint(UiTest):
    """Reported 2026-11-12: the list flashes - not all the time, but often.

    A session that starts or ends, and a search word that changes which rows
    match, build the list again. The old rows went at once and the new ones
    were drawn only when each had mounted, so the terminal got one frame of the
    header over an empty list. A batch_update around the mount did not stop
    it: the mount finishes after the batch ends.

    Each test records every frame the terminal gets, as text, and asks of
    each: are the rows there, and is the highlight on the row you were on?
    """

    def record(self, app):
        """Every frame sent to the terminal, as lines: what the compositor holds
        each time Textual paints. A held screen (batch_update) paints nothing,
        so it records nothing. Textual's own names: pinned by textual<9."""
        frames = []
        real = app._display

        def spy(screen, renderable):
            real(screen, renderable)
            if renderable is not None and not app._batch_count:
                frames.append([s.text for s in screen._compositor.render_strips()])
        app._display = spy
        return frames

    @staticmethod
    def rows_in(frame):
        """Session lines: "0006  sess-0006" - not the search box or the header
        that say the word too."""
        import re
        return sum(bool(re.search(r"([0-9a-f]{4})  sess-\1", line)) for line in frame)

    def assertNoFrameLosesTheList(self, frames, before, after, lit):
        self.assertTrue(frames, "the change reached the screen")
        least = min(before, after)
        for n, frame in enumerate(frames):
            text = "\n".join(line.rstrip() for line in frame)
            self.assertGreaterEqual(self.rows_in(frame), least,
                                    f"frame {n} of {len(frames)} lost rows:\n{text}")
            if lit is None:
                continue
            self.assertTrue(any(line.startswith("█") and lit in line for line in frame),
                            f"frame {n} of {len(frames)} lost the highlight on {lit}:\n{text}")

    @staticmethod
    def lit_in(frame, lit):
        return any(line.startswith("█") and lit in line for line in frame)

    async def changed(self, start, then, downs=6, search=None, scroll=None):
        """The list of `start`, the highlight `downs` rows down - and with
        `scroll`, the list scrolled to its end with the wheel; then a scan
        brings `then` - or, with `search`, that word is typed in. Returns the
        frames painted, the rows on screen before and after, and the name
        under the highlight."""
        collector = FakeCollector(fleet=ui.Fleet(start, True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            for _ in range(downs):
                await pilot.press("down")
            if search is not None:
                await pilot.press("slash")
            if scroll:
                app.query_one("#list").scroll_end(animate=False)
            await self.settled(pilot)
            lit = app.selected_row()["name"]
            before = self.rows_in([s.text for s in app.screen._compositor.render_strips()])
            frames = self.record(app)
            if search is not None:
                app.query_one("#search").value = search
            else:
                collector.fleet_value = ui.Fleet(then, True, "12:00:01")
                app.collect()
            await self.settled(pilot)
            await self.settled(pilot)
            after = self.rows_in(frames[-1]) if frames else 0
            return frames, before, after, lit

    async def test_a_session_that_starts_does_not_blank_the_list(self):
        rows = many(12)
        frames, before, after, lit = await self.changed(rows, rows + many(1, 100))
        self.assertEqual(after, before + 1, "the new session is on screen")
        self.assertNoFrameLosesTheList(frames, before, after, lit)

    async def test_a_session_that_ends_does_not_blank_the_list(self):
        rows = many(12)
        frames, before, after, lit = await self.changed(rows, rows[:2] + rows[3:])
        self.assertEqual(after, before - 1, "the ended session is gone")
        self.assertNoFrameLosesTheList(frames, before, after, lit)

    async def test_a_scrolled_list_does_not_blank_either(self):
        rows = many(40)
        frames, before, after, lit = await self.changed(rows, rows + many(1, 100),
                                                        downs=30)
        self.assertNoFrameLosesTheList(frames, before, after, lit)

    async def test_a_search_word_does_not_blank_the_list(self):
        rows = many(12)
        frames, before, after, _ = await self.changed(rows, None, downs=0,
                                                      search="sess-0000")
        self.assertEqual(after, 1, "the search narrowed the list")
        # while you type, the keys are in the box and no row is lit
        self.assertNoFrameLosesTheList(frames, before, after, lit=None)

    async def test_a_slow_mount_is_waited_for(self):
        """On a busy machine the rows mount late: the screen waits for them,
        not for a fixed moment that is long enough on a quiet one."""
        class SlowRow(ui.Row):
            async def on_mount(self):
                await asyncio.sleep(0.15)
        rows = many(12)
        with mock.patch.object(ui, "Row", SlowRow):
            frames, before, after, lit = await self.changed(rows, rows + many(1, 100))
        self.assertEqual(after, before + 1, "the new session is on screen")
        self.assertNoFrameLosesTheList(frames, before, after, lit)

    async def test_a_mount_that_takes_too_long_does_not_stop_the_screen(self):
        """The hold has a cap: a mount stuck for 2 s costs the empty frame,
        not a list that paints nothing for 2 s."""
        class StuckRow(ui.Row):
            async def on_mount(self):
                await asyncio.sleep(2.0)
        rows = many(3)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        with mock.patch.object(ui, "Row", StuckRow):
            app = self.app(collector=collector)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(2.5)              # the first rows, mounted
                collector.fleet_value = ui.Fleet(rows + many(1, 100), True, "12:00:01")
                start = asyncio.get_running_loop().time()
                app.collect()
                held = False
                while asyncio.get_running_loop().time() - start < 1.5:
                    # not pilot.pause: it waits for the app to be idle, and
                    # the stuck mount keeps it busy
                    await asyncio.sleep(0.02)
                    held = held or app._batch_count > 0
                    if held and not app._batch_count:
                        break
                took = asyncio.get_running_loop().time() - start
                self.assertTrue(held, "the rebuild held the screen")
                self.assertEqual(app._batch_count, 0, f"still held after {took:.2f} s")
                self.assertLess(took, ui.MOUNT_PATIENCE + 0.5)

    # The highlight near the bottom of a list longer than the window, and
    # sessions that come in above it (review 1, 2026-11-12): the row you are
    # on went below the window and stayed there - Enter then went to a row
    # you could not see. A start is a rebuild; a session that already ran and
    # now needs you is a move (reordered): the same, by another path.

    async def test_sessions_that_start_above_the_highlight_keep_it_in_view(self):
        rows = many(40)
        frames, before, after, lit = await self.changed(
            rows, many(4, 100, "asks") + rows, downs=24)
        self.assertTrue(frames)
        self.assertGreaterEqual(min(self.rows_in(f) for f in frames), min(before, after))
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def test_sessions_that_move_above_the_highlight_keep_it_in_view(self):
        rows = many(40)
        moved = [dict(r, attention="asks") for r in rows[30:36]]
        frames, before, after, lit = await self.changed(
            rows, moved + rows[:30] + rows[36:], downs=24)
        self.assertTrue(frames)
        self.assertGreaterEqual(min(self.rows_in(f) for f in frames), min(before, after))
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def test_a_list_you_scrolled_away_stays_where_you_put_it(self):  # control
        """The highlight on the first row, the list scrolled to its end with
        the wheel: a scan does not take the view back to the highlight."""
        rows = many(40)
        frames, before, after, lit = await self.changed(
            rows, many(4, 100, "asks") + rows, downs=0, scroll=True)
        self.assertTrue(frames)
        self.assertGreaterEqual(min(self.rows_in(f) for f in frames), min(before, after))
        self.assertFalse(any(self.lit_in(f, lit) for f in frames),
                         "the view stayed away from the highlight")

    async def two_scans(self, gap, wheel_home=False):
        """The highlight 24 rows down a list of 40, in view near the bottom;
        a scan brings 4 sessions above it and another one a 5th, `gap` s
        later - while the first one's rows still mount (0.1 s each). With
        `wheel_home`, the list is first scrolled to its top with the wheel,
        so the highlight is below the window."""
        class SlowRow(ui.Row):
            async def on_mount(self):
                await asyncio.sleep(0.1)
        rows = many(40)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        with mock.patch.object(ui, "Row", SlowRow):
            app = self.app(collector=collector)
            async with app.run_test(size=(100, 30)) as pilot:
                await self.settled(pilot)
                for _ in range(24):
                    await pilot.press("down")
                await self.settled(pilot)
                listing = app.query_one("#list")
                if wheel_home:
                    listing.scroll_home(animate=False)
                    await self.settled(pilot)
                lit, y0 = app.selected_row()["name"], listing.scroll_y
                frames = self.record(app)
                app.fleet = ui.Fleet(many(4, 100, "asks") + rows, True, "12:00:01")
                app.rebuild()
                await asyncio.sleep(gap)
                app.fleet = ui.Fleet(many(5, 100, "asks") + rows, True, "12:00:02")
                app.rebuild()
                await self.settled(pilot)
                await self.settled(pilot)
                return frames, lit, y0, listing.scroll_y

    async def test_two_scans_close_together_keep_the_highlight_in_view(self):
        """Review 2: the second scan's rows came while the first one's screen
        was held, so the scroll back ran before there was a layout to scroll
        by - and the second scan read "not in view" off rows not yet placed."""
        frames, lit, _, _ = await self.two_scans(0.03)
        self.assertTrue(frames)
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def test_two_scans_close_together_leave_a_list_you_scrolled_away(self):  # control
        frames, lit, y0, y1 = await self.two_scans(0.03, wheel_home=True)
        self.assertTrue(frames)
        self.assertFalse(any(self.lit_in(f, lit) for f in frames))
        self.assertEqual(y0, y1, "the list stayed where the wheel put it")

    async def scan_above(self, hook):
        """The highlight 24 rows down a list of 40, in view near the bottom; a
        scan brings 4 sessions above it. `hook(app, rows)` is called first."""
        rows = many(40)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            for _ in range(24):
                await pilot.press("down")
            await self.settled(pilot)
            lit = app.selected_row()["name"]
            hook(app, rows)
            frames = self.record(app)
            app.fleet = ui.Fleet(many(4, 100, "asks") + rows, True, "12:00:01")
            app.rebuild()
            await self.settled(pilot)
            await self.settled(pilot)
            return frames, lit

    async def test_a_scan_right_after_the_scroll_back_is_kept_too(self):
        """A scan between the scroll back and the paint that lays it out: the
        screen still has the row where it was pushed to, out of view."""
        def hook(app, rows):
            real, done = app.keep_in_view, []

            def keep_then_scan():
                asked = app.keep_asked and app.list_settled()
                real()
                if asked and not done:
                    done.append(1)
                    app.fleet = ui.Fleet(many(5, 100, "asks") + rows, True, "12:00:02")
                    app.rebuild()
            app.keep_in_view = keep_then_scan
        frames, lit = await self.scan_above(hook)
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def test_the_scroll_back_waits_for_the_row_to_have_a_place(self):
        """The two tests around this one failed now and then on a busy Mac: the
        row was mounted and not laid out yet, the scroll to it went nowhere,
        and it was spent (2026-12-29). Textual runs a call for after a refresh
        at once when there is nothing to paint: here it always does."""
        placed = []

        def hook(app, rows):
            real, settled = app.built, app.list_settled

            def at_once(callback, *args):
                def run():                  # the moment no hold is on
                    asyncio.get_running_loop().call_soon(run) if app._batch_count else callback(*args)
                run()

            def built_and_nothing_to_paint(keep):
                app.call_after_refresh = at_once
                try:
                    real(keep)
                finally:
                    del app.call_after_refresh

            def look():
                widget = app.highlighted_widget()
                placed.append(bool(widget and widget.is_mounted and not app._batch_count
                                   and not widget.virtual_region.size))
                return settled()
            app.built, app.list_settled = built_and_nothing_to_paint, look
        frames, lit = await self.scan_above(hook)
        self.assertIn(True, placed, "it was never asked too early: this test shows nothing")
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def test_a_list_that_is_not_shown_is_not_waited_for(self):
        # the detail alone in a narrow window: no row has a place until it closes
        app = self.app(collector=FakeCollector(fleet=ui.Fleet(many(4), True, "12:00:00")))
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            app.query_one("#list").display = False
            await self.settled(pilot)
            self.assertFalse(app.highlighted_widget().virtual_region.size)
            app.keep_asked = 1
            app.keep_in_view()
            await self.settled(pilot)
            self.assertEqual((app.keep_asked, app.keep_waiting), (0, False))

    async def test_a_hold_still_on_after_the_build_does_not_lose_the_scroll_back(self):
        """Textual holds the screen for its own reasons too: the scroll back
        waits for that hold to end, and for the layout after it."""
        def hook(app, rows):
            real = app.built

            def built_then_hold(keep):
                real(keep)
                hold = app.batch_update()
                hold.__enter__()
                app.set_timer(0.05, lambda: hold.__exit__(None, None, None))
            app.built = built_then_hold
        frames, lit = await self.scan_above(hook)
        self.assertTrue(self.lit_in(frames[-1], lit), "\n".join(frames[-1]))

    async def box_scan(self, then, wheel_home=False):
        """The highlight 24 rows down a list of 40; `z` opens the park box; a
        scan brings `then(rows)`; Esc closes the box. With `wheel_home`, the
        list was scrolled to its top first, the highlight below the window.
        Returns the frames, the lit name, the list's scroll_y before and
        after, and whether the row is in view at the end."""
        rows = many(40)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            for _ in range(24):
                await pilot.press("down")
            await self.settled(pilot)
            listing = app.query_one("#list")
            if wheel_home:
                listing.scroll_home(animate=False)
                await self.settled(pilot)
            lit, y0 = app.selected_row()["name"], listing.scroll_y
            app.action_park()
            await self.settled(pilot)
            self.assertIsInstance(app.screen, ui.ParkBox)
            collector.fleet_value = ui.Fleet(then(rows), True, "12:00:01")
            app.collect()
            await self.settled(pilot)
            await pilot.press("escape")
            await self.settled(pilot)
            await self.settled(pilot)
            frames = self.record(app)
            app.refresh()
            await self.settled(pilot)
            return (frames, lit, y0, listing.scroll_y,
                    listing.can_view_entire(app.highlighted_widget()))

    async def test_a_box_open_during_a_move_keeps_the_highlight_in_view(self):
        """Review 3: with a box on top, the list's screen is not laid out, and
        the scroll back ran against the old places - and was spent."""
        frames, lit, _, _, seen = await self.box_scan(
            lambda rows: [dict(r, attention="asks") for r in rows[30:36]]
            + rows[:30] + rows[36:])
        self.assertTrue(seen, "the row is in view once the box is closed")
        self.assertTrue(frames and self.lit_in(frames[-1], lit))

    async def test_a_box_open_during_a_start_keeps_the_highlight_in_view(self):
        frames, lit, _, _, seen = await self.box_scan(
            lambda rows: many(4, 100, "asks") + rows)
        self.assertTrue(seen, "the row is in view once the box is closed")
        self.assertTrue(frames and self.lit_in(frames[-1], lit))

    async def test_a_box_open_during_a_scan_leaves_a_list_you_scrolled_away(self):  # control
        frames, lit, y0, y1, seen = await self.box_scan(
            lambda rows: many(4, 100, "asks") + rows, wheel_home=True)
        self.assertFalse(seen)
        self.assertEqual(y0, y1, "the list stayed where the wheel put it")

    async def test_scans_under_a_box_wait_with_one_retry_not_one_each(self):
        """Under a box the scroll back waits, retrying every KEEP_RETRY; each
        scan asks again. One chain of retries, not one more per scan - rows
        move about 9 times a minute, and a box can stay open for minutes."""
        rows = many(40)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            for _ in range(24):
                await pilot.press("down")
            await self.settled(pilot)
            app.action_park()
            await self.settled(pilot)
            calls, real = [], app.keep_in_view
            app.keep_in_view = lambda: (calls.append(1), real())[1]
            for n in range(5):
                order = rows[n + 1:] + rows[:n + 1]     # each scan moves rows
                app.fleet = ui.Fleet(order, True, f"12:00:0{n + 1}")
                app.rebuild()
                await asyncio.sleep(0.02)
            calls.clear()
            await asyncio.sleep(0.5)
            one_chain = 0.5 / ui.KEEP_RETRY
            self.assertTrue(calls, "the scroll back still waits under the box")
            self.assertLess(len(calls), 2 * one_chain, f"{len(calls)} tries in 0.5 s")

    async def test_a_mount_past_the_cap_still_brings_the_highlight_back(self):
        """Review 3: the hold ends at MOUNT_PATIENCE; the rows that mount
        later had no place when the scroll back ran, and it was spent."""
        class SlowRow(ui.Row):
            async def on_mount(self):
                await asyncio.sleep(ui.MOUNT_PATIENCE + 0.3)
        rows = many(40)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        with mock.patch.object(ui, "Row", SlowRow):
            app = self.app(collector=collector)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(ui.MOUNT_PATIENCE + 0.6)
                for _ in range(24):
                    await pilot.press("down")
                await self.settled(pilot)
                lit = app.selected_row()["name"]
                self.assertTrue(app.highlight_in_view())
                app.fleet = ui.Fleet(many(4, 100, "asks") + rows, True, "12:00:01")
                app.rebuild()
                await asyncio.sleep(ui.MOUNT_PATIENCE + 0.6)   # past the mount
                await self.settled(pilot)
                listing = app.query_one("#list")
                self.assertTrue(listing.can_view_entire(app.highlighted_widget()),
                                f"{lit} below the window")

    async def test_the_recorder_sees_an_empty_list(self):            # control
        """The frames are real: a list that IS empty for a frame fails the
        check that the tests above pass."""
        rows = many(12)
        collector = FakeCollector(fleet=ui.Fleet(rows, True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.settled(pilot)
            frames = self.record(app)
            listing = app.query_one("#list")
            gone = list(listing.children)
            await listing.remove_children()
            await self.settled(pilot)
            await listing.mount_all([ui.Row(r, 100) for r in rows])
            await self.settled(pilot)
            self.assertEqual(self.rows_in(frames[-1]), 12, "the rows came back")
            self.assertTrue(gone)
            with self.assertRaises(AssertionError):
                self.assertNoFrameLosesTheList(frames, 12, 12, "sess-0000")


class TestARowIsWrittenOnlyWhenItsWordsChange(UiTest):
    """A collection re-reads everything, so most row dicts differ every tick in
    fields the screen never shows - a process id, a byte offset, a timestamp.
    Comparing the dict meant every row was written three times a second."""

    async def counted(self, changed):
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            writes = []
            for widget in app.query(ui.Row):
                real = widget.refresh_text
                widget.refresh_text = lambda w, r=real, name=widget: (
                    writes.append(name) or r(w))
            collector.fleet_value = ui.Fleet([dict(LIVE, **changed), BUSY],
                                             True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            return writes

    async def test_a_field_nobody_sees_does_not_repaint_the_row(self):
        self.assertEqual(await self.counted({"pid": 99999, "work": 3}), [])

    async def test_a_new_recap_does_repaint_it(self):                 # control
        writes = await self.counted({"recap": "something new to read"})
        self.assertEqual(len(writes), 1)
class TestEnterActsOnTheRowYouAreLookingAt(UiTest):
    """Reported from real use: Enter on the first NEEDS YOU row went to a busy
    session further down instead.

    The selection fell back to the first row of the SNAPSHOT, and the snapshot
    is not in screen order - the screen groups by what each session needs. So
    "nothing chosen yet" meant "whatever the collector happened to list first".
    """

    def out_of_order(self):
        # BUSY first in the snapshot, NEEDS YOU first on screen.
        return FakeCollector(fleet=ui.Fleet([BUSY, LIVE], True, "12:00:00"))

    async def test_the_first_row_on_screen_is_the_one_that_is_selected(self):
        app = self.app(collector=self.out_of_order())
        async with app.run_test() as pilot:
            await pilot.pause()
            first_shown = list(app.query(ui.Row))[0]
            self.assertEqual(app.selected, first_shown.row["sessionId"])
            self.assertTrue(first_shown.has_class("selected"))

    async def test_enter_goes_where_the_highlight_is(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=self.out_of_order())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [LIVE["sessionId"]],
                             "the row under the highlight, not the snapshot's first")

    async def test_a_selection_the_search_hid_does_not_stay_the_target(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected = BUSY["sessionId"]
            await pilot.press("slash")
            await pilot.pause()
            app.query_one("#search").value = "Issue 204"      # hides BUSY
            await pilot.pause()
            await pilot.press("enter")     # leaves the box, lands in the list
            await pilot.pause()
            await pilot.press("enter")     # and now: go
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [LIVE["sessionId"]],
                             "Enter cannot act on a session that is not shown")

    async def test_a_hidden_session_is_never_what_enter_would_act_on(self):
        # Straight at the method: a rebuild repairs the selection a moment
        # later, which is enough to hide this from a test that goes through
        # keystrokes - and not enough to make it safe in between.
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected = BUSY["sessionId"]
            app.filter_text = "Issue 204"                 # hides BUSY
            self.assertEqual(app.selected_row()["sessionId"], LIVE["sessionId"])
            self.assertEqual([r["sessionId"] for r in app.visible_rows()],
                             [LIVE["sessionId"]])

    async def test_moving_still_chooses_deliberately(self):           # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=self.out_of_order())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [BUSY["sessionId"]])


class TestTheJumpSaysWhereItLanded(unittest.TestCase):
    """A jump that goes to the wrong window in silence is how "it went to the
    wrong session" becomes a mystery. The script checks what is in front after
    it selects, and says so when it is not what was asked for."""

    def script(self):
        """The CODE, with the comments stripped out.

        The first version of this read the whole file, and every order it
        checked was satisfied by the prose above the code - the comment
        explaining `select s` sits before the line that does it, so the test
        passed with the calls in either order. A mutant caught that.
        """
        import os
        with open(os.path.join(os.path.dirname(os.path.abspath(ui.__file__)),
                               "jump.applescript")) as fh:
            lines = [line.split("--")[0] for line in fh]
        return "\n".join(line for line in lines if line.strip())

    def test_the_comments_are_not_what_is_being_tested(self):         # control
        self.assertNotIn("select s", "-- only `select s` picks the pane"
                         .split("--")[0])

    def test_it_ends_on_the_pane(self):
        # Measured on a real fleet: eleven PANES in a single tab. Selecting the
        # tab alone leaves you looking at whichever pane was last active in it.
        body = self.script()
        self.assertLess(body.index("select t"), body.index("select s"))

    def test_it_never_holds_a_window_by_its_position(self):
        # `repeat with w in windows` yields "window 3 of ...", and the first
        # select reorders the windows - so that reference then means a
        # DIFFERENT window. Everything after the search goes by id.
        body = self.script()
        self.assertIn("set winId to id of w", body)
        self.assertIn("tell window id winId", body)
        self.assertNotIn("select w\n", body + "\n")
        self.assertNotIn("index of w to 1", body)

    def test_it_raises_the_window_it_chose(self):
        # Activating raises every window the app has, so the chosen one has to
        # be put at the front explicitly, or another window ends up on top.
        body = self.script()
        self.assertLess(body.index("select window id winId"),
                        body.index("activate"))
        self.assertIn("set index of window id winId to 1", body)

    def test_it_compares_what_is_in_front_with_what_was_asked_for(self):
        body = self.script()
        self.assertIn("current session of current tab of current window", body)
        self.assertIn("landed on", body)

    def test_a_session_it_cannot_find_is_not_reported_as_focused(self):  # control
        self.assertIn('return "not found: "', self.script())


class TestTheStatusSaysWhichSessionItWent(UiTest):
    """"focused /dev/ttys007" does not say whether it went to the one you
    picked. The name you chose it by is."""

    async def test_going_names_the_session_not_just_the_device(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("Issue 204", header,
                          "say which session, in the words you picked it by")


class TestAJumpThatCannotBeChecked(UiTest):
    """Rex takes the request, and does not say which of its windows is in front."""

    ASKED = (ui.engine.terms.WENT[1] + "/dev/ttys022 - not in front? Look in Rex's main window")

    async def after_enter(self, answer):
        app = self.app(adapter=FakeAdapter(answer=answer))
        looked = []
        real = app.looked_at
        app.looked_at = lambda row, ts: (looked.append(row.get("sessionId")), real(row, ts))
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return app.status, app.note, looked

    async def test_it_says_what_to_do_until_a_key(self):
        status, note, looked = await self.after_enter(self.ASKED)
        self.assertEqual(status, "")
        self.assertIn("not in front? Look in Rex's main window", note)
        self.assertIn("Issue 204", note, "in the words you picked it by")
        self.assertNotIn("ttys022", note)
        self.assertNotIn("went to", note)
        self.assertTrue(looked, "it is where you asked to go: the row is looked at")

    async def test_the_next_one_that_landed_takes_it_away(self):
        adapter = FakeAdapter(answer=self.ASKED)
        app = self.app(adapter=adapter)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.go_to(app.fleet.rows[0], app.jumps)
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertIn("not in front?", app.note)
            adapter.answer = "focused /dev/ttys022"
            app.go_to(app.fleet.rows[0], app.jumps)             # a click: no key clears it
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.note, "")
            self.assertIn("went to", app.status)

    async def test_another_warning_is_not_taken_away(self):                 # control
        app = self.app(adapter=FakeAdapter(answer="focused /dev/ttys022"))
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.note = "could not save"
            app.go_to(app.fleet.rows[0], app.jumps)
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.note, "could not save")

    async def test_one_that_landed_says_where_it_went(self):                # control
        status, note, looked = await self.after_enter("focused /dev/ttys022")
        self.assertIn("went to", status)
        self.assertEqual(note, "")
        self.assertTrue(looked)

    async def test_one_that_did_not_is_no_look(self):                       # control
        status, _note, looked = await self.after_enter("Rex did not answer in 5s")
        self.assertIn("did not answer", status)
        self.assertEqual(looked, [])


class StuckCollector(FakeCollector):
    """A first scan that does not come back until the test lets it go."""

    def __init__(self):
        super().__init__()
        self.go = threading.Event()

    def fleet(self):
        self.go.wait(10)        # the test lets it go; never past its 30 s kill
        return super().fleet()


class TestItSaysWhenTheListStopsUpdating(UiTest):
    """Whether the list still updates should be answerable by looking at it: a list
    that has stopped and a fleet where nothing happens look the same. The time
    of each scan in the header said so all day, for the one moment it mattered
    (a user asked what it was for). Fresh, the list shows no time;
    once no scan has landed for a minute and a half, the amber line says since
    when. Not sooner: a full scan is due every 20 s, but a tick can skip one
    (Collector.due) and a slow `claude agents` adds 30 s or more."""

    def app_at(self, now, collector=None, adapter=None):
        app = self.app(collector=collector, adapter=adapter)
        app.clock = lambda: now[0]
        return app

    def header(self, app):
        return str(app.query_one("#header").content)

    def banner(self, app):
        banner = app.query_one("#banner")
        return str(banner.content) if banner.display else ""

    async def started(self, pilot, app):
        """Past the first scan and the first paints: a clock moved before the
        scan lands dates the scan, and one moved before the width poll paints
        the list (0.2 s in) is painted by it, not by the one-second timer."""
        self.assertTrue(await self.until(pilot, lambda: app.fresh is not None, wait=10))
        await pilot.pause(0.5)

    async def ticked(self, pilot, app):
        """The one-second timer has looked at the list's age since now: a line
        found missing before it looked proves nothing."""
        looked, real = [], app.check_stale
        app.check_stale = lambda: (looked.append(1), real())
        try:
            self.assertTrue(await self.until(pilot, lambda: looked, wait=10))
        finally:
            app.check_stale = real

    async def until(self, pilot, done, wait=2.5):
        """The list looks at its age on its one-second timer."""
        for _ in range(int(wait / 0.05)):
            if done():
                return True
            await pilot.pause(0.05)
        return done()

    async def test_a_fresh_list_shows_no_time(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            await self.ticked(pilot, app)
            self.assertIn("1 needs", self.header(app))
            self.assertNotIn("12:00", self.header(app))
            self.assertNotIn("not updated", self.banner(app))

    async def test_no_scan_for_a_minute_and_a_half_says_since_when(self):
        now = [1000.0]
        app = self.app_at(now)
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            now[0] += 91
            self.assertTrue(await self.until(
                pilot, lambda: "not updated since 12:00 (1 min)" in self.banner(app)),
                self.banner(app))
            self.assertNotIn("12:00", self.header(app))

    async def test_a_skipped_tick_and_a_slow_scan_say_nothing(self):    # control
        # the longest wait between scans that are on time: two periods, and a
        # scan as slow as `claude agents` gets
        now = [1000.0]
        app = self.app_at(now)
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            now[0] += 2 * ui.REFRESH_EVERY + 30
            await self.ticked(pilot, app)
            self.assertNotIn("not updated", self.banner(app))

    async def test_the_minutes_go_up(self):
        now = [1000.0]
        app = self.app_at(now)
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            now[0] += 91
            self.assertTrue(await self.until(pilot, lambda: "(1 min)" in self.banner(app)))
            now[0] += 94
            self.assertTrue(await self.until(pilot, lambda: "(3 min)" in self.banner(app)),
                            self.banner(app))

    async def test_a_new_scan_takes_it_away(self):
        now = [1000.0]
        collector = FakeCollector()
        app = self.app_at(now, collector)
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            now[0] += 91
            self.assertTrue(await self.until(pilot, lambda: "not updated" in self.banner(app)))
            collector.fleet_value = ui.Fleet([LIVE, BUSY], True, "12:01:31")
            app.collect()
            self.assertTrue(await self.until(pilot, lambda: "not updated" not in self.banner(app)),
                            self.banner(app))
            self.assertNotIn("12:01", self.header(app))

    async def test_a_scan_that_could_not_read_the_fleet_is_no_update(self):
        # it lands with no time and says why: the last scan that read the
        # fleet is still the one of 12:00
        now = [1000.0]
        collector = FakeCollector()
        app = self.app_at(now, collector)
        async with app.run_test() as pilot:
            await self.started(pilot, app)
            collector.fleet_value = ui.Fleet([], False, "", "could not read the fleet (OSError)")
            app.collect()
            self.assertTrue(await self.until(pilot, lambda: "could not read" in self.banner(app)))
            now[0] += 91
            self.assertTrue(await self.until(
                pilot, lambda: "not updated since 12:00 (1 min)" in self.banner(app)),
                self.banner(app))
            self.assertIn("could not read the fleet", self.banner(app))

    async def test_a_scan_held_while_a_window_opens_is_an_update(self):
        # while a window is being opened the list holds each scan, and shows it
        # when the jump lands: the scan still looked
        now = [1000.0]
        adapter, collector = GatedAdapter(), FakeCollector()
        app = self.app_at(now, collector, adapter)
        async with app.run_test() as pilot:
            try:
                await self.started(pilot, app)
                now[0] += 50
                await pilot.press("enter")
                await pilot.pause(0.1)
                collector.fleet_value = ui.Fleet([LIVE, dict(BUSY, tab_title="rescanned")],
                                                 True, "12:00:50")
                app.collect()
                self.assertTrue(await self.until(
                    pilot, lambda: app.held is not None and app.held.at == "12:00:50"))
                self.assertNotIn("rescanned", self.screen_text(app))   # held
                # the scans after it read nothing: only the held one can date the list
                collector.fleet_value = ui.Fleet([LIVE, dict(BUSY, tab_title="rescanned")],
                                                 False, "", "could not read the fleet (test)")
                now[0] += 41        # 91 s after the first scan, 41 after the held one
            finally:
                adapter.gate.set()
            self.assertTrue(await self.until(pilot, lambda: "rescanned" in self.screen_text(app)))
            await self.ticked(pilot, app)
            self.assertNotIn("not updated", self.banner(app))

    async def test_its_clock_goes_on_while_the_mac_sleeps_and_never_back(self):
        # time.monotonic stops while a Mac sleeps: woken two hours on, the list
        # said nothing until its next scan landed. The wall clock can be set
        # back: an hour back, it said nothing for an hour. CLOCK_MONOTONIC
        # does neither (man 3 clock_gettime)
        mono, wall, real = [1000.0], [5000.0], ui.time.clock_gettime
        fake = lambda which: mono[0] if which == ui.time.CLOCK_MONOTONIC else real(which)
        with mock.patch.object(ui.time, "clock_gettime", fake), \
                mock.patch.object(ui.time, "time", lambda: wall[0]):
            app = self.app()
            async with app.run_test() as pilot:
                await self.started(pilot, app)
                wall[0] -= 3600         # the clock set back an hour
                mono[0] += 2 * 3600     # and two hours asleep
                self.assertTrue(await self.until(
                    pilot, lambda: "not updated since 12:00 (120 min)" in self.banner(app)),
                    self.banner(app))

    async def test_the_line_waits_while_a_row_blinks(self):
        # nothing on the list moves while a window opens (TestTheRowMovesWhenTheBlinkEnds):
        # a scan held then took the line away, and every row moved up one
        now = [1000.0]
        adapter, collector = GatedAdapter(), FakeCollector()
        app = self.app_at(now, collector, adapter)
        async with app.run_test() as pilot:
            try:
                await self.started(pilot, app)
                now[0] += 91
                self.assertTrue(await self.until(pilot, lambda: "not updated" in self.banner(app)))
                await pilot.pause(0.2)
                top = app.query_one("#list").region.y
                await pilot.press("enter")
                await pilot.pause(0.1)
                collector.fleet_value = ui.Fleet([LIVE, BUSY], True, "12:01:31")
                app.collect()
                self.assertTrue(await self.until(
                    pilot, lambda: app.held is not None and app.held.at == "12:01:31"))
                await self.ticked(pilot, app)
                await pilot.press("x")      # says why not: the header is painted again
                await pilot.pause(0.1)
                self.assertIn("nothing to kill", self.header(app))
                self.assertEqual(app.query_one("#list").region.y, top, "the list moved")
                self.assertIn("not updated", self.banner(app))
            finally:
                adapter.gate.set()
            self.assertTrue(await self.until(pilot, lambda: "not updated" not in self.banner(app)),
                            self.banner(app))

    async def test_a_first_scan_that_never_lands_says_so_too(self):
        now = [1000.0]
        collector = StuckCollector()
        app = self.app_at(now, collector)
        async with app.run_test() as pilot:
            try:
                await pilot.pause(0.5)
                self.assertIn("collecting", self.header(app))
                now[0] += 91
                self.assertTrue(await self.until(
                    pilot, lambda: "no scan has read the fleet yet (1 min)" in self.banner(app)),
                    self.banner(app))
            finally:
                collector.go.set()


class TestTheHeaderCountsByState(UiTest):
    """Asked for: the count of all sessions goes out of the header, the counts
    by state stay. The groups are counted; the total is
    not."""

    async def test_it_counts_each_group_and_not_the_whole(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("1 needs · 1 busy", header)
            self.assertNotIn("sessions", header)


class TestItChecksAgainRightAfterYouAnswerOne(UiTest):
    """Your words: when you open one that needs you, check THAT soon rather
    than scanning everything all the time. The moment you jump to a session is
    the moment its state is about to change - it stops needing you."""

    def setUp(self):
        # The real wait is two seconds; the behaviour under test is "it looks
        # again", not how long it waits.
        self.real_wait = ui.AFTER_A_JUMP
        ui.AFTER_A_JUMP = 0.05
        self.addCleanup(setattr, ui, "AFTER_A_JUMP", self.real_wait)

    async def test_a_jump_schedules_another_look_soon(self):
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = collector.calls
            await pilot.press("enter")
            await pilot.pause()
            await asyncio.sleep(0.2)
            await pilot.pause()
            self.assertGreater(collector.calls, before,
                               "the session you just opened no longer needs you")

    async def test_the_look_is_not_blocked_by_the_usual_wait(self):
        # due() would say "not yet" for another few seconds; answering a session
        # is new information, not a tick.
        collector = FakeCollector()
        collector.due = lambda visible=None, now=None: False
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = collector.calls
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertGreater(collector.calls, before)
class TestTheWindowSaysWhatItIs(UiTest):
    """In iTerm2's window list the panel showed up as "python3" - the name of
    the interpreter uv happened to run. Anything that has a window has a name
    in Mission Control, in the window menu, and in a jump script's output."""

    async def test_it_tells_the_terminal_its_name(self):
        # App.title is Textual's own idea of the title and never leaves the
        # process - measured: running the app emits no title sequence at all.
        # The terminal only knows what it is told, in OSC 0.
        written = []
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.name_the_window(write=written.append)
        self.assertEqual(written, ["\x1b]0;ccwho\x07"])

    def test_the_name_is_not_the_interpreter(self):                   # control
        self.assertNotIn("python", ui.WINDOW_NAME.lower())


class TestALookAfterAJumpIsOneLook(UiTest):
    """The look after a jump set the refresh clock to zero and then collected,
    so the very next tick saw a zero clock and collected all over again - two
    full scans, a second apart, every time you opened a session."""

    def setUp(self):
        self.real_wait = ui.AFTER_A_JUMP
        ui.AFTER_A_JUMP = 0.05
        self.addCleanup(setattr, ui, "AFTER_A_JUMP", self.real_wait)

    async def test_the_tick_after_it_does_not_collect_again(self):
        collector = ui.Collector()          # the real one: its clock is the point
        collector.fleet = lambda: ui.Fleet([LIVE, BUSY], True, "12:00:00")
        collector.brief = lambda row: {}
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await asyncio.sleep(0.2)        # the look after the jump
            await pilot.pause()
            self.assertFalse(collector.due(True),
                             "that look counts as the last one")

    async def test_it_still_looks_when_the_wait_is_over(self):        # control
        collector = ui.Collector()
        collector.fleet = lambda: ui.Fleet([LIVE, BUSY], True, "12:00:00")
        collector.brief = lambda row: {}
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            collector.last = 0.0
            self.assertTrue(collector.due(True))


class TestItNoticesQuicklyWhenSomethingNeedsYou(UiTest):
    """The point of the list. A full scan is 0.50s, so scanning every second
    would cost half a core; the cheap check is 0.16s and answers the only
    question that has to be answered quickly - did anything change?"""

    class Sniffer(FakeCollector):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.digest = ("a", "idle")
            self.looks = 0

        def changed(self):
            self.looks += 1
            return self.digest != self.seen

        seen = ("a", "idle")

    async def test_a_change_brings_a_scan_forward(self):
        collector = self.Sniffer()
        collector.due = lambda visible=None, now=None: False     # not due for ages
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = collector.calls
            collector.digest = ("a", "waiting")             # it now needs you
            app.sniff()
            await pilot.pause()
            await pilot.pause()
            self.assertGreater(collector.calls, before,
                               "a session that starts needing you cannot wait"
                               " for the next scheduled scan")

    async def test_nothing_changing_costs_nothing(self):              # control
        collector = self.Sniffer()
        collector.due = lambda visible=None, now=None: False
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = collector.calls
            for _ in range(3):
                app.sniff()
                await pilot.pause()
            self.assertEqual(collector.calls, before,
                             "no scan while the world sits still")

    async def test_it_asks_while_you_are_looking(self):               # control
        collector = self.Sniffer()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = collector.looks
            app.watch_tick()
            await pilot.pause()
            await pilot.pause()
            self.assertGreater(collector.looks, before)


class TestABusyListScansAtMostEveryFiveSeconds(unittest.TestCase):
    """The cheap check started a full scan on every write it saw: with 35
    sessions that was a scan every 2.3 s, back to back - 3-4 s of CPU each
    (2026-11-25). A change seen while a scan runs, or less than five seconds
    after one ended, waits for the five; one in a list that sat still is
    scanned at once. From the END of a scan: one that takes longer must not
    start the next the moment it is done (review 1)."""

    def setUp(self):
        self.now, self.world, self.takes, self.during = [100.0], [0], 0.0, []
        self.seen = []          # what a check said while the scan ran: asserted after
        c = self.collector = ui.Collector()
        c.clock = lambda: self.now[0]
        for name, fake in (("reload", lambda: None), ("release", lambda *a, **k: None),
                           ("usage", lambda *a, **k: None), ("doctor", lambda: ""),
                           ("secure_input", lambda: False), ("compact_at_limit", lambda: False)):
            setattr(c, name, fake)

        def collect(cache=None, status=None):
            status["source_ok"], status["watch"] = True, ("w", self.world[0])
            self.now[0] += self.takes
            for t, world in self.during:
                self.during = []
                self.seen.append(self.at(t, world=world))
                self.now[0] = 100.0 + self.takes
            return [], 0
        for name, fake in (("collect", collect),
                           ("watch_digest", lambda ids, cache=None: ("w", self.world[0]))):
            patcher = mock.patch.object(ui.engine, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def at(self, t, world=None):
        self.now[0] = t
        if world is not None:
            self.world[0] = world
        return self.collector.changed()

    def test_a_change_just_after_a_scan_waits_for_five_seconds(self):
        self.collector.fleet()                          # began at 100
        self.assertFalse(self.at(101.0, world=1))
        self.assertFalse(self.at(104.9))
        self.assertTrue(self.at(105.1), "the change was not lost, only held")

    def test_a_slow_scan_holds_for_five_seconds_after_it_ends(self):
        self.takes, self.during = 7.0, [(106.0, 1)]
        self.collector.fleet()                          # 100 to 107
        self.assertEqual(self.seen, [False], "a check while a scan runs")
        self.assertFalse(self.at(111.9))
        self.assertTrue(self.at(112.1))

    def test_a_scan_that_raised_holds_too(self):
        # the worker goes on past a scan that raised (CcwhoUi.collect)
        def boom(*a, **k):
            self.now[0] += 7.0
            raise OSError
        self.collector.usage = boom
        with self.assertRaises(OSError):
            self.collector.fleet()                      # 100 to 107, and raised
        self.assertFalse(self.at(111.0, world=1))
        self.assertTrue(self.at(112.1))

    def test_a_change_in_a_list_that_sat_still_is_seen_at_once(self):    # control
        self.collector.fleet()
        self.assertTrue(self.at(130.0, world=1))

    def test_no_change_is_still_no_scan(self):                           # control
        self.collector.fleet()
        self.assertFalse(self.at(106.0))


class TestTheCheapCheckIsCheap(unittest.TestCase):
    def test_a_scan_records_the_digest_so_the_check_does_not_refire(self):
        collector = ui.Collector()
        seen = {}

        class FakeEngine:
            @staticmethod
            def collect(cache=None, status=None):
                status["source_ok"] = True
                status["watch"] = ("a", 1.0)
                return [], 0

        # fleet() re-imports the engine first, which would put the real
        # collect back before it is called.
        collector.reload = lambda: None
        real = ui.engine.collect
        ui.engine.collect = FakeEngine.collect
        try:
            collector.fleet()
        finally:
            ui.engine.collect = real
        self.assertEqual(collector.digest, ("a", 1.0),
                         "the scan's own answer, or the next check fires again")

    def test_the_check_starts_no_program(self):
        collector = ui.Collector()
        called = []
        real = ui.engine.agents_json
        ui.engine.agents_json = lambda: called.append(1) or "[]"
        try:
            collector.changed()
        finally:
            ui.engine.agents_json = real
        self.assertEqual(called, [], "0.23s of CPU per check is not a check")
class TestItWatchesWhetherOrNotYouAre(UiTest):
    """The list is not only a screen: its job is to know when a session needs
    you, so that one day it can say so out loud - a sound, a notification -
    while you are looking at something else entirely.

    That makes "is anyone looking at the window?" the wrong question. It is
    gone: one cadence, always watching.
    """

    async def test_the_cadence_does_not_depend_on_focus(self):
        collector = FakeCollector()
        looks = []
        collector.changed = lambda: looks.append(1) or False
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.post_message(ui.events.AppBlur())
            await pilot.pause()
            app.watch_tick()
            await pilot.pause()
            app.tick()
            await pilot.pause()
            self.assertTrue(looks)

    def test_there_is_one_interval_not_two(self):
        self.assertFalse(hasattr(ui, "REFRESH_HIDDEN"),
                         "a hidden cadence is a list that misses things")
        self.assertTrue(hasattr(ui, "REFRESH_EVERY"))

    def test_nothing_asks_whether_you_are_looking(self):
        import inspect
        body = inspect.getsource(ui)
        for gone in ("has_focus_hint", "AppBlur", "AppFocus", "self.watched"):
            self.assertNotIn(gone, body, f"{gone} decides nothing any more")

    async def test_a_scan_still_happens_when_nothing_changes(self):   # control
        collector = FakeCollector()
        collector.changed = lambda: False
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            collector.last = 0.0            # the floor is due
            before = collector.calls
            app.tick()
            await pilot.pause()
            await pilot.pause()
            self.assertGreater(collector.calls, before)


def reviewable(sid="dddd4444-0000-4000-8000-000000000004"):
    return row(sid, "review", title="Landed the rebase",
               tab_title="✳ Landed the rebase (claude)",
               ts="2026-09-22T10:00:00.000Z")


class TestLookingAtOneDropsItOutOfTheList(UiTest):
    """A row you went to is STOPPED at once, until it has news. At once
    means on the screen, not on the next scan."""

    def setUp(self):
        self.marks = []
        self.real_mark = ui.engine.mark_reviewed
        ui.engine.mark_reviewed = lambda sid, ts, path=None: self.marks.append((sid, ts))
        self.addCleanup(setattr, ui.engine, "mark_reviewed", self.real_mark)

    def fleet(self):
        return FakeCollector(fleet=ui.Fleet([reviewable(), BUSY], True, "12:00:00"))

    async def test_going_to_a_session_records_that_you_looked(self):
        app = self.app(collector=self.fleet())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.marks,
                             [(reviewable()["sessionId"], "2026-09-22T10:00:00.000Z")])

    async def test_the_row_leaves_needs_you_at_once(self):
        app = self.app(collector=self.fleet())
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIn("NEEDS YOU", self.screen_text(app))
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            listed = [w.row["attention"] for w in app.query(ui.Row)
                      if w.row["sessionId"] == reviewable()["sessionId"]]
            self.assertEqual(listed, ["stopped"],
                             "not on the next scan - now")

    async def test_a_click_does_the_same(self):
        app = self.app(collector=self.fleet())
        async with app.run_test() as pilot:
            await pilot.pause()
            rows = list(app.query(ui.Row))
            await pilot.click(rows[0])
            await pilot.pause()
            self.assertTrue(self.marks)

    async def test_a_session_with_a_question_is_not_dismissed(self):  # control
        # it is still actually waiting on you: looking cannot make that false
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([row("eeee5555-0000-4000-8000-000000000005",
                                "blocked", ts="2026-09-22T10:00:00.000Z"),
                            BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            still = [w.row["attention"] for w in app.query(ui.Row)
                     if w.row["attention"] == "blocked"]
            self.assertEqual(still, ["blocked"])


class GatedAdapter(FakeAdapter):
    """iTerm2 that answers when the test says so."""

    def __init__(self):
        super().__init__()
        import threading
        self.gate = threading.Event()

    def focus(self, row, deadline=5.0):
        self.asked.append(row.get("sessionId"))
        self.gate_for(row.get("sessionId")).wait(10)
        return "focused s022"

    def gate_for(self, sid):
        """One gate for every session, unless a test asks for one each."""
        return getattr(self, "gates", {}).get(sid, self.gate)


class TestTheRowMovesWhenTheBlinkEnds(UiTest):
    """Reported: a row in NEEDS YOU went to STOPPED as soon as it was clicked,
    while it still blinked. The row blinks where
    you clicked it, and moves once the window is open."""

    def setUp(self):
        self.marks = []
        real = ui.engine.mark_reviewed
        ui.engine.mark_reviewed = lambda sid, ts, path=None: self.marks.append((sid, ts))
        self.addCleanup(setattr, ui.engine, "mark_reviewed", real)

    def where(self, app):
        return [w.row["attention"] for w in app.query(ui.Row)
                if w.row["sessionId"] == reviewable()["sessionId"]]

    async def test_it_stays_and_blinks_in_needs_you_while_it_opens(self):
        adapter = GatedAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([reviewable(), BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.click(list(app.query(ui.Row))[0])
                await pilot.pause(0.1)
                self.assertEqual(adapter.asked, [reviewable()["sessionId"]])
                self.assertEqual(self.where(app), ["review"])
                self.assertEqual(self.marks, [],
                                 "marked now, the next scan would move it early")
                self.assertTrue([w for w in app.query(ui.Row) if w.has_class("acting")])
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.where(app), ["stopped"])
            self.assertEqual(len(self.marks), 1)

    async def test_a_scan_during_the_jump_does_not_move_it(self):
        adapter = GatedAdapter()
        collector = FakeCollector(fleet=ui.Fleet([reviewable(), BUSY], True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                collector.fleet_value = ui.Fleet([reviewable(), BUSY], True, "12:00:05")
                app.collect()
                await pilot.pause(0.1)
                self.assertEqual(self.where(app), ["review"])
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.where(app), ["stopped"])

    async def test_no_row_moves_until_the_jump_is_complete(self):
        # no row of any group moves before the jump has ended
        adapter = GatedAdapter()
        other = row("ffff6666-0000-4000-8000-000000000006", "stopped",
                    title="Other", tab_title="Other")
        collector = FakeCollector(fleet=ui.Fleet([reviewable(), other, BUSY],
                                                 True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        order = lambda: [w.row["sessionId"] for w in app.query(ui.Row)]
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                before = order()
                await pilot.press("enter")
                await pilot.pause(0.1)
                # the other stopped session starts asking: it would jump to the top
                collector.fleet_value = ui.Fleet(
                    [reviewable(), dict(other, attention="asks", tab_title="Other asks"), BUSY],
                    True, "12:00:05")
                app.collect()
                await pilot.pause(0.1)
                self.assertEqual(order(), before, "nothing moves under the blink")
                self.assertNotIn("Other asks", self.screen_text(app))
                self.assertIn("going to", app.status)
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(order()[0], other["sessionId"], "and then it does")
            self.assertIn("Other asks", self.screen_text(app))     # the scan it held
            self.assertIn("went to", app.status)


class TestAJumpEndsOnlyWithItsOwnAnswer(UiTest):
    """Review of the change above: the end of the jump is where rows move, so
    only THAT jump's answer may end it - not an older jump's, not a kill's."""

    def setUp(self):
        # fresh each test: looking at a row rewrites it in place
        self.A = reviewable("aaaa0000-0000-4000-8000-00000000000a")
        self.B = reviewable("bbbb0000-0000-4000-8000-00000000000b")
        self.marks = []
        real = ui.engine.mark_reviewed
        ui.engine.mark_reviewed = lambda sid, ts, path=None: self.marks.append(sid)
        self.addCleanup(setattr, ui.engine, "mark_reviewed", real)

    def state(self, app):
        return [(w.row["sessionId"], w.row["attention"], w.has_class("acting"))
                for w in app.query(ui.Row)]

    async def test_an_older_jump_landing_does_not_end_the_newer_one(self):
        import threading
        adapter = GatedAdapter()
        adapter.gates = {self.A["sessionId"]: threading.Event(),
                         self.B["sessionId"]: threading.Event()}
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([self.A, self.B, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("j", "enter")
                await pilot.pause(0.1)
                during = self.state(app)
                adapter.gates[self.A["sessionId"]].set()
                await pilot.pause(0.1)
                await pilot.pause()
                self.assertEqual(self.state(app), during,
                                 "B still blinks, and nothing moves under it")
                self.assertEqual(app.acting, self.B["sessionId"])
            finally:
                for gate in adapter.gates.values():
                    gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(sorted(self.marks),
                             sorted([self.A["sessionId"], self.B["sessionId"]]),
                             "both were looked at, each once")
            self.assertEqual([a for sid, a, _ in self.state(app)
                              if sid != BUSY["sessionId"]], ["stopped", "stopped"])

    async def test_a_kill_waits_for_the_jump(self):
        # a kill moves rows, and nothing moves while a window is being opened:
        # it is refused, and says why, rather than half done
        adapter = GatedAdapter()
        collector = FakeCollector(fleet=ui.Fleet([self.A, STUCK], True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                before = self.state(app)
                await pilot.press("j", "x", "l", "y")
                await pilot.pause(0.3)
                self.assertIsNone(collector.killed)
                self.assertIn("window is being opened",
                              str(app.screen.query_one("#killbody").content))
                self.assertEqual(app.acting, self.A["sessionId"])
                self.assertEqual([s[:2] for s in self.state(app)],
                                 [s[:2] for s in before])
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.marks, [self.A["sessionId"]])
            await pilot.press("escape")             # the refusal read, the box closed
            await pilot.pause(0.1)
            await pilot.press("x")                  # and after it, the usual box:
            await pilot.pause(0.1)
            self.assertIsNone(collector.killed, "the refused kill is not kept for later")
            self.assertIsInstance(app.screen, ui.ChoiceBox)
            await pilot.press("l", "y")
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)
            self.assertEqual(collector.killed, [STUCK["sessionId"]])

    async def test_enter_in_the_kill_box_neither_jumps_nor_kills(self):
        # the box asks about the kill: Enter there is no answer, and no jump
        adapter = FakeAdapter()
        collector = FakeCollector(fleet=ui.Fleet([self.A, STUCK], True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "enter")
            await pilot.pause(0.3)
            self.assertIsNone(collector.killed)
            self.assertEqual(adapter.asked, [])
            self.assertIsInstance(app.screen, ui.ChoiceBox)

    async def test_a_turn_that_came_during_the_jump_is_not_marked_seen(self):
        adapter = GatedAdapter()
        collector = FakeCollector(fleet=ui.Fleet([self.A, BUSY], True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                collector.fleet_value = ui.Fleet(
                    [dict(self.A, ts="2026-09-22T11:00:00.000Z"), BUSY], True, "12:00:05")
                app.collect()
                await pilot.pause(0.1)
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.marks, [], "you looked at the turn before it")
            self.assertEqual(self.state(app)[0][:2], (self.A["sessionId"], "review"))

    async def test_a_scan_that_was_under_way_does_not_bring_it_back(self):
        # it read the marks before the jump landed, and arrives after
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([self.A, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            await pilot.pause()
            late = ui.Fleet([reviewable(self.A["sessionId"]), BUSY], True, "12:00:09")
            late.seq = app.started + 1
            app.show(late)
            await pilot.pause()
            self.assertEqual(self.state(app)[0][:2], (self.A["sessionId"], "stopped"))

    async def late_scan_held_by_the_next_jump(self, ts):
        import threading
        adapter = GatedAdapter()
        adapter.gates = {self.B["sessionId"]: threading.Event()}
        adapter.gate.set()                                   # A lands at once
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([self.A, self.B, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.pause()
                # A has moved to STOPPED: B is picked by name, with a click
                await pilot.click([w for w in app.query(ui.Row)
                                   if w.row["sessionId"] == self.B["sessionId"]][0])
                await pilot.pause(0.1)
                self.assertEqual(app.acting, self.B["sessionId"], "B: still opening")
                late = ui.Fleet([reviewable(self.A["sessionId"]) | {"ts": ts},
                                 reviewable(self.B["sessionId"]), BUSY], True, "12:00:09")
                late.seq = app.started + 1
                app.show(late)                             # held
                await pilot.pause()
            finally:
                adapter.gates[self.B["sessionId"]].set()
            await pilot.pause(0.1)
            await pilot.pause()
            return dict((sid, a) for sid, a, _ in self.state(app))[self.A["sessionId"]]

    async def test_a_late_scan_held_by_the_next_jump_does_not_bring_it_back(self):
        self.assertEqual(await self.late_scan_held_by_the_next_jump(self.A["ts"]),
                         "stopped")

    async def test_a_new_turn_held_by_the_next_jump_does_come_back(self):  # control
        self.assertEqual(await self.late_scan_held_by_the_next_jump(
            "2026-09-22T12:00:00.000Z"), "review")

    async def test_a_new_turn_in_a_late_scan_does_come_back(self):      # control
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([self.A, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            await pilot.pause()
            late = ui.Fleet([reviewable(self.A["sessionId"]) | {"ts": "2026-09-22T12:00:00.000Z"},
                             BUSY], True, "12:00:09")
            late.seq = app.started + 1
            app.show(late)
            await pilot.pause()
            self.assertEqual(self.state(app)[0][:2], (self.A["sessionId"], "review"))

    async def test_enter_on_a_row_with_no_window_does_not_freeze_the_list(self):
        adapter = GatedAdapter()
        nowhere = row("cafe0000-0000-4000-8000-00000000000c", "stopped",
                      windowed=False, tab_title="nowhere", title="nowhere")
        collector = FakeCollector(fleet=ui.Fleet([self.A, nowhere], True, "12:00:00"))
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("j", "enter")         # nothing to go to: no jump
                await pilot.pause(0.1)
                collector.fleet_value = ui.Fleet([self.A, dict(nowhere, tab_title="rescanned")],
                                                 True, "12:00:07")
                app.collect()
                await pilot.pause(0.1)
                self.assertNotIn("rescanned", self.screen_text(app))   # held
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(app.acting, "")
            self.assertIsNone(app.held)
            self.assertIn("rescanned", self.screen_text(app))      # the scan it held
            self.assertEqual(self.marks, [self.A["sessionId"]])

    async def test_an_older_jump_landing_last_is_applied_at_once(self):
        import threading
        adapter = GatedAdapter()
        adapter.gates = {self.A["sessionId"]: threading.Event(),
                         self.B["sessionId"]: threading.Event()}
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([self.A, self.B, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("j", "enter")
                await pilot.pause(0.1)
                adapter.gates[self.B["sessionId"]].set()     # B first
                await pilot.pause(0.1)
                await pilot.pause()
                self.assertEqual(app.acting, "")
                adapter.gates[self.A["sessionId"]].set()     # then A, late
                await pilot.pause(0.1)
                await pilot.pause()
            finally:
                for gate in adapter.gates.values():
                    gate.set()
            self.assertEqual(sorted(self.marks),
                             sorted([self.A["sessionId"], self.B["sessionId"]]))
            self.assertEqual(app.reviewing, {})
            self.assertIn("bbbb", app.status, "B is the window in front")

    async def test_a_jump_that_failed_does_not_count_as_looking(self):
        app = self.app(adapter=FakeAdapter(answer="iTerm2 did not answer in 5s"),
                       collector=FakeCollector(fleet=ui.Fleet([self.A, BUSY], True,
                                                              "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.marks, [])
            self.assertEqual(self.state(app)[0][:2], (self.A["sessionId"], "review"))
            self.assertEqual(app.acting, "", "but it is over: the blink stops")

    async def test_a_jump_that_landed_does(self):                        # control
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([self.A, BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.marks, [self.A["sessionId"]])


class TestTheDetailClosesWithTheMouse(UiTest):
    """Reported: with the mouse there was no way out of the detail; an X was
    asked for. """

    async def test_the_detail_has_a_close_at_its_top_right(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            close, detail = app.query_one("#close"), app.query_one("#detail")
            self.assertTrue(close.display)
            self.assertIn("✕", str(close.content))
            self.assertEqual(close.region.y, detail.content_region.y, "at the top")
            bar = app.query_one("#closebar")
            self.assertEqual(close.region.right, bar.region.right, "at the right")
            self.assertGreater(close.region.x, detail.content_region.x
                               + detail.content_region.width // 2, "not the left")

    async def test_clicking_it_closes_the_detail_and_goes_nowhere(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            close = app.query_one("#close")
            await pilot.click(close, offset=(close.size.width - 2, 0))
            await pilot.pause()
            self.assertFalse(app.detail_open)
            self.assertFalse(app.query_one("#detail").display)
            self.assertEqual(adapter.asked, [])

    async def test_it_closes_the_process_screen_too(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            close = app.query_one("#close")
            await pilot.click(close, offset=(close.size.width - 2, 0))
            await pilot.pause()
            self.assertFalse(app.detail_open)

    async def test_it_stays_at_the_top_of_a_long_detail(self):
        app = self.app(collector=FakeCollector(brief=dict(
            FakeCollector().brief_value, progress=[f"step {i}" for i in range(80)])))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            detail = app.query_one("#detail")
            detail.scroll_end(animate=False)
            await pilot.pause()
            self.assertGreater(detail.scroll_y, 0, "the test needs a detail that scrolls")
            self.assertEqual(app.query_one("#close").region.y, detail.content_region.y)

    async def test_a_narrow_detail_has_it_too(self):
        app = self.app()
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            close = app.query_one("#close")
            await pilot.click(close, offset=(close.size.width - 2, 0))
            await pilot.pause()
            self.assertFalse(app.detail_open)
            self.assertTrue(app.query_one("#list").display, "the list is back")


class TestClickableThingsLightUp(UiTest):
    """Asked for: what can be clicked lights up under the mouse. The parts of a
    row that do something of their own light up under the mouse; the rest of
    the row does not, because a click there does what it always does."""

    def roles_lit(self, widget):
        text = widget.content
        lit = set()
        for span in text.spans:
            if "reverse" in str(span.style):
                lit.add(text.plain[span.start:span.end])
        return lit

    async def test_the_arrow_lights_up_both_halves(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.hover(w, offset=TestTheDetailWithTheMouse.detail_offset(None, w))
            await pilot.pause()
            self.assertEqual(self.roles_lit(w), set(ui.engine.UI_DETAIL))

    async def test_the_kill_lights_up(self):
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE, STUCK], True, "12:00:00")))
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]
            await pilot.hover(w, offset=TestKillingAStuckLoop.kill_offset(None, w))
            await pilot.pause()
            self.assertEqual(self.roles_lit(w), {ui.engine.UI_KILL})

    async def test_the_light_goes_when_the_mouse_does(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            rows = list(app.query(ui.Row))
            await pilot.hover(rows[1], offset=TestTheDetailWithTheMouse.detail_offset(None, rows[1]))
            await pilot.pause()
            await pilot.hover(rows[0], offset=(10, 0))
            await pilot.pause()
            self.assertEqual(self.roles_lit(rows[1]), set(), "left the row")
            self.assertEqual(self.roles_lit(rows[0]), set(), "the name is not a control")

    async def test_a_row_that_changes_under_a_still_mouse_is_lit_where_it_is(self):
        # the loop's words got shorter: the kill moved left, the mouse did not -
        # further than the button is wide, or the mouse is still on it
        long = dict(STUCK, dead_loops=[{"pid": 86246, "tasks": ["bq4mx7n2t", "b2", "b3", "b4"]},
                                       {"pid": 1, "tasks": ["x"]}])
        collector = FakeCollector(fleet=ui.Fleet([LIVE, long], True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]
            at = TestKillingAStuckLoop.kill_offset(None, w)
            await pilot.hover(w, offset=at)
            await pilot.pause()
            self.assertEqual(self.roles_lit(w), {ui.engine.UI_KILL})
            collector.fleet_value = ui.Fleet([LIVE, STUCK], True, "12:00:05")
            app.collect()
            await pilot.pause(0.2)
            w = [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]
            self.assertIsNotNone(w.mouse_at, "the same row, and the mouse is still on it")
            under = w.action_at(*w.mouse_at)
            self.assertNotEqual(under, "kill", "the test needs the kill to have moved")
            self.assertEqual(w.lit, under)
            self.assertEqual(self.roles_lit(w),
                             {ui.engine.UI_KILL} if under == "kill" else set())

    async def test_the_close_lights_up(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            close = app.query_one("#close")
            before = close.styles.background
            await pilot.hover(close, offset=(close.size.width - 2, 0))
            await pilot.pause()
            self.assertNotEqual(close.styles.background, before)


class TestTheDetailWithTheMouse(UiTest):
    """Reported: the mouse had no easy way to open the detail.
    A click goes to the session; the arrow at the right edge opens its detail
    instead - either half of it. (Right click and ctrl-click do too, in a
    terminal that passes them on: iTerm2 keeps both for its own menu.)"""

    def detail_offset(self, widget, line=0):
        cells = widget.spans_lines()[line]
        col = sum(ui.engine._cells(t) for t, r in cells if r != "detail")
        # the row's left border and padding come before its text; one column in
        return (col + 2 + 1, line)

    async def test_the_bottom_half_of_the_arrow_opens_it_too(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, offset=self.detail_offset(w, line=1))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [])
            self.assertTrue(app.detail_open)
            self.assertEqual(app.selected, w.row["sessionId"])

    async def test_the_arrow_opens_that_rows_detail_and_does_not_go(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, offset=self.detail_offset(w))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [])
            self.assertTrue(app.detail_open)
            self.assertEqual(app.detail_mode, "brief")
            self.assertEqual(app.selected, w.row["sessionId"])

    async def test_a_right_click_opens_the_detail_and_does_not_go(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, button=3)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [])
            self.assertTrue(app.detail_open)
            self.assertEqual(app.selected, w.row["sessionId"])

    async def test_a_ctrl_click_is_a_right_click(self):
        # the Mac's own right click; the terminal reports it as button 1 + ctrl
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, control=True)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [])
            self.assertTrue(app.detail_open)

    async def test_a_right_click_on_the_kill_does_not_arm_it(self):
        collector = FakeCollector(fleet=ui.Fleet([LIVE, STUCK], True, "12:00:00"))
        app = self.app(collector=collector)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]
            await pilot.click(w, offset=TestKillingAStuckLoop.kill_offset(None, w),
                              button=3)
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ChoiceBox)
            self.assertTrue(app.detail_open)

    async def test_it_works_from_the_process_screen_too(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, offset=self.detail_offset(w))
            await pilot.pause()
            self.assertEqual(app.detail_mode, "brief")

    async def test_a_plain_click_still_goes(self):                      # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            w = list(app.query(ui.Row))[1]
            await pilot.click(w, offset=(10, 0))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [w.row["sessionId"]])
            self.assertFalse(app.detail_open)


class TestTheTwoTiersLookDifferent(UiTest):
    async def test_a_finished_session_is_drawn_more_quietly(self):
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([LIVE, reviewable()], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            marks = {w.row["attention"]: [t for t, r in w.spans() if r == "mark"][0]
                     for w in app.query(ui.Row)}
            self.assertNotEqual(marks.get("asks"), marks.get("review"))

    def test_the_style_table_knows_the_new_tier(self):
        import ccwho_engine as engine
        self.assertIn(engine.UI_STATE_STYLE["review"], ui.STATE_STYLE)
        self.assertNotEqual(ui.STATE_STYLE[engine.UI_STATE_STYLE["review"]],
                            ui.STATE_STYLE[engine.UI_STATE_STYLE["blocked"]])


class TestReorderingIsNotRebuilding(UiTest):
    """Rows sort newest-first inside their group, so every session that writes
    jumps to the top of its group. Measured: nine reorderings a minute on a
    live fleet - and each one tore the list down and built it again, which is
    the flashing that came back.

    Moving a row is not the same as replacing it.
    """

    def two(self, first, second):
        return FakeCollector(fleet=ui.Fleet([first, second], True, "12:00:00"))

    async def test_the_same_rows_in_a_new_order_are_moved_not_remade(self):
        collector = self.two(LIVE, BUSY)
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = {w.row["sessionId"]: id(w) for w in app.query(ui.Row)}
            # same two sessions, swapped: BUSY is now the one that just spoke
            collector.fleet_value = ui.Fleet([dict(BUSY, attention="asks"),
                                              dict(LIVE, attention="asks")],
                                             True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            after = {w.row["sessionId"]: id(w) for w in app.query(ui.Row)}
            self.assertEqual(before, after, "the same widgets, moved")

    async def test_and_the_order_on_screen_actually_changes(self):
        collector = self.two(LIVE, BUSY)
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            first = [w.row["sessionId"] for w in app.query(ui.Row)]
            collector.fleet_value = ui.Fleet([dict(BUSY, attention="asks"),
                                              dict(LIVE, attention="asks")],
                                             True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual([w.row["sessionId"] for w in app.query(ui.Row)],
                             list(reversed(first)))

    async def test_a_row_moving_between_groups_is_still_a_move(self):
        collector = self.two(LIVE, BUSY)
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = {w.row["sessionId"]: id(w) for w in app.query(ui.Row)}
            collector.fleet_value = ui.Fleet([dict(LIVE, attention="stopped"),
                                              BUSY], True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual({w.row["sessionId"]: id(w) for w in app.query(ui.Row)},
                             before)
            self.assertIn("STOPPED", self.screen_text(app))

    async def test_a_session_appearing_still_rebuilds(self):          # control
        collector = self.two(LIVE, BUSY)
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = len(list(app.query(ui.Row)))
            collector.fleet_value = ui.Fleet(
                [LIVE, BUSY, row("ffff6666-0000-4000-8000-000000000006")],
                True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(len(list(app.query(ui.Row))), before + 1)

    async def test_the_selection_survives_a_move(self):
        collector = self.two(LIVE, BUSY)
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected = BUSY["sessionId"]
            app.mark_selected()
            collector.fleet_value = ui.Fleet([dict(BUSY, attention="asks"),
                                              dict(LIVE, attention="asks")],
                                             True, "12:00:01")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            picked = [w.row["sessionId"] for w in app.query(ui.Row)
                      if w.has_class("selected")]
            self.assertEqual(picked, [BUSY["sessionId"]])


class TestYouCanTellWhenYouAreSearching(UiTest):
    """A search that is still on must show: a short list looks like a
    fault. A list that is hiding most of itself has to say so where you are
    already looking - the header - not only in a box at the bottom."""

    async def test_the_header_says_what_is_being_hidden(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.filter_text = "Issue 204"
            app.rebuild()
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("Issue 204", header)
            self.assertIn("1 of 2", header, "how much you cannot see")
            self.assertIn("esc", header.lower(), "and how to get it back")

    async def test_a_search_that_finds_nothing_still_says_it(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.filter_text = "nothing matches this"
            app.rebuild()
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("0 of 2", header)

    async def test_no_search_says_nothing_about_searching(self):      # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertNotIn("esc", header.lower())
            self.assertNotIn(" of ", header)

    async def test_clearing_it_takes_the_notice_away(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            app.query_one("#search").value = "Issue 204"
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertNotIn("esc to clear",
                             str(app.query_one("#header").content).lower())


class TestOOffersTheSaves(UiTest):
    """o opens a menu of every save, newest first and highlighted. It used to
    work only on an empty list - so after a restart, with the loops started
    first, o did nothing at all. restore() skips every session that is still
    running, so o is always there."""

    def setUp(self):
        self.restored = []
        self.asked = []
        self.real = (FakeCollector.restore, FakeCollector.save_points)
        FakeCollector.restore = lambda s, path=None, report=None: (
            self.restored.append(path) or "reopened 11 session(s)")
        FakeCollector.save_points = lambda s, live_ids=(): (
            self.asked.append(set(live_ids)) or [dict(p) for p in self.points])
        self.addCleanup(self.put_back)
        self.points = POINTS

    def put_back(self):
        FakeCollector.restore, FakeCollector.save_points = self.real

    def empty(self):
        return FakeCollector(fleet=ui.Fleet([], True, "12:00:00"))

    async def opened(self, pilot):
        await pilot.pause()
        await pilot.press("o")
        for _ in range(4):
            await pilot.pause()

    def menu_text(self, app):
        box = app.screen.query_one("#saves")
        return "\n".join(str(box.get_option_at_index(i).prompt)
                         for i in range(box.option_count))

    async def test_the_head_says_what_a_restore_leaves(self):
        # a save of two Claude Desktop sessions reads "2 sessions · 0 to
        # reopen": the screen says why (review 4 of env-panes)
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            head = str(app.screen.query_one("#saveshead").content)
            self.assertIn("Sessions still running, and those Claude Desktop or a program ran,"
                          " are left alone.", head)

    async def test_o_opens_the_menu_while_sessions_are_running(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertIsInstance(app.screen, ui.SavesMenu)

    async def test_enter_two_times_with_no_wait_reopens_one_time(self):
        # the second Enter was on its way when the first closed the menu: the
        # menu closed again, Textual raised, and the list went down (review 2
        # of name-accounts slice 2, 2026-10-12)
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertIsInstance(app.screen, ui.SavesMenu)                     # control
            self.twice(app, "enter", "\r")
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen"])
            self.assertEqual(self.restored, ["/r/2026-09-26T1310.json"])
            self.assertEqual(app.adapter.asked, [])     # no Enter fell to a row

    async def test_two_clicks_with_no_wait_close_the_menu_one_time(self):
        for where in ("#savesclose", "outside"):
            with self.subTest(where=where):
                app = self.app()
                async with app.run_test() as pilot:
                    await self.opened(pilot)
                    self.assertIsInstance(app.screen, ui.SavesMenu)             # control
                    if where == "outside":
                        self.click_at(app, 0, 0)
                        self.click_at(app, 0, 0)
                    else:
                        self.click_twice_on(app, where)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen"])
                    self.assertEqual(self.restored, [])

    async def test_o_opens_the_menu_on_an_empty_list(self):
        app = self.app(collector=self.empty())
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertIsInstance(app.screen, ui.SavesMenu)

    async def test_a_codex_thread_counts_as_running_when_a_terminal_shows_it(self):
        fleet = ui.Fleet([], True, "12:00:00", procs={"codex_threads": [
            {"thread": "t-shown", "cwd": "/p", "tty": "ttys007", "host_pid": 9},
            {"thread": "t-served", "cwd": "/p", "tty": "", "host_pid": 9}]})
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertEqual(self.asked, [{"t-shown"}])

    async def test_the_menu_asks_about_the_sessions_running_now(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertEqual(self.asked, [{LIVE["sessionId"], BUSY["sessionId"]}])

    async def test_a_terminal_that_parked_a_job_is_running_too(self):
        job = row("8c6dce1b-f4a9-440e-9972-510657076af9", parked=["fa809452-d737-4f4d-a5ec-048dae20c158"])
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([job], True, "12:00:00")))
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertEqual(self.asked, [{job["sessionId"], job["parked"][0]}])

    async def test_each_line_says_when_how_many_and_the_restart(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            text = self.menu_text(app)
            self.assertIn("12 sessions", text)
            self.assertIn("1 running, 11 to reopen", text)
            self.assertIn("last save before the restart", text)
            self.assertEqual(len(text.splitlines()), 2)

    async def test_the_newest_is_highlighted(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertEqual(app.screen.query_one("#saves").highlighted, 0)

    async def test_enter_reopens_the_newest(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()
            self.assertEqual(self.restored, [POINTS[0]["path"]])
            self.assertNotIsInstance(app.screen, ui.SavesMenu)

    async def test_down_then_enter_reopens_the_older_one(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.press("down", "enter")
            for _ in range(4):
                await pilot.pause()
            self.assertEqual(self.restored, [POINTS[1]["path"]])

    async def test_a_click_on_a_line_reopens_that_one(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            box = app.screen.query_one("#saves")
            # the SECOND line, not the highlighted one: a click names its line
            await pilot.click(box, offset=(3, 1))      # no border: y=1 is line 2
            for _ in range(4):
                await pilot.pause()
            self.assertEqual(self.restored, [POINTS[1]["path"]])

    async def test_j_and_k_move_the_menu_not_the_list_behind_it(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            before = app.selected
            await self.opened(pilot)
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#saves").highlighted, 1)
            self.assertEqual(app.selected, before)
            await pilot.press("k")
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#saves").highlighted, 0)

    async def test_the_list_keys_do_nothing_behind_the_menu(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.press("p", "o", "slash")
            for _ in range(4):
                await pilot.pause()
            self.assertFalse(app.detail_open, "p opened the process pane behind it")
            self.assertEqual(len(app.screen_stack), 2, "o stacked a second menu")
            self.assertFalse(app.query_one("#search").display)

    async def test_two_quick_presses_open_one_menu(self):
        slow = FakeCollector.save_points

        def slowly(s, live_ids=()):
            import time
            time.sleep(0.4)
            return slow(s, live_ids)
        FakeCollector.save_points = slowly
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("o", "o")
            for _ in range(10):
                await pilot.pause(0.1)
            self.assertEqual(len(app.screen_stack), 2)
            self.assertEqual(len(self.asked), 1)

    async def test_the_close_mark_closes_it_with_a_click(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.click("#savesclose")
            for _ in range(4):
                await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.SavesMenu)
            self.assertEqual(self.restored, [])

    async def test_a_click_outside_the_box_closes_it(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.click(offset=(0, 0))
            for _ in range(4):
                await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.SavesMenu)
            self.assertEqual(self.restored, [])

    async def test_a_click_inside_the_box_keeps_it(self):                 # control
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.click("#saveshead")
            for _ in range(4):
                await pilot.pause()
            self.assertIsInstance(app.screen, ui.SavesMenu)

    async def test_a_failed_read_says_so_and_o_still_works(self):
        calls = []

        def broken(s, live_ids=()):
            calls.append(1)
            raise OSError("disk says no")
        FakeCollector.save_points = broken
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            header = str(app.query_one("#header").content)
            self.assertIn("could not read the saves", header)
            self.assertNotIn("nothing saved", header)
            self.assertFalse(app.loading)
            await self.opened(pilot)
            self.assertEqual(len(calls), 2, "o must not go dead after a failed read")

    async def test_escape_closes_it_and_reopens_nothing(self):           # control
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.press("escape")
            for _ in range(4):
                await pilot.pause()
            self.assertEqual(self.restored, [])
            self.assertNotIsInstance(app.screen, ui.SavesMenu)

    async def test_it_says_what_happened(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()
            self.assertIn("reopened", str(app.query_one("#header").content))

    async def test_nothing_saved_says_so_and_opens_no_menu(self):
        self.points = []
        app = self.app()
        async with app.run_test() as pilot:
            await self.opened(pilot)
            self.assertNotIsInstance(app.screen, ui.SavesMenu)
            self.assertIn("ccwho save", str(app.query_one("#header").content))

    async def test_o_is_named_in_the_footer(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            shown = [b.key for b in app.BINDINGS if b.show]
            self.assertIn("o", shown)

    async def test_the_empty_list_offer_names_how_many(self):
        real = FakeCollector.saved_count
        FakeCollector.saved_count = lambda s: 14
        try:
            app = self.app(collector=self.empty())
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertIn("14", self.screen_text(app))
                self.assertIn("o = choose a save to reopen", self.screen_text(app))
        finally:
            FakeCollector.saved_count = real

    async def test_no_save_no_offer(self):                                 # control
        real = FakeCollector.saved_count
        FakeCollector.saved_count = lambda s: 0
        try:
            app = self.app(collector=self.empty())
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertNotIn(" o ", self.screen_text(app))
        finally:
            FakeCollector.saved_count = real


class TestAReopenThatMissedItsPanesStaysOnScreen(UiTest):
    """`o` that sent an iTerm2 session to a new window - it did not go back
    into the pane iTerm2 restored - says so on the warning line until a key is
    pressed. The header's status is gone at the next refresh, seconds after the
    reopened sessions start, and a narrow window cuts it (2026-09-30).
    Terminal.app's sessions always get new windows: they are no miss."""

    MISSED = "reopened 11: 10 in their panes, 1 new window"
    LONG = "reopened 11: all in new windows, 3 left out - they could not resume"

    def answer(self, text, iterm_windows):
        def restore(s, path=None, report=None):
            if report is not None:
                report["iterm_windows"] = iterm_windows
            return text
        real = FakeCollector.restore
        FakeCollector.restore = restore
        self.addCleanup(setattr, FakeCollector, "restore", real)

    async def reopen(self, pilot):
        await pilot.pause()
        await pilot.press("o")
        for _ in range(4):
            await pilot.pause()
        await pilot.press("enter")
        for _ in range(6):
            await pilot.pause()

    def banner(self, app):
        banner = app.query_one("#banner")
        return str(banner.render()) if banner.display else ""

    async def test_an_iterm2_new_window_puts_it_on_the_warning_line(self):
        self.answer(self.MISSED, 1)
        app = self.app()
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            self.assertIn(self.MISSED, self.banner(app))

    async def test_it_stays_through_a_refresh(self):
        self.answer(self.MISSED, 1)
        app = self.app()
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            app.show(ui.Fleet([LIVE, BUSY], True, "12:00:05"))
            await pilot.pause()
            self.assertIn(self.MISSED, self.banner(app))

    async def test_a_key_press_clears_it(self):
        self.answer(self.MISSED, 1)
        app = self.app()
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            self.assertIn(self.MISSED, self.banner(app))        # shown, then gone
            await pilot.press("down")
            await pilot.pause()
            self.assertNotIn(self.MISSED, self.banner(app))

    async def test_the_key_that_clears_it_still_does_its_job(self):
        self.answer(self.MISSED, 1)
        app = self.app()
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            before = app.selected
            await pilot.press("down")
            await pilot.pause()
            self.assertNotIn(self.MISSED, self.banner(app))
            self.assertNotEqual(app.selected, before, "down must still move the list")

    async def test_a_key_s_second_pass_does_not_clear_it(self):
        # Textual gives the App a key twice: from the terminal, then forwarded
        # back up from the widget. The result may land between the two
        # (reviews 1 and 2 of carry-panes)
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            key = ui.events.Key("down", None)
            await app.on_event(key)                         # its first pass: no note yet
            app.reopened(self.MISSED, 1)                    # the result lands between
            await app.on_event(key)                         # its pass back up, forwarded
            self.assertIn(self.MISSED, self.banner(app))

    async def test_a_key_pressed_before_it_arrived_does_not_clear_it(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            key = ui.events.Key("down", None)               # pressed, not yet handled
            app.reopened(self.MISSED, 1)
            await app.on_event(key)
            self.assertIn(self.MISSED, self.banner(app))

    async def test_a_note_that_lands_under_a_menu_is_seen_after_it(self):
        # the keys pressed in a menu are the menu's: the note is under it, not
        # seen yet (review 3)
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("o")
            for _ in range(4):
                await pilot.pause()
            self.assertIsInstance(app.screen, ui.SavesMenu)
            app.reopened(self.MISSED, 1)                    # an earlier reopen lands now
            await pilot.press("down", "escape")
            for _ in range(3):
                await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.SavesMenu)
            self.assertIn(self.MISSED, self.banner(app))
            await pilot.press("down")                       # the first key on the list
            await pilot.pause()
            self.assertNotIn(self.MISSED, self.banner(app))

    async def test_a_narrow_window_shows_all_of_it(self):
        self.answer(self.LONG, 2)
        app = self.app()
        async with app.run_test(size=(60, 24)) as pilot:
            await self.reopen(pilot)
            self.assertIn(self.LONG, self.banner(app))
            self.assertGreaterEqual(app.query_one("#banner").size.height, 2,
                                    "the warning line wraps; it is not cut")

    async def test_it_does_not_hide_a_fleet_error(self):
        self.answer(self.MISSED, 1)
        fleet = ui.Fleet([LIVE], False, "12:00:00", "could not read the fleet: boom")
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            self.assertIn("boom", self.banner(app))
            self.assertIn(self.MISSED, self.banner(app))

    async def test_only_terminal_app_windows_use_the_header(self):          # control
        self.answer("reopened 3: all in new windows", 0)
        app = self.app()
        async with app.run_test() as pilot:
            await self.reopen(pilot)
            self.assertEqual(self.banner(app), "")
            self.assertIn("reopened 3: all in new windows",
                          str(app.query_one("#header").content))


class TestAHiddenSearchBoxCannotEatYourKeys(UiTest):
    """With no rows to focus, focus fell to the search Input - which is not on
    screen. Every key then went into an invisible filter: pressing o typed "o"
    and the list, already empty, stayed empty for a new reason."""

    def empty(self):
        return FakeCollector(fleet=ui.Fleet([], True, "12:00:00"))

    async def test_an_empty_list_does_not_put_focus_in_the_box(self):
        app = self.app(collector=self.empty())
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertNotIsInstance(app.focused, Input,
                                     "a box nobody can see cannot hold focus")

    async def test_keys_reach_their_bindings_with_an_empty_list(self):
        app = self.app(collector=self.empty())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("o")
            await pilot.pause()
            self.assertEqual(app.filter_text, "",
                             "o is a key, not a letter to type")

    async def test_the_box_still_takes_keys_when_you_open_it(self):   # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            self.assertEqual(app.query_one("#search").value, "q")


class TestItNeverOffersAJumpItCannotMake(UiTest):
    """Clicking a session did nothing: it runs as `claude bg-spare`, on a tty
    iTerm2 has never heard of, so there was no window to raise. ccwho already
    knew - it had asked iTerm2 for that tty and got nothing - and said neither
    that nor "not found: /dev/ttys042", which is what it did say."""

    def homeless(self):
        return row("9999aaaa-0000-4000-8000-000000009999", "busy",
                   tab_title="", tty="ttys042", windowed=False)

    async def test_enter_says_there_is_no_window(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([self.homeless()], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            header = str(app.query_one("#header").content).lower()
            self.assertIn("no window", header)
            self.assertEqual(adapter.asked, [],
                             "and it does not ask iTerm2 to do the impossible")

    async def test_it_says_where_it_runs_instead(self):
        # not a resume line: it runs, and `claude --resume` on it starts a
        # second process on one transcript (owner, 2026-10-08)
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([self.homeless()], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("no terminal app ccwho knows shows ttys042", header)
            self.assertNotIn("resume", header.lower())

    async def test_a_session_with_a_window_still_jumps(self):         # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([dict(LIVE, windowed=True)], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])

    async def test_not_knowing_still_tries(self):                     # control
        # iTerm2 shut or unscriptable: try anyway and report what comes back
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([dict(LIVE, windowed=None)], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])


class TestAFinishedTurnWithNoWindowLeavesNeedsYou(UiTest):
    """A finished turn (△) leaves NEEDS YOU when you go to it, so it has no
    [park]. One with no window stayed: the click said "has no window" and
    nothing else, and only `z` moved it (owner: a bug). You have seen its
    finished turn all the same, as on a Codex row."""

    TS = "2026-09-22T10:00:00.000Z"

    def setUp(self):
        self.marks = []
        real = ui.engine.mark_reviewed
        ui.engine.mark_reviewed = lambda sid, ts, path=None: self.marks.append((sid, ts))
        self.addCleanup(setattr, ui.engine, "mark_reviewed", real)

    def homeless(self, att):
        return row("9999aaaa-0000-4000-8000-000000009999", att, ts=self.TS,
                   tab_title="", tty="ttys042", windowed=False)

    async def attention_after_enter(self, att):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([self.homeless(att), BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertIn("no window", str(app.query_one("#header").content).lower())
            self.assertEqual(adapter.asked, [])
            return [w.row["attention"] for w in app.query(ui.Row)
                    if w.row["sessionId"] == self.homeless(att)["sessionId"]]

    async def test_it_moves_to_stopped(self):
        self.assertEqual(await self.attention_after_enter("review"), ["stopped"])
        self.assertEqual(self.marks, [(self.homeless("review")["sessionId"], self.TS)])

    async def test_a_question_with_no_window_still_needs_you(self):  # control
        # a look does not answer it: there [park] is how it leaves
        self.assertEqual(await self.attention_after_enter("asks"), ["asks"])
        self.assertEqual(self.marks, [])

    async def test_the_highlight_stays_in_needs_you(self):
        # as for any session you go to there (owner, 2026-10-08): the next one
        homeless = self.homeless("review")
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([LIVE, homeless, reviewable()], True, "12:00:00")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            needs = [r.get("sessionId") for g in app.groups() if g["heading"] == "NEEDS YOU"
                     for r in g["rows"]]
            self.assertIn(homeless["sessionId"], needs[:-1])               # control
            under = needs[needs.index(homeless["sessionId"]) + 1]
            app.selected = homeless["sessionId"]
            app.restore_selection()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            row = next(r for r in app.fleet.rows if r["sessionId"] == homeless["sessionId"])
            self.assertEqual(row["attention"], "stopped")
            self.assertEqual(app.selected_row()["sessionId"], under)

    async def test_enter_on_a_question_with_no_window_is_not_going_there(self):
        # nothing came forward, as after a failed jump: answered later from
        # elsewhere, it is a row like any other, and the highlight goes with it
        homeless = self.homeless("asks")
        app = self.app(collector=FakeCollector(
            fleet=ui.Fleet([LIVE, homeless, reviewable()], True, "12:00:00")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            app.selected = homeless["sessionId"]
            app.restore_selection()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            app.show(ui.Fleet([LIVE, dict(homeless, attention="busy"), reviewable()],
                              True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(app.selected_row()["sessionId"], homeless["sessionId"])


class TestEnterOnABackgroundSessionGivesItAWindow(UiTest):
    """The third kind: running, no window, and you want one. Enter opens a
    terminal and attaches - it never resumes, which would fork a conversation
    that is running."""

    def bg(self):
        return row("52bbbe00-ccf8-45fa-9cc8-8cda94980569", "busy",
                   tab_title="", tty="", windowed=False, kind="background")

    def fleet(self):
        return FakeCollector(fleet=ui.Fleet([self.bg()], True, "12:00:00"))

    async def test_enter_attaches_it(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=self.fleet())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            # the short id: given the full one, `claude attach` says
            # "No job matching" about this very session
            self.assertEqual(adapter.attached, ["claude attach 52bbbe00"])
            self.assertEqual(adapter.asked, [], "there is no window to focus yet")
            # its row goes along: the app it was in is looked up by its id (D6)
            self.assertEqual([r and r.get("sessionId") for r in adapter.attached_rows],
                             ["52bbbe00-ccf8-45fa-9cc8-8cda94980569"])

    async def test_it_says_so(self):
        app = self.app(collector=self.fleet())
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertIn("attach", str(app.query_one("#header").content).lower())

    async def test_a_windowed_session_still_jumps(self):              # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([dict(LIVE, windowed=True)], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])
            self.assertEqual(adapter.attached, [])

    def test_the_adapter_builds_one_window_running_that_command(self):
        ran = []
        adapter = ui.Adapter()
        real = ui.subprocess.run
        ui.subprocess.run = lambda cmd, **k: ran.append(cmd) or type(
            "D", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
        try:
            adapter.attach("claude attach abc")
        finally:
            ui.subprocess.run = real
        script = " ".join(" ".join(c) for c in ran)
        self.assertIn("create window", script)
        self.assertIn("claude attach abc", script)


class TestYouCanSeeWhichRowIsBeingOpened(UiTest):
    """Pressing Enter sends the work to another program - iTerm2, or a new
    window running `claude attach` - and that can take a moment. The list said
    so in one word at the end of the header, which is not where you are
    looking: you are looking at the row you just acted on."""

    async def test_the_row_is_marked_while_it_is_being_opened(self):
        adapter = FakeAdapter(hang=True)          # iTerm2 taking its time
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            target = app.selected
            await pilot.press("enter")
            await pilot.pause()
            acting = [w.row["sessionId"] for w in app.query(ui.Row)
                      if w.has_class("acting")]
            self.assertEqual(acting, [target])

    async def test_it_blinks_rather_than_sitting_there(self):
        adapter = FakeAdapter(hang=True)
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            row = [w for w in app.query(ui.Row) if w.has_class("acting")][0]
            # no await in here: the app's own timer blinks it too, and one that
            # fired in a pause put the mark back before the look
            seen = [row.has_class("pulse")]
            for _ in range(2):
                app.pulse()
                seen.append(row.has_class("pulse"))
            self.assertEqual(seen, [seen[0], not seen[0], seen[0]],
                             "a mark that never changes is easy to miss")

    async def test_it_blinks_by_itself(self):
        adapter = FakeAdapter(hang=True)
        app = self.app(adapter=adapter)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            row = [w for w in app.query(ui.Row) if w.has_class("acting")][0]
            first, end = row.has_class("pulse"), time.monotonic() + 20
            while row.has_class("pulse") == first and time.monotonic() < end:
                await asyncio.sleep(0.01)
            self.assertNotEqual(row.has_class("pulse"), first, "nothing blinks it")

    async def test_the_mark_goes_when_the_window_is_open(self):
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual([w for w in app.query(ui.Row)
                              if w.has_class("acting")], [],
                             "it is open: stop saying it is opening")

    async def test_nothing_is_marked_when_nothing_is_happening(self):  # control
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual([w for w in app.query(ui.Row)
                              if w.has_class("acting")], [])

    async def test_the_mark_survives_a_refresh(self):
        adapter = FakeAdapter(hang=True)
        collector = FakeCollector()
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause()
            target = app.selected
            await pilot.press("enter")
            await pilot.pause()
            collector.fleet_value = ui.Fleet([dict(LIVE, recap="moved on"), BUSY],
                                             True, "12:00:05")
            app.collect()
            await pilot.pause()
            await pilot.pause()
            acting = [w.row["sessionId"] for w in app.query(ui.Row)
                      if w.has_class("acting")]
            self.assertEqual(acting, [target], "a scan must not clear it")

    async def test_a_background_session_being_attached_is_marked_too(self):
        adapter = FakeAdapter(hang=True)
        bg = row("52bbbe00-ccf8-45fa-9cc8-8cda94980569", "busy", tab_title="",
                 tty="", windowed=False, kind="background")
        app = self.app(adapter=adapter, collector=FakeCollector(
            fleet=ui.Fleet([bg], True, "12:00:00")))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual([w.row["sessionId"] for w in app.query(ui.Row)
                              if w.has_class("acting")], [bg["sessionId"]])


class TestTheListReloadsThroughTheOneRoutine(unittest.TestCase):
    """The hotkey window stays open for days and re-reads its rules through
    engine.reload_all, the one routine. It used to keep its own copy of the
    module list, and that copy did not put the working modules back when a new
    file raised half way: the window then ran rules that were neither version."""

    def reload(self):
        c = ui.Collector()
        c.reload()
        return c

    def test_every_rule_module_is_re_read(self):
        for mod, handle in (("ccwho_brief", "brief"), ("ccwho_index", "ccwho_index"),
                            ("ccwho_procs", "procs"), ("ccwho_terms", "terms")):
            with self.subTest(module=mod):
                m = __import__(mod)
                path = m.__file__
                original = open(path).read()
                try:
                    with open(path, "w") as fh:
                        fh.write(original + "\n\ndef _hot_probe():\n    return 1\n")
                    self.reload()
                    self.assertTrue(hasattr(getattr(ui.engine, handle), "_hot_probe"),
                                    f"the list still runs the old {mod}")
                finally:
                    with open(path, "w") as fh:
                        fh.write(original)
                    self.reload()

    def test_a_half_raising_edit_leaves_the_old_rules_working(self):
        # A guard, not a fix: this passed before the shared routine too, because a
        # candidate that raises is never swapped in. It pins that the shared
        # routine keeps it that way for the list as well as the watch.
        import ccwho_brief
        path = ccwho_brief.__file__
        original = open(path).read()
        try:
            with open(path, "w") as fh:
                fh.write(original.replace(
                    'MAX_PROGRESS = 5', 'MAX_PROGRESS = 5\nLOW_SIGNAL = set()\n'
                    'raise RuntimeError("boom")'))
            c = self.reload()
            self.assertTrue(c.reload_error, "the error has to reach the header")
            self.assertTrue(ui.engine.brief.LOW_SIGNAL,
                            "the half-applied edit must not become the live rule set")
        finally:
            with open(path, "w") as fh:
                fh.write(original)
            self.reload()

    def test_a_good_edit_is_not_reported_as_an_error(self):             # control
        c = self.reload()
        self.assertEqual(c.reload_error, "")


# ---------------------------------------------------------------- slice 2b
# What agents started, in the list: one dim line under the header, the ports on
# each row, one collapsed line at the bottom, and `p` for the whole list. NEEDS
# YOU still owns the screen (DX D9).

PROCS = {"ports_ok": True, "procs_ok": True, "sessions_ok": True,
         "agent_ports": [{"port": 3000, "pid": 12, "who": "webshop"},
                         {"port": 8080, "pid": 20, "who": "left behind"}],
         "by_session": {LIVE["sessionId"]: [
             {"pid": 12, "ports": [3000], "command": "vite --port 3000", "helper": False,
              "orphan": False, "harness": "claude", "session": LIVE["sessionId"]}]},
         "left_behind": [{"pid": 20, "ports": [8080], "command": "next-server",
                          "helper": False, "orphan": True, "harness": "claude",
                          "session": "dddd"}],
         "codex": [], "unsure": []}
HOLDING = dict(LIVE, ports=[3000], procs=1)


def with_procs(procs=PROCS, rows=(HOLDING, BUSY)):
    return FakeCollector(fleet=ui.Fleet(list(rows), True, "12:00:00", procs=procs))


class TestTheListSaysWhatAgentsHold(UiTest):
    async def test_one_dim_line_under_the_header(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            line = app.query_one("#ports")
            self.assertTrue(line.display)
            self.assertIn("agents hold :3000 webshop", str(line.content))

    async def test_no_ports_no_line(self):                               # control
        app = self.app(collector=with_procs(dict(PROCS, agent_ports=[], left_behind=[])))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#ports").display)
            self.assertFalse(app.query_one("#procline").display)

    async def test_the_row_shows_its_ports(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            row = [w for w in app.rows_on_screen()
                   if w.row["sessionId"] == LIVE["sessionId"]][0]
            self.assertIn(":3000", row.painted)

    async def test_left_behind_is_one_line_at_the_bottom(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            line = app.query_one("#procline")
            self.assertTrue(line.display)
            self.assertEqual(str(line.content), "left behind: 1 process, 1 port · p to see")

    async def test_p_shows_every_process_and_escape_goes_back(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertTrue(app.query_one("#detail").display)
            text = str(app.query_one("#brief").content)
            for want in ("vite --port 3000", "LEFT BEHIND", "next-server", ":8080"):
                self.assertIn(want, text)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one("#detail").display)
            self.assertTrue(isinstance(app.focused, ui.Row))

    async def test_the_brief_lists_the_sessions_processes(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            text = str(app.query_one("#brief").content)
            self.assertIn("vite --port 3000", text)
            self.assertIn("Shall I land it?", text)                     # still the brief

    async def test_a_port_search_finds_the_row(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash")
            for ch in ":3000":
                await pilot.press(ch)
            await pilot.pause()
            text = self.screen_text(app)
            self.assertIn("Issue 204", text)
            self.assertNotIn("Release queue", text)

    async def test_the_old_fleet_shape_still_works(self):                # compat
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE, BUSY], True, "12:00:00")))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertTrue(app.rows_on_screen())


class TestTheCollectorPassesWhatAgentsStarted(unittest.TestCase):
    def test_the_fleet_carries_collects_second_answer(self):
        real_collect, real_reload = ui.engine.collect, ui.engine.reload_all
        ui.engine.collect = lambda cache=None, status=None: (
            [dict(LIVE)], PROCS) if status.update(source_ok=True) is None else None
        ui.engine.reload_all = lambda engine: None
        try:
            fleet = ui.Collector().fleet()
        finally:
            ui.engine.collect, ui.engine.reload_all = real_collect, real_reload
        self.assertEqual(fleet.procs, PROCS)
        self.assertIs(ui.Fleet([], True, "").procs.get("collected"), False)  # control: not yet


class TestTheProcessScreenReview(UiTest):
    """Review of slice 2b: the pane follows refreshes, unknown is not none, the
    keys on the process screen do not move a selection you cannot see."""

    async def test_a_refresh_repaints_the_open_process_screen(self):
        collector = with_procs()
        app = self.app(collector=collector)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertIn("next-server", str(app.query_one("#brief").content))
            # one refresh with the pane open settles the list at its new width:
            # the next one keeps the rows and takes the cheap path
            app.show(ui.Fleet([HOLDING, BUSY], True, "12:00:03", procs=PROCS))
            await pilot.pause()
            app.show(ui.Fleet([HOLDING, BUSY], True, "12:00:05",
                              procs=dict(PROCS, left_behind=[])))
            await pilot.pause()
            text = str(app.query_one("#brief").content)
            self.assertNotIn("next-server", text)
            self.assertIn("vite --port 3000", text)                         # control

    async def test_a_refresh_repaints_the_briefs_processes(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIn("vite --port 3000", str(app.query_one("#brief").content))
            app.show(ui.Fleet([HOLDING, BUSY], True, "12:00:03", procs=PROCS))
            await pilot.pause()
            app.show(ui.Fleet([HOLDING, BUSY], True, "12:00:05",
                              procs=dict(PROCS, by_session={})))
            await pilot.pause()
            self.assertNotIn("vite --port 3000", str(app.query_one("#brief").content))

    async def test_not_collected_is_not_no_processes(self):
        for fleet in (ui.Fleet([LIVE, BUSY], True, "12:00:00"),
                      ui.Fleet([], False, "", "could not read the fleet: boom")):
            with self.subTest(error=fleet.error):
                app = self.app(collector=FakeCollector(fleet=fleet))
                async with app.run_test(size=(160, 40)) as pilot:
                    await pilot.pause()
                    await pilot.press("p")
                    await pilot.pause()
                    text = str(app.query_one("#brief").content)
                    self.assertNotIn("no processes", text)
                    self.assertIn("unknown", text)

    async def test_an_empty_valid_answer_is_no_processes(self):          # control
        empty = dict(PROCS, by_session={}, left_behind=[], agent_ports=[])
        app = self.app(collector=with_procs(empty))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertIn("no processes started by agents",
                          str(app.query_one("#brief").content))

    async def test_keys_on_the_process_screen_do_not_move_the_selection(self):
        app = self.app(collector=with_procs())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            before = app.selected
            await pilot.press("p")
            await pilot.pause()
            await pilot.press("j")
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.selected, before)

    async def test_keys_on_the_brief_still_move_it(self):                # control
        app = self.app(collector=with_procs())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            before = app.selected
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("j")
            await pilot.pause()
            self.assertNotEqual(app.selected, before)

    async def test_bad_process_data_never_takes_the_list_down(self):
        # a shape the engine itself cannot read: the UI still stands
        bad = dict(PROCS, left_behind="not a list", agent_ports=[{"port": 3000, "pid": 1}],
                   codex=[{"ports": [], "command": "y"}])
        app = self.app(collector=with_procs(bad))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertIsNone(app.return_code)
            self.assertTrue(app.rows_on_screen())

    async def test_the_lines_stay_one_line(self):
        long_who = [{"port": 3000 + i, "pid": i, "who": "project\nwith a newline"}
                    for i in range(12)]
        procs = dict(PROCS, agent_ports=long_who,
                     left_behind=PROCS["left_behind"] * 12,
                     codex=[dict(PROCS["left_behind"][0], harness="codex")])
        for width in (40, 60, 200):
            with self.subTest(width=width):
                app = self.app(collector=with_procs(procs))
                async with app.run_test(size=(width, 30)) as pilot:
                    await pilot.pause()
                    self.assertLessEqual(app.query_one("#ports").size.height, 1)
                    self.assertLessEqual(app.query_one("#procline").size.height, 2)
                    for line in str(app.query_one("#procline").content).splitlines():
                        self.assertLessEqual(len(line), width - 2)

    async def test_the_process_screen_fits_its_pane(self):
        # enough processes to scroll: the scrollbar takes a cell of the pane
        from rich.cells import cell_len
        long = dict(PROCS, left_behind=[dict(PROCS["left_behind"][0], pid=100 + i,
                                             command="node " + "x" * 200 + ".js")
                                        for i in range(80)])
        for width in (140, 160, 80):
            with self.subTest(width=width):
                app = self.app(collector=with_procs(long))
                async with app.run_test(size=(width, 40)) as pilot:
                    await pilot.pause()
                    await pilot.press("p")
                    await pilot.pause()
                    box = app.query_one("#brief")
                    for line in str(box.content).splitlines():
                        self.assertLessEqual(cell_len(line), box.content_size.width)


STUCK = row("cccc3333-0000-4000-8000-000000000003", "stuck", status="busy", pid=73787,
            title="Env-config", tab_title="✳ Env-config (claude)",
            dead_loops=[{"pid": 86246, "tasks": ["bq4mx7n2t"]}])


class TestKillingAStuckLoop(UiTest):
    """A loop that can never end is killed from the list: a click on its
    button, or `x` then `l`, opens the kill dialog about it alone (design review
    2026-09-29, decisions 1, 2, 6), and `y` there kills it - a kill is not
    undone, so the dialog asks first. The row's other clicks still go to the
    session."""

    def setUp(self):
        self.collector = FakeCollector(fleet=ui.Fleet([LIVE, STUCK], True, "12:00:00"))
        self.adapter = FakeAdapter()

    def stuck_row(self, app):
        return [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]

    def kill_offset(self, widget):
        """Where the button is drawn, in the row's own coordinates."""
        text = "".join(t for t, _ in widget.spans())
        line = text.split("\n")[1]
        # the row's left border and padding come before its text; one column in
        return (line.index(ui.engine.UI_KILL) + 2 + 1, 1)

    def boxed(self, app):
        return isinstance(app.screen, ui.ChoiceBox)

    def asked(self, app):
        return isinstance(app.screen, ui.KillBox)

    def said(self, app):
        return str(app.screen.query_one("#killbody").content) if self.asked(app) else app.status

    async def test_the_stuck_row_has_its_own_heading(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            text = self.screen_text(app)
            self.assertIn("STUCK", text)
            self.assertIn(ui.engine.UI_KILL, text)

    async def test_x_only_asks(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x")
            await pilot.pause()
            self.assertIsNone(self.collector.killed)
            self.assertTrue(self.boxed(app))
            text = "\n".join(str(w.content) for w in app.screen.query("Static"))
            self.assertIn("l  kill stuck loop 86246", text)
            self.assertIn("the session keeps running", text)

    async def test_l_in_the_box_asks_and_y_kills_it(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "l")
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)
            self.assertTrue(self.asked(app))
            await pilot.press("y")
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            self.assertEqual(self.collector.killed, [STUCK["sessionId"]])

    async def test_escape_kills_nothing(self):                           # control
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "escape")
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)
            self.assertFalse(self.boxed(app))

    async def test_x_on_a_row_with_no_dead_loop_does_nothing(self):      # control
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("x", "l", "y")
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)

    async def test_mid_turn_or_a_program_offers_no_loop_kill(self):
        # mid-turn the agent may be about to deal with the loop itself; a
        # program's row is no more a kill than a busy one of yours
        for attention in ("busy", "program"):
            with self.subTest(attention=attention):
                row = dict(STUCK, attention=attention)
                collector = FakeCollector(fleet=ui.Fleet([LIVE, row], True, "12:00:00"))
                app = self.app(collector=collector, adapter=self.adapter)
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    await pilot.press("j", "x")
                    await pilot.pause()
                    self.assertFalse(self.boxed(app), "nothing to offer: no box")
                    await pilot.press("l", "y")
                    await pilot.pause(0.2)
                    self.assertIsNone(collector.killed)

    async def test_a_row_that_became_a_program_is_not_killed(self):
        # the row changes in place, so it is a copy: STUCK is shared by every test
        collector = FakeCollector(fleet=ui.Fleet([LIVE, dict(STUCK)], True, "12:00:00"))
        app = self.app(collector=collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "l")
            await pilot.pause()
            for r in app.fleet.rows:
                if r["sessionId"] == STUCK["sessionId"]:
                    r["attention"] = "program"
            await pilot.press("y")
            await pilot.pause(0.2)
            self.assertIsNone(collector.killed)
            self.assertIn("nothing killed", self.said(app))

    async def test_one_click_on_the_kill_only_asks_and_does_not_go(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            w = self.stuck_row(app)
            await pilot.click(w, offset=self.kill_offset(w))
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)
            self.assertEqual(self.adapter.asked, [])
            self.assertTrue(self.asked(app))

    async def test_the_click_then_y_kills_it(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            w = self.stuck_row(app)
            await pilot.click(w, offset=self.kill_offset(w))
            await pilot.pause()
            await pilot.press("y")
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            self.assertEqual(self.collector.killed, [STUCK["sessionId"]])
            self.assertEqual(self.adapter.asked, [])

    async def test_x_on_the_process_screen_does_nothing(self):
        # that screen is not about the selected row: you cannot see what x hits
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "p", "x", "l", "y")
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)
            self.assertFalse(self.boxed(app))
            self.assertFalse(self.asked(app))

    async def test_a_click_on_the_kill_with_the_process_screen_open_says_why(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(180, 30)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            w = self.stuck_row(app)
            await pilot.click(w, offset=self.kill_offset(w))
            await pilot.pause(0.2)
            self.assertFalse(self.boxed(app))
            self.assertFalse(self.asked(app))
            self.assertIsNone(self.collector.killed)
            self.assertIn("Esc for the list", app.status)

    async def test_a_refresh_while_asked_keeps_the_kill(self):          # control
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "l")
            await pilot.pause()
            app.show(ui.Fleet([LIVE, STUCK], True, "12:00:05"))
            await pilot.pause()
            await pilot.press("y")
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            self.assertEqual(self.collector.killed, [STUCK["sessionId"]])

    async def test_a_refresh_with_other_loops_kills_nothing(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "l")
            await pilot.pause()
            moved = dict(STUCK, dead_loops=[{"pid": 99999, "tasks": ["b9"]}])
            app.show(ui.Fleet([LIVE, moved], True, "12:00:05"))
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause(0.2)
            self.assertIsNone(self.collector.killed)
            self.assertIn("nothing killed", self.said(app))

    async def test_what_the_kill_did_stays_in_the_box(self):
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j", "x", "l", "y")
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)
            self.assertTrue(self.asked(app), "the result waits for you to close it")
            self.assertIn("killed loop 86246", self.said(app))

    async def test_a_click_on_the_name_still_goes(self):                 # control
        app = self.app(collector=self.collector, adapter=self.adapter)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.click(self.stuck_row(app), offset=(20, 0))
            await pilot.pause(0.2)
            self.assertEqual(self.adapter.asked, [STUCK["sessionId"]])
            self.assertIsNone(self.collector.killed)



class TestTheButtonHasNoUnderline(unittest.TestCase):
    """The owner decided against underlines (design review 2026-09-29, decision
    4): brackets and bold say it is a button, the hover lights it."""

    def test_bold_and_no_underline(self):
        self.assertNotIn("underline", ui.ROLE_STYLE["action"])
        self.assertIn("bold", ui.ROLE_STYLE["action"])


class TestTheCollectorKillsOnlyThatSessionsLoops(unittest.TestCase):
    """What the kill did, one line per outcome, each pid named - and every
    outcome that applies, not the first (review round 2 of that change)."""

    def kill(self, killed, report_says=None, row=STUCK):
        real = ui.engine.kill_dead_loops
        asked = []

        def fake(session_pid, pids, started=None, report=None, cache=None):
            asked.append((session_pid, pids))
            report.update(report_says or {})
            return killed
        ui.engine.kill_dead_loops = fake
        try:
            said = ui.Collector().kill_loops(row)
        finally:
            ui.engine.kill_dead_loops = real
        return asked, said

    def said_when(self, report_says, killed=()):
        return "\n".join(self.kill(list(killed), report_says)[1])

    def test_the_session_and_its_loops_are_passed(self):
        asked, said = self.kill([86246])
        self.assertEqual(asked, [(73787, [86246])])
        self.assertEqual(said, ["killed loop 86246"])

    def test_nothing_killed_says_so(self):                               # control
        _, said = self.kill([])
        self.assertNotIn("killed loop", "\n".join(said))

    def test_a_loop_that_still_runs_is_not_called_not_stuck(self):
        said = self.said_when({"unconfirmed": [86246]})
        self.assertNotIn("no loop there is stuck", said)
        self.assertIn("86246 still runs", said)

    def test_an_unread_ps_is_not_called_not_stuck(self):
        said = self.said_when({"unread": True})
        self.assertNotIn("no loop there is stuck", said)
        self.assertIn("could not read", said)

    def test_a_loop_that_could_not_be_signalled_says_so(self):
        said = self.said_when({"failed": [86246]})
        self.assertNotIn("no loop there is stuck", said)
        self.assertIn("could not signal 86246", said)

    def test_a_mixed_result_names_what_was_not_killed(self):
        said = self.said_when({"failed": [86247]}, killed=[86246])
        self.assertIn("killed loop 86246", said)
        self.assertIn("could not signal 86247", said)

    def test_every_outcome_that_applies_is_said(self):
        said = self.said_when({"failed": [86246], "unread": True, "unconfirmed": [86247]})
        self.assertIn("could not signal 86246", said)
        self.assertIn("could not read", said)
        self.assertIn("86247 still runs", said)

    def test_what_the_kill_saw_reaches_the_next_scan(self):
        # its new sample of a reader is the list's newest verdict (review 2) -
        # handed over: the kill runs in its own thread, beside a scan that may
        # be walking the cache, so the scan's own thread takes it (review 3)
        real_kill, real_collect = ui.engine.kill_dead_loops, ui.engine.collect
        collector = ui.Collector()
        collector.reload = lambda: None
        collector.cache["_stacks"] = {"k": [True, 1.0]}

        def kill(session_pid, pids, started=None, report=None, cache=None):
            cache.setdefault("_stacks", {})["k"] = [False, 2.0]
            cache["_verdicts_new"] = True
            return []
        seen = []

        def collect(cache=None, status=None):
            seen.append((dict(cache.get("_stacks") or {}), cache.get("_verdicts_new")))
            status["source_ok"] = True
            return [], 0
        ui.engine.kill_dead_loops, ui.engine.collect = kill, collect
        try:
            collector.kill_loops(STUCK)
            self.assertEqual(collector.cache, {"_stacks": {"k": [True, 1.0]}},
                             "the kill does not write the cache a scan walks")
            collector.fleet()
            collector.cache["_stacks"]["k"] = [True, 3.0]      # a newer scan's own look
            collector.fleet()
        finally:
            ui.engine.kill_dead_loops, ui.engine.collect = real_kill, real_collect
        self.assertEqual(seen[0], ({"k": [False, 2.0]}, True))
        self.assertEqual(seen[1][0], {"k": [True, 3.0]}, "never over a newer look")
        self.assertEqual(collector.learned, [], "handed over once: the queue does not grow")

    def test_an_engine_of_before_still_kills(self):
        # a hot reload onto an older engine, whose kill takes no cache: the kill
        # still runs, once, and nothing is handed over (review 4)
        real, calls = ui.engine.kill_dead_loops, []

        def before(session_pid, pids, ps=None, read=None, kill=None, matches=None, unix=None,
                   own=None, started=None, starts=None, report=None):
            calls.append(pids)
            return list(pids)
        ui.engine.kill_dead_loops = before
        collector = ui.Collector()
        try:
            said = collector.kill_loops(STUCK)
        finally:
            ui.engine.kill_dead_loops = real
        self.assertEqual((calls, collector.learned), ([[86246]], []))
        self.assertEqual(said, ["killed loop 86246"])

    def test_a_loop_that_is_gone_is_still_not_stuck(self):             # control
        self.assertEqual(self.kill([], {})[1], ["nothing killed: no loop there is stuck any more"])

    def test_a_readers_task_says_it_was_stopped(self):
        row = dict(STUCK, dead_loops=[{"pid": 54329, "kind": "reader", "program": "cat",
                                       "root": 86083, "start": "Sat Sep 26 15:12:13 2026"}])
        real, asked = ui.engine.kill_dead_loops, []

        def fake(session_pid, pids, started=None, report=None, cache=None):
            asked.append(started)
            report["spared"] = [54332]
            return [54329]
        ui.engine.kill_dead_loops = fake
        try:
            said = ui.Collector().kill_loops(row)
        finally:
            ui.engine.kill_dead_loops = real
        # the start it was listed with: a new cat on that pid is not killed
        self.assertEqual(asked, [{54329: "Sat Sep 26 15:12:13 2026"}])
        self.assertEqual(said, ["stopped the task of cat 54329", "spared the agent 54332"])


class TestTheProcessScreenVerify(UiTest):
    """Verification review of slice 2b's fixes."""

    async def test_enter_on_the_process_screen_goes_nowhere(self):
        # #2: it went to a session the screen did not show
        adapter = FakeAdapter()
        app = self.app(collector=with_procs(), adapter=adapter)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [])

    async def test_enter_on_the_brief_still_goes(self):                  # control
        adapter = FakeAdapter()
        app = self.app(collector=with_procs(), adapter=adapter)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])

    async def test_a_new_mode_starts_at_the_top(self):
        # #5: the brief opened scrolled down by what the process screen had scrolled
        many = dict(PROCS, left_behind=[dict(PROCS["left_behind"][0], pid=100 + i)
                                        for i in range(80)])
        app = self.app(collector=with_procs(many))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            for _ in range(30):             # the keys are in the processes: down them
                await pilot.press("j")
            await pilot.pause()
            self.assertGreater(app.query_one("#detail").scroll_y, 0)            # control
            # → now takes the keys into the process screen (as into the brief);
            # the brief is Esc, then →
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertEqual(app.detail_mode, "brief")
            self.assertEqual(app.query_one("#detail").scroll_y, 0)

    async def test_unknown_processes_are_said_in_the_brief(self):
        app = self.app(collector=with_procs(dict(PROCS, procs_ok=False)))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIn("unknown", str(app.query_one("#brief").content))


class TestTheProcessScreenRound3(UiTest):
    """Third review of slice 2b's fixes."""

    async def test_no_false_alarm_before_the_first_collect(self):
        # #1: the panel said "processes unknown" on every start
        class Slow(FakeCollector):
            def fleet(self):
                import time
                time.sleep(2)
                return super().fleet()
        app = self.app(collector=Slow())
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause(0.3)
            self.assertFalse(app.query_one("#ports").display)

    async def test_a_scan_that_failed_says_so_on_p(self):                # control
        app = self.app(collector=with_procs(dict(PROCS, procs_ok=False)))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            self.assertIn("unknown", str(app.query_one("#ports").content))

    async def test_enter_on_the_process_screen_leaves_a_running_jump_alone(self):
        # #4: it cleared the "opening..." of a jump still under way
        app = self.app(collector=with_procs(), adapter=FakeAdapter(hang=True))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            acting = app.acting
            self.assertTrue(acting)                                             # control
            await pilot.press("p")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.acting, acting)

    async def test_wide_enter_goes_to_the_row_beside_the_screen(self):
        # #5: at wide widths the list and its highlight are on screen
        adapter = FakeAdapter()
        app = self.app(collector=with_procs(), adapter=adapter)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            # `p` puts the keys in the process screen: Enter there copies the pid
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual((adapter.asked, adapter.copied), ([], ["12"]))
            # Esc gives them back to the list: Enter goes to the row
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [LIVE["sessionId"]])

    async def test_another_session_starts_at_the_top_of_its_brief(self):
        # #7: moving to another session kept the last one's scroll
        long = dict(FakeCollector().brief_value, progress=[f"Bash: step {i}" for i in range(80)])
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([LIVE, BUSY], True, "12:00:00"),
                                               brief=long))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.query_one("#detail").scroll_to(y=10, animate=False)
            await pilot.pause()
            app.show(ui.Fleet([LIVE, BUSY], True, "12:00:05"))
            await pilot.pause()
            self.assertGreater(app.query_one("#detail").scroll_y, 0)            # control: same session
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app.query_one("#detail").scroll_y, 0)

    def test_cells_agree_with_rich(self):
        # #6: the screen is drawn by Rich; a row counted any other way overflows
        from rich.cells import cell_len
        import ccwho_engine as engine
        for s in ("✳️ x", "⚠️ warn", "👨‍👩‍👧 family", "👍🏽 ok", "1️⃣ one", "🇩🇪 de",
                  "修复登录页面", "a\tb", "\U0001FAE9 new", "plain ascii"):
            with self.subTest(s=s):
                self.assertEqual(engine._cells(s), cell_len(s))


class TestAClickStillGoesThere(UiTest):
    async def test_a_click_on_a_row_goes_with_the_process_screen_open(self):
        adapter = FakeAdapter()
        app = self.app(collector=with_procs(), adapter=adapter)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            row = [w for w in app.rows_on_screen()
                   if w.row["sessionId"] == BUSY["sessionId"]][0]
            await pilot.click(row)
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [BUSY["sessionId"]])


class TestTheKillButtonOnAScrollingList(UiTest):
    """The list's scrollbar takes cells from every row. Laid out wider than its
    content, a full second line lost its end - `[kill` with `loop]` cut away -
    and the blank cells where it had been still armed a kill."""

    FILLERS = [row(f"ffff{i:04d}-0000-4000-8000-000000000000", "busy", title=f"filler {i}")
               for i in range(30)]

    def stuck(self, recap):
        return dict(STUCK, recap=recap, recap_age="3h")

    def button(self, widget):
        """The cells [kill loop] is drawn in, in the row's own coordinates."""
        from rich.cells import cell_len
        _, second = widget.spans_lines()
        col = 0
        for text, role in second:
            if role == "action":
                return col, cell_len(text)
            col += cell_len(text)
        return None, 0

    async def check(self, recap, size=(120, 30), detail=False):
        collector = FakeCollector(fleet=ui.Fleet([self.stuck(recap)] + self.FILLERS, True, "12:00:00"))
        app = self.app(collector=collector, adapter=FakeAdapter())
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            self.assertTrue(app.query_one("#list").scrollbars_enabled[0], "the list scrolls")
            if detail:
                # wide, the brief takes 38%: the list narrows with no refresh
                await pilot.press("right")
                await pilot.pause()
                await self.assert_button(app, pilot)
                await pilot.press("left")
                await pilot.pause()
            await self.assert_button(app, pilot)

    async def assert_button(self, app, pilot):
        from rich.cells import cell_len
        if True:
            widget = [w for w in app.query(ui.Row) if w.row["sessionId"] == STUCK["sessionId"]][0]
            # what is PAINTED is laid out at the width it is drawn in, whole
            painted = widget.painted.split("\n")[1]
            self.assertLessEqual(cell_len(painted), widget.content_region.width)
            self.assertIn(ui.engine.UI_KILL, painted)
            col, width = self.button(widget)
            self.assertEqual(width, cell_len(ui.engine.UI_KILL))
            gutter = widget.content_region.x - widget.region.x
            async def screen_is(boxed, tries=40):
                # a loaded machine can take more than one frame to push a screen
                for _ in range(tries):
                    if isinstance(app.screen, ui.KillBox) == boxed:
                        return True
                    await pilot.pause(0.05)
                return False
            # every cell names the kill; the ends are clicked for real (a box
            # each is slow: all of them ran close to the 30 s kill)
            for cell in range(width):
                self.assertEqual(widget.action_at(col + cell, 1), "kill", f"cell {cell}")
            self.assertNotEqual(widget.action_at(col + width, 1), "kill")          # control
            for cell in (0, width - 1):
                await pilot.click(widget, offset=(gutter + col + cell, 1))
                self.assertTrue(await screen_is(True), f"cell {cell} of the button asks")
                await pilot.press("escape")
                self.assertTrue(await screen_is(False))
            await pilot.click(widget, offset=(gutter + col + width, 1))           # control
            self.assertFalse(await screen_is(True, tries=10), "past the button: no box")

    async def test_an_ascii_recap(self):
        await self.check("Goal was moving the smaller files into PHOTO; " * 6)

    async def test_a_cjk_recap(self):
        # an odd width: at an even one a double-width cut leaves a spare cell and
        # the old layout happened to fit (this test was green without the fix)
        await self.check("把持久化文件移到状态目录并验证每一个游标的恢复路径都能工作" * 3,
                         size=(121, 30))

    async def test_the_brief_opening_narrows_the_row(self):
        await self.check("Goal was moving the smaller files into PHOTO; " * 6,
                         size=(160, 30), detail=True)


# ------------------------------------------------------------------ usage
NOW = 1790340000.0


def usage_snap(two=True):
    import ccwho_usage as usage
    login = {"id": "login:a", "kind": "login", "email": "taylor@example.com", "brand": "ant",
             "label": "", "sessions": 1, "age": 5,
             "five_hour": {"state": "ok", "pct": 42, "resets_at": NOW + 7200, "age": 5},
             "seven_day": None}
    token = {"id": "token:1a2b3c4d", "kind": "token", "email": "", "brand": "ant",
             "label": "", "sessions": 1, "age": 5,
             "five_hour": {"state": "ok", "pct": 67, "resets_at": NOW + 9000, "age": 5},
             "seven_day": None}
    rows = [login, token] if two else [login]
    names = usage.short_names(rows, {})
    sessions = {LIVE["sessionId"]: "login:a"}
    if two:
        sessions[BUSY["sessionId"]] = "token:1a2b3c4d"
    return {"state": "ok", "accounts": usage.ordered(rows, names), "names": names,
            "sessions": sessions, "now": NOW}


class TestTheCollectorAsksForCodexUsage(unittest.TestCase):
    """The list hands the usage read its fleet's open Codex threads: a resumed
    thread's rollout, in an old folder, is found by its id."""

    def test_the_open_threads_go_to_the_usage_read(self):
        import ccwho as runner
        seen = []
        real = runner.usage_snapshot
        runner.usage_snapshot = (lambda rows, *a, **kw:
                                 seen.append(kw.get("codex_threads")) or {"state": "ok"})
        self.addCleanup(setattr, runner, "usage_snapshot", real)
        c = ui.Collector()
        c.usage([], {"codex_threads": [{"thread": "x"}, {"name": "no id"}, None]})
        c.usage([], {"codex_threads": []})
        c.usage([], None)
        self.assertEqual(seen, [["x"], [], []])


class TestUsageLine(UiTest):
    def app_with(self, snap):
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage=snap)
        return self.app(collector=FakeCollector(fleet=fleet))

    def usage_text(self, app):
        return app.query_one("#usage").render()

    async def test_the_line_is_under_the_header(self):
        app = self.app_with(usage_snap())
        async with app.run_test() as pilot:
            await pilot.pause()
            widget = app.query_one("#usage")
            self.assertTrue(widget.display)
            self.assertIn("usage  ant:taylor 5h 42%", str(self.usage_text(app)))
            ids = [w.id for w in app.screen.children]
            self.assertLess(ids.index("header"), ids.index("usage"))
            self.assertLess(ids.index("usage"), ids.index("ports"))

    async def test_off_means_no_line(self):
        app = self.app_with({"state": "off"})
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#usage").display)

    async def test_no_usage_collected_means_no_line(self):                # control
        app = self.app_with(None)
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#usage").display)

    def bright(self, app):
        """The characters no dim span covers: plain text has no span at all."""
        text = self.usage_text(app)
        dim = set()
        for s in text.spans:
            if "dim" in str(s.style):
                dim.update(range(s.start, s.end))
        return "".join(c for i, c in enumerate(text.plain) if i not in dim)

    async def test_the_selected_rows_account_is_bright_and_follows_the_cursor(self):
        app = self.app_with(usage_snap())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected = LIVE["sessionId"]
            app.mark_selected()
            await pilot.pause()
            self.assertIn("taylor", self.bright(app))
            self.assertNotIn("1a2b", self.bright(app))
            app.selected = BUSY["sessionId"]
            app.mark_selected()
            await pilot.pause()
            self.assertIn("1a2b", self.bright(app))
            self.assertNotIn("taylor", self.bright(app))

    async def test_rows_carry_the_account_tag_with_two_accounts(self):
        app = self.app_with(usage_snap())
        async with app.run_test() as pilot:
            await pilot.pause()
            words = {w.row["sessionId"]: w.words(w.width) for w in app.query(ui.Row)}
            self.assertIn(" · ant:taylor", words[LIVE["sessionId"]].split("\n")[0])
            self.assertIn(" · ant:1a2b", words[BUSY["sessionId"]].split("\n")[0])

    async def test_one_account_no_tag(self):
        plain = self.app_with(None)
        async with plain.run_test() as pilot:
            await pilot.pause()
            before = sorted(w.words(w.width) for w in plain.query(ui.Row))
        app = self.app_with(usage_snap(two=False))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(sorted(w.words(w.width) for w in app.query(ui.Row)), before)

    async def test_a_broken_snapshot_says_unknown_and_keeps_the_rows(self):
        app = self.app_with({"state": "ok", "accounts": [{"id": 3}]})
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIn("usage  unknown", str(self.usage_text(app)))
            self.assertEqual(len(list(app.query(ui.Row))), 2)


class TestTheCollectorReadsUsage(unittest.TestCase):
    def collect(self, snapshot, procs=None):
        import ccwho as runner
        real = (ui.engine.collect, runner.usage_snapshot)
        procs = {"collected": True} if procs is None else procs
        ui.engine.collect = lambda cache=None, status=None: (
            status.update(source_ok=True) or ([LIVE], procs))
        runner.usage_snapshot = snapshot
        try:
            c = ui.Collector()
            c.reload = lambda: None
            c.secure_input = lambda: ""
            return c.fleet()
        finally:
            ui.engine.collect, runner.usage_snapshot = real

    def test_the_fleet_carries_the_snapshot(self):
        fleet = self.collect(lambda rows, codex_threads=(): {"state": "waiting",
                                                             "rows": len(rows)})
        self.assertEqual(fleet.usage, {"state": "waiting", "rows": 1})

    def test_an_open_thread_reaches_the_usage_read(self):
        # the list's own scan says which threads are open
        seen = []
        snap = lambda rows, codex_threads=(): seen.append(codex_threads) or {"state": "ok"}
        self.collect(snap, {"collected": True, "codex_threads": [{"thread": "t1"}]})
        self.collect(snap, {"collected": True, "codex_threads": []})          # control
        self.assertEqual(seen, [["t1"], []])

    def test_a_usage_failure_is_unknown_and_the_rows_survive(self):
        def boom(rows, codex_threads=()):
            raise ValueError("bad reading")
        fleet = self.collect(boom)
        self.assertEqual(fleet.usage, {"state": "unknown"})
        self.assertEqual(len(fleet.rows), 1)

    def test_the_fleet_carries_compact_at_limit(self):
        # read on the collecting thread, as the names are; off when it cannot be
        import ccwho as runner
        import testkit
        snap = lambda rows, codex_threads=(): {"state": "ok"}
        for read, on in ((lambda: True, True), (lambda: False, False),
                         (lambda: 1 / 0, False)):
            with self.subTest(on=on):
                testkit.patch(self, runner, "compact_at_limit", read)
                self.assertIs(self.collect(snap).compact, on)
        self.assertIs(ui.Fleet([LIVE], True, "12:00:00").compact, False)


class TestCursorRepaintsUsageOnlyWhenTheAccountChanges(UiTest):
    async def test_same_account_no_update(self):
        snap = usage_snap()
        snap["sessions"][BUSY["sessionId"]] = "login:a"      # both rows: one account
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage=snap)
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            box = app.query_one("#usage")
            calls = []
            real = box.update
            box.update = lambda *a, **k: calls.append(1) or real(*a, **k)
            app.selected = LIVE["sessionId"]
            app.mark_selected()
            app.selected = BUSY["sessionId"]
            app.mark_selected()
            self.assertEqual(calls, [])
            app.fleet.usage["sessions"][BUSY["sessionId"]] = "token:1a2b3c4d"   # control
            app.mark_selected()
            self.assertEqual(calls, [1])


class TestAMalformedSnapshotNeverCrashesTheList(UiTest):
    async def test_sessions_none_on_a_cursor_move(self):
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage={"state": "ok", "sessions": None})
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected = BUSY["sessionId"]
            app.mark_selected()
            await pilot.pause()
            self.assertIn("usage  unknown", str(app.query_one("#usage").render()))


class NamesTest(UiTest):
    """Naming an account from the list (owner, 2026-10-11: a fingerprint is
    hard to remember): the usage line's hint and clicks, `a` and the
    accounts list, the name box. LIVE spends the first token, BUSY the login."""

    T1, T2, LOGIN = "token:6150b01e4f3a2c1d", "token:c0b0fe42aa11bb22", "login:a"

    def snap(self, labels=None, sessions=None, email="taylor@example.com"):
        import ccwho_usage as usage

        def acct(aid, kind, email="", pct=5):
            return {"id": aid, "kind": kind, "email": email, "brand": "ant", "label": "",
                    "sessions": 1, "age": 5, "seven_day": None,
                    "five_hour": {"state": "ok", "pct": pct, "resets_at": NOW + 7200, "age": 5}}
        rows = [acct(self.LOGIN, "login", email, 42), acct(self.T1, "token"),
                acct(self.T2, "token", pct=9)]
        labels = dict(labels or {})
        names = usage.short_names(rows, labels)
        if sessions is None:
            sessions = {LIVE["sessionId"]: self.T1, BUSY["sessionId"]: self.LOGIN}
        return {"state": "ok", "accounts": usage.ordered(rows, names), "names": names,
                "sessions": sessions, "now": NOW, "labels": labels}

    def names_app(self, snap=None, rows=None):
        fleet = ui.Fleet(rows or [LIVE, BUSY], True, "12:00:00",
                         usage=self.snap() if snap is None else snap)
        return self.app(collector=FakeCollector(fleet=fleet))

    def set(self, aid, name, labels=None, **more):
        """What ccwho.name_account says after it stored `name` for `aid`."""
        labels = dict(labels or {}, **{aid: name})
        return dict({"result": "set", "why": "", "aid": aid, "labels": labels, "names": {},
                     "names_saved": True}, **more)

    def runner_says(self, *results, stored=None):
        """ccwho.name_account and the stored names it reads, replaced: what
        each save says, in order - the last one again after that. Returns the
        calls: (account, name typed, the accounts it was given)."""
        import ccwho as runner
        import testkit
        calls, left = [], list(results)

        def name_account(aid, label, rows):
            calls.append((aid, label, [r["id"] for r in rows]))
            return left.pop(0) if len(left) > 1 else left[0]
        testkit.patch(self, runner, "name_account", name_account)
        testkit.patch(self, runner, "read_labels", lambda: dict(stored or {}))
        return calls

    def usage_text(self, app):
        box = app.query_one("#usage")
        return "\n".join(box.render_line(y).text.rstrip() for y in range(box.size.height))

    def place(self, app, text):
        """Where `text` starts on the usage line: the offset a click takes."""
        box = app.query_one("#usage")
        left = box.content_region.x - box.region.x      # the box's padding
        for y in range(box.size.height):
            line = box.render_line(y).text
            if text in line:
                return line.index(text) + left, y
        self.fail(f"{text!r} is not on the usage line:\n{self.usage_text(app)}")

    def lit(self, app):
        """The text of the usage line that is drawn as under the mouse."""
        box = app.query_one("#usage")
        return "".join(seg.text for y in range(box.size.height) for seg in box.render_line(y)
                       if seg.style and seg.style.reverse)

    def lines_of(self, box):
        """The accounts of the accounts list: (id, its lines)."""
        opts = box.query_one("#accounts")
        return [(opts.get_option_at_index(i).id,
                 opts.get_option_at_index(i).prompt.plain.split("\n"))
                for i in range(opts.option_count)]

    def on_account(self, box):
        opts = box.query_one("#accounts")
        return opts.get_option_at_index(opts.highlighted).id

    def words(self, screen):
        return "\n".join(str(w.content) for w in screen.query(ui.Static))

    def enter_twice(self, app):
        self.twice(app, "enter", "\r")

    def spot(self, app, text):
        """Where `text` of the usage line is on the screen."""
        box = app.query_one("#usage")
        x, y = self.place(app, text)
        return box.region.x + x + 1, box.region.y + y

    def click_twice(self, app, text):
        """Two clicks on `text` of the usage line with no wait between."""
        at = self.spot(app, text)
        self.click_at(app, *at)
        self.click_at(app, *at)

    async def until(self, pilot, done, wait=3.0):
        for _ in range(int(wait / 0.05)):
            if done():
                return True
            await pilot.pause(0.05)
        return done()

    async def open_box(self, pilot, app, *keys):
        """`a`, then the keys: the screen after them."""
        await pilot.press("a", *keys)
        await pilot.pause()
        await pilot.pause()
        return app.screen


class TestTheUsageLineSaysThatAnAccountCanBeNamed(NamesTest):
    async def test_the_hint_stands_after_the_first_token_account_with_no_name(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            self.assertIn("ant:6150 5h 5%", self.usage_text(app))
            self.assertRegex(self.usage_text(app), r"ant:6150 [^│]* · a to name  │  ant:c0b0")

    async def test_no_hint_when_every_token_account_has_a_name(self):
        app = self.names_app(self.snap({self.T1: "work", self.T2: "home"}))
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            self.assertIn("ant:work", self.usage_text(app))                     # control
            self.assertNotIn("a to name", self.usage_text(app))

    async def test_a_click_on_the_hint_opens_the_accounts_list(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await pilot.click("#usage", offset=self.place(app, "a to name"))
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.AccountsBox)

    async def test_a_click_on_an_account_opens_its_name_box(self):
        self.runner_says(self.set(self.T2, "x"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            # on its name, and on its numbers: the whole entry is the target
            for text, more in (("ant:c0b0", 0), ("ant:c0b0", 12)):
                x, y = self.place(app, text)
                await pilot.click("#usage", offset=(x + more, y))
                await pilot.pause()
                self.assertIsInstance(app.screen, ui.NameBox, (text, more))
                self.assertIn("name the account ant:c0b0", self.words(app.screen))
                await pilot.press("escape")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ui.ModalScreen)

    async def test_a_click_beside_the_accounts_does_nothing(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            lead, sep = self.place(app, "usage"), self.place(app, "│")
            for x, y in (lead, sep):
                await pilot.click("#usage", offset=(x, y))
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ui.ModalScreen, (x, y))

    async def test_a_click_on_a_row_still_goes_to_the_session(self):      # control
        adapter = FakeAdapter()
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage=self.snap())
        app = self.app(collector=FakeCollector(fleet=fleet), adapter=adapter)
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            row = next(w for w in app.query(ui.Row) if w.row["sessionId"] == BUSY["sessionId"])
            await pilot.click(row, offset=(20, 0))
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [BUSY["sessionId"]])
            self.assertNotIsInstance(app.screen, ui.ModalScreen)

    async def test_two_clicks_with_no_wait_open_one_box(self):
        # review of slice 2: each click opened a box, one on the other
        self.runner_says(self.set(self.T2, "x"))
        for text, stack in (("ant:c0b0", ["Screen", "NameBox"]),
                            ("a to name", ["Screen", "AccountsBox"])):
            with self.subTest(text=text):
                app = self.names_app()
                async with app.run_test(size=(200, 30)) as pilot:
                    await pilot.pause()
                    self.click_twice(app, text)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), stack)

    async def test_after_a_name_from_a_click_no_account_is_lit(self):
        # the mouse did not move, and the account it was on has another
        # place on the line now
        self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            at = self.place(app, "ant:6150")
            await pilot.hover("#usage", offset=at)
            await pilot.pause()
            self.assertTrue(self.lit(app).startswith("ant:6150 "), self.lit(app))   # control
            await pilot.click("#usage", offset=at)
            await pilot.pause()
            await pilot.press(*"work", "enter")
            await self.settled(pilot)
            self.assertIn("ant:work", self.usage_text(app))                     # control
            self.assertEqual(self.lit(app), "")

    async def test_a_box_that_closes_with_no_save_leaves_no_light_behind(self):
        # reviews 2 and 3 of slice 2: with a box open Textual does not tell
        # the line that the mouse left it - the account, or the hint, stayed
        # lit with the mouse in the box, and after that on the rows
        self.runner_says(self.set(self.T2, "x"))
        for text, box, x in (("ant:c0b0", "#namebox", "#nameclose"),
                             ("a to name", "#accountsbox", "#accountsclose")):
            for close in ("escape", x):
                with self.subTest(text=text, close=close):
                    app = self.names_app()
                    async with app.run_test(size=(200, 30)) as pilot:
                        await pilot.pause()
                        at = self.place(app, text)
                        at = (at[0] + 1, at[1])
                        await pilot.hover("#usage", offset=at)
                        await pilot.pause()
                        self.assertTrue(self.lit(app).startswith(text), self.lit(app))  # control
                        await pilot.click("#usage", offset=at)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, ui.ModalScreen)           # control
                        await pilot.hover(box)      # the mouse is in the box now:
                        await pilot.pause()         # nothing on the line is lit
                        self.assertEqual(self.lit(app), "")
                        if close == "escape":
                            await pilot.press("escape")
                        else:
                            await pilot.click(close)
                        await pilot.pause()
                        self.assertEqual(self.stack(app), ["Screen"])
                        self.assertEqual(self.lit(app), "")     # with no move after it
                        await pilot.hover("#list")
                        await pilot.pause()
                        self.assertEqual(self.lit(app), "")

    async def test_with_no_move_of_the_mouse_the_light_stays_until_it_moves(self):
        # the mouse is on the account as before: Esc changes nothing of that
        self.runner_says(self.set(self.T2, "x"))
        for text in ("ant:c0b0", "a to name"):
            with self.subTest(text=text):
                app = self.names_app()
                async with app.run_test(size=(200, 30)) as pilot:
                    await pilot.pause()
                    at = self.place(app, text)
                    at = (at[0] + 1, at[1])
                    await pilot.hover("#usage", offset=at)
                    await pilot.click("#usage", offset=at)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ui.ModalScreen)               # control
                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertTrue(self.lit(app).startswith(text), self.lit(app))
                    await pilot.hover("#list")
                    await pilot.pause()
                    self.assertEqual(self.lit(app), "")

    async def test_the_light_goes_when_the_mouse_leaves_the_line_for_a_scrollbar(self):
        # a scrollbar keeps the moves of the mouse to itself: what tells the
        # list is that the mouse left the line (review 3 of slice 2)
        rows = [row(f"{i:04d}aaaa-0000-4000-8000-{i:012d}", "busy", title=f"Session {i}")
                for i in range(30)]
        app = self.names_app(self.snap(sessions={}), rows=rows)
        async with app.run_test(size=(120, 24)) as pilot:
            await pilot.pause()
            lst = app.query_one("#list")
            self.assertTrue(lst.show_vertical_scrollbar)                        # control
            await pilot.hover("#usage", offset=self.place(app, "ant:c0b0"))
            await pilot.pause()
            self.assertTrue(self.lit(app).startswith("ant:c0b0"), self.lit(app))    # control
            bar = lst.vertical_scrollbar.region
            await pilot.hover(offset=(bar.x, bar.y + 2))
            await pilot.pause()
            self.assertEqual(self.lit(app), "")

    async def test_the_account_under_the_mouse_lights_up_alone(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(self.lit(app), "")
            x, y = self.place(app, "ant:c0b0")
            await pilot.hover("#usage", offset=(x + 1, y))
            await pilot.pause()
            self.assertTrue(self.lit(app).startswith("ant:c0b0 5h 9%"), self.lit(app))
            self.assertNotIn("ant:6150", self.lit(app))
            self.assertNotIn("│", self.lit(app))
            # a move inside the same account paints nothing again
            box, paints = app.query_one("#usage"), []
            real = box.update
            box.update = lambda *a, **k: paints.append(1) or real(*a, **k)
            await pilot.hover("#usage", offset=(x + 6, y))
            await pilot.pause()
            self.assertEqual(paints, [])
            await pilot.hover("#usage", offset=self.place(app, "ant:6150"))    # control
            await pilot.pause()
            self.assertEqual(paints, [1])
            self.assertTrue(self.lit(app).startswith("ant:6150 "), self.lit(app))
            box.update = real
            await pilot.hover("#header")
            await pilot.pause()
            self.assertEqual(self.lit(app), "")

    async def test_the_hint_lights_up_under_the_mouse_too(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await pilot.hover("#usage", offset=self.place(app, "a to name"))
            await pilot.pause()
            self.assertEqual(self.lit(app), "a to name")


class TestAOpensTheAccountsList(NamesTest):
    async def test_the_footer_names_a_after_p(self):
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            shown = [(b.key, b.description) for b in app.BINDINGS if b.show]
            self.assertEqual(shown[shown.index(("p", "processes")) + 1], ("a", "accounts"))
            active = app.active_bindings.get("a")
            self.assertTrue(active and active.binding.show)

    async def test_a_typed_in_the_search_is_a_letter(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("slash", "a")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ModalScreen)
            self.assertEqual(app.query_one("#search", ui.Input).value, "a")
            await pilot.press("escape", "a")                                    # control
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.AccountsBox)

    async def test_a_shows_every_account_who_it_is_and_who_spends_it_now(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            self.assertIsInstance(box, ui.AccountsBox)
            self.assertEqual(self.lines_of(box), [
                (self.LOGIN, ["ant:taylor · login taylor@example.com", "  now: Release queue"]),
                (self.T1, ["ant:6150 · token 6150b01e4f3a2c1d", "  now: Issue 204"]),
                (self.T2, ["ant:c0b0 · token c0b0fe42aa11bb22", "  no open session · last read 5s ago"])])
            words = self.words(box)
            self.assertIn("accounts", words)
            self.assertIn("Enter or click to name the account", words)
            self.assertIn("Esc closes", words)

    async def test_the_highlight_starts_on_the_account_of_the_selected_row(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(app.selected, LIVE["sessionId"])
            box = await self.open_box(pilot, app)
            self.assertEqual(self.on_account(box), self.T1)
            self.assertIs(app.focused, box.query_one("#accounts"))

    async def test_a_row_that_spends_no_account_starts_on_the_first(self):
        app = self.names_app(self.snap(sessions={}))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            self.assertEqual(self.on_account(box), self.LOGIN)

    async def test_the_arrows_and_j_k_move_and_stop_at_the_ends(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            for keys, at in ((("j",), self.T2), (("j", "down"), self.T2),
                             (("k",), self.T1), (("up", "k", "k"), self.LOGIN)):
                await pilot.press(*keys)
                await pilot.pause()
                self.assertEqual(self.on_account(box), at, keys)

    async def test_esc_the_x_and_a_click_outside_close_it_on_the_same_row(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("j")              # to another row than the first
            await pilot.pause()
            row = app.selected
            self.assertNotEqual(row, LIVE["sessionId"])
            for close in ("escape", "#accountsclose", (1, 1)):
                await self.open_box(pilot, app)
                self.assertIsInstance(app.screen, ui.AccountsBox)
                if close == "escape":
                    await pilot.press("escape")
                elif isinstance(close, str):
                    await pilot.click(close)
                else:
                    await pilot.click(offset=close)
                await pilot.pause()
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ui.ModalScreen, close)
                self.assertEqual(app.selected, row, close)
                self.assertIsInstance(app.focused, ui.Row, close)
                self.assertEqual(app.focused.row["sessionId"], row, close)

    async def test_with_no_account_a_says_why_and_opens_no_box(self):
        for usage, says in (
                ({"state": "not_set_up"}, "no account to name - ccwho setup adds the usage line"),
                ({"state": "waiting"},
                 "no account to name yet - sessions report after their next reply"),
                ({"state": "off"}, "usage is off - ccwho setup --usage turns it on"),
                ({"state": "unknown"}, "cannot read the accounts now"),
                # a state that is no text: never the reason the list goes down
                ({"state": ["odd"]}, "cannot read the accounts now"),
                (None, "cannot read the accounts now")):
            with self.subTest(usage=usage):
                fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage=usage)
                app = self.app(collector=FakeCollector(fleet=fleet))
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    await pilot.press("a")
                    await pilot.pause()
                    self.assertNotIsInstance(app.screen, ui.ModalScreen)
                    self.assertEqual(app.status, says)

    async def test_enter_two_times_with_no_wait_opens_one_name_box(self):
        # review of slice 2: the second Enter closed a box that was closed
        # already - Textual raised, and the list went down
        self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app)
            self.enter_twice(app)
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen", "NameBox"])

    async def test_the_second_click_of_two_on_the_hint_leaves_the_list_open(self):
        # review 2 of slice 2: the first click opened the list, the second -
        # on the hint, and so outside the box - closed it
        for chain_time, stack in ((60, ["Screen", "AccountsBox"]),
                                  (0, ["Screen"])):     # control: a click of its own
            with self.subTest(chain_time=chain_time):
                app = self.names_app()
                # what Textual takes for two clicks of one: any wait, or none
                app.CLICK_CHAIN_TIME_THRESHOLD = chain_time
                async with app.run_test(size=(200, 30)) as pilot:
                    await pilot.pause()
                    at = self.spot(app, "a to name")
                    self.click_at(app, *at)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen", "AccountsBox"])    # control
                    self.click_at(app, *at)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), stack)
                    if chain_time:          # and a third
                        self.click_at(app, *at)
                        await self.settled(pilot)
                        self.assertEqual(self.stack(app), stack)

    async def test_the_second_click_of_two_outside_the_list_does_not_go_to_a_session(self):
        # review 3 of slice 2: the first click closed the list, and the second
        # was a click on the row under it
        for chain_time, asked in ((60, []), (0, [LIVE["sessionId"]])):     # control
            with self.subTest(chain_time=chain_time):
                app = self.names_app()
                app.CLICK_CHAIN_TIME_THRESHOLD = chain_time
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    live = next(w for w in app.query(ui.Row)
                                if w.row["sessionId"] == LIVE["sessionId"]).region
                    x, y = live.x + 12, live.y
                    await self.open_box(pilot, app)
                    self.assertFalse(app.screen.query_one("#accountsbox").region.contains(x, y))
                    self.click_at(app, x, y)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen"])               # control
                    self.click_at(app, x, y)
                    await self.until(pilot, lambda: bool(app.adapter.asked), wait=1.0)
                    self.assertEqual(app.adapter.asked, asked)

    async def test_a_click_at_another_place_acts_at_once(self):
        # only the second click at ONE place is left out: the hint, then an
        # account of the list, with no wait
        self.runner_says(self.set(self.T2, "x"))
        app = self.names_app()
        app.CLICK_CHAIN_TIME_THRESHOLD = 60
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            self.click_at(app, *self.spot(app, "a to name"))
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen", "AccountsBox"])        # control
            opts = app.screen.query_one("#accounts").region
            self.click_at(app, opts.x + 4, opts.y + 4)
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen", "NameBox"])
            self.assertIn("name the account ant:c0b0", self.words(app.screen))

    async def test_a_click_on_either_line_of_an_account_opens_its_name_box(self):
        self.runner_says(self.set(self.T2, "x"))
        for y in (4, 5):            # the third account: its two lines
            with self.subTest(y=y):
                app = self.names_app()
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app)
                    self.assertEqual(self.on_account(box), self.T1)             # control
                    await pilot.click("#accounts", offset=(4, y))
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen", "NameBox"])
                    self.assertIn("name the account ant:c0b0", self.words(app.screen))

    async def test_a_scan_under_the_open_list_changes_nothing_in_it(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "j")
            before, at = self.lines_of(box), self.on_account(box)
            later = ui.Fleet([LIVE, BUSY], True, "12:00:05",
                             usage=self.snap({self.T1: "work", self.T2: "aaa"}))
            later.seq = app.started + 1
            app.show(later)
            await pilot.pause()
            self.assertIn("ant:work", self.usage_text(app))                     # control
            self.assertIs(app.screen, box)
            self.assertEqual((self.lines_of(box), self.on_account(box)), (before, at))

    async def test_at_80_and_at_40_columns_no_name_and_no_identity_is_cut(self):
        mail = "firstname.lastname@a-long-company-name.example.com"
        old = "a-name-from-before-the-limit-x"        # 30 cells: stored before the rule
        for width in (80, 40):
            with self.subTest(width=width):
                app = self.names_app(self.snap({self.T1: old}, email=mail))
                async with app.run_test(size=(width, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app)
                    opts = box.query_one("#accounts")
                    drawn = [opts.render_line(y).text for y in range(opts.size.height)]
                    whole = "".join("".join(drawn).split())
                    self.assertIn(mail, whole)
                    self.assertIn(old, whole)
                    self.assertNotIn("…", whole)
                    self.assertLessEqual(max(len(line.rstrip()) for line in drawn), width)
                    # the highlight covers every line of its account - the
                    # wrapped ones too - and no line of the next
                    await pilot.press("home")
                    await pilot.pause()
                    self.assertEqual(self.on_account(box), self.LOGIN)

                    def colour(y):
                        return {seg.style.bgcolor for seg in opts.render_line(y)
                                if seg.style and seg.text.strip()}
                    lit = [y for y in range(opts.size.height) if colour(y) == colour(0)]
                    texts = [opts.render_line(y).text.strip() for y in lit]
                    self.assertEqual(lit, list(range(len(lit))))
                    self.assertGreaterEqual(len(lit), 3, texts)
                    self.assertEqual(texts[-1], "now: Release queue")
                    self.assertIn(mail, "".join(texts).replace(" ", ""))
                    close = box.query_one("#accountsclose")
                    self.assertTrue(close.region.width and close.region.right <= width)

    async def test_more_accounts_than_fit_scroll_and_the_top_and_the_keys_stay(self):
        import ccwho_usage as usage
        rows = [{"id": f"token:{i:04x}aaaa", "kind": "token", "email": "", "brand": "ant",
                 "label": "", "sessions": 1, "age": 5, "seven_day": None,
                 "five_hour": {"state": "ok", "pct": 5, "resets_at": NOW + 7200, "age": 5}}
                for i in range(1, 15)]
        names = usage.short_names(rows, {})
        snap = {"state": "ok", "accounts": usage.ordered(rows, names), "names": names,
                "sessions": {}, "now": NOW, "labels": {}}
        app = self.names_app(snap)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            opts = box.query_one("#accounts")
            self.assertEqual(opts.option_count, 14)
            frame = box.query_one("#accountsbox").region
            self.assertTrue(0 <= frame.y and frame.bottom <= 24, frame)
            self.assertLess(opts.size.height, 2 * 14)       # it scrolls
            # the line of Compact at limit too: 14 Claude accounts offer it
            for part in ("#accountshead", "#accountsclose", "#namenote", "#settings",
                         "#compactline", "#compactkeys"):
                r = box.query_one(part).region
                self.assertTrue(r.height and frame.y < r.y < frame.bottom, (part, r))
            # the last account is reached with the keys
            await pilot.press(*["j"] * 20)
            await pilot.pause()
            self.assertEqual(self.on_account(box), "token:000eaaaa")
            drawn = [opts.render_line(y).text for y in range(opts.size.height)]
            self.assertTrue(any("ant:000e" in line for line in drawn), drawn)

    async def test_in_a_narrow_window_titles_are_cut_for_the_width_it_has(self):
        one = row("cccc3333-0000-4000-8000-000000000003", "busy",
                  title="A session with a title that is long, number one")
        two = row("dddd4444-0000-4000-8000-000000000004", "busy",
                  title="A session with a title that is long, number two")
        snap = self.snap(sessions={one["sessionId"]: self.T1, two["sessionId"]: self.T1})
        for width, last in ((80, "  now: A session with a title that is long, number one +1"),
                            # 40 columns: 34 cells of text, and the line fills them
                            (40, "  now: A session with a title … +1")):
            with self.subTest(width=width):
                app = self.names_app(snap, rows=[one, two])
                async with app.run_test(size=(width, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app)
                    lines = dict(self.lines_of(box))[self.T1]
                    self.assertEqual(lines[-1], last)
                    opts = box.query_one("#accounts")
                    drawn = [opts.render_line(y).text.rstrip() for y in range(opts.size.height)]
                    self.assertIn(last, drawn)        # on one line: not wrapped
                    if width == 40:         # cut to the cells the box has: no less
                        self.assertEqual(len(last), width - ui.BOX_FRAME)


class TestCompactAtLimitInTheAccountsList(NamesTest):
    """The setting Compact at limit (#49), in a section of its own under the
    accounts and their key: a rule titled "settings" says that it is no
    account's (a user, 2026-10-22: under the accounts, it read as one). Offered
    only with two or more Claude accounts - with one, a compaction does not
    help. c, or a click on its line, turns it on or off."""

    WHAT = "  /compact a session of 400k+ near its account's limit"
    LINE = {False: "compact at limit: off\n" + WHAT, True: "compact at limit: on\n" + WHAT}
    KEYS = {False: "c or click to turn it on · Esc closes",
            True: "c or click to turn it off · Esc closes"}
    NAME = "Enter or click to name the account"

    def saves(self, *results):
        """ccwho.set_compact_at_limit, replaced: what each save says, in order -
        the last one again after that. Returns what it was asked."""
        import ccwho as runner
        import testkit
        calls, left = [], list(results)

        def save(on):
            calls.append(on)
            done = left.pop(0) if len(left) > 1 else left[0]
            return done(on) if callable(done) else done
        testkit.patch(self, runner, "set_compact_at_limit", save)
        return calls

    def line(self, box):
        found = box.query("#compactline")
        return str(found.first().content) if found else None

    def keys(self, box):
        found = box.query("#compactkeys")
        return str(found.first().content) if found else None

    def note(self, box):
        return str(box.query_one("#namenote").content)

    async def test_it_is_offered_with_two_claude_accounts(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            self.assertEqual(self.line(box), self.LINE[False])
            self.assertEqual(self.keys(box), self.KEYS[False])
            self.assertEqual([aid for aid, _ in self.lines_of(box)],
                             [self.LOGIN, self.T1, self.T2])

    async def test_the_account_s_key_is_under_the_accounts_and_the_setting_under_its_rule(self):
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            self.assertEqual(self.note(box), self.NAME)     # Esc is the last line's
            parts = ("#accounts", "#namenote", "#settings", "#compactline", "#compactkeys")
            tops = [box.query_one(p).region.y for p in parts]
            self.assertEqual(tops, sorted(set(tops)), dict(zip(parts, tops)))
            self.assertEqual(box.query_one("#accounts").region.bottom,
                             box.query_one("#namenote").region.y)
            # the rule as the screen draws it - a container draws no border of
            # its own (render_line): the screen's compositor does
            settings = box.query_one("#settings")
            strips = app.screen._compositor.render_strips()
            at = settings.region
            rule = strips[at.y].text[at.x:at.right].strip()
            self.assertRegex(rule, r"^─+ settings ─+$")
            # its line is a row of its own: the rule above it, nothing beside it
            self.assertEqual(box.query_one("#compactline").region.y, settings.region.y + 1)

    async def test_with_one_claude_account_it_is_not(self):
        import copy
        one = self.snap()
        one["accounts"] = one["accounts"][:1]
        codex = copy.deepcopy(self.snap())
        codex["accounts"] = [codex["accounts"][0], dict(codex["accounts"][1], brand="oai",
                                                        id="oai:codex")]
        for snap in (one, codex):
            with self.subTest(accounts=[a["id"] for a in snap["accounts"]]):
                calls = self.saves({"result": "set", "why": "", "on": True})
                app = self.names_app(snap)
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app, "c")
                    self.assertIsNone(self.line(box))
                    self.assertFalse(box.query("#settings"))
                    self.assertEqual(self.note(box), self.NAME + " · Esc closes")
                    self.assertEqual(calls, [])

    async def test_c_turns_it_on_and_off(self):
        calls = self.saves(lambda on: {"result": "set", "why": "", "on": on})
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "c")
            self.assertEqual(calls, [True])
            self.assertEqual((self.line(box), self.keys(box)), (self.LINE[True], self.KEYS[True]))
            self.assertIs(app.screen, box)                  # the list stays open
            self.assertIn("compact at limit: on", app.status)
            await pilot.press("c")
            await pilot.pause()
            self.assertEqual(calls, [True, False])
            self.assertEqual((self.line(box), self.keys(box)), (self.LINE[False], self.KEYS[False]))
            self.assertIn("compact at limit: off", app.status)

    async def test_a_click_on_the_line(self):
        calls = self.saves(lambda on: {"result": "set", "why": "", "on": on})
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            at = box.query_one("#compactline").region
            self.click_at(app, at.x + 2, at.y)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(calls, [True])
            self.assertIs(app.screen, box)

    async def test_a_save_that_fails_says_why_and_keeps_the_setting(self):
        calls = self.saves({"result": "busy", "why": "could not save: the names files are in use",
                            "on": False})
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "c")
            self.assertEqual(calls, [True])
            self.assertEqual((self.line(box), self.keys(box)), (self.LINE[False], self.KEYS[False]))
            self.assertIn("compact at limit: could not save: the names files are in use",
                          app.status)
            self.assertIs(app.fleet.compact, False)

    async def test_a_narrow_window_still_holds_the_box(self):
        # the line wraps when the box is narrow: the list gives up the rows
        import ccwho_usage as usage
        rows = [{"id": f"token:{i:04x}aaaa", "kind": "token", "email": "", "brand": "ant",
                 "label": "", "sessions": 1, "age": 5, "seven_day": None,
                 "five_hour": {"state": "ok", "pct": 5, "resets_at": NOW + 7200, "age": 5}}
                for i in range(1, 15)]
        names = usage.short_names(rows, {})
        snap = {"state": "ok", "accounts": usage.ordered(rows, names), "names": names,
                "sessions": {}, "now": NOW, "labels": {}}
        for width in (40, 50, 60, 80):
            with self.subTest(width=width):
                app = self.names_app(snap)
                async with app.run_test(size=(width, 24)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app)
                    await pilot.pause()
                    frame = box.query_one("#accountsbox").region
                    self.assertTrue(0 <= frame.y and frame.bottom <= 24, frame)
                    for part in ("#namenote", "#settings", "#compactline", "#compactkeys"):
                        r = box.query_one(part).region
                        self.assertTrue(r.height and frame.y < r.y and r.bottom < frame.bottom,
                                        (part, r, frame))

    async def test_it_shows_the_setting_the_scan_read(self):
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", usage=self.snap(), compact=True)
        app = self.app(collector=FakeCollector(fleet=fleet))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app)
            self.assertEqual((self.line(box), self.keys(box)), (self.LINE[True], self.KEYS[True]))


BIG_SID = "eeee5555-0000-4000-8000-000000000005"
BIG = row(BIG_SID, "review", title="Fix the gate", tty="ttys071", terminal="iterm2",
          cache="640k ⧗58m", cache_warn=False, ctx=640_000, cache_at=NOW - 120,
          compact_typed=False)
BIG_BUSY = dict(BIG, attention="busy", cache="640k")
COMPACTING = "compacting Fix the gate (640k): ant:work is at 92% of 5h"


def near_snap(pct=92, two=True):
    """usage_snap, with BIG on the login account - work@example.com - at
    `pct`% of its 5h."""
    import ccwho_usage as usage
    snap = usage_snap(two)
    for acct in snap["accounts"]:
        if acct["id"] == "login:a":
            acct.update(email="work@example.com",
                        five_hour=dict(acct["five_hour"], pct=pct))
    snap["names"] = usage.short_names(snap["accounts"], {})
    snap["accounts"] = usage.ordered(snap["accounts"], snap["names"])
    snap["sessions"][BIG_SID] = "login:a"
    return snap


class TestCompactAtLimitTypesIntoTheSession(UiTest):
    """Near its account's limit, a large session at its prompt gets /compact
    typed (engine.compact_due, through the adapter), one time for each try, and
    the list says what it did - or why it did not."""

    def app_at(self, rows, adapter, snap=None, compact=True):
        app = self.app(adapter=adapter, collector=FakeCollector(
            ui.Fleet(rows, True, "12:00:00", usage=snap or near_snap(), compact=compact)))
        now = [NOW]
        app.wall = lambda: now[0]
        return app, now

    def scan(self, app, rows, snap=None, compact=True, seq=0):
        fleet = ui.Fleet(rows, True, "12:00:05", usage=snap or near_snap(), compact=compact)
        if seq:
            fleet.seq = seq
        app.show(fleet)

    async def test_a_turn_that_ends_near_the_limit(self):
        adapter = FakeAdapter()
        app, now = self.app_at([BIG_BUSY, LIVE], adapter)
        async with app.run_test() as pilot:
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [])
            now[0] += 5
            self.scan(app, [BIG, LIVE])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID])
            self.assertIn(COMPACTING, app.status)
            now[0] += 5
            self.scan(app, [BIG, LIVE])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID])          # one try

    async def test_off_or_with_one_claude_account_nothing_is_typed(self):
        for snap, compact in ((near_snap(), False), (near_snap(two=False), True),
                              (near_snap(pct=89), True)):
            with self.subTest(compact=compact, accounts=len(snap["accounts"]),
                              pct=snap["accounts"][0]["five_hour"]["pct"]):
                adapter = FakeAdapter()
                app, now = self.app_at([BIG_BUSY], adapter, snap, compact)
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    now[0] += 5
                    self.scan(app, [BIG], snap, compact)
                    await self.settled(pilot)
                    self.assertEqual(adapter.compacted, [])

    async def test_what_it_says_when_it_did_not_type(self):
        for answer, said in (
                ("draft", "did not compact Fix the gate: its prompt is not empty"),
                ("changed", "did not compact Fix the gate: its screen changed"),
                ("gone", "did not compact Fix the gate: its pane is gone"),
                ("no prompt", "did not compact Fix the gate: no prompt on its screen"),
                ("off", "did not compact Fix the gate: compact at limit was turned off"),
                ("iTerm2 is busy with another question",
                 "could not compact Fix the gate: iTerm2 is busy with another question"),
                (OSError("boom"), "could not compact Fix the gate: OSError")):
            with self.subTest(answer=answer):
                adapter = FakeAdapter()
                adapter.compact_answer = answer
                app, now = self.app_at([BIG_BUSY], adapter)
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    now[0] += 5
                    self.scan(app, [BIG])
                    await self.settled(pilot)
                    self.assertEqual(adapter.compacted, [BIG_SID])
                    self.assertIn(said, app.status)

    async def test_a_try_the_gate_sent_nothing_for_is_made_again(self):
        # the gate paused after an error: again once its pause is over - not on
        # every scan before that (COMPACT_RETRY, the gate's own pause)
        for first, calls in (("not sent: iTerm2 does not answer", [BIG_SID, BIG_SID]),
                             ("iTerm2 refused (-1700)", [BIG_SID])):              # control
            with self.subTest(first=first):
                adapter = FakeAdapter()
                adapter.compact_answer = first
                app, now = self.app_at([BIG_BUSY], adapter)
                app.clock = lambda: now[0]
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    now[0] += 5
                    self.scan(app, [BIG])
                    await self.settled(pilot)
                    said = first.replace("not sent: ", "")
                    self.assertIn("could not compact Fix the gate: " + said, app.status)
                    adapter.compact_answer = "typed"
                    now[0] += 5
                    self.scan(app, [BIG])
                    await self.settled(pilot)
                    self.assertEqual(adapter.compacted, [BIG_SID])  # held: the gate's pause
                    now[0] += ui.COMPACT_RETRY
                    self.scan(app, [BIG])
                    await self.settled(pilot)
                    self.assertEqual(adapter.compacted, calls)

    async def test_no_second_try_while_one_is_under_way(self):
        import threading
        adapter = FakeAdapter()
        adapter.compact_hold = threading.Event()
        app, now = self.app_at([BIG_BUSY], adapter)
        async with app.run_test() as pilot:
            await self.settled(pilot)
            now[0] += 5
            self.scan(app, [BIG])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID])
            # a new request, and the turn end again: due by itself
            again = dict(BIG, cache_at=NOW + 2)
            self.scan(app, [dict(again, attention="busy")])
            self.scan(app, [again])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID])      # the first is under way
            adapter.compact_hold.set()
            await self.settled(pilot)
            self.scan(app, [again])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID, BIG_SID])            # control

    async def test_turned_off_while_a_try_is_under_way(self):
        import ccwho as runner
        import testkit
        import threading
        testkit.patch(self, runner, "set_compact_at_limit",
                      lambda on: {"result": "set", "why": "", "on": on})
        for turned_off, said in ((True, "did not compact Fix the gate: compact at limit was"
                                        " turned off"), (False, COMPACTING)):          # control
            with self.subTest(turned_off=turned_off):
                adapter = FakeAdapter()
                adapter.compact_hold = threading.Event()
                app, now = self.app_at([BIG_BUSY], adapter)
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    now[0] += 5
                    self.scan(app, [BIG])
                    await self.settled(pilot)
                    if turned_off:
                        app.set_compact(False)
                    adapter.compact_hold.set()
                    await self.settled(pilot)
                    self.assertIn(said, app.status)

    async def test_a_session_in_another_terminal_is_not_typed_into(self):
        adapter = FakeAdapter()
        other = dict(BIG, terminal="terminal")
        app, now = self.app_at([dict(other, attention="busy")], adapter)
        async with app.run_test() as pilot:
            await self.settled(pilot)
            now[0] += 5
            self.scan(app, [other])
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [])
            self.assertIn("did not compact Fix the gate: only a session in iTerm2 is typed into",
                          app.status)

    async def test_a_scan_that_read_it_on_before_it_was_turned_off(self):
        # a scan in flight when you turned it off comes in with the old
        # setting: it must not type
        import ccwho as runner
        import testkit
        testkit.patch(self, runner, "set_compact_at_limit",
                      lambda on: {"result": "set", "why": "", "on": on})
        for turned_off, typed in ((True, []), (False, [BIG_SID])):              # control
            with self.subTest(turned_off=turned_off):
                adapter = FakeAdapter()
                app, now = self.app_at([BIG_BUSY], adapter)
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    now[0] += 5
                    if turned_off:
                        self.assertIs(app.set_compact(False), False)
                    self.scan(app, [BIG], seq=app.started)
                    await self.settled(pilot)
                    self.assertEqual(adapter.compacted, typed)

    async def test_a_scan_after_the_save_says_what_the_file_says(self):
        import ccwho as runner
        import testkit
        testkit.patch(self, runner, "set_compact_at_limit",
                      lambda on: {"result": "set", "why": "", "on": on})
        adapter = FakeAdapter()
        app, now = self.app_at([BIG_BUSY], adapter)
        async with app.run_test() as pilot:
            await self.settled(pilot)
            app.set_compact(False)
            upto = app.started
            # turned on again elsewhere - `a` in a second list
            self.scan(app, [BIG_BUSY], seq=upto + 1)
            now[0] += 5
            self.scan(app, [BIG], seq=upto + 2)
            await self.settled(pilot)
            self.assertEqual(adapter.compacted, [BIG_SID])


class TestTheAdapterTypesCompact(unittest.TestCase):
    def test_it_types_through_type_compact(self):
        import testkit
        seen = []
        go = lambda: True
        testkit.patch(self, ui.engine.terms, "type_compact",
                      lambda tty, timeout, wait, go: seen.append((tty, timeout, wait, go))
                      or "typed")
        self.assertEqual(ui.Adapter().compact(BIG, go=go), "typed")
        self.assertEqual(seen, [("ttys071", ui.COMPACT_DEADLINE, ui.COMPACT_WAIT, go)])


class TestTheNameBox(NamesTest):
    async def test_enter_on_an_account_opens_its_name_box_with_who_it_is(self):
        self.runner_says(self.set(self.T1, "x"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter")
            self.assertIsInstance(box, ui.NameBox)
            field = box.query_one(ui.Input)
            self.assertIs(app.focused, field, "type at once")
            self.assertEqual((field.value, field.placeholder), ("", "a name, for example work"))
            self.assertEqual([str(w.content) for w in box.query(ui.Static) if w.display],
                             ["name the account ant:6150", " ✕ ", "token 6150b01e4f3a2c1d",
                              "now: Issue 204", "Enter names it · Esc closes"])

    async def test_an_account_with_a_name_opens_with_the_stored_name_selected(self):
        # the stored name, read from the file when the box opens - not the
        # name the line shows, which can have the account's own name after it
        calls = self.runner_says(self.set(self.T1, "max"), stored={self.T1: "work"})
        # the last scan read two accounts with one name, stored before the
        # rule: the line shows "old 6150", and the file has a newer name
        app = self.names_app(self.snap({self.T1: "old", self.LOGIN: "old"}))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertIn("ant:old 6150", self.usage_text(app))                 # control
            box = await self.open_box(pilot, app, "enter")
            self.assertIn("name the account ant:old 6150", self.words(box))
            field = box.query_one(ui.Input)
            self.assertEqual(field.value, "work")
            self.assertIn("Enter names it · empty: 6150 again · Esc closes", self.words(box))
            # selected: what you type takes its place
            await pilot.press("m", "a", "x", "enter")
            await pilot.pause()
            self.assertEqual(calls[0][:2], (self.T1, "max"))

    async def test_enter_saves_and_goes_back_to_the_accounts_list_on_that_account(self):
        calls = self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter")
            await pilot.press("w", "o", "r", "k", "enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(calls, [(self.T1, "work", [self.LOGIN, self.T1, self.T2])])
            box = app.screen
            self.assertIsInstance(box, ui.AccountsBox)
            # it moved: named accounts are in the order of their names
            self.assertEqual([aid for aid, _ in self.lines_of(box)],
                             [self.LOGIN, self.T2, self.T1])
            self.assertEqual(self.lines_of(box)[2][1][0], "ant:work · token 6150b01e4f3a2c1d")
            self.assertEqual(self.on_account(box), self.T1)
            self.assertIs(app.focused, box.query_one("#accounts"))
            # behind it the list says the name now, not at the next scan
            self.assertIn("ant:work 5h 5%", self.usage_text(app))
            self.assertNotIn("ant:6150", self.usage_text(app))
            self.assertEqual(app.status, "ant:6150 is now ant:work")
            tags = {w.row["sessionId"]: w.row.get("usage_tag") for w in app.query(ui.Row)}
            self.assertEqual(tags[LIVE["sessionId"]], "ant:work")
            self.assertEqual(tags[BUSY["sessionId"]], "ant:taylor")             # control
            await pilot.press("escape")
            await pilot.pause()
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ModalScreen)
            self.assertEqual(app.focused.row["sessionId"], LIVE["sessionId"])

    async def test_a_save_that_is_refused_or_fails_keeps_the_box_and_the_text(self):
        def said(result, why):
            return {"result": result, "why": why, "labels": None, "names": None,
                    "names_saved": True}
        calls = self.runner_says(
            said("refused", "ant:c0b0 is called work already - choose another name"),
            said("busy", "could not save: the names files are in use"),
            said("failed", "could not save: No space left on device - nothing changed"),
            said("unreadable", "~/.ccwho/accounts.json is not valid JSON - not touched"),
            self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter")
            self.assertFalse(box.query_one("#namewhy").display)
            await pilot.press("w", "o", "r", "k")
            for why in ("ant:c0b0 is called work already - choose another name",
                        "could not save: the names files are in use - press Enter again",
                        "could not save: No space left on device - nothing changed",
                        "~/.ccwho/accounts.json is not valid JSON - not touched"):
                await pilot.press("enter")
                await pilot.pause()
                self.assertIs(app.screen, box, why)
                self.assertTrue(box.query_one("#namewhy").display)
                self.assertEqual(str(box.query_one("#namewhy").content), why)
                self.assertEqual(box.query_one(ui.Input).value, "work")
                self.assertIs(app.focused, box.query_one(ui.Input))
            self.assertNotIn("ant:work", self.usage_text(app))
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.AccountsBox)
            self.assertEqual([c[1] for c in calls], ["work"] * 5)

    async def test_an_account_that_is_no_longer_on_the_line_opens_no_box(self):
        # a scan took it off the line between the paint and the click
        self.runner_says(self.set(self.T1, "x"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            app.name_box("token:gone0000")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ModalScreen)
            self.assertEqual(app.status, "that account is no longer on the usage line")
            app.name_box(self.T2)                                               # control
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.NameBox)

    async def test_enter_two_times_with_no_wait_saves_one_time(self):
        # review of slice 2: the second Enter saved again and closed a box
        # that was closed already - Textual raised, and the list went down
        for how, stack in (("list", ["Screen", "AccountsBox"]), ("line", ["Screen"])):
            with self.subTest(how=how):
                calls = self.runner_says(self.set(self.T1, "work"))
                app = self.names_app()
                async with app.run_test(size=(200, 30)) as pilot:
                    await pilot.pause()
                    if how == "list":
                        await self.open_box(pilot, app, "enter")
                    else:
                        await pilot.click("#usage", offset=self.place(app, "ant:6150"))
                        await pilot.pause()
                    await pilot.press("w")
                    self.assertIsInstance(app.screen, ui.NameBox)               # control
                    self.enter_twice(app)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), stack)
                    self.assertEqual([c[1] for c in calls], ["w"])
                    self.assertEqual(app.adapter.asked, [])     # no Enter fell to a row

    async def test_a_save_while_a_search_is_open_shows_each_session_one_time(self):
        # review of slice 2: the rows the search had found were the ones from
        # before the save - the session was in the list two times, and the
        # list went down
        self.runner_says(self.set(self.T1, "work"))
        for word, said in (("issue", "nothing of it"),          # its row has the word
                           ("flamingo", "flamingo deploy"),     # only the index has it
                           ("", "")):                           # control: no search
            with self.subTest(word=word):
                app = self.names_app()
                app.collector.index_value = {LIVE["sessionId"]: ended_entry(
                    LIVE["sessionId"], title="Issue 204", you_said=said)}
                async with app.run_test(size=(200, 30)) as pilot:
                    await pilot.pause()
                    if word:
                        await pilot.press("slash", *word)
                        # the index is read off the UI thread
                        self.assertTrue(await self.until(
                            pilot, lambda: app.ended_index is not None))
                        await pilot.pause()
                        await pilot.press("enter")
                        await pilot.pause()
                    await self.open_box(pilot, app, "enter", *"work", "enter")
                    await pilot.press("escape")
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen"])
                    self.assertEqual([w.row.get("usage_tag") for w in app.query(ui.Row)
                                      if w.row["sessionId"] == LIVE["sessionId"]], ["ant:work"])

    THREAD = "0199aaaa-0000-7000-8000-00000000c0de"
    PROCS = {"collected": True, "codex_threads": [
        {"thread": THREAD, "name": "a codex thread", "cwd": "/tmp/x", "mtime": NOW - 5, "ts": "t"}]}

    def test_a_fleet_with_another_usage_is_the_fleet_a_scan_makes_with_it(self):
        # review of slice 2: a Codex row got a tag that a scan never gives it,
        # and the fleet was changed in place - what the list keeps by its
        # fleet (the rows a search found) was not made again
        import ccwho_usage as usage

        def acct(aid, kind, brand="ant"):
            return {"id": aid, "kind": kind, "email": "a@b.c" if kind == "login" else "",
                    "brand": brand, "label": "", "sessions": 1, "age": 5, "seven_day": None,
                    "five_hour": {"state": "ok", "pct": 5, "resets_at": NOW + 7200, "age": 5}}

        def snap(rows, sessions, labels):
            names = usage.short_names(rows, labels)
            return {"state": "ok", "accounts": usage.ordered(rows, names), "names": names,
                    "sessions": sessions, "now": NOW, "labels": labels}

        def tags(fleet):
            return {r["sessionId"]: r.get("usage_tag") for r in fleet.rows}
        live, codex = LIVE["sessionId"], [acct("codex:codex", "codex", "oai")]
        for mix, (rows, sessions) in enumerate((
                # two Claude accounts; the Codex thread has no reading
                ([acct(self.LOGIN, "login"), acct(self.T1, "token")], {live: self.T1}),
                ([acct(self.LOGIN, "login"), acct(self.T1, "token")] + codex,
                 {live: self.T1, self.THREAD: "codex:codex"}),
                # two Codex limits
                ([acct(self.T1, "token"), acct("codex:spark", "codex", "oai")] + codex,
                 {live: self.T1, self.THREAD: "codex:codex"}))):
            with self.subTest(mix=mix):
                was, now = snap(rows, sessions, {}), snap(rows, sessions, {self.T1: "work"})
                old = ui.Fleet([LIVE], True, "12:00:00", procs=self.PROCS, usage=was)
                old.seq, before = 7, tags(old)
                new = old.with_usage(now)
                scan = ui.Fleet([LIVE], True, "12:00:00", procs=self.PROCS, usage=now)
                self.assertEqual(tags(new), tags(scan))
                self.assertEqual(len(new.rows), 2)                              # control
                if mix == 0:
                    self.assertEqual((before[live], tags(new)[live]),           # control
                                     ("ant:6150", "ant:work"))
                # a new fleet, with the scan's number; the old one is as it was
                self.assertIsNot(new, old)
                self.assertEqual((new.seq, new.at, new.usage), (7, "12:00:00", now))
                self.assertEqual((tags(old), old.usage), (before, was))

    async def test_a_save_leaves_a_codex_row_as_the_scan_made_it(self):
        self.runner_says(self.set(self.T1, "work"))
        fleet = ui.Fleet([LIVE, BUSY], True, "12:00:00", procs=self.PROCS, usage=self.snap())
        app = self.app(collector=FakeCollector(fleet=fleet))

        def thread():
            row = next(w for w in app.query(ui.Row) if w.row["sessionId"] == self.THREAD)
            return row.row.get("usage_tag"), "".join(t for t, _ in row.spans())
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            before = thread()
            self.assertIsNone(before[0])                                        # control
            await self.open_box(pilot, app, "enter", *"work", "enter")
            await pilot.press("escape")
            await self.settled(pilot)
            self.assertEqual([w.row.get("usage_tag") for w in app.query(ui.Row)  # control
                              if w.row["sessionId"] == LIVE["sessionId"]], ["ant:work"])
            self.assertEqual(thread(), before)

    async def test_a_name_for_an_account_that_left_the_line_is_said_as_saved(self):
        # a scan took the account off the line while its box was open: the
        # save is made - it was said as "ant:6150 is now ant:6150"
        self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter", *"work")
            self.assertIn("name the account ant:6150", self.words(box))        # control
            later = self.snap()
            later["accounts"] = [r for r in later["accounts"] if r["id"] != self.T1]
            del later["names"][self.T1]
            app.show(ui.Fleet([LIVE, BUSY], True, "12:00:05", usage=later))
            await pilot.pause()
            await pilot.press("enter")
            await self.settled(pilot)
            self.assertEqual(app.status, "ant:6150 is now ant:work")

    async def test_a_save_answer_with_odd_names_does_not_take_the_list_down(self):
        # an engine that changed under the list: its names are no table
        self.runner_says({"result": "set", "why": "", "labels": ["odd"], "names_saved": True})
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "w", "enter")
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen", "AccountsBox"])

    async def test_the_second_click_of_two_on_an_account_leaves_its_name_selected(self):
        # review 3 of slice 2: the second click landed in the field of the
        # name box that the first opened - the stored name was not selected
        # any more, and "home" was saved as "resthome"
        stored = {self.LOGIN: "main", self.T1: "work", self.T2: "rest"}
        for chain_time in (60, 0):          # 0, the control: a click of its own
            with self.subTest(chain_time=chain_time):
                calls = self.runner_says(self.set(self.T1, "home", stored), stored=stored)
                app = self.names_app(self.snap(stored))
                app.CLICK_CHAIN_TIME_THRESHOLD = chain_time
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app, "enter")
                    field = box.query_one("#namefield").region      # where the field is
                    x, y = field.x + 6, field.y + 1
                    await pilot.press("escape")
                    await self.settled(pilot)
                    # control: a line of an account is at that place
                    self.assertTrue(app.screen.query_one("#accounts").region.contains(x, y))
                    self.click_at(app, x, y)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen", "NameBox"])    # control
                    self.click_at(app, x, y)
                    await self.settled(pilot)
                    field = app.screen.query_one("#namefield", ui.Input)
                    whole = tuple(field.selection) == (0, len(field.value))
                    self.assertEqual(whole, bool(chain_time), field.selection)
                    await pilot.press(*"home", "enter")
                    await self.settled(pilot)
                    self.assertEqual(calls[-1][1] == "home", bool(chain_time), calls)

    async def test_the_second_click_of_two_on_the_x_does_not_act_on_the_accounts(self):
        # review 3 of slice 2: the first click closed the name box and the
        # accounts came back; the second acted on what was under it there
        self.runner_says(self.set(self.T1, "x"))
        for chain_time in (60, 0):          # 0, the control: a click of its own
            with self.subTest(chain_time=chain_time):
                app = self.names_app()
                app.CLICK_CHAIN_TIME_THRESHOLD = chain_time
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app, "enter")
                    close = box.query_one("#nameclose").region
                    self.click_at(app, close.x + 1, close.y)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app), ["Screen", "AccountsBox"])    # control
                    self.click_at(app, close.x + 1, close.y)
                    await self.settled(pilot)
                    self.assertEqual(self.stack(app) == ["Screen", "AccountsBox"],
                                     bool(chain_time), self.stack(app))

    async def test_a_save_answer_that_is_no_table_stays_in_the_box(self):
        # an engine that changed under the list (review 3 of slice 2)
        for answer, why in (
                (None, "could not save (AttributeError) - nothing changed"),
                ({"result": "failed", "why": 5}, "could not save - nothing changed"),
                ({"result": "busy", "why": ["odd"]},
                 "could not save - nothing changed - press Enter again")):
            with self.subTest(answer=answer):
                self.runner_says(answer)
                app = self.names_app()
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    box = await self.open_box(pilot, app, "enter", "w", "enter")
                    self.assertIs(app.screen, box)
                    self.assertEqual(str(box.query_one("#namewhy").content), why)

    async def test_a_save_that_raises_stays_in_the_box(self):
        # never the reason the list goes down
        import ccwho as runner
        import testkit

        def boom(aid, label, rows):
            raise TypeError("an engine that changed under the list")
        testkit.patch(self, runner, "name_account", boom)
        testkit.patch(self, runner, "read_labels", lambda: {})
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter", "w", "enter")
            self.assertIs(app.screen, box)
            self.assertEqual(str(box.query_one("#namewhy").content),
                             "could not save (TypeError) - nothing changed")
            self.assertEqual(box.query_one(ui.Input).value, "w")

    async def test_esc_and_the_x_save_nothing_and_a_click_outside_does_nothing(self):
        calls = self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "j", "enter")
            self.assertIn("name the account ant:c0b0", self.words(box))
            await pilot.press("w")
            await pilot.click(offset=(1, 1))
            await pilot.pause()
            self.assertIs(app.screen, box, "a click outside loses no text")
            self.assertEqual(box.query_one(ui.Input).value, "w")
            for close in ("escape", "#nameclose"):
                if app.screen is not box:       # back in the accounts list: open it again
                    await pilot.press("enter")
                    await pilot.pause()
                    box = app.screen
                    self.assertIsInstance(box, ui.NameBox)
                if close == "escape":
                    await pilot.press("escape")
                else:
                    await pilot.click(close)
                await pilot.pause()
                await pilot.pause()
                # back in the accounts list, on the account it was opened for
                self.assertIsInstance(app.screen, ui.AccountsBox, close)
                self.assertEqual(self.on_account(app.screen), self.T2, close)
            self.assertEqual(calls, [])
            self.assertEqual(app.status, "")

    async def test_enter_with_no_change_closes_and_says_nothing(self):
        same = {"result": "same", "why": "", "labels": {self.T1: "work"}, "names": {},
                "names_saved": True}
        self.runner_says(same, stored={self.T1: "work"})
        app = self.names_app(self.snap({self.T1: "work"}))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "enter")
            self.assertIsInstance(app.screen, ui.AccountsBox)
            self.assertEqual(app.status, "")
            self.assertIn("ant:work", self.usage_text(app))

    async def test_a_removed_name_says_the_accounts_own_name_again(self):
        gone = {"result": "removed", "why": "", "labels": {}, "names": {}, "names_saved": True}
        self.runner_says(gone, stored={self.T1: "work"})
        app = self.names_app(self.snap({self.T1: "work"}))
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter")
            await pilot.press("backspace", "enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(app.status, "ant:work is ant:6150 again")
            self.assertIn("ant:6150 5h 5%", self.usage_text(app))
            self.assertIn("a to name", self.usage_text(app))     # a token with no name again

    async def test_a_name_saved_without_the_status_bars_copy_says_so(self):
        self.runner_says(self.set(self.T1, "work", names_saved=False))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "w", "enter")
            self.assertEqual(app.status, "named - status bars follow at the list's next scan")
            self.assertIn("ant:work", self.usage_text(app))

    async def test_the_letters_that_are_keys_of_the_list_are_typed(self):
        calls = self.runner_says(self.set(self.T1, "ajkqxzop"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            box = await self.open_box(pilot, app, "enter")
            await pilot.press(*"ajkqxzop")
            await pilot.pause()
            self.assertIs(app.screen, box)
            self.assertEqual(box.query_one(ui.Input).value, "ajkqxzop")
            self.assertTrue(app.is_running)

    async def test_from_a_click_on_the_line_enter_goes_back_to_the_sessions(self):
        calls = self.runner_says(self.set(self.T2, "home"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await pilot.click("#usage", offset=self.place(app, "ant:c0b0"))
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.NameBox)
            await pilot.press("h", "o", "m", "e", "enter")
            await pilot.pause()
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ModalScreen)
            self.assertEqual(calls[0][:2], (self.T2, "home"))
            self.assertIn("ant:home", self.usage_text(app))
            self.assertEqual(app.status, "ant:c0b0 is now ant:home")
            self.assertEqual(app.focused.row["sessionId"], LIVE["sessionId"])

    async def test_a_scan_from_before_the_save_does_not_bring_the_hash_back(self):
        self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "w", "o", "r", "k", "enter")
            await pilot.press("escape")
            await pilot.pause()
            self.assertIn("ant:work", self.usage_text(app))
            # a scan that was numbered before the save, and read the old names
            old = ui.Fleet([LIVE, BUSY], True, "12:00:05", usage=self.snap())
            old.seq = app.started
            app.show(old)
            await pilot.pause()
            self.assertIn("ant:work 5h 5%", self.usage_text(app))
            self.assertNotIn("ant:6150", self.usage_text(app))
            tags = {w.row["sessionId"]: w.row.get("usage_tag") for w in app.query(ui.Row)}
            self.assertEqual(tags[LIVE["sessionId"]], "ant:work")
            # control: the next scan read the file after the save - it is the truth
            new = ui.Fleet([LIVE, BUSY], True, "12:00:25", usage=self.snap())
            new.seq = app.started + 1
            app.show(new)
            await pilot.pause()
            self.assertIn("ant:6150", self.usage_text(app))

    async def test_two_saves_before_the_next_scan_both_stay(self):
        self.runner_says(self.set(self.T1, "work"),
                         self.set(self.T2, "home", labels={self.T1: "work"}))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "w", "o", "r", "k", "enter")
            self.assertEqual(self.on_account(app.screen), self.T1)
            await pilot.press("up", "enter")
            await pilot.pause()
            self.assertIn("name the account ant:c0b0", self.words(app.screen))
            await pilot.press("h", "o", "m", "e", "enter")
            await pilot.pause()
            await pilot.pause()
            old = ui.Fleet([LIVE, BUSY], True, "12:00:05", usage=self.snap())
            old.seq = app.started
            app.show(old)
            await pilot.pause()
            self.assertIn("ant:work", self.usage_text(app))
            self.assertIn("ant:home", self.usage_text(app))
            self.assertNotIn("a to name", self.usage_text(app))

    async def test_the_row_you_were_on_ends_while_the_box_is_open(self):
        self.runner_says(self.set(self.T1, "work"))
        app = self.names_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(app.selected, LIVE["sessionId"])
            await self.open_box(pilot, app, "enter")
            later = ui.Fleet([BUSY], True, "12:00:05", usage=self.snap())
            later.seq = app.started + 1
            app.show(later)
            await pilot.pause()
            await pilot.press("escape", "escape")
            await pilot.pause()
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ModalScreen)
            self.assertEqual(app.focused.row["sessionId"], BUSY["sessionId"])

    async def test_the_real_save_stores_the_name_and_the_list_says_it(self):
        # no fake: ccwho.name_account, into the test module's own ccwho dir
        import ccwho as runner
        import json
        import os
        for name in ("accounts.json", "usage-names.json"):
            self.addCleanup(lambda n=name: os.path.exists(os.path.join(runner.ccwho_dir(), n))
                            and os.remove(os.path.join(runner.ccwho_dir(), n)))
        app = self.names_app()
        async with app.run_test(size=(200, 30)) as pilot:
            await pilot.pause()
            await self.open_box(pilot, app, "enter", "w", "o", "r", "k", "enter")
            self.assertIsInstance(app.screen, ui.AccountsBox)
            with open(runner.labels_path()) as fh:
                self.assertEqual(json.load(fh), {self.T1: "work"})
            with open(runner.names_path()) as fh:
                self.assertEqual(json.load(fh)[self.T1], "work")
            self.assertIn("ant:work", self.usage_text(app))
            # a name in use: the rule's own words, in the box
            await pilot.press("up", "enter")
            await pilot.pause()
            await pilot.press("W", "O", "R", "K", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, ui.NameBox)
            self.assertEqual(str(app.screen.query_one("#namewhy").content),
                             "ant:6150 is called work already - choose another name")


class TestAClickInTheDetailCopiesWhatYouClicked(UiTest):
    """Selecting text in the list never reached iTerm2: the list takes the mouse.
    So the detail offers its values to copy - each one a left-click target, as
    iTerm2 keeps right-click and ctrl-click for itself."""

    async def open_detail(self, pilot):
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()

    async def click_on(self, pilot, app, text):
        """Click the middle of `text` where the detail draws it."""
        box = app.query_one("#brief")
        lines = [str(line.text) for line in
                 (box.render_line(y) for y in range(box.size.height))]
        for y, line in enumerate(lines):
            if text in line:
                await pilot.click("#brief", offset=(line.index(text) + len(text) // 2, y))
                await pilot.pause()
                return
        self.fail(f"{text!r} is not on the screen: {lines}")

    async def test_a_click_on_a_value_copies_it_and_says_so(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open_detail(pilot)
            await self.click_on(pilot, app, "/Users/x/webshop")
            self.assertEqual(adapter.copied, ["/Users/x/webshop"])
            self.assertIn("copied /Users/x/webshop", self.screen_text(app))
            self.assertEqual(adapter.asked, [], "a copy is not a jump")
            self.assertTrue(app.query_one("#detail").display, "and the detail stays")

    async def test_the_resume_line_copies_as_a_command(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open_detail(pilot)
            await self.click_on(pilot, app, "claude --resume")
            self.assertEqual(adapter.copied, [f"claude --resume {LIVE['sessionId']}"])

    async def test_a_label_copies_nothing(self):                        # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open_detail(pilot)
            await self.click_on(pilot, app, "you said")
            self.assertEqual(adapter.copied, [])

    async def test_what_you_copy_is_the_value_exactly_not_the_cut(self):
        said = "he said \"run x(1)\", then 'y' - " + "and more " * 20 + "\nthe end"
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, you_said=said)
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open_detail(pilot)
            await self.click_on(pilot, app, "he said")
            self.assertEqual(adapter.copied, [said.strip()])

    async def test_a_copy_that_failed_says_so(self):
        adapter = FakeAdapter(copy_error="pbcopy is not there")
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open_detail(pilot)
            await self.click_on(pilot, app, "webshop-e9")
            self.assertIn("could not copy: pbcopy is not there", self.screen_text(app))
            self.assertNotIn("copied webshop-e9", self.screen_text(app))


class TestTheAdapterCopiesThroughPbcopy(unittest.TestCase):
    """pbcopy reads bytes in the locale's encoding: without UTF-8, "日本語"
    arrives on the clipboard as something else."""

    def run_copy(self, result=None, raises=None):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, **kw)
            if raises:
                raise raises
            return result or subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(ui.subprocess, "run", fake_run):
            answer = ui.Adapter().copy("日本語 webshop-72")
        return answer, seen

    def test_it_sends_the_text_as_utf8(self):
        answer, seen = self.run_copy()
        self.assertEqual(answer, "")
        self.assertEqual(seen["cmd"], ["pbcopy"])
        self.assertEqual(seen["input"], "日本語 webshop-72")
        self.assertIn("UTF-8", seen["env"].get("LC_CTYPE", ""))
        self.assertEqual(seen.get("encoding"), "utf-8", "and Python must write UTF-8 too")
        self.assertTrue(seen.get("timeout"))

    def test_a_failure_is_said_not_raised(self):
        answer, _ = self.run_copy(raises=OSError("No such file: pbcopy"))
        self.assertIn("pbcopy", answer)
        answer, _ = self.run_copy(raises=subprocess.TimeoutExpired("pbcopy", 2))
        self.assertTrue(answer)
        answer, _ = self.run_copy(result=subprocess.CompletedProcess(["pbcopy"], 1, "", "boom"))
        self.assertIn("boom", answer)


WAITS = row("cccc3333-0000-4000-8000-000000000003", "blocked", title="Fix the gate",
            cache="640k ⧗14m", cache_warn=True)
WARNED = "NEEDS YOU: Fix the gate. Its 640k cache expires in 14m."


class TestAToolCallWhoseCacheRunsOut(UiTest):
    """A large session that waits on your answer, its cache near its end: said
    outside the list one time (engine.cache_alerts), through the adapter."""

    def app_at(self, rows, adapter, now):
        app = self.app(adapter=adapter, collector=FakeCollector(
            ui.Fleet(rows, True, "12:00:00")))
        app.clock = lambda: now[0]
        return app

    async def test_it_is_said_one_time(self):
        adapter, now = FakeAdapter(), [1000.0]
        app = self.app_at([WAITS, BUSY], adapter, now)
        async with app.run_test() as pilot:
            await self.settled(pilot)
            self.assertEqual(adapter.alerted, [WARNED])
            now[0] += 60
            app.show(ui.Fleet([dict(WAITS, cache="640k ⧗13m"), BUSY], True, "12:01:00"))
            await self.settled(pilot)
            self.assertEqual(adapter.alerted, [WARNED])
            other = dict(WAITS, sessionId="dddd4444-0000-4000-8000-000000000004",
                         title="Release queue")                           # control
            app.show(ui.Fleet([WAITS, other, BUSY], True, "12:01:10"))
            await self.settled(pilot)
            self.assertEqual(adapter.alerted,
                             [WARNED, WARNED.replace("Fix the gate", "Release queue")])

    async def test_no_amber_no_warning(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            ui.Fleet([dict(WAITS, cache="640k ⧗20m", cache_warn=False), BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await self.settled(pilot)
            self.assertEqual(adapter.alerted, [])

    async def test_a_warning_that_fails_is_said_and_tried_again_in_a_minute(self):
        # one osascript that did not answer is not the whole wait - and one that
        # always fails does not run on every scan
        for error, said in (("osascript failed (exit 1)", "osascript failed (exit 1)"),
                            (OSError("gone"), "OSError")):
            with self.subTest(error=error):
                adapter, now = FakeAdapter(), [1000.0]
                adapter.alert_error = error
                app = self.app_at([WAITS, BUSY], adapter, now)
                async with app.run_test() as pilot:
                    await self.settled(pilot)
                    self.assertEqual(adapter.alerted, [WARNED])
                    self.assertIn(f"could not send the cache warning: {said}", app.status)
                    self.assertIn("Release queue", self.screen_text(app))
                    now[0] += 30
                    app.show(ui.Fleet([WAITS, BUSY], True, "12:00:30"))
                    await self.settled(pilot)
                    self.assertEqual(adapter.alerted, [WARNED])
                    now[0] += 31
                    app.show(ui.Fleet([WAITS, BUSY], True, "12:01:01"))
                    await self.settled(pilot)
                    self.assertEqual(adapter.alerted, [WARNED, WARNED])

    async def test_iterm2_s_notification_goes_in_textual_s_queue(self):
        # where Textual writes its frames, its bell and its clipboard: between
        # two frames, never inside one
        class Writes(FakeAdapter):
            def alert(self, text, write):
                self.alerted.append(text)
                write(f"\x1b]9;{text}\x07")
                return ""
        adapter = Writes()
        app = self.app(adapter=adapter, collector=FakeCollector(
            ui.Fleet([BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            await self.settled(pilot)
            driven, out = [], mock.MagicMock()
            with mock.patch.object(app._driver, "write", driven.append), \
                    mock.patch.object(ui.sys, "__stdout__", out):
                app.show(ui.Fleet([WAITS, BUSY], True, "12:00:05"))
                await self.settled(pilot)
            self.assertEqual(adapter.alerted, [WARNED])
            self.assertIn(f"\x1b]9;{WARNED}\x07", driven)
            self.assertFalse([c for c in out.write.call_args_list if "]9;" in str(c)])

    async def test_a_scan_held_by_a_jump_is_said_when_it_lands(self):
        adapter = GatedAdapter()
        app = self.app(adapter=adapter, collector=FakeCollector(
            ui.Fleet([BUSY], True, "12:00:00")))
        async with app.run_test() as pilot:
            try:
                await self.settled(pilot)
                await pilot.click(list(app.query(ui.Row))[0])
                await pilot.pause(0.1)
                self.assertEqual(adapter.asked, [BUSY["sessionId"]])
                app.show(ui.Fleet([WAITS, BUSY], True, "12:00:05"))
                await self.settled(pilot)
                self.assertEqual(adapter.alerted, [], "held: not on the screen yet")
            finally:
                adapter.gate.set()
            await self.settled(pilot)
            self.assertEqual(adapter.alerted, [WARNED])


class TestTheAdapterSendsTheWarning(unittest.TestCase):
    """In iTerm2, iTerm2's own notification (OSC 9); anywhere else, macOS's
    through osascript. Nothing here reaches this machine: subprocess.run is
    always the fake's, and the writer a list."""

    def send(self, text="Fix the gate waits on you.", env=None, result=None, raises=None):
        ran, written = [], []

        def fake_run(cmd, **kw):
            ran.append((cmd, kw))
            if raises:
                raise raises
            return result or subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(ui.subprocess, "run", fake_run):
            said = ui.Adapter().alert(text, write=written.append, env=env)
        return said, ran, written

    def test_in_iterm2_it_is_iterm2_s_own(self):
        said, ran, written = self.send(env={"TERM_PROGRAM": "iTerm.app"})
        self.assertEqual((said, ran), ("", []))
        self.assertEqual(written, ["\x1b]9;Fix the gate waits on you.\x07"])

    def test_anywhere_else_it_is_macos_s(self):
        for env in ({"TERM_PROGRAM": "Apple_Terminal"}, {"TERM_PROGRAM": "tmux"}, {}):
            with self.subTest(env=env):
                said, ran, written = self.send(text='say "hi" & quit', env=env)
                self.assertEqual((said, written), ("", []))
                (cmd, kw), = ran
                self.assertEqual(cmd[0], "osascript")
                self.assertTrue(kw.get("timeout"))
                # the text is an argument: a quote in it cannot end the script
                self.assertEqual(cmd[-2:], ["--", 'say "hi" & quit'])
                self.assertFalse([part for part in cmd[:-1] if "hi" in part])
                self.assertIn("display notification", " ".join(cmd))

    def test_a_leading_dash_is_no_option(self):
        # measured: osascript reads "-ex waits" after the script as `-e x waits`,
        # one more line of script - unless -- comes before it
        _, ran, _ = self.send(text="-eproperty p:1 waits", env={})
        cmd = ran[0][0]
        self.assertEqual(cmd[-2:], ["--", "-eproperty p:1 waits"])
        self.assertEqual(cmd.index("--"), len(cmd) - 2)

    def test_a_number_is_no_progress_report(self):
        # iTerm2 reads OSC 9 "4;1;50" as a progress report, not a notification
        _, _, written = self.send(text="4;1;50 waits", env={"TERM_PROGRAM": "iTerm.app"})
        self.assertNotRegex(written[0], r"^\x1b\]9;\d")
        self.assertIn("4;1;50 waits", written[0])
        _, _, plain = self.send(text="Fix the gate", env={"TERM_PROGRAM": "iTerm.app"})
        self.assertEqual(plain, ["\x1b]9;Fix the gate\x07"])                # control

    def test_where_the_list_runs_decides(self):
        with mock.patch.dict(ui.os.environ, {"TERM_PROGRAM": "iTerm.app"}):
            _, ran, written = self.send()
        self.assertEqual((len(ran), len(written)), (0, 1))
        with mock.patch.dict(ui.os.environ, {"TERM_PROGRAM": "Apple_Terminal"}):
            _, ran, written = self.send()                                # control
        self.assertEqual((len(ran), len(written)), (1, 0))

    def test_the_text_cannot_steer_the_terminal(self):
        _, _, written = self.send(text="a\x07b\x1b]9;c\x9cd", env={"TERM_PROGRAM": "iTerm.app"})
        self.assertEqual(written, ["\x1b]9;ab]9;cd\x07"])
        _, ran, _ = self.send(text="a\x07b\nc", env={})
        self.assertEqual(ran[0][0][-1], "abc")

    def test_a_failure_is_said_not_raised(self):
        said, _, _ = self.send(env={}, raises=subprocess.TimeoutExpired("osascript", 5))
        self.assertIn("did not answer", said)
        said, _, _ = self.send(env={}, raises=OSError("no osascript"))
        self.assertIn("could not run osascript", said)
        said, _, _ = self.send(env={}, result=subprocess.CompletedProcess(
            ["osascript"], 1, "", "execution error: /Users/x/secret (-1728)"))
        self.assertIn("(exit 1)", said)
        self.assertNotIn("/Users/x/secret", said)


class TestWhatYouCanCopyLightsUp(UiTest):
    """iTerm2 gives ccwho only the left click, so what a click would copy must
    show itself: it lights up under the mouse, and a label does not."""

    def styles_at(self, app, text):
        box = app.query_one("#brief")
        for y in range(box.size.height):
            strip = box.render_line(y)
            if text in strip.text:
                at, x = strip.text.index(text), 0
                for seg in strip:
                    if x <= at < x + len(seg.text):
                        return (y, at), seg.style
                    x += len(seg.text)
        self.fail(f"{text!r} is not on the screen")

    async def test_a_value_lights_up_under_the_mouse_and_a_label_does_not(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            _, resume = self.styles_at(app, "claude --resume")
            for text, lights in (("/Users/x/webshop", True), ("you said", False)):
                with self.subTest(text=text):
                    (y, x), before = self.styles_at(app, text)
                    await pilot.hover("#brief", offset=(x + 1, y))
                    await pilot.pause()
                    _, after = self.styles_at(app, text)
                    self.assertEqual(before != after, lights, (before, after))
                    # only what a click there would copy: not every value at once
                    _, other = self.styles_at(app, "claude --resume")
                    self.assertEqual(other, resume, "another value lit up too")
                    await pilot.hover("#header")
                    await pilot.pause()


class TestTheDetailRound1(UiTest):
    """Review of the copy slice: codes in a value, a value pbcopy cannot take,
    and what lights up after a repaint."""

    def reversed_rows(self, app):
        box = app.query_one("#brief")
        return [y for y in range(box.size.height)
                if any(seg.style and seg.style.reverse and seg.text.strip()
                       for seg in box.render_line(y))]

    async def hover(self, pilot, app, text):
        box = app.query_one("#brief")
        for y in range(box.size.height):
            line = box.render_line(y).text
            if text in line:
                await pilot.hover("#brief", offset=(line.index(text) + 1, y))
                await pilot.pause()
                return y
        self.fail(f"{text!r} is not on the screen")

    async def test_terminal_codes_in_a_value_do_not_reach_the_screen(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value,
                                     you_said="pasted \x1b[31mRED\x1b[0m done",
                                     recap="a\x1b]52;c;aGk=\x07b")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            box = app.query_one("#brief")
            lines = [box.render_line(y) for y in range(box.size.height)]
            self.assertFalse(any("\x1b" in seg.text or "\x07" in seg.text
                                 for line in lines for seg in line))
            self.assertIn("pasted RED done", "\n".join(line.text for line in lines))

    async def test_a_click_never_ends_the_list(self):
        class Broken(FakeAdapter):
            def copy(self, text):
                raise UnicodeEncodeError("utf-8", text, 0, 1, "surrogates not allowed")
        app = self.app(adapter=Broken())
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.action_copy_value("x")
            await pilot.pause()
            self.assertTrue(app.is_running)
            self.assertIn("could not copy", self.screen_text(app))

    async def test_a_repaint_under_a_still_mouse_does_not_light_the_wrong_place(self):
        # the title says the name, and the name is on the aka line too: after
        # the title changes, the light must not jump to the aka line
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, title="webshop-e9")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            y = await self.hover(pilot, app, "webshop-e9")
            self.assertIn(y, self.reversed_rows(app))                       # control
            app.collector.brief_value = dict(app.collector.brief_value,
                                             title="Something else entirely")
            app.paint_detail()
            await pilot.pause()
            self.assertIn(self.reversed_rows(app), ([], [y]))

    async def test_a_repaint_that_adds_a_line_lights_nothing_that_is_not_under_the_mouse(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, recap="", goal="",
                                     you_said="", progress=[], closing="")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            y = await self.hover(pilot, app, "/Users/x/webshop")
            self.assertEqual(self.reversed_rows(app), [y])                  # control
            app.collector.brief_value = dict(app.collector.brief_value,
                                             recap="now there is a recap", goal="a goal",
                                             you_said="said", closing="closing")
            app.paint_detail()
            await pilot.pause()
            self.assertIn(self.reversed_rows(app), ([], [y]))

    async def test_one_value_in_two_places_lights_only_where_the_mouse_is(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, title="webshop-e9")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            y = await self.hover(pilot, app, "webshop-e9")
            self.assertEqual(self.reversed_rows(app), [y])


class TestPbcopyGetsWhatItCanTake(unittest.TestCase):
    """The real pbcopy path, with a stand-in pbcopy on PATH that keeps its bytes."""

    def setUp(self):
        import os
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.out = os.path.join(self.dir, "clip")
        tool = os.path.join(self.dir, "pbcopy")
        with open(tool, "w") as fh:
            fh.write(f"#!/bin/sh\ncat > '{self.out}'\n")
        os.chmod(tool, 0o755)
        self.env = mock.patch.dict(os.environ, {"PATH": self.dir + os.pathsep + os.environ["PATH"]})
        self.env.start()

    def tearDown(self):
        import shutil
        self.env.stop()
        shutil.rmtree(self.dir)

    def clip(self):
        with open(self.out, "rb") as fh:
            return fh.read()

    def test_utf8_arrives_as_utf8(self):
        self.assertEqual(ui.Adapter().copy("日本語 webshop-72"), "")
        self.assertEqual(self.clip(), "日本語 webshop-72".encode("utf-8"))

    def test_a_half_emoji_is_copied_not_a_crash(self):
        self.assertEqual(ui.Adapter().copy("cut emoji \ud83d end"), "")
        self.assertEqual(self.clip(), b"cut emoji ? end")


class TestTheDetailRound2(UiTest):
    """Review of the copy slice, round 2: the first value lights too, a copy is
    what the pane shows, and a Windows line end does not blank a line."""

    reversed_rows = TestTheDetailRound1.reversed_rows
    hover = TestTheDetailRound1.hover

    async def open(self, pilot):
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()

    async def test_the_first_value_lights_up_and_goes_out(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open(pilot)
            y = await self.hover(pilot, app, "aaaa")
            self.assertEqual(self.reversed_rows(app), [y])
            await pilot.hover("#header")
            await pilot.pause()
            self.assertEqual(self.reversed_rows(app), [])
            self.assertIsNone(app.query_one("#brief").lit)

    async def test_a_copy_is_what_the_pane_shows(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        base = dict(app.collector.brief_value)
        cases = ("run \x1b[1mmake\x1b(B\x1b[m now", "a\x1bMb", "a\x1b]0;title",
                 "c\x1bd e\x1b", "x [1m] y", "pasted \x1b[31mRED\x1b[0m done",
                 "a\x1b[?25lb")
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open(pilot)
            for said in cases:
                with self.subTest(said=said):
                    adapter.copied.clear()
                    app.collector.brief_value = dict(base, you_said=said)
                    app.paint_detail()
                    await pilot.pause()
                    box = app.query_one("#brief")
                    lines = [box.render_line(y) for y in range(box.size.height)]
                    self.assertFalse(any("\x1b" in seg.text
                                         for line in lines for seg in line))
                    y, line = next((y, line.text) for y, line in enumerate(lines)
                                   if "you said" in line.text)
                    shown = line.split("you said", 1)[1].strip()
                    await pilot.click("#brief", offset=(line.index("you said") + 10, y))
                    await pilot.pause()
                    self.assertEqual(adapter.copied, [shown])

    async def test_a_windows_line_end_does_not_blank_the_line(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, recap="first\r\nsecond",
                                     you_said="10%\r100%")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.open(pilot)
            box = app.query_one("#brief")
            shown = "\n".join(box.render_line(y).text for y in range(box.size.height))
            self.assertIn("first", shown)
            self.assertIn("second", shown)
            self.assertIn("100%", shown)
            self.assertNotIn("10%1", shown, "a bare \\r still overwrites, as a terminal does")


class TestTheDetailLooksLikeTheList(UiTest):
    """What you can copy is shown the way the row's arrow is: it lights up under
    the mouse, and at rest it looks like the text around it."""

    async def test_nothing_in_the_detail_is_underlined(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            box = app.query_one("#brief")
            under = [seg.text for y in range(box.size.height) for seg in box.render_line(y)
                     if seg.style and seg.style.underline and seg.text.strip()]
            self.assertEqual(under, [])
            shown = "\n".join(box.render_line(y).text for y in range(box.size.height))
            self.assertIn("/Users/x/webshop", shown)                        # control


    async def test_a_value_is_the_colour_of_the_text_around_it_in_every_theme(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            box = app.query_one("#brief")

            def style_of(text):
                for y in range(box.size.height):
                    for seg in box.render_line(y):
                        if text in seg.text:
                            return seg.style
                self.fail(f"{text!r} is not on the screen")
            for theme in sorted(app.available_themes):
                with self.subTest(theme=theme):
                    app.theme = theme
                    await pilot.pause()
                    plain, value = style_of("Bash: run the gate"), style_of("Shall I land it?")
                    # the reference must be plain text, or a link colour on both passes
                    self.assertNotIn("@click", plain.meta or {})
                    self.assertIn("@click", value.meta or {})
                    self.assertEqual((value.color, value.bgcolor), (plain.color, plain.bgcolor))
                    self.assertFalse(value.underline)


class TestTheKeysGoIntoTheDetail(UiTest):
    """Finder's column view: → opens the detail and ↑/↓ still browse sessions
    under it; → again takes the keys into the detail, where ↑/↓ move between
    its values and Enter copies one; ← gives the keys back to the list."""

    def lit(self, app):
        """The text of each segment the detail draws reversed, in order."""
        box = app.query_one("#brief")
        return [seg.text for y in range(box.size.height) for seg in box.render_line(y)
                if seg.style and seg.style.reverse and seg.text.strip()]

    async def enter(self, pilot):
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()

    async def test_right_again_puts_the_keys_on_the_first_value(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            self.assertIs(app.focused, app.query_one("#brief"))
            self.assertEqual(self.lit(app), ["aaaa"])

    async def test_up_and_down_move_between_values_and_stop_at_the_ends(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(self.lit(app), ["webshop"])
            await pilot.press("up", "up", "up")
            await pilot.pause()
            self.assertEqual(self.lit(app), ["aaaa"], "the first value is where up stops")
            for _ in range(30):
                await pilot.press("down")
            await pilot.pause()
            self.assertEqual(self.lit(app), [f"claude --resume {LIVE['sessionId']}"])
            self.assertEqual(app.selected, LIVE["sessionId"], "the session did not change")

    async def test_a_role_says_what_it_is_for_and_the_keys_reach_it(self):
        role = dict(LIVE, purpose="runs the company")
        app = self.app(collector=FakeCollector(fleet=ui.Fleet([role, BUSY], True, "12:00:00")))
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await pilot.press("down", "down", "down")       # id, project, title, purpose
            await pilot.pause()
            self.assertEqual(self.lit(app), ["runs the company"])

    async def test_enter_copies_the_value_and_does_not_jump(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await pilot.press("down", "down")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, ["Issue 204"])
            self.assertIn("copied Issue 204", self.screen_text(app))
            self.assertEqual(adapter.asked, [], "Enter in the detail is a copy, not a jump")

    async def test_the_footer_says_what_the_keys_do_in_the_detail(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            enter = app.active_bindings.get("enter")
            self.assertEqual(enter.binding.description, "copy")

    async def test_left_gives_the_keys_back_and_left_again_closes(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await pilot.press("left")
            await pilot.pause()
            self.assertIsNot(app.focused, app.query_one("#brief"))
            self.assertTrue(app.query_one("#detail").display, "the detail stays open")
            self.assertEqual(self.lit(app), [])
            await pilot.press("down")                   # the list has the keys again
            await pilot.pause()
            self.assertEqual(app.selected, BUSY["sessionId"])
            await pilot.press("left")
            await pilot.pause()
            self.assertFalse(app.query_one("#detail").display)

    async def test_one_right_leaves_the_keys_on_the_list(self):          # control
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertEqual(self.lit(app), [])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, [])
            self.assertEqual(adapter.asked, [LIVE["sessionId"]], "Enter still jumps")

    async def test_a_refresh_keeps_the_keys_on_the_same_value(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, recap="", goal="", you_said="",
                                     closing="")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            for _ in range(5):                          # id, project, title, tty, pid -> name
                await pilot.press("down")
            await pilot.pause()
            self.assertEqual(self.lit(app), ["webshop-e9"])
            app.collector.brief_value = dict(app.collector.brief_value, recap="a recap now",
                                             goal="a goal", you_said="said", closing="said back")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["webshop-e9"])
            self.assertIs(app.focused, app.query_one("#brief"))

    async def test_the_pane_scrolls_to_the_value_the_keys_are_on(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value,
                                     progress=[f"step {i}" for i in range(40)])
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 20)) as pilot:
            await self.enter(pilot)
            for _ in range(30):
                await pilot.press("down")
            await pilot.pause()
            detail, box = app.query_one("#detail"), app.query_one("#brief")
            y = next(y for y in range(box.size.height)
                     if any(seg.style and seg.style.reverse and seg.text.strip()
                            for seg in box.render_line(y)))
            top = box.virtual_region.y + y
            self.assertGreater(detail.scroll_y, 0)
            self.assertTrue(detail.scroll_y <= top < detail.scroll_y + detail.size.height,
                            (detail.scroll_y, top, detail.size.height))

    async def test_when_the_keys_leave_by_another_way_nothing_stays_lit(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            self.assertEqual(self.lit(app), ["aaaa"])                          # control
            app.query_one("#brief").blur()
            await pilot.pause()
            self.assertIsNot(app.focused, app.query_one("#brief"))
            self.assertEqual(self.lit(app), [])


class TestTheKeysStayInTheDetail(UiTest):
    """Review of the keys slice, round 1: nothing but ← takes the keys out of
    the detail, and a refresh leaves them where they were."""

    lit = TestTheKeysGoIntoTheDetail.lit
    enter = TestTheKeysGoIntoTheDetail.enter

    def lit_row(self, app):
        box = app.query_one("#brief")
        return next((y for y in range(box.size.height)
                     if any(seg.style and seg.style.reverse and seg.text.strip()
                            for seg in box.render_line(y))), None)

    async def test_a_session_arriving_leaves_the_keys_in_the_detail(self):
        new = row("dddd4444-0000-4000-8000-000000000004", "busy", title="New one")
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await pilot.press("down")
            await pilot.pause()
            app.show(ui.Fleet([LIVE, BUSY, new], True, "12:00:01"))
            await pilot.pause()
            await pilot.pause()
            self.assertIs(app.focused, app.query_one("#brief"))
            self.assertEqual(self.lit(app), ["webshop"])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, ["webshop"])
            self.assertEqual(adapter.asked, [], "a copy, never a jump")

    async def test_with_the_keys_on_the_list_a_rebuild_still_focuses_the_row(self):  # control
        new = row("dddd4444-0000-4000-8000-000000000004", "busy", title="New one")
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.show(ui.Fleet([LIVE, BUSY, new], True, "12:00:01"))
            await pilot.pause()
            await pilot.pause()
            self.assertIsInstance(app.focused, ui.Row)

    async def test_a_value_that_changes_under_the_keys_keeps_its_place(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            while self.lit(app) != ["Shall I land it?"]:
                await pilot.press("down")
                await pilot.pause()
            app.collector.brief_value = dict(app.collector.brief_value,
                                             closing="Landed. Anything else?")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["Landed. Anything else?"])

    async def test_after_a_refresh_the_value_the_keys_are_on_is_on_screen(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value,
                                     progress=[f"step {i}" for i in range(40)])
        app = self.app(collector=collector)
        async with app.run_test(size=(100, 20)) as pilot:
            await self.enter(pilot)
            for _ in range(30):
                await pilot.press("down")
            await pilot.pause()
            app.collector.brief_value = dict(app.collector.brief_value,
                                             progress=[f"step {i}" for i in range(80)])
            app.paint_detail()
            await pilot.pause()
            await pilot.pause()
            detail, box = app.query_one("#detail"), app.query_one("#brief")
            top = box.virtual_region.y + self.lit_row(app)
            self.assertTrue(detail.scroll_y <= top < detail.scroll_y + detail.size.height,
                            (detail.scroll_y, top, detail.size.height))

    async def test_one_value_in_two_places_keeps_the_place_the_keys_are_on(self):
        collector = FakeCollector()
        brief = collector.brief_value
        collector.brief_value = dict(brief, aka=dict(brief["aka"], name="Issue 204"))
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            for _ in range(20):
                await pilot.press("down")
                await pilot.pause()
                if self.lit(app) == ["Issue 204"] and self.lit_row(app) > 2:
                    break
            y = self.lit_row(app)
            self.assertGreater(y, 2, "the second Issue 204, on the aka line")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit_row(app), y)

    async def test_the_processes_screen_gives_the_keys_back_to_the_list(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            moved = []
            real = app.move
            app.move = lambda step: (moved.append(step), real(step))
            await pilot.press("p")
            await pilot.pause()
            self.assertIsNot(app.focused, app.query_one("#brief"))
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(moved, [1], "the processes screen scrolls again")

    async def test_a_click_copies_and_leaves_the_keys_on_the_list(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            box = app.query_one("#brief")
            y = next(y for y in range(box.size.height) if "Issue 204" in box.render_line(y).text)
            await pilot.click("#brief", offset=(box.render_line(y).text.index("Issue 204") + 2, y))
            await pilot.pause()
            self.assertEqual(adapter.copied, ["Issue 204"])
            self.assertIsNot(app.focused, box)
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.selected, BUSY["sessionId"], "↓ still moves between sessions")


class TestTheKeysKeepTheirField(UiTest):
    """Review of the keys slice, round 2: a refresh keeps the keys on the same
    FIELD, and with the keys in the detail the mouse does not move them."""

    lit = TestTheKeysGoIntoTheDetail.lit
    enter = TestTheKeysGoIntoTheDetail.enter

    async def on_the_closing(self, pilot, app):
        while self.lit(app) != ["Shall I land it?"]:
            await pilot.press("down")
            await pilot.pause()

    async def test_a_recap_arriving_with_a_new_closing_keeps_the_keys_on_the_closing(self):
        adapter = FakeAdapter()
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, recap="")
        app = self.app(collector=collector, adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await self.on_the_closing(pilot, app)
            app.collector.brief_value = dict(app.collector.brief_value, recap="landed the fix",
                                             closing="Landed. Anything else?")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["Landed. Anything else?"])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, ["Landed. Anything else?"])

    async def test_a_recap_going_with_a_new_closing_keeps_the_keys_on_the_closing(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await self.on_the_closing(pilot, app)
            app.collector.brief_value = dict(app.collector.brief_value, recap="",
                                             closing="new closing")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["new closing"])

    async def test_the_mouse_does_not_move_the_keys(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            box = app.query_one("#brief")
            y = next(y for y in range(box.size.height) if "Issue 204" in box.render_line(y).text)
            await pilot.hover("#brief", offset=(box.render_line(y).text.index("Issue 204") + 2, y))
            await pilot.pause()
            self.assertEqual(self.lit(app), ["aaaa"], "the one light is the keys'")
            await pilot.hover("#header")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, ["aaaa"])

    async def test_when_the_field_goes_the_keys_go_to_the_next_field(self):
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            await self.on_the_closing(pilot, app)
            app.collector.brief_value = dict(app.collector.brief_value, recap="", closing="")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["s022"], "the tty comes after the closing")

    async def test_the_keys_never_go_up_to_a_field_that_arrived(self):
        collector = FakeCollector()
        collector.brief_value = dict(collector.brief_value, title="")
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            while self.lit(app) != ["the gate flake, understood"]:
                await pilot.press("down")
                await pilot.pause()
            app.collector.brief_value = dict(app.collector.brief_value, recap="", title="T")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["fix the gate flake"], "the goal, not up to T")

    async def test_only_the_recap_going_lands_on_the_goal(self):              # control
        app = self.app()
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            while self.lit(app) != ["the gate flake, understood"]:
                await pilot.press("down")
                await pilot.pause()
            app.collector.brief_value = dict(app.collector.brief_value, recap="")
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["fix the gate flake"])

    async def test_the_last_field_going_lands_on_the_one_before(self):
        collector = FakeCollector()
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            for _ in range(30):
                await pilot.press("down")
            await pilot.pause()
            self.assertEqual(self.lit(app), [f"claude --resume {LIVE['sessionId']}"])
            real = ui.engine.brief_parts
            def no_resume(b, r=None, fields=False):
                parts = [[p for p in line if p[3] != "resume"]
                         for line in real(b, r, fields=True)]
                return parts if fields else [[p[:3] for p in line] for line in parts]
            ui.engine.brief_parts = no_resume
            try:
                app.paint_detail()
                await pilot.pause()
            finally:
                ui.engine.brief_parts = real
            self.assertEqual(self.lit(app), [LIVE["sessionId"]], "the session id, before it")

    async def test_a_newer_list_on_an_older_engine_still_copies(self):
        real = ui.engine.brief_parts
        fields = ui.engine.BRIEF_FIELDS

        def old_shape(b, row=None):             # the engine before fields
            return real(b, row)
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        ui.engine.brief_parts = old_shape
        del ui.engine.BRIEF_FIELDS
        try:
            async with app.run_test(size=(300, 50)) as pilot:
                await self.enter(pilot)
                await pilot.press("down")
                await pilot.pause()
                app.paint_detail()
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(adapter.copied, ["webshop"])
        finally:
            ui.engine.brief_parts = real
            ui.engine.BRIEF_FIELDS = fields

    async def test_a_field_that_goes_is_followed_by_the_next_even_if_its_value_is_elsewhere(self):
        collector = FakeCollector()
        brief = collector.brief_value
        collector.brief_value = dict(brief, title="webshop-e9")      # the title says the name
        app = self.app(collector=collector)
        async with app.run_test(size=(300, 50)) as pilot:
            await self.enter(pilot)
            box = app.query_one("#brief")
            for _ in range(30):                                       # to the name, on the aka line
                await pilot.press("down")
                await pilot.pause()
                if self.lit(app) == ["webshop-e9"] and box.fields.get(box.lit) == "name":
                    break
            app.collector.brief_value = dict(app.collector.brief_value,
                                             aka=dict(brief["aka"], name=""))
            app.paint_detail()
            await pilot.pause()
            self.assertEqual(self.lit(app), ["/Users/x/webshop"], "the cwd, not up to the title")


class TestTheDetailThatCoversTheWindow(UiTest):
    """Below UI_WIDE the detail covers the list. Browsing a list you cannot see
    is no use there: → opens the detail with the keys in it, one ← closes it."""

    lit = TestTheKeysGoIntoTheDetail.lit

    async def test_right_opens_it_with_the_keys_on_the_first_value(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIs(app.focused, app.query_one("#brief"))
            self.assertEqual(self.lit(app), ["aaaa"])
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(self.lit(app), ["webshop"])
            self.assertEqual(app.selected, LIVE["sessionId"], "no hidden list moved")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.copied, ["webshop"])
            self.assertEqual(adapter.asked, [])

    async def test_one_left_closes_it(self):
        for key in ("left", "escape"):
            with self.subTest(key=key):
                app = self.app()
                async with app.run_test(size=(100, 40)) as pilot:
                    await pilot.pause()
                    await pilot.press("right")
                    await pilot.pause()
                    await pilot.press(key)
                    await pilot.pause()
                    await pilot.pause()
                    self.assertFalse(app.query_one("#detail").display)
                    self.assertTrue(app.query_one("#list").display)
                    self.assertIsInstance(app.focused, ui.Row)
                    self.assertEqual(app.selected, LIVE["sessionId"])

    async def test_a_window_that_narrows_gives_the_detail_the_keys(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIsInstance(app.focused, ui.Row)                      # control
            await pilot.resize_terminal(100, 40)
            await pilot.pause(0.3)
            self.assertIs(app.focused, app.query_one("#brief"))
            self.assertEqual(self.lit(app), ["aaaa"])

    async def test_side_by_side_keeps_the_finder_keys(self):                  # control
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIsInstance(app.focused, ui.Row)
            self.assertEqual(self.lit(app), [])

    async def test_a_refresh_never_takes_the_keys_out_of_the_search_box(self):
        app = self.app()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            box = app.query_one("#search")
            self.assertIs(app.focused, box)                                 # control
            app.detail_open, app.detail_mode = True, "brief"
            app.paint_detail()                  # the refresh, with the detail up
            await pilot.pause()
            self.assertIs(app.focused, box, "you are typing")

    async def test_the_processes_screen_over_a_narrow_window_stays_whole(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            await pilot.pause()
            detail = app.query_one("#detail")
            self.assertTrue(app.detail_open)
            self.assertEqual(app.detail_mode, "procs")
            self.assertEqual(detail.display, app.detail_open)
            chosen = app.selected
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.selected, chosen, "↓ scrolls the processes, no hidden list")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(adapter.asked, [], "no jump to a session you cannot see")
            self.assertIn("Esc for the list", self.screen_text(app))
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.detail_open)
            self.assertFalse(detail.display)
            self.assertTrue(app.query_one("#list").display)

    async def test_a_left_that_races_a_rebuild_closes_the_detail_whole(self):
        new = row("dddd4444-0000-4000-8000-000000000004", "busy", title="New one")
        app = self.app()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            self.assertIs(app.focused, app.query_one("#brief"))                # control
            app.show(ui.Fleet([LIVE, BUSY, new], True, "12:00:01"))
            app.query_one("#brief").action_leave()  # ← before the rebuild has painted
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            self.assertFalse(app.detail_open)
            self.assertFalse(app.query_one("#detail").display)
            self.assertTrue(app.query_one("#list").display)

    async def test_after_a_search_the_narrow_detail_keeps_the_keys(self):
        app = self.app()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            await pilot.press("i", "enter")
            await pilot.pause()
            await pilot.pause()
            self.assertTrue(app.query_one("#detail").display, "the detail stays up")
            self.assertIsNot(type(app.focused), ui.Row, "not on a list you cannot see")
            chosen = app.selected
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.selected, chosen)


class TestOneCollectAtATime(UiTest):
    """2026-09-29: a collect stuck on a slow iTerm2 did not stop the next tick
    from starting another - `exclusive` cancels the worker, not its thread - and
    each one sent iTerm2 another Apple Event. One collect runs at a time; a look
    asked for meanwhile runs once when it finishes, so no change is lost."""

    class Blocking(FakeCollector):
        def __init__(self):
            super().__init__()
            self.go = threading.Event()
            self.lock = threading.Lock()
            self.running = self.most = 0

        def fleet(self):
            with self.lock:
                self.running += 1
                self.most = max(self.most, self.running)
            self.go.wait(10)
            with self.lock:
                self.running -= 1
            return super().fleet()

    async def settle(self, pilot, collector, calls):
        for _ in range(100):
            await pilot.pause(0.02)
            if collector.calls >= calls and collector.running == 0:
                return

    async def test_ticks_during_a_slow_collect_start_no_second_one(self):
        collector = self.Blocking()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            for _ in range(3):
                app.collect()
            await pilot.pause(0.1)
            self.assertEqual(collector.most, 1)
            collector.go.set()
            await self.settle(pilot, collector, 2)
            await pilot.pause(0.2)
            self.assertEqual(collector.most, 1)
            self.assertEqual(collector.calls, 2, "the asks made meanwhile run once, after")

    async def test_a_collect_after_the_last_one_ended_runs(self):        # control
        collector = self.Blocking()
        collector.go.set()
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await self.settle(pilot, collector, 1)
            app.collect()
            await self.settle(pilot, collector, 2)
            self.assertEqual(collector.calls, 2)


class TestARefreshAfterAKillWaitsItsTurn(UiTest):
    """After a kill the list reads the world again - through collect(), so it
    never runs beside a tick's collect on the same cache."""

    class Box:
        def show_result(self, lines):
            self.lines = lines

    async def test_a_refresh_after_a_kill_does_not_run_beside_a_collect(self):
        collector = TestOneCollectAtATime.Blocking()
        collector.kill_loops = lambda row: ["killed"]
        app = self.app(collector=collector)
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            app.loop_killing(self.Box(), dict(LIVE))
            await pilot.pause(0.2)
            self.assertEqual(collector.most, 1)
            collector.go.set()
            for _ in range(100):
                await pilot.pause(0.02)
                if collector.calls >= 2 and collector.running == 0:
                    break
            self.assertEqual(collector.most, 1)
            self.assertGreaterEqual(collector.calls, 2, "the refresh still happened")


SECRET = "/Users/x/secret-project/.env"


class TestTheCollectorPassesTheReportOn(unittest.TestCase):
    """The list learns from the report whether an iTerm2 session missed its
    pane: the real Collector must hand it on to reopen_saved (2026-09-30)."""

    def test_the_report_reaches_reopen_saved(self):
        import ccwho as runner

        def reopen(path=None, report=None):
            report["iterm_windows"] = 2
            return "reopened 2: all in new windows"
        report = {}
        with mock.patch.object(runner, "reopen_saved", side_effect=reopen):
            said = ui.Collector().restore("/r/x.json", report=report)
        self.assertEqual((said, report), ("reopened 2: all in new windows", {"iterm_windows": 2}))


class TestAnErrorSaysItsTypeOnly(unittest.TestCase):
    """An error's text can hold a path or a command line: a message says what
    failed and the error's type, never its text (the rule of the kill path,
    2026-09-29, for every message the list shows)."""

    def check(self, said, words):
        self.assertIn(words, said)
        self.assertNotIn(SECRET, said)

    def test_the_fleet_read(self):
        # fleet() reloads the engine first: a reload would put the real collect back
        with mock.patch.object(ui.engine, "reload_all"), \
                mock.patch.object(ui.engine, "collect", side_effect=OSError(SECRET)):
            fleet = ui.Collector().fleet()
        self.check(fleet.error, "could not read the fleet (OSError)")

    def test_the_engine_reload(self):
        c = ui.Collector()
        with mock.patch.object(ui.engine, "reload_all", side_effect=RuntimeError(SECRET)):
            c.reload()
        self.check(c.reload_error, "engine reload failed (RuntimeError)")

    def test_a_reopen(self):
        import ccwho as runner
        with mock.patch.object(runner, "reopen_saved", side_effect=OSError(SECRET)):
            said = ui.Collector().restore("/r/x.json")
        self.check(said, "could not reopen (OSError)")

    def test_iterm2_and_pbcopy(self):
        import ccwho as runner
        a = ui.Adapter()
        with mock.patch.object(subprocess, "run", side_effect=OSError(SECRET)), \
                mock.patch.object(runner, "window_app", return_value=ui.engine.terms.ITERM2):
            self.check(a.attach("claude attach aaaa1111"), "could not reach iTerm2 (OSError)")
            self.check(a.focus({"tty": "ttys022"}), "could not reach iTerm2 (OSError)")
            self.check(a.copy("x"), "could not run pbcopy (OSError)")



class TestTheListJumpsToTheAppThatShowsTheRow(unittest.TestCase):
    """Enter on a row asks the app whose tab shows it (terms.focus): a
    Terminal.app row never asks iTerm2 (D9)."""

    def test_a_terminal_app_row(self):
        calls = []
        with mock.patch.object(subprocess, "run", side_effect=lambda argv, **k: calls.append(argv) or
                               subprocess.CompletedProcess(argv, 0, stdout="focused /dev/ttys050\n")):
            said = ui.Adapter().focus({"tty": "ttys050", "terminal": "terminal"})
        self.assertEqual(said, "focused /dev/ttys050")
        # Terminal.app's own script, the tty its argument: not whatever
        # jump_args says now, which is what a mistake there would change
        self.assertEqual(calls, [["osascript", "-e", ui.engine.terms._TERMINAL_JUMP, "/dev/ttys050"]])

    def test_an_iterm2_row(self):                                                  # control
        calls = []
        with mock.patch.object(subprocess, "run", side_effect=lambda argv, **k: calls.append(argv) or
                               subprocess.CompletedProcess(argv, 0, stdout="focused /dev/ttys024\n")):
            ui.Adapter().focus({"tty": "ttys024", "terminal": "iterm2"})
        self.assertEqual(calls, [["osascript", ui.engine.terms.HERE + "/jump.applescript", "/dev/ttys024"]])

    def test_a_tty_no_app_shows_asks_no_app(self):
        with mock.patch.object(subprocess, "run") as run:
            said = ui.Adapter().focus({"tty": "ttys042", "terminal": ""})
        run.assert_not_called()
        self.assertIn("no terminal app", said)



class TestTheListAttachesInTheAppTheSessionWasIn(unittest.TestCase):
    """Enter on a running session with no window opens one (`claude attach`)
    in the app ccwho.window_app picks for its session (D6)."""

    def test_a_terminal_app_window(self):
        import ccwho as runner
        calls = []
        with mock.patch.object(runner, "window_app", return_value=ui.engine.terms.TERMINAL) as pick, \
                mock.patch.object(subprocess, "run", side_effect=lambda argv, **k: calls.append(argv) or
                                  subprocess.CompletedProcess(argv, 0, stdout="")):
            said = ui.Adapter().attach("claude attach aaaa1111", row={"sessionId": "aaaa1111"})
        pick.assert_called_once_with("aaaa1111")
        self.assertEqual(calls, [["osascript", "-e",
                                  ui.engine.terms.TERMINAL.run_script("claude attach aaaa1111")]])
        self.assertEqual(said, "attached it in a new window")


class TestAnErrorOnScreenSaysItsTypeOnly(UiTest):
    async def test_a_copy_that_raised(self):
        class Broken(FakeAdapter):
            def copy(self, text):
                raise OSError(SECRET)
        app = self.app(adapter=Broken())
        async with app.run_test(size=(300, 50)) as pilot:
            await pilot.pause()
            app.action_copy_value("x")
            await pilot.pause()
            self.assertIn("could not copy (OSError)", app.status)
            self.assertNotIn(SECRET, app.status)

    async def test_the_saves_read(self):
        def broken(s, live_ids=()):
            raise OSError(SECRET)
        real = FakeCollector.save_points
        FakeCollector.save_points = broken
        self.addCleanup(setattr, FakeCollector, "save_points", real)
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("o")
            await app.workers.wait_for_complete()
            await pilot.pause()
            header = str(app.query_one("#header").content)
            self.assertIn("could not read the saves (OSError)", header)
            self.assertNotIn(SECRET, header)


class TestTheSpawnRuleOnTheListsPython(unittest.TestCase):
    """The list sends launches (o) on its own Python: the spawn rule ccwho
    reads from CPython's frames and fields sorts errors there too."""

    def test_it_sorts(self):
        import os
        import shutil
        import sys
        import tempfile
        import ccwho
        import testkit
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = subprocess.run([sys.executable, "-c", testkit.SPAWN_RULE_CHECK,
                            os.path.dirname(os.path.abspath(ccwho.__file__))],
                           capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", CCWHO_DIR=tmp))
        self.assertEqual(r.stdout.split(), testkit.SPAWN_RULE_SORTS, r.stderr[-800:])


class TestAFocusAfterTheListIsGone(UiTest):
    """A row can take the focus while the app is torn down, after the list is
    gone (a collect that ends as the list quits): not a choice, and no
    error."""

    async def test_it_selects_nothing(self):
        import types
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            row = list(app.query(ui.Row))[-1]
            before = app.selected
            self.assertNotEqual(before, row.row.get("sessionId", ""))      # a choice it could make
            await app.query_one("#list").remove()
            app.followed_focus(types.SimpleNamespace(widget=row))
            self.assertEqual(app.selected, before)

    async def test_while_it_is_hidden(self):
        # focus moved by hiding a container is not a choice either
        import types
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            row = list(app.query(ui.Row))[-1]
            before = app.selected
            app.query_one("#list").display = False
            app.followed_focus(types.SimpleNamespace(widget=row))
            self.assertEqual(app.selected, before)
            self.assertNotEqual(before, row.row.get("sessionId", ""))

    async def test_while_it_is_there(self):                                    # control
        import types
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            row = list(app.query(ui.Row))[-1]
            app.followed_focus(types.SimpleNamespace(widget=row))
            self.assertEqual(app.selected, row.row.get("sessionId", ""))


ENDED_SID = "71be8658-abb5-45be-9749-81ff1126388e"
ENDED_ENTRY = {"sessionId": ENDED_SID, "project": "webshop", "cwd": "/Users/x/webshop",
               "title": "webshop pull request 207 CI speed", "recap": "the CI flake, fixed",
               "recap_ts": "2026-09-27T16:00:00.000Z", "turns_since_recap": 2,
               "you_said": "fix the CI", "opened": "fix the CI", "last_any": "",
               "last_ts": "2026-09-27T16:29:54.470Z", "entrypoint": "cli",
               "path": f"/Users/x/.claude/projects/-Users-x-webshop/{ENDED_SID}.jsonl"}


class TestTheSearchFindsASessionThatEnded(UiTest):
    """The owner stopped a session, copied its resume id wrong, and no part of
    that id found anything here (2026-10-04): the list had only the running
    sessions. While you search, the ended ones the session index knows show
    under them, under ENDED - found by any word `ccwho ls` finds them by, a
    part of the id too. Enter on one reopens it in a new window."""

    def collector(self, fleet=None):
        c = FakeCollector(fleet=fleet)
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY)}
        return c

    async def until(self, pilot, done, wait=2.0):
        """The index is read off the UI thread: wait for what it brings."""
        for _ in range(int(wait / 0.05)):
            if done():
                return True
            await pilot.pause(0.05)
        return done()

    async def search(self, pilot, text):
        await pilot.press("slash")
        await pilot.pause()
        for ch in text:
            await pilot.press(ch)
        await pilot.pause()

    async def test_part_of_its_id_finds_it(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            self.assertNotIn("ENDED", self.screen_text(app), "not while you do not search")
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)),
                            self.screen_text(app))
            text = self.screen_text(app)
            self.assertIn("webshop pull request 207", text)
            self.assertIn("ended ", text)
            self.assertNotIn("no session matches", text)
            self.assertNotIn("Issue 204", text, "the running ones still narrow")

    async def test_escape_takes_it_away(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("escape")
            await pilot.pause()
            text = self.screen_text(app)
            self.assertNotIn("ENDED", text)
            self.assertIn("Issue 204", text)

    async def test_the_header_counts_the_running_ones_as_before(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            header = str(app.query_one("#header").content)
            self.assertIn("0 of 2 + 1 ended", header)
            # the counts before the search are of the sessions that run
            self.assertNotIn("ended", header.split("search ")[0])

    async def test_a_scan_that_finds_it_running_again_takes_it_out_of_ended(self):
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            # resumed somewhere: the next scan has it running
            live = row(ENDED_SID, "stopped", title="webshop pull request 207 CI speed",
                       tab_title="")
            app.show(ui.Fleet([live, BUSY], True, "12:00:05"))
            await pilot.pause()
            self.assertNotIn("ENDED", self.screen_text(app))
            self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()], [ENDED_SID])

    async def test_the_index_is_read_only_when_you_search(self):
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            self.assertEqual(c.index_calls, 0)
            await self.search(pilot, "be86")
            self.assertTrue(await self.until(pilot, lambda: c.index_calls >= 1))

    async def read(self, pilot, app, c):
        """Until the index the search asked for is back: an absence checked
        before it is back checks nothing."""
        self.assertTrue(await self.until(
            pilot, lambda: c.index_calls >= 1 and not app.index_reading))
        await pilot.pause()

    async def test_a_search_it_does_not_match_shows_no_ended_group(self):     # control
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "release")
            await self.read(pilot, app, c)
            text = self.screen_text(app)
            self.assertIn("Release queue", text)
            self.assertNotIn("ENDED", text)

    async def test_a_running_session_is_shown_once(self):
        live = row(ENDED_SID, "stopped", title="webshop pull request 207 CI speed",
                   tab_title="")
        c = self.collector(fleet=ui.Fleet([live, BUSY], True, "12:00:00"))
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            await self.read(pilot, app, c)
            self.assertNotIn("ENDED", self.screen_text(app))
            self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()], [ENDED_SID])

    async def test_enter_reopens_it(self):
        adapter, c = FakeAdapter(), self.collector()
        app = self.app(collector=c, adapter=adapter)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")          # out of the box, onto its row
            await pilot.pause()
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: c.reopened))
            self.assertEqual(c.reopened, [ENDED_SID])
            self.assertEqual(adapter.asked, [], "no window to go to: none is asked for")
            self.assertEqual(adapter.attached, [])
            self.assertTrue(await self.until(
                pilot, lambda: "reopened" in str(app.query_one("#header").content)))

    async def test_enter_on_a_running_one_still_goes_to_it(self):             # control
        adapter, c = FakeAdapter(), self.collector()
        app = self.app(collector=c, adapter=adapter)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "release")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(adapter.asked, [BUSY["sessionId"]])
            self.assertIsNone(c.reopened)

    async def test_x_on_it_says_it_has_ended(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ui.ChoiceBox)
            header = str(app.query_one("#header").content)
            self.assertIn("it has ended", header)
            self.assertNotIn("end it in its window", header)

    async def test_an_index_that_cannot_be_read_leaves_the_search_working(self):
        c = self.collector()

        def broken():
            c.index_calls += 1
            raise OSError("index unreadable")
        c.index = broken
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "release")
            self.assertTrue(await self.until(pilot, lambda: c.index_calls >= 1))
            await pilot.pause()
            self.assertTrue(app.is_running)
            self.assertIn("Release queue", self.screen_text(app))


class TestTheEndedSessionsArriveAfterYouType(UiTest):
    """The first index build reads every transcript (~11 s): the words are
    typed long before it lands. When it lands, the ENDED group shows - no
    further key needed."""

    async def test_the_index_landing_late_still_shows_them(self):
        gate = threading.Event()
        c = FakeCollector()
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY)}
        real = c.index

        def slow():
            gate.wait(5)
            return real()
        c.index = slow
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            for ch in "be8658":
                await pilot.press(ch)
            await pilot.pause(0.2)
            self.assertNotIn("ENDED", self.screen_text(app), "not read yet")
            gate.set()
            for _ in range(40):
                if "ENDED" in self.screen_text(app):
                    break
                await pilot.pause(0.05)
            self.assertIn("ENDED", self.screen_text(app))

    async def test_while_it_is_read_nothing_matching_is_not_said_yet(self):
        # eleven seconds of "no session matches" is wrong about the one
        # session you are looking for
        gate = threading.Event()
        c = FakeCollector()
        real = c.index

        def slow():
            gate.wait(5)
            return real()
        c.index = slow
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            for ch in "zzzz":
                await pilot.press(ch)
            await pilot.pause(0.2)
            text = self.screen_text(app)
            gate.set()
            self.assertIn("reading the ended sessions", text)
            self.assertNotIn("no session matches", text)
            for _ in range(40):
                if "no session matches" in self.screen_text(app):
                    break
                await pilot.pause(0.05)
            self.assertIn("no session matches 'zzzz'", self.screen_text(app),
                          "once it is read - and all of what you typed")
            self.assertNotIn("reading the ended sessions", self.screen_text(app))

    async def test_an_index_that_cannot_be_read_says_nothing_matches(self):
        c = FakeCollector()

        def broken():
            c.index_calls += 1
            raise OSError("index unreadable")
        c.index = broken
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            for ch in "zzzz":
                await pilot.press(ch)
            for _ in range(40):
                if "no session matches" in self.screen_text(app):
                    break
                await pilot.pause(0.05)
            self.assertIn("no session matches", self.screen_text(app))
            self.assertNotIn("reading the ended sessions", self.screen_text(app))


class TestTheCollectorReadsTheIndexAndReopens(unittest.TestCase):
    """The list's real doors to ccwho's own index and `open`."""

    def test_it_reads_the_index_quietly(self):
        import ccwho as runner
        asked = []
        with mock.patch.object(runner, "fresh_index",
                               lambda quiet=False: asked.append(quiet) or {"x": {}}):
            self.assertEqual(ui.Collector().index(), {"x": {}})
        self.assertEqual(asked, [True], "a first build prints to a terminal the list owns")

    def test_it_reopens_by_the_session_id(self):
        import ccwho as runner
        asked = []
        with mock.patch.object(runner, "reopen_ended",
                               lambda sid: asked.append(sid) or "reopened it"):
            said = ui.Collector().reopen_ended({"sessionId": ENDED_SID})
        self.assertEqual((asked, said), ([ENDED_SID], "reopened it"))

    def test_a_reopen_that_raises_is_said_by_its_type(self):
        import ccwho as runner

        def boom(sid):
            raise RuntimeError("/Users/x/secret")
        with mock.patch.object(runner, "reopen_ended", boom):
            said = ui.Collector().reopen_ended({"sessionId": ENDED_SID})
        self.assertEqual(said, "could not reopen (RuntimeError)")


def ended_entry(sid, **kw):
    return dict(ENDED_ENTRY, sessionId=sid,
                path=f"/Users/x/.claude/projects/-Users-x-webshop/{sid}.jsonl", **kw)


class GatedFleetCollector(FakeCollector):
    """The first scan waits for the test: the list as it is before it lands."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.gate = threading.Event()

    def fleet(self):
        self.gate.wait(5)
        return super().fleet()


class TestEndedRowsAfterTheFirstReview(UiTest):
    """Review 1 of the search-ended slice: an ENDED row only from a list that
    knows what runs; Enter on one blinks and holds the list, as a jump does;
    the footer names the reopen; one index read at a time; a failed read keeps
    the last good one; the header counts every ended match."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search, read = _T.until, _T.search, _T.read

    def collector(self, fleet=None, cls=FakeCollector):
        c = cls(fleet=fleet)
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY),
                         BUSY["sessionId"]: ended_entry(BUSY["sessionId"], title="Release queue")}
        return c

    async def test_a_list_that_could_not_be_read_shows_no_ended_row(self):
        c = self.collector(fleet=ui.Fleet([], False, "", "could not read the fleet (OSError)"))
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "bbbb2222")
            await self.read(pilot, app, c)
            # BUSY may well run: nothing says it does not
            self.assertNotIn("ENDED", self.screen_text(app))
            self.assertNotIn("ended", str(app.query_one("#header").content))

    async def test_before_the_first_scan_no_ended_row_and_after_it_one(self):
        c = self.collector(fleet=ui.Fleet([BUSY], True, "12:00:00"), cls=GatedFleetCollector)
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await pilot.pause()
                await self.search(pilot, "bbbb2222")
                await self.read(pilot, app, c)
                self.assertNotIn("ENDED", self.screen_text(app), "it runs - not known yet")
            finally:
                c.gate.set()
            await pilot.pause()
            app.query_one("#search").value = "be8658"
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)),
                            "control: the scan is in, and be86 does not run")

    async def test_enter_blinks_the_row_and_holds_the_list_until_it_is_reopened(self):
        gate, c = threading.Event(), self.collector()
        real = c.reopen_ended

        def slow(row):
            gate.wait(5)
            return real(row)
        c.reopen_ended = slow
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await pilot.pause()
                await self.search(pilot, "be8658")
                self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.acting, ENDED_SID)
                widget = next(w for w in app.rows_on_screen()
                              if w.row.get("sessionId") == ENDED_SID)
                self.assertTrue(widget.has_class("acting"))
                later = ui.Fleet([LIVE, BUSY], True, "12:00:09")
                app.show(later)
                self.assertIs(app.held, later, "nothing moves while it opens")
            finally:
                gate.set()
            self.assertTrue(await self.until(pilot, lambda: not app.acting))
            self.assertIsNone(app.held)

    async def test_the_status_says_the_short_id_and_the_title(self):
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            header = lambda: str(app.query_one("#header").content)
            self.assertTrue(await self.until(pilot, lambda: "reopened" in header()))
            self.assertIn("reopened 71be", header())
            self.assertIn("webshop pull request 207", header())
            self.assertNotIn(ENDED_SID, header())

    def enter_says(self, app):
        """What the footer on screen says Enter does: its drawn keys, not
        active_bindings - that asks check_action afresh on every read."""
        said = [k.description for k in app.query("FooterKey") if k.key == "enter"]
        return said[0] if len(said) == 1 else said or None

    async def test_the_footer_says_enter_reopens_an_ended_row(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(self.enter_says(app), "go to")                    # control
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")              # out of the box, onto the row
            await pilot.pause()
            self.assertEqual(self.enter_says(app), "resume")

    async def test_a_click_on_an_ended_row_reopens_it(self):
        adapter, c = FakeAdapter(), self.collector()
        app = self.app(collector=c, adapter=adapter)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            widget = next(w for w in app.rows_on_screen() if w.row.get("sessionId") == ENDED_SID)
            await pilot.click(widget)
            self.assertTrue(await self.until(pilot, lambda: c.reopened))
            self.assertEqual(c.reopened, [ENDED_SID])
            self.assertEqual((adapter.asked, adapter.attached), ([], []))

    async def test_the_header_counts_every_ended_match_not_the_ten_shown(self):
        c = FakeCollector()
        c.index_value = {sid: ended_entry(sid, title="old work") for sid in
                         (f"{i:08x}-0000-4000-8000-000000000000" for i in range(12))}
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "old work")
            await self.read(pilot, app, c)
            self.assertIn("+ 12 ended", str(app.query_one("#header").content))

    async def test_a_read_that_fails_keeps_the_last_good_index(self):
        c = self.collector()
        good = c.index

        def then_broken():
            c.index = broken
            return good()

        def broken():
            c.index_calls += 1
            raise OSError("index unreadable")
        c.index = then_broken
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("escape")
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: c.index_calls >= 2
                                             and not app.index_reading))
            await pilot.pause()
            self.assertIn("ENDED", self.screen_text(app))

    async def test_a_second_search_while_the_index_is_read_does_not_read_it_again(self):
        gate, c = threading.Event(), FakeCollector()
        real = c.index

        def slow():
            c.entered = getattr(c, "entered", 0) + 1
            gate.wait(5)
            return real()
        c.index = slow
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await pilot.pause()
                await self.search(pilot, "zz")
                await pilot.press("escape")
                await pilot.pause()
                await self.search(pilot, "zz")
                await pilot.pause(0.2)
                self.assertEqual(getattr(c, "entered", 0), 1, "one build at a time")
                self.assertIn("reading the ended sessions", self.screen_text(app))
            finally:
                gate.set()
            self.assertTrue(await self.until(
                pilot, lambda: "no session matches" in self.screen_text(app)))

    async def test_a_list_read_without_its_source_shows_no_ended_row(self):
        # read, at a time, but `claude agents` did not answer: what runs is not known
        c = self.collector(fleet=ui.Fleet([], False, "12:00:00",
                                          "cannot read the session list - run `ccwho doctor`"))
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "bbbb2222")
            await self.read(pilot, app, c)
            self.assertNotIn("ENDED", self.screen_text(app))

    async def test_the_footer_follows_a_reopened_row_out_of_ended(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.enter_says(app), "resume")
            # it runs again: the scan has it, the same widget moves out of ENDED
            live = row(ENDED_SID, "stopped", title="webshop pull request 207 CI speed",
                       tab_title="")
            app.show(ui.Fleet([live, BUSY], True, "12:00:09"))
            await pilot.pause()
            await pilot.pause()
            self.assertNotIn("ENDED", self.screen_text(app))
            self.assertEqual(self.enter_says(app), "go to")


class TestEndedRowsAfterTheSecondReview(UiTest):
    """Review 2 of the search-ended slice: why a reopen did not happen can be
    read in a narrow window; a second Enter does not end the first reopen's
    blink; a session the index finds by what it was about stays when it runs;
    an index read that never returns does not block the next; the guards and
    the look a jump has, a reopen has too."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search, read = _T.until, _T.search, _T.read
    collector = _T.collector

    async def ended_row_selected(self, pilot, app, q="be8658"):
        await pilot.pause()
        await self.search(pilot, q)
        self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
        await pilot.press("enter")              # out of the box, onto the row
        await pilot.pause()

    def drawn(self, widget):
        return "\n".join(widget.render_line(y).text for y in range(widget.size.height))

    async def test_a_failed_reopen_says_why_where_a_narrow_window_shows_it(self):
        c = self.collector()
        c.reopen_answer = (f"not reopening {ENDED_SID} - cwd is gone:"
                           " /private/var/folders/ab/T/tmp1")
        app = self.app(collector=c)
        async with app.run_test(size=(100, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            banner = app.query_one("#banner")
            self.assertTrue(await self.until(pilot, lambda: banner.display))
            await pilot.pause()
            shown = self.drawn(banner) + self.drawn(app.query_one("#header"))
            self.assertIn("cwd is gone", self.drawn(banner))
            self.assertIn("71be", shown)
            self.assertNotIn(ENDED_SID, shown, "the short id, as the row shows it")
            self.assertFalse(app.acting, "it is over")

    async def test_a_reopen_that_worked_leaves_the_warning_line_alone(self):      # control
        app = self.app(collector=self.collector())
        async with app.run_test(size=(100, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: "reopened" in app.status))
            await pilot.pause()
            self.assertFalse(app.query_one("#banner").display)

    async def test_a_second_enter_while_it_reopens_does_not_end_the_blink(self):
        gate, c = threading.Event(), self.collector()
        real, calls = c.reopen_ended, []

        def slow(row):
            calls.append(row.get("sessionId"))
            gate.wait(5)
            return real(row)
        c.reopen_ended = slow
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await self.ended_row_selected(pilot, app)
                await pilot.press("enter")
                await pilot.pause(0.2)
                await pilot.press("enter")
                await pilot.pause(0.2)
                self.assertEqual(calls, [ENDED_SID], "one reopen")
                self.assertEqual(app.acting, ENDED_SID, "the first still runs")
                later = ui.Fleet([LIVE, BUSY], True, "12:00:09")
                app.show(later)
                self.assertIs(app.held, later)
            finally:
                gate.set()
            self.assertTrue(await self.until(pilot, lambda: not app.acting))

    async def test_a_session_found_by_what_it_was_about_stays_when_it_runs(self):
        c = FakeCollector()
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY, you_said="flamingo deploy")}
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "flamingo")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            # reopened: the scan has it running - no word of "flamingo" on its row
            live = row(ENDED_SID, "stopped", title="webshop pull request 207 CI speed",
                       tab_title="")
            app.show(ui.Fleet([live, BUSY], True, "12:00:05"))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()], [ENDED_SID])
            self.assertNotIn("ENDED", self.screen_text(app))
            self.assertIn("STOPPED", self.screen_text(app), "in its running group")

    async def test_an_index_read_that_never_returns_is_asked_again_after_a_while(self):
        gate, c, calls = threading.Event(), FakeCollector(), []

        def hung():
            calls.append(1)
            gate.wait(5)
            return {}
        c.index = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zz")
                    await pilot.pause(0.3)
                    await pilot.press("escape")
                    await pilot.pause()
                    await self.search(pilot, "zz")
                    await pilot.pause(0.2)
                    self.assertEqual(len(calls), 2, "past its patience, the read is asked again")
                finally:
                    gate.set()

    async def test_narrow_with_the_process_screen_enter_does_not_reopen(self):
        # the process screen covers the list: Enter would act on a row you cannot see
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(100, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            self.assertTrue(app.on_ended())
            await pilot.press("p")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(app.detail_mode, "procs")
            await pilot.press("enter")
            await pilot.pause(0.3)
            self.assertIsNone(c.reopened)
            self.assertIn("Esc for the list", app.status)

    async def test_it_looks_again_soon_after_a_reopen(self):
        c = self.collector()
        app = self.app(collector=c)
        with mock.patch.object(ui, "AFTER_A_JUMP", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await self.ended_row_selected(pilot, app)
                await pilot.pause(0.3)
                before = c.calls
                await pilot.press("enter")
                self.assertTrue(await self.until(pilot, lambda: c.reopened))
                self.assertTrue(await self.until(pilot, lambda: c.calls > before, wait=1.0),
                                "a scan soon after the reopen")

    async def test_a_new_index_with_the_same_words_and_list_is_searched_anew(self):
        # the second read comes back after the words are typed: the same search
        # text and the same scan, searched in the last index until then
        c, gate = self.collector(), threading.Event()
        real = c.index
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await pilot.pause()
                await self.search(pilot, "be8658")
                await self.read(pilot, app, c)
                await pilot.press("escape")
                await pilot.pause()
                new = "cccc3333-0000-4000-8000-000000000003"
                c.index_value = dict(c.index_value,
                                     **{new: ended_entry(new, title="notes on be8658")})

                def later():
                    gate.wait(5)
                    return real()
                c.index = later
                await self.search(pilot, "be8658")
                await pilot.pause(0.2)
                self.assertIn("ENDED", self.screen_text(app), "from the last index")
                self.assertNotIn("notes on be8658", self.screen_text(app), "not read yet")
            finally:
                gate.set()
            self.assertTrue(await self.until(pilot, lambda: "notes on be8658" in self.screen_text(app)))

    async def test_after_a_reopen_lands_the_next_enter_reopens_again(self):
        c = self.collector()
        c.reopen_answer = f"not reopening {ENDED_SID} - cwd is gone: /x"
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: c.reopened and not app.acting))
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: len(c.reopened or []) == 2),
                            "the first one is over: the next Enter is not held back")


def attribute_clashes(source, namespace):
    """Every `self.<name> = ...` in a class of `source` where <name> is a method
    of that class - its own, or one it inherits (Textual's): `namespace` holds
    the classes, built."""
    import ast
    clashes = []
    for cls in (n for n in ast.parse(source).body if isinstance(n, ast.ClassDef)):
        own = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        real = namespace.get(cls.name)
        methods = own | {n for n in dir(real) if not n.startswith("__")
                         and callable(getattr(real, n, None))}
        for node in ast.walk(cls):
            targets = (node.targets if isinstance(node, ast.Assign) else
                       [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else [])
            for t in targets:
                for e in (t.elts if isinstance(t, ast.Tuple) else [t]):
                    if (isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name)
                            and e.value.id == "self" and e.attr in methods):
                        clashes.append(f"{cls.name}.{e.attr} (line {node.lineno})")
    return clashes


class TestNoAttributeHidesAMethod(UiTest):
    """Review 3: `self.reopening = ""` hid the worker `reopening(path)` that `o`
    starts - every reopen of a save took the list down. No class here may set
    an attribute named as one of its methods, its own or Textual's."""

    def test_no_self_assignment_is_named_as_a_method(self):
        with open(ui.__file__) as fh:
            self.assertEqual(attribute_clashes(fh.read(), vars(ui)), [])

    def test_the_check_sees_an_own_and_a_textual_clash(self):                 # control
        src = ("from textual.app import App\n"
               "class A:\n    def go(self):\n        self.go = 1\n"
               "class B(App):\n    def x(self):\n        self.notify = 1\n")
        built = {}
        exec(src, built)
        self.assertEqual(attribute_clashes(src, built), ["A.go (line 4)", "B.notify (line 7)"])

    async def test_once_running_no_attribute_hides_a_method(self):
        # what the source cannot show: a name set by setattr, or by Textual
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            kind = type(app)
            self.assertEqual(sorted(n for n in vars(app) if not n.startswith("__")
                                    and callable(getattr(kind, n, None))), [])


class TestEndedRowsAfterTheThirdReview(UiTest):
    """Review 3 of the search-ended slice: `o` reopens a save after an ended
    reopen; a path in a reason keeps the whole id; a read that lands after a
    newer one does not replace it."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search, read = _T.until, _T.search, _T.read
    collector = _T.collector
    ended_row_selected = TestEndedRowsAfterTheSecondReview.ended_row_selected

    async def test_o_reopens_a_save_after_an_ended_reopen(self):
        c = self.collector()
        restored = []
        c.restore = lambda path=None, report=None: restored.append(path) or "reopened 1 session(s)"
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: c.reopened and not app.acting))
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("o")
            for _ in range(4):
                await pilot.pause()
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: restored))
            self.assertEqual(restored, [POINTS[0]["path"]])
            self.assertTrue(app.is_running)

    async def test_a_path_in_the_reason_keeps_the_whole_id(self):
        c = self.collector()
        path = f"/Users/x/.ccwho/launching/{ENDED_SID}.json"
        c.reopen_answer = (f"not launching {ENDED_SID} - its claim file cannot be read:"
                           f" {path}. Remove it if no ccwho is launching it")
        app = self.app(collector=c)
        async with app.run_test(size=(200, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            self.assertTrue(await self.until(pilot, lambda: bool(app.note)))
            self.assertIn("not launching 71be -", app.note)
            self.assertIn(path, app.note, "the file to remove, as it is on disk")

    async def test_a_late_read_does_not_replace_the_newer_index(self):
        c, first, calls = FakeCollector(), threading.Event(), []
        old = {ENDED_SID: dict(ENDED_ENTRY)}
        newer = "cccc3333-0000-4000-8000-000000000003"
        new = dict(old, **{newer: ended_entry(newer, title="notes on be8658 later")})

        def index():
            calls.append(1)
            if len(calls) == 1:
                first.wait(5)
                return dict(old)
            return dict(new)
        c.index = index
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "be8658")
                    await pilot.pause(0.3)
                    await pilot.press("escape")
                    await pilot.pause()
                    await self.search(pilot, "be8658")
                    self.assertTrue(await self.until(
                        pilot, lambda: "notes on be8658 later" in self.screen_text(app)))
                finally:
                    first.set()
                await pilot.pause(0.3)
                await pilot.pause()
                self.assertIn("notes on be8658 later", self.screen_text(app),
                              "the older read, landing last, must not take it away")

    async def test_a_late_read_does_not_end_the_newer_ones_reading(self):
        c, first, second, calls = FakeCollector(), threading.Event(), threading.Event(), []

        def index():
            calls.append(1)
            (first if len(calls) == 1 else second).wait(5)
            return {}
        c.index = index
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.3):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zz")
                    await pilot.pause(0.4)              # past its patience
                    await pilot.press("escape")
                    await pilot.pause()
                    await self.search(pilot, "zz")      # a second read, within its own
                    self.assertEqual(len(calls), 2)
                    first.set()                         # the first lands, late
                    await pilot.pause(0.2)
                    # the flag, not reading(): that also counts the patience, and
                    # typing under load outlasts 0.3 s
                    self.assertTrue(app.index_reading, "the second is still out")
                finally:
                    first.set()
                    second.set()

    async def test_a_running_row_found_both_ways_shows_once(self):
        live = row(ENDED_SID, "stopped", title="webshop flamingo", tab_title="")
        c = FakeCollector(fleet=ui.Fleet([live, BUSY], True, "12:00:00"))
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY, you_said="flamingo deploy")}
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "flamingo")
            await self.read(pilot, app, c)
            self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()], [ENDED_SID])
            self.assertIn("1 of 2", str(app.query_one("#header").content))


class TestEndedRowsAfterTheFourthReview(UiTest):
    """Review 4 of the search-ended slice: a list that cannot say what runs
    does not say "no session matches"; reads that never return do not fill the
    thread pool; Enter's word on an ended row is not `o`'s."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search, read = _T.until, _T.search, _T.read
    collector = _T.collector
    enter_says = TestEndedRowsAfterTheFirstReview.enter_says

    async def test_an_unread_list_does_not_say_nothing_matches(self):
        c = self.collector(fleet=ui.Fleet([], False, "", "could not read the fleet (OSError)"))
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            await self.read(pilot, app, c)
            text = self.screen_text(app)
            self.assertNotIn("no session matches", text, "it may well be there")
            self.assertIn("not read yet", text)

    async def test_a_read_list_with_no_match_still_says_so(self):              # control
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "zzzz")
            await self.read(pilot, app, c)
            # once what was said is searched too: half a second after the last key
            self.assertTrue(await self.until(
                pilot, lambda: "no session matches 'zzzz'" in self.screen_text(app)))
            self.assertNotIn("not read yet", self.screen_text(app))

    async def test_reads_that_never_return_take_two_threads_at_most(self):
        gate, c, calls = threading.Event(), FakeCollector(), []

        def hung():
            calls.append(1)
            gate.wait(5)
            return {}
        c.index = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    for _ in range(5):
                        await pilot.press("slash")
                        await pilot.pause(0.15)         # past its patience each time
                        await pilot.press("escape")
                        await pilot.pause()
                    self.assertEqual(len(calls), 2, "one read, and one more if it hangs")
                finally:
                    gate.set()

    async def test_enter_on_an_ended_row_is_not_named_as_o_is(self):
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "be8658")
            self.assertTrue(await self.until(pilot, lambda: "ENDED" in self.screen_text(app)))
            await pilot.press("enter")
            await pilot.pause()
            o_says = [k.description for k in app.query("FooterKey") if k.key == "o"]
            self.assertEqual(self.enter_says(app), "resume")
            self.assertNotIn(self.enter_says(app), o_says)

    async def test_reads_that_come_back_free_their_thread(self):              # control
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            for n in (1, 2, 3):
                await pilot.press("slash")
                self.assertTrue(await self.until(
                    pilot, lambda: c.index_calls == n and not app.index_reading))
                await pilot.press("escape")
                await pilot.pause()
            self.assertEqual(c.index_calls, 3, "every search reads it again")


class TestEndedRowsAfterTheFifthReview(UiTest):
    """Review 5 of the search-ended slice: a list not read says so while the
    index reads too; a read that comes back stale, or was dropped before it
    ran, gives its slot back."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search = _T.until, _T.search

    async def empty_text_while_the_index_reads(self, fleet=None, gated=False):
        gate = threading.Event()
        c = (GatedFleetCollector if gated else FakeCollector)(fleet=fleet)

        def index():
            gate.wait(5)
            return {}
        c.index = index
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            try:
                await pilot.pause()
                await self.search(pilot, "be8658")
                await pilot.pause(0.2)
                return self.screen_text(app)
            finally:
                gate.set()
                if gated:
                    c.gate.set()

    async def test_an_unreadable_list_while_the_index_reads(self):
        text = await self.empty_text_while_the_index_reads(
            fleet=ui.Fleet([], False, "", "could not read the fleet (OSError)"))
        self.assertNotIn("no running session matches", text)
        self.assertNotIn("no session matches", text)
        self.assertIn("not read yet", text)

    async def test_the_first_scan_not_back_while_the_index_reads(self):
        text = await self.empty_text_while_the_index_reads(gated=True)
        self.assertNotIn("no running session matches", text)
        self.assertIn("not read yet", text)

    async def test_a_read_list_while_the_index_reads(self):                     # control
        text = await self.empty_text_while_the_index_reads()
        self.assertIn("no running session matches 'be8658'", text)
        self.assertIn("reading the ended sessions", text)

    async def slash(self, pilot):
        await pilot.press("slash")
        await pilot.pause(0.15)
        await pilot.press("escape")
        await pilot.pause()

    async def test_a_stale_read_that_comes_back_gives_its_slot_back(self):
        first, second, rest, calls = (threading.Event(), threading.Event(),
                                      threading.Event(), [])

        def index():
            calls.append(1)
            (first if len(calls) == 1 else second if len(calls) == 2 else rest).wait(5)
            return {}
        c = FakeCollector()
        c.index = index
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.slash(pilot)
                    await self.slash(pilot)
                    self.assertEqual(len(calls), 2)
                    first.set()             # the stale one lands
                    second.set()            # then the latest
                    self.assertTrue(await self.until(pilot, lambda: not app.index_reading))
                    await pilot.pause(0.1)
                    await self.slash(pilot)
                    await self.slash(pilot)
                    self.assertEqual(len(calls), 4, "both came back: two more may go")
                finally:
                    first.set()
                    second.set()
                    rest.set()

    async def test_a_read_dropped_before_it_ran_gives_its_slot_back(self):
        import asyncio
        import concurrent.futures
        loop = asyncio.get_running_loop()
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
        blocker = threading.Event()
        c = FakeCollector()
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause(0.3)
                    held = loop.run_in_executor(None, blocker.wait, 5)   # the pool is full
                    await self.slash(pilot)         # read 1: waits for a thread
                    await self.slash(pilot)         # read 2: waits too
                    blocker.set()
                    await held
                    self.assertTrue(await self.until(pilot, lambda: not app.index_reading))
                    await pilot.pause(0.2)
                    self.assertEqual(app.index_out, 0, "nothing is out")
                finally:
                    blocker.set()


QUIT_WHILE_THE_INDEX_READS = """
import sys, threading
sys.path.insert(0, sys.argv[1])
import ccwho_ui as ui, test_ui
c = test_ui.FakeCollector()
c.index = lambda: threading.Event().wait(20) or {}      # a read that does not come back
app = ui.CcwhoUi(adapter=test_ui.FakeAdapter(), collector=c)

async def drive(pilot):
    await pilot.pause()
    await pilot.press("slash")
    await pilot.pause(0.3)
    await pilot.press("escape")
    await pilot.pause()
    await pilot.press("q")

app.run(headless=True, auto_pilot=drive)
print("quit", flush=True)
"""


class TestEndedRowsAfterTheSixthReview(UiTest):
    """Review 6 of the search-ended slice: `q` does not wait for an index read
    that has not come back; a read older than the latest, back while nothing
    newer has landed, shows its rows."""

    _T = TestTheSearchFindsASessionThatEnded
    until, search = _T.until, _T.search

    def test_q_does_not_wait_for_an_index_read(self):
        import os
        import sys
        import time
        here = os.path.dirname(os.path.abspath(ui.__file__))
        began = time.monotonic()
        done = subprocess.run([sys.executable, "-c", QUIT_WHILE_THE_INDEX_READS, here],
                              capture_output=True, text=True, timeout=12, cwd=here,
                              env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        took = time.monotonic() - began
        self.assertIn("quit", done.stdout, done.stderr[-500:])
        self.assertLess(took, 6, "q waited for the read")

    async def two_reads(self, which_first):
        first, second, calls = threading.Event(), threading.Event(), []
        old = {ENDED_SID: dict(ENDED_ENTRY)}
        newer = "cccc3333-0000-4000-8000-000000000003"
        new = dict(old, **{newer: ended_entry(newer, title="notes on be8658 later")})

        def index():
            calls.append(1)
            mine = len(calls)               # this read's own number, kept
            (first if mine == 1 else second).wait(5)
            return dict(old if mine == 1 else new)
        c = FakeCollector()
        c.index = index
        app = self.app(collector=c)
        with mock.patch.object(ui, "INDEX_PATIENCE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await pilot.press("slash")
                    await pilot.pause(0.15)
                    await pilot.press("escape")
                    await pilot.pause()
                    await self.search(pilot, "be8658")      # read 2, read 1 still out
                    self.assertEqual(len(calls), 2)
                    (first if which_first == 1 else second).set()
                    shown = await self.until(pilot, lambda: "ENDED" in self.screen_text(app))
                    self.assertTrue(shown, "back first, and nothing newer has landed")
                    self.assertEqual("notes on be8658 later" in self.screen_text(app),
                                     which_first == 2)
                    (second if which_first == 1 else first).set()
                    await pilot.pause(0.3)
                    await pilot.pause()
                    # whatever the order, the newer read's rows are what stays
                    self.assertIn("notes on be8658 later", self.screen_text(app))
                    self.assertFalse(app.index_reading)
                finally:
                    first.set()
                    second.set()

    async def test_an_older_read_back_first_shows_its_rows_until_the_newer(self):
        await self.two_reads(which_first=1)

    async def test_the_newer_read_back_first_stays(self):                       # control
        await self.two_reads(which_first=2)

    def test_a_read_back_when_the_list_is_not_running_says_nothing(self):
        # its thread outlives the list (q, restart): nobody to tell, and no
        # traceback on the terminal the list gave back
        app = ui.CcwhoUi(adapter=FakeAdapter(), collector=FakeCollector())
        app.index_out = 1
        app._read_index(1)          # no raise


class TestTheSearchFindsWhatWasSaid(UiTest):
    """The owner, 2026-10-05: a keyword search of what sessions say, any
    case. Half a second after the last key, the list
    greps what was said in every session - your prompts and Claude's replies -
    in the background; the sessions only that finds show last, under MORE RESULTS."""

    _T = TestTheSearchFindsASessionThatEnded
    until, read = _T.until, _T.read

    def collector(self, fleet=None, found=None):
        c = FakeCollector(fleet=fleet)
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY)}       # no "flamingo" in its names
        c.grep_value = {"flamingo": {ENDED_SID}} if found is None else found
        return c

    async def search(self, pilot, text, app=None):
        """`/`, then the words in one step: pilot keys come slower than the
        test's short pause, and each gap would start a grep of its own."""
        await pilot.press("slash")
        await pilot.pause()
        (app or self.app_now).query_one("#search").value = text
        await pilot.pause()

    def app(self, collector=None, adapter=None):
        self.app_now = super().app(collector=collector, adapter=adapter)
        return self.app_now

    def calls(self, c):
        return [q for q, _ in c.grep_calls or []]

    def header(self, app):
        return str(app.query_one("#header").content)

    async def test_a_pause_after_typing_finds_a_session_by_what_was_said(self):
        c = self.collector()
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                self.assertIn("webshop pull request 207", self.screen_text(app))
                self.assertEqual(self.calls(c), ["flamingo"])

    async def test_typing_fast_greps_once_after_the_last_key(self):
        c = self.collector()
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.4):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await pilot.press("slash")
                await pilot.pause()
                for ch in "flamingo":
                    await pilot.press(ch)           # keys well inside the pause
                self.assertEqual(self.calls(c), [], "not while you type")
                self.assertTrue(await self.until(pilot, lambda: self.calls(c)))
                await pilot.pause(0.5)
                self.assertEqual(self.calls(c), ["flamingo"])

    async def test_a_running_session_found_by_what_was_said_shows_under_said(self):
        c = self.collector(found={"flamingo": {BUSY["sessionId"]}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "Release queue" in self.screen_text(app)))
                self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()],
                                 [BUSY["sessionId"]])
                text = self.screen_text(app)
                self.assertIn("MORE RESULTS", text)
                self.assertNotIn("BUSY", text, "not in its group: no name of it matched")
                self.assertIn("0 of 2 + 1 more", self.header(app))

    async def test_a_said_row_shows_what_was_said_that_matched(self):
        # the owner, 2026-10-07: the session was in the list, its row about
        # something else - so it was not found
        said = {"text": "the flamingo build is green", "who": "claude",
                "ts": "2026-09-27T16:00:00.000Z", "key": (1, False, 1)}
        c = self.collector(found={"flamingo": {ENDED_SID: said}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                text = self.screen_text(app)
                self.assertIn("Claude: the flamingo build is green", text)
                self.assertNotIn(ENDED_ENTRY["recap"], text, "not its recap")

    async def test_the_ended_ones_stay_when_the_said_group_fails(self):
        # review-plan1 F3: one try for all three hid ENDED with it
        c = self.collector(found={"207": {BUSY["sessionId"]}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1), \
                mock.patch.object(ui.engine, "ui_said_group",
                                  mock.Mock(side_effect=KeyError("odd"))):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "207")
                self.assertTrue(await self.until(pilot, lambda: c.grep_calls))
                await pilot.pause(0.3)
                text = self.screen_text(app)
                self.assertIn("ENDED", text)
                self.assertIn("webshop pull request 207", text)
                self.assertNotIn("MORE RESULTS", text)

    async def test_a_said_row_changes_with_its_session_at_once(self):
        # review-plan1 F13: a row copied for MORE RESULTS would say "review" until the
        # next scan, after you went to it
        marks = []
        real = ui.engine.mark_reviewed
        ui.engine.mark_reviewed = lambda sid, ts, path=None: marks.append((sid, ts))
        self.addCleanup(setattr, ui.engine, "mark_reviewed", real)
        sid = reviewable()["sessionId"]
        said = {"text": "the flamingo build is green", "who": "you",
                "ts": "2026-09-22T10:00:00.000Z", "key": (1, True, 1)}
        c = self.collector(fleet=ui.Fleet([reviewable(), BUSY], True, "12:00:00"),
                           found={"flamingo": {sid: said}})
        adapter = FakeAdapter()
        app = self.app(collector=c, adapter=adapter)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                where = lambda: [w.row["attention"] for w in app.query(ui.Row)   # noqa: E731
                                 if w.row["sessionId"] == sid]
                self.assertEqual(where(), ["review"])
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                self.assertTrue(await self.until(pilot, lambda: adapter.asked))
                self.assertTrue(await self.until(pilot, lambda: where() == ["stopped"]),
                                f"still {where()}")
                self.assertIn("you: the flamingo build", self.screen_text(app))

    async def test_enter_after_the_grep_goes_to_the_name_match(self):
        # review 1: "release" was said in LIVE too; Enter went to LIVE
        c = self.collector(found={"release": {LIVE["sessionId"], BUSY["sessionId"]}})
        adapter = FakeAdapter()
        app = self.app(collector=c, adapter=adapter)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "release")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                self.assertEqual([w.row.get("sessionId") for w in app.rows_on_screen()],
                                 [BUSY["sessionId"], LIVE["sessionId"]],
                                 "the name match first, what was said last")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.2)
                self.assertEqual(adapter.asked, [BUSY["sessionId"]])

    async def test_a_new_text_does_not_show_the_last_texts_finds(self):
        c = self.collector()                        # "flamingo" -> ENDED_SID
        gate = threading.Event()
        real = c.grep

        def later(entries, query, stop=None, progress=None):
            if query != "flamingo":
                gate.wait(5)                        # the new text's grep is still out
            return real(entries, query, stop)
        c.grep = later
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flamingo")
                    self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                    app.query_one("#search").value = "flamingo zebra"
                    await pilot.pause(0.3)
                    self.assertNotIn("MORE RESULTS", self.screen_text(app),
                                     "the finds for 'flamingo' are not those for 'flamingo zebra'")
                finally:
                    gate.set()

    async def test_a_grep_dropped_while_two_were_out_runs_once_they_are_back(self):
        c, gate = self.collector(found={"abc": {ENDED_SID}}), threading.Event()

        def hung(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            if query != "abc":
                gate.wait(5)                        # and never looks at stop
            return dict.fromkeys(c.grep_value.get(query, ()))
        c.grep = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "a")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    app.query_one("#search").value = "ab"
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 2))
                    app.query_one("#search").value = "abc"
                    await pilot.pause(0.3)
                    self.assertEqual(self.calls(c), ["a", "ab"], "two out: abc waits")
                    self.assertNotIn("no session matches", self.screen_text(app),
                                     "nothing has searched the conversations for abc yet")
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                self.assertEqual(self.calls(c)[-1], "abc")

    async def test_with_no_answer_yet_the_list_does_not_search_again_on_every_paint(self):
        c = self.collector(found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 30):      # no answer lands
          async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await self.search(pilot, "zzzz")
            await self.read(pilot, app, c)
            self.assertIsNone(app.content_found)
            with mock.patch.object(ui.engine, "ui_ended_groups",
                                   wraps=ui.engine.ui_ended_groups) as made:
                app.index_found()
                app.index_found()
                app.index_found()
            self.assertLessEqual(made.call_count, 1)
            app.filter_text = ""                    # the 30 s timer: nothing to grep

    async def test_the_pause_before_the_grep_does_not_say_nothing_matches(self):
        # review 2: for the half second after every key the list said "no
        # session matches" about words no grep had looked for yet
        c = self.collector(found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 30):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                await self.read(pilot, app, c)
                self.assertNotIn("no session matches", self.screen_text(app))
                self.assertIn("searching the conversations", self.screen_text(app))
                app.query_one("#search").value = ""          # the 30 s timer goes

    async def test_a_grep_that_hangs_stops_saying_it_searches_after_a_while(self):
        c, gate = self.collector(found={}), threading.Event()

        def hung(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            gate.wait(5)                    # a root on a volume that is gone
            return {}
        c.grep = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05), \
                mock.patch.object(ui, "CONTENT_PATIENCE", 0.3):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    await pilot.pause()
                    self.assertIn("searching the conversations", self.header(app))
                    await pilot.pause(0.6)              # past its patience: no key, no scan
                    self.assertNotIn("searching the conversations", self.header(app))
                    self.assertIn("no session matches", self.screen_text(app))
                finally:
                    gate.set()

    async def test_an_index_that_hangs_says_nothing_matches_after_its_patience(self):
        # review 3: no grep can run without the index; "searching" stayed for good
        c, gate = self.collector(found={}), threading.Event()

        def hung():
            c.index_calls += 1
            gate.wait(5)
            return {}
        c.index = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05), \
                mock.patch.object(ui, "INDEX_PATIENCE", 1.0):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertIn("reading the ended sessions", self.screen_text(app))
                    await pilot.pause(1.4)              # past its patience: no key, no scan
                    text = self.screen_text(app)
                    self.assertIn("no session matches 'zzzz'", text)
                    self.assertNotIn("searching the conversations", text)
                    self.assertNotIn("reading the ended sessions", text)
                finally:
                    gate.set()

    async def test_a_read_that_fails_while_the_grep_waits_says_nothing_matches(self):
        c, gate = self.collector(found={}), threading.Event()

        def late_and_broken():
            c.index_calls += 1
            gate.wait(5)
            raise OSError("index unreadable")
        c.index = late_and_broken
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: app.content_waiting))
                finally:
                    gate.set()                  # the read comes back: no index
                self.assertTrue(await self.until(
                    pilot, lambda: "no session matches 'zzzz'" in self.screen_text(app)))

    async def failed_then_good(self, slow_failure):
        """Review 4: the first read of the index fails - after the pause ended,
        or before - and `/` again (from a row, the words kept) reads it. The
        grep for the words has never run: it runs now."""
        c, gate = self.collector(found={"release": {ENDED_SID}}), threading.Event()
        calls = []

        def index():
            calls.append(1)
            if len(calls) == 1:
                if slow_failure:
                    gate.wait(5)                    # back after the pause ended
                raise OSError("index unreadable")
            return {ENDED_SID: dict(ENDED_ENTRY)}
        c.index = index
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "release")
                    self.assertTrue(await self.until(pilot, lambda: app.content_waiting))
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: app.index_out == 0))
                await pilot.pause(0.2)
                await pilot.press("enter")          # to the row: the box keeps the words
                await pilot.pause()
                await pilot.press("slash")          # read again: this one works
                await pilot.pause()
                self.assertTrue(await self.until(pilot, lambda: len(calls) == 2
                                                 and app.index_out == 0))
                await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app), wait=1.5)
                self.assertEqual(self.calls(c), ["release"], "the grep for the words ran")
                self.assertIn("MORE RESULTS", self.screen_text(app))

    async def test_a_new_text_while_the_index_is_read_greps_it_once(self):
        # review 5: the index lands inside the pause after a new text - the
        # pause's timer greps it, not index_read as well (a new text ends the
        # old wait); two greps for one text filled both threads
        c, gate = self.collector(found={"flamingo": {ENDED_SID}}), threading.Event()
        real = c.index

        def slow():
            gate.wait(5)
            return real()
        c.index = slow
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.6):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "release")
                    self.assertTrue(await self.until(pilot, lambda: app.content_waiting))
                    app.query_one("#search").value = "flamingo"
                    await pilot.pause()
                finally:
                    gate.set()                      # lands inside the 0.6 s pause
                self.assertTrue(await self.until(pilot, lambda: app.index_out == 0))
                await pilot.pause(1.2)
                self.assertEqual(self.calls(c), ["flamingo"])

    async def test_a_slow_failed_read_then_a_good_one_greps(self):
        await self.failed_then_good(slow_failure=True)

    async def test_a_fast_failed_read_then_a_good_one_greps(self):              # control
        await self.failed_then_good(slow_failure=False)

    async def test_nothing_says_it_greps_before_a_grep_was_asked(self):
        app = self.app(collector=self.collector())
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.filter_text = "zzzz"                # no key: no grep asked
            self.assertFalse(app.grepping())

    def gated(self, c):
        """Each grep waits for the gate - recorded as it starts, not as it ends."""
        gate = threading.Event()

        def slow(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            gate.wait(5)
            found = (c.grep_value or {}).get(query, ())
            return dict(found) if isinstance(found, dict) else dict.fromkeys(found)
        c.grep = slow
        return gate

    async def test_while_it_greps_it_says_so_and_not_that_nothing_matches(self):
        c = self.collector(found={})
        gate = self.gated(c)
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: c.grep_calls is not None
                                                     or app.content_out))
                    await pilot.pause(0.2)
                    text = self.screen_text(app)
                    self.assertIn("searching the conversations", self.header(app))
                    self.assertNotIn("no session matches", text)
                    self.assertIn("searching the conversations", text)
                finally:
                    gate.set()
                self.assertTrue(await self.until(
                    pilot, lambda: "no session matches 'zzzz'" in self.screen_text(app)))
                self.assertNotIn("searching the conversations", self.header(app))

    async def test_a_newer_search_stops_the_older_grep(self):
        c = self.collector(found={"flam": {BUSY["sessionId"]}, "flamingo": {ENDED_SID}})
        gates = {"flam": threading.Event(), "flamingo": threading.Event()}

        def slow(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            gates[query].wait(5)            # and never looks at stop: it lands late
            return dict.fromkeys(c.grep_value[query])
        c.grep = slow
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flam")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    app.query_one("#search").value = "flamingo"
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 2))
                    gates["flamingo"].set()                 # the newer one first
                    self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                    gates["flam"].set()                     # then the older one, late
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 0))
                    await pilot.pause()
                finally:
                    for g in gates.values():
                        g.set()
                (first, stop1), (second, stop2) = c.grep_calls
                self.assertEqual((first, second), ("flam", "flamingo"))
                self.assertTrue(stop1(), "the older one is told to stop")
                self.assertFalse(stop2())
                self.assertIn("MORE RESULTS", self.screen_text(app))
                self.assertNotIn("Release queue", self.screen_text(app),
                                 "the older answer, back last, is not shown")

    async def test_esc_stops_the_grep_and_its_answer_shows_nowhere(self):
        c = self.collector()
        gate = self.gated(c)
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flamingo")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    await pilot.press("escape")
                    await pilot.pause()
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: app.content_out == 0))
                await pilot.pause()
                self.assertTrue(c.grep_calls[0][1](), "told to stop")
                self.assertNotIn("MORE RESULTS", self.screen_text(app))
                self.assertEqual(app.filter_text, "")

    async def test_no_grep_until_the_index_is_read(self):
        c = self.collector()
        gate, real = threading.Event(), c.index

        def slow():
            gate.wait(5)
            return real()
        c.index = slow
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flamingo")
                    await pilot.pause(0.4)
                    self.assertEqual(self.calls(c), [], "it greps the index's transcripts")
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                self.assertEqual(self.calls(c), ["flamingo"])

    async def test_a_grep_that_fails_leaves_the_search_working(self):
        c = self.collector()

        def broken(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            raise OSError("unreadable")
        c.grep = broken
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "release")
                self.assertTrue(await self.until(pilot, lambda: c.grep_calls and not app.content_out))
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertIn("Release queue", self.screen_text(app))
                self.assertNotIn("searching the conversations", self.header(app))

    async def test_greps_that_never_come_back_take_two_threads_at_most(self):
        c, gate = self.collector(found={}), threading.Event()

        def hung(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            gate.wait(5)                    # and never looks at stop
            return {}
        c.grep = hung
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "a")
                    for text in ("ab", "abc", "abcd"):
                        await pilot.pause(0.3)
                        app.query_one("#search").value = text
                    await pilot.pause(0.3)
                    self.assertEqual(len(c.grep_calls), 2)
                finally:
                    gate.set()


class TestTheSearchBoxSaysHowTheGrepGoes(UiTest):
    """The owner, 2026-10-18: nothing told a search of what was said that goes
    on from one that is done. The frame of the search
    box - where you type - turns a spinner while the grep of what was said is to
    come back, with how many sessions it has read, and says once it is back what
    it found. The header only said it, at the top, and when it was done said
    nothing at all."""

    _W = TestTheSearchFindsWhatWasSaid
    until, read, collector, search = _W.until, _W.read, _W.collector, _W.search

    def app(self, collector=None, adapter=None):
        self.app_now = super().app(collector=collector, adapter=adapter)
        return self.app_now

    def frame(self, app):
        return str(app.query_one("#search").border_subtitle or "")

    def gated(self, c, told=None):
        """Each grep says how far it is - `told`, {query: [(done, of), ...]} -
        then waits for the gate."""
        gate = threading.Event()

        def slow(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            for done, of in (told or {}).get(query, ()):
                progress(done, of)
            gate.wait(5)
            found = (c.grep_value or {}).get(query, ())
            return dict(found) if isinstance(found, dict) else dict.fromkeys(found)
        c.grep = slow
        return gate

    async def test_while_the_grep_runs_the_frame_turns_a_spinner(self):
        c = self.collector(found={})
        gate = self.gated(c)
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    seen = set()
                    for _ in range(8):
                        await pilot.pause(0.05)
                        seen.add(self.frame(app))
                    self.assertTrue(all(f.startswith("searching the conversations ") for f in seen),
                                    seen)
                    self.assertGreater(len(seen), 1, "the same frame for 0.4 s: a list that hangs")
                finally:
                    gate.set()

    async def test_the_frame_says_it_searches_in_the_pause_before_the_grep(self):
        c = self.collector(found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 30):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertEqual(c.grep_calls, None, "no grep yet")
                self.assertTrue(self.frame(app).startswith("searching the conversations "))
                app.query_one("#search").value = ""          # the 30 s timer goes

    async def test_the_frame_counts_the_sessions_the_grep_has_read(self):
        c = self.collector(found={})
        gate = self.gated(c, told={"zzzz": [(0, 125), (40, 125)]})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: "40 of 125" in self.frame(app)),
                                    self.frame(app))
                    self.assertRegex(self.frame(app), r"^searching the conversations \S 40 of 125$")
                finally:
                    gate.set()

    async def test_an_older_greps_count_is_not_the_newer_ones(self):
        c = self.collector(found={})
        gate = self.gated(c, told={"flam": [(40, 125)]})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flam")
                    self.assertTrue(await self.until(pilot, lambda: "40 of 125" in self.frame(app)))
                    app.query_one("#search").value = "flamingo"
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 2))
                    await pilot.pause(0.2)
                    self.assertTrue(self.frame(app).startswith("searching the conversations "))
                    self.assertNotIn("of 125", self.frame(app), "flamingo said no count yet")
                finally:
                    gate.set()

    async def test_back_the_frame_says_how_many_more_it_found(self):
        c = self.collector()                                # flamingo: the ended session
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                await pilot.pause()
                self.assertEqual(self.frame(app), "✓ searched the conversations: 1 more")

    async def test_back_with_nothing_more_the_frame_says_so(self):
        # the running session it found is in the list by its name: not one more
        c = self.collector(found={"release": {BUSY["sessionId"]}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "release")
                self.assertTrue(await self.until(pilot, lambda: c.grep_calls and not app.content_out))
                await pilot.pause()
                self.assertIn("Release queue", self.screen_text(app))
                self.assertNotIn("MORE RESULTS", self.screen_text(app))
                self.assertEqual(self.frame(app), "✓ searched the conversations: nothing more")

    async def test_once_back_the_spinner_stops(self):
        c = self.collector(found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                self.assertIsNone(app.spinner, "no timer that paints nothing new")

    async def test_a_key_after_it_is_back_says_it_searches_again(self):
        c = self.collector(found={})
        gate = self.gated(c)
        gate.set()
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                    gate.clear()
                    app.query_one("#search").value = "zzzzy"
                    await pilot.pause()
                    self.assertTrue(self.frame(app).startswith("searching the conversations "),
                                    self.frame(app))
                finally:
                    gate.set()

    async def test_with_no_search_text_the_frame_says_nothing(self):
        c = self.collector(found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                app.query_one("#search").value = ""
                await pilot.pause()
                self.assertEqual(self.frame(app), "")
                self.assertIsNone(app.spinner)

    async def test_a_grep_that_fails_says_it_could_not_search(self):
        c = self.collector()

        def broken(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            raise OSError("unreadable")
        c.grep = broken
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "release")
                self.assertTrue(await self.until(pilot, lambda: c.grep_calls and not app.content_out))
                await pilot.pause()
                self.assertEqual(self.frame(app), "could not search the conversations")
                self.assertIsNone(app.spinner)

    async def test_a_grep_that_hangs_says_it_did_not_answer(self):
        c = self.collector(found={})
        gate = self.gated(c)
        app = self.app(collector=c)
        # a patience of 1 s: under load the first look came 0.13 s in (review1 F4)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05), \
                mock.patch.object(ui, "CONTENT_PATIENCE", 1.0):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    await pilot.pause()
                    self.assertTrue(self.frame(app).startswith("searching the conversations "))
                    await pilot.pause(1.4)              # past its patience: no key, no scan
                    self.assertEqual(self.frame(app), "the conversations did not answer in 1s")
                    self.assertIsNone(app.spinner)
                finally:
                    gate.set()

    async def test_an_index_that_cannot_be_read_says_it_could_not_search(self):
        # no grep runs without the index: the frame must not turn for good
        c, gate = self.collector(found={}), threading.Event()

        def late_and_broken():
            c.index_calls += 1
            gate.wait(5)
            raise OSError("index unreadable")
        c.index = late_and_broken
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    await pilot.pause(0.2)              # the pause is over: the grep waits
                    self.assertTrue(app.content_waiting)
                    self.assertTrue(self.frame(app).startswith("searching the conversations "))
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: not app.index_reading))
                await pilot.pause()
                self.assertEqual(self.frame(app), "could not search the conversations")
                self.assertIsNone(app.spinner)

    async def test_before_the_sessions_are_read_it_does_not_say_nothing_more(self):
        # review1 F2: what it found shows once the running sessions are read -
        # "nothing more" said it had found none
        c = GatedFleetCollector()
        c.index_value = {ENDED_SID: dict(ENDED_ENTRY)}
        c.grep_value = {"flamingo": {ENDED_SID}}
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "flamingo")
                    self.assertTrue(await self.until(pilot, lambda: c.grep_calls and not app.content_out))
                    await pilot.pause()
                    self.assertEqual(self.frame(app), "✓ searched the conversations")
                finally:
                    c.gate.set()
                self.assertTrue(await self.until(
                    pilot, lambda: self.frame(app) == "✓ searched the conversations: 1 more"),
                    self.frame(app))                                        # control

    def bottom_line(self, app):
        """The frame's line as the terminal shows it: a text too long is cut, with …"""
        from textual.geometry import Region
        box = app.query_one("#search")
        return box.render_lines(Region(0, 0, *box.outer_size))[-1].text

    async def test_a_narrow_box_cuts_no_number_and_keeps_the_spinner(self):
        # review1 F3: at 44 columns the frame said "40 of 1…"; at 30 the spinner
        # was cut off - and a frame that does not move is a list that hangs
        for width, said in ((44, r"^searching \S 40 of 125$"), (20, r"^searching \S$")):
            with self.subTest(width=width):
                c = self.collector(found={})
                gate = self.gated(c, told={"zzzz": [(40, 125)]})
                app = self.app(collector=c)
                with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
                    async with app.run_test(size=(width, 30)) as pilot:
                        try:
                            await pilot.pause()
                            await self.search(pilot, "zzzz")
                            self.assertTrue(await self.until(pilot, lambda: app.content_progress))
                            await pilot.pause(0.2)
                            self.assertRegex(self.frame(app), said)
                            line = self.bottom_line(app)
                            self.assertNotIn("…", line)
                            self.assertTrue(any(ch in line for ch in ui.SPINNER), line)
                        finally:
                            gate.set()
                        self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                        await pilot.pause()
                        self.assertNotIn("…", self.bottom_line(app))
        c = self.collector(found={"zzzz": {ENDED_SID}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(30, 30)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                await pilot.pause()
                self.assertEqual(self.frame(app), "✓ 1 more")
        app = self.app(collector=self.collector(found={}))
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                self.assertEqual(self.frame(app), "✓ searched the conversations: nothing more")  # control

    async def test_a_resize_shows_the_form_that_fits_the_new_width(self):
        # review2 R2-1: the list's own width check could paint before the box
        # had its new width, and the frame kept a form cut with … until a scan
        c = self.collector()                                # flamingo: the ended session
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 30)) as pilot:
                await pilot.pause()
                await self.search(pilot, "flamingo")
                self.assertTrue(await self.until(
                    pilot, lambda: self.frame(app) == "✓ searched the conversations: 1 more"))
                app.painted_width = 30              # the list's width check paints nothing
                await pilot.resize_terminal(30, 30)
                await pilot.pause(0.6)
                self.assertEqual(self.frame(app), "✓ 1 more")
                self.assertNotIn("…", self.bottom_line(app))
                app.painted_width = 140
                await pilot.resize_terminal(140, 30)
                await pilot.pause(0.6)
                self.assertEqual(self.frame(app), "✓ searched the conversations: 1 more")   # control

    async def test_a_narrow_box_says_a_failure_whole(self):
        # review2 R2-2: at 20 columns it said "could not sea…"
        c = self.collector()

        def broken(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            raise OSError("unreadable")
        c.grep = broken
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(20, 30)) as pilot:
                await pilot.pause()
                await self.search(pilot, "zzzz")
                self.assertTrue(await self.until(pilot, lambda: c.grep_calls and not app.content_out))
                await pilot.pause()
                self.assertNotIn("…", self.bottom_line(app))
                self.assertIn("search", self.frame(app))

    async def test_a_grep_that_hangs_after_one_that_failed_says_it_did_not_answer(self):
        # review2 R2-3: the failure of an earlier grep for the same words outranked it
        c, gate = self.collector(found={}), threading.Event()

        def fails_then_hangs(entries, query, stop=None, progress=None):
            c.grep_calls = (c.grep_calls or []) + [(query, stop)]
            if len(c.grep_calls) == 1:
                raise OSError("unreadable")
            gate.wait(5)
            return {}
        c.grep = fails_then_hangs
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05), \
                mock.patch.object(ui, "CONTENT_PATIENCE", 1.0):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(
                        pilot, lambda: self.frame(app) == "could not search the conversations"))
                    box = app.query_one("#search")
                    box.value = ""
                    await pilot.pause()
                    box.value = "zzzz"                  # the same words: a new grep, that hangs
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    await pilot.pause(1.4)              # past its patience
                    self.assertEqual(self.frame(app), "the conversations did not answer in 1s")
                finally:
                    gate.set()

    async def test_one_spinner_turns_however_often_the_list_paints(self):
        # review1 F5: a timer for each paint would double them at every turn
        c = self.collector(found={})
        gate = self.gated(c)
        app = self.app(collector=c)
        started, real = [], app.set_interval

        def counted(interval, callback, *a, **kw):
            if callback != app.paint_frame:
                return real(interval, callback, *a, **kw)
            started.append(interval)
            if len(started) > 1:                # no second timer: no flood if one is asked
                return mock.Mock()
            return real(interval, callback, *a, **kw)
        app.set_interval = counted
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.05):
            async with app.run_test(size=(140, 40)) as pilot:
                try:
                    await pilot.pause()
                    await self.search(pilot, "zzzz")
                    self.assertTrue(await self.until(pilot, lambda: app.content_out == 1))
                    for _ in range(3):
                        app.rebuild()
                        await pilot.pause(0.15)     # and the spinner's own turns
                    self.assertEqual(started, [ui.SPIN])
                finally:
                    gate.set()
                self.assertTrue(await self.until(pilot, lambda: self.frame(app).startswith("✓")))
                self.assertIsNone(app.spinner)
                self.assertEqual(started, [ui.SPIN], "none once it is back")


QUIT_WHILE_IT_GREPS = """
import sys, threading
sys.path.insert(0, sys.argv[1])
import ccwho_ui as ui, test_ui
ui.CONTENT_PAUSE = 0.05
c = test_ui.FakeCollector()
c.index_value = {"x": {"sessionId": "x"}}
c.grep = lambda entries, query, stop=None, progress=None: threading.Event().wait(20) or set()

app = ui.CcwhoUi(adapter=test_ui.FakeAdapter(), collector=c)

async def drive(pilot):
    await pilot.pause()
    await pilot.press("slash")
    await pilot.pause()
    app.query_one("#search").value = "flamingo"
    for _ in range(40):
        await pilot.pause(0.05)
        if app.content_out:
            break
    print("out", app.content_out, flush=True)
    await pilot.press("escape")
    await pilot.pause()
    await pilot.press("escape")
    await pilot.pause()
    await pilot.press("q")

app.run(headless=True, auto_pilot=drive)
print("quit", flush=True)
"""


class TestTheGrepNeverHoldsTheList(unittest.TestCase):
    def test_q_does_not_wait_for_a_grep(self):
        import os
        import sys
        import time
        here = os.path.dirname(os.path.abspath(ui.__file__))
        began = time.monotonic()
        done = subprocess.run([sys.executable, "-c", QUIT_WHILE_IT_GREPS, here],
                              capture_output=True, text=True, timeout=12, cwd=here,
                              env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.assertIn("out 1", done.stdout, "a grep was out when q came: " + done.stderr[-400:])
        self.assertIn("quit", done.stdout)
        self.assertLess(time.monotonic() - began, 6, "q waited for the grep")

    def test_a_grep_back_when_the_list_is_not_running_says_nothing(self):
        app = ui.CcwhoUi(adapter=FakeAdapter(), collector=FakeCollector())
        app.content_out = 1
        app._grep(1, "flamingo", {})            # no raise


class TestTheCollectorGreps(unittest.TestCase):
    def test_it_greps_the_index_entries_it_is_given(self):
        import ccwho_index
        asked = []
        stop = lambda: False                        # noqa: E731
        with mock.patch.object(ccwho_index, "grep",
                               lambda entries, query, stop=None, store=None, progress=None: asked.append(
                                   (entries, query, stop)) or {"x": None}):
            self.assertEqual(ui.Collector().grep({"e": {}}, "flamingo", stop), {"x": None})
        self.assertEqual(asked, [({"e": {}}, "flamingo", stop)])

    def test_it_passes_on_how_far_the_grep_is(self):
        # the search box's frame counts the sessions read (2026-10-18)
        import ccwho_index
        asked = []
        told = lambda done, of: None                # noqa: E731
        with mock.patch.object(ccwho_index, "grep",
                               lambda entries, query, stop=None, store=None, progress=None:
                               asked.append(progress) or {}):
            ui.Collector().grep({}, "flamingo", progress=told)
        self.assertEqual(asked, [told])

    def test_an_older_index_is_asked_with_no_count(self):
        # review1 F1: a hot reload onto an older checkout - its grep takes no
        # count, and every search said it could not search the conversations
        import ccwho_index
        asked = []

        def before(idx, query, stop=None, everything=False, store=None):
            asked.append(query)
            return {"x": None}
        with mock.patch.object(ccwho_index, "grep", before):
            self.assertEqual(ui.Collector().grep({}, "flamingo", progress=lambda done, of: None),
                             {"x": None})
        self.assertEqual(asked, ["flamingo"], "asked once")

    def test_every_grep_reads_from_one_store_of_what_was_said(self):
        # read once for the life of the list: the next search reads what was appended
        import ccwho_index
        stores = []
        with mock.patch.object(ccwho_index, "grep",
                               lambda entries, query, stop=None, store=None, progress=None: stores.append(
                                   store) or {}):
            c = ui.Collector()
            c.grep({}, "flamingo")
            c.grep({}, "pelican")
            self.assertIsInstance(stores[0], ccwho_index.SaidStore)
            self.assertIs(stores[0], stores[1])
            # a store other code made holds what other rules read: a new one
            stores[0].source = "the code before an edit"
            c.grep({}, "flamingo")
            self.assertIsNot(stores[2], stores[0])
            self.assertEqual(stores[2].source, ccwho_index.SOURCE)

    def test_an_edit_not_loaded_yet_keeps_the_store(self):
        # review-build6 F2: the list compares the code as loaded, not the files
        import ccwho_index
        import os
        import tempfile
        fd, edited = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self.addCleanup(os.remove, edited)
        stores = []
        with mock.patch.object(ccwho_index, "grep",
                               lambda entries, query, stop=None, store=None, progress=None: stores.append(
                                   store) or {}), \
                mock.patch.object(ccwho_index, "SOURCES", (edited,)):
            c = ui.Collector()
            c.grep({}, "flamingo")
            c.grep({}, "pelican")
        self.assertIs(stores[0], stores[1], "not a new store at every search")

    def test_a_reload_keeps_what_was_said(self):
        # review-build1 F1: every scan reloads the engine, and its index module
        # is a new object - a store tied to the class was read again every time
        import json
        import os
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "s.jsonl")
        line = json.dumps({"type": "user", "timestamp": "2026-10-07T10:00:00.000Z",
                           "message": {"role": "user", "content": "the flamingo build"}})
        with open(path, "w") as fh:
            fh.write(line + "\n")
        entries = {"s": {"sessionId": "s", "path": path, "entrypoint": "cli"}}
        c = ui.Collector()
        self.assertEqual(set(c.grep(entries, "flamingo")), {"s"})
        store, parsed = c.said_store, c.said_store.parsed
        c.reload()
        self.assertEqual(c.reload_error, "")
        self.assertEqual(set(c.grep(entries, "flamingo")), {"s"})
        self.assertIs(c.said_store, store)
        self.assertEqual(c.said_store.parsed, parsed, "nothing read again")
        with open(path, "a") as fh:                                          # control
            fh.write(line + "\n")
        c.grep(entries, "flamingo")
        self.assertEqual(c.said_store.parsed, parsed + 1, "only the new line")


class TestNoTestWritesTheRealParks(unittest.TestCase):
    """setUpModule points the parks at a temp dir through CCWHO_DIR - not a
    patch of engine.parks_path, which a hot reload makes anew (review 1 of
    slice 2)."""

    def test_a_reload_keeps_them_in_the_temp_dir(self):
        import os
        here = os.environ.get("CCWHO_DIR", "")
        self.assertTrue(here and ui.engine.parks_path().startswith(here))
        ui.Collector().reload()
        self.assertTrue(ui.engine.parks_path().startswith(here))

    def test_a_test_that_points_it_elsewhere_puts_it_back(self):
        # a later test that set CCWHO_DIR and popped it left every test after
        # it writing to $HOME/.ccwho (review 2 of slice 2)
        import os
        here = os.environ.get("CCWHO_DIR")
        for name in ("test_a_session_on_the_list_lets_go_of_its_claim",
                     "test_a_claim_made_during_the_lists_scan_survives_it"):
            with self.subTest(name=name):
                result = unittest.TestResult()
                TestTheListLetsGoOfLaunchesItSeesRunning(name).run(result)
                self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
                self.assertEqual(os.environ.get("CCWHO_DIR"), here)


TS = "2026-09-22T10:00:00.000Z"
ASKING = row("cccc3333-0000-4000-8000-000000000003", "asks", ts=TS,
             title="Temp folder cleanup", tab_title="✳ Temp folder cleanup (claude)",
             recap="the temp folders", recap_age="17h", name="webshop-fa")


def parked(was="asks", note="checked later"):
    return dict(ASKING, attention="parked", park_was=was, park_note=note)


class ParkTest(UiTest):
    """Park a session you keep but will not work on now (owner, 2026-10-08): out
    of NEEDS YOU, with a note of why, until it writes a new turn or you go to it -
    then as if it was never parked."""

    def setUp(self):
        self.parks, self.unparks, self.marks = [], [], []
        self.saves = True
        for name, fake in (
                ("park", lambda sid, ts, note="", path=None:
                    self.parks.append((sid, ts, note)) or self.saves),
                ("unpark", lambda sid, path=None: self.unparks.append(sid) or self.saves),
                ("mark_reviewed", lambda sid, ts, path=None: self.marks.append((sid, ts)))):
            real = getattr(ui.engine, name)
            setattr(ui.engine, name, fake)
            self.addCleanup(setattr, ui.engine, name, real)

    def fleet(self, *rows):
        # copies: the list rewrites a row in place, and these are shared
        return FakeCollector(fleet=ui.Fleet([dict(r) for r in rows] + [dict(BUSY)],
                                            True, "12:00:00"))

    async def select(self, app, pilot, sid=ASKING["sessionId"]):
        """Down to the row: a parked one is under BUSY, and the top row is
        the one selected at the start."""
        for _ in range(5):
            if (app.selected_row() or {}).get("sessionId") == sid:
                return
            await pilot.press("down")
            await pilot.pause()
        self.fail(f"{sid} is not on the screen")

    def state(self, app, sid=ASKING["sessionId"]):
        return [w.row["attention"] for w in app.query(ui.Row) if w.row["sessionId"] == sid]

    def heading_of(self, app, sid=ASKING["sessionId"]):
        for g in app.groups():
            if any(r.get("sessionId") == sid for r in g["rows"]):
                return g["heading"]
        return None

    def z_says(self, app):
        active = app.active_bindings.get("z")
        return active.binding.description if active and active.binding.show else None

    def box(self, app):
        return app.screen if isinstance(app.screen, ui.ParkBox) else None

    async def park_it(self, app, pilot, note):
        await pilot.press("z")
        await pilot.pause()
        if note:
            await pilot.press(*note)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()


class TestZParksARow(ParkTest):
    async def test_z_opens_a_box_that_says_what_it_does(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            self.assertIsNotNone(self.box(app))
            text = "\n".join(str(w.content) for w in self.box(app).query(ui.Static))
            self.assertIn("park", text)
            self.assertIn("why", text)
            self.assertIn("Enter parks", text)
            self.assertIn("Esc", text)
            self.assertIs(app.focused, app.screen.query_one(ui.Input), "type at once")

    async def test_enter_parks_it_with_your_note(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "checked later")
            self.assertEqual(self.parks, [(ASKING["sessionId"], TS, "checked later")])
            self.assertIsNone(self.box(app))
            self.assertEqual(self.state(app), ["parked"], "now, not on the next scan")
            self.assertEqual(self.heading_of(app), "PARKED")
            self.assertIn("checked later", self.screen_text(app))

    async def test_the_note_is_shown_as_it_is_kept(self):
        # one line, its spaces closed up: as the engine keeps it (park)
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "checked   later")
            row = next(w.row for w in app.query(ui.Row)
                       if w.row["sessionId"] == ASKING["sessionId"])
            self.assertEqual(row["park_note"], "checked later")

    async def test_no_note_parks_it_too(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "")
            self.assertEqual(self.parks, [(ASKING["sessionId"], TS, "")])
            self.assertEqual(self.state(app), ["parked"])

    async def test_esc_parks_nothing(self):                           # control
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            await pilot.press("c", "escape")
            await pilot.pause()
            self.assertIsNone(self.box(app))
            self.assertEqual(self.parks, [])
            self.assertEqual(self.state(app), ["asks"])

    async def test_the_cross_closes_it_and_parks_nothing(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            await pilot.click("#parkclose")
            await pilot.pause()
            self.assertIsNone(self.box(app))
            self.assertEqual(self.parks, [])

    async def test_not_on_the_process_screen(self):
        # its keys are about the process lines, not the session (rare screens
        # say what their keys do there)
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertEqual(app.detail_mode, "procs")
            self.assertIsNone(self.z_says(app))

    async def test_a_new_turn_while_the_box_is_open_parks_nothing_and_says_so(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            app.show(ui.Fleet([dict(ASKING, ts="2026-09-23T10:00:00.000Z"), dict(BUSY)],
                              True, "12:00:05"))
            await pilot.pause()
            await pilot.press("l", "a", "t", "e", "r", "enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.parks, [], "a park of the old turn would do nothing")
            self.assertEqual(self.state(app), ["asks"])
            self.assertIn("changed while the box was open", self.screen_text(app))

    async def test_a_park_that_is_not_saved_says_so_and_parks_nothing(self):
        self.saves = False
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["asks"])
            self.assertIn("could not save the park", self.screen_text(app))

    async def test_the_footer_names_it_where_it_works(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(self.z_says(app), "park")
            await pilot.press("down")                   # BUSY: its next turn would end it
            await pilot.pause()
            self.assertIsNone(self.z_says(app))
            await pilot.press("z")
            await pilot.pause()
            self.assertIsNone(self.box(app), "z on a busy row opens nothing")

    async def test_a_click_on_park_opens_the_box_and_goes_nowhere(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            w = next(w for w in app.query(ui.Row) if w.row["sessionId"] == ASKING["sessionId"])
            line = "".join(t for t, _ in w.spans_lines()[1])
            self.assertIn(ui.engine.UI_PARK, line)
            await pilot.click(w, offset=(line.index(ui.engine.UI_PARK) + 2, 1))
            await pilot.pause()
            self.assertIsNotNone(self.box(app))
            self.assertEqual(adapter.asked, [], "a click on [park] is not a jump")


OTHER = row("dddd4444-0000-4000-8000-000000000004", "asks", ts="2026-09-22T11:00:00.000Z",
            title="Second question", tab_title="✳ Second question (claude)",
            name="webshop-a7")
THIRD = row("eeee5555-0000-4000-8000-000000000005", "asks", ts="2026-09-22T12:00:00.000Z",
            title="Third question", tab_title="✳ Third question (claude)",
            name="webshop-b9")


class TestEveryBoxAnswersOneTime(unittest.TestCase):
    """A box of the list closes through AnswersOnce.answer. One that calls
    dismiss itself closes two times on two events with no wait, and the list
    goes down: so no box does, the next one that is written too."""

    def boxes(self):
        return [c for c in vars(ui).values()
                if isinstance(c, type) and issubclass(c, ui.ModalScreen)
                and c.__module__ == ui.__name__]

    def test_every_box_of_the_list_is_one_that_answers_one_time(self):
        names = {c.__name__ for c in self.boxes()}
        self.assertLessEqual({"KillBox", "ChoiceBox", "ParkBox", "SavesMenu", "AccountsBox",
                              "NameBox"}, names)                                # control
        for box in self.boxes():
            self.assertTrue(issubclass(box, ui.AnswersOnce), box.__name__)

    def test_no_box_closes_by_itself(self):
        # not by a call, by another name for it, or by a binding: the words
        # are in no box (review of slice 3)
        import inspect
        self.assertIn("dismiss", inspect.getsource(ui.AnswersOnce))             # control
        for box in self.boxes():
            for word in ("dismiss", "pop_screen"):
                self.assertNotIn(word, inspect.getsource(box), box.__name__)


class TestTheParkBoxAnswersOneTime(ParkTest):
    """Enter held down, or a click made two times: the second is on its way
    when the first closed the box. The box closed again, Textual raised, and
    the list went down (review 2 of name-accounts slice 2, 2026-10-12)."""

    async def test_enter_two_times_with_no_wait_parks_one_time(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            self.assertIsNotNone(self.box(app))                                 # control
            await pilot.press("w")
            self.twice(app, "enter", "\r")
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen"])
            self.assertEqual([p[2] for p in self.parks], ["w"])
            self.assertEqual(app.adapter.asked, [])     # no Enter fell to a row

    async def test_an_enter_that_arrives_under_another_box_closes_no_box(self):
        # review of slice 3: `o` reads the saves off the UI thread, and its
        # menu landed over the park box while the box's Enter was on its way.
        # The Enter closed the menu, and the park box could not be closed
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            await pilot.press("w")
            box = self.box(app)
            field = box.query_one("#parknote")
            box.post_message(ui.Input.Submitted(field, field.value))    # Enter, on its way
            app.offer_saves([dict(p) for p in POINTS])                  # the menu lands
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen", "ParkBox", "SavesMenu"])
            self.assertEqual(self.parks, [])
            await pilot.press("escape")         # the menu closes, and the park box works
            await pilot.pause()
            self.assertEqual(self.stack(app), ["Screen", "ParkBox"])
            await pilot.press("enter")
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen"])
            self.assertEqual([p[2] for p in self.parks], ["w"])

    async def test_two_clicks_on_the_x_with_no_wait_close_it_one_time(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            self.assertIsNotNone(self.box(app))                                 # control
            self.click_twice_on(app, "#parkclose")
            await self.settled(pilot)
            self.assertEqual(self.stack(app), ["Screen"])
            self.assertEqual(self.parks, [])


class TestTheHighlightStaysInItsGroup(ParkTest):
    """After a park the highlight stays where you were working: on the next row
    of the group the parked one left, so Enter goes to the next session that
    needs you - not to the parked one, which a go would unpark (owner,
    2026-10-08: decision 4, "B")."""

    def on(self, app):
        return (app.selected_row() or {}).get("sessionId")

    def focused_on(self, app):
        return (getattr(app.focused, "row", None) or {}).get("sessionId")

    async def test_it_stays_on_the_next_row(self):
        app = self.app(collector=self.fleet(ASKING, OTHER))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["parked"])
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(self.focused_on(app), OTHER["sessionId"])
            self.assertEqual(self.heading_of(app, OTHER["sessionId"]), "NEEDS YOU")

    async def test_enter_then_goes_to_the_next_one(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter, collector=self.fleet(ASKING, OTHER))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [OTHER["sessionId"]])
            self.assertEqual(self.unparks, [], "the parked one stays parked")

    async def test_in_the_middle_it_takes_the_one_below(self):
        app = self.app(collector=self.fleet(OTHER, ASKING, THIRD))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["parked"])
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_the_last_one_leaves_it_on_the_row_above(self):
        # three: the one above it, not a wrap to the top of the group (review s2-b)
        app = self.app(collector=self.fleet(OTHER, THIRD, ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["parked"])
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_alone_in_its_group_it_goes_with_the_row(self):
        # no other row needs you: it stays on the parked one, where z undoes it
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.on(app), ASKING["sessionId"])
            self.assertEqual(self.focused_on(app), ASKING["sessionId"])
            self.assertEqual(self.z_says(app), "unpark")

    async def test_a_stopped_row_leaves_it_in_stopped(self):
        app = self.app(collector=self.fleet(dict(ASKING, attention="stopped"),
                                            dict(OTHER, attention="stopped")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["parked"])
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(self.heading_of(app, OTHER["sessionId"]), "STOPPED")

    async def test_an_unpark_keeps_it_on_the_row(self):
        # z on a parked row: you want that one back - the highlight goes with it
        app = self.app(collector=self.fleet(
            parked(), dict(OTHER, attention="parked", park_was="asks", park_note="x")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("z")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.state(app), ["asks"])
            self.assertEqual(self.on(app), ASKING["sessionId"])

    def long_brief(self, *rows):
        long = dict(FakeCollector().brief_value,
                    progress=[f"Bash: step {i}" for i in range(80)])
        return FakeCollector(fleet=ui.Fleet([dict(r) for r in rows] + [dict(BUSY)],
                                            True, "12:00:00"), brief=long)

    async def test_the_next_sessions_brief_starts_at_its_top(self):
        # as an arrow to another session does (review s2-b)
        app = self.app(collector=self.long_brief(ASKING, OTHER))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.query_one("#detail").scroll_to(y=10, animate=False)
            await pilot.pause()
            self.assertGreater(app.query_one("#detail").scroll_y, 0)              # control
            await self.park_it(app, pilot, "later")
            await pilot.pause()
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(app.query_one("#detail").scroll_y, 0)

    async def test_its_own_brief_stays_where_it_was(self):            # control
        app = self.app(collector=self.long_brief(ASKING))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.query_one("#detail").scroll_to(y=10, animate=False)
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])
            self.assertGreater(app.query_one("#detail").scroll_y, 0)

    async def test_esc_leaves_it_where_it_was(self):                  # control
        app = self.app(collector=self.fleet(ASKING, OTHER))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_park_not_saved_leaves_it_where_it_was(self):     # control
        self.saves = False
        app = self.app(collector=self.fleet(ASKING, OTHER))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["asks"])
            self.assertEqual(self.on(app), ASKING["sessionId"])


class TestAParkInASearch(ParkTest):
    """While you search, the highlight stays among the rows you see - and where
    the row stays in its group, on it (review s2-b)."""

    _S = TestTheSearchFindsWhatWasSaid
    collector, until = _S.collector, _S.until

    async def search(self, app, pilot, text):
        await self._S.search(self, pilot, text, app=app)

    async def to_the_list(self, pilot):
        await pilot.press("enter")              # out of the box, to the list
        await pilot.pause()

    def on(self, app):
        return (app.selected_row() or {}).get("sessionId")

    async def test_a_row_the_search_hides_is_not_the_next(self):
        # the next one you can see: one you cannot is no row Enter can go to
        kiwi = row("ffff6666-0000-4000-8000-000000000006", "asks",
                   ts="2026-09-22T13:00:00.000Z", title="kiwi next",
                   tab_title="✳ kiwi next (claude)", name="webshop-c9")
        fleet = ui.Fleet([dict(OTHER, title="kiwi first"), dict(ASKING, title="kiwi park"),
                          dict(THIRD), kiwi, dict(BUSY)], True, "12:00:00")
        app = self.app(collector=self.collector(fleet=fleet, found={}))
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.search(app, pilot, "kiwi")
                await self.to_the_list(pilot)
                ids = [w.row.get("sessionId") for w in app.rows_on_screen()]
                self.assertNotIn(THIRD["sessionId"], ids)                         # control
                await self.select(app, pilot)
                await self.park_it(app, pilot, "later")
                self.assertEqual(self.state(app), ["parked"])
                self.assertEqual(self.on(app), kiwi["sessionId"])

    async def test_a_row_that_stays_in_said_keeps_it(self):
        # MORE RESULTS is what was said, not what it needs: the parked row stays there,
        # and the row after it can be an ended one, which Enter would reopen
        said = {"text": "the flamingo is pink", "who": "you",
                "ts": "2026-09-22T10:00:00.000Z", "key": (9, True, 9)}
        ended = {"text": "a flamingo", "who": "claude",
                 "ts": "2026-09-22T10:00:00.000Z", "key": (1, False, 1)}
        app = self.app(collector=self.collector(
            fleet=ui.Fleet([dict(ASKING), dict(BUSY)], True, "12:00:00"),
            found={"flamingo": {ASKING["sessionId"]: said, ENDED_SID: ended}}))
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.search(app, pilot, "flamingo")
                self.assertTrue(await self.until(pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
                await self.to_the_list(pilot)
                ids = [w.row.get("sessionId") for w in app.rows_on_screen()]
                self.assertEqual(ids, [ASKING["sessionId"], ENDED_SID])           # control
                self.assertEqual(self.on(app), ASKING["sessionId"])
                await self.park_it(app, pilot, "later")
                self.assertEqual(self.parks, [(ASKING["sessionId"], TS, "later")])
                self.assertEqual(self.heading_of(app), "MORE RESULTS")
                self.assertEqual(self.on(app), ASKING["sessionId"])
                self.assertEqual(self.z_says(app), "unpark")


DONE = dict(ASKING, attention="review")         # △: it finished its turn
LATER = "2026-09-22T11:30:00.000Z"


class TestTheHighlightStaysInNeedsYou(ParkTest):
    """You go to a session that needs you, and it stops needing you - it had
    finished and you looked (△), or you answered it (▲): the highlight stays in
    NEEDS YOU, on the next row, so Enter goes on to the next one (owner,
    2026-10-08). A row you only moved to takes the highlight along: Enter goes
    where you look."""

    _S = TestTheSearchFindsWhatWasSaid
    long_brief = TestTheHighlightStaysInItsGroup.long_brief

    def on(self, app):
        return (app.selected_row() or {}).get("sessionId")

    def focused_on(self, app):
        return (getattr(app.focused, "row", None) or {}).get("sessionId")

    async def go(self, pilot):
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()

    def scan(self, app, collector, *rows):
        """A scan that brings `rows`: what the collector answers from now on,
        and on the screen now."""
        collector.fleet_value = ui.Fleet([dict(r) for r in rows] + [dict(BUSY)],
                                         True, "12:00:05")
        app.show(ui.Fleet([dict(r) for r in rows] + [dict(BUSY)], True, "12:00:05"))

    async def test_a_finished_one_you_go_to_leaves_it_on_the_next(self):
        app = self.app(collector=self.fleet(DONE, dict(OTHER, attention="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])
            await self.go(pilot)
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(self.focused_on(app), OTHER["sessionId"])

    async def test_a_click_on_it_does_the_same(self):
        adapter = FakeAdapter()
        app = self.app(adapter=adapter,
                       collector=self.fleet(DONE, dict(OTHER, attention="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            w = next(w for w in app.query(ui.Row) if w.row["sessionId"] == ASKING["sessionId"])
            await pilot.click(w, offset=(4, 0))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked, [ASKING["sessionId"]])
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_one_you_answered_leaves_it_when_it_turns_busy(self):
        c = self.fleet(ASKING, OTHER)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.assertEqual(self.on(app), ASKING["sessionId"], "a question you have not answered")
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.state(app), ["busy"])
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(self.focused_on(app), OTHER["sessionId"])

    async def test_answered_while_its_window_opens(self):
        # the scan that saw it busy waited for the jump: shown when it lands
        adapter = GatedAdapter()
        c = self.fleet(ASKING, OTHER)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                c.fleet_value = ui.Fleet([dict(ASKING, attention="busy", ts=LATER),
                                          dict(OTHER), dict(BUSY)], True, "12:00:05")
                app.collect()
                await pilot.pause(0.1)
                self.assertEqual(self.state(app), ["asks"], "held while it opens")
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.state(app), ["busy"])
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_one_you_ended_leaves_it_on_the_next(self):
        # gone from the list is no longer needing you: the next one, not the top
        c = self.fleet(OTHER, ASKING, THIRD)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.scan(app, c, OTHER, THIRD)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_a_row_that_arrives_meanwhile_does_not_take_its_place(self):
        # the session that was under it: a new one sorted above is no "next"
        new = row("ffff7777-0000-4000-8000-000000000007", "blocked", ts=LATER,
                  title="New prompt", tab_title="✳ New prompt (claude)", name="webshop-a4")
        c = self.fleet(ASKING, OTHER)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER, new)
            await pilot.pause()
            await pilot.pause()
            needs = [r.get("sessionId") for g in app.groups() if g["heading"] == "NEEDS YOU"
                     for r in g["rows"]]
            self.assertEqual(needs, [new["sessionId"], OTHER["sessionId"]])        # control
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_an_older_jump_landing_late_is_not_where_you_went(self):
        import threading

        class TheOlderFails(GatedAdapter):
            def focus(self, row, deadline=5.0):
                said = super().focus(row, deadline)
                return ("iTerm2 did not answer in 5s"
                        if row.get("sessionId") == ASKING["sessionId"] else said)

        adapter = TheOlderFails()
        adapter.gates = {ASKING["sessionId"]: threading.Event(),
                         OTHER["sessionId"]: threading.Event()}
        c = self.fleet(ASKING, OTHER, THIRD)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("j", "enter")
                await pilot.pause(0.1)
                adapter.gates[OTHER["sessionId"]].set()     # the latest lands first
                await pilot.pause(0.1)
                await pilot.pause()
                adapter.gates[ASKING["sessionId"]].set()    # and the older one late
                await pilot.pause(0.1)
                await pilot.pause()
            finally:
                for gate in adapter.gates.values():
                    gate.set()
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.scan(app, c, ASKING, dict(OTHER, attention="busy", ts=LATER), THIRD)
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_a_parked_one_you_go_to_keeps_it(self):
        # you went to it in PARKED: it unparks and drops to STOPPED, and the
        # highlight goes with it - it was never in NEEDS YOU (review s3)
        app = self.app(collector=self.fleet(dict(OTHER, attention="review"), parked(was="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), ASKING["sessionId"])
            self.assertEqual(self.focused_on(app), ASKING["sessionId"])

    async def test_a_parked_question_you_go_to_takes_it_along(self):
        # unparked, it asks you again - but you went to it in PARKED
        c = self.fleet(OTHER, parked(was="asks"))
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.assertEqual(self.state(app), ["asks"])
            self.scan(app, c, OTHER, dict(ASKING, attention="busy", ts=LATER))
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_failed_jump_after_one_that_worked(self):
        adapter = FakeAdapter()
        c = self.fleet(ASKING, OTHER)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), OTHER["sessionId"])                    # control
            self.scan(app, c, dict(ASKING, ts="2026-09-22T12:30:00.000Z"), OTHER)
            await pilot.pause()
            adapter.answer = "iTerm2 did not answer in 5s"
            w = next(w for w in app.query(ui.Row) if w.row["sessionId"] == ASKING["sessionId"])
            await pilot.click(w, offset=(4, 0))
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(adapter.asked[-1], ASKING["sessionId"])
            self.scan(app, c, dict(ASKING, attention="busy", ts="2026-09-22T13:30:00.000Z"), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_arrows_while_its_window_opens_end_it(self):
        adapter = GatedAdapter()
        c = self.fleet(ASKING, OTHER)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("down", "up")
                await pilot.pause()
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])                   # control
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_answered_while_a_search_hides_it(self):
        # it left NEEDS YOU while you typed: Esc shows the next one, not it in BUSY
        fleet = ui.Fleet([dict(ASKING), dict(OTHER, title="kiwi one"), dict(BUSY)],
                         True, "12:00:00")
        c = self._S.collector(self, fleet=fleet, found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.go(pilot)
                await self._S.search(self, pilot, "kiwi", app=app)
                ids = [w.row.get("sessionId") for w in app.rows_on_screen()]
                self.assertNotIn(ASKING["sessionId"], ids)                        # control
                self.scan(app, c, dict(ASKING, attention="busy", ts=LATER),
                          dict(OTHER, title="kiwi one"))
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                await pilot.pause()
                self.assertIn(ASKING["sessionId"],
                              [w.row.get("sessionId") for w in app.rows_on_screen()])
                self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_a_row_that_came_after_you_went_can_be_the_next(self):
        # the rows around it when it leaves, not when you went
        new = row("ffff8888-0000-4000-8000-000000000008", "asks", ts=TS,
                  title="New question", tab_title="✳ New question (claude)", name="webshop-g7")
        c = self.fleet(ASKING, OTHER)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.scan(app, c, ASKING, new, OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])                   # control
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), new, OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), new["sessionId"])

    async def test_a_session_given_a_window_counts(self):
        # running with no window: Enter attaches it - that is going there too
        bg = row("52bbbe00-ccf8-45fa-9cc8-8cda94980569", "asks", ts=TS, tab_title="",
                 tty="", windowed=False, kind="background", title="Background question")
        adapter = FakeAdapter()
        c = self.fleet(bg, OTHER)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.assertEqual(adapter.attached, ["claude attach 52bbbe00"])        # control
            self.scan(app, c, dict(bg, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_once_it_stopped_needing_you_it_is_a_row_like_any(self):
        c = self.fleet(ASKING)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER))
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"], "alone: it goes with it")
            self.scan(app, c, dict(ASKING, ts="2026-09-22T12:30:00.000Z"), OTHER)
            await pilot.pause()
            self.scan(app, c, dict(ASKING, attention="busy", ts="2026-09-22T13:30:00.000Z"), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    def kiwi(self):
        """NEEDS YOU is X, A, B, C; the search "kiwi" shows X, A and C."""
        c4 = row("ffff9999-0000-4000-8000-000000000009", "asks", ts=TS, title="kiwi c",
                 tab_title="✳ kiwi c (claude)", name="webshop-h8")
        return [dict(OTHER, title="kiwi x"), dict(ASKING, title="kiwi a"),
                dict(THIRD, title="hidden b"), c4]

    async def kiwi_go(self, app, pilot):
        """Search "kiwi", the keys to the list, down to A, and go there."""
        await self._S.search(self, pilot, "kiwi", app=app)
        await pilot.press("enter")                  # the keys to the list: X
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        self.assertEqual(self.on(app), ASKING["sessionId"])
        await self.go(pilot)

    async def test_in_a_search_the_next_is_one_you_can_see(self):
        x, a, b, c4 = self.kiwi()
        c = self._S.collector(self, fleet=ui.Fleet([dict(r) for r in (x, a, b, c4, BUSY)],
                                                   True, "12:00:00"), found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.kiwi_go(app, pilot)
                self.scan(app, c, x, dict(a, attention="busy", ts=LATER), b, c4)
                await pilot.pause()
                await pilot.pause()
                self.assertEqual(self.on(app), c4["sessionId"])
                self.assertEqual(self.focused_on(app), c4["sessionId"])

    async def test_in_a_search_with_none_left_to_see_it_goes_with_it(self):
        # B still needs you, but the search hides it: the highlight goes with
        # A, not to the top row of another group
        x, a, b, c4 = self.kiwi()
        kept = dict(x, attention="stopped")
        c = self._S.collector(self, fleet=ui.Fleet([dict(r) for r in (kept, a, b, BUSY)],
                                                   True, "12:00:00"), found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._S.search(self, pilot, "kiwi", app=app)
                await pilot.press("enter")              # the keys to the list: A
                await pilot.pause()
                self.assertEqual(self.on(app), ASKING["sessionId"])               # control
                await self.go(pilot)
                self.scan(app, c, kept, dict(a, attention="busy", ts=LATER), b)
                await pilot.pause()
                await pilot.pause()
                self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_park_in_a_search_after_the_go_keeps_its_own_next(self):
        x, a, b, c4 = self.kiwi()
        c = self._S.collector(self, fleet=ui.Fleet([dict(r) for r in (x, a, b, c4, BUSY)],
                                                   True, "12:00:00"), found={})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.kiwi_go(app, pilot)
                await self.park_it(app, pilot, "later")
                self.assertEqual(self.state(app), ["parked"])
                self.assertEqual(self.on(app), c4["sessionId"])

    async def test_a_park_under_said_after_the_go_keeps_it(self):
        # the park keeps the highlight on a row that stays under MORE RESULTS: the go
        # before it does not take it to the next one that needs you
        said = {"text": "the flamingo is pink", "who": "you",
                "ts": "2026-09-22T10:00:00.000Z", "key": (9, True, 9)}
        c = self._S.collector(self, fleet=ui.Fleet(
            [dict(ASKING), dict(OTHER, title="flamingo pond"), dict(BUSY)], True, "12:00:00"),
            found={"flamingo": {ASKING["sessionId"]: said}})
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._S.search(self, pilot, "flamingo", app=app)
                self.assertTrue(await self._S.until(self, pilot,
                                                    lambda: "MORE RESULTS" in self.screen_text(app)))
                await pilot.press("enter")              # the keys to the list
                await pilot.pause()
                await self.select(app, pilot)
                self.assertEqual(self.heading_of(app), "MORE RESULTS")                    # control
                await self.go(pilot)
                await self.park_it(app, pilot, "later")
                self.assertEqual(self.heading_of(app), "MORE RESULTS")
                self.assertEqual(self.on(app), ASKING["sessionId"])

    async def said_go(self, app, pilot, attention):
        """Search "flamingo": ASKING under MORE RESULTS, OTHER in NEEDS YOU; go to ASKING."""
        await self._S.search(self, pilot, "flamingo", app=app)
        self.assertTrue(await self._S.until(self, pilot, lambda: "MORE RESULTS" in self.screen_text(app)))
        await pilot.press("enter")                  # the keys to the list
        await pilot.pause()
        await self.select(app, pilot)
        self.assertEqual(self.heading_of(app), "MORE RESULTS")                            # control
        await self.go(pilot)

    def said_collector(self, attention):
        said = {"text": "the flamingo is pink", "who": "you",
                "ts": "2026-09-22T10:00:00.000Z", "key": (9, True, 9)}
        return self._S.collector(self, fleet=ui.Fleet(
            [dict(ASKING, attention=attention), dict(OTHER, title="flamingo pond"), dict(BUSY)],
            True, "12:00:00"), found={"flamingo": {ASKING["sessionId"]: said}})

    async def test_a_question_you_go_to_under_said_takes_it_along(self):
        # MORE RESULTS is what was said, not what needs you: a row like any other
        c = self.said_collector("asks")
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.said_go(app, pilot, "asks")
                self.scan(app, c, dict(ASKING, attention="busy", ts=LATER),
                          dict(OTHER, title="flamingo pond"))
                await pilot.pause()
                await pilot.pause()
                self.assertEqual(self.state(app), ["busy"])
                self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_finished_one_you_go_to_under_said_takes_it_along(self):
        c = self.said_collector("review")
        app = self.app(collector=c)
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.said_go(app, pilot, "review")
                self.assertEqual(self.state(app), ["stopped"])
                self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_second_enter_whose_first_jump_fails_late(self):
        # the window was slow, so Enter again: the second jump works, the first
        # fails after it - that failure is not the latest jump's
        import threading

        class FirstFailsLate(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.first = threading.Event()

            def focus(self, row, deadline=5.0):
                self.asked.append(row.get("sessionId"))
                if len(self.asked) == 1:
                    self.first.wait(10)
                    return "iTerm2 did not answer in 5s"
                return "focused s022"

        adapter = FirstFailsLate()
        c = self.fleet(ASKING, OTHER)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.pause()
            finally:
                adapter.first.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(adapter.asked, [ASKING["sessionId"]] * 2)               # control
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def test_an_unpark_of_another_session_keeps_the_go(self):
        # Enter on a parked row, its window slow; up to a finished one, Enter:
        # both land, and the parked one's unpark is not about this one
        import threading
        adapter = GatedAdapter()
        adapter.gates = {THIRD["sessionId"]: threading.Event(),
                         ASKING["sessionId"]: threading.Event()}
        app = self.app(adapter=adapter, collector=self.fleet(
            DONE, dict(OTHER, attention="review"),
            dict(THIRD, attention="parked", park_was="asks", park_note="x")))
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await self.select(app, pilot, THIRD["sessionId"])
                await pilot.press("enter")
                await pilot.pause(0.1)
                await self.select_up(app, pilot, ASKING["sessionId"])
                await pilot.press("enter")
                await pilot.pause(0.1)
                adapter.gates[THIRD["sessionId"]].set()     # the parked one lands first
                await pilot.pause(0.1)
                adapter.gates[ASKING["sessionId"]].set()
                await pilot.pause(0.1)
                await pilot.pause()
            finally:
                for gate in adapter.gates.values():
                    gate.set()
            await pilot.pause()
            self.assertEqual(self.state(app, THIRD["sessionId"]), ["asks"])       # control
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), OTHER["sessionId"])

    async def select_up(self, app, pilot, sid):
        for _ in range(5):
            if (app.selected_row() or {}).get("sessionId") == sid:
                return
            await pilot.press("up")
            await pilot.pause()
        self.fail(f"{sid} is not on the screen")

    async def test_a_row_you_only_moved_to_takes_it_along(self):      # control
        c = self.fleet(OTHER, ASKING)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            self.scan(app, c, OTHER, dict(ASKING, attention="busy", ts=LATER))
            await pilot.pause()
            self.assertEqual(self.state(app), ["busy"])
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_moved_away_and_back_it_takes_it_along(self):
        # the arrows are yours: after them it is a row you moved to
        c = self.fleet(ASKING, OTHER)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            await pilot.press("down", "up")
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_a_jump_that_failed_is_not_going_there(self):       # control
        c = self.fleet(ASKING, OTHER)
        app = self.app(adapter=FakeAdapter(answer="iTerm2 did not answer in 5s"), collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER), OTHER)
            await pilot.pause()
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_moved_during_the_jump_it_stays_where_you_moved(self):
        adapter = GatedAdapter()
        app = self.app(adapter=adapter,
                       collector=self.fleet(DONE, dict(OTHER, attention="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(0.1)
                await pilot.press("down", "down")       # past the next one, to BUSY
                await pilot.pause()
                self.assertEqual(self.on(app), BUSY["sessionId"])
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), BUSY["sessionId"])

    async def test_alone_in_needs_you_it_goes_with_the_row(self):
        # into STOPPED, under a row above it there: not the top row
        app = self.app(collector=self.fleet(
            DONE, dict(OTHER, attention="stopped", ts=1790000000.0)))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.go(pilot)
            self.assertEqual(self.state(app), ["stopped"])
            stopped = [r.get("sessionId") for g in app.groups() if g["heading"] == "STOPPED"
                       for r in g["rows"]]
            self.assertEqual(stopped, [OTHER["sessionId"], ASKING["sessionId"]])  # control
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_the_last_one_leaves_it_on_the_row_above(self):
        app = self.app(collector=self.fleet(dict(OTHER, attention="review"),
                                            dict(THIRD, attention="review"), DONE))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.assertEqual(self.state(app), ["stopped"])
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_in_the_middle_it_takes_the_one_below(self):
        app = self.app(collector=self.fleet(dict(OTHER, attention="review"), DONE,
                                            dict(THIRD, attention="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.assertEqual(self.on(app), THIRD["sessionId"])

    async def test_a_stopped_one_you_go_to_takes_it_along(self):
        # NEEDS YOU only: you went to it in STOPPED - a row that needs you is
        # there, and the highlight still goes with the one you went to
        c = self.fleet(dict(ASKING, attention="stopped"), dict(OTHER, attention="stopped"), THIRD)
        app = self.app(collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await self.go(pilot)
            self.scan(app, c, dict(ASKING, attention="busy", ts=LATER),
                      dict(OTHER, attention="stopped"), THIRD)
            await pilot.pause()
            self.assertEqual(self.state(app), ["busy"])
            self.assertEqual(self.on(app), ASKING["sessionId"])

    async def test_the_next_sessions_brief_starts_at_its_top(self):
        app = self.app(collector=self.long_brief(DONE, dict(OTHER, attention="review")))
        async with app.run_test(size=(160, 20)) as pilot:
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            app.query_one("#detail").scroll_to(y=10, animate=False)
            await pilot.pause()
            self.assertGreater(app.query_one("#detail").scroll_y, 0)              # control
            await self.go(pilot)
            await pilot.pause()
            self.assertEqual(self.on(app), OTHER["sessionId"])
            self.assertEqual(app.query_one("#detail").scroll_y, 0)

    async def test_a_search_that_hides_it_is_not_it_leaving(self):
        # it still needs you: the search hid it, it did not answer you
        fleet = ui.Fleet([dict(OTHER, title="kiwi one"), dict(ASKING),
                          dict(THIRD, title="kiwi two"), dict(BUSY)], True, "12:00:00")
        app = self.app(collector=self._S.collector(self, fleet=fleet, found={}))
        with mock.patch.object(ui, "CONTENT_PAUSE", 0.1):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self.select(app, pilot)
                await self.go(pilot)
                await self._S.search(self, pilot, "kiwi", app=app)
                ids = [w.row.get("sessionId") for w in app.rows_on_screen()]
                self.assertNotIn(ASKING["sessionId"], ids)                        # control
                # in the box still: Enter there gives the keys to the top row
                self.assertEqual(self.on(app), OTHER["sessionId"], "the top row, as for any search")


class TestTheParkTargetLightsUp(ParkTest):
    async def test_park_lights_up_under_the_mouse(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            w = next(w for w in app.query(ui.Row) if w.row["sessionId"] == ASKING["sessionId"])
            line = "".join(t for t, _ in w.spans_lines()[1])
            await pilot.hover(w, offset=(line.index(ui.engine.UI_PARK) + 2, 1))
            await pilot.pause()
            self.assertEqual(TestClickableThingsLightUp.roles_lit(None, w), {ui.engine.UI_PARK})


class TestTheFooterFollowsThePark(ParkTest):
    """The footer's widgets, not app.active_bindings: those are asked afresh on
    every read, while the footer on the screen is drawn once - and was left
    saying `z unpark` on a row that was unparked (review 1 of slice 2)."""

    def drawn(self, app):
        from textual.widgets._footer import FooterKey
        return sorted(k.description for k in app.query(FooterKey) if k.key == "z")

    async def settle(self, pilot):
        for _ in range(4):
            await pilot.pause()

    async def test_after_a_park_it_says_unpark(self):              # control
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["park"])
            await self.park_it(app, pilot, "later")
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["unpark"])

    async def test_after_z_unparks_it_says_park(self):
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            await self.select(app, pilot)
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["unpark"])
            await pilot.press("z")
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["park"])

    async def test_after_a_go_unparks_it_says_park(self):
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            await self.select(app, pilot)
            await pilot.press("enter")
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["park"])

    async def test_a_scan_that_parks_the_row_says_unpark(self):
        # parked from another list: the scan moves the selected row
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            app.show(ui.Fleet([parked(), dict(BUSY)], True, "12:00:05"))
            await self.settle(pilot)
            self.assertEqual((app.selected_row() or {}).get("sessionId"), ASKING["sessionId"])
            self.assertEqual(self.drawn(app), ["unpark"])

    async def test_a_row_that_turns_busy_takes_park_away(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["park"])
            app.show(ui.Fleet([dict(ASKING, attention="busy", ts="2026-09-23T10:00:00.000Z"),
                               dict(BUSY)], True, "12:00:05"))
            await self.settle(pilot)
            self.assertEqual((app.selected_row() or {}).get("sessionId"), ASKING["sessionId"])
            self.assertEqual(self.drawn(app), [])

    async def test_the_process_screen_takes_it_away_and_gives_it_back(self):
        # with no processes to show, nothing else redraws the footer
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(160, 40)) as pilot:
            await self.settle(pilot)
            await pilot.press("p")
            await self.settle(pilot)
            self.assertEqual(app.detail_mode, "procs")
            self.assertEqual(self.drawn(app), [])
            await pilot.press("escape")
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["park"])

    async def test_a_new_busy_turn_takes_unpark_away(self):
        # it can be parked neither before nor after: only the park changed
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            await self.select(app, pilot)
            await self.settle(pilot)
            self.assertEqual(self.drawn(app), ["unpark"])
            app.show(ui.Fleet([dict(ASKING, attention="busy", ts="2026-09-23T10:00:00.000Z"),
                               dict(BUSY)], True, "12:00:05"))
            await self.settle(pilot)
            self.assertEqual((app.selected_row() or {}).get("sessionId"), ASKING["sessionId"])
            self.assertEqual(self.drawn(app), [])


class TestAReopenEndsAPark(ParkTest):
    """Enter on an ended session reopens it: going to it, as for a running
    one - a park of it ends (review 2 of slice 2)."""

    _E = TestEndedRowsAfterTheSecondReview
    until, search, read = _E.until, _E.search, _E.read
    collector, ended_row_selected = _E.collector, _E.ended_row_selected

    # the engine keeps a live row's turn as epoch seconds (last_turn_ts); the
    # ENDED row carries the index's ISO text - the two never compare equal
    PARK_TS = 1790000000.25

    def parked_on_disk(self):
        import json
        import os
        path = ui.engine.parks_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump({ENDED_SID: {"ts": self.PARK_TS, "note": "later"}}, fh)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))

    async def reopen_with_a_scan_held(self, pilot, app, c):
        """Enter on the ENDED row, and while the reopen runs, a scan that read
        the park before the unpark and sees the session running again."""
        gate, real = threading.Event(), c.reopen_ended
        c.reopen_ended = lambda r: (gate.wait(5), real(r))[1]
        try:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await pilot.pause(0.2)
            live = row(ENDED_SID, "parked", ts=self.PARK_TS, park_was="review",
                       park_note="later", title="webshop pull request 207 CI speed")
            held = ui.Fleet([live, dict(BUSY)], True, "12:00:09")
            app.show(held)
            self.assertIs(app.held, held, "the scan waits for the reopen to land")
        finally:
            gate.set()
        self.assertTrue(await self.until(pilot, lambda: not app.acting))
        await pilot.pause()
        return [r.get("attention") for r in app.fleet.rows if r.get("sessionId") == ENDED_SID]

    async def test_a_scan_held_during_the_reopen_shows_it_unparked(self):
        self.parked_on_disk()
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            got = await self.reopen_with_a_scan_held(pilot, app, c)
            self.assertEqual(self.unparks, [ENDED_SID])
            self.assertEqual(got, ["review"], "as if it was never parked")

    async def test_a_held_scan_after_a_failed_reopen_stays_parked(self):  # control
        self.parked_on_disk()
        c = self.collector()
        c.reopen_answer = f"not reopening {ENDED_SID} - cwd is gone: /x"
        app = self.app(collector=c)
        async with app.run_test(size=(140, 40)) as pilot:
            got = await self.reopen_with_a_scan_held(pilot, app, c)
            self.assertEqual(got, ["parked"])

    async def test_a_reopen_that_found_it_running_unparks_it_too(self):
        for answer in ("focused s022", "attached in a new window",
                       ui.engine.terms.WENT[1] + "/dev/ttys022"):
            with self.subTest(answer=answer):
                self.unparks.clear()
                self.parked_on_disk()
                c = self.collector()
                c.reopen_answer = answer
                app = self.app(collector=c)
                async with app.run_test(size=(120, 40)) as pilot:
                    await self.ended_row_selected(pilot, app)
                    await pilot.press("enter")
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    self.assertEqual(self.unparks, [ENDED_SID])

    async def test_an_unpark_not_saved_is_said_after_the_reopen(self):
        self.parked_on_disk()
        self.saves = False
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertIn("could not save", app.status + app.note)

    async def test_an_unpark_not_saved_stays_said_until_a_key(self):
        # a scan clears the status line, and the reopen brought another window
        # to the front: the warning line keeps it (review 4 of slice 2)
        self.parked_on_disk()
        self.saves = False
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.show(ui.Fleet([dict(BUSY)], True, "12:00:09"))
            await pilot.pause()
            self.assertIn("71be stays parked - could not save the unpark", app.note)
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.note, "")

    async def test_an_unpark_saved_says_nothing_of_it(self):          # control
        self.parked_on_disk()
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(self.unparks, [ENDED_SID])
            self.assertTrue(app.status.startswith("reopened 71be"), app.status)
            self.assertEqual(app.note, "")

    async def test_a_reopen_unparks_it(self):
        self.parked_on_disk()
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(c.reopened, [ENDED_SID])
            self.assertEqual(self.unparks, [ENDED_SID])

    async def test_a_reopen_of_one_not_parked_unparks_nothing(self):  # control
        c = self.collector()
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(c.reopened, [ENDED_SID])
            self.assertEqual(self.unparks, [])

    async def test_a_reopen_that_failed_keeps_it(self):              # control
        self.parked_on_disk()
        c = self.collector()
        c.reopen_answer = f"not reopening {ENDED_SID} - cwd is gone: /x"
        app = self.app(collector=c)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.ended_row_selected(pilot, app)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(self.unparks, [])


class TestAParkEnds(ParkTest):
    async def test_z_on_a_parked_row_unparks_it(self):
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            self.assertEqual(self.z_says(app), "unpark")
            await pilot.press("z")
            await pilot.pause()
            await pilot.pause()
            self.assertIsNone(self.box(app), "no box: nothing to ask")
            self.assertEqual(self.unparks, [ASKING["sessionId"]])
            self.assertEqual(self.state(app), ["asks"])
            self.assertEqual(self.heading_of(app), "NEEDS YOU")
            self.assertNotIn("checked later", self.screen_text(app))
            row = next(w.row for w in app.query(ui.Row)
                       if w.row["sessionId"] == ASKING["sessionId"])
            self.assertEqual((row["park_note"], row["park_was"]), ("", ""),
                             "as an unparked row comes from a scan")

    async def test_an_unpark_that_is_not_saved_says_so_and_stays_parked(self):
        self.saves = False
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("z")
            await pilot.pause()
            self.assertEqual(self.state(app), ["parked"])
            app.show(ui.Fleet([parked(), dict(BUSY)], True, "12:00:05"))
            await pilot.pause()
            banner = str(app.query_one("#banner").content)
            self.assertIn("cccc stays parked - could not save the unpark", app.note)
            self.assertIn("cccc stays parked - could not save the unpark", banner)
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.note, "")

    async def test_a_go_whose_unpark_is_not_saved_keeps_it_said(self):
        # the jump brought another window to the front: on the warning line
        # until a key, not on the status line a scan clears
        self.saves = False
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            app.show(ui.Fleet([parked(), dict(BUSY)], True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["parked"])
            self.assertIn("cccc stays parked - could not save the unpark", app.note)

    async def test_going_to_it_unparks_it(self):
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.unparks, [ASKING["sessionId"]])
            self.assertEqual(self.state(app), ["asks"], "a question you have not answered")

    async def test_going_to_it_while_it_is_busy_ends_its_park(self):
        # a park on a question holds over a peer's turn (#54): while that turn
        # runs the row is busy, and going to it still ends the park (review)
        sid = ASKING["sessionId"]
        real = ui.engine.load_parks
        ui.engine.load_parks = lambda path=None: {sid: {"ts": 1.0, "note": "later"}}
        self.addCleanup(setattr, ui.engine, "load_parks", real)
        app = self.app(collector=self.fleet(dict(ASKING, attention="busy", ask="")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.unparks, [sid])

    def disk_park(self, parks):
        real = ui.engine.load_parks
        ui.engine.load_parks = lambda path=None: parks
        self.addCleanup(setattr, ui.engine, "load_parks", real)

    async def go_while_a_scan_moves_it(self, start, moved):
        """Enter on `start`; while its window opens, a scan shows it as `moved`."""
        adapter = GatedAdapter()
        c = self.fleet(start)
        app = self.app(adapter=adapter, collector=c)
        async with app.run_test(size=(120, 30)) as pilot:
            try:
                await pilot.pause()
                await self.select(app, pilot)
                await pilot.press("enter")
                await pilot.pause(0.1)
                c.fleet_value = ui.Fleet([dict(moved), dict(BUSY)], True, "12:00:05")
                app.collect()
                await pilot.pause(0.1)
            finally:
                adapter.gate.set()
            await pilot.pause(0.1)
            await pilot.pause()

    async def test_a_turn_that_starts_while_its_window_opens_still_ends_the_park(self):
        # review 2, 2026-11-09: the newer turn made the go return before the unpark
        sid = ASKING["sessionId"]
        self.disk_park({sid: {"ts": TS, "note": "later"}})
        await self.go_while_a_scan_moves_it(parked(), dict(ASKING, attention="busy", ask="", ts=LATER))
        self.assertEqual(self.unparks, [sid])

    async def test_a_busy_row_that_moves_while_its_window_opens_still_ends_the_park(self):
        sid = ASKING["sessionId"]
        self.disk_park({sid: {"ts": 1.0, "note": "later"}})
        busy = dict(ASKING, attention="busy", ask="")
        await self.go_while_a_scan_moves_it(busy, dict(busy, ts=LATER))
        self.assertEqual(self.unparks, [sid])

    async def test_a_newer_turn_is_still_not_marked_seen(self):
        sid = ASKING["sessionId"]
        self.disk_park({sid: {"ts": TS, "note": "later"}})
        await self.go_while_a_scan_moves_it(parked(was="review"),
                                            dict(ASKING, attention="review", ask="", ts=LATER))
        self.assertEqual((self.unparks, self.marks), ([sid], []))

    async def test_a_moved_row_with_no_park_writes_nothing(self):        # control
        self.disk_park({})
        busy = dict(ASKING, attention="busy", ask="")
        await self.go_while_a_scan_moves_it(busy, dict(busy, ts=LATER))
        self.assertEqual(self.unparks, [])

    async def test_going_to_a_busy_row_with_no_park_writes_nothing(self):   # control
        real = ui.engine.load_parks
        ui.engine.load_parks = lambda path=None: {}
        self.addCleanup(setattr, ui.engine, "load_parks", real)
        app = self.app(collector=self.fleet(dict(ASKING, attention="busy", ask="")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.unparks, [])

    async def test_going_to_a_parked_finished_turn_leaves_it_stopped(self):
        # as if it was never parked: going to a finished turn is looking at it
        app = self.app(collector=self.fleet(parked(was="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.unparks, [ASKING["sessionId"]])
            self.assertEqual(self.marks, [(ASKING["sessionId"], TS)])
            self.assertEqual(self.state(app), ["stopped"])

    async def test_enter_on_one_with_no_window_keeps_it(self):
        # there is nothing to go to, as after a jump that failed: it stays
        # parked, a question and a finished turn alike
        for was in ("asks", "review"):
            with self.subTest(was=was):
                self.unparks.clear(), self.marks.clear()
                app = self.app(collector=self.fleet(
                    dict(parked(was=was), tty="ttys042", windowed=False)))
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    await self.select(app, pilot)
                    await pilot.press("enter")
                    await pilot.pause()
                    await pilot.pause()
                    self.assertIn("no window", str(app.query_one("#header").content))
                    self.assertEqual((self.unparks, self.marks), ([], []))
                    self.assertEqual(self.state(app), ["parked"])

    async def test_a_scan_from_before_the_go_keeps_it_stopped(self):
        # the unpark is applied before the look: a FINISHED row you went to
        # stays STOPPED, not FINISHED again (review 1 of slice 2)
        app = self.app(collector=self.fleet(parked(was="review")))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            app.show(ui.Fleet([parked(was="review"), dict(BUSY)], True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["stopped"])

    async def test_a_jump_that_failed_keeps_the_park(self):          # control
        app = self.app(adapter=FakeAdapter(answer="iTerm2 did not answer in 5s"),
                       collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(self.unparks, [])
            self.assertEqual(self.state(app), ["parked"])

    async def test_a_new_turn_ends_it(self):
        # the engine ends it (TestAParkedRow); a park made here must not hold it
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            self.assertEqual(self.state(app), ["parked"])
            app.show(ui.Fleet([dict(ASKING, ts="2026-09-23T10:00:00.000Z"), BUSY],
                              True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["asks"])


class TestAScanThatStartedEarlierDoesNotUndoIt(ParkTest):
    """A scan that read the parks before you parked, arriving after, must not
    move the row back - as a scan does not undo a look (keep_seen)."""

    async def test_a_park_stays(self):
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            app.show(ui.Fleet([dict(ASKING), BUSY], True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["parked"])
            self.assertIn("later", self.screen_text(app))

    async def test_an_unpark_stays(self):
        app = self.app(collector=self.fleet(parked()))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.select(app, pilot)
            await pilot.press("z")
            await pilot.pause()
            app.show(ui.Fleet([parked(), BUSY], True, "12:00:05"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["asks"])

    async def test_the_next_scan_that_agrees_lets_go(self):
        # once the parks on disk say it, they are the truth: parked elsewhere
        # (another list) after that is shown
        app = self.app(collector=self.fleet(ASKING))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await self.park_it(app, pilot, "later")
            app.show(ui.Fleet([parked(note="later"), BUSY], True, "12:00:05"))
            await pilot.pause()
            app.show(ui.Fleet([dict(ASKING), BUSY], True, "12:00:10"))
            await pilot.pause()
            self.assertEqual(self.state(app), ["asks"])
