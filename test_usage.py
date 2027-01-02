"""Tests for ccwho_usage: subscription usage, read from each session's statusLine.

Claude Code hands a statusLine command `rate_limits` for the account the session
spends. ccwho records what it is given and never logs in, never calls the API and
never stores a credential. The fake token below must never come back out.
"""
import glob
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

import ccwho_usage as usage
import testkit  # noqa: F401 - no test reads your shell's history

TOKEN = "sk-ant-oat01-FAKE-0000-must-never-leave-the-read"
SID = "c82fa2db-2e28-425d-aecf-8db87808774b"
NOW = 1790340000.0
FIVE_RESET = 1790346600
WEEK_RESET = 1790830800


def iso(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%S.000Z")


def limits(five=5, week=1, five_reset=FIVE_RESET, week_reset=WEEK_RESET):
    return {"five_hour": {"used_percentage": five, "resets_at": five_reset},
            "seven_day": {"used_percentage": week, "resets_at": week_reset}}


class Home:
    """A fake $HOME with a machine login in ~/.claude.json, and a transcript."""

    def __init__(self, email="a@example.com", uuid="uuid-a"):
        self.dir = tempfile.mkdtemp()
        self.login(email, uuid)
        self.transcript = os.path.join(self.dir, "t.jsonl")
        open(self.transcript, "w").close()

    def login(self, email, uuid, config_dir=None):
        path = os.path.join(config_dir or self.dir, ".claude.json")
        with open(path, "w") as fh:
            json.dump({"oauthAccount": {"emailAddress": email, "accountUuid": uuid,
                                        "organizationName": "Org"},
                       "numStartups": 3}, fh)

    def add(self, *records):
        with open(self.transcript, "a") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")

    def payload(self, rate_limits=None, sid=SID):
        p = {"session_id": sid, "transcript_path": self.transcript,
             "cwd": "/x", "model": {"id": "claude-haiku"}}
        if rate_limits is not None:
            p["rate_limits"] = rate_limits
        return p


def reply(epoch):
    return {"type": "assistant", "timestamp": iso(epoch),
            "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}


def login_success(epoch):
    return {"type": "user", "timestamp": iso(epoch),
            "message": {"role": "user",
                        "content": "<local-command-stdout>Login successful</local-command-stdout>"}}


class TestRecord(unittest.TestCase):
    def setUp(self):
        self.h = Home()

    def rec(self, payload, env=None, previous=None, now=NOW):
        return usage.record(payload, env or {}, self.h.dir, now, previous)

    def test_a_reading_is_recorded_with_exact_fields(self):
        self.h.add(reply(NOW - 30))
        r = self.rec(self.h.payload(limits(5, 1)))
        self.assertEqual(r["session_id"], SID)
        self.assertEqual(r["received_at"], NOW)
        self.assertEqual(r["measured_at"], NOW - 30)
        self.assertEqual(r["rate_limits"], limits(5, 1))
        self.assertEqual(r["account"], {"kind": "login", "id": "login:uuid-a",
                                        "email": "a@example.com"})
        self.assertFalse(r["unsure"])

    def test_no_rate_limits_before_the_first_reply_records_nothing(self):
        self.assertIsNone(self.rec(self.h.payload()))

    def test_rate_limits_that_are_not_windows_record_nothing(self):
        for bad in ({}, [], "x", {"five_hour": "x"}, {"five_hour": {"used_percentage": "5"}},
                    {"five_hour": {"used_percentage": True, "resets_at": 1}}):
            self.assertIsNone(self.rec(self.h.payload(bad)), bad)

    def test_only_known_numeric_fields_are_kept(self):
        rl = limits()
        rl["five_hour"]["extra"] = "x"
        rl["surprise"] = {"used_percentage": 1, "resets_at": 2}
        r = self.rec(self.h.payload(rl))
        self.assertEqual(r["rate_limits"], limits())

    def test_one_window_alone_is_a_reading(self):
        r = self.rec(self.h.payload({"seven_day": {"used_percentage": 3, "resets_at": 9}}))
        self.assertEqual(r["rate_limits"], {"seven_day": {"used_percentage": 3, "resets_at": 9}})

    def test_idle_window_is_a_reading_not_missing(self):
        rl = {"five_hour": {"used_percentage": 0, "resets_at": None},
              "seven_day": {"used_percentage": 1, "resets_at": WEEK_RESET}}
        r = self.rec(self.h.payload(rl))
        self.assertEqual(r["rate_limits"]["five_hour"], {"used_percentage": 0, "resets_at": None})

    def test_bad_session_ids_are_refused(self):
        for sid in ("", "../x", "a/b", SID + "\n", "x" * 200, None, 5):
            self.assertIsNone(self.rec(self.h.payload(limits(), sid=sid)), repr(sid))

    def test_a_payload_that_is_not_a_dict_records_nothing(self):
        for p in (None, [], "x", 3):
            self.assertIsNone(self.rec(p))

    def test_token_session_is_its_fingerprint_and_the_token_is_nowhere(self):
        r = self.rec(self.h.payload(limits()), env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
        fp = hashlib.sha256(TOKEN.encode()).hexdigest()[:16]
        self.assertEqual(r["account"], {"kind": "token", "id": "token:" + fp})
        self.assertNotIn(TOKEN, json.dumps(r))
        self.assertNotIn(TOKEN[10:30], json.dumps(r))

    def test_token_wins_over_the_machine_login(self):
        """The harness spends the env token before the login - so must we."""
        r = self.rec(self.h.payload(limits()), env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
        self.assertEqual(r["account"]["kind"], "token")
        self.assertNotIn("a@example.com", json.dumps(r))

    def test_config_dir_login_is_read_from_that_dir(self):
        other = tempfile.mkdtemp()
        self.h.login("b@example.com", "uuid-b", config_dir=other)
        r = self.rec(self.h.payload(limits()), env={"CLAUDE_CONFIG_DIR": other})
        self.assertEqual(r["account"]["id"], "login:uuid-b")

    def test_missing_or_broken_login_is_unknown(self):
        os.remove(os.path.join(self.h.dir, ".claude.json"))
        r = self.rec(self.h.payload(limits()))
        self.assertEqual(r["account"], {"kind": "unknown", "id": None})
        with open(os.path.join(self.h.dir, ".claude.json"), "w") as fh:
            fh.write("{not json")
        r = self.rec(self.h.payload(limits()))
        self.assertEqual(r["account"], {"kind": "unknown", "id": None})

    def test_unreadable_transcript_gives_no_measured_time(self):
        p = self.h.payload(limits())
        p["transcript_path"] = os.path.join(self.h.dir, "gone.jsonl")
        self.assertIsNone(self.rec(p)["measured_at"])
        p["transcript_path"] = None
        self.assertIsNone(self.rec(p)["measured_at"])

    def test_measured_time_is_the_last_assistant_record(self):
        self.h.add(reply(NOW - 500), {"type": "user", "timestamp": iso(NOW - 10),
                                      "message": {"role": "user", "content": "hi"}},
                   reply(NOW - 100), {"type": "system", "timestamp": iso(NOW - 5)},
                   "not json at all")
        with open(self.h.transcript, "a") as fh:
            fh.write("{broken\n")
        self.assertEqual(self.rec(self.h.payload(limits()))["measured_at"], NOW - 100)

    def test_first_account_is_kept_across_readings(self):
        first = self.rec(self.h.payload(limits()))
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertEqual(again["first_account"], first["account"])
        self.assertEqual(again["first_seen"], NOW)
        self.assertFalse(again["unsure"])

    def test_machine_login_switch_makes_an_open_session_unsure(self):
        first = self.rec(self.h.payload(limits()))
        self.h.login("b@example.com", "uuid-b")
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertTrue(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-a")

    def test_login_inside_the_session_after_its_first_reading_adopts_the_new_account(self):
        first = self.rec(self.h.payload(limits()))
        self.h.login("b@example.com", "uuid-b")
        self.h.add(login_success(NOW + 30))
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertFalse(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-b")

    def test_a_login_before_the_first_reading_does_not_excuse_a_later_switch(self):
        self.h.add(login_success(NOW - 300))
        first = self.rec(self.h.payload(limits()))
        self.h.login("b@example.com", "uuid-b")
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertTrue(again["unsure"])

    def test_login_text_inside_a_tool_call_is_not_a_login(self):
        """This very session's transcript held '/login' in a grep command."""
        first = self.rec(self.h.payload(limits()))
        self.h.login("b@example.com", "uuid-b")
        self.h.add({"type": "assistant", "timestamp": iso(NOW + 20), "message": {
            "role": "assistant", "content": [{"type": "tool_use", "input": {
                "command": "grep '<local-command-stdout>Login successful'"}}]}},
            {"type": "user", "timestamp": iso(NOW + 21), "message": {
                "role": "user", "content": [{"type": "tool_result",
                                             "content": "<local-command-stdout>Login successful"}]}})
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertTrue(again["unsure"])

    def test_switching_back_clears_unsure(self):
        first = self.rec(self.h.payload(limits()))
        self.h.login("b@example.com", "uuid-b")
        mid = self.rec(self.h.payload(limits()), previous=first, now=NOW + 60)
        self.h.login("a@example.com", "uuid-a")
        back = self.rec(self.h.payload(limits()), previous=mid, now=NOW + 120)
        self.assertFalse(back["unsure"])

    def test_an_unknown_first_account_is_not_kept(self):
        """.claude.json mid-write on the first call must not make the session
        unsure for life."""
        os.remove(os.path.join(self.h.dir, ".claude.json"))
        first = self.rec(self.h.payload(limits()))
        self.h.login("a@example.com", "uuid-a")
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertFalse(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-a")

    def test_an_unknown_later_reading_keeps_the_first_account_and_is_not_a_switch(self):
        first = self.rec(self.h.payload(limits()))
        os.remove(os.path.join(self.h.dir, ".claude.json"))
        again = self.rec(self.h.payload(limits(6)), previous=first, now=NOW + 60)
        self.assertFalse(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-a")

    def test_a_previous_record_that_is_junk_is_ignored(self):
        for junk in ({"first_account": "x"}, {"first_seen": "x"}, [], "x"):
            r = self.rec(self.h.payload(limits()), previous=junk)
            self.assertEqual(r["first_account"], r["account"])


FP = hashlib.sha256(TOKEN.encode()).hexdigest()[:16]
PID = 52715


class TestTheClaudeProcessNamesTheAccount(unittest.TestCase):
    """#28: Claude Code gives the statusLine no CLAUDE_CODE_OAUTH_TOKEN (measured
    2026-09-28, 2.1.283). The claude that runs it has one, and says which account
    the session spends; ccwho is handed that claude's pid and its auth facts."""

    def setUp(self):
        self.h = Home()

    def rec(self, env=None, previous=None, now=NOW, pid=None, auth=None, five=5):
        return usage.record(self.h.payload(limits(five)), env or {}, self.h.dir, now,
                            previous, claude_pid=pid, claude_auth=auth)

    def test_the_claudes_token_names_a_token_session(self):
        r = self.rec(pid=PID, auth={"token_fp": FP})
        self.assertEqual(r["account"], {"kind": "token", "id": "token:" + FP})
        self.assertNotIn("a@example.com", json.dumps(r))

    def test_without_the_claudes_auth_the_login_is_read_as_before(self):     # control
        self.assertEqual(self.rec(pid=PID, auth={})["account"]["id"], "login:uuid-a")
        self.assertEqual(self.rec()["account"]["id"], "login:uuid-a")

    def test_a_token_in_the_own_env_still_wins(self):
        r = self.rec(env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, pid=PID,
                     auth={"token_fp": "0" * 16})
        self.assertEqual(r["account"]["id"], "token:" + FP)

    def test_the_claudes_config_dir_is_where_its_login_is_read(self):
        other = tempfile.mkdtemp()
        self.h.login("b@example.com", "uuid-b", config_dir=other)
        r = self.rec(pid=PID, auth={"config_dir": other})
        self.assertEqual(r["account"]["id"], "login:uuid-b")

    def test_the_own_config_dir_still_wins(self):
        other, third = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.h.login("b@example.com", "uuid-b", config_dir=other)
        self.h.login("c@example.com", "uuid-c", config_dir=third)
        r = self.rec(env={"CLAUDE_CONFIG_DIR": other}, pid=PID, auth={"config_dir": third})
        self.assertEqual(r["account"]["id"], "login:uuid-b")

    def test_the_claude_pid_is_recorded(self):
        self.assertEqual(self.rec(pid=PID, auth={})["claude_pid"], PID)
        self.assertIsNone(self.rec()["claude_pid"])

    def test_the_same_claude_keeps_its_first_account(self):                  # control
        first = self.rec(pid=PID, auth={})
        self.h.login("b@example.com", "uuid-b")
        again = self.rec(previous=first, now=NOW + 60, pid=PID, auth={})
        self.assertTrue(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-a")

    def test_a_new_claude_for_the_session_starts_its_account_again(self):
        """--resume in a new process with a token: the credential is read afresh."""
        first = self.rec(pid=PID, auth={})
        again = self.rec(previous=first, now=NOW + 60, pid=PID + 1, auth={"token_fp": FP})
        self.assertFalse(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "token:" + FP)
        self.assertEqual(again["first_seen"], NOW + 60)

    def test_a_reading_from_before_the_fix_takes_the_claudes_account(self):
        """The readings on disk named a token session's first account from the
        login: they carry no claude_pid, and must not keep that account."""
        old = self.rec()
        del old["claude_pid"]
        again = self.rec(previous=old, now=NOW + 60, pid=PID, auth={"token_fp": FP})
        self.assertFalse(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "token:" + FP)

    def test_a_login_reading_from_before_the_fix_keeps_its_account(self):
        """Only the token was missed before #28. A login session whose login was
        changed under it stays unsure: its claude still spends the old login."""
        old = self.rec()
        del old["claude_pid"]
        self.h.login("b@example.com", "uuid-b")
        again = self.rec(previous=old, now=NOW + 60, pid=PID, auth={})
        self.assertTrue(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "login:uuid-a")
        self.assertEqual(again["claude_pid"], PID)
        # and from now on its pid is known: a later new claude starts again
        later = self.rec(previous=again, now=NOW + 120, pid=PID + 1, auth={})
        self.assertFalse(later["unsure"])
        self.assertEqual(later["first_account"]["id"], "login:uuid-b")

    def test_no_claude_before_and_none_now_is_the_same_session(self):        # control
        first = self.rec()
        self.h.login("b@example.com", "uuid-b")
        again = self.rec(previous=first, now=NOW + 60)
        self.assertTrue(again["unsure"])

    def test_a_claude_that_can_no_longer_be_confirmed_is_not_a_new_one(self):
        """A reading without a pid (the parent could not be confirmed this time)
        is no evidence of a new process, nor of a switch: the account is unknown
        for that reading, which joins no account (review 3: a lasting gap would put
        another account's numbers under this one). The first account is kept."""
        first = self.rec(pid=PID, auth={"token_fp": FP})
        again = self.rec(previous=first, now=NOW + 60)
        self.assertEqual(again["first_account"]["id"], "token:" + FP)
        self.assertEqual(again["claude_pid"], PID)
        self.assertTrue(again["unsure"])
        self.assertEqual(again["account"], {"kind": "unknown", "id": None})

    def test_the_same_claude_read_without_its_auth_keeps_its_account(self):
        first = self.rec(pid=PID, auth={"token_fp": FP})
        again = self.rec(previous=first, now=NOW + 60, pid=PID, auth=None)
        self.assertTrue(again["unsure"])
        self.assertEqual(again["first_account"]["id"], "token:" + FP)
        self.assertEqual(again["account"], {"kind": "unknown", "id": None})

    def test_the_same_claude_read_with_no_token_is_a_switch(self):           # control
        """A readable environment without the token is evidence, not a gap."""
        first = self.rec(pid=PID, auth={"token_fp": FP})
        again = self.rec(previous=first, now=NOW + 60, pid=PID, auth={})
        self.assertTrue(again["unsure"])
        self.assertEqual(again["account"]["id"], "login:uuid-a")

    def test_a_claude_counts_only_when_its_environment_was_read(self):
        """A pid whose environment could not be read confirms nothing: it is not
        stored, not a new process, and not a switch."""
        first = self.rec(pid=PID, auth={"token_fp": FP})
        again = self.rec(previous=first, now=NOW + 60, pid=PID + 1, auth=None)
        self.assertEqual(again["account"], {"kind": "unknown", "id": None})
        self.assertEqual(again["first_account"]["id"], "token:" + FP)
        self.assertEqual(again["claude_pid"], PID)
        self.assertTrue(again["unsure"])

    def test_a_first_read_that_fails_stores_no_pid(self):
        """Else the login becomes the first account of a token session's claude,
        and every later read that does see the token is unsure."""
        a = self.rec(pid=PID, auth=None)
        self.assertEqual(a["account"]["id"], "login:uuid-a")                # as before
        self.assertIsNone(a["claude_pid"])
        b = self.rec(previous=a, now=NOW + 60, pid=PID, auth={"token_fp": FP})
        self.assertFalse(b["unsure"])
        self.assertEqual(b["first_account"]["id"], "token:" + FP)

    def test_a_pid_that_is_not_a_pid_is_no_claude(self):
        first = self.rec(pid=PID, auth={"token_fp": FP})
        for bad in (0, -1, 1, True, "52715", 10 ** 8):
            again = self.rec(previous=first, now=NOW + 60, pid=bad, auth=None)
            self.assertEqual(again["account"], {"kind": "unknown", "id": None}, repr(bad))
            self.assertTrue(again["unsure"], repr(bad))
            self.assertEqual(again["claude_pid"], PID, repr(bad))
            fresh = self.rec(pid=bad, auth={"token_fp": FP})
            self.assertIsNone(fresh["claude_pid"], repr(bad))
            # the auth of an unconfirmed claude is never used
            self.assertEqual(fresh["account"]["id"], "login:uuid-a", repr(bad))

    def test_the_own_env_token_still_wins_in_a_gap(self):
        first = self.rec(pid=PID, auth={"token_fp": "0" * 16})
        again = self.rec(env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, previous=first,
                         now=NOW + 60, pid=PID, auth=None)
        self.assertEqual(again["account"]["id"], "token:" + FP)

    def test_a_gap_joins_no_account_and_the_next_reading_joins_again(self):
        first = self.rec(pid=PID, auth={"token_fp": FP})
        gap = self.rec(previous=first, now=NOW + 60, pid=PID, auth=None, five=70)
        self.assertEqual(usage.accounts([gap], NOW + 60), [])
        self.assertEqual(usage.session_accounts([gap]), {})
        back = self.rec(previous=gap, now=NOW + 120, pid=PID, auth={"token_fp": FP})  # control
        self.assertFalse(back["unsure"])
        self.assertEqual(back["first_account"]["id"], "token:" + FP)
        self.assertEqual(back["first_seen"], NOW)
        self.assertEqual([r["id"] for r in usage.accounts([back], NOW + 120)], ["token:" + FP])

    def test_an_unsure_session_stays_out_through_a_gap(self):
        first = self.rec(pid=PID, auth={"token_fp": FP})
        mid = self.rec(previous=first, now=NOW + 60, pid=PID, auth={})
        self.assertTrue(mid["unsure"])
        gap = self.rec(previous=mid, now=NOW + 120, pid=PID, auth=None)
        self.assertTrue(gap["unsure"])
        self.assertEqual(usage.accounts([gap], NOW + 120), [])

    def test_a_stored_pid_that_is_not_a_pid_is_no_claude(self):
        for bad in ("52715", True, 0, -3, 10 ** 8, None):
            old = self.rec()
            old["claude_pid"] = bad
            again = self.rec(previous=old, now=NOW + 60)
            self.assertEqual(again["account"]["id"], "login:uuid-a", repr(bad))
            self.assertIsNone(again["claude_pid"], repr(bad))
            self.assertFalse(again["unsure"], repr(bad))

    def test_a_token_session_never_confirmed_keeps_its_first_seen(self):
        """The migration is for readings from before #28 only - those carry no
        claude_pid key. A token read from the own env, never confirmed, is not one."""
        env = {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}
        a = self.rec(env=env)
        b = self.rec(env=env, previous=a, now=NOW + 60)
        self.assertEqual(b["first_seen"], NOW)
        self.assertEqual(b["first_account"]["id"], "token:" + FP)


def reading(account_id, five=None, week=None, measured=None, received=NOW, unsure=False,
            sid=SID, kind="login", email="a@example.com"):
    rl = {}
    if five is not None:
        rl["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
    if week is not None:
        rl["seven_day"] = {"used_percentage": week[0], "resets_at": week[1]}
    acct = {"kind": kind, "id": account_id}
    if kind == "login":
        acct["email"] = email
    return {"v": 1, "session_id": sid, "received_at": received, "measured_at": measured,
            "rate_limits": rl, "account": acct, "first_account": acct,
            "first_seen": received, "login_at": None, "unsure": unsure}


def no_age(w):
    """A window without its age: the tests below are about the value; age has
    its own tests (TestWindowAge)."""
    return {k: v for k, v in w.items() if k != "age"}


class TestAccounts(unittest.TestCase):
    def test_one_row_per_account_id(self):
        rows = usage.accounts([reading("login:a", five=(5, FIVE_RESET)),
                               reading("token:1", five=(9, FIVE_RESET), kind="token")], NOW)
        self.assertEqual(sorted(r["id"] for r in rows), ["login:a", "token:1"])

    def test_newest_measurement_wins_not_newest_receipt(self):
        busy = reading("login:a", five=(60, FIVE_RESET), measured=NOW - 10, received=NOW - 10)
        idle = reading("login:a", five=(5, FIVE_RESET), measured=NOW - 3000, received=NOW,
                       sid="idle")
        row, = usage.accounts([busy, idle], NOW)
        self.assertEqual(no_age(row["five_hour"]), {"state": "ok", "pct": 60, "resets_at": FIVE_RESET})
        self.assertEqual(row["age"], 10)

    def test_without_measurements_the_highest_in_a_window_wins(self):
        a = reading("login:a", five=(60, FIVE_RESET), received=NOW - 100)
        b = reading("login:a", five=(5, FIVE_RESET), received=NOW, sid="b")
        row, = usage.accounts([a, b], NOW)
        self.assertEqual(row["five_hour"]["pct"], 60)

    def test_a_later_window_beats_a_higher_number_in_an_older_one(self):
        old = reading("login:a", five=(90, FIVE_RESET - 18000), measured=NOW - 20000)
        new = reading("login:a", five=(2, FIVE_RESET), measured=NOW - 100, sid="n")
        row, = usage.accounts([old, new], NOW)
        self.assertEqual(no_age(row["five_hour"]), {"state": "ok", "pct": 2, "resets_at": FIVE_RESET})

    def test_windows_are_chosen_separately(self):
        a = reading("login:a", five=(10, FIVE_RESET), measured=NOW - 10)
        b = reading("login:a", week=(40, WEEK_RESET), measured=NOW - 5000, sid="b")
        row, = usage.accounts([a, b], NOW)
        self.assertEqual(row["five_hour"]["pct"], 10)
        self.assertEqual(row["seven_day"]["pct"], 40)

    def test_a_window_past_its_reset_is_expired_never_a_number(self):
        r = reading("login:a", five=(80, NOW - 60), week=(30, WEEK_RESET), measured=NOW - 4000)
        row, = usage.accounts([r], NOW)
        self.assertEqual(no_age(row["five_hour"]), {"state": "expired", "resets_at": NOW - 60})
        self.assertNotIn("pct", row["five_hour"])
        self.assertEqual(row["seven_day"]["state"], "ok")

    def test_an_idle_reading_measured_after_the_reset_is_the_new_window(self):
        old = reading("login:a", five=(60, NOW - 1000), measured=NOW - 2000)
        idle = reading("login:a", five=(0, None), measured=NOW - 500, sid="i")
        row, = usage.accounts([old, idle], NOW)
        self.assertEqual(no_age(row["five_hour"]), {"state": "ok", "pct": 0, "resets_at": None})

    def test_an_idle_reading_measured_before_the_reset_leaves_it_expired(self):
        old = reading("login:a", five=(60, NOW - 1000), measured=NOW - 2000)
        idle = reading("login:a", five=(0, None), measured=NOW - 1500, sid="i")
        row, = usage.accounts([old, idle], NOW)
        self.assertEqual(row["five_hour"]["state"], "expired")

    def test_reset_times_a_few_seconds_apart_are_one_window(self):
        old = reading("login:a", five=(5, FIVE_RESET + 1), measured=NOW - 3000)
        new = reading("login:a", five=(60, FIVE_RESET), measured=NOW - 10, sid="n")
        row, = usage.accounts([old, new], NOW)
        self.assertEqual(row["five_hour"]["pct"], 60)

    def test_reset_times_hours_apart_are_different_windows(self):
        old = reading("login:a", five=(90, FIVE_RESET - 5 * 3600), measured=NOW - 10)
        new = reading("login:a", five=(2, FIVE_RESET), measured=NOW - 3000, sid="n")
        row, = usage.accounts([old, new], NOW)
        self.assertEqual(row["five_hour"]["pct"], 2)

    def test_a_measured_reading_beats_an_unmeasured_one_in_the_same_window(self):
        """Without a transcript time a reading cannot be placed; it only counts
        when no reading of that window can be."""
        timed = reading("login:a", five=(10, FIVE_RESET), measured=NOW - 3000)
        untimed = reading("login:a", five=(50, FIVE_RESET), received=NOW, sid="u")
        row, = usage.accounts([timed, untimed], NOW)
        self.assertEqual(row["five_hour"]["pct"], 10)

    def test_idle_window_reads_as_zero_with_no_reset(self):
        r = reading("login:a", five=(0, None), measured=NOW - 10)
        row, = usage.accounts([r], NOW)
        self.assertEqual(no_age(row["five_hour"]), {"state": "ok", "pct": 0, "resets_at": None})

    def test_unsure_and_unknown_readings_join_no_account(self):
        rows = usage.accounts([reading("login:a", five=(5, FIVE_RESET), unsure=True),
                               reading(None, five=(5, FIVE_RESET), kind="unknown")], NOW)
        self.assertEqual(rows, [])

    def test_the_session_counts_its_account_by_first_account(self):
        """After an in-session /login the record's first_account is the new one."""
        r = reading("login:a", five=(5, FIVE_RESET))
        r["first_account"] = {"kind": "login", "id": "login:b", "email": "b@example.com"}
        row, = usage.accounts([r], NOW)
        self.assertEqual(row["id"], "login:b")
        self.assertEqual(row["email"], "b@example.com")

    def test_sessions_are_counted(self):
        rows = usage.accounts([reading("login:a", five=(5, FIVE_RESET), sid=s)
                               for s in ("x", "y", "z")], NOW)
        self.assertEqual(rows[0]["sessions"], 3)

    def test_labels_are_display_only(self):
        rows = usage.accounts([reading("login:a", five=(5, FIVE_RESET)),
                               reading("token:1", five=(9, FIVE_RESET), kind="token")],
                              NOW, labels={"login:a": "work", "token:1": "work"})
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["label"] for r in rows}, {"work"})

    def test_default_label_is_email_or_short_token(self):
        rows = {r["id"]: r for r in usage.accounts(
            [reading("login:a", five=(5, FIVE_RESET)),
             reading("token:0123456789abcdef", five=(9, FIVE_RESET), kind="token")], NOW)}
        self.assertEqual(rows["login:a"]["label"], "a@example.com")
        self.assertEqual(rows["token:0123456789abcdef"]["label"], "token 01234567")


class TestLoadReadings(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def put(self, name, obj, age=0):
        path = os.path.join(self.dir, name)
        with open(path, "w") as fh:
            fh.write(obj if isinstance(obj, str) else json.dumps(obj))
        os.utime(path, (NOW - age, NOW - age))
        return path

    def test_reads_every_reading(self):
        self.put(SID + ".json", reading("login:a", five=(5, FIVE_RESET)))
        self.put("other.json", reading("login:b", five=(5, FIVE_RESET), sid="other"))
        self.assertEqual(len(usage.load_readings(self.dir, NOW)), 2)

    def test_corrupt_files_are_skipped_and_the_rest_kept(self):
        self.put("bad.json", "{nope")
        self.put("list.json", "[]")
        self.put("good.json", reading("login:a", five=(5, FIVE_RESET)))
        self.assertEqual(len(usage.load_readings(self.dir, NOW)), 1)

    def test_a_session_whose_reading_cannot_be_read_is_named(self):
        # the cause is kept: `ls --json` says "unreadable", not "no reading yet"
        # (outside voice 2). A file kept for an earlier account (retired) is not
        # the session's reading now, and an old one is no reading at all
        self.put("bad.json", "{nope")
        self.put("list.json", "[]")
        self.put("nolimits.json", dict(reading("login:a"), rate_limits=None))
        self.put("kept.token-1.json", "{nope")
        self.put("good.json", reading("login:a", five=(5, FIVE_RESET)))
        self.put("old.json", reading("login:a", five=(5, FIVE_RESET),
                                     received=NOW - 14 * 86400 - 60))
        bad = set()
        self.assertEqual(len(usage.load_readings(self.dir, NOW, bad=bad)), 1)
        self.assertEqual(bad, {"bad", "list", "nolimits"})

    def test_older_than_two_weeks_is_ignored(self):
        # owner, 2026-10-03: an account is kept two weeks after its last
        # reading - past a weekly reset, and not forever
        self.put("old.json", reading("login:a", five=(5, FIVE_RESET),
                                     received=NOW - 14 * 86400 - 60))
        self.put("new.json", reading("login:b", five=(5, FIVE_RESET), sid="b",
                                     received=NOW - 14 * 86400 + 60))       # control
        self.assertEqual([r["session_id"] for r in usage.load_readings(self.dir, NOW)], ["b"])

    def test_temp_files_and_other_names_are_not_readings(self):
        self.put(SID + ".json.123.tmp", reading("login:a", five=(5, FIVE_RESET)))
        self.put("notes.txt", "x")
        self.assertEqual(usage.load_readings(self.dir, NOW), [])

    def test_missing_dir_is_no_readings(self):
        self.assertEqual(usage.load_readings(os.path.join(self.dir, "nope"), NOW), [])

    def test_prune_names_files_older_than_two_weeks_only(self):
        self.put("old.json", "{}", age=14 * 86400 + 60)
        self.put("new.json", "{}", age=60)
        self.put("week.json", "{}", age=13 * 86400)                       # control
        self.put("old.json.1.tmp", "{}", age=14 * 86400 + 60)
        self.assertEqual(sorted(usage.prune(self.dir, NOW)), ["old.json", "old.json.1.tmp"])


class TestEveryIdAQueryNames(unittest.TestCase):
    """`ccwho usage name` tells no account (1) from several (2): matching_ids
    gives them all (review 3 of the CLI revamp, slice 3b)."""

    def test_an_exact_id_is_that_one_alone(self):
        # though it is also the start of another
        self.assertEqual(usage.matching_ids("token:abc", ["token:abc", "token:abcd"]),
                         ["token:abc"])

    def test_no_query_names_none(self):
        self.assertEqual(usage.matching_ids("", ["login:a"]), [])

    def test_a_start_names_every_id_it_starts(self):                       # control
        self.assertEqual(usage.matching_ids("token:ab", ["token:abc", "token:abd", "login:x"]),
                         ["token:abc", "token:abd"])


class TestLabels(unittest.TestCase):
    def test_name_by_exact_id_or_unique_prefix(self):
        ids = ["token:0123456789abcdef", "login:uuid-a"]
        self.assertEqual(usage.resolve_id("token:0123", ids), "token:0123456789abcdef")
        self.assertEqual(usage.resolve_id("login:uuid-a", ids), "login:uuid-a")
        self.assertEqual(usage.resolve_id("0123", ids), "token:0123456789abcdef")

    def test_ambiguous_or_unknown_is_none(self):
        ids = ["token:01aa", "token:01bb"]
        self.assertIsNone(usage.resolve_id("token:01", ids))
        self.assertIsNone(usage.resolve_id("zz", ids))
        self.assertIsNone(usage.resolve_id("", ids))


class TestACopiedTagNamesTheAccount(unittest.TestCase):
    def test_the_brand_of_a_tag_is_no_part_of_the_id(self):
        # "ant:c0b0" is what a row says: `ccwho usage name ant:c0b0 work`
        ids = ["login:a", "token:c0b0beef"]
        self.assertEqual(usage.resolve_id("ant:c0b0", ids), "token:c0b0beef")
        self.assertEqual(usage.resolve_id("c0b0", ids), "token:c0b0beef")      # control
        self.assertIsNone(usage.resolve_id("ant:", ids))
        self.assertIsNone(usage.resolve_id("ant:", ["login:a"]))          # a brand is no id
        self.assertEqual(usage.resolve_id("token:c0b0beef", ids), "token:c0b0beef")


class TestFormat(unittest.TestCase):
    def test_a_row_reads_label_windows_and_age(self):
        row = {"id": "login:a", "label": "a@example.com", "sessions": 2, "age": 180,
               "five_hour": {"state": "ok", "pct": 42, "resets_at": FIVE_RESET},
               "seven_day": {"state": "expired", "resets_at": NOW - 60}}
        line = usage.format_row(row, NOW)
        self.assertIn("a@example.com", line)
        self.assertIn("5h 42%", line)
        self.assertIn("7d expired", line)
        self.assertIn("3m ago", line)

    def test_a_reset_more_than_a_day_ago_says_its_day(self):
        row = {"id": "x", "label": "x", "sessions": 1, "age": 4 * 86400,
               "five_hour": {"state": "expired", "resets_at": NOW - 3 * 86400},
               "seven_day": {"state": "expired", "resets_at": NOW - 60}}
        line = usage.format_row(row, NOW)
        day = _time.strftime("%a%H:%M", _time.localtime(NOW - 3 * 86400))
        self.assertIn(f"5h expired (reset {day})", line)
        self.assertIn("7d expired (reset " + _time.strftime("%H:%M", _time.localtime(NOW - 60))
                      + ")", line)                                         # control

    def test_a_missing_window_is_a_dash(self):
        row = {"id": "x", "label": "x", "sessions": 1, "age": 5,
               "five_hour": None, "seven_day": {"state": "ok", "pct": 1, "resets_at": None}}
        line = usage.format_row(row, NOW)
        self.assertIn("5h —", line)
        self.assertIn("7d 1%", line)


class TestStaysLight(unittest.TestCase):
    def test_the_module_imports_nothing_heavy(self):
        import subprocess
        out = subprocess.run([sys.executable, "-c",
                              "import sys, ccwho_usage; print('textual' in sys.modules)"],
                             capture_output=True, text=True,
                             cwd=os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(out.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------------ slice C: display
H5, D7 = 18000, 604800


def acct_row(aid, five=None, week=None, kind="login", email="a@example.com",
             age=10, five_age=None, week_age=None, sessions=1):
    def win(w, a):
        if w is None:
            return None
        if w == "expired":
            return {"state": "expired", "resets_at": NOW - 60, "age": a}
        pct, reset = w
        return {"state": "ok", "pct": pct, "resets_at": reset, "age": a}
    return {"id": aid, "kind": kind, "email": email if kind == "login" else "",
            "label": "", "brand": "ant", "sessions": sessions, "age": age,
            "five_hour": win(five, age if five_age is None else five_age),
            "seven_day": win(week, age if week_age is None else week_age)}


def snap(rows, sessions=None, state="ok", labels=None):
    names = usage.short_names(rows, labels or {})
    return {"state": state, "accounts": usage.ordered(rows, names), "names": names,
            "sessions": sessions or {}, "now": NOW, "labels": dict(labels or {})}


def text(lines):
    return usage.plain(lines)


class TestPace(unittest.TestCase):
    def test_elapsed_is_the_share_of_the_window_gone(self):
        self.assertEqual(usage.elapsed_pct("five_hour", NOW + 0.4 * H5, NOW), 60)
        self.assertEqual(usage.elapsed_pct("seven_day", NOW + 0.7 * D7, NOW), 30)

    def test_elapsed_is_clamped_and_none_without_a_reset(self):
        self.assertEqual(usage.elapsed_pct("five_hour", NOW - 10, NOW), 100)
        self.assertEqual(usage.elapsed_pct("five_hour", NOW + 3 * H5, NOW), 0)
        self.assertIsNone(usage.elapsed_pct("five_hour", None, NOW))
        self.assertIsNone(usage.elapsed_pct("nope", NOW + 10, NOW))

    def test_arrow_up_red_when_faster_than_time_down_green_otherwise(self):
        self.assertEqual(usage.pace_arrow(67, 40), ("↑", "red"))
        self.assertEqual(usage.pace_arrow(40, 40), ("↓", "green"))
        self.assertEqual(usage.pace_arrow(10, 60), ("↓", "green"))
        self.assertIsNone(usage.pace_arrow(0, None))

    def test_the_used_number_warms_at_80_and_95(self):
        self.assertEqual(usage.used_style(79.9, "dim"), "dim")
        self.assertEqual(usage.used_style(80, "dim"), "yellow")
        self.assertEqual(usage.used_style(95, "plain"), "byellow")


class TestShortNames(unittest.TestCase):
    def test_email_local_part_and_four_hex(self):
        rows = [acct_row("login:u1", email="taylor@example.com"),
                acct_row("token:0123456789abcdef", kind="token")]
        self.assertEqual(usage.short_names(rows, {}),
                         {"login:u1": "taylor", "token:0123456789abcdef": "0123"})

    def test_clashing_emails_grow_to_the_domain_then_the_whole_address(self):
        rows = [acct_row("login:u1", email="taylor@example.com"),
                acct_row("login:u2", email="taylor@work.com"),
                acct_row("login:u3", email="ann@x.com")]
        names = usage.short_names(rows, {})
        self.assertEqual(names["login:u1"], "taylor@example")
        self.assertEqual(names["login:u2"], "taylor@work")
        self.assertEqual(names["login:u3"], "ann")
        rows = [acct_row("login:u1", email="a@x.com"), acct_row("login:u2", email="a@x.org")]
        names = usage.short_names(rows, {})
        self.assertEqual(sorted(names.values()), ["a@x.com", "a@x.org"])

    def test_clashing_tokens_grow_by_two_hex(self):
        rows = [acct_row("token:1a2b3c4d", kind="token"), acct_row("token:1a2b9f00", kind="token")]
        self.assertEqual(sorted(usage.short_names(rows, {}).values()), ["1a2b3c", "1a2b9f"])

    def test_a_label_wins_and_equal_labels_get_the_short_id(self):
        rows = [acct_row("login:u1", email="taylor@example.com"),
                acct_row("token:1a2b3c4d", kind="token")]
        names = usage.short_names(rows, {"login:u1": "work", "token:1a2b3c4d": "work"})
        self.assertEqual(names, {"login:u1": "work taylor", "token:1a2b3c4d": "work 1a2b"})
        self.assertEqual(usage.short_names(rows, {"login:u1": "me"})["login:u1"], "me")

    def test_every_name_is_unique(self):
        rows = [acct_row(f"token:{i:04x}{i:04x}", kind="token") for i in range(40)]
        names = usage.short_names(rows, {})
        self.assertEqual(len(set(names.values())), 40)


class TestNameChange(unittest.TestCase):
    """What a new name does to the stored names (name_change): one rule for
    the list's name box and `ccwho usage name`. Pure: the caller gives the
    accounts on the line and the stored names; nothing here reads a file."""

    T1, T2, LOGIN, CODEX = "token:6150b01e", "token:c0b0fe42", "login:u1", "codex:codex"

    def rows(self):
        return [acct_row(self.LOGIN, email="taylor@example.com"),
                acct_row(self.T1, kind="token"), acct_row(self.T2, kind="token"),
                {"id": self.CODEX, "kind": "codex", "brand": "oai", "email": "",
                 "label": "codex"}]

    def change(self, label, aid=None, labels=None, rows=None):
        return usage.name_change(label, aid or self.T1, self.rows() if rows is None else rows,
                                 {} if labels is None else labels)

    def test_a_name_is_stored_without_the_spaces_around_it(self):
        self.assertEqual(self.change("  work \n"), ("set", {self.T1: "work"}))

    def test_the_other_stored_names_are_kept_and_the_input_is_not_changed(self):
        stored = {self.T2: "home"}
        self.assertEqual(self.change("work", labels=stored),
                         ("set", {self.T1: "work", self.T2: "home"}))
        self.assertEqual(stored, {self.T2: "home"})

    def test_the_stored_name_again_writes_nothing(self):
        self.assertEqual(self.change("work", labels={self.T1: "work"}), ("same", None))
        self.assertEqual(self.change(" work ", labels={self.T1: "work"}), ("same", None))

    def test_an_empty_name_removes_the_stored_one(self):
        self.assertEqual(self.change("", labels={self.T1: "work", self.T2: "home"}),
                         ("removed", {self.T2: "home"}))
        self.assertEqual(self.change("   ", labels={self.T1: "work"}), ("removed", {}))

    def test_an_empty_name_for_an_account_with_no_name_writes_nothing(self):   # control
        self.assertEqual(self.change(""), ("same", None))

    def test_the_accounts_own_name_is_no_name(self):
        # its hash, or the name in its email: what it shows with no name stored
        self.assertEqual(self.change("6150"), ("same", None))
        self.assertEqual(self.change("6150", labels={self.T1: "work"}), ("removed", {}))
        self.assertEqual(self.change("taylor", aid=self.LOGIN, labels={self.LOGIN: "me"}),
                         ("removed", {}))

    def test_a_colon_is_refused(self):
        self.assertEqual(self.change("work:max"),
                         ("refused", 'a name cannot hold ":" - it would read as a brand'
                                     " (ant:, oai:)"))

    def test_16_cells_at_most(self):
        self.assertEqual(self.change("a" * 16), ("set", {self.T1: "a" * 16}))       # control
        self.assertEqual(self.change("a" * 17), ("refused", "a name is 16 characters at most"))

    def test_the_limit_counts_cells_not_characters(self):
        self.assertEqual(self.change("名" * 8), ("set", {self.T1: "名" * 8}))        # 16 cells
        self.assertEqual(self.change("名" * 9), ("refused", "a name is 16 characters at most"))

    def test_a_longer_name_that_is_stored_already_stays(self):
        old = "x" * 30
        self.assertEqual(self.change(old, labels={self.T1: old}), ("same", None))

    def test_control_characters_are_refused(self):
        for bad in ("wo\x1b[31mrk", "wo\trk", "wo\nrk", "work\x7f1"):
            self.assertEqual(self.change(bad),
                             ("refused", "a name cannot hold control characters"), bad)

    def test_characters_that_do_not_show_are_refused(self):
        # review of slice 1: "work" with a zero-width space after it looked
        # like another account's "work" and passed; a lone surrogate (a byte of
        # the command line that is no text) stopped the command when it printed
        for bad in ("work\u200b", "\u200b", "wo\u202erk", "work\udcff"):
            self.assertEqual(self.change(bad, labels={self.T2: "work"}),
                             ("refused", "a name cannot hold control characters"), ascii(bad))

    def test_a_joiner_is_part_of_a_name(self):
        # an emoji made of two, a Persian word: the joiner between them is
        # text. Review 2 of slice 1: "control characters" was the wrong word
        # for it, and a refusal the wrong answer
        coder = "dev \U0001F469\u200d\U0001F4BB"
        self.assertEqual(self.change(coder), ("set", {self.T1: coder}))
        self.assertEqual(self.change("\u0645\u06cc\u200c\u0631\u0648\u0645"),
                         ("set", {self.T1: "\u0645\u06cc\u200c\u0631\u0648\u0645"}))

    def test_a_name_with_nothing_to_see_is_refused(self):
        # an accent or a ring with no letter under it, a selector alone, a
        # joiner alone
        for blank in ("\u0301", "\u20dd", "\ufe0f", "\u200d", "\u0301\u0300", "\u200d \u200c"):
            self.assertEqual(self.change(blank),
                             ("refused", "a name must hold a character that shows"), ascii(blank))
        # control: a letter, a number, a sign and a symbol each show
        for shows in ("\u00e9", "42", "!?", "+", "\u2764"):
            self.assertEqual(self.change(shows), ("set", {self.T1: shows}), ascii(shows))

    def test_what_shows_makes_another_name(self):
        # nothing of a name is dropped when two are compared. Review 3 of
        # slice 1: a comparison that dropped the marks made Thai "team" the
        # name of the account called "Tim"; review 4: one that dropped format
        # characters made two flags one name. A mark, a joiner and a selector
        # change what is drawn
        for typed, theirs in (("\u0e17\u0e35\u0e21", "\u0e17\u0e34\u0e21"),     # Thai: team, Tim
                              ("\u092a\u0941\u0932", "\u092a\u0932"),           # Hindi: bridge, moment
                              ("1\ufe0f\u20e3", "1"),                             # a keycap, a digit
                              ("x\u0304", "x"),                                   # x with a line over it
                              ("r\u00e9sum\u00e9", "resume"),
                              # a woman at a computer (one sign), a woman and a computer
                              ("\U0001F469\u200d\U0001F4BB", "\U0001F469\U0001F4BB"),
                              ("\u2764\ufe0f", "\u2764")):       # a red heart, a plain one
            self.assertEqual(self.change(typed, labels={self.T2: theirs})[0], "set", ascii(typed))

    def test_the_spaces_of_a_stored_name_make_no_other_name(self):
        # stored before names were kept with single spaces
        for stored in ("work\u00a0max", "work  max"):
            self.assertEqual(self.change("work max", labels={self.T2: stored}),
                             ("refused", f"ant:c0b0 is called {stored} already"
                                         " - choose another name"), ascii(stored))
        self.assertEqual(self.change("workmax", labels={self.T2: "work max"})[0], "set")   # control

    def test_a_letter_in_another_unicode_form_is_the_same_letter(self):
        one, two = "caf\u00e9", "cafe\u0301"         # é as one character, and as e + accent
        self.assertEqual(self.change(two), ("set", {self.T1: one}))
        self.assertEqual(self.change(two, labels={self.T1: one}), ("same", None))
        self.assertEqual(self.change(two, labels={self.T2: one}),
                         ("refused", f"ant:c0b0 is called {one} already - choose another name"))
        # a name stored in the other form, before this rule: still the same name
        self.assertEqual(self.change(one, labels={self.T2: two}),
                         ("refused", f"ant:c0b0 is called {two} already - choose another name"))

    def test_a_stored_name_that_breaks_a_rule_stays_when_it_is_given_again(self):
        for old in ("wo\u200brk", "cafe\u0301", "work\u00a0max", "work:max"):
            self.assertEqual(self.change(old, labels={self.T1: old}), ("same", None), ascii(old))

    def test_the_spaces_inside_a_name_are_single_spaces(self):
        # a no-break space looks like a space: one name, not two
        self.assertEqual(self.change("work\u00a0 max"), ("set", {self.T1: "work max"}))
        self.assertEqual(self.change("work\u00a0max", labels={self.T2: "work max"}),
                         ("refused", "ant:c0b0 is called work max already - choose another name"))

    def test_a_stored_value_that_is_no_name_does_not_stop_a_change(self):
        # a file edited by hand: the odd value stays, and is no name in use
        odd = {self.T2: ["x"], "token:gone0000": 7}
        self.assertEqual(self.change("work", labels=odd), ("set", dict(odd, **{self.T1: "work"})))
        self.assertEqual(self.change("", aid=self.T2, labels=odd), ("same", None))

    def test_a_name_another_account_on_the_line_has_is_refused(self):
        self.assertEqual(self.change("work", labels={self.T2: "work"}),
                         ("refused", "ant:c0b0 is called work already - choose another name"))

    def test_capital_letters_do_not_make_a_name_another_one(self):
        self.assertEqual(self.change("WORK", labels={self.T2: "work"}),
                         ("refused", "ant:c0b0 is called work already - choose another name"))

    def test_another_accounts_own_name_is_refused(self):
        self.assertEqual(self.change("c0b0"),
                         ("refused", "ant:c0b0 is called c0b0 already - choose another name"))
        self.assertEqual(self.change("Taylor"),
                         ("refused", "ant:taylor is called taylor already - choose another name"))
        self.assertEqual(self.change("codex"),
                         ("refused", "oai:codex is called codex already - choose another name"))

    def test_another_accounts_own_name_under_its_stored_name_is_refused(self):
        # c0b0 is called home: its hash is still its own, and comes back when
        # the name is removed
        self.assertEqual(self.change("c0b0", labels={self.T2: "home"}),
                         ("refused", "ant:c0b0 is called c0b0 already - choose another name"))

    def test_a_name_from_before_a_clash_was_resolved_is_refused(self):
        # two tokens that start alike show 6 hex; the 4 hex is still theirs
        rows = [acct_row("token:1a2b3c4d", kind="token"), acct_row("token:1a2b9f00", kind="token"),
                acct_row(self.T1, kind="token")]
        self.assertEqual(sorted(usage.short_names(rows[:2], {}).values()), ["1a2b3c", "1a2b9f"])
        self.assertEqual(self.change("1a2b", rows=rows),
                         ("refused", "ant:1a2b3c is called 1a2b already - choose another name"))
        self.assertEqual(self.change("1a2b9f", rows=rows),
                         ("refused", "ant:1a2b9f is called 1a2b9f already - choose another name"))

    def test_the_name_another_account_shows_now_is_refused(self):
        # two names stored alike before this rule show with their own name
        # after them: that whole name is taken too
        alike = {self.T2: "work", self.LOGIN: "work"}
        self.assertEqual(usage.short_names(self.rows(), alike)[self.T2], "work c0b0")
        self.assertEqual(self.change("work c0b0", labels=alike),
                         ("refused", "ant:c0b0 is called work c0b0 already - choose another name"))

    def test_a_name_two_accounts_have_already_is_refused_for_a_third(self):
        # stored alike before this rule: each shows "work <its own name>", and
        # the plain "work" is still theirs
        alike = {self.T2: "work", self.LOGIN: "work"}
        self.assertEqual(self.change("work", labels=alike),
                         ("refused", "ant:taylor is called work already - choose another name"))

    def test_the_longer_own_name_under_a_stored_name_is_refused(self):
        # 1a2b3c4d is called home; with no name it shows 1a2b3c (a clash made
        # it longer): that comes back when its name is removed
        rows = [acct_row("token:1a2b3c4d", kind="token"), acct_row("token:1a2b9f00", kind="token"),
                acct_row(self.T1, kind="token")]
        self.assertEqual(self.change("1a2b3c", rows=rows, labels={"token:1a2b3c4d": "home"}),
                         ("refused", "ant:1a2b3c is called 1a2b3c already - choose another name"))

    def test_an_account_can_change_the_capitals_of_its_own_name(self):         # control
        self.assertEqual(self.change("Work", labels={self.T1: "work"}),
                         ("set", {self.T1: "Work"}))

    def test_a_name_kept_for_an_account_that_left_the_line_does_not_block(self):   # control
        self.assertEqual(self.change("work", labels={"token:gone0000": "work"}),
                         ("set", {self.T1: "work", "token:gone0000": "work"}))

    def test_an_account_that_left_the_line_can_still_be_named(self):
        self.assertEqual(self.change("work", aid="token:gone0000"),
                         ("set", {"token:gone0000": "work"}))


class TestTheListsUsageLine(unittest.TestCase):
    """What the live list draws and no other caller: on each piece of an
    account's entry the account itself (a mark the mouse reads), and a hint
    that an account can be named. `ccwho ls` and the status bar take the same
    lines as pairs, with no hint (usage_lines)."""

    LOGIN, T1, T2, CODEX = "login:u1", "token:6150b01e", "token:c0b0fe42", "codex:codex"

    def rows(self):
        return [acct_row(self.LOGIN, five=(42, FIVE_RESET), email="taylor@example.com"),
                acct_row(self.T1, five=(5, FIVE_RESET), kind="token"),
                acct_row(self.T2, five=(9, FIVE_RESET), kind="token"),
                dict(acct_row(self.CODEX, week=(1, WEEK_RESET), kind="codex"), brand="oai")]

    def marked(self, width, labels=None, **kw):
        return usage.usage_marked(snap(self.rows(), labels=labels), width, **kw)

    def who(self, line):
        """The text each account has on a line, and the text that is no account's."""
        out = {}
        for t, _, mark in line:
            out[mark] = out.get(mark, "") + t
        return out

    def test_each_piece_of_an_entry_carries_its_account_on_one_line(self):
        line, = self.marked(400)
        by = self.who(line)
        self.assertEqual(sorted(k for k in by if k), sorted([self.LOGIN, self.T1, self.T2,
                                                             self.CODEX]))
        self.assertTrue(by[self.T1].startswith("ant:6150 5h 5%"), by[self.T1])
        self.assertTrue(by[self.CODEX].startswith("oai:codex 7d 1%"), by[self.CODEX])
        # the lead and what stands between two entries are no account's
        self.assertEqual(by[None], usage.LEAD + usage.SEP * 3)

    def test_each_piece_of_an_entry_carries_its_account_when_they_stack(self):
        lines = self.marked(60)
        self.assertEqual(len(lines), 4)
        for line, aid in zip(lines, (self.LOGIN, self.T1, self.T2, self.CODEX)):
            by = self.who(line)
            self.assertEqual(sorted(k for k in by if k), [aid])
            self.assertIn(by[None], (usage.LEAD, usage.INDENT))

    def test_the_pairs_of_the_other_callers_are_the_same_lines(self):
        # one builder: what the mouse reads is what was drawn
        for width in (400, 120, 60, 30, 12):
            for selected in (None, self.T1):
                pairs = usage.usage_lines(snap(self.rows()), width, selected=selected)
                marked = self.marked(width, selected=selected)
                self.assertEqual([[(t, st) for t, st, _ in line] for line in marked], pairs,
                                 (width, selected))

    def test_a_line_that_is_cut_keeps_its_marks(self):
        line = self.marked(12)[1]           # too narrow for the shortest form of the entry
        self.assertEqual(usage.span_cells(line), 12)
        self.assertEqual(line[-1], ("…", "dim", None))
        self.assertEqual({m for t, _, m in line[1:-1]}, {self.T1})

    def test_a_state_with_no_account_has_no_mark(self):
        for state in ("waiting", "not_set_up"):
            lines = usage.usage_marked(snap([], state=state), 80, hint=True)
            self.assertEqual({m for line in lines for _, _, m in line}, {None})
        self.assertEqual(usage.usage_marked(snap([], state="off"), 80, hint=True), [])
        self.assertEqual(usage.usage_marked(None, 80, hint=True),
                         [[(usage.LEAD + "unknown", "dim", None)]])

    # ---- the hint

    HINT = [(" · ", "dim", None), ("a to name", "dim", "hint")]

    def test_the_hint_stands_after_the_first_token_account_with_no_name(self):
        line, = self.marked(400, hint=True)
        at = line.index(self.HINT[1])
        self.assertEqual(line[at - 1], self.HINT[0])
        self.assertEqual(line[at - 2][2], self.T1)          # the entry before it
        self.assertEqual(line[at + 1], (usage.SEP, "dim", None))
        self.assertEqual(sum(1 for s in line if s[2] == "hint"), 1)
        stacked = self.marked(60, hint=True)
        self.assertEqual(stacked[1][-2:], self.HINT)
        self.assertNotIn(self.HINT[1], stacked[0] + stacked[2] + stacked[3])

    def test_the_hint_goes_to_the_next_token_account_when_the_first_has_a_name(self):
        stacked = self.marked(60, labels={self.T1: "work"}, hint=True)
        # named accounts are in the order of their names: c0b0, then work
        self.assertEqual([self.who(l).get(self.T2) is not None for l in stacked],
                         [False, True, False, False])
        self.assertEqual(stacked[1][-2:], self.HINT)

    def test_no_hint_when_every_token_account_has_a_name(self):
        named = {self.T1: "work", self.T2: "home"}
        for width in (400, 60):
            marks = {m for line in self.marked(width, labels=named, hint=True) for _, _, m in line}
            self.assertNotIn("hint", marks, width)
        # the login and Codex's limit have a name of their own: no hint for them
        login_only = snap([self.rows()[0], self.rows()[3]])
        self.assertNotIn("hint", {m for line in usage.usage_marked(login_only, 400, hint=True)
                                  for _, _, m in line})

    def test_no_hint_unless_the_caller_asks(self):
        for width in (400, 60):
            self.assertNotIn("hint", {m for line in self.marked(width) for _, _, m in line})
            self.assertNotIn("a to name", "".join(text(usage.usage_lines(snap(self.rows()), width))))

    def test_no_hint_from_a_snapshot_that_does_not_say_which_names_are_stored(self):
        old = snap(self.rows())
        del old["labels"]               # an engine from before this change
        self.assertNotIn("hint", {m for line in usage.usage_marked(old, 400, hint=True)
                                  for _, _, m in line})

    def test_short_of_room_the_hint_is_the_first_thing_left_out(self):
        full, = self.marked(400)
        fits = usage.span_cells(full)
        with_hint, = self.marked(400, hint=True)
        self.assertEqual(usage.span_cells(with_hint), fits + usage.span_cells(self.HINT))
        # room for the line, not for the hint: the same one line, no hint
        self.assertEqual(self.marked(fits, hint=True), self.marked(fits))
        self.assertEqual(self.marked(fits + usage.span_cells(self.HINT) - 1, hint=True),
                         self.marked(fits + usage.span_cells(self.HINT) - 1))
        self.assertEqual(len(self.marked(fits + usage.span_cells(self.HINT), hint=True)), 1)
        self.assertIn(self.HINT[1], self.marked(fits + usage.span_cells(self.HINT), hint=True)[0])
        # stacked: the entry keeps its reset time and loses the hint first
        entry = usage.span_cells(self.marked(60)[1])
        self.assertEqual(self.marked(entry + 1, hint=True)[1], self.marked(entry + 1)[1])
        self.assertEqual(self.marked(entry + usage.span_cells(self.HINT), hint=True)[1][-2:],
                         self.HINT)


class TestStoredNamesInTheSnapshot(unittest.TestCase):
    """The list must know which accounts have a stored name (the hint), and
    show a new name before the next scan (with_labels)."""

    T1, T2 = "token:6150b01e4f3a2c1d", "token:c0b0fe42aa11bb22"

    def test_the_snapshot_holds_the_stored_names_of_its_accounts(self):
        readings = [reading(self.T1, five=(5, FIVE_RESET), kind="token", sid="s1"),
                    reading(self.T2, five=(9, FIVE_RESET), kind="token", sid="s2")]
        stored = {self.T1: "work", "token:gone0000": "old"}
        got = usage.snapshot(readings, NOW, ["s1"], {}, stored)
        self.assertEqual(got["labels"], {self.T1: "work"})
        self.assertEqual(usage.snapshot(readings, NOW, ["s1"], {})["labels"], {})

    def test_new_stored_names_give_the_names_and_the_order_again(self):
        rows = [acct_row(self.T1, kind="token"), acct_row(self.T2, kind="token")]
        before = snap(rows, sessions={"s1": self.T1})
        after = usage.with_labels(before, {self.T1: "work", "token:gone0000": "old"})
        self.assertEqual(after["names"], {self.T1: "work", self.T2: "c0b0"})
        self.assertEqual([r["id"] for r in after["accounts"]], [self.T2, self.T1])
        self.assertEqual(after["labels"], {self.T1: "work"})
        self.assertEqual(after["sessions"], {"s1": self.T1})
        # the snapshot given is not changed: a scan may still hold it
        self.assertEqual(before["names"], {self.T1: "6150", self.T2: "c0b0"})
        self.assertEqual([r["id"] for r in before["accounts"]], [self.T1, self.T2])
        self.assertEqual(usage.with_labels(after, {})["names"], before["names"])

    def test_a_snapshot_with_no_account_is_given_back_as_it_is(self):
        for odd in (None, {"state": "unknown"}, {"state": "waiting", "accounts": []}):
            self.assertIs(usage.with_labels(odd, {self.T1: "work"}), odd)


class TestWhoAnAccountIs(unittest.TestCase):
    """The accounts list: who each account is, and who spends it now."""

    LOGIN, T1, T2, CODEX = "login:u1", "token:6150b01e4f3a2c1d", "token:c0b0fe42aa11bb22", \
        "codex:codex"

    def snap(self, labels=None, sessions=None):
        rows = [acct_row(self.LOGIN, email="taylor@example.com", age=9),
                acct_row(self.T1, kind="token", age=3600),
                acct_row(self.T2, kind="token", age=3 * 86400),
                dict(acct_row(self.CODEX, kind="codex", age=7 * 3600), brand="oai")]
        return snap(rows, sessions=sessions or {}, labels=labels)

    def entries(self, handles=None, width=64, **kw):
        return usage.account_entries(self.snap(**kw), handles or {}, width)

    def test_one_entry_for_each_account_in_the_order_of_the_line(self):
        got = self.entries(labels={self.T1: "work"})
        self.assertEqual([e["id"] for e in got], [self.LOGIN, self.T2, self.T1, self.CODEX])
        self.assertEqual([e["shown"] for e in got],
                         ["ant:taylor", "ant:c0b0", "ant:work", "oai:codex"])

    def test_who_it_is_is_its_kind_and_its_whole_hash_email_or_limit(self):
        # whole: the 16 hex of a token (review of slice 2: 8 of them were
        # shown, and the words said "whole")
        self.assertEqual([e["who"] for e in self.entries()],
                         ["login taylor@example.com", "token 6150b01e4f3a2c1d",
                          "token c0b0fe42aa11bb22", "Codex limit codex"])

    def test_the_stored_name_and_the_accounts_own_name(self):
        got = {e["id"]: e for e in self.entries(labels={self.T1: "work"})}
        self.assertEqual((got[self.T1]["stored"], got[self.T1]["own"]), ("work", "6150"))
        self.assertEqual((got[self.T2]["stored"], got[self.T2]["own"]), ("", "c0b0"))
        self.assertEqual(got[self.LOGIN]["own"], "taylor")

    def test_who_spends_it_now_in_the_order_of_the_list(self):
        handles = {"s3": "Release queue", "s1": "webshop issue 144", "s2": "Env-config", "t1": "A thread"}
        got = {e["id"]: e for e in self.entries(
            handles, sessions={"s1": self.T1, "s2": self.T2, "s3": self.T1, "t1": self.CODEX,
                               "gone": self.T1})}
        self.assertEqual(got[self.T1]["now"], "now: Release queue · webshop issue 144")
        self.assertEqual(got[self.T2]["now"], "now: Env-config")
        self.assertEqual(got[self.CODEX]["now"], "now: A thread")

    def test_no_open_session_says_so_and_how_old_the_reading_is(self):
        got = {e["id"]: e for e in self.entries()}
        self.assertEqual(got[self.T2]["now"], "no open session · last read 3d ago")
        self.assertEqual(got[self.LOGIN]["now"], "no open session · last read 9s ago")
        self.assertEqual(got[self.CODEX]["now"], "no open thread · last read 7h ago")

    def test_short_of_room_titles_are_left_out_and_counted(self):
        handles = {f"s{i}": f"Session number {i}" for i in range(5)}
        sessions = {sid: self.T1 for sid in handles}
        now = {e["id"]: e for e in self.entries(handles, sessions=sessions)}[self.T1]["now"]
        self.assertEqual(now, "now: Session number 0 · Session number 1 · Session number 2 +2")
        self.assertLessEqual(usage.ccwho_text.cells(now), 64)
        # one cell less than it needs: one title fewer, one more counted
        narrow = {e["id"]: e for e in self.entries(handles, width=usage.ccwho_text.cells(now) - 1,
                                                   sessions=sessions)}[self.T1]["now"]
        self.assertEqual(narrow, "now: Session number 0 · Session number 1 +3")

    def test_a_title_longer_than_the_room_is_cut_and_the_count_stays(self):
        handles = {"s1": "x" * 100, "s2": "second"}
        got = {e["id"]: e for e in self.entries(handles, width=30,
                                                sessions={"s1": self.T1, "s2": self.T1})}
        now = got[self.T1]["now"]
        self.assertEqual(usage.ccwho_text.cells(now), 30)
        self.assertTrue(now.startswith("now: xxxx") and now.endswith("… +1"), now)

    def test_no_entry_from_a_snapshot_with_no_account(self):
        for odd in (None, {"state": "unknown"}, snap([], state="waiting")):
            self.assertEqual(usage.account_entries(odd, {}, 64), [])


class TestOrder(unittest.TestCase):
    def test_brand_then_login_before_token_then_name(self):
        rows = [acct_row("token:ffff", kind="token"), acct_row("login:b", email="zed@x.com"),
                acct_row("token:aaaa", kind="token"), acct_row("login:a", email="ann@x.com")]
        names = usage.short_names(rows, {})
        self.assertEqual([r["id"] for r in usage.ordered(rows, names)],
                         ["login:a", "login:b", "token:aaaa", "token:ffff"])

    def test_order_does_not_follow_activity(self):
        a = acct_row("login:a", email="ann@x.com", age=5000)
        b = acct_row("login:b", email="bob@x.com", age=1)
        names = usage.short_names([a, b], {})
        self.assertEqual([r["id"] for r in usage.ordered([b, a], names)], ["login:a", "login:b"])


class TestWindowAge(unittest.TestCase):
    def test_accounts_keep_an_age_per_window(self):
        fresh = reading("login:a", five=(10, FIVE_RESET), measured=NOW - 10)
        old = reading("login:a", week=(40, WEEK_RESET), measured=NOW - 3 * 3600, sid="o")
        row, = usage.accounts([fresh, old], NOW)
        self.assertEqual(row["five_hour"]["age"], 10)
        self.assertEqual(row["seven_day"]["age"], 3 * 3600)
        self.assertEqual(row["brand"], "ant")


class TestLoadReadingsValidates(unittest.TestCase):
    def test_malformed_windows_are_dropped_and_good_files_kept(self):
        d = tempfile.mkdtemp()
        good = reading("login:a", five=(5, FIVE_RESET))
        bad = [dict(reading("login:b", five=(5, FIVE_RESET), sid="b1"),
                    rate_limits={"five_hour": {}}),
               dict(reading("login:c", five=(5, FIVE_RESET), sid="c1"),
                    rate_limits={"five_hour": {"used_percentage": "5", "resets_at": 1}}),
               dict(reading("login:d", five=(5, FIVE_RESET), sid="d1"), rate_limits=[]),
               dict(reading("login:e", five=(5, FIVE_RESET), sid="e1"), first_account="x")]
        for i, r in enumerate([good] + bad):
            with open(os.path.join(d, f"r{i}.json"), "w") as fh:
                json.dump(r, fh)
        got = usage.load_readings(d, NOW)
        self.assertEqual([r["session_id"] for r in got], [SID])
        rows = usage.accounts(got, NOW)                  # and nothing downstream raises
        self.assertEqual(len(rows), 1)

    def test_a_reading_with_one_bad_window_keeps_the_good_one(self):
        d = tempfile.mkdtemp()
        r = reading("login:a", five=(5, FIVE_RESET), week=(9, WEEK_RESET))
        r["rate_limits"]["five_hour"] = {}
        with open(os.path.join(d, "r.json"), "w") as fh:
            json.dump(r, fh)
        got, = usage.load_readings(d, NOW)
        self.assertEqual(set(got["rate_limits"]), {"seven_day"})


class TestSnapshot(unittest.TestCase):
    FACTS_OURS = {"usage_roots": [{"root": "/h/.claude", "state": "ours", "opted_out": False}]}

    def test_every_account_with_a_reading_live_or_not(self):
        # owner, 2026-10-03: the use of every account counts, as a person
        # switches between them - an account no live session
        # spends stays, with its age (it was dropped: E-D6)
        a = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        b = reading("login:b", five=(5, FIVE_RESET), sid="s2", email="b@x.com",
                    measured=NOW - 2 * 86400)
        s = usage.snapshot([a, b], NOW, live_ids={"s1"}, facts=self.FACTS_OURS)
        self.assertEqual([r["id"] for r in s["accounts"]], ["login:a", "login:b"])
        self.assertEqual(s["sessions"], {"s1": "login:a"})   # a tag names a live row only
        self.assertEqual(s["state"], "ok")
        self.assertIn("(2d ago)", text(usage.usage_lines(s, 200))[0])

    def test_no_live_session_at_all_still_shows_them(self):
        a = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        for facts in (self.FACTS_OURS, {"usage_roots": []}):
            s = usage.snapshot([a], NOW, live_ids=set(), facts=facts)
            self.assertEqual((s["state"], [r["id"] for r in s["accounts"]]), ("ok", ["login:a"]))

    def test_a_dir_that_kept_ccwhos_statusline_is_not_off(self):
        # "Remove ccwho's statusLine?" answered no: setup and doctor say
        # "still on", and so does the line
        b = reading("login:b", five=(5, FIVE_RESET), sid="s2", measured=NOW - 3 * 86400)
        kept = {"usage_roots": [{"root": "/h/.claude", "state": "ours", "opted_out": True}]}
        s = usage.snapshot([b], NOW, live_ids=set(), facts=kept)
        self.assertEqual(s["state"], "ok")
        self.assertTrue(usage.usage_lines(s, 200))
        gone = {"usage_roots": [{"root": "/h/.claude", "state": "missing", "opted_out": True}]}
        self.assertEqual(usage.snapshot([b], NOW, set(), gone)["state"], "off")    # control

    def test_opted_out_everywhere_is_no_line_kept_readings_or_not(self):
        # the owner's D3: opted out everywhere, no line at all - a reading
        # kept two weeks must not outlive `ccwho setup --no-usage` (review
        # 2026-10-03); Codex's entry goes with it: usage info is off
        b = reading("login:b", five=(5, FIVE_RESET), sid="s2", measured=NOW - 3 * 86400)
        off = {"usage_roots": [{"root": "/h/.claude", "state": "missing", "opted_out": True}]}
        codex = [dict(acct_row("codex:codex", kind="codex", week=(65, NOW + D7)), brand="oai")]
        a = reading("login:a", five=(5, FIVE_RESET), sid="s1", measured=NOW - 86400)
        for kw in ({}, {"codex": codex}):
            s = usage.snapshot([a, b], NOW, live_ids=set(), facts=off, **kw)
            self.assertEqual(s["state"], "off", kw)
            self.assertEqual(usage.usage_lines(s, 200), [])
            # off carries no account: nothing to tag, log or name (review 2026-10-03)
            self.assertEqual((s["accounts"], s["names"]), ([], {}))
            self.assertEqual((usage.row_tag(s, "s2"), usage.row_tag(s, "s9")), ("", ""))
            self.assertEqual(usage.shown_records(s), [])
        s = usage.snapshot([b], NOW, live_ids=set(), facts=self.FACTS_OURS)     # control
        self.assertEqual(s["state"], "ok")
        # a live session's account is shown without a settings read (E-D8)
        s = usage.snapshot([b], NOW, live_ids={"s2"}, facts=lambda: self.fail("no facts"))
        self.assertEqual(s["state"], "ok")

    # A session resumed with --resume, on another account, is a new claude: until
    # it replies, its reading is the earlier process's, and so is the account
    # (outside voice 1). The process running it now decides.
    def _pid_reading(self, claude_pid):
        return dict(reading("login:a", five=(5, FIVE_RESET), sid="s1"), claude_pid=claude_pid)

    def test_a_reading_from_an_earlier_claude_names_no_account(self):
        s = usage.snapshot([self._pid_reading(111)], NOW, live_ids={"s1"},
                           facts=self.FACTS_OURS, pids={"s1": 222})
        self.assertEqual(s["sessions"], {})
        self.assertEqual(s["stale"], ["s1"])
        self.assertEqual(usage.row_account(s, "s1")["account"], None)
        self.assertEqual([r["id"] for r in s["accounts"]], ["login:a"])   # its numbers stay

    def test_a_reading_from_the_claude_running_it_names_the_account(self):     # control
        s = usage.snapshot([self._pid_reading(222)], NOW, live_ids={"s1"},
                           facts=self.FACTS_OURS, pids={"s1": 222})
        self.assertEqual((s["sessions"], s["stale"]), ({"s1": "login:a"}, []))

    def test_an_unknown_process_on_either_side_is_no_evidence(self):
        # a reading from before claude_pid, an unconfirmed claude, a row with no
        # pid (a parked terminal), a scan that gave no pids: not stale
        for claude_pid, pids in ((None, {"s1": 222}), (111, {"s1": None}), (111, {}),
                                 (111, None), (True, {"s1": 1})):
            s = usage.snapshot([self._pid_reading(claude_pid)], NOW, live_ids={"s1"},
                               facts=self.FACTS_OURS, pids=pids)
            self.assertEqual((s["sessions"], s["stale"]), ({"s1": "login:a"}, []),
                             (claude_pid, pids))

    def test_a_retired_reading_of_an_earlier_claude_is_not_the_session_now(self):
        # the session moved on (retired): its kept reading names the earlier
        # claude, and its own reading the one that runs it
        old = dict(reading("login:b", five=(5, FIVE_RESET), sid="s1", email="b@x.com"),
                   claude_pid=111, retired_at=NOW)
        s = usage.snapshot([old, self._pid_reading(222)], NOW, live_ids={"s1"},
                           facts=self.FACTS_OURS, pids={"s1": 222})
        self.assertEqual((s["sessions"], s["stale"]), ({"s1": "login:a"}, []))

    def test_empty_state_precedence(self):
        live = {"s1"}
        facts = lambda *states: {"usage_roots": [
            {"root": f"/r{i}", "state": st, "opted_out": oo} for i, (st, oo) in enumerate(states)]}
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        self.assertEqual(usage.snapshot([r], NOW, live, facts(("missing", True)))["state"], "ok")
        self.assertEqual(usage.snapshot([], NOW, live, facts(("ours", False), ("missing", False)))
                         ["state"], "waiting")
        self.assertEqual(usage.snapshot([], NOW, live, facts(("missing", True), ("other", True)))
                         ["state"], "off")
        self.assertEqual(usage.snapshot([], NOW, live, facts(("missing", False), ("missing", True)))
                         ["state"], "not_set_up")
        self.assertEqual(usage.snapshot([], NOW, live, {"usage_roots": []})["state"], "not_set_up")

    def test_unsure_readings_map_to_no_account(self):
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1", unsure=True)
        s = usage.snapshot([r], NOW, {"s1"}, self.FACTS_OURS)
        self.assertEqual(s["accounts"], [])
        self.assertEqual(s["state"], "waiting")


class TestUsageLines(unittest.TestCase):
    L = acct_row("login:a", email="taylor@example.com",
                 five=(42, NOW + 0.4 * H5), week=(2, NOW + 0.7 * D7))
    T = acct_row("token:1a2b3c4d", kind="token", five=(0, None), week=(67, NOW + 0.6 * D7))

    def test_one_account_one_line(self):
        line, = text(usage.usage_lines(snap([self.L]), 160))
        self.assertTrue(line.startswith("usage  ant:taylor 5h 42%↓/60% ↻"), line)
        self.assertIn("· 7d 2%↓/30% ↻", line)

    def test_two_accounts_fit_on_one_line_separated(self):
        line, = text(usage.usage_lines(snap([self.L, self.T]), 200))
        self.assertIn("  │  ant:1a2b 5h 0% · 7d 67%↑/40%", line)

    def test_they_stack_when_they_do_not_fit_one_per_account(self):
        lines = text(usage.usage_lines(snap([self.L, self.T]), 90))
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("usage  ant:taylor "))
        self.assertTrue(lines[1].startswith("       ant:1a2b "))
        # each on its own line has the room to say its reset's time
        self.assertIn("↻" + _time.strftime("%a%H:%M", _time.localtime(NOW + 0.7 * D7)),
                      lines[0])

    def test_all_live_accounts_are_shown_no_cap(self):
        rows = [acct_row(f"token:{i:04x}0000", kind="token", five=(1, None)) for i in range(7)]
        self.assertEqual(len(usage.usage_lines(snap(rows), 60)), 7)

    def test_narrow_says_the_day_alone_then_drops_resets_then_age_then_brand_then_cuts(self):
        old = acct_row("login:a", email="taylor@example.com", five=(42, NOW + 0.4 * H5),
                       week=(2, NOW + 0.7 * D7), week_age=7200)
        week_reset = _time.localtime(NOW + 0.7 * D7)
        full = text(usage.usage_lines(snap([old]), 200))[0]
        self.assertIn("↻" + _time.strftime("%a%H:%M", week_reset), full)
        self.assertIn("(2h ago)", full)
        day_only = text(usage.usage_lines(snap([old]), len(full) - 1))[0]
        self.assertIn("↻" + _time.strftime("%a", week_reset) + " (2h ago)", day_only)
        self.assertIn("↻" + _time.strftime("%H:%M", _time.localtime(NOW + 0.4 * H5)),
                      day_only)                          # a 5h reset says its time
        no_reset = text(usage.usage_lines(snap([old]), len(day_only) - 1))[0]
        self.assertNotIn("↻", no_reset)
        self.assertIn("(2h ago)", no_reset)
        no_age = text(usage.usage_lines(snap([old]), len(no_reset) - 1))[0]
        self.assertNotIn("ago", no_age)
        self.assertIn("ant:", no_age)
        no_brand = text(usage.usage_lines(snap([old]), len(no_age) - 1))[0]
        self.assertTrue(no_brand.startswith("usage  taylor 5h 42%↓/60%"), no_brand)
        cut = text(usage.usage_lines(snap([old]), 20))[0]
        self.assertTrue(cut.endswith("…"))
        self.assertLessEqual(len(cut), 20)

    def test_age_only_on_a_window_older_than_15_minutes(self):
        r = acct_row("login:a", email="taylor@example.com", five=(42, NOW + 0.4 * H5),
                     week=(2, NOW + 0.7 * D7), five_age=60, week_age=16 * 60)
        line = text(usage.usage_lines(snap([r]), 200))[0]
        five, week = line.split(" · 7d ")
        self.assertNotIn("ago", five)
        self.assertIn("(16m ago)", week)

    def test_an_entry_whose_windows_all_expired_still_says_its_age(self):
        # what an old account most often reads like: both windows past their
        # reset - the age is the one thing left that says when it was used
        r = acct_row("token:1a2b3c4d", kind="token", five="expired", week="expired",
                     age=3 * 86400)
        line = text(usage.usage_lines(snap([r]), 200))[0]
        self.assertTrue(line.endswith(" (3d ago)"), line)
        self.assertEqual(line.count("ago"), 1)
        # two windows alike are still two names
        self.assertTrue(line.startswith("usage  ant:1a2b 5h expired ↻"), line)
        self.assertIn(" · 7d expired ↻", line)

    def test_the_newest_window_gives_an_all_expired_entry_its_age(self):
        r = acct_row("token:1a2b3c4d", kind="token", five="expired", week="expired",
                     five_age=2 * 3600, week_age=3 * 86400)
        self.assertTrue(text(usage.usage_lines(snap([r]), 200))[0].endswith(" (2h ago)"))

    def test_a_window_that_says_its_age_says_it_once(self):                 # control
        r = acct_row("login:a", email="taylor@example.com", five="expired",
                     week=(2, NOW + 0.7 * D7), age=2 * 3600)
        line = text(usage.usage_lines(snap([r]), 200))[0]
        self.assertEqual(line.count("ago"), 1)
        self.assertTrue(line.endswith("(2h ago)"), line)
        fresh = acct_row("login:a", email="taylor@example.com", five="expired",
                         week="expired", age=60)
        self.assertNotIn("ago", text(usage.usage_lines(snap([fresh]), 200))[0])

    def test_an_all_expired_entry_drops_its_age_where_the_others_do(self):
        r = acct_row("token:1a2b3c4d", kind="token", five="expired", week="expired",
                     age=3 * 86400)
        full = text(usage.usage_lines(snap([r]), 200))[0]
        no_reset = text(usage.usage_lines(snap([r]), len(full) - 1))[0]
        self.assertNotIn("↻", no_reset)
        self.assertIn("(3d ago)", no_reset)
        no_age = text(usage.usage_lines(snap([r]), len(no_reset) - 1))[0]
        self.assertNotIn("ago", no_age)
        self.assertIn("ant:", no_age)

    def test_a_reset_more_than_a_day_ago_says_its_day(self):
        # kept two weeks, a window can be days past its reset: "↻21:00" would
        # read as today's
        long_ago = NOW - 3 * 86400
        r = acct_row("token:1a2b3c4d", kind="token", five="expired", week="expired",
                     age=4 * 86400)
        r["seven_day"]["resets_at"] = long_ago
        line = text(usage.usage_lines(snap([r]), 200))[0]
        self.assertIn("7d expired ↻" + _time.strftime("%a%H:%M", _time.localtime(long_ago)),
                      line)
        self.assertIn("5h expired ↻" + _time.strftime("%H:%M", _time.localtime(NOW - 60)),
                      line)                                                # control
        # short of room, its day alone
        short, = text(usage.usage_lines(snap([r]), len(line) - 1))
        self.assertIn("7d expired ↻" + _time.strftime("%a", _time.localtime(long_ago)), short)
        self.assertNotIn(_time.strftime("%a%H:%M", _time.localtime(long_ago)), short)

    def test_expired_window_has_no_number(self):
        r = acct_row("login:a", email="taylor@example.com", five="expired", week=(2, NOW + 0.7 * D7))
        line = text(usage.usage_lines(snap([r]), 200))[0]
        self.assertIn("5h expired ↻", line)
        self.assertNotIn("5h expired ↻" + "x", line)

    def test_empty_states(self):
        self.assertEqual(text(usage.usage_lines(snap([], state="not_set_up"), 100)),
                         ["usage  not set up - ccwho setup adds it"])
        self.assertEqual(text(usage.usage_lines(snap([], state="waiting"), 100)),
                         ["usage  waiting - sessions report after their next reply"])
        self.assertEqual(usage.usage_lines(snap([], state="off"), 100), [])
        self.assertEqual(text(usage.usage_lines(snap([], state="unknown"), 100)),
                         ["usage  unknown"])
        self.assertEqual(text(usage.usage_lines(None, 100)), ["usage  unknown"])

    def styles(self, lines):
        return [(t, s) for line in lines for t, s in line]

    def test_everything_is_dim_except_the_selected_account_and_the_warnings(self):
        spans = self.styles(usage.usage_lines(snap([self.L, self.T]), 200))
        plain_text = [t for t, s in spans if s not in ("dim",) and t.strip()]
        self.assertEqual(sorted(plain_text), ["↑", "↓", "↓"])

    def test_the_selected_account_is_bright(self):
        spans = self.styles(usage.usage_lines(snap([self.L, self.T]), 200, selected="token:1a2b3c4d"))
        bright = "".join(t for t, s in spans if s == "plain")
        self.assertIn("ant:1a2b", bright)
        self.assertNotIn("taylor", bright)

    def test_arrows_are_never_dim(self):
        for sel in (None, "login:a"):
            for t, s in self.styles(usage.usage_lines(snap([self.L, self.T]), 200, selected=sel)):
                if t in ("↑", "↓"):
                    self.assertIn(s, ("red", "green"))

    def test_warm_numbers(self):
        hot = acct_row("login:a", email="a@x.com", five=(96, NOW + 0.05 * H5), week=(81, NOW + 0.5 * D7))
        spans = self.styles(usage.usage_lines(snap([hot]), 200))
        self.assertIn(("96%", "byellow"), spans)
        self.assertIn(("81%", "yellow"), spans)

    def test_a_cut_never_splits_a_span_style(self):
        spans = self.styles(usage.usage_lines(snap([self.L]), 25))
        self.assertLessEqual(sum(len(t) for t, _ in spans), 25)
        for t, s in spans:
            self.assertIn(s, usage.STYLES)

    def test_ansi_closes_every_span(self):
        out = usage.to_ansi(usage.usage_lines(snap([self.L, self.T]), 200)[0])
        self.assertTrue(out.endswith("\033[0m"))
        self.assertEqual(out.count("\033[0m"), len([p for p in out.split("\033[0m") if p]))


class TestRowTag(unittest.TestCase):
    L = acct_row("login:a", email="taylor@example.com", five=(1, None))
    T = acct_row("token:1a2b3c4d", kind="token", five=(1, None))

    def test_no_tag_with_one_account(self):
        s = snap([self.L], sessions={"s1": "login:a"})
        self.assertEqual(usage.row_tag(s, "s1"), "")
        self.assertEqual(usage.row_tag(s, "s2"), "")

    def test_tags_with_two_accounts_and_question_mark_without_reading(self):
        s = snap([self.L, self.T], sessions={"s1": "login:a", "s2": "token:1a2b3c4d"})
        # the name the usage line gives the account, brand and all (owner,
        # 2026-10-01): "· ant:taylor" on the row is the "ant:taylor" at the top
        self.assertEqual(usage.row_tag(s, "s1"), "ant:taylor")
        self.assertEqual(usage.row_tag(s, "s2"), "ant:1a2b")
        self.assertEqual(usage.row_tag(s, "s3"), "?")

    def test_a_brand_with_one_account_tags_no_row(self):
        # the owner's D25: one Claude account and Codex on the line - "(codex)"
        # already tells the rows apart; a tag names one of a brand's accounts
        o = dict(acct_row("codex:codex", kind="codex", week=(65, NOW + D7)), brand="oai",
                 email="")
        s = snap([self.L, o], sessions={"s1": "login:a"})
        self.assertEqual(usage.row_tag(s, "s1"), "")
        self.assertEqual(usage.row_tag(s, "s3"), "")                 # no reading: no tag
        s = snap([self.L, self.T, o], sessions={"s1": "login:a", "s2": "token:1a2b3c4d"})
        self.assertEqual(usage.row_tag(s, "s1"), "ant:taylor")             # control
        self.assertEqual(usage.row_tag(s, "s3"), "?")

    def test_no_snapshot_no_tag(self):
        self.assertEqual(usage.row_tag(None, "s1"), "")
        self.assertEqual(usage.row_tag({"state": "unknown"}, "s1"), "")


class TestAccountError(unittest.TestCase):
    """Why a session's account is null, as `errors.account` in every --json
    record (D13): a code an agent can branch on, and the next step."""
    L = acct_row("login:a", five=(1, None))

    def code(self, s, sid="s1"):
        e = usage.account_error(s, sid)
        if e is not None:
            self.assertTrue(e["fix"], e)            # every code says what to do next
            self.assertEqual(set(e), {"code", "fix"})
        return e and e["code"]

    def test_each_reason_has_its_code(self):
        ok = dict(snap([self.L], sessions={"s2": "login:a"}), stale=[], unsure=[], unreadable=[])
        self.assertEqual(self.code(dict(ok, sessions={"s1": "login:a"})), None)    # control
        self.assertEqual(self.code(ok), "no-reading-yet")
        self.assertEqual(self.code(dict(ok, stale=["s1"])), "stale-process")
        self.assertEqual(self.code(dict(ok, unsure=["s1"])), "unsure")
        self.assertEqual(self.code(dict(ok, unreadable=["s1"])), "unreadable")
        self.assertEqual(self.code({"state": "waiting"}), "no-reading-yet")
        self.assertEqual(self.code({"state": "off"}), "usage-off")
        self.assertEqual(self.code({"state": "not_set_up"}), "usage-off")
        self.assertEqual(self.code({"state": "unknown"}), "unreadable")
        self.assertEqual(self.code(None), "unreadable")

    def test_a_reason_is_not_lost_when_no_account_is_shown(self):
        # the only reading is unsure, or cannot be read: no account is shown, so
        # the state is "waiting" - and "it replies once" would not help
        facts = {"usage_roots": [{"root": "/h/.claude", "state": "ours", "opted_out": False}]}
        unsure = reading("login:a", five=(5, FIVE_RESET), sid="s2", unsure=True)
        s = usage.snapshot([unsure], NOW, live_ids={"s2", "s3"}, facts=facts, bad={"s3"})
        self.assertEqual(s["state"], "waiting")
        self.assertEqual([self.code(s, sid) for sid in ("s2", "s3")], ["unsure", "unreadable"])
        s = usage.snapshot([], NOW, live_ids={"s1"}, facts=facts)                # control
        self.assertEqual((s["state"], self.code(s, "s1")), ("waiting", "no-reading-yet"))

    def test_it_never_disagrees_with_row_account(self):
        # a session that spends an account the snapshot has no entry for: row_account
        # says null, so there is a reason
        s = dict(snap([self.L], sessions={"s1": "login:gone"}), stale=[], unsure=[], unreadable=[])
        self.assertEqual(usage.row_account(s, "s1")["account"], None)
        self.assertEqual(self.code(s), "no-reading-yet")

    def test_the_snapshot_keeps_why_a_live_session_has_no_account(self):
        # unsure: the login changed under it; unreadable: its file (load_readings'
        # `bad`); neither is "no reading yet". Only live sessions are named
        facts = {"usage_roots": [{"root": "/h/.claude", "state": "ours", "opted_out": False}]}
        sure = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        unsure = reading("login:a", five=(5, FIVE_RESET), sid="s2", unsure=True)
        gone = reading("login:a", five=(5, FIVE_RESET), sid="s4", unsure=True)
        s = usage.snapshot([sure, unsure, gone], NOW, live_ids={"s1", "s2", "s3"},
                           facts=facts, bad={"s3", "s5"})
        self.assertEqual((s["unsure"], s["unreadable"]), (["s2"], ["s3"]))
        self.assertEqual([self.code(s, sid) for sid in ("s1", "s2", "s3")],
                         [None, "unsure", "unreadable"])


class TestRowAccount(unittest.TestCase):
    """What `ccwho ls --json` says a row spends: an agent that runs an eval
    reads it to know which account it is on. Unlike the tag, one account is
    named too: a script cannot see that the line has only one."""
    L = acct_row("login:a", email="taylor@example.com", five=(1, None))
    T = acct_row("token:1a2b3c4d", kind="token", five=(1, None))
    NONE = {"account": None, "accountId": None, "provider": "anthropic"}

    def test_one_account_is_named(self):
        s = snap([self.L], sessions={"s1": "login:a"})
        self.assertEqual(usage.row_account(s, "s1"),
                         {"account": "taylor", "accountId": "login:a", "provider": "anthropic"})

    def test_a_token_account_by_its_stored_name(self):
        s = snap([self.L, self.T], sessions={"s1": "login:a", "s2": "token:1a2b3c4d"},
                 labels={"token:1a2b3c4d": "work"})
        self.assertEqual(usage.row_account(s, "s2"),
                         {"account": "work", "accountId": "token:1a2b3c4d",
                          "provider": "anthropic"})
        self.assertEqual(usage.row_account(s, "s1")["account"], "taylor")       # control

    def test_no_reading_is_no_account_but_still_claude(self):
        s = snap([self.L, self.T], sessions={"s1": "login:a"})
        self.assertEqual(usage.row_account(s, "s3"), self.NONE)

    def test_usage_off_or_unknown_is_no_account(self):
        for s in (None, {"state": "unknown"}, snap([], state="off"),
                  snap([self.L], sessions={"s1": "login:a"}, state="waiting")):
            self.assertEqual(usage.row_account(s, "s1"), self.NONE)

    def test_a_codex_limit_is_openai(self):
        o = dict(acct_row("codex:codex", kind="codex", week=(65, NOW + D7)), brand="oai",
                 email="")
        s = snap([self.L, o], sessions={"t1": "codex:codex", "s1": "login:a"})
        self.assertEqual(usage.row_account(s, "t1")["provider"], "openai")
        self.assertEqual(usage.row_account(s, "s1")["provider"], "anthropic")     # control

    def test_text_names_an_account_as_the_table_does(self):
        # one form everywhere text names an account (D11): the provider a
        # record carries and the brand a usage row carries give the same words
        self.assertEqual(usage.account_tag("anthropic", "work"), "ant:work")
        self.assertEqual(usage.account_tag("openai", "codex"), "oai:codex")
        self.assertEqual(usage.account_tag("ant", "work"), "ant:work")            # control


class TestStatusBar(unittest.TestCase):
    def test_own_entry_in_ansi(self):
        rec = reading("login:a", five=(42, NOW + 0.4 * H5), week=(2, NOW + 0.7 * D7),
                      measured=NOW - 5, email="taylor@example.com")
        out = usage.status_text(rec, NOW)
        plain = usage.ANSI_RE.sub("", out)
        # owner, design review of the built list: "ant" says nothing new in the
        # status bar - a brand shows there only when it is not Anthropic
        self.assertTrue(plain.startswith("taylor 5h 42%↓/60% ↻"), plain)
        self.assertIn("\033[1;32m↓\033[0m", out)

    def test_unknown_or_unsure_account_says_question_mark(self):
        rec = reading(None, five=(5, None), kind="unknown")
        self.assertTrue(usage.ANSI_RE.sub("", usage.status_text(rec, NOW)).startswith("? 5h 5%"))
        rec = reading("login:a", five=(5, None), unsure=True)
        self.assertTrue(usage.ANSI_RE.sub("", usage.status_text(rec, NOW)).startswith("? "))

    def test_nothing_without_a_reading(self):
        self.assertEqual(usage.status_text(None, NOW), "")


class TestShownLog(unittest.TestCase):
    def test_one_line_per_change_and_bounded(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "usage-shown.jsonl")
        s = snap([acct_row("login:a", email="a@x.com", five=(5, NOW + 100))])
        key = usage.append_shown(path, usage.shown_records(s), None, now=NOW)
        key2 = usage.append_shown(path, usage.shown_records(s), key, now=NOW + 1)
        self.assertEqual(key, key2)
        with open(path) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        for k in ("t", "account", "window", "used", "elapsed", "age", "arrow"):
            self.assertIn(k, rec)
        for i in range(30):
            s = snap([acct_row("login:a", email="a@x.com", five=(i, NOW + 100))])
            key = usage.append_shown(path, usage.shown_records(s), key, now=NOW, keep=10)
        with open(path) as fh:
            self.assertLessEqual(len(fh.read().splitlines()), 20)

    def test_a_write_that_fails_is_silent(self):
        s = snap([acct_row("login:a", email="a@x.com", five=(5, NOW + 100))])
        self.assertIsNotNone(usage.append_shown("/nonexistent/dir/x.jsonl",
                                                usage.shown_records(s), None, now=NOW))


class TestReviewRoundOne(unittest.TestCase):
    """Findings of the first review of slice C, each red before its fix."""

    def test_a_label_equal_to_another_accounts_name_is_made_unique(self):
        rows = [acct_row("login:u1", email="taylor@example.com"),
                acct_row("token:1a2b3c4d", kind="token")]
        names = usage.short_names(rows, {"token:1a2b3c4d": "taylor"})
        self.assertEqual(len(set(names.values())), 2, names)
        self.assertEqual(names["login:u1"], "taylor")

    def test_the_arrow_compares_the_numbers_shown(self):
        self.assertEqual(usage.pace_arrow(60.4, 60), ("↓", "green"))
        self.assertEqual(usage.pace_arrow(60.6, 60), ("↑", "red"))

    def test_the_shown_log_does_not_repeat_across_processes(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "usage-shown.jsonl")
        s = snap([acct_row("login:a", email="a@x.com", five=(5, NOW + 100))])
        usage.append_shown(path, usage.shown_records(s), None, now=NOW)
        usage.append_shown(path, usage.shown_records(s), None, now=NOW + 5)  # a second process
        with open(path) as fh:
            self.assertEqual(len(fh.read().splitlines()), 1)

    def test_the_shown_log_does_not_read_the_file_to_append(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "usage-shown.jsonl")
        import builtins
        real, reads = builtins.open, []
        def spy(file, mode="r", *a, **k):
            if str(file) == path and "r" in mode and "+" not in mode:
                reads.append(1)
            return real(file, mode, *a, **k)
        builtins.open = spy
        try:
            for i in range(3):
                s = snap([acct_row("login:a", email="a@x.com", five=(i, NOW + 100))])
                usage.append_shown(path, usage.shown_records(s), None, now=NOW)
        finally:
            builtins.open = real
        self.assertEqual(reads, [])

    def test_the_status_bar_uses_the_names_the_list_used(self):
        rec = reading("login:a", five=(42, NOW + 0.4 * H5), measured=NOW - 5,
                      email="taylor@example.com")
        out = usage.status_text(rec, NOW, names={"login:a": "taylor@example"})
        self.assertTrue(usage.ANSI_RE.sub("", out).startswith("taylor@example 5h"), out)

    def test_snapshot_takes_facts_lazily(self):
        called = []
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        usage.snapshot([r], NOW, {"s1"}, lambda: called.append(1) or {"usage_roots": []})
        self.assertEqual(called, [])
        usage.snapshot([], NOW, {"s1"}, lambda: called.append(1) or {"usage_roots": []})
        self.assertEqual(called, [1])


class TestShownLogAcrossLongRunningProcesses(unittest.TestCase):
    def test_each_caller_keeps_its_own_last_and_still_writes_once(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "usage-shown.jsonl")
        s1 = snap([acct_row("login:a", email="a@x.com", five=(1, NOW + 100))])
        s2 = snap([acct_row("login:a", email="a@x.com", five=(2, NOW + 100))])
        a = usage.append_shown(path, usage.shown_records(s1), None, now=NOW)   # list: K1
        b = usage.append_shown(path, usage.shown_records(s1), None, now=NOW)   # watch: K1
        b = usage.append_shown(path, usage.shown_records(s2), b, now=NOW)      # watch: K2
        a = usage.append_shown(path, usage.shown_records(s2), a, now=NOW)      # list: K2 again
        with open(path) as fh:
            self.assertEqual(len(fh.read().splitlines()), 2)


# ------------------------------------------------- D20: Codex usage, passive
import time as _time

CODEX_RESET = NOW + 72 * 3600
T1 = "078b5b4a-0000-7000-8000-00000000000a"
T2 = "078b5b4a-0000-7000-8000-00000000000b"


def token_count(epoch, used=65.0, minutes=10080, resets=CODEX_RESET, limit="codex",
                secondary=None, rate_limits="default"):
    """A token_count event as Codex 0.154 writes it (measured 2026-10-01)."""
    rl = {"limit_id": limit, "limit_name": None, "plan_type": "prolite",
          "primary": ({"used_percent": used, "window_minutes": minutes, "resets_at": resets}
                      if used is not None else None),
          "secondary": secondary,
          "credits": {"balance": "7", "has_credits": True, "unlimited": False},
          "individual_limit": None, "rate_limit_reached_type": None,
          "spend_control_reached": None}
    return {"timestamp": iso(epoch), "type": "event_msg",
            "payload": {"type": "token_count", "info": None,
                        "rate_limits": rl if rate_limits == "default" else rate_limits}}


class CodexHome:
    """A fake $CODEX_HOME: rollouts under sessions/YYYY/MM/DD, as Codex writes them."""

    def __init__(self):
        self.dir = tempfile.mkdtemp()

    def rollout(self, events, when=NOW, thread=T1, pad=0, day=None):
        t = _time.localtime(when)
        d = os.path.join(self.dir, "sessions",
                         _time.strftime("%Y/%m/%d", _time.localtime(day if day else when)))
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"rollout-{_time.strftime('%Y-%m-%dT%H-%M-%S', t)}-{thread}.jsonl")
        with open(path, "w") as fh:
            fh.write(json.dumps({"type": "session_meta",
                                 "payload": {"id": thread, "source": "vscode"}}) + "\n")
            for e in events:
                fh.write(json.dumps(e) + "\n")
            for _ in range(pad):          # what a turn writes after: no token_count
                fh.write(json.dumps({"type": "response_item", "payload": {
                    "type": "message", "content": "x" * 1000}}) + "\n")
        os.utime(path, (when, when))
        return path


class TestCodexUsage(unittest.TestCase):
    """The owner's D20: Codex usage from the newest rate_limits its transcripts
    hold - no app-server, no credential. One row per limit (limit_id)."""

    def setUp(self):
        self.home = CodexHome()
        self.addCleanup(shutil.rmtree, self.home.dir, True)

    def rows(self, cache=None, now=NOW, threads=()):
        return usage.codex_rows(self.home.dir, now, cache=cache, threads=threads)

    def test_the_newest_reading_is_the_row(self):
        self.home.rollout([token_count(NOW - 3600, used=40.0)], when=NOW - 3600, thread=T1)
        self.home.rollout([token_count(NOW - 60, used=65.0)], when=NOW - 60, thread=T2)
        row, = self.rows()
        self.assertEqual((row["id"], row["kind"], row["brand"]), ("codex:codex", "codex", "oai"))
        self.assertEqual(row["seven_day"],
                         {"state": "ok", "pct": 65.0, "resets_at": CODEX_RESET, "age": 60})
        self.assertIsNone(row["five_hour"])
        self.assertEqual(row["age"], 60)

    def test_sessions_counts_the_rollouts_that_said_so(self):
        self.home.rollout([token_count(NOW - 600)], when=NOW - 600, thread=T1)
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, thread=T2)
        self.assertEqual(self.rows()[0]["sessions"], 2)

    def test_a_row_names_the_open_threads_that_spend_it(self):
        # the list brightens the entry a highlighted Codex row spends: an open
        # thread spends the limit its rollout's last reading names
        self.home.rollout([token_count(NOW - 120, limit="premium"), token_count(NOW - 60)],
                          when=NOW - 60, thread=T1)
        self.home.rollout([token_count(NOW - 120), token_count(NOW - 60, limit="premium")],
                          when=NOW - 60, thread=T2)
        threads = lambda rows: {r["id"]: r["threads"] for r in rows}
        self.assertEqual(threads(self.rows(threads=[T1, T2])),
                         {"codex:codex": [T1], "codex:premium": [T2]})
        # a thread not open spends nothing on the list (control: read all the same)
        self.assertEqual(threads(self.rows(threads=[T1])),
                         {"codex:codex": [T1], "codex:premium": []})

    def test_the_limit_written_last_is_the_one_spent(self):
        # a later line is a later reading - also at one time: a rollout that
        # starts with a copied history has all of it in one second (measured:
        # rollouts of 2026-09-03)
        threads = lambda: {r["id"]: r["threads"] for r in self.rows(threads=[T1])}
        self.home.rollout([token_count(NOW - 300), token_count(NOW - 200, limit="premium"),
                           token_count(NOW - 100)], when=NOW - 60, thread=T1)
        self.assertEqual(threads(), {"codex:codex": [T1], "codex:premium": []})
        for order in (["codex", "premium"], ["premium", "codex"],
                      ["codex", "premium", "codex"]):
            self.home.rollout([token_count(NOW - 60, limit=limit) for limit in order],
                              when=NOW - 60, thread=T1)
            last, other = order[-1], ({"codex", "premium"} - {order[-1]}).pop()
            self.assertEqual((threads()[f"codex:{last}"], threads()[f"codex:{other}"]),
                             ([T1], []), order)

    def test_a_limit_with_no_window_is_never_the_one_spent(self):
        # it has no entry to brighten: Codex writes "premium" with no window
        # after its own limit, in the same second (measured: rollouts of 2026-09-03)
        premium = lambda when: token_count(when, used=None, limit="premium")
        for events in ([token_count(NOW - 60), premium(NOW - 60)],
                       [premium(NOW - 60), token_count(NOW - 60)],
                       [token_count(NOW - 120), premium(NOW - 60)]):
            self.home.rollout(events, when=NOW - 60, thread=T1)
            self.assertEqual({r["id"]: r["threads"] for r in self.rows(threads=[T1])},
                             {"codex:codex": [T1]}, events)

    def test_the_open_threads_may_come_as_any_iterable(self):
        # read twice: to find an old folder's rollout, and to name who spends it
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, day=NOW - 20 * 86400)
        self.assertEqual([(r["id"], r["threads"]) for r in self.rows(threads=iter([T1]))],
                         [("codex:codex", [T1])])

    def test_the_last_reading_in_a_file_wins(self):
        self.home.rollout([token_count(NOW - 120, used=40.0), token_count(NOW - 60, used=65.0)],
                          when=NOW - 60)
        self.assertEqual(self.rows()[0]["seven_day"]["pct"], 65.0)

    def test_each_limit_is_its_own_row_and_one_without_a_window_is_none(self):
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, thread=T1)
        self.home.rollout([token_count(NOW - 30, used=None, limit="premium")], when=NOW - 30,
                          thread=T2)
        self.assertEqual([r["id"] for r in self.rows()], ["codex:codex"])
        self.home.rollout([token_count(NOW - 10, used=3.0, limit="premium")], when=NOW - 10,
                          thread="078b5b4a-0000-7000-8000-00000000000c")
        self.assertEqual(sorted(r["id"] for r in self.rows()), ["codex:codex", "codex:premium"])

    def test_a_window_is_named_by_its_length(self):
        self.home.rollout([token_count(NOW - 60, used=10.0, minutes=300, resets=NOW + 3600,
                                       secondary={"used_percent": 30.0, "window_minutes": 10080,
                                                  "resets_at": CODEX_RESET})], when=NOW - 60)
        row, = self.rows()
        self.assertEqual(row["five_hour"]["pct"], 10.0)
        self.assertEqual(row["seven_day"]["pct"], 30.0)
        # a window of a length ccwho has no name for is not shown as one it
        # has: the newest reading holds none it can name - no row
        self.home.rollout([token_count(NOW - 5, used=10.0, minutes=60)], when=NOW - 5, thread=T2)
        self.assertEqual(self.rows(), [])

    def test_a_window_past_its_reset_is_expired_never_a_number(self):
        self.home.rollout([token_count(NOW - 60, resets=NOW - 10)], when=NOW - 60)
        self.assertEqual(self.rows()[0]["seven_day"],
                         {"state": "expired", "resets_at": NOW - 10, "age": 60})

    def test_a_reading_with_no_limits_is_no_reading(self):
        self.home.rollout([token_count(NOW - 600, used=20.0)], when=NOW - 600, thread=T1)
        self.home.rollout([token_count(NOW - 60, rate_limits=None)], when=NOW - 60, thread=T2)
        self.assertEqual(self.rows()[0]["seven_day"]["pct"], 20.0)

    def test_only_token_count_lines_are_parsed_and_only_numbers_kept(self):
        # what was said is never parsed: a line is read only when it holds
        # "token_count" - and of that, the windows' numbers are kept
        self.home.rollout([{"type": "response_item", "payload": {"type": "message",
                                                                 "content": "rate_limits 99%"}},
                           token_count(NOW - 60)], when=NOW - 60)
        parsed = []
        real = usage.json.loads
        usage.json.loads = lambda text, *a, **k: parsed.append(text) or real(text, *a, **k)
        try:
            row, = self.rows()
        finally:
            usage.json.loads = real
        self.assertEqual(len(parsed), 1)
        self.assertIn(b"token_count" if isinstance(parsed[0], bytes) else "token_count", parsed[0])
        self.assertNotIn("credits", json.dumps(row))
        self.assertNotIn("balance", json.dumps(row))

    def test_a_message_that_says_token_count_is_no_reading(self):
        self.home.rollout([{"type": "response_item", "payload": {
            "type": "message", "content": '{"type": "token_count", "rate_limits": 1}'}}],
            when=NOW - 60)
        self.assertEqual(self.rows(), [])
        # nor is any other event that carries a rate_limits of the right shape
        real = token_count(NOW - 30)
        other = {"timestamp": real["timestamp"], "type": "response_item",
                 "payload": dict(real["payload"], type="message", content="token_count")}
        self.home.rollout([other], when=NOW - 30, thread=T2)
        self.assertEqual(self.rows(), [])

    def test_an_odd_limit_or_no_time_is_no_reading(self):
        odd = token_count(NOW - 60, limit="co dex\x1b[31m")
        timeless = token_count(NOW - 50)
        del timeless["timestamp"]
        self.home.rollout([odd, timeless], when=NOW - 50)
        self.assertEqual(self.rows(), [])

    def test_a_rollout_gone_leaves_the_cache(self):
        keep = self.home.rollout([token_count(NOW - 60)], when=NOW - 60, thread=T1)
        gone = self.home.rollout([token_count(NOW - 30)], when=NOW - 30, thread=T2)
        cache = {}
        self.rows(cache)
        os.remove(gone)
        self.rows(cache)
        self.assertEqual(sorted(k for k in cache if k.startswith("_codex_usage:")),
                         [f"_codex_usage:{keep}"])

    def test_an_open_threads_rollout_in_an_old_folder_is_read(self):
        # a resumed thread writes on in the rollout of the day it began: an open
        # thread's rollout is found by its id, wherever its folder is
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, day=NOW - 20 * 86400)
        self.assertEqual([r["id"] for r in self.rows(threads=[T1])], ["codex:codex"])
        self.assertEqual(self.rows(), [])            # control: old folders are not listed

    def test_a_thread_id_that_is_no_id_finds_nothing(self):
        # an id is a glob pattern's part: "*" would read the whole history
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, day=NOW - 20 * 86400)
        self.assertEqual(self.rows(threads=["*", "../x", 7, None]), [])

    def test_an_open_threads_rollout_is_found_again_when_it_moves(self):
        path = self.home.rollout([token_count(NOW - 600, used=40.0)], when=NOW - 600,
                                 day=NOW - 20 * 86400)
        cache = {}
        self.assertEqual(self.rows(cache, threads=[T1])[0]["seven_day"]["pct"], 40.0)
        os.remove(path)
        self.home.rollout([token_count(NOW - 60, used=65.0)], when=NOW - 60,
                          day=NOW - 19 * 86400)
        self.assertEqual(self.rows(cache, threads=[T1])[0]["seven_day"]["pct"], 65.0)
        os.remove(glob.glob(os.path.join(self.home.dir, "sessions", "*", "*", "*",
                                         f"*{T1}.jsonl"))[0])
        self.rows(cache, threads=[])                  # closed and gone: no key kept
        self.assertEqual([k for k in cache if k.startswith("_codex_path:")], [])

    def test_a_closed_threads_rollout_in_an_old_folder_keeps_its_reading(self):
        # a resumed thread writes on in its first day's folder, past the ones a
        # scan lists: closed, its newest reading must not give way to an older
        # one - while the list runs, its path is kept as long as a reading is
        # (review 2026-10-03)
        old = self.home.rollout([token_count(NOW - 60, used=65.0)], when=NOW - 60,
                                day=NOW - 20 * 86400)
        self.home.rollout([token_count(NOW - 3 * 86400, used=40.0)], when=NOW - 3 * 86400,
                          thread=T2)
        cache = {}
        pct_age = lambda rows: (rows[0]["seven_day"]["pct"], rows[0]["age"])
        self.assertEqual(pct_age(self.rows(cache, threads=[T1])), (65.0, 60))
        self.assertEqual(pct_age(self.rows(cache, threads=[])), (65.0, 60))
        stamp = NOW - 15 * 86400                      # past the keep: the key goes
        os.utime(old, (stamp, stamp))
        self.assertEqual(pct_age(self.rows(cache, threads=[])), (40.0, 3 * 86400))
        self.assertEqual([k for k in cache if k.startswith("_codex_path:")], [])

    def test_a_kept_path_of_another_codex_home_is_not_read(self):
        path = self.home.rollout([token_count(NOW - 60)], when=NOW - 60, day=NOW - 20 * 86400)
        for other in ("/elsewhere/.codex", self.home.dir + ":x"):     # a home that only starts alike
            cache = {f"_codex_path:{other}:{T1}": path}
            self.assertEqual(self.rows(cache, threads=[]), [], other)
            self.assertEqual([k for k in cache if k.startswith("_codex_path:")], [])
        cache = {f"_codex_path:{self.home.dir}:{T1}": path}                    # control
        self.assertEqual(len(self.rows(cache, threads=[])), 1)

    def test_a_rollout_begun_15_days_ago_and_written_13_days_ago_is_read(self):
        # its folder is its first day's: the scan lists folders a day past the keep
        self.home.rollout([token_count(NOW - 13 * 86400)], when=NOW - 13 * 86400,
                          day=NOW - 15 * 86400)
        self.assertEqual(len(self.rows()), 1)

    def test_an_old_folder_with_an_old_file_is_not_read(self):              # control
        self.home.rollout([token_count(NOW - 15 * 86400)], when=NOW - 15 * 86400,
                          day=NOW - 20 * 86400)
        self.assertEqual(self.rows(threads=[T1]), [])

    def test_a_clock_change_skips_no_folder(self):
        # 2026-03-29 is 23 hours long in London: 24-hour steps back from 00:30
        # on the 30th skip its folder (review 2026-10-01)
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/London"
        _time.tzset()
        try:
            now = _time.mktime((2026, 3, 30, 0, 30, 0, 0, 0, -1))
            self.home.rollout([token_count(now - 60)], when=now - 60,
                              day=_time.mktime((2026, 3, 29, 12, 0, 0, 0, 0, -1)))
            self.assertEqual(len(usage.codex_rows(self.home.dir, now)), 1)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            _time.tzset()

    def test_a_scan_reads_recent_folders_and_open_threads_only(self):
        # the history grows by thousands a year: a scan every 2 s must not
        # stat it all (review 2026-10-01: 86 ms at 15,000 rollouts)
        for i in range(30):
            self.home.rollout([token_count(NOW - (20 + i) * 86400)],
                              when=NOW - (20 + i) * 86400,
                              thread=f"078b5b4a-0000-7000-8000-0000000001{i:02d}")
        self.home.rollout([token_count(NOW - 120)], when=NOW - 120, thread=T2)
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, day=NOW - 17 * 86400)
        stats = []
        real = usage.os.stat
        usage.os.stat = lambda p, *a, **k: (stats.append(p) if str(p).endswith(".jsonl")
                                             else None) or real(p, *a, **k)
        try:
            row, = self.rows(threads=[T1])
        finally:
            usage.os.stat = real
        self.assertEqual(row["sessions"], 2)
        self.assertEqual(len(stats), 2, stats)

    def test_a_turn_that_writes_past_64_kb_keeps_its_reading(self):
        path = self.home.rollout([token_count(NOW - 600, used=65.0)], when=NOW - 600)
        cache = {}
        self.assertEqual(self.rows(cache)[0]["seven_day"]["pct"], 65.0)
        with open(path, "a") as fh:                   # the same file, grown
            for _ in range(80):
                fh.write(json.dumps({"type": "response_item", "payload": {
                    "type": "message", "content": "x" * 1000}}) + "\n")
        os.utime(path, (NOW - 30, NOW - 30))
        row, = self.rows(cache)
        self.assertEqual((row["seven_day"]["pct"], row["age"]), (65.0, 600))

    def test_a_replaced_or_shorter_file_is_read_as_new(self):
        path = self.home.rollout([token_count(NOW - 600, used=65.0)], when=NOW - 600)
        cache = {}
        self.assertEqual(len(self.rows(cache)), 1)
        new = path + ".new"                           # a new inode, no reading
        with open(new, "w") as fh:
            fh.write(json.dumps({"type": "session_meta", "payload": {}}) + "\n" + "x" * 900)
        os.replace(new, path)
        os.utime(path, (NOW - 30, NOW - 30))
        self.assertEqual(self.rows(cache), [])
        path = self.home.rollout([token_count(NOW - 600, used=65.0)], when=NOW - 600,
                                 thread=T2)
        self.assertEqual(len(self.rows(cache)), 1)
        with open(path, "r+") as fh:                  # the same inode, shorter
            fh.truncate(10)
        os.utime(path, (NOW - 20, NOW - 20))
        self.assertEqual(self.rows(cache), [])

    def test_a_malformed_reading_is_no_reading_and_no_error(self):
        good = token_count(NOW - 30)
        bad = [["token_count"], {"type": "event_msg", "payload": "token_count"},
               {"timestamp": good["timestamp"], "type": "event_msg", "payload": {
                   "type": "token_count", "rate_limits": {"limit_id": "codex", "primary": {
                       "used_percent": 5, "window_minutes": [10080], "resets_at": 1}}}},
               {"timestamp": good["timestamp"], "type": "event_msg", "payload": {
                   "type": "token_count", "rate_limits": ["token_count"]}},
               {"timestamp": 12, "type": "event_msg", "payload": {
                   "type": "token_count", "rate_limits": good["payload"]["rate_limits"]}}]
        self.home.rollout(bad, when=NOW - 40, thread=T1)
        self.assertEqual(self.rows(), [])
        self.home.rollout(bad + [good], when=NOW - 30, thread=T2)
        self.assertEqual(self.rows()[0]["seven_day"]["pct"], 65.0)

    def test_older_than_two_weeks_is_not_read(self):
        self.home.rollout([token_count(NOW - 15 * 86400)], when=NOW - 15 * 86400)
        self.assertEqual(self.rows(), [])

    def test_a_rollout_from_last_week_is_read_with_no_thread_open(self):
        # owner, 2026-10-03: Codex stays on the line two weeks too - its
        # folders are read that far back, a thread open or not
        self.home.rollout([token_count(NOW - 13 * 86400, resets=NOW - 6 * 86400)],
                          when=NOW - 13 * 86400)
        row, = self.rows()
        self.assertEqual(row["seven_day"]["state"], "expired")
        self.assertEqual(row["age"], 13 * 86400)

    def test_a_reading_far_from_the_end_is_not_looked_for(self):
        # the last token_count is within 8 KB of a file's end (154 files,
        # measured 2026-10-01): the read stops at 64 KB
        self.home.rollout([token_count(NOW - 60)], when=NOW - 60, pad=80)
        self.assertEqual(self.rows(), [])
        self.home.rollout([token_count(NOW - 30)], when=NOW - 30, thread=T2, pad=40)  # control
        self.assertEqual(len(self.rows()), 1)

    def test_a_file_is_read_again_only_when_it_changed(self):
        path = self.home.rollout([token_count(NOW - 60, used=65.0)], when=NOW - 60)
        cache = {}
        self.assertEqual(self.rows(cache)[0]["seven_day"]["pct"], 65.0)
        with open(path, "r+") as fh:                  # the same size, the same inode
            text = fh.read()
            fh.seek(0)
            fh.write(text.replace("65.0", "30.0"))
        os.utime(path, (NOW - 60, NOW - 60))
        self.assertEqual(self.rows(cache)[0]["seven_day"]["pct"], 65.0)
        os.utime(path, (NOW - 59, NOW - 59))
        self.assertEqual(self.rows(cache)[0]["seven_day"]["pct"], 30.0)

    def test_no_codex_home_is_no_rows(self):
        self.assertEqual(usage.codex_rows(os.path.join(self.home.dir, "nope"), NOW), [])

    def test_a_broken_line_is_skipped(self):
        path = self.home.rollout([token_count(NOW - 60)], when=NOW - 60)
        with open(path, "a") as fh:
            fh.write('{"type": "event_msg", "payload": {"type": "token_count", "rate_l\n')
        os.utime(path, (NOW - 60, NOW - 60))
        self.assertEqual(self.rows()[0]["seven_day"]["pct"], 65.0)


class TestCodexOnTheUsageLine(unittest.TestCase):
    """On the line two weeks after its last reading, as a Claude account (owner,
    2026-10-03 - it was only while a thread was open, D23); D24: named by its limit."""
    CODEX = {"id": "codex:codex", "kind": "codex", "brand": "oai", "email": "", "label": "",
             "sessions": 0, "age": 60, "five_hour": None,
             "seven_day": {"state": "ok", "pct": 65.0, "resets_at": CODEX_RESET, "age": 60}}
    FACTS = {"usage_roots": [{"root": "/h/.claude", "state": "ours", "opted_out": False}]}

    def test_it_follows_the_claude_accounts_as_oai_codex(self):
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1", email="taylor@example.com")
        s = usage.snapshot([r], NOW, {"s1"}, self.FACTS, codex=[self.CODEX])
        self.assertEqual([a["id"] for a in s["accounts"]], ["login:a", "codex:codex"])
        line = text(usage.usage_lines(s, 200))[0]
        self.assertIn("  │  oai:codex 7d 65%↑/57% ↻", line)
        self.assertTrue(line.startswith("usage  ant:taylor 5h 5%"), line)

    def test_codex_alone_is_a_line(self):
        s = usage.snapshot([], NOW, set(), {"usage_roots": []}, codex=[self.CODEX])
        self.assertEqual(s["state"], "ok")
        self.assertTrue(text(usage.usage_lines(s, 200))[0].startswith("usage  oai:codex 7d 65%"))

    def test_an_open_thread_spends_its_entry(self):
        # a highlighted Codex row brightens its entry, as a Claude row its account
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1", email="taylor@example.com")
        s = usage.snapshot([r], NOW, {"s1"}, self.FACTS,
                           codex=[dict(self.CODEX, threads=[T1])])
        self.assertEqual(s["sessions"], {"s1": "login:a", T1: "codex:codex"})
        bright = lambda sel: "".join(t for line in usage.usage_lines(s, 200, selected=sel)
                                     for t, st in line if st == "plain")
        self.assertIn("oai:codex", bright(s["sessions"][T1]))
        self.assertNotIn("taylor", bright(s["sessions"][T1]))
        self.assertNotIn("oai:codex", bright(s["sessions"]["s1"]))      # control
        # a row with no threads (CODEX has none): nothing spends it
        s = usage.snapshot([r], NOW, {"s1"}, self.FACTS, codex=[self.CODEX])
        self.assertEqual(s["sessions"], {"s1": "login:a"})

    def test_no_codex_no_entry(self):                                     # control
        r = reading("login:a", five=(5, FIVE_RESET), sid="s1")
        for codex in (None, []):
            s = usage.snapshot([r], NOW, {"s1"}, self.FACTS, codex=codex)
            self.assertNotIn("oai", text(usage.usage_lines(s, 200))[0])

    def test_a_copied_name_names_it(self):
        self.assertEqual(usage.resolve_id("oai:codex", ["login:a", "codex:codex"]),
                         "codex:codex")
        # the line's own name, whole: "codex" is a prefix of "codex:premium" too
        ids = ["login:a", "codex:codex", "codex:premium"]
        self.assertEqual(usage.resolve_id("oai:codex", ids), "codex:codex")
        self.assertEqual(usage.resolve_id("oai:premium", ids), "codex:premium")
        self.assertIsNone(usage.resolve_id("ant:codex", ids))      # not a Claude account
        self.assertIsNone(usage.resolve_id("ant:codex", ["login:a", "codex:codex"]))


# ------------------------------------------------------------ what a session leaves behind
# The owner's report, 2026-10-11: one token showed no 7d at all, and another
# showed 89% where it was at 100%. Both were readings ccwho had and then wrote
# over: a window that Claude Code leaves out of a reply, and the newest
# reading of an account that a session stopped spending.
FIVE_ONLY = {"five_hour": {"used_percentage": 100, "resets_at": FIVE_RESET}}
FP_B = "b" * 16


class TestAWindowLeftOut(unittest.TestCase):
    """Claude Code can hand the statusLine one window alone: at a window's reset
    it runs it again with that window left out, and some replies carry one
    window only (measured 2026-10-11: a reply at 15:08:58 had the 7d and no 5h,
    while the 5h stood at 100% until 18:40). The other window is kept from the
    session's last reading of the same account, with the time it was read."""

    def setUp(self):
        self.h = Home()
        self.h.add(reply(NOW - 3600))

    def rec(self, rl, previous=None, now=NOW, pid=PID, fp=FP, auth=None):
        return usage.record(self.h.payload(rl), {}, self.h.dir, now, previous,
                            claude_pid=pid,
                            claude_auth={"token_fp": fp} if auth is None else auth)

    def test_a_window_left_out_after_its_reset_stays_on_the_line_expired(self):
        before = self.rec(limits(100, 63, week_reset=NOW - 2), now=NOW - 300)
        after = self.rec(FIVE_ONLY, previous=before)
        self.assertEqual(after["rate_limits"]["seven_day"],
                         {"used_percentage": 63, "resets_at": NOW - 2,
                          "measured_at": NOW - 3600, "received_at": NOW - 300})
        row, = usage.accounts([after], NOW)
        self.assertEqual(row["seven_day"]["state"], "expired")
        self.assertIn(" · 7d expired ↻", text(usage.usage_lines(snap([row]), 200))[0])

    def test_a_window_left_out_before_its_reset_keeps_its_number_and_its_age(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.h.add(reply(NOW - 10))
        after = self.rec(FIVE_ONLY, previous=before)
        row, = usage.accounts([after], NOW)
        self.assertEqual((row["seven_day"]["pct"], row["seven_day"]["age"]), (63, 3600))
        self.assertEqual((row["five_hour"]["pct"], row["five_hour"]["age"]), (100, 10))
        line = text(usage.usage_lines(snap([row]), 200))[0]
        self.assertEqual(line.count("ago"), 1)
        self.assertTrue(line.endswith("(1h ago)"), line)

    def test_a_newer_reading_elsewhere_beats_a_kept_window(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.h.add(reply(NOW - 10))
        after = self.rec(FIVE_ONLY, previous=before)
        other = reading("token:" + FP, week=(70, WEEK_RESET), measured=NOW - 100,
                        sid="other", kind="token")
        for order in ([after, other], [other, after]):
            row, = usage.accounts(order, NOW)
            self.assertEqual(row["seven_day"]["pct"], 70)
        older = reading("token:" + FP, week=(50, WEEK_RESET), measured=NOW - 7200,
                        sid="other", kind="token")                         # control
        row, = usage.accounts([after, older], NOW)
        self.assertEqual(row["seven_day"]["pct"], 63)

    def test_a_window_kept_twice_keeps_the_time_it_was_read(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.h.add(reply(NOW - 1800))
        once = self.rec(FIVE_ONLY, previous=before, now=NOW - 1700)
        self.h.add(reply(NOW - 10))
        twice = self.rec(FIVE_ONLY, previous=once)
        self.assertEqual(twice["rate_limits"]["seven_day"]["measured_at"], NOW - 3600)
        self.assertEqual(twice["rate_limits"]["seven_day"]["received_at"], NOW - 3500)

    def test_a_window_from_an_unmeasured_reading_takes_no_new_time(self):
        os.remove(self.h.transcript)
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.assertIsNone(before["measured_at"])                            # control
        open(self.h.transcript, "w").close()
        self.h.add(reply(NOW - 10))
        after = self.rec(FIVE_ONLY, previous=before)
        self.assertIsNone(after["rate_limits"]["seven_day"]["measured_at"])
        row, = usage.accounts([after], NOW)
        self.assertEqual(row["seven_day"]["age"], 3500)

    def test_the_status_bar_says_a_kept_windows_age(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.h.add(reply(NOW - 10))
        after = self.rec(FIVE_ONLY, previous=before)
        out = usage.ANSI_RE.sub("", usage.status_text(after, NOW))
        five, week = out.split(" · 7d ")
        self.assertNotIn("ago", five)
        self.assertIn("(1h ago)", week)

    def test_a_kept_window_is_read_back_from_its_file(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        self.h.add(reply(NOW - 10))
        after = self.rec(FIVE_ONLY, previous=before)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, SID + ".json"), "w") as fh:
            json.dump(after, fh)
        row, = usage.accounts(usage.load_readings(d, NOW), NOW)
        self.assertEqual(row["seven_day"]["age"], 3600)

    def test_a_payload_names_no_time_of_its_own(self):
        # the times are what ccwho kept: Claude Code's own fields are not taken
        rl = limits(40, 63)
        rl["seven_day"]["measured_at"] = NOW - 99999
        rl["seven_day"]["received_at"] = NOW - 99999
        r = self.rec(rl)
        self.assertEqual(r["rate_limits"]["seven_day"], {"used_percentage": 63,
                                                         "resets_at": WEEK_RESET})

    def test_a_stored_reading_with_no_receipt_time_gives_nothing(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        del before["received_at"]
        self.assertNotIn("seven_day", self.rec(FIVE_ONLY, previous=before)["rate_limits"])
        before["received_at"] = NOW - 3500                                  # control
        self.assertIn("seven_day", self.rec(FIVE_ONLY, previous=before)["rate_limits"])

    def test_a_login_to_the_same_account_keeps_the_window(self):
        before = self.rec(limits(100, 50), now=NOW - 3500, auth={})
        self.h.add(login_success(NOW - 300))                      # the same account
        self.h.add(reply(NOW - 10))
        half = self.rec({"seven_day": {"used_percentage": 52, "resets_at": WEEK_RESET}},
                        previous=before, auth={})
        self.assertEqual(half["first_account"]["id"], "login:uuid-a")      # control
        self.assertEqual(half["rate_limits"]["five_hour"]["used_percentage"], 100)

    def test_a_window_older_than_two_weeks_is_not_kept(self):
        old = self.rec(limits(40, 63), now=NOW - 15 * 86400)
        self.assertNotIn("seven_day", self.rec(FIVE_ONLY, previous=old)["rate_limits"])
        young = self.rec(limits(40, 63), now=NOW - 13 * 86400)              # control
        self.assertIn("seven_day", self.rec(FIVE_ONLY, previous=young)["rate_limits"])

    def test_a_window_that_comes_back_is_the_new_one(self):
        before = self.rec(limits(100, 63, week_reset=NOW - 2), now=NOW - 300)
        after = self.rec(limits(100, 0, week_reset=NOW + D7), previous=before)
        self.assertEqual(after["rate_limits"]["seven_day"],
                         {"used_percentage": 0, "resets_at": NOW + D7})

    def test_a_new_claude_for_the_same_account_keeps_it(self):
        before = self.rec(limits(100, 63, week_reset=NOW - 2), now=NOW - 300)
        after = self.rec(FIVE_ONLY, previous=before, pid=PID + 1)
        self.assertEqual(after["rate_limits"]["seven_day"]["resets_at"], NOW - 2)

    def test_another_accounts_window_is_not_carried(self):
        before = self.rec(limits(100, 63), now=NOW - 300)
        after = self.rec(FIVE_ONLY, previous=before, pid=PID + 1, fp=FP_B)
        self.assertEqual(after["first_account"]["id"], "token:" + FP_B)   # control
        self.assertNotIn("seven_day", after["rate_limits"])

    def test_no_window_goes_into_a_reading_that_is_not_sure(self):
        before = self.rec(limits(40, 63), now=NOW - 3500)
        after = self.rec(FIVE_ONLY, previous=before, auth={})       # the login: not sure
        self.assertTrue(after["unsure"])                                    # control
        self.assertNotIn("seven_day", after["rate_limits"])

    def test_an_idle_window_is_kept_too(self):
        rl = {"five_hour": {"used_percentage": 3, "resets_at": FIVE_RESET},
              "seven_day": {"used_percentage": 0, "resets_at": None}}
        before = self.rec(rl, now=NOW - 3500)
        after = self.rec(FIVE_ONLY, previous=before)
        self.assertEqual(after["rate_limits"]["seven_day"],
                         {"used_percentage": 0, "resets_at": None,
                          "measured_at": NOW - 3600, "received_at": NOW - 3500})

    def test_an_unsure_readings_window_is_not_carried(self):
        before = self.rec(limits(100, 63), now=NOW - 300)
        before["unsure"] = True
        after = self.rec(FIVE_ONLY, previous=before)
        self.assertFalse(after["unsure"])                                   # control
        self.assertNotIn("seven_day", after["rate_limits"])


class TestASessionThatChangesAccount(unittest.TestCase):
    """A session's file holds one account. When the session stops spending it
    (a new claude with another token, a /login, a change it cannot be sure of),
    that account's newest reading is kept in a file of its own."""

    def setUp(self):
        self.h = Home()
        self.h.add(reply(NOW - 600))
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def rec(self, week, previous=None, now=NOW, pid=PID, auth=None):
        return usage.record(self.h.payload(limits(0, week)), {}, self.h.dir, now, previous,
                            claude_pid=pid,
                            claude_auth={"token_fp": FP} if auth is None else auth)

    def store(self, *named):
        for name, rec in named:
            with open(os.path.join(self.dir, name), "w") as fh:
                json.dump(rec, fh)
        return usage.load_readings(self.dir, NOW + 600)

    def test_the_old_account_keeps_its_newest_reading(self):
        # what the owner saw: c0b0 read 100% in a session, the session moved on
        # to another token, and c0b0 fell back to a reading 3 days old
        older = reading("token:" + FP, week=(89, WEEK_RESET), measured=NOW - 3 * 86400,
                        sid="other", kind="token")
        on_a = self.rec(100)
        on_b = self.rec(37, previous=on_a, now=NOW + 60, pid=PID + 1,
                        auth={"token_fp": FP_B})
        name, kept = usage.retired(on_a, on_b, NOW + 60)
        self.assertEqual(name, f"{SID}.token-{FP}.json")
        readings = self.store(("other.json", older), (SID + ".json", on_b), (name, kept))
        rows = {r["id"]: r for r in usage.accounts(readings, NOW + 600)}
        self.assertEqual(rows["token:" + FP]["seven_day"]["pct"], 100)
        self.assertEqual(rows["token:" + FP_B]["seven_day"]["pct"], 37)

    def test_the_session_spends_its_new_account_whatever_the_file_order(self):
        on_a = self.rec(100)
        on_b = self.rec(37, previous=on_a, now=NOW + 60, pid=PID + 1,
                        auth={"token_fp": FP_B})
        name, kept = usage.retired(on_a, on_b, NOW + 60)
        readings = self.store((SID + ".json", on_b), (name, kept))
        for order in (readings, readings[::-1]):
            self.assertEqual(usage.session_accounts(order), {SID: "token:" + FP_B})

    def test_a_change_it_cannot_be_sure_of_keeps_the_old_reading(self):
        on_a = self.rec(100, auth={})
        self.h.login("b@example.com", "uuid-b")
        unsure = self.rec(37, previous=on_a, now=NOW + 60, auth={})
        self.assertTrue(unsure["unsure"])                                   # control
        name, kept = usage.retired(on_a, unsure, NOW + 60)
        self.assertEqual(name, f"{SID}.login-uuid-a.json")
        self.assertEqual(kept["rate_limits"], on_a["rate_limits"])

    def test_a_reading_from_before_the_fix_is_kept_for_no_login(self):
        """A reading with no confirmed claude named a token session from the
        login (#28). When its claude is read, record() drops that name: the
        numbers were the token's, and the login must not get them."""
        for drop in (lambda r: r.pop("claude_pid"), lambda r: r.update(claude_pid=None)):
            old = usage.record(self.h.payload(limits(0, 100)), {}, self.h.dir, NOW, None)
            drop(old)
            self.assertEqual(old["first_account"]["id"], "login:uuid-a")    # control
            now_read = self.rec(37, previous=old, now=NOW + 60)
            self.assertEqual(now_read["first_account"]["id"], "token:" + FP)
            self.assertIsNone(usage.retired(old, now_read, NOW + 60))

    def test_an_unconfirmed_login_reading_is_kept_when_the_login_changes(self):
        # the before-#28 rule is for a claude read now that holds a token: an
        # unconfirmed login reading followed by another login is a real move
        old = usage.record(self.h.payload(limits(0, 100)), {}, self.h.dir, NOW, None)
        self.assertIsNone(old["claude_pid"])                                # control
        self.h.login("b@example.com", "uuid-b")
        moved = self.rec(37, previous=old, now=NOW + 60, auth={})
        self.assertTrue(moved["unsure"])
        self.assertEqual(usage.retired(old, moved, NOW + 60)[0], f"{SID}.login-uuid-a.json")

    def test_an_unconfirmed_login_reading_is_kept_when_no_claude_is_read_now(self):
        old = usage.record(self.h.payload(limits(0, 100)), {}, self.h.dir, NOW, None)
        moved = usage.record(self.h.payload(limits(0, 37)), {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN},
                             self.h.dir, NOW + 60, old)
        self.assertTrue(moved["unsure"])                                    # control
        self.assertEqual(usage.retired(old, moved, NOW + 60)[0], f"{SID}.login-uuid-a.json")

    def test_a_login_session_whose_claude_changed_to_a_token_keeps_the_login(self):
        on_login = self.rec(100, auth={})
        self.assertEqual(on_login["first_account"]["id"], "login:uuid-a")   # control
        on_token = self.rec(37, previous=on_login, now=NOW + 60, pid=PID + 1)
        name, kept = usage.retired(on_login, on_token, NOW + 60)
        self.assertEqual(name, f"{SID}.login-uuid-a.json")

    def test_a_claude_that_can_no_longer_be_read_leaves_the_reading(self):
        on_a = self.rec(100)
        gap = usage.record(self.h.payload(limits(0, 37)), {}, self.h.dir, NOW + 60, on_a,
                           claude_pid=None, claude_auth=None)
        self.assertTrue(gap["unsure"])                                      # control
        self.assertEqual(usage.retired(on_a, gap, NOW + 60)[0], f"{SID}.token-{FP}.json")
        again = self.rec(37, previous=on_a, now=NOW + 60)                   # control
        self.assertIsNone(usage.retired(on_a, again, NOW + 60))

    def test_a_new_claude_whose_account_cannot_be_read_leaves_the_reading(self):
        on_a = self.rec(100)
        os.remove(os.path.join(self.h.dir, ".claude.json"))
        unknown = self.rec(37, previous=on_a, now=NOW + 60, pid=PID + 1, auth={})
        self.assertIsNone(unknown["first_account"]["id"])                   # control
        self.assertEqual(usage.retired(on_a, unknown, NOW + 60)[0], f"{SID}.token-{FP}.json")

    def test_a_session_back_on_an_account_takes_its_kept_reading_back(self):
        # review 2: after a gap the kept reading stayed, and an unmeasured
        # newer reading of the same session lost to it
        on_a = self.rec(50)
        gap = usage.record(self.h.payload(limits(0, 37)), {}, self.h.dir, NOW + 60, on_a,
                           claude_pid=None, claude_auth=None)
        back = self.rec(80, previous=gap, now=NOW + 120)
        self.assertEqual(usage.taken_back(gap, back), f"{SID}.token-{FP}.json")
        self.assertIsNone(usage.taken_back(on_a, self.rec(52, previous=on_a)))   # control
        self.assertIsNone(usage.taken_back(on_a, gap))                            # control
        moved = self.rec(37, previous=on_a, now=NOW + 60, pid=PID + 1, auth={"token_fp": FP_B})
        self.assertEqual(usage.taken_back(on_a, moved), f"{SID}.token-{FP_B}.json")

    def back_after_a_gap(self, rl, measured=True):
        """(the kept reading, the session's reading back on the account)."""
        on_a = self.rec(100)
        gap = usage.record(self.h.payload(limits(0, 37)), {}, self.h.dir, NOW + 60, on_a,
                           claude_pid=None, claude_auth=None)
        _, kept = usage.retired(on_a, gap, NOW + 60)
        if not measured:
            os.remove(self.h.transcript)
        back = usage.record(self.h.payload(rl), {}, self.h.dir, NOW + 120, gap,
                            claude_pid=PID, claude_auth={"token_fp": FP})
        return kept, back

    def test_back_on_an_account_the_kept_reading_fills_the_window_it_lacks(self):
        kept, back = self.back_after_a_gap({"seven_day": {"used_percentage": 52,
                                                          "resets_at": WEEK_RESET}})
        self.assertNotIn("five_hour", back["rate_limits"])                  # control
        merged = usage.merge_kept(back, kept, NOW + 120)
        self.assertEqual(merged["rate_limits"]["five_hour"],
                         {"used_percentage": 0, "resets_at": FIVE_RESET,
                          "measured_at": NOW - 600, "received_at": NOW})
        self.assertEqual(merged["rate_limits"]["seven_day"]["used_percentage"], 52)

    def test_back_with_no_reply_time_its_own_numbers_say_no_age(self):
        # review 4: a time lent from the kept reading gave fresh numbers "(2h ago)"
        kept, back = self.back_after_a_gap({"seven_day": {"used_percentage": 100,
                                                          "resets_at": WEEK_RESET}},
                                           measured=False)
        merged = usage.merge_kept(back, kept, NOW + 600)
        self.assertIsNone(merged["measured_at"])
        out = usage.ANSI_RE.sub("", usage.status_text(merged, NOW + 600))
        five, week = out.split(" · 7d ")
        self.assertIn("(20m ago)", five)                    # the kept 5h: its own age
        self.assertNotIn("ago", week)

    def test_merged_windows_keep_the_times_they_were_read(self):
        # the kept reading was itself half a reading: its 5h has older times
        on_a = self.rec(100, now=NOW - 500)
        self.h.add(reply(NOW - 100))
        half = usage.record(self.h.payload({"seven_day": {"used_percentage": 40,
                                                          "resets_at": WEEK_RESET}}),
                            {}, self.h.dir, NOW - 40, on_a, claude_pid=PID,
                            claude_auth={"token_fp": FP})
        self.assertEqual(half["rate_limits"]["five_hour"]["measured_at"], NOW - 600)  # control
        gap = usage.record(self.h.payload(limits(0, 37)), {}, self.h.dir, NOW, half,
                           claude_pid=None, claude_auth=None)
        _, kept = usage.retired(half, gap, NOW)
        back = usage.record(self.h.payload({"seven_day": {"used_percentage": 41,
                                                          "resets_at": WEEK_RESET}}),
                            {}, self.h.dir, NOW + 60, gap, claude_pid=PID,
                            claude_auth={"token_fp": FP})
        merged = usage.merge_kept(back, kept, NOW + 60)
        self.assertEqual(merged["rate_limits"]["five_hour"]["measured_at"], NOW - 600)
        between = reading("token:" + FP, five=(30, FIVE_RESET), measured=NOW - 300,
                          sid="other", kind="token")
        row, = usage.accounts([merged, between], NOW + 60)
        self.assertEqual(row["five_hour"]["pct"], 30)

    def test_a_kept_file_older_than_two_weeks_merges_nothing(self):
        kept, back = self.back_after_a_gap({"seven_day": {"used_percentage": 52,
                                                          "resets_at": WEEK_RESET}})
        old = dict(kept, received_at=NOW - 15 * 86400)
        self.assertNotIn("five_hour", usage.merge_kept(back, old, NOW + 120)["rate_limits"])
        young = dict(kept, received_at=NOW - 13 * 86400)                    # control
        self.assertIn("five_hour", usage.merge_kept(back, young, NOW + 120)["rate_limits"])

    def test_a_kept_file_the_session_is_back_on_never_wins(self):
        # review 4: a run killed before it removed the kept file left it there
        on_a = reading("token:" + FP, week=(50, WEEK_RESET), measured=NOW - 600, kind="token")
        kept = dict(on_a, retired_at=NOW - 300)
        main = reading("token:" + FP, week=(60, WEEK_RESET), received=NOW - 10, kind="token")
        row, = usage.accounts([kept, main], NOW)
        self.assertEqual(row["seven_day"]["pct"], 60)
        moved = reading("token:" + FP_B, week=(5, WEEK_RESET), received=NOW - 10, kind="token")
        rows = {r["id"]: r for r in usage.accounts([kept, moved], NOW)}       # control
        self.assertEqual(rows["token:" + FP]["seven_day"]["pct"], 50)

    def test_a_kept_reading_of_another_account_or_session_merges_nothing(self):
        kept, back = self.back_after_a_gap({"seven_day": {"used_percentage": 52,
                                                          "resets_at": WEEK_RESET}})
        other_acct = dict(kept, first_account={"kind": "token", "id": "token:" + FP_B})
        other_sid = dict(kept, session_id="other")
        no_time = {k: v for k, v in kept.items() if k != "received_at"}
        for junk in (None, "x", {}, other_acct, other_sid, dict(kept, unsure=True), no_time):
            self.assertEqual(usage.merge_kept(back, junk, NOW + 120), back, junk)
        self.assertNotEqual(usage.merge_kept(back, kept, NOW + 120), back)  # control

    def test_the_same_account_leaves_nothing(self):                        # control
        a1 = self.rec(10)
        self.assertIsNone(usage.retired(a1, self.rec(12, previous=a1, now=NOW + 60), NOW + 60))

    def test_an_unsure_or_missing_reading_leaves_nothing(self):
        on_b = self.rec(37, pid=PID + 1, auth={"token_fp": FP_B})
        unsure = dict(self.rec(100), unsure=True)
        for previous in (None, "junk", {}, {"session_id": SID}, unsure,
                         dict(self.rec(100), rate_limits={})):
            self.assertIsNone(usage.retired(previous, on_b, NOW + 60), previous)

    def test_an_odd_account_id_still_makes_a_plain_file_name(self):
        on_a = self.rec(100, auth={})
        on_a["first_account"] = {"kind": "login", "id": "login:../a b/ä", "email": ""}
        name, kept = usage.retired(on_a, self.rec(37), NOW + 60)
        self.assertNotIn(os.sep, name)
        self.assertEqual(len(self.store((name, kept))), 1)

    def test_a_kept_reading_is_read_and_its_temp_file_is_not(self):
        on_a = self.rec(100)
        name, kept = usage.retired(on_a, self.rec(37, pid=PID + 1, auth={"token_fp": FP_B}),
                                   NOW + 60)
        self.assertEqual(len(self.store((name, kept))), 1)
        self.assertEqual(len(self.store((name + ".123.tmp", kept))), 1)     # still the one


class TestAResetDaysAwaySaysItsTime(unittest.TestCase):
    """A reset more than a day away says its day and its time ("↻Mon21:00"):
    its day alone is not enough to plan by (owner, 2026-10-11)."""

    FIVE = NOW + 0.2 * H5
    WEEK = NOW + 3 * 86400 + 1234

    def rows(self, pct=100):
        return [acct_row("token:c0b0c0b0", kind="token", five=(3, self.FIVE), week=(pct, self.WEEK)),
                acct_row("token:ebdfebdf", kind="token", five=(40, self.FIVE), week=(40, self.WEEK))]

    def test_short_of_room_one_line_keeps_the_used_up_time_longest(self):
        # review 1: at 100% the reset is what you wait for (owner, 2026-10-11)
        day_time = _time.strftime("%a%H:%M", _time.localtime(self.WEEK))
        cut = len(day_time) - len(_time.strftime("%a", _time.localtime(self.WEEK)))
        for pct in (100, 99.6):                                   # 99.6 prints as 100%
            full = text(usage.usage_lines(snap(self.rows(pct)), 300))
            self.assertEqual(len(full), 1)                                  # control
            self.assertEqual(full[0].count(day_time), 2)                    # control
            line, = text(usage.usage_lines(snap(self.rows(pct)), len(full[0]) - cut))
            c0b0, ebdf = line.split(usage.SEP)
            self.assertIn("7d 100%↑/57% ↻" + day_time, c0b0)
            self.assertTrue(ebdf.endswith("↻" + _time.strftime("%a", _time.localtime(self.WEEK))),
                            ebdf)
        # review 2: 99% is not used up - its time goes with the others'
        full = text(usage.usage_lines(snap(self.rows(99)), 300))
        line, = text(usage.usage_lines(snap(self.rows(99)), len(full[0]) - cut))
        self.assertNotIn(day_time, line)

    def test_short_of_room_a_stacked_entry_keeps_the_used_up_time_longest(self):
        long_ago = NOW - 3 * 86400
        mixed = acct_row("token:c0b0c0b0", kind="token", five="expired", week=(100, self.WEEK))
        mixed["five_hour"]["resets_at"] = long_ago
        alone, = text(usage.usage_lines(snap([mixed]), 300))
        self.assertIn("5h expired ↻" + _time.strftime("%a%H:%M", _time.localtime(long_ago)),
                      alone)                                                # control
        first, _ = text(usage.usage_lines(snap([mixed, self.rows()[1]]), len(alone) - 1))
        self.assertIn("5h expired ↻" + _time.strftime("%a", _time.localtime(long_ago)) + " · ",
                      first)
        self.assertIn("7d 100%↑/57% ↻" + _time.strftime("%a%H:%M", _time.localtime(self.WEEK)),
                      first)

    def test_short_of_room_it_says_the_day_before_it_drops_the_resets(self):
        # the review's case: on its own line, the used-up account lost its
        # 5h reset too, where the other account kept both
        alone = text(usage.usage_lines(snap(self.rows()[:1]), 200))[0]
        self.assertIn(_time.strftime("%a%H:%M", _time.localtime(self.WEEK)), alone)  # control
        c0b0, ebdf = text(usage.usage_lines(snap(self.rows()), len(alone) - 1))
        self.assertIn("↻" + _time.strftime("%H:%M", _time.localtime(self.FIVE)), c0b0)
        self.assertTrue(c0b0.endswith("↻" + _time.strftime("%a", _time.localtime(self.WEEK))),
                        c0b0)
        self.assertEqual(ebdf.count("↻"), 2)                                # control

    def test_short_of_room_one_line_says_the_day_before_it_stacks(self):
        week = _time.localtime(self.WEEK)
        cut = len(_time.strftime("%a%H:%M", week)) - len(_time.strftime("%a", week))
        full = text(usage.usage_lines(snap(self.rows()), 300))
        self.assertEqual(len(full), 1)                                      # control
        line, = text(usage.usage_lines(snap(self.rows()), len(full[0]) - cut - 1))
        self.assertNotIn(_time.strftime("%a%H:%M", _time.localtime(self.WEEK)), line)
        self.assertEqual(line.count("↻"), 4)

    def line(self, pct, reset):
        r = acct_row("token:1a2b3c4d", kind="token", week=(pct, reset))
        return text(usage.usage_lines(snap([r]), 200))[0]

    def test_a_used_up_window_says_the_day_and_the_time(self):
        reset = NOW + 3 * 86400 + 1234
        day_time = _time.strftime("%a%H:%M", _time.localtime(reset))
        self.assertIn("7d 100%↑/", self.line(100, reset))
        self.assertIn("↻" + day_time, self.line(100, reset))
        self.assertIn("↻" + day_time, self.line(99.6, reset))     # shown as 100%

    def test_below_100_it_says_the_day_and_the_time_too(self):
        # owner, 2026-10-11: the 7d reset says its time, not only its day
        reset = NOW + 3 * 86400 + 1234
        day_time = _time.strftime("%a%H:%M", _time.localtime(reset))
        for pct in (99, 40, 0):
            self.assertIn("↻" + day_time, self.line(pct, reset), pct)

    def test_within_a_day_it_says_the_time_as_before(self):                # control
        reset = NOW + 3600
        for pct in (100, 40):
            line = self.line(pct, reset)
            self.assertIn("↻" + _time.strftime("%H:%M", _time.localtime(reset)), line)
            self.assertNotIn(_time.strftime("%a%H:%M", _time.localtime(reset)), line)

    def test_the_day_and_the_time_have_no_space_between(self):
        # owner, 2026-10-12: no space - "Thu06:00", not "Thu 06:00"
        reset, gone = NOW + 3 * 86400 + 1234, NOW - 3 * 86400
        rec = reading("token:1a2b3c4d", week=(40, reset), kind="token", measured=NOW)
        row = {"id": "x", "label": "x", "sessions": 1, "age": 5,
               "five_hour": {"state": "expired", "resets_at": gone},
               "seven_day": {"state": "ok", "pct": 40, "resets_at": reset}}
        joined = r"[A-Z][a-z]{2}[0-2][0-9]:[0-5][0-9]"
        spaced = r"[A-Z][a-z]{2} [0-2][0-9]:[0-5][0-9]"
        for where, out in (("usage line", self.line(40, reset)),
                           ("status bar", usage.ANSI_RE.sub("", usage.status_text(rec, NOW))),
                           ("ccwho usage", usage.format_row(row, NOW))):
            self.assertRegex(out, "↻" + joined, where)
            self.assertNotRegex(out, spaced, where)
        self.assertRegex(usage.format_row(row, NOW), r"5h expired \(reset " + joined + r"\)")

    def test_the_status_bar_says_it_too(self):
        reset = NOW + 3 * 86400 + 1234
        for pct in (100, 40):
            rec = reading("token:1a2b3c4d", week=(pct, reset), kind="token", measured=NOW)
            out = usage.ANSI_RE.sub("", usage.status_text(rec, NOW))
            self.assertIn("↻" + _time.strftime("%a%H:%M", _time.localtime(reset)), out, pct)
