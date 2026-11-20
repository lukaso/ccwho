"""Subscription usage per account, as each session's statusLine is handed it.

Claude Code gives a statusLine command `rate_limits` - the 5-hour and 7-day
windows of the account THAT session spends (measured 2026-09-25, 2.1.282: a
machine login and a CLAUDE_CODE_OAUTH_TOKEN session both get it, with different
numbers). It does NOT give the statusLine the token itself (measured 2026-09-28,
2.1.283, #28): the account is read from the claude that runs it. ccwho never
logs in and never calls the usage endpoint, which needs the keychain token,
403s for setup-tokens and 429s when polled. It records what it is handed, one
file per session, and the list reads them back.

Three things are easy to get wrong, and each has a rule here:

- WHICH ACCOUNT. The harness spends an env token before the machine login, so a
  token session is the token's fingerprint (sha256, 16 hex - the token itself is
  never kept). A login session is the login in ITS config dir's .claude.json.
  A new token is a new account; nothing is ever merged. The token and config
  dir are the claude process's own: the statusLine's environment lacks the token.
  A new claude process for a session (--resume) reads its credential afresh, so
  its first account starts again.
- WHICH READING. Every session reports the numbers from its OWN last reply, so an
  idle session hands over an old 5% long after a busy one saw 60%. Receipt time
  orders nothing: the reading's measured time is its session's last reply in the
  transcript. Without one, usage in a window only rises, so the highest wins.
- AFTER THE RESET. A window past its resets_at is expired, not 0%: another
  session or machine may already have spent the new one.
- HALF A READING. Claude Code can hand over one window alone: at the other
  one's reset, and in some replies. The reading keeps the other window from
  the session's last one, with the time that one was read.

A session's file holds one account. When the session moves on to another, the
old account's newest reading is kept in a file of its own (retired).

Pure over its inputs apart from reading the transcript tail and .claude.json it
is pointed at. The runner owns stdin, the environment and every write.
"""
from __future__ import annotations

import datetime
import glob
import json
import os
import re
import time
import unicodedata

import ccwho_procs
import ccwho_text

VERSION = 1
WINDOWS = ("five_hour", "seven_day")
SHORT = {"five_hour": "5h", "seven_day": "7d"}
BRANDS = ("ant", "oai")            # Anthropic, OpenAI: the word before ":" in a name
# an account stays on the line this long after its last reading: past a weekly
# reset, not forever (owner, 2026-10-03 - it was 8 days, and only while live)
KEEP_SECONDS = 14 * 86400
SAME_WINDOW = 60                  # resets this close are one window, reported twice
TAIL_BYTES = 256 * 1024
# Session ids are UUIDs. \Z, not $: $ lets a trailing newline through.
_SID = re.compile(r"[0-9A-Za-z-]{1,64}\Z")
# <session>.json, or <session>.<account>.json: what a session left an account (retired)
_READING = re.compile(r"[0-9A-Za-z-]{1,64}(\.[0-9A-Za-z-]{1,64})?\.json\Z")
# What Claude Code writes after a /login inside the session. A plain string -
# the same words inside a tool call or its output are not a login.
_LOGIN_OK = "<local-command-stdout>Login successful"


def fingerprint(token):
    return ccwho_procs.token_fingerprint(token)


def account_of(env, home, claude_auth=None):
    """The account a session spends, named without its credential.

    claude_auth is what the claude running the statusLine holds (procs.parse_auth):
    its token fingerprint and config dir. The statusLine's own environment wins
    where it has them - it is the same process tree, only scrubbed."""
    auth = claude_auth if isinstance(claude_auth, dict) else {}
    token = env.get("CLAUDE_CODE_OAUTH_TOKEN") or ""
    if token:
        return {"kind": "token", "id": "token:" + fingerprint(token)}
    token_fp = auth.get("token_fp")
    if isinstance(token_fp, str) and token_fp:
        return {"kind": "token", "id": "token:" + token_fp}
    config_dir = auth.get("config_dir")
    base = env.get("CLAUDE_CONFIG_DIR") or (
        config_dir if isinstance(config_dir, str) and config_dir else home)
    try:
        with open(os.path.join(os.path.expanduser(base), ".claude.json")) as fh:
            acct = json.load(fh).get("oauthAccount") or {}
    except (OSError, ValueError, AttributeError):
        acct = {}
    uuid = acct.get("accountUuid") if isinstance(acct, dict) else None
    if not isinstance(uuid, str) or not uuid:
        return {"kind": "unknown", "id": None}
    email = acct.get("emailAddress")
    return {"kind": "login", "id": "login:" + uuid,
            "email": email if isinstance(email, str) else ""}


def _epoch(stamp):
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def transcript_facts(path, tail_bytes=TAIL_BYTES):
    """(time of the last reply, time of the last /login) from a transcript tail.

    The last reply is when this session's rate_limits were measured. Either is
    None when the transcript cannot be read or holds no such record.
    """
    if not isinstance(path, str) or not path:
        return None, None
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail_bytes))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None, None
    replied = login = None
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        when = _epoch(rec.get("timestamp"))
        if when is None:
            continue
        if rec.get("type") == "assistant":
            replied = when if replied is None else max(replied, when)
        elif rec.get("type") == "user":
            content = (rec.get("message") or {}).get("content") \
                if isinstance(rec.get("message"), dict) else None
            if isinstance(content, str) and content.startswith(_LOGIN_OK):
                login = when if login is None else max(login, when)
    return replied, login


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _pid(v):
    return isinstance(v, int) and not isinstance(v, bool) and 1 < v < 10 ** 7


def clean_limits(rate_limits, kept=False):
    """Only the known windows and their two numbers. None if nothing usable.

    kept: a stored reading, whose window may also hold the times of the earlier
    reading it was kept from (HALF A READING) - never taken from a payload."""
    if not isinstance(rate_limits, dict):
        return None
    out = {}
    for name in WINDOWS:
        w = rate_limits.get(name)
        if not isinstance(w, dict) or not _number(w.get("used_percentage")):
            continue
        reset = w.get("resets_at")
        # An idle window is (0, null): a reading, not a missing one.
        out[name] = {"used_percentage": w["used_percentage"],
                     "resets_at": reset if _number(reset) else None}
        if kept and _number(w.get("received_at")):
            measured = w.get("measured_at")
            out[name].update(measured_at=measured if _number(measured) else None,
                             received_at=w["received_at"])
    return out or None


def _times(r, w):
    """(measured, received) of one window of a reading: the window's own when it
    was kept from an earlier reading, else the reading's. measured may be None."""
    src = w if _number(w.get("received_at")) else r
    measured = src.get("measured_at")
    return (measured if _number(measured) else None), src.get("received_at")


def record(payload, env, home, now, previous=None, claude_pid=None, claude_auth=None):
    """What to store for one statusLine call, or None to store nothing.

    claude_pid is the claude running the statusLine, when ccwho could confirm it
    (its parent); claude_auth is what that claude holds (see account_of), None
    when its environment could not be read. A claude counts only when it was
    read: an unread pid is neither stored nor a new process.

    Known limits: a new claude that gets its predecessor's pid counts as the same
    process - a changed credential then reads as unsure, never as the wrong
    account (a claude that cannot be read is unsure too). Two claudes serving one
    session at once each re-base it, so its reading follows whichever replied
    last - numbers and account stay together."""
    if not isinstance(payload, dict):
        return None
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not _SID.match(sid):
        return None
    limits = clean_limits(payload.get("rate_limits"))
    if limits is None:
        return None
    measured, login = transcript_facts(payload.get("transcript_path"))
    prev = previous if isinstance(previous, dict) else {}
    old_pid = prev.get("claude_pid") if _pid(prev.get("claude_pid")) else None
    if claude_auth is None or not _pid(claude_pid):
        claude_pid = None
    gap = claude_pid is None and old_pid is not None \
        and not env.get("CLAUDE_CODE_OAUTH_TOKEN")
    if gap:
        # This session's claude was read before and cannot be now: the login
        # file says nothing about which account it spends. Not a switch - the
        # first account stays - but these numbers join no account: unlike a
        # login file read mid-write, a parent that cannot be read can last.
        acct = {"kind": "unknown", "id": None}
    else:
        acct = account_of(env, home, claude_auth if claude_pid is not None else None)
    if claude_pid is None:
        # an unread claude is no evidence of a new process
        claude_pid = old_pid
    elif old_pid is not None and claude_pid != old_pid:
        # A new claude for this session (--resume): its credential is read afresh.
        prev = {}
    elif old_pid is None and acct.get("kind") == "token":
        # A reading from before #28 named a token session's account from the
        # login. Only the token was missed: a login reading keeps its account.
        prev = {}
    first = prev.get("first_account")
    first_seen = prev.get("first_seen")
    # An unknown account is never kept as the first one: .claude.json read
    # mid-write on the first call would make the session unsure for life.
    if not isinstance(first, dict) or not first.get("id") or not _number(first_seen):
        first, first_seen = acct, now
    old_login = prev.get("login_at")
    if _number(old_login):
        login = old_login if login is None else max(login, old_login)
    unsure = False
    # An unreadable login later is no switch: the session keeps its account.
    if acct.get("id") and acct["id"] != first.get("id"):
        # The login changed under an open session. Only a /login made INSIDE it,
        # after its first reading, says which account it spends now.
        if acct["kind"] == "login" and login is not None and login > first_seen:
            first, first_seen = acct, now
        else:
            unsure = True
    unsure = unsure or gap
    # HALF A READING (measured 2026-10-11: at a window's reset the statusLine
    # runs again with that window left out, and a reply at 15:08:58 had the 7d
    # alone while the 5h stood at 100%). The other window is kept from this
    # session's last reading of the same account, with that reading's times:
    # a newer reading elsewhere still wins, and its age is its own.
    if counts_for(previous) == first.get("id") and first.get("id") and not unsure \
            and _number(previous.get("received_at")):
        for name, w in clean_limits(previous["rate_limits"], kept=True).items():
            kept_measured, kept_received = _times(previous, w)
            if name not in limits and now - kept_received <= KEEP_SECONDS:
                limits[name] = dict(w, measured_at=kept_measured, received_at=kept_received)
    return {"v": VERSION, "session_id": sid, "received_at": now, "measured_at": measured,
            "rate_limits": limits, "account": acct, "first_account": first,
            "first_seen": first_seen, "login_at": login, "unsure": unsure,
            "claude_pid": claude_pid}


def counts_for(rec):
    """The account a stored reading counts for on the line, or None."""
    if not isinstance(rec, dict) or rec.get("unsure"):
        return None
    acct = rec.get("first_account")
    aid = acct.get("id") if isinstance(acct, dict) else None
    if not isinstance(aid, str) or not aid or clean_limits(rec.get("rate_limits")) is None:
        return None
    return aid


def retired(previous, rec, now):
    """(file name, record) for what a session last read on an account it no
    longer counts for, or None.

    A session's file holds one account. A session that moves on - a new claude
    with another token, a /login, a change it cannot be sure of - would take
    that account's newest reading with it, and the account would fall back to
    an older one (owner, 2026-10-11: 89%, 3 days old, where it was at 100%).
    The kept record is still the session's, but names no account it spends."""
    aid = counts_for(previous)
    sid = rec.get("session_id") if isinstance(rec, dict) else None
    if aid is None or counts_for(rec) == aid or not isinstance(sid, str) or not _SID.match(sid):
        return None
    # record()'s rule for a reading from before #28: with no claude confirmed,
    # it named a token session from the login. Those numbers were the token's.
    if not _pid(previous.get("claude_pid")) and _pid(rec.get("claude_pid")) \
            and (rec.get("account") or {}).get("kind") == "token":
        return None
    return _retired_name(sid, aid), dict(previous, retired_at=now)


def taken_back(previous, rec):
    """The file retired() kept for the account a session counts for again, or
    None. The session's own reading is newer: after a gap, an unmeasured one
    would lose to the measured reading kept at the gap (review 2026-10-11)."""
    aid = counts_for(rec)
    sid = rec.get("session_id") if isinstance(rec, dict) else None
    if aid is None or counts_for(previous) == aid or not isinstance(sid, str) \
            or not _SID.match(sid):
        return None
    return _retired_name(sid, aid)


def merge_kept(rec, kept, now):
    """rec, with what taken_back()'s file kept for its account: the windows rec
    lacks, with their own times (HALF A READING), no older than a reading is
    kept. Merged into the session's own file, the kept one can go."""
    aid = counts_for(rec)
    if aid is None or counts_for(kept) != aid or kept.get("session_id") != rec["session_id"] \
            or not _number(kept.get("received_at")):
        return rec
    limits = dict(rec["rate_limits"])
    for name, w in clean_limits(kept["rate_limits"], kept=True).items():
        measured, received = _times(kept, w)
        if name not in limits and now - received <= KEEP_SECONDS:
            limits[name] = dict(w, measured_at=measured, received_at=received)
    return dict(rec, rate_limits=limits)


def _retired_name(sid, aid):
    return f"{sid}.{re.sub(r'[^0-9A-Za-z-]', '-', aid)[:64]}.json"


# ------------------------------------------------------------ Codex (D20)
# Codex writes its rate limits into its own transcripts: each token_count event
# carries `rate_limits` (limit_id; primary/secondary: used_percent,
# window_minutes, resets_at) - exec threads too (measured 2026-10-01, Codex
# 0.154). No app-server, no credential: the newest reading per limit wins.
CODEX_TAIL = 64 * 1024            # a rollout's last token_count: within 8 KB of its end
CODEX_WINDOWS = {300: "five_hour", 10080: "seven_day"}


def _codex_readings(path, st, cache):
    """{limit_id: (measured_at, windows)}: the last reading per limit in the
    rollout's last CODEX_TAIL bytes, kept while the file is unchanged. Only a
    line that holds "token_count" is parsed - what was said never is - and of
    it only the windows' numbers are kept."""
    key, ident = f"_codex_usage:{path}", (st.st_size, st.st_mtime, st.st_ino)
    kept = cache.get(key) if cache is not None else None
    if kept and kept[0] == ident:
        return kept[1]
    # a file that grew keeps what it said: a turn can write more than the tail
    # after its last reading (review 2026-10-01); a new or shorter file is new
    grown = kept and kept[0][2] == st.st_ino and st.st_size >= kept[0][0]
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - CODEX_TAIL))
            block = fh.read(CODEX_TAIL)
    except OSError:
        return {}
    out = dict(kept[1]) if grown else {}
    for line in block.split(b"\n"):
        if b'"token_count"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue                    # the cut first line, or one half written
        # any shape at all is "no reading", never an error: an odd line must
        # not cost the usage line its Claude entries
        p = e.get("payload") if isinstance(e, dict) else None
        if not isinstance(p, dict) or e.get("type") != "event_msg" \
                or p.get("type") != "token_count":
            continue
        rl, when = p.get("rate_limits"), _epoch(e.get("timestamp"))
        limit = rl.get("limit_id") if isinstance(rl, dict) else None
        if not isinstance(limit, str) or not _SID.match(limit) or when is None:
            continue
        windows, odd = {}, False
        for w in (rl.get("primary"), rl.get("secondary")):
            if w is None:
                continue                # premium: a limit with no window
            minutes = w.get("window_minutes") if isinstance(w, dict) else None
            if not (isinstance(minutes, int) and not isinstance(minutes, bool)
                    and _number(w.get("used_percent"))):
                odd = True              # no reading - never one that hides a good one
                break
            if minutes in CODEX_WINDOWS:
                reset = w.get("resets_at")
                windows[CODEX_WINDOWS[minutes]] = {"used_percentage": w["used_percent"],
                                                   "resets_at": reset if _number(reset) else None}
        if not odd:
            # a later line is a later reading, and it goes last: the limit
            # written last is the one a thread spends now (codex_rows)
            out.pop(limit, None)
            out[limit] = (when, windows)
    if cache is not None:
        cache[key] = (ident, out)
    return out


_THREAD = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")


def _codex_paths(home, now, threads, cache, every=False):
    """The rollouts a scan reads: those in the date folders a reading is kept
    for (KEEP_SECONDS, and a day) - by the calendar, so a clock change skips no
    date - and each open thread's, wherever its folder is: a resumed thread
    writes on in the rollout of the day it began. Never the whole history: it
    grows by thousands a year, and the list scans on every collect (review
    2026-10-01). `every`: the whole history, by when each was written - a
    one-shot command's read."""
    today, paths = datetime.date.fromtimestamp(now), set()
    if every:
        return set(glob.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl")))
    for d in range(-1, KEEP_SECONDS // 86400 + 2):
        day = today - datetime.timedelta(days=d)
        paths.update(glob.glob(os.path.join(home, "sessions", f"{day:%Y/%m/%d}",
                                            "rollout-*.jsonl")))
    keep = set()
    for thread in threads or ():
        if not isinstance(thread, str) or not _THREAD.match(thread):
            continue
        key = f"_codex_path:{home}:{thread}"
        keep.add(key)
        path = cache.get(key) if cache is not None else None
        if not path or not os.path.exists(path):
            found = sorted(glob.glob(os.path.join(home, "sessions", "*", "*", "*",
                                                  f"rollout-*-{thread}.jsonl")))
            path = found[-1] if found else None
            if cache is not None:
                cache.pop(key, None)
                if path:
                    cache[key] = path
        if path:
            paths.add(path)
    if cache is not None:
        # a thread no longer open keeps its path while a reading is kept: a
        # resumed one's newest reading sits in an old folder (review
        # 2026-10-03). Gone, past the keep, or another home's: no key kept
        for key in [k for k in cache if k.startswith("_codex_path:") and k not in keep]:
            # "_codex_path:<home>:<thread>" - a thread id holds no ":"
            mine = key[len("_codex_path:"):].rpartition(":")[0] == home
            try:
                kept = mine and now - os.stat(cache[key]).st_mtime <= KEEP_SECONDS
            except (OSError, TypeError, ValueError):
                kept = False
            if kept:
                paths.add(cache[key])
            else:
                del cache[key]
    return paths


def codex_rows(home, now, cache=None, threads=(), every=False):
    """Codex usage (the owner's D20): one row per limit, from the newest reading
    in the rollouts of the last two weeks - none for a limit whose newest reading
    has no window ccwho can name. `sessions` is the rollouts that carried it.
    `threads`: the open threads' ids, whose rollouts are read wherever they are;
    a row's `threads` are those of them that spend it."""
    threads = list(threads or ())       # read twice: it may come as an iterator
    newest, carried, seen, spends = {}, {}, set(), {}
    open_threads = {t for t in threads if isinstance(t, str)}
    for path in sorted(_codex_paths(home, now, threads, cache, every)):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if now - st.st_mtime > KEEP_SECONDS:
            continue
        seen.add(f"_codex_usage:{path}")
        readings = _codex_readings(path, st, cache)
        for limit, (when, windows) in readings.items():
            carried[limit] = carried.get(limit, 0) + 1
            if limit not in newest or when > newest[limit][0]:
                newest[limit] = (when, windows)
        # an open thread spends the limit its last reading names: the list
        # brightens that entry while the thread's row is highlighted. Not a
        # limit with no window - it has no entry - and Codex writes one after
        # its own, in the same second (measured: rollouts of 2026-09-03).
        # "rollout-<when>-<thread>.jsonl" - a thread id is 36 characters
        thread = os.path.basename(path)[:-len(".jsonl")][-36:]
        named = [limit for limit, (_, windows) in readings.items() if windows]
        if named and thread in open_threads:
            spends[thread] = named[-1]      # the readings are in the file's order
    if cache is not None:               # a rollout gone or too old is no key kept
        for key in [k for k in cache if k.startswith("_codex_usage:") and k not in seen]:
            del cache[key]
    rows = []
    for limit, (when, windows) in sorted(newest.items()):
        if not windows:
            continue
        age = now - when
        row = {"id": f"codex:{limit}", "kind": "codex", "brand": "oai", "email": "",
               "label": limit, "sessions": carried[limit], "age": age,
               "threads": sorted(t for t, spent in spends.items() if spent == limit),
               "five_hour": None, "seven_day": None}
        for name, w in windows.items():
            reset = w["resets_at"]
            row[name] = ({"state": "expired", "resets_at": reset, "age": age}
                         if _number(reset) and reset <= now else
                         {"state": "ok", "pct": w["used_percentage"], "resets_at": reset,
                          "age": age})
        rows.append(row)
    return rows


def load_readings(directory, now, bad=None):
    """Every usable reading on disk. Corrupt, foreign and stale files are skipped.
    `bad`: a set that gets the session id of each session's own reading (not a
    retired one) that could not be used - its account is "unreadable", not
    "no reading yet" (outside voice 2)."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    out = []
    for name in names:
        if not _READING.match(name):
            continue
        own = name.count(".") == 1          # <sid>.json; <sid>.<account>.json is retired
        try:
            with open(os.path.join(directory, name)) as fh:
                rec = json.load(fh)
        except (OSError, ValueError, RecursionError):
            rec = None
        if not isinstance(rec, dict) or not _number(rec.get("received_at")):
            if own and bad is not None:
                bad.add(name[:-len(".json")])
            continue
        if now - rec["received_at"] > KEEP_SECONDS:
            continue
        # Only ccwho writes these, but a file on disk is not a promise: a bad
        # window is dropped here, so nothing downstream - the list - can trip on it.
        limits = clean_limits(rec.get("rate_limits"), kept=True)
        if limits is None or not isinstance(rec.get("first_account"), dict):
            if own and bad is not None:
                bad.add(name[:-len(".json")])
            continue
        out.append(dict(rec, rate_limits=limits))
    return out


def prune(directory, now):
    """Names in the usage dir untouched for longer than a reading is kept."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    out = []
    for name in names:
        try:
            if now - os.stat(os.path.join(directory, name)).st_mtime > KEEP_SECONDS:
                out.append(name)
        except OSError:
            pass
    return out


def _window(readings, name, now):
    """The current value of one window across one account's readings."""
    # (window, measured, received): a window kept from an earlier reading
    # (HALF A READING) has that reading's times
    seen = [(r["rate_limits"][name], *_times(r, r["rate_limits"][name])) for r in readings
            if isinstance(r.get("rate_limits"), dict)
            and isinstance(r["rate_limits"].get(name), dict)]
    if not seen:
        return None
    resets = [w["resets_at"] for w, _, _ in seen if _number(w.get("resets_at"))]
    if resets:
        # A later reset is a later window, whatever its number.
        newest = max(resets)
        # An idle window (0, null) measured after that reset IS the new window.
        idle = [(w, m) for w, m, _ in seen if w.get("resets_at") is None
                and m is not None and m > newest]
        if idle:
            w, m = max(idle, key=lambda wm: wm[1])
            return {"state": "ok", "pct": w["used_percentage"], "resets_at": None,
                    "age": now - m}
        seen = [s for s in seen if _number(s[0].get("resets_at"))
                and newest - s[0]["resets_at"] <= SAME_WINDOW]
    timed = [s for s in seen if s[1] is not None]
    if timed:
        w, measured, received = max(timed, key=lambda s: s[1])
    else:
        w, measured, received = max(seen, key=lambda s: s[0]["used_percentage"])
    # each window keeps its own age: a fresh 5h must not vouch for an old 7d
    age = now - (measured if measured is not None else received)
    reset = w.get("resets_at")
    if _number(reset) and reset <= now:
        return {"state": "expired", "resets_at": reset, "age": age}
    return {"state": "ok", "pct": w["used_percentage"], "resets_at": reset, "age": age}


def accounts(readings, now, labels=None):
    """One row per account id: its windows, its sessions, and the reading's age."""
    labels = labels or {}
    # a session back on an account it left holds that account's reading in its
    # own file: what a run killed before removing the kept file left is older
    current = {(r.get("session_id"), counts_for(r)) for r in readings
               if not r.get("retired_at")}
    groups = {}
    for r in readings:
        acct = r.get("first_account")
        if r.get("unsure") or not isinstance(acct, dict) or not acct.get("id"):
            continue
        if r.get("retired_at") and (r.get("session_id"), acct["id"]) in current:
            continue
        groups.setdefault(acct["id"], (acct, []))[1].append(r)
    rows = []
    for aid, (acct, rs) in groups.items():
        when = max((r.get("measured_at") if _number(r.get("measured_at"))
                    else r["received_at"]) for r in rs)
        default = acct.get("email") or (
            "token " + aid.split(":", 1)[1][:8] if acct.get("kind") == "token" else aid)
        rows.append({"id": aid, "kind": acct.get("kind"), "email": acct.get("email", ""),
                     "brand": "ant",       # Claude; Codex ("oai") arrives with #13
                     "label": labels.get(aid) or default,
                     "sessions": len({r.get("session_id") for r in rs}),
                     "age": now - when,
                     "five_hour": _window(rs, "five_hour", now),
                     "seven_day": _window(rs, "seven_day", now)})
    rows.sort(key=lambda row: row["age"])
    return rows


def resolve_id(query, ids):
    """An account id from an exact id, a unique prefix, or a unique id body."""
    hits = matching_ids(query, ids)
    return hits[0] if len(hits) == 1 else None


def matching_ids(query, ids):
    """Every account id `query` names: an exact id (that one alone), a prefix,
    an id's body, or a row's tag (`ant:c0b0`)."""
    if not query:
        return []
    if query in ids:
        return [query]
    # a row's tag, copied ("ant:c0b0"): the brand is no part of an id
    brand, colon, rest = query.partition(":")
    if colon and brand in BRANDS:
        if not rest:
            return []
        if brand == "oai":              # a Codex limit by the line's own name, whole
            return [f"codex:{rest}"] if f"codex:{rest}" in ids else []
        ids = [i for i in ids if not i.startswith("codex:")]
        query = rest
    return [i for i in ids if i.startswith(query) or i.split(":", 1)[-1].startswith(query)]


def _age(secs):
    secs = max(0, int(secs))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{secs}s"


def _clock(epoch, now):
    t = time.localtime(epoch)
    # a day either way: a reset three days gone is no "15:50" (kept two weeks)
    if abs(epoch - now) < 86400:
        return time.strftime("%H:%M", t)
    # "Thu06:00", as on the usage line
    return time.strftime("%a%H:%M", t)


def format_window(name, w, now):
    tag = SHORT[name]
    if not w:
        return f"{tag} —"
    if w["state"] == "expired":
        return f"{tag} expired (reset {_clock(w['resets_at'], now)})"
    pct = w["pct"]
    text = f"{tag} {pct:.0f}%" if _number(pct) else f"{tag} ?"
    if _number(w.get("resets_at")):
        text += f" ↻{_clock(w['resets_at'], now)}"
    return text


def format_row(row, now):
    parts = [row["label"]] + [format_window(n, row.get(n), now) for n in WINDOWS]
    sessions = row.get("sessions", 0)
    parts.append(f"{sessions} session{'s' if sessions != 1 else ''}")
    parts.append(f"{_age(row['age'])} ago")
    return "  ".join(parts)


# ------------------------------------------------------------ what the list shows
# One line per account read in the last two weeks (owner, 2026-10-03; all of
# them, no cap: 2026-09-25), in a fixed order, built as (text, style) spans.
# Cutting happens on the text; colour is added last (to_ansi, or Textual in the
# list), so a cut can never split an escape code and leak colour into the
# session rows below.

WINDOW_SECONDS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
STYLES = ("dim", "plain", "green", "red", "yellow", "byellow")
ANSI_CODES = {"dim": "\033[2m", "plain": "", "green": "\033[1;32m", "red": "\033[1;31m",
              "yellow": "\033[33m", "byellow": "\033[1;33m"}
ANSI_RE = ccwho_text.ANSI
STALE_AFTER = 15 * 60             # a window older than this says how old
LEAD, INDENT, SEP = "usage  ", "       ", "  │  "
EMPTY = {"not_set_up": "not set up - ccwho setup adds it",
         "waiting": "waiting - sessions report after their next reply",
         "unknown": "unknown"}


def elapsed_pct(name, resets_at, now):
    """How much of the window is gone, 0-100; None without a reset time."""
    span = WINDOW_SECONDS.get(name)
    if not span or not _number(resets_at):
        return None
    return max(0, min(100, round(100 * (1 - (resets_at - now) / span))))


def pace_arrow(used, elapsed):
    """Faster than time passes: red up. At or below it: green down."""
    if elapsed is None or not _number(used):
        return None
    # the numbers as shown: 60.4 prints as 60%, and 60%/60% is on pace
    return ("↑", "red") if int(f"{used:.0f}") > elapsed else ("↓", "green")


def used_style(pct, base):
    return "byellow" if pct >= 95 else "yellow" if pct >= 80 else base


def _base_name(row):
    if row.get("kind") == "codex":
        return row["id"].split(":", 1)[1]           # its limit: "codex" (D24)
    if row.get("kind") == "token":
        return row["id"].split(":", 1)[1][:4]
    email = row.get("email") or ""
    return email.split("@", 1)[0] if email else row["id"]


def _longer(row, step):
    """The same account named longer, step by step, until names differ."""
    if row.get("kind") == "token":
        return row["id"].split(":", 1)[1][:4 + 2 * step]
    email = row.get("email") or ""
    if "@" not in email:
        return row["id"]
    local, domain = email.split("@", 1)
    return f"{local}@{domain.split('.', 1)[0]}" if step == 1 else email


def short_names(rows, labels):
    """id -> the shortest name that still names one account."""
    names = {r["id"]: _base_name(r) for r in rows}
    for step in range(1, 9):
        seen = {}
        for aid, n in names.items():
            seen.setdefault(n, []).append(aid)
        clash = [aid for group in seen.values() if len(group) > 1 for aid in group]
        if not clash:
            break
        by_id = {r["id"]: r for r in rows}
        for aid in clash:
            names[aid] = _longer(by_id[aid], step)
    for aid, n in list(names.items()):
        if len([a for a in names if names[a] == n]) > 1:
            names[aid] = aid          # past every step: the id itself is unique
    out = {}
    label_count = {}
    for aid in names:
        lab = labels.get(aid)
        if lab:
            label_count[lab] = label_count.get(lab, 0) + 1
    for aid, n in names.items():
        lab = labels.get(aid)
        out[aid] = (f"{lab} {n}" if label_count[lab] > 1 else lab) if lab else n
    # a label can equal another account's own name: the labelled one gives way
    for _ in range(2):
        seen = {}
        for aid, n in out.items():
            seen.setdefault(n, []).append(aid)
        clash = [aid for group in seen.values() if len(group) > 1 for aid in group]
        if not clash:
            break
        for aid in clash:
            if labels.get(aid) and out[aid] == labels[aid]:
                out[aid] = f"{labels[aid]} {names[aid]}"
            elif _ == 1:
                out[aid] = aid
    return out


NAME_CELLS = 16                   # a name at most: every row's tag pays for it (owner, 2026-10-12)


# the two format characters that are text: an emoji made of two, a Persian or
# an Indic word, need the joiner between their parts
_JOINERS = "\u200c\u200d"


def _name_key(text):
    """What two names are compared by: capitals, the Unicode form of a letter
    and the spaces between words make no other name. Nothing is dropped. A
    key that dropped "what does not show" was tried, and twice made one name
    of two that differ to the eye (reviews 3 and 4 of slice 1): a mark on a
    Thai letter, the tag characters of a flag. A mark, a joiner and a
    selector change what is drawn."""
    return " ".join(unicodedata.normalize("NFC", text).split()).casefold()


def _shows(text):
    """Whether anything of a name shows: a letter, a number, a sign or a
    symbol. A mark with no letter under it, or a joiner alone, is nothing to
    read."""
    return any(unicodedata.category(c)[0] in "LNPS" for c in text)


def name_change(label, aid, rows, labels):
    """What naming account `aid` `label` does to the stored names - the one
    rule for the list's name box and `ccwho usage name`:

    ("set", names) or ("removed", names): the stored names to write;
    ("same", None): nothing to write; ("refused", why): the words to show.

    `rows` are the accounts on the line now, `labels` the stored names. Pure:
    the caller reads and writes. A name another account on the line has - its
    stored name, the name it shows, or its own before a clash made that longer
    - is refused (owner, 2026-10-12: you get the name you typed, and no other
    account's tag changes); a name kept for an account that left the line does
    not block. `aid` need not be on the line: an account can leave it while
    its box is open. A stored name that breaks a rule stays until it is
    changed: the rules are for what is typed now. A stored value that is no
    text (a file edited by hand) is no name, and is left as it is.

    Two names a person cannot tell apart are one name (_name_key): a name is
    stored with one Unicode form for a letter (NFC) and one space between
    words. A control character, a lone surrogate (a byte of the command line
    that is no text) and a format character other than a joiner are refused:
    they break a line of a terminal, or hide in a name."""
    label = label.strip() if isinstance(label, str) else ""
    known = {k: v for k, v in labels.items() if isinstance(v, str)}
    stored = known.get(aid, "")
    if label == stored:
        return "same", None
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs") and c not in _JOINERS for c in label):
        return "refused", "a name cannot hold control characters"
    label = " ".join(unicodedata.normalize("NFC", label).split())
    if label == stored:
        return "same", None
    plain = short_names(rows, {})
    mine = next((r for r in rows if r.get("id") == aid), None)
    if not label or (mine and label in (_base_name(mine), plain.get(aid))):
        # its own name is what it shows with no name stored
        if not stored:
            return "same", None
        return "removed", {k: v for k, v in labels.items() if k != aid}
    if not _shows(label):
        return "refused", "a name must hold a character that shows"
    if ":" in label:
        # "work:home" reads as the brand "work" where a narrow line drops
        # the brand ("ant:work" -> "work")
        return "refused", 'a name cannot hold ":" - it would read as a brand (ant:, oai:)'
    if ccwho_text.cells(label) > NAME_CELLS:
        return "refused", f"a name is {NAME_CELLS} characters at most"
    shown, want = short_names(rows, known), _name_key(label)
    for r in rows:
        other = r.get("id")
        if other == aid:
            continue
        theirs = (known.get(other), plain.get(other), _base_name(r), shown.get(other))
        hit = next((t for t in theirs if isinstance(t, str) and _name_key(t) == want), None)
        if hit:
            return "refused", (f"{r.get('brand', 'ant')}:{plain.get(other, other)} is called"
                               f" {hit} already - choose another name")
    return "set", dict(labels, **{aid: label})


def ordered(rows, names):
    """A fixed order, so an entry does not move when another account replies."""
    kind = {"login": 0, "token": 1}
    return sorted(rows, key=lambda r: (r.get("brand", ""), kind.get(r.get("kind"), 2),
                                       names.get(r["id"], r["id"])))


def session_accounts(readings):
    """session id -> the account it spends; unsure and unknown sessions: none."""
    out = {}
    for r in readings:
        acct = r.get("first_account") or {}
        if r.get("retired_at"):
            continue            # an account the session spent before (retired)
        if not r.get("unsure") and acct.get("id") and isinstance(r.get("session_id"), str):
            out[r["session_id"]] = acct["id"]
    return out


def stale_sessions(readings, pids):
    """The sessions whose reading is from an earlier claude than the one that
    runs them now (`pids`: session id -> the pid of its claude, from the scan).
    A session resumed on another account is a new claude: until it replies, the
    account its reading names is the earlier process's (outside voice 1). A pid
    unknown on either side is no evidence."""
    out = set()
    for r in readings:
        sid = r.get("session_id")
        if r.get("retired_at") or not isinstance(sid, str):
            continue
        now_pid, read_pid = (pids or {}).get(sid), r.get("claude_pid")
        if _pid(now_pid) and _pid(read_pid) and now_pid != read_pid:
            out.add(sid)
    return out


def snapshot(readings, now, live_ids, facts, labels=None, codex=None, pids=None, bad=None):
    """What the list needs about usage, built once per collect: every account
    with a reading kept (KEEP_SECONDS), a live session spending it or not
    (owner, 2026-10-03: a person switches accounts - it was the live ones only,
    E-D6). `codex`: the Codex rows, kept as long. `sessions`: the live ones,
    and the open Codex threads - each spends the limit whose row names it.
    `pids`: session id -> its claude's pid now; a session whose reading is
    from an earlier claude spends no account here, and is in `stale`. Why
    another live session spends none is kept too: `unsure` (the login changed
    under it, or its claude could not be read) and `unreadable` (`bad`: its
    file, from load_readings) - account_error reads them."""
    labels = labels or {}
    rows = accounts(readings, now, labels)
    spent = session_accounts(readings)
    live_ids = set(live_ids or ())
    stale = stale_sessions(readings, pids)
    sessions = {sid: aid for sid, aid in spent.items() if sid in live_ids - stale}
    sessions.update((t, r["id"]) for r in codex or [] for t in r.get("threads") or ())
    shown = rows + list(codex or [])
    if set(sessions.values()) & {r["id"] for r in rows}:
        state = "ok"
    else:
        # facts may be a callable: settings are read only when no live session
        # spends an account shown. Opted out everywhere is no line, kept
        # readings or not (D3; review 2026-10-03)
        facts = facts() if callable(facts) else facts
        roots = (facts or {}).get("usage_roots") or []
        ours = any(r.get("state") == "ours" for r in roots)
        if not ours and roots and all(r.get("opted_out") for r in roots):
            state = "off"
        elif shown:
            state = "ok"
        elif ours:
            state = "waiting"
        else:
            state = "not_set_up"
    if state == "off":
        shown = []          # nothing to tag, log or name while usage is off
    names = short_names(shown, labels)
    # `labels`: the stored names of the accounts shown - the list says that an
    # account can be named while a token account has none (usage_marked)
    return {"state": state, "accounts": ordered(shown, names), "names": names,
            "sessions": sessions, "stale": sorted(stale), "now": now,
            "unsure": sorted({r["session_id"] for r in readings
                              if r.get("unsure") and not r.get("retired_at")
                              and isinstance(r.get("session_id"), str)} & live_ids),
            "unreadable": sorted(set(bad or ()) & live_ids),
            "labels": {r["id"]: labels[r["id"]] for r in shown
                       if isinstance(labels.get(r["id"]), str) and labels[r["id"]]}}


def with_labels(snap, labels):
    """The snapshot as it is with these stored names: its names and its order
    again. The list shows a name it saved before the next scan, and keeps it
    over a scan that read the names before the save. A new snapshot: the one
    given may still be a scan's. A snapshot with no account is given back."""
    if not isinstance(snap, dict) or snap.get("state") != "ok":
        return snap
    rows = list(snap.get("accounts") or [])
    known = {r["id"]: labels[r["id"]] for r in rows
             if isinstance(labels.get(r["id"]), str) and labels[r["id"]]}
    names = short_names(rows, known)
    return dict(snap, names=names, accounts=ordered(rows, names), labels=known)


def _spenders(titles, width):
    """"now: A · B +2" in `width` cells: the sessions that spend an account,
    as many titles as fit whole, the rest counted. The first is cut when even
    it does not fit: the count stays."""
    lead, shown, rest = "now: ", [], list(titles)
    while rest:
        more = len(rest) - 1
        text = lead + " · ".join(shown + rest[:1]) + (f" +{more}" if more else "")
        if ccwho_text.cells(text) > width:
            break
        shown.append(rest.pop(0))
    if shown:
        return lead + " · ".join(shown) + (f" +{len(rest)}" if rest else "")
    tail = f" +{len(rest) - 1}" if len(rest) > 1 else ""
    room = width - ccwho_text.cells(lead) - ccwho_text.cells(tail)
    return lead + ccwho_text.cut(rest[0], max(1, room)) + tail


def account_entries(snap, handles, width):
    """The accounts list of the live list: one entry for each account on the
    line, in the line's order. `shown`: its name as the line says it; `who`:
    its kind and its whole hash, email or limit - what tells two apart; `now`:
    the sessions that spend it now, by the titles the list shows (`handles`:
    session id -> title, in the list's order), or that none does and how old
    its reading is; `stored`: its stored name, "" for none; `own`: the name it
    shows with no stored name."""
    if not isinstance(snap, dict) or snap.get("state") != "ok":
        return []
    rows = snap.get("accounts") or []
    names, labels = snap.get("names") or {}, snap.get("labels") or {}
    sessions, plain, out = snap.get("sessions") or {}, short_names(rows, {}), []
    for r in rows:
        aid, kind = r["id"], r.get("kind")
        body = aid.split(":", 1)[-1]
        who = (f"token {body}" if kind == "token" else
               f"login {r.get('email') or body}" if kind == "login" else
               f"Codex limit {body}" if kind == "codex" else aid)
        titles = [h for sid, h in handles.items() if sessions.get(sid) == aid]
        if titles:
            now = _spenders(titles, width)
        else:
            none = "no open thread" if kind == "codex" else "no open session"
            now = f"{none} · last read {_age(r.get('age') or 0)} ago"
        out.append({"id": aid, "shown": f"{r.get('brand', 'ant')}:{names.get(aid, aid)}",
                    "who": who, "now": now, "stored": labels.get(aid, ""),
                    "own": plain.get(aid, aid)})
    return out


def _reset_label(epoch, now, with_time=True):
    t = time.localtime(epoch)
    if abs(epoch - now) < 86400:
        return time.strftime("%H:%M", t)
    # its day alone is not enough to plan by (owner, 2026-10-11); "Thu06:00",
    # no space (owner, 2026-10-12); short of room, the line has it say its day alone
    return time.strftime("%a%H:%M" if with_time else "%a", t)


# reset_time: every reset says its time; USED_UP: a window shown as 100% only
# (at 100% the reset is what you wait for); False: none
USED_UP = "used up"


def _window_spans(name, w, now, base, resets=True, age=True, reset_time=True):
    tag = SHORT[name]
    if w["state"] == "expired":
        out = [(f"{tag} expired", base)]
        if resets:
            out.append((f" ↻{_reset_label(w['resets_at'], now, reset_time is True)}", base))
        return out
    pct = w["pct"]
    out = [(f"{tag} ", base), (f"{pct:.0f}%", used_style(pct, base))]
    el = elapsed_pct(name, w.get("resets_at"), now)
    arrow = pace_arrow(pct, el)
    if arrow:
        out += [arrow, (f"/{el}%", base)]
    if resets and _number(w.get("resets_at")):
        # the number as shown: 99.6 prints as 100%
        with_time = reset_time is True or (reset_time == USED_UP and _number(pct)
                                           and int(f"{pct:.0f}") >= 100)
        out.append((f" ↻{_reset_label(w['resets_at'], now, with_time)}", base))
    if age and _number(w.get("age")) and w["age"] > STALE_AFTER:
        out.append((f" ({_age(w['age'])} ago)", base))
    return out


def entry_spans(row, name, now, selected=False, brand=True, resets=True, age=True,
                reset_time=True):
    base = "plain" if selected else "dim"
    # "ant:taylor" - the same words a row's tag says, so the eye joins them
    # (owner, 2026-10-01: a tag "taylor" was not read as an account)
    out = [((f"{row.get('brand', 'ant')}:" if brand else "") + name, base)]
    shown = [(wname, row[wname]) for wname in WINDOWS if row.get(wname)]
    for i, (wname, w) in enumerate(shown):
        out.append((" · " if i else " ", base))
        out += _window_spans(wname, w, now, base, resets=resets, age=age,
                             reset_time=reset_time)
    # an expired window says no age: when every one has, the entry says its
    # newest reading's - what tells an account last used days ago from today's
    ages = [w["age"] for _, w in shown if _number(w.get("age"))]
    if age and ages and all(w["state"] == "expired" for _, w in shown) \
            and min(ages) > STALE_AFTER:
        out.append((f" ({_age(min(ages))} ago)", base))
    return out


def span_cells(spans):
    return sum(ccwho_text.cells(span[0]) for span in spans)


def cut_spans(spans, width):
    """At most `width` cells, `…` marking a cut; styles never split. A span is
    (text, style), or (text, style, mark): what follows the text is kept."""
    if span_cells(spans) <= width:
        return list(spans)
    out, room = [], max(0, width - 1)
    for span in spans:
        if room <= 0:
            break
        t = span[0]
        piece = t if ccwho_text.cells(t) <= room else ccwho_text.cut(t, room + 1)[:-1]
        if piece:
            out.append((piece,) + tuple(span[1:]))
            room -= ccwho_text.cells(piece)
        if piece != t:
            break
    return out + [("…", "dim") + (None,) * (len(spans[0]) - 2)] if width > 0 else []


# after the entry of the first token account with no stored name: the form of
# the bottom line's " · p to see". The key opens the accounts list, and so does
# a click on the words (their mark)
HINT = [(" · ", "dim", None), ("a to name", "dim", "hint")]


def usage_marked(snap, width, selected=None, hint=False):
    """The usage line(s) under the header, as lists of (text, style, mark);
    [] for none. The mark of each piece of an account's entry is the account's
    id: the live list reads it from the mouse, so a click or a hover never
    works out a place on the line a second time (eng review 2026-10-12, R1).
    `hint`: the live list's - while a token account has no stored name, HINT
    after the first such account's entry; left out first when room is short."""
    if not isinstance(snap, dict):
        return [[(LEAD + EMPTY["unknown"], "dim", None)]]
    state = snap.get("state")
    if state == "off":
        return []
    if state != "ok":
        return [cut_spans([(LEAD + EMPTY.get(state, EMPTY["unknown"]), "dim", None)], width)]
    now, names = snap.get("now", time.time()), snap.get("names", {})
    rows = snap.get("accounts", [])
    # a snapshot that does not say which names are stored gives no hint
    labels = snap.get("labels") if hint else None
    unnamed = next((r["id"] for r in rows if r.get("kind") == "token"
                    and not labels.get(r["id"])), None) if isinstance(labels, dict) else None

    def entry(r, **opts):
        return [(t, st, r["id"]) for t, st in entry_spans(
            r, names.get(r["id"], r["id"]), now, selected=r["id"] == selected, **opts)]
    # a reset days away says its time; short of room, its day alone - a used-up
    # window's last - before the line stacks, and before an entry drops its resets
    for opts in (dict(), dict(reset_time=USED_UP), dict(reset_time=False)):
        for hinted in ((unnamed, None) if unnamed else (None,)):
            one = [(LEAD, "dim", None)]
            for i, r in enumerate(rows):
                one += ([(SEP, "dim", None)] if i else []) + entry(r, **opts)
                one += HINT if r["id"] == hinted else []
            if span_cells(one) <= width:
                return [one]
    lines = []
    for i, r in enumerate(rows):
        lead = [(LEAD if i == 0 else INDENT, "dim", None)]
        tries = [dict(), dict(reset_time=USED_UP), dict(reset_time=False), dict(resets=False),
                 dict(resets=False, age=False), dict(resets=False, age=False, brand=False)]
        for opts in tries:
            line = lead + entry(r, **opts)
            if span_cells(line) <= width:
                break
        if r["id"] == unnamed and span_cells(lead + entry(r) + HINT) <= width:
            line = lead + entry(r) + HINT
        lines.append(cut_spans(line, width))
    return lines


def usage_lines(snap, width, selected=None):
    """The usage line(s) as lists of (text, style): what `ccwho ls` and a
    status bar draw - usage_marked's lines, with no mark and no hint."""
    return [[(t, st) for t, st, _ in line] for line in usage_marked(snap, width, selected)]


def plain(lines):
    return ["".join(t for t, _ in line) for line in lines]


def to_ansi(spans):
    out = []
    for t, st in spans:
        code = ANSI_CODES.get(st, "")
        out.append(f"{code}{t}\033[0m" if code else t)
    return "".join(out)


def row_tag(snap, session_id):
    """The account a row spends, shortly; "" while only one account is seen."""
    if not isinstance(snap, dict) or snap.get("state") != "ok":
        return ""
    rows = snap.get("accounts", [])
    aid = snap.get("sessions", {}).get(session_id)
    by_id = {r["id"]: r for r in rows}
    # a tag names one of its brand's accounts (the owner's D25): one Claude
    # account and Codex on the line tag no row - "(codex)" tells those apart.
    # A session with no reading is a Claude session: only those are tagged
    brand = by_id[aid].get("brand", "ant") if aid in by_id else "ant"
    if sum(1 for r in rows if r.get("brand", "ant") == brand) < 2:
        return ""
    if aid not in by_id:
        return "?"
    name = snap.get("names", {}).get(aid, aid)
    # the usage line's own words for the account, brand and all
    return account_tag(by_id[aid].get("brand", "ant"), name)


PROVIDERS = {"ant": "anthropic", "oai": "openai"}


def account_tag(brand, name):
    """An account as text says it everywhere - the table's tag, the usage line,
    `ccwho show`: "ant:work". `brand` may be a provider ("anthropic") too."""
    brand = {v: k for k, v in PROVIDERS.items()}.get(brand, brand) or "ant"
    return f"{brand}:{name}"


def row_account(snap, session_id):
    """The account a row spends, for a script: {account, accountId, provider}.
    The usage line's name for it (one account is named too: a script cannot
    see that the line has only one), its id, and who sells it. No reading, or
    usage off or unknown: no account - and a Claude session, as for the tag."""
    out = {"account": None, "accountId": None, "provider": "anthropic"}
    if not isinstance(snap, dict) or snap.get("state") != "ok":
        return out
    aid = (snap.get("sessions") or {}).get(session_id)
    row = next((r for r in snap.get("accounts") or [] if r.get("id") == aid), None)
    if row is None:
        return out
    return {"account": (snap.get("names") or {}).get(aid, aid), "accountId": aid,
            "provider": PROVIDERS.get(row.get("brand", "ant"), row.get("brand"))}


# Why a session's account is null, and the next step: `errors.account` in each
# --json record (D13). The README lists each code.
ACCOUNT_ERRORS = {
    "no-reading-yet": "the session has not replied since it started: it replies once, then ask again",
    "stale-process": "the reading is from an earlier claude of this session (a --resume,"
                     " maybe on another account): it replies once, then ask again",
    "unsure": "the login changed under the session, or its claude could not be read:"
              " ask the person which account it spends",
    "unreadable": "its usage reading could not be read: report it, then rerun",
    "usage-off": "ccwho reads no usage on this machine: ask the person (ccwho setup --usage)",
    "codex-unknown": "Codex's usage names a limit, not an account: ask the person which"
                     " ChatGPT login this thread spends",
}


def account_error(snap, session_id):
    """{"code", "fix"}: why this live session has no account, or None when it has one."""
    def why(code):
        return {"code": code, "fix": ACCOUNT_ERRORS[code]}
    state = snap.get("state") if isinstance(snap, dict) else None
    if state in ("off", "not_set_up"):
        return why("usage-off")
    if state not in ("ok", "waiting"):
        return why("unreadable")             # the snapshot itself could not be made
    if row_account(snap, session_id)["accountId"] is not None:
        return None                         # as row_account says: they never disagree
    # before "waiting": a session whose only reading is unsure or broken shows
    # no account, so the state is "waiting" - and a reply would not help
    for key, code in (("stale", "stale-process"), ("unsure", "unsure"),
                      ("unreadable", "unreadable")):
        if session_id in (snap.get(key) or ()):
            return why(code)
    return why("no-reading-yet")


def status_text(rec, now, labels=None, names=None):
    """What `ccwho statusline` prints in the session's own status bar."""
    if not isinstance(rec, dict):
        return ""
    limits = clean_limits(rec.get("rate_limits"), kept=True)
    if not limits:
        return ""
    acct = rec.get("first_account") if isinstance(rec.get("first_account"), dict) else {}
    row = {"id": acct.get("id") or "?", "kind": acct.get("kind"), "email": acct.get("email", ""),
           "brand": "ant"}
    for name, w in limits.items():
        measured, received = _times(rec, w)
        when = measured if measured is not None else received if _number(received) else now
        reset = w.get("resets_at")
        row[name] = ({"state": "expired", "resets_at": reset, "age": now - when}
                     if _number(reset) and reset <= now else
                     {"state": "ok", "pct": w["used_percentage"], "resets_at": reset,
                      "age": now - when})
    if rec.get("unsure") or not acct.get("id"):
        name = "?"
    elif names and isinstance(names.get(row["id"]), str):
        name = names[row["id"]]       # the name the list used, clashes resolved
    else:
        name = short_names([row], labels or {})[row["id"]]
    # Claude is what a status bar is assumed to show: a brand is named there
    # only when it is not Anthropic (owner, design review of the built list)
    return to_ansi(entry_spans(row, name, now, selected=True, brand=row["brand"] != "ant"))


def shown_records(snap):
    """What the usage line said, per account and window - for the log that
    decides when an old window should lose its arrow (owner, 2026-09-25)."""
    if not isinstance(snap, dict) or snap.get("state") != "ok":
        return []
    now, out = snap.get("now", time.time()), []
    for r in snap.get("accounts", []):
        for name in WINDOWS:
            w = r.get(name)
            if not w:
                continue
            el = elapsed_pct(name, w.get("resets_at"), now) if w["state"] == "ok" else None
            arrow = pace_arrow(w.get("pct"), el) if w["state"] == "ok" else None
            out.append({"account": snap.get("names", {}).get(r["id"], r["id"]),
                        "window": SHORT[name], "state": w["state"], "used": w.get("pct"),
                        "elapsed": el, "age": round(w.get("age") or 0),
                        "arrow": arrow[0] if arrow else ""})
    return out


SHOWN_LINE_BYTES = 100            # a shown-log line is about this long


def append_shown(path, records, last, now=None, keep=5000):
    """Append what changed; keep the file bounded. Returns the new key. A write
    that fails is dropped: this log must never cost the list anything.

    The last key is kept beside the log, so the list and `ccwho ls`
    (separate processes) do not each write the same lines. Appending never
    reads the log; only a log past its size bound is read, once, to trim it."""
    key = json.dumps([{k: v for k, v in r.items() if k != "age"} for r in records],
                     sort_keys=True)
    if not records:
        return key
    # the file, not this process's memory: a list runs for hours, and a
    # change another list or `ccwho ls` logged is not news to it
    try:
        with open(path + ".key", encoding="utf-8") as fh:
            last = fh.read()
    except OSError:
        pass
    if key == last:
        return key
    now = time.time() if now is None else now
    try:
        with open(path, "a", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(dict(r, t=round(now))) + "\n")
        tmp = f"{path}.key.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(key)
        os.replace(tmp, path + ".key")         # a reader never sees half a key
        if os.path.getsize(path) > 2 * keep * SHOWN_LINE_BYTES:
            with open(path, encoding="utf-8") as fh:
                lines = fh.readlines()[-keep:]
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(lines)
            os.replace(tmp, path)
    except OSError:
        pass
    return key
