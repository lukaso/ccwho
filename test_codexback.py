"""Codex threads come back after a restart as Claude Code sessions do: saved with the
pane and the options they ran with, started again with `codex resume <thread id>`.
A fake fleet, a fake CODEX_HOME and recorded commands: no Codex, no terminal."""
import json
import os
import unittest
from unittest import mock

import ccwho as runner
import ccwho_engine as engine
import ccwho_procs as procs
import test_starts
import testkit                              # noqa: F401 - no test reads your history
from test_codex import Home

T1 = "01a5eee7-6c14-78f1-b45a-ff4eb61ca7c8"
T2 = "01a5eee7-6cd2-7c42-9b31-4791f33c98c3"
CLAUDE = test_starts.A
DAEMON = "/u/.codex/packages/daemon/bin/codex app-server --listen unix://"


def thread(tid=T1, **kw):
    """As collect() gives one: here in a pane of Rex, by the daemon that serves it."""
    return dict({"thread": tid, "name": "Fix the cart", "cwd": "/p/webshop", "host_pid": 90, "originator": "codex-tui",
                 "source": "cli", "turn": "done", "ask": "", "ts": "t1", "pending_tool": False, "mtime": 1.0,
                 "tty": "ttys007", "terminal": "rex", "windowed": True, "tui_pid": 70, "opts": [],
                 "unsure": False, "elsewhere": False}, **kw)


def gone(tid=T1, **kw):
    """The same after Rex's restart: the daemon still holds it, and no terminal shows it."""
    return thread(tid, tty="", terminal="", windowed=None, tui_pid=None, **kw)


class TestItsOptions(unittest.TestCase):
    def test_what_is_kept(self):
        for cmd, want in (("codex", []), (f"/x/bin/codex resume {T1}", []),
                          ("codex -m gpt-9 --sandbox=read-only", ["-m", "gpt-9", "--sandbox", "read-only"]),
                          (f"codex -p work resume -a never {T1}", ["-p", "work", "-a", "never"]),
                          (f"codex resume {T1} -s read-only -a untrusted", ["-s", "read-only", "-a", "untrusted"]),
                          (f"codex resume {T1} fix -s read-only", []), ("codex resume cart -m x", []),
                          ("codex --dangerously-bypass-approvals-and-sandbox", []),     # asked for each time
                          ("codex -c a=b -C /other --search", []),
                          ("codex -m", []), ("codex -m $(x)", []), ("codex -m a;b", []),
                          ("codex fix -m", []), ("codex explain -p work", []),         # a prompt is no option
                          ("codex -- -m x", []), ("node /x/codex.js", []), ("", []), (None, [])):
            self.assertEqual(procs.codex_opts(cmd), want, cmd)


class TestWhereItIs(unittest.TestCase):
    """After codex_ttys: may a thread with no terminal be started again?"""

    def place(self, t, commands, ttys, where=None):
        engine.codex_places([t], commands, ttys, where or {})
        return t

    def test_in_a_terminal(self):
        t = self.place(thread(tty="", opts=None, tui_pid=None), {90: DAEMON, 70: f"codex -m x resume {T1}"},
                       {70: "ttys007"}, {T1: "ttys007"})
        self.assertEqual((t["tui_pid"], t["opts"], t["unsure"], t["elsewhere"]), (70, ["-m", "x"], False, False))

    def test_only_the_shared_server_has_it(self):
        t = self.place(gone(), {90: DAEMON}, {})
        self.assertEqual((t["unsure"], t["elsewhere"], t["opts"]), (False, False, []))

    def test_another_app_has_it(self):
        for cmd in ("/Applications/ChatGPT.app/codex app-server", "/v/bin/codex -c a=true app-server", "", None):
            t = self.place(gone(), {90: cmd, 71: "codex"}, {71: "ttys009"})
            self.assertEqual((t["elsewhere"], t["unsure"]), (True, False), cmd)

    def test_any_codex_in_a_terminal_may_show_it(self):
        """/new and /resume change the thread of one that runs: its command line stays."""
        for cmd in ("codex", "codex resume", f"codex resume {T2}", "codex -C /other"):
            self.assertTrue(self.place(gone(), {90: DAEMON, 71: cmd}, {71: "ttys009"})["unsure"], cmd)
        for cmd in ("vim", "codex exec hi", None):                      # draws no thread
            self.assertFalse(self.place(gone(), {90: DAEMON, 71: cmd}, {71: "ttys009"})["unsure"], cmd)
        self.assertFalse(self.place(gone(source="exec"), {90: DAEMON, 71: "codex"}, {71: "ttys009"})["unsure"])


class TestTheSave(unittest.TestCase):
    def saved(self, *threads, **kw):
        rows = engine.codex_rows({"codex_threads": list(threads)}, now=10)
        return engine.manifest_from_rows([], now=5, codex=rows, **kw)

    def test_an_entry(self):
        man = self.saved(thread(opts=["-m", "x"]), rex_panes={"ttys007": {"pane": "block:7"}})
        e_, = man["codex"]
        self.assertEqual({k: e_[k] for k in ("kind", "sessionId", "cwd", "terminal", "tty", "pid", "opts", "rexPane")},
                         {"kind": "codex", "sessionId": T1, "cwd": "/p/webshop", "terminal": "rex", "tty": "ttys007",
                          "pid": 70, "opts": ["-m", "x"], "rexPane": "block:7"})
        self.assertEqual((man["count"], man["sessions"]), (0, []))      # an older ccwho reads these, and never the others
        self.assertEqual(engine.saved_entries(json.loads(json.dumps(man))), [e_])

    def test_only_one_in_a_terminal(self):
        self.assertEqual(self.saved(gone(), thread(T2, source="exec", tty=""))["codex"], [])

    def test_one_whose_terminal_is_not_known_is_said(self):
        man = self.saved(gone(unsure=True))
        self.assertEqual((man["codex"], man["skippedWhy"]), ([], {engine.NO_TERMINAL: 1}))

    def test_why_not_and_the_last_save(self):
        man = self.saved(thread(), why_not=lambda r: "cwd is in a temp dir")
        self.assertEqual((man["codex"], man["skippedWhy"]), ([], {"cwd is in a temp dir": 1}))
        was = self.saved(thread(), rex_panes={"ttys007": {"pane": "block:7"}})["codex"][0]
        again = self.saved(thread(), rex_panes=None, rex_known={T1: was})["codex"][0]
        self.assertEqual(again["rexPane"], "block:7")                   # Rex did not answer: the same process
        other = self.saved(thread(tui_pid=71), rex_panes=None, rex_known={T1: was})["codex"][0]
        self.assertEqual(other["rexPane"], "")

    def test_a_list_open_since_before_never_starts_one(self):
        """It takes the new engine and keeps its old ccwho.py, which knows no Codex and
        asks manifest_entries: for that one the thread is not there."""
        self.assertEqual(engine.manifest_entries(self.saved(thread())), [])

    def test_damaged_entries(self):
        good = {"kind": "x", "sessionId": T1, "cwd": "/p"}
        for bad in (None, 5, "x", {"a": 1}):
            self.assertEqual(engine.saved_entries({"sessions": [], "codex": bad}), [])
        got, = engine.saved_entries({"codex": [5, good]})
        self.assertEqual(got["kind"], "codex")                          # by the list it is in


class TestTheLine(unittest.TestCase):
    E = {"kind": "codex", "sessionId": T1, "cwd": "/p/web shop"}

    def test_the_line(self):
        self.assertEqual(engine.restore_command(self.E), f"cd '/p/web shop' && codex resume {T1}")
        self.assertEqual(engine.restore_command(dict(self.E, codexHome="/h o", opts=["-m", "gpt-9"])),
                         f"cd '/p/web shop' && CODEX_HOME='/h o' codex resume -m gpt-9 {T1}")
        self.assertEqual(engine.start_word(self.E), "codex")
        self.assertEqual(engine.held_note(self.E), "")

    def test_off_disk_nothing_odd_is_typed(self):
        for bad in (["-m", "$(x)"], ["--exec", "x"], ["-m"], "x", ["-m", 5], [5, "x"], {"-m": 1}):
            self.assertEqual(engine.restore_command(dict(self.E, opts=bad)),
                             f"cd '/p/web shop' && codex resume {T1}", bad)
        self.assertEqual(engine.restore_command(dict(self.E, codexHome=5)), f"cd '/p/web shop' && codex resume {T1}")
        for sid in ("x; rm y", "", None, "abcdefgh12"):                 # codex takes a name too: an id only
            self.assertIsNone(engine.restore_command(dict(self.E, sessionId=sid)), sid)

    def test_it_is_never_resumed_as_claude(self):
        self.assertNotIn("claude", engine.restore_command(dict(self.E, _plain=True, configDir="/c")))

    def test_what_a_running_thread_does(self):
        def does(t):
            return engine.resolve_open(T1, engine.codex_rows({"codex_threads": [t]}, now=10), [self.E])
        self.assertEqual(does(thread()), ("jump", "s007"))
        self.assertEqual(does(gone())[0], "resume")                     # the server outlived the terminal
        for kw in ({"unsure": True}, {"elsewhere": True}):
            self.assertEqual(does(gone(**kw))[0], "program", kw)
        self.assertEqual(does(gone(source="exec"))[0], "program")


class Codexes(test_starts.Commands):
    def setUp(self):
        super().setUp()
        self.home = Home()
        self.addCleanup(self.home.done)
        os.environ["CODEX_HOME"] = self.home.path
        self.home.rollout(T1, cwd=self.cwd)
        self.home.rollout(T2, cwd=self.cwd)
        self.threads = []

        def collect(cache=None, status=None, **k):
            if status is not None:
                status["source_ok"] = True
            return list(self.live), {"codex_threads": self.threads}
        for obj, name, fake in ((engine, "collect", collect), (runner, "temp_roots", lambda: [])):
            p = mock.patch.object(obj, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def t(self, tid=T1, make=thread, **kw):
        return make(tid, cwd=self.cwd, **kw)

    def put_save(self, *entries, **more):
        man = dict({"version": 1, "savedAt": test_starts.T, "count": 0, "skipped": 0, "sessions": [],
                    "codex": list(entries)}, **more)
        with open(os.path.join(self.d, "restore", "2026-12-15T0800.json"), "w") as fh:
            json.dump(man, fh)

    def entry(self, tid=T1, **kw):
        return dict({"kind": "codex", "sessionId": tid, "cwd": self.cwd, "project": "webshop", "terminal": "iterm2",
                     "codexHome": self.home.path}, **kw)


class TestSaveAndRestore(Codexes):
    def newest(self):
        d = os.path.join(self.d, "restore")
        with open(os.path.join(d, sorted(os.listdir(d))[-1])) as fh:
            return json.load(fh)

    def test_a_save_holds_it_with_no_claude_open(self):
        self.threads = [self.t(terminal="iterm2")]
        rc, out = self.run_("save")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 Codex", out)
        e_, = self.newest()["codex"]
        self.assertEqual((e_["sessionId"], e_["codexHome"]), (T1, self.home.path))

    def test_threads_it_could_not_read_stay_in_the_next_save(self):
        self.put_save(self.entry(), boot="b1")
        self.threads, self.live = None, [test_starts.row(cwd=self.cwd)]
        with mock.patch.object(runner, "_boot_id", lambda: "b1"):
            self.run_("save")
        man = self.newest()
        self.assertEqual(man["count"], 1)                       # the new save
        self.assertEqual([e_["sessionId"] for e_ in man["codex"]], [T1])
        with mock.patch.object(runner, "_boot_id", lambda: "b2"):       # after a restart: none of it runs
            self.run_("save", "--out", os.path.join(self.d, "after.json"))
        with open(os.path.join(self.d, "after.json")) as fh:
            self.assertEqual(json.load(fh)["codex"], [])

    def test_threads_it_could_not_read_are_said(self):
        self.threads, self.live = None, [test_starts.row(cwd=self.cwd)]
        self.assertIn("could not be read", self.run_("save")[1])

    def test_what_the_save_could_not_place_is_said(self):
        self.put_save(self.entry(), skipped=2, skippedWhy={engine.NO_TERMINAL: 2})
        self.assertIn("2 Codex thread(s)", self.run_("restore", "--open")[1])

    def test_it_is_started_again(self):
        self.put_save(self.entry(opts=["-m", "x"]))
        self.threads = [self.t(make=gone)]                              # the server still has it
        rc, out = self.run_("restore", "--open")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"codex resume -m x {T1}", self.typed_out())
        self.assertIn("1 with codex", out)

    def test_one_that_runs_is_left(self):
        self.put_save(self.entry())
        for t, word in ((self.t(), "already open"), (self.t(make=gone, unsure=True), "may be open"),
                        (self.t(make=gone, elsewhere=True), "another app")):
            self.threads = [t]
            rc, out = self.run_("restore", "--open")
            self.assertIn(word, out)
            self.assertNotIn("codex resume", self.typed_out())

    def test_what_o_says_of_those_it_left(self):
        said = lambda: runner.reopen_saved(None)                # noqa: E731
        self.home.rollout(T2, cwd=self.cwd)
        self.put_save(self.entry(), self.entry(T2))
        self.threads = [self.t(make=gone, unsure=True), self.t(T2, make=gone, elsewhere=True)]
        out = said()
        for wrong in ("running", "ran", "Claude Desktop"):
            self.assertNotIn(wrong, out)
        self.assertIn("2 Codex thread(s) not started", out)
        self.assertIn("ccwho restore --open", out)
        self.assertNotIn("already running", self.run_("restore", "--open")[1])
        self.threads = [self.t(make=gone, unsure=True)]         # and T2 is free
        out = said()
        self.assertTrue(out.startswith("reopened 1"), out)
        self.assertIn("1 Codex thread(s) not started", out)
        self.assertNotIn("Claude Desktop", out)

    def test_what_o_says_of_those_not_in_the_save(self):
        self.put_save(self.entry(), skipped=2, skippedWhy={engine.NO_TERMINAL: 2})
        self.assertIn("2 Codex thread(s) are not in it", runner.reopen_saved(None))
        self.threads = [self.t()]                               # all of it runs
        out = runner.reopen_saved(None)
        self.assertIn("already running", out)
        self.assertIn("2 Codex thread(s) are not in it", out)
        self.threads = []
        self.put_save(self.entry())                             # control
        self.assertNotIn("not in it", runner.reopen_saved(None))

    def test_a_save_of_none_it_can_place_says_so(self):
        self.threads = [self.t(make=gone, unsure=True)]
        out = self.run_("save")[1]
        self.assertIn("nothing written", out)
        self.assertIn("1 Codex thread(s)", out)

    def test_not_read_is_not_started(self):
        self.put_save(self.entry())
        self.threads = None
        rc, out = self.run_("restore", "--open")
        self.assertEqual(rc, 1)
        self.assertIn("could not be read", out)
        self.assertNotIn("codex resume", self.typed_out())

    def test_in_its_rex_pane(self):
        self.put_save(self.entry(terminal="rex", rexPane="block:7"))
        pane = {"pane": "block:7", "tab": ("s", "block:7"), "front": 5}
        typed = []
        rex = engine.terms.REX
        with mock.patch.object(rex, "panes_by_tty", lambda *a: {"ttys007": pane}), \
                mock.patch.object(engine, "idle_snapshot", lambda: {"ttys007"}), \
                mock.patch.object(rex, "present", lambda: True), \
                mock.patch.object(rex, "resuming", lambda *a: ""), \
                mock.patch.object(rex, "still_at", lambda *a: ""), \
                mock.patch.object(rex, "type_over", lambda p, line, left: typed.append((p["pane"], line)) or ""):
            rc, out = self.run_("restore", "--open")
        self.assertEqual(rc, 0, out)
        (at, line), = typed
        self.assertEqual(at, "block:7")
        self.assertTrue(line.endswith(f"codex resume {T1}"), line)

    def test_check(self):
        self.put_save(self.entry(), self.entry(T2))
        self.assertEqual(self.run_("restore", "--check")[0], 0)
        os.unlink(self.home.rollout(T2))
        rc, out = self.run_("restore", "--check")
        self.assertEqual(rc, 1)
        self.assertIn("transcript is gone", out)

    def test_the_list_of_it(self):
        self.put_save(self.entry())
        self.threads = [self.t(make=gone)]
        self.assertIn(f"codex resume {T1}", self.run_("restore")[1])
        self.threads = [self.t()]
        out = self.run_("restore")[1]
        self.assertIn(f"running now - ccwho open {T1}", out)
        self.assertNotIn("codex resume", out)

    def test_open_by_its_id(self):
        self.put_save(self.entry())
        self.threads = [self.t(make=gone)]
        rc, out = self.run_("open", T1)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"codex resume {T1}", self.typed_out())
        went = []
        self.threads = [self.t()]
        with mock.patch.object(engine.terms, "focus", lambda app, tty, d: went.append((app.key, tty)) or "focused it"):
            self.run_("open", T1)
        self.assertEqual(went, [("rex", "ttys007")])

    def test_open_when_the_threads_are_not_read(self):
        self.put_save(self.entry())
        self.threads = None
        self.assertEqual(self.run_("open", T1)[0], 4)
        self.assertNotIn("codex resume", self.typed_out())

    def test_a_launch_lets_go_when_it_is_seen(self):
        self.assertTrue(runner.claim_launch(T1))
        self.assertFalse(runner.claim_launch(T1))
        self.threads = [self.t()]
        with mock.patch.object(runner, "release_claims") as release:
            runner.scan(cache={})
        self.assertIn(T1, release.call_args[0][0])
        self.threads = [self.t(make=gone)]                              # not seen: the server alone has it
        with mock.patch.object(runner, "release_claims") as release:
            runner.scan(cache={})
        self.assertNotIn(T1, release.call_args[0][0])


class TestTheList(unittest.TestCase):
    """The list's save menu and its claims count a thread a terminal shows as running."""

    def test_what_the_list_gives(self):
        self.assertEqual(engine.running_ids([], {"codex_threads": [thread(), gone(T2)]}), {T1})
        for fleet in (None, {}, {"codex_threads": None}):
            self.assertEqual(engine.running_ids([{"sessionId": CLAUDE}], fleet), {CLAUDE})


if __name__ == "__main__":
    unittest.main()
