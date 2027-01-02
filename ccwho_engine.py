"""ccwho engine - all the logic. HOT-RELOADED by the live list before each scan.

Keep this module free of long-lived objects: the list calls reload_all() before
each scan so edits land in a running list without restarting it. Only pure
functions and plain dicts cross the boundary; state lives in the caller and is
passed back in, the way watch_loop carries @options between ticks.

Reads only what Claude Code already writes to disk. No daemon, no hooks, no tmux.

  claude agents --json      -> name, cwd, status, waitingFor, pid, sessionId
  ~/.claude/projects/**/    -> <sessionId>.jsonl transcript, for the real topic
  ps                        -> processes reparented to PID 1, matched by sessionId
"""
from __future__ import annotations

import calendar
import glob
import hashlib
import json
import os
import pwd
import datetime
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

import ccwho_brief as brief
import ccwho_directory
import ccwho_index
import ccwho_text
from ccwho_text import ANSI as _ANSI, cells as _cells, cut as _cut  # noqa: E402,F401
from ccwho_text import plain_text  # noqa: E402,F401
import ccwho_usage  # noqa: F401 - in RELOAD_FIRST; the list reads usage through the engine
import ccwho_procs as procs
import ccwho_starts as starts
import ccwho_terms as terms

# The rule modules the engine imports, in the order they are re-read. One list,
# so a rule module cannot be left out of the reload: a module not named here
# is a fix that does not land in a running list.
# Dependencies first: ccwho_text before ccwho_usage (which imports it), procs
# before brief (which imports procs).
# ccwho_terms after ccwho_procs: it reads procs.ps_rows.
RELOAD_FIRST = ("ccwho_starts", "ccwho_text", "ccwho_procs", "ccwho_directory", "ccwho_terms", "ccwho_brief",
                "ccwho_index", "ccwho_usage")


def _code_key():
    """The engine's code and its rule modules', as one value. What a scan keeps
    from one look to the next (told_of) is kept for this code only: the list
    reloads the engine every scan, and a fixed rule must not wait for each
    session to write before it shows. ~1 ms."""
    here = os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha1()
    for name in ("ccwho_engine", *RELOAD_FIRST):
        try:
            with open(os.path.join(here, name + ".py"), "rb") as fh:
                digest.update(fh.read())
        except OSError:
            digest.update(name.encode())
    return digest.hexdigest()


_CODE_KEY = _code_key()

# Status order: what needs you first, what is working next, what is parked last.
# stopped outranks busy: a stopped session will not progress without you, while a
# busy one is fine. `running` is not busy but has background work in flight - it is
# waiting on a machine, not on you, so it sorts last. `stuck` needs you too - to
# kill a loop that cannot end - but less than anything that finished or asked.
_RANK = {"blocked": 0, "waiting": 0, "asks": 1, "review": 2, "stuck": 2.5, "stopped": 3,
         "busy": 4, "ready": 5, "shell": 6, "idle": 7, "running": 8, "parked": 8.5,
         "program": 9}

# Descendants that are session infrastructure rather than work. An idle session
# keeps its MCP servers alive; counting them would make every session look busy.
_INFRA = re.compile(r"(npm exec\s+\S*mcp|\S*-mcp\b|mcp-server|mcp_server)|_npx/", re.I)

# Closing-line requests that hand the decision back without a question mark.
# Deliberately short: every entry was validated against a live fleet, and a false
# positive costs a glance while a false negative loses the session entirely.
_ASK_PHRASES = ("tell me", "let me know", "your call", "say the word",
                "which do you want", "shall i", "want me to", "should i",
                "do you want", "confirm whether", "decision is yours")
# Whole words only: "should i" is not "should ignore", "your call" not "your calls".
_ASK_RE = re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(map(re.escape, _ASK_PHRASES)))
# A phrase with "me" in it asks you only when you are the one to act: "you" in
# its clause, or no subject at all ("tell me which", "and tell me"). With
# another subject it reports - "the date labels tell me which jars..." sat
# 17 hours in ASKED YOU. Measured 2026-10-08 over 7380 ended turns: 3 of 146
# "tell me" closings had another subject, and none of the 3 asked.
_ASK_ME = ("tell me", "let me know", "want me to")
# what ends a clause: a mark, or a dash after a space
_CLAUSE_END = re.compile(r"[.,;:!…—–→]|\s-")
# words that may stand before the phrase in a clause with no subject. Any other
# word is taken as its subject, so the line is not an ask: a lead clause with no
# comma ("If the build fails let me know") is not found.
_ASK_FILLER = {"please", "just", "also", "then", "now", "do", "feel", "free", "to",
               "either", "otherwise", "next", "instead", "maybe", "perhaps", "first"}
# words that join it to a clause before it, whose subject it shares: "press ⌥/
# and tell me"
_ASK_LEAD = {"and", "or", "but", "so"}
# A last line that says it waits for you, with no question mark. Bare "your go" is
# not one: most of them are about later ("then I ask for your go"). A "no" or an
# "if" in the clause before takes it back ("Nothing needs your input yet"), but not
# before "until you": "Nothing starts until you answer" waits for you.
# Measured 2026-11-05 over 21 days: 340 closings, and about 27 of 30 read were real.
_ASK_WAITS = re.compile(r"(?<!\w)(?:waiting (?:for|on)|waits? (?:for|on)|needs?) your?(?!\w)")
_ASK_DENIED = re.compile(r"\b(?:not|no|nothing|never|without|unless|if|may|might)\b|n't\b")
_ASK_UNTIL = re.compile(r"(?<!\w)(?:(?:until|when) you (?:answer|reply|decide|approve|say|choose"
                        r"|pick|confirm)"
                        r"|(?:question|answer|choice|decision)s?\b[^.!?]*\b(?:is|are) still open)"
                        r"(?!\w)")
_UNKNOWN_RANK = 4


# ---------------------------------------------------------------- pure helpers

def parse_sessions(raw):
    """Parse `claude agents --json`. None when it could not be parsed, never an exception.

    None and [] are different answers, one layer deeper than `agents_json()` draws
    the same line. "[]" is claude saying nothing is open; None is us not knowing -
    truncated output, a `{}`, anything that is not a list of sessions. Collapsing
    the two is how a caller decides a RUNNING session is closed and reopens it,
    which forks the conversation into two processes.
    """
    data = _agents_payload(raw)
    if data is None:
        return None
    usable = [d for d in data if isinstance(d, dict) and d.get("sessionId")]
    if data and not usable:
        return None               # a list of things that are not sessions tells us nothing
    return usable


def _agents_payload(raw):
    """The feed as a list, or None if it is not one."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, list) else None


def read_is_complete(raw):
    """Did we understand ALL of it? Separate from "what did we understand".

    A record shape we do not know (a future claude, a new kind of agent) must not
    blank the dashboard - the sessions we did parse are still worth showing. But a
    partial picture cannot authorise LAUNCHING anything: the session we skipped may
    be the very one a caller is about to reopen, and reopening a live session forks
    it. So display uses the rows; `open`, `restore --open` and `save` use this.
    """
    data = _agents_payload(raw)
    if data is None:
        return False
    return all(isinstance(d, dict) and d.get("sessionId") for d in data)


# One definition, in the pure module: the live row and the index both need it.
project_of = brief.project_of


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


# One rule, one place. The topic column, the brief's "you said" and search all ask
# the same question - "did a human type this?" - and two copies of the answer drift
# until the list and the brief disagree about the same session.
_BOILERPLATE = brief.MACHINE_PREFIXES


def is_boilerplate(text):
    return not brief.is_human_prompt(text)


def extract_topic(lines, strict=False):
    """First and last real user prompt. Skips tool noise and system reminders."""
    real, any_prompt = [], []
    for d in as_records(lines):
        if d.get("type") != "user":
            continue
        text = " ".join(_text_of(d.get("message", {}).get("content")).split())
        if not text:
            continue
        any_prompt.append(text)
        if not is_boilerplate(text):
            real.append(text)
    # Prefer a genuine prompt. In strict mode report nothing rather than harness noise,
    # so the caller can widen its search window instead of printing a task-notification.
    if strict:
        pool = real
    else:
        pool = real or [t for t in any_prompt if not t.startswith("<")] or any_prompt
    return {"first": pool[0] if pool else "", "last": pool[-1] if pool else ""}


def as_records(lines):
    """Accept raw JSONL strings or already-parsed dicts. Parsing a tail once per
    tick instead of once per extractor was a 5x cut; the extractors took 5.2
    passes over every line."""
    out = []
    for item in lines or ():
        if isinstance(item, dict):
            out.append(item)
            continue
        if not isinstance(item, str):
            continue
        try:
            d = json.loads(item)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def cache_valid(entry, mtime, size):
    """A cached window is reusable only while the file is byte-for-byte unchanged."""
    if not isinstance(entry, dict):
        return False
    return entry.get("mtime") == mtime and entry.get("size") == size


def extract_title(lines):
    """Claude Code's own generated session title (`ai-title` entries)."""
    title = ""
    for d in as_records(lines):
        if d.get("type") == "ai-title" and d.get("aiTitle"):
            title = str(d["aiTitle"]).strip()
    return title


# Tools whose most useful hint is the file they touch.
def extract_doing(lines):
    """What the session last actually did - the final tool call, human-readable."""
    doing = ""
    for d in as_records(lines):
        if d.get("type") != "assistant":
            continue
        content = d.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                doing = _call_text(b)
    return doing


def _call_text(block):
    """A tool_use block as a person reads it: "Bash: what it does"."""
    name = block.get("name", "?")
    hint = " ".join(str(brief._tool_hint(name, block.get("input", {}) or {})).split())
    return f"{name}: {hint}" if hint else name


# Only real turns. Idle transcripts keep receiving metadata writes (atis-latch,
# bridge-session, mode), so file mtime says "4m" for a session last worked six days
# ago - wrong on exactly the parked sessions where recency matters.
_TURN_TYPES = ("assistant", "user")
# A local command you run at the prompt (/compact, /model, /cost, /clear):
# Claude Code writes its caveat and its name as "user" records, then its output
# - a "user" record, or a system one of its own (every failed /compact's error,
# /clear's output) - and no turn follows (2026-10-18, 542 transcripts: 123 of
# 123). A /compact writes its own line first, and its summary within. Known by
# its output: until that is written it may be a skill - and that is a turn.
_LOCAL_PARTS = ("<local-command-caveat>", "<command-name>")
_LOCAL_OUTPUT = ("<local-command-stdout>", "<local-command-stderr>")
_COMMAND_NAME = re.compile(r"<command-name>/([\w:-]+)")
_SLASH_LINE = re.compile(r"/([\w:-]+)(?:\s|\Z)")


def _turn_ids(records):
    """The ids of the records of `records` that are messages of a turn. Not the
    summary a compaction writes as a "user" record - an idle compaction writes
    it ~55 minutes after the turn ended (2026-10-17: a row said BUSY for hours
    over a stuck reader) - nor the records of a local command. A line that
    starts like a command (`/compact`) is the command's own only when the
    command it names is the one that ran: `/tmp is full` is a prompt."""
    out, run, ran = set(), [], set()
    for d in records:
        kind = d.get("type")
        if kind == "system" and d.get("subtype") == "local_command":
            text = str(d.get("content") or "").lstrip()
        elif kind in _TURN_TYPES and not d.get("isCompactSummary"):
            text = _text_of(d.get("message", {}).get("content")).lstrip() if kind == "user" else ""
        else:
            continue
        if text.startswith(_LOCAL_OUTPUT):
            out.difference_update(i for i, line in run if line is None or line in ran)
            run, ran = [], set()
            continue
        if kind == "system":
            continue                # no message of a turn, and no break in one
        line = None if text.startswith(_LOCAL_PARTS) else _SLASH_LINE.match(text)
        if line or text.startswith(_LOCAL_PARTS):
            run.append((id(d), line.group(1) if line else None))
            if name := _COMMAND_NAME.match(text):
                ran.add(name.group(1))
        else:
            run, ran = [], set()
        out.add(id(d))
    return out


def _epoch_of(record):
    """Epoch seconds of a record's `timestamp` field, or None."""
    raw = record.get("timestamp")
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def last_turn_ts(lines):
    """Epoch seconds of the last real turn, from its `timestamp` field."""
    latest = None
    records = as_records(lines)
    turns = _turn_ids(records)
    for d in records:
        if id(d) in turns and (ts := _epoch_of(d)) is not None:
            latest = ts
    return latest


def since(mtime, now=None):
    """Time since last transcript write - real activity, unlike session start age."""
    if mtime is None or not isinstance(mtime, (int, float)):
        return "?"
    secs = max(0, int((time.time() if now is None else now) - mtime))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


# The prompt cache of a large session (issue #49). Each turn reads the whole
# context from the cache; when the cache has expired, the next turn writes it
# all again, and for a large session that one turn costs as much as many.
CACHE_SHOWN = 200_000           # smaller sessions get no mark
CACHE_WARN = 400_000            # and from here, the last minutes are a warning
CACHE_WARN_LEFT = 15 * 60
# The cache of the main thread lives an hour after its last request. Claude Code
# asks for the five-minute cache while extra usage pays (2.1.302,
# "isUsingOverage"), but measured (2026-10-18, a week of transcripts) those
# sessions read their context back after pauses of up to an hour, and lost it
# after more than an hour, as the hour writes do.
CACHE_LIFE = 3600


def _epoch(raw):
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def cache_state(lines):
    """The context the main thread's last request sent, when that request
    started, and how long its cache lives (s) - or None with no request.

    The context is the fresh input plus what the request wrote to the cache and
    what it read from it. A request writes one record per content block: it
    starts at the first. A subagent's request is another cache, and an error
    record (zero usage) none. After a compaction the context is what it kept,
    and no cache holds it yet: its life is None. The recap Claude Code writes
    while you are away (away_summary) is a request on the main thread's cache
    too: measured, the cache then lives an hour from it. "typed": a /compact
    was typed after that request (yours, or Compact at limit's: compact_due).
    """
    state, mid = None, object()
    for d in as_records(lines):
        if d.get("isSidechain"):
            continue
        if d.get("type") == "user":
            msg = d.get("message")
            text = _text_of(msg.get("content") if isinstance(msg, dict) else None).lstrip()
            name = _COMMAND_NAME.match(text)
            if state is not None and name and name.group(1) == "compact":
                state = dict(state, typed=True)
            continue
        if d.get("type") == "system" and d.get("subtype") == "away_summary":
            at = _epoch(d.get("timestamp"))
            if state is not None and state["ttl"] and at is not None and at > state["at"]:
                state = dict(state, at=at)
            continue
        if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
            meta = d.get("compactMetadata")
            kept = meta.get("postTokens") if isinstance(meta, dict) else None
            if state is not None and isinstance(kept, int):
                state, mid = {"ctx": kept, "at": state["at"], "ttl": None}, object()
            continue
        if d.get("type") != "assistant":
            continue
        msg = d.get("message") or {}
        use = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        ctx = sum(use.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                             "cache_read_input_tokens")
                  if isinstance(use.get(k) or 0, int))
        at = _epoch(d.get("timestamp"))
        if not ctx or at is None:
            continue
        if msg.get("id") is not None and msg.get("id") == mid and state is not None:
            at = state["at"]
        mid = msg.get("id")
        state = {"ctx": ctx, "at": at, "ttl": CACHE_LIFE}
    return state


def cache_mark(state, attention, now=None):
    """(text, warn) for a row: "640k ⧗19m" while a large session waits, its size
    alone while it is busy (each request renews the cache) or when its cache
    life is unknown, "640k cold" once the cache expired. warn: a session of
    CACHE_WARN or more with less than CACHE_WARN_LEFT left. ("", False) under
    CACHE_SHOWN."""
    if not state or not isinstance(state.get("ctx"), int) or state["ctx"] < CACHE_SHOWN:
        return "", False
    ctx = state["ctx"]
    size = f"{ctx / 1_000_000:.1f}M" if ctx >= 1_000_000 else f"{ctx // 1000}k"
    if attention == "busy" or not state.get("ttl") or state.get("at") is None:
        return size, False
    left = state["at"] + state["ttl"] - (time.time() if now is None else now)
    if left <= 0:
        return f"{size} cold", False
    mins = f"{int(left // 60)}m" if left >= 60 else "<1m"
    return f"{size} ⧗{mins}", ctx >= CACHE_WARN and left < CACHE_WARN_LEFT


def said_name(row):
    """A session as a word outside its row names it: its title, else its
    tab's, else its name."""
    return truncate(_printable(row.get("title") or row.get("tab_title")
                               or row.get("name")), 40) or "a session"


def cache_alerts(rows, warned, now=None):
    """What to tell you when a tool call waits on you while a large cache runs
    out: (alerts, warned). An alert is (session id, text); `warned` maps a
    session id to the time it may be said again, on the caller's clock.

    A row that waits on your answer (NEEDS YOU: a question, a permission) is
    said when its mark turns amber: its turn is open, and Claude Code compacts
    no open turn. Then not again for CACHE_WARN_LEFT. The amber lasts at most
    that long, and the same session's next one starts 45 minutes later at the
    earliest (an hour after a new request, less the 15). So whatever a scan in
    between showed - parked, a transcript it could not read, no row at all -
    a word in that time is the same wait. Busy ends it: you answered, and what
    it asks next is a new wait - with no new request to renew the cache when
    a subagent asks, or the next of parallel tool calls.

    The text starts with words of its own: a title from the transcript must
    not start what it goes into (a - is an option to osascript, "4;" a
    progress report to iTerm2)."""
    now = time.time() if now is None else now
    warned = {sid: until for sid, until in warned.items() if until > now}

    def ids(attention):
        return {row.get("sessionId") for row in rows if row.get("attention") == attention}
    for sid in ids("busy") - ids("blocked"):
        warned.pop(sid, None)
    alerts = []
    for row in rows:
        sid = row.get("sessionId")
        if not isinstance(sid, str) or not sid or sid in warned:
            continue
        mark = row.get("cache") if isinstance(row.get("cache"), str) else ""
        if row.get("attention") != "blocked" or not row.get("cache_warn") or not mark:
            continue
        warned[sid] = now + CACHE_WARN_LEFT
        label = said_name(row)
        size, _, left = mark.partition(" ⧗")
        left = "less than a minute" if left == "<1m" else left
        alerts.append((sid, f"NEEDS YOU: {label}. Its {size} cache expires in {left}."))
    return alerts, warned


# Compact at limit (#49, parts 3 and 4): a user with two accounts moves the
# sessions of one near its limit to the other, and the cache does not move
# with a session - its first turn there writes the whole context again. A
# compaction first makes that turn small. Claude Code's own idle compaction
# skips every session near the limit, so the list types /compact.
COMPACT_SIZE = CACHE_WARN
COMPACT_5H, COMPACT_WEEK = 90, 80       # % used: either one is near the limit
COMPACT_IDLE = 50 * 60                  # at its prompt this long: 10 minutes left
COMPACT_TURN_END = 3 * 60               # seen open this recently: its turn just ended
# its turn ended, and it waits at its prompt - parked too, by the state it was
# parked in. Not NEEDS YOU, also parked (z parks a question for you): a menu
# waits there, and a /compact typed into it would answer it
COMPACT_AT_PROMPT = ("review", "stopped", "asks")
_OPEN_TURN = ("busy", "blocked")


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _near_limit(acct):
    """(% used, the window) that has an account near its limit, 5h first -
    or None. A window past its reset is a new one: not near."""
    for key, limit, words in (("five_hour", COMPACT_5H, "5h"),
                              ("seven_day", COMPACT_WEEK, "the week")):
        w = acct.get(key)
        pct = w.get("pct") if isinstance(w, dict) and w.get("state") == "ok" else None
        if _number(pct) and pct >= limit:
            return pct, words
    return None


def compact_due(rows, usage, on, seen, now=None, flying=()):
    """The sessions Compact at limit compacts now: (due, seen). `due` is
    [(row, why)], `why` what makes it due ("ant:work is at 92% of 5h").
    `seen` is kept by the caller between scans - a reload makes new engines:
    "open", session id -> when its turn was last seen open; "tried", session
    id -> (its last request, the tries made for that request, the last one).

    Only with the setting on, and two or more Claude accounts on the usage
    line: with one, a session near the limit waits for the reset, and its
    cache expires in that time. A session is due when its account is at
    COMPACT_5H% of 5h or COMPACT_WEEK% of the week, its context is
    COMPACT_SIZE or more, it waits at its prompt with its cache still warm
    (a cold one would write it all again), and no /compact was typed since
    its last request. Then at the end of a turn the list saw - seen open in
    the last COMPACT_TURN_END, as the limits are read after the reply - or
    COMPACT_IDLE after its last request, 10 minutes before the cache expires.
    One try for each, for each request: a try that found text in its prompt
    is not made again on every scan. `flying`: the sessions with a try under
    way - not due, and nothing spent for them, until it is back."""
    now = time.time() if now is None else now
    seen = seen if isinstance(seen, dict) else {}
    opened, tried = seen.get("open"), seen.get("tried")
    opened = {sid: t for sid, t in (opened.items() if isinstance(opened, dict) else ())
              if _number(t) and now - t <= COMPACT_TURN_END}
    tried = {sid: v for sid, v in (tried.items() if isinstance(tried, dict) else ())
             if isinstance(v, tuple) and len(v) == 3 and _number(v[0])
             and now - v[0] < CACHE_LIFE}
    rows = [row for row in rows or () if isinstance(row, dict)]
    for row in rows:
        sid = row.get("sessionId")
        if isinstance(sid, str) and sid and row.get("attention") in _OPEN_TURN:
            opened[sid] = now
    usage = usage if isinstance(usage, dict) else {}
    accounts = usage.get("accounts") if usage.get("state") == "ok" else None
    claude = {a["id"]: a for a in (accounts if isinstance(accounts, list) else ())
              if isinstance(a, dict) and isinstance(a.get("id"), str)
              and a.get("brand", "ant") == "ant"}
    spends = usage.get("sessions") if isinstance(usage.get("sessions"), dict) else {}
    names = usage.get("names") if isinstance(usage.get("names"), dict) else {}
    due = []
    for row in rows if on and len(claude) >= 2 else ():
        sid, ctx, at = row.get("sessionId"), row.get("ctx"), row.get("cache_at")
        state = row.get("park_was") if row.get("attention") == "parked" else row.get("attention")
        if not isinstance(sid, str) or not sid or state not in COMPACT_AT_PROMPT or sid in flying:
            continue
        if not _number(ctx) or ctx < COMPACT_SIZE or not _number(at) or row.get("compact_typed"):
            continue
        idle = now - at
        acct = claude.get(spends.get(sid))
        near = _near_limit(acct) if acct and idle < CACHE_LIFE else None
        kind = "end" if sid in opened else "idle" if idle >= COMPACT_IDLE else None
        if near is None or kind is None:
            continue
        last, kinds, _ = tried.get(sid, (None, frozenset(), None))
        kinds = kinds if last == at else frozenset()
        if kind in kinds:
            continue
        tried[sid] = (at, kinds | {kind}, kind)
        pct, words = near
        name = names.get(acct["id"]) or acct["id"]
        due.append((row, f"{acct.get('brand', 'ant')}:{name} is at {pct:g}% of {words}"))
    return due, {"open": opened, "tried": tried}


def compact_unsent(seen, sid):
    """The last try for `sid` typed nothing - no event went to iTerm2
    (terms.NOT_SENT): it is made again at a scan to come, while it is due.
    Answers the `seen` to keep."""
    seen = dict(seen) if isinstance(seen, dict) else {}
    tried = dict(seen["tried"]) if isinstance(seen.get("tried"), dict) else {}
    v = tried.get(sid)
    if isinstance(v, tuple) and len(v) == 3 and isinstance(v[1], frozenset):
        tried[sid] = (v[0], v[1] - {v[2]}, None)
    return dict(seen, tried=tried)


def _cmdline_orphans(ps_output, session_ids):
    """sessionId -> pids of PID-1 processes whose command line names it."""
    out = {sid: set() for sid in session_ids}
    for pid, ppid, cmd in procs.ps_rows(ps_output):
        if ppid != 1 or not pid.isdigit():
            continue
        for sid in session_ids:
            if sid and sid in cmd:
                out[sid].add(int(pid))
    return out


def _fleet(att, rows, ports_ok, procs_ok=True, sessions_ok=True):
    """What the whole machine says, for the header and the bottom lines."""
    # by the session's name (D11): "agents hold :3000 coo"
    handle = {sid: session_handle(r) for r in rows for sid in answers_for(r)}
    held = []
    for sid, mine in att["sessions"].items():
        held += [(port, p["pid"], handle.get(sid, "?")) for p in mine
                 if not p["helper"] for port in p["ports"]]
    held += [(port, p["pid"], "left behind") for p in att["left_behind"]
             if not p["helper"] for port in p["ports"]]
    held += [(port, p["pid"], "codex") for p in att["codex"]
             if not p["helper"] for port in p["ports"]]
    held += [(port, p["pid"], "not sure") for p in att.get("unsure", [])
             if not p["helper"] for port in p["ports"]]
    return {"left_behind": att["left_behind"], "codex": att["codex"],
            "unsure": att.get("unsure", []), "sessions_ok": sessions_ok,
            "by_session": att["sessions"], "ports_ok": ports_ok,
            # a ps that could not run leaves no marks: "unknown", not "nothing"
            "procs_ok": procs_ok,
            "agent_ports": [{"port": port, "pid": pid, "who": who}
                            for port, pid, who in sorted(set(held))]}


def answers_for(row):
    """The session ids a row stands for: its own, and those of the terminals
    that parked it (ctrl+b) - they have no row, and what they started is its."""
    return [row.get("sessionId")] + list(row.get("parked") or [])


def codex_shown(fleet):
    """The ids of the Codex threads that a terminal shows now."""
    return {t["thread"] for t in (fleet.get("codex_threads") if isinstance(fleet, dict) else None) or []
            if isinstance(t, dict) and isinstance(t.get("thread"), str) and t.get("tty")}


def live_ids(rows):
    """Every session id the rows say is running, the parked terminals included."""
    return {sid for r in rows or [] for sid in answers_for(r) if sid}


def running_ids(rows, fleet):
    """Every id, of a session or a Codex thread, that runs in what collect() gave. Of a
    thread: that a terminal shows it. Codex's server holds it longer."""
    return live_ids(r for r in rows or [] if r.get("kind") != "codex") | codex_shown(fleet)


def _plain(line):
    return re.sub(r"[*_`#>]", "", line).strip()


def _closing_line(text):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    return _plain(lines[-1])


# A question in quotation marks is one the session reports - put to a reviewer,
# or one a user might ask - not one it puts to you. Measured over 5388 ended
# turns: dropping quoted text turned 7 asks into none, and all 7 were quotes.
# A quote runs to the next mark, never the last. A " after a digit is inches
# (13"), not the start of a quote.
_QUOTED = re.compile(r'(?<!\d)"[^"]*"|“[^”]*”')


_FENCED = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`[^`]*`")
# A sentence that ends in "?": never the "?" of a URL or of code like x ? y : z
_A_QUESTION = re.compile(r"[^\s?]\?(?=[\s)\]]|\Z)")


def _question_above(text):
    """The last line of the message that holds a question, or "". A draft in a
    blockquote, a table, code and a quotation put questions to someone else.

    A real question often sits above a pointer: "Plan: <path>", "Commit: 5e1f0a2".
    Measured 2026-11-05 over 21 days: 398 turns ended so, and about 16 of 20 read
    were real questions to the person - one waited six hours behind a file path.
    """
    lines = [ln.strip() for ln in _FENCED.sub("", text or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.startswith((">", "|")):
            continue
        spoken = _QUOTED.sub(_quoted_word, _plain(_INLINE_CODE.sub(" code ", line)))
        if _A_QUESTION.search(spoken):
            return _plain(line)
    return ""


# Questions with no "?" in them: a list of recommendations, and a line that
# says how to answer them all or what the session does after your reply.
# A real list (2026-11-23) sat in RUNNING while it waited for that reply.
_ANSWER_ALL = re.compile(r"(?<!\w)(?:answer (?:\w+ ){0,3}in one (?:line|reply|message)"
                         r"|one reply answers (?:all|them|every))(?!\w)")
# It starts a sentence, or a list item: "after your answer on 03-04" in the
# middle of one is about the past. The rest of its sentence is group 1.
_AFTER_REPLY = re.compile(r"(?:^[-•+\d.)\s]*|[.!:;]\s+)(?:after|when|once) (?:your "
                          r"(?:reply|replies|answers?)|you (?:reply|answer))\b([^.!?]*)")
# What the session then does is "I will", "I'll" or a verb now ("I start"), never
# what it did: a verb in the past ("I landed", "I wrote", "I re-ran") or after
# "have" ("I have updated"). Small words before the verb are skipped.
_NOT_NOW = {"was", "were", "did", "had", "have", "has", "made", "wrote", "sent", "ran",
            "found", "kept", "left", "took", "got", "saw", "said", "told", "built",
            "chose", "began", "went", "gave", "came", "thought", "knew", "brought",
            "spent", "felt", "meant", "led", "won", "lost"}
# not "put", "set" or "read": the same word now ("When you reply, I put the parcel
# in the post")
_ED_NOW = {"need", "proceed", "succeed", "exceed", "embed", "feed"}
_BEFORE_VERB = {"also", "then", "just", "already", "now", "first", "still", "only"}


def _does_next(rest):
    """Does `rest`, the lower-case text after an "I", say what it does next?"""
    if re.match(r"['’]ll(?!\w)", rest):
        return True
    words = [w.strip(",;:()") for w in rest.split()]
    while words and words[0] in _BEFORE_VERB:
        words.pop(0)
    if not words:
        return False
    verb = words[0]
    return bool(re.fullmatch(r"[a-z]+", verb) and verb not in _NOT_NOW
                and (not verb.endswith("ed") or verb in _ED_NOW))


def _after_your_reply(spoken):
    """Does this lower-case line say what the session does after your reply?"""
    for m in _AFTER_REPLY.finditer(spoken):
        i = re.search(r"\bi\b", m.group(1))
        if i and _does_next(m.group(1)[i.end():]):
            return True
    return False


# "Then paste the whole output here", after a command for you to run. Measured
# 2026-12-30 over 27,021 ended turns: 50 such sentences in turns with no ask, and
# nearly all were requests to the person. "Paste it back into the terminal" is not
# one: nothing comes back to the session.
_PASTE = re.compile(r"(?<!\w)(?:copy[- ])?paste(?!\w)")
# what ends the clause after it: not the dot of a file name ("config.json")
_PASTE_END = re.compile(r"[,;:!?…—–→]|\.(?!\S)|\s-\s")
_PASTE_TO = re.compile(r"(?<!\w)(?:(?<!from )here|to me)(?!\w)")
_PASTE_LEAD = {"please", "just", "also", "then", "now", "next", "first", "instead", "either",
               "otherwise"}
# These three turn a line away, each by how its clause begins, not by a word
# somewhere in it: a request that is missed hides a session, a false one costs a
# glance. Someone else pastes: "I ran it and paste", "users copy and paste".
_NOT_YOU = re.compile(r"\W*(?:i|we|they|he|she|users|people|customers|clients|visitors|everyone)(?![\w/])")
# "do not run it or paste it", not "run it without sudo and paste it"
_NOT_TO = re.compile(r"\W*(?:(?:please|so|and|but|just|you) )*(?:(?:do|need|must|should|can)(?: ?not|n['’]t)"
                     r"|can['’]t|never(?! mind)|not|no need)(?!\w)")
# and it reaches the paste over an "or", or as "copy and paste": "do not stop at
# the first error and paste the output here" asks you
_NOT_REACHES = re.compile(r"(?:\bor|\b(?:copy|cut) and)\W*\Z")
# "paste" is a thing: "paste support here is done", "paste handling lives here" -
# a verb beside the "here", no word after "paste" that begins what is pasted, and
# no "that" before the verb: "paste logs from the run that failed here"
_A_VERB = (r"(?:is|are|was|were|has|have|had|does|did|will|can|cannot|works?|worked|fails?|failed|lives?"
           r"|breaks?|broke|happens?|happened|belongs?)")
_A_PASTE = re.compile(r"(?!\s*(?:me |back |in )*(?:it|this|that|them|these|those|the|an?|its|your|my|his|her"
                      r"|their|both|all|any|each|every|everything|what|whatever)\b)"
                      r"(?:(?!\b(?:that|which|what|whatever)\b).)*?"
                      rf"(?:\b{_A_VERB} (?:here|to me)\b|\b(?:here|to me) {_A_VERB}\b)")
# a new subject after it: "paste this in the shell and I will wait here"
_PASTE_THEN = re.compile(r"\b(?:and|then|so|while) (?:i|we|they|he|she|it)\b")


def _paste_asked(spoken):
    """Does this lower-case line tell you to paste something here? "Paste" starts
    its clause, or an "and" joins it to one that is told to you; and the same
    clause says "here" or "to me"."""
    for s in _SENTENCE_GAP.split(spoken):
        for m in _PASTE.finditer(s):
            rest = _PASTE_END.split(s[m.end():])[0]
            to = _PASTE_TO.search(rest)
            if not to or _PASTE_THEN.search(rest[:to.start()]) or _A_PASTE.match(rest):
                continue
            *earlier, clause = _CLAUSE_END.split(s[:m.start()])
            words = [w for w in re.findall(r"[\w'’]+", clause)
                     if w not in _PASTE_LEAD and not w.isdigit()]
            if words and (words[-1] not in _ASK_LEAD or _NOT_YOU.match(clause)
                          or _NOT_TO.match(clause) and _NOT_REACHES.search(clause)):
                continue
            # "never, for any reason, paste it here"; "I ran it, and paste it here"
            if any((no := _NOT_TO.match(c)) and not c[no.end():].strip() for c in earlier):
                continue
            if words in (["and"], ["or"]) and earlier and _NOT_YOU.match(earlier[-1]):
                continue
            return True
    return False


def _reply_awaited(text):
    """The last line that says how to answer them all ("one reply answers all"),
    else the last that says what comes after your reply ("After your reply I
    will:"), else the last that tells you to paste something here, or "". Skipped
    as in _question_above: code, quotes, a blockquote, a table."""
    lines = [ln.strip() for ln in _FENCED.sub("", text or "").splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith((">", "|"))]
    for says in (_ANSWER_ALL.search, _after_your_reply, _paste_asked):
        for line in reversed(lines):
            spoken = _QUOTED.sub(_quoted_word, _plain(_INLINE_CODE.sub(" code ", line)))
            if says(spoken.lower()):
                return _plain(line)
    return ""


def _waits_on_you(text):
    """Does this lower-case text say it waits for you: "1042 still waits for
    your choice", "until you answer", "the choice is still open"?"""
    return bool(_ASK_UNTIL.search(text)) or any(
        not _ASK_DENIED.search(_CLAUSE_END.split(text[:m.start()])[-1])
        for m in _ASK_WAITS.finditer(text))


def _closing_asks(closing):
    """Does this last line hand the decision back to the person?"""
    closing = _QUOTED.sub(_quoted_word, closing).lower()
    if not closing.strip():
        return False
    return ("?" in closing or _waits_on_you(closing) or any(
        m.group() not in _ASK_ME or _you_are_asked(closing[:m.start()])
        for m in _ASK_RE.finditer(closing)))


def ask_line(text):
    """The line of this message that asks you: its last line when that asks,
    else the last question above it. "" when it asks nothing.

    The harness reports `idle` for a session that ended its turn with a question,
    so status alone loses them.
    """
    closing = _closing_line(text)
    if not _closing_asks(closing):
        return _question_above(text) or _reply_awaited(text)
    # a question above a line that only reminds of an earlier one is the news:
    # "New question for you: Is X new?" then "The questions above are still
    # open." (review 5, 2026-11-09)
    return ((_question_above(text) or _reply_awaited(text) or closing) if _reminds(closing)
            else closing)


def asks_user(text):
    """Does this message hand the decision back to the human?"""
    return bool(ask_line(text))


def _quoted_word(m):
    """A quote stands as one word - a thing said, never a "?" to you - and keeps
    the end of the sentence it ends: one that ends in a mark, with a capital
    letter after it."""
    after = m.string[m.end():].lstrip()[:1]
    ends = m.group()[:-1].endswith((".", "!", "?", "…")) and after.isupper()
    return " quote. " if ends else " quote "


def _you_are_asked(before):
    """Is a "me" phrase that follows `before` put to you? Yes when "you" is in
    its clause, or when only filler stands between it and the start of its
    clause, or a word that joins it to the clause before."""
    clause = _CLAUSE_END.split(before)[-1]
    if re.search(r"\byou\b", clause):
        return True
    for word in reversed(clause.split()):
        word = word.lstrip("(")
        if any(c.isalpha() for c in word) and word not in _ASK_FILLER:
            return word in _ASK_LEAD         # a symbol or a number is no subject
    return True                         # its clause starts with it


def _said_in(record):
    """The last text of one assistant message, or ""."""
    content = record.get("message", {}).get("content")
    said = ""
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                said = b["text"]
    return said


# What Claude Code writes in the model's place at a usage limit: it has rules
# of its own (standing_ask). Every limit line measured on 2026-11-24 starts so.
_LIMIT_LINE = "You've hit your "


def api_error(lines):
    """The error the session stopped on, on one line, or "": an error Claude
    Code wrote in the model's place (`API Error: ...`, `Request timed out`,
    `Prompt is too long`, `Not logged in`), not a usage limit, with no message
    of a turn since. Claude Code tries again a few times before it writes one;
    after it, only a new turn goes on - yours, or a task notification's
    (measured 2026-11-24). An error in the middle of a tool call is followed
    within a second by the call's result, which ends it here."""
    records = as_records(lines)
    turns = _turn_ids(records)
    failed = ""
    for d in records:
        if id(d) not in turns:
            continue
        said = _said_in(d) if d.get("type") == "assistant" else ""
        failed = (said if said and d.get("isApiErrorMessage") is True
                  and not said.startswith(_LIMIT_LINE) else "")
    return " ".join(failed.split())


def _a_person_said(record):
    """Is this "user" record a person's words? Measured 2026-11-05 over 21 days:
    each one has origin.kind "human". A peer, a finished task and the limit's
    reset have another kind; a scheduled prompt, an idle notice and a skill's text
    are isMeta. `/compact`, `!` and an interrupt have no origin: none answers you.
    A transcript from before Claude Code wrote an origin has plain text only."""
    origin = record.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    if record.get("isMeta") or record.get("promptSource"):
        return False
    text = _text_of(record.get("message", {}).get("content")).lstrip()
    return bool(text) and text[0] not in "/[" and brief.is_human_prompt(text)


def _queued_by_a_person(record):
    """Your message, typed while a turn ran: Claude Code writes it as an attachment
    (2026-11-05: 350 in 60 transcripts, against 6 "queued" prompts). A peer's and a
    finished task's have their own origin, or none."""
    queued = record.get("attachment") if record.get("type") == "attachment" else None
    return (isinstance(queued, dict) and queued.get("type") == "queued_command"
            and (queued.get("origin") or {}).get("kind") == "human")


def _box_ids(record):
    """The ids of the question boxes (HUMAN_TOOLS) this assistant message opens."""
    content = record.get("message", {}).get("content")
    return {b.get("id") for b in (content if isinstance(content, list) else ())
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in HUMAN_TOOLS}


def _answers_a_box(record, boxes):
    """Your answer to a question box: its result, not an error (one you turned down)."""
    content = record.get("message", {}).get("content")
    return record.get("type") == "user" and any(
        isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in boxes
        and not b.get("is_error") for b in (content if isinstance(content, list) else ()))


_SENTENCE_GAP = re.compile(r"(?<=[.!?:])\s+")
# Shorter than this, what two asks share is a generic question ("Should I merge?",
# "Tell me if you want it.") that a new ask can end with too. Measured 2026-11-09
# over 21 days: 133 asks were said again in a new message; 2 shared less than
# 25 characters, and one of them was a new offer.
SAME_ASK_MIN = 25


def _same_ask(old, new):
    """Is `new` the ask `old` made again? Sessions say an open question again,
    after news that changes each time: "<news>. The merge still waits for your
    go." So: the two end in the same whole sentences, of SAME_ASK_MIN characters
    or more, and those ask. "Is it A or B?" is not "A or B?" again, nor is
    "Should I land B? I recommend yes." "Should I land A? I recommend yes." again."""
    a, b = _SENTENCE_GAP.split(old), _SENTENCE_GAP.split(new)
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    shared = " ".join(a[-n:]) if n else ""
    return len(shared) >= SAME_ASK_MIN and (_closing_asks(shared) or bool(_reply_awaited(shared)))


_STILL = re.compile(r"\bstill\b")
_YOUR_CALL = re.compile(r"(?<!\w)your call(?!\w)")


def _reminds(line):
    """Does this ask line ask only by saying that an earlier ask still waits: "1042
    still waits for your choice", "We are still waiting for your answer to
    the note above", "the choice is still open"? No question mark, and "still" in
    a sentence that waits for you or says "your call". So these are new: "That
    step waits for your new scan. Proof number 2 is still printing.", "Main is
    still red; let me know if I should revert.", "Main is still red. Should I
    revert?". Measured 2026-11-09 over 21 days (reviews 2 to 5): 204 lines had
    "still" and no question mark; this keeps 189. About 10 of those came in a
    message that also asked for something new: 3 as a question above the
    line, which ask_line now takes, and some as a request made earlier in a
    turn, which no rule here can see."""
    spoken = _QUOTED.sub(_quoted_word, line)
    return "?" not in spoken and any(
        _STILL.search(s) and (_waits_on_you(s) or _YOUR_CALL.search(s))
        for s in (part.lower() for part in _SENTENCE_GAP.split(spoken)))


def _carry_on(old, old_ts, new, new_ts):
    """The ask that stands once `new` (said at `new_ts`) follows `old` (open
    since `old_ts`), as (words, time). A reminder keeps the ask it reminds of,
    its words and its time; the same ask again keeps its time, in its newest
    words; anything else is a new ask (issue #54)."""
    if old and _reminds(new):
        return old, old_ts
    return new, old_ts if _same_ask(old, new) else new_ts


def _asks_of(lines):
    """(did you speak, the ask of the newest ended turn since then, the newest
    message, is that message an error, when that ask was first made, when the
    newest message was written). Times are epoch seconds, or None.

    The same ask made again keeps the time it was first made: sessions say an
    open question again ("1042 still waits for your choice"), and that is not a
    new one (issue #54)."""
    records = as_records(lines)
    turns = _turn_ids(records)
    spoke, kept, text, error, boxes = False, "", "", False, set()
    kept_ts = text_ts = None
    for d in records:
        kind = d.get("type")
        if kind == "assistant":
            said = _said_in(d)
            if said:
                text, error, text_ts = said, bool(d.get("isApiErrorMessage")), _epoch_of(d)
            boxes |= _box_ids(d)
        elif kind == "system" and d.get("subtype") in _TURN_END:
            asked = ask_line(text) if text and not error else ""
            if asked:
                kept, kept_ts = _carry_on(kept, kept_ts, asked, text_ts)
        elif ((kind == "user" and id(d) in turns and _a_person_said(d))
              or _queued_by_a_person(d) or _answers_a_box(d, boxes)):
            spoke, kept, text, error, kept_ts, text_ts = True, "", "", False, None, None
    return spoke, kept, text, error, kept_ts, text_ts


def standing_ask(lines, told=None):
    """(did you speak here, the ask that stands or "", when it was first made,
    is it the newest message's limit line).

    An ask stands until you speak: a turn that a peer, a task or a subagent started
    does not answer it. Measured 2026-11-05 over 21 days: those start 78% of ended
    turns, and 179 asks were replaced by one. You then replied after 353 minutes
    (median), against 103 when the ask stayed on the last machine turn. Only a
    turn's last message counts, as a question inside a turn is one it goes on to
    answer. A usage-limit line reads as an ask for the "?" of its URL, and does not
    stand after a later turn: the session recovers by itself.
    """
    spoke, kept, text, error, kept_ts, text_ts = told if told is not None else _asks_of(lines)
    newest = ask_line(text)
    if (error and kept) or not newest:
        return spoke, kept, kept_ts, False
    return (spoke, *_carry_on(kept, kept_ts, newest, text_ts), error)


def told_of(session_id, tail, cache=None):
    """_asks_of(tail), kept on the transcript's window in `cache` (read_windows)
    until the transcript or the code changes. Read twice a scan for every
    session, every scan, it was 0.4 s a scan on 35 sessions (2026-11-25)."""
    entry = cache.get(session_id) if cache else None
    if not isinstance(entry, dict) or entry.get("tail") is not tail:
        return _asks_of(tail)
    kept = entry.get("_asks")
    if kept and kept[0] == _CODE_KEY:
        return kept[1]
    told = _asks_of(tail)
    entry["_asks"] = (_CODE_KEY, told)
    return told


def open_ask(lines):
    """(did you speak here, the ask that stands, or "")."""
    return standing_ask(lines)[:2]


# The tools that hand the decision to a person. A pending tool call on its own
# means nothing - this session was sitting on a running Bash while it worked -
# but a pending QUESTION means the session is waiting for you, whatever the
# session feed says. Measured over the newest 200 transcripts on a real
# machine: AskUserQuestion is the only tool ever left unanswered at the end of
# one, and a running Bash is what "busy" looks like.
HUMAN_TOOLS = ("AskUserQuestion", "ExitPlanMode")


def pending_tools(lines):
    """Tool calls with no result yet, newest last, by name."""
    pending = {}
    for d in as_records(lines):
        content = d.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        if d.get("type") == "assistant":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    pending[b.get("id")] = b.get("name", "")
        elif d.get("type") == "user":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    pending.pop(b.get("tool_use_id"), None)
    return list(pending.values())


def is_asking_you(lines):
    """Is this session sitting on a question it put to you?

    Read from the transcript, which is written the moment the question is asked
    and again the moment you answer it - both faster, and both more certain,
    than the session feed noticing.
    """
    return any(name in HUMAN_TOOLS for name in pending_tools(lines))


# The result Claude Code gives a call that auto mode blocked (2.1.346 and 2.1.353)
_AUTO_BLOCKED = "Permission for this action was denied by the Claude Code auto mode classifier"


def blocked_call(lines):
    """The call auto mode blocked that waits on you, as "Tool: what", or "".
    From `lines` alone: carried_box also looks further back."""
    return _box_of(lines)[1]


def _box_of(lines):
    """(settled, the box): settled when `lines` hold what decides the box - a
    turn that ended on a blocked call, your prompt or your answer. Else the box
    may stand further back.

    When a turn ends on a call auto mode blocked, Claude Code (seen on 2.1.346 and
    2.1.353) shows "Run anyway? Auto mode blocked it" above the prompt (ctrl+x y, o
    or d). The session file says nothing of it: its status is "shell" while a background
    command runs, else idle, and waitingFor is empty (nightly-checks,
    2026-12-19). It stands until you answer it (`permission_retry`) or you
    type a prompt; a turn a peer or a task starts does not end it (measured the
    same day). A call after the blocked one in its turn ends it (the tool result
    says Claude Code asks about the last call); of calls in one message, the last
    one decides - not measured. Not known: what "y" and "d" (deny) write - if
    nothing, the row stays in NEEDS YOU until your next prompt."""
    calls, denied = {}, set()
    last = standing = None
    settled = False
    for d in as_records(lines):
        kind = d.get("type")
        content = d.get("message", {}).get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if kind == "assistant":
            for b in blocks:
                if b.get("type") == "tool_use":
                    last = b.get("id")
                    calls[last] = _call_text(b)
        elif kind == "attachment":
            if _queued_by_a_person(d):
                standing, settled = None, True
        elif kind == "user":
            # a prompt with a picture is a list of blocks; a tool result has no origin
            if _a_person_said(d):
                standing, settled = None, True
            for b in blocks:
                if (b.get("type") == "tool_result" and b.get("is_error")
                        and _text_of(b.get("content")).startswith(_AUTO_BLOCKED)):
                    denied.add(b.get("tool_use_id"))
        elif kind == "system" and d.get("subtype") == "permission_retry":
            standing, settled = None, True
        elif kind == "system" and d.get("subtype") in _TURN_END:
            if last is not None and last in denied:
                standing, settled = calls[last], True
            last = None
    return settled, standing or ""


# What Claude Code writes when a turn ends. Measured over the newest 300
# transcripts: 2235 of 2251 ended turns carry turn_duration, and 0 of 44860
# steps inside a turn carry either.
_TURN_END = ("turn_duration", "stop_hook_summary")


def turn_ended(lines):
    """Has the last turn ended, with nothing said since?

    The feed says `busy` while any background task runs, turn or no turn. This is
    how to tell a session that is working from one that has handed back to you
    and left a task running.
    """
    ended = False
    records = as_records(lines)
    turns = _turn_ids(records)
    for d in records:
        if id(d) in turns:
            ended = False
        elif d.get("type") == "system" and d.get("subtype") in _TURN_END:
            ended = True
    return ended


def waiting_kind(lines):
    """Split Claude Code's `waiting` into what it actually means.

    `waitingFor: "input needed"` covers two very different states: a session
    genuinely blocked on a permission prompt or question, and one that simply
    finished its turn and is sitting at the prompt. Only the first needs you.
    The tell is an unanswered tool_use - a tool call with no matching tool_result.
    """
    pending = set()
    for d in as_records(lines):
        content = d.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        if d.get("type") == "assistant":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    pending.add(b.get("id"))
        elif d.get("type") == "user":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    pending.discard(b.get("tool_use_id"))
    return "blocked" if pending else "ready"


# How long a finished task output must stay unchanged before a loop on it counts
# as dead: longer than any loop sleeps between looks (the real ones slept 5s).
DEAD_LOOP_GRACE = 120
_TASK_TAIL = 400


def task_file(path, now=None):
    """(the last bytes, seconds since it changed) of a task output, or None.

    A regular file only: a subagent's task output is a symlink to its whole
    transcript. Checked on the file that was opened, not on the path - a FIFO
    swapped in between a check and the open would hang the scan.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        os.lseek(fd, max(0, st.st_size - _TASK_TAIL), os.SEEK_SET)
        tail = os.read(fd, _TASK_TAIL).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)
    return tail, (time.time() if now is None else now) - st.st_mtime


# what a wait loop runs while it waits: between looks nothing, or its sleep, and
# during one its grep. Anything else under it means it is past the loop. One
# that just exited, not yet reaped, ps prints as "(sleep)": still waiting - a
# kill that looked then found no stuck loop (2026-09-29, 2 of 226 scans)
_WAITING = re.compile(r"^(?:(?:\S*/)?(?:sleep|grep)(?:\s|\Z)|\((?:sleep|grep)\)\Z)")


# One grep, nothing from ccwho's own environment (GREP_OPTIONS, a gnubin PATH):
# the same question gets the same answer on every scan. Asked in both locales a
# loop's shell may have run in - `.` is one byte in C and one character in UTF-8
_GREP_LOCALES = ("C", "en_US.UTF-8")
_GREP_KEEP = 256


def grep_matches(argv, files, timeout=5, run=None):
    """Ask a loop's own grep again: True if its line is there, False if not,
    None when grep could not say. `argv` ends in `-e PATTERN`, so neither the
    pattern nor a file can be read as an option."""
    said = set()
    for locale in _GREP_LOCALES:
        try:
            done = (run or subprocess.run)(
                ["/usr/bin/grep", *argv, "--", *files], capture_output=True,
                timeout=timeout, env={"LC_ALL": locale, "PATH": "/usr/bin:/bin"})
        except (OSError, subprocess.SubprocessError):
            return None
        said.add({0: True, 1: False}.get(done.returncode))
    # found in either is found: the loop may have seen it that way
    return None if None in said else True in said


def find_dead_loops(pid, ptable, read=task_file, grace=DEAD_LOOP_GRACE,
                    matches=None, cache=None):
    """A session's wait loops that cannot end: [{"pid", "tasks"}].

    Walked down the session's own process tree, not taken from procs.attribute:
    a Bash tool shell is the claude's own child and carries no session mark
    (measured 2026-09-24), so that list never has it. `ptable` is pid -> (ppid,
    start, command); `tasks` are the ids of the task outputs the loop polls.
    """
    kids = {}
    for cpid, (ppid, _start, cmd) in (ptable or {}).items():
        kids.setdefault(ppid, []).append((cpid, cmd))
    ask = matches or grep_matches
    # a finished file does not change, so neither does grep's answer: asked
    # once, not on every scan (a slow pattern or a big file costs each time)
    kept = {} if cache is None else cache.setdefault("_greps", {})
    if len(kept) > _GREP_KEEP:
        kept.clear()
    found, stack, seen = [], [pid], {pid}
    while stack:
        parent = stack.pop()
        parent_cmd = (ptable or {}).get(parent, (0, "", None))[2]
        for cpid, cmd in sorted(kids.get(parent, [])):
            if cpid in seen:
                continue
            seen.add(cpid)
            stack.append(cpid)
            if cmd == parent_cmd:
                continue                # a fork of the loop is the same loop
            loop = procs.wait_loop(cmd)
            # a fork of it that exited, not yet reaped, is "(zsh)" to ps
            fork = f"({(cmd.split(None, 1) or [''])[0].rsplit('/', 1)[-1]})"
            if not loop or not all(_WAITING.match(c) for _, c in kids.get(cpid, [])
                                   if c not in (cmd, fork)):
                continue
            # it has had its look: the file ended longer ago than it sleeps
            wait = max(grace, loop["sleep"] + 60)
            facts = [read(x) for x in loop["files"]]
            if not procs.cannot_end(facts, wait):
                continue
            # and its line is not there: a loop whose line IS there has ended,
            # and its shell has gone on to whatever came after it
            key = (tuple(loop["grep"]), tuple(loop["files"]), tuple(t for t, _ in facts))
            answer = kept.get(key)
            if answer is None:              # never asked, or it could not say
                answer = kept[key] = ask(loop["grep"], loop["files"])
            if answer is False:
                found.append({"pid": cpid, "tasks": [
                    os.path.basename(x)[:-len(".output")] for x in loop["files"]]})
    return found


def kill_dead_loops(session_pid, pids, ps=None, read=task_file, kill=None,
                    matches=None, unix=None, own=None, started=None, starts=None,
                    report=None, fds=None, stack=None, cache=None, now=None, tail=None):
    """SIGTERM each of `pids` that is STILL a dead loop of that session - and
    for a dead reader, its whole task: the tool shell under the claude and all
    below it, parents first. Never ccwho (`own`) or what runs it, and never an
    agent the task started, nor anything under one: those go to report["spared"].
    A stuck codex listed, and the codex processes it runs under, are no such
    agent: the codex is the reader.

    Looked for again, not taken from the last scan: by the time you press the
    key the loop may have ended and its pid gone to something else. A reader
    must still have the start it was listed with (`started`, pid -> lstart).
    Returns the pids of `pids` that got the signal, or whose task did. What
    was not killed is not "not stuck": report["unconfirmed"] has each asked-for
    loop or reader that still runs but did not look stuck, and report["unread"]
    is True when ps, or the start table, said nothing; report["failed"] has
    each stuck loop the signal was not permitted to reach. `cache`: a dict of the
    caller's that learns what this kill's new look saw (adopt_verdicts) - a
    reader no longer reading is not offered again on the list's older verdict
    (review 2). The list adopts it in its scan thread (review 3).
    """
    rows = [(int(pid), ppid, cmd) for pid, ppid, cmd in procs.ps_rows((ps or ps_snapshot)())
            if pid.isdigit()]
    ptable = {pid: (ppid, "", cmd) for pid, ppid, cmd in rows}
    wanted = set(pids or ())
    send = kill or os.kill
    begun = []

    def table():
        """The start table, read once for the whole kill: two reads can disagree."""
        if not begun:
            begun.append((starts or ps_table)())
        return begun[0]
    killed, hit, failed = [], set(), []
    # both looked for on the one snapshot, before anything is signalled
    loops = [d["pid"] for d in find_dead_loops(session_pid, ptable, read, matches=matches)
             if d["pid"] in wanted]
    # a program not named a reader is sampled again - only one asked about. Its
    # verdicts go to the list's cache under the keys of the list's scan: with
    # the start times (the table this kill reads anyway), as the scan has them
    seen = None if cache is None else {}
    keyed = ptable if cache is None else {
        pid: (ppid, (table().get(pid) or ("",))[0], cmd) for pid, (ppid, _s, cmd) in ptable.items()}
    readers = [d for d in find_dead_readers(session_pid, keyed, unix=unix, grace=0, cache=seen,
                                            fds=fds, stack=stack, only=wanted, now=now,
                                            tail=tail)
               if d["pid"] in wanted]
    if seen:
        adopt_verdicts(cache, seen)
    if readers:
        killed = _stop_reader_tasks(session_pid, readers, rows, send, own, started,
                                    table, report, hit)
    # a reader's task first: a loop killed alone lets its shell run on, and a
    # loop in a task already stopped got its TERM there
    for pid in loops:
        if pid in hit:
            killed.append(pid)
            continue
        try:
            send(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError:
            failed.append(pid)
            continue
        killed.append(pid)
    # a listed pid that went with a reader's task got the signal too: said -
    # if it is still the one listed (a reader has a start; a loop is not listed
    # with one). One that got a new process is not "the one you stopped"
    killed += [p for p in sorted(wanted & hit) if p not in killed
               and (p not in (started or {}) or (table().get(p) or ("",))[0] == started[p])]
    if report is not None:
        report["unread"] = report.get("unread") or not rows
        report["failed"] = failed
        # what was stopped with a reader's task is not "still runs"
        report["unconfirmed"] = _unconfirmed(
            session_pid, wanted - set(loops) - {d["pid"] for d in readers} - hit, ptable,
            started, table, report)
    return killed


def _unconfirmed(session_pid, pids, ptable, started, table, report):
    """Of `pids` - asked for, not judged stuck now - the ones that still run as
    what was listed: in the session's tree, still a wait loop or a reader, and
    a reader still with the start it was listed with. Not "not stuck". A start
    table that said nothing leaves a listed reader unknown: report["unread"]."""
    tree, stack = set(), [session_pid]
    kids = {}
    for cpid, (ppid, _start, _cmd) in ptable.items():
        kids.setdefault(ppid, []).append(cpid)
    while stack:
        for c in kids.get(stack.pop(), []):
            if c not in tree:
                tree.add(c)
                stack.append(c)
    # a reader listed by its stack is listed with its start, as every reader is
    out = [p for p in sorted(pids) if p in tree
           and (procs.wait_loop(ptable[p][2]) or procs.stdin_reader(ptable[p][2])
                or p in (started or {}))]
    listed = {p: s for p, s in (started or {}).items() if p in out}
    if listed:
        begun = table()
        if not begun:
            report["unread"] = True
        out = [p for p in out if p not in listed
               or (begun.get(p) or ("",))[0] == listed[p] != ""]
    return out


def _stop_reader_tasks(session_pid, readers, rows, send, own, started, starts, report, hit):
    """kill_dead_loops' part for readers: each listed reader's whole task,
    once, parents first. Every pid signalled goes into `hit`."""
    killed = []
    begun = starts()
    if not begun and report is not None:
        report["unread"] = True         # no reader can be matched to the one listed
    ptable = {pid: (ppid, (begun.get(pid) or ("",))[0], cmd) for pid, ppid, cmd in rows}
    own = os.getpid() if own is None else own
    spared = {own, *procs._ancestors(ptable, own)}
    kids = {}
    for cpid, (ppid, _start, _cmd) in ptable.items():
        kids.setdefault(ppid, []).append(cpid)

    def below(root):
        out, stack = set(), [root]
        while stack:
            p = stack.pop()
            if p not in out:
                out.add(p)
                stack += kids.get(p, [])
        return out
    # the start each was listed with, or nothing: a reader is killed only as
    # the one you saw
    by_root = {}
    for d in readers:
        if (started or {}).get(d["pid"]) == ptable[d["pid"]][1] != "":
            by_root.setdefault(d["root"], []).append(d["pid"])
    for root, wanted_here in sorted(by_root.items()):
        task = below(root)
        # a claude or codex the task started is a session of its own - not a
        # stuck codex listed here, nor the wrapper it runs under
        chain = {a for p in wanted_here for a in (p, *procs._ancestors(ptable, p))}
        agents = sorted(p for p in task if procs._is_an_agent(ptable[p][2]) and p not in chain)
        out = set().union(*(below(a) for a in agents)) if agents else set()
        if report is not None:
            report.setdefault("spared", []).extend(
                a for a in agents if not any(b in agents for b in procs._ancestors(ptable, a)))
        # parents first: a shell whose child dies while it runs goes on to its
        # next command - one this list never saw. Its parent gone, it cannot.
        # A script that traps TERM, or what forks after the snapshot, is not
        # reached: no process-group kill, which would reach the spared too
        for p in reversed(procs.leaves_first(sorted(task - spared - out), ptable)):
            try:
                send(p, signal.SIGTERM)
                hit.add(p)
            except (ProcessLookupError, PermissionError):
                continue
        killed += [p for p in wanted_here if p in hit]
    return killed


def stdin_sockets(pids):
    """parse_lsof_unix for `pids`, or None when lsof could not say."""
    text = _lsof(["-nP", "-a", "-U", "-p", ",".join(str(p) for p in pids), "-F", "pfdn"])
    return None if text is None else procs.parse_lsof_unix(text)


def open_fds(pids):
    """parse_lsof_fds for `pids`, or None when lsof could not say."""
    text = _lsof(["-nP", "-a", "-p", ",".join(str(p) for p in pids), "-F", "pfatn"])
    return None if text is None else procs.parse_lsof_fds(text)


CPU_WHILE_WAITING = 0.05      # seconds of CPU a process blocked in read may show in a sample


def _cpu_seconds(pid):
    """The CPU `pid` has used (ps -o time=), or None when ps could not say."""
    return procs.parse_cpu_time(_ps(["-o", "time=", "-p", str(int(pid))]))


def stack_sample(pid):
    """Is `pid` waiting in read? A one-second `sample` of it (every 10 ms) with
    every thread in the kernel's read (procs.stack_reads), and no CPU spent
    meanwhile: a read that loops - on a file, /dev/null - uses CPU, a read that
    waits does not (review 3). None when it could not be told: no such
    process, not permitted, too slow. sample stops the process for each look,
    about a millisecond. Apple's /usr/bin/sample, never the first `sample` on
    PATH (review 3): its report is the one stack_reads reads."""
    try:
        before = _cpu_seconds(pid)
        done = subprocess.run(["/usr/bin/sample", str(int(pid)), "1", "10", "-mayDie",
                               "-file", "/dev/stdout"],
                              capture_output=True, text=True, errors="replace", timeout=10,
                              stdin=subprocess.DEVNULL)
        after = _cpu_seconds(pid)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if before is not None and after is not None and after - before > CPU_WHILE_WAITING:
        return False                    # working, whatever its stack looked like
    # a sample that failed has no stack to read: stack_reads says unknown
    said = procs.stack_reads(done.stdout)
    return None if said and (before is None or after is None) else said


def _started(start):
    """Seconds since the epoch of a `ps -o lstart` text (C locale, UTC), or None."""
    try:
        return calendar.timegm(time.strptime(start or "", "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


VERDICTS_KEEP = 512    # verdicts kept, in a scan's memory and in the file
STACK_RESAMPLE = 300    # seconds before a process not seen reading is sampled again
STACK_PER_SCAN = 2      # samples a scan may take, every session's together: each
                        # takes about 1.5 s (the process stops about 1 ms a look)


def verdicts_path():
    """Where a stuck-reader verdict waits for the next ccwho process."""
    return os.path.expanduser("~/.cache/ccwho/readers.json")


def _verdict_key(claude, pid, start, cmd):
    """One process, named without its command: a command can hold a secret."""
    return hashlib.sha256(repr((claude, pid, start, cmd)).encode()).hexdigest()[:24]


def _verdicts(raw):
    """The well-formed entries of `raw`: key -> [verdict, when], a verdict
    True, False or None (unknown). Only True is ever acted on."""
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        if (isinstance(k, str) and isinstance(v, (list, tuple)) and len(v) == 2
                and (v[0] is None or isinstance(v[0], bool)) and isinstance(v[1], (int, float))):
            out[k] = [v[0], float(v[1])]
    return out


def _newest(entries):
    """The newest VERDICTS_KEEP of key -> [verdict, when], in place."""
    if len(entries) > VERDICTS_KEEP:
        keep = sorted(entries, key=lambda k: entries[k][1], reverse=True)[:VERDICTS_KEEP]
        kept = {k: entries[k] for k in keep}
        entries.clear()
        entries.update(kept)
    return entries


_VERDICT_PARTS = (("_fd0", "fd0"), ("_stacks", "stacks"))


def load_verdicts(cache, path=None, now=None):
    """Put the file's verdicts in `cache`: "_fd0" (fd 0 is the claude's socket)
    and "_stacks" (every thread in read). Never raises: a file that cannot be
    read holds no verdict, which only means a process is asked again. One
    stamped in the future - a clock set back - is left out: it would come back
    through this cache to the file (review 4)."""
    later = (time.time() if now is None else now) + 60
    try:
        with open(path or verdicts_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    for part, name in _VERDICT_PARTS:
        cache[part] = {k: v for k, v in _verdicts(data.get(name)).items() if v[1] <= later}


def adopt_verdicts(cache, learned):
    """Put what `learned` knows - its definite verdicts, never an unknown - in
    `cache`, and mark them to be kept. A kill learns in a dict of its own, and
    the list's scan thread adopts it: the kill runs in a thread of its own,
    beside a scan that may be walking the cache (review 3)."""
    took = False
    for part, _name in _VERDICT_PARTS:
        mine = cache.setdefault(part, {})
        for k, v in _verdicts(learned.get(part)).items():
            # never over a newer look (a scan's, after the kill's: review 4)
            if v[0] is not None and (k not in mine or v[1] >= mine[k][1]):
                mine[k] = v
                took = True
    if took or learned.get("_verdicts_new"):
        cache["_verdicts_new"] = True


def save_verdicts(cache, path=None, now=None):
    """Merge `cache`'s verdicts into the file and write it whole: a temp file,
    then a rename. Another ccwho may have written it since it was read: the
    newer verdict of each process wins, and the newest VERDICTS_KEEP stay. Two
    writing at the same moment can lose one's new verdicts - not locked, as a
    lost verdict is only asked again (review 1). A verdict stamped in the
    future - a clock set back - is dropped, or it would win every merge after
    (review 3). Never raises."""
    path = path or verdicts_path()
    later = (time.time() if now is None else now) + 60
    disk = {}
    load_verdicts(disk, path, now=later - 60)
    out = {}
    for part, name in _VERDICT_PARTS:
        merged = disk[part]
        for k, v in _verdicts(cache.get(part)).items():
            if v[1] > later:
                continue                # this process's own, stamped before a clock went back
            if k not in merged or v[1] >= merged[k][1]:
                merged[k] = v
        out[name] = _newest(merged)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(out, fh)
        os.replace(tmp, path)
    except OSError:
        pass                            # a verdict not kept is only asked again


def _log_tail(path):
    """The end of a file a process writes to, or None (task_file's guards)."""
    got = task_file(path)
    return got[0] if got else None


def find_dead_readers(pid, ptable, unix=None, now=None, grace=DEAD_LOOP_GRACE, cache=None,
                      fds=None, stack=None, only=None, names=None, tail=None):
    """A session's readers that cannot end: [{"pid", "tasks", "kind", "program",
    "root", "start"}] - `tasks` empty, there for a script reading dead_loops as
    loops; `start` so a kill knows it is still the reader that was listed.

    A program reading its stdin in the session's own tree, whose fd 0 is a
    socket the session's claude holds. Claude Code never writes to it: a command
    with a heredoc gets no `< /dev/null`, and a `cat` in one moved to the
    background waited 20 hours (2026-09-26). `root` is the tool shell under the
    claude: the task a person stops. Younger than `grace` or of unknown age, it
    is not judged; lsof is asked only about candidates.

    A program procs.stdin_reader names reads its stdin by its command line. Any
    other one with no children of its own is proven the long way (2026-10-07: a
    python3 read that socket for 5.5 hours): no other fd its read could be on
    (`fds`, procs.only_stdin_can_block), and every thread in the kernel's read
    (`stack`, a sample). Every verdict is asked again after STACK_RESAMPLE
    seconds: some reads do return (`read -t`, an alarm). A scan samples at
    most STACK_PER_SCAN - all its sessions together, when collect puts the
    budget in `cache` ("_sample_budget"); the rest stay due for the next scan.
    `only`: the pids a kill asked about - no other is sampled, and each of them
    is. `names`: pid -> `ps -o comm`, the name a row prints. What `cache`
    gains is marked "_verdicts_new", for collect to keep (save_verdicts).

    A codex is an agent, and its tree is its own - but a `codex exec` that
    reads its stdin (procs.codex_reads_stdin) and has started nothing never
    began its work (2026-10-17: hours on that socket). It is reached through
    codex's own processes (its npm wrapper) and proven by its log: the end of
    its stderr file (`fds`, `tail`) is the line codex writes right before it
    reads (procs.codex_log_waits). Read again after STACK_RESAMPLE seconds;
    no sample is spent.
    """
    kids = {}
    for cpid, (ppid, _start, _cmd) in (ptable or {}).items():
        kids.setdefault(ppid, []).append(cpid)
    now = time.time() if now is None else now
    # only in a Bash tool's task: an MCP server's stdin is a claude socket too,
    # and Claude Code writes to that one
    found, seen = [], {pid}
    todo = [(c, c) for c in sorted(kids.get(pid, [])) if procs.is_tool_shell(ptable[c][2])]
    cands, others, logs = {}, {}, set()
    while todo:
        cpid, root = todo.pop()
        if cpid in seen:
            continue
        seen.add(cpid)
        _ppid, start, cmd = ptable[cpid]
        # a child that ended and was never reaped is no child it waits on (review 4)
        live = [k for k in kids.get(cpid, []) if not procs._ZOMBIE.match(ptable[k][2] or "")]
        named = procs.stdin_reader(cmd)
        if procs._is_an_agent(cmd):
            # a claude or codex the task started: its socket, its work - but a
            # `codex exec` reading its stdin never started any (2026-10-17).
            # Through codex's own processes (its npm wrapper) to it, no further
            if procs._agent_kind(cmd) == "Codex agent":
                todo += [(k, root) for k in sorted(live)
                         if procs._agent_kind(ptable[k][2]) == "Codex agent"]
            named = not live and procs.codex_reads_stdin(cmd)
            if not named:
                continue
        else:
            todo += [(k, root) for k in sorted(kids.get(cpid, []))]
        if procs._ZOMBIE.match(cmd or ""):
            continue            # ended, not reaped: it holds no fd, it reads nothing
        began = _started(start)
        if not (grace <= 0 or began is not None and now - began >= grace):
            continue
        if named:
            cands[cpid] = root
            if procs._is_an_agent(cmd):
                logs.add(cpid)
        elif not live and (only is None or cpid in only):
            # a shell or wrapper waits on its child, not on its stdin
            others[cpid] = root
    if not cands and not others:
        return []
    kept = {} if cache is None else cache.setdefault("_fd0", {})
    stacks = {} if cache is None else cache.setdefault("_stacks", {})
    key = {c: _verdict_key(pid, c, ptable[c][1], ptable[c][2]) for c in {**cands, **others}}
    # a kill samples each process it asked about; a scan, what its budget allows
    left = None if only is not None else (cache or {}).get("_sample_budget", STACK_PER_SCAN)
    # with no sample left, a program not proven yet waits: its proof is a
    # sample's first step - save, open and ps ask lsof nothing for it (review 5)
    if left is not None and left <= 0:
        others = {c: r for c, r in others.items() if key[c] in kept}
    # its fd 0 does not change while it runs, nor does the claude's end close
    # while the reader lives: asked once per (reader, claude)
    every = {**cands, **others}
    fresh = set()                   # proven by this call's own lsof
    if any(key[c] not in kept for c in every):
        sockets = (unix or stdin_sockets)(sorted(set(every) | {pid}))
        # lsof could not say: what was proven before still stands
        for c in every if sockets is not None else ():
            kept[key[c]] = [procs.stdin_from(sockets, c, pid), now]
            fresh.add(c)
        if sockets is not None and cache is not None:
            cache["_verdicts_new"] = True

    def proven(c):
        return (kept.get(key[c]) or [False])[0] is True
    on_socket = [c for c in sorted(others) if proven(c)]

    def due(c):
        said = stacks.get(key[c])
        # a stamp later than now: a clock set back (review 3)
        return said is None or not 0 <= now - said[1] < STACK_RESAMPLE
    # a codex is stuck only while its log says it waits: one that reads no
    # stdin says nothing of it, one that got past it writes on
    waiting = [c for c in sorted(logs) if proven(c) and due(c)]
    if waiting:
        listing = (fds or open_fds)(waiting)
        for c in waiting:
            said = (None if listing is None
                    else procs.codex_log_waits(listing, c, tail or _log_tail))
            if said is None and stacks.get(key[c]):
                said = stacks[key[c]][0]        # unknown, never no: the last verdict stands
            stacks[key[c]] = [said, now]
            if cache is not None:
                cache["_verdicts_new"] = True
    asked = [c for c in on_socket if due(c)]
    if asked and (left is None or left > 0):     # no sample left: not even lsof
        # fd 0 proven again before a new sample: a dup2 may have put another
        # socket there since (review 4); one this call just proved stands
        stale = [c for c in asked if c not in fresh]
        again = (unix or stdin_sockets)(sorted(set(stale) | {pid})) if stale else {}
        listing = (fds or open_fds)(asked)
        for c in asked:
            if c in stale and again is not None and not procs.stdin_from(again, c, pid):
                kept[key[c]] = [False, now]
                said = False        # its stdin is no longer the claude's socket
            elif (c in stale and again is None) or listing is None:
                said = None         # lsof could not say: unknown, never no (review 3)
            elif not procs.only_stdin_can_block(listing, c):
                said = False        # a read that could be on another fd is not its stdin's
            elif left is None or left > 0:
                said = (stack or stack_sample)(c)
                left = None if left is None else left - 1
            else:
                continue            # no sample left this scan: due on the next
            if said is None and stacks.get(key[c]):
                said = stacks[key[c]][0]        # unknown, never no: the last verdict stands
            stacks[key[c]] = [said, now]
            if cache is not None:
                cache["_verdicts_new"] = True
    if left is not None and cache is not None and "_sample_budget" in cache:
        cache["_sample_budget"] = left
    for c in sorted(every):
        if proven(c) and ((c in cands and c not in logs)
                          or (stacks.get(key[c]) or (None,))[0] is True):
            found.append({"pid": c, "tasks": [], "kind": "reader",
                          "program": procs.reader_name(ptable[c][2], (names or {}).get(c)),
                          "root": every[c], "start": ptable[c][1]})
    # what this scan found stays: it is the newest
    _newest(kept)
    _newest(stacks)
    return found


MCP_FILE_MAX = 32 * 1024 * 1024    # .claude.json was 311 KB on 2026-11-24
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_PYTHON = re.compile(r"python[\d.]*\Z", re.I)
_NPX_YES = {"-y", "--yes"}


def _server_line(cmd):
    """A command line as a config and ps both say it: its program by name only
    (`/opt/homebrew/bin/node x` is `node x`), any python as `python` (a
    framework one runs as .../Python.app/Contents/MacOS/Python), `npx -y X` as
    the `npm exec X` it runs as, and `uv tool uvx X` as `uvx X` (measured
    2026-11-24)."""
    words = (cmd or "").split()
    if not words:
        return ""
    words[0] = os.path.basename(words[0])
    if _PYTHON.match(words[0]):
        words[0] = "python"
    if words[0] == "npx":
        rest = words[1:]
        while rest and rest[0] in _NPX_YES:
            rest = rest[1:]
        words = ["npm", "exec"] + rest
    if words[:3] == ["uv", "tool", "uvx"]:
        words = words[2:]
    return " ".join(words)


def work_descendants(ps_output, pid, servers=()):
    """How many non-infrastructure processes this session has running under it.

    Zero means the session has stopped: nothing is in flight, so it will not move
    again without you. Non-zero means it is waiting on a machine, not on a human.
    An MCP server is a direct child of the claude - by its name, or by a command
    line in `servers` (mcp_server_commands) - and what it starts is its own: the
    Chrome that chrome-devtools-mcp runs is not work (measured 2026-11-23), nor
    is the claude's own keep-awake `caffeinate -i -t N`, nor its own file watcher
    (`git fsmonitor--daemon run`). The same command under a Bash command's shell
    is work.
    """
    if not pid:
        return 0
    kids = {}
    for cpid, ppid, cmd in procs.ps_rows(ps_output):
        try:
            kids.setdefault(ppid, []).append((int(cpid), cmd))
        except (TypeError, ValueError):
            continue
    known = {_server_line(s) for s in servers}
    count, stack, seen = 0, [int(pid)], {int(pid)}
    while stack:
        parent = stack.pop()
        for cpid, cmd in kids.get(parent, []):
            if cpid in seen:
                continue
            seen.add(cpid)
            line = _server_line(cmd)
            # a Bash command's shell holds the command's text, which may name
            # "mcp" (cd .../ccwho-mcp-not-work && make): never a server by name
            # (review 1)
            # nor is the claude's own keep-awake work: it can outlive the turn
            # (measured 2026-11-24); nor its own file watcher, which lives as long
            # as it does (measured 2026-12-30)
            if parent == int(pid) and (line in known or procs.keeps_awake(cmd)
                                       or procs.watches_files(cmd) or (
                    _INFRA.search(cmd) and line.split(" ", 1)[0] not in _SHELLS)):
                continue
            stack.append(cpid)
            if not _INFRA.search(cmd):
                count += 1
    return count


def claude_json_path(config_dir):
    """Where a claude keeps its .claude.json: in its CLAUDE_CONFIG_DIR, or in
    the home folder for the default one."""
    return (os.path.join(config_dir, ".claude.json") if config_dir
            else os.path.expanduser("~/.claude.json"))


def _json_doc(path, cache):
    """A JSON file's content, or None. Kept in `cache` until its mtime or size
    changes: .claude.json is read for each session on each scan."""
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    docs = cache.setdefault("_mcp_docs", {}) if cache is not None else {}
    held = docs.get(path)
    if held and held[0] == stamp:
        return held[1]
    # a FIFO given as --mcp-config never blocks the scan, nor a file nested
    # deep enough to exhaust the parser crashes it (review 1)
    try:
        data = _read_small_file(path, limit=MCP_FILE_MAX, follow=True)
        doc = json.loads(data) if data is not None else None
    except (OSError, ValueError, RecursionError):
        doc = None
    docs[path] = (stamp, doc)
    return doc


def _stdio_commands(doc):
    """`command args...` of each stdio server in a {"mcpServers": {...}} block."""
    block = doc.get("mcpServers") if isinstance(doc, dict) else None
    out = set()
    for entry in (block.values() if isinstance(block, dict) else ()):
        command = entry.get("command") if isinstance(entry, dict) else None
        if not isinstance(command, str) or not command.strip():
            continue
        args = entry.get("args")
        args = [a for a in args if isinstance(a, str)] if isinstance(args, list) else []
        out.add(" ".join([command] + args))
    return out


def _mcp_config_args(claude_cmd):
    """The files after --mcp-config on a claude's command line: one or more,
    up to the next flag. A JSON text there is split by ps and is not read."""
    words, out, taking = (claude_cmd or "").split(), [], False
    for w in words:
        if w.startswith("--mcp-config="):
            out.append(w.split("=", 1)[1])
            taking = False
        elif w == "--mcp-config":
            taking = True
        elif taking and not w.startswith("-"):
            out.append(w)
        else:
            taking = False
    return [w for w in out if w and not w.startswith("{")]


def mcp_server_commands(claude_cmd, cwd, claude_json, cache=None):
    """The command lines of the stdio MCP servers a claude starts, from the
    places it reads them: its --mcp-config files, the project's .mcp.json, and
    its .claude.json (user scope, and the entry for its project). Not plugins'
    servers. A file that cannot be read gives nothing."""
    if not claude_cmd:
        return set()
    out = set()
    for path in _mcp_config_args(claude_cmd):
        if cwd and not os.path.isabs(path):
            path = os.path.join(cwd, path)
        out |= _stdio_commands(_json_doc(path, cache))
    if cwd:
        out |= _stdio_commands(_json_doc(os.path.join(cwd, ".mcp.json"), cache))
    doc = _json_doc(claude_json, cache)
    if isinstance(doc, dict):
        out |= _stdio_commands(doc)
        projects = doc.get("projects")
        if cwd and isinstance(projects, dict):
            out |= _stdio_commands(projects.get(cwd))
    return out


def sort_key(row):
    """Rank first, then most-recent-first so a fresh ask surfaces above parked ones."""
    key = row.get("attention") or row.get("status")
    ts = row.get("ts")
    return (_RANK.get(key, _UNKNOWN_RANK), -(ts if ts is not None else 0),
            row.get("project", ""), row.get("name", ""))


def age(started_ms, now=None):
    # `not started_ms` would swallow epoch 0, which is a valid timestamp.
    if started_ms is None or not isinstance(started_ms, (int, float)):
        return "?"
    now = int(time.time() * 1000) if now is None else now
    mins = max(0, (now - started_ms) // 60000)
    if mins < 60:
        return f"{mins}m"
    if mins < 1440:
        return f"{mins // 60}h"
    return f"{mins // 1440}d"


def truncate(s, width):
    s = s or ""
    return s if len(s) <= width else s[: max(0, width - 1)] + "…"


def _printable(value):
    # a newline in a name or a title would paint a third line into a row of two
    return "".join(c if c.isprintable() else " " for c in str(value or "")).strip()


def session_handle(row):
    """The session's name: the address another session sends a message to
    (`ccwho-d8`). Its project when it has none."""
    handle = _printable(row.get("name"))
    project = _printable(row.get("project"))
    return handle if handle not in ("", "?") else (project or "?")


def renamed(row, handle):
    """The project, when the name does not already say it: an auto-name is the
    project and a dash; a renamed one (`rewrite-the-rates-table`) is not."""
    project = _printable(row.get("project"))
    project = "" if project == "?" else project
    return project if (project and handle != project
                       and not handle.startswith(project + "-")) else ""


def pick_lines(rows):
    """The sessions a query matched, one line each, their columns in line."""
    w = max((len(session_handle(r)) for r in rows), default=0)
    return [pick_line(r, w) for r in rows]


def pick_line(row, w=0):
    """One session in the list a query matched, with every name it is known by."""
    handle = session_handle(row)
    return (f"{handle:<{w}}  {brief.short_id(row.get('sessionId', '')):<4}  "
            f"{short_tty(row.get('tty', '')) or '-':<5}  "
            f"{row.get('title') or renamed(row, handle)}").rstrip()


# ------------------------------------------------------------------ disk reads

def all_roots(cache=None):
    """The known config roots, plus the dirs running sessions named for
    themselves on the last scan - kept in the caller's cache by collect(),
    because an isolated session's transcript lives under ITS dir."""
    extra = (cache or {}).get("_extra_roots", [])
    return procs.config_dirs(extra, ccwho_index.config_roots())


def transcript_path(session_id, roots=None):
    """Where this session's transcript lives, in ANY config root.

    Not every session runs under the login in ~/.claude: some use a
    CLAUDE_CODE_OAUTH_TOKEN, and CLAUDE_CONFIG_DIR moves a session's whole
    directory. ccwho never logs in - it reads files - so a hard-coded path was
    the one thing that could tie it to a single login. (index.config_roots lists
    them: $CLAUDE_CONFIG_DIR, ~/.claude, and anything in ~/.ccwho/roots.)
    """
    if not session_id:
        return None
    for root in roots or ccwho_index.config_roots():
        hits = glob.glob(os.path.join(glob.escape(root), "projects", "*",
                                      f"{glob.escape(session_id)}.jsonl"))
        if hits:
            return hits[0]
    return None


TAIL_BYTES = 1024 * 1024


def read_windows(session_id, tail_bytes=TAIL_BYTES, head_lines=400, cache=None):
    """Head and tail of a transcript as PARSED records, plus its mtime.

    `cache` is owned by the runner (it survives hot reload) and keyed on
    sessionId, holding (mtime, size). An unchanged transcript is not re-read or
    re-parsed - which is most of them, most ticks.
    """
    path = transcript_path(session_id, roots=all_roots(cache))
    if not path:
        return [], [], None
    try:
        st = os.stat(path)
    except OSError:
        return [], [], None
    if cache is not None:
        hit = cache.get(session_id)
        if cache_valid(hit, st.st_mtime, st.st_size):
            return hit["head"], hit["tail"], hit["mtime"]
    try:
        head = []
        with open(path, "r", errors="ignore") as fh:
            for _ in range(head_lines):
                line = fh.readline()
                if not line:
                    break
                head.append(line)
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail_bytes))
            tail = fh.read().decode("utf-8", "ignore").splitlines()[1:]
        head, tail = as_records(head), as_records(tail)
        if cache is not None:
            cache[session_id] = {"mtime": st.st_mtime, "size": st.st_size,
                                 "head": head, "tail": tail}
        return head, tail, st.st_mtime
    except OSError:
        return [], [], None


def topic_for(session_id, tail_bytes=4 * 1024 * 1024, head_lines=400):
    """Head+tail read only. Transcripts reach hundreds of MB; never read the whole file."""
    path = transcript_path(session_id)
    if not path:
        return {"first": "", "last": ""}
    try:
        head = []
        with open(path, "r", errors="ignore") as fh:
            for _ in range(head_lines):
                line = fh.readline()
                if not line:
                    break
                head.append(line)
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail_bytes))
            tail = fh.read().decode("utf-8", "ignore").splitlines()[1:]
    except OSError:
        return {"first": "", "last": ""}
    first = extract_topic(head, strict=True)["first"] or extract_topic(head)["first"]
    # Tail first, then head, then anything at all - never print harness noise as a topic.
    last = (extract_topic(tail, strict=True)["last"]
            or extract_topic(head, strict=True)["last"]
            or first
            or extract_topic(tail)["last"])
    return {"first": first, "last": last}


def parse_tty_map(ps_output):
    """pid -> controlling terminal. `??` means no terminal, so it is omitted."""
    out = {}
    for line in (ps_output or "").splitlines():
        f = line.strip().split()
        if len(f) < 2 or not f[0].isdigit():
            continue
        if f[1] in ("??", "?", "-"):
            continue
        out[int(f[0])] = f[1]
    return out


# A jump target is a tty like s032 or a bare pid. Nothing else is accepted, so a
# crafted URL cannot smuggle anything into the handler.
_JUMP_TARGET = re.compile(r"^[A-Za-z]?[0-9]{1,8}\Z")


def visible_len(text):
    """Length as rendered: escape sequences occupy no columns."""
    return len(_ANSI.sub("", text or ""))


def osc8(label, url, enabled=True):
    """Wrap a label as an OSC 8 hyperlink. iTerm2 renders it clickable."""
    if not enabled or not url:
        return label
    return f"\033]8;;{url}\033\\{label}\033]8;;\033\\"


def jump_url(row):
    target = short_tty(row.get("tty", "")) or (str(row.get("pid")) if row.get("pid") else "")
    return f"ccwho://jump/{target}" if target else ""


# A link names a session by its UUID. (It had the same name as the looser
# _SESSION_ID further down, which replaced it: links accepted any id-shaped text.)
_LINK_SESSION_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
                              r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")


def open_url(entry):
    """ccwho://open/<sessionId> - "get me to this session", verb decided on click.

    Deliberately NOT ccwho://jump/: a jump names a window, and the restore list is
    read after a reboot, when no window exists. The id is validated here so a
    manifest can never talk the handler into a shell argument of its choosing.
    """
    sid = str((entry or {}).get("sessionId", "") or "")
    return "ccwho://open/" + sid if _LINK_SESSION_ID.match(sid) else ""


def parse_ccwho_url(url):
    """(verb, target) for a ccwho:// URL we understand, else ("", "").

    One dispatcher for every verb, so the registered handler never has to learn a
    new one - it forwards the whole URL and this decides. Both targets are pattern
    validated: the URL arrives from LaunchServices, which anyone can call.
    """
    if not isinstance(url, str):
        return ("", "")
    for verb, pattern in (("open", _LINK_SESSION_ID), ("jump", _JUMP_TARGET)):
        prefix = "ccwho://%s/" % verb
        if url.startswith(prefix):
            target = url[len(prefix):].strip().rstrip("/")
            return (verb, target) if pattern.match(target) else ("", "")
    return ("", "")


def daemon_short(session_id):
    """The id `claude attach` knows a job by: the first eight hex of the session.

    `claude agents --json` reports it as `id`, and on every job measured it is
    the session id's prefix. Given the full session id, claude 2.1.280 says
    "No job matching" - about a session that is running fine.
    """
    return (session_id or "")[:8]


def attach_command(session_id, config_dir=None):
    """Put a running background session in a terminal.

    `claude attach <id>`: "Open the background session in this terminal." The
    session feed marks these `kind: background` - on a live fleet of fifteen,
    fourteen interactive and one background.

    `claude attach` looks in the config dir it runs under, so a session found in
    another dir is attached there: under the default one it is `No job matching`.
    """
    if not session_id:
        return ""
    cmd = f"claude attach {shlex.quote(daemon_short(session_id))}"
    if config_dir:
        cmd = f"CLAUDE_CONFIG_DIR={shlex.quote(config_dir)} {cmd}"
    return cmd


def is_attach_to(command, session_id, sessions=None):
    """Is this `claude attach` for this session, by its short id, its full one
    or its name (attach_target)?"""
    if not session_id:
        return False
    ids = "|".join(re.escape(i) for i in {session_id, daemon_short(session_id)})
    if re.search(r"\battach\s+(%s)(\s|$)" % ids, command or ""):
        return True
    return bool(sessions) and attach_target(command, sessions) == session_id


def attach_target(command, sessions):
    """The session a `claude attach <name>` shows, or "".

    `claude attach <id|name>`: "Part of the session name works in place of the
    id." Measured on claude: any case works, and only a background session is
    found - `attach webshop-` says "No session matching" while interactive
    sessions have that name. All of a name wins over a part of another. A part
    that two names share is no one's: which one attach opened is not known.
    ps shows `claude attach "my ci"` without its quotes.
    """
    parts = (command or "").split()
    if len(parts) < 3 or os.path.basename(parts[0]) != "claude" or parts[1] != "attach":
        return ""
    arg = " ".join(parts[2:]).casefold()
    bg = [s for s in sessions or () if s.get("kind") == "background" and s.get("sessionId")]
    found = ([s for s in bg if (s.get("name") or "").casefold() == arg]
             or [s for s in bg if arg in (s.get("name") or "").casefold()])
    return found[0]["sessionId"] if len(found) == 1 else ""


def resolve_open(session_id, live_rows, entries, source_ok=True):
    """What a click on an open-link should DO, decided against the world right now.

    ("jump", tty)             it is running and has a window - focus it.
    ("attach", cmd)           it is running with no window we can find - a background
                              session. `claude attach <id>` opens it in a terminal.
                              NOT a resume: "I cannot see a window" is not "it is not
                              running", and resuming a live session forks the
                              conversation into two processes writing one transcript.
    ("program", why)          a program runs it, with no window - nothing to open.
    ("resume", cmd)           it is not running - reopen it.
    ("held", why)             not running, and ccwho does not know what starts it
                              on its own account (held_note) - nothing is typed.
    ("unknown", why)          we could not read the live fleet at all. An empty list
                              from a failed read looks exactly like "nothing is
                              running"; every caller that can launch must be told
                              the difference. Nothing is opened on a guess.
    ("missing", "")           neither the live fleet nor the manifest has heard of it.

    Every caller that can start `claude --resume` - `open`, the url handler,
    `restore --open` - goes through here, so the guard is written once.
    """
    if not source_ok:
        return ("unknown", "cannot read the live session list")
    for r in live_rows or []:
        if r.get("kind") == "codex":
            if r.get("sessionId") == session_id:
                if r.get("tty"):
                    return ("jump", short_tty(r["tty"]))
                if r.get("attention") == "program":
                    return ("program", "a program runs it")
                if r.get("elsewhere") or r.get("unsure"):
                    return ("program", "it is open in another app" if r.get("elsewhere") else
                            f"it may be open: a codex runs in a terminal. If that is not it: codex resume {session_id}")
            continue                # only Codex's server has it, which outlives its terminal
        # a terminal that parked a job shows it: the row that answers for it
        # (parked_terminals) lists it in `parked`
        if r.get("sessionId") == session_id or session_id in (r.get("parked") or []):
            tty = short_tty(r.get("tty", ""))
            if tty:
                return ("jump", tty)
            # A program runs it, and was never a job the daemon can attach: a
            # window on it would fail, or take it from the program
            if is_program(r):
                return ("program", no_window_note(r))
            # Running, with no window we can find - which is a session to OPEN,
            # not one to reopen. `claude attach` puts a running session in a
            # terminal; `claude --resume` would start a second process on a
            # live transcript.
            return ("attach", attach_command(r.get("sessionId") or session_id,
                                             r.get("configDir")))
    for e_ in entries or []:
        if e_.get("sessionId") == session_id:
            cmd = restore_command(e_)
            if cmd:
                return ("resume", cmd)
            if why := held_note(e_, way=True):
                return ("held", why)
    return ("missing", "")


def short_tty(tty):
    """ttys032 -> s032. Short enough for a column, still unambiguous."""
    t = (tty or "").rsplit("/", 1)[-1]
    return t[3:] if t.startswith("tty") and len(t) > 3 else t


def match_rows(rows, query):
    """Rows matching ANY name a session answers to.

    A session has five: the tab title, a short id, the full session id, the
    message name (`webshop-c5`) and a tty or pid. Whichever one you remember has
    to be the one that works - and `show` prints short ids in its own ambiguity
    list, which used to match nothing at all when typed back in.

    An id is matched as a PREFIX, like a git short sha, so two sessions sharing
    four hex stay ambiguous and are listed rather than guessed between.
    """
    q = (query or "").strip().lower()
    if not q:
        return []
    hits = []
    for r in rows:
        sid = (r.get("sessionId") or "").lower()
        tty = r.get("tty", "")
        if q == str(r.get("pid")) or q in (tty, short_tty(tty)) or (tty and short_tty(q) == short_tty(tty)):
            hits.append(r)
        elif sid and sid.startswith(q):
            hits.append(r)
        elif any(p.lower().startswith(q) for p in r.get("parked") or []):
            hits.append(r)          # the terminal that parked it shows it
        elif q in (r.get("name") or "").lower():
            hits.append(r)
        elif q in (r.get("tab_title") or "").lower():
            hits.append(r)          # the name on the tab is the one you can see
        elif q in (r.get("title") or "").lower() or q in (r.get("project") or "").lower():
            hits.append(r)
    return hits


def match_purpose(rows, query):
    """The rows whose purpose holds `query` - for a listing only (`ls`): what a
    session wrote about itself never chooses what `kill` or `open` acts on, so
    match_rows does not read it."""
    q = (query or "").strip().lower()
    return [r for r in rows or [] if q and q in str(r.get("purpose") or "").lower()]


SHORT_ID = 4        # the start of an id that names a session: four hex, as `ls` shows it

NAME_RULES = {"id": "its id", "name": "its name", "prefix": "the start of its id",
              "tty": "its tty", "pid": "its pid"}


def named_by(rows, word):
    """The rows `word` names by one of a session's own names, as [(row, rule)]:
    its full id (or a parked terminal's), its exact name, the start of its id
    (SHORT_ID or more), its tty, its pid - a row by its first rule. A word that
    names one row is that session in every command (D12, D16); one that names
    several is no choice of ours, and none is a search (match_rows)."""
    w = (word or "").strip().lower()
    if not w:
        return []
    out = []
    for r in rows or []:
        ids = [str(s).lower() for s in answers_for(r) if s]
        tty = str(r.get("tty") or "").lower()
        rule = ("id" if w in ids else
                "name" if w == str(r.get("name") or "").lower() else
                "prefix" if len(w) >= SHORT_ID and any(i.startswith(w) for i in ids) else
                "tty" if tty and short_tty(w) == short_tty(tty) else
                "pid" if r.get("pid") is not None and w == str(r.get("pid")) else None)
        if rule:
            out.append((r, rule))
    return out


def unique_id(row, rows):
    """The shortest start of `row`'s id that names it alone among `rows` - what
    a refusal tells the reader to type - with a letter in it: `kill` and `stop`
    read digits as a pid. The whole id when no start does."""
    sid = str(row.get("sessionId") or "")
    for n in range(SHORT_ID, len(sid) + 1):
        if (re.search(r"[a-z]", sid[:n], re.I)
                and [r for r, _ in named_by(rows, sid[:n])] == [row]):
            return sid[:n]
    return sid


def match_terminal(rows, target):
    """The rows on that tty, or with that pid - and nothing else. A ccwho://jump
    link names a terminal, and any app can send one: a title word or an id's
    start is not what it named."""
    t = (target or "").strip().lower()
    return [r for r in rows or [] if t and (
        t == str(r.get("pid")) or (r.get("tty") and short_tty(t) == short_tty(r["tty"].lower())))]


# ------------------------------------------------------------ process tables

def _ps(args, env=None):
    """ps's output - waited for 20 s at most - or None when it could not be
    run or did not exit cleanly: one killed part way may have printed part of
    the table, and a process missing from it is not gone (nor a pane idle)."""
    try:
        r = subprocess.run(["ps", *args], capture_output=True, text=True, errors="replace",
                           timeout=20, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


_SHELLS = {"sh", "bash", "zsh", "fish", "ksh", "tcsh", "csh", "dash", "nu", "xonsh"}


def idle_ttys(ps_output):
    """The terminals where nothing runs but a shell at its prompt.

    From `ps -eo pid,tty,command`. Measured on an iTerm2 pane: `/usr/bin/login
    -fpl ...` and `-zsh`, nothing else. A shell with arguments is running a
    script, and anything else is a program the person is using - a restore
    writes its command only where it cannot land in either.
    """
    busy, seen = set(), set()
    for line in (ps_output or "").splitlines():
        f = line.split(None, 2)
        if len(f) < 3 or not f[0].isdigit() or f[1] in ("??", "?", "-"):
            continue
        tty, argv = f[1], f[2].split()
        seen.add(tty)
        head = os.path.basename(argv[0]).lstrip("-")
        if head == "login" or (head in _SHELLS and len(argv) == 1):
            continue
        busy.add(tty)
    return seen - busy


tty_names = terms.tty_names


def _ps_named(columns, names=None):
    """ps's table with the terminal's name in the second column, the way the
    `tty` column gives it - from `tdev`. ps names each terminal in /dev for the
    `tty` column: measured 2026-11-25 on 1,233 processes, 0.5 s of kernel time
    a table against 0.04 s for the number, and the list read one every scan.

    /dev is read after ps: a terminal that ps saw is still there unless it
    closed since, and one that /dev does not name is "??", as ps says it."""
    out = _ps(["-eo", "pid,tdev," + columns])
    if out is None:
        return None
    names = tty_names() if names is None else names
    lines = []
    for n, line in enumerate(out.splitlines()):
        f = line.split(None, 2)
        if n == 0 and len(f) > 1:
            f[1] = "TTY"
        elif len(f) > 1 and f[0].isdigit():
            f[1] = names.get(f[1], "??")
        lines.append(" ".join(f))
    return "\n".join(lines) + "\n"


def idle_snapshot(names=None):
    out = _ps_named("command", names)
    return set() if out is None else idle_ttys(out)


def tty_snapshot(names=None):
    # the executable last: it may hold spaces ("Application Support")
    return _ps_named("uid,ucomm", names) or ""


def ps_snapshot():
    return _ps(["-eo", "pid,ppid,command"]) or ""


# Where the tools ccwho shells out to actually live. A process with no login
# shell - a launchd job, or a window opened by a global hotkey, because iTerm2
# itself was started by the Dock - has PATH=/usr/bin:/bin:/usr/sbin:/sbin, and
# none of these are in it. The symptom is never "command not found": it is an
# empty fleet, or a window that closes before you can read why.
TOOL_PLACES = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin",
               "~/.cargo/bin", "~/bin")


def find_tool(name):
    """A tool's full path: PATH first, then where it installs itself. "" when
    it is not on this machine at all."""
    found = shutil.which(name)
    if found:
        return found
    for place in TOOL_PLACES:
        candidate = os.path.join(os.path.expanduser(place), name)
        if os.path.exists(candidate):
            return candidate
    return ""


def ps_table():
    """pid -> (start, command) for every process, the start in the exact text a
    session file stores as procStart. The C locale and UTC are what make them
    comparable: a local, localised `ps` prints "Tue 22 Sep 14:45:15"."""
    text = _ps(["-axo", "pid=,lstart=,comm="], env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    return {} if text is None else procs.parse_ps_table(text)


def read_procargs(pid):
    """The allowlisted environment of one of our own processes, or None.

    The kernel hands back the whole environment - tokens included - and it goes
    straight into procs.parse_procargs, which keeps the named keys and nothing
    else. Nothing else here looks at the buffer.
    """
    return procs.parse_procargs(procargs_buffer(pid))


def read_auth(pid):
    """Which account a claude process spends (procs.parse_auth), or None.

    The same buffer as read_procargs, handed straight to procs.parse_auth, which
    keeps the token's fingerprint and the config dir and nothing else (#28)."""
    return procs.parse_auth(procargs_buffer(pid))


def read_iterm_pane(pid):
    """The iTerm2 pane a process runs in (procs.parse_iterm_pane): "" when its
    environment names none, None if unreadable. The same buffer, handed
    straight to the parse, which keeps the pane's id and nothing else."""
    return procs.parse_iterm_pane(procargs_buffer(pid))


procargs_buffer = terms.procargs_buffer


SESSION_FILE_MAX = 64 * 1024        # a session file is a few hundred bytes


def _read_small_file(path, limit=SESSION_FILE_MAX, follow=False):
    """The bytes of a small regular file, or None. One open that does not block
    on a FIFO - nor follow a symlink, unless `follow` - and every check made on
    THAT handle - checking a path and then opening it again leaves room for the
    file to be swapped."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        data = os.read(fd, limit + 1)
        return None if len(data) > limit else data
    finally:
        os.close(fd)


def _read_session_file(path):
    """A session file's object, or None if it cannot be used. A file caught while
    Claude Code writes it parses on the second look; one that never parses - or
    nests deep enough to exhaust the parser - is a real problem."""
    for _attempt in (1, 2):
        data = _read_small_file(path)
        if data is None:
            return None
        try:
            return json.loads(data)
        except (ValueError, RecursionError):
            continue
    return None


def read_session_files(dirs, default=None, live=None):
    """Every usable `<dir>/sessions/*.json`, each tagged with its `configDir`; and
    how many could not be used. `live`: the pids of the claudes running now -
    Claude Code names a file by its pid, so an unusable one counts only while
    its claude runs: one a claude that ended left behind would make every
    `ccwho ls` exit 4, and a rerun would never help.

    The dirs are named by other processes, so a scan must finish whatever is in
    them: only small regular files are read (see _read_small_file), glob
    characters in a dir name are literal, and an entry that is not what Claude
    Code writes (procs.entry_problem) counts as unusable.
    """
    entries, bad = [], 0
    for d in dirs:
        for path in glob.glob(os.path.join(glob.escape(d), "sessions", "*.json")):
            try:
                data = _read_session_file(path)
            except OSError:                 # a symlink (ELOOP), gone, unreadable
                data = None
            if data is None or procs.entry_problem(data):
                stem = os.path.basename(path)[:-len(".json")]
                if live is None or (stem.isascii() and stem.isdigit() and int(stem) in live):
                    bad += 1
                continue
            # the default dir stays unnamed: its sessions run with
            # CLAUDE_CONFIG_DIR unset, and setting it can move the login
            entries.append(dict(data, configDir="" if d == default else d))
    return entries, bad


def config_dirs_now(table=None):
    """Every config dir: the known roots, and any a running claude names."""
    table = ps_table() if table is None else table
    own = []
    for pid in procs.claude_pids(table):
        env = read_procargs(pid) or {}
        own.append(env.get("CLAUDE_CONFIG_DIR", ""))
    return procs.config_dirs(own, ccwho_index.config_roots())


def live_file_sessions(table=None):
    """Live sessions from every config dir, as `claude agents --json` rows; and
    how many session files could not be read (for `ccwho doctor`), None if `ps` gave
    no answer: a file counts only when its process is there, so no file can be told.

    `claude agents --json` only answers for the config dir it runs under, and
    pointed at another one it WRITES into it. So: each running claude process
    names its own CLAUDE_CONFIG_DIR, and each dir keeps a small file per session.
    """
    table = ps_table() if table is None else table
    if not table:
        return [], None
    dirs = config_dirs_now(table)
    entries, bad = read_session_files(dirs, default=os.path.expanduser("~/.claude"),
                                      live=set(procs.claude_pids(table)))
    return procs.live_session_files(entries, procs.claude_starts(table)), bad


def listen_ports():
    """pid -> listening TCP ports, or None when lsof could not be asked. None and
    {} are different answers, as with agents_json: "ports unknown" is not "no
    ports", and a view that says nobody holds :3000 had better have looked."""
    try:
        done = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"],
                              capture_output=True, text=True, errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof exits 1 both when nothing matched and on real errors; only the first
    # comes with nothing on stderr
    if done.returncode not in (0, 1) or (done.returncode == 1 and
                                         (done.stderr or "").strip()):
        return None
    return procs.parse_lsof_listen(done.stdout)


def proc_marks(table, cache=None):
    """pid -> the session mark in its environment, from ps_table()'s
    pid -> (start, command); None for one that was read and names no session,
    absent for one that could not be read. An environment is fixed at exec, so each
    (pid, start, command) is read once and kept in the caller's cache: a reused
    pid has another start, and an exec keeps pid and start but not the command.
    A read that failed is not remembered - it is tried again next scan."""
    cache = {} if cache is None else cache
    known = cache.get("_marks", {})
    now, out = {}, {}
    for pid, (start, command) in (table or {}).items():
        key = (pid, start, command)
        if key in known:
            mark = known[key]
        else:
            env = read_procargs(pid)
            if env is None:
                continue
            mark = procs.mark_of(env)
        now[key] = mark
        out[pid] = mark
    cache["_marks"] = now
    return out


def _lsof(args, env=None):
    """lsof's text, or None when it could not be asked. lsof exits 1 with
    nothing on stderr when nothing matched; exit 1 with an error, any other
    exit, or a timeout is None. Another user's processes are simply not listed
    (the whole-machine read still exits 0): "not read", as kill_plan wants."""
    exe = find_tool("lsof") or "/usr/sbin/lsof"
    try:
        done = subprocess.run([exe] + args, capture_output=True, text=True,
                              errors="replace", timeout=20, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0 or (done.returncode == 1 and not (done.stderr or "").strip()):
        return done.stdout
    return None


CODEX_LOCK_TTL = 30.0  # seconds lsof's answer is kept while the lock files stay the same


def _forget_closed_threads(cache, home, held):
    """Drop what was kept per thread under `home` that no lock holds now: its
    rollout path, its missed transcript, its state read - a list stays open for
    days (item 4, 2026-10-01). A held lock with no transcript keeps its miss,
    or it is looked for again every scan."""
    paths = {cache.get(f"_codex_rollout:{home}:{t}") for t in held}
    for key in list(cache):
        if key.startswith((f"_codex_rollout:{home}:", f"_codex_miss:{home}:")):
            if key.rsplit(":", 1)[1] not in held:
                del cache[key]
        elif key.startswith("_codex_turn:"):
            path = key[len("_codex_turn:"):]
            if path.startswith(os.path.join(home, "")) and path not in paths:
                del cache[key]


def codex_threads(home, lsof=None, cache=None, clock=None):
    """The Codex threads open now, under the CODEX_HOME `home`: [{"thread",
    "name", "cwd", "host_pid", "originator", "source"}] - or None when lsof
    could not be asked ("not known" is never "none open"). A thread is open
    while a process holds its lock file (procs.parse_lsof_locks); that process
    serves it (measured: the ChatGPT app's codex serves the threads typed in VS
    Code too - `source` says where it was typed). Its name is the newest in
    session_index.jsonl; its folder, host and source come from its transcript's
    FIRST line (session_meta) only - the rest is what was said, and is never
    read. A lock with no transcript is no row: each thread came with such a
    second lock, taken in the same second - Codex's own (measured 2026-09-29).
    Only this CODEX_HOME is read: ccwho's own, else ~/.codex (codex_home)."""
    # lsof escapes the bytes of a non-ASCII path in a C locale (and ccwho may
    # start without a UTF-8 one): the paths it names must match those asked
    lsof = lsof or (lambda args: _lsof(args, env=dict(os.environ, LC_ALL="en_US.UTF-8")))
    cache = {} if cache is None else cache
    clock = clock or time.monotonic
    # lsof names files by their resolved path: a symlinked or relative home too
    lock_dir = os.path.realpath(os.path.join(home, "thread-writer-locks"))

    def listed():
        try:
            return sorted(f for f in os.listdir(lock_dir)
                          if f.endswith(".lock") and procs._UUID.fullmatch(f[:-len(".lock")]))
        except OSError:
            return []
    locks = listed()
    if not locks:
        _forget_closed_threads(cache, home, set())
        cache[f"_codex_watch:{home}"] = []      # no row: no rollout to watch
        return []
    # lsof reads every process's files: 0.5 s here in any form (measured
    # 2026-09-29). Its answer is kept for a TTL while the lock files are the
    # same - a new thread's lock is a new file, so it shows at once; a thread
    # closed shows open for up to the TTL, and nothing is killed on it (D17)
    key, now = f"_codex_locks:{lock_dir}", clock()
    kept = cache.get(key)
    if kept and kept[0] == locks and now - kept[1] < CODEX_LOCK_TTL:
        held = kept[2]
    else:
        text = lsof(["-nP", "-Fpn", "--"] + [os.path.join(lock_dir, f) for f in locks])
        if text is None and listed() != locks:
            # a thread closed between the listing and lsof ("status error"):
            # list again and ask once more
            locks = listed()
            if not locks:
                _forget_closed_threads(cache, home, set())
                cache[f"_codex_watch:{home}"] = []
                return []
            text = lsof(["-nP", "-Fpn", "--"] + [os.path.join(lock_dir, f) for f in locks])
        asked = {os.path.join(lock_dir, f) for f in locks}
        if text is None or any(line.startswith("n") and line[1:] not in asked
                               for line in text.splitlines()):
            # failed, or it named a file another way than it was asked (lsof
            # escapes bytes it cannot print): not known - never "none open"
            cache.pop(key, None)        # not known is never kept
            return None
        held = procs.parse_lsof_locks(text, lock_dir)
        cache[key] = (locks, now, held)
    names = {}
    try:
        with open(os.path.join(home, "session_index.jsonl"), errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"] in held:
                    names[e["id"]] = e.get("thread_name") if isinstance(
                        e.get("thread_name"), str) else ""
    except OSError:
        pass
    out = []
    for thread in sorted(held):
        meta = _codex_meta(home, thread, cache, now)
        if meta is None:
            continue                    # no transcript: not a thread you can see
        if isinstance(meta.get("source"), dict) or meta.get("agent_path"):
            continue                    # a subagent's thread: its parent is the row
        def text(v):
            # plain printable text, as every other row: a name can hold escapes,
            # and Codex writes an object `source` for a subagent
            return procs.printable(v) if isinstance(v, str) else ""
        # its state, from its transcript's end (D19)
        turn = codex_turn(cache.get(f"_codex_rollout:{home}:{thread}") or "", cache)
        out.append({"thread": thread, "name": text(names.get(thread, "")),
                    "cwd": text(meta.get("cwd")), "host_pid": held[thread],
                    "originator": text(meta.get("originator")),
                    "source": text(meta.get("source")),
                    "turn": turn["turn"], "ask": text(turn["ask"]), "ts": turn["ts"],
                    "pending_tool": turn["pending_tool"], "mtime": turn["mtime"]})
    _forget_closed_threads(cache, home, set(held))
    # the rows' rollouts, for the list's quick check (watch_digest)
    cache[f"_codex_watch:{home}"] = [cache[f"_codex_rollout:{home}:{t['thread']}"] for t in out
                                     if cache.get(f"_codex_rollout:{home}:{t['thread']}")]
    return out


CODEX_TAIL = 256 * 1024   # bytes of a transcript's end read for its state
CODEX_QUIET = 120          # seconds a turn in progress may write nothing and still be busy


_TOOL_CALLS = ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call")
_TOOL_OUTPUTS = ("function_call_output", "custom_tool_call_output", "local_shell_call_output",
                 "tool_search_output")
_BOUNDARIES = (b'"task_started"', b'"task_complete"', b'"turn_aborted"')


def _codex_event(line):
    """(kind, payload) of a transcript line that says something about the
    turn - a boundary, or a tool call or its output, or the model's message -
    else None. Only lines that name one are parsed."""
    if not any(m in line for m in _BOUNDARIES + (b'"response_item"',)):
        return None
    try:
        e = json.loads(line)
    except ValueError:
        return None
    p = e.get("payload") if isinstance(e, dict) else None
    kind = p.get("type") if isinstance(p, dict) else None
    if e.get("type") == "event_msg" and kind in ("task_started", "task_complete", "turn_aborted"):
        return kind, p
    if e.get("type") == "response_item" and kind in _TOOL_CALLS + _TOOL_OUTPUTS + ("message",):
        return kind, p
    return None


def _codex_step(state, line):
    """The state after one line, read forward."""
    ev = _codex_event(line)
    if ev is None:
        return
    kind, p = ev
    if kind == "task_started":
        # an open turn has no completion time: a cold read stops here, so a
        # time carried from an older turn would make two reads disagree
        state.update(turn="open", ask="", ts=None, pending_tool=False)
    elif kind == "task_complete":
        text = p.get("last_agent_message")
        text = text if isinstance(text, str) else ""
        state.update(turn="done", ts=p.get("completed_at"), pending_tool=False,
                     ask=ask_line(text))
    elif kind == "turn_aborted":
        # no completion time, as a new turn has none: a cold read stops here
        state.update(turn="aborted", ask="", ts=None, pending_tool=False)
    elif kind in _TOOL_CALLS:
        state["pending_tool"] = True
    else:                                   # an output, or the model's own words
        state["pending_tool"] = False


def codex_turn(path, cache=None):
    """A Codex thread's state from its transcript's END (the owner's D19):
    {"turn": "done" | "aborted" | "open" | None, "ask": the closing question
    when a done turn asks one, "ts": when the last turn completed,
    "pending_tool": a tool call with no output yet, "mtime"}. Codex writes
    task_started / task_complete (with the agent's last words) / turn_aborted,
    and never an approval request: a turn waiting for one is an open turn
    gone quiet on a tool call. The first read goes back, a CODEX_TAIL at a
    time, only as far as the last boundary (a long turn writes megabytes after
    its start); later reads read only what was added. Of the words, only the
    closing question is kept."""
    cache = {} if cache is None else cache
    empty = {"turn": None, "ask": "", "ts": None, "pending_tool": False, "mtime": None}
    try:
        st = os.stat(path)
    except OSError:
        return dict(empty)
    key = f"_codex_turn:{path}"
    kept = cache.get(key)
    ident = (st.st_size, st.st_mtime, st.st_ino)
    if kept and kept[0] == ident:
        return kept[1]
    state = {k: v for k, v in empty.items() if k != "mtime"}
    lines, offset = [], 0
    try:
        with open(path, "rb") as fh:
            if kept and kept[0][2] == st.st_ino and st.st_size > kept[0][0]:
                # grown, the same file: carry the state on from the end of the
                # last WHOLE line read - a line half written then is read whole now
                state.update({k: kept[1][k] for k in state})
                offset = kept[2]
                fh.seek(offset)
                block = fh.read()
                cut = block.rfind(b"\n") + 1
                lines = block[:cut].split(b"\n")
                offset += cut
            else:
                # back, a CODEX_TAIL at a time, looking only at each new chunk
                # (and the part-line carried from the one before): linear
                pieces, carry, pos = [], b"", st.st_size
                while pos > 0:
                    n = min(CODEX_TAIL, pos)
                    pos -= n
                    fh.seek(pos)
                    block = fh.read(n) + carry
                    part = block.split(b"\n")
                    carry, body = (part[0], part[1:]) if pos > 0 else (b"", part)
                    pieces.append(body)
                    # only a whole line is a boundary: the file's last line,
                    # before its newline, is still being written
                    whole = body[:-1] if len(pieces) == 1 else body
                    if any(_codex_event(l) and _codex_event(l)[0] in (
                            "task_started", "task_complete", "turn_aborted")
                           for l in whole if any(m in l for m in _BOUNDARIES)):
                        break
                lines = [l for body in reversed(pieces) for l in body]
                # the last line may be half written: it is read next time, whole
                if not lines or lines[-1] != b"":
                    tail_len = len(lines[-1]) if lines else 0
                    lines = lines[:-1]
                else:
                    tail_len = 0
                offset = st.st_size - tail_len
    except OSError:
        lines = []
    for line in lines:
        _codex_step(state, line)
    out = dict(state, mtime=st.st_mtime)
    cache[key] = (ident, out, offset)
    return out


def codex_folders(began, cache=None):
    """{pid: its working folder} of these codex processes (`began`: pid -> its
    start, as ps says it) - without those lsof cannot read. Kept per process:
    codex stays in the folder it was started in. A failed lsof is not kept."""
    cache = {} if cache is None else cache
    kept = cache.get("_codex_folders") or {}
    want = sorted(began.items())
    if any(p not in kept for p in want):
        text = _lsof(["-nP", "-a", "-d", "cwd", "-p", ",".join(str(pid) for pid in sorted(began)),
                      "-Fpn"], env=dict(os.environ, LC_ALL="en_US.UTF-8"))
        if text is None:
            return {}
        read = procs.parse_lsof_cwds(text)
        kept = {(pid, start): read.get(pid) for pid, start in want}
    cache["_codex_folders"] = {p: kept[p] for p in want}
    return {pid: kept[pid, start] for pid, start in want if kept[pid, start]}


def _made(thread):
    """When a thread was made, in epoch seconds: a UUIDv7 starts with its time
    in ms. None when the id is no such."""
    try:
        return int(thread.replace("-", "")[:12], 16) / 1000
    except ValueError:
        return None


def _real(path):
    """`path` resolved, or None when no path can be named so."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def codex_ttys(threads, commands, ttys, shown=(), folders=lambda pids: {},
               began=lambda pid: None):
    """{thread id: the tty of the terminal that shows it}. The process that
    holds a thread's lock may be a daemon with no terminal (measured, codex
    0.180.0), so the terminal is found by the codex that draws in it:
    1. the holder itself, when it draws (an older codex serves its own thread);
    2. a codex whose command names the thread (`codex resume <id>`);
    3. for a thread typed in a terminal, the only codex left in its folder that
       began before the thread was made - when no other such thread is left
       there, and no codex is left that can show a thread of any folder.
    Anything less sure is no terminal: never the wrong window. `commands`:
    pid -> command; `ttys`: pid -> tty; `shown`: the ttys with a window;
    `folders(pids)`: pid -> its folder; `began(pid)`: its start, in epoch seconds."""
    draws = {pid: procs.codex_tui(commands.get(pid)) for pid in ttys}
    draws = {pid: named for pid, named in draws.items() if named is not None}
    out, left = {}, []
    for t in threads or []:
        if t.get("source") == "exec":
            continue                    # a program's: nothing draws it
        on = [ttys[pid] for pid, named in sorted(draws.items())
              if pid == t.get("host_pid") or named == t["thread"]]
        if on:
            out[t["thread"]] = next((tty for tty in on if terms.short_tty_full(tty) in shown),
                                    on[0])
        elif t.get("cwd") and (t.get("originator") == "codex-tui" or t.get("source") == "cli"):
            left.append(t)
    free = [pid for pid in draws if ttys[pid] not in out.values()]
    if not (left and free) or not all(procs.codex_stays(commands[pid]) for pid in free):
        return out
    where = folders(free) or {}
    for t in left:
        same = [u for u in left if u["cwd"] == t["cwd"]]
        cwd = _real(t["cwd"])
        here = [pid for pid in free if cwd and where.get(pid) == cwd]
        if len(same) != 1 or len(here) != 1:
            continue
        start, made = began(here[0]), _made(t["thread"])
        if start is not None and made is not None and made >= start:
            out[t["thread"]] = ttys[here[0]]
    return out


def codex_places(threads, commands, ttys, where):
    """What starting each thread again needs to know, put on it, after codex_ttys
    (`where`): "tui_pid", "opts" of the codex that draws it; and for one no terminal is
    known to show, "elsewhere": another app holds it, or "unsure": a codex runs in a
    terminal, and that one may show it. Any may: /new and /resume change the thread of
    a codex, and its command line stays as it was."""
    draws = [pid for pid in sorted(ttys) if procs.codex_tui(commands.get(pid)) is not None]
    for t in threads or []:
        tty = where.get(t["thread"], "")
        on = next((pid for pid in draws if tty and ttys[pid] == tty), None)
        away = not tty and not procs.codex_shared(commands.get(t.get("host_pid")))
        t.update(tui_pid=on, opts=procs.codex_opts(commands.get(on)) if on else [], elsewhere=away,
                 unsure=bool(draws) and not tty and not away and t.get("source") != "exec")


def codex_attention(t, now):
    """A Codex thread's row state: asks / review / stopped / busy / waiting -
    or program: `codex exec` is started by a program, as `claude -p` (D22)."""
    if t.get("source") == "exec":
        return "program"
    turn = t.get("turn")
    if turn == "done":
        if t.get("ask"):
            return "asks"
        return "stopped" if t.get("ts") is not None and t.get("seen_ts") == t.get("ts") else "review"
    if turn == "open":
        # quiet on a tool call: a long build or an approval - Codex never says
        # which; quiet after the model's own words is it thinking: busy
        quiet = now - t["mtime"] if isinstance(t.get("mtime"), (int, float)) else 0
        return "waiting" if quiet > CODEX_QUIET and t.get("pending_tool", True) else "busy"
    return "stopped"


def codex_where(thread):
    """Where a Codex thread was typed, in words: its `source`, else its host -
    or the codex CLI, when a terminal shows it. A thread the terminal program
    made can say source "vscode" (measured, 0.166.0): its originator tells."""
    source = thread.get("source") or ""
    if source != "exec" and (thread.get("tty") or thread.get("originator") == "codex-tui"):
        source = "cli"
    named = {"vscode": "VS Code", "cli": "the codex CLI", "exec": "codex exec"}.get(source)
    if named:
        return named
    return "the ChatGPT app" if thread.get("originator") == "Codex Desktop" else "Codex"


def codex_there(row, verb):
    """Where a Codex row's thread runs, and that you `verb` ("open", "end") it
    there - or that Enter goes there (codex_goes). A `codex exec` thread is a
    program's (D22): there is nothing to open, and it ends when that program does."""
    where = row.get("where") or "Codex"
    if row.get("tty"):
        where += f" ({short_tty(row['tty'])})"
    if row.get("attention") == "program":
        return f"a program runs it ({where}) - " + (
            "nothing to open" if verb == "open" else "it ends when that program does")
    if verb == "open" and codex_goes(row):
        return f"it runs in {where} - Enter goes there"
    return f"it runs in {where} - {verb} it there"


def codex_goes(row):
    """Can Enter go to this Codex row's thread? Yes when a terminal shows it -
    also when it is not known if that has a window: the jump finds out. A thread
    in VS Code or the ChatGPT app has no tty: ccwho cannot bring those forward."""
    return bool(row.get("tty")) and row.get("windowed") is not False


def _tilde(path):
    """A path as a person reads it: ~ for the home folder."""
    home, path = os.path.expanduser("~"), path or ""
    return ("~" + path[len(home):]) if path == home or path.startswith(home + "/") else path


_CODEX_WORD = " (codex)"


def cut_codex_title(text, room):
    """`text` in `room` cells, its closing " (codex)" whole or not at all: the one
    word that says a line is a Codex thread's, and "(co…" says nothing. The title
    gives way first, while 8 cells of it still fit beside the word. In cells, as
    a screen is: a CJK character is two, an accent typed as its own mark none."""
    cut, text = _cut, text or ""
    if not text.endswith(_CODEX_WORD) or _cells(text) <= room:
        return cut(text, room)
    title = text[:-len(_CODEX_WORD)]
    if room - _cells(_CODEX_WORD) >= 8:
        return cut(title, room - _cells(_CODEX_WORD)) + _CODEX_WORD
    return cut(title, room)


def _wrap_cells(text, width):
    """`text` in lines of at most `width` cells: broken at spaces where it can be,
    inside a word only where one is wider than a line (a path, a CJK title)."""
    width, out, line = max(1, width), [], ""
    for word in text.split(" "):
        if _cells(f"{line} {word}" if line else word) <= width:
            line = f"{line} {word}" if line else word
            continue
        if line:
            out.append(line)
        while _cells(word) > width:
            n, used = 0, 0
            while n < len(word) and used + _cells(word[n]) <= width:
                used, n = used + _cells(word[n]), n + 1
            out.append(word[:max(n, 1)])
            word = word[max(n, 1):]
        line = word
    if line or not out:
        out.append(line)
    return out


def codex_rows(fleet, now=None):
    """The list's rows for the open Codex threads (D16), from collect()'s fleet.
    Never collect()'s own rows: those are Claude sessions to everything that
    reads them (--json, open, show)."""
    threads = (fleet or {}).get("codex_threads") if isinstance(fleet, dict) else None
    now = time.time() if now is None else now
    out = []
    for t in threads or []:
        if not isinstance(t, dict) or not isinstance(t.get("thread"), str):
            continue            # an odd item is no row - and never the end of the others
        cwd = t.get("cwd") or ""
        # one line, and no mark that reorders what is read (U+202E): a name is text
        named = procs._shown_line(_one_line(t.get("name") or ""))
        name = named or "a new thread"
        folder = _tilde(cwd)
        # what is drawn: one line, no mark that reorders it (U+202E) or hides in it
        clean = (lambda text: procs._shown_line(_one_line(text)))
        # parked at this turn, as a Claude session is (build_row): a new turn
        # ends it, and a program's thread is never yours to park
        attention, park, ts = codex_attention(t, now), t.get("park"), t.get("ts")
        park_note = park_was = ""
        if ts is not None and isinstance(park, dict) and park.get("ts") == ts \
                and attention != "program":
            # your own words, kept as a session's (build_row) and as the box
            # showed them: a scan must not change them
            park_note, park_was, attention = _one_line(park.get("note") or ""), attention, "parked"
        # a UUIDv7 starts with its time (the same four hex for weeks): the short
        # id is its random end
        out.append({"sessionId": t["thread"], "short": t["thread"][-4:],
                    "kind": "codex", "attention": attention,
                    "park_note": park_note, "park_was": park_was,
                    "ask": clean(t.get("ask") or ""), "ts": ts,
                    "project": clean(os.path.basename(cwd.rstrip("/"))) or "codex",
                    # "Title (codex)", as iTerm2 shows a Claude session's tab
                    # "✳ Title (claude)" (D21); its age as a Claude row's
                    "name": "", "title": name, "tab_title": f"{name} (codex)",
                    # "a new thread" is ccwho's word: shown, never copied as a name
                    "named": bool(named),
                    "since": since(t.get("mtime"), now=now),
                    "where": codex_where(t), "folder": clean(folder), "cwd": cwd,
                    # the terminal that shows it (codex_ttys), as a Claude row's
                    "tty": t.get("tty") or "", "terminal": t.get("terminal") or "",
                    "windowed": t.get("windowed"),
                    "tui_pid": t.get("tui_pid"), "opts": list(t.get("opts") or []),
                    "unsure": bool(t.get("unsure")), "elsewhere": bool(t.get("elsewhere")),
                    "mtime": t.get("mtime"),
                    "host_pid": t.get("host_pid"), "procs": t.get("procs") or 0,
                    "ports": t.get("ports"), "pids": list(t.get("pids") or [])})
    return out


def codex_detail_parts(row, fleet, width=80):
    """The detail of a Codex row: what it is, where it runs, and its processes -
    each a part the keys can be on (`x` kills it, Enter copies its pid), as on
    the process screen. [(line, value, field)]."""
    fleet = fleet if isinstance(fleet, dict) else {}
    # in cells, as the pane crops: a cut in characters never shows its "…"
    one = (lambda text: _cut(procs._shown_line(_one_line(text)), width))
    clean = (lambda text: procs._shown_line(_one_line(text)))
    att = row.get("attention", "")
    # as a Claude brief starts: its id, project and state, then its title
    head = "  ".join(clean(t) for t in (row.get("short") or "?", row.get("project") or "?",
                                        _LABEL.get(att, att)))
    title, cwd = clean(row.get("title") or "a new thread"), clean(row.get("cwd") or "")
    out = [(_cut(head, width), None, None),
           # the title and the folder whole - wrapped, never cut - and copied
           # whole, as a Claude brief's: one part over as many lines as it takes.
           # No indent: a lit part lights its own words. An unnamed thread's
           # "a new thread" is no name to copy
           ("\n".join(_wrap_cells(title, width)),
            *((title, "title") if row.get("named", True) else (None, None))),
           ("\n".join(_wrap_cells(cwd, width)), cwd, "cwd") if cwd
           else ("(no folder yet)", None, None),
           (one(f"thread {row.get('sessionId') or '?'}"), row.get("sessionId") or None,
            "session_id"),
           (one(f"Codex: {codex_there(row, 'open')}"
                + ("" if row.get("attention") == "program" or codex_goes(row)
                   else "; ccwho cannot bring it forward")), None, None), ("", None, None)]
    mine = [p for p in fleet.get("codex") or []
            if p.get("session") == row.get("sessionId") and not p.get("helper")]
    # as a Claude brief's (session_procs_lines): unknown is said - an empty list
    # reads as "it started nothing" - and the columns line up
    known = fleet.get("ports_ok", True)
    if not fleet.get("procs_ok", True):
        out.append(("processes unknown - this list may be incomplete", None, None))
    elif not mine:
        out.append(("no processes of its own", None, None))
    for p in mine:
        ports = (" ".join(f":{n}" for n in _held(p)) or "-") if known else "?"
        pid = p.get("pid")
        command = clean(p.get("command") or "")
        line = _cut(f"{'?' if pid is None else pid!s:<7} {ports:<13} {command}", width)
        out.append((line, str(pid), "proc") if isinstance(pid, int) else (line, None, None))
    return out


def codex_home(env=None):
    """The CODEX_HOME whose threads the list shows: ccwho's own, else ~/.codex."""
    env = os.environ if env is None else env
    return env.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def read_codex_threads(env=None, cache=None):
    """codex_threads for this machine, or None when they could not be read: a
    second source, whose failure never blanks the list."""
    try:
        return codex_threads(codex_home(env), cache=cache)
    except Exception:
        return None


def codex_fleet(threads, att, ports_ok, reviewed=None, parks=None):
    """Each open Codex thread with its work: the processes whose Codex mark names
    it (helpers left out) and their ports - None when the ports were not read -
    and its park (load_parks), None when it has none. None when the threads
    are not known. A Codex process whose thread is not open is in no thread:
    it stays in att["codex"], state unknown (D17)."""
    if threads is None:
        return None
    out = []
    for t in threads:
        mine = [p for p in att.get("codex") or [] if p.get("session") == t["thread"]]
        summary = procs.row_summary(mine)
        out.append(dict(t, procs=summary["procs"],
                        # the finished turn you looked at: it leaves NEEDS YOU
                        seen_ts=(reviewed or {}).get(t["thread"]),
                        # the turn you parked it at: it leaves NEEDS YOU too
                        park=(parks or {}).get(t["thread"]),
                        ports=summary["ports"] if ports_ok else None,
                        pids=sorted(p["pid"] for p in mine if not p.get("helper"))))
    return out


def _codex_meta(home, thread, cache, now=0.0):
    """A thread's session_meta payload - the first line of its rollout - {} when
    that line is no session_meta, or None when it has no rollout."""
    # a text key: collect() sweeps its cache by key.startswith("_"). Only a
    # found path is kept, and looked for again once it is gone (moved)
    key = f"_codex_rollout:{home}:{thread}"
    path = cache.get(key)
    if not path or not os.path.exists(path):
        # every thread has a lock with no transcript: not looked for every scan
        missed = cache.get(f"_codex_miss:{home}:{thread}")
        if missed is not None and now - missed < CODEX_LOCK_TTL:
            return None
        found = glob.glob(os.path.join(home, "sessions", "*", "*", "*",
                                       f"rollout-*-{thread}.jsonl"))
        if not found:
            cache.pop(key, None)
            cache[f"_codex_miss:{home}:{thread}"] = now
            return None
        cache.pop(f"_codex_miss:{home}:{thread}", None)
        path = cache[key] = sorted(found)[-1]
    try:
        with open(path, errors="replace") as fh:
            first = json.loads(fh.readline())
    except (OSError, ValueError):
        return {}
    payload = first.get("payload") if isinstance(first, dict) else None
    return (payload if isinstance(first, dict) and first.get("type") == "session_meta"
            and isinstance(payload, dict) else {})


def established_connections():
    """[(pid, laddr, lport, raddr, rport)] for every ESTABLISHED TCP socket, or
    None when lsof could not be asked or a line did not parse."""
    text = _lsof(["-nP", "-iTCP", "-sTCP:ESTABLISHED", "-Fpn"])
    return None if text is None else procs.parse_lsof_established(text)


def unix_sockets():
    """The kernel's unix sockets (address -> Conn) from `netstat -f unix -n`, or
    None when netstat could not be asked."""
    try:
        done = subprocess.run(["netstat", "-f", "unix", "-n"], capture_output=True, text=True,
                              errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return procs.parse_netstat_unix(done.stdout) if done.returncode == 0 else None


def pipe_links():
    """pid -> {"stdio", "other"} pipe peers for the whole machine (about 0.4s),
    or None when lsof could not be asked. See procs.parse_lsof_pipes."""
    text = _lsof(["-nP", "-F", "pftdn"])
    return None if text is None else procs.parse_lsof_pipes(text, unix_sockets())


def ps_world_text():
    """`ps -axo pid=,ppid=,lstart=,command=` in the C locale and UTC - the start
    in the text a session file stores - or None when ps could not be run or
    failed: that is no empty machine."""
    try:
        done = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="],
                              capture_output=True, text=True, errors="replace", timeout=20,
                              env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def world_sessions(rows):
    """The live sessions as kill_plan takes them - {"sessionId": str, "pid": an
    int >= 2 or None} - and how many rows could not be read. A pid as ASCII
    digits is that pid; anything else is not guessed: the row is counted, and
    the caller refuses (the live-session guard would be blind to it)."""
    out, bad = [], 0
    for r in rows or []:
        sid, pid = r.get("sessionId"), r.get("pid")
        if type(pid) is str and pid.isascii() and pid.isdigit() and len(pid) < 8:
            pid = int(pid)
        if type(sid) is not str or not (pid is None or (type(pid) is int and 2 <= pid < 10 ** 7)):
            bad += 1
            continue
        out.append({"sessionId": sid, "pid": pid})
    return out, bad


def _world_session_rows(table):
    """The session rows collect() reads - the agents list and the session files -
    and whether they are whole. `table` is pid -> (ppid, start, command)."""
    raw = agents_json()
    parsed = parse_sessions(raw) if raw is not None else None
    starts = {pid: (start, cmd) for pid, (_pp, start, cmd) in table.items()}
    try:
        file_rows, bad = live_file_sessions(starts)
    except Exception:           # a second source: its failure is "not whole", never a crash
        file_rows, bad = [], None
    whole = parsed is not None and read_is_complete(raw) and bad == 0
    return procs.merge_sessions(parsed or [], file_rows), whole


WORLD_READERS = {
    "ps": ps_world_text, "env": read_procargs, "sessions": _world_session_rows,
    "ports": listen_ports, "connections": established_connections, "pipes": pipe_links,
    "own": os.getpid,
}


def build_world(mine=None, readers=None, status=None):
    """The world kill_plan plans on, read now: the process table (one ps), each
    process's session mark (its environment; left out when it could not be
    read), the live sessions, attribute()'s answer, listening ports, ESTABLISHED
    connections and the pipe links - None for any that could not be read.

    `readers` replaces any of WORLD_READERS (tests). `status` is a caller-owned
    dict: status["trouble"] says why the caller must refuse although the world
    is in shape (a live session's pid could not be read)."""
    r = dict(WORLD_READERS, **(readers or {}))
    text = r["ps"]()
    if text is None:                    # no empty machine: nothing to plan on
        if status is None:
            raise ValueError("the process table could not be read")
        status.setdefault("trouble", "the process table could not be read")
    table = procs.parse_ps_world(text or "")
    marks = {}
    for pid in table:
        if pid < 1:
            continue                    # the kernel: no environment, no pid a kill takes
        env = r["env"](pid)
        if env is not None:
            marks[pid] = procs.mark_of(env)
    rows, whole = r["sessions"](table)
    sessions, bad = world_sessions(rows)
    ports, own = r["ports"](), r["own"]()
    running = procs.claude_pids({pid: (start, cmd) for pid, (_pp, start, cmd) in table.items()})
    known = (whole and bad == 0 and all(pid in marks for pid in running)
             and set(running) <= {s["pid"] for s in sessions})
    att = procs.attribute(table, marks, ports or {}, sessions, sessions_known=known, own=own)
    world = {"table": table, "att": att, "sessions": sessions, "own": own, "ports": ports,
             "pipes": r["pipes"](), "marks": marks, "connections": r["connections"]()}
    if mine is not None:
        world["mine"] = mine
    if bad:
        # the live-session guard is blind to that session: a caller that does
        # not take the trouble must not get a world it could plan on
        if status is None:
            raise ValueError("a live session's pid could not be read")
        status.setdefault("trouble", "a live session's pid could not be read")
    return world


def identity_of(pid):
    """(start, command) of `pid` in the text ps_world_text gives, or None when
    no process has that pid (or only a zombie: it has ended). An exec keeps
    the pid and the start; the command tells it. Raises OSError when ps could
    not answer: "gone" must be seen, never assumed."""
    try:
        done = subprocess.run(["ps", "-o", "stat=,lstart=,command=", "-p", str(pid)],
                              capture_output=True, text=True, errors="replace", timeout=10,
                              env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    except (OSError, subprocess.SubprocessError) as e:
        raise OSError(f"ps could not be run: {e}") from e
    f = done.stdout.split()
    if done.returncode == 1 and not f and not done.stderr.strip():
        return None                     # ps -p matched no process
    if done.returncode != 0 or len(f) < 7:
        raise OSError("ps gave no start and command")
    return None if f[0].startswith("Z") else (" ".join(f[1:6]), " ".join(f[6:]))


KILL_GRACE = 3.0        # seconds a signal gets before what still runs is named
_UNCHECKED = "could not check it again - not killed"
_UNREAD = object()


def carry_out(mode, target, confirmed, force=False, mine=None, act=None):
    """Signal what a person confirmed - `confirmed`, the "kill" list of
    kill_plan(mode, target, world) as shown - and say what happened.

    Before each round of signals the world is read again and planned again
    with the same target: only what both plans take, unchanged, is signalled
    (procs.still_to_kill) - every guard runs again. Right before each signal
    the pid's start, command and mark are read once more against that world
    (the start again after the mark). Pids only, never a group, never pid 1
    or ccwho; leaves first; SIGTERM, then what survived KILL_GRACE is named.
    SIGKILL only with `force`, after a new read, plan and check. Then the ports
    the signalled processes held are read again.

    Returns {"killed" (seen gone), "survivors" (signalled, still running or
    not seen gone; "why" when SIGKILL was not sent), "spare" (never
    signalled, with "why"), "new" (taken by the fresh plan, never confirmed:
    not signalled), "ports" (lines), "held" (those ports not known free)} -
    each confirmed pid in exactly one of
    the first three - and "why" when it stopped short: the world could not be
    read whole (nothing signalled), an interrupt, or an error after a signal.
    `act` replaces the machine (tests): build, plan, identity_of, env, send,
    sleep, clock, ports."""
    a = {"build": lambda mine=None, status=None: build_world(mine, status=status),
         "plan": procs.kill_plan, "identity_of": identity_of, "env": read_procargs,
         "send": os.kill, "sleep": time.sleep, "clock": time.monotonic, "ports": listen_ports}
    a.update(act or {})
    out = {"killed": [], "survivors": [], "spare": [], "new": [], "ports": [], "held": []}

    def read(entries):
        """A world read now, and what of `entries` it still takes - or why not."""
        status = {}
        w = a["build"](mine=mine, status=status)
        if status.get("trouble"):
            return None, None, status["trouble"]
        return w, procs.still_to_kill(entries, a["plan"](mode, target, w), w["table"]), None

    world, d, trouble = read(confirmed)
    if trouble:
        why = f"{trouble} - nothing killed"
        # unread: the machine could not be read again - could not tell (exit 4)
        return dict(out, spare=[dict(e, why=why) for e in confirmed], why=why, unread=True)
    out["spare"], out["new"] = list(d["spare"]), d["new"]
    own = {os.getpid(), world["own"]}

    def identity(pid):
        try:
            return a["identity_of"](pid)
        except OSError:
            return _UNREAD

    def check(e, w):
        """Why `e` must not be signalled now, or None."""
        pid = e["pid"]
        if pid <= 1 or pid in own:
            return "ccwho never signals it - not killed"
        first = identity(pid)
        if first is None:
            return procs.EXITED
        row = w["table"].get(pid)
        if first is _UNREAD:
            return _UNCHECKED
        if row is None or procs.printable(first[0]) != e["start"] or first[0] != row[1]:
            return procs.OTHER
        if first[1] != row[2]:
            return procs.EXECED                  # an exec keeps pid and start: it still runs
        env = a["env"](pid)
        mark = procs.mark_of(env) if env is not None else None
        before = w["marks"].get(pid, _UNREAD) if w.get("marks") is not None else _UNREAD
        if env is None:
            if e.get("marked") is not None:
                return _UNCHECKED
        elif before is not _UNREAD:
            if (mark[1] if mark else None) != (before[1] if before else None):
                return "its session mark changed since the list - not killed"
        elif procs.marked_of(env) != e.get("marked"):
            return "its session mark changed since the list - not killed"
        second = identity(pid)
        if second != first:
            if second is None or second is _UNREAD:
                return procs.EXITED if second is None else _UNCHECKED
            return procs.OTHER if second[0] != first[0] else procs.EXECED
        return None

    # pid -> (state, entry): "sent", "gone" (seen gone after a signal), "held"
    # (sent, then refused SIGKILL), "spare" (never sent). One key per pid: an
    # interrupt cannot leave an entry in two lists.
    state, flight = {}, [None]

    def send(e, w, sig):
        """Signal `e` after check(); None when the signal went out, else why not."""
        why = check(e, w)
        if why is not None:
            return why
        flight[0] = e                       # from here its signal may have gone out
        try:
            a["send"](e["pid"], sig)
        except ProcessLookupError:
            why = procs.EXITED
        except PermissionError:
            why = "belongs to another user - not killed"
        except OSError as err:
            why = f"could not be signalled ({err.strerror or type(err).__name__}) - not killed"
        if why is None:
            state[e["pid"]] = ("sent", e)
        flight[0] = None
        return why

    def running(e):
        """True, False, or None when ps could not say."""
        now = identity(e["pid"])
        if now is _UNREAD:
            return None
        return now is not None and procs.printable(now[0]) == e["start"]

    def wait(entries):
        """Those of `entries` still running after KILL_GRACE - gone must be seen."""
        end, left = a["clock"]() + KILL_GRACE, list(entries)
        while left:
            still = []
            for e in left:
                if running(e) is False:
                    state[e["pid"]] = ("gone", e)
                else:
                    still.append(e)
            left = still
            if not left or a["clock"]() >= end:
                break
            a["sleep"](0.1)
        return left

    def sigkill(survivors):
        """Each survivor planned again as its own pid on a world read now - its
        root may have ended - so every guard runs again; then SIGKILL."""
        status = {}
        w2 = a["build"](mine=mine, status=status)
        by_pid = {e["pid"]: e for e in survivors}
        killing = []
        for pid in procs.leaves_first(list(by_pid), w2["table"]):
            e = by_pid[pid]
            if status.get("trouble"):
                why = status["trouble"]
            else:
                fresh = a["plan"]("pid", {"pid": pid, "start": e["start"]}, w2)
                d2 = procs.still_to_kill([e], fresh, w2["table"])
                # forked since: what neither the person confirmed nor "new" lists yet
                known = {(x["pid"], x["start"]) for x in confirmed + out["new"]}
                out["new"] += [x for x in d2["new"] if (x["pid"], x["start"]) not in known]
                why = send(d2["go"][0], w2, signal.SIGKILL) if d2["go"] else d2["spare"][0]["why"]
            if why is None:
                killing.append(e)
            elif why in (procs.EXITED, procs.OTHER) and running(e) is False:
                state[pid] = ("gone", e)                # seen: the process that got SIGTERM ended
            else:
                state[pid] = ("held", dict(e, why=f"SIGKILL not sent: {why}"))
        wait(killing)

    def stopped(err):
        """Signals went out and `err` stopped the rest: say so; what got a
        signal and was not seen gone is never "not killed"."""
        stop = "interrupted" if isinstance(err, KeyboardInterrupt) else \
            f"ccwho failed ({type(err).__name__}: {procs.safe_command(str(err), program=False)[:80]})"
        out["why"] = f"{stop} - run ccwho ps to see what still runs"
        for e in d["go"]:
            k, entry = state.get(e["pid"], (None, e))
            if k == "sent":
                state[e["pid"]] = ("held", dict(entry, why=f"not seen gone - {stop}"))
            elif k is None:
                maybe = flight[0] is not None and flight[0]["pid"] == e["pid"]
                state[e["pid"]] = (("held", dict(e, why=f"may have got SIGTERM - {stop}")) if maybe
                                   else ("spare", dict(e, why=f"not signalled - {stop}")))

    try:
        for e in d["go"]:
            why = send(e, world, signal.SIGTERM)
            if why is not None:
                state[e["pid"]] = ("spare", dict(e, why=why))
        survivors = wait([e for e in d["go"] if state.get(e["pid"], ("",))[0] == "sent"])
        if force and survivors:
            sigkill(survivors)
    except (Exception, KeyboardInterrupt) as err:
        signalled = flight[0] is not None or any(k in ("sent", "gone", "held")
                                                 for k, _e in state.values())
        if not signalled:
            err.ccwho_nothing_signalled = True  # the caller may say "nothing killed"
            raise
        stopped(err)
    base = list(out["spare"])

    def tally():
        by = {"gone": [], "sent": [], "held": [], "spare": []}
        for e in d["go"]:
            k, entry = state[e["pid"]]
            by[k].append(entry)
        out["killed"], out["survivors"] = by["gone"], by["sent"] + by["held"]
        out["spare"] = base + by["spare"]
        return by["gone"] + by["sent"] + by["held"]

    # whatever stops the rest from here, the report is returned
    try:
        termed = tally()
        if "why" in out:
            out["held"] = sorted({p for e in termed for p in e.get("ports") or []})
            return out
        try:
            listen = a["ports"]()
        except Exception as err:            # an interrupt is an interrupt: the outer handler
            out["why"] = f"the ports could not be read again ({type(err).__name__})"
            listen = None
        wanted = sorted({p for e in termed for p in e.get("ports") or []})
        # the ports not known to be free: still held, or not read again
        out["held"] = [p for p in wanted if listen is None or any(p in v for v in listen.values())]
        out["ports"] = procs.port_report([p for e in termed for p in e.get("ports") or []], listen,
                                         world["table"], {e["pid"] for e in termed},
                                         ended={e["pid"] for e in out["killed"]})
    except (Exception, KeyboardInterrupt) as err:
        stopped(err)
        termed = tally()
        out["held"] = sorted({p for e in termed for p in e.get("ports") or []})
    return out


def agents_json():
    """The live session list as JSON text, or None when the SOURCE is unavailable.

    None and "[]" are different answers and must never be collapsed together.
    "[]" is claude saying you have nothing open; None is us being unable to ask
    - binary off PATH (a launchd job's minimal environment does exactly this),
    a non-zero exit, a timeout. Returning "[]" for both is how a save writes
    "you had nothing open" over the record of what you did.
    """
    exe = find_tool("claude")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, "agents", "--json"], capture_output=True, text=True, errors="replace", timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


# ------------------------------------------------------------ restore manifest
#
# A reboot is a ONE-WAY DOOR today. The sessions themselves survive - the transcript
# is ~/.claude/projects/<slug>/<sessionId>.jsonl and `claude --resume <id>` reopens
# it - but nothing on disk records WHICH sessions were open, so a fleet of eleven is
# unrecoverable in practice and the machine never gets rebooted. That is how the swap
# file reached 96% full.
#
# `ccwho save` writes what is live to ~/.ccwho/restore/ (under $HOME: it must outlive
# the reboot, which is why it is not in a temp dir). `ccwho restore` reads it back.

MANIFEST_VERSION = 1

# A session id has to be safe in a shell line AND look like an id. shlex.quote alone
# would already make injection impossible; refusing a malformed id as well means the
# user is TOLD it was skipped instead of getting a command that fails obscurely.
_SESSION_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}\Z")
_MANIFEST_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{4}\.json\Z")

_MANIFEST_KEYS = ("sessionId", "cwd", "project", "topic", "first", "ask",
                  "attention", "status", "tty", "pid", "since", "configDir", "terminal",
                  "entrypoint")


def in_temp_dir(path, temp_roots):
    """Is this path inside one of temp_roots? Pure: the caller resolves symlinks
    (/tmp is /private/tmp) and names the roots. A root's sibling that shares its
    prefix - /private/tmpfoo - is not inside it."""
    if not path:
        return False
    for root in temp_roots or []:
        root = root.rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            return True
    return False


def same_process(row, was):
    """Is this live row the process a saved entry was? The same tty and the same
    pid: a process keeps both while it runs, and a pane keeps its tty while its
    process runs. A session resumed elsewhere, or after a reboot, has another
    pid. No pid or no tty (None, 0, "") is no answer, and never a match - and
    str(None) is "None", so the values are checked before they are compared."""
    tty, was_tty = row.get("tty"), was.get("tty")
    pid, was_pid = row.get("pid"), was.get("pid")
    if not (isinstance(tty, str) and isinstance(was_tty, str) and tty and was_tty
            and pid and was_pid):
        return False
    return (terms.short_tty_full(tty) == terms.short_tty_full(was_tty)
            and str(pid) == str(was_pid))


def manifest_from_rows(rows, now=None, why_not=None, panes=None, known=None, boot=None,
                       env_panes=None, rex_panes=None, rex_known=None, codex=()):
    """Capture the live fleet. Pure: the caller supplies the rows and the clock.

    Order is the caller's (collect() sorts needs-you first), so the restore list
    reads in the same order as the dashboard the user was looking at.

    why_not(row) -> "" or the reason this session could never be resumed. Such a
    row is counted in `skipped`, under its reason in `skippedWhy`, and not saved:
    a restore would only open a window onto the error.

    panes: tty -> {"pane", "name"} from terms.ITERM2.panes(). Each entry records the
    pane it was shown in and that tab's title, so a restore can fill the pane
    iTerm2 brings back instead of opening a window beside it.

    panes=None means iTerm2 was not asked: each entry then takes the pane its
    process names (`env_panes`: str(pid) -> procs.parse_iterm_pane), else the
    pane from `known` (sessionId -> that session's entry in the last save), and
    its title from `known` either way - only for the same process
    (same_process): a session id does not name a pane. The caller gives
    `known` only from a save of this boot.
    panes={} means iTerm2 answered with none: no pane is recorded.

    rex_panes: tty -> {"pane"} from terms.REX.panes_by_tty(), for the sessions in
    Rex: `rexPane`. One it does not have is taken from `rex_known`, the last save
    of this boot, for the same process: Rex did not answer, or not for that one.

    codex: codex_rows(), of which those a terminal shows are saved, in a list of
    their own: a ccwho from before it reads `sessions`, and would start each as Claude.

    boot: this boot's id, recorded so the next save can tell a save made before
    a reboot, whose pids and ttys are given out again.
    """
    now = int(time.time() if now is None else now)
    kept, why_count = [], {}
    for r in rows or []:
        if not r.get("sessionId") or not r.get("cwd"):
            why = "no id or no cwd"   # no id to resume, or nowhere to cd
        else:
            why = why_not(r) if why_not else ""
        if why:
            why_count[why] = why_count.get(why, 0) + 1
            continue
        kept.append({k: r.get(k, "") for k in _MANIFEST_KEYS})
        # its account and its start word: a copy, for when starts.json is gone
        kept[-1]["start"] = starts.clean(r.get("start"))
        tty = terms.short_tty_full(r.get("tty", ""))
        kept[-1]["pane"] = ((panes or {}).get(tty) or {}).get("pane", "") if tty else ""
        # the row's name, else the one iTerm2 gave with the panes: a save's names
        # ask can meet a busy gate while its panes ask, which waits, is answered
        from_panes = ((panes or {}).get(tty) or {}).get("name", "") if tty else ""
        kept[-1]["tabTitle"] = r.get("tab_title", "") or from_panes or ""
        if panes is None and known:
            # iTerm2 was not asked: what the last save knew beats knowing nothing
            # - five hours of such saves would push every good one out
            was = known.get(r.get("sessionId")) or {}
            # read off disk: only text is carried - anything else would ride
            # into every save and break the restore that reads it. A pane is
            # iTerm2's: never carried onto a row another app shows
            pane, title = was.get("pane"), was.get("tabTitle")
            ours = r.get("terminal", "") in ("", terms.ITERM2.key)
            same = same_process(r, was)
            kept[-1]["pane"] = pane if isinstance(pane, str) and ours and same else ""
            kept[-1]["tabTitle"] = kept[-1]["tabTitle"] or (
                title if isinstance(title, str) and same else "")
        own = (env_panes or {}).get(str(r.get("pid", ""))) if panes is None else None
        if isinstance(own, str) and own and r.get("terminal", "") == terms.ITERM2.key:
            # the pane the process itself names: it holds for a session no save
            # has seen, and one /clear gave a new id (2026-10-05: 9 of 12 had
            # none). Only on a row ps places in iTerm2: a terminal started from
            # an iTerm2 shell inherits the variable
            kept[-1]["pane"] = own
        pane = ""
        if r.get("terminal", "") == terms.REX.key:
            was = (rex_known or {}).get(r.get("sessionId")) or {}
            pane = ((rex_panes or {}).get(tty) or {}).get("pane") or (
                was.get("rexPane") if same_process(r, was) else "")
        kept[-1]["rexPane"] = pane if isinstance(pane, str) else ""     # off disk: text, or none
    threads = []
    for r in codex or ():
        if r.get("attention") == "program" or not (r.get("tty") or r.get("unsure")):
            continue                # a program's, an app's: it stays where it ran
        why = (NO_TERMINAL if not r.get("tty") else
               "no id or no cwd" if not r.get("cwd") else why_not(r) if why_not else "")
        if why:
            why_count[why] = why_count.get(why, 0) + 1
            continue
        tty, was = terms.short_tty_full(r["tty"]), (rex_known or {}).get(r["sessionId"]) or {}
        e_ = {"kind": "codex", "sessionId": r["sessionId"], "cwd": r["cwd"], "project": r.get("project", ""),
              "first": r.get("title", "") if r.get("named") else "", "tty": r["tty"], "pid": r.get("tui_pid"),
              "terminal": r.get("terminal", ""), "opts": list(r.get("opts") or []),
              "codexHome": r.get("codexHome", "")}
        for key, app, its in (("pane", terms.ITERM2, panes), ("rexPane", terms.REX, rex_panes)):
            got = (((its or {}).get(tty) or {}).get("pane") or (was.get(key) if same_process(e_, was) else "")
                   if e_["terminal"] == app.key else "")
            e_[key] = got if isinstance(got, str) else ""
        threads.append(e_)
    return {"version": MANIFEST_VERSION, "savedAt": now, "boot": boot, "count": len(kept),
            "codex": threads,
            "skipped": sum(why_count.values()), "skippedWhy": why_count,
            "sessions": kept}


def _resumable(entry):
    """Does this saved session say what a resume line needs: an id of an id's
    shape, and the folder it worked in?"""
    sid = entry.get("sessionId", "") if isinstance(entry, dict) else ""
    if is_codex(entry) and not (isinstance(sid, str) and procs._UUID.fullmatch(sid)):
        return False                # codex resumes by a name too: the wrong thread
    # an id is text: a number off disk passes the pattern as str(), and every
    # lookup by it raises (review 8 of env-panes)
    return isinstance(sid, str) and bool(_SESSION_ID.match(sid) and str(entry.get("cwd", "") or ""))


def is_codex(entry):
    """Is this saved entry, or this row, a Codex thread?"""
    return isinstance(entry, dict) and entry.get("kind") == "codex"


def _codex_line(entry):
    """What starts a saved Codex thread again: the options it had, in its CODEX_HOME."""
    home, opts = entry.get("codexHome"), entry.get("opts")
    return "cd %s && %scodex resume %s" % (
        shlex.quote(str(entry["cwd"])),
        f"CODEX_HOME={shlex.quote(home)} " if isinstance(home, str) and home else "",
        " ".join([*(map(shlex.quote, opts) if procs.codex_kept(opts) else ()), entry["sessionId"]]))


def _start_of(entry):
    """The account and the word of this session (ccwho_starts), or None when
    nothing is known: ccwho's own record, the copy in its save, or what the
    shell's history says of it."""
    sid = entry["sessionId"]
    recs = _start_records()
    copy = starts.clean(entry.get("start"))
    rec = (recs.get(sid) or copy
           or starts.ended(sid, recs, _start_history(), _Spent(), _account_id))
    if rec is None:
        return None
    only = _only_account([*recs.values(), *([copy] if copy else [])], entry)
    if only == "login" and (rec["own"] or not rec["word"]):
        return None             # plain claude is right for it
    if only != "token" and rec["auth"] and rec["auth"]["token_fp"] and rec["word"] == "claude":
        return dict(rec, word="")       # it was proof while there was no other (starts._reaches)
    return rec


def _only_account(recs, entry=None):
    """"login" or "token" when that one account is all that was ever seen, else
    "". With one login nothing is held: plain claude reaches it."""
    if starts.is_several(starts_dir()):
        return ""
    seen, ids = starts.accounts(recs), {str(i) for i in _Spent().all()}
    tokens = {v for kind, v in seen if kind == "token"} | {i[6:] for i in ids if i.startswith("token:")}
    dirs = {v for kind, v in seen if kind == "dir"}
    if not tokens and isinstance(entry, dict) and isinstance(entry.get("configDir"), str):
        dirs.add(_normal({"config_dir": entry["configDir"]})["config_dir"])
    login = bool(dirs) or any(i.startswith("login:") for i in ids)
    if tokens and not login:        # one that is there, and was not used yet
        login = str(_account_id({"token_fp": "", "config_dir": ""})).startswith("login:")
    if len(dirs) > 1 or (tokens and login):
        return ""
    return "login" if not tokens else "token" if len(tokens) == 1 else ""


def plain_loses_account():
    """(the sessions ccwho has seen that run on a token only their launcher brings - it
    starts them right, and plain `claude` does not - and those it cannot tell of: their
    start is not known, or is their launcher's own affair)."""
    sure = unsure = 0
    for r in starts.load(starts_dir()).values():
        token = r["auth"] and r["auth"]["token_fp"]
        if token and r["word"] == "claude":         # it is in every shell
            continue
        if token and r["word"] and not r["own"]:
            sure += 1
        elif token or (r["auth"] is None and r.get("maybe") not in (None, "", "claude")):
            unsure += 1
    return sure, unsure


def restore_command(entry):
    """The shell line that reopens one session, or None: it cannot be built, or
    the session is held (held_note).

    The `cd` is NOT needed to FIND the session - measured 2026-08-31, `claude
    --resume <id>` resolves globally, from any directory. It is needed so the
    resumed session operates in its own project: relative paths, the repo it edits,
    the CLAUDE.md it loads. Getting that wrong is silent, not an error.

    The word is the one it was started with (ccwho_starts) - looked up here, so
    every caller has it, and a list opened before there was one too. An entry
    with `_plain` is one the person asked for with plain claude (--plain).
    """
    if not _resumable(entry):
        return None
    if is_codex(entry):
        return _codex_line(entry)
    rec = _start_of(entry)
    word = starts.words(rec) or ("claude" if entry.get("_plain") is True else "")
    if not word:
        return None
    # a session from another config dir is only found there - and the dir it
    # should run in is its record's: the one it runs in now may be the wrong one
    conf = rec["auth"]["config_dir"] if rec and rec["auth"] else str(entry.get("configDir", "") or "")
    return "cd %s && %s%s --resume %s" % (shlex.quote(str(entry["cwd"])), starts.env(conf), word,
                                          shlex.quote(entry["sessionId"]))


def start_word(entry):
    """The word restore_command's line starts this session with."""
    if is_codex(entry):
        return "codex"
    rec = _start_of(entry) if _resumable(entry) else None
    return rec["word"] if rec and rec["word"] and not starts.why_held(rec) else "claude"


def own_start(entry):
    """What starts a session whose launcher picks it, or "": printed, never
    typed - it names no session, so it could open another conversation."""
    rec = _start_of(entry) if _resumable(entry) and not is_codex(entry) else None
    return f"cd {shlex.quote(str(entry['cwd']))} && {rec['word']}" if rec and rec["own"] else ""


def held_too(path=None):
    """The way to open what a restore holds, of the save it read."""
    return ("to open all that is held, with plain claude: ccwho restore"
            + (f" --from {shlex.quote(path)}" if path else "") + " --open --plain")


def held_note(entry, way=False):
    """Why ccwho does not start this saved session itself, and what to do, or
    "". A plain `claude` would run it on another account, and nothing would say so.
    `way`: with the line that does it all the same, for this one session."""
    if not _resumable(entry) or entry.get("_plain") is True or is_codex(entry):
        return ""
    rec = _start_of(entry)
    why = starts.why_held(rec)
    plain = f", or with plain claude: {restore_command(dict(entry, _plain=True))}" if way else ""
    if why == "own":
        return f"its launcher picks its own session - start it yourself: {own_start(entry)}"
    if why == "word":
        return (f"it ran on {_account_name(rec['auth'], rec)}, and its start command is not known"
                f" - start it yourself{plain}")
    if why == "account":
        line = (f": cd {shlex.quote(str(entry['cwd']))} && {rec['maybe']} --resume {entry['sessionId']}"
                if rec.get("maybe") else "")
        return (f"which account it should run on is not certain - start it yourself{line}{plain}")
    return ""


NO_TERMINAL = "Codex thread(s) whose terminal is not known"


def manifest_entries(manifest):
    """Claude Code sessions out of a manifest read off disk. Tolerates anything: a file that
    predates a format change must degrade to 'nothing saved', never a traceback. No Codex
    thread: a list open since before those were saved asks this one, and would start each."""
    sessions = manifest.get("sessions") if isinstance(manifest, dict) else None
    return [s for s in sessions if isinstance(s, dict)] if isinstance(sessions, list) else []


def saved_entries(manifest):
    """manifest_entries, and the Codex threads after them."""
    threads = manifest.get("codex") if isinstance(manifest, dict) else None
    # what it is, its list says: nothing may take one for a Claude session
    return manifest_entries(manifest) + [dict(t, kind="codex") for t in (
        threads if isinstance(threads, list) else ()) if isinstance(t, dict) and "sessionId" in t]


def manifest_name(now=None):
    """ISO-ish and lexicographically sortable, so newest_manifest needs no stat."""
    return time.strftime("%Y-%m-%dT%H%M.json",
                         time.localtime(time.time() if now is None else now))


def newest_manifest(names):
    found = sorted(n for n in (names or []) if n and _MANIFEST_NAME.match(n))
    return found[-1] if found else None


def boot_time(text):
    """When the Mac last started, from `sysctl -n kern.boottime`, or None."""
    m = re.search(r"\bsec\s*=\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def save_points(saves, live_ids=(), booted=None):
    """Every save `o` can reopen, newest first.

    `saves` is (file name, manifest) pairs; a manifest that could not be read is
    None, and is listed with count None rather than dropped - a save that has
    gone missing from the list is one nobody knows to look for.

    The autosave keeps writing after a restart, so the newest save can hold
    only what was started since (the loops, first). The last save from BEFORE
    the restart is the fleet the restart took away: it is marked.
    """
    live = set(live_ids or ())
    points = []
    for name, man in saves or ():
        if not (name and _MANIFEST_NAME.match(name)):
            continue
        at = man.get("savedAt") if isinstance(man, dict) else None
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            try:
                at = int(time.mktime(time.strptime(name, "%Y-%m-%dT%H%M.json")))
            except ValueError:
                at = None
        # a string, or it is not a session: one damaged entry must not stop the menu
        sids = ({e.get("sessionId") for e in saved_entries(man)
                 if isinstance(e.get("sessionId"), str) and e.get("sessionId")}
                if isinstance(man, dict) else None)
        running = len(sids & live) if sids is not None else 0
        # what a restore leaves where it ran (no_window): not "to reopen" - by
        # the first entry of an id, as restore opens it
        first = {e["sessionId"]: e for e in first_entries(saved_entries(man))
                 if isinstance(e.get("sessionId"), str) and e.get("sessionId")}
        away = {sid for sid, e in first.items() if left_by_restore(e)} - live
        points.append({"name": name, "at": at,
                       "count": len(sids) if sids is not None else None,
                       "running": running, "left": len(away),
                       "to_open": len(sids) - running - len(away) if sids is not None else 0,
                       "before_reboot": False})
    points.sort(key=lambda p: p["name"], reverse=True)
    if booted:
        for p in points:
            # a save it cannot read cannot bring the fleet back: not that one
            if p["at"] is not None and p["at"] < booted and p["count"] is not None:
                p["before_reboot"] = True
                break
    return points


def _when(at, now):
    """today 12:22, yesterday 18:04, or Thu 24 Sep 09:10 - local time."""
    t, day = time.localtime(at), time.localtime(now)
    if t[:3] == day[:3]:
        return "today " + time.strftime("%H:%M", t)
    if t[:3] == time.localtime(now - 86400)[:3]:
        return "yesterday " + time.strftime("%H:%M", t)
    return time.strftime("%a %d %b %H:%M", t)


def save_point_line(point, now=None, booted=None):
    """One line of the `o` menu: when, how many, and what reopening it would do."""
    now = time.time() if now is None else now
    when = _when(point["at"], now) if point.get("at") is not None else point.get("name", "?")
    n = point.get("count")
    if n is None:
        return f"{when}   unreadable"
    what = f"{n} session{'' if n == 1 else 's'}"
    running, to_open = point.get("running", 0), point.get("to_open", n)
    # what a restore leaves (Claude Desktop's, a program's) is not "to reopen",
    # and gets no words of its own: the menu shows 94 cells, and the mark of
    # the save before the restart must stay in them (review 3 of env-panes)
    left = point.get("left", 0)
    if n and not to_open and not left:
        what += " · all running"
    elif running:
        what += f" · {running} running, {to_open} to reopen"
    elif left:
        what += f" · {to_open} to reopen"
    mark = ""
    if point.get("before_reboot"):
        mark = "   ← last save before the restart" + (
            f" ({_when(booted, now)})" if booted else "")
    return f"{when}   {what}{mark}"


def manifest_transcript_finder(manifest):
    """transcript_for for check_manifest: a saved session from another config dir
    has its transcript under that dir, not under the known roots."""
    homes = {e["sessionId"]: e.get("codexHome") for e in saved_entries(manifest) if is_codex(e)
             and isinstance(e["sessionId"], str)}
    dirs = [e.get("configDir") for e in saved_entries(manifest)
            if isinstance(e.get("configDir"), str) and e.get("configDir")]
    roots = all_roots({"_extra_roots": dirs})
    return lambda sid: _codex_rollout(homes[sid], sid) if sid in homes else transcript_path(sid, roots=roots)


def _codex_rollout(home, thread):
    """A Codex thread's transcript, or None: what `codex resume` needs of it."""
    found = glob.glob(os.path.join(glob.escape(home if isinstance(home, str) and home else codex_home()),
                                   "sessions", "*", "*", "*", f"rollout-*-{thread}.jsonl"))
    return found[0] if found else None


def check_manifest(manifest, problem_of):
    """Would this manifest actually restore? Returns (ok, problems, left, ready):
    problems [(name, why)], left [(entry, why)] - what `restore --open` leaves
    where it ran - and ready, the entries it would reopen.

    Pure: the caller injects `problem_of(entry)` - why that one saved session
    would not resume, or "" (the caller's resume_problem: the one `--open` and
    `ccwho open` ask). Each entry is sorted by sort_saved, the first of each id
    (first_entries): `--check` says what `--open` does (the owner, 2026-10-06).
    Answers the only question that matters before a reboot, and answers it
    while you can still fix it.

    An EMPTY manifest fails. "Nothing to restore" is the exact shape of the bug
    this tool exists to prevent, so it must never read as a clean bill of health.
    """
    entries = first_entries(saved_entries(manifest))
    if not entries:
        return (False, [("(manifest)", "no sessions in it - run `ccwho save` while they are open")],
                [], [])
    problems, left, ready = [], [], []
    for e_ in entries:
        kind, why = sort_saved(e_, problem_of)
        if kind in ("left", "held"):
            left.append((e_, why))
        elif kind == "open":
            ready.append(e_)
        else:
            problems.append((saved_name(e_), why))
    return (not problems), problems, left, ready


def saved_name(entry):
    """A saved session as restore names it: its project, else its id."""
    return str(entry.get("project") or entry.get("sessionId") or "?") + (" (codex)" if is_codex(entry) else "")


def sort_saved(entry, problem_of):
    """What `restore --open` does with one saved session that is not running -
    and so what `--check` says it will: ("unusable", why) - no resume line
    builds; ("left", why) - Claude Desktop or a program ran it (no_window);
    ("gone", why) - `problem_of(entry)` says it would not resume; ("held", why)
    - what starts it on its own account is not known (held_note); else
    ("open", "")."""
    if not _resumable(entry):
        return "unusable", "no resume line can be built (bad session id, or no cwd)"
    away = no_window(entry)
    if away:
        return "left", away
    why = problem_of(entry)
    if why:
        return "gone", why
    held = held_note(entry)
    return ("held", held) if held else ("open", "")


def first_entries(entries):
    """The first saved entry of each session id, as `restore --open` takes them:
    one process per transcript, however the manifest got two. An id that
    cannot be a key - a damaged entry - is its own."""
    seen, out = set(), []
    for e_ in entries:
        sid = e_.get("sessionId", "")
        try:
            if sid in seen:
                continue
            seen.add(sid)
        except TypeError:
            pass
        out.append(e_)
    return out


def left_by_restore(entry):
    """Why `restore --open` leaves this saved session where it ran (no_window),
    or "". Only one it could reopen: one with no resume line is a problem,
    wherever it ran - so --check, the `o` menu and --open say the same. Held
    sessions (held_note) are left too."""
    return (no_window(entry) or held_note(entry)) if _resumable(entry) else ""


def no_window(entry):
    """Why a saved session had no terminal window to put back, or "".

    2026-10-05: `o` after a reboot opened two Claude Desktop sessions, idle for
    days, in new iTerm2 windows. A restore puts back what was in a terminal;
    the rest stays where it was, and `ccwho open <id>` opens one (choice A).
    Only what started it says so. An empty saved tty proves nothing: a save
    whose ps could not be read records every session with none, and they
    reopen as before (review 1 of env-panes)."""
    if not isinstance(entry, dict):
        return ""
    ep = entry.get("entrypoint")
    if ep == "claude-desktop":
        return "it ran in Claude Desktop"
    if ep in ccwho_index.AGENT_ENTRYPOINTS:
        return "a program ran it"
    return ""


def entry_problem(entry, cwd_exists, transcript_for):
    """Why this one saved session would NOT resume, or "" if it would.

    One answer for `--check` and `--open`: when only the check asked, a restore
    opened eight windows the check had already failed. A held session
    (held_note) is none: it is saved, and said.
    """
    if not _resumable(entry):
        return "no resume line can be built (bad session id, or no cwd)"
    if not isinstance(entry.get("cwd", ""), str):
        return "its saved cwd is not a path"
    if not cwd_exists(entry.get("cwd", "")):
        return "cwd is gone: %s" % entry.get("cwd", "")
    if not transcript_for(entry.get("sessionId", "")):
        return "transcript is gone - nothing left to resume"
    return ""


def render_restore(manifest, color=True, width=None, links=False, live=None, path=None):
    """The post-reboot view: what was open, what it was about, how to get it back.
    `live`: session id -> its row, for each that runs now - those get no
    resume line. `path`: the save, when it was named (--from)."""
    c = _C if color else {k: "" for k in _C}
    live = live or {}
    entries = saved_entries(manifest)
    m = manifest if isinstance(manifest, dict) else {}
    when = m.get("savedAt")
    stamp = ""
    if isinstance(when, (int, float)):
        stamp = time.strftime(" (saved %a %d %b %H:%M)", time.localtime(when))
    out = []
    if not entries:
        return "ccwho restore: no sessions in the manifest%s\n" % stamp

    out.append("%s%d session%s to restore%s%s\n" % (
        c["bold"], len(entries), "" if len(entries) == 1 else "s", stamp, c["reset"]))
    any_held = False
    for i, s_ in enumerate(entries, 1):
        cmd = restore_command(s_)
        name = (_text(s_.get("project")) or "?") + (" (codex)" if is_codex(s_) else "")
        head = "%s%2d. %s%s" % (c["bold"], i, osc8(name, open_url(s_), links), c["reset"])
        was = _text(s_.get("tty"))
        away = left_by_restore(s_)
        held = held_note(s_) if away else ""
        out.append("%s  %s%s%s\n" % (head, c["dim"], "--open leaves it" if held
                                      else f"{away} - --open leaves it" if away
                                      else ("was " + was) if was else "", c["reset"]))
        # BOTH halves, because neither alone identifies a session. Measured on a real
        # 17-session fleet: `topic` (the latest turn) read "/compact", "go ahead" and
        # "let's try 2-4" for 3 of them, while `first` read "rebuild the index" for 1.
        opened = _text(s_.get("first")).strip()
        latest = _text(s_.get("topic")).strip()
        w = (width or 100) - 14
        if opened and latest and opened != latest:
            out.append("      %sopened:%s %s\n" % (c["dim"], c["reset"], truncate(opened, w)))
            out.append("      %slatest:%s %s\n" % (c["dim"], c["reset"], truncate(latest, w)))
        elif opened or latest:
            out.append("      %s\n" % truncate(latest or opened, (width or 100) - 6))
        ask = _text(s_.get("ask"))
        if ask:
            out.append("      %sASKED YOU: %s%s\n" % (
                c["asks"], truncate(ask, (width or 100) - 17), c["reset"]))
        sid = _text(s_.get("sessionId"))
        if sid and sid in live:
            # it runs: `claude --resume` on it starts a second process on one
            # transcript - `ccwho open` goes to it instead, as resolve_open
            # decides, or says a program runs it: then that is all there is
            program = resolve_open(sid, [live[sid]], [])[0] == "program"
            how = "a program runs it" if program else f"ccwho open {sid}"
            out.append("      %srunning now - %s%s\n" % (c["dim"], how, c["reset"]))
        elif cmd:
            out.append("      %s%s%s\n" % (c["dim"], cmd, c["reset"]))
        elif held:
            out.append("      %s%s%s\n" % (c["dim"], held, c["reset"]))
            any_held = True
        else:
            # kept visible rather than dropped: a session you cannot reopen from here
            # is exactly the one you would otherwise spend an hour hunting for.
            out.append("      %sno resume line (bad id or no cwd) - find it with: claude --resume%s\n"
                       % (c["dim"], c["reset"]))
    if any_held:
        out.append("\n%s%s%s\n" % (c["dim"], held_too(path), c["reset"]))
    skipped = m.get("skipped") if type(m.get("skipped")) is int else 0
    why = m.get("skippedWhy")
    if skipped and isinstance(why, dict) and why:
        # a manifest from before skippedWhy only ever skipped for the one reason
        reasons = "; ".join("%s %s" % (n, w) for w, n in sorted(why.items()))
        out.append("\n%s%d live session(s) not saved - they could not be resumed: %s%s\n"
                   % (c["dim"], skipped, reasons, c["reset"]))
    elif skipped:
        out.append("\n%s%d live session(s) could not be captured (no id or no cwd)%s\n"
                   % (c["dim"], skipped, c["reset"]))
    return "".join(out)


def _text(value):
    """A saved value as text: a manifest is read off disk, and a value of
    another type is shown as nothing, never raised on (review 9 of env-panes)."""
    return value if isinstance(value, str) else ""


_TITLE_MARK = re.compile(r"^[^\w\s]+(\s+|\Z)")


def title_key(title):
    """A tab title without the status mark Claude Code puts in front of it.
    Measured: "✳ topic" at rest, "◐ topic" and "◑ topic" while it works - the
    mark when a save ran need not be the mark iTerm2 restored. A title off
    disk that is not text has none."""
    return _TITLE_MARK.sub("", (title if isinstance(title, str) else "").strip()).strip()


def match_panes(entries, panes, idle, saved=None):
    """sessionId -> the unique id of the live pane to resume it in.

    panes: tty -> {"pane", "name"}, iTerm2 now. idle: the ttys at a bare shell.
    Only an idle pane is ever chosen - a command typed into a program, or into
    a prompt someone is using, is worse than a new window.

    First by the pane id the save recorded, which iTerm2 keeps when it restores
    its windows. Then, for a pane restored some other way (a new id), by the tab
    title (title_key: the status mark in front does not count) - but only when
    exactly one saved session and exactly one pane, busy or not, have it, and
    that pane is idle. `saved` is the whole manifest (default: entries): a
    session that is not being opened still makes its title ambiguous.

    A pane id found on two ttys matches nothing: iTerm2 does not promise ids are
    unique, and one saved session written into two panes is two processes on
    one transcript.
    """
    ids = [p.get("pane") for p in (panes or {}).values() if p.get("pane")]
    names = {p["pane"]: title_key(p.get("name", "")) for p in (panes or {}).values()
             if p.get("pane") and ids.count(p["pane"]) == 1}
    live = {p["pane"] for tty, p in (panes or {}).items()
            if tty in (idle or ()) and p.get("pane") in names}
    saved_titles = [title_key(o.get("tabTitle")) for o in (saved if saved is not None
                                                          else entries) or []]
    got, used = {}, set()
    for e_ in entries or []:
        uid = e_.get("pane")
        uid = uid if isinstance(uid, str) else ""       # off disk: text, or no pane
        if uid in live and uid not in used:
            got[e_.get("sessionId", "")] = uid
            used.add(uid)
    for e_ in entries or []:
        if e_.get("sessionId", "") in got:
            continue
        title = title_key(e_.get("tabTitle"))
        if not title or saved_titles.count(title) != 1:
            continue
        same = [u for u, name in names.items() if name == title]
        if len(same) == 1 and same[0] in live and same[0] not in used:
            got[e_.get("sessionId", "")] = same[0]
            used.add(same[0])
    return got


def match_rex_panes(entries, panes, idle, saved):
    """sessionId -> the live Rex pane (terms.Rex.panes_by_tty) to resume it in: the
    one its save names, when a bare shell is at its prompt there (`idle`) and no
    other session of the save (`saved`) names it too."""
    named = {}
    for e_ in saved or []:
        if isinstance(e_.get("rexPane"), str):
            sid = e_.get("sessionId")           # a damaged entry's may be no key
            named.setdefault(e_["rexPane"], set()).add(sid if isinstance(sid, str) else "")
    live = {p["pane"]: p for tty, p in (panes or {}).items() if tty in (idle or ())}
    return {e_["sessionId"]: live[e_["rexPane"]] for e_ in entries or []
            if isinstance(e_.get("sessionId"), str) and isinstance(e_.get("rexPane"), str) and e_["rexPane"] in live
            and len(named.get(e_["rexPane"], ())) == 1}


def open_script(app, entries, fill=None):
    """AppleScript that reopens each restorable session in `app` (a terms.App):
    in the pane `fill` names for it (sessionId -> pane unique id; iTerm2 only),
    else in a new window (App.open_script, which says how).

    An entry whose resume line cannot be built is DROPPED rather than emitted
    broken: a window that opens onto a failed command is worse than no window.
    """
    fill = fill or {}
    items = [(fill.get(e_.get("sessionId", "")), cmd)
             for e_ in entries or [] for cmd in [restore_command(e_)] if cmd]
    return app.open_script(items)


# -------------------------------------------------------------------- assemble

def parent_map(ps_output):
    """pid -> ppid, from the ps output collect already takes."""
    out = {}
    for pid, ppid, _cmd in procs.ps_rows(ps_output):
        try:
            out[int(pid)] = int(ppid)
        except (TypeError, ValueError):
            continue
    return out


def command_map(ps_output):
    """pid -> command, so a window can be asked what it is showing."""
    out = {}
    for pid, _ppid, cmd in procs.ps_rows(ps_output):
        try:
            out[int(pid)] = cmd
        except (TypeError, ValueError):
            continue
    return out


# The daemon's own processes: they run a session, they do not show one.
_NOT_A_VIEWER = re.compile(r"\bclaude\s+(bg-spare|bg-pty-host|daemon)\b")


def is_viewer(command, session_id=""):
    """Is this process a terminal SHOWING a session?

    `claude --resume`, `claude attach <id>`, plain `claude` - yes. The daemon
    and its helpers run sessions without showing them, and a shell is just a
    shell: a session started with `claude --bg` from a prompt has that shell as
    an ancestor, and jumping to its window puts you in front of a terminal that
    knows nothing about the session.
    """
    cmd = (command or "").strip()
    if not cmd or _NOT_A_VIEWER.search(cmd):
        return False
    if is_attach_to(cmd, session_id):
        return True
    head = os.path.basename(cmd.split()[0].strip("-"))
    return head == "claude"


def attached_ttys(session_id, ttys, commands, sessions=None):
    """The terminals running `claude attach <id|name>`, in ps order.

    An attach can be anywhere - it is not an ancestor of the session it shows -
    so it is looked for by name rather than walked to.
    """
    if not session_id:
        return []
    # only a command with "attach" in it can be one (is_attach_to): every
    # process for every row was 43,472 regex builds a scan (2026-11-25)
    return [ttys[pid] for pid, cmd in (commands or {}).items()
            if "attach" in (cmd or "") and is_attach_to(cmd, session_id, sessions)
            and ttys.get(pid)]


def owning_tty(pid, parents, ttys, titles, depth=12, commands=None,
               session_id="", sessions=None):
    """The terminal a session is DISPLAYED in, which is not always its own.

    Measured on a session running under the Claude Code daemon:

        28087  claude bg-spare      ttys042   <- what `claude agents` reports
        27890  claude bg-pty-host
        27713  claude daemon run
         1378  claude --resume      ttys000   <- the window on screen

    The feed names a background process on a tty no window owns, while the
    session is plainly in front of you. Its ancestor is the terminal showing
    it, so walk up to a tty a terminal app shows. A `claude attach` shows it
    too, from anywhere.

    `titles` is the set of ttys the terminal apps show - collect() passes what
    survey() says of the running ones, from ps. With none, nothing is known
    about windows and the session's own tty stands - never a guess dressed as
    an answer.

    `sessions` are the running sessions: an attach by name is to the one
    background session that name finds (attach_target).

    Of the terminals showing it, the first in a window: an attach before an
    ancestor, in ps order. With none in a window, the first there is.
    """
    viewers = attached_ttys(session_id, ttys, commands, sessions)
    seen = set()
    while pid and pid not in seen and depth > 0:
        seen.add(pid)
        depth -= 1
        tty = ttys.get(pid, "")
        # Only a process that SHOWS the session counts. Without commands to
        # look at, the old rule stands rather than reporting no window.
        if tty and (commands is None or is_viewer(commands.get(pid, ""), session_id)):
            viewers.append(tty)
        pid = parents.get(pid)
    return next((tty for tty in viewers if not titles or terms.short_tty_full(tty) in titles),
                viewers[0] if viewers else "")


def windowed(tty, titles, blind=()):
    """Is there a terminal window to go to?

    True, False, or None for "we could not tell". The third matters: iTerm2 shut
    is not every session losing its window, and saying so would put "no window"
    on every row at the moment the answer is least reliable.

    `titles` is any collection of the ttys the terminal apps show - collect()
    passes what survey() says of the running ones, from ps; the tab names are
    only a label now. None of them showing a window is not knowing: an app that
    runs with no window cannot tell (so iTerm2 with no pane, and Terminal.app,
    which runs on with its last window closed). `blind`: ttys an app that is
    not running keeps (iTerm2's daemon keeps its shells) - not known, whatever
    the other apps show.

    Found by a session running as `claude bg-spare` - alive, with a tty, and no
    window anywhere. Clicking it did nothing and said nothing.
    """
    if not titles:
        return None
    if not tty:
        return False
    if terms.short_tty_full(tty) in blind:
        return None
    return terms.short_tty_full(tty) in titles


def entrypoint_of(session, head, tail):
    """Who started a session: the session file says, and so does every transcript
    record - the agents feed does not. The session file wins: it is the process
    running now. Else the newest record, as in the index: a session a program
    started and you resumed at a terminal is yours now."""
    if session.get("entrypoint"):
        return str(session["entrypoint"])
    for d in reversed(as_records(head) + as_records(tail)):
        if isinstance(d.get("entrypoint"), str) and d["entrypoint"]:
            return d["entrypoint"]
    return ""


def needs_you(rows):
    """`ccwho ls --needs-you`: the rows the live list shows in NEEDS YOU and
    STUCK, by ccwho's own state (UI_GROUPS) - a program's session waits on the
    program, and work left running alone is no question to you (the owner's
    CLI revamp, 2026-10-06)."""
    groups = dict(UI_GROUPS)
    wanted = set(groups.get("NEEDS YOU", ())) | set(groups.get("STUCK", ()))
    return [r for r in rows if r.get("attention") in wanted]


def is_program(row):
    """Did a program start this row's session? Its entrypoint says so, and a
    row's state may say only "stuck"; a row that already says "program" is one."""
    return (row.get("entrypoint") in ccwho_index.AGENT_ENTRYPOINTS
            or row.get("attention") == "program")


def no_window_note(row):
    """What Enter says on a live row with no window to go to. Never a resume
    line: it runs, and `claude --resume` on it starts a second process on one
    transcript (resolve_open) - where it runs is what you can act on."""
    sid = row.get("sessionId", "")
    if is_program(row):
        # resuming it would be a second process in a conversation the program runs
        return f"{brief.short_id(sid)} has no window - a program runs it."
    tty = row.get("tty", "")
    return f"{brief.short_id(sid)} has no window" + (f" - {terms.no_app(tty)}" if tty else "")


def _park_holds(parked_at, ts):
    """Is the row still where you parked it - its time not after the park's? A
    new turn moves a row's time on. An ask's row is as old as the ask, so a park
    holds until a new ask: also one the list made at the newest turn's time,
    before rows took the ask's (issue #54)."""
    return parked_at == ts or (type(parked_at) in (int, float)
                               and type(ts) in (int, float) and parked_at >= ts)


def build_row(session, head, tail, mtime, now=None, orphan_count=0, work=0, tty="",
              tab_title="", reviewed=None, windowed=None, dead_loops=(), terminal="",
              parks=None, carried="", carried_ts=None, told=None, carried_box=None):
    """One display row from one session's data. Pure: no disk, no subprocess.
    `carried`: the ask that stands, when the tail is too short to show it, and
    `carried_ts` when it was first made (carried_ask). `told`: what _asks_of
    said of this tail (told_of), or None to read it here.

    collect() used to inline this, which hid the wiring - notably which clock
    `since` reads from - behind functions that only run against a live machine.
    """
    first = extract_topic(head, strict=True)["first"] or extract_topic(head)["first"]
    last = (extract_topic(tail, strict=True)["last"]
            or extract_topic(head, strict=True)["last"] or first
            or extract_topic(tail)["last"])
    status = session.get("status", "?")
    # An error it stopped on. Claude Code tries again a few times first; from
    # about 2.1.325 it writes no turn end after it, so a background command
    # kept it in BUSY (public wifi, 2026-11-24): the error ends the turn
    failed = api_error(tail)
    spoke, ask, ask_ts, limit = standing_ask(tail, told)
    if carried and not spoke:
        # the book saw it first, and a limit line does not stand in for it
        # (review, 2026-11-09)
        ask, ask_ts = ((carried, carried_ts) if not ask or limit
                       else _carry_on(carried, carried_ts, ask, ask_ts))
    # A question it asked you outranks whatever the feed says, in both
    # directions: the transcript gains the question the moment it is asked, and
    # gains your answer the moment you give it.
    # a call auto mode blocked, with the turn over: its box waits on you
    # (`carried_box`: carried_box's answer, or None to read the tail alone)
    box = ((blocked_call(tail) if carried_box is None else carried_box)
           if turn_ended(tail) else "")
    if is_asking_you(tail) or box:
        attention = "blocked"
    elif status == "waiting":
        attention = waiting_kind(tail)
        if attention == "ready":  # not a state of its own
            # not a state of its own: decided like any other non-busy session
            attention = "asks" if ask else ("stuck" if dead_loops else
                                            "running" if work else "stopped")
    elif status != "busy" and ask:
        attention = "asks"
    elif status == "busy" and (failed or turn_ended(tail)):
        # The turn is over and a background task keeps the feed on `busy`. The
        # task will wake the session, so an ended turn alone is not news - only
        # a question is. Found on a wait loop that could never end, hiding a
        # question in BUSY for 26 hours. A loop that cannot end will never wake
        # it: then it is stuck, not running. An error ends a turn too.
        attention = "asks" if ask else ("stuck" if dead_loops else "running")
    elif status == "busy":
        attention = "busy"
    else:
        # Not busy and not asking: either it stopped, or it is waiting on work -
        # work that can never end is stuck, whatever the feed says between turns
        attention = "stuck" if dead_loops else ("running" if work else "stopped")
    # The work under it may wake it later, with a task notification, but the
    # turn it was on is lost: you want to know now (public wifi, 2026-11-24).
    # "running" is only ever reached with no ask and no loop that cannot end.
    if failed and attention == "running":
        attention = "stopped"
    # busy before a program or a park names it otherwise: each request renews
    # its cache, so its cache mark says its size only (cache_mark)
    working = attention == "busy"
    ts = last_turn_ts(tail)
    # Anything that finished a turn you have not looked at since is worth
    # reviewing - that is most of what a session ever asks of you. Looking at it
    # drops it out; the session doing more work brings it back, because its last
    # turn then lands after the one you dismissed.
    if attention == "stopped" and ts and (reviewed or {}).get(
            session.get("sessionId", "")) != ts:
        attention = "review"
    # A program started it, so the program answers it: an unanswered tool call is
    # the program's to answer, and no window is how it was born. Its own state,
    # so nothing that counts what needs you can count it.
    # A loop that can never end is the exception: the program waits on it too.
    ep = entrypoint_of(session, head, tail)
    if ep in ccwho_index.AGENT_ENTRYPOINTS and attention != "stuck":
        attention = "program"
    if attention == "asks" and ask_ts is not None:
        # an ask's row is as old as the ask, and a park on it holds until a new
        # one: a peer's or a task's turn since does not end it (issue #54)
        ts = ask_ts
    # You parked it at this turn: it waits for you to want it (load_parks). A
    # program's session is never yours to park - nothing in it waits on you.
    park = (parks or {}).get(session.get("sessionId", ""))
    park_note = park_was = ""
    if ts and park and _park_holds(park["ts"], ts) and attention != "program":
        park_note, park_was, attention = park["note"], attention, "parked"
    # The recap comes off the windows this function was already given: the list's
    # second line is "what is this about", and the harness already answered it.
    recs = as_records(head) + as_records(tail)
    r = brief.recap(recs)
    has_window = windowed
    cached = cache_state(tail)
    cache, cache_warn = cache_mark(cached, "busy" if working else attention, now=now)
    row = {
        "windowed": has_window,
        "kind": session.get("kind", ""),
        "entrypoint": ep,
        "project": project_of(session.get("cwd", "")),
        "status": status,
        "attention": attention,
        "waitingFor": session.get("waitingFor", ""),
        "name": session.get("name", "?"),
        "title": extract_title(tail) or extract_title(head),
        "doing": box or extract_doing(tail),
        "ask": ask,
        "api_error": failed,
        "since": since(ts if ts is not None else mtime, now=now),
        "ts": ts,
        "topic": last,
        "first": first,
        "age": age(session.get("startedAt"), now=None if now is None else int(now * 1000)),
        "orphans": orphan_count,
        "dead_loops": list(dead_loops),
        "work": work,
        "tty": tty,
        "tab_title": tab_title,
        # the app whose tab shows it (terms.App.key), "" when no app ccwho knows does
        "terminal": terminal,
        "parked": [],           # collect fills it: terminals that parked this job
        # parked in ccwho (attention "parked"): your note, and its state unparked
        "park_note": park_note,
        "park_was": park_was,
        "recap": r["text"],
        "recap_ts": r["ts"],
        "recap_age": brief.age_between(r["ts"], now_iso(now)) if r["ts"] else "",
        "turns_since_recap": brief.turns_since(recs, r["ts"]),
        "pid": session.get("pid"),
        "sessionId": session.get("sessionId", ""),
        "cwd": session.get("cwd", ""),
        # set only for a session found in another config dir: attach and resume
        # have to run there, or claude answers that it has no such session
        "configDir": session.get("configDir", ""),
        # who named it: user, auto or derived. `user` makes it a role in the directory
        "nameSource": session.get("nameSource", ""),
        "purpose": "",          # what that role is for, as its brief says it; collect fills it
        # what started it, the account it should run on when that is not the one
        # it runs on, and that one (note_starts); collect() fills them in
        "start": None,
        "start_word": "",
        "account_was": "",
        "account_now": "",
        # the session's work processes and their ports; collect() fills them in
        "procs": 0,
        "ports": [],
        # the size of a large session, and while it waits, its cache's minutes
        "cache": cache,
        "cache_warn": cache_warn,
        # what Compact at limit reads (compact_due): the context, when its
        # cache's hour started (None while no cache holds it), and whether a
        # /compact was typed since
        "ctx": cached["ctx"] if cached else None,
        "cache_at": cached["at"] if cached and cached["ttl"] else None,
        "compact_typed": bool(cached and cached.get("typed")),
    }
    # the text comes from transcripts, the agents feed and tab titles, and goes to
    # a terminal and to agents: nothing in it may start an escape sequence
    row = {k: procs.printable(v) if isinstance(v, str) else v for k, v in row.items()}
    # and a one-line field has one line: a newline in a title printed a line of
    # its own in `ccwho ps` - a fake pid for an agent to kill
    for k in _ONE_LINE:
        if isinstance(row.get(k), str):
            row[k] = " ".join(row[k].split())
    return row


# every row field but the prose ones (recap, topic, first, ask)
_ONE_LINE = ("kind", "entrypoint", "project", "status", "attention", "waitingFor", "name", "title",
             "doing", "since", "age", "tty", "tab_title", "recap_age", "sessionId", "cwd",
             "configDir", "nameSource", "park_note", "park_was")


def project_dirs(roots=None):
    """Every directory a transcript can appear in, across every config root."""
    out = []
    for root in (roots or ccwho_index.config_roots()):
        base = os.path.join(root, "projects")
        try:
            out += [os.path.join(base, name) for name in os.listdir(base)]
        except OSError:
            continue
    return out


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def watch_digest(session_ids, cache=None, roots=None, env=None):
    """What the files say, in one comparable value. Starts no program at all.

    This is what lets the list notice a session needing you within a second.
    Measured on sixteen live sessions: 0.3ms, against 0.23s of CPU to ask claude
    for the session list (it starts a Node process) and 0.57s for a full scan.

    A session that needs you has just written to its transcript - the question
    IS the write. A session that has only just started has no id we know yet,
    but its new file moves the mtime of the directory holding it.

    A session ENDING is not visible here, and does not need to be: nothing that
    has stopped is waiting for you. The scheduled scan picks that up.

    Codex too: an open thread's ask is a write to its rollout, and a new thread
    is a new lock file - its ask showed up to 20 s late, at the next full scan
    (2026-10-01). The rollouts are those of the last scan's Codex rows
    (codex_threads keeps the list): a subagent's thread is held and never a
    row, and its writes would start scans that change nothing. A stat each:
    no glob, nothing read.
    """
    parts = []
    for sid in session_ids:
        path = transcript_path_cached(sid, cache)
        parts.append((sid, _mtime(path) if path else 0))
    for directory in project_dirs(roots or all_roots(cache)):
        parts.append((directory, _mtime(directory)))
    home = codex_home(env)
    locks = os.path.realpath(os.path.join(home, "thread-writer-locks"))
    parts.append((locks, _mtime(locks)))
    watched = (cache or {}).get(f"_codex_watch:{home}")
    for path in watched if isinstance(watched, list) else ():
        if isinstance(path, str):
            parts.append((path, _mtime(path)))
    return tuple(sorted(parts))


def transcript_path_cached(session_id, cache=None):
    """transcript_path globs across every config root - 9.5ms for sixteen
    sessions, which is most of a check that is otherwise free. A transcript does
    not move once it exists, so the answer is worth keeping."""
    if cache is None:
        return transcript_path(session_id)
    paths = cache.setdefault("_paths", {})
    path = paths.get(session_id)
    if path is None:
        # none yet is not kept: a new session's transcript comes 12 to 67 s after
        # its session file (review, 2026-11-05)
        path = transcript_path(session_id, roots=all_roots(cache))
        if path:
            paths[session_id] = path
    return path


# The ask that stands, for each session: a busy session's 1 MiB tail holds about 7
# ended turns, and about half of the asks that stand lie further back (2026-11-05).
# The file is a cache: without it, one read further back gets the same answer.
ASKS_DEEP = 16 * 1024 * 1024            # how far back one read goes
ASKS_REACH = TAIL_BYTES // 2            # the tail surely shows this much of the end
ASKS_STEP = 256 * 1024                  # the file is written when a session grew this much


def asks_path():
    return os.path.expanduser("~/.cache/ccwho/asks.json")


def load_asks(path=None):
    """Session id -> {"ask", "size"}: the size of its transcript at the look that
    found that ask. Never raises: what cannot be read is read again from the
    transcript."""
    try:
        with open(path or asks_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    # an entry with no "ts" is from before the time was kept (carried_ask)
    return {sid: e for sid, e in (data.items() if isinstance(data, dict) else ())
            if isinstance(e, dict) and isinstance(e.get("ask"), str)
            and type(e.get("size")) is int
            and (e.get("ts") is None or type(e["ts"]) in (int, float))}


def save_asks(book, path=None):
    path = path or asks_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(book, fh)
        os.replace(tmp, path)
    except OSError:
        pass                            # the next scan reads it from the transcript


def _records_further_back(path, size):
    """The records of the last ASKS_DEEP bytes of a transcript."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, size - ASKS_DEEP))
            data = fh.read(ASKS_DEEP)
    except OSError:
        return []
    return as_records(data.decode("utf-8", "ignore").splitlines()[1:])


def carried_ask(session_id, tail, book, cache=None, told=None):
    """The ask of an ended turn that stands for this session, from its tail and
    what `book` knows: never a line of a turn still running, nor a limit line - a
    scan sees those, and the book would carry them on (review, 2026-11-05). The
    tail answers when you spoke in it, when it holds the whole transcript, or when
    it reaches back to the last look. Else, one read further back answers, and
    `book` then saves the next look that read. `book` changes only when the ask
    does, or when the session grew by ASKS_STEP.

    Answers (the ask, when it was first made): the time stays over the same ask
    made again, so a park on it holds (issue #54)."""
    spoke, ask, _text, _error, ts = (told if told is not None else _asks_of(tail))[:5]
    path = transcript_path_cached(session_id, cache)
    try:
        size = os.path.getsize(path) if path else None
    except OSError:
        size = None
    if size is None:
        return ask, ts
    entry = book.get(session_id)
    grew = size - entry["size"] if entry else None
    # an entry from before the time was kept: one read back finds its time
    old = entry is not None and "ts" not in entry
    if not spoke and size > TAIL_BYTES:
        if old or grew is None or not 0 <= grew <= ASKS_REACH:
            deep_spoke, ask, _text, _error, ts = _asks_of(_records_further_back(path, size))[:5]
            if old and 0 <= grew <= ASKS_REACH and not (deep_spoke or ask):
                # further back than that read: it stands, its time not known
                # (review, 2026-11-09)
                ask = entry["ask"]
        else:
            # the tail reaches back to the last look, and you did not speak since
            ask, ts = (_carry_on(entry["ask"], entry["ts"], ask, ts) if ask
                       else (entry["ask"], entry["ts"]))
    if old or grew is None or entry["ask"] != ask or not 0 <= grew < ASKS_STEP:
        book[session_id] = {"ask": ask, "size": size, "ts": ts}
    return ask, ts


def boxes_path():
    return os.path.expanduser("~/.cache/ccwho/boxes.json")


def load_boxes(path=None):
    """Session id -> {"box", "size"}: the box auto mode left (blocked_call), and
    the size of the transcript at the look that found it. Never raises."""
    try:
        with open(path or boxes_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {sid: e for sid, e in (data.items() if isinstance(data, dict) else ())
            if isinstance(e, dict) and isinstance(e.get("box"), str)
            and type(e.get("size")) is int}


def save_boxes(book, path=None):
    path = path or boxes_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(book, fh)
        os.replace(tmp, path)
    except OSError:
        pass                            # the next scan reads it from the transcript


def carried_box(session_id, tail, book, cache=None):
    """The box over a call auto mode blocked that stands for this session (see
    blocked_call), also when the turns since - a peer's, a task's - fill more
    than the tail (review, 2026-12-20: 4 of 24 real boxes stood over 1.8 to 8.7
    MiB). Made as carried_ask is: the tail answers when it settles the box or
    holds the whole transcript; else the book, when the tail reaches back to its
    last look; else one read further back. `book` changes when the box does, or
    when the session grew by ASKS_STEP."""
    settled, box = _box_of(tail)
    path = transcript_path_cached(session_id, cache)
    try:
        size = os.path.getsize(path) if path else None
    except OSError:
        size = None
    if size is None:
        return box
    entry = book.get(session_id)
    grew = size - entry["size"] if entry else None
    if not settled and size > TAIL_BYTES:
        if grew is not None and 0 <= grew <= ASKS_REACH:
            box = entry["box"]          # nothing since the last look settles it
        else:
            box = _box_of(_records_further_back(path, size))[1]
    if grew is None or entry["box"] != box or not 0 <= grew < ASKS_STEP:
        book[session_id] = {"box": box, "size": size}
    return box


# What you have already looked at, and up to when. Keyed by session, valued by
# the turn you dismissed - so the session doing more work brings it back all by
# itself, with no transition to track.
REVIEWED_CAP = 500          # sessions end; this file must not grow for ever


def reviewed_path():
    return os.path.join(os.path.expanduser("~"), ".ccwho", "reviewed.json")


def load_reviewed(path=None):
    """Never raises: an unreadable file means you have reviewed nothing, which
    shows you more than you wanted rather than less."""
    try:
        with open(path or reviewed_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mark_reviewed(session_id, ts, path=None):
    """Remember that you have seen this session up to this turn."""
    path = path or reviewed_path()
    seen = load_reviewed(path)
    seen.pop(session_id, None)          # re-inserted last: newest at the end
    seen[session_id] = ts
    if len(seen) > REVIEWED_CAP:
        for gone in list(seen)[:len(seen) - REVIEWED_CAP]:
            seen.pop(gone)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(seen, fh)
        os.replace(tmp, path)
    except OSError:
        pass                            # a dismissal is not worth an exception
    return seen


# What you parked: sessions you keep but will not work on now (owner,
# 2026-10-08). Keyed by session, valued by the turn you parked it at and your
# note - so the session writing a new turn ends the park by itself, as a new
# turn ends a dismissal. Going to it ends it too (the list calls unpark).
PARKS_CAP = 500             # sessions end; this file must not grow for ever
PARK_NOTE_MAX = 200         # a note is a line on a row, not a document


def parks_path():
    """Beside ccwho's other files: CCWHO_DIR, or ~/.ccwho."""
    return os.path.join(os.environ.get("CCWHO_DIR") or os.path.expanduser("~/.ccwho"),
                        "parked.json")


def directory_dir():
    """Beside ccwho's other files: CCWHO_DIR, or ~/.ccwho."""
    return os.path.join(os.environ.get("CCWHO_DIR") or os.path.expanduser("~/.ccwho"),
                        "directory")


def load_parks(path=None):
    """{session id: {"ts", "note"}}. Never raises: an unreadable file is no
    parks - every row is shown where it would be - and an entry of another
    shape is left out."""
    try:
        with open(path or parks_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {sid: {"ts": e["ts"], "note": e.get("note", "")} for sid, e in data.items()
            if isinstance(e, dict) and isinstance(e.get("ts"), (str, int, float))
            and not isinstance(e.get("ts"), bool) and isinstance(e.get("note", ""), str)}


def _save_parks(parks, path):
    """True when the parks are on disk: temp + replace, so no reader sees half."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w") as fh:
            json.dump(parks, fh)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)              # a half-written temp file is litter
        except OSError:
            pass
        return False
    return True


def park(session_id, ts, note="", path=None):
    """Park a session at turn `ts`, with a note of one printable line. True when
    it is saved: a park that is not saved comes back on the next scan."""
    path = path or parks_path()
    parks = load_parks(path)
    parks.pop(session_id, None)         # re-inserted last: newest at the end
    note = " ".join(procs.printable(note).split())[:PARK_NOTE_MAX]
    parks[session_id] = {"ts": ts, "note": note}
    for gone in list(parks)[:max(0, len(parks) - PARKS_CAP)]:
        parks.pop(gone)
    return _save_parks(parks, path)


def unpark(session_id, path=None):
    """As if it was never parked. True when that is on disk."""
    path = path or parks_path()
    parks = load_parks(path)
    parks.pop(session_id, None)
    return _save_parks(parks, path)


# ---------------------------------------------- the account, and the start word
#
# The rules are ccwho_starts'; here is what they are asked of: the processes of
# this scan, the shell's history and the names the person gave the accounts.

def starts_dir():
    """Beside ccwho's other files: CCWHO_DIR, or ~/.ccwho. CCWHO_TEST_DIR: where
    a test that names no CCWHO_DIR writes (testkit) - a hot reload in a test
    takes every patch of this module away, and never the environment."""
    return (os.environ.get("CCWHO_DIR") or os.environ.get("CCWHO_TEST_DIR")
            or os.path.expanduser("~/.ccwho"))


def _stat_key(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (path, st.st_ino, st.st_size, st.st_mtime_ns)


_KEPT = {}          # the records, and the history: what each said while its file is the same


def _start_records():
    d = starts_dir()
    key = (d, _stat_key(starts.path(d)) or _stat_key(os.path.join(d, "restore")))
    if _KEPT.get("records", (None,))[0] != key:
        _KEPT["records"] = (key, starts.load(d))
    return _KEPT["records"][1]


def history_path():
    """The shell history ccwho reads, or None. CCWHO_HISTORY names another."""
    given = os.environ.get("CCWHO_HISTORY")
    if given is not None:
        return given or None
    try:
        shell = pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        shell = os.environ.get("SHELL", "")
    return starts.history_file(os.environ, os.path.expanduser("~"), shell)


def _start_history(cache=None):
    """What the history says (starts.History), or None: none to read, no times
    in it, or the person said no. Read again only when the file changed."""
    if starts.is_off(starts_dir()):
        return None
    kept, path = _KEPT if cache is None else cache, history_path()
    key = _stat_key(path) if path else None
    if key is None:
        return None
    if kept.get("_history", (None,))[0] != key:
        kept["_history"] = (key, starts.read_history(path))
    return kept["_history"][1]


def _normal(auth):
    """read_auth's answer with every key, the default config dir as none."""
    if auth is None:
        return None
    conf = auth.get("config_dir") or ""
    if conf and os.path.realpath(conf) == os.path.realpath(os.path.expanduser("~/.claude")):
        conf = ""
    return {"token_fp": auth.get("token_fp") or "", "config_dir": conf}


def _auth_of(pid):
    return _normal(read_auth(pid))


def _account_id(auth):
    """The account as the usage readings name it."""
    return ccwho_usage.account_of({}, os.path.expanduser("~"), auth)["id"]


class _Spent:
    """session id -> the accounts its usage readings name; read when first
    asked, and again when a reading was written."""

    def _read(self):
        d = os.path.join(starts_dir(), "usage")
        key = (d, _stat_key(d))
        if _KEPT.get("spent", (None,))[0] != key:
            by = {}
            for r in ccwho_usage.load_readings(d, time.time()):
                by.setdefault(r.get("session_id"), set()).add(r["first_account"].get("id"))
            _KEPT["spent"] = (key, by)
        return _KEPT["spent"][1]

    def get(self, sid, default=()):
        return self._read().get(sid, default)

    def all(self):
        return {i for ids in self._read().values() for i in ids}


WAS_CELLS = 16              # an account's name in a mark, at most


def _account_name(auth, rec=None):
    """An account in words: the list's name for it, the one you gave it, the
    word that starts it, else what can be said."""
    try:
        aid = _account_id(auth)
    except Exception:       # an odd config dir names no account
        aid = None
    for name in ("usage-names.json", "accounts.json"):
        known = starts.read_json(os.path.join(starts_dir(), name))
        said = known.get(aid) if aid and isinstance(known, dict) else None
        if isinstance(said, str) and said:
            return _cut(_printable(said), WAS_CELLS)
    if rec and rec["word"] not in ("", "claude"):
        return _cut(rec["word"], WAS_CELLS)
    return "other account" if auth["token_fp"] or auth["config_dir"] else "default login"


def booted_at():
    """When the Mac last started, or None. Never raises: it only adds a mark."""
    try:
        r = subprocess.run(["sysctl", "-n", "kern.boottime"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return boot_time(r.stdout) if r.returncode == 0 else None


def _shell_fp():
    """The token account this shell itself exports, "" for none. Never an
    agent's: its shell has the token of the session it works in."""
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    return procs.token_fingerprint(token) if token and agent_id(os.environ) is None else ""


def _own_tty():
    """The terminal this ccwho runs in ("ttys012"), "" for none."""
    for fd in (0, 1, 2):
        try:
            return terms.short_tty_full(os.ttyname(fd))
        except OSError:
            continue
    return ""


def note_starts(sessions, table, commands, ptable=None, cache=None, ttys=None):
    """Bring the records up to this scan (starts.scan), and say what each
    session's row shows: pid -> {"start", "start_word", "account_was",
    "account_now"}. Written only when something changed."""
    cache, ttys = {} if cache is None else cache, ttys or {}
    d, recs, here = starts_dir(), _start_records(), _own_tty()
    known, auths, mine, newest = cache.get("_auths", {}), {}, {}, {}
    for s in sessions:
        sid, pid = s.get("sessionId"), s.get("pid")
        began = _started((table.get(pid) or ("",))[0]) if isinstance(pid, int) else None
        if not isinstance(sid, str) or began is None:
            continue
        # a program starts its sessions again itself: no record, and no mark,
        # but for one you started before it ran it
        program = is_program(s)
        if program and sid not in recs:
            continue
        auth = known.get((pid, began)) or _auth_of(pid)
        if auth is not None:
            auths[(pid, began)] = auth
        mine[pid] = (sid, auth)
        p = {"pid": pid, "start": began, "auth": auth, "args": commands.get(pid, ""),
             "terminal": not program and s.get("kind") != "background",
             "apart": bool(here and ttys.get(pid)) and terms.short_tty_full(ttys[pid]) != here}
        # one session in two processes: the one started last is the one that counts
        if sid not in newest or (newest[sid]["start"], newest[sid]["pid"]) < (began, pid):
            newest[sid] = p
    cache["_auths"] = auths
    if newest:
        history = _start_history(cache)
        ups = () if history is not None else (booted_at(), *(
            _started(table[pid][0]) for pid, (ppid, _s, cmd) in (ptable or {}).items()
            if str(ppid) == "1" and pid in table and "Rex Server.app/" in cmd))

        here_now = [*recs.values(), *({"auth": p["auth"]} for p in newest.values())]
        alone = _only_account(here_now)
        if not alone and not starts.is_several(d) and any(k == "dir" for k, _ in starts.accounts(here_now)):
            starts.note_several(d)      # two tokens may be one, made new: not for ever
        shell_fp = _shell_fp() if alone == "token" else ""

        def change(now_on_disk):
            return starts.scan(now_on_disk, newest, history, restarts=ups, spent=_Spent(),
                               account_id=_account_id, shell_fp=shell_fp)
        new = change(recs)
        if new != recs:
            try:
                starts.update(d, change)
            except OSError:             # a folder it may not write: this scan still says it
                pass
        recs = new
    out = {}
    for pid, (sid, auth) in mine.items():
        rec = recs.get(sid)
        if rec is None:
            continue
        off = starts.moved(rec, auth)
        was = _account_name(rec["auth"], rec) if off else ""
        now = _account_name(auth) if off else ""
        out[pid] = {"start": rec, "start_word": rec["word"],
                    # one name for both: one account in the person's own words
                    "account_was": "" if was == now != "other account" else was,
                    "account_now": "" if now == "other account" else now}
    return out


def keep_account(row):
    """The account this running session is on now is the right one: the mark
    goes. "" when that is on disk, else why it is not."""
    return keep_accounts([row]).get(row.get("sessionId"), "")


def keep_accounts(rows):
    """keep_account for each of these, in one write: session id -> why not, for
    those it could not do."""
    why, now, known, table = {}, {}, _start_records(), None
    for row in rows:
        sid, pid = row.get("sessionId"), row.get("pid")
        auth = _auth_of(pid) if isinstance(pid, int) else None
        if auth is None or not isinstance(sid, str) or not _SESSION_ID.match(sid):
            why[sid] = "could not read which account it runs on - nothing changed"
            continue
        rec = known.get(sid)
        if rec and rec["pid"] == pid:
            began = rec["start"]
        else:
            table = ps_table() if table is None else table
            began = _started((table.get(pid) or ("",))[0])
        now[sid] = {"pid": pid, "start": began or 0, "auth": auth}
    if not now:
        return why
    try:
        done = starts.update(starts_dir(), lambda recs: dict(recs, **{
            sid: dict(starts.keep(recs.get(sid), p), seen=int(time.time())) for sid, p in now.items()}))
        said = "" if done else "could not save: another ccwho is writing - try again"
    except OSError as ex:
        said = f"could not save: {ex.strerror or type(ex).__name__}"
    return dict(why, **{sid: said for sid in now}) if said else why


def collect(cache=None, status=None, session_apps=True, samples=STACK_PER_SCAN):
    """`status` is a caller-owned dict, same idiom as `cache`. It carries out the
    one fact a caller cannot recover from the rows: whether the session source
    could be reached at all. An empty row list means nothing without it.
    `session_apps` False: no app asked for tab names only for its sessions
    (Terminal.app, D7) is asked at all - the autosave job's scan. `samples`:
    how many stack samples this scan may take (find_dead_readers) - 0 for a
    scan whose rows show no stuck work."""
    raw = agents_json()
    parsed = parse_sessions(raw) if raw is not None else None
    source_ok = parsed is not None and read_is_complete(raw)
    if status is not None:
        # reachable AND fully readable. Rows we understood are still rendered; a
        # picture with a hole in it is what must not reach a caller that launches.
        status["source_ok"] = source_ok
    table = ps_table()
    try:
        file_rows, bad = live_file_sessions(table)
    except Exception:           # a second source: its failure never blanks the list
        file_rows, bad = [], None
    sessions = procs.merge_sessions(parsed or [], file_rows)
    if status is not None:
        status["session_files_bad"] = bad
    # a one-shot caller has no cache of its own: give the scan one, or isolated
    # sessions' transcripts are never found
    if cache is None:
        cache = {}
    # what an earlier ccwho process proved about a stuck reader: ccwho ls starts
    # with an empty cache every time, and a sample takes about 1.5 s
    if "_fd0" not in cache:
        load_verdicts(cache)
    cache["_sample_budget"] = samples       # this scan's, every session's together
    extra = sorted({r["configDir"] for r in file_rows if r.get("configDir")})
    if extra != cache.get("_extra_roots", []):
        cache["_extra_roots"] = extra
        cache.pop("_paths", None)           # a miss may now be a hit
    ps_out = ps_snapshot()
    procs_out = tty_snapshot()
    ttys = parse_tty_map(procs_out)
    seen = terms.survey(ps_out, procs_out)
    panes = {key: app_panes for key, (app_panes, _running) in seen.items()}
    owners = {tty: pid for app_panes in panes.values() for tty, pid in app_panes.items()}
    # what has a window comes from ps, one app at a time: an app that is not
    # running cannot tell about the ttys its daemon keeps (blind) - never "no
    # window" because another app answered for its own (review O3)
    app_of_tty = {tty: key for key, app_panes in panes.items() for tty in app_panes}
    shown, blind = set(), set()
    for app_panes, running in seen.values():
        if running:
            shown |= set(app_panes)
        else:
            blind |= set(app_panes)
    ids = [s.get("sessionId", "") for s in sessions]
    # who started what: the env mark, which survives the process being orphaned;
    # built from the ps snapshot and start times this scan already has
    starts = {pid: start for pid, (start, _cmd) in table.items()}
    comms = {pid: comm for pid, (_start, comm) in table.items()}
    ptable = {}
    for pid, ppid, cmd in procs.ps_rows(ps_out):
        if pid.isdigit():
            ptable[int(pid)] = (ppid, starts.get(int(pid), ""), cmd)
    ports = listen_ports()
    marks = proc_marks(table, cache)
    # a command line that names the session still counts when the env could not
    # be read (the old rule, kept as the fallback: eng D8) - but never a live
    # session, a helper, or a process whose env was read (it names somebody
    # else, or nobody). attribute lists them with the session, so the row's
    # count and `ccwho ps` are the same processes
    session_pids = {s.get("pid") for s in sessions}
    named = {sid: {pid for pid in pids
                   if pid not in session_pids and pid not in marks
                   and not procs.is_helper(ptable.get(pid, (0, "", ""))[2])}
             for sid, pids in _cmdline_orphans(ps_out, ids).items()}
    # a session missing from the list may be running: while the list is not
    # whole, nothing is called left behind. `bad` is None when the file scan
    # crashed
    # nor while a session file could not be read, or a claude's environment (its
    # CLAUDE_CONFIG_DIR says where its session file is)
    # and every running claude must be a listed session: one that is not may
    # be the session a "left behind" process belongs to
    running = procs.claude_pids(table)
    sessions_ok = (source_ok and bad == 0 and all(pid in marks for pid in running)
                   and set(running) <= {s.get("pid") for s in sessions})
    att = procs.attribute(ptable, marks, ports or {}, sessions,
                          sessions_known=sessions_ok, own=os.getpid(), named=named)
    reviewed = load_reviewed()
    parks = load_parks()
    asks_known = load_asks()
    asks = dict(asks_known)
    boxes_known = load_boxes()
    boxes = dict(boxes_known)
    rows = []
    parents, commands = parent_map(ps_out), command_map(ps_out)
    # the spare and the parked terminal still count above - as live claude
    # processes, and as owners of what they started - but are not rows
    parked = procs.parked_terminals(sessions)
    # not ttys[pid]: a session served by the daemon reports a background
    # process, and the window showing it belongs to an ancestor
    listed = [(s, owning_tty(s.get("pid"), parents, ttys, shown, commands=commands,
                             session_id=s.get("sessionId", ""), sessions=sessions))
              for s in procs.shown_sessions(sessions)]
    # tab names: an app that asks for them only for its sessions (Terminal.app,
    # D7) is asked while one sits in its tabs - and never when the caller
    # says not (session_apps: the autosave job's save)
    in_use = {terms.short_tty_full(tty) for _s, tty in listed if tty}
    asked = [app for app in terms.APPS
             if not app.ask_only_for_sessions or (session_apps and set(panes[app.key]) & in_use)]
    titles = terms.titles_cached(cache, procs=procs_out, owners=owners, apps=asked)
    try:
        noted = note_starts(sessions, table, commands, ptable, cache, ttys)
    except Exception:           # the accounts are an extra: never the scan's failure
        noted = {}
    for s, tty in listed:
        sid = s.get("sessionId", "")
        head, tail, mtime = read_windows(sid, cache=cache)
        mine = att["sessions"].get(sid, [])
        summary = procs.row_summary(mine)
        dead = (find_dead_loops(s.get("pid"), ptable, cache=cache)
                + find_dead_readers(s.get("pid"), ptable, unix=stdin_sockets, cache=cache,
                                    names=comms))
        told = told_of(sid, tail, cache)
        carried, carried_ts = carried_ask(sid, tail, asks, cache=cache, told=told)
        box = carried_box(sid, tail, boxes, cache=cache)
        servers = mcp_server_commands(commands.get(s.get("pid")), s.get("cwd"),
                                      claude_json_path(s.get("configDir", "")), cache)
        rows.append(build_row(s, head, tail, mtime, orphan_count=summary["detached"],
                              work=work_descendants(ps_out, s.get("pid"), servers),
                              tty=tty, tab_title=titles.get(terms.short_tty_full(tty), ""),
                              reviewed=reviewed, parks=parks,
                              carried=carried, carried_ts=carried_ts, told=told,
                              carried_box=box,
                              windowed=windowed(tty, shown, blind=blind),
                              terminal=app_of_tty.get(terms.short_tty_full(tty), "") if tty else "",
                              dead_loops=dead))
        rows[-1].update(noted.get(s.get("pid"), {}))
        rows[-1]["procs"] = summary["procs"]
        rows[-1]["parked"] = sorted(t for t, job in parked.items() if job == sid)
        # unknown is null, not [] - a script must not read "holds nothing"
        rows[-1]["ports"] = summary["ports"] if ports is not None else None
        rows[-1]["purpose"] = ccwho_directory.purpose_of(rows[-1], directory_dir())
    rows.sort(key=sort_key)
    if cache.pop("_verdicts_new", False):
        save_verdicts(cache)
    live = {s.get("sessionId") for s, _tty in listed}
    asks = {sid: entry for sid, entry in asks.items() if sid in live}
    if asks != asks_known:
        save_asks(asks)
    boxes = {sid: entry for sid, entry in boxes.items() if sid in live}
    if boxes != boxes_known:
        save_boxes(boxes)
    if status is not None:
        # The same value the cheap check computes, so finishing a scan never
        # leaves the check thinking the world moved. Taken BEFORE the Codex
        # read: a write after this is the next check's change, never hidden in
        # this digest (a digest after the read hid one for up to 20 s; review
        # 2026-10-02) - at worst one more scan, once, when a thread opens
        status["watch"] = watch_digest(ids, cache=cache)
        status["reviewed"] = reviewed
    if cache is not None:                       # drop windows for sessions that ended
        # Keys that are not a session id belong to something else sharing this
        # dict (the tab names). Sweeping them out every tick is how a cache ends
        # up never hitting once while looking like it works.
        for gone in set(k for k in cache if not k.startswith("_")) - set(ids):
            cache.pop(gone, None)
    # either scan missing leaves no marks or no parents: "unknown", not "nothing"
    # a port held by a process whose environment could not be read: who started
    # it is not known, and "no agent holds it" would be a guess
    # - unless attribute placed it anyway: the tree gives a tool shell's
    # `/usr/bin/nc -l` to its session, unread or not
    placed = {p["pid"] for grp in [*att["sessions"].values(), att["left_behind"],
                                   att["codex"], att["unsure"]] for p in grp}
    unread = {pid: held for pid, held in (ports or {}).items()
              if pid not in marks and pid not in placed}
    unknown_ports = sorted({port for held in unread.values() for port in held})
    # and who holds it, by name: ControlCenter holds :5000, and macOS hides
    # its environment - a person knows it at once, a script gets "unknown"
    unknown_holders = {}
    for pid, held in sorted(unread.items()):
        for port in held:
            unknown_holders.setdefault(port, []).append(
                {"pid": pid, "name": procs.program_name(ptable.get(pid, (0, "", ""))[2])})
    # any scan missing leaves no marks or no parents: "unknown", not "nothing" -
    # and so does an environment read that failed for every process
    fleet = _fleet(att, rows, ports is not None,
                   procs_ok=bool(table) and bool(ps_out) and bool(marks),
                   sessions_ok=sessions_ok)
    fleet["unknown_ports"] = unknown_ports
    fleet["unknown_holders"] = unknown_holders
    # the terminals that parked a job have no row, and still run as themselves:
    # a role among them is running (ccwho_directory.running_names)
    fleet["parked_sessions"] = [{"sessionId": x.get("sessionId"), "name": x.get("name"),
                                 "nameSource": x.get("nameSource"), "kind": x.get("kind")}
                                for x in sessions if x.get("sessionId") in parked]
    # Codex threads open now (Phase 3, D15): their own list, never session rows
    threads = read_codex_threads(cache=cache)
    try:
        where = codex_ttys(threads, commands, ttys, shown=shown,
                           folders=lambda pids: codex_folders(
                               {pid: starts.get(pid, "") for pid in pids}, cache),
                           began=lambda pid: _started(starts.get(pid)))
        codex_places(threads, commands, ttys, where)
    except Exception:               # a second source: its failure never fails the scan
        where = {}
        for t in threads or []:     # and no thread is started again on it
            t.update(tui_pid=None, opts=[], unsure=True, elsewhere=False)
    for t in threads or []:
        tty = where.get(t["thread"], "")
        t.update(tty=tty, terminal=app_of_tty.get(terms.short_tty_full(tty), "") if tty else "",
                 windowed=windowed(tty, shown, blind=blind) if tty else None)
    fleet["codex_threads"] = codex_fleet(threads, att,
                                         ports_ok=ports is not None, reviewed=reviewed,
                                         parks=parks)
    return rows, fleet


def _load_beside(module):
    """Import a module's file into a NEW module object, leaving the live one alone.

    importlib.reload() executes the new source INTO the module everyone is holding.
    An edit that parses but raises half way through - a typo in a rule, a bad
    constant - leaves half the new definitions live and half the old ones, and
    catching the exception does not undo that. Building the candidate beside the
    old one means a failure changes nothing.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(module.__name__, module.__file__)
    candidate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidate)          # raises before anything is swapped
    return candidate


def reload_all(engine):
    """Re-read the rule modules, then the engine; return the engine to use.

    The rule modules go first, because the engine imports them and reloading
    only the engine leaves a running window on the OLD rules. A failure puts the
    working modules back and raises, so the caller can say so and carry on.
    """
    import importlib
    old = {name: sys.modules[name] for name in RELOAD_FIRST if name in sys.modules}
    try:
        for name, module in list(old.items()):
            sys.modules[name] = _load_beside(module)
        importlib.reload(engine)
    except Exception:
        sys.modules.update(old)         # put the working ones back
        raise
    return engine


# --------------------------------------------------------------------- display

# Warm (yellow, magenta, red) means it needs you; the rest are green or dim.
# STOPPED in the yellow of FINISHED was read as a question waiting.
_C = {"blocked": "\033[33;1m", "asks": "\033[35;1m", "stopped": "\033[32m",
      "review": "\033[33m", "stuck": "\033[31;1m",
      "running": "\033[2m", "ready": "\033[32m", "waiting": "\033[33;1m",
      "busy": "\033[32m", "idle": "\033[2m",
      "shell": "\033[32m", "program": "\033[2m", "parked": "\033[2m", "reset": "\033[0m", "dim": "\033[2m", "bold": "\033[1m"}


def _paint(text, key, color):
    return f"{_C.get(key, '')}{text}{_C['reset']}" if color else text


def now_iso(now=None):
    """The clock, as the transcripts spell it. One place, so tests can pass one in."""
    t = time.time() if now is None else now
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


_LABEL = {"blocked": "NEEDS YOU", "waiting": "NEEDS YOU", "asks": "ASKED YOU",
          "review": "FINISHED", "ready": "stopped", "stuck": "STUCK",
          "stopped": "STOPPED", "busy": "busy", "running": "running",
          "ready": "ready", "shell": "shell", "idle": "idle", "program": "program",
          "parked": "PARKED"}



# The fields a brief's values are, in the order brief_parts gives them.
BRIEF_FIELDS = ("id", "project", "title", "purpose", "account", "fix", "keep", "keepall", "recap", "goal", "you_said",
                "closing", "tty", "pid", "name", "cwd", "session_id", "resume")


def _resume_words(sid):
    """The word this session is resumed with, for its brief: claude where none
    is known."""
    rec = _start_of({"sessionId": sid}) if isinstance(sid, str) else None
    return starts.words(rec) or (rec or {}).get("maybe") or "claude"


def _moved_lines(row):
    """The brief of a session on another account than it should be: what
    happened, what to type, and the way to say that it is right as it is."""
    said = moved_words(row, row.get("account") or "")[0]
    if not said:
        return []
    def line(label, *parts):
        return [("  ", None, None), (f"{label:<10}", "dim", None), *parts]
    out = [line("account", (said, "waiting", said, "account"))]
    background = row.get("kind") == "background"
    if is_program(row) or (row.get("windowed") is False and not background):
        return out              # nowhere to type it
    end = (f"claude stop {daemon_short(row.get('sessionId'))} (closing its window does not end it)"
           if background else "type /exit in its window")
    fix = restore_command(row) or own_start(row)
    if fix:
        out.append(line("to fix", (f"{end}; back at the shell, paste:", None, None)))
        out.append(line("", (fix, "bold", fix, "fix")))
    else:
        out.append(line("to fix", (f"{end}, then start it as you do for {row['account_was']}"
                                   " - its start command is not known", None, None)))
    now = said.split(", was ", 1)[0] if ", was " in said else "this account"
    out.append(line("or", (f"keep {now}", "bold", f"ccwho keep {row.get('sessionId')}", "keep")))
    # how many the list marks (`moved`, its own count): the same answer for each
    # of twelve was twelve times the same click
    if isinstance(row.get("moved"), int) and row["moved"] > 1:
        out.append(line("", (f"keep all {row['moved']} where they are", "bold", "ccwho keep --all", "keepall")))
    return out


def brief_parts(b, row=None, fields=False):
    """The brief as a human reads it: what it is about first, then how it got here.

    Order is the argument. The recap answers "is this the one?", so it leads; the
    machinery that lets you ACT on the answer (the other names of this session)
    goes last, where it is available without being in the way.

    Line by line, in parts of (text, style, value): the style a _paint key or
    None, the value what a click on the part copies - whole, where the text is
    cut - or None for a label, which is not something you would paste. With
    `fields`, a fourth: which field the value is ("closing", "tty") - a screen
    that follows a value across a refresh follows its field, as the value
    changes. Only on request: the engine is reloaded into a list that has been
    open for days, and a list from before fields reads three.
    """
    row = row or {}
    att = row.get("attention", "")
    aka = b["aka"]
    out = []
    project = row.get("project", "?")
    project = "?" if project is None else project
    style = None if att else "bold"
    head = [(aka["short_id"], style, aka["short_id"] or None, "id"), ("  ", style, None),
            (project, style, project if project not in ("", "?") else None, "project")]
    if att:
        head += [("  ", None, None), (_LABEL.get(att, att), att, None)]
    out.append(head)
    if b["title"]:
        out.append([("  ", "bold", None), (b["title"], "bold", b["title"], "title")])
    if row.get("purpose"):
        out.append([("  ", None, None), ("purpose", "dim", None), ("   ", None, None),
                    (row["purpose"], None, row["purpose"], "purpose")])
    out += _moved_lines(row)
    if row.get("account") and not row.get("account_was"):
        # `ccwho show` only: the list's rows carry the tag instead. The table's
        # words for it ("ant:work", D11), which `ccwho usage name` also takes
        said = ccwho_usage.account_tag(row.get("provider"), row["account"])
        out.append([("  ", None, None), ("account", "dim", None), ("   ", None, None),
                    (said, None, said, "account")])
    if b["recap"]:
        age = b["recap_age"] or "?"
        turns = b["turns_since_recap"]
        plural = "" if turns == 1 else "s"
        stale = f"recap {age} old" + (f" · {turns} turn{plural} since" if turns else "")
        out.append([("  ", None, None), (stale, "dim", None)])
        out.append([("  ", None, None), (b["recap"], None, b["recap"], "recap")])
    elif not (b["you_said"] or b["goal"] or b["progress"] or b["closing"]):
        out.append([("  ", None, None), ("nothing typed in this session yet", "dim", None)])
    else:
        out.append([("  ", None, None), ("(no recap yet)", "dim", None)])
    if b["goal"]:
        out.append([("  ", None, None), ("opened", "dim", None), ("    ", None, None),
                    (truncate(_as_shown(plain_text(b["goal"])), 100), None, b["goal"], "goal")])
    if b["you_said"]:
        out.append([("  ", None, None), ("you said", "dim", None), ("  ", None, None),
                    (truncate(_as_shown(plain_text(b["you_said"])), 100), None, b["you_said"],
                     "you_said")])
    if b["progress"]:
        out.append([("  ", None, None), ("progress", "dim", None)])
        for step in b["progress"]:
            # shown, not offered: a step is how it got here, not something to paste
            out.append([("    · ", None, None), (truncate(_as_shown(plain_text(step)), 96), None, None)])
    if b["closing"]:
        out.append([("  ", None, None), ("it said", "dim", None)])
        out.append([("    ", None, None), (truncate(_as_shown(plain_text(b["closing"])), 96), None, b["closing"],
                                              "closing")])
    tty = aka["tty"] or row.get("tty", "")
    bits = ([[("tty ", "dim", None), (short_tty(tty), "dim", tty, "tty")]] if tty else []) + (
        [[("pid ", "dim", None), (str(aka["pid"]), "dim", str(aka["pid"]), "pid")]]
        if aka["pid"] else []) + [
        [(aka[k], "dim", aka[k], k)] for k in ("name", "cwd", "session_id") if aka[k]]
    line = [("  ", None, None)]
    for i, bit in enumerate(bits):
        line += ([(" · ", "dim", None)] if i else []) + bit
    out.append(line if bits else line + [("", "dim", None)])
    resume = f"{_resume_words(aka['session_id'])} --resume {aka['session_id']}"
    out.append([("  ", None, None), ("resume", "dim", None), ("    ", None, None),
                (resume, None, resume, "resume")])
    # the text without a session's own terminal codes, which the pane draws
    # (cut above LAST, after the codes and the \r went: a cut through a code left
    # "31" behind, and one through "\r\n" left a \r that blanked the line); and
    # what you paste is what the pane shows, whole - no space at either end
    def part(t, s, v=None, field=None):
        v = (_as_shown(plain_text(v)).strip() or None) if v else None
        shown = plain_text(t).replace("\r\n", "\n")
        return (shown, s, v, field if v else None) if fields else (shown, s, v)
    return [[part(*p) for p in line] for line in out]


def _as_shown(text):
    """A Windows line end is a line end, and a bare \\r starts the line over:
    only what follows the last one is what the pane shows."""
    return "\n".join(line.rsplit("\r", 1)[-1] for line in text.replace("\r\n", "\n").split("\n"))


def brief_ansi(text, style):
    """One part of brief_parts, painted, for a screen that reads ANSI."""
    return _paint(text, style, True) if style else text


def render_brief(b, row=None, color=True):
    """brief_parts as text: one paint over each run of parts in one style, so the
    codes are the ones a line painted whole always had."""
    lines = []
    for parts in brief_parts(b, row):
        runs = []
        for text, style, _ in parts:
            if runs and runs[-1][1] == style:
                runs[-1][0] += text
            else:
                runs.append([text, style])
        lines.append("".join(_paint(t, s, color) if s else t for t, s in runs))
    return "\n".join(lines)


# --------------------------------------------------------------- the ui's model
#
# The TUI is a thin shell over these. Which group a session belongs in, what its
# two lines say, what a search matches: decided here, where it is testable
# without a terminal, and hot-reloaded like everything else in this module.

# One group for everything that has done something since you last looked, and
# the urgent kind first inside it. A session that finished its turn is not a
# lesser event than one that asked a question - you want to review it either
# way - it is just less pressing.
UI_GROUPS = (("NEEDS YOU", ("blocked", "waiting", "asks", "review")),
             # its own group: a loop to kill is not a question to answer
             ("STUCK", ("stuck",)),
             ("STOPPED", ("stopped", "ready", "shell", "idle")),
             ("BUSY", ("busy", "running")),
             # you said not now: kept, and quiet until it writes again or you go to it
             ("PARKED", ("parked",)),
             # started by a program, which answers it: last, and never a question
             ("PROGRAMS", ("program",)))

UI_WIDE = 140            # below this, the detail replaces the list instead of
                         # sitting beside it


def _oldest_first(ts):
    """Sort key: a known time, oldest first; no time after every known one."""
    known = isinstance(ts, (int, float)) and not isinstance(ts, bool)
    return (not known, ts if known else 0)


def _newest_first(row):
    """Sort key: when a row last moved, newest first - a Claude session's last
    entry (collect() orders them so), a Codex thread's last write (its age)."""
    ts = row.get("mtime") if row.get("kind") == "codex" else row.get("ts")
    known = isinstance(ts, (int, float)) and not isinstance(ts, bool)
    return -ts if known else 0


def ui_groups(rows):
    """Rows under the heading that says what each one needs from you.

    A heading over nothing is noise, so an empty group is left out entirely.
    """
    out = []
    for heading, states in UI_GROUPS:
        members = [r for r in rows if r.get("attention") in states]
        # certain first: a question you can see beats one we inferred from the
        # English a session happened to end with
        if heading == "NEEDS YOU":
            # then oldest first: you take the top one, so newest-first let every
            # fresh ask jump the queue and the longest wait was never answered.
            # No time known waits behind the ones that have one.
            members.sort(key=lambda r: (
                _RANK.get(r.get("attention", ""), _UNKNOWN_RANK),
                _oldest_first(r.get("ts"))))
        else:
            # then newest first, as collect() orders a session's rows - a Codex
            # row among them by its age, not after them all
            members.sort(key=lambda r: (_RANK.get(r.get("attention", ""), _UNKNOWN_RANK),
                                        _newest_first(r)))
        if members:
            # a group needs you when its marks are amber: a heading drawn like
            # NEEDS YOU over rows that do not is read, at a glance, as a question
            # waiting (STOPPED was)
            needs = any(UI_STATE_STYLE.get(s) in ("needs", "review") for s in states)
            out.append({"heading": heading, "rows": members, "needs_you": needs})
    return out


# One mark per row, and one place that says which. Painting a whole row by its
# state made three of the four states the same colour over most of the screen:
# the colour stopped meaning anything and the text got harder to read. The mark
# carries the state; the words stay plain.
UI_STATE_MARK = {"blocked": "▲", "waiting": "▲", "asks": "▲", "review": "△", "stuck": "◆",
                 "stopped": "·", "ready": "·", "shell": "·", "idle": "·",
                 "busy": "●", "running": "●", "program": "·", "parked": "·"}
UI_STATE_STYLE = {"blocked": "needs", "waiting": "needs", "asks": "needs",
                  "review": "review", "stuck": "needs",
                  "stopped": "quiet", "ready": "quiet", "shell": "quiet",
                  "idle": "quiet", "busy": "busy", "running": "busy", "program": "quiet",
                  "parked": "quiet"}
UI_UNKNOWN_MARK = "·"

# What a part of a row IS, so the screen can decide how to draw it. The engine
# never names a colour: a terminal's palette is not its business.
UI_ROLES = ("mark", "id", "project", "name", "meta", "age", "recap", "pad", "action",
            "detail", "park", "cache", "cache_warn", "account_was")
UI_KILL = "[kill stuck process…]"
# On a question for you (▲): park it - kept, out of NEEDS YOU, with a note of why
UI_PARK = "[park]"
# A click on a row goes to the session; this opens its detail instead: \ at the
# right edge of line one over / on line two, one > the height of the row. ASCII:
# a symbol of "ambiguous" width is two cells in some terminals, and pushes the
# line past the edge.
UI_DETAIL = (" \\ ", " / ")


def ui_state_style(row):
    """The one word the screen needs about this row's state."""
    return UI_STATE_STYLE.get(row.get("attention", ""), "quiet")


def dead_words(d):
    """What one thing that cannot end is waiting for, in a few words."""
    if d.get("kind") == "reader":
        # the program is a short plain word (procs.reader_name), never free text
        return f"{d.get('program')} {d.get('pid')} waits for input Claude Code never sends"
    return f"loop {d.get('pid')} waits on {', '.join(d.get('tasks') or [])}, which has ended"


def loop_kill_offered(row):
    """Is a dead loop on this row the list's to kill? Not mid-turn: the agent
    may be about to deal with it - said, not offered. A program's session is
    never known to be past its turn (a loop it cannot end makes it stuck)."""
    return bool(row.get("dead_loops")) and row.get("attention") not in ("busy", "program")


def parkable(row):
    """Can `z` park this row? A session or a Codex thread whose turn has ended:
    a busy one's next turn would end the park at once, a program answers its
    own, and an ended one has no turn to come."""
    return (row.get("attention") not in ("busy", "program", "ended", "parked")
            and bool(row.get("ts")) and bool(row.get("sessionId")))


def park_offered(row):
    """Does the row itself offer [park]? Only on a question for you (▲): a look
    does not answer it, so it stays in NEEDS YOU. A finished turn (△) moves to
    STOPPED when you go to it, and the rest are already quiet: there `z` parks."""
    return parkable(row) and UI_STATE_MARK.get(row.get("attention")) == "▲"


def moved_words(row, tag=""):
    """What a session on another account than it should be says, whole and
    short: ("home, was work", "was work"), or ("", ""). `tag`: the account the
    usage line gives it, for when its process's account has no name."""
    was = row.get("account_was")
    if not isinstance(was, str) or not was:
        return "", ""
    was = _cut(_printable(was), WAS_CELLS)
    now = _printable(row.get("account_now")) or (tag.split(":", 1)[-1] if tag != "?" else "")
    return (f"{_cut(now, WAS_CELLS)}, was {was}" if now else f"was {was}"), f"was {was}"


def _moved_cells(row, width, tag):
    """ui_row_cells of a session on another account than it should be: the
    mark is the one part that never gives way. Line one is the row's own, laid
    out in the room the mark leaves."""
    plain = dict(row, account_was="")
    need = (_cells(UI_STATE_MARK.get(row.get("attention", ""), UI_UNKNOWN_MARK)) + 1
            + _cells(row.get("short") or brief.short_id(row.get("sessionId", ""))) + 2
            + _cells(session_handle(row)) + 1 + _cells(UI_DETAIL[0]))
    whole, short = moved_words(row, tag)
    said = f" · {whole if need + _cells(whole) + 3 <= width else short}"
    first = list(ui_row_cells(plain, max(1, width - _cells(said)))[0])
    while first and first[-1][1] in ("pad", "detail"):
        first.pop()
    return (_to_the_edge(first + [(said, "account_was")], UI_DETAIL[0], width),
            ui_row_cells(plain, width)[1])


def ui_row_cells(row, width=100, tag=""):
    """The two lines a session gets, in parts, each part saying what it is.

    Line one is what the session IS: a mark for its state, then plain text.
    Line two is the recap - the harness's own summary, which is the only line
    written to answer "what was this about" - never without its age. No recap
    yet, and it says so and shows the last thing the session did instead. A row
    found under MORE RESULTS shows what was said that matched instead, its age and who
    said it first: that is why the row is there.
    """
    if row.get("account_was"):
        return _moved_cells(row, width, tag)
    sid = row.get("short") or brief.short_id(row.get("sessionId", ""))
    tail = f" · {row.get('since', '')}"
    if row.get("attention") == "ended":
        # no process and no window: when it ended is what there is to say
        tail = f" · ended {row.get('since') or '?'} ago"
    elif row.get("kind") == "codex":
        # a Claude row's shape (the owner's D21): its age, then where it runs -
        # its tty, when Enter goes there, else its app - never "no window"
        at = short_tty(row["tty"]) if codex_goes(row) else _printable(row.get("where") or "Codex")
        tail = f" · {row.get('since') or '?'} · {at}"
    elif row.get("kind") == "background" and row.get("windowed") is False:
        # not "no window", which reads as broken: this is a session you can
        # open, with `claude attach`
        tail += " · background"
    elif is_program(row) and (row.get("windowed") is False
                                                 or not row.get("tty")):
        # a program's session never had a window: that is what it is, not a fault
        tail += " · program"
    elif row.get("windowed") is False:
        # there is nothing to go to, and a row that does not say so is a row
        # that quietly does nothing when you press Enter on it
        tail += " · no window"
    elif row.get("tty"):
        tail += f" · {short_tty(row['tty'])}"
    # what it started: dim, in the meta part, never the mark or the order - and
    # only in the room the name leaves: the name is what you are reading
    ports = [p for p in row.get("ports") or [] if isinstance(p, int)] \
        if isinstance(row.get("ports"), list) else []
    held = (" · " + " ".join(f":{p}" for p in ports[:3])
            + (f" +{len(ports) - 3}" if len(ports) > 3 else "")) if ports else (
        f" · {_plural(row['procs'], 'proc')}" if row.get("procs") else "")
    glyph = UI_STATE_MARK.get(row.get("attention", ""), UI_UNKNOWN_MARK) + " "
    # The session's name, whole wherever the line can hold it: it is the address
    # another session sends a message to, and a cut name is no address. An
    # auto-name is the project and a dash; a renamed one is not, and says its
    # project in the meta - where the title keeps room to be read, like the ports.
    printable = _printable
    handle = session_handle(row)
    project = renamed(row, handle)
    head = f"{sid}  {handle}"
    # the title, unless it only says the name again (the tab's ✳ aside): the
    # name is already on the row
    said = [t for t in (printable(row.get("tab_title")), "~" + printable(row.get("title")))
            if re.sub(r"^[\W_]+", "", t) not in ("", handle)]
    name = said[0] if said else ""
    # the account this row spends (usage, 2+ accounts only): last, and the name
    # gives way for it - never the mark, the id or the project. Its brand gives
    # way first: "· taylor" before a title cut to nothing (the tag says the usage
    # line's "ant:taylor", owner 2026-10-01; the line drops its brand first too)
    tags = [t for t in (tag, tag.split(":", 1)[1] if ":" in tag else "") if t]
    account = [(f" · {tags[0]}", "account")] if tags else []
    # a large session's size and its cache's minutes (cache_mark): after the
    # meta, before the account, and the title gives way for it too
    cache = ([(f" · {row['cache']}", "cache_warn" if row.get("cache_warn") else "cache")]
             if row.get("cache") else [])

    def room_for_title(tail, gap=2):
        # after the name, two spaces before a title and one before the meta,
        # which brings its own; and the detail's room, with one cell before it
        return (width - _cells(glyph) - _cells(head) - gap - _cells(tail)
                - sum(_cells(t) for t, _ in cache + account) - _cells(UI_DETAIL[0]) - 1)
    if project and room_for_title(f" · {project}" + tail) >= 20:
        tail = f" · {project}" + tail
    if len(tags) > 1:
        full = room_for_title(tail)
        short = full + _cells(tags[0]) - _cells(tags[1])
        # only where that buys something: a title of 8+ cells - for a row that
        # has one - or the account itself (below -1, "whole or not at all"
        # drops it); never room for the ports, which give way to the account
        if full < 8 and ((name and short >= 8) or full < -1 <= short):
            account = [(f" · {tags[1]}", "account")]
    # the title is what gives way, down to nothing: the name says which session
    # this is, and a title of two letters and a … says nothing
    room = room_for_title(tail)
    shown = ((cut_codex_title(name, room) if row.get("kind") == "codex" else _cut(name, room))
             if room >= 8 else "")
    gap = 2 if shown else 1
    if cache and room_for_title(tail, gap) < _cells(shown):
        # whole or not at all, and before the account: then the row is the one it
        # would be without it - its title, its project in the meta and the
        # account's form were all chosen with the mark's room taken
        return ui_row_cells(dict(row, cache=""), width, tag)
    if room_for_title(tail, gap) < _cells(shown):
        account = []            # whole or not at all: "· 1…" is no account
    # the ports after the account, in the room it leaves - or gives up
    if _cells(shown) + _cells(held) <= room_for_title(tail, gap):
        tail += held
    # and the meta in whole pieces, the last first: "…" after a whole name
    # reads as a cut name, and "· 5h…" is no age
    while tail and room_for_title(tail, gap) < _cells(shown):
        tail = tail[:tail.rfind(" · ")] if " · " in tail else ""
    if not (shown or tail or account):
        gap = 0                 # nothing follows the name: the arrow's cell will do
    first = [(glyph, "mark"), (f"{sid}  ", "id"),
             (handle + " " * gap, "project"),
             (shown, "name"), (tail, "meta")] + cache + account

    # The age goes FIRST. At the end of a long recap it is the first thing
    # truncation eats, and a recap whose age you cannot see reads as the current
    # state of the work - which is exactly the mistake the age exists to prevent.
    if row.get("kind") == "codex" and not (row.get("attention") == "parked"
                                           and row.get("park_note")):
        # what it waits for, when it waits; else where it works. A program's
        # question is the program's to answer (D22): never a line that reads
        # as a question to you. Parked with a note: the note, as a session's
        mark = ""
        ask = "" if row.get("attention") == "program" else row.get("ask")
        body = ("waiting? (maybe an approval)" if row.get("attention") == "waiting"
                else ask or row.get("folder") or "(no folder yet)")
    elif row.get("said"):
        # found under MORE RESULTS: the message that matched is why it is there
        said = row["said"]
        who = {"you": "you", "claude": "Claude"}.get(said.get("who"), said.get("who") or "?")
        mark = f"{said.get('age') or '?'} · {who}: "
        body = said.get("text") or ""
    elif row.get("attention") == "parked" and row.get("park_note"):
        # why you kept it, in your words: the reason it is here
        mark = "parked · "
        body = row["park_note"]
    elif row.get("api_error"):
        # the error it stopped on: why it is here, and older than no recap
        mark = f"{row.get('since') or '?'} · "
        body = row["api_error"]
    elif row.get("recap"):
        age = row.get("recap_age") or "?"
        turns = row.get("turns_since_recap") or 0
        mark = f"{age}" + (f", {turns} turns" if turns else "") + " · "
        body = row["recap"]
    else:
        mark = ""
        body = "(no recap yet) " + (row.get("doing") or "")
    pad = "        "
    loops = row.get("dead_loops") or []
    # mid-turn the agent may be about to deal with it: said, not offered
    kill = [("  ", "pad"), (UI_KILL, "action")] if loop_kill_offered(row) else []
    park = [("  ", "pad"), (UI_PARK, "park")] if park_offered(row) else []
    if loops:
        more = f" (+{len(loops) - 1} more)" if len(loops) > 1 else ""
        words, tail = dead_words(loops[0]), f"{more} · "
        mark = words + tail
    # [park] gives way first where the line cannot hold it and the kill whole:
    # `z` still parks, and a cut button is no button
    for act in ([park + kill, kill] if park else [kill]):
        # in screen cells, as _fit cuts the line: a CJK recap counted in
        # characters ran twice as wide, and the cut dropped the kill at the end
        room = (width - _cells(pad) - sum(_cells(t) for t, _ in act)
                - _cells(UI_DETAIL[1]) - 1)
        said, text = mark, body
        if loops:
            # what to do about it comes first; the recap only where it can be
            # read, and the words about the loop give way - to nothing - before
            # the kill. The count stays: cut, it hid a second stuck item
            said = (_cut(words, room - _cells(tail)) + tail if more and room - _cells(tail) >= 8
                    else _cut(mark, max(0, room)))
            text = body if room - _cells(said) >= 20 else ""
        second = _to_the_edge([(pad, "pad"), (said, "age")] + (
            [(_cut(text, max(8, room - _cells(said))), "recap")] if text else []) + act,
            UI_DETAIL[1], width)
        if all(part in second for part in act):
            break
    return _to_the_edge(first, UI_DETAIL[0], width), second


def _to_the_edge(line, half, width):
    """The line, then its half of the detail arrow at the right edge, with at
    least one cell between them."""
    line = _fit(line, width - _cells(half) - 1)
    gap = width - sum(_cells(t) for t, _ in line) - _cells(half)
    return _fit(line + [(" " * gap, "pad"), (half, "detail")], width)


def _fit_tag(tag, width, brand=True):
    """A row's account tag in `width` cells: whole (with `brand`), else without
    its brand, else its name cut - the brand goes first, as on the usage line:
    two accounts cut to "ant:cli…" name no one."""
    if brand and _cells(tag) <= width:
        return tag
    name = tag.split(":", 1)[1] if ":" in tag else tag
    return name if _cells(name) <= width else _cut(name, width)


def ui_action_at(row, width, line, col, tag=""):
    """What a click at (line, col) of a row's text does on its own, or None - in
    which case the click does what a click on the row always does. `tag` as the
    row is drawn: the zones are read off the same cells the screen shows."""
    at = 0
    for text, role in ui_row_cells(row, width, tag=tag)[line] if line in (0, 1) else ():
        # a click lands in screen cells, where a CJK character takes two
        if role in ("action", "detail", "park") and at <= col < at + _cells(text):
            return {"action": "kill", "detail": "detail", "park": "park"}[role]
        at += _cells(text)
    return None


def _fit(cells, width):
    """Drop what does not fit, so a part is never half drawn - counted in screen
    cells, so a wide name cannot push the line past the edge."""
    out, room = [], width
    for text, role in cells:
        if room <= 0:
            break
        if _cells(text) > room:
            text = _cut(text, room)
        out.append((text, role))
        room -= _cells(text)
    return out


def ui_row_lines(row, width=100):
    """The same two lines as plain text, for anything that cannot draw styles."""
    return tuple("".join(text for text, _ in line)
                 for line in ui_row_cells(row, width=width))


_UI_SEARCHED = ("tab_title", "title", "name", "project", "recap", "doing", "ask",
                "topic", "sessionId", "tty", "where")


def ui_filter(rows, query):
    """Rows matching every word of a simple keyword search.

    Every name a session has is searchable, and so is what it is about: the point
    is that whichever one you remember is the one that works.
    """
    words = [w for w in (query or "").lower().split() if w]
    if not words:
        return list(rows)
    out = []
    for r in rows:
        # the folder as ~ reads it, a Claude row's as a Codex row's: "projects/x"
        # finds both, and the home folder's name does not find every row
        hay = " ".join([*(str(r.get(f, "")) for f in _UI_SEARCHED),
                        _tilde(str(r.get("cwd") or ""))]).lower()
        hay += " " + short_tty(r.get("tty", "")).lower() + " " + str(r.get("pid", ""))
        held = {str(p) for p in r.get("ports") or [] if isinstance(p, int)} \
            if isinstance(r.get("ports"), list) else set()
        # `3000` and `:3000` find the row holding that port
        if all(w in hay or w.lstrip(":") in held for w in words):
            out.append(r)
    return out


# The most ended sessions the list's search shows, as `ccwho ls` shows ten: each
# is a widget, and the list is built again on every key you type.
UI_ENDED_SHOWN = 10


def ended_row(entry, now_iso):
    """An index entry in the shape a row is drawn from: a session that has
    ended, what it was about (its recap, else what you said) and when. Every
    text as printable as a live row's (build_row): a transcript holds pasted
    terminal output (review-build1 F3)."""
    entry = {k: procs.printable(v) if isinstance(v, str) else v for k, v in entry.items()}
    said, last = entry.get("you_said", ""), entry.get("last_ts", "")
    return {"sessionId": entry.get("sessionId", ""), "project": entry.get("project", "?"),
            "title": entry.get("title", ""), "tab_title": "", "name": "",
            "attention": "ended", "status": "ended", "tty": "", "pid": None,
            "cwd": entry.get("cwd", ""), "topic": said, "first": entry.get("opened", ""),
            "ask": "", "doing": said, "recap": entry.get("recap", ""),
            "recap_age": brief.age_between(entry.get("recap_ts", ""), now_iso),
            "turns_since_recap": entry.get("turns_since_recap") or 0,
            "orphans": 0, "work": 0, "ts": last, "since": brief.age_between(last, now_iso),
            "age": "", "waitingFor": ""}


# The record of one session: every session object in every --json has these
# keys (plan F, test_contract.SESSION_CORE). Text fields are "" when unknown;
# the rest null. `errors` says why a field is null.
SESSION_CORE_TEXT = ("sessionId", "name", "project", "cwd", "title", "attention",
                     "status", "purpose", "tty", "since")
SESSION_CORE = SESSION_CORE_TEXT + ("kind", "configDir", "account", "accountId",
                                    "provider", "pid", "ended", "errors", "now", "you",
                                    "running")
RECORD_ERRORS = {
    "ended": "it does not run now: an ended session spends no account",
    "not-running": "no session has this role's name now, and ccwho starts none: tell the person",
    "not-read-whole": "a source of sessions could not be read, so it may be running: rerun",
}


def session_record(row, snap, ended=False, sure=True, now_lines=None, me=None):
    """The row as a --json record: its keys, every core key (SESSION_CORE), the
    account it spends from the usage snapshot `snap` (ccwho_usage.row_account),
    and `errors`: why a field is null. `ended`: a session the index found and
    no row shows. `sure`: the scan read every source of sessions - an unseen
    session on a partial read may still run, so it is not called ended.
    `now_lines`: the directory's `now` lines by session id (read_all); `me`:
    the caller's own session id (agent_id), None for a person."""
    if row.get("kind") == "codex" and not ended:
        return codex_record(row, me=me, now_lines=now_lines)
    # `start` is ccwho's own record: start_word and account_was say what it holds
    rec = {k: v for k, v in row.items() if k != "start"}
    for key in SESSION_CORE_TEXT:
        if not isinstance(rec.get(key), str):
            rec[key] = ""
    for key in ("kind", "configDir", "pid"):
        rec.setdefault(key, None)
    rec["now"] = _now_of(now_lines, rec["sessionId"])
    rec["you"] = bool(me) and me in answers_for(row)
    if not ended:
        rec.update(ccwho_usage.row_account(snap, rec["sessionId"]), ended=False, running=True)
        why = ccwho_usage.account_error(snap, rec["sessionId"])
        rec["errors"] = {"account": why} if why else {}
        return rec
    code = "ended" if sure else "not-read-whole"
    why = {"code": code, "fix": RECORD_ERRORS[code]}
    rec.update(account=None, accountId=None, provider="anthropic", pid=None,
               ended=True if sure else None, running=False if sure else None,
               errors={"account": why} if sure else {"ended": why, "account": why})
    return rec


# a Codex row's own keys for the list: its record says them in core keys
# (pid, cwd, title) or not at all
CODEX_LIST_ONLY = ("tui_pid", "opts", "unsure", "elsewhere", "short", "named", "folder", "mtime", "host_pid")


def codex_record(row, me=None, now_lines=None):
    """An open Codex thread (codex_rows) as a --json record: the core keys, the
    process that holds the thread as its pid, and no account - Codex's usage
    names a limit, never an account, so a limit id is no accountId (D9). `me`:
    the caller's id - a Codex caller's is its thread (agent_id), and its
    `ccwho now` line is kept by that id too (`now_lines`)."""
    rec = {k: v for k, v in row.items() if k not in CODEX_LIST_ONLY}
    for key in SESSION_CORE_TEXT:
        if not isinstance(rec.get(key), str):
            rec[key] = ""
    pid = row.get("host_pid")
    code = "codex-unknown"
    rec.update(kind="codex", configDir=None, account=None, accountId=None,
               provider="openai", pid=pid if isinstance(pid, int) and not isinstance(pid, bool)
               else None, ended=False, now=_now_of(now_lines, row.get("sessionId")),
               you=bool(me) and me == row.get("sessionId"),
               running=True,
               errors={"account": {"code": code, "fix": ccwho_usage.ACCOUNT_ERRORS[code]}})
    return rec


def _now_of(now_lines, sid):
    """The `ccwho now` line kept by this session id, "" when none."""
    line = (now_lines or {}).get(sid) if isinstance(sid, str) and sid else None
    return line["text"] if isinstance(line, dict) and isinstance(line.get("text"), str) else ""


def role_record(name, purpose, sure=True):
    """A named role no session runs under now, as a --json record (D10): its name
    and purpose, `running` false - null when a source of sessions was not read
    whole, as it may run then - and no session: no id, no account, and none
    that ended (`ended` null)."""
    code = "not-running" if sure else "not-read-whole"
    why = {"code": code, "fix": RECORD_ERRORS[code]}
    rec = {key: "" for key in SESSION_CORE_TEXT}
    rec.update(sessionId=None, name=name, purpose=purpose if isinstance(purpose, str) else "",
               kind="role", configDir=None, account=None, accountId=None,
               provider="anthropic", pid=None, ended=None, now="", you=False,
               running=False if sure else None,
               errors={"sessionId": why, "account": why, "ended": why})
    return rec


def parked_role_record(h, purpose, snap, now_lines=None, me=None):
    """A role whose terminal parked a job (ctrl+b): it runs, and no row shows it -
    the job's row stands for it in the table. Its own record, by its name."""
    sid = h.get("sessionId") if isinstance(h.get("sessionId"), str) else None
    rec = {key: "" for key in SESSION_CORE_TEXT}
    rec.update(sessionId=sid, name=h["name"], purpose=purpose if isinstance(purpose, str) else "",
               kind=h.get("kind") if isinstance(h.get("kind"), str) else None,
               configDir=None, pid=None, ended=False, now=_now_of(now_lines, sid),
               you=bool(me) and me == sid, running=True)
    rec.update(ccwho_usage.row_account(snap, sid or ""))
    why = ccwho_usage.account_error(snap, sid or "")
    rec["errors"] = {"account": why} if why else {}
    return rec


def role_records(rows, fleet, entries, sure=True, snap=None, now_lines=None, me=None):
    """A record for each role with a purpose and no row: role_record for one no
    running session has, parked_role_record for one whose terminal parked a
    job (fleet["parked_sessions"]) - it runs as itself."""
    hidden = (fleet.get("parked_sessions") or []) if isinstance(fleet, dict) else []
    purposes = (entries or {}).get("purpose") or {}
    text = (lambda n: (purposes.get(n) or {}).get("text"))
    return ([parked_role_record(h, text(h["name"]), snap, now_lines, me)
             for h in ccwho_directory.parked_roles(rows, purposes, hidden)]
            + [role_record(n, text(n), sure)
               for n in ccwho_directory.idle_roles(rows, purposes, hidden)])


def ui_found_running(idx, query, live_rows):
    """The running rows the session index finds by what they were about - words
    a row does not carry, as what you said in it - as `ccwho ls` shows them: a
    session the search found under ENDED and you reopened stays in the list."""
    if not (query or "").strip() or not idx:
        return []
    found = {e.get("sessionId") for e in ccwho_index.search(idx, query)}
    return [r for r in live_rows or [] if any(sid in found for sid in answers_for(r) if sid)]


def ui_ended_groups(idx, query, live_rows, now_iso, limit=UI_ENDED_SHOWN):
    """The ENDED group the list's search shows under the running sessions: the
    ended ones the session index finds as `ccwho ls` finds them - every word, in
    a session's names (any part of its id too) and what it was about - and, as
    there, not the ones a program started. The best matches first, then the
    newest; `limit` of them, the heading saying how many there are. None while
    you do not search."""
    if not (query or "").strip() or not idx:
        return []
    live = live_ids(live_rows)
    hits = [e for e in ccwho_index.search(idx, query) if e.get("sessionId") not in live]
    if not hits:
        return []
    heading = ("ENDED" if len(hits) <= limit
               else f"ENDED  {limit} of {len(hits)} - type more to narrow")
    return [{"heading": heading, "rows": [ended_row(e, now_iso) for e in hits[:limit]],
             "needs_you": False, "ended": True, "total": len(hits)}]


# its heading: the sessions only what was said in them finds. It was "SAID",
# which did not say what the group is (2026-10-08)
UI_MORE = "MORE RESULTS"


def ui_said_group(idx, query, live_rows, found, now_iso, limit=UI_ENDED_SHOWN):
    """The MORE RESULTS group, last: the sessions the grep of what was said found
    (`found`, ccwho_index.grep: {id: Said}) and nothing else did. A session that
    matches by a name, or by what the index says it was about, shows where that
    puts it and never here as well: a common word was said in most sessions, and
    mixed in they pushed the name matches down (review 1).

    Each row carries `said` - the message that matched, who said it and its age
    - and the closest come first: more of the words in one message, then yours,
    then as typed (Said's key), then running before ended, then the newest. The
    owner's session was 3rd of 44 by age, its row about something else
    (2026-10-07). A running row is a copy of the live row, with its state; a row
    that parked others has the best of what each of them said. An id with no
    Said shows without one. `limit` of them, the heading saying how many there
    are. None while you do not search."""
    found = found if isinstance(found, dict) else dict.fromkeys(found or ())
    if not (query or "").strip() or not found:
        return []
    live_rows = list(live_rows or [])
    # by a name on the row, or by what the index says it was about - a running
    # one the index finds is in that search, its parked terminals with it
    shown = {sid for r in ui_filter(live_rows, query) for sid in answers_for(r) if sid}
    shown |= {e.get("sessionId") for e in ccwho_index.search(idx or {}, query)}

    def best(ids):
        saids = [found[sid] for sid in ids if isinstance(found.get(sid), dict)]
        return max(saids, key=lambda s: tuple(s.get("key") or ()), default=None)

    def row_of(base, said):
        if not said:
            return base
        return dict(base, said={"text": procs.printable(str(said.get("text") or "")),
                                "who": said.get("who", ""),
                                "age": brief.age_between(said.get("ts", ""), now_iso) or "?"})

    rows = []
    for r in live_rows:
        ids = [sid for sid in answers_for(r) if sid]
        if set(ids) & set(found) and not set(ids) & shown:
            said = best(ids)
            last = max((str((idx or {}).get(sid, {}).get("last_ts", "")) for sid in ids),
                       default="") or str(r.get("ts", ""))
            rows.append((said, True, last, row_of(r, said)))
    for sid in set(found) - shown - live_ids(live_rows):
        if sid in (idx or {}):
            said = best([sid])
            rows.append((said, False, str(idx[sid].get("last_ts", "")),
                         row_of(ended_row(idx[sid], now_iso), said)))
    if not rows:
        return []
    rows.sort(key=lambda r: (tuple((r[0] or {}).get("key") or ()), r[1], r[2]), reverse=True)
    total = len(rows)
    heading = (UI_MORE if total <= limit
               else f"{UI_MORE}  {limit} of {total} - type more to narrow")
    return [{"heading": heading, "rows": [r[3] for r in rows[:limit]], "needs_you": False,
             "said": True, "total": total}]


def _plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else ("es" if word.endswith("s") else "s"))


def render(rows, fleet=None, color=True, width=None, links=False):
    """The one-shot table. `fleet` is collect()'s second answer: the ports agents
    hold, and what was left behind; anything else (an old caller's 0) is none."""
    fleet = fleet if isinstance(fleet, dict) else {}
    if not rows:
        return "no Claude Code sessions found\n"
    width = width or shutil.get_terminal_size((150, 24)).columns
    # the name leads: it is the one you message the session by. The column is
    # as wide as the names, to a point; a longer name is never cut (a cut name
    # is no address) - its own row gives the room from its title
    handles = {id(r): session_handle(r) for r in rows}
    w_name = min(20, max(len(h) for h in handles.values()))
    w_tty = max(4, min(7, max(len(short_tty(r.get("tty", ""))) for r in rows)))
    fixed = w_name + w_tty + 14 + 7 + 6
    w_title = max(18, min(34, (width - fixed) // 2))
    w_doing = max(18, width - fixed - w_title)

    counts = {}
    for r in rows:
        k = r.get("attention") or r["status"]
        counts[k] = counts.get(k, 0) + 1
    summary = " · ".join(f"{n} {s}" for s, n in sorted(counts.items(), key=lambda kv: _RANK.get(kv[0], 9)))

    out = [_paint(f"{len(rows)} sessions: {summary}", "bold", color)]
    # usage: what each account has left, dim like the ports line. A usage
    # problem is said on its own line and never costs the rows (eng E-D7)
    snap, tags = fleet.get("usage"), {}
    if "usage" in fleet:
        try:
            lines = ccwho_usage.usage_lines(snap, width)
            tags = {r.get("sessionId", ""): ccwho_usage.row_tag(snap, r.get("sessionId", ""))
                    for r in rows}
        except Exception:
            lines, tags = [[("usage  unknown", "dim")]], {}
        out += [ccwho_usage.to_ansi(line) if color else "".join(t for t, _ in line)
                for line in lines]
    # a session on another account than it should be: said whether accounts are
    # shown or not
    off = {r.get("sessionId", ""): moved_words(r, tags.get(r.get("sessionId", ""), ""))[0]
           for r in rows if r.get("account_was")}
    tags = {**tags, **off}
    # in screen cells, and never wider than the doing column can give: a row
    # with tags is exactly as wide as it was without them
    tag_w = min(max((_cells(t) + 2 for t in tags.values() if t), default=0), w_doing - 8)
    tag_w = tag_w if tag_w >= 3 else 0          # "  q": the smallest tag there is
    w_doing -= tag_w
    # a large session's size and its cache's minutes (cache_mark), in a column
    # after since, as wide as the widest - taken from the doing column too, and
    # only where that column keeps room to be read: a mark is whole or not there
    cache_w = max((_cells(r["cache"]) + 2 for r in rows if r.get("cache")), default=0)
    cache_w = cache_w if w_doing - cache_w >= 8 else 0
    w_doing -= cache_w
    # one column, one form: every tag with its brand, or none ("taylor" over
    # "ant:c0b0" reads as two kinds of thing)
    branded = all(_cells(t) <= tag_w - 2 for t in tags.values() if t)
    # one dim line, never an alarm: NEEDS YOU owns this screen
    if held := ports_line(fleet, width):
        out.append(_paint(held, "dim", color))
    out.append("")

    for r in rows:
        att = r.get("attention") or r["status"]
        label = _LABEL.get(att, att)
        # The name on the tab is the one you can see, so it is the one the list
        # shows. When iTerm2 could not tell us (not running, not scriptable, a
        # session with no window), fall back to Claude Code's own title and MARK
        # it: a title we could not read off a tab must not pretend it came from one.
        title = r.get("tab_title") or ("~" + (r["title"] or r["name"]))
        # a role says what it is for (D10): its tab says "COO (claude)", which
        # the name already said
        title = _printable(r.get("purpose")) or title
        handle = handles[id(r)]
        if project := renamed(r, handle):
            title = f"{project} · {title}"      # a renamed session still says whose it is
        over = max(0, len(handle) - w_name)
        w_t = max(0, w_title - over)
        w_d = w_doing - max(0, over - w_title)
        doing = (r.get("ask") if att == "asks" else
                 r.get("park_note") if att == "parked" and r.get("park_note") else
                 r["doing"]) or "-"
        if att == "running" and r.get("work"):
            doing = f"[{r['work']} bg] {doing}"
        where = short_tty(r.get("tty", "")) or "-"
        where_cell = _paint(f"{where:<{w_tty}}", "dim", color)
        where_cell = osc8(where_cell, jump_url(r), enabled=links and where != "-")
        shown_doing = truncate(doing, w_d) if w_d > 0 else ""
        line = (f"{handle:<{w_name}}  "
                f"{where_cell}  "
                f"{_paint(f'{label:<10}', att, color)}  "
                f"{(truncate(title, w_t) if w_t else ''):<{w_t}}  "
                f"{_paint(shown_doing, 'dim', color)}"
                f"{' ' * max(0, w_d - len(shown_doing))}  "
                f"{r['since']:>5}")
        if cache_w:
            mark = r.get("cache") or ""
            line += "  " + (_paint(mark, "waiting" if r.get("cache_warn") else "dim", color)
                            if mark else "") + " " * (cache_w - 2 - _cells(mark))
        if tag_w:
            tag = _fit_tag(tags.get(r.get("sessionId", ""), ""), tag_w - 2, branded)
            line += _paint("  " + tag + " " * (tag_w - 2 - _cells(tag)),
                           "waiting" if r.get("sessionId", "") in off else "dim", color)
        if r.get("ports"):
            line += _paint("  " + " ".join(f":{p}" for p in r["ports"]), "dim", color)
        if r["orphans"]:
            line += _paint(f"  +{r['orphans']} detached", "waiting", color)
        out.append(line)
    bottom = bottom_lines(fleet)
    if bottom:
        out.append("")
    out += [_paint(line, "dim", color) for line in bottom]
    return "\n".join(out) + "\n"


# ------------------------------------------------ what agents started, and hold
#
# One set of lines for every surface: the table (`ccwho ls`), `ccwho ps`
# and the live list all say it the same way, from the same fleet.

def ports_line(fleet, width=None):
    """The one dim line under the header: the ports agents hold, and whose. ""
    when none - and "unknown" is said, once, rather than shown as none."""
    fleet = fleet if isinstance(fleet, dict) else {}
    if fleet and not fleet.get("ports_ok", True):
        return truncate("ports unknown - lsof could not be asked", width or 99)
    # processes unknown: what is held may be only part of it, and the line says so
    lead = "processes unknown · " if fleet and not fleet.get("procs_ok", True) else ""
    held = [a for a in fleet.get("agent_ports") or [] if isinstance(a, dict)]
    if not held:
        return lead.rstrip(" ·") if width is None or len(lead) - 3 <= width else ""
    # an open Codex thread's port is its row's, by its folder, as a session's is
    # by its project - and says Codex: `ccwho ls` lists no Codex row, and a bare
    # folder reads as a Claude session's there. "codex" alone: a thread not open
    folders = {r["sessionId"]: f"{r['project']} (codex)" for r in codex_rows(fleet)}
    owner = {p.get("pid"): folders[p["session"]] for p in fleet.get("codex") or []
             if isinstance(p, dict) and isinstance(p.get("session"), str)
             and p["session"] in folders}
    named = (lambda a: (isinstance(a.get("pid"), int) and owner.get(a["pid"]))
             or a.get("who", "?"))
    parts = [f":{a.get('port', '?')} {_one_line(named(a))}" for a in held]
    for n in range(min(len(parts), 6), 0, -1):
        more = f" · +{len(parts) - n}" if len(parts) > n else ""
        line = lead + "agents hold " + " · ".join(parts[:n]) + more
        # in cells, as the screen crops: a wide folder name counted in
        # characters overran the line and lost its end - "(codex)" first
        if width is None or _cells(line) <= width:
            return line
    for line in (lead + f"agents hold {_plural(len(parts), 'port')}", lead.rstrip(" ·")):
        if line and len(line) <= width:
            return line
    # nothing fits that keeps "unknown": say nothing rather than a whole count
    return "" if lead else truncate(f"agents hold {_plural(len(parts), 'port')}", width)


def _one_line(text):
    """Text from a title or a tab, fit for one line: no escape codes, no breaks."""
    return " ".join(procs.printable(str(text)).split())


def bottom_lines(fleet, hint="ccwho ps", width=None):
    """One collapsed line each for what was left behind and for Codex, naming
    where to see them. None when there is nothing."""
    fleet = fleet if isinstance(fleet, dict) else {}
    left, codex = fleet.get("left_behind") or [], fleet.get("codex") or []
    # an open thread's processes are on its row (D16): this line is the rest -
    # the Codex processes whose thread is not open, state unknown (D17)
    # by the thread its mark names - its helpers too: they are that open thread's
    open_ = {t.get("thread") for t in fleet.get("codex_threads") or [] if isinstance(t, dict)}
    codex = [p for p in codex if p.get("session") not in open_ and not p.get("helper")]
    sep = " · " if len(hint) <= 2 else " - "
    see = f"{sep}{hint} to see" if len(hint) <= 2 else f"{sep}{hint}"
    out = []
    if left:
        n_ports = sum(len(_held(p)) for p in left)
        out.append(f"left behind: {_plural(len(left), 'process')}, "
                   f"{_plural(n_ports, 'port')}{see}")
    if codex:
        out.append(f"codex: {_plural(len(codex), 'process')}{see}")
    return [truncate(line, width) for line in out] if width else out


def ps_listing(rows, fleet, show_all=False):
    """Every process an agent started, each with its `group` and `who` - what
    `ccwho ps` prints and the process screen shows. Helpers (MCP servers and the
    like) only with show_all, except left behind: litter is litter."""
    fleet = fleet if isinstance(fleet, dict) else {}
    # the session's name, as `ls` and SendMessage say it (D11), then what it is
    # for: a role's purpose, or else its title (D10)
    said = {sid: (session_handle(r), _printable(r.get("purpose") or r.get("tab_title")
                                                or r.get("title")))
            for r in rows or [] for sid in answers_for(r)}
    listed = []
    for sid, mine in (fleet.get("by_session") or {}).items():
        handle, what = said.get(sid, ("?", ""))
        who = _one_line(f"{handle} · {what}" if what and what != handle else handle)
        listed += [dict(p, group="session", who=who) for p in mine]
    # an open Codex thread's work is its row's, as a session's is: together,
    # under the row's id and words - two unnamed threads in one folder differ
    # only by the id. Only a thread that is not open leaves its processes
    # "not known" (D17)
    codex, threads = fleet.get("codex") or [], set()
    for r in codex_rows(fleet):
        threads.add(r["sessionId"])
        who = _one_line(f"{r['short']} {r['project']} · {r['tab_title']}")
        listed += [dict(p, group="session", who=who) for p in codex
                   if p.get("session") == r["sessionId"]]
    listed += [dict(p, group="left behind", who="left behind")
               for p in fleet.get("left_behind") or []]
    listed += [dict(p, group="codex", who="codex") for p in codex
               if p.get("session") not in threads]
    # doubt about whose it is (the list is incomplete, a claude ccwho does not
    # list runs it, or it is an app): never offered as litter
    listed += [dict(p, group="unsure", who=f"not sure: {p.get('why', '?')}")
               for p in fleet.get("unsure") or []]
    if not show_all:
        listed = [p for p in listed if not p.get("helper") or p["group"] == "left behind"]
    return listed


def ps_who(p, width):
    """Whose a process is, in `width` - an open Codex thread's " (codex)" whole."""
    who = " ".join(str(p.get("who") or "").splitlines())
    return (cut_codex_title(who, width) if p.get("harness") == "codex"
            else truncate(who, width))


_PS_HEADING = {"left behind": "LEFT BEHIND - their session ended",
               "codex": "CODEX - whether its session still runs is not known",
               "unsure": "NOT SURE - it may not be litter: each line says why"}


def render_ps_screen(listing, fleet, width=100):
    """The process screen: a heading per session and per group, then one line a
    process - pid, ports, the command in its short form."""
    return "\n".join(line for line, _v, _f in ps_screen_parts(listing, fleet, width=width))


def ps_screen_parts(listing, fleet, width=100):
    """The process screen as (line, value, field), each line made with its part
    in one loop - a pid can never land on another line. A process line is its
    pid (field "proc" - `x` there kills it; not "pid", which in the brief is
    the session's own claude), the left-behind heading is field "clean" (`x`
    there cleans it all), any other line is no part."""
    fleet = fleet if isinstance(fleet, dict) else {}
    if fleet.get("collected") is False:
        return [("processes unknown - not collected yet", None, None)]
    if not fleet.get("procs_ok", True):
        return [("processes unknown - " + fleet.get("why", "ps or the environment read failed"),
                 None, None)]
    if not listing:
        return [("no processes started by agents", None, None)]
    known = fleet.get("ports_ok", True)
    one = (lambda text: truncate(" ".join(str(text).splitlines()), width))
    out, heading = [], None
    for p in listing:
        head = p["who"] if p["group"] == "session" else _PS_HEADING[p["group"]]
        if head != heading:
            if out:
                out.append(("", None, None))
            out.append((one(head), "ccwho clean", "clean") if p["group"] == "left behind"
                       else (ps_who(p, width), None, None) if p["group"] == "session"
                       else (one(head), None, None))
            heading = head
        ports = (" ".join(f":{n}" for n in _held(p)) or "-") if known else "?"
        pid = p.get("pid")
        line = f"  {'?' if pid is None else pid!s:<7} {ports:<13} {p.get('command', '')}"
        if p["group"] == "unsure":
            line += f"  ({p.get('why', '?')})"
        out.append((one(line), str(pid), "proc") if isinstance(pid, int) else (one(line), None, None))
    return out


def agent_id(env):
    """The session an agent runs ccwho from - a Claude Code or Codex id in its
    environment - or None: a person."""
    mark = procs.mark_of({k: (env or {}).get(k) for k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")})
    return mark[1] if mark else None


def kill_prepare(mode, target, env=None, build=None):
    """What a kill would take, read now: {"mode", "target", "mine", "plan",
    "refused", "why"}. A pid target gets its start from this read. The machine
    not read whole, or an error, plans nothing ("why"; an error by its type
    only: its text may hold a command line)."""
    build = build or (lambda mine=None, status=None: build_world(mine, status=status))
    mine = agent_id(env if env is not None else os.environ)
    out = {"mode": mode, "target": mine if mode == "mine" else target, "mine": mine,
           "plan": {"kill": [], "spare": []}, "refused": False, "why": None}
    try:
        status = {}
        world = build(mine=mine, status=status)
        if status.get("trouble"):
            out["why"] = f"{status['trouble']} - nothing killed"
            return out
        if mode == "pid":
            row = world["table"].get(target)
            out["target"] = {"pid": target, "start": row[1] if row else ""}
        out["plan"] = procs.kill_plan(mode, out["target"], world)
    except Exception as err:
        out["why"] = f"failed ({type(err).__name__}) - nothing killed"
        return out
    # a tree refused (not clean's "outside" spares): the kill could not take it all
    out["refused"] = any(not e.get("outside") for e in out["plan"]["spare"])
    return out


def _kill_line(e):
    """One process of a kill list: pid, ports, command, who started it."""
    ports = " ".join(f":{p}" for p in e.get("ports") or []) or "-"
    sid = e.get("session")
    # the mark is text from another process's environment: shown only as a
    # session id - a Codex thread's as its row's: a UUIDv7 starts with its time
    who = ("no agent started it" if not sid
           else "a session ccwho does not know" if not procs._UUID.match(sid)
           else f"Codex thread {sid[-4:]}" if e.get("harness") == "codex"
           else f"session {sid[:8]}")
    return f"  {e['pid']:<7} {ports:<12} {truncate(e.get('command') or '', 50):<50}  {who}"


def kill_list_lines(plan, lead="ccwho"):
    """What a kill would take and what it spares, as `ccwho kill` prints it.
    `lead` starts a line of why: a command names itself (`ccwho kill`)."""
    kill, out = plan.get("kill") or [], []
    if kill:
        out.append(f"{len(kill)} process{'es' if len(kill) != 1 else ''} to kill:")
        for e in kill:
            out.append(_kill_line(e))
            if e.get("note"):
                out.append(f"          ! {e['note']}")
    out += [f"not killed: {e['why']}" for e in plan.get("spare") or []]
    if plan.get("why"):
        out.append(f"{lead}: {plan['why']}")
    return out


def kill_report_lines(r, refused, lead="ccwho"):
    """What carry_out did, one line each, and the exit: 0 when all of the target
    is gone (and the plan refused no part of it), 130 when an interrupt stopped
    it before any signal, else 1."""
    out = []
    if r["killed"]:
        out.append(f"killed {len(r['killed'])}: " + " ".join(str(e["pid"]) for e in r["killed"]))
    for e in r["survivors"]:
        why = f" ({e['why']})" if e.get("why") else ""
        out.append(f"still running: {e['pid']} {e.get('command') or ''}{why}"
                   f" - ccwho kill {e['pid']} --force")
    out += [f"not killed: {e['pid']} {e.get('command') or ''} - {e['why']}" for e in r["spare"]]
    out += [f"not killed, new since the list: {e['pid']} {e.get('command') or ''}"
            f" - ccwho kill {e['pid']}" for e in r["new"]]
    out += list(r["ports"])
    if r.get("why"):
        out.append(f"{lead}: {r['why']}")
    if r.get("why", "").startswith("interrupted") and not (r["killed"] or r["survivors"]):
        return out, 130                     # nothing got a signal
    if r.get("unread") and not (r["killed"] or r["survivors"]):
        return out, 4                       # could not tell: nothing got a signal
    # all of the target is gone: nothing left, nothing new, no port not known free,
    # no tree refused
    whole = r["killed"] and not (r["survivors"] or r["spare"] or r["new"] or r.get("why")
                                 or r["held"] or refused)
    return out, 0 if whole else 1


def _held(p):
    """A process's ports, whatever shape they came in: only numbers count."""
    ports = p.get("ports") if isinstance(p, dict) else None
    return [n for n in ports if isinstance(n, int)] if isinstance(ports, list) else []


def session_procs_lines(fleet, sid):
    """A session's own work, for its brief: helpers left out."""
    fleet = fleet if isinstance(fleet, dict) else {}
    known = fleet.get("ports_ok", True)
    # unknown is said, or an empty list reads as "it started nothing"
    out = [] if fleet.get("procs_ok", True) else [
        "processes unknown - this list may be incomplete"]
    for p in (fleet.get("by_session") or {}).get(sid) or []:
        if p.get("helper"):
            continue
        ports = (" ".join(f":{n}" for n in _held(p)) or "-") if known else "?"
        pid = p.get("pid")
        out.append(f"{'?' if pid is None else pid!s:<7} {ports:<13} {p.get('command', '')}")
    return out
