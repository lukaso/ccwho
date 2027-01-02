"""`ccwho setup` and Rex's own resume: after a restart Rex starts Claude Code with
plain `claude`, without the account token it had. Setup turns that off in Rex's
config file, for Claude Code and Codex alone. No test here runs Rex or reads its real
file: FakeRex answers as `rex config check --json` did (Rex 1.0.1, 2027-01-02)."""
import contextlib
import glob
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import ccwho as runner
import ccwho_setup as setup
import testkit                              # noqa: F401 - no test reads your history

HAD = []


def setUpModule():
    HAD.append(testkit.pin_ccwho_dir(runner))


def tearDownModule():
    HAD.pop()()


LINE = 'rex.set("resume.trust.claude", false)'
CODEX = 'rex.set("resume.trust.codex", false)'
SHIPPED = ("claude", "codex", "copilot", "crush", "gemini", "opencode", "pi", "vibe")


def check_says(text, path):
    """What `rex config check` says of a file: by its lines, as the real one did."""
    rules = {n: {"name": n, "built_in": True, "rule": {"command": [n, "x", {"match": "uuid"}]}} for n in SHIPPED}
    lines, errors = (text or "").splitlines(), []
    for n, line in enumerate(lines, 1):
        if line.startswith("return") and any(x.strip() for x in lines[n:]):
            errors.append({"severity": "error", "source": f"init.lua:{n + 1}", "message": "syntax error"})
        if line.startswith("error("):
            errors.append({"severity": "error", "source": f"init.lua:{n}", "message": "boom"})
        got = re.match(r'require\("(\w+)"\)', line)
        if got and not os.path.exists(os.path.join(os.path.dirname(path), got.group(1) + ".lua")):
            errors.append({"severity": "error", "source": f"init.lua:{n}", "message": "module not found"})
    if not errors:
        for line in lines:
            off = re.match(r'rex\.set\("resume\.trust\.(\w+)", false\)', line)
            if off:
                rules.pop(off.group(1), None)
            own = re.match(r'rex\.set\("resume\.trust\.(\w+)", \{ command = \{ "(\w+)"', line)
            if own:
                rules[own.group(1)] = {"name": own.group(1), "built_in": False, "rule": {"command": [own.group(2)]}}
            part = re.match(r'rex\.set\("(resume\.trust\.(\w+)\.\w+)"', line)
            if part and part.group(2) in rules:
                rules[part.group(2)]["changes"] = [{"key": part.group(1), "source": f"init.lua:{lines.index(line) + 1}"}]
            if line == 'rex.set("resume.defaults", false)':
                rules = {n: r for n, r in rules.items() if not r["built_in"]}
    return {"path": path, "exists": text is not None, "settings_incomplete": bool(errors),
            "resume_rules": list(rules.values()), "diagnostics": errors}


class TestWhatTheConfigSays(unittest.TestCase):
    def state(self, text):
        return setup.rex_resume_state(check_says(text, "/c/rex/init.lua"))

    def test_the_states(self):
        for text, want in ((None, "on"), ("", "on"), (LINE, "off"), ('rex.set("resume.defaults", false)', "off"),
                           ('rex.set("resume.trust.codex", false)', "on"), ("error('x')", "broken"),
                           ('rex.set("resume.trust.mine", { command = { "claude" } })\n' + LINE, "own"),
                           ('rex.set("resume.trust.claude.dir", "~/code")', "own"),     # your limit on it
                           ('rex.set("resume.trust.codex.dir", "~/code")', "on")):
            self.assertEqual(self.state(text), want, text)
        for first in (["claude", "cc"], "/opt/homebrew/bin/claude"):
            self.assertEqual(setup.rex_resume_state({"resume_rules": [
                {"name": "mine", "built_in": False, "rule": {"command": [first, "--resume"]}}]}), "own")
        for odd in (None, {}, {"resume_rules": 5}, {"resume_rules": [5, {"rule": 5}]}, []):
            self.assertEqual(setup.rex_resume_state(odd), "unknown", odd)

    def test_the_states_of_codex(self):
        for text, want in ((None, "on"), (LINE, "on"), (CODEX, "off"), ('rex.set("resume.trust.codex.dir", "~/code")', "own")):
            self.assertEqual(setup.rex_resume_state(check_says(text, "/c/init.lua"), "codex"), want, text)

    def test_the_line_goes_last_and_changes_nothing_else(self):
        for text in (None, "", "-- mine", "-- mine\n", "x = 1", "x = 1\n"):
            new = setup.add_rex_resume(text)
            self.assertTrue(new.startswith((text or "").rstrip("\n")))
            self.assertEqual(new.splitlines()[-2:], [LINE, CODEX])
            self.assertTrue(new.endswith("\n"))
            said = check_says(new, "/x/init.lua")
            self.assertEqual({r["name"] for r in said["resume_rules"]}, set(SHIPPED) - {"claude", "codex"})  # all others stay
            code = [x for x in new.splitlines() if x and not x.startswith("--")]
            self.assertEqual(code, ["x = 1"] * ("x" in (text or "")) + [LINE, CODEX])
            self.assertNotIn(LINE, setup.add_rex_resume(text, ["codex"]))


class RexHere(unittest.TestCase):
    """A home with Rex in use in it, and a session on an account's token."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.path = os.path.join(self.d, "config", "rex", "init.lua")
        self.cli = os.path.join(self.d, "rex")
        open(self.cli, "w").close()
        self.book = os.path.join(self.d, "rex-tabs.json")
        open(self.book, "w").close()
        terms = self.terms = runner.engine.terms         # the live one: another test file may have made it new
        self.loses, self.scans, self.reloads, self.asked = (1, 0), [], [], []
        self.live, self.reload_says, self.obeys = None, "", True
        for obj, name, fake in (
                (terms, "REX_CLI", self.cli), (terms, "tabs_path", lambda: self.book),
                (runner, "ccwho_dir", lambda: os.path.join(self.d, "ccwho")),
                (runner.engine, "plain_loses_account", lambda: self.loses),
                (runner, "scan", lambda *a, **k: self.scans.append(k) or ([], {})),
                (terms.REX, "config_says", self.says),
                (terms.REX, "reload_config", lambda *a: self.reloads.append(self.text()) or self.reload_says),
                (terms.REX, "resumes_claude", lambda *a: self.live and not (self.obeys and self.reloads))):
            p = mock.patch.object(obj, name, fake, create=True)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TERM_PROGRAM", None)
        os.environ.pop("CODEX_HOME", None)

    def says(self, path=None, deadline=5.0):
        path = path or self.path
        return check_says(runner._text_or_none(path), path)

    def text(self):
        return runner._text_or_none(self.path)

    def put(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as fh:
            fh.write(text)

    def setup(self, reply="y", yes=False):
        out, self.changed = io.StringIO(), []

        def ask(prompt):
            self.asked.append(prompt)
            return reply
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.rc = runner.rex_setup(yes=yes, ask=ask, changed=self.changed)
        return out.getvalue()

    def beside(self):
        return sorted(os.listdir(os.path.dirname(self.path)))


class TestSetupTurnsItOff(RexHere):
    def test_no_config_file_yet(self):
        out = self.setup()
        self.assertEqual(self.text().splitlines()[-2:], [LINE, CODEX])
        self.assertIn("+" + LINE, out)                          # shown first
        self.assertEqual(self.reloads, [self.text()])           # read again after the write
        self.assertEqual(self.changed, [self.path])
        self.assertEqual(self.beside(), ["init.lua"])           # the trial file is gone
        self.assertEqual(self.rc, 0)

    def test_it_is_added_to_a_file_and_the_old_one_is_kept(self):
        self.put("-- mine\n")
        self.setup()
        self.assertTrue(self.text().startswith("-- mine\n"))
        kept, = glob.glob(self.path + ".bak-ccwho-*")
        with open(kept) as fh:
            self.assertEqual(fh.read(), "-- mine\n")

    def test_a_second_run_changes_nothing(self):
        self.setup()
        was = self.text()
        self.asked.clear()
        self.assertIn("ok   Rex resume", self.setup())
        self.assertEqual((self.text(), self.asked, self.changed), (was, [], []))

    def test_a_linked_file_is_written_through_its_link(self):
        real = os.path.join(self.d, "dotfiles", "init.lua")
        os.makedirs(os.path.dirname(real))
        os.makedirs(os.path.dirname(self.path))
        with open(real, "w") as fh:
            fh.write('require("keys")\n')                       # beside the link, not the file
        with open(os.path.join(os.path.dirname(self.path), "keys.lua"), "w") as fh:
            fh.write("")
        os.symlink(real, self.path)
        self.setup()
        self.assertTrue(os.path.islink(self.path))
        with open(real) as fh:
            self.assertIn(LINE, fh.read())

    def test_a_file_the_line_would_break_is_not_written(self):
        self.put("local x = 1\nreturn x\n")
        out = self.setup()
        self.assertEqual(self.text(), "local x = 1\nreturn x\n")
        self.assertIn(LINE, out.rsplit("not written", 1)[1])    # what to add by hand
        self.assertEqual((self.reloads, self.changed, self.beside()), ([], [], ["init.lua"]))
        self.assertEqual(self.rc, 1)

    def test_files_it_leaves_alone(self):
        for text, word in (("error('x')\n", "error"),
                           ('rex.set("resume.trust.mine", { command = { "claude" } })\n', "your own rule")):
            self.put(text)
            out = self.setup(yes=True)
            self.assertIn(word, out)
            self.assertEqual((self.text(), self.asked, self.reloads), (text, [], []))
            self.assertIn(LINE, out)                            # by hand: the line it is about

    def test_rex_cannot_say(self):
        with mock.patch.object(self.terms.REX, "config_says", lambda *a, **k: None):
            self.assertIn("note Rex resume", self.setup(yes=True))
        self.assertIsNone(self.text())

    def test_changed_while_it_asked(self):
        self.put("-- a\n")

        def ask(_):
            self.put("-- b\n")
            return "y"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.rex_setup(ask=ask), 1)
        self.assertEqual((self.text(), self.reloads), ("-- b\n", []))

    def test_a_no_is_kept(self):
        self.setup(reply="n")
        self.assertIsNone(self.text())
        self.assertIn("your choice", self.setup(yes=True))      # --yes does not overrule it
        self.assertIsNone(self.text())
        self.setup(reply="y")                                   # asked again in a terminal
        self.assertIn(LINE, self.text())
        self.put("")                                            # turned on again by hand: no old no
        self.assertNotIn("your choice", self.setup(yes=True))

    def test_no_terminal_is_no_answer(self):
        self.assertIn("not asked", self.setup(reply=None))
        self.assertIsNone(self.text())
        self.assertNotIn("your choice", self.setup(yes=True))

    def test_rex_not_running_reads_it_when_it_starts(self):
        self.reload_says = "down"
        out = self.setup()
        self.assertIn(LINE, self.text())
        self.assertIn("when it starts", out)
        self.assertEqual(self.rc, 0)

    def test_a_server_that_reads_another_file(self):
        self.live, self.obeys = True, False
        out = self.setup()
        self.assertEqual(self.rc, 1)
        self.assertIn("another", out)
        self.assertIn(self.path, out.rsplit("another", 1)[0])
        self.assertNotIn("ccwho restore --open, or", out)
        self.assertIn("note Rex resume", self.setup())          # nor is it "off" the next time

    def test_what_cannot_be_written_ends_nothing(self):
        def no(*a, **k):
            raise PermissionError(13, "no")
        for name, reply in (("write_atomic", "n"), ("write_atomic", "y")):
            with mock.patch.object(runner, name, no):
                self.setup(reply=reply)
            self.assertIsNone(self.text())
        with mock.patch.object(runner.tempfile, "mkstemp", no):
            out = self.setup()
        self.assertEqual(self.rc, 1)
        self.assertNotIn("could not use it", out)               # the folder, not the line
        with mock.patch.object(runner.os, "close", no):         # the disk is full, say
            self.assertNotIn("could not use it", self.setup())
        self.assertEqual(self.beside(), [])

    def test_windows_line_ends_stay(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "wb") as fh:
            fh.write(b"-- a\r\nx = 1\r\n")
        self.setup()
        self.assertEqual(self.rc, 0)
        kept, = glob.glob(self.path + ".bak-ccwho-*")
        for p in (kept, self.path):
            with open(p, "rb") as fh:
                self.assertTrue(fh.read().startswith(b"-- a\r\nx = 1\r\n"), p)

    def test_a_reload_that_fails_is_said(self):
        self.reload_says = "Rex could not do it (exit 1)"
        self.assertIn("rex config reload", self.setup())
        self.assertEqual(self.rc, 1)


class TestCodexToo(RexHere):
    def test_a_rule_of_yours_for_codex_stays(self):
        yours = 'rex.set("resume.trust.codex.dir", "~/code")\n'
        for text in (yours, CODEX + "\n"):
            self.put(text)
            self.setup(yes=True)
            self.assertIn(LINE, self.text())
            self.assertEqual(self.text().count("trust.codex"), 1)

    def test_a_line_of_your_own_is_asked_about(self):
        self.put(LINE + "\n")
        out = self.setup(yes=True)
        self.assertEqual(self.text(), LINE + "\n")
        self.assertIn("Codex", out)
        self.setup(reply="n")
        self.assertIn("Codex", self.asked[-1])
        self.assertNotIn("Claude", self.asked[-1])
        self.assertEqual(self.text(), LINE + "\n")
        self.setup(reply="y")
        self.assertIn(CODEX, self.text())

    def test_a_line_taken_out_stays_out(self):
        self.setup(yes=True)
        self.put(self.text().replace(CODEX + "\n", ""))         # taken out, as the README says
        self.setup(yes=True)
        self.assertNotIn(CODEX, self.text())

    def test_rex_must_take_both_lines(self):
        def half(path=None, deadline=5.0):                      # Rex takes the one for Claude Code
            said = self.says(path)
            if path:
                said["resume_rules"].append({"name": "codex", "built_in": True, "rule": {"command": ["codex"]}})
            return said
        with mock.patch.object(self.terms.REX, "config_says", half):
            self.assertIn("not written", self.setup(yes=True))
        self.assertIsNone(self.text())

    def test_a_codex_home_of_your_own_leaves_codex_to_rex(self):
        os.environ["CODEX_HOME"] = "/u/codex"                   # the autosave job has none: it reads ~/.codex
        self.setup(yes=True)
        self.assertIn(LINE, self.text())
        self.assertNotIn(CODEX, self.text())
        self.assertNotIn("Codex threads", self.setup())

    def test_no_nag_for_codex_alone(self):
        self.put(LINE + "\n")
        self.assertEqual(runner.rex_resumes(), "off")


class TestWhoIsAsked(RexHere):
    def test_no_rex(self):
        os.unlink(self.cli)
        self.assertEqual(self.setup(yes=True), "")

    def test_rex_is_there_and_not_used(self):
        os.unlink(self.book)
        self.assertIn("not used", self.setup(yes=True))
        self.assertIsNone(self.text())
        os.environ["TERM_PROGRAM"] = "rex"                      # setup runs in a pane of it
        self.setup(yes=True)
        self.assertIn(LINE, self.text())

    def test_no_token_is_left_to_rex(self):
        self.loses = (0, 0)
        self.assertIn("plain claude reaches", self.setup(yes=True))
        self.assertIsNone(self.text())
        self.assertEqual(self.scans, [{"cache": {}, "session_apps": False, "samples": 0}])

    def test_a_new_machine_looks_at_what_runs_now(self):
        self.loses = (0, 0)
        with mock.patch.object(runner, "scan", lambda *a, **k: setattr(self, "loses", (1, 0)) or ([], {})):
            self.setup(yes=True)
        self.assertIn(LINE, self.text())

    def test_it_cannot_tell(self):
        self.loses = (0, 2)
        out = self.setup(yes=True)                              # not on a guess
        self.assertIn("note Rex resume", out)
        self.assertNotIn("reaches", out)
        self.assertIsNone(self.text())
        out = self.setup(reply="y")                             # asked, and told what it will not start
        self.assertIn("2 session", self.asked[-1])
        self.assertIn(LINE, self.text())

    def test_some_it_cannot_start(self):
        self.loses = (3, 1)
        self.setup(reply="n")
        self.assertIn("1 session", self.asked[-1])
        self.loses = (3, 0)
        self.setup(reply="n")
        self.assertNotIn("does not know", self.asked[-1])

    def test_a_config_that_has_the_line_is_off_whoever_you_are(self):
        self.put(LINE + "\n")
        self.loses = (0, 0)
        self.assertIn("ok   Rex resume           off", self.setup(yes=True))

    def test_sessions_in_rex_that_no_list_has_seen(self):
        os.unlink(self.book)                                    # first run, in another app
        self.live = True
        self.setup(yes=True)
        self.assertIn(LINE, self.text())

    def test_a_scan_that_fails_is_no_end(self):
        self.loses = (0, 0)
        with mock.patch.object(runner, "scan", side_effect=OSError):
            self.assertIn("plain claude reaches", self.setup(yes=True))


class TestDoctorAndTheList(RexHere):
    def row(self, ask_rex=True):
        facts = runner.starts_facts(ask_rex=ask_rex)
        return next((c for c in setup.doctor_checks({"starts": facts}) if c["name"] == "Rex resume"), None)

    def test_the_rows(self):
        for ask in (True, False):                               # doctor, and the list's line
            got = self.row(ask)
            self.assertFalse(got["ok"])
            self.assertIn("ccwho setup", got["fix"])
        self.put(LINE + "\n")
        self.assertTrue(self.row()["ok"])
        self.live, self.obeys = True, False                     # the file says off, the server not yet
        self.assertIn("rex config reload", self.row()["fix"])

    def test_a_no_is_no_fault(self):
        self.setup(reply="n")
        self.assertTrue(self.row()["ok"])

    def test_who_has_no_row(self):
        self.loses = (0, 2)                                     # no line in the list on a guess
        self.assertIsNone(self.row(False))
        self.loses = (0, 0)
        with mock.patch.object(self.terms.REX, "resumes_claude", side_effect=AssertionError("asked for nothing")):
            self.assertIsNone(runner.starts_facts(ask_rex=True)["rex_resumes"])
        self.assertIsNone(self.row())
        self.loses = (1, 0)
        os.unlink(self.book)
        self.assertIsNone(self.row())
        self.live = True                                        # a session runs in it now
        self.assertFalse(self.row()["ok"])
        os.unlink(self.cli)
        self.assertIsNone(self.row())

    def test_a_config_it_cannot_read_leaves_what_the_server_says(self):
        self.put("error('x')\n")
        for live in (True, False, None):
            self.live = live
            got = self.row()
            self.assertEqual(None if got is None else not got["ok"], live)

    def test_the_list_says_it(self):
        self.assertNotIn("Rex resume", runner.LIST_LEAVES_OUT)
        with mock.patch.object(setup, "gather", lambda **k: {}), \
                mock.patch.object(setup, "doctor_checks", lambda f: setup.starts_checks(f["starts"])):
            self.assertIn("Rex resume", runner.doctor_banner_cached({}))


class TestItAsksRexItself(unittest.TestCase):
    """The two calls: what they run, and what each answer comes to."""

    def test_no_test_has_the_rex_you_work_in(self):
        self.assertEqual(runner.engine.terms.REX_CLI, "/nowhere/rex")
        self.assertEqual(testkit.fresh_terms(runner.engine).REX_CLI, "/nowhere/rex")

    def ask(self, rc=0, out="{}", err="", raises=None, env=None):
        ran = []

        def run(argv, **k):
            ran.append((argv, k))
            if raises:
                raise raises
            return mock.Mock(returncode=rc, stdout=out, stderr=err)
        return ran, mock.patch.object(runner.engine.terms.subprocess, "run", run)

    def test_the_check(self):
        said = json.dumps(check_says("", "/c/init.lua"))
        ran, fake = self.ask(out=said)
        with fake, mock.patch.dict(os.environ, {"REX_BLOCK": "b", "REX_CONFIG": "/c/init.lua"}):
            self.assertEqual(runner.engine.terms.REX.config_says()["path"], "/c/init.lua")
            runner.engine.terms.REX.config_says("/t/trial.lua")
        self.assertEqual(ran[0][0][1:], ["--autostart=false", "config", "check", "--json"])
        self.assertIn("/t/trial.lua", ran[1][0])
        self.assertNotIn("REX_BLOCK", ran[0][1]["env"])
        self.assertEqual(ran[0][1]["env"]["REX_CONFIG"], "/c/init.lua")      # the file it reads
        _, fake = self.ask(rc=1, out=said)                      # exit 1: an error in the file, still told
        with fake:
            self.assertIsNotNone(runner.engine.terms.REX.config_says())

    def test_no_answer(self):
        for bad in ({"out": ""}, {"out": "[]"}, {"out": "{}"}, {"raises": FileNotFoundError()}, {"raises": PermissionError()}):
            with self.ask(**bad)[1]:
                self.assertIsNone(runner.engine.terms.REX.config_says(), bad)

    def test_the_reload(self):
        ran, fake = self.ask()
        with fake:
            self.assertEqual(runner.engine.terms.REX.reload_config(), "")
        self.assertIn("server.config_reload", ran[0][0])
        with self.ask(rc=4)[1]:
            self.assertEqual(runner.engine.terms.REX.reload_config(), "down")
        with self.ask(rc=1)[1]:
            self.assertIn("exit 1", runner.engine.terms.REX.reload_config())
        bad = json.dumps({"generation": 4, "diagnostics": [{"severity": "error", "message": "x"}]})
        with self.ask(out=bad)[1]:                              # exit 0 all the same
            self.assertIn("error", runner.engine.terms.REX.reload_config())
        with self.ask(out=bad.replace('"error"', '"warning"', 1))[1]:
            self.assertEqual(runner.engine.terms.REX.reload_config(), "")


if __name__ == "__main__":
    unittest.main()
