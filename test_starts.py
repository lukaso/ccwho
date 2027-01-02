"""The account a session should run on, and the word that starts it there
(ccwho_starts): what changes the record, what teaches a word, what is kept.

`workclaude` and `deskbot` are made-up launchers: shell functions of a person's
own. deskbot picks its own session."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

import ccwho_starts as starts

A = "a1b2c3d4-1111-4222-8333-444455556666"
B = "b1b2c3d4-1111-4222-8333-444455556666"
C = "c1b2c3d4-1111-4222-8333-444455556666"
HOME = {"token_fp": "", "config_dir": ""}
WORK = {"token_fp": "f" * 16, "config_dir": ""}
SIDE = {"token_fp": "e" * 16, "config_dir": ""}
T = 1_800_000_000


def hist(*lines):
    """A history, as read: (seconds after T, line) pairs."""
    return starts.History([(T + at, text) for at, text in lines])


def proc(at=0, auth=HOME, args="claude", pid=100):
    return {"pid": pid, "start": T + at, "auth": auth, "args": args, "terminal": True}


PROVEN = (-9000, f"workclaude --resume {B}")


def look(sid, rec, p, h, **kw):
    """One scan of one session."""
    got = starts.scan({sid: rec} if rec else {}, {sid: p}, h, now=T + 10_000, **kw)
    return got.get(sid)


class TestASessionGoesOnInAnothersProcess(unittest.TestCase):
    """/resume inside a running claude: the line that started the process said
    nothing of the session it now holds."""

    def test_it_keeps_its_own_account_and_word(self):
        h = hist(PROVEN, (0, f"workclaude --resume {A}"))
        p = proc(1, WORK, f"claude --resume {A}", pid=100)
        recs = starts.scan({}, {A: p}, h, now=T + 10)
        self.assertEqual(recs[A]["word"], "workclaude")                     # control
        recs[B] = starts._record(proc(-500, HOME, pid=90), HOME, "claude", tied=True)
        got = starts.scan(recs, {B: p}, h, now=T + 20)[B]
        self.assertEqual((got["auth"], got["word"]), (HOME, "claude"))
        self.assertTrue(starts.moved(got, WORK))


class TestWhatALineSays(unittest.TestCase):
    def one(self, text):
        return starts.parse_line(text)

    def test_the_two_forms_are_clear(self):
        for text, word, opts, sid in (
                (f"workclaude --resume {A}", "workclaude", [], A),
                (f"workclaude -r {A}", "workclaude", [], A),
                (f"workclaude --resume={A}", "workclaude", [], A),
                (f"cd /p/q && workclaude --resume {A}", "workclaude", [], A),
                (f"cd '/p q' && workclaude --permission-mode plan --resume {A} --model=opus",
                 "workclaude", ["--permission-mode", "plan", "--model", "opus"], A),
                ("workclaude", "workclaude", [], ""),
                ("cd /p && workclaude --effort high", "workclaude", ["--effort", "high"], "")):
            with self.subTest(text):
                got = self.one(text)
                self.assertEqual((got["kind"], got["word"], got["opts"], got["resume"]),
                                 ("clear", word, opts, sid))

    def test_a_plain_claude_is_plain_whatever_else_it_takes(self):
        for text in (f"claude --resume {A}", f"cd /p && claude --resume {A}",
                     f"claude --dangerously-skip-permissions --resume {A}",
                     f"/opt/homebrew/bin/claude --resume {A}", f"caffeinate -i claude --resume {A}",
                     f"MAX_THINKING_TOKENS=9 claude --resume {A}", f"claude --resume {A} | tee x",
                     f"source env.sh && claude --resume {A}"):
            with self.subTest(text):
                got = self.one(text)
                self.assertEqual((got["kind"], got["resume"]), ("plain", A))
        self.assertEqual(self.one("claude")["kind"], "plain")

    def test_a_line_that_may_reach_another_account_is_not_clear(self):
        for text in (f"acct work --resume {A}", f"workclaude --verbose --resume {A}",
                     f"cc --resume {A}",            # a program of the Mac's, or your alias
                     f"CLAUDE_CODE_OAUTH_TOKEN=sk-x claude --resume {A}",
                     f"export CLAUDE_CODE_OAUTH_TOKEN=sk-x && claude --resume {A}",
                     f"FOO=1 workclaude --resume {A}", f"workclaude --resume {A} | tee x",
                     f"workclaude --resume {A}; ls", f"$(which workclaude) --resume {A}",
                     f"~/bin/workclaude --resume {A}", f"npx thing --resume {A}",
                     f"workclaude --resume {A} --resume {B}"):
            with self.subTest(text):
                got = self.one(text)
                self.assertEqual(got and got["kind"], "unclear")

    def test_a_line_that_only_mentions_the_id_says_nothing(self):
        for text in (f"grep -r {A}", f"ccwho open {A}", f"cat {A}.jsonl", "", "ls -la",
                     f"echo 'workclaude --resume {A}' | pbcopy", "workclaude --resume 'x",
                     f"git log --resume-x {A}"):
            with self.subTest(text):
                self.assertIsNone(self.one(text))

    def test_the_config_dir_in_front_is_kept_to_compare(self):
        got = self.one(f"cd /p && CLAUDE_CONFIG_DIR=/c/d workclaude --resume {A}")
        self.assertEqual((got["kind"], got["conf"]), ("clear", "/c/d"))
        self.assertEqual(self.one(f"CLAUDE_CONFIG_DIR=/c/d claude --resume {A}")["kind"], "plain")

    def test_a_value_that_is_no_option_word_is_not_clear(self):
        self.assertEqual(self.one(f"workclaude --model '$(x)' --resume {A}")["kind"], "unclear")
        self.assertEqual(self.one(f"workclaude --model 'opus[1m]' --resume {A}")["opts"],
                         ["--model", "opus[1m]"])


class TestTheHistoryFile(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.p = os.path.join(self.d, "h")

    def put(self, data):
        with open(self.p, "wb") as fh:
            fh.write(data)
        return starts.read_history(self.p)

    def test_zsh_with_times(self):
        h = self.put(f": {T}:0;workclaude --resume {A}\n: {T + 5}:3;claude\n".encode())
        self.assertEqual([(t, p["word"]) for t, p in h.resumes[A]], [(T, "workclaude")])
        self.assertEqual(h.proven, {"workclaude"})

    def test_a_line_over_several_rows_is_one_line(self):
        h = self.put(f": {T}:0;cd /p && \\\nworkclaude --resume {A}\n: {T + 9}:0;ls\n".encode())
        self.assertEqual(h.resumes[A][0][1]["word"], "workclaude")

    def test_zsh_escapes_its_bytes(self):
        # zsh writes a byte of 0x83-0xa2 as 0x83 and the byte ^ 0x20
        raw = "cd /p/né && ".encode()
        raw = b"".join(bytes([0x83, b ^ 0x20]) if 0x83 <= b <= 0xa2 else bytes([b]) for b in raw)
        h = self.put(f": {T}:0;".encode() + raw + f"workclaude --resume {A}\n".encode())
        self.assertEqual(h.resumes[A][0][1]["word"], "workclaude")

    def test_no_times_is_no_history(self):
        self.assertIsNone(self.put(f"workclaude --resume {A}\n".encode()))
        self.assertIsNone(starts.read_history(self.p + "gone"))
        self.assertIsNone(self.put(b""))

    def test_fish(self):
        h = self.put(f"- cmd: workclaude --resume {A}\n  when: {T}\n  paths:\n    - x\n"
                     f"- cmd: ls\n  when: {T + 1}\n".encode())
        self.assertEqual(h.resumes[A][0], (T, starts.parse_line(f"workclaude --resume {A}")))

    def test_only_the_end_of_a_long_file_is_read(self):
        old = f": {T}:0;workclaude --resume {A}\n".encode()
        new = f": {T + 9}:0;workclaude --resume {B}\n".encode()
        with open(self.p, "wb") as fh:
            fh.write(old + b": 1:0;x\n" * 50 + new)
        h = starts.read_history(self.p, limit=200)
        self.assertEqual((A in h.resumes, B in h.resumes), (False, True))

    def test_nothing_of_a_line_is_kept_but_words(self):
        h = self.put(f": {T}:0;TOKEN=sk-secret workclaude --resume {A}\n"
                     f": {T}:0;curl -H sk-secret\n: {T}:0;sk-secret\n".encode())
        kept = repr((h.resumes, h.proven))
        self.assertNotIn("sk-secret", kept)

    def test_a_long_line_is_not_taken_apart(self):
        pasted = "claude '" + "x y " * 50_000 + "'"
        real, longest = starts.shlex.shlex, [0]

        def lex(text, **kw):
            longest[0] = max(longest[0], len(text))
            return real(text, **kw)
        with mock.patch.object(starts.shlex, "shlex", lex):
            for cut in (pasted, "claude 'x y'"):        # the same answer, long or short
                self.assertEqual(starts.parse_line(cut)["kind"], "plain")
                self.assertEqual(starts.parse_line(f"claude --resume {A} " + cut)["resume"], A)
                self.assertEqual(starts.parse_line(f"acct --resume {A} " + cut)["kind"], "unclear")
                self.assertEqual(starts.parse_line(f"FOO=1 {cut} --resume {A}")["resume"], A)
                self.assertIsNone(starts.parse_line("echo " + cut))
                said = cut[:-1] + f' it\\"s claude --resume {A} '
                self.assertIsNone(starts.parse_line('gh issue create --body "' + said.replace("'", "") + '"'))
            self.assertIsNone(starts.parse_line("claude " + "x y " * 50_000))
            self.assertLessEqual(longest[0], starts.LONGEST_LINE)
            starts.parse_line(f"workclaude --model 'opus' --resume {A}")
            self.assertGreater(longest[0], 0)                                # control

    def test_a_line_of_plain_words_needs_no_shell_rules(self):
        with mock.patch.object(starts.shlex, "shlex", side_effect=AssertionError):
            self.assertEqual(starts.parse_line(f"cd ~/p/q && workclaude --resume {A}")["word"], "workclaude")
            self.assertEqual(starts.parse_line("workclaude")["word"], "workclaude")

    def test_a_line_typed_many_times_is_read_once(self):
        with mock.patch.object(starts, "parse_line", wraps=starts.parse_line) as parse:
            h = hist(*[(i, "workclaude") for i in range(50)], (60, f"workclaude --resume {A}"))
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(len(h.at(T + 3)), 1)
        self.assertNotIn("workclaude --resume", str(vars(h)))           # no line is kept

    def test_which_file(self):
        def have(*names):
            return lambda p: p in names
        f = starts.history_file
        self.assertEqual(f({"HISTFILE": "/h/x"}, "/u", "/bin/zsh", have("/h/x", "/u/.zsh_history")), "/h/x")
        self.assertEqual(f({"ZDOTDIR": "/z"}, "/u", "/bin/zsh",
                           have("/z/.zsh_history", "/u/.zsh_history")), "/z/.zsh_history")
        self.assertEqual(f({}, "/u", "/bin/zsh", have("/u/.histfile")), "/u/.histfile")
        self.assertEqual(f({}, "/u", "/opt/homebrew/bin/fish",
                           have("/u/.zsh_history", "/u/.local/share/fish/fish_history")),
                         "/u/.local/share/fish/fish_history")
        self.assertIsNone(f({}, "/u", "/bin/bash", have("/u/.zsh_history")))
        self.assertIsNone(f({}, "/u", "/bin/zsh", have()))


class TestWhatChangesTheRecord(unittest.TestCase):
    """Part A's table, a row at a time."""

    def rec(self, auth=WORK, word="workclaude", **kw):
        return dict({"auth": auth, "word": word, "opts": [], "own": False, "by": "line",
                     "pid": 1, "start": T - 50_000, "tied": True}, **kw)

    def test_first_sight_with_no_line(self):
        got = look(A, None, proc(auth=WORK), hist())
        self.assertEqual((got["auth"], got["word"]), (WORK, ""))

    def test_a_clear_line_that_started_it(self):
        p = proc(auth=WORK, args=f"claude --resume {A}")
        got = look(A, None, p, hist((0, f"workclaude --permission-mode plan --resume {A}")))
        self.assertEqual((got["auth"], got["word"], got["opts"]),
                         (WORK, "workclaude", ["--permission-mode", "plan"]))
        # and it moves a session that was on another account: the person's choice
        got = look(A, self.rec(SIDE, "sideclaude"), p, hist((0, f"workclaude --resume {A}")))
        self.assertEqual((got["auth"], got["word"]), (WORK, "workclaude"))

    def test_a_line_that_is_not_clear(self):
        p = proc(auth=SIDE, args=f"claude --resume {A}")
        got = look(A, self.rec(), p, hist((0, f"acct side --resume {A}")))
        self.assertEqual((got["auth"], got["word"]), (SIDE, ""))

    def test_a_config_dir_typed_in_front_is_the_persons_choice(self):
        side = {"token_fp": "", "config_dir": "/c"}
        p = proc(auth=side, args=f"claude --resume {A}")
        got = look(A, self.rec(), p, hist((0, f"CLAUDE_CONFIG_DIR=/c claude --resume {A}")))
        self.assertEqual((got["auth"], got["word"]), (side, ""))
        # the record's own dir in front is what ccwho types: no change
        rec = self.rec(side, "workclaude")
        got = look(A, rec, p, hist((0, f"CLAUDE_CONFIG_DIR=/c claude --resume {A}")))
        self.assertEqual((got["auth"], got["word"]), (side, "workclaude"))

    def test_a_plain_claude_changes_nothing(self):
        p = proc(auth=HOME, args=f"claude --resume {A}")
        for line in (f"claude --resume {A}", f"cd /p && claude --resume {A}"):
            got = look(A, self.rec(), p, hist((0, line)))
            self.assertEqual((got["auth"], got["word"]), (WORK, "workclaude"), line)
            self.assertTrue(starts.moved(got, HOME))

    def test_a_process_no_line_started_changes_nothing(self):
        p = proc(auth=HOME, args=f"claude --resume {A}")
        got = look(A, self.rec(), p, hist((-5000, f"workclaude --resume {A}")))
        self.assertEqual((got["auth"], got["word"], got["pid"]), (WORK, "workclaude", 100))

    def test_keep_takes_the_present_account(self):
        got = starts.keep(self.rec(), proc(auth=HOME))
        self.assertEqual((got["auth"], got["word"]), (HOME, "claude"))
        got = starts.keep(self.rec(), proc(auth=SIDE))
        self.assertEqual((got["auth"], got["word"]), (SIDE, ""))
        # and the next scan, with the same process, does not take it back
        again = look(A, got, proc(auth=SIDE, args=f"claude --resume {A}"),
                     hist((-5000, f"workclaude --resume {A}")))
        self.assertEqual(again["auth"], SIDE)

    def test_clear_gives_the_new_id_the_same_record(self):
        p = proc(auth=WORK, args=f"claude --resume {A}")
        recs = starts.scan({}, {A: p}, hist((0, f"workclaude --resume {A}")), now=T)
        got = starts.scan(recs, {B: p}, hist((0, f"workclaude --resume {A}")), now=T)
        self.assertEqual((got[B]["auth"], got[B]["word"]), (WORK, "workclaude"))
        self.assertIn(A, got)

    def test_clear_does_not_copy_a_launcher_that_picks_its_own_session(self):
        p = proc(auth=WORK, args="claude --resume desk")
        h = hist((0, "deskbot"))
        recs = starts.scan({}, {A: p}, h, now=T)
        self.assertEqual((recs[A]["word"], recs[A]["own"]), ("deskbot", True))
        got = starts.scan(recs, {B: p}, h, now=T)
        self.assertEqual((got[B]["auth"], got[B]["word"], got[B]["own"]), (WORK, "", False))

    def test_an_account_that_cannot_be_read_decides_nothing(self):
        p = proc(auth=None, args=f"claude --resume {A}")
        self.assertIsNone(look(A, None, p, hist()))
        rec = self.rec()
        self.assertEqual(look(A, rec, p, hist((0, f"sideclaude --resume {A}"))), rec)
        self.assertFalse(starts.moved(rec, None))

    def test_a_mark_outlasts_many_scans_and_a_second_restart(self):
        recs = {A: self.rec()}
        for n in range(21):
            recs = starts.scan(recs, {A: proc(0, HOME, f"claude --resume {A}")}, hist(), now=T + n)
        recs = starts.scan(recs, {A: proc(9000, HOME, f"claude --resume {A}", pid=7)}, hist(),
                           now=T + 9000)
        self.assertTrue(starts.moved(recs[A], HOME))
        recs = starts.scan(recs, {A: proc(9500, WORK, f"claude --resume {A}", pid=8)}, hist(),
                           now=T + 9500)
        self.assertFalse(starts.moved(recs[A], WORK))

    def test_a_token_wins_over_the_config_dir(self):
        self.assertFalse(starts.moved(self.rec(), dict(WORK, config_dir="/c")))
        self.assertTrue(starts.moved(self.rec(HOME, "claude"), {"token_fp": "", "config_dir": "/c"}))

    def test_a_plain_claude_on_a_token_account_proves_nothing(self):
        # the token may have been exported by hand, in that one terminal
        got = look(A, None, proc(auth=WORK), hist((0, "claude")))
        self.assertEqual((got["auth"], got["word"]), (WORK, ""))
        got = look(A, self.rec(word=""), proc(auth=WORK, args=f"claude --resume {A}"),
                   hist((0, f"claude --resume {A}")))
        self.assertEqual(got["word"], "")
        self.assertEqual(starts.why_held(got), "word")

    def test_a_shell_in_another_terminal_with_that_token_does(self):
        for h in (None, hist((0, "claude"))):
            p = proc(auth=WORK)
            got = look(A, None, dict(p, apart=True), h, shell_fp=WORK["token_fp"])
            self.assertEqual(got["word"], "claude")
            # seen first by the autosave job, which has no such shell
            first = look(A, None, p, h)
            self.assertEqual(look(A, first, dict(p, apart=True), h, shell_fp=WORK["token_fp"])["word"],
                             "claude")
            for same in (p, dict(p, apart=False)):                          # the same terminal
                self.assertEqual(look(A, None, same, h, shell_fp=WORK["token_fp"])["word"], "")

    def test_a_claude_that_came_back_elsewhere_is_no_word_for_a_token(self):
        for h in (None, hist((0, f"claude --resume {A}")), hist((-9, "ls -r"))):
            got = look(A, self.rec(word="claude"), proc(auth=HOME, args=f"claude --resume {A}"), h,
                       restarts=(T,))
            self.assertEqual((got["auth"], got["word"]), (WORK, ""))
            self.assertTrue(starts.moved(got, HOME))

    def test_another_token_is_marked_also_after_a_plain_claude(self):
        # a token made new looks the same as a second account: say it, and ask
        h = hist((0, f"claude --resume {A}"))
        p = dict(proc(auth=SIDE, args=f"claude --resume {A}"), apart=True)
        for word in ("", "claude", "workclaude"):
            for history in (h, None):
                got = look(A, self.rec(word=word), p, history, shell_fp=SIDE["token_fp"], restarts=(T,))
                self.assertEqual(got["auth"], WORK, word)
                self.assertTrue(starts.moved(got, SIDE))


class TestWithNoHistory(unittest.TestCase):
    def rec(self, auth=WORK):
        return {"auth": auth, "word": "workclaude", "opts": [], "own": False, "by": "line",
                "pid": 1, "start": T - 50_000, "tied": True}

    def test_after_a_restart_it_is_compared(self):
        p = proc(60, HOME, f"claude --resume {A}")
        for up in ((T,), (None, T), (T - 99999, T)):
            got = look(A, self.rec(), p, None, restarts=up)
            self.assertEqual(got["auth"], WORK, up)
            self.assertTrue(starts.moved(got, HOME))

    def test_long_after_it_is_the_persons_choice(self):
        p = proc(starts.RESTART_WINDOW + 1, SIDE, f"claude --resume {A}")
        got = look(A, self.rec(), p, None, restarts=(T,))
        self.assertEqual((got["auth"], got["word"]), (SIDE, ""))

    def test_the_same_account_keeps_its_word(self):
        p = proc(99_999, WORK, f"claude --resume {A}")
        self.assertEqual(look(A, self.rec(), p, None, restarts=(T,))["word"], "workclaude")


class TestWhatTeachesAWord(unittest.TestCase):
    def test_a_new_session_needs_a_proven_word(self):
        p = proc(auth=WORK)
        self.assertEqual(look(A, None, p, hist(PROVEN, (0, "workclaude")))["word"], "workclaude")
        self.assertEqual(look(A, None, p, hist((0, "workclaude")))["word"], "")
        self.assertEqual(look(A, None, p, hist(PROVEN, (-1, "workclaude")))["word"], "workclaude")
        self.assertEqual(look(A, None, p, hist(PROVEN, (-2, "workclaude")))["word"], "")
        self.assertEqual(look(A, None, p, hist(PROVEN, (1, "workclaude")))["word"], "")

    def test_it_is_learned_once_the_word_is_proven(self):
        p = proc(auth=WORK)
        rec = look(A, None, p, hist((0, "workclaude")))
        got = look(A, rec, p, hist((0, "workclaude"), (500, f"workclaude --resume {B}")))
        self.assertEqual(got["word"], "workclaude")

    def test_a_program_in_the_same_second_is_no_launcher(self):
        for word in ("tmux", "ls", "vim"):
            self.assertEqual(look(A, None, proc(auth=WORK), hist((0, word)))["word"], "")
            got = look(A, None, proc(auth=WORK, args=f"claude --resume {A}"), hist((0, "ls")))
            self.assertEqual(got["word"], "")

    def test_two_lines_that_fit_equally_are_not_known(self):
        h = hist(PROVEN, (-8000, f"sideclaude --resume {B}"), (0, "workclaude"), (0, "sideclaude"))
        self.assertEqual(look(A, None, proc(auth=WORK), h)["word"], "")
        # the one in the same second fits better than one a second before
        h = hist(PROVEN, (-8000, f"sideclaude --resume {B}"), (-1, "sideclaude"), (0, "workclaude"))
        self.assertEqual(look(A, None, proc(auth=WORK), h)["word"], "workclaude")

    def test_two_new_sessions_and_one_line_are_not_known(self):
        h = hist(PROVEN, (0, "workclaude"))
        got = starts.scan({}, {A: proc(auth=WORK), B: proc(auth=HOME, pid=101)}, h, now=T)
        self.assertEqual((got[A]["word"], got[B]["word"]), ("", ""))
        # one a program runs is not at a shell: it takes no line
        b = dict(proc(auth=HOME, pid=101), terminal=False)
        got = starts.scan({}, {A: proc(auth=WORK), B: b}, h, now=T)
        self.assertEqual(got[A]["word"], "workclaude")

    def test_another_sessions_line_never_fits(self):
        h = hist((0, f"workclaude --resume {B}"))
        self.assertEqual(look(A, None, proc(auth=WORK, args=f"claude --resume {A}"), h)["word"], "")
        self.assertEqual(look(A, None, proc(auth=WORK), h)["word"], "")

    def test_the_process_must_agree(self):
        # a new session's process, and a line that names this one: it did not start it
        h = hist((0, f"workclaude --resume {A}"))
        got = look(A, self_rec(), proc(auth=HOME), h)
        self.assertEqual(got["auth"], SIDE)

    def test_a_slow_launcher(self):
        p = proc(10, WORK, f"claude --resume {A}")
        self.assertEqual(look(A, None, p, hist((0, f"workclaude --resume {A}")))["word"], "workclaude")
        p = proc(61, WORK, f"claude --resume {A}")
        got = look(A, self_rec(), p, hist((0, f"workclaude --resume {A}")))
        self.assertEqual(got["word"], "sideclaude")
        # a later line for it is the one that counts
        p = proc(10, HOME, f"claude --resume {A}")
        got = look(A, self_rec(), p, hist((0, f"workclaude --resume {A}"), (9, f"claude --resume {A}")))
        self.assertEqual(got["auth"], SIDE)

    def test_a_later_line_elsewhere_changes_nothing(self):
        p = proc(0, WORK, f"claude --resume {A}")
        h = hist((0, f"workclaude --resume {A}"), (400, f"sideclaude --resume {A}"))
        rec = look(A, None, p, h)
        self.assertEqual(rec["word"], "workclaude")
        self.assertEqual(look(A, rec, p, h)["word"], "workclaude")

    def test_a_line_written_late_is_still_learned(self):
        p = proc(0, WORK, f"claude --resume {A}")
        rec = look(A, None, p, hist())
        self.assertEqual(rec["word"], "")
        self.assertEqual(look(A, rec, p, hist((0, f"workclaude --resume {A}")))["word"], "workclaude")

    def test_another_config_dir_in_front_is_not_clear(self):
        p = proc(0, {"token_fp": "", "config_dir": "/c/d"}, f"claude --resume {A}")
        ok = look(A, None, p, hist((0, f"CLAUDE_CONFIG_DIR=/c/d workclaude --resume {A}")))
        self.assertEqual(ok["word"], "workclaude")
        no = look(A, None, p, hist((0, f"CLAUDE_CONFIG_DIR=/c/e workclaude --resume {A}")))
        self.assertEqual(no["word"], "")

    def test_a_launcher_that_picks_its_own_session(self):
        p = proc(0, WORK, f"claude --mcp-config /x --resume {A}")
        got = look(A, None, p, hist((0, "deskbot")))
        self.assertEqual((got["word"], got["own"], got["auth"]), ("deskbot", True, WORK))
        # never over a word that was proven: another pane may have typed this line
        got = look(A, self_rec(), dict(p, auth=HOME), hist((0, "deskbot")))
        self.assertEqual((got["word"], got["auth"]), ("sideclaude", SIDE))
        # nor one that takes --resume: it would have named the session
        got = look(A, None, p, hist(PROVEN, (0, "workclaude")))
        self.assertEqual(got["word"], "")


def self_rec():
    return {"auth": SIDE, "word": "sideclaude", "opts": [], "own": False, "by": "line",
            "pid": 1, "start": T - 50_000, "tied": True}


class TestAnAliasInTheSameSecond(unittest.TestCase):
    def test_it_is_not_what_started_a_plain_resume(self):
        # Rex and iTerm2 type exactly this; `gs` is an alias typed elsewhere
        h = hist((0, "gs"))
        got = look(A, None, proc(1, HOME, f"claude --resume {A}"), h)
        self.assertEqual((got["word"], got["own"]), ("", False))
        for args in ("claude --resume desk", f"claude --mcp-config x --resume {A}"):  # control
            self.assertTrue(look(A, None, proc(1, WORK, args), h)["own"], args)


class TestTheFirstLook(unittest.TestCase):
    """A session ccwho sees for the first time after Rex or iTerm2 started it."""
    P = proc(0, HOME, f"claude --resume {A}")

    def scan(self, h, readings=(), p=None, others=True):
        procs = {A: p or self.P}
        if others:
            procs[B] = proc(-9000, WORK, f"claude --resume {B}", pid=101)
        return starts.scan({}, procs, h, now=T + 5, spent={A: set(readings)},
                           account_id=lambda a: "token:" + a["token_fp"])[A]

    def test_a_confirmed_word_marks_it_at_once(self):
        got = self.scan(hist(PROVEN, (-7000, f"workclaude --resume {A}")), ["token:" + "f" * 16])
        self.assertEqual((got["auth"], got["word"]), (WORK, "workclaude"))
        self.assertTrue(starts.moved(got, HOME))

    def test_also_when_a_plain_line_restored_it(self):
        got = self.scan(hist(PROVEN, (-7000, f"workclaude --resume {A}"), (0, f"claude --resume {A}")),
                        ["token:" + "f" * 16])
        self.assertEqual(got["word"], "workclaude")

    def test_one_that_cannot_be_confirmed_is_held(self):
        for readings, others in (((), True), (["token:" + "e" * 16], True),
                                 (["token:" + "f" * 16], False)):
            with self.subTest(readings=readings, others=others):
                h = hist(*((PROVEN,) if others else ()), (-7000, f"workclaude --resume {A}"))
                got = self.scan(h, readings, others=others)
                self.assertEqual((got["auth"], got["word"], got["maybe"]), (None, "", "workclaude"))
                self.assertFalse(starts.moved(got, HOME))
                self.assertTrue(starts.why_held(got))

    def test_a_line_not_clear_is_held(self):
        got = self.scan(hist(PROVEN, (-7000, f"acct work --resume {A}")))
        self.assertEqual((got["auth"], got["maybe"]), (None, ""))

    def test_a_held_one_is_known_once_it_can_be_confirmed(self):
        h = hist((-7000, f"workclaude --resume {A}"))
        kw = dict(now=T, spent={A: {"token:" + "f" * 16}},
                  account_id=lambda a: "token:" + a["token_fp"])
        recs = starts.scan({}, {A: self.P}, h, **kw)
        self.assertIsNone(recs[A]["auth"])
        h = hist((-7000, f"workclaude --resume {A}"), (50, f"workclaude --resume {B}"))
        recs = starts.scan(recs, {A: self.P, B: proc(50, WORK, f"claude --resume {B}", pid=9)}, h, **kw)
        self.assertEqual(recs[A]["word"], "workclaude")

    def test_nobody_with_a_plain_claude_is_held(self):
        for line in (f"claude --resume {A}", f"claude --verbose --resume {A}",
                     f"source e && claude --resume {A}"):
            got = self.scan(hist((-7000, line)))
            self.assertEqual(starts.why_held(got), "", line)
            self.assertEqual(got["auth"], HOME)

    def test_an_ended_session_gets_the_same_look(self):
        h = hist(PROVEN, (-7000, f"workclaude --resume {A}"))
        kw = dict(spent={A: {"token:" + "f" * 16}}, account_id=lambda a: "token:" + a["token_fp"])
        recs = starts.scan({}, {B: proc(-9000, WORK, f"claude --resume {B}", pid=9)}, h, now=T, **kw)
        self.assertEqual(starts.ended(A, recs, h, **kw)["word"], "workclaude")
        self.assertTrue(starts.why_held(starts.ended(A, recs, h)))
        self.assertIsNone(starts.ended(A, recs, hist()))
        self.assertIsNone(starts.ended(A, recs, None))


class TestTheWordsOfALine(unittest.TestCase):
    """What is typed: and every line, read back, is the record it came from."""

    def rec(self, **kw):
        return dict({"auth": WORK, "word": "workclaude", "opts": [], "own": False, "by": "line",
                     "pid": 1, "start": T, "tied": True}, **kw)

    def test_the_words(self):
        self.assertEqual(starts.words(self.rec()), "workclaude")
        self.assertEqual(starts.words(self.rec(opts=["--model", "opus[1m]"])),
                         "workclaude --model 'opus[1m]'")
        for rec in (None, self.rec(auth=HOME, word=""), self.rec(word="claude"),
                    self.rec(auth={"token_fp": "", "config_dir": "/c"}, word="")):
            self.assertEqual((starts.words(rec), starts.why_held(rec)), ("claude", ""))

    def test_what_is_held(self):
        for rec in (self.rec(word=""), self.rec(auth=None, word=""), self.rec(word="deskbot", own=True)):
            self.assertTrue(starts.why_held(rec))
            self.assertEqual(starts.words(rec), "")

    def test_each_line_read_back_gives_the_same_record(self):
        for auth, opts, conf in ((WORK, [], ""), (WORK, ["--permission-mode", "plan"], ""),
                                 (WORK, ["--model", "opus[1m]"], ""),
                                 ({"token_fp": "", "config_dir": "/c d"}, [], "/c d")):
            rec = self.rec(auth=auth, opts=opts)
            line = f"cd '/p q' && {starts.env(conf)}{starts.words(rec)} --resume {A}"
            p = proc(5, auth, f"claude --resume {A}", pid=77)
            got = look(A, rec, p, hist((5, line)))
            self.assertEqual({k: got[k] for k in ("auth", "word", "opts", "own")},
                             {k: rec[k] for k in ("auth", "word", "opts", "own")}, line)
            self.assertTrue(got["tied"])


class TestWhatIsKept(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.rec = {"auth": WORK, "word": "workclaude", "opts": [], "own": False, "by": "line",
                    "pid": 1, "start": T, "tied": True, "seen": T}

    def test_it_comes_back(self):
        self.assertTrue(starts.update(self.d, lambda recs: dict(recs, **{A: self.rec})))
        self.assertEqual(starts.load(self.d), {A: self.rec})
        self.assertEqual(os.stat(starts.path(self.d)).st_mode & 0o777, 0o600)

    def test_an_unchanged_record_is_not_written(self):
        starts.update(self.d, lambda recs: {A: self.rec})
        was = os.stat(starts.path(self.d)).st_ino
        starts.update(self.d, lambda recs: dict(recs))
        self.assertEqual(os.stat(starts.path(self.d)).st_ino, was)

    def test_two_writers_lose_nothing(self):
        ids = [f"{n:08x}-1111-4222-8333-444455556666" for n in range(24)]

        def add(sid):
            while not starts.update(self.d, lambda recs: dict(recs, **{sid: self.rec})):
                pass
        ts = [threading.Thread(target=add, args=(i,)) for i in ids]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
        self.assertEqual(set(starts.load(self.d)), set(ids))

    def test_a_changed_file_puts_nothing_in_a_shell_line(self):
        for bad in ({"word": "x; rm y"}, {"word": "$(x)"}, {"word": 5}, {"word": "a" * 65},
                    {"opts": ["--model", "a b"]}, {"opts": ["--exec", "x"]}, {"opts": "x"},
                    {"opts": ["--model"]}, {"auth": {"token_fp": 5, "config_dir": ""}}, {"auth": "x"},
                    {"maybe": "a b"}, {"own": "yes"}):
            starts.write(self.d, {A: dict(self.rec, **bad), B: self.rec})
            self.assertEqual(set(starts.load(self.d)), {B}, bad)
        for junk in ("", "{", "[]", '{"sessions": []}', "[" * 100_000):
            with open(starts.path(self.d), "w") as fh:
                fh.write(junk)
            self.assertEqual(starts.load(self.d), {})

    def test_a_lost_file_comes_back_from_the_newest_save(self):
        os.makedirs(os.path.join(self.d, "restore"))
        for name, word in (("2027-01-01T0900.json", "oldclaude"), ("2027-01-01T1000.json", "workclaude")):
            with open(os.path.join(self.d, "restore", name), "w") as fh:
                json.dump({"sessions": [{"sessionId": A, "start": dict(self.rec, word=word)},
                                        {"sessionId": B, "start": {"word": "x;y"}}, 5]}, fh)
        self.assertEqual(starts.load(self.d), {A: self.rec})
        with open(starts.path(self.d), "w") as fh:
            fh.write("{")
        self.assertEqual(starts.load(self.d), {A: self.rec})

    def test_old_entries_go_but_never_a_running_one(self):
        old = dict(self.rec, seen=T - 91 * 86400)
        got = starts.scan({A: old, B: old}, {B: proc(0, WORK, pid=1)}, hist(), now=T)
        self.assertEqual(set(got), {B})

    def test_off_still_holds_what_was_not_certain(self):
        held = {"auth": None, "word": "", "opts": [], "own": False, "by": "held", "pid": 1,
                "start": T, "tied": False, "maybe": "workclaude"}
        os.makedirs(os.path.join(self.d, "restore"))
        save = os.path.join(self.d, "restore", "2027-01-15T0800.json")
        with open(save, "w") as fh:
            json.dump({"version": 1, "sessions": [{"sessionId": A, "start": held}]}, fh)
        starts.write(self.d, {A: held})
        self.assertTrue(starts.turn(self.d, False))
        self.assertEqual(starts.why_held(starts.load(self.d)[A]), "account")
        with open(save) as fh:
            self.assertEqual(starts.why_held(json.load(fh)["sessions"][0]["start"]), "account")
        for p in (save, starts.path(self.d)):
            with open(p) as fh:
                self.assertNotIn("workclaude", fh.read())

    def test_off_forgets_the_words_and_keeps_the_accounts(self):
        os.makedirs(os.path.join(self.d, "restore"))
        save = os.path.join(self.d, "restore", "2027-01-01T0900.json")
        with open(save, "w") as fh:
            json.dump({"count": 1, "sessions": [{"sessionId": A, "cwd": "/p", "start": self.rec}]}, fh)
        starts.write(self.d, {A: self.rec, B: dict(self.rec, auth=None, word="", maybe="workclaude")})
        starts.turn(self.d, False)
        self.assertTrue(starts.is_off(self.d))
        self.assertEqual((starts.load(self.d)[A]["auth"], starts.load(self.d)[A]["word"]), (WORK, ""))
        for p in (starts.path(self.d), save):
            with open(p) as fh:
                self.assertNotIn("workclaude", fh.read())
        with open(save) as fh:
            self.assertEqual(json.load(fh)["sessions"][0]["cwd"], "/p")
        starts.turn(self.d, True)
        self.assertFalse(starts.is_off(self.d))



# ------------------------------------------------------------- in the engine

import io                                   # noqa: E402
import contextlib                           # noqa: E402
import shlex                                # noqa: E402
import subprocess                           # noqa: E402
import sys                                  # noqa: E402
import time                                 # noqa: E402

import ccwho_engine as engine               # noqa: E402
import testkit                              # noqa: E402,F401 - no test reads your history

WHEN = "Fri Jan 15 08:00:00 2027"           # = T, as ps prints it in UTC
NAMES = {"token:" + "f" * 16: "work", "token:" + "e" * 16: "side"}


def when(at):
    return time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(T + at)).replace("  ", " ")


class World(unittest.TestCase):
    """A ~/.ccwho, a history and some claude processes, none of this machine."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.hist = os.path.join(self.d, "history")
        # HOME too: a default login is read there
        env = mock.patch.dict(os.environ, {"CCWHO_DIR": self.d, "CCWHO_HISTORY": self.hist, "HOME": self.d})
        env.start()
        self.addCleanup(env.stop)
        for k in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_THREAD_ID"):
            os.environ.pop(k, None)
        self.auths, self.reads = {}, 0

        def read(pid):
            self.reads += 1
            return self.auths.get(pid)
        self.here = "ttys001"                   # the terminal ccwho itself runs in
        for name, fake in (("read_auth", read), ("booted_at", lambda: T - 5),
                           ("_own_tty", lambda: self.here)):
            p = mock.patch.object(engine, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.put("usage-names.json", NAMES)
        self.cache = {}
        self.typed()

    def put(self, name, data):
        with open(os.path.join(self.d, name), "w") as fh:
            json.dump(data, fh)

    def typed(self, *lines):
        with open(self.hist, "w") as fh:
            fh.write(f": {T - 90000}:0;ls\n")
            fh.writelines(f": {T + at}:0;{text}\n" for at, text in lines)

    def note(self, *procs_, **kw):
        """A scan: (sid, pid, seconds, auth, arguments[, entrypoint]) each."""
        sessions, table, commands = [], {}, {}
        for sid, pid, at, auth, args, *more in procs_:
            sessions.append({"sessionId": sid, "pid": pid, "cwd": "/p/webshop",
                             "entrypoint": more[0] if more else "cli"})
            table[pid] = (when(at), "claude")
            commands[pid] = args
            self.auths[pid] = auth
        ttys = {pid: f"ttys{pid}" for pid in table}
        return engine.note_starts(sessions, table, commands, {}, kw.get("cache", self.cache), ttys)

    def learned(self, sid=A, pid=100, auth=WORK, word="workclaude"):
        self.typed((0, f"{word} --resume {sid}"))
        return self.note((sid, pid, 0, auth, f"claude --resume {sid}"))


def row(**kw):
    return dict({"sessionId": A, "cwd": "/p/webshop", "project": "webshop", "name": "webshop-7a",
                 "attention": "stopped", "status": "idle", "tty": "ttys012", "pid": 200,
                 "since": "3h", "tab_title": "✳ Fix the gate", "title": "", "doing": "", "ask": "",
                 "windowed": True, "kind": "interactive", "ports": [3000], "recap": "",
                 "orphans": 0, "work": 0, "terminal": "iterm2"}, **kw)


class TestAScanNotesThem(World):
    def test_a_session_on_another_account_is_marked(self):
        got = self.learned()
        self.assertEqual((got[100]["start_word"], got[100]["account_was"]), ("workclaude", ""))
        # Rex starts it after a restart: no line, no token
        for cache in (self.cache, {}, {}):
            got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"), cache=cache)
            self.assertEqual(got[200]["account_was"], "work")
        got = self.note((A, 300, 9500, WORK, f"claude --resume {A}"))
        self.assertEqual(got[300]["account_was"], "")

    def test_what_it_ran_on_when_that_has_no_name(self):
        self.put("usage-names.json", {})
        self.learned()
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"))
        self.assertEqual(got[200]["account_was"], "workclaude")
        self.note((B, 101, 0, SIDE, "claude"))
        got = self.note((B, 201, 9000, HOME, f"claude --resume {B}"))
        self.assertEqual(got[201]["account_was"], "other account")

    def test_a_stored_name_counts_before_the_list_published_one(self):
        self.put("usage-names.json", {})
        self.put("accounts.json", {"token:" + "f" * 16: "studio"})
        self.learned()
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"))
        self.assertEqual(got[200]["account_was"], "studio")

    def test_the_present_account_is_named_at_once(self):
        self.learned()
        got = self.note((A, 200, 9000, SIDE, f"claude --resume {A}"))
        self.assertEqual((got[200]["account_now"], got[200]["account_was"]), ("side", "work"))

    def test_nothing_changed_reads_nothing_again(self):
        self.learned()
        with mock.patch.object(engine.starts, "read_history", side_effect=AssertionError):
            was, ino = self.reads, os.stat(starts.path(self.d)).st_ino
            self.note((A, 100, 0, WORK, f"claude --resume {A}"))
            self.note((A, 100, 0, WORK, f"claude --resume {A}"))
        self.assertEqual((self.reads, os.stat(starts.path(self.d)).st_ino), (was, ino))

    def test_many_sessions_no_line_started_cost_one_read_a_change(self):
        ps = [(f"{n:08x}-1111-4222-8333-444455556666", 500 + n, 0, HOME, "claude") for n in range(9)]
        real = starts.read_history
        with mock.patch.object(engine.starts, "read_history", side_effect=real) as read:
            self.note(*ps)
            self.note(*ps)
            self.assertEqual(read.call_count, 1)
            self.typed((50, "ls"), (51, "ls"))
            self.note(*ps)
            self.note(*ps)
            self.assertEqual(read.call_count, 2)

    def test_what_a_program_runs_has_no_record_of_its_own(self):
        self.note((A, 100, 0, WORK, "claude -p x", "sdk-cli"))
        self.assertEqual(starts.load(self.d), {})
        # one you started and a program runs now is still marked
        self.learned()
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}", "sdk-cli"))
        self.assertEqual(got[200]["account_was"], "work")

    def test_the_newest_process_of_a_session_that_runs_twice_counts(self):
        self.learned()
        two = [(A, 100, 0, WORK, f"claude --resume {A}"), (A, 200, 9000, HOME, f"claude --resume {A}")]
        for order in (two, two[::-1], two):
            got = self.note(*order)
            self.assertEqual((got[100]["account_was"], got[200]["account_was"]), ("", "work"))
        self.assertEqual(starts.load(self.d)[A]["pid"], 200)

    def test_a_folder_it_cannot_write_still_marks(self):
        self.learned()
        with mock.patch.object(engine.starts, "update", side_effect=OSError("read only")):
            got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"))
        self.assertEqual(got[200]["account_was"], "work")

    def test_history_off(self):
        starts.turn(self.d, False)
        with mock.patch.object(engine.starts, "read_history", side_effect=AssertionError):
            got = self.learned()
        self.assertEqual(got[100]["start_word"], "")
        got = self.note((A, 200, 60, HOME, f"claude --resume {A}"))      # soon after the restart
        self.assertEqual(got[200]["account_was"], "work")

    def test_with_no_history_a_move_at_noon_is_held_after_a_restart(self):
        os.unlink(self.hist)
        self.note((A, 100, 0, HOME, "claude"))
        self.note((A, 200, 50_000, WORK, f"claude --resume {A}"))
        self.assertIsNone(engine.restore_command({"sessionId": A, "cwd": "/p"}))

    def test_rex_started_again_is_a_restart(self):
        os.unlink(self.hist)
        self.note((A, 100, 0, WORK, "claude"))
        rex = "/x/Rex Server.app/Contents/MacOS/rex"
        sessions = [{"sessionId": A, "pid": 200, "entrypoint": "cli"}]
        table = {200: (when(90_060), "claude"), 7: (when(90_000), rex), 8: (when(1), rex)}
        self.auths[200] = HOME
        got = engine.note_starts(sessions, table, {200: f"claude --resume {A}"},
                                 {7: ("1", "", rex), 8: ("55", "", rex)}, {})
        self.assertEqual(got[200]["account_was"], "work")

    def test_the_token_of_this_shell_is_plain_claude(self):
        os.unlink(self.hist)
        token = "sk-ant-oat01-x"
        fp = engine.procs.token_fingerprint(token)
        auth = {"token_fp": fp, "config_dir": ""}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": token}):
            self.note((A, 100, 0, auth, "claude"))
        self.assertIn(" && claude --resume ", engine.restore_command({"sessionId": A, "cwd": "/p"}))
        # in the same terminal it may be one you exported by hand
        self.here = "ttys102"
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": token}):
            self.note((C, 102, 0, auth, "claude"))
        self.assertIsNone(engine.restore_command({"sessionId": C, "cwd": "/p"}))
        self.here = ""                          # no terminal: a job, a pipe
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": token}):
            self.note((C, 102, 0, auth, "claude"))
        self.assertIsNone(engine.restore_command({"sessionId": C, "cwd": "/p"}))
        self.here = "ttys001"
        # an agent's shell has its session's token, not yours
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": token,
                                          "CLAUDE_CODE_SESSION_ID": B}):
            self.note((B, 101, 0, auth, "claude"))
        self.assertIsNone(engine.restore_command({"sessionId": B, "cwd": "/p"}))

    def test_a_first_look_reads_what_it_spent(self):
        self.typed((-7000, f"workclaude --resume {A}"), (0, f"workclaude --resume {B}"))
        os.makedirs(os.path.join(self.d, "usage"))
        with open(os.path.join(self.d, "usage", f"{A}.json"), "w") as fh:
            json.dump({"session_id": A, "received_at": time.time(), "rate_limits": {
                           "five_hour": {"used_percentage": 9, "resets_at": time.time() + 900}},
                       "first_account": {"kind": "token", "id": "token:" + "f" * 16}}, fh)
        got = self.note((A, 200, 0, HOME, f"claude --resume {A}"), (B, 101, 0, WORK, f"claude --resume {B}"))
        self.assertEqual((got[200]["start_word"], got[200]["account_was"]), ("workclaude", "work"))

    def test_a_real_environment_gives_the_account(self):
        # past the fakes: this process's own environment, as the kernel has it
        mock.patch.stopall()
        code = ("import sys,os;sys.path.insert(0,sys.argv[1]);import ccwho_engine as e;"
                "print(e._auth_of(os.getpid()))")
        here = os.path.dirname(os.path.abspath(starts.__file__))
        out = subprocess.run([sys.executable, "-c", code, here], capture_output=True, text=True, timeout=30,
                             env={"PATH": os.environ["PATH"], "HOME": "/u", "CLAUDE_CONFIG_DIR": "/c",
                                  "CLAUDE_CODE_OAUTH_TOKEN": "sk-secret"})
        self.assertIn("'config_dir': '/c'", out.stdout)
        self.assertNotIn("sk-secret", out.stdout + out.stderr)
        self.assertEqual(engine._normal({"config_dir": os.path.expanduser("~/.claude/")}), HOME)


class TestTheLineThatReopensIt(World):
    E = {"sessionId": A, "cwd": "/p/web shop"}

    def test_a_plain_user_sees_the_same_bytes(self):
        want = f"cd '/p/web shop' && claude --resume {A}"
        self.assertEqual(engine.restore_command(self.E), want)
        self.assertEqual(engine.restore_command(dict(self.E, configDir="/c d")),
                         f"cd '/p/web shop' && CLAUDE_CONFIG_DIR='/c d' claude --resume {A}")
        self.note((A, 100, 0, HOME, "claude"))
        self.assertEqual(engine.restore_command(self.E), want)

    def test_the_word_it_was_started_with(self):
        self.typed((0, f"workclaude --permission-mode plan --resume {A}"))
        self.note((A, 100, 0, WORK, f"claude --resume {A}"))
        self.assertEqual(engine.restore_command(self.E),
                         f"cd '/p/web shop' && workclaude --permission-mode plan --resume {A}")
        self.note((A, 101, 0, dict(WORK, config_dir="/c"), f"claude --resume {A}"))
        self.assertEqual(engine.restore_command(dict(self.E, configDir="/c")),
                         f"cd '/p/web shop' && CLAUDE_CONFIG_DIR=/c workclaude"
                         f" --permission-mode plan --resume {A}")

    def test_a_token_account_with_no_word_is_held(self):
        self.note((A, 100, 0, WORK, "claude"))
        self.assertIsNone(engine.restore_command(self.E))
        self.assertIn("ran on work", engine.held_note(self.E))
        self.assertEqual(engine.resolve_open(A, [], [self.E])[0], "held")
        plain = dict(self.E, _plain=True)
        self.assertEqual(engine.restore_command(plain), f"cd '/p/web shop' && claude --resume {A}")
        self.assertEqual(engine.held_note(plain), "")

    def test_a_launcher_that_picks_its_session_is_said_not_typed(self):
        self.typed((0, "deskbot"))
        self.note((A, 100, 0, WORK, "claude --resume desk"))
        self.assertIsNone(engine.restore_command(self.E))
        self.assertIn("start it yourself: cd '/p/web shop' && deskbot", engine.held_note(self.E))

    def test_a_session_only_the_history_knows(self):
        self.note((B, 300, -9500, SIDE, "claude"))          # a person with more than one account
        self.typed((-7000, f"workclaude --resume {A}"))
        self.assertIsNone(engine.restore_command(self.E))
        self.assertIn(f"workclaude --resume {A}", engine.held_note(self.E))
        self.typed((-7000, f"claude --resume {A}"))
        self.assertIn(" && claude --resume", engine.restore_command(self.E))

    def test_the_copy_in_a_save_counts_when_the_record_is_gone(self):
        rec = self_rec()
        self.assertIn("sideclaude --resume", engine.restore_command(dict(self.E, start=rec)))
        self.learned()
        self.assertIn("workclaude --resume", engine.restore_command(dict(self.E, start=rec)))
        for bad in ({"word": "x; rm -r y"}, "x", 5, {"auth": WORK, "word": "a b"}):
            self.assertNotIn("rm", engine.restore_command(dict(self.E, sessionId=B, start=bad)))

    def test_running_it_wins_over_held(self):
        self.note((A, 100, 0, WORK, "claude"))
        live = [row(tty="ttys001")]
        self.assertEqual(engine.resolve_open(A, live, [self.E]), ("jump", "s001"))

    def test_held_is_no_failed_save_and_no_missing_one(self):
        self.note((A, 100, 0, WORK, "claude"))
        ok = (lambda p: True)
        self.assertEqual(engine.entry_problem(self.E, ok, ok), "")
        self.assertEqual(engine.sort_saved(self.E, lambda e: "")[0], "held")
        self.assertEqual(engine.sort_saved(self.E, lambda e: "gone")[0], "gone")
        good, problems, left, ready = engine.check_manifest({"sessions": [self.E]}, lambda e: "")
        self.assertEqual((good, problems, ready), (True, [], []))
        self.assertEqual(left[0][0], self.E)
        self.assertTrue(engine.left_by_restore(self.E))
        text = engine.render_restore({"sessions": [self.E]}, color=False)
        self.assertIn("ran on work", text)
        self.assertNotIn("no resume line", text)

    def test_a_save_keeps_a_copy(self):
        got = self.learned()
        man = engine.manifest_from_rows([row(**got[100])])
        self.assertEqual(starts.clean(man["sessions"][0]["start"])["word"], "workclaude")
        self.assertEqual(engine.manifest_from_rows([row()])["sessions"][0]["start"], None)


class TestTheRowSaysIt(unittest.TestCase):
    def first(self, width, tag="", **kw):
        return engine.ui_row_cells(row(**kw), width, tag=tag)[0]

    def text(self, *a, **kw):
        return "".join(t for t, _ in self.first(*a, **kw))

    def test_both_accounts_named(self):
        cells = self.first(100, "ant:home", account_was="work")
        self.assertIn((" · home, was work", "account_was"), cells)
        self.assertNotIn("account", [r for _, r in cells])

    def test_the_present_one_by_its_process_first(self):
        # usage still has no reading ("?"), or the reading of the last process
        for tag in ("?", "ant:old", ""):
            self.assertIn("side, was work", self.text(100, tag, account_was="work", account_now="side"))
        self.assertIn(" · was work ", self.text(100, "?", account_was="work"))
        self.assertIn(" · was work ", self.text(100, "", account_was="work"))

    def test_it_never_gives_way(self):
        long = dict(name="a-long-session-name-of-its-own", nameSource="user", cache="640k ⧗19m")
        for width in (60, 45, 34):
            for kw in ({}, long):
                text = self.text(width, "ant:home", account_was="work", **kw)
                self.assertIn("was work", text, (width, kw))
                self.assertEqual(engine._cells(text), width)
                self.assertTrue(text.startswith("· a1b2"), text)
        self.assertIn("home, was work", self.text(60, "ant:home", account_was="work"))
        self.assertIn("webshop-7a", self.text(34, "ant:home", account_was="work"))

    def test_the_rest_gives_way_first(self):
        text = self.text(50, "ant:home", account_was="work")
        self.assertNotIn(":3000", text)
        self.assertNotIn("Fix", text)
        self.assertIn("home, was work", text)

    def test_a_long_account_name_is_cut(self):
        text = self.text(45, "", account_was="x" * 40)
        self.assertIn("was xxxxxxxx", text)
        self.assertEqual(engine._cells(text), 45)

    def test_a_row_with_no_mark_is_as_it_was(self):
        for width in (34, 45, 60, 100):
            self.assertEqual(engine.ui_row_cells(row(account_was="", account_now="x", start_word="y"),
                                                 width, tag="ant:home"),
                             engine.ui_row_cells(row(), width, tag="ant:home"))

    def test_the_table_says_it_too(self):
        table = engine.render([row(account_was="work", account_now="home"), row(sessionId=B)],
                              {"ports_ok": True, "procs_ok": True}, color=False, width=150)
        self.assertIn("home, was work", table)
        self.assertEqual(engine.render([row()], {}, color=False, width=150),
                         engine.render([row(account_was="")], {}, color=False, width=150))


class TestTheBriefSaysWhatToDo(World):
    def brief(self, **kw):
        r = row(**kw)
        b = engine.brief.build([], [], session=r, now=engine.now_iso(), as_records=engine.as_records)
        return r, [[p for p in line] for line in engine.brief_parts(b, r, fields=True)]

    def values(self, lines):
        return {f: v for line in lines for _, _, v, f in line if f}

    def test_what_to_type_and_keep(self):
        self.learned()
        r, lines = self.brief(account_was="work", account_now="home")
        got = self.values(lines)
        self.assertEqual(got["fix"], f"cd /p/webshop && workclaude --resume {A}")
        self.assertEqual(got["keep"], f"ccwho keep {A}")
        text = "\n".join("".join(t for t, *_ in line) for line in lines)
        self.assertIn("home, was work", text)
        self.assertIn("/exit", text)
        self.assertIn("keep home", text)
        # first thing under the title
        fields = [f for line in lines for *_, f in line if f]
        self.assertLess(fields.index("fix"), fields.index("resume"))
        self.assertEqual(fields[2:4], ["account", "fix"])

    def test_with_more_than_one_marked_all_are_kept_at_once(self):
        # twelve marks, and a `keep` for each (the owner, 2027-01-02)
        self.learned()
        _, lines = self.brief(account_was="work", account_now="home", moved=12)
        self.assertEqual(self.values(lines)["keepall"], "ccwho keep --all")
        self.assertIn("keep all 12", "\n".join("".join(t for t, *_ in line) for line in lines))
        for kw in (dict(moved=1), dict(), dict(moved=12, account_was="")):          # control
            _, lines = self.brief(**dict(dict(account_was="work"), **kw))
            self.assertNotIn("keepall", self.values(lines), kw)

    def test_a_background_session_is_stopped_first(self):
        self.learned()
        _, lines = self.brief(account_was="work", kind="background")
        self.assertIn("claude stop a1b2c3d4", "\n".join("".join(t for t, *_ in l) for l in lines))

    def test_no_line_where_you_cannot_type_one(self):
        self.learned()
        for kw in (dict(entrypoint="sdk-cli"), dict(windowed=False)):
            _, lines = self.brief(account_was="work", **kw)
            got = self.values(lines)
            self.assertNotIn("fix", got, kw)
            self.assertIn("account", got)

    def test_no_word_known_says_so(self):
        self.note((A, 100, 0, WORK, "claude"))
        _, lines = self.brief(account_was="work")
        text = "\n".join("".join(t for t, *_ in l) for l in lines)
        self.assertNotIn("fix", self.values(lines))
        self.assertIn("not known", text)
        self.assertIn("keep", self.values(lines))

    def test_the_resume_line_has_the_word(self):
        self.learned()
        _, lines = self.brief()
        self.assertEqual(self.values(lines)["resume"], f"workclaude --resume {A}")
        self.assertNotIn("keep", self.values(lines))
        _, lines = self.brief(sessionId=B)
        self.assertEqual(self.values(lines)["resume"], f"claude --resume {B}")

    def test_every_field_has_its_place(self):
        self.learned()
        _, lines = self.brief(account_was="work")
        for line in lines:
            for *_, f in line:
                self.assertIn(f, (None,) + tuple(engine.BRIEF_FIELDS))


CONF = {"token_fp": "", "config_dir": "/u/.claude-work"}


class TestTheWayBack(World):
    """The line that puts a marked session back reaches the account it should
    be on, and is not read as a choice of the other one."""

    def test_between_two_config_dirs(self):
        for should, runs, front in ((HOME, CONF, ""), (CONF, HOME, "CLAUDE_CONFIG_DIR=/u/.claude-work ")):
            with self.subTest(should=should):
                self.typed()
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(starts.path(self.d))
                self.cache = {}
                self.note((A, 100, 0, should, "claude"))
                got = self.note((A, 200, 9000, runs, f"claude --resume {A}"))[200]
                self.assertTrue(got["account_was"])
                r = row(configDir=runs["config_dir"], **got)
                want = f"cd /p/webshop && {front}claude --resume {A}"
                self.assertEqual(engine.restore_command(r), want)
                self.assertIn(want, str(engine._moved_lines(r)))
                self.typed((20_000, want))
                got = self.note((A, 300, 20_000, should, f"claude --resume {A}"))[300]
                self.assertEqual((got["account_was"], got["start"]["auth"]), ("", should))

    def test_a_token_that_moved_to_another_dir(self):
        there = dict(WORK, config_dir="/u/w")
        self.learned()
        got = self.note((A, 200, 9000, there, f"claude --resume {A}"))[200]
        self.assertEqual(got["start"]["auth"], there)
        self.assertIn("CLAUDE_CONFIG_DIR=/u/w workclaude", engine.restore_command(row(configDir="/u/w", **got)))

    def test_plain_claude_that_did_not_work_is_not_said_again(self):
        self.note((A, 100, 0, WORK, "claude"))
        starts.update(self.d, lambda recs: {A: dict(recs[A], word="claude")})
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"))[200]
        self.assertEqual(got["account_was"], "work")
        text = str(engine._moved_lines(row(**got)))
        self.assertIn("its start command is not known", text)
        self.assertNotIn("claude --resume", text)


class TestOneLogin(World):
    """Only the default login was ever seen: every line as it always was."""
    E = {"sessionId": A, "cwd": "/p/webshop"}
    PLAIN = f"cd /p/webshop && claude --resume {A}"
    LINES = (f"yolo --resume {A}", f"npx @anthropic-ai/claude-code --resume {A}",
             f"yolo --resume {A} --verbose", f"tmux new claude --resume {A}", f"cc --resume {A}")

    def reading(self, aid, sid=B):
        os.makedirs(os.path.join(self.d, "usage"), exist_ok=True)
        now = time.time()
        with mock.patch.object(engine.ccwho_usage, "load_readings", lambda d, n: [
                {"session_id": sid, "first_account": {"id": aid}, "received_at": now}]):
            engine._KEPT.clear()
            return engine.restore_command(self.E)

    def test_nothing_is_held_or_marked(self):
        for line in self.LINES:
            with self.subTest(line):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(starts.path(self.d))
                engine._KEPT.clear()
                self.cache = {}
                self.typed((-7000, line))
                self.assertEqual(engine.restore_command(self.E), self.PLAIN)            # ended
                got = self.note((A, 200, 0, HOME, f"claude --resume {A}"))[200]
                self.assertEqual((got["start_word"], got["account_was"]), ("", ""))
                self.assertEqual(engine.restore_command(row(**got)), self.PLAIN)
                self.assertEqual(engine.held_note(self.E), "")

    def test_the_word_that_started_it_is_typed(self):
        # it may set more than ccwho sees of a process: flags, an API key
        got = self.learned(auth=HOME, word="yolo")[100]
        self.assertEqual(got["start_word"], "yolo")
        self.assertEqual(engine.restore_command(self.E), f"cd /p/webshop && yolo --resume {A}")

    def test_a_launcher_that_picks_its_session_holds_nothing(self):
        self.typed((0, "deskbot"))
        self.note((A, 100, 0, HOME, "claude --resume desk"))
        self.assertEqual(engine.restore_command(self.E), self.PLAIN)

    def test_a_second_account_once_seen_is_remembered(self):
        self.typed((-7000, self.LINES[0]))
        self.note((A, 200, 0, HOME, f"claude --resume {A}"), (B, 201, 0, WORK, "claude"))
        self.assertIsNone(engine.restore_command(self.E))
        starts.update(self.d, lambda recs: {A: recs[A]})            # the other one aged out
        self.assertIsNone(engine.restore_command(self.E))

    def test_from_the_second_account_on_it_counts(self):
        self.typed((-7000, self.LINES[0]))
        self.note((A, 200, 0, HOME, f"claude --resume {A}"))
        self.assertEqual(self.reading("login:x"), self.PLAIN)                            # control
        self.assertIsNone(self.reading("token:" + "f" * 16))
        self.note((A, 200, 0, HOME, f"claude --resume {A}"), (B, 201, 0, WORK, "claude"))
        self.assertIsNone(engine.restore_command(self.E))

    def test_a_saved_session_of_another_dir_is_a_second_account(self):
        self.note((B, 100, 0, HOME, "claude"))
        self.typed((-7000, self.LINES[0]))
        self.assertEqual(engine.restore_command(dict(self.E, configDir="")), self.PLAIN)     # control
        self.assertIsNone(engine.restore_command(dict(self.E, configDir="/u/.claude-work")))

    def test_two_tokens_are_not_remembered_for_ever(self):
        self.note((A, 100, 0, WORK, "claude"))
        self.note((A, 200, 9000, SIDE, f"claude --resume {A}"))     # perhaps one, made new
        self.assertFalse(starts.is_several(self.d))
        self.note((A, 200, 9000, SIDE, f"claude --resume {A}"), (B, 201, 0, HOME, "claude"))
        self.assertTrue(starts.is_several(self.d))

    def test_the_usage_readings_are_read_once_for_many_lines(self):
        os.makedirs(os.path.join(self.d, "usage"))
        self.typed((-7000, self.LINES[0]))
        with mock.patch.object(engine.ccwho_usage, "load_readings", return_value=[]) as load:
            for _ in range(20):
                self.assertEqual(engine.restore_command(self.E), self.PLAIN)
            self.assertEqual(load.call_count, 1)
            os.utime(os.path.join(self.d, "usage"), (1, 1))                 # a reading was written
            engine.restore_command(self.E)
            self.assertEqual(load.call_count, 2)

    def test_the_account_it_runs_on_now_counts(self):
        # the only session, on a token account: the record knows no account yet
        self.typed((-7000, self.LINES[0]))
        self.note((A, 200, 0, WORK, f"claude --resume {A}"))
        self.assertIsNone(engine.restore_command(self.E))

    def test_another_config_dir_counts(self):
        self.note((A, 100, 0, HOME, "claude"))
        self.note((A, 200, 9000, CONF, f"claude --resume {A}"))
        self.assertEqual(engine.restore_command(dict(self.E, configDir="/u/.claude-work")), self.PLAIN)


class TestOneToken(World):
    """A token in this shell, in another terminal than the session's, is proof
    that plain claude reaches it only while no other account was ever seen."""
    E = {"sessionId": A, "cwd": "/p"}

    def setUp(self):
        super().setUp()
        token = "sk-ant-oat01-x"
        self.auth = {"token_fp": engine.procs.token_fingerprint(token), "config_dir": ""}
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token

    def test_alone(self):                                                           # control
        self.note((A, 100, 0, self.auth, "claude"))
        self.assertEqual(engine.restore_command(self.E), f"cd /p && claude --resume {A}")

    def test_with_a_default_login_that_was_not_used_yet(self):
        self.put(".claude.json", {"oauthAccount": {"accountUuid": "0000-1", "emailAddress": "a@example.com"}})
        self.note((A, 100, 0, self.auth, "claude"))
        self.assertEqual(engine._start_records()[A]["word"], "")
        self.assertIsNone(engine.restore_command(self.E))

    def test_with_a_claude_that_does_not_have_it(self):
        # the shell kept it from a launcher that exports, or tmux got it by hand
        self.note((A, 100, 0, self.auth, "claude"), (B, 101, 0, HOME, "claude"))
        self.assertIsNone(engine.restore_command(self.E))
        self.assertEqual(engine._start_records()[A]["word"], "")

    def test_when_the_other_account_comes_later(self):
        self.note((A, 100, 0, self.auth, "claude"))
        self.note((A, 100, 0, self.auth, "claude"), (B, 101, 50, HOME, "claude"))
        self.assertIsNone(engine.restore_command(self.E))
        self.assertIn("its start command is not known", engine.held_note(self.E))
        self.assertEqual(engine.start_word(self.E), "claude")

    def test_when_only_a_reading_names_a_login(self):
        os.makedirs(os.path.join(self.d, "usage"))
        with mock.patch.object(engine.ccwho_usage, "load_readings", return_value=[
                {"session_id": B, "first_account": {"id": "login:x"}}]):
            self.note((A, 100, 0, self.auth, "claude"))
            self.assertIsNone(engine.restore_command(self.E))

    def test_two_tokens_at_once_and_a_plain_resume(self):
        self.note((A, 100, 0, WORK, "claude"), (B, 101, 0, self.auth, "claude"))
        self.typed((9000, f"claude --resume {A}"))
        got = self.note((A, 200, 9000, self.auth, f"claude --resume {A}"), (B, 101, 0, self.auth, "claude"))
        self.assertEqual((got[200]["account_was"], got[200]["start"]["auth"]), ("work", WORK))


class TestWhatIsNotWrittenAgain(World):
    def test_a_held_one_that_still_runs(self):
        self.typed((-7000, f"workclaude --resume {A}"))
        self.note((B, 300, -9000, SIDE, "claude"), (A, 200, 0, HOME, f"claude --resume {A}"))
        self.assertIsNotNone(engine.held_note({"sessionId": A, "cwd": "/p"}))
        later = time.time() + 5
        with (mock.patch.object(starts, "write", side_effect=AssertionError("written")),
              mock.patch.object(starts.time, "time", lambda: later)):
            self.note((B, 300, -9000, SIDE, "claude"), (A, 200, 0, HOME, f"claude --resume {A}"))


class TestKeep(World):
    def test_it_takes_the_present_account(self):
        self.learned()
        self.note((A, 200, 9000, HOME, f"claude --resume {A}"))
        r = row(pid=200)
        self.assertEqual(engine.keep_account(r), "")
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"), cache={})
        self.assertEqual(got[200]["account_was"], "")
        self.assertIn(" && claude --resume", engine.restore_command({"sessionId": A, "cwd": "/p"}))

    def test_it_says_why_not(self):
        self.auths[200] = None
        self.assertTrue(engine.keep_account(row(pid=200)))
        self.assertTrue(engine.keep_account(row(pid=None)))
        self.learned()
        self.auths[200] = HOME
        with mock.patch.object(engine.starts, "update", return_value=False):
            self.assertTrue(engine.keep_account(row(pid=200)))


class Commands(World):
    """restore, open, keep, setup and doctor, over a fleet and a launcher of ours."""

    def setUp(self):
        super().setUp()
        import ccwho as runner
        self.runner = runner
        os.makedirs(os.path.join(self.d, "restore"))
        self.cwd = os.path.join(self.d, "webshop")
        os.makedirs(self.cwd)
        self.live, self.runs = [], []

        def collect(cache=None, status=None, **k):
            if status is not None:
                status["source_ok"] = True
            return list(self.live), {}

        class Done:
            returncode, stdout, stderr = 0, "", ""
        for obj, name, fake in (
                (engine, "collect", collect),
                (engine, "transcript_path", lambda sid, roots=None: f"/tx/{sid}.jsonl"),
                (runner.subprocess, "run", lambda *a, **k: self.runs.append(a) or Done())):
            p = mock.patch.object(obj, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def save(self, *sids):
        man = {"version": 1, "savedAt": T, "count": len(sids), "skipped": 0, "sessions": [
            {"sessionId": s, "cwd": self.cwd, "project": n, "terminal": "iterm2"}
            for s, n in zip(sids, ("one", "two", "three"))]}
        with open(os.path.join(self.d, "restore", "2027-01-15T0800.json"), "w") as fh:
            json.dump(man, fh)

    def run_(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = self.runner.main(list(argv))
        return rc, out.getvalue()

    def typed_out(self):
        return " ".join(str(a) for run in self.runs for a in run[0])




class TestARestoreUsesTheWords(Commands):
    def setUp(self):
        super().setUp()
        self.typed((0, f"workclaude --resume {A}"))
        self.note((A, 100, 0, WORK, f"claude --resume {A}"), (B, 101, 0, HOME, "claude"),
                  (C, 102, 0, SIDE, "claude"))

    def test_each_by_its_own_word_and_the_rest_held(self):
        self.save(A, B, C)
        rc, out = self.run_("restore", "--open")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"workclaude --resume {A}", self.typed_out())
        self.assertIn(f" claude --resume {B}", self.typed_out())
        self.assertNotIn(C, self.typed_out())
        self.assertIn("held: three - it ran on side", out)
        self.assertIn("started: 1 with claude, 1 with workclaude. Held: 1", out)

    def test_plain_opens_what_is_held(self):
        self.save(A, C)
        rc, out = self.run_("restore", "--open", "--plain")
        self.assertEqual(rc, 0, out)
        self.assertIn(f" claude --resume {C}", self.typed_out())
        self.assertIn(f"workclaude --resume {A}", self.typed_out())     # a known word stays
        self.assertNotIn("held:", out)

    def test_plain_goes_with_open_only(self):
        self.save(A)
        for argv in (("restore", "--plain"), ("restore", "--check", "--plain")):
            self.assertEqual(self.run_(*argv)[0], 2)
        self.assertEqual(self.runs, [])

    def test_a_save_cannot_ask_for_plain_itself(self):
        self.save(C)
        p = os.path.join(self.d, "restore", "2027-01-15T0800.json")
        with open(p) as fh:
            man = json.load(fh)
        man["sessions"][0]["_plain"] = True
        with open(p, "w") as fh:
            json.dump(man, fh)
        self.run_("restore", "--open")
        self.assertEqual(self.runs, [])

    def test_only_held_ones(self):
        self.save(C)
        rc, out = self.run_("restore", "--open")
        self.assertEqual((rc, self.runs), (0, []), out)
        self.assertIn("nothing reopened: 1 held", out)
        old = os.path.join(self.d, "restore", "2027-01-15T0800.json")
        for argv in (("restore", "--open", "--from", old), ("restore", "--from", old),
                     ("restore", "--check", "--from", old)):
            self.assertIn(f"ccwho restore --from {old} --open --plain", self.run_(*argv)[1], argv)
        self.assertIn("ccwho restore --open --plain", out.splitlines()[-2] + out.splitlines()[-1])
        rc, out = self.run_("restore", "--check")
        self.assertEqual(rc, 0, out)
        self.assertIn("held: one", out)
        self.assertNotIn("Claude Desktop", out)

    def test_a_plain_user_sees_nothing_new(self):
        self.save(B)
        rc, out = self.run_("restore", "--open")
        self.assertNotIn("started:", out)
        self.assertNotIn("eld", out)

    def test_the_list_says_how_many_are_held(self):
        self.save(A, C)
        self.assertIn("1 held", self.runner.reopen_saved())
        self.save(C)
        self.runner.drop_claims([A, C])
        self.assertIn("1 held", self.runner.reopen_saved())

    def test_open_and_the_link_say_why(self):
        self.save(A, C)
        for argv in (("open", C), ("url", f"ccwho://open/{C}")):
            rc, out = self.run_(*argv)
            self.assertEqual((rc, self.runs), (1, []), out)
            self.assertIn("it ran on side", out)
            self.assertNotIn("neither running", out)
            # the way out it names starts this one only
            self.assertIn(f"with plain claude: cd {self.cwd} && claude --resume {C}", out)
            self.assertNotIn("--plain", out)
        self.assertIn("it ran on side", self.runner.reopen_ended(C))
        rc, out = self.run_("open", A)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"workclaude --resume {A}", self.typed_out())

    def test_restore_prints_the_lines(self):
        self.save(A, C)
        rc, out = self.run_("restore")
        self.assertIn(f"&& workclaude --resume {A}", out)
        self.assertIn("it ran on side", out)
        self.assertNotIn(f"claude --resume {C}", out)
        self.assertEqual(out.count("ccwho restore --open --plain"), 1)
        self.save(A)
        self.assertNotIn("--plain", self.run_("restore")[1])


class TestWhoLosesAnAccountToPlainClaude(World):
    """Rex keeps a session's config dir, and loses its token (measured with a real
    restart, 2027-01-02). (sessions ccwho can start right and plain claude cannot,
    sessions it cannot tell of)."""

    def says(self, *ps):
        self.note(*ps, cache={})
        return engine.plain_loses_account()

    def test_logins_lose_nothing(self):
        other = {"token_fp": "", "config_dir": os.path.join(self.d, "other")}
        self.put("usage-names.json", {"login:x": "home", "login:y": "old"})     # one login, named twice
        self.assertEqual(self.says(), (0, 0))
        self.assertEqual(self.says((A, 100, 0, HOME, "claude")), (0, 0))
        self.assertEqual(self.says((A, 100, 0, HOME, "claude"), (B, 101, 0, other, "claude")), (0, 0))

    def test_a_launcher_with_a_token(self):
        self.typed((0, f"workclaude --resume {B}"))
        self.assertEqual(self.says((A, 100, 0, HOME, "claude"), (B, 101, 0, WORK, f"claude --resume {B}")), (1, 0))
        # moved to the login since: it still belongs on the token
        self.assertEqual(self.says((B, 201, 9000, HOME, f"claude --resume {B}")), (1, 0))

    def test_a_token_whose_start_is_not_known(self):
        self.assertEqual(self.says((A, 100, 0, HOME, "claude"), (B, 101, 0, WORK, "claude")), (0, 1))

    def test_what_the_record_says(self):
        rec = {"auth": WORK, "word": "", "opts": [], "own": False, "by": "seen", "pid": 1, "start": T,
               "tied": False, "seen": time.time()}
        for change, want in (({}, (0, 1)),
                             ({"word": "claude"}, (0, 0)),              # the token is in every shell
                             ({"word": "workclaude"}, (1, 0)),
                             ({"word": "workclaude", "own": True}, (0, 1)),     # it picks its own session
                             ({"auth": None, "on": HOME, "maybe": "workclaude"}, (0, 1)),   # a new user's, after a restart
                             ({"auth": None, "on": HOME}, (0, 0)),
                             ({"auth": None, "on": HOME, "maybe": "claude"}, (0, 0)),
                             ({"auth": HOME, "on": WORK, "maybe": "workclaude"}, (0, 0))):
            starts.write(self.d, {A: dict(rec, **change)})
            self.assertEqual(engine.plain_loses_account(), want, change)


class TestTheKeepCommand(Commands):
    def setUp(self):
        super().setUp()
        self.learned()
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"))
        self.live = [row(pid=200, **got[200])]

    def test_it_keeps(self):
        rc, out = self.run_("keep", A)
        self.assertEqual(rc, 0, out)
        self.assertEqual(starts.load(self.d)[A]["auth"], HOME)

    def test_what_it_does_not_take(self):
        for argv, want in ((("keep",), 2), (("keep", "nothing-here"), 1), (("keep", A, B), 2),
                           (("keep", "--all", A), 2), (("keep", "--most"), 2)):
            rc, out = self.run_(*argv)
            self.assertEqual(rc, want, out)
        self.live = [row(pid=200)]
        rc, out = self.run_("keep", A)
        self.assertEqual(rc, 0)
        self.assertEqual(starts.load(self.d)[A]["auth"], WORK)

    def test_all_at_once(self):
        C = "c" * 8 + B[8:]
        for sid in (B, C):
            self.typed((-7000, f"workclaude --resume {sid}"))
        self.note((B, 101, 0, WORK, "claude"), (C, 102, 0, WORK, "claude"))
        got = self.note((A, 200, 9000, HOME, f"claude --resume {A}"), (B, 201, 9000, SIDE, f"claude --resume {B}"),
                        (C, 102, 0, WORK, "claude"))
        self.live = [row(pid=200, **got[200]), row(sessionId=B, pid=201, **got[201]),
                     row(sessionId=C, pid=102, **got[102])]
        self.assertEqual([bool(r["account_was"]) for r in self.live], [True, True, False])
        with mock.patch.object(engine.starts, "update", wraps=engine.starts.update) as wrote:
            rc, out = self.run_("keep", "--all")
        self.assertEqual((rc, wrote.call_count), (0, 1), out)
        recs = starts.load(self.d)
        self.assertEqual([recs[s]["auth"] for s in (A, B, C)], [HOME, SIDE, WORK])
        self.assertEqual([recs[s]["by"] == "kept" for s in (A, B, C)], [True, True, False])
        self.assertEqual(out.count(" stays on "), 2)
        self.live = self.live[2:]
        rc, out = self.run_("keep", "--all")
        self.assertEqual((rc, out), (0, "no session runs on another account than before - nothing to keep\n"))

    def test_all_but_one_it_cannot_read(self):
        self.live.append(row(sessionId=B, pid=201, account_was="work"))
        self.auths[201] = None
        rc, out = self.run_("keep", "--all")
        self.assertEqual(rc, 1, out)
        self.assertEqual(starts.load(self.d)[A]["auth"], HOME)
        self.assertIn(f"ccwho keep: {engine.brief.short_id(B)}: could not read", out)

    def test_all_with_a_list_it_could_not_read(self):
        # none marked, but not every session was read: that is no "nothing to keep"
        self.live = []
        with mock.patch.object(self.runner, "not_read_whole", return_value="one could not be read"):
            rc, out = self.run_("keep", "--all")
        self.assertEqual(rc, 4, out)
        self.assertIn("one could not be read", out)

    def test_one_whose_account_is_not_certain(self):
        self.typed((-7000, f"workclaude --resume {B}"))
        for auth, held in ((HOME, False), (WORK, True)):
            self.cache = {}
            with contextlib.suppress(FileNotFoundError):
                os.unlink(starts.path(self.d))
            engine._KEPT.clear()
            got = self.note((A, 300, -9500, SIDE, "claude"), (B, 200, 0, auth, f"claude --resume {B}"))
            entry = {"sessionId": B, "cwd": "/p"}
            self.assertIsNone(engine.restore_command(entry))
            self.live = [row(sessionId=B, pid=200, **got[200])]
            rc, out = self.run_("keep", B)
            self.assertEqual(rc, 0, out)
            self.assertNotIn("nothing to keep", out)
            self.assertEqual(starts.load(self.d)[B]["auth"], auth)
            self.assertEqual(engine.restore_command(entry) is None, held)
            self.assertEqual("its start command is not known" in out, held, out)


class TestSetupAndDoctor(Commands):
    def test_history_off_and_on(self):
        self.learned()
        with mock.patch.object(self.runner.setup, "gather", side_effect=AssertionError):
            rc, out = self.run_("setup", "--no-history")
            self.assertEqual(rc, 0, out)
            self.assertTrue(starts.is_off(self.d))
            with open(starts.path(self.d)) as fh:
                self.assertNotIn("workclaude", fh.read())
            self.assertEqual(self.run_("setup", "--history", "--no-history")[0], 2)
            self.assertEqual(self.run_("setup", "--history")[0], 0)
        self.assertFalse(starts.is_off(self.d))

    def check(self):
        return [c for c in self.runner.setup.doctor_checks({"starts": self.runner.starts_facts()})
                if c["name"] == "start words"]

    def test_one_account_hears_nothing(self):
        self.put("usage-names.json", {"login:x": "home"})
        self.note((A, 100, 0, HOME, "claude"))
        self.assertEqual(self.check(), [])

    def test_what_it_reads(self):
        self.learned()
        got, = self.check()
        self.assertTrue(got["ok"])
        self.assertIn("~/history", got["detail"])

    def test_no_times(self):
        with open(self.hist, "w") as fh:
            fh.write("workclaude\n")
        got, = self.check()
        self.assertFalse(got["ok"])
        self.assertIn("EXTENDED_HISTORY", got["fix"])
        self.assertIn("start words", self.runner.LIST_LEAVES_OUT)

    def test_off_and_none(self):
        starts.turn(self.d, False)
        got, = self.check()
        self.assertTrue(got["ok"])
        self.assertIn("--history", got["detail"])
        starts.turn(self.d, True)
        os.unlink(self.hist)
        got, = self.check()
        self.assertTrue(got["ok"])
        self.assertIn("bash", got["detail"])


class TestJson(World):
    def test_a_script_reads_the_word_and_the_account(self):
        rec = engine.session_record(row(start={"auth": WORK}, start_word="workclaude",
                                        account_was="work", account_now="home"), {"state": "off"})
        self.assertEqual((rec["start_word"], rec["account_was"]), ("workclaude", "work"))
        self.assertNotIn("start", rec)
        self.assertNotIn("f" * 16, json.dumps(rec))


class TestEveryTestModuleIsKeptAway(unittest.TestCase):
    def test_from_your_history(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for name in sorted(os.listdir(here)):
            if name.startswith("test_") and name.endswith(".py"):
                with open(os.path.join(here, name)) as fh:
                    text = fh.read()
                if "import ccwho" in text:
                    self.assertIn("import testkit", text, name)
        self.assertEqual(os.environ["CCWHO_HISTORY"], "")
        self.assertIsNone(engine.history_path())
        self.assertNotIn(os.path.expanduser("~/.ccwho"), engine.starts_dir())


if __name__ == "__main__":
    unittest.main()
