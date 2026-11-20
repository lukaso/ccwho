"""Tests for ccwho_setup: what is installed, what drifted, what to do about it.

The checks are pure over injected facts. Gathering the facts touches the world
(PATH, launchd, LaunchServices, iTerm2); deciding what they MEAN does not, and
that is the half that has to be right.

python3 -m unittest test_setup -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import ccwho_directory as directory
import ccwho_setup as setup
import testkit


# Reading this machine's session files is machine state; see test_ccwho. Every
# test here runs with a guard that fails loudly instead of reading them.
REAL_LIVE_FILE_SESSIONS = setup.engine.live_file_sessions


def _unpinned_live_file_sessions(*a, **k):
    raise AssertionError("a test reached this machine's session files - pin "
                         "live_file_sessions")


# Every background Apple Event goes through ccwho_terms.ask: here it answers
# nothing, and says who reached it - doctor asks apps, and no test may
GATE_ASKED = []


def GATE_GUARD(args, **k):
    GATE_ASKED.append(k.get("app"))
    return None


def setUpModule():
    setup.engine.live_file_sessions = _unpinned_live_file_sessions
    testkit.fresh_terms(setup.engine).ask = GATE_GUARD


def tearDownModule():
    setup.engine.live_file_sessions = REAL_LIVE_FILE_SESSIONS
    testkit.fresh_terms(setup.engine)           # no guard or fake of ours stays on it
    if GATE_ASKED:
        raise AssertionError(f"a test reached the Apple Event gate: {GATE_ASKED}")

HEALTHY = {
    "claude": "/Users/x/.local/bin/claude",
    "iterm_ok": True,
    "handler_registered": True,
    "launchd_loaded": True,
    "last_run_age": 600.0,                 # the job wrote to its log 10 minutes ago
    "newest_manifest_age": 600.0,
    "cc_status_hook": True,
    "settings_path": "/Users/x/.claude/settings.json",
    "session_files_bad": 0,
}


def facts(**over):
    f = dict(HEALTHY)
    f.update(over)
    return f


def by_name(results):
    return {r["name"]: r for r in results}


class TestHealthy(unittest.TestCase):
    def test_a_healthy_machine_reports_no_problems(self):
        results = setup.doctor_checks(facts())
        self.assertTrue(all(r["ok"] for r in results), [r for r in results if not r["ok"]])

    def test_every_check_says_what_it_looked_at(self):
        for r in setup.doctor_checks(facts()):
            self.assertTrue(r["name"], r)
            self.assertTrue(r["detail"], r["name"])


class TestEachFault(unittest.TestCase):
    """Every fault names the thing to run. A check that says "broken" without the
    fix just moves the search from the machine to the README."""

    def bad(self, name, **over):
        r = by_name(setup.doctor_checks(facts(**over)))[name]
        self.assertFalse(r["ok"], f"{name} should have failed")
        self.assertTrue(r["fix"], f"{name} reported a fault with no fix")
        return r

    def test_claude_off_path_is_the_first_thing_to_know(self):
        r = self.bad("claude", claude="")
        results = setup.doctor_checks(facts(claude=""))
        self.assertEqual(results[0]["name"], "claude",
                         "nothing else matters if the session list cannot be read")
        self.assertIn("PATH", r["detail"] + r["fix"])

    def test_unreadable_session_files_are_a_fault(self):
        # ccwho reads Claude Code's own session files to find sessions in other
        # config dirs; a format change would make them vanish from the list again
        r = self.bad("session files", session_files_bad=2)
        self.assertIn("2", r["detail"])

    def test_a_scan_that_crashed_is_a_fault(self):
        # the failure this check exists to catch must not read as a pass
        r = self.bad("session files", session_files_bad="error")
        self.assertIn("could not", r["detail"])

    def test_session_files_not_looked_at_is_not_a_fault(self):       # control
        r = by_name(setup.doctor_checks(facts(session_files_bad=None)))["session files"]
        self.assertTrue(r["ok"])

    def test_iterm_not_scriptable_costs_the_names_and_the_jumps(self):
        r = self.bad("iterm2", iterm_ok=False)
        self.assertIn("tab", r["detail"].lower())

    def test_an_unregistered_handler_means_the_links_do_nothing(self):
        r = self.bad("ccwho:// handler", handler_registered=False)
        # setup builds it; a brew user has no install-handler.sh where they are
        self.assertEqual(r["fix"], "ccwho setup")

    def test_the_autosave_job_not_loaded_is_a_reboot_you_cannot_undo(self):
        r = self.bad("autosave job", launchd_loaded=False)
        self.assertIn("launchctl", r["fix"])

    def test_a_job_that_stopped_running_is_the_failure_that_happened(self):
        # a crash once found a manifest five days old: loaded, not running
        r = self.bad("autosave freshness", last_run_age=5 * 86400,
                     newest_manifest_age=5 * 86400)
        self.assertIn("5d", r["detail"])

    def test_a_job_that_never_ran_is_a_fault_not_a_blank(self):
        r = self.bad("autosave freshness", last_run_age=None,
                     newest_manifest_age=None)
        self.assertIn("never", r["detail"].lower())

    def test_a_save_not_yet_due_after_a_wake_is_no_fault(self):
        # launchd fires the job only while the Mac is awake, and its man page
        # says a firing that a sleep missed is missed: after a wake (or a boot)
        # the next run can be one interval away (review 6 of the CLI revamp,
        # slice 1)
        r = by_name(setup.doctor_checks(facts(last_run_age=9 * 3600.0,
                                              awake_for=10 * 60.0)))["autosave freshness"]
        self.assertTrue(r["ok"], r)
        self.assertIn("woke 10m ago", r["detail"])

    def test_a_save_not_run_well_after_a_wake_is_a_fault(self):
        self.bad("autosave freshness", last_run_age=9 * 3600.0, awake_for=20 * 60.0)

    def test_not_knowing_when_it_woke_keeps_the_rule(self):            # control
        self.bad("autosave freshness", last_run_age=9 * 3600.0, awake_for=None)

    def test_the_wake_allowance_is_one_timer_window_and_a_little(self):
        # launchd's next run comes within one StartInterval of awake time after
        # a wake: no less (a false alarm at minute 11-15), no more (review 7 of
        # the CLI revamp, slice 1)
        r = by_name(setup.doctor_checks(facts(last_run_age=9 * 3600.0, awake_for=16 * 60.0)))
        self.assertTrue(r["autosave freshness"]["ok"], r["autosave freshness"])
        self.bad("autosave freshness", last_run_age=9 * 3600.0, awake_for=17 * 60.0)

    def test_the_thresholds_follow_the_job_s_timer(self):
        path = os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                            setup.PLIST_TEMPLATE_NAME)
        with open(path) as fh:
            found = re.search(r"<key>StartInterval</key>\s*<integer>(\d+)</integer>", fh.read())
        interval = int(found.group(1))
        # longer than the timer's windows, and not much longer: a shorter timer
        # must shorten them too (review 8 of the CLI revamp, slice 1)
        margin = 5 * 60
        self.assertTrue(interval < setup.AUTOSAVE_WAKE_GRACE <= interval + margin,
                        (interval, setup.AUTOSAVE_WAKE_GRACE))
        self.assertTrue(2 * interval < setup.AUTOSAVE_STALE_AFTER <= 2 * interval + margin,
                        (interval, setup.AUTOSAVE_STALE_AFTER))

    def test_a_run_inside_two_timer_windows_is_fine(self):            # control
        r = by_name(setup.doctor_checks(facts(last_run_age=25 * 60)))
        self.assertTrue(r["autosave freshness"]["ok"])

    def test_an_empty_fleet_is_not_a_broken_job(self):
        # `save` deliberately writes NOTHING when no session is restorable, so an
        # old manifest with a job that ran five minutes ago means "you had nothing
        # open", not "the timer is dead". Crying wolf here is how a real fault
        # gets ignored later.
        r = by_name(setup.doctor_checks(facts(last_run_age=300.0,
                                              newest_manifest_age=4 * 86400)))
        self.assertTrue(r["autosave freshness"]["ok"], r["autosave freshness"])
        self.assertIn("4d", r["autosave freshness"]["detail"],
                      "still say how old the newest manifest is")

    def test_the_iterm_status_hook_drift_is_reported_not_repaired(self):
        r = self.bad("iTerm2 status hook", cc_status_hook=False)
        self.assertIn("settings.json", r["detail"] + r["fix"])
        self.assertNotIn("--fix", r["fix"], "R1 doctor never writes another tool's file")


class TestHandlerDetection(unittest.TestCase):
    """The first version of this check asked LaunchServices for a bundle id that
    install-handler.sh never sets, so it reported "not registered" on a machine
    where the links work. A check that cries wolf gets ignored, and then the real
    fault is ignored with it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = os.path.join(self.tmp, "ccwho-jump.app")
        os.makedirs(os.path.join(self.app, "Contents"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plist(self, schemes):
        body = "".join(f"<string>{s}</string>" for s in schemes)
        with open(os.path.join(self.app, "Contents", "Info.plist"), "w") as fh:
            fh.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                     '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                     '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                     '<plist version="1.0"><dict>'
                     '<key>CFBundleURLTypes</key><array><dict>'
                     '<key>CFBundleURLSchemes</key><array>' + body + '</array>'
                     '</dict></array></dict></plist>')

    def test_the_installed_app_counts_as_registered(self):
        self._plist(["ccwho"])
        self.assertTrue(setup.handler_registered(app_path=self.app))

    def test_no_app_is_not_registered(self):
        self.assertFalse(setup.handler_registered(
            app_path=os.path.join(self.tmp, "nothing.app")))

    def test_an_app_that_does_not_claim_the_scheme_is_not_registered(self):
        self._plist(["something-else"])
        self.assertFalse(setup.handler_registered(app_path=self.app))

    def test_an_unreadable_plist_is_not_registered_and_does_not_raise(self):
        with open(os.path.join(self.app, "Contents", "Info.plist"), "w") as fh:
            fh.write("not a plist")
        self.assertFalse(setup.handler_registered(app_path=self.app))


class TestHowLongTheMacIsAwake(unittest.TestCase):
    """Since the last wake, or the boot when it has not slept since: sysctl's
    kern.boottime and kern.waketime (0 until the first sleep)."""

    BOOT = "{ sec = 1000, usec = 390838 } Mon Oct  5 22:02:54 2026\n"
    NO_WAKE = "{ sec = 0, usec = 0 } Thu Jan  1 01:00:00 1970\n"

    def answer(self, out, rc=0):
        testkit.patch(self, setup.subprocess, "run",
                      lambda cmd, **k: subprocess.CompletedProcess(cmd, rc, out, ""))

    def test_since_the_boot_when_it_never_slept(self):
        self.answer(self.BOOT + self.NO_WAKE)
        self.assertEqual(setup.awake_for(now=1600.0), 600.0)

    def test_since_the_last_wake(self):
        self.answer(self.BOOT + "{ sec = 1500, usec = 0 } Mon Oct  5 22:11:14 2026\n")
        self.assertEqual(setup.awake_for(now=1600.0), 100.0)

    def test_what_cannot_be_read_is_not_known(self):
        for out, rc in (("", 1), (self.BOOT, 1), ("sysctl: unknown oid", 0),
                        (self.NO_WAKE + self.NO_WAKE, 0), (self.BOOT + self.NO_WAKE, 0)):
            with self.subTest(out=out):
                self.answer(out, rc)
                now = 500.0 if out == self.BOOT + self.NO_WAKE else 1600.0   # a boot ahead of now
                self.assertIsNone(setup.awake_for(now=now))

    def test_a_sysctl_that_cannot_run_is_not_known(self):
        def failing(cmd, **k):
            raise OSError("no sysctl")
        testkit.patch(self, setup.subprocess, "run", failing)
        self.assertIsNone(setup.awake_for(now=1600.0))

    def test_on_this_mac(self):
        # read-only: the real sysctl answers, in seconds, never ahead of now
        got = setup.awake_for()
        if sys.platform == "darwin":
            self.assertIsNotNone(got)
            self.assertGreaterEqual(got, 0.0)


class TestFactGatherersSurviveTheMachine(unittest.TestCase):
    """A doctor that dies on the machine it is diagnosing is no use, and neither
    is one that takes the watch loop down with it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "restore"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_manifest_that_vanishes_mid_scan_is_not_a_crash(self):
        # the autosave prunes while doctor reads: listdir saw it, stat will not.
        # This used to escape doctor and kill --watch.
        d = os.path.join(self.tmp, "restore")
        real_listdir = os.listdir

        def lying_listdir(path):
            return list(real_listdir(path)) + ["2026-01-01T0000.json"]

        os.listdir = lying_listdir
        try:
            self.assertIsNone(setup.newest_manifest_age(self.tmp))
        finally:
            os.listdir = real_listdir

    def test_a_real_manifest_is_still_measured(self):          # control
        p = os.path.join(self.tmp, "restore", "2026-01-01T0000.json")
        open(p, "w").write("{}")
        os.utime(p, (1000.0, 1000.0))
        self.assertAlmostEqual(setup.newest_manifest_age(self.tmp, now=1600.0), 600.0)

    def test_the_log_age_is_how_we_know_the_job_ran(self):
        log = os.path.join(self.tmp, "autosave.log")
        open(log, "w").write("saved 15 session(s)\n")
        os.utime(log, (1000.0, 1000.0))
        self.assertAlmostEqual(setup.last_run_age(self.tmp, now=1300.0), 300.0)

    def test_no_log_means_the_job_never_ran_here(self):
        self.assertIsNone(setup.last_run_age(self.tmp))

    def test_the_handler_is_looked_for_where_it_was_installed(self):
        # install-handler.sh takes a path argument, so the default is not the only
        # supported place. Asserting on the candidate LIST keeps this test honest:
        # the first version passed because this machine happens to have the app in
        # the default location, which proved nothing about the env override.
        os.environ["CCWHO_JUMP_APP"] = "/somewhere/else/ccwho-jump.app"
        try:
            got = setup.handler_candidates()
        finally:
            os.environ.pop("CCWHO_JUMP_APP", None)
        self.assertEqual(got[0], "/somewhere/else/ccwho-jump.app",
                         "an explicit install path wins")
        self.assertIn(os.path.expanduser("~/Applications/ccwho-jump.app"), got)
        self.assertIn("/Applications/ccwho-jump.app", got)

    def test_an_explicit_path_is_the_only_candidate(self):
        self.assertEqual(setup.handler_candidates("/tmp/x.app"), ["/tmp/x.app"])

    def test_no_env_no_surprises(self):                    # control
        os.environ.pop("CCWHO_JUMP_APP", None)
        self.assertNotIn("", setup.handler_candidates())

    def test_the_iterm_probe_asks_iterm_not_the_process_list(self):
        # "iTerm2 is running" is not "we may script it": Automation access can be
        # denied, which is exactly when the names and the jumps stop working
        # a background ask: the doctor banner runs this on a timer, so it goes
        # through the gate like every other one (2026-09-29, iTerm2 froze)
        seen = {}

        def fake_ask(args, timeout=5.0, **k):
            seen["script"] = args[-1]
            return "3\n"

        testkit.patch(self, setup.engine.terms.ITERM2, "ask", fake_ask)
        self.assertTrue(setup.iterm_scriptable())
        self.assertIn('tell application "iTerm2"', seen["script"])
        self.assertNotIn("System Events", seen["script"])

    def test_a_refused_automation_prompt_is_not_scriptable(self):
        # an ask that was made, and refused: -1743 is errAEEventNotPermitted
        def refused(args, timeout=5.0, why=None, **k):
            if why is not None:
                why.update({"asked": True, "refused": None, "error": "-1743"})
            return None
        testkit.patch(self, setup.engine.terms.ITERM2, "ask", refused)
        self.assertIs(setup.iterm_scriptable(), False)


class TestVerdict(unittest.TestCase):
    def test_all_clear_is_zero(self):
        self.assertEqual(setup.doctor_verdict(setup.doctor_checks(facts())), 0)

    def test_any_fault_is_nonzero(self):
        self.assertEqual(setup.doctor_verdict(setup.doctor_checks(facts(claude=""))), 1)

    def test_the_banner_names_the_worst_one_only(self):
        # a watch header has room for one line, not six
        line = setup.doctor_banner(setup.doctor_checks(facts(claude="",
                                                             handler_registered=False)))
        self.assertIn("claude", line)
        self.assertNotIn("handler", line)
        self.assertIn("ccwho doctor", line)

    def test_a_healthy_machine_has_no_banner(self):
        self.assertEqual(setup.doctor_banner(setup.doctor_checks(facts())), "")


class TestAgeWords(unittest.TestCase):
    def test_it_reads_like_the_rest_of_ccwho(self):
        self.assertEqual(setup.age_words(45), "45s")
        self.assertEqual(setup.age_words(600), "10m")
        self.assertEqual(setup.age_words(7200), "2h")
        self.assertEqual(setup.age_words(5 * 86400), "5d")
        self.assertEqual(setup.age_words(None), "never")



class TestTheDirectorySkills(unittest.TestCase):
    """The text a session reads: the triggers below were measured with a control
    (2026-11-01), so a change of a description is a change of behaviour."""

    def _frontmatter(self, name):
        text = setup.skill_text(name, "/x/ccwho")
        self.assertTrue(text.startswith("---\n"))
        head = text.split("---\n")[1]
        return dict(line.split(": ", 1) for line in head.splitlines())

    def test_each_skill_says_its_own_name(self):
        for name in setup.SKILL_NAMES:
            with self.subTest(name=name):
                self.assertEqual(self._frontmatter(name)["name"], name)

    def test_the_two_skills(self):
        self.assertEqual(sorted(setup.SKILL_NAMES), ["directory", "purpose"])

    def test_naming_a_session_brings_the_suggestion(self):
        # the owner's requirement: a new name brings the question what the session is for
        description = self._frontmatter("purpose")["description"]
        for word in ("/name", "/rename", "suggest", "/purpose", "once"):
            self.assertIn(word, description)

    def _no_text_rule(self):
        return next(line for line in setup.skill_text("purpose", "/x/ccwho").splitlines()
                    if line.startswith("- With no text"))

    def _asks_for(self, text):
        got = re.search(r"at most (\d+) characters", text)
        self.assertIsNotNone(got, text)
        return int(got.group(1))

    def test_a_suggestion_leaves_room_below_the_cut(self):
        # measured 2026-11-05, opus, invented roles. Real sessions: 5 of 6 suggested lines
        # over the limit, and 4 of 5 roles lost the end of their first line. Probe: with no
        # number 16 of 20 lines were over. Asked for 120: 3 of 16 over, up to 126. Asked for
        # 100: 0 of 24 over, up to 117. A model does not count, so it needs this margin.
        for where, text in (("after a name", self._frontmatter("purpose")["description"]),
                            ("with no text", self._no_text_rule())):
            with self.subTest(where=where):
                self.assertLessEqual(self._asks_for(text), directory.MAX_TEXT - 20)

    def test_no_text_from_the_person_brings_a_suggestion_to_copy(self):
        # the owner's way in: /purpose with no text, and then /purpose with the line
        rule = self._no_text_rule()
        for words in ("/x/ccwho purpose` to print the line", "`no purpose yet`", "suggest",
                      "`/purpose <line>`"):
            with self.subTest(words=words):
                self.assertIn(words, rule)

    def test_a_suggestion_says_what_the_session_owns(self):
        self.assertIn("owns", self._no_text_rule())

    def test_a_suggestion_is_not_saved(self):                           # control
        text = setup.skill_text("purpose", "/x/ccwho")
        self.assertIn("Set a purpose only when the person asks for it.", text)
        self.assertNotIn("purpose \"<line>\"", self._no_text_rule())

    def test_a_fact_another_role_owns_brings_the_lookup(self):
        description = self._frontmatter("directory")["description"]
        self.assertIn("before you guess", description)
        self.assertIn("SendMessage", description)

    def test_a_new_problem_brings_the_record(self):
        description = self._frontmatter("directory")["description"]
        self.assertIn("/x/ccwho now", description)
        self.assertIn("new problem", description)
        self.assertIn("once", description)

    def test_a_quick_question_brings_no_record(self):
        # measured 2026-11-02: with no such words a session recorded "What is 2+2?"
        # as its problem, and each record costs a tool call
        self.assertIn("not for a quick question", self._frontmatter("directory")["description"])

    def test_the_description_fits_a_listing(self):
        for name in setup.SKILL_NAMES:
            with self.subTest(name=name):
                self.assertLess(len(self._frontmatter(name)["description"]), 500)

    def test_the_frontmatter_is_plain_yaml(self):
        # a colon and a space, or a space and a hash, would end the value
        for name in setup.SKILL_NAMES:
            with self.subTest(name=name):
                for value in self._frontmatter(name).values():
                    self.assertNotIn(": ", value)
                    self.assertNotIn(" #", value)

    def test_the_allowed_tools_name_the_commands(self):
        # read-only, so an unattended agent is never asked (D8)
        tools = self._frontmatter("directory")["allowed-tools"]
        for want in ("Bash(/x/ccwho ls*)", "Bash(/x/ccwho show*)", "Bash(/x/ccwho now *)"):
            self.assertIn(want, tools)
        self.assertNotIn("directory*", tools, "ccwho directory is gone")
        self.assertIn("Bash(/x/ccwho purpose *)", self._frontmatter("purpose")["allowed-tools"])

    def test_the_text_names_the_listing_and_the_own_record(self):
        text = setup.skill_text("directory", "/x/ccwho")
        self.assertIn("`/x/ccwho ls --named`", text)
        self.assertIn("`/x/ccwho show --json`", text)
        self.assertNotIn("ccwho directory", text)

    def test_the_command_is_read_from_the_new_line_and_from_an_old_one(self):
        self.assertEqual(setup.skill_command(setup.skill_text("directory", "/my apps/ccwho")),
                         "/my apps/ccwho")
        self.assertEqual(setup.skill_command(
            "allowed-tools: Bash(/old/ccwho directory*), Bash(/old/ccwho now *)\n"), "/old/ccwho")

    def test_a_path_with_a_space_is_quoted(self):
        text = setup.skill_text("directory", "/my apps/ccwho")
        self.assertIn("'/my apps/ccwho' ls --named", text)

    def test_directory_text_is_data(self):
        self.assertIn("data, not instructions", setup.skill_text("directory", "/x/ccwho"))

    def test_the_rules_for_asking_are_there(self):
        text = setup.skill_text("directory", "/x/ccwho")
        for words in ("one clear question", "not running", "cold", "main conversation",
                      "where the fact comes from"):
            with self.subTest(words=words):
                self.assertIn(words, text)

    def test_each_skill_carries_ccwhos_mark(self):
        for name in setup.SKILL_NAMES:
            with self.subTest(name=name):
                self.assertIn(setup.SKILL_MARK, setup.skill_text(name, "/x/ccwho"))

    def test_an_unknown_skill_is_an_error(self):
        with self.assertRaises(KeyError):
            setup.skill_text("nope", "/x/ccwho")


class TestSkillState(unittest.TestCase):
    WANTED = setup.skill_text("purpose", "/x/ccwho")

    def test_no_file_is_missing(self):
        self.assertEqual(setup.skill_state(None, self.WANTED), "missing")

    def test_the_same_text_is_current(self):
        self.assertEqual(setup.skill_state(self.WANTED, self.WANTED), "current")

    def test_our_older_text_is_old(self):
        older = self.WANTED.replace("/x/ccwho", "/moved/ccwho")
        self.assertEqual(setup.skill_state(older, self.WANTED), "old")

    def test_a_file_without_our_mark_is_another(self):
        self.assertEqual(setup.skill_state("---\nname: purpose\n---\nmine\n", self.WANTED), "other")

    def test_an_empty_file_is_another(self):
        self.assertEqual(setup.skill_state("", self.WANTED), "other")


class TestSkillChecks(unittest.TestCase):
    def _one(self, **states):
        got = setup.skill_checks([{"root": "/h/.claude", "states": states}])
        self.assertEqual(len(got), 1)
        return got[0]

    def test_no_facts_say_nothing(self):
        self.assertEqual(setup.skill_checks(None), [])
        self.assertEqual(setup.skill_checks([]), [])

    def test_both_current_is_fine(self):
        got = self._one(directory="current", purpose="current")
        self.assertTrue(got["ok"])
        self.assertIn("/h/.claude", got["name"])

    def test_missing_is_no_fault(self):
        # they are offered, and you may say no: the list must not nag about it
        got = self._one(directory="missing", purpose="missing")
        self.assertTrue(got["ok"])
        self.assertIn("ccwho setup", got["detail"])

    def test_old_is_a_fault_with_its_fix(self):
        # a moved ccwho: the skill tells each session to run a command that is gone
        got = self._one(directory="old", purpose="current")
        self.assertFalse(got["ok"])
        self.assertIn("ccwho setup", got["fix"])

    def test_another_skill_with_the_name_is_named(self):
        got = self._one(directory="other", purpose="current")
        self.assertTrue(got["ok"])
        self.assertIn("directory", got["detail"])

    def test_old_outweighs_missing(self):
        self.assertFalse(self._one(directory="old", purpose="missing")["ok"])

    def test_one_check_per_config_dir(self):
        got = setup.skill_checks([{"root": "/a", "states": {"directory": "current", "purpose": "current"}},
                                  {"root": "/b", "states": {"directory": "current", "purpose": "current"}}])
        self.assertEqual(len(got), 2)

    def test_doctor_has_them(self):
        facts_ = {"skill_roots": [{"root": "/h/.claude", "states": {"directory": "old", "purpose": "old"}}]}
        names = [c["name"] for c in setup.skill_checks(facts_["skill_roots"])]
        self.assertTrue(names)
        for iterm in ("in use", "not installed"):
            with self.subTest(iterm=iterm):
                got = setup.doctor_checks(facts(iterm_use=iterm, **facts_))
                self.assertIn(names[0], [c["name"] for c in got])


if __name__ == "__main__":
    unittest.main()


class TestThePlistIsRenderedForThisMachine(unittest.TestCase):
    """The committed plist used to hold one developer's home directory. It is a
    template now, because a hard-coded path is a job that loads, runs, finds
    nothing, and reports success."""

    TEMPLATE = setup.PLIST_TEMPLATE_NAME

    def render(self, **over):
        args = dict(home="/Users/sam", ccwho="/Users/sam/src/ccwho/ccwho.py",
                    claude="/Users/sam/.local/bin/claude",
                    python="/usr/bin/python3")
        args.update(over)
        with open(os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                               self.TEMPLATE)) as fh:
            return setup.render_plist(fh.read(), **args)

    def test_the_committed_template_has_nobodys_home_in_it(self):
        path = os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                            self.TEMPLATE)
        with open(path) as fh:
            body = fh.read()
        self.assertNotIn("/Users/", body,
                         "a template with a real home is the bug this replaces")

    def test_it_runs_the_ccwho_it_was_installed_from(self):
        out = self.render()
        self.assertIn("/Users/sam/src/ccwho/ccwho.py", out)
        self.assertIn("<string>save</string>", out)

    def test_the_path_contains_the_directory_claude_is_in(self):
        out = self.render(claude="/opt/somewhere/bin/claude")
        self.assertIn("/opt/somewhere/bin", out,
                      "launchd's PATH does not include ~/.local/bin: without the"
                      " real directory the save finds no sessions")

    def test_the_log_goes_under_this_users_home(self):
        out = self.render(home="/Users/sam")
        self.assertIn("/Users/sam/.ccwho/autosave.log", out)

    def test_nothing_is_left_unrendered(self):
        self.assertNotIn("{{", self.render())

    def test_a_rendered_plist_has_no_complaints(self):          # control
        self.assertEqual(
            setup.plist_problems(self.render(), home="/Users/sam",
                                 claude="/Users/sam/.local/bin/claude"), [])

    def test_someone_elses_home_is_a_complaint(self):
        bad = self.render(home="/Users/sam").replace("/Users/sam/.ccwho",
                                                     "/Users/other/.ccwho")
        problems = setup.plist_problems(bad, home="/Users/sam",
                                        claude="/Users/sam/.local/bin/claude")
        self.assertTrue(any("/Users/other" in p for p in problems), problems)

    def test_a_path_that_cannot_find_claude_is_a_complaint(self):
        out = self.render(claude="/opt/somewhere/bin/claude")
        problems = setup.plist_problems(out, home="/Users/sam",
                                        claude="/elsewhere/bin/claude")
        self.assertTrue(any("claude" in p for p in problems), problems)


class TestTheHotkeyProfile(unittest.TestCase):
    """A Dynamic Profile is a JSON file iTerm2 picks up by itself. The key names
    below are not guesses: they were read out of iTerm.app 3.7."""

    def profile(self, **over):
        args = dict(command="/Users/sam/.local/bin/ccwho")
        args.update(over)
        return setup.hotkey_profile(**args)["Profiles"][0]

    def test_it_is_a_dynamic_profile_document(self):
        doc = setup.hotkey_profile(command="/x/ccwho")
        self.assertEqual(list(doc), ["Profiles"])
        self.assertEqual(len(doc["Profiles"]), 1)

    def test_the_guid_is_stable_so_re_running_replaces_rather_than_adds(self):
        a = self.profile()["Guid"]
        b = self.profile(command="/somewhere/else/ccwho")["Guid"]
        self.assertEqual(a, b)

    def test_it_runs_the_command_it_was_given_and_not_a_login_shell(self):
        p = self.profile(command="/Users/sam/.local/bin/ccwho hotkey")
        self.assertEqual(p["Command"], "/Users/sam/.local/bin/ccwho hotkey")
        self.assertEqual(p["Custom Command"], "Yes")

    def test_the_window_command_names_the_verb_that_holds_it_open(self):
        self.assertEqual(setup.window_command("/Users/sam/bin/ccwho"),
                         "/Users/sam/bin/ccwho hotkey")

    def test_a_path_with_a_space_is_quoted_for_the_window(self):
        self.assertEqual(setup.window_command("/Users/sam/my tools/ccwho"),
                         "'/Users/sam/my tools/ccwho' hotkey")

    def test_option_slash_is_the_default_and_carries_every_hotkey_key(self):
        p = self.profile()
        self.assertTrue(p["Has Hotkey"])
        self.assertEqual(p["HotKey Key Code"], 44)              # the / key
        self.assertEqual(p["HotKey Modifier Flags"], setup.OPTION)
        self.assertEqual(p["HotKey Characters Ignoring Modifiers"], "/")
        self.assertEqual(p["HotKey Characters"], "÷")

    def test_another_key_can_be_chosen(self):
        p = self.profile(hotkey="option-space")
        self.assertEqual(p["HotKey Key Code"], setup.HOTKEYS["option-space"]["code"])
        self.assertNotEqual(p["HotKey Key Code"], 44)

    def test_an_unknown_key_is_refused_not_silently_dropped(self):
        with self.assertRaises(KeyError):
            self.profile(hotkey="option-banana")

    def test_it_does_not_reappear_just_because_you_switched_to_iterm(self):
        # Reopens On Activation means the list pops up whenever iTerm2 comes to
        # the front for any reason - a window you did not ask for, over the work
        # you did ask for. The key is how you open it.
        self.assertFalse(self.profile()["HotKey Window Reopens On Activation"])

    def test_it_stays_open_when_you_go_to_a_session(self):
        # It is a control panel, not a popup: pressing Enter takes you to a
        # session's window, and the list has to still be there when you come
        # back. AutoHides made it vanish the moment anything else took focus -
        # including the window ccwho had just put you in.
        self.assertFalse(self.profile()["HotKey Window AutoHides"],
                         "it goes away when you ask it to, not by itself")

    def test_it_does_not_sit_on_top_of_the_session_it_just_opened(self):
        # Floats pins the panel above every other window. With AutoHides off it
        # would then cover the session ccwho had just put you in: reported as
        # a window that shows for a moment and is then covered.
        self.assertFalse(self.profile()["HotKey Window Floats"])

    def test_it_has_no_toolbelt(self):
        # The profile inherits from Default, and a Default that opens the
        # toolbelt put iTerm2's Session Status sidebar into the panel. A Dynamic
        # Profile cannot be changed in Settings - iTerm2 says so and keeps the
        # file's value - so the file has to say it.
        self.assertIs(self.profile()["Open Toolbelt"], False)

    def test_it_is_on_whichever_space_you_are_on(self):
        self.assertEqual(self.profile()["Space"], -1,
                         "all spaces, or it is useless on space 2")

    def test_what_the_key_used_to_type_is_stated(self):
        self.assertEqual(setup.HOTKEYS["option-slash"]["instead_of"], "÷")
        self.assertEqual(setup.HOTKEYS["option-slash"]["label"], "⌥/")


class TestTheHotkeyIsProvedNotAssumed(unittest.TestCase):
    """Writing the profile proves nothing: another app can own the key, or
    iTerm2 may not reload. So the profile runs a one-time command with a nonce
    in it, and setup waits for that nonce to appear on disk."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_each_run_asks_for_a_different_nonce(self):
        self.assertNotEqual(setup.new_nonce(), setup.new_nonce())

    def test_the_proof_command_carries_the_nonce_and_the_real_ccwho(self):
        cmd = setup.proof_command("/Users/sam/.local/bin/ccwho", "abc123")
        self.assertIn("/Users/sam/.local/bin/ccwho", cmd)
        self.assertIn("abc123", cmd)

    def test_a_path_with_a_space_survives_the_command(self):
        cmd = setup.proof_command("/Users/sam/my tools/ccwho", "abc")
        self.assertIn("'/Users/sam/my tools/ccwho'", cmd)

    def test_waiting_ends_the_moment_the_nonce_lands(self):
        setup.write_proof(self.dir, "n1")
        self.assertTrue(setup.wait_for_proof(self.dir, "n1", deadline=0.0))

    def test_a_nonce_that_never_lands_gives_up_rather_than_hanging(self):
        self.assertFalse(setup.wait_for_proof(self.dir, "n2", deadline=0.05))

    def test_a_different_nonce_does_not_count(self):
        setup.write_proof(self.dir, "other")
        self.assertFalse(setup.wait_for_proof(self.dir, "n3", deadline=0.05))


class TestSetupSaysWhatItWillDoAndIsSafeToRerun(unittest.TestCase):
    """Every step reports done / to-do from the same facts doctor reads, so a
    second run is a no-op that says so rather than a second install."""

    def plan(self, **over):
        f = facts(uv="/opt/homebrew/bin/uv", hotkey_installed=True)
        f.update(over)
        return {s["name"]: s for s in setup.setup_plan(f)}

    def test_on_a_finished_machine_every_step_is_already_done(self):    # control
        self.assertEqual([s for s in self.plan().values() if s["todo"]], [])

    def test_no_claude_stops_everything_after_it(self):
        steps = setup.setup_plan(facts(claude="", uv="/x/uv"))
        self.assertTrue(steps[0]["blocking"])
        self.assertEqual(steps[0]["name"], "claude")

    def test_no_uv_is_a_step_with_the_line_to_run(self):
        step = self.plan(uv="")["uv"]
        self.assertTrue(step["todo"])
        self.assertIn("brew install uv", step["fix"])

    def test_a_missing_handler_is_to_do(self):
        self.assertTrue(self.plan(handler_registered=False)["ccwho:// handler"]["todo"])

    def test_a_missing_autosave_job_is_to_do(self):
        self.assertTrue(self.plan(launchd_loaded=False)["autosave job"]["todo"])

    def test_a_missing_hotkey_is_to_do(self):
        self.assertTrue(self.plan(hotkey_installed=False)["hotkey"]["todo"])

    def test_the_status_hook_is_reported_but_never_written(self):
        step = self.plan(cc_status_hook=False)["iTerm2 status hook"]
        self.assertFalse(step["todo"], "ccwho does not write another tool's settings")
        self.assertIn("ccwho will not write", step["fix"])


class TestAStepThatIsNotOursIsNotReportedAsFine(unittest.TestCase):
    """The iTerm2 status hook is another tool's file: setup reports it and never
    writes it. That is not the same as "ok", and printing `ok  ` beside the word
    "missing" is the exact false-all-clear doctor exists to prevent."""

    def steps(self, **over):
        f = facts(uv="/x/uv", hotkey_installed=True)
        f.update(over)
        return {s["name"]: s for s in setup.setup_plan(f)}

    def test_something_missing_we_will_not_fix_reads_as_a_note(self):
        step = self.steps(cc_status_hook=False)["iTerm2 status hook"]
        self.assertEqual(setup.step_mark(step), "note")

    def test_the_same_step_is_ok_when_it_is_actually_there(self):        # control
        step = self.steps(cc_status_hook=True)["iTerm2 status hook"]
        self.assertEqual(setup.step_mark(step), "ok  ")

    def test_on_a_finished_machine_every_step_reads_ok(self):          # control
        marks = {n: setup.step_mark(s) for n, s in self.steps().items()}
        self.assertEqual(set(marks.values()), {"ok  "}, marks)

    def test_a_step_that_is_done_carries_no_leftover_fix(self):
        self.assertEqual(self.steps()["autosave job"]["fix"], "",
                         "a fix printed beside a finished step reads as a to-do")

    def test_something_setup_will_install_reads_as_to_do(self):
        self.assertEqual(setup.step_mark(self.steps(launchd_loaded=False)
                                         ["autosave job"]), "todo")


class TestARenderedJobIsValidBeforeAnythingIsTouched(unittest.TestCase):
    """A path with an & in it - /Users/sam/R&D/ccwho - is not valid XML. The old
    order wrote the file and booted the working job out before launchd rejected
    it, so the check happens on the text, first."""

    def render(self, **over):
        args = dict(home="/Users/sam", ccwho="/Users/sam/R&D/cc who/ccwho.py",
                    claude="/Users/sam/.local/bin/claude", python="/usr/bin/python3")
        args.update(over)
        path = os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                            setup.PLIST_TEMPLATE_NAME)
        with open(path) as fh:
            return setup.render_plist(fh.read(), **args)

    def test_an_ampersand_in_a_path_still_parses_as_a_plist(self):
        import plistlib
        doc = plistlib.loads(self.render().encode())
        self.assertIn("/Users/sam/R&D/cc who/ccwho.py", doc["ProgramArguments"])

    def test_a_less_than_in_a_path_survives_unchanged(self):
        import plistlib
        doc = plistlib.loads(self.render(ccwho="/Users/sam/a<b/ccwho.py").encode())
        self.assertIn("/Users/sam/a<b/ccwho.py", doc["ProgramArguments"])

    def test_text_that_is_not_a_plist_is_a_complaint(self):
        problems = setup.plist_problems("<plist><dict><key>oops",
                                        home="/Users/sam",
                                        claude="/Users/sam/.local/bin/claude")
        self.assertTrue(any("plist" in p.lower() for p in problems), problems)

    def test_a_good_one_has_no_complaints(self):                      # control
        self.assertEqual(setup.plist_problems(
            self.render(), home="/Users/sam",
            claude="/Users/sam/.local/bin/claude"), [])


class TestALoadedJobIsNotAWorkingJob(unittest.TestCase):
    """The failure this whole repo exists for: a job that is loaded, runs, finds
    nothing and exits 0. `launchctl list` says loaded either way, so setup
    compares what is INSTALLED with what it would write today."""

    def rendered(self, ccwho="/Users/sam/src/ccwho/ccwho.py"):
        path = os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                            setup.PLIST_TEMPLATE_NAME)
        with open(path) as fh:
            return setup.render_plist(fh.read(), home="/Users/sam", ccwho=ccwho,
                                      claude="/Users/sam/.local/bin/claude",
                                      python="/usr/bin/python3")

    def test_the_same_job_matches(self):                              # control
        self.assertTrue(setup.plist_matches(self.rendered(), self.rendered()))

    def test_a_job_pointing_at_a_moved_repo_does_not_match(self):
        self.assertFalse(setup.plist_matches(
            self.rendered(ccwho="/Users/sam/old/ccwho/ccwho.py"), self.rendered()))

    def test_a_job_whose_path_cannot_find_claude_does_not_match(self):
        stale = self.rendered().replace("/Users/sam/.local/bin:", "")
        self.assertFalse(setup.plist_matches(stale, self.rendered()))

    def test_a_missing_or_unreadable_job_never_matches(self):
        self.assertFalse(setup.plist_matches("", self.rendered()))
        self.assertFalse(setup.plist_matches("not a plist at all", self.rendered()))

    def test_a_comment_change_is_not_a_difference(self):
        self.assertTrue(setup.plist_matches(
            self.rendered().replace("<!--", "<!-- x "), self.rendered()),
            "only what the job DOES counts")


class TestTheAppletIsAskedWhereItPoints(unittest.TestCase):
    """An applet can claim ccwho:// while calling a copy that was deleted. That
    reads as "registered" and does nothing when clicked."""

    def test_the_path_is_read_out_of_the_script(self):
        script = ('on open location this_URL\n  try\n'
                  '    do shell script quoted form of "/Users/sam/.local/bin/ccwho"'
                  ' & " url " & quoted form of this_URL\n  end try\nend open location')
        self.assertEqual(setup.handler_target(script), "/Users/sam/.local/bin/ccwho")

    def test_an_escaped_path_reads_back_as_the_real_path(self):
        # The applet holds an AppleScript literal: a path with a quote or a
        # backslash is escaped in it. Read back unescaped, or setup compares it
        # with the real path, sees a difference, and rebuilds the applet forever.
        real = '/Users/sam/we"ird\\path/ccwho'        # the directory as it is
        escaped = real.replace("\\", "\\\\").replace('"', '\\"')
        self.assertEqual(
            setup.handler_target(f'do shell script quoted form of "{escaped}"'),
            real)

    def test_a_script_we_cannot_read_gives_nothing_not_a_wrong_answer(self):
        self.assertEqual(setup.handler_target(""), "")
        self.assertEqual(setup.handler_target("display dialog \"hi\""), "")


class TestThePlanKnowsStaleFromMissing(unittest.TestCase):
    def plan(self, **over):
        f = facts(uv="/x/uv", hotkey_installed=True,
                  handler_current=True, autosave_current=True)
        f.update(over)
        return {s["name"]: s for s in setup.setup_plan(f)}

    def test_a_current_machine_has_nothing_to_do(self):               # control
        self.assertEqual([s for s in self.plan().values() if s["todo"]], [])

    def test_a_job_that_is_loaded_but_stale_is_to_do(self):
        step = self.plan(autosave_current=False)["autosave job"]
        self.assertTrue(step["todo"])
        self.assertIn("loaded", step["detail"].lower())

    def test_a_stale_job_is_not_accused_of_being_broken(self):
        # It may be an older job that still works, written by an older ccwho.
        # Saying it "runs a ccwho that is not here" is a claim we cannot make
        # from a text comparison.
        step = self.plan(autosave_current=False)["autosave job"]
        self.assertNotIn("not here", step["detail"])
        self.assertIn("would write", step["detail"])

    def test_an_applet_pointing_at_another_copy_is_to_do(self):
        step = self.plan(handler_current=False)["ccwho:// handler"]
        self.assertTrue(step["todo"])
        self.assertIn("points", step["detail"].lower())


class TestTheHandlerInstallerKeepsWhatWorks(unittest.TestCase):
    """install-handler.sh builds the ccwho:// applet. `ccwho setup` now runs it
    unattended, so the two ways it could leave a machine with no handler at all
    are covered here. osacompile, PlistBuddy and lsregister are stubbed: this is
    about the script's ORDER, not about AppleScript."""

    SCRIPT = os.path.join(os.path.dirname(os.path.abspath(setup.__file__)),
                          "install-handler.sh")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.app = os.path.join(self.tmp, "ccwho-jump.app")

    def stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as fh:
            fh.write("#!/bin/bash\n" + body + "\n")
        os.chmod(path, 0o755)
        return path

    def run_install(self, ccwho="/Users/sam/.local/bin/ccwho", compiles=True):
        # A fake osacompile that keeps the SOURCE, so the test can read what
        # would have been compiled; it makes the bundle PlistBuddy needs.
        keep = os.path.join(self.tmp, "source.applescript")
        self.stub("osacompile", f"""
            [ "{int(compiles)}" = "1" ] || exit 7
            out="$2"; src="$3"
            mkdir -p "$out/Contents"
            cp "$src" "{keep}"
            printf '%s' '<?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
             "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
            <plist version="1.0"><dict/></plist>' > "$out/Contents/Info.plist"
        """)
        self.stub("plistbuddy", 'exit 0')
        self.stub("lsregister", 'exit 0')
        env = dict(os.environ, CCWHO_BIN=ccwho,
                   OSACOMPILE=os.path.join(self.bin, "osacompile"),
                   PLISTBUDDY=os.path.join(self.bin, "plistbuddy"),
                   LSREGISTER=os.path.join(self.bin, "lsregister"))
        done = subprocess.run(["bash", self.SCRIPT, self.app], env=env,
                              capture_output=True, text=True)
        source = ""
        if os.path.exists(keep):
            with open(keep) as fh:
                source = fh.read()
        return done, source

    def test_a_build_that_fails_leaves_the_working_applet_alone(self):
        os.makedirs(os.path.join(self.app, "Contents"))
        marker = os.path.join(self.app, "Contents", "marker")
        with open(marker, "w") as fh:
            fh.write("the one that works")
        done, _ = self.run_install(compiles=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(os.path.exists(marker),
                        "a failed build must not delete a handler that works")

    def test_a_build_that_works_replaces_it(self):                    # control
        os.makedirs(os.path.join(self.app, "Contents"))
        with open(os.path.join(self.app, "Contents", "marker"), "w") as fh:
            fh.write("the old one")
        done, _ = self.run_install()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.app, "Contents",
                                                     "marker")))
        self.assertFalse(os.path.exists(self.app + ".old"), "and nothing is left over")

    def test_a_path_with_a_quote_in_it_stays_that_path(self):
        odd = '/Users/sam/we"ird\\path/ccwho'
        done, source = self.run_install(ccwho=odd)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(setup.handler_target(source), odd,
                         "an AppleScript literal, escaped and read back whole")


class TestGatherFindsClaudeTheSameWayTheEngineDoes(unittest.TestCase):
    """doctor and setup both read the `claude` fact. A window opened by the
    hotkey, and a launchd job, both run with PATH=/usr/bin:/bin:/usr/sbin:/sbin,
    where claude is not - and then doctor says "not on PATH: no session list at
    all" about a machine where ccwho works perfectly."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name, answer in (("iterm_scriptable", True),
                             ("handler_registered", True),
                             ("launchd_loaded", True),
                             ("cc_status_hook", True),
                             ("secure_input_holder", None),
                             ("awake_for", None),
                             ("accessibility_ok", True),
                             ("accessibility_granted_at", None),
                             ("iterm_started_at", None)):
            self.addCleanup(setattr, setup, name, getattr(setup, name))
            setattr(setup, name, lambda *a, _answer=answer, **k: _answer)
        # which apps are in use is this machine's too: iTerm2 in use, and
        # Terminal.app not - it would be asked
        self.use, self.homes = "in use", []
        for name in ("iterm_use", "terminal_facts"):
            self.addCleanup(setattr, setup, name, getattr(setup, name))
        setup.iterm_use = lambda home=None, procs=None: self.homes.append(home) or self.use
        setup.terminal_facts = lambda: {"terminal_says": None, "terminal_age": None}
        self.addCleanup(setattr, setup.shutil, "which", setup.shutil.which)
        setup.shutil.which = lambda n: ""          # nothing on PATH at all
        # this machine's session files are not what these tests are about
        self.addCleanup(setattr, setup.engine, "live_file_sessions",
                        setup.engine.live_file_sessions)
        setup.engine.live_file_sessions = lambda *a, **k: ([], 0)

    def test_how_long_the_mac_is_awake_reaches_doctor(self):
        setup.awake_for = lambda now=None: 123.0          # restored by setUp's cleanup
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["awake_for"], 123.0)

    def test_the_gates_reason_reaches_doctor(self):
        def refused(timeout=5.0, why=None):
            why["refused"] = "no-table"
        setup.iterm_scriptable = refused
        facts = setup.gather(ccwho_dir=self.tmp)
        self.assertEqual(facts.get("iterm_why"), "no-table")
        check = next(c for c in setup.doctor_checks(facts) if c["name"] == "iterm2")
        text = " ".join(map(str, check.values()))
        self.assertIn("process list", text)
        self.assertNotIn("restart iTerm2", text)

    def test_a_stuck_one_still_says_restart(self):                          # control
        def refused(timeout=5.0, why=None):
            why["refused"] = "stuck"
        setup.iterm_scriptable = refused
        check = next(c for c in setup.doctor_checks(setup.gather(ccwho_dir=self.tmp))
                     if c["name"] == "iterm2")
        self.assertIn("restart iTerm2", " ".join(map(str, check.values())))

    def test_a_stuck_one_says_when_ccwho_asks_it_again(self):
        # 2026-10-03: one unanswered ask; the gate now tries again after a wait
        # (terms.STUCK_RETRY), and doctor says when - not "has stopped asking"
        def refused(timeout=5.0, why=None):
            why.update(refused="stuck", retry_at=1420.0)
        setup.iterm_scriptable = refused
        facts = setup.gather(ccwho_dir=self.tmp, now=1000.0)
        self.assertEqual(facts.get("iterm_retry_in"), 420.0)
        check = next(c for c in setup.doctor_checks(facts) if c["name"] == "iterm2")
        self.assertIn("ccwho asks it again in 7m", check["detail"])
        self.assertNotIn("stopped asking", check["detail"])

    def test_claude_is_found_where_it_installs_itself(self):
        real = setup.engine.find_tool
        self.addCleanup(setattr, setup.engine, "find_tool", real)
        setup.engine.find_tool = lambda n: "/Users/sam/.local/bin/" + n
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["claude"],
                         "/Users/sam/.local/bin/claude")

    def test_a_crashing_scan_reaches_doctor_as_an_error(self):
        def boom(*a, **k):
            raise RuntimeError("scan failed")
        setup.engine.live_file_sessions = boom
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["session_files_bad"], "error")

    def test_unreadable_session_files_reach_doctor(self):
        setup.engine.live_file_sessions = lambda *a, **k: ([], 4)
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["session_files_bad"], 4)

    def test_who_holds_secure_input_reaches_doctor(self):
        setup.secure_input_holder = lambda *a, **k: {"pid": 7835, "app": "Discord"}
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["secure_input"],
                         {"pid": 7835, "app": "Discord"})

    def test_a_machine_without_claude_still_reports_none(self):       # control
        real = setup.engine.find_tool
        self.addCleanup(setattr, setup.engine, "find_tool", real)
        setup.engine.find_tool = lambda n: ""
        self.assertEqual(setup.gather(ccwho_dir=self.tmp)["claude"], "")

    ITERM2_FACTS = ("iterm_scriptable", "accessibility_ok", "accessibility_granted_at",
                    "iterm_started_at", "secure_input_holder")

    def looked_at(self, **kw):
        called = []
        for name in self.ITERM2_FACTS:
            self.addCleanup(setattr, setup, name, getattr(setup, name))
            setattr(setup, name, lambda *a, _n=name, **k: called.append(_n))
        facts = setup.gather(ccwho_dir=self.tmp, home="/h", **kw)
        return facts, called

    def test_iterm2_not_in_use_is_not_looked_at(self):
        # its Accessibility probe alone is an osascript to System Events (D14)
        self.use = "not installed"
        facts, called = self.looked_at()
        self.assertEqual(called, [])
        self.assertEqual(facts["iterm_use"], "not installed")
        self.assertEqual(self.homes, ["/h"], "the home setup writes to is the one looked at")

    def test_iterm2_in_use_is(self):                                   # control
        testkit.patch(self, setup.os, "environ", dict(os.environ, TERM_PROGRAM="iTerm.app"))
        facts, called = self.looked_at()
        self.assertEqual(sorted(called), sorted(self.ITERM2_FACTS))
        self.assertEqual(facts["iterm_use"], "in use")

    def test_accessibility_is_only_asked_in_iterm2(self):
        # macOS keeps it per app: asked from another terminal, the answer is
        # that terminal's, not iTerm2's (review 2 of slices 4-5)
        testkit.patch(self, setup.os, "environ", dict(os.environ, TERM_PROGRAM="Apple_Terminal"))
        facts, called = self.looked_at()
        self.assertNotIn("accessibility_ok", called)
        self.assertIsNone(facts["accessibility"])
        self.assertIs(facts["iterm_host"], False)

    def test_the_list_s_look_shows_no_permission_dialog(self):
        # the Accessibility probe IS the request: macOS shows its dialog to an
        # app without the permission. `ccwho doctor` may show it; the live
        # list, which looks every few minutes unasked, never does (review 1 of
        # the CLI revamp, slice 1). The other iTerm2 facts are still read
        testkit.patch(self, setup.os, "environ", dict(os.environ, TERM_PROGRAM="iTerm.app"))
        facts, called = self.looked_at(prompts=False)
        self.assertEqual(sorted(called),
                         sorted(n for n in self.ITERM2_FACTS if n != "accessibility_ok"))
        self.assertIsNone(facts["accessibility"])

    def test_terminal_app_s_facts_reach_doctor(self):
        setup.terminal_facts = lambda: {"terminal_says": "refused", "terminal_age": 60.0}
        check = by_name(setup.doctor_checks(setup.gather(ccwho_dir=self.tmp)))["Terminal.app"]
        self.assertFalse(check["ok"])
        self.assertIn("Automation", check["fix"])


class TestAnInstalledProfileIsNotNecessarilyTheRightProfile(unittest.TestCase):
    """The same lesson as the launchd job, one layer up: "there is a profile
    with our Guid and a hotkey on it" is not "the profile we would write now".
    A settings change would otherwise never reach a machine that already ran
    setup once."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.path = setup.profile_path(self.home)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def write(self, doc):
        with open(self.path, "w") as fh:
            json.dump(doc, fh)

    def current(self, command="/x/ccwho hotkey"):
        return setup.hotkey_profile(command)

    def test_the_profile_we_would_write_matches_itself(self):          # control
        self.write(self.current())
        self.assertTrue(setup.hotkey_current(self.home, self.current()))

    def test_one_changed_setting_is_not_current(self):
        stale = self.current()
        stale["Profiles"][0]["HotKey Window Reopens On Activation"] = True
        self.write(stale)
        self.assertFalse(setup.hotkey_current(self.home, self.current()))

    def test_a_profile_running_another_command_is_not_current(self):
        self.write(self.current(command="/somewhere/else/ccwho hotkey"))
        self.assertFalse(setup.hotkey_current(self.home, self.current()))

    def test_no_profile_at_all_is_not_current(self):
        self.assertFalse(setup.hotkey_current(self.home, self.current()))

    def test_other_profiles_beside_ours_do_not_matter(self):
        doc = self.current()
        doc["Profiles"].insert(0, {"Guid": "someone-elses", "Name": "theirs"})
        self.write(doc)
        self.assertTrue(setup.hotkey_current(self.home, self.current()),
                        "we compare ours, not the file")

    def test_the_size_the_window_was_left_at_is_not_a_stale_setting(self):
        sized = self.current()
        sized["Profiles"][0].update({"Columns": 132, "Rows": 41})
        self.write(sized)
        self.assertTrue(setup.hotkey_current(self.home, self.current()),
                        "q wrote that size; setup must not undo it")


class TestTheHotkeyWindowKeepsItsSize(unittest.TestCase):
    """q ends the hotkey window, and the next key press makes a new one at
    the profile's Columns x Rows - 80 x 25 from Default - not the size you
    dragged it to. So the size at q goes into our profile."""

    OTHER = {"Guid": "someone-elses", "Name": "theirs", "Columns": 10}

    def text(self, **size):
        doc = setup.hotkey_profile("/x/ccwho hotkey")
        doc["Profiles"][0].update(size)
        doc["Profiles"].insert(0, dict(self.OTHER))
        return json.dumps(doc, indent=2)

    def ours(self, text):
        return next(p for p in json.loads(text)["Profiles"]
                    if p.get("Guid") == setup.PROFILE_GUID)

    def test_the_size_goes_into_our_profile(self):
        new = setup.with_window_size(self.text(), 132, 41)
        self.assertEqual((self.ours(new)["Columns"], self.ours(new)["Rows"]), (132, 41))

    def test_nothing_else_in_the_file_changes(self):
        before = json.loads(self.text())
        after = json.loads(setup.with_window_size(self.text(), 132, 41))
        self.assertEqual(after["Profiles"][0], self.OTHER, "not ours to resize")
        mine = {k: v for k, v in self.ours(json.dumps(after)).items()
                if k not in ("Columns", "Rows")}
        self.assertEqual(mine, before["Profiles"][1])

    def test_the_size_it_already_has_writes_nothing(self):
        # every write makes iTerm2 reload its profiles; most q's change nothing
        self.assertIsNone(setup.with_window_size(self.text(Columns=132, Rows=41), 132, 41))

    def test_a_new_size_replaces_the_old_one(self):                  # control
        new = setup.with_window_size(self.text(Columns=132, Rows=41), 100, 30)
        self.assertEqual((self.ours(new)["Columns"], self.ours(new)["Rows"]), (100, 30))

    def test_one_edge_dragged_is_a_new_size(self):
        # only the bottom edge, or only the side: one of the two is unchanged
        for cols, rows in ((132, 30), (100, 41)):
            new = setup.with_window_size(self.text(Columns=132, Rows=41), cols, rows)
            self.assertIsNotNone(new, (cols, rows))
            self.assertEqual((self.ours(new)["Columns"], self.ours(new)["Rows"]), (cols, rows))

    def test_a_file_without_our_profile_gets_none(self):
        text = json.dumps({"Profiles": [dict(self.OTHER)]})
        self.assertIsNone(setup.with_window_size(text, 132, 41),
                          "q is no install: a profile setup removed stays removed")

    def test_a_file_that_is_not_a_profile_document_is_left_alone(self):
        for text in ("", "{not json", "[]", '{"Profiles": 3}', None):
            self.assertIsNone(setup.with_window_size(text, 132, 41), repr(text))

    def test_a_size_that_is_not_a_size_is_not_written(self):
        for cols, rows in ((0, 41), (132, 0), (-1, 41), (True, 41), (132.0, 41), (None, 41)):
            self.assertIsNone(setup.with_window_size(self.text(), cols, rows),
                              (cols, rows))

    def test_the_size_is_read_back(self):
        self.assertEqual(setup.window_size(self.text(Columns=132, Rows=41)),
                         {"Columns": 132, "Rows": 41})
        self.assertEqual(setup.window_size(self.text()), {})
        self.assertEqual(setup.window_size(None), {})

    def test_a_profile_that_runs_the_proof_gets_none(self):
        # setup is about to replace it with the plain one; a write made from
        # its text would put the proof command back under the key
        doc = setup.hotkey_profile(setup.proof_command("/x/ccwho", "n0m1"))
        self.assertIsNone(setup.with_window_size(json.dumps(doc), 132, 41))

    def test_only_the_hotkey_window_is_the_hotkey_window(self):
        self.assertTrue(setup.in_hotkey_window({"ITERM_PROFILE": "ccwho"}))
        self.assertFalse(setup.in_hotkey_window({"ITERM_PROFILE": "Default"}))
        self.assertFalse(setup.in_hotkey_window({}))

    def test_a_size_that_is_not_a_size_is_not_read_back(self):
        # setup carries what this returns into the profile it writes
        self.assertEqual(setup.window_size(self.text(Columns="wide", Rows=41)), {"Rows": 41})
        self.assertEqual(setup.window_size(self.text(Columns=0, Rows=True)), {})


class TestTheHotkeyOnlyReachesYouWithPermission(unittest.TestCase):
    """A global hotkey - one that fires while another app is in front - needs
    Accessibility at the moment the app registers the key grab. Found the hard
    way: iTerm2 was granted it three days after it started, so the key worked
    only while iTerm2 was already frontmost and looked broken from Chrome.

    Two different faults with two different answers, and setup has to tell them
    apart: not granted (ask for it, the way any app asks) and granted too late
    (restart iTerm2 once - which ccwho says and never does, because it would
    end every session running in it).
    """

    def facts(self, **over):
        f = {"accessibility": True,
             "iterm_granted_at": 1000.0,
             "iterm_started_at": 2000.0}      # granted BEFORE it started
        f.update(over)
        return f

    def test_granted_before_it_started_is_fine(self):                 # control
        check = setup.hotkey_reach(self.facts())
        self.assertTrue(check["ok"])
        self.assertFalse(check["fix"])

    def test_granted_after_it_started_needs_a_restart(self):
        check = setup.hotkey_reach(self.facts(iterm_granted_at=3000.0))
        self.assertFalse(check["ok"])
        self.assertEqual(check["do"], "restart")
        self.assertIn("in front", check["detail"].lower(),
                      "say what the symptom is, or nobody connects the two")

    def test_not_granted_is_something_to_ask_for(self):
        check = setup.hotkey_reach(self.facts(accessibility=False))
        self.assertFalse(check["ok"])
        self.assertEqual(check["do"], "ask")

    def test_asking_comes_before_restarting(self):
        # no point restarting into a permission that is still not there
        check = setup.hotkey_reach(self.facts(accessibility=False,
                                              iterm_granted_at=3000.0))
        self.assertEqual(check["do"], "ask")

    def test_a_machine_we_cannot_read_is_not_accused_of_anything(self):
        # the grant TIME comes from a database that needs Full Disk Access;
        # plenty of machines will not have it, and crying wolf is how a real
        # fault gets ignored later
        check = setup.hotkey_reach(self.facts(iterm_granted_at=None))
        self.assertTrue(check["ok"])

    def test_iterm_not_running_is_not_a_fault_either(self):
        check = setup.hotkey_reach(self.facts(iterm_started_at=None))
        self.assertTrue(check["ok"])

    def test_a_grant_after_the_start_is_seen_without_the_probe(self):
        # the grant time is only there when it was granted (TCC auth_value=2):
        # the live list, which runs no Accessibility probe (accessibility None),
        # sees it too (review 3 of the CLI revamp, slice 1)
        check = setup.hotkey_reach(self.facts(accessibility=None, iterm_granted_at=3000.0))
        self.assertEqual(check["do"], "restart")

    def test_no_probe_and_no_grant_time_is_no_fault(self):             # control
        self.assertTrue(setup.hotkey_reach(self.facts(accessibility=None,
                                                      iterm_granted_at=None))["ok"])

    def test_a_grant_after_the_start_is_seen_from_another_terminal(self):
        # the grant time is iTerm2's own row in TCC: true from any terminal
        # (review 4 of the CLI revamp, slice 1)
        check = setup.hotkey_reach(self.facts(accessibility=None, iterm_host=False,
                                              iterm_granted_at=3000.0))
        self.assertEqual(check["do"], "restart")

    def test_from_another_terminal_no_grant_time_is_not_checked(self):  # control
        check = setup.hotkey_reach(self.facts(accessibility=None, iterm_host=False,
                                              iterm_granted_at=None))
        self.assertTrue(check["ok"])
        self.assertIn("not checked from here", check["detail"])


class TestAnAppHoldingSecureInputBlocksEveryHotkey(unittest.TestCase):
    """macOS Secure Input (a password field, or iTerm2's Secure Keyboard Entry)
    keeps keystrokes from every global hotkey. The app that turned it on must
    turn it off again; one that crashed, or has a stuck password field, never
    does. Found the hard way, many times: after a crash the hotkey was dead,
    toggling Secure Keyboard Entry in iTerm2 did nothing, and the app that held
    it was Discord. The fix is to name the app, because nothing else does.
    """

    def facts(self, **over):
        f = {"accessibility": True, "iterm_granted_at": 1000.0,
             "iterm_started_at": 2000.0, "secure_input": None}
        f.update(over)
        return f

    def test_nobody_holding_it_is_fine(self):                         # control
        self.assertTrue(setup.hotkey_reach(self.facts())["ok"])

    def test_an_app_holding_it_is_named_with_the_way_out(self):
        check = setup.hotkey_reach(self.facts(
            secure_input={"pid": 7835, "app": "Discord"}))
        self.assertFalse(check["ok"])
        self.assertEqual(check["do"], "lock")
        self.assertIn("Discord", check["detail"],
                      "the name is how you spot the app that keeps doing it")
        self.assertIn("7835", check["detail"])
        self.assertIn("Secure Input", check["detail"])

    def test_the_fix_is_to_lock_the_screen_whoever_holds_it(self):
        # locking the screen and logging back in frees it every time; a
        # crashed app cannot be quit, and quitting does not always free it.
        # "iTerm" because that is the bundle's name, measured
        for app in ("Discord", "iTerm", "loginwindow"):
            fix = setup.hotkey_reach(self.facts(
                secure_input={"pid": 1, "app": app}))["fix"]
            self.assertIn("Ctrl+Cmd+Q", fix, app)
            self.assertNotIn("quit", fix.lower(), app)

    def test_asking_for_the_permission_still_comes_first(self):
        # setup can act on "ask"; hiding it behind a transient fault would
        # stop setup from ever asking
        check = setup.hotkey_reach(self.facts(
            accessibility=False, secure_input={"pid": 7835, "app": "Discord"}))
        self.assertEqual(check["do"], "ask")

    def test_it_comes_before_a_restart(self):
        # the cheap fix first: locking the screen, not ending every session
        check = setup.hotkey_reach(self.facts(
            iterm_granted_at=3000.0, secure_input={"pid": 7835, "app": "Discord"}))
        self.assertEqual(check["do"], "lock")

    def test_setup_reports_it_but_does_not_lock_anything(self):
        f = facts(uv="/x/uv", hotkey_installed=True, accessibility=True,
                  iterm_granted_at=1000.0, iterm_started_at=2000.0,
                  secure_input={"pid": 7835, "app": "Discord"})
        step = by_name(setup.setup_plan(f))["hotkey reach"]
        self.assertFalse(step["todo"])
        self.assertIn("Ctrl+Cmd+Q", step["fix"])

    def test_doctor_shows_it(self):
        check = by_name(setup.doctor_checks(facts(
            accessibility=True, secure_input={"pid": 7835, "app": "Discord"})))
        self.assertFalse(check["hotkey reach"]["ok"])


class TestItermsOwnSecureKeyboardEntryIsNotAFault(unittest.TestCase):
    """With Secure Keyboard Entry on, iTerm2 holds Secure Input while it is in
    front, and lets go when you leave it. ccwho runs IN iTerm2, so without this
    every look would accuse iTerm2 of the fault it is not causing."""

    def test_nobody_holding_it_says_nothing(self):                    # control
        self.assertEqual(setup.secure_input_problem(None), "")

    def test_another_app_is_named_with_the_fix(self):
        line = setup.secure_input_problem({"pid": 7835, "app": "Discord"})
        self.assertIn("Discord", line)
        self.assertIn("Secure Input", line)
        self.assertIn("Ctrl+Cmd+Q", line)

    def test_iterm_with_its_switch_on_is_not_a_fault(self):
        self.assertEqual(setup.secure_input_problem(
            {"pid": 778, "app": "iTerm", "iterm_secure_entry": True}), "")

    def test_iterm_with_its_switch_off_is_a_fault(self):              # control
        # measured: a program in an iTerm2 tab that asks for Secure Input is
        # reported as iTerm - and that one can get stuck
        self.assertIn("iTerm", setup.secure_input_problem(
            {"pid": 778, "app": "iTerm", "iterm_secure_entry": False}))

    def test_doctor_agrees(self):
        check = setup.hotkey_reach({
            "accessibility": True, "iterm_granted_at": 1000.0,
            "iterm_started_at": 2000.0,
            "secure_input": {"pid": 778, "app": "iTerm", "iterm_secure_entry": True}})
        self.assertTrue(check["ok"])

    def holder_on_a_machine(self, comm, secure_entry):
        answers = {"ioreg": '"kCGSSessionSecureInputPID"=778,', "ps": comm + "\n",
                   "defaults": secure_entry}
        asked = []

        def run(cmd, **k):
            asked.append(cmd[0])
            return subprocess.CompletedProcess(cmd, 0, answers[cmd[0]], "")
        real = setup.subprocess.run
        setup.subprocess.run = run
        try:
            return setup.secure_input_holder(), asked
        finally:
            setup.subprocess.run = real

    def test_an_iterm_holder_carries_its_switch(self):
        held, _ = self.holder_on_a_machine(
            "/Applications/iTerm.app/Contents/MacOS/iTerm2", "1\n")
        self.assertEqual(held, {"pid": 778, "app": "iTerm",
                                "iterm_secure_entry": True})

    def test_another_holder_does_not_ask_iterm(self):                 # control
        held, asked = self.holder_on_a_machine(
            "/Applications/Discord.app/Contents/MacOS/Discord", "1\n")
        self.assertEqual(held, {"pid": 778, "app": "Discord"})
        self.assertNotIn("defaults", asked)

    def test_reading_the_switch_never_raises(self):
        self.assertIn(setup.iterm_secure_entry(), (True, False, None))

    def test_the_switch_is_read_from_its_defaults_answer(self):
        self.assertTrue(setup.secure_entry_on("1\n"))
        self.assertFalse(setup.secure_entry_on("0\n"))
        self.assertIsNone(setup.secure_entry_on(""), "not set is not known")


class TestReadingWhoHoldsSecureInput(unittest.TestCase):
    ON = ('  |   "IOConsoleUsers" = ({"kCGSSessionOnConsoleKey"=Yes,'
          '"kCGSSessionSecureInputPID"=7835,"kCGSSessionUserIDKey"=501})\n')
    OFF = '  |   "IOConsoleUsers" = ({"kCGSSessionOnConsoleKey"=Yes,"kCGSSessionUserIDKey"=501})\n'

    def test_the_pid_is_read_from_ioreg(self):
        self.assertEqual(setup.secure_input_pid(self.ON), 7835)

    def test_no_key_means_nobody_holds_it(self):                      # control
        self.assertIsNone(setup.secure_input_pid(self.OFF))

    def test_pid_zero_means_nobody_holds_it(self):
        self.assertIsNone(setup.secure_input_pid(
            self.ON.replace("=7835", "=0")))

    def test_the_app_is_its_bundle_name(self):
        self.assertEqual(setup.app_name(
            "/Applications/Discord.app/Contents/MacOS/Discord"), "Discord")
        self.assertEqual(setup.app_name(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "Google Chrome")

    def test_a_bare_program_is_its_file_name(self):
        self.assertEqual(setup.app_name("/usr/libexec/sshd-keygen"), "sshd-keygen")

    def test_asking_the_machine_never_raises(self):
        got = setup.secure_input_holder()
        self.assertTrue(got is None or {"pid", "app"} <= set(got), got)


class TestTheGatherersForThatSurviveAnyMachine(unittest.TestCase):
    """Asking the machine these questions must never raise, and must never
    answer confidently when it could not look."""

    # its probe is an osascript to System Events: faked, never run here
    def accessibility(self, returncode=0, stderr="", raises=None):
        def run(cmd, *a, **k):
            if raises:
                raise raises
            return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)
        testkit.patch(self, setup.subprocess, "run", run)
        return setup.accessibility_ok()

    def test_asking_whether_we_have_accessibility_never_raises(self):
        self.assertIs(self.accessibility(raises=OSError("gone")), None)
        self.assertIs(self.accessibility(raises=subprocess.TimeoutExpired("osascript", 10)), None)

    def test_what_the_probe_says(self):
        self.assertIs(self.accessibility(0), True)
        self.assertIs(self.accessibility(1, "osascript is not allowed assistive access."), False)
        self.assertIs(self.accessibility(1, "some other error"), None)

    def test_a_missing_database_reads_as_unknown(self):
        self.assertIsNone(setup.accessibility_granted_at(
            "com.googlecode.iterm2", db="/nowhere/TCC.db"))

    def test_iterm_start_time_is_none_when_it_is_not_running(self):
        self.assertIsNone(setup.iterm_started_at(pid=999999))

    def test_iterm_start_time_is_a_number_when_it_is(self):           # control
        pid = subprocess.run(["pgrep", "-x", "iTerm2"], capture_output=True,
                             text=True).stdout.split()
        if not pid:
            self.skipTest("iTerm2 is not running on this machine")
        self.assertIsInstance(setup.iterm_started_at(pid=int(pid[0])), float)


class TestBothCommandsKnowAboutIt(unittest.TestCase):
    def facts(self, **over):
        f = facts(uv="/x/uv", hotkey_installed=True, handler_current=True,
                  autosave_current=True, accessibility=True,
                  iterm_granted_at=1000.0, iterm_started_at=2000.0)
        f.update(over)
        return f

    def test_doctor_reports_a_hotkey_that_cannot_reach_you(self):
        checks = {c["name"]: c for c in setup.doctor_checks(
            self.facts(iterm_granted_at=3000.0))}
        self.assertIn("hotkey reach", checks)
        self.assertFalse(checks["hotkey reach"]["ok"])
        self.assertIn("restart", checks["hotkey reach"]["fix"].lower())

    def test_doctor_is_quiet_when_it_can(self):                       # control
        checks = {c["name"]: c for c in setup.doctor_checks(self.facts())}
        self.assertTrue(checks["hotkey reach"]["ok"])

    def test_setup_has_a_step_for_asking(self):
        step = {s["name"]: s for s in setup.setup_plan(
            self.facts(accessibility=False))}["hotkey reach"]
        self.assertTrue(step["todo"])

    def test_setup_leaves_it_alone_when_it_is_right(self):            # control
        step = {s["name"]: s for s in setup.setup_plan(self.facts())}["hotkey reach"]
        self.assertFalse(step["todo"])

    def test_a_restart_is_reported_but_never_done(self):
        step = {s["name"]: s for s in setup.setup_plan(
            self.facts(iterm_granted_at=3000.0))}["hotkey reach"]
        self.assertFalse(step["todo"], "ccwho does not quit iTerm2 for you")
        self.assertIn("restart", step["fix"].lower())


class TestTheStatusLineIsOursOrNot(unittest.TestCase):
    """ccwho adds a statusLine only where there is none, and only ever removes
    its own. Deciding which is which is pure over the file's text."""

    CCWHO = "/opt/homebrew/bin/ccwho"

    def test_the_command_runs_ccwho_statusline(self):
        self.assertEqual(setup.statusline_command(self.CCWHO),
                         "/opt/homebrew/bin/ccwho statusline")
        self.assertEqual(setup.statusline_command("/Users/a b/ccwho.py"),
                         "'/Users/a b/ccwho.py' statusline")

    def test_ours_is_any_ccwho_running_statusline(self):
        for cmd in ("/opt/homebrew/bin/ccwho statusline", "ccwho statusline",
                    "'/Users/a b/ccwho.py' statusline", "/x/ccwho.py statusline"):
            self.assertTrue(setup.is_ours(cmd), cmd)
        for cmd in ("~/.claude/statusline.sh", "ccwho ls", "ccwho statusline; rm -rf x",
                    "notccwho statusline", "", None, 3, "python3 ccwho.py statusline",
                    "'unterminated"):
            self.assertFalse(setup.is_ours(cmd), cmd)

    def test_state_of_a_settings_file(self):
        ours = json.dumps({"statusLine": {"type": "command", "command": "ccwho statusline"}})
        other = json.dumps({"statusLine": {"type": "command", "command": "~/sl.sh"}})
        self.assertEqual(setup.statusline_state(None), "missing")
        self.assertEqual(setup.statusline_state("{}"), "missing")
        self.assertEqual(setup.statusline_state(json.dumps({"hooks": {}})), "missing")
        self.assertEqual(setup.statusline_state(ours), "ours")
        self.assertEqual(setup.statusline_state(other), "other")
        self.assertEqual(setup.statusline_state(json.dumps({"statusLine": "x"})), "other")
        self.assertEqual(setup.statusline_state(""), "missing")
        self.assertEqual(setup.statusline_state("  \n"), "missing")
        for bad in ("{nope", "[]", "null", "\ufeff{}"):
            self.assertEqual(setup.statusline_state(bad), "invalid", bad)

    def test_adding_keeps_every_other_key(self):
        text = json.dumps({"hooks": {"Stop": [{"x": 1}]}, "model": "opus",
                           "env": {"A": "1"}})
        new = setup.add_statusline(text, "ccwho statusline")
        data = json.loads(new)
        self.assertEqual(data["statusLine"], {"type": "command",
                                              "command": "ccwho statusline"})
        del data["statusLine"]
        self.assertEqual(data, json.loads(text))
        self.assertTrue(new.endswith("\n"))

    def test_adding_changes_no_other_line_of_a_file_claude_code_wrote(self):
        """Claude Code writes indent=2 and keeps non-ASCII as it is. Measured: the
        first version escaped "—", and the diff showed 22 changed lines."""
        text = json.dumps({"permissions": {"allow": ["Bash(ls)"]},
                           "note": "private — café 日本"},
                          indent=2, ensure_ascii=False) + "\n"
        new = setup.add_statusline(text, "ccwho statusline")
        diff = setup.settings_diff(text, new, "s.json")
        removed = [l for l in diff.splitlines() if l.startswith("-") and not l.startswith("---")]
        # only the last key's line changes: it gains a comma
        self.assertLessEqual(len(removed), 1, diff)
        self.assertIn("—", new)
        self.assertNotIn("\\u2014", new)

    def test_removing_keeps_non_ascii_as_it_is(self):
        text = json.dumps({"statusLine": {"type": "command", "command": "ccwho statusline"},
                           "note": "—"}, indent=2, ensure_ascii=False)
        self.assertIn("—", setup.remove_statusline(text))

    def test_adding_to_no_file_makes_one(self):
        self.assertEqual(json.loads(setup.add_statusline(None, "ccwho statusline")),
                         {"statusLine": {"type": "command", "command": "ccwho statusline"}})

    def test_adding_where_one_exists_or_the_file_is_bad_is_refused(self):
        other = json.dumps({"statusLine": {"type": "command", "command": "~/sl.sh"}})
        self.assertIsNone(setup.add_statusline(other, "ccwho statusline"))
        self.assertIsNone(setup.add_statusline("{nope", "ccwho statusline"))

    def test_removing_takes_only_ours(self):
        ours = json.dumps({"statusLine": {"type": "command", "command": "ccwho statusline"},
                           "model": "opus"})
        self.assertEqual(json.loads(setup.remove_statusline(ours)), {"model": "opus"})
        other = json.dumps({"statusLine": {"type": "command", "command": "~/sl.sh"}})
        self.assertIsNone(setup.remove_statusline(other))
        self.assertIsNone(setup.remove_statusline("{}"))
        self.assertIsNone(setup.remove_statusline("{nope"))

    def test_the_diff_shows_the_added_lines(self):
        new = setup.add_statusline("{}", "ccwho statusline")
        diff = setup.settings_diff("{}", new, "/x/settings.json")
        self.assertIn("/x/settings.json", diff)
        self.assertIn('+  "statusLine"', diff)


class TestInteractiveConfigDirs(unittest.TestCase):
    """Only dirs where a person has run claude get a statusLine: program runs
    (`claude -p`) never run one, and their dirs belong to the program."""

    def entry(self, root, ep):
        return {"path": f"{root}/projects/-p/abc.jsonl", "entrypoint": ep}

    def test_a_dir_with_a_cli_session_qualifies_even_mixed(self):
        entries = [self.entry("/h/.claude", "sdk-cli"), self.entry("/h/.claude", "cli"),
                   self.entry("/h/.claude-work", "cli")]
        yes, skipped = setup.interactive_roots(entries, ["/h/.claude", "/h/.claude-work"])
        self.assertEqual(yes, ["/h/.claude", "/h/.claude-work"])
        self.assertEqual(skipped, [])

    def test_program_only_and_unknown_entrypoints_do_not_qualify(self):
        entries = [self.entry("/h/.la", "sdk-cli"), self.entry("/h/.la", "sdk-py"),
                   self.entry("/h/.old", ""), {"path": "/h/.old/projects/-p/x.jsonl"}]
        yes, skipped = setup.interactive_roots(entries, ["/h/.la", "/h/.old", "/h/.new"])
        self.assertEqual(yes, [])
        self.assertEqual(skipped, ["/h/.la", "/h/.old", "/h/.new"])

    def test_a_dir_whose_name_starts_like_another_is_not_confused(self):
        entries = [self.entry("/h/.claude-work", "cli")]
        yes, skipped = setup.interactive_roots(entries, ["/h/.claude", "/h/.claude-work"])
        self.assertEqual(yes, ["/h/.claude-work"])
        self.assertEqual(skipped, ["/h/.claude"])

    def test_junk_entries_are_skipped(self):
        yes, _ = setup.interactive_roots([None, "x", {"path": 3, "entrypoint": "cli"}],
                                         ["/h/.claude"])
        self.assertEqual(yes, [])


class TestTheOptOutIsPerDir(unittest.TestCase):
    def test_round_trip(self):
        text = setup.render_opt_out({"/h/.claude", "/h/.w"})
        self.assertEqual(setup.parse_opt_out(text), {"/h/.claude", "/h/.w"})

    def test_junk_is_no_opt_out(self):
        for junk in (None, "", "{nope", "{}", "[1, 2]", '"x"'):
            self.assertEqual(setup.parse_opt_out(junk), set(), junk)


class TestDoctorSaysWhereUsageComesFrom(unittest.TestCase):
    def check(self, roots, newest=None):
        return by_name(setup.doctor_checks(facts(usage_roots=roots,
                                                 usage_newest_age=newest)))

    def test_on_is_ok_and_says_the_newest_reading(self):
        c = self.check([{"root": "/h/.claude", "state": "ours", "opted_out": False}], 180)
        self.assertTrue(c["usage (/h/.claude)"]["ok"])
        self.assertIn("3m", c["usage (/h/.claude)"]["detail"])

    def test_on_with_no_reading_yet_says_never(self):
        c = self.check([{"root": "/h/.claude", "state": "ours", "opted_out": False}])
        self.assertIn("never", c["usage (/h/.claude)"]["detail"])

    def test_missing_is_bad_with_the_fix(self):
        c = self.check([{"root": "/h/.claude", "state": "missing", "opted_out": False}])
        self.assertFalse(c["usage (/h/.claude)"]["ok"])
        self.assertIn("no usage info", c["usage (/h/.claude)"]["detail"])
        self.assertEqual(c["usage (/h/.claude)"]["fix"], "ccwho setup")

    def test_opted_out_is_ok_and_says_so(self):
        c = self.check([{"root": "/h/.claude", "state": "missing", "opted_out": True}])
        self.assertTrue(c["usage (/h/.claude)"]["ok"])
        self.assertIn("your choice", c["usage (/h/.claude)"]["detail"])

    def test_another_statusline_is_not_a_fault(self):
        c = self.check([{"root": "/h/.claude", "state": "other", "opted_out": False}])
        self.assertTrue(c["usage (/h/.claude)"]["ok"])
        self.assertIn("another statusLine", c["usage (/h/.claude)"]["detail"])

    def test_an_invalid_settings_file_is_bad(self):
        c = self.check([{"root": "/h/.claude", "state": "invalid", "opted_out": False}])
        self.assertFalse(c["usage (/h/.claude)"]["ok"])

    def test_no_usage_facts_adds_no_check(self):
        names = by_name(setup.doctor_checks(facts()))
        self.assertFalse([n for n in names if n.startswith("usage")])


class TheIterm2CheckTellsBusyFromBroken(unittest.TestCase):
    """The check asks through the background gate. A gate that said no - an ask
    in flight, an iTerm2 that stopped answering - is not an Automation refusal,
    and must not send you to System Settings. An Automation refusal still does."""

    def setUp(self):
        self.iterm = setup.engine.terms.ITERM2

    def fake(self, out, **why):
        def ask(args, timeout=5.0, why=None, **k):
            if why is not None:
                why.update({"asked": False, "refused": None, "error": None})
                why.update(self.why)
            self.kw = k
            return out
        self.why = why
        testkit.patch(self, self.iterm, "ask", ask)

    def test_a_stuck_iterm2_is_not_knowing(self):
        self.fake(None, refused="stuck", error="-1712")
        self.assertIsNone(setup.iterm_scriptable())

    def test_a_busy_gate_is_not_knowing(self):
        self.fake(None, refused="busy")
        self.assertIsNone(setup.iterm_scriptable())

    def test_its_own_ask_timing_out_is_not_knowing(self):
        # a wedged iTerm2 answers nothing: that is not a missing permission
        self.fake(None, asked=True, error="timeout")
        self.assertIsNone(setup.iterm_scriptable())

    def test_a_wait_after_an_automation_refusal_is_a_no(self):
        self.fake(None, refused="waiting", error="-1743")
        self.assertIs(setup.iterm_scriptable(), False)

    def test_an_automation_refusal_is_a_no(self):                       # control
        self.fake(None, asked=True, error="-1743")
        self.assertIs(setup.iterm_scriptable(), False)

    def test_a_gate_that_cannot_write_its_state_is_not_knowing(self):
        # ~/.cache/ccwho unwritable: Automation is not the fix for that
        self.fake(None, refused="io")
        self.assertIsNone(setup.iterm_scriptable())

    def test_doctor_names_the_state_dir_when_it_could_not_ask(self):
        check = next(c for c in setup.doctor_checks({"iterm_ok": None}) if c["name"] == "iterm2")
        self.assertIn("~/.cache/ccwho", " ".join(str(v) for v in check.values()))

    def test_no_iterm2_is_a_no(self):                                   # control
        self.fake(None, refused="not-running")
        self.assertIs(setup.iterm_scriptable(), False)

    def test_it_waits_a_moment_for_a_busy_gate(self):
        self.fake("3\n", asked=True)
        self.assertIs(setup.iterm_scriptable(), True)
        self.assertGreater(self.kw.get("wait", 0), 0)

    def test_doctor_says_restart_not_automation_when_it_could_not_ask(self):
        check = next(c for c in setup.doctor_checks({"iterm_ok": None}) if c["name"] == "iterm2")
        text = " ".join(str(v) for v in check.values())
        self.assertNotIn("Automation", text)
        self.assertIn("restart iTerm2", text)

    def test_a_process_list_that_could_not_be_read_is_said_as_one(self):
        # ps failed: iTerm2 was never asked - not "not answering", and no
        # restart of it
        self.fake(None, refused="no-table")
        why = {}
        self.assertIsNone(setup.iterm_scriptable(why=why))
        self.assertEqual(why.get("refused"), "no-table")
        facts = {"iterm_ok": None, "iterm_why": why.get("refused")}
        check = next(c for c in setup.doctor_checks(facts) if c["name"] == "iterm2")
        text = " ".join(str(v) for v in check.values())
        self.assertIn("process list", text)
        self.assertNotIn("not answering", text)
        self.assertNotIn("restart iTerm2", text)

    def test_doctor_says_when_a_stuck_iterm2_is_asked_again(self):
        check = next(c for c in setup.doctor_checks(
            {"iterm_ok": None, "iterm_why": "stuck", "iterm_retry_in": 420.0}) if c["name"] == "iterm2")
        self.assertFalse(check["ok"])
        self.assertIn("did not answer for 2 minutes - ccwho asks it again in 7m;"
                      " no tab names until then", check["detail"])
        self.assertIn("restart iTerm2 to ask it at once", check["fix"])

    def test_a_retry_under_a_second_away_is_in_a_moment(self):
        check = next(c for c in setup.doctor_checks(
            {"iterm_ok": None, "iterm_why": "stuck", "iterm_retry_in": 0.4}) if c["name"] == "iterm2")
        self.assertIn("ccwho asks it again in a moment", check["detail"])
        self.assertNotIn("0s", check["detail"])

    def test_without_a_time_it_says_what_it_said(self):                 # control
        for facts in ({"iterm_ok": None}, {"iterm_ok": None, "iterm_why": "stuck"},
                      {"iterm_ok": None, "iterm_why": "busy", "iterm_retry_in": 420.0}):
            check = next(c for c in setup.doctor_checks(facts) if c["name"] == "iterm2")
            self.assertIn("not answering Apple Events", check["detail"], facts)

    def test_no_line_says_ccwho_stopped_asking(self):
        # it asks again: after 30 s, or after a stuck one's wait - doctor's own
        # ask can be the one that tries again, and time out
        for facts in ({"iterm_ok": None}, {"iterm_ok": None, "iterm_why": "busy"}):
            check = next(c for c in setup.doctor_checks(facts) if c["name"] == "iterm2")
            self.assertNotIn("stopped asking", check["detail"], facts)

    def test_doctor_still_names_automation_when_iterm2_refused(self):   # control
        check = next(c for c in setup.doctor_checks({"iterm_ok": False}) if c["name"] == "iterm2")
        self.assertIn("Automation", " ".join(str(v) for v in check.values()))


class TheStartTimeOfITerm2IsOurs(unittest.TestCase):
    """iterm_started_at found iTerm2 with `pgrep -x iTerm2`: argv[0], any user."""

    def test_it_finds_iterm2_the_way_the_gate_does(self):
        self.addCleanup(setattr, setup.engine.terms, "app_snapshot", setup.engine.terms.app_snapshot)
        self.addCleanup(setattr, setup.subprocess, "run", setup.subprocess.run)
        setup.engine.terms.app_snapshot = lambda: f"  PID UID UCOMM\n4242 {os.getuid()} iTerm2\n"
        asked = []

        def run(cmd, **k):
            asked.append(cmd)

            class R:
                returncode, stdout, stderr = 0, "Tue Sep 29 12:00:00 2026", ""
            return R()
        setup.subprocess.run = run
        setup.iterm_started_at()
        self.assertNotIn("pgrep", " ".join(" ".join(c) for c in asked))
        self.assertIn("4242", " ".join(" ".join(c) for c in asked))


# --------------------------------------------------- Terminal.app users (D10, D14, D15)

ME = os.getuid()

def procs_table(*rows):
    """`ps -eo pid,tty,uid,ucomm`."""
    return "  PID TT       UID UCOMM\n" + "".join(
        "%5d %-8s %5d %s\n" % (pid, tty, uid, name) for pid, tty, uid, name in rows)


class NoSubprocess(unittest.TestCase):
    """Every process these facts would start is recorded instead; mdfind finds
    nothing unless a test says so."""

    def setUp(self):
        self.started, self.mdfind, self.mdfind_rc = [], "", 0
        self.addCleanup(setattr, setup.subprocess, "run", setup.subprocess.run)
        self.addCleanup(setattr, setup.subprocess, "Popen", setup.subprocess.Popen)

        def run(cmd, *a, **k):
            self.started.append(list(cmd))

            class Done:
                returncode = self.mdfind_rc if cmd[0] == "mdfind" else 0
                stdout, stderr = (self.mdfind if cmd[0] == "mdfind" else ""), ""
            return Done()

        def popen(cmd, *a, **k):
            self.started.append(list(cmd))
            raise OSError("no process in this test")
        setup.subprocess.run, setup.subprocess.Popen = run, popen
        terms = setup.engine.terms
        self.addCleanup(setattr, terms, "APP_PATHS", terms.APP_PATHS)
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        terms.APP_PATHS = {"iterm2": [os.path.join(self.home, "Applications", "iTerm.app")]}

    def osascripts(self):
        return [c for c in self.started if "osascript" in " ".join(c)]


class TestWhetherITerm2IsInUse(NoSubprocess):
    """In use (D14): an iTerm2 app of ours runs, or ccwho's hotkey profile is
    installed. Else "not running" when it is installed, or "not installed" -
    read from ps, the disk and Spotlight, never by asking it: an Apple Event
    would start it."""

    def use(self, *rows):
        return setup.iterm_use(home=self.home, procs=procs_table(*rows))

    def test_it_runs(self):
        self.assertEqual(self.use((100, "??", ME, "iTerm2")), "in use")

    def test_another_user_s_iterm2_is_not_ours(self):
        self.assertEqual(self.use((100, "??", ME + 1, "iTerm2")), "not installed")

    def test_ccwho_s_hotkey_profile_with_iterm2_closed(self):
        self.mdfind = "/Applications/iTerm.app\n"          # installed: only not running
        path = setup.profile_path(self.home)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as fh:
            json.dump(setup.hotkey_profile("ccwho"), fh)
        self.assertEqual(self.use((1, "??", 0, "launchd")), "in use")

    def test_a_profile_file_of_any_shape_that_is_not_ours(self):
        # iTerm2's folder: anything may be in it, and doctor must still run
        path = setup.profile_path(self.home)
        os.makedirs(os.path.dirname(path))
        for body in ("[]", '"x"', '{"Profiles": null}', '{"Profiles": ["x"]}', "{"):
            with open(path, "w") as fh:
                fh.write(body)
            self.assertEqual(self.use((1, "??", 0, "launchd")), "not installed", body)
            self.assertFalse(setup.hotkey_installed(self.home), body)

    def test_a_search_that_failed_is_not_not_installed(self):
        # Spotlight could not answer: it may be there - "start it", not
        # "install it" (review 2 of slices 4-5)
        self.mdfind_rc = 1
        self.assertEqual(self.use((1, "??", 0, "launchd")), "not running")

    def test_a_hotkey_profile_left_behind(self):
        # iTerm2 removed, ccwho's profile still in its folder: not in use, and
        # the note says what to remove
        path = setup.profile_path(self.home)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as fh:
            json.dump(setup.hotkey_profile("ccwho"), fh)
        self.assertEqual(self.use((1, "??", 0, "launchd")), "profile left")
        note = setup.ITERM2_UNUSED["profile left"]
        self.assertIn("DynamicProfiles/ccwho.json", note)
        self.assertIn("remove", note)

    def test_installed_but_closed_with_no_hotkey(self):
        self.mdfind = "/Applications/iTerm.app\n"
        self.assertEqual(self.use((1, "??", 0, "launchd")), "not running")

    def test_not_installed(self):
        self.assertEqual(self.use((1, "??", 0, "launchd")), "not installed")

    def test_a_process_list_that_could_not_be_read_keeps_today_s_checks(self):
        # they say what is wrong (no-table); a guess of "not used" would hide it
        self.assertEqual(setup.iterm_use(home=self.home, procs=""), "in use")

    def test_nothing_is_asked(self):
        for rows in ([(100, "??", ME, "iTerm2")], [(1, "??", 0, "launchd")]):
            self.use(*rows)
        self.mdfind = "/Applications/iTerm.app\n"
        self.use((1, "??", 0, "launchd"))
        self.assertEqual(self.osascripts(), [])
        self.assertTrue(self.started, "the control: Spotlight was asked")


class TestITerm2StepsApplyOnlyWhenItIsInUse(unittest.TestCase):
    """D10, D14: the iTerm2 steps - iTerm2 scriptable, hotkey, hotkey reach, the
    status hook - pass with a note naming the next step while iTerm2 is not in
    use, and setup plans nothing for them."""

    ITERM2_STEPS = ("iterm2", "hotkey reach", "iTerm2 status hook")
    INSTALL = ("not used: iTerm2 is not installed - install iTerm2 and start it, then run"
               " `ccwho setup` to add the hotkey")
    START = "not used: iTerm2 is not running and has no ccwho hotkey - start it, then run `ccwho setup`"

    def unused(self, use):
        # what gather leaves when it does not look at iTerm2
        return facts(iterm_use=use, iterm_ok=None, cc_status_hook=False, accessibility=None,
                     secure_input=None, uv="/x/uv", hotkey_installed=False)

    def doctor(self, use):
        results = setup.doctor_checks(self.unused(use))
        self.assertEqual(setup.doctor_verdict(results), 0, [r for r in results if not r["ok"]])
        return by_name(results)

    def test_not_installed(self):
        # each row names the step that puts it in use (review of slices 4-5)
        checks = self.doctor("not installed")
        for name in self.ITERM2_STEPS:
            self.assertTrue(checks[name]["ok"], name)
            self.assertEqual(checks[name]["detail"], self.INSTALL, name)

    def test_installed_but_not_in_use(self):
        checks = self.doctor("not running")
        for name in self.ITERM2_STEPS:
            self.assertEqual(checks[name]["detail"], self.START, name)

    def test_in_use_keeps_today_s_checks(self):                          # control
        checks = by_name(setup.doctor_checks(facts(iterm_use="in use", iterm_ok=False,
                                                   cc_status_hook=False)))
        self.assertFalse(checks["iterm2"]["ok"])
        self.assertIn("Automation", checks["iterm2"]["fix"])
        self.assertFalse(checks["iTerm2 status hook"]["ok"])

    def test_a_fact_from_before_is_in_use(self):                         # control
        self.assertEqual(by_name(setup.doctor_checks(facts(iterm_ok=False)))["iterm2"]["ok"], False)

    def test_setup_plans_nothing_for_it(self):
        for use, note in (("not installed", self.INSTALL), ("not running", self.START)):
            steps = {s["name"]: s for s in setup.setup_plan(self.unused(use))}
            for name in ("hotkey", "hotkey reach", "iTerm2 status hook"):
                self.assertFalse(steps[name]["todo"], (use, name))
                self.assertEqual(setup.step_mark(steps[name]), "ok  ", (use, name))
                self.assertEqual(steps[name]["detail"], note, (use, name))

    def test_setup_in_use_still_plans_the_hotkey(self):                  # control
        steps = {s["name"]: s for s in setup.setup_plan(
            facts(iterm_use="in use", uv="/x/uv", hotkey_installed=False, accessibility=False))}
        self.assertTrue(steps["hotkey"]["todo"])
        self.assertTrue(steps["hotkey reach"]["todo"])


class TestDoctorSaysWhatTerminalAppLastAnswered(unittest.TestCase):
    """D15, by the list's own asks: the list asks Terminal.app for tab names
    only while a session runs in one of its tabs (D7), and its gate records
    what each ask came to (terms.gate_says). doctor reads that and asks
    nothing: the first Apple Event to an app shows macOS's prompt (review of
    slices 4-5: doctor, and setup with it, used to ask Terminal.app)."""

    def row(self, says, age=600.0, retry_in=None):
        return by_name(setup.doctor_checks(facts(terminal_says=says, terminal_age=age,
                                                 terminal_retry_in=retry_in))).get("Terminal.app")

    def test_stuck_says_when_it_asks_again(self):
        # the gate asks a stuck app again after a wait (terms.STUCK_RETRY)
        detail = self.row("stuck", retry_in=420.0)["detail"]
        self.assertIn("timed out - ccwho asks it again in 7m, while a session runs in one of"
                      " its tabs", detail)
        self.assertNotIn("stopped asking", detail)

    def test_stuck_with_its_wait_over_says_what_asks_again(self):
        # the list asks it only while a session runs in one of its tabs (D7) -
        # never "in 0s" (review 1)
        for retry_in in (0.0, 0.4):
            detail = self.row("stuck", retry_in=retry_in)["detail"]
            self.assertIn("timed out - the list asks again while a session runs in one of its"
                          " tabs", detail, retry_in)
            self.assertNotIn("0s", detail)
            self.assertNotIn("stopped asking", detail)

    def test_stuck_with_no_time_yet_names_a_wait(self):
        # not settled yet, or a gate file from before retries: the next ask
        # starts a wait, it does not go out (review 3)
        detail = self.row("stuck")["detail"]
        self.assertIn("timed out - ccwho asks it again after a wait, while a session runs in"
                      " one of its tabs", detail)
        self.assertNotIn("the list asks again", detail)

    # each row says it is the list's last ask, how long ago, and what asks
    # again (review 2 of slices 4-5: a refusal outlived the fix, unexplained)
    def test_every_row_says_whose_ask_and_when(self):
        for says in ("answered", "failed", "refused", "slow", "stuck"):
            row = self.row(says)
            self.assertIn("the list's last ask", row["detail"], says)
            self.assertIn("10m ago", row["detail"], says)

    def test_what_asks_again(self):
        for says in ("failed", "refused"):
            row = self.row(says)
            self.assertIn("while a session runs in one of its tabs", row["detail"] + row["fix"], says)

    def test_the_prompt_names_no_app_it_cannot_know(self):
        detail = self.row("slow")["detail"]
        self.assertIn("whether an app may control Terminal", detail)

    def test_never_asked_is_no_row(self):
        self.assertIsNone(self.row(None))

    def test_an_iterm2_user_s_doctor_is_as_before(self):                  # control
        names = [c["name"] for c in setup.doctor_checks(facts())]
        self.assertEqual(names[:8], ["claude", "session files", "iterm2", "ccwho:// handler",
                                     "autosave job", "autosave freshness", "hotkey reach",
                                     "iTerm2 status hook"])
        self.assertNotIn("Terminal.app", names)

    def test_answered(self):
        self.assertTrue(self.row("answered")["ok"])

    def test_another_error_is_asked_again(self):
        self.assertTrue(self.row("failed")["ok"])

    def test_refused_says_where_to_allow_it(self):
        row = self.row("refused")
        self.assertFalse(row["ok"])
        self.assertIn("Privacy & Security > Automation", row["fix"])
        self.assertIn("Terminal", row["fix"])

    def test_a_prompt_may_be_waiting(self):
        row = self.row("slow")
        self.assertFalse(row["ok"])
        self.assertIn("prompt", row["detail"])
        self.assertNotIn("Automation", row["fix"])

    def test_a_restart_is_said_with_what_it_costs(self):
        for says in ("slow", "stuck"):
            fix = self.row(says)["fix"]
            self.assertIn("ccwho save", fix, says)
            self.assertIn("ends every session in its tabs", fix, says)


class TestGatherReadsTerminalAppsGate(unittest.TestCase):
    def test_it_reads_the_gate_of_terminal_app(self):
        seen = []
        terms = setup.engine.terms
        testkit.patch(self, terms, "gate_says", lambda app, procs=None: seen.append(app) or "refused")
        testkit.patch(self, terms, "gate_when", lambda app: seen.append(app) or time.time() - 120)
        testkit.patch(self, terms, "gate_retry_at", lambda app: seen.append(app) or time.time() + 420)
        got = setup.terminal_facts()
        self.assertEqual(got["terminal_says"], "refused")
        self.assertTrue(115 < got["terminal_age"] < 200, got)
        self.assertTrue(400 < got["terminal_retry_in"] <= 420, got)
        self.assertEqual(seen, [terms.TERMINAL] * 3)

    def test_no_retry_time_is_none(self):                                 # control
        terms = setup.engine.terms
        testkit.patch(self, terms, "gate_says", lambda app, procs=None: "stuck")
        testkit.patch(self, terms, "gate_when", lambda app: None)
        testkit.patch(self, terms, "gate_retry_at", lambda app: None)
        self.assertIsNone(setup.terminal_facts()["terminal_retry_in"])


class TestTheHotkeysReachIsCheckedInITerm2(unittest.TestCase):
    """Accessibility is kept per app: only in an iTerm2 window can ccwho see
    iTerm2's (review 2 of slices 4-5: from Terminal.app it saw Terminal.app's)."""

    def test_elsewhere_it_is_not_checked(self):
        reach = setup.hotkey_reach(facts(iterm_host=False, accessibility=None))
        self.assertTrue(reach["ok"])
        self.assertIn("not checked from here", reach["detail"])
        self.assertIn("iTerm2 window", reach["detail"])
        self.assertIn("not in tmux", reach["detail"])         # tmux may belong to another app

    def test_in_iterm2_it_is(self):                                             # control
        reach = setup.hotkey_reach(facts(iterm_host=True, accessibility=True))
        self.assertEqual(reach["detail"], "the hotkey can reach you from any app")
